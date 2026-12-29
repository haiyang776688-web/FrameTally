# -*- coding: utf-8 -*-
"""v1.9.8（阶段一 P0）回归测试：启动/共享盘减负。

覆盖：
A. 聊天软件映射不再启动/每日后台自动扫描（定时器不启动；按需补建与设置页手动按钮保留）；
B. 旧群拆分/重复群合并迁移：本机标记成功后启动跳过（不再全量读单）；首次执行成功后自动写标记；
C. OrderFeed 全量对账周期放宽到 30 分钟（1800s）；周期内刷新 0 次 load_order；
D. 待确认页手动刷新不再强制扫客群：5 分钟内复用缓存（0 次扫描）；超过 5 分钟才后台补扫；
E. 启动清理 1.9.6 误写的 %TEMP%\\frametally_thumbs（只删 png/tmp，目录空则删目录）；
F. 启动阶段耗时打点 perf.startup 写入 error.log。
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
import main as app_main  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="v198_"))
_src_a = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
_src_b = str(seed_sandbox.ASSETS / "成片B_中剪_131s_无敏感信息.mp4")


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


# 迁移标记文件隔离到临时目录（不污染真实 data/migrations.json），并预置“已完成”让窗口启动不再跑迁移
_orig_mpath = store_mod.SharedStore._migrations_marker_path
_mig_file = TMP / "migrations.json"
store_mod.SharedStore._migrations_marker_path = lambda self: _mig_file

# ============================================================
print("== B. 迁移标记（先测 store API） ==")
# ============================================================
st = store_mod.SharedStore(seed_sandbox.Z)
check("B1 初始未标记迁移完成", st.migration_done("legacy_groups_v1"), False)
check("B2 不同共享盘根目录互不影响", store_mod.SharedStore(TMP / "other_root").migration_done("legacy_groups_v1"), False)
st.mark_migration_done("legacy_groups_v1")
check("B3 写标记后同一根目录为已完成", st.migration_done("legacy_groups_v1"), True)
st2 = store_mod.SharedStore(seed_sandbox.Z)
check("B4 新实例（模拟下次启动）仍读到已完成", st2.migration_done("legacy_groups_v1"), True)
check("B5 其他共享盘根目录仍未标记", store_mod.SharedStore(TMP / "other_root").migration_done("legacy_groups_v1"), False)

# 准备订单数据
st.submit_new(_src_a, owner="张三", editor="李四", source="editor", tier="高剪",
              group_key="12.11示例客户群C文案策划剪辑", group_name="12.11示例客户群C文案策划剪辑")
st.submit_new(_src_b, owner="张三", editor="张三", source="owner_self", tier="中剪",
              group_key="B11.27示例客户群A文案剪辑", group_name="B11.27示例客户群A文案剪辑")

# ============================================================
print("== C. OrderFeed 全量对账周期 ==")
# ============================================================
check("C1 默认全量对账周期 = 1800s（30 分钟）", store_mod.ORDER_FEED_RECONCILE_SEC, 1800.0)
_feed = store_mod.OrderFeed(st)
check("C2 首次对账周期在 25.5~34.5 分钟抖动区间", (1530.0 <= _feed._period <= 2070.0), True)
_load_cnt = {"n": 0}
_orig_load = st.load_order


def _spy_load(*a, **k):
    _load_cnt["n"] += 1
    return _orig_load(*a, **k)


st.load_order = _spy_load
try:
    _o1 = _feed.refresh()
    _n_orders = len(_o1)
    check("C3 首次全量读到全部订单", _n_orders, 2)
    _load_cnt["n"] = 0
    _feed.refresh()
    check("C4 对账周期内再次刷新 load_order 0 次（走目录 mtime 增量）", _load_cnt["n"], 0)
    _load_cnt["n"] = 0
    _feed.refresh(full=True)
    check("C5 显式 full=True 仍全量重读", _load_cnt["n"], _n_orders)
    # 小周期验证：超过周期后自动做一次全量对账
    _feed_short = store_mod.OrderFeed(st, reconcile_sec=0.05)
    _feed_short.refresh()
    _load_cnt["n"] = 0
    time.sleep(0.15)
    _feed_short.refresh()
    check("C6 超过对账周期后触发一次全量对账", _load_cnt["n"], _n_orders)
finally:
    st.load_order = _orig_load

# ============================================================
print("== E. 旧临时缩略图缓存清理 ==")
# ============================================================
_t1 = TMP / "t1"
_d1 = _t1 / "frametally_thumbs"
_d1.mkdir(parents=True)
(_d1 / "a.png").write_bytes(b"x")
(_d1 / "b.tmp").write_bytes(b"x")
(_d1 / "keep.txt").write_text("k", encoding="utf-8")
check("E1 清理 png/tmp 数量", thumbs.cleanup_legacy_temp_cache(_t1), 2)
check("E2 png/tmp 已删除，非缓存文件保留", ((_d1 / "a.png").exists(), (_d1 / "keep.txt").exists()), (False, True))
(_d1 / "keep.txt").unlink()
thumbs.cleanup_legacy_temp_cache(_t1)
check("E3 目录清空后顺手删除", _d1.exists(), False)
_t2 = TMP / "t2"
_d2 = _t2 / "frametally_thumbs"
_d2.mkdir(parents=True)
(_d2 / "c.png").write_bytes(b"x")
check("E4 只有 png 时清理并删目录", (thumbs.cleanup_legacy_temp_cache(_t2), _d2.exists()), (1, False))
check("E5 目录不存在时返回 0 不报错", thumbs.cleanup_legacy_temp_cache(TMP / "no_such"), 0)

# ============================================================
print("== F. 启动阶段打点 ==")
# ============================================================
_pd = TMP / "perf_data"
_pd.mkdir(parents=True)
_body = app_main._log_startup_perf(_pd, 100.0, 100.2, 100.5, 100.9, 101.0, version="1.9.8")
check("F1 打点文本包含各阶段耗时",
      all(k in _body for k in ("init=200ms", "app=500ms", "window=900ms", "show=1000ms", "version=1.9.8")), True)
_ptxt = (_pd / "error.log").read_text(encoding="utf-8")
check("F2 error.log 写入 perf.startup", ("perf.startup" in _ptxt and "init=200ms" in _ptxt), True)

# ============================================================
print("== A. 聊天软件自动扫描停用 + 迁移跳过 + 手动刷新不强制扫客群 ==")
# ============================================================
_mig_cnt = {"split": 0, "merge": 0}
_orig_split = store_mod.SharedStore.split_legacy_groups
_orig_merge = store_mod.SharedStore.merge_duplicate_groups


def _spy_split(self):
    _mig_cnt["split"] += 1
    return _orig_split(self)


def _spy_merge(self):
    _mig_cnt["merge"] += 1
    return _orig_merge(self)


store_mod.SharedStore.split_legacy_groups = _spy_split
store_mod.SharedStore.merge_duplicate_groups = _spy_merge

# 保证窗口启动时标记已存在（B 节已经写过）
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
try:
    # 开源版无第三方协作映射，跳过 A1-A3
    # A4 迁移已标记：直接调用 _migrate_legacy_groups 不创建后台任务、不读单
    check("A4 迁移标记已存在", win.store.migration_done("legacy_groups_v1"), True)
    win._migrate_legacy_groups()
    wait(0.3)
    check("A5 已标记后调用迁移不启线程", getattr(win, "_migrate_worker_running", False), False)
    check("A6 已标记后 split/merge 未被调用", (_mig_cnt["split"], _mig_cnt["merge"]), (0, 0))

    # A7 清掉标记模拟首次迁移：执行一次后写标记，再调用跳过
    try:
        _mig_file.unlink()
    except Exception:
        pass
    check("A7 清除标记后 migration_done=False", win.store.migration_done("legacy_groups_v1"), False)
    win._migrate_legacy_groups()
    _m_ok = wait_until(lambda: win.store.migration_done("legacy_groups_v1"), timeout=8)
    wait_until(lambda: not getattr(win, "_migrate_worker_running", False), timeout=6)
    check("A8 首次迁移执行完成并写入标记", _m_ok, True)
    check("A9 首次迁移 split/merge 各执行 1 次", (_mig_cnt["split"], _mig_cnt["merge"]), (1, 1))
    win._migrate_legacy_groups()
    wait(0.4)
    check("A10 迁移完成后再次启动调用被跳过", (_mig_cnt["split"], _mig_cnt["merge"]), (1, 1))

    # 打开待确认页等首次加载/客群扫描
    win.tabs.setCurrentIndex(2)
    app.processEvents()
    confirm = win.tabs.widget(2)
    _ready = wait_until(lambda: (confirm.orders_all is not None
                                 and (confirm.worker is None or not confirm.worker.isRunning())
                                 and len(confirm.orders_all) >= 2
                                 and float(confirm._scan_ts or 0) > 0), timeout=12)
    check("A11 待确认页首次加载完成", _ready, True)
    wait_until(lambda: (getattr(confirm, "_scan_worker", None) is None
                        or not confirm._scan_worker.isRunning()), timeout=10)
    wait(0.4)

    _scan_cnt = {"n": 0}
    _orig_sg = library.scan_groups

    def _count_sg(*a, **k):
        _scan_cnt["n"] += 1
        return _orig_sg(*a, **k)

    library.scan_groups = _count_sg
    try:
        # D1 5 分钟内手动刷新：不触发客群扫描
        confirm._scan_ts = time.time()
        _scan_cnt["n"] = 0
        confirm.refresh(auto=False)
        wait_until(lambda: (confirm.worker is None or not confirm.worker.isRunning()), timeout=8)
        wait(0.5)
        check("D1 5 分钟内手动刷新不触发客群扫描（0 次）", _scan_cnt["n"], 0)

        # D2 超过 5 分钟手动刷新：后台补扫一次
        confirm._scan_ts = time.time() - 600
        _scan_cnt["n"] = 0
        confirm.refresh(auto=False)
        wait_until(lambda: (confirm.worker is None or not confirm.worker.isRunning()), timeout=8)
        _scan_hit = wait_until(lambda: _scan_cnt["n"] >= 1, timeout=6)
        check("D2 超过 5 分钟手动刷新触发客群扫描", _scan_hit, True)
        wait_until(lambda: (getattr(confirm, "_scan_worker", None) is None
                            or not confirm._scan_worker.isRunning()), timeout=10)
    finally:
        library.scan_groups = _orig_sg

    # G 任务大厅首次扫描打点标记
    hall = win.tabs.widget(0)
    wait_until(lambda: (hall.worker is None or not hall.worker.isRunning()), timeout=8)
    check("G1 任务大厅首次扫描已记录启动打点标记", bool(getattr(hall, "_boot_scan_logged", False)), True)
finally:
    store_mod.SharedStore.split_legacy_groups = _orig_split
    store_mod.SharedStore.merge_duplicate_groups = _orig_merge
    store_mod.SharedStore._migrations_marker_path = _orig_mpath
    try:
        for nm in ("_stop_notify", "_stop_return_notify", "_stop_clean", "_stop_dir_watchers"):
            getattr(win, nm)()
    except Exception:
        pass
    try:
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
