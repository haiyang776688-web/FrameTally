# -*- coding: utf-8 -*-
"""视频首帧缩略图：后台线程池解码 + 内存缓存（按 path+mtime+size 失效）。

用于号主『待确认』页的卡片墙：卡片只显示成片首帧，点击不放大、双击看片。
- 解码走 cv2（已在主程序依赖内），不额外引入进程；
- 同一文件只解一次，命中缓存直接返回 PNG bytes；
- 解码在 QThreadPool 后台线程进行，主线程只接收 bytes 后转 QPixmap（线程安全）。
"""
import hashlib
import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

# ---------------- 磁盘缓存（重启后仍可复用首帧，免去再次解码视频）
_DISK_LOCK = threading.Lock()
_DISK_PUT_COUNT = 0
_DISK_LAST_PRUNE = 0.0
_DISK_MAX_FILES = 3000       # 超过后清理到 _DISK_KEEP_FILES
_DISK_KEEP_FILES = 2400
_DISK_PRUNE_EVERY = 200      # 每写入 N 次检查一次目录大小（且两次清理至少间隔 _DISK_PRUNE_MIN_GAP 秒）
_DISK_PRUNE_MIN_GAP = 600.0
_DISK_CACHE_DIR = None       # 覆盖目录（测试用）；None 走 config.data_dir()/cache/thumbs


def _disk_cache_dir() -> Path:
    global _DISK_CACHE_DIR
    if _DISK_CACHE_DIR is not None:
        p = Path(_DISK_CACHE_DIR)
    else:
        try:
            # 注意：thumbs 是顶层模块导入（import thumbs），这里必须绝对导入；
            # 用 `from . import config` 会失败并静默落到系统 %TEMP%，缓存不随软件数据目录管理。
            import config as _cfg
            p = Path(_cfg.data_dir()) / "cache" / "thumbs"
        except Exception:
            import tempfile
            p = Path(tempfile.gettempdir()) / "frametally_thumbs"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _disk_key_name(key: str) -> str:
    return hashlib.sha1(str(key or "").encode("utf-8", "replace")).hexdigest()[:20] + ".png"


def _disk_get(key: str):
    """按 key 读磁盘缓存的 PNG bytes；没有/损坏返回 None。"""
    try:
        fp = _disk_cache_dir() / _disk_key_name(key)
        if not fp.is_file():
            return None
        with open(fp, "rb") as f:
            data = f.read()
        if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        return data
    except Exception:
        return None


def _disk_prune(d: Path):
    """目录内 png 超过上限时删到 _DISK_KEEP_FILES（先只数文件名，超限才 stat 排序，避免每次扫几千个文件）。"""
    try:
        names = []
        for ent in os.scandir(d):
            try:
                if ent.is_file() and ent.name.endswith(".png"):
                    names.append(ent.name)
            except Exception:
                continue
        if len(names) <= _DISK_MAX_FILES:
            return
        files = []
        for nm in names:
            fp = os.path.join(str(d), nm)
            try:
                files.append((os.stat(fp).st_mtime, fp))
            except Exception:
                continue
        files.sort(key=lambda x: x[0])
        for _, path in files[: max(0, len(files) - _DISK_KEEP_FILES)]:
            try:
                os.remove(path)
            except Exception:
                pass
    except Exception:
        pass


def _disk_put(key: str, data: bytes):
    """把 PNG bytes 原子写入磁盘缓存；异常静默。"""
    global _DISK_PUT_COUNT, _DISK_LAST_PRUNE
    try:
        if not data:
            return
        d = _disk_cache_dir()
        fp = d / _disk_key_name(key)
        tmp = d / (fp.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, fp)
    except Exception:
        return
    try:
        with _DISK_LOCK:
            _DISK_PUT_COUNT += 1
            do_prune = (_DISK_PUT_COUNT % _DISK_PRUNE_EVERY) == 0
            if do_prune:
                now = time.time()
                if now - _DISK_LAST_PRUNE < _DISK_PRUNE_MIN_GAP:
                    do_prune = False
                else:
                    _DISK_LAST_PRUNE = now
        if do_prune:
            _disk_prune(_disk_cache_dir())
    except Exception:
        pass


def _clear_disk_cache():
    """删除磁盘缩略图缓存目录内所有 png（测试/清理用）。"""
    try:
        d = _disk_cache_dir()
        for ent in os.scandir(d):
            try:
                if ent.is_file() and ent.name.endswith(".png"):
                    os.remove(ent.path)
            except Exception:
                continue
    except Exception:
        pass


def cleanup_legacy_temp_cache(temp_root=None) -> int:
    """清理 1.9.6 误写到系统临时目录的旧缩略图缓存（%TEMP%\\frametally_thumbs 下的 png/tmp；目录空了顺手删掉）。"""
    try:
        if temp_root is None:
            import tempfile
            base = Path(tempfile.gettempdir())
        else:
            base = Path(temp_root)
        d = base / "frametally_thumbs"
        if not d.is_dir():
            return 0
        n = 0
        for ent in os.scandir(d):
            try:
                if ent.is_file() and ent.name.endswith((".png", ".tmp")):
                    os.remove(ent.path)
                    n += 1
            except Exception:
                continue
        try:
            d.rmdir()
        except Exception:
            pass
        return n
    except Exception:
        return 0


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
        # 先查磁盘缓存（命中不再解码视频），未命中再解码并落盘
        data = _disk_get(self._key)
        if data:
            try:
                self._sig.ready.emit(self._key, data)
            except Exception:
                pass
            return
        data = decode_first_frame_png(self._path)
        if data:
            # 先把首帧交给界面（卡片立刻显示），再落盘写缓存（写盘不再拖慢显示）
            try:
                self._sig.ready.emit(self._key, data)
            except Exception:
                pass
            _disk_put(self._key, data)
            return
        try:
            self._sig.failed.emit(self._key)
        except Exception:
            pass


class ThumbCache(QObject):
    """首帧缩略图缓存：命中直接给 PNG bytes，未命中丢后台线程池解码。

    双通道优先级：高优先级（待确认/新单卡片）走独立线程池先解码，历史/低优先级缩略图让路。
    """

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
        self._pool_hi = QThreadPool(self)
        self._pool_lo = QThreadPool(self)
        try:
            self._pool_hi.setMaxThreadCount(max(1, int(max_threads)))
            self._pool_lo.setMaxThreadCount(1)
        except Exception:
            pass
        self._pool = self._pool_hi   # 兼容旧引用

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

    def request(self, key: str, path: str, high: bool = False) -> bool:
        """请求解码；已在队列/缓存中返回 False。high=True 走高优先级线程池（新单/待确认卡片先出首帧）。"""
        if not key or not path:
            return False
        with self._lock:
            if key in self._cache or key in self._pending:
                return False
            self._pending.add(key)
        try:
            pool = self._pool_hi if high else self._pool_lo
            pool.start(_ThumbTask(self._sig, key, path))
        except Exception:
            with self._lock:
                self._pending.discard(key)
            return False
        return True

    def clear(self):
        with self._lock:
            self._cache.clear()
            self._order.clear()

    # ---------------- 内部实现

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
