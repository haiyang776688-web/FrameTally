# -*- coding: utf-8 -*-
"""v1.9.7 回归测试：来新视频点“查看”秒刷（待确认页走增量刷新，不再全量重读所有订单）。

覆盖：
A. OrderFeed 重载同一单（含 full 对账）时保留运行时 _thumb_key，不重复 stat 共享盘成片；
B. 待确认页手动刷新 / 托盘通知点开（_on_tray_message_clicked）走增量：新来一单只 load_order 这一单，
   其余订单 0 次重读；新卡片立即出现；不强制触发客群目录扫描；
C. _attach_thumb_keys 只预算当前号主订单的缩略图 key（其他号主订单不 stat）；
D. 缩略图默认缓存目录在 data/cache/thumbs（不再落 %TEMP%\frametally_thumbs）；
E. 缩略图解码后先发 ready（界面先显示），再落盘写缓存（write 不阻塞首帧显示）；
F. scan_groups 过期落盘缓存同一轮连续两次调用只读盘解析一次（第二次命中内存）。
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
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

import config as app_config  # noqa: E402
import library  # noqa: E402
import store as store_mod  # noqa: E402
import thumbs  # noqa: E402
import main_window  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="v197_"))
_src_a = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
_src_b = str(seed_sandbox.ASSETS / "成片B_中剪_131s_无敏感信息.mp4")
_src_c = str(seed_sandbox.ASSETS / "成片C_高剪_95s_仅手机号.mp4")


def wait(sec=0.3):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()


def wait_until(cond, timeout=10.0, step=0.02):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(step)
    app.processEvents()
    return bool(cond())


# ============================================================
print("== A. OrderFeed 重载保留缩略图 key ==")
# ============================================================
st = store_mod.SharedStore(seed_sandbox.Z)
st.submit_new(_src_a, owner="张三", editor="李四", source="editor", tier="高剪",
              group_key="12.11示例客户群C文案策划剪辑", group_name="12.11示例客户群C文案策划剪辑")
feed = store_mod.OrderFeed(st)
_before = {o["orderId"] for o in feed.refresh()}
check("A1 订单已提交（初始缓存 1 单）", len(_before), 1)
_o = [o for o in feed.refresh() if o["orderId"] in _before][0]
_o["_thumb_key"] = "KEY-PRESERVE-1"
_o["_thumb_key_path"] = _o.get("filePath") or ""
_o2 = feed.refresh(full=True)[0]
check("A2 full 重载后仍是同一单", _o2["orderId"], _o["orderId"])
check("A3 full 重载后保留 _thumb_key", _o2.get("_thumb_key"), "KEY-PRESERVE-1")
check("A4 full 重载后保留 _thumb_key_path", _o2.get("_thumb_key_path"), _o.get("filePath") or "")

# ============================================================
print("== B. 待确认页：手动刷新 / 点通知查看 走增量读单 ==")
# ============================================================
# 屏蔽启动后台任务（旧群迁移 / 聊天软件映射扫描）里的全量读单，避免干扰本测试计数
_orig_split = store_mod.SharedStore.split_legacy_groups
_orig_merge = store_mod.SharedStore.merge_duplicate_groups
_orig_scanmap = getattr(store_mod.SharedStore, "scan_wecom_mappings", None)
store_mod.SharedStore.split_legacy_groups = lambda self: {"split": [], "movedOrders": 0, "movedClaims": 0, "backup": ""}
store_mod.SharedStore.merge_duplicate_groups = lambda self: {"merged": [], "movedOrders": 0, "movedClaims": 0}
store_mod.SharedStore.scan_wecom_mappings = lambda self, *a, **k: {"owners": {}, "added": 0, "existing": 0, "touched": []}

win = main_window.MainWindow()
win.resize(1340, 880)
win.show()
wait(0.25)
win._apply_identity("owner", "张三", save=False)
wait(0.4)
for nm in ("_stop_notify", "_stop_return_notify", "_stop_clean", "_stop_dir_watchers"):
    try:
        getattr(win, nm)()
    except Exception:
        pass

win.tabs.setCurrentIndex(2)
app.processEvents()
confirm = win.tabs.widget(2)
_ready = wait_until(lambda: (confirm.orders_all is not None
                             and (confirm.worker is None or not confirm.worker.isRunning())
                             and len(confirm.orders_all) >= 1
                             and float(confirm._scan_ts or 0) > 0),
                    timeout=12)
check("B1 待确认页首次加载完成（含首次客群扫描）", _ready, True)
# 等首次加载可能触发的排队扫描/刷新全部结束，避免影响后面计数
wait_until(lambda: (getattr(confirm, "_scan_worker", None) is None
                    or not confirm._scan_worker.isRunning()), timeout=10)
# 等启动时的后台任务（聊天软件映射扫描 / 旧群迁移）结束，避免它们后台读单/扫客群被计入
_t_bg = time.time()
while time.time() - _t_bg < 15:
    app.processEvents()
    _wsc = None
    if ((_wsc is None or not _wsc.isRunning())
            and not getattr(win, "_migrate_worker_running", False)
            and (confirm.worker is None or not confirm.worker.isRunning())):
        break
    time.sleep(0.05)
wait(0.5)
wait_until(lambda: (confirm.worker is None or not confirm.worker.isRunning()), timeout=8)

_load_cnt = {"n": 0, "names": []}
_orig_load = win.store.load_order


def _count_load(*a, **k):
    _load_cnt["n"] += 1
    try:
        _load_cnt["names"].append(str(a[0]) if a else "")
    except Exception:
        pass
    return _orig_load(*a, **k)


_orig_confirm_refresh = confirm.refresh
_refresh_log = []


def _log_refresh(*a, **k):
    _refresh_log.append((round(time.time(), 2), a, k))
    return _orig_confirm_refresh(*a, **k)


confirm.refresh = _log_refresh


win.store.load_order = _count_load
# OrderFeed 持有同一个 store 对象
_scan_cnt = {"n": 0}
_orig_sg = library.scan_groups


def _count_sg(*a, **k):
    _scan_cnt["n"] += 1
    return _orig_sg(*a, **k)


library.scan_groups = _count_sg
try:
    # 手动刷新（refresh 按钮）：没有订单变化时不应重读任何订单 JSON
    _load_cnt["n"] = 0
    confirm.refresh(auto=False)
    _ok = wait_until(lambda: (confirm.worker is None or not confirm.worker.isRunning()), timeout=8)
    wait(0.2)
    check("B2 手动刷新完成", _ok, True)
    check("B3 无变化时手动刷新 load_order 0 次（不再全量重读）", _load_cnt["n"], 0)
    # 手动刷新会安排一次客群扫描（独立后台线程），等它结束再测点查看，避免把它的调用算进来
    wait_until(lambda: (getattr(confirm, "_scan_worker", None) is None
                        or not confirm._scan_worker.isRunning()), timeout=10)
    wait(0.4)

    # 来新视频：提交后模拟“点托盘通知查看”
    _before_orders = {o["orderId"] for o in feed.refresh()}
    st.submit_new(_src_b, owner="张三", editor="张三", source="owner_self", tier="中剪",
                  group_key="B11.27示例客户群A文案剪辑", group_name="B11.27示例客户群A文案剪辑")
    _after_orders = {o["orderId"] for o in feed.refresh()}
    _new_ids = _after_orders - _before_orders
    check("B4 新来 1 单", len(_new_ids), 1)
    _new_oid = next(iter(_new_ids)) if _new_ids else ""
    # 轮询已把新单读进缓存；这里重置计数模拟“点查看”后的增量读取
    _load_cnt["n"] = 0
    _scan_cnt["n"] = 0
    win._tray_msg_kind = "pending"
    win._on_tray_message_clicked()
    _seen = wait_until(lambda: any(o.get("orderId") == _new_oid for o in (confirm.orders_all or [])), timeout=8)
    wait(0.25)
    check("B5 点查看后新单立刻出现在待确认页", _seen, True)
    check("B6 点查看只重读新增这一单（load_order <= 1 次）", _load_cnt["n"] <= 1, True)
    check("B7 点查看后新卡片已创建", confirm.card_for(_new_oid) is not None, True)
    check("B8 点查看不强制触发客群目录扫描", _scan_cnt["n"], 0)
finally:
    win.store.load_order = _orig_load
    library.scan_groups = _orig_sg
    confirm.refresh = _orig_confirm_refresh

# ============================================================
print("== C. _attach_thumb_keys 只算当前号主订单 ==")
# ============================================================
_d1 = {"owner": "钱一", "filePath": _src_b}
_d2 = {"owner": "张三", "filePath": _src_b}
confirm._attach_thumb_keys([_d1, _d2])
check("C1 其他号主订单不计算缩略图 key", "_thumb_key" in _d1, False)
check("C2 当前号主订单计算缩略图 key", bool(_d2.get("_thumb_key")), True)

# ============================================================
print("== D. 缩略图默认缓存目录 ==")
# ============================================================
_orig_data_dir = app_config.data_dir
app_config.data_dir = lambda: TMP / "data_d"
thumbs._DISK_CACHE_DIR = None
try:
    _ddir = thumbs._disk_cache_dir()
    check("D1 缓存目录在 data/cache/thumbs", str(_ddir), str(TMP / "data_d" / "cache" / "thumbs"))
    check("D2 不再落到系统临时目录 frametally_thumbs", "frametally_thumbs" in str(_ddir), False)
finally:
    app_config.data_dir = _orig_data_dir
    thumbs._DISK_CACHE_DIR = None

# ============================================================
print("== E. 缩略图先显示后写盘 ==")
# ============================================================
_tdir = TMP / "thumbs_e"
thumbs._DISK_CACHE_DIR = str(_tdir)
thumbs._clear_disk_cache()
_state = {"put_done": False, "ready_time": 0.0, "put_end": 0.0}
_orig_put = thumbs._disk_put
_k = thumbs.ThumbCache.key_for(_src_c)


def _slow_put(key, data):
    if key != _k:
        # 窗口里其他卡片的后台缩略图任务：照常写，不计入本测试状态
        _orig_put(key, data)
        return
    try:
        time.sleep(0.35)
    finally:
        _state["put_end"] = time.time()
    _orig_put(key, data)
    _state["put_done"] = True


thumbs._disk_put = _slow_put
try:
    tc = thumbs.ThumbCache()
    _got = []
    tc.ready.connect(lambda k, data: (_got.append((k, data)), _state.__setitem__("ready_time", time.time())))
    check("E1 请求入队", tc.request(_k, _src_c), True)
    _okr = wait_until(lambda: len(_got) == 1, timeout=10)
    check("E2 缩略图 ready 已到达", _okr, True)
    check("E3 ready 到达时写盘还没结束（先显示后落盘）",
          (_state["ready_time"] > 0 and _state["ready_time"] < _state["put_end"]) or not _state["put_done"], True)
    _okp = wait_until(lambda: _state["put_done"], timeout=6)
    check("E4 随后写盘完成", _okp, True)
    _fp_chk = thumbs._disk_cache_dir() / thumbs._disk_key_name(_k)
    check("E5 磁盘缓存文件已生成", _fp_chk.is_file(), True)
    if not _fp_chk.is_file():
        print("    debug E5:", _fp_chk, "_tdir=", _tdir, "files=", [p.name for p in _tdir.glob("*")],
              "dir_override=", thumbs._DISK_CACHE_DIR, "state=", _state)
finally:
    thumbs._disk_put = _orig_put
    thumbs._DISK_CACHE_DIR = None
    try:
        shutil.rmtree(str(_tdir), ignore_errors=True)
    except Exception:
        pass

# ============================================================
print("== F. scan_groups 同轮两次调用只读盘一次 ==")
# ============================================================
_orig_data_dir_f = app_config.data_dir
app_config.data_dir = lambda: TMP / "data_f"
_shared = store_mod.SharedStore(seed_sandbox.Z)
_own = "张三"
_root_key = str(Path(_shared.root).resolve())
_loads = {"n": 0}
_orig_ld = library._load_group_disk_cache
_orig_raw = library._scan_groups_raw


def _count_ld(root_key, owner):
    _loads["n"] += 1
    return _orig_ld(root_key, owner)


def _slow_raw(sh, owner):
    time.sleep(0.25)
    return _orig_raw(sh, owner)


try:
    library._scan_groups_raw = _slow_raw
    library.invalidate_group_scan()
    r0 = library.scan_groups(_shared, owner=_own, ttl=30)
    check("F1 首次扫描有结果并落盘", (len(r0) > 0 and library._group_cache_file(_root_key, _own).is_file()), True)
    # 模拟缓存过期（文件 savedAt 与 mtime 都改到 2 小时前），清内存
    _p = library._group_cache_file(_root_key, _own)
    _d = json.loads(_p.read_text(encoding="utf-8"))
    _d["savedAt"] = time.time() - 7200
    _p.write_text(json.dumps(_d, ensure_ascii=False), encoding="utf-8")
    _old = time.time() - 7200
    os.utime(str(_p), (_old, _old))
    with library._GROUP_SCAN_LOCK:
        library._GROUP_SCAN_CACHE.clear()
    library._load_group_disk_cache = _count_ld
    _loads["n"] = 0
    r1 = library.scan_groups(_shared, owner=_own, ttl=30)
    r2 = library.scan_groups(_shared, owner=_own, ttl=30, keep_all=True)
    check("F2 同轮两次调用只读盘解析 1 次（第二次命中内存）", _loads["n"], 1)
    check("F3 两次结果都正常", (len(r1) > 0 and len(r2) > 0), True)
    wait(0.6)
    with library._GROUP_SCAN_LOCK:
        _hit = library._GROUP_SCAN_CACHE.get((_root_key, _own))
    check("F4 过期缓存先返回旧值同时后台重扫完成", bool(_hit and _hit[1]), True)
finally:
    library._load_group_disk_cache = _orig_ld
    library._scan_groups_raw = _orig_raw
    with library._GROUP_SCAN_LOCK:
        library._GROUP_SCAN_CACHE.clear()
        library._GROUP_SCAN_BG.clear()
    try:
        for pp in library._group_cache_dir().glob("gs_*.json"):
            pp.unlink()
    except Exception:
        pass
    app_config.data_dir = _orig_data_dir_f

# 收尾
store_mod.SharedStore.split_legacy_groups = _orig_split
store_mod.SharedStore.merge_duplicate_groups = _orig_merge
if _orig_scanmap is not None:
    store_mod.SharedStore.scan_wecom_mappings = _orig_scanmap
else:
    delattr(store_mod.SharedStore, "scan_wecom_mappings")
try:
    for nm in ("_stop_notify", "_stop_return_notify", "_stop_clean", "_stop_dir_watchers"):
        try:
            getattr(win, nm)()
        except Exception:
            pass
    win._really_quit = True
    win.close()
    wait(0.2)
except Exception:
    pass
try:
    shutil.rmtree(str(TMP), ignore_errors=True)
except Exception:
    pass

print()
print("失败项：", len(fails), fails)
