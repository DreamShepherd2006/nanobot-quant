"""B1 P1 收尾批（2026-11-30）：费用口径迁移一次性落盘 + 文案纠正。

背景（线上实测）：
- 旧 ``ashare_paper/config.json`` 是 P1 之前写的（params 里 ``fee_open=1.2``、
  没有 ``fee_basis``）。``_normalize`` 只在内存里重算费用，文件永远不带
  ``fee_basis`` ⇒ 每次页面轮询 / 每轮回放都重判一次、重打一行
  「费用口径迁移」日志（刷屏）。修复 = 首次读到就写回规范化结果。
- 候选表脚注写着「净收益率 = (买价×10000 − 开仓费) ÷ 担保额」，而实现早已扣
  往返费（开 0.00 + 平 1.70）；「ATM分位」脚注写 ``|Δ|`` 最小那张，实现是
  行权价最接近现货那张 —— 文案与代码分裂比数字错更隐蔽，用测试锁住。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nanobot_quant.ashare import paper_runner as pr

PAGE = Path(__file__).resolve().parents[1] / "src" / "nanobot_quant" / "ashare_page.html"


@pytest.fixture(autouse=True)
def _tmp_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(pr.creg, "_get_storage_dir", lambda: str(tmp_path))
    yield tmp_path


def _write_legacy_config() -> Path:
    """P1 之前的 config：裸费用值、无 fee_basis。"""
    p = pr._cfg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "enabled": False,
        "symbols": ["510050.SH"],
        "initial_cash": 500000,
        "second_arm": False,
        "params": {"fee_open": 1.2, "fee_close": 1.7, "take_profit_pct": 50},
    }, ensure_ascii=False), encoding="utf-8")
    return p


def test_legacy_config_is_migrated_and_written_back():
    p = _write_legacy_config()
    cfg = pr.load_config()
    # 内存口径按实测基准重算
    assert cfg["params"]["fee_basis"] == pr.pl.FEE_BASIS_MEASURED
    assert cfg["params"]["fee_open"] == pytest.approx(pr.pl.FEE_OPEN_MEASURED)
    assert cfg["params"]["fee_close"] == pytest.approx(pr.pl.FEE_CLOSE_MEASURED)
    # 文件里也落盘了，否则每次读都会重判
    on_disk = json.loads(p.read_text(encoding="utf-8"))
    assert on_disk["params"]["fee_basis"] == pr.pl.FEE_BASIS_MEASURED
    assert on_disk["params"]["fee_open"] == pytest.approx(pr.pl.FEE_OPEN_MEASURED)


def test_migration_logs_only_once(capsys):
    _write_legacy_config()
    pr.load_config()
    first = capsys.readouterr().out
    assert "费用口径迁移" in first
    # 第二次读：文件已带 fee_basis，不得再打迁移日志（否则每请求刷屏）
    pr._MIGRATED.clear()      # 模拟新进程，排除进程内 guard 的干扰
    pr.load_config()
    second = capsys.readouterr().out
    assert "费用口径迁移" not in second


def test_current_config_is_not_touched(tmp_path):
    """已带 fee_basis 的 config：读取不改文件（零副作用）。"""
    pr.save_config(enabled=False)
    p = pr._cfg_path()
    before = p.read_text(encoding="utf-8")
    pr._MIGRATED.clear()
    pr.load_config()
    assert p.read_text(encoding="utf-8") == before


def _html() -> str:
    return PAGE.read_text(encoding="utf-8")


def test_candidate_footnote_matches_round_trip_fee():
    h = _html()
    assert "常熟" not in h, "「常熟 IV」是「常数期限 IV」的错字"
    assert "常数期限 IV" in h
    assert "只扣开仓费" not in h
    assert "(买价×10000 − 往返费) ÷ 担保额" in h


def test_atm_percentile_footnote_matches_implementation():
    h = _html()
    assert "（|Δ| 最小那张）" not in h
    assert "行权价最接近现货那张" in h


def test_replay_history_selects_current_run():
    h = _html()
    assert "function rpFillHistory(list, preferId)" in h
    assert "rpFillHistory(j.results || [], j.run_id || rpS.shown)" in h
