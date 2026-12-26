# -*- coding: utf-8 -*-
"""计条规则引擎（纯函数，可单测，不依赖 UI / 存储）。

一条规则 = dict，支持三种 type：

1) segmented（分段累加，默认档位规则用这个）
   {"type": "segmented", "segments": [
       {"mode": "flat", "until": 120, "count": 1},          # 0 < t <= 120：固定 1 条
       {"mode": "per", "until": 180, "per": 60, "step": 1},  # 120 < t <= 180：每 60 秒 +1
       {"mode": "per", "until": None, "per": 60, "step": 0.5} # 超过 180：每 60 秒 +0.5
   ]}
   段区间左开右闭：(开始, until]；until=None 表示直到无穷（最后一段）。
   每段只按超出段起点的部分计算；per 段向上取整（不足一个 per 也算一份）。
   边界：t 恰为段终点时归入该段（整分整秒算上一档）。

2) per_seconds：每 X 秒 1 条（向上取整），取整条：{"type":"per_seconds","seconds":90}
3) fixed：每单固定 N 条：{"type":"fixed","count":2}

旧版客户群规则的别名（groups.json 的 countRule.type）：
   default -> 按档位规则；mid / high -> 内置中剪/高剪预设；fixed / seconds -> 同上 fixed / per_seconds（value 字段）。
"""
from math import ceil

MAX_SEGMENTS = 8
MAX_SECONDS = 36000.0  # 单条成片最长按 10 小时算


def rule_high() -> dict:
    return {"type": "segmented", "segments": [
        {"mode": "per", "until": 180.0, "per": 90.0, "step": 1.0},
        {"mode": "per", "until": None, "per": 90.0, "step": 0.5},
    ]}


def rule_mid() -> dict:
    return {"type": "segmented", "segments": [
        {"mode": "flat", "until": 120.0, "count": 1.0},
        {"mode": "per", "until": 180.0, "per": 60.0, "step": 1.0},
        {"mode": "per", "until": None, "per": 60.0, "step": 0.5},
    ]}


def preset(name: str):
    n = str(name or "").strip().lower()
    if n == "high":
        return rule_high()
    if n == "mid":
        return rule_mid()
    return None


def _num(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except Exception:
        return default


def _fname(v):
    """数值显示：2.0 -> '2'，1.5 -> '1.5'。"""
    try:
        f = float(v)
    except Exception:
        return "0"
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return ("%.3f" % f).rstrip("0").rstrip(".")


def normalize_rule(rule) -> dict:
    """把规则整理成标准形态（补默认值、转 float）；无法识别按 mid 预设兜底。"""
    if isinstance(rule, str):
        return preset(rule) or rule_mid()
    if not isinstance(rule, dict):
        return rule_mid()
    typ = str(rule.get("type") or "segmented").strip().lower()
    if typ in ("default", "none", ""):
        return rule_mid()
    if typ == "mid":
        return rule_mid()
    if typ == "high":
        return rule_high()
    if typ == "fixed":
        n = _num(rule.get("count", rule.get("value")), 1)
        return {"type": "fixed", "count": max(1.0, float(n))}
    if typ in ("per_seconds", "seconds"):
        s = _num(rule.get("seconds", rule.get("value")), 0)
        return {"type": "per_seconds", "seconds": s}
    if typ == "segmented":
        out = []
        for seg in (rule.get("segments") or []):
            if not isinstance(seg, dict):
                continue
            mode = str(seg.get("mode") or "per").strip().lower()
            until = seg.get("until")
            until = None if until in (None, "") else _num(until, None)
            if mode == "flat":
                out.append({"mode": "flat", "until": until,
                            "count": _num(seg.get("count"), 1.0)})
            else:
                out.append({"mode": "per", "until": until,
                            "per": _num(seg.get("per"), 60.0),
                            "step": _num(seg.get("step"), 1.0)})
        return {"type": "segmented", "segments": out}
    return rule_mid()


def validate_rule(rule) -> str:
    """校验规则；合法返回空字符串，否则返回中文原因。"""
    if not isinstance(rule, dict):
        return "规则必须是对象"
    typ = str(rule.get("type") or "segmented").strip().lower()
    if typ in ("fixed",):
        n = _num(rule.get("count", rule.get("value")), None)
        if n is None or n < 1 or n > 100:
            return "固定条数需在 1 ~ 100 之间"
        return ""
    if typ in ("per_seconds", "seconds"):
        s = _num(rule.get("seconds", rule.get("value")), None)
        if s is None or s <= 0 or s > MAX_SECONDS:
            return f"每 X 秒 1 条：秒数需在 0 ~ {int(MAX_SECONDS)} 之间"
        return ""
    if typ in ("mid", "high"):
        return ""
    if typ != "segmented":
        return f"未知规则类型：{typ}"
    segs = rule.get("segments")
    if not isinstance(segs, list) or not segs:
        return "至少需要 1 个分段"
    if len(segs) > MAX_SEGMENTS:
        return f"分段最多 {MAX_SEGMENTS} 段"
    prev = 0.0
    for i, seg in enumerate(segs, 1):
        if not isinstance(seg, dict):
            return f"第 {i} 段格式不对"
        mode = str(seg.get("mode") or "per").strip().lower()
        until = seg.get("until")
        if i < len(segs):
            if until in (None, ""):
                return f"第 {i} 段不是最后一段，必须填写结束秒数"
            until = _num(until, None)
            if until is None or until <= prev:
                return f"第 {i} 段结束秒数必须大于上一段（需 > {_fname(prev)} 秒）"
            if until > MAX_SECONDS:
                return f"第 {i} 段结束秒数不能超过 {int(MAX_SECONDS)}"
        else:
            if until not in (None, ""):
                until = _num(until, None)
                if until is None or until <= prev:
                    return f"第 {i} 段结束秒数必须大于上一段（需 > {_fname(prev)} 秒）"
        if mode == "flat":
            c = _num(seg.get("count"), None)
            if c is None or c < 0 or c > 100:
                return f"第 {i} 段固定条数需在 0 ~ 100 之间"
        elif mode == "per":
            per = _num(seg.get("per"), None)
            step = _num(seg.get("step"), None)
            if per is None or per <= 0:
                return f"第 {i} 段「每 N 秒」必须大于 0"
            if step is None or step <= 0 or step > 100:
                return f"第 {i} 段「每次加几条」需在 0 ~ 100 之间"
        else:
            return f"第 {i} 段模式只能是固定条数(flat)或按秒累加(per)"
        if until not in (None, ""):
            prev = _num(until, prev)
    return ""


def eval_rule(rule, seconds) -> float:
    """按规则计算条数（未做精度归一化，归一化由调用方 billing.norm_count 负责）。"""
    if seconds is None:
        return 0
    try:
        t = float(seconds)
    except Exception:
        return 0
    if t <= 0:
        return 0
    if t > MAX_SECONDS:
        t = MAX_SECONDS
    r = normalize_rule(rule)
    typ = r.get("type")
    if typ == "fixed":
        return max(1.0, float(r.get("count") or 1))
    if typ == "per_seconds":
        sec = float(r.get("seconds") or 0)
        if sec <= 0:
            return 0.0
        return float(max(1, int(ceil(t / sec - 1e-9))))
    if typ == "segmented":
        total = 0.0
        start = 0.0
        for seg in (r.get("segments") or []):
            until = seg.get("until")
            end = None if until is None else float(until)
            if end is not None and t <= start:
                break
            hi = t if end is None else min(t, end)
            x = hi - start
            if x > 0:
                if seg.get("mode") == "flat":
                    total += float(seg.get("count") or 0)
                else:
                    per = float(seg.get("per") or 0)
                    step = float(seg.get("step") or 0)
                    if per > 0 and step > 0:
                        total += step * int(ceil(x / per - 1e-9))
            if end is None or t <= end:
                break
            start = end
        return total
    return 0.0


def rule_text(rule) -> str:
    """可读描述（设置页/提示用）。"""
    if not rule:
        return "按档位规则（默认）"
    if isinstance(rule, str):
        p = preset(rule)
        if p is None:
            return "按档位规则（默认）"
        rule = p
    r = normalize_rule(rule)
    typ = r.get("type")
    if typ == "fixed":
        return f"每单固定 {_fname(r.get('count'))} 条（不看时长）"
    if typ == "per_seconds":
        return f"每 {_fname(r.get('seconds'))} 秒 1 条（向上取整）"
    parts = []
    start = 0.0
    for i, seg in enumerate(r.get("segments") or []):
        until = seg.get("until")
        last = (i == len(r.get("segments") or []) - 1)
        if last and until is None:
            span = f"超过 {_fname(start)} 秒"
            tail = ""
        else:
            span = f"{_fname(start)} ~ {_fname(until)} 秒"
            tail = ""
        if seg.get("mode") == "flat":
            parts.append(f"{span}：固定 {_fname(seg.get('count'))} 条{tail}")
        else:
            per, step = _fname(seg.get("per")), _fname(seg.get("step"))
            if last and until is None:
                parts.append(f"{span}：每 {per} 秒 +{step} 条（向上取整）")
            else:
                parts.append(f"{span}：每 {per} 秒 {step} 条（向上取整）")
        if until not in (None, ""):
            try:
                start = float(until)
            except Exception:
                pass
    return "；".join(parts) if parts else "按档位规则（默认）"
