# -*- coding: utf-8 -*-
"""Qt 界面自动翻译挂钩（配合 i18n.py 使用）。

- 程序启动（QApplication 创建后）调用 `install_qt_hooks(app)` 一次；
- 挂钩 Qt 常用文字 setter，把原中文记在控件的 `_i18n_raw` 里并按当前语言显示；
- 全局事件过滤器在窗口/控件显示（Show / Polish）时翻译整棵子树，
  覆盖构造函数里直接写的中文（`QLabel("任务大厅")`）以及运行中动态新建的按钮和弹窗。
"""
import i18n

_ORIG = {}
_HOOKS_INSTALLED = False
_SHOW_FILTER = None


def _raw_dict(obj):
    d = getattr(obj, "_i18n_raw", None)
    if not isinstance(d, dict):
        d = {}
        try:
            setattr(obj, "_i18n_raw", d)
        except Exception:
            return None
    return d


_RAW_KEY = {
    "setText": "text",
    "setTitle": "title",
    "setToolTip": "tip",
    "setWindowTitle": "win",
    "setPlaceholderText": "ph",
}


def _patch(cls, name):
    """包装 cls.name：字符串参数按当前语言翻译，同时记住中文原文。"""
    try:
        orig = getattr(cls, name)
    except Exception:
        return
    if getattr(orig, "_i18n_wrapped", False):
        return
    _ORIG[(cls, name)] = orig
    key = _RAW_KEY.get(name)

    def wrapper(self, *args, **kwargs):
        try:
            args = list(args)
            for i, a in enumerate(args):
                if isinstance(a, str):
                    t = i18n.tr(a)
                    if key:
                        d = _raw_dict(self)
                        if d is not None:
                            d[key] = a
                    args[i] = t
            for k, v in list(kwargs.items()):
                if isinstance(v, str):
                    kwargs[k] = i18n.tr(v)
            return orig(self, *args, **kwargs)
        except RuntimeError:
            # 控件已被 Qt 删除（切身份/切页时可能有排队回调）：忽略，避免刷 stderr
            return None

    wrapper._i18n_wrapped = True
    try:
        setattr(cls, name, wrapper)
    except Exception:
        pass


def _patch_headers():
    from PySide6.QtWidgets import QTableWidget
    orig = QTableWidget.setHorizontalHeaderLabels
    if getattr(orig, "_i18n_wrapped", False):
        return
    _ORIG[(QTableWidget, "setHorizontalHeaderLabels")] = orig

    def set_headers(self, labels):
        raw = list(labels or [])
        try:
            setattr(self, "_i18n_hl", raw)
        except Exception:
            pass
        return orig(self, [i18n.tr(x) if isinstance(x, str) else x for x in raw])

    set_headers._i18n_wrapped = True
    QTableWidget.setHorizontalHeaderLabels = set_headers


def _patch_messagebox_static():
    from PySide6.QtWidgets import QMessageBox
    for nm in ("information", "warning", "critical", "question"):
        try:
            orig = getattr(QMessageBox, nm)
        except Exception:
            continue
        if getattr(orig, "_i18n_wrapped", False):
            continue

        def make(orig_fn):
            def wrapper(parent, title, text, *args, **kwargs):
                return orig_fn(parent, i18n.tr(title), i18n.tr(text), *args, **kwargs)
            wrapper._i18n_wrapped = True
            return wrapper

        try:
            setattr(QMessageBox, nm, staticmethod(make(orig)))
        except Exception:
            pass


def _patch_dialogs():
    try:
        from PySide6.QtWidgets import QInputDialog, QFileDialog
    except Exception:
        return
    try:
        orig = QInputDialog.getText
        if not getattr(orig, "_i18n_wrapped", False):
            def get_text(parent, title, label, *a, **kw):
                return orig(parent, i18n.tr(title), i18n.tr(label), *a, **kw)
            get_text._i18n_wrapped = True
            QInputDialog.getText = staticmethod(get_text)
    except Exception:
        pass
    try:
        orig = QFileDialog.getExistingDirectory
        if not getattr(orig, "_i18n_wrapped", False):
            def get_dir(parent=None, caption="", *a, **kw):
                return orig(parent, i18n.tr(caption), *a, **kw)
            get_dir._i18n_wrapped = True
            QFileDialog.getExistingDirectory = staticmethod(get_dir)
    except Exception:
        pass


class _ShowFilter:
    """窗口/控件显示时按原文刷新为当前语言。"""

    def eventFilter(self, obj, ev):
        try:
            from PySide6.QtCore import QEvent
            from PySide6.QtWidgets import QWidget
            if ev.type() in (QEvent.Type.Show, QEvent.Type.Polish) and isinstance(obj, QWidget):
                translate_tree(obj)
        except Exception:
            pass
        return False


def install_qt_hooks(app=None):
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    _HOOKS_INSTALLED = True
    try:
        from PySide6.QtWidgets import (
            QLabel, QAbstractButton, QGroupBox, QLineEdit, QTextEdit, QPlainTextEdit,
            QWidget, QTabWidget, QTabBar, QMessageBox, QStatusBar, QSpinBox, QDoubleSpinBox,
        )
        _patch(QLabel, "setText")
        _patch(QAbstractButton, "setText")
        _patch(QGroupBox, "setTitle")
        _patch(QLineEdit, "setPlaceholderText")
        _patch(QTextEdit, "setPlaceholderText")
        _patch(QPlainTextEdit, "setPlaceholderText")
        _patch(QWidget, "setToolTip")
        _patch(QWidget, "setWindowTitle")
        _patch(QTabWidget, "addTab")
        _patch(QTabWidget, "setTabText")
        _patch(QTabBar, "addTab")
        _patch(QTabBar, "setTabText")
        _patch(QTabBar, "setTabToolTip")
        _patch(QMessageBox, "setText")
        _patch(QMessageBox, "setWindowTitle")
        _patch(QMessageBox, "setInformativeText")
        _patch(QMessageBox, "addButton")
        _patch(QStatusBar, "showMessage")
        _patch(QSpinBox, "setSpecialValueText")
        _patch(QDoubleSpinBox, "setSpecialValueText")
        _patch_headers()
        _patch_messagebox_static()
        _patch_dialogs()
    except Exception:
        pass
    if app is not None:
        try:
            global _SHOW_FILTER
            _SHOW_FILTER = _ShowFilter()
            app.installEventFilter(_SHOW_FILTER)
        except Exception:
            pass


def _orig_call(cls_name, method, obj, *args):
    cls = None
    try:
        from PySide6.QtWidgets import (
            QLabel, QAbstractButton, QGroupBox, QWidget, QTabBar, QTableWidget,
        )
        cls = {"QLabel": QLabel, "QAbstractButton": QAbstractButton, "QGroupBox": QGroupBox,
               "QWidget": QWidget, "QTabBar": QTabBar, "QTableWidget": QTableWidget}[cls_name]
    except Exception:
        return
    fn = _ORIG.get((cls, method))
    if fn is None:
        for (k_cls, k_m), v in _ORIG.items():
            if k_m == method:
                try:
                    if isinstance(obj, k_cls):
                        fn = v
                        break
                except Exception:
                    continue
    if fn is None:
        fn = getattr(cls, method, None)
    if fn is None:
        return
    try:
        fn(obj, *args)
    except Exception:
        pass


def _raw_of(obj, key, current):
    d = _raw_dict(obj)
    raw = d.get(key) if d is not None else None
    if not isinstance(raw, str) or raw == "":
        raw = current
        if d is not None:
            d[key] = raw
    return raw


def translate_tree(root):
    """按中文原文把控件树刷新为当前语言（切换语言/称谓后可整树重刷）。"""
    if root is None:
        return
    try:
        from PySide6.QtWidgets import (
            QWidget, QLabel, QAbstractButton, QGroupBox, QTabBar, QTableWidget,
        )
    except Exception:
        return
    try:
        widgets = [root] + list(root.findChildren(QWidget))
    except Exception:
        widgets = [root]
    for w in widgets:
        try:
            if isinstance(w, QLabel):
                cur = w.text()
                if cur:
                    new = i18n.tr(_raw_of(w, "text", cur))
                    if new != cur:
                        _orig_call("QLabel", "setText", w, new)
            elif isinstance(w, QAbstractButton):
                cur = w.text()
                if cur:
                    new = i18n.tr(_raw_of(w, "text", cur))
                    if new != cur:
                        _orig_call("QAbstractButton", "setText", w, new)
            elif isinstance(w, QGroupBox):
                cur = w.title()
                if cur:
                    new = i18n.tr(_raw_of(w, "title", cur))
                    if new != cur:
                        _orig_call("QGroupBox", "setTitle", w, new)
            elif isinstance(w, QTabBar):
                for i in range(w.count()):
                    cur = w.tabText(i)
                    key = "tab_%d" % i
                    raw = _raw_of(w, key, cur)
                    # 标签被整体重建/替换后，旧索引的原文缓存会失效：以当前显示文本重新登记
                    if raw != cur:
                        try:
                            if i18n.tr(raw) != cur:
                                d = _raw_dict(w)
                                if d is not None:
                                    d[key] = cur
                                raw = cur
                        except Exception:
                            raw = cur
                    new = i18n.tr(raw)
                    if new != cur:
                        _orig_call("QTabBar", "setTabText", w, i, new)
            elif isinstance(w, QTableWidget):
                hl = getattr(w, "_i18n_hl", None)
                for i in range(w.columnCount()):
                    it = w.horizontalHeaderItem(i)
                    cur = it.text() if it is not None else ""
                    if isinstance(hl, list) and i < len(hl) and isinstance(hl[i], str):
                        raw = hl[i]
                        if it is not None:
                            _raw_of(it, "text", raw)
                    else:
                        if it is None or not cur:
                            continue
                        raw = _raw_of(it, "text", cur)
                    new = i18n.tr(raw)
                    if new != cur:
                        if it is None:
                            from PySide6.QtWidgets import QTableWidgetItem
                            w.setHorizontalHeaderItem(i, QTableWidgetItem(new))
                        else:
                            it.setText(new)
            tt = w.toolTip()
            if tt:
                new = i18n.tr(_raw_of(w, "tip", tt))
                if new != tt:
                    _orig_call("QWidget", "setToolTip", w, new)
            ph = None
            if hasattr(w, "placeholderText"):
                try:
                    ph = w.placeholderText()
                except Exception:
                    ph = None
            if ph:
                new = i18n.tr(_raw_of(w, "ph", ph))
                if new != ph:
                    _orig_call("QWidget", "setPlaceholderText", w, new)
            if w.isWindow():
                wt = w.windowTitle()
                if wt:
                    new = i18n.tr(_raw_of(w, "win", wt))
                    if new != wt:
                        _orig_call("QWidget", "setWindowTitle", w, new)
        except Exception:
            continue
