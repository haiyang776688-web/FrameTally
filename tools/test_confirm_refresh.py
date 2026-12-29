# -*- coding: utf-8 -*-
"""待确认页刷新性能优化回归测试（只操作 sandbox）：

- 订单刷新不再等待客群目录扫描（scan 放后台，慢扫描不拖住新单卡片显示）；
- 刷新进行中又来的刷新请求会合并（完成后补刷一次，不丢刷新、不并发起线程）；
- 自动刷新在扫描结果新鲜时不重复扫描，超过 5 分钟才后台补扫；
- 本号主订单无变化（只有其他号主变化）时，提醒轮询不触发待确认页刷新；
- 卡片墙增量布局：复用卡片不重建，位置与网格一致，增删改后网格项数量正确；
- 缩略图请求只覆盖可视区附近卡片，不再遍历/请求全部卡片。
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
import library  # noqa: E402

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


def wait_until(cond, timeout=8.0, step=0.03):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(step)
    app.processEvents()
    return bool(cond())


wait(1.0)
win._apply_identity("owner", "张三", save=False)
wait(0.8)
win._stop_notify()
try:
    win._stop_dir_watchers()
except Exception:
    pass
confirm = win._find_tab("待确认")
win.tabs.setCurrentWidget(confirm)
wait(0.3)
confirm.timer.stop()
confirm._enqueue_missing = lambda: None
confirm._detect_skipped = set()
confirm.filter_combo.setCurrentText("全部")
confirm.editor_combo.setCurrentText("全部剪辑师")
# 等首次加载/首次后台扫描安静下来
wait_until(lambda: confirm._scan_worker is None and confirm._last_loaded_ts > 0, 10.0)
wait(0.2)


def mk(oid, status="pending", submitted="2026-12-26T11:00:00", group="刷新测试群"):
    return {
        "orderId": oid, "owner": "张三", "editor": "李四", "source": "editor",
        "status": status,
        "statusText": {"pending": "待确认", "locked": "已锁定", "returned": "已退回"}[status],
        "tier": "高剪", "count": 1.0,
        "lockedCount": 1.0 if status == "locked" else None,
        "lockedTier": "高剪" if status == "locked" else None,
        "durationSec": 60.0, "version": 1,
        "versions": [{"version": 1, "tier": "高剪", "count": 1.0, "durationSec": 60.0,
                      "createdAt": submitted, "storedRel": "", "groupKey": group, "groupName": group}],
        "groupKey": group, "groupName": group, "contractId": "",
        "submittedAt": submitted, "lockedAt": "2026-12-26T12:00:00" if status == "locked" else None,
        "returnedAt": "2026-12-26T12:00:00" if status == "returned" else None,
        "dir": "", "filePath": "", "storedRel": "", "review": None,
        "returnedBy": None, "returnReason": "", "returnedKind": "",
        "feedbackNotes": [], "feedbackImages": [], "feedbackRel": [], "events": [],
        "lockedBy": None, "note": "",
    }


print("== 2. 刷新不等待客群目录扫描 ==")
# 先投一条真实待确认单（沙盘初始没有订单），让刷新有卡片可渲染
_src_video = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
_new_order = win.store.submit_new(_src_video, owner="张三", editor="厉", source="editor",
                                  tier="高剪", group_key="刷新测试群", group_name="刷新测试群", note="")
check("沙盘新投待确认单", bool(_new_order and _new_order.get("status") == "pending"), True)
_orig_scan = library.scan_groups
_scan_calls = []
_scan_sleep = 0.7


def _slow_scan(store, *a, **k):
    _scan_calls.append(time.time())
    time.sleep(_scan_sleep)
    return _orig_scan(store, *a, **k)


library.scan_groups = _slow_scan
try:
    confirm._scan_rows = []
    confirm._scan_all_rows = []
    confirm._scan_ts = 0.0
    confirm._last_loaded_ts = 0.0
    t0 = time.time()
    confirm.refresh(auto=False)
    ok_load = wait_until(lambda: confirm._last_loaded_ts > 0 and confirm.worker is not None
                         and not confirm.worker.isRunning(), 4.0)
    load_dt = time.time() - t0
    check("手动刷新订单数秒内返回（<0.8s）", bool(ok_load and load_dt < 0.8), True)
    check("卡片已按订单渲染", len(confirm.orders_all) > 0 and confirm.card_count() > 0, True)
    # 此时两次慢扫描（每次 0.7s）仍应在后台进行 / 刚结束，说明订单显示没有被扫描拖住
    check("刷新完成时扫描尚未全部完成（后台仍在扫）",
          bool(load_dt < _scan_sleep * 2 - 0.1), True)
    ok_scan = wait_until(lambda: confirm._scan_worker is None and confirm._scan_ts > 0, 8.0)
    check("后台客群扫描最终完成", bool(ok_scan and len(_scan_calls) >= 2 and len(confirm._scan_rows) > 0), True)
    check("首次扫描期间刷新按钮已恢复", confirm.btn_refresh.isEnabled(), True)
finally:
    library.scan_groups = _orig_scan

print("== 3. 刷新请求合并（进行中再次刷新不丢、不并发） ==")
_orig_attach = confirm._attach_thumb_keys
_attach_calls = []


def _slow_attach(orders):
    _attach_calls.append(time.time())
    time.sleep(0.45)
    return _orig_attach(orders)


try:
    confirm._attach_thumb_keys = _slow_attach
    confirm._last_loaded_ts = 0.0
    confirm._refresh_pending = False
    confirm.refresh(auto=False)
    wait(0.08)
    w1 = confirm.worker
    check("首次刷新后台线程在跑", w1 is not None and w1.isRunning(), True)
    confirm.refresh(auto=False)
    confirm.refresh(auto=False)
    check("刷新中再次请求 → 合并标记 pending", confirm._refresh_pending, True)
    check("没有为重复请求立刻另起线程", confirm.worker is w1, True)
    ok = wait_until(lambda: len(_attach_calls) >= 2 and not confirm._refresh_pending
                    and confirm.worker is not None and not confirm.worker.isRunning()
                    and confirm._last_loaded_ts > 0, 6.0)
    wait(0.3)
    check("合并后只补刷一次（共 2 次读取）", len(_attach_calls), 2)
    check("合并刷新全部完成", bool(ok and not confirm._refresh_pending), True)
finally:
    confirm._attach_thumb_keys = _orig_attach

print("== 4. 自动刷新：扫描新鲜不重扫，过期才后台补扫 ==")
_scan_calls.clear()


def _count_scan(store, *a, **k):
    _scan_calls.append(time.time())
    return _orig_scan(store, *a, **k)


library.scan_groups = _count_scan
try:
    confirm._scan_ts = time.time()
    confirm._last_loaded_ts = 0.0
    confirm.refresh(auto=True)
    wait_until(lambda: confirm._last_loaded_ts > 0 and confirm.worker is not None
               and not confirm.worker.isRunning(), 4.0)
    wait(1.2)  # 等过 900ms 防抖定时器，确认没有发起扫描
    check("扫描结果新鲜时自动刷新不重扫", len(_scan_calls), 0)
    confirm._scan_ts = time.time() - 400.0
    confirm.refresh(auto=True)
    wait_until(lambda: confirm._last_loaded_ts > 0 and confirm.worker is not None
               and not confirm.worker.isRunning(), 4.0)
    ok = wait_until(lambda: len(_scan_calls) >= 2 and confirm._scan_worker is None, 8.0)
    check("扫描超过 5 分钟 → 自动刷新后台补扫", bool(ok), True)
finally:
    library.scan_groups = _orig_scan

print("== 5. 提醒轮询：其他号主变化不刷新，本号主变化才刷新 ==")
confirm._scan_ts = time.time()
confirm.timer.stop()
_conf_refresh_calls = []
_orig_confirm_refresh = confirm.refresh
confirm.refresh = lambda *a, **k: _conf_refresh_calls.append(bool(k.get("auto", a[0] if a else False)))
_notify_sound_bak = win.cfg.get("notify_sound", True)
_orig_new_orders_fn = win._notify_new_orders
_win_new_orders = []
win._notify_new_orders = lambda orders: _win_new_orders.append([o["orderId"] for o in orders])
win.cfg["notify_sound"] = False
try:
    win.tabs.setCurrentWidget(confirm)
    wait(0.15)
    win._notify_gen += 1
    gen = win._notify_gen
    win._notify_baseline_ready = False
    win._notify_seen = set()
    win._notify_owner_sig = None
    win._set_pending_badge(False)
    base_orders = win.store.all_orders()
    win._on_notify_orders(gen, {"orders": base_orders, "owner": "张三"})
    check("首次轮询只记基线不刷新", (_conf_refresh_calls, win._notify_baseline_ready), ([], True))
    # 其他号主新增订单
    _other = copy.deepcopy(base_orders)
    _other.append(mk("D-T-OTHER", "pending", "2026-12-26T13:00:00"))
    _other[-1]["owner"] = "王五"
    win._on_notify_orders(gen, {"orders": _other, "owner": "张三"})
    check("仅其他号主订单变化 → 不触发待确认刷新", _conf_refresh_calls, [])
    # 本号主新增待确认单
    _new = copy.deepcopy(base_orders)
    _new.append(mk("D-T-NEW", "pending", "2026-12-26T13:05:00"))
    win._on_notify_orders(gen, {"orders": _new, "owner": "张三"})
    check("本号主新单 → 通知并刷新待确认页", (_win_new_orders, _conf_refresh_calls),
          ([["D-T-NEW"]], [True]))
    # 本号主已有单状态变化（非新单，如其他端确认/退回）：也应刷新
    _conf_refresh_calls.clear()
    _changed = copy.deepcopy(_new)
    for _o in _changed:
        if _o["orderId"] == "D-T-NEW":
            _o.update({"status": "locked", "lockedAt": "2026-12-26T13:10:00",
                       "lockedTier": "高剪", "lockedCount": 1.0})
    win._on_notify_orders(gen, {"orders": _changed, "owner": "张三"})
    check("本号主订单状态变化（非新单）→ 刷新待确认页", _conf_refresh_calls, [True])
    # 同样的订单再次轮询：不刷新
    _conf_refresh_calls.clear()
    win._on_notify_orders(gen, {"orders": _changed, "owner": "张三"})
    check("本号主订单无变化再次轮询 → 不刷新", _conf_refresh_calls, [])
    # 停留在其他页时不刷新（只在可见时刷新）
    _conf_refresh_calls.clear()
    _new2 = copy.deepcopy(_changed)
    _new2.append(mk("D-T-NEW2", "pending", "2026-12-26T13:20:00"))
    win.tabs.setCurrentIndex(0)
    wait(0.15)
    win._on_notify_orders(gen, {"orders": _new2, "owner": "张三"})
    check("不在待确认页时不触发待确认刷新", _conf_refresh_calls, [])
finally:
    confirm.refresh = _orig_confirm_refresh
    win._notify_new_orders = _orig_new_orders_fn
    win.cfg["notify_sound"] = _notify_sound_bak
    win._set_pending_badge(False)
    win.tabs.setCurrentWidget(confirm)
    wait(0.15)

print("== 6. 卡片墙增量布局 ==")
confirm._make_card_orig = confirm._make_card
_made = []


def _count_make(o):
    _made.append(o.get("orderId"))
    return confirm._make_card_orig(o)


confirm._make_card = _count_make
try:
    confirm.timer.stop()
    confirm._scan_ts = time.time()
    # 用 24 条合成订单铺卡片
    _orders = [mk("D-I-%02d" % i, "pending", "2026-12-26T%02d:00:00" % (23 - i)) for i in range(24)]
    confirm.orders_all = _orders
    confirm._sync_group_candidates("张三")
    confirm._refresh_editor_filter()
    confirm.filter_combo.setCurrentText("全部")
    confirm._fill(force=True)
    wait(0.3)
    cards0 = dict(confirm._cards)
    check("全部卡片已加入网格", confirm.card_grid.count() == len(confirm.row_oids) == 24, True)
    check("每张卡片有网格位置记录", len(confirm._card_pos) == 24, True)
    pos_ok = True
    for i, oid in enumerate(confirm.row_oids):
        c = cards0.get(oid)
        if c is None:
            pos_ok = False
            break
        r, cc, rs, cs = confirm.card_grid.getItemPosition(confirm.card_grid.indexOf(c))
        if (r, cc) != (i // max(1, confirm._card_cols), i % max(1, confirm._card_cols)):
            pos_ok = False
            break
        if confirm._card_pos.get(oid) != (r, cc):
            pos_ok = False
            break
    check("卡片网格位置与 _card_pos 一致", pos_ok, True)
    # 只改一条订单的备注（内容变、位置不变）：只重建这一张卡，其余卡片对象复用
    _made.clear()
    _mod = copy.deepcopy(confirm.orders_all[5])
    _mod["note"] = "改备注不应重建卡片"
    confirm.orders_all[5] = _mod
    # 备注不在卡片签名里 → 卡片签名不变，全部复用
    confirm._fill(force=False)
    wait(0.15)
    check("备注变化不重建卡片（全部复用）", (_made, all(confirm._cards.get(k) is v for k, v in cards0.items())),
          ([], True))
    # 改一条订单档位（卡片内容变化）：只新建这一张卡，其他 23 张复用
    _made.clear()
    _t = copy.deepcopy(confirm.orders_all[5])
    _t.update({"tier": "中剪", "count": 1.5})
    confirm.orders_all[5] = _t
    confirm._fill(force=False)
    wait(0.2)
    _rebuilt = list(_made)
    check("改档只重建 1 张卡片", len(_rebuilt), 1)
    check("改档后其余卡片仍复用",
          all(confirm._cards.get(k) is v for k, v in cards0.items() if k != _rebuilt[0]), True)
    check("改档后网格项数量不变", confirm.card_grid.count(), 24)
    _new_card = confirm._cards[_rebuilt[0]]
    check("新卡片已加入网格并记录位置", (confirm.card_grid.indexOf(_new_card) >= 0
                                          and _rebuilt[0] in confirm._card_pos), True)
    # 在待确认组最前面插入一条新单：只新建 1 张卡，其余复用，网格位置整体下移且一致
    _made.clear()
    confirm.orders_all = [mk("D-I-NEW", "pending", "2026-12-26T23:59:00")] + confirm.orders_all
    confirm._fill(force=False)
    wait(0.3)
    check("新单只新建 1 张卡片", len(_made), 1)
    check("新单插入后网格项数正确", confirm.card_grid.count(), 25)
    _pos_ok2 = True
    for i, oid in enumerate(confirm.row_oids):
        c = confirm._cards.get(oid)
        if c is None:
            _pos_ok2 = False
            break
        r, cc, rs, cs = confirm.card_grid.getItemPosition(confirm.card_grid.indexOf(c))
        if (r, cc) != confirm._card_pos.get(oid):
            _pos_ok2 = False
            break
    check("插入新单后全部卡片位置正确", _pos_ok2 and confirm.row_oids[0] == "D-I-NEW", True)
    # 筛选只显示已锁定：网格移除其余卡片，项数量同步
    confirm.filter_combo.setCurrentText("已锁定")
    wait(0.2)
    check("筛选后卡片与网格同步", confirm.card_grid.count() == len(confirm.row_oids), True)
    confirm.filter_combo.setCurrentText("全部")
    wait(0.2)
    check("切回全部网格项恢复", confirm.card_grid.count(), 25)
finally:
    confirm._make_card = confirm._make_card_orig

print("== 7. 缩略图只处理可视区附近卡片 ==")
confirm.filter_combo.setCurrentText("全部")
confirm._fill(force=True)
wait(0.3)
# 给所有卡片设置假的缩略图键，拦截缩略图缓存请求，看实际请求了哪些
for i, oid in enumerate(confirm.row_oids):
    c = confirm._cards.get(oid)
    if c is not None:
        c.thumb_key = "fake-key-%02d" % i
        c.thumb_path = "fake-path-%02d" % i
        c.thumb_done = False
confirm._thumb_pending.clear()
_req_keys = []
_tc = confirm._thumb_cache
_orig_tc_req = _tc.request
_orig_tc_get = _tc.get
_tc.request = lambda key, path="": _req_keys.append(key)
_tc.get = lambda key: None
try:
    # 滚到顶部后请求一轮；注意此时卡片真实内容可能重新命中缓存导致 thumb_done 变 True（已在上面重置）
    confirm.scroll.verticalScrollBar().setValue(0)
    wait(0.05)
    confirm._request_visible_thumbs()
    _reqs = sorted(_req_keys)
    check("缩略图只请求可视附近（少于全部，且 >0）", 0 < len(_reqs) < len(confirm.row_oids) // 2, True)
    check("可视区首屏卡片已请求", all("fake-key-%02d" % i in _reqs for i in range(min(2, len(confirm.row_oids)))),
          True)
    # 滚到底部再请求：底部卡片会被请求
    _req_keys.clear()
    vsb = confirm.scroll.verticalScrollBar()
    vsb.setValue(vsb.maximum())
    wait(0.1)
    confirm._request_visible_thumbs()
    _tail_idx = max(0, len(confirm.row_oids) - 1)
    check("滚动到底部后底部卡片被请求", ("fake-key-%02d" % _tail_idx) in _req_keys, True)
finally:
    del _tc.request
    del _tc.get
    confirm._thumb_pending.clear()

print("== 8. 管理员身份待确认页仍可刷新 ==")
# 开源版管理员通过身份切换进入主窗口（非独立管理员窗口），待确认页走同一刷新路径
win._apply_identity("admin", "admin", save=False)
wait(0.4)
try:
    _adm_tab = main_window.OwnerConfirmTab(win)
    _adm_tab.hide()
    _adm_tab._enqueue_missing = lambda: None
    _adm_tab.timer.stop()
    _adm_tab.refresh(auto=False)
    _okadm = wait_until(lambda: _adm_tab._last_loaded_ts > 0 and _adm_tab.worker is not None
                        and not _adm_tab.worker.isRunning(), 6.0)
    _st_orders = win.store.all_orders()
    check("管理员待确认页加载全部号主订单",
          bool(_okadm and len(_adm_tab.orders_all) == len(_st_orders) and len(_st_orders) > 0), True)
    wait_until(lambda: _adm_tab._scan_worker is None, 8.0)
    check("管理员后台扫描正常结束", _adm_tab._scan_worker is None, True)
finally:
    wait(0.2)

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
