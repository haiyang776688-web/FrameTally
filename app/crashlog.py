# -*- coding: utf-8 -*-
"""崩溃与异常诊断日志（只写本机安装目录 data/，不上传、不联网）。

用途：闪退（进程突然消失）后留下可定位的记录，避免"查不到原因"：
- faulthandler：访问违例 / abort 等致命信号时，把各线程 Python 调用栈写到 data/crash-YYYYMMDD.log；
- sys.excepthook / threading.excepthook：未捕获异常写 data/error.log（时间、线程名、完整堆栈）；
- Qt 消息处理器：Qt 的 warning / critical / fatal（如 QThread 被提前销毁）写 data/qt.log；
- 运行标记 data/running.flag：正常退出时删除；下次启动若发现残留，说明上次异常退出（闪退），界面会提示。

日志会滚动：crash-*.log 只保留最近 3 份；error.log / qt.log 单文件超过 2MB 自动旧文件滚动。
"""
import faulthandler
import json
import os
import platform
import shutil
import socket
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

_STATE = {
    "data_dir": None,
    "crash_fh": None,
    "orig_excepthook": None,
    "orig_threading_hook": None,
    "qt_handler": None,
}
_MAX_LOG_BYTES = 2 * 1024 * 1024
_KEEP_CRASH_FILES = 3
_UPLOAD_MAX_DUMP_BYTES = 120 * 1024 * 1024
_TAIL_BYTES = 48 * 1024

# Qt 日志去重状态（防止同一条警告刷屏把 qt.log 撑爆，例如旧系统的 precise timer 警告一次几百条）
_QT_DEDUP_LOCK = threading.Lock()
_QT_DEDUP = {"key": "", "count": 0, "pending_summary": ""}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append(path: Path, text: str):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="replace") as f:
            f.write(text)
            try:
                f.flush()
            except Exception:
                pass
    except Exception:
        pass


def _append_rot(path: Path, text: str, max_bytes: int = _MAX_LOG_BYTES, keep_old: int = 1):
    """写日志；文件超过 max_bytes 时滚动成 .1 / .2…（只留 keep_old 份旧文件）。"""
    try:
        if path.exists() and path.stat().st_size + len(text.encode("utf-8", "ignore")) > max_bytes:
            # 旧文件依次后移：path.(keep_old-1) → path.keep_old …；path → path.1
            for i in range(int(keep_old), 1, -1):
                src = path.with_name(path.name + f".{i - 1}")
                dst = path.with_name(path.name + f".{i}")
                if src.exists():
                    try:
                        os.replace(str(src), str(dst))
                    except Exception:
                        pass
            try:
                os.replace(str(path), str(path.with_name(path.name + ".1")))
            except Exception:
                pass
    except Exception:
        pass
    _append(path, text)


def _prune_crash_files(data_dir: Path, keep: int = _KEEP_CRASH_FILES):
    try:
        files = sorted(data_dir.glob("crash-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[keep:]:
            try:
                p.unlink()
            except Exception:
                pass
    except Exception:
        pass


def log_error(data_dir, title: str, body: str = ""):
    """向 error.log 追加一条带时间的记录（供主程序记录启动/退出/关键步骤）。"""
    d = Path(data_dir)
    msg = f"[{_now()}] {title}\n"
    if body:
        msg += body.rstrip("\n") + "\n"
    _append_rot(d / "error.log", msg)


def latest_logs(data_dir):
    """返回当前 data 目录里存在的诊断日志路径列表（给提示框/反馈使用）。"""
    d = Path(data_dir)
    out = []
    for pat in ("crash-*.log", "error.log", "qt.log"):
        try:
            fs = sorted(d.glob(pat), key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:
            fs = []
        if fs:
            out.append(fs[0])
    return out




def _safe_part(s, default="未知"):
    try:
        t = "".join(ch for ch in str(s or "") if ch not in '\\/:*?"<>|\r\n\t').strip()
        return t[:40] or default
    except Exception:
        return default


def _tail_text(path: Path, max_bytes: int = _TAIL_BYTES) -> str:
    try:
        p = Path(path)
        if not p.is_file():
            return ""
        sz = p.stat().st_size
        with open(p, "rb") as f:
            if sz > max_bytes:
                f.seek(sz - max_bytes)
            data = f.read(max_bytes)
        txt = data.decode("utf-8", "replace")
        if sz > max_bytes:
            txt = f"...（只保留最后 {max_bytes // 1024} KB）\n" + txt
        return txt
    except Exception:
        return ""


def dumps_dir_for(data_dir) -> Path:
    return Path(data_dir) / "dumps"


def list_dumps(data_dir) -> list:
    """列出待上报的崩溃转储（WER LocalDumps 生成的 *.dmp）。"""
    try:
        d = dumps_dir_for(data_dir)
        if not d.is_dir():
            return []
        return sorted([p for p in d.glob("*.dmp") if p.is_file()],
                      key=lambda p: p.stat().st_mtime)
    except Exception:
        return []


def enable_wer_local_dumps(app_name: str, dump_dir) -> bool:
    """在 HKCU 注册 WER LocalDumps：进程闪退（含 faulthandler 抓不到的 0xc0000409 等）时由 Windows 生成 minidump。

    只写当前用户注册表，不需要管理员权限；对非 Windows 环境或失败静默返回 False。
    """
    try:
        import winreg
        name = str(app_name or "").strip()
        if not name:
            return False
        d = Path(dump_dir)
        d.mkdir(parents=True, exist_ok=True)
        key = r"Software\Microsoft\Windows\Windows Error Reporting\LocalDumps" + "\\" + name
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
            winreg.SetValueEx(k, "DumpFolder", 0, winreg.REG_EXPAND_SZ, str(d))
            winreg.SetValueEx(k, "DumpCount", 0, winreg.REG_DWORD, 3)
            winreg.SetValueEx(k, "DumpType", 0, winreg.REG_DWORD, 1)
        return True
    except Exception:
        return False


def build_crash_report(data_dir, version: str = "", who: str = "", prev=None, extra: str = "") -> str:
    """把上一轮的诊断日志拼成一份文本报告（不联网、不写共享盘）。"""
    d = Path(data_dir)
    out = [
        "== 剪辑团队交付系统 · 崩溃诊断报告 ==",
        f"报告生成时间: {_now()}",
        f"程序版本: {version or '未知'}",
        f"使用身份: {who or '未知'}",
    ]
    try:
        out.append(f"电脑名: {socket.gethostname()}")
    except Exception:
        out.append("电脑名: 未知")
    try:
        out.append(f"系统: {platform.platform()} / {platform.version()}")
    except Exception:
        pass
    if extra:
        out.append(f"补充: {extra}")
    if isinstance(prev, dict) and prev:
        out.append("上次运行异常退出标记: " + json.dumps(prev, ensure_ascii=False))
    files = []
    try:
        for p in sorted(d.glob("crash-*.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:2]:
            files.append((p.name, p))
    except Exception:
        pass
    for nm in ("error.log", "qt.log", "update.log"):
        p = d / nm
        if p.is_file():
            files.append((nm, p))
    for nm, p in files:
        out.append("")
        out.append(f"===== {nm}（末尾）=====")
        out.append(_tail_text(p).rstrip("\n"))
    return "\n".join(out) + "\n"


def init_runtime_logs(data_dir, version: str = "", role_extra: str = "") -> dict:
    """在 QApplication 创建前调用：启用 faulthandler、挂未捕获异常钩子。返回日志路径信息。"""
    d = Path(data_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    _STATE["data_dir"] = d
    _prune_crash_files(d)
    crash_path = d / f"crash-{datetime.now().strftime('%Y%m%d')}.log"
    info = {"crash": str(crash_path), "error": str(d / "error.log"), "qt": str(d / "qt.log")}
    try:
        fh = open(crash_path, "a", encoding="utf-8", errors="replace")
        _STATE["crash_fh"] = fh
        fh.write(f"\n===== 运行开始 {_now()} version={version} pid={os.getpid()} {role_extra} =====\n")
        fh.flush()
        faulthandler.enable(file=fh, all_threads=True)
        info["faulthandler"] = True
    except Exception:
        info["faulthandler"] = False
    try:
        _STATE["orig_excepthook"] = sys.excepthook

        def _hook(etype, value, tb, _orig=_STATE["orig_excepthook"]):
            try:
                txt = "".join(traceback.format_exception(etype, value, tb))
                log_error(d, f"未捕获异常（线程：{threading.current_thread().name}）", txt)
            except Exception:
                pass
            try:
                if _orig is not None:
                    _orig(etype, value, tb)
            except Exception:
                pass

        sys.excepthook = _hook
    except Exception:
        pass
    try:
        _STATE["orig_threading_hook"] = getattr(threading, "excepthook", None)

        def _thook(args, _orig=_STATE["orig_threading_hook"]):
            try:
                th = getattr(args, "thread", None)
                name = getattr(th, "name", "?")
                txt = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
                log_error(d, f"未捕获异常（后台线程：{name}）", txt)
            except Exception:
                pass
            try:
                if _orig is not None:
                    _orig(args)
            except Exception:
                pass

        threading.excepthook = _thook
    except Exception:
        pass
    return info


def install_qt_handler(data_dir=None) -> bool:
    """安装 Qt 消息处理器：把 Qt 的 warning / critical / fatal 写进 data/qt.log。"""
    d = Path(data_dir) if data_dir else _STATE.get("data_dir")
    if d is None:
        return False
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except Exception:
        return False
    qt_log = Path(d) / "qt.log"

    def _handler(mode, ctx, msg):
        try:
            lvl = ""
            if mode == QtMsgType.QtWarningMsg:
                lvl = "WARN"
            elif mode == QtMsgType.QtCriticalMsg:
                lvl = "CRIT"
            elif mode == QtMsgType.QtFatalMsg:
                lvl = "FATAL"
            if not lvl:
                return
            where = ""
            try:
                f = getattr(ctx, "file", "") or ""
                ln = getattr(ctx, "line", 0) or 0
                if f:
                    where = f" ({f}:{ln})"
            except Exception:
                where = ""
            line = f"[{_now()}] {lvl} {msg}{where}\n"
            if lvl == "FATAL":
                # 致命消息后进程即将终止：立即落盘并 fsync
                try:
                    with open(qt_log, "a", encoding="utf-8", errors="replace") as fh:
                        fh.write(line)
                        fh.flush()
                        os.fsync(fh.fileno())
                except Exception:
                    pass
            else:
                # 连续重复的同一条警告合并写入（防止旧系统定时器警告等几秒刷几百条把 qt.log 撑爆）
                key = f"{lvl}|{msg}|{where}"
                emit = ""
                with _QT_DEDUP_LOCK:
                    st = _QT_DEDUP
                    if st["key"] == key:
                        st["count"] += 1
                        if st["count"] % 50 == 0:
                            emit = f"[{_now()}] {lvl} {msg}{where}（同上，已重复 {st['count']} 次，已合并）\n"
                    else:
                        prev_summary = ""
                        if st["key"] and st["count"] > 1:
                            prev_summary = (f"[{_now()}] 上一条相同警告累计重复 {st['count']} 次"
                                            "（已合并，仅保留首条与每 50 次提示）\n")
                        st["key"] = key
                        st["count"] = 1
                        emit = prev_summary + line
                if emit:
                    _append_rot(qt_log, emit)
        except Exception:
            pass

    try:
        _STATE["qt_handler"] = _handler
        qInstallMessageHandler(_handler)
        return True
    except Exception:
        return False


def begin_run(data_dir, version: str = "", extra: str = "") -> dict:
    """启动时写运行标记；若发现上次的标记还在，返回上次运行信息（说明上次异常退出/闪退）。"""
    d = Path(data_dir)
    flag = d / "running.flag"
    prev = None
    try:
        if flag.exists():
            raw = flag.read_text(encoding="utf-8", errors="replace").strip()
            try:
                prev = json.loads(raw)
                if not isinstance(prev, dict):
                    prev = {"raw": raw[:200]}
            except Exception:
                prev = {"raw": raw[:200]}
    except Exception:
        prev = None
    try:
        d.mkdir(parents=True, exist_ok=True)
        flag.write_text(json.dumps({
            "pid": os.getpid(),
            "startedAt": _now(),
            "version": version,
            "extra": extra,
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    log_error(d, f"app.start version={version} pid={os.getpid()} {extra}".strip())
    return prev


def end_run(data_dir, reason: str = "normal"):
    """正常退出：删除运行标记，并记一行退出日志。"""
    d = Path(data_dir)
    try:
        flag = d / "running.flag"
        if flag.exists():
            flag.unlink()
    except Exception:
        pass
    log_error(d, f"app.exit reason={reason} pid={os.getpid()}")
    try:
        fh = _STATE.get("crash_fh")
        if fh is not None:
            try:
                fh.write(f"===== 正常退出 {_now()} pid={os.getpid()} reason={reason} =====\n")
                fh.flush()
            except Exception:
                pass
    except Exception:
        pass


def disable():
    """测试/特殊场景用：尽量恢复钩子并关闭 faulthandler。"""
    try:
        faulthandler.disable()
    except Exception:
        pass
    try:
        if _STATE.get("orig_excepthook") is not None:
            sys.excepthook = _STATE["orig_excepthook"]
    except Exception:
        pass
    try:
        if _STATE.get("orig_threading_hook") is not None:
            threading.excepthook = _STATE["orig_threading_hook"]
    except Exception:
        pass
    try:
        fh = _STATE.get("crash_fh")
        if fh is not None:
            fh.close()
    except Exception:
        pass
    _STATE["crash_fh"] = None
