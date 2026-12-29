# -*- coding: utf-8 -*-
"""v2.0.2 回归测试：Excel 导出「按人×档位矩阵明细」（对齐《工作登记表》）。

覆盖：
A. report.person_detail_sheets 口径：只统计已锁定单、按首次交片日归月（V1 提交日；含懒加载占位时读 v001.json）、
   每人每档位一页（姓名-高剪/中剪/普剪）、行=当月每天、列=当月客群名（按首次交付日排序）、
   单元格=客群当天系统条数合计（含 0.5）、实际条数=当天单数（1 单=1 条）、折算条数=当天条数合计、
   号主自剪只归号主本人（与同人剪辑单合并）、未知档位按普剪、末行合计；
B. export_excel：原 3 张汇总表保留在前，矩阵明细追加在后；版式（表头/日期单元格/边框/公式/合计/冻结/行高）；
   旧签名（不传 detail_sheets）兼容；
C. 统计页集成：号主 / 剪辑师身份导出的明细页沿用现有身份隔离。
"""
import os
import shutil
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

fails = []


def check(name, got, want):
    ok = got == want
    print(("  OK  " if ok else " FAIL ") + f"{name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        fails.append(name)


import report  # noqa: E402


def _order(oid, *, status="locked", owner="张三", editor="李四", source="editor", tier="",
           locked_tier=None, locked_count=1, group="", created=None, locked="",
           events=None, versions=None, dir_=""):
    return {
        "orderId": oid, "status": status, "owner": owner, "editor": editor, "source": source,
        "tier": tier, "lockedTier": locked_tier if locked_tier is not None else tier,
        "count": locked_count, "lockedCount": locked_count if status == "locked" else None,
        "groupName": group, "groupKey": group, "lockedAt": locked,
        "submittedAt": (created or ""),
        "versions": versions if versions is not None else ([{"version": 1, "createdAt": created}] if created else []),
        "events": events or [],
        "dir": dir_,
    }


# ============================================================
print("== A. person_detail_sheets 口径（人×档位矩阵） ==")
# ============================================================
orders = [
    _order("o1", owner="张三", editor="李四", tier="高剪", locked_count=1.5, group="群A",
           created="2026-12-05T10:00:00", locked="2026-12-06T10:00:00"),
    _order("o2", owner="张三", editor="张三", source="owner_self", tier="中剪", locked_count=2,
           group="群B", created="2026-12-06T09:00:00", locked="2026-12-07T09:00:00"),
    _order("o3", owner="王五", editor="李四", tier="", locked_count=1, group="群C",
           created="2026-12-07T12:00:00", locked="2026-12-08T09:00:00"),
    _order("o4", status="pending", owner="张三", editor="李四", tier="高剪", locked_count=3,
           group="群X", created="2026-12-08T10:00:00"),
    _order("o5", owner="张三", editor="李四", tier="高剪", locked_count=2, group="群Y",
           locked="2026-12-03T10:00:00",
           versions=[{"version": 1, "createdAt": "2026-11-28T10:00:00"},
                     {"version": 2, "createdAt": "2026-12-02T10:00:00"}]),
    _order("o6", owner="张三", editor="李四", tier="中剪", locked_count=1, group="群D",
           created="2026-12-03T10:00:00", locked="2027-01-02T10:00:00"),
    _order("o7", owner="王五", editor="王芳", tier="普剪", locked_count=0.5, group="群E",
           locked="2026-12-10T10:00:00",
           versions=[], events=[{"type": "submit", "ts": "2026-12-09T08:00:00"}]),
    _order("o8", owner="王五", editor="王芳", tier="高剪", locked_count=2, group="群A",
           created="2026-12-05T15:00:00", locked="2026-12-06T15:00:00"),
    _order("o9", owner="张三", editor="李四", tier="高剪", locked_count=1, group="群A",
           created="2026-12-05T11:00:00", locked="2026-12-06T11:00:00"),
    _order("o10", owner="张三", editor="张三", source="owner_self", tier="高剪", locked_count=1,
           group="群F", created="2026-12-10T09:00:00", locked="2026-12-11T09:00:00"),
    _order("o11", owner="张三", editor="李四", tier="高剪", locked_count=1, group="群G",
           created="2026-12-06T09:00:00", locked="2026-12-07T09:00:00"),
]

sheets = report.person_detail_sheets(orders, 2026, 12)
names = [s["name"] for s in sheets]
check("人×档位页名（按人条数降序，档位 高→中→普）", names,
      ["李四-高剪", "李四-中剪", "李四-普剪", "张三-高剪", "张三-中剪", "王芳-高剪", "王芳-普剪"])
by = {s["name"]: s for s in sheets}

# 李四-高剪：o1(12-05 群A 1.5) + o9(12-05 群A 1) + o3(12-07 群C 1 空档位→普剪? 不，tier 空→普剪)
# 注意 o3 tier="" → 普剪，所以李四-高剪只有 群A；李四-普剪 有 群C
check("李四-高剪 客群列（按首次交付日排序）", by["李四-高剪"]["groups"], ["群A", "群G"])
check("李四-高剪 单元格（同天同群合并 1.5+1=2.5）",
      (by["李四-高剪"]["cells"][("2026-12-05", "群A")], by["李四-高剪"]["actual"]["2026-12-05"],
       by["李四-高剪"]["conv"]["2026-12-05"]), (2.5, 2, 2.5))
check("李四-高剪 12-06 群G 1 条 1 单",
      (by["李四-高剪"]["cells"][("2026-12-06", "群G")], by["李四-高剪"]["actual"]["2026-12-06"]), (1, 1))
check("李四-高剪 合计", (by["李四-高剪"]["total_actual"], by["李四-高剪"]["total_conv"]), (3, 3.5))
check("李四-中剪 群D 1 条 1 单", (by["李四-中剪"]["groups"], by["李四-中剪"]["total_actual"], by["李四-中剪"]["total_conv"]),
      (["群D"], 1, 1))
check("空档位按普剪归页（李四-普剪 群C）",
      (by["李四-普剪"]["groups"], by["李四-普剪"]["cells"][("2026-12-07", "群C")]), (["群C"], 1))

# 号主自剪：只归号主本人，且同人不同档位分页；号主页不含剪辑师交付的单
check("号主张三只有自剪单（o2/o10），不含李四的单",
      (by["张三-中剪"]["total_actual"], by["张三-中剪"]["groups"], by["张三-高剪"]["total_actual"]),
      (1, ["群B"], 1))
check("号主自剪 中剪 2 条", by["张三-中剪"]["cells"][("2026-12-06", "群B")], 2)
check("号主页不含未归类/群D 等剪辑师客群",
      any("群D" in s["groups"] or "群A" in s["groups"] for k, s in by.items() if k.startswith("张三-")), False)
check("号主张三 不出现在剪辑师李四的页里（李四-高剪无群B）", "群B" in by["李四-高剪"]["groups"], False)

# 王芳：o8 高剪 2 / o7 普剪 0.5（仅事件流 submit 定首交日）
check("王芳-高剪 2 条 1 单", (by["王芳-高剪"]["total_actual"], by["王芳-高剪"]["total_conv"]), (1, 2))
check("王芳-普剪 0.5 条 1 单 日期=事件流 12-09",
      (by["王芳-普剪"]["total_actual"], by["王芳-普剪"]["total_conv"], list(by["王芳-普剪"]["cells"].keys())),
      (1, 0.5, [("2026-12-09", "群E")]))
check("待确认 o4 不进任何页", any("群X" in s["groups"] for s in sheets), False)

# 11 月：只有 o5（首交 11-28，12-02 返修、12-03 锁定）→ 归 11 月
s11 = report.person_detail_sheets(orders, 2026, 11)
check("11 月只有李四-高剪一页", [s["name"] for s in s11], ["李四-高剪"])
check("11 月 群Y 2 条 1 单",
      (s11[0]["groups"], s11[0]["cells"][("2026-11-28", "群Y")], s11[0]["total_actual"]),
      (["群Y"], 2, 1))

# 过滤参数
only_ed = report.person_detail_sheets(orders, 2026, 12, include_owners=False)
check("include_owners=False 排除号主自剪单", all(not k.startswith("张三-") for k in [s["name"] for s in only_ed]), True)
only_ow = report.person_detail_sheets(orders, 2026, 12, include_editors=False)
check("include_editors=False 只保留号主自剪", [s["name"] for s in only_ow], ["张三-高剪", "张三-中剪"])
check("空月份返回空列表", report.person_detail_sheets(orders, 2026, 10), [])

# 表名清洗 / 截断 / 重名
used = set()
n1 = report._sheet_name("A/B:C*?[x]\\很长的名字一二三四五六七八九十张三十二十三十四", "高剪", used)
n2 = report._sheet_name("A/B:C*?[x]\\很长的名字一二三四五六七八九十张三十二十三十四", "高剪", used)
check("表名不含非法字符", all(c not in n1 for c in "[]:*?/\\"), True)
check("表名不超过 31 字", len(n1) <= 31 and len(n2) <= 31, True)
check("重名自动加序号", (n1 != n2, n2.endswith("(2)")), (True, True))

# 懒加载旧版本占位：首次交片日要读 v001.json（否则会算成最后一版日期）
TMP = Path(tempfile.mkdtemp(prefix="v202_"))
odir = TMP / "D20261202-000000-LAZY"
odir.mkdir(parents=True, exist_ok=True)
(odir / "v001.json").write_text('{"version":1,"createdAt":"2026-11-28T10:00:00"}', encoding="utf-8")
(odir / "v002.json").write_text('{"version":2,"createdAt":"2026-12-02T10:00:00"}', encoding="utf-8")
o_lazy = _order("o_lazy", owner="张三", editor="李四", tier="高剪", locked_count=2, group="群L",
                locked="2026-12-03T10:00:00",
                versions=[{"version": 1, "_lazy": True}, {"version": 2, "createdAt": "2026-12-02T10:00:00"}],
                dir_=str(odir))
check("懒加载占位：首次交片日取 v001.json", report._first_submit_date(o_lazy), date(2026, 11, 28))
s_lazy12 = report.person_detail_sheets([o_lazy], 2026, 12)
s_lazy11 = report.person_detail_sheets([o_lazy], 2026, 11)
check("懒加载多版本单归首次交片月（12 月不出现、11 月出现）",
      (len(s_lazy12), len(s_lazy11), s_lazy11[0]["groups"] if s_lazy11 else []), (0, 1, ["群L"]))

# ============================================================
print("== B. export_excel 工作簿与版式 ==")
# ============================================================
try:
    from openpyxl import load_workbook  # noqa: E402

    xlsx = TMP / "汇总+矩阵明细.xlsx"
    meta = {"year": 2026, "month": 12, "as_of": "2026-12-29", "day": "2026-12-29",
            "scope": "管理员视图 · 全部号主数据"}
    t1h, t1r = ["人员", "本月条数"], [{"人员": "李四", "本月条数": 4.5}]
    t2h, t2r = ["客户群", "累计条数"], [{"客户群": "群A", "累计条数": 5}]
    t3h, t3r = ["人员", "折算普剪条数"], [{"人员": "李四", "折算普剪条数": 4.5}]
    report.export_excel(str(xlsx), t1h, t1r, t2h, t2r, meta, t3_headers=t3h, t3_rows=t3r,
                        detail_sheets=sheets)
    wb = load_workbook(str(xlsx))
    check("原 3 张汇总表保留且在前 3 位",
          wb.sheetnames[:3], ["剪辑师月总数", "客户群累计", "当日折算条数"])
    check("矩阵明细追加在后", wb.sheetnames[3:], names)
    ws = wb["李四-高剪"]
    check("表头：日期空列 + 客群 + 实际条数 + 折算条数",
          [c.value for c in ws[1]], [None, "群A", "群G", "实际条数", "折算条数"])
    check("表头行高 60", ws.row_dimensions[1].height, 60)
    check("表头字体加粗/微软雅黑/自动换行",
          (ws["B1"].font.name, ws["B1"].font.bold, bool(ws["B1"].alignment.wrap_text)),
          ("微软雅黑", True, True))
    check("A1 边框细线", ws["A1"].border.left.style, "thin")
    check("第 2 行是当月 1 日（真日期 + yyyy-mm-dd）",
          (ws["A2"].value.date() if isinstance(ws["A2"].value, datetime) else ws["A2"].value,
           ws["A2"].number_format), (date(2026, 12, 1), "yyyy-mm-dd"))
    check("当月每天一行 + 合计行（31 天 + 表头 + 合计 = 33 行）", ws.max_row, 33)
    # 12-05 在第 6 行：群A 单元格 2.5，实际条数 2，折算条数公式（跨客群列 B..C）
    check("12-05 群A=2.5 / 实际=2 / 折算公式",
          (ws["B6"].value, ws["D6"].value, ws["E6"].value), (2.5, 2, "=SUM(B6:C6)"))
    check("12-06 群G=1 / 实际=1", (ws["C7"].value, ws["D7"].value), (1, 1))
    check("无单日单元格留空、折算公式仍在", (ws["B3"].value, ws["E3"].value), (None, "=SUM(B3:C3)"))
    check("合计行：A=合计 / 群列 SUM / 实际条数 / 折算 SUM",
          (ws["A33"].value, ws["B33"].value, ws["C33"].value, ws["D33"].value, ws["E33"].value),
          ("合计", "=SUM(B2:B32)", "=SUM(C2:C32)", 3, "=SUM(E2:E32)"))
    check("合计行 A 字体黑体 20 加粗",
          (ws["A33"].font.name, ws["A33"].font.size, ws["A33"].font.bold), ("黑体", 20, True))
    check("数据字体宋体 14 加粗", (ws["B6"].font.name, ws["B6"].font.size, ws["B6"].font.bold),
          ("宋体", 14, True))
    check("冻结首行首列", ws.freeze_panes, "B2")
    check("日期列宽/客群列宽", (ws.column_dimensions["A"].width, ws.column_dimensions["B"].width),
          (14, 12))
    wb.close()

    # 旧签名（不传 detail_sheets）兼容
    xlsx2 = TMP / "旧签名.xlsx"
    report.export_excel(str(xlsx2), t1h, t1r, t2h, t2r, meta)
    wb2 = load_workbook(str(xlsx2))
    check("旧签名导出仍为 2 张表", wb2.sheetnames, ["剪辑师月总数", "客户群累计"])
    wb2.close()
except Exception as e:
    check("export_excel 矩阵明细验证", f"ERR:{e}", "")

# ============================================================
print("== C. 统计页集成：身份隔离 ==")
# ============================================================
import seed_sandbox  # noqa: E402

seed_sandbox.main()
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

import store as store_mod  # noqa: E402

_orig_mpath = store_mod.SharedStore._migrations_marker_path
store_mod.SharedStore._migrations_marker_path = lambda self: TMP / "migrations.json"
st = store_mod.SharedStore(seed_sandbox.Z)
st.mark_migration_done("legacy_groups_v1")

_a = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
_b = str(seed_sandbox.ASSETS / "成片B_中剪_131s_无敏感信息.mp4")

o_a = st.submit_new(_a, owner="张三", editor="李四", source="editor", tier="高剪",
                    group_key="明细张三群", group_name="B12.25明细张三群")
o_a = st.confirm_order(o_a["orderId"], "张三")
check("张三单已锁定", o_a.get("status"), "locked")
o_b = st.submit_new(_b, owner="王五", editor="王芳", source="editor", tier="中剪",
                    group_key="明细王五群", group_name="B12.25明细王五群")
o_b = st.confirm_order(o_b["orderId"], "王五")
check("王五单已锁定", o_b.get("status"), "locked")

import main_window  # noqa: E402

win = main_window.MainWindow()
win.resize(1340, 880)
win.show()


def wait(sec=0.5):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.03)
    app.processEvents()


def wait_stat(tab, timeout=15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        w = getattr(tab, "worker", None)
        if w is not None and w.isRunning():
            time.sleep(0.03)
            continue
        for _ in range(6):
            app.processEvents()
            time.sleep(0.03)
        if getattr(tab, "meta", None) is not None:
            return
    app.processEvents()


def dnames(tab):
    return [s["name"] for s in (tab.meta.get("detail_sheets") or [])]


wait(1.0)

win._apply_identity("owner", "张三", save=True)
wait(0.8)
tab = win._find_tab("统计")
tab.refresh()
wait_stat(tab)
check("号主张三：只出现名下剪辑师的矩阵页", dnames(tab), ["李四-高剪"])
ds0 = tab.meta["detail_sheets"][0]
check("号主张三：明细含本单客群", "B12.25明细张三群" in ds0["groups"], True)
check("号主张三：不含王五名下剪辑师", "王芳-中剪" in dnames(tab), False)

win._apply_identity("editor", "李四", save=True)
wait(0.8)
tab = win._find_tab("统计")
tab.refresh()
wait_stat(tab)
check("剪辑师李四：只有本人矩阵页", dnames(tab), ["李四-高剪"])
check("剪辑师李四：明细含自己交付客群", "B12.25明细张三群" in tab.meta["detail_sheets"][0]["groups"], True)

all_orders = st.all_orders()
dn_all = [s["name"] for s in report.person_detail_sheets(all_orders, date.today().year, date.today().month)]
check("全量范围含所有剪辑师页", {"李四-高剪", "王芳-中剪"} <= set(dn_all), True)

# 用统计页 meta 现成 detail_sheets 直接导出（同 StatsTab.export 路径）
try:
    xlsx3 = TMP / "集成导出.xlsx"
    meta3 = {"year": tab.meta["year"], "month": tab.meta["month"], "as_of": str(tab.meta["as_of"]),
             "day": str(tab.meta.get("day", "")), "scope": tab.meta.get("scope_label", "")}
    t3 = list(tab.t3_rows)
    if t3:
        t3 = t3 + [report.sum_daily_rows(tab.t3_headers, t3)]
    report.export_excel(str(xlsx3), tab.t1_headers, tab.t1_rows, tab.t2_headers, tab.t2_rows, meta3,
                        t3_headers=tab.t3_headers, t3_rows=t3,
                        detail_sheets=tab.meta.get("detail_sheets"))
    wb3 = load_workbook(str(xlsx3))
    check("集成导出含矩阵明细 sheet", "李四-高剪" in wb3.sheetnames, True)
    check("集成导出保留 3 张汇总表",
          wb3.sheetnames[:3], ["剪辑师月总数", "客户群累计", "当日折算条数"])
    ws3 = wb3["李四-高剪"]
    vals = [str(v) for row in ws3.iter_rows(min_row=1, max_row=1, values_only=True) for v in row if v]
    check("集成导出矩阵表头含客群与两列", ("B12.25明细张三群" in vals and "实际条数" in vals and "折算条数" in vals), True)
    wb3.close()
except Exception as e:
    check("集成导出验证", f"ERR:{e}", "")

try:
    win._really_quit = True
    win.close()
    wait(0.3)
    win.deleteLater()
except Exception:
    pass

store_mod.SharedStore._migrations_marker_path = _orig_mpath
shutil.rmtree(str(TMP), ignore_errors=True)

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
