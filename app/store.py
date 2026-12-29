# -*- coding: utf-8 -*-
"""共享盘存储层（无服务器版，共享盘当数据库）。

目录约定（shared_root 下）：
  _系统/accounts.json     账号：号主(含根目录，号主即管理员)、剪辑师(含默认号主)
  _系统/groups.json       客户群主数据：客户群 -> 合同/期次（首单、复购1…）
  _领取记录/{taskKey}.json 领取记录（改名 + 本地复制）
  _交付记录/{orderId}/v001.json  版本记录（只新增，不覆盖）
  _交付记录/{orderId}/events.jsonl  事件流（追加）：submit/revise/tier_change/confirm/return
  _交付记录/{orderId}/review_v001.json 检测结果 + 命中截图
  {号主根}/成片交付/{YYYYMM}/{orderId}_{客户群}_{档位}_V{n}_{条数}条.ext
  （即落在号主自己的目录里：Z:/张三/成片交付/202612/...）

事件流是唯一事实来源：订单当前状态由 v*.json + events.jsonl 重放得到。
"""
import contextlib
import copy
import json
import os
import random
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from billing import count_for, count_for_rule, norm_count
from media import probe_duration
import naming


# ---------------------------------------------------------------- helpers

def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def today_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(s or "")).strip(" .")
    return s or "未命名"


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}_{threading.get_ident()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_jsonl(path: Path):
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return out


@contextlib.contextmanager
def _file_lock(target: Path, timeout: float = 8.0):
    """基于独占创建的轻量文件锁（跨进程）。"""
    lock = Path(str(target) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    start = time.time()
    fd = None
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time()}".encode())
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30:
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                break  # 超时后继续，不卡死业务
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock.unlink()
            except OSError:
                pass


def _append_event(order_dir: Path, ev: dict):
    order_dir.mkdir(parents=True, exist_ok=True)
    path = order_dir / "events.jsonl"
    with _file_lock(path):
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    # 轻量通知缓存标记（P0）：显式刷新订单目录 mtime，让各客户端增量轮询立刻感知该单有变化。
    # _file_lock 的锁文件创建/删除本身也会改目录时间；这里再显式设置一次，兼容部分不更新目录时间的 NAS。
    try:
        now_ns = time.time_ns()
        os.utime(order_dir, ns=(now_ns, now_ns))
    except Exception:
        try:
            probe = order_dir / ".notify_touch"
            probe.write_bytes(b"")
            probe.unlink()
        except Exception:
            pass


# ---------------------------------------------------------------- 账号模板（开源版：不内置任何号主）

DEFAULT_OWNERS = []   # 开源版不内置任何号主名单（旧版本才有内置名单）


def default_accounts() -> dict:
    """首次初始化用的账号模板：空账号。号主/剪辑师由管理员在「管理中心」里创建。"""
    return {"version": 2, "admins": [], "owners": [], "editors": []}


# ---------------------------------------------------------------- store

class SharedStore:
    def __init__(self, root):
        self.root = Path(root)
        self.sys_dir = self.root / "_系统"
        self.orders_dir = self.root / "_交付记录"
        self.claims_dir = self.root / "_领取记录"
        # 共享盘小 JSON 的进程内短缓存：避免一次界面刷新/启动里反复走网络读同一文件
        self._accounts_cache = None   # (timestamp, data)
        self._groups_cache = None
        self._cache_ttl = 1.0

    def _cache_get(self, slot):
        entry = getattr(self, slot, None)
        if not entry:
            return None
        if time.time() - entry[0] > self._cache_ttl:
            return None
        return copy.deepcopy(entry[1])

    def _cache_put(self, slot, data):
        try:
            setattr(self, slot, (time.time(), copy.deepcopy(data)))
        except Exception:
            setattr(self, slot, None)

    # ---------- layout / accounts

    def owner_delivery_root(self, owner: str) -> Path:
        """号主自己的成片交付目录：{共享盘根}/{号主根}/成片交付。"""
        return self.owner_root(owner) / "成片交付"

    def ensure_layout(self):
        for d in (self.root, self.sys_dir, self.orders_dir, self.claims_dir):
            d.mkdir(parents=True, exist_ok=True)
        for o in self.load_accounts().get("owners", []):
            name = o.get("name")
            if name:
                try:
                    self.owner_delivery_root(name).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
        self.hide_system_dirs()

    def hide_system_dirs(self):
        """把共享盘里的 _系统 / _领取记录 / _交付记录 设为 Windows 隐藏属性（资源管理器默认不显示）。"""
        if os.name != "nt":
            return
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            FILE_ATTRIBUTE_HIDDEN = 0x2
            for d in (self.sys_dir, self.orders_dir, self.claims_dir):
                try:
                    if not d.exists():
                        continue
                    attrs = k32.GetFileAttributesW(str(d))
                    if attrs in (-1, 0xFFFFFFFF):
                        continue
                    if not (attrs & FILE_ATTRIBUTE_HIDDEN):
                        k32.SetFileAttributesW(str(d), attrs | FILE_ATTRIBUTE_HIDDEN)
                except Exception:
                    pass
        except Exception:
            pass

    def accounts_path(self) -> Path:
        return self.sys_dir / "accounts.json"

    def recycle_dir(self) -> Path:
        """软删除任务回收站：_系统/_回收站（保留原目录/快捷方式 + 领取记录 + meta）。"""
        return self.sys_dir / "_回收站"

    def log_op(self, op: str, actor: str, detail: dict = None):
        """任务大厅管理操作日志（追加写 _系统/ops.jsonl；失败不影响主流程）。"""
        try:
            self.ensure_layout()
            p = self.sys_dir / "ops.jsonl"
            with _file_lock(p):
                with open(p, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"at": now_iso(), "op": op, "by": actor, "detail": detail or {}},
                                       ensure_ascii=False) + "\n")
        except Exception:
            pass

    def log_order_event(self, order_id: str, ev: dict):
        """往某单 events.jsonl 追加一条事件（未知类型在状态重放时被忽略，不影响订单状态）。"""
        try:
            _append_event(self.order_dir(order_id), ev)
        except Exception:
            pass

    # ---------- 历史成片清理（清除缓存）

    @staticmethod
    def _parse_ts(ts):
        s = str(ts or "").strip()
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.replace("Z", ""))
        except Exception:
            try:
                return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
            except Exception:
                return None

    @staticmethod
    def _under_dir(path: Path, root: Path) -> bool:
        try:
            a = os.path.normcase(str(Path(path).resolve()))
            b = os.path.normcase(str(Path(root).resolve()))
            return a == b or a.startswith(b.rstrip("\\/") + os.sep)
        except Exception:
            return False

    def clean_delivered(self, owner: str, days: int = 15, include_all_locked: bool = False,
                        now: datetime = None, dry_run: bool = False) -> dict:
        """清理号主 {号主根}/成片交付 下超过保留期的成片文件（清除缓存）。

        安全规则：
          - 只删 owner_delivery_root(owner) 内的文件，绝不碰 _交付记录/_领取记录/素材/检测截图
          - 待确认(pending) / 已退回(returned) 订单的成片永不自动清理
          - 已锁定(locked)：按锁定时间 lockedAt（缺失回退 submittedAt）判断，超过 days 天删除；
            include_all_locked=True 时忽略天数，删除该号主全部已锁定的成片
          - 未匹配任何订单的孤立文件（旧版本 / 历史遗留）：按文件修改时间判断
          - days<=0 且未 include_all_locked 时不做任何删除
        返回 {deleted, bytes, files, skipped_pending, kept_locked, errors, dryRun}
        """
        days = int(days or 0)
        now = now or datetime.now()
        res = {"deleted": 0, "bytes": 0, "files": [], "skipped_pending": 0,
               "kept_locked": 0, "errors": [], "dryRun": bool(dry_run)}
        delivery_root = self.owner_delivery_root(owner)
        try:
            delivery_root = delivery_root.resolve()
        except Exception:
            pass
        if not delivery_root.is_dir():
            return res
        if days <= 0 and not include_all_locked:
            return res
        cutoff = now - timedelta(days=days) if days > 0 else None
        cutoff_epoch = cutoff.timestamp() if cutoff is not None else None

        orders = [o for o in self.all_orders() if o.get("owner") == owner]
        known = set()
        candidates = []  # (path, why)
        for o in orders:
            fp = o.get("filePath") or ""
            if not fp:
                continue
            p = Path(fp)
            try:
                rp = p.resolve()
            except Exception:
                rp = p
            key = os.path.normcase(str(rp))
            known.add(key)
            if not self._under_dir(rp, delivery_root):
                continue
            st = o.get("status")
            if st in ("pending", "returned"):
                res["skipped_pending"] += 1
                continue
            if st != "locked":
                continue
            if include_all_locked:
                if rp.exists() and rp.is_file():
                    candidates.append((rp, f"locked:{o.get('orderId')}"))
                continue
            ts = self._parse_ts(o.get("lockedAt")) or self._parse_ts(o.get("submittedAt"))
            if ts is None or cutoff is None or ts > cutoff:
                res["kept_locked"] += 1
                continue
            if rp.exists() and rp.is_file():
                candidates.append((rp, f"locked:{o.get('orderId')}:{o.get('lockedAt') or o.get('submittedAt')}"))

        # 孤立文件（不在任何订单最新 filePath 里）：按修改时间
        try:
            for f in delivery_root.rglob("*"):
                if not f.is_file():
                    continue
                try:
                    k = os.path.normcase(str(f.resolve()))
                except Exception:
                    k = os.path.normcase(str(f))
                if k in known:
                    continue
                if not self._under_dir(f, delivery_root):
                    continue
                if include_all_locked:
                    candidates.append((f, "orphan:all"))
                    continue
                if cutoff_epoch is None:
                    continue
                try:
                    if f.stat().st_mtime <= cutoff_epoch:
                        candidates.append((f, "orphan:mtime"))
                except OSError:
                    continue
        except OSError:
            pass

        seen = set()
        for rp, why in candidates:
            k = os.path.normcase(str(rp))
            if k in seen:
                continue
            seen.add(k)
            try:
                size = rp.stat().st_size
            except OSError:
                continue
            if not dry_run:
                try:
                    os.remove(rp)
                except OSError as e:
                    res["errors"].append(f"{rp.name}: {e}")
                    continue
                # 若上一级 YYYYMM 目录已空则顺手删除（仅空目录）
                try:
                    parent = rp.parent
                    if parent != delivery_root and not any(parent.iterdir()):
                        parent.rmdir()
                except Exception:
                    pass
            res["deleted"] += 1
            res["bytes"] += size
            try:
                rel = rp.relative_to(self.root).as_posix()
            except Exception:
                rel = str(rp)
            if len(res["files"]) < 500:
                res["files"].append(rel)
        if not dry_run and res["deleted"] > 0:
            self.log_op("clean_delivered", owner, {
                "days": days, "includeAllLocked": bool(include_all_locked),
                "deleted": res["deleted"], "bytes": res["bytes"], "files": res["files"][:60],
            })
        return res

    def clean_returned_videos(self, owner: str, dry_run: bool = False) -> dict:
        """单独清理【已退回(returned)】订单的成片文件（手动按钮用，不按保留天数、不看保留天数设置）。

        安全规则：
          - 只删 owner_delivery_root(owner) 内、属于该号主 status=returned 订单的最新成片文件；
          - 待确认/已锁定成片不动；台账(_交付记录)、检测截图、领取记录、素材都不动；
          - 订单记录与『已退回』状态保留（只是原成片文件被删，剪辑师重交新版本不受影响）。
        返回 {deleted, bytes, files, errors, missing, dryRun}
        """
        res = {"deleted": 0, "bytes": 0, "files": [], "errors": [], "missing": 0, "dryRun": bool(dry_run)}
        delivery_root = self.owner_delivery_root(owner)
        try:
            delivery_root = delivery_root.resolve()
        except Exception:
            pass
        if not delivery_root.is_dir():
            return res
        orders = [o for o in self.all_orders() if o.get("owner") == owner]
        seen = set()
        for o in orders:
            if o.get("status") != "returned":
                continue
            fp = (o.get("filePath") or "").strip()
            if not fp:
                continue
            p = Path(fp)
            try:
                rp = p.resolve()
            except Exception:
                rp = p
            if not self._under_dir(rp, delivery_root):
                continue
            k = os.path.normcase(str(rp))
            if k in seen:
                continue
            seen.add(k)
            if not rp.exists() or not rp.is_file():
                res["missing"] += 1
                continue
            try:
                size = rp.stat().st_size
            except OSError:
                continue
            if not dry_run:
                try:
                    os.remove(rp)
                except OSError as e:
                    res["errors"].append(f"{rp.name}: {e}")
                    continue
                try:
                    parent = rp.parent
                    if parent != delivery_root and not any(parent.iterdir()):
                        parent.rmdir()
                except Exception:
                    pass
            res["deleted"] += 1
            res["bytes"] += size
            try:
                rel = rp.relative_to(self.root).as_posix()
            except Exception:
                rel = str(rp)
            if len(res["files"]) < 500:
                res["files"].append(rel)
        if not dry_run and res["deleted"] > 0:
            try:
                self.log_op("clean_returned", owner, {
                    "deleted": res["deleted"], "bytes": res["bytes"],
                    "files": res["files"][:60],
                })
            except Exception:
                pass
        return res

    def load_accounts(self, fresh: bool = False) -> dict:
        if not fresh:
            hit = self._cache_get("_accounts_cache")
            if isinstance(hit, dict):
                hit.setdefault("version", 2)
                hit.setdefault("admins", [])
                hit.setdefault("owners", [])
                hit.setdefault("editors", [])
                return hit
        data = _read_json(self.accounts_path(), None)
        if not isinstance(data, dict):
            data = {}
        data.setdefault("version", 2)
        data.setdefault("admins", [])
        data.setdefault("owners", [])
        data.setdefault("editors", [])
        self._cache_put("_accounts_cache", data)
        return data

    def save_accounts(self, data: dict):
        self.ensure_layout()
        data = dict(data or {})
        data.setdefault("version", 2)
        data.setdefault("admins", [])
        data.setdefault("owners", [])
        data.setdefault("editors", [])
        _write_json_atomic(self.accounts_path(), data)
        self._cache_put("_accounts_cache", data)
        self.ensure_layout()  # 按新账号在各号主目录下建成片交付目录

    # ---------- 管理员（独立于号主/剪辑师；纯管理，不接单）

    def admin_names(self):
        return [str(a.get("name") or "") for a in self.load_accounts().get("admins", []) if a.get("name")]

    def has_admin(self) -> bool:
        return bool(self.admin_names())

    def admin_record(self, name: str):
        for a in self.load_accounts().get("admins", []):
            if a.get("name") == name:
                return a
        return None

    def create_admin(self, name: str, password: str) -> dict:
        """创建管理员（仅在尚无管理员时可用，或由管理员在管理中心添加）。"""
        name = (name or "").strip()
        if not name:
            raise ValueError("管理员名称不能为空")
        if len(name) > 24 or any(ch in name for ch in "（）()/\\:*?\"<>|"):
            raise ValueError("管理员名称不能超过 24 字，且不能包含括号、斜杠等特殊字符")
        import security
        problem = security.password_problem(password, name)
        if problem:
            raise ValueError(problem)
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            if any(a.get("name") == name for a in data.get("admins", [])):
                raise ValueError(f"管理员「{name}」已存在")
            rec = security.hash_password(password)
            rec.update({"name": name, "createdAt": now_iso(), "mustChangePwd": False,
                        "failedCount": 0, "lockedUntil": 0})
            data.setdefault("admins", []).append(rec)
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        try:
            self.log_op("admin_create", name, {"admin": name})
        except Exception:
            pass
        return data

    def verify_admin(self, name: str, password: str):
        """校验管理员账号密码。返回 (ok: bool, msg: str)。

        连续失败 5 次锁定 5 分钟（记录在共享盘，换电脑也生效）；成功后清零。
        """
        import time as _time

        import security
        name = (name or "").strip()
        if not name:
            return False, "请填写管理员名称"
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            admins = data.get("admins", [])
            rec = next((a for a in admins if a.get("name") == name), None)
            if rec is None:
                return False, f"未找到管理员「{name}」"
            now = _time.time()
            locked_until = float(rec.get("lockedUntil") or 0)
            if locked_until > now:
                left = int(locked_until - now) + 1
                return False, f"密码错误次数过多，已锁定，请 {left} 秒后再试"
            if not security.verify_password(password, rec):
                fails = int(rec.get("failedCount") or 0) + 1
                rec["failedCount"] = fails
                if fails >= security.LOCK_MAX_FAILS:
                    rec["lockedUntil"] = now + security.LOCK_SECONDS
                    rec["failedCount"] = 0
                    _write_json_atomic(self.accounts_path(), data)
                    self._cache_put("_accounts_cache", data)
                    return False, f"密码连续错误 {security.LOCK_MAX_FAILS} 次，已锁定 {security.LOCK_SECONDS // 60} 分钟"
                _write_json_atomic(self.accounts_path(), data)
                self._cache_put("_accounts_cache", data)
                left_n = security.LOCK_MAX_FAILS - fails
                return False, f"密码错误（还可试 {left_n} 次）"
            rec["failedCount"] = 0
            rec["lockedUntil"] = 0
            rec["lastLoginAt"] = now_iso()
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        try:
            self.log_op("admin_login", name, {"admin": name})
        except Exception:
            pass
        return True, ""

    def change_admin_password(self, name: str, old_password: str, new_password: str) -> dict:
        import security
        name = (name or "").strip()
        ok, msg = self.verify_admin(name, old_password)
        if not ok:
            raise ValueError(msg or "原密码不正确")
        problem = security.password_problem(new_password, name)
        if problem:
            raise ValueError(problem)
        if old_password == new_password:
            raise ValueError("新密码不能与原密码相同")
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            for a in data.get("admins", []):
                if a.get("name") == name:
                    rec = security.hash_password(new_password)
                    a.update(rec)
                    a["mustChangePwd"] = False
                    a["pwdChangedAt"] = now_iso()
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        try:
            self.log_op("admin_change_pwd", name, {"admin": name})
        except Exception:
            pass
        return data

    def set_admin_password(self, name: str, new_password: str) -> dict:
        """重置管理员密码（管理员在管理中心重置）/ 创建或重置（reset_admin.py 工具用）。"""
        import security
        name = (name or "").strip()
        if not name:
            raise ValueError("管理员名称不能为空")
        problem = security.password_problem(new_password, name)
        if problem:
            raise ValueError(problem)
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            rec = security.hash_password(new_password)
            found = False
            for a in data.get("admins", []):
                if a.get("name") == name:
                    a.update(rec)
                    a["failedCount"] = 0
                    a["lockedUntil"] = 0
                    a["pwdChangedAt"] = now_iso()
                    a["mustChangePwd"] = False
                    found = True
            if not found:
                rec.update({"name": name, "createdAt": now_iso(), "mustChangePwd": False,
                            "failedCount": 0, "lockedUntil": 0})
                data.setdefault("admins", []).append(rec)
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        try:
            self.log_op("admin_set_pwd", name, {"admin": name})
        except Exception:
            pass
        return data

    def remove_admin(self, name: str, by: str = "") -> dict:
        name = (name or "").strip()
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            admins = data.get("admins", [])
            kept = [a for a in admins if a.get("name") != name]
            if len(kept) == len(admins):
                raise ValueError(f"管理员「{name}」不存在")
            if not kept:
                raise ValueError("至少保留一个管理员")
            data["admins"] = kept
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        try:
            self.log_op("admin_remove", by or "系统", {"admin": name})
        except Exception:
            pass
        return data

    def remove_owner(self, name: str, by: str = "") -> dict:
        """删除号主（管理员在管理中心操作）；历史交付记录保留。"""
        name = (name or "").strip()
        if not name:
            raise ValueError("号主名字不能为空")
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            owners = data.get("owners", [])
            kept = [o for o in owners if o.get("name") != name]
            if len(kept) == len(owners):
                raise ValueError(f"号主「{name}」不存在")
            data["owners"] = kept
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        try:
            self.log_op("owner_remove", by or "系统", {"owner": name})
        except Exception:
            pass
        return data

    # ---------- 全局设置（共享盘 _系统/settings.json）

    def settings_path(self) -> Path:
        return self.sys_dir / "settings.json"

    def load_settings(self, fresh: bool = False) -> dict:
        import gsettings
        if not fresh:
            hit = self._cache_get("_settings_cache")
            if isinstance(hit, dict):
                try:
                    gsettings.apply(hit)
                except Exception:
                    pass
                return hit
        raw = _read_json(self.settings_path(), None)
        data = gsettings.normalize(raw)
        self._cache_put("_settings_cache", data)
        try:
            gsettings.apply(data)
        except Exception:
            pass
        return data

    def save_settings(self, data: dict) -> dict:
        import gsettings
        self.ensure_layout()
        norm = gsettings.normalize(data)
        with _file_lock(self.settings_path()):
            _write_json_atomic(self.settings_path(), norm)
        self._cache_put("_settings_cache", norm)
        try:
            gsettings.apply(norm)
        except Exception:
            pass
        return norm

    # ---------- 备份（把 _系统 关键数据打包 zip，防止误删）

    def backup_system(self, keep: int = 7) -> dict:
        """把 accounts.json / groups.json / settings.json / _系统 下非备份数据打包到 _系统/备份/。

        返回 {ok, file, size, kept, deleted}。
        """
        import zipfile
        keep = max(1, int(keep or 7))
        self.ensure_layout()
        bdir = self.sys_dir / "备份"
        bdir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = bdir / f"backup_{ts}.zip"
        n = 0
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in self.sys_dir.rglob("*"):
                if not p.is_file():
                    continue
                try:
                    rel = p.relative_to(self.sys_dir)
                except Exception:
                    continue
                parts = rel.parts
                if parts and parts[0] == "备份":
                    continue
                if rel.suffix.lower() in (".lock",) or ".tmp" in p.name:
                    continue
                if p.stat().st_size > 80 * 1024 * 1024:
                    continue
                zf.write(p, rel.as_posix())
                n += 1
        # 清理旧备份
        files = sorted(bdir.glob("backup_*.zip"), key=lambda x: x.name)
        removed = 0
        while len(files) > keep:
            old = files.pop(0)
            try:
                old.unlink()
                removed += 1
            except OSError:
                break
        try:
            self.log_op("backup", "管理员", {"file": out.name, "files": n, "kept": len(files), "removed": removed})
        except Exception:
            pass
        return {"ok": True, "file": str(out), "size": out.stat().st_size if out.exists() else 0,
                "files": n, "kept": len(files), "deleted": removed}

    def update_owner_root(self, name: str, root_value: str) -> dict:
        """号主自定目录：只更新 accounts.json 里自己那一项的 root（带锁）。"""
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            found = False
            for o in data.get("owners", []):
                if o.get("name") == name:
                    o["root"] = root_value
                    found = True
            if not found:
                data.setdefault("owners", []).append({"name": name, "root": root_value})
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        self.ensure_layout()
        return data

    def list_owner_dirs(self):
        """共享盘根下可供号主选择的目录（排除系统/隐藏目录）。"""
        out = []
        try:
            for d in sorted(self.root.iterdir(), key=lambda p: p.name):
                if not d.is_dir():
                    continue
                if d.name.startswith(("_", ".", "$")):
                    continue
                if d.name in ("System Volume Information",):
                    continue
                out.append(d.name)
        except OSError:
            pass
        return out

    def ensure_default_accounts(self):
        """开源版不自动创建任何账号：首次启动由管理员创建管理员账号，再在管理中心建号主/剪辑师。"""
        return None

    def add_owner(self, name: str, root_value: str = "") -> dict:
        """新增号主（任意现任号主在设置里可操作）；已存在/名字非法则抛错。"""
        name = (name or "").strip()
        if not name:
            raise ValueError("号主名字不能为空")
        if any(ch in name for ch in "（）()/\\:*?\"<>|"):
            raise ValueError("号主名字不能包含括号、斜杠等特殊字符")
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            if any(o.get("name") == name for o in data.get("owners", [])):
                raise ValueError(f"号主「{name}」已存在")
            data.setdefault("owners", []).append({"name": name, "root": (root_value or name).strip() or name})
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        self.ensure_layout()
        return data

    def add_editor(self, name: str, default_owner: str = "") -> dict:
        """新增剪辑师（任意现任号主在设置里可操作）；已存在/名字非法则抛错。"""
        name = (name or "").strip()
        if not name:
            raise ValueError("剪辑师名字不能为空")
        if any(ch in name for ch in "（）()/\\:*?\"<>|"):
            raise ValueError("剪辑师名字不能包含括号、斜杠等特殊字符")
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            if any(e.get("name") == name for e in data.get("editors", [])):
                raise ValueError(f"剪辑师「{name}」已存在")
            owners = [o.get("name") for o in data.get("owners", []) if o.get("name")]
            default_owner = (default_owner or "").strip()
            if default_owner and default_owner not in owners:
                raise ValueError(f"默认号主「{default_owner}」不在号主名单里")
            data.setdefault("editors", []).append(
                {"name": name, "owners": [default_owner] if default_owner else []}
            )
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        self.ensure_layout()
        return data

    def remove_editor(self, name: str) -> dict:
        """删除剪辑师身份（任意现任号主可操作）；不存在则抛错。历史交付记录保留。"""
        name = (name or "").strip()
        if not name:
            raise ValueError("剪辑师名字不能为空")
        self.ensure_layout()
        with _file_lock(self.accounts_path()):
            data = self.load_accounts(fresh=True)
            eds = data.get("editors", [])
            kept = [e for e in eds if e.get("name") != name]
            if len(kept) == len(eds):
                raise ValueError(f"剪辑师「{name}」不存在")
            data["editors"] = kept
            _write_json_atomic(self.accounts_path(), data)
            self._cache_put("_accounts_cache", data)
        return data

    def editor_claimed_groups(self, editor_name: str):
        """剪辑师已领取任务里识别出的客户群（最近领取在前、按 号主+客户群 去重）。

        返回 list[dict]：groupKey / owner / baseName / newName / claimedAt / date / contractId
        """
        recs = []
        try:
            files = list(self.claims_dir.glob("*.json"))
        except OSError:
            return []
        for p in files:
            rec = _read_json(p, None)
            if not isinstance(rec, dict):
                continue
            if rec.get("claimedBy") != editor_name:
                continue
            if rec.get("status") == "released":  # 已放弃的任务不再算“已领客群”
                continue
            if not (rec.get("groupKey") or "").strip():
                continue
            rec = dict(rec)
            try:
                rec["_mt"] = p.stat().st_mtime  # 同秒内多次领取时按文件修改时间细化先后
            except OSError:
                rec["_mt"] = 0
            recs.append(rec)
        recs.sort(key=lambda r: (r.get("claimedAt") or "", r.get("_mt") or 0), reverse=True)
        out = []
        seen = set()
        for rec in recs:
            owner = rec.get("owner") or ""
            gkey = (rec.get("groupKey") or "").strip()
            key = (owner, gkey)
            if key in seen:
                continue
            seen.add(key)
            gname = (rec.get("groupName") or "").strip()
            if not gname:
                base = (rec.get("baseName") or "").strip()
                gname = naming.customer_group_name(base) if base else gkey
            out.append({
                "groupKey": gkey,
                "groupName": gname,
                "owner": owner,
                "baseName": rec.get("baseName") or "",
                "newName": rec.get("newName") or "",
                "originalName": rec.get("originalName") or "",
                "claimedAt": rec.get("claimedAt") or "",
                "date": rec.get("date") or "",
                "contractId": rec.get("contractId") or "",
            })
        return out

    def owner_names(self):
        return [o.get("name", "") for o in self.load_accounts().get("owners", []) if o.get("name")]

    def editor_names(self):
        return [e.get("name", "") for e in self.load_accounts().get("editors", []) if e.get("name")]

    def editor_owners(self, editor_name: str):
        for e in self.load_accounts().get("editors", []):
            if e.get("name") == editor_name:
                return list(e.get("owners", []))
        return []

    def owner_root(self, owner_name: str) -> Path:
        """号主根目录：root 可为相对共享盘根的目录名（如 张三），也可为绝对路径（如 Z:/张三）。"""
        raw = None
        for o in self.load_accounts().get("owners", []):
            if o.get("name") == owner_name:
                raw = o.get("root") or owner_name
                break
        if raw is None:
            raw = owner_name
        s = str(raw).strip()
        p = Path(s)
        if p.is_absolute() or re.match(r"^[A-Za-z]:[\\/]", s) or s.startswith("\\\\"):
            return p
        return self.root / s

    # ---------- groups / contracts

    def groups_path(self) -> Path:
        return self.sys_dir / "groups.json"

    # ---------- 启动迁移标记（本机 data/migrations.json，按共享盘根目录区分）

    def _migrations_marker_path(self) -> Path:
        try:
            import config as _cfg
            d = Path(_cfg.data_dir())
        except Exception:
            import tempfile
            d = Path(tempfile.gettempdir()) / "frametally_migrations"
        return d / "migrations.json"

    def _mig_root_key(self) -> str:
        try:
            return str(Path(self.root).resolve())
        except Exception:
            return str(self.root)

    def _migrations_data(self) -> dict:
        try:
            p = self._migrations_marker_path()
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def migration_done(self, name: str) -> bool:
        """本机是否已对当前共享盘执行过某项一次性启动迁移（执行成功一次后不再重复全量读单）。"""
        try:
            done = self._migrations_data().get("done")
            ent = done.get(self._mig_root_key()) if isinstance(done, dict) else None
            return bool(isinstance(ent, dict) and ent.get(name))
        except Exception:
            return False

    def mark_migration_done(self, name: str):
        try:
            p = self._migrations_marker_path()
            data = self._migrations_data()
            done = data.get("done") if isinstance(data.get("done"), dict) else {}
            rk = self._mig_root_key()
            ent = done.get(rk) if isinstance(done.get(rk), dict) else {}
            ent[name] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            done[rk] = ent
            data["done"] = done
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(str(tmp), str(p))
        except Exception:
            pass

    def load_groups(self, fresh: bool = False) -> dict:
        if not fresh:
            hit = self._cache_get("_groups_cache")
            if isinstance(hit, dict):
                hit.setdefault("groups", {})
                hit.setdefault("aliases", {})
                return hit
        data = _read_json(self.groups_path(), None)
        if not isinstance(data, dict):
            data = {}
        data.setdefault("groups", {})
        data.setdefault("aliases", {})
        self._cache_put("_groups_cache", data)
        return data

    def save_groups(self, data: dict):
        self.ensure_layout()
        _write_json_atomic(self.groups_path(), data)
        self._cache_put("_groups_cache", data)

    def resolve_group_key(self, owner: str, key: str, full_name: str = "",
                          is_repurchase: bool = False, started_on: str = "") -> str:
        """把任务解析出的候选群键映射到 groups.json 里实际的客户群键（见 naming.resolve_group_key）。"""
        try:
            groups = self.load_groups().get("groups", {})
        except Exception:
            groups = {}
        return naming.resolve_group_key(groups, owner, key, full_name, is_repurchase, started_on)

    def split_legacy_groups(self) -> dict:
        """把旧版归并键（去日期前缀）下混在一起的不同日期群拆开（幂等，启动时后台执行）。

        旧版 customer_group_key 去掉日期前缀，导致 11.25 示例客户群A… 与 12.11 示例客户群B… 共用一个群键：
        订单/领取记录里各自仍带完整群名（groupName），据此把非主群名的订单与领取记录拆到独立的
        客户群（键=完整群名）。主群名保留原群条目、原键、原合同与自定义设置，其余新群复制合同。
        订单只追加 group_change 事件（不改写 v*.json），可回溯。写入前备份 groups.json。
        """
        res = {"split": [], "movedOrders": 0, "movedClaims": 0, "backup": ""}
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            groups = data.get("groups") or {}
            if not isinstance(groups, dict):
                groups = {}
            try:
                orders = self.all_orders()
            except Exception:
                orders = []
            claim_items = []
            try:
                for p in self.claims_dir.glob("*.json"):
                    rec = _read_json(p, None)
                    if isinstance(rec, dict):
                        claim_items.append((p, rec))
            except OSError:
                claim_items = []

            plans = []
            for k, g in list(groups.items()):
                if not isinstance(g, dict):
                    continue
                primary = naming.customer_group_name((g.get("name") or "").strip()) or (k or "").strip()
                members = set()
                if primary:
                    members.add(primary)
                g_orders = []
                for o in orders:
                    if (o.get("groupKey") or "") != k:
                        continue
                    n = naming.customer_group_name((o.get("groupName") or "").strip())
                    if n:
                        members.add(n)
                        g_orders.append((o, n))
                g_claims = []
                for p, rec in claim_items:
                    if (rec.get("groupKey") or "").strip() != k:
                        continue
                    n = naming.customer_group_name((rec.get("groupName") or "").strip())
                    if n:
                        members.add(n)
                        g_claims.append((p, rec, n))
                if len(members) <= 1:
                    continue
                if primary not in members:
                    primary = sorted(members)[0]
                targets = [n for n in sorted(members) if n != primary and n != k]
                if not targets:
                    continue
                plans.append((k, g, primary, targets, g_orders, g_claims))

            if not plans:
                return res
            # 备份 groups.json
            try:
                bak_dir = self.sys_dir / "备份"
                bak_dir.mkdir(parents=True, exist_ok=True)
                bp = bak_dir / f"groups_before_split_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
                bp.write_bytes(self.groups_path().read_bytes())
                res["backup"] = str(bp)
            except Exception:
                pass
            ts = now_iso()
            moved_claims_paths = set()
            for k, g, primary, targets, g_orders, g_claims in plans:
                created_keys = []
                for n in targets:
                    if n in groups:
                        continue
                    contracts = copy.deepcopy(g.get("contracts") or [])
                    ng = {"key": n, "owner": g.get("owner") or "", "name": n, "contracts": contracts}
                    groups[n] = ng
                    created_keys.append(n)
                if not created_keys:
                    continue
                created = set(created_keys)
                # 订单：追加 group_change 事件改挂到新群
                for o, n in g_orders:
                    if n not in created:
                        continue
                    ev = {"ts": ts, "type": "group_change", "v": int(o.get("version") or 1),
                          "by": "系统自动拆分", "fromKey": k,
                          "fromName": o.get("groupName") or primary,
                          "toKey": n, "toName": n,
                          "contractId": o.get("contractId") or "",
                          "migrate": "split_date_groups"}
                    try:
                        _append_event(self.order_dir(o["orderId"]), ev)
                        res["movedOrders"] += 1
                    except Exception:
                        pass
                # 领取记录：改当前记录 groupKey（history 快照保持原样）
                for p, rec, n in g_claims:
                    if n not in created:
                        continue
                    try:
                        r2 = dict(rec)
                        r2["groupKey"] = n
                        tk = r2.get("taskKey") or p.stem
                        self.save_claim(tk, r2)
                        moved_claims_paths.add(str(p))
                        res["movedClaims"] += 1
                    except Exception:
                        pass
                res["split"].append({"key": k, "primary": primary, "newKeys": created_keys,
                                     "movedOrders": sum(1 for o, n in g_orders if n in created),
                                     "movedClaims": sum(1 for p, r, n in g_claims if n in created)})
            if res["split"]:
                self.save_groups(data)
            if res["split"]:
                try:
                    self.log_op("split_legacy_groups", "系统", res)
                except Exception:
                    pass
            return res

    def merge_duplicate_groups(self) -> dict:
        """把带复制后缀的客群（如「12.11示例客户群 (2)」）合并回原客群（幂等，启动后台执行）。

        根因：Windows/SMB 复制任务快捷方式会在文件名末尾自动加 (2)；解析客群名时它被当成客群名的一部分，
        生成了新的群键，导致同一个客户群在统计里被拆成多行。
        做法：去后缀后同名（同号主）的群视为同一客户群：
          - 订单追加 group_change 事件改挂到目标群（任何状态，含已退回），contractId 一并映射到目标群合同；
          - 领取记录 groupKey / contractId 改到目标群；
          - 合同并入目标群（同 startedOn 视为同一期；复购新增一期并重新编号；非复购挂目标群最新一期，
            与正常登记交付的规则一致）；
          - 源键从 groups / hiddenGroups 删除；写入前备份 groups.json。
        """
        res = {"merged": [], "movedOrders": 0, "movedClaims": 0, "backup": ""}
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            groups = data.get("groups") or {}
            if not isinstance(groups, dict):
                groups = {}
            hidden = data.get("hiddenGroups")
            if not isinstance(hidden, dict):
                hidden = {}
            try:
                orders = self.all_orders()
            except Exception:
                orders = []
            claim_items = []
            try:
                for p in self.claims_dir.glob("*.json"):
                    rec = _read_json(p, None)
                    if isinstance(rec, dict):
                        claim_items.append((p, rec))
            except OSError:
                claim_items = []

            # 需要归一的键：groups 键/名字带后缀、hiddenGroups 键带后缀、订单 groupKey 带后缀
            dirty_keys = {}
            for k, g in groups.items():
                if not isinstance(g, dict):
                    continue
                kn = naming.strip_dup_suffix(k)
                nm = naming.strip_dup_suffix((g.get("name") or "").strip())
                if kn != k or nm != (g.get("name") or "").strip():
                    dirty_keys.setdefault(k, {"name": (g.get("name") or "").strip() or k,
                                             "owner": (g.get("owner") or "").strip()})
            for hk in list(hidden.keys()):
                if naming.strip_dup_suffix(hk) != hk:
                    hg = hidden.get(hk) or {}
                    dirty_keys.setdefault(hk, {"name": (hg.get("name") or "").strip() or hk,
                                               "owner": (hg.get("owner") or "").strip()})
            for o in orders:
                gk = (o.get("groupKey") or "").strip()
                if gk and naming.strip_dup_suffix(gk) != gk:
                    dirty_keys.setdefault(gk, {"name": (o.get("groupName") or "").strip() or gk,
                                               "owner": (o.get("owner") or "").strip()})
            if not dirty_keys and not any(naming.strip_dup_suffix(hk) != hk for hk in hidden.keys()):
                return res

            # 备份 groups.json（仅在确实要合并时）
            try:
                bak_dir = self.sys_dir / "备份"
                bak_dir.mkdir(parents=True, exist_ok=True)
                bp = bak_dir / f"groups_before_merge_dup_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
                bp.write_bytes(self.groups_path().read_bytes())
                res["backup"] = str(bp)
            except Exception:
                pass

            def pick_target(k, owner, norm_key, norm_name):
                """同号主下找「去后缀后同名/同键」的干净目标群（不含自己）。"""
                fallback = ""
                for tk, tg in groups.items():
                    if tk == k or not isinstance(tg, dict):
                        continue
                    if naming.strip_dup_suffix(tk) != tk:
                        continue      # 目标自己也是带后缀的，等它先被归一
                    towner = (tg.get("owner") or "").strip()
                    if owner and towner and owner != towner:
                        continue
                    tn = naming.strip_dup_suffix((tg.get("name") or "").strip())
                    if norm_key and tk == norm_key:
                        return tk
                    if norm_name and tn and tn == norm_name:
                        fallback = fallback or tk
                return fallback

            ts = now_iso()
            moved_order_ids = set()
            moved_claims = set()
            changed = False
            for _round in range(4):
                progress = False
                for k in list(dirty_keys.keys()):
                    g = groups.get(k) if isinstance(groups.get(k), dict) else None
                    src_name = ((g or {}).get("name") or "").strip() or dirty_keys[k].get("name") or k
                    owner = ((g or {}).get("owner") or "").strip() or dirty_keys[k].get("owner") or ""
                    norm_key = naming.strip_dup_suffix(k)
                    norm_name = naming.strip_dup_suffix(src_name)
                    tkey = pick_target(k, owner, norm_key, norm_name)
                    if not tkey:
                        if norm_key == k:
                            # 仅名字带后缀（键干净）：直接把名字改干净
                            if g is not None and (g.get("name") or "").strip() != norm_name and norm_name:
                                g["name"] = norm_name
                                changed = True
                                progress = True
                            dirty_keys.pop(k, None)
                            continue
                        if norm_key in groups and isinstance(groups.get(norm_key), dict):
                            continue      # 目标也是脏的，下一轮处理
                        # 没有同名群：以去后缀的键新建目标群，走统一合并
                        groups[norm_key] = {"key": norm_key, "owner": owner,
                                            "name": norm_name or norm_key, "contracts": []}
                        tkey = norm_key
                    if tkey == k:
                        dirty_keys.pop(k, None)
                        continue
                    tgt = groups.get(tkey)
                    if not isinstance(tgt, dict):
                        tgt = {"key": tkey, "owner": owner, "name": norm_name or tkey, "contracts": []}
                        groups[tkey] = tgt
                    tcontracts = tgt.setdefault("contracts", [])
                    # ---- 合同映射：源合同 id -> 目标合同 id
                    cmap = {}
                    for sc in ((g or {}).get("contracts") or []):
                        if not isinstance(sc, dict):
                            continue
                        sid = (sc.get("id") or "").strip()
                        if not sid:
                            continue
                        # 同 startedOn 视为同一期
                        hit = None
                        for tc in tcontracts:
                            if tc.get("startedOn") and tc.get("startedOn") == sc.get("startedOn"):
                                hit = tc
                                break
                        if hit is None and sc.get("isRepurchase"):
                            n = len(tcontracts) + 1
                            nc = copy.deepcopy(sc)
                            nc["id"] = f"{tkey}#{n}"
                            while any(tc.get("id") == nc["id"] for tc in tcontracts):
                                n += 1
                                nc["id"] = f"{tkey}#{n}"
                            tcontracts.append(nc)
                            hit = nc
                        elif hit is None and tcontracts:
                            hit = tcontracts[-1]      # 非复购：挂最新一期（与正常登记交付一致）
                        elif hit is None:
                            nc = copy.deepcopy(sc)     # 目标群还没有合同：沿用源合同
                            tcontracts.append(nc)
                            hit = nc
                        cmap[sid] = (hit or {}).get("id") or ""
                    latest_tid = (tcontracts[-1].get("id") if tcontracts else "") or ""

                    # ---- 订单改挂（任何状态，含已退回）
                    n_ord = 0
                    for o in orders:
                        if (o.get("groupKey") or "").strip() != k:
                            continue
                        oid = o.get("orderId") or ""
                        if not oid or oid in moved_order_ids:
                            continue
                        cur_cid = (o.get("contractId") or "").strip()
                        new_cid = cmap.get(cur_cid) or latest_tid
                        ev = {"ts": ts, "type": "group_change", "v": int(o.get("version") or 1),
                              "by": "系统自动合并", "fromKey": k,
                              "fromName": (o.get("groupName") or "").strip() or src_name,
                              "toKey": tkey, "toName": (tgt.get("name") or "").strip() or norm_name or tkey,
                              "contractId": new_cid, "migrate": "merge_dup_suffix"}
                        try:
                            _append_event(self.order_dir(oid), ev)
                            moved_order_ids.add(oid)
                            n_ord += 1
                        except Exception:
                            pass
                    # ---- 领取记录改挂
                    n_cl = 0
                    for p, rec in claim_items:
                        if (rec.get("groupKey") or "").strip() != k:
                            continue
                        sp = str(p)
                        if sp in moved_claims:
                            continue
                        try:
                            r2 = dict(rec)
                            r2["groupKey"] = tkey
                            cur_cid = (r2.get("contractId") or "").strip()
                            if cur_cid:
                                r2["contractId"] = cmap.get(cur_cid) or latest_tid
                            self.save_claim(r2.get("taskKey") or p.stem, r2)
                            moved_claims.add(sp)
                            n_cl += 1
                        except Exception:
                            pass

                    # ---- 删除源群 / 清理隐藏墓碑
                    groups.pop(k, None)
                    hidden.pop(k, None)
                    dirty_keys.pop(k, None)
                    res["movedOrders"] += n_ord
                    res["movedClaims"] += n_cl
                    res["merged"].append({"from": k, "to": tkey, "orders": n_ord, "claims": n_cl})
                    changed = True
                    progress = True
                if not progress:
                    break

            # 遗留：hiddenGroups 里带后缀但已无对应群/订单的墓碑
            for hk in list(hidden.keys()):
                if naming.strip_dup_suffix(hk) != hk and hk not in groups:
                    hidden.pop(hk, None)

            if changed or res["merged"]:
                try:
                    self.save_groups(data)
                except Exception:
                    raise
            if res["merged"] or res["movedOrders"]:
                try:
                    self.log_op("merge_duplicate_groups", "系统", res)
                except Exception:
                    pass
            return res

    def register_contract(self, key: str, owner: str, started_on: str = "", period: str = "",
                          is_repurchase: bool = False, label: str = "", full_name: str = ""):
        """登记一次 领取/交付 对应的客户群 + 合同期次。

        返回 (group, contract, created_contract, created_group)
        规则：
          - 新客户群 → 建首单合同
          - 已存在：给了同 started_on 的合同 → 用它
                     标了复购 → 新建 复购N 合同
                     否则 → 挂到最新一期合同
        full_name: 完整客群名称（显示用，保留日期前缀）；groups.json 的 name 字段保存最新一期完整名。
        """
        key = (key or "").strip()
        if not key:
            return None, None, False, False
        full_name = (full_name or "").strip()
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            groups = data["groups"]
            # 该客群曾从累计表删除（hiddenGroups 墓碑）：再次登记交付即恢复显示
            try:
                (data.get("hiddenGroups") or {}).pop(key, None)
            except Exception:
                pass
            created_group = False
            created_contract = False
            g = groups.get(key)
            if g is None:
                g = {"key": key, "owner": owner, "name": full_name or key, "contracts": []}
                groups[key] = g
                created_group = True
            elif full_name:
                g["name"] = full_name
            started_on = started_on or today_iso()
            contracts = g["contracts"]
            contract = None
            if not contracts:
                contract = {"id": f"{key}#1", "label": "首单", "startedOn": started_on,
                            "period": period or "", "isRepurchase": False}
                contracts.append(contract)
                created_contract = True
            else:
                for c in contracts:
                    if started_on and c.get("startedOn") == started_on:
                        contract = c
                        break
                if contract is None and is_repurchase:
                    n = sum(1 for c in contracts if c.get("isRepurchase")) + 1
                    contract = {"id": f"{key}#{len(contracts) + 1}", "label": label or f"复购{n}",
                                "startedOn": started_on, "period": period or "", "isRepurchase": True}
                    contracts.append(contract)
                    created_contract = True
                if contract is None:
                    contract = contracts[-1]
            if owner and not g.get("owner"):
                g["owner"] = owner
            self.save_groups(data)
        return g, contract, created_contract, created_group

    def list_contracts(self, key: str):
        g = self.load_groups()["groups"].get(key)
        return list(g.get("contracts", [])) if g else []

    def set_group_name(self, key: str, full_name: str):
        """更新客户群显示用的完整名称（已有客户群才更新；不新建客户群）。"""
        key = (key or "").strip()
        full_name = (full_name or "").strip()
        if not key or not full_name:
            return
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            g = data["groups"].get(key)
            if isinstance(g, dict) and (g.get("name") or "") != full_name:
                g["name"] = full_name
                self.save_groups(data)

    def set_group_note(self, key: str, note: str):
        """保存客户群备注（groups.json 对应客户群条目的 note 字段；空白则清除）。"""
        key = (key or "").strip()
        if not key:
            return False
        note = (note or "").strip()
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            g = data["groups"].get(key)
            if not isinstance(g, dict):
                return False
            if note == (g.get("note") or "").strip():
                return True
            if note:
                g["note"] = note
            else:
                g.pop("note", None)
            self.save_groups(data)
        return True

    def find_contract(self, key: str, contract_id: str):
        for c in self.list_contracts(key):
            if c.get("id") == contract_id:
                return c
        return None

    # ---------- 客户群统计自定义（显示名 / 条数调整 / 套餐期到期覆盖 / 计条规则）

    def group_count_rule(self, key: str):
        """读取客户群自定义计条规则（groups[key].countRule）；未设置返回 None。"""
        key = (key or "").strip()
        if not key:
            return None
        try:
            g = self.load_groups().get("groups", {}).get(key) or {}
        except Exception:
            return None
        rule = g.get("countRule")
        if isinstance(rule, dict) and str(rule.get("type") or "default").strip().lower() not in ("", "default", "none"):
            return rule
        return None

    def set_group_custom(self, key: str, patch: dict, owner: str = "", base_name: str = ""):
        """保存客户群统计自定义（displayName / note / countAdjust / periodAdjust /
        periodOverride / expiryOverride / countRule）。

        patch 里的值为 None 或空字符串表示清除该自定义项（恢复自动）；未出现在 patch 的键保持不变。
        返回更新后的 group dict；失败返回 None。
        """
        key = (key or "").strip()
        if not key or key == "未归类" or not isinstance(patch, dict):
            return None
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            groups = data["groups"]
            g = groups.get(key)
            if not isinstance(g, dict):
                g = {"key": key, "owner": owner or "", "name": (base_name or key), "contracts": []}
                groups[key] = g
                # 曾被删除的客群重新设置时恢复显示
                try:
                    (data.get("hiddenGroups") or {}).pop(key, None)
                except Exception:
                    pass

            def _txt(v):
                return str(v if v is not None else "").strip()

            if "displayName" in patch:
                v = _txt(patch.get("displayName"))
                if v:
                    g["displayName"] = v
                else:
                    g.pop("displayName", None)
            if "note" in patch:
                v = _txt(patch.get("note"))
                if v:
                    g["note"] = v
                else:
                    g.pop("note", None)
            for fld in ("periodOverride", "expiryOverride"):
                if fld in patch:
                    v = _txt(patch.get(fld))
                    if v:
                        g[fld] = v
                    else:
                        g.pop(fld, None)
            for fld in ("countAdjust", "periodAdjust"):
                if fld in patch:
                    v = patch.get(fld)
                    if v is None or v == "":
                        g.pop(fld, None)
                    else:
                        try:
                            g[fld] = int(v)
                        except Exception:
                            pass
            if "countRule" in patch:
                r = patch.get("countRule")
                if isinstance(r, dict) and str(r.get("type") or "default").strip().lower() not in ("", "default", "none"):
                    rr = {"type": str(r.get("type")).strip().lower()}
                    if r.get("value") not in (None, ""):
                        rr["value"] = r.get("value")
                    g["countRule"] = rr
                else:
                    g.pop("countRule", None)
            if owner and not g.get("owner"):
                g["owner"] = owner
            self.save_groups(data)
        return g

    def delete_group(self, key: str, by: str = ""):
        """从『客户群累计』中删除客户群：groups.json 把该客群移到 hiddenGroups 墓碑。

        - 历史单据/条数不动（仍在台账与表1），表2 不再显示该客群；
        - 该客群之后若再次登记交付（register_contract）会自动恢复显示并重新累计。
        返回 True/False。
        """
        key = (key or "").strip()
        if not key or key == "未归类":
            return False
        self.ensure_layout()
        with _file_lock(self.groups_path()):
            data = self.load_groups(fresh=True)
            groups = data.setdefault("groups", {})
            g = groups.pop(key, None)
            hidden = data.setdefault("hiddenGroups", {})
            if not isinstance(g, dict) and key not in hidden:
                return False
            if isinstance(g, dict):
                disp = (g.get("displayName") or g.get("name") or key).strip()
            else:
                disp = str((hidden.get(key) or {}).get("name") or key)
            hidden[key] = {"name": disp, "at": now_iso(), "by": by or ""}
            self.save_groups(data)
        return True

    # ---------- 订单软删除（回收站）

    def delete_order(self, order_id: str, by: str = "") -> dict:
        """号主删除订单记录（软删除）：订单目录 + 成片文件移到 _系统/_回收站/orders/{时间}_{单号}/。

        目录/文件被占用无法移动时抛 RuntimeError（已移动部分回滚，不丢数据）。
        返回 {ok, orderId, recycled, fileMoved, metaPath}。
        """
        order_id = (order_id or "").strip()
        if not order_id or any(ch in order_id for ch in '\\/:*?"<>|'):
            raise ValueError(f"订单号不合法：{order_id}")
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(f"找不到订单记录：{order_id}")
        odir = self.order_dir(order_id)
        fp = Path(cur["filePath"]) if cur.get("filePath") else None
        rbase = self.recycle_dir() / "orders"
        rbase.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = rbase / f"{ts}_{order_id}"
        i = 2
        while dest.exists():
            dest = rbase / f"{ts}_{order_id}_{i}"
            i += 1
        dest.mkdir(parents=True)
        moved_file = None
        file_moved = False
        try:
            if fp is not None and fp.exists():
                fdir = dest / "file"
                fdir.mkdir(parents=True, exist_ok=True)
                target = fdir / fp.name
                shutil.move(str(fp), str(target))
                moved_file = target
                file_moved = True
            shutil.move(str(odir), str(dest / "order"))
        except Exception as e:
            # 回滚已移动的文件/目录，保证失败时不丢数据
            try:
                if moved_file is not None and moved_file.exists() and fp is not None:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(moved_file), str(fp))
            except Exception:
                pass
            try:
                if (dest / "order").exists() and not odir.exists():
                    shutil.move(str(dest / "order"), str(odir))
            except Exception:
                pass
            try:
                shutil.rmtree(dest, ignore_errors=True)
            except Exception:
                pass
            raise RuntimeError(f"移动文件/目录失败（文件可能正被播放器或其它程序占用）：{e}")
        meta = {
            "deletedAt": now_iso(), "deletedBy": by, "kind": "order",
            "originalPath": str(odir),
            "recycledPath": str(dest / "order"),
            "originalFile": str(fp) if fp else "",
            "recycledFile": str(dest / "file" / fp.name) if (fp and file_moved) else "",
            "orderId": order_id,
            "owner": cur.get("owner", ""), "editor": cur.get("editor", ""),
            "groupKey": cur.get("groupKey", ""), "groupName": cur.get("groupName", ""),
            "tier": cur.get("tier", ""), "version": cur.get("version"),
            "count": cur.get("count"), "status": cur.get("status"),
            "lockedCount": cur.get("lockedCount"),
        }
        meta_path = self.recycle_dir() / "_meta" / f"orders_{dest.name}.json"
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        self.log_op("delete_order", by, {
            "orderId": order_id, "owner": meta["owner"], "editor": meta["editor"],
            "groupName": meta["groupName"], "tier": meta["tier"], "version": meta["version"],
            "count": meta["count"], "status": meta["status"],
            "recycled": str(dest), "originalPath": str(odir), "file": meta["originalFile"],
        })
        return {"ok": True, "orderId": order_id, "recycled": str(dest),
                "fileMoved": file_moved, "metaPath": str(meta_path)}

    # ---------- 回收站：已删除的交付记录（查看 / 恢复 / 过期清理）

    @staticmethod
    def _rm_tree(path) -> bool:
        """逐文件删除目录（不用 shutil.rmtree，避免整批删除被拦截；失败不抛）。"""
        try:
            p = Path(path)
            if not p.exists():
                return True
            if p.is_file():
                try:
                    p.unlink()
                except Exception:
                    return False
                return True
            for root, dirs, files in os.walk(str(p), topdown=False):
                for f in files:
                    try:
                        os.unlink(os.path.join(root, f))
                    except Exception:
                        pass
                for d in dirs:
                    try:
                        os.rmdir(os.path.join(root, d))
                    except Exception:
                        pass
            try:
                os.rmdir(str(p))
            except Exception:
                pass
            return not p.exists()
        except Exception:
            return False

    def _recycle_order_meta(self, name: str):
        return _read_json(self.recycle_dir() / "_meta" / f"orders_{name}.json", None) or {}

    def _recycle_task_meta(self, name: str):
        return _read_json(self.recycle_dir() / "_meta" / f"{name}.json", None) or {}

    @staticmethod
    def _path_size(p: Path):
        size = 0
        try:
            for root, _dirs, files in os.walk(str(p)):
                for f in files:
                    try:
                        size += os.path.getsize(os.path.join(root, f))
                    except Exception:
                        pass
        except Exception:
            size = 0
        return size

    def recycle_tasks(self):
        """列出回收站里的已删除任务包（_系统/_回收站/{时间}_{原名}，不含 orders 与 _meta）。"""
        rbase = self.recycle_dir()
        out = []
        if not rbase.is_dir():
            return out
        try:
            entries = [p for p in rbase.iterdir() if p.is_dir() and p.name not in ("orders", "_meta")]
        except OSError:
            return out
        for d in entries:
            name = d.name
            meta = self._recycle_task_meta(name)
            item = meta.get("item") or {}
            deleted_at = str(meta.get("deletedAt") or "")
            if not deleted_at:
                try:
                    deleted_at = datetime.fromtimestamp(d.stat().st_mtime).isoformat(timespec="seconds")
                except Exception:
                    deleted_at = ""
            out.append({
                "name": name,
                "dir": str(d),
                "taskName": item.get("name") or name.split("_", 1)[-1],
                "owner": item.get("owner") or "",
                "date": item.get("date") or "",
                "dateLabel": item.get("date_label") or "",
                "groupKey": item.get("group_key") or "",
                "baseName": item.get("base_name") or "",
                "claimedBy": item.get("claimed_by") or "",
                "isLnk": bool(item.get("is_lnk")),
                "originalPath": meta.get("originalPath") or str(item.get("path") or ""),
                "recycledPath": meta.get("recycledPath") or str(d),
                "deletedAt": deleted_at,
                "deletedBy": meta.get("deletedBy") or "",
                "hasClaimRecord": bool(meta.get("claimRecord")),
                "size": self._path_size(d),
            })
        out.sort(key=lambda r: str(r.get("deletedAt") or ""), reverse=True)
        return out

    def recycle_orders(self):
        """列出回收站里的已删除订单记录（_系统/_回收站/orders/* + _meta）。"""
        rbase = self.recycle_dir() / "orders"
        out = []
        if not rbase.is_dir():
            return out
        try:
            entries = [p for p in rbase.iterdir() if p.is_dir()]
        except OSError:
            return out
        for d in entries:
            name = d.name
            meta = self._recycle_order_meta(name)
            oid = (meta.get("orderId") or "").strip() or name.split("_", 1)[-1]
            fpath = str(meta.get("recycledFile") or "")
            if not fpath:
                fdir = d / "file"
                try:
                    if fdir.is_dir():
                        for f in fdir.iterdir():
                            if f.is_file():
                                fpath = str(f)
                                break
                except OSError:
                    pass
            size = 0
            try:
                if fpath and Path(fpath).is_file():
                    size = Path(fpath).stat().st_size
            except Exception:
                size = 0
            deleted_at = str(meta.get("deletedAt") or "")
            if not deleted_at:
                try:
                    deleted_at = datetime.fromtimestamp(d.stat().st_mtime).isoformat(timespec="seconds")
                except Exception:
                    deleted_at = ""
            out.append({
                "name": name,
                "dir": str(d),
                "orderId": oid,
                "deletedAt": deleted_at,
                "deletedBy": meta.get("deletedBy") or "",
                "owner": meta.get("owner") or "",
                "editor": meta.get("editor") or "",
                "groupName": meta.get("groupName") or meta.get("groupKey") or "",
                "tier": meta.get("tier") or "",
                "count": meta.get("count"),
                "version": meta.get("version"),
                "status": meta.get("status") or "",
                "originalPath": meta.get("originalPath") or "",
                "originalFile": meta.get("originalFile") or "",
                "recycledPath": meta.get("recycledPath") or str(d / "order"),
                "recycledFile": fpath,
                "file": fpath,
                "size": size,
            })
        out.sort(key=lambda r: str(r.get("deletedAt") or ""), reverse=True)
        return out

    def restore_order(self, name: str, by: str = "") -> dict:
        """把回收站里的订单恢复回 _交付记录（订单目录 + 成片文件移回原位置）。"""
        name = (name or "").strip()
        if not name or any(ch in name for ch in '\\/:*?"<>|') or ".." in name:
            raise ValueError("回收站条目名不合法")
        rbase = self.recycle_dir() / "orders"
        src = rbase / name
        if not src.is_dir():
            raise FileNotFoundError("回收站里找不到该条目：" + name)
        meta = self._recycle_order_meta(name)
        oid = (meta.get("orderId") or "").strip() or name.split("_", 1)[-1]
        odir = Path(meta.get("originalPath") or str(self.orders_dir / oid))
        if odir.exists():
            raise RuntimeError(f"原位置已存在该订单目录，无法恢复（请先处理冲突）：\n{odir}")
        ofile = Path(meta["originalFile"]) if meta.get("originalFile") else None
        rfile = Path(meta["recycledFile"]) if meta.get("recycledFile") else None
        if rfile is None:
            fdir = src / "file"
            try:
                if fdir.is_dir():
                    for f in fdir.iterdir():
                        if f.is_file():
                            rfile = f
                            break
            except OSError:
                pass
        order_src = src / "order"
        moved_order = False
        moved_file = False
        try:
            if order_src.is_dir():
                odir.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(order_src), str(odir))
                moved_order = True
            if rfile is not None and rfile.is_file():
                if ofile is None or not str(ofile):
                    # meta 缺失时从订单记录里读成片路径
                    try:
                        cur = self.load_order(oid) or {}
                        fp2 = (cur.get("filePath") or "").strip()
                        if fp2:
                            ofile = Path(fp2)
                    except Exception:
                        ofile = None
                if ofile is None or not str(ofile):
                    raise RuntimeError("缺少成片原路径，无法恢复成片文件")
                if ofile.exists():
                    raise RuntimeError(f"原位置已存在同名成片，无法覆盖：\n{ofile}")
                ofile.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(rfile), str(ofile))
                moved_file = True
        except Exception as e:
            # 回滚：已移回订单目录就放回回收站，避免半恢复
            try:
                if moved_order and odir.exists() and not order_src.exists():
                    shutil.move(str(odir), str(order_src))
            except Exception:
                pass
            raise RuntimeError(str(e))
        # 回收站条目剩余文件/空目录 + meta 清掉
        try:
            self._rm_tree(src)
        except Exception:
            pass
        try:
            mp = self.recycle_dir() / "_meta" / f"orders_{name}.json"
            if mp.is_file():
                mp.unlink()
        except Exception:
            pass
        res = {"ok": True, "orderId": oid, "name": name, "orderDir": str(odir),
               "file": str(ofile) if moved_file else ""}
        try:
            self.log_op("restore_order", by, {"orderId": oid, "orderDir": str(odir),
                                              "file": res["file"], "recycle": name})
        except Exception:
            pass
        return res

    def clean_recycle(self, days: int = 0) -> dict:
        """清理回收站里超过保留天数的已删除条目（交付记录 + 已删除任务包）。
        保留天数与设置『自动清理』retention_days 一致；days<=0 表示关闭了自动清理，不删。
        返回 {removed, names, bytes, tasks_removed, tasks_names, tasks_bytes}。"""
        res = {"removed": 0, "names": [], "bytes": 0,
               "tasks_removed": 0, "tasks_names": [], "tasks_bytes": 0}
        try:
            days = int(days or 0)
        except Exception:
            days = 0
        if days <= 0:
            return res
        cutoff = time.time() - days * 86400.0
        rbase = self.recycle_dir() / "orders"
        entries = []
        if rbase.is_dir():
            try:
                entries = list(rbase.iterdir())
            except OSError:
                entries = []
        for d in entries:
            if not d.is_dir():
                continue
            ts = None
            meta = self._recycle_order_meta(d.name)
            dt = str(meta.get("deletedAt") or "").strip()
            if dt:
                try:
                    ts = datetime.fromisoformat(dt[:19]).timestamp()
                except Exception:
                    ts = None
            if ts is None:
                try:
                    ts = d.stat().st_mtime
                except Exception:
                    ts = None
            if ts is None or ts >= cutoff:
                continue
            size = self._path_size(d)
            if not self._rm_tree(d):
                continue
            try:
                mp = self.recycle_dir() / "_meta" / f"orders_{d.name}.json"
                if mp.is_file():
                    mp.unlink()
            except Exception:
                pass
            res["removed"] += 1
            res["names"].append(d.name)
            res["bytes"] += size
        # 已删除的任务包（_系统/_回收站/{时间}_{原名}，不含 orders 与 _meta）：同样按保留天数清理
        try:
            tentries = [p for p in self.recycle_dir().iterdir()
                        if p.is_dir() and p.name not in ("orders", "_meta")]
        except OSError:
            tentries = []
        for d in tentries:
            ts = None
            meta = self._recycle_task_meta(d.name)
            dt = str(meta.get("deletedAt") or "").strip()
            if dt:
                try:
                    ts = datetime.fromisoformat(dt[:19]).timestamp()
                except Exception:
                    ts = None
            if ts is None:
                try:
                    ts = d.stat().st_mtime
                except Exception:
                    ts = None
            if ts is None or ts >= cutoff:
                continue
            size = self._path_size(d)
            if not self._rm_tree(d):
                continue
            try:
                mp = self.recycle_dir() / "_meta" / f"{d.name}.json"
                if mp.is_file():
                    mp.unlink()
            except Exception:
                pass
            res["tasks_removed"] += 1
            res["tasks_names"].append(d.name)
            res["tasks_bytes"] += size
            res["removed"] += 1
            res["names"].append(d.name)
            res["bytes"] += size
        if res["removed"]:
            try:
                self.log_op("clean_recycle", "系统", res)
            except Exception:
                pass
        return res

    # ---------- claims

    def claim_path(self, task_key: str) -> Path:
        return self.claims_dir / f"{task_key}.json"

    def save_claim(self, task_key: str, rec: dict):
        self.ensure_layout()
        _write_json_atomic(self.claim_path(task_key), rec)

    def load_claims(self):
        out = []
        if self.claims_dir.is_dir():
            for f in self.claims_dir.glob("*.json"):
                d = _read_json(f, None)
                if isinstance(d, dict):
                    out.append(d)
        return out

    # ---------- orders

    def order_dir(self, order_id: str) -> Path:
        return self.orders_dir / order_id

    def load_order(self, order_id: str):
        d = self.order_dir(order_id)
        if not d.is_dir():
            return None
        vfiles = sorted(d.glob("v[0-9][0-9][0-9].json"))
        if not vfiles:
            return None
        # v2.0：列表加载只读最新版 v*.json；旧版本只放占位（version + _lazy），
        # 切旧版查看/复制时再由 load_version_record() 按需读该版本文件，省掉逐版读盘。
        latest_rec = _read_json(vfiles[-1], None)
        versions = []
        if isinstance(latest_rec, dict):
            for f in vfiles[:-1]:
                try:
                    _vn = int((f.stem or "")[1:])
                except Exception:
                    _vn = 0
                if _vn > 0:
                    versions.append({"version": _vn, "_lazy": True})
            versions.append(latest_rec)
        else:
            # 最新版文件损坏/读不到：回退到旧行为逐个版本读，尽量兼容异常数据
            for f in vfiles:
                v = _read_json(f, None)
                if isinstance(v, dict):
                    versions.append(v)
            if not versions:
                return None
        cur = versions[-1]
        events = _read_jsonl(d / "events.jsonl")
        st = {
            "orderId": order_id,
            "dir": str(d),
            "owner": cur.get("owner", ""),
            "editor": cur.get("editor", ""),
            "source": cur.get("source", "editor"),
            "groupKey": cur.get("groupKey", ""),
            "groupName": cur.get("groupName") or cur.get("groupKey", ""),
            "contractId": cur.get("contractId", ""),
            "version": int(cur.get("version", 1)),
            "tier": cur.get("tier", "高剪"),
            "durationSec": float(cur.get("durationSec") or 0),
            "count": norm_count(cur.get("count")),
            "storedRel": cur.get("storedRel", ""),
            "submittedAt": cur.get("createdAt", ""),
            "note": cur.get("note", ""),
            "status": "pending",
            "statusText": "待确认",
            "lockedAt": None,
            "lockedBy": None,
            "lockedTier": None,
            "lockedCount": None,
            "returnedAt": None,
            "returnedBy": None,
            "returnReason": "",
            "returnedKind": "",     # return=待确认退回；rework=已锁定单返修
            "feedbackNotes": [],    # [{"time": "12:30", "text": "修改内容"}, ...]
            "feedbackImages": [],   # 反馈截图绝对路径（随共享盘同步）
            "feedbackRel": [],      # 反馈截图相对订单目录的路径
            "versions": versions,
            "events": events,
            "review": None,
            "countAdjust": 0.0,     # 人工调条累计（事件 count_adjust 的 delta 之和；含 +1 / -1 纠错）
            "adjustList": [],       # 人工调条明细（含判定不加条 delta=0 的记录）
            "reviseCount": max(0, len(versions) - 1),  # 修改次数：按版本 V2/V3/V4…（不含首次提交 V1）
        }
        _adj_total = 0.0
        _adj_list = []
        for ev in events:
            t = ev.get("type")
            if t in ("submit", "revise"):
                st["status"] = "pending"
                st["statusText"] = "待确认"
                st["lockedAt"] = None
                st["lockedBy"] = None
                st["lockedTier"] = None
                st["lockedCount"] = None
                st["returnedAt"] = None
                st["returnedBy"] = None
                st["returnReason"] = ""
                st["returnedKind"] = ""
                st["feedbackNotes"] = []
                st["feedbackImages"] = []
                st["feedbackRel"] = []
                if ev.get("tier"):
                    st["tier"] = ev["tier"]
                if ev.get("count") is not None:
                    st["count"] = norm_count(ev["count"])
                if ev.get("storedRel"):
                    st["storedRel"] = ev["storedRel"]
                if ev.get("version"):
                    st["version"] = int(ev["version"])
            elif t == "tier_change":
                st["tier"] = ev.get("to", st["tier"])
                st["count"] = norm_count(ev.get("count", st["count"]))
                if ev.get("storedRel"):
                    st["storedRel"] = ev["storedRel"]
                if st["status"] == "locked":
                    # 号主在已锁定单上直接改档：锁定档位/条数同步重算（统计随之更新）
                    st["lockedTier"] = st["tier"]
                    st["lockedCount"] = st["count"]
            elif t == "group_change":
                st["groupKey"] = ev.get("toKey", st["groupKey"])
                st["groupName"] = ev.get("toName", st["groupName"])
                if ev.get("contractId") is not None:
                    st["contractId"] = ev.get("contractId", st["contractId"])
            elif t == "confirm":
                st["status"] = "locked"
                st["statusText"] = "已锁定"
                st["lockedAt"] = ev.get("ts")
                st["lockedBy"] = ev.get("by", "")
                st["lockedTier"] = st["tier"]
                st["lockedCount"] = st["count"]
            elif t == "return":
                st["status"] = "returned"
                st["statusText"] = "已退回"
                st["lockedAt"] = None
                st["lockedCount"] = None
                st["lockedTier"] = None
                st["returnedAt"] = ev.get("ts")
                st["returnedBy"] = ev.get("by", "")
                st["returnReason"] = ev.get("reason", "")
                st["returnedKind"] = ev.get("kind") or (
                    "rework" if ev.get("fromStatus") == "locked" else "return")
                notes = []
                for n in (ev.get("notes") or []):
                    if isinstance(n, dict):
                        tm = str(n.get("time") or "").strip()
                        tx = str(n.get("text") or "").strip()
                        if tm or tx:
                            notes.append({"time": tm, "text": tx})
                    elif str(n).strip():
                        notes.append({"time": "", "text": str(n).strip()})
                st["feedbackNotes"] = notes
                rels = [str(x).replace("\\", "/") for x in (ev.get("images") or []) if str(x).strip()]
                st["feedbackRel"] = rels
                st["feedbackImages"] = [str(d / Path(r)) for r in rels]
            elif t == "count_adjust":
                try:
                    _dl = float(ev.get("delta") or 0.0)
                except Exception:
                    _dl = 0.0
                _dl = round(_dl * 2) / 2.0
                _adj_total += _dl
                _adj_list.append({
                    "ts": ev.get("ts") or "",
                    "by": ev.get("by") or "",
                    "delta": _dl,
                    "fault": ev.get("fault") or "",
                    "reason": ev.get("reason") or "",
                    "kind": ev.get("kind") or "rule",
                    "rev": int(ev.get("rev") or 0),
                    "declined": bool(ev.get("declined")) or _dl == 0,
                    "v": ev.get("v") or st.get("version") or 1,
                })
        st["adjustList"] = _adj_list
        if _adj_total:
            st["countAdjust"] = norm_count(_adj_total)
            st["count"] = norm_count(float(st.get("count") or 0) + _adj_total)
            if st["status"] == "locked" and st.get("lockedCount") is not None:
                st["lockedCount"] = norm_count(float(st.get("lockedCount") or 0) + _adj_total)
        st["filePath"] = str(self.root / st["storedRel"]) if st["storedRel"] else ""
        st["review"] = self.load_review(order_id, st["version"])
        return st

    def load_version_record(self, order_id: str, version: int):
        """按需读取某个版本的 vXXX.json（列表加载时旧版本只放占位，切旧版查看/复制时才读盘）。"""
        try:
            v = int(version or 0)
            if v <= 0:
                return None
            p = self.order_dir(order_id) / f"v{v:03d}.json"
            rec = _read_json(p, None)
            return rec if isinstance(rec, dict) else None
        except Exception:
            return None

    def all_orders(self):
        out = []
        if not self.orders_dir.is_dir():
            return out
        for d in sorted(self.orders_dir.iterdir()):
            if d.is_dir() and d.name.startswith("D"):
                st = self.load_order(d.name)
                if st:
                    out.append(st)
        return out

    def _delivery_rel(self, owner, oid, group_key, tier, version, count, ext) -> str:
        """成片落在号主自己的目录：{号主根}/成片交付/{YYYYMM}/{文件名}，返回相对共享盘根的路径。"""
        ym = datetime.now().strftime("%Y%m")
        owner_root = self.owner_root(owner)
        try:
            owner_rel = owner_root.relative_to(self.root)
        except ValueError:
            owner_rel = Path(safe_name(owner))
        base_dir = owner_rel / "成片交付" / ym
        fname = f"{safe_name(oid)}_{safe_name(group_key)}_{safe_name(tier)}_V{version}_{count}条{ext}"
        rel = base_dir / fname
        i = 2
        while (self.root / rel).exists():
            fname = f"{safe_name(oid)}_{safe_name(group_key)}_{safe_name(tier)}_V{version}_{count}条_{i}{ext}"
            rel = base_dir / fname
            i += 1
        return rel.as_posix()

    def _copy_into_store(self, src: Path, rel: str, progress_cb=None) -> int:
        dst = self.root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        total = src.stat().st_size if src.exists() else 0
        done = 0
        with open(src, "rb") as fi, open(dst, "wb") as fo:
            while True:
                buf = fi.read(4 * 1024 * 1024)
                if not buf:
                    break
                fo.write(buf)
                done += len(buf)
                if progress_cb:
                    progress_cb(done, total)
        try:
            shutil.copystat(src, dst)
        except Exception:
            pass
        return total

    def submit_new(self, src, *, owner, editor, source="editor", tier="高剪",
                   group_key="", contract_id="", note="", progress_cb=None, group_name=""):
        src = Path(src)
        if not src.is_file():
            raise FileNotFoundError(f"找不到文件：{src}")
        group_key = (group_key or "").strip() or "未归类"
        group_name = (group_name or "").strip() or group_key
        if not contract_id:
            _, contract, _, _ = self.register_contract(group_key, owner, today_iso(), "", False,
                                                       full_name=group_name)
            contract_id = contract["id"] if contract else ""
        else:
            self.set_group_name(group_key, group_name)
        duration = probe_duration(src)
        if duration <= 0:
            raise RuntimeError(f"读不出时长（文件可能不是视频或已损坏）：{src.name}")
        count = count_for_rule(tier, duration, self.group_count_rule(group_key))
        oid = "D" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2).upper()
        ext = src.suffix.lower()
        rel = self._delivery_rel(owner, oid, group_key, tier, 1, count, ext)
        self._copy_into_store(src, rel, progress_cb)
        vrec = {
            "orderId": oid, "owner": owner, "editor": editor, "source": source,
            "groupKey": group_key, "groupName": group_name, "contractId": contract_id,
            "version": 1, "tier": tier, "durationSec": round(duration, 3), "count": count,
            "originalName": src.name, "storedRel": rel, "size": src.stat().st_size,
            "createdAt": now_iso(), "note": note,
        }
        odir = self.order_dir(oid)
        odir.mkdir(parents=True, exist_ok=True)
        with open(odir / "v001.json", "x", encoding="utf-8") as f:
            json.dump(vrec, f, ensure_ascii=False, indent=2)
        _append_event(odir, {"ts": vrec["createdAt"], "type": "submit", "v": 1, "by": editor,
                             "tier": tier, "count": count, "storedRel": rel})
        if source == "owner_self" and (owner or "") == (editor or ""):
            # 号主自剪给自己：直接锁定；交付给其他号主的单不自动确认，进入对方「待确认」由其确认
            _append_event(odir, {"ts": now_iso(), "type": "confirm", "v": 1, "by": owner,
                                 "auto": True, "since": "owner_self"})
        return self.load_order(oid)

    def submit_revision(self, order_id: str, src, *, editor="", tier="", note="", progress_cb=None):
        src = Path(src)
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(f"找不到原单：{order_id}")
        if not src.is_file():
            raise FileNotFoundError(f"找不到文件：{src}")
        tier = tier or cur["tier"]
        duration = probe_duration(src)
        if duration <= 0:
            raise RuntimeError(f"读不出时长：{src.name}")
        count = count_for_rule(tier, duration, self.group_count_rule(cur["groupKey"]))
        v = cur["version"] + 1
        ext = src.suffix.lower()
        rel = self._delivery_rel(cur["owner"], order_id, cur["groupKey"], tier, v, count, ext)
        self._copy_into_store(src, rel, progress_cb)
        vrec = {
            "orderId": order_id, "owner": cur["owner"], "editor": editor or cur["editor"],
            "source": cur["source"], "groupKey": cur["groupKey"], "groupName": cur["groupName"],
            "contractId": cur["contractId"], "version": v, "tier": tier,
            "durationSec": round(duration, 3), "count": count, "originalName": src.name,
            "storedRel": rel, "size": src.stat().st_size, "createdAt": now_iso(), "note": note,
        }
        odir = self.order_dir(order_id)
        with open(odir / f"v{v:03d}.json", "x", encoding="utf-8") as f:
            json.dump(vrec, f, ensure_ascii=False, indent=2)
        _append_event(odir, {"ts": vrec["createdAt"], "type": "revise", "v": v,
                             "by": editor or cur["editor"], "tier": tier, "count": count,
                             "storedRel": rel, "note": note})
        if cur["source"] == "owner_self" and (cur.get("owner") or "") == ((editor or cur.get("editor")) or ""):
            # 自剪给自己的单返修后仍直接锁定；交付给其他号主的自剪单返修后回到对方「待确认」
            _append_event(odir, {"ts": now_iso(), "type": "confirm", "v": v, "by": cur["owner"],
                                 "auto": True, "since": "owner_self"})
        return self.load_order(order_id)

    def change_tier(self, order_id: str, new_tier: str, by: str = ""):
        """修改档位（待确认 / 已锁定均可；已锁定单同步重算 lockedTier/lockedCount，统计表随之更新）。"""
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(order_id)
        if cur["status"] not in ("pending", "locked"):
            raise RuntimeError("只有「待确认」或「已锁定」的单可以改档位；已退回的单请等剪辑师重新提交")
        import billing as _billing
        if new_tier not in _billing.TIERS:
            raise ValueError(new_tier)
        if new_tier == cur["tier"]:
            return cur
        dur = cur["durationSec"]
        new_count = count_for_rule(new_tier, dur, self.group_count_rule(cur["groupKey"]))
        old_abs = Path(cur["filePath"]) if cur["filePath"] else None
        ext = old_abs.suffix.lower() if old_abs else ".mp4"
        old_rel = cur["storedRel"]
        old_name_replace = f"_{cur['tier']}_V{cur['version']}_{cur['count']}条"
        new_fname = Path(old_rel).name.replace(old_name_replace, f"_{new_tier}_V{cur['version']}_{new_count}条")
        if new_fname == Path(old_rel).name:
            new_rel = Path(old_rel).parent.as_posix() + "/" + Path(old_rel).stem + f"_{new_tier}_{new_count}条{ext}"
        else:
            new_rel = (Path(old_rel).parent / new_fname).as_posix()
        if old_abs and old_abs.exists():
            new_abs = self.root / new_rel
            if new_abs.exists() and new_abs != old_abs:
                # 极少见：加后缀避免覆盖
                new_abs = new_abs.with_name(new_abs.stem + "_" + secrets.token_hex(1) + new_abs.suffix)
                new_rel = new_abs.relative_to(self.root).as_posix()
            os.replace(old_abs, new_abs)
        _append_event(self.order_dir(order_id), {
            "ts": now_iso(), "type": "tier_change", "v": cur["version"], "by": by,
            "from": cur["tier"], "to": new_tier, "count": new_count, "storedRel": new_rel,
        })
        return self.load_order(order_id)

    def change_group(self, order_id: str, group_key: str, group_name: str = "", by: str = ""):
        """号主修改订单客户群（待确认/已锁定均可；只改归属客群和合同，不改条数/状态）。"""
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(order_id)
        if cur["status"] not in ("pending", "locked"):
            raise RuntimeError("只有待确认或已锁定的单可以修改客户群")
        group_key = (group_key or "").strip()
        group_name = (group_name or "").strip() or group_key
        if not group_key:
            raise ValueError("客户群不能为空")
        if group_key == cur["groupKey"] and group_name == (cur.get("groupName") or ""):
            return cur
        owner = cur.get("owner", "")
        data = self.load_groups()
        groups = data.get("groups", {})
        g = groups.get(group_key) or {}
        contracts = list(g.get("contracts") or [])
        if not contracts:
            _, c, _, _ = self.register_contract(group_key, owner, today_iso(), "", False,
                                                 full_name=group_name)
            cid = c["id"] if c else ""
        else:
            cid = contracts[-1].get("id") or ""
            if group_name:
                self.set_group_name(group_key, group_name)
        _append_event(self.order_dir(order_id), {
            "ts": now_iso(), "type": "group_change", "v": cur["version"], "by": by,
            "fromKey": cur["groupKey"], "fromName": cur.get("groupName") or "",
            "toKey": group_key, "toName": group_name, "contractId": cid,
        })
        return self.load_order(order_id)

    def confirm_order(self, order_id: str, by: str):
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(order_id)
        if cur["status"] != "pending":
            raise RuntimeError(f"当前状态「{cur['statusText']}」不能确认")
        ts = now_iso()
        ev = {"ts": ts, "type": "confirm", "v": cur["version"], "by": by,
              "tier": cur["tier"], "count": cur["count"]}
        _append_event(self.order_dir(order_id), ev)
        # 直接在内存里应用本次事件返回最新状态，省掉再一次从共享盘整单重读
        out = dict(cur)
        out["status"] = "locked"
        out["statusText"] = "已锁定"
        out["lockedAt"] = ts
        out["lockedBy"] = by
        out["lockedTier"] = out.get("tier")
        out["lockedCount"] = out.get("count")
        try:
            out["events"] = list(cur.get("events") or []) + [ev]
        except Exception:
            pass
        return out

    def adjust_order_count(self, order_id: str, by: str, delta, *, fault: str = "",
                           reason: str = "", kind: str = "rule", rev=None):
        """人工调条（±0.5 步进）：追加 count_adjust 事件（含 delta=0 的『判定不加条』记录）。

        - 修改次数达 3/4/5… 时由号主/管理员人工判定是否按规则 +1/+2/+3…（kind="rule"）；
        - 纠错可用负值（kind="correct"）；
        - 事件写入 events.jsonl，各客户端经 OrderFeed 目录 mtime 增量同步；统计/台账按调整后条数重算。
        """
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(order_id)
        try:
            d = round(float(delta) * 2.0) / 2.0
        except Exception:
            raise ValueError("调整条数无效")
        if abs(d) > 50:
            raise ValueError("一次最多调整 50 条")
        if d != 0 and abs(d) < 0.5:
            raise ValueError("调整步进为 0.5 条")
        ts = now_iso()
        rv = int(cur.get("reviseCount") or 0) if rev is None else int(rev)
        ev = {"ts": ts, "type": "count_adjust", "v": int(cur.get("version") or 1),
              "by": by or "", "delta": d, "fault": (fault or "").strip(),
              "reason": (reason or "").strip(), "kind": (kind or "rule"), "rev": rv}
        if d == 0:
            ev["declined"] = True
        _append_event(self.order_dir(order_id), ev)
        out = dict(cur)
        try:
            out["events"] = list(cur.get("events") or []) + [ev]
        except Exception:
            out["events"] = [ev]
        if d != 0:
            out["countAdjust"] = norm_count(float(cur.get("countAdjust") or 0) + d)
            out["count"] = norm_count(float(cur.get("count") or 0) + d)
            if out.get("status") == "locked" and out.get("lockedCount") is not None:
                out["lockedCount"] = norm_count(float(out.get("lockedCount") or 0) + d)
        al = list(cur.get("adjustList") or [])
        al.append({"ts": ts, "by": by or "", "delta": d, "fault": ev["fault"],
                   "reason": ev["reason"], "kind": ev["kind"], "rev": rv,
                   "declined": d == 0, "v": ev["v"]})
        out["adjustList"] = al
        try:
            self.log_op("count_adjust", by or "系统",
                        {"orderId": order_id, "delta": d, "fault": ev["fault"],
                         "reason": ev["reason"][:120], "kind": ev["kind"], "rev": rv})
        except Exception:
            pass
        return out

    def return_order(self, order_id: str, by: str, reason: str = "", *,
                     notes=None, images=None, kind: str = ""):
        """退回修改 / 已锁定单发起返修（都转为 returned，剪辑师端可看到反馈后重交）。

        notes: [{"time": "12:30", "text": "修改内容"}, ...]（备注框按「时间 修改内容」逐条）
        images: 本机图片路径列表，复制到订单目录 feedback/ 随共享盘同步给剪辑师
        kind: "rework"（已锁定返修）/ "return"（待确认退回），默认按当前状态自动判定
        """
        cur = self.load_order(order_id)
        if not cur:
            raise FileNotFoundError(order_id)
        if cur["status"] not in ("pending", "locked"):
            raise RuntimeError("只有「待确认」或「已锁定」的单可以退回 / 返修")
        now = datetime.now()
        norm_notes = []
        for n in (notes or []):
            if isinstance(n, dict):
                tx = str(n.get("text") or "").strip()
                tm = str(n.get("time") or n.get("at") or "").strip()
            else:
                tx = str(n or "").strip()
                tm = ""
            if not tx and not tm:
                continue
            norm_notes.append({"time": tm or now.strftime("%H:%M"), "text": tx})
        reason = (reason or "").strip()
        if not reason and norm_notes:
            reason = "；".join((f"{n['time']} {n['text']}".strip() for n in norm_notes))[:300]
        odir = self.order_dir(order_id)
        fb_dir = odir / "feedback"
        rels = []
        stamp = now.strftime("%Y%m%d-%H%M%S")
        ver = int(cur["version"])
        for i, src in enumerate(images or []):
            try:
                sp = Path(str(src or ""))
                if not sp.is_file():
                    continue
                ext = sp.suffix.lower()
                if ext not in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"):
                    continue
                fb_dir.mkdir(parents=True, exist_ok=True)
                name = f"v{ver:03d}_{stamp}_{i + 1}_{safe_name(sp.stem)[:36]}{ext}"
                dst = fb_dir / name
                shutil.copy2(sp, dst)
                rels.append(f"feedback/{name}")
            except Exception:
                continue
        if not reason and rels:
            reason = f"见反馈截图（{len(rels)} 张）"
        ev = {
            "ts": now_iso(), "type": "return", "v": cur["version"], "by": by,
            "reason": reason, "notes": norm_notes, "images": rels,
            "kind": kind or ("rework" if cur["status"] == "locked" else "return"),
        }
        if cur["status"] == "locked":
            ev["fromStatus"] = "locked"
        _append_event(odir, ev)
        return self.load_order(order_id)

    # ---------- review

    def review_json_path(self, order_id: str, version: int) -> Path:
        return self.order_dir(order_id) / f"review_v{int(version):03d}.json"

    def review_dir(self, order_id: str, version: int) -> Path:
        return self.order_dir(order_id) / f"review_v{int(version):03d}"

    def load_review(self, order_id: str, version: int):
        return _read_json(self.review_json_path(order_id, version), None)

    def save_review(self, order_id: str, version: int, data: dict):
        path = self.review_json_path(order_id, version)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(path, data)

# ======================================================================
# P0：订单增量缓存（轻量轮询）
# ======================================================================

ORDER_FEED_RECONCILE_SEC = 1800.0  # 全量对账兜底间隔（秒）：只防异常/旧版本漏变更，正常靠目录 mtime 增量


class OrderFeed:
    """客户端订单增量缓存：每 10 秒轮询只列 `_交付记录` 并比较订单目录 mtime，只重读变化的订单。

    设计（P0）：
    - 所有订单状态变更（提交 / 返修 / 改档 / 改客群 / 确认 / 退回 / 删除）都会改订单目录内容，
      `_append_event` 还会把订单目录 mtime 显式更新到当前时间（旧版客户端也有锁文件创建/删除改目录时间）；
      因此看到目录 mtime 变了才调 `store.load_order()` 重读该单，其余订单直接复用内存缓存；
    - 每 `reconcile_sec` 秒（默认 1800s，带 ±15% 抖动避免多客户端同时全量）做一次全量对账，
      兜底极端情况（旧版/异常 NAS 未更新目录时间、mtime 精度不足等）；
    - 网络/共享盘短暂不可读时保留上次缓存返回，不清空基线（避免离线误报或漏报）。

    返回的列表与 `store.all_orders()` 结构一致（完整订单 dict，按单号排序），调用方无需改动解析逻辑。
    """

    def __init__(self, store, reconcile_sec: float = ORDER_FEED_RECONCILE_SEC):
        self.store = store
        self.reconcile_sec = max(0.05, float(reconcile_sec))
        self._lock = threading.Lock()
        self._stamps = {}     # orderId -> 上次读取时的订单目录 mtime_ns
        self._orders = {}     # orderId -> 上次读取的完整订单 dict
        self._last_full = 0.0
        self._period = self.reconcile_sec * random.uniform(0.85, 1.15)

    def invalidate(self):
        """清空缓存（下次 refresh 重新全量加载）。"""
        with self._lock:
            self._stamps.clear()
            self._orders.clear()
            self._last_full = 0.0

    def stats(self):
        """调试/测试用：返回当前缓存与最近全量对账单调时间。"""
        with self._lock:
            return {"cached": len(self._orders), "lastFull": self._last_full,
                    "period": self._period, "stamps": dict(self._stamps)}

    def _scan_dirs(self):
        """一次目录列举拿到所有订单目录的 mtime（SMB 目录查询返回属性，成本远低于逐单读 JSON）。"""
        out = {}
        try:
            with os.scandir(self.store.orders_dir) as it:
                for e in it:
                    try:
                        if not e.name.startswith("D") or not e.is_dir():
                            continue
                        st = e.stat()
                        out[e.name] = int(st.st_mtime_ns)
                    except OSError:
                        continue
        except OSError:
            return None
        return out

    def _sorted_orders(self):
        return [self._orders[k] for k in sorted(self._orders)]

    @staticmethod
    def _carry_runtime(old, new):
        """重载同一单时保留运行时字段（缩略图缓存键）：成片路径/版本没变就不用重新 stat 共享盘文件。"""
        try:
            if not isinstance(old, dict) or not isinstance(new, dict):
                return new
            if (old.get("filePath") == new.get("filePath")
                    and old.get("version") == new.get("version")):
                for k in ("_thumb_key", "_thumb_key_path"):
                    if k in old:
                        new[k] = old[k]
        except Exception:
            pass
        return new

    def refresh(self, full: bool = False, reconcile: bool = True) -> list:
        with self._lock:
            dirs = self._scan_dirs()
            if dirs is None:
                # 共享盘暂时不可读（断网/休眠重连中）：沿用缓存，避免误清空或报错打断轮询
                return self._sorted_orders()
            now = time.monotonic()
            need_full = bool(full) or self._last_full <= 0.0 or (
                reconcile and (now - self._last_full) >= self._period)
            if need_full:
                orders = {}
                stamps = {}
                for name, mt in dirs.items():
                    o = self.store.load_order(name)
                    if o:
                        o = self._carry_runtime(self._orders.get(name), o)
                        orders[name] = o
                        stamps[name] = mt
                self._orders = orders
                self._stamps = stamps
                self._last_full = now
                self._period = self.reconcile_sec * random.uniform(0.85, 1.15)
                return self._sorted_orders()
            # 增量：已删除的订单目录移除缓存
            for name in list(self._orders):
                if name not in dirs:
                    self._orders.pop(name, None)
                    self._stamps.pop(name, None)
            # 只重读目录 mtime 有变化的订单（新订单或状态有变化）
            for name, mt in dirs.items():
                if self._stamps.get(name) == mt:
                    continue
                o = self.store.load_order(name)
                if o:
                    o = self._carry_runtime(self._orders.get(name), o)
                    self._orders[name] = o
                    self._stamps[name] = mt
            return self._sorted_orders()
