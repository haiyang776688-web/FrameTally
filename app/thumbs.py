# -*- coding: utf-8 -*-
"""视频首帧缩略图：后台线程池解码 + 内存缓存（按 path+mtime+size 失效）。

用于号主『待确认』页的卡片墙：卡片只显示成片首帧，点击不放大、双击看片。
- 解码走 cv2（已在主程序依赖内），不额外引入进程；
- 同一文件只解一次，命中缓存直接返回 PNG bytes；
- 解码在 QThreadPool 后台线程进行，主线程只接收 bytes 后转 QPixmap（线程安全）。
"""
import os
import threading

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal


def decode_first_frame_png(path: str, width: int = 320):
    """读取视频首帧并编码为 PNG bytes；失败返回 None。"""
    fp = str(path or "").strip()
    if not fp:
        return None
    try:
        import cv2
    except Exception:
        return None
    cap = None
    try:
        if not os.path.isfile(fp):
            return None
        cap = cv2.VideoCapture(fp)
        if not cap.isOpened():
            return None
        ok, frame = cap.read()
        if not ok or frame is None:
            return None
        try:
            h, w = frame.shape[:2]
            if width and w > width:
                nh = max(1, int(h * width / float(w)))
                frame = cv2.resize(frame, (width, nh), interpolation=cv2.INTER_AREA)
        except Exception:
            pass
        ok, buf = cv2.imencode(".png", frame)
        if not ok:
            return None
        return bytes(buf)
    except Exception:
        return None
    finally:
        try:
            if cap is not None:
                cap.release()
        except Exception:
            pass


class _ThumbSignals(QObject):
    ready = Signal(str, bytes)
    failed = Signal(str)


class _ThumbTask(QRunnable):
    def __init__(self, sig, key, path):
        super().__init__()
        self._sig = sig
        self._key = key
        self._path = path

    def run(self):
        data = decode_first_frame_png(self._path)
        try:
            if data:
                self._sig.ready.emit(self._key, data)
            else:
                self._sig.failed.emit(self._key)
        except Exception:
            pass


class ThumbCache(QObject):
    """首帧缩略图缓存：命中直接给 PNG bytes，未命中丢后台线程池解码。"""

    ready = Signal(str, bytes)
    failed = Signal(str)

    MAX_ITEMS = 160

    def __init__(self, parent=None, max_threads: int = 2):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._cache = {}      # key -> png bytes
        self._order = []      # LRU 顺序
        self._pending = set()  # 正在解码的 key
        self._sig = _ThumbSignals()
        self._sig.ready.connect(self._on_ready)
        self._sig.failed.connect(self._on_failed)
        self._pool = QThreadPool(self)
        try:
            self._pool.setMaxThreadCount(max(1, int(max_threads)))
        except Exception:
            pass

    # ---------------- 对外接口

    @staticmethod
    def key_for(path: str) -> str:
        """缓存键：路径 + mtime + size（文件被替换或重写后自动失效）。"""
        fp = str(path or "")
        mt = 0
        sz = 0
        try:
            st = os.stat(fp)
            mt = int(st.st_mtime_ns)
            sz = int(st.st_size)
        except Exception:
            pass
        return f"{fp}|{mt}|{sz}"

    def get(self, key: str):
        """命中返回 PNG bytes，否则 None。"""
        if not key:
            return None
        with self._lock:
            return self._cache.get(key)

    def request(self, key: str, path: str) -> bool:
        """请求解码；已在队列/缓存中返回 False。"""
        if not key or not path:
            return False
        with self._lock:
            if key in self._cache or key in self._pending:
                return False
            self._pending.add(key)
        try:
            self._pool.start(_ThumbTask(self._sig, key, path))
        except Exception:
            with self._lock:
                self._pending.discard(key)
            return False
        return True

    def clear(self):
        with self._lock:
            self._cache.clear()
            self._order.clear()

    # ---------------- 内部

    def _on_ready(self, key, data):
        with self._lock:
            self._pending.discard(key)
            self._cache[key] = data
            self._order.append(key)
            while len(self._order) > self.MAX_ITEMS:
                old = self._order.pop(0)
                self._cache.pop(old, None)
        try:
            self.ready.emit(key, data)
        except Exception:
            pass

    def _on_failed(self, key):
        with self._lock:
            self._pending.discard(key)
        try:
            self.failed.emit(key)
        except Exception:
            pass
