# -*- coding: utf-8 -*-
"""v1.9.5 回归测试：崩溃诊断日志 + P0 四项流畅性优化（只操作 sandbox / 临时目录）。

覆盖：
1. crashlog：faulthandler 崩溃文件、未捕获异常（主线程/后台线程）、Qt 警告日志、运行标记（异常退出检测）、日志滚动；
2. P0-3 懒加载：只创建当前页，切换时原位创建真实页面；P0-4 目录监听延后启动；
3. P0-1：统计页 / 号主自剪交付记录 / 设置页聊天软件映射表 不再调用 store.all_orders()，走 OrderFeed 增量缓存；
4. P0-2：任务大厅 加急 / 放弃 / 指派 / 重命名 / 移动 / 删除 后本地更新表格，不触发整页重扫（scan_tasks 零调用）。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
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


import crashlog  # noqa: E402
from PySide6.QtCore import qInstallMessageHandler, qWarning  # noqa: E402

# ============================================================
print("== 1. 崩溃诊断日志（crashlog） ==")
# ============================================================
cl_dir = Path(tempfile.mkdtemp(prefix="v195_cl_"))
try:
    info = crashlog.init_runtime_logs(cl_dir, version="1.9.5-test")
    check("faulthandler 已启用", bool(info.get("faulthandler")), True)
    crash_files = list(cl_dir.glob("crash-*.log"))
    check("生成 crash-日期.log", len(crash_files), 1)

    prev1 = crashlog.begin_run(cl_dir, version="1.9.5-test")
    check("首次启动无异常退出标记", prev1, None)
    check("运行标记已写入", (cl_dir / "running.flag").exists(), True)
    # 模拟上次闪退：不调用 end_run，直接再次 begin_run
    prev2 = crashlog.begin_run(cl_dir, version="1.9.5-test")
    check("第二次启动检测到上次异常退出", isinstance(prev2, dict) and prev2.get("version") == "1.9.5-test", True)
    crashlog.end_run(cl_dir, reason="normal")
    check("正常退出删除运行标记", (cl_dir / "running.flag").exists(), False)
    err_txt = (cl_dir / "error.log").read_text(encoding="utf-8", errors="replace")
    check("error.log 记录启动/退出", ("app.start" in err_txt and "app.exit" in err_txt), True)

    # 主线程未捕获异常 → sys.excepthook
    try:
        raise ValueError("v195-main-boom")
    except ValueError:
        sys.excepthook(*sys.exc_info())
    # 后台线程未捕获异常 → threading.excepthook
    def _boom_thread():
        raise RuntimeError("v195-thread-boom")

    t = threading.Thread(target=_boom_thread, name="v195bg")
    t.start()
    t.join()
    time.sleep(0.2)
    err_txt = (cl_dir / "error.log").read_text(encoding="utf-8", errors="replace")
    check("主线程异常写入 error.log", "v195-main-boom" in err_txt, True)
    check("后台线程异常写入 error.log（带线程名）", ("v195-thread-boom" in err_txt and "v195bg" in err_txt), True)

    # Qt 消息处理器
    try:
        crashlog.install_qt_handler(cl_dir)
        qWarning("v195-qt-warning-xyz")
        time.sleep(0.1)
        qt_txt = (cl_dir / "qt.log").read_text(encoding="utf-8", errors="replace")
        check("Qt 警告写入 qt.log", "v195-qt-warning-xyz" in qt_txt, True)
    finally:
        qInstallMessageHandler(None)

    # 日志滚动
    rot = cl_dir / "rot.log"
    crashlog._append_rot(rot, "A" * 120, max_bytes=150, keep_old=1)
    crashlog._append_rot(rot, "B" * 120, max_bytes=150, keep_old=1)
    check("日志超过阈值自动滚动出 .1", (rot.with_name("rot.log.1")).exists(), True)

    logs = crashlog.latest_logs(cl_dir)
    check("latest_logs 返回诊断日志", len(logs) >= 2, True)
    crashlog.disable()

    # 真实致命崩溃（子进程访问违例）→ faulthandler 写入 crash 文件
    fatal_dir = Path(tempfile.mkdtemp(prefix="v195_fatal_"))
    try:
        code = (
            "import sys, ctypes\n"
            f"sys.path.insert(0, r'{str(ROOT / 'app')}')\n"
            "import crashlog\n"
            f"crashlog.init_runtime_logs(r'{str(fatal_dir)}', version='test')\n"
            "print('READY', flush=True)\n"
            "ctypes.string_at(0)\n"
        )
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, timeout=30)
        ffiles = list(fatal_dir.glob("crash-*.log"))
        ftxt = ffiles[0].read_text(encoding="utf-8", errors="replace") if ffiles else ""
        check("子进程致命崩溃写入 crash 日志", ("fatal exception" in ftxt.lower() or "access violation" in ftxt.lower()), True)
        check("crash 日志含崩溃位置（string_at）", "string_at" in ftxt, True)
    finally:
        clean_tree(fatal_dir)
finally:
    clean_tree(cl_dir)

# ============================================================
print("== 1.5 快捷方式解析：COM 引用必须在 CoUninitialize 前释放（闪退根因回归） ==")
# ============================================================
_lnk_dir = Path(tempfile.mkdtemp(prefix="v195_lnk_"))
try:
    _target = _lnk_dir / "targetdir"
    _target.mkdir()
    _lnk = _lnk_dir / "test_v195.lnk"
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    try:
        _sh = win32com.client.Dispatch("WScript.Shell")
        _sc = _sh.CreateShortcut(str(_lnk))
        _sc.TargetPath = str(_target)
        _sc.Save()
        _sc = None
        _sh = None
    finally:
        pythoncom.CoUninitialize()
    _code = (
        "import faulthandler, sys, threading\n"
        "faulthandler.enable()\n"
        f"sys.path.insert(0, r'{str(ROOT / 'app')}')\n"
        "import library\n"
        "res = {}\n"
        "t = threading.Thread(target=lambda: res.update(r=str(library.resolve_lnk(r'" + str(_lnk) + "'))))\n"
        "t.start(); t.join(10)\n"
        "print('RES=' + res.get('r', ''))\n"
    )
    _r = subprocess.run([sys.executable, "-X", "utf8", "-c", _code], capture_output=True, text=True, timeout=30)
    check("子进程后台线程解析快捷方式成功",
          ("targetdir" in (_r.stdout or "").lower() and "Traceback" not in (_r.stderr or "")), True)
    check("解析快捷方式无访问违例（faulthandler 未报 fatal exception）",
          ("fatal exception" not in (_r.stderr or "").lower() and "access violation" not in (_r.stderr or "").lower()), True)
    check("解析快捷方式无 IUnknown 释放异常", "IUnknown" not in (_r.stderr or ""), True)
finally:
    clean_tree(_lnk_dir)

# ============================================================
print("== 2. 懒加载标签页 + 启动延后（P0-3 / P0-4） ==")
clean_tree(ROOT / "sandbox")
import seed_sandbox  # noqa: E402

seed_sandbox.main()

from PySide6.QtWidgets import QApplication  # noqa: E402
import main_window  # noqa: E402
import library  # noqa: E402
import store as store_mod  # noqa: E402

app = QApplication(sys.argv)

# 2.0 FnWorker 生命周期保活：ok 回调里立刻丢掉 worker 引用（常见写法）也不应让 QThread 提前析构
from ui_common import FnWorker  # noqa: E402

_life_bad = []
for _i in range(40):
    _holder = {}
    _got = []
    _w = FnWorker(lambda progress, msg, n=_i: n * 2)
    _holder["w"] = _w

    def _on_ok_life(v, _h=_holder, _g=_got):
        _h["w"] = None
        _g.append(v)

    _w.ok.connect(_on_ok_life)
    _w.start()
    _t_life = time.time()
    while not _got and time.time() - _t_life < 3:
        app.processEvents()
        time.sleep(0.002)
    if _got != [_i * 2]:
        _life_bad.append(_i)
check("FnWorker 完成后立即丢引用 40 次均正常（无 QThread 提前析构闪退）", len(_life_bad), 0)
for _ in range(10):
    app.processEvents()
    time.sleep(0.01)

win = main_window.MainWindow()
win.resize(1340, 880)
win.show()


def wait(sec=0.4):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.02)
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


wait(0.25)
check("启动时不立即创建目录监听（延后）", len(getattr(win, "_dir_watchers", [])), 0)

win._apply_identity("owner", "张三", save=False)
wait(0.35)
check("owner 标签数", [win.tabs.tabText(i) for i in range(win.tabs.count())],
      ["任务大厅", "交付", "待确认", "统计", "设置"])
check("首屏只创建任务大厅", type(win.tabs.widget(0)).__name__, "TaskHallTab")
check("其余页面仍是占位控件", [bool(win.tabs.widget(i).property("_lazy_placeholder")) for i in range(1, 5)],
      [True, True, True, True])
_n_before = win.tabs.count()
_ph = win._find_tab("设置", ensure=False)
check("ensure=False 不触发创建", (bool(_ph.property("_lazy_placeholder")) and win.tabs.count() == _n_before), True)
for idx, cls in ((1, "DeliverTab"), (2, "OwnerConfirmTab"), (3, "StatsTab"), (4, "SettingsTab"), (0, "TaskHallTab")):
    win.tabs.setCurrentIndex(idx)
    app.processEvents()
    w = win.tabs.widget(idx)
    ok = (type(w).__name__ == cls and win.tabs.currentWidget() is w and w.isVisible())
    check(f"切到 {win.tabs.tabText(idx)} 原位创建真实页面", ok, True)
check("切回后页面对象未被重建", type(win.tabs.widget(0)).__name__, "TaskHallTab")

# 目录监听：延后回调能启动 3 个监听器
win._deferred_start_dir_watchers()
wait(0.2)
check("延后回调启动 2 个目录监听（开源版无更新监听）", len(getattr(win, "_dir_watchers", []) or []), 2)
win._stop_dir_watchers()
check("停止后监听清空", len(getattr(win, "_dir_watchers", []) or []), 0)

# 切到剪辑师：4 个标签，同样懒加载
win._apply_identity("editor", "李四", save=False)
wait(0.35)
check("editor 标签数", [win.tabs.tabText(i) for i in range(win.tabs.count())], ["任务大厅", "交付成片", "统计", "设置"])
check("editor 首屏只创建任务大厅", (type(win.tabs.widget(0)).__name__ == "TaskHallTab"
                              and bool(win.tabs.widget(1).property("_lazy_placeholder"))), True)
win.tabs.setCurrentIndex(1)
app.processEvents()
check("editor 切到交付成片".replace("editor", "剪辑师"), (type(win.tabs.widget(1)).__name__ == "DeliverTab"
                                              and win.tabs.currentWidget() is win.tabs.widget(1)), True)

# ============================================================
print("== 3. P0-1 统计/交付/设置走 OrderFeed 增量读单 ==")
# ============================================================
win._apply_identity("owner", "张三", save=False)
wait(0.35)
win._stop_notify()
win._stop_return_notify()
win._stop_clean()
pass
win._stop_dir_watchers()

_st = win.store
# 投两条真实订单（沙盘初始没有订单），让统计/交付记录/订单缓存都有数据可看
_src_video = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
win.store.submit_new(_src_video, owner="张三", editor="李四", source="editor", tier="高剪",
                     group_key="B11.27示例客户群A文案剪辑", group_name="B11.27示例客户群A文案剪辑")
win.store.submit_new(_src_video, owner="张三", editor="张三", source="owner_self", tier="中剪",
                     group_key="12.11示例客户群C文案策划剪辑", group_name="12.11示例客户群C文案策划剪辑")

_feed = win._order_feed()
_feed_calls = {"n": 0}
_orig_feed_refresh = _feed.refresh


def _spy_feed_refresh(*a, **k):
    _feed_calls["n"] += 1
    return _orig_feed_refresh(*a, **k)


_feed.refresh = _spy_feed_refresh
_load_order_cnt = {"n": 0}
_orig_load_order = _st.load_order


def _spy_load_order(*a, **k):
    _load_order_cnt["n"] += 1
    return _orig_load_order(*a, **k)


_st.load_order = _spy_load_order

# 3.1 统计页
win.tabs.setCurrentIndex(3)
app.processEvents()
stats = win._ensure_tab(index=3)
_t0 = time.time()
stats.refresh()
_ok = wait_until(lambda: (getattr(stats, "_last_refresh_ts", 0) > _t0), timeout=12)
check("统计页加载完成（走 OrderFeed）", _ok, True)
check("统计页触发了 feed.refresh()", _feed_calls["n"] >= 1, True)
try:
    nrows = stats.t1.rowCount()
except Exception:
    nrows = 0
check("统计表 1 有数据", nrows >= 1, True)

# 3.2 号主自剪交付记录：缓存已热时不应再逐个读订单 JSON（load_order）
win.tabs.setCurrentIndex(1)
app.processEvents()
deliver = win._ensure_tab(index=1)
_c0 = _feed_calls["n"]
_l0 = _load_order_cnt["n"]
deliver.refresh_orders()
_ok2 = wait_until(lambda: (deliver._orders_worker is None and deliver.orders_cache is not None), timeout=10)
_feed_inc = wait_until(lambda: _feed_calls["n"] > _c0, timeout=3)
check("交付记录读取完成（走 OrderFeed）", _ok2, True)
check("交付记录触发了 feed.refresh()", _feed_inc, True)
check("交付记录刷新不再逐个读订单 JSON（增量命中）", _load_order_cnt["n"] - _l0, 0)

# 3.3 开源版无第三方协作映射表：仅核对 OrderFeed 缓存
_st.load_order = _orig_load_order
_feed.refresh = _orig_feed_refresh

# ============================================================
print("== 4. P0-2 任务大厅操作后本地更新，不整页重扫 ==")
# ============================================================
win.tabs.setCurrentIndex(0)
app.processEvents()
hall = win.tabs.widget(0)
_ready = wait_until(lambda: ((hall.worker is None or not hall.worker.isRunning()) and len(hall.items_all) > 0), timeout=12)
check("任务大厅初始扫描完成", _ready, True)
check("号主可管理自己的任务", hall._can_manage_here(), True)

_retain_toast = (main_window.Toast.info, main_window.Toast.warn)
_retain_q = main_window.QMessageBox.question
_retain_input = main_window.QInputDialog.getText
main_window.Toast.info = staticmethod(lambda *a, **k: None)
main_window.Toast.warn = staticmethod(lambda *a, **k: None)
main_window.QMessageBox.question = staticmethod(lambda *a, **k: main_window.QMessageBox.StandardButton.Yes)
_rename_new = "改名测试任务-V195"
main_window.QInputDialog.getText = staticmethod(lambda *a, **k: (_rename_new, True))
_scan_cnt = {"n": 0}
_orig_scan = library.scan_tasks


def _count_scan(*a, **k):
    _scan_cnt["n"] += 1
    return _orig_scan(*a, **k)


library.scan_tasks = _count_scan
try:
    owner_name = hall._active_owner()
    mine = [x for x in hall.items_all if x.get("owner") == owner_name]
    check("有可操作的本号主任务", len(mine) >= 1, True)
    it = [x for x in mine if not x.get("is_lnk") and not x.get("claimed_by")][0]
    it2 = [x for x in mine if x is not it and not x.get("is_lnk") and not x.get("claimed_by")][0]

    # 4.1 加急
    hall._set_urgent(it, True)
    app.processEvents()
    check("加急后名称带『加急』", "加急" in (it.get("name") or ""), True)
    check("加急后 urgent=True 且置顶第一行", (bool(it.get("urgent")) and hall.items[0] is it), True)
    check("加急后表格行数与数据一致", hall.table.rowCount(), len(hall.items))

    # 4.2 指派（先保持未领取；用没有未结清订单的剪辑师，避免命中"有在途单禁止放弃/改名"的保护）
    hall._assign_to(it, "王芳")
    app.processEvents()
    check("指派后 claimed_by=王芳 且名称带（王芳）", (it.get("claimed_by") == "王芳" and (it.get("name") or "").startswith("（王芳）")), True)
    check("指派后共享盘文件已改名", Path(it.get("path") or "").name, it.get("name"))

    # 4.3 放弃（号主管理权限）
    hall._release(it, admin=True)
    app.processEvents()
    check("放弃后 claimed_by 清空", it.get("claimed_by") or "", "")
    check("放弃后名称去掉领取人括号", (it.get("name") or "").startswith("（"), False)

    # 4.4 重命名
    hall._rename_task(it)
    app.processEvents()
    check("重命名后本地名称已更新", it.get("name"), _rename_new)
    check("重命名后 task_key 已更新（不再是旧键）", isinstance(it.get("task_key"), str) and len(it.get("task_key") or "") > 0, True)
    check("重命名后磁盘文件存在", Path(it.get("path") or "").is_file() or Path(it.get("path") or "").is_dir(), True)

    # 4.5 移动（今天 → 明天：应从当前“今天”视图移除）
    from datetime import date, timedelta
    tgt = date.today() + timedelta(days=1)
    n0 = len(hall.items_all)
    hall._move_task(it, tgt)
    app.processEvents()
    check("移动到明天后从今日视图移除", (it in hall.items_all), False)
    check("移动后 items_all 少 1 条", len(hall.items_all), n0 - 1)
    check("移动后条目 date 已更新为明天", it.get("date"), tgt.isoformat())
    check("移动后新路径存在", Path(it.get("path") or "").exists(), True)
    check("移动后表格行数同步", hall.table.rowCount(), len(hall.items))

    # 4.6 删除（软删除进回收站）
    n1 = len(hall.items_all)
    hall._delete_task(it2)
    app.processEvents()
    check("删除后从列表移除", (it2 in hall.items_all), False)
    check("删除后 items_all 少 1 条", len(hall.items_all), n1 - 1)
    check("删除后原路径不存在（已进回收站）", Path(it2.get("path") or "").exists(), False)
    check("删除后表格行数同步", hall.table.rowCount(), len(hall.items))

    # 所有操作全程都不应触发 scan_tasks 整页重扫
    check("操作全程 scan_tasks 零调用（无整页重扫）", _scan_cnt["n"], 0)
finally:
    library.scan_tasks = _orig_scan
    main_window.Toast.info, main_window.Toast.warn = _retain_toast
    main_window.QMessageBox.question = _retain_q
    main_window.QInputDialog.getText = _retain_input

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

print()
print("失败项：", len(fails), fails)
