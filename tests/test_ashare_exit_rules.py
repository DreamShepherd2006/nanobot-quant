"""P1.5 出口规则注册表 —— 六条纯函数、注册表语义、与旧实现逐位一致。

本文件锁定的三件事：

1. **行为逐位不变**：``should_close`` / ``should_close_high9`` 重构前后在
   一组手搓样本上返回完全相同的 ``(bool, reason)``（文件内嵌旧实现作 oracle）。
2. **fail-closed**：拼错的规则名 → ``KeyError``；尚未启用的规则（B2/B3）→
   ``ExitRuleUnavailable``；``hold_n`` 缺 ``held_trading_days`` → ``ValueError``。
   任何一条都不得静默返回「未触发」。
3. **记录器与账本共用固定持有期结算**：``horizon_exit`` 三种状态，且
   ``hold_n`` 在该结算日的交易日计数恰好等于 horizon（同一语义、不是两套）。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nanobot_quant.ashare import exit_rules as er          # noqa: E402
from nanobot_quant.ashare import paper_strategy as ps     # noqa: E402

TODAY = date(2026, 11, 25)


def _params(**kw) -> ps.PaperParams:
    base = dict(take_profit_pct=50.0, force_close_dte=5)
    base.update(kw)
    return ps.PaperParams(**base)


def _short(entry_px=0.10, expiry="20261223") -> dict:
    return {"entry_px": entry_px, "expiry": expiry}


# ── 1. 注册表完整性 ───────────────────────────────────────


def test_registry_has_exactly_seven_rules():
    # high9_raw 自 2026-12-01 起注册（P2 用）；arm D 仍未注册，等预注册后再上
    assert set(er.EXIT_RULES) == {
        "tp_pct", "dte_force", "hold_n", "high9_profit", "high9_raw",
        "state_exit", "spread_exit",
    }


def test_registry_availability_matches_batches():
    assert er.EXIT_RULES["tp_pct"]["available"] is True
    assert er.EXIT_RULES["dte_force"]["available"] is True
    assert er.EXIT_RULES["hold_n"]["available"] is True
    assert er.EXIT_RULES["high9_profit"]["available"] is True
    assert er.EXIT_RULES["high9_raw"]["available"] is True
    # B2 / B3 未开工：注册但不可用，请求即报错（不是死规则）
    assert er.EXIT_RULES["state_exit"]["available"] is False
    assert er.EXIT_RULES["state_exit"]["batch"] == "B2"
    assert er.EXIT_RULES["spread_exit"]["available"] is False
    assert er.EXIT_RULES["spread_exit"]["batch"] == "B3"


def test_arm_rules_are_two_known_lists():
    assert er.rules_for_arm("A") == ["tp_pct", "dte_force"]
    assert er.rules_for_arm("B") == ["high9_profit", "dte_force"]
    assert er.rules_for_arm("a") == ["tp_pct", "dte_force"]   # 大小写不敏感
    for names in er.ARM_RULES.values():
        for n in names:
            assert n in er.EXIT_RULES


def test_rules_for_arm_unknown_fails_closed():
    with pytest.raises(KeyError):
        er.rules_for_arm("Z")


# ── 2. 与旧实现逐位一致（重构的行为锁） ───────────────────


def _old_should_close(short, mark_px, today, params):
    """重构前的实现副本 —— 仅作 oracle，生产代码不得再引用。"""
    entry_px = float(short.get("entry_px") or 0.0)
    mark = float(mark_px or 0.0)
    if entry_px > 0 and mark > 0:
        drop_pct = (entry_px - mark) / entry_px * 100.0
        if drop_pct >= params.take_profit_pct:
            return True, f"take_profit: 权利金回落 {drop_pct:.1f}%"
    try:
        dte = er.days_to_expiry(str(short.get("expiry") or ""), today)
    except ValueError:
        return False, ""
    if dte <= params.force_close_dte:
        return True, f"dte_force: 剩余 {dte} 天 ≤ {params.force_close_dte}"
    return False, ""


def _old_should_close_high9(short, mark_px, today, params, *, sell_setup, entry_count):
    entry_px = float(short.get("entry_px") or 0.0)
    mark = float(mark_px or 0.0)
    if int(sell_setup or 0) >= int(entry_count) and entry_px > 0 and 0 < mark < entry_px:
        drop_pct = (entry_px - mark) / entry_px * 100.0
        return True, f"high9_profit: 高9 + 浮盈 {drop_pct:.1f}%"
    try:
        dte = er.days_to_expiry(str(short.get("expiry") or ""), today)
    except ValueError:
        return False, ""
    if dte <= params.force_close_dte:
        return True, f"dte_force: 剩余 {dte} 天 ≤ {params.force_close_dte}"
    return False, ""


_BEHAVIOUR_CASES = [
    # (entry_px, mark_px, expiry, today, sell_setup, entry_count)
    (0.10, 0.04, "20261223", TODAY, 0, 9),      # 止盈 60%
    (0.10, 0.05, "20261223", TODAY, 0, 9),      # 刚好 50%
    (0.10, 0.051, "20261223", TODAY, 0, 9),     # 差一点
    (0.10, 0.02, "20261128", TODAY, 0, 9),      # 止盈 + DTE 也触发（顺序）
    (0.10, 0.20, "20261126", TODAY, 0, 9),      # 仅 DTE（浮亏也强平）
    (0.10, 0.20, "20261130", TODAY, 9, 9),      # 高9 + 浮亏
    (0.10, 0.07, "20261130", TODAY, 9, 9),      # 高9 + 浮盈
    (0.10, 0.07, "20261130", TODAY, 8, 9),      # 浮盈但非高9
    (0.10, 0.07, "20261130", TODAY, 0, 9),      # 无信号
    (0.10, 0.10, "20261130", TODAY, 9, 9),      # 高9 + 平本（不算浮盈）
    (0.10, 0.0, "20261130", TODAY, 9, 9),       # mark 为 0
    (0.0, 0.05, "20261130", TODAY, 9, 9),       # entry 为 0
    (0.10, 0.05, "bogus", TODAY, 0, 9),         # 非法 expiry
]


@pytest.mark.parametrize("entry,mark,expiry,today,sell,cnt", _BEHAVIOUR_CASES)
def test_should_close_matches_old_impl(entry, mark, expiry, today, sell, cnt):
    p = _params()
    short = _short(entry, expiry)
    assert ps.should_close(short, mark, today, p) == \
        _old_should_close(short, mark, today, p)
    assert ps.should_close_high9(short, mark, today, p,
                                 sell_setup=sell, entry_count=cnt) == \
        _old_should_close_high9(short, mark, today, p,
                                sell_setup=sell, entry_count=cnt)


# ── 3. 各规则单测 ────────────────────────────────────────


def test_days_to_expiry_keeps_legacy_semantics():
    assert er.days_to_expiry("20261223", TODAY) == 28
    assert er.days_to_expiry(date(2026, 12, 23), TODAY) == 28
    assert er.days_to_expiry("20261125", TODAY) == 0
    # paper_strategy 仍能 import（历史路径 re-export）
    assert ps.days_to_expiry is er.days_to_expiry


def test_tp_pct_threshold_and_bad_inputs():
    p = _params(take_profit_pct=50.0)
    ok, why = er.rule_tp_pct(er.ExitContext(p, entry_px=0.10, mark_px=0.05, today=TODAY))
    assert ok and why.startswith("take_profit:")
    ok, _ = er.rule_tp_pct(er.ExitContext(p, entry_px=0.10, mark_px=0.0501, today=TODAY))
    assert not ok
    # entry/mark 非正 → 不触发（无法算回落）
    assert not er.rule_tp_pct(er.ExitContext(p, entry_px=0.0, mark_px=0.01, today=TODAY))[0]
    assert not er.rule_tp_pct(er.ExitContext(p, entry_px=0.10, mark_px=0.0, today=TODAY))[0]


def test_dte_force_threshold_and_bad_expiry():
    p = _params(force_close_dte=5)
    ok, why = er.rule_dte_force(er.ExitContext(p, expiry="20261130", today=TODAY))
    assert ok and why.startswith("dte_force:")
    ok, _ = er.rule_dte_force(er.ExitContext(p, expiry="20261201", today=TODAY))  # 6 天
    assert not ok
    # 非法 expiry 不得抛错打断循环（旧行为），只是不触发
    assert er.rule_dte_force(er.ExitContext(p, expiry="bogus", today=TODAY))[0] is False


@pytest.mark.parametrize("sell,mark,expect", [
    (9, 0.07, True),     # 高9 + 浮盈
    (10, 0.07, True),    # 累加期也算高9（不要求首穿）
    (9, 0.13, False),    # 高9 + 浮亏
    (3, 0.07, False),    # 浮盈非高9
    (9, 0.10, False),    # 高9 + 平本
])
def test_high9_profit_four_quadrants(sell, mark, expect):
    p = _params()
    ctx = er.ExitContext(p, entry_px=0.10, mark_px=mark, today=TODAY,
                         sell_setup=sell, entry_count=9)
    assert er.rule_high9_profit(ctx)[0] is expect


def test_hold_n_zero_means_off_and_none_is_not_zero():
    # 0 = 关：不触发，也不要求 held_trading_days
    p = _params(hold_n_days=0)
    assert er.rule_hold_n(er.ExitContext(p))[0] is False
    # 未提供 held_trading_days 却开了 hold_n → fail-closed（不许静默永不触发）
    p2 = _params(hold_n_days=5)
    with pytest.raises(ValueError, match="held_trading_days"):
        er.rule_hold_n(er.ExitContext(p2))


def test_hold_n_triggers_at_n_trading_days():
    p = _params(hold_n_days=5)
    ok, _ = er.rule_hold_n(er.ExitContext(p, held_trading_days=4))
    assert not ok
    ok, why = er.rule_hold_n(er.ExitContext(p, held_trading_days=5))
    assert ok and why.startswith("hold_n:")


@pytest.mark.parametrize("name", ["state_exit", "spread_exit"])
def test_unavailable_rules_raise_not_silently_false(name):
    with pytest.raises(er.ExitRuleUnavailable):
        er.apply_exit_rules([name], er.ExitContext(_params()))
    with pytest.raises(er.ExitRuleUnavailable):
        er.EXIT_RULES[name]["fn"](er.ExitContext(_params()))


def test_apply_exit_rules_unknown_name_lists_options():
    with pytest.raises(KeyError) as ei:
        er.apply_exit_rules(["typo"], er.ExitContext(_params()))
    assert "tp_pct" in str(ei.value)


def test_apply_exit_rules_first_trigger_wins():
    """顺序即优先级：止盈先命中就不再评估 DTE（reason 归因不串味）。"""
    p = _params()
    ctx = er.ExitContext(p, entry_px=0.10, mark_px=0.01, expiry="20261126", today=TODAY)
    ok, why = er.apply_exit_rules(["tp_pct", "dte_force"], ctx)
    assert ok and why.startswith("take_profit:")
    ok, why = er.apply_exit_rules(["dte_force", "tp_pct"], ctx)
    assert ok and why.startswith("dte_force:")


# ── 4. 固定持有期结算（账本与前向记录器同一套） ───────────

_DAYS = [(f"202611{d:02d}", 1.0, 1.0, 1.0, 1.0) for d in range(2, 22)]   # 20 个交易日


def test_horizon_exit_ok_and_bounds():
    status, idx, day = er.horizon_exit(_DAYS, "20261102", 5, "20261130")
    assert status == "ok" and idx == 5 and day == "20261107"
    # 第 horizon 根还没出现 → pending
    assert er.horizon_exit(_DAYS, "20261118", 5, "20261130")[0] == "pending"
    # 结算日 >= now_day → pending（当天不结算）
    assert er.horizon_exit(_DAYS, "20261102", 5, "20261107")[0] == "pending"
    # 日线里没有入场日 → no_entry
    assert er.horizon_exit(_DAYS, "20250101", 5, "20261130")[0] == "no_entry"


def test_hold_n_and_horizon_exit_share_one_semantics():
    """在 horizon_exit 给出的结算日，hold_n 的交易日计数恰好 = horizon。"""
    horizon = 5
    status, _, exit_day = er.horizon_exit(_DAYS, "20261102", horizon, "20261130")
    assert status == "ok"
    held = er.trading_days_held(_DAYS, "20261102", exit_day)
    assert held == horizon
    p = _params(hold_n_days=horizon)
    ok, _ = er.rule_hold_n(er.ExitContext(p, held_trading_days=held))
    assert ok
    # 早一个交易日就不平
    held_prev = er.trading_days_held(_DAYS, "20261102", "20261106")
    assert held_prev == horizon - 1
    assert er.rule_hold_n(er.ExitContext(p, held_trading_days=held_prev))[0] is False


def test_trading_days_held_missing_entry_returns_none():
    assert er.trading_days_held(_DAYS, "20250101", "20261110") is None
    assert er.trading_days_held(_DAYS, "20261102", "20250101") is None


# ── 5. 参数面：hold_n 默认关、非法值拒绝 ──────────────────


def test_paper_params_hold_n_default_off():
    assert ps.PaperParams().hold_n_days == 0
    assert _params().hold_n_days == 0


def test_paper_params_rejects_negative_hold_n():
    with pytest.raises(ValueError, match="hold_n_days"):
        ps.PaperParams(hold_n_days=-1)


# ── 6. 结构性：账本模块不得再写第二套判定 ─────────────────


def test_paper_strategy_no_longer_contains_inline_rules():
    """should_close* 的 body 只能是「构造 ctx + apply」，不得内联判定。

    锁的是「单一实现」——内联写回落百分比阈值就说明有人绕过了注册表。
    """
    import ast

    src = Path(ps.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    for name in ("should_close", "should_close_high9"):
        seg = ast.get_source_segment(src, fns[name]) or ""
        assert "apply_exit_rules" in seg, f"{name} 没走注册表"
        assert "drop_pct" not in seg, f"{name} 又内联了回落比例计算"
