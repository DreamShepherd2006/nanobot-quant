"""模拟账本「账本标的」可配置（页面勾选 588000 等池内标的）的离线单测。

覆盖：pool 载荷、588000 保存后 profile 生效、空/非法标的 fail-closed、
页面结构不变量（勾选块存在、不含 ``</script`` 字面量）。
"""

from __future__ import annotations

import pytest

from nanobot_quant.ashare import paper_runner as pr

SYM = "510050.SH"


@pytest.fixture(autouse=True)
def _tmp_storage(tmp_path, monkeypatch):
    """所有读写都落到 tmp，绝不碰真实 /data/legion/credentials。"""
    monkeypatch.setattr(pr.creg, "_get_storage_dir", lambda: str(tmp_path))
    yield tmp_path


# ── 后端载荷 ──────────────────────────────────────────────


def test_state_exposes_option_pool():
    """页面勾选项来自后端 pool；四个池内标的都要在（588080 已出池）。"""
    st = pr.state()
    pool = {p["code"]: p.get("label") for p in st["pool"]}
    assert set(pool) == {"510050.SH", "510300.SH", "510500.SH", "588000.SH"}
    assert pool["588000.SH"] == "科创50ETF"


def test_save_588000_persists_and_binds_profile():
    """勾上 588000 并绑定 high_vol_cd13 ⇒ 配置落盘、生效值走 cd13 规则。"""
    pr.save_config(symbols=[SYM, "588000.SH"],
                   profiles_text="588000.SH=high_vol_cd13")
    st = pr.state()
    assert st["config"]["symbols"] == [SYM, "588000.SH"]
    assert st["config"]["params"]["profile_map"] == {"588000.SH": "high_vol_cd13"}

    prof = {p["symbol"]: p for p in st["profiles"]}
    assert prof[SYM]["profile"] == "default"
    hi = prof["588000.SH"]
    assert hi["profile"] == "high_vol_cd13"
    assert hi["signal"] == "cd13"
    assert hi["rules"] == ["tp_pct"]          # accept_assignment ⇒ 去 DTE 强平


def test_empty_symbols_fails_closed():
    """取消全部勾选不允许保存（否则账本静默不跑任何标的）。"""
    with pytest.raises(ValueError) as ei:
        pr.save_config(symbols=[])
    assert "标的池不能为空" in str(ei.value)


def test_unknown_symbol_fails_closed_with_choices():
    with pytest.raises(ValueError) as ei:
        pr.save_config(symbols=["588080.SH"])
    msg = str(ei.value)
    assert "588080" in msg
    assert "588000.SH" in msg        # 列出可选值


# ── 页面结构 ──────────────────────────────────────────────


def _page() -> str:
    from pathlib import Path
    import nanobot_quant

    return (Path(nanobot_quant.__file__).parent / "ashare_page.html").read_text(
        encoding="utf-8")


def test_page_has_symbol_picker_block():
    html = _page()
    assert 'id="pp-syms"' in html
    assert "renderPaperSyms" in html
    # 保存时把勾选项一并提交
    assert "symbols: Array.prototype.slice.call(" in html
    assert "data-sym" in html


def test_page_script_structure_intact():
    html = _page()
    assert html.count("</script") == 1
    assert html.count("</body>") == 1
    assert html.rstrip().endswith("</html>")
    # 勾选块必须在唯一 </script> 之前（脚本内不留字面闭合标签）
    assert html.index('id="pp-syms"') < html.index("</script")
