# -*- coding: utf-8 -*-
"""生成真实界面截图（离屏渲染，无系统弹窗；使用示例数据，不联网）。

用法：
    python tools/make_screenshots.py [输出目录，默认 docs/screenshots]

截图内容为实际 PySide6 界面（与发行版同一套窗口/样式），覆盖：
任务大厅、统计、设置、管理中心（账号/全局设置/维护与关于）、登录与首次设置向导，
以及英文界面下的任务大厅与统计页。
"""
import os
import shutil
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase, QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else (ROOT / "docs" / "screenshots")
OUT.mkdir(parents=True, exist_ok=True)

app = QApplication.instance() or QApplication([])
# 离屏平台不自带字体库：显式加载 Windows 系统字体，避免中文渲染成方块
for _fp in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhbd.ttc",
            "C:/Windows/Fonts/msyhl.ttc", "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/simsun.ttc"):
    try:
        if Path(_fp).is_file():
            QFontDatabase.addApplicationFont(_fp)
    except Exception:
        pass
for _nm in ("warning", "information", "critical"):
    setattr(QMessageBox, _nm, staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)

import main as entry  # noqa: E402
import i18n  # noqa: E402
import qt_i18n  # noqa: E402
import main_window as M  # noqa: E402
import config as appcfg  # noqa: E402
import store as store_mod  # noqa: E402
import billing  # noqa: E402

app.setStyle("Fusion")
app.setFont(QFont("Microsoft YaHei UI", 10))
app.setStyleSheet(entry.build_qss())
try:
    _ico = APP_DIR / "assets" / "logo.ico"
    if _ico.is_file():
        app.setWindowIcon(QIcon(str(_ico)))
except Exception:
    pass

TMP = Path(tempfile.mkdtemp(prefix="frametally_shots_"))
CFG = TMP / "config.json"
# 截图里的示例路径用固定演示目录，避免出现系统临时目录（结束后清理）
DEMO = Path("C:/FrameTallyDemo")
try:
    DEMO.mkdir(parents=True, exist_ok=True)
    if not os.access(str(DEMO), os.W_OK):
        raise OSError("not writable")
except Exception:
    DEMO = TMP / "FrameTallyDemo"
    DEMO.mkdir(parents=True, exist_ok=True)
root = DEMO / "共享盘"
local = DEMO / "本地工作目录"
for _d in (root, local):
    if _d.exists():
        shutil.rmtree(_d, ignore_errors=True)
appcfg.config_path = lambda: CFG
appcfg.data_dir = lambda: TMP

M.MainWindow._on_switch_identity = lambda self: None
M.MainWindow._open_bug_report = lambda self: None

W, H = 1440, 900


def pump(n=6, dt=0.04):
    for _ in range(n):
        app.processEvents()
        time.sleep(dt)


def wait_until(fn, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if fn():
                return True
        except Exception:
            pass
        pump(2, 0.05)
    return False


def shot(widget, name):
    pump(4)
    try:
        widget.repaint()
    except Exception:
        pass
    app.processEvents()
    pm = widget.grab()
    p = OUT / name
    pm.save(str(p), "PNG")
    print("shot", name, pm.width(), "x", pm.height())


# ------------------------------------------------------------------ 示例数据
def seed():
    st = store_mod.SharedStore(root)
    st.ensure_layout()
    st.create_admin("admin", "Admin@2026")
    st.add_owner("张三", "张三")
    st.add_owner("王芳", "王芳")
    st.add_editor("李四", "张三")
    st.add_editor("赵六", "张三")
    st.add_editor("孙七", "王芳")

    dt = date.today()
    m, d = dt.month, dt.day
    day_dir = root / "张三" / f"{m}月" / f"{m}{d:02d}"
    tasks = [
        f"{m}.{d}示例客户群A vlog高剪一个月",
        f"{m}.{d}示例客户群A 口播中剪一个月",
        f"加急{m}.{d}示例客户群B 宣传片高剪一个月",
        f"（李四）{m}.{d}示例客户群B 字幕版中剪一个月",
        f"{m}.{d}示例客户群C 直播切片普剪一个月",
        f"复购{m}.{d}示例客户群A 口播高剪一个月",
    ]
    for nm in tasks:
        p = day_dir / nm
        p.mkdir(parents=True, exist_ok=True)
        (p / "素材说明.txt").write_text("示例素材（演示用）\n", encoding="utf-8")
        (p / "素材A.mp4").write_bytes(b"demo")
    # 另一位号主也有任务（不切标签时作为“全部号主”计数）
    day2 = root / "王芳" / f"{m}月" / f"{m}{d:02d}"
    for nm in [f"{m}.{d}示例客户群D 短视频高剪一个月", f"{m}.{d}示例客户群D 口播普剪一个月"]:
        p = day2 / nm
        p.mkdir(parents=True, exist_ok=True)
        (p / "素材A.mp4").write_bytes(b"demo")

    # 示例交付订单（桩掉时长探测，不依赖 ffmpeg）
    vids = {}
    def mkvid(tag, dur):
        p = TMP / "videos" / f"{tag}.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"demo-video")
        vids[str(p)] = float(dur)
        return p
    orig_probe = store_mod.probe_duration
    store_mod.probe_duration = lambda p: vids.get(str(p), 60.0)
    try:
        specs = [
            ("李四", "示例客户群A", "高剪", 182, True),
            ("李四", "示例客户群A", "高剪", 95, True),
            ("李四", "示例客户群A", "中剪", 131, True),
            ("李四", "示例客户群A", "普剪", 76, True),
            ("李四", "示例客户群A", "高剪", 240, True),
            ("李四", "示例客户群A", "中剪", 61, True),
            ("李四", "示例客户群B", "高剪", 150, True),
            ("李四", "示例客户群B", "普剪", 55, True),
            ("赵六", "示例客户群B", "中剪", 128, True),
            ("赵六", "示例客户群B", "高剪", 205, True),
            ("赵六", "示例客户群C", "普剪", 68, True),
            ("李四", "示例客户群A", "中剪", 118, False),
            ("李四", "示例客户群C", "高剪", 160, False),
        ]
        for i, (ed, g, tier, dur, lock) in enumerate(specs):
            v = mkvid(f"{ed}_{g}_{i}", dur)
            o = st.submit_new(v, owner="张三", editor=ed, tier=tier,
                              group_key=g, group_name=g)
            if lock:
                st.confirm_order(o["orderId"], "张三")
        # 号主自剪 1 单（自动锁定）
        v = mkvid("self", 140)
        st.submit_new(v, owner="张三", editor="张三", source="owner_self",
                      tier="高剪", group_key="示例客户群A", group_name="示例客户群A")
        # 1 单退回
        v = mkvid("ret", 102)
        o = st.submit_new(v, owner="张三", editor="李四", tier="中剪",
                          group_key="示例客户群B", group_name="示例客户群B")
        st.return_order(o["orderId"], "张三", "片头字幕需修改后重交")
    finally:
        store_mod.probe_duration = orig_probe
    return st


def write_cfg(role, name, lang):
    cfg = {
        "shared_root": str(root), "local_root": str(local), "language": lang,
        "last_user": {"role": role, "name": name},
        "close_to_tray": False, "edge_hide": False, "hotkey_toggle": "",
        "refresh_minutes": 5, "notify_sound": False, "claim_auto_copy": False,
    }
    appcfg.save_config(cfg)
    return cfg


def open_window(role, name, lang):
    write_cfg(role, name, lang)
    i18n.set_language(lang)
    i18n.set_terms({})
    win = M.MainWindow()
    win.resize(W, H)
    win.show()
    pump(6, 0.06)
    return win


def close_window(win):
    try:
        win.hide()
        win.deleteLater()
    except Exception:
        pass
    pump(4)


def main():
    st = seed()
    qt_i18n.install_qt_hooks(app)

    # 1) 中文 · 剪辑师：任务大厅 / 设置
    win = open_window("editor", "李四", "zh")
    hall = win._find_tab("任务大厅")
    wait_until(lambda: hall.table.rowCount() > 0)
    pump(8, 0.05)
    shot(win, "01-task-hall-zh.png")
    win.tabs.setCurrentIndex(3)
    pump(6)
    shot(win, "04-settings-zh.png")

    # 登录对话框
    try:
        dlg = M.IdentityLoginDialog(win, win.store, "editor", "李四")
        dlg.show(); pump(6)
        shot(dlg, "08-login-dialog-zh.png")
        dlg.hide(); dlg.deleteLater(); pump(3)
    except Exception as e:
        print("skip login dialog:", e)
    close_window(win)

    # 2) 中文 · 号主：统计
    win = open_window("owner", "张三", "zh")
    win.tabs.setCurrentIndex(3)
    pump(8)
    stats = win._find_tab("统计")
    try:
        stats.refresh()
    except Exception:
        pass
    wait_until(lambda: stats.t1.rowCount() > 1, timeout=12)
    pump(10, 0.05)
    shot(win, "02-stats-zh.png")
    # 2b) 中文 · 号主：待确认（新单自动确认 / 人工调条 / 中断检测）
    win.tabs.setCurrentIndex(2)
    pump(8)
    confirm = win._find_tab("待确认")
    try:
        confirm.refresh(auto=True)
    except Exception:
        pass
    wait_until(lambda: bool(confirm.orders_all)
               and (confirm.worker is None or not confirm.worker.isRunning()), timeout=12)
    pump(10, 0.05)
    shot(win, "11-pending-review-zh.png")
    close_window(win)

    # 3) 中文 · 管理员：管理中心（账号管理 / 全局设置 / 维护与关于）
    win = open_window("admin", "admin", "zh")
    win._apply_identity("admin", "admin", save=False)
    pump(10, 0.06)
    adm = win.tabs.currentWidget()
    wait_until(lambda: adm is not None)
    pump(10, 0.06)
    shot(win, "05-admin-accounts-zh.png")
    adm.inner_tabs.setCurrentIndex(2); pump(10, 0.06)
    shot(win, "06-admin-global-settings-zh.png")
    adm.inner_tabs.setCurrentIndex(3); pump(10, 0.06)
    shot(win, "07-admin-maintenance-zh.png")
    close_window(win)

    # 4) English · Editor: Task Hall
    win = open_window("editor", "李四", "en")
    hall = win._find_tab("任务大厅")
    wait_until(lambda: hall.table.rowCount() > 0)
    pump(8, 0.05)
    shot(win, "03-task-hall-en.png")
    close_window(win)

    # 5) English · Owner: Statistics
    win = open_window("owner", "张三", "en")
    win.tabs.setCurrentIndex(3)
    pump(8)
    stats = win._find_tab("统计")
    try:
        stats.refresh()
    except Exception:
        pass
    wait_until(lambda: stats.t1.rowCount() > 1, timeout=12)
    pump(10, 0.05)
    shot(win, "09-stats-en.png")
    close_window(win)

    # 6) 首次使用向导（中文界面）
    try:
        i18n.set_language("zh")
        i18n.set_terms({})
        dlg = M.FirstRunDialog(None, str(DEMO / "新数据目录"))
        dlg.show(); pump(6)
        shot(dlg, "10-first-run-zh.png")
        dlg.hide(); dlg.deleteLater(); pump(3)
    except Exception as e:
        print("skip first-run dialog:", e)

    print("SHOTS_DONE", OUT)


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
        if DEMO != TMP / "FrameTallyDemo":
            shutil.rmtree(DEMO, ignore_errors=True)
    sys.stdout.flush()
    os._exit(0)
