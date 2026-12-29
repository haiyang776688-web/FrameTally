# -*- coding: utf-8 -*-
"""主窗口与各功能页：任务大厅 / 交付（剪辑师·自剪）/ 号主确认 / 统计 / 设置。"""
import contextlib
import copy
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import (
    QAbstractNativeEventFilter, QBuffer, QByteArray, QDate, QEasingCurve, QEvent, QMimeData, QPoint,
    QPropertyAnimation, QRect, QSize, Qt, QTimer, QUrl, Signal, Slot,
)
from PySide6.QtGui import (
    QColor, QCursor, QFont, QGuiApplication, QIcon, QKeySequence, QPainter, QPen, QPixmap,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QKeySequenceEdit, QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QProgressDialog, QPushButton, QScrollArea,
    QSizePolicy, QSpinBox, QSplitter,
    QSystemTrayIcon, QTabBar, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

import billing
import bugreport
import i18n
import qt_i18n
import config as appcfg
import detect
import library
import naming
import report
import rules
import thumbs
import version as appversion
import gsettings
import security
from library import human_size
from store import (
    DEFAULT_OWNERS, OrderFeed, SharedStore, _read_json, _write_json_atomic, default_accounts, today_iso,
)
from fs_watch import DirChangeWatcher
from ui_common import (
    DropZone, FileDragList, FnWorker, NoWheelComboBox, NoWheelDateEdit,
    NoWheelDoubleSpinBox, NoWheelSpinBox,
)

APP_NAME = "剪辑团队交付系统"
APP_BRAND = "FrameTally"
APP_TAGLINE = "素材领取 · 成片交付 · 条数台账 · 客户群累计"
PROJECT_URL = "https://github.com/haiyang776688-web/FrameTally"

C_BLUE = "#2563eb"
C_GREEN = "#059669"
C_ORANGE = "#d97706"
C_URG = "#c2410c"   # 加急：深橙红（任务大厅置顶+加粗）
C_RED = "#dc2626"
C_GRAY = "#6b7280"
C_DARK = "#111827"

# 贴边隐藏：离屏幕左/右/底边 ≤ EDGE_TRIGGER 像素视为吸附（Windows 窗口约有 7~8px 隐形缩放边框，
# 视觉上贴死屏幕时 frameGeometry 会偏出 8px 左右，故阈值留到 12px）；隐藏后露在屏幕内的细条宽度
EDGE_TRIGGER = 12
EDGE_PEEK = 8


def order_group_name(o: dict) -> str:
    """订单展示用完整客群名（旧订单无 groupName 时回退归并键）。"""
    return (o.get("groupName") or "").strip() or o.get("groupKey") or ""


def order_video_name(o: dict) -> str:
    """订单对应成片的原始文件名（用于区分同客群多条视频；旧数据回退共享盘成片文件名）。"""
    o = o or {}
    ver = int(o.get("version") or 0)
    for v in (o.get("versions") or []):
        if isinstance(v, dict) and int(v.get("version") or 0) == ver:
            nm = str(v.get("originalName") or "").strip()
            if nm:
                return nm
    return Path(str(o.get("storedRel") or o.get("filePath") or "")).name


HIST_COLUMNS = ["单号", "客户群", "档位", "版本", "时长", "条数", "来源", "状态", "时间", "操作"]
HIST_DEFAULT_DAYS = 7
HIST_DEFAULT_HEIGHT = 420


def order_rework_resubmitted(o: dict) -> bool:
    """该单是否为「号主返修 → 剪辑师修改后重新提交」的待确认单。

    判定：最近一次提交（submit/revise）之前，最近一次 return 事件的 kind 是 rework
    （或从 locked 状态发起），说明这次是返修重交而不是首次交付新单。
    """
    evs = (o or {}).get("events") or []
    last_sub = -1
    for i, e in enumerate(evs):
        try:
            if e.get("type") in ("submit", "revise"):
                last_sub = i
        except Exception:
            continue
    if last_sub <= 0:
        return False
    for e in reversed(evs[:last_sub]):
        try:
            if e.get("type") == "return":
                return (e.get("kind") == "rework") or (e.get("fromStatus") == "locked")
        except Exception:
            continue
    return False


def _order_hist_ts(o: dict) -> str:
    """交付记录最近活动时间（提交 / 锁定 / 退回时间取最大；ISO 字符串可直接比较）。"""
    return max(str(o.get("submittedAt") or ""), str(o.get("lockedAt") or ""),
               str(o.get("returnedAt") or ""))


def count_adjust_suggest(o: dict) -> int:
    """按「修改满 3 次 +1、满 4 次 +2、满 5 次 +3…」算本次还可按规则加几条（修改次数=版本 V2/V3/V4，不含首次）。"""
    try:
        rev = int(o.get("reviseCount") or 0)
        if rev < 3:
            return 0
        want_total = rev - 2
        got = 0.0
        for a in (o.get("adjustList") or []):
            if isinstance(a, dict) and a.get("kind") == "rule" and not a.get("declined"):
                got += float(a.get("delta") or 0)
        return max(0, int(round(want_total - got)))
    except Exception:
        return 0

def count_adjust_text(o: dict) -> str:
    """卡片上展示的人工调条摘要（无调整返回空串）。"""
    try:
        adj = float(o.get("countAdjust") or 0)
    except Exception:
        adj = 0.0
    if abs(adj) < 1e-9:
        return ""
    sign = "+" if adj > 0 else "-"
    fault = ""
    for a in reversed(o.get("adjustList") or []):
        if isinstance(a, dict) and abs(float(a.get("delta") or 0)) > 1e-9 and a.get("fault"):
            fault = COUNT_FAULT_LABELS.get(a.get("fault"), "")
            break
    s = f"人工 {sign}{billing.fmt_count(abs(adj))} 条" + (f"（{fault}）" if fault else "")
    return s

def count_adjust_display(o: dict, owner_view: bool = True):
    """返回 (卡片文字, tooltip)。owner_view=True 时修改满 3 次且未判定会提示「可判 +N 条」。"""
    lines = []
    for a in (o.get("adjustList") or []):
        if not isinstance(a, dict):
            continue
        d = float(a.get("delta") or 0)
        fl = COUNT_FAULT_LABELS.get(a.get("fault") or "", "")
        when = str(a.get("ts") or "").replace("T", " ")[5:16]
        if abs(d) < 1e-9:
            desc = "判定不加条"
        else:
            desc = f"{'+' if d > 0 else ''}{billing.fmt_count(d)} 条"
        row = f"{when} {a.get('by') or ''} {desc}" + (f"（{fl}）" if fl else "")
        if a.get("reason"):
            row += f"：{a.get('reason')}"
        lines.append(row.strip())
    txt = count_adjust_text(o)
    rev = int(o.get("reviseCount") or 0)
    ver = int(o.get("version") or 1)
    if owner_view and not txt and rev >= 3:
        sug = count_adjust_suggest(o)
        txt = f"修改 {rev} 次，可判 +{sug} 条" if sug > 0 else f"修改 {rev} 次 · 已判定"
    tip = f"修改次数：{rev} 次（按版本 V{ver}，不含首次提交 V1）"
    if lines:
        tip += "\n人工调条记录：\n" + "\n".join(lines)
    return txt, tip

def urgent_display_name(name: str) -> str:
    """任务大厅加急任务显示名：去掉『加急/急急急…』前缀，统一换成醒目的【加急】。"""
    nm = (name or "").strip()
    bm = naming._BRACKET_RE.match(nm)
    pre = bm.group(0) if bm else ""
    rest = nm[bm.end():].strip() if bm else nm
    if naming._URGENT_RE.match(rest):
        rest = naming._URGENT_RE.sub("", rest, count=1).strip()
    return f"{pre}【加急】{rest}".strip()


COUNT_FAULT_LABELS = {"client": "客户原因", "editor": "剪辑师原因", "both": "双方原因",
                      "other": "其他", "": "未说明"}
CONFIRM_CARD_PAGE_SIZE = 30      # 待确认页卡片首批/每次「显示更多」张数
HIST_CARD_PAGE_SIZE = 30         # 交付记录卡片墙首批/每次「显示更多」张数


_ORDER_VFILE_RE = re.compile(r"^v\d{3}\.json$", re.IGNORECASE)


def _orders_watch_filter(rel, action):
    """P1：_交付记录 变更过滤——只关心订单目录本身/events.jsonl/vNNN.json，忽略 review 检测图/反馈截图等噪声。"""
    p = str(rel or "").replace("\\", "/").strip("/")
    if not p:
        return False
    parts = [x for x in p.split("/") if x]
    if not parts or not parts[0].startswith("D"):
        return False
    if len(parts) == 1:
        return True
    if len(parts) == 2:
        nm = parts[1].lower()
        if nm == "events.jsonl" or _ORDER_VFILE_RE.match(parts[1]):
            return True
    return False


def _update_watch_filter(rel, action):
    """（开源版已移除共享盘热更新，保留函数占位避免旧引用报错。）"""
    return False


def _claims_watch_filter(rel, action):
    """P1：_领取记录 只关心顶层领取记录 json 变化。"""
    p = str(rel or "").replace("\\", "/").strip("/").lower()
    return bool(p) and "/" not in p and p.endswith(".json")


def brand_logo_pixmap(size: int = 40):
    """应用 Logo（圆形透明印章徽标）；加载失败返回空 QPixmap。"""
    try:
        fp = appcfg.assets_dir() / "logo.png"
        if fp.is_file():
            pm = QPixmap(str(fp))
            if not pm.isNull():
                dpr = 1.0
                try:
                    dpr = float(QGuiApplication.primaryScreen().devicePixelRatio())
                except Exception:
                    dpr = 1.0
                dpr = max(1.0, min(dpr, 3.0))
                scaled = pm.scaled(int(size * dpr), int(size * dpr),
                                   Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
                scaled.setDevicePixelRatio(dpr)
                return scaled
    except Exception:
        pass
    return QPixmap()


def mk_item(text, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, color=None, bold=False):
    it = QTableWidgetItem(str(text))
    it.setTextAlignment(align)
    if color:
        it.setForeground(QColor(color))
    if bold:
        f = it.font()
        f.setBold(True)
        it.setFont(f)
    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return it


# 统计表中属于界面状态/默认档位的取值才翻译，客户群名、人员名、备注等业务数据保持原样
_TABLE_UI_TOKENS = {
    "号主自剪", "剪辑交付", "未归类", "待确认", "已锁定", "已退回", "已返修",
    "高剪", "中剪", "普剪", "高剪条数", "中剪条数", "普剪条数",
    "剪辑师", "剪辑师 + 自剪", "合计", "首单",
}
_TABLE_UI_RE = re.compile(r"^(?:复购\d+|共 \d+ 人|\d+个月|\d+天|.+（至 \d{4}-\d{2}-\d{2}）)$")


def tr_cell(v):
    if isinstance(v, str) and (v in _TABLE_UI_TOKENS or _TABLE_UI_RE.match(v)):
        return i18n.tr(v)
    return v


def style_table(t: QTableWidget, stretch_col=None):
    t.verticalHeader().setVisible(False)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setAlternatingRowColors(True)
    t.setShowGrid(False)
    t.horizontalHeader().setHighlightSections(False)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    t.horizontalHeader().setStretchLastSection(stretch_col is None)
    t.verticalHeader().setDefaultSectionSize(38)
    t.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    t.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    t.setFocusPolicy(Qt.FocusPolicy.NoFocus)


def finish_cols(t: QTableWidget, max_w=420, stretch_col=None):
    t.resizeColumnsToContents()
    for c in range(t.columnCount()):
        if stretch_col is not None and c == stretch_col:
            continue
        if t.columnWidth(c) > max_w:
            t.setColumnWidth(c, max_w)
        if t.columnWidth(c) < 64:
            t.setColumnWidth(c, 64)


class TableColumns:
    """表头列宽自由拖拽 + 右键勾选显隐列；自定义布局保存在本机配置 column_layouts[key]。

    - 所有数据列 Interactive，可拖动表头分隔线任意调宽；未自定义前沿用页面自动列宽。
    - 表头右键：勾选/取消各列显示（至少保留一列），或『恢复默认列显示与列宽』。
    - 第一次拖动/隐藏后把当前列宽+隐藏列名写入 cfg，之后刷新页面/重启程序沿用；
      未自定义时（返回 False）由页面按内容自动定宽。
    """

    def __init__(self, tab, table: QTableWidget, key: str, exclude=(0,), min_width=34,
                 reset_cb=None):
        self.tab = tab
        self.table = table
        self.key = key
        self.exclude = set(int(x) for x in exclude)
        self.min_width = int(min_width)
        self.reset_cb = reset_cb
        self._applying = False
        self._custom = False
        self._timer = QTimer(tab)
        self._timer.setSingleShot(True)
        self._timer.setInterval(450)
        self._timer.timeout.connect(self._save_now)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        try:
            header.setMinimumSectionSize(28)
        except Exception:
            pass
        for c in range(table.columnCount()):
            header.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_menu)
        header.sectionResized.connect(self._on_resized)
        self._labels = []
        self._refresh_labels()
        self._custom = self._saved_layout() is not None

    def _refresh_labels(self):
        labels = []
        for c in range(self.table.columnCount()):
            it = self.table.horizontalHeaderItem(c)
            labels.append((it.text() if it is not None else "").strip())
        self._labels = labels
        return labels

    def _saved_layout(self):
        try:
            root = self.tab.mw.cfg.get("column_layouts")
            if isinstance(root, dict):
                d = root.get(self.key)
                if isinstance(d, dict):
                    return d
        except Exception:
            pass
        return None

    def is_custom(self):
        return bool(self._custom)

    @contextlib.contextmanager
    def auto(self):
        """页面按自动列宽填表时包住 setColumnWidth，避免被当成用户拖动而写入自定义布局。"""
        self._applying = True
        try:
            yield
        finally:
            self._applying = False

    def apply(self):
        """有保存的自定义布局则套用（列宽 + 隐藏列）并返回 True；否则返回 False。"""
        data = self._saved_layout()
        if not data:
            return False
        labels = self._refresh_labels()
        widths = data.get("widths") if isinstance(data.get("widths"), dict) else {}
        hidden = set(str(x) for x in (data.get("hidden") or []))
        with self.auto():
            for c, name in enumerate(labels):
                if c in self.exclude or not name:
                    continue
                self.table.setColumnHidden(c, name in hidden)
                try:
                    w = int(widths.get(name))
                except Exception:
                    w = 0
                if w >= 28:
                    self.table.setColumnWidth(c, w)
        self._custom = True
        return True

    def _on_resized(self, logical_index, old_size, new_size):
        if self._applying:
            return
        if logical_index in self.exclude or new_size <= 0:
            return
        self._custom = True
        self._timer.start()

    def _current_layout(self):
        labels = self._refresh_labels()
        header = self.table.horizontalHeader()
        widths = {}
        hidden = []
        for c, name in enumerate(labels):
            if c in self.exclude or not name:
                continue
            if self.table.isColumnHidden(c):
                hidden.append(name)
            try:
                w = int(header.sectionSize(c))
            except Exception:
                w = 0
            if w >= 28:
                widths[name] = w
        return {"widths": widths, "hidden": hidden}

    def _save_now(self):
        try:
            cfg = self.tab.mw.cfg
            root = cfg.get("column_layouts")
            if not isinstance(root, dict):
                root = {}
                cfg["column_layouts"] = root
            root[self.key] = self._current_layout()
            appcfg.save_config(cfg)
            self._custom = True
        except Exception:
            pass

    def _visible_data_cols(self):
        out = []
        for c in range(self.table.columnCount()):
            if c in self.exclude:
                continue
            it = self.table.horizontalHeaderItem(c)
            if it is None or not (it.text() or "").strip():
                continue
            if not self.table.isColumnHidden(c):
                out.append(c)
        return out

    def _toggle(self, c):
        if c in self.exclude or c < 0 or c >= self.table.columnCount():
            return
        it = self.table.horizontalHeaderItem(c)
        if it is None or not (it.text() or "").strip():
            return
        will_hide = not self.table.isColumnHidden(c)
        if will_hide and len(self._visible_data_cols()) <= 1:
            try:
                self.tab.mw.statusBar().showMessage(
                    "至少保留一列显示；如需恢复全部列请在表头右键选『恢复默认列显示与列宽』", 5000)
            except Exception:
                pass
            return
        with self.auto():
            self.table.setColumnHidden(c, will_hide)
        self._timer.stop()
        self._save_now()

    def set_column_hidden(self, c, hidden=None):
        """按列号显示/隐藏（隐藏后仍可从表头右键菜单重新勾选显示）。"""
        c = int(c)
        if c < 0 or c >= self.table.columnCount():
            return
        want = (not self.table.isColumnHidden(c)) if hidden is None else bool(hidden)
        if bool(self.table.isColumnHidden(c)) != want:
            self._toggle(c)
            if bool(self.table.isColumnHidden(c)) != want and not want:
                # 解除隐藏不受“至少保留一列”限制，直接显示
                with self.auto():
                    self.table.setColumnHidden(c, False)
                self._timer.stop()
                self._save_now()

    def build_menu(self):
        """表头右键菜单：勾选列显示/隐藏 + 恢复默认（单独方法便于测试）。"""
        labels = self._refresh_labels()
        menu = QMenu(self.tab)
        title = menu.addAction("显示列（勾选显示，取消勾选隐藏）")
        title.setEnabled(False)
        for c, name in enumerate(labels):
            if c in self.exclude or not name:
                continue
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(not self.table.isColumnHidden(c))
            act.triggered.connect(lambda checked=False, _c=c: self._toggle(_c))
        menu.addSeparator()
        act_reset = menu.addAction("恢复默认列显示与列宽")
        act_reset.triggered.connect(self.reset_default)
        tip = menu.addAction("提示：拖动表头分隔线可自由调列宽")
        tip.setEnabled(False)
        return menu

    def _show_menu(self, pos):
        try:
            menu = self.build_menu()
            menu.exec(self.table.horizontalHeader().mapToGlobal(pos))
        except Exception:
            pass

    def _drop_saved(self):
        try:
            cfg = self.tab.mw.cfg
            root = cfg.get("column_layouts")
            if not isinstance(root, dict):
                root = {}
                cfg["column_layouts"] = root
            # save_config 会合并磁盘旧配置；用 None 显式覆盖才能删除该表的旧布局
            root[self.key] = None
            appcfg.save_config(cfg)
        except Exception:
            pass
        self._custom = False

    def reset_default(self):
        """恢复默认列显示与列宽，并清除该表的自定义布局。"""
        self._timer.stop()
        with self.auto():
            labels = self._refresh_labels()
            for c, name in enumerate(labels):
                if c in self.exclude or not name:
                    continue
                self.table.setColumnHidden(c, False)
        self._drop_saved()
        cb = self.reset_cb
        if callable(cb):
            try:
                with self.auto():
                    cb()
            except Exception:
                pass


class Toast:
    @staticmethod
    def info(parent, title, text):
        QMessageBox.information(parent, title, text)

    @staticmethod
    def warn(parent, title, text):
        QMessageBox.warning(parent, title, text)


# ======================================================================
# 全局热键（Windows RegisterHotKey + 原生消息过滤）
# ======================================================================

HOTKEY_ID = 0xB001

_HOTKEY_MODS = {
    "ctrl": 0x0002, "control": 0x0002,
    "alt": 0x0001,
    "shift": 0x0004,
    "win": 0x0008, "meta": 0x0008,
}
_HOTKEY_VK = {
    "space": 0x20, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "enter": 0x0D, "return": 0x0D, "backspace": 0x08,
    "del": 0x2E, "delete": 0x2E, "ins": 0x2D, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE,
    "slash": 0xBF, "backslash": 0xDC, "semicolon": 0xBA, "quote": 0xDE,
    "bracketleft": 0xDB, "bracketright": 0xDD, "quoteleft": 0xC0,
    "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD,
    "\\\\": 0xDC, ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF,
}


def parse_hotkey(text: str):
    """把 'Ctrl+Alt+H' 解析为 (Windows 修饰键位掩码, 虚拟键码)；无法识别返回 None。

    全局热键至少需要 Ctrl / Alt / Shift / Win 之一 + 一个普通按键。
    """
    s = (text or "").strip()
    if not s:
        return None
    parts = [p.strip() for p in s.split("+") if p.strip()]
    if len(parts) < 2:
        return None
    mods = 0
    key = ""
    for i, p in enumerate(parts):
        low = p.lower()
        if low in _HOTKEY_MODS:
            mods |= _HOTKEY_MODS[low]
        elif i == len(parts) - 1:
            key = p
        else:
            return None
    if not mods or not key:
        return None
    low = key.lower()
    vk = 0
    if len(low) == 1 and ("a" <= low <= "z" or "0" <= low <= "9"):
        vk = ord(low.upper())
    elif low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 24:
        vk = 0x70 + int(low[1:]) - 1
    elif low in _HOTKEY_VK:
        vk = _HOTKEY_VK[low]
    if not vk:
        return None
    return mods, vk


class HotkeyNativeFilter(QAbstractNativeEventFilter):
    """拦截 Windows WM_HOTKEY 消息并回调。"""

    def __init__(self, callback):
        super().__init__()
        self._callback = callback

    def nativeEventFilter(self, eventType, message):
        try:
            et = bytes(eventType) if not isinstance(eventType, (bytes, bytearray)) else eventType
        except Exception:
            et = b""
        if et in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                import ctypes
                from ctypes import wintypes
                addr = int(message)
                msg = wintypes.MSG.from_address(addr)
                if msg.message == 0x0312 and int(msg.wParam) == HOTKEY_ID:
                    self._callback()
                    return True, 0
            except Exception:
                pass
        return False, 0


# ======================================================================
# 任务大厅
# ======================================================================

class BatchRenameDialog(QDialog):
    """批量重命名：逐行可改新名 + 上方查找替换统一应用。"""

    def __init__(self, parent, items):
        super().__init__(parent)
        self.setWindowTitle("批量重命名任务")
        self.resize(760, 480)
        self.items = list(items or [])
        lay = QVBoxLayout(self)
        tip = QLabel(
            "可直接双击「新名称（可改）」列逐个修改；也可以用上方「查找 / 替换为」对全部选中任务统一替换。\n"
            "快捷方式必须保留 .lnk 结尾；重名、非法字符、有未结清单的任务在确认时逐条跳过并在结束后汇总。"
        )
        tip.setWordWrap(True)
        tip.setObjectName("muted")
        lay.addWidget(tip)
        hb = QHBoxLayout()
        hb.addWidget(QLabel("查找"))
        self.find_edit = QLineEdit()
        self.find_edit.setPlaceholderText("例如：（示例旧名）")
        hb.addWidget(self.find_edit, 1)
        hb.addWidget(QLabel("替换为"))
        self.repl_edit = QLineEdit()
        self.repl_edit.setPlaceholderText("留空 = 删除这段文字")
        hb.addWidget(self.repl_edit, 1)
        btn = QPushButton("应用到全部")
        btn.setObjectName("ghost")
        btn.clicked.connect(self._apply_replace)
        hb.addWidget(btn)
        lay.addLayout(hb)
        self.table = QTableWidget(len(self.items), 2)
        self.table.setHorizontalHeaderLabels(["原名称", "新名称（可改）"])
        style_table(self.table)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        self.table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for r, it in enumerate(self.items):
            a = QTableWidgetItem(it["name"])
            a.setFlags(a.flags() & ~Qt.ItemFlag.ItemIsEditable)
            a.setToolTip(it["name"])
            self.table.setItem(r, 0, a)
            b = QTableWidgetItem(it["name"])
            b.setFlags(Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            b.setToolTip("双击或选中后直接输入新名称")
            self.table.setItem(r, 1, b)
        lay.addWidget(self.table, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("确认重命名")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _apply_replace(self):
        f = self.find_edit.text()
        if not f:
            QMessageBox.information(self, "请填写查找内容", "先在「查找」里填写要替换的文字，例如：（示例旧名）")
            return
        r = self.repl_edit.text()
        for i, it in enumerate(self.items):
            self.table.item(i, 1).setText(it["name"].replace(f, r))

    def _on_ok(self):
        for i in range(len(self.items)):
            if not (self.table.item(i, 1).text() or "").strip():
                QMessageBox.warning(self, "名称不能为空", f"第 {i + 1} 行新名称为空，请填写或取消。")
                return
        self.accept()

    def result_changes(self):
        out = []
        for i, it in enumerate(self.items):
            out.append((it, (self.table.item(i, 1).text() or "").strip()))
        return out


class BugReportDialog(QDialog):
    """Bug 反馈：填写描述，可选附带当前主窗口截图，提交写入共享盘 _系统\\bug反馈\\。"""

    def __init__(self, mw):
        super().__init__(mw)
        self.mw = mw
        self.saved = None
        self.setWindowTitle("Bug 反馈")
        self.resize(640, 480)
        lay = QVBoxLayout(self)
        tip = QLabel(
            "把遇到的问题写清楚（在哪个页面、点了什么按钮、看到什么现象），提交后会自动记录到共享盘，"
            "后续修复时可直接读取这条记录。"
        )
        tip.setWordWrap(True)
        tip.setObjectName("muted")
        lay.addWidget(tip)
        form = QFormLayout()
        self.kind_combo = NoWheelComboBox()
        self.kind_combo.addItems(list(bugreport.KINDS))
        self.kind_combo.setCurrentText("其它")
        form.addRow("问题类型", self.kind_combo)
        cur = mw.current or {}
        role = cur.get("role") or ""
        name = cur.get("name") or ""
        page = ""
        try:
            page = mw.tabs.tabText(mw.tabs.currentIndex())
        except Exception:
            pass
        self._ctx = {"role": role, "name": name, "page": page}
        info = QLabel(f"{bugreport.who_label(role, name)} · 当前页：{page or '—'} · 版本：{appversion.APP_VERSION}")
        info.setObjectName("muted")
        form.addRow("自动附带", info)
        lay.addLayout(form)
        lay.addWidget(QLabel("问题描述（必填）"))
        self.desc_edit = QPlainTextEdit()
        self.desc_edit.setPlaceholderText(
            "例如：点『检测』后状态栏提示成功，但待确认页面没有显示检测结果……")
        lay.addWidget(self.desc_edit, 1)
        self.chk_shot = QCheckBox("附带当前界面截图（抓取主窗口当前画面，随反馈一起保存到共享盘）")
        self.chk_shot.setChecked(True)
        lay.addWidget(self.chk_shot)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("提交反馈")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        bb.accepted.connect(self._submit)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _grab_png(self):
        try:
            pm = self.mw.grab()
            if pm.isNull():
                return None
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QBuffer.OpenModeFlag.WriteOnly)
            pm.save(buf, "PNG")
            buf.close()
            return bytes(ba)
        except Exception:
            return None

    def _submit(self):
        desc = (self.desc_edit.toPlainText() or "").strip()
        if not desc:
            QMessageBox.warning(self, "请填写问题描述", "先写清楚遇到的问题，再点『提交反馈』。")
            return
        shot = self._grab_png() if self.chk_shot.isChecked() else None
        try:
            shared = self.mw.cfg.get("shared_root") or ""
        except Exception:
            shared = ""
        res = bugreport.save_report(
            shared, desc, kind=self.kind_combo.currentText(),
            role=self._ctx.get("role", ""), name=self._ctx.get("name", ""),
            page=self._ctx.get("page", ""), version=appversion.APP_VERSION,
            screenshot_png=shot,
        )
        if not res.get("ok"):
            QMessageBox.warning(
                self, "提交失败",
                (res.get("error") or "写入共享盘失败，请检查共享盘是否可写。") +
                "\n\n（反馈内容还在窗口里，可稍后重试或复制出来）")
            return
        self.saved = res
        self.accept()


TAG_STATUS_LABELS = {"todo": "未做", "doing": "制作中", "done": "已完成"}


def _tag_text(tag, with_note=True) -> str:
    """个人任务标签的展示文字：制作中 · 顺序1 · 备注。"""
    if not isinstance(tag, dict):
        return ""
    parts = []
    st = str(tag.get("status") or "").strip()
    if st in TAG_STATUS_LABELS:
        parts.append(TAG_STATUS_LABELS[st])
    od = str(tag.get("order") or "").strip()
    if od:
        parts.append(f"顺序{od}")
    nt = str(tag.get("note") or "").strip()
    if nt and with_note:
        parts.append(nt)
    return " · ".join(parts)


class TaskTagDialog(QDialog):
    """给已领取任务打个人标签：进度（未做/制作中/已完成）+ 制作顺序 + 备注。"""

    def __init__(self, parent, o, tag=None):
        super().__init__(parent)
        o = o or {}
        tag = tag if isinstance(tag, dict) else {}
        self._cleared = False
        self.setWindowTitle("任务标签")
        self.setMinimumWidth(480)
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        head = QLabel(
            f"任务：{naming.clean_for_display(o.get('name') or '')}\n"
            f"号主：{o.get('owner', '')} · {o.get('date_label', '')} · "
            f"客户群：{o.get('group_name') or o.get('group_key') or '—'}")
        head.setWordWrap(True)
        head.setStyleSheet("font-weight:600;color:#111827;")
        lay.addWidget(head)
        tip = QLabel("个人标签只给你自己在任务大厅看清这条任务做没做、先做哪条用；"
                     "不修改任务名，也不影响号主确认与交付单。标签保存在该任务的领取记录里，换电脑同步可见。")
        tip.setObjectName("muted")
        tip.setWordWrap(True)
        lay.addWidget(tip)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.combo_status = NoWheelComboBox()
        self.combo_status.addItem("（不设进度）", "")
        for k in ("todo", "doing", "done"):
            self.combo_status.addItem(TAG_STATUS_LABELS[k], k)
        _idx = self.combo_status.findData(str(tag.get("status") or ""))
        self.combo_status.setCurrentIndex(_idx if _idx >= 0 else 0)
        form.addRow("进度标签", self.combo_status)
        self.edit_order = QLineEdit(str(tag.get("order") or ""))
        self.edit_order.setPlaceholderText("如 1、2、3，用来排制作先后顺序（可留空）")
        self.edit_order.setMaxLength(12)
        form.addRow("制作顺序", self.edit_order)
        self.edit_note = QLineEdit(str(tag.get("note") or ""))
        self.edit_note.setPlaceholderText("备注，如：先做这条 / 客户急着要 / 等素材（可留空）")
        self.edit_note.setMaxLength(60)
        form.addRow("备注", self.edit_note)
        lay.addLayout(form)
        self.preview_lbl = QLabel("")
        self.preview_lbl.setWordWrap(True)
        self.preview_lbl.setStyleSheet("color:#c2410c;font-weight:600;")
        lay.addWidget(self.preview_lbl)
        if tag.get("updatedAt"):
            meta = QLabel(f"上次修改：{str(tag.get('updatedAt') or '').replace('T', ' ')[:16]}"
                          + (f" · {tag.get('by')}" if tag.get("by") else ""))
            meta.setObjectName("muted")
            meta.setWordWrap(True)
            lay.addWidget(meta)
        row = QHBoxLayout()
        b_clear = QPushButton("清除标签")
        b_clear.setObjectName("ghost")
        b_clear.setToolTip("移除这条任务的个人标签（不改任务名与领取状态）")
        b_clear.clicked.connect(self._clear)
        row.addWidget(b_clear)
        row.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.setObjectName("ghost")
        b_cancel.clicked.connect(self.reject)
        row.addWidget(b_cancel)
        self.btn_save = QPushButton("保存标签")
        self.btn_save.setObjectName("okBtn")
        self.btn_save.clicked.connect(self.accept)
        row.addWidget(self.btn_save)
        lay.addLayout(row)
        self.combo_status.currentIndexChanged.connect(self._update_preview)
        self.edit_order.textChanged.connect(self._update_preview)
        self.edit_note.textChanged.connect(self._update_preview)
        self._update_preview()

    def _current_tag(self):
        if self._cleared:
            return {"status": "", "order": "", "note": ""}
        return {
            "status": str(self.combo_status.currentData() or ""),
            "order": (self.edit_order.text() or "").strip(),
            "note": (self.edit_note.text() or "").strip(),
        }

    def _update_preview(self, *_):
        txt = _tag_text(self._current_tag())
        self.preview_lbl.setText("标签预览：" + (txt if txt else "（不显示标签）"))

    def _clear(self):
        self._cleared = True
        self.accept()

    def result_tag(self):
        return self._current_tag()


HALL_PAGE_SIZE = 60      # 任务大厅首屏/每次「显示更多」渲染的行数（避免一次创建上千行控件卡顿）


class TaskHallTab(QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        self.items = []
        self.items_all = []
        self.owners = []
        self.selected_keys = set()
        self._filling = False
        self._last_op_w = 140
        self._fill_fp = None
        self._hall_limit = HALL_PAGE_SIZE
        self._hall_ctx = None
        self._created_ts = time.time()
        self._boot_scan_logged = False
        self._op_hint_cache = {}
        self._suppress_refresh = False
        self._pending_refresh = False
        self.worker = None
        self.claim_worker = None
        self.claim_cancel = None
        self.last_refresh = None
        # P2：自动刷新间隔 60 分钟（沿用配置）+ 0~45 秒随机抖动，避免多台客户端同一秒一起扫描共享盘
        _rmins = int(mw.cfg.get("refresh_minutes", 60))
        self._refresh_span = timedelta(minutes=_rmins) + timedelta(milliseconds=random.randint(0, 45000))
        self.next_refresh = datetime.now() + self._refresh_span
        self._build()
        self._rebuild_owner_tabs()
        self._update_batch_bar()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(int(self._refresh_span.total_seconds() * 1000))
        self.tick = QTimer(self)
        self.tick.timeout.connect(self._tick)
        self.tick.start(15000)
        # 启动首次扫描错峰 0.2~5.2 秒（避免 40+ 客户端同时打开时一起扫共享盘）
        # 用子对象定时器（随页面销毁）：避免切身份销毁页面后，遗留的 singleShot 回调还去扫共享盘/碰已删控件
        self._boot_timer = QTimer(self)
        self._boot_timer.setSingleShot(True)
        self._boot_timer.timeout.connect(self.refresh)
        self._boot_timer.start(200 + random.randint(0, 5000))

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 8, 4, 4)
        lay.setSpacing(10)
        top = QHBoxLayout()
        h1 = QLabel("任务大厅")
        h1.setObjectName("pageTitle")
        self.sub = QLabel("按号主分标签（默认你的号主，可切换其他号主领取）；点『领取』＝ 改名为（剪辑师）并复制到你的本地目录")
        self.sub.setObjectName("pageSub")
        self.sub.setToolTip(self.sub.text())
        self.sub.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(h1)
        top.addSpacing(10)
        top.addWidget(self.sub, 1)
        self.date_lbl = QLabel("查看日期")
        self.date_lbl.setObjectName("muted")
        top.addWidget(self.date_lbl)
        self.date_edit = NoWheelDateEdit(QDate.currentDate())
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat("yyyy-MM-dd")
        self.date_edit.setFixedWidth(128)
        self.date_edit.setToolTip("查看指定日期（可选未来日期，如明天）的任务；默认今天")
        self.date_edit.dateChanged.connect(self._on_date_changed)
        top.addWidget(self.date_edit)
        self.btn_today = QPushButton("今天")
        self.btn_today.setObjectName("ghost")
        self.btn_today.clicked.connect(lambda: self._set_view_date(date.today()))
        top.addWidget(self.btn_today)
        self.btn_tomorrow = QPushButton("明天")
        self.btn_tomorrow.setObjectName("ghost")
        self.btn_tomorrow.clicked.connect(lambda: self._set_view_date(date.today() + timedelta(days=1)))
        top.addWidget(self.btn_tomorrow)
        self.chk_week = QCheckBox(i18n.tr("近 3 天未领"))
        self.chk_week.setToolTip(i18n.tr("查看最近 3 天（今天及之前 2 天）还没领取的任务；任务大厅扫描范围也同步缩到 3 天，更快"))
        self.chk_week.toggled.connect(self._on_week_toggle)
        top.addWidget(self.chk_week)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        top.addWidget(self.btn_refresh)
        self.btn_trash = QPushButton("回收站")
        self.btn_trash.setObjectName("ghost")
        self.btn_trash.setToolTip("查看已删除的任务包：可打开位置、一键恢复回原日期目录\n"
                                  "（回收站保留天数与设置里『自动清理』一致，过期自动清理）")
        self.btn_trash.clicked.connect(self._open_recycle)
        self.btn_trash.setVisible(self.mw.current.get("role", "") in ("owner", "admin"))
        top.addWidget(self.btn_trash)
        lay.addLayout(top)

        self.owner_tabs = QTabBar()
        self.owner_tabs.setDrawBase(False)
        self.owner_tabs.setExpanding(False)
        self.owner_tabs.setMinimumHeight(34)
        self.owner_tabs.currentChanged.connect(self._on_owner_tab_changed)
        lay.addWidget(self.owner_tabs)

        bar = QHBoxLayout()
        self.status_lbl = QLabel("准备扫描…")
        self.status_lbl.setObjectName("muted")
        self.auto_lbl = QLabel("")
        self.auto_lbl.setObjectName("muted")
        bar.addWidget(self.status_lbl, 1)
        bar.addWidget(self.auto_lbl)
        lay.addLayout(bar)

        # 号主批量操作栏（仅号主自己的号主标签可见）
        self.batch_bar = QWidget()
        bl = QHBoxLayout(self.batch_bar)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        self.batch_lbl = QLabel("已选 0 项")
        self.batch_lbl.setStyleSheet("font-weight:600;color:#1f2937;")
        bl.addWidget(self.batch_lbl)
        self.batch_btns = []
        for text, tip, slot in (
            ("批量移动", "把勾选的任务批量移到今天 / 明天 / 后天 / 指定日期", self._batch_move),
            ("批量重命名", "逐行修改或用查找替换批量改名", self._batch_rename),
            ("批量放弃", "放弃勾选的已领取/被指派任务，恢复原客群名称", self._batch_release),
            ("批量删除", "软删除勾选的任务到共享盘 _系统/_回收站", self._batch_delete),
        ):
            b = QPushButton(text)
            b.setObjectName("opBtn")
            b.setToolTip(tip)
            b.clicked.connect(slot)
            bl.addWidget(b)
            self.batch_btns.append(b)
            if text == "批量移动":
                self.btn_batch_move = b
        self.btn_batch_clear = QPushButton("清空选择")
        self.btn_batch_clear.setObjectName("opBtn")
        self.btn_batch_clear.clicked.connect(lambda: self._set_all_checked(False))
        bl.addWidget(self.btn_batch_clear)
        self.batch_btns.append(self.btn_batch_clear)
        bl.addStretch(1)
        # 搜索框：只过滤当前号主标签下的任务（客户群 / 任务名 / 备注 / 领取人 / 我的标签）
        self.search_lbl = QLabel("")
        self.search_lbl.setObjectName("muted")
        self.search_lbl.setVisible(False)
        bl.addWidget(self.search_lbl)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索当前号主任务…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedWidth(220)
        self.search_edit.setToolTip(
            "只搜索当前号主标签下的任务：客户群名 / 任务名 / 状态备注 / 领取人 / 我的标签（进度、顺序、备注）；\n"
            "多个关键词用空格分开（需同时包含）；按 Esc 清空")
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.search_edit.returnPressed.connect(self._apply_filter_now)
        self.search_edit.installEventFilter(self)
        bl.addWidget(self.search_edit)
        self.batch_bar.setVisible(True)
        lay.addWidget(self.batch_bar)
        self._search_kw = ""
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(160)
        self._search_timer.timeout.connect(self._apply_filter_now)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["", "日期", "号主", "客户群 / 任务目录", "状态", "操作"])
        style_table(self.table)
        # 行内操作按钮实际高约 30（单元格控件高度 = 行高 - 8），行高留 42 避免按钮被裁
        self.table.verticalHeader().setDefaultSectionSize(42)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        hi = self.table.horizontalHeaderItem(0)
        if hi is not None:
            hi.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            hi.setCheckState(Qt.CheckState.Unchecked)
            hi.setToolTip("全选 / 取消全选当前列表")
        self.table.setColumnHidden(0, True)
        # 列宽自由拖拽 + 表头右键显隐列（列宽/隐藏列保存到本机配置）
        self.cols = TableColumns(self, self.table, "task_hall", exclude=(0,), reset_cb=self._auto_layout)
        lay.addWidget(self.table, 1)

        # 大列表分批渲染：默认先渲染前 HALL_PAGE_SIZE 行，点「显示更多」再追加
        self.more_bar = QWidget()
        mb = QHBoxLayout(self.more_bar)
        mb.setContentsMargins(0, 0, 0, 0)
        mb.setSpacing(8)
        self.more_lbl = QLabel("")
        self.more_lbl.setObjectName("muted")
        mb.addWidget(self.more_lbl)
        mb.addStretch(1)
        self.btn_more = QPushButton(i18n.tr("显示更多"))
        self.btn_more.setObjectName("ghost")
        self.btn_more.setToolTip(f"每次再多显示 {HALL_PAGE_SIZE} 条任务（一次渲染太多行会拖慢界面）")
        self.btn_more.clicked.connect(self._show_more)
        mb.addWidget(self.btn_more)
        self.more_bar.setVisible(False)
        lay.addWidget(self.more_bar)

        copy_row = QHBoxLayout()
        copy_row.setSpacing(8)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        copy_row.addWidget(self.progress, 1)
        self.btn_cancel_copy = QPushButton("中断复制")
        self.btn_cancel_copy.setObjectName("ghost")
        self.btn_cancel_copy.setToolTip("停止正在进行的素材复制，并删除本地已写入的半成品文件夹\n（共享盘任务和领取记录保留，可稍后重新点『复制到本地』）")
        self.btn_cancel_copy.clicked.connect(self._cancel_copy)
        self.btn_cancel_copy.setVisible(False)
        copy_row.addWidget(self.btn_cancel_copy)
        lay.addLayout(copy_row)
        self.claim_lbl = QLabel("")
        self.claim_lbl.setObjectName("muted")
        lay.addWidget(self.claim_lbl)

    # ---------------- 号主标签

    def _preferred_owner(self, owners=None):
        """当前身份优先的号主：号主自己；剪辑师为绑定号主（无绑定则最近领取/交付的号主）；管理员默认全部号主。"""
        owners = list(owners if owners is not None else self._owner_names())
        role, name = self.mw.current.get("role", ""), self.mw.current.get("name", "")
        if role == "admin" and "__ALL__" in owners:
            return "__ALL__"
        if role == "owner" and name in owners:
            return name
        if role == "editor" and name:
            for o in self.mw.store.editor_owners(name):
                if o in owners:
                    return o
            for it in self.items_all:
                if it.get("claimed_by") == name and it.get("owner") in owners:
                    return it.get("owner")
        return ""

    def _default_owner(self, owners=None):
        owners = list(owners if owners is not None else self._owner_names())
        pref = self._preferred_owner(owners)
        if pref:
            return pref
        return owners[0] if owners else ""

    def _owner_names(self):
        if self.owners:
            return list(self.owners)
        accts = self.mw.store.load_accounts()
        owners = [o.get("name") for o in accts.get("owners", []) if o.get("name")]
        for it in self.items_all:
            if it.get("owner") and it["owner"] not in owners:
                owners.append(it["owner"])
        return owners

    def _active_owner(self):
        i = self.owner_tabs.currentIndex()
        if i < 0:
            return ""
        return self.owner_tabs.tabData(i) or ""

    def _rebuild_owner_tabs(self):
        accts = self.mw.store.load_accounts()
        owners = [o.get("name") for o in accts.get("owners", []) if o.get("name")]
        for it in self.items_all:
            if it.get("owner") and it["owner"] not in owners:
                owners.append(it["owner"])
        if self.mw.current.get("role") == "admin":
            owners = ["__ALL__"] + owners
        pref = self._preferred_owner(owners)
        if pref in owners:
            # 自己的号主置顶显示；其余号主仍排在后面可切换
            owners = [pref] + [o for o in owners if o != pref]
        self.owners = owners
        cur = self._active_owner()
        target = cur if cur in owners else self._default_owner(owners)
        self.owner_tabs.blockSignals(True)
        while self.owner_tabs.count():
            self.owner_tabs.removeTab(0)
        for o in owners:
            if o == "__ALL__":
                mine = list(self.items_all)
                u = sum(1 for it in mine if not it["claimed_by"])
                idx = self.owner_tabs.addTab(f"全部号主（待领 {u}）")
                self.owner_tabs.setTabData(idx, o)
                self.owner_tabs.setTabToolTip(idx, f"全部号主：共 {len(mine)} 个任务包，待领取 {u} 个；管理员可管理全部号主任务")
                continue
            mine = [it for it in self.items_all if it["owner"] == o]
            u = sum(1 for it in mine if not it["claimed_by"])
            idx = self.owner_tabs.addTab(f"{o}（待领 {u}）")
            self.owner_tabs.setTabData(idx, o)
            self.owner_tabs.setTabToolTip(idx, f"{o}：共 {len(mine)} 个任务包，待领取 {u} 个；点击切换查看/领取")
        if owners:
            self.owner_tabs.setCurrentIndex(owners.index(target))
        self.owner_tabs.blockSignals(False)
        self.owner_tabs.setVisible(bool(owners))

    def _on_owner_tab_changed(self, *_):
        self.selected_keys.clear()
        self._update_status()
        self._fill()

    def _selected_date(self):
        qd = self.date_edit.date()
        return date(qd.year(), qd.month(), qd.day())

    def _view_label(self):
        if self.chk_week.isChecked():
            return "近 3 天"
        d = self._selected_date()
        return f"{d.month}月{d.day}日"

    def _update_sub(self):
        if self.chk_week.isChecked():
            self.sub.setText(i18n.tr("近 3 天未领任务（按号主分标签，可切换其他号主领取）"))
        else:
            self.sub.setText(
                f"查看 {self._view_label()} 的任务（按号主分标签，可切换其他号主领取）；"
                "点『领取』＝ 改名为（剪辑师）并复制到你的本地目录"
            )

    def _on_date_changed(self, *_):
        if self._suppress_refresh:
            return
        if self.chk_week.isChecked():
            self.chk_week.blockSignals(True)
            self.chk_week.setChecked(False)
            self.chk_week.blockSignals(False)
        self._update_sub()
        self.selected_keys.clear()
        self._fill()
        self.refresh()

    def _set_view_date(self, d):
        self._suppress_refresh = True
        self.chk_week.blockSignals(True)
        self.chk_week.setChecked(False)
        self.chk_week.blockSignals(False)
        self.date_edit.setDate(QDate(d.year, d.month, d.day))
        self._suppress_refresh = False
        self._update_sub()
        self.selected_keys.clear()
        self._fill()
        self.refresh()

    def _update_status(self):
        owner = self._active_owner()
        mine = list(self.items_all) if owner == "__ALL__" else [it for it in self.items_all if it["owner"] == owner]
        unclaimed = sum(1 for it in mine if not it["claimed_by"])
        t = self.last_refresh.strftime("%H:%M:%S") if self.last_refresh else "—"
        _olab = "全部号主" if owner == "__ALL__" else (owner or "未选号主")
        txt = (f"上次刷新 {t} · 查看 {self._view_label()} · {_olab}："
               f"{len(mine)} 个任务包，待领取 {unclaimed} 个")
        if len(self.owners) > 1:
            all_u = sum(1 for it in self.items_all if not it["claimed_by"])
            txt += f" ｜ 全部号主共 {len(self.items_all)} 个，待领取 {all_u} 个"
        self.status_lbl.setText(txt)

    def _on_week_toggle(self, checked):
        self._update_sub()
        self.selected_keys.clear()
        self.refresh()

    def _tick(self):
        now = datetime.now()
        mins = int(self.mw.cfg.get("refresh_minutes", 60))
        rest = int((self.next_refresh - now).total_seconds() // 60) + 1
        self.auto_lbl.setText(f"每 {mins} 分钟自动刷新 · 约 {max(rest, 1)} 分钟后")

    def refresh(self):
        if self.worker is not None and self.worker.isRunning():
            self._pending_refresh = True
            return
        self._pending_refresh = False
        # 任务大厅刷新/领取/移动/改名后，交付页的客户群缓存作废（下次进入时重新识别当日领取）
        try:
            self.mw._invalidate_deliver_cache()
        except Exception:
            pass
        self.next_refresh = datetime.now() + self._refresh_span
        self.btn_refresh.setEnabled(False)
        self.status_lbl.setText("正在扫描共享盘…")
        week = self.chk_week.isChecked()
        days_back = 6 if week else 0
        target = None if week else self._selected_date()
        cfg, store = self.mw.cfg, self.mw.store
        if week:
            self.worker = FnWorker(lambda prog, msg: library.scan_tasks(
                store, cfg, days_back=days_back, progress_cb=lambda i, s: msg(s)))
        else:
            self.worker = FnWorker(lambda prog, msg: library.scan_tasks(
                store, cfg, dates=[target], progress_cb=lambda i, s: msg(s)))
        self.worker.message.connect(lambda s: self.status_lbl.setText(str(s)))
        self.worker.ok.connect(self._on_scanned)
        self.worker.fail.connect(self._on_scan_fail)
        self.worker.start()

    def _on_scan_fail(self, err):
        self.btn_refresh.setEnabled(True)
        self.status_lbl.setText("扫描失败")
        Toast.warn(self, "扫描共享盘失败", err)
        if self._pending_refresh:
            self._pending_refresh = False
            self.refresh()

    def _on_scanned(self, items):
        self.btn_refresh.setEnabled(True)
        self.items_all = list(items or [])
        if not getattr(self, "_boot_scan_logged", False):
            self._boot_scan_logged = True
            try:
                import crashlog as _cl
                _t0 = float(getattr(self, "_created_ts", 0.0) or 0.0)
                if _t0 > 0:
                    _cl.log_error(appcfg.data_dir(), "perf.task_scan",
                                  f"elapsed_ms={int((time.time() - _t0) * 1000)} items={len(self.items_all)}")
            except Exception:
                pass
        # 一次性读入全部领取记录：既附带个人标签（进度 / 制作顺序 / 备注），也缓存本地目录信息，
        # 避免填充表格时每行再去共享盘读文件（之前多行刷新会明显卡顿）
        try:
            _claims = {}
            _by_name = {}
            for _c in self.mw.store.load_claims():
                if not isinstance(_c, dict):
                    continue
                if _c.get("taskKey"):
                    _claims[_c["taskKey"]] = _c
                for _k in ("newName", "currentName"):
                    if _c.get(_k):
                        _by_name.setdefault(_c[_k], _c)
                # originalName 兜底只用于未领取/已放弃的记录，避免把同名另一个已领取文件夹的记录错配过来
                if _c.get("originalName") and not (_c.get("claimedBy") and _c.get("status") != "released"):
                    _by_name.setdefault(_c["originalName"], _c)
            for _it in self.items_all:
                _rec = _claims.get(_it.get("task_key"))
                if _rec is None:
                    _rec = _by_name.get(_it.get("name") or "")
                _it["_claim_rec"] = _rec
                _it["_claim_loaded"] = True
                _tg = (_rec or {}).get("personalTag")
                _it["personal_tag"] = _tg if isinstance(_tg, dict) else None
        except Exception:
            for _it in self.items_all:
                _it.setdefault("personal_tag", None)
        self.last_refresh = datetime.now()
        self.selected_keys.clear()
        self._rebuild_owner_tabs()
        self._update_status()
        self._tick()
        self._fill()
        if self._pending_refresh:
            self._pending_refresh = False
            self.refresh()

    def _can_manage_here(self):
        role = self.mw.current.get("role", "")
        actor = self.mw.current.get("name", "")
        owner = self._active_owner()
        if role == "admin":
            return bool(owner)
        return role == "owner" and bool(owner) and actor == owner

    def _open_recycle(self):
        """回收站：查看已删除的任务包（打开位置 / 恢复）；保留天数与设置『自动清理』一致。"""
        try:
            dlg = TaskRecycleDialog(self, self)
            dlg.exec()
            if getattr(dlg, "restored", False):
                try:
                    self.refresh()
                except Exception:
                    pass
        except Exception as e:
            Toast.warn(self, "回收站", str(e))

    def _selected_items(self):
        if not self.selected_keys:
            return []
        return [it for it in self.items if it.get("task_key") in self.selected_keys]

    def _sync_header_check(self):
        hi = self.table.horizontalHeaderItem(0)
        if hi is None:
            return
        t = self.table
        total = 0
        checked = 0
        for r in range(t.rowCount()):
            ci = t.item(r, 0)
            if ci is None or not ci.data(Qt.ItemDataRole.UserRole):
                continue
            total += 1
            if ci.checkState() == Qt.CheckState.Checked:
                checked += 1
        if total == 0 or checked == 0:
            st = Qt.CheckState.Unchecked
        elif checked >= total:
            st = Qt.CheckState.Checked
        else:
            st = Qt.CheckState.PartiallyChecked
        t.blockSignals(True)
        hi.setCheckState(st)
        t.blockSignals(False)

    def _update_batch_bar(self):
        manage = self._can_manage_here()
        # 批量操作栏始终显示（搜索框所有身份都能用）；已选计数与批量按钮仅号主本人可见
        try:
            self.batch_bar.setVisible(True)
            self.batch_lbl.setVisible(manage)
            for b in self.batch_btns:
                b.setVisible(manage)
        except Exception:
            pass
        if manage:
            n = len(self._selected_items())
            self.batch_lbl.setText(f"已选 {n} 项")
            for b in self.batch_btns:
                b.setEnabled(n > 0)

    def _on_item_changed(self, item):
        if self._filling or item is None or item.column() != 0:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if not key:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self.selected_keys.add(key)
        else:
            self.selected_keys.discard(key)
        self._sync_header_check()
        self._update_batch_bar()

    def _on_header_clicked(self, col):
        if col != 0 or not self._can_manage_here():
            return
        visible = [it for it in self.items if it.get("task_key")]
        if not visible:
            return
        all_sel = all(it["task_key"] in self.selected_keys for it in visible)
        self._set_all_checked(not all_sel)

    def _set_all_checked(self, checked):
        if not self._can_manage_here():
            return
        self._filling = True
        self.table.blockSignals(True)
        try:
            for r in range(self.table.rowCount()):
                ci = self.table.item(r, 0)
                if ci is None or not ci.data(Qt.ItemDataRole.UserRole):
                    continue
                key = ci.data(Qt.ItemDataRole.UserRole)
                ci.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                if checked:
                    self.selected_keys.add(key)
                else:
                    self.selected_keys.discard(key)
        finally:
            self.table.blockSignals(False)
            self._filling = False
        self._sync_header_check()
        self._update_batch_bar()

    @staticmethod
    def _search_haystack(it):
        """搜索用文本：客户群 / 任务名 / 状态备注 / 领取人 / 号主 / 路径 / 我的个人标签。"""
        tg = it.get("personal_tag") if isinstance(it.get("personal_tag"), dict) else None
        parts = [
            it.get("name") or "", it.get("base_name") or "",
            it.get("group_name") or "", it.get("group_key") or "",
            it.get("status_tag") or "", it.get("claimed_by") or "",
            it.get("owner") or "", it.get("date_label") or "",
            it.get("tier_hint") or "", it.get("path") or "",
            it.get("task_key") or "",
        ]
        if tg:
            parts.append(_tag_text(tg))
            parts.append(str(tg.get("order") or ""))
            parts.append(str(tg.get("note") or ""))
        return "\n".join(str(x) for x in parts).lower()

    def _on_search_changed(self, *_):
        try:
            self._search_timer.start()
        except Exception:
            self._apply_filter_now()

    def _apply_filter_now(self):
        try:
            self._search_timer.stop()
        except Exception:
            pass
        kw = (self.search_edit.text() or "").strip()
        if kw == self._search_kw:
            return
        self._search_kw = kw
        self._fill()

    def eventFilter(self, obj, ev):
        """搜索框按 Esc 清空关键词。"""
        try:
            if obj is getattr(self, "search_edit", None) and ev.type() == QEvent.Type.KeyPress:
                if ev.key() == Qt.Key.Key_Escape and self.search_edit.text():
                    self.search_edit.clear()
                    self._apply_filter_now()
                    return True
        except Exception:
            pass
        return super().eventFilter(obj, ev)

    def _fill_fingerprint(self, items, role, actor, owner, can_manage, tokens, total_n, filtered_n=None):
        """任务大厅表格展示快照：相同则不重建整表（保留滚动位置/选中态，减少定时刷新卡顿）。"""
        parts = []
        for it in items:
            tg = it.get("personal_tag") if isinstance(it.get("personal_tag"), dict) else None
            tg_key = tuple(sorted((str(k), str(v)) for k, v in tg.items())) if tg else ()
            local_ok = bool(self._local_path_for(it)) if it.get("claimed_by") == actor else False
            parts.append((
                it.get("task_key"), it.get("name"), it.get("date_label"), it.get("owner"),
                it.get("claimed_by"), it.get("status_tag"), bool(it.get("urgent")),
                bool(it.get("is_lnk")), bool(it.get("real_exists")), bool(it.get("is_repurchase")),
                tg_key, local_ok,
            ))
        if filtered_n is None:
            filtered_n = len(parts)
        return (role, actor, owner, can_manage, tuple(tokens), total_n, filtered_n, tuple(parts))

    def _fix_check_col(self, can_manage):
        """剪辑端隐藏勾选列（列0）时重新隐藏一次刷新表头偏移，修复自定义列宽下左侧残留空白列。"""
        t = self.table
        try:
            if can_manage:
                if t.isColumnHidden(0):
                    t.setColumnHidden(0, False)
                return
            if not t.isColumnHidden(0):
                t.setColumnHidden(0, True)
                return
            if t.columnViewportPosition(1) != 0:
                was = t.updatesEnabled()
                t.setUpdatesEnabled(False)
                try:
                    t.setColumnHidden(0, False)
                    t.setColumnHidden(0, True)
                finally:
                    t.setUpdatesEnabled(was)
        except Exception:
            pass

    def _fill(self):
        role = self.mw.current.get("role", "")
        actor = self.mw.current.get("name", "")
        owner = self._active_owner()
        can_manage = self._can_manage_here()
        items = list(self.items_all) if owner == "__ALL__" else [it for it in self.items_all if it["owner"] == owner]
        # 搜索框：只在当前号主的任务里过滤（空格分隔多个关键词，需同时命中）
        total_n = len(items)
        kw = (self._search_kw or "").strip().lower()
        tokens = [t for t in kw.split() if t]
        if tokens:
            items = [it for it in items if all(t in self._search_haystack(it) for t in tokens)]
        try:
            self.search_lbl.setText(f"筛选出 {len(items)} / {total_n} 条" if tokens else "")
            self.search_lbl.setVisible(bool(tokens))
        except Exception:
            pass
        # 加急任务置顶（同类保持原顺序）；未加急任务顺延在后
        items.sort(key=lambda it: 0 if it.get("urgent") else 1)
        self.items = items
        # 视图上下文（号主 / 查看日期 / 搜索词）变化时重置为第一页，避免换视图后残留上一视图的展开页数
        ctx = (owner, self._view_label(), getattr(self, "_search_kw", ""))
        if ctx != self._hall_ctx:
            self._hall_ctx = ctx
            self._hall_limit = HALL_PAGE_SIZE
        filtered_n = len(items)
        try:
            _lim = max(1, int(self._hall_limit or HALL_PAGE_SIZE))
        except Exception:
            _lim = HALL_PAGE_SIZE
        shown = items[:_lim]
        fp = self._fill_fingerprint(shown, role, actor, owner, can_manage, tokens, total_n, filtered_n)
        if fp == self._fill_fp:
            # 数据与筛选完全没变（如定时刷新/重复点击刷新）：不重建表格，避免闪烁和滚动位置丢失
            self._sync_header_check()
            self._update_batch_bar()
            self._update_more_bar(filtered_n, len(shown))
            return
        self._fill_fp = fp
        t = self.table
        self._filling = True
        t.blockSignals(True)
        t.setUpdatesEnabled(False)
        max_op_w = 140
        try:
            t.clearSpans()
            t.setColumnHidden(0, not can_manage)
            if not can_manage:
                self.selected_keys.clear()
            if not items:
                t.setRowCount(0)
                t.setRowCount(1)
                _oshow = "全部号主" if owner == "__ALL__" else (owner or "—")
                if tokens:
                    msg = (f"没有匹配「{self._search_kw}」的任务：只在当前号主「{_oshow}」的 {total_n} 个任务里搜索。\n"
                           "换个关键词，或按 Esc / 点搜索框右侧 × 清空搜索显示全部。")
                elif owner:
                    msg = (f"「{_oshow}」在 {self._view_label()} 没有任务目录。"
                           f"可切换上方其他号主标签，或修改右上角『查看日期』/勾选『近 3 天未领』；"
                           "也可到『设置』点『测试扫描』检查共享盘目录识别情况。")
                else:
                    msg = "共享盘当前没有可扫描的任务目录（确认共享盘根目录配置，或在『设置』中初始化）"
                t.setItem(0, 1, mk_item(msg, color=C_GRAY))
                t.setSpan(0, 0, 1, 6)
            else:
                t.setRowCount(len(shown))
                urg_bg = QColor("#fff4e6")
                for r, it in enumerate(shown):
                    urgent = bool(it.get("urgent"))
                    # 0) 勾选列（仅号主自己的号主标签可见）
                    ci = QTableWidgetItem()
                    ci.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if can_manage:
                        ci.setData(Qt.ItemDataRole.UserRole, it["task_key"])
                        ci.setCheckState(Qt.CheckState.Checked if it["task_key"] in self.selected_keys else Qt.CheckState.Unchecked)
                    t.setItem(r, 0, ci)

                    name = naming.clean_for_display(it["name"])
                    if urgent:
                        name = urgent_display_name(name)
                    tooltip = (f"目录：{it['path']}\n"
                               f"完整客群：{it.get('group_name') or '—'}\n识别归并词：{it['group_key']}"
                               f"{'（复购）' if it['is_repurchase'] else ''}"
                               f"{'（加急，已置顶）' if urgent else ''}\n"
                               f"套餐期：{it['period'] or '未识别'} · 开单日期线索：{it['date_str'] or '无'}\n"
                               f"档位线索：{it['tier_hint'] or '无'}")
                    di = mk_item(it["date_label"], color=(C_URG if urgent else C_GRAY), bold=urgent)
                    t.setItem(r, 1, di)
                    oi = mk_item(it["owner"], bold=True)
                    t.setItem(r, 2, oi)
                    ni = mk_item(name + ("  [快捷方式]" if it["is_lnk"] else "") + ("  [复购]" if it["is_repurchase"] else ""),
                                 color=(C_URG if urgent else None), bold=True)
                    if urgent:
                        f = ni.font()
                        f.setBold(True)
                        try:
                            f.setPointSize(max(int(f.pointSize()) + 1, 10))
                        except Exception:
                            pass
                        ni.setFont(f)
                    ni.setToolTip(tooltip)
                    t.setItem(r, 3, ni)

                    if it["claimed_by"]:
                        st_text, st_color = f"已领 · {it['claimed_by']}", C_GRAY
                        if it["claimed_by"] == actor:
                            st_text, st_color = "我已领取", C_GREEN
                    elif urgent:
                        st_text = "加急待领取"
                        if it["status_tag"] and it["status_tag"] != "加急":
                            st_text = f"加急可领取（备注：{it['status_tag']}）"
                        st_color = C_URG
                    elif it["status_tag"]:
                        st_text, st_color = f"可领取（备注：{it['status_tag']}）", C_ORANGE
                    else:
                        st_text, st_color = "待领取", C_BLUE
                    _my_tag = it.get("personal_tag") if it.get("claimed_by") == actor else None
                    _my_tag_txt = _tag_text(_my_tag) if _my_tag else ""
                    if _my_tag_txt:
                        st_text = f"{st_text} · {_my_tag_txt}"
                    if not it["real_exists"]:
                        st_text += " · 目标缺失"
                        st_color = C_RED
                    si = mk_item(i18n.tr(st_text), color=st_color, bold=urgent or bool(_my_tag_txt))
                    if _my_tag_txt:
                        si.setToolTip(
                            f"我的个人标签：{_my_tag_txt}\n"
                            + (f"备注：{_my_tag.get('note') or ''}\n" if (_my_tag or {}).get("note") else "")
                            + "点操作列『标签』可修改 / 清除（只给自己看，不改任务名）")
                    if urgent:
                        for _x in (ci, di, oi, ni, si):
                            _x.setBackground(urg_bg)
                    if it["is_lnk"] and not it["real_exists"]:
                        si.setToolTip("这是快捷方式(.lnk)，但解析不到它指向的素材目录（目标被删除/改名，或快捷方式本身损坏）。\n号主可在操作列点『修复快捷方式』重新指定目标。")
                    t.setItem(r, 4, si)

                    w = self._op_widget(it, role, actor, owner)
                    try:
                        hw = getattr(w, "_op_hint", None)
                        if hw is None:
                            hw = w.sizeHint().width()
                        max_op_w = max(max_op_w, hw)
                    except Exception:
                        pass
                    t.setCellWidget(r, 5, w)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
            self._filling = False
        try:
            qt_i18n.translate_tree(t)
        except Exception:
            pass
        if not items:
            self._sync_header_check()
            self._update_batch_bar()
            self._update_more_bar(0, 0)
            return
        self._last_op_w = max_op_w
        if not self.cols.apply():
            with self.cols.auto():
                self._auto_layout()
        self._fix_check_col(can_manage)
        self._stretch_last_col()
        self._sync_header_check()
        self._update_batch_bar()
        self._update_more_bar(filtered_n, len(shown))

    def _stretch_last_col(self):
        """列总宽小于表格可用宽度时，把余量补到最后可见列（操作列），右侧不留空白。"""
        t = self.table
        try:
            hdr = t.horizontalHeader()
            cols = [c for c in range(t.columnCount()) if not t.isColumnHidden(c)]
            if not cols:
                return
            total = sum(hdr.sectionSize(c) for c in cols)
            extra = int(t.viewport().width()) - total - 2
            if extra > 2:
                last = cols[-1]
                with self.cols.auto():
                    t.setColumnWidth(last, hdr.sectionSize(last) + extra)
        except Exception:
            pass

    def _auto_layout(self):
        """未自定义列宽时的默认自动列宽（保留原来的内容自适配：客户群列吃掉剩余宽度）。"""
        t = self.table
        finish_cols(t, 420)
        t.setColumnWidth(0, 38)
        want3 = int(t.columnWidth(3))
        w3 = max(320, min(want3, 560))
        try:
            others = 38 + int(t.columnWidth(1)) + int(t.columnWidth(2)) + int(t.columnWidth(4)) + int(t.columnWidth(5))
            avail = int(t.viewport().width()) - others - 2
            if avail > w3:
                w3 = min(max(w3, avail), 760)
        except Exception:
            pass
        t.setColumnWidth(3, w3)
        t.setColumnWidth(4, max(130, min(t.columnWidth(4), 220)))
        t.setColumnWidth(5, min(max(self._last_op_w + 18, 120), 760))

    # ---------------- 批量操作（仅号主自己的号主标签）

    def _finish_batch(self, title, detail, ok_count, errs, skip_count=0, refresh=True):
        self.selected_keys.clear()
        if refresh:
            self.refresh()
        else:
            self._local_rebuild()
        lines = [f"{title}：成功 {ok_count} 个" + (f"，跳过/失败 {len(errs)} 个" if errs else "")]
        if detail:
            lines.insert(0, detail)
        if skip_count:
            lines.append(f"（未改动 {skip_count} 个未计入）")
        if errs:
            lines.append("")
            lines += [f"· {e}" for e in errs[:15]]
            if len(errs) > 15:
                lines.append(f"… 其余 {len(errs) - 15} 项略")
            Toast.warn(self, title + "完成（部分跳过）", "\n".join(lines))
        else:
            Toast.info(self, title + "完成", "\n".join(lines))

    def _batch_move(self):
        items = self._selected_items()
        if not items:
            Toast.warn(self, "还没有勾选任务", "请先在列表最左侧勾选要移动的任务。")
            return
        menu = QMenu(self)
        today = date.today()
        for lab, delta in (("移到今天", 0), ("移到明天", 1), ("移到后天", 2)):
            target = today + timedelta(days=delta)
            act = menu.addAction(f"{lab}（{target.month}月{target.day}日）")
            act.triggered.connect(lambda _=False, d=target: self._do_batch_move(list(items), d))
        menu.addSeparator()
        act = menu.addAction("移到指定日期…")
        act.triggered.connect(lambda: self._do_batch_move_custom(list(items)))
        menu.exec(self.btn_batch_move.mapToGlobal(self.btn_batch_move.rect().bottomLeft()))

    def _do_batch_move(self, items, target):
        if not items:
            return
        ret = QMessageBox.question(
            self, "批量移动",
            f"确认把勾选的 {len(items)} 个任务移到 {target.month}月{target.day}日？\n\n"
            "目标日期目录不存在会自动创建（跨月自动建月份目录）；\n"
            "已提交未结清单（待确认/已锁定）或目标日期已有同名任务会跳过，结束后汇总。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        actor = self.mw.current.get("name", "")
        ok = 0
        errs = []
        for it in items:
            try:
                res = library.move_task(self.mw.store, it, target, actor)
                ok += 1
                self._patch_after(it, "move", res, rebuild=False)
            except Exception as e:
                errs.append(f"{it['name']}：{e}")
        self._finish_batch("批量移动", f"目标日期：{target.month}月{target.day}日（{target.isoformat()}）", ok, errs,
                           refresh=False)

    def _do_batch_move_custom(self, items):
        default_txt = self._selected_date().isoformat()
        txt, ok = QInputDialog.getText(self, "批量移动到指定日期",
                                       "目标日期（格式 YYYY-MM-DD，例如 2026-12-25）：", text=default_txt)
        if not ok:
            return
        try:
            dt = datetime.strptime((txt or "").strip(), "%Y-%m-%d").date()
        except Exception:
            Toast.warn(self, "日期格式不对", "请输入 YYYY-MM-DD 格式的日期，例如 2026-12-25。")
            return
        self._do_batch_move(items, dt)

    def _batch_rename(self):
        items = self._selected_items()
        if not items:
            Toast.warn(self, "还没有勾选任务", "请先在列表最左侧勾选要重命名的任务。")
            return
        dlg = BatchRenameDialog(self, items)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        actor = self.mw.current.get("name", "")
        ok = 0
        skip = 0
        errs = []
        for it, new_name in dlg.result_changes():
            if new_name == it["name"]:
                skip += 1
                continue
            try:
                res = library.rename_task(self.mw.store, it, new_name, actor)
                ok += 1
                self._patch_after(it, "rename", res, rebuild=False)
            except Exception as e:
                errs.append(f"{it['name']} → {new_name}：{e}")
        self._finish_batch("批量重命名", "", ok, errs, skip_count=skip, refresh=False)

    def _batch_release(self):
        items = self._selected_items()
        if not items:
            Toast.warn(self, "还没有勾选任务", "请先在列表最左侧勾选要放弃的任务。")
            return
        targets = [it for it in items if it.get("claimed_by")]
        no_claim = len(items) - len(targets)
        if not targets:
            Toast.warn(self, "批量放弃", "勾选的任务都还没有人领取，无需放弃。")
            return
        ret = QMessageBox.question(
            self, "批量放弃",
            f"确认放弃勾选的 {len(targets)} 个已领取任务？"
            + (f"\n（另有 {no_claim} 个未领取会自动跳过）" if no_claim else "")
            + "\n\n放弃后：\n"
              "· 共享盘名称恢复为原客群名称，其他人可重新领取\n"
              "· 本地已复制文件保留\n"
              "· 已提交未结清单（待确认/已锁定）的任务会跳过并汇总",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        actor = self.mw.current.get("name", "")
        ok = 0
        errs = []
        for it in targets:
            try:
                admin = it.get("claimed_by") != actor
                res = library.release_task(self.mw.store, it, actor, admin=admin)
                ok += 1
                self._patch_after(it, "release", res, rebuild=False)
            except Exception as e:
                errs.append(f"{it['name']}：{e}")
        if no_claim:
            errs.append(f"未领取跳过 {no_claim} 个")
        self._finish_batch("批量放弃", "", ok, errs, refresh=False)

    def _batch_delete(self):
        items = self._selected_items()
        if not items:
            Toast.warn(self, "还没有勾选任务", "请先在列表最左侧勾选要删除的任务。")
            return
        ret = QMessageBox.question(
            self, "批量删除",
            f"确认删除勾选的 {len(items)} 个任务？\n\n"
            "删除方式：软删除到共享盘 _系统\\_回收站（保留任务目录/快捷方式、领取记录与元数据副本，可手动移回恢复）。\n"
            "原目录中将不再显示；已提交未结清单（待确认/已锁定）的任务会跳过并汇总。\n\n确定删除吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        actor = self.mw.current.get("name", "")
        ok = 0
        errs = []
        for it in items:
            try:
                res = library.delete_task(self.mw.store, it, actor, soft=True)
                ok += 1
                self._patch_after(it, "delete", res, rebuild=False)
            except Exception as e:
                errs.append(f"{it['name']}：{e}")
        self._finish_batch("批量删除", "已移入回收站", ok, errs, refresh=False)

    # ---------------- 操作列按钮

    def _small_btn(self, text, tip=None):
        b = QPushButton(text)
        b.setObjectName("opBtn")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        if tip:
            b.setToolTip(tip)
        return b

    def _make_move_btn(self, it):
        """『移动』菜单按钮（号主端与剪辑师端一致：今天 / 明天 / 后天 / 指定日期）。"""
        mb = self._small_btn("移动", "把任务移动到今天 / 明天 / 后天 / 指定日期（跨月自动建目录）")
        menu = QMenu(mb)
        today = date.today()
        for lab, delta in (("移到今天", 0), ("移到明天", 1), ("移到后天", 2)):
            target = today + timedelta(days=delta)
            act = menu.addAction(f"{lab}（{target.month}月{target.day}日）")
            act.triggered.connect(lambda _=False, x=it, d=target: self._move_task(x, d))
        menu.addSeparator()
        act = menu.addAction("移到指定日期…")
        act.triggered.connect(lambda _=False, x=it: self._move_task_custom(x))
        mb.setMenu(menu)
        return mb

    def _op_widget(self, it, role, actor, owner):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(2, 1, 2, 1)
        h.setSpacing(4)
        claimed = it.get("claimed_by") or ""
        can_manage = ((role == "admin" and bool(owner))
                      or (role == "owner" and actor == owner and it.get("owner") == actor))
        _tg0 = it.get("personal_tag") if isinstance(it.get("personal_tag"), dict) else None
        local_ok = bool(self._local_path_for(it)) if claimed == actor else False
        sig = (can_manage, claimed == actor, bool(claimed), local_ok,
               bool(_tag_text(_tg0)) if _tg0 else False, bool(it.get("urgent")),
               bool(it.get("is_lnk") and not it.get("real_exists")))

        # 1) 领取 / 打开本地 / 复制到本地
        if claimed == actor:
            if local_ok:
                b = self._small_btn("打开本地", "打开已复制到本地的任务目录")
                b.clicked.connect(lambda _=False, x=it: self._open_local(x))
                h.addWidget(b)
            else:
                b = self._small_btn("复制到本地", "号主已指派给你或上次未复制完成：点这里把素材复制到你的本地工作目录")
                b.clicked.connect(lambda _=False, x=it: self._copy_local(x))
                h.addWidget(b)
        elif not claimed:
            if role == "admin":
                b = self._small_btn("未领取")
                b.setEnabled(False)
                b.setToolTip("管理员请在右侧使用『指派』或管理操作")
                h.addWidget(b)
            else:
                b = self._small_btn("领取", "改名为（自己）原名" + ("并复制到本地工作目录" if self.mw.cfg.get("claim_auto_copy", True) else "（当前设置为领取后手动点『复制到本地』）"))
                b.clicked.connect(lambda _=False, x=it: self.claim(x))
                h.addWidget(b)
        else:
            b = self._small_btn("已领")
            b.setEnabled(False)
            b.setToolTip(f"已由「{claimed}」领取")
            h.addWidget(b)

        # 1.5) 打开对应客群路径（所有角色可用：快捷方式打开真实素材目录，否则打开任务目录本身）
        b_grp = self._small_btn("打开客群路径", "在资源管理器里打开该任务对应的客群素材目录")
        b_grp.clicked.connect(lambda _=False, x=it: self._open_group_path(x))
        h.addWidget(b_grp)

        # 2) 放弃（自己领的；或号主对自己名下已被领取/指派的任务）
        if claimed and (claimed == actor or can_manage):
            if can_manage and claimed != actor:
                tip = f"终结「{claimed}」的领取/指派：恢复原客群名称，其他人可重新领取"
            else:
                tip = "放弃该任务：恢复原客群名称，其他人可重新领取；本地已复制的文件保留"
            b = self._small_btn("放弃", tip)
            b.clicked.connect(lambda _=False, x=it, adm=(can_manage and claimed != actor): self._release(x, admin=adm))
            h.addWidget(b)

        # 2.5) 个人标签（仅当前剪辑师/号主自己领取的任务）：进度、制作顺序、备注
        if claimed == actor:
            _tg = it.get("personal_tag") if isinstance(it.get("personal_tag"), dict) else None
            _tg_txt = _tag_text(_tg) if _tg else ""
            b_tag = self._small_btn(
                "标签",
                (f"当前标签：{_tg_txt}\n" if _tg_txt else "")
                + "给自己这条已领取任务打个人标签：进度（未做 / 制作中 / 已完成）、制作顺序、备注；"
                  "只用于自己排期，不改任务名、不影响号主确认")
            if _tg_txt:
                b_tag.setObjectName("opWarn")
            b_tag.clicked.connect(lambda _=False, x=it: self._edit_tag(x))
            h.addWidget(b_tag)

        # 2.6) 移动（剪辑师本人已领取的任务也可移动，和号主端一致）
        if claimed == actor and not can_manage:
            h.addWidget(self._make_move_btn(it))

        # 3) 号主/管理员管理按钮（管理员可管理所有号主任务）
        if can_manage:
            if it.get("urgent"):
                b_urg = self._small_btn("取消加急", "去掉任务名前面的『加急』前缀，恢复正常名称")
            else:
                b_urg = self._small_btn("加急", "在任务名前加『加急』前缀（如 加急12.5示例客户群一个月），剪辑师一眼能看到")
            b_urg.setObjectName("opWarn" if not it.get("urgent") else "opBtn")
            b_urg.clicked.connect(lambda _=False, x=it, u=(not it.get("urgent")): self._set_urgent(x, u))
            h.addWidget(b_urg)

            h.addWidget(self._make_move_btn(it))

            if not claimed:
                h.addWidget(self._build_assign_menu(it))

            b = self._small_btn("重命名", "修改任务目录/快捷方式名称（同步领取记录）")
            b.clicked.connect(lambda _=False, x=it: self._rename_task(x))
            h.addWidget(b)

            if it.get("is_lnk") and not it.get("real_exists"):
                b = self._small_btn("修复快捷方式", "快捷方式目标缺失：重新选择它应指向的素材目录")
                b.setObjectName("opWarn")
                b.clicked.connect(lambda _=False, x=it: self._repair_shortcut(x))
                h.addWidget(b)

            b = self._small_btn("删除", "软删除到共享盘 _系统/_回收站（保留任务与领取记录副本，可手动恢复）")
            b.setObjectName("opDanger")
            b.clicked.connect(lambda _=False, x=it: self._delete_task(x))
            h.addWidget(b)
        h.addStretch(1)
        # 行内按钮组合相同则复用上次 sizeHint（省去每行重新计算布局宽度）
        hint = self._op_hint_cache.get(sig)
        if hint is None:
            try:
                hint = int(w.sizeHint().width())
            except Exception:
                hint = 0
            self._op_hint_cache[sig] = hint
        w._op_hint = hint
        return w

    def _acct_names_local(self):
        try:
            accts = self.mw.store.load_accounts()
            editors = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
            owners = [o.get("name", "") for o in accts.get("owners", []) if o.get("name")]
            return editors, owners
        except Exception:
            return [], []

    def _reload_item_claim(self, it):
        """只重读这一条任务的领取记录（单个小文件），让本地更新后的按钮/本地路径/标签保持准确。"""
        try:
            rec, _p = library._find_claim_record(self.mw.store, it)
        except Exception:
            rec = None
        try:
            if isinstance(rec, dict):
                it["_claim_rec"] = rec
                it["_claim_loaded"] = True
                tg = rec.get("personalTag")
                it["personal_tag"] = tg if isinstance(tg, dict) else None
            else:
                it["_claim_rec"] = None
                it["_claim_loaded"] = True
                it["personal_tag"] = None
        except Exception:
            pass

    def _reanalyze_item(self, it, new_name, new_path=None):
        """按共享盘上的新名字重算这一条的展示字段（等价于 scan_tasks 对单条任务的解析）。"""
        editors, owners = self._acct_names_local()
        try:
            info = naming.analyze(new_name, editors=editors, owners=owners)
        except Exception:
            info = {}
        it["name"] = new_name
        if new_path is not None:
            it["path"] = str(new_path)
        if info:
            it["base_name"] = info.get("base_name") or new_name
            it["bracket"] = info.get("bracket", "")
            it["bracket_kind"] = info.get("bracket_kind", "")
            it["claimed_by"] = info.get("claimer", "") if info.get("bracket_kind") in ("editor", "owner") else ""
            it["status_tag"] = info.get("status_tag", "")
            it["urgent"] = bool(info.get("urgent"))
            it["group_name"] = info.get("group_name", "") or it.get("group_name", "")
            it["is_repurchase"] = bool(info.get("is_repurchase"))
            it["date_str"] = info.get("date_str", "")
            it["period"] = info.get("period", "")
            it["tier_hint"] = info.get("tier_hint", "")
            it["analysis"] = info
            try:
                gk = library._resolve_group_for_info(self.mw.store, it.get("owner", ""), info, None)
                if gk:
                    it["group_key"] = gk
            except Exception:
                pass
            try:
                _old_key = it.get("task_key") or ""
                _new_base = library.task_key(it.get("owner", ""), it.get("date_dir", ""),
                                             info.get("base_name") or new_name)
                # v2.0.2：重名重复文件夹的 task_key 带 ~后缀，重算时保留后缀（避免与同名文件夹撞键）
                it["task_key"] = library.key_carry_dup(_old_key, _new_base)
            except Exception:
                pass

    def _in_current_view(self, it):
        """本地更新后判断该任务是否仍属于当前视图（单日 / 近 3 天）。"""
        try:
            if self.chk_week.isChecked():
                d0 = date.fromisoformat(str(it.get("date") or ""))
                today = date.today()
                return (today - timedelta(days=2)) <= d0 <= today
            return str(it.get("date") or "") == self._selected_date().isoformat()
        except Exception:
            return True

    def _local_rebuild(self):
        """本地数据变了之后：刷新号主标签、状态行与表格（不访问共享盘扫描）。"""
        try:
            self._rebuild_owner_tabs()
        except Exception:
            pass
        try:
            self._update_status()
        except Exception:
            pass
        try:
            self._fill()
        except Exception:
            pass

    def _patch_after(self, it, kind, res=None, rebuild=True):
        """任务大厅写操作完成后：本地更新该条目 → 就地刷新（不整页重扫共享盘）。

        kind: urgent / rename / release / assign / move / delete / repair / claim / copy
        """
        res = res or {}
        try:
            if kind == "delete":
                self.items_all = [x for x in self.items_all if x is not it]
                self.selected_keys.discard(it.get("task_key"))
            elif kind == "move":
                new_path = res.get("new_path")
                if res.get("date"):
                    it["date"] = res.get("date")
                if res.get("date_dir"):
                    it["date_dir"] = res.get("date_dir")
                try:
                    _dt = date.fromisoformat(str(res.get("date")))
                    it["date_label"] = f"{_dt.month}月{_dt.day}日"
                except Exception:
                    pass
                if res.get("new_name"):
                    self._reanalyze_item(it, res.get("new_name"), new_path)
                elif new_path is not None:
                    it["path"] = str(new_path)
                if res.get("taskKey"):
                    it["task_key"] = res.get("taskKey")
                if not self._in_current_view(it):
                    self.items_all = [x for x in self.items_all if x is not it]
                self._reload_item_claim(it)
            elif kind == "repair":
                it["real_exists"] = True
                if res.get("target"):
                    it["real_path"] = str(res.get("target"))
            elif kind in ("claim", "copy"):
                nm = res.get("new_name") or it.get("name") or ""
                if nm and nm != it.get("name"):
                    try:
                        _np = str(Path(it["path"]).with_name(nm))
                    except Exception:
                        _np = it.get("path")
                    self._reanalyze_item(it, nm, _np)
                if res.get("taskKey"):
                    it["task_key"] = res.get("taskKey")
                if res.get("local_path") and res.get("copied"):
                    it["local_path"] = str(res.get("local_path"))
                self._reload_item_claim(it)
            else:  # urgent / rename / release / assign
                new_name = res.get("new_name")
                new_path = res.get("path")
                if new_name:
                    self._reanalyze_item(it, new_name, new_path)
                if kind == "assign" and res.get("editor"):
                    it["claimed_by"] = res.get("editor")
                if kind == "release":
                    it["claimed_by"] = ""
                if res.get("taskKey"):
                    it["task_key"] = res.get("taskKey")
                self._reload_item_claim(it)
            self.selected_keys = {k for k in self.selected_keys
                                  if any(x.get("task_key") == k for x in self.items_all)}
        except Exception:
            # 本地更新若意外失败：退回后台刷新兜底
            try:
                QTimer.singleShot(0, self.refresh)
            except Exception:
                pass
            return
        if rebuild:
            self._local_rebuild()

    def _show_more(self):
        """任务大厅：追加渲染下一页行。"""
        try:
            _cur = max(1, int(self._hall_limit or HALL_PAGE_SIZE))
        except Exception:
            _cur = HALL_PAGE_SIZE
        self._hall_limit = _cur + HALL_PAGE_SIZE
        self._fill()

    def _update_more_bar(self, filtered_n, shown_n):
        try:
            if filtered_n > shown_n:
                self.more_lbl.setText(
                    f"已显示 {shown_n} / {filtered_n} 条（为避免卡顿分批加载，点右侧继续显示）")
                self.more_bar.setVisible(True)
            else:
                self.more_bar.setVisible(False)
        except Exception:
            pass

    def _assign_groups(self):
        """『指派』菜单候选（v2.0.1）：按号主分组，每组 = 该号主 + 该号主名下的剪辑师。

        返回 [(分组标题, [(姓名, 角色标签)])]；排除操作人自己（自己直接点『领取』即可）；
        绑定多个号主的剪辑师在每个绑定的号主组里都会列出；未绑定号主的剪辑师归入
        「未绑定号主」组；没有任何候选返回 []。
        """
        store = self.mw.store
        try:
            owners = [x for x in store.owner_names() if x]
            eds = [x for x in store.editor_names() if x]
        except Exception:
            owners, eds = [], []
        actor = (self.mw.current.get("name") or "").strip()
        if actor in owners:
            # 操作人自己的号主分组排最前（该号主名下剪辑师优先展示在此组）
            owners = [actor] + [o for o in owners if o != actor]
        groups = []
        placed = set()          # 已归入某号主组的剪辑师
        for ow in owners:
            items = []
            if ow != actor:
                items.append((ow, "号主/剪辑师" if ow in eds else "号主"))
            for ed in eds:
                if ed == actor or ed == ow or ed in placed:
                    continue
                try:
                    bound = [str(x).strip() for x in (store.editor_owners(ed) or [])]
                except Exception:
                    bound = []
                if ow in bound:
                    items.append((ed, "剪辑师"))
                    placed.add(ed)
            if items:
                groups.append((f"号主：{ow}", items))
        rest = [(ed, "剪辑师") for ed in eds if ed != actor and ed not in placed]
        if rest:
            groups.append(("未绑定号主", rest))
        return groups

    def _build_assign_menu(self, it):
        """行内『指派』下拉菜单按钮：按号主分组列出号主与其名下剪辑师，均可被指派。"""
        ab = self._small_btn("指派", "指派剪辑师或号主领取：改名为（对方）原名并登记领取；不复制到对方本地")
        amenu = QMenu(ab)
        groups = self._assign_groups()
        if not groups:
            a0 = amenu.addAction("（没有可指派的号主或剪辑师，请先到『设置』添加）")
            a0.setEnabled(False)
        else:
            for gi, (title, items) in enumerate(groups):
                if gi > 0:
                    amenu.addSeparator()
                hdr = amenu.addAction(title)
                hdr.setEnabled(False)
                for nm, role in items:
                    act = amenu.addAction(f"指派给：{nm}（{role}）")
                    act.triggered.connect(lambda _=False, x=it, e=nm: self._assign_to(x, e))
        ab.setMenu(amenu)
        return ab

    def _local_path_for(self, it):
        # 优先用扫描时一次性读入的领取记录缓存，避免每行都去共享盘读文件
        try:
            if it.get("_claim_loaded"):
                rec = it.get("_claim_rec")
            else:
                rec, _p = library._find_claim_record(self.mw.store, it)
        except Exception:
            rec = None
        p = (rec or {}).get("localPath") or ""
        if p and Path(p).exists():
            return p
        return ""

    def _ask_copy_mode(self, dest):
        """本地已有同名目录时询问处理方式；返回 overwrite / skip / keepboth / None(取消)。"""
        box = QMessageBox(self)
        box.setWindowTitle("本地已有同名目录")
        box.setText(f"本地已存在：\n{dest}\n\n请选择处理方式：")
        b_over = box.addButton("覆盖", QMessageBox.ButtonRole.AcceptRole)
        b_skip = box.addButton("跳过复制（只领单）", QMessageBox.ButtonRole.ActionRole)
        b_both = box.addButton("另存副本", QMessageBox.ButtonRole.ActionRole)
        b_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked == b_cancel or clicked is None:
            return None
        if clicked == b_over:
            return "overwrite"
        if clicked == b_skip:
            return "skip"
        if clicked == b_both:
            return "keepboth"
        return "overwrite"

    def _begin_cancel_token(self):
        """开始一次领取/复制：创建中断标志并显示『中断复制』按钮。"""
        ev = threading.Event()
        self.claim_cancel = ev
        try:
            self.btn_cancel_copy.setText("中断复制")
            self.btn_cancel_copy.setEnabled(True)
            self.btn_cancel_copy.setVisible(True)
        except RuntimeError:
            pass
        return ev

    def _end_cancel_token(self):
        """领取/复制结束（成功、失败或中断）：隐藏『中断复制』按钮并清掉中断标志。"""
        self.claim_cancel = None
        try:
            self.btn_cancel_copy.setVisible(False)
            self.btn_cancel_copy.setEnabled(True)
            self.btn_cancel_copy.setText("中断复制")
        except RuntimeError:
            pass

    def _cancel_copy(self):
        """用户点『中断复制』：置位中断标志，后台复制在下一个 4MB 块处停止并清理半成品。"""
        ev = self.claim_cancel
        if ev is None or ev.is_set():
            return
        ev.set()
        try:
            self.btn_cancel_copy.setEnabled(False)
            self.btn_cancel_copy.setText("正在中断…")
            self.claim_lbl.setText("正在中断复制，清理未完成的文件…")
        except RuntimeError:
            pass

    def _copy_local(self, it):
        """剪辑师拉取号主指派的任务（或上次未复制完成的任务）到本地工作目录。"""
        if self.claim_worker is not None and self.claim_worker.isRunning():
            Toast.warn(self, "正在处理", "上一个任务还在复制中，请稍候…")
            return
        actor = self.mw.current.get("name", "")
        cfg = self.mw.cfg
        if not str(cfg.get("local_root") or "").strip():
            Toast.warn(self, "还没设置本地工作目录", "请先到『设置』里填写本地工作根目录（例如 E:\\ ），再复制。")
            return
        rec, _p = library._find_claim_record(self.mw.store, it)
        if not isinstance(rec, dict):
            Toast.warn(self, "找不到领取记录", "该任务没有领取记录，请让号主重新指派。")
            return
        if rec.get("claimedBy") != actor:
            Toast.warn(self, "不是指派给你的任务",
                       f"该任务领取人是「{rec.get('claimedBy') or '未知'}」，不能复制到你的本地目录。")
            return
        dest = library.local_dir_for(cfg, rec.get("date") or it["date"],
                                     rec.get("dateDir") or it["date_dir"],
                                     rec.get("newName") or it["name"])
        copy_mode = "overwrite"
        if dest.exists():
            copy_mode = self._ask_copy_mode(dest)
            if not copy_mode:
                return
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.claim_lbl.setText(f"正在复制到本地：{it['base_name']} …（可点右侧『中断复制』停止）")
        cancel_ev = self._begin_cancel_token()
        store = self.mw.store

        def job(progress, msg):
            def cb(done, total, name=""):
                progress((done, total, name))
            return library.fetch_assigned_local(store, cfg, it, actor, copy_mode=copy_mode,
                                                progress_cb=cb, cancel_event=cancel_ev)

        self.claim_worker = FnWorker(job)
        self.claim_worker.progress.connect(self._claim_progress)
        self.claim_worker.ok.connect(lambda res, x=it: self._copy_done(x, res))
        self.claim_worker.fail.connect(self._claim_fail)
        self.claim_worker.start()

    def _copy_done(self, it, res):
        self.progress.setVisible(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.claim_lbl.setText("")
        self._end_cancel_token()
        self._patch_after(it, "copy", res)
        if res.get("cancelled"):
            Toast.info(self, "已中断复制",
                       f"已停止复制：{res.get('new_name') or it.get('name', '')}\n"
                       "本地未完成的文件已清理（释放空间），任务仍保留，稍后可再点『复制到本地』重新拉取。")
            return
        Toast.info(self, "已复制到本地",
                   f"已复制：{res.get('new_name')}\n本地目录：\n{res.get('local_path')}")

    def _release(self, it, admin=False):
        actor = self.mw.current.get("name", "")
        claimed = it.get("claimed_by") or ""
        if admin and claimed and claimed != actor:
            body = (f"确认取消「{claimed}」对该任务的领取/指派？\n\n任务：{it['name']}\n\n")
        else:
            body = (f"确认放弃该任务？\n\n任务：{it['name']}\n当前领取人：{claimed or '无'}\n\n")
        body += ("放弃后：\n"
                 "· 共享盘名称恢复为原客群名称（去掉领取人括号），其他人可重新领取\n"
                 "· 本地已复制的文件不会被删除\n"
                 "· 领取记录保留并标记为已放弃\n\n确定放弃吗？")
        ret = QMessageBox.question(self, "确认放弃任务", body,
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        try:
            res = library.release_task(self.mw.store, it, actor, admin=bool(admin))
            Toast.info(self, "已放弃任务",
                       f"已恢复名称：{res['new_name']}\n其他人现在可以在任务大厅重新领取该任务。")
            self._patch_after(it, "release", res)
        except Exception as e:
            Toast.warn(self, "无法放弃", str(e))

    def _move_task(self, it, target_date):
        actor = self.mw.current.get("name", "")
        try:
            res = library.move_task(self.mw.store, it, target_date, actor)
            Toast.info(self, "移动任务", res.get("message") or "已移动")
            self._patch_after(it, "move", res)
        except Exception as e:
            Toast.warn(self, "移动失败", str(e))

    def _move_task_custom(self, it):
        txt, ok = QInputDialog.getText(self, "移动到指定日期",
                                       "目标日期（格式 YYYY-MM-DD，例如 2026-12-25）：",
                                       text=date.today().isoformat())
        if not ok:
            return
        txt = (txt or "").strip()
        try:
            dt = datetime.strptime(txt, "%Y-%m-%d").date()
        except Exception:
            Toast.warn(self, "日期格式不对", "请输入 YYYY-MM-DD 格式的日期，例如 2026-12-25。")
            return
        self._move_task(it, dt)

    def _rename_task(self, it):
        cur = it["name"]
        extra = "（快捷方式须保留 .lnk 结尾）" if it.get("is_lnk") else ""
        new_name, ok = QInputDialog.getText(self, "重命名任务",
                                            f"当前名称：\n{cur}\n\n请输入新名称{extra}：", text=cur)
        if not ok:
            return
        new_name = (new_name or "").strip()
        if not new_name or new_name == cur:
            return
        actor = self.mw.current.get("name", "")
        try:
            res = library.rename_task(self.mw.store, it, new_name, actor)
            msg = f"新名称：{res['new_name']}"
            if res.get("claim_migrated"):
                msg += "\n（已同步领取记录）"
            if res.get("renamed") and res.get("claimer"):
                msg += f"\n当前识别领取人：{res['claimer']}"
            Toast.info(self, "已重命名", msg)
            self._patch_after(it, "rename", res)
        except Exception as e:
            Toast.warn(self, "重命名失败", str(e))

    def _set_urgent(self, it, urgent=True):
        actor = self.mw.current.get("name", "")
        try:
            res = library.set_urgent(self.mw.store, it, actor, urgent=urgent)
            if res.get("changed"):
                tip = "任务前面已加上『加急』前缀，剪辑师在任务大厅能直接看到。" if urgent else "已去掉任务名前的『加急』前缀。"
                Toast.info(self, "已加急" if urgent else "已取消加急",
                           f"任务名称：{res.get('new_name')}\n{tip}")
            else:
                Toast.info(self, "无需修改", "该任务当前已是" + ("加急" if urgent else "普通") + "状态。")
            self._patch_after(it, "urgent", res)
        except Exception as e:
            Toast.warn(self, "加急失败" if urgent else "取消加急失败", str(e))

    def _delete_task(self, it):
        ret = QMessageBox.question(
            self, "确认删除任务",
            f"确认删除该任务？\n\n任务：{it['name']}\n位置：{it['path']}\n\n"
            "删除方式：软删除到共享盘 _系统\\_回收站（保留任务目录/快捷方式、领取记录与元数据副本，可手动移回恢复）。\n"
            "原目录中将不再显示该任务，其他人也看不到。\n\n确定删除吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        actor = self.mw.current.get("name", "")
        try:
            res = library.delete_task(self.mw.store, it, actor, soft=True)
            Toast.info(self, "已删除（移入回收站）",
                       f"任务：{it['name']}\n回收站位置：\n{res.get('recycled')}\n\n如误删，可在共享盘该位置手动移回原目录。")
            self._patch_after(it, "delete", res)
        except Exception as e:
            Toast.warn(self, "删除失败", str(e))

    def _assign_to(self, it, editor):
        actor = self.mw.current.get("name", "")
        ret = QMessageBox.question(
            self, "确认指派",
            f"确认把任务指派给「{editor}」领取？\n\n任务：{it['name']}\n\n"
            f"将把共享盘名称改为「（{editor}）原名」，并登记为「{editor}」已领取。\n"
            "不会复制文件到对方电脑；对方打开任务大厅点『复制到本地』即可拉取素材。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        try:
            res = library.assign_task(self.mw.store, it, editor, actor)
            Toast.info(self, "已指派",
                       f"已指派给「{editor}」：\n{res['new_name']}\n\n对方打开任务大厅即可看到『复制到本地』按钮。")
            self._patch_after(it, "assign", res)
        except Exception as e:
            Toast.warn(self, "指派失败", str(e))

    def _repair_shortcut(self, it):
        shared = self.mw.store
        start = str(shared.owner_root(it["owner"]))
        d = QFileDialog.getExistingDirectory(self, "选择快捷方式应指向的素材目录", start)
        if not d:
            return
        actor = self.mw.current.get("name", "")
        try:
            res = library.repair_shortcut(shared, it, d, actor)
            Toast.info(self, "已修复快捷方式",
                       f"快捷方式：{res['name']}\n新目标：{res['target']}\n\n目标缺失状态已消除，可正常领取/复制。")
            self._patch_after(it, "repair", res)
        except Exception as e:
            Toast.warn(self, "修复失败", str(e))

    def _open_group_path(self, it):
        """打开该任务对应的客群素材目录：快捷方式任务打开其真实目标目录，普通任务打开任务目录本身。"""
        real = (it.get("real_path") or "").strip()
        if it.get("is_lnk") and real:
            p = Path(real)
        else:
            p = Path(it.get("path") or "")
        if p.is_file():
            p = p.parent
        if not p.exists() or not p.is_dir():
            Toast.warn(self, "目录不存在", f"找不到该任务对应的客群路径：\n{p}\n\n可能已被移动或删除，可点『刷新』后重试。")
            return
        try:
            os.startfile(str(p))
            try:
                self.mw.statusBar().showMessage(f"已打开客群路径：{p}", 6000)
            except Exception:
                pass
        except Exception as e:
            Toast.warn(self, "打开失败", f"打开客群路径失败：{e}\n{p}")

    def _open_local(self, it):
        editor = self.mw.current.get("name", "")
        rec = _read_json(self.mw.store.claim_path(it["task_key"]), None)
        p = (rec or {}).get("localPath") or ""
        if not p or not Path(p).exists():
            new_name = f"（{editor}）{it['base_name']}" + (".lnk" if it["is_lnk"] else "")
            p = str(library.local_dir_for(self.mw.cfg, it["date"], it["date_dir"], new_name))
        if Path(p).exists():
            os.startfile(str(p))
        else:
            Toast.warn(self, "本地目录不存在", f"未找到本地目录：\n{p}\n\n可重新领取或检查本地根目录设置。")

    def _edit_tag(self, it):
        """给自己已领取的任务设置/清除个人标签（进度 + 制作顺序 + 备注）。"""
        actor = self.mw.current.get("name", "")
        if not actor or it.get("claimed_by") != actor:
            Toast.warn(self, "不能设置标签", "只能给当前由你领取的任务打个人标签。")
            return
        cur = it.get("personal_tag") if isinstance(it.get("personal_tag"), dict) else None
        dlg = TaskTagDialog(self, it, cur)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        tag = dlg.result_tag()
        try:
            saved = library.set_task_tag(self.mw.store, it, actor, tag)
        except Exception as e:
            Toast.warn(self, "保存标签失败", str(e))
            return
        it["personal_tag"] = saved if saved else None
        self._fill()
        _txt = _tag_text(saved)
        # 保存/清除后不再弹窗打扰：只在底部状态栏短暂提示（标签变化已在状态列直接可见）
        try:
            if _txt:
                self.mw.statusBar().showMessage(f"标签已保存：{_txt}", 4000)
            else:
                self.mw.statusBar().showMessage("标签已清除", 3000)
        except Exception:
            pass

    def claim(self, it):
        if self.claim_worker is not None and self.claim_worker.isRunning():
            Toast.warn(self, "正在处理", "上一个领取任务还在复制中，请稍候…")
            return
        editor = self.mw.current.get("name", "")
        if not editor:
            return
        cfg = self.mw.cfg
        auto_copy = bool(cfg.get("claim_auto_copy", True))
        if auto_copy and not (cfg.get("local_root") or "").strip():
            Toast.warn(self, "还没设置本地工作目录", "请先到『设置』里填写本地工作根目录（例如 E:\\ ），再领取；\n或在『设置』里取消勾选『领取后自动复制到本地工作目录』改为领取后手动复制。")
            return
        new_name = f"（{editor}）{it['base_name']}" + (".lnk" if it["is_lnk"] else "")
        copy_mode = "overwrite"
        copy_enabled = auto_copy
        if auto_copy:
            dest = library.local_dir_for(cfg, it["date"], it["date_dir"], new_name)
            if dest.exists():
                copy_mode = self._ask_copy_mode(dest)
                if not copy_mode:
                    return
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.claim_lbl.setText(
            f"正在领取：{it['base_name']} …"
            + ("（可点右侧『中断复制』停止复制）" if auto_copy else "（仅改名领单，复制到本地需手动点『复制到本地』）"))
        cancel_ev = self._begin_cancel_token() if auto_copy else None
        if not auto_copy:
            self._end_cancel_token()
        store = self.mw.store

        def job(progress, msg):
            def cb(done, total, name=""):
                progress((done, total, name))
            return library.claim_task(store, cfg, it, editor, copy_mode=copy_mode,
                                      progress_cb=cb, copy_enabled=copy_enabled,
                                      cancel_event=cancel_ev)

        self.claim_worker = FnWorker(job)
        self.claim_worker.progress.connect(self._claim_progress)
        self.claim_worker.ok.connect(lambda res, x=it: self._claim_done(x, res))
        self.claim_worker.fail.connect(self._claim_fail)
        self.claim_worker.start()

    def _claim_progress(self, payload):
        if isinstance(payload, tuple) and len(payload) == 3:
            done, total, name = payload
            if total > 0:
                self.progress.setRange(0, 1000)
                self.progress.setValue(int(done * 1000 / total))
                self.claim_lbl.setText(
                    f"正在复制到本地：{name}（{human_size(done)} / {human_size(total)}）"
                )
            else:
                self.progress.setRange(0, 0)

    def _claim_done(self, it, res):
        self.progress.setVisible(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.claim_lbl.setText("")
        self._end_cancel_token()
        self._patch_after(it, "claim", res)
        if res.get("cancelled"):
            Toast.info(self, "已领取，已中断复制",
                       f"已改名为：{res.get('new_name')}\n复制已中断，本地未完成的文件已清理（释放空间）。\n"
                       "任务已领取成功，可稍后在任务大厅点『复制到本地』重新拉取。")
            return
        if res.get("error"):
            Toast.warn(self, "已领取，但复制本地失败",
                       f"已改名为：{res.get('new_name')}\n但复制到本地失败：\n{res.get('error')}\n\n可到素材盘手动复制，或稍后在任务大厅点『复制到本地』重新拉取。")
            return
        local_path = res.get("local_path") or ""
        if not local_path:
            box = QMessageBox(self)
            box.setWindowTitle("领取成功")
            box.setText(f"已领取：{res.get('new_name')}\n\n当前设置为『领取后手动复制到本地』：\n"
                        "在任务大厅这一行点『复制到本地』即可把素材拉到你的本地工作目录。")
            box.addButton("好的", QMessageBox.ButtonRole.AcceptRole)
            box.exec()
            return
        box = QMessageBox(self)
        box.setWindowTitle("领取成功")
        box.setText(f"已领取：{res.get('new_name')}\n本地目录：\n{local_path}")
        b_open = box.addButton("打开文件夹", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("好的", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == b_open and local_path:
            try:
                os.startfile(local_path)
            except Exception:
                pass

    def _claim_fail(self, err):
        self.progress.setVisible(False)
        self.claim_lbl.setText("")
        self._end_cancel_token()
        Toast.warn(self, "领取失败", err)
        self.refresh()


# ======================================================================
# 反馈 / 返修窗口（号主 → 剪辑师：检测信息 + 备注「时间 · 修改内容」+ 截图）
# ======================================================================

IMG_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")
_TIME_PREFIX_RE = re.compile(r"^\s*(\d{1,2}[:：]\d{2})\s*[-—–·、,，:：]?\s*(.*)$")


def _is_img_file(p) -> bool:
    try:
        return Path(str(p or "")).is_file() and Path(str(p)).suffix.lower() in IMG_EXTS
    except Exception:
        return False


_THUMB_ICON_CACHE = {}


def _thumb_icon(path, w=140, h=100) -> QIcon:
    """把截图生成缩略图图标（等比例缩放，加载失败返回空图标）。

    按 路径 + 尺寸 + 修改时间 + 大小 缓存，切回页面/刷新时不再重复解码大图。
    """
    key = None
    try:
        st = os.stat(str(path))
        key = (str(path), int(w), int(h), st.st_mtime_ns, st.st_size)
        hit = _THUMB_ICON_CACHE.get(key)
        if hit is not None:
            return QIcon(hit)
    except Exception:
        key = None
    try:
        pm = QPixmap(str(path))
        if pm.isNull():
            return QIcon()
        pm = pm.scaled(int(w), int(h), Qt.AspectRatioMode.KeepAspectRatio,
                       Qt.TransformationMode.SmoothTransformation)
        if key is not None:
            try:
                if len(_THUMB_ICON_CACHE) >= 160:
                    _THUMB_ICON_CACHE.clear()
                _THUMB_ICON_CACHE[key] = QPixmap(pm)
            except Exception:
                pass
        return QIcon(pm)
    except Exception:
        return QIcon()


def _style_thumb_list(lw, icon_w=140, icon_h=100):
    """截图附件列表统一样式：图标网格模式（直接显示缩略图，不是一排文件名）。"""
    try:
        lw.setViewMode(QListView.ViewMode.IconMode)
        lw.setResizeMode(QListView.ResizeMode.Adjust)
        lw.setMovement(QListView.Movement.Static)
        lw.setIconSize(QSize(int(icon_w), int(icon_h)))
        lw.setGridSize(QSize(int(icon_w) + 16, int(icon_h) + 34))
        lw.setWordWrap(True)
        lw.setSpacing(4)
        lw.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        lw.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        lw.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    except Exception:
        pass


def _make_thumb_item(path, w=140, h=100):
    """缩略图列表项：显示缩略图 + 文件名，双击查看完整截图。"""
    p = str(path or "")
    nm = Path(p).name
    it = QListWidgetItem(_thumb_icon(p, w, h), nm)
    it.setData(Qt.ItemDataRole.UserRole, p)
    it.setToolTip(f"{nm}\n{p}\n双击缩略图查看完整截图")
    try:
        it.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        it.setSizeHint(QSize(int(w) + 12, int(h) + 28))
    except Exception:
        pass
    return it


def _open_image_path(parent, p):
    """双击缩略图：用系统默认看图工具打开完整截图。"""
    sp = str(p or "")
    if sp and Path(sp).is_file():
        try:
            os.startfile(sp)
            return True
        except Exception as e:
            try:
                Toast.warn(parent, "打开截图失败", str(e))
            except Exception:
                pass
            return False
    try:
        Toast.info(parent, "查看截图", "截图文件不存在（可能已被清理）。")
    except Exception:
        pass
    return False


def _attach_thumbs_to_msgbox(box, images):
    """在 QMessageBox（如剪辑师端退回提醒）里嵌入截图缩略图网格（在按钮上方），双击缩略图看完整截图。"""
    try:
        imgs = [p for p in (images or []) if p and Path(p).is_file()]
        if not imgs:
            return None
        lay = box.layout()
        if lay is None or not hasattr(lay, "addWidget"):
            return None
        lw = QListWidget(box)
        _style_thumb_list(lw, 120, 84)
        lw.setMinimumHeight(120)
        lw.setMaximumHeight(130)
        lw.setMinimumWidth(min(540, 140 * min(len(imgs), 3) + 24))
        for p in imgs[:12]:
            lw.addItem(_make_thumb_item(p, 120, 84))
        lw.itemDoubleClicked.connect(lambda it, b=box: _open_image_path(b, it.data(Qt.ItemDataRole.UserRole)))
        try:
            lw.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        except Exception:
            pass
        ncols = lay.columnCount() if hasattr(lay, "columnCount") else 1
        ncols = max(1, ncols)
        nrows = lay.rowCount() if hasattr(lay, "rowCount") else 0
        # 找到按钮栏所在行，把缩略图插在它上方，按钮栏下移一行（保持“按钮在最底部”）
        btn_row = -1
        btn_box = None
        for r in range(nrows):
            for c in range(ncols):
                it0 = lay.itemAtPosition(r, c) if hasattr(lay, "itemAtPosition") else None
                w0 = it0.widget() if it0 is not None else None
                if w0 is not None and isinstance(w0, QDialogButtonBox):
                    btn_row = r
                    btn_box = w0
                    break
            if btn_row >= 0:
                break
        if btn_row >= 0:
            if btn_box is not None:
                lay.removeWidget(btn_box)
            lay.addWidget(lw, btn_row, 0, 1, ncols)
            if btn_box is not None:
                lay.addWidget(btn_box, btn_row + 1, 0, 1, ncols)
        else:
            lay.addWidget(lw, max(0, nrows), 0, 1, ncols)
        try:
            box._thumb_widget = lw  # 防止被回收
        except Exception:
            pass
        return lw
    except Exception:
        return None


class FeedbackDetailDialog(QDialog):
    """只读查看号主反馈（备注时间·修改内容 + 截图列表，双击打开图片）。"""

    def __init__(self, parent, o):
        super().__init__(parent)
        o = o or {}
        self.setWindowTitle(f"反馈详情 — {o.get('orderId', '')}")
        self.setMinimumWidth(560)
        self.setMinimumHeight(360)
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        kind = "返修" if o.get("returnedKind") == "rework" else "退回"
        head = QLabel(
            f"单号：{o.get('orderId', '')} · 客户群：{order_group_name(o)} · 剪辑师：{o.get('editor', '')}\n"
            f"{o.get('tier', '')} · V{o.get('version', '')} · "
            f"{billing.fmt_duration(float(o.get('durationSec') or 0))} → {billing.fmt_count(o.get('count', 0))} 条 · {kind}"
            f" · {(o.get('returnedAt') or '')[:16].replace('T', ' ')}")
        head.setWordWrap(True)
        lay.addWidget(head)
        notes = o.get("feedbackNotes") or []
        reason = (o.get("returnReason") or "").strip()
        box = QGroupBox("反馈修改点（时间 · 修改内容）")
        bl = QVBoxLayout(box)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        if notes:
            lines = [f"{n.get('time') or '--:--'}  {n.get('text') or ''}".rstrip() for n in notes]
        else:
            lines = [reason] if reason else ["（未填写文字反馈）"]
        txt.setPlainText("\n".join(lines))
        bl.addWidget(txt)
        lay.addWidget(box)
        imgs = [p for p in (o.get("feedbackImages") or []) if p]
        ibox = QGroupBox(f"反馈截图（{len(imgs)} 张，双击缩略图查看完整截图）")
        il = QVBoxLayout(ibox)
        self.img_list = QListWidget()
        _style_thumb_list(self.img_list, 140, 100)
        self.img_list.setMinimumHeight(156)
        for p in imgs:
            self.img_list.addItem(_make_thumb_item(p, 140, 100))
        self.img_list.itemDoubleClicked.connect(self._open_item)
        il.addWidget(self.img_list)
        brow = QHBoxLayout()
        b_open = QPushButton("打开所选截图")
        b_open.setObjectName("ghost")
        b_open.clicked.connect(self._open_selected)
        brow.addWidget(b_open)
        b_all = QPushButton("打开全部截图")
        b_all.setObjectName("ghost")
        b_all.clicked.connect(self._open_all)
        brow.addWidget(b_all)
        brow.addStretch(1)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(self.accept)
        brow.addWidget(b_close)
        il.addLayout(brow)
        if not imgs:
            ibox.setVisible(False)
        lay.addWidget(ibox, 1)

    def _open_item(self, item):
        p = item.data(Qt.ItemDataRole.UserRole) if item else ""
        _open_image_path(self, p)

    def _open_selected(self):
        self._open_item(self.img_list.currentItem())

    def _open_all(self):
        for i in range(self.img_list.count()):
            self._open_item(self.img_list.item(i))


class FeedbackDialog(QDialog):
    """号主反馈 / 返修窗口：自动带上检测信息，备注按「时间 · 修改内容」多条，可插入截图（含检测命中截图）。"""

    def __init__(self, parent, o, *, title="", action_text="发送反馈", status_hint=""):
        super().__init__(parent)
        self.o = o or {}
        self.result_notes = []
        self.result_images = []
        self.result_reason = ""
        self._images = []
        self.setAcceptDrops(True)
        oid = self.o.get("orderId", "")
        self.setWindowTitle(title or f"一键反馈给剪辑师 — {oid}")
        self.setMinimumWidth(700)
        self.setMinimumHeight(620)
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        head = QLabel(
            f"{oid} · 客户群：{order_group_name(self.o)} · 剪辑师：{self.o.get('editor', '')}\n"
            f"{self.o.get('tier', '')} · V{self.o.get('version', '')} · "
            f"{billing.fmt_duration(float(self.o.get('durationSec') or 0))} → {billing.fmt_count(self.o.get('count', 0))} 条"
            + (f" · {status_hint}" if status_hint else ""))
        head.setWordWrap(True)
        head.setStyleSheet("font-weight:600;color:#111827;")
        lay.addWidget(head)

        rv = self.o.get("review") or {}
        hits = rv.get("hits") or []
        hbox = QGroupBox(f"检测到的信息（二维码 / 手机号 / 车牌号 · 命中 {len(hits)} 项，勾选项自动写入反馈）")
        hl = QVBoxLayout(hbox)
        self.hit_list = QListWidget()
        self.hit_list.setMaximumHeight(112)
        for h in hits:
            label = detect.TYPE_LABELS.get(h.get("type"), h.get("type"))
            it = QListWidgetItem(
                f"[{label}] {billing.fmt_duration(h.get('timeSec') or 0)}  {h.get('text', '')}")
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked)
            p = ""
            if h.get("image"):
                p = str(Path(self.o.get("dir") or "") /
                        f"review_v{int(self.o.get('version') or 1):03d}" / h["image"])
                it.setToolTip("检测命中截图：" + p)
            it.setData(Qt.ItemDataRole.UserRole,
                       {"text": str(h.get("text") or ""), "label": str(label), "image": p})
            self.hit_list.addItem(it)
        if not hits:
            it = QListWidgetItem("（本单未检测到二维码 / 手机号 / 车牌号，可直接在下方写修改内容）")
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            self.hit_list.addItem(it)
        hl.addWidget(self.hit_list)
        hrow = QHBoxLayout()
        b_h2n = QPushButton("勾选项写入备注")
        b_h2n.setObjectName("ghost")
        b_h2n.setToolTip("把勾选的检测信息按「当前时间 · 内容」追加到备注框")
        b_h2n.clicked.connect(self._append_hits_to_notes)
        hrow.addWidget(b_h2n)
        self.chk_hit_img = QCheckBox("发送时附上勾选项的检测截图")
        self.chk_hit_img.setChecked(True)
        hrow.addWidget(self.chk_hit_img)
        hrow.addStretch(1)
        hl.addLayout(hrow)
        lay.addWidget(hbox)

        nbox = QGroupBox("备注（每行一条，格式：时间 修改内容；可写其他修改项）")
        nl = QVBoxLayout(nbox)
        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setMinimumHeight(110)
        self.notes_edit.setPlaceholderText("12:30 片尾二维码去掉\n12:35 「开头字幕」改成「xxx」\n12:40 第 2 个镜头换掉")
        nl.addWidget(self.notes_edit)
        nrow = QHBoxLayout()
        b_now = QPushButton("＋ 当前时间")
        b_now.setObjectName("ghost")
        b_now.setToolTip("另起一行插入当前时间，直接接着写修改内容")
        b_now.clicked.connect(self._insert_now_line)
        nrow.addWidget(b_now)
        b_auto = QPushButton("按检测结果生成备注")
        b_auto.setObjectName("ghost")
        b_auto.setToolTip("把勾选的检测信息逐条按「时间 [类型] 内容」写入备注框")
        b_auto.clicked.connect(self._fill_notes_from_hits)
        nrow.addWidget(b_auto)
        nrow.addStretch(1)
        nl.addLayout(nrow)
        lay.addWidget(nbox)

        ibox = QGroupBox("截图附件（Ctrl+V 直接粘贴微信/QQ 截图，也可拖入图片 / 插入文件；双击缩略图查看完整截图）")
        il = QVBoxLayout(ibox)
        self.img_lbl = QLabel("尚未插入截图（截图后直接按 Ctrl+V 粘贴，或拖入图片、点『插入截图…』）")
        self.img_lbl.setObjectName("muted")
        self.img_lbl.setWordWrap(True)
        il.addWidget(self.img_lbl)
        self.img_list = QListWidget()
        _style_thumb_list(self.img_list, 140, 100)
        self.img_list.setMinimumHeight(156)
        self.img_list.itemDoubleClicked.connect(self._open_img_item)
        il.addWidget(self.img_list)
        irow = QHBoxLayout()
        b_paste = QPushButton("粘贴截图（Ctrl+V）")
        b_paste.setToolTip("直接粘贴剪贴板里的截图（微信/QQ 截图、系统截图工具后 Ctrl+V），无需先另存为文件")
        b_paste.clicked.connect(self._paste_clipboard_image)
        irow.addWidget(b_paste)
        b_pick = QPushButton("插入截图…")
        b_pick.setObjectName("ghost")
        b_pick.clicked.connect(self._pick_images)
        irow.addWidget(b_pick)
        b_himg = QPushButton("添加检测命中截图")
        b_himg.setObjectName("ghost")
        b_himg.clicked.connect(self._add_hit_images)
        irow.addWidget(b_himg)
        b_rm = QPushButton("移除所选")
        b_rm.setObjectName("ghost")
        b_rm.clicked.connect(self._remove_images)
        irow.addWidget(b_rm)
        irow.addStretch(1)
        il.addLayout(irow)
        lay.addWidget(ibox, 1)

        brow = QHBoxLayout()
        bhint = QLabel("发送后本单状态变为「已退回」，剪辑师端会收到提醒并可按反馈修改重交。")
        bhint.setObjectName("muted")
        bhint.setWordWrap(True)
        brow.addWidget(bhint, 1)
        b_cancel = QPushButton("取消")
        b_cancel.setObjectName("ghost")
        b_cancel.clicked.connect(self.reject)
        brow.addWidget(b_cancel)
        self.btn_send = QPushButton(action_text)
        self.btn_send.setObjectName("okBtn")
        self.btn_send.setStyleSheet(
            "QPushButton{background:#c2410c;color:#fff;border:none;border-radius:6px;"
            "padding:6px 16px;font-size:13px;font-weight:600;min-height:26px;}"
            "QPushButton:hover{background:#9a3412;}")
        self.btn_send.clicked.connect(self._on_send)
        brow.addWidget(self.btn_send)
        lay.addLayout(brow)
        # Ctrl+V 粘贴截图：备注框、检测列表、截图列表获得焦点时也拦截（剪贴板是图片才拦截，文字粘贴不受影响）
        for _w in (self.notes_edit, self.hit_list, self.img_list):
            _w.installEventFilter(self)

    # ---- notes
    def _now_hhmm(self) -> str:
        return datetime.now().strftime("%H:%M")

    def _checked_hits(self):
        out = []
        for i in range(self.hit_list.count()):
            it = self.hit_list.item(i)
            if it is None or not (it.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                continue
            if it.checkState() == Qt.CheckState.Checked:
                d = it.data(Qt.ItemDataRole.UserRole) or {}
                if d:
                    out.append(d)
        return out

    def _append_lines(self, lines):
        cur = (self.notes_edit.toPlainText() or "").rstrip()
        add = "\n".join(lines)
        if not add:
            return
        self.notes_edit.setPlainText((cur + "\n" if cur else "") + add)
        self.notes_edit.moveCursor(QTextCursor.MoveOperation.End)

    def _insert_now_line(self):
        self._append_lines([self._now_hhmm() + " "])
        self.notes_edit.setFocus()

    def _append_hits_to_notes(self):
        hits = self._checked_hits()
        if not hits:
            Toast.info(self, "写入备注", "没有勾选的检测项。")
            return
        now = self._now_hhmm()
        blob = self.notes_edit.toPlainText() or ""
        lines = []
        for h in hits:
            tx = str(h.get("text") or "").strip()
            if tx and tx not in blob:
                lines.append(f"{now} [{h.get('label')}] {tx}")
        if not lines:
            Toast.info(self, "写入备注", "勾选项的内容已经在备注里了。")
            return
        self._append_lines(lines)

    def _fill_notes_from_hits(self):
        hits = self._checked_hits()
        if not hits:
            Toast.info(self, "生成备注", "没有勾选的检测项。")
            return
        now = self._now_hhmm()
        self.notes_edit.setPlainText("\n".join(f"{now} [{h.get('label')}] {h.get('text')}" for h in hits))
        self.notes_edit.moveCursor(QTextCursor.MoveOperation.End)

    # ---- images
    def _refresh_img_list(self):
        self.img_list.clear()
        for p in self._images:
            self.img_list.addItem(_make_thumb_item(p, 140, 100))
        n = len(self._images)
        self.img_lbl.setText(
            f"已插入截图 {n} 张（双击缩略图查看完整截图；可继续 Ctrl+V 粘贴或拖入图片）"
            if n else "尚未插入截图（截图后直接按 Ctrl+V 粘贴，或拖入图片、点『插入截图…』）")

    def _add_image_paths(self, paths):
        added = 0
        for p in (paths or []):
            sp = str(p or "").strip()
            if not _is_img_file(sp):
                continue
            if sp in self._images:
                continue
            self._images.append(sp)
            added += 1
        if added:
            self._refresh_img_list()
        return added

    # ---- paste (Ctrl+V) screenshot from clipboard
    @staticmethod
    def _clipboard_image_paths():
        """剪贴板里若是复制的图片文件（资源管理器复制文件），返回本地图片路径列表。"""
        out = []
        try:
            cb = QApplication.clipboard()
            md = cb.mimeData() if cb is not None else None
            if md is not None and md.hasUrls():
                for u in md.urls():
                    if u.isLocalFile():
                        p = u.toLocalFile()
                        if _is_img_file(p):
                            out.append(p)
        except Exception:
            pass
        return out

    @classmethod
    def _clipboard_has_image(cls):
        if cls._clipboard_image_paths():
            return True
        try:
            cb = QApplication.clipboard()
            md = cb.mimeData() if cb is not None else None
            if md is not None and md.hasImage():
                return True
            img = cb.image() if cb is not None else None
            return img is not None and not img.isNull()
        except Exception:
            return False

    @staticmethod
    def _save_clipboard_image(img):
        try:
            d = Path(tempfile.gettempdir()) / "frametally_feedback_paste"
            d.mkdir(parents=True, exist_ok=True)
            now_ts = time.time()
            try:
                for f in d.iterdir():
                    if f.is_file() and now_ts - f.stat().st_mtime > 3 * 86400:
                        f.unlink(missing_ok=True)
            except Exception:
                pass
            p = d / f"粘贴截图_{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.png"
            ok = img.save(str(p), "PNG")
            if ok and p.is_file() and p.stat().st_size > 0:
                return str(p)
        except Exception:
            pass
        return ""

    def _paste_clipboard_image(self):
        """Ctrl+V / 按钮：把剪贴板里的截图（微信/QQ 截图、QQ 图片、复制的图片文件）直接插入截图附件。"""
        paths = self._clipboard_image_paths()
        if paths:
            n = self._add_image_paths(paths)
            if n:
                return True
        try:
            cb = QApplication.clipboard()
            img = cb.image() if cb is not None else None
        except Exception:
            img = None
        if img is not None and not img.isNull():
            p = self._save_clipboard_image(img)
            if p and self._add_image_paths([p]):
                return True
            Toast.warn(self, "粘贴截图", "保存剪贴板截图失败，请改用『插入截图…』。")
            return False
        Toast.info(self, "粘贴截图", "剪贴板里没有图片。\n请先用微信/QQ 截图（或复制图片文件），回到本窗口按 Ctrl+V 粘贴。")
        return False

    @staticmethod
    def _is_paste_event(ev):
        try:
            if ev.matches(QKeySequence.StandardKey.Paste):
                return True
            return (ev.key() == Qt.Key.Key_V
                    and bool(ev.modifiers() & Qt.KeyboardModifier.ControlModifier))
        except Exception:
            return False

    def keyPressEvent(self, ev):
        try:
            if self._is_paste_event(ev) and self._clipboard_has_image():
                self._paste_clipboard_image()
                ev.accept()
                return
        except Exception:
            pass
        super().keyPressEvent(ev)

    def eventFilter(self, obj, ev):
        try:
            if ev.type() == QEvent.Type.KeyPress and self._is_paste_event(ev):
                if self._clipboard_has_image():
                    self._paste_clipboard_image()
                    return True
        except Exception:
            pass
        return super().eventFilter(obj, ev)

    def _pick_images(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "插入截图", str(Path.home()),
            "图片文件 (*.png *.jpg *.jpeg *.bmp *.gif *.webp);;所有文件 (*.*)")
        if files:
            n = self._add_image_paths(files)
            if not n:
                Toast.info(self, "插入截图", "所选文件不是图片或已经添加过。")
        self.raise_()

    def _add_hit_images(self):
        hits = self._checked_hits() or []
        if not hits:
            for i in range(self.hit_list.count()):
                d = self.hit_list.item(i).data(Qt.ItemDataRole.UserRole) or {}
                if d:
                    hits.append(d)
        paths = [h.get("image") for h in hits if h.get("image")]
        if not paths:
            Toast.info(self, "检测截图", "本单没有检测命中截图。")
            return
        n = self._add_image_paths(paths)
        if not n:
            Toast.info(self, "检测截图", "命中截图已经都在列表里，或截图文件不存在。")

    def _remove_images(self):
        rows = sorted({self.img_list.row(it) for it in self.img_list.selectedItems()}, reverse=True)
        if not rows:
            Toast.info(self, "移除截图", "请先在列表里选中要移除的截图。")
            return
        for r in rows:
            if 0 <= r < len(self._images):
                self._images.pop(r)
        self._refresh_img_list()

    def _open_img_item(self, item):
        p = item.data(Qt.ItemDataRole.UserRole) if item else ""
        _open_image_path(self, p)

    def dragEnterEvent(self, ev):
        try:
            if ev.mimeData().hasUrls():
                for u in ev.mimeData().urls():
                    if u.isLocalFile() and _is_img_file(u.toLocalFile()):
                        ev.acceptProposedAction()
                        return
        except Exception:
            pass
        super().dragEnterEvent(ev)

    def dropEvent(self, ev):
        try:
            paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.isLocalFile()]
            if self._add_image_paths(paths):
                ev.acceptProposedAction()
                return
        except Exception:
            pass
        super().dropEvent(ev)

    # ---- collect / send
    def collect_notes(self):
        now = self._now_hhmm()
        notes = []
        for raw in (self.notes_edit.toPlainText() or "").splitlines():
            s = raw.strip()
            if not s:
                continue
            m = _TIME_PREFIX_RE.match(s)
            if m:
                tm = m.group(1).replace("：", ":")
                tx = (m.group(2) or "").strip()
            else:
                tm, tx = now, s
            if tx:
                notes.append({"time": tm, "text": tx})
        blob = "\n".join(f"{n['time']} {n['text']}" for n in notes)
        for h in self._checked_hits():
            tx = str(h.get("text") or "").strip()
            if tx and tx not in blob:
                notes.append({"time": now, "text": f"[{h.get('label')}] {tx}"})
        return notes

    def collect_images(self):
        imgs = list(self._images)
        if self.chk_hit_img.isChecked():
            for h in self._checked_hits():
                p = h.get("image") or ""
                if _is_img_file(p) and p not in imgs:
                    imgs.append(p)
        return imgs

    def _on_send(self):
        notes = self.collect_notes()
        imgs = self.collect_images()
        if not notes and not imgs:
            Toast.warn(self, "反馈内容为空", "请填写备注（时间 修改内容），或插入截图后再发送。")
            return
        reason_parts = [f"{n['time']} {n['text']}".strip() for n in notes]
        reason = "；".join(reason_parts)
        if not reason and imgs:
            reason = f"见反馈截图（{len(imgs)} 张）"
        self.result_notes = notes
        self.result_images = imgs
        self.result_reason = reason[:500]
        self.accept()


# ======================================================================
# 交付（剪辑师 / 号主自剪）
# ======================================================================

HIST_CARD_W = 344        # 交付记录卡片基准宽度
HIST_CARD_GAP = 12
HIST_CARD_THUMB_H = 128  # 交付记录卡片首帧缩略图高度
HIST_MIN_H = 170
HIST_MAX_H = 1400

class _VResizeHandle(QWidget):
    """竖向拖动条：按住上下拖动，调整目标控件（交付记录表格）的高度。"""
    dragged = Signal(int)
    released = Signal()

    def __init__(self, target_getter, parent=None):
        super().__init__(parent)
        self._get_target = target_getter
        self._drag = False
        self._start_y = 0
        self._start_h = 0
        self.setFixedHeight(13)
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self.setToolTip("按住上下拖动：调整「我的交付记录」高度（拉高方便查阅）")
        self.setStyleSheet("background:#eef2f8;border-radius:5px;")
        self._hover = False

    def enterEvent(self, ev):
        self._hover = True
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev):
        self._hover = False
        self.update()
        super().leaveEvent(ev)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cy = self.height() // 2
        cx = self.width() // 2
        pen = QPen(QColor("#2563eb" if (self._drag or self._hover) else "#94a3b8"))
        pen.setWidth(2)
        p.setPen(pen)
        for dy in (-3, 0, 3):
            p.drawLine(cx - 22, cy + dy, cx + 22, cy + dy)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag = True
            self._start_y = ev.globalPosition().toPoint().y()
            t = self._get_target()
            self._start_h = int(t.height()) if t is not None else 0
            self.setStyleSheet("background:#dbeafe;border-radius:5px;")
            self.update()
            ev.accept()

    def mouseMoveEvent(self, ev):
        if not self._drag:
            return
        dy = ev.globalPosition().toPoint().y() - self._start_y
        self.dragged.emit(self._start_h + dy)
        ev.accept()

    def mouseReleaseEvent(self, ev):
        if self._drag:
            self._drag = False
            self.setStyleSheet("background:#eef2f8;border-radius:5px;")
            self.update()
            self.released.emit()
            ev.accept()


class VDragEdge(QWidget):
    """上下拖动边界（不画三条横线）：鼠标移到边界变上下箭头，按住拖动改高度，交互同任务大厅拖动列宽。

    invert=True 时边界在目标区域上方（往下拖 = 目标区域变矮，上方区域变高）。
    """

    dragged = Signal(int)      # 目标高度（像素）
    released = Signal()
    resetRequested = Signal()  # 双击恢复自适应

    def __init__(self, get_height, invert=False, parent=None):
        super().__init__(parent)
        self._get_h = get_height
        self._invert = bool(invert)
        self._drag = False
        self._start_y = 0
        self._start_h = 0
        self.setFixedHeight(7)
        self.setCursor(Qt.CursorShape.SizeVerCursor)
        self.setToolTip("按住上下拖动：调整高度（双击恢复自适应）")
        self.setStyleSheet("background: transparent;")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag = True
            self._start_y = ev.globalPosition().toPoint().y()
            try:
                self._start_h = int(self._get_h() or 0)
            except Exception:
                self._start_h = 0
            ev.accept()
        else:
            super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if not self._drag:
            return
        dy = ev.globalPosition().toPoint().y() - self._start_y
        h = self._start_h - dy if self._invert else self._start_h + dy
        self.dragged.emit(int(h))
        ev.accept()

    def mouseReleaseEvent(self, ev):
        if self._drag and ev.button() == Qt.MouseButton.LeftButton:
            self._drag = False
            self.released.emit()
            ev.accept()
        else:
            super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag = False
            self.resetRequested.emit()
            ev.accept()
        else:
            super().mouseDoubleClickEvent(ev)


class CardActionBar(QWidget):
    """卡片操作按钮条：按钮从左到右排，宽度不够时自动换行（行高固定 24，间距 5）。"""

    BTN_H = 24
    GAP_X = 5
    GAP_Y = 5

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("cardActions")
        self._btns = []
        self._last_h = -1

    def add_button(self, b):
        try:
            b.setParent(self)
            b.show()
        except Exception:
            pass
        self._btns.append(b)
        self._reflow()

    def buttons(self):
        return list(self._btns)

    def _btn_h(self):
        h = self.BTN_H
        for b in self._btns:
            try:
                h = max(h, int(b.sizeHint().height()))
            except Exception:
                pass
        return max(24, min(44, h))

    def sizeHint(self):
        w = sum(b.sizeHint().width() for b in self._btns) + self.GAP_X * max(0, len(self._btns) - 1)
        return QSize(max(40, w), self._btn_h())

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        try:
            self._reflow()
        except Exception:
            pass

    def _reflow(self):
        btns = self._btns
        if not btns:
            return
        w = self.width()
        if w < 24:
            w = 240      # 尚未布局：先按常见右栏宽度排，真正尺寸到达后 resizeEvent 会重排
        x = y = 0
        rows = 1
        bh = self._btn_h()
        for b in btns:
            try:
                bw = max(30, int(b.sizeHint().width()))
            except Exception:
                bw = 60
            if x > 0 and x + bw > w:
                x = 0
                y += bh + self.GAP_Y
                rows += 1
            try:
                b.setGeometry(x, y, bw, bh)
            except Exception:
                pass
            x += bw + self.GAP_X
        h = rows * bh + (rows - 1) * self.GAP_Y
        if h != self._last_h:
            self._last_h = h
            try:
                self.setFixedHeight(h)
            except Exception:
                pass


class HistoryCard(QFrame):
    """「我的交付记录」卡片（竖屏成片优先：左侧 9:16 首帧，右侧信息，底部按钮）。"""

    doubleClicked = Signal(str)
    reviseRequested = Signal(str)
    feedbackRequested = Signal(str)

    def __init__(self, oid, parent=None):
        super().__init__(parent)
        self.oid = oid
        self.setObjectName("orderCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.thumb_key = ""
        self.thumb_path = ""
        self.thumb_done = False
        self._sel = False
        self._thumb_size = (122, 216)
        self.oid_lbl = None

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(9)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(11)

        self.thumb = QLabel("首帧加载中…")
        self.thumb.setObjectName("cardThumb")
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setFixedSize(*self._thumb_size)
        self.thumb.setToolTip("双击卡片预览成片")
        body.addWidget(self.thumb, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self._g = QGridLayout()
        self._g.setContentsMargins(0, 0, 0, 0)
        self._g.setHorizontalSpacing(8)
        self._g.setVerticalSpacing(7)
        self._g.setColumnMinimumWidth(0, 42)
        self._g.setColumnStretch(1, 1)
        right.addStretch(1)
        right.addLayout(self._g)
        right.addSpacing(8)
        self.sep = QFrame()
        self.sep.setObjectName("cardSep")
        self.sep.setFixedHeight(1)
        right.addWidget(self.sep)
        right.addSpacing(6)
        self.actions_box = QWidget()
        self.actions_box.setObjectName("cardActions")
        self._av = QVBoxLayout(self.actions_box)
        self._av.setContentsMargins(0, 0, 0, 0)
        self._av.setSpacing(5)
        right.addWidget(self.actions_box)
        right.addStretch(1)
        body.addLayout(right, 1)
        v.addLayout(body)

    def set_thumb_size(self, w, h):
        try:
            w = max(96, int(w))
            h = max(140, int(h))
            self._thumb_size = (w, h)
            self.thumb.setFixedSize(w, h)
        except Exception:
            pass

    @staticmethod
    def _key(text):
        lb = QLabel(text)
        lb.setObjectName("cardKey")
        return lb

    @staticmethod
    def _val(text, bold=False):
        lb = QLabel(text)
        lb.setObjectName("cardVal")
        if bold:
            lb.setProperty("bold", True)
        return lb

    def bind(self, *, source_text, version_text, group_text, tier_text, count_text,
             status_text, status_color, dur_text, time_text, oid_text,
             tip_text="", tip_tooltip="", can_feedback=False, oid_tooltip="",
             adjust_text="", adjust_tip=""):
        # 复用旧卡片时先清掉上一次绑定的内容，避免重复叠加
        self._clear_layout(self._g)
        self._clear_layout(self._av)
        self.oid_lbl = None
        g = self._g
        # 0) 来源 …… 版本
        g.addWidget(self._key("来源"), 0, 0)
        r0 = QHBoxLayout()
        r0.setContentsMargins(0, 0, 0, 0)
        r0.setSpacing(6)
        r0.addWidget(self._val(source_text, bold=True))
        r0.addStretch(1)
        r0.addWidget(self._val(version_text))
        g.addLayout(r0, 0, 1)

        # 1) 客户群
        g.addWidget(self._key("客户群"), 1, 0)
        gl = self._val(group_text, bold=True)
        gl.setToolTip(group_text)
        gl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        g.addWidget(gl, 1, 1)

        # 2) 档位 …… 条数
        g.addWidget(self._key("档位"), 2, 0)
        r2 = QHBoxLayout()
        r2.setContentsMargins(0, 0, 0, 0)
        r2.setSpacing(6)
        r2.addWidget(self._val(tier_text))
        r2.addStretch(1)
        r2.addWidget(self._val(count_text, bold=True))
        g.addLayout(r2, 2, 1)

        # 3) 状态
        g.addWidget(self._key("状态"), 3, 0)
        st = self._val(status_text, bold=True)
        st.setStyleSheet("color:%s;font-weight:600;font-size:12px;" % (status_color or C_GRAY))
        g.addWidget(st, 3, 1)

        # 4) 时长 · 时间
        g.addWidget(self._key("时长"), 4, 0)
        r4 = QHBoxLayout()
        r4.setContentsMargins(0, 0, 0, 0)
        r4.setSpacing(6)
        r4.addWidget(self._val(dur_text))
        tl = self._val(time_text)
        tl.setStyleSheet("color:#6b7f78;font-size:12px;")
        r4.addWidget(tl)
        r4.addStretch(1)
        g.addLayout(r4, 4, 1)

        # 5) 单号
        g.addWidget(self._key("单号"), 5, 0)
        ol = self._val(oid_text)
        ol.setStyleSheet("color:#6b7f78;font-size:11px;")
        ol.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        if oid_tooltip:
            ol.setToolTip(oid_tooltip)
        self.oid_lbl = ol
        g.addWidget(ol, 5, 1)

        if adjust_text:
            g.addWidget(self._key("调整"), 6, 0)
            al = self._val(adjust_text, bold=True)
            al.setStyleSheet("color:#b45309;font-weight:600;font-size:12px;")
            al.setWordWrap(True)
            al.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            if adjust_tip:
                al.setToolTip(adjust_tip)
            g.addWidget(al, 6, 1)

        if tip_text:
            lb = QLabel(tip_text)
            lb.setStyleSheet("color:#dc2626;font-size:11px;")
            lb.setWordWrap(True)
            lb.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            if tip_tooltip:
                lb.setToolTip(tip_tooltip)
            self._av.addWidget(lb)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        b_rev = QPushButton("返修")
        b_rev.setObjectName("ghost")
        b_rev.setCursor(Qt.CursorShape.PointingHandCursor)
        b_rev.setToolTip("返修：把这一单改为返修（到上方「交付类型」选返修并提交修改后的成片）")
        b_rev.clicked.connect(lambda _=False, _o=self.oid: self.reviseRequested.emit(_o))
        row.addWidget(b_rev)
        if can_feedback:
            b_fb = QPushButton("反馈")
            b_fb.setObjectName("ghost")
            b_fb.setCursor(Qt.CursorShape.PointingHandCursor)
            b_fb.setToolTip("查看号主反馈（时间·修改内容 + 截图，可双击打开截图）")
            b_fb.clicked.connect(lambda _=False, _o=self.oid: self.feedbackRequested.emit(_o))
            row.addWidget(b_fb)
        row.addStretch(1)
        self._av.addLayout(row)

    @staticmethod
    def _clear_layout(lay):
        """清空布局内所有子控件/子布局（卡片复用时重新绑定）。"""
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
            else:
                sub = it.layout()
                if sub is not None:
                    HistoryCard._clear_layout(sub)
                    try:
                        sub.deleteLater()
                    except Exception:
                        pass

    def set_thumb(self, pixmap):
        try:
            if pixmap is None or pixmap.isNull():
                return
            tw, th = self._thumb_size
            pm = pixmap.scaled(max(10, tw - 2), max(10, th - 2), Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            self.thumb.setText("")
            self.thumb.setPixmap(pm)
            self.thumb_done = True
        except Exception:
            pass

    def mouseDoubleClickEvent(self, ev):
        super().mouseDoubleClickEvent(ev)
        try:
            if ev.button() == Qt.MouseButton.LeftButton:
                self.doubleClicked.emit(self.oid)
        except Exception:
            pass


class HistoryCardWall(QWidget):
    """我的交付记录卡片墙（每行张数随宽度自适应；首帧缩略图懒加载 + 共享缓存）。"""

    previewRequested = Signal(str)
    reviseRequested = Signal(str)
    feedbackRequested = Signal(str)

    def __init__(self, thumb_cache, parent=None):
        super().__init__(parent)
        self.setObjectName("tabInner")
        self._thumb_cache = thumb_cache
        self._rows = []
        self._all_rows = []
        self._limit = HIST_CARD_PAGE_SIZE
        self._ctx_ids = None
        self._cards = {}
        self._cols = 1
        self._card_w = HIST_CARD_W
        self._relayouting = False
        self._thumb_pending = set()
        self._thumb_timer = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = CardScrollArea()
        self.scroll.setObjectName("tabScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.area = QWidget()
        self.area.setObjectName("tabInner")
        self.grid = QGridLayout(self.area)
        self.grid.setContentsMargins(2, 2, 2, 2)
        self.grid.setHorizontalSpacing(HIST_CARD_GAP)
        self.grid.setVerticalSpacing(HIST_CARD_GAP)
        self.scroll.setWidget(self.area)
        self.scroll.resized.connect(self._relayout)
        self.scroll.verticalScrollBar().valueChanged.connect(lambda *_: self._schedule_thumbs())
        outer.addWidget(self.scroll)
        # 交付记录分批显示：首批 30 张，底部「显示更多」每次再加载 30 张
        self.more_bar = QWidget()
        _mb = QHBoxLayout(self.more_bar)
        _mb.setContentsMargins(2, 4, 2, 2)
        _mb.setSpacing(8)
        self.more_lbl = QLabel("")
        self.more_lbl.setObjectName("muted")
        _mb.addWidget(self.more_lbl)
        _mb.addStretch(1)
        self.btn_more = QPushButton("显示更多")
        self.btn_more.setObjectName("ghost")
        self.btn_more.setToolTip(f"每次再多显示 {HIST_CARD_PAGE_SIZE} 张交付记录卡片")
        self.btn_more.clicked.connect(self._show_more)
        _mb.addWidget(self.btn_more)
        self.more_bar.setVisible(False)
        outer.addWidget(self.more_bar)
        try:
            thumb_cache.ready.connect(self._on_thumb_ready)
            thumb_cache.failed.connect(self._on_thumb_failed)
        except Exception:
            pass

    # ---------------- 数据

    def set_rows(self, rows):
        all_rows = list(rows or [])
        ids = tuple((o.get("orderId") or "") for o in all_rows)
        if ids != self._ctx_ids:
            self._ctx_ids = ids
            self._limit = HIST_CARD_PAGE_SIZE
        self._all_rows = all_rows
        try:
            _lim = max(1, int(self._limit or HIST_CARD_PAGE_SIZE))
        except Exception:
            _lim = HIST_CARD_PAGE_SIZE
        self._rows = all_rows[:_lim]
        self._render()

    def card_count(self):
        return len(self._cards)

    def card_for(self, oid):
        return self._cards.get(oid)

    def _render(self):
        grid = self.grid
        old = self._cards
        new_cards = {}
        try:
            self.area.setUpdatesEnabled(False)
            # 先把所有卡片从网格摘下来（不销毁，等待复用判定）
            while grid.count():
                grid.takeAt(0)
            for o in self._rows:
                oid = o.get("orderId") or ""
                if oid in new_cards:
                    continue
                card = old.pop(oid, None)
                if card is None:
                    card = self._make_card(o)
                else:
                    # 复用已有卡片：重新绑定内容（不重建 QWidget、不重新连信号）
                    self._bind_card(card, o, fresh=False)
                new_cards[oid] = card
            # 不再出现的卡片才销毁
            for card in old.values():
                try:
                    card.hide()
                    card.setParent(None)
                    card.deleteLater()
                except Exception:
                    pass
            self._cards = new_cards
        finally:
            self.area.setUpdatesEnabled(True)
        self._relayout()
        self._schedule_thumbs()
        self._update_more_bar()

    def _make_card(self, o):
        oid = o.get("orderId") or ""
        card = HistoryCard(oid)
        self._set_card_width(card, self._card_w)
        try:
            tw = max(104, min(150, int(self._card_w * 0.34)))
            card.set_thumb_size(tw, max(150, int(round(tw * 16.0 / 9.0))))
        except Exception:
            pass
        card.doubleClicked.connect(lambda _o: self.previewRequested.emit(_o))
        card.reviseRequested.connect(lambda _o: self.reviseRequested.emit(_o))
        card.feedbackRequested.connect(lambda _o: self.feedbackRequested.emit(_o))
        self._bind_card(card, o, fresh=True)
        return card

    def _bind_card(self, card, o, fresh=False):
        oid = o.get("orderId") or ""
        st_color = {"pending": C_ORANGE, "locked": C_GREEN, "returned": C_RED}.get(o.get("status"), C_GRAY)
        tm = (o.get("lockedAt") or o.get("submittedAt") or "")[:16].replace("T", " ")
        if len(tm) >= 16:
            tm = tm[5:16]
        notes = o.get("feedbackNotes") or []
        imgs = o.get("feedbackImages") or []
        tip_text = tip_tooltip = ""
        if o.get("status") == "returned":
            kind = "返修" if o.get("returnedKind") == "rework" else "退回"
            if notes:
                short = notes[0].get("text") or ""
                if len(notes) > 1:
                    short += f" 等{len(notes)}条"
            else:
                short = o.get("returnReason") or "修改后重交"
            if imgs:
                short += f"（图{len(imgs)}张）"
            tip_text = f"{kind}：" + short
            tip_tooltip = "\n".join(
                ([f"{n.get('time') or '--:--'} {n.get('text') or ''}".rstrip() for n in notes]
                 if notes else [o.get("returnReason") or ""]) +
                ([f"截图：{Path(p).name}" for p in imgs] if imgs else []))
        cnt = billing.fmt_count(o.get("count"))
        try:
            ver = int(o.get("version") or 1)
        except Exception:
            ver = 1
        vname = order_video_name(o) or "（未知）"
        oid_tip = (f"单号：{oid}\n成片：{vname}\n共享盘成片路径：{o.get('filePath') or '（无）'}\n"
                   + (f"备注：{o.get('note')}\n" if o.get("note") else "")
                   + "双击卡片可直接用系统播放器查看该成片")
        _adj_txt, _adj_tip = count_adjust_display(o, owner_view=False)
        if _adj_txt:
            _rs = ""
            for _a in reversed(o.get("adjustList") or []):
                if isinstance(_a, dict) and abs(float(_a.get("delta") or 0)) > 1e-9 and _a.get("reason"):
                    _rs = str(_a.get("reason"))
                    break
            if _rs:
                _adj_txt += f"：{_rs[:24]}" + ("…" if len(_rs) > 24 else "")
        card.bind(
            source_text=i18n.tr("号主自剪") if o.get("source") == "owner_self" else i18n.tr("剪辑交付"),
            version_text=f"V{ver}",
            group_text=order_group_name(o),
            tier_text=i18n.tr(o.get("tier") or ""),
            count_text=i18n.tr(f"{cnt} 条"),
            status_text=o.get("statusText") or "",
            status_color=st_color,
            dur_text=billing.fmt_duration(o.get("durationSec") or 0),
            time_text=tm,
            oid_text=oid,
            tip_text=tip_text, tip_tooltip=tip_tooltip,
            can_feedback=(bool(notes) or bool(imgs)),
            oid_tooltip=oid_tip,
            adjust_text=_adj_txt,
            adjust_tip=_adj_tip,
        )
        p = str(o.get("filePath") or "")
        key = ""
        if p:
            try:
                key = self._thumb_cache.key_for(p)
            except Exception:
                key = ""
        if fresh or key != card.thumb_key:
            card.thumb_path = p
            card.thumb_key = key
            card.thumb_done = False
            try:
                card.thumb.setPixmap(QPixmap())
                card.thumb.setText("首帧加载中…" if key else "")
            except Exception:
                pass

    def _show_more(self):
        try:
            cur = max(1, int(self._limit or HIST_CARD_PAGE_SIZE))
        except Exception:
            cur = HIST_CARD_PAGE_SIZE
        self._limit = cur + HIST_CARD_PAGE_SIZE
        self._rows = self._all_rows[:self._limit]
        self._render()

    def _update_more_bar(self):
        try:
            total = len(self._all_rows)
            shown = len(self._rows)
            if total > shown:
                self.more_lbl.setText(f"已显示 {shown} / {total} 张（为避免卡顿分批加载，点右侧继续显示）")
                self.more_bar.setVisible(True)
            else:
                self.more_bar.setVisible(False)
        except Exception:
            pass

    def _set_card_width(self, card, w):
        try:
            card.setFixedWidth(int(w))
            card.setMinimumWidth(0)
        except Exception:
            pass

    def _relayout(self):
        if self._relayouting:
            return
        self._relayouting = True
        try:
            try:
                avail = int(self.scroll.viewport().width()) - 8
            except Exception:
                avail = HIST_CARD_W
            avail = max(CARD_MIN_W, avail)
            cols = max(1, int((avail + HIST_CARD_GAP) // (HIST_CARD_W + HIST_CARD_GAP)))
            w = int((avail - (cols - 1) * HIST_CARD_GAP) // cols)
            w = max(CARD_MIN_W, min(CARD_MAX_W, w))
            if w != self._card_w:
                self._card_w = w
                for c in self._cards.values():
                    self._set_card_width(c, w)
            self._cols = cols
            grid = self.grid
            cards = [self._cards[o.get("orderId") or ""] for o in self._rows
                     if (o.get("orderId") or "") in self._cards]
            for c in cards:
                try:
                    grid.removeWidget(c)
                except Exception:
                    pass
            for i, card in enumerate(cards):
                grid.addWidget(card, i // cols, i % cols)
            for c in range(max(cols, 1), 64):
                grid.setColumnStretch(c, 0)
            for c in range(max(cols, 1)):
                grid.setColumnStretch(c, 0)
        except Exception:
            pass
        finally:
            self._relayouting = False
        self._schedule_thumbs()

    # ---------------- 首帧缩略图

    def _schedule_thumbs(self):
        try:
            tmr = self._thumb_timer
            if tmr is None:
                tmr = QTimer(self)
                tmr.setSingleShot(True)
                tmr.setInterval(120)
                tmr.timeout.connect(self._request_visible_thumbs)
                self._thumb_timer = tmr
            tmr.start()
        except RuntimeError:
            pass

    def _request_visible_thumbs(self):
        cards = list(self._cards.values())
        if not cards:
            return
        try:
            vp = self.scroll.viewport()
            vrect = vp.rect()
        except Exception:
            vrect = None
        for card in cards:
            if card.thumb_done or not card.thumb_key:
                continue
            if vrect is not None:
                try:
                    tl = card.mapTo(vp, QPoint(0, 0))
                    if not vrect.intersects(QRect(tl, card.size())):
                        continue
                except Exception:
                    pass
            data = self._thumb_cache.get(card.thumb_key)
            if data is not None:
                try:
                    pm = QPixmap()
                    if pm.loadFromData(data):
                        card.set_thumb(pm)
                        continue
                except Exception:
                    pass
            if card.thumb_key in self._thumb_pending:
                continue
            self._thumb_pending.add(card.thumb_key)
            try:
                self._thumb_cache.request(card.thumb_key, card.thumb_path,
                                          high=bool(getattr(card, "_prio_high", False)))
            except TypeError:
                self._thumb_cache.request(card.thumb_key, card.thumb_path)
            except Exception:
                self._thumb_pending.discard(card.thumb_key)

    def _on_thumb_ready(self, key, data):
        self._thumb_pending.discard(key)
        try:
            pm = QPixmap()
            if not pm.loadFromData(data):
                return
        except Exception:
            return
        for card in list(self._cards.values()):
            try:
                if card.thumb_key == key and not card.thumb_done:
                    card.set_thumb(pm)
            except Exception:
                pass

    def _on_thumb_failed(self, key):
        self._thumb_pending.discard(key)
        for card in list(self._cards.values()):
            try:
                if card.thumb_key == key and not card.thumb_done:
                    card.thumb_done = True
                    card.thumb.setText("无首帧")
            except Exception:
                pass


class DeliverTab(QWidget):
    def __init__(self, mw, mode="editor"):
        super().__init__()
        self.mw = mw
        self.mode = mode  # editor | owner
        self.rows = []
        self.orders_cache = []
        self._hist_all = []
        self._hist_win = None
        self._hist_h = HIST_DEFAULT_HEIGHT
        self.worker = None
        self._groups_worker = None
        self._orders_worker = None
        self._groups_cache = {}      # owner -> (timestamp, data)
        self._groups_cache_ttl = 25.0
        self._pending_groups = None
        self._orders_ts = 0.0
        self._orders_pending = False
        self._mine_groups = []      # [(groupKey, 完整客群名)] 今日领取（剪辑师）/ 全部（号主自剪）
        self._rest_groups = []      # 剪辑师其余客群（折叠）
        self._default_group_text = ""
        self._rows_owner = ""
        self._hist_fp = None
        self._thumb_cache = thumbs.ThumbCache(self)
        self._build()
        self.reload()

    def _user(self):
        return self.mw.current.get("role", ""), self.mw.current.get("name", "")

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("tabScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setObjectName("tabInner")
        self.inner = inner
        self.scroll.setWidget(inner)
        outer.addWidget(self.scroll)
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(4, 8, 4, 4)
        lay.setSpacing(10)

        top = QHBoxLayout()
        h1 = QLabel("交付成片 · 号主自剪" if self.mode == "owner" else "交付成片")
        h1.setObjectName("pageTitle")
        sub = QLabel(
            i18n.tr("拖入成片 → 自动读时长、折算条数 → 号主下拉可选任意号主（默认你自己）；"
            "交付给自己直接锁定计条，交付给其他号主进入对方『待确认』由其确认后锁定（来源：号主自剪）")
            if self.mode == "owner" else
            "拖入成片 → 自动读时长、折算条数 → 提交给所选号主确认后锁定计条（号主下拉可选任意号主，默认你的号主）"
        )
        sub.setObjectName("pageSub")
        sub.setToolTip(sub.text())
        sub.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(h1)
        top.addSpacing(10)
        top.addWidget(sub, 1)
        top.addStretch(0)
        lay.addLayout(top)

        zones = QHBoxLayout()
        zones.setSpacing(12)
        for tier in billing.TIERS:
            z = DropZone(tier, billing.TIER_HINTS.get(tier, ""), billing.TIER_COLORS.get(tier, "#2563eb"))
            z.filesDropped.connect(self._on_drop)
            zones.addWidget(z, 1)
        lay.addLayout(zones)

        self.file_table = QTableWidget(0, 8)
        self.file_table.setHorizontalHeaderLabels([
            "文件名", "档位（可改）", "客户群（可改）", "自动归入期次 / 期次合同",
            "时长", "折算条数", "大小", "操作",
        ])
        style_table(self.file_table, stretch_col=0)
        self.file_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.file_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.file_table.setMinimumHeight(120)
        self.file_table.setMaximumHeight(240)
        self.file_table.verticalHeader().setDefaultSectionSize(44)
        lay.addWidget(self.file_table)

        srow = QHBoxLayout()
        self.sum_lbl = QLabel("共 0 个成片 · 合计 0 条")
        self.sum_lbl.setStyleSheet("font-weight:600;color:#1f2937;")
        srow.addWidget(self.sum_lbl)
        srow.addStretch(1)
        btn_clear = QPushButton("清空列表")
        btn_clear.setObjectName("ghost")
        btn_clear.clicked.connect(self._clear_files)
        srow.addWidget(btn_clear)
        lay.addLayout(srow)

        box = QGroupBox("交付信息（客户群在上方每个视频的『客户群』列选择，可一批视频分属不同客户）")
        grid = QGridLayout(box)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.addWidget(QLabel("号主"), 0, 0)
        self.owner_combo = NoWheelComboBox()
        self.owner_combo.setMinimumWidth(90)
        self.owner_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.owner_combo.currentTextChanged.connect(self._on_owner_changed)
        grid.addWidget(self.owner_combo, 0, 1)
        self.auto_hint = QLabel("客户群请在每个视频行的『客户群』列选择或直接输入")
        self.auto_hint.setObjectName("muted")
        self.auto_hint.setWordWrap(True)
        grid.addWidget(self.auto_hint, 0, 2, 1, 4)
        self._claimed_map = {}
        self._display_to_key = {}
        self._key_to_display = {}
        self._known_keys = set()
        self._last_group_text = ""
        self._groups_expanded = False
        self._ui_ready = False

        grid.addWidget(QLabel("交付类型"), 1, 0)
        self.type_combo = NoWheelComboBox()
        self.type_combo.addItems(["新单（首次交付）", "返修（挂到原单，不新增条数）"])
        self.type_combo.currentIndexChanged.connect(self._on_type_changed)
        grid.addWidget(self.type_combo, 1, 1, 1, 2)
        self.rev_lbl = QLabel("返修原单")
        grid.addWidget(self.rev_lbl, 1, 3)
        self.rev_combo = NoWheelComboBox()
        self.rev_combo.setEnabled(False)
        self.rev_combo.setVisible(False)
        self.rev_lbl.setVisible(False)
        self.rev_combo.setMinimumWidth(170)
        self.rev_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        grid.addWidget(self.rev_combo, 1, 4, 1, 2)
        self.rev_combo.currentIndexChanged.connect(lambda *_: self._refresh_fb_panel())

        grid.addWidget(QLabel("备注"), 2, 0)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("选填：如“客户要求换封面”")
        grid.addWidget(self.note_edit, 2, 1, 1, 5)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(4, 1)
        grid.setColumnStretch(5, 1)
        lay.addWidget(box)

        # 返修时显示号主反馈（时间·修改内容 + 截图缩略图，双击看完整截图）——剪辑师看着反馈直接改
        self.fb_box = QGroupBox("号主反馈 / 返修修改点")
        fbl = QVBoxLayout(self.fb_box)
        fbl.setContentsMargins(8, 6, 8, 6)
        fbl.setSpacing(4)
        self.fb_lbl = QLabel("")
        self.fb_lbl.setWordWrap(True)
        self.fb_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.fb_lbl.setStyleSheet("color:#b91c1c;font-size:12px;")
        fbl.addWidget(self.fb_lbl)
        self.fb_imgs = QListWidget()
        _style_thumb_list(self.fb_imgs, 120, 84)
        self.fb_imgs.setMinimumHeight(124)
        self.fb_imgs.setMaximumHeight(134)
        self.fb_imgs.itemDoubleClicked.connect(self._open_fb_image)
        fbl.addWidget(self.fb_imgs)
        self.fb_box.setVisible(False)
        lay.addWidget(self.fb_box)

        bar = QHBoxLayout()
        self.submit_btn = QPushButton("提交交付")
        self.submit_btn.setMinimumHeight(38)
        self.submit_btn.setMinimumWidth(260)
        self.submit_btn.clicked.connect(self.submit)
        bar.addWidget(self.submit_btn)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setMaximumWidth(280)
        bar.addWidget(self.progress)
        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("muted")
        bar.addWidget(self.status_lbl, 1)
        lay.addLayout(bar)

        self._hist_box = QGroupBox("我的交付记录（返修请点卡片『返修』，双击卡片看片）")
        hl = QVBoxLayout(self._hist_box)
        hl.setContentsMargins(8, 8, 8, 8)
        hbar = QHBoxLayout()
        self.hist_hint = QLabel("")
        self.hist_hint.setObjectName("muted")
        hbar.addWidget(self.hist_hint, 1)
        self.hist_search = QLineEdit()
        self.hist_search.setPlaceholderText("搜索交付记录：单号 / 客户群 / 成片名 / 状态 / 备注…")
        self.hist_search.setClearButtonEnabled(True)
        self.hist_search.setFixedWidth(230)
        self.hist_search.setToolTip("在当前「我的交付记录」里搜索（空格分隔多个关键词需全部命中）")
        self.hist_search.textChanged.connect(self._on_hist_search_changed)
        hbar.addWidget(self.hist_search)
        b_win = QPushButton("独立窗口")
        b_win.setObjectName("ghost")
        b_win.setToolTip("把「我的交付记录」弹出为独立窗口：卡片墙，可放大 / 最大化，带搜索栏，双击卡片看片")
        b_win.clicked.connect(self._open_hist_window)
        hbar.addWidget(b_win)
        b_ref = QPushButton("刷新记录")
        b_ref.setObjectName("ghost")
        b_ref.clicked.connect(self.refresh_orders)
        hbar.addWidget(b_ref)
        hl.addLayout(hbar)
        # 上下拖动边界（无横线，交互同任务大厅拖动列宽）：拖动改交付记录卡片墙高度；双击恢复默认
        self.hist_edge = VDragEdge(lambda: self.hist_cards.height(), parent=self)
        self.hist_edge.dragged.connect(self._resize_hist)
        self.hist_edge.released.connect(self._save_hist_height)
        self.hist_edge.resetRequested.connect(self._reset_hist_height)
        hl.addWidget(self.hist_edge)
        self.hist_cards = HistoryCardWall(self._thumb_cache, self)
        self.hist_cards.previewRequested.connect(self._preview_order_video)
        self.hist_cards.reviseRequested.connect(self._start_revise)
        self.hist_cards.feedbackRequested.connect(self._show_feedback_by_oid)
        self._hist_h = self._saved_hist_height()
        self.hist_cards.setFixedHeight(self._hist_h)
        hl.addWidget(self.hist_cards)
        lay.addWidget(self._hist_box)

    # ---------------- data loading

    def reload(self):
        role, name = self._user()
        self.owner_combo.blockSignals(True)
        if self.mode == "owner":
            # 号主自剪可选任意号主交付（默认自己）：交付给其他号主时进入对方「待确认」由其确认后锁定
            owners = self.mw.store.owner_names()
            cur = self.owner_combo.currentText()
            self.owner_combo.clear()
            for o in owners:
                self.owner_combo.addItem(o)
            if cur in owners:
                self.owner_combo.setCurrentText(cur)
            elif name in owners:
                self.owner_combo.setCurrentText(name)
            elif owners:
                self.owner_combo.setCurrentIndex(0)
            self.owner_combo.setEnabled(True)
        else:
            # 剪辑师可选任意号主交片：全部列出，默认选自己所属的号主（editor_owners 第一个）
            owners = self.mw.store.owner_names()
            cur = self.owner_combo.currentText()
            bound = self.mw.store.editor_owners(name)
            self.owner_combo.clear()
            for o in owners:
                self.owner_combo.addItem(o)
            if cur in owners:
                self.owner_combo.setCurrentText(cur)
            elif bound and bound[0] in owners:
                self.owner_combo.setCurrentText(bound[0])
            elif name in owners:
                self.owner_combo.setCurrentText(name)
            self.owner_combo.setEnabled(True)
        self.owner_combo.blockSignals(False)
        self._groups_expanded = False
        self._last_group_text = ""
        self._refresh_groups_async(prefer_text="")
        self.refresh_orders()
        self._ui_ready = True

    def showEvent(self, ev):
        super().showEvent(ev)
        # 切回交付页：立即用内存缓存显示，旧了再后台静默刷新，不阻塞界面
        if self._ui_ready:
            try:
                self._refresh_groups_async()
            except Exception:
                pass
            try:
                if time.time() - self._orders_ts > 12:
                    self.refresh_orders()
            except Exception:
                pass

    def _scan_group_rows(self, owner, editor_name=""):
        """从共享盘任务目录名里收集客户群（含归并键与完整客群名、日期目录信息）。"""
        try:
            rows = library.scan_groups(self.mw.store, owner=owner, editor=editor_name)
        except Exception:
            rows = []
        return [r for r in rows if (r.get("groupKey") or "").strip()]

    def _scan_group_keys(self, owner, editor_name=""):
        """从共享盘任务目录名里收集客户群（兜底：老任务/手工括号名不依赖系统领取记录）。"""
        return [(r.get("groupKey") or "").strip() for r in self._scan_group_rows(owner, editor_name)]

    @staticmethod
    def _is_fold_text(text):
        t = (text or "").strip()
        return t.startswith("▸ 展开显示") or t.startswith("▾ 收起")

    def _resolve_group_key(self, text):
        """把下拉/手输的显示名（完整客群名或归并词）解析成内部归并键。"""
        t = (text or "").strip()
        if not t or self._is_fold_text(t):
            return ""
        if t in self._display_to_key:
            return self._display_to_key[t]
        if t in self._known_keys:
            return t
        name = naming.customer_group_name(t)
        k = naming.customer_group_key(name)
        if k:
            if k in self._known_keys:
                return k
            try:
                rk = naming.resolve_group_key(self._groups_map(), "", k, name, False)
                if rk:
                    k = rk
            except Exception:
                pass
            return k
        return t

    def _collect_groups_data(self, owner, name):
        """后台线程读取：groups.json + 本人已领记录 + 共享盘客群扫描（一次网络扫描，缓存复用）。

        剪辑师端与号主自剪页一致：都会读「本人领取记录」与「共享盘中括号为本人」的任务目录，
        用于把当日领取（含在共享盘里手动改名的领取）的客群排在最前。
        """
        try:
            groups = self.mw.store.load_groups().get("groups", {})
        except Exception:
            groups = {}
        try:
            claimed = self.mw.store.editor_claimed_groups(name)
        except Exception:
            claimed = []
        claims_all = [c for c in claimed if (c.get("owner") or "") in ("", owner)]
        scan_mine = self._scan_group_rows(owner, name)
        scan_all = self._scan_group_rows(owner, "")
        return {
            "owner": owner, "editor": name, "mode": self.mode,
            "groups": groups, "claims_all": claims_all,
            "scan_editor": scan_mine, "scan_all": scan_all,
        }

    def _show_groups_loading(self, owner):
        self._mine_groups = []
        self._rest_groups = []
        self._display_to_key = {}
        self._key_to_display = {}
        self._known_keys = set()
        self._claimed_map = {}
        self._last_group_text = ""
        self._rows_owner = owner
        self.auto_hint.setText("正在读取客户群列表…")
        self._refresh_file_table()

    def _refresh_groups_async(self, prefer_text=None, force=False):
        """交付页客户群列表：先用内存缓存瞬间显示，过期/强制时后台线程刷新后静默更新。"""
        owner = self.owner_combo.currentText().strip()
        role, name = self._user()
        cache = self._groups_cache.get(owner)
        now = time.time()
        if cache and not force and now - cache[0] <= self._groups_cache_ttl:
            self._apply_groups_data(cache[1], prefer_text)
            return
        if cache:
            self._apply_groups_data(cache[1], prefer_text)
        else:
            self._show_groups_loading(owner)
        if self._groups_worker is not None and self._groups_worker.isRunning():
            self._pending_groups = (owner, name, prefer_text)
            return
        self._pending_groups = None
        w = FnWorker(lambda progress, msg: self._collect_groups_data(owner, name))
        w.ok.connect(lambda data, o=owner: self._on_groups_loaded(o, data))
        w.fail.connect(lambda err, o=owner: self._on_groups_failed(o, err))
        self._groups_worker = w
        w.start()

    def _on_groups_loaded(self, owner, data):
        try:
            self._groups_cache[owner] = (time.time(), data)
            self._groups_worker = None
            if owner == self.owner_combo.currentText().strip():
                self._apply_groups_data(data, None)
            pending = self._pending_groups
            self._pending_groups = None
            if pending and pending[0] == self.owner_combo.currentText().strip():
                self._refresh_groups_async(prefer_text=pending[2], force=True)
        except RuntimeError:
            pass

    def _on_groups_failed(self, owner, err):
        try:
            self._groups_worker = None
            pending = self._pending_groups
            self._pending_groups = None
            if owner == self.owner_combo.currentText().strip():
                if not self._known_keys:
                    self.auto_hint.setText(f"读取客户群失败：{err}")
            if pending and pending[0] == self.owner_combo.currentText().strip():
                self._refresh_groups_async(prefer_text=pending[2], force=True)
        except RuntimeError:
            pass

    def _apply_groups_data(self, data, prefer_text=None):
        owner = data.get("owner") or self.owner_combo.currentText().strip()
        groups = data.get("groups") or {}
        claims_all = data.get("claims_all") or []
        scan_editor = data.get("scan_editor") or []
        scan_all = data.get("scan_all") or []
        owner_changed = (owner != self._rows_owner)
        self._rows_owner = owner

        def full_of(k, fallback=""):
            g = groups.get(k) or {}
            return (g.get("name") or "").strip() or (fallback or "").strip() or k

        all_owner = []
        seen_owner = set()

        def add_owner(k, nm=""):
            k = (k or "").strip()
            if not k or k in seen_owner:
                return
            seen_owner.add(k)
            all_owner.append((k, full_of(k, nm)))

        mine = []
        seen_mine = set()

        def add_mine(k, nm=""):
            k = (k or "").strip()
            if not k or k in seen_mine:
                return
            seen_mine.add(k)
            mine.append((k, full_of(k, nm)))

        self._claimed_map = {}
        if self.mode == "editor":
            for c in claims_all:
                gk = (c.get("groupKey") or "").strip()
                if not gk or gk in self._claimed_map:
                    continue
                cc = dict(c)
                cc["groupName"] = (c.get("groupName") or "").strip() or full_of(gk)
                self._claimed_map[gk] = cc
        for k, g in groups.items():
            if (g.get("owner") or "") in ("", owner):
                add_owner(k, (g.get("name") or "").strip())
        for r in scan_all:
            add_owner(r.get("groupKey"), (r.get("groupName") or "").strip())
        for c in claims_all:
            add_owner(c.get("groupKey"), (c.get("groupName") or "").strip())
        # 当日领取优先（剪辑师端 / 号主自剪页一致）：
        #   ① 软件内领取：领取记录 claimedAt 在今天；
        #   ② 共享盘里当日手动领取：括号是本人（scan_editor 已按括号领取人过滤），且
        #      任务目录日期就是今天，或目录/快捷方式当天被改名修改（claimedToday）
        today = date.today()
        today_iso = today.isoformat()
        for c in claims_all:
            ca = str(c.get("claimedAt") or "").strip()
            if ca[:10] != today_iso:
                continue
            gk = (c.get("groupKey") or "").strip()
            add_mine(gk, (c.get("groupName") or "").strip() or full_of(gk))
        for r in scan_editor:
            _manual_today = bool(r.get("claimedToday"))
            try:
                mm = int(r.get("month") or 0)
                dd = int(r.get("day") or 0)
            except Exception:
                mm, dd = 0, 0
            if _manual_today or (mm == today.month and dd == today.day):
                add_mine(r.get("groupKey"), (r.get("groupName") or "").strip())

        self._display_to_key = {}
        self._key_to_display = {}
        for k, n in mine:
            self._key_to_display[k] = n
        for k, n in all_owner:
            self._key_to_display.setdefault(k, n)
        for k, n in all_owner + mine:
            if n:
                self._display_to_key[n] = k
        self._known_keys = set(seen_owner) | set(seen_mine) | set(self._claimed_map)
        self._mine_groups = mine
        mine_keys = {k for k, _n in mine}
        self._rest_groups = [(k, n) for k, n in all_owner if k not in mine_keys]
        if prefer_text:
            self._default_group_text = prefer_text.strip()
        elif owner_changed:
            self._default_group_text = ""
        if owner_changed:
            for row in self.rows:
                row["group"] = ""
                row["contract"] = ""
        self.auto_hint.setText(
            "客户群请在每个视频行的『客户群』列选择或直接输入（当日领取优先，其余折叠在底部）")
        self._refresh_file_table()

    def _reload_groups(self, prefer_text=None):
        """同步重载客户群（兼容旧调用；走缓存/单次扫描）。界面路径用 _refresh_groups_async。"""
        owner = self.owner_combo.currentText().strip()
        role, name = self._user()
        data = self._collect_groups_data(owner, name)
        self._groups_cache[owner] = (time.time(), data)
        self._apply_groups_data(data, prefer_text)

    def _groups_map(self):
        """优先用已缓存的 groups.json 内容（避免每次切换客户群都走网络读文件）。"""
        owner = self.owner_combo.currentText().strip()
        data = self._groups_cache.get(owner)
        if data and isinstance(data[1].get("groups"), dict):
            return data[1]["groups"]
        try:
            return self.mw.store.load_groups().get("groups", {})
        except Exception:
            return {}

    @staticmethod
    def _find_in_groups(gmap, key, cid):
        g = gmap.get(key) or {}
        for c in (g.get("contracts") or []):
            if c.get("id") == cid:
                return c
        return None

    # ---------------- 行内客户群 / 合同

    def _shown_group_pairs(self):
        base = list(self._mine_groups)
        if self._groups_expanded:
            base += list(self._rest_groups)
        return base

    def _fill_group_combo(self, cb, text):
        cb.blockSignals(True)
        cb.clear()
        for k, n in self._shown_group_pairs():
            cb.addItem(n, k)
        if self._rest_groups:
            if self._groups_expanded:
                cb.addItem(f"▾ 收起，只看今日领取的客户群（{len(self._mine_groups)} 个）", "__unfold__")
            else:
                cb.addItem(f"▸ 展开显示「{self._rows_owner}」其余客户群（{len(self._rest_groups)} 个）", "__fold__")
        text = (text or "").strip()
        if text:
            idx = cb.findText(text)
            if idx >= 0 and cb.itemData(idx) not in ("__fold__", "__unfold__"):
                cb.setCurrentIndex(idx)
            else:
                cb.setCurrentIndex(-1)
                cb.setEditText(text)
        else:
            cb.setCurrentIndex(-1)
            cb.setEditText("")
        try:
            cb.lineEdit().setCursorPosition(0)
        except Exception:
            pass
        cb.blockSignals(False)

    def _make_group_combo(self, idx, text):
        cb = NoWheelComboBox()
        cb.setEditable(True)
        cb.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        cb.setMinimumWidth(140)
        cb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        cb.setPlaceholderText("选择或输入客户群")
        cb.setMaxVisibleItems(18)
        self._fill_group_combo(cb, text)
        cb.activated.connect(lambda i, row_i=idx, c=cb: self._on_row_group_activated(row_i, i, c))
        try:
            cb.lineEdit().editingFinished.connect(lambda row_i=idx, c=cb: self._on_row_group_edited(row_i, c))
        except Exception:
            pass
        return cb

    def _on_row_group_activated(self, idx, act_idx, cb):
        try:
            data = cb.itemData(act_idx)
        except Exception:
            data = None
        if data in ("__fold__", "__unfold__"):
            self._groups_expanded = (data == "__fold__")
            prev_texts = [r.get("group", "") for r in self.rows]
            self._refresh_file_table()
            for i, txt in enumerate(prev_texts):
                if i < self.file_table.rowCount():
                    w = self.file_table.cellWidget(i, 2)
                    if isinstance(w, QComboBox):
                        self._fill_group_combo(w, txt)
            return
        self._on_row_group_text(idx, cb.currentText())

    def _on_row_group_edited(self, idx, cb):
        self._on_row_group_text(idx, cb.currentText())

    def _on_row_group_text(self, idx, text):
        if not (0 <= idx < len(self.rows)):
            return
        text = (text or "").strip()
        if self._is_fold_text(text):
            return
        row = self.rows[idx]
        if (row.get("group") or "") == text:
            return
        row["group"] = text
        row["contract"] = ""
        if text:
            self._default_group_text = text
            self._last_group_text = text
        self._refresh_row_info(idx, reset_contract=True)

    def _on_row_contract_changed(self, idx, combo):
        if 0 <= idx < len(self.rows):
            self.rows[idx]["contract"] = combo.currentData() or ""

    def _row_group_info(self, row):
        info = {"key": "", "gname": "", "contract": "__auto__", "hint": "请选择客户群", "title": "请选择客户群"}
        display = (row.get("group") or "").strip()
        if not display or self._is_fold_text(display):
            return info
        if self.type_combo.currentIndex() == 1 and self.rev_combo.currentData():
            oid = self.rev_combo.currentData()
            o = next((x for x in self.orders_cache if x["orderId"] == oid), None)
            if o:
                c = self._find_in_groups(self._groups_map(), o["groupKey"], o.get("contractId") or "")
                lab = (c.get("label") if c else "") or "原合同"
                if c and c.get("isRepurchase"):
                    lab += " · 复购"
                info["hint"] = "返修沿用原单"
                info["title"] = f"返修：沿用原单期次「{lab}」（不新增条数）"
                return info
        key = self._resolve_group_key(display)
        if not key:
            return info
        gname = self._key_to_display.get(key) or naming.customer_group_name(display) or display
        info["key"] = key
        info["gname"] = gname
        if self.mode == "editor":
            cl = self._claimed_map.get(key) or {}
            cid = cl.get("contractId") or ""
            gmap = self._groups_map()
            c = self._find_in_groups(gmap, key, cid) if cid else None
            from_claim = bool(c)
            if c is None:
                contracts = list((gmap.get(key) or {}).get("contracts") or [])
                if contracts:
                    c = contracts[-1]
            if c is not None:
                info["contract"] = c.get("id") or ""
                label = c.get("label") or "合同"
                extra = " · 复购" if c.get("isRepurchase") else ""
                src = "按你领取的任务识别" if from_claim else "现有最新一期"
                info["hint"] = f"{label}{extra}（{src}）"
                info["title"] = f"自动归入：{gname} · {label}{extra}（{src}）"
            else:
                info["contract"] = "__auto__"
                info["hint"] = "新客群 · 提交时建首单"
                info["title"] = f"新客户群「{gname}」：提交时自动建『首单』合同"
        else:
            info["hint"] = ""
            info["title"] = ""
        return info

    def _make_info_widget(self, idx):
        row = self.rows[idx]
        if self.mode == "editor":
            info = self._row_group_info(row)
            lbl = QLabel(info["hint"])
            lbl.setObjectName("muted")
            lbl.setWordWrap(True)
            lbl.setToolTip(info["title"])
            lbl.setContentsMargins(4, 0, 4, 0)
            return lbl
        combo = NoWheelComboBox()
        combo.setMinimumWidth(150)
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        info = self._row_group_info(row)
        key = info["key"]
        is_rev = self.type_combo.currentIndex() == 1
        oid = self.rev_combo.currentData() if is_rev else None
        if is_rev and oid:
            o = next((x for x in self.orders_cache if x["orderId"] == oid), None)
            if o:
                c = self._find_in_groups(self._groups_map(), o["groupKey"], o.get("contractId") or "")
                lab = (c.get("label") if c else "") or "原合同"
                if c and c.get("isRepurchase"):
                    lab += " · 复购"
                combo.addItem(f"（沿用原单）{lab}", o.get("contractId") or "")
                combo.setEnabled(False)
                row["contract"] = o.get("contractId") or ""
        elif not key:
            combo.addItem("（请先选择客户群）", "__auto__")
            combo.setEnabled(False)
        else:
            g = self._groups_map().get(key) or {}
            contracts = list(g.get("contracts") or [])
            if contracts:
                for c in contracts:
                    lab = c.get("label", "")
                    txt = f"{lab} · {c.get('startedOn', '')} · {c.get('period', '') or '期未填'}"
                    combo.addItem(txt, c["id"])
                combo.addItem("＋ 新建复购 / 新一期合同（客户复购选这个）", "__new__")
                want = row.get("contract") or ""
                j = combo.findData(want) if want else -1
                if j < 0:
                    j = max(len(contracts) - 1, 0)
                    row["contract"] = combo.itemData(j)
                combo.setCurrentIndex(j)
            else:
                combo.addItem("（新客户群：提交时自动建『首单』合同）", "__auto__")
                combo.setCurrentIndex(0)
                row["contract"] = "__auto__"
            combo.setEnabled(not is_rev)
        combo.currentIndexChanged.connect(lambda _i, r=idx, c=combo: self._on_row_contract_changed(r, c))
        return combo

    def _refresh_row_info(self, idx, reset_contract=False):
        if not (0 <= idx < len(self.rows)):
            return
        if reset_contract:
            self.rows[idx]["contract"] = ""
        if self.mode == "editor":
            info = self._row_group_info(self.rows[idx])
            w = self.file_table.cellWidget(idx, 3)
            if isinstance(w, QLabel):
                w.setText(info["hint"])
                w.setToolTip(info["title"])
                return
        self.file_table.setCellWidget(idx, 3, self._make_info_widget(idx))

    def _reload_contracts(self):
        for idx in range(len(self.rows)):
            self._refresh_row_info(idx)

    def _on_owner_changed(self, *_):
        self._groups_expanded = False
        self._last_group_text = ""
        self._default_group_text = ""
        for row in self.rows:
            row["group"] = ""
            row["contract"] = ""
        self._refresh_groups_async(prefer_text="")
        self._reload_rev_combo()

    def _sync_rev_visibility(self):
        """只有交付类型=返修时才显示『返修原单』标签与下拉；新单时完全隐藏。"""
        is_rev = self.type_combo.currentIndex() == 1
        if hasattr(self, "rev_lbl"):
            self.rev_lbl.setVisible(is_rev)
        self.rev_combo.setVisible(is_rev)
        self.rev_combo.setEnabled(is_rev)

    def _on_type_changed(self, idx):
        is_rev = idx == 1
        self._sync_rev_visibility()
        self.owner_combo.setEnabled(not is_rev)
        if is_rev:
            self._reload_rev_combo()
        self._refresh_fb_panel()
        self._refresh_file_table()

    def _refresh_fb_panel(self):
        """返修模式下显示所选原单的号主反馈（文字+截图）；新单/无反馈时隐藏。"""
        try:
            box = getattr(self, "fb_box", None)
            if box is None:
                return
            is_rev = self.type_combo.currentIndex() == 1
            oid = self.rev_combo.currentData() if is_rev else None
            o = next((x for x in self.orders_cache if x.get("orderId") == oid), None) if oid else None
            notes = (o or {}).get("feedbackNotes") or []
            imgs = (o or {}).get("feedbackImages") or []
            reason = ((o or {}).get("returnReason") or "").strip()
            if not o or (not notes and not imgs and not reason and o.get("status") != "returned"):
                box.setVisible(False)
                return
            kind = "返修" if o.get("returnedKind") == "rework" else "退回"
            lines = []
            if notes:
                lines.append(f"{kind}修改点（{o.get('orderId', '')} · V{o.get('version', '')}）：")
                lines += [f"  {n.get('time') or '--:--'}  {n.get('text') or ''}".rstrip() for n in notes]
            elif reason:
                lines.append(f"{kind}原因：{reason}")
            if imgs:
                lines.append(f"反馈截图 {len(imgs)} 张（双击下方缩略图查看完整截图）：")
            self.fb_lbl.setText("\n".join(lines))
            self.fb_imgs.clear()
            for p in imgs:
                self.fb_imgs.addItem(_make_thumb_item(p, 120, 84))
            self.fb_imgs.setVisible(bool(imgs))
            box.setVisible(True)
        except RuntimeError:
            pass

    def _open_fb_image(self, item):
        _open_image_path(self, item.data(Qt.ItemDataRole.UserRole) if item else "")

    def _reload_rev_combo(self):
        role, name = self._user()
        self.rev_combo.blockSignals(True)
        self.rev_combo.clear()
        for o in self.orders_cache:
            if self.mode == "editor":
                if o["editor"] != name or o["source"] == "owner_self":
                    continue
            else:
                # 号主自剪按提交人（editor）取单：交付给其他号主的单仍留在自己的交付记录/返修下拉里
                if (o.get("editor") or o.get("owner")) != name or o["source"] != "owner_self":
                    continue
            t = (o.get("lockedAt") or o.get("submittedAt") or "")[:16].replace("T", " ")
            vname = order_video_name(o) or "（未记录文件名）"
            _note = (o.get("note") or "").strip()
            # 同一客群可能有多条成片/多张单：单号、成片原名、备注、时间都要能区分
            self.rev_combo.addItem(
                f"{order_group_name(o)} · 成片：{vname}"
                + (f"（备注：{_note[:24]}）" if _note else "")
                + f" · V{o['version']} · {o['tier']} {billing.fmt_count(o['count'])}条 · {o['statusText']}"
                f" · {t} · {o['orderId']}",
                o["orderId"],
            )
            _tip = (f"单号：{o['orderId']}\n客户群：{order_group_name(o)}\n"
                    f"成片原名：{vname}\n共享盘成片：{o.get('filePath') or '（无）'}\n"
                    f"V{o['version']} · {o['tier']} {billing.fmt_count(o['count'])}条 · {o['statusText']} · {t}\n"
                    f"时长：{billing.fmt_duration(float(o.get('durationSec') or 0))}"
                    + (f"\n备注：{_note}" if _note else "")
                    + (f"\n退回/返修原因：{o.get('returnReason')}" if o.get("returnReason") else ""))
            self.rev_combo.setItemData(self.rev_combo.count() - 1, _tip,
                                       Qt.ItemDataRole.ToolTipRole)
        self.rev_combo.blockSignals(False)
        self._refresh_fb_panel()

    def _preview_order_video(self, oid):
        """用系统默认播放器打开该交付单的最新成片（交付记录双击预览）。"""
        o = next((x for x in self.orders_cache if x.get("orderId") == oid), None)
        if not o:
            Toast.warn(self, "无法预览", f"找不到交付单：{oid or '（空）'}")
            return False
        fp = (o.get("filePath") or "").strip()
        if not fp or not Path(fp).is_file():
            Toast.warn(self, "无法预览", "成片文件不存在（可能已被清理）：\n" + (fp or "（无路径）"))
            return False
        try:
            os.startfile(fp)
            try:
                self.mw.statusBar().showMessage(
                    f"已打开成片：{order_video_name(o) or Path(fp).name}（{oid}）", 6000)
            except Exception:
                pass
            return True
        except Exception as e:
            Toast.warn(self, "无法预览", f"调用系统播放器失败：{e}\n\n文件：{fp}")
            return False

    # ---------------- 我的交付记录：搜索 / 7 天自动清理 / 拉高 / 独立窗口

    def _hist_days(self) -> int:
        try:
            d = int(self.mw.cfg.get("deliver_history_days", HIST_DEFAULT_DAYS) or HIST_DEFAULT_DAYS)
        except Exception:
            d = HIST_DEFAULT_DAYS
        return max(1, min(365, d))

    def _hist_keep(self, o: dict) -> bool:
        """交付记录窗口只保留最近 N 天（默认 7 天），超期记录自动从窗口清理。

        只影响本窗口显示（以及独立窗口）；共享盘台账/统计/已锁定数据不删除。
        """
        ts = _order_hist_ts(o)
        if not ts:
            return True
        try:
            dt = datetime.fromisoformat(ts[:19])
        except Exception:
            return True
        return dt >= datetime.now() - timedelta(days=self._hist_days())

    @staticmethod
    def _hist_match(o: dict, kw: str) -> bool:
        """搜索匹配：单号 / 客户群 / 成片文件名 / 档位 / 状态 / 来源 / 备注 / 反馈 / 时间等。"""
        kws = [w for w in (kw or "").strip().lower().split() if w]
        if not kws:
            return True
        parts = [
            str(o.get("orderId") or ""), order_group_name(o), order_video_name(o),
            Path(str(o.get("filePath") or "")).name,
            str(o.get("tier") or ""), str(o.get("statusText") or ""),
            "号主自剪" if o.get("source") == "owner_self" else "剪辑交付",
            str(o.get("editor") or ""), str(o.get("owner") or ""),
            str(o.get("note") or ""), str(o.get("returnReason") or ""),
            f"V{o.get('version')}", f"{billing.fmt_count(o.get('count'))}条",
            str(o.get("submittedAt") or ""), str(o.get("lockedAt") or ""), str(o.get("returnedAt") or ""),
        ]
        for n in (o.get("feedbackNotes") or []):
            try:
                parts.append(str(n.get("text") or ""))
            except Exception:
                pass
        for fp in (o.get("feedbackImages") or []):
            try:
                parts.append(Path(str(fp)).name)
            except Exception:
                pass
        hay = " ".join(parts).lower()
        return all(w in hay for w in kws)

    def _hist_filtered(self, kw=""):
        return [o for o in self._hist_all if self._hist_keep(o) and self._hist_match(o, kw)]

    def _hist_hint_text(self, kw, n_rows, kept):
        days = self._hist_days()
        if not self._hist_all:
            return "暂无交付记录"
        if not kept:
            return f"近 {days} 天暂无交付记录（更早的记录已自动清理，台账统计不受影响）"
        if kw:
            return (f"搜索「{kw}」：命中 {n_rows} / {kept} 单（近 {days} 天；超期自动清理；双击某行直接查看成片）")
        return f"共 {n_rows} 单（近 {days} 天记录，超期自动清理；双击某行直接查看成片）"

    def _saved_hist_height(self):
        try:
            h = int(self.mw.cfg.get("deliver_history_height", HIST_DEFAULT_HEIGHT) or HIST_DEFAULT_HEIGHT)
        except Exception:
            h = HIST_DEFAULT_HEIGHT
        if h < 300:      # 旧版表格高度（260 等）不适合卡片墙，按卡片默认高度显示
            h = HIST_DEFAULT_HEIGHT
        return max(HIST_MIN_H, min(HIST_MAX_H, h))

    def _resize_hist(self, h):
        h = max(HIST_MIN_H, min(HIST_MAX_H, int(h)))
        self._hist_h = h
        try:
            self.hist_cards.setFixedHeight(h)
        except Exception:
            pass

    def _save_hist_height(self):
        try:
            self.mw.cfg["deliver_history_height"] = int(self._hist_h)
            appcfg.save_config(self.mw.cfg)
        except Exception:
            pass

    def _reset_hist_height(self):
        """双击拖动边界：恢复默认高度。"""
        self._hist_h = HIST_DEFAULT_HEIGHT
        try:
            self.hist_cards.setFixedHeight(HIST_DEFAULT_HEIGHT)
        except Exception:
            pass
        try:
            self.mw.cfg.pop("deliver_history_height", None)
            appcfg.save_config(self.mw.cfg, drop_keys=("deliver_history_height",))
        except Exception:
            pass
        try:
            self.mw.statusBar().showMessage("交付记录卡片墙高度已恢复默认", 4000)
        except Exception:
            pass

    def _on_hist_search_changed(self, *_):
        self._refresh_hist_views()

    def _refresh_hist_views(self):
        kw = self.hist_search.text().strip() if hasattr(self, "hist_search") else ""
        rows = self._hist_filtered(kw)
        self._fill_hist_into(self.hist_cards, rows)
        kept = sum(1 for o in self._hist_all if self._hist_keep(o))
        self.hist_hint.setText(self._hist_hint_text(kw, len(rows), kept))
        self._sync_hist_window()

    def _open_hist_window(self):
        """把「我的交付记录」弹出为独立窗口（可最大化/拉高，带搜索栏）。"""
        try:
            w = self._hist_win
            if w is not None:
                try:
                    w.showNormal()
                    w.show()
                    w.raise_()
                    w.activateWindow()
                    w.reload()
                    return
                except RuntimeError:
                    self._hist_win = None
            w = DeliverHistoryWindow(self)
            self._hist_win = w
            w.show()
            w.raise_()
            w.activateWindow()
            w.reload()
        except Exception as e:
            Toast.warn(self, "无法打开独立窗口", str(e))

    def _sync_hist_window(self):
        w = getattr(self, "_hist_win", None)
        if w is None:
            return
        try:
            w.reload()
        except RuntimeError:
            self._hist_win = None

    def refresh_orders(self):
        """后台读取交付记录，不阻塞界面（含全部订单目录的网络 I/O）。"""
        if self._orders_worker is not None and self._orders_worker.isRunning():
            self._orders_pending = True
            return
        self._orders_pending = False
        self._orders_ts = time.time()
        self.hist_hint.setText("正在读取交付记录…")
        feed = self.mw._order_feed()
        w = FnWorker(lambda progress, msg: feed.refresh())
        w.ok.connect(self._on_orders_loaded)
        w.fail.connect(self._on_orders_failed)
        self._orders_worker = w
        w.start()

    def _on_orders_loaded(self, orders):
        try:
            self._orders_worker = None
            role, name = self._user()
            if self.mode == "editor":
                mine = [o for o in orders if o["editor"] == name and o["source"] != "owner_self"]
            else:
                # 号主自剪按提交人（editor）取单：交付给其他号主的单仍显示在自己的交付记录里
                mine = [o for o in orders if (o.get("editor") or o.get("owner")) == name
                        and o["source"] == "owner_self"]
            mine.sort(key=lambda o: (o.get("submittedAt") or ""), reverse=True)
            self.orders_cache = mine
            fp = tuple((
                o.get("orderId"), o.get("status"), o.get("version"), o.get("tier"), o.get("count"),
                o.get("durationSec"), o.get("source"), o.get("groupKey"), order_group_name(o),
                o.get("submittedAt"), o.get("lockedAt"), o.get("returnReason"), o.get("statusText"),
                o.get("returnedKind"),
                tuple((n.get("time"), n.get("text")) for n in (o.get("feedbackNotes") or [])),
                tuple(o.get("feedbackImages") or []),
            ) for o in mine)
            unchanged = (fp == self._hist_fp)
            self._hist_fp = fp
            if not unchanged:
                self._reload_rev_combo()
                if self.type_combo.currentIndex() == 1:
                    self._reload_contracts()
                self._fill_hist(mine)
            else:
                self._refresh_hist_views()
            if self._orders_pending:
                self._orders_pending = False
                self.refresh_orders()
        except RuntimeError:
            pass

    def _on_orders_failed(self, err):
        try:
            self._orders_worker = None
            self.status_lbl.setText(f"读取交付记录失败：{err}")
            self.hist_hint.setText("读取交付记录失败")
        except RuntimeError:
            pass

    def _fill_hist(self, mine):
        self._hist_all = list(mine or [])
        self._refresh_hist_views()

    def _fill_hist_into(self, wall, mine):
        """把交付记录写进卡片墙（主页面与独立窗口共用）。"""
        rows = list(mine or [])
        try:
            wall.set_rows(rows)
        except Exception:
            pass

    def _show_feedback(self, o):
        try:
            dlg = FeedbackDetailDialog(self, o)
            dlg.exec()
        except Exception as e:
            Toast.warn(self, "反馈详情", str(e))

    def _show_feedback_by_oid(self, oid):
        o = next((x for x in self._hist_all if (x.get("orderId") or "") == oid), None)
        if o is None:
            o = next((x for x in self.orders_cache if (x.get("orderId") or "") == oid), None)
        if o is None:
            return
        self._show_feedback(o)

    def _start_revise(self, oid):
        self.type_combo.setCurrentIndex(1)
        idx = self.rev_combo.findData(oid)
        if idx >= 0:
            self.rev_combo.setCurrentIndex(idx)
        self._refresh_fb_panel()
        self.type_combo.setFocus()
        try:
            if self._hist_win is not None:
                self.mw._show_window()
        except Exception:
            pass

    # ---------------- file rows

    def _on_drop(self, tier, files):
        bad = []
        existing = {r["path"] for r in self.rows}
        for f in files:
            p = Path(f)
            if not p.is_file():
                continue
            if str(p) in existing:
                continue
            if p.suffix.lower() not in library.VIDEO_EXTS:
                bad.append(p.name)
                continue
            dur = library.probe_duration(p)
            if dur <= 0:
                bad.append(p.name + "（读不出时长）")
                continue
            self.rows.append({
                "path": str(p), "name": p.name, "tier": tier, "duration": dur,
                "count": billing.count_for(tier, dur), "size": p.stat().st_size,
                "group": self._default_group_text or "", "contract": "",
            })
            existing.add(str(p))
        self._refresh_file_table()
        if bad:
            Toast.warn(self, "部分文件未加入", "以下文件不是视频或读不出时长：\n" + "\n".join(bad))

    def _clear_files(self):
        self.rows = []
        self._refresh_file_table()

    def _refresh_file_table(self):
        t = self.file_table
        t.setRowCount(0)
        is_rev = self.type_combo.currentIndex() == 1
        for r, row in enumerate(self.rows):
            t.insertRow(r)
            fi = mk_item(row["name"], bold=True)
            fi.setToolTip(row["path"])
            t.setItem(r, 0, fi)
            cb = NoWheelComboBox()
            cb.addItems(list(billing.TIERS))
            cb.setCurrentText(row["tier"])
            cb.currentTextChanged.connect(lambda text, idx=r: self._on_tier_change(idx, text))
            t.setCellWidget(r, 1, cb)
            gcb = self._make_group_combo(r, row.get("group", ""))
            if is_rev:
                gcb.setEnabled(False)
                gcb.setToolTip("返修沿用原单客户群，不再单独选择")
            t.setCellWidget(r, 2, gcb)
            t.setCellWidget(r, 3, self._make_info_widget(r))
            t.setItem(r, 4, mk_item(billing.fmt_duration(row["duration"])))
            t.setItem(r, 5, mk_item(i18n.tr(f"{billing.fmt_count(row['count'])} 条"), bold=True, align=Qt.AlignmentFlag.AlignCenter))
            t.setItem(r, 6, mk_item(human_size(row["size"]), color=C_GRAY))
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(4, 2, 4, 2)
            b = QPushButton("移除")
            b.setObjectName("ghost")
            b.clicked.connect(lambda _=False, idx=r: self._remove_row(idx))
            h.addWidget(b)
            h.addStretch(1)
            t.setCellWidget(r, 7, w)
        finish_cols(t, 280)
        t.setColumnWidth(0, max(180, min(t.columnWidth(0), 400)))
        t.setColumnWidth(2, max(160, min(t.columnWidth(2), 320)))
        t.setColumnWidth(3, max(150, min(t.columnWidth(3), 300)))
        self._update_summary()

    def _on_tier_change(self, idx, text):
        if 0 <= idx < len(self.rows):
            row = self.rows[idx]
            if row["tier"] != text:
                row["tier"] = text
                row["count"] = billing.count_for(text, row["duration"])
                it = self.file_table.item(idx, 5)
                if it:
                    it.setText(i18n.tr(f"{billing.fmt_count(row['count'])} 条"))
                self._update_summary()

    def _remove_row(self, idx):
        if 0 <= idx < len(self.rows):
            self.rows.pop(idx)
            self._refresh_file_table()

    def _update_summary(self):
        total = billing.fmt_count(sum(float(r["count"] or 0) for r in self.rows))
        self.sum_lbl.setText(f"共 {len(self.rows)} 个成片 · 合计 {total} 条")
        self.submit_btn.setText(f"提交交付（{len(self.rows)} 个成片 · 合计 {total} 条）")

    # ---------------- submit

    def submit(self):
        if self.worker is not None and self.worker.isRunning():
            return
        if not self.rows:
            Toast.warn(self, "还没有成片", "先把成片拖入上面的高剪 / 中剪 / 普剪窗口。")
            return
        role, name = self._user()
        is_rev = self.type_combo.currentIndex() == 1
        if is_rev:
            oid = self.rev_combo.currentData()
            if not oid:
                Toast.warn(self, "没选原单", "返修必须选择要挂靠的原单。")
                return
            if len(self.rows) != 1:
                Toast.warn(self, "返修一次只能提交 1 个成片", "请只保留 1 个成片再提交返修。")
                return
            rows = [dict(self.rows[0])]
        else:
            owner = self.owner_combo.currentText().strip() or (name if self.mode == "owner" else "")
            if not owner:
                Toast.warn(self, "缺少号主", "请选择要交付给的号主。")
                return
            rows = []
            for idx, row in enumerate(self.rows):
                gcb = self.file_table.cellWidget(idx, 2)
                if isinstance(gcb, QComboBox):
                    typed = (gcb.currentText() or "").strip()
                    if typed and not self._is_fold_text(typed) and typed != (row.get("group") or ""):
                        row["group"] = typed
                        row["contract"] = ""
                        self._refresh_row_info(idx, reset_contract=True)
                display = (row.get("group") or "").strip()
                if self._is_fold_text(display):
                    display = ""
                key = self._resolve_group_key(display) if display else ""
                if not key:
                    self.file_table.selectRow(idx)
                    Toast.warn(self, "缺少客户群",
                               f"第 {idx + 1} 个成片「{row['name']}」还没选择客户群。\n"
                               "请在表格『客户群』列选择已有客群，或直接输入客群名。")
                    return
                info = self._row_group_info(row)
                gname = info.get("gname") or self._key_to_display.get(key) or naming.customer_group_name(display) or key
                contract = ((info.get("contract") or "__auto__") if self.mode == "editor"
                            else (row.get("contract") or "__auto__"))
                r2 = dict(row)
                r2.update({"owner": owner, "key": key, "gname": gname, "contract": contract})
                rows.append(r2)
        note = self.note_edit.text().strip()
        store = self.mw.store
        source = "owner_self" if self.mode == "owner" else "editor"

        def job(progress, msg):
            out = []
            total_files = len(rows)
            for i, row in enumerate(rows, start=1):
                msg(f"正在提交 {i}/{total_files}：{row['name']}")
                prog = lambda d, t, nm="": progress((d, t, nm))
                if is_rev:
                    o = store.submit_revision(oid, row["path"], editor=name,
                                              tier=row["tier"], note=note, progress_cb=prog)
                else:
                    key = row["key"]
                    gname = row.get("gname") or key
                    choice = row.get("contract") or "__auto__"
                    cid = choice if choice not in ("__auto__", "__new__") else ""
                    groups = store.load_groups().get("groups", {})
                    if key not in groups:
                        _, c, _, _ = store.register_contract(key, row["owner"], today_iso(), "", False,
                                                             full_name=gname)
                        cid = c["id"] if c else ""
                    else:
                        if choice == "__new__":
                            _, c, _, _ = store.register_contract(key, row["owner"], today_iso(), "", True,
                                                                 full_name=gname)
                            cid = c["id"] if c else ""
                        elif cid and store.find_contract(key, cid):
                            store.set_group_name(key, gname)
                        else:
                            _, c, _, _ = store.register_contract(key, row["owner"], today_iso(), "", False,
                                                                 full_name=gname)
                            cid = c["id"] if c else ""
                    o = store.submit_new(row["path"], owner=row["owner"], editor=name, source=source,
                                         tier=row["tier"], group_key=key, contract_id=cid,
                                         group_name=gname, note=note, progress_cb=prog)
                out.append(o)
            return out

        self.submit_btn.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.status_lbl.setText("正在提交…")
        self.worker = FnWorker(job)
        self.worker.message.connect(lambda s: self.status_lbl.setText(str(s)))
        self.worker.progress.connect(self._submit_progress)
        self.worker.ok.connect(self._submit_done)
        self.worker.fail.connect(self._submit_fail)
        self.worker.start()

    def _submit_progress(self, payload):
        if isinstance(payload, tuple) and len(payload) == 3:
            done, total, nm = payload
            if total > 0:
                self.progress.setRange(0, 1000)
                self.progress.setValue(int(done * 1000 / total))

    def _submit_done(self, orders):
        self.submit_btn.setEnabled(True)
        self.progress.setVisible(False)
        self.status_lbl.setText(f"已提交 {len(orders)} 个成片")
        lines = []
        for o in orders:
            extra = "已直接锁定" if (o["source"] == "owner_self" and o.get("status") == "locked") else o["statusText"]
            _ow = (f" · 交付号主：{o.get('owner')}" if (self.mode == "owner" and (o.get("owner") or "") != self._user()[1]) else "")
            lines.append(f"{o['orderId']}\n   {order_group_name(o)} · {o['tier']} · {billing.fmt_duration(o['durationSec'])} → {billing.fmt_count(o['count'])} 条 · {extra}{_ow}")
        box = QMessageBox(self)
        box.setWindowTitle("提交成功")
        if self.mode == "editor":
            footer = "\n\n（号主确认后锁定计条；成片已存入共享盘成片目录）"
        elif any(o.get("status") == "pending" for o in orders):
            footer = "\n\n（已提交给所选号主『待确认』：对方确认后锁定计条；来源记为『号主自剪』）"
        else:
            footer = "\n\n（来源记为『号主自剪』，已锁定计条；可到『待确认』页拖出成片发送）"
        box.setText("已提交：\n\n" + "\n".join(lines) + footer)
        box.exec()
        self.rows = []
        self._refresh_file_table()
        self.note_edit.clear()
        if self.type_combo.currentIndex() == 1:
            self.type_combo.setCurrentIndex(0)
        try:
            self._refresh_groups_async(force=True)
        except Exception:
            pass
        self.refresh_orders()

    def _submit_fail(self, err):
        self.submit_btn.setEnabled(True)
        self.progress.setVisible(False)
        self.status_lbl.setText("提交失败")
        Toast.warn(self, "提交失败", err)


# ======================================================================
# 号主确认
# ======================================================================

class DeliverHistoryWindow(QWidget):
    """「我的交付记录」独立窗口：卡片墙，可拉高 / 放大 / 最大化，带搜索栏，双击卡片看片。"""

    def __init__(self, tab):
        super().__init__(None, Qt.WindowType.Window)
        self.tab = tab
        self._kw = ""
        self.setWindowTitle("我的交付记录")
        try:
            self.setWindowIcon(tab.mw.windowIcon())
        except Exception:
            pass
        self.setMinimumSize(860, 480)
        self.resize(1200, 820)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)
        top = QHBoxLayout()
        self.hint = QLabel("")
        self.hint.setObjectName("muted")
        top.addWidget(self.hint, 1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索：单号 / 客户群 / 成片名 / 状态 / 备注…")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(240)
        self.search.setMaximumWidth(360)
        self.search.setToolTip("在交付记录里搜索（空格分隔多个关键词需全部命中）")
        self.search.textChanged.connect(self._on_search)
        top.addWidget(self.search)
        b_ref = QPushButton("刷新记录")
        b_ref.setObjectName("ghost")
        b_ref.clicked.connect(self.tab.refresh_orders)
        top.addWidget(b_ref)
        lay.addLayout(top)
        self.cards = HistoryCardWall(tab._thumb_cache, self)
        self.cards.previewRequested.connect(tab._preview_order_video)
        self.cards.reviseRequested.connect(tab._start_revise)
        self.cards.feedbackRequested.connect(tab._show_feedback_by_oid)
        lay.addWidget(self.cards, 1)

    def _on_search(self, text):
        self._kw = text or ""
        self.reload()

    def reload(self):
        rows = self.tab._hist_filtered(self._kw)
        self.tab._fill_hist_into(self.cards, rows)
        kept = sum(1 for o in self.tab._hist_all if self.tab._hist_keep(o))
        self.hint.setText(self.tab._hist_hint_text(self._kw.strip(), len(rows), kept))



CARD_W = 344          # 卡片基准宽度（实际宽度随窗口浮动，铺满整行）
CARD_GAP = 12         # 卡片间距
CARD_THUMB_H = 156    # 首帧缩略图高度
CARD_MIN_W = 320      # 卡片最小宽度
CARD_MAX_W = 460      # 卡片最大宽度


class CardScrollArea(QScrollArea):
    """带尺寸变化信号的滚动区（卡片墙按可用宽度自适应每行卡片数）。"""

    resized = Signal()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        try:
            self.resized.emit()
        except Exception:
            pass


class CountAdjustDialog(QDialog):
    """人工调条 / 修改次数判定窗口：修改满 3 次按规则建议 +1（满 4 次 +2、满 5 次 +3…），支持 ±1 纠错与「判定不加条」。"""

    def __init__(self, parent, order, for_confirm=False):
        super().__init__(parent)
        self._o = order or {}
        self._for_confirm = bool(for_confirm)
        self.setWindowTitle("修改次数判定（确认前）" if for_confirm else "人工调条")
        try:
            self.setMinimumWidth(480)
        except Exception:
            pass
        o = self._o
        rev = int(o.get("reviseCount") or 0)
        ver = int(o.get("version") or 1)
        cur_count = float(o.get("count") or 0)
        cur_adj = float(o.get("countAdjust") or 0)
        base = round((cur_count - cur_adj) * 2.0) / 2.0
        suggest = count_adjust_suggest(o)
        self._rev = rev
        self._suggest = suggest
        self._res = {"delta": 0.0, "fault": "", "reason": "", "kind": "rule"}
        lay = QVBoxLayout(self)
        info = QLabel(
            f"单号：{o.get('orderId') or ''}\n"
            f"剪辑师：{o.get('editor') or ''}　档位：{o.get('tier') or ''}　"
            f"时长：{billing.fmt_duration(o.get('durationSec') or 0)}\n"
            f"规则折算：{billing.fmt_count(base)} 条　人工调整：{billing.fmt_count(cur_adj)} 条　"
            f"当前合计：{billing.fmt_count(cur_count)} 条\n"
            f"修改次数：{rev} 次（按版本 V{ver}，不含首次提交 V1）"
        )
        info.setWordWrap(True)
        lay.addWidget(info)
        rule_lbl = QLabel("")
        rule_lbl.setWordWrap(True)
        if rev >= 3:
            want_total = rev - 2
            rule_lbl.setStyleSheet("color:#b45309;font-weight:600;")
            if suggest > 0:
                rule_lbl.setText(
                    f"按规则：修改满 3 次 +1、满 4 次 +2、满 5 次 +3… → 当前应共 +{want_total} 条，"
                    f"之前已按规则加过 {want_total - suggest} 条，本次可再判 +{suggest} 条（也可判不加条）。")
            else:
                rule_lbl.setText(
                    f"按规则：修改 {rev} 次对应共 +{want_total} 条，已按规则判定过；如条数有误可用下方 ±1 纠错。")
        else:
            rule_lbl.setText("修改次数未满 3 次；如条数有误可用下方 ±1 纠错（不会记作按规则加条）。")
        lay.addWidget(rule_lbl)
        form = QFormLayout()
        self.spin = QDoubleSpinBox()
        self.spin.setRange(-50.0, 50.0)
        self.spin.setSingleStep(1.0)
        self.spin.setDecimals(1)
        self.spin.setSuffix(" 条")
        try:
            self.spin.setValue(float(suggest) if suggest > 0 else 0.0)
        except Exception:
            pass
        self.spin.setToolTip("正数=加条（如按规则 +1），负数=减条纠错，0=只记录判定（不加条/无需调整）")
        form.addRow("本次调整", self.spin)
        self.fault_cb = QComboBox()
        for val, lab in (("client", "客户原因（如客户多次改稿）"), ("editor", "剪辑师原因（如剪辑失误返工）"),
                         ("both", "双方原因"), ("other", "其他"), ("", "不填")):
            self.fault_cb.addItem(lab, val)
        try:
            if suggest > 0:
                self.fault_cb.setCurrentIndex(0)
            elif rev >= 3:
                self.fault_cb.setCurrentIndex(0)
            else:
                self.fault_cb.setCurrentIndex(3)
        except Exception:
            pass
        form.addRow("原因判定（剪辑师可见）", self.fault_cb)
        self.reason_edit = QPlainTextEdit()
        self.reason_edit.setPlaceholderText("说明（剪辑师可见，例如：客户第 3 次改稿；条数算错纠错…）")
        self.reason_edit.setMaximumHeight(72)
        form.addRow("备注", self.reason_edit)
        lay.addLayout(form)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        try:
            btns.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
            btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        except Exception:
            pass
        btns.accepted.connect(self._on_ok)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _on_ok(self):
        try:
            d = round(float(self.spin.value()) * 2.0) / 2.0
            if abs(d) < 0.5:
                d = 0.0
            if self._rev >= 3 and d == 0:
                kind = "rule"
            elif self._rev >= 3 and d > 0 and abs(d - float(self._suggest)) < 1e-9:
                kind = "rule"
            else:
                kind = "correct"
            self._res = {
                "delta": d,
                "fault": str(self.fault_cb.currentData() or ""),
                "reason": (self.reason_edit.toPlainText() or "").strip()[:200],
                "kind": kind,
            }
        except Exception:
            pass
        self.accept()

    def result_data(self):
        return dict(self._res)


class OwnerConfirmCard(QFrame):
    """号主『待确认』页的单据卡片（竖屏成片优先：左侧 9:16 首帧，右侧信息，底部一排按钮）。

    点击卡片空白处 = 选中（联动下方审核结果区）；双击卡片任意非输入位置 = 预览成片。
    """

    clicked = Signal(str)
    doubleClicked = Signal(str)

    def __init__(self, oid: str, parent=None):
        super().__init__(parent)
        self.oid = oid
        self.setObjectName("orderCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("sel", False)
        self.setProperty("flash", False)
        self.thumb_key = ""
        self.thumb_path = ""
        self.thumb_done = False
        self.review_lbl = None
        self._sel = False
        self._thumb_size = (122, 216)

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(9)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(11)

        self.thumb = QLabel("首帧加载中…")
        self.thumb.setObjectName("cardThumb")
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setFixedSize(*self._thumb_size)
        self.thumb.setToolTip("双击卡片预览成片")
        body.addWidget(self.thumb, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        self._g = QGridLayout()
        self._g.setContentsMargins(0, 0, 0, 0)
        self._g.setHorizontalSpacing(8)
        self._g.setVerticalSpacing(7)
        self._g.setColumnMinimumWidth(0, 42)
        self._g.setColumnStretch(1, 1)
        right.addStretch(1)
        right.addLayout(self._g)
        right.addSpacing(8)
        self.sep = QFrame()
        self.sep.setObjectName("cardSep")
        self.sep.setFixedHeight(1)
        right.addWidget(self.sep)
        right.addSpacing(6)
        self.actions_box = CardActionBar()
        right.addWidget(self.actions_box)
        right.addStretch(1)
        body.addLayout(right, 1)
        v.addLayout(body)

    # ---------------- 尺寸 / 内容

    def set_thumb_size(self, w, h):
        try:
            w = max(96, int(w))
            h = max(140, int(h))
            self._thumb_size = (w, h)
            self.thumb.setFixedSize(w, h)
        except Exception:
            pass

    @staticmethod
    def _key_label(text):
        lb = QLabel(text)
        lb.setObjectName("cardKey")
        return lb

    @staticmethod
    def _val_label(text, bold=False):
        lb = QLabel(text)
        lb.setObjectName("cardVal")
        if bold:
            lb.setProperty("bold", True)
        return lb

    def bind(self, editor_text, version_widget, group_widget, tier_widget, count_text,
             review_text, review_color, dur_text, time_text, action_widget, time_tip="",
             adjust_text="", adjust_tip=""):
        """把订单内容填进卡片（卡片一次性构建，不做复用）。"""
        g = self._g
        # 0) 剪辑师 …… 版本
        g.addWidget(self._key_label("剪辑师"), 0, 0)
        row0 = QHBoxLayout()
        row0.setContentsMargins(0, 0, 0, 0)
        row0.setSpacing(6)
        row0.addWidget(self._val_label(editor_text, bold=True))
        row0.addStretch(1)
        if isinstance(version_widget, QWidget):
            row0.addWidget(version_widget)
        else:
            row0.addWidget(self._val_label(str(version_widget)))
        g.addLayout(row0, 0, 1)

        # 1) 客群名
        g.addWidget(self._key_label("客群名"), 1, 0)
        g.addWidget(group_widget, 1, 1)

        # 2) 档位 …… 条数
        g.addWidget(self._key_label("档位"), 2, 0)
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(6)
        if isinstance(tier_widget, QWidget):
            row2.addWidget(tier_widget)
        else:
            row2.addWidget(self._val_label(str(tier_widget)))
        row2.addStretch(1)
        row2.addWidget(self._val_label(count_text, bold=True))
        g.addLayout(row2, 2, 1)

        # 3) 审核
        g.addWidget(self._key_label("审核"), 3, 0)
        rv = self._val_label(review_text, bold=True)
        rv.setStyleSheet("color:%s;font-weight:600;font-size:12px;" % (review_color or C_GRAY))
        self.review_lbl = rv
        g.addWidget(rv, 3, 1)

        # 4) 时长 · 时间
        g.addWidget(self._key_label("时长"), 4, 0)
        row4 = QHBoxLayout()
        row4.setContentsMargins(0, 0, 0, 0)
        row4.setSpacing(6)
        row4.addWidget(self._val_label(dur_text))
        tl = self._val_label(time_text)
        tl.setStyleSheet("color:#6b7f78;font-size:12px;")
        if time_tip:
            tl.setToolTip(time_tip)
        row4.addWidget(tl)
        row4.addStretch(1)
        g.addLayout(row4, 4, 1)

        if adjust_text:
            g.addWidget(self._key_label("调整"), 5, 0)
            al = self._val_label(adjust_text, bold=True)
            al.setStyleSheet("color:#b45309;font-weight:600;font-size:12px;")
            al.setWordWrap(True)
            if adjust_tip:
                al.setToolTip(adjust_tip)
            g.addWidget(al, 5, 1)

        if action_widget is not None:
            if isinstance(action_widget, CardActionBar):
                for b in action_widget.buttons():
                    self.actions_box.add_button(b)
                try:
                    action_widget.setParent(None)
                    action_widget.deleteLater()
                except Exception:
                    pass
            else:
                try:
                    self.actions_box.add_button(action_widget)
                except Exception:
                    pass

    def flash(self, ms=2600):
        """操作后短暂高亮卡片（状态改变被重排时方便一眼找到）。"""
        try:
            self.setProperty("flash", True)
            st = self.style()
            if st is not None:
                st.unpolish(self)
                st.polish(self)
            self.update()
        except Exception:
            pass
        QTimer.singleShot(int(ms), self._unflash)

    def _unflash(self):
        try:
            self.setProperty("flash", False)
            st = self.style()
            if st is not None:
                st.unpolish(self)
                st.polish(self)
            self.update()
        except RuntimeError:
            pass
        except Exception:
            pass

    # ---------------- 缩略图 / 选中态

    def set_thumb(self, pixmap):
        try:
            if pixmap is None or pixmap.isNull():
                return
            tw, th = self._thumb_size
            pm = pixmap.scaled(max(10, tw - 2), max(10, th - 2), Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            self.thumb.setText("")
            self.thumb.setPixmap(pm)
            self.thumb_done = True
        except Exception:
            pass

    def set_selected(self, on):
        on = bool(on)
        if self._sel == on:
            return
        self._sel = on
        try:
            self.setProperty("sel", on)
            st = self.style()
            st.unpolish(self)
            st.polish(self)
            self.update()
        except Exception:
            pass

    # ---------------- 交互

    def mousePressEvent(self, ev):
        super().mousePressEvent(ev)
        try:
            if ev.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit(self.oid)
        except Exception:
            pass

    def mouseDoubleClickEvent(self, ev):
        super().mouseDoubleClickEvent(ev)
        try:
            if ev.button() == Qt.MouseButton.LeftButton:
                self.doubleClicked.emit(self.oid)
        except Exception:
            pass



class OwnerConfirmTab(QWidget):
    REVIEW_MIN_H = 170   # 底部「审核结果」区最小高度

    def __init__(self, mw, view_parent=None):
        super().__init__()
        self.mw = mw
        self._view_parent = view_parent    # 独立窗口里的镜像视图：共享父页数据、不重复读盘/检测
        self._views = []                   # 本页弹出的独立窗口视图
        self._confirm_win = None
        self.orders_all = []
        self.row_oids = []
        self._row_state = {}   # oid -> (status, is_rework)，用于判断局部更新是否仅改内容/是否改变排序分组
        self.worker = None
        self.detect_worker = None
        self.detect_queue = []
        self.detecting = set()
        self._detect_cancel = None       # 当前检测的 threading.Event（中断检测用）
        self._detect_skipped = set()     # (orderId, version) 用户主动中断过的，自动检测不再重复排队
        self.checked = set()
        self._ver_sel = {}   # 号主在『版本』列选择的查看版本（orderId -> 版本号；默认最新版）
        self._filling = False
        self._fill_fp = None
        self._last_loaded_ts = 0.0
        self._first_shown = False
        self._scan_ts = 0.0
        self.groups_map = {}
        self._scan_rows = []
        self._scan_all_rows = []
        self._cand_pairs = []
        self._key_to_display = {}
        self._display_to_key = {}
        self._known_keys = set()
        self._refresh_pending = False          # 刷新进行中又收到刷新请求：合并为完成后再刷一次
        self._refresh_pending_auto = True
        self._card_pos = {}                     # oid -> (row, col) 当前已放置的网格位置（增量布局用）
        self._scan_worker = None                # 客群目录后台扫描（不阻塞订单/卡片刷新）
        self._scan_timer = None
        self._scan_pending = False
        self._scan_req_owner = None
        self._scan_force = False                # 手动刷新要求后台扫描完成后是否再补扫一次
        # --- 卡片墙（v1.8.0）
        self._cards = {}          # oid -> OwnerConfirmCard
        self._sel_oid = None      # 当前选中的卡片
        self._card_w = CARD_W     # 当前卡片宽度
        self._card_cols = 1       # 当前每行卡片数
        self._grid_cols = 0       # 上次设置过列拉伸的列数（增量布局用）
        self._relayouting = False
        self._card_limit = CONFIRM_CARD_PAGE_SIZE   # 卡片墙分批显示：首批/每次「显示更多」张数
        self._card_ctx = None                       # 视图上下文（号主/筛选/剪辑师/管理员号主）：变了重置分页
        self._cards_total = 0
        # --- 新单自动确认（仅号主角色；只对开启后新来的单生效）
        self._auto_confirm_worker = None
        self._auto_confirm_queue = []
        self._auto_confirm_seen = set()
        self._auto_seen_ready = False
        if view_parent is not None:
            self._thumb_cache = view_parent._thumb_cache   # 同一份缩略图缓存，不重复解码
        else:
            self._thumb_cache = thumbs.ThumbCache(self)
        self._thumb_cards = {}    # 缩略图 key -> 卡片
        self._thumb_pending = set()
        self._copy_busy = set()   # 正在后台生成 .m4v/.mp4 副本的任务键（避免重复点击/界面卡顿）
        self._copy_workers = {}
        self._review_h = 0
        self._build()
        if view_parent is None:
            try:
                self._thumb_cache.ready.connect(self._on_thumb_ready)
                self._thumb_cache.failed.connect(self._on_thumb_failed)
            except Exception:
                pass
            self.timer = QTimer(self)
            self.timer.timeout.connect(self._auto_refresh)
            self.timer.start(60000)
            self._scan_timer = QTimer(self)
            self._scan_timer.setSingleShot(True)
            self._scan_timer.setInterval(900)
            self._scan_timer.timeout.connect(self._start_group_scan)
            # 首次数据加载延后到本页真正显示时（启动时不和任务大厅抢共享盘 I/O，也避免后台空跑检测）
            QTimer.singleShot(150, self._initial_refresh)
        else:
            self.timer = None
            self._scan_timer = None
            self._first_shown = True

    def _initial_refresh(self):
        """首次进入本页再加载；窗口启动时本页不可见则等 showEvent 触发。"""
        try:
            if self.isVisible():
                self._first_shown = True
                self._auto_refresh()
        except RuntimeError:
            pass

    def showEvent(self, ev):
        super().showEvent(ev)
        if self._view_parent is not None:
            return
        try:
            if not self._first_shown:
                self._first_shown = True
                QTimer.singleShot(0, self._auto_refresh)
            elif self.orders_all and time.time() - self._last_loaded_ts > 20:
                QTimer.singleShot(0, self._auto_refresh)
        except RuntimeError:
            pass

    def _auto_refresh(self):
        # P2：只在当前页面可见时刷新；走订单增量缓存，且 5 分钟内复用上次客群/共享盘扫描结果
        try:
            if self.isVisible():
                self.refresh(auto=True)
        except (RuntimeError, TypeError):
            pass

    def _owner(self):
        return self.mw.current.get("name", "")

    # ---------------- 独立窗口：镜像视图共享本页数据（不重复读盘 / 检测）

    def sync_from(self, parent):
        """从主页面同步数据并按当前筛选重画卡片（独立窗口用，不读盘）。"""
        if parent is None:
            return
        self.orders_all = parent.orders_all
        self.groups_map = parent.groups_map
        self._scan_rows = parent._scan_rows
        self._scan_all_rows = parent._scan_all_rows
        self.detecting = parent.detecting
        self._ver_sel = dict(parent._ver_sel or {})
        try:
            self._build_group_candidates(self._owner())
            self._refresh_editor_filter()
        except Exception:
            pass
        self._fill(force=False)

    def _sync_views(self):
        for v in list(getattr(self, "_views", ()) or ()):
            try:
                v.sync_from(self)
            except Exception:
                pass

    def _open_confirm_window(self):
        """把「待确认」弹出为独立窗口（可最大化 / 拖动边界拉高，与主窗口数据同步）。"""
        try:
            w = getattr(self, "_confirm_win", None)
            if w is not None:
                try:
                    w.showNormal()
                    w.show()
                    w.raise_()
                    w.activateWindow()
                    try:
                        w.view.sync_from(self)
                    except Exception:
                        pass
                    return
                except RuntimeError:
                    self._confirm_win = None
            w = ConfirmWindow(self)
            self._confirm_win = w
            try:
                self._views.append(w.view)
            except Exception:
                pass
            w.show()
            w.raise_()
            w.activateWindow()
        except Exception as e:
            Toast.warn(self, "无法打开独立窗口", str(e))

    def _open_recycle(self):
        """回收站：查看已删除记录（预览/恢复）；保留天数与设置『自动清理』一致。"""
        try:
            dlg = RecycleDialog(self, self)
            dlg.exec()
            if getattr(dlg, "restored", False):
                try:
                    self.refresh()
                except Exception:
                    pass
        except Exception as e:
            Toast.warn(self, "回收站", str(e))

    # ---------------- 底部「审核结果」区高度（拖动边界 / 双击恢复自适应）

    def _resize_review_panel(self, h):
        try:
            max_h = max(self.REVIEW_MIN_H, int(self.height()) - 300)
            hh = max(self.REVIEW_MIN_H, min(int(h), max_h))
            self._review_h = hh
            self.bottom_panel.setFixedHeight(hh)
        except Exception:
            pass

    def _save_review_height(self):
        try:
            if self._review_h:
                self.mw.cfg["confirm_review_height"] = int(self._review_h)
                appcfg.save_config(self.mw.cfg)
        except Exception:
            pass

    def _reset_review_height(self):
        self._review_h = 0
        try:
            self.bottom_panel.setMinimumHeight(0)
            self.bottom_panel.setMaximumHeight(16777215)
        except Exception:
            pass
        try:
            self.mw.cfg.pop("confirm_review_height", None)
            appcfg.save_config(self.mw.cfg, drop_keys=("confirm_review_height",))
        except Exception:
            pass
        try:
            self.mw.statusBar().showMessage("审核结果区已恢复自适应高度", 3500)
        except Exception:
            pass

    def _apply_review_height(self):
        try:
            v = int(self.mw.cfg.get("confirm_review_height") or 0)
        except Exception:
            v = 0
        if v > 0:
            self._review_h = max(self.REVIEW_MIN_H, v)
            try:
                self.bottom_panel.setFixedHeight(self._review_h)
            except Exception:
                pass

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ---------- 顶部：标题 + 筛选 + 检测（固定，不随卡片滚动）
        head = QWidget()
        head.setObjectName("tabInner")
        hl = QVBoxLayout(head)
        hl.setContentsMargins(10, 8, 10, 2)
        hl.setSpacing(7)

        top = QHBoxLayout()
        h1 = QLabel("号主确认")
        h1.setObjectName("pageTitle")
        h1.setToolTip("卡片：剪辑师·版本 / 客群名 / 档位·条数 / 审核 / 时长·时间 / 成片首帧；\n"
                      "双击卡片看片；档位可直接下拉修改（含已锁定，按新档位重算）；可退回 / 删除记录；\n"
                      "已锁定单可点『返修』或底部『一键反馈给剪辑师』（带上检测信息 + 备注 + 截图）；\n"
                      "『版本』可切换旧版查看与复制")
        self.sub = QLabel("双击卡片看片 · 档位可下拉改 · 已锁定可返修")
        self.sub.setObjectName("pageSub")
        self.sub.setWordWrap(True)
        # 说明文字不参与最小宽度计算（否则窗口收窄时整页最小宽度被撑大，列数算不准）
        self.sub.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.sub.setMinimumWidth(40)
        top.addWidget(h1)
        top.addSpacing(10)
        top.addWidget(self.sub, 1)
        top.addWidget(QLabel("筛选"))
        self.filter_combo = NoWheelComboBox()
        self.filter_combo.addItems(["全部", "待确认", "已锁定", "已退回"])
        self.filter_combo.currentTextChanged.connect(lambda *_: self._fill())
        top.addWidget(self.filter_combo)
        top.addWidget(QLabel("剪辑师"))
        self.editor_combo = NoWheelComboBox()
        self.editor_combo.addItem("全部剪辑师")
        self.editor_combo.setMinimumWidth(110)
        self.editor_combo.setToolTip("只看指定剪辑师提交的视频（与左侧状态筛选叠加，刷新后保留选择）")
        self.editor_combo.currentTextChanged.connect(lambda *_: self._fill())
        top.addWidget(self.editor_combo)
        if self.mw.current.get("role") == "admin":
            top.addWidget(QLabel("号主"))
            self.admin_owner_combo = NoWheelComboBox()
            self.admin_owner_combo.addItem("全部号主")
            try:
                for _o in self.mw.store.owner_names():
                    self.admin_owner_combo.addItem(_o)
            except Exception:
                pass
            self.admin_owner_combo.setToolTip("管理员视图：查看全部号主或指定号主的待确认卡片")
            self.admin_owner_combo.currentTextChanged.connect(lambda *_: self._admin_owner_changed())
            top.addWidget(self.admin_owner_combo)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(lambda _=False: self.refresh())
        top.addWidget(self.btn_refresh)
        self.btn_pop = QPushButton("独立窗口")
        self.btn_pop.setObjectName("ghost")
        self.btn_pop.setToolTip("把「待确认」弹出为独立窗口：可最大化 / 拖动边界拉高，与主窗口同一份数据同步刷新")
        self.btn_pop.clicked.connect(self._open_confirm_window)
        self.btn_pop.setVisible(self._view_parent is None)
        top.addWidget(self.btn_pop)
        self.btn_trash = QPushButton("回收站")
        self.btn_trash.setObjectName("ghost")
        self.btn_trash.setToolTip("查看已删除的交付记录：可预览成片、一键恢复回列表\n（回收站保留天数与设置里『自动清理』一致，过期自动清理）")
        self.btn_trash.clicked.connect(self._open_recycle)
        top.addWidget(self.btn_trash)
        hl.addLayout(top)

        # 检测模式（自动 / 手动）+ 手动『检测』按钮 + 检测进度条
        det_row = QHBoxLayout()
        det_row.setSpacing(8)
        det_row.addWidget(QLabel("检测"))
        self.detect_mode_combo = NoWheelComboBox()
        self.detect_mode_combo.addItems(["自动检测", "手动检测"])
        self.detect_mode_combo.setToolTip("自动检测：刷新或来新单时后台自动检测待确认成片（二维码 / 手机号 / 车牌号）；\n手动检测：不自动检测（传视频时不卡电脑），需要时点右侧『检测』按钮")
        self.detect_mode_combo.blockSignals(True)
        self.detect_mode_combo.setCurrentIndex(1 if self._detect_mode() == "manual" else 0)
        self.detect_mode_combo.blockSignals(False)
        self.detect_mode_combo.currentIndexChanged.connect(self._on_detect_mode_changed)
        det_row.addWidget(self.detect_mode_combo)
        self.detect_bar = QProgressBar()
        self.detect_bar.setMinimumWidth(150)
        self.detect_bar.setMaximumWidth(190)
        self.detect_bar.setMaximumHeight(18)
        self.detect_bar.setTextVisible(True)
        self.detect_bar.setFormat("检测中…")
        self.detect_bar.setToolTip("待确认成片检测进度（当前视频已检测帧数 / 总帧数）")
        self.detect_bar.setVisible(False)
        det_row.addWidget(self.detect_bar)
        self.btn_cancel_detect = QPushButton("中断检测")
        self.btn_cancel_detect.setObjectName("opDanger")
        self.btn_cancel_detect.setToolTip(
            "立即停止当前正在检测的成片，并清空后面还在排队的检测任务；\n"
            "被中断的单不写入不完整的检测结果（强制重检中断时保留上一次完整结果）。")
        self.btn_cancel_detect.setVisible(False)
        self.btn_cancel_detect.clicked.connect(self._cancel_detect)
        det_row.addWidget(self.btn_cancel_detect)
        det_row.addStretch(1)
        self.chk_auto_confirm = None
        self.chk_auto_skip3 = None
        self.auto_lbl = None
        if self._view_parent is None and self.mw.current.get("role") == "owner":
            self.chk_auto_confirm = QCheckBox("新单自动确认")
            self.chk_auto_confirm.setToolTip(
                "开启后：之后新来的成片会自动确认锁定（操作人记为「自动确认（号主名）」）；\n"
                "开启前已存在的待确认单不自动处理；随时可取消勾选关闭。")
            self.chk_auto_confirm.toggled.connect(self._on_auto_confirm_toggled)
            det_row.addWidget(self.chk_auto_confirm)
            self.chk_auto_skip3 = QCheckBox("修改≥3次不自动确认")
            self.chk_auto_skip3.setChecked(True)
            self.chk_auto_skip3.setToolTip("修改次数（版本 V2/V3/V4…）≥3 的单不自动确认，留给号主人工判断是否按规则加条")
            self.chk_auto_skip3.toggled.connect(self._on_auto_skip3_toggled)
            det_row.addWidget(self.chk_auto_skip3)
            self.auto_lbl = QLabel("")
            self.auto_lbl.setStyleSheet("color:#b45309;font-weight:600;")
            det_row.addWidget(self.auto_lbl)
        if self._view_parent is None:
            hl.addLayout(det_row)
        try:
            self._load_auto_confirm_ui()
        except Exception:
            pass

        info_row = QHBoxLayout()
        self.info_lbl = QLabel("")
        self.info_lbl.setObjectName("muted")
        info_row.addWidget(self.info_lbl, 1)
        self.sel_lbl = QLabel("未选中")
        self.sel_lbl.setStyleSheet("font-weight:600;")
        self.sel_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.sel_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        info_row.addWidget(self.sel_lbl, 2)
        hl.addLayout(info_row)
        outer.addWidget(head)

        # ---------- 中部：卡片墙（独立滚动区，列数随窗口宽度自适应）
        self.scroll = CardScrollArea()
        self.scroll.setObjectName("tabScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.card_area = QWidget()
        self.card_area.setObjectName("tabInner")
        self.card_grid = QGridLayout(self.card_area)
        self.card_grid.setContentsMargins(8, 6, 8, 8)
        self.card_grid.setHorizontalSpacing(CARD_GAP)
        self.card_grid.setVerticalSpacing(CARD_GAP)
        self.scroll.setWidget(self.card_area)
        self.scroll.resized.connect(self._relayout)
        self.scroll.verticalScrollBar().valueChanged.connect(lambda *_: self._schedule_thumbs())
        outer.addWidget(self.scroll, 1)

        # 待确认卡片分批显示：首批 30 张，底部「显示更多」每次再加载 30 张
        self.cards_more_bar = QWidget()
        _mb = QHBoxLayout(self.cards_more_bar)
        _mb.setContentsMargins(10, 2, 10, 4)
        _mb.setSpacing(8)
        self.cards_more_lbl = QLabel("")
        self.cards_more_lbl.setObjectName("muted")
        _mb.addWidget(self.cards_more_lbl)
        _mb.addStretch(1)
        self.btn_cards_more = QPushButton("显示更多")
        self.btn_cards_more.setObjectName("ghost")
        self.btn_cards_more.setToolTip(f"每次再多显示 {CONFIRM_CARD_PAGE_SIZE} 张卡片（一次渲染太多卡片会拖慢界面）")
        self.btn_cards_more.clicked.connect(self._show_more_cards)
        _mb.addWidget(self.btn_cards_more)
        self.cards_more_bar.setVisible(False)
        outer.addWidget(self.cards_more_bar)

        # ---------- 上下拖动边界（无横线，交互同任务大厅拖动列宽）：拖动调整下方「审核结果」区高度
        self.v_edge = VDragEdge(lambda: self.bottom_panel.height(), invert=True, parent=self)
        self.v_edge.dragged.connect(self._resize_review_panel)
        self.v_edge.released.connect(self._save_review_height)
        self.v_edge.resetRequested.connect(self._reset_review_height)
        outer.addWidget(self.v_edge)

        # ---------- 底部：审核结果（固定）
        bottom = QWidget()
        bottom.setObjectName("tabInner")
        self.bottom_panel = bottom
        bl = QHBoxLayout(bottom)
        bl.setContentsMargins(10, 4, 10, 8)

        rev_box = QGroupBox("审核结果（二维码 / 手机号 / 车牌号，命中仅提示、由你判定）")
        rl = QVBoxLayout(rev_box)
        self.review_lbl = QLabel("选中一单查看检测结果")
        self.review_lbl.setObjectName("muted")
        rl.addWidget(self.review_lbl)
        self.hits_list = QListWidget()
        self.hits_list.setMinimumHeight(96)
        self.hits_list.setMaximumHeight(120)
        self.hits_list.itemDoubleClicked.connect(self._open_hit_image)
        rl.addWidget(self.hits_list)
        rb = QHBoxLayout()
        self.btn_feedback = QPushButton("一键反馈给剪辑师")
        self.btn_feedback.setToolTip("把检测到的二维码 / 手机号 / 车牌号 + 备注（时间·修改内容）+ 截图一键反馈给剪辑师\n（本单退回修改；已锁定单可点卡片内『返修』或本按钮发起返修）")
        self.btn_feedback.setStyleSheet(
            "QPushButton{background:#c2410c;color:#fff;border:none;border-radius:6px;"
            "padding:5px 14px;font-size:12px;font-weight:600;min-height:24px;}"
            "QPushButton:hover{background:#9a3412;}"
            "QPushButton:disabled{background:#e5e7eb;color:#9ca3af;}")
        self.btn_feedback.clicked.connect(self._feedback_selected)
        self.btn_feedback.setEnabled(False)
        rb.addWidget(self.btn_feedback)
        rb.addStretch(1)
        rl.addLayout(rb)
        self.fb_lbl = QLabel("")
        self.fb_lbl.setObjectName("muted")
        self.fb_lbl.setWordWrap(True)
        self.fb_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rl.addWidget(self.fb_lbl)
        bl.addWidget(rev_box, 1)
        outer.addWidget(bottom)
        self._apply_review_height()

    # ---------------- load

    def _attach_thumb_keys(self, orders):
        """后台线程预计算每单首帧缩略图缓存键（含共享盘文件 stat），避免界面线程逐单 stat 卡顿。

        只预算当前号主自己的订单（管理员视图为全部号主）：其他号主的订单不会在本页显示，
        没必要为它们的成片在共享盘上逐个 stat（号主端订单多时能省掉大量网络往返）。
        """
        is_admin = self._is_admin()
        owner = "" if is_admin else self._owner()
        for o in (orders or []):
            try:
                if not is_admin and o.get("owner") != owner:
                    continue
                fp = o.get("filePath") or ""
                if fp and o.get("_thumb_key_path") != fp:
                    o["_thumb_key"] = thumbs.ThumbCache.key_for(fp)
                    o["_thumb_key_path"] = fp
            except Exception:
                continue
        return orders

    def refresh(self, auto=False):
        if self._view_parent is not None:
            p = self._view_parent
            try:
                p.refresh(auto=bool(auto))
            except Exception:
                pass
            self.sync_from(p)
            return
        if self.worker is not None and self.worker.isRunning():
            # 刷新进行中又来请求：不丢刷新，合并为当前完成后补刷一次
            if self._refresh_pending:
                self._refresh_pending_auto = self._refresh_pending_auto and bool(auto)
            else:
                self._refresh_pending_auto = bool(auto)
            self._refresh_pending = True
            return
        self._refresh_pending = False
        self._refresh_pending_auto = True
        self.btn_refresh.setEnabled(False)
        self.info_lbl.setText("正在读取交付记录…")
        store = self.mw.store
        want_auto = bool(auto)

        # 自动/手动都走 OrderFeed 增量（只重读变化的订单）；客群目录扫描在独立后台线程
        feed = self.mw._order_feed()

        def job(progress, msg):
            # 手动刷新也走增量：OrderFeed 按订单目录 mtime 只重读变化的单（新增/状态变更），
            # 周期性全量对账由 OrderFeed 内部兜底；不再每次点刷新都把共享盘所有订单 JSON 全读一遍。
            orders = self._attach_thumb_keys(feed.refresh())
            try:
                groups = store.load_groups().get("groups", {})
            except Exception:
                groups = {}
            return {"orders": orders, "groups": groups, "_auto": want_auto}

        self.worker = FnWorker(job)
        self.worker.ok.connect(self._on_orders)
        self.worker.fail.connect(self._on_orders_fail)
        self.worker.start()

    def _on_orders_fail(self, err):
        self.btn_refresh.setEnabled(True)
        self.info_lbl.setText("读取失败")
        Toast.warn(self, "读取交付记录失败", err)
        QTimer.singleShot(0, self._flush_pending_refresh)

    def _on_orders(self, payload):
        self.btn_refresh.setEnabled(True)
        is_admin = self._is_admin()
        owner = "" if is_admin else self._owner()
        is_auto = True
        if isinstance(payload, dict):
            orders = payload.get("orders") or []
            if "groups" in payload:
                self.groups_map = payload.get("groups") or {}
            else:
                try:
                    self.groups_map = self.mw.store.load_groups().get("groups", {})
                except Exception:
                    self.groups_map = {}
            if "scan" in payload:
                self._scan_rows = payload.get("scan") or []
                self._scan_all_rows = payload.get("scan_all") or []
                if payload.get("_scanned", True):
                    self._scan_ts = time.time()
            is_auto = bool(payload.get("_auto", True))
        else:
            orders = payload or []
            try:
                self.groups_map = self.mw.store.load_groups().get("groups", {})
            except Exception:
                self.groups_map = {}
            self._scan_rows = []
            self._scan_all_rows = []
            is_auto = False
        self.orders_all = list(orders) if is_admin else [o for o in orders if o["owner"] == owner]
        self._sync_group_candidates(owner)
        self._refresh_editor_filter()
        pending_ids = {o["orderId"] for o in self.orders_all if o["status"] == "pending"}
        self.checked &= pending_ids
        self._last_loaded_ts = time.time()
        self._fill(force=False)
        self._enqueue_missing()
        try:
            self._maybe_auto_confirm(self.orders_all)
        except Exception:
            pass
        # 客群目录扫描放后台：手动刷新也不强制全盘重扫，5 分钟内复用上次结果；过期才立即补扫
        try:
            _scan_ts = float(self._scan_ts or 0.0)
            stale = (_scan_ts <= 0.0) or ((time.time() - _scan_ts) >= 300.0)
            if stale:
                self._schedule_group_scan(immediate=(not is_auto) or (_scan_ts <= 0.0), force=False)
        except Exception:
            pass
        QTimer.singleShot(0, self._flush_pending_refresh)

    @staticmethod
    def _editor_display(o):
        return (o.get("editor") or "") + ("（自剪）" if o.get("source") == "owner_self" else "")

    def _refresh_editor_filter(self):
        """按当前号主订单动态生成剪辑师下拉项（保留已选中的剪辑师；名单没变时不重建下拉）。"""
        cb = getattr(self, "editor_combo", None)
        if cb is None:
            return
        cur = cb.currentText() or "全部剪辑师"
        names = []
        seen = set()
        for o in self.orders_all:
            lab = self._editor_display(o).strip()
            if lab and lab not in seen:
                seen.add(lab)
                names.append(lab)
        names.sort()
        target = ["全部剪辑师"] + names
        try:
            if [cb.itemText(i) for i in range(cb.count())] == target:
                return
        except Exception:
            pass
        cb.blockSignals(True)
        try:
            cb.clear()
            for n in target:
                cb.addItem(n)
            idx = cb.findText(cur)
            cb.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            cb.blockSignals(False)

    def _build_group_candidates(self, owner):
        """号主可改客群的候选列表：该号主 groups.json + 扫描到的客群 + 现有订单客群（完整名去重）。"""
        pairs = []
        seen_keys = set()

        def add(k, name):
            k = (k or "").strip()
            if not k or k in seen_keys:
                return
            name = (name or "").strip()
            if not name:
                g = self.groups_map.get(k) or {}
                name = (g.get("name") or "").strip() or k
            seen_keys.add(k)
            pairs.append((k, name))

        for k, g in self.groups_map.items():
            if (g.get("owner") or "") in ("", owner):
                add(k, (g.get("name") or "").strip())
        for r in self._scan_rows:
            add(r.get("groupKey"), (r.get("groupName") or "").strip())
        for o in self.orders_all:
            add(o.get("groupKey"), order_group_name(o))
        self._cand_pairs = pairs
        self._key_to_display = {k: n for k, n in pairs}
        self._display_to_key = {n: k for k, n in pairs if n}
        self._known_keys = set(seen_keys)
        for o in self.orders_all:
            k = o.get("groupKey") or ""
            n = order_group_name(o)
            if k:
                self._known_keys.add(k)
                self._key_to_display.setdefault(k, n)
                if n:
                    self._display_to_key.setdefault(n, k)

    def _visible_orders(self):
        f = self.filter_combo.currentText()
        out = list(self.orders_all)
        if f == "待确认":
            out = [o for o in out if o["status"] == "pending"]
        elif f == "已锁定":
            out = [o for o in out if o["status"] == "locked"]
        elif f == "已退回":
            out = [o for o in out if o["status"] == "returned"]
        ed = ""
        cb = getattr(self, "editor_combo", None)
        if cb is not None:
            ed = (cb.currentText() or "").strip()
        if ed and ed != "全部剪辑师":
            out = [o for o in out if self._editor_display(o).strip() == ed]
        if self._is_admin():
            _asel = self._admin_owner_sel()
            if _asel and _asel != "全部号主":
                out = [o for o in out if (o.get("owner") or "") == _asel]
        # 排序规则（v1.9.3）：
        #   分组：待确认 → 已退回 → 已锁定
        #   待确认内：返修重交（order_rework_resubmitted）固定排普通新单前面，组内按最新提交时间倒序
        #   已退回：按退回时间倒序；已锁定：按锁定时间倒序（卡片上显示的时间与排序时间一致）
        out.sort(key=lambda o: (self._status_time(o), str(o.get("orderId") or "")), reverse=True)
        out.sort(key=self._group_rank)
        return out

    @staticmethod
    def _submit_ts(o):
        """卡片排序/展示用：剪辑师最近一次提交成片的时间（返修重交后为新版本提交时间）。"""
        s = str(o.get("submittedAt") or "").strip()
        if not s:
            vs = o.get("versions") or []
            if vs:
                last = vs[-1]
                if isinstance(last, dict):
                    s = str(last.get("createdAt") or "").strip()
        return s

    def _review_text(self, o):
        if o["orderId"] in self.detecting:
            return "检测中…", C_BLUE
        rv = o.get("review")
        if not rv:
            return "未检测", C_GRAY
        if rv.get("status") == "error":
            return "检测失败", C_RED
        hits = rv.get("hits") or []
        if hits:
            return f"命中 {len(hits)} 项", C_RED
        return "无命中", C_GREEN

    def _order_by_id(self, oid):
        return next((x for x in self.orders_all if x["orderId"] == oid), None)

    def _resolve_group_text(self, text):
        t = (text or "").strip()
        if not t:
            return "", ""
        if t in self._display_to_key:
            k = self._display_to_key[t]
            return k, self._key_to_display.get(k) or t
        if t in self._known_keys:
            return t, self._key_to_display.get(t) or t
        name = naming.customer_group_name(t) or t
        k = naming.customer_group_key(name) or name
        try:
            rk = naming.resolve_group_key(self.groups_map, "", k, name, False)
            if rk:
                k = rk
        except Exception:
            pass
        g = self.groups_map.get(k) or {}
        gname = (g.get("name") or "").strip() or name
        # 若完整名正好匹配已有客群，用已有键
        if gname in self._display_to_key:
            k = self._display_to_key[gname]
        return k, gname

    def _make_group_combo(self, o):
        cb = NoWheelComboBox()
        cb.setObjectName("cardGroup")
        cb.setEditable(True)
        cb.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        cb.setMinimumWidth(160)
        # 卡片墙里客群名可能很长：按最短内容长度计算最小宽度，避免把卡片/滚动区撑得过宽
        cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb.setMinimumContentsLength(6)
        cb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        cb.setMaxVisibleItems(18)
        cb.setToolTip("可直接下拉选择该号主已有客群，也可手动输入新客群名后回车修改")
        for k, n in self._cand_pairs:
            cb.addItem(n, k)
        cur = order_group_name(o)
        cur_key = o.get("groupKey") or ""
        if not cb.findText(cur) >= 0 and cur_key:
            cb.addItem(cur, cur_key)
        idx = cb.findText(cur)
        if idx >= 0:
            cb.setCurrentIndex(idx)
        else:
            cb.setEditText(cur)
        try:
            cb.lineEdit().setCursorPosition(0)
        except Exception:
            pass
        try:
            cb.setToolTip("客户群：" + cur + "\n可直接下拉选择该号主已有客群，也可手动输入新客群名后回车修改")
        except Exception:
            pass
        oid = o["orderId"]
        cb.activated.connect(lambda _i, _oid=oid, _c=cb: self._on_group_combo_activated(_oid, _c))
        try:
            cb.lineEdit().editingFinished.connect(lambda _oid=oid, _c=cb: self._on_group_combo_edited(_oid, _c))
        except Exception:
            pass
        return cb

    def _on_group_combo_activated(self, oid, combo):
        self._apply_group_change(oid, combo.currentText(), combo)

    def _on_group_combo_edited(self, oid, combo):
        self._apply_group_change(oid, combo.currentText(), combo)

    def _reset_group_combo(self, combo, o):
        cb = combo
        try:
            cb.blockSignals(True)
            cur = order_group_name(o)
            idx = cb.findText(cur)
            if idx >= 0:
                cb.setCurrentIndex(idx)
            else:
                cb.setEditText(cur)
            try:
                cb.lineEdit().setCursorPosition(0)
            except Exception:
                pass
        finally:
            try:
                cb.blockSignals(False)
            except Exception:
                pass

    def _apply_group_change(self, oid, text, combo):
        o = self._order_by_id(oid)
        if o is None:
            return
        text = (text or "").strip()
        key, gname = self._resolve_group_text(text)
        if not key:
            self._reset_group_combo(combo, o)
            return
        old_name = order_group_name(o)
        if key == o.get("groupKey") and gname == old_name:
            combo.blockSignals(True)
            combo.setCurrentText(old_name)
            combo.blockSignals(False)
            return
        if not gname:
            gname = text or key
        if o["status"] == "locked":
            ret = QMessageBox.question(
                self, "修改已锁定单的客户群",
                f"单号：{oid}\n该单已锁定。\n\n客户群：{old_name} → {gname}\n\n"
                "只修改台账/统计的客群归属，条数与锁定状态不变。确认修改吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ret != QMessageBox.StandardButton.Yes:
                self._reset_group_combo(combo, o)
                return
        if o["status"] not in ("pending", "locked"):
            Toast.warn(self, "不能修改客群", "已退回的单请由剪辑师重新提交后再改客群。")
            self._reset_group_combo(combo, o)
            return
        try:
            st = self.mw.store.change_group(oid, key, gname, by=self._owner())
        except Exception as e:
            Toast.warn(self, "修改客群失败", str(e))
            self._reset_group_combo(combo, o)
            return
        for i, x in enumerate(self.orders_all):
            if x["orderId"] == oid:
                self.orders_all[i] = st
                break
        if key not in self._key_to_display:
            self._key_to_display[key] = gname
            self._display_to_key[gname] = key
            self._known_keys.add(key)
            self._cand_pairs.append((key, gname))
        try:
            self.mw.statusBar().showMessage(f"已修改客群：{oid}　{old_name} → {gname}", 6000)
        except Exception:
            pass
        try:
            combo.blockSignals(True)
            j = combo.findText(gname)
            if j >= 0:
                combo.setCurrentIndex(j)
            else:
                combo.setEditText(gname)
            combo.blockSignals(False)
        except Exception:
            pass
        # 等当前 combo 的 activated/editingFinished 信号返回后再重建表格，避免在信号里销毁发送者
        QTimer.singleShot(0, self._after_group_changed)

    def _after_group_changed(self):
        try:
            self._fill()
            self._enqueue_missing()
        except RuntimeError:
            pass

    def _make_tier_combo(self, o):
        """待确认页『档位』列：号主可直接下拉修改（待确认、已锁定均可；按最终版时长重算条数）。"""
        cb = NoWheelComboBox()
        cb.setObjectName("cardTier")
        cb.setToolTip("号主可直接选择档位修改（按最终版时长重新折算条数；已锁定的单修改后统计同步重算）")
        for t in billing.TIERS:
            cb.addItem(t)
        idx = cb.findText(o.get("tier") or "")
        if idx >= 0:
            cb.setCurrentIndex(idx)
        oid = o["orderId"]
        cb.activated.connect(lambda _i, _oid=oid, _c=cb: self._apply_tier_change(_oid, _c.currentText(), _c))
        return cb

    def _reset_tier_combo(self, combo, o):
        try:
            combo.blockSignals(True)
            idx = combo.findText(o.get("tier") or "")
            if idx >= 0:
                combo.setCurrentIndex(idx)
        finally:
            try:
                combo.blockSignals(False)
            except Exception:
                pass

    def _apply_tier_change(self, oid, new_tier, combo):
        o = self._order_by_id(oid)
        if o is None:
            return
        new_tier = (new_tier or "").strip()
        if not new_tier or new_tier == o.get("tier"):
            return
        if o["status"] not in ("pending", "locked"):
            Toast.info(self, "不能改档", "只有「待确认」或「已锁定」的单可以修改档位；已退回的单请等剪辑师重新提交。")
            self._reset_tier_combo(combo, o)
            return
        try:
            self.mw.store.load_count_rules()
        except Exception:
            pass
        try:
            new_count = billing.count_for_rule(
                new_tier, float(o.get("durationSec") or 0),
                self.mw.store.group_count_rule(o.get("groupKey") or ""))
        except Exception:
            new_count = None
        if o["status"] == "locked":
            ret = QMessageBox.question(
                self, "修改已锁定单的档位",
                f"单号：{oid}\n该单已锁定。\n\n"
                f"档位：{o['tier']} → {new_tier}\n"
                f"条数：{billing.fmt_count(o['count'])} 条 → {billing.fmt_count(new_count) if new_count is not None else '按新档位重算'} 条\n\n"
                "修改后成片文件名、台账和统计表会按新档位同步重算（仍需重新复制发送请用行内按钮）。确认修改吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                self._reset_tier_combo(combo, o)
                return
        old_tier, old_count = o["tier"], o["count"]
        try:
            st = self.mw.store.change_tier(oid, new_tier, by=self._actor(o))
        except Exception as e:
            Toast.warn(self, "改档失败", str(e))
            self._reset_tier_combo(combo, o)
            return
        for i, x in enumerate(self.orders_all):
            if x["orderId"] == oid:
                self.orders_all[i] = st
                break
        try:
            self.mw.statusBar().showMessage(
                f"已改档：{oid}　{old_tier} {billing.fmt_count(old_count)}条 → {new_tier} {billing.fmt_count(st['count'])}条", 6000)
        except Exception:
            pass
        Toast.info(self, "已改档",
                   f"{oid}：{old_tier} → {new_tier}\n按最终版时长 {billing.fmt_duration(st['durationSec'])} 重新折算为 {billing.fmt_count(st['count'])} 条。")
        QTimer.singleShot(0, self._after_tier_changed)

    def _after_tier_changed(self):
        try:
            self._fill()
            self._enqueue_missing()
            tab = self.mw._find_tab("统计")
            if tab is not None and hasattr(tab, "refresh"):
                tab.refresh()
        except RuntimeError:
            pass

    # ---------------- 版本列：选择旧版本查看 / 复制（统计仍按最新版）

    def _view_version(self, o):
        """当前行在『版本』列选择的查看版本号（默认最新版；所选版本不存在时回退最新版）。"""
        latest = int(o.get("version") or 0)
        if not latest:
            vs = o.get("versions") or []
            latest = max((int(v.get("version") or 0) for v in vs), default=1)
        try:
            want = int(self._ver_sel.get(o.get("orderId"), 0) or 0)
        except Exception:
            want = 0
        if not want or want == latest:
            return latest
        vs = o.get("versions") or []
        if any(int(v.get("version") or 0) == want for v in vs):
            return want
        return latest

    def _version_path(self, o):
        """当前查看版本的文件绝对路径：选旧版时指向旧版成片文件（不存在文件则返回该路径用于提示）。"""
        latest = int(o.get("version") or 0)
        ver = self._view_version(o)
        if ver and ver != latest:
            vrec = next((v for v in (o.get("versions") or [])
                         if int(v.get("version") or 0) == ver), None)
            rel = (vrec or {}).get("storedRel") or ""
            if not rel and (vrec or {}).get("_lazy"):
                # 列表里旧版本只是占位：切旧版查看/复制时才按需读该版本文件
                try:
                    vr = self.mw.store.load_version_record(o.get("orderId"), ver)
                    rel = (vr or {}).get("storedRel") or ""
                except Exception:
                    rel = ""
            if rel:
                try:
                    return str(self.mw.store.root / rel)
                except Exception:
                    pass
        return o.get("filePath") or ""

    def _make_version_combo(self, o):
        """待确认页『版本』列：号主可切换选择任意版本，之后预览 / 复制均针对所选版本。"""
        vs = sorted(o.get("versions") or [], key=lambda x: int(x.get("version") or 0))
        latest = int(o.get("version") or 0) or max((int(v.get("version") or 0) for v in vs), default=1)
        sel = self._view_version(o)
        cb = NoWheelComboBox()
        cb.setToolTip("切换查看的版本：选旧版后『预览』、双击针对所选版本；\n"
                      "统计、锁定条数与台账仍按最新版（当前最新：V%d）" % latest)
        for v in vs:
            vn = int(v.get("version") or 0)
            if vn <= 0:
                continue
            cb.addItem(f"V{vn}" + ("（最新）" if vn == latest else "（旧）"), vn)
        if cb.count() == 0:
            cb.addItem(f"V{latest}", latest)
        idx = cb.findData(sel)
        if idx >= 0:
            cb.setCurrentIndex(idx)
        cb.activated.connect(lambda _i, _oid=o["orderId"], _c=cb: self._on_version_selected(_oid, _c))
        if sel != latest:
            cb.setStyleSheet("QComboBox{color:#b45309;font-weight:600;}")
        return cb

    def _on_version_selected(self, oid, combo):
        o = self._order_by_id(oid)
        if o is None:
            return
        try:
            v = int(combo.currentData() or 0)
        except Exception:
            v = 0
        latest = int(o.get("version") or 0)
        if not v:
            return
        if v == latest:
            self._ver_sel.pop(oid, None)
        else:
            self._ver_sel[oid] = v
        try:
            combo.setStyleSheet("" if v == latest else "QComboBox{color:#b45309;font-weight:600;}")
        except Exception:
            pass
        tip = "最新版（统计按此版）" if v == latest else f"旧版 V{v}（仅查看 / 复制用；统计仍按最新版 V{latest}）"
        try:
            self.mw.statusBar().showMessage(f"{oid}：当前选择 V{v} · {tip}；预览与复制均针对所选版本", 7000)
        except Exception:
            pass

    def _action_specs(self, o):
        """操作按钮定义（按状态区分）：卡片按钮区与旧表格行内按钮共用。"""
        oid = o["orderId"]
        specs = []
        specs.append(dict(
            text="预览", obj="opBtn",
            tip="用系统默认播放器打开成片（双击卡片任意非输入区域也可预览）；\n『版本』选了旧版时预览所选旧版",
            cb=lambda _oid=oid: self._preview_order(_oid)))
        if o["status"] == "pending":
            specs.append(dict(
                text="确认", obj="okBtn", tip="确认锁定这一单",
                cb=lambda _oid=oid: self._confirm_orders([_oid]),
                style="QPushButton{background:#059669;color:#fff;border:none;border-radius:6px;"
                      "padding:3px 5px;font-size:11px;min-height:22px;font-weight:600;}"
                      "QPushButton:hover{background:#047857;}"))
            specs.append(dict(
                text="改档", obj="opBtn", tip="修改档位（按新档位重新折算条数）",
                cb=lambda _oid=oid: self._change_tier_by_id(_oid)))
            specs.append(dict(
                text="退回", obj="opBtn",
                tip="退回给剪辑师修改（可写备注：时间·修改内容，并可插入截图 / 检测命中截图）",
                cb=lambda _oid=oid: self._return_by_id(_oid),
                style="QPushButton{background:#fff;color:#b91c1c;border:1px solid #f3c1c1;border-radius:6px;"
                      "padding:3px 5px;font-size:11px;min-height:22px;}"
                      "QPushButton:hover{background:#fef2f2;}"))
        elif o["status"] == "locked":
            specs.append(dict(
                text="返修", obj="opWarn",
                tip="已确认成片需返修：反馈给剪辑师（可写备注：时间·修改内容，可插入客户修改意见截图）",
                cb=lambda _oid=oid: self._feedback_for(_oid, kind="rework"),
                style="QPushButton{background:#fff7ed;color:#c2410c;border:1px solid #fed7aa;border-radius:6px;"
                      "padding:3px 5px;font-size:11px;font-weight:600;min-height:22px;}"
                      "QPushButton:hover{background:#ffedd5;}"))
        if o["status"] in ("pending", "locked"):
            specs.append(dict(
                text="调条", obj="opBtn",
                tip="人工调条：修改满 3 次可判定 +1（满4次+2、满5次+3…），也可 ±1 纠错；原因与备注剪辑师可见、全程留痕",
                cb=lambda _oid=oid: self._adjust_order(_oid)))
        specs.append(dict(
            text="删除记录", obj="opDanger",
            tip="软删除这条交付记录：订单目录和成片移到共享盘 _系统\\_回收站\\orders\\（可手动恢复）；列表与统计立即不再计入",
            cb=lambda _oid=oid: self._delete_order_by_id(_oid)))
        # 检测 / 重新检测（卡片内最后一颗，仅「手动检测」模式显示）：待确认『检测』，已锁定 / 已退回『重新检测』
        if self._detect_enabled():
            _after = o.get("status") != "pending"
            specs.append(dict(
                text="重新检测" if _after else "检测", obj="opBtn",
                tip=("重新检测这一单：强制重跑二维码 / 手机号 / 车牌检测并覆盖结果" if _after
                     else "检测这一单：重跑二维码 / 手机号 / 车牌检测（已检测则覆盖结果）"),
                cb=lambda _oid=oid: self._redetect_order(_oid)))
        return specs

    def _is_admin(self):
        return self.mw.current.get("role") == "admin"

    def _actor(self, o=None):
        """操作日志/事件写入的操作人：管理员统一记为「管理员」（可跨号主操作）。"""
        if self._is_admin():
            return "管理员"
        return self._owner()

    def _order_owner(self, o=None):
        """订单归属号主（按号主区分的数据用）。"""
        if self._is_admin():
            return (o or {}).get("owner") or ""
        return self._owner()

    def _admin_owner_sel(self):
        cb = getattr(self, "admin_owner_combo", None)
        if cb is None:
            return "全部号主"
        return (cb.currentText() or "").strip() or "全部号主"

    def _admin_owner_changed(self):
        self.selected_keys.clear() if hasattr(self, "selected_keys") else None
        self._sel_oid = None
        try:
            self._fill(force=True)
        except Exception:
            pass

    def _flush_pending_refresh(self):
        """刷新进行中又收到了刷新请求：等当前后台线程真正结束再补刷一次（合并多次请求）。"""
        if not self._refresh_pending:
            return
        w = self.worker
        if w is not None:
            try:
                if w.isRunning():
                    QTimer.singleShot(25, self._flush_pending_refresh)
                    return
            except RuntimeError:
                pass
        auto = self._refresh_pending_auto
        self._refresh_pending = False
        self._refresh_pending_auto = True
        try:
            self.refresh(auto=auto)
        except RuntimeError:
            pass

    def _schedule_group_scan(self, immediate=False, force=False):
        """安排客群目录后台扫描（900ms 防抖；不阻塞订单读取与卡片显示）。"""
        if self._view_parent is not None or self._scan_timer is None:
            return
        if force:
            self._scan_force = True
        try:
            self._scan_timer.start(0 if immediate else 900)
        except RuntimeError:
            pass

    def _start_group_scan(self):
        """后台线程扫描共享盘客群目录（独立于订单刷新，扫完只更新下拉候选，不重建卡片）。"""
        if self._view_parent is not None:
            return
        force = bool(getattr(self, "_scan_force", False))
        self._scan_force = False
        w = self._scan_worker
        if w is not None:
            try:
                if w.isRunning():
                    if force:
                        self._scan_pending = True
                    return
            except RuntimeError:
                self._scan_worker = None
        owner = "" if self._is_admin() else self._owner()
        store = self.mw.store

        def job(progress, msg):
            try:
                groups = store.load_groups().get("groups", {})
            except Exception:
                groups = {}
            try:
                scan = library.scan_groups(store, owner=owner)
            except Exception:
                scan = []
            try:
                scan_all = library.scan_groups(store, owner=owner, keep_all=True)
            except Exception:
                scan_all = []
            return {"owner": owner, "groups": groups, "scan": scan, "scan_all": scan_all}

        try:
            w = FnWorker(job)
            w.ok.connect(self._on_group_scan_done)
            w.fail.connect(self._on_group_scan_fail)
            w.finished.connect(lambda ww=w: self._on_group_scan_finished(ww))
            self._scan_worker = w
            self._scan_pending = False
            w.start()
        except Exception:
            self._scan_worker = None
            self._scan_pending = False

    def _on_group_scan_finished(self, w):
        if self._scan_worker is w:
            self._scan_worker = None
        if self._scan_pending:
            self._scan_pending = False
            self._schedule_group_scan(immediate=True, force=True)

    def _on_group_scan_done(self, payload):
        try:
            p = payload or {}
            cur_owner = "" if self._is_admin() else self._owner()
            if (p.get("owner") or "") != cur_owner:
                # 扫描期间切换了号主/身份：丢弃旧结果，重新扫当前号主
                self._schedule_group_scan(immediate=True, force=True)
                return
            self._scan_ts = time.time()
            if "groups" in p:
                self.groups_map = p.get("groups") or {}
            self._scan_rows = p.get("scan") or []
            self._scan_all_rows = p.get("scan_all") or []
            self._sync_group_candidates(cur_owner)
        except RuntimeError:
            pass
        except Exception:
            pass

    def _on_group_scan_fail(self, err):
        # 后台扫描失败保留旧候选，不弹窗打扰；记一次时间避免反复重扫
        self._scan_ts = time.time()

    def _sync_group_candidates(self, owner):
        """重建客群候选；候选集合变化时才刷新已建卡片上的客群下拉（不重建卡片）。"""
        old = (tuple(self._cand_pairs), tuple(sorted(self._key_to_display.items())),
               tuple(sorted(self._display_to_key.items())), tuple(sorted(self._known_keys)))
        self._build_group_candidates(owner)
        new = (tuple(self._cand_pairs), tuple(sorted(self._key_to_display.items())),
               tuple(sorted(self._display_to_key.items())), tuple(sorted(self._known_keys)))
        if new != old:
            self._refresh_card_group_combos()

    def _refresh_card_group_combos(self):
        """候选客群变化后就地更新卡片上的客群下拉项（保留当前选中文本，不重建卡片）。"""
        for oid, card in list((self._cards or {}).items()):
            cb = getattr(card, "_group_cb", None)
            if cb is None:
                continue
            try:
                o = self._order_by_id(oid)
                cur = (order_group_name(o) if o else "") or (cb.currentText() or "").strip()
                cur_key = (o or {}).get("groupKey") or ""
                cb.blockSignals(True)
                try:
                    cb.clear()
                    for k, n in self._cand_pairs:
                        cb.addItem(n, k)
                    if cur and cb.findText(cur) < 0 and cur_key:
                        cb.addItem(cur, cur_key)
                    idx = cb.findText(cur)
                    if idx >= 0:
                        cb.setCurrentIndex(idx)
                    else:
                        cb.setEditText(cur)
                    try:
                        cb.lineEdit().setCursorPosition(0)
                    except Exception:
                        pass
                    try:
                        cb.setToolTip("客户群：" + cur + "\n可直接下拉选择该号主已有客群，也可手动输入新客群名后回车修改")
                    except Exception:
                        pass
                finally:
                    cb.blockSignals(False)
            except RuntimeError:
                continue
            except Exception:
                continue

    def _ac_entry(self):
        cfg = self.mw.cfg
        d = cfg.get("auto_confirm")
        if not isinstance(d, dict):
            d = {}
            cfg["auto_confirm"] = d
        owner = self._owner()
        ent = d.get(owner)
        if not isinstance(ent, dict):
            ent = {"on": False, "skip_rev3": True}
            d[owner] = ent
        return ent

    def _auto_confirm_enabled(self):
        try:
            if self._is_admin() or self._view_parent is not None:
                return False
            return bool(self._ac_entry().get("on"))
        except Exception:
            return False

    def _load_auto_confirm_ui(self):
        if getattr(self, "chk_auto_confirm", None) is None:
            return
        try:
            ent = self._ac_entry()
        except Exception:
            ent = {"on": False, "skip_rev3": True}
        self.chk_auto_confirm.blockSignals(True)
        self.chk_auto_confirm.setChecked(bool(ent.get("on")))
        self.chk_auto_confirm.blockSignals(False)
        self.chk_auto_skip3.blockSignals(True)
        self.chk_auto_skip3.setChecked(bool(ent.get("skip_rev3", True)))
        self.chk_auto_skip3.blockSignals(False)
        self._update_auto_confirm_lbl()

    def _update_auto_confirm_lbl(self):
        try:
            if self.auto_lbl is None:
                return
            on = self._auto_confirm_enabled()
            skip = bool(self._ac_entry().get("skip_rev3", True))
            self.auto_lbl.setText(("● 自动确认已开启" + ("（修改≥3次不自动）" if skip else "")) if on else "")
            self.auto_lbl.setVisible(on)
        except Exception:
            pass

    def _on_auto_confirm_toggled(self, checked):
        try:
            ent = self._ac_entry()
            ent["on"] = bool(checked)
            try:
                appcfg.save_config(self.mw.cfg)
            except Exception:
                pass
            if checked:
                # 只对开启之后新来的单生效：把当前已有的待确认单记入“已见”
                self._auto_seen_ready = True
                self._auto_confirm_seen = {o.get("orderId") for o in (self.orders_all or [])
                                           if o.get("status") == "pending"}
                Toast.info(self, "新单自动确认已开启",
                           "之后新来的成片会自动确认锁定（操作人记为「自动确认（%s）」）；\n"
                           "开启前已存在的待确认单不会自动处理，随时可取消勾选关闭。" % self._owner())
            else:
                Toast.info(self, "新单自动确认已关闭", "新来的成片需要手动点『确认』。")
            self._update_auto_confirm_lbl()
        except Exception:
            pass

    def _on_auto_skip3_toggled(self, checked):
        try:
            ent = self._ac_entry()
            ent["skip_rev3"] = bool(checked)
            try:
                appcfg.save_config(self.mw.cfg)
            except Exception:
                pass
            self._update_auto_confirm_lbl()
        except Exception:
            pass

    def _maybe_auto_confirm(self, orders):
        """刷新拿到全部订单时：只自动确认开启之后新来的 pending 单（首次加载只记基线）。"""
        try:
            if not self._auto_confirm_enabled():
                return
            pend = self._filter_auto_confirmable(orders)
            if not self._auto_seen_ready:
                self._auto_seen_ready = True
                self._auto_confirm_seen = {o.get("orderId") for o in pend}
                return
            seen = self._auto_confirm_seen
            cands = []
            for o in pend:
                oid = o.get("orderId") or ""
                if not oid or oid in seen:
                    continue
                seen.add(oid)
                cands.append(o)
            if not cands:
                return
            self._auto_confirm_queue.extend(cands)
            self._pump_auto_confirm()
        except Exception:
            pass

    def process_new_orders(self, new_orders):
        """通知轮询明确识别到的新单（不限当前页是否可见）：直接进入自动确认队列。"""
        try:
            if not self._auto_confirm_enabled():
                return
            cands = self._filter_auto_confirmable(new_orders)
            if not cands:
                return
            seen = self._auto_confirm_seen
            for o in cands:
                oid = o.get("orderId") or ""
                if oid and oid not in seen:
                    seen.add(oid)
                    self._auto_confirm_queue.append(o)
            if self._auto_confirm_queue:
                self._pump_auto_confirm()
        except Exception:
            pass

    def _filter_auto_confirmable(self, orders):
        owner = self._owner()
        try:
            skip3 = bool(self._ac_entry().get("skip_rev3", True))
        except Exception:
            skip3 = True
        out = []
        for o in (orders or []):
            try:
                if not isinstance(o, dict):
                    continue
                if o.get("owner") != owner or o.get("status") != "pending":
                    continue
                if skip3 and int(o.get("reviseCount") or 0) >= 3:
                    continue
                if not o.get("orderId"):
                    continue
                out.append(o)
            except Exception:
                continue
        return out

    def _pump_auto_confirm(self):
        try:
            w = getattr(self, "_auto_confirm_worker", None)
            if w is not None:
                try:
                    if w.isRunning():
                        return
                except RuntimeError:
                    self._auto_confirm_worker = None
            q = list(self._auto_confirm_queue or [])
            if not q:
                return
            self._auto_confirm_queue = []
            owner = self._owner()
            by = f"自动确认（{owner}）"
            store = self.mw.store
            oids = [o.get("orderId") for o in q if o.get("orderId")]

            def job(progress, msg):
                updated = []
                errs = []
                for oid in oids:
                    try:
                        updated.append(store.confirm_order(oid, by=by))
                    except Exception as e:
                        errs.append(f"{oid}：{e}")
                return {"updated": updated, "errs": errs}

            w = FnWorker(job)
            w.ok.connect(self._on_auto_confirm_done)
            w.fail.connect(self._on_auto_confirm_fail)
            w.finished.connect(lambda ww=w: self._on_auto_confirm_finished(ww))
            self._auto_confirm_worker = w
            w.start()
        except Exception:
            pass

    def _on_auto_confirm_finished(self, w):
        if getattr(self, "_auto_confirm_worker", None) is w:
            self._auto_confirm_worker = None
        try:
            if self._auto_confirm_queue:
                QTimer.singleShot(0, self._pump_auto_confirm)
        except Exception:
            pass

    def _on_auto_confirm_done(self, payload):
        try:
            p = payload or {}
            updated = p.get("updated") or []
            errs = p.get("errs") or []
            if updated:
                try:
                    self._apply_orders_local(updated=updated)
                except Exception:
                    pass
                Toast.info(self, "已自动确认",
                           f"自动确认 {len(updated)} 单（操作人记为「自动确认（{self._owner()}）」）")
            if errs:
                Toast.warn(self, "自动确认部分失败", "\n".join(errs[:5]))
        except Exception:
            pass

    def _on_auto_confirm_fail(self, err):
        try:
            Toast.warn(self, "自动确认失败", str(err))
        except Exception:
            pass

    @staticmethod
    def _need_count_judge(o):
        """修改满 3 次且这一轮修改尚未做过规则判定（+N / 不加条）时需要人工判定。"""
        try:
            rev = int(o.get("reviseCount") or 0)
            if rev < 3:
                return False
            best = 0
            for a in (o.get("adjustList") or []):
                if isinstance(a, dict) and a.get("kind") == "rule":
                    best = max(best, int(a.get("rev") or 0))
            return best < rev
        except Exception:
            return False

    def _adjust_order(self, oid, then_confirm=False):
        """打开人工调条窗口并写入事件；成功返回更新后的订单 dict，取消/失败返回 None。"""
        o = self._order_by_id(oid)
        if not o:
            return None
        if o.get("status") not in ("pending", "locked"):
            Toast.info(self, "不能调条", "只有「待确认」或「已锁定」的单可以人工调条。")
            return None
        dlg = CountAdjustDialog(self, o, for_confirm=bool(then_confirm))
        try:
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
        except Exception:
            return None
        rd = dlg.result_data()
        try:
            updated = self.mw.store.adjust_order_count(
                oid, self._actor(o), rd.get("delta") or 0,
                fault=rd.get("fault") or "", reason=rd.get("reason") or "",
                kind=rd.get("kind") or "rule", rev=int(o.get("reviseCount") or 0))
        except Exception as e:
            Toast.warn(self, "调条失败", str(e))
            return None
        try:
            self._apply_orders_local(updated=[updated])
        except Exception:
            pass
        d = float(rd.get("delta") or 0)
        if abs(d) < 0.5:
            msg = "已记录判定：本次不加条"
        else:
            msg = (f"已人工调整 {'+' if d > 0 else ''}{billing.fmt_count(d)} 条，"
                   f"当前共 {billing.fmt_count(updated.get('count'))} 条")
            if rd.get("fault"):
                msg += f"（{COUNT_FAULT_LABELS.get(rd['fault'], rd['fault'])}）"
        try:
            Toast.info(self, "人工调条", msg)
        except Exception:
            pass
        return updated

    @staticmethod
    def _group_rank(o):
        st = o.get("status")
        if st == "pending":
            return 0 if order_rework_resubmitted(o) else 1
        if st == "returned":
            return 2
        if st == "locked":
            return 3
        return 4

    @classmethod
    def _status_time(cls, o):
        """排序用「当前状态的关键时间」：待确认=提交时间；已退回=退回时间；已锁定=锁定时间。"""
        st = o.get("status")
        if st == "locked":
            s = str(o.get("lockedAt") or "").strip()
        elif st == "returned":
            s = str(o.get("returnedAt") or "").strip()
        else:
            s = str(o.get("submittedAt") or "").strip()
        return s or cls._submit_ts(o)

    def _row_state_key(self, o):
        return (o.get("status"), bool(order_rework_resubmitted(o)))

    def _card_time_info(self, o):
        """卡片「时间」显示文本 + 悬停详细时间（显示字段与排序字段一致）。"""
        st = o.get("status")
        ts = self._status_time(o)
        if st == "locked":
            label = "锁定"
        elif st == "returned":
            label = "退回"
        else:
            label = "提交"
        t = str(ts or "")[:16].replace("T", " ")
        short = t[5:16] if len(t) >= 16 else t
        show = (f"{label} {short}" if short else "")
        lines = []
        vs = [v for v in (o.get("versions") or []) if isinstance(v, dict)]
        if vs:
            first_s = str(vs[0].get("createdAt") or "")[:16].replace("T", " ")
            last_s = str(vs[-1].get("createdAt") or "")[:16].replace("T", " ")
            lines.append(f"首次提交：{first_s or '—'}")
            lines.append(f"最新提交：{last_s or '—'}（V{vs[-1].get('version', len(vs))}）")
        else:
            lines.append(f"提交时间：{str(o.get('submittedAt') or '—')[:16].replace('T', ' ')}")
        if o.get("lockedAt"):
            lines.append(f"锁定时间：{str(o.get('lockedAt'))[:16].replace('T', ' ')}")
        if o.get("returnedAt"):
            kind = "返修退回" if o.get("returnedKind") == "rework" else "退回"
            lines.append(f"{kind}时间：{str(o.get('returnedAt'))[:16].replace('T', ' ')}")
        return show, "\n".join(lines)

    def _show_more_cards(self):
        """待确认页：追加渲染下一批 30 张卡片。"""
        try:
            cur = max(1, int(self._card_limit or CONFIRM_CARD_PAGE_SIZE))
        except Exception:
            cur = CONFIRM_CARD_PAGE_SIZE
        self._card_limit = cur + CONFIRM_CARD_PAGE_SIZE
        self._fill(force=True, keep_order=True)

    def _update_cards_more(self, total_n, shown_n):
        try:
            if total_n > shown_n:
                self.cards_more_lbl.setText(
                    f"已显示 {shown_n} / {total_n} 张（为避免卡顿分批加载，点右侧继续显示）")
                self.cards_more_bar.setVisible(True)
            else:
                self.cards_more_bar.setVisible(False)
        except Exception:
            pass

    def _flash_moved(self, oids):
        """确认 / 退回等状态变化重排后：短暂高亮卡片；不在视野内则滚到它，避免找不到卡片。"""
        for oid in (oids or []):
            card = (self._cards or {}).get(oid)
            if card is None:
                continue
            try:
                if not card.isVisible():
                    self.scroll.ensureWidgetVisible(card, 0, 80)
                card.flash()
            except RuntimeError:
                pass
            except Exception:
                pass

    def _cancel_detect(self):
        """中断检测：停止当前正在检测的视频，并清空后面排队的检测任务。"""
        try:
            if not self.detecting and not self.detect_queue:
                try:
                    self.btn_cancel_detect.setVisible(False)
                except Exception:
                    pass
                return
            ver_by_oid = {}
            for o in (self.orders_all or []):
                try:
                    ver_by_oid[o.get("orderId") or ""] = int(o.get("version") or 0)
                except Exception:
                    ver_by_oid[o.get("orderId") or ""] = 0
            # 当前正在检测 + 排队中的都记入“本次运行不自动重检”，避免自动刷新马上又启动
            for oid in list(self.detecting):
                self._detect_skipped.add((oid, ver_by_oid.get(oid, 0)))
            for oid, _force in list(self.detect_queue):
                self._detect_skipped.add((oid, ver_by_oid.get(oid, 0)))
            self.detect_queue = []
            ev = self._detect_cancel
            if ev is not None:
                ev.set()
            try:
                self.btn_cancel_detect.setText("正在中断…")
                self.btn_cancel_detect.setEnabled(False)
            except Exception:
                pass
            try:
                self.mw.statusBar().showMessage(
                    "已请求中断检测：停止当前检测并清空排队任务（不会保留不完整的检测结果）", 6000)
            except Exception:
                pass
            if not self.detecting and (self.detect_worker is None or not self.detect_worker.isRunning()):
                self._hide_detect_controls()
        except Exception:
            pass

    def _hide_detect_controls(self):
        try:
            self.detect_bar.setVisible(False)
            self.detect_bar.setRange(0, 1)
            self.detect_bar.setValue(0)
            self.detect_bar.setFormat("检测中…")
        except RuntimeError:
            pass
        except Exception:
            pass
        try:
            self.btn_cancel_detect.setVisible(False)
            self.btn_cancel_detect.setText("中断检测")
            self.btn_cancel_detect.setEnabled(True)
        except RuntimeError:
            pass
        except Exception:
            pass

    @staticmethod
    def _mk_action_btn(sp):
        b = QPushButton(sp.get("text") or "")
        b.setObjectName(sp.get("obj") or "opBtn")
        if sp.get("style"):
            b.setStyleSheet(sp["style"])
        b.setToolTip(sp.get("tip") or "")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        cb = sp.get("cb")
        if cb is not None:
            b.clicked.connect(lambda _=False, _cb=cb: _cb())
        return b

    def _make_row_actions(self, o):
        """（兼容）横向操作按钮条。"""
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(4, 2, 4, 2)
        h.setSpacing(4)
        for sp in self._action_specs(o):
            h.addWidget(self._mk_action_btn(sp))
        h.addStretch(1)
        return w

    def _make_card_actions(self, o):
        """卡片操作按钮条（在右侧信息下方）：放不下时自动换行。"""
        bar = CardActionBar()
        for sp in self._action_specs(o):
            b = self._mk_action_btn(sp)
            try:
                b.setMinimumWidth(0)
                b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            except Exception:
                pass
            bar.add_button(b)
        return bar

    # ---------------- 预览（系统默认播放器）

    def _preview_path(self, path):
        fp = (path or "").strip()
        if not fp or not Path(fp).is_file():
            Toast.warn(self, "无法预览", "成片文件不存在（可能已被清理）：\n" + (fp or "（无路径）"))
            return False
        try:
            os.startfile(fp)
            try:
                self.mw.statusBar().showMessage(f"已用系统默认播放器打开：{Path(fp).name}", 5000)
            except Exception:
                pass
            return True
        except Exception as e:
            Toast.warn(self, "无法预览", f"调用系统播放器失败：{e}\n\n文件：{fp}")
            return False

    def _preview_order(self, oid):
        o = self._order_by_id(oid)
        if not o:
            return False
        fp = self._version_path(o)
        ver = self._view_version(o)
        if not self._preview_path(fp):
            return False
        latest = int(o.get("version") or 0)
        if ver and latest and ver != latest:
            try:
                self.mw.statusBar().showMessage(
                    f"正在预览：{oid} 的 V{ver}（旧版）；统计与锁定条数仍按最新版 V{latest}", 6000)
            except Exception:
                pass
        return True

    def _on_row_double_clicked(self, row, col):
        """（兼容）按卡片序号触发预览；卡片本体用双击信号。"""
        if 0 <= row < len(self.row_oids):
            self._preview_order(self.row_oids[row])

    # ---------------- 软删除记录（移到共享盘回收站）

    def _delete_order_by_id(self, oid):
        o = self._order_by_id(oid)
        if not o:
            return False
        ret = QMessageBox.question(
            self, "删除记录",
            f"确认删除这一单的记录？\n\n"
            f"单号：{oid}\n"
            f"剪辑师：{o.get('editor') or ''}{'（自剪）' if o.get('source') == 'owner_self' else ''}\n"
            f"客户群：{order_group_name(o)}\n"
            f"{o.get('tier', '')} · V{o.get('version', 1)} · {billing.fmt_count(o.get('count', 0))} 条 · {o.get('statusText', '')}\n\n"
            "删除后：订单目录和成片文件会移到共享盘 _系统\\_回收站\\orders\\，必要时可从回收站手动恢复；\n"
            "列表和统计数据立即不再计入该单。确定删除吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return False
        try:
            res = self.mw.store.delete_order(oid, by=self._owner())
        except Exception as e:
            Toast.warn(self, "删除记录失败", f"{oid}\n{e}\n\n（文件被占用时请先关闭正在播放/打开该成片的程序后重试；本次未删除任何内容）")
            return False
        self.orders_all = [x for x in self.orders_all if x.get("orderId") != oid]
        self.checked.discard(oid)
        self.row_oids = [x for x in self.row_oids if x != oid]
        try:
            self.mw.statusBar().showMessage(
                f"已删除记录：{oid} → 已移到回收站 {res.get('recycled')}（可从 _系统\\_回收站 手动恢复）", 10000)
        except Exception:
            pass
        Toast.info(self, "已删除记录", f"{oid} 已移到回收站：\n{res.get('recycled')}\n\n列表与统计已刷新，不再计入这一单。")
        QTimer.singleShot(0, lambda _oid=oid: self._apply_orders_local(removed_oids=[_oid]))
        try:
            tab = self.mw._find_tab("统计")
            if tab is not None and hasattr(tab, "refresh"):
                tab.refresh()
        except Exception:
            pass
        return True

    def _fill_fingerprint(self, vis, total_n=None, shown_n=None):
        """当前卡片要展示的数据快照：与上次一致时不重建卡片（避免定时刷新闪烁、丢失焦点/滚动）。"""
        parts = []
        for o in vis:
            rv = o.get("review") or {}
            hits = tuple((h.get("type"), h.get("text"), h.get("timeSec"), h.get("image"))
                         for h in (rv.get("hits") or []))
            parts.append((
                o.get("orderId"), o.get("status"), o.get("editor"), o.get("source"),
                o.get("tier"), o.get("version"), o.get("durationSec"), o.get("count"),
                order_group_name(o), o.get("groupKey"),
                rv.get("status"), rv.get("error"), rv.get("checkedAt"), rv.get("frames"), hits,
                o.get("statusText"), o.get("returnReason"),
                o.get("returnedKind"),
                tuple((n.get("time"), n.get("text")) for n in (o.get("feedbackNotes") or [])),
                tuple(o.get("feedbackImages") or []),
                o.get("lockedAt"), o.get("submittedAt"), o.get("returnedAt"),
                o.get("orderId") in self.detecting,
                o.get("reviseCount"), o.get("countAdjust"),
                tuple((a.get("delta"), a.get("fault"), a.get("reason"), a.get("rev"), a.get("declined"),
                       a.get("kind")) for a in (o.get("adjustList") or []) if isinstance(a, dict)),
            ))
        if total_n is None:
            total_n = len(parts)
        if shown_n is None:
            shown_n = len(parts)
        return (self.filter_combo.currentText(), self.editor_combo.currentText(),
                self._detect_mode(), int(total_n), int(shown_n), tuple(parts))

    def _fill(self, force=True, keep_order=False):
        prev_oid = self._selected_oid()
        if self._ver_sel:
            ids = {o["orderId"] for o in self.orders_all}
            self._ver_sel = {k: v for k, v in self._ver_sel.items() if k in ids}
        vis_all = self._visible_orders()
        # 视图上下文（号主 / 筛选 / 剪辑师 / 管理员号主）：变化时重置分批显示为前 30 张
        ctx = (self._is_admin(), self._owner() if not self._is_admin() else self._admin_owner_sel(),
               self.filter_combo.currentText(), self.editor_combo.currentText())
        if ctx != self._card_ctx:
            self._card_ctx = ctx
            self._card_limit = CONFIRM_CARD_PAGE_SIZE
        self._cards_total = len(vis_all)
        try:
            _lim = max(1, int(self._card_limit or CONFIRM_CARD_PAGE_SIZE))
        except Exception:
            _lim = CONFIRM_CARD_PAGE_SIZE
        vis = vis_all[:_lim]
        new_state = {o.get("orderId"): self._row_state_key(o) for o in vis}
        if keep_order and self.row_oids:
            # 仅状态没变的就地更新（改档 / 改客群 / 备注等）保留原卡片位置，避免无谓跳动；
            # 确认 / 退回等状态变化一律立刻按新规则重排（已锁定按锁定时间倒序、已退回按退回时间倒序）。
            cur_ids = set(self.row_oids)
            new_ids = {o.get("orderId") for o in vis}
            if cur_ids == new_ids and dict(getattr(self, "_row_state", {}) or {}) == new_state:
                pos = {oid: i for i, oid in enumerate(self.row_oids)}
                vis = sorted(vis, key=lambda o: pos.get(o.get("orderId"), 1 << 30))
        fp = self._fill_fingerprint(vis, total_n=len(vis_all), shown_n=len(vis))
        pending = sum(1 for o in self.orders_all if o["status"] == "pending")
        locked = sum(1 for o in self.orders_all if o["status"] == "locked")
        _pfx = "管理员视图 · 全部号主" if self._is_admin() else "我名下"
        if not force and fp == self._fill_fp:
            self._row_state = new_state
            self.info_lbl.setText(f"{_pfx}共 {len(self.orders_all)} 单：待确认 {pending} · 已锁定 {locked} · 当前显示 {len(vis)} 条")
            self._apply_selection()
            self._sync_views()
            self._update_cards_more(len(vis_all), len(vis))
            return
        self._fill_fp = fp
        scroll_v = None
        if keep_order:
            try:
                scroll_v = int(self.scroll.verticalScrollBar().value())
            except Exception:
                scroll_v = None
        self._render_cards(vis, restore_scroll=scroll_v)
        self._row_state = new_state
        self.info_lbl.setText(f"{_pfx}共 {len(self.orders_all)} 单：待确认 {pending} · 已锁定 {locked} · 当前显示 {len(vis)} 条")
        self._update_cards_more(len(vis_all), len(vis))
        if prev_oid and prev_oid in self.row_oids:
            self._sel_oid = prev_oid
        else:
            self._sel_oid = None
        self._apply_selection()
        self._on_select()
        self._sync_views()

    # ---------------- 卡片墙

    def _card_sig(self, o):
        """卡片内容指纹：内容没变的卡片直接复用（不重建、不闪、不打断滚动）。"""
        rv_txt, rv_c = self._review_text(o)
        try:
            p = self._version_path(o) or ""
        except Exception:
            p = o.get("filePath") or ""
        return (
            o.get("status"), o.get("statusText"),
            (o.get("editor") or "") + ("（自剪）" if o.get("source") == "owner_self" else ""),
            o.get("groupKey"), order_group_name(o),
            o.get("tier"), float(o.get("count") or 0), o.get("durationSec"),
            int(o.get("version") or 0),
            tuple(int(v.get("version") or 0) for v in (o.get("versions") or []) if isinstance(v, dict)),
            o.get("lockedAt") or "", o.get("submittedAt") or "", o.get("returnedAt") or "",
            bool(order_rework_resubmitted(o)),
            rv_txt, rv_c, p, self._detect_mode(),
            int(o.get("reviseCount") or 0), float(o.get("countAdjust") or 0),
            tuple((a.get("delta"), a.get("fault"), a.get("reason"), a.get("rev"), a.get("declined"),
                   a.get("kind")) for a in (o.get("adjustList") or []) if isinstance(a, dict)),
        )

    def _render_cards(self, vis, restore_scroll=None):
        """按当前可见订单增量更新卡片墙：只重建内容变化的卡片，只移动位置变化的卡片。"""
        grid = self.card_grid
        old_cards = dict(self._cards or {})
        new_cards = {}
        new_oids = []
        try:
            self.card_area.setUpdatesEnabled(False)
            for o in vis:
                oid = o["orderId"]
                sig = self._card_sig(o)
                card = old_cards.get(oid)
                if card is not None and getattr(card, "_sig", None) == sig:
                    new_cards[oid] = card
                else:
                    if card is not None:
                        # 内容变了：旧的从网格移除再销毁（新卡片位置由 _relayout 增量补上）
                        try:
                            grid.removeWidget(card)
                        except Exception:
                            pass
                        self._card_pos.pop(oid, None)
                        try:
                            card.hide()
                            card.setParent(None)
                            card.deleteLater()
                        except Exception:
                            pass
                    card = self._make_card(o)
                    try:
                        card._sig = sig
                    except Exception:
                        pass
                    new_cards[oid] = card
                new_oids.append(oid)
            for oid, c in old_cards.items():
                if oid not in new_cards:
                    try:
                        grid.removeWidget(c)
                    except Exception:
                        pass
                    self._card_pos.pop(oid, None)
                    try:
                        c.hide()
                        c.setParent(None)
                        c.deleteLater()
                    except Exception:
                        pass
            self._cards = new_cards
            self.row_oids = new_oids
            self._thumb_cards = {}
            for c in new_cards.values():
                if getattr(c, "thumb_key", ""):
                    self._thumb_cards[c.thumb_key] = c
            for oid in list(self._card_pos):
                if oid not in new_cards:
                    self._card_pos.pop(oid, None)
        finally:
            self.card_area.setUpdatesEnabled(True)
        self._relayout()
        self._schedule_thumbs()
        if restore_scroll is not None:
            self._restore_scroll(restore_scroll)
            QTimer.singleShot(0, lambda v=int(restore_scroll): self._restore_scroll(v))

    def _restore_scroll(self, value):
        try:
            vsb = self.scroll.verticalScrollBar()
            if vsb is not None:
                vsb.setValue(max(0, min(int(value), vsb.maximum())))
        except Exception:
            pass

    def _apply_orders_local(self, updated=None, removed_oids=()):
        """把本地已知的最新订单（确认 / 改档 / 退回 / 删除的返回值）就地写回并刷新卡片。
        不再走 all_orders + 客群扫描（那一步要读共享盘、1~2 秒，卡顿就是这么来的）。"""
        try:
            lst = list(self.orders_all)
            by_id = {x.get("orderId"): i for i, x in enumerate(lst)}
            old_state = {x.get("orderId"): self._row_state_key(x) for x in lst}
            moved = []
            for st in (updated or []):
                if not isinstance(st, dict):
                    continue
                oid = st.get("orderId") or ""
                if not oid:
                    continue
                i = by_id.get(oid)
                if i is None:
                    lst.append(st)
                    by_id[oid] = len(lst) - 1
                else:
                    lst[i] = st
                if old_state.get(oid) != self._row_state_key(st):
                    moved.append(oid)
            if removed_oids:
                rem = set(removed_oids)
                lst = [x for x in lst if x.get("orderId") not in rem]
            self.orders_all = lst
            self._fill(force=False, keep_order=True)
            self._flash_moved(moved)
            self._enqueue_missing()
        except Exception:
            pass

    def _make_card(self, o):
        oid = o["orderId"]
        card = OwnerConfirmCard(oid)
        self._set_card_width(card, self._card_w)
        try:
            # 竖屏 9:16 首帧：宽度按卡片宽自适应，高度严格 16:9 竖版
            tw = max(104, min(150, int(self._card_w * 0.34)))
            card.set_thumb_size(tw, max(150, int(round(tw * 16.0 / 9.0))))
        except Exception:
            pass

        if len(o.get("versions") or []) > 1:
            ver_widget = self._make_version_combo(o)
            ver_widget.setFixedWidth(92)
        else:
            ver_widget = "V%d" % int(o.get("version") or 1)

        group_widget = self._make_group_combo(o)
        try:
            group_widget.setMinimumWidth(100)
        except Exception:
            pass
        try:
            card._group_cb = group_widget
        except Exception:
            pass

        if o["status"] in ("pending", "locked"):
            tier_widget = self._make_tier_combo(o)
            tier_widget.setFixedWidth(80)
        else:
            tier_widget = o.get("tier") or ""

        rv_txt, rv_c = self._review_text(o)
        tm, tm_tip = self._card_time_info(o)
        cnt = billing.fmt_count(o.get("count"))
        _ed_txt = (o.get("editor") or "") + ("（自剪）" if o.get("source") == "owner_self" else "")
        if o.get("status") == "pending" and order_rework_resubmitted(o):
            _ed_txt += " · 返修重交"
        _adj_txt, _adj_tip = count_adjust_display(o, owner_view=True)
        card.bind(
            editor_text=_ed_txt,
            version_widget=ver_widget,
            group_widget=group_widget,
            tier_widget=tier_widget,
            count_text="%s 条" % cnt,
            review_text=rv_txt,
            review_color=rv_c,
            dur_text=billing.fmt_duration(o.get("durationSec") or 0),
            time_text=tm,
            time_tip=tm_tip,
            adjust_text=_adj_txt,
            adjust_tip=_adj_tip,
            action_widget=self._make_card_actions(o),
        )
        try:
            card._prio_high = bool(o.get("status") == "pending")
        except Exception:
            pass
        card.clicked.connect(self._on_card_clicked)
        card.doubleClicked.connect(self._on_card_double_clicked)
        try:
            p = self._version_path(o) or ""
        except Exception:
            p = o.get("filePath") or ""
        if p:
            card.thumb_path = p
            try:
                if o.get("_thumb_key") and o.get("_thumb_key_path") == p:
                    card.thumb_key = o["_thumb_key"]
                else:
                    card.thumb_key = self._thumb_cache.key_for(p)
            except Exception:
                card.thumb_key = ""
            if card.thumb_key:
                self._thumb_cards[card.thumb_key] = card
        return card

    def _set_card_width(self, card, w):
        """固定卡片显示宽度，但不把最小宽度撑大（否则滚动区无法收窄，列数算不准）。"""
        try:
            card.setFixedWidth(int(w))
            card.setMinimumWidth(0)
        except Exception:
            pass

    def _relayout(self):
        """按滚动区可用宽度重排卡片：每行卡片数自适应；只对位置变化的卡片重新放置。"""
        if self._relayouting:
            return
        self._relayouting = True
        try:
            try:
                avail = int(self.scroll.viewport().width()) - 18
            except Exception:
                avail = CARD_W
            avail = max(CARD_MIN_W, avail)
            cols = max(1, int((avail + CARD_GAP) // (CARD_W + CARD_GAP)))
            w = int((avail - (cols - 1) * CARD_GAP) // cols)
            w = max(CARD_MIN_W, min(CARD_MAX_W, w))
            if w != self._card_w:
                self._card_w = w
                for c in self._cards.values():
                    self._set_card_width(c, w)
            self._card_cols = cols
            grid = self.card_grid
            if cols != self._grid_cols:
                for c in range(max(cols, 1), 64):
                    grid.setColumnStretch(c, 0)
                for c in range(max(cols, 1)):
                    grid.setColumnStretch(c, 0)
                self._grid_cols = cols
            placed = set()
            for i, oid in enumerate(self.row_oids):
                card = self._cards.get(oid)
                if card is None:
                    continue
                pos = (i // cols, i % cols)
                placed.add(oid)
                if self._card_pos.get(oid) != pos:
                    grid.addWidget(card, pos[0], pos[1])
                    self._card_pos[oid] = pos
            for oid in list(self._card_pos):
                if oid not in placed:
                    self._card_pos.pop(oid, None)
        except Exception:
            pass
        finally:
            self._relayouting = False
        # 位置变了 / 新卡片加入：重新按可见区请求缩略图
        self._schedule_thumbs()

    def _on_card_clicked(self, oid):
        if self._sel_oid == oid:
            return
        self._sel_oid = oid
        self._apply_selection()
        self._on_select()

    def _on_card_double_clicked(self, oid):
        self._preview_order(oid)

    def _apply_selection(self):
        for oid, card in self._cards.items():
            try:
                card.set_selected(oid == self._sel_oid)
            except Exception:
                pass

    # ---------------- 卡片首帧缩略图（后台解码 + 缓存 + 仅解可见区）

    def _schedule_thumbs(self):
        try:
            t = getattr(self, "_thumb_timer", None)
            if t is None:
                t = QTimer(self)
                t.setSingleShot(True)
                t.setInterval(120)
                t.timeout.connect(self._request_visible_thumbs)
                self._thumb_timer = t
            t.start()
        except RuntimeError:
            pass

    def _request_visible_thumbs(self):
        cards = [self._cards[oid] for oid in (self.row_oids or []) if oid in (self._cards or {})]
        if not cards:
            return
        try:
            vp = self.scroll.viewport()
            vrect = vp.rect()
        except Exception:
            vp = None
            vrect = None
        cols = max(1, int(self._card_cols or 1))
        near = 240        # 可视区上下各预留一段，滚动时不闪
        n = len(cards)
        skip_until = -1
        for i, card in enumerate(cards):
            if i < skip_until:
                continue
            if vrect is not None:
                try:
                    if i % cols == 0:
                        # 每行只量第一张：远在可视区上方的整行跳过，远在下方的直接结束
                        row_top = card.mapTo(vp, QPoint(0, 0)).y()
                        row_h = card.height() or 1
                        if row_top > vrect.bottom() + near:
                            break
                        if row_top + row_h < vrect.top() - near:
                            skip_until = min(n, i + cols)
                            continue
                    tl = card.mapTo(vp, QPoint(0, 0))
                    if not vrect.intersects(QRect(tl, card.size()).adjusted(0, -near, 0, near)):
                        continue
                except Exception:
                    pass
            if card.thumb_done or not card.thumb_key:
                continue
            data = self._thumb_cache.get(card.thumb_key)
            if data is not None:
                try:
                    pm = QPixmap()
                    if pm.loadFromData(data):
                        card.set_thumb(pm)
                        continue
                except Exception:
                    pass
            if card.thumb_key in self._thumb_pending:
                continue
            self._thumb_pending.add(card.thumb_key)
            try:
                self._thumb_cache.request(card.thumb_key, card.thumb_path,
                                          high=bool(getattr(card, "_prio_high", False)))
            except TypeError:
                self._thumb_cache.request(card.thumb_key, card.thumb_path)
            except Exception:
                self._thumb_pending.discard(card.thumb_key)

    def _on_thumb_ready(self, key, data):
        self._thumb_pending.discard(key)
        try:
            pm = QPixmap()
            if not pm.loadFromData(data):
                return
        except Exception:
            return
        # 同一个成片可能被多张卡片引用：按 key 批量刷新
        for card in list(self._cards.values()):
            try:
                if card.thumb_key == key and not card.thumb_done:
                    card.set_thumb(pm)
            except Exception:
                pass

    def _on_thumb_failed(self, key):
        self._thumb_pending.discard(key)
        for card in list(self._cards.values()):
            try:
                if card.thumb_key == key and not card.thumb_done:
                    card.thumb_done = True
                    card.thumb.setText("无首帧")
            except Exception:
                pass

    # ---------------- 兼容接口（卡片墙取代表格后，供测试 / 外部调用）

    def card_count(self):
        return len(self._cards)

    def card_at(self, idx):
        try:
            return self._cards[self.row_oids[idx]]
        except Exception:
            return None

    def oid_at(self, idx):
        try:
            return self.row_oids[idx]
        except Exception:
            return None

    def card_for(self, oid):
        return self._cards.get(oid)

    def group_combo_for(self, oid):
        card = self._cards.get(oid)
        if card is None:
            return None
        for cb in card.findChildren(QComboBox):
            if cb.objectName() == "cardGroup":
                return cb
        return None

    def tier_combo_for(self, oid):
        card = self._cards.get(oid)
        if card is None:
            return None
        for cb in card.findChildren(QComboBox):
            if cb.objectName() == "cardTier":
                return cb
        return None

    def action_buttons_for(self, oid):
        card = self._cards.get(oid)
        if card is None:
            return []
        return list(card.actions_box.findChildren(QPushButton))

    def select_oid(self, oid):
        self._sel_oid = oid
        self._apply_selection()
        self._on_select()

    def _selected_oid(self):
        return self._sel_oid

    def _selected_order(self):
        oid = self._selected_oid()
        return next((o for o in self.orders_all if o["orderId"] == oid), None)

    @staticmethod
    def _feedback_text(o):
        notes = o.get("feedbackNotes") or []
        imgs = o.get("feedbackImages") or []
        if not (notes or imgs):
            return ("已退回：" + (o.get("returnReason") or "")) if o.get("status") == "returned" else ""
        kind = "已返修" if o.get("returnedKind") == "rework" else "已退回"
        bits = []
        if notes:
            bits.append("；".join(f"{n.get('time') or '--:--'} {n.get('text') or ''}".strip()
                                  for n in notes)[:400])
        elif o.get("returnReason"):
            bits.append(o.get("returnReason") or "")
        if imgs:
            names = "、".join(Path(p).name for p in imgs[:5])
            bits.append(f"截图 {len(imgs)} 张（{names}{'…' if len(imgs) > 5 else ''}）")
        return f"{kind}给剪辑师：" + " ".join(bits)

    def _on_select(self):
        o = self._selected_order()
        self.hits_list.clear()
        try:
            self.fb_lbl.setText("")
        except Exception:
            pass
        self.btn_feedback.setEnabled(False)
        self.btn_feedback.setText("一键反馈给剪辑师")
        if not o:
            self.sel_lbl.setText("未选中")
            self.review_lbl.setText("选中一单查看检测结果")
            return
        if o["status"] in ("pending", "locked"):
            self.btn_feedback.setEnabled(True)
            self.btn_feedback.setText("一键反馈给剪辑师" if o["status"] == "pending" else "返修（反馈给剪辑师）")
        try:
            self.fb_lbl.setText(self._feedback_text(o))
        except Exception:
            pass
        self.sel_lbl.setText(
            f"已选：{o['orderId']} · {order_group_name(o)} · {o['tier']} · {billing.fmt_duration(o['durationSec'])} → {billing.fmt_count(o['count'])} 条 · {o['statusText']}"
        )
        rv = o.get("review")
        if not rv:
            _after = o.get("status") != "pending"
            if o["orderId"] in self.detecting:
                _tip = "（检测中…）"
            elif self._detect_mode() == "manual" and self._view_parent is None:
                _tip = "，点卡片里『重新检测』" if _after else "，点卡片里『检测』"
            elif self._view_parent is not None:
                _tip = "，点主窗口卡片里『检测』" if self._detect_mode() == "manual" else "，由主窗口自动检测"
            else:
                _tip = "（自动检测模式：刷新 / 来新单时自动检测；点右上『检测』方式切到手动检测）"
            self.review_lbl.setText("尚未检测" + _tip)
            return
        if rv.get("status") == "error":
            self.review_lbl.setText("检测失败：" + (rv.get("error") or ""))
            return
        eng = rv.get("engines", {})
        hits = rv.get("hits") or []
        self.review_lbl.setText(
            f"检测于 {rv.get('checkedAt', '')[11:19]} · {rv.get('frames', 0)} 帧 · 二维码:{eng.get('qr', '?')} · 文字:{eng.get('ocr', '?')}"
            + (f" · 命中 {len(hits)} 项（双击查看截图）" if hits else " · 未发现三类信息")
        )
        for h in hits:
            img = Path(o["dir"]) / f"review_v{int(o['version']):03d}" / (h.get("image") or "")
            txt = f"[{detect.TYPE_LABELS.get(h['type'], h['type'])}] {billing.fmt_duration(h['timeSec'])}  {h['text']}"
            it = QListWidgetItem(txt)
            it.setData(Qt.ItemDataRole.UserRole, str(img) if h.get("image") else "")
            self.hits_list.addItem(it)

    def _open_hit_image(self, item):
        p = item.data(Qt.ItemDataRole.UserRole)
        if p and Path(p).exists():
            os.startfile(p)
        else:
            Toast.info(self, "截图", "该命中没有保存截图（或无命中）。")

    # ---------------- actions

    def _confirm_orders(self, oids):
        orders = []
        skipped = 0
        seen = set()
        for oid in oids:
            if oid in seen:
                continue
            seen.add(oid)
            o = self._order_by_id(oid)
            if not o:
                continue
            if o["status"] != "pending":
                skipped += 1
                continue
            orders.append(o)
        if not orders:
            Toast.info(self, "确认锁定", "选中的单里没有可确认的待确认单（已锁定 / 已退回的已跳过）。")
            return
        # 修改满 3 次（版本 V2/V3/V4…）且本轮修改还没做过人工判定：确认前先让号主判定 +N / 不加条
        judged = []
        skip_judge = 0
        for o in orders:
            try:
                if int(o.get("reviseCount") or 0) >= 3 and self._need_count_judge(o):
                    upd = self._adjust_order(o["orderId"], then_confirm=True)
                    if upd is None:
                        skip_judge += 1
                        continue
                    o = upd if isinstance(upd, dict) else (self._order_by_id(o["orderId"]) or o)
            except Exception:
                pass
            judged.append(o)
        orders = judged
        skipped += skip_judge
        if not orders:
            Toast.info(self, "确认锁定", "未确认（修改次数判定已取消或没有可确认的单）。")
            return
        if len(orders) == 1:
            o = orders[0]
            title = "确认锁定"
            text = (
                f"确认锁定这一单？\n\n{o['orderId']}\n剪辑师：{o['editor']}\n客户群：{order_group_name(o)}\n"
                f"{o['tier']} · V{o['version']} · {billing.fmt_duration(o['durationSec'])} → {billing.fmt_count(o['count'])} 条\n\n"
                "锁定后计入台账；之后如档位有误，仍可在待确认页的『档位』列直接下拉修改（会按新档位重算条数与统计）。"
            )
        else:
            lines = [f"{o['orderId']} · {o['editor']} · {order_group_name(o)} · {o['tier']} · {billing.fmt_count(o['count'])} 条"
                     for o in orders[:12]]
            more = f"\n… 另有 {len(orders) - 12} 单" if len(orders) > 12 else ""
            title = "批量确认锁定"
            text = f"确认批量锁定以下 {len(orders)} 单？\n\n" + "\n".join(lines) + more + "\n\n锁定后计入台账；之后如档位有误，仍可在待确认页的『档位』列直接下拉修改。"
        ret = QMessageBox.question(
            self, title, text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        ok_n = 0
        fails = []
        confirmed = []
        for o in orders:
            try:
                st = self.mw.store.confirm_order(o["orderId"], self._actor(o))
                ok_n += 1
                self.checked.discard(o["orderId"])
                if st:
                    confirmed.append(st)
            except Exception as e:
                fails.append(f"{o['orderId']}：{e}")
        if len(orders) > 1 or fails:
            msg = f"已确认 {ok_n} 单" + (f"，跳过 {skipped} 单" if skipped else "")
            if fails:
                msg += "\n\n失败：\n" + "\n".join(fails[:8])
            QMessageBox.information(self, "确认完成", msg)
        if fails or not confirmed:
            QTimer.singleShot(0, self.refresh)
        else:
            # 就地更新：不重新读盘/扫群，卡片原地换成已锁定按钮，滚动位置不动
            QTimer.singleShot(0, lambda _ok=confirmed: self._apply_orders_local(_ok))

    def _confirm_selected(self):
        o = self._selected_order()
        if o:
            self._confirm_orders([o["orderId"]])

    def _change_tier_by_id(self, oid):
        o = self._order_by_id(oid)
        if not o:
            return
        if o["status"] not in ("pending", "locked"):
            Toast.info(self, "不能改档", "只有「待确认」或「已锁定」的单可以改档位；已退回的单请等剪辑师重新提交。")
            return
        tiers = list(billing.TIERS)
        new_tier, ok = QInputDialog.getItem(self, "修改档位", f"当前档位：{o['tier']}（{billing.fmt_count(o['count'])} 条）\n选新档位：", tiers, tiers.index(o["tier"]), False)
        if not ok or not new_tier or new_tier == o["tier"]:
            return
        st = None
        try:
            st = self.mw.store.change_tier(o["orderId"], new_tier, by=self._owner())
            Toast.info(self, "已改档", f"{o['orderId']}：{o['tier']} → {new_tier}\n按最终版时长 {billing.fmt_duration(st['durationSec'])} 重新折算为 {billing.fmt_count(st['count'])} 条。")
        except Exception as e:
            Toast.warn(self, "改档失败", str(e))
        if st:
            QTimer.singleShot(0, lambda _st=st: self._apply_orders_local([_st]))
        else:
            QTimer.singleShot(0, self.refresh)

    def _change_tier_selected(self):
        o = self._selected_order()
        if o:
            self._change_tier_by_id(o["orderId"])

    def _feedback_selected(self):
        o = self._selected_order()
        if o:
            self._feedback_for(o["orderId"])

    def _feedback_for(self, oid, kind=""):
        """打开反馈/返修窗口：自动带上检测信息，备注按「时间·修改内容」，可插截图；发送后退回给剪辑师。"""
        o = self._order_by_id(oid)
        if not o:
            return
        if o["status"] not in ("pending", "locked"):
            Toast.info(self, "不能反馈", "只有「待确认」或「已锁定」的单可以反馈 / 返修；已退回的单请等剪辑师重新提交。")
            return
        is_rework = (kind == "rework") or (o["status"] == "locked")
        title = ("返修反馈给剪辑师 — " if is_rework else "一键反馈给剪辑师 — ") + o["orderId"]
        action = "发起返修（反馈给剪辑师）" if is_rework else "发送反馈并退回修改"
        hint = ("已确认成片返修：退回后不计入已锁定台账，剪辑师修改重交后需再次确认"
                if is_rework else "退回给剪辑师修改")
        dlg = FeedbackDialog(self, o, title=title, action_text=action, status_hint=hint)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        notes = dlg.result_notes
        imgs = dlg.result_images
        reason = dlg.result_reason
        if not notes and not imgs:
            Toast.info(self, "反馈", "没有填写备注或插入截图，已取消。")
            return
        st = None
        try:
            st = self.mw.store.return_order(
                o["orderId"], self._owner(), reason,
                notes=notes, images=imgs,
                kind="rework" if is_rework else "return")
            self.checked.discard(o["orderId"])
        except Exception as e:
            Toast.warn(self, "反馈失败", str(e))
            return
        kw = "返修反馈"
        tip = (f"{kw}已发送给剪辑师 {o['editor']}：{len(notes)} 条修改点"
               + (f" + {len(imgs)} 张截图" if imgs else "")
               + f"\n剪辑师修改重交后需再次确认（{st.get('statusText') if st else '已退回'}）。")
        try:
            Toast.info(self, kw, tip)
        except Exception:
            pass
        if st:
            QTimer.singleShot(0, lambda _st=st: self._apply_orders_local([_st]))
        else:
            QTimer.singleShot(0, self.refresh)

    def _return_by_id(self, oid):
        o = self._order_by_id(oid)
        if not o:
            return
        if o["status"] != "pending":
            Toast.info(self, "不能退回", "只有「待确认」的单可以退回；已锁定的单请点『返修』。")
            return
        self._feedback_for(oid, kind="return")

    def _return_selected(self):
        o = self._selected_order()
        if o:
            self._return_by_id(o["orderId"])

    # ---------------- detection

    def _need_detect(self, o):
        if o["status"] != "pending" or o.get("review"):
            return False
        try:
            key = (o.get("orderId") or "", int(o.get("version") or 0))
        except Exception:
            key = (o.get("orderId") or "", 0)
        return key not in self._detect_skipped

    def _detect_enabled(self):
        """内容检测总开关（全局设置，开源版默认关闭）。"""
        try:
            return bool(gsettings.option("detect_enabled", False))
        except Exception:
            return False

    def _detect_mode(self):
        """检测模式：off = 关闭；auto = 刷新/来新单自动检测；manual = 只点『检测』按钮才检测。"""
        try:
            if not gsettings.option("detect_enabled", False):
                return "off"
        except Exception:
            return "off"
        return "auto" if str(gsettings.option("detect_mode", "manual") or "manual").strip().lower() == "auto" else "manual"

    def _detect_enabled(self):
        return self._detect_mode() != "off"

    def _apply_detect_mode_ui(self):
        # 检测按钮已挪到每张卡片里（待确认『检测』/ 已锁定·已退回『重新检测』），不再随手动/自动模式显示隐藏
        pass

    def _on_detect_mode_changed(self, *_):
        mode = "manual" if self.detect_mode_combo.currentIndex() == 1 else "auto"
        cfg = self.mw.cfg
        det = cfg.setdefault("detect", {})
        det["mode"] = mode
        cfg["auto_detect_on_refresh"] = (mode == "auto")
        try:
            appcfg.save_config(cfg)
        except Exception:
            pass
        self._apply_detect_mode_ui()
        try:
            # 手动检测才显示卡片内『检测 / 重新检测』按钮：切模式后立刻增删（保持卡片顺序与滚动位置）
            if getattr(self, "_view_parent", None) is None:
                self._fill(force=True, keep_order=True)
        except Exception:
            pass
        if mode == "auto":
            self._enqueue_missing()
        else:
            # 切到手动：清掉还没开始的自动检测队列（正在检测的那一个会自然结束）
            self.detect_queue = []
            Toast.info(self, "已切换为手动检测",
                       "之后刷新或来新单不会自动检测；需要检测时点顶部『检测』按钮。")

    def _enqueue_missing(self):
        if self._view_parent is not None:
            return
        if not self._detect_mode() == "auto":
            return
        if not self._detect_enabled():
            return
        for o in self.orders_all:
            if self._need_detect(o) and (o["orderId"], False) not in self.detect_queue and o["orderId"] not in self.detecting:
                self.detect_queue.append((o["orderId"], False))
        self._pump_detect()

    def _detect_all_missing(self):
        if self._view_parent is not None:
            return
        self._detect_skipped.clear()
        self.detect_queue = [(o["orderId"], False) for o in self.orders_all if o["status"] == "pending" and not o.get("review")]
        self._pump_detect()
        if not self.detect_queue and not self.detecting:
            Toast.info(self, "检测", "当前没有需要检测的待确认成片。")

    def _redetect_order(self, oid):
        if not oid:
            return
        try:
            if oid in self.detecting:
                Toast.info(self, "检测", "这一单正在检测中，请稍候…")
                return
            self._detect_skipped = {k for k in self._detect_skipped if k[0] != oid}
            self.detect_queue = [x for x in self.detect_queue if x[0] != oid]
            self.detect_queue.insert(0, (oid, True))
            self._pump_detect()
        except Exception:
            pass

    def _redetect_selected(self):
        o = self._selected_order()
        if not o:
            return
        self._redetect_order(o["orderId"])

    def _pump_detect(self):
        if self.detect_worker is not None and self.detect_worker.isRunning():
            return
        while self.detect_queue:
            oid, force = self.detect_queue.pop(0)
            o = next((x for x in self.orders_all if x["orderId"] == oid), None)
            if o is None:
                continue
            self.detecting.add(oid)
            cancel_ev = threading.Event()
            self._detect_cancel = cancel_ev
            self._refresh_review_cell(oid, "检测中…", C_BLUE)
            if o["orderId"] == self._selected_oid():
                self._on_select()
            try:
                self.detect_bar.setVisible(True)
                self.detect_bar.setRange(0, 0)
                self.detect_bar.setFormat("检测中…")
                self.btn_cancel_detect.setText("中断检测")
                self.btn_cancel_detect.setEnabled(True)
                self.btn_cancel_detect.setVisible(True)
            except RuntimeError:
                pass
            store = self.mw.store
            v = int(o["version"])
            fp = o.get("filePath") or ""
            fps = float(gsettings.option("detect_fps", 0.5) or 0.5)
            width = int((self.mw.cfg.get("detect") or {}).get("width", 640) or 640)
            out_dir = store.review_dir(oid, v)

            def job(progress, msg, oid=oid, v=v, fp=fp, out_dir=out_dir, fps=fps, width=width,
                    cancel_ev=cancel_ev):
                if not fp or not Path(fp).exists():
                    return {"status": "error", "error": "成片文件不存在", "hits": [], "version": v}
                res = detect.detect_video(fp, out_dir, fps=fps, width=width,
                                          progress_cb=lambda i, n: progress((i, n)),
                                          cancel_event=cancel_ev)
                res["version"] = v
                return res

            w = FnWorker(job)
            w.progress.connect(lambda payload, oid=oid: self._on_detect_progress(oid, payload))
            w.ok.connect(lambda res, oid=oid, v=v: self._on_detect_done(oid, v, res))
            w.fail.connect(lambda err, oid=oid, v=v: self._on_detect_done(oid, v, {"status": "error", "error": err, "hits": [], "version": v}))
            self.detect_worker = w
            w.start()
            return

    def _on_detect_progress(self, oid, payload):
        if isinstance(payload, tuple) and len(payload) == 2:
            i, n = payload
            if oid == self._selected_oid():
                self.review_lbl.setText(f"检测中… 第 {i}/{n} 帧")
            self._refresh_review_cell(oid, f"检测中 {i}/{n}", C_BLUE)
            try:
                n_i = int(n or 0)
                i_i = int(i or 0)
                self.detect_bar.setVisible(True)
                if n_i > 0:
                    self.detect_bar.setRange(0, n_i)
                    self.detect_bar.setValue(max(0, min(i_i, n_i)))
                    self.detect_bar.setFormat(f"检测 {i_i}/{n_i}")
                else:
                    self.detect_bar.setRange(0, 0)
                    self.detect_bar.setFormat("检测中…")
            except RuntimeError:
                pass

    def _on_detect_done(self, oid, v, res):
        res = res or {}
        cancelled = (res.get("status") == "cancelled")
        o = next((x for x in self.orders_all if x["orderId"] == oid), None)
        if cancelled:
            # 中断：不写 review（保留原有检测结果与截图），记入取消名单，自动刷新不再重复检测
            try:
                self._detect_skipped.add((oid, int(v or 0)))
            except Exception:
                pass
            if o is not None:
                rv_txt, rv_c = self._review_text(o)
                self._refresh_review_cell(oid, rv_txt, rv_c)
            try:
                self.mw.statusBar().showMessage(
                    "已中断检测（不会写入不完整的检测结果；需要时再点卡片『检测』或顶部『检测』重新开始）", 7000)
            except Exception:
                pass
        else:
            try:
                self.mw.store.save_review(oid, v, res)
            except Exception:
                pass
            if o is not None:
                o["review"] = res
            try:
                self._detect_skipped = {k for k in self._detect_skipped if k[0] != oid}
            except Exception:
                pass
            rv_txt, rv_c = self._review_text({"orderId": oid, "review": res})
            self._refresh_review_cell(oid, rv_txt, rv_c)
        self.detecting.discard(oid)
        if oid == self._selected_oid():
            self._on_select()
        self.detect_worker = None
        self._detect_cancel = None
        if cancelled:
            self._hide_detect_controls()
            return
        self._pump_detect()
        if self.detect_worker is None:
            self._hide_detect_controls()

    def _refresh_review_cell(self, oid, text, color):
        card = self._cards.get(oid)
        if card is None:
            return
        try:
            lb = card.review_lbl
            if lb is not None:
                lb.setText(text)
                lb.setStyleSheet("color:%s;font-weight:600;font-size:12px;" % (color or C_GRAY))
        except Exception:
            pass
        for v in list(getattr(self, "_views", ()) or ()):
            try:
                v._refresh_review_cell(oid, text, color)
            except Exception:
                pass


# ======================================================================
# 统计
# ======================================================================

class TaskRecycleDialog(QDialog):
    """任务大厅回收站：已删除的任务包（打开位置 / 恢复回原日期目录）。

    保留天数与设置里『自动清理』(retention_days) 保持一致：过期自动清理；0 天=不自动清理。
    """

    COLS = ["任务包", "号主", "任务日期", "删除时间", "删除人", "操作"]

    def __init__(self, tab, parent=None):
        par = parent if isinstance(parent, QWidget) else (tab if isinstance(tab, QWidget) else None)
        super().__init__(par)
        self.tab = tab
        self.mw = tab.mw
        self.restored = False
        self._rows = []
        self.setWindowTitle("回收站（已删除的任务包）")
        try:
            self.setWindowIcon(self.mw.windowIcon())
        except Exception:
            pass
        self.setMinimumSize(940, 520)
        self.resize(1080, 620)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        top = QHBoxLayout()
        self.hint = QLabel("")
        self.hint.setObjectName("muted")
        top.addWidget(self.hint, 1)
        b_ref = QPushButton("刷新")
        b_ref.setObjectName("ghost")
        b_ref.clicked.connect(self.reload)
        top.addWidget(b_ref)
        lay.addLayout(top)
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        style_table(self.table)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.itemDoubleClicked.connect(self._on_double)
        lay.addWidget(self.table, 1)
        self.reload()

    def _days(self):
        try:
            return int(self.mw.cfg.get("retention_days", 15))
        except Exception:
            return 15

    def _owner(self):
        try:
            if self.mw.current.get("role") == "owner":
                return self.mw.current.get("name") or ""
        except Exception:
            pass
        return ""

    def reload(self):
        self.hint.setText("正在读取回收站…")
        days = self._days()
        store = self.mw.store
        owner = self._owner()
        try:
            if days > 0:
                store.clean_recycle(days)      # 过期自动清理（与设置里自动清理天数一致；含已删除任务）
            rows = store.recycle_tasks()
        except Exception as e:
            rows = []
            Toast.warn(self, "回收站读取失败", str(e))
        if owner:
            rows = [r for r in rows if (not r.get("owner")) or r.get("owner") == owner]
        self._rows = rows
        self._fill()
        if days > 0:
            self.hint.setText(f"共 {len(rows)} 个已删除任务 · 回收站保留 {days} 天（与设置里『自动清理』一致，过期自动清理）· 双击可打开所在位置")
        else:
            self.hint.setText(f"共 {len(rows)} 个已删除任务 · 设置里已关闭自动清理（0 天），回收站不自动清理 · 双击可打开所在位置")

    def _fill(self):
        t = self.table
        t.setRowCount(0)
        for r, rec in enumerate(self._rows):
            t.insertRow(r)
            nm = str(rec.get("taskName") or "")
            if rec.get("isLnk"):
                nm += "  （快捷方式）"
            t.setItem(r, 0, mk_item(nm, bold=True))
            t.setItem(r, 1, mk_item(str(rec.get("owner") or ""), color=C_GRAY))
            dlabel = str(rec.get("dateLabel") or rec.get("date") or "")
            t.setItem(r, 2, mk_item(dlabel, color=C_GRAY))
            dt = str(rec.get("deletedAt") or "")[:16].replace("T", " ")
            t.setItem(r, 3, mk_item(dt, color=C_GRAY))
            t.setItem(r, 4, mk_item(str(rec.get("deletedBy") or ""), color=C_GRAY))
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(4, 2, 4, 2)
            h.setSpacing(4)
            b_open = QPushButton("打开位置")
            b_open.setObjectName("opBtn")
            b_open.setToolTip("在资源管理器里打开回收站里这个任务（素材还在里面，可先看一眼再恢复；双击本行也可以）")
            b_open.clicked.connect(lambda _=False, _r=rec: self._open_loc(_r))
            h.addWidget(b_open)
            b_ok = QPushButton("恢复")
            b_ok.setObjectName("okBtn")
            b_ok.setStyleSheet(
                "QPushButton{background:#059669;color:#fff;border:none;border-radius:6px;"
                "padding:3px 10px;font-size:12px;font-weight:600;min-height:22px;}"
                "QPushButton:hover{background:#047857;}")
            b_ok.setToolTip("把这个任务（目录 / 快捷方式）移回原来的日期目录，领取记录一并恢复，重新出现在任务大厅")
            b_ok.clicked.connect(lambda _=False, _r=rec: self._restore(_r))
            h.addWidget(b_ok)
            h.addStretch(1)
            t.setCellWidget(r, 5, w)
        finish_cols(t, 380)
        try:
            t.setColumnWidth(0, max(220, min(t.columnWidth(0), 460)))
            t.setColumnWidth(5, 176)
        except Exception:
            pass

    def _on_double(self, item):
        if item is None:
            return
        r = item.row()
        if 0 <= r < len(self._rows):
            self._open_loc(self._rows[r])

    def _open_loc(self, rec):
        p = str(rec.get("recycledPath") or rec.get("dir") or "")
        if not p or not Path(p).exists():
            Toast.warn(self, "打不开", "回收站里没有找到这个任务目录：\n" + (p or "（无路径）"))
            return False
        try:
            os.startfile(os.path.dirname(p) if Path(p).is_file() else p)
            return True
        except Exception as e:
            Toast.warn(self, "打不开", f"打开资源管理器失败：{e}\n\n路径：{p}")
            return False

    def _restore(self, rec):
        name = rec.get("name") or ""
        nm = rec.get("taskName") or name
        dt = str(rec.get("deletedAt") or "")[:16].replace("T", " ")
        orig = rec.get("originalPath") or ""
        ans = QMessageBox.question(
            self, "从回收站恢复",
            f"确定恢复这个任务？\n\n任务包：{nm}\n原位置：{orig}\n删除时间：{dt}\n\n"
            "恢复后：任务目录（或快捷方式）移回原日期目录，领取记录一并恢复，重新出现在任务大厅。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            _actor = "管理员" if self.mw.current.get("role") == "admin" else self._owner()
            res = library.restore_task(self.mw.store, name, actor=_actor)
        except Exception as e:
            Toast.warn(self, "恢复失败", str(e))
            return
        self.restored = True
        Toast.info(self, "已恢复", f"{res.get('name')} 已恢复\n位置：{res.get('path')}"
                                + ("\n领取记录已一并恢复" if res.get("claimRestored") else ""))
        self.reload()
        try:
            self.tab.refresh()
        except Exception:
            pass


class RecycleDialog(QDialog):
    """回收站：已删除的交付记录（预览成片 / 恢复回列表）。

    保留天数与设置里『自动清理』(retention_days) 保持一致：过期自动清理；0 天=不自动清理。
    """

    COLS = ["单号", "客户群", "剪辑师", "档位", "条数", "删除时间", "删除人", "操作"]

    def __init__(self, tab, parent=None):
        par = parent if isinstance(parent, QWidget) else (tab if isinstance(tab, QWidget) else None)
        super().__init__(par)
        self.tab = tab
        self.mw = tab.mw
        self.restored = False
        self._rows = []
        self.setWindowTitle("回收站（已删除的交付记录）")
        try:
            self.setWindowIcon(self.mw.windowIcon())
        except Exception:
            pass
        self.setMinimumSize(940, 520)
        self.resize(1080, 620)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        top = QHBoxLayout()
        self.hint = QLabel("")
        self.hint.setObjectName("muted")
        top.addWidget(self.hint, 1)
        b_ref = QPushButton("刷新")
        b_ref.setObjectName("ghost")
        b_ref.clicked.connect(self.reload)
        top.addWidget(b_ref)
        lay.addLayout(top)
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        style_table(self.table)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.itemDoubleClicked.connect(self._on_double)
        lay.addWidget(self.table, 1)
        self.reload()

    def _days(self):
        try:
            return int(self.mw.cfg.get("retention_days", 15))
        except Exception:
            return 15

    def reload(self):
        self.hint.setText("正在读取回收站…")
        days = self._days()
        store = self.mw.store
        owner = ""
        try:
            owner = ""
            if not getattr(self.tab, "_is_admin", lambda: False)():
                owner = self.tab._owner()
        except Exception:
            owner = ""
        try:
            if days > 0:
                store.clean_recycle(days)      # 过期自动清理（与设置里自动清理天数一致）
            rows = store.recycle_orders()
        except Exception as e:
            rows = []
            Toast.warn(self, "回收站读取失败", str(e))
        if owner:
            rows = [r for r in rows if (not r.get("owner")) or r.get("owner") == owner]
        self._rows = rows
        self._fill()
        if days > 0:
            self.hint.setText(f"共 {len(rows)} 条已删除记录 · 回收站保留 {days} 天（与设置里『自动清理』一致，过期自动清理）· 双击可查看成片")
        else:
            self.hint.setText(f"共 {len(rows)} 条已删除记录 · 设置里已关闭自动清理（0 天），回收站不自动清理 · 双击可查看成片")

    def _fill(self):
        t = self.table
        t.setRowCount(0)
        for r, rec in enumerate(self._rows):
            t.insertRow(r)
            t.setItem(r, 0, mk_item(str(rec.get("orderId") or ""), color=C_GRAY))
            t.setItem(r, 1, mk_item(str(rec.get("groupName") or ""), bold=True))
            t.setItem(r, 2, mk_item(str(rec.get("editor") or "")))
            t.setItem(r, 3, mk_item(tr_cell(str(rec.get("tier") or ""))))
            cnt = billing.fmt_count(rec.get("count"))
            t.setItem(r, 4, mk_item(i18n.tr(f"{cnt} 条")))
            dt = str(rec.get("deletedAt") or "")[:16].replace("T", " ")
            t.setItem(r, 5, mk_item(dt, color=C_GRAY))
            t.setItem(r, 6, mk_item(str(rec.get("deletedBy") or ""), color=C_GRAY))
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(4, 2, 4, 2)
            h.setSpacing(4)
            b_prev = QPushButton("预览")
            b_prev.setObjectName("opBtn")
            b_prev.setToolTip("用系统默认播放器看回收站里的成片（双击本行也可以）")
            b_prev.clicked.connect(lambda _=False, _r=rec: self._preview(_r))
            h.addWidget(b_prev)
            b_ok = QPushButton("恢复")
            b_ok.setObjectName("okBtn")
            b_ok.setStyleSheet(
                "QPushButton{background:#059669;color:#fff;border:none;border-radius:6px;"
                "padding:3px 10px;font-size:12px;font-weight:600;min-height:22px;}"
                "QPushButton:hover{background:#047857;}")
            b_ok.setToolTip("把这条记录（订单 + 成片文件）移回原位置，回到待确认/统计列表")
            b_ok.clicked.connect(lambda _=False, _r=rec: self._restore(_r))
            h.addWidget(b_ok)
            h.addStretch(1)
            t.setCellWidget(r, 7, w)
        finish_cols(t, 380)
        try:
            t.setColumnWidth(1, max(180, min(t.columnWidth(1), 360)))
            t.setColumnWidth(7, 126)
        except Exception:
            pass

    def _on_double(self, item):
        if item is None:
            return
        r = item.row()
        if 0 <= r < len(self._rows):
            self._preview(self._rows[r])

    def _preview(self, rec):
        fp = str(rec.get("file") or "")
        if not fp or not Path(fp).is_file():
            Toast.warn(self, "无法预览", "回收站里没有找到该条的成片文件：\n" + (fp or "（无路径）"))
            return False
        try:
            os.startfile(fp)
            return True
        except Exception as e:
            Toast.warn(self, "无法预览", f"调用系统播放器失败：{e}\n\n文件：{fp}")
            return False

    def _restore(self, rec):
        oid = rec.get("orderId") or ""
        dt = str(rec.get("deletedAt") or "")[:16].replace("T", " ")
        ans = QMessageBox.question(
            self, "从回收站恢复",
            f"确定恢复这一条交付记录？\n\n单号：{oid}\n客户群：{rec.get('groupName') or ''}\n"
            f"删除时间：{dt}\n\n"
            "恢复后：订单目录与成片文件移回原位置，重新出现在待确认 / 统计列表里。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            res = self.mw.store.restore_order(rec.get("name") or "",
                                              by=(self.tab._actor() if hasattr(self.tab, "_actor") else self.tab._owner()))
        except Exception as e:
            Toast.warn(self, "恢复失败", str(e))
            return
        self.restored = True
        Toast.info(self, "已恢复", f"{oid} 已恢复\n订单：{res.get('orderDir')}"
                                + (f"\n成片：{res.get('file')}" if res.get("file") else ""))
        self.reload()
        try:
            self.tab.refresh()
        except Exception:
            pass


class ConfirmWindow(QWidget):
    """「待确认」独立窗口：内含一套待确认卡片墙，与主窗口共享同一份订单数据（不重复检测）。"""

    def __init__(self, tab):
        super().__init__(None, Qt.WindowType.Window)
        self.tab = tab
        self.setWindowTitle("待确认")
        try:
            self.setWindowIcon(tab.mw.windowIcon())
        except Exception:
            pass
        self.setMinimumSize(900, 620)
        self.resize(1400, 900)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(0)
        self.view = OwnerConfirmTab(tab.mw, view_parent=tab)
        lay.addWidget(self.view)
        self.view.sync_from(tab)

    def closeEvent(self, ev):
        try:
            if self.view in self.tab._views:
                self.tab._views.remove(self.view)
        except Exception:
            pass
        try:
            if getattr(self.tab, "_confirm_win", None) is self:
                self.tab._confirm_win = None
        except Exception:
            pass
        super().closeEvent(ev)


class GroupStatsDialog(QDialog):
    """客户群统计设置（表2 每行『编辑』按钮）：显示名 / 条数目标 / 套餐期与到期覆盖 / 备注 / 计条规则。"""

    def __init__(self, parent, row: dict, g: dict, owner: str = ""):
        super().__init__(parent)
        self.row = row or {}
        self.g = g or {}
        self.owner = owner
        key = self.row.get("groupKey") or ""
        self.setWindowTitle(f"客户群统计设置 — {self.row.get('客户群') or key}")
        self.setMinimumWidth(640)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        info = QLabel(
            f"客户群键：{key}\n"
            "以下自定义只影响统计显示与之后新单的计条，不改动已有订单的原始数据与已锁定条数。")
        info.setObjectName("muted")
        info.setWordWrap(True)
        lay.addWidget(info)
        form = QFormLayout()
        form.setSpacing(8)

        self.name_edit = QLineEdit()
        auto_name = (self.g.get("name") or "").strip() or (self.row.get("客户群") or "")
        self.name_edit.setPlaceholderText(f"留空 = 自动取最新完整群名（{auto_name}）")
        self.name_edit.setText((self.g.get("displayName") or "").strip())
        form.addRow("客户群显示名称", self.name_edit)

        try:
            self.auto_all = float(self.row.get("_autoTotal") or 0)
        except Exception:
            self.auto_all = 0.0
        try:
            self.auto_per = float(self.row.get("_autoPeriod") or 0)
        except Exception:
            self.auto_per = 0.0
        try:
            old_all_adj = float(self.g.get("countAdjust") or 0)
        except Exception:
            old_all_adj = 0.0
        try:
            old_per_adj = float(self.g.get("periodAdjust") or 0)
        except Exception:
            old_per_adj = 0.0
        self.total_edit = QLineEdit()
        self.total_edit.setPlaceholderText("留空 = 恢复自动累计")
        self.total_edit.setText(billing.fmt_count(max(0, self.auto_all + old_all_adj)))
        self.total_edit.setToolTip("填目标累计条数（可填 0.5 的倍数，如 12.5）：保存时自动换算调整值 = 目标 − 当前自动累计；以后新锁定单继续往上累加")
        form.addRow(f"累计条数（自动累计 {billing.fmt_count(self.auto_all)}）", self.total_edit)
        self.period_edit = QLineEdit()
        self.period_edit.setPlaceholderText("留空 = 恢复自动本期")
        self.period_edit.setText(billing.fmt_count(max(0, self.auto_per + old_per_adj)))
        self.period_edit.setToolTip("填目标本期条数（可填 0.5 的倍数，如 12.5）：保存时自动换算调整值 = 目标 − 当前自动本期；以后新锁定单继续往上累加")
        form.addRow(f"本期条数（自动本期 {billing.fmt_count(self.auto_per)}）", self.period_edit)

        self.period_ov_edit = QLineEdit()
        self.period_ov_edit.setPlaceholderText("留空 = 按合同自动（如 3个月）")
        self.period_ov_edit.setText((self.g.get("periodOverride") or "").strip())
        form.addRow("套餐期覆盖", self.period_ov_edit)
        self.expiry_ov_edit = QLineEdit()
        self.expiry_ov_edit.setPlaceholderText("留空 = 按合同自动；格式 YYYY-MM-DD，例如 2027-03-31")
        self.expiry_ov_edit.setText((self.g.get("expiryOverride") or "").strip())
        form.addRow("到期日覆盖", self.expiry_ov_edit)

        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("留空 = 无备注（统计表里显示 —）")
        self.note_edit.setText((self.g.get("note") or "").strip())
        form.addRow("备注", self.note_edit)

        rule = self.g.get("countRule") if isinstance(self.g.get("countRule"), dict) else {}
        rt = str(rule.get("type") or "default").strip().lower()
        self.rule_combo = NoWheelComboBox()
        for t in billing.RULE_TYPES:
            self.rule_combo.addItem(billing.RULE_LABELS[t], t)
        idx = self.rule_combo.findData(rt)
        self.rule_combo.setCurrentIndex(idx if idx >= 0 else 0)
        form.addRow("计条规则", self.rule_combo)
        rrow = QHBoxLayout()
        self.rule_val_lbl = QLabel("数值")
        self.rule_val_spin = NoWheelSpinBox()
        self.rule_val_spin.setRange(1, 86400)
        try:
            rv = int(rule.get("value") or (1 if rt == "fixed" else 60))
        except Exception:
            rv = 1 if rt == "fixed" else 60
        self.rule_val_spin.setValue(max(1, min(86400, rv)))
        rrow.addWidget(self.rule_val_lbl)
        rrow.addWidget(self.rule_val_spin)
        rrow.addStretch(1)
        form.addRow("", rrow)
        hint = QLabel("规则变更只对之后新提交 / 退回重交 / 改档的单生效；已锁定的历史单不翻旧账。")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        form.addRow("", hint)
        lay.addLayout(form)

        self.rule_combo.currentIndexChanged.connect(self._sync_rule_widgets)
        self._sync_rule_widgets()

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("保存")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _sync_rule_widgets(self):
        rt = str(self.rule_combo.currentData() or "default")
        need = rt in ("fixed", "seconds")
        self.rule_val_spin.setVisible(need)
        self.rule_val_lbl.setVisible(need)
        if rt == "fixed":
            self.rule_val_lbl.setText("每单固定条数 N")
            self.rule_val_spin.setToolTip("每单固定算 N 条（不看时长）")
        elif rt == "seconds":
            self.rule_val_lbl.setText("每 X 秒算 1 条")
            self.rule_val_spin.setToolTip("每 X 秒 1 条，不足 X 秒按 1 条向上取整")
        else:
            self.rule_val_lbl.setText("")

    @staticmethod
    def _parse_count(text):
        """解析条数：非负数字，支持 0.5 条（0.5 的倍数）；空=恢复自动。"""
        t = (text or "").strip()
        if not t:
            return None, True
        try:
            v = float(t)
        except Exception:
            return None, False
        if v < 0 or v != v or v > 1e9:
            return None, False
        if abs(v * 2.0 - round(v * 2.0)) > 1e-6:
            return None, False
        if abs(v - round(v)) < 1e-9:
            return int(round(v)), True
        return round(v, 2), True

    def _on_ok(self):
        total_t, ok1 = self._parse_count(self.total_edit.text())
        per_t, ok2 = self._parse_count(self.period_edit.text())
        if not ok1 or not ok2:
            QMessageBox.warning(self, "输入有误", "累计条数 / 本期条数请填写非负数字（0.5 条的倍数，如 12.5），或留空恢复自动。")
            return
        exp = self.expiry_ov_edit.text().strip()
        if exp:
            try:
                date.fromisoformat(exp)
            except Exception:
                QMessageBox.warning(self, "输入有误", "到期日格式应为 YYYY-MM-DD（例如 2027-03-31），或留空按合同自动。")
                return
        self.accept()

    def patch(self):
        total_t, _ = self._parse_count(self.total_edit.text())
        per_t, _ = self._parse_count(self.period_edit.text())
        rt = str(self.rule_combo.currentData() or "default")
        rule = None
        if rt != "default":
            rule = {"type": rt}
            if rt in ("fixed", "seconds"):
                rule["value"] = int(self.rule_val_spin.value())
        return {
            "displayName": self.name_edit.text().strip() or None,
            "note": self.note_edit.text().strip() or None,
            "countAdjust": None if total_t is None else billing.norm_count(total_t - self.auto_all),
            "periodAdjust": None if per_t is None else billing.norm_count(per_t - self.auto_per),
            "periodOverride": self.period_ov_edit.text().strip() or None,
            "expiryOverride": self.expiry_ov_edit.text().strip() or None,
            "countRule": rule,
        }


class StatsTab(QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        self.t1_headers = []
        self.t1_rows = []
        self.t2_headers = []
        self.t2_rows = []
        self.t3_headers = []
        self.t3_rows = []
        self._last_refresh_ts = 0.0
        self._first_shown = False
        self.meta = None
        self._t_wins = {"t1": None, "tb": None, "t2": None}
        self._build()
        self.worker = None
        # 首次统计延后到进入统计页再算（启动时不再与任务大厅/待确认同时读共享盘）
        QTimer.singleShot(200, self._initial_refresh)

    def _initial_refresh(self):
        try:
            if self.isVisible():
                self._first_shown = True
                self.refresh()
        except RuntimeError:
            pass

    def showEvent(self, ev):
        super().showEvent(ev)
        try:
            if not self._first_shown:
                self._first_shown = True
                QTimer.singleShot(0, self.refresh)
            elif time.time() - self._last_refresh_ts > 20:
                QTimer.singleShot(0, self.refresh)
        except RuntimeError:
            pass

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 8, 4, 4)
        lay.setSpacing(10)
        top = QHBoxLayout()
        h1 = QLabel("条数统计")
        h1.setObjectName("pageTitle")
        top.addWidget(h1)
        top.addSpacing(10)
        _sub_txt = "表1 剪辑师月总数（按锁定日 · 含号主自剪）· 表2 客户群截至当日累计（上线起 · 复购继续累加）"
        _stat_role = self.mw.current.get("role", "")
        if _stat_role == "owner":
            _sub_txt += " · 仅统计本人及名下剪辑师的数据"
        elif _stat_role == "editor":
            _sub_txt += " · 仅统计本人数据"
        sub = QLabel(_sub_txt)
        sub.setObjectName("pageSub")
        top.addWidget(sub)
        top.addStretch(1)
        lay.addLayout(top)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("统计月份"))
        self.month_edit = NoWheelDateEdit()
        self.month_edit.setDisplayFormat("yyyy-MM")
        self.month_edit.setCalendarPopup(True)
        self.month_edit.setDate(QDate.currentDate())
        bar.addWidget(self.month_edit)
        bar.addSpacing(14)
        bar.addWidget(QLabel("客户群累计截至"))
        self.asof_edit = NoWheelDateEdit()
        self.asof_edit.setDisplayFormat("yyyy-MM-dd")
        self.asof_edit.setCalendarPopup(True)
        self.asof_edit.setDate(QDate.currentDate())
        bar.addWidget(self.asof_edit)
        bar.addSpacing(14)
        bar.addWidget(QLabel("当日统计日期"))
        self.day_edit = NoWheelDateEdit()
        self.day_edit.setDisplayFormat("yyyy-MM-dd")
        self.day_edit.setCalendarPopup(True)
        self.day_edit.setDate(QDate.currentDate())
        self.day_edit.setToolTip(
            "表 1-B 剪辑师当日剪辑条数：统计首次交片日 = 该日期的已锁定单（含号主自剪）；\n"
            "只记当天新增的单：昨天提交、今天返修重交或改档后确认的，仍归首次交片那天，不记到今日")
        bar.addWidget(self.day_edit)
        bar.addSpacing(10)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        bar.addWidget(self.btn_refresh)
        self.btn_export = QPushButton("导出 Excel")
        self.btn_export.setObjectName("ghost")
        self.btn_export.clicked.connect(self.export)
        bar.addWidget(self.btn_export)
        bar.addStretch(1)
        self.info_lbl = QLabel("")
        self.info_lbl.setObjectName("muted")
        bar.addWidget(self.info_lbl)
        lay.addLayout(bar)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        if i18n.is_en():
            _tiers_en = "/".join(i18n.tr(t) for t in billing.TIERS)
            _l1_txt = (f"Table 1 · Editor monthly total (locked clips/items this month; by tier {_tiers_en}; "
                       f"includes owner self-edit; returned orders listed separately, not counted as pending)")
        else:
            _l1_txt = f"表 1 · 剪辑师月总数（本月已锁定成片 / 条数；{'/'.join(billing.TIERS)}按交付所选档位分档；含号主自剪；已退回单列，不计入待确认）"
        l1 = QLabel(_l1_txt)
        l1.setStyleSheet("font-weight:600;color:#334155;")
        row1.addWidget(l1, 1)
        self.btn_win1 = QPushButton("独立窗口")
        self.btn_win1.setObjectName("ghost")
        self.btn_win1.setToolTip("把「表 1 剪辑师月总数」弹出为独立窗口：可放大 / 最大化，数据随本页刷新同步")
        self.btn_win1.clicked.connect(lambda _=False: self._open_table_window("t1"))
        row1.addWidget(self.btn_win1, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(row1)
        self.t1 = QTableWidget(0, 10)
        style_table(self.t1)
        self.t1.setMinimumHeight(140)
        lay.addWidget(self.t1, 1)

        row1b = QHBoxLayout()
        row1b.setSpacing(8)
        _base0 = billing.base_tier_name()
        _w0 = billing.TIER_WEIGHTS
        if i18n.is_en():
            _wtxt0 = " / ".join(f"{i18n.tr(t)} ×{_w0.get(t, 1):g}" for t in billing.TIERS)
            _l1b_txt = (f"Table 1-B · Editor daily converted items (by first delivery date = selected day; only orders added that day;\n"
                        f"yesterday's orders re-delivered or re-tiered today are not counted here; locked orders only, incl. owner self-edit; "
                        f"conversion basis {i18n.tr(_base0)}: {_wtxt0}; final total shown in {i18n.tr(_base0)} items)")
        else:
            _wtxt0 = "、".join(f"{t} 1 条 = {_w0.get(t, 1):g} 条" for t in billing.TIERS)
            _l1b_txt = (f"表 1-B · 剪辑师当日剪辑条数（按首次交片日＝当日统计日期，只记当天新增的单；\n"
                        f"昨天提交、今天返修重交或改档的不记今日；仅已锁定单，含号主自剪；"
                        f"折算{_base0}：{_wtxt0}；最终条数以{_base0}总条数呈现）")
        l1b = QLabel(_l1b_txt)
        l1b.setStyleSheet("font-weight:600;color:#334155;")
        l1b.setWordWrap(True)
        row1b.addWidget(l1b, 1)
        self.btn_win1b = QPushButton("独立窗口")
        self.btn_win1b.setObjectName("ghost")
        self.btn_win1b.setToolTip("把「表 1-B 剪辑师当日剪辑条数」弹出为独立窗口：可放大 / 最大化，数据随本页刷新同步")
        self.btn_win1b.clicked.connect(lambda _=False: self._open_table_window("tb"))
        row1b.addWidget(self.btn_win1b, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(row1b)
        self.tb = QTableWidget(0, 0)
        style_table(self.tb)
        self.tb.setMinimumHeight(130)
        lay.addWidget(self.tb, 1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        l2 = QLabel("表 2 · 客户群累计（上线起至所选日期；复购并入同一客户群，本期＝最新一期合同）")
        l2.setStyleSheet("font-weight:600;color:#334155;")
        row2.addWidget(l2, 1)
        self.btn_win2 = QPushButton("独立窗口")
        self.btn_win2.setObjectName("ghost")
        self.btn_win2.setToolTip("把「表 2 客户群累计」弹出为独立窗口：可放大 / 最大化，支持搜索客户群、备注编辑与操作列")
        self.btn_win2.clicked.connect(lambda _=False: self._open_table_window("t2"))
        row2.addWidget(self.btn_win2, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(row2)
        self.t2 = QTableWidget(0, 9)
        style_table(self.t2)
        self.t2.setMinimumHeight(180)
        if self.mw.current.get("role") == "owner":
            # 号主可双击“备注”列直接编辑（其它列仍不可编辑）
            self.t2.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.t2.setEditTriggers(
                QAbstractItemView.EditTrigger.DoubleClicked
                | QAbstractItemView.EditTrigger.SelectedClicked
                | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.t2.itemChanged.connect(self._on_t2_item_changed)
        self._t2_matches = []
        self._t2_cur = -1
        if self.mw.current.get("role") == "owner":
            srow = QHBoxLayout()
            srow.addWidget(QLabel("搜索客户群"))
            self.t2_search = QLineEdit()
            self.t2_search.setPlaceholderText("输入客群名称搜索定位（回车跳到下一个匹配，清空恢复全部）")
            self.t2_search.setClearButtonEnabled(True)
            self.t2_search.setMinimumWidth(320)
            self.t2_search.textChanged.connect(self._apply_t2_filter)
            self.t2_search.returnPressed.connect(self._t2_next_match)
            srow.addWidget(self.t2_search)
            self.t2_search_lbl = QLabel("")
            self.t2_search_lbl.setObjectName("muted")
            srow.addWidget(self.t2_search_lbl)
            srow.addStretch(1)
            lay.addLayout(srow)
        lay.addWidget(self.t2, 2)

    def _t2_filter_text(self) -> str:
        if not hasattr(self, "t2_search"):
            return ""
        return (self.t2_search.text() or "").strip()

    def _apply_t2_filter(self, *_args):
        if not hasattr(self, "t2_search"):
            return
        key = self._t2_filter_text().lower()
        n = self.t2.rowCount()
        if not key:
            for r in range(n):
                self.t2.setRowHidden(r, False)
            self._t2_matches = []
            self._t2_cur = -1
            self.t2_search_lbl.setText(f"共 {n} 个客户群" if n else "")
            return
        self._t2_matches = []
        for r in range(n):
            it = self.t2.item(r, 0)
            name = (it.text() if it else "")
            hit = key in name.lower()
            self.t2.setRowHidden(r, not hit)
            if hit:
                self._t2_matches.append(r)
        self._t2_cur = -1
        if self._t2_matches:
            self.t2_search_lbl.setText(f"匹配 {len(self._t2_matches)} / 共 {n} 个客户群")
            self._t2_goto(0)
        else:
            self.t2_search_lbl.setText(f"未匹配到客户群（共 {n} 个）")

    def _t2_goto(self, idx: int):
        if not self._t2_matches:
            return
        idx = max(0, min(len(self._t2_matches) - 1, idx))
        self._t2_cur = idx
        r = self._t2_matches[idx]
        self.t2.clearSelection()
        self.t2.selectRow(r)
        it = self.t2.item(r, 0)
        if it is not None:
            self.t2.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)
            self.t2.setCurrentItem(it)
        self.t2_search_lbl.setText(f"匹配 {len(self._t2_matches)} / 共 {self.t2.rowCount()} 个客户群 · 第 {idx + 1} 个")

    def _t2_next_match(self):
        if not self._t2_matches:
            return
        self._t2_goto((self._t2_cur + 1) % len(self._t2_matches))

    def _on_t2_item_changed(self, it, parent=None):
        """表2“备注”列编辑后保存到共享盘 groups.json（仅号主可编辑）。

        独立窗口与本页共用同一份数据：来源可能是任一表 2 表格，保存后同步所有表格文本。
        """
        par = parent if parent is not None else self
        try:
            if it is None or "备注" not in self.t2_headers:
                return
            if it.column() != self.t2_headers.index("备注"):
                return
            r = it.row()
            if r < 0 or r >= len(self.t2_rows):
                return
            if self.mw.current.get("role") != "owner":
                return
            row = self.t2_rows[r]
            key = (row.get("groupKey") or "").strip()
            if not key or key == "未归类":
                return
            note = (it.text() or "").strip()
            if note == (row.get("备注") or "").strip():
                return
            if not self.mw.store.set_group_note(key, note):
                return
            row["备注"] = note
            self._sync_t2_note_cells(r, note, source=it)
            self.mw.statusBar().showMessage(
                f"已保存备注：{row.get('客户群') or key}" + (f" → {note}" if note else "（已清空）"), 5000)
        except Exception as e:
            Toast.warn(par, "保存备注失败", str(e))

    def _edit_group_stats(self, key, parent=None):
        """表2 某行『编辑』：打开客户群统计设置窗口并保存到共享盘 groups.json。"""
        par = parent if parent is not None else self
        row = next((r for r in self.t2_rows if (r.get("groupKey") or "") == key), None)
        if not row:
            return
        if not key or key == "未归类":
            Toast.info(self, "客户群统计设置", "「未归类」是未指定客户群的单汇总行，不能自定义。")
            return
        try:
            groups = self.mw.store.load_groups().get("groups", {})
        except Exception:
            groups = {}
        g = groups.get(key) or {}
        dlg = GroupStatsDialog(par, row, g, self.mw.current.get("name", ""))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        patch = dlg.patch()
        res = self.mw.store.set_group_custom(key, patch, owner=self.mw.current.get("name", ""),
                                             base_name=row.get("客户群") or key)
        if not res:
            Toast.warn(par, "保存失败", f"保存客户群统计设置失败（共享盘可能只读或被占用）：{key}")
            return
        disp = res.get("displayName") or row.get("客户群") or key
        try:
            self.mw.statusBar().showMessage(f"已保存客户群统计设置：{disp}", 6000)
        except Exception:
            pass
        Toast.info(par, "已保存", f"客户群「{disp}」的统计设置已保存。\n计条规则变更只对之后新提交 / 退回重交 / 改档的单生效。")
        self.refresh()

    def _rename_group(self, key, parent=None):
        """表2 某行『修改客群』：修改客户群在统计表中的显示名称（仅号主）。"""
        par = parent if parent is not None else self
        if self.mw.current.get("role") != "owner":
            return
        row = next((r for r in self.t2_rows if (r.get("groupKey") or "") == key), None)
        if not row or not key or key == "未归类":
            return
        try:
            groups = self.mw.store.load_groups().get("groups", {})
        except Exception:
            groups = {}
        g = groups.get(key) or {}
        cur_show = (row.get("客户群") or key).strip()
        cur_custom = (g.get("displayName") or "").strip()
        default_text = cur_custom or cur_show
        new_name, ok = QInputDialog.getText(
            par, "修改客群",
            f"客户群：{cur_show}\n请输入新的显示名称（留空恢复自动名称）：",
            QTextEdit if False else QLineEdit.EchoMode.Normal, default_text)
        if not ok:
            return
        new_name = (new_name or "").strip()
        if new_name == default_text:
            return
        if new_name == cur_show and not cur_custom:
            return
        res = self.mw.store.set_group_custom(
            key, {"displayName": new_name or None},
            owner=self.mw.current.get("name", ""), base_name=row.get("客户群") or key)
        if not res:
            Toast.warn(par, "修改失败", f"保存客户群名称失败（共享盘可能只读或被占用）：{key}")
            return
        disp = res.get("displayName") or row.get("客户群") or key
        try:
            self.mw.statusBar().showMessage(f"已修改客户群名称：{disp}" + ("" if new_name else "（已恢复自动名称）"), 6000)
        except Exception:
            pass
        Toast.info(par, "已修改", f"客户群显示名称已改为「{disp}」。\n历史单据与条数不变；统计表按新名称显示。")
        self.refresh()

    def _delete_group(self, key, parent=None):
        """表2 某行『删除客群』：从客户群累计中删除该客群（历史单据与条数保留）。"""
        par = parent if parent is not None else self
        if self.mw.current.get("role") != "owner":
            return
        row = next((r for r in self.t2_rows if (r.get("groupKey") or "") == key), None)
        if not row or not key or key == "未归类":
            return
        disp = (row.get("客户群") or key).strip()
        ans = QMessageBox.question(
            par, "删除客群",
            f"确定从『客户群累计』中删除客户群「{disp}」吗？\n\n"
            "· 该客群不再显示在表 2 客户群累计中；\n"
            "· 该客群的历史单据、条数仍然保留在台账和表 1 统计里，不会被删除；\n"
            "· 以后若该客群再次有交付，会自动重新出现并累计（含历史）。\n\n"
            "如需再次显示，目前只能通过新交付自动恢复。确定删除？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        ok = False
        try:
            ok = self.mw.store.delete_group(key, by=self.mw.current.get("name", ""))
        except Exception as e:
            Toast.warn(par, "删除失败", str(e))
            return
        if not ok:
            Toast.warn(par, "删除失败", f"删除客户群「{disp}」失败（共享盘可能只读或被占用）。")
            return
        try:
            self.mw.store.log_op("group_delete", self.mw.current.get("name", ""),
                                 {"groupKey": key, "name": disp})
        except Exception:
            pass
        try:
            self.mw.statusBar().showMessage(f"已删除客户群：{disp}", 6000)
        except Exception:
            pass
        Toast.info(par, "已删除", f"客户群「{disp}」已从客户群累计中删除。\n历史单据与表 1 统计不受影响。")
        self.refresh()

    def _fill_table(self, t, headers, rows, editable_note=False, row_action=False, bold_cols=(2, 3),
                    action_parent=None):
        t.blockSignals(True)
        t.setUpdatesEnabled(False)
        try:
            t.clear()
            t.setColumnCount(len(headers))
            t.setHorizontalHeaderLabels(headers)
            t.setRowCount(0)
            for r, row in enumerate(rows):
                t.insertRow(r)
                for c, h in enumerate(headers):
                    v = row.get(h, "") if isinstance(row, dict) else row[c]
                    if h == "操作" and row_action:
                        key = (row.get("groupKey") if isinstance(row, dict) else "") or ""
                        if key and key != "未归类":
                            w = QWidget()
                            hl = QHBoxLayout(w)
                            hl.setContentsMargins(4, 2, 4, 2)
                            hl.setSpacing(4)
                            b = QPushButton("编辑")
                            b.setObjectName("opBtn")
                            b.setToolTip("客户群统计设置：显示名称 / 条数目标 / 到期日 / 备注 / 计条规则")
                            b.clicked.connect(lambda _=False, k=key, p=action_parent: self._edit_group_stats(k, parent=p))
                            hl.addWidget(b)
                            b_rn = QPushButton("修改客群")
                            b_rn.setObjectName("opBtn")
                            b_rn.setToolTip("修改该客户群在统计表里的显示名称（历史单据与条数不变）")
                            b_rn.clicked.connect(lambda _=False, k=key, p=action_parent: self._rename_group(k, parent=p))
                            hl.addWidget(b_rn)
                            b_del = QPushButton("删除客群")
                            b_del.setObjectName("opDanger")
                            b_del.setToolTip("从客户群累计中删除该客群（不清除历史单据与条数；以后再有交付会自动重新出现）")
                            b_del.clicked.connect(lambda _=False, k=key, p=action_parent: self._delete_group(k, parent=p))
                            hl.addWidget(b_del)
                            hl.addStretch(1)
                            t.setCellWidget(r, c, w)
                        else:
                            t.setItem(r, c, mk_item(""))
                    elif isinstance(v, (int, float)) and not isinstance(v, bool):
                        t.setItem(r, c, mk_item(billing.fmt_count(v), align=Qt.AlignmentFlag.AlignCenter, bold=(c in bold_cols)))
                    elif editable_note and h == "备注" and (row.get("groupKey") if isinstance(row, dict) else "") != "未归类":
                        it = mk_item(v)
                        it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
                        it.setToolTip("双击填写备注，回车或点其它位置自动保存到共享盘")
                        t.setItem(r, c, it)
                    else:
                        t.setItem(r, c, mk_item(tr_cell(v), bold=(c == 0)))
        finally:
            t.blockSignals(False)
        try:
            qt_i18n.translate_tree(t)
        except Exception:
            pass
        try:
            # 单元格控件高度 = 行高 - 8：操作列按钮需要约 34 → 行高 46；纯文字表 40
            t.verticalHeader().setDefaultSectionSize(46 if row_action else 40)
        except Exception:
            pass
        finish_cols(t, 260)
        if row_action and "操作" in headers:
            try:
                t.setColumnWidth(headers.index("操作"), 236)
            except Exception:
                pass
        t.resizeRowsToContents()
        # resizeRowsToContents 只按文字算行高、不认行内控件（控件高 = 行高 - 8）：有按钮的行补足行高
        if row_action:
            for _r in range(t.rowCount()):
                _need = 0
                for _c in range(t.columnCount()):
                    _cw = t.cellWidget(_r, _c)
                    if _cw is not None:
                        try:
                            _need = max(_need, int(_cw.sizeHint().height()) + 8)
                        except Exception:
                            pass
                if _need and t.rowHeight(_r) < _need:
                    t.setRowHeight(_r, _need)
        t.setUpdatesEnabled(True)

    def refresh(self):
        if self.worker is not None and self.worker.isRunning():
            return
        self.btn_refresh.setEnabled(False)
        self.info_lbl.setText("统计中…")
        store = self.mw.store
        feed = self.mw._order_feed()
        qd = self.month_edit.date()
        year, month = qd.year(), qd.month()
        ad = self.asof_edit.date()
        as_of = date(ad.year(), ad.month(), ad.day())
        dd = self.day_edit.date()
        day = date(dd.year(), dd.month(), dd.day())

        def job(progress, msg):
            role = self.mw.current.get("role", "")
            who = (self.mw.current.get("name", "") or "").strip()
            orders = feed.refresh()
            groups = store.load_groups()
            # 按身份限定统计范围：号主只看本人及名下剪辑师的数据；剪辑师只看本人数据
            orders, groups, scope = report.scope_data(orders, groups, role, who)
            h1, r1 = report.editor_month_table(orders, year, month)
            h2, r2 = report.group_cumulative_table(orders, groups, as_of)
            h3, r3 = report.editor_daily_table(orders, day)
            filter_editor = scope.get("filter_editor", "")
            owner_scope = scope.get("owner_scope", "")
            if filter_editor:
                r1 = report.filter_editor_rows(r1, filter_editor)
                r3 = report.filter_editor_rows(r3, filter_editor)
            try:
                _inc_own = (role == "owner")
                detail_sheets = report.person_detail_sheets(
                    orders, year, month, include_editors=True,
                    include_owners=(role in ("owner", "admin")), scope=scope.get("scope_note", ""))
            except Exception:
                detail_sheets = []
            return {"h1": h1, "r1": r1, "h2": h2, "r2": r2, "h3": h3, "r3": r3, "detail_sheets": detail_sheets,
                    "year": year, "month": month, "as_of": as_of, "day": day,
                    "n_orders": len(orders), "filter_editor": filter_editor,
                    "owner_scope": owner_scope}

        self.worker = FnWorker(job)
        self.worker.ok.connect(self._on_data)
        self.worker.fail.connect(self._on_fail)
        self.worker.start()

    def _on_fail(self, err):
        self.btn_refresh.setEnabled(True)
        self.info_lbl.setText("统计失败")
        Toast.warn(self, "统计失败", err)

    def _on_data(self, data):
        self.btn_refresh.setEnabled(True)
        self._last_refresh_ts = time.time()
        self.t1_headers, self.t1_rows = data["h1"], data["r1"]
        self.t2_headers, self.t2_rows = data["h2"], data["r2"]
        self.t3_headers, self.t3_rows = data["h3"], data["r3"]
        self.meta = data
        self._fill_table(self.t1, self.t1_headers, self.t1_rows)
        rows3 = list(self.t3_rows)
        if rows3:
            rows3 = rows3 + [report.sum_daily_rows(self.t3_headers, rows3)]
        self._fill_table(self.tb, self.t3_headers, rows3, bold_cols=(2, max(2, len(self.t3_headers) - 1)))
        is_owner = self.mw.current.get("role") == "owner"
        self._fill_table(self.t2, self.t2_headers + (["操作"] if is_owner else []), self.t2_rows,
                         editable_note=is_owner, row_action=is_owner)
        scope_txt = ""
        if data.get("owner_scope"):
            scope_txt = f" · 仅显示号主 {data['owner_scope']} 本人及名下剪辑师的数据"
        elif data.get("filter_editor"):
            scope_txt = f" · 仅显示 {data.get('filter_editor')} 本人的数据"
        self.info_lbl.setText(
            f"{data['year']}年{data['month']}月 · 截至 {data['as_of']} · 共 {data['n_orders']} 张单" + scope_txt
        )
        if hasattr(self, "t2_search"):
            self._apply_t2_filter()
        self._sync_table_windows()

    def export(self):
        if not self.t1_rows and not self.t2_rows and not self.t3_rows:
            Toast.info(self, "导出", "当前没有可导出的统计数据，先点『刷新』。")
            return
        default = str(Path.home() / "Desktop" / f"交付统计_{date.today().isoformat()}.xlsx")
        path, _ = QFileDialog.getSaveFileName(self, "导出 Excel", default, "Excel 文件 (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        try:
            scope_note = ""
            if self.meta.get("owner_scope"):
                scope_note = f"仅号主 {self.meta['owner_scope']} 本人及名下剪辑师数据"
            elif self.meta.get("filter_editor"):
                scope_note = f"仅剪辑师 {self.meta['filter_editor']} 本人数据"
            meta = {"year": self.meta["year"], "month": self.meta["month"], "as_of": str(self.meta["as_of"]),
                    "day": str(self.meta.get("day", "")), "scope_note": scope_note}
            t3_rows = list(self.t3_rows)
            if t3_rows:
                t3_rows = t3_rows + [report.sum_daily_rows(self.t3_headers, t3_rows)]
            report.export_excel(path, self.t1_headers, self.t1_rows, self.t2_headers, self.t2_rows, meta,
                                t3_headers=self.t3_headers, t3_rows=t3_rows,
                                detail_sheets=self.meta.get("detail_sheets"))
            Toast.info(self, "导出成功", f"已导出：\n{path}")
        except Exception as e:
            Toast.warn(self, "导出失败", str(e))

    # ---------------- 三张表的独立窗口（与主页面共用同一份统计结果）

    def _open_table_window(self, which):
        """把表 1 / 表 1-B / 表 2 弹出为独立窗口（可最大化；数据随本页刷新同步）。"""
        try:
            wins = self._t_wins
            w = wins.get(which)
            if w is not None:
                try:
                    w.showNormal()
                    w.show()
                    w.raise_()
                    w.activateWindow()
                    w.reload()
                    return
                except RuntimeError:
                    wins[which] = None
            w = StatsTableWindow(self, which)
            wins[which] = w
            w.show()
            w.raise_()
            w.activateWindow()
            if self.meta is None:
                self.refresh()
        except Exception as e:
            Toast.warn(self, "无法打开独立窗口", str(e))

    def _sync_table_windows(self):
        """主页面刷新后，把统计结果同步到所有已打开的独立窗口（不重复读盘）。"""
        for k, w in list(self._t_wins.items()):
            if w is None:
                continue
            try:
                w.reload()
            except RuntimeError:
                self._t_wins[k] = None

    def _sync_t2_note_cells(self, r, note, source=None):
        """备注编辑后，主表与所有已打开的表 2 独立窗口保持同一文本。"""
        if "备注" not in self.t2_headers:
            return
        c = self.t2_headers.index("备注")
        targets = [getattr(self, "t2", None)]
        for w in self._t_wins.values():
            if w is not None and getattr(w, "which", "") == "t2":
                try:
                    targets.append(w.tbl)
                except RuntimeError:
                    pass
        for t in targets:
            if t is None:
                continue
            try:
                it2 = t.item(r, c)
            except RuntimeError:
                continue
            if it2 is None or it2 is source:
                continue
            if (it2.text() or "").strip() != (note or ""):
                t.blockSignals(True)
                try:
                    it2.setText(note or "")
                finally:
                    t.blockSignals(False)


class StatsTableWindow(QWidget):
    """统计页三张表的独立窗口（表 1 / 表 1-B / 表 2）。

    与主页面共用同一份统计结果（内存数据，不重复读共享盘）：主页面刷新后自动重填。
    表 2 在号主视角保留搜索客户群 / 双击编辑备注 / 操作列（编辑、修改客群、删除客群），
    弹窗以本独立窗口为父级。
    """

    TITLES = {
        "t1": "统计 · 表 1 剪辑师月总数",
        "tb": "统计 · 表 1-B 剪辑师当日剪辑条数",
        "t2": "统计 · 表 2 客户群累计",
    }

    def __init__(self, tab, which):
        super().__init__(None, Qt.WindowType.Window)
        self.tab = tab
        self.which = which
        self._t2_matches = []
        self._t2_cur = -1
        self._t2_search = None
        self._t2_search_lbl = None
        self.setWindowTitle(self.TITLES.get(which, "统计"))
        try:
            self.setWindowIcon(tab.mw.windowIcon())
        except Exception:
            pass
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMinimumSize(880, 480)
        self.resize(1240, 840 if which == "t2" else 720)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.hint = QLabel("")
        self.hint.setObjectName("muted")
        self.hint.setWordWrap(True)
        top.addWidget(self.hint, 1)
        b_ref = QPushButton("刷新")
        b_ref.setObjectName("ghost")
        b_ref.setToolTip("重新统计（与主页面共用同一份结果，完成后本窗口自动更新）")
        b_ref.clicked.connect(self._refresh)
        top.addWidget(b_ref)
        lay.addLayout(top)
        if which == "t2" and self._is_owner():
            srow = QHBoxLayout()
            srow.addWidget(QLabel("搜索客户群"))
            self._t2_search = QLineEdit()
            self._t2_search.setPlaceholderText("输入客群名称搜索定位（回车跳到下一个匹配，清空恢复全部）")
            self._t2_search.setClearButtonEnabled(True)
            self._t2_search.setMinimumWidth(320)
            self._t2_search.textChanged.connect(self._apply_search)
            self._t2_search.returnPressed.connect(self._next_match)
            srow.addWidget(self._t2_search)
            self._t2_search_lbl = QLabel("")
            self._t2_search_lbl.setObjectName("muted")
            srow.addWidget(self._t2_search_lbl)
            srow.addStretch(1)
            lay.addLayout(srow)
        self.tbl = QTableWidget(0, 10)
        style_table(self.tbl)
        self.tbl.setMinimumHeight(200)
        if which == "t2" and self._is_owner():
            self.tbl.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.tbl.setEditTriggers(
                QAbstractItemView.EditTrigger.DoubleClicked
                | QAbstractItemView.EditTrigger.SelectedClicked
                | QAbstractItemView.EditTrigger.EditKeyPressed)
            self.tbl.itemChanged.connect(self._on_item_changed)
        lay.addWidget(self.tbl, 1)
        self.reload()

    def _is_owner(self):
        try:
            return self.tab.mw.current.get("role") == "owner"
        except Exception:
            return False

    def _refresh(self):
        try:
            self.tab.refresh()
        except Exception as e:
            Toast.warn(self, "统计失败", str(e))

    def _hint_text(self):
        tab = self.tab
        d = getattr(tab, "meta", None)
        if not d:
            return "暂无统计数据，点『刷新』开始统计。"
        extra = ""
        if d.get("filter_editor"):
            extra = f" · 仅显示 {d.get('filter_editor')} 的条数"
        if self.which == "t1":
            return (f"{d.get('year')}年{d.get('month')}月 · 按号主确认锁定日归月 · 含号主自剪 · "
                    f"{len(tab.t1_rows)} 行 · 共 {d.get('n_orders', 0)} 张单{extra}")
        if self.which == "tb":
            return (f"当日 {d.get('day')} · 按首次交片日（只记当天新增）· 仅已锁定单 · 含号主自剪 · 折算普剪（高剪×3 / 中剪×2 / 普剪×1）· "
                    f"{len(tab.t3_rows)} 人{extra}")
        return f"截至 {d.get('as_of')} · 上线起累计 · 复购并入同一客户群 · 共 {len(tab.t2_rows)} 个客户群{extra}"

    def reload(self):
        """按主页面当前数据重填（不读盘）。"""
        tab = self.tab
        try:
            self.hint.setText(self._hint_text())
        except RuntimeError:
            pass
        sb = self.tbl.verticalScrollBar()
        old_v = sb.value()
        if self.which == "t1":
            tab._fill_table(self.tbl, tab.t1_headers, tab.t1_rows)
        elif self.which == "tb":
            rows3 = list(tab.t3_rows)
            if rows3:
                rows3 = rows3 + [report.sum_daily_rows(tab.t3_headers, rows3)]
            tab._fill_table(self.tbl, tab.t3_headers, rows3, bold_cols=(2, max(2, len(tab.t3_headers) - 1)))
        else:
            is_owner = self._is_owner()
            tab._fill_table(self.tbl, tab.t2_headers + (["操作"] if is_owner else []), tab.t2_rows,
                            editable_note=is_owner, row_action=is_owner, action_parent=self)
        try:
            sb.setValue(min(old_v, sb.maximum()))
        except RuntimeError:
            pass
        if self._t2_search is not None:
            self._apply_search()

    # ---------------- 表 2（号主）：搜索 / 备注编辑（与主页面同一套逻辑，只是弹窗父级换成独立窗口）

    def _on_item_changed(self, it):
        try:
            self.tab._on_t2_item_changed(it, parent=self)
        except Exception:
            pass

    def _apply_search(self, *_args):
        if self._t2_search is None:
            return
        key = (self._t2_search.text() or "").strip().lower()
        n = self.tbl.rowCount()
        if not key:
            for r in range(n):
                self.tbl.setRowHidden(r, False)
            self._t2_matches = []
            self._t2_cur = -1
            self._t2_search_lbl.setText(f"共 {n} 个客户群" if n else "")
            return
        self._t2_matches = []
        for r in range(n):
            it = self.tbl.item(r, 0)
            name = (it.text() if it else "")
            hit = key in name.lower()
            self.tbl.setRowHidden(r, not hit)
            if hit:
                self._t2_matches.append(r)
        self._t2_cur = -1
        if self._t2_matches:
            self._t2_search_lbl.setText(f"匹配 {len(self._t2_matches)} / 共 {n} 个客户群")
            self._goto(0)
        else:
            self._t2_search_lbl.setText(f"未匹配到客户群（共 {n} 个）")

    def _goto(self, idx):
        if not self._t2_matches:
            return
        idx = max(0, min(len(self._t2_matches) - 1, idx))
        self._t2_cur = idx
        r = self._t2_matches[idx]
        self.tbl.clearSelection()
        self.tbl.selectRow(r)
        it = self.tbl.item(r, 0)
        if it is not None:
            self.tbl.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)
            self.tbl.setCurrentItem(it)
        self._t2_search_lbl.setText(
            f"匹配 {len(self._t2_matches)} / 共 {self.tbl.rowCount()} 个客户群 · 第 {idx + 1} 个")

    def _next_match(self):
        if not self._t2_matches:
            return
        self._goto((self._t2_cur + 1) % len(self._t2_matches))


# ======================================================================
# 管理中心（开源版 · 管理员专用：纯管理，不接单）
# ======================================================================

class _PwdDialog(QDialog):
    """设置新密码（新密码 + 确认）；返回密码字符串或 None。"""

    def __init__(self, parent, title="设置密码", need_old=False, old_label="原密码"):
        super().__init__(parent)
        self.pwd = None
        self.setWindowTitle(title)
        self.setMinimumWidth(360)
        v = QVBoxLayout(self)
        v.setSpacing(8)
        form = QFormLayout()
        self.old_edit = None
        if need_old:
            self.old_edit = QLineEdit()
            self.old_edit.setEchoMode(QLineEdit.EchoMode.Password)
            form.addRow(old_label, self.old_edit)
        self.p1 = QLineEdit()
        self.p1.setEchoMode(QLineEdit.EchoMode.Password)
        self.p1.setPlaceholderText(f"至少 {security.MIN_PASSWORD_LEN} 位")
        form.addRow("新密码", self.p1)
        self.p2 = QLineEdit()
        self.p2.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("确认新密码", self.p2)
        v.addLayout(form)
        self.err = QLabel("")
        self.err.setStyleSheet("color:#b91c1c;")
        self.err.setWordWrap(True)
        v.addWidget(self.err)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _ok(self):
        p1, p2 = self.p1.text(), self.p2.text()
        prob = security.password_problem(p1)
        if prob:
            self.err.setText(prob)
            return
        if p1 != p2:
            self.err.setText("两次输入的密码不一致")
            return
        self.pwd = p1
        self.accept()

    def old_password(self):
        return self.old_edit.text() if self.old_edit is not None else ""


class TierEditDialog(QDialog):
    """档位编辑：名称 / 启用 / 折算权重 / 颜色 / 说明 / 计条规则（分段累加、每X秒1条、固定条数）。"""

    def __init__(self, parent, tier=None, exists_names=None):
        super().__init__(parent)
        self._exists = {n for n in (exists_names or []) if n != (tier or {}).get("name")}
        self._orig = dict(tier or {})
        self.tier = None
        self.setWindowTitle("编辑档位" if tier else "新增档位")
        self.setMinimumWidth(720)
        v = QVBoxLayout(self)
        v.setSpacing(8)
        form = QFormLayout()
        self.name_edit = QLineEdit(str((tier or {}).get("name") or ""))
        self.name_edit.setMaxLength(20)
        self.name_edit.setPlaceholderText("例如 高剪（不能与已有档位重名）")
        form.addRow("档位名称", self.name_edit)
        row = QHBoxLayout()
        self.enabled_chk = QCheckBox("启用（出现在交付页拖拽窗口与改档选项里）")
        self.enabled_chk.setChecked(bool((tier or {}).get("enabled", True)))
        row.addWidget(self.enabled_chk)
        row.addStretch(1)
        form.addRow("状态", row)
        row2 = QHBoxLayout()
        self.weight_spin = NoWheelDoubleSpinBox()
        self.weight_spin.setRange(0.0, 99.0)
        self.weight_spin.setSingleStep(0.5)
        self.weight_spin.setDecimals(2)
        self.weight_spin.setValue(float((tier or {}).get("weight", 1) or 0))
        row2.addWidget(self.weight_spin)
        row2.addWidget(QLabel("折算权重（表 1-B「折算…条数」= 该档条数 × 权重；基准档位通常填 1）"))
        row2.addStretch(1)
        form.addRow("折算权重", row2)
        self.color_edit = QLineEdit(str((tier or {}).get("color") or "#2563eb"))
        self.color_edit.setMaximumWidth(110)
        form.addRow("颜色(十六进制)", self.color_edit)
        self.hint_edit = QLineEdit(str((tier or {}).get("hint") or ""))
        self.hint_edit.setPlaceholderText("留空则自动按计条规则生成说明")
        form.addRow("说明(可选)", self.hint_edit)
        v.addLayout(form)

        # ---- 计条规则
        gb = QGroupBox("计条规则（按成片时长折算该档条数）")
        gl = QVBoxLayout(gb)
        rrow = QHBoxLayout()
        rrow.addWidget(QLabel("规则类型"))
        self.type_combo = NoWheelComboBox()
        self.type_combo.addItem("分段累加（按时间段分别计算，默认档位规则用这个）", "segmented")
        self.type_combo.addItem("每 X 秒 1 条（向上取整）", "per_seconds")
        self.type_combo.addItem("每单固定条数（不看时长）", "fixed")
        rrow.addWidget(self.type_combo, 1)
        gl.addLayout(rrow)

        self.stack = QWidget()
        sl = QVBoxLayout(self.stack)
        sl.setContentsMargins(0, 4, 0, 0)
        # 分段表
        self.seg_panel = QWidget()
        spl = QVBoxLayout(self.seg_panel)
        spl.setContentsMargins(0, 0, 0, 0)
        self.seg_table = QTableWidget(0, 5)
        self.seg_table.setHorizontalHeaderLabels(["模式", "截止秒数(空=不限)", "每 N 秒", "每次加几条", "固定条数"])
        style_table(self.seg_table, stretch_col=1)
        self.seg_table.verticalHeader().setDefaultSectionSize(32)
        self.seg_table.setMinimumHeight(140)
        spl.addWidget(self.seg_table)
        sbtns = QHBoxLayout()
        b_add = QPushButton("添加分段")
        b_add.setObjectName("ghost")
        b_add.clicked.connect(lambda: self._add_seg_row())
        sbtns.addWidget(b_add)
        b_del = QPushButton("删除所选分段")
        b_del.setObjectName("ghost")
        b_del.clicked.connect(self._del_seg_row)
        sbtns.addWidget(b_del)
        sbtns.addStretch(1)
        shint = QLabel("段区间左开右闭：0~120 固定 1 条；120~180 每 60 秒 +1 条；超过 180 每 60 秒 +0.5 条。最后一段的「截止秒数」留空表示不限时长。")
        shint.setObjectName("muted")
        shint.setWordWrap(True)
        sbtns.addWidget(shint, 1)
        spl.addLayout(sbtns)
        sl.addWidget(self.seg_panel)
        # 每 X 秒 1 条
        self.per_panel = QWidget()
        ppl = QHBoxLayout(self.per_panel)
        ppl.setContentsMargins(0, 0, 0, 0)
        ppl.addWidget(QLabel("每"))
        self.per_spin = NoWheelDoubleSpinBox()
        self.per_spin.setRange(0.5, 36000.0)
        self.per_spin.setValue(90.0)
        self.per_spin.setDecimals(1)
        ppl.addWidget(self.per_spin)
        ppl.addWidget(QLabel("秒 = 1 条（向上取整，如 91 秒也按 2 条）"))
        ppl.addStretch(1)
        sl.addWidget(self.per_panel)
        # 固定
        self.fixed_panel = QWidget()
        fpl = QHBoxLayout(self.fixed_panel)
        fpl.setContentsMargins(0, 0, 0, 0)
        fpl.addWidget(QLabel("每单固定"))
        self.fixed_spin = NoWheelSpinBox()
        self.fixed_spin.setRange(1, 100)
        self.fixed_spin.setValue(1)
        fpl.addWidget(self.fixed_spin)
        fpl.addWidget(QLabel("条（不看时长）"))
        fpl.addStretch(1)
        sl.addWidget(self.fixed_panel)
        gl.addWidget(self.stack)
        v.addWidget(gb)

        # 预览
        prow = QHBoxLayout()
        prow.addWidget(QLabel("试算：时长"))
        self.test_spin = NoWheelDoubleSpinBox()
        self.test_spin.setRange(1.0, 36000.0)
        self.test_spin.setValue(185.0)
        self.test_spin.setDecimals(1)
        self.test_spin.setSuffix(" 秒")
        prow.addWidget(self.test_spin)
        prow.addWidget(QLabel("→"))
        self.preview_lbl = QLabel("")
        self.preview_lbl.setStyleSheet("font-weight:700;color:#0f5132;")
        prow.addWidget(self.preview_lbl)
        prow.addStretch(1)
        gl.addLayout(prow)
        self.rule_lbl = QLabel("")
        self.rule_lbl.setObjectName("muted")
        self.rule_lbl.setWordWrap(True)
        gl.addWidget(self.rule_lbl)

        self.type_combo.currentIndexChanged.connect(self._on_type)
        self.test_spin.valueChanged.connect(self._update_preview)

        lay2 = QVBoxLayout()
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay2.addWidget(bb)
        v.addLayout(lay2)

        # 初始化规则
        self._load_rule(self._orig.get("rule") or __import__("rules").rule_mid())
        self._on_type()

    # ---------- segments
    def _add_seg_row(self, seg=None):
        r = self.seg_table.rowCount()
        self.seg_table.insertRow(r)
        mode = NoWheelComboBox()
        mode.addItem("固定条数", "flat")
        mode.addItem("每 N 秒累加", "per")
        if seg and str(seg.get("mode")) == "flat":
            mode.setCurrentIndex(0)
        elif seg:
            mode.setCurrentIndex(1)
        self.seg_table.setCellWidget(r, 0, mode)
        for c, key, default in ((1, "until", ""), (2, "per", "60"), (3, "step", "1"), (4, "count", "1")):
            le = QLineEdit("" if (seg or {}).get(key) is None and key == "until" else str((seg or {}).get(key, default)))
            self.seg_table.setItem(r, c, QTableWidgetItem(le.text()))
            self.seg_table.setCellWidget(r, c, le)
        mode.currentIndexChanged.connect(lambda _=0, m=mode: self._sync_seg_mode(m))

    def _sync_seg_mode(self, mode):
        self._update_preview()

    def _del_seg_row(self):
        r = self.seg_table.currentRow()
        if r < 0 and self.seg_table.rowCount() > 0:
            r = self.seg_table.rowCount() - 1
        if r >= 0:
            self.seg_table.removeRow(r)
            self._update_preview()

    def _cell_text(self, r, c):
        w = self.seg_table.cellWidget(r, c)
        if isinstance(w, QLineEdit):
            return w.text().strip()
        it = self.seg_table.item(r, c)
        return (it.text().strip() if it else "")

    def _rule_from_ui(self) -> dict:
        typ = self.type_combo.currentData()
        if typ == "fixed":
            return {"type": "fixed", "count": int(self.fixed_spin.value())}
        if typ == "per_seconds":
            return {"type": "per_seconds", "seconds": float(self.per_spin.value())}
        segs = []
        for r in range(self.seg_table.rowCount()):
            mw_ = self.seg_table.cellWidget(r, 0)
            mode = mw_.currentData() if mw_ is not None else "per"
            until_s = self._cell_text(r, 1)
            until = None
            if until_s:
                try:
                    until = float(until_s)
                except Exception:
                    until = None
            seg = {"mode": mode, "until": until}
            if mode == "flat":
                try:
                    seg["count"] = float(self._cell_text(r, 4) or 1)
                except Exception:
                    seg["count"] = 1.0
            else:
                try:
                    seg["per"] = float(self._cell_text(r, 2) or 60)
                except Exception:
                    seg["per"] = 60.0
                try:
                    seg["step"] = float(self._cell_text(r, 3) or 1)
                except Exception:
                    seg["step"] = 1.0
            segs.append(seg)
        return {"type": "segmented", "segments": segs}

    def _on_type(self):
        typ = self.type_combo.currentData()
        self.seg_panel.setVisible(typ == "segmented")
        self.per_panel.setVisible(typ == "per_seconds")
        self.fixed_panel.setVisible(typ == "fixed")
        self._update_preview()

    def _update_preview(self, *_):
        import rules as R
        rule = self._rule_from_ui()
        try:
            val = R.eval_rule(rule, float(self.test_spin.value()))
            self.preview_lbl.setText(f"{R._fname(val)} 条")
        except Exception:
            self.preview_lbl.setText("—")
        try:
            self.rule_lbl.setText("规则说明：" + R.rule_text(rule))
        except Exception:
            self.rule_lbl.setText("")

    def _load_rule(self, rule):
        import rules as R
        r = R.normalize_rule(rule)
        typ = r.get("type")
        idx = self.type_combo.findData(typ if typ in ("segmented", "per_seconds", "fixed") else "segmented")
        self.type_combo.blockSignals(True)
        self.type_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.type_combo.blockSignals(False)
        if typ == "fixed":
            self.fixed_spin.setValue(int(r.get("count") or 1))
        elif typ == "per_seconds":
            self.per_spin.setValue(float(r.get("seconds") or 90))
        else:
            for seg in (r.get("segments") or []):
                self._add_seg_row(seg)
            if self.seg_table.rowCount() == 0:
                self._add_seg_row({"mode": "per", "until": None, "per": 60, "step": 1})

    def _ok(self):
        import rules as R
        name = self.name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "缺少名称", "请填写档位名称。")
            return
        if any(ch in name for ch in "（）()/\\:*?\"<>|"):
            QMessageBox.warning(self, "名称不合法", "档位名称不能包含括号、斜杠等特殊字符。")
            return
        if name in self._exists:
            QMessageBox.warning(self, "名称重复", f"已存在同名档位「{name}」，请换一个名称。")
            return
        rule = self._rule_from_ui()
        err = R.validate_rule(rule)
        if err:
            QMessageBox.warning(self, "计条规则有误", err)
            return
        color = self.color_edit.text().strip() or "#2563eb"
        if not (len(color) == 7 and color.startswith("#")):
            color = "#2563eb"
        self.tier = {
            "name": name,
            "enabled": bool(self.enabled_chk.isChecked()),
            "weight": float(self.weight_spin.value()),
            "color": color,
            "hint": self.hint_edit.text().strip() or R.rule_text(rule),
            "rule": rule,
        }
        self.accept()


class AdminCenterTab(QWidget):
    """管理员中心：账号管理 / 档位与规则 / 全局设置 / 维护与关于。"""

    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        self.store = mw.store
        self.name = mw.current.get("name", "")
        self._tiers = []
        self._settings = gsettings.default_settings()
        self._backup_worker = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("tabScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setObjectName("tabInner")
        self.scroll.setWidget(inner)
        outer.addWidget(self.scroll)
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(6, 10, 6, 8)
        lay.setSpacing(10)
        h = QHBoxLayout()
        t = QLabel("管理中心")
        t.setObjectName("pageTitle")
        h.addWidget(t)
        sub = QLabel(f"管理员：{self.name}　·　纯管理身份（不参与接单 / 交付）；所有设置写入共享盘 _系统/settings.json 与 accounts.json")
        sub.setObjectName("pageSub")
        h.addWidget(sub, 1)
        b_reload = QPushButton("重新载入")
        b_reload.setObjectName("ghost")
        b_reload.clicked.connect(self.reload_all)
        h.addWidget(b_reload)
        lay.addLayout(h)

        self.inner_tabs = QTabWidget()
        lay.addWidget(self.inner_tabs)
        self.tab_accounts = QWidget()
        self.tab_tiers = QWidget()
        self.tab_options = QWidget()
        self.tab_maint = QWidget()
        self.inner_tabs.addTab(self.tab_accounts, "账号管理")
        self.inner_tabs.addTab(self.tab_tiers, "档位与计条规则")
        self.inner_tabs.addTab(self.tab_options, "全局设置")
        self.inner_tabs.addTab(self.tab_maint, "维护与关于")
        self._build_accounts()
        self._build_tiers()
        self._build_options()
        self._build_maint()
        self.reload_all()
        QTimer.singleShot(400, self.auto_backup_if_due)

    # ------------------------------------------------------------ shared

    def _next(self):
        """切换到下一个输入框辅助（略）。"""
        return None

    def reload_all(self):
        try:
            self._settings = self.store.load_settings(fresh=True)
            self._tiers = copy.deepcopy(self._settings.get("tiers") or [])
        except Exception:
            self._settings = gsettings.default_settings()
            self._tiers = copy.deepcopy(self._settings.get("tiers") or [])
        self._reload_accounts()
        self._reload_tiers()
        self._reload_options()
        self._reload_maint()

    # ------------------------------------------------------------ accounts

    def _build_accounts(self):
        v = QVBoxLayout(self.tab_accounts)
        v.setSpacing(10)
        # 管理员
        gb1 = QGroupBox("管理员账号（密码登录；只做管理，不接单）")
        l1 = QVBoxLayout(gb1)
        hint1 = QLabel("密码用 PBKDF2-HMAC-SHA256 加盐存储（不存明文）；连续输错 5 次锁定 5 分钟。\n"
                       "忘记密码：在其他能访问数据目录的电脑运行 tools/reset_admin.py 重置。")
        hint1.setObjectName("muted")
        hint1.setWordWrap(True)
        l1.addWidget(hint1)
        self.admins_list = QListWidget()
        self.admins_list.setMaximumHeight(110)
        l1.addWidget(self.admins_list)
        r1 = QHBoxLayout()
        b_chg = QPushButton("修改我的密码")
        b_chg.clicked.connect(self._change_my_pwd)
        r1.addWidget(b_chg)
        b_addadm = QPushButton("添加管理员")
        b_addadm.setObjectName("ghost")
        b_addadm.clicked.connect(self._add_admin)
        r1.addWidget(b_addadm)
        b_reset = QPushButton("重置所选管理员密码")
        b_reset.setObjectName("ghost")
        b_reset.clicked.connect(self._reset_admin_pwd)
        r1.addWidget(b_reset)
        b_deladm = QPushButton("删除所选管理员")
        b_deladm.setObjectName("dangerBtn")
        b_deladm.clicked.connect(self._del_admin)
        r1.addWidget(b_deladm)
        r1.addStretch(1)
        l1.addLayout(r1)
        v.addWidget(gb1)

        # 号主
        gb2 = QGroupBox("号主（业务方：接单 / 确认 / 统计；权限由管理员分配）")
        l2 = QVBoxLayout(gb2)
        self.owners_list = QListWidget()
        self.owners_list.setMaximumHeight(120)
        l2.addWidget(self.owners_list)
        r2 = QHBoxLayout()
        r2.addWidget(QLabel("新增号主"))
        self.new_owner_name = QLineEdit()
        self.new_owner_name.setPlaceholderText("号主名称（≤20字）")
        self.new_owner_name.setMaximumWidth(170)
        r2.addWidget(self.new_owner_name)
        r2.addWidget(QLabel("目录"))
        self.new_owner_root = QLineEdit()
        self.new_owner_root.setPlaceholderText("共享盘根下的目录名（留空=与名称相同）")
        self.new_owner_root.setMaximumWidth(260)
        r2.addWidget(self.new_owner_root)
        b_addo = QPushButton("添加号主")
        b_addo.clicked.connect(self._add_owner_ui)
        r2.addWidget(b_addo)
        b_delo = QPushButton("删除所选号主")
        b_delo.setObjectName("dangerBtn")
        b_delo.clicked.connect(self._del_owner_ui)
        r2.addWidget(b_delo)
        r2.addStretch(1)
        l2.addLayout(r2)
        v.addWidget(gb2)

        # 剪辑师
        gb3 = QGroupBox("剪辑师（领取任务 / 交付成片）")
        l3 = QVBoxLayout(gb3)
        self.editors_list = QListWidget()
        self.editors_list.setMaximumHeight(120)
        l3.addWidget(self.editors_list)
        r3 = QHBoxLayout()
        r3.addWidget(QLabel("新增剪辑师"))
        self.new_editor_name = QLineEdit()
        self.new_editor_name.setPlaceholderText("剪辑师名称（≤20字）")
        self.new_editor_name.setMaximumWidth(180)
        r3.addWidget(self.new_editor_name)
        r3.addWidget(QLabel("默认号主"))
        self.new_editor_owner = NoWheelComboBox()
        self.new_editor_owner.setMinimumWidth(110)
        r3.addWidget(self.new_editor_owner)
        b_adde = QPushButton("添加剪辑师")
        b_adde.clicked.connect(self._add_editor_ui)
        r3.addWidget(b_adde)
        b_dele = QPushButton("删除所选剪辑师")
        b_dele.setObjectName("dangerBtn")
        b_dele.clicked.connect(self._del_editor_ui)
        r3.addWidget(b_dele)
        r3.addStretch(1)
        l3.addLayout(r3)
        v.addWidget(gb3)
        v.addWidget(QLabel("说明：删除只移除登录身份，历史交付记录、已领任务与统计全部保留。账号文件：_系统/accounts.json"))
        v.addStretch(1)

    def _reload_accounts(self):
        try:
            accts = self.store.load_accounts(fresh=True)
        except Exception:
            accts = {}
        self.admins_list.clear()
        for a in accts.get("admins", []):
            nm = a.get("name") or ""
            extra = "（当前）" if nm == self.name else ""
            self.admins_list.addItem(f"{nm}{extra}　· 上次登录：{a.get('lastLoginAt') or '—'}")
        self.owners_list.clear()
        owners = []
        for o in accts.get("owners", []):
            nm = o.get("name") or ""
            if not nm:
                continue
            owners.append(nm)
            self.owners_list.addItem(f"{nm}　（目录：{o.get('root') or nm}）")
        self.editors_list.clear()
        for e in accts.get("editors", []):
            nm = e.get("name") or ""
            if not nm:
                continue
            own = "、".join(e.get("owners") or []) or "未设置"
            self.editors_list.addItem(f"{nm}　（默认号主：{own}）")
        try:
            cur = self.new_editor_owner.currentText().strip()
            self.new_editor_owner.clear()
            self.new_editor_owner.addItem("")
            for n in owners:
                self.new_editor_owner.addItem(n)
            if cur in owners:
                self.new_editor_owner.setCurrentText(cur)
        except Exception:
            pass

    def _change_my_pwd(self):
        import security as _sec
        dlg = _PwdDialog(self, "修改我的密码", need_old=True, old_label="原密码")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.store.change_admin_password(self.name, dlg.old_password(), dlg.pwd)
            Toast.info(self, "已修改", "管理员密码已修改（下次登录请用新密码）。")
        except Exception as e:
            Toast.warn(self, "修改失败", str(e))

    def _add_admin(self):
        name, ok = QInputDialog.getText(self, "添加管理员", "新管理员名称：")
        if not ok:
            return
        name = (name or "").strip()
        if not name:
            return
        if name in self.store.admin_names():
            Toast.warn(self, "已存在", f"管理员「{name}」已存在。")
            return
        dlg = _PwdDialog(self, f"为管理员「{name}」设置密码")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.store.create_admin(name, dlg.pwd)
            Toast.info(self, "已添加", f"已添加管理员「{name}」。")
            self._reload_accounts()
            self.mw.rebuild_users(prompt=False)
        except Exception as e:
            Toast.warn(self, "添加失败", str(e))

    def _reset_admin_pwd(self):
        it = self.admins_list.currentItem()
        if it is None:
            Toast.warn(self, "未选择", "请先在管理员列表里选中要重置密码的管理员。")
            return
        name = (it.text() or "").split("　")[0].replace("（当前）", "").strip()
        dlg = _PwdDialog(self, f"重置管理员「{name}」的密码")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.store.set_admin_password(name, dlg.pwd)
            Toast.info(self, "已重置", f"管理员「{name}」的密码已重置，旧密码立即失效。")
        except Exception as e:
            Toast.warn(self, "重置失败", str(e))

    def _del_admin(self):
        it = self.admins_list.currentItem()
        if it is None:
            Toast.warn(self, "未选择", "请先选中要删除的管理员。")
            return
        name = (it.text() or "").replace("（当前）", "").split("　")[0].strip()
        if name == self.name:
            Toast.warn(self, "不能删除自己", "当前登录的管理员不能删除自己；请换另一个管理员账号操作。")
            return
        if len(self.store.admin_names()) <= 1:
            Toast.warn(self, "至少保留一个", "系统至少需要保留一个管理员。")
            return
        ret = QMessageBox.question(self, "确认删除管理员", f"确认删除管理员「{name}」？\n删除后该账号不能再登录。",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.remove_admin(name, by=self.name)
            Toast.info(self, "已删除", f"已删除管理员「{name}」。")
            self._reload_accounts()
        except Exception as e:
            Toast.warn(self, "删除失败", str(e))

    def _add_owner_ui(self):
        name = self.new_owner_name.text().strip()
        if not name:
            Toast.warn(self, "缺少名称", "请填写号主名称。")
            return
        root = self.new_owner_root.text().strip() or name
        try:
            self.store.add_owner(name, root)
            self.new_owner_name.clear()
            self.new_owner_root.clear()
            Toast.info(self, "已添加", f"已添加号主「{name}」（目录：{root}）。")
            self._reload_accounts()
            self.mw.rebuild_users(prompt=False)
        except Exception as e:
            Toast.warn(self, "添加失败", str(e))

    def _del_owner_ui(self):
        it = self.owners_list.currentItem()
        if it is None:
            Toast.warn(self, "未选择", "请先选中要删除的号主。")
            return
        name = (it.text() or "").split("　")[0].strip()
        ret = QMessageBox.question(self, "确认删除号主",
                                   f"确认删除号主「{name}」？\n历史交付记录、统计与文件全部保留，只移除登录身份。",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.remove_owner(name, by=self.name)
            Toast.info(self, "已删除", f"已删除号主「{name}」。")
            self._reload_accounts()
            self.mw.rebuild_users(prompt=False)
        except Exception as e:
            Toast.warn(self, "删除失败", str(e))

    def _add_editor_ui(self):
        name = self.new_editor_name.text().strip()
        if not name:
            Toast.warn(self, "缺少名称", "请填写剪辑师名称。")
            return
        default_owner = self.new_editor_owner.currentText().strip()
        try:
            self.store.add_editor(name, default_owner)
            self.new_editor_name.clear()
            Toast.info(self, "已添加",
                       f"已添加剪辑师「{name}」（默认号主：{default_owner or '未设置'}）。\n"
                       f"该剪辑师在登录框选择『剪辑师』并填写名称「{name}」即可登录。")
            self._reload_accounts()
            self.mw.rebuild_users(prompt=False)
        except Exception as e:
            Toast.warn(self, "添加失败", str(e))

    def _del_editor_ui(self):
        it = self.editors_list.currentItem()
        if it is None:
            Toast.warn(self, "未选择", "请先选中要删除的剪辑师。")
            return
        name = (it.text() or "").split("　")[0].strip()
        ret = QMessageBox.question(self, "确认删除剪辑师",
                                   f"确认删除剪辑师「{name}」？\n删除后该名称不能再登录；历史交付记录全部保留。",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.remove_editor(name)
            Toast.info(self, "已删除", f"已删除剪辑师「{name}」。")
            self._reload_accounts()
            self.mw.rebuild_users(prompt=False)
        except Exception as e:
            Toast.warn(self, "删除失败", str(e))

    # ------------------------------------------------------------ tiers & rules

    def _build_tiers(self):
        import rules as R
        v = QVBoxLayout(self.tab_tiers)
        v.setSpacing(8)
        hint = QLabel("档位是交付时选择的成片等级（如 高剪/中剪/普剪）；每个档位绑定一条计条规则（按成片时长算条数）。\n"
                      "改动只影响之后的新提交 / 退回重交 / 改档的单，已锁定单按当时的条数保留，不会自动翻旧账。\n"
                      "删除建议用「停用」代替：停用后不再出现在交付/改档里，统计表仍保留该列。")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        v.addWidget(hint)
        self.tiers_table = QTableWidget(0, 6)
        self.tiers_table.setHorizontalHeaderLabels(["顺序", "档位名称", "启用", "折算权重", "计条规则", "颜色"])
        style_table(self.tiers_table, stretch_col=4)
        self.tiers_table.verticalHeader().setDefaultSectionSize(36)
        self.tiers_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tiers_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tiers_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tiers_table.setMinimumHeight(190)
        v.addWidget(self.tiers_table)
        row = QHBoxLayout()
        b_add = QPushButton("新增档位")
        b_add.clicked.connect(self._add_tier)
        row.addWidget(b_add)
        b_edit = QPushButton("编辑所选")
        b_edit.setObjectName("ghost")
        b_edit.clicked.connect(self._edit_tier)
        row.addWidget(b_edit)
        b_toggle = QPushButton("启用 / 停用所选")
        b_toggle.setObjectName("ghost")
        b_toggle.clicked.connect(self._toggle_tier)
        row.addWidget(b_toggle)
        b_up = QPushButton("上移")
        b_up.setObjectName("ghost")
        b_up.clicked.connect(lambda: self._move_tier(-1))
        row.addWidget(b_up)
        b_down = QPushButton("下移")
        b_down.setObjectName("ghost")
        b_down.clicked.connect(lambda: self._move_tier(1))
        row.addWidget(b_down)
        b_default = QPushButton("恢复默认三档")
        b_default.setObjectName("ghost")
        b_default.clicked.connect(self._restore_default_tiers)
        row.addWidget(b_default)
        row.addStretch(1)
        b_save = QPushButton("保存并应用档位")
        b_save.clicked.connect(self._save_tiers)
        row.addWidget(b_save)
        v.addLayout(row)

        gb = QGroupBox("试算（验证规则是否符合预期）")
        gl = QHBoxLayout(gb)
        gl.addWidget(QLabel("成片时长"))
        self._preview_sec = NoWheelDoubleSpinBox()
        self._preview_sec.setRange(1.0, 36000.0)
        self._preview_sec.setValue(185.0)
        self._preview_sec.setDecimals(1)
        self._preview_sec.setSuffix(" 秒")
        gl.addWidget(self._preview_sec)
        gl.addWidget(QLabel("→"))
        self._preview_lbl = QLabel("")
        self._preview_lbl.setStyleSheet("font-weight:700;color:#0f5132;")
        self._preview_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        gl.addWidget(self._preview_lbl, 1)
        self._preview_sec.valueChanged.connect(self._update_tier_preview)
        v.addWidget(gb)
        v.addStretch(1)

    def _reload_tiers(self):
        self.tiers_table.setRowCount(0)
        for i, t in enumerate(self._tiers):
            r = self.tiers_table.rowCount()
            self.tiers_table.insertRow(r)
            def mk(txt, center=True):
                it = QTableWidgetItem(str(txt))
                if center:
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                return it
            self.tiers_table.setItem(r, 0, mk(str(i + 1)))
            self.tiers_table.setItem(r, 1, mk(t.get("name") or ""))
            it_en = mk("是" if t.get("enabled", True) else "否")
            if not t.get("enabled", True):
                it_en.setForeground(Qt.GlobalColor.gray)
            self.tiers_table.setItem(r, 2, mk("启用" if t.get("enabled", True) else "停用"))
            self.tiers_table.setItem(r, 3, mk(billing.fmt_count(t.get("weight", 1))))
            self.tiers_table.setItem(r, 4, QTableWidgetItem(rules.rule_text(t.get("rule"))))
            self.tiers_table.setItem(r, 5, mk(t.get("color") or ""))
            self.tiers_table.item(r, 5).setForeground(Qt.GlobalColor.darkCyan)
        self._update_tier_preview()

    def _tier_row(self):
        return self.tiers_table.currentRow()

    def _add_tier(self):
        names = [t.get("name") for t in self._tiers]
        new_default = {"name": "", "enabled": True, "weight": 1, "color": "#0891b2",
                       "rule": rules.rule_mid()}
        dlg = TierEditDialog(self, new_default, names)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.tier:
            return
        self._tiers.append(dlg.tier)
        self._reload_tiers()

    def _edit_tier(self):
        r = self._tier_row()
        if r < 0 or r >= len(self._tiers):
            Toast.warn(self, "未选择", "请先在表格里选中一个档位。")
            return
        cur = self._tiers[r]
        names = [t.get("name") for t in self._tiers]
        dlg = TierEditDialog(self, cur, names)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.tier:
            return
        if dlg.tier["name"] != cur["name"]:
            # 改名提示：历史订单里的旧档位名不会自动迁移
            ret = QMessageBox.question(
                self, "改名提示",
                f"已把档位「{cur['name']}」改名为「{dlg.tier['name']}」。\n\n"
                "历史订单记录里保存的是旧档位名，统计时旧单仍按旧档位列显示（不会丢数据）。\n"
                "如希望统计合并到新名字，请取消后用「新增档位」而不是改名。\n\n继续保存吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if ret != QMessageBox.StandardButton.Yes:
                return
        self._tiers[r] = dlg.tier
        self._reload_tiers()

    def _toggle_tier(self):
        r = self._tier_row()
        if r < 0:
            return
        self._tiers[r]["enabled"] = not bool(self._tiers[r].get("enabled", True))
        self._reload_tiers()

    def _move_tier(self, delta):
        r = self._tier_row()
        j = r + delta
        if r < 0 or j < 0 or j >= len(self._tiers):
            return
        self._tiers[r], self._tiers[j] = self._tiers[j], self._tiers[r]
        self._reload_tiers()
        try:
            self.tiers_table.selectRow(j)
        except Exception:
            pass

    def _restore_default_tiers(self):
        ret = QMessageBox.question(self, "恢复默认档位",
                                   "将把档位恢复为内置默认三档（高剪/中剪/普剪，含默认计条规则），并覆盖当前档位列表。\n确定吗？",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        self._tiers = billing.default_tiers()
        self._reload_tiers()

    def _save_tiers(self):
        if not self._tiers:
            Toast.warn(self, "没有档位", "至少保留一个档位。")
            return
        if not any(t.get("enabled", True) for t in self._tiers):
            Toast.warn(self, "没有启用的档位", "至少启用一个档位。")
            return
        for t in self._tiers:
            err = rules.validate_rule(t.get("rule"))
            if err:
                Toast.warn(self, "规则有误", f"档位「{t.get('name')}」：{err}")
                return
        data = copy.deepcopy(self._settings)
        data["tiers"] = self._tiers
        try:
            self._settings = self.store.save_settings(data)
            gsettings.apply(self._settings)
            self._tiers = copy.deepcopy(self._settings.get("tiers") or [])
            self._reload_tiers()
            self._update_tier_preview()
            Toast.info(self, "已保存", "档位与计条规则已保存并生效（所有终端刷新后一致）。\n\n"
                                       "注意：新规则只对之后新提交 / 退回重交 / 改档的单生效；已锁定的单保持原条数。")
        except Exception as e:
            Toast.warn(self, "保存失败", str(e))

    def _update_tier_preview(self, *_):
        try:
            sec = float(self._preview_sec.value())
            parts = []
            for t in self._tiers:
                val = rules.eval_rule(t.get("rule"), sec)
                parts.append(f"{t.get('name')} = {billing.fmt_count(billing.norm_count(val))} 条")
            self._preview_lbl.setText("　｜　".join(parts) if parts else "—")
        except Exception:
            self._preview_lbl.setText("—")

    # ------------------------------------------------------------ global options

    def _build_options(self):
        v = QVBoxLayout(self.tab_options)
        v.setSpacing(10)

        gb_term = QGroupBox("角色称谓（界面显示用，可按团队习惯改名）")
        f1 = QFormLayout(gb_term)
        self.term_owner = QLineEdit()
        self.term_owner.setMaxLength(12)
        self.term_editor = QLineEdit()
        self.term_editor.setMaxLength(12)
        self.term_admin = QLineEdit()
        self.term_admin.setMaxLength(12)
        f1.addRow("号主称谓", self.term_owner)
        f1.addRow("剪辑师称谓", self.term_editor)
        f1.addRow("管理员称谓", self.term_admin)
        v.addWidget(gb_term)

        gb_stat = QGroupBox("条数精度与统计口径")
        f2 = QFormLayout(gb_stat)
        self.step_combo = NoWheelComboBox()
        self.step_combo.addItem("0.5 条（默认，如 2.5 条）", 0.5)
        self.step_combo.addItem("1 条（整数）", 1.0)
        self.step_combo.addItem("0.1 条", 0.1)
        self.step_combo.addItem("0.25 条", 0.25)
        f2.addRow("条数精度", self.step_combo)
        self.month_combo = NoWheelComboBox()
        self.month_combo.addItem("按确认锁定日归月（默认）", "lock")
        self.month_combo.addItem("按提交日归月", "submit")
        f2.addRow("月统计口径", self.month_combo)
        self.period_month_spin = NoWheelSpinBox()
        self.period_month_spin.setRange(1, 366)
        self.period_month_spin.setSuffix(" 天")
        f2.addRow("套餐期「1 个月」按几天算", self.period_month_spin)
        self.local_tpl_edit = QLineEdit()
        self.local_tpl_edit.setPlaceholderText("{month}月/{date}/{folder}")
        f2.addRow("本地工作目录模板", self.local_tpl_edit)
        hint_tpl = QLabel("占位符：{month}=数字月（12）、{month2}=两位月（12）、{date}=日期目录名（1221）、{folder}=任务名；Windows 下 / 与 \\ 均可。")
        hint_tpl.setObjectName("muted")
        hint_tpl.setWordWrap(True)
        f2.addRow("", hint_tpl)
        v.addWidget(gb_stat)

        gb_bak = QGroupBox("自动备份（把 _系统 关键数据打包 zip 到 _系统/备份/）")
        f3 = QFormLayout(gb_bak)
        self.bak_chk = QCheckBox("启用自动备份（管理员登录时检查，到期自动备份一次）")
        f3.addRow("", self.bak_chk)
        self.bak_keep_spin = NoWheelSpinBox()
        self.bak_keep_spin.setRange(1, 60)
        self.bak_keep_spin.setSuffix(" 份")
        f3.addRow("保留最近", self.bak_keep_spin)
        self.bak_days_spin = NoWheelSpinBox()
        self.bak_days_spin.setRange(1, 30)
        self.bak_days_spin.setSuffix(" 天")
        f3.addRow("备份间隔", self.bak_days_spin)
        v.addWidget(gb_bak)

        gb_det = QGroupBox("内容检测（二维码 / 手机号 / 车牌；开源版默认关闭）")
        f4 = QFormLayout(gb_det)
        self.det_chk = QCheckBox("启用内容检测（需本机已安装检测依赖/模型；关闭时不显示检测入口）")
        f4.addRow("", self.det_chk)
        self.det_fps = NoWheelDoubleSpinBox()
        self.det_fps.setRange(0.2, 5.0)
        self.det_fps.setSingleStep(0.5)
        self.det_fps.setSuffix(" 帧/秒")
        f4.addRow("抽帧频率", self.det_fps)
        self.det_mode = NoWheelComboBox()
        self.det_mode.addItem("手动检测（点待确认页『检测』按钮才检测）", "manual")
        self.det_mode.addItem("自动检测（刷新/来新单时自动检测）", "auto")
        f4.addRow("触发方式", self.det_mode)
        v.addWidget(gb_det)

        row = QHBoxLayout()
        b_save = QPushButton("保存全局设置")
        b_save.clicked.connect(self._save_options)
        row.addWidget(b_save)
        b_reset = QPushButton("恢复默认设置")
        b_reset.setObjectName("ghost")
        b_reset.clicked.connect(self._reset_options)
        row.addWidget(b_reset)
        row.addStretch(1)
        v.addLayout(row)
        v.addStretch(1)

    def _reload_options(self):
        s = self._settings or gsettings.default_settings()
        terms = s.get("terms") or {}
        _dt = gsettings.DEFAULT_TERMS
        self.term_owner.setText(str(terms.get("owner") or _dt.get("owner", "号主")))
        self.term_editor.setText(str(terms.get("editor") or _dt.get("editor", "剪辑师")))
        self.term_admin.setText(str(terms.get("admin") or _dt.get("admin", "管理员")))
        opt = s.get("options") or {}
        idx = self.step_combo.findData(float(opt.get("count_step", 0.5)))
        self.step_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.month_combo.setCurrentIndex(1 if str(opt.get("month_by") or "lock") == "submit" else 0)
        self.period_month_spin.setValue(int(opt.get("period_month_days") or 30))
        self.local_tpl_edit.setText(str(opt.get("local_dir_template") or "{month}月/{date}/{folder}"))
        self.bak_chk.setChecked(bool(opt.get("auto_backup", True)))
        self.bak_keep_spin.setValue(int(opt.get("backup_keep") or 7))
        self.bak_days_spin.setValue(int(opt.get("backup_interval_days") or 1))
        self.det_chk.setChecked(bool(opt.get("detect_enabled", False)))
        self.det_fps.setValue(float(opt.get("detect_fps") or 0.5))
        self.det_mode.setCurrentIndex(1 if str(opt.get("detect_mode") or "manual") == "auto" else 0)

    def _save_options(self):
        data = copy.deepcopy(self._settings)
        _dt = gsettings.DEFAULT_TERMS
        data["terms"] = {
            "owner": self.term_owner.text().strip() or _dt.get("owner", "号主"),
            "editor": self.term_editor.text().strip() or _dt.get("editor", "剪辑师"),
            "admin": self.term_admin.text().strip() or _dt.get("admin", "管理员"),
        }
        opt = dict(data.get("options") or {})
        opt.update({
            "count_step": float(self.step_combo.currentData()),
            "month_by": str(self.month_combo.currentData() or "lock"),
            "period_month_days": int(self.period_month_spin.value()),
            "local_dir_template": self.local_tpl_edit.text().strip() or "{month}月/{date}/{folder}",
            "auto_backup": bool(self.bak_chk.isChecked()),
            "backup_keep": int(self.bak_keep_spin.value()),
            "backup_interval_days": int(self.bak_days_spin.value()),
            "detect_enabled": bool(self.det_chk.isChecked()),
            "detect_fps": float(self.det_fps.value()),
            "detect_mode": str(self.det_mode.currentData() or "manual"),
        })
        data["options"] = opt
        try:
            self._settings = self.store.save_settings(data)
            gsettings.apply(self._settings)
            self.mw.cfg["local_dir_template"] = str(opt.get("local_dir_template") or "")
            self._reload_options()
            Toast.info(self, "已保存", "全局设置已保存并生效。\n条数精度变更只影响之后新计算的条数（已保存的订单条数不变）。")
            QTimer.singleShot(0, self.mw.retranslate_ui)
        except Exception as e:
            Toast.warn(self, "保存失败", str(e))

    def _reset_options(self):
        ret = QMessageBox.question(self, "恢复默认设置",
                                   "将把称谓、精度、统计口径、备份、检测开关恢复为默认值（档位不受影响）。\n确定吗？",
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        data = copy.deepcopy(self._settings)
        data["terms"] = dict(gsettings.DEFAULT_TERMS)
        data["options"] = copy.deepcopy(gsettings.DEFAULT_OPTIONS)
        try:
            self._settings = self.store.save_settings(data)
            gsettings.apply(self._settings)
            self.mw.cfg["local_dir_template"] = str(gsettings.DEFAULT_OPTIONS.get("local_dir_template") or "")
            self._reload_options()
            Toast.info(self, "已恢复", "已恢复默认全局设置。")
            QTimer.singleShot(0, self.mw.retranslate_ui)
        except Exception as e:
            Toast.warn(self, "恢复失败", str(e))

    # ------------------------------------------------------------ maintenance

    def _build_maint(self):
        v = QVBoxLayout(self.tab_maint)
        v.setSpacing(10)
        gb_lang = QGroupBox("界面语言（仅本机生效）")
        fl = QFormLayout(gb_lang)
        self.lang_combo = NoWheelComboBox()
        self.lang_combo.addItem("中文（简体）", "zh")
        self.lang_combo.addItem("English", "en")
        self.lang_combo.setToolTip("切换本机界面语言，立即生效")
        fl.addRow("界面语言", self.lang_combo)
        self.lang_combo.activated.connect(self._on_lang_activated)
        v.addWidget(gb_lang)

        gb = QGroupBox("数据位置与备份")
        l = QVBoxLayout(gb)
        self.maint_info = QLabel("")
        self.maint_info.setObjectName("muted")
        self.maint_info.setWordWrap(True)
        self.maint_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        l.addWidget(self.maint_info)
        r = QHBoxLayout()
        b_open = QPushButton("打开数据目录")
        b_open.setObjectName("ghost")
        b_open.clicked.connect(self._open_data_dir)
        r.addWidget(b_open)
        b_bak = QPushButton("立即备份")
        b_bak.clicked.connect(self._backup_now)
        r.addWidget(b_bak)
        self.bak_lbl = QLabel("")
        self.bak_lbl.setObjectName("muted")
        r.addWidget(self.bak_lbl, 1)
        l.addLayout(r)
        self.bak_list = QListWidget()
        self.bak_list.setMaximumHeight(110)
        l.addWidget(self.bak_list)
        v.addWidget(gb)

        gb2 = QGroupBox("最近操作日志（_系统/ops.jsonl 末尾 200 条）")
        l2 = QVBoxLayout(gb2)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMinimumHeight(200)
        f = QFont("Consolas")
        f.setStyleHint(QFont.StyleHint.Monospace)
        self.log_edit.setFont(f)
        l2.addWidget(self.log_edit)
        r2 = QHBoxLayout()
        b_ref = QPushButton("刷新日志")
        b_ref.setObjectName("ghost")
        b_ref.clicked.connect(self._reload_maint)
        r2.addWidget(b_ref)
        r2.addStretch(1)
        l2.addLayout(r2)
        v.addWidget(gb2)

        gb3 = QGroupBox("关于")
        l3 = QVBoxLayout(gb3)
        if i18n.is_en():
            about_txt = (
                f"{APP_BRAND} · Clip Delivery System (Open Source Edition) v{appversion.APP_VERSION}\n"
                "License: GNU Affero General Public License v3.0 (AGPL-3.0); see LICENSE in the repository.\n"
                "Third-party components: PySide6 (LGPLv3), FFmpeg, openpyxl, etc. See THIRD_PARTY_NOTICES.md.\n"
                "This software does not upload business data anywhere; data stays in the shared drive / data folder you chose (JSON files + clip files).\n"
                "Threat model: the admin password is a lightweight guard inside the shared drive; it cannot stop someone who can edit data files directly.\n"
                f"Source code: {PROJECT_URL}"
            )
        else:
            about_txt = (
                f"{APP_BRAND} · {APP_NAME}（开源版） v{appversion.APP_VERSION}\n"
                "开源协议：GNU Affero General Public License v3.0（AGPL-3.0），详见仓库 LICENSE 文件。\n"
                "第三方组件：PySide6 (LGPLv3)、FFmpeg、openpyxl 等，详见 THIRD_PARTY_NOTICES.md。\n"
                "本软件不联网上传任何业务数据；数据保存在你选择的共享盘/数据目录里（JSON 文件 + 成片文件）。\n"
                "威胁模型：管理员密码是共享盘内轻量级保护，不能防止能直接改数据目录文件的人。\n"
                f"源码仓库：{PROJECT_URL}"
            )
        about = QLabel(about_txt)
        about.setWordWrap(True)
        about.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        l3.addWidget(about)
        v.addWidget(gb3)
        v.addStretch(1)

    def _on_lang_activated(self, idx):
        try:
            lang = str(self.lang_combo.itemData(idx) or "zh")
            if lang != i18n.get_language():
                self.mw.apply_language(lang)
        except Exception:
            pass

    def _reload_maint(self):
        try:
            _li = self.lang_combo.findData(str(self.mw.cfg.get("language") or "zh"))
            self.lang_combo.setCurrentIndex(_li if _li >= 0 else 0)
        except Exception:
            pass
        try:
            root = str(self.store.root)
        except Exception:
            root = ""
        bdir = Path(root) / "_系统" / "备份" if root else None
        bak_files = sorted(bdir.glob("backup_*.zip"), key=lambda p: p.name, reverse=True) if (bdir and bdir.is_dir()) else []
        last = bak_files[0].name if bak_files else i18n.tr("（还没有备份）")
        self.maint_info.setText(
            f"数据根目录：{root}\n"
            f"账号文件：{self.store.accounts_path()}\n"
            f"全局设置：{self.store.settings_path()}\n"
            f"备份目录：{bdir or '—'}（最近备份：{last}）")
        self.bak_list.clear()
        for p in bak_files[:30]:
            try:
                sz = human_size(p.stat().st_size)
            except Exception:
                sz = "?"
            self.bak_list.addItem(f"{p.name}　{sz}")
        self._reload_log()

    def _reload_log(self):
        try:
            p = self.store.sys_dir / "ops.jsonl"
            lines = []
            if p.exists():
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-200:]
            out = []
            for ln in lines:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    ev = json.loads(ln)
                    out.append(f"{ev.get('at', '')}  {ev.get('op', '')}  by {ev.get('by', '')}  {json.dumps(ev.get('detail') or {}, ensure_ascii=False)}")
                except Exception:
                    out.append(ln)
            self.log_edit.setPlainText("\n".join(reversed(out)) or "（暂无操作日志）")
        except Exception as e:
            self.log_edit.setPlainText(f"读取日志失败：{e}")

    def _open_data_dir(self):
        try:
            root = str(self.store.root)
            if not root or not Path(root).exists():
                Toast.warn(self, "目录不存在", f"数据根目录不存在：{root}")
                return
            if os.name == "nt":
                os.startfile(root)
            else:
                subprocess.Popen(["xdg-open", root])
        except Exception as e:
            Toast.warn(self, "打开失败", str(e))

    def _backup_now(self):
        if self._backup_worker is not None and self._backup_worker.isRunning():
            return
        keep = int(gsettings.option("backup_keep", 7) or 7)
        store = self.store
        self.bak_lbl.setText("正在备份…")
        w = FnWorker(lambda progress, msg: store.backup_system(keep=keep))
        w.ok.connect(self._on_backup_done)
        w.fail.connect(self._on_backup_fail)
        self._backup_worker = w
        w.start()

    def _on_backup_done(self, res):
        self._backup_worker = None
        res = res or {}
        self.bak_lbl.setText("")
        self._reload_maint()
        Toast.info(self, "备份完成",
                   f"备份文件：{res.get('file')}\n大小：{human_size(res.get('size') or 0)}（{res.get('files', 0)} 个文件）\n"
                   f"保留最近 {res.get('kept', 0)} 份" + (f"，清理旧备份 {res.get('deleted', 0)} 份" if res.get("deleted") else ""))

    def _on_backup_fail(self, err):
        self._backup_worker = None
        self.bak_lbl.setText("备份失败")
        Toast.warn(self, "备份失败", str(err))

    # ------------------------------------------------------------ auto backup check

    def auto_backup_if_due(self):
        """管理员登录时调用：开启自动备份且距离上次备份超过间隔天数则后台备份一次。"""
        try:
            if not gsettings.option("auto_backup", True):
                return
            bdir = self.store.sys_dir / "备份"
            files = sorted(bdir.glob("backup_*.zip"), key=lambda p: p.stat().st_mtime) if bdir.is_dir() else []
            days = int(gsettings.option("backup_interval_days", 1) or 1)
            if files:
                last = files[-1].stat().st_mtime
                if time.time() - last < days * 86400:
                    return
            keep = int(gsettings.option("backup_keep", 7) or 7)
            store = self.store
            w = FnWorker(lambda progress, msg: store.backup_system(keep=keep))
            w.ok.connect(lambda res: self._reload_maint())
            self._backup_worker = w
            w.start()
        except Exception:
            pass


# ======================================================================
# 设置
# ======================================================================

ACCOUNTS_TEMPLATE = default_accounts()


class SettingsTab(QWidget):
    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        self.role = mw.current.get("role", "")
        self.name = mw.current.get("name", "")
        self.scan_worker = None
        self._clean_worker = None
        self._build()
        self._load()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("tabScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setObjectName("tabInner")
        self.inner = inner
        self.scroll.setWidget(inner)
        outer.addWidget(self.scroll)
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(4, 8, 4, 4)
        lay.setSpacing(10)
        h1 = QLabel("设置")
        h1.setObjectName("pageTitle")
        lay.addWidget(h1)

        # 横向分栏容器：按窗口宽度自动双栏 / 单栏，卡片按内容分组左右摆放（不再一路向下）
        self._cards = []
        self._two_cols = None
        self._col_wrap = QWidget()
        self._col_h = QHBoxLayout(self._col_wrap)
        self._col_h.setContentsMargins(0, 0, 0, 0)
        self._col_h.setSpacing(10)
        self._col_l = QVBoxLayout()
        self._col_l.setSpacing(10)
        self._col_r = QVBoxLayout()
        self._col_r.setSpacing(10)
        self._col_h.addLayout(self._col_l, 1)
        self._col_h.addLayout(self._col_r, 1)
        lay.addWidget(self._col_wrap)

        box = QGroupBox("本机设置")
        form = QFormLayout(box)
        form.setSpacing(8)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.lang_combo = NoWheelComboBox()
        self.lang_combo.addItem("中文（简体）", "zh")
        self.lang_combo.addItem("English", "en")
        self.lang_combo.setToolTip("界面语言（仅本机生效）；保存后立即切换界面语言")
        form.addRow("界面语言", self.lang_combo)

        self.shared_edit = QLineEdit()
        self.shared_edit.setPlaceholderText(r"共享盘根目录，例如 Z:\  （其下直接是各号主目录，如 Z:\张三）")
        b1 = QPushButton("浏览")
        b1.setObjectName("ghost")
        b1.clicked.connect(self._browse_shared)
        row1 = QHBoxLayout(); row1.addWidget(self.shared_edit, 1); row1.addWidget(b1)
        form.addRow("共享盘根目录", row1)

        self.local_edit = QLineEdit()
        self.local_edit.setPlaceholderText(r"剪辑师本地工作根目录，例如 E:\  （自动建 12月\1221\任务包）")
        b2 = QPushButton("浏览")
        b2.setObjectName("ghost")
        b2.clicked.connect(self._browse_local)
        row2 = QHBoxLayout(); row2.addWidget(self.local_edit, 1); row2.addWidget(b2)
        form.addRow("本地工作根目录", row2)

        claim_row = QHBoxLayout()
        self.chk_claim_auto = QCheckBox("领取任务后自动复制素材到本地工作目录")
        self.chk_claim_auto.setToolTip("勾选：点『领取』后自动把素材复制到本地工作目录；\n取消勾选：领取只改名登记，之后在任务大厅点『复制到本地』再复制")
        claim_row.addWidget(self.chk_claim_auto)
        claim_row.addStretch(1)
        form.addRow("领取后复制", claim_row)

        row3 = QHBoxLayout()
        self.refresh_spin = NoWheelSpinBox()
        self.refresh_spin.setRange(1, 240)
        self.refresh_spin.setSuffix(" 分钟")
        self.refresh_spin.setToolTip("任务大厅自动扫描共享盘间隔（分钟，默认 60）；多人同时在线建议 60 分钟以上，保存后下次刷新/重开生效")
        row3.addWidget(self.refresh_spin)
        row3.addStretch(1)
        form.addRow("任务大厅自动刷新", row3)

        # 内容检测由管理员在『管理中心 → 全局设置』统一开启/关闭与配置（开源版默认关闭）
        self.detect_hint = QLabel("")
        self.detect_hint.setObjectName("muted")
        self.detect_hint.setWordWrap(True)
        form.addRow("内容检测", self.detect_hint)

        tray_row = QHBoxLayout()
        self.chk_tray = QCheckBox("点关闭(X)时隐藏到右下角托盘继续运行")
        self.chk_tray.setToolTip("勾选：关闭窗口只是隐藏到托盘继续运行，右键托盘图标才可退出；取消勾选：点 X 直接退出软件")
        tray_row.addWidget(self.chk_tray)
        tray_row.addStretch(1)
        form.addRow("关闭窗口", tray_row)

        hk_row = QHBoxLayout()
        self.chk_hotkey = QCheckBox("启用显示/隐藏窗口全局热键")
        self.chk_hotkey.setToolTip("勾选后窗口隐藏或在后台时也能按热键呼出/隐藏主窗口")
        hk_row.addWidget(self.chk_hotkey)
        self.hotkey_edit = QKeySequenceEdit()
        self.hotkey_edit.setMaximumWidth(220)
        self.hotkey_edit.setToolTip("点击后直接按组合键，例如 Ctrl+Alt+H；至少包含 Ctrl / Alt / Shift 之一")
        self.hotkey_edit.setKeySequence(QKeySequence("Ctrl+Alt+H"))
        self.chk_hotkey.toggled.connect(self.hotkey_edit.setEnabled)
        hk_row.addWidget(self.hotkey_edit)
        hk_row.addStretch(1)
        form.addRow("显示/隐藏热键", hk_row)
        self.hotkey_lbl = QLabel("")
        self.hotkey_lbl.setObjectName("muted")
        self.hotkey_lbl.setWordWrap(True)
        form.addRow("", self.hotkey_lbl)

        notify_row = QHBoxLayout()
        self.chk_notify = QCheckBox("剪辑师交新成片时提醒号主（提示音 + 托盘气泡）")
        self.chk_notify.setToolTip("提示音 + 右下角托盘气泡 + 任务栏闪烁")
        notify_row.addWidget(self.chk_notify)
        notify_row.addStretch(1)
        form.addRow("新成片提醒", notify_row)
        if self.role != "owner":
            self.chk_notify.setEnabled(False)
            self.chk_notify.setToolTip("仅号主登录时生效")

        edge_row = QHBoxLayout()
        self.chk_edge = QCheckBox("窗口拖到屏幕左 / 右 / 底边时自动隐藏")
        self.chk_edge.setToolTip("鼠标移到边缘细条上自动滑出")
        edge_row.addWidget(self.chk_edge)
        edge_row.addStretch(1)
        form.addRow("贴边隐藏", edge_row)

        hist_row = QHBoxLayout()
        self.hist_days_spin = NoWheelSpinBox()
        self.hist_days_spin.setRange(1, 90)
        self.hist_days_spin.setValue(HIST_DEFAULT_DAYS)
        self.hist_days_spin.setSuffix(" 天")
        self.hist_days_spin.setToolTip("「我的交付记录」窗口默认只显示最近 N 天（默认 7 天），超期的自动从该窗口清理；\n不影响共享盘台账、统计和已锁定数据")
        hist_row.addWidget(self.hist_days_spin)
        hist_row.addStretch(1)
        form.addRow("交付记录保留", hist_row)

        rowb = QHBoxLayout()
        btn_save = QPushButton("保存本机设置")
        btn_save.clicked.connect(self._save)
        rowb.addWidget(btn_save)
        self.btn_test = QPushButton("测试扫描")
        self.btn_test.setObjectName("ghost")
        self.btn_test.setToolTip("按当前填写的共享盘根目录，检查 号主目录 → 月份目录 → 日期目录 → 任务包 的识别情况")
        self.btn_test.clicked.connect(self._test_scan)
        rowb.addWidget(self.btn_test)
        rowb.addStretch(1)
        form.addRow("", rowb)
        self._add_card(box, 0)

        if self.role == "owner":
            box_own = QGroupBox("我的号主目录（号主自定：共享盘根下属于你的那个目录）")
            ol = QVBoxLayout(box_own)
            hint = QLabel(
                "选择或填写你在共享盘根下的目录名（如 张三），也可直接填完整路径（如 Z:\\张三）。\n"
                "月份目录（11月、12月、1月…）与日期目录（1201、1202…）由程序自动识别，无需手动配置。"
            )
            hint.setObjectName("muted")
            hint.setWordWrap(True)
            ol.addWidget(hint)
            orow = QHBoxLayout()
            self.owner_root_combo = NoWheelComboBox()
            self.owner_root_combo.setEditable(True)
            self.owner_root_combo.setMinimumWidth(160)
            orow.addWidget(self.owner_root_combo, 1)
            b_browse = QPushButton("浏览…")
            b_browse.setObjectName("ghost")
            b_browse.setToolTip("在资源管理器里选择你的号主目录（共享盘根下属于你的那个目录）")
            b_browse.clicked.connect(self._browse_owner_root)
            orow.addWidget(b_browse)
            ol.addLayout(orow)
            orow2 = QHBoxLayout()
            b_list = QPushButton("刷新目录列表")
            b_list.setObjectName("ghost")
            b_list.clicked.connect(self._load_owner_dirs)
            orow2.addWidget(b_list)
            b_save_root = QPushButton("保存我的号主目录")
            b_save_root.clicked.connect(self._save_owner_root)
            orow2.addWidget(b_save_root)
            orow2.addStretch(1)
            ol.addLayout(orow2)
            self.owner_root_lbl = QLabel("")
            self.owner_root_lbl.setObjectName("muted")
            self.owner_root_lbl.setWordWrap(True)
            ol.addWidget(self.owner_root_lbl)
            self._add_card(box_own, 0)

        if self.role == "owner":
            box_cache = QGroupBox("缓存清理（历史成片自动清理，避免占满共享盘空间）")
            cl = QVBoxLayout(box_cache)
            chint = QLabel(
                "规则：按订单【锁定时间】计算，超过保留天数的成片文件会被自动删除——只删你名下 "
                "{号主根}/成片交付 里的成片视频；\n"
                "待确认 / 已退回的单永不自动删除；台账（_交付记录）、检测截图、领取记录、素材都不动。\n"
                "已退回的单可单独点下方『清理已退回成片』手动清理（不按保留天数，确认后立即删除）。\n"
                "号主登录后自动检查一次，之后每 12 小时检查一次；也可以随时点下方按钮立即清理。")
            chint.setObjectName("muted")
            chint.setWordWrap(True)
            cl.addWidget(chint)
            crow = QHBoxLayout()
            crow.addWidget(QLabel("自动清理保留天数"))
            self.retention_spin = NoWheelSpinBox()
            self.retention_spin.setRange(0, 365)
            self.retention_spin.setValue(15)
            self.retention_spin.setSuffix(" 天")
            self.retention_spin.setSpecialValueText("0 天（不自动清理）")
            self.retention_spin.setToolTip("超过保留天数的已锁定成片会被自动删除；设为 0 表示关闭自动清理（下方手动清理按钮仍可用）")
            crow.addWidget(self.retention_spin)
            crow.addStretch(1)
            cl.addLayout(crow)
            brow_cl = QHBoxLayout()
            self.btn_clean_cache = QPushButton("清除缓存（清理历史成片）")
            self.btn_clean_cache.setObjectName("dangerBtn")
            self.btn_clean_cache.setToolTip("先统计将删除的成片数量与可释放空间，确认后才真正删除")
            self.btn_clean_cache.clicked.connect(self._clean_cache_clicked)
            brow_cl.addWidget(self.btn_clean_cache)
            self.clean_lbl = QLabel("")
            self.clean_lbl.setObjectName("muted")
            brow_cl.addWidget(self.clean_lbl, 1)
            cl.addLayout(brow_cl)
            brow_ret = QHBoxLayout()
            self.btn_clean_returned = QPushButton("清理已退回成片")
            self.btn_clean_returned.setObjectName("ghost")
            self.btn_clean_returned.setToolTip("单独清理【已退回】订单的成片视频（不按保留天数，确认后立即删除）；台账/检测截图/素材不动，订单记录保留")
            self.btn_clean_returned.clicked.connect(self._clean_returned_clicked)
            brow_ret.addWidget(self.btn_clean_returned)
            self.clean_ret_lbl = QLabel("")
            self.clean_ret_lbl.setObjectName("muted")
            brow_ret.addWidget(self.clean_ret_lbl, 1)
            cl.addLayout(brow_ret)
            self._add_card(box_cache, 1)

        note = QLabel("账号、档位、计条规则、全局设置由管理员在『管理中心』维护；本页只保存本机设置。")
        note.setObjectName("muted")
        note.setWordWrap(True)
        self._add_card(note, 0)
        self._apply_column_mode(force=True)
        lay.addStretch(1)

    def _add_card(self, w, col=0):
        self._cards.append((w, 1 if col == 1 else 0))

    def _apply_column_mode(self, force=False):
        """设置页横向分栏：可用宽度够时分双栏，窄窗口自动退回单栏。"""
        try:
            vw = int(self.scroll.viewport().width())
        except Exception:
            vw = 1200
        two = vw >= 1040
        if not force and self._two_cols == two:
            return
        self._two_cols = two
        # 单栏时右列不占宽度（否则卡片只占一半）；双栏时左右等宽
        try:
            self._col_h.setStretch(0, 1)
            self._col_h.setStretch(1, 1 if two else 0)
            self._col_h.setSpacing(10 if two else 0)
        except Exception:
            pass
        for lay_ in (self._col_l, self._col_r):
            while lay_.count():
                it = lay_.takeAt(0)
                wd = it.widget()
                if wd is not None:
                    wd.setParent(None)
        for box, col in self._cards:
            target = self._col_r if (two and col == 1) else self._col_l
            target.addWidget(box)
            try:
                box.show()
            except Exception:
                pass
        self._col_l.addStretch(1)
        self._col_r.addStretch(1)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        try:
            if self._cards:
                QTimer.singleShot(0, self._apply_column_mode)
        except Exception:
            pass

    def showEvent(self, ev):
        super().showEvent(ev)
        try:
            if self._cards:
                QTimer.singleShot(0, self._apply_column_mode)
        except Exception:
            pass

    def _same_root(self, sr: str) -> bool:
        a = str(sr or "").replace("\\", "/").rstrip("/").lower()
        b = str(self.mw.store.root).replace("\\", "/").rstrip("/").lower()
        return a == b

    def _load(self):
        cfg = self.mw.cfg
        try:
            _li = self.lang_combo.findData(str(cfg.get("language") or "zh"))
            self.lang_combo.setCurrentIndex(_li if _li >= 0 else 0)
        except Exception:
            pass
        self.shared_edit.setText(cfg.get("shared_root") or "")
        self.local_edit.setText(cfg.get("local_root") or "")
        self.refresh_spin.setValue(int(cfg.get("refresh_minutes") or 60))
        if hasattr(self, "detect_hint"):
            try:
                _de = bool(gsettings.option("detect_enabled", False))
                if _de:
                    _dm = "自动检测" if str(gsettings.option("detect_mode", "manual")) == "auto" else "手动检测"
                    self.detect_hint.setText(
                        f"已开启（{_dm}，抽帧 {gsettings.option('detect_fps', 0.5)} 帧/秒）· 由管理员在『管理中心 → 全局设置』调整")
                else:
                    self.detect_hint.setText(
                        "未开启（开源版默认关闭）· 如需使用可由管理员在『管理中心 → 全局设置』开启")
            except Exception:
                self.detect_hint.setText("")
        self.chk_tray.setChecked(bool(cfg.get("close_to_tray", True)))
        if hasattr(self, "chk_claim_auto"):
            self.chk_claim_auto.setChecked(bool(cfg.get("claim_auto_copy", True)))
        if hasattr(self, "chk_notify"):
            self.chk_notify.setChecked(bool(cfg.get("notify_sound", True)))
        if hasattr(self, "chk_edge"):
            self.chk_edge.setChecked(bool(cfg.get("edge_hide", True)))
        if hasattr(self, "hist_days_spin"):
            try:
                _hd = int(cfg.get("deliver_history_days", HIST_DEFAULT_DAYS) or HIST_DEFAULT_DAYS)
            except Exception:
                _hd = HIST_DEFAULT_DAYS
            self.hist_days_spin.setValue(max(1, min(90, _hd)))
        hk = str(cfg.get("hotkey_toggle") or "").strip()
        self.chk_hotkey.setChecked(bool(hk))
        self.hotkey_edit.setEnabled(bool(hk))
        self.hotkey_edit.setKeySequence(QKeySequence(hk or "Ctrl+Alt+H"))
        self.hotkey_lbl.setText(getattr(self.mw, "_hotkey_msg", "") or "")
        if hasattr(self, "retention_spin"):
            try:
                rd = int(cfg.get("retention_days", 15))
            except Exception:
                rd = 15
            self.retention_spin.setValue(max(0, min(365, rd)))
        if self.role == "owner":
            self._load_owner_dirs()

    def _browse_shared(self):
        d = QFileDialog.getExistingDirectory(self, "选择共享盘根目录（如 Z:\\ 或某个盘符根）")
        if d:
            self.shared_edit.setText(d)

    def _browse_local(self):
        d = QFileDialog.getExistingDirectory(self, "选择本地工作根目录（如 E:\\）")
        if d:
            self.local_edit.setText(d)

    # ---------------- 号主自定目录

    def _owner_root_value(self) -> str:
        for o in self.mw.store.load_accounts().get("owners", []):
            if o.get("name") == self.name:
                return str(o.get("root") or "")
        return ""

    def _load_owner_dirs(self):
        if self.role != "owner" or not hasattr(self, "owner_root_combo"):
            return
        try:
            dirs = self.mw.store.list_owner_dirs()
        except Exception:
            dirs = []
        cur = self._owner_root_value() or self.owner_root_combo.currentText().strip()
        self.owner_root_combo.blockSignals(True)
        self.owner_root_combo.clear()
        for d in dirs:
            self.owner_root_combo.addItem(d)
        if cur:
            self.owner_root_combo.setEditText(cur)
        self.owner_root_combo.blockSignals(False)
        self.owner_root_lbl.setText(
            f"共享盘根下可选目录：{'、'.join(dirs) or '（无）'}　｜　当前生效目录：{self.mw.store.owner_root(self.name)}"
        )

    def _browse_owner_root(self):
        start = str(self.mw.store.root)
        d = QFileDialog.getExistingDirectory(self, "选择你的号主目录（共享盘根下的目录）", start)
        if not d:
            return
        val = d
        try:
            rel = Path(d).resolve().relative_to(self.mw.store.root.resolve())
            if str(rel) not in (".", ""):
                val = rel.as_posix()
        except Exception:
            pass
        self.owner_root_combo.setEditText(val)

    def _save_owner_root(self):
        if self.role != "owner":
            return
        val = self.owner_root_combo.currentText().strip()
        if not val:
            Toast.warn(self, "缺少目录", "请选择或填写你的号主目录。")
            return
        # 若填的是共享盘根下的绝对路径，自动存成相对目录名（换盘符/映射盘也能用）
        try:
            rp = Path(val)
            if rp.is_absolute():
                rel = rp.resolve().relative_to(self.mw.store.root.resolve())
                if str(rel) not in (".", ""):
                    val = rel.as_posix()
        except Exception:
            pass
        try:
            self.mw.store.update_owner_root(self.name, val)
            new_root = self.mw.store.owner_root(self.name)
            msg = f"已保存：{self.name} 的号主目录 = {new_root}"
            if not new_root.is_dir():
                msg += "\n\n注意：该目录当前不存在，请确认目录名是否正确。"
            Toast.info(self, "已保存", msg)
            self._load_owner_dirs()
        except Exception as e:
            Toast.warn(self, "保存失败", str(e))

    # ---------------- 测试扫描

    def _test_scan(self):
        if self.scan_worker is not None and self.scan_worker.isRunning():
            return
        sr = self._norm_root(self.shared_edit.text())
        if not sr:
            Toast.warn(self, "缺少共享盘", "请先填写共享盘根目录，再测试扫描。")
            return
        self.btn_test.setEnabled(False)
        self.btn_test.setText("扫描中…")
        store = SharedStore(sr)
        self.scan_worker = FnWorker(lambda prog, msg: library.diagnose_scan(store))
        self.scan_worker.ok.connect(self._show_diag)
        self.scan_worker.fail.connect(self._diag_fail)
        self.scan_worker.start()

    def _diag_fail(self, err):
        self.btn_test.setEnabled(True)
        self.btn_test.setText("测试扫描")
        Toast.warn(self, "测试扫描失败", err)

    def _show_diag(self, diag):
        self.btn_test.setEnabled(True)
        self.btn_test.setText("测试扫描")
        dlg = QDialog(self)
        dlg.setWindowTitle("测试扫描结果")
        dlg.resize(780, 580)
        v = QVBoxLayout(dlg)
        edit = QPlainTextEdit()
        edit.setReadOnly(True)
        edit.setPlainText(diag.get("text") or "")
        f = QFont("Consolas")
        f.setStyleHint(QFont.StyleHint.Monospace)
        edit.setFont(f)
        v.addWidget(edit)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(dlg.reject)
        bb.accepted.connect(dlg.accept)
        v.addWidget(bb)
        dlg.exec()

    @staticmethod
    def _norm_root(s: str) -> str:
        import re as _re
        s = (s or "").strip()
        if _re.fullmatch(r"[A-Za-z]:[\\/]*", s):
            return s[0].upper() + ":/"
        if _re.match(r"^[A-Za-z]:[\\/]", s):
            return s[0].upper() + ":/" + s[2:].strip("\\/").replace("\\", "/")
        if s in ("/", "\\"):
            return s
        return s.rstrip("\\/") if s else ""

    def _save(self):
        cfg = self.mw.cfg
        cfg["shared_root"] = self._norm_root(self.shared_edit.text())
        cfg["local_root"] = self.local_edit.text().strip() or ""
        cfg["refresh_minutes"] = int(self.refresh_spin.value())
        if hasattr(self, "chk_tray"):
            cfg["close_to_tray"] = bool(self.chk_tray.isChecked())
        if hasattr(self, "chk_claim_auto"):
            cfg["claim_auto_copy"] = bool(self.chk_claim_auto.isChecked())
        if hasattr(self, "chk_notify"):
            cfg["notify_sound"] = bool(self.chk_notify.isChecked())
        if hasattr(self, "chk_edge"):
            cfg["edge_hide"] = bool(self.chk_edge.isChecked())
        if hasattr(self, "hist_days_spin"):
            cfg["deliver_history_days"] = int(self.hist_days_spin.value())
        if hasattr(self, "retention_spin"):
            cfg["retention_days"] = int(self.retention_spin.value())
        if hasattr(self, "chk_hotkey"):
            if self.chk_hotkey.isChecked():
                seq = self.hotkey_edit.keySequence().toString(QKeySequence.SequenceFormat.PortableText).strip()
                if not seq:
                    Toast.warn(self, "缺少热键", "已勾选启用热键，请先在热键框里按下组合键（例如 Ctrl+Alt+H）。")
                    return
                if not parse_hotkey(seq):
                    Toast.warn(self, "热键无效",
                               f"无法识别热键「{seq}」。\n请使用 Ctrl / Alt / Shift 之一 + 一个普通按键（如 Ctrl+Alt+H）。")
                    return
                cfg["hotkey_toggle"] = seq
            else:
                cfg["hotkey_toggle"] = ""
        lang = str(self.lang_combo.currentData() or "zh")
        cfg["language"] = lang
        appcfg.save_config(cfg)
        Toast.info(self, "已保存", "本机设置已保存。")
        if lang != i18n.get_language():
            self.mw.apply_language(lang, save=False)
        self.mw.on_config_saved()

    # ---------------- 清除缓存（历史成片清理）

    def _reset_clean_btn(self):
        if hasattr(self, "btn_clean_cache"):
            self.btn_clean_cache.setEnabled(True)
            self.btn_clean_cache.setText("清除缓存（清理历史成片）")

    def _on_clean_fail(self, err):
        self._clean_worker = None
        self._reset_clean_btn()
        if hasattr(self, "clean_lbl"):
            self.clean_lbl.setText("统计/清理失败")
        Toast.warn(self, "清除缓存失败", str(err))

    def _preview_clean(self, owner, days, include_all, cb):
        self.btn_clean_cache.setEnabled(False)
        self.btn_clean_cache.setText("正在统计…")
        store = self.mw.store
        w = FnWorker(lambda prog, msg: store.clean_delivered(owner, days, include_all, dry_run=True))
        w.ok.connect(cb)
        w.fail.connect(self._on_clean_fail)
        self._clean_worker = w
        w.start()

    def _clean_cache_clicked(self):
        if self.role != "owner" or not hasattr(self, "btn_clean_cache"):
            return
        if self._clean_worker is not None and self._clean_worker.isRunning():
            return
        owner = self.name or self.mw.current.get("name") or ""
        if not owner:
            return
        days = int(self.retention_spin.value()) if hasattr(self, "retention_spin") else 15
        # 同步保存保留天数，让自动清理也按新周期执行
        try:
            self.mw.cfg["retention_days"] = days
            appcfg.save_config(self.mw.cfg)
        except Exception:
            pass
        if hasattr(self, "clean_lbl"):
            self.clean_lbl.setText("正在统计…")
        self._preview_clean(owner, days, False, lambda res, d=days: self._on_clean_preview(res, d))

    def _on_clean_preview(self, res, days):
        self._clean_worker = None
        self._reset_clean_btn()
        owner = self.name
        n = int((res or {}).get("deleted") or 0)
        by = int((res or {}).get("bytes") or 0)
        keep = int((res or {}).get("kept_locked") or 0)
        skip = int((res or {}).get("skipped_pending") or 0)
        if hasattr(self, "clean_lbl"):
            self.clean_lbl.setText(f"保留 {days} 天：可清理 {n} 个成片，释放约 {human_size(by)}")
        mb = QMessageBox(self)
        mb.setWindowTitle("清除缓存（清理历史成片）")
        mb.setIcon(QMessageBox.Icon.Information if n == 0 else QMessageBox.Icon.Warning)
        if days <= 0:
            head = "当前保留天数设为 0 天（不自动清理），按天数不会删除任何成片。"
        else:
            head = f"按保留 {days} 天统计：将删除 {n} 个已锁定的历史成片，释放约 {human_size(by)}。"
        lines = [
            head,
            f"号主：{owner}　只清理你名下『成片交付』目录内的成片视频",
            f"未到保留期的已锁定成片 {keep} 个保留；待确认 / 已退回的成片 {skip} 个永不自动删除",
        ]
        if n > 0:
            samples = [Path(x).name for x in ((res or {}).get("files") or [])[:5]]
            lines.append("示例：" + "、".join(samples) + ("…" if n > 5 else ""))
        lines.append("台账（_交付记录）、检测截图、领取记录、素材均不删除。")
        mb.setText("\n".join(lines))
        cb_all = QCheckBox("同时清理全部已锁定历史成片（不看天数，立即全部删除）")
        cb_all.setChecked(False)
        mb.setCheckBox(cb_all)
        b_ok = mb.addButton("确认删除", QMessageBox.ButtonRole.AcceptRole)
        b_no = mb.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        mb.setDefaultButton(b_no)
        mb.exec()
        if mb.clickedButton() is not b_ok:
            return
        if cb_all.isChecked():
            self._preview_clean(owner, days, True, lambda r, d=days: self._on_clean_all_preview(r, d))
            return
        if days <= 0:
            Toast.info(self, "清除缓存", "保留天数为 0 且未勾选『同时清理全部已锁定历史成片』，没有删除任何文件。")
            return
        self._run_clean(owner, days, False)

    def _on_clean_all_preview(self, res, days):
        self._clean_worker = None
        self._reset_clean_btn()
        n = int((res or {}).get("deleted") or 0)
        by = int((res or {}).get("bytes") or 0)
        if n <= 0:
            Toast.info(self, "清除缓存", "没有已锁定的历史成片可清理。")
            return
        ret = QMessageBox.question(
            self, "全部清理确认",
            f"将删除该号主名下【全部已锁定】的成片 {n} 个，释放约 {human_size(by)}。\n"
            "（不看保留天数；待确认 / 已退回的成片仍保留，台账/截图/素材不动）\n\n确认删除吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        self._run_clean(self.name, days, True)

    def _run_clean(self, owner, days, include_all):
        if self._clean_worker is not None and self._clean_worker.isRunning():
            return
        self.btn_clean_cache.setEnabled(False)
        self.btn_clean_cache.setText("正在清理…")
        store = self.mw.store
        w = FnWorker(lambda prog, msg: store.clean_delivered(owner, days, include_all))
        w.ok.connect(self._on_clean_done)
        w.fail.connect(self._on_clean_fail)
        self._clean_worker = w
        w.start()

    def _on_clean_done(self, res):
        self._clean_worker = None
        self._reset_clean_btn()
        n = int((res or {}).get("deleted") or 0)
        by = int((res or {}).get("bytes") or 0)
        errs = (res or {}).get("errors") or []
        msg = f"已清理 {n} 个历史成片，释放 {human_size(by)}。"
        if errs:
            msg += f"\n有 {len(errs)} 个文件删除失败（可能正被播放器/资源管理器占用）：\n" + "\n".join(errs[:5])
        if hasattr(self, "clean_lbl"):
            self.clean_lbl.setText(msg.replace("\n", " "))
        try:
            self.mw.statusBar().showMessage(f"[{self.name}] {msg.splitlines()[0]}", 8000)
        except Exception:
            pass
        try:
            tab = self.mw._find_tab("待确认")
            if tab is not None:
                tab.refresh()
        except Exception:
            pass
        QMessageBox.information(self, "清除缓存完成", msg)

    # ---------------- 已退回成片单独清理

    def _reset_clean_ret_btn(self):
        if hasattr(self, "btn_clean_returned"):
            self.btn_clean_returned.setEnabled(True)
            self.btn_clean_returned.setText("清理已退回成片")

    def _clean_returned_clicked(self):
        if self.role != "owner" or not hasattr(self, "btn_clean_returned"):
            return
        if self._clean_worker is not None and self._clean_worker.isRunning():
            return
        owner = self.name or self.mw.current.get("name") or ""
        if not owner:
            return
        if hasattr(self, "clean_ret_lbl"):
            self.clean_ret_lbl.setText("正在统计已退回成片…")
        self.btn_clean_returned.setEnabled(False)
        self.btn_clean_returned.setText("正在统计…")
        store = self.mw.store
        w = FnWorker(lambda prog, msg: store.clean_returned_videos(owner, dry_run=True))
        w.ok.connect(self._on_returned_preview)
        w.fail.connect(self._on_returned_fail)
        self._clean_worker = w
        w.start()

    def _on_returned_fail(self, err):
        self._clean_worker = None
        self._reset_clean_ret_btn()
        if hasattr(self, "clean_ret_lbl"):
            self.clean_ret_lbl.setText("统计失败")
        Toast.warn(self, "清理已退回成片失败", str(err))

    def _on_returned_preview(self, res):
        self._clean_worker = None
        self._reset_clean_ret_btn()
        res = res or {}
        n = int(res.get("deleted") or 0)
        by = int(res.get("bytes") or 0)
        owner = self.name
        if hasattr(self, "clean_ret_lbl"):
            self.clean_ret_lbl.setText(f"已退回成片：可清理 {n} 个，释放约 {human_size(by)}")
        if n <= 0:
            Toast.info(self, "清理已退回成片", "当前没有可清理的已退回成片文件。")
            return
        samples = [Path(x).name for x in (res.get("files") or [])[:5]]
        ret = QMessageBox.question(
            self, "清理已退回成片",
            f"将删除号主「{owner}」名下【已退回】订单的成片 {n} 个，释放约 {human_size(by)}。\n\n"
            "只删 成片交付 目录里的这些成片视频；台账（_交付记录）、检测截图、领取记录、素材不动；\n"
            "订单记录与『已退回』状态保留（只是原成片文件被删，剪辑师重交新版本不受影响）。\n"
            + ("示例：" + "、".join(samples) + ("…" if n > 5 else "") + "\n")
            + "\n确认删除吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ret != QMessageBox.StandardButton.Yes:
            return
        self._run_clean_returned(owner)

    def _run_clean_returned(self, owner):
        if self._clean_worker is not None and self._clean_worker.isRunning():
            return
        self.btn_clean_returned.setEnabled(False)
        self.btn_clean_returned.setText("正在清理…")
        store = self.mw.store
        w = FnWorker(lambda prog, msg: store.clean_returned_videos(owner, dry_run=False))
        w.ok.connect(self._on_returned_done)
        w.fail.connect(self._on_returned_fail)
        self._clean_worker = w
        w.start()

    def _on_returned_done(self, res):
        self._clean_worker = None
        self._reset_clean_ret_btn()
        res = res or {}
        n = int(res.get("deleted") or 0)
        by = int(res.get("bytes") or 0)
        errs = res.get("errors") or []
        msg = f"已清理 {n} 个已退回成片，释放 {human_size(by)}。"
        if errs:
            msg += f"\n有 {len(errs)} 个文件删除失败（可能正被播放器/资源管理器占用）：\n" + "\n".join(errs[:5])
        if hasattr(self, "clean_ret_lbl"):
            self.clean_ret_lbl.setText(msg.replace("\n", " "))
        try:
            self.mw.statusBar().showMessage(f"[{self.name}] {msg.splitlines()[0]}", 8000)
        except Exception:
            pass
        try:
            tab = self.mw._find_tab("待确认")
            if tab is not None:
                tab.refresh()
        except Exception:
            pass
        QMessageBox.information(self, "清理已退回成片完成", msg)

class LoginPage(QWidget):
    """未登录时的占位页：点击按钮打开登录框（管理员用密码，号主/剪辑师用身份名称）。"""

    def __init__(self, mw):
        super().__init__()
        self.mw = mw
        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card = QFrame()
        card.setObjectName("loginCard")
        card.setStyleSheet("QFrame#loginCard{background:#ffffff;border:1px solid #d8e4df;border-radius:18px;}")
        card.setMaximumWidth(560)
        card.setMinimumWidth(420)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(34, 30, 34, 30)
        lay.setSpacing(12)
        logo = QLabel()
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pm = brand_logo_pixmap(96)
        if not pm.isNull():
            logo.setPixmap(pm)
        lay.addWidget(logo)
        t = QLabel(APP_NAME)
        t.setStyleSheet("font-size:22px;font-weight:700;color:#123d33;")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t)
        s = QLabel(
            "管理员：选择『管理员』并输入管理员密码（管理账号、档位与计条规则、全局设置，不参与接单）\n"
            "号主：选择『号主』并填写管理员在管理中心为你创建的名称\n"
            "剪辑师：选择『剪辑师』并填写管理员为你创建的名称\n"
            "切换身份：右上角『切换身份』可随时换人登录"
        )
        s.setObjectName("muted")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s.setWordWrap(True)
        lay.addWidget(s)
        btn = QPushButton("登录")
        btn.setMinimumHeight(42)
        btn.setMinimumWidth(240)
        btn.clicked.connect(mw._on_switch_identity)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(btn)
        row.addStretch(1)
        lay.addLayout(row)
        outer.addWidget(card, 0, Qt.AlignmentFlag.AlignCenter)


def _norm_shared_input(s: str) -> str:
    import re as _re
    s = (s or "").strip()
    if _re.fullmatch(r"[A-Za-z]:[\\/]*", s):
        return s[0].upper() + ":/"
    if _re.match(r"^[A-Za-z]:[\\/]", s):
        return s[0].upper() + ":/" + s[2:].strip("\\/").replace("\\", "/")
    return s.rstrip("\\/") if s else ""


class FirstRunDialog(QDialog):
    """开源版首次运行向导：设置共享盘/数据根目录，并创建第一个管理员（无默认密码）。"""

    def __init__(self, parent=None, default_root=""):
        super().__init__(parent)
        self.result_data = None
        self.setWindowTitle(f"{APP_NAME} · 首次使用设置")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.setContentsMargins(22, 18, 22, 16)
        head = QLabel("首次使用")
        head.setStyleSheet("font-size:18px;font-weight:700;color:#123d33;")
        lay.addWidget(head)
        info = QLabel(
            "欢迎使用本系统。首次使用需要两步：\n"
            "1）选择「数据根目录」：可以是局域网共享盘根目录（多人共用），也可以是本机某个文件夹（单机使用）。\n"
            "2）创建第一个管理员账号：管理员只负责账号、档位、计条规则和全局设置，不参与接单/交付。\n"
            "管理员密码只保存加盐哈希，不保存明文；忘记密码可用 tools/reset_admin.py 重置。"
        )
        info.setWordWrap(True)
        info.setObjectName("muted")
        lay.addWidget(info)
        form = QFormLayout()
        form.setSpacing(8)
        self.root_edit = QLineEdit(default_root or "")
        self.root_edit.setPlaceholderText(r"例如 D:\剪辑团队数据 或 Z:\ 或 \\NAS\剪辑团队")
        b_browse = QPushButton("浏览…")
        b_browse.setObjectName("ghost")
        b_browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.root_edit, 1)
        row.addWidget(b_browse)
        form.addRow("数据根目录", row)
        self.name_edit = QLineEdit("admin")
        self.name_edit.setMaxLength(24)
        form.addRow("管理员名称", self.name_edit)
        self.pwd_edit = QLineEdit()
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd_edit.setPlaceholderText(f"至少 {security.MIN_PASSWORD_LEN} 位")
        form.addRow("管理员密码", self.pwd_edit)
        self.pwd2_edit = QLineEdit()
        self.pwd2_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("确认密码", self.pwd2_edit)
        lay.addLayout(form)
        self.err_lbl = QLabel("")
        self.err_lbl.setStyleSheet("color:#b91c1c;")
        self.err_lbl.setWordWrap(True)
        lay.addWidget(self.err_lbl)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("创建管理员并进入")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("退出")
        bb.accepted.connect(self._submit)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "选择数据根目录（共享盘根目录或本机文件夹）")
        if d:
            self.root_edit.setText(d)

    def _submit(self):
        root = _norm_shared_input(self.root_edit.text())
        name = self.name_edit.text().strip()
        pwd = self.pwd_edit.text()
        pwd2 = self.pwd2_edit.text()
        if not root:
            self.err_lbl.setText("请填写数据根目录。")
            return
        if not name:
            self.err_lbl.setText("请填写管理员名称。")
            return
        problem = security.password_problem(pwd, name)
        if problem:
            self.err_lbl.setText(problem + "。")
            return
        if pwd != pwd2:
            self.err_lbl.setText("两次输入的密码不一致。")
            return
        try:
            st = SharedStore(root)
            st.ensure_layout()
            st.create_admin(name, pwd)
        except Exception as e:
            self.err_lbl.setText(f"创建失败：{e}")
            return
        try:
            cfg = appcfg.load_config()
            cfg["shared_root"] = root
            appcfg.save_config(cfg)
        except Exception as e:
            self.err_lbl.setText(f"保存本机配置失败：{e}")
            return
        self.result_data = {"name": name, "root": root}
        self.accept()


class IdentityLoginDialog(QDialog):
    """登录：选身份（剪辑师/号主/管理员）+ 名称；管理员额外输入密码。"""

    def __init__(self, parent, store, role="", name=""):
        super().__init__(parent)
        self.store = store
        self.picked = None
        self.setWindowTitle(f"{APP_NAME} · 登录")
        self.setMinimumWidth(480)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.setContentsMargins(20, 16, 20, 16)

        head = QHBoxLayout()
        head.setSpacing(10)
        _logo = QLabel()
        _logo.setFixedSize(48, 48)
        _logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _pm = brand_logo_pixmap(46)
        if not _pm.isNull():
            _logo.setPixmap(_pm)
        head.addWidget(_logo)
        _hcol = QVBoxLayout()
        _hcol.setSpacing(1)
        _bt = QLabel(APP_NAME)
        _bt.setStyleSheet("font-size:17px;font-weight:700;color:#123d33;")
        _bs = QLabel("请选择身份并填写名称登录")
        _bs.setObjectName("muted")
        _hcol.addWidget(_bt)
        _hcol.addWidget(_bs)
        head.addLayout(_hcol)
        head.addStretch(1)
        lay.addLayout(head)

        tip = QLabel(
            "· 管理员：选择『管理员』并输入管理员密码登入管理中心（不参与接单）\n"
            "· 号主 / 剪辑师：填写管理员在管理中心为你创建的名称即可登录"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#334155;")
        lay.addWidget(tip)

        form = QFormLayout()
        form.setSpacing(8)
        self.role_combo = NoWheelComboBox()
        self.role_combo.addItem(i18n.tr("剪辑师"), "editor")
        self.role_combo.addItem(i18n.tr("号主"), "owner")
        self.role_combo.addItem(i18n.tr("管理员"), "admin")
        form.addRow("身份", self.role_combo)
        self.name_combo = NoWheelComboBox()
        self.name_combo.setEditable(True)
        self.name_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.name_combo.setMinimumWidth(280)
        form.addRow("身份名称", self.name_combo)
        self.pwd_edit = QLineEdit()
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd_edit.setPlaceholderText("管理员密码")
        self.pwd_row_label = QLabel("密码")
        form.addRow(self.pwd_row_label, self.pwd_edit)
        lay.addLayout(form)

        self.hint_lbl = QLabel("")
        self.hint_lbl.setObjectName("muted")
        self.hint_lbl.setWordWrap(True)
        lay.addWidget(self.hint_lbl)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("登录")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        bb.accepted.connect(self._try_accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        idx = self.role_combo.findData(role) if role in ("editor", "owner", "admin") else -1
        if idx < 0:
            # 有剪辑师默认剪辑师；否则有号主默认号主；否则管理员
            idx = 0 if self._names("editor") else (1 if self._names("owner") else 2)
        self.role_combo.setCurrentIndex(idx)
        self.role_combo.currentIndexChanged.connect(self._reload_names)
        self._reload_names()
        if name:
            self.name_combo.setEditText(name)
        self.name_combo.setFocus()

    def _names(self, role):
        try:
            if role == "editor":
                return self.store.editor_names()
            if role == "admin":
                return self.store.admin_names()
            return self.store.owner_names()
        except Exception:
            return []

    def _reload_names(self, *_):
        role = self.role_combo.currentData()
        names = self._names(role)
        cur = self.name_combo.currentText().strip()
        self.name_combo.blockSignals(True)
        self.name_combo.clear()
        for n in names:
            self.name_combo.addItem(n)
        if cur and cur in names:
            self.name_combo.setEditText(cur)
        self.name_combo.blockSignals(False)
        is_admin = role == "admin"
        try:
            self.pwd_edit.setVisible(is_admin)
            self.pwd_row_label.setVisible(is_admin)
        except Exception:
            pass
        if role == "editor":
            self.name_combo.setPlaceholderText("填写管理员为你创建的剪辑师名称")
            self.hint_lbl.setText(f"已创建的剪辑师：{'、'.join(names) if names else '（还没有，请管理员在管理中心添加）'}")
        elif role == "admin":
            self.name_combo.setPlaceholderText("管理员名称")
            self.hint_lbl.setText(f"管理员账号：{'、'.join(names) if names else '（还没有管理员，请先创建）'}")
        else:
            self.name_combo.setPlaceholderText("填写你的号主名称")
            self.hint_lbl.setText(f"当前号主：{'、'.join(names) if names else '（还没有，请管理员在管理中心添加）'}")

    def _try_accept(self):
        role = self.role_combo.currentData()
        name = self.name_combo.currentText().strip()
        label = i18n.tr({"editor": "剪辑师", "owner": "号主", "admin": "管理员"}.get(role, "身份"))
        names = self._names(role)
        if not name:
            QMessageBox.warning(self, "缺少身份名称", f"请填写{label}名称。")
            self.name_combo.setFocus()
            return
        if name not in names:
            QMessageBox.warning(
                self, "未找到该身份",
                f"未找到{label}「{name}」。\n\n"
                f"{label}名称需由管理员在『管理中心』里创建，请核对名称后再登录。\n"
                f"当前{label}名单：{'、'.join(names) if names else '（空）'}"
            )
            self.name_combo.setFocus()
            le = self.name_combo.lineEdit()
            if le is not None:
                le.selectAll()
            return
        if role == "admin":
            pwd = self.pwd_edit.text()
            if not pwd:
                QMessageBox.warning(self, "缺少密码", "请输入管理员密码。")
                self.pwd_edit.setFocus()
                return
            ok, msg = self.store.verify_admin(name, pwd)
            if not ok:
                QMessageBox.warning(self, "登录失败", msg or "管理员名称或密码不正确。")
                self.pwd_edit.clear()
                self.pwd_edit.setFocus()
                return
        self.picked = (role, name)
        self.accept()


# ======================================================================
# 主窗口
# ======================================================================

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.cfg = appcfg.load_config()
        try:
            if appcfg.migrate_detect_fps_20(self.cfg):
                appcfg.save_config(self.cfg)
        except Exception:
            pass
        self.setMinimumSize(900, 620)
        self._owners = []
        self._editors = []
        self._accounts_ready = False
        self._login_open = False
        self._auto_accounts = None
        self._really_quit = False
        self._tray_hinted = False
        self._tray_menu = None
        self.tray = None
        self._hotkey_filter = None
        self._hotkey_registered = None
        self._hotkey_ok = True
        self._hotkey_msg = ""
        self._lingering_workers = []
        # 标签页懒加载：非当前页先放占位控件，首次切到该页时才真正创建（加快启动、减少共享盘 I/O）
        self._tab_factories = {}
        self._building_tabs = False
        # 窗口：位置/大小记忆 + 贴边自动隐藏
        self._ready_geometry = False
        self._edge_enabled = bool(self.cfg.get("edge_hide", True))
        self._edge_side = ""
        self._edge_hidden = False
        self._edge_shown_pos = None
        self._edge_av = None
        self._edge_anim = None
        self._edge_timer = QTimer(self)
        self._edge_timer.setSingleShot(True)
        self._edge_timer.timeout.connect(self._edge_check)
        self._edge_show_timer = QTimer(self)
        self._edge_show_timer.setSingleShot(True)
        self._edge_show_timer.timeout.connect(self._edge_hide_now)
        self._edge_watch = QTimer(self)
        self._edge_watch.setInterval(150)
        self._edge_watch.timeout.connect(self._edge_watch_tick)
        self._geom_timer = QTimer(self)
        self._geom_timer.setSingleShot(True)
        self._geom_timer.timeout.connect(self._save_geometry)
        # P1：共享盘目录变更监听（事件驱动即时刷新；监听不可用时自动退回原有轮询）
        self._dir_watchers = []
        self._watch_orders_timer = QTimer(self)
        self._watch_orders_timer.setSingleShot(True)
        self._watch_orders_timer.setInterval(350)
        self._watch_orders_timer.timeout.connect(self._on_orders_watch_timer)
        self._watch_claims_timer = QTimer(self)
        self._watch_claims_timer.setSingleShot(True)
        self._watch_claims_timer.setInterval(800)
        self._watch_claims_timer.timeout.connect(self._on_claims_watch_timer)
        # 号主端：新成片提醒（后台轮询待确认单）
        self._notify_timer = QTimer(self)
        self._notify_timer.setInterval(10000)
        self._notify_timer.timeout.connect(self._notify_poll)
        self._notify_worker = None
        self._notify_seen = set()
        self._notify_baseline_ready = False
        self._notify_gen = 0
        self._notify_checking = False
        self._notify_owner_sig = None   # 上次轮询到的本号主订单快照（仅自身订单有变化才刷新待确认页）
        # 剪辑师端：成片被退回提醒（后台轮询自己名下 returned 单；提示音 + 托盘气泡 + 任务栏闪烁 + 弹窗）
        self._ret_timer = QTimer(self)
        self._ret_timer.setInterval(10000)
        self._ret_timer.timeout.connect(self._ret_poll)
        self._ret_worker = None
        self._ret_seen = set()
        self._ret_baseline_ready = False
        self._ret_gen = 0
        self._ret_checking = False
        self._ret_pending_oid = ""
        self._ret_popup_open = False
        # 号主端：历史成片自动清理（延迟首跑 + 每 12 小时；按 retention_days 保留天数）
        self._clean_delay_timer = QTimer(self)
        self._clean_delay_timer.setSingleShot(True)
        self._clean_delay_timer.timeout.connect(self._clean_poll)
        self._clean_timer = QTimer(self)
        self._clean_timer.setInterval(12 * 3600 * 1000)
        self._clean_timer.timeout.connect(self._clean_poll)
        self._clean_worker = None
        self._clean_checking = False
        self._clean_gen = 0
        # 开源版：无共享盘热更新、无企业协作推送模块
        self._tab_dot = None
        self._btn_dot = None
        self._pending_badge_on = False   # 有新的没查看的待确认成片：待确认标签右上角红点
        self._pending_dot = None
        self._tray_msg_kind = ""     # 当前托盘气泡类型：pending / return / clean
        self._admin_name = ""
        self.current = {"role": "", "name": ""}
        self.store = SharedStore(self.cfg.get("shared_root") or str(appcfg.data_dir() / "_未设置"))
        # 共享盘目录隐藏属性（网络盘调用）延后到窗口显示后再做，避免拖慢启动首屏
        QTimer.singleShot(900 + random.randint(0, 3000), self._deferred_hide_system_dirs)
        self._auto_accounts = None
        # 载入共享盘全局设置（档位 / 计条规则 / 称谓 / 统计口径 / 备份与检测开关）
        self._load_global_settings()
        self._build()
        try:
            if bool(self.cfg.get("always_on_top", False)):
                self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        except Exception:
            pass
        try:
            self.setWindowIcon(self._make_app_icon())
        except Exception:
            pass
        # 开源版：无共享盘热更新 / 无自动升级，启动只做数据迁移与后台清理
        QTimer.singleShot(2600 + random.randint(0, 8000), self._migrate_legacy_groups)
        self._init_geometry()
        self._ready_geometry = True
        self._setup_tray()
        QTimer.singleShot(3000 + random.randint(0, 2000), self._deferred_start_dir_watchers)
        QTimer.singleShot(1600, self._rebrand_shortcuts)
        self._install_hotkey()
        self.rebuild_users(prompt=True)

    def _deferred_hide_system_dirs(self):
        try:
            self.store.hide_system_dirs()  # 共享盘 _系统/_领取记录/_交付记录 设为隐藏目录
        except Exception:
            pass

    # ---------- 启动迁移：拆分旧版被合并到一起的相似群名（示例：11.25 旧客户群A… / 12.11 旧客户群B…）

    def _migrate_legacy_groups(self):
        if getattr(self, "_migrate_worker_running", False):
            return
        store = self.store
        try:
            if store.migration_done("legacy_groups_v1"):
                return
        except Exception:
            pass
        self._migrate_worker_running = True

        def job(progress, msg):
            res = store.split_legacy_groups()
            try:
                # v1.8.0：同时把带复制后缀（(2) / （2） / - 副本）的重复客群并回原群
                mg = store.merge_duplicate_groups()
                res = dict(res or {})
                res["dupMerged"] = mg.get("merged") or []
                res["dupMovedOrders"] = mg.get("movedOrders", 0)
                res["dupMovedClaims"] = mg.get("movedClaims", 0)
            except Exception:
                pass
            return res

        w = FnWorker(job)
        w.ok.connect(self._on_migrate_legacy_groups_done)
        w.fail.connect(self._on_migrate_legacy_groups_fail)
        w.finished.connect(lambda w=w: setattr(self, "_migrate_worker_running", False))
        w.start()

    def _on_migrate_legacy_groups_fail(self, err):
        try:
            self._migrate_worker_running = False
        except Exception:
            pass

    def _on_migrate_legacy_groups_done(self, res):
        try:
            self._migrate_worker_running = False
            try:
                self.store.mark_migration_done("legacy_groups_v1")
            except Exception:
                pass
        except Exception:
            pass
        res = res or {}
        split = res.get("split") or []
        dup = res.get("dupMerged") or []
        if not split and not dup:
            return
        try:
            library.invalidate_group_scan()
        except Exception:
            pass
        msgs = []
        if split:
            msgs.append(f"已自动拆分历史混在一起的客户群 {len(split)} 组（订单 {res.get('movedOrders', 0)} 张、"
                        f"领取记录 {res.get('movedClaims', 0)} 条）")
        if dup:
            msgs.append(f"已自动合并带复制后缀的重复客群 {len(dup)} 组（订单 {res.get('dupMovedOrders', 0)} 张）")
        try:
            self.statusBar().showMessage("；".join(msgs), 12000)
        except Exception:
            pass
        # 数据变了：清客群扫描缓存，页面下次显示时自然刷新
        try:
            library.invalidate_group_scan()
        except Exception:
            pass

    def _build(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(18, 12, 18, 8)
        lay.setSpacing(8)

        topbar = QFrame()
        topbar.setObjectName("topBar")
        topbar.setFixedHeight(64)
        bar = QHBoxLayout(topbar)
        bar.setContentsMargins(16, 8, 14, 8)
        bar.setSpacing(10)
        self.logo_lbl = QLabel()
        self.logo_lbl.setObjectName("brandLogo")
        self.logo_lbl.setFixedSize(42, 42)
        self.logo_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _pm = brand_logo_pixmap(40)
        if not _pm.isNull():
            self.logo_lbl.setPixmap(_pm)
        bar.addWidget(self.logo_lbl)
        brand_col = QVBoxLayout()
        brand_col.setContentsMargins(0, 0, 0, 0)
        brand_col.setSpacing(1)
        title = QLabel(APP_NAME)
        title.setObjectName("appTitle")
        sub = QLabel(APP_TAGLINE)
        sub.setObjectName("appSub")
        brand_col.addWidget(title)
        brand_col.addWidget(sub)
        bar.addLayout(brand_col)
        bar.addStretch(1)
        ul = QLabel("当前身份")
        ul.setObjectName("idLabel")
        bar.addWidget(ul)
        self.who_lbl = QLabel("未登录")
        self.who_lbl.setObjectName("whoPill")
        bar.addWidget(self.who_lbl)
        bar.addSpacing(4)
        self.btn_switch = QPushButton("切换身份")
        self.btn_switch.setObjectName("ghost")
        self.btn_switch.setToolTip("重新选择身份并填写名称登录（可切换号主 / 剪辑师）")
        self.btn_switch.clicked.connect(self._on_switch_identity)
        self.btn_switch.setVisible(False)
        bar.addWidget(self.btn_switch)
        self.btn_bug = QPushButton("Bug反馈")
        self.btn_bug.setObjectName("ghost")
        self.btn_bug.setToolTip("遇到问题点这里反馈：填写问题说明（可附带当前界面截图），自动记录到共享盘 _系统\\bug反馈\\")
        self.btn_bug.clicked.connect(self._open_bug_report)
        bar.addWidget(self.btn_bug)
        self.btn_top = QPushButton("📌 置顶")
        self.btn_top.setObjectName("ghost")
        self.btn_top.setCheckable(True)
        self.btn_top.setToolTip("窗口置顶：勾选后本窗口始终显示在其他窗口最前面（再次点击取消）")
        self.btn_top.setChecked(bool(self.cfg.get("always_on_top", False)))
        self.btn_top.setText("📌 已置顶" if self.btn_top.isChecked() else "📌 置顶")
        self.btn_top.toggled.connect(self._apply_topmost)
        bar.addWidget(self.btn_top)
        self.btn_edge_pin = QPushButton("取消贴边")
        self.btn_edge_pin.setObjectName("ghost")
        self.btn_edge_pin.setToolTip("窗口当前吸附在屏幕边缘，点此取消贴边隐藏并往内挪一点")
        self.btn_edge_pin.clicked.connect(lambda: self._cancel_edge(True))
        self.btn_edge_pin.setVisible(False)
        bar.addWidget(self.btn_edge_pin)
        lay.addWidget(topbar)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.currentChanged.connect(lambda *_: self._on_tabs_changed())
        lay.addWidget(self.tabs, 1)
        self.statusBar().showMessage("就绪")

    def _rebrand_shortcuts(self):
        """旧版快捷方式改名：桌面/开始菜单里指向本程序但名称还是旧名的 .lnk 改成剪辑团队交付系统。"""
        if not getattr(sys, "frozen", False):
            return
        try:
            import pythoncom
            from win32com.client import Dispatch
            pythoncom.CoInitialize()
        except Exception:
            return
        sh = None
        sc = None
        nsc = None
        try:
            exe_l = str(Path(sys.executable).resolve()).lower()
            sh = Dispatch("WScript.Shell")
            bases = []
            for key in ("Desktop", "Programs"):
                try:
                    d = sh.SpecialFolders(key)
                    if d:
                        bases.append(Path(d))
                except Exception:
                    pass
            for base in bases:
                if not base.is_dir():
                    continue
                try:
                    lnks = list(base.rglob("*.lnk"))
                except Exception:
                    continue
                for lnk in lnks:
                    sc = None
                    nsc = None
                    try:
                        if lnk.stem == APP_NAME:
                            continue
                        sc = sh.CreateShortcut(str(lnk))
                        tgt = str(sc.TargetPath or "")
                        if not tgt or str(Path(tgt).resolve()).lower() != exe_l:
                            continue
                        dst = lnk.with_name(APP_NAME + ".lnk")
                        nsc = sh.CreateShortcut(str(dst))
                        nsc.TargetPath = sc.TargetPath
                        nsc.WorkingDirectory = sc.WorkingDirectory or str(Path(sys.executable).parent)
                        nsc.IconLocation = sc.IconLocation or (str(sys.executable) + ",0")
                        nsc.Description = APP_NAME
                        nsc.Save()
                        try:
                            if str(dst).lower() != str(lnk).lower():
                                lnk.unlink()
                        except Exception:
                            pass
                    except Exception:
                        continue
                    finally:
                        # 每轮先放掉 COM 对象引用，避免撤销公寓后再 Release 引发访问违例
                        sc = None
                        nsc = None
        except Exception:
            pass
        finally:
            sh = None
            sc = None
            nsc = None
            try:
                import pythoncom
                pythoncom.CoUninitialize()
            except Exception:
                pass

    def _apply_topmost(self, checked):
        """顶栏图钉：切换窗口置顶（WindowStaysOnTopHint）并记住选择。"""
        checked = bool(checked)
        self.cfg["always_on_top"] = checked
        try:
            appcfg.save_config(self.cfg)
        except Exception:
            pass
        b = getattr(self, "btn_top", None)
        if b is not None:
            try:
                b.setText("📌 已置顶" if checked else "📌 置顶")
                b.setToolTip("窗口已置顶：始终显示在其他窗口最前面（点击取消置顶）" if checked else
                             "窗口置顶：勾选后本窗口始终显示在其他窗口最前面（再次点击取消）")
            except Exception:
                pass
        try:
            was_visible = self.isVisible()
            was_max = self.isMaximized()
            geo = self.geometry()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
            if was_visible:
                self.show()
                if was_max:
                    self.showMaximized()
                else:
                    self.setGeometry(geo)
                if checked:
                    self.raise_()
                try:
                    self._update_edge_pin()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            self.statusBar().showMessage("窗口已置顶（始终显示在最前面）" if checked else "已取消窗口置顶", 3500)
        except Exception:
            pass

    # ---------- 窗口：位置/大小记忆 + 贴边自动隐藏

    def _init_geometry(self):
        geo = self.cfg.get("window_geometry") or {}
        scr = QGuiApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else QRect(0, 0, 1920, 1040)
        w = min(1320, max(900, avail.width() - 60))
        h = min(860, max(620, avail.height() - 80))
        rect = QRect(avail.x() + max(0, (avail.width() - w) // 2),
                     avail.y() + max(0, (avail.height() - h) // 2), w, h)
        picked = self._pick_saved_geometry(geo)
        if picked is not None:
            rect = picked
        self.setGeometry(rect)
        if geo.get("maximized"):
            self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)

    @staticmethod
    def _pick_saved_geometry(geo):
        try:
            rx, ry, rw, rh = int(geo.get("x")), int(geo.get("y")), int(geo.get("w")), int(geo.get("h"))
        except Exception:
            return None
        if rw < 900 or rh < 620:
            return None
        cand = QRect(rx, ry, rw, rh)
        for sc in QGuiApplication.screens():
            inter = sc.availableGeometry().intersected(cand)
            if inter.width() >= 300 and inter.height() >= 200:
                return cand
        return None

    def _save_geometry(self):
        if not getattr(self, "_ready_geometry", False):
            return
        if self._edge_side or self._edge_hidden or self.isMinimized():
            return
        try:
            g = self.normalGeometry() if self.isMaximized() else self.geometry()
            if g.width() < 900 or g.height() < 620:
                return
            self.cfg["window_geometry"] = {
                "x": int(g.x()), "y": int(g.y()), "w": int(g.width()), "h": int(g.height()),
                "maximized": bool(self.isMaximized()),
            }
            appcfg.save_config(self.cfg)
        except Exception:
            pass

    def _on_geom_changed(self):
        if not getattr(self, "_ready_geometry", False):
            return
        if self._edge_anim is not None and self._edge_anim.state() == QPropertyAnimation.State.Running:
            return
        if self._edge_timer is not None and self._edge_enabled:
            self._edge_timer.start(400)
        if self._geom_timer is not None and self.isVisible():
            self._geom_timer.start(700)

    def moveEvent(self, event):
        super().moveEvent(event)
        self._on_geom_changed()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._on_geom_changed()
        self._place_tab_dot()
        self._place_pending_dot()

    def changeEvent(self, event):
        super().changeEvent(event)
        try:
            if event.type() == QEvent.Type.WindowStateChange:
                if self.isMaximized() or self.isMinimized() or self.isFullScreen():
                    self._clear_edge_side()
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, "_ready_geometry", False) and self._edge_enabled:
            self._edge_timer.start(450)

    def hideEvent(self, event):
        super().hideEvent(event)
        try:
            if self._edge_show_timer is not None:
                self._edge_show_timer.stop()
            self._save_geometry()
        except Exception:
            pass

    def _modal_or_busy(self):
        try:
            if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
                return True
            if QApplication.activeModalWidget() is not None:
                return True
            if QApplication.activePopupWidget() is not None:
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _edge_side_for_frame(g, av):
        """按窗口外框与屏幕可用区域判断吸附边：left / right / bottom / 空。"""
        if abs(g.left() - av.left()) <= EDGE_TRIGGER:
            return "left"
        if abs(g.right() - av.right()) <= EDGE_TRIGGER:
            return "right"
        if abs(g.bottom() - av.bottom()) <= EDGE_TRIGGER:
            return "bottom"
        return ""

    @staticmethod
    def _edge_hide_delta(side, g, av):
        """贴边隐藏时窗口需要移动的 (dx, dy)：把窗口整体滑出屏幕，只在屏幕内留 EDGE_PEEK 像素细条。

        left  ：窗口右边缘滑到 屏幕左边界 + EDGE_PEEK（窗口主体在屏幕左侧外）
        right ：窗口左边缘滑到 屏幕右边界 - EDGE_PEEK（窗口主体在屏幕右侧外）
        bottom：窗口上边缘滑到 屏幕底边界 - EDGE_PEEK（窗口主体在屏幕下方，只露顶部细条）
        """
        if side == "left":
            return (av.left() + EDGE_PEEK) - g.right(), 0
        if side == "right":
            return (av.right() - EDGE_PEEK) - g.left(), 0
        if side == "bottom":
            return 0, (av.bottom() - EDGE_PEEK) - g.top()
        return 0, 0

    def _edge_hover_strip(self, g, av):
        """窗口隐藏后留在屏幕内的细条（朝屏幕内放宽几像素，鼠标更好碰到以便滑出）。"""
        pad = 8
        if self._edge_side == "left":
            return QRect(av.left(), g.top(), EDGE_PEEK + pad, g.height())
        if self._edge_side == "right":
            return QRect(av.right() - EDGE_PEEK - pad + 1, g.top(), EDGE_PEEK + pad, g.height())
        if self._edge_side == "bottom":
            return QRect(g.left(), av.bottom() - EDGE_PEEK - pad + 1, g.width(), EDGE_PEEK + pad)
        return QRect()

    def _edge_check(self):
        """窗口拖动/缩放停稳 0.4s 后：判断是否贴住屏幕左/右/底边。"""
        if not self._edge_enabled or not self.isVisible():
            self._clear_edge_side()
            return
        if self.isMaximized() or self.isMinimized() or self.isFullScreen():
            self._clear_edge_side()
            return
        if self._edge_hidden:
            return
        if self._edge_anim is not None and self._edge_anim.state() == QPropertyAnimation.State.Running:
            return
        if self._modal_or_busy():
            self._edge_timer.start(300)
            return
        scr = self.screen() or QGuiApplication.primaryScreen()
        if scr is None:
            return
        av = scr.availableGeometry()
        g = self.frameGeometry()
        side = self._edge_side_for_frame(g, av)
        if side:
            self._edge_side = side
            self._edge_av = QRect(av)
            self._update_edge_pin()
            if not self._edge_watch.isActive():
                self._edge_watch.start()
                self._edge_watch_tick()
        else:
            self._clear_edge_side()

    def _clear_edge_side(self):
        if self._edge_hidden:
            self._edge_reveal(animate=False)
        self._edge_side = ""
        self._edge_av = None
        try:
            if self._edge_watch is not None:
                self._edge_watch.stop()
            if self._edge_show_timer is not None:
                self._edge_show_timer.stop()
        except Exception:
            pass
        self._update_edge_pin()

    def _edge_watch_tick(self):
        if not self._edge_enabled or not self._edge_side or not self.isVisible():
            return
        if self.isMaximized() or self.isMinimized() or self.isFullScreen():
            return
        if self._edge_anim is not None and self._edge_anim.state() == QPropertyAnimation.State.Running:
            return
        try:
            inside = self.frameGeometry().contains(QCursor.pos())
        except Exception:
            inside = False
        if self._edge_hidden:
            if inside:
                self._edge_reveal()
                return
            # 隐藏后只有 EDGE_PEEK 细条露在屏幕里：鼠标移到屏幕边缘细条附近就滑出
            try:
                av = self._edge_av
                if av is None:
                    scr = self.screen() or QGuiApplication.primaryScreen()
                    av = scr.availableGeometry() if scr is not None else None
                if av is not None and self._edge_hover_strip(self.frameGeometry(), av).contains(QCursor.pos()):
                    self._edge_reveal()
            except Exception:
                pass
            return
        if inside:
            if self._edge_show_timer.isActive():
                self._edge_show_timer.stop()
            return
        if self._modal_or_busy():
            return
        if not self._edge_show_timer.isActive():
            self._edge_show_timer.start(650)

    def _edge_hide_now(self):
        if not self._edge_enabled or not self._edge_side or self._edge_hidden:
            return
        if not self.isVisible() or self.isMaximized() or self.isMinimized() or self.isFullScreen():
            return
        if self._modal_or_busy():
            return
        try:
            if self.frameGeometry().contains(QCursor.pos()):
                return
        except Exception:
            pass
        # 优先用吸附时记录的那块屏幕可用区域（窗口滑出屏幕后 self.screen() 在多屏下可能变化）
        av = self._edge_av
        if av is None:
            scr = self.screen() or QGuiApplication.primaryScreen()
            if scr is None:
                return
            av = scr.availableGeometry()
        g = self.frameGeometry()
        dx, dy = self._edge_hide_delta(self._edge_side, g, av)
        if dx == 0 and dy == 0:
            return
        self._edge_hidden = True
        self._edge_shown_pos = self.pos()
        self._slide_to(self.pos() + QPoint(dx, dy))
        self._update_edge_pin()

    def _slide_to(self, target, ms=170):
        if self._edge_anim is None:
            self._edge_anim = QPropertyAnimation(self, b"pos", self)
            self._edge_anim.setDuration(ms)
            self._edge_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        try:
            self._edge_anim.stop()
            self._edge_anim.setDuration(ms)
            self._edge_anim.setStartValue(self.pos())
            self._edge_anim.setEndValue(target)
            self._edge_anim.start()
        except Exception:
            self.move(target)

    def _edge_reveal(self, animate=True):
        if not self._edge_hidden:
            return
        self._edge_hidden = False
        try:
            if self._edge_show_timer is not None:
                self._edge_show_timer.stop()
        except Exception:
            pass
        target = self._edge_shown_pos
        if target is None:
            self._update_edge_pin()
            return
        if animate and self.isVisible() and self._edge_anim is not None:
            self._slide_to(target)
        else:
            try:
                if self._edge_anim is not None:
                    self._edge_anim.stop()
            except Exception:
                pass
            self.move(target)
            self._edge_shown_pos = None
        self._update_edge_pin()

    def _cancel_edge(self, manual=False):
        """取消当前贴边（手动点时把窗口往屏幕内挪 28px，之后拖回边缘仍可再次贴边）。"""
        try:
            if self._edge_show_timer is not None:
                self._edge_show_timer.stop()
        except Exception:
            pass
        side = self._edge_side
        if self._edge_hidden:
            self._edge_reveal(animate=False)
        if manual and side:
            dx = dy = 0
            if side == "left":
                dx = 28
            elif side == "right":
                dx = -28
            elif side == "bottom":
                dy = -28
            try:
                self.move(self.pos() + QPoint(dx, dy))
            except Exception:
                pass
        self._edge_side = ""
        try:
            if self._edge_watch is not None:
                self._edge_watch.stop()
        except Exception:
            pass
        self._update_edge_pin()
        if manual:
            self._geom_timer.start(100)
            self.statusBar().showMessage("已取消贴边；把窗口再次拖到屏幕左 / 右 / 底边停稳后会自动重新贴边", 4000)

    def _update_edge_pin(self):
        b = getattr(self, "btn_edge_pin", None)
        if b is None:
            return
        try:
            b.setVisible(bool(self._edge_enabled and self._edge_side and not self._edge_hidden))
        except Exception:
            pass

    def _apply_edge_setting(self):
        self._edge_enabled = bool(self.cfg.get("edge_hide", True))
        if not self._edge_enabled:
            try:
                if self._edge_timer is not None:
                    self._edge_timer.stop()
            except Exception:
                pass
            self._clear_edge_side()
        else:
            self._update_edge_pin()
            if self.isVisible():
                self._edge_timer.start(300)

    # ---------- 号主端：新成片提醒（提示音 + 托盘气泡 + 任务栏闪烁）

    def _start_notify(self):
        self._notify_gen += 1
        self._notify_seen = set()
        self._notify_baseline_ready = False
        self._notify_checking = False
        self._notify_owner_sig = None
        try:
            self._notify_timer.stop()
        except Exception:
            pass
        if self.current.get("role") != "owner":
            return
        self._notify_timer.start()
        QTimer.singleShot(1500 + random.randint(0, 1500), self._notify_poll)

    def _stop_notify(self):
        self._notify_gen += 1
        self._notify_baseline_ready = False
        self._notify_checking = False
        try:
            self._notify_timer.stop()
        except Exception:
            pass

    def _owner_pending_keys(self, orders, owner):
        keys = {}
        for o in orders or []:
            try:
                if o.get("status") == "pending" and o.get("owner") == owner:
                    keys[(str(o.get("orderId") or ""), str(o.get("version") or ""),
                          str(o.get("submittedAt") or ""))] = o
            except Exception:
                continue
        return keys

    # ---------- P1：共享盘目录变更监听（ReadDirectoryChangesW / SMB CHANGE_NOTIFY）

    def _stop_dir_watchers(self):
        for tm in (getattr(self, "_watch_orders_timer", None),
                   getattr(self, "_watch_update_timer", None),
                   getattr(self, "_watch_claims_timer", None)):
            try:
                if tm is not None:
                    tm.stop()
            except Exception:
                pass
        for w in list(getattr(self, "_dir_watchers", []) or []):
            try:
                w.stop()
            except Exception:
                pass
        self._dir_watchers = []

    def _start_dir_watchers(self):
        """启动三个共享盘目录监听（只读加速层）；失败/共享盘不支持时不影响轮询兜底。"""
        self._stop_dir_watchers()
        shared = str(self.cfg.get("shared_root") or "").strip()
        if not shared:
            return
        root = Path(shared)
        specs = [
            (str(root / "_交付记录"), True, _orders_watch_filter, self._on_orders_watch_changed),
            (str(root / "_领取记录"), False, _claims_watch_filter, self._on_claims_watch_changed),
        ]
        for path_s, rec, flt, slot in specs:
            try:
                w = DirChangeWatcher(path_s, recursive=rec, filter_fn=flt)
                w.changed.connect(slot)
                w.start()
                self._dir_watchers.append(w)
            except Exception:
                continue

    def _deferred_start_dir_watchers(self):
        """延后启动共享盘目录监听（若期间保存过设置已启动过，则不重复）。"""
        try:
            if getattr(self, "_dir_watchers", None):
                return
            self._start_dir_watchers()
        except Exception:
            pass

    def _add_lazy_tab(self, title, factory):
        """添加一个懒加载标签：先放空占位控件，首次切到该页时再调用 factory() 创建真正的页面。"""
        ph = QWidget(self.tabs)
        ph.setProperty("_lazy_placeholder", True)
        idx = self.tabs.addTab(ph, title)
        self._tab_factories[title] = factory
        try:
            ph._lazy_factory = factory
        except Exception:
            pass
        return idx

    def _ensure_tab(self, title=None, index=None):
        """确保指定标签页已真正创建（占位控件 → 真实页面，原位替换），返回真实页面。"""
        if index is None:
            if not title:
                return None
            index = -1
            for i in range(self.tabs.count()):
                if self.tabs.tabText(i) == title:
                    index = i
                    break
            if index < 0:
                return None
        if index < 0 or index >= self.tabs.count():
            return None
        w = self.tabs.widget(index)
        try:
            if w is not None and not bool(w.property("_lazy_placeholder")):
                return w
        except RuntimeError:
            return None
        title = self.tabs.tabText(index)
        factory = getattr(w, "_lazy_factory", None)
        if factory is None:
            try:
                factory = (self._tab_factories or {}).get(title)
            except Exception:
                factory = None
        if factory is None:
            return w
        try:
            self._tab_factories.pop(title, None)
        except Exception:
            pass
        try:
            real = factory()
            try:
                qt_i18n.translate_tree(real)
            except Exception:
                pass
        except Exception as e:
            try:
                self._tab_factories[title] = factory
            except Exception:
                pass
            try:
                import crashlog as _cl
                _cl.log_error(appcfg.data_dir(), f"tab.create_failed {title}", repr(e))
            except Exception:
                pass
            return w
        was_current = (self.tabs.currentIndex() == index)
        blk = self.tabs.blockSignals(True)
        try:
            self.tabs.removeTab(index)
            self.tabs.insertTab(index, real, title)
        finally:
            self.tabs.blockSignals(blk)
        try:
            if w is not None:
                w.deleteLater()
        except Exception:
            pass
        if was_current:
            try:
                self.tabs.setCurrentIndex(index)
            except Exception:
                pass
        try:
            self._place_tab_dot()
            self._place_pending_dot()
        except Exception:
            pass
        return real

    def _owner_confirm_sig(self, orders, owner):
        """当前号主订单里会影响待确认页展示的字段快照（其他号主的订单变化不算）。"""
        rows = []
        for o in orders or []:
            try:
                if o.get("owner") != owner:
                    continue
                rv = o.get("review") or {}
                rows.append((
                    str(o.get("orderId") or ""), o.get("status"), o.get("version"),
                    o.get("submittedAt"), o.get("lockedAt"), o.get("returnedAt"),
                    o.get("editor"), o.get("source"), o.get("groupKey"), order_group_name(o),
                    o.get("tier"), o.get("count"), o.get("durationSec"),
                    rv.get("status"), rv.get("checkedAt"), len(rv.get("hits") or ()),
                    o.get("returnReason"), o.get("returnedKind"),
                ))
            except Exception:
                continue
        rows.sort(key=lambda x: x[0])
        return tuple(rows)

    def _refresh_confirm_if_visible(self, auto=True):
        """待确认页正可见时才刷新（避免后台页无谓读盘/重排）。"""
        try:
            tab = self._find_tab("待确认", ensure=False)
            if tab is not None and self.isVisible() and self.tabs.currentWidget() is tab:
                try:
                    tab.refresh(auto=bool(auto))
                except TypeError:
                    tab.refresh()
        except Exception:
            pass

    def _auto_confirm_on_new(self, new_orders):
        """通知轮询识别到新单：若号主开启了『新单自动确认』，交给待确认页后台自动确认（不限当前页）。"""
        try:
            if self.current.get("role") != "owner":
                return
            owner = self.current.get("name") or ""
            ac = self.cfg.get("auto_confirm")
            ent = ac.get(owner) if isinstance(ac, dict) else None
            if not isinstance(ent, dict) or not ent.get("on"):
                return
            pend = [o for o in (new_orders or []) if isinstance(o, dict)
                    and o.get("status") == "pending" and o.get("owner") == owner]
            if not pend:
                return
            tab = self._find_tab("待确认", ensure=True)
            if tab is not None and hasattr(tab, "process_new_orders"):
                tab.process_new_orders(pend)
        except Exception:
            pass

    def _poke_watch_timer(self, timer):
        try:
            if timer is not None:
                timer.start()
        except Exception:
            pass

    @Slot(str)
    def _on_orders_watch_changed(self, rel):
        self._poke_watch_timer(self._watch_orders_timer)

    @Slot(str)
    def _on_claims_watch_changed(self, rel):
        self._poke_watch_timer(self._watch_claims_timer)

    def _on_orders_watch_timer(self):
        """_交付记录 有真实订单变化：立即触发对应角色的提醒轮询（不等 10 秒），待确认页可见时增量刷新。"""
        try:
            role = self.current.get("role")
            if role == "owner":
                if self._notify_timer.isActive() and not self._notify_checking:
                    self._notify_poll()
                else:
                    self._refresh_confirm_if_visible()
            elif role == "editor":
                if self._ret_timer.isActive() and not self._ret_checking:
                    self._ret_poll()
        except Exception:
            pass

    def _on_claims_watch_timer(self):
        """_领取记录 有变化：让交付页客户群缓存失效即可（不做重扫描，下次进入页面重新识别）。"""
        try:
            self._invalidate_deliver_cache()
        except Exception:
            pass

    def _order_feed(self):
        """当前共享盘的订单增量缓存（OrderFeed）：角色/身份切换共用，store 变了自动重建。"""
        store = self.store
        feed = getattr(self, "_order_feed_obj", None)
        if feed is None or getattr(feed, "store", None) is not store:
            feed = OrderFeed(store)
            self._order_feed_obj = feed
        return feed

    def _notify_poll(self):
        if self.current.get("role") != "owner":
            return
        if not self._notify_timer.isActive():
            return
        if self._notify_checking:
            return
        feed = self._order_feed()
        owner = self.current.get("name") or ""
        gen = self._notify_gen
        self._notify_checking = True

        def job(progress, msg):
            # P0：轻量增量轮询（只列订单目录并比较目录 mtime，只重读变化的单；定期全量对账兜底）
            return {"orders": feed.refresh(), "owner": owner}

        w = FnWorker(job)
        w.ok.connect(lambda payload, g=gen: self._on_notify_orders(g, payload))
        w.fail.connect(lambda err, g=gen: self._on_notify_fail(g, err))
        w.finished.connect(lambda w=w: self._on_notify_worker_finished(w))
        self._notify_worker = w
        w.start()

    def _on_notify_worker_finished(self, w):
        if self._notify_worker is w:
            self._notify_worker = None

    def _on_notify_fail(self, gen, err):
        if gen == self._notify_gen:
            self._notify_checking = False

    def _on_notify_orders(self, gen, payload):
        if gen != self._notify_gen or self.current.get("role") != "owner":
            return
        self._notify_checking = False
        owner = self.current.get("name") or ""
        orders = (payload or {}).get("orders") or []
        sig = self._owner_confirm_sig(orders, owner)
        prev_sig = getattr(self, "_notify_owner_sig", None)
        self._notify_owner_sig = sig
        owner_changed = (prev_sig is not None) and (sig != prev_sig)
        keys = self._owner_pending_keys(orders, owner)
        if not self._notify_baseline_ready:
            # 首次只记录基线，不响（软件刚启动 / 刚切到号主身份时已有待确认单不打扰）
            self._notify_seen = set(keys.keys())
            self._notify_baseline_ready = True
            return
        new_keys = [k for k in keys.keys() if k not in self._notify_seen]
        self._notify_seen = set(keys.keys())
        new_orders = [keys[k] for k in new_keys]
        if new_orders:
            try:
                _pt = self._find_tab("待确认", ensure=False)
                if not (_pt is not None and self.tabs.currentWidget() is _pt):
                    self._set_pending_badge(True)
            except Exception:
                self._set_pending_badge(True)
            self._notify_new_orders(new_orders)
            self._auto_confirm_on_new(new_orders)
        if new_orders or owner_changed:
            self._refresh_confirm_if_visible(auto=True)

    def _notify_new_orders(self, new_orders):
        # 区分：号主发起返修 → 剪辑师修改后重新提交（返修重交），单独给号主更醒目的消息提醒
        rework = [o for o in new_orders if order_rework_resubmitted(o)]
        fresh = [o for o in new_orders if not order_rework_resubmitted(o)]
        sound_on = bool(self.cfg.get("notify_sound", True))
        if not sound_on and not rework:
            return

        def _detail(rows):
            names = []
            for o in rows[:4]:
                nm = order_group_name(o) or o.get("orderId") or ""
                ed = o.get("editor") or ""
                names.append(f"{nm}" + (f"（{ed}）" if ed else ""))
            return "、".join(names) + ("…" if len(rows) > 4 else "")

        if sound_on:
            try:
                import winsound
                try:
                    winsound.PlaySound("SystemExclamation" if rework else "SystemAsterisk",
                                       winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                except Exception:
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION if rework else winsound.MB_ICONASTERISK)
            except Exception:
                pass
        try:
            if self.tray is not None and self.tray.isVisible():
                self._tray_msg_kind = "rework" if rework and not fresh else "pending"
                if fresh:
                    self.tray.showMessage("有新成片待确认", f"收到 {len(fresh)} 条新成片：{_detail(fresh)}\n点击这里打开待确认页面",
                                          QSystemTrayIcon.MessageIcon.Information, 8000)
                if rework:
                    self.tray.showMessage("号主返修已重交，请确认",
                                          f"剪辑师已按返修意见修改并重交 {len(rework)} 单：{_detail(rework)}\n点击这里打开待确认页面确认",
                                          QSystemTrayIcon.MessageIcon.Warning, 10000)
        except Exception:
            pass
        try:
            QApplication.alert(self, 0)
        except Exception:
            pass
        try:
            parts = []
            if rework:
                parts.append(f"{len(rework)} 单号主返修已重交")
            if fresh:
                parts.append(f"{len(fresh)} 条新成片待确认")
            if parts:
                self.statusBar().showMessage("提醒：" + "；".join(parts) + "（点击托盘气泡或打开待确认页处理）", 10000)
        except Exception:
            pass
        try:
            tab = self._find_tab("待确认")
            if tab is not None and self.isVisible() and self.tabs.currentWidget() is tab:
                try:
                    tab.refresh(auto=True)
                except TypeError:
                    tab.refresh()
        except Exception:
            pass

    def _invalidate_deliver_cache(self):
        """共享盘任务领取状态变化后，清掉交付页的客户群缓存（让当日领取优先立即生效）。"""
        try:
            for i in range(self.tabs.count()):
                w = self.tabs.widget(i)
                c = getattr(w, "_groups_cache", None)
                if isinstance(c, dict):
                    c.clear()
        except Exception:
            pass

    def _find_tab(self, title, ensure=True):
        try:
            for i in range(self.tabs.count()):
                if self.tabs.tabText(i) == title:
                    w = self.tabs.widget(i)
                    if ensure and w is not None and bool(w.property("_lazy_placeholder")):
                        w = self._ensure_tab(index=i) or w
                    return w
        except Exception:
            pass
        return None

    def _on_tray_message_clicked(self):
        kind = getattr(self, "_tray_msg_kind", "")
        self._tray_msg_kind = ""
        if self.current.get("role") == "editor":
            self._show_window()
            try:
                self._goto_revise(self._ret_pending_oid)
            except Exception:
                pass
            return
        self._show_window()
        try:
            tab = self._find_tab("待确认")
            if tab is not None:
                self.tabs.setCurrentWidget(tab)
                self._set_pending_badge(False)
                tab.refresh(auto=True)
        except Exception:
            pass

    # ---------- 剪辑师端：成片被退回提醒（提示音 + 托盘气泡 + 任务栏闪烁 + 弹窗）

    def _start_return_notify(self):
        self._ret_gen += 1
        self._ret_seen = set()
        self._ret_baseline_ready = False
        self._ret_checking = False
        self._ret_pending_oid = ""
        self._ret_popup_open = False
        try:
            self._ret_timer.stop()
        except Exception:
            pass
        if self.current.get("role") != "editor":
            return
        self._ret_timer.start()
        QTimer.singleShot(1500 + random.randint(0, 1500), self._ret_poll)

    def _stop_return_notify(self):
        self._ret_gen += 1
        self._ret_baseline_ready = False
        self._ret_checking = False
        try:
            self._ret_timer.stop()
        except Exception:
            pass

    def _ret_poll(self):
        if self.current.get("role") != "editor":
            return
        if not self._ret_timer.isActive():
            return
        if self._ret_checking:
            return
        feed = self._order_feed()
        editor = self.current.get("name") or ""
        gen = self._ret_gen
        self._ret_checking = True

        def job(progress, msg):
            out = []
            # P0：轻量增量轮询（不再每次全量读所有订单文件）
            for o in feed.refresh():
                try:
                    if o.get("status") == "returned" and o.get("editor") == editor and o.get("source") != "owner_self":
                        out.append(o)
                except Exception:
                    continue
            return {"orders": out, "editor": editor}

        w = FnWorker(job)
        w.ok.connect(lambda payload, g=gen: self._on_ret_orders(g, payload))
        w.fail.connect(lambda err, g=gen: self._on_ret_fail(g, err))
        w.finished.connect(lambda w=w: self._on_ret_worker_finished(w))
        self._ret_worker = w
        w.start()

    def _on_ret_worker_finished(self, w):
        if self._ret_worker is w:
            self._ret_worker = None

    def _on_ret_fail(self, gen, err):
        if gen == self._ret_gen:
            self._ret_checking = False

    @staticmethod
    def _return_keys(orders, editor):
        """被退回单的判定键：单号 + 版本 + 退回时间（同单同退回只提醒一次，重交后再退重新提醒）。"""
        keys = {}
        for o in orders or []:
            try:
                if o.get("status") == "returned" and o.get("editor") == editor and o.get("source") != "owner_self":
                    k = (str(o.get("orderId") or ""), str(o.get("version") or ""),
                         str(o.get("returnedAt") or ""))
                    keys[k] = o
            except Exception:
                continue
        return keys

    def _on_ret_orders(self, gen, payload):
        if gen != self._ret_gen or self.current.get("role") != "editor":
            return
        self._ret_checking = False
        editor = self.current.get("name") or ""
        orders = (payload or {}).get("orders") or []
        keys = self._return_keys(orders, editor)
        if not self._ret_baseline_ready:
            # 首次只记基线：刚登录/刚启动时已有退回单不重复打扰
            self._ret_seen = set(keys.keys())
            self._ret_baseline_ready = True
            return
        new_keys = [k for k in keys.keys() if k not in self._ret_seen]
        self._ret_seen = set(keys.keys())
        if not new_keys:
            return
        self._notify_new_returns([keys[k] for k in new_keys])

    def _notify_new_returns(self, new_orders):
        if not new_orders or self._ret_popup_open:
            return
        n = len(new_orders)
        lines = []
        for o in new_orders[:8]:
            reason = (o.get("returnReason") or "").strip() or "（未填写原因）"
            notes = o.get("feedbackNotes") or []
            imgs = o.get("feedbackImages") or []
            kind = "返修" if o.get("returnedKind") == "rework" else "退回"
            head = (f"【{order_group_name(o)}】{o.get('orderId')} · V{o.get('version')} · "
                    f"{o.get('tier')} · {billing.fmt_count(o.get('count'))}条（{kind}）")
            body = []
            if notes:
                for nt in notes[:6]:
                    body.append(f"    {nt.get('time') or '--:--'}  {nt.get('text') or ''}".rstrip())
                if len(notes) > 6:
                    body.append(f"    … 另有 {len(notes) - 6} 条修改点")
            else:
                body.append(f"    退回原因：{reason}")
            if imgs:
                body.append(f"    反馈截图 {len(imgs)} 张（可在下方双击缩略图或『去返修』后查看完整截图）")
            lines.append(head + "\n" + "\n".join(body))
        if n > 8:
            lines.append(f"… 另有 {n - 8} 单")
        detail = "；".join(f"{order_group_name(o)}（V{o.get('version')}）" for o in new_orders[:4])
        if self.cfg.get("notify_sound", True):
            try:
                import winsound
                try:
                    winsound.PlaySound("SystemExclamation",
                                       winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                except Exception:
                    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass
        try:
            if self.tray is not None and self.tray.isVisible():
                self._tray_msg_kind = "return"
                self.tray.showMessage("成片被退回，请返修", f"号主退回了 {n} 单成片：{detail}\n点击这里打开交付页处理",
                                      QSystemTrayIcon.MessageIcon.Warning, 8000)
        except Exception:
            pass
        try:
            QApplication.alert(self, 0)
        except Exception:
            pass
        first_oid = new_orders[0].get("orderId") or ""
        self._ret_pending_oid = first_oid
        try:
            tab = self._find_tab("交付成片")
            if tab is not None:
                try:
                    tab.refresh_orders()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            self._show_window()
        except Exception:
            pass
        self._ret_popup_open = True
        try:
            ret_imgs = []
            for o in new_orders:
                for p in (o.get("feedbackImages") or []):
                    sp = str(p or "")
                    if sp and sp not in ret_imgs and Path(sp).is_file():
                        ret_imgs.append(sp)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("成片被退回，请返修")
            box.setText(
                f"号主退回了 {n} 单成片，修改后请重新交付：\n\n" + "\n\n".join(lines) +
                ("\n\n（下方缩略图为号主反馈截图，双击即可查看完整截图）" if ret_imgs else "") +
                "\n\n点『去返修』会打开交付页并选中第一单（返修模式）；稍后也可在交付页历史里点『返修』。")
            b_go = box.addButton("去返修", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("知道了", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(b_go)
            if ret_imgs:
                _attach_thumbs_to_msgbox(box, ret_imgs)
            box.exec()
            go = box.clickedButton() == b_go
        finally:
            self._ret_popup_open = False
        if go:
            self._goto_revise(first_oid)

    def _goto_revise(self, oid=""):
        oid = oid or self._ret_pending_oid
        if not oid:
            return
        try:
            tab = self._find_tab("交付成片")
            if tab is not None:
                self.tabs.setCurrentWidget(tab)
                try:
                    tab.refresh_orders()
                except Exception:
                    pass
                if hasattr(tab, "_start_revise"):
                    tab._start_revise(oid)
                return
            self._show_window()
        except Exception:
            pass

    # ---------- 号主端：历史成片自动清理

    def _start_clean(self):
        self._clean_gen += 1
        self._clean_checking = False
        try:
            self._clean_delay_timer.stop()
            self._clean_timer.stop()
        except Exception:
            pass
        if self.current.get("role") != "owner":
            return
        try:
            days = int(self.cfg.get("retention_days", 15))
        except Exception:
            days = 15
        if days <= 0:
            return
        self._clean_delay_timer.start(45000)
        self._clean_timer.start()

    def _stop_clean(self):
        self._clean_gen += 1
        self._clean_checking = False
        try:
            self._clean_delay_timer.stop()
            self._clean_timer.stop()
        except Exception:
            pass

    def _clean_poll(self):
        if self.current.get("role") != "owner":
            return
        if self._clean_checking:
            return
        try:
            days = int(self.cfg.get("retention_days", 15))
        except Exception:
            days = 15
        if days <= 0:
            return
        store = self.store
        owner = self.current.get("name") or ""
        gen = self._clean_gen
        self._clean_checking = True

        def job(progress, msg):
            rec = {"removed": 0, "bytes": 0}
            try:
                rec = store.clean_recycle(days)   # 回收站保留天数与自动清理一致
            except Exception:
                pass
            return {"result": store.clean_delivered(owner, days), "owner": owner, "days": days,
                    "recycle": rec}

        w = FnWorker(job)
        w.ok.connect(lambda payload, g=gen: self._on_clean_orders(g, payload))
        w.fail.connect(lambda err, g=gen: self._on_auto_clean_fail(g, err))
        w.finished.connect(lambda w=w: self._on_clean_worker_finished(w))
        self._clean_worker = w
        w.start()

    def _on_clean_worker_finished(self, w):
        if self._clean_worker is w:
            self._clean_worker = None

    def _on_auto_clean_fail(self, gen, err):
        if gen == self._clean_gen:
            self._clean_checking = False

    def _on_clean_orders(self, gen, payload):
        if gen != self._clean_gen:
            return
        self._clean_checking = False
        res = (payload or {}).get("result") or {}
        n = int(res.get("deleted") or 0)
        by = int(res.get("bytes") or 0)
        rec = (payload or {}).get("recycle") or {}
        rn = int(rec.get("removed") or 0)
        rb = int(rec.get("bytes") or 0)
        if n <= 0 and rn <= 0:
            return
        owner = (payload or {}).get("owner") or ""
        days = (payload or {}).get("days")
        parts = []
        if n > 0:
            parts.append(f"已自动清理 {owner} 名下 {n} 个超过 {days} 天的历史成片，释放 {human_size(by)}（台账/截图/素材不受影响）")
        if rn > 0:
            parts.append(f"回收站清掉 {rn} 条超过 {days} 天的已删除记录（释放 {human_size(rb)}）")
        msg = "；".join(parts)
        try:
            self.statusBar().showMessage(msg, 9000)
        except Exception:
            pass
        try:
            if self.tray is not None and self.tray.isVisible():
                self._tray_msg_kind = "clean"
                self.tray.showMessage("历史成片已自动清理", msg,
                                      QSystemTrayIcon.MessageIcon.Information, 6000)
        except Exception:
            pass
        try:
            tab = self._find_tab("待确认")
            if tab is not None and self.isVisible() and self.tabs.currentWidget() is tab:
                try:
                    tab.refresh(auto=True)
                except TypeError:
                    tab.refresh()
        except Exception:
            pass

    # ---------- 有新的待确认成片时：待确认标签上的红点

    def _pending_tab_index(self):
        try:
            for i in range(self.tabs.count()):
                if (self.tabs.tabText(i) or "") == "待确认":
                    return i
        except Exception:
            pass
        return -1

    def _ensure_pending_dot(self):
        """在『待确认』标签右上角挂一个红点（有新的没查看的成片时才显示）。"""
        try:
            idx = self._pending_tab_index()
            if idx < 0:
                return
            bar = self.tabs.tabBar()
            dot = getattr(self, "_pending_dot", None)
            ok = False
            if dot is not None:
                try:
                    ok = dot.parent() is bar
                except RuntimeError:
                    ok = False
            if not ok:
                dot = QLabel(bar)
                dot.setFixedSize(10, 10)
                dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                dot.setStyleSheet("background:#dc2626;border:1px solid #ffffff;border-radius:5px;")
                dot.setToolTip("有新的待确认成片：点击『待确认』查看")
                dot.hide()
                self._pending_dot = dot
        except Exception:
            pass

    def _place_tab_dot(self):
        """（开源版已移除更新红点，保留占位；待确认红点由 _place_pending_dot 定位。）"""
        return None

    def _place_pending_dot(self):
        try:
            dot = getattr(self, "_pending_dot", None)
            if dot is None:
                return
            idx = self._pending_tab_index()
            if idx < 0:
                try:
                    dot.hide()
                except Exception:
                    pass
                return
            bar = self.tabs.tabBar()
            r = bar.tabRect(idx)
            if r.isNull() or r.width() <= 0:
                return
            dot.move(max(0, r.right() - 9), max(0, r.top() + 1))
            dot.raise_()
        except Exception:
            pass

    def _set_pending_badge(self, on: bool):
        """有新的没查看的待确认成片：待确认标签右上角显示红点；打开待确认页查看后隐藏。"""
        try:
            self._pending_badge_on = bool(on)
            if on and self._pending_tab_index() >= 0:
                self._ensure_pending_dot()
            dot = getattr(self, "_pending_dot", None)
            if dot is not None:
                try:
                    if on and self._pending_tab_index() >= 0:
                        dot.show()
                        dot.raise_()
                    else:
                        dot.hide()
                except RuntimeError:
                    self._pending_dot = None
            self._place_pending_dot()
        except Exception:
            pass

    def _on_tabs_changed(self):
        """标签切换：懒加载当前页；重新定位红点；切到『待确认』页即视为已查看，清掉待确认红点。"""
        try:
            if getattr(self, "_building_tabs", False):
                return
            self._ensure_tab(index=self.tabs.currentIndex())
            self._place_tab_dot()
            self._place_pending_dot()
            tab = self._find_tab("待确认", ensure=False)
            if tab is not None and self.tabs.currentWidget() is tab and getattr(self, "_pending_badge_on", False):
                self._set_pending_badge(False)
        except Exception:
            pass

    def _make_app_icon(self):
        try:
            for nm in ("logo.ico", "logo.png"):
                p = appcfg.assets_dir() / nm
                if p.is_file():
                    ic = QIcon(str(p))
                    if not ic.isNull():
                        return ic
        except Exception:
            pass
        pm = QPixmap(64, 64)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#0f4236"))
        p.drawEllipse(3, 3, 58, 58)
        p.setPen(QPen(QColor("#c9a45c"), 2))
        p.drawEllipse(7, 7, 50, 50)
        p.setPen(QColor("#e8c77a"))
        p.setFont(QFont("Microsoft YaHei", 26, QFont.Weight.Bold))
        p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "剪")
        p.end()
        return QIcon(pm)

    def _setup_tray(self):
        self._tray_menu = QMenu(self)
        self._act_show = self._tray_menu.addAction("显示主窗口")
        self._act_show.triggered.connect(self._show_window)
        self._act_hide = self._tray_menu.addAction("隐藏主窗口")
        self._act_hide.triggered.connect(self.hide)
        self._act_unsnap = self._tray_menu.addAction("取消贴边并显示主窗口")
        self._act_unsnap.triggered.connect(self._tray_unsnap)
        self._tray_menu.addSeparator()
        self._act_quit = self._tray_menu.addAction("退出程序")
        self._act_quit.triggered.connect(self._quit_app)
        self.tray = QSystemTrayIcon(self._make_app_icon(), self)
        self.tray.setToolTip(f"{APP_NAME}（运行中）")
        self.tray.setContextMenu(self._tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(self._on_tray_message_clicked)
        try:
            self.tray.show()
        except Exception:
            pass
        self._refresh_tray_tip()

    def _tray_unsnap(self):
        self._show_window()
        self._cancel_edge(True)

    def _on_tray_activated(self, reason):
        try:
            if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
                self._show_window()
        except Exception:
            pass

    def _show_window(self):
        if self._edge_hidden:
            self._edge_reveal(animate=False)
        if self.isMinimized():
            self.showNormal()
        elif not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()

    def _toggle_window(self):
        if self._edge_hidden:
            self._show_window()
            return
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self._show_window()

    def closeEvent(self, event):
        if not self._really_quit and bool(self.cfg.get("close_to_tray", True)):
            event.ignore()
            self.hide()
            if not self._tray_hinted:
                self._tray_hinted = True
                try:
                    hk = str(self.cfg.get("hotkey_toggle") or "").strip()
                    tip = "程序仍在右下角托盘继续运行；"
                    if hk and self._hotkey_ok:
                        tip += f"按 {hk} 或"
                    tip += "双击/右键点击托盘图标可显示窗口或退出程序。"
                    self._tray_msg_kind = "tip"
                    self.tray.showMessage(f"{APP_NAME}仍在运行", tip,
                                          QSystemTrayIcon.MessageIcon.Information, 4000)
                except Exception:
                    pass
            return
        self._cleanup_runtime()
        event.accept()

    def _wait_workers(self, max_sec=4.0):
        deadline = time.time() + max_sec
        try:
            th = getattr(self, "_notify_worker", None)
            if th is not None and hasattr(th, "isRunning") and th.isRunning():
                left = int(max(100, min(1.5, deadline - time.time()) * 1000))
                try:
                    th.wait(left)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            th = getattr(self, "_clean_worker", None)
            if th is not None and hasattr(th, "isRunning") and th.isRunning():
                left = int(max(100, min(1.5, deadline - time.time()) * 1000))
                try:
                    th.wait(left)
                except Exception:
                    pass
        except Exception:
            pass
        for attr in ("_ret_worker",):
            try:
                th = getattr(self, attr, None)
                if th is not None and hasattr(th, "isRunning") and th.isRunning():
                    left = int(max(100, min(1.5, deadline - time.time()) * 1000))
                    try:
                        th.wait(left)
                    except Exception:
                        pass
            except Exception:
                pass
        try:
            for i in range(self.tabs.count()):
                w = self.tabs.widget(i)
                for attr in ("worker", "claim_worker", "detect_worker", "scan_worker",
                             "_groups_worker", "_orders_worker", "_clean_worker",
                             "_scan_worker", "_auto_confirm_worker"):
                    th = getattr(w, attr, None)
                    if th is None or not hasattr(th, "isRunning"):
                        continue
                    try:
                        if th.isRunning():
                            left = int(max(100, (deadline - time.time()) * 1000))
                            if time.time() >= deadline:
                                return
                            th.wait(left)
                    except Exception:
                        pass
            for th in list(getattr(self, "_lingering_workers", []) or []):
                try:
                    if th is not None and th.isRunning() and time.time() < deadline:
                        th.wait(int(max(100, (deadline - time.time()) * 1000)))
                except Exception:
                    pass
            self._prune_lingering()
        except Exception:
            pass

    def _cleanup_runtime(self):
        try:
            self._stop_dir_watchers()
        except Exception:
            pass
        self._stop_notify()
        self._stop_clean()
        for attr in ("_notify_worker", "_clean_worker", "_ret_worker"):
            try:
                th = getattr(self, attr, None)
                if th is not None and hasattr(th, "isRunning") and th.isRunning():
                    th.wait(1500)
            except Exception:
                pass
        try:
            self._edge_show_timer.stop()
            self._edge_timer.stop()
            self._edge_watch.stop()
            self._geom_timer.stop()
            if self._edge_anim is not None:
                self._edge_anim.stop()
        except Exception:
            pass
        self._unregister_hotkey()
        if self._hotkey_filter is not None:
            try:
                app = QApplication.instance()
                if app is not None:
                    app.removeNativeEventFilter(self._hotkey_filter)
            except Exception:
                pass
            self._hotkey_filter = None
        try:
            if self.tray is not None:
                self.tray.hide()
        except Exception:
            pass

    def _quit_app(self):
        self._really_quit = True
        try:
            if self._edge_hidden:
                self._edge_reveal(animate=False)
            self._edge_show_timer.stop()
            self._save_geometry()
        except Exception:
            pass
        self._wait_workers()
        self._cleanup_runtime()
        try:
            if self.tray is not None:
                self.tray.hide()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _install_hotkey(self):
        if self._hotkey_filter is None:
            self._hotkey_filter = HotkeyNativeFilter(self._toggle_window)
            app = QApplication.instance()
            if app is not None:
                app.installNativeEventFilter(self._hotkey_filter)
        self._apply_hotkey(notify=False)

    def _unregister_hotkey(self):
        reg = self._hotkey_registered
        if reg:
            hwnd, hid = reg
            try:
                import ctypes
                ctypes.windll.user32.UnregisterHotKey(int(hwnd), int(hid))
            except Exception:
                pass
            self._hotkey_registered = None

    def _refresh_tray_tip(self):
        try:
            if self.tray is None:
                return
            seq = str(self.cfg.get("hotkey_toggle") or "").strip() if self._hotkey_ok else ""
            self.tray.setToolTip(f"{APP_NAME}（运行中）" + (f" · 热键 {seq} 显示/隐藏" if seq else ""))
        except Exception:
            pass

    def _apply_hotkey(self, notify=False):
        """按当前配置注册全局显示/隐藏热键（先注销旧的）。返回 (是否生效, 说明)。"""
        self._unregister_hotkey()
        self._hotkey_ok = True
        self._hotkey_msg = ""
        seq = str(self.cfg.get("hotkey_toggle") or "").strip()
        if not seq:
            self._hotkey_msg = "未启用全局热键"
            self._refresh_tray_tip()
            return True, self._hotkey_msg
        parsed = parse_hotkey(seq)
        if not parsed:
            self._hotkey_ok = False
            self._hotkey_msg = f"热键格式无法识别：{seq}（示例：Ctrl+Alt+H）"
            self._refresh_tray_tip()
            if notify:
                Toast.warn(self, "热键设置无效", self._hotkey_msg)
            return False, self._hotkey_msg
        mods, vk = parsed
        ok = False
        err = ""
        try:
            import ctypes
            hwnd = int(self.winId())
            ok = bool(ctypes.windll.user32.RegisterHotKey(hwnd, HOTKEY_ID, mods | 0x4000, vk))
            if ok:
                self._hotkey_registered = (hwnd, HOTKEY_ID)
            else:
                err = "可能已被其他程序占用"
        except Exception as e:
            err = str(e)
        if ok:
            self._hotkey_msg = f"全局热键已生效：{seq}"
        else:
            self._hotkey_ok = False
            self._hotkey_msg = f"全局热键「{seq}」注册失败（{err or '系统不支持'}），请换一个组合"
            if notify:
                Toast.warn(self, "全局热键未生效",
                           self._hotkey_msg + "\n\n可在『设置』里换一个组合键，或取消勾选以禁用。")
        self._refresh_tray_tip()
        return ok, self._hotkey_msg

    # ---------- users

    def _load_global_settings(self):
        """读取共享盘全局设置并应用到计条模块（失败用默认值，不影响启动）。"""
        try:
            data = self.store.load_settings()
            self.cfg["local_dir_template"] = str((data.get("options") or {}).get("local_dir_template") or "")
        except Exception:
            try:
                gsettings.apply(gsettings.default_settings())
            except Exception:
                pass

    def _run_first_setup(self):
        """开源版首次使用向导：选数据根目录 + 创建第一个管理员。"""
        if self._login_open:
            return
        self._login_open = True
        dlg = None
        ok = False
        try:
            dlg = FirstRunDialog(self, default_root=str(self.cfg.get("shared_root") or ""))
            ok = dlg.exec() == QDialog.DialogCode.Accepted
        finally:
            self._login_open = False
        if not ok or not dlg or not dlg.result_data:
            try:
                self._build_tabs()
            except Exception:
                pass
            return
        res = dlg.result_data
        try:
            self.cfg = appcfg.load_config()
            self.store = SharedStore(res["root"])
            self._load_global_settings()
            try:
                self.store.hide_system_dirs()
            except Exception:
                pass
            try:
                self._start_dir_watchers()
            except Exception:
                pass
            self._apply_identity("admin", res["name"], save=False)
            self.statusBar().showMessage(
                f"已创建管理员「{res['name']}」，数据目录：{res['root']}；请在『管理中心』添加号主与剪辑师", 12000)
        except Exception as e:
            Toast.warn(self, "首次设置失败", str(e))

    def rebuild_users(self, prompt=True):
        """校验当前身份 / 上次身份是否仍存在：有效则直接进入，否则要求登录。"""
        try:
            accts = self.store.load_accounts()
        except Exception:
            accts = {}
        self._owners = [o.get("name", "") for o in accts.get("owners", []) if o.get("name")]
        self._editors = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
        self._admins = [a.get("name", "") for a in accts.get("admins", []) if a.get("name")]
        self._accounts_ready = bool(self._owners or self._editors or self._admins)

        # 开源版首次使用：还没有任何管理员 → 弹出首次设置向导（数据目录 + 创建管理员，无默认密码）
        if prompt and not self._admins and not self._login_open:
            cur = dict(self.current or {})
            if not self._valid_identity(cur.get("role"), cur.get("name")):
                self.current = {"role": "", "name": ""}
                self._update_header()
                self._build_tabs()
                self.statusBar().showMessage("首次使用：请先创建管理员（数据目录 + 管理员账号 + 密码）")
                QTimer.singleShot(120, self._run_first_setup)
                return

        cur = dict(self.current or {})
        if self._valid_identity(cur.get("role"), cur.get("name")):
            self._apply_identity(cur["role"], cur["name"], save=False)
            return
        last = self.cfg.get("last_user") or {}
        if self._valid_identity(last.get("role"), last.get("name")):
            self._apply_identity(last["role"], last["name"], save=False)
            return

        # 没有有效身份（首次登录 / 身份被删除 / 上次身份已不存在）
        self.current = {"role": "", "name": ""}
        self._update_header()
        self._build_tabs()
        if not self._accounts_ready:
            self.statusBar().showMessage("尚未配置账号：请在首次设置里创建管理员，再在管理中心添加号主与剪辑师")
            return
        self.statusBar().showMessage("请登录：管理员用密码，号主/剪辑师填写管理员创建的身份名称")
        if prompt and not self._login_open:
            QTimer.singleShot(80, self._on_switch_identity)

    def _valid_identity(self, role, name):
        if not name:
            return False
        if role == "owner":
            return name in self._owners
        if role == "editor":
            return name in self._editors
        if role == "admin":
            # 管理员只在本次会话内有效：重启后必须重新输入密码
            cur = self.current or {}
            return (cur.get("role") == "admin" and cur.get("name") == name
                    and name in getattr(self, "_admins", []))
        return False

    def _apply_identity(self, role, name, save=True):
        self.current = {"role": role, "name": name}
        if role == "admin":
            # 管理员不写入「上次登录」：下次启动必须重新输入密码
            self.cfg["last_user"] = {"role": "", "name": ""}
        else:
            self.cfg["last_user"] = dict(self.current)
        if save:
            try:
                appcfg.save_config(self.cfg)
            except Exception:
                pass
        self._update_header()
        self._build_tabs()

    def apply_language(self, lang=None, save=True):
        """切换本机界面语言（zh / en），保存到本机配置，并在下一轮事件循环重载界面。"""
        new = i18n.set_language(lang if lang is not None else i18n.get_language())
        self.cfg["language"] = new
        if save:
            try:
                appcfg.save_config(self.cfg)
            except Exception:
                pass
        QTimer.singleShot(0, self._reload_ui_language)
        return new

    def _reload_ui_language(self):
        try:
            idx = self.tabs.currentIndex()
        except Exception:
            idx = 0
        inner_idx = None
        try:
            w0 = self.tabs.currentWidget()
            it0 = getattr(w0, "inner_tabs", None)
            if it0 is not None:
                inner_idx = it0.currentIndex()
        except Exception:
            inner_idx = None
        try:
            self._update_header()
        except Exception:
            pass
        try:
            self._build_tabs()
        except Exception:
            pass
        try:
            if 0 <= idx < self.tabs.count():
                self.tabs.setCurrentIndex(idx)
        except Exception:
            pass
        if inner_idx is not None:
            try:
                w1 = self.tabs.currentWidget()
                it1 = getattr(w1, "inner_tabs", None)
                if it1 is not None and 0 <= inner_idx < it1.count():
                    it1.setCurrentIndex(inner_idx)
            except Exception:
                pass
        try:
            qt_i18n.translate_tree(self)
        except Exception:
            pass
        self.retranslate_tray()

    def retranslate_tray(self):
        try:
            m = getattr(self, "_tray_menu", None)
            if m is not None:
                qt_i18n.translate_tree(m)
        except Exception:
            pass

    def retranslate_ui(self):
        """管理员改称谓后：按原文重新渲染当前界面（不销毁页面、不丢当前输入）。"""
        try:
            self._update_header()
        except Exception:
            pass
        try:
            qt_i18n.translate_tree(self)
        except Exception:
            pass
        self.retranslate_tray()

    def _update_header(self):
        role = self.current.get("role", "")
        label = i18n.tr({"editor": "剪辑师", "owner": "号主", "admin": "管理员"}.get(role, ""))
        name = self.current.get("name", "")
        self.who_lbl.setText(f"{label} · {name}" if label else "未登录")
        self.btn_switch.setVisible(bool(label))

    def _open_bug_report(self):
        """右上角『Bug反馈』：填写问题并保存到共享盘 _系统\\bug反馈\\（常驻，任何身份/页面可用）。"""
        try:
            dlg = BugReportDialog(self)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.saved:
                res = dlg.saved
                self.statusBar().showMessage(
                    f"Bug 反馈已提交：{res.get('id')} → {res.get('path')}", 10000)
                Toast.info(self, "反馈已提交",
                           f"反馈编号：{res.get('id')}\n已保存到共享盘：\n{res.get('path')}"
                           + ("\n（含当前界面截图）" if res.get("screenshot") else "")
                           + "\n\n后续修复时可直接读取这条记录。")
        except Exception as e:
            Toast.warn(self, "Bug 反馈失败", str(e))

    def _on_switch_identity(self):
        if self._login_open:
            return
        if not self._accounts_ready:
            self.statusBar().showMessage("尚未配置账号：请先完成首次设置（数据目录 + 管理员）")
            self._run_first_setup()
            return
        self._login_open = True
        picked = None
        try:
            cur = self.current or {}
            dlg = IdentityLoginDialog(self, self.store, cur.get("role") or "", cur.get("name") or "")
            if dlg.exec() == QDialog.DialogCode.Accepted:
                picked = dlg.picked
        finally:
            self._login_open = False
        if not picked:
            if not self.current.get("role"):
                # 未登录时取消：恢复登录占位页
                try:
                    self._build_tabs()
                except Exception:
                    pass
            return
        role, name = picked
        if role == self.current.get("role") and name == self.current.get("name"):
            return
        self._apply_identity(role, name, save=True)
        label = i18n.tr({"editor": "剪辑师", "owner": "号主", "admin": "管理员"}.get(role, role))
        self.statusBar().showMessage(f"已登录：{label} · {name}")

    def _prune_lingering(self):
        try:
            self._lingering_workers = [
                th for th in self._lingering_workers
                if th is not None and hasattr(th, "isRunning") and th.isRunning()
            ]
        except Exception:
            self._lingering_workers = []

    def _shutdown_tabs(self):
        """切换身份/销毁各页前：停掉页面定时器，等后台线程结束（超时未结束的先保活，避免 QThread 析构崩溃）。"""
        t0 = time.time()
        try:
            for i in range(self.tabs.count()):
                w = self.tabs.widget(i)
                if w is None:
                    continue
                _hw = getattr(w, "_hist_win", None)
                if _hw is not None:
                    try:
                        w._hist_win = None
                        _hw.close()
                    except Exception:
                        pass
                _dev = getattr(w, "_detect_cancel", None)
                if _dev is not None:
                    try:
                        _dev.set()
                    except Exception:
                        pass
                for attr in ("worker", "claim_worker", "detect_worker", "scan_worker",
                             "_scan_worker", "_auto_confirm_worker",
                             "_groups_worker", "_orders_worker", "_clean_worker"):
                    th = getattr(w, attr, None)
                    if th is None or not hasattr(th, "isRunning"):
                        continue
                    try:
                        if th.isRunning():
                            # 切换身份只等一小会儿，超时的后台线程继续在后台收尾（保活避免 QThread 析构崩溃）
                            left_ms = 700 - int((time.time() - t0) * 1000)
                            if left_ms > 0:
                                th.wait(left_ms)
                            if th.isRunning():
                                try:
                                    th.finished.connect(lambda *_: self._prune_lingering())
                                except Exception:
                                    pass
                                self._lingering_workers.append(th)
                        setattr(w, attr, None)
                    except Exception:
                        pass
                for ta in ("timer", "tick", "_scan_timer", "_boot_timer"):
                    tm = getattr(w, ta, None)
                    if tm is not None:
                        try:
                            tm.stop()
                        except Exception:
                            pass
        except Exception:
            pass
        self._prune_lingering()

    def _build_tabs(self):
        self._shutdown_tabs()
        self._stop_notify()
        self._stop_return_notify()
        self._stop_clean()
        role = self.current.get("role")
        self._building_tabs = True
        self._tab_factories = {}
        self.tabs.blockSignals(True)
        self.tabs.setUpdatesEnabled(False)
        while self.tabs.count() > 0:
            w = self.tabs.widget(0)
            self.tabs.removeTab(0)
            if w is not None:
                w.deleteLater()
        try:
            if role == "editor":
                self._add_lazy_tab("任务大厅", lambda: TaskHallTab(self))
                self._add_lazy_tab("交付成片", lambda: DeliverTab(self, "editor"))
                self._add_lazy_tab("统计", lambda: StatsTab(self))
                self._add_lazy_tab("设置", lambda: SettingsTab(self))
            elif role == "owner":
                self._add_lazy_tab("任务大厅", lambda: TaskHallTab(self))
                self._add_lazy_tab("交付", lambda: DeliverTab(self, "owner"))
                self._add_lazy_tab("待确认", lambda: OwnerConfirmTab(self))
                self._add_lazy_tab("统计", lambda: StatsTab(self))
                self._add_lazy_tab("设置", lambda: SettingsTab(self))
            elif role == "admin":
                self.tabs.addTab(AdminCenterTab(self), "管理中心")
            elif self._accounts_ready:
                self.tabs.addTab(LoginPage(self), "登录")
            else:
                self.tabs.addTab(SettingsTab(self), "设置")
            if self.tabs.count() > 0:
                self.tabs.setCurrentIndex(0)
        finally:
            self.tabs.blockSignals(False)
            self._building_tabs = False
            self.tabs.setUpdatesEnabled(True)
        try:
            if self.tabs.count() > 0:
                self._ensure_tab(index=0)
        except Exception:
            pass
        try:
            self._pending_badge_on = False
            self._set_pending_badge(False)
        except Exception:
            pass
        role_label = i18n.tr({"editor": "剪辑师", "owner": "号主", "admin": "管理员"}.get(role, ""))
        if role_label:
            self.statusBar().showMessage(f"当前身份：{role_label} · {self.current.get('name')}")
        self._start_notify()
        self._start_return_notify()
        self._start_clean()
        try:
            qt_i18n.translate_tree(self)
        except Exception:
            pass

    def on_config_saved(self):
        self.cfg = appcfg.load_config()
        self.store = SharedStore(self.cfg.get("shared_root") or str(appcfg.data_dir() / "_未设置"))
        self._load_global_settings()
        try:
            self._start_dir_watchers()
        except Exception:
            pass
        try:
            self.store.hide_system_dirs()
        except Exception:
            pass
        ok_hk, hk_msg = self._apply_hotkey(notify=True)
        self._apply_edge_setting()
        self.rebuild_users(prompt=True)
        if ok_hk and str(self.cfg.get("hotkey_toggle") or "").strip():
            self.statusBar().showMessage(hk_msg)
