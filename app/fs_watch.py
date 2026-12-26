# -*- coding: utf-8 -*-
"""共享盘目录变更监听（P1）：Windows ReadDirectoryChangesW 子目录递归监听，事件驱动加速轮询。

- 只读监听，不改共享盘数据；
- 监听失败/断线自动每 5 秒重试，不影响原有轮询兜底逻辑；
- 非 Windows 环境自动空操作（is_active() 恒 False）。
"""
import ctypes
import sys
import threading
from ctypes import wintypes

from PySide6.QtCore import QObject, Signal

_IS_WIN = sys.platform.startswith("win")

if _IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _k32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE
    _ReadDirectoryChangesW = _k32.ReadDirectoryChangesW
    _ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.BOOL,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID, wintypes.LPVOID,
    ]
    _ReadDirectoryChangesW.restype = wintypes.BOOL
    _CloseHandle = _k32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL
    try:
        _CancelIoEx = _k32.CancelIoEx
        _CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        _CancelIoEx.restype = wintypes.BOOL
    except Exception:
        _CancelIoEx = None
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
    _FILE_NOTIFY_CHANGE_DIR_NAME = 0x00000002
    _FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
    _FILE_NOTIFY_CHANGE_SIZE = 0x00000008
    _ERROR_NOTIFY_ENUM_DIR = 1022


def _parse_events(raw: bytes):
    """解析 FILE_NOTIFY_INFORMATION 缓冲区，返回 [(action, relative_name), ...]（只看第一个动作名）。"""
    out = []
    offset = 0
    n = len(raw)
    while offset + 12 <= n:
        try:
            nxt = int.from_bytes(raw[offset:offset + 4], "little")
            action = int.from_bytes(raw[offset + 4:offset + 8], "little")
            nlen = int.from_bytes(raw[offset + 8:offset + 12], "little")
            name_b = raw[offset + 12:offset + 12 + nlen]
            name = name_b.decode("utf-16-le", "ignore")
            if name:
                out.append((action, name))
        except Exception:
            break
        if nxt <= 0:
            break
        offset += nxt
        if offset <= 0 or offset >= n:
            break
    return out


class DirChangeWatcher(QObject):
    """监听一个目录（可递归）的变更，过滤后通过 `changed(str)` 发信号（从工作线程发出，Qt 自动排队到主线程）。

    filter_fn(rel_path, action) -> bool：返回 True 才认为是有意义的变更；None 则全部都算。
    断线/目录暂不可用时自动重试；stop() 可干净停止。
    """

    changed = Signal(str)

    def __init__(self, path, recursive=True, filter_fn=None, reconnect_sec=5.0, parent=None):
        super().__init__(parent)
        self.path = str(path)
        self.recursive = bool(recursive)
        self.filter_fn = filter_fn
        self.reconnect_sec = max(0.5, float(reconnect_sec))
        self.buffer_size = 65536
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._handle = None
        self._active = False
        self._flags = (_FILE_NOTIFY_CHANGE_FILE_NAME | _FILE_NOTIFY_CHANGE_DIR_NAME
                       | _FILE_NOTIFY_CHANGE_LAST_WRITE | _FILE_NOTIFY_CHANGE_SIZE) if _IS_WIN else 0

    def is_active(self) -> bool:
        return bool(self._active)

    def start(self):
        if not _IS_WIN:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="DirChangeWatcher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.5):
        self._stop.set()
        with self._lock:
            h = self._handle
        if h and _CancelIoEx is not None:
            try:
                _CancelIoEx(h, None)
            except Exception:
                pass
        th = self._thread
        if th is not None and th.is_alive():
            try:
                th.join(timeout)
            except Exception:
                pass

    # ---------------- worker ----------------

    def _emit(self, rel: str):
        try:
            self.changed.emit(str(rel or ""))
        except Exception:
            pass

    def _run(self):
        while not self._stop.is_set():
            h = None
            try:
                h = _CreateFileW(
                    self.path, _FILE_LIST_DIRECTORY,
                    _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
                    None, _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None,
                )
            except Exception:
                h = None
            if not h or h == _INVALID_HANDLE:
                self._active = False
                self._stop.wait(self.reconnect_sec)
                continue
            with self._lock:
                self._handle = h
            self._active = True
            buf = ctypes.create_string_buffer(self.buffer_size)
            try:
                while not self._stop.is_set():
                    nbytes = wintypes.DWORD(0)
                    ok = _ReadDirectoryChangesW(
                        h, buf, self.buffer_size, self.recursive, self._flags,
                        ctypes.byref(nbytes), None, None,
                    )
                    if not ok:
                        err = ctypes.get_last_error()
                        if err == _ERROR_NOTIFY_ENUM_DIR:
                            # 缓冲区溢出：可能漏事件，发一次空通知让上层做对账/刷新
                            self._emit("")
                        break
                    if self._stop.is_set():
                        break
                    got = _parse_events(buf.raw[:int(nbytes.value)])
                    hit = ""
                    for action, rel in got:
                        try:
                            if self.filter_fn is None or self.filter_fn(rel, action):
                                hit = rel.replace("\\", "/")
                                break
                        except Exception:
                            continue
                    if hit:
                        self._emit(hit)
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._handle == h:
                        self._handle = None
                try:
                    _CloseHandle(h)
                except Exception:
                    pass
                self._active = False
            if not self._stop.is_set():
                self._stop.wait(self.reconnect_sec)
        self._active = False
