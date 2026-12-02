"""A 股 ETF 期权模拟账本的决策规则（纯函数，无 IO、无状态）。

与 ``paper_ledger.py`` 分工：那边只管记账，这边只管「选哪张、什么时候平」。
两者都不碰网络，行情由 runner（实时）或回放脚本（历史）喂进来 —— 这样同一套
规则既能在历史数据上自测，也能在实时行情上推进，不会出现「回测一套、实盘
另一套」。

规则口径对齐 QMT 脚本 v5_6（2026-11-22 回测基线）
------------------------------------------------
- 信号：1m TD 买9 首穿（``setup_buy`` 从 <9 到 ≥9），按交易日切分；
- 选档：到期窗口 [min_dte, max_dte] → 虚值 ≥``min_distance_pct`` → bid>0
  → 净权利金 > 0 → 按**净收益率**降序取第一张；
- 出场：权利金回落到 ``take_profit_pct`` 即买回；``dte <= force_close_dte``
  一律强平（宁少赚不接货）；到期按结算价处理（ledger 那边做）。

出场的**判定实现**已抽到 :mod:`nanobot_quant.ashare.exit_rules`（P1.5
出口规则注册表）—— 本模块的 ``should_close`` / ``should_close_high9``
只是「按臂取规则列表 + 构造上下文」的薄封装，保证账本、前向记录器、
单测走的是同一份判定代码。

净收益率分母是**担保额** ``strike × mult``（接货时真正占用的那笔钱），不是
权利金本身 —— 口径错了排序就会挑到最贵的而不是最划算的。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional, Sequence

from .paper_profiles import PICK_MODES
from .exit_rules import (
    DTE_BASES,
    ExitContext,
    apply_exit_rules,
    days_to_expiry,          # noqa: F401  re-export：保持历史导入路径可用
    dte_basis_of,
    dte_by_basis,
    dte_pair,
    rules_for_arm,
)
from .paper_ledger import (
    FEE_BASIS_CONSERVATIVE,
    FEE_BASIS_MEASURED,
    FEE_CLOSE_MEASURED,
    FEE_OPEN_MEASURED,
    fees_for_basis,
)

DEFAULT_MULT = 10_000
# 兼容旧引用名：现在指「实测口径」，不再代表 1.2（旧假设值见 paper_ledger）
FEE_OPEN_PER_CONTRACT = FEE_OPEN_MEASURED
FEE_CLOSE_PER_CONTRACT = FEE_CLOSE_MEASURED

# 单边 tick 价差近似（元/张）：2026-11-22 盘口实测虚值/ATM 1–3 tick，取下界。
# 账本成交价按「卖出吃 bid(=close−tick)、买回吃 ask(=close+tick)」记账，故**往返**
# 成本里含 2 个 tick。510500 的真实 tick 是 1.018 元/张（0.0001×10180），这里按
# 1.0 近似——误差 1.8%，比盘口样本本身的离散度小一个量级。
TICK_COST_YUAN = 1.0


@dataclass
class PaperParams:
    """模拟账本的规则参数（默认值 = QMT v5_6 基线）。"""

    # 选档
    min_dte: int = 6                 # 开仓最短剩余天数（force_close_dte 之上一档才有意义）
    max_dte: int = 35                # 最长剩余天数（更远期流动性差、占用资金久）
    dte_basis: str = "calendar"      # DTE 口径：calendar（默认，零行为变化）/ trading（工作日近似，B1 研究基准）
    min_distance_pct: float = 5.0    # 虚值硬过滤：strike <= spot × (1 − 5%)
    band_pct: float = 12.0           # 候选扫描带（spot ± 12%，与盘口采集口径一致）
    # G2 最小权利金门（2026-12-01 移植自 QMT v5_6 的 prem 门）：
    # 净权利金 ÷ 往返成本 >= N 才允许开仓；0 = 关（默认，零行为变化）。
    # 往返成本 = 往返手续费 + 2×tick（与账本实际扣减同源），见 ``round_trip_cost``。
    # 这里只做**功能**；N 取多少（QMT 预设 P1=0 / P2=3 / P3=4）留给参数优化阶段裁决。
    min_premium_ratio: float = 0.0
    # 张数
    max_per_underlying: int = 3
    max_total: int = 6
    # 同浪门（一次持仓周期每标的只开 1 张）：2026-12-02 用户决定默认关闭。
    # 关闭后 max_per_underlying 才真正生效（否则「有仓即禁开」把同标的并发压到 1 张）。
    max_per_wave: int = 0            # 0 = 关闭（默认）；>0 = 每浪每标的最多 N 张
    # 状态过滤（P3 / S2）：ADX14 滞回三态里 **U（趋势上行）时禁开新仓**。
    # 只拦 BUY，不碰出场；状态取「截至决策时刻已完成」的最后一根 15m bar，
    # 判定复用 ``modelb_forward.state_series``（交易时段栅格 v2），不另写一套。
    # 默认 False = 零行为变化；数据不足时 fail-open 并计 ``state_na``。
    state_filter: bool = False
    # B2「敲入后停新仓」障碍状态机（C203，2026-12-02 四项拍板，见 §33.90）：
    # 观察价 = ETF 1m bar 的 low，barrier = 该标的**最早未平批次**的行权价 K；
    # low <= K 记 knocked、之后 close >= K 记 recovered，**一浪内不可逆**，
    # 只有该标的全部空仓才回到 idle。只拦新开卖 Put，出场一律不受影响。
    # 默认 False = 零行为变化；实现见 :mod:`nanobot_quant.ashare.knock_in`。
    knock_in_filter: bool = False
    # 出场
    take_profit_pct: float = 50.0    # 权利金回落 50% 买回
    force_close_dte: int = 5         # DTE <= 5 强平（赚权利金的标的：宁可少赚也不接货）
    hold_n_days: int = 0             # 固定持有 N 个交易日买回；0 = 关（B1 基线不变）
    # 费用（双轨：实测 0.00/1.70；保守 1.20/1.70。选档用**往返**成本，不只用开仓费）
    fee_open: float = FEE_OPEN_MEASURED
    fee_close: float = FEE_CLOSE_MEASURED
    fee_basis: str = FEE_BASIS_MEASURED
    mult: int = DEFAULT_MULT
    # 选档口径（P1.6）：distance = 虚值 ≥min_distance_pct（默认、零行为变化）；
    # delta = 链行 |Δ| 落在 delta_target ± delta_band 内（需要链行带 delta，
    # 历史段由 option_chain.attach_deltas 现算、实时段由快照带出）。
    pick_mode: str = "distance"
    delta_target: float = 0.25
    delta_band: float = 0.04
    # 标的 → profile 名（P1.6 标的层分层）；空 = 全部走默认 profile。
    profile_map: dict = field(default_factory=dict)

    @property
    def fee_round_trip(self) -> float:
        """往返手续费（元/张）——选档与 breakeven 必须用往返值，不能只用开仓费。"""
        return float(self.fee_open) + float(self.fee_close)

    @property
    def round_trip_cost(self) -> float:
        """往返成本（元/张）= 往返手续费 + 2 × 单边 tick。

        与账本记账同源：卖出吃 bid（=close−tick）、买回吃 ask（=close+tick），
        所以往返真实摩擦是 2 个 tick；G2 权利金门必须按这个数算，不能只拿手续费比。
        """
        return self.fee_round_trip + 2.0 * TICK_COST_YUAN

    def premium_ratio_of(self, net_prem: float) -> Optional[float]:
        """净权利金 ÷ 往返成本（倍数）。成本非正 → None（调用方 fail-closed）。"""
        cost = self.round_trip_cost
        if cost <= 0:
            return None
        return float(net_prem) / cost

    @classmethod
    def from_fee_basis(cls, basis: str, **kw) -> "PaperParams":
        """按费用基准构造参数（未知 basis fail-closed，不静默回落）。"""
        fo, fc = fees_for_basis(basis)
        return cls(fee_open=fo, fee_close=fc, fee_basis=str(basis), **kw)

    def __post_init__(self) -> None:
        if str(self.fee_basis) not in (FEE_BASIS_MEASURED, FEE_BASIS_CONSERVATIVE):
            raise ValueError(
                f"未知 fee_basis={self.fee_basis!r}，可选："
                f"{FEE_BASIS_MEASURED} / {FEE_BASIS_CONSERVATIVE}")
        if self.min_dte <= self.force_close_dte:
            raise ValueError(
                f"min_dte({self.min_dte}) 必须大于 force_close_dte("
                f"{self.force_close_dte})，否则开仓当根就会被 DTE 强平"
            )
        if int(self.hold_n_days or 0) < 0:
            raise ValueError(f"hold_n_days={self.hold_n_days} 非法，须 >= 0（0 = 关）")
        if str(self.dte_basis) not in DTE_BASES:
            raise ValueError(
                f"未知 dte_basis={self.dte_basis!r}，可选：" + " / ".join(DTE_BASES))
        if str(self.pick_mode) not in PICK_MODES:
            raise ValueError(
                f"未知 pick_mode={self.pick_mode!r}，可选：" + " / ".join(PICK_MODES))
        if str(self.pick_mode) == "delta":
            if not (0 < float(self.delta_target) < 1):
                raise ValueError(
                    f"delta_target={self.delta_target} 须在 (0,1)（|Δ| 口径）")
            if not (0 <= float(self.delta_band) < 1):
                raise ValueError(f"delta_band={self.delta_band} 须在 [0,1)")
        if not isinstance(getattr(self, "profile_map", None), dict):
            raise ValueError(
                "profile_map 必须是 {标的: profile 名} 字典（收到 "
                f"{type(self.profile_map).__name__}）")
        # 早校验：未登记的 profile 名在参数构造时 fail-closed，而不是跑完一轮
        # 回放才发现（静默按旧口径跑是本项目最忌讳的失败模式）。
        from .paper_profiles import resolve as _resolve_profile
        for _sym, _name in (self.profile_map or {}).items():
            _resolve_profile(_name)
        try:
            ratio = float(self.min_premium_ratio)
        except (TypeError, ValueError):
            raise ValueError(
                f"min_premium_ratio={self.min_premium_ratio!r} 非法，"
                "须是 0–20 的数字（0 = 关）")
        if ratio < 0 or ratio > 20:
            raise ValueError(
                f"min_premium_ratio={self.min_premium_ratio!r} 越界，须在 0–20（0 = 关）")
        # 0 = 关闭；负数会被 `> 0` 判定当「关」静默生效 —— 非法值在入口报错。
        if not 0 <= int(self.max_per_wave or 0) <= 10:
            raise ValueError(
                f"max_per_wave={self.max_per_wave!r} 非法，可选 0（关）或 1–10")
        # 布尔旗标：从 JSON/表单进来可能是 "false"/"0" 这类字符串，
        # ``bool("false")`` 为 True —— 统一在这里归一，避免闸门被静默打开。
        if isinstance(self.state_filter, str):
            self.state_filter = self.state_filter.strip().lower() in {
                "1", "true", "yes", "on"}
        else:
            self.state_filter = bool(self.state_filter)
        if isinstance(self.knock_in_filter, str):
            self.knock_in_filter = self.knock_in_filter.strip().lower() in {
                "1", "true", "yes", "on"}
        else:
            self.knock_in_filter = bool(self.knock_in_filter)


# ``days_to_expiry`` 的唯一实现在 exit_rules（上面 import + re-export）：
# 历史调用方 ``from .paper_strategy import days_to_expiry`` 保持不变，
# 但不得在这里再定义一份——两套天数计算必然漂移。


def net_premium(bid: float, mult: int = DEFAULT_MULT,
                fee: float = FEE_OPEN_MEASURED + FEE_CLOSE_MEASURED) -> float:
    """卖出一张的净权利金（元）= bid × 面值 − 往返手续费。"""
    return float(bid) * mult - float(fee)


def net_yield_pct(strike: float, bid: float, mult: int = DEFAULT_MULT,
                  fee: float = FEE_OPEN_MEASURED + FEE_CLOSE_MEASURED) -> float:
    """净收益率（%）= 净权利金 ÷ 担保额 × 100。"""
    collateral = float(strike) * mult
    if collateral <= 0:
        return 0.0
    return net_premium(bid, mult, fee) / collateral * 100.0


def rank_puts(chain: list[dict], spot: float, today: date,
              params: PaperParams | None = None,
              stats: dict | None = None, *,
              exclude_codes: set[str] | None = None) -> list[dict]:
    """全部通过选档过滤的卖出 put 候选，按净收益率降序（同分保持入参顺序）。

    这是选档规则的**唯一实现** —— ``pick_put()`` 只是取它的第一项，页面
    工作台与模拟账本共用同一份，避免「页面看到的候选 ≠ 账本会买的」。

    ``chain`` 元素需含：``code`` / ``underlying`` / ``strike`` / ``expiry`` /
    ``bid``（缺失或非正会被跳过）。函数不修改入参，返回项带 ``dte``（生效口径）/
    ``dte_calendar`` / ``dte_trading`` / ``dte_basis`` / ``net_premium`` /
    ``net_yield_pct`` —— 两套 DTE 都带出来，方便台账双记与事后核对。

    ``min_premium_ratio`` > 0 时启用 G2 最小权利金门（净权利金 ÷ 往返成本 ≥ N）。
    被这道门拦掉的档位不计入返回列表，但**计入** ``stats["prem_gate"]``（可选出参，
    调用方把它写进拒绝统计/报告，不静默）。启用时返回项额外带 ``premium_ratio`` /
    ``round_trip_cost``，页面据此把「差多少倍」显示出来。

    ``exclude_codes`` = 已有持仓的合约代码集合，这些合约**在通过全部过滤后**才被
    剔除——先过滤再排除，才能把「本来会选它、只因已持仓才跳过」计入
    ``stats["held_pass"]``，从而在无候选时区分「同合约已持仓」（换个合约就能叠仓）
    与「市场真没货」。同一标的有多个可卖合约（不同 strike / 到期），叠仓本该换
    合约；旧实现不排除已持仓 ⇒ 每次都选回同一个最优档、叠仓永远失败。页面工作台
    不传该参数，行为不变。
    """
    p = params or PaperParams()
    if not chain or not spot or spot <= 0:
        return []
    gate = float(p.min_premium_ratio or 0.0)
    rt_cost = float(p.round_trip_cost)
    delta_mode = str(p.pick_mode) == "delta"
    d_target = float(p.delta_target)
    d_band = float(p.delta_band)
    floor_strike = float(spot) * (1.0 - p.min_distance_pct / 100.0)
    band_abs = float(spot) * p.band_pct / 100.0
    out: list[tuple[float, int, dict]] = []
    for i, c in enumerate(chain):
        try:
            code = str(c.get("code") or "")
            strike = float(c.get("strike") or 0.0)
            bid = float(c.get("bid") or 0.0)
            expiry = str(c.get("expiry") or "")
        except (TypeError, ValueError):
            continue
        if not code or strike <= 0 or bid <= 0 or not expiry:
            continue
        try:
            dte_cal, dte_trd = dte_pair(expiry, today)
        except ValueError:
            continue
        basis = dte_basis_of(p)
        dte = dte_trd if basis == "trading" else dte_cal
        if dte < p.min_dte or dte > p.max_dte:
            continue
        if delta_mode:
            # |Δ| 选档：选档维度换成 delta，**虚值距离与扫描带不再参与**
            # （两套约束相交会把候选筛空，且无法归因是哪一道筛的）。
            dv = c.get("delta")
            if dv is None:
                if stats is not None:      # 缺 delta 必须计数，不静默当「没货」
                    stats["no_delta"] = int(stats.get("no_delta") or 0) + 1
                continue
            try:
                dabs = abs(float(dv))
            except (TypeError, ValueError):
                if stats is not None:
                    stats["no_delta"] = int(stats.get("no_delta") or 0) + 1
                continue
            if abs(dabs - d_target) > d_band + 1e-9:
                continue
        else:
            if strike > floor_strike:          # 距离不够（太靠近平价）→ 跳过
                continue
            if abs(strike - float(spot)) > band_abs:
                continue
        try:
            c_mult = int(c.get("mult") or p.mult)   # 逐合约乘数（510500 = 10,180）
        except (TypeError, ValueError):
            c_mult = int(p.mult)
        if c_mult <= 0:
            c_mult = int(p.mult)
        fee_rt = p.fee_round_trip          # 往返费用（实测 1.70；旧实现只扣开仓 1.2）
        np_ = net_premium(bid, c_mult, fee_rt)
        if np_ <= 0:                       # 扣费后不赚钱的合约一律排除（fail-closed）
            continue
        ratio = (np_ / rt_cost) if rt_cost > 0 else None
        if gate > 0 and (ratio is None or ratio < gate):
            if stats is not None:
                stats["prem_gate"] = int(stats.get("prem_gate") or 0) + 1
            continue
        y = net_yield_pct(strike, bid, c_mult, fee_rt)
        out.append((y, i, dict(c, dte=dte, dte_calendar=dte_cal, dte_trading=dte_trd,
                               dte_basis=basis, mult=c_mult, fee_round_trip=fee_rt,
                               round_trip_cost=round(rt_cost, 2),
                               premium_ratio=(round(ratio, 3) if ratio is not None else None),
                               net_premium=round(np_, 2),
                               net_yield_pct=round(y, 4))))
    # 降序、稳定：同分保持入参顺序 —— 与旧 pick_put 的「首个最大值」语义逐位一致
    out.sort(key=lambda t: (-t[0], t[1]))
    if exclude_codes:
        held = [t for t in out if str(t[2].get("code") or "") in exclude_codes]
        if held and stats is not None:
            # 计数口径：本来会通过过滤、只因已持仓被跳过的合约数（按调用累计）
            stats["held_pass"] = int(stats.get("held_pass") or 0) + len(held)
        out = [t for t in out if str(t[2].get("code") or "") not in exclude_codes]
    return [t[2] for t in out]


def pick_put(chain: list[dict], spot: float, today: date,
             params: PaperParams | None = None,
             stats: dict | None = None, *,
             exclude_codes: set[str] | None = None) -> dict | None:
    """从链上选一张卖出 put。返回带 ``net_yield_pct`` 的候选 dict，无合适则 None。

    ``exclude_codes`` 见 ``rank_puts``：传入已有持仓的合约代码，叠仓时自动换下一个
    合约（同一标的多档可卖），而不是反复选回同一档然后被「合约已有持仓」拒掉。
    """
    ranked = rank_puts(chain, spot, today, params, stats, exclude_codes=exclude_codes)
    return ranked[0] if ranked else None


def should_close(short: dict, mark_px: float, today: date,
                 params: PaperParams | None = None, *,
                 rules: Sequence[str] | None = None,
                 held_trading_days: int | None = None) -> tuple[bool, str]:
    """是否需要买回平仓（默认臂 A：止盈 → DTE 强平）。判定实现在 exit_rules。

    ``rules`` 给了就按它判（profile 用：接货持有要拿掉 DTE 强平），
    否则走臂 A 的规则表。

    到期由 ledger 的 ``settle_expiry`` 接管，这里不返回（到期日当天由调用
    方先判结算）。
    """
    p = params or PaperParams()
    ctx = ExitContext.from_short(short, mark_px, today, p,
                                 held_trading_days=held_trading_days)
    names = list(rules) if rules is not None else rules_for_arm(ARM_A)
    return apply_exit_rules(names, ctx)


# ── 出场臂（PR 3/5：D 方案 A/B 对照） ──────────────────────
#
# 两臂共用同一套入场规则与同一份行情，**只差止盈条件** —— 这样 A/B 的差异
# 能干净地归因到出场，而不是混进入场或选档的噪声里。

ARM_A = "A"
ARM_B = "B"
ARM_C = "C"
ARM_LABELS: dict[str, str] = {
    ARM_A: "止盈 50% / DTE 强平",
    ARM_B: "高9 + 浮盈 / DTE 强平（D 方案）",
    ARM_C: "固定持有 5 个交易日 / DTE 强平（Cycle Exit 对照臂）",
}
# 固定持有天数 = **人工预注册固定值**（用户 2026-12-01 裁决、沿用「一周左右
# 持有窗口」与 FORCE_CLOSE_DTE_N=5 同源），不是从回放结果里扫出来的最优值；
# 看到结果后要改必须显式预注册并递增 rule_version、重跑，不得就地调。
HOLD_N_DEFAULT = 5


def should_close_high9(short: dict, mark_px: float, today: date,
                       params: PaperParams | None = None, *,
                       sell_setup: int = 0,
                       entry_count: int = 9,
                       rules: Sequence[str] | None = None,
                       held_trading_days: int | None = None) -> tuple[bool, str]:
    """D 方案出场（臂 B）：TD 高9 **且该仓有毛浮盈**才买回；浮亏不主动平。

    与 :func:`should_close` 的唯一差别是止盈条件：不看权利金回落到多少，
    只看「高9 那一刻是否浮盈」。DTE 强平两臂都保留 —— 那是时间维度的结构性
    退出，不是止损（用户 2026-11-22 口径）；到期结算由 ledger 接管。

    ``sell_setup`` 传当前 bar 的 Sell Setup 计数（``≥ entry_count`` 视为高9）。
    **高9 不要求首穿**：同一累加周期内首次浮亏、后续浮盈也能平 —— 这正是
    「有浮盈就走」的意图（D 方案回测口径为计数 ≥9）。
    """
    p = params or PaperParams()
    ctx = ExitContext.from_short(short, mark_px, today, p,
                                 sell_setup=int(sell_setup or 0),
                                 entry_count=int(entry_count),
                                 held_trading_days=held_trading_days)
    names = list(rules) if rules is not None else rules_for_arm(ARM_B)
    return apply_exit_rules(names, ctx)


def is_expired(short: dict, today: date) -> bool:
    """是否已到期（到期日当天视为已到期、由账本接货或作废）。"""
    try:
        return days_to_expiry(str(short.get("expiry") or ""), today) <= 0
    except ValueError:
        return False


def can_open(shorts: list[dict], underlying: str,
             params: PaperParams | None = None) -> tuple[bool, str]:
    """张数额度门（per-underlying / total / per-wave 由调用方分别判断）。

    ``shorts`` 是当前所有 open 义务仓（dict 列表）。这里只判「标的上限」与
    「总量上限」，同浪计数需要持仓周期状态，留给调用方。
    """
    p = params or PaperParams()
    n_undl = sum(1 for s in shorts if s.get("underlying") == underlying)
    if n_undl >= p.max_per_underlying:
        return False, f"标的额度已满（{n_undl}/{p.max_per_underlying}）"
    if len(shorts) >= p.max_total:
        return False, f"总额度已满（{len(shorts)}/{p.max_total}）"
    return True, ""
