"""B1-A 评估矩阵（``paper_replay.run_matrix``）单测。

只锁结构不变量：**逐格独立**（每格 = 一个标的 × 一条臂，自建账本）、
单标的与单次回放逐位一致、不做跨格合计 / 平均 / 合并、输入 fail-closed。
不测策略经济性（回放不是策略回测）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from nanobot_quant.ashare import paper_replay as prp


# ── 合成数据（两标的，共用一套期权 shard 结构） ──────────────


def _write_etf(path, n=120, start_price=3.0, step=-0.002,
               t0=datetime(2026, 10, 1, 9, 30)):
    rows = ["stime,amount,close,high,low,open,openInterest,preClose"]
    for i in range(n):
        t = t0 + timedelta(minutes=i)
        px = start_price + step * i
        rows.append(f"{t:%Y%m%d%H%M%S},1,{px:.4f},{px + 0.001:.4f},"
                    f"{px - 0.001:.4f},{px:.4f},0,{px:.4f}")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _write_option_shard(path, code, n=120, px=0.05,
                        t0=datetime(2026, 10, 1, 9, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = ["ts,code,open,high,low,close,volume,amount"]
    for i in range(n):
        t = t0 + timedelta(minutes=i)
        rows.append(f"{t:%Y%m%d%H%M%S},{code},{px},{px},{px},{px},10,1")
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


@pytest.fixture()
def dataset(tmp_path):
    root = tmp_path / "ashare_data"
    etf_run = root / "qmt-etf-1m" / "run_20261001_090000"
    etf_run.mkdir(parents=True)

    etf_a = etf_run / "510050_SH_1m.csv"
    etf_b = etf_run / "588000_SH_1m.csv"
    _write_etf(etf_a)
    _write_etf(etf_b)

    opt_run = root / "qmt-option-1m" / "run_20261001_100000"
    _write_option_shard(opt_run / "opt1m_510050SH_202612_p01.csv",
                        "510050SH_202612P02800")
    _write_option_shard(opt_run / "opt1m_588000SH_202612_p01.csv",
                        "588000SH_202612P02800")

    contracts = root / "qmt-option-1m" / "meta_run_20261001" / "contracts_all.csv"
    contracts.parent.mkdir(parents=True)
    contracts.write_text(
        "undl,code,month,type,strike,expire,mult,tick\n"
        "510050.SH,510050SH_202612P02800,202612,P,2.80,20261223,10000,0.0001\n"
        "588000.SH,588000SH_202612P02800,202612,P,2.80,20261223,10000,0.0001\n",
        encoding="utf-8")

    return {"root": root, "etf_a": etf_a, "etf_b": etf_b,
            "opt_dir": opt_run, "contracts": contracts}


def _common(dataset, **kw):
    base = dict(opt_dirs=[str(dataset["opt_dir"])],
                contracts_csv=str(dataset["contracts"]),
                start="2026-10-01", end="2026-10-01")
    base.update(kw)
    return base


# ── 矩阵载荷 ─────────────────────────────────────────────


def test_run_matrix_cells_match_single_replay(dataset):
    """每格 = 单独跑一次 run_replay 的结果（逐位一致），不掺任何汇总。"""
    kw = _common(dataset, initial=500000, arms="a")
    single_a = prp.run_replay(etf_csv=str(dataset["etf_a"]),
                             underlying="510050.SH", **kw)
    single_b = prp.run_replay(etf_csv=str(dataset["etf_b"]),
                             underlying="588000.SH", **kw)
    out = prp.run_matrix(cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"])},
                                {"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
                         **kw)
    assert out["mode"] == "matrix"
    assert out["matrix"]["version"] == prp.MATRIX_VERSION
    assert out["matrix"]["symbols"] == ["510050.SH", "588000.SH"]
    assert out["matrix"]["arms"] == ["A"]
    cells = out["matrix"]["cells"]
    assert [(c["underlying"], c["arm"]) for c in cells] == [
        ("510050.SH", "A"), ("588000.SH", "A")]
    for cell, single in zip(cells, [single_a, single_b]):
        row = single["arms"]["A"]
        assert cell["equity"] == pytest.approx(row["equity"])
        assert cell["return_pct"] == pytest.approx(row["return_pct"])
        assert cell["realized"] == pytest.approx(row["realized"])
        assert cell["fills"] == row["fills"]
        assert cell["closes"] == row["closes"]
    # 载荷里没有跨格合计 / 均值字段（矩阵只并列、不汇总）
    assert "total" not in out["matrix"]
    assert "avg" not in out["matrix"]
    assert "summary" not in out


def test_run_matrix_three_arms_single_symbol(dataset):
    """B1-A 先跑的那一组：510050 × A/B/C 三格。"""
    events = []
    out = prp.run_matrix(
        cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"])}],
        progress=events.append,
        **_common(dataset, initial=500000, arms="abc"))
    # 进度事件带「格 i/N」+「标的·臂」，页面能看出矩阵进度而不是重置为 0%
    assert events and events[-1]["cell_total"] == 1
    assert any(e["cell_index"] == 1
               and (e.get("arm") or "").startswith("510050.SH") for e in events)
    assert out["matrix"]["arms"] == ["A", "B", "C"]
    assert [(c["underlying"], c["arm"]) for c in out["matrix"]["cells"]] == [
        ("510050.SH", "A"), ("510050.SH", "B"), ("510050.SH", "C")]
    assert len(out["per_symbol"]) == 1
    assert set(out["per_symbol"]["510050.SH"]["arms"]) == {"A", "B", "C"}
    md = out["markdown"]
    assert "B1-A 评估矩阵（1 标的 × 3 臂 = 3 格）" in md
    assert "## 矩阵（逐格独立）" in md
    assert "不得相加、不得跨臂平均、不得跨标的合并" in md
    assert "臂 C 固定持有" in md
    assert "逐标的明细 — 510050.SH" in md
    # guards 进载荷，页面可直接显示
    assert any("逐格独立" in g for g in out["guards"])
    assert any("臂 C" in g for g in out["guards"])
    # 默认 DTE 口径是自然日 ⇒ 必须显式告知「不是 B1-A 研究基准」
    assert any("B1-A 的研究基准是交易日" in g for g in out["guards"])


def test_run_matrix_trading_basis_guard(dataset):
    out = prp.run_matrix(
        cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"])}],
        **_common(dataset, initial=500000, arms="a", dte_basis="trading"))
    assert any("DTE 口径 = 交易日" in g for g in out["guards"])
    assert "交易日" in out["markdown"]


def test_cell_params_snapshot_and_profile_differ(dataset):
    """逐格参数快照：profile 按标的绑定时各格规则不同，必须逐格记录并告警。"""
    out = prp.run_matrix(
        cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"]),
                "profile": "b1a"},
               {"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
        **_common(dataset, initial=500000, arms="abc"))
    cells = out["matrix"]["cells"]
    # 每格都带自己的生效参数
    assert all("params" in c and c["params"]["pick_mode"] for c in cells)
    # b1a = |Δ|0.25±0.04 选档；默认 profile = distance
    by = {(c["underlying"], c["arm"]): c["params"] for c in cells}
    assert by[("510050.SH", "A")]["pick_mode"] == "delta"
    assert by[("510050.SH", "A")]["delta_target"] == pytest.approx(0.25)
    assert by[("588000.SH", "A")]["pick_mode"] == "distance"
    # 臂 C 未显式配置时回放取预注册值 5 个交易日
    assert by[("510050.SH", "C")]["hold_n_days"] == 5
    assert by[("510050.SH", "A")]["hold_n_days"] == 0
    # 参数不同必须显式告警 + 表格，不得只报一份
    assert any("各格参数不同" in g for g in out["guards"])
    assert "逐标的生效参数" in out["markdown"]
    assert set(out["input"]["params_by_symbol"]) == {"510050.SH", "588000.SH"}


def test_cell_arm_effective_when_profile_fixes_exit_arm(dataset):
    """profile 固定 exit_arm 时，请求的臂与实走的臂不同 —— 必须逐格标出，不静默。"""
    out = prp.run_matrix(
        cells=[{"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"]),
                "profile": "high_vol_cd13"}],
        **_common(dataset, initial=500000, arms="ab"))
    cells = {c["arm"]: c for c in out["matrix"]["cells"]}
    assert cells["B"]["arm_effective"] == "A"
    assert "dte_force" not in cells["B"]["rules"]      # 接货口径不执行 DTE 强平
    assert any("profile 固定了 exit_arm" in g for g in out["guards"])
    assert "（实走 A）" in out["markdown"]


def test_run_matrix_rejects_bad_cells(dataset):
    kw = _common(dataset, initial=500000, arms="a")
    cell = {"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"])}
    with pytest.raises(ValueError, match="cells 不能为空"):
        prp.run_matrix(cells=[], **kw)
    with pytest.raises(ValueError, match="标的重复"):
        prp.run_matrix(cells=[cell, dict(cell)], **kw)
    with pytest.raises(ValueError, match="标的格式"):
        prp.run_matrix(cells=[{"underlying": "510050", "etf_csv": str(dataset["etf_a"])}],
                       **kw)
    with pytest.raises(ValueError, match="缺少 etf_csv"):
        prp.run_matrix(cells=[{"underlying": "510050.SH"}], **kw)
    with pytest.raises(ValueError, match="最多"):
        prp.run_matrix(cells=[{"underlying": f"{i:06d}.SH",
                               "etf_csv": str(dataset["etf_a"])} for i in range(1, 10)],
                       **kw)


# ── 输入解析（页面 → kwargs） ────────────────────────────


def test_resolve_inputs_matrix_mode(dataset):
    body = {
        "underlyings": [{"symbol": "510050.SH", "etf_csv": str(dataset["etf_a"])},
                        {"symbol": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
        "opt_dirs": [str(dataset["opt_dir"])],
        "contracts_csv": str(dataset["contracts"]),
        "initial": 500000,
        "arms": "abc",
        "start": "2026-10-01",
        "end": "2026-10-01",
    }
    out = prp.resolve_inputs(body, root=dataset["root"])
    assert out["cells"] == [
        {"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"].resolve())},
        {"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"].resolve())}]
    assert "etf_csv" not in out and "underlying" not in out
    assert out["arms"] == "abc"


def test_resolve_inputs_single_underlying_stays_single_mode(dataset):
    """只勾一个标的时不得变成矩阵：仍走旧单标路径（页面行为零变化）。"""
    body = {"underlyings": [{"symbol": "510050.SH", "etf_csv": str(dataset["etf_a"]),
                             "profile": "b1a"}],
            "opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"]),
            "arms": "abc"}
    out = prp.resolve_inputs(body, root=dataset["root"])
    assert "cells" not in out
    assert out["underlying"] == "510050.SH"
    assert out["profile"] == "b1a"


def test_resolve_inputs_single_mode_unchanged(dataset):
    body = {"etf_csv": str(dataset["etf_a"]), "underlying": "510050.SH",
            "opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"])}
    out = prp.resolve_inputs(body, root=dataset["root"])
    assert out["underlying"] == "510050.SH"
    assert out["etf_csv"] == str(dataset["etf_a"].resolve())
    assert "cells" not in out


def test_resolve_inputs_matrix_fail_closed(dataset):
    base = {"opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"])}
    with pytest.raises(ValueError, match="underlyings 不能为空"):
        prp.resolve_inputs({**base, "underlyings": []}, root=dataset["root"])
    with pytest.raises(ValueError, match="标的重复"):
        prp.resolve_inputs({**base, "underlyings": [
            {"symbol": "510050.SH", "etf_csv": str(dataset["etf_a"])},
            {"symbol": "510050.SH", "etf_csv": str(dataset["etf_a"])}]},
            root=dataset["root"])
    with pytest.raises(ValueError, match="必须位于数据根目录"):
        prp.resolve_inputs({**base, "underlyings": [
            {"symbol": "510050.SH", "etf_csv": "/etc/passwd"}]}, root=dataset["root"])
    with pytest.raises(ValueError, match="最多"):
        prp.resolve_inputs({**base, "underlyings": [
            {"symbol": f"{i:06d}.SH", "etf_csv": str(dataset["etf_a"])}
            for i in range(1, 10)]}, root=dataset["root"])


# ── 结果留存 / 作业摘要 ──────────────────────────────────


def test_list_results_and_job_summary_keep_cells_separate(dataset, tmp_path, monkeypatch):
    out = prp.run_matrix(
        cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"])}],
        **_common(dataset, initial=500000, arms="abc"))
    monkeypatch.setattr(prp, "results_dir", lambda: tmp_path)
    rid = prp.save_result(out)

    rows = [r for r in prp.list_results() if r["run_id"] == rid]
    assert rows and rows[0]["mode"] == "matrix"
    assert rows[0]["symbols"] == ["510050.SH"]
    assert rows[0]["cells"] == 3
    assert rows[0]["underlying"] == "510050.SH"

    summ = prp._job_summary(out)
    assert set(summ) == {"510050.SH·A", "510050.SH·B", "510050.SH·C"}
    # 摘要里没有跨格汇总键
    assert not any(k in summ for k in ("total", "avg", "ALL"))
    loaded = prp.load_result(rid)
    assert loaded["mode"] == "matrix"
    assert len(loaded["matrix"]["cells"]) == 3
    assert json.dumps(loaded)[:0] == ""  # 载荷可 JSON 序列化（落盘已成功）


def test_job_summary_single_mode_unchanged():
    payload = {"arms": {"A": {"equity": 1.0, "return_pct": 0.0,
                              "closes": 0, "wins": 0}}}
    assert prp._job_summary(payload) == {
        "A": {"equity": 1.0, "return_pct": 0.0, "closes": 0, "wins": 0}}


# ── 标的 ↔ profile 绑定（页面绑定必须真的传到回放） ─────────


def test_profile_map_binding_applied_in_matrix(dataset):
    """页面「标的 profile 绑定」必须传到回放，否则 588000 会静默跑 default。"""
    out = prp.run_matrix(
        cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"])},
               {"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
        profile_map={"510050.SH": "rent_low_vol", "588000.SH": "high_vol_cd13"},
        **_common(dataset, initial=500000, arms="ab"))
    pbs = out["input"]["params_by_symbol"]
    assert pbs["510050.SH"]["profile"] == "rent_low_vol"
    assert pbs["588000.SH"]["profile"] == "high_vol_cd13"
    # cd13 通路 / 接货口径真的进了生效参数，不是只改了个名字
    assert pbs["588000.SH"]["signal"] == "cd13"
    assert pbs["588000.SH"]["accept_assignment"] is True
    assert pbs["588000.SH"]["pick_mode"] == "delta"
    # 逐格快照与矩阵表都要看得到 profile（显示层与执行层同源）
    rows = {(c["underlying"], c["arm"]): c for c in out["matrix"]["cells"]}
    assert rows[("588000.SH", "A")]["params"]["profile"] == "high_vol_cd13"
    assert rows[("510050.SH", "A")]["params"]["profile"] == "rent_low_vol"
    assert "| 标的 | 臂 | profile |" in out["markdown"]
    assert "high_vol_cd13" in out["markdown"]


def test_explicit_cell_profile_overrides_map(dataset):
    """逐格显式 profile 优先于绑定表（单次实验可临时覆盖，不改配置）。"""
    out = prp.run_matrix(
        cells=[{"underlying": "510050.SH", "etf_csv": str(dataset["etf_a"]),
                "profile": "b1a"},
               {"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
        profile_map={"510050.SH": "rent_low_vol", "588000.SH": "high_vol_cd13"},
        **_common(dataset, initial=500000, arms="a"))
    pbs = out["input"]["params_by_symbol"]
    assert pbs["510050.SH"]["profile"] == "b1a"
    assert pbs["588000.SH"]["profile"] == "high_vol_cd13"


def test_run_replay_uses_profile_map(dataset):
    out = prp.run_replay(
        etf_csv=str(dataset["etf_b"]), underlying="588000.SH",
        profile_map={"588000.SH": "high_vol_cd13"},
        **_common(dataset, initial=500000, arms="a"))
    assert out["profile"]["profile"] == "high_vol_cd13"
    assert "dte_force" not in out["profile"]["rules"]


def test_run_replay_rejects_bad_profile_map(dataset):
    kw = _common(dataset, initial=500000, arms="a")
    with pytest.raises(ValueError, match="profile_map 必须是"):
        prp.run_replay(etf_csv=str(dataset["etf_a"]), underlying="510050.SH",
                       profile_map=["510050.SH=rent_low_vol"], **kw)
    with pytest.raises(ValueError, match="未知 profile"):
        prp.run_replay(etf_csv=str(dataset["etf_a"]), underlying="510050.SH",
                       profile_map={"510050.SH": "nope"}, **kw)


def test_resolve_inputs_binds_profile_map(dataset):
    body = {"underlyings": [{"symbol": "510050.SH", "etf_csv": str(dataset["etf_a"])},
                            {"symbol": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
            "opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"])}
    out = prp.resolve_inputs(body, root=dataset["root"],
                             profile_map={"588000.SH": "high_vol_cd13"})
    assert out["profile_map"] == {"588000.SH": "high_vol_cd13"}
    # 请求体显式给的优先于调用方默认值
    out2 = prp.resolve_inputs({**body, "profile_map": {"510050.SH": "b1a"}},
                              root=dataset["root"],
                              profile_map={"588000.SH": "high_vol_cd13"})
    assert out2["profile_map"] == {"510050.SH": "b1a"}
    # C208：未回放的标的不是错误（绑定表是全场一份的），只在结果里显式标出、
    # 绑定本身保留不动；拼错的键（不是 510050.SH 形态）/ 未知名 profile 仍 fail-closed
    out3 = prp.resolve_inputs(body, root=dataset["root"],
                              profile_map={"000001.SZ": "b1a"})
    assert out3.get("profile_map", {}) == {}
    assert out3["profile_ignored"] == {"000001.SZ": "b1a"}
    with pytest.raises(ValueError, match=r"510050\.SH 形式"):
        prp.resolve_inputs(body, root=dataset["root"],
                           profile_map={"588000": "b1a"})
    with pytest.raises(ValueError, match="未知 profile"):
        prp.resolve_inputs(body, root=dataset["root"],
                           profile_map={"588000.SH": "nope"})
    with pytest.raises(ValueError, match="profile_map 必须是"):
        prp.resolve_inputs({**body, "profile_map": "588000.SH=high_vol_cd13"},
                           root=dataset["root"])
