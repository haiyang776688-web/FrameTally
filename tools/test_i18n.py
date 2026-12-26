# -*- coding: utf-8 -*-
"""i18n（中英文切换 / 角色称谓替换）与 Excel 导出翻译测试（无需 Qt / ffmpeg）。"""
import sys
import tempfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import i18n  # noqa: E402
import report  # noqa: E402

fails = []


def check(cond, msg, extra=""):
    if not cond:
        fails.append(msg)
        print("FAIL:", msg, extra)


# ---------- 1) 中文模式：称谓替换
i18n.set_language("zh")
i18n.set_terms({"owner": "老板", "editor": "剪辑", "admin": "超管"})
check(i18n.tr("号主") == "老板", "tr zh owner term", i18n.tr("号主"))
check(i18n.tr("剪辑师称谓") == "剪辑称谓", "tr zh editor term", i18n.tr("剪辑师称谓"))
check(i18n.tr("管理员：管理") == "超管：管理", "tr zh admin term", i18n.tr("管理员：管理"))
check(i18n.tr("任务大厅") == "任务大厅", "tr zh no-term unchanged")
# 幂等：对已替换结果再次 tr 不应叠加
check(i18n.tr(i18n.tr("号主")) == "老板", "tr zh idempotent", i18n.tr(i18n.tr("号主")))
# 自定义称谓包含默认词时也不应叠加
i18n.set_terms({"owner": "新号主", "editor": "剪辑师", "admin": "管理员"})
a = i18n.tr("号主")
b = i18n.tr(a)
check(a == "新号主" and b == "新号主", "tr zh custom contains default word", f"{a!r}/{b!r}")
i18n.set_terms({})

# ---------- 2) 英文模式：词典 + 动态句式
i18n.set_language("en")
check(i18n.tr("任务大厅") == "Task Hall", "en exact", i18n.tr("任务大厅"))
check(i18n.tr("号主称谓") == "Owner label", "en exact 2", i18n.tr("号主称谓"))
check(i18n.tr("客户群：") == "Client group:", "en colon strip", i18n.tr("客户群："))
check(i18n.tr("已选 3 项") == "3 selected", "en pattern", i18n.tr("已选 3 项"))
check(i18n.tr("甲（待领 4）") == "甲 (4 pending)", "en tab pattern", i18n.tr("甲（待领 4）"))
check(i18n.tr("3.5 条") == "3.5 items", "en unit pattern", i18n.tr("3.5 条"))
check(i18n.tr("已登录：Editor · 李四") == "Signed in: Editor · 李四", "en status pattern", i18n.tr("已登录：Editor · 李四"))
check(i18n.tr("很长的未收录提示") == "很长的未收录提示", "en fallback keeps zh")
check(i18n.tr("Owner") == "Owner", "en idempotent")

# ---------- 3) Excel 导出：中文称谓 / 英文
def _headers_rows():
    h1 = ["人员", "身份", "本月成片数", "本月条数", "高剪条数", "其中号主自剪", "剪辑交付",
          "待确认单数", "待确认条数", "已退回单数", "已退回条数"]
    r1 = [{"人员": "张三", "身份": "号主自剪", "本月成片数": 1, "本月条数": 2, "高剪条数": 2,
           "其中号主自剪": 1, "剪辑交付": 0, "待确认单数": 0, "待确认条数": 0, "已退回单数": 0, "已退回条数": 0}]
    h2 = ["客户群", "号主", "累计成片数", "累计条数", "今日新增", "本期条数", "期次", "套餐期/到期", "备注"]
    r2 = [{"客户群": "示例客户群", "号主": "张三", "累计成片数": 1, "累计条数": 2, "今日新增": 0,
           "本期条数": 2, "期次": "1", "套餐期/到期": "—", "备注": "—"}]
    h3 = ["人员", "身份", "成片数", "高剪条数", "折算高剪条数"]
    r3 = [{"人员": "张三", "身份": "号主自剪", "成片数": 1, "高剪条数": 2, "折算高剪条数": 2}]
    return h1, r1, h2, r2, h3, r3


from openpyxl import load_workbook  # noqa: E402

td = tempfile.mkdtemp(prefix="i18n_test_")
h1, r1, h2, r2, h3, r3 = _headers_rows()
meta = {"year": 2026, "month": 12, "as_of": "2026-12-26", "day": "2026-12-26", "owner_scope": "张三"}

i18n.set_language("zh")
i18n.set_terms({"owner": "老板", "editor": "剪辑", "admin": "超管"})
p1 = Path(td) / "zh.xlsx"
report.export_excel(str(p1), h1, r1, h2, r2, meta, h3, r3)
wb = load_workbook(str(p1))
ws = wb[wb.sheetnames[0]]
vals = [c.value for row in ws.iter_rows(min_row=1, max_row=4) for c in row if c.value is not None]
check(ws.cell(row=3, column=1).value == "人员", "zh export header", ws.cell(row=3, column=1).value)
check("老板" in str(ws.cell(row=3, column=6).value), "zh export header term", ws.cell(row=3, column=6).value)
check(ws.cell(row=4, column=2).value == "老板自剪", "zh export cell term", ws.cell(row=4, column=2).value)
check("老板" in ws.cell(row=1, column=1).value, "zh export title term", ws.cell(row=1, column=1).value)

i18n.set_terms({})
i18n.set_language("en")
p2 = Path(td) / "en.xlsx"
report.export_excel(str(p2), h1, r1, h2, r2, meta, h3, r3)
wb2 = load_workbook(str(p2))
check(wb2.sheetnames == ["Editor Monthly Total", "Client Group Cumulative", "Daily Converted Items"],
      "en sheet names", wb2.sheetnames)
ws = wb2[wb2.sheetnames[0]]
check(ws.cell(row=3, column=1).value == "Person", "en header person", ws.cell(row=3, column=1).value)
check(ws.cell(row=4, column=2).value == "Owner Self-edit", "en cell value", ws.cell(row=4, column=2).value)
check("Editor Monthly Total" in ws.cell(row=1, column=1).value and "Owner 张三 only" in ws.cell(row=1, column=1).value,
      "en title", ws.cell(row=1, column=1).value)
ws2 = wb2[wb2.sheetnames[1]]
check(ws2.cell(row=3, column=2).value == "Owner", "en owner header", ws2.cell(row=3, column=2).value)
check("Client Group Cumulative" in ws2.cell(row=1, column=1).value, "en title2", ws2.cell(row=1, column=1).value)

i18n.set_language("zh")
i18n.set_terms({})

if fails:
    print("FAILURES:", len(fails))
    sys.exit(1)
print("I18N_OK")
