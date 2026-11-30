"""回放口径 P1.1：日级「可成交」探针 + 三段窗口 + 空仓率分母。

背景（2026-11-30）
------------------
回放结果里「拦：无合适合约 53 次」「空仓率接近 100%」混了三件完全不同的事：
无期权行情（数据边界）/ 有行情但无合规候选（选档口径）/ 有候选但空仓（策略行为）。
本模块把它们分开，并锁两条不变量：

1. 探针**只读**——不建仓、不改账本（无信号数据上仍能分类，但零成交）；
2. ``cycle_stats`` 给 ``day_quality`` 时，空仓率分母只算可成交日；
   不给（实时账本路径）就置 ``None``，不猜、不静默填 0。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from nanobot_quant.ashare import paper_replay as prp
from nanobot_quant.ashare.paper_ledger import PaperLedger


# ── 合成数据：ETF 3 个交易日，期权只覆盖第 2、3 天 ─────────────────


DAYS = ("2026-10-01", "2026-10-02", "2026-10-03")
BARS_PER_DAY = 30


def _write_etf(path, step=-0.002, start_price=3.0):
    rows = ["stime,amount,close,high,low,open,openInterest,preClose"]
    for di in range(len(DAYS)):
        t0 = datetime(2026, 10, 1 + di, 9, 30)
        for i in range(BARS_PER_DAY):
            t = t0 + timedelta(minutes=i)
            px = start_price + step * (di * BARS_PER_DAY + i)
            rows.append(f"{t:%Y%m%d%H%M%S},1,{px:.4f},{px + 0.001:.4f},"
                        f"{px - 0.001:.4f},{px:.4f},0,{px:.4f}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _write_option_shard(path, code="510050SH_202612P02600", px=0.05, skip_first_day=True):
    """期权行情只覆盖第 2 天起（第 1 天 = 完全无行情）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = ["ts,code,open,high,low,close,volume,amount"]
    for di in range(len(DAYS)):
        if skip_first_day and di == 0:
            continue
        t0 = datetime(2026, 10, 1 + di, 9, 30)
        for i in range(BARS_PER_DAY):
            t = t0 + timedelta(minutes=i)
            rows.append(f"{t:%Y%m%d%H%M%S},{code},{px},{px},{px},{px},10,1")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _write_contracts(path, expiry="20261223"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "undl,code,month,type,strike,expire,mult,tick\n"
        f"510050.SH,510050SH_202612P02600,202612,P,2.60,{expiry},10000,0.0001\n",
        encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_paper_dir(tmp_path, monkeypatch):
    """回放结果别写进真持久卷（/data/legion/credentials/ashare_paper）。"""
    monkeypatch.setattr(prp, "paper_dir", lambda: tmp_path / "paper")


@pytest.fixture()
def dataset(tmp_path):
    root = tmp_path / "ashare_data"
    etf_run = root / "qmt-etf-1m" / "run_20261001_090000"
    etf_run.mkdir(parents=True)
    etf_csv = etf_run / "510050_SH_1m.csv"
    _write_etf(etf_csv)

    opt_run = root / "qmt-option-1m" / "run_20261001_100000"
    _write_option_shard(opt_run / "opt1m_510050SH_202612_p01.csv")

    contracts = root / "qmt-option-1m" / "meta_run_20261001" / "contracts_all.csv"
    _write_contracts(contracts)
    return {"root": root, "etf_csv": etf_csv, "opt_dir": opt_run,
            "contracts": contracts}


def _run(dataset, **kw):
    base = dict(etf_csv=str(dataset["etf_csv"]),
                opt_dirs=[str(dataset["opt_dir"])],
                contracts_csv=str(dataset["contracts"]),
                underlying="510050.SH", initial=500000.0, arms="a",
                min_dte=6, max_dte=400)
    base.update(kw)
    return prp.run_replay(**base)


# ── 三段窗口 ────────────────────────────────────────────────


def test_window_splits_trading_days_into_tradable_and_not(dataset):
    w = _run(dataset)["data_window"]
    assert w["etf_days"] == 3
    assert w["overlap_days"] == 2          # 第 2、3 天有期权行情
    assert w["no_option_days"] == 1
    assert w["no_option_pre_days"] == 1    # 缺的是开头那一天
    assert w["no_option_post_days"] == 0


def test_report_states_uncarvable_days_and_denominator_rule(dataset):
    md = _run(dataset)["markdown"]
    assert "有效重叠区间（可成交）" in md
    assert "不可成交：1 个交易日无期权行情" in md
    assert "不进循环效率分母" in md


# ── 日级探针 ────────────────────────────────────────────────


def test_probe_classifies_every_trading_day_once(dataset):
    """每天必须落进且只落进一类：eligible / no_candidate / no_option。"""
    cyc = _run(dataset)["arms"]["A"]["cycle"]
    assert cyc["no_option_days"] == 1
    assert cyc["eligible_days"] + cyc["no_candidate_days"] == 2
    assert cyc["observed_days"] == 3


def test_probe_uses_same_filters_as_entry(dataset):
    """max_dte 收窄到 35 天 → 该合约不合规 → 从 eligible 掉到 no_candidate。"""
    a = _run(dataset)["arms"]["A"]["cycle"]
    assert a["eligible_days"] == 2
    b = _run(dataset, max_dte=35)["arms"]["A"]["cycle"]
    assert b["eligible_days"] == 0
    assert b["no_candidate_days"] == 2


def test_probe_is_read_only(dataset, tmp_path):
    """无买9 信号的数据上：探针照常分类，但零成交、净值不动。

    这是「探针不进决策路径」的直接证据 —— 它只读链与价格。
    """
    root = tmp_path / "rising"
    etf_run = root / "qmt-etf-1m" / "run_20261001_090000"
    etf_run.mkdir(parents=True)
    etf_csv = etf_run / "510050_SH_1m.csv"
    _write_etf(etf_csv, step=+0.002)          # 一路上涨 → 永远不出现买9
    p = prp.run_replay(etf_csv=str(etf_csv),
                       opt_dirs=[str(dataset["opt_dir"])],
                       contracts_csv=str(dataset["contracts"]),
                       underlying="510050.SH", initial=500000.0, arms="a",
                       min_dte=6, max_dte=400)
    a = p["arms"]["A"]
    assert a["fills"] == 0 and a["shorts"] == []
    assert a["equity"] == pytest.approx(500000.0)
    cyc = a["cycle"]
    # 探针仍然给出分类（不是靠成交触发的度量）
    assert cyc["eligible_days"] + cyc["no_candidate_days"] + cyc["no_option_days"] == 3


def test_both_arms_share_same_day_quality(dataset):
    """两臂只差出场规则，链数据相同 ⇒ 日级分类必须一致。"""
    p = _run(dataset, arms="both")
    qa = {k: p["arms"]["A"]["cycle"][k] for k in
          ("eligible_days", "no_candidate_days", "no_option_days")}
    qb = {k: p["arms"]["B"]["cycle"][k] for k in qa}
    assert qa == qb


# ── cycle_stats 分母口径（单元级） ────────────────────────────


def _ledger_with_days(days, idle_days):
    """days[0] 建仓后当天平掉，其余天保持空仓（担保 0）。"""
    led = PaperLedger(initial_cash=100000.0, mult=10000,
                      fee_open=0.0, fee_close=1.7, fee_basis="measured")
    first = days[0]
    if first not in idle_days:
        r = led.sell_open(code="X1", underlying="510050.SH", strike=2.8,
                          expiry="20261223", qty=1, bar_close=0.05,
                          ts=f"{first}T09:31:00+08:00")
        assert r["ok"], r
    led.record_day(first)
    if "X1" in led.shorts:                      # 当天平掉，之后几天担保回零
        r = led.buy_close(code="X1", bar_close=0.04, ts=f"{first}T14:55:00+08:00")
        assert r["ok"], r
    for d in days[1:]:
        led.record_day(d)
    return led


def test_cycle_stats_eligible_denominator():
    days = ["2026-10-01", "2026-10-02", "2026-10-03"]
    led = _ledger_with_days(days, idle_days={"2026-10-02", "2026-10-03"})
    dq = {"eligible": ["2026-10-02", "2026-10-03"],
          "no_candidate": [],
          "no_option": ["2026-10-01"],
          "signal": ["2026-10-02"]}
    cyc = led.cycle_stats(trading_days=days, day_quality=dq)
    assert cyc["observed_days"] == 3
    assert cyc["idle_days"] == 2                 # 旧口径：全体交易日
    assert cyc["eligible_days"] == 2
    assert cyc["idle_days_eligible"] == 2        # 旧口径里那 2 天恰好都可成交
    assert cyc["idle_rate_eligible_pct"] == pytest.approx(100.0)
    assert cyc["signal_days"] == 1
    assert cyc["no_option_days"] == 1
    assert cyc["no_candidate_days"] == 0


def test_cycle_stats_without_day_quality_is_none_not_zero():
    """实时账本不传 day_quality：新字段必须是 None（不猜、不静默填 0）。"""
    led = _ledger_with_days(["2026-10-01"], idle_days={"2026-10-01"})
    cyc = led.cycle_stats(trading_days=["2026-10-01"])
    for k in ("eligible_days", "no_candidate_days", "no_option_days",
              "signal_days", "idle_days_eligible", "idle_rate_eligible_pct"):
        assert k in cyc and cyc[k] is None, k


def test_cycle_stats_eligible_zero_days_does_not_divide_by_zero():
    led = _ledger_with_days(["2026-10-01"], idle_days={"2026-10-01"})
    cyc = led.cycle_stats(trading_days=["2026-10-01"],
                          day_quality={"eligible": [], "no_option": ["2026-10-01"]})
    assert cyc["eligible_days"] == 0
    assert cyc["idle_rate_eligible_pct"] is None


# ── 向后兼容：旧结果 JSON 无新字段 ─────────────────────────────


def test_result_payload_keeps_cycle_keys_for_old_records(dataset, tmp_path):
    """旧结果 JSON 没有 day_quality 字段也要能回看（页面按 undefined 降级）。"""
    p = _run(dataset)
    rid = prp.save_result(p)
    path = prp.results_dir() / f"{rid}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for arm in data["arms"].values():
        for k in ("eligible_days", "no_candidate_days", "no_option_days",
                  "signal_days", "idle_days_eligible"):
            arm["cycle"].pop(k, None)       # 模拟旧记录
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    back = prp.load_result(rid)
    assert back["ok"] is True
    assert "eligible_days" not in (back["arms"]["A"]["cycle"] or {})
