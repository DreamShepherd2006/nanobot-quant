"""期权链工作台（``ashare.chain_workbench``）单测。

覆盖：选档排序与 ``pick_put`` 逐位一致（单一来源）、往返后/打平回落口径、
两臂额度状态、按到期档过滤 + 「自动线选了别的档」提示、IV 分位查表。
纯函数 + monkeypatch，不打网络、不读真实磁盘。
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from nanobot_quant.ashare import chain_workbench as cwb
from nanobot_quant.ashare import iv_panel as ivp
from nanobot_quant.ashare import paper_strategy as ps

TODAY = date(2026, 11, 26)
EXP_20D = "20261216"      # 距 TODAY 20 天
EXP_40D = "20270105"      # 距 TODAY 40 天（超出默认 max_dte=35）


def _row(code, strike, expiry, bid, *, right="P", iv=0.25, delta=-0.2, dte=20,
         underlying="510050.SH"):
    return {"code": code, "right": right, "strike": strike, "expiry": expiry,
            "bid": bid, "ask": bid + 0.01, "mid": bid + 0.005, "iv": iv,
            "delta": delta, "dte": dte, "otm_pct": 5.5, "underlying": underlying}


def _p(**kw):
    base = dict(min_dte=6, max_dte=35, min_distance_pct=5.0, band_pct=12.0,
                max_per_underlying=3, max_total=6)
    base.update(kw)
    return ps.PaperParams(**base)


# ── 选档：rank_puts 是唯一实现，pick_put 取第一项 ─────────────

def test_rank_puts_sorted_desc_and_matches_pick_put():
    chain = [
        _row("A", 2.70, EXP_20D, 0.0300),
        _row("B", 2.60, EXP_20D, 0.0200),
        _row("C", 2.55, EXP_20D, 0.0900),   # 更虚值但权利金厚 → 收益率更高
    ]
    ranked = ps.rank_puts(chain, spot=2.85, today=TODAY, params=_p())
    assert [r["code"] for r in ranked][0] == "C"
    ys = [r["net_yield_pct"] for r in ranked]
    assert ys == sorted(ys, reverse=True)
    assert ps.pick_put(chain, spot=2.85, today=TODAY, params=_p())["code"] == "C"


def test_rank_puts_tie_keeps_input_order_like_old_pick():
    chain = [_row("X1", 2.70, EXP_20D, 0.0300), _row("X2", 2.70, EXP_20D, 0.0300)]
    ranked = ps.rank_puts(chain, spot=2.85, today=TODAY, params=_p())
    assert [r["code"] for r in ranked] == ["X1", "X2"]
    assert ps.pick_put(chain, spot=2.85, today=TODAY, params=_p())["code"] == "X1"


def test_rank_puts_filters_and_empty():
    assert ps.rank_puts([], spot=2.85, today=TODAY) == []
    assert ps.rank_puts([_row("A", 2.70, EXP_20D, 0.03)], spot=0, today=TODAY) == []
    # 太靠近平价（虚值不足 5%）→ 排除
    assert ps.rank_puts([_row("A", 2.84, EXP_20D, 0.03)], spot=2.85, today=TODAY) == []
    # 扣费后净权利金 <= 0 → 排除
    assert ps.rank_puts([_row("A", 2.70, EXP_20D, 0.00005)], spot=2.85, today=TODAY) == []
    # 到期窗口外 → 排除
    assert ps.rank_puts([_row("A", 2.70, EXP_40D, 0.03)], spot=2.85, today=TODAY) == []


# ── 已持仓合约排除（叠仓须换合约，不得反复选回同一档） ────────

def test_exclude_codes_picks_next_candidate_and_counts_held_pass():
    """同一标的有多个可卖合约：排除已持仓后应选次优档，并计数 held_pass。"""
    chain = [_row("A", 2.70, EXP_20D, 0.05),     # 净收益率更高
             _row("B", 2.65, EXP_20D, 0.03)]
    assert ps.pick_put(chain, 2.85, TODAY, _p())["code"] == "A"
    stats: dict = {}
    pick = ps.pick_put(chain, 2.85, TODAY, _p(), stats=stats,
                       exclude_codes={"A"})
    assert pick["code"] == "B"
    assert stats["held_pass"] == 1


def test_exclude_all_candidates_yields_none_with_held_pass():
    """唯一合格档已持仓 → 无候选，但必须区分于「市场真没货」。"""
    chain = [_row("A", 2.70, EXP_20D, 0.05)]
    stats: dict = {}
    assert ps.pick_put(chain, 2.85, TODAY, _p(), stats=stats,
                       exclude_codes={"A"}) is None
    assert stats["held_pass"] == 1


def test_exclude_does_not_count_contracts_that_never_passed_filters():
    """先过滤再排除：本来就不过滤的合约不得计入 held_pass（否则归因失真）。"""
    chain = [_row("A", 2.84, EXP_20D, 0.03)]     # strike 太靠近平价 → 距离不够
    stats: dict = {}
    assert ps.pick_put(chain, 2.85, TODAY, _p(), stats=stats,
                       exclude_codes={"A"}) is None
    assert "held_pass" not in stats


def test_no_exclude_keeps_old_behaviour():
    """不传 exclude_codes 时行为与旧实现逐位一致（页面工作台路径）。"""
    chain = [_row("A", 2.70, EXP_20D, 0.05), _row("B", 2.65, EXP_20D, 0.03)]
    stats: dict = {}
    assert ps.pick_put(chain, 2.85, TODAY, _p(), stats=stats)["code"] == "A"
    assert "held_pass" not in stats


# ── 候选表：口径与状态 ─────────────────────────────────────

def test_candidate_round_trip_and_breakeven_fields():
    rows = [_row("SOL-put", 2.70, EXP_20D, 0.0300)]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D,
                               underlying="510050.SH")
    assert len(out["rows"]) == 1
    r = out["rows"][0]
    # 净权利金 = 300 − 往返费 1.70（实测 0.00 开 + 1.70 平）；担保额 = 27000
    assert r["net_premium"] == pytest.approx(298.3)
    assert r["collateral"] == pytest.approx(27000)
    assert r["net_yield_pct"] == pytest.approx(298.3 / 27000 * 100, abs=1e-3)
    assert r["annual_pct"] == pytest.approx(r["net_yield_pct"] * 365 / 20, rel=1e-6)
    # 往返后 = 再扣 1 tick 滲点（手续费已在净权利金里扣过，不重复）
    assert r["round_trip_pct"] == pytest.approx((298.3 - 1.0) / 27000 * 100, abs=1e-6)
    # 打平回落 = 往返成本 ÷ 开仓权利金
    assert r["breakeven_drop_pct"] == pytest.approx(2.7 / 300 * 100, abs=1e-6)
    assert r["pick"] is True
    assert out["pick"] == "SOL-put"
    assert out["pick_other_expiry"] == ""


def test_candidates_only_puts_and_current_expiry():
    rows = [
        _row("P1", 2.70, EXP_20D, 0.0300),
        _row("C1", 3.00, EXP_20D, 0.0500, right="C"),   # call 不参与卖 put 候选
    ]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D)
    assert [r["code"] for r in out["rows"]] == ["P1"]


def test_candidates_warn_when_pick_is_other_expiry():
    # 更远到期档的收益率更高 → 自动线会选它，但页面在近月 tab 上
    rows = [
        _row("NEAR", 2.70, EXP_20D, 0.0300, dte=20),
        _row("FAR", 2.55, "20261231", 0.0800, dte=35),
    ]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D)
    assert out["pick"] == "FAR"
    assert out["pick_other_expiry"] == "20261231"
    assert [r["code"] for r in out["rows"]] == ["NEAR"]
    assert all(r["pick"] is False for r in out["rows"])


def test_arm_status_held_underlying_cap_and_total_cap():
    row = [_row("P1", 2.70, EXP_20D, 0.0300)]
    params = _p()
    # 已持有该合约
    out = cwb.build_candidates(row, 2.85, TODAY, params, expiry=EXP_20D,
                               underlying="510050.SH",
                               arm_shorts={"A": [{"code": "P1", "underlying": "510050.SH"}]})
    assert out["rows"][0]["arms"]["A"] == {"ok": False, "label": "已持有"}
    # 本标的已满 3 张
    three = [{"code": f"Z{i}", "underlying": "510050.SH"} for i in range(3)]
    out = cwb.build_candidates(row, 2.85, TODAY, params, expiry=EXP_20D,
                               underlying="510050.SH", arm_shorts={"A": three})
    assert out["rows"][0]["arms"]["A"]["ok"] is False
    assert "本标的满" in out["rows"][0]["arms"]["A"]["label"]
    # 总额满 6 张（其他标的）
    six = [{"code": f"Y{i}", "underlying": "510300.SH"} for i in range(6)]
    out = cwb.build_candidates(row, 2.85, TODAY, params, expiry=EXP_20D,
                               underlying="510050.SH", arm_shorts={"A": six})
    assert out["rows"][0]["arms"]["A"]["label"].startswith("总额满")
    # 空仓 → 可开
    out = cwb.build_candidates(row, 2.85, TODAY, params, expiry=EXP_20D,
                               underlying="510050.SH", arm_shorts={"A": []})
    assert out["rows"][0]["arms"]["A"] == {"ok": True, "label": "可开"}


def test_iv_percentile_wired_by_callback():
    rows = [_row("P1", 2.70, EXP_20D, 0.0300, iv=0.32)]
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D,
                               iv_pct_fn=lambda iv, dte: 87.5 if iv == 0.32 else None)
    assert out["rows"][0]["iv_pct"] == pytest.approx(87.5)
    # 回调返回 None（桶无样本）→ 保持 None，不写成 0
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D,
                               iv_pct_fn=lambda iv, dte: None)
    assert out["rows"][0]["iv_pct"] is None


def test_iv_percentile_uses_atm_reference_not_contract_iv():
    """分位基准必须是该到期档的 ATM put IV（历史桶里存的是 ATM）。

    拿深虚值合约自己的 IV 去比会因 skew 恒落在高位，页面会一直报「超贵」。
    """
    rows = [
        _row("ATM", 2.85, EXP_20D, 0.0500, iv=0.145, delta=-0.54),    # 参考档，不进候选
        _row("DEEP1", 2.70, EXP_20D, 0.0300, iv=0.165, delta=-0.13),
        _row("DEEP2", 2.65, EXP_20D, 0.0045, iv=0.185, delta=-0.074),
    ]
    seen = []
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D,
                               iv_pct_fn=lambda iv, dte: seen.append(iv) or 100.0)
    # 回调只收到一次 ATM 参考值，不是逐行合约 IV
    assert seen == [0.145]
    cand = {r["code"]: r for r in out["rows"]}
    assert set(cand) == {"DEEP1", "DEEP2"}
    assert {r["iv_pct"] for r in cand.values()} == {100.0}   # 同到期同值
    assert {round(r["atm_iv"], 3) for r in cand.values()} == {0.145}
    assert cand["DEEP1"]["iv"] == 0.165                      # 合约自身 IV 照旧展示


def test_atm_iv_ref_falls_back_to_nearest_strike_without_delta():
    puts = [
        {"code": "A", "expiry": EXP_20D, "strike": 2.60, "iv": 0.20, "delta": None},
        {"code": "B", "expiry": EXP_20D, "strike": 2.85, "iv": 0.145, "delta": None},
    ]
    assert cwb._atm_iv_ref(puts, EXP_20D, 2.85) == pytest.approx(0.145)
    # 缺 strike 时用 |Δ| 距 0.5 最近（ATM），不是 |Δ| 最小（最虚值）
    nk = [
        {"code": "V", "expiry": EXP_20D, "strike": None, "iv": 0.19, "delta": -0.03},
        {"code": "ATM", "expiry": EXP_20D, "strike": None, "iv": 0.145, "delta": -0.52},
    ]
    assert cwb._atm_iv_ref(nk, EXP_20D, 2.85) == pytest.approx(0.145)
    # 深虚值 |Δ| 再小也不会被当成 ATM（strike 距离优先）
    deep = [
        {"code": "D", "expiry": EXP_20D, "strike": 2.65, "iv": 0.19, "delta": -0.03},
        {"code": "ATM", "expiry": EXP_20D, "strike": 2.85, "iv": 0.145, "delta": -0.54},
    ]
    assert cwb._atm_iv_ref(deep, EXP_20D, 2.864) == pytest.approx(0.145)


def test_candidates_otm_pct_uses_spot_basis():
    """虚值% 必须与 ``min_distance_pct`` 同源（现货），不能郿链行的 F 口径。"""
    rows = [_row("P1", 2.70, EXP_20D, 0.0300)]   # _row 自带 otm_pct=5.5（F 口径）
    out = cwb.build_candidates(rows, 2.85, TODAY, _p(), expiry=EXP_20D)
    r = out["rows"][0]
    assert r["otm_pct"] == pytest.approx((2.85 - 2.70) / 2.85 * 100, abs=1e-6)
    assert r["otm_pct"] != pytest.approx(5.5)
    assert out["params"]["otm_basis"] == "spot"
    assert out["params"]["iv_pct_basis"] == "atm_put"
    assert out["params"]["iv_src"] == ""      # 未传时为空串（页面不提示）


def test_params_snapshot_exposes_effective_values():
    out = cwb.build_candidates([], 2.85, TODAY, _p(min_distance_pct=6.5))
    p = out["params"]
    assert p["min_dte"] == 6 and p["max_dte"] == 35
    assert p["min_distance_pct"] == 6.5
    assert p["fee_open"] == 0.0 and p["fee_close"] == 1.70
    assert p["fee_basis"] == "measured" and p["fee_round_trip"] == pytest.approx(1.70)
    assert p["mult"] == 10000


# ── IV 分位：一次读盘、批量查 ─────────────────────────────

def test_percentile_in_pure():
    buckets = [(0.0, 3.0, []), (8.0, 16.0, [0.10, 0.20, 0.30, 0.40])]
    assert ivp.percentile_in(buckets, 10, 0.25) == pytest.approx(50.0, abs=1e-6)
    assert ivp.percentile_in(buckets, 10, 0.05) == pytest.approx(0.0)
    assert ivp.percentile_in(buckets, 10, 0.99) == pytest.approx(100.0)
    # 桶无样本 / DTE 不落任何桶 / 输入缺失 → None（页面显示 —，不是 0）
    assert ivp.percentile_in(buckets, 1, 0.2) is None
    assert ivp.percentile_in(buckets, 50, 0.2) is None
    assert ivp.percentile_in(buckets, None, 0.2) is None
    assert ivp.percentile_in(buckets, 10, None) is None


def test_bucket_percentile_reads_cache(monkeypatch):
    payload = {"ok": True, "buckets": [
        {"lo": 8.0, "hi": 16.0, "_values": [0.10, 0.20, 0.30, 0.40]}]}
    monkeypatch.setattr(ivp, "_as_dirs", lambda src: ["d"])
    monkeypatch.setattr(ivp, "_cache_path", lambda dirs, undl: "cache.json")
    monkeypatch.setattr(ivp, "_read_cache", lambda p: payload)
    assert ivp.bucket_percentile("510050.SH", 10, 0.20) == pytest.approx(50.0, abs=1e-6)
    assert ivp.bucket_percentile("510050.SH", 1, 0.20) is None


def test_percentile_in_includes_bucket_upper_bound():
    """桶上下界是闭区间（与 summarize 同口径）。

    原来用左闭右开，dte=7/15/25/40 这些边界日拿不到任何桶，即便该桶有数据。
    """
    buckets = [(4.0, 7.0, [0.10, 0.20]), (8.0, 15.0, [0.10, 0.20])]
    assert ivp.percentile_in(buckets, 7, 0.10) == pytest.approx(50.0, abs=1e-6)
    assert ivp.percentile_in(buckets, 15, 0.20) == pytest.approx(100.0, abs=1e-6)
    # 桶间空隙（7<d<8）仍不归属任何桶
    assert ivp.percentile_in(buckets, 7.5, 0.10) is None


def test_bucket_values_prefers_in_memory_payload(monkeypatch):
    """``panel()`` 刚算完时磁盘缓存可能还没落盘 —— 内存优先，不能再摆 ``—``。"""
    payload = {"ok": True, "buckets": [
        {"lo": 26.0, "hi": 40.0, "_values": [0.13, 0.14, 0.15]}]}
    monkeypatch.setattr(ivp, "_state_of",
                        lambda u: {"status": "ready", "payload": payload})
    monkeypatch.setattr(ivp, "_as_dirs", lambda src=None: [])
    bv = ivp.bucket_values("510050.SH")
    assert bv == [(26.0, 40.0, [0.13, 0.14, 0.15])]
    assert ivp.bucket_source("510050.SH") == "memory"
    assert ivp.percentile_in(bv, 27, 0.14) == pytest.approx(200 / 3, abs=0.01)


def test_bucket_values_skips_legacy_cache_without_values(tmp_path, monkeypatch):
    """旧版缓存（无 ``_values``）会被当 miss —— 否则分位恒为 ``—`` 且无从得知。"""
    run = tmp_path / "qmt-option-1m" / "run_A"
    run.mkdir(parents=True)
    (run / "opt1m_510050.SH.csv").write_text("x", encoding="utf-8")
    monkeypatch.setattr(ivp, "find_option_dirs", lambda: [run])
    monkeypatch.setattr(ivp, "_state_of", lambda u: {"status": "idle"})
    p = ivp._cache_path([run], "510050.SH")
    p.parent.mkdir(parents=True, exist_ok=True)

    p.write_text(json.dumps({"ok": True, "buckets": [{"lo": 26, "hi": 40}]}),
                 encoding="utf-8")
    assert ivp.bucket_values("510050.SH") == []
    assert ivp.bucket_source("510050.SH") == "none"

    p.write_text(json.dumps({"ok": True, "buckets": [
        {"lo": 26, "hi": 40, "_values": [0.14, 0.15]}]}), encoding="utf-8")
    assert ivp.bucket_values("510050.SH") == [(26.0, 40.0, [0.14, 0.15])]
    assert ivp.bucket_source("510050.SH") == "disk"


def test_public_strips_internal_values_without_mutating():
    payload = {"ok": True, "buckets": [{"lo": 0.0, "hi": 3.0, "_values": [0.1],
                                        "days": 1}]}
    pub = ivp._public(payload)
    assert "_values" not in pub["buckets"][0]
    assert pub["buckets"][0]["days"] == 1
    # 原 payload 不受影响（缓存要留着给 bucket_percentile 用）
    assert payload["buckets"][0]["_values"] == [0.1]
