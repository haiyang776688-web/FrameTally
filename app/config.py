# -*- coding: utf-8 -*-
"""本机配置（data/config.json）。共享盘路径 / 本地工作目录 / 刷新间隔 / 上次登录。"""
import copy
import json
import sys
from pathlib import Path

DEFAULT_CONFIG = {
    # 界面语言：zh = 简体中文；en = English（本机生效）
    "language": "zh",
    "shared_root": "",
    "local_root": "",
    "refresh_minutes": 60,
    # 任务大厅：领取任务后自动复制素材到本地工作目录（False = 领取后手动点『复制到本地』）
    "claim_auto_copy": True,
    "last_user": {"role": "", "name": ""},
    # 内容检测的抽帧宽度（是否开启、抽帧帧率、自动/手动由管理员在共享盘全局设置里配置）
    "detect": {"width": 640},
    # 待确认页「新单自动确认」按号主保存的开关与基线（v2.0 新增）
    "auto_confirm": {},
    # 关闭窗口(X)时隐藏到右下角托盘继续运行（右键托盘图标退出）
    "close_to_tray": True,
    # 全局显示/隐藏窗口热键（空字符串=不启用）
    "hotkey_toggle": "Ctrl+Alt+H",
    # 剪辑师交来新成片时，号主端响提示音（托盘气泡 + 任务栏闪烁）
    "notify_sound": True,
    # 窗口贴左/右/底边时自动隐藏（QQ 那样留一条细边）
    "edge_hide": True,
    # 窗口位置与大小（由程序自动记录，不要手改）
    "window_geometry": {},
    # 号主历史成片自动清理：按订单锁定时间保留 N 天，超过后自动删除成片文件（0=不自动清理）
    "retention_days": 15,
    # 「我的交付记录」窗口默认只显示最近 N 天（默认 7 天），超期的自动从该窗口清理（不影响台账/统计）
    "deliver_history_days": 7,
    # 「我的交付记录」表格高度（可在页面拖动调整条拉高/拉矮，自动记忆）
    "deliver_history_height": 260,
    # 主窗口置顶（右上角图钉按钮）
    "always_on_top": False,
}


def app_base() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    d = app_base() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def assets_dir() -> Path:
    """图标等静态资源目录：打包后在 sys._MEIPASS/assets，源码运行在 app/assets。"""
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        p = Path(meipass) / "assets"
        if p.is_dir():
            return p
    return Path(__file__).resolve().parent / "assets"


def config_path() -> Path:
    return data_dir() / "config.json"


def _merge_defaults(base: dict, saved: dict) -> dict:
    """以 defaults 为底，保留用户已保存的所有键值（含旧版本/未知键）；嵌套 dict 只补缺失子键。"""
    out = copy.deepcopy(base)
    for k, v in (saved or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_defaults(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config() -> dict:
    """读取本机配置：始终保留用户已保存的设置（工作目录/热键/习惯），只为新增配置项补默认值。"""
    p = config_path()
    saved = {}
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                saved = raw
        except Exception:
            saved = {}
    return _merge_defaults(DEFAULT_CONFIG, saved)


def migrate_detect_fps_20(cfg: dict) -> bool:
    """v2.0 起自动检测帧率由 1.0 降为 0.5；只迁移旧值 1.0，不覆盖用户自定义值。"""
    try:
        if cfg.get("_detect_fps_migrated_20"):
            return False
        det = cfg.get("detect")
        if isinstance(det, dict):
            try:
                old = float(det.get("fps", 0.5))
            except Exception:
                old = 0.5
            if abs(old - 1.0) < 1e-6:
                det["fps"] = 0.5
        cfg["_detect_fps_migrated_20"] = True
        return True
    except Exception:
        return False


def save_config(cfg: dict, drop_keys=()):
    p = config_path()
    # 写入前再读一次磁盘上的已有配置，保留本进程不认识的键（避免升级/切换页面时丢设置）
    try:
        if p.exists():
            old = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                cfg = _merge_defaults(old, cfg)
    except Exception:
        pass
    # 显式删除的键（如双击复位高度）：合并旧配置会把它带回来，这里再删一次
    for _k in (drop_keys or ()):
        try:
            cfg.pop(_k, None)
        except Exception:
            pass
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
