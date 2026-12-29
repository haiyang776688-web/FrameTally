# -*- coding: utf-8 -*-
"""媒体探测：ffmpeg 读时长、抽帧（统一用静态 ffmpeg，不调用 shared 版 ffprobe）。"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".wmv", ".flv", ".ts", ".webm", ".3gp", ".mpg", ".mpeg", ".mts"}
AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".gif"}

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def disable_os_error_dialogs():
    """Windows：禁止子进程缺 DLL 时弹出系统「找不到 xxx.dll」错误框，只静默返回失败码。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        # SEM_FAILCRITICALERRORS(0x0001) | SEM_NOGPFAULTERRORBOX(0x0002) | SEM_NOOPENFILEERRORBOX(0x8000)
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    except Exception:
        pass


disable_os_error_dialogs()


def _app_base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def find_tool(name: str) -> str:
    """优先找 exe 同目录 / bin 下的 ffmpeg。"""
    exe = name + (".exe" if os.name == "nt" else "")
    candidates = [
        _app_base() / "bin" / exe,
        _app_base() / exe,
        Path(__file__).resolve().parent / "bin" / exe,
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "bin" / exe)
        candidates.insert(1, Path(meipass) / exe)
    for c in candidates:
        if c.exists():
            return str(c)
    found = shutil.which(name)
    if found:
        return found
    return name


def _ffmpeg_duration(path) -> float:
    """用静态 ffmpeg -i 输出里的 Duration 行读时长（不依赖 ffprobe）。

    若容器 Duration 缺失（如部分 mkv/ts 显示 N/A），再用 -c copy 到 null 从进度 time= 取尾值。
    """
    try:
        if not Path(path).is_file():
            return 0.0
    except OSError:
        return 0.0
    ffmpeg = find_tool("ffmpeg")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path)]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=_NO_WINDOW)
        raw = (out.stderr or b"") + (out.stdout or b"")
        text = raw.decode("utf-8", "ignore")
    except Exception:
        text = ""
    m = re.search(r"Duration:\s*(\d+):(\d{1,2}):(\d+(?:\.\d+)?)", text)
    if m:
        try:
            dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            if dur > 0:
                return dur
        except Exception:
            pass
    try:
        cmd2 = [ffmpeg, "-hide_banner", "-nostdin", "-v", "info", "-i", str(path),
                "-map", "0:v:0?", "-c", "copy", "-f", "null", "-"]
        out2 = subprocess.run(cmd2, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
        txt2 = ((out2.stderr or b"") + (out2.stdout or b"")).decode("utf-8", "ignore")
        times = re.findall(r"time=(\d+):(\d{1,2}):(\d+(?:\.\d+)?)", txt2)
        if times:
            h, mi, s = times[-1]
            d = int(h) * 3600 + int(mi) * 60 + float(s)
            if d > 0:
                return d
    except Exception:
        pass
    return 0.0


_FFMPEG_OK = None


def has_ffmpeg() -> bool:
    """检查 ffmpeg 是否可执行（读时长/抽帧依赖它）。结果缓存。"""
    global _FFMPEG_OK
    if _FFMPEG_OK is not None:
        return _FFMPEG_OK
    try:
        ffmpeg = find_tool("ffmpeg")
        out = subprocess.run([ffmpeg, "-version"], capture_output=True, timeout=15, creationflags=_NO_WINDOW)
        _FFMPEG_OK = (out.returncode == 0)
    except Exception:
        _FFMPEG_OK = False
    return _FFMPEG_OK


def probe_duration(path) -> float:
    """读取视频时长（秒）。失败返回 0。

    统一用打包自带的静态 ffmpeg -i 解析 Duration，不再调用 shared 版 ffprobe
    （shared 版缺 DLL 时会在 Windows 上弹模态系统错误框并卡住拖入成片）。
    """
    return _ffmpeg_duration(path)


class ExtractCancelled(Exception):
    """抽帧被用户中断。"""


def extract_frames(video_path, out_dir, fps: float = 1.0, width: int = 960, cancel_event=None,
                   max_frames=None, max_sec=None) -> int:
    """按 fps 抽帧成 jpg，返回帧数。帧序号 1..N 对应约 (i-1)/fps 秒。

    cancel_event 传入 threading.Event 时可中断：轮询 ffmpeg 子进程，事件置位立即结束它并抛 ExtractCancelled。
    max_sec / max_frames：只抽前 max_sec 秒、最多 max_frames 帧（限制长视频检测耗时）。
    """
    import time as _time
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = find_tool("ffmpeg")
    pattern = str(out_dir / "f_%06d.jpg")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
    ]
    try:
        if max_sec is not None and float(max_sec) > 0:
            cmd += ["-t", str(float(max_sec))]
    except Exception:
        pass
    cmd += [
        "-i", str(video_path),
        "-vf", f"fps={fps},scale='min({width},iw)':-2",
        "-q:v", "3",
    ]
    try:
        if max_frames is not None and int(max_frames) > 0:
            cmd += ["-frames:v", str(int(max_frames))]
    except Exception:
        pass
    cmd.append(pattern)
    if cancel_event is None:
        subprocess.run(cmd, capture_output=True, timeout=3600, creationflags=_NO_WINDOW)
        return len(list(out_dir.glob("f_*.jpg")))
    if cancel_event.is_set():
        raise ExtractCancelled()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=_NO_WINDOW)
    try:
        while True:
            try:
                proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if cancel_event.is_set():
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    raise ExtractCancelled()
        if cancel_event.is_set():
            raise ExtractCancelled()
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
    return len(list(out_dir.glob("f_*.jpg")))


def is_video_file(p) -> bool:
    return Path(p).suffix.lower() in VIDEO_EXTS


def human_size(n) -> str:
    try:
        n = float(n)
    except Exception:
        return "--"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit in ("B", "KB") else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"
