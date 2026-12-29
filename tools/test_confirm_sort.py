# -*- coding: utf-8 -*-
"""待确认卡片排序新规则回归测试（只操作 sandbox）：

- 分组顺序：待确认 → 已退回 → 已锁定；
- 待确认内返修重交固定排普通新单前（即使提交时间更早），组内按最新提交时间倒序；
- 已锁定按锁定时间倒序、已退回按退回时间倒序（卡片显示时间与排序时间一致）；
- 确认/退回后立即按新规则重排（不再留在旧位置），卡片短暂高亮；改档等状态不变操作仍保留位置。
"""
import copy
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

import seed_sandbox  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(("  OK  " if ok else " FAIL ") + f"{name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        fails.append(name)


def clean_tree(p: Path):
    p = Path(p)
    if not p.exists():
        return
    if p.is_file():
        try:
            p.unlink()
        except Exception:
            pass
        return
    for root, dirs, files in os.walk(str(p), topdown=False):
        for f in files:
            try:
                os.unlink(os.path.join(root, f))
            except Exception:
                pass
        for d in dirs:
            try:
                os.rmdir(os.path.join(root, d))
            except Exception:
                pass
    try:
        os.rmdir(str(p))
    except Exception:
        pass


print("== 1. 准备沙盘与窗口 ==")
clean_tree(ROOT / "sandbox")
seed_sandbox.main()

from PySide6.QtWidgets import QApplication  # noqa: E402
import main_window  # noqa: E402

app = QApplication(sys.argv)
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
confirm = win._find_tab("待确认")
confirm._enqueue_missing = lambda: None   # 测试里不跑后台检测
confirm.filter_combo.setCurrentText("全部")
confirm.editor_combo.setCurrentText("全部剪辑师")


def mk(oid, status, submitted, locked="", returned="", rework=False):
    events = []
    if rework:
        events = [
            {"ts": "2026-12-25T08:00:00", "type": "submit", "v": 1},
            {"ts": "2026-12-25T09:00:00", "type": "return", "kind": "rework", "v": 1},
            {"ts": submitted, "type": "revise", "v": 2},
        ]
    return {
        "orderId": oid, "owner": "张三", "editor": "李四", "source": "editor",
        "status": status,
        "statusText": {"pending": "待确认", "locked": "已锁定", "returned": "已退回"}[status],
        "tier": "高剪", "count": 1.0,
        "lockedCount": 1.0 if status == "locked" else None,
        "lockedTier": "高剪" if status == "locked" else None,
        "durationSec": 60.0, "version": 2 if rework else 1,
        "versions": ([{"version": 1, "createdAt": "2026-12-25T08:00:00"}] if rework else []) +
                    [{"version": 2 if rework else 1, "tier": "高剪", "count": 1.0,
                      "durationSec": 60.0, "createdAt": submitted, "storedRel": "",
                      "groupKey": "排序测试群", "groupName": "排序测试群"}],
        "groupKey": "排序测试群", "groupName": "排序测试群", "contractId": "",
        "submittedAt": submitted,
        "lockedAt": locked or None,
        "returnedAt": returned or None,
        "dir": "", "filePath": "", "storedRel": "", "review": None,
        "returnedBy": None, "returnReason": "", "returnedKind": "rework" if rework else "",
        "feedbackNotes": [], "feedbackImages": [], "feedbackRel": [], "events": events,
        "lockedBy": None, "note": "",
    }


print("== 2. 新排序规则 ==")
orders = [
    mk("P-NEW", "pending", "2026-12-26T11:00:00"),
    mk("P-REWORK", "pending", "2026-12-26T09:00:00", rework=True),
    mk("P-NEW2", "pending", "2026-12-26T10:00:00"),
    # 已退回：按退回时间倒序（R2 退回更晚，即使提交更早）
    mk("R1", "returned", "2026-12-26T11:00:00", returned="2026-12-26T08:00:00"),
    mk("R2", "returned", "2026-12-26T07:00:00", returned="2026-12-26T09:00:00"),
    # 已锁定：按锁定时间倒序（L2 锁定更晚，即使提交更早）
    mk("L1", "locked", "2026-12-26T12:00:00", locked="2026-12-26T08:00:00"),
    mk("L2", "locked", "2026-12-26T07:00:00", locked="2026-12-26T10:00:00"),
]
confirm.orders_all = copy.deepcopy(orders)
confirm._build_group_candidates("张三")
confirm._fill(force=True)
order = list(confirm.row_oids)
check("分组：待确认(返修重居首) → 已退回 → 已锁定",
      order,
      ["P-REWORK", "P-NEW", "P-NEW2", "R2", "R1", "L2", "L1"])
check("返修重交比更晚提交的普通新单还靠前",
      order.index("P-REWORK") < order.index("P-NEW"), True)

# 筛选只看已锁定时仍按锁定时间倒序
confirm.filter_combo.setCurrentText("已锁定")
confirm._fill(force=True)
check("已锁定筛选按锁定时间倒序", list(confirm.row_oids), ["L2", "L1"])
confirm.filter_combo.setCurrentText("待确认")
confirm._fill(force=True)
check("待确认筛选返修重交在最前", list(confirm.row_oids), ["P-REWORK", "P-NEW", "P-NEW2"])
confirm.filter_combo.setCurrentText("全部")
confirm._fill(force=True)

print("== 3. 卡片显示时间与排序时间一致 ==")
by_oid = {o["orderId"]: o for o in confirm.orders_all}
show_l1, tip_l1 = confirm._card_time_info(by_oid["L1"])
show_r2, tip_r2 = confirm._card_time_info(by_oid["R2"])
show_p, tip_p = confirm._card_time_info(by_oid["P-NEW"])
show_rw, tip_rw = confirm._card_time_info(by_oid["P-REWORK"])
check("已锁定卡片显示「锁定 12-26 08:00」", show_l1, "锁定 12-26 08:00")
check("已退回卡片显示「退回 12-26 09:00」", show_r2, "退回 12-26 09:00")
check("待确认卡片显示「提交 12-26 11:00」", show_p, "提交 12-26 11:00")
check("返修重交卡片显示最新提交时间", show_rw, "提交 12-26 09:00")
check("已锁定 tooltip 含锁定时间", "锁定时间：2026-12-26 08:00" in tip_l1, True)
_rw_ret = copy.deepcopy(by_oid["R2"])
_rw_ret["returnedKind"] = "rework"
_, tip_rwret = confirm._card_time_info(_rw_ret)
check("返修退回单 tooltip 含返修退回时间", "返修退回时间：2026-12-26 09:00" in tip_rwret, True)
check("待确认 tooltip 含最新提交与V号", ("最新提交：2026-12-26 11:00" in tip_p and "V1" in tip_p), True)
# 卡片上实际显示文本
card_l1 = confirm._cards.get("L1")
card_p = confirm._cards.get("P-NEW")
check("卡片已构建", card_l1 is not None and card_p is not None, True)

print("== 4. 确认 / 退回后立即按新规则重排 + 高亮 ==")
confirm.orders_all = [
    mk("PA", "pending", "2026-12-26T10:00:00"),
    mk("PB", "pending", "2026-12-26T09:00:00"),
    mk("L-OLD", "locked", "2026-12-25T09:00:00", locked="2026-12-25T10:00:00"),
]
confirm._fill(force=True)
check("确认前顺序", list(confirm.row_oids), ["PA", "PB", "L-OLD"])
pa_new = copy.deepcopy(confirm.orders_all[0])
pa_new.update({"status": "locked", "statusText": "已锁定", "lockedAt": "2026-12-26T12:00:00",
               "lockedTier": "高剪", "lockedCount": 1.0})
confirm._apply_orders_local([pa_new])
wait(0.2)
check("确认后立即重排（PB待确认 → PA刚锁定最前 → L-OLD）",
      list(confirm.row_oids), ["PB", "PA", "L-OLD"])
_card_pa = confirm._cards.get("PA")
check("刚确认卡片短暂高亮", bool(_card_pa.property("flash")) if _card_pa is not None else False, True)
# 退回 PB：应立刻落到已退回组（排到已锁定组前面）
pb_upd = copy.deepcopy(next(o for o in confirm.orders_all if o["orderId"] == "PB"))
pb_upd.update({"status": "returned", "statusText": "已退回",
               "returnedAt": "2026-12-26T12:05:00", "returnedKind": "return"})
confirm._apply_orders_local([pb_upd])
wait(0.2)
check("退回后立即重排（PB已退回 → PA已锁定 → L-OLD）",
      list(confirm.row_oids), ["PB", "PA", "L-OLD"])
# 状态不变的改档：不改变位置
pa_tier = copy.deepcopy(next(o for o in confirm.orders_all if o["orderId"] == "PA"))
pa_tier.update({"tier": "中剪", "lockedTier": "中剪", "count": 1.5, "lockedCount": 1.5})
confirm._apply_orders_local([pa_tier])
wait(0.2)
check("状态不变（改档）保持原位置", list(confirm.row_oids), ["PB", "PA", "L-OLD"])

# 关闭
try:
    cfg = win.cfg
    cfg["last_user"] = {"role": "editor", "name": "李四"}
    import config as appcfg
    appcfg.save_config(cfg)
except Exception:
    pass
win._really_quit = True
win.close()
wait(0.3)
win.deleteLater()

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
