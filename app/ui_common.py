# -*- coding: utf-8 -*-
"""通用界面组件：后台线程、拖拽区、可拖出文件的列表。"""
import atexit
import os
import threading
from pathlib import Path

from PySide6.QtCore import QMimeData, QThread, Qt, QUrl, Signal, QSize, Slot
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDateEdit, QDoubleSpinBox, QFileDialog, QFrame, QLabel,
    QListWidget, QListWidgetItem, QSpinBox, QVBoxLayout,
)

from media import VIDEO_EXTS

# 正在运行的后台线程保活表：QThread 在线程真正结束前绝不能被 Python 回收。
# 背景（闪退根因）：调用方常在 ok 回调里把 worker 引用置 None（如 self._orders_worker = None），
# 若此时线程还在 run() 收尾，Python 立即析构 QThread C++ 对象，Qt 会直接 abort（0xc0000409）
# 或访问已释放内存（0xc0000005），表现为"用着突然闪退"。这里统一保活到 finished 之后。
_ALIVE_THREADS = {}
_ALIVE_LOCK = threading.Lock()


def _alive_wait_on_exit():
    """进程退出前给仍在跑的后台线程一点收尾时间，避免解释器析构运行中的 QThread 导致崩溃。"""
    try:
        with _ALIVE_LOCK:
            ths = list(_ALIVE_THREADS.values())
    except Exception:
        ths = []
    for w in ths:
        try:
            if w is not None and hasattr(w, "isRunning") and w.isRunning():
                w.wait(1500)
        except Exception:
            pass


atexit.register(_alive_wait_on_exit)


class NoWheelComboBox(QComboBox):
    """下拉框：滚轮滑过不改变当前值，必须点击展开后在下拉列表里选择（或键盘操作）。

    Qt 默认 QComboBox 获得焦点后滚轮划过会直接切换选项，列表里滚动页面时极易误改档位/版本/客群；
    这里仅在弹窗展开时把滚轮交给基类，其余情况忽略滚轮（让事件交给父级滚动页面/表格）。
    """

    def wheelEvent(self, e):
        try:
            if self.view() is not None and self.view().isVisible():
                super().wheelEvent(e)
            else:
                e.ignore()
        except Exception:
            e.ignore()


class NoWheelDateEdit(QDateEdit):
    """日期框：未获得焦点时滚轮不改变日期（防止滚动页面误改日期）。"""

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class NoWheelSpinBox(QSpinBox):
    """数字框：未获得焦点时滚轮不改变数值。"""

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    """小数框：未获得焦点时滚轮不改变数值。"""

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()


class FnWorker(QThread):
    """在后台线程执行 fn(progress, msg)。线程对象保活到真正结束后才允许回收。"""
    ok = Signal(object)
    fail = Signal(str)
    progress = Signal(object)
    message = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def start(self, *args, **kwargs):
        key = id(self)
        try:
            with _ALIVE_LOCK:
                _ALIVE_THREADS[key] = self
            self.finished.connect(self._release_alive)
        except Exception:
            pass
        try:
            super().start(*args, **kwargs)
        except Exception:
            try:
                with _ALIVE_LOCK:
                    _ALIVE_THREADS.pop(key, None)
            except Exception:
                pass
            raise

    @Slot()
    def _release_alive(self):
        # 由 finished 信号排队到主线程执行：此时线程已结束，即使调用方早已丢掉引用也能安全析构
        try:
            with _ALIVE_LOCK:
                _ALIVE_THREADS.pop(id(self), None)
        except Exception:
            pass

    def run(self):
        try:
            res = self.fn(self.progress.emit, self.message.emit)
            self.ok.emit(res)
        except Exception as e:
            self.fail.emit(f"{type(e).__name__}: {e}")


class DropZone(QFrame):
    """把成片拖进来的投递窗口；点击也可选择文件。"""
    filesDropped = Signal(str, list)

    def __init__(self, tier: str, hint: str, accent: str = "#0f7a5e", parent=None):
        super().__init__(parent)
        self.tier = tier
        self.accent = accent
        self.setAcceptDrops(True)
        self.setObjectName("dropZone")
        self.setMinimumHeight(104)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(4)
        self.lbl_title = QLabel(tier)
        self.lbl_title.setObjectName("dropTitle")
        self.lbl_hint = QLabel(hint)
        self.lbl_hint.setObjectName("dropHint")
        self.lbl_hint.setWordWrap(True)
        self.lbl_tip = QLabel("拖入成片，或点击选择文件")
        self.lbl_tip.setObjectName("dropTip")
        lay.addWidget(self.lbl_title)
        lay.addWidget(self.lbl_hint)
        lay.addWidget(self.lbl_tip)
        self._set_state(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _set_state(self, active: bool):
        c = self.accent if active else "#c7ccd6"
        bg = "#effaf5" if active else "#ffffff"
        self.setStyleSheet(
            f"#dropZone{{border:2px dashed {c};border-radius:14px;background:{bg};}}"
            "#dropTitle{font-size:16px;font-weight:700;color:#11463a;}"
            "#dropHint{font-size:11px;color:#64748b;}"
            "#dropTip{font-size:11px;color:#94a3b8;}"
        )

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            self._set_state(True)
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragLeaveEvent(self, e):
        self._set_state(False)

    def dropEvent(self, e):
        self._set_state(False)
        files = []
        for url in e.mimeData().urls():
            p = url.toLocalFile()
            if p and os.path.isfile(p):
                files.append(p)
        if files:
            e.acceptProposedAction()
            self.filesDropped.emit(self.tier, files)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            filt = "视频文件 (" + " ".join("*" + x for x in sorted(VIDEO_EXTS)) + ");;所有文件 (*.*)"
            files, _ = QFileDialog.getOpenFileNames(self, f"选择成片（{self.tier}）", "", filt)
            if files:
                self.filesDropped.emit(self.tier, files)


class FileDragList(QListWidget):
    """号主端成片列表：把一项拖出到微信聊天窗口即发送文件。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setIconSize(QSize(1, 1))
        self.setStyleSheet(
            "QListWidget{border:1px solid #d8e4df;border-radius:10px;padding:4px;background:#fff;}"
            "QListWidget::item{padding:6px 8px;border-bottom:1px solid #eef4f1;}"
            "QListWidget::item:selected{background:#e3f3ec;color:#0d5a48;}"
        )

    def _build_mime(self, items):
        md = QMimeData()
        urls = []
        for it in items:
            p = it.data(Qt.ItemDataRole.UserRole)
            if p and Path(p).exists():
                urls.append(QUrl.fromLocalFile(str(p)))
        md.setUrls(urls)
        return md

    def mimeData(self, items):
        return self._build_mime(items)

    def startDrag(self, supportedActions):
        it = self.currentItem()
        if it is None:
            return
        p = it.data(Qt.ItemDataRole.UserRole)
        if not p or not Path(p).exists():
            return
        md = self._build_mime([it])
        if not md.urls():
            return
        drag = QDrag(self)
        drag.setMimeData(md)
        drag.exec(Qt.DropAction.CopyAction)
