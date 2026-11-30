"""P1 口径修正（B1 冻结后第一批）：费用双轨 / 逐合约乘数 / 资金循环四指标。

对应 docs/quant-system.md §33.89.4 与 spec v5.1-r5（`b1_v5.1-r5`）：
- 费用：实测 `0.00 / 1.70`，旧 `1.20` 只作保守档；每笔成交落 `fee_basis`；
- 乘数：逐合约 `mult`（510500 = 10,180），不得静默按 10,000 算；
- 循环效率：`holding_days` / `collateral_days` / `idle_days` / `reopen_gap`。
"""

from __future__ import annotations

import pytest

from nanobot_quant.ashare.paper_ledger import (
    FEE_BASIS_CONSERVATIVE,
    FEE_BASIS_LEGACY,
    FEE_BASIS_MEASURED,
    FEE_CLOSE_CONSERVATIVE,
    FEE_CLOSE_MEASURED,
    FEE_OPEN_CONSERVATIVE,
    FEE_OPEN_MEASURED,
    PaperLedger,
)
from nanobot_quant.ashare.paper_strategy import PaperParams


def _ledger(**kw) -> PaperLedger:
    base = {"initial_cash": 1_000_000.0, "cash": 1_000_000.0, "mult": 10_000}
    base.update(kw)
    return PaperLedger(**base)


# ── ① 费用双轨 ────────────────────────────────────────────


def test_default_fee_is_measured_not_1_2():
    led = _ledger()
    assert (led.fee_open, led.fee_close) == (FEE_OPEN_MEASURED, FEE_CLOSE_MEASURED)
    assert led.fee_basis == FEE_BASIS_MEASURED
    r = led.sell_open(code="A", underlying="510050.SH", strike=2.80,
                      expiry="20261223", qty=1, bar_close=0.09, ts="t1")
    assert r["ok"] is True
    assert r["fill"]["fee"] == 0.0
    assert r["fill"]["fee_basis"] == FEE_BASIS_MEASURED


def test_conservative_basis_is_explicit_and_labeled():
    led = _ledger(fee_open=FEE_OPEN_CONSERVATIVE, fee_close=FEE_CLOSE_CONSERVATIVE,
                  fee_basis=FEE_BASIS_CONSERVATIVE)
    r = led.sell_open(code="A", underlying="510050.SH", strike=2.80,
                      expiry="20261223", qty=1, bar_close=0.09, ts="t1")
    assert r["fill"]["fee"] == pytest.approx(1.20)
    assert r["fill"]["fee_basis"] == FEE_BASIS_CONSERVATIVE


def test_params_basis_helper_and_fail_closed():
    p = PaperParams()
    assert (p.fee_open, p.fee_close) == (0.0, 1.70)
    assert p.fee_round_trip == pytest.approx(1.70)
    p2 = PaperParams.from_fee_basis(FEE_BASIS_CONSERVATIVE)
    assert (p2.fee_open, p2.fee_close) == (1.20, 1.70)
    assert p2.fee_round_trip == pytest.approx(2.90)
    with pytest.raises(ValueError):
        PaperParams.from_fee_basis("nope")
    with pytest.raises(ValueError):
        PaperParams(fee_basis="nope")


def test_state_roundtrip_keeps_basis_and_marks_legacy():
    led = _ledger()
    led.sell_open(code="A", underlying="510050.SH", strike=2.80,
                  expiry="20261223", qty=1, bar_close=0.09, ts="t1")
    led.record_day("2026-11-25")
    st = led.to_state()
    assert st["fee_basis"] == FEE_BASIS_MEASURED
    again = PaperLedger.from_state(st)
    assert again.fee_basis == FEE_BASIS_MEASURED
    assert again.day_log == led.day_log

    # 旧状态（未标 basis、费用是 1.2 假设值）不得被冒充成 measured
    legacy = dict(st)
    legacy.pop("fee_basis")
    legacy["fee_open"] = 1.2
    led2 = PaperLedger.from_state(legacy)
    assert led2.fee_basis == FEE_BASIS_LEGACY


# ── ② 逐合约乘数 ──────────────────────────────────────────


def test_per_contract_multiplier_510500():
    led = _ledger(mult_by_code={"9001.SHO": 10_180},
                  mult_source_by_code={"9001.SHO": "contracts_snapshot"})
    assert led.mult_for("9001.SHO") == 10_180
    assert led.mult_for("unknown") == 10_000          # 未知回退全局，但会如实标来源
    r = led.sell_open(code="9001.SHO", underlying="510500.SH", strike=6.00,
                      expiry="20261223", qty=1, bar_close=0.10, ts="t1")
    assert r["ok"] is True
    assert r["fill"]["mult"] == 10_180
    assert r["fill"]["mult_source"] == "contracts_snapshot"
    assert led.shorts["9001.SHO"].mult == 10_180
    assert led.collateral_locked() == pytest.approx(6.00 * 10_180)


def test_explicit_mult_argument_wins_and_is_labeled():
    led = _ledger()
    r = led.sell_open(code="X", underlying="510500.SH", strike=6.00,
                      expiry="20261223", qty=1, bar_close=0.10, ts="t1",
                      mult=10_180, mult_source="inferred_from_adjustment")
    assert r["fill"]["mult"] == 10_180
    assert r["fill"]["mult_source"] == "inferred_from_adjustment"


def test_mult_by_code_survives_state_roundtrip():
    led = _ledger(mult_by_code={"9001.SHO": 10_180},
                  mult_source_by_code={"9001.SHO": "contracts_snapshot"})
    again = PaperLedger.from_state(led.to_state())
    assert again.mult_for("9001.SHO") == 10_180
    assert again.mult_source_for("9001.SHO") == "contracts_snapshot"


# ── ③ 资金循环四指标 ──────────────────────────────────────


def test_cycle_stats_holding_idle_gap_and_collateral_days():
    led = _ledger()
    # 第 1 个交易日：开 A（担保 2.80×10000）
    led.sell_open(code="A", underlying="510050.SH", strike=2.80,
                  expiry="20261223", qty=1, bar_close=0.09, ts="2026-11-02 09:31:00")
    led.record_day("2026-11-02")
    # 第 2 个交易日：平 A（持有 1 个交易日），收盘时无仓 → 计 idle
    led.buy_close(code="A", bar_close=0.04, ts="2026-11-03 14:00:00")
    led.record_day("2026-11-03")
    # 第 3 个交易日：开 B（担保 2.90×10000）
    led.sell_open(code="B", underlying="510050.SH", strike=2.90,
                  expiry="20261223", qty=1, bar_close=0.08, ts="2026-11-04 09:31:00")
    led.record_day("2026-11-04")

    s = led.cycle_stats(trading_days=["2026-11-02", "2026-11-03", "2026-11-04"])
    assert s["basis"] == "trading"
    assert s["observed_days"] == 3
    assert s["holding_days"]["n"] == 1
    assert s["holding_days"]["median"] == pytest.approx(1.0)
    assert s["idle_days"] == 1
    assert s["reopen_gap_days"]["n"] == 1
    assert s["reopen_gap_days"]["median"] == pytest.approx(1.0)
    assert s["collateral_days"] == pytest.approx(28_000 + 0 + 29_000)
    assert s["collateral_days_unit"] == "元·天"


def test_cycle_stats_falls_back_to_calendar_and_flags_basis():
    led = _ledger()
    led.sell_open(code="A", underlying="510050.SH", strike=2.80,
                  expiry="20261223", qty=1, bar_close=0.09, ts="2026-11-02 09:31:00")
    led.buy_close(code="A", bar_close=0.04, ts="2026-11-06 14:00:00")
    s = led.cycle_stats()
    assert s["basis"] == "calendar"          # 没有交易日索引时必须显式退让
    assert s["holding_days"]["median"] == pytest.approx(4.0)


def test_record_day_is_idempotent_and_sorts():
    led = _ledger()
    led.record_day("2026-11-04")
    led.record_day("2026-11-02")
    led.record_day("2026-11-04")
    assert [r["day"] for r in led.day_log] == ["2026-11-02", "2026-11-04"]
    assert led.record_day("2026-11-05", is_trading_day=False) is None
    assert len(led.day_log) == 2


def test_snapshot_exposes_fee_basis_and_mult_default():
    led = _ledger()
    snap = led.snapshot()
    assert snap["fee_basis"] == FEE_BASIS_MEASURED
    assert snap["fee_open"] == pytest.approx(0.0)
    assert snap["fee_close"] == pytest.approx(1.70)
    assert snap["mult_default"] == 10_000


# ── ④ 配置/账本费用口径迁移（2026-11-30 线上实测补洞） ────────────
#
# 背景：P1 把默认费用改成实测 0.00 / 1.70，但空间里的 `ashare_paper/config.json`
# 是 P1 之前写的（裸 `fee_open=1.20`、无 `fee_basis`），而 `_normalize` 是
# 「持久化 params 覆盖默认」⇒ 1.20 顶回去，候选表与实时账本仍按 1.20 记账，
# 与回放（0.00）两套口径。修法 = 费用只由 `fee_basis` 派生，且账本无成交时对齐。


def test_normalize_ignores_legacy_raw_fee_values():
    from nanobot_quant.ashare import paper_runner as pr

    cfg = pr.default_config()
    cfg["params"] = {k: v for k, v in cfg["params"].items() if k != "fee_basis"}
    cfg["params"]["fee_open"] = 1.20          # 旧假设值残留
    cfg["params"]["fee_close"] = 1.70
    out = pr._normalize(cfg)
    assert out["params"]["fee_basis"] == FEE_BASIS_MEASURED
    assert out["params"]["fee_open"] == pytest.approx(0.0)
    assert out["params"]["fee_close"] == pytest.approx(1.70)


def test_normalize_derives_fee_from_basis_not_raw_numbers():
    from nanobot_quant.ashare import paper_runner as pr

    cfg = pr.default_config()
    cfg["params"]["fee_basis"] = FEE_BASIS_CONSERVATIVE
    cfg["params"]["fee_open"] = 9.99           # 与基准矛盾 → 以基准为准
    cfg["params"]["fee_close"] = 9.99
    out = pr._normalize(cfg)
    assert out["params"]["fee_basis"] == FEE_BASIS_CONSERVATIVE
    assert out["params"]["fee_open"] == pytest.approx(FEE_OPEN_CONSERVATIVE)
    assert out["params"]["fee_close"] == pytest.approx(FEE_CLOSE_CONSERVATIVE)


def test_normalize_rejects_unknown_fee_basis():
    from nanobot_quant.ashare import paper_runner as pr

    cfg = pr.default_config()
    cfg["params"]["fee_basis"] = "whatever"
    with pytest.raises(ValueError):
        pr._normalize(cfg)


def test_sync_ledger_fees_adopts_params_when_no_fills():
    from nanobot_quant.ashare import paper_runner as pr

    led = _ledger(fee_open=FEE_OPEN_CONSERVATIVE, fee_close=FEE_CLOSE_CONSERVATIVE,
                  fee_basis=FEE_BASIS_LEGACY)
    assert pr.sync_ledger_fees(led, PaperParams(), log=False) is True
    assert led.fee_basis == FEE_BASIS_MEASURED
    assert led.fee_open == pytest.approx(0.0)


def test_sync_ledger_fees_keeps_ledger_caliber_when_fills_exist():
    """已有成交的账本不得回改费用 —— 否则同账内混口径、合计与现金对不上。"""
    from nanobot_quant.ashare import paper_runner as pr

    led = _ledger(fee_open=FEE_OPEN_CONSERVATIVE, fee_close=FEE_CLOSE_CONSERVATIVE,
                  fee_basis=FEE_BASIS_LEGACY)
    led.fills.append({"action": "sell_open", "code": "X", "fee": 1.2})
    assert pr.sync_ledger_fees(led, PaperParams(), log=False) is False
    assert led.fee_open == pytest.approx(FEE_OPEN_CONSERVATIVE)
    assert led.fee_basis == FEE_BASIS_LEGACY


def test_sync_ledger_fees_noop_when_already_aligned():
    from nanobot_quant.ashare import paper_runner as pr

    assert pr.sync_ledger_fees(_ledger(), PaperParams(), log=False) is False
