# -*- coding: utf-8 -*-
"""Bug 反馈：把用户提交的问题记录写入共享盘 _系统/bug反馈/。

每条反馈保存为：
  Bug_<YYYYMMDD-HHMMSS>_<身份>.json   反馈内容 + 环境信息
  Bug_<YYYYMMDD-HHMMSS>_<身份>.png    可选，当前主窗口截图
文件名带时间与身份，多人同时提交互不影响；JSON 先写临时文件再原子替换。
"""
import json
import os
import platform
import re
import socket
from datetime import datetime
from pathlib import Path

BUG_DIR_NAME = "bug反馈"
KINDS = ["界面显示", "计数统计", "交付/领取", "登录/账号", "其它"]

_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def who_label(role: str, name: str) -> str:
    """身份展示：号主张三 / 剪辑师李四 / 未登录。"""
    nm = (name or "").strip()
    rl = {"owner": "号主", "editor": "剪辑师"}.get((role or "").strip(), "")
    s = (rl + nm).strip()
    return s or "未登录"


def _safe_part(text: str, default: str = "未登录", max_len: int = 24) -> str:
    s = _BAD_NAME_CHARS.sub("_", str(text or "")).strip().strip(" .")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    return s or default


def bug_dir(shared_root) -> Path:
    return Path(shared_root) / "_系统" / BUG_DIR_NAME


def _write_atomic(path: Path, data: bytes):
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(str(tmp), str(path))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise


def save_report(shared_root, description: str, kind: str = "其它", role: str = "", name: str = "",
                page: str = "", version: str = "", screenshot_png: bytes = None, now: datetime = None) -> dict:
    """保存一条 Bug 反馈到共享盘。成功返回 {ok, id, path, screenshot}，失败返回 {ok: False, error}。"""
    desc = (description or "").strip()
    if not desc:
        return {"ok": False, "error": "请填写问题描述"}
    root_s = str(shared_root or "").strip()
    if not root_s:
        return {"ok": False, "error": "还没有设置共享盘路径（请到 设置 里配置共享盘根目录）"}
    root = Path(root_s)
    if not root.is_dir():
        return {"ok": False, "error": f"共享盘目录不可用：{root_s}"}
    png_written = None
    try:
        d = bug_dir(root)
        d.mkdir(parents=True, exist_ok=True)
        now = now or datetime.now()
        ts = now.strftime("%Y%m%d-%H%M%S")
        who = who_label(role, name)
        safe_who = _safe_part(who)
        base = f"Bug_{ts}_{safe_who}"
        n = 1
        while (d / (base + ".json")).exists() or (d / (base + ".png")).exists():
            n += 1
            base = f"Bug_{ts}_{safe_who}_{n}"
        rid = base[4:] if base.startswith("Bug_") else base  # 例：20261222-161530_号主张三
        png_name = ""
        if screenshot_png:
            png_name = base + ".png"
            png_written = d / png_name
            _write_atomic(png_written, bytes(screenshot_png))
        try:
            host = socket.gethostname() or platform.node() or ""
        except Exception:
            host = platform.node() or ""
        try:
            os_name = platform.platform()
        except Exception:
            os_name = ""
        payload = {
            "id": rid,
            "time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "appVersion": str(version or ""),
            "role": str(role or ""),
            "name": str(name or ""),
            "who": who,
            "page": str(page or ""),
            "kind": str(kind or "其它"),
            "description": desc,
            "host": host,
            "os": os_name,
            "screenshot": png_name,
            "status": "open",
            "note": "",
        }
        jpath = d / (base + ".json")
        _write_atomic(jpath, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
        return {"ok": True, "id": rid, "path": str(jpath),
                "screenshot": str(png_written) if png_written else ""}
    except Exception as e:
        try:
            if png_written is not None and png_written.exists():
                png_written.unlink()
        except Exception:
            pass
        return {"ok": False, "error": f"写入共享盘失败：{e}"}


def list_reports(shared_root) -> list:
    """读取共享盘全部 Bug 反馈（按时间倒序）。损坏文件自动跳过。"""
    d = bug_dir(shared_root)
    out = []
    if not d.is_dir():
        return out
    try:
        files = sorted(d.glob("*.json"), reverse=True)
    except Exception:
        return out
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data["_path"] = str(p)
                out.append(data)
        except Exception:
            continue
    out.sort(key=lambda x: (str(x.get("time") or ""), str(x.get("id") or "")), reverse=True)
    return out


def find_report(shared_root, key: str):
    """按编号 / 文件名片段查找一条反馈，返回 dict 或 None（优先精确匹配，其次子串）。"""
    key = str(key or "").strip()
    if not key:
        return None
    reports = list_reports(shared_root)
    for r in reports:
        if str(r.get("id") or "") == key or Path(str(r.get("_path") or "")).stem == f"Bug_{key}":
            return r
    for r in reports:
        rid = str(r.get("id") or "")
        p = str(r.get("_path") or "")
        if key in rid or key in Path(p).stem:
            return r
    return None


def update_report(shared_root, key: str, status: str = None, note: str = None):
    """更新某条反馈的 status / note（如 fixed + 修复说明）。找不到返回 None。"""
    r = find_report(shared_root, key)
    if not r:
        return None
    p = Path(r.pop("_path"))
    if status:
        r["status"] = str(status)
    if note is not None:
        r["note"] = str(note)
    r["updatedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _write_atomic(p, json.dumps(r, ensure_ascii=False, indent=2).encode("utf-8"))
    r["_path"] = str(p)
    return r
