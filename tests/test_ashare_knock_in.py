"""B2「敲入后停新仓」障碍状态机（C203）单元测试。

口径见 ``docs/quant-system.md`` §33.90：观察价 = ETF 1m bar 的 low；
barrier = 该标的**最早未平批次**行权价；一浪内不可逆（knocked → recovered
后仍停新仓），空仓才归 idle；只拦新仓、不动出场。
"""

from __future__ import annotations

import pytest

from nanobot_quant.ashare import knock_in as ki
from nanobot_quant.ashare.paper_strategy import PaperParams


def _lot(sym, ts, strike):
    return {"underlying": sym, "entry_ts": ts, "strike": strike}


# ── barrier_of ────────────────────────────────────────────────────────────
def test_barrier_none_without_open_lots():
    assert ki.barrier_of([], "510050.SH") is None


def test_barrier_picks_earliest_entry_ts():
    lots = [_lot("510050.SH", "20260801103000", 2.65),
            _lot("510050.SH", "20260802090000", 2.80)]
    assert ki.barrier_of(lots, "510050.SH") == pytest.approx(2.65)


def test_barrier_same_ts_takes_lower_strike():
    lots = [_lot("510050.SH", "20260801", 2.80),
            _lot("510050.SH", "20260801", 2.60)]
    assert ki.barrier_of(lots, "510050.SH") == pytest.approx(2.60)


def test_barrier_ignores_other_underlyings_and_bad_strikes():
    lots = [_lot("588000.SH", "20260701", 1.00),
            _lot("510050.SH", "20260801", None),
            _lot("510050.SH", "20260802", 2.70)]
    assert ki.barrier_of(lots, "510050.SH") == pytest.approx(2.70)


def test_barrier_accepts_objects_with_attributes():
    class _Short:
        def __init__(self, underlying, entry_ts, strike):
            self.underlying = underlying
            self.entry_ts = entry_ts
            self.strike = strike

    lots = [_Short("510050.SH", "20260801", 2.65)]
    assert ki.barrier_of(lots, "510050.SH") == pytest.approx(2.65)


# ── step：状态迁移 ────────────────────────────────────────────────────────
def test_step_idle_when_no_open():
    assert ki.step(ki.KNOCKED, low=1.0, close=1.0, barrier=2.6,
                   has_open=False) == ki.IDLE


def test_step_idle_stays_idle_above_barrier():
    assert ki.step(ki.IDLE, low=2.61, close=2.70, barrier=2.60,
                   has_open=True) == ki.IDLE


def test_step_low_touch_knocks_in():
    assert ki.step(ki.IDLE, low=2.59, close=2.70, barrier=2.60,
                   has_open=True) == ki.KNOCKED


def test_step_knocked_recovers_on_close_above():
    assert ki.step(ki.KNOCKED, low=2.55, close=2.65, barrier=2.60,
                   has_open=True) == ki.RECOVERED


def test_step_knocked_stays_when_close_below():
    assert ki.step(ki.KNOCKED, low=2.50, close=2.55, barrier=2.60,
                   has_open=True) == ki.KNOCKED


def test_step_recovered_is_irreversible_within_wave():
    """一浪内不可逆：收复后再次跌破也不回 knocked，更不回 idle。"""
    st = ki.step(ki.RECOVERED, low=2.40, close=2.45, barrier=2.60,
                 has_open=True)
    assert st == ki.RECOVERED


def test_step_missing_barrier_keeps_state():
    assert ki.step(ki.KNOCKED, low=1.0, close=1.0, barrier=None,
                   has_open=True) == ki.KNOCKED


def test_step_unknown_state_falls_back_to_idle():
    assert ki.step("bogus", low=2.70, close=2.70, barrier=2.60,
                   has_open=True) == ki.IDLE


# ── advance：顺序敏感 ─────────────────────────────────────────────────────
def test_advance_is_path_dependent():
    bars_break_then_recover = [{"low": 2.55, "close": 2.60},
                               {"low": 2.60, "close": 2.70}]
    bars_recover_then_break = [{"low": 2.70, "close": 2.72},
                               {"low": 2.50, "close": 2.55}]
    a = ki.advance(ki.IDLE, bars_break_then_recover, barrier=2.60, has_open=True)
    b = ki.advance(ki.IDLE, bars_recover_then_break, barrier=2.60, has_open=True)
    assert a == ki.RECOVERED
    assert b == ki.KNOCKED


# ── has_open ──────────────────────────────────────────────────────────────
def test_has_open_accepts_dict_and_object():
    class _Short:
        def __init__(self, underlying):
            self.underlying = underlying

    assert ki.has_open([_lot("510050.SH", "20260801", 2.6)], "510050.SH")
    assert ki.has_open([_Short("510050.SH")], "510050.SH")
    assert not ki.has_open([_lot("588000.SH", "20260801", 1.0)], "510050.SH")
    assert not ki.has_open([], "510050.SH")


# ── blocks / describe ─────────────────────────────────────────────────────
def test_blocks_only_for_knocked_and_recovered():
    assert ki.blocks(ki.IDLE) is False
    assert ki.blocks(ki.KNOCKED) is True
    assert ki.blocks(ki.RECOVERED) is True
    assert ki.blocks(None) is False


def test_describe_labels_are_chinese():
    assert ki.describe(ki.KNOCKED) == "已敲入"
    assert "停新仓" in ki.describe(ki.RECOVERED)


# ── 参数：默认关 + 字符串解析 ─────────────────────────────────────────────
def test_param_default_off():
    assert PaperParams().knock_in_filter is False


@pytest.mark.parametrize("val,expect", [
    ("false", False), ("0", False), ("", False),
    ("true", True), ("1", True), ("on", True),
    (0, False), (1, True),
])
def test_param_string_parsing_is_whitelist(val, expect):
    assert PaperParams(knock_in_filter=val).knock_in_filter is expect


# ── 实时账本：``_knock_advance`` 的游标语义 ─────────────────────────────
def _runner_with_bars(bars):
    """构造只含 ``_knock_advance`` 所需状态的最小 runner（不跑 initialize）。"""
    pd = pytest.importorskip("pandas")
    from nanobot_quant.ashare.paper_runner import PaperRunner

    df = pd.DataFrame(bars, columns=["dt", "low", "close"])
    return object.__new__(PaperRunner), df


class _Led:
    def __init__(self, lots):
        self.shorts = {f"c{i}": lot for i, lot in enumerate(lots)}


def test_runner_no_open_resets_and_advances_cursor():
    runner, df = _runner_with_bars([
        ("20260801093000", 2.50, 2.60), ("20260801093100", 2.40, 2.45)])
    map_ = {"510050.SH": {"state": ki.KNOCKED, "ts": "20260731"}}
    st = runner._knock_advance(map_, "510050.SH", df, _Led([]))
    assert st == ki.IDLE
    # 空仓时游标推到末根，避免新开仓那根 bar 被回头重算
    assert map_["510050.SH"]["ts"] == "20260801093100"


def test_runner_knocks_in_and_is_idempotent():
    runner, df = _runner_with_bars([
        ("20260801093000", 2.70, 2.72), ("20260801093100", 2.55, 2.60)])
    lot = {"underlying": "510050.SH", "entry_ts": "20260731", "strike": 2.60}
    map_ = {}
    st = runner._knock_advance(map_, "510050.SH", df, _Led([lot]))
    assert st == ki.KNOCKED
    # 同一份帧重复推进不得改变状态（游标已越过这些 bar）
    assert runner._knock_advance(map_, "510050.SH", df, _Led([lot])) == ki.KNOCKED
