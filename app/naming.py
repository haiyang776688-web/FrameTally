# -*- coding: utf-8 -*-
"""目录名解析：括号内 领取人/状态、客户识别词、复购、日期、套餐期。

规则：
  1) 去掉开头括号（领取人 或 状态备注）
  2) 去掉 " - 快捷方式.lnk" 尾巴、去扩展名
  3) 去 "复购"、前导日期（B12.11 / AB12.12 / 10.13 / 9.10 …）
  4) 从尾部反复去掉 套餐期 / 档位 / 服务词，剩下的就是客户识别词

示例：
  （李四）复购10.13示例服务4个月示例套餐 -> key=示例服务, repurchase=True, date=10.13
  9.10示例服务1个月示例套餐            -> key=示例服务
"""
import re

# Windows / SMB 复制文件或快捷方式时自动追加的重复后缀：结尾的 (2) / （2） / (3) / - 副本
_DUP_SUFFIX_RE = re.compile(
    r"(?:\s*[（(]\s*\d+\s*[）)]|\s*[-－—_]\s*副本(?:\s*[（(]\s*\d+\s*[）)])?)+\s*$"
)


def strip_dup_suffix(text: str) -> str:
    """去掉结尾的「复制副本」后缀（(2) / （2） / (3) / - 副本），避免同一客户群被拆成多个群。

    只剥「结尾的、括号里纯数字」的后缀；像「…文案剪辑（具体问XX）」这类备注括号保留。
    12.11示例客户群 (2)  -> 12.11示例客户群
    10.13示例服务示例套餐（2） -> 10.13示例服务示例套餐
    素材 - 副本 (3)           -> 素材
    """
    s = (text or "").strip()
    if not s:
        return s
    for _ in range(4):
        t = _DUP_SUFFIX_RE.sub("", s).strip()
        if t == s:
            break
        s = t
    return s


STATUS_HINTS = (
    "等文案", "等配音", "等素材", "等剪辑", "暂时不剪", "暂不剪", "先不剪", "不剪",
    "缺文件", "缺素材", "缺", "待补", "待定", "待", "急", "加急", "催", "换", "重剪",
    "改", "暂停", "空", "预留", "重复", "测试",
)
_URGENT_RE = re.compile(r"^(?:急急急|加急|急|催)+[\s:：\-]*")
_BRACKET_RE = re.compile(r"^\s*[（(]([^（）()]{1,20})[）)]\s*")
_SHORTCUT_SUFFIX_RE = re.compile(r"\s*[-－—]\s*快捷方式(?:\s*[（(]\s*\d+\s*[）)])?\s*$")
_REPURCHASE_RE = re.compile(r"^\s*复购\s*")
_DATE_RE = re.compile(r"^\s*(?:AB|A|B)?\s*(\d{1,2})\s*[.．/／]\s*(\d{1,2})\s*(?:日)?[\s\-_]*", re.I)
# 服务期限 / 条数：只删这些，其余（日期前缀、文案、➕剪辑、vlog、示例套餐、高剪等）全保留
_SERVICE_TERM_RE = re.compile(
    r"(?:"
    r"\d+(?:\.\d+)?\s*个月|"
    r"[一二两三四五六七八九十]+\s*个?月|"
    r"\d+\s*个?季度|[一二三四]季度|季度|"
    r"\d+\s*天|[一二三四五六七八九十]+\s*天|"
    r"\d+\s*个?年|一年|1年|半\s*个?月|"
    r"\d+\s*周|\d+\s*个?星期|"
    r"\d+\s*条|[一二三四五六七八九十]+\s*条"
    r")"
)
_REPURCHASE_PREFIX_RE = re.compile(r"^\s*复购\s*[:：\-]?\s*")
_DATE_PAREN_RE = re.compile(r"^\s*[（(]\s*(?:AB|A|B)?\s*\d{1,2}\s*[.．/／]\s*\d{1,2}\s*[）)]\s*", re.I)
_LABEL_SEP = " 　-_·|｜+＋➕，,、:：;；"
_TAIL_RE = re.compile(
    r"(?:"
    r"文案\s*[➕+＋]\s*剪辑|文案策划剪辑|文案剪辑|文案策划|文案\+剪辑|文案|剪辑|"
    r"高级剪辑|示例套餐|高级|精剪|高剪|中剪|普剪|陪跑|策划|"
    r"vlog|VLOG|Vlog|"
    r"一个月|一季度|二季度|三季度|四季度|季度|一年|半年|半月|"
    r"[一二三四五六七八九十\d]+月|月[一二三四]?\s*群?|个月|"
    r"\d+\s*(?:个月|天|条|群|年|季度|周)|"
    r"第[一二三四]群|群|\d+"
    r")$",
    re.I,
)
_TAIL_SEP_RE = re.compile(r"[\s\-_+＋➕·|｜.。、,，:：/\\]+$")
_PERIOD_RE = re.compile(
    r"(\d+\s*个月|[一二三四五六七八九十]+月|一个月|一季度|二季度|三季度|四季度|\d+\s*个季度|季度|\d+\s*天|一年|1年|半年|半月|\d+\s*年)"
)


def classify_bracket(content: str, editors=(), owners=()) -> dict:
    """判断括号里是 领取人 / 状态 / 其他。"""
    c = (content or "").strip()
    if not c:
        return {"kind": "none", "claimer": "", "status": "", "raw": ""}
    if c in editors:
        return {"kind": "editor", "claimer": c, "status": "", "raw": c}
    if c in owners:
        return {"kind": "owner", "claimer": c, "status": "", "raw": c}
    if any(h in c for h in STATUS_HINTS):
        return {"kind": "status", "claimer": "", "status": c, "raw": c}
    # 不在名单里的短词，可能是没配置的剪辑师名，也可能是自定义备注
    return {"kind": "unknown", "claimer": "", "status": c, "raw": c}


def clean_for_display(name: str) -> str:
    """显示用：去 .lnk 和无意义的快捷方式尾巴。"""
    n = name
    low = n.lower()
    if low.endswith(".lnk"):
        n = n[:-4]
    n = _SHORTCUT_SUFFIX_RE.sub("", n)
    return n.strip()


def customer_group_name(text: str) -> str:
    """完整客群名称（显示用）：保留日期前缀与名称文字，只去掉 复购 / 期限 / 条数。

    例：
      12.6示例客户群➕剪辑一个月            -> 12.6示例客户群➕剪辑
      AB12.5示例客户群vlog一个月文案剪辑      -> AB12.5示例客户群vlog文案剪辑
      复购10.13示例服务4个月示例套餐        -> 10.13示例服务示例套餐
      9.10示例服务1个月示例套餐             -> 9.10示例服务示例套餐
    """
    s = (text or "").strip()
    # 老任务可能叠了多层括号（如 （哲）（出）复购…）：开头括号与 复购 标记一并去掉
    for _ in range(4):
        before = s
        s = _BRACKET_RE.sub("", s).strip()
        s = _DATE_PAREN_RE.sub("", s)
        s = _REPURCHASE_PREFIX_RE.sub("", s).strip()
        if s == before:
            break
    # 复购也可能写在日期前缀之后（如 12.13复购示例客户群剪辑）：保留日期前缀，去掉 复购 标记
    dm = _DATE_RE.match(s)
    if dm:
        s = s[:dm.end()] + _REPURCHASE_PREFIX_RE.sub("", s[dm.end():])
    s = _REPURCHASE_PREFIX_RE.sub("", s)
    s = _SERVICE_TERM_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(_LABEL_SEP)
    s = strip_dup_suffix(s)
    s = s.strip(_LABEL_SEP)
    return s


def scan_group_name(base_name: str) -> str:
    """扫描路径里的完整客群名：只去「复购」标记/括号日期，保留日期前缀与期限文字。

    （甲）12.5示例客户群一个月 -> 12.5示例客户群一个月
    复购10.13示例服务4个月示例套餐 -> 10.13示例服务4个月示例套餐
    """
    raw = (base_name or "").strip()
    if not raw:
        return ""
    s = raw
    for _ in range(4):
        before = s
        s = _BRACKET_RE.sub("", s).strip()
        s = _DATE_PAREN_RE.sub("", s)
        s = _REPURCHASE_PREFIX_RE.sub("", s).strip()
        if s == before:
            break
    dm = _DATE_RE.match(s)
    if dm:
        s = s[:dm.end()] + _REPURCHASE_PREFIX_RE.sub("", s[dm.end():])
    s = re.sub(r"\s+", " ", s).strip(_LABEL_SEP)
    s = strip_dup_suffix(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or raw


def group_base_key(name: str) -> str:
    """客户群归并基础词：去掉开头日期前缀与复购标记（仅用于复购归并匹配，不直接当新群键）。

    12.6示例客户群➕剪辑 / 12.6示例客户群➕剪辑 -> 装修文案➕剪辑
    复购10.13示例服务示例套餐 -> 示例服务示例套餐
    """
    s = strip_dup_suffix((name or "").strip())
    m = _DATE_RE.match(s)
    if m:
        s = s[m.end():]
    s = _REPURCHASE_PREFIX_RE.sub("", s)
    s = s.strip(_LABEL_SEP)
    return s or (name or "")


def customer_group_key(group_name: str, is_repurchase: bool = False) -> str:
    """客户群键：非复购保留开头日期前缀（11.25示例客户群… 与 12.11示例客户群… 是两个群，不能合并）；
    带「复购」标记的任务才去掉日期前缀得到基础词，用来归并回原客户群。

    新方案下非复购群名 -> group_name 本身（同日期同名的任务/重复下单仍归一群）；
    复购 -> 去掉日期前缀与复购标记的基础词（由 resolve_group_key 再匹配已有客户群）。
    """
    s = strip_dup_suffix((group_name or "").strip())
    s = _REPURCHASE_PREFIX_RE.sub("", s).strip(_LABEL_SEP)
    if not is_repurchase:
        return s or (group_name or "").strip()
    m = _DATE_RE.match(s)
    if m:
        s = s[m.end():]
    s = _REPURCHASE_PREFIX_RE.sub("", s).strip(_LABEL_SEP)
    return s or (group_name or "").strip()


def resolve_group_key(groups: dict, owner: str, key: str, full_name: str = "",
                      is_repurchase: bool = False, started_on: str = "") -> str:
    """把一个新任务的候选群键解析成 groups.json 里实际使用的客户群键。

    - 候选键已存在：直接用它；
    - 非复购：优先按完整群名匹配旧数据遗留的基础键客户群（老数据键是去掉日期的，如「示例客户群A➕剪辑」
      的 name 为 11.25示例客户群vlog文案➕剪辑），避免同一群被拆成两个；没有则用完整群名建新群；
    - 复购：按基础词匹配已有客户群（候选键或群名去掉日期前缀后等于该基础词）。有多个候选时，
      取复购日期之前最近一期；没有更早的则取最新一期。
    """
    key = (key or "").strip()
    if not key:
        return ""
    groups = groups or {}
    if key in groups:
        return key
    if not is_repurchase:
        norm = customer_group_name(full_name) if full_name else ""
        if norm:
            for gk, g in groups.items():
                if not isinstance(g, dict):
                    continue
                if owner and (g.get("owner") or "") and g.get("owner") != owner:
                    continue
                gname = customer_group_name((g.get("name") or "").strip())
                if gname and gname == norm:
                    return gk
        return key
    cands = []
    for gk, g in groups.items():
        if not isinstance(g, dict):
            continue
        if owner and (g.get("owner") or "") and g.get("owner") != owner:
            continue
        if group_base_key(gk) == key or group_base_key(g.get("name") or "") == key:
            cands.append((gk, g))
    if not cands:
        return key
    if len(cands) == 1:
        return cands[0][0]

    def _starts(g):
        return sorted(str(c.get("startedOn") or "") for c in (g.get("contracts") or [])
                      if isinstance(c, dict) and c.get("startedOn"))

    def _score(item):
        gk, g = item
        st = _starts(g)
        prior = [s for s in st if not started_on or s <= started_on]
        return (prior[-1] if prior else "", st[-1] if st else "", g.get("name") or "")

    with_prior = [c for c in cands if _score(c)[0] or not started_on]
    pool = with_prior or cands
    return max(pool, key=_score)[0]


def analyze(name: str, editors=(), owners=()) -> dict:
    """解析一个目录/快捷方式名。

    返回 dict:
      base_name        去掉括号、快捷方式尾巴后的名字（用于改名时的“原目录名”）
      bracket          括号原文
      bracket_kind     editor/owner/status/unknown/none
      claimer          领取人（仅 editor/owner）
      status_tag       括号里的状态标记
      urgent           是否带“急”前缀
      rest             后续文本（去括号后）
      group_name       完整客群名称（显示用：保留日期前缀，去复购/期限/条数）
      group_key        客户群键：非复购保留日期前缀（区分不同日期的相似群名）；复购去掉日期前缀用于归并原群
      is_repurchase    是否复购
      date_str         目录里前导日期（如 10.13），没有则空
      period           套餐期（如 4个月、40天），没有则空
      tier_hint        从名字里读出的档位线索（可能为空）
    """
    raw = name.strip()
    is_lnk = raw.lower().endswith(".lnk")
    n = raw
    if is_lnk:
        n = n[:-4]
    n = _SHORTCUT_SUFFIX_RE.sub("", n).strip()

    bracket_info = {"kind": "none", "claimer": "", "status": "", "raw": ""}
    rest = n
    m = _BRACKET_RE.match(rest)
    if m:
        bracket_info = classify_bracket(m.group(1), editors=editors, owners=owners)
        rest = rest[m.end():].strip()

    urgent = False
    um = _URGENT_RE.match(rest)
    if um:
        urgent = True
        rest = rest[um.end():].strip()
        if not bracket_info["status"] and bracket_info["kind"] != "editor":
            bracket_info["status"] = "加急"
            if bracket_info["kind"] == "none":
                bracket_info["kind"] = "status"

    work = rest
    is_repurchase = False
    rm = _REPURCHASE_RE.match(work)
    if rm:
        is_repurchase = True
        work = work[rm.end():]
        # 复购有时写成 “复购（10.13）” 或 “复购 10.13”
        work = work.lstrip("（( ").strip()

    date_str = ""
    dm = _DATE_RE.match(work)
    if dm:
        mm, dd = int(dm.group(1)), int(dm.group(2))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            date_str = f"{mm}.{dd}"
            work = work[dm.end():]
            # 复购写在日期之后（B12.13复购示例…）：同样识别为复购
            rm2 = _REPURCHASE_RE.match(work)
            if rm2:
                is_repurchase = True
                work = work[rm2.end():].lstrip("（( ").strip()

    period = ""
    pm = _PERIOD_RE.search(work)
    if pm:
        period = re.sub(r"\s+", "", pm.group(1))

    tier_hint = ""
    if "高剪" in work or "高级剪辑" in work or "示例套餐" in work:
        tier_hint = "高剪"
    elif "精剪" in work or "中剪" in work:
        tier_hint = "中剪"
    elif "普剪" in work or "基础" in work:
        tier_hint = "普剪"

    key = customer_group_key(customer_group_name(rest), is_repurchase)
    return {
        "base_name": rest,
        "is_lnk": is_lnk,
        "bracket": bracket_info["raw"],
        "bracket_kind": bracket_info["kind"],
        "claimer": bracket_info["claimer"],
        "status_tag": bracket_info["status"],
        "urgent": urgent,
        "rest": rest,
        "group_name": customer_group_name(rest),
        "group_key": key,
        "is_repurchase": is_repurchase,
        "date_str": date_str,
        "period": period,
        "tier_hint": tier_hint,
        "work": work,
    }


def extract_group_key(text: str) -> str:
    """旧版：去掉尾部套餐期/档位/服务词后的客户识别词（保留兼容，新代码用 customer_group_key）。"""
    s = text.strip()
    s = _TAIL_SEP_RE.sub("", s)
    for _ in range(24):
        before = s
        s = _TAIL_RE.sub("", s)
        s = _TAIL_SEP_RE.sub("", s)
        if s == before or not s:
            break
    if not s:
        # 全是服务词（极少见），退回原文
        s = text.strip()
    return s.strip(" 　-_·|｜+＋➕")


def month_dir_name(dt) -> str:
    return f"{dt.month}月"


def day_dir_name(dt) -> str:
    return f"{dt.month}{dt.day:02d}"


def short_date_from_dir(date_dir: str):
    """从 '1221' / '12.21' / '12-21' / '12月21日' / '2026-12-21' 解出 (month, day)，失败返回 None。"""
    s = str(date_dir).strip()
    if s.lower().endswith(".lnk"):
        s = s[:-4].strip()
    m = re.fullmatch(r"(?:\d{4}\s*[-_.年]\s*)?(\d{1,2})\s*[-_.月]\s*(\d{1,2})\s*[日号]?", s)
    if m:
        mm, dd = int(m.group(1)), int(m.group(2))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return mm, dd
    if s.isdigit():
        if len(s) == 8:
            mm, dd = int(s[4:6]), int(s[6:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return mm, dd
        if len(s) == 4:
            mm, dd = int(s[:2]), int(s[2:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return mm, dd
        if len(s) == 3:
            mm, dd = int(s[:1]), int(s[1:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return mm, dd
    return None
