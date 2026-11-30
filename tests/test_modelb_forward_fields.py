"""模型 B 记录器 §33.87.10 第一档字段单测（决策行 / 三档估值 / 到期 / 资金快照）。

纪律（与实现一致）：
- 缺数据一律 ``null`` + 原因，**不估算**（真实账户资金：没有快照就 ``cash_real_available=null``）；
- 资金基准（§33.87.14）：默认以模拟池（50 万）作资金门输入，真实快照并列记录不参与判定；
  ``sim_capital=0`` 才退回旧口径——没有快照就 ``no_cash_data``；
- append-only，同一 observation_id 只写一行；
- ``missing`` 只表示「pnl 算不出来」，估值缺口记在 ``valuation_missing``。
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from nanobot_quant.ashare import account_snapshot as acct
from nanobot_quant.ashare import modelb_forward as mfw


# ── fixtures ────────────────────────────────────────────────

@pytest.fixture()
def root(tmp_path, monkeypatch):
    res = tmp_path / "research"
    monkeypatch.setattr(mfw, "research_dir", lambda: res)
    monkeypatch.setattr(mfw, "params_path", lambda: tmp_path / "params.json")
    return tmp_path


def _units(mult=10000, margin_unit=None, code="10012345.SHO"):
    entry = {"mult": mult}
    if margin_unit is not None:
        entry["margin_unit"] = margin_unit
    return {"units": {code.split(".")[0]: entry}, "source": "contracts_all.csv"}


def _patch_chain(monkeypatch, *, delta=-0.251, dte=25, bid=0.05, iv=0.4,
                 expiry="20261223", strike=4.0, units=None):
    monkeypatch.setattr(mfw, "update_bars", lambda *a, **k: {"error": "", "source": "t"})
    monkeypatch.setattr(mfw, "_chain_rows", lambda *a, **k: {
        "rows": [{"code": "10012345.SHO", "right": "P", "strike": strike,
                  "expiry": expiry, "dte": dte, "bid": bid, "ask": bid + 0.001,
                  "mid": bid + 0.0005, "iv": iv, "delta": delta}],
        "spot": 4.1, "error": ""})
    monkeypatch.setattr(mfw.tape, "load_contract_units",
                        lambda *a, **k: units if units is not None else _units())


def _patch_state(monkeypatch, state="R"):
    """把状态序列钉死，避免依赖真实 ADX/EMA 计算。"""
    monkeypatch.setattr(mfw, "state_series", lambda bars: [(0, state)])
    monkeypatch.setattr(mfw, "state_at", lambda states, dts: state)


# ── 决策行：拒绝原因优先级 / 资金门 ────────────────────────

def test_decision_state_gate_rejects_trend_up(root, monkeypatch):
    _patch_chain(monkeypatch)
    _patch_state(monkeypatch, "U")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["action"] == "reject" and row["reject_reason"] == "state_gate"
    assert row["state"] == "U" and row["rule_version"] == mfw.RULE_VERSION
    assert row["v"] == mfw.SCHEMA_VERSION


def test_decision_state_warmup_rejects(root, monkeypatch):
    _patch_chain(monkeypatch)
    _patch_state(monkeypatch, None)
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    assert mfw.load_decisions()[0]["reject_reason"] == "state_warmup"


def test_decision_no_contract_beats_cash_check(root, monkeypatch):
    monkeypatch.setattr(mfw, "update_bars", lambda *a, **k: {"error": "", "source": ""})
    monkeypatch.setattr(mfw, "_chain_rows", lambda *a, **k: {
        "rows": [], "spot": 4.0, "error": ""})
    _patch_state(monkeypatch, "R")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["reject_reason"] == "no_contract"
    # 资金基准（§33.87.14）：默认模拟池 50 万 → 门输入有值；真实快照仍为无
    assert row["cash_basis"] == "sim"
    assert row["cash_available_at_entry"] == pytest.approx(500000.0)
    assert row["cash_real_available"] is None and row["cash_src"] == "none"


def test_decision_dte_and_delta_gates(root, monkeypatch):
    _patch_state(monkeypatch, "R")
    _patch_chain(monkeypatch, dte=90)              # 超出 4~35 窗口
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    assert mfw.load_decisions()[0]["reject_reason"] == "dte_window"

    mfw.DECISION_FILE  # noqa: B018  (确保模块常量可用)
    mfw.decision_path().unlink()
    mfw.state_path().unlink()
    mfw.option_path().unlink()
    _patch_chain(monkeypatch, dte=10, delta=-0.05)  # 在窗口内但 delta 出带
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    assert mfw.load_decisions()[0]["reject_reason"] == "delta_band"


def test_decision_sim_capital_is_default_basis(root, monkeypatch):
    """默认（无参数文件）就以模拟池 50 万作资金门输入，无快照也能开仓——
    目的是验证决策逻辑，资金不该成为样本瓶颈（§33.87.14）。"""
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["action"] == "open" and row["reject_reason"] == ""
    assert row["cash_basis"] == "sim"
    assert row["cash_available_at_entry"] == pytest.approx(500000.0)
    assert row["cash_sim_capital"] == pytest.approx(500000.0)
    assert row["cash_real_available"] is None


def test_decision_no_cash_data_without_snapshot(root, monkeypatch):
    """模拟池关闭（sim_capital=0）后退回旧口径：没有快照就 no_cash_data。"""
    mfw.save_forward_config(sim_capital=0)
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["reject_reason"] == "no_cash_data"
    assert row["cash_basis"] == "none" and row["cash_available_at_entry"] is None
    assert row["cash_sim_capital"] is None
    assert row["cash_stale"] is None and row["collateral_self"] == pytest.approx(40000.0)


def test_decision_sim_capital_too_small_still_rejects(root, monkeypatch):
    """模拟池不是无底洞：低于自管担保额仍然 fail-closed（说明门真在看担保）。"""
    mfw.save_forward_config(sim_capital=1000.0)
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["reject_reason"] == "no_cash"
    assert row["cash_basis"] == "sim"
    assert row["cash_available_at_entry"] == pytest.approx(1000.0)
    assert row["cash_sim_capital"] == pytest.approx(1000.0)


def test_decision_open_with_cash_snapshot(root, monkeypatch):
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    acct.append_snapshot(day="20261128", cash_available=90000.0,
                         client_equity=120000.0, margin_occupied=30000.0,
                         source="settlement", asof="2026-11-28 15:00")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["action"] == "open" and row["reject_reason"] == ""
    # 模拟池优先：门输入 = 模拟池；真实快照并列记录、不参与判定
    assert row["cash_basis"] == "sim"
    assert row["cash_available_at_entry"] == pytest.approx(500000.0)
    assert row["cash_real_available"] == pytest.approx(90000.0)
    assert row["cash_src"] == "settlement" and row["cash_asof"] == "20261128"
    assert row["cash_age_days"] == 0 and row["cash_stale"] is False
    assert row["cash_check"] == "ok"
    # 资金门三口径（§33.87）：自管 100% 全损 / 毛交割需求 / 到期最大亏损
    assert row["collateral_self"] == pytest.approx(40000.0)
    assert row["gross_delivery_cash_need"] == pytest.approx(40000.0)
    assert row["premium_net_est"] == pytest.approx(0.05 * 10000 - mfw.FEE_SELL)
    assert row["max_loss_at_expiry"] == pytest.approx(
        40000.0 - (0.05 * 10000 - mfw.FEE_SELL))


def test_decision_snapshot_basis_when_sim_off(root, monkeypatch):
    """sim_capital=0 时退回快照基准：门输入 = 真实快照可用资金。"""
    mfw.save_forward_config(sim_capital=0)
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    acct.append_snapshot(day="20261128", cash_available=90000.0, source="settlement")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["action"] == "open" and row["cash_basis"] == "snapshot"
    assert row["cash_available_at_entry"] == pytest.approx(90000.0)
    assert row["cash_real_available"] == pytest.approx(90000.0)


def test_decision_no_cash_when_snapshot_short(root, monkeypatch):
    """模拟池关闭时旧口径：快照可用资金 < 自管担保 ⇒ no_cash。"""
    mfw.save_forward_config(sim_capital=0)
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    acct.append_snapshot(day="20261128", cash_available=1000.0, source="manual")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["reject_reason"] == "no_cash" and row["action"] == "reject"
    assert row["cash_basis"] == "snapshot"


def test_decision_exchange_collateral_from_contract_snapshot(root, monkeypatch):
    _patch_chain(monkeypatch, dte=10, units=_units(margin_unit=2680.0))
    _patch_state(monkeypatch, "R")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row = mfw.load_decisions()[0]
    assert row["collateral_exchange"] == pytest.approx(2680.0)
    assert row["collateral_exchange_src"] == "qmt_contracts_snapshot"
    assert row["collateral_exchange_asof"].endswith("contracts_all.csv")

    # 没有 margin_unit ⇒ null + 明确不可得，不填 0、不拿自管担保冒充
    mfw.decision_path().unlink()
    mfw.state_path().unlink()
    mfw.option_path().unlink()
    _patch_chain(monkeypatch, dte=10, units=_units())
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    row2 = mfw.load_decisions()[0]
    assert row2["collateral_exchange"] is None
    assert row2["collateral_exchange_src"] == "unavailable"


def test_decisions_append_only_once_per_observation(root, monkeypatch):
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    now = datetime(2026, 11, 28, 14, 50)
    r1 = mfw.record_observations(["510300.SH"], now=now)
    assert len(r1["decisions"]) == 1
    before = mfw.decision_path().read_bytes()
    r2 = mfw.record_observations(["510300.SH"], now=now)      # 同一天再记 ⇒ 跳过
    assert r2["decisions"] == []
    assert mfw.decision_path().read_bytes() == before


# ── 账户快照 ───────────────────────────────────────────────

def test_snapshot_identity_check(root):
    assert acct.check_identity(100.0, 150.0, 50.0) == "ok"
    assert acct.check_identity(100.0, 150.0, 40.0) == "mismatch"
    assert acct.check_identity(None, 150.0, 50.0) == "incomplete"
    rec = acct.append_snapshot(day="20261127", cash_available=100.0,
                               client_equity=150.0, margin_occupied=40.0,
                               source="settlement")
    assert rec["check"] == "mismatch" and rec["risk_ratio"] == pytest.approx(40 / 150, abs=1e-4)
    assert rec["cash_available"] == pytest.approx(100.0)     # 原值保留，不改写


def test_snapshot_validation(root):
    with pytest.raises(ValueError):
        acct.append_snapshot(source="wechat")                # 未知来源
    with pytest.raises(ValueError):
        acct.append_snapshot(day="20261128")                 # 三项都没给
    with pytest.raises(ValueError):
        acct.append_snapshot(day="28-11-2026", cash_available=1.0)   # 非法日期


def test_snapshot_derives_cash_and_respects_no_lookahead(root):
    acct.append_snapshot(day="20261128", client_equity=120000.0,
                         margin_occupied=30000.0, source="qmt")
    rec = acct.latest("20261128")
    assert rec["cash_available"] == pytest.approx(90000.0) and rec["cash_derived"] is True
    assert rec["age_days"] == 0
    # 决策日之前没有数据 ⇒ 不得用未来快照
    assert acct.latest("20261127") == {}
    # 超过 7 个自然日算陈旧（仍可用，但带 stale 标记）
    stale = acct.latest("20261210")
    assert stale["age_days"] == 12 and stale["stale"] is True


def test_snapshot_jsonl_is_append_only(root):
    acct.append_snapshot(day="20261127", cash_available=1.0, source="manual")
    first = acct.snapshot_path().read_bytes()
    acct.append_snapshot(day="20261128", cash_available=2.0, source="manual")
    data = acct.snapshot_path().read_bytes()
    assert data.startswith(first) and len(acct.load_snapshots()) == 2


# ── 结算：到期 / margin_days / 三档估值 ────────────────────

def _seed(entry_day="20261103", expiry="20261223", strike=4.0, bid=0.05,
          mult=10000):
    oid = f"510300.SH-{entry_day}"
    mfw._append(mfw.state_path(), {
        "v": 1, "rule_version": mfw.RULE_VERSION, "observation_id": oid,
        "symbol": "510300.SH", "spot": 4.0, "state": "R", "recorded_at": "x"})
    mfw._append(mfw.option_path(), {
        "v": 1, "rule_version": mfw.RULE_VERSION, "observation_id": oid,
        "symbol": "510300.SH", "contract": {
            "code": "10012345.SHO", "strike": strike, "expiry": expiry, "dte": 25,
            "bid": bid, "ask": bid + 0.001, "iv": 0.4, "mult": mult}})
    return oid


_DAYS = [("20261103", 4.0, 4.0, 4.0, 3.9), ("20261104", 4.0, 4.02, 4.03, 3.98),
         ("20261105", 4.02, 4.05, 4.06, 4.01), ("20261106", 4.05, 4.06, 4.07, 4.04),
         ("20261109", 4.06, 4.07, 4.08, 4.05), ("20261110", 4.07, 4.08, 4.09, 3.95)]


def test_settle_horizon_close_marks_exit_reason_and_margin_days(root, monkeypatch):
    _seed()
    monkeypatch.setattr(mfw, "_daily_bars", lambda *a, **k: _DAYS)
    monkeypatch.setattr(mfw, "_tape_quotes_for", lambda *a, **k: {
        "bid": 0.02, "ask": 0.03, "quote_ts": "2026-11-10 14:45", "age_min": 3.0})
    monkeypatch.setattr(mfw, "_option_close_at", lambda *a, **k: None)
    mfw.settle_outcomes(now=datetime(2026, 11, 28, 9, 0))
    row = mfw.load_outcomes()[0]
    assert row["option_exit_reason"] == "horizon_close" and row["exit_kind"] == "horizon"
    assert row["margin_days"] == pytest.approx(40000.0 * 5)
    assert row["fee_open"] == mfw.FEE_SELL and row["fee_close"] == mfw.FEE_BUY
    assert row["valuation_a"] == pytest.approx(300.0)      # 0.03 × 10000
    assert row["valuation_a_src"] == "tape_ask"
    assert row["valuation_missing"] == ["no_b_close", "no_c_iv_or_spot"] or \
        row["valuation_missing"] == ["no_b_close"]
    assert row["assignment_qty"] is None and row["delivery_qty"] is None
    assert row["assignment_na_reason"] == "research_recorder_no_position"


def test_settle_expiry_otm_keeps_full_premium(root, monkeypatch):
    _seed(expiry="20261106")
    days = [("20261103", 4.0, 4.0, 4.0, 3.9), ("20261104", 4.0, 4.02, 4.03, 3.98),
            ("20261105", 4.02, 4.05, 4.06, 4.01), ("20261106", 4.05, 4.10, 4.12, 4.05),
            ("20261109", 4.10, 4.11, 4.12, 4.09), ("20261110", 4.11, 4.12, 4.13, 4.10)]
    monkeypatch.setattr(mfw, "_daily_bars", lambda *a, **k: days)
    monkeypatch.setattr(mfw, "_tape_quotes_for", lambda *a, **k: None)
    mfw.settle_outcomes(now=datetime(2026, 11, 28, 9, 0))
    row = mfw.load_outcomes()[0]
    assert row["option_exit_reason"] == "to_expiry_otm"
    assert row["expiry_day"] == "20261106" and row["expiry_itm_status"] == "otm"
    assert row["exercise_status"] == "otm_expired_unexercised"
    assert row["put"]["pnl_yuan"] == pytest.approx(0.05 * 10000 - mfw.FEE_SELL, abs=0.01)
    assert row["fee_close"] == 0.0 and row["valuation_a_src"] == "settlement_intrinsic"
    assert row["valuation_a"] == pytest.approx(0.0)


def test_settle_expiry_itm_put_uses_close_not_settlement_field(root, monkeypatch):
    _seed(expiry="20261106")
    days = [("20261103", 4.0, 4.0, 4.0, 3.9), ("20261104", 3.98, 3.95, 4.0, 3.94),
            ("20261105", 3.92, 3.90, 3.96, 3.88), ("20261106", 3.85, 3.80, 3.86, 3.78),
            ("20261109", 3.80, 3.78, 3.82, 3.76), ("20261110", 3.78, 3.76, 3.80, 3.75)]
    monkeypatch.setattr(mfw, "_daily_bars", lambda *a, **k: days)
    monkeypatch.setattr(mfw, "_tape_quotes_for", lambda *a, **k: None)
    mfw.settle_outcomes(now=datetime(2026, 11, 28, 9, 0))
    row = mfw.load_outcomes()[0]
    intrinsic = 4.0 - 3.80                         # ETF 收盘 3.80 < strike 4.00
    assert row["option_exit_reason"] == "to_expiry_itm"
    assert row["expiry_itm_status"] == "itm"
    assert row["exercise_status"] == "itm_research_no_position"
    assert row["put"]["settle_close"] == pytest.approx(3.80)
    assert row["put"]["pnl_yuan"] == pytest.approx(
        (0.05 - intrinsic) * 10000 - mfw.FEE_SELL, abs=0.01)
    assert row["assignment_qty"] is None           # 研究侧不持仓，不编造指派量


def test_settle_valuation_b_and_c_and_iv_exit(root, monkeypatch):
    _seed()
    monkeypatch.setattr(mfw, "_daily_bars", lambda *a, **k: _DAYS)
    monkeypatch.setattr(mfw, "_tape_quotes_for", lambda *a, **k: {
        "bid": 0.02, "ask": 0.03, "quote_ts": "2026-11-10 14:45", "age_min": 0.0})
    monkeypatch.setattr(mfw, "_option_close_at", lambda *a, **k: {
        "px": 0.021, "ts": "20261110144500", "gap_min": 0.0})
    mfw.settle_outcomes(now=datetime(2026, 11, 28, 9, 0))
    row = mfw.load_outcomes()[0]
    assert row["valuation_b"] == pytest.approx(210.0)          # 0.021 × 10000
    assert row["valuation_b_src"] == "option_1m_close"
    assert row["valuation_c"] is not None and row["valuation_c"] > 0
    assert row["valuation_c_src"] == "bs_entry_iv"
    assert row["valuation_c_basis"] == "entry_iv + exit_daily_close_spot"
    assert row["iv_exit_b"] is not None and 0 < row["iv_exit_b"] < 5
    assert row["valuation_stale"] is False


def test_settle_stale_valuation_flags_old_quotes(root, monkeypatch):
    _seed()
    monkeypatch.setattr(mfw, "_daily_bars", lambda *a, **k: _DAYS)
    monkeypatch.setattr(mfw, "_tape_quotes_for", lambda *a, **k: {
        "bid": 0.02, "ask": 0.03, "quote_ts": "2026-11-10 09:00", "age_min": 40.0})
    monkeypatch.setattr(mfw, "_option_close_at", lambda *a, **k: {
        "px": 0.021, "ts": "20261110090000", "gap_min": 345.0})
    mfw.settle_outcomes(now=datetime(2026, 11, 28, 9, 0))
    row = mfw.load_outcomes()[0]
    assert row["valuation_stale"] is True
    assert row["valuation_max_gap"] == pytest.approx(345.0)


def test_option_close_at_reads_only_matching_shard(root, monkeypatch, tmp_path):
    data = tmp_path / "ashare_data" / "qmt-option-1m" / "run_20261127_000001"
    data.mkdir(parents=True)
    f = data / "opt1m_510300SH_202612_p01.csv"
    f.write_text(
        "code,ts,open,high,low,close,volume\n"
        "10012345.SHO,20261110144400,0.02,0.022,0.019,0.021,10\n"
        "10012345.SHO,20261110144600,0.021,0.023,0.02,0.022,20\n"
        "10099999.SHO,20261110144400,0.5,0.5,0.5,0.5,1\n",
        encoding="utf-8")
    monkeypatch.setattr(mfw, "_ashare_data_root", lambda: tmp_path / "ashare_data")
    got = mfw._option_close_at("510300.SH", "10012345.SHO", "20261223",
                               "20261110", "1445")
    assert got and got["px"] == pytest.approx(0.021)
    assert got["ts"] == "20261110144400" and got["gap_min"] == pytest.approx(1.0)


def test_option_close_at_returns_none_when_no_shard(root, monkeypatch, tmp_path):
    monkeypatch.setattr(mfw, "_ashare_data_root", lambda: tmp_path / "nope")
    assert mfw._option_close_at("510300.SH", "10012345.SHO", "20261223",
                                "20261110", "1445") is None


# ── 每日组合资金 ───────────────────────────────────────────

def test_portfolio_daily_null_when_no_snapshot(root):
    out = mfw.record_portfolio_daily(now=datetime(2026, 11, 28, 9, 5))
    row = out["row"]
    assert row["cash"] is None and row["source"] == "none"
    assert row["na_reason"] == "no_account_snapshot"
    assert row["open_collateral_self"] is None
    assert row["na_reason_position"] == "research_recorder_no_position"
    # 资金基准：组合行仍是真实账户口径（null），模拟池只并列记录
    assert row["cash"] is None and row["sim_capital"] == pytest.approx(500000.0)
    assert row["cash_basis"] == "sim"
    again = mfw.record_portfolio_daily(now=datetime(2026, 11, 28, 10, 0))
    assert again.get("skipped") == "recorded" and len(mfw.load_portfolio()) == 1


def test_portfolio_daily_follows_snapshot(root):
    acct.append_snapshot(day="20261128", cash_available=89747.04,
                         client_equity=120372.04, margin_occupied=30625.0,
                         source="settlement", asof="2026-11-28 15:00")
    row = mfw.record_portfolio_daily(now=datetime(2026, 11, 28, 9, 5))["row"]
    assert row["cash"] == pytest.approx(89747.04)
    assert row["equity"] == pytest.approx(120372.04)
    assert row["margin"] == pytest.approx(30625.0)
    assert row["source"] == "settlement" and row["check"] == "ok"
    assert row["na_reason"] == ""


# ── 汇总 ───────────────────────────────────────────────────

def test_files_summary_surfaces_new_files_and_counts(root, monkeypatch):
    _patch_chain(monkeypatch, dte=10)
    _patch_state(monkeypatch, "R")
    mfw.record_observations(["510300.SH"], now=datetime(2026, 11, 28, 14, 50))
    st = mfw.files_summary()
    assert st["decisions"]["rows"] == 1
    # 模拟池默打开：闸门全过 ⇒ 就是 open（不再被 no_cash_data 挡住）
    assert st["by_action"] == {"open": 1, "reject": 0}
    assert st["reject_reasons"] == {}
    assert st["cash_basis"]["gate_src"] == "sim"
    assert st["cash_basis"]["sim_capital"] == pytest.approx(500000.0)
    assert st["account"]["rows"] == 0 and st["account"]["latest"] == {}
    assert st["portfolio"]["rows"] == 0


def test_sim_capital_baseline_is_single_source():
    """资金基准只有一个家：包常量，模拟池 / 模拟账本 / 回放默认值同源（§33.87.14）。"""
    import dataclasses

    from nanobot_quant.ashare import SIM_CAPITAL_BASELINE
    from nanobot_quant.ashare import paper_replay
    from nanobot_quant.ashare.paper_ledger import PaperLedger

    assert SIM_CAPITAL_BASELINE == pytest.approx(500000.0)
    assert mfw.SIM_CAPITAL_BASELINE == SIM_CAPITAL_BASELINE
    assert mfw.DEFAULT_CFG["sim_capital"] == SIM_CAPITAL_BASELINE
    assert paper_replay.DEFAULT_INITIAL == SIM_CAPITAL_BASELINE
    default_cash = [f.default for f in dataclasses.fields(PaperLedger)
                    if f.name == "initial_cash"][0]
    assert default_cash == SIM_CAPITAL_BASELINE
