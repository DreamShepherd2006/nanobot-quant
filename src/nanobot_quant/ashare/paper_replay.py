"""A 股 ETF 期权模拟账本 —— 历史数据离线回放（页面 / CLI 共用同一份实现）。

为什么在模块里而不是只放 scripts/
---------------------------------
原先只有 ``scripts/ashare_paper_replay.py``（自测工具）。2026-11-27 起页面
``/config/ashare`` 也要跑历史回放 —— 若两处各写一套，选档 / 出场 / 记账
必然漂移（口径分叉是本项目反复踩过的坑）。因此：**计算全部在这一份**，
CLI 脚本只做薄封装，HTTP handler 只做转发与状态。

边界（读数前必看）
------------------
- **只读**：不写实时账本 ``state.json``、不下单、不碰券商；结果单独落
  ``ashare_paper/replay/<run_id>.json``（保留最近 :data:`KEEP_RESULTS` 份）。
- **不是回测引擎**：bid 用 1m close 代理（免费通道没有历史盘口），不做参数
  扫描、不产出策略结论。
- **确定性**：无随机、无网络（数据全部来自 CSV），同输入重跑逐位一致。

数据依赖（QMT 导出，见 skill ``qmt-option-data``）
--------------------------------------------------
- ETF 1m：``stime,close,high,low,open,time,...``（时间列 CST）
- 期权 1m：``ts,code,open,high,low,close,volume,amount``（多合约同分片）
- 合约清单：``undl,code,month,type,strike,expire,mult,tick,...``
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import fields as dc_fields, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from nanobot_quant import credential_registry as creg
from nanobot_quant.ashare import SIM_CAPITAL_BASELINE
from nanobot_quant.ashare import option_chain as oc
from nanobot_quant.ashare import modelb_forward as mf
from nanobot_quant.ashare import paper_profiles as pp
from nanobot_quant.ashare import knock_in as ki
from nanobot_quant.ashare.exit_rules import DTE_BASES, dte_pair, trading_days_held
from nanobot_quant.ashare.paper_ledger import PaperLedger
from nanobot_quant.ashare.paper_strategy import (
    ARM_A,
    ARM_B,
    ARM_C,
    ARM_LABELS,
    HOLD_N_DEFAULT,
    PaperParams,
    can_open,
    pick_put,
    should_close,
    should_close_high9,
)
from nanobot_quant.ashare.td_panel import setup_by_session

LOG_PREFIX = "[ASHARE-REPLAY]"
DIR_NAME = "replay"                 # {paper_dir}/replay/<run_id>.json
KEEP_RESULTS = 10                   # 自动清理：只留最近 N 份
PROGRESS_EVERY_BARS = 2000          # 进度回调节流（按 bar 数）
DATASET_CACHE_S = 60.0              # 数据集扫描缓存（页面会反复刷新）
DEFAULT_UNDERLYING = "510050.SH"
DEFAULT_INITIAL = SIM_CAPITAL_BASELINE   # §33.87.14：研究层统一资金基准
ARMS_ALL = ("a", "b", "c", "both", "abc")
MATRIX_VERSION = 1                  # B1-A 评估矩阵载荷版本
MAX_MATRIX_SYMBOLS = 8              # 一次矩阵最多几个标的（防误选整批拖死回放）

DATA_ROOT_CANDIDATES = (
    "/data/legion/ashare_data",
    "/mnt/workspace/legion/ashare_data",
)


# ── 路径 / 小工具 ──────────────────────────────────────────


def paper_dir() -> Path:
    """与 ``paper_runner.paper_dir()`` 同一目录（同源，不另建一套）。"""
    return Path(creg._get_storage_dir()) / "ashare_paper"


def results_dir() -> Path:
    return paper_dir() / DIR_NAME


def data_root() -> Path:
    """数据根目录：env 覆盖 > 存在的候选 > 第一个（不存在时由上层报错）。"""
    env = os.environ.get("NANOBOT_ASHARE_DATA")
    if env:
        return Path(env)
    for p in DATA_ROOT_CANDIDATES:
        pp = Path(p)
        if pp.is_dir():
            return pp
    return Path(DATA_ROOT_CANDIDATES[0])


def _now_iso() -> str:
    """UTC 时间戳（带 Z，C201）——回放结果 created 一律 UTC，页面按 UTC 显示。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: dict) -> None:
    """原子写（同目录 tmp + replace）；失败显式抛错，不静默降级。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _head_line(path: Path, skip: int = 0) -> str:
    """第 ``skip+1`` 条非空行（QMT CSV 首行是表头，取数据行要 ``skip=1``）。"""
    seen = 0
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            if seen >= skip:
                return line.rstrip("\r\n")
            seen += 1
    return ""


def _tail_line(path: Path, nbytes: int = 8192) -> str:
    """读文件末尾一段，取最后一条非空行（CSV 首列即时间，够用且不必全文读）。"""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - nbytes))
            chunk = f.read().decode("utf-8-sig", errors="replace")
    except OSError:
        return ""
    lines = [x for x in chunk.splitlines() if x.strip()]
    return lines[-1] if lines else ""


def _fmt_ts(t: str | None) -> str:
    """``20261127113000`` → ``2026-11-27 11:30``（展示用，异常原样返回）。"""
    if not t or len(str(t)) < 12:
        return str(t or "")
    s = str(t)
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}"


def _sym_of_etf_file(name: str) -> str:
    m = re.match(r"^(\d{6})_([A-Z]{2})_1m\.csv$", name, re.I)
    if m:
        return f"{m.group(1)}.{m.group(2).upper()}"
    return name.replace("_1m.csv", "").replace("_", ".")


# ── 数据集扫描（页面下拉的数据来源） ──────────────────────

_DS_CACHE: dict = {"ts": 0.0, "root": "", "data": None}


def list_datasets(root: str | Path | None = None, *, force: bool = False) -> dict:
    """扫 ``{root}/qmt-etf-1m/run_*`` 与 ``{root}/qmt-option-1m/*``。

    只读，返回结构供页面下拉；结果缓存 :data:`DATASET_CACHE_S` 秒。
    目录缺失不报错（返回空列表 + ``notes``），让页面能打开并说明原因。
    """
    base = Path(root) if root else data_root()
    key = str(base)
    now = time.time()
    if (not force and _DS_CACHE["data"] is not None
            and _DS_CACHE["root"] == key
            and now - _DS_CACHE["ts"] < DATASET_CACHE_S):
        return _DS_CACHE["data"]

    notes: list[str] = []
    etf_runs: list[dict] = []
    opt_runs: list[dict] = []
    contracts: list[dict] = []

    etf_base = base / "qmt-etf-1m"
    if etf_base.is_dir():
        for run in sorted(etf_base.glob("run_*"), reverse=True):
            files = sorted(run.glob("*_1m.csv"))
            if not files:
                continue
            items = []
            for f in files:
                items.append({
                    "symbol": _sym_of_etf_file(f.name),
                    "file": f.name,
                    "first": _head_line(f, 1).split(",")[0],
                    "last": _tail_line(f).split(",")[0],
                    "size_mb": round(f.stat().st_size / 1048576, 2),
                })
            etf_runs.append({"name": run.name, "path": str(run), "files": items})
    else:
        notes.append(f"未找到 ETF 数据目录：{etf_base}")

    opt_base = base / "qmt-option-1m"
    if opt_base.is_dir():
        for run in sorted(opt_base.glob("run_*"), reverse=True):
            shards = sorted(run.glob("opt1m_*.csv"))
            if not shards:
                continue
            firsts, lasts = [], []
            for f in shards:
                a = _head_line(f, 1).split(",")[0]
                b = _tail_line(f).split(",")[0]
                if a:
                    firsts.append(a)
                if b:
                    lasts.append(b)
            pm = re.findall(r"opt1m_([0-9]{6}[A-Z]{2})_", " ".join(x.name for x in shards))
            opt_runs.append({
                "name": run.name,
                "path": str(run),
                "shards": len(shards),
                "underlyings": sorted(set(pm)),
                "first": min(firsts) if firsts else "",
                "last": max(lasts) if lasts else "",
            })
    else:
        notes.append(f"未找到期权数据目录：{opt_base}")

    if opt_base.is_dir():
        for p in sorted(opt_base.glob("*/contracts_all.csv")):
            try:
                d = pd.read_csv(p, encoding="utf-8-sig")
                contracts.append({
                    "name": f"{p.parent.name}/{p.name}",
                    "path": str(p),
                    "rows": int(len(d)),
                    "months": sorted({str(x) for x in d.get("month", pd.Series(dtype=str)).unique()}),
                    "underlyings": sorted({str(x) for x in d.get("undl", pd.Series(dtype=str)).unique()}),
                })
            except Exception as e:  # noqa: BLE001 — 单个文件坏了不拖垮下拉
                notes.append(f"{p} 读取失败：{type(e).__name__}: {e}")

    data = {"root": str(base), "etf_runs": etf_runs, "opt_runs": opt_runs,
            "contracts": contracts, "notes": notes,
            "profiles": [{"name": p.name, "label": p.label}
                         for p in [pp.DEFAULT_PROFILE, *pp.PROFILES.values()]],
            "defaults": {"underlying": DEFAULT_UNDERLYING,
                         "initial": DEFAULT_INITIAL, "arms": "both"}}
    _DS_CACHE.update({"ts": now, "root": key, "data": data})
    return data


# ── 数据载入 ──────────────────────────────────────────────


def load_etf(path: str) -> pd.DataFrame:
    d = pd.read_csv(path, encoding="utf-8-sig")
    d = d.loc[:, ~d.columns.duplicated()]
    d["dt"] = pd.to_datetime(d["stime"].astype(str), format="%Y%m%d%H%M%S")
    # ``setup_by_session`` 按 ``date`` 分组（隔夜从 0 重数），引擎需要 O/H/L/C/V
    d["date"] = d["dt"].dt.date
    for c in ("open", "volume"):
        if c not in d.columns:
            d[c] = 0.0
    return (d[["dt", "date", "open", "high", "low", "close", "volume"]]
            .sort_values("dt").reset_index(drop=True))


def load_contracts(path: str, underlying: str) -> dict[str, dict]:
    d = pd.read_csv(path, encoding="utf-8-sig")
    d = d[d["undl"] == underlying]
    meta: dict[str, dict] = {}
    for _, r in d.iterrows():
        meta[str(r["code"])] = {
            "code": str(r["code"]),
            "underlying": str(r["undl"]),
            "type": str(r["type"]).upper(),
            "strike": float(r["strike"]),
            "expiry": str(int(r["expire"])),
            "mult": int(r["mult"]),
        }
    return meta


def load_option_closes(opt_dirs, underlying: str,
                       codes: set[str]) -> dict[str, pd.Series]:
    """把分片里的 1m close 汇成 ``code → Series(index=dt, close)``（已 ffill）。

    ``opt_dirs`` 支持**多个目录**：QMT 按批次导出（基线 + 每日增量各一个
    ``run_*``），只有合并多批才覆盖到最新交易日。同一合约在多批里出现时按
    时间去重、后到者胜（``keep="last"``）。
    """
    if isinstance(opt_dirs, (str, os.PathLike)):
        opt_dirs = [opt_dirs]
    dirs = [str(x) for x in opt_dirs]
    prefix = underlying.replace(".", "")
    files: list[str] = []
    for d in dirs:
        files.extend(sorted(glob.glob(os.path.join(d, f"opt1m_{prefix}_*.csv"))))
    if not files:
        raise ValueError(
            f"未找到期权分片：{prefix} 在 {dirs}（期望 opt1m_{prefix}_*.csv）")
    frames = []
    for f in files:
        d = pd.read_csv(f, encoding="utf-8-sig", usecols=["ts", "code", "close"])
        d = d[d["code"].isin(codes)]
        if len(d):
            frames.append(d)
    if not frames:
        return {}
    d = pd.concat(frames, ignore_index=True)
    d["dt"] = pd.to_datetime(d["ts"].astype(str), format="%Y%m%d%H%M%S")
    out: dict[str, pd.Series] = {}
    for code, g in d.groupby("code", sort=False):
        s = g.set_index("dt")["close"].sort_index()
        s = s[~s.index.duplicated(keep="last")].ffill()
        out[str(code)] = s
    return out


# ── 回放 ──────────────────────────────────────────────────


ARM_ALIASES = {"both": [ARM_A, ARM_B], "ab": [ARM_A, ARM_B],
               "abc": [ARM_A, ARM_B, ARM_C]}


def _arm_list(arms) -> list[str]:
    """把 ``arms`` 解析成臂列表：``a`` / ``b`` / ``c`` / ``both``(=A+B) / ``abc``，
    也允许逗号分隔（如 ``a,c``）。未知名 fail-closed 报错，不静默回落 A。"""
    raw = str(arms or "both").strip().lower()
    if raw in ARM_ALIASES:
        return list(ARM_ALIASES[raw])
    out: list[str] = []
    for tok in raw.split(","):
        tok = tok.strip().upper()
        if tok not in (ARM_A, ARM_B, ARM_C):
            raise ValueError(f"未知出场臂 {tok!r}（可选 a / b / c / both / abc）")
        if tok not in out:
            out.append(tok)
    return out or [ARM_A]


def _day_of(ts: str) -> str:
    """把台账里的 ``entry_ts``（ISO，带 +08:00）转成日期字符串；解析不了返回空串。"""
    try:
        return datetime.fromisoformat(str(ts)).date().isoformat()
    except (TypeError, ValueError):
        return ""


def _chain_at(puts: dict[str, dict], closes: dict[str, pd.Series],
              t: datetime) -> list[dict]:
    """某一时刻的 put 链（``bid`` 用 1m close 代理）。

    买入选档与日级「可选档」探针共用这一处构造 —— 两处各写一套必然漂移
    （展示/度量与执行同源是本项目硬规矩）。
    """
    out: list[dict] = []
    for code, m in puts.items():
        s = closes.get(code)
        px = s.get(t) if s is not None else None
        if px is None or pd.isna(px) or px <= 0:
            continue
        out.append({"code": code, "underlying": m["underlying"],
                    "strike": m["strike"], "expiry": m["expiry"],
                    "bid": float(px)})
    return out


def _chain_delta(contracts: dict[str, dict], closes: dict[str, pd.Series],
                 t: datetime) -> tuple[list[dict], dict]:
    """某一时刻带 |Δ| 的 put 链（历史段 ``mid`` = 1m close 代理）。

    delta 需要**同一到期的 call 与 put** 一起才能算 parity 隐含远期 F，
    所以这里遍历完整合约表（而不是只遍历 puts），算完后只返回 put 行。
    失败分类（``no_f`` / ``no_iv`` / ``extreme_iv``）由调用方计入报告，
    不静默当「没货」。
    """
    rows: list[dict] = []
    for code, m in contracts.items():
        s = closes.get(code)
        px = s.get(t) if s is not None else None
        if px is None or pd.isna(px) or px <= 0:
            continue
        rows.append({"code": code, "underlying": m["underlying"],
                     "strike": m["strike"], "expiry": m["expiry"],
                     "right": str(m.get("type") or "").upper(),
                     "bid": float(px), "mid": float(px)})
    stats = oc.attach_deltas(rows, t.date())
    return [r for r in rows if r["right"] == "P"], stats


def run(etf: pd.DataFrame, contracts: dict[str, dict],
        closes: dict[str, pd.Series], *, underlying: str,
        initial: float, params: PaperParams, arm: str = "A",
        states: list[tuple] | None = None,
        progress=None) -> dict:
    led = PaperLedger(initial_cash=initial, mult=params.mult,
                      fee_open=params.fee_open, fee_close=params.fee_close,
                      fee_basis=params.fee_basis,
                      mult_by_code={c: int(m.get("mult") or params.mult)
                                    for c, m in contracts.items()},
                      mult_source_by_code={c: "contracts_snapshot"
                                           for c in contracts})
    puts = {c: m for c, m in contracts.items() if m["type"] == "P" and c in closes}
    if not puts:
        raise ValueError("合约表里没有可用的 put（检查 contracts 的 type 列与分片覆盖）")

    # P1.6：标的层分层 —— 共享层参数不变，只把该标的的 profile 覆盖上去。
    prof = pp.profile_of(underlying, params)
    eff = pp.apply_to(params, prof)
    rules = pp.rules_for_profile(arm, prof)
    arm_eff = prof.exit_arm or arm
    dd_mode = pp.needs_delta(prof)

    # 臂 C = **固定持有**（Cycle Exit 对照臂）：未显式配 hold_n_days 时取预注册值 5。
    # 不写默认值的话该臂只剩 DTE 强平 —— 那不是「固定持有期基线」，归因会错。
    if arm_eff == ARM_C and int(eff.hold_n_days or 0) <= 0:
        eff = replace(eff, hold_n_days=HOLD_N_DEFAULT)

    engine = "base" if pp.needs_countdown(prof) else "futu"
    # P3 状态过滤：状态序列由调用方用**全量** ETF 帧算好传进来（裁剪后的窗口
    # 不足以预热 ADX14/EMA55）；未传时退回当前窗口（预热不足 ⇒ None ⇒ fail-open 计数）。
    st_states = states if eff.state_filter else None
    if eff.state_filter and st_states is None:
        st_states = mf.states_from_1m(etf)
    etf = setup_by_session(etf, cmp_length=4, engine=engine)
    etf["prev_buy"] = etf["buy_setup_count"].shift(1).fillna(0)
    buy9 = (etf["buy_setup_count"] >= 9) & (etf["prev_buy"] < 9)
    if engine == "base":
        etf["prev_cd"] = etf["buy_countdown_count"].shift(1).fillna(0)
        cd13 = (etf["buy_countdown_count"] >= 13) & (etf["prev_cd"] < 13)
    else:
        etf["prev_cd"] = 0
        cd13 = pd.Series(False, index=etf.index)
    if prof.signal == "cd13":
        etf["signal"] = cd13
    elif prof.signal == "buy9_or_cd13":
        etf["signal"] = buy9 | cd13
    else:
        etf["signal"] = buy9

    # 「一浪」= 该标的从空仓到再次空仓；平仓后清位，允许下一浪再开
    wave_done: set[str] = set()
    # B2 障碍状态机（C203）：一浪内不可逆，空仓才归 idle；默认关 ⇒ 零成本
    knock_state = ki.IDLE
    knock_bars = 0
    knock_events: list[dict] = []
    stats = defaultdict(int)
    daily: list[dict] = []
    # 日级「可选档」探针（2026-11-30）：每日收盘时看链上是否真有合规候选。
    # 只读、不建仓、不改账本 —— 用来把「无期权行情 / 无合规候选 / 空仓」三件事分开，
    # 否则期权数据覆盖之前的日子会被算成「拦：无合适合约」，空仓率也被抬到接近 100%。
    dq: dict[str, list[str]] = {"eligible": [], "no_candidate": [],
                                "no_option": [], "signal": [], "prem_gate": []}

    def _chain(t: datetime) -> list[dict]:
        """当前时刻的 put 链；需要 |Δ| 时现算（失败分类计入 stats，不静默）。"""
        if not dd_mode:
            return _chain_at(puts, closes, t)
        rows, st = _chain_delta(contracts, closes, t)
        stats["delta_ok"] += int(st.get("ok") or 0)
        for key in ("no_f", "no_iv", "extreme_iv"):
            stats[f"delta_{key}"] += int(st.get(key) or 0)
        return rows

    n = len(etf)
    # 交易日序列（升序、日期字符串）：臂 C 的「固定持有 N 个交易日」要用它数天数，
    # 与 modelb_forward 的 horizon 结算同一套语义（exit_rules.trading_days_held）。
    all_days = [[d] for d in sorted({x.date().isoformat() for x in etf["dt"]})]
    for i in range(1, n):
        row = etf.iloc[i]
        t: datetime = row["dt"]
        spot = float(row["close"])
        today: date = t.date()
        ts = t.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        last_of_day = (i == n - 1) or (etf.iloc[i + 1]["dt"].date() != today)

        if progress is not None and i % PROGRESS_EVERY_BARS == 0:
            progress(i, n, arm)

        # 1) 到期结算（当日最后一根 bar，用收盘价作为结算参考）
        for code in list(led.shorts):
            sp = led.shorts[code]
            if today >= datetime.strptime(sp.expiry, "%Y%m%d").date() and last_of_day:
                r = led.settle_expiry(code=code, settle_spot=spot, ts=ts)
                if r["ok"]:
                    stats[r["fill"]["action"]] += 1
                    wave_done.discard(sp.underlying)
                continue

        # 2) 更新 mark（义务仓按期权现价、现货按 ETF 现价）
        for code in list(led.shorts):
            s = closes.get(code)
            if s is not None:
                px = s.get(t)
                if pd.notna(px) and px > 0:
                    led.mark_short(code, float(px))
        led.mark_etf(underlying, spot)

        # 3) 出场
        for code in list(led.shorts):
            sp = led.shorts[code]
            mark = sp.mark_px or sp.entry_px
            held = None
            if "hold_n" in rules:
                # 只在 hold_n 生效时算（默认关 ⇒ 不付这个成本）；找不到入场日
                # 算不出来时记一笔 hold_na 并跳过本轮，不静默当「未到期」。
                held = trading_days_held(all_days, _day_of(sp.entry_ts),
                                         today.isoformat())
                if held is None:
                    stats["hold_na"] += 1
                    held = 0
            if arm_eff == ARM_B:
                ok, why = should_close_high9(
                    sp.to_dict(), mark, today, eff,
                    sell_setup=int(row.get("sell_setup_count") or 0), rules=rules,
                    held_trading_days=held)
            else:
                ok, why = should_close(sp.to_dict(), mark, today, eff, rules=rules,
                                       held_trading_days=held)
            if not ok:
                continue
            try:
                exit_cal, exit_trd = dte_pair(sp.expiry, today)
            except ValueError:
                exit_cal = exit_trd = None
            r = led.buy_close(code=code, bar_close=mark, ts=ts, reason=why,
                              dte_calendar=exit_cal, dte_trading=exit_trd)
            if r["ok"]:
                stats["buy_close"] += 1
                if why.startswith("take_profit"):
                    stats["tp"] += 1
                elif why.startswith("high9_profit"):
                    stats["high9"] += 1
                elif why.startswith("hold_n"):
                    stats["hold_n"] += 1
                else:
                    stats["dte_force"] += 1
                wave_done.discard(sp.underlying)

        # 3.5) B2 障碍状态推进（只用当前已存在的 open 批次 ⇒ 开仓当根 bar 不参与，
        #      避免「bar 内先跌破、收盘才开仓」的同 bar 前视）。
        if eff.knock_in_filter:
            has_open_now = ki.has_open(led.shorts.values(), underlying)
            kb = ki.barrier_of(led.shorts.values(), underlying)
            if has_open_now and kb is None:
                stats["knock_na"] += 1
            prev_k = knock_state
            knock_state = ki.step(knock_state, low=float(row["low"]), close=spot,
                                  barrier=kb, has_open=has_open_now)
            knock_bars += 1
            if knock_state != prev_k:
                if knock_state == ki.KNOCKED:
                    stats["knock_n"] += 1
                elif knock_state == ki.RECOVERED:
                    stats["recover_n"] += 1
                if len(knock_events) < 200:
                    knock_events.append({"ts": ts, "state": knock_state,
                                         "spot": spot, "low": float(row["low"]),
                                         "barrier": kb})

        # 4) 信号 → 选档 → 开仓
        if bool(row["signal"]):
            stats["signal"] += 1
            dq["signal"].append(today.isoformat())
            ok_cnt, _ = can_open([s.to_dict() for s in led.shorts.values()],
                                 underlying, eff)
            # P3 状态过滤：用截至决策时刻（bar 收盘 = dt+1min）的最后一根
            # **已完成** 15m bar 状态；U = 趋势上行 ⇒ 不开新仓。
            # 状态取不到（预热不足）fail-open 并计数 —— 不静默、也不假装生效。
            st_state = None
            if st_states is not None:
                st_state = mf.state_at(
                    st_states, int((t + timedelta(minutes=1)).strftime("%Y%m%d%H%M%S")))
            if eff.knock_in_filter and ki.blocks(knock_state):
                # B2 障碍门优先于额度门：先判风险状态、再判额度（§33.90.7 ③）
                stats["block_knocked"] += 1
            elif not ok_cnt:
                stats["block_quota"] += 1
            elif eff.max_per_wave and underlying in wave_done:
                stats["block_wave"] += 1
            elif st_state == mf.STATE_UP:
                stats["block_state_u"] += 1
            else:
                if st_states is not None and st_state is None:
                    stats["state_na"] += 1
                chain = _chain(t)
                # G2 最小权利金门（min_premium_ratio>0 时生效）：被它拦掉的档位
                # 不计入候选，但要把「是门槛拦的」与「市场真没货」分开——
                # 否则 0 成交看上去跟没信号一样。
                # 已持仓合约必须先排除：同一标的有多个可卖合约，叠仓应该换一个，
                # 旧行为选回同一档 → 「合约已有持仓」→ 叠仓永远失败。
                held = {str(s.code) for s in led.shorts.values()
                        if s.underlying == underlying}
                g2: dict = {}
                pick = pick_put(chain, spot, today, eff, stats=g2,
                                exclude_codes=held)
                if pick is None:
                    if g2.get("prem_gate"):
                        stats["block_prem"] += 1
                    elif g2.get("held_pass"):
                        stats["block_dup_contract"] += 1
                    else:
                        stats["block_no_candidate"] += 1
                else:
                    r = led.sell_open(code=pick["code"], underlying=underlying,
                                      strike=pick["strike"], expiry=pick["expiry"],
                                      qty=1, bar_close=float(pick["bid"]), ts=ts,
                                      mult=int(pick.get("mult") or eff.mult),
                                      mult_source="contracts_snapshot",
                                      dte_calendar=pick.get("dte_calendar"),
                                      dte_trading=pick.get("dte_trading"),
                                      reason=(f"{prof.signal} setup="
                                              f"{int(row['buy_setup_count'])}"
                                              f" cd={int(row.get('buy_countdown_count') or 0)}"))
                    if r["ok"]:
                        stats["sell_open"] += 1
                        wave_done.add(underlying)
                    else:
                        why = r.get("reason", "")
                        if "成交价" in why:
                            stats["block_price"] += 1
                        elif "担保不足" in why:
                            stats["block_funds"] += 1
                        elif "已有持仓" in why:
                            # 兜底：理论上排除已持仓后不应再出现，出现即真重复
                            stats["block_dup_contract"] += 1
                        else:
                            stats["block_open_fail"] += 1

        if last_of_day:
            # 日级探针（只读）：该交易日到底有没有可选合约
            day_s = today.isoformat()
            chain_probe = _chain(t)
            g2p: dict = {}
            if not chain_probe:
                dq["no_option"].append(day_s)
            elif pick_put(chain_probe, spot, today, eff, stats=g2p) is None:
                # 把「因 G2 权利金门槛而无候选」单独分类：门开时这些天不算可选档日，
                # 但必须在报告里看得见，不能静默变成「这市场没货」。
                if g2p.get("prem_gate"):
                    dq["prem_gate"].append(day_s)
                else:
                    dq["no_candidate"].append(day_s)
            else:
                dq["eligible"].append(day_s)
            snap = led.snapshot()
            daily.append({"date": today.isoformat(), "equity": snap["equity"],
                          "cash": snap["cash"], "open": len(led.shorts)})
            led.record_day(today.isoformat())      # 循环效率统计的日级快照

    trading_days = [d["date"] for d in daily]
    day_quality = {k: sorted(set(v)) for k, v in dq.items()}
    return {"ledger": led, "stats": dict(stats), "daily": daily,
            "knock": {"enabled": bool(eff.knock_in_filter), "state": knock_state,
                      "bars": knock_bars, "events": knock_events},
            "day_quality": day_quality,
            "profile": pp.snapshot(underlying, params),
            "cycle": led.cycle_stats(trading_days=trading_days,
                                      day_quality=day_quality)}


def _summary(res: dict, params: PaperParams, arm: str = ARM_A,
             data_window: dict | None = None) -> str:
    led: PaperLedger = res["ledger"]
    st = res["stats"]
    snap = led.snapshot()
    cons = led.check_consistency()

    closes = [f for f in led.fills if f["action"] == "buy_close"]
    wins = [f for f in closes if (f.get("realized") or 0) > 0]
    assigns = [f for f in led.fills if f["action"] == "assign"]

    lines = [
        f"## 臂 {arm} — {ARM_LABELS.get(arm, arm)}",
        "",
        f"- 初始资金：{snap['initial_cash']:,.2f} 元",
        f"- 期末净值：{snap['equity']:,.2f} 元（{snap['return_pct']:+.4f}%）",
        f"- 已实现：{snap['realized']:,.2f} 元 · 未实现：{snap['unrealized']:,.2f} 元",
        f"- 担保占用：{snap['collateral_locked']:,.2f} 元 · 可用现金：{snap['available_cash']:,.2f} 元",
        f"- 费用口径：{snap['fee_basis']}（卖开 {snap['fee_open']:.2f} / "
        f"买平 {snap['fee_close']:.2f} 元/张）",
        f"- 净值一致性自检：{'✅ 通过' if cons['ok'] else '❌ 不符'}"
        f"（{cons['equity_minus_initial']:+.2f} vs {cons['realized_plus_unrealized']:+.2f}）",
        "",
        "### 动作统计",
        "",
        "| 项 | 次数 |",
        "|:--|--:|",
        f"| TD 买9 信号 | {st.get('signal', 0)} |",
        f"| 卖出开仓 | {st.get('sell_open', 0)} |",
        f"| 买入平仓 | {st.get('buy_close', 0)} |",
        (f"| ↳ 止盈 | {st.get('tp', 0)} |" if arm == ARM_A
         else (f"| ↳ 高9 + 浮盈 | {st.get('high9', 0)} |" if arm == ARM_B
               else f"| ↳ 固定持有满期 | {st.get('hold_n', 0)} |")),
        f"| ↳ DTE 强平 | {st.get('dte_force', 0)} |",
        f"| 行权接货 | {st.get('assign', 0)} |",
        f"| 到期作废 | {st.get('settle_otm', 0)} |",
        f"| 拦：额度 | {st.get('block_quota', 0)} |",
        f"| 拦：同浪 | {st.get('block_wave', 0)} |",
        f"| 拦：U 状态（ADX 上行）| {st.get('block_state_u', 0)} |",
        f"| 拦：敲入/已收复（B2 停新仓）| {st.get('block_knocked', 0)} |",
        f"| 拦：同合约已持仓 | {st.get('block_dup_contract', 0)} |",
        f"| 拦：无合适合约 | {st.get('block_no_candidate', 0)} |",
        f"| 拦：权利金门槛（G2）| {st.get('block_prem', 0)} |",
        f"| 拦：资金不足 | {st.get('block_funds', 0)} |",
        f"| 拦：成交价非正 | {st.get('block_price', 0)} |",
        f"| 拦：开仓失败（其他）| {st.get('block_open_fail', 0)} |",
        f"| 状态数据不足（fail-open）| {st.get('state_na', 0)} |",
        f"| 敲入次数 / 收复次数 | {st.get('knock_n', 0)} / {st.get('recover_n', 0)} |",
        "",
    ]
    if st.get('hold_na'):
        # 不静默：算不出持有天数的轮次单独计数（入场日不在数据覆盖内）
        lines.insert(len(lines) - 2,
                     f"| ↳ 持有天数算不出（跳过）| {st.get('hold_na', 0)} |")
    if closes:
        avg = sum((f.get("realized") or 0) for f in closes) / len(closes)
        lines += [
            "### 平仓统计",
            "",
            f"- 平仓笔数：{len(closes)}（胜 {len(wins)} / 负 {len(closes) - len(wins)}，"
            f"胜率 {len(wins) / len(closes) * 100:.1f}%）",
            f"- 每笔已实现均值：{avg:+.2f} 元/张",
            "",
        ]
    if assigns:
        lines.append(f"- 接货合计：{sum(f['assign_cost'] for f in assigns):,.2f} 元的 ETF")
        lines.append("")
    cyc = res.get("cycle") or {}
    if cyc:
        def _n(v) -> str:
            return "—" if v is None else f"{float(v):.2f}"

        hd = cyc.get("holding_days") or {}
        rg = cyc.get("reopen_gap_days") or {}
        basis = "交易日" if cyc.get("basis") == "trading" else "自然日"
        lines += [
            "### 循环效率",
            "",
            f"- 观测日数：{cyc.get('observed_days', 0)} 天（天数基准：{basis}）",
            f"- 持有天数：n={hd.get('n', 0)} · 中位 {_n(hd.get('median'))} · "
            f"均值 {_n(hd.get('mean'))} · 最长 {_n(hd.get('max'))}",
            f"- 担保占用·天：{float(cyc.get('collateral_days') or 0):,.2f} 元·天",
            f"- 空仓日：{cyc.get('idle_days', 0)} 天（只数交易日，不含休市）",
            f"- 重开间隔：n={rg.get('n', 0)} · 中位 {_n(rg.get('median'))} · "
            f"均值 {_n(rg.get('mean'))}",
        ]
        if cyc.get("eligible_days") is not None:
            # 分母口径（2026-11-30）：空仓率只算「存在合规候选」的交易日
            lines += [
                f"- 可选档日（存在合规候选）：{cyc['eligible_days']} 天"
                f" · 无合规候选：{cyc.get('no_candidate_days')} 天"
                f" · 权利金门槛拦掉（G2）：{cyc.get('prem_gate_days') or 0} 天"
                f" · 无期权行情：{cyc.get('no_option_days')} 天",
                f"- 可选档日内空仓：{cyc.get('idle_days_eligible')} / {cyc['eligible_days']} 天"
                f"（{_n(cyc.get('idle_rate_eligible_pct'))}%）",
                f"- 有买9 信号的交易日：{cyc.get('signal_days')} 天",
            ]
        lines += [""]
    lines += ["### 成交明细（前 20 条）", "",
              "| 时间 | 动作 | 合约 | 行权价 | 张数 | 价 | 已实现 | 原因 |",
              "|:--|:--|:--|--:|--:|--:|--:|:--|"]
    for f in led.fills[:20]:
        lines.append(
            f"| {f['ts'][:16]} | {f['action']} | {f['code']} | "
            f"{f.get('strike', '')} | {f.get('qty', '')} | {f.get('px', '')} | "
            f"{f.get('realized', '')} | {f.get('reason') or f.get('note', '')} |")
    lines += ["", f"（共 {len(led.fills)} 条成交，此处截取前 20 条）", ""]
    if res["daily"]:
        lines += ["### 按日净值（末 10 个交易日）", "",
                  "| 日期 | 净值 | 现金 | 在仓 |", "|:--|--:|--:|--:|"]
        for d in res["daily"][-10:]:
            lines.append(f"| {d['date']} | {d['equity']:,.2f} | {d['cash']:,.2f} | {d['open']} |")
        lines.append("")
    return "\n".join(lines)


CAVEATS = [
    "- **bid 用 1m close 代理**：免费通道没有历史盘口，期权分钟线又是「无成交沿用上一价」，",
    "  流动性差的深虚值合约报价会偏乐观；实盘下单前必须看真盘口。",
    "- **到期窗口过滤是主要拦截源**：A 股 ETF 期权同时只有 4 个月份，",
    "  「拦：无合适合约」多数来自所选到期档不在 [min_dte, max_dte] 窗口内，",
    "  不是选档 bug —— 查看该时段实际在售月份的 DTE 即可确认。",
    "- **分母口径**：空仓率 / 循环效率只把「存在合规候选的交易日」算进分母；",
    "  期权数据覆盖之前的日子单列为「无期权行情」，不计拦截、不进分母。",
    "- **本报告不是策略结论**：只验证账本记账与规则链路，不做参数裁决。",
]


# B1-A 评估矩阵的不变量：写进载荷与报告，页面/对话读数前先看到这些
MATRIX_GUARDS = (
    "逐格独立：每个（标的 × 臂）自建账本、各自从同一初始资金起步，互不影响。",
    "不得相加、不得跨臂平均、不得跨标的合并——格与格之间不是同一个账户。",
    "每格样本量不同（成交 / 平仓笔数、可选档日），样本未达门槛时只能读方向，不能当收益结论。",
    "机制验收阶段：只验证链路与可观测性，不做参数裁决（哪条臂 / 什么参数留到参数优化阶段）。",
)


def _arm_row(arm: str, res: dict) -> dict:
    led: PaperLedger = res["ledger"]
    snap = led.snapshot()
    closes = [f for f in led.fills if f["action"] == "buy_close"]
    wins = [f for f in closes if (f.get("realized") or 0) > 0]
    return {
        "arm": arm,
        "label": ARM_LABELS.get(arm, arm),
        "equity": snap["equity"],
        "return_pct": snap["return_pct"],
        "realized": snap["realized"],
        "unrealized": snap["unrealized"],
        "initial_cash": snap["initial_cash"],
        "collateral_locked": snap["collateral_locked"],
        "available_cash": snap["available_cash"],
        "fills": len(led.fills),
        "closes": len(closes),
        "wins": len(wins),
        "win_rate": (len(wins) / len(closes) * 100.0) if closes else 0.0,
        "fee_basis": snap["fee_basis"],
        "fee_open": snap["fee_open"],
        "fee_close": snap["fee_close"],
        "stats": res["stats"],
        "consistency": led.check_consistency(),
        "daily": res["daily"],
        "cycle": res.get("cycle") or {},
        "knock": res.get("knock") or {},
        "profile": res.get("profile") or {},
        "shorts": [s.to_dict() for s in led.shorts.values()],
        "fills_detail": list(led.fills),
    }


def _slice_days(etf: pd.DataFrame, closes: dict[str, pd.Series],
                start: str | None, end: str | None):
    """按日期裁剪（``YYYY-MM-DD``）；非法值 fail-closed 报错。"""
    def _parse(v, name):
        if v in (None, ""):
            return None
        try:
            return datetime.strptime(str(v)[:10], "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"{name} 日期格式非法（要 YYYY-MM-DD，收到 {v!r}）")

    s, e = _parse(start, "start"), _parse(end, "end")
    if s and e and s > e:
        raise ValueError(f"区间非法：start {start} 晚于 end {end}")
    if s is not None:
        etf = etf[etf["dt"] >= s]
    if e is not None:
        etf = etf[etf["dt"] < e + timedelta(days=1)]
    etf = etf.reset_index(drop=True)
    out_closes = {}
    for code, series in closes.items():
        x = series
        if s is not None:
            x = x[x.index >= s]
        if e is not None:
            x = x[x.index < e + timedelta(days=1)]
        # 裁剪窗口之前的最后价要保留，避免区间首日被 ffill 顶部截断成 NaN
        if s is not None and len(x) == 0:
            prior = series[series.index < s]
            if len(prior):
                x = prior.tail(1)
        out_closes[code] = x
    return etf, out_closes, s, e


def run_replay(*, etf_csv: str, opt_dirs, contracts_csv: str,
               underlying: str = DEFAULT_UNDERLYING,
               initial: float = DEFAULT_INITIAL, arms: str = "both",
               tp: float | None = None, force_dte: int | None = None,
               min_dte: int | None = None, max_dte: int | None = None,
               dte_basis: str | None = None,
               min_premium_ratio: float | None = None,
               state_filter: bool | None = None,
               knock_in_filter: bool | None = None,
               profile: str | None = None,
               profile_map: dict | None = None,
               profile_ignored: dict | None = None,
               start: str | None = None, end: str | None = None,
               progress=None) -> dict:
    """高层入口：校验 → 载入 → 裁剪 → 跑臂 → 结构化结果 + markdown。

    参数 ``arms``：``a`` / ``b`` / ``c`` / ``both``(=A+B) / ``abc``(=A+B+C)，或逗号分隔。
    规则参数留空 = ``PaperParams`` 默认。
    ``dte_basis``：``calendar``（默认，自然日，零行为变化）/ ``trading``
    （工作日近似，B1 研究基准）—— 只影响本次回放，不写回实时账本配置。
    ``min_premium_ratio``：G2 最小权利金门（净权利金 ÷ 往返成本 ≥ N）；留空/0 = 关。
    ``state_filter``：P3 状态过滤（ADX14 三态里 U = 趋势上行时禁开新仓）；
    留空 = ``PaperParams`` 默认（关）。只拦开仓，不动出场。
    ``knock_in_filter``：B2 「敲入后停新仓」（C203，见 §33.90）；留空 = 默认关。
    knocked 由 ETF 1m bar 的 low 与「最早未平批次行权价」判定，一浪内不可逆，
    只拦新开卖 Put，不动出场与到期结算。
    ``profile``：标的 profile 名（见 :mod:`paper_profiles`）；留空 = 默认 profile，
    与 P1.6 之前完全一致。
    ``profile_map``：``{标的: profile 名}`` 绑定表（页面传持久化配置里的绑定）；
    显式 ``profile`` 对该标的**覆盖**表里的值 —— 面板绑定与实际执行必须同源，
    否则会重演「页面显示 588000=high_vol_cd13、回放实际跑 default」这类静默分叉。
    """
    for p in [etf_csv, contracts_csv, *([opt_dirs] if isinstance(opt_dirs, str) else opt_dirs)]:
        if not p or not os.path.exists(str(p)):
            raise ValueError(f"路径不存在：{p}")
    try:
        _arm_list(arms)      # 逐项校验（未知名 fail-closed，不静默回落 A）
    except ValueError as exc:
        raise ValueError(f"{exc}；可选 {' / '.join(ARMS_ALL)}")
    try:
        initial = float(initial)
    except (TypeError, ValueError):
        raise ValueError(f"初始资金必须是数字（{initial!r}）")
    if initial <= 0:
        raise ValueError("初始资金必须为正")

    kwargs = {}
    if tp is not None:
        kwargs["take_profit_pct"] = float(tp)
    if force_dte is not None:
        kwargs["force_close_dte"] = int(force_dte)
    if min_dte is not None:
        kwargs["min_dte"] = int(min_dte)
    if max_dte is not None:
        kwargs["max_dte"] = int(max_dte)
    if dte_basis is not None:
        basis = str(dte_basis).strip().lower()
        if basis not in DTE_BASES:
            raise ValueError(
                f"dte_basis 只能是 {' / '.join(DTE_BASES)}（收到 {dte_basis!r}）")
        kwargs["dte_basis"] = basis
    if min_premium_ratio is not None:
        try:
            ratio = float(min_premium_ratio)
        except (TypeError, ValueError):
            raise ValueError(
                f"min_premium_ratio 必须是数字（收到 {min_premium_ratio!r}）")
        if ratio < 0 or ratio > 20:
            raise ValueError(
                f"min_premium_ratio 须在 0–20（0 = 关，收到 {ratio!r}）")
        kwargs["min_premium_ratio"] = ratio
    if state_filter is not None:
        kwargs["state_filter"] = bool(state_filter)
    if knock_in_filter is not None:
        kwargs["knock_in_filter"] = bool(knock_in_filter)
    # 标的 ↔ profile 绑定：先铺持久化绑定表，再用本次显式 profile 覆盖本标的
    # （未知名在 PaperParams 构造时 fail-closed，不静默回退默认）。
    merged_pm: dict[str, str] = {}
    if isinstance(profile_map, dict):
        for _k, _v in profile_map.items():
            _ks, _vs = str(_k).strip().upper(), str(_v).strip()
            if _ks and _vs and _vs != "default":
                if not re.match(r"^\d{6}\.[A-Z]{2}$", _ks):
                    raise ValueError(f"profile_map 的键应为 510050.SH 形式（收到 {_ks!r}）")
                merged_pm[_ks] = _vs
    elif profile_map not in (None, ""):
        raise ValueError(
            f"profile_map 必须是 {{标的: profile 名}} 字典（收到 {type(profile_map).__name__}）")
    if profile:
        merged_pm[str(underlying).strip().upper()] = str(profile)
    # 只把本次标的的绑定交给 PaperParams（其它标的的绑定不参与计算），
    # 未回放的绑定写进 payload 并在 CLI 侧提示（C208，不静默忽略）。
    _sym_key = str(underlying).strip().upper()
    used_pm = {k: v for k, v in merged_pm.items() if k == _sym_key}
    pm_ignored = {k: v for k, v in merged_pm.items() if k != _sym_key}
    if used_pm:
        kwargs["profile_map"] = used_pm
    params = PaperParams(**kwargs)
    prof = pp.profile_of(underlying, params)

    def _prog(stage, done=0, total=0, arm=""):
        if progress is not None:
            progress({"stage": stage, "done": done, "total": total, "arm": arm})

    _prog("load_etf")
    etf_all = load_etf(etf_csv)
    _prog("load_contracts")
    contracts = load_contracts(contracts_csv, underlying)
    put_codes = {c for c, m in contracts.items() if m["type"] == "P"}
    codes = set(put_codes)
    if pp.needs_delta(prof):
        # |Δ| 选档要用**同一到期的 call 与 put** 一起算 parity 隐含远期，
        # 否则 delta 算不出来（历史段没存 delta，只能现算）。
        codes |= {c for c, m in contracts.items() if m["type"] == "C"}
    if not put_codes:
        raise ValueError(f"合约清单里没有 {underlying} 的 put（检查 undl 列）")
    _prog("load_options")
    closes_all = load_option_closes(opt_dirs, underlying, codes)
    if not closes_all:
        raise ValueError("选中的期权批次里没有该标的的 put 行情（检查 run 目录与标的）")

    etf, closes, s, e = _slice_days(etf_all, closes_all, start, end)
    if len(etf) < 20:
        raise ValueError(f"区间内 ETF 只有 {len(etf)} 根 1m bar，太短（至少 20）")
    # P3 状态过滤：状态序列用**全量** ETF 帧算（裁剪后的窗口预热不足 ADX14/EMA55），
    # 逐 bar 查表只为「截至当前时刻已完成的 15m bar」，不构成前视。
    states = mf.states_from_1m(etf_all) if params.state_filter else None

    opt_first = min(x.index.min() for x in closes.values() if len(x))
    opt_last = max(x.index.max() for x in closes.values() if len(x))
    window = {
        "etf_first": etf["dt"].iloc[0].strftime("%Y-%m-%d %H:%M"),
        "etf_last": etf["dt"].iloc[-1].strftime("%Y-%m-%d %H:%M"),
        "etf_bars": int(len(etf)),
        "opt_first": opt_first.strftime("%Y-%m-%d %H:%M"),
        "opt_last": opt_last.strftime("%Y-%m-%d %H:%M"),
        "opt_codes": len([c for c in closes if c in put_codes]),
        "overlap_first": max(etf["dt"].iloc[0], opt_first).strftime("%Y-%m-%d %H:%M"),
        "overlap_last": min(etf["dt"].iloc[-1], opt_last).strftime("%Y-%m-%d %H:%M"),
    }
    # 交易日级三段拆分（2026-11-30）：把「没有期权行情」的日子从可选档日里剔出去，
    # 否则它们会被算成「拦：无合适合约」、还会把空仓率抬到接近 100%。
    etf_days = sorted({d.date() for d in etf["dt"]})
    overlap_days = [d for d in etf_days if opt_first.date() <= d <= opt_last.date()]
    window["etf_days"] = len(etf_days)
    window["overlap_days"] = len(overlap_days)
    window["no_option_days"] = len(etf_days) - len(overlap_days)
    window["no_option_pre_days"] = sum(1 for d in etf_days if d < opt_first.date())
    window["no_option_post_days"] = sum(1 for d in etf_days if d > opt_last.date())
    notes: list[str] = []
    if opt_first > etf["dt"].iloc[0]:
        notes.append(f"{window['etf_first']} ~ {window['opt_first']} 无期权行情："
                     "该段的买9 信号不会成交（计入「拦：无合适合约」）。")
    if opt_last < etf["dt"].iloc[-1]:
        notes.append(f"{window['opt_last']} ~ {window['etf_last']} 无期权行情："
                     "该段只按 ETF 行情估值，不会开新仓。")
    window["notes"] = notes

    arm_list = _arm_list(arms)
    results: dict[str, dict] = {}
    md_parts: list[str] = []
    for arm in arm_list:
        _prog("replay", 0, len(etf), arm)
        res = run(etf, contracts, closes, underlying=underlying, initial=initial,
                  params=params, arm=arm, states=states,
                  progress=(lambda d, t, a: _prog("replay", d, t, a)) if progress else None)
        results[arm] = _arm_row(arm, res)
        md_parts.append(_summary(res, params, arm, window))

    head = [
        "# 模拟账本历史回放",
        "",
        f"- 标的：**{underlying}** · 初始资金：{initial:,.2f} 元",
        f"- 回放区间：{window['etf_first']} ~ {window['etf_last']}（{window['etf_bars']} 根 1m · "
        f"{window['etf_days']} 个交易日）",
        f"- 期权行情覆盖：{window['opt_first']} ~ {window['opt_last']}"
        f"（{window['opt_codes']} 个 put 合约有行情）",
        f"- 有效重叠区间（有期权行情）：**{window['overlap_first']} ~ {window['overlap_last']}**"
        f"，共 {window['overlap_days']} 个交易日",
        f"- 无期权行情：{window['no_option_days']} 个交易日"
        f"（前 {window['no_option_pre_days']} 天 / 后 {window['no_option_post_days']} 天）"
        " —— 该段买9 计入「拦：无合适合约」，**不进循环效率分母**",
        f"- 规则参数：止盈 {params.take_profit_pct:.0f}% · DTE 强平 ≤{params.force_close_dte} · "
        f"到期窗口 [{params.min_dte}, {params.max_dte}] · 每浪 {params.max_per_wave or '关'}",
        ("- 状态过滤（P3）：**开** —— ADX14 三态里的 U（趋势上行）禁开新仓；"
         "只拦 BUY，状态取截至决策时刻已完成的最后一根 15m bar"
         if params.state_filter
         else "- 状态过滤（P3）：关（ADX 状态不参与开仓判定）"),
        (f"- 标的 profile：**{prof.name}** — {prof.label}"
         f"（信号 {prof.signal} · 选档 {prof.pick_mode}"
         + (f" |Δ|{prof.delta_target:g}±{prof.delta_band:g}"
            if prof.pick_mode == "delta" else "")
         + (" · 到期接货（不执行 DTE 强平）" if prof.accept_assignment else "") + "）"),
        *_knock_head(results, arm_list),
        (f"- G2 最小权利金门：**≥ {params.min_premium_ratio:g}× 往返成本**"
         f"（往返成本 {params.round_trip_cost:.2f} 元/张 = 往返费 {params.fee_round_trip:.2f} + 2 tick）"
         if float(params.min_premium_ratio or 0) > 0
         else "- G2 最小权利金门：关（净权利金只要求 > 0）"),
        f"- DTE 口径：**{params.dte_basis}**"
        + ("（工作日计数、不认法定节假日 ⇒ 近似）" if params.dte_basis == "trading"
           else "（自然日，与 QMT 脚本同口径）"),
        "",
    ]
    if notes:
        head += ["## ⚠ 数据窗口提示", ""] + [f"- {n}" for n in notes] + [""]
    _pm_ign = {**(profile_ignored or {}), **pm_ignored}
    if _pm_ign:
        head.insert(len(head) - 1,
                    "- profile_map 未回放的标的（已保存、本次不生效）："
                    + "、".join(f"{k}={v}" for k, v in sorted(_pm_ign.items())))
    if ARM_C in arm_list:
        head.insert(len(head) - 1,
                    f"- 臂 C（固定持有）：持有满 **{int(params.hold_n_days or HOLD_N_DEFAULT)} "
                    "个交易日**买回（人工预注册固定值，非扫参结果；与 DTE 强平取较早者）")
    if len(arm_list) >= 2:
        head += [f"## {'两臂' if len(arm_list) == 2 else '多臂'}对照", "",
                 "各臂共用同一份 ETF 1m 与期权行情、同一套入场与选档规则，**只差出场规则**："]
        head += [f"- {a} = {ARM_LABELS.get(a, a)}" for a in arm_list]
        head += ["",
                 "| 臂 | 净值 | 收益率 | 已实现 | 未实现 | 成交笔数 | 平仓笔数 | 胜 | 胜率 |",
                 "|:--|--:|--:|--:|--:|--:|--:|--:|--:|"]
        for arm in arm_list:
            r = results[arm]
            head.append(f"| {arm} | {r['equity']:,.2f} | {r['return_pct']:+.4f}% | "
                        f"{r['realized']:,.2f} | {r['unrealized']:,.2f} | {r['fills']} | "
                        f"{r['closes']} | {r['wins']} | {r['win_rate']:.1f}% |")
        head += ["",
                 "> 逐格独立：每格自建账本、各自从同一初始资金起步，"
                 "**不得相加、不得跨臂平均、不得跨标的合并**；样本未达门槛时只能读方向。",
                 "", "---", ""]

    markdown = ("\n".join(head) + "\n" + "\n".join(md_parts) + "\n"
                + "## 口径与数据限制（读数前必看）\n\n" + "\n".join(CAVEATS) + "\n")
    return {
        "ok": True,
        "created": _now_iso(),
        "input": {
            "etf_csv": str(etf_csv),
            "opt_dirs": [str(x) for x in (opt_dirs if not isinstance(opt_dirs, str) else [opt_dirs])],
            "contracts_csv": str(contracts_csv),
            "underlying": underlying,
            "initial": initial,
            "arms": arms,
            "start": start or "",
            "end": end or "",
            "params": {f.name: getattr(params, f.name) for f in dc_fields(params)},
            "profile_map": used_pm,
            "profile_ignored": {**(profile_ignored or {}), **pm_ignored},
        },
        "data_window": window,
        "arms": results,
        "profile": pp.snapshot(underlying, params),
        "dte_basis": params.dte_basis,
        "markdown": markdown,
    }


def _cell_row(sym: str, arm: str, row: dict, params: dict | None = None) -> dict:
    cyc = row.get("cycle") or {}
    p = params or {}
    hold_n = int(p.get("hold_n_days") or 0)
    if arm == ARM_C and not hold_n:
        hold_n = HOLD_N_DEFAULT          # 臂 C 未显式配置时回放取预注册值
    return {
        "underlying": sym,
        "arm": arm,
        "label": row.get("label") or ARM_LABELS.get(arm, arm),
        "equity": row["equity"],
        "return_pct": row["return_pct"],
        "realized": row["realized"],
        "unrealized": row["unrealized"],
        "fills": row["fills"],
        "closes": row["closes"],
        "wins": row["wins"],
        "win_rate": row["win_rate"],
        "eligible_days": cyc.get("eligible_days"),
        "idle_rate_eligible_pct": cyc.get("idle_rate_eligible_pct"),
        "signal_days": cyc.get("signal_days"),
        "consistency_ok": bool((row.get("consistency") or {}).get("ok")),
        # 逐格生效参数快照：profile 按标的绑定时各格规则可不同，不得只报一份
        "params": {
            "profile": p.get("profile") or "default",
            "dte_basis": p.get("dte_basis"),
            "pick_mode": p.get("pick_mode"),
            "delta_target": p.get("delta_target"),
            "delta_band": p.get("delta_band"),
            "min_distance_pct": p.get("min_distance_pct"),
            "min_dte": p.get("min_dte"),
            "max_dte": p.get("max_dte"),
            "force_close_dte": p.get("force_close_dte"),
            "take_profit_pct": p.get("take_profit_pct"),
            "hold_n_days": hold_n,
            "min_premium_ratio": p.get("min_premium_ratio"),
            "state_filter": bool(p.get("state_filter")),
            "knock_in_filter": bool(p.get("knock_in_filter")),
            "max_per_wave": p.get("max_per_wave"),
            "profile": p.get("profile") or "default",
            "signal": p.get("signal"),
            "accept_assignment": bool(p.get("accept_assignment")),
        },
    }


def _knock_head(arms: dict, arm_list: list) -> list[str]:
    """B2 敲入门状态行（C207）——开/关都显式写出来，避免「没看到」被当成「没启用」。

    行带臂名：敲入门虽按标的生效，但状态推进依赖各臂自己的持仓（障碍 = 最早一批
    strike），两臂完全可能不同，所以逐臂列而不是取一个代表。
    """
    rows = [(a, (arms.get(a) or {}).get("knock") or {}) for a in arm_list]
    if not any(k.get("enabled") for _, k in rows):
        return ["- 敲入门（B2）：关（未启用）"]
    parts = []
    for a, k in rows:
        ev = k.get("events") or []
        n_kn = sum(1 for e in ev if e.get("state") == "knocked")
        n_rc = sum(1 for e in ev if e.get("state") == "recovered")
        tail = "，事件已截断至 200 条" if len(ev) >= 200 else ""
        parts.append(f"臂 {a}：敲入 {n_kn} / 收复 {n_rc} / 推进 {k.get('bars', 0)} bars"
                     f"（当前 {k.get('state') or '—'}{tail}）")
    return ["- 敲入门（B2）：**开** —— " + "；".join(parts)]


def _matrix_markdown(syms: list[str], per_symbol: dict, cells: list[dict],
                     arm_list: list[str], params: PaperParams, initial: float,
                     params_by_sym: dict | None = None,
                     guards: list[str] | None = None) -> str:
    pbs = params_by_sym or {}
    eff0 = pbs.get(syms[0]) or {}

    def _e(key, default):
        v = eff0.get(key)
        return default if v is None else v

    def _dash(v, fmt="{}") -> str:
        return "—" if v is None else fmt.format(v)

    head = [
        f"# B1-A 评估矩阵（{len(syms)} 标的 × {len(arm_list)} 臂 = {len(cells)} 格）", "",
        f"- 生成时间：{_now_iso()}",
        f"- 初始资金：{float(initial):,.2f} 元（每格各自独立起步，互不影响）",
        f"- 臂：{' / '.join(f'{a}（{ARM_LABELS.get(a, a)}）' for a in arm_list)}",
        f"- 规则参数（首个标的生效值）：止盈 {_e('take_profit_pct', params.take_profit_pct):.0f}% · "
        f"DTE 强平 ≤{_e('force_close_dte', params.force_close_dte)} · "
        f"到期窗口 [{_e('min_dte', params.min_dte)}, {_e('max_dte', params.max_dte)}] · "
        f"每浪 {_e('max_per_wave', params.max_per_wave) or '关'} · "
        f"DTE 口径 {('交易日' if _e('dte_basis', params.dte_basis) == 'trading' else '自然日')}"
        f"（{_e('dte_basis', params.dte_basis)}）· profile {eff0.get('profile') or 'default'} · "
        f"状态过滤 {'开' if _e('state_filter', params.state_filter) else '关'} · "
        f"敲入门 {'开' if _e('knock_in_filter', params.knock_in_filter) else '关'}",
        "",
        "## 矩阵（逐格独立）", "",
        "| 标的 | 臂 | profile | 净值 | 收益率 | 已实现 | 未实现 | 成交 | 平仓 | 胜率 | 可选档日 | 空仓率 | 一致性 |",
        "|:--|:--|:--|--:|--:|--:|--:|--:|--:|--:|--:|--:|:--|",
    ]
    for c in cells:
        arm_txt = str(c["arm"])
        if c.get("arm_effective") and c["arm_effective"] != c["arm"]:
            arm_txt += f"（实走 {c['arm_effective']}）"
        head.append(
            f"| {c['underlying']} | {arm_txt} | {(c.get('params') or {}).get('profile') or 'default'} | "
            f"{c['equity']:,.2f} | {c['return_pct']:+.4f}% | "
            f"{c['realized']:,.2f} | {c['unrealized']:,.2f} | {c['fills']} | {c['closes']} | "
            f"{c['win_rate']:.1f}% | {_dash(c['eligible_days'])} | "
            f"{_dash(c['idle_rate_eligible_pct'], '{:.2f}%')} | "
            f"{'✅' if c['consistency_ok'] else '❌'} |")
    head += ["", "## 逐标的区间与覆盖", "",
             "| 标的 | ETF 区间 | 1m 根数 | 期权覆盖 | 有效重叠 | 有期权行情日 |",
             "|:--|:--|--:|:--|:--|--:|"]
    for sym in syms:
        w = per_symbol[sym]["data_window"]
        head.append(f"| {sym} | {w['etf_first']} ~ {w['etf_last']} | {w['etf_bars']} | "
                    f"{w['opt_first']} ~ {w['opt_last']} | "
                    f"{w['overlap_first']} ~ {w['overlap_last']} | {_dash(w.get('overlap_days'))} |")
    head += ["", "## B2 敲入门状态", ""]
    for sym in syms:
        _ps = per_symbol.get(sym) or {}
        _arms = _ps.get("arms") or {}
        for _line in _knock_head(_arms, list(_arms)):
            head.append(f"- {sym}：{_line.lstrip('- ')}")
    head += ["", "## 读法与限制（逐格读数前必看）", "",
             *[f"- {g}" for g in (guards if guards is not None else MATRIX_GUARDS)]]
    if len({json.dumps(v, sort_keys=True, ensure_ascii=False) for v in pbs.values()}) > 1:
        head += ["", "### 逐标的生效参数（各格规则不同，逐行核对）", "",
                 "| 标的 | 选档 | Δ 目标±带宽 | 虚值% | DTE 窗口 | 强平 | 止盈 | 持有 N | 每浪 | 权利金比 | 状态过滤 | DTE 口径 |",
                 "|:--|:--|:--|--:|:--|--:|--:|--:|--:|--:|:--|:--|"]
        for sym in syms:
            p = pbs.get(sym) or {}
            hold = int(p.get("hold_n_days") or 0)
            if ARM_C in arm_list and not hold:
                hold = HOLD_N_DEFAULT
            head.append(
                f"| {sym} | {p.get('pick_mode')} | {p.get('delta_target')}±{p.get('delta_band')} | "
                f"{p.get('min_distance_pct')} | [{p.get('min_dte')}, {p.get('max_dte')}] | "
                f"{p.get('force_close_dte')} | {p.get('take_profit_pct')}% | "
                f"{hold} | {p.get('max_per_wave')} | "
                f"{p.get('min_premium_ratio')} | "
                f"{'开' if p.get('state_filter') else '关'} | {p.get('dte_basis')} |")
    head += ["", ""]
    detail = []
    for sym in syms:
        detail += [f"## 逐标的明细 — {sym}", "", per_symbol[sym]["markdown"].rstrip(), ""]
    return ("\n".join(head + detail)
            + "\n## 口径与数据限制（读数前必看）\n\n" + "\n".join(CAVEATS) + "\n")


def run_matrix(*, cells, opt_dirs, contracts_csv, initial: float = DEFAULT_INITIAL,
               arms: str = "both", tp: float | None = None, force_dte: int | None = None,
               min_dte: int | None = None, max_dte: int | None = None,
               dte_basis: str | None = None, min_premium_ratio: float | None = None,
               state_filter: bool | None = None,
               knock_in_filter: bool | None = None,
               profile: str | None = None,
               profile_map: dict | None = None,
               profile_ignored: dict | None = None,
               start: str | None = None, end: str | None = None,
               progress=None) -> dict:
    """B1-A 评估矩阵：一次跑完「标的 × 臂」的全部格，逐格独立输出。

    ``cells`` = ``[{"underlying": "510050.SH", "etf_csv": "..."}, ...]``；
    每格就调一次 :func:`run_replay`（同一套入场/选档/出场代码，不另写一份），
    本函数只负责编排与**逐格并列展示**：不做跨格合计 / 平均 / 合并，
    与 B1-A 的「逐格独立」口径一致（见 :data:`MATRIX_GUARDS`）。

    单标的回放仍直接走 :func:`run_replay`（页面只选一个标的时即如此），
    矩阵只是多标的的编排层，决策路径不变。
    """
    if not isinstance(cells, (list, tuple)) or not cells:
        raise ValueError("矩阵至少需要一个标的（cells 不能为空）")
    if len(cells) > MAX_MATRIX_SYMBOLS:
        raise ValueError(f"一次矩阵最多 {MAX_MATRIX_SYMBOLS} 个标的（收到 {len(cells)}）")
    arm_list = _arm_list(arms)
    syms: list[str] = []
    per_symbol: dict[str, dict] = {}
    cells_in: list[dict] = []
    for idx, cell in enumerate(cells, 1):
        if not isinstance(cell, dict):
            raise ValueError(f"cells 的每一项必须是 {{underlying, etf_csv}}（收到 {cell!r}）")
        sym = str(cell.get("underlying") or cell.get("symbol") or "").strip().upper()
        if not re.match(r"^\d{6}\.[A-Z]{2}$", sym):
            raise ValueError(f"标的格式应为 510050.SH（收到 {sym!r}）")
        if sym in per_symbol:
            raise ValueError(f"标的重复：{sym}（同一标的只跑一次，避免重复计数）")
        if not cell.get("etf_csv"):
            raise ValueError(f"{sym} 缺少 etf_csv")

        def _prog(stage, done=0, total=0, arm="", _sym=sym, _idx=idx, _n=len(cells)):
            if progress is not None:
                progress({"stage": stage, "done": done, "total": total,
                          "arm": (f"{_sym}·{arm}" if arm else _sym),
                          "cell_index": _idx, "cell_total": _n})

        per_symbol[sym] = run_replay(
            etf_csv=cell["etf_csv"], opt_dirs=opt_dirs, contracts_csv=contracts_csv,
            underlying=sym, initial=initial, arms=arms, tp=tp, force_dte=force_dte,
            min_dte=min_dte, max_dte=max_dte, dte_basis=dte_basis,
            min_premium_ratio=min_premium_ratio, state_filter=state_filter,
            knock_in_filter=knock_in_filter,
            profile=(cell.get("profile") or profile),
            profile_map=profile_map,
            start=start, end=end, progress=_prog)
        syms.append(sym)
        rec = {"underlying": sym, "etf_csv": str(cell["etf_csv"])}
        if cell.get("profile"):
            rec["profile"] = str(cell.get("profile"))
        cells_in.append(rec)

    # profile_map 里绑定、但本次未回放的标的（C208）：不应用、也不报错，
    # 但必须显式标出来（写进 payload + 矩阵读数提示），不静默忽略。
    pm_ignored = ({str(k).strip().upper(): str(v).strip()
                   for k, v in profile_map.items()
                   if str(k).strip().upper() not in set(syms)}
                  if isinstance(profile_map, dict) else {})
    # resolve_inputs 已算过一份（它知道本次回放的全集），合并进来不丢失
    pm_ignored = {**(profile_ignored or {}), **pm_ignored}

    params_by_sym = {}
    prof_by_sym = {}
    for sym in syms:
        # 逐格生效参数 = 共享层 + 该标的 profile 覆盖（apply_to 是唯一覆盖实现）
        base = PaperParams(**per_symbol[sym]["input"]["params"])
        prof = pp.profile_of(sym, base)
        prof_by_sym[sym] = prof
        eff = pp.apply_to(base, prof)
        d = {f.name: getattr(eff, f.name) for f in dc_fields(eff)}
        d.update({"profile": prof.name, "profile_label": prof.label,
                  "signal": prof.signal,
                  "accept_assignment": bool(prof.accept_assignment),
                  "exit_arm": prof.exit_arm or ""})
        params_by_sym[sym] = d
    rows = [_cell_row(sym, arm, per_symbol[sym]["arms"][arm], params_by_sym[sym])
            for sym in syms for arm in arm_list]
    params = PaperParams(**per_symbol[syms[0]]["input"]["params"])
    guards = list(MATRIX_GUARDS)
    # profile 可以固定 exit_arm —— 此时请求的臂与实走的臂不同，必须逐格标出来，不静默
    for cell in rows:
        prof = prof_by_sym[cell["underlying"]]
        cell["arm_effective"] = prof.exit_arm or cell["arm"]
        cell["rules"] = pp.rules_for_profile(cell["arm"], prof)
    mismatched = [c for c in rows if c["arm_effective"] != c["arm"]]
    if mismatched:
        pairs = "、".join(sorted({f"{c['underlying']} {c['arm']}→{c['arm_effective']}"
                                  for c in mismatched}))
        guards.append(f"profile 固定了 exit_arm：以下格请求的臂与实际不同（{pairs}），"
                      "读数时按实走臂看，不能当作该臂的对照。")
    if ARM_C in arm_list:
        guards.append(f"臂 C 固定持有 {int(params.hold_n_days or HOLD_N_DEFAULT)} 个交易日"
                      "（人工预注册值，非扫参；与 DTE 强平取较早者）")
    if pm_ignored:
        guards.append("profile_map 中以下标的本次未回放、未生效："
                      + "、".join(f"{k}={v}" for k, v in sorted(pm_ignored.items()))
                      + "（绑定已保存，不报错；只应用本次回放的标的）")
    sigs = {sym: json.dumps(params_by_sym[sym], sort_keys=True, ensure_ascii=False)
            for sym in syms}
    if len(set(sigs.values())) > 1:
        guards.append("各格参数不同（标的 profile 绑定不同）：逐格读数前先核对每行生效参数，"
                      "不能当作同一规则的对照。")
    basis_used = params_by_sym[syms[0]].get("dte_basis")
    if basis_used == "trading":
        guards.append("DTE 口径 = 交易日（按周一至周五近似、不含法定节假日）：与 QMT 的自然日口径"
                      "不同，不可与实盘数字直接对比。")
    else:
        guards.append(f"DTE 口径 = {basis_used}（自然日）：B1-A 的研究基准是交易日；"
                      "本次只作机制验收，不作 B1-A 口径结论。")
    return {
        "ok": True,
        "mode": "matrix",
        "created": _now_iso(),
        "input": {
            "symbols": syms,
            "cells": cells_in,
            "opt_dirs": per_symbol[syms[0]]["input"]["opt_dirs"],
            "contracts_csv": per_symbol[syms[0]]["input"]["contracts_csv"],
            "initial": per_symbol[syms[0]]["input"]["initial"],
            "arms": arms,
            "start": start or "",
            "end": end or "",
            "params": per_symbol[syms[0]]["input"]["params"],
            "params_by_symbol": params_by_sym,
            "profile_map": ({str(k).strip().upper(): str(v).strip()
                             for k, v in profile_map.items()
                             if str(k).strip().upper() in set(syms)}
                            if isinstance(profile_map, dict) else {}),
            "profile_ignored": pm_ignored,
        },
        "matrix": {"version": MATRIX_VERSION, "symbols": syms,
                   "arms": arm_list, "cells": rows},
        "per_symbol": per_symbol,
        "guards": guards,
        "markdown": _matrix_markdown(syms, per_symbol, rows, arm_list, params, initial,
                                     params_by_sym, guards),
    }


def resolve_inputs(body: dict, *, root: str | Path | None = None,
                   profile_map: dict | None = None) -> dict:
    """把页面提交的路径校验成 :func:`run_replay` 的 kwargs。

    只允许 ``data_root`` 之下的 CSV（页面下拉本来就只给这些），任何越界路径
    fail-closed 拒绝 —— 端点只读，但没必要给一个能读任意文件的入口。

    ``profile_map``：默认绑定表（页面传入持久化 config 里的 ``profile_map``）。
    请求体里的 ``profile_map`` 优先于它；两者都只接受本次回放的标的。
    """
    if not isinstance(body, dict):
        raise ValueError("请求体必须是对象")
    base = Path(root) if root else data_root()
    try:
        base_r = base.resolve(strict=True)
    except OSError:
        raise ValueError(f"数据根目录不存在：{base}（先上传 QMT 导出的 CSV）")

    def _under(p, what: str) -> Path:
        if not p:
            raise ValueError(f"缺少 {what}")
        pp = Path(str(p))
        if not pp.is_absolute():
            pp = base_r / pp
        try:
            rp = pp.resolve(strict=True)
        except OSError:
            raise ValueError(f"{what} 路径不存在：{pp}")
        if rp != base_r and base_r not in rp.parents:
            raise ValueError(f"{what} 必须位于数据根目录 {base_r} 之下（收到 {rp}）")
        return rp

    raw_cells = body.get("underlyings")
    is_matrix = raw_cells is not None and raw_cells != ""
    etf = None if is_matrix else _under(body.get("etf_csv"), "etf_csv")
    contracts = _under(body.get("contracts_csv"), "contracts_csv")
    opts = body.get("opt_dirs") or []
    if isinstance(opts, str):
        opts = [x for x in opts.split(",") if x.strip()]
    if not isinstance(opts, (list, tuple)) or not opts:
        raise ValueError("opt_dirs 不能为空（至少选一个期权批次）")
    shared = {
        "contracts_csv": str(contracts),
        "opt_dirs": [str(_under(x, "opt_dirs")) for x in opts],
        "initial": body.get("initial", DEFAULT_INITIAL),
        "arms": str(body.get("arms") or "both").strip().lower(),
    }
    for k in ("start", "end"):
        v = body.get(k)
        if v not in (None, ""):
            shared[k] = str(v)
    for k in ("tp", "force_dte", "min_dte", "max_dte"):
        v = body.get(k)
        if v not in (None, ""):
            try:
                shared[k] = float(v) if k == "tp" else int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} 必须是数字（收到 {v!r}）")
    v = body.get("min_premium_ratio")
    if v not in (None, ""):
        try:
            shared["min_premium_ratio"] = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"min_premium_ratio 必须是数字（收到 {v!r}）")
    v = body.get("state_filter")
    if v not in (None, ""):
        # 三态：留空 = 跟随 PaperParams 默认；"1"/"true"/"on" = 开；其余 = 关。
        # 字符串 "false" 经 bool() 会变 True，故必须显式白名单解析。
        if isinstance(v, str):
            shared["state_filter"] = v.strip().lower() in {"1", "true", "yes", "on"}
        else:
            shared["state_filter"] = bool(v)
    v = body.get("knock_in_filter")
    if v not in (None, ""):
        # 同上：字符串 "false" 不能被 bool() 当真值
        if isinstance(v, str):
            shared["knock_in_filter"] = v.strip().lower() in {"1", "true", "yes", "on"}
        else:
            shared["knock_in_filter"] = bool(v)
    db = body.get("dte_basis")
    if db not in (None, ""):
        db = str(db).strip().lower()
        if db not in DTE_BASES:
            raise ValueError(
                f"dte_basis 只能是 {' / '.join(DTE_BASES)}（收到 {db!r}）")
        shared["dte_basis"] = db
    pf = body.get("profile")
    if pf not in (None, ""):
        # 未知名 / 非法 profile 在入口 fail-closed（列出可选值），不静默回退默认
        shared["profile"] = pp.resolve(str(pf).strip()).name if str(pf).strip() != "default" else ""

    # 标的 ↔ profile 绑定：请求体显式给的优先，其次用调用方传入的默认表
    # （页面 → 持久化 config）。绑定表是全场一份的配置，单标回放 / 矩阵只应用
    # 本次回放的标的（C208）—— 未回放的标的不是错误，写进 payload 并打一行
    # stderr，避免「以为在跑 cd13、实际在跑默认」这种静默。
    # 仍 fail-closed 的只有两处：键不是 510050.SH 这种形态（拼错）、profile 未登记。
    _pm_src = body.get("profile_map")
    if _pm_src in (None, ""):
        _pm_src = profile_map
    _pmap: dict[str, str] = {}
    if _pm_src not in (None, ""):
        if not isinstance(_pm_src, dict):
            raise ValueError(
                f"profile_map 必须是 {{标的: profile 名}} 字典（收到 {type(_pm_src).__name__}）")
        for _k, _v in _pm_src.items():
            _ks, _vs = str(_k).strip().upper(), str(_v).strip()
            if not _ks or not _vs or _vs == "default":
                continue
            if not re.match(r"^\d{6}\.[A-Z]{2}$", _ks):
                raise ValueError(f"profile_map 的键应为 510050.SH 形式（收到 {_ks!r}）")
            _pmap[_ks] = pp.resolve(_vs).name

    def _bind(known) -> None:
        if not _pmap:
            return
        known_set = {str(k).strip().upper() for k in known}
        used = {k: v for k, v in _pmap.items() if k in known_set}
        ignored = {k: v for k, v in _pmap.items() if k not in known_set}
        if used:
            shared["profile_map"] = used
        if ignored:
            shared["profile_ignored"] = ignored
            print(f"[replay] profile_map 未回放的标的已忽略：{sorted(ignored)}",
                  file=sys.stderr, flush=True)

    if is_matrix:
        # 矩阵模式：underlyings = [{symbol, etf_csv}, ...]（也可传 {symbol: etf_csv}）
        if isinstance(raw_cells, dict):
            pairs = [{"symbol": k, "etf_csv": v} for k, v in raw_cells.items()]
        elif isinstance(raw_cells, (list, tuple)):
            pairs = list(raw_cells)
        else:
            raise ValueError("underlyings 必须是 [{symbol, etf_csv}] 列表")
        if not pairs:
            raise ValueError("underlyings 不能为空（至少选一个标的）")
        if len(pairs) > MAX_MATRIX_SYMBOLS:
            raise ValueError(f"一次矩阵最多 {MAX_MATRIX_SYMBOLS} 个标的（收到 {len(pairs)}）")
        cells, syms = [], []
        for item in pairs:
            if not isinstance(item, dict):
                raise ValueError(f"underlyings 的每一项必须是 {{symbol, etf_csv}}（收到 {item!r}）")
            sym = str(item.get("symbol") or item.get("underlying") or "").strip().upper()
            if not re.match(r"^\d{6}\.[A-Z]{2}$", sym):
                raise ValueError(f"标的格式应为 510050.SH（收到 {sym!r}）")
            if sym in syms:
                raise ValueError(f"标的重复：{sym}（同一标的只跑一次，避免重复计数）")
            rec = {"underlying": sym,
                   "etf_csv": str(_under(item.get("etf_csv"), f"etf_csv（{sym}）"))}
            if item.get("profile"):
                rec["profile"] = str(item.get("profile"))
            cells.append(rec)
            syms.append(sym)
        if len(cells) == 1:
            # 只选了一个标的 = 旧单标的回放（行为与页面上线前一致；矩阵只用于 ≥2 格）
            only = cells[0]
            _bind([only["underlying"]])
            out = {"etf_csv": only["etf_csv"], "underlying": only["underlying"]}
            out.update(shared)
            if only.get("profile"):
                out["profile"] = only["profile"]
            return out
        _bind(syms)
        shared["cells"] = cells
        return shared

    out = {
        "etf_csv": str(etf),
        "underlying": str(body.get("underlying") or DEFAULT_UNDERLYING).strip().upper(),
    }
    if not re.match(r"^\d{6}\.[A-Z]{2}$", out["underlying"]):
        raise ValueError(f"标的格式应为 510050.SH（收到 {out['underlying']!r}）")
    _bind([out["underlying"]])
    out.update(shared)
    return out


# ── 结果落盘（保留最近 KEEP_RESULTS 份） ──────────────────


def save_result(payload: dict) -> str:
    rid = payload.get("run_id") or (
        "rp-" + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4])
    payload["run_id"] = rid
    _atomic_write_json(results_dir() / f"{rid}.json", payload)
    _prune_results()
    return rid


def _prune_results() -> None:
    files = sorted(results_dir().glob("rp-*.json"))
    extra = len(files) - KEEP_RESULTS
    if extra <= 0:
        return
    removed = []
    for p in files[:extra]:
        try:
            os.unlink(p)
            removed.append(p.name)
        except OSError as e:
            print(f"{LOG_PREFIX} 清理旧结果失败 {p.name}: {e}", file=sys.stderr, flush=True)
    if removed:
        print(f"{LOG_PREFIX} 已自动清理 {len(removed)} 份旧回放结果（保留最近 {KEEP_RESULTS} 份）",
              file=sys.stderr, flush=True)


def list_results() -> list[dict]:
    out = []
    for p in sorted(results_dir().glob("rp-*.json"), reverse=True):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            w = d.get("data_window") or {}
            arms = d.get("arms") or {}
            mx = d.get("matrix") or {}
            syms = mx.get("symbols") or []
            out.append({
                "run_id": d.get("run_id") or p.stem,
                "created": d.get("created") or "",
                "mode": d.get("mode") or "single",
                "symbols": syms,
                "cells": len(mx.get("cells") or []),
                "underlying": ((d.get("input") or {}).get("underlying")
                               or ("、".join(syms) if syms else None)),
                "window": f"{w.get('overlap_first', '')} ~ {w.get('overlap_last', '')}",
                "arms": {k: {"equity": v.get("equity"), "return_pct": v.get("return_pct"),
                             "closes": v.get("closes")} for k, v in arms.items()},
            })
        except Exception as e:  # noqa: BLE001 — 单个文件坏了不拖垮列表
            out.append({"run_id": p.stem, "error": f"{type(e).__name__}: {e}"})
    return out


def load_result(run_id: str) -> dict:
    rid = str(run_id or "")
    if not re.match(r"^rp-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$", rid):
        raise ValueError(f"run_id 非法（{rid!r}）")
    p = results_dir() / f"{rid}.json"
    if not p.exists():
        raise ValueError(f"找不到回放结果 {rid}")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


# ── 后台任务（页面「开始回放」） ─────────────────────────

_JOB_LOCK = threading.Lock()
_JOB: dict = {"running": False, "stage": "idle"}


def job_state() -> dict:
    with _JOB_LOCK:
        j = dict(_JOB)
    j["results"] = list_results()[:KEEP_RESULTS]
    return j


def start_job(**kw) -> dict:
    """启动后台回放线程；同一时刻只允许一个（重复点击 fail-closed 报错）。"""
    with _JOB_LOCK:
        if _JOB.get("running"):
            raise ValueError(f"已有回放在跑（{_JOB.get('run_id') or 'queued'}），请等它结束")
        _JOB.clear()
        _JOB.update({"running": True, "stage": "queued", "started": _now_iso(),
                     "started_mono": time.monotonic(), "done": 0, "total": 0,
                     "arm": "", "error": "", "run_id": "", "elapsed_s": 0.0,
                     "cell_index": 0, "cell_total": 0})
    t = threading.Thread(target=_run_job, kwargs=kw, daemon=True,
                         name="ashare-replay")
    t.start()
    return job_state()


def _job_summary(payload: dict) -> dict:
    """作业摘要：矩阵按（标的·臂）逐格列，单标的按臂列 —— 均不跨格汇总。"""
    if payload.get("mode") == "matrix":
        return {f"{c['underlying']}·{c['arm']}": {
            "equity": c["equity"], "return_pct": c["return_pct"],
            "closes": c["closes"], "wins": c["wins"]}
            for c in ((payload.get("matrix") or {}).get("cells") or [])}
    return {k: {"equity": v["equity"], "return_pct": v["return_pct"],
                "closes": v["closes"], "wins": v["wins"]}
            for k, v in (payload.get("arms") or {}).items()}


def _run_job(**kw) -> None:
    def _progress(ev: dict):
        with _JOB_LOCK:
            _JOB.update({"stage": ev.get("stage") or _JOB.get("stage"),
                         "done": int(ev.get("done") or 0),
                         "total": int(ev.get("total") or 0),
                         "arm": ev.get("arm") or "",
                         "cell_index": int(ev.get("cell_index") or 0),
                         "cell_total": int(ev.get("cell_total") or 0),
                         "elapsed_s": round(time.monotonic() - _JOB.get("started_mono", 0), 1)})

    started = time.monotonic()
    try:
        if kw.get("cells"):
            payload = run_matrix(progress=_progress, **kw)
        else:
            payload = run_replay(progress=_progress, **kw)
        rid = save_result(payload)
        with _JOB_LOCK:
            _JOB.update({"running": False, "stage": "done", "run_id": rid,
                         "elapsed_s": round(time.monotonic() - started, 1),
                         "mode": payload.get("mode") or "single",
                         "cells": len((payload.get("matrix") or {}).get("cells") or []),
                         "summary": _job_summary(payload)})
        print(f"{LOG_PREFIX} 回放完成 {rid}（{_JOB['elapsed_s']}s）", file=sys.stderr, flush=True)
    except Exception as e:  # noqa: BLE001 — 失败必须可见，不静默
        with _JOB_LOCK:
            _JOB.update({"running": False, "stage": "error",
                         "error": f"{type(e).__name__}: {e}",
                         "elapsed_s": round(time.monotonic() - started, 1)})
        print(f"{LOG_PREFIX} 回放失败: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


# ── CLI（薄封装：所有计算在模块内，脚本只解析参数） ──────


def _cli_progress(ev: dict) -> None:
    if ev.get("stage") == "replay" and ev.get("done"):
        print(f"[replay] {ev.get('arm')} {ev['done']}/{ev['total']}",
              file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A 股 ETF 期权模拟账本历史回放")
    ap.add_argument("--etf-csv", required=True)
    ap.add_argument("--opt-dir", default="", help="期权分片目录（可多次给，或改用 --opt-dirs）")
    ap.add_argument("--opt-dirs", default="", help="逗号分隔的多批目录（基线 + 增量）")
    ap.add_argument("--contracts", required=True)
    ap.add_argument("--underlying", default=DEFAULT_UNDERLYING)
    ap.add_argument("--initial", type=float, default=DEFAULT_INITIAL)
    ap.add_argument("--tp", type=float, default=None)
    ap.add_argument("--force-dte", type=int, default=None)
    ap.add_argument("--min-dte", type=int, default=None)
    ap.add_argument("--max-dte", type=int, default=None)
    ap.add_argument("--dte-basis", choices=list(DTE_BASES), default=None,
                    help="DTE 口径：calendar（默认，自然日）/ trading（工作日近似）")
    ap.add_argument("--prem", type=float, default=None,
                    help="G2 最小权利金倍数（净权利金 ÷ 往返成本）；0/留空 = 关")
    ap.add_argument("--state-filter", action="store_true",
                    help="P3 状态过滤：ADX14 三态里 U（趋势上行）禁开新仓；不带则关")
    ap.add_argument("--knock-in", action="store_true",
                    help="B2 敲入门（C203）：ETF 1m low 跌破最早未平批次行权价 → 本浪停新仓；不带则关")
    ap.add_argument("--profile", default="",
                    help="标的 profile 名（留空 = 默认；可选：" +
                         " / ".join(pp.PROFILES) + "）")
    ap.add_argument("--profiles", default="",
                    help="按标的绑定 profile，如 510050.SH=rent_low_vol,588000.SH=high_vol_cd13"
                         "（与页面「标的 profile 绑定」同语义）")
    ap.add_argument("--start", default="", help="YYYY-MM-DD（含）")
    ap.add_argument("--end", default="", help="YYYY-MM-DD（含）")
    ap.add_argument("--out", default="", help="写 markdown 到该路径（默认打印）")
    ap.add_argument("--arm", choices=list(ARMS_ALL), default="a",
                    help="出场臂：a / b / c / both / abc")
    a = ap.parse_args(argv)

    dirs = [d for d in (a.opt_dirs or "").split(",") if d.strip()] or [a.opt_dir]
    pmap: dict[str, str] = {}
    for item in (a.profiles or "").split(","):
        if not item.strip():
            continue
        if "=" not in item:
            print(f"[replay] --profiles 每项应为 标的=profile（收到 {item!r}）", file=sys.stderr)
            return 2
        k, v = item.split("=", 1)
        pmap[k.strip().upper()] = v.strip()
    _other = sorted(k for k in pmap if k != a.underlying.strip().upper())
    if _other:
        print(f"[replay] profile_map 未回放的标的已忽略：{_other}"
              f"（只应用 {a.underlying.strip().upper()}）", file=sys.stderr)
    try:
        payload = run_replay(
            etf_csv=a.etf_csv, opt_dirs=dirs, contracts_csv=a.contracts,
            underlying=a.underlying, initial=a.initial, arms=a.arm,
            tp=a.tp, force_dte=a.force_dte, min_dte=a.min_dte, max_dte=a.max_dte,
            dte_basis=a.dte_basis,
            min_premium_ratio=a.prem,
            state_filter=True if a.state_filter else None,
            knock_in_filter=True if a.knock_in else None,
            profile=a.profile or None,
            profile_map=pmap or None,
            start=a.start or None, end=a.end or None,
            progress=_cli_progress)
    except ValueError as e:
        print(f"[replay] {e}", file=sys.stderr)
        return 2
    w = payload["data_window"]
    print(f"[replay] ETF bars={w['etf_bars']} 期权 {w['opt_first']}~{w['opt_last']} "
          f"({w['opt_codes']} put)", file=sys.stderr)
    md = payload["markdown"]
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"[replay] 已写入 {a.out}", file=sys.stderr)
    else:
        print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ARMS_ALL", "DEFAULT_INITIAL", "DEFAULT_UNDERLYING", "KEEP_RESULTS",
    "data_root", "job_state", "list_datasets", "list_results", "load_contracts",
    "load_etf", "load_option_closes", "load_result", "main", "paper_dir",
    "resolve_inputs", "results_dir", "run", "run_matrix", "run_replay", "save_result",
    "start_job",
]
