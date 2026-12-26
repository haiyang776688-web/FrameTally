# -*- coding: utf-8 -*-
"""开源版「全局设置」结构、默认值与规范化。

存储位置：共享盘 `_系统/settings.json`（由 store.load_settings / save_settings 读写）。
全局设置对所有终端生效：档位、计条规则、称谓、统计口径、备份、检测开关等。
每台电脑自己的路径/热键/窗口位置仍存在本机 data/config.json。
"""
import copy

import billing
import i18n
import rules as rule_engine

DEFAULT_OPTIONS = {
    # 条数精度：1 / 0.5 / 0.25 / 0.1
    "count_step": 0.5,
    # 内容检测（二维码 / 手机号 / 车牌）：开源版默认关闭，由管理员按需启用
    "detect_enabled": False,
    "detect_fps": 0.5,
    "detect_mode": "manual",           # auto / manual
    # 自动备份（_系统 下打包 zip，保留份数）
    "auto_backup": True,
    "backup_keep": 7,
    "backup_interval_days": 1,
    # 统计口径：lock = 按确认锁定日归月（默认）；submit = 按提交日归月
    "month_by": "lock",
    # 套餐期换算：1 个月按多少天
    "period_month_days": 30,
    # 剪辑师本地工作目录模板（占位：{month} {month2} {date} {folder}）
    "local_dir_template": "{month}月/{date}/{folder}",
}

DEFAULT_TERMS = dict(billing.DEFAULT_TERMS)

_ACTIVE = None


def default_settings() -> dict:
    return {
        "version": 1,
        "tiers": billing.default_tiers(),
        "terms": dict(DEFAULT_TERMS),
        "options": copy.deepcopy(DEFAULT_OPTIONS),
    }


def _as_int(v, default, lo, hi):
    try:
        n = int(float(v))
    except Exception:
        return default
    return max(lo, min(hi, n))


def _as_float(v, default, lo, hi):
    try:
        f = float(v)
    except Exception:
        return default
    return max(lo, min(hi, f))


def _color(v, default="#2563eb"):
    s = str(v or "").strip()
    if len(s) == 7 and s.startswith("#"):
        try:
            int(s[1:], 16)
            return s.lower()
        except Exception:
            pass
    return default


def normalize_terms(raw) -> dict:
    out = dict(DEFAULT_TERMS)
    if isinstance(raw, dict):
        for k in out:
            v = str(raw.get(k) or "").strip()
            if v:
                out[k] = v[:12]
    return out


def normalize_tiers(raw) -> list:
    """整理档位列表：去重、补默认、保证至少一个启用档位、限制数量。"""
    out = []
    seen = set()
    if isinstance(raw, list):
        for i, it in enumerate(raw):
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()[:20]
            if not name or name in seen:
                continue
            seen.add(name)
            rule = rule_engine.normalize_rule(it.get("rule")) if it.get("rule") else rule_engine.rule_mid()
            if rule_engine.validate_rule(rule):
                rule = rule_engine.rule_mid()
            try:
                weight = float(it.get("weight", 1))
            except Exception:
                weight = 1.0
            if weight < 0:
                weight = 0.0
            if weight > 99:
                weight = 99.0
            hint = str(it.get("hint") or "").strip() or rule_engine.rule_text(rule)
            out.append({
                "name": name,
                "enabled": bool(it.get("enabled", True)),
                "order": i,
                "color": _color(it.get("color"), "#2563eb"),
                "weight": weight,
                "hint": hint,
                "rule": rule,
            })
    if not out:
        out = billing.default_tiers()
        for i, t in enumerate(out):
            t["order"] = i
    if len(out) > 12:
        out = out[:12]
    if not any(t.get("enabled") for t in out):
        out[0]["enabled"] = True
    for i, t in enumerate(out):
        t["order"] = i
    return out


def normalize_options(raw) -> dict:
    out = copy.deepcopy(DEFAULT_OPTIONS)
    if isinstance(raw, dict):
        step = _as_float(raw.get("count_step"), 0.5, 0.1, 1.0)
        out["count_step"] = step if step in (1.0, 0.5, 0.25, 0.1) else 0.5
        out["detect_enabled"] = bool(raw.get("detect_enabled", out["detect_enabled"]))
        out["detect_fps"] = _as_float(raw.get("detect_fps"), 0.5, 0.2, 5.0)
        out["detect_mode"] = "auto" if str(raw.get("detect_mode") or "") == "auto" else "manual"
        out["auto_backup"] = bool(raw.get("auto_backup", out["auto_backup"]))
        out["backup_keep"] = _as_int(raw.get("backup_keep"), 7, 1, 60)
        out["backup_interval_days"] = _as_int(raw.get("backup_interval_days"), 1, 1, 30)
        out["month_by"] = "submit" if str(raw.get("month_by") or "") == "submit" else "lock"
        out["period_month_days"] = _as_int(raw.get("period_month_days"), 30, 1, 366)
        tpl = str(raw.get("local_dir_template") or "").strip()
        if tpl and ("{folder}" in tpl or "{date}" in tpl):
            out["local_dir_template"] = tpl[:120]
    return out


def normalize(raw) -> dict:
    """把读到的任意 JSON 规整为合法 settings；缺项全部补默认值。"""
    data = raw if isinstance(raw, dict) else {}
    out = default_settings()
    out["version"] = 1
    out["tiers"] = normalize_tiers(data.get("tiers"))
    out["terms"] = normalize_terms(data.get("terms"))
    out["options"] = normalize_options(data.get("options"))
    return out


def apply(settings: dict):
    """应用到 billing 全局（并记录为当前 ACTIVE）。"""
    global _ACTIVE
    norm = normalize(settings)
    billing.apply_settings(norm)
    _ACTIVE = norm
    try:
        i18n.set_terms(norm.get("terms") or {})
    except Exception:
        pass
    return norm


def active() -> dict:
    if _ACTIVE is None:
        return default_settings()
    return _ACTIVE


def option(name: str, default=None):
    v = active().get("options", {}).get(name, default)
    return v if v is not None else DEFAULT_OPTIONS.get(name, default)


def term(key: str, default: str = "") -> str:
    return str(active().get("terms", {}).get(key) or billing.DEFAULT_TERMS.get(key, default))
