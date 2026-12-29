# -*- coding: utf-8 -*-
"""三类检测：二维码 / 手机号 / 车牌号。

流程：ffmpeg 按 fps 抽帧 → zxing-cpp 扫二维码 → RapidOCR 读文字 → 正则找手机号、车牌。
结果只做「提示」，由号主判定（通过 / 退回）。
"""
import re
import shutil
import tempfile
import time
from pathlib import Path
from datetime import datetime

from media import extract_frames, ExtractCancelled

PHONE_RE = re.compile(r"(?<![0-9])(?:\+?86)?1[3-9][0-9][-\s]?[0-9]{4}[-\s]?[0-9]{4}(?![0-9])")
PLATE_RE = re.compile(
    r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼使领]"
    r"[A-HJ-NP-Z][A-HJ-NP-Z0-9]{4,6}"
)

_OCR_ENGINE = None
_OCR_ERROR = ""
_OCR_TRIED = False
MAX_FRAMES = 90            # 一次检测最多处理 90 帧（0.5 帧/秒约覆盖前 3 分钟）
MAX_DURATION_SEC = 180.0   # 最多检查视频前 180 秒，避免长视频逐帧 OCR 拖慢电脑


def _imread(path, cv2, np):
    """cv2.imread 不支持中文路径，用 fromfile + imdecode。"""
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _imwrite(path, img, cv2, quality=82):
    """cv2.imwrite 不支持中文路径，用 imencode + tofile。"""
    try:
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if ok:
            buf.tofile(str(path))
            return True
    except Exception:
        pass
    return False


def get_ocr():
    global _OCR_ENGINE, _OCR_ERROR, _OCR_TRIED
    if not _OCR_TRIED:
        _OCR_TRIED = True
        try:
            from rapidocr_onnxruntime import RapidOCR
            _OCR_ENGINE = RapidOCR()
        except Exception as e:  # 没装 OCR 也还能扫二维码
            _OCR_ENGINE = None
            _OCR_ERROR = f"{type(e).__name__}: {e}"
    return _OCR_ENGINE, _OCR_ERROR


def _normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return digits


def _scan_text(texts):
    """从一组 OCR 文本里找手机号、车牌。返回 [(type, value, score)]。"""
    found = []
    joined = "".join(t.replace(" ", "").replace("\u3000", "") for t in texts)
    for line in list(texts) + [joined]:
        s = line.replace(" ", "").replace("\u3000", "")
        for m in PHONE_RE.finditer(s):
            ph = _normalize_phone(m.group())
            if len(ph) == 11 and ph[0] == "1":
                found.append(("phone", ph, 0.0))
        for m in PLATE_RE.finditer(s):
            plate = m.group().upper()
            if 7 <= len(plate) <= 8:
                found.append(("plate", plate, 0.0))
    return found


def _cancelled_result(fps: float, frames: int = 0, t0=None):
    return {
        "status": "cancelled",
        "checkedAt": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "fps": fps,
        "frames": int(frames or 0),
        "engines": {"qr": "zxingcpp", "ocr": "rapidocr"},
        "hits": [],
        "error": "已中断检测",
        "elapsedSec": round(time.time() - (t0 or time.time()), 1),
    }


def detect_video(video_path, out_dir, fps: float = 1.0, width: int = 960, progress_cb=None,
                 cancel_event=None, max_frames=None, max_sec=None):
    """对单个视频做三类检测。out_dir 用于存放命中截图。

    cancel_event（threading.Event）传入时可中断：抽帧子进程立即结束、OCR 逐帧检查；
    中断返回 status='cancelled'，不修改 out_dir 里原有的审核截图（强制重检中断时保留旧结果）。
    max_frames / max_sec：默认最多 90 帧、前 180 秒（v2.0 起限制长视频检测耗时）。
    """
    out_dir = Path(out_dir)
    # 抽帧放本机临时目录，不写共享盘（共享盘逐文件写入/删除很慢，也避免残留临时文件）
    frames_dir = Path(tempfile.mkdtemp(prefix="frametally_frames_"))
    # 新检测的命中截图先写本机临时目录，完整跑完后再替换正式目录，保证中断不破坏旧截图
    stage_dir = Path(tempfile.mkdtemp(prefix="frametally_review_"))
    t0 = time.time()
    try:
        try:
            res = _detect_frames(video_path, stage_dir, frames_dir, fps, width, progress_cb,
                                 cancel_event, max_frames=max_frames, max_sec=max_sec)
        except ExtractCancelled:
            res = _cancelled_result(fps, 0, t0)
        if res.get("status") != "cancelled":
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                for old in list(out_dir.iterdir()):
                    try:
                        if old.is_dir():
                            shutil.rmtree(old, ignore_errors=True)
                        else:
                            old.unlink()
                    except Exception:
                        pass
                for p in stage_dir.iterdir():
                    try:
                        shutil.copy2(str(p), str(out_dir / p.name))
                    except Exception:
                        pass
            except Exception:
                pass
        return res
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)
        shutil.rmtree(stage_dir, ignore_errors=True)


def _detect_frames(video_path, out_dir, frames_dir, fps, width, progress_cb, cancel_event=None,
                   max_frames=None, max_sec=None):
    t0 = time.time()
    try:
        _max_frames = int(max_frames) if max_frames is not None else MAX_FRAMES
    except Exception:
        _max_frames = MAX_FRAMES
    try:
        _max_sec = float(max_sec) if max_sec is not None else MAX_DURATION_SEC
    except Exception:
        _max_sec = MAX_DURATION_SEC
    if _max_frames <= 0:
        _max_frames = MAX_FRAMES
    if _max_sec <= 0:
        _max_sec = MAX_DURATION_SEC
    result = {
        "status": "done",
        "checkedAt": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "fps": fps,
        "frames": 0,
        "engines": {"qr": "zxingcpp", "ocr": "rapidocr"},
        "hits": [],
        "error": "",
        "elapsedSec": 0,
    }
    if cancel_event is not None and cancel_event.is_set():
        return _cancelled_result(fps, 0, t0)
    try:
        n = extract_frames(video_path, frames_dir, fps=fps, width=width, cancel_event=cancel_event,
                           max_frames=_max_frames, max_sec=_max_sec)
    except TypeError:
        # 兼容旧签名 extract_frames(video_path, out_dir, fps, width, cancel_event)（测试替换等）
        n = extract_frames(video_path, frames_dir, fps=fps, width=width, cancel_event=cancel_event)
    result["frames"] = n
    if n == 0 and not list(frames_dir.glob("f_*.jpg")):
        result["status"] = "error"
        result["error"] = "无法从视频抽帧（文件损坏或没有视频流）"
        return result

    import cv2
    import numpy as np
    import zxingcpp

    ocr, ocr_err = get_ocr()
    if ocr is None:
        result["engines"]["ocr"] = f"unavailable: {ocr_err}"
    else:
        result["engines"]["ocr"] = "rapidocr"

    hits = {}       # (type, value) -> hit dict
    order = []

    def add_hit(typ, value, frame_idx, score=0.0, img_bgr=None):
        key = (typ, value)
        if key in hits:
            return
        shot_name = ""
        if img_bgr is not None:
            shot_name = f"hit_{typ}_{len(order) + 1}.jpg"
            if not _imwrite(out_dir / shot_name, img_bgr, cv2):
                shot_name = ""
        h = {
            "type": typ,
            "text": value,
            "timeSec": round((frame_idx - 1) / fps, 2),
            "frame": frame_idx,
            "image": shot_name,
            "score": round(float(score or 0.0), 3),
        }
        hits[key] = h
        order.append(key)

    frame_files = sorted(frames_dir.glob("f_*.jpg"))
    try:
        _lim_idx = int(max(1, round(float(_max_sec) * float(fps or 1.0))))
    except Exception:
        _lim_idx = len(frame_files)
    frame_files = frame_files[: min(len(frame_files), max(1, int(_max_frames)), _lim_idx)]
    result["frames"] = len(frame_files)
    for idx, fp in enumerate(frame_files, start=1):
        if cancel_event is not None and cancel_event.is_set():
            result["status"] = "cancelled"
            result["error"] = "已中断检测"
            result["hits"] = []
            result["elapsedSec"] = round(time.time() - t0, 1)
            return result
        if progress_cb:
            progress_cb(idx, len(frame_files))
        img = _imread(fp, cv2, np)
        if img is None:
            continue
        # 二维码
        try:
            rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            for r in zxingcpp.read_barcodes(np.ascontiguousarray(rgb)):
                txt = (getattr(r, "text", "") or "").strip()
                if txt:
                    add_hit("qr", txt, idx, 0.99, img)
        except Exception:
            pass
        # OCR -> 手机号 / 车牌
        if ocr is not None:
            texts = []
            try:
                res, _ = ocr(img)
                if res:
                    for item in res:
                        try:
                            texts.append(str(item[1]))
                        except Exception:
                            pass
            except Exception:
                texts = []
            if texts:
                for typ, value, score in _scan_text(texts):
                    add_hit(typ, value, idx, score or 0.8, img)

    result["hits"] = [hits[k] for k in sorted(order, key=lambda k: hits[k]["timeSec"])]
    result["elapsedSec"] = round(time.time() - t0, 1)
    return result


TYPE_LABELS = {"qr": "二维码", "phone": "手机号", "plate": "车牌号"}
