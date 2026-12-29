# -*- coding: utf-8 -*-
"""v2.0.1 回归测试：任务大厅『指派』支持号主 + 菜单按号主分组。

覆盖：
A. library.assign_task：可指派给号主（改名（号主名）、记录 claimedBy/assignedBy/copyStatus、日志 assigneeRole=owner）；
   号主被指派后可 fetch_assigned_local 拉取到本地；指派给自己被拒（提示直接领取）；不存在账号仍报错；
   管理员可指派号主/剪辑师；原有指派剪辑师流程不受影响；
B. 任务大厅菜单：_assign_groups / _build_assign_menu 按号主分组（每组 = 号主 + 该号主名下剪辑师），
   排除操作人自己，操作人自己的号主组排最前，未绑定号主的剪辑师进「未绑定号主」组。
"""
import json
import os
import shutil
import sys
import tempfile
import time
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
import library  # noqa: E402
from store import SharedStore  # noqa: E402

cfg0 = appcfg.load_config()
store = SharedStore(cfg0["shared_root"])
items = library.scan_tasks(store, cfg0, days_back=0)


def find(kw):
    return next(i for i in items if kw in i["name"])


TMP = Path(tempfile.mkdtemp(prefix="v201_assign_"))

# ============================================================
print("== A. 指派给号主（library） ==")
# ============================================================
it_ski = find("示例客户群A")

try:
    library.assign_task(store, it_ski, "张三", "张三")
    check("不能指派给自己", True, False)
except Exception as e:
    check("指派给自己被拒并提示直接领取", ("不能指派给自己" in str(e) and "领取" in str(e)), True)

try:
    library.assign_task(store, it_ski, "查无此人", "张三")
    check("不存在账号应报错", True, False)
except Exception as e:
    check("不存在账号报错含「不在账号名单」", "不在账号名单" in str(e), True)

res = library.assign_task(store, it_ski, "王五", "张三")
check("号主可被指派：改名带（王五）", res["new_name"], "（王五）B11.27示例客户群A文案剪辑一个月")
named = {**it_ski, "path": str(Path(it_ski["path"]).with_name(res["new_name"])), "name": res["new_name"]}
check("指派后目录存在", Path(named["path"]).is_dir(), True)
rec = library._find_claim_record(store, named)[0]
check("记录 claimedBy/assignedBy/copyStatus",
      (rec.get("claimedBy"), rec.get("assignedBy"), rec.get("copyStatus")),
      ("王五", "张三", "assigned"))
ops_lines = []
try:
    ops_lines = [json.loads(x) for x in (store.sys_dir / "ops.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
except Exception:
    pass
as_ops = [x for x in ops_lines if x.get("op") == "assign" and (x.get("detail") or {}).get("editor") == "王五"]
check("指派日志 assigneeRole=owner",
      bool(as_ops) and (as_ops[-1].get("detail") or {}).get("assigneeRole"), "owner")

# 号主被指派后：任务大厅『复制到本地』→ fetch_assigned_local 可拉取
cfg_o = dict(cfg0)
cfg_o["local_root"] = str(TMP / "local_dabo")
res_f = library.fetch_assigned_local(store, cfg_o, named, "王五", progress_cb=lambda *a: None)
check("号主被指派后可复制到本地", Path(res_f["local_path"]).is_dir(), True)
check("复制到本地含素材", len(list(Path(res_f["local_path"]).rglob("*.mp4"))) >= 1, True)
rec2 = library._find_claim_record(store, named)[0]
check("拉取后 copyStatus=copied", rec2.get("copyStatus"), "copied")

# 管理员指派：号主 / 剪辑师都可
it_friend = find("示例客户群B")
res_adm_owner = library.assign_task(store, it_friend, "王五", "管理员")
check("管理员可把任务指派给号主", res_adm_owner["new_name"].startswith("（王五）"), True)
it_re = find("复购10.13")
res_adm_ed = library.assign_task(store, it_re, "李四", "管理员")
check("管理员指派剪辑师仍正常", res_adm_ed["new_name"].startswith("（李四）"), True)

# ============================================================
print("== B. 指派菜单按号主分组 ==")
# ============================================================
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


wait(1.0)

win._apply_identity("owner", "张三", save=True)
wait(0.8)
hall = win._find_tab("任务大厅")
g11 = hall._assign_groups()
titles11 = [t for t, _ in g11]
check("号主张三：自己号主组排最前", titles11[:2], ["号主：张三", "号主：王五"])
names11 = [nm for _, its in g11 for nm, _ in its]
check("号主张三：菜单不含自己", "张三" in names11, False)
g_sy = dict(g11).get("号主：张三") or []
check("号主张三：本组含名下剪辑师（李四/王芳）",
      {nm for nm, r in g_sy if r == "剪辑师"} >= {"李四", "王芳"}, True)
g_db = dict(g11).get("号主：王五") or []
check("号主张三：王五组含王五（号主）", ("王五", "号主") in g_db, True)
check("号主张三：王芳不重复出现在两个组",
      [nm for _, its in g11 for nm, _ in its].count("王芳"), 1)

# 菜单动作：分组标题禁用、指派项可用
fake_it = {"name": "测试任务", "path": str(ROOT / "sandbox" / "Z")}
ab = hall._build_assign_menu(fake_it)
acts = [(a.text(), a.isEnabled()) for a in ab.menu().actions() if a.text()]
check("菜单含分组标题（禁用）", ("号主：张三", False) in acts and ("号主：王五", False) in acts, True)
check("菜单含指派剪辑师项", ("指派给：李四（剪辑师）", True) in acts, True)
check("菜单含指派号主项", ("指派给：王五（号主）", True) in acts, True)
check("菜单不含自己", any("张三" in t and t.startswith("指派给") for t, _ in acts), False)

# 号主 王五：自己的号主组排最前，组内含绑定剪辑师王芳，不含自己
win._apply_identity("owner", "王五", save=True)
wait(0.8)
hall = win._find_tab("任务大厅")
gdb = hall._assign_groups()
titles_db = [t for t, _ in gdb]
check("号主王五：自己号主组排最前", titles_db[0], "号主：王五")
g_db2 = dict(gdb)["号主：王五"]
check("号主王五：本组含王芳（剪辑师）", ("王芳", "剪辑师") in g_db2, True)
names_db = [nm for _, its in gdb for nm, _ in its]
check("号主王五：菜单不含自己", "王五" in names_db, False)
check("号主王五：菜单含其他号主张三（号主）", ("张三", "号主") in gdb[1][1], True)

# 未绑定号主的剪辑师 → 「未绑定号主」组
try:
    hall.mw.store.add_editor("小新")
except Exception as e:
    print("  ! add_editor:", e)
gdb3 = hall._assign_groups()
rest = dict(gdb3).get("未绑定号主") or []
check("未绑定号主的剪辑师进兜底组", ("小新", "剪辑师") in rest, True)

try:
    win._really_quit = True
    win.close()
    wait(0.3)
    win.deleteLater()
except Exception:
    pass

shutil.rmtree(str(TMP), ignore_errors=True)

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
