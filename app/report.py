# -*- coding: utf-8 -*-
"""统计表 + Excel 导出（开源版：档位列按当前档位设置动态生成）。

表1 剪辑师月总数：按「确认锁定日」归月（可经全局设置改为按提交日）；含号主自剪。
表 1-B 剪辑师当日剪辑条数：按首次交片日归日；按档位折算权重合计为「折算{基准档位}条数」。
表2 客户群累计（截至某日）：从上线起累计；同一客户群复购继续累加，本期=最新一期合同。
"""
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import billing
import gsettings
from billing import norm_count


def _lock_date(o: dict):
    s = o.get("lockedAt") or ""
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except Exception:
        return None


def _sub_date(o: dict):
    s = o.get("submittedAt") or ""
    try:
        return date.fromisoformat(s[:10])
    except Exception:
        return None


def _month_date(o: dict):
    """按全局口径取归月日期：lock=锁定日（默认）；submit=提交日。"""
    if str(gsettings.option("month_by", "lock")) == "submit":
        return _sub_date(o) or _lock_date(o)
    return _lock_date(o)


def _first_submit_date(o: dict):
    """订单「首次交片日」：最早一版成片的提交日期（v001.createdAt），兼容事件流与 submittedAt。

    用于表 1-B / 按人明细归日：返修重交 / 今天改档不把昨天提交的单挪到今天（只认第一次交片那天）。
    v2.0 起 load_order 旧版本只放懒加载占位（没有 createdAt）：遇占位时直接读订单目录里
    最早版本的 v*.json 取 createdAt（每个多版本单只多读 1 个小文件），避免把首次交片日算成最后一版。
    """
    cands = []
    has_lazy = False
    for v in (o.get("versions") or []):
        if isinstance(v, dict):
            if v.get("_lazy"):
                has_lazy = True
                continue
            s = str(v.get("createdAt") or "").strip()
            if len(s) >= 10:
                try:
                    cands.append(date.fromisoformat(s[:10]))
                except Exception:
                    pass
    if has_lazy:
        try:
            d = Path(str(o.get("dir") or ""))
            if str(d) and d.is_dir():
                for f in sorted(d.glob("v[0-9][0-9][0-9].json")):
                    try:
                        rec = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    s = str((rec or {}).get("createdAt") or "").strip()
                    if len(s) >= 10:
                        try:
                            cands.append(date.fromisoformat(s[:10]))
                            break
                        except Exception:
                            continue
        except Exception:
            pass
    if not cands:
        for ev in (o.get("events") or []):
            if isinstance(ev, dict) and ev.get("type") == "submit":
                s = str(ev.get("ts") or "").strip()
                if len(s) >= 10:
                    try:
                        cands.append(date.fromisoformat(s[:10]))
                    except Exception:
                        pass
    if cands:
        return min(cands)
    return _sub_date(o)


def tier_names(orders=None) -> list:
    """统计用档位列：当前所有已配置档位（含禁用，保证历史不丢）+ 订单里出现的未知档位。"""
    names = list(billing.ALL_TIER_NAMES or billing.TIERS)
    for o in (orders or []):
        t = str(o.get("lockedTier") or o.get("tier") or "").strip()
        if t and t not in names:
            names.append(t)
    return names


def editor_month_table(orders, year: int, month: int):
    """返回 (headers, rows)。rows 为 list[dict]。待确认/已退回按提交日归月。"""
    tiers = tier_names(orders)

    def _blank(person, o):
        r = {
            "name": person, "身份": "号主自剪" if o.get("source") == "owner_self" else "剪辑师",
            "成片数": 0, "条数": 0,
            "其中号主自剪": 0, "剪辑交付": 0,
            "待确认单数": 0, "待确认条数": 0, "已退回单数": 0, "已退回条数": 0,
        }
        for t in tiers:
            r[t + "条数"] = 0
        return r

    rows = {}
    for o in orders:
        ld = _month_date(o)
        if ld and ld.year == year and ld.month == month and o.get("status") == "locked":
            person = o.get("editor") or o.get("owner") or "未知"
            r = rows.setdefault(person, _blank(person, o))
            if r["身份"] != ("号主自剪" if o.get("source") == "owner_self" else "剪辑师"):
                r["身份"] = "剪辑师 + 自剪"
            r["成片数"] += 1
            lcnt = float(o.get("lockedCount") or 0)
            r["条数"] += lcnt
            tier = str(o.get("lockedTier") or o.get("tier") or "").strip()
            if tier in tiers:
                r[tier + "条数"] += lcnt
            if o.get("source") == "owner_self":
                r["其中号主自剪"] += lcnt
            else:
                r["剪辑交付"] += lcnt
        # 待确认 / 已退回（按提交日归月）
        sd = _sub_date(o)
        if o.get("status") in ("pending", "returned") and sd and sd.year == year and sd.month == month:
            person = o.get("editor") or o.get("owner") or "未知"
            r = rows.setdefault(person, _blank(person, o))
            if o.get("status") == "pending":
                r["待确认单数"] += 1
                r["待确认条数"] += float(o.get("count") or 0)
            else:
                r["已退回单数"] += 1
                r["已退回条数"] += float(o.get("count") or 0)
    out = []
    for r in rows.values():
        r["人员"] = r["name"]
        r["本月成片数"] = r["成片数"]
        r["本月条数"] = r["条数"]
        out.append(r)
    out.sort(key=lambda r: (-r["条数"], -r["成片数"], r["name"]))
    headers = ["人员", "身份", "本月成片数", "本月条数"] + [t + "条数" for t in tiers] + [
        "其中号主自剪", "剪辑交付", "待确认单数", "待确认条数", "已退回单数", "已退回条数"]
    return headers, out


def filter_editor_rows(rows, editor_name: str):
    """剪辑师视角：表1只保留当前登录剪辑师本人的行（号主传空返回全部）。"""
    name = (editor_name or "").strip()
    if not name:
        return list(rows or [])
    return [r for r in (rows or []) if (r.get("人员") or "") == name]


def scope_data(orders, groups_data, role: str, who: str):
    """按当前登录身份限定统计范围（统计页/导出共用，避免把其他号主的数据混在一起）。

    返回 (orders, groups_data, scope)：
      - owner：只保留归属当前号主的订单（order.owner；为空时按 groupKey 所属客户群的 owner 兜底），
               客户群只保留当前号主的客户群及这些订单涉及的客户群；
      - editor：只保留当前剪辑师本人交付的订单（不含号主自剪），
                客户群只保留本人有已锁定单的客户群；
      - 其他身份：原样返回。
    scope = {"owner_scope": 号主名, "filter_editor": 剪辑师名}（不适用时为空字符串）。
    """
    role = str(role or "").strip()
    who = str(who or "").strip()
    orders = list(orders or [])
    groups_data = groups_data if isinstance(groups_data, dict) else {}
    groups_all = groups_data.get("groups") or {}
    if not isinstance(groups_all, dict):
        groups_all = {}
    scope = {"owner_scope": "", "filter_editor": ""}
    if not who or role not in ("owner", "editor"):
        return orders, groups_data, scope

    def _gowner(gk):
        g = groups_all.get(gk)
        return str((g or {}).get("owner") or "").strip() if isinstance(g, dict) else ""

    def _pack(keys):
        out = dict(groups_data)
        out["groups"] = {k: v for k, v in groups_all.items() if k in keys}
        hg = out.get("hiddenGroups")
        if isinstance(hg, dict):
            out["hiddenGroups"] = {k: v for k, v in hg.items() if k in keys}
        return out

    if role == "owner":
        kept = []
        for o in orders:
            if not isinstance(o, dict):
                continue
            gk = str(o.get("groupKey") or "").strip()
            ow = str(o.get("owner") or "").strip() or _gowner(gk)
            if ow == who:
                kept.append(o)
        keys = {k for k, g in groups_all.items()
                if isinstance(g, dict) and str(g.get("owner") or "").strip() == who}
        keys.update(str(o.get("groupKey") or "").strip() for o in kept if str(o.get("groupKey") or "").strip())
        scope["owner_scope"] = who
        return kept, _pack(keys), scope

    # editor
    kept = [o for o in orders if isinstance(o, dict)
            and str(o.get("editor") or "").strip() == who
            and o.get("source") != "owner_self"]
    keys = {str(o.get("groupKey") or "").strip() for o in kept
            if o.get("status") == "locked" and str(o.get("groupKey") or "").strip()}
    scope["filter_editor"] = who
    return kept, _pack(keys), scope


def editor_daily_table(orders, day):
    """表 1-B 剪辑师当日剪辑条数：按「首次交片日」= day 的已锁定单。

    最终条数按各档位折算权重合计（默认权重：高剪=3、中剪=2、普剪=1，以最后一个档位为基准），
    按条数（含小数）折算，例如高剪 2.5 条 × 3 = 7.5 条。
    """
    tiers = tier_names(orders)
    base = billing.base_tier_name()
    base_col = f"折算{base}条数"

    def _blank(person):
        r = {"人员": person, "身份": "", "成片数": 0, base_col: 0}
        for t in tiers:
            r[t + "条数"] = 0
        return r

    rows = {}
    for o in orders:
        if o.get("status") != "locked":
            continue
        fd = _first_submit_date(o)
        if not fd or fd != day:
            continue
        person = (o.get("editor") or o.get("owner") or "未知").strip() or "未知"
        r = rows.setdefault(person, _blank(person))
        ident = "号主自剪" if o.get("source") == "owner_self" else "剪辑师"
        if not r["身份"]:
            r["身份"] = ident
        elif r["身份"] != ident:
            r["身份"] = "剪辑师 + 自剪"
        r["成片数"] += 1
        lcnt = float(o.get("lockedCount") or 0)
        tier = str(o.get("lockedTier") or o.get("tier") or "").strip()
        if tier not in tiers:
            tier = base          # 空/未知档位按基准档位（权重 1）兜底，不丢条数
        r[tier + "条数"] += lcnt
        r[base_col] += lcnt * billing.tier_weight(tier)
    out = list(rows.values())
    for r in out:
        for k in ["成片数", base_col] + [t + "条数" for t in tiers]:
            r[k] = norm_count(r[k])
    out.sort(key=lambda r: (-r[base_col], -r["成片数"], r["人员"]))
    headers = ["人员", "身份", "成片数"] + [t + "条数" for t in tiers] + [base_col]
    return headers, out


def sum_daily_rows(headers, rows):
    """表 1-B 合计行（按传入可见行求和，剪辑师视角只合计自己）。"""
    rows = list(rows or [])
    tot = {"人员": "合计", "身份": ("共 %d 人" % len(rows)) if rows else ""}
    for h in headers:
        if h in ("人员", "身份"):
            continue
        tot[h] = norm_count(sum(float(r.get(h) or 0) for r in rows))
    return tot


_PERIOD_DAYS = [
    (r"(\d+)\s*个月", 30), (r"(\d+)\s*天", 1), (r"(\d+)\s*年", 365),
    (r"^一年$", 365), (r"^半年$", 180), (r"^季度$", 90), (r"季度", 90),
    (r"个月|一月|^月$", 30),
]


def period_days(period: str) -> int:
    p = (period or "").strip()
    if not p:
        return 0
    month_days = int(gsettings.option("period_month_days", 30) or 30)
    for pat, mult in _PERIOD_DAYS:
        m = re.search(pat, p)
        if m:
            real_mult = month_days if mult == 30 else mult
            if m.groups():
                return int(m.group(1)) * real_mult
            return real_mult
    return 0


def contract_expiry(contract: dict) -> str:
    try:
        d0 = date.fromisoformat(contract.get("startedOn") or "")
    except Exception:
        return ""
    days = period_days(contract.get("period", ""))
    if days <= 0:
        return ""
    return (d0 + timedelta(days=days)).isoformat()


def group_cumulative_table(orders, groups_data: dict, as_of: date):
    """返回 (headers, rows)。"""
    as_of = as_of or date.today()
    groups = (groups_data or {}).get("groups", {})
    hidden = set(((groups_data or {}).get("hiddenGroups") or {}).keys())
    stats = {}
    order_names = {}
    for o in orders:
        if o.get("status") != "locked":
            continue
        gk = o.get("groupKey") or ""
        gn = (o.get("groupName") or "").strip()
        if gk and gn:
            ts = (_lock_date(o) or date.min).isoformat() + "|" + str(o.get("lockedAt") or o.get("updatedAt") or "")
            if gk not in order_names or ts >= order_names[gk][0]:
                order_names[gk] = (ts, gn)

    def display_name(key):
        g = groups.get(key) or {}
        custom = (g.get("displayName") or "").strip()
        if custom:
            return custom
        n = (g.get("name") or "").strip()
        if n and n != key:
            return n
        if key in order_names:
            return order_names[key][1]
        return n or key

    def ensure(key, owner=""):
        s = stats.setdefault(key, {
            "客户群": display_name(key) if key != "未归类" else "未归类", "号主": owner,
            "累计成片数": 0, "累计条数": 0, "今日新增": 0,
            "contracts": {}, "owners": set(),
        })
        if owner:
            s["owners"].add(owner)
        return s

    for key, g in groups.items():
        if key in hidden:
            continue
        ensure(key, g.get("owner", ""))
    for o in orders:
        if o.get("status") != "locked":
            continue
        ld = _lock_date(o)
        if not ld or ld > as_of:
            continue
        key = o.get("groupKey") or "未归类"
        if key in hidden:
            continue
        s = ensure(key, o.get("owner", ""))
        cnt = float(o.get("lockedCount") or 0)
        s["累计成片数"] += 1
        s["累计条数"] += cnt
        if ld == as_of:
            s["今日新增"] += cnt
        cid = o.get("contractId") or ""
        s["contracts"][cid] = s["contracts"].get(cid, 0) + cnt

    rows = []
    for key, s in stats.items():
        g = groups.get(key) or {"contracts": []}
        contracts = g.get("contracts", [])
        latest = contracts[-1] if contracts else None
        latest_id = latest.get("id") if latest else ""
        auto_total = s["累计条数"]
        auto_period = s["contracts"].get(latest_id, 0) if latest_id else 0
        try:
            adj_total = float(g.get("countAdjust") or 0)
        except Exception:
            adj_total = 0.0
        try:
            adj_period = float(g.get("periodAdjust") or 0)
        except Exception:
            adj_period = 0.0
        total_shown = max(0, auto_total + adj_total)
        period_shown = max(0, auto_period + adj_period)
        period = (latest or {}).get("period", "")
        expiry = contract_expiry(latest) if latest else ""
        period_show = (g.get("periodOverride") or "").strip() or period
        expiry_show = (g.get("expiryOverride") or "").strip() or expiry
        labels = " + ".join(c.get("label", "") for c in contracts) if contracts else "—"
        note = (g.get("note") or "").strip()
        rows.append({
            "客户群": display_name(key),
            "号主": " / ".join(sorted(s["owners"])) if s["owners"] else g.get("owner", ""),
            "累计成片数": s["累计成片数"],
            "累计条数": total_shown,
            "今日新增": s["今日新增"],
            "本期条数": period_shown,
            "期次": labels,
            "套餐期/到期": (period_show + ("（至 " + expiry_show + "）" if expiry_show else "")) if (period_show or expiry_show) else "—",
            "备注": "—" if key == "未归类" else note,
            "groupKey": key,
            "_autoTotal": auto_total,
            "_autoPeriod": auto_period,
        })
    rows.sort(key=lambda r: (-r["累计条数"], -r["累计成片数"], r["客户群"]))
    headers = ["客户群", "号主", "累计成片数", "累计条数", "今日新增", "本期条数", "期次", "套餐期/到期", "备注"]
    return headers, rows


DETAIL_TIERS = ("高剪", "中剪", "普剪")
_SHEET_BAD_CHARS = re.compile(r"[\[\]:*?/\\]")
_SHEET_MAX_LEN = 31


def _sheet_name(prefix: str, name: str, used: set) -> str:
    """Excel 工作表名：过滤非法字符、截断 31 字、重名自动加 (2)(3)。used 存小写名。"""
    raw = f"{prefix}-{name}" if prefix else str(name)
    base = _SHEET_BAD_CHARS.sub("_", raw).strip().strip("'") or (prefix or "明细")
    base = base[:_SHEET_MAX_LEN]
    cand = base
    i = 2
    while cand.lower() in used:
        suffix = f"({i})"
        cand = base[:_SHEET_MAX_LEN - len(suffix)] + suffix
        i += 1
    used.add(cand.lower())
    return cand


def person_detail_sheets(orders, year: int, month: int, include_editors: bool = True,
                         include_owners: bool = True, scope: str = ""):
    """按人×档位矩阵明细（v2.0.2，对齐《工作登记表》：每人每档位一页，当月每天一行，客群为列）。

    口径：
    - 只统计 status=locked；按「首次交片日」（V1 提交日，表 1-B 同口径）归月，取 year/month 当月；
    - 人：剪辑交付归剪辑师（source != owner_self），号主自剪归提交人（editor，即自剪的号主本人）；
      交付给其他号主的自剪单仍归提交人；同一个人既剪辑又自剪的合并到同一套页；
    - 档位：lockedTier 缺失回退 tier，空/未知按普剪；
    - 每页：行 = 当月每天（无单日留空），列 = 该人该档位当月出现过的客群名（按首次交付日排序）；
      单元格 = 该客群当天系统条数合计（lockedCount，支持 0.5 条）；最后两列：
      实际条数 = 当天单数（1 单=1 条），折算条数 = 当天各客群条数合计（Excel 公式 =SUM(...)）；
    - 末行合计：客群列 =SUM(整列)，实际条数 = 总单数，折算条数 = SUM(整列)。
    返回 list[dict]，由 _write_matrix_sheet 写入工作簿。
    """
    buckets = {}
    for o in orders or []:
        if o.get("status") != "locked":
            continue
        fd = _first_submit_date(o)
        if not fd or fd.year != year or fd.month != month:
            continue
        owner = (o.get("owner") or "").strip() or "未知"
        if o.get("source") == "owner_self":
            if not include_owners:
                continue
            # 号主自剪按提交人（editor）归页：交付给其他号主的单仍算提交人自己的
            person = (o.get("editor") or owner).strip() or "未知"
        else:
            if not include_editors:
                continue
            person = (o.get("editor") or owner).strip() or "未知"
        tier = str(o.get("lockedTier") or o.get("tier") or "").strip()
        if tier not in DETAIL_TIERS:
            tier = "普剪"
        cnt = norm_count(o.get("lockedCount") or 0)
        gn = (o.get("groupName") or "").strip() or "未归类"
        b = buckets.setdefault((person, tier), {"cells": {}, "actual": {}, "conv": {}, "groups": {}})
        iso = fd.isoformat()
        b["cells"][(iso, gn)] = norm_count(float(b["cells"].get((iso, gn), 0)) + float(cnt))
        b["actual"][iso] = int(b["actual"].get(iso, 0)) + 1
        b["conv"][iso] = norm_count(float(b["conv"].get(iso, 0)) + float(cnt))
        if gn not in b["groups"] or iso < b["groups"][gn]:
            b["groups"][gn] = iso

    used = {"剪辑师月总数", "客户群累计", "当日折算条数"}
    person_totals = {}
    for (person, _tier), b in buckets.items():
        person_totals[person] = person_totals.get(person, 0.0) + sum(float(v) for v in b["conv"].values())
    person_order = sorted(person_totals, key=lambda p: (-person_totals[p], p))

    out = []
    for person in person_order:
        for tier in DETAIL_TIERS:
            b = buckets.get((person, tier))
            if not b:
                continue
            groups = sorted(b["groups"], key=lambda g: (b["groups"][g], g))
            out.append({
                "name": _sheet_name(person, tier, used),
                "person": person, "tier": tier, "year": int(year), "month": int(month),
                "groups": groups,
                "cells": b["cells"],
                "actual": b["actual"],
                "conv": b["conv"],
                "total_actual": int(sum(b["actual"].values())),
                "total_conv": norm_count(sum(float(v) for v in b["conv"].values())),
                "scope": scope or "",
            })
    return out


def _write_matrix_sheet(ws, spec: dict):
    """写一页「人-档位」矩阵明细（对齐参考《工作登记表》版式）。"""
    from calendar import monthrange
    year, month = int(spec.get("year") or 0), int(spec.get("month") or 0)
    groups = list(spec.get("groups") or [])
    cells = spec.get("cells") or {}
    actual = spec.get("actual") or {}
    last_day = monthrange(year, month)[1] if year and month else 30
    days = [date(year, month, d) for d in range(1, last_day + 1)]

    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_font = Font(name="微软雅黑", size=11, bold=True)
    date_font = Font(name="黑体", size=18, bold=True)
    data_font = Font(name="宋体", size=14, bold=True)
    total_a_font = Font(name="黑体", size=20, bold=True)
    total_font = Font(name="宋体", size=11)
    center = Alignment(horizontal="center", vertical="center")
    head_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    try:
        import i18n
        _tr = i18n.tr
    except Exception:
        _tr = lambda x: x
    headers = [None] + groups + [_tr("实际条数"), _tr("折算条数")]
    for ci, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=ci, value=h)
        c.font = hdr_font
        c.alignment = head_align
        c.border = border
    ws.row_dimensions[1].height = 60

    first_g, last_g = 2, 1 + len(groups)
    act_col, conv_col = last_g + 1, last_g + 2
    L = get_column_letter

    for i, d in enumerate(days):
        r = 2 + i
        iso = d.isoformat()
        ca = ws.cell(row=r, column=1, value=d)
        ca.number_format = "yyyy-mm-dd"
        ca.font = date_font
        ca.alignment = center
        ca.border = border
        for gi, g in enumerate(groups):
            v = cells.get((iso, g))
            cc = ws.cell(row=r, column=2 + gi, value=v if v not in (None, 0) else None)
            cc.font = data_font
            cc.alignment = center
            cc.border = border
        av = actual.get(iso)
        c1 = ws.cell(row=r, column=act_col, value=av if av else None)
        c1.font = data_font
        c1.alignment = center
        c1.border = border
        c2 = ws.cell(row=r, column=conv_col,
                     value=f"=SUM({L(first_g)}{r}:{L(last_g)}{r})")
        c2.font = data_font
        c2.alignment = center
        c2.border = border

    tr = 2 + len(days)
    c = ws.cell(row=tr, column=1, value=_tr("合计"))
    c.font = total_a_font
    c.alignment = center
    c.border = border
    for gi in range(len(groups)):
        col = 2 + gi
        cl = L(col)
        c = ws.cell(row=tr, column=col, value=f"=SUM({cl}2:{cl}{tr - 1})")
        c.font = total_font
        c.alignment = center
        c.border = border
    c = ws.cell(row=tr, column=act_col, value=int(spec.get("total_actual") or 0))
    c.font = total_font
    c.alignment = center
    c.border = border
    c = ws.cell(row=tr, column=conv_col,
                value=f"=SUM({L(conv_col)}2:{L(conv_col)}{tr - 1})")
    c.font = total_font
    c.alignment = center
    c.border = border

    ws.column_dimensions["A"].width = 14
    for gi in range(len(groups)):
        ws.column_dimensions[L(2 + gi)].width = 12
    ws.column_dimensions[L(act_col)].width = 10
    ws.column_dimensions[L(conv_col)].width = 10
    ws.freeze_panes = "B2"


def _style_sheet(ws, headers, rows, title=""):
    try:
        import i18n
        _tr = i18n.tr
    except Exception:
        _tr = lambda x: x
    thin = Side(style="thin", color="D0D7DE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    start = 1
    if title:
        ws.cell(row=1, column=1, value=title).font = Font(name="微软雅黑", size=13, bold=True)
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
        ws.cell(row=1, column=1).alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[1].height = 24
        start = 3
    head_fill = PatternFill("solid", fgColor="1F4E79")
    head_font = Font(name="微软雅黑", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="微软雅黑", size=10)
    head_disp = [_tr(h) for h in headers]
    for c, h in enumerate(head_disp, start=1):
        cell = ws.cell(row=start, column=c, value=h)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
    for r_i, row in enumerate(rows, start=start + 1):
        for c_i, h in enumerate(headers, start=1):
            v = row.get(h, "") if isinstance(row, dict) else row[c_i - 1]
            if isinstance(v, str):
                v = _tr(v)
            cell = ws.cell(row=r_i, column=c_i, value=v)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(horizontal="center" if isinstance(v, (int, float)) else "left", vertical="center")
    for c_i, h in enumerate(headers, start=1):
        width = max(len(str(head_disp[c_i - 1])) * 2 + 4, 10)
        for row in rows[:80]:
            v = row.get(h, "") if isinstance(row, dict) else row[c_i - 1]
            if isinstance(v, str):
                v = _tr(v)
            width = max(width, min(42, len(str(v)) * 2 + 3))
        ws.column_dimensions[get_column_letter(c_i)].width = width
    ws.freeze_panes = ws.cell(row=start + 1, column=1)


def export_excel(path, t1_headers, t1_rows, t2_headers, t2_rows, meta: dict,
                 t3_headers=None, t3_rows=None, detail_sheets=None):
    from openpyxl import Workbook
    try:
        import i18n
    except Exception:
        i18n = None
    _en = bool(i18n and i18n.is_en())
    wb = Workbook()
    ws1 = wb.active
    ws1.title = i18n.tr("剪辑师月总数") if i18n else "剪辑师月总数"
    _scope = str(meta.get("scope_note") or "").strip()
    _sc = f" · {_scope}" if _scope else ""
    tnames = "、".join(t1_headers[4:]) if len(t1_headers) > 4 else ""
    tier_txt = "、".join(billing.ALL_TIER_NAMES or billing.TIERS)
    if _en:
        _scope_en = ""
        if meta.get("owner_scope"):
            _scope_en = f" · Owner {meta.get('owner_scope')} only (self + managed editors)"
        elif meta.get("filter_editor"):
            _scope_en = f" · Editor {meta.get('filter_editor')} only"
        y, m = meta.get("year"), meta.get("month")
        title1 = (f"Editor Monthly Total ({y}-{int(m or 0):02d} · by confirmation lock date · incl. owner self-edit · "
                  f"item counts by the tier chosen at delivery{_scope_en})")
    else:
        title1 = i18n.tr(f"剪辑师月总数（{meta.get('year')}年{meta.get('month')}月 · 按确认锁定日归月 · 含号主自剪 · {tier_txt}分档条数按交付时选择的档位统计{_sc}）") if i18n else f"剪辑师月总数（{meta.get('year')}年{meta.get('month')}月 · 按确认锁定日归月 · 含号主自剪 · {tier_txt}分档条数按交付时选择的档位统计{_sc}）"
    _style_sheet(ws1, t1_headers, t1_rows, title=title1)
    ws2 = wb.create_sheet(i18n.tr("客户群累计") if i18n else "客户群累计")
    if _en:
        title2 = f"Client Group Cumulative ({meta.get('as_of')} · since launch · repurchases merged{_scope_en})"
    else:
        title2 = i18n.tr(f"客户群累计条数（截至 {meta.get('as_of')} · 上线起累计 · 复购合并累计{_sc}）") if i18n else f"客户群累计条数（截至 {meta.get('as_of')} · 上线起累计 · 复购合并累计{_sc}）"
    _style_sheet(ws2, t2_headers, t2_rows, title=title2)
    if t3_headers is not None:
        ws3 = wb.create_sheet(i18n.tr("当日折算条数") if i18n else "当日折算条数")
        weights = "、".join(f"{n}×{billing.fmt_count(billing.tier_weight(n))}" for n in (billing.ALL_TIER_NAMES or billing.TIERS))
        if _en:
            title3 = (f"Daily Converted Items ({meta.get('day') or ''} · locked orders only · by first submission date · "
                      f"incl. owner self-edit · converted {billing.base_tier_name()} items: {weights}{_scope_en})")
        else:
            title3 = i18n.tr(f"剪辑师当日剪辑条数（{meta.get('day') or ''} · 仅已锁定单 · 按首次交片日 · 含号主自剪 · "
                             f"折算{billing.base_tier_name()}条数：{weights}{_sc}）") if i18n else (f"剪辑师当日剪辑条数（{meta.get('day') or ''} · 仅已锁定单 · 按首次交片日 · 含号主自剪 · "
                             f"折算{billing.base_tier_name()}条数：{weights}{_sc}）")
        _style_sheet(ws3, t3_headers, t3_rows or [], title=title3)
    for spec in (detail_sheets or []):
        ws = wb.create_sheet(str(spec.get('name') or '明细'))
        _write_matrix_sheet(ws, spec)
    wb.save(str(path))
    return str(path)
