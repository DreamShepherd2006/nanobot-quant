"""A股看板展示层打磨（C197 / C201 / C205 / C206 / C207）。

本批全部是展示层 / 文案 / 时间戳口径，**零决策影响**：
* C201：时间戳统一 UTC（新值带 Z；旧值按 CST 兼容换算）
* C205：``no_signal`` 文案跟随 profile 的入场口径（cd13-only 不再显示「买9 0/9」）
* C206：三处「B 臂拿得更久」错误因果文案
* C207：回放报告 / 页面头部显式写出 B2 敲入门状态（开/关都写）
* C197：「可成交」一词三义拆分（有期权行情日 / 可选档日）
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from nanobot_quant.ashare.paper_replay import _knock_head

CN = timezone(timedelta(hours=8))
_REPO = Path(__file__).resolve().parents[1]
_PAGE = _REPO / "src" / "nanobot_quant" / "ashare_page.html"


def _src(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8")


# ── C201：时间戳一律 UTC ────────────────────────────────────

def test_now_ts_is_utc_with_z():
    from nanobot_quant.ashare.paper_runner import _now_ts

    # 北京时间 2026-12-03 00:16 → UTC 2026-12-02T16:16:00Z
    got = _now_ts(datetime(2026, 12, 3, 0, 16, tzinfo=CN))
    assert got == "2026-12-02T16:16:00Z"
    assert got.endswith("Z")


def test_now_iso_is_utc_with_z():
    from nanobot_quant.ashare.paper_replay import _now_iso

    got = _now_iso()
    assert got.endswith("Z")
    parsed = datetime.strptime(got, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    # 与真实 UTC 时刻的偏差应在 1 小时内（不是把 CST 标成 UTC 的那种 +8h 错误）
    delta = abs((datetime.now(timezone.utc) - parsed).total_seconds())
    assert delta < 3600


def test_page_uses_utc_helper_and_back_compat():
    html = _PAGE.read_text(encoding="utf-8")
    assert "function _utcTs(" in html
    # 新值（带 Z）+ 旧值（CST naive 按 +08:00 换算）两条路径都在
    assert "/Z$|[+-]" in html and "'+08:00'" in html
    # 关键展示点都走 helper，不再裸 slice 本地时间
    assert "_utcTs(lr.ts)" in html
    assert "_utcTs(p.created)" in html
    assert "_utcTs(r.created)" in html
    assert "String(p.created || '').replace('T', ' ')" not in html


# ── C205：no_signal 文案跟随 profile 入场口径 ───────────────

def test_no_signal_carries_profile_signal():
    src = _src("src/nanobot_quant/ashare/paper_runner.py")
    assert '"signal": getattr(prof, "signal", "buy9")' in src


def test_page_renders_cd13_progress():
    html = _PAGE.read_text(encoding="utf-8")
    assert "'无信号（CD '" in html
    assert "x.signal === 'cd13'" in html or "sg === 'cd13'" in html
    assert "'buy9_or_cd13'" in html


# ── C206：「B 臂拿得更久」因果写反 ─────────────────────────

def test_c206_no_stale_framing():
    for rel in ("src/nanobot_quant/ashare/paper_runner.py",
                "src/nanobot_quant/ashare/trades_md.py",
                "src/nanobot_quant/ashare_page.html"):
        assert "拿得更久" not in _src(rel), rel
    assert "选择性出场" in _src("src/nanobot_quant/ashare/trades_md.py")
    assert "B 持有更短" in _src("src/nanobot_quant/ashare/paper_runner.py")


# ── C207：敲入门状态可见 ───────────────────────────────────

def test_knock_head_off_is_explicit():
    got = _knock_head({"A": {"knock": {"enabled": False}}}, ["A"])
    assert got == ["- 敲入门（B2）：关（未启用）"]


def test_knock_head_lists_per_arm_counts():
    arms = {
        "A": {"knock": {"enabled": True, "bars": 1680, "state": "knocked",
                        "events": [{"state": "knocked"}, {"state": "recovered"},
                                   {"state": "knocked"}]}},
        "B": {"knock": {"enabled": True, "bars": 1680, "state": "idle", "events": []}},
    }
    line = _knock_head(arms, ["A", "B"])[0]
    assert "开" in line
    assert "臂 A：敲入 2 / 收复 1 / 推进 1680 bars（当前 knocked" in line
    assert "臂 B：敲入 0 / 收复 0" in line


def test_markdown_and_page_show_knock_line():
    src = _src("src/nanobot_quant/ashare/paper_replay.py")
    assert "def _knock_head(" in src
    assert "*_knock_head(results, arm_list)" in src
    assert "## B2 敲入门状态" in src
    html = _PAGE.read_text(encoding="utf-8")
    assert "敲入门（B2）：<b>开</b>" in html
    assert "敲入门（B2）：关（未启用）" in html


# ── C197：术语三义拆分 ────────────────────────────────────

def test_c197_terms_renamed():
    md = _src("src/nanobot_quant/ashare/paper_replay.py")
    html = _PAGE.read_text(encoding="utf-8")
    assert "可成交日" not in md and "可成交日" not in html
    assert "不可成交：" not in md and "不可成交：" not in html
    # 三个口径各自措辞
    assert "有效重叠区间（有期权行情）" in md
    assert "无期权行情：{window['no_option_days']} 个交易日" in md
    assert "可选档日（存在合规候选）" in md
    assert "可选档日" in html
    assert "个有期权行情交易日" in html
