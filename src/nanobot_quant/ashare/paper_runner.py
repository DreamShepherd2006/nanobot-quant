"""A 股模拟账本 runner（纸上交易，PR 2/5）。

只读行情 + 本地账本：**不连券商、不下单、不读 QMT 持仓**。数字与实盘物理隔开，
页面一律标注「模拟账本（不接券商）」，不得当实盘验收证据。

与 :mod:`nanobot_quant.ashare.tape`（盘口采集器）同构：``LiveRunnerBase`` 子类，
独立参数文件 + ``sync()`` 幂等启停 + append-only 事件文件。**默认关**。

一轮 = 一根 1m bar 的心跳：

1. 非交易时段直接跳过（零请求）
2. 每个标的拉 1m → 按交易日切分算 setup（复用 ``td_panel``，与 QMT 策略同源）
3. mark 更新（tape 盘口 mid 优先，取不到保留上次价）
4. 出场：到期结算 → 止盈 / DTE 强平（盘口 ask 优先，缺则用 mark 并标注）
5. 入场：低9 首穿 → 同浪门 → 额度门 → ``pick_put`` → ``sell_open``

两条口径（用户 2026-11-25 拍板）：

* 资金按 **100% 全损担保**（strike × 面值 × 张数）占用，不按平台 7–12% 保证金 ——
  否则资金效率虚高，模拟结果失去参考价值。
* 成交价 **盘口优先、bar 近似兜底**：有真实 bid/ask 就不该再叠一层 tick。

两臂对照（PR 3/5）
------------------
同一份行情、同一套入场与选档，用两套出场各记一本账：

* 臂 A（默认）= 权利金回落 50% 买回 / DTE 强平（QMT v5_6 基线）；
* 臂 B（``second_arm=true`` 才跑）= TD 高9 **且浮盈** 才买回 / DTE 强平（D 方案）。

两臂持仓会分叉（A 靠 50% 止盈、B 靠高9 早退 ⇒ B 持有更短、额度门更少拦它），
这正是策略层对照的意义，而不是只比一个「平仓函数」。**开关默认关**（新增选项一律默认关闭）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import fields as dc_fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nanobot_quant import credential_registry as creg
from nanobot_quant.ashare import contracts as ac
from nanobot_quant.ashare import modelb_forward as mf
from nanobot_quant.ashare import option_chain as oc
from nanobot_quant.ashare import paper_ledger as pl
from nanobot_quant.ashare import paper_profiles as pp
from nanobot_quant.ashare import knock_in as ki
from nanobot_quant.ashare import paper_strategy as ps
from nanobot_quant.ashare import tape
from nanobot_quant.ashare import td_panel as tp
from nanobot_quant.live_runner_base import LiveRunnerBase

CN = timezone(timedelta(hours=8))

DIR_NAME = "ashare_paper"
CFG_NAME = "config.json"
STATE_NAME = "state.json"

LOG_PREFIX = "[ASHARE-PAPER]"
DEFAULT_INTERVAL_S = 60
INTERVAL_RANGE = (30, 1800)
DEFAULT_SYMBOLS = ["510050.SH"]        # 收租基本盘；其余池内标的由页面「账本标的」勾选（588000 需绑 high_vol_cd13）
DEFAULT_INITIAL_CASH = 500_000.0
BARS = 640                             # 腾讯单次上限
ENTRY_COUNT = 9                        # 低9（买 setup 首穿）
CD_ENTRY_COUNT = 13                    # 买 countdown 完成（cd13 通路，588000 用）
FILLS_KEEP = 200                       # 页面/状态里带最近 N 条成交
SESSION_END_MIN = 15 * 60 + 1          # 15:01 之后当日收盘价才确定

PARAM_FIELDS = tuple(f.name for f in dc_fields(ps.PaperParams))


# ── 路径 ──────────────────────────────────────────────────

def paper_dir() -> Path:
    return Path(creg._get_storage_dir()) / DIR_NAME


def _cfg_path() -> Path:
    return paper_dir() / CFG_NAME


def _state_path() -> Path:
    return paper_dir() / STATE_NAME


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


# ── 配置 ──────────────────────────────────────────────────

def default_params() -> dict:
    return {f.name: getattr(ps.PaperParams(), f.name) for f in dc_fields(ps.PaperParams)}


def default_config() -> dict:
    return {
        "enabled": False,
        "interval_s": DEFAULT_INTERVAL_S,
        "symbols": list(DEFAULT_SYMBOLS),
        "initial_cash": DEFAULT_INITIAL_CASH,
        "second_arm": False,      # 臂 B（D 方案）—— 新增选项默认关
        "params": default_params(),
    }


def _pool_codes() -> list[str]:
    return [code for code, _ in tape.POOL_UNDERLYINGS]


def _profile_ignored(cfg: dict) -> list[dict]:
    """已保存、但当前标的池未勾选的 profile 绑定（按标的名排序）。

    C209：绑定表是全场一份的配置，读取时**不能**按当前标的池裁剪 ——
    ``save_config`` 会把规范化结果写回磁盘，裁剪就等于「暂时停用某标的 →
    保存 → 永久丢绑定」。未勾选的绑定只是本次不生效，页面用这份列表显式标出。
    """
    params = cfg.get("params") if isinstance(cfg.get("params"), dict) else {}
    pmap = params.get("profile_map") if isinstance(params.get("profile_map"), dict) else {}
    syms = {str(s).strip().upper() for s in (cfg.get("symbols") or [])}
    return [{"symbol": str(k).strip().upper(), "profile": str(v).strip()}
            for k, v in sorted(pmap.items())
            if str(k).strip().upper() not in syms]


# 费用口径一次性迁移的进程内去重（避免并发请求重复写盘 + 重复打日志）。
_MIGRATE_LOCK = threading.Lock()
_MIGRATED: set[str] = set()


def _normalize(cfg: dict | None) -> dict:
    """校验 + 夹取。非法值 fail-closed 报错（不静默回默认）。"""
    base = default_config()
    cfg = cfg if isinstance(cfg, dict) else {}

    out = dict(base)
    out["enabled"] = bool(cfg.get("enabled", base["enabled"]))

    lo, hi = INTERVAL_RANGE
    try:
        iv = int(cfg.get("interval_s") or DEFAULT_INTERVAL_S)
    except (TypeError, ValueError):
        raise ValueError(f"采样间隔必须是整数（{cfg.get('interval_s')!r}）")
    out["interval_s"] = max(lo, min(hi, iv))

    pool = _pool_codes()
    syms = cfg.get("symbols")
    if syms is None:
        syms = base["symbols"]
    if isinstance(syms, str):
        syms = [syms]
    if not isinstance(syms, (list, tuple)) or not syms:
        raise ValueError("标的池不能为空")
    cleaned: list[str] = []
    for s in syms:
        code = str(s).strip().upper()
        if code and code not in cleaned:
            cleaned.append(code)
    bad = [c for c in cleaned if c not in pool]
    if bad:
        raise ValueError(f"标的池含不支持的标的 {bad}，可选：{pool}")
    out["symbols"] = cleaned

    try:
        cash = float(cfg.get("initial_cash") or DEFAULT_INITIAL_CASH)
    except (TypeError, ValueError):
        raise ValueError(f"初始资金必须是数字（{cfg.get('initial_cash')!r}）")
    if cash <= 0:
        raise ValueError("初始资金必须为正")
    out["initial_cash"] = cash

    raw_second = cfg.get("second_arm", base["second_arm"])
    if isinstance(raw_second, str):
        raw_second = raw_second.strip().lower() in {"1", "true", "yes", "on"}
    out["second_arm"] = bool(raw_second)

    raw_params = cfg.get("params") if isinstance(cfg.get("params"), dict) else {}
    # 费用口径单一来源：fee_open / fee_close 一律由 fee_basis 派生，绝不沿用 config
    # 里的裸费用数值。旧 config（P1 之前写入、无 fee_basis 键）里的 fee_open=1.20 属
    # 历史假设值，读取时忽略并用实测基准重算 —— 否则它会一直顶掉新默认值，让候选表
    # 与实时账本按 1.20 记账（2026-11-30 线上实测：回放 0.00 / 候选表 1.20 两套口径）。
    overrides = {k: v for k, v in raw_params.items()
                 if k in PARAM_FIELDS and k not in ("fee_open", "fee_close")}
    merged = {**default_params(), **overrides}
    try:
        basis = str(merged.get("fee_basis") or pl.FEE_BASIS_MEASURED)
        fee_open, fee_close = pl.fees_for_basis(basis)
    except ValueError as e:
        raise ValueError(f"费用基准非法: {e}")
    merged["fee_basis"] = basis
    merged["fee_open"] = fee_open
    merged["fee_close"] = fee_close
    # 标的一 profile 绑定：只能引用**支持池**内的标的 + 已登记的 profile。
    # 校验基准是支持池而不是当前勾选的标的（C209）：save_config 会把规范化结果
    # 写回磁盘，按当前标的裁剪会让「暂时停用某标的 → 保存」永久丢掉它的绑定。
    # 未勾选的标的只是本次不生效（state() 里以 profile_ignored 标出，不静默）。
    pmap = merged.get("profile_map") or {}
    if not isinstance(pmap, dict):
        raise ValueError("profile_map 必须是 {标的: profile 名} 字典")
    pmap = {str(k).strip().upper(): str(v).strip() for k, v in pmap.items() if str(k).strip()}
    unknown_sym = [k for k in pmap if k not in pool]
    if unknown_sym:
        raise ValueError(
            f"profile_map 含不支持的标的 {unknown_sym}（可选：{pool}）")
    for _sym, _name in pmap.items():
        try:
            pp.resolve(_name)
        except ValueError as e:
            raise ValueError(f"profile_map[{_sym}] 非法：{e}")
    merged["profile_map"] = pmap
    try:
        params = ps.PaperParams(**merged)
    except TypeError as e:      # noqa: BLE001
        raise ValueError(f"规则参数非法: {e}")
    if int(params.hold_n_days or 0) > 0:
        # 实时账本按 1m bar 推进、没有「第 N 个交易日」的日历上下文；硬接会
        # 在首轮出场判定抛 ValueError 把循环打挂。宁可保存时 fail-closed。
        raise ValueError(
            "实时账本暂不支持 hold_n_days（需逐日交易日计数，目前只在"
            "历史回放 / 前向记录器侧生效）；请保持 0")
    out["params"] = {f.name: getattr(params, f.name) for f in dc_fields(ps.PaperParams)}
    return out


def _migrate_fee_basis_once(path: Path, raw: dict, cfg: dict) -> None:
    """旧 config（P1 之前、无 ``fee_basis``）一次性落盘迁移。

    只在 ``_normalize`` 的内存结果上修正是不够的 —— 文件里永远没有
    ``fee_basis``，每次页面轮询 / 每轮回放都会重判一次、重打一行日志
    （2026-11-30 线上实测：同一条「费用口径迁移」日志按请求持续刷屏）。
    这里把规范化结果写回文件，之后读到自带 ``fee_basis`` 的配置就不再触发。
    """
    raw_params = raw.get("params") if isinstance(raw, dict) else None
    if not isinstance(raw_params, dict) or "fee_basis" in raw_params:
        return
    key = str(path)
    with _MIGRATE_LOCK:
        if key in _MIGRATED:
            return
        _MIGRATED.add(key)
    prm = cfg.get("params") or {}
    try:
        _atomic_write_json(path, cfg)
    except Exception as e:      # noqa: BLE001 — 写失败保留内存修正，不阻塞页面
        print(f"{LOG_PREFIX} 费用口径迁移写回失败（保留内存修正）: "
              f"{type(e).__name__}: {e}", flush=True)
        return
    print(f"{LOG_PREFIX} 费用口径迁移：config 无 fee_basis，忽略历史裸费用值"
          f"（fee_open={raw_params.get('fee_open')}, "
          f"fee_close={raw_params.get('fee_close')}）→ {prm.get('fee_basis')}"
          f"（{prm.get('fee_open')}/{prm.get('fee_close')}），已写回", flush=True)


def load_config() -> dict:
    p = _cfg_path()
    if not p.exists():
        return default_config()
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        cfg = _normalize(raw)
    except Exception as e:      # noqa: BLE001 — 文件损坏不拖垮页面，回默认并留痕
        print(f"{LOG_PREFIX} 配置读取失败，回默认: {type(e).__name__}: {e}", flush=True)
        return default_config()
    _migrate_fee_basis_once(p, raw, cfg)
    return cfg


def save_config(**kw) -> dict:
    cur = load_config()
    # params 走深合并：调用方（页面 / API）只传改动项时必须保留其它规则参数，
    # 否则「只改 min_premium_ratio」会把你此前调过的 min_dte 等一并顶回默认值。
    incoming = kw.pop("profiles_text", None)
    if incoming is not None:
        # 标的一 profile 绑定是文本录入的单一入口（页面/API 都走这里），
        # 未知名 / 格式错 fail-closed，不静默忽略。
        kw["params"] = {**(kw.get("params") or {}),
                        "profile_map": pp.parse_map(incoming)}
    incoming = kw.get("params")
    if isinstance(incoming, dict):
        kw["params"] = {**(cur.get("params") or {}), **incoming}
    cfg = _normalize({**cur, **{k: v for k, v in kw.items() if v is not None}})
    _atomic_write_json(_cfg_path(), cfg)
    return cfg


# ── 账本状态（跨重启恢复） ────────────────────────────────

def _new_state(initial_cash: float) -> dict:
    """v2：顶层 ``ledger``/``meta`` 即臂 A，臂 B 惰性创建（首次启用时）。"""
    led = pl.PaperLedger(initial_cash=float(initial_cash))
    return {
        "version": 2,
        "created": _now_ts(),
        "updated": None,
        "ledger": led.to_state(),
        "meta": {"last_bar": {}, "wave_open": {}, "rounds": 0, "last_round": None},
    }


def load_state() -> dict:
    p = _state_path()
    if not p.exists():
        return _new_state(load_config()["initial_cash"])
    try:
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError("state 不是对象")
    except Exception as e:      # noqa: BLE001
        raise RuntimeError(f"模拟账本状态读取失败（{p}）: {type(e).__name__}: {e}")
    st.setdefault("ledger", pl.PaperLedger().to_state())
    st.setdefault("meta", {})
    meta = st["meta"]
    meta.setdefault("last_bar", {})
    meta.setdefault("wave_open", {})
    meta.setdefault("rounds", 0)
    return st


def save_state(state: dict) -> None:
    state["updated"] = _now_ts()
    _atomic_write_json(_state_path(), state)


def reset_state(initial_cash: float | None = None) -> dict:
    cfg = load_config()
    st = _new_state(float(initial_cash if initial_cash is not None else cfg["initial_cash"]))
    save_state(st)
    return st


def ledger_of(state: dict) -> pl.PaperLedger:
    return pl.PaperLedger.from_state(state.get("ledger"))


def sync_ledger_fees(led: pl.PaperLedger, params, log: bool = True) -> bool:
    """把账本费用口径对齐到参数（单一来源 = ``params.fee_basis``）。

    规则（durable）：**同一本账内不得混口径** ——

    * 账本还没产生过成交（``fills`` 为空）且口径与参数不一致（含旧状态里残留的
      ``fee_open=1.20``）⇒ 直接采用参数口径（旧值只是历史假设，没有成交按它记过账）；
    * 已经记过成交 ⇒ 保持账本自身口径（历史成交按旧费算过，回改会让合计/现金对不上），
      只留一行 DIAG 说明「账本口径 ≠ 参数口径」，由报表并列展示。

    返回是否改写了账本口径。
    """
    try:
        want_open = float(getattr(params, "fee_open"))
        want_close = float(getattr(params, "fee_close"))
        want_basis = str(getattr(params, "fee_basis"))
    except (AttributeError, TypeError, ValueError):
        return False
    same = (abs(float(led.fee_open) - want_open) < 1e-9
            and abs(float(led.fee_close) - want_close) < 1e-9
            and str(led.fee_basis) == want_basis)
    if same:
        return False
    if not led.fills:
        led.fee_open, led.fee_close, led.fee_basis = want_open, want_close, want_basis
        if log:
            print(f"{LOG_PREFIX} 费用口径对齐（账本无成交）：{want_basis} "
                  f"fee_open={want_open} fee_close={want_close}", flush=True)
        return True
    if log:
        print(f"{LOG_PREFIX} 账本费用口径与参数不同（已有 {len(led.fills)} 笔成交，"
              f"保持账本口径）: 账本 {led.fee_basis} {led.fee_open}/{led.fee_close}"
              f" ≠ 参数 {want_basis} {want_open}/{want_close}", flush=True)
    return False


def _ensure_arm(st: dict, arm: str) -> tuple[dict, dict]:
    """取某臂的 ``(ledger_state, meta)``；臂 B 首次启用时按当前初始资金惰性创建。

    臂 A 落顶层（向后兼容 PR 1/2 的 state 格式），臂 B 落 ``st["arm_b"]``。
    """
    if arm == ps.ARM_A:
        st.setdefault("ledger", pl.PaperLedger().to_state())
        meta = st.setdefault("meta", {})
        meta.setdefault("last_bar", {})
        meta.setdefault("wave_open", {})
        meta.setdefault("rounds", 0)
        return st["ledger"], meta

    b = st.get("arm_b")
    if not isinstance(b, dict):
        b = st["arm_b"] = {}
    if not isinstance(b.get("ledger"), dict):
        b["ledger"] = pl.PaperLedger(
            initial_cash=float(load_config()["initial_cash"])).to_state()
    meta = b.get("meta")
    if not isinstance(meta, dict):
        meta = b["meta"] = {}
    meta.setdefault("last_bar", {})
    meta.setdefault("wave_open", {})
    meta.setdefault("rounds", 0)
    return b["ledger"], meta


def _store_arm(st: dict, arm: str, led: pl.PaperLedger, meta: dict) -> None:
    if arm == ps.ARM_A:
        st["ledger"] = led.to_state()
        st["meta"] = meta
        return
    b = st.setdefault("arm_b", {})
    b["ledger"] = led.to_state()
    b["meta"] = meta


def _arm_view(st: dict, arm: str, cfg: dict) -> pl.PaperLedger:
    """只读视角（**不写回** state）；臂 B 未创建时给一个空账本。"""
    try:
        led = None
        if arm == ps.ARM_A:
            led = pl.PaperLedger.from_state(st.get("ledger"))
        else:
            b = st.get("arm_b") if isinstance(st.get("arm_b"), dict) else {}
            if isinstance(b.get("ledger"), dict):
                led = pl.PaperLedger.from_state(b.get("ledger"))
        if led is not None:
            # 展示视角也要用同一套费用口径（否则页面显示 1.20、实际按 0.00 记账，
            # 又是一次「展示与执行两套」）；页面轮询频繁，这里不刷日志。
            try:
                sync_ledger_fees(led, ps.PaperParams(**cfg["params"]), log=False)
            except (KeyError, TypeError, ValueError):
                pass
            return led
    except Exception:      # noqa: BLE001 — 状态坏了页面也要能打开
        pass
    return pl.PaperLedger(initial_cash=float(cfg.get("initial_cash") or DEFAULT_INITIAL_CASH))


# ── 小工具 ────────────────────────────────────────────────

def open_shorts_by_arm() -> dict[str, list[dict]]:
    """两臂当前的 open 义务仓（给期权链工作台判额度用）。读盘失败返回空 —— 页面不能因为账本坏了就打不开。"""
    try:
        cfg = load_config()
        st = load_state()
    except Exception:      # noqa: BLE001
        return {ps.ARM_A: [], ps.ARM_B: []}
    out: dict[str, list[dict]] = {}
    for arm in (ps.ARM_A, ps.ARM_B):
        if arm == ps.ARM_B and not cfg.get("second_arm"):
            out[arm] = []
            continue
        try:
            view = _arm_view(st, arm, cfg)
            out[arm] = [s.to_dict() for s in (view.shorts or {}).values()]
        except Exception:  # noqa: BLE001
            out[arm] = []
    return out

def _now_ts(now: datetime | None = None) -> str:
    """UTC 时间戳（带 Z，C201）——状态里的 created/updated/last_round 一律 UTC。

    旧版按北京时间 naive 落盘、显示侧又没标时区，会被误读成 UTC；
    现统一 UTC + 显式 Z，展示层按 UTC 显示（旧值无 Z 的按 CST 兼容换算）。
    """
    return (now or datetime.now(CN)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expiry_date(expiry: str) -> date | None:
    try:
        s = str(expiry or "")
        return date(int(s[0:4]), int(s[4:6]), int(s[6:8])) if len(s) == 8 else None
    except (TypeError, ValueError):
        return None


def _mid(q: dict) -> float:
    bid = float(q.get("bid") or 0.0)
    ask = float(q.get("ask") or 0.0)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return bid or ask or float(q.get("last") or 0.0)


def _progress(df) -> dict:
    """当根 TD 计数读数 —— 仅供页面显示「买9 4/9」进度，不参与判定。"""
    out = {"setup": 0, "cd": 0}
    try:
        if df is None or not len(df):
            return out
        if "buy_setup_count" in df.columns:
            out["setup"] = int(df["buy_setup_count"].iloc[-1])
        if "buy_countdown_count" in df.columns:
            out["cd"] = int(df["buy_countdown_count"].iloc[-1])
    except Exception:       # noqa: BLE001 — 展示字段坏了不影响入场
        pass
    return out


def _entry_need(prof) -> int:
    """该 profile 的入场阈值（页面「N/9」或「N/13」用）。"""
    return CD_ENTRY_COUNT if getattr(prof, "signal", "buy9") == "cd13" else ENTRY_COUNT


def _quotes(codes: list[str]) -> dict[str, dict]:
    """批量取盘口（失败返回空 dict —— 行情失败不该让整轮崩掉）。"""
    codes = [c for c in dict.fromkeys(codes) if c]
    if not codes:
        return {}
    try:
        rows, _ = tape.fetch_quotes(codes)
    except Exception as e:      # noqa: BLE001
        print(f"{LOG_PREFIX} 盘口获取失败: {type(e).__name__}: {e}", flush=True)
        return {}
    return {str(r.get("code")): r for r in rows or [] if r.get("code")}


def _cached_quotes(cache: dict[str, dict], codes: list[str]) -> dict[str, dict]:
    """一轮内同一 code 的盘口只取一次（两臂共用，避免请求翻倍）。

    取不到的 code 也占位空 dict —— 否则第二臂会为同一批 code 再扫一遍网络。
    """
    want = [c for c in dict.fromkeys(codes) if c]
    miss = [c for c in want if c not in cache]
    if miss:
        cache.update(_quotes(miss))
        for c in miss:
            cache.setdefault(c, {})
    return {c: cache.get(c) or {} for c in want}


# ── runner ────────────────────────────────────────────────

class PaperRunner(LiveRunnerBase):
    """模拟账本循环（纸上交易）。默认关，开关只在页面手动打开。"""

    LOG_PREFIX = LOG_PREFIX
    EVENTS_NAME = "ashare_paper_events.jsonl"
    DEFAULT_INTERVAL_S = DEFAULT_INTERVAL_S
    INTERVAL_RANGE = INTERVAL_RANGE

    # ── 基类钩子 ──
    def load_config(self) -> dict:
        return load_config()

    def config_changed(self, old: dict, new: dict) -> bool:
        a = {k: v for k, v in (old or {}).items() if k != "enabled"}
        b = {k: v for k, v in (new or {}).items() if k != "enabled"}
        return json.dumps(a, sort_keys=True, ensure_ascii=False) != \
            json.dumps(b, sort_keys=True, ensure_ascii=False)

    def storage_dir(self) -> Path:
        return paper_dir()

    # ── 单轮 ──
    def do_round(self, cfg: dict | None = None) -> dict:
        cfg = cfg or load_config()
        now = datetime.now(CN)
        if not tape.in_session(now):
            # 只写一次标记：页面据此显示「非交易时段待命」而不是复用上一轮结论
            try:
                st = load_state()
                if st["meta"].get("in_session") is not False:
                    st["meta"]["in_session"] = False
                    save_state(st)
            except Exception:       # noqa: BLE001 — 页面提示用，不阻塞循环
                pass
            return {"skipped": "非交易时段"}

        st = load_state()
        params = ps.PaperParams(**{k: v for k, v in (cfg.get("params") or {}).items()
                                   if k in PARAM_FIELDS})
        today = now.date()
        after_close = now.hour * 60 + now.minute >= SESSION_END_MIN
        ts = _now_ts(now)

        out: dict[str, Any] = {"actions": [], "arms": {}, "symbols": {},
                               "equity": None, "ts": ts}

        # ① 行情（每标的一次拉取，两臂共用同一份帧）
        frames: dict[str, Any] = {}
        spots: dict[str, float] = {}
        live_states: dict[str, list] = {}
        now_i = int(now.strftime("%Y%m%d%H%M%S"))
        for sym in cfg.get("symbols") or []:
            try:
                df = tp.fetch_klines(bar="m1", n=BARS, symbol=sym)
                df = tp.drop_unclosed(df, 60, now)
                if df is None or df.empty:
                    out["symbols"][sym] = {"error": "无行情"}
                    continue
                # 默认 profile 走原调用（futu 引擎）；只有 cd13 通路需要 base 引擎的 countdown 列
                if pp.needs_countdown(pp.profile_of(sym, params)):
                    df = tp.setup_by_session(df, engine="base")
                else:
                    df = tp.setup_by_session(df)
                frames[sym] = df
                spots[sym] = float(df["close"].iloc[-1])
                # P3 状态过滤：15m 缓存（只读）∪ 本轮帧 → 状态序列；关闭时不计算。
                if params.state_filter:
                    live_states[sym] = mf.states_for_live(sym, df)
                out["symbols"][sym] = {"spot": round(spots[sym], 4),
                                       "setup": int(df["buy_setup_count"].iloc[-1]),
                                       "sell_setup": int(df["sell_setup_count"].iloc[-1])}
            except Exception as e:      # noqa: BLE001 — 单标的失败不拖垮其它标的
                out["symbols"][sym] = {"error": f"{type(e).__name__}: {e}"}

        # ② 每臂独立跑（行情共用；盘口与候选链在一轮内缓存，请求不翻倍）
        qcache: dict[str, dict] = {}
        chains: dict[str, list] = {}
        arms = [ps.ARM_A] + ([ps.ARM_B] if cfg.get("second_arm") else [])
        for arm in arms:
            lstate, meta = _ensure_arm(st, arm)
            led = pl.PaperLedger.from_state(lstate)
            sync_ledger_fees(led, params)
            r = self._run_arm(arm, led, meta, params, frames, spots,
                              qcache, chains, today, after_close, ts,
                              live_states=live_states, now_i=now_i)
            _store_arm(st, arm, led, meta)
            out["arms"][arm] = r
            out["actions"].extend(r.get("actions") or [])

        st["meta"]["rounds"] = int(st["meta"].get("rounds") or 0) + 1
        st["meta"]["last_round"] = ts
        st["meta"]["in_session"] = True
        # 最近一轮「为何没开仓」：每标判定 + 拦因计数 + 最近低9/尝试开仓时刻（C190，纯可观测）
        st["meta"]["last_round_detail"] = {
            "ts": ts,
            "in_session": True,
            "arms": {arm: {"decisions": r.get("decisions") or {},
                            "rejects": r.get("rejects") or {},
                            "seen": r.get("seen") or {}}
                     for arm, r in out["arms"].items()},
        }
        save_state(st)

        snap = pl.PaperLedger.from_state(st["ledger"]).snapshot()
        out["equity"] = snap["equity"]
        out["arm_equity"] = {a: v.get("equity") for a, v in out["arms"].items()}
        return out

    # ── 单臂 ──
    def _run_arm(self, arm: str, led: pl.PaperLedger, meta: dict, params,
                 frames: dict, spots: dict, qcache: dict, chains: dict,
                 today: date, after_close: bool, ts: str, *,
                 live_states: dict | None = None, now_i: int = 0) -> dict:
        """单臂一轮：mark → 出场 → 同浪清理 → 入场。两臂只差出场判定。"""
        out: dict[str, Any] = {"arm": arm, "label": ps.ARM_LABELS.get(arm, arm),
                               "actions": [], "equity": None, "open": 0,
                               "decisions": {}, "rejects": {}}
        wave = meta.setdefault("wave_open", {})
        last_bar = meta.setdefault("last_bar", {})
        knock = meta.setdefault("knock", {})   # B2：{sym: {"state", "ts"}}（一浪内不可逆）
        seen = meta.setdefault("seen", {})       # 每标的：最近低9 / 最近尝试开仓时刻
        decisions: dict[str, Any] = out["decisions"]
        rejects: dict[str, int] = out["rejects"]

        def _reject(code: str, sym: str, reason: str, **extra) -> None:
            """记一次拦截（只加可观测性，不改入场判定）。"""
            rejects[code] = rejects.get(code, 0) + 1
            rec = {"action": "skip", "symbol": sym, "arm": arm,
                   "code": code, "reason": reason}
            rec.update(extra)
            out["actions"].append(rec)
            decisions[sym] = {"action": "skip", "code": code, "reason": reason,
                              "ts": ts, "setup": extra.get("setup"),
                              "cd": extra.get("cd"), "need": extra.get("need")}


        # ① mark（盘口 mid 优先，取不到保留上次价）
        qs = _cached_quotes(qcache, list(led.shorts.keys()))
        for code, sp in led.shorts.items():
            q = qs.get(code)
            if q:
                px = _mid(q)
                led.mark_short(code, px)
                sp.mark_px = px
        for sym, h in led.etf.items():
            if spots.get(sym):
                led.mark_etf(sym, spots[sym])

        # ② 出场：到期结算 → 臂各自的止盈 / DTE 强平
        for code in list(led.shorts.keys()):
            sp = led.shorts.get(code)
            if sp is None:
                continue
            exp = _expiry_date(sp.expiry)
            expired = exp is not None and today >= exp
            if expired:
                # 到期日当天等收盘（15:01 后）才结算；漏跑（today > exp）直接补结
                if exp == today and not after_close:
                    continue
                spot = spots.get(sp.underlying) or sp.mark_px
                if not spot or spot <= 0:
                    continue            # 拿不到标的价不结算，下轮重试
                r = led.settle_expiry(code=code, settle_spot=spot, ts=ts)
                if r.get("ok"):
                    out["actions"].append({"action": "settle", "code": code, "arm": arm,
                                           "spot": round(float(spot), 4),
                                           "detail": r.get("fill")})
                    self._append_event({"type": "settle", "code": code, "arm": arm,
                                        "spot": round(float(spot), 4)})
                else:
                    out["actions"].append({"action": "settle_fail", "code": code,
                                           "arm": arm, "reason": r.get("reason")})
                continue

            mark = sp.mark_px
            prof = pp.profile_of(sp.underlying, params)
            rules = pp.rules_for_profile(arm, prof)
            need, reason = self._exit_decision(arm, sp, mark, today, params,
                                               frames, rules=rules)
            if not need:
                continue
            q = qs.get(code) or {}
            ask = float(q.get("ask") or 0.0)
            px_src = "quote" if ask > 0 else "mark"
            r = led.buy_close(code=code, ts=ts, reason=reason,
                              px=ask if ask > 0 else None, bar_close=mark)
            if r.get("ok"):
                out["actions"].append({"action": "buy_close", "code": code, "arm": arm,
                                       "reason": reason, "px_src": px_src,
                                       "detail": r.get("fill")})
                self._append_event({"type": "buy_close", "code": code, "arm": arm,
                                    "reason": reason, "px_src": px_src})
                self._log(f"[{arm}] BUY BACK {code} | {reason} | px_src={px_src}")

        # 同浪门：该标的已无持仓 → 这一浪结束，下个信号开新的一浪
        still_open = {s.underlying for s in led.shorts.values()}
        for sym in list(wave.keys()):
            if sym not in still_open:
                wave[sym] = False

        # ③ 入场：低9 首穿 → 同浪门 → 额度门 → 选档（两臂规则相同、状态独立）
        for sym, df in frames.items():
            prof = pp.profile_of(sym, params)
            eff = pp.apply_to(params, prof)
            prog = _progress(df)
            sig = self._first_cross(df, last_bar, sym, prof)
            if sig is None:
                decisions[sym] = {"action": "no_signal", "ts": ts,
                                  "setup": prog["setup"], "cd": prog["cd"],
                                  "need": _entry_need(prof),
                                  # C205：带上 profile 的入场口径，页面才能把 cd13-only
                                  # 标的显示成「CD 12/13」而不是「买9 0/9」（后者是误读）。
                                  "signal": getattr(prof, "signal", "buy9")}
                continue
            seen[sym] = dict(seen.get(sym) or {}, last_signal_ts=ts)
            spot = spots.get(sym) or 0.0
            if spot <= 0:
                _reject("no_spot", sym, "取不到标的现价", **prog)
                continue
            # B2 障碍门（C203）：先判风险状态、再判额度；一浪内不可逆。
            # 只拦新开仓 —— 出场 / 到期结算链路不受影响。
            if eff.knock_in_filter:
                kn_state = self._knock_advance(knock, sym, df, led)
                if ki.blocks(kn_state):
                    _reject("knocked", sym,
                            f"敲入门：{ki.describe(kn_state)} → 本浪停新仓", **prog)
                    continue
            if eff.max_per_wave > 0 and wave.get(sym):
                _reject("wave_gate", sym, "同浪门：本浪已开过仓", **prog)
                continue
            ok, why = ps.can_open([{"underlying": s.underlying}
                                   for s in led.shorts.values()], sym, eff)
            if not ok:
                _reject("quota", sym, why, **prog)
                continue
            seen[sym] = dict(seen.get(sym) or {}, last_attempt_ts=ts)
            # P3 状态过滤：只拦新开仓；只看「截至当前时刻已完成」的最后一根 15m bar。
            # 状态取不到（缓存/帧都不足以预热）⇒ fail-open 并计 state_na，不静默。
            if eff.state_filter:
                st_state = mf.state_at((live_states or {}).get(sym) or [], now_i)
                if st_state == mf.STATE_UP:
                    _reject("state_u", sym, "状态过滤：ADX=U（趋势上行）禁开新仓", **prog)
                    continue
                if st_state is None:
                    _reject("state_na", sym, "状态过滤：状态数据不足（预热未完成）· fail-open",
                            **prog)
            chain = None if pp.needs_delta(prof) else chains.get(sym)
            if chain is None:
                chain = self._chain(sym, spot, today, qcache,
                                    need_delta=pp.needs_delta(prof))
                chains[sym] = chain
            pick = ps.pick_put(
                chain, spot, today, eff,
                exclude_codes={str(s.code) for s in led.shorts.values()
                               if s.underlying == sym})
            if not pick:
                _reject("no_contract", sym, f"无合适合约（候选 {len(chain)}）", **prog)
                continue
            r = led.sell_open(
                code=str(pick["code"]), underlying=sym, strike=float(pick["strike"]),
                expiry=str(pick["expiry"]), qty=1, ts=ts,
                mult=int(pick.get("mult") or eff.mult),
                mult_source="chain_snapshot",
                reason=(f"{prof.signal}: setup={sig.get('setup')} "
                        f"cd={sig.get('cd')} spot={spot:.3f}"),
                px=float(pick.get("bid") or 0.0) or None,
            )
            if r.get("ok"):
                wave[sym] = True
                seen[sym] = dict(seen.get(sym) or {}, last_open_ts=ts)
                decisions[sym] = {"action": "sell_open", "ts": ts,
                                  "code": pick["code"],
                                  "yield_pct": pick.get("net_yield_pct")}
                out["actions"].append({"action": "sell_open", "symbol": sym, "arm": arm,
                                       "code": pick["code"],
                                       "yield_pct": pick.get("net_yield_pct"),
                                       "detail": r.get("fill")})
                self._append_event({"type": "sell_open", "code": pick["code"],
                                    "symbol": sym, "arm": arm,
                                    "yield_pct": pick.get("net_yield_pct")})
                self._log(f"[{arm}] SELL OPEN {pick['code']} | {prof.signal}="
                          f"{sig.get('count')} spot={spot:.3f} "
                          f"y={pick.get('net_yield_pct')}%")
            else:
                why = str(r.get("reason") or "")
                code = ("no_cash" if "担保不足" in why else
                        "no_quote" if "成交价非正" in why else
                        "already_open" if "已有持仓" in why else "open_fail")
                _reject(code, sym, why or "开仓被拒", **prog)

        out["equity"] = led.snapshot()["equity"]
        out["open"] = len(led.shorts)
        out["seen"] = seen
        # 循环效率日级快照（同一天幂等覆盖；保证 idle_days/collateral_days 有分母）
        led.record_day(str(ts)[:10])
        return out

    @staticmethod
    def _exit_decision(arm: str, sp, mark: float, today: date, params,
                       frames: dict, rules=None) -> tuple[bool, str]:
        """两臂唯一差别在这里：止盈条件。

        DTE 强平两臂都保留（时间维度结构性退出，不是止损）；到期结算由
        ``settle_expiry`` 在调用方先行处理。
        """
        target = {"entry_px": sp.entry_px, "expiry": sp.expiry}
        if arm == ps.ARM_B:
            df = frames.get(sp.underlying)
            try:
                sell_cnt = (int(df["sell_setup_count"].iloc[-1])
                            if df is not None and len(df) else 0)
            except Exception:       # noqa: BLE001 — 缺列/脏数据按 0（DTE 强平不受影响）
                sell_cnt = 0
            return ps.should_close_high9(target, mark, today, params,
                                         sell_setup=sell_cnt, rules=rules)
        return ps.should_close(target, mark, today, params, rules=rules)

    # ── 内部 ──
    def _knock_advance(self, knock_map: dict, sym: str, df, led) -> str:
        """推进 B2 障碍状态（逐根 bar，顺序敏感；回放与实时共用 ``knock_in``）。

        - 空仓 ⇒ 归 ``idle``（一浪结束），并把游标推到最后一根 bar，
          使新开仓那根 bar 不参与判定（避开「bar 内先跌破、收盘才开仓」的前视）；
        - 有仓 ⇒ 从上次游标之后逐根推进，barrier = 最早未平批次行权价。
        """
        rec = knock_map.setdefault(sym, {"state": ki.IDLE, "ts": ""})
        st = str(rec.get("state") or ki.IDLE)
        if df is None or not len(df):
            return st
        last_row_ts = str(df["dt"].iloc[-1]) if "dt" in df.columns else ""
        has_open = ki.has_open(led.shorts.values(), sym)
        if not has_open:
            rec["state"] = ki.IDLE
            if last_row_ts:
                rec["ts"] = last_row_ts
            return ki.IDLE
        barrier = ki.barrier_of(led.shorts.values(), sym)
        if barrier is None:
            return st
        last_ts = str(rec.get("ts") or "")
        bars = []
        for row in df.itertuples(index=False):
            t = str(getattr(row, "dt", ""))
            if last_ts and t <= last_ts:
                continue
            bars.append({"low": getattr(row, "low", None),
                         "close": getattr(row, "close", None)})
            last_ts = t
        if bars:
            st = ki.advance(st, bars, barrier=barrier, has_open=True)
            rec["ts"] = last_ts
        rec["state"] = st
        return st

    def _first_cross(self, df, last_bar: dict, sym: str,
                     profile=None) -> dict | None:
        """入场信号首穿（每根 bar 只判一次，``last_bar`` 跨轮去重）。

        profile 决定判哪条通路：``buy9``（买 setup 首穿 9）/ ``cd13``
        （买 countdown 完成 13）/ ``buy9_or_cd13``（任一）。缺 countdown 列的帧
        在 cd13 回路上零命中，不报错（引擎选择已按 profile 固定在 do_round）。
        """
        try:
            row = df.iloc[-1]
            bar_key = str(row.get("dt"))
        except Exception:       # noqa: BLE001
            return None
        if not bar_key or last_bar.get(sym) == bar_key:
            return None
        last_bar[sym] = bar_key

        def _cnt(col: str) -> tuple[int, int]:
            try:
                cur = int(row.get(col) or 0)
                prev = int(df[col].iloc[-2]) if len(df) >= 2 else 0
                return cur, prev
            except Exception:   # noqa: BLE001
                return 0, 0

        buy9_cnt, buy9_prev = _cnt("buy_setup_count")
        cd_cnt, cd_prev = _cnt("buy_countdown_count")
        buy9 = buy9_cnt >= ENTRY_COUNT and buy9_prev < ENTRY_COUNT
        cd13 = cd_cnt >= CD_ENTRY_COUNT and cd_prev < CD_ENTRY_COUNT
        signal = getattr(profile, "signal", "buy9") if profile is not None else "buy9"
        hit = ((signal in ("buy9", "buy9_or_cd13") and buy9)
               or (signal in ("cd13", "buy9_or_cd13") and cd13))
        if not hit:
            return None
        cnt = cd_cnt if (signal == "cd13" or (cd13 and not buy9)) else buy9_cnt
        return {"count": cnt, "setup": buy9_cnt, "cd": cd_cnt,
                "bar": bar_key, "close": float(row.get("close") or 0.0)}

    def _chain(self, sym: str, spot: float, today: date,
               qcache: dict[str, dict] | None = None,
               need_delta: bool = False) -> list[dict]:
        """构造选档用的链（按盘口 bid 填充）。

        ``need_delta``：|Δ| 选档要多拉**同一标的的 call**，用 put-call parity
        反解隐含远期 F 再算 IV/delta（行内 IV 失真，不能用）。
        """
        try:
            items = ac.contracts(creg._get_storage_dir()).get("items") or []
        except Exception as e:      # noqa: BLE001
            self._log(f"合约清单获取失败: {type(e).__name__}: {e}")
            return []
        rights = ("P", "C") if need_delta else ("P",)
        cands = [i for i in items
                 if i.get("undl") == sym and i.get("right") in rights]
        qs = _cached_quotes(qcache if qcache is not None else {},
                            [i["code"] for i in cands])
        chain: list[dict] = []
        for i in cands:
            q = qs.get(i["code"]) or {}
            bid = float(q.get("bid") or 0.0)
            ask = float(q.get("ask") or 0.0)
            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else bid
            chain.append({"code": i["code"], "underlying": sym,
                          "strike": float(i["strike"]), "expiry": str(i["expire"]),
                          "right": str(i.get("right") or "P"),
                          "bid": bid, "mid": mid,
                          "mult": int(i.get("mult") or 0) or None})
        if need_delta and chain:
            st = oc.attach_deltas(chain, today)
            ok = int(st.get("ok") or 0)
            bad = {k: int(st.get(k) or 0) for k in ("no_f", "no_iv", "extreme_iv", "no_quote")}
            if ok == 0:
                self._log(f"{sym} |Δ| 链 delta 全失败 {bad}（无法按 |Δ| 选档）")
            else:
                self._log(f"{sym} |Δ| 链 delta ok={ok} 失败 {bad}")
        return [r for r in chain if r["right"] == "P"]


# ── 模块级单例 ────────────────────────────────────────────

RUNNER = PaperRunner()


def sync() -> dict | None:
    return RUNNER.sync()


def stop() -> dict:
    return RUNNER.stop()


def runner_state() -> dict:
    return RUNNER.status()


def state(limit_fills: int = FILLS_KEEP) -> dict:
    """页面 payload：配置 + 运行态 + 两臂账本快照 + 成交 + 事件 + 一致性自检。

    顶层 ``ledger``/``fills``/``consistency`` 仍指**臂 A**（向后兼容 PR 2 页面），
    两臂明细放 ``arms``（PR 3）。读路径只读、不写回 state。
    """
    cfg = load_config()
    try:
        st = load_state()
        err = ""
    except Exception as e:      # noqa: BLE001 — 状态坏了也要能打开页面
        st, err = {}, f"{type(e).__name__}: {e}"

    arms: dict[str, Any] = {}
    for arm in (ps.ARM_A, ps.ARM_B):
        led = _arm_view(st, arm, cfg)
        rows = list(led.fills)[-max(1, int(limit_fills)):]
        rows.reverse()             # 最新在前
        arms[arm] = {
            "arm": arm,
            "label": ps.ARM_LABELS[arm],
            "active": arm == ps.ARM_A or bool(cfg.get("second_arm")),
            "ledger": led.snapshot(),
            "consistency": led.check_consistency(),
            "fills": rows,
        }

    a = arms[ps.ARM_A]
    try:
        params = ps.PaperParams(**{k: v for k, v in (cfg.get("params") or {}).items()
                                   if k in PARAM_FIELDS})
        profiles = [pp.snapshot(sym, params) for sym in (cfg.get("symbols") or [])]
    except Exception as e:      # noqa: BLE001 — 配置坏了不拖垮页面
        profiles = [{"error": f"{type(e).__name__}: {e}"}]
    # 可选标的池（页面「账本标的」勾选项来源）：读不到就退回当前配置里的标的
    try:
        pool = [{"code": code, "label": label} for code, label in tape.POOL_UNDERLYINGS]
    except Exception:       # noqa: BLE001 — 池表异常不拖垮页面
        pool = [{"code": str(s), "label": ""} for s in (cfg.get("symbols") or [])]
    return {
        "label": "模拟账本（不接券商）",
        "config": cfg,
        "profiles": profiles,
        # 已保存但当前标的池未勾选的绑定（C209）：不生效、不清空，页面显式标出
        "profile_ignored": _profile_ignored(cfg),
        "pool": pool,
        "runner": runner_state(),
        "ledger": a["ledger"],
        "consistency": a["consistency"],
        "fills": a["fills"],
        "arms": arms,
        "events": RUNNER.load_events(20),
        "meta": {k: v for k, v in (st.get("meta") or {}).items() if k != "last_bar"},
        # 最近一轮「为何没开仓」（C190）：ts / in_session / per-arm decisions+rejects+seen
        "last_round": (st.get("meta") or {}).get("last_round_detail") or {
            "ts": (st.get("meta") or {}).get("last_round"),
            "in_session": (st.get("meta") or {}).get("in_session"),
        },
        "error": err,
    }


def round_once() -> dict:
    """手动跑一轮（页面「立即跑一轮」；不改变开关状态）。"""
    cfg = load_config()
    return RUNNER.do_round(cfg)


__all__ = [
    "PaperRunner", "RUNNER", "state", "sync", "stop", "round_once",
    "load_config", "save_config", "default_config", "default_params",
    "load_state", "save_state", "reset_state", "paper_dir",
    "DEFAULT_SYMBOLS", "DEFAULT_INTERVAL_S", "INTERVAL_RANGE",
]
