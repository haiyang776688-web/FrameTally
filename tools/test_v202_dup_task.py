# -*- coding: utf-8 -*-
"""v2.0.2 回归测试：同一客群同一天两个同名/仅括号不同的文件夹，各自独立领取记录（不互相覆盖）。

复现场景（用户反馈）：
  1) 文件夹 A「12.11…」被 王芳 领取 → 改名「（王芳）12.11…」，领取记录写在 task_key；
  2) 同客户又来素材，同日新建文件夹 B「12.11…」（与（王芳）… 同目录共存）→ 被 陈景清 领取 → 改名「（陈景清）12.11…」；
     旧版两者去括号基础名相同 → task_key 相同 → 陈的领取把 王芳 的记录覆盖 → 王芳加个人标签报“该任务由「陈景清」领取”。

验证：
A. 王芳 先领 A 后，未领取的同名 B 用原 key 查记录不会错配到 王芳 的活跃记录；
B. 陈 领取 B（即使按旧逻辑拿到相同 key）自动分配带 ~后缀 的独立 key，不覆盖 王芳 的记录；
C. 重新扫描：A/B 两条 task_key 不同（B 的 key 改名后仍稳定=领取时返回的 key），各自记录/标签互不影响；
D. 王芳加标签成功、陈加标签独立；王芳放弃不影响陈的记录与标签；
E. 陈移动任务：新 key 保留 ~后缀，记录/标签随迁移，王芳的记录不受影响；
F. 普通单文件夹任务 key 不变（无后缀），老数据兼容。
"""
import os
import sys
import shutil
import time
from datetime import date, timedelta
from pathlib import Path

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

cfg = appcfg.load_config()
store = SharedStore(cfg["shared_root"])
try:
    store.add_editor("陈景清")
except Exception as e:
    print("  ! add_editor:", e)
check("陈景清已在剪辑师名单", "陈景清" in store.editor_names(), True)

items = library.scan_tasks(store, cfg, days_back=0)
it = next(i for i in items if "示例客户群A" in i["name"])
orig_base = it["base_name"]
ddir = Path(it["path"]).parent
K = it["task_key"]
check("普通单文件夹任务 key 无后缀", "~" in K, False)

# ---- A. 王芳 领取 A ----
res_lin = library.claim_task(store, cfg, it, "王芳", copy_enabled=False)
check("王芳领取改名", res_lin["new_name"], f"（王芳）{orig_base}")
check("王芳领取记录 taskKey 为原 key", res_lin.get("taskKey"), K)
path_lin = ddir / res_lin["new_name"]
it_lin = {**it, "name": res_lin["new_name"], "path": str(path_lin), "claimed_by": "王芳"}
rec_lin = library._find_claim_record(store, it_lin)[0]
check("王芳记录 claimedBy=王芳", (rec_lin or {}).get("claimedBy"), "王芳")

# 同名未领取 B（用原 key）查记录不应错配到 王芳 的活跃记录
rec_wrong, _p = library._find_claim_record(store, {"task_key": K, "name": orig_base})
check("未领取的同名 B 不会错配到 王芳 的活跃记录", rec_wrong, None)

# ---- B. 同目录新建同名文件夹 B，被 陈景清 领取（模拟旧扫描拿到相同 key K）----
bpath = ddir / orig_base
bpath.mkdir(parents=True, exist_ok=True)
(bpath / "素材说明.txt").write_text("same group new material", encoding="utf-8")
itB_stale = {**it, "name": orig_base, "path": str(bpath), "claimed_by": "", "task_key": K}
res_chen = library.claim_task(store, cfg, itB_stale, "陈景清", copy_enabled=False)
check("陈景清领取改名", res_chen["new_name"], f"（陈景清）{orig_base}")
check("陈景清领取自动分配带 ~ 后缀的独立 key", ("~" in (res_chen.get("taskKey") or "") and res_chen["taskKey"] != K), True)
check("王芳的记录未被覆盖（仍为王芳）", (store.claim_path(K).exists() and library._find_claim_record(store, it_lin)[0].get("claimedBy")), "王芳")
path_chen = ddir / res_chen["new_name"]
rec_chen = library._find_claim_record(store, {**it, "name": res_chen["new_name"], "path": str(path_chen)})[0]
check("陈的记录 claimedBy=陈景清", (rec_chen or {}).get("claimedBy"), "陈景清")
check("两份记录在不同文件", store.claim_path(K).resolve() != store.claim_path(res_chen["taskKey"]).resolve(), True)

# ---- C. 重新扫描：两条 key 不同且稳定 ----
items2 = library.scan_tasks(store, cfg, dates=[date.today()])
itA = next(i for i in items2 if i["name"] == f"（王芳）{orig_base}")
itB = next(i for i in items2 if i["name"] == f"（陈景清）{orig_base}")
check("扫描后两条 task_key 不同", itA["task_key"] != itB["task_key"], True)
check("A 保持原 key（已有记录名匹配）", itA["task_key"], K)
check("B 的 ~后缀 key 改名后稳定=领取时返回的 key", itB["task_key"], res_chen["taskKey"])

# ---- D. 各自加个人标签 ----
tag_lin = library.set_task_tag(store, itA, "王芳", {"status": "doing", "order": "1", "note": "先做这条"})
check("王芳加标签成功", (tag_lin.get("status"), tag_lin.get("note"), tag_lin.get("by")), ("doing", "先做这条", "王芳"))
tag_chen = library.set_task_tag(store, itB, "陈景清", {"status": "todo", "order": "2", "note": "等素材齐"})
check("陈景清加标签成功", (tag_chen.get("note"), tag_chen.get("by")), ("等素材齐", "陈景清"))
r_lin2 = library._find_claim_record(store, itA)[0]
r_chen2 = library._find_claim_record(store, itB)[0]
check("两人标签互不覆盖",
      ((r_lin2.get("personalTag") or {}).get("note"), (r_chen2.get("personalTag") or {}).get("note")),
      ("先做这条", "等素材齐"))

# 陈景清再改一次自己的标签，不影响王芳
library.set_task_tag(store, itB, "陈景清", {"status": "done", "order": "2", "note": "已完成"})
check("陈改标签后王芳的标签仍在",
      (library._find_claim_record(store, itA)[0].get("personalTag") or {}).get("note"), "先做这条")

# ---- E. 王芳放弃 A，不影响陈的记录与标签 ----
res_rel = library.release_task(store, itA, "王芳")
check("王芳放弃后恢复原名", res_rel.get("new_name"), orig_base)
check("放弃后王芳记录标记 released", library._find_claim_record(store, {"task_key": K, "name": orig_base})[0].get("status"), "released")
r_chen3 = library._find_claim_record(store, itB)[0]
check("王芳放弃不影响陈的记录与标签",
      (r_chen3.get("claimedBy"), (r_chen3.get("personalTag") or {}).get("note")), ("陈景清", "已完成"))

# 陈移动任务到明天：新 key 保留 ~后缀，记录/标签随迁移
items3 = library.scan_tasks(store, cfg, dates=[date.today()])
itB3 = next(i for i in items3 if i["name"] == f"（陈景清）{orig_base}")
tomorrow = date.today() + timedelta(days=1)
res_mv = library.move_task(store, itB3, tomorrow, "陈景清")
check("移动后新 key 保留 ~后缀", ("~" in (res_mv.get("taskKey") or "")), True)
check("移动后旧 key 文件已删除", store.claim_path(itB3["task_key"]).exists(), False)
rec_mv = library._find_claim_record(store, {"task_key": res_mv["taskKey"], "name": f"（陈景清）{orig_base}"})[0]
check("移动后记录/标签随迁", ((rec_mv or {}).get("claimedBy"), ((rec_mv or {}).get("personalTag") or {}).get("note")),
      ("陈景清", "已完成"))
check("王芳的已放弃记录仍在原 key", store.claim_path(K).exists(), True)

# ---- F. 普通单文件夹任务不受影响 ----
it_other = next(i for i in items2 if "复购10.13" in i["name"])
check("其他单文件夹任务 key 无后缀", "~" in it_other["task_key"], False)
res_o = library.claim_task(store, cfg, it_other, "李四", copy_enabled=False)
check("普通任务领取仍用原 key", res_o.get("taskKey"), it_other["task_key"])

# ---- G. 老数据自愈：旧版已被覆盖（K 记录变成陈的、王芳的文件夹还在）→ 升级后王芳仍可加标签 ----
it_old = next(i for i in items if "示例客户群B" in i["name"])
base2 = it_old["base_name"]
K2 = it_old["task_key"]
ddir2 = Path(it_old["path"]).parent
res_lin2 = library.claim_task(store, cfg, it_old, "王芳", copy_enabled=False)
check("老数据场景：王芳先领 A2", res_lin2["new_name"], f"（王芳）{base2}")
b2 = ddir2 / base2
b2.mkdir(parents=True, exist_ok=True)
# 模拟旧版：陈领 B2 时直接覆盖了 K2 的记录（不经过新防撞逻辑）
b2_new = ddir2 / f"（陈景清）{base2}"
os.rename(str(b2), str(b2_new))
old_overwrite = {
    "taskKey": K2, "owner": it_old["owner"], "date": it_old["date"], "dateDir": it_old["date_dir"],
    "originalName": base2, "newName": b2_new.name, "baseName": base2, "claimedBy": "陈景清",
    "claimedAt": "", "status": "active", "assignedBy": "", "localPath": "", "copyStatus": "assigned",
}
store.save_claim(K2, old_overwrite)
items4 = library.scan_tasks(store, cfg, dates=[date.today()])
itA2 = next(i for i in items4 if i["name"] == f"（王芳）{base2}")
itB2 = next(i for i in items4 if i["name"] == f"（陈景清）{base2}")
check("老数据：已领取的 B2 保留原 key，A2 自动分到 ~后缀 key",
      (itB2["task_key"], "~" in itA2["task_key"]), (K2, True))
check("老数据：A2 当前查不到自己的记录（旧版被覆盖）", library._find_claim_record(store, itA2)[0], None)
tag_fix = library.set_task_tag(store, itA2, "王芳", {"status": "doing", "order": "", "note": "老数据恢复"})
check("老数据：王芳加标签成功并自动补回自己的领取记录",
      ((tag_fix or {}).get("note"), (library._find_claim_record(store, itA2)[0] or {}).get("claimedBy")),
      ("老数据恢复", "王芳"))
check("老数据：陈的记录仍是陈的、不受影响",
      (library._find_claim_record(store, itB2)[0] or {}).get("claimedBy"), "陈景清")

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
