"""模拟账本「最近一轮为何没开仓」可见化（C190）单测 —— 全离线。

覆盖：当根计数快照、profile 阈值换算、每标判定 record、拦因计数、
state payload 暴露、页面结构与文案守卫。

只加可观测性：这些字段不参与任何入场/出场判定。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from nanobot_quant.ashare import paper_profiles as pp
from nanobot_quant.ashare import paper_runner as pr

SYM = "510050.SH"


@pytest.fixture(autouse=True)
def _tmp_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(pr.creg, "_get_storage_dir", lambda: str(tmp_path))
    yield tmp_path


def _frame(counts: list[int], closes: list[float], cd: list[int] | None = None,
           start_min: int = 0) -> pd.DataFrame:
    n = len(counts)
    base = datetime(2026, 11, 25, 9, 30) + timedelta(minutes=start_min)
    rows = [{
        "dt": base + timedelta(minutes=i),
        "date": "2026-11-25",
        "open": c, "high": c, "low": c, "close": c, "volume": 100,
        "buy_setup_count": k, "buy_countdown_count": (cd[i] if cd else 0),
        "sell_setup_count": 0,
    } for i, (k, c) in enumerate(zip(counts, closes))]
    return pd.DataFrame(rows)


def _patch_round(monkeypatch, frame, contracts=()):
    monkeypatch.setattr(pr.tape, "in_session", lambda now=None: True)
    monkeypatch.setattr(pr.tp, "fetch_klines", lambda **kw: frame)
    monkeypatch.setattr(pr.tp, "drop_unclosed", lambda d, s, now=None: d)
    monkeypatch.setattr(pr.tp, "setup_by_session", lambda d: d)
    monkeypatch.setattr(pr.ac, "contracts", lambda *a, **k: {"items": list(contracts)})
    monkeypatch.setattr(pr.tape, "fetch_quotes",
                        lambda codes, timeout=12.0: ([{"code": c, "bid": 0.03, "ask": 0.032}
                                                      for c in codes], 0))


# ── 计数快照 / 阈值 ───────────────────────────────────────

def test_progress_reads_last_bar_counts():
    df = _frame([8, 9], [2.86, 2.85], cd=[2, 3])
    assert pr._progress(df) == {"setup": 9, "cd": 3}


def test_progress_tolerates_missing_columns_and_none():
    assert pr._progress(pd.DataFrame({"close": [1.0]})) == {"setup": 0, "cd": 0}
    assert pr._progress(None) == {"setup": 0, "cd": 0}
    assert pr._progress(pd.DataFrame()) == {"setup": 0, "cd": 0}


def test_entry_need_follows_profile_signal():
    assert pr._entry_need(pp.PROFILES["b1a"]) == 9
    assert pr._entry_need(pp.PROFILES["high_vol_cd13"]) == 13
    assert pr._entry_need(pp.DEFAULT_PROFILE) == 9


# ── 每轮判定落盘 ──────────────────────────────────────────

def test_round_records_no_signal_with_progress(monkeypatch):
    _patch_round(monkeypatch, _frame([7, 8], [2.87, 2.86]))
    out = pr.PaperRunner().do_round(pr.load_config())
    arm = out["arms"]["A"]
    dec = arm["decisions"][SYM]
    assert dec["action"] == "no_signal"
    assert dec["setup"] == 8 and dec["need"] == 9
    assert arm["rejects"] == {}


def test_round_records_no_contract_reject(monkeypatch):
    _patch_round(monkeypatch, _frame([8, 9], [2.86, 2.85]), contracts=())
    out = pr.PaperRunner().do_round(pr.load_config())
    arm = out["arms"]["A"]
    assert arm["rejects"].get("no_contract") == 1
    dec = arm["decisions"][SYM]
    assert dec["action"] == "skip" and dec["code"] == "no_contract"
    assert dec["setup"] == 9


def test_round_records_wave_gate_reject_on_second_open(monkeypatch):
    expiry = (date.today() + timedelta(days=10)).strftime("%Y%m%d")
    item = {"code": "10007000.SH", "undl": SYM, "right": "P",
            "strike": 2.70, "expire": expiry}
    monkeypatch.setattr(pr.tape, "in_session", lambda now=None: True)
    monkeypatch.setattr(pr.ac, "contracts", lambda *a, **k: {"items": [item]})
    monkeypatch.setattr(pr.tape, "fetch_quotes",
                        lambda codes, timeout=12.0: ([{"code": c, "bid": 0.03, "ask": 0.032}
                                                      for c in codes], 0))
    frames = iter([_frame([8, 9], [2.86, 2.85]),
                   _frame([8, 9], [2.85, 2.84], start_min=2)])
    monkeypatch.setattr(pr.tp, "fetch_klines", lambda **kw: next(frames))
    monkeypatch.setattr(pr.tp, "drop_unclosed", lambda d, s, now=None: d)
    monkeypatch.setattr(pr.tp, "setup_by_session", lambda d: d)

    runner = pr.PaperRunner()
    cfg = pr.load_config()
    cfg["params"]["max_per_wave"] = 1      # 本用例测同浪门拦截计数（该门默认已关）
    out1 = runner.do_round(cfg)
    a1 = out1["arms"]["A"]
    assert a1["decisions"][SYM]["action"] == "sell_open"
    assert a1["seen"][SYM]["last_open_ts"]

    out2 = runner.do_round(cfg)
    a2 = out2["arms"]["A"]
    assert a2["rejects"].get("wave_gate") == 1
    assert a2["decisions"][SYM]["code"] == "wave_gate"
    assert a2["seen"][SYM]["last_signal_ts"]


def test_state_exposes_last_round_detail(monkeypatch):
    _patch_round(monkeypatch, _frame([7, 8], [2.87, 2.86]))
    pr.PaperRunner().do_round(pr.load_config())
    state = pr.state()
    lr = state["last_round"]
    assert lr["ts"] and lr["in_session"] is True
    arm_a = lr["arms"]["A"]
    assert arm_a["decisions"][SYM]["action"] == "no_signal"
    assert isinstance(arm_a["rejects"], dict)
    assert isinstance(arm_a["seen"], dict)
    # 旧状态（无 last_round_detail）也要能给出 ts/in_session 兜底
    st = pr.load_state()
    st["meta"].pop("last_round_detail", None)
    pr.save_state(st)
    assert pr.state()["last_round"]["ts"]


def test_outside_session_marks_state(monkeypatch):
    monkeypatch.setattr(pr.tape, "in_session", lambda now=None: False)
    pr.PaperRunner().do_round(pr.load_config())
    assert pr.load_state()["meta"]["in_session"] is False
    assert pr.state()["last_round"]["in_session"] is False


# ── 页面守卫 ──────────────────────────────────────────────

def _page_text() -> str:
    return (Path(__file__).resolve().parents[1] / "src" / "nanobot_quant"
            / "ashare_page.html").read_text(encoding="utf-8")


def test_page_has_why_block_and_placeholder_hint():
    page = _page_text()
    assert 'id="pp-why"' in page
    assert 'function renderPaperWhy' in page
    assert 'renderPaperWhy(j)' in page
    assert "留空 = 全部走默认" in page
    assert "臂 C" in page            # 实时账本只跑 A/B 的说明
    assert page.count("</script") == 1


def test_reject_codes_are_documented_on_page():
    page = _page_text()
    for code in ("no_signal", "wave_gate", "quota", "no_contract",
                 "no_cash", "no_quote", "no_spot", "already_open", "open_fail"):
        assert code in page, code
