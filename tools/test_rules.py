# -*- coding: utf-8 -*-
"""规则引擎与旧版硬编码公式的对拍测试 + 自定义档位/规则测试。

运行：python tools/test_rules.py
"""
import sys
from math import ceil
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP))

import billing  # noqa: E402
import gsettings  # noqa: E402
import rules as R  # noqa: E402


def old_count(tier: str, seconds: float):
    """旧版 1.8.8 的硬编码公式（对照基准）。"""
    if seconds is None or seconds <= 0:
        return 0
    t = float(seconds)
    if tier == "高剪":
        if t <= 180.0:
            return max(1, int(ceil(t / 90.0 - 1e-9)))
        return round((2.0 + 0.5 * int(ceil((t - 180.0) / 90.0 - 1e-9))) * 2) / 2
    if tier in ("中剪", "普剪"):
        if t <= 120.0:
            return 1
        if t <= 180.0:
            return 1 + int(ceil((t - 120.0) / 60.0 - 1e-9))
        return round((2.0 + 0.5 * int(ceil((t - 180.0) / 60.0 - 1e-9))) * 2) / 2
    raise ValueError(tier)


def main():
    failures = 0
    # 默认三档：0.25 秒一组，覆盖 0 ~ 2 小时
    ts = []
    x = 0.0
    while x <= 7200.0:
        ts.append(round(x, 3))
        x += 0.25
    for tier in ("高剪", "中剪", "普剪"):
        for t in ts:
            want = old_count(tier, t) if t > 0 else 0
            if isinstance(want, float) and abs(want - round(want)) < 1e-9:
                want = int(round(want))
            got = billing.count_for(tier, t)
            if float(got) != float(want):
                failures += 1
                if failures <= 20:
                    print(f"FAIL {tier} t={t}: got={got} want={want}")
    # 旧 RULE 类型兼容
    for t in (1, 30, 90, 120, 121, 180, 181, 240, 300, 600):
        for typ in ("mid", "high"):
            got = billing.count_for_rule("普剪", t, {"type": typ})
            want = old_count("中剪" if typ == "mid" else "高剪", t)
            if float(got) != float(want):
                failures += 1
                print(f"FAIL alias {typ} t={t}: got={got} want={want}")
        if billing.count_for_rule("普剪", t, {"type": "fixed", "value": 3}) != 3:
            failures += 1
            print(f"FAIL fixed t={t}")
        want = max(1, int(ceil(t / 100.0 - 1e-9)))
        if billing.count_for_rule("普剪", t, {"type": "seconds", "value": 100}) != want:
            failures += 1
            print(f"FAIL seconds t={t}")

    # 自定义档位 + 规则：改配置后 count_for 立即生效
    st = gsettings.default_settings()
    st["tiers"] = [
        {"name": "A档", "enabled": True, "weight": 2, "order": 0,
         "rule": {"type": "per_seconds", "seconds": 60}},
        {"name": "B档", "enabled": True, "weight": 1, "order": 1,
         "rule": {"type": "fixed", "count": 2}},
    ]
    st["options"]["count_step"] = 1
    gsettings.apply(st)
    assert billing.TIERS == ["A档", "B档"], billing.TIERS
    assert billing.count_for("A档", 61) == 2, billing.count_for("A档", 61)
    assert billing.count_for("A档", 120) == 2
    assert billing.count_for("B档", 999) == 2
    assert billing.norm_count(2.6) == 3
    # 未知档位不抛错
    assert billing.count_for("不存在档位", 100) >= 0

    # 规则校验
    assert R.validate_rule({"type": "segmented", "segments": []}) != ""
    assert R.validate_rule(R.rule_high()) == ""
    assert R.validate_rule({"type": "per_seconds", "seconds": 0}) != ""
    assert R.validate_rule({"type": "fixed", "count": 2}) == ""
    assert R.validate_rule({"type": "segmented", "segments": [
        {"mode": "flat", "until": 100, "count": 1},
        {"mode": "per", "until": None, "per": 60, "step": 0.5}]}) == ""
    # 多段规则手算校验：0-100 固定1；100-160 每60s+1；超过160 每30s+0.5
    rule = {"type": "segmented", "segments": [
        {"mode": "flat", "until": 100, "count": 1},
        {"mode": "per", "until": 160, "per": 60, "step": 1},
        {"mode": "per", "until": None, "per": 30, "step": 0.5}]}
    checks = {50: 1, 100: 1, 101: 2, 160: 2, 161: 2.5, 190: 2.5, 191: 3.0}
    for t, want in checks.items():
        got = R.eval_rule(rule, t)
        if abs(got - want) > 1e-9:
            failures += 1
            print(f"FAIL custom seg t={t}: got={got} want={want}")
    # 精度 0.1
    gsettings.apply({"tiers": [{"name": "单档", "rule": {"type": "per_seconds", "seconds": 100}}],
                     "options": {"count_step": 0.5}})
    assert billing.count_for("单档", 101) == 2
    # 恢复默认，避免污染后续 import 的模块状态
    gsettings.apply(gsettings.default_settings())
    print("FAILURES:", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
