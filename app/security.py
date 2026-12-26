# -*- coding: utf-8 -*-
"""管理员密码工具（仅标准库）。

格式：PBKDF2-HMAC-SHA256 + 随机盐，迭代次数 260000。
说明：共享盘 JSON 当数据库，本地无法防直接改文件；这是「防误用/防旁人随手登录」的轻量保护，
不是抗离线爆破的强安全体系（详见 README「威胁模型」）。
"""
import hashlib
import hmac
import secrets

ALGO = "pbkdf2_sha256"
ITERATIONS = 260000
SALT_BYTES = 16
MIN_PASSWORD_LEN = 6
MAX_PASSWORD_LEN = 128
LOCK_MAX_FAILS = 5
LOCK_SECONDS = 300


def hash_password(password: str, iterations: int = ITERATIONS, salt: bytes = None) -> dict:
    """生成可存入 accounts.json 的密码记录（不存明文）。"""
    pwd = str(password or "")
    if len(pwd) < MIN_PASSWORD_LEN:
        raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 位")
    if len(pwd) > MAX_PASSWORD_LEN:
        raise ValueError(f"密码过长（最多 {MAX_PASSWORD_LEN} 位）")
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, int(iterations))
    return {
        "algo": ALGO,
        "iter": int(iterations),
        "salt": salt.hex(),
        "hash": dk.hex(),
    }


def verify_password(password: str, rec: dict) -> bool:
    """校验密码；记录缺失/字段损坏一律返回 False（不抛异常）。"""
    try:
        if not isinstance(rec, dict):
            return False
        if str(rec.get("algo") or "") != ALGO:
            return False
        salt = bytes.fromhex(str(rec.get("salt") or ""))
        want = bytes.fromhex(str(rec.get("hash") or ""))
        iters = int(rec.get("iter") or 0)
        if not salt or not want or iters <= 0 or iters > 2000000:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), salt, iters)
        return hmac.compare_digest(dk, want)
    except Exception:
        return False


def password_problem(password: str, name: str = "") -> str:
    """返回不合规原因；合规返回空字符串。"""
    p = str(password or "")
    if len(p) < MIN_PASSWORD_LEN:
        return f"密码至少 {MIN_PASSWORD_LEN} 位"
    if len(p) > MAX_PASSWORD_LEN:
        return f"密码过长（最多 {MAX_PASSWORD_LEN} 位）"
    if len(set(p)) < 2:
        return "密码不能全是同一个字符"
    if name and p.lower() == str(name).lower():
        return "密码不能与管理员名称相同"
    return ""
