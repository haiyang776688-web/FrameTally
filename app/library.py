# -*- coding: utf-8 -*-
"""任务大厅：扫描共享盘任务包、改名领取、复制到本地工作目录。"""
import hashlib
import json
import os
import re
import shutil
import struct
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import naming
from media import VIDEO_EXTS, AUDIO_EXTS, IMAGE_EXTS, human_size, probe_duration
from store import _read_json

SKIP_NAMES = {"Thumbs.db", "thumbs.db", "desktop.ini", ".DS_Store", ".meowload"}
# path -> (mtime_ns, size, target Path|None)
_LNK_CACHE = {}
_GROUP_SCAN_CACHE = {}
_GROUP_SCAN_LOCK = threading.Lock()
_GROUP_SCAN_BG = set()          # 正在后台刷新的缓存键（避免重复起线程）
_GROUP_SCAN_GEN = 0             # 任务写操作清缓存时 +1；后台刷新线程发现代数变了就丢弃结果
_GROUP_DISK_VER = 1
_GROUP_DISK_MAX_AGE = 7 * 24 * 3600.0   # 落盘缓存最长沿用 7 天


def _group_cache_dir() -> Path:
    """客群扫描缓存目录（本机 data/cache/group_scan，只写本机、不写共享盘）。"""
    try:
        from config import data_dir
        return Path(data_dir()) / "cache" / "group_scan"
    except Exception:
        import tempfile
        return Path(tempfile.gettempdir()) / "deliver_app_cache" / "group_scan"


def _group_cache_file(root_key: str, owner: str) -> Path:
    h = hashlib.sha1(f"{root_key}|{owner or ''}".encode("utf-8", errors="ignore")).hexdigest()[:16]
    return _group_cache_dir() / f"gs_{h}.json"


def _load_group_disk_cache(root_key: str, owner: str):
    """读取本机落盘的客群扫描缓存；返回 (rows, saved_ts) 或 (None, 0.0)。"""
    p = _group_cache_file(root_key, owner)
    try:
        st = p.stat()
        if time.time() - st.st_mtime > _GROUP_DISK_MAX_AGE:
            return None, 0.0
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("v") != _GROUP_DISK_VER:
            return None, 0.0
        if data.get("root") != root_key or data.get("owner") != (owner or ""):
            return None, 0.0
        rows = data.get("rows")
        if not isinstance(rows, list):
            return None, 0.0
        return rows, float(data.get("savedAt") or st.st_mtime)
    except Exception:
        return None, 0.0


def _save_group_disk_cache(root_key: str, owner: str, rows: list):
    try:
        p = _group_cache_file(root_key, owner)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"v": _GROUP_DISK_VER, "root": root_key, "owner": owner or "",
                                   "savedAt": time.time(), "rows": rows}, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(p))
    except Exception:
        pass


def _lnk_cstr(b: bytes, off: int, unicode_: bool) -> str:
    """读取 .lnk 里的以 \\0 结尾字符串（ANSI/GBK 或 UTF-16LE），越界返回空串。"""
    if not off or off <= 0 or off >= len(b):
        return ""
    try:
        if unicode_:
            end = off
            while end + 1 < len(b) and b[end:end + 2] != b"\x00\x00":
                end += 2
            return b[off:end].decode("utf-16-le", "ignore")
        end = b.find(b"\x00", off)
        if end < 0:
            end = len(b)
        return b[off:end].decode("gbk", "ignore")
    except Exception:
        return ""


def _lnk_binary_candidates(path: Path):
    """解析 .lnk 的 LinkInfo：返回可能的目标路径字符串列表（本地路径或 网络设备/名称+后缀）。

    有些快捷方式（尤其指向网络盘 Z: 的文件夹快捷方式）只存设备名/网络名 + 公共路径后缀，
    WScript.Shell 的 TargetPath 会取不到；这里直接读二进制补齐。
    """
    out = []
    try:
        b = path.read_bytes()
    except OSError:
        return out
    if len(b) < 0x4C:
        return out
    try:
        if struct.unpack_from("<I", b, 0)[0] != 0x4C:
            return out
        flags = struct.unpack_from("<I", b, 20)[0]
        p = 0x4C
        if flags & 0x1:  # HasLinkTargetIDList
            idsz = struct.unpack_from("<H", b, p)[0]
            p += 2 + idsz
        if not (flags & 0x2) or p + 0x1C > len(b):  # HasLinkInfo
            return out
        li = p
        lisize, lihsize, liflags, _voloff, lbpoff, cnrloff, cpsuffoff = struct.unpack_from("<7I", b, li)
        if lisize <= 0 or li + lisize > len(b):
            return out
        lbp = ""
        suffix = ""
        if cpsuffoff:
            suffix = _lnk_cstr(b, li + cpsuffoff, bool(liflags & 1))
        if lihsize >= 0x24 and li + 0x24 <= len(b):
            # Unicode 版本偏移（LocalBasePathOffsetUnicode / CommonPathSuffixOffsetUnicode）
            u_lbp, u_suf = struct.unpack_from("<2I", b, li + 0x1C)
            if u_suf:
                s2 = _lnk_cstr(b, li + u_suf, True)
                if s2:
                    suffix = s2
            if u_lbp:
                s2 = _lnk_cstr(b, li + u_lbp, True)
                if s2:
                    lbp = s2
        if not lbp and lbpoff:
            lbp = _lnk_cstr(b, li + lbpoff, False)
        net_name = ""
        dev_name = ""
        if cnrloff:
            c = li + cnrloff
            if c + 0x14 <= len(b):
                _cs, cflags, netoff, devoff, _prov = struct.unpack_from("<5I", b, c)
                netoff_u = devoff_u = 0
                if cflags & 0x80 and c + 0x1C <= len(b):
                    netoff_u, devoff_u = struct.unpack_from("<2I", b, c + 0x14)
                if netoff_u:
                    net_name = _lnk_cstr(b, c + netoff_u, True)
                if not net_name and netoff:
                    net_name = _lnk_cstr(b, c + netoff, False)
                if devoff_u:
                    dev_name = _lnk_cstr(b, c + devoff_u, True)
                if not dev_name and devoff:
                    dev_name = _lnk_cstr(b, c + devoff, False)
        suf = (suffix or "").lstrip("\\/")

        def _join(base: str, tail: str) -> str:
            base = (base or "").strip()
            if not base:
                return ""
            if re.fullmatch(r"[A-Za-z]:", base):  # 只有盘符 "Z:" -> "Z:\"
                base += "\\"
            if not tail:
                return base
            return base.rstrip("\\/") + "\\" + tail

        # 优先映射盘设备名（Z:\... 本地可访问），其次网络名 UNC，最后本地路径
        if dev_name:
            cand = _join(dev_name, suf)
            if cand:
                out.append(cand)
        if lbp:
            cand = _join(lbp, suf)
            if cand:
                out.append(cand)
        if net_name:
            cand = _join(net_name, suf)
            if cand:
                out.append(cand)
    except Exception:
        pass
    return out


def _lnk_idlist_candidate(path: Path) -> str:
    """兜底：用 Shell 的 SHGetPathFromIDListW 解析快捷方式里保存的 IDList（Unicode，最准）。"""
    try:
        import ctypes
        b = path.read_bytes()
        if len(b) < 0x4C or struct.unpack_from("<I", b, 0)[0] != 0x4C:
            return ""
        flags = struct.unpack_from("<I", b, 20)[0]
        if not (flags & 0x1):
            return ""
        pos = 0x4C
        size = struct.unpack_from("<H", b, pos)[0]
        if size < 2 or pos + 2 + size > len(b):
            return ""
        raw = b[pos + 2: pos + 2 + size]
        buf = ctypes.create_string_buffer(raw, len(raw))
        out = ctypes.create_unicode_buffer(1024)
        fn = ctypes.windll.shell32.SHGetPathFromIDListW
        fn.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        fn.restype = ctypes.c_int
        if fn(ctypes.cast(buf, ctypes.c_void_p), out):
            return out.value or ""
    except Exception:
        pass
    return ""


def _fix_lnk_wildcards(p: Path) -> Path:
    """ANSI 后缀把 emoji（如 ➕）存成 '?'：逐段按实际目录名通配匹配修复。"""
    s = str(p)
    if "?" not in s:
        return p
    try:
        parts = Path(s).parts
        if not parts:
            return p
        cur = Path(parts[0])
        for part in parts[1:]:
            if "?" in part:
                try:
                    names = [q.name for q in cur.iterdir()]
                except OSError:
                    return p
                rx = re.compile("^" + "".join("." if ch == "?" else re.escape(ch) for ch in part) + "$")
                cands = sorted(n for n in names if rx.match(n))
                if not cands:
                    return p
                pick = cands[0]
                for n in cands:
                    if (cur / n).is_dir():
                        pick = n
                        break
                part = pick
            cur = cur / part
        return cur
    except Exception:
        return p


def resolve_lnk(path) -> Path | None:
    """解析 .lnk 快捷方式指向的路径（文件或目录）。

    1) 先试 WScript.Shell（普通快捷方式）；
    2) 取不到时直接解析 .lnk 二进制的 LinkInfo（设备名/网络名/本地路径 + 公共后缀），
       兼容“只有 Z: + 相对后缀”的文件夹快捷方式；'?' 按实际目录名通配修复；
    3) 再兜底用 IDList（SHGetPathFromIDListW）解析。
    多个候选取第一个存在的；都不存在时返回首个候选（供界面显示“目标缺失”）。
    """
    p = str(path)
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    hit = _LNK_CACHE.get(p)
    if hit is not None and hit[0] == sig:
        return hit[1]
    cands = []
    # 1) WScript.Shell
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        tp = ""
        try:
            sh = None
            sc = None
            try:
                sh = win32com.client.Dispatch("WScript.Shell")
                sc = sh.CreateShortcut(p)
                tp = (sc.TargetPath or "").strip()
            finally:
                # 重要：必须在 CoUninitialize 之前释放全部 COM 对象引用。
                # 否则线程撤销 COM 公寓后再析构 sh/sc → 释放已失效的 IUnknown →
                # "Win32 exception occurred releasing IUnknown" / 访问违例（后台扫描任务时偶发闪退）。
                sc = None
                sh = None
        finally:
            pythoncom.CoUninitialize()
        if tp:
            cands.append(Path(os.path.expandvars(tp)))
    except Exception:
        pass
    # 2) 二进制 LinkInfo
    try:
        for c in _lnk_binary_candidates(Path(p)):
            if c and c not in [str(x) for x in cands]:
                cands.append(Path(os.path.expandvars(c)))
    except Exception:
        pass
    result = None
    first = None
    for c in cands:
        c2 = _fix_lnk_wildcards(c)
        if first is None:
            first = c2
        try:
            if c2.exists():
                result = c2
                break
        except OSError:
            pass
    # 3) IDList 兜底
    if result is None:
        try:
            ic = _lnk_idlist_candidate(Path(p))
            if ic:
                c2 = _fix_lnk_wildcards(Path(ic))
                if c2.exists():
                    result = c2
                elif first is None:
                    first = c2
        except Exception:
            pass
    if result is None:
        result = first
    _LNK_CACHE[p] = (sig, result)
    return result


def _iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_NAMES and not d.startswith(".")]
        for fn in filenames:
            if fn in SKIP_NAMES or fn.startswith(".") or fn.startswith("~$"):
                continue
            yield Path(dirpath) / fn


def count_media(root: Path):
    """递归统计 (视频数, 视频总字节, 图片数, 音频数)。"""
    if not root or not Path(root).exists():
        return 0, 0, 0, 0
    if root.is_file():
        ext = root.suffix.lower()
        if ext in VIDEO_EXTS:
            try:
                return 1, root.stat().st_size, 0, 0
            except OSError:
                return 1, 0, 0, 0
        return 0, 0, 0, 0
    vc = vb = ic = ac = 0
    for f in _iter_files(root):
        ext = f.suffix.lower()
        if ext in VIDEO_EXTS:
            vc += 1
            try:
                vb += f.stat().st_size
            except OSError:
                pass
        elif ext in IMAGE_EXTS:
            ic += 1
        elif ext in AUDIO_EXTS:
            ac += 1
    return vc, vb, ic, ac


def date_str_to_iso(ds: str, ref: date | None = None) -> str:
    """'10.13' -> '2026-10-13'（年份取参考年）。"""
    ref = ref or date.today()
    try:
        m, d = [int(x) for x in str(ds).split(".")[:2]]
        return date(ref.year, m, d).isoformat()
    except Exception:
        return ref.isoformat()


_MONTH_NAME_RES = (
    re.compile(r"^(?:\d{4}\s*年\s*)?(\d{1,2})\s*月(?:份)?$"),
    re.compile(r"^\d{4}\s*[-_.年]\s*(\d{1,2})\s*月?$"),
)
_CN_MONTHS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}


def _month_from_name(name: str):
    """'12月' / '12月份' / '2026年12月' / '2026-12' / '十二月' -> 12，识别不了返回 None。"""
    s = str(name).strip()
    if s.lower().endswith(".lnk"):
        s = s[:-4].strip()
    for rx in _MONTH_NAME_RES:
        m = rx.fullmatch(s)
        if m:
            mm = int(m.group(1))
            if 1 <= mm <= 12:
                return mm
    # 中文月份：十一月 / 十二月份 / 2026年十二月
    t = re.sub(r"^\d{4}\s*年\s*", "", s).strip()
    if t.endswith("月份"):
        t = t[:-2].strip()
    elif t.endswith("月"):
        t = t[:-1].strip()
    else:
        return None
    return _CN_MONTHS.get(t)


def _day_from_name(name: str):
    """'1221' / '12.21' / '12-21' / '12月21日' / '2026-12-21' -> (月, 日, 年或None)。"""
    s = str(name).strip()
    if s.lower().endswith(".lnk"):
        s = s[:-4].strip()
    m = re.fullmatch(r"(\d{4})\s*[-_.年]\s*(\d{1,2})\s*[-_.月]\s*(\d{1,2})\s*[日号]?", s)
    if m:
        y, mm, dd = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return mm, dd, y
    m = re.fullmatch(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", s)
    if m:
        mm, dd = int(m.group(1)), int(m.group(2))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return mm, dd, None
    m = re.fullmatch(r"(\d{1,2})\s*[.\-_/]\s*(\d{1,2})\s*日?", s)
    if m:
        mm, dd = int(m.group(1)), int(m.group(2))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return mm, dd, None
    if s.isdigit():
        if len(s) == 8:
            y, mm, dd = int(s[:4]), int(s[4:6]), int(s[6:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return mm, dd, y
        if len(s) == 4:
            mm, dd = int(s[:2]), int(s[2:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return mm, dd, None
        if len(s) == 3:
            mm, dd = int(s[:1]), int(s[1:])
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return mm, dd, None
    return None


def _dir_target(p: Path):
    """目录或指向目录的快捷方式 -> 目录 Path；否则 None。"""
    try:
        if p.is_dir():
            return p
    except OSError:
        return None
    try:
        if p.is_file() and p.name.lower().endswith(".lnk"):
            t = resolve_lnk(p)
            if t and t.is_dir():
                return t
    except OSError:
        pass
    return None


def _iter_month_dirs(owner_root: Path):
    out = []
    try:
        entries = list(owner_root.iterdir())
    except OSError:
        return out
    for ep in entries:
        mm = _month_from_name(ep.name)
        if mm is None:
            continue
        t = _dir_target(ep)
        if t is not None:
            out.append({"name": ep.name, "month": mm, "path": t})
    out.sort(key=lambda x: (x["month"], x["name"]))
    return out


def _iter_day_dirs(month_dir: Path):
    out = []
    try:
        entries = list(month_dir.iterdir())
    except OSError:
        return out
    for ep in entries:
        parsed = _day_from_name(ep.name)
        if not parsed:
            continue
        t = _dir_target(ep)
        if t is None:
            continue
        out.append({"name": ep.name, "month": parsed[0], "day": parsed[1], "year": parsed[2], "path": t})
    out.sort(key=lambda x: (x["month"], x["day"], x["name"]))
    return out


def _month_dir(owner_root: Path, month: int) -> Path | None:
    # 优先常见写法：11月 / 11月.lnk
    for name in (f"{month}月", f"{month:02d}月"):
        for cand in (owner_root / name, owner_root / (name + ".lnk")):
            t = _dir_target(cand)
            if t is not None:
                return t
    # 放宽：11月份 / 2026年11月 / 2026-11 等
    for m in _iter_month_dirs(owner_root):
        if m["month"] == month:
            return m["path"]
    return None


def _day_dirs(month_dir: Path, dt: date):
    for name in (
        f"{dt.month}{dt.day:02d}", f"{dt.month:02d}{dt.day:02d}",
        f"{dt.month}.{dt.day}", f"{dt.month}.{dt.day:02d}",
        f"{dt.month}-{dt.day:02d}", f"{dt.month}月{dt.day}日",
    ):
        t = _dir_target(month_dir / name)
        if t is not None:
            return t
    for d in _iter_day_dirs(month_dir):
        if d["month"] == dt.month and d["day"] == dt.day and (d["year"] is None or d["year"] == dt.year):
            return d["path"]
    return None


def task_key(owner: str, date_dir: str, base_name: str) -> str:
    raw = f"{owner}|{date_dir}|{base_name}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


# ---------------- 重复文件夹（同客群同日多个同名/仅括号不同的文件夹）独立 task_key 支持（v2.0.2）
# 背景：task_key 只由 号主|日期目录|去括号基础名 决定。两个文件夹如「（甲）12.11示例客户群…」和新建的
# 「12.11示例客户群…」可以同目录共存，但去括号后基础名相同 → 算出同一个 task_key → 共用同一个领取记录
# 文件，后来者领取会把前者的记录覆盖（标签/本地路径丢失、加标签报“任务已被他人领取”）。
# 解决：扫描时同组重复项里保留一个用原 key，其余加稳定后缀「~8位」（文件夹 inode/创建时间，改名不变）。

def _folder_id(p) -> str:
    """文件夹稳定标识（改名不变）：优先 NTFS 文件索引 st_ino，取不到再用创建时间 st_ctime_ns。"""
    try:
        st = os.stat(str(p))
        ino = int(getattr(st, "st_ino", 0) or 0)
        if ino:
            raw = f"ino:{ino}"
        else:
            raw = f"ct:{getattr(st, 'st_ctime_ns', 0)}"
    except Exception:
        raw = str(p)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def _key_split_dup(key: str):
    """拆出 task_key 的重复文件夹后缀：'<base>~<id>' -> ('<base>', '<id>')。"""
    k = str(key or "")
    if "~" in k:
        a, b = k.split("~", 1)
        return a, b
    return k, ""


def key_carry_dup(old_key: str, new_base_key: str) -> str:
    """移动/重命名/加急等重算 task_key 时保留原 key 的重复文件夹后缀（避免与同名文件夹再撞键）。"""
    _b, suf = _key_split_dup(old_key)
    return f"{new_base_key}~{suf}" if suf else new_base_key


def _claim_rec_matches(rec, name: str) -> bool:
    """领取记录是否对应当前文件夹名：优先 newName/currentName；originalName 只认未领取/已放弃的旧记录，
    避免把同基础名另一个（已领取的）文件夹的记录错配给未领取的文件夹。"""
    if not isinstance(rec, dict) or not name:
        return True
    cur = [str(rec.get(k) or "") for k in ("newName", "currentName")]
    if name in cur:
        return True
    orig = str(rec.get("originalName") or "")
    if not orig:
        return not any(cur)   # 记录没有任何名字信息（极简/旧记录）→ 视为匹配
    if orig != name:
        return False
    if rec.get("claimedBy") and rec.get("status") != "released":
        return False
    return True


def _resolve_claim_key(shared, key: str, new_name: str, parent_dir, new_path, orig_name: str = "") -> str:
    """领取/指派写记录前的 key 防撞：同 key 已被另一个仍在盘上的文件夹的活跃记录占用时，
    给本文件夹分配带稳定后缀的独立 key（~8位），绝不覆盖对方记录。"""
    k = str(key or "")
    if not k or "~" in k:
        return k
    try:
        ex = _read_json(shared.claim_path(k), None)
    except Exception:
        ex = None
    if not (isinstance(ex, dict) and ex.get("claimedBy")):
        return k
    ex_name = str(ex.get("newName") or ex.get("currentName") or "")
    if not ex_name or ex_name in (new_name, orig_name):
        return k
    try:
        if not (Path(parent_dir) / ex_name).exists():
            return k
    except Exception:
        return k
    fid = _folder_id(new_path if new_path is not None else parent_dir)
    cand = f"{k}~{fid}"
    n = 2
    while True:
        try:
            r2 = _read_json(shared.claim_path(cand), None)
        except Exception:
            r2 = None
        if not isinstance(r2, dict):
            return cand
        if _claim_rec_matches(r2, new_name):
            return cand
        cand = f"{k}~{fid}{n}"
        n += 1


def _resolve_group_for_info(shared, owner, info, groups=None):
    """把任务解析出的候选群键解析成 groups.json 实际使用的客户群键（复购归并 / 兼容旧键）。"""
    gk = (info.get("group_key") or "").strip()
    if not gk:
        return ""
    try:
        started_on = date_str_to_iso(info.get("date_str", ""))
        if groups is None:
            return shared.resolve_group_key(owner, gk, info.get("group_name", ""),
                                            bool(info.get("is_repurchase")), started_on)
        return naming.resolve_group_key(groups, owner, gk, info.get("group_name", ""),
                                        bool(info.get("is_repurchase")), started_on)
    except Exception:
        return gk


def scan_tasks(shared, cfg, days_back: int = 0, progress_cb=None, dates=None):
    """扫描共享盘中所有号主的任务包。

    days_back=0 只看今天，6 = 今天及之前 6 天。
    dates: 指定日期列表（date 或 'YYYY-MM-DD'），给定时忽略 days_back，
           用于查看明天 / 过去某天 / 任意指定日期。
    返回 list[dict]，按未领取优先、名称排序。
    """
    accts = shared.load_accounts()
    owners = accts.get("owners", [])
    editors = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
    owner_names = [o.get("name", "") for o in owners if o.get("name")]
    try:
        groups_snap = shared.load_groups().get("groups", {})
    except Exception:
        groups_snap = {}
    today = date.today()
    if dates:
        target_dates = []
        for d in dates:
            if isinstance(d, datetime):
                d = d.date()
            elif isinstance(d, str):
                d = date.fromisoformat(d)
            if d not in target_dates:
                target_dates.append(d)
    else:
        target_dates = [today - timedelta(days=back) for back in range(days_back + 1)]
    items = []
    for oi, o in enumerate(owners):
        oname = o.get("name", "")
        oroot = shared.owner_root(oname)
        if not oroot.is_dir():
            continue
        for dt in target_dates:
            mdir = _month_dir(oroot, dt.month)
            if mdir is not None:
                ddir = _day_dirs(mdir, dt)
                month_name = mdir.name
            else:
                # 兼容：日期目录直接放在号主根下（如 D:\交付盘\张三\12.20\任务包，无月份层）
                ddir = _day_dirs(oroot, dt)
                month_name = ""
            if not ddir:
                continue
            try:
                entries = list(ddir.iterdir())
            except OSError:
                continue
            for ep in entries:
                raw = ep.name
                if raw in SKIP_NAMES or raw.startswith("_") or raw.startswith("."):
                    continue
                is_lnk = ep.is_file() and raw.lower().endswith(".lnk")
                if not ep.is_dir() and not is_lnk:
                    continue
                if is_lnk:
                    real = resolve_lnk(ep)
                else:
                    real = ep
                info = naming.analyze(raw, editors=editors, owners=owner_names)
                claimed_by = info["claimer"] if info["bracket_kind"] in ("editor", "owner") else ""
                tk = task_key(oname, ddir.name, info["base_name"])
                items.append({
                    "owner": oname,
                    "date": dt.isoformat(),
                    "date_label": f"{dt.month}月{dt.day}日",
                    "date_dir": ddir.name,
                    "month_dir": month_name,
                    "name": raw,
                    "path": str(ep),
                    "is_lnk": is_lnk,
                    "real_path": str(real) if real else "",
                    "real_exists": bool(real and real.exists()),
                    "base_name": info["base_name"],
                    "bracket": info["bracket"],
                    "bracket_kind": info["bracket_kind"],
                    "claimed_by": claimed_by,
                    "status_tag": info["status_tag"],
                    "urgent": bool(info.get("urgent")),
                    "group_key": _resolve_group_for_info(shared, oname, info, groups_snap),
                    "group_name": info.get("group_name", ""),
                    "is_repurchase": info["is_repurchase"],
                    "date_str": info["date_str"],
                    "period": info["period"],
                    "tier_hint": info["tier_hint"],
                    "task_key": tk,
                    "analysis": info,
                })
            if progress_cb:
                progress_cb(oi, f"扫描 {oname} {dt.month}月{dt.day}日 …")
    # v2.0.2：同一 (号主, 日期目录, 基础名) 出现多个文件夹（如「（甲）12.11示例客户群…」与新建「12.11示例客户群…」）时，
    # 它们的 task_key 相同、会共用同一个领取记录：保留一个用原 key（优先已有领取记录且记录名 == 该文件夹名），
    # 其余加稳定后缀「~8位」（文件夹 inode/创建时间，改名不变），各自独立记录、互不覆盖。
    by_tk = {}
    for it in items:
        by_tk.setdefault(it["task_key"], []).append(it)
    for tk, grp in by_tk.items():
        if len(grp) < 2:
            continue
        keeper = None
        try:
            rec = _read_json(shared.claim_path(tk), None)
        except Exception:
            rec = None
        if isinstance(rec, dict):
            rn = str(rec.get("newName") or rec.get("currentName") or "")
            for it in grp:
                if rn and it["name"] == rn:
                    keeper = it
                    break
        if keeper is None:
            keeper = sorted(grp, key=lambda x: x["name"])[0]
        used_k = {keeper["task_key"]}
        for it in grp:
            if it is keeper:
                continue
            fid = _folder_id(it.get("path") or "")
            nk = f"{tk}~{fid}"
            n = 2
            while nk in used_k:
                nk = f"{tk}~{fid}{n}"
                n += 1
            used_k.add(nk)
            it["task_key"] = nk
            it["task_key_base"] = tk
        keeper["task_key_base"] = tk
    items.sort(key=lambda x: (bool(x["claimed_by"]), x["date"] == today, x["owner"], x["name"]))
    return items


def _scan_groups_raw(shared, owner: str = "") -> list:
    """真正扫描共享盘任务目录（网络 I/O）：返回原始客群行列表（含 _claimer / _bk 辅助字段）。"""
    accts = shared.load_accounts()
    owners = accts.get("owners", [])
    editors = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
    owner_names = [o.get("name", "") for o in owners if o.get("name")]
    try:
        groups_snap = shared.load_groups().get("groups", {})
    except Exception:
        groups_snap = {}
    found_raw = []
    for o in owners:
        oname = o.get("name", "")
        if owner and oname != owner:
            continue
        oroot = shared.owner_root(oname)
        if not oroot.is_dir():
            continue
        day_dirs = []
        seen_paths = set()
        for m in _iter_month_dirs(oroot):
            for dd in _iter_day_dirs(m["path"]):
                key = str(Path(dd["path"]))
                if key not in seen_paths:
                    seen_paths.add(key)
                    day_dirs.append(dd)
        # 兼容无月份层（如 D:\交付盘\张三\12.20\任务包）
        for dd in _iter_day_dirs(oroot):
            key = str(Path(dd["path"]))
            if key not in seen_paths:
                seen_paths.add(key)
                day_dirs.append(dd)
        for dd in day_dirs:
            try:
                entries = list(Path(dd["path"]).iterdir())
                dir_mt = Path(dd["path"]).stat().st_mtime
            except OSError:
                continue
            for ep in entries:
                raw = ep.name
                if raw in SKIP_NAMES or raw.startswith("_") or raw.startswith("."):
                    continue
                try:
                    is_lnk = ep.is_file() and raw.lower().endswith(".lnk")
                    if not ep.is_dir() and not is_lnk:
                        continue
                except OSError:
                    continue
                info = naming.analyze(raw, editors=editors, owners=owner_names)
                gk = _resolve_group_for_info(shared, oname, info, groups_snap)
                if not gk:
                    continue
                # 共享盘里「当日手动领取」：括号是领取人本人，且任务目录/快捷方式当天被改名修改
                # （或日期目录本身就是今天）。用于交付页优先展示手动领取任务的客群。
                try:
                    ep_mt = ep.stat().st_mtime
                except OSError:
                    ep_mt = 0.0
                claimed_today = False
                try:
                    _td = date.today()
                    for _mt in (ep_mt, dir_mt):
                        if _mt and datetime.fromtimestamp(_mt).date() == _td:
                            claimed_today = True
                            break
                except Exception:
                    claimed_today = False
                found_raw.append({
                    "groupKey": gk,
                    "groupName": (info.get("group_name") or gk).strip(),
                    "owner": oname,
                    "month": dd.get("month") or 0,
                    "day": dd.get("day") or 0,
                    "dateDir": dd.get("name") or "",
                    "baseName": info.get("base_name") or "",
                    "claimedToday": claimed_today,
                    "_claimer": info.get("claimer") or "",
                    "_bk": info.get("bracket_kind") or "",
                })
    return found_raw


def _group_scan_bg_refresh(shared, ck, root_key: str, owner: str, gen: int):
    """后台线程刷新过期缓存（不阻塞调用方）；期间若有任务写操作清了缓存则丢弃结果。"""
    try:
        rows = _scan_groups_raw(shared, owner)
        with _GROUP_SCAN_LOCK:
            if gen != _GROUP_SCAN_GEN:
                return
            _GROUP_SCAN_CACHE[ck] = (time.time(), rows)
        _save_group_disk_cache(root_key, owner, rows)
    except Exception:
        pass
    finally:
        with _GROUP_SCAN_LOCK:
            if gen == _GROUP_SCAN_GEN:
                _GROUP_SCAN_BG.discard(ck)


def scan_groups(shared, owner: str = "", editor: str = "", ttl: float = 30.0, keep_all: bool = False):
    """从共享盘任务目录名里收集客户群（用于交付页客户群候选兜底）。

    owner: 限定号主；editor: 给定时只收集“括号领取人 == 该剪辑师”的任务（兼容系统上线前
           手工命名/未走领取记录的任务）。返回 list[dict]：groupKey/groupName/owner/month/day/dateDir/baseName，
    按 (月, 日) 倒序（最近在前）、按 (owner, groupKey) 去重。
    keep_all=True：不去重，返回全部任务目录（同一归并键可能有多个期次目录，如 12.5/12.11 示例客户群），
    调用方自行按需挑选（缓存复用同一次扫描，不额外扫盘）。

    缓存分三层：
    - 进程内存（ttl 秒内直接命中，原来的行为）；
    - 本机磁盘落盘缓存（data/cache/group_scan，冷启动/重启后先用上次结果立即返回，不扫共享盘；
      若落盘结果已过期，则同时起后台线程重扫共享盘，下次调用即为最新——冷启动先用缓存再后台更新）；
    - 都没有时才同步扫共享盘。ttl=0 强制同步重扫；任务改名/移动/删除等写操作会清掉内存+落盘缓存。
    """
    try:
        root_key = str(Path(shared.root).resolve())
    except Exception:
        root_key = str(shared.root)
    owner = owner or ""
    ck = (root_key, owner)
    now = time.time()
    found_raw = None
    spawn_bg = False
    gen_now = 0
    with _GROUP_SCAN_LOCK:
        hit = _GROUP_SCAN_CACHE.get(ck) if ttl and ttl > 0 else None
        if hit is not None and (now - hit[0]) <= ttl:
            found_raw = hit[1]
    if found_raw is None and ttl and ttl > 0:
        rows, saved_ts = _load_group_disk_cache(root_key, owner)
        if rows is not None:
            found_raw = rows
            fresh_enough = (now - saved_ts) <= ttl
            with _GROUP_SCAN_LOCK:
                # 内存时间记“本次命中时刻”：同一轮里紧接着的 keep_all=True 第二次调用直接命中内存，
                # 不再重复读盘解析同一份缓存；过期时仍由下面的后台线程负责重扫并刷新内存/落盘。
                _GROUP_SCAN_CACHE[ck] = (now, rows)
                if not fresh_enough and ck not in _GROUP_SCAN_BG:
                    _GROUP_SCAN_BG.add(ck)
                    gen_now = _GROUP_SCAN_GEN
                    spawn_bg = True
    if found_raw is None:
        gen_now = _GROUP_SCAN_GEN
        found_raw = _scan_groups_raw(shared, owner)
        with _GROUP_SCAN_LOCK:
            if gen_now == _GROUP_SCAN_GEN:
                _GROUP_SCAN_CACHE[ck] = (time.time(), found_raw)
        if gen_now == _GROUP_SCAN_GEN:
            _save_group_disk_cache(root_key, owner, found_raw)
    elif spawn_bg:
        try:
            threading.Thread(target=_group_scan_bg_refresh,
                             args=(shared, ck, root_key, owner, gen_now),
                             name="GroupScanRefresh", daemon=True).start()
        except Exception:
            with _GROUP_SCAN_LOCK:
                _GROUP_SCAN_BG.discard(ck)
    if editor:
        found = [x for x in found_raw
                 if x.get("_bk") in ("editor", "owner") and x.get("_claimer") == editor]
    else:
        found = list(found_raw)
    found.sort(key=lambda x: (x.get("month") or 0, x.get("day") or 0), reverse=True)
    out = []
    seen = set()
    for x in found:
        k = (x["owner"], x["groupKey"])
        if not keep_all and k in seen:
            continue
        seen.add(k)
        out.append({k2: x.get(k2) for k2 in ("groupKey", "groupName", "owner", "month", "day",
                                             "dateDir", "baseName", "claimedToday")})
    return out


def invalidate_group_scan():
    """任务改名/移动/删除等操作后清掉客户群扫描缓存（内存 + 本机落盘，下次重新扫描）。"""
    global _GROUP_SCAN_GEN
    with _GROUP_SCAN_LOCK:
        _GROUP_SCAN_GEN += 1
        _GROUP_SCAN_CACHE.clear()
        _GROUP_SCAN_BG.clear()
    try:
        for p in _group_cache_dir().glob("gs_*.json"):
            try:
                p.unlink()
            except OSError:
                pass
    except Exception:
        pass


class CopyCancelled(Exception):
    """复制素材到本地时被用户手动中断。"""


def _remove_partial_dst(dst: Path, was_dir: bool):
    """清理中断/失败留下的半成品（只删本次写入的目标路径）。"""
    try:
        if was_dir:
            shutil.rmtree(dst, ignore_errors=True)
        elif dst.exists():
            dst.unlink()
    except Exception:
        pass


def copy_tree_with_progress(src: Path, dst: Path, overwrite: bool = True, progress_cb=None,
                            cancel_event=None):
    """复制目录或单个文件到 dst（dst 为最终路径），分块回报进度。返回 (files, bytes)。

    cancel_event: threading.Event；置位后在下一个 4MB 块处中断，删除本次写入的半成品并抛 CopyCancelled。
    """
    def _cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    if src.is_dir():
        if dst.exists():
            if not overwrite:
                return 0, 0
            shutil.rmtree(dst, ignore_errors=True)
        files = list(_iter_files(src))
        total = 0
        for f in files:
            try:
                total += f.stat().st_size
            except OSError:
                pass
        done = 0
        dst.mkdir(parents=True, exist_ok=True)
        try:
            for i, f in enumerate(files):
                if _cancelled():
                    raise CopyCancelled("已中断复制")
                rel = f.relative_to(src)
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with open(f, "rb") as fi, open(target, "wb") as fo:
                        while True:
                            if _cancelled():
                                raise CopyCancelled("已中断复制")
                            buf = fi.read(4 * 1024 * 1024)
                            if not buf:
                                break
                            fo.write(buf)
                            done += len(buf)
                            if progress_cb:
                                progress_cb(done, total, f.name)
                    try:
                        shutil.copystat(f, target)
                    except Exception:
                        pass
                except OSError:
                    continue
        except CopyCancelled:
            _remove_partial_dst(dst, was_dir=True)
            raise
        return len(files), total
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        total = src.stat().st_size
        done = 0
        try:
            with open(src, "rb") as fi, open(dst, "wb") as fo:
                while True:
                    if _cancelled():
                        raise CopyCancelled("已中断复制")
                    buf = fi.read(4 * 1024 * 1024)
                    if not buf:
                        break
                    fo.write(buf)
                    done += len(buf)
                    if progress_cb:
                        progress_cb(done, total, src.name)
        except CopyCancelled:
            _remove_partial_dst(dst, was_dir=False)
            raise
        return 1, total


def local_dir_for(cfg, item_or_date_dir: str, date_dir_label: str, folder_name: str) -> Path:
    """本机存放目录：按全局模板 local_dir_template 拼路径（占位：{month} {month2} {date} {folder}）。

    模板可来自 cfg["local_dir_template"]（启动时从共享盘设置同步）或全局设置；为空/非法时回退默认。
    """
    month, day = naming.short_date_from_dir(date_dir_label) or (date.today().month, date.today().day)
    root = Path(cfg.get("local_root") or "")
    folder = naming.clean_for_display(folder_name)
    tpl = str((cfg or {}).get("local_dir_template") or "").strip()
    if not tpl:
        try:
            import gsettings
            tpl = str(gsettings.option("local_dir_template") or "").strip()
        except Exception:
            tpl = ""
    if not tpl:
        tpl = "{month}月/{date}/{folder}"
    try:
        rel = tpl.format(month=month, month2=f"{month:02d}", date=date_dir_label, folder=folder)
    except Exception:
        rel = f"{month}月/{date_dir_label}/{folder}"
    parts = [p for p in re.split(r"[\\/]+", rel) if p and p not in (".", "..")]
    if folder not in parts:
        parts.append(folder)
    return root.joinpath(*parts)
def claim_task(shared, cfg, item: dict, editor: str, copy_mode: str = "overwrite",
               progress_cb=None, copy_enabled: bool = True, cancel_event=None):
    """领取：改名（加（剪辑师）前缀）+ 写领取记录 + 登记客户群/合同 + 复制到本地。

    copy_mode: overwrite / skip / keepboth
    返回 dict{ok, new_name, local_path, copied, error}
    """
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能被别人领取或移动）")
    # 以当前盘上的名字为准再判一次：已被领取的不允许重复领取
    accts = shared.load_accounts()
    editors_now = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
    owners_now = [o.get("name", "") for o in accts.get("owners", []) if o.get("name")]
    cur_info = naming.analyze(orig.name, editors=editors_now, owners=owners_now)
    if cur_info.get("claimer"):
        raise RuntimeError(f"该任务已被「{cur_info['claimer']}」领取，不能重复领取")
    base = cur_info["base_name"]
    new_name = f"（{editor}）{base}" + (".lnk" if item["is_lnk"] else "")
    new_path = orig.with_name(new_name)
    if new_path.exists() and new_path != orig:
        raise RuntimeError("目标名已存在，可能已被领取")
    os.rename(orig, new_path)
    invalidate_group_scan()

    # 普通目录改名后真实路径就是新路径；快捷方式取解析出的目标
    real = Path(item["real_path"]) if (item.get("is_lnk") and item.get("real_path")) else new_path
    info = item.get("analysis") or naming.analyze(item["name"])
    started_on = date_str_to_iso(info.get("date_str", ""))
    gkey = _resolve_group_for_info(shared, item["owner"], info)
    try:
        g, contract, created_c, created_g = shared.register_contract(
            gkey, item["owner"], started_on,
            info.get("period", ""), bool(info.get("is_repurchase")), label="",
            full_name=info.get("group_name", ""))
    except Exception as e:
        contract = None
        g = None

    # v2.0.2：同 key 已有另一个仍在盘上的文件夹的活跃领取记录（同名重复文件夹）→ 分配独立后缀 key，不覆盖
    key = _resolve_claim_key(shared, item.get("task_key") or "", new_name, orig.parent, new_path, orig.name)
    rec = {
        "taskKey": key, "owner": item["owner"], "date": item["date"],
        "dateDir": item["date_dir"], "originalName": item["name"], "newName": new_name,
        "baseName": base, "claimedBy": editor, "claimedAt": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "status": "active",
        "isLink": item["is_lnk"], "realPath": item.get("real_path", ""),
        "groupKey": gkey,
        "groupName": info.get("group_name", ""),
        "contractId": contract["id"] if contract else "",
        "localPath": "", "copyStatus": "disabled" if not copy_enabled else "pending", "copyError": "",
    }
    old_rec = _read_json(shared.claim_path(key), None)
    if isinstance(old_rec, dict) and old_rec:
        hist = list(old_rec.get("history") or [])
        snap = {k: v for k, v in old_rec.items() if k != "history"}
        snap["archivedAt"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        hist.append(snap)
        rec["history"] = hist[-20:]
    shared.save_claim(key, rec)

    local_dest = None
    copied = False
    err = ""
    if copy_enabled:
        try:
            dest = local_dir_for(cfg, item["date"], item["date_dir"], new_name)
            if not str(cfg.get("local_root") or "").strip():
                raise RuntimeError("未设置本地工作目录，请到『设置』里填写")
            if dest.exists() and copy_mode == "skip":
                rec["copyStatus"] = "skipped"
                rec["localPath"] = str(dest)
                shared.save_claim(key, rec)
                return {"ok": True, "new_name": new_name, "local_path": str(dest),
                        "copied": True, "skipped": True, "error": "", "taskKey": key}
            if dest.exists() and copy_mode == "keepboth":
                dest = dest.with_name(dest.name + "_" + datetime.now().strftime("%H%M%S"))
            assert real is not None
            if not real.exists():
                raise FileNotFoundError("快捷方式指向的素材目录不存在")
            copy_tree_with_progress(real, dest, overwrite=True, progress_cb=progress_cb,
                                    cancel_event=cancel_event)
            local_dest = dest
            copied = True
            rec["localPath"] = str(dest)
            rec["copyStatus"] = "copied"
            shared.save_claim(key, rec)
        except CopyCancelled:
            rec["localPath"] = ""
            rec["copyStatus"] = "cancelled"
            rec["copyError"] = "已中断复制"
            shared.save_claim(key, rec)
            return {"ok": True, "cancelled": True, "new_name": new_name,
                    "local_path": "", "copied": False, "error": "", "taskKey": key}
        except Exception as e:
            err = str(e)
            rec["copyStatus"] = "failed"
            rec["copyError"] = err
            shared.save_claim(key, rec)
    return {"ok": True, "new_name": new_name,
            "local_path": str(local_dest) if local_dest else "", "copied": copied, "error": err,
            "taskKey": key}


# ================================================================ 任务大厅操作
# 放弃任务 / 号主指派 / 剪辑师拉取本地 / 移动 / 重命名 / 软删除 / 修复快捷方式

_CN_MONTH_NAMES = {v: k for k, v in _CN_MONTHS.items()}


def _acct_names(shared):
    accts = shared.load_accounts()
    editors = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
    owners = [o.get("name", "") for o in accts.get("owners", []) if o.get("name")]
    return editors, owners


def _now_ts():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _find_claim_record(shared, item):
    """按 taskKey 找领取记录；key 不命中或记录与当前文件夹名对不上时，再按盘上名字反查。
    返回 (rec, path) 或 (None, None)。"""
    key = item.get("task_key") or ""
    name = item.get("name") or ""
    if key:
        p = shared.claim_path(key)
        rec = _read_json(p, None)
        if isinstance(rec, dict) and _claim_rec_matches(rec, name):
            return rec, p
    if not name:
        return None, None
    try:
        files = list(shared.claims_dir.glob("*.json"))
    except OSError:
        files = []
    best = None
    for p in files:
        rec = _read_json(p, None)
        if not isinstance(rec, dict):
            continue
        if name in (rec.get("newName"), rec.get("currentName")):
            return rec, p
        if rec.get("originalName") == name and _claim_rec_matches(rec, name):
            best = (rec, p)
    return best if best else (None, None)


def _claim_history_with(old_rec, rec):
    """覆盖领取记录前把旧记录快照进 history，保留历史痕迹。"""
    if not isinstance(old_rec, dict) or not old_rec:
        return list(rec.get("history") or [])
    hist = list(old_rec.get("history") or [])
    snap = {k: v for k, v in old_rec.items() if k != "history"}
    snap["archivedAt"] = _now_ts()
    hist.append(snap)
    return hist[-20:]


def set_task_tag(shared, item: dict, actor: str, tag=None):
    """设置/清除已领取任务的个人标签（进度 / 制作顺序 / 备注）。

    保存在该任务的领取记录 personalTag 字段（随共享盘同步、不修改任务名）：
    {"status": "todo"|"doing"|"done"|"", "order": "1", "note": "先做这条",
     "updatedAt": "...", "by": "剪辑师"}
    仅领取人本人可设置；tag 为空（或三项都空）表示清除标签。
    返回保存后的 personalTag（已清除时返回 {}）。
    """
    rec, _p = _find_claim_record(shared, item)
    if not isinstance(rec, dict):
        # 旧任务可能只是按名字括号（如“（鱼）…”）表示已领、没有系统领取记录：
        # 本人（盘上名字的领取人）加标签时自动补一条最小领取记录，保证移动/重命名时标签随记录迁移。
        if (item.get("claimed_by") or "") != actor:
            raise RuntimeError("该任务当前没有你的领取记录，请先领取后再加标签")
        info = item.get("analysis") or naming.analyze(item.get("name", ""))
        rec = {
            "taskKey": item.get("task_key", ""), "owner": item.get("owner", ""),
            "date": item.get("date", ""), "dateDir": item.get("date_dir", ""),
            "originalName": item.get("base_name", "") + (".lnk" if item.get("is_lnk") else ""),
            "newName": item.get("name", ""), "baseName": item.get("base_name", ""),
            "claimedBy": actor, "claimedAt": "", "status": "active",
            "isLink": bool(item.get("is_lnk")), "realPath": item.get("real_path", ""),
            "groupKey": _resolve_group_for_info(shared, item.get("owner", ""), info, None) or item.get("group_key", ""),
            "groupName": info.get("group_name", item.get("group_name", "")),
            "contractId": "", "localPath": "", "copyStatus": "unknown",
        }
    if rec.get("claimedBy") != actor:
        raise RuntimeError(f"该任务由「{rec.get('claimedBy') or '未知'}」领取，只能由领取人本人设置个人标签")
    rec = dict(rec)
    tag = tag if isinstance(tag, dict) else {}
    status = str(tag.get("status") or "").strip()
    if status not in ("", "todo", "doing", "done"):
        status = ""
    order = str(tag.get("order") or "").strip()[:12]
    note = str(tag.get("note") or "").strip()[:60]
    if not (status or order or note):
        rec.pop("personalTag", None)
    else:
        rec["personalTag"] = {
            "status": status, "order": order, "note": note,
            "updatedAt": _now_ts(), "by": actor,
        }
    key = rec.get("taskKey") or item.get("task_key") or ""
    if not key:
        raise RuntimeError("领取记录缺少 taskKey，无法保存标签")
    shared.save_claim(key, rec)
    return rec.get("personalTag") or {}


def _claimer_of_name(shared, name: str) -> str:
    """按共享盘上的当前名字识别领取人（不依赖可能过期的扫描缓存）。"""
    editors, owners = _acct_names(shared)
    info = naming.analyze(name, editors=editors, owners=owners)
    return info.get("claimer") if info.get("bracket_kind") in ("editor", "owner") else ""


def _active_orders(shared, owner, editor, group_key):
    """同号主+同客户群+同提交人 的未结清交付单（待确认/已锁定）。"""
    if not group_key:
        return []
    out = []
    try:
        orders = shared.all_orders()
    except Exception:
        return []
    for o in orders:
        if o.get("owner") != owner or o.get("groupKey") != group_key:
            continue
        if o.get("status") not in ("pending", "locked"):
            continue
        if editor and o.get("editor") != editor:
            continue
        out.append(o)
    return out


def _guard_no_active_orders(shared, item, claimer, action: str):
    if not claimer:
        return
    orders = _active_orders(shared, item.get("owner", ""), claimer, item.get("group_key", ""))
    if orders:
        sts = "、".join(sorted({o.get("statusText") or o.get("status") or "" for o in orders}))
        raise RuntimeError(
            f"该任务已提交交付单（{sts}，共 {len(orders)} 张），不能{action}。\n"
            "请先让号主确认/退回并处理对应交付单，或联系号主处理。"
        )


def _ensure_day_dir(shared, owner: str, dt: date) -> Path:
    """目标日期目录（不存在则按该号主现有命名风格创建；兼容中文月份与无月份层）。"""
    oroot = shared.owner_root(owner)
    if not oroot.is_dir():
        raise RuntimeError(f"号主目录不存在：{oroot}")
    mdir = _month_dir(oroot, dt.month)
    if mdir is None:
        months = _iter_month_dirs(oroot)
        direct_days = []
        try:
            for ep in oroot.iterdir():
                if _day_from_name(ep.name) and _dir_target(ep) is not None:
                    direct_days.append(ep)
        except OSError:
            pass
        if not months and direct_days:
            base = oroot  # 该号主没有月份层（日期目录直接挂在号主根下）
        else:
            cn_style = any(not any(ch.isdigit() for ch in m["name"]) for m in months)
            if cn_style:
                mname = f"{_CN_MONTH_NAMES.get(dt.month, str(dt.month))}月"
            else:
                mname = f"{dt.month}月"
            base = oroot / mname
            base.mkdir(parents=True, exist_ok=True)
    else:
        base = mdir
    ddir = _day_dirs(base, dt)
    if ddir is not None:
        return ddir
    sibs = []
    try:
        sibs = [p.name for p in base.iterdir() if _day_from_name(p.name) and _dir_target(p) is not None]
    except OSError:
        pass
    if sibs and all("月" in n and "日" in n for n in sibs):
        name = f"{dt.month}月{dt.day}日"
    elif sibs and all("." in n for n in sibs):
        name = f"{dt.month}.{dt.day}"
    elif sibs and all("-" in n for n in sibs):
        name = f"{dt.month}-{dt.day:02d}"
    elif sibs and all(n.isdigit() for n in sibs):
        name = f"{dt.month:02d}{dt.day:02d}"
    else:
        name = f"{dt.month:02d}{dt.day:02d}"
    new_dir = base / name
    new_dir.mkdir(parents=True, exist_ok=True)
    return new_dir


def _migrate_claim(shared, old_key, old_name, new_key, updater=None):
    """任务移动/重命名后把领取记录迁到新 taskKey（旧文件删掉）。返回更新后的 rec 或 None。"""
    rec, old_file = _find_claim_record(shared, {"task_key": old_key, "name": old_name})
    if not isinstance(rec, dict):
        return None
    rec = dict(rec)
    if updater:
        try:
            updater(rec)
        except Exception:
            pass
    rec["taskKey"] = new_key
    new_file = shared.claim_path(new_key)
    if old_file is not None and old_file.exists() and old_file.resolve() != new_file.resolve():
        try:
            old_file.unlink()
        except OSError:
            pass
    shared.save_claim(new_key, rec)
    return rec


ADMIN_ACTOR = "管理员"


def _admin_ok(actor: str, item: dict) -> bool:
    """管理员虚拟身份可操作任意号主名下任务。"""
    return actor == ADMIN_ACTOR or actor == item.get("owner")


def release_task(shared, item: dict, actor: str, admin: bool = False, reason: str = ""):
    """放弃任务：恢复原客群名称（让其他人可再领），保留领取记录并标为 released。

    - 剪辑师/号主只能放弃自己领取的任务；号主对自己名下任务可 admin=True 放弃别人领取/被指派的任务。
    - 已提交未结清交付单（待确认/已锁定）的任务禁止放弃。
    """
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    editors, owners = _acct_names(shared)
    cur_info = naming.analyze(orig.name, editors=editors, owners=owners)
    claimer = cur_info.get("claimer") if cur_info.get("bracket_kind") in ("editor", "owner") else ""
    if not claimer:
        raise RuntimeError("该任务当前未被领取，无需放弃")
    if admin:
        if actor != item.get("owner") and actor != ADMIN_ACTOR:
            raise RuntimeError("只能放弃自己号主名下的任务")
    elif claimer != actor:
        raise RuntimeError(f"该任务由「{claimer}」领取，只能由本人或对应号主放弃")
    _guard_no_active_orders(shared, item, claimer, "放弃")

    rec, rec_file = _find_claim_record(shared, item)
    editors_set = set(editors)
    owners_set = set(owners)
    orig_name = (rec or {}).get("originalName") or ""
    base = item.get("base_name") or cur_info.get("base_name") or ""
    suffix = ".lnk" if item.get("is_lnk") else ""
    target_name = ""
    if orig_name:
        tinfo = naming.analyze(orig_name, editors=editors, owners=owners)
        tclaim = tinfo.get("claimer") if tinfo.get("bracket_kind") in ("editor", "owner") else ""
        if not tclaim and tinfo.get("base_name") == base:
            target_name = orig_name
    if not target_name or target_name == orig.name:
        target_name = base + suffix
    # 恢复原名冲突时退回 base 名
    if target_name != orig.name and orig.with_name(target_name).exists():
        alt = base + suffix
        if alt != target_name and not orig.with_name(alt).exists():
            target_name = alt
        else:
            raise RuntimeError(f"无法恢复原名：同目录已存在「{target_name}」")
    target = orig.with_name(target_name)
    if target != orig:
        os.rename(orig, target)
        _LNK_CACHE.clear(); invalidate_group_scan()

    if not isinstance(rec, dict):
        info = item.get("analysis") or naming.analyze(item.get("name", ""), editors=editors, owners=owners)
        rec = {
            "taskKey": item["task_key"], "owner": item["owner"], "date": item["date"],
            "dateDir": item["date_dir"], "originalName": target_name, "newName": orig.name,
            "baseName": base, "claimedBy": claimer, "claimedAt": "",
            "isLink": bool(item.get("is_lnk")), "realPath": item.get("real_path", ""),
            "groupKey": _resolve_group_for_info(shared, item.get("owner", ""), info, None),
            "groupName": info.get("group_name", ""), "contractId": "",
            "localPath": "", "copyStatus": "unknown",
        }
    else:
        rec = dict(rec)
        if not rec.get("groupName"):
            _ci = naming.analyze(rec.get("originalName") or rec.get("newName") or item.get("name", ""),
                                 editors=editors, owners=owners)
            rec["groupName"] = _ci.get("group_name", "") or rec.get("groupKey", "")
    rec = dict(rec)
    rec["status"] = "released"
    rec["releasedBy"] = actor
    rec["releasedAt"] = _now_ts()
    rec["releasedAdmin"] = bool(admin)
    rec["releasedClaimer"] = claimer
    rec["currentName"] = target_name
    if reason:
        rec["releaseReason"] = reason
    shared.save_claim(rec.get("taskKey") or item["task_key"], rec)
    shared.log_op("release", actor, {
        "owner": item["owner"], "from": orig.name, "to": target_name,
        "claimer": claimer, "admin": bool(admin), "taskKey": rec.get("taskKey") or item["task_key"],
    })
    return {"ok": True, "old_name": orig.name, "new_name": target_name,
            "path": str(target), "released_by": actor, "claimer": claimer,
            "local_path": rec.get("localPath", "")}


def assign_task(shared, item: dict, editor: str, by_owner: str):
    """把号主自己名下的未领任务指派给某位剪辑师或号主：改名为（对方）原名 + 写领取记录（不复制本地）。"""
    if by_owner != item.get("owner") and by_owner != ADMIN_ACTOR:
        raise RuntimeError("只能指派自己号主名下的任务")
    editors, owners = _acct_names(shared)
    if by_owner != ADMIN_ACTOR and editor and editor == by_owner:
        raise RuntimeError("不能指派给自己，请直接对自己点『领取』")
    if not editor or (editor not in editors and editor not in owners):
        raise RuntimeError(f"「{editor or '（空）'}」不在账号名单里（需为设置里已添加的剪辑师或号主）")
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    cur_info = naming.analyze(orig.name, editors=editors, owners=owners)
    cur_claimer = cur_info.get("claimer") if cur_info.get("bracket_kind") in ("editor", "owner") else ""
    if cur_claimer:
        raise RuntimeError(f"该任务已被「{cur_claimer}」领取/指派，请先点『放弃』恢复后再指派")
    base = cur_info.get("base_name") or item.get("base_name") or ""
    suffix = ".lnk" if item.get("is_lnk") else ""
    new_name = f"（{editor}）{base}{suffix}"
    new_path = orig.with_name(new_name)
    if new_path.exists():
        raise RuntimeError(f"目标名已存在：{new_name}")
    os.rename(orig, new_path)
    _LNK_CACHE.clear(); invalidate_group_scan()

    info = item.get("analysis") or naming.analyze(item.get("name", ""), editors=editors, owners=owners)
    started_on = date_str_to_iso(info.get("date_str", ""))
    gkey = _resolve_group_for_info(shared, item["owner"], info)
    contract = None
    try:
        _, contract, _, _ = shared.register_contract(
            gkey, item["owner"], started_on,
            info.get("period", ""), bool(info.get("is_repurchase")), label="",
            full_name=info.get("group_name", ""))
    except Exception:
        contract = None
    # v2.0.2：同名重复文件夹防撞（不覆盖另一个仍在盘上的文件夹的领取记录）
    key = _resolve_claim_key(shared, item.get("task_key") or "", new_name, orig.parent, new_path, orig.name)
    old_rec = _read_json(shared.claim_path(key), None)
    rec = {
        "taskKey": key, "owner": item["owner"], "date": item["date"],
        "dateDir": item["date_dir"], "originalName": orig.name, "newName": new_name,
        "baseName": base, "claimedBy": editor, "claimedAt": _now_ts(),
        "status": "active", "assignedBy": by_owner, "assignedAt": _now_ts(),
        "isLink": bool(item.get("is_lnk")), "realPath": item.get("real_path", ""),
        "groupKey": gkey,
        "groupName": info.get("group_name", ""),
        "contractId": contract["id"] if contract else "",
        "localPath": "", "copyStatus": "assigned", "copyError": "",
    }
    rec["history"] = _claim_history_with(old_rec, rec)
    shared.save_claim(key, rec)
    shared.log_op("assign", by_owner, {
        "owner": item["owner"], "from": orig.name, "to": new_name,
        "editor": editor, "taskKey": key,
        "assigneeRole": "owner" if editor in owners else "editor",
    })
    return {"ok": True, "old_name": orig.name, "new_name": new_name, "editor": editor,
            "path": str(new_path), "local_path": "", "copied": False, "error": "",
            "taskKey": key}


def fetch_assigned_local(shared, cfg, item: dict, editor: str, copy_mode: str = "overwrite",
                         progress_cb=None, cancel_event=None):
    """剪辑师拉取被指派（或上次复制失败）的任务到本地工作目录。"""
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    rec, _p = _find_claim_record(shared, item)
    if not isinstance(rec, dict):
        raise RuntimeError("找不到该任务的领取记录，请让号主重新指派")
    if rec.get("claimedBy") != editor:
        raise RuntimeError(f"该任务是「{rec.get('claimedBy') or '未知'}」的，不能复制到你的本地目录")
    if rec.get("status") == "released":
        raise RuntimeError("该任务已放弃，不能再复制")
    if not str(cfg.get("local_root") or "").strip():
        raise RuntimeError("未设置本地工作目录，请到『设置』里填写本地工作根目录")
    name_in_store = rec.get("newName") or orig.name
    real = Path(item["real_path"]) if (item.get("is_lnk") and item.get("real_path")) else orig
    if item.get("is_lnk") and not real.exists():
        # 快捷方式改名后重新解析一次目标
        rt = resolve_lnk(orig)
        if rt and rt.exists():
            real = rt
        else:
            raise FileNotFoundError("快捷方式指向的素材目录不存在（目标缺失），请联系号主修复快捷方式")
    dest = local_dir_for(cfg, rec.get("date") or item["date"],
                         rec.get("dateDir") or item["date_dir"], name_in_store)
    if dest.exists():
        if copy_mode == "skip":
            rec = dict(rec)
            rec["localPath"] = str(dest)
            rec["copyStatus"] = "skipped"
            rec["copyError"] = ""
            shared.save_claim(rec.get("taskKey") or item["task_key"], rec)
            return {"ok": True, "new_name": name_in_store, "local_path": str(dest),
                    "copied": True, "skipped": True, "error": ""}
        if copy_mode == "keepboth":
            dest = dest.with_name(dest.name + "_" + datetime.now().strftime("%H%M%S"))
    rec = dict(rec)
    try:
        copy_tree_with_progress(real, dest, overwrite=True, progress_cb=progress_cb,
                                cancel_event=cancel_event)
        rec["localPath"] = str(dest)
        rec["copyStatus"] = "copied"
        rec["copyError"] = ""
        rec["copiedAt"] = _now_ts()
        rec["realPath"] = str(real)
        shared.save_claim(rec.get("taskKey") or item["task_key"], rec)
        shared.log_op("fetch_local", editor, {"taskKey": rec.get("taskKey") or item["task_key"],
                                              "localPath": str(dest), "name": name_in_store})
        return {"ok": True, "new_name": name_in_store, "local_path": str(dest),
                "copied": True, "error": ""}
    except CopyCancelled:
        rec["localPath"] = ""
        rec["copyStatus"] = "cancelled"
        rec["copyError"] = "已中断复制"
        shared.save_claim(rec.get("taskKey") or item["task_key"], rec)
        return {"ok": True, "cancelled": True, "new_name": name_in_store,
                "local_path": "", "copied": False, "error": ""}
    except Exception as e:
        rec["copyStatus"] = "failed"
        rec["copyError"] = str(e)
        shared.save_claim(rec.get("taskKey") or item["task_key"], rec)
        raise


def move_task(shared, item: dict, target_date, actor: str):
    """号主把任务移动到目标日期目录（今天/明天/后天/指定日期；跨月自动建月份/日期目录）。"""
    # 号主可移动自己名下的任务；剪辑师只能移动本人已领取的任务（与任务大厅『移动』按钮一致）
    claimed_by = (item.get("claimed_by") or "").strip()
    if actor != item.get("owner") and actor != claimed_by and actor != ADMIN_ACTOR:
        rec0, _p0 = _find_claim_record(shared, item)
        if not (isinstance(rec0, dict) and rec0.get("claimedBy") == actor and rec0.get("status") != "released"):
            raise RuntimeError("只能操作自己号主名下的任务，或自己已领取的任务")
    if isinstance(target_date, str):
        target_date = date.fromisoformat(target_date[:10])
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    ddir = _ensure_day_dir(shared, item["owner"], target_date)
    new_path = ddir / orig.name
    label = f"{target_date.month}月{target_date.day}日"
    if new_path.resolve() == orig.resolve():
        return {"ok": True, "moved": False, "new_path": str(orig), "new_name": orig.name,
                "date": target_date.isoformat(), "date_label": label, "date_dir": ddir.name,
                "message": f"任务已在 {label}，无需移动"}
    if new_path.exists():
        raise RuntimeError(f"目标日期（{label}）已有同名任务：{orig.name}")
    os.rename(orig, new_path)
    _LNK_CACHE.clear(); invalidate_group_scan()
    base = item.get("base_name") or naming.analyze(orig.name)["base_name"]
    new_key = key_carry_dup(item.get("task_key") or "", task_key(item["owner"], ddir.name, base))
    rec = _migrate_claim(shared, item["task_key"], orig.name, new_key, lambda r: r.update({
        "date": target_date.isoformat(), "dateDir": ddir.name, "currentName": orig.name,
    }))
    shared.log_op("move", actor, {
        "owner": item["owner"], "name": orig.name, "from": item["date"], "to": target_date.isoformat(),
        "from_dir": item.get("date_dir", ""), "to_dir": ddir.name, "taskKey": new_key,
    })
    return {"ok": True, "moved": True, "new_path": str(new_path), "new_name": orig.name,
            "date": target_date.isoformat(), "date_label": label, "date_dir": ddir.name,
            "claim_migrated": bool(rec), "taskKey": new_key, "message": f"已移动到 {label}（{ddir.name}）"}


def rename_task(shared, item: dict, new_name: str, actor: str):
    """号主重命名任务目录/快捷方式（校验非法字符与重名；同步领取记录）。"""
    if actor != item.get("owner") and actor != ADMIN_ACTOR:
        raise RuntimeError("只能操作自己号主名下的任务")
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    new_name = (new_name or "").strip()
    if not new_name:
        raise ValueError("新名称不能为空")
    if new_name in (".", "..") or any(ch in new_name for ch in '\\/:*?"<>|\r\n\t'):
        raise ValueError("名称不能包含 \\ / : * ? \" < > | 等字符")
    is_lnk = bool(item.get("is_lnk"))
    if is_lnk and not new_name.lower().endswith(".lnk"):
        raise ValueError("快捷方式名称必须以 .lnk 结尾")
    if not is_lnk and new_name.lower().endswith(".lnk"):
        raise ValueError("普通任务目录不能以 .lnk 结尾")
    if new_name == orig.name:
        return {"ok": True, "renamed": False, "new_name": new_name, "path": str(orig)}
    new_path = orig.with_name(new_name)
    if new_path.exists():
        raise RuntimeError(f"同目录已存在同名任务：{new_name}")
    if item.get("claimed_by") or _claimer_of_name(shared, orig.name):
        _guard_no_active_orders(shared, item, item.get("claimed_by") or _claimer_of_name(shared, orig.name), "重命名")
    os.rename(orig, new_path)
    _LNK_CACHE.clear(); invalidate_group_scan()

    editors, owners = _acct_names(shared)
    info = naming.analyze(new_name, editors=editors, owners=owners)
    new_base = info.get("base_name") or new_name
    new_claimer = info.get("claimer") if info.get("bracket_kind") in ("editor", "owner") else ""
    new_key = key_carry_dup(item.get("task_key") or "", task_key(item["owner"], item["date_dir"], new_base))

    def _upd(rec):
        rec["baseName"] = new_base
        rec["currentName"] = new_name
        rec["renamedAt"] = _now_ts()
        rec["renamedBy"] = actor
        if new_claimer:
            if rec.get("claimedBy") != new_claimer or rec.get("status") == "released":
                rec["previousClaimedBy"] = rec.get("claimedBy", "")
                rec["claimedBy"] = new_claimer
                rec["newName"] = new_name
                rec["status"] = "active"
            elif rec.get("newName") != new_name:
                rec["newName"] = new_name
        else:
            if rec.get("status") != "released":
                rec["status"] = "released"
                rec["releasedBy"] = actor
                rec["releasedAt"] = _now_ts()
                rec["releaseReason"] = "重命名为未领取名称"

    rec = _migrate_claim(shared, item["task_key"], orig.name, new_key, _upd)
    shared.log_op("rename", actor, {
        "owner": item["owner"], "from": orig.name, "to": new_name,
        "oldKey": item["task_key"], "newKey": new_key,
    })
    return {"ok": True, "renamed": True, "new_name": new_name, "path": str(new_path),
            "base_name": new_base, "claimer": new_claimer, "taskKey": new_key,
            "claim_migrated": bool(rec)}


def set_urgent(shared, item: dict, actor: str, urgent: bool = True):
    """号主给任务加急 / 取消加急：在任务名最前面（括号领取人之后）加/去「加急」前缀。

    （甲）12.5示例客户群一个月 -> （甲）加急12.5示例客户群一个月
    加急12.5示例客户群一个月   -> 12.5示例客户群一个月
    加急前缀不参与客户群归并键（task_key 不变），领取记录 currentName/newName 同步更新。
    """
    if actor != item.get("owner") and actor != ADMIN_ACTOR:
        raise RuntimeError("只能操作自己号主名下的任务")
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    is_lnk = bool(item.get("is_lnk")) or orig.name.lower().endswith(".lnk")
    suffix = ".lnk" if is_lnk else ""
    stem = orig.name[:-4] if orig.name.lower().endswith(".lnk") else orig.name
    tail = ""
    tm = naming._SHORTCUT_SUFFIX_RE.search(stem)
    if tm:
        tail = stem[tm.start():]
        stem = stem[:tm.start()]
    bm = naming._BRACKET_RE.match(stem)
    bracket = bm.group(0) if bm else ""
    rest = stem[bm.end():].strip() if bm else stem
    cur_urgent = bool(naming._URGENT_RE.match(rest))
    rest_clean = naming._URGENT_RE.sub("", rest).strip() if cur_urgent else rest
    want = bool(urgent)
    if cur_urgent == want:
        return {"ok": True, "changed": False, "new_name": orig.name, "urgent": want,
                "path": str(orig), "taskKey": item.get("task_key", "")}
    new_stem = (f"{bracket}加急{rest_clean}" if want else f"{bracket}{rest_clean}") + tail
    new_name = new_stem + suffix
    new_path = orig.with_name(new_name)
    if new_name != orig.name and new_path.exists():
        raise RuntimeError(f"同目录已存在同名任务：{new_name}")
    claimer = item.get("claimed_by") or _claimer_of_name(shared, orig.name)
    if claimer:
        _guard_no_active_orders(shared, item, claimer, "加急/取消加急")
    os.rename(orig, new_path)
    _LNK_CACHE.clear(); invalidate_group_scan()

    editors, owners = _acct_names(shared)
    info = naming.analyze(new_name, editors=editors, owners=owners)
    new_base = info.get("base_name") or new_name
    old_key = item.get("task_key") or task_key(
        item["owner"], item["date_dir"],
        naming.analyze(orig.name, editors=editors, owners=owners).get("base_name") or orig.name)
    new_key = key_carry_dup(old_key, task_key(item["owner"], item["date_dir"], new_base))

    def _upd(rec):
        rec["currentName"] = new_name
        rec["baseName"] = new_base
        if rec.get("claimedBy"):
            rec["newName"] = new_name

    rec = _migrate_claim(shared, old_key, orig.name, new_key, _upd)
    shared.log_op("urgent", actor, {
        "owner": item["owner"], "from": orig.name, "to": new_name,
        "urgent": bool(want), "taskKey": new_key,
    })
    return {"ok": True, "changed": True, "new_name": new_name, "urgent": bool(want),
            "path": str(new_path), "base_name": new_base, "taskKey": new_key,
            "claim_migrated": bool(rec), "bracket": info.get("bracket", "")}


def delete_task(shared, item: dict, actor: str, soft: bool = True):
    """号主删除任务：默认软删除到 _系统/_回收站（保留任务目录/快捷方式 + 领取记录 + 元数据，可手动恢复）。"""
    if actor != item.get("owner") and actor != ADMIN_ACTOR:
        raise RuntimeError("只能操作自己号主名下的任务")
    orig = Path(item["path"])
    if not orig.exists():
        raise FileNotFoundError("任务目录/快捷方式已不存在（可能已被移动或删除）")
    claimer_now = item.get("claimed_by") or _claimer_of_name(shared, orig.name)
    if claimer_now:
        _guard_no_active_orders(shared, item, claimer_now, "删除")
    rec, rec_file = _find_claim_record(shared, item)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", orig.name).strip(" .")[:80] or "任务"
    result = {"ok": True, "soft": bool(soft), "recycled": "", "name": orig.name,
              "original_path": str(orig)}
    if soft:
        rbase = shared.recycle_dir()
        rbase.mkdir(parents=True, exist_ok=True)
        dest = rbase / f"{ts}_{safe}"
        i = 2
        while dest.exists():
            dest = rbase / f"{ts}_{safe}_{i}"
            i += 1
        shutil.move(str(orig), str(dest))
        meta = {
            "deletedAt": _now_ts(), "deletedBy": actor, "kind": "soft",
            "originalPath": str(orig), "recycledPath": str(dest),
            "item": {k: item.get(k) for k in (
                "owner", "date", "date_dir", "name", "path", "is_lnk", "real_path",
                "base_name", "group_key", "claimed_by", "task_key", "date_label")},
            "claimRecord": rec if isinstance(rec, dict) else None,
        }
        meta_path = rbase / "_meta" / f"{dest.name}.json"
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if rec_file is not None and rec_file.exists():
            try:
                rec_file.unlink()
            except OSError:
                pass
        result["recycled"] = str(dest)
        result["meta_path"] = str(meta_path)
    else:
        if orig.is_dir():
            shutil.rmtree(orig)
        else:
            orig.unlink()
        if rec_file is not None and rec_file.exists():
            try:
                rec_file.unlink()
            except OSError:
                pass
    _LNK_CACHE.clear(); invalidate_group_scan()
    shared.log_op("delete", actor, {
        "owner": item["owner"], "name": orig.name, "soft": bool(soft),
        "recycled": result["recycled"], "originalPath": str(orig),
    })
    return result


def restore_task(shared, name: str, actor: str = ""):
    """从回收站恢复已删除的任务：任务目录/快捷方式移回原位置，补回领取记录，清掉回收站条目与元数据。"""
    name = (name or "").strip()
    if (not name or any(ch in name for ch in '\\/:*?"<>|') or ".." in name
            or name in ("orders", "_meta")):
        raise ValueError("回收站条目名不合法")
    rbase = shared.recycle_dir()
    src = rbase / name
    if not src.is_dir():
        raise FileNotFoundError("回收站里找不到该条目：" + name)
    meta_path = rbase / "_meta" / f"{name}.json"
    meta = {}
    try:
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8")) or {}
    except Exception:
        meta = {}
    item = meta.get("item") or {}
    if actor and actor != ADMIN_ACTOR and item.get("owner") and actor != item.get("owner"):
        raise RuntimeError("只能恢复自己号主名下的任务")
    orig_s = str(meta.get("originalPath") or item.get("path") or "").strip()
    if not orig_s:
        raise RuntimeError("回收站条目缺少原路径，无法恢复（元数据缺失）")
    orig = Path(orig_s)
    if not orig.parent.is_dir():
        raise RuntimeError(f"原日期目录不存在（可能已被移动或删除）：\n{orig.parent}")
    if orig.exists():
        raise RuntimeError(f"原位置已存在同名任务，无法恢复（请先处理冲突）：\n{orig}")
    try:
        shutil.move(str(src), str(orig))
    except Exception as e:
        raise RuntimeError(f"移动到原位置失败：{e}")
    # 领取记录：删除任务时被移除，这里按元数据里的副本补回（同键已有新记录则保留新记录）
    rec = meta.get("claimRecord")
    tk = str(item.get("task_key") or (rec or {}).get("taskKey") or "").strip()
    claim_restored = False
    if isinstance(rec, dict) and tk:
        try:
            cp = shared.claim_path(tk)
            if not cp.exists():
                shared.save_claim(tk, rec)
                claim_restored = True
        except Exception:
            pass
    try:
        if meta_path.is_file():
            meta_path.unlink()
    except Exception:
        pass
    _LNK_CACHE.clear()
    invalidate_group_scan()
    shared.log_op("restore_task", actor or "系统", {
        "owner": item.get("owner") or "", "name": orig.name, "restored": str(orig),
        "recycle": name, "claimRestored": claim_restored,
    })
    return {"ok": True, "name": orig.name, "path": str(orig), "recycle": name,
            "claimRestored": claim_restored}


def repair_shortcut(shared, item: dict, target_dir, actor: str):
    """修复快捷方式(.lnk)目标：把目标改到指定素材目录，并同步领取记录里的 realPath。"""
    if actor != item.get("owner") and actor != ADMIN_ACTOR:
        raise RuntimeError("只能操作自己号主名下的任务")
    if not item.get("is_lnk"):
        raise ValueError("该任务不是快捷方式（.lnk），无需修复")
    lnk = Path(item["path"])
    if not lnk.exists():
        raise FileNotFoundError("快捷方式文件不存在（可能已被移动或删除）")
    target_dir = Path(target_dir)
    if not target_dir.is_dir():
        raise FileNotFoundError(f"选择的素材目录不存在：{target_dir}")
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            sh = None
            sc = None
            try:
                sh = win32com.client.Dispatch("WScript.Shell")
                sc = sh.CreateShortcut(str(lnk))
                sc.TargetPath = str(target_dir)
                sc.WorkingDirectory = str(target_dir)
                sc.Save()
            finally:
                # 释放 COM 引用必须在 CoUninitialize 之前（否则释放已失效的 IUnknown → 访问违例）
                sc = None
                sh = None
        finally:
            pythoncom.CoUninitialize()
    except Exception as e:
        raise RuntimeError(f"写入快捷方式失败：{e}")
    _LNK_CACHE.clear(); invalidate_group_scan()
    rt = resolve_lnk(lnk)
    if not (rt and rt.exists()):
        raise RuntimeError("已写入快捷方式，但仍无法解析到目标目录，请检查路径权限")
    rec, _p = _find_claim_record(shared, item)
    if isinstance(rec, dict):
        rec = dict(rec)
        rec["realPath"] = str(rt)
        rec["repairedAt"] = _now_ts()
        rec["repairedBy"] = actor
        shared.save_claim(rec.get("taskKey") or item["task_key"], rec)
    shared.log_op("repair_shortcut", actor, {
        "owner": item["owner"], "name": lnk.name, "target": str(rt), "taskKey": item["task_key"],
    })
    return {"ok": True, "target": str(rt), "name": lnk.name}


def diagnose_scan(shared):
    """诊断共享盘目录结构（只读）：号主 → 月份目录 → 日期目录 → 任务包。

    返回 dict：ok / text（可直接展示的报告）/ owners（每号主诊断）/ total_tasks / total_unclaimed
    """
    root = Path(shared.root)
    lines = []
    accts_ok = False
    try:
        accts_ok = shared.accounts_path().exists()
    except Exception:
        pass
    try:
        accts = shared.load_accounts()
    except Exception:
        accts = {}
    owners = [o for o in accts.get("owners", []) if o.get("name")]
    editors = [e.get("name", "") for e in accts.get("editors", []) if e.get("name")]
    owner_names = [o["name"] for o in owners]
    today = date.today()
    root_ok = root.is_dir()
    lines.append(f"共享盘根：{root}  （{'存在' if root_ok else '不存在'}）")
    lines.append(f"账号文件：{shared.accounts_path()}  （{'存在' if accts_ok else '不存在'}）")
    if not root_ok:
        lines.append("")
        lines.append("【问题】共享盘根目录打不开：请检查『共享盘根目录』是否填成了某个号主的子目录。")
        lines.append("       正确填法示例：Z:\\  （里面直接是各号主目录，如 Z:\\张三），不要填成某个号主的子目录")
        return {"ok": False, "text": "\n".join(lines), "owners": [], "total_tasks": 0, "total_unclaimed": 0}
    if not accts_ok:
        lines.append("")
        lines.append("【问题】没有 _系统/accounts.json：请号主在『设置』里点『初始化共享盘目录结构』并保存账号。")
    lines.append(f"号主（{len(owner_names)}）：{'、'.join(owner_names) or '（未配置）'}")
    lines.append(f"剪辑师（{len(editors)}）：{'、'.join(editors) or '（未配置）'}")
    try:
        other_dirs = shared.list_owner_dirs()
    except Exception:
        other_dirs = []
    lines.append(f"共享盘根下现有目录：{'、'.join(other_dirs) or '（无）'}")
    lines.append("")

    owner_reports = []
    total_tasks = 0
    total_unclaimed = 0
    for o in owners:
        oname = o["name"]
        oroot = shared.owner_root(oname)
        rep = {"name": oname, "root": str(oroot), "exists": oroot.is_dir(), "months": [],
               "today_dir": "", "today_tasks": 0, "today_unclaimed": 0, "samples": []}
        lines.append(f"【{oname}】号主目录：{oroot}  （{'存在' if oroot.is_dir() else '不存在'}）")
        if not oroot.is_dir():
            lines.append("   -> 该号主目录不存在：请号主本人在『设置 → 我的号主目录』里指定自己的目录。")
            owner_reports.append(rep)
            lines.append("")
            continue
        months = _iter_month_dirs(oroot)
        rep["months"] = [{"name": m["name"], "month": m["month"], "path": str(m["path"])} for m in months]
        if not months:
            try:
                existing = "、".join(sorted(p.name for p in oroot.iterdir() if p.is_dir())) or "（无）"
            except OSError:
                existing = "（读取失败）"
            lines.append("   没有识别到月份目录（支持 11月 / 11月份 / 十一月 / 2026年11月 / 2026-11 等写法；日期目录直接在号主根下也可识别）")
            lines.append(f"   现有目录：{existing}")
        else:
            lines.append("   月份目录：" + "、".join(f"{m['name']}（{m['month']}月）" for m in months))
        mdir = _month_dir(oroot, today.month)
        ddir = None
        if mdir is not None:
            ddir = _day_dirs(mdir, today)
            days = _iter_day_dirs(mdir)
            day_txt = "、".join(f"{d['name']}（{d['month']}月{d['day']}日）" for d in days) or "（无）"
            lines.append(f"   今日（{today.month}月{today.day}日）：{mdir.name} 下日期目录 → {day_txt}")
            if ddir is None:
                lines.append("   -> 没找到今天的日期目录（支持 1221 / 12.21 / 12-21 / 12月21日 / 2026-12-21 等写法）")
        else:
            # 兼容：日期目录直接放在号主根下（如 D:\交付盘\张三\12.20\任务包，无月份层）
            ddir = _day_dirs(oroot, today)
            if ddir is not None:
                lines.append(f"   今日（{today.month}月{today.day}日）：无月份目录，日期目录直接在号主根下 → {ddir.name}")
            else:
                lines.append(f"   今日（{today.month}月{today.day}日）：没有 {today.month}月 目录，也没有今日日期目录")
        if ddir is not None:
            rep["today_dir"] = ddir.name
            tasks = []
            try:
                entries = sorted(ddir.iterdir(), key=lambda p: p.name)
            except OSError:
                entries = []
            for ep in entries:
                raw = ep.name
                if raw in SKIP_NAMES or raw.startswith("_") or raw.startswith("."):
                    continue
                is_lnk = ep.is_file() and raw.lower().endswith(".lnk")
                if not ep.is_dir() and not is_lnk:
                    continue
                info = naming.analyze(raw, editors=editors, owners=owner_names)
                claimed = info["claimer"] if info["bracket_kind"] in ("editor", "owner") else ""
                tasks.append((raw, claimed))
            rep["today_tasks"] = len(tasks)
            rep["today_unclaimed"] = sum(1 for _, c in tasks if not c)
            rep["samples"] = [t for t, _ in tasks[:6]]
            lines.append(f"   今日任务包：{len(tasks)} 个，待领取 {rep['today_unclaimed']} 个")
            for raw, claimed in tasks[:6]:
                lines.append(f"      - {raw}" + (f"   [已领：{claimed}]" if claimed else "   [待领取]"))
            if len(tasks) > 6:
                lines.append(f"      … 共 {len(tasks)} 个")
            if not tasks:
                lines.append("   -> 今日目录里没有子目录或 .lnk 任务包")
        total_tasks += rep["today_tasks"]
        total_unclaimed += rep["today_unclaimed"]
        owner_reports.append(rep)
        lines.append("")
    lines.append(f"合计：今日任务包 {total_tasks} 个，待领取 {total_unclaimed} 个（共 {len(owners)} 位号主）")
    return {"ok": bool(owners) and accts_ok, "text": "\n".join(lines), "owners": owner_reports,
            "total_tasks": total_tasks, "total_unclaimed": total_unclaimed}
