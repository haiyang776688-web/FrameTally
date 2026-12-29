# -*- coding: utf-8 -*-
"""剪辑团队交付系统 · 启动入口。"""
import os
import sys
import threading
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont, QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import config as appcfg  # noqa: E402
import crashlog as _crashlog  # noqa: E402
import main_window  # noqa: E402

QSS = """
* { outline: none; }
QWidget { font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"; font-size: 13px; color: #1c2e29; }
QMainWindow, QWidget#root { background: #f0f4f2; }
QWidget#tabScroll { background: transparent; border: none; }
QWidget#tabInner { background: transparent; }
QFrame#topBar { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0a2c24, stop:0.5 #0f4236, stop:1 #155a4b); border: 1px solid #08241e; border-bottom: 2px solid #c9a45c; border-radius: 14px; }
QLabel#appTitle { font-size: 20px; font-weight: 700; color: #f7f2e4; background: transparent; }
QLabel#appSub { font-size: 12px; color: #b6d0c5; background: transparent; }
QLabel#brandLogo { background: rgba(255, 255, 255, 0.13); border: 1px solid rgba(247, 232, 200, 0.38); border-radius: 21px; }
QLabel#idLabel { font-size: 12px; color: #a9c8bc; background: transparent; }
QLabel#whoPill { background: rgba(255, 255, 255, 0.11); border: 1px solid rgba(255, 255, 255, 0.24); border-radius: 12px; padding: 4px 12px; color: #ffffff; font-weight: 600; }
QFrame#topBar QPushButton { background: rgba(255, 255, 255, 0.10); color: #eef7f3; border: 1px solid rgba(255, 255, 255, 0.26); border-radius: 8px; padding: 6px 12px; font-weight: 600; }
QFrame#topBar QPushButton:hover { background: rgba(255, 255, 255, 0.20); }
QFrame#topBar QPushButton:pressed { background: rgba(255, 255, 255, 0.28); }
QFrame#topBar QPushButton:checked { background: #f7e8c8; color: #5b3d0b; border: 1px solid #d9b36c; font-weight: 700; }
QFrame#topBar QPushButton:checked:hover { background: #f2dcb0; }
QFrame#topBar QPushButton:disabled { background: rgba(255, 255, 255, 0.05); color: rgba(255, 255, 255, 0.4); border-color: rgba(255, 255, 255, 0.1); }
QLabel#appTitle { }
QLabel#pageTitle { font-size: 17px; font-weight: 700; color: #123d33; }
QLabel#pageSub { font-size: 12px; color: #647a73; }
QLabel#muted { color: #6b7f78; font-size: 12px; }
QTabWidget::pane { border: 0; background: transparent; top: 6px; }
QTabBar { background: transparent; }
QTabBar::tab { background: transparent; color: #48635b; padding: 8px 18px; margin-right: 6px; border-radius: 10px; font-size: 14px; }
QTabBar::tab:selected { background: #116b56; color: #ffffff; font-weight: 700; }
QTabBar::tab:hover:!selected { background: #dfeee8; color: #0d5a48; }
QPushButton { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #15805f, stop:1 #106b52); color: #ffffff; border: 1px solid #0d5d47; border-radius: 8px; padding: 7px 16px; font-weight: 600; }
QPushButton:hover { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #128060, stop:1 #0c5c48); }
QPushButton:pressed { background: #0a4d3d; }
QPushButton:disabled { background: #dbe7e2; color: #9db3ac; border: 1px solid #dbe7e2; }
QPushButton#ghost { background: #ffffff; color: #33493f; border: 1px solid #cfdcd6; }
QPushButton#ghost:hover { background: #ecf5f1; border-color: #b9cfc6; }
QPushButton#ghost:pressed { background: #dcece6; }
QPushButton#ghost:checked { background: #fef3c7; color: #92400e; border: 1px solid #e3b65c; font-weight: 700; }
QPushButton#ghost:checked:hover { background: #fde8b5; }
QPushButton#ghost:disabled { background: #f4f8f6; color: #a9bcb5; border-color: #e1ebe7; }
QPushButton#okBtn { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #12a873, stop:1 #0c8a5d); border: 1px solid #0b7a54; }
QPushButton#okBtn:hover { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0f9a6b, stop:1 #0a7a54); }
QPushButton#okBtn:pressed { background: #086a49; }
QPushButton#okBtn:disabled { background: #cfe5db; color: #90b3a6; border: 1px solid #cfe5db; }
QPushButton#dangerBtn { background: #dc2626; border: 1px solid #c11f1f; }
QPushButton#dangerBtn:hover { background: #b91c1c; }
QPushButton#dangerBtn:pressed { background: #991b1b; }
QPushButton#dangerBtn:disabled { background: #f1d6d6; color: #c9a0a0; border: 1px solid #f1d6d6; }
QPushButton#opBtn { background: #ffffff; color: #33493f; border: 1px solid #cfdcd6; border-radius: 7px; padding: 3px 9px; font-size: 12px; font-weight: 500; min-height: 22px; min-width: 0px; }
QPushButton#opBtn:hover { background: #e9f4ef; border-color: #a9c9bd; }
QPushButton#opBtn:pressed { background: #d7ebe2; }
QPushButton#opBtn:disabled { background: #f4f7f6; color: #a3b6af; border-color: #e4ece9; }
QPushButton#opBtn::menu-indicator { image: none; width: 0px; }
QPushButton#opWarn { background: #fff8ec; color: #a05a08; border: 1px solid #f0cf9a; border-radius: 7px; padding: 3px 9px; font-size: 12px; font-weight: 500; min-height: 22px; min-width: 0px; }
QPushButton#opWarn:hover { background: #ffefd5; border-color: #e3b96c; }
QPushButton#opDanger { background: #ffffff; color: #b91c1c; border: 1px solid #ecc3c3; border-radius: 7px; padding: 3px 9px; font-size: 12px; font-weight: 500; min-height: 22px; min-width: 0px; }
QPushButton#opDanger:hover { background: #fef0f0; border-color: #e3a5a5; }
QMenu { background: #ffffff; border: 1px solid #d3e0da; border-radius: 8px; padding: 6px; }
QMenu::item { padding: 7px 18px; border-radius: 6px; color: #22352f; }
QMenu::item:selected { background: #e2f2eb; color: #0c4f3e; }
QMenu::separator { height: 1px; background: #e8efec; margin: 5px 8px; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QPlainTextEdit {
    background: #ffffff; border: 1px solid #cfdcd6; border-radius: 8px; padding: 5px 9px; min-height: 20px;
    selection-background-color: #bfe7d5; selection-color: #0a3d30;
}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover, QDateEdit:hover, QPlainTextEdit:hover { border: 1px solid #a9c6ba; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QDateEdit:focus, QPlainTextEdit:focus { border: 1px solid #12805c; background: #fcfffe; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QDateEdit:disabled { background: #f1f5f3; color: #93a8a0; border-color: #e0e9e5; }
QComboBox, QDateEdit { padding: 5px 3px 5px 9px; }
QSpinBox, QDoubleSpinBox { padding: 5px 24px 5px 9px; }
QComboBox::drop-down, QDateEdit::drop-down { subcontrol-origin: padding; subcontrol-position: center right; width: 20px; border: none; background: transparent; }
QComboBox::down-arrow, QDateEdit::down-arrow { image: url(__ASSETS__/chevron_down.png); width: 12px; height: 12px; }
QComboBox::down-arrow:disabled, QDateEdit::down-arrow:disabled { image: url(__ASSETS__/chevron_down_disabled.png); }
QComboBox::down-arrow:on { image: url(__ASSETS__/chevron_up.png); }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 18px; height: 12px; margin: 2px 3px 0 0; border: none; border-radius: 4px; background: transparent; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 18px; height: 12px; margin: 0 3px 2px 0; border: none; border-radius: 4px; background: transparent; }
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover, QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover { background: #e2f1ea; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url(__ASSETS__/chevron_up.png); width: 9px; height: 9px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url(__ASSETS__/chevron_down.png); width: 9px; height: 9px; }
QSpinBox::up-arrow:disabled, QSpinBox::up-arrow:off, QDoubleSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:off { image: url(__ASSETS__/chevron_up_disabled.png); }
QSpinBox::down-arrow:disabled, QSpinBox::down-arrow:off, QDoubleSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:off { image: url(__ASSETS__/chevron_down_disabled.png); }
QComboBox QAbstractItemView { background: #ffffff; border: 1px solid #cfdcd6; border-radius: 6px; selection-background-color: #d9f0e6; selection-color: #0b3b2f; padding: 4px; outline: none; }
QTableWidget { background: #ffffff; border: 1px solid #d8e4df; border-radius: 12px; gridline-color: #edf3f0; selection-background-color: #d9f0e6; selection-color: #0b3b2f; alternate-background-color: #f7fbf9; }
QTableWidget::item { padding: 4px 6px; }
QTableWidget::item:selected { background: #d9f0e6; color: #0b3b2f; }
QHeaderView { background: transparent; }
QHeaderView::section { background: #eef5f2; border: none; border-bottom: 1px solid #cfdfd8; padding: 8px 10px; font-weight: 700; color: #2f5347; }
QHeaderView::section:hover { background: #e4f1eb; }
QTableCornerButton::section { background: #eef5f2; border: none; border-bottom: 1px solid #cfdfd8; }
QGroupBox { background: #ffffff; border: 1px solid #d8e4df; border-radius: 12px; margin-top: 14px; padding: 16px 14px 12px 14px; font-weight: 700; color: #124f40; }
QGroupBox::title { subcontrol-origin: margin; left: 14px; padding: 0 6px; color: #124f40; }
QListWidget { border: 1px solid #d8e4df; border-radius: 10px; background: #ffffff; outline: none; }
QListWidget::item { padding: 6px 8px; border-bottom: 1px solid #eff4f2; }
QListWidget::item:selected { background: #d9f0e6; color: #0b3b2f; }
QProgressBar { border: none; border-radius: 6px; background: #e2ece8; height: 12px; text-align: center; font-size: 10px; color: #264139; }
QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #16a077, stop:1 #0f7a5e); border-radius: 6px; }
QCheckBox { spacing: 6px; }
QStatusBar { background: transparent; color: #6b7f78; font-size: 12px; }
QStatusBar::item { border: none; }
QMessageBox { background: #ffffff; }
QToolTip { background: #0f2f27; color: #f5f1e4; border: 1px solid #c9a45c; padding: 5px 8px; font-size: 12px; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px 1px 2px 1px; }
QScrollBar::handle:vertical { background: #c2d5cd; border-radius: 4px; min-height: 32px; }
QScrollBar::handle:vertical:hover { background: #9ebcaf; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 1px 2px 1px 2px; }
QScrollBar::handle:horizontal { background: #c2d5cd; border-radius: 4px; min-width: 32px; }
QScrollBar::handle:horizontal:hover { background: #9ebcaf; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
QAbstractScrollArea::corner { background: transparent; }

QFrame#orderCard { background: #ffffff; border: 1px solid #d8e4df; border-radius: 12px; }
QFrame#orderCard:hover { border: 1px solid #9fd8c2; background: #f8fcfa; }
QFrame#orderCard[sel="true"] { border: 1px solid #12a873; background: #eefaf4; }
QFrame#orderCard[flash="true"] { border: 2px solid #f59e0b; background: #fff8e6; }
QLabel#cardKey { color: #6b7f78; font-size: 12px; }
QLabel#cardVal { color: #1c2e29; font-size: 13px; }
QLabel#cardVal[bold="true"] { font-weight: 600; }
QLabel#cardThumb { background: #0f172a; color: #8aa39b; border: 1px solid #dbe6e2; border-radius: 9px; font-size: 11px; }
QFrame#cardSep { background: #eef3f1; border: none; min-height: 1px; max-height: 1px; }
QWidget#cardActions { background: transparent; }
QWidget#cardActions QPushButton { padding: 4px 7px; font-size: 11px; min-height: 24px; border-radius: 6px; }
QWidget#cardActions { background: transparent; }
"""


def build_qss():
    """把样式表里的 __ASSETS__ 替换成实际 assets 目录（打包后在 _internal/assets），保证图标路径可用。"""
    try:
        base = appcfg.assets_dir().as_posix().rstrip("/")
    except Exception:
        base = ""
    return QSS.replace("__ASSETS__", base)


def _selftest():
    """打包后自检：python/exe --selftest，结果写 data/selftest.log。"""
    import shutil as _shutil
    import subprocess as _sp
    import tempfile
    import traceback
    import config as appcfg
    try:
        import media
        media.disable_os_error_dialogs()
    except Exception:
        media = None
    log_dir = appcfg.data_dir()
    lines = []
    try:
        import billing
        import detect
        import gsettings
        import library
        import naming
        import report
        import rules
        import store
        lines.append(f"billing 高剪95s={billing.count_for('高剪', 95)} 中剪131s={billing.count_for('中剪', 131)}")
        cfg = appcfg.load_config()
        lines.append(f"shared_root={cfg.get('shared_root')}")
        lines.append(f"local_root={cfg.get('local_root')}")
        lines.append(f"retention_days={cfg.get('retention_days')}")
        ico = appcfg.assets_dir() / "logo.ico"
        png = appcfg.assets_dir() / "logo.png"
        lines.append("icon=" + ("ok" if (ico.is_file() and png.is_file()) else f"FAIL({appcfg.assets_dir()})"))
        import version as appversion
        lines.append("crashlog=" + ("ok" if (hasattr(_crashlog, "init_runtime_logs") and hasattr(_crashlog, "begin_run")) else "FAIL"))
        lines.append(f"app_version={appversion.APP_VERSION}")
        lines.append("rules=" + ("ok" if rules.eval_rule(rules.rule_high(), 95) == 2 else "FAIL"))
        lines.append(f"count_step={gsettings.option('count_step', 0.5)} detect_enabled={gsettings.option('detect_enabled', False)}")
        try:
            import cv2
            lines.append(f"cv2={cv2.__version__}")
        except Exception:
            lines.append("cv2=missing（可选：内容检测需要）")
        try:
            import zxingcpp  # noqa: F401
            lines.append("zxingcpp=ok")
        except Exception:
            lines.append("zxingcpp=missing（可选：内容检测需要）")
        try:
            ocr, err = detect.get_ocr()
            lines.append("ocr=" + ("ok" if ocr is not None else f"missing（可选）: {err}"))
        except Exception as e:
            lines.append(f"ocr=missing（可选）: {e}")
        sh = store.SharedStore(cfg.get("shared_root") or ".")
        accts = sh.load_accounts()
        lines.append(f"admins={[a.get('name') for a in accts.get('admins', [])]} "
                     f"owners={[o.get('name') for o in accts.get('owners', [])]} "
                     f"editors={[e.get('name') for e in accts.get('editors', [])]}")
        # 真实运行 ffmpeg（-version）并用生成的小视频实测时长读取，不再只查路径
        if media is None:
            raise RuntimeError("media 模块加载失败")
        ff_ok = media.has_ffmpeg()
        lines.append("ffmpeg=" + ("ok" if ff_ok else "FAIL"))
        probe_ok = False
        tmpdir = tempfile.mkdtemp(prefix="selftest_")
        try:
            tmpv = Path(tmpdir) / "t.mp4"
            _sp.run([media.find_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                     "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
                     "-c:v", "mpeg4", str(tmpv)],
                    capture_output=True, timeout=30, creationflags=media._NO_WINDOW)
            dur = media.probe_duration(tmpv)
            probe_ok = (0.8 <= dur <= 1.3)
            lines.append(f"probe_duration={dur:.2f}s " + ("ok" if probe_ok else "FAIL"))
        finally:
            _shutil.rmtree(tmpdir, ignore_errors=True)
        if not ff_ok or not probe_ok:
            raise RuntimeError("ffmpeg / 时长探测自检失败")
        lines.append("SELFTEST_OK")
    except Exception:
        lines.append("SELFTEST_FAIL")
        lines.append(traceback.format_exc())
    try:
        (log_dir / "selftest.log").write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass



def _identity_label(cfg):
    try:
        lu = cfg.get("last_user") if isinstance(cfg, dict) else None
        if not isinstance(lu, dict) or not (lu.get("role") or lu.get("name")):
            return "未登录"
        role = str(lu.get("role") or "")
        name = str(lu.get("name") or "")
        cn = {"owner": "号主", "editor": "剪辑师", "admin": "管理员"}.get(role, role or "未登录")
        return f"{cn}-{name}" if name else cn
    except Exception:
        pass
    return "未知"


def _log_startup_perf(data_dir, t0, t_init, t_app, t_win, t_show, version="") -> str:
    """启动各阶段耗时打点写 error.log（perf.startup），便于后续版本对比优化效果。"""
    try:
        def _ms(x):
            return int((float(x) - float(t0)) * 1000)
        body = (f"init={_ms(t_init)}ms app={_ms(t_app)}ms window={_ms(t_win)}ms show={_ms(t_show)}ms "
                f"version={version} pid={os.getpid()}")
        _crashlog.log_error(data_dir, "perf.startup", body)
        return body
    except Exception:
        return ""


def _cleanup_legacy_thumbs():
    try:
        import thumbs as _thumbs
        return _thumbs.cleanup_legacy_temp_cache()
    except Exception:
        return 0


def _show_last_crash_notice(win, prev, data_dir):
    """上次运行没正常退出时提示一次；诊断日志只保存在本机 data/，不上传。"""
    try:
        from PySide6.QtWidgets import QMessageBox
        logs = []
        try:
            logs = _crashlog.latest_logs(data_dir)
        except Exception:
            logs = []
        started = str((prev or {}).get("startedAt") or "未知时间")
        ver = str((prev or {}).get("version") or "")
        lines = [f"上次运行开始于 {started}" + (f"（v{ver}）" if ver else "") + "，没有正常退出，可能发生了闪退。",
                 "", "诊断日志仅保存在本机（不会上传）："]
        if logs:
            lines += [f"· {p}" for p in logs]
        else:
            lines.append(f"· {data_dir}（crash-日期.log / error.log / qt.log / dumps）")
        lines += ["", "如果再出现闪退，可把上述日志提供给维护者排查。"]
        box = QMessageBox(win)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("上次运行未正常退出")
        box.setText("检测到上次运行异常结束（可能是闪退）")
        box.setInformativeText("\n".join(lines))
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()
    except Exception:
        pass


def main():
    _t0 = time.perf_counter()
    try:
        import media
        media.disable_os_error_dialogs()
    except Exception:
        pass
    if "--selftest" in sys.argv:
        _selftest()
        sys.exit(0)
    try:
        from PySide6.QtGui import QGuiApplication as _QGA
        _QGA.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:
        pass
    # 崩溃/异常诊断日志：只写本机 data/（crash-日期.log / error.log / qt.log / running.flag / dumps）
    try:
        import version as _ver
        _app_ver = str(getattr(_ver, "APP_VERSION", ""))
    except Exception:
        _app_ver = ""
    try:
        _ddir = appcfg.data_dir()
    except Exception:
        _ddir = None
    if _ddir is not None:
        try:
            _crashlog.init_runtime_logs(_ddir, version=_app_ver)
        except Exception:
            pass
        try:
            if getattr(sys, "frozen", False):
                _crashlog.enable_wer_local_dumps(Path(sys.executable).name, _crashlog.dumps_dir_for(_ddir))
        except Exception:
            pass
    _prev_run = None
    if _ddir is not None:
        try:
            _prev_run = _crashlog.begin_run(_ddir, version=_app_ver)
        except Exception:
            _prev_run = None
    # 后台清理旧版误写到系统临时目录的缩略图缓存（不阻塞启动）
    try:
        threading.Thread(target=_cleanup_legacy_thumbs, name="LegacyThumbCleanup", daemon=True).start()
    except Exception:
        pass
    _t_init = time.perf_counter()
    app = QApplication(sys.argv)
    try:
        import i18n
        import qt_i18n
        i18n.set_language(appcfg.load_config().get("language") or "zh")
        qt_i18n.install_qt_hooks(app)
    except Exception:
        pass
    app.setApplicationName("FrameTally")
    app.setApplicationDisplayName("FrameTally")
    app.setOrganizationName("FrameTally")
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyleSheet(build_qss())
    if _ddir is not None:
        try:
            _crashlog.install_qt_handler(_ddir)
        except Exception:
            pass
    try:
        for _nm in ("logo.ico", "logo.png"):
            _ip = appcfg.assets_dir() / _nm
            if _ip.is_file():
                app.setWindowIcon(QIcon(str(_ip)))
                break
    except Exception:
        pass
    _t_app = time.perf_counter()
    win = main_window.MainWindow()
    _t_win = time.perf_counter()
    win.show()
    _t_show = time.perf_counter()
    if _ddir is not None:
        try:
            _log_startup_perf(_ddir, _t0, _t_init, _t_app, _t_win, _t_show, version=_app_ver)
        except Exception:
            pass
    if _prev_run and _ddir is not None:
        try:
            from PySide6.QtCore import QTimer as _QTimer
            _QTimer.singleShot(1500, lambda: _show_last_crash_notice(win, _prev_run, _ddir))
        except Exception:
            pass
    rc = 0
    try:
        rc = app.exec()
    finally:
        if _ddir is not None:
            try:
                _crashlog.end_run(_ddir, reason="normal")
            except Exception:
                pass
    sys.exit(rc)


if __name__ == "__main__":
    main()
