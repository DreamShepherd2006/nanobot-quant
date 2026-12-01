"""标的 profile 表（P1.6）—— 共享层参数一份，标的层差异只在这里表达。

纪律（docs/quant-system.md §33.89 / C187，permanent）
----------------------------------------------------
- **共享层**（资金池、总张数、跨标的并发、费率、逐合约乘数、100% 全损担保、
  ``cash_basis``）**绝不能**按标的拆 —— 拆了就不是同一个账户了；
- **标的层**（选档口径、DTE 窗口、信号引擎、出场族、每标的额度）**必须**拆，
  但只允许少量**离散、先验定义**的 profile：新增档位要预注册 + 写明反证条件，
  **禁止逐标的扫参**（要回答的是「同一档位能否跨标的迁移」，不是给每个标的
  找最优）；
- **度量层**公式唯一，但按标的分别报，禁跨标的合并平均；
- 标的 ↔ profile 的绑定**落盘快照**、可复现。

为什么需要 profile（而不是「多几个参数」）
------------------------------------------
510050 与 588000 的差别不只是参数数值，而是**状态机形状**：
510050 到期强平、只用 setup（收租）；588000 卖 put 的目的本身就是到期接货、
只认 cd13。用「参数表 + 开关」表达会让两套状态机混在同一份判定里，
所以这里用离散 profile 整包描述，判定代码只读 profile 给定的字段。

本模块**不含任何计算**：只做「查表 + 把 profile 覆盖到 :class:`PaperParams`
+ 给出该 profile 的出场规则列表」。三条约束都在这里集中，改动可审计。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:                      # pragma: no cover - 仅类型用，避免循环导入
    from .paper_strategy import PaperParams

# 入场信号引擎：buy9 = 买9 首穿（默认）；cd13 = 买 countdown 完成 13；
# buy9_or_cd13 = 两条任一（现货 TD 的 entry_countdown 口径）。
SIGNALS: tuple[str, ...] = ("buy9", "cd13", "buy9_or_cd13")
# 选档口径：distance = 虚值 ≥min_distance_pct（默认）；delta = |Δ| 落在带宽内。
PICK_MODES: tuple[str, ...] = ("distance", "delta")


@dataclass(frozen=True)
class SymbolProfile:
    """一个标的的整包规则。字段留 None = 跟随共享层（:class:`PaperParams`）。"""

    name: str
    label: str
    signal: str = "buy9"
    pick_mode: str = "distance"
    # 选档（None = 跟随共享层）
    min_distance_pct: float | None = None
    band_pct: float | None = None
    delta_target: float | None = None
    delta_band: float | None = None
    # 到期窗口（None = 跟随共享层）
    min_dte: int | None = None
    max_dte: int | None = None
    # 每标的额度（None = 跟随共享层）
    max_per_underlying: int | None = None
    # 出场族（None = 用调用方给的臂）；accept_assignment=True ⇒ 去掉 DTE 强平
    exit_arm: str | None = None
    accept_assignment: bool = False

    def __post_init__(self) -> None:
        if self.signal not in SIGNALS:
            raise ValueError(
                f"profile {self.name!r} 的 signal={self.signal!r} 非法，可选："
                + " / ".join(SIGNALS))
        if self.pick_mode not in PICK_MODES:
            raise ValueError(
                f"profile {self.name!r} 的 pick_mode={self.pick_mode!r} 非法，可选："
                + " / ".join(PICK_MODES))
        if self.pick_mode == "delta":
            if self.delta_target is None or self.delta_band is None:
                raise ValueError(
                    f"profile {self.name!r} 用 delta 选档，必须同时给 "
                    f"delta_target 与 delta_band（不做隐式默认，防止静默换口径）")
            if not (0 < float(self.delta_target) < 1):
                raise ValueError(
                    f"profile {self.name!r} 的 delta_target={self.delta_target} 须在 (0,1)")
            if not (0 <= float(self.delta_band) < 1):
                raise ValueError(
                    f"profile {self.name!r} 的 delta_band={self.delta_band} 须在 [0,1)")
        if self.accept_assignment and self.exit_arm is None:
            # 接货持有 = 时间维度的结构性退出被去掉；此时必须显式给臂，
            # 否则「用调用方的臂 + 悄悄去掉 DTE 强平」会让结果无法归因。
            raise ValueError(
                f"profile {self.name!r} 标了 accept_assignment，必须显式给 exit_arm")


# 默认 profile：**与 P1.6 之前完全一致**（买9 + 虚值 ≥5% + 止盈 50% / DTE≤5 强平）。
DEFAULT_PROFILE = SymbolProfile(
    name="default", label="默认（买9 + 虚值 ≥5% + 止盈 50% / DTE≤5 强平）")

# 离散 profile 表：**先验定义**，新增要预注册 + 反证条件（禁止从回放结果里挑）。
PROFILES: dict[str, SymbolProfile] = {
    # 510050 现值（收租基本盘）：口径与默认一致，只是显式登记便于页面显示与归因。
    "rent_low_vol": SymbolProfile(
        name="rent_low_vol",
        label="收租 · 510050（买9 + 虚值 ≥5% + 止盈 50% / DTE≤5 强平）",
    ),
    # 588000：cd13-only + |Δ|0.15±0.05 + **到期接货持有**（不执行 DTE 强平）。
    # 定位 = 卖 put → 到期接货 → 转现货长期持有（docs §33.76/§33.84），
    # 不是赚权利金差价，所以不能被 DTE≤5 强平提前打掉。
    "high_vol_cd13": SymbolProfile(
        name="high_vol_cd13",
        label="高波动 · 588000（cd13 + |Δ|0.15±0.05 + 到期接货）",
        signal="cd13",
        pick_mode="delta",
        delta_target=0.15,
        delta_band=0.05,
        exit_arm="A",
        accept_assignment=True,
    ),
    # B1-A（三标的同规则）：买9 + |Δ|0.25±0.04，其余全部跟随共享层。
    # 2026-12-01 用户留了「|Δ| 改 0.20」的待裁决项 —— 冻结值是 0.25，
    # 要改必须显式改这里并递增 rule_version，不在回放里临时覆盖。
    "b1a": SymbolProfile(
        name="b1a",
        label="B1-A（买9 + |Δ|0.25±0.04）",
        pick_mode="delta",
        delta_target=0.25,
        delta_band=0.04,
    ),
}


def resolve(name: Any) -> SymbolProfile:
    """profile 名 → profile（空 = 默认）；未知名 fail-closed 并列出可选值。"""
    key = str(name or "").strip()
    if not key:
        return DEFAULT_PROFILE
    p = PROFILES.get(key)
    if p is None:
        raise ValueError(
            f"未知 profile {key!r}；可选：" + " / ".join(sorted(PROFILES))
            + "（或留空 = 默认）")
    return p


def profile_of(symbol: str, params: "PaperParams | None") -> SymbolProfile:
    """按 ``params.profile_map`` 取该标的的 profile；未登记 = 默认 profile。"""
    mapping = dict(getattr(params, "profile_map", None) or {})
    return resolve(mapping.get(str(symbol)))


def apply_to(params: "PaperParams", profile: SymbolProfile) -> "PaperParams":
    """把 profile 的**非 None** 字段覆盖到参数上，返回新的参数对象。

    共享层字段（资金池、总额度、费率、乘数、担保口径）不在这里出现 ——
    结构性保证「profile 改不到共享层」。
    """
    changes: dict[str, Any] = {}
    for key in ("min_distance_pct", "band_pct", "delta_target", "delta_band",
                "min_dte", "max_dte", "max_per_underlying"):
        v = getattr(profile, key)
        if v is not None:
            changes[key] = v
    changes["pick_mode"] = profile.pick_mode
    out = replace(params, **changes)
    return out


def rules_for_profile(arm: str, profile: SymbolProfile) -> list[str]:
    """该 profile 的出场规则列表：臂 → 规则，``accept_assignment`` 去掉 DTE 强平。"""
    from .exit_rules import rules_for_arm      # 延迟导入，避免模块级互相依赖

    names = rules_for_arm(profile.exit_arm or arm)
    if profile.accept_assignment:
        names = [n for n in names if n != "dte_force"]
        if not names:
            raise ValueError(
                f"profile {profile.name!r} 去掉 DTE 强平后没有剩余出场规则 "
                f"（臂 {profile.exit_arm or arm}）—— 请显式指定带止盈的臂")
    return names


def needs_countdown(profile: SymbolProfile) -> bool:
    """该 profile 是否要 countdown 列（cd13 通路）。"""
    return profile.signal in ("cd13", "buy9_or_cd13")


def needs_delta(profile: SymbolProfile) -> bool:
    """该 profile 是否要链行带 delta（|Δ| 选档）。"""
    return profile.pick_mode == "delta"


def parse_map(text: Any) -> dict[str, str]:
    """把 ``510050.SH=rent_low_vol, 588000.SH=high_vol_cd13`` 解析成映射。

    兼容换行 / 分号 / 中文逗号分隔；空文本 = 空映射（= 全部走默认 profile）。
    未登记 profile、缺 ``=``、空标的都要 fail-closed 报错 —— 静默忽略会让
    用户以为切到了某档、实际还在跑默认口径。
    """
    s = str(text or "")
    for ch in ("\n", "\r", ";", "；", "，"):
        s = s.replace(ch, ",")
    out: dict[str, str] = {}
    for part in s.split(","):
        item = part.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"profile 绑定要写成 标的=profile 名（收到 {item!r}）")
        sym, name = (x.strip() for x in item.split("=", 1))
        if not sym or not name:
            raise ValueError(f"profile 绑定的标的名与 profile 名都不能为空（{item!r}）")
        out[sym.upper()] = resolve(name).name
    return out


def snapshot(symbol: str, params: "PaperParams | None") -> dict:
    """落盘/展示用的 profile 快照（可复现：谁、用哪档、覆盖了哪些字段）。"""
    prof = profile_of(symbol, params)
    eff = apply_to(params, prof) if params is not None else None
    keys = ("pick_mode", "min_distance_pct", "band_pct", "delta_target",
            "delta_band", "min_dte", "max_dte", "max_per_underlying")
    return {
        "symbol": str(symbol),
        "profile": prof.name,
        "label": prof.label,
        "signal": prof.signal,
        "exit_arm": prof.exit_arm,
        "accept_assignment": bool(prof.accept_assignment),
        "rules": rules_for_profile(prof.exit_arm or "A", prof),
        **{k: (getattr(eff, k, None) if eff is not None else getattr(prof, k, None))
           for k in keys},
    }


__all__ = [
    "DEFAULT_PROFILE", "PICK_MODES", "PROFILES", "SIGNALS", "SymbolProfile",
    "apply_to", "needs_countdown", "needs_delta", "parse_map", "profile_of",
    "resolve", "rules_for_profile", "snapshot",
]
