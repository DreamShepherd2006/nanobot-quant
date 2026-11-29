"""账户资金 / 权益 / 保证金快照（§33.87.10 资金字段的唯一来源）。

**为什么单独一个模块**：A 股策略跑在券商 QMT 里，云端的 nanobot-quant 拿不到
账户现金、保证金占用与客户权益。这些数字只有券商结算单（主数据源）或 QMT
导出脚本能给。本模块只做三件事——**收下、校验、取最新**，绝不估算：

    没有快照 → 返回空 ⇒ 上游字段记 null + src="none"
    有快照   → 原样带出 + 标 source / asof / age_days / check

宁可让「当时可用资金」这一格空着（并显式标注缺数据），也不拿一个假设资金量
去冒充——那等于把「没数据」伪装成「有数据」，会让 §33.87 的资金门判据失真。

**新增能力默认不改变既有行为**：本模块只在有人写入快照之后才产出数字；没有
快照时 ``latest()`` 返回 ``{}``，记录器的旧字段逐位不变。

落盘（append-only，跨重启保留）::

    {storage}/ashare_tape/research/account_snapshots.jsonl

行格式::

    {"v": 1, "recorded_at": "2026-11-30T09:05:00+08:00",
     "day": "20261128", "asof": "2026-11-28 15:00",
     "cash_available": 89747.04, "client_equity": 120372.04,
     "margin_occupied": 30625.0, "risk_ratio": 0.2544, "cash_derived": false,
     "check": "ok", "source": "settlement", "note": ""}

恒等式（券商结算单口径，已实测交叉验证）::

    可用资金 = 客户权益 − 保证金占用

三项齐全时校验；不一致记 ``check="mismatch"`` 并**保留原值**（可见、可追溯，
不静默改写，也不替用户选哪个是对的）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from . import tape

CN = tape.CN

SNAP_FILE = "account_snapshots.jsonl"
SCHEMA_VERSION = 1
SOURCES = ("settlement", "manual", "qmt")
CASH_MAX_AGE_DAYS = 7          # 超过 7 个自然日算陈旧（仍可用，但会打 stale 标记）
IDENTITY_TOL_ABS = 1.0         # 元
IDENTITY_TOL_PCT = 0.001       # 权益的 0.1%


# ══════════════════════ 路径 / 读写 ══════════════════════

def snapshot_path() -> Path:
    """``{研究目录}/account_snapshots.jsonl``（晚导入避免与记录器循环依赖）。"""
    from . import modelb_forward as mfw
    return mfw.research_dir() / SNAP_FILE


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f        # NaN → None


def _stamp() -> str:
    return datetime.now(CN).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def check_identity(cash, equity, margin) -> str:
    """``ok`` / ``mismatch`` / ``incomplete``（三项不齐 ⇒ incomplete）。"""
    if cash is None or equity is None or margin is None:
        return "incomplete"
    tol = max(IDENTITY_TOL_ABS, abs(equity) * IDENTITY_TOL_PCT)
    return "ok" if abs(cash - (equity - margin)) <= tol else "mismatch"


def append_snapshot(*, day: str | None = None, cash_available=None,
                    client_equity=None, margin_occupied=None,
                    source: str = "manual", asof: str = "",
                    note: str = "") -> dict:
    """追加一条账户快照。至少给一项金额；三项齐时校验恒等式。"""
    src = str(source or "").strip() or "manual"
    if src not in SOURCES:
        raise ValueError(f"source 未知：{src}（可选 {', '.join(SOURCES)}）")

    cash = _num(cash_available)
    eq = _num(client_equity)
    mg = _num(margin_occupied)
    if cash is None and eq is None and mg is None:
        raise ValueError("至少要给 cash_available / client_equity / margin_occupied 之一")

    derived = False
    if cash is None and eq is not None and mg is not None:
        cash = eq - mg                     # 用恒等式补出可用资金，并标记 derived
        derived = True

    d = str(day or datetime.now(CN).strftime("%Y%m%d")).replace("-", "")[:8]
    try:
        datetime.strptime(d, "%Y%m%d")
    except (TypeError, ValueError):
        raise ValueError(f"day 非 YYYYMMDD：{day}") from None
    risk = None
    if eq and eq > 0 and mg is not None:
        risk = round(mg / eq, 4)

    rec = {
        "v": SCHEMA_VERSION, "recorded_at": _stamp(), "day": d,
        "asof": str(asof or "").strip(),
        "cash_available": None if cash is None else round(cash, 2),
        "client_equity": None if eq is None else round(eq, 2),
        "margin_occupied": None if mg is None else round(mg, 2),
        "risk_ratio": risk, "cash_derived": derived,
        "check": check_identity(cash, eq, mg),
        "source": src, "note": str(note or "").strip(),
    }
    p = snapshot_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    return rec


def load_snapshots(limit: int | None = None) -> list[dict]:
    p = snapshot_path()
    if not p.exists():
        return []
    out: list[dict] = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    out.sort(key=lambda r: (str(r.get("day") or ""), str(r.get("recorded_at") or "")))
    return out[-limit:] if limit else out


def _day_diff(a, b) -> int | None:
    try:
        da = datetime.strptime(str(a)[:8], "%Y%m%d")
        db = datetime.strptime(str(b)[:8], "%Y%m%d")
    except (TypeError, ValueError):
        return None
    return (db - da).days


def latest(day: str | None = None, max_age_days: int = CASH_MAX_AGE_DAYS) -> dict:
    """``day``（含）之前最新的一条快照 + ``age_days`` / ``stale``；没有则 ``{}``。

    只取 ``day <= 目标日`` 的行——研究口径不允许用到决策日之后才知道的资金。
    """
    target = str(day or datetime.now(CN).strftime("%Y%m%d")).replace("-", "")[:8]
    rows = [r for r in load_snapshots() if str(r.get("day") or "") <= target]
    if not rows:
        return {}
    rec = dict(rows[-1])
    age = _day_diff(rec.get("day"), target)
    rec["age_days"] = age
    rec["stale"] = bool(age is not None and age > int(max_age_days))
    cash = _num(rec.get("cash_available"))
    if cash is None:
        eq = _num(rec.get("client_equity"))
        mg = _num(rec.get("margin_occupied"))
        if eq is not None and mg is not None:
            cash = eq - mg
            rec["cash_derived"] = True
    rec["cash_available"] = cash
    return rec


__all__ = [
    "SNAP_FILE", "SCHEMA_VERSION", "SOURCES", "CASH_MAX_AGE_DAYS",
    "snapshot_path", "append_snapshot", "load_snapshots", "latest",
    "check_identity",
]
