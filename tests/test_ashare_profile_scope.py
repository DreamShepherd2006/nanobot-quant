"""C208 / C209：``profile_map`` 的作用域 = 本次回放的标的（交集），不是「当前标的池」。

绑定表是**全场一份**的配置（页面只维护一份输入框 / 只落一份 config），所以：

- 回放（C208）：单标回放 / 矩阵只应用本次回放的标的；其余标的的绑定**不是错误**
  （旧实现按「本次标的」校验 ⇒ 单标回放被别的标的的绑定误拦），写进
  ``input.profile_ignored`` + 矩阵 guards + markdown，不静默忽略。
- 实时账本（C209）：校验基准是**支持池**而不是「当前勾选的标的」——读取时裁剪
  就等于「暂时停用某标的 → 保存 → 永久丢绑定」（``save_config`` 会把规范化结果
  写回磁盘）；未勾选的绑定只是本次不生效，``state()["profile_ignored"]`` 标出来。
  拼错的键（不是 ``510050.SH`` 形态）与未登记的 profile 仍 fail-closed。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from nanobot_quant.ashare import paper_replay as prp
from nanobot_quant.ashare import paper_runner as pr

SYM = "510050.SH"


# ── 合成数据（与 test_ashare_replay_matrix 同形，两标的） ──────────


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


# ── C208：回放按交集取 ────────────────────────────────────────


def test_resolve_inputs_single_symbol_does_not_raise_on_other_bindings(dataset):
    """单标回放 + 全局绑定表（含别的标的）⇒ 不报错，只应用本次标的。"""
    body = {"underlyings": [{"symbol": SYM, "etf_csv": str(dataset["etf_a"])}],
            "opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"])}
    out = prp.resolve_inputs(body, root=dataset["root"],
                             profile_map={"588000.SH": "high_vol_cd13"})
    assert out.get("profile_map", {}) == {}
    assert out["profile_ignored"] == {"588000.SH": "high_vol_cd13"}


def test_resolve_inputs_matrix_applies_only_replayed_symbols(dataset):
    body = {"underlyings": [{"symbol": SYM, "etf_csv": str(dataset["etf_a"])},
                            {"symbol": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
            "opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"])}
    out = prp.resolve_inputs(body, root=dataset["root"],
                             profile_map={"588000.SH": "high_vol_cd13",
                                          "510300.SH": "b1a"})
    assert out["profile_map"] == {"588000.SH": "high_vol_cd13"}
    assert out["profile_ignored"] == {"510300.SH": "b1a"}


def test_resolve_inputs_still_fails_closed_on_typos(dataset):
    body = {"underlyings": [{"symbol": SYM, "etf_csv": str(dataset["etf_a"])}],
            "opt_dirs": [str(dataset["opt_dir"])],
            "contracts_csv": str(dataset["contracts"])}
    with pytest.raises(ValueError, match=r"510050\.SH 形式"):
        prp.resolve_inputs(body, root=dataset["root"],
                           profile_map={"588000": "b1a"})
    with pytest.raises(ValueError, match="未知 profile"):
        prp.resolve_inputs(body, root=dataset["root"],
                           profile_map={"588000.SH": "nope"})


def test_run_replay_isolates_profile_map_and_reports_ignored(dataset):
    out = prp.run_replay(
        etf_csv=str(dataset["etf_a"]), underlying=SYM,
        profile_map={SYM: "high_vol_cd13", "588000.SH": "b1a"},
        **_common(dataset, initial=500000, arms="a"))
    assert out["profile"]["profile"] == "high_vol_cd13"
    assert out["input"]["profile_map"] == {SYM: "high_vol_cd13"}
    assert out["input"]["profile_ignored"] == {"588000.SH": "b1a"}
    assert "profile_map 未回放的标的" in out["markdown"]


def test_run_matrix_reports_ignored_bindings(dataset):
    out = prp.run_matrix(
        cells=[{"underlying": SYM, "etf_csv": str(dataset["etf_a"])},
               {"underlying": "588000.SH", "etf_csv": str(dataset["etf_b"])}],
        profile_map={"588000.SH": "high_vol_cd13", "510300.SH": "b1a"},
        **_common(dataset, initial=500000, arms="a"))
    assert out["input"]["profile_map"] == {"588000.SH": "high_vol_cd13"}
    assert out["input"]["profile_ignored"] == {"510300.SH": "b1a"}
    assert any("未回放" in g and "510300.SH" in g for g in out["guards"])


# ── C209：实时账本按支持池校验，不裁剪绑定 ────────────────────


@pytest.fixture(autouse=True)
def _tmp_storage(tmp_path, monkeypatch):
    """所有读写都落 tmp，绝不碰真实 /data/legion/credentials。"""
    monkeypatch.setattr(pr.creg, "_get_storage_dir", lambda: str(tmp_path))


def test_save_with_subset_of_symbols_keeps_other_binding():
    """只勾 510050、绑定表里有 588000 ⇒ 保存后绑定仍在（不丢配置）。"""
    pr.save_config(symbols=[SYM], profiles_text="588000.SH=high_vol_cd13")
    cfg = pr.load_config()
    assert cfg["params"]["profile_map"] == {"588000.SH": "high_vol_cd13"}

    st = pr.state()
    assert st["config"]["params"]["profile_map"] == {"588000.SH": "high_vol_cd13"}
    assert st["profile_ignored"] == [
        {"symbol": "588000.SH", "profile": "high_vol_cd13"}]


def test_binding_for_selected_symbol_is_not_ignored():
    pr.save_config(symbols=[SYM, "588000.SH"],
                   profiles_text="588000.SH=high_vol_cd13")
    st = pr.state()
    assert st["profile_ignored"] == []
    assert [p["symbol"] for p in st["profiles"]] == [SYM, "588000.SH"]
    assert {p["symbol"]: p["profile"] for p in st["profiles"]}["588000.SH"] == \
        "high_vol_cd13"


def test_normalize_rejects_symbol_outside_supported_pool():
    """拼错的标的名（不在支持池）仍 fail-closed —— 只有「池内但未勾选」才放行。"""
    cfg = pr.default_config()
    cfg["params"]["profile_map"] = {"588000.SZ": "b1a"}
    with pytest.raises(ValueError, match="不支持的标的"):
        pr._normalize(cfg)


def test_page_shows_ignored_bindings_and_scope_hint():
    """页面必须看得见「已保存但未勾选」的绑定，且提示文案不再是「必须在标的池内」。"""
    from pathlib import Path

    html = (Path(pr.__file__).parent.parent / "ashare_page.html").read_text(
        encoding="utf-8")
    assert "profile_ignored" in html
    assert "当前标的池未勾选" in html
    assert "标的名必须在标的池内" not in html
    assert html.count("</script") == 1
