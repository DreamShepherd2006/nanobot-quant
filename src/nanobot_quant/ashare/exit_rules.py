"""出口规则注册表 —— 模型 B 的**唯一**出口实现（B1 spec v5.1-r5 之后的批次 P1.5）。

为什么要有这一层
----------------
公开出口规则必须能被独立写入参数文件 / 组合，而不是散落在
``paper_strategy`` 的 if/else 里。规格要求六条规则（§6 / C189）：

===============  ==========================================  ==================
规则              语义                                        当前状态
===============  ==========================================  ==================
``tp_pct``       权利金回落 ≥ ``take_profit_pct`` 买回        已接线（臂 A）
``dte_force``    剩余自然日 ≤ ``force_close_dte`` 强平        已接线（两臂）
``hold_n``       持有满 N 个交易日买回                        已实现、默认关
``high9_profit`` TD 高9 且该仓浮盈才买回                     已接线（臂 B）
``state_exit``   市场状态退出（模型 B · B2 批次）             未启用（无状态输入）
``spread_exit``  价差保护退出（模型 B · B3 批次）             未启用（无长腿）
===============  ==========================================  ==================

约束（P1.5 的核心）
-------------------
1. **账本与前向记录器共用本模块**，不得各自再写一套出口判断。模拟账本
   （``paper_replay`` / ``paper_runner``）走 :func:`apply_exit_rules`；
   前向记录器的固定持有结算走 :func:`horizon_exit`（``settle_outcomes`` 调它）。
2. 每条规则都是纯函数 ``fn(ctx) -> (bool, reason)``：只看传进来的快照，
   不做 IO、不持有状态 —— 所以历史回放 / 实时推进 / 单测喂同一份输入。
3. **未启用的规则 fail-closed**：``apply_exit_rules`` 被显式请求到未启用
   规则时抛 :class:`ExitRuleUnavailable`，绝不静默返回「未触发」。手工把
   参数配到还不存在的能力上必须报错，而不是变成一条永远不生效的死规则。

语义一致性
----------
- 剩余天数一律 :func:`days_to_expiry`（自然日），与 QMT 脚本 ``_dte`` 同口径；
  ``dte_force`` 是时间维度的结构性退出，**不是止损**（用户 2026-11-22 口径）。
- ``hold_n`` 与 ``horizon_exit`` 是同一个语义的两种用法（前者按持仓计数判定、
  后者给出结算日）：都是从入场日起数第 N 个**交易日**。两者共用
  :func:`entry_index` 找入场日，避免「回放数一天、记录器数一天」的分叉。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Callable, Sequence

if TYPE_CHECKING:                     # 只为类型提示，运行期不 import（避免循环依赖）
    from .paper_strategy import PaperParams

# 出口规则可被显式请求但尚未启用时抛这个，不静默降级
class ExitRuleUnavailable(RuntimeError):
    """请求了尚未启用的出口规则（模型 B · B2/B3 批次）。"""


def days_to_expiry(expiry: str | date, today: date) -> int:
    """剩余自然日。``expiry`` 支持 ``"YYYYMMDD"`` 与 ``date``。

    本文件是唯一实现，``paper_strategy.days_to_expiry`` 只是 re-export。
    """
    if isinstance(expiry, date):
        d = expiry
    else:
        s = str(expiry).strip()
        d = datetime.strptime(s, "%Y%m%d").date()
    return (d - today).days


# ── 上下文 ────────────────────────────────────────────────


@dataclass
class ExitContext:
    """一条义务仓在某根 bar 上的出场判定输入（纯数据快照）。

    只有 ``params`` 是对象（参数集），其余都是标量 —— 便于测试直接构造，
    也便于调用方从台账 dict 一次性摊平。
    """

    params: "PaperParams"
    entry_px: float = 0.0          # 卖出开仓价（权利金，元/份）
    mark_px: float = 0.0           # 当前权利金（买回成本）
    spot: float = 0.0              # 标的现价（部分规则用，如 state/spread）
    expiry: str = ""               # "YYYYMMDD"
    today: date | None = None
    sell_setup: int = 0            # TD Sell Setup 计数（high9_profit 用）
    entry_count: int = 9           # 高9 阈值
    held_trading_days: int | None = None   # 已持有交易日数（hold_n 用；None=未提供）
    state: str | None = None       # 市场状态 U/D/R（state_exit 用，B2）
    spread_width: float | None = None      # 价差宽度（spread_exit 用，B3）

    @classmethod
    def from_short(cls, short: dict, mark_px: float, today: date,
                   params: "PaperParams", **kw: Any) -> "ExitContext":
        """从台账/持仓 dict 构造（``short`` 是 ``to_dict()`` 的产物）。"""
        return cls(
            params=params,
            entry_px=float(short.get("entry_px") or 0.0),
            mark_px=float(mark_px or 0.0),
            expiry=str(short.get("expiry") or ""),
            today=today,
            **kw,
        )


# ── 六条规则（纯函数） ─────────────────────────────────────


def rule_tp_pct(ctx: ExitContext) -> tuple[bool, str]:
    """权利金回落到 ``take_profit_pct`` 即买回（臂 A 的止盈）。"""
    p = ctx.params
    if ctx.entry_px > 0 and ctx.mark_px > 0:
        drop_pct = (ctx.entry_px - ctx.mark_px) / ctx.entry_px * 100.0
        if drop_pct >= p.take_profit_pct:
            return True, f"take_profit: 权利金回落 {drop_pct:.1f}%"
    return False, ""


def rule_dte_force(ctx: ExitContext) -> tuple[bool, str]:
    """DTE ≤ ``force_close_dte`` 一律强平（宁少赚不接货）。"""
    p = ctx.params
    try:
        dte = days_to_expiry(str(ctx.expiry or ""), ctx.today)
    except ValueError:
        return False, ""
    if dte <= p.force_close_dte:
        return True, f"dte_force: 剩余 {dte} 天 ≤ {p.force_close_dte}"
    return False, ""


def rule_high9_profit(ctx: ExitContext) -> tuple[bool, str]:
    """D 方案（臂 B）：TD 高9 **且该仓有毛浮盈**才买回；浮亏不主动平。

    高9 **不要求首穿** —— 同一累加周期内先浮亏、后浮盈也能平，这正是
    「有浮盈就走」的意图（D 方案回测口径为计数 ≥9）。
    """
    if (int(ctx.sell_setup or 0) >= int(ctx.entry_count)
            and ctx.entry_px > 0 and 0 < ctx.mark_px < ctx.entry_px):
        drop_pct = (ctx.entry_px - ctx.mark_px) / ctx.entry_px * 100.0
        return True, f"high9_profit: 高9 + 浮盈 {drop_pct:.1f}%"
    return False, ""


def rule_hold_n(ctx: ExitContext) -> tuple[bool, str]:
    """持有满 N 个交易日买回（固定持有期基线）。

    ``hold_n_days <= 0`` = 关闭（与项目「0 = 关」惯例一致，且必须显式判
    ``is None`` 再夹取 —— ``x or 0`` 会把合法值 0 吞成默认值）。
    调用方未提供 ``held_trading_days`` 时 fail-closed 抛错：静默返回
    「未触发」会让配了 hold_n 的臂永远不平仓。
    """
    n = getattr(ctx.params, "hold_n_days", 0)
    n = 0 if n is None else int(n)
    if n <= 0:
        return False, ""
    if ctx.held_trading_days is None:
        raise ValueError(
            "hold_n 需要 held_trading_days（调用方未提供）；"
            "不提供就配 hold_n 会让该臂永不触发平仓")
    held = int(ctx.held_trading_days)
    if held >= n:
        return True, f"hold_n: 持有 {held} 个交易日 ≥ {n}"
    return False, ""


def rule_state_exit(ctx: ExitContext) -> tuple[bool, str]:
    """市场状态退出（模型 B · B2 批次）—— 未启用。"""
    raise ExitRuleUnavailable(
        "state_exit 属模型 B · B2 批次，尚未启用；当前可用规则："
        + " / ".join(sorted(EXIT_RULES)))


def rule_spread_exit(ctx: ExitContext) -> tuple[bool, str]:
    """价差保护退出（模型 B · B3 批次）—— 未启用。"""
    raise ExitRuleUnavailable(
        "spread_exit 属模型 B · B3 批次，尚未启用；当前可用规则："
        + " / ".join(sorted(EXIT_RULES)))


# ── 注册表 ────────────────────────────────────────────────

ExitFn = Callable[[ExitContext], "tuple[bool, str]"]

EXIT_RULES: dict[str, dict[str, Any]] = {
    "tp_pct": {
        "fn": rule_tp_pct, "label": "权利金回落止盈",
        "available": True, "batch": "B1",
    },
    "dte_force": {
        "fn": rule_dte_force, "label": "DTE 强平",
        "available": True, "batch": "B1",
    },
    "hold_n": {
        "fn": rule_hold_n, "label": "固定持有 N 个交易日",
        "available": True, "batch": "B1",
    },
    "high9_profit": {
        "fn": rule_high9_profit, "label": "高9 + 浮盈",
        "available": True, "batch": "B1",
    },
    "state_exit": {
        "fn": rule_state_exit, "label": "市场状态退出",
        "available": False, "batch": "B2",
    },
    "spread_exit": {
        "fn": rule_spread_exit, "label": "价差保护退出",
        "available": False, "batch": "B3",
    },
}

# 两臂 = 注册表里两条规则列表（顺序即优先级）。新增臂只加一行，不改判定代码。
ARM_RULES: dict[str, list[str]] = {
    "A": ["tp_pct", "dte_force"],
    "B": ["high9_profit", "dte_force"],
}


def apply_exit_rules(names: Sequence[str], ctx: ExitContext) -> tuple[bool, str]:
    """按给定顺序求值，**首个触发**即返回 ``(True, reason)``；都不触发返回 ``(False, "")``。

    未知规则名 → ``KeyError`` 并列出可选值；未启用规则 → :class:`ExitRuleUnavailable`。
    两者都是 fail-closed：不静默忽略拼错的规则名。
    """
    for name in names:
        rule = EXIT_RULES.get(str(name))
        if rule is None:
            raise KeyError(
                f"未知出口规则 {name!r}；可选：{' / '.join(sorted(EXIT_RULES))}")
        if not rule["available"]:
            raise ExitRuleUnavailable(
                f"出口规则 {name!r}（{rule['label']}）属 {rule['batch']} 批次，"
                f"尚未启用；当前可用："
                + " / ".join(k for k, v in EXIT_RULES.items() if v["available"]))
        ok, why = rule["fn"](ctx)
        if ok:
            return True, why
    return False, ""


def rules_for_arm(arm: str) -> list[str]:
    """臂名 → 规则列表；未知臂 fail-closed（新增臂必须显式注册）。"""
    key = str(arm or "").upper()
    if key not in ARM_RULES:
        raise KeyError(f"未知出场臂 {arm!r}；可选：{' / '.join(sorted(ARM_RULES))}")
    return list(ARM_RULES[key])


# ── 固定持有期的交易日结算（记录器与账本共用） ───────────


def entry_index(days: Sequence[Sequence[Any]], entry_day: str) -> int | None:
    """在升序日线序列里找入场日下标；找不到返回 ``None``（= 数据未覆盖）。"""
    for i, b in enumerate(days):
        if not b:
            continue
        if str(b[0]) == str(entry_day):
            return i
    return None


def horizon_exit(days: Sequence[Sequence[Any]], entry_day: str,
                 horizon: int, now_day: str) -> tuple[str, int | None, str | None]:
    """固定持有 ``horizon`` 个交易日的结算点。

    返回 ``(status, exit_idx, exit_day)``，``status`` 三值：

    - ``"ok"``      —— 已可结算，``exit_idx`` / ``exit_day`` 有效；
    - ``"no_entry"``—— 日线里找不到入场日（数据未覆盖，等下次）；
    - ``"pending"`` —— 还没走到第 horizon 根，或结算日 >= ``now_day``（含当天）。

    这是「从入场日起数第 N 个交易日」的**唯一实现**：
    ``modelb_forward.settle_outcomes`` 用它结算，账本侧 ``hold_n`` 规则
    用同一语义判定，两处不再各自数天数。
    """
    idx = entry_index(days, entry_day)
    if idx is None:
        return "no_entry", None, None
    exit_idx = idx + int(horizon)
    if exit_idx >= len(days):
        return "pending", None, None
    exit_day = str(days[exit_idx][0])
    if exit_day >= str(now_day):
        return "pending", None, None
    return "ok", exit_idx, exit_day


def trading_days_held(days: Sequence[Sequence[Any]], entry_day: str,
                      today_day: str) -> int | None:
    """已持有的交易日数（入场日当天 = 0）。找不到入场日返回 ``None``。

    只在 ``hold_n`` 生效时由调用方计算（默认关闭 ⇒ 不付出这个成本）。
    """
    idx = entry_index(days, entry_day)
    if idx is None:
        return None
    cur = None
    for i, b in enumerate(days):
        if b and str(b[0]) == str(today_day):
            cur = i
            break
    if cur is None:
        return None
    return max(0, cur - idx)


__all__ = [
    "ARM_RULES",
    "EXIT_RULES",
    "ExitContext",
    "ExitFn",
    "ExitRuleUnavailable",
    "apply_exit_rules",
    "days_to_expiry",
    "entry_index",
    "horizon_exit",
    "rule_dte_force",
    "rule_high9_profit",
    "rule_hold_n",
    "rule_spread_exit",
    "rule_state_exit",
    "rule_tp_pct",
    "rules_for_arm",
    "trading_days_held",
]
