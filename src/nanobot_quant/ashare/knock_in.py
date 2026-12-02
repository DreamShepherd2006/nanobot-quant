"""模型 B · B2「敲入后停新仓」障碍状态机（纯函数，默认关）。

口径（v1.0，四项拍板见 ``docs/quant-system.md`` §33.90）
--------------------------------------------------------
- **观察价 = ETF 1m bar 的 low**（bar 级近似，不用 tick）；恢复判定用 ``close``。
- **障碍线 barrier = 该标的「最早未平批次」的行权价 K**（按 ``entry_ts``，
  同一时间取较小 K）。最早一批代表最先被套住的那张，语义与「一浪」对齐。
- **状态三态**：``idle``（有仓但未击穿 / 无仓）→ ``knocked``（low <= barrier）
  → ``recovered``（knocked 之后 close >= barrier）。
- **一浪内不可逆**：进入 ``knocked`` / ``recovered`` 后，即使价格回到障碍上方
  也不再开新仓，直到该标的**全部空仓**（无 open 批次）才回到 ``idle``。
  设计理由：障碍状态是「这一浪已经出事」的风险标记，不是价格位置信号；
  一浪内反复开关会把风险状态变成噪声。
- **只拦新开卖 Put**：止盈 / 高9 / DTE 强平 / 到期结算一律不受影响。

为什么单独成模块：回放（``paper_replay``）与实时账本（``paper_runner``）
必须调用**同一份**状态推进代码，否则两边的 knocked 起点会漂移。
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

IDLE = "idle"
KNOCKED = "knocked"
RECOVERED = "recovered"
STATES = (IDLE, KNOCKED, RECOVERED)

#: 状态 → 是否拦截新开仓。idle 放行；knocked / recovered 都拦（一浪内不可逆）。
_BLOCKING = {KNOCKED, RECOVERED}


def has_open(lots: Iterable[Any], underlying: str) -> bool:
    """该标的是否有未平批次（dict / 对象两种形态都认）。"""
    for lot in lots or ():
        if isinstance(lot, dict):
            sym = lot.get("underlying")
        else:
            sym = getattr(lot, "underlying", None)
        if str(sym or "") == underlying:
            return True
    return False


def barrier_of(lots: Iterable[Any], underlying: str) -> Optional[float]:
    """该标的最早未平批次的行权价（元）；无在仓或参数缺失 → ``None``。

    ``lots`` 可以是 :class:`paper_ledger.Short` 也可以是 ``to_dict()`` 的 dict；
    按 ``entry_ts`` 升序取第一条，同一时间取较小 strike（确定性，不依赖 dict 顺序）。
    """
    best = None  # (entry_ts, strike)
    for lot in lots or ():
        if isinstance(lot, dict):
            sym = str(lot.get("underlying") or "")
            ts = str(lot.get("entry_ts") or "")
            strike = lot.get("strike")
        else:
            sym = str(getattr(lot, "underlying", "") or "")
            ts = str(getattr(lot, "entry_ts", "") or "")
            strike = getattr(lot, "strike", None)
        if sym != underlying:
            continue
        try:
            k = float(strike)
        except (TypeError, ValueError):
            continue
        if k <= 0:
            continue
        key = (ts, k)
        if best is None or key < best:
            best = key
    return None if best is None else best[1]


def step(state: str, *, low: Optional[float], close: Optional[float],
         barrier: Optional[float], has_open: bool) -> str:
    """推进一根已收盘 bar，返回新状态（幂等、无副作用）。

    - 无在仓 → ``idle``（一浪结束，状态清零）；
    - 无 barrier（无有效行权价）→ 保持原状态（fail-open，由调用方计数）；
    - ``idle`` 且 ``low <= barrier`` → ``knocked``；
    - ``knocked`` 且 ``close >= barrier`` → ``recovered``；
    - ``recovered`` 保持（一浪内不可逆）。
    """
    st = str(state or IDLE)
    if st not in STATES:
        st = IDLE
    if not has_open:
        return IDLE
    if barrier is None:
        return st
    try:
        b = float(barrier)
    except (TypeError, ValueError):
        return st
    if b <= 0:
        return st
    if st == RECOVERED:
        return RECOVERED
    if st == KNOCKED:
        if close is not None and float(close) >= b:
            return RECOVERED
        return KNOCKED
    # idle
    if low is not None and float(low) <= b:
        return KNOCKED
    return IDLE


def advance(state: str, bars: Iterable[Any], *, barrier: float,
            has_open: bool) -> str:
    """按时间顺序逐根推进（回放主循环 / 实时账本补 bar 共用）。

    ``bars`` 里每项需支持 ``low`` / ``close`` 取值（dict 或带属性的对象）。
    顺序必须升序 —— 状态机是路径依赖的（先击穿后收复 ≠ 先收复后击穿）。
    """
    st = str(state or IDLE)
    for bar in bars or ():
        if isinstance(bar, dict):
            low, close = bar.get("low"), bar.get("close")
        else:
            low, close = getattr(bar, "low", None), getattr(bar, "close", None)
        st = step(st, low=low, close=close, barrier=barrier, has_open=has_open)
    return st


def blocks(state: str) -> bool:
    """该状态是否拦截新开仓。``True`` = 拦（knocked / recovered）。"""
    return str(state or IDLE) in _BLOCKING


def describe(state: str) -> str:
    """中文标签（页面 / 日志 / markdown 共用，避免三处各写一套）。"""
    return {IDLE: "未敲入", KNOCKED: "已敲入", RECOVERED: "已收复（仍停新仓）"}.get(
        str(state or IDLE), str(state))
