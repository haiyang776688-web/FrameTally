# -*- coding: utf-8 -*-
"""待确认页「中断检测」回归测试（只操作 sandbox）：

1) detect.detect_video / media.extract_frames 支持 cancel_event：已置位立即返回 cancelled，不动旧截图；
2) 待确认页检测中显示「中断检测」按钮；点击后停止当前检测、清空排队任务、不写入不完整结果；
3) 中断过的单自动刷新不会重新排队；手动点『检测』可重新检测；
4) 强制重检中断时保留原来完整的检测结果；新版本不受已中断名单影响。
"""
import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
import sys
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

import seed_sandbox  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(("  OK  " if ok else " FAIL ") + f"{name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        fails.append(name)


def clean_tree(p: Path):
    p = Path(p)
    if not p.exists():
        return
    if p.is_file():
        try:
            p.unlink()
        except Exception:
            pass
        return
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


print("== 1. 检测底层取消 ==")
clean_tree(ROOT / "sandbox")
seed_sandbox.main()
import detect as detect_mod  # noqa: E402
import media  # noqa: E402

v_a = ROOT / "sandbox" / "_assets" / "成片A_高剪_62s_含三类信息.mp4"
old_dir = ROOT / "sandbox" / "_cancel_review_out"
clean_tree(old_dir)
old_dir.mkdir(parents=True, exist_ok=True)
(old_dir / "keep.jpg").write_bytes(b"old-review-image")
ev = threading.Event()
ev.set()
res0 = detect_mod.detect_video(str(v_a), old_dir, fps=0.5, width=640, cancel_event=ev)
check("已置位取消事件：立即返回 cancelled", res0.get("status"), "cancelled")
check("中断不破坏旧审核截图目录", (old_dir / "keep.jpg").is_file(), True)
# extract_frames 取消异常
try:
    media.extract_frames(str(v_a), ROOT / "sandbox" / "_cancel_frames", fps=0.5, width=640, cancel_event=ev)
    raised = False
except media.ExtractCancelled:
    raised = True
except Exception:
    raised = False
check("extract_frames 取消抛 ExtractCancelled", raised, True)
# 检测中途取消（模拟抽帧阶段被中断）：返回 cancelled 且旧截图仍在
ev2 = threading.Event()
_orig_extract = detect_mod.extract_frames


def _fake_extract(video_path, out_dir, fps=1.0, width=960, cancel_event=None):
    if cancel_event is not None:
        cancel_event.set()
    raise media.ExtractCancelled()


detect_mod.extract_frames = _fake_extract
try:
    res1 = detect_mod.detect_video(str(v_a), old_dir, fps=0.5, width=640, cancel_event=ev2)
finally:
    detect_mod.extract_frames = _orig_extract
check("抽帧被中断返回 cancelled", res1.get("status"), "cancelled")
check("抽帧中断不破坏旧审核截图目录", (old_dir / "keep.jpg").is_file(), True)

print("== 2. 待确认页中断检测按钮 ==")
from PySide6.QtWidgets import QApplication  # noqa: E402
import config as appcfg  # noqa: E402
import main_window  # noqa: E402

main_window.Toast.info = staticmethod(lambda *a, **k: print("  [Toast.info]", a[1:]))
main_window.Toast.warn = staticmethod(lambda *a, **k: print("  [Toast.warn]", a[1:]))
app = QApplication(sys.argv)
win = main_window.MainWindow()
win.resize(1340, 880)
win.show()


def wait(sec=0.5):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.03)
    app.processEvents()


def wait_until(cond, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    app.processEvents()
    return bool(cond())


wait(1.0)
win._apply_identity("owner", "张三", save=True)
wait(0.8)
confirm = win._find_tab("待确认")
win.tabs.setCurrentWidget(confirm)
wait(0.6)
wait_until(lambda: confirm.worker is None or not confirm.worker.isRunning(), 8.0)
try:
    confirm.timer.stop()
except Exception:
    pass
confirm._auto_refresh = lambda: None
confirm.refresh = lambda *a, **k: None      # 测试里不重读共享盘覆盖合成订单
confirm._enqueue_missing = lambda: None   # 先阻断页面加载时的自动队列


def mk(oid):
    return {
        "orderId": oid, "owner": "张三", "editor": "李四", "source": "editor",
        "status": "pending", "statusText": "待确认", "tier": "高剪", "count": 1.0,
        "durationSec": 62.0, "version": 1,
        "versions": [{"version": 1, "createdAt": "2026-12-26T10:00:00"}],
        "groupKey": "检测中断测试群", "groupName": "检测中断测试群", "contractId": "",
        "submittedAt": "2026-12-26T10:00:00", "lockedAt": None, "returnedAt": None,
        "dir": "", "filePath": str(v_a), "storedRel": "", "review": None,
        "returnedBy": None, "returnReason": "", "returnedKind": "",
        "feedbackNotes": [], "feedbackImages": [], "feedbackRel": [], "events": [],
        "lockedBy": None, "note": "",
    }


o1 = mk("D-CANCEL-1")
o2 = mk("D-CANCEL-2")
confirm.orders_all = [o1, o2]
confirm._build_group_candidates("张三")
confirm._fill(force=True)
win.cfg["detect"]["enabled"] = True
win.cfg["detect"]["mode"] = "auto"
confirm.detect_queue = []
confirm.detecting = set()
confirm._detect_skipped = set()
confirm._detect_mode = lambda: "auto"

started = threading.Event()
fake_mode = {"block": True, "calls": 0}


def fake_detect(fp, out_dir, fps=0.5, width=640, progress_cb=None, cancel_event=None):
    fake_mode["calls"] += 1
    started.set()
    if cancel_event is not None:
        cancel_event.wait(5.0)
        if cancel_event.is_set():
            return {"status": "cancelled", "hits": [], "frames": 0, "error": "已中断检测",
                    "checkedAt": "2026-12-26T10:00:00"}
    return {"status": "done", "hits": [], "frames": 2, "error": "",
            "checkedAt": "2026-12-26T10:00:00", "engines": {"qr": "zxingcpp", "ocr": "rapidocr"}}


_real_detect = detect_mod.detect_video
detect_mod.detect_video = fake_detect
try:
    confirm._enqueue_missing()
    # 直接调被替换成 lambda 了，改回原方法来做排队：清掉再调真实方法
    confirm._enqueue_missing = lambda: (confirm.detect_queue.extend(
        [(o["orderId"], False) for o in confirm.orders_all
         if confirm._need_detect(o) and (o["orderId"], False) not in confirm.detect_queue]),
        confirm._pump_detect())
    confirm.detect_queue = []
    confirm._enqueue_missing()
    check("检测开始后出现「中断检测」按钮",
          wait_until(lambda: started.is_set() and confirm.btn_cancel_detect.isVisible(), 5.0), True)
    check("检测进度条同时可见", confirm.detect_bar.isVisible(), True)
    check("两个待确认单都在队列/检测中", (len(confirm.detect_queue) == 1 and len(confirm.detecting) == 1), True)
    # 中断
    confirm.btn_cancel_detect.click()
    wait_until(lambda: not confirm.detecting and confirm.detect_worker is None, 5.0)
    wait(0.2)
    check("点击后队列已清空", confirm.detect_queue, [])
    check("当前检测已停止", len(confirm.detecting), 0)
    check("中断后按钮隐藏", confirm.btn_cancel_detect.isVisible(), False)
    check("中断后进度条隐藏", confirm.detect_bar.isVisible(), False)
    check("中断不写入第一单检测结果", confirm.mw.store.load_review("D-CANCEL-1", 1), None)
    check("第一单卡片恢复为未检测", (confirm.orders_all[0].get("review") is None), True)
    check("被中断的两单都记入跳过名单", len(confirm._detect_skipped), 2)
    # 自动刷新不会重新检测
    _calls_before = fake_mode["calls"]
    confirm._enqueue_missing()
    wait(0.3)
    check("中断后自动检测不再重新排队", (fake_mode["calls"], len(confirm.detecting)), (_calls_before, 0))
    # 新版本不受旧跳过名单影响
    _nv = dict(confirm.orders_all[0], version=2)
    check("新版本不会被旧的中断记录跳过", confirm._need_detect(_nv), True)
    # 手动检测可重新开始（此时 fake_detect 不再阻塞：cancel_event.wait 超时 5s；改成不 wait 的快速版）
    def fake_done(fp, out_dir, fps=0.5, width=640, progress_cb=None, cancel_event=None):
        fake_mode["calls"] += 1
        return {"status": "done", "hits": [], "frames": 2, "error": "",
                "checkedAt": "2026-12-26T10:00:00", "engines": {"qr": "zxingcpp", "ocr": "rapidocr"}}

    detect_mod.detect_video = fake_done
    confirm._detect_all_missing()
    wait_until(lambda: not confirm.detecting and confirm.detect_worker is None, 5.0)
    wait(0.2)
    check("手动『检测』可重新检测被中断单", bool(confirm.mw.store.load_review("D-CANCEL-1", 1)), True)
    check("手动检测正常写入第二单结果", bool(confirm.mw.store.load_review("D-CANCEL-2", 1)), True)
    check("手动检测完成后按钮隐藏", confirm.btn_cancel_detect.isVisible(), False)

    # 强制重检中断：保留原来完整结果
    old_o1 = dict(confirm.orders_all[0])
    old_rev_json = confirm.mw.store.load_review("D-CANCEL-1", 1)
    started.clear()
    detect_mod.detect_video = fake_detect
    confirm._redetect_order("D-CANCEL-1")
    check("强制重检开始", wait_until(lambda: started.is_set(), 4.0), True)
    confirm.btn_cancel_detect.click()
    wait_until(lambda: not confirm.detecting and confirm.detect_worker is None, 5.0)
    wait(0.2)
    o1_now = next(o for o in confirm.orders_all if o["orderId"] == "D-CANCEL-1")
    check("强制重检中断保留原检测结果", o1_now.get("review"), old_o1.get("review"))
    check("强制重检中断不覆盖已保存 review", confirm.mw.store.load_review("D-CANCEL-1", 1), old_rev_json)
finally:
    detect_mod.detect_video = _real_detect

# 收尾
try:
    cfg = appcfg.load_config()
    cfg["last_user"] = {"role": "editor", "name": "李四"}
    appcfg.save_config(cfg)
except Exception:
    pass
win._really_quit = True
win.close()
wait(0.3)
win.deleteLater()

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
