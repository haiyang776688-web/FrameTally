# -*- coding: utf-8 -*-
"""v1.9.5 P1 三项流畅性优化回归测试（只操作 sandbox / 临时目录）。

覆盖：
A. P1-1 客群扫描落本地磁盘缓存：
   - 首次扫描落盘；清掉进程内存后（模拟重启冷启动）直接命中落盘，不再扫共享盘；
   - 落盘过期：先返回旧值（不阻塞），同时后台线程重扫并刷新内存+落盘；
   - ttl=0 强制同步重扫；invalidate_group_scan() 同时清内存+落盘；损坏缓存自动回退重扫；
B. P1-2 缩略图落磁盘缓存：
   - 解码成功后写盘；新 ThumbCache 实例（模拟重启）在磁盘命中时不再调用 decode_first_frame_png；
   - 磁盘文件损坏时回退重新解码并修复；解码失败不写盘；
C. P1-3 大列表优化：
   - 任务大厅默认只渲染前 HALL_PAGE_SIZE 行，「显示更多」追加下一页；换视图（搜索/日期）重置页数；
   - 交付记录卡片墙 HistoryCardWall 按 orderId 复用卡片对象（不重建 QWidget、不重复叠加内容）。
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

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

import config as app_config  # noqa: E402
import library  # noqa: E402
import store as store_mod  # noqa: E402
import thumbs  # noqa: E402
import main_window  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="v195p1_"))
_orig_data_dir = app_config.data_dir


def wait(sec=0.3):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()


def wait_until(cond, timeout=8.0, step=0.02):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(step)
    app.processEvents()
    return bool(cond())


# ============================================================
print("== A. P1-1 客群扫描落盘缓存 ==")
# ============================================================
app_config.data_dir = lambda: TMP / "data_a"
shared = store_mod.SharedStore(seed_sandbox.Z)
own = "张三"
root_key = str(Path(shared.root).resolve())
_raw_calls = {"n": 0}
_orig_raw = library._scan_groups_raw


def _count_raw(sh, o):
    _raw_calls["n"] += 1
    return _orig_raw(sh, o)


def _disk_path():
    return library._group_cache_file(root_key, own)


def _clear_mem():
    with library._GROUP_SCAN_LOCK:
        library._GROUP_SCAN_CACHE.clear()


_slow = {"flag": False}


def _slow_raw(sh, o):
    _raw_calls["n"] += 1
    if _slow["flag"]:
        time.sleep(0.4)
    return _orig_raw(sh, o)


try:
    library._scan_groups_raw = _count_raw
    library.invalidate_group_scan()
    _raw_calls["n"] = 0
    r1 = library.scan_groups(shared, owner=own, ttl=30)
    check("A1 首次扫描有结果", len(r1) > 0, True)
    check("A1 首次扫描调用扫盘 1 次", _raw_calls["n"], 1)
    check("A1 结果已落盘（gs_*.json）", _disk_path().is_file(), True)

    # A2 冷启动：清掉进程内存（落盘保留）→ 命中落盘，不再扫盘
    _clear_mem()
    _raw_calls["n"] = 0
    r2 = library.scan_groups(shared, owner=own, ttl=30)
    check("A2 冷启动命中落盘不扫盘（scan 次数 0）", _raw_calls["n"], 0)
    check("A2 返回结果与首次一致", r2, r1)

    # A3 落盘过期：先返回旧结果（不阻塞），后台线程重扫并刷新内存+落盘
    p = _disk_path()
    d = json.loads(p.read_text(encoding="utf-8"))
    d["savedAt"] = time.time() - 3600 * 5
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    _old = time.time() - 3600 * 5
    os.utime(str(p), (_old, _old))
    _clear_mem()
    _slow["flag"] = True
    library._scan_groups_raw = _slow_raw

    _raw_calls["n"] = 0
    _t0 = time.time()
    r3 = library.scan_groups(shared, owner=own, ttl=30)
    _dt = time.time() - _t0
    check("A3 过期缓存先立即返回旧结果（不阻塞等待重扫）", _dt < 0.3, True)
    check("A3 旧结果与首次一致", r3, r1)
    _bg_ok = wait_until(lambda: _raw_calls["n"] >= 1, timeout=6)
    check("A3 后台线程已触发重扫", _bg_ok, True)
    _disk_fresh = wait_until(lambda: (time.time() - json.loads(p.read_text(encoding="utf-8")).get("savedAt", 0)) < 60, timeout=6)
    check("A3 后台重扫完成后刷新落盘 savedAt", _disk_fresh, True)
    wait(0.55)
    with library._GROUP_SCAN_LOCK:
        _mem = library._GROUP_SCAN_CACHE.get((root_key, own))
    check("A3 后台重扫结果已写回内存缓存", bool(_mem and _mem[1]), True)
    check("A3 后台刷新结束后从刷新集合移除", (root_key, own) in library._GROUP_SCAN_BG, False)
    library._scan_groups_raw = _count_raw
    _slow["flag"] = False

    # A4 ttl=0 强制同步重扫
    _raw_calls["n"] = 0
    r4 = library.scan_groups(shared, owner=own, ttl=0)
    check("A4 ttl=0 强制同步扫盘 1 次", _raw_calls["n"], 1)
    check("A4 ttl=0 结果正常", len(r4) > 0, True)

    # A5 invalidate 清内存 + 落盘
    library.invalidate_group_scan()
    check("A5 invalidate 后落盘文件已删除", _disk_path().is_file(), False)
    with library._GROUP_SCAN_LOCK:
        _left = [k for k in library._GROUP_SCAN_CACHE.keys() if k == (root_key, own)]
    check("A5 invalidate 后内存缓存已清", _left, [])
    _raw_calls["n"] = 0
    r5 = library.scan_groups(shared, owner=own, ttl=30)
    check("A5 invalidate 后重新扫盘并再次落盘", (_raw_calls["n"], _disk_path().is_file()), (1, True))
    check("A5 结果正常", len(r5), len(r1))

    # A6 损坏的落盘缓存自动回退重扫
    p.write_text("{not-json", encoding="utf-8")
    _clear_mem()
    _raw_calls["n"] = 0
    r6 = library.scan_groups(shared, owner=own, ttl=30)
    check("A6 损坏缓存回退重扫", _raw_calls["n"], 1)
    check("A6 重扫后修复落盘", isinstance(json.loads(p.read_text(encoding="utf-8")).get("rows"), list), True)
    check("A6 结果正常", len(r6), len(r1))
finally:
    library._scan_groups_raw = _orig_raw
    try:
        library.invalidate_group_scan()
    except Exception:
        pass
    app_config.data_dir = _orig_data_dir

# ============================================================
print("== B. P1-2 缩略图落盘缓存 ==")
# ============================================================
_thumbs_tmp = TMP / "thumbs"
thumbs._DISK_CACHE_DIR = str(_thumbs_tmp)
_dec_calls = {"n": 0}
_orig_decode = thumbs.decode_first_frame_png


def _count_decode(path, width=320):
    _dec_calls["n"] += 1
    return _orig_decode(path, width)


thumbs.decode_first_frame_png = _count_decode
try:
    thumbs._clear_disk_cache()
    vid = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
    c1 = thumbs.ThumbCache()
    key = c1.key_for(vid)
    got1 = []
    c1.ready.connect(lambda k, data: got1.append((k, data)))
    check("B1 请求缩略图已入队", c1.request(key, vid), True)
    check("B1 解码完成回调", wait_until(lambda: len(got1) == 1, timeout=10), True)
    check("B1 首次从视频解码 1 次", _dec_calls["n"], 1)
    check("B1 返回 PNG 数据", bool(got1 and got1[0][1][:4] == b"\x89PNG"), True)
    _dfile = thumbs._disk_cache_dir() / thumbs._disk_key_name(key)
    # v1.9.7 起先发 ready 再写盘（提速首帧显示），这里等后台写盘完成再断言
    check("B1 解码结果已写盘", wait_until(lambda: _dfile.is_file(), timeout=5), True)
    check("B1 内存缓存可直接 get", c1.get(key), got1[0][1])

    # B2 模拟重启：新的 ThumbCache 实例（内存空）→ 磁盘命中，不再解码视频
    _dec_calls["n"] = 0
    c2 = thumbs.ThumbCache()
    got2 = []
    c2.ready.connect(lambda k, data: got2.append((k, data)))
    check("B2 新实例请求入队", c2.request(key, vid), True)
    check("B2 磁盘命中返回缩略图", wait_until(lambda: len(got2) == 1, timeout=6), True)
    check("B2 磁盘命中时不再调用 decode_first_frame_png（0 次）", _dec_calls["n"], 0)
    check("B2 返回数据与磁盘一致", got2[0][1], got1[0][1])

    # B3 损坏的磁盘缓存：回退重新解码并修复磁盘文件
    _dec_calls["n"] = 0
    _dfile.write_bytes(b"broken")
    c3 = thumbs.ThumbCache()
    got3 = []
    c3.ready.connect(lambda k, data: got3.append((k, data)))
    c3.request(key, vid)
    check("B3 损坏磁盘缓存时重新解码并返回", wait_until(lambda: len(got3) == 1, timeout=10), True)
    check("B3 重新解码 1 次", _dec_calls["n"], 1)

    def _dfile_fixed():
        try:
            return _dfile.read_bytes()[:4] == b"\x89PNG"
        except Exception:
            return False

    check("B3 磁盘缓存已修复", wait_until(_dfile_fixed, timeout=5), True)

    # B4 解码失败（坏路径）不写盘、发 failed
    bad = str(TMP / "不存在.mp4")
    c4 = thumbs.ThumbCache()
    key_bad = c4.key_for(bad)
    failed4 = []
    c4.failed.connect(lambda k: failed4.append(k))
    c4.request(key_bad, bad)
    check("B4 解码失败发出 failed 信号", wait_until(lambda: key_bad in failed4, timeout=6), True)
    check("B4 失败不写盘", (thumbs._disk_cache_dir() / thumbs._disk_key_name(key_bad)).is_file(), False)

    # B5 不同文件对应不同磁盘文件
    vid_b = str(seed_sandbox.ASSETS / "成片B_中剪_131s_无敏感信息.mp4")
    c5 = thumbs.ThumbCache()
    kb = c5.key_for(vid_b)
    got5 = []
    c5.ready.connect(lambda k, data: got5.append((k, data)))
    c5.request(kb, vid_b)
    check("B5 第二个视频缩略图生成", wait_until(lambda: len(got5) == 1, timeout=10), True)
    check("B5 第二个视频独立落盘（key 不同文件名不同）",
          wait_until(lambda: (thumbs._disk_cache_dir() / thumbs._disk_key_name(kb)).is_file(), timeout=6)
          and thumbs._disk_key_name(kb) != thumbs._disk_key_name(key), True)
finally:
    thumbs.decode_first_frame_png = _orig_decode
    thumbs._DISK_CACHE_DIR = None
    thumbs._clear_disk_cache()

# ============================================================
print("== C. P1-3 任务大厅分批渲染 + 卡片墙复用 ==")
# ============================================================
win = main_window.MainWindow()
win.resize(1340, 880)
win.show()
wait(0.25)
win._apply_identity("owner", "张三", save=False)
wait(0.4)
win._stop_notify()
win._stop_return_notify()
win._stop_clean()
pass
win._stop_dir_watchers()

hall = win.tabs.widget(0)
_ready = wait_until(lambda: ((hall.worker is None or not hall.worker.isRunning()) and len(hall.items_all) > 0), timeout=12)
check("C1 任务大厅扫描完成", _ready, True)
_n_all = len(hall.items)
check("C1 分页步长为 60", main_window.HALL_PAGE_SIZE, 60)
check("C1 默认页数上限为 60", hall._hall_limit, 60)
check("C1 首次渲染行数 = min(60, 全部)", hall.table.rowCount(), min(60, _n_all))
check("C1 数据少于 60 条时隐藏「显示更多」", hall.more_bar.isVisible(), _n_all > 60)

# 用 3 行模拟“分页”：强制把当前页上限调小后重绘
_hall_fp_backup = hall._fill_fp
hall._hall_limit = 3
hall._fill_fp = None
hall._fill()
check("C2 限制 3 行时表格只渲染 3 行", hall.table.rowCount(), min(3, _n_all))
check("C2 出现「显示更多」提示条", hall.more_bar.isVisible(), _n_all > 3)
check("C2 提示条文案显示进度",
      (f"已显示 3 / {_n_all} 条" in hall.more_lbl.text()) if _n_all > 3 else True, True)
if _n_all > 3:
    hall.btn_more.click()
    app.processEvents()
    check("C3 点击「显示更多」页数 +60", hall._hall_limit, 63)
    check("C3 点击后显示全部行", hall.table.rowCount(), min(63, _n_all))
    check("C3 全部显示后隐藏提示条", hall.more_bar.isVisible(), _n_all > 63)

# C4 换视图上下文（搜索词变化）重置页数
hall._hall_limit = 3
hall._fill_fp = None
hall._search_kw = "绝不可能命中的关键词zzz"
hall._fill()
app.processEvents()
check("C4 搜索无结果时提示条隐藏", hall.more_bar.isVisible(), False)
check("C4 上下文变化后页数上限重置 60", hall._hall_limit, 60)
hall._search_kw = ""
hall._fill_fp = None
hall._fill()
app.processEvents()
check("C4 清空搜索后恢复全部", hall.table.rowCount(), min(60, _n_all))
hall._fill_fp = _hall_fp_backup

# C5 交付记录卡片墙：按 orderId 复用卡片
wall = main_window.HistoryCardWall(win.orders_thumb_cache if hasattr(win, "orders_thumb_cache") else thumbs.ThumbCache())
vid_a = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
vid_b = str(seed_sandbox.ASSETS / "成片B_中剪_131s_无敏感信息.mp4")


def _mk(oid, **kw):
    o = {
        "orderId": oid, "status": "pending", "statusText": "待确认", "source": "editor",
        "tier": "高剪", "count": 2, "durationSec": 62.0, "version": 1,
        "submittedAt": "2026-12-29T10:00:00", "lockedAt": "",
        "groupKey": "12.11示例客户群C文案策划剪辑", "groupName": "12.11示例客户群C文案策划剪辑",
        "filePath": vid_a, "note": "",
    }
    o.update(kw)
    return o


r_a = _mk("P1_A")
r_b = _mk("P1_B", status="locked", statusText="已锁定", filePath=vid_b)
wall.set_rows([r_a, r_b])
app.processEvents()
c_a = wall.card_for("P1_A")
c_b = wall.card_for("P1_B")
check("C5 首次渲染 2 张卡片", (wall.card_count(), c_a is not None, c_b is not None), (2, True, True))
_g_cnt_a = c_a._g.count()
_btn_cnt_a = len(c_a.actions_box.findChildren(QPushButton))
check("C5 卡片 1 网格项数量基线", _g_cnt_a > 0, True)
check("C5 卡片 1 按钮数量基线", _btn_cnt_a >= 1, True)

# 重新 set_rows：字段变化 + 顺序变化 + 新增一张
r_a2 = _mk("P1_A", statusText="已锁定", filePath=vid_a)
r_b2 = _mk("P1_B", statusText="已退回", status="returned", returnedKind="rework",
           feedbackNotes=[{"time": "10:05", "text": "片头重做"}], feedbackImages=[])
r_c = _mk("P1_C", statusText="待确认")
# 卡片墙需要 QPixmap 支持；offscreen 下可正常 loadFromData
wall.set_rows([r_b2, r_a2, r_c])
app.processEvents()
check("C6 复用了原有卡片对象（同 oid is 相同）",
      (wall.card_for("P1_A") is c_a and wall.card_for("P1_B") is c_b), True)
check("C6 新增卡片已创建", wall.card_for("P1_C") is not None, True)
check("C6 卡片数 = 3", wall.card_count(), 3)
check("C6 网格内卡片数 = 3", wall.grid.count(), 3)
check("C6 复用后卡片内部没有重复叠加控件（网格项数不变）", c_a._g.count(), _g_cnt_a)
check("C6 复用后按钮数量不变", len(c_a.actions_box.findChildren(QPushButton)), _btn_cnt_a)
check("C6 复用卡片内容已更新（状态文案/单号正确）",
      (c_b.oid_lbl is not None and c_b.oid_lbl.text() == "P1_B"), True)
_b_txt = " ".join(lb.text() for lb in c_b.findChildren(main_window.QLabel))
check("C6 复用卡片显示新状态/返修提示", ("已退回" in _b_txt and "返修" in _b_txt), True)
_c_txt = " ".join(lb.text() for lb in c_a.findChildren(main_window.QLabel))
check("C6 复用卡片显示新状态文案", ("已锁定" in _c_txt and "待确认" not in _c_txt), True)

# 删除一张：只有被删除的卡片销毁，其余仍复用
wall.set_rows([r_a2, r_c])
app.processEvents()
check("C7 移除的卡片从映射删除", wall.card_for("P1_B"), None)
check("C7 保留卡片仍为同一对象", wall.card_for("P1_A") is c_a, True)
check("C7 卡片数 = 2", (wall.card_count(), wall.grid.count()), (2, 2))

# 缩略图 key 变化时重置缩略图状态
_c_a_thumb_done_before = c_a.thumb_done
wall.set_rows([_mk("P1_A", filePath=vid_b)])
app.processEvents()
check("C8 filePath 变化后 thumb_key 更新", c_a.thumb_key, wall._thumb_cache.key_for(vid_b))
check("C8 filePath 变化后重置 thumb_done", c_a.thumb_done, False)
check("C8 同一对象继续复用", wall.card_for("P1_A") is c_a, True)

# 收尾
try:
    win._stop_notify()
    win._stop_return_notify()
    win._stop_clean()
    pass
    win._stop_dir_watchers()
    win._really_quit = True
    win.close()
    wait(0.3)
except Exception:
    pass

app_config.data_dir = _orig_data_dir
try:
    shutil.rmtree(str(TMP), ignore_errors=True)
except Exception:
    pass

print()
print("失败项：", len(fails), fails)
try:
    sys.stdout.flush()
except Exception:
    pass
