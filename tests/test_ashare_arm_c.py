"""出场臂 C（固定持有 N 个交易日 / DTE 强平）—— Cycle Exit 对照臂。

2026-12-01 用户裁决：矩阵 3 标的 × A/B/C（+ 将来 D）逐格输出，先跑 510050 × A/B/C。
本文件只锁机制：① 臂 C 已注册、② hold_n 规则按**交易日**天数触发、
③ 回放真的把 held_trading_days 算出来并传下去、④ 臂 C 默认取预注册 5 天、
⑤ 未知名 fail-closed（不静默回落 A）。
不测经济性（样本薄，结论只能在真机回放里读方向）。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

from nanobot_quant.ashare import exit_rules as er
from nanobot_quant.ashare import paper_replay as prp
from nanobot_quant.ashare import paper_strategy as ps

DAYS = ["2026-10-05", "2026-10-06", "2026-10-07",
        "2026-10-08", "2026-10-09", "2026-10-12"]
CODE = "510050SH_202610P02800"


# ── 注册表与解析 ────────────────────────────────────────────

def test_arm_c_registered_and_labelled():
    assert er.ARM_RULES["C"] == ["hold_n", "dte_force"]
    assert "C" in ps.ARM_LABELS and "固定持有" in ps.ARM_LABELS["C"]
    # 预注册固定值：不是扫参结果，改了要显式重跑
    assert ps.HOLD_N_DEFAULT == 5


def test_arm_list_parses_and_fails_closed():
    assert prp._arm_list("abc") == ["A", "B", "C"]
    assert prp._arm_list("both") == ["A", "B"]
    assert prp._arm_list("c") == ["C"]
    assert prp._arm_list("a,c") == ["A", "C"]
    with pytest.raises(ValueError):
        prp._arm_list("d")


# ── hold_n 规则本体 ────────────────────────────────────────

def test_hold_n_fires_on_fifth_trading_day():
    short = {"entry_px": 0.05, "expiry": "20261223"}
    today = datetime(2026, 10, 12).date()
    rules = er.ARM_RULES["C"]

    ok, why = ps.should_close(short, 0.05, today, ps.PaperParams(hold_n_days=5),
                              rules=rules, held_trading_days=5)
    assert ok is True and why.startswith("hold_n")

    ok, _ = ps.should_close(short, 0.05, today, ps.PaperParams(hold_n_days=5),
                            rules=rules, held_trading_days=4)
    assert ok is False


def test_high9_raw_rule_registered_but_not_an_arm():
    """P2 要用「高9 不带浮盈门」：规则本身已注册（可单测），但**不注册成 D 臂**
    —— 等 P2 预注册、先看带/不带门的配对差值后再上线。"""
    assert er.EXIT_RULES["high9_raw"]["fn"] is er.rule_high9_raw
    assert "D" not in er.ARM_RULES
    ctx = er.ExitContext.from_short({"entry_px": 0.05, "expiry": "20261223"},
                                    0.06, datetime(2026, 10, 12).date(),
                                    ps.PaperParams(), sell_setup=9)
    assert er.apply_exit_rules(["high9_raw"], ctx)[0] is True
    ctx8 = er.ExitContext.from_short({"entry_px": 0.05, "expiry": "20261223"},
                                     0.06, datetime(2026, 10, 12).date(),
                                     ps.PaperParams(), sell_setup=8)
    assert er.apply_exit_rules(["high9_raw"], ctx8)[0] is False


def test_trading_day_count_skips_weekend():
    days = [[d] for d in DAYS]
    # 10-09（周五）入场、10-12（周一）是第 2 个交易日（周末不算）
    assert er.trading_days_held(days, "2026-10-09", "2026-10-12") == 1
    assert er.trading_days_held(days, "2026-10-05", "2026-10-12") == 5


# ── 回放端到端：臂 C 在第 5 个交易日买回，A/B 不动 ─────────────

def _etf_frame(bars_per_day: int = 30) -> pd.DataFrame:
    rows = []
    px = 3.0
    for day in DAYS:
        t0 = datetime.strptime(day + " 09:30", "%Y-%m-%d %H:%M")
        for k in range(bars_per_day):
            rows.append({"dt": t0 + timedelta(minutes=k), "date": day,
                         "open": px,
                         "high": px + 0.0002, "low": px - 0.0002,
                         "close": px, "volume": 100.0})
            px -= 0.0004          # 连续下跌 ⇒ 每个 session 内数到买9
    return pd.DataFrame(rows)


def _closes(frame: pd.DataFrame) -> dict:
    s = pd.Series(0.05, index=pd.DatetimeIndex(frame["dt"]))
    return {CODE: s}


def test_replay_arm_c_closes_on_fifth_trading_day():
    frame = _etf_frame()
    contracts = {CODE: {"underlying": "510050.SH", "type": "P", "strike": 2.80,
                        "expiry": "20261030", "mult": 10000, "tick": 0.0001}}
    closes = _closes(frame)
    params = ps.PaperParams()          # hold_n_days 默认 0 = 关，臂 C 应取 5

    res_c = prp.run(frame, contracts, closes, underlying="510050.SH",
                    initial=100_000.0, params=params, arm="C")
    st = res_c["stats"]
    assert st.get("hold_na", 0) == 0            # 入场日能解析（否则天数算不出来）
    assert st["sell_open"] >= 1                 # 确实开了仓
    assert st["hold_n"] == 1                    # 只有首仓满 5 个交易日（其余未满）
    assert st.get("dte_force", 0) == 0
    closed = [f for f in res_c["ledger"].fills if f["action"] == "buy_close"]
    assert len(closed) == 1
    assert "hold_n" in str(closed[0].get("reason") or "")
    # 平仓落在第 6 个交易日（入场日 + 5 个交易日）
    assert str(closed[0]["ts"]).startswith("2026-10-12")

    # 同数据下 A（止盈）/ B（高9+浮盈）都没有出口 ⇒ 不误平
    for arm in ("A", "B"):
        res = prp.run(frame, contracts, closes, underlying="510050.SH",
                      initial=100_000.0, params=params, arm=arm)
        assert res["stats"].get("buy_close", 0) == 0
