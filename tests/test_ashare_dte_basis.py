"""P1.2：DTE 口径双轨（``calendar`` / ``trading``）。

背景（2026-11-30，C196）
-----------------------
B1 研究规格冻结的是**交易日** DTE（入场 ``[6,35]``、强平 ``≤5``），而实时账本与
QMT 脚本用**自然日**。两套并存时必须显式指名，否则同一组参数会跑出两种结果。

本模块锁五条不变量：

1. **默认日历日** —— 不传即为 ``calendar``，与 P1.2 之前逐位一致（零行为变化）；
2. ``trading`` = 周一至周五计数，**不认法定节假日 ⇒ 近似值**，页面与报表同口径标注；
3. **双记** ``dte_calendar`` / ``dte_trading``（台账与成交明细都带），
   但**触发判定只用生效的那一套**；
4. 未知口径 **fail-closed**（``PaperParams`` 与 ``resolve_inputs`` 都拦），
   绝不静默回退成 calendar；
5. ``rank_puts`` 的 ``[min_dte, max_dte]`` 窗口按**生效口径**判定 —— 同一份链在
   两种口径下可以给出不同的候选集，这不是 bug 而是本功能的全部意义。
"""

from __future__ import annotations

from datetime import date

import pytest

from nanobot_quant.ashare.exit_rules import (
    DTE_BASES,
    dte_basis_of,
    dte_by_basis,
    dte_pair,
    rule_dte_force,
    trading_days_to_expiry,
    ExitContext,
)
from nanobot_quant.ashare.paper_ledger import PaperLedger
from nanobot_quant.ashare.paper_strategy import PaperParams, rank_puts

TODAY = date(2026, 11, 30)  # 周一


# ── 1. 参数层：默认 calendar、非法 fail-closed ──────────────


def test_default_basis_is_calendar():
    """零行为变化：默认必须是 calendar，而不是研究基准 trading。"""
    assert PaperParams().dte_basis == "calendar"
    assert "calendar" in DTE_BASES and "trading" in DTE_BASES


def test_explicit_trading_accepted():
    assert PaperParams(dte_basis="trading").dte_basis == "trading"


@pytest.mark.parametrize("bad", ["trad", "", "calendar ", "TRADING_DAYS"])
def test_invalid_basis_fail_closed(bad):
    """非法值必须报错并列出可选值，不静默降级。"""
    with pytest.raises(ValueError, match="dte_basis"):
        PaperParams(dte_basis=bad)


# ── 2. 交易日计数（周末边界） ────────────────────────────────


def test_trading_days_same_day():
    assert dte_pair("20261130", TODAY) == (0, 0)


def test_trading_days_friday_to_monday():
    """3 个自然日只含 1 个交易日 —— 跨周末的经典落差。"""
    assert dte_pair("20261130", date(2026, 11, 27)) == (3, 1)
    assert trading_days_to_expiry("20261130", date(2026, 11, 27)) == 1


def test_trading_days_two_weeks():
    """11 自然日 / 9 交易日（含两个周末）。"""
    assert dte_pair("20261211", TODAY) == (11, 9)


def test_trading_days_expired_keeps_sign():
    """已到期时两种口径同号 —— 「已到期」判定不能因换口径而翻转。"""
    assert dte_pair("20261127", TODAY) == (-3, -3)


def test_dte_by_basis_switches():
    assert dte_by_basis("20261207", TODAY, "calendar") == 7
    assert dte_by_basis("20261207", TODAY, "trading") == 5
    # 未知口径按 calendar（调用方本该先用 dte_basis_of 归一，这一层只是兜底）
    assert dte_by_basis("20261207", TODAY, "bogus") == 7


def test_dte_basis_of_fallbacks():
    class P:
        pass

    p = P()
    assert dte_basis_of(p) == "calendar"          # 字段缺失
    p.dte_basis = ""
    assert dte_basis_of(p) == "calendar"          # 空串
    p.dte_basis = "TRADING"
    assert dte_basis_of(p) == "trading"           # 大小写归一
    p.dte_basis = "nope"
    assert dte_basis_of(p) == "calendar"          # 非法兜底（PaperParams 会在构造时就拦）


# ── 3. 选档窗口按生效口径判定 ──────────────────────────────


def _chain(expiry: str, strike: float = 2.80, bid: float = 0.02) -> list[dict]:
    # strike 2.80：虚值 6.67%（> min_distance 5%）、且在 ±12% 扫描带内。
    # 不用 2.85 —— 那是 spot×0.95 的浮点边界（2.8499999999999996），会被距离门误拦。
    return [{"code": f"510050P{expiry[-4:]}M02{int(strike * 1000):04d}",
             "underlying": "510050.SH", "strike": strike, "expiry": expiry,
             "bid": bid}]


def test_rank_puts_calendar_admits_trading_rejects():
    """日历 7 天在 [6,35] 内；交易日 5 天 < min_dte 6 ⇒ trading 口径下被拦。"""
    chain = _chain("20261207")
    cal = rank_puts(chain, spot=3.0, today=TODAY, params=PaperParams())
    trd = rank_puts(chain, spot=3.0, today=TODAY,
                    params=PaperParams(dte_basis="trading"))
    assert len(cal) == 1 and len(trd) == 0
    assert (cal[0]["dte"], cal[0]["dte_calendar"], cal[0]["dte_trading"]) == (7, 7, 5)
    assert cal[0]["dte_basis"] == "calendar"


def test_rank_puts_trading_admits_what_calendar_rejects():
    """日历 36 天超 max_dte；交易日 26 天在窗口内 ⇒ 只有 trading 口径能选出。"""
    chain = _chain("20270105")
    cal = rank_puts(chain, spot=3.0, today=TODAY, params=PaperParams())
    trd = rank_puts(chain, spot=3.0, today=TODAY,
                    params=PaperParams(dte_basis="trading"))
    assert len(cal) == 0 and len(trd) == 1
    assert (trd[0]["dte"], trd[0]["dte_calendar"], trd[0]["dte_trading"]) == (26, 36, 26)


def test_rank_puts_default_equals_explicit_calendar():
    """不传 params 与显式 calendar 必须逐位一致（默认零行为变化）。"""
    chain = _chain("20261207")
    a = rank_puts(chain, spot=3.0, today=TODAY)
    b = rank_puts(chain, spot=3.0, today=TODAY, params=PaperParams(dte_basis="calendar"))
    assert a == b


# ── 4. 强平规则按生效口径触发，理由串带两套数值 ─────────────


def _ctx(basis: str, expiry: str = "20261207") -> ExitContext:
    return ExitContext(params=PaperParams(dte_basis=basis), expiry=expiry, today=TODAY)


def test_rule_dte_force_calendar_not_fire():
    hit, reason = rule_dte_force(_ctx("calendar"))
    assert hit is False and reason == ""


def test_rule_dte_force_trading_fires_with_both_numbers():
    hit, reason = rule_dte_force(_ctx("trading"))
    assert hit is True
    assert "5 个交易日" in reason and "日历 7 天" in reason


def test_rule_dte_force_both_fire_when_calendar_also_small():
    """日历也 ≤5 时两口径同判，理由串仍按生效口径描述。"""
    ctx = ExitContext(params=PaperParams(dte_basis="trading"), expiry="20261207",
                      today=date(2026, 12, 2))   # 5 自然日 / 3 交易日
    hit, reason = rule_dte_force(ctx)
    assert hit is True and "3 个交易日" in reason


# ── 5. 台账双记 ────────────────────────────────────────────


def test_ledger_double_records_dtes():
    led = PaperLedger(initial_cash=100000.0)
    code = "510050P2612M02800"
    r = led.sell_open(code=code, underlying="510050.SH", strike=2.80,
                      expiry="20261207", qty=1, px=0.02, ts="2026-11-30 14:45:00",
                      dte_calendar=7, dte_trading=5)
    assert r["ok"] is True
    assert (r["fill"]["dte_calendar"], r["fill"]["dte_trading"]) == (7, 5)
    short = led.shorts[code].to_dict()
    assert (short["dte_calendar"], short["dte_trading"]) == (7, 5)


def test_ledger_unprovided_dtes_are_zero_not_guessed():
    """不传就记 0（= 未提供），绝不按当天日期偷偷补算。"""
    led = PaperLedger(initial_cash=100000.0)
    r = led.sell_open(code="510050P2612M02800", underlying="510050.SH", strike=2.80,
                      expiry="20261207", qty=1, px=0.02, ts="2026-11-30 14:45:00")
    assert (r["fill"]["dte_calendar"], r["fill"]["dte_trading"]) == (0, 0)
