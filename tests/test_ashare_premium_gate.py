"""G2 最小权利金门（`min_premium_ratio`）单测。

来源：QMT v5_6 的 ``prem`` 门（净权利金 ÷ 往返成本 ≥ N）移植到云端 ashare
选档链。口径写死在这里，任何一侧改动都要同步：

    往返成本 = 往返手续费（实测 1.70）+ 2 × 单边 tick（1.0）= 3.70 元/张
    净权利金 = bid × 乘数 − 往返手续费
    倍数     = 净权利金 ÷ 往返成本

默认 0 = 关（零行为变化）；N 取多少由参数优化阶段裁决，本文件只锁功能。
"""

from __future__ import annotations

from datetime import date

import pytest

from nanobot_quant.ashare import chain_workbench as cwb
from nanobot_quant.ashare import paper_strategy as ps

TODAY = date(2026, 11, 26)
EXP_20D = "20261216"


def _row(code, strike, bid, *, expiry=EXP_20D, dte=20, right="P",
         underlying="510050.SH"):
    return {"code": code, "right": right, "strike": strike, "expiry": expiry,
            "bid": bid, "ask": bid + 0.0001, "mid": bid + 0.00005, "iv": 0.2,
            "delta": -0.25, "dte": dte, "otm_pct": 6.0, "underlying": underlying}


def _p(**kw):
    base = dict(min_dte=6, max_dte=35, min_distance_pct=5.0, band_pct=12.0)
    base.update(kw)
    return ps.PaperParams(**base)


# ── 成本口径（单一来源 = PaperParams.round_trip_cost） ─────────────

def test_default_gate_off_and_cost_definition():
    p = ps.PaperParams()
    assert p.min_premium_ratio == 0.0            # 默认关 → 零行为变化
    assert p.fee_round_trip == pytest.approx(1.70)
    assert p.round_trip_cost == pytest.approx(3.70)   # 1.70 + 2 × 1.0
    # 倍数 = 净权利金 ÷ 3.70；净权利金 7.40 → 2.00×
    assert p.premium_ratio_of(7.40) == pytest.approx(2.0)


def test_cost_follows_fee_basis_not_hardcoded():
    """费率口径变了，G2 的分母必须跟着变（不能写死 3.70）。"""
    p = _p(fee_open=0.0, fee_close=2.90)         # published_conservative
    assert p.round_trip_cost == pytest.approx(4.90)
    assert p.premium_ratio_of(9.80) == pytest.approx(2.0)


# ── 默认关：结果与显式 0 逐位一致，且倍数照常带出（先展示） ──────

def test_gate_off_is_zero_change_and_still_exposes_ratio():
    chain = [_row("THIN", 2.60, 0.0005), _row("FAT", 2.55, 0.0500)]
    default = ps.rank_puts(chain, spot=2.85, today=TODAY)
    explicit = ps.rank_puts(chain, spot=2.85, today=TODAY,
                            params=_p(min_premium_ratio=0.0))
    assert [r["code"] for r in default] == [r["code"] for r in explicit] == ["FAT", "THIN"]
    for r in default:                             # 门关也给出倍数，页面能显示
        assert r["premium_ratio"] is not None
        assert r["round_trip_cost"] == pytest.approx(3.70)


# ── 门开：薄权利金被拦、计数不静默 ────────────────────────────────

def test_gate_blocks_thin_premium_and_counts():
    chain = [_row("THIN", 2.60, 0.0005), _row("FAT", 2.55, 0.0500)]
    stats: dict = {}
    ranked = ps.rank_puts(chain, spot=2.85, today=TODAY,
                          params=_p(min_premium_ratio=3.0), stats=stats)
    # THIN: (5 − 1.70) / 3.70 = 0.89× → 拦；FAT: (500 − 1.70) / 3.70 ≈ 134.7× → 过
    assert [r["code"] for r in ranked] == ["FAT"]
    assert stats["prem_gate"] == 1
    assert ranked[0]["premium_ratio"] == pytest.approx(134.68, abs=0.01)


def test_gate_threshold_is_inclusive():
    # net = 3.7 × 3 = 11.1 → bid = (11.1 + 1.7) / 10000
    pass_bid = 0.00128
    fail_bid = 0.00120
    stats: dict = {}
    kept = ps.rank_puts([_row("PASS", 2.60, pass_bid)], spot=2.85, today=TODAY,
                        params=_p(min_premium_ratio=3.0), stats=stats)
    assert [r["code"] for r in kept] == ["PASS"]
    assert stats.get("prem_gate", 0) == 0
    blocked = ps.rank_puts([_row("FAIL", 2.60, fail_bid)], spot=2.85, today=TODAY,
                           params=_p(min_premium_ratio=3.0))
    assert blocked == []


def test_gate_counts_each_blocked_contract_on_same_chain():
    chain = [_row("T1", 2.70, 0.0003), _row("T2", 2.60, 0.0004),
             _row("FAT", 2.55, 0.0500)]
    stats: dict = {}
    ranked = ps.rank_puts(chain, spot=2.85, today=TODAY,
                          params=_p(min_premium_ratio=3.0), stats=stats)
    assert [r["code"] for r in ranked] == ["FAT"]
    assert stats["prem_gate"] == 2                # 每档各计一次


def test_pick_put_forwards_stats():
    stats: dict = {}
    assert ps.pick_put([_row("THIN", 2.60, 0.0005)], spot=2.85, today=TODAY,
                       params=_p(min_premium_ratio=3.0), stats=stats) is None
    assert stats["prem_gate"] == 1


# ── 非法值 fail-closed（不静默回退默认值） ───────────────────────

@pytest.mark.parametrize("bad", [-0.1, 20.5, "abc", None])
def test_invalid_ratio_fails_closed(bad):
    with pytest.raises(ValueError):
        ps.PaperParams(min_premium_ratio=bad)


# ── 工作台：展示池不能被门吃掉（要看得见被拦的是哪些档） ─────────

def test_workbench_keeps_blocked_rows_visible_but_picks_passing_one():
    rows = [_row("THIN", 2.60, 0.0005), _row("FAT", 2.55, 0.0500)]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(min_premium_ratio=3.0),
                               expiry=EXP_20D)
    codes = {r["code"]: r for r in out["rows"]}
    assert set(codes) == {"THIN", "FAT"}           # 被拦的仍显示
    assert codes["THIN"]["g2_ok"] is False
    assert codes["FAT"]["g2_ok"] is True
    assert out["pick"] == "FAT"
    assert out["params"]["min_premium_ratio"] == 3.0
    assert out["params"]["round_trip_cost"] == pytest.approx(3.70)
    assert out["params"]["g2_blocked"] == 1


def test_workbench_gate_off_marks_unknown_not_pass():
    rows = [_row("ONLY", 2.55, 0.0500)]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D)
    assert out["rows"][0]["g2_ok"] is None          # 门关 → 不判通过/不通过
    assert out["params"]["g2_blocked"] == 0
    assert out["pick"] == "ONLY"


def test_workbench_all_blocked_yields_no_pick_but_keeps_rows():
    rows = [_row("T1", 2.70, 0.0003), _row("T2", 2.60, 0.0004)]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(min_premium_ratio=3.0),
                               expiry=EXP_20D)
    assert out["pick"] in (None, "")                # 既有约定：无 pick 给空串
    assert len(out["rows"]) == 2
    assert all(r["g2_ok"] is False for r in out["rows"])
    assert out["params"]["g2_blocked"] == 2
