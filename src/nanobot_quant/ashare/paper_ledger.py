"""A 股 ETF 期权模拟账本 —— 记账核心（纸上交易，2026-11-25 立项）。

为什么需要它
------------
云端拿不到券商持仓（QMT 的 FileIO 只放行「新建不存在的文件」，已存在的
一律 ``PermissionError``，读不回来），但两件事都绕不开「一个有成本和浮盈的
账户」：

1. **D 方案出场（TD 高9 + 浮盈）** 需要成本价才能判断浮盈；
2. **规则的前向验证** —— 回测跑的是静态历史，模拟账本用实时/离线行情逐 bar
   推进，攒出来的是无人干预的前向样本。

它不是什么
----------
- **不是影子账本**：不录入真实成交、不与 QMT 持仓对齐（那是另一条路）；
- **不能当实盘验收证据**：虚拟成交 ≠ 真实成交，展示层必须与实盘数字物理
  隔开、标题写明「模拟账本（不接券商）」；
- **不替代 QMT 的出场判断**：真实持仓在券商端，云端看不见，止盈 / DTE 强平
  仍由 QMT 脚本执行。

三条硬约束（都来自已经踩过的坑）
------------------------------
1. **100% 全损担保**：``可用现金 = cash − Σ(strike × mult × qty)``。
   平台只收名义的 7–12% 保证金，按它建模会允许开太多张、把资金效率算成
   虚高（用户实盘纪律是「按接货原则备足全额」）。
2. **成交价保守化**：卖出 = bar 收盘 − 1 tick、买回 = bar 收盘 + 1 tick。
   实测卖方价差 1–3 tick（≈1 元/张），按 mid 成交会系统性高估 ——
   OKX 线旧价差模型曾高估权利金约 1.41×。
3. **到期必须模拟行权接货**：只记权利金收入的账本在跌市里严重高估表现
   （卖 2.80 put、标的跌到 2.70，真实亏损 1000 元/张，不是「没赚到」）。

净值口径
--------
``equity = cash + Σ(ETF 数量 × ETF 现价) − Σ(空头数量 × mult × 空头现价)``

其中 ``cash`` 已经收了权利金，空头一侧是「按当前价买回的负债」，两者相抵
才是这笔义务仓的真实盈亏。``unrealized()`` 单列浮盈亏，与 ``equity`` 满足::

    equity − initial_cash == Σ 已实现 + Σ 浮盈

本模块只做记账：**无网络、无文件 IO、不含任何选档或择时规则**
（决策在 ``paper_strategy.py``、驱动在 runner / 回放脚本）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import SIM_CAPITAL_BASELINE

DEFAULT_MULT = 10_000                 # 每张 = 10000 份名义（仅 510050/588000/510300；510500 = 10,180）
DEFAULT_TICK = 0.0001                 # 最小变动价位；1 tick × Multiplier = 1 元/张（510500 = 1.018）

# ── 费用双轨（2026-11-30 实测：卖开 0.00 / 买平 1.70；旧「1.2 卖开」是假设值）──
# 见 docs/quant-system.md §33.89 / skill qmt-put-strategy。每笔成交落 ``fee_basis``，
# 不同 basis 的结果不得相减或互相替代。
FEE_BASIS_MEASURED = "measured"                     # 实测口径（默认）
FEE_BASIS_CONSERVATIVE = "published_conservative"   # 公开规则保守口径
FEE_BASIS_LEGACY = "legacy_state"                   # 旧账本状态（未标 basis）
FEE_OPEN_MEASURED = 0.0                             # 卖出开仓（实测 0.00）
FEE_CLOSE_MEASURED = 1.70                           # 买入平仓（实测 1.70）
FEE_OPEN_CONSERVATIVE = 1.20                        # 旧假设值，仅保守档使用
FEE_CLOSE_CONSERVATIVE = 1.70
# 兼容旧引用名（指「实测口径」，不再代表 1.2）
FEE_OPEN_PER_CONTRACT = FEE_OPEN_MEASURED
FEE_CLOSE_PER_CONTRACT = FEE_CLOSE_MEASURED
FEE_EXERCISE_RATIO = 0.0002           # 行权费：0.02% × 名义，仅 ITM 收取（实测 0.00，暂留公式）


def fees_for_basis(basis: str) -> tuple[float, float]:
    """返回 ``(fee_open, fee_close)``；未知 basis fail-closed 报错（不静默回落）。"""
    b = str(basis or "").strip()
    if b == FEE_BASIS_MEASURED:
        return FEE_OPEN_MEASURED, FEE_CLOSE_MEASURED
    if b == FEE_BASIS_CONSERVATIVE:
        return FEE_OPEN_CONSERVATIVE, FEE_CLOSE_CONSERVATIVE
    raise ValueError(f"未知费用基准 fee_basis={basis!r}，可选："
                     f"{FEE_BASIS_MEASURED} / {FEE_BASIS_CONSERVATIVE}")


def _round2(x: float) -> float:
    return round(float(x), 2)


@dataclass
class ShortPut:
    """一条 sold put 义务仓（同一合约最多一条 —— 券商端合并持仓不可拆）。"""

    code: str
    underlying: str
    strike: float
    expiry: str                       # "YYYYMMDD"，字典序即时间序
    qty: int                          # 张
    entry_px: float                   # 权利金单价（已含 −1 tick 的保守化）
    entry_ts: str
    mult: int = DEFAULT_MULT
    mult_source: str = "global_default"
    entry_fee: float = 0.0
    mark_px: float = 0.0              # 当前 mark（用于浮盈亏与净值）
    reason: str = ""
    # 开仓时的两套 DTE 快照（P1.2）：0 = 旧状态/未提供，不得当成真实剩余天数
    dte_calendar: int = 0
    dte_trading: int = 0

    @property
    def collateral(self) -> float:
        """全损担保占用（元）：行权价 × 每张面值 × 张数。"""
        return float(self.strike) * self.mult * self.qty

    def pnl_pct(self) -> float:
        """按权利金口径的浮盈百分比（正 = 权利金回落、在赚）。"""
        if not self.entry_px:
            return 0.0
        return (self.entry_px - self.mark_px) / self.entry_px * 100.0

    def unrealized(self) -> float:
        """浮盈亏（元）= (卖出价 − 现价) × 面值 × 张数。"""
        return (self.entry_px - self.mark_px) * self.mult * self.qty

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "underlying": self.underlying,
            "strike": self.strike,
            "expiry": self.expiry,
            "qty": self.qty,
            "entry_px": self.entry_px,
            "entry_ts": self.entry_ts,
            "mult": int(self.mult),
            "mult_source": self.mult_source,
            "collateral": _round2(self.collateral),
            "mark_px": self.mark_px,
            "pnl_pct": round(self.pnl_pct(), 4),
            "unrealized": _round2(self.unrealized()),
            "entry_fee": _round2(self.entry_fee),
            "reason": self.reason,
            "dte_calendar": int(self.dte_calendar),
            "dte_trading": int(self.dte_trading),
        }


@dataclass
class EtfHolding:
    """被行权接货得到的 ETF 现货（后续 covered call 的供体）。"""

    underlying: str
    qty: float                        # 份
    cost_basis: float                 # 元/份（含行权费摊薄）
    since: str
    mark: float = 0.0

    def unrealized(self) -> float:
        return (self.mark - self.cost_basis) * self.qty

    def to_dict(self) -> dict:
        return {
            "underlying": self.underlying,
            "qty": round(self.qty, 3),
            "cost_basis": round(self.cost_basis, 6),
            "mark": round(self.mark, 4),
            "value": _round2(self.mark * self.qty),
            "unrealized": _round2(self.unrealized()),
            "since": self.since,
        }


@dataclass
class PaperLedger:
    """模拟账本。全部状态在内存，``snapshot()`` 给 runner 落盘用。"""

    initial_cash: float = SIM_CAPITAL_BASELINE
    cash: float = 0.0
    mult: int = DEFAULT_MULT
    tick: float = DEFAULT_TICK
    fee_open: float = FEE_OPEN_MEASURED
    fee_close: float = FEE_CLOSE_MEASURED
    fee_basis: str = FEE_BASIS_MEASURED
    fee_exercise_ratio: float = FEE_EXERCISE_RATIO
    shorts: dict[str, ShortPut] = field(default_factory=dict)   # code → 义务仓
    etf: dict[str, EtfHolding] = field(default_factory=dict)    # underlying → 现货
    fills: list[dict] = field(default_factory=list)             # append-only 成交
    # 逐合约乘数（code → OptUnit）。空 dict 时回退 ``mult``（全局默认 10,000）。
    mult_by_code: dict[str, int] = field(default_factory=dict)
    mult_source_by_code: dict[str, str] = field(default_factory=dict)
    # 每日资金占用快照（``record_day`` 写入，供 cycle_stats 用）
    day_log: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.cash:
            self.cash = float(self.initial_cash)

    # ── 乘数（逐合约优先，绝不默认 10,000 覆盖 510500 的 10,180） ──

    def mult_for(self, code: str) -> int:
        try:
            m = int(self.mult_by_code.get(str(code)) or 0)
        except (TypeError, ValueError):
            m = 0
        return m if m > 0 else int(self.mult)

    def mult_source_for(self, code: str) -> str:
        return str(self.mult_source_by_code.get(str(code)) or "global_default")

    # ── 资金 ──────────────────────────────────────────────

    def collateral_locked(self) -> float:
        return sum(s.collateral for s in self.shorts.values())

    def available_cash(self) -> float:
        """可用现金 = 现金 − 全损担保占用（用户纪律：按接货备足全额）。"""
        return self.cash - self.collateral_locked()

    # ── 交易 ──────────────────────────────────────────────

    def sell_price(self, bar_close: float) -> float:
        """卖出成交价：吃 bid ≈ bar 收盘 − 1 tick（保守化）。"""
        return max(0.0, float(bar_close) - self.tick)

    def buy_price(self, bar_close: float) -> float:
        """买回成交价：吃 ask ≈ bar 收盘 + 1 tick（保守化）。"""
        return float(bar_close) + self.tick

    def sell_open(self, *, code: str, underlying: str, strike: float, expiry: str,
                  qty: int, bar_close: float = 0.0, ts: str, reason: str = "",
                  px: float | None = None, mult: int | None = None,
                  mult_source: str = "", dte_calendar: int | None = None,
                  dte_trading: int | None = None) -> dict:
        """卖出开仓。返回 ``{"ok": True, "fill": {...}}`` 或 ``{"ok": False, "reason": ...}``。

        fail-closed 判据（任一不满足即拒绝，不打折、不近似）：
        合约已存在持仓、张数非正、成交价非正、可用现金不足担保额。

        ``px`` 给了真实卖一价就直接用（盘口优先），否则按 bar 收盘 − 1 tick
        保守化 —— 有实盘盘口时 "bar 收盘" 本身就是近似值，不该再叠一层 tick。

        ``mult`` 为逐合约乘数（OptUnit）；不传则按 ``mult_by_code`` → ``mult``
        回退，且 ``mult_source`` 会如实记下来源（不得静默按 10,000 算 510500）。

        ``dte_calendar`` / ``dte_trading`` 是开仓时的两套 DTE 快照（P1.2 双记）；
        不传则记 0 —— 0 表示「未提供」，不得当成真实剩余天数解读。
        """
        if code in self.shorts:
            return {"ok": False, "reason": f"合约已有持仓，不可重复开仓（{code}）"}
        if int(qty) <= 0:
            return {"ok": False, "reason": f"张数必须为正（qty={qty}）"}
        px = float(px) if (px is not None and float(px) > 0) else self.sell_price(bar_close)
        if px <= 0:
            return {"ok": False, "reason": f"成交价非正（bar_close={bar_close}）"}
        try:
            m = int(mult) if mult is not None else 0
        except (TypeError, ValueError):
            m = 0
        if m <= 0:
            m = self.mult_for(code)
            src = mult_source or self.mult_source_for(code)
        else:
            src = mult_source or "contract_meta"
        need = float(strike) * m * int(qty)
        avail = self.available_cash()
        if avail + 1e-9 < need:
            return {"ok": False,
                    "reason": f"担保不足：需 {need:.2f}、可用 {avail:.2f}（100% 全损口径）"}
        premium = px * m * int(qty)
        fee = self.fee_open * int(qty)
        self.cash += premium - fee
        self.shorts[code] = ShortPut(
            code=code, underlying=underlying, strike=float(strike),
            expiry=str(expiry), qty=int(qty), entry_px=px, entry_ts=ts,
            mult=m, mult_source=src, entry_fee=fee, mark_px=px, reason=reason,
            dte_calendar=int(dte_calendar or 0), dte_trading=int(dte_trading or 0),
        )
        fill = {
            "ts": ts, "action": "sell_open", "code": code, "underlying": underlying,
            "strike": float(strike), "expiry": str(expiry), "qty": int(qty),
            "px": round(px, 6), "premium": _round2(premium), "fee": _round2(fee),
            "cash_delta": _round2(premium - fee), "reason": reason,
            "mult": m, "mult_source": src,
            "dte_calendar": int(dte_calendar or 0), "dte_trading": int(dte_trading or 0),
            "fee_open": round(float(self.fee_open), 4), "fee_basis": self.fee_basis,
        }
        self.fills.append(fill)
        return {"ok": True, "fill": fill}

    def buy_close(self, *, code: str, bar_close: float = 0.0, ts: str,
                  reason: str = "", px: float | None = None,
                  dte_calendar: int | None = None,
                  dte_trading: int | None = None) -> dict:
        """买入平仓。合约不存在则拒绝（fail-closed，不做空、不猜）。

        ``px`` 给了真实买一价就直接用（吃 ask），否则 bar 收盘 + 1 tick。
        ``dte_calendar`` / ``dte_trading`` 是出场时点的双记快照，不传则不写键
        （旧记录保持原样，不做回填）。
        """
        sp = self.shorts.get(code)
        if sp is None:
            return {"ok": False, "reason": f"无该合约持仓，不可平仓（{code}）"}
        px = float(px) if (px is not None and float(px) > 0) else self.buy_price(bar_close)
        if px <= 0:
            return {"ok": False, "reason": f"成交价非正（bar_close={bar_close}）"}
        cost = px * sp.mult * sp.qty
        fee = self.fee_close * sp.qty
        self.cash -= cost + fee
        realized = (sp.entry_px - px) * sp.mult * sp.qty - sp.entry_fee - fee
        del self.shorts[code]
        fill = {
            "ts": ts, "action": "buy_close", "code": code, "underlying": sp.underlying,
            "strike": sp.strike, "expiry": sp.expiry, "qty": sp.qty,
            "px": round(px, 6), "cost": _round2(cost), "fee": _round2(fee),
            "cash_delta": _round2(-(cost + fee)), "realized": _round2(realized),
            "hold_ts": sp.entry_ts, "reason": reason,
            "mult": int(sp.mult), "mult_source": sp.mult_source,
            "fee_close": round(float(self.fee_close), 4), "fee_basis": self.fee_basis,
        }
        if dte_calendar is not None:
            fill["dte_exit_calendar"] = int(dte_calendar)
        if dte_trading is not None:
            fill["dte_exit_trading"] = int(dte_trading)
        self.fills.append(fill)
        return {"ok": True, "fill": fill}

    def settle_expiry(self, *, code: str, settle_spot: float, ts: str,
                      reason: str = "到期结算") -> dict:
        """到期结算。ITM → 按行权价接货；OTM → 义务消失、权利金全收。

        ``settle_spot`` 用到期日标的收盘价（A 股 ETF 期权实物交割，行权价成交）。
        """
        sp = self.shorts.get(code)
        if sp is None:
            return {"ok": False, "reason": f"无该合约持仓，不可结算（{code}）"}
        itm = float(settle_spot) < float(sp.strike)      # put 实值 = 标的价格 < 行权价
        if itm:
            gross = sp.strike * sp.mult * sp.qty
            fee = self.fee_exercise_ratio * gross
            self.cash -= gross + fee
            shares = sp.mult * sp.qty
            h = self.etf.get(sp.underlying)
            new_qty = (h.qty if h else 0.0) + shares
            new_cost = ((h.cost_basis * h.qty if h else 0.0) + gross + fee) / new_qty
            self.etf[sp.underlying] = EtfHolding(
                underlying=sp.underlying, qty=new_qty, cost_basis=new_cost,
                since=h.since if h else ts,
                mark=h.mark if h else float(settle_spot),
            )
            # 行权费已摊进 ETF 成本（cost_basis），这里不再重复扣，否则
            # ``equity − initial == 已实现 + 浮盈`` 会差一笔行权费。
            realized = sp.entry_px * sp.mult * sp.qty - sp.entry_fee
            action = "assign"
            note = (f"实值接货 {shares:.0f} 份 @ 行权价 {sp.strike}"
                    f"（成本 {new_cost:.4f} 元/份）")
        else:
            gross = 0.0
            fee = 0.0
            realized = sp.entry_px * sp.mult * sp.qty - sp.entry_fee
            action = "settle_otm"
            note = "虚值作废，权利金全额收取"
        del self.shorts[code]
        fill = {
            "ts": ts, "action": action, "code": code, "underlying": sp.underlying,
            "strike": sp.strike, "expiry": sp.expiry, "qty": sp.qty,
            "settle_spot": round(float(settle_spot), 4),
            "premium": _round2(sp.entry_px * sp.mult * sp.qty),
            "assign_cost": _round2(gross), "fee": _round2(fee),
            "realized": _round2(realized), "cash_delta": _round2(-(gross + fee)),
            "note": note, "reason": reason,
            "mult": int(sp.mult), "mult_source": sp.mult_source,
            "fee_basis": self.fee_basis,
        }
        self.fills.append(fill)
        return {"ok": True, "fill": fill}

    # ── 估值 ──────────────────────────────────────────────

    def mark_short(self, code: str, px: float) -> None:
        sp = self.shorts.get(code)
        if sp is not None and px and px > 0:
            sp.mark_px = float(px)

    def mark_etf(self, underlying: str, px: float) -> None:
        h = self.etf.get(underlying)
        if h is not None and px and px > 0:
            h.mark = float(px)

    def short_liability(self) -> float:
        """义务仓负债 = 按现价买回的成本（未 mark 的用卖出价，浮盈为 0）。"""
        return sum(s.qty * s.mult * (s.mark_px or s.entry_px) for s in self.shorts.values())

    def etf_value(self) -> float:
        return sum(h.qty * (h.mark or h.cost_basis) for h in self.etf.values())

    def equity(self) -> float:
        return self.cash + self.etf_value() - self.short_liability()

    def unrealized(self) -> float:
        return (sum(s.unrealized() for s in self.shorts.values())
                + sum(h.unrealized() for h in self.etf.values()))

    def realized(self) -> float:
        """已实现盈亏 = 已平仓 / 已结算的 net（不含仍在仓的浮盈）。"""
        return sum(float(f.get("realized") or 0.0) for f in self.fills
                   if f.get("action") in ("buy_close", "assign", "settle_otm"))

    def open_entry_fees(self) -> float:
        """未平仓合约已付的开仓手续费（浮盈里不含它，但现金里已经扣了）。"""
        return sum(s.entry_fee for s in self.shorts.values())

    # ── 资金循环效率（B1 spec 四指标） ─────────────────────

    def record_day(self, day: str, *, is_trading_day: bool = True) -> dict | None:
        """记录某交易日收盘时的资金占用（同一 day 幂等覆盖，按日期排序）。"""
        d = str(day or "")[:10]
        if not d or not is_trading_day:
            return None
        row = {
            "day": d,
            "collateral": _round2(self.collateral_locked()),
            "shorts": len(self.shorts),
            "equity": _round2(self.equity()),
        }
        for i, r in enumerate(self.day_log):
            if str(r.get("day") or "")[:10] == d:
                self.day_log[i] = row
                return row
        self.day_log.append(row)
        self.day_log.sort(key=lambda r: str(r.get("day") or ""))
        return row

    def cycle_stats(self, trading_days: list[str] | None = None,
                    day_quality: dict | None = None) -> dict:
        """资金循环效率四指标：holding_days / collateral_days / idle_days / reopen_gap。

        口径（写死）：
        - ``holding_days``：已平仓（buy_close/assign/settle_otm）逐笔持有天数；
          ``trading_days`` 给了就按交易日序号差（研究口径），否则退回自然日并标 basis。
        - ``collateral_days``：``Σ day_log.collateral``（元·天），即 ∫担保 dt 的日级积分。
        - ``idle_days``：``day_log`` 中担保占用为 0 的交易日数（只数交易日）。
        - ``reopen_gap``：同一标的前一笔平仓到下一笔开仓的间隔（天，同上 basis）。

        ``day_quality``（可选，回放侧日级探针给的分类）
        ------------------------------------------------
        - ``eligible`` / ``no_candidate`` / ``no_option`` / ``signal`` / ``prem_gate``：
          交易日字符串列表（``prem_gate`` = 当日有合约、但全被 G2 最小权利金门拦下）。
        - 给了就额外输出 ``eligible_days`` / ``idle_days_eligible`` / ``idle_rate_eligible_pct``
          等字段：**空仓率的分母只算「存在合规候选」的交易日**。不这么做的话，期权数据
          覆盖之前的日子（没有可选合约）会被算成「空仓」，把空仓率抬到接近 100% ——
          那是数据边界，不是策略行为。
        - 不给（实时账本走这条）就置 ``None``，不猜、不静默填 0。
        """
        from statistics import median

        def _d(ts: str) -> str:
            return str(ts or "")[:10]

        tdays = [str(d)[:10] for d in (trading_days or []) if str(d)[:10]]
        idx = {d: i for i, d in enumerate(sorted(set(tdays)))}
        basis = "trading" if idx else "calendar"

        def _span(a: str, b: str) -> float | None:
            da, db = _d(a), _d(b)
            if not da or not db:
                return None
            if idx and da in idx and db in idx:
                return float(idx[db] - idx[da])
            try:
                from datetime import date
                y1, m1, d1 = (int(x) for x in da.replace("/", "-").split("-"))
                y2, m2, d2 = (int(x) for x in db.replace("/", "-").split("-"))
                return float((date(y2, m2, d2) - date(y1, m1, d1)).days)
            except (ValueError, TypeError):
                return None

        holds: list[float] = []
        gaps: list[float] = []
        open_since: dict[str, str] = {}
        last_exit: dict[str, str] = {}
        for f in self.fills:
            act = f.get("action")
            code = str(f.get("code") or "")
            und = str(f.get("underlying") or "")
            ts = str(f.get("ts") or "")
            if act == "sell_open":
                prev = last_exit.get(und)
                if prev:
                    g = _span(prev, ts)
                    if g is not None and g >= 0:
                        gaps.append(g)
                open_since[code] = ts
            elif act in ("buy_close", "assign", "settle_otm"):
                since = open_since.pop(code, str(f.get("hold_ts") or ""))
                if since:
                    h = _span(since, ts)
                    if h is not None and h >= 0:
                        holds.append(h)
                last_exit[und] = ts

        def _agg(xs: list[float]) -> dict:
            return {
                "n": len(xs),
                "sum": round(sum(xs), 2),
                "mean": round(sum(xs) / len(xs), 4) if xs else None,
                "median": round(median(xs), 4) if xs else None,
                "max": round(max(xs), 2) if xs else None,
            }

        coll = [float(r.get("collateral") or 0.0) for r in self.day_log]
        idle_rows = {_d(r.get("day")) for r in self.day_log
                     if float(r.get("collateral") or 0.0) <= 0
                     and int(r.get("shorts") or 0) == 0}
        out = {
            "basis": basis,
            "observed_days": len(self.day_log),
            "holding_days": _agg(holds),
            "collateral_days": round(sum(coll), 2),
            "collateral_days_unit": "元·天",
            "idle_days": len(idle_rows),
            "reopen_gap_days": _agg(gaps),
        }
        if day_quality is None:
            out.update({"eligible_days": None, "no_candidate_days": None,
                        "no_option_days": None, "signal_days": None,
                        "prem_gate_days": None,
                        "idle_days_eligible": None, "idle_rate_eligible_pct": None})
            return out

        def _days(key: str) -> set[str]:
            return {x for x in (_d(v) for v in (day_quality.get(key) or [])) if x}

        elig = _days("eligible")
        idle_in_elig = len(elig & idle_rows)
        out.update({
            "eligible_days": len(elig),
            "no_candidate_days": len(_days("no_candidate")),
            "prem_gate_days": len(_days("prem_gate")),
            "no_option_days": len(_days("no_option")),
            "signal_days": len(_days("signal")),
            "idle_days_eligible": idle_in_elig,
            "idle_rate_eligible_pct": (round(idle_in_elig / len(elig) * 100.0, 1)
                                       if elig else None),
        })
        return out

    def check_consistency(self, tol: float = 0.02) -> dict:
        """``equity − initial == 已实现 + 浮盈 − 在仓开仓费`` 的自检（不参与决策）。

        在仓合约的 ``entry_fee`` 已经从现金里扣掉，而 ``unrealized()`` 是从
        ``entry_px`` 起算的净额（不含费），所以等式里要单独减掉这一项。
        """
        lhs = self.equity() - self.initial_cash
        rhs = self.realized() + self.unrealized() - self.open_entry_fees()
        return {"ok": abs(lhs - rhs) <= max(tol, abs(lhs) * 1e-9),
                "equity_minus_initial": round(lhs, 4),
                "realized_plus_unrealized": round(rhs, 4),
                "diff": round(lhs - rhs, 4)}

    # ── 输出 ──────────────────────────────────────────────

    def snapshot(self) -> dict:
        return {
            "initial_cash": _round2(self.initial_cash),
            "cash": _round2(self.cash),
            "available_cash": _round2(self.available_cash()),
            "collateral_locked": _round2(self.collateral_locked()),
            "etf_value": _round2(self.etf_value()),
            "short_liability": _round2(self.short_liability()),
            "equity": _round2(self.equity()),
            "realized": _round2(self.realized()),
            "unrealized": _round2(self.unrealized()),
            "fee_basis": self.fee_basis,
            "fee_open": round(float(self.fee_open), 4),
            "fee_close": round(float(self.fee_close), 4),
            "mult_default": int(self.mult),
            "return_pct": round((self.equity() / self.initial_cash - 1.0) * 100.0, 4),
            "shorts": [s.to_dict() for s in self.shorts.values()],
            "etf": [h.to_dict() for h in self.etf.values()],
            "fills": len(self.fills),
        }

    # ── 持久化（跨重启恢复，供 runner 落盘用） ─────────────

    def to_state(self) -> dict:
        """可完整反解的账本状态（与 ``snapshot()`` 不同：不含派生字段）。"""
        return {
            "version": 1,
            "initial_cash": float(self.initial_cash),
            "cash": float(self.cash),
            "mult": int(self.mult),
            "tick": float(self.tick),
            "fee_open": float(self.fee_open),
            "fee_close": float(self.fee_close),
            "fee_basis": self.fee_basis,
            "mult_by_code": {str(k): int(v) for k, v in self.mult_by_code.items()},
            "mult_source_by_code": {str(k): str(v)
                                    for k, v in self.mult_source_by_code.items()},
            "day_log": [dict(r) for r in self.day_log],
            "fee_exercise_ratio": float(self.fee_exercise_ratio),
            "shorts": [
                {"code": s.code, "underlying": s.underlying, "strike": s.strike,
                 "expiry": s.expiry, "qty": s.qty, "entry_px": s.entry_px,
                 "entry_ts": s.entry_ts, "mult": s.mult,
                 "mult_source": s.mult_source, "entry_fee": s.entry_fee,
                 "mark_px": s.mark_px, "reason": s.reason}
                for s in self.shorts.values()
            ],
            "etf": [
                {"underlying": h.underlying, "qty": h.qty, "cost_basis": h.cost_basis,
                 "since": h.since, "mark": h.mark}
                for h in self.etf.values()
            ],
            "fills": list(self.fills),
        }

    @classmethod
    def from_state(cls, state: dict | None) -> "PaperLedger":
        """从 ``to_state()`` 的输出恢复。残缺/非法的行跳过（不拿猜测补仓）。"""
        st = state if isinstance(state, dict) else {}
        _fee_open = float(st.get("fee_open") if st.get("fee_open") is not None
                          else FEE_OPEN_MEASURED)
        _fee_close = float(st.get("fee_close") if st.get("fee_close") is not None
                           else FEE_CLOSE_MEASURED)
        # 旧状态（PR1/PR2 时期）未标 basis：费用不是实测口径就如实标 legacy，
        # 不得睁眼标 measured —— 不同 basis 的结果以后不可相减。
        _basis = st.get("fee_basis")
        if not _basis:
            _basis = (FEE_BASIS_MEASURED
                      if (_fee_open == FEE_OPEN_MEASURED
                          and _fee_close == FEE_CLOSE_MEASURED)
                      else FEE_BASIS_LEGACY)
        ledger = cls(
            initial_cash=float(st.get("initial_cash") or SIM_CAPITAL_BASELINE),
            cash=float(st.get("cash") or 0.0),
            mult=int(st.get("mult") or DEFAULT_MULT),
            tick=float(st.get("tick") if st.get("tick") is not None else DEFAULT_TICK),
            fee_open=_fee_open,
            fee_close=_fee_close,
            fee_basis=str(_basis),
            fee_exercise_ratio=float(st.get("fee_exercise_ratio")
                                     if st.get("fee_exercise_ratio") is not None
                                     else FEE_EXERCISE_RATIO),
        )
        for code, m in (st.get("mult_by_code") or {}).items():
            try:
                mv = int(m)
            except (TypeError, ValueError):
                continue
            if mv > 0:
                ledger.mult_by_code[str(code)] = mv
        for code, s in (st.get("mult_source_by_code") or {}).items():
            ledger.mult_source_by_code[str(code)] = str(s)
        for row in (st.get("day_log") or []):
            if isinstance(row, dict) and row.get("day"):
                ledger.day_log.append(dict(row))
        ledger.day_log.sort(key=lambda r: str(r.get("day") or ""))
        for row in st.get("shorts") or []:
            try:
                sp = ShortPut(
                    code=str(row["code"]), underlying=str(row.get("underlying") or ""),
                    strike=float(row["strike"]), expiry=str(row["expiry"]),
                    qty=int(row["qty"]), entry_px=float(row["entry_px"]),
                    entry_ts=str(row.get("entry_ts") or ""),
                    mult=int(row.get("mult") or ledger.mult),
                    mult_source=str(row.get("mult_source") or "legacy_state"),
                    entry_fee=float(row.get("entry_fee") or 0.0),
                    mark_px=float(row.get("mark_px") or 0.0),
                    reason=str(row.get("reason") or ""),
                    dte_calendar=int(row.get("dte_calendar") or 0),
                    dte_trading=int(row.get("dte_trading") or 0),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if sp.qty > 0 and sp.strike > 0:
                ledger.shorts[sp.code] = sp
        for row in st.get("etf") or []:
            try:
                h = EtfHolding(
                    underlying=str(row["underlying"]), qty=float(row["qty"]),
                    cost_basis=float(row["cost_basis"]),
                    since=str(row.get("since") or ""),
                    mark=float(row.get("mark") or 0.0),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if h.qty > 0:
                ledger.etf[h.underlying] = h
        for row in st.get("fills") or []:
            if isinstance(row, dict):
                ledger.fills.append(dict(row))
        return ledger


def fee_of_premium(px: float, qty: int, mult: int = DEFAULT_MULT,
                   fee_open: float = FEE_OPEN_MEASURED) -> float:
    """卖出开仓手续费：按张计（实测口径 = 0.00 元/张）。

    OKX 线的教训是「费用口径错了整批结论作废」；A 股卖方实测卖开 0.00、买平 1.70
    （持仓单为裸单样本，2026-11-29），所以这里默认取实测值。历史库里的 "1.2"
    是早期假设值，只能作保守档（``FEE_BASIS_CONSERVATIVE``）并列对照，不得当实付。
    """
    return float(fee_open) * int(qty)
