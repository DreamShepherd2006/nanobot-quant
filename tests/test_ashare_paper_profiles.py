"""P1.6 标的 profile 表 + |Δ| 选档的单元测试（纯离线、零网络）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from nanobot_quant import bs_pricing
from nanobot_quant.ashare import option_chain as oc
from nanobot_quant.ashare import paper_profiles as pp
from nanobot_quant.ashare import paper_replay as prp
from nanobot_quant.ashare.paper_strategy import PaperParams, pick_put, rank_puts

SYM = "510050.SH"


# --------------------------------------------------------------- profile 表

def test_default_profile_is_old_behaviour():
    p = PaperParams()
    assert p.pick_mode == "distance"
    assert p.profile_map == {}
    prof = pp.profile_of(SYM, p)
    assert prof.name == "default"
    # 默认 profile 覆盖后参数逐字段不变（零行为变化的结构性保证）
    assert pp.apply_to(p, prof) == p
    assert pp.rules_for_profile("A", prof) == ["tp_pct", "dte_force"]


def test_unknown_profile_fails_closed_with_options():
    with pytest.raises(ValueError) as ei:
        pp.resolve("no_such_profile")
    msg = str(ei.value)
    assert "rent_low_vol" in msg and "high_vol_cd13" in msg


def test_profile_map_validated_at_params_construction():
    with pytest.raises(ValueError):
        PaperParams(profile_map={SYM: "typo"})
    ok = PaperParams(profile_map={SYM: "rent_low_vol"})
    assert pp.profile_of(SYM, ok).name == "rent_low_vol"
    assert pp.profile_of("588000.SH", ok).name == "default"


def test_apply_to_never_touches_shared_layer():
    p = PaperParams(max_total=6, max_per_wave=1, fee_open=0.0, fee_close=1.70,
                    mult=10000)
    eff = pp.apply_to(p, pp.PROFILES["high_vol_cd13"])
    for f in ("max_total", "max_per_wave", "fee_open", "fee_close", "mult",
              "take_profit_pct", "force_close_dte"):
        assert getattr(eff, f) == getattr(p, f), f
    assert eff.pick_mode == "delta"
    assert eff.delta_target == pytest.approx(0.15)


def test_accept_assignment_drops_dte_force():
    prof = pp.PROFILES["high_vol_cd13"]
    assert pp.rules_for_profile("A", prof) == ["tp_pct"]
    # 默认 profile 不受影响
    assert "dte_force" in pp.rules_for_profile("A", pp.DEFAULT_PROFILE)
    assert pp.rules_for_profile(prof.exit_arm or "A", prof) == ["tp_pct"]


def test_accept_assignment_requires_explicit_arm():
    with pytest.raises(ValueError):
        pp.SymbolProfile(name="x", label="x", accept_assignment=True)


def test_delta_profile_requires_target_and_band():
    with pytest.raises(ValueError):
        pp.SymbolProfile(name="x", label="x", pick_mode="delta")


def test_parse_map_variants_and_errors():
    assert pp.parse_map("") == {}
    assert pp.parse_map("510050.SH=rent_low_vol") == {"510050.SH": "rent_low_vol"}
    assert pp.parse_map("510050.sh=rent_low_vol; 588000.SH=high_vol_cd13") == {
        "510050.SH": "rent_low_vol", "588000.SH": "high_vol_cd13"}
    with pytest.raises(ValueError):
        pp.parse_map("510050.SH")
    with pytest.raises(ValueError):
        pp.parse_map("510050.SH=nope")
    with pytest.raises(ValueError):
        pp.parse_map("=rent_low_vol")


def test_snapshot_reproducible():
    p = PaperParams(profile_map={"588000.SH": "high_vol_cd13"})
    snap = pp.snapshot("588000.SH", p)
    assert snap["profile"] == "high_vol_cd13"
    assert snap["signal"] == "cd13"
    assert snap["accept_assignment"] is True
    assert snap["rules"] == ["tp_pct"]
    assert snap["pick_mode"] == "delta"
    assert snap["delta_target"] == pytest.approx(0.15)


# ------------------------------------------------------------ |Δ| 选档

def _chain(deltas, strike=2.70, expiry="20991231"):
    return [{"code": f"C{i}.SH", "underlying": SYM, "strike": strike,
             "expiry": expiry, "bid": 0.03, "mid": 0.03, "delta": d}
            for i, d in enumerate(deltas)]


def test_delta_mode_filters_by_band_and_ranks_by_yield():
    today = date(2026, 12, 1)
    expiry = (today + timedelta(days=20)).strftime("%Y%m%d")
    chain = _chain([-0.10, -0.22, -0.26, -0.45], expiry=expiry)
    chain[1]["bid"] = 0.02       # 0.22Δ 权利金更薄 → 收益率更低
    chain[2]["bid"] = 0.05       # 0.26Δ 权利金厚 → 收益率更高
    p = PaperParams(min_distance_pct=0.0, band_pct=100.0,
                    pick_mode="delta", delta_target=0.25, delta_band=0.04)
    stats: dict = {}
    picked = pick_put(chain, 2.85, today, p, stats=stats)
    assert picked["code"] == "C2.SH"          # 带宽内、净收益率更高
    assert stats.get("no_delta") is None      # 都有 delta


def test_delta_mode_counts_missing_delta_instead_of_silent_skip():
    today = date(2026, 12, 1)
    expiry = (today + timedelta(days=20)).strftime("%Y%m%d")
    chain = _chain([None, -0.25], expiry=expiry)
    p = PaperParams(min_distance_pct=0.0, band_pct=100.0, pick_mode="delta")
    stats: dict = {}
    picked = pick_put(chain, 2.85, today, p, stats=stats)
    assert picked["code"] == "C1.SH"
    assert stats.get("no_delta") == 1


def test_distance_mode_ignores_delta_and_keeps_distance_filter():
    """零行为变化：默认口径仍按虚值距离筛，链行带不带 delta 结果一致。"""
    today = date(2026, 12, 1)
    expiry = (today + timedelta(days=20)).strftime("%Y%m%d")
    spot = 2.85
    rows = [{"code": "A", "strike": 2.84, "expiry": expiry, "bid": 0.05,
             "delta": -0.5},
            {"code": "B", "strike": 2.70, "expiry": expiry, "bid": 0.03,
             "delta": -0.05}]
    p = PaperParams()
    with_delta = rank_puts([dict(r) for r in rows], spot, today, p)
    without = rank_puts([{k: v for k, v in r.items() if k != "delta"}
                         for r in rows], spot, today, p)
    assert [x["code"] for x in with_delta] == [x["code"] for x in without]
    codes = [x["code"] for x in with_delta]
    assert "A" not in codes and "B" in codes      # 距离 <5% 的 A 被筛掉


# ------------------------------------------------------- delta 现算（parity）

def test_attach_deltas_recovers_forward_iv_and_signs():
    today = date(2026, 12, 1)
    expiry = (today + timedelta(days=25)).strftime("%Y%m%d")
    t = 25 / 365.0
    f, iv = 2.90, 0.22
    rows = []
    for k in (2.70, 2.80, 2.90, 3.00):
        for right in ("C", "P"):
            px = bs_pricing.bs_price(f, k, t, iv, r=oc.R_FREE, right=right)
            rows.append({"strike": k, "right": right, "expiry": expiry,
                         "mid": px, "bid": px})
    stats = oc.attach_deltas(rows, today)
    assert stats["ok"] == len(rows)
    puts = [r for r in rows if r["right"] == "P"]
    assert all(r["delta"] < 0 for r in puts)
    # put delta 随 strike 上升而更负（单调递减）
    deltas = [r["delta"] for r in sorted(puts, key=lambda r: r["strike"])]
    assert deltas == sorted(deltas, reverse=True)
    assert puts[0]["f"] == pytest.approx(f, rel=0.02)
    assert puts[0]["iv"] == pytest.approx(iv, rel=0.05)


def test_attach_deltas_counts_failures():
    today = date(2026, 12, 1)
    expiry = (today + timedelta(days=25)).strftime("%Y%m%d")
    # 只有 put 没有 call → 无法算 parity 远期 → 全部 no_f（必须计数，不静默）
    rows = [{"strike": 2.70, "right": "P", "expiry": expiry, "mid": 0.03}]
    stats = oc.attach_deltas(rows, today)
    assert stats["ok"] == 0 and stats["no_f"] == 1
    # 已到期 → 也算失败
    past = (today - timedelta(days=1)).strftime("%Y%m%d")
    stats2 = oc.attach_deltas([{"strike": 2.7, "right": "P", "expiry": past,
                                "mid": 0.03}], today)
    assert stats2["ok"] == 0 and stats2["no_f"] == 1


# ------------------------------------------------- 回放级：profile 真的驱动行为

def _frame(n, prices, setup, cd):
    t0 = datetime(2026, 10, 1, 9, 30)
    return pd.DataFrame({
        "dt": [t0 + timedelta(minutes=i) for i in range(n)],
        "open": prices, "high": prices, "low": prices, "close": prices,
        "buy_setup_count": setup, "buy_countdown_count": cd,
        "sell_setup_count": [0] * n,
    })


def _bs_chain(strikes, f, iv, t_days, expiry, index, n_bars):
    """C+P 两腿的合成报价（历史段口径：close 即 mid 代理）。"""
    contracts, closes = {}, {}
    t = t_days / 365.0
    for k in strikes:
        for right in ("C", "P"):
            code = f"K{k:.2f}{right}"
            px = bs_pricing.bs_price(f, k, t, iv, r=oc.R_FREE, right=right)
            contracts[code] = {"underlying": SYM, "strike": k, "expiry": expiry,
                               "type": right, "mult": 10000}
            closes[code] = pd.Series([px] * n_bars, index=index)
    return contracts, closes


def test_replay_delta_profile_picks_by_delta(monkeypatch):
    n = 8
    prices = [2.85] * n
    # 买9 首穿落在 i=4
    setup = [0, 0, 0, 8, 9, 9, 9, 9]
    frame = _frame(n, prices, setup, [0] * n)
    monkeypatch.setattr(prp, "setup_by_session", lambda d, **kw: d)
    expiry = (date(2026, 10, 1) + timedelta(days=25)).strftime("%Y%m%d")
    contracts, closes = _bs_chain((2.70, 2.72, 2.74, 2.76), 2.85, 0.22, 25,
                                  expiry, frame["dt"], n)

    # 默认口径（虚值 ≥5%）→ 只有 2.70 过距离门
    res_d = prp.run(frame, contracts, closes, underlying=SYM, initial=500000.0,
                    params=PaperParams())
    assert [s.strike for s in res_d["ledger"].shorts.values()] == [2.70]
    assert res_d["profile"]["profile"] == "default"

    # b1a（|Δ|0.25±0.04）→ 带宽内取净收益率最高（2.76 权利金最厚）
    res_a = prp.run(frame, contracts, closes, underlying=SYM, initial=500000.0,
                    params=PaperParams(profile_map={SYM: "b1a"}))
    shorts = list(res_a["ledger"].shorts.values())
    assert len(shorts) == 1
    assert shorts[0].strike == pytest.approx(2.76)
    assert res_a["profile"]["profile"] == "b1a"
    assert res_a["stats"].get("delta_ok", 0) > 0    # delta 真的算出来了


def test_replay_cd13_profile_opens_where_default_stays_flat(monkeypatch):
    n = 8
    prices = [2.85] * n
    cd = [0, 0, 0, 12, 13, 13, 13, 13]          # cd13 首穿在 i=4
    frame = _frame(n, prices, [2] * n, cd)      # setup 恒定 2：默认口径无信号
    monkeypatch.setattr(prp, "setup_by_session", lambda d, **kw: d)
    expiry = (date(2026, 10, 1) + timedelta(days=25)).strftime("%Y%m%d")
    contracts, closes = _bs_chain((2.60, 2.70, 2.72, 2.74), 2.85, 0.22, 25,
                                  expiry, frame["dt"], n)

    res_def = prp.run(frame, contracts, closes, underlying=SYM,
                      initial=500000.0, params=PaperParams())
    assert len(res_def["ledger"].shorts) == 0
    assert res_def["stats"].get("signal", 0) == 0

    res_cd = prp.run(frame, contracts, closes, underlying=SYM,
                     initial=500000.0,
                     params=PaperParams(profile_map={SYM: "high_vol_cd13"}))
    shorts = list(res_cd["ledger"].shorts.values())
    assert len(shorts) == 1
    assert res_cd["stats"].get("signal", 0) == 1
    assert shorts[0].reason.startswith("cd13")
    # 接货持有 ⇒ 出场规则里没有 DTE 强平
    assert res_cd["profile"]["rules"] == ["tp_pct"]
    assert res_cd["profile"]["accept_assignment"] is True
