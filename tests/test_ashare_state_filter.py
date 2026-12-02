"""P3 状态过滤（ADX14=U 禁开新仓）单测。

口径写死在这里：

* 状态序列复用 ``modelb_forward.state_series``（交易时段栅格 v2、ADX 25 进/18 出、
  EMA55 斜率 5 根）——本文件不重测 ADX 数学，只锁「接线」与「不静默」：
  U ⇒ 不开仓并计 ``block_state_u`` / ``state_u``；状态取不到 ⇒ **fail-open 且计数**
  （``state_na`` / ``state_na``），绝不假装闸门生效。
* 只拦新开仓，不动出场。
* 默认关（``PaperParams.state_filter=False``）⇒ 零行为变化。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from nanobot_quant.ashare import modelb_forward as mf
from nanobot_quant.ashare import paper_replay as prp
from nanobot_quant.ashare import paper_runner as pr
from nanobot_quant.ashare import paper_strategy as ps

SYM = "510050.SH"
CODE = "10007000.SH"
DAYS = ["2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08",
        "2026-10-09", "2026-10-12", "2026-10-13"]


# ── 参数：默认关 + 布尔字符串归一 ──────────────────────────

def test_state_filter_default_off():
    assert ps.PaperParams().state_filter is False


@pytest.mark.parametrize("raw,want", [("false", False), ("0", False), ("off", False),
                                      ("true", True), ("1", True), ("on", True),
                                      (0, False), (1, True)])
def test_state_filter_bool_string_is_parsed_not_truthy(raw, want):
    """``bool("false")`` 是 True —— 必须显式白名单解析，否则闸门被静默打开。"""
    assert ps.PaperParams(state_filter=raw).state_filter is want


# ── 15m bar 构造：date 列两种类型必须给出同一 ts ────────────

def _one_day_frame(n=60, day=date(2026, 9, 1)) -> pd.DataFrame:
    t0 = datetime(2026, 9, 1, 9, 30)
    rows = [{"dt": t0 + timedelta(minutes=i), "date": day,
             "open": 3.0, "high": 3.0, "low": 3.0, "close": 3.0} for i in range(n)]
    return pd.DataFrame(rows)


def test_bars_from_1m_normalises_date_object_and_string():
    frame = _one_day_frame()
    as_obj = mf.bars_from_1m(frame)
    as_str = mf.bars_from_1m(frame.assign(date="20260901"))
    assert as_obj == as_str
    # ts = 格首 09:30（YYYYMMDDHHMM00），14 位十进制
    assert as_obj and as_obj[0][0] == 20260901093000


def test_bars_from_1m_empty_input_is_empty_list():
    assert mf.bars_from_1m(None) == []
    assert mf.bars_from_1m(pd.DataFrame()) == []


# ── 状态序列：state_at 的「已完成 bar」边界 ────────────────

def test_state_at_requires_bar_closed_before_decision():
    states = [(20260901093000, "U"), (20260901094500, "D")]
    # 09:45 的块要到 10:00 才完成 ⇒ 决策 09:59 仍看 09:30 的 U
    assert mf.state_at(states, 20260901095900) == "U"
    assert mf.state_at(states, 20260901100000) == "D"


# ── 实时账本：缓存/本地 CSV 预热 ∪ 本轮帧 ──────────────────

def _flat_15m(n=80, start=datetime(2026, 9, 1, 9, 30)):
    """构造 n 根交替涨跌的 15m bar（只为凑够 MIN_BARS，不追求特定状态）。"""
    out = []
    px = 3.0
    for i in range(n):
        t = start + timedelta(days=i // 16, minutes=(i % 16) * 15)
        px += 0.001 if i % 3 else -0.001
        out.append((int(t.strftime("%Y%m%d%H%M")) * 100, 3.0, px + 0.001, px - 0.001, px))
    return out


def test_states_for_live_merges_cache_and_fallback_seed(monkeypatch):
    bars = _flat_15m()
    monkeypatch.setattr(mf, "load_bars_cache", lambda: {SYM: {"bars": [list(b) for b in bars]}})
    monkeypatch.setattr(mf, "_live_seed", lambda sym, days=40: [])
    states = mf.states_for_live(SYM, _one_day_frame(30))
    assert len(states) >= len(bars)          # 缓存 + 本轮帧
    assert states[-1][1] in {"U", "D", "R"}  # 预热足够 ⇒ 有状态


def test_states_for_live_without_warmup_yields_none(monkeypatch):
    monkeypatch.setattr(mf, "load_bars_cache", lambda: {})
    monkeypatch.setattr(mf, "_live_seed", lambda sym, days=40: [])
    states = mf.states_for_live(SYM, _one_day_frame(30))
    assert mf.state_at(states, 20260901095900) is None


# ── 回放：U 拦开仓并计数 / 状态缺失 fail-open ───────────────

def _etf_frame(bars_per_day: int = 30) -> pd.DataFrame:
    rows = []
    px = 3.0
    for day in DAYS:
        t0 = datetime.strptime(day + " 09:30", "%Y-%m-%d %H:%M")
        for k in range(bars_per_day):
            rows.append({"dt": t0 + timedelta(minutes=k), "date": day,
                         "open": px, "high": px + 0.0002, "low": px - 0.0002,
                         "close": px, "volume": 100.0})
            px -= 0.0004          # 连续下跌 ⇒ 每个 session 内数到买9
    return pd.DataFrame(rows)


def _run(frame, *, state_filter: bool, state):
    contracts = {CODE: {"underlying": SYM, "type": "P", "strike": 2.80,
                        "expiry": "20261030", "mult": 10000, "tick": 0.0001}}
    closes = {CODE: pd.Series(0.05, index=pd.DatetimeIndex(frame["dt"]))}
    params = ps.PaperParams(state_filter=state_filter)
    return prp.run(frame, contracts, closes, underlying=SYM,
                   initial=100_000.0, params=params, arm="A",
                   states=mf.state_series(_flat_15m()))


def test_replay_blocks_entry_when_state_is_u(monkeypatch):
    monkeypatch.setattr(prp.mf, "state_at", lambda states, ts: "U")
    res = _run(_etf_frame(), state_filter=True, state="U")
    st = res["stats"]
    assert st["block_state_u"] >= 1
    assert st.get("sell_open", 0) == 0           # 一笔都不开
    assert st.get("state_na", 0) == 0


def test_replay_off_means_zero_change(monkeypatch):
    monkeypatch.setattr(prp.mf, "state_at", lambda states, ts: "U")
    res = _run(_etf_frame(), state_filter=False, state="U")
    st = res["stats"]
    assert st.get("sell_open", 0) >= 1           # 闸门关 ⇒ 照开
    assert st.get("block_state_u", 0) == 0
    assert st.get("state_na", 0) == 0


def test_replay_fails_open_and_counts_when_state_missing(monkeypatch):
    monkeypatch.setattr(prp.mf, "state_at", lambda states, ts: None)
    res = _run(_etf_frame(), state_filter=True, state=None)
    st = res["stats"]
    assert st["state_na"] >= 1
    assert st.get("sell_open", 0) >= 1           # fail-open：不拦
    assert st.get("block_state_u", 0) == 0


# ── 实时账本：U 拦开仓 / 状态缺失放行且计数 ────────────────

@pytest.fixture(autouse=True)
def _tmp_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(pr.creg, "_get_storage_dir", lambda: str(tmp_path))


def _frame_runner(counts=(8, 9), closes=(2.86, 2.85), start_min=0) -> pd.DataFrame:
    base = datetime(2026, 11, 25, 9, 30) + timedelta(minutes=start_min)
    return pd.DataFrame([{
        "dt": base + timedelta(minutes=i), "date": "2026-11-25",
        "open": c, "high": c, "low": c, "close": c, "volume": 100,
        "buy_setup_count": k, "sell_setup_count": 0,
    } for i, (k, c) in enumerate(zip(counts, closes))])


def _patch_runner_env(monkeypatch):
    monkeypatch.setattr(pr.tape, "in_session", lambda now=None: True)
    monkeypatch.setattr(pr.tp, "fetch_klines", lambda **kw: _frame_runner())
    monkeypatch.setattr(pr.tp, "drop_unclosed", lambda d, s, now=None: d)
    monkeypatch.setattr(pr.tp, "setup_by_session", lambda d: d)
    expiry = (date.today() + timedelta(days=10)).strftime("%Y%m%d")
    monkeypatch.setattr(pr.ac, "contracts", lambda *a, **k: {"items": [
        {"code": CODE, "undl": SYM, "right": "P", "strike": 2.70, "expire": expiry}]})
    monkeypatch.setattr(pr.tape, "fetch_quotes",
                        lambda codes, timeout=12.0: ([{"code": c, "bid": 0.03, "ask": 0.032}
                                                      for c in codes], 0))


def test_runner_blocks_entry_when_state_is_u(monkeypatch):
    _patch_runner_env(monkeypatch)
    monkeypatch.setattr(pr.mf, "states_for_live", lambda sym, df=None: [(0, "U")])
    monkeypatch.setattr(pr.mf, "state_at", lambda states, ts: "U")
    cfg = pr.load_config()
    cfg["params"]["state_filter"] = True
    out = pr.PaperRunner().do_round(cfg)
    assert not any(a["action"] == "sell_open" for a in out["actions"])
    assert any(a["action"] == "skip" and "状态过滤" in (a.get("reason") or "")
               for a in out["actions"])
    assert (out.get("rejects") or {}).get("state_u", 0) >= 1 or any(
        a.get("code") == "state_u" for a in out["actions"])
    led = pr.ledger_of(pr.load_state())
    assert led.shorts == {}


def test_runner_fails_open_and_counts_when_state_missing(monkeypatch):
    _patch_runner_env(monkeypatch)
    monkeypatch.setattr(pr.mf, "states_for_live", lambda sym, df=None: [])
    monkeypatch.setattr(pr.mf, "state_at", lambda states, ts: None)
    cfg = pr.load_config()
    cfg["params"]["state_filter"] = True
    out = pr.PaperRunner().do_round(cfg)
    assert any(a["action"] == "sell_open" for a in out["actions"])   # fail-open
    assert (out.get("rejects") or {}).get("state_na", 0) >= 1 or any(
        a.get("code") == "state_na" for a in out["actions"])
