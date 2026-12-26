# -*- coding: utf-8 -*-
"""折条规则（只算条数，不管计价）。

开源版起：档位、档位绑定的计条规则、折算权重、条数精度均可由管理员在
「管理中心 → 档位与计条规则」里配置（存共享盘 _系统/settings.json）。

内置默认档位：
  高剪：3 分钟内每 90 秒 1 条（ceil(t/90)）；超过 3 分钟后每 90 秒 +0.5 条
  中剪 / 普剪：2 分钟内 1 条；超过 2 分钟后每满 60 秒 +1 条（3:00→2 条）；
              超过 3 分钟后每 60 秒 +0.5 条
边界：左开右闭（整分整秒算上一档）；默认精度 0.5 条。
"""
import copy

import rules as rule_engine

# ---------------------------------------------------------------- 客户群自定义规则（groups.json 的 countRule）
RULE_TYPES = ("default", "mid", "high", "fixed", "seconds")
RULE_LABELS = {
    "default": "按档位规则（在交付/改档时按当前档位绑定的规则计算）",
    "mid": "按内置中剪规则（不看档位：2 分钟内 1 条、每满 60 秒 +1 条至 3 分钟；超过 3 分钟每 60 秒 +0.5 条）",
    "high": "按内置高剪规则（不看档位：每 90 秒 1 条；超过 3 分钟后每 90 秒 +0.5 条）",
    "fixed": "每单固定条数（不看时长）",
    "seconds": "每 X 秒 1 条（向上取整）",
}


def default_tiers() -> list:
    """内置默认档位（开源版内置三档与默认规则）。"""
    return [
        {"name": "高剪", "enabled": True, "order": 0, "color": "#7c3aed", "weight": 3,
         "hint": "3 分钟内每 90 秒 1 条（1:30→1 条，1:31~3:00→2 条）；超过 3 分钟后每 90 秒 +0.5 条",
         "rule": rule_engine.rule_high()},
        {"name": "中剪", "enabled": True, "order": 1, "color": "#2563eb", "weight": 2,
         "hint": "2 分钟内 1 条；之后每满 60 秒 +1 条（3:00→2 条）；超过 3 分钟后每 60 秒 +0.5 条",
         "rule": rule_engine.rule_mid()},
        {"name": "普剪", "enabled": True, "order": 2, "color": "#0891b2", "weight": 1,
         "hint": "2 分钟内 1 条；之后每满 60 秒 +1 条（3:00→2 条）；超过 3 分钟后每 60 秒 +0.5 条",
         "rule": rule_engine.rule_mid()},
    ]


DEFAULT_TERMS = {"owner": "号主", "editor": "剪辑师", "admin": "管理员"}

# 以下模块级变量随 apply_settings() 更新，其它模块直接读取（保持与旧代码 billing.TIERS 等用法兼容）
COUNT_STEP = 0.5
TIERS = [t["name"] for t in default_tiers()]
TIER_INFO = {t["name"]: t for t in default_tiers()}
TIER_HINTS = {t["name"]: t["hint"] for t in default_tiers()}
TIER_COLORS = {t["name"]: t["color"] for t in default_tiers()}
TIER_WEIGHTS = {t["name"]: t["weight"] for t in default_tiers()}
TIER_RULES = {t["name"]: t["rule"] for t in default_tiers()}
ALL_TIER_NAMES = list(TIERS)
TERMS = dict(DEFAULT_TERMS)


def apply_settings(settings: dict):
    """按共享盘 settings 刷新全局档位/规则/精度/称谓（任何页面都可立即读到新值）。"""
    global COUNT_STEP, TIERS, TIER_INFO, TIER_HINTS, TIER_COLORS, TIER_WEIGHTS, TIER_RULES, ALL_TIER_NAMES, TERMS
    s = settings if isinstance(settings, dict) else {}
    raw = s.get("tiers")
    tiers = []
    if isinstance(raw, list) and raw:
        for it in raw:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            rule = rule_engine.normalize_rule(it.get("rule")) if it.get("rule") else rule_engine.rule_mid()
            try:
                weight = float(it.get("weight", 1))
            except Exception:
                weight = 1.0
            try:
                order = int(it.get("order", len(tiers)))
            except Exception:
                order = len(tiers)
            tiers.append({
                "name": name,
                "enabled": bool(it.get("enabled", True)),
                "color": str(it.get("color") or "#2563eb"),
                "weight": weight,
                "hint": str(it.get("hint") or "").strip() or rule_engine.rule_text(rule),
                "rule": rule,
                "order": order,
            })
    if not tiers:
        tiers = default_tiers()
    tiers.sort(key=lambda t: t.get("order", 0))
    enabled = [t["name"] for t in tiers if t.get("enabled", True)]
    if not enabled:  # 至少保留一个启用档位：回退为第一档启用
        tiers[0]["enabled"] = True
        enabled = [tiers[0]["name"]]
    TIERS = enabled
    TIER_INFO = {t["name"]: t for t in tiers}
    ALL_TIER_NAMES = [t["name"] for t in tiers]
    TIER_HINTS = {t["name"]: t["hint"] for t in tiers}
    TIER_COLORS = {t["name"]: t["color"] for t in tiers}
    TIER_WEIGHTS = {t["name"]: t["weight"] for t in tiers}
    TIER_RULES = {t["name"]: t["rule"] for t in tiers}
    opt = s.get("options") if isinstance(s.get("options"), dict) else {}
    try:
        step = float(opt.get("count_step", 0.5))
    except Exception:
        step = 0.5
    COUNT_STEP = step if step in (1.0, 0.5, 0.25, 0.1) else 0.5
    terms = dict(DEFAULT_TERMS)
    if isinstance(s.get("terms"), dict):
        for k in terms:
            v = str(s["terms"].get(k) or "").strip()
            if v:
                terms[k] = v
    TERMS = terms


def norm_count(v):
    """按当前条数精度规范化：整数返回 int，小数返回 float；非法值返回 0。"""
    try:
        f = float(v or 0)
    except Exception:
        return 0
    step = COUNT_STEP if COUNT_STEP > 0 else 0.5
    n = round(f / step) * step
    n = round(n, 6)
    if abs(n - round(n)) < 1e-9:
        return int(round(n))
    return n


def fmt_count(v) -> str:
    """条数显示：2 → '2'；2.5 → '2.5'；不显示多余的 .0。"""
    try:
        f = float(v or 0)
    except Exception:
        f = 0.0
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    s = ("%.2f" % f).rstrip("0").rstrip(".")
    return s or "0"


def fmt_duration(seconds: float) -> str:
    if seconds is None:
        return "--"
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _rule_for(tier: str):
    r = TIER_RULES.get(tier)
    if r is not None:
        return r
    # 未知档位（历史数据/已删档位）：按最后一个启用档位的规则兜底，不抛错
    if TIERS and TIERS[-1] in TIER_RULES:
        return TIER_RULES[TIERS[-1]]
    return rule_engine.rule_mid()


def count_for(tier: str, seconds: float) -> int:
    """按档位绑定的计条规则折算条数（可返回 x.5 条等小数，取决于精度设置）。"""
    if seconds is None:
        return 0
    try:
        if float(seconds) <= 0:
            return 0
    except Exception:
        return 0
    v = rule_engine.eval_rule(_rule_for(tier), seconds)
    return norm_count(v)


def count_for_rule(tier: str, seconds: float, rule: dict = None) -> int:
    """按客户群自定义计条规则折算条数；rule 为空/默认时按该档位绑定的规则。"""
    if seconds is None:
        return 0
    try:
        if float(seconds) <= 0:
            return 0
    except Exception:
        return 0
    if isinstance(rule, str):
        rule = {"type": rule}
    if not isinstance(rule, dict):
        return count_for(tier, seconds)
    t = str(rule.get("type") or "default").strip().lower()
    if t in ("", "default", "none"):
        return count_for(tier, seconds)
    if t == "mid":
        return norm_count(rule_engine.eval_rule(rule_engine.rule_mid(), seconds))
    if t == "high":
        return norm_count(rule_engine.eval_rule(rule_engine.rule_high(), seconds))
    if t == "fixed":
        try:
            n = int(float((rule.get("value") if rule.get("value") is not None else rule.get("count")) or 1))
        except Exception:
            n = 1
        return norm_count(max(1, n))
    if t in ("seconds", "per_seconds"):
        val = rule.get("value") if rule.get("value") is not None else rule.get("seconds")
        try:
            sec = float(val or 0)
        except Exception:
            sec = 0.0
        if sec <= 0:
            return count_for(tier, seconds)
        return norm_count(rule_engine.eval_rule({"type": "per_seconds", "seconds": sec}, seconds))
    # 直接给了一条完整规则（segmented / fixed / per_seconds）
    if t == "segmented":
        return norm_count(rule_engine.eval_rule(rule, seconds))
    return count_for(tier, seconds)


def rule_text(rule: dict) -> str:
    """客户群自定义规则的可读文本（用于设置窗口/提示）。"""
    if not rule:
        return "按档位规则（默认）"
    if isinstance(rule, str):
        rule = {"type": rule}
    t = str(rule.get("type") or "default")
    val = rule.get("value")
    if t == "mid":
        return "按内置中剪规则（不看档位：2 分钟内 1 条、每满 60 秒 +1 条至 3 分钟；超过 3 分钟每 60 秒 +0.5 条）"
    if t == "high":
        return "按内置高剪规则（不看档位：每 90 秒 1 条；超过 3 分钟后每 90 秒 +0.5 条）"
    if t == "fixed":
        return f"每单固定 {int(float(val or 1))} 条"
    if t in ("seconds", "per_seconds"):
        try:
            v = float(val or 0)
        except Exception:
            v = 0
        vs = str(int(v)) if abs(v - int(v)) < 1e-9 else str(v)
        return f"每 {vs} 秒 1 条（向上取整）"
    if t == "segmented":
        return rule_engine.rule_text(rule)
    return "按档位规则（默认）"


def tier_weight(tier: str) -> float:
    """档位折算权重；未知档位按权重 1 兜底。"""
    try:
        return float(TIER_WEIGHTS.get(tier, 1.0))
    except Exception:
        return 1.0


def base_tier_name() -> str:
    """折算基准档位名（最后一个启用档位，默认「普剪」）。"""
    return TIERS[-1] if TIERS else "普剪"


def terms() -> dict:
    return dict(TERMS)


def snapshot() -> dict:
    """当前生效配置快照（便于导出/排查）。"""
    return {
        "tiers": copy.deepcopy([TIER_INFO[n] for n in ALL_TIER_NAMES]),
        "terms": dict(TERMS), "count_step": COUNT_STEP,
    }
