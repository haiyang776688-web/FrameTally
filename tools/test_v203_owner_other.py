# -*- coding: utf-8 -*-
"""v2.0.3 回归测试：号主自剪页可选择其他号主交付（交付他人 → 进入对方「待确认」由其确认后锁定）。

覆盖：
A. store：号主自剪给其他号主（owner=王五, editor=张三, source=owner_self）→ pending 不自动锁定；
   接收号主 王五 confirm_order 后 locked；自剪给自己（owner==editor）仍直接 locked；返修：交付他人的自剪单
   返修后回到 pending，自剪给自己的返修后仍直接 locked；
B. 导出矩阵明细：交付给他人的自剪单仍归提交人（editor 张三）页 `张三-高剪` 而不是接收号主；
C. 界面：号主自剪页号主下拉列出全部号主、默认自己且可切换；返修模式禁用、切回新单恢复启用；
   交付给他人的自剪单仍显示在提交人「我的交付记录」与返修下拉里；接收号主待确认页能看到该待确认单。
"""
import os
import sys
import time
from datetime import date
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


import seed_sandbox  # noqa: E402

seed_sandbox.main()

import config as appcfg  # noqa: E402
import report  # noqa: E402
from store import SharedStore  # noqa: E402

cfg = appcfg.load_config()
store = SharedStore(cfg["shared_root"])
ASSETS = seed_sandbox.ASSETS
A = str(ASSETS / "成片A_高剪_62s_含三类信息.mp4")
B = str(ASSETS / "成片B_中剪_131s_无敏感信息.mp4")
C = str(ASSETS / "成片C_高剪_95s_仅手机号.mp4")

print("== A. store：号主自剪交付他人进入待确认 ==")
o_other = store.submit_new(A, owner="王五", editor="张三", source="owner_self", tier="高剪",
                           group_key="跨号主自剪群", group_name="B12.25跨号主自剪群")
check("交付他人：归属/提交人/来源", (o_other["owner"], o_other["editor"], o_other["source"]),
      ("王五", "张三", "owner_self"))
check("交付他人：状态为待确认（不自动锁定）", (o_other["status"], o_other["lockedCount"]), ("pending", None))
check("交付他人：成片存到接收号主目录", "/王五/" in Path(o_other["filePath"]).as_posix(), True)

o_self = store.submit_new(B, owner="张三", editor="张三", source="owner_self", tier="中剪",
                          group_key="自剪自己群", group_name="B12.25自剪自己群")
check("自剪给自己：仍直接锁定", (o_self["status"], o_self["lockedCount"]), ("locked", o_self["lockedCount"]))
check("自剪给自己：有锁定条数", float(o_self["lockedCount"] or 0) > 0, True)

# 返修：交付他人的自剪单返修后回到待确认
o_other2 = store.submit_revision(o_other["orderId"], C, editor="张三", tier="高剪", note="改一版")
check("交付他人的自剪单返修后回到待确认", (o_other2["status"], o_other2["owner"], o_other2["editor"], o_other2["version"]),
      ("pending", "王五", "张三", 2))
# 返修：自剪给自己的单返修后仍直接锁定
o_self2 = store.submit_revision(o_self["orderId"], C, editor="张三", tier="中剪", note="自己改")
check("自剪给自己的单返修后仍锁定", (o_self2["status"], o_self2["version"]), ("locked", 2))

# 接收号主确认 → 锁定，提交人/来源不变
o_locked = store.confirm_order(o_other["orderId"], "王五")
check("接收号主确认后锁定", (o_locked["status"], o_locked["lockedBy"], o_locked["editor"], o_locked["source"]),
      ("locked", "王五", "张三", "owner_self"))

print("== B. 导出矩阵明细归属 ==")
Y, M = date.today().year, date.today().month
sheets = report.person_detail_sheets(store.all_orders(), Y, M)
smap = {s["name"]: s for s in sheets}
_sy_has = any(any("跨号主自剪群" in g for g in s["groups"]) for s in sheets if s["name"].startswith("张三-"))
check("交付他人的自剪单归提交人 张三 的页", ("张三-高剪" in smap and _sy_has), True)
check("不归接收号主 王五 的页（王五无自剪页）", "王五-高剪" in smap, False)
_grp = [s for s in sheets if s["name"].startswith("张三-") and "B12.25跨号主自剪群" in s["groups"]]
check("提交人页含跨号主自剪单条数", bool(_grp) and _grp[0]["total_actual"] >= 1, True)

print("== C. 界面：号主自剪页下拉 / 记录 / 接收方待确认 ==")
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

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


def wait_until(cond, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    app.processEvents()
    return bool(cond())


wait(1.0)
win._apply_identity("owner", "张三", save=True)
wait(0.8)
tab = win._find_tab("交付")
check("号主『交付』标签页存在", tab is not None, True)
items = [tab.owner_combo.itemText(i) for i in range(tab.owner_combo.count())]
check("号主下拉列出全部号主", {"张三", "王五"} <= set(items), True)
check("默认选中当前号主自己", tab.owner_combo.currentText(), "张三")
check("新单模式下拉启用（可切换其他号主）", tab.owner_combo.isEnabled(), True)

# 切换到其他号主王五
tab.owner_combo.setCurrentText("王五")
wait(0.3)
check("可切换选择其他号主", tab.owner_combo.currentText(), "王五")

# 返修模式禁用号主下拉，切回新单恢复启用
tab.type_combo.setCurrentIndex(1)
wait(0.2)
check("返修模式号主下拉禁用", tab.owner_combo.isEnabled(), False)
tab.type_combo.setCurrentIndex(0)
wait(0.2)
check("切回新单号主下拉恢复启用", (tab.owner_combo.isEnabled(), tab.owner_combo.currentText()), (True, "王五"))

# 提交人的交付记录 / 返修下拉包含交付给王五的自剪单
ok_hist = wait_until(lambda: any((o.get("orderId") == o_other["orderId"]) for o in (tab._hist_all or [])), timeout=10)
check("提交人交付记录含交付他人的自剪单", ok_hist, True)
tab.type_combo.setCurrentIndex(1)
wait(0.3)
rev_ids = [tab.rev_combo.itemData(i) for i in range(tab.rev_combo.count())]
check("提交人返修下拉含交付他人的自剪单", o_other["orderId"] in rev_ids, True)
tab.type_combo.setCurrentIndex(0)
wait(0.2)

# 接收号主王五：待确认页能看到该待确认单（用新提交的一张 pending 单验证）
o_new = store.submit_new(B, owner="王五", editor="张三", source="owner_self", tier="中剪",
                         group_key="跨号主自剪群2", group_name="B12.25跨号主自剪群2")
win._apply_identity("owner", "王五", save=True)
wait(0.8)
confirm_tab = win._find_tab("待确认")
confirm_tab.refresh(auto=False)
ok_pend = wait_until(lambda: any((o.get("orderId") == o_new["orderId"] and o.get("status") == "pending")
                                 for o in (getattr(confirm_tab, "orders_all", None) or [])), timeout=12)
check("接收号主待确认页看到该待确认自剪单", ok_pend, True)

try:
    win._really_quit = True
    win.close()
    wait(0.3)
    win.deleteLater()
except Exception:
    pass

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
