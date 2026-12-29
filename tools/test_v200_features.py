# -*- coding: utf-8 -*-
"""v2.0 回归测试：人工调条 / 新单自动确认 / 卡片分页 / 缩略图优先级 / 检测限流 / 近3天 / 旧版本懒加载。

覆盖：
A. 修改次数（按版本 V2/V3/V4，不含首次）+ 人工调条（+1/-1 纠错、判定不加条 delta=0、锁定条数同步、规则建议 +1/+2/+3…）；
B. 旧版本懒加载：load_order 只读最新版 v*.json，旧版占位 _lazy，按需 load_version_record 能取到旧版路径；
C. 调条窗口（CountAdjustDialog）默认建议值/规则 kind/纠错 kind；
D. 待确认页：调条按钮生效并刷新卡片「调整」行；历史卡片墙显示人工调条原因（剪辑师可见）；
E. 新单自动确认：只对开启后新来的单生效、操作人记为「自动确认（号主名）」、修改≥3次不自动确认；
F. 卡片分页：待确认首批 30 张 + 显示更多；交付记录卡片墙首批 30 张 + 显示更多；
G. 缩略图双通道优先级（高优先级走高优先级线程池）；
H. 任务大厅「近 3 天未领」（文案/视图判断）；
I. 检测限流（MAX_FRAMES/MAX_DURATION_SEC、extract_frames max_frames）与检测 fps 1.0→0.5 一次性迁移。
"""
import os
import shutil
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

fails = []


def check(name, got, want):
    ok = got == want
    print(("  OK  " if ok else " FAIL ") + f"{name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        fails.append(name)


import seed_sandbox  # noqa: E402

seed_sandbox.main()
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

import config as app_config  # noqa: E402
import detect as detect_mod  # noqa: E402
import media  # noqa: E402
import store as store_mod  # noqa: E402
import thumbs  # noqa: E402
import main_window  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="v200_"))
_src_a = str(seed_sandbox.ASSETS / "成片A_高剪_62s_含三类信息.mp4")
_src_b = str(seed_sandbox.ASSETS / "成片B_中剪_131s_无敏感信息.mp4")
_src_c = str(seed_sandbox.ASSETS / "成片C_高剪_95s_仅手机号.mp4")


def wait(sec=0.3):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()


def wait_until(cond, timeout=10.0, step=0.02):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(step)
    app.processEvents()
    return bool(cond())


# 隔离迁移标记并预置已完成（避免窗口启动跑旧群迁移干扰）
_orig_mpath = store_mod.SharedStore._migrations_marker_path
store_mod.SharedStore._migrations_marker_path = lambda self: TMP / "migrations.json"
st = store_mod.SharedStore(seed_sandbox.Z)
st.mark_migration_done("legacy_groups_v1")

# ============================================================
print("== A. 修改次数 + 人工调条（store） ==")
# ============================================================
o0 = st.submit_new(_src_a, owner="张三", editor="李四", source="editor", tier="高剪",
                   group_key="12.11示例客户群C文案策划剪辑", group_name="12.11示例客户群C文案策划剪辑")
oid0 = o0["orderId"]
base0 = float(o0["count"])
check("A1 新单 reviseCount=0", int(o0.get("reviseCount") or 0), 0)
# 造 2 次修改 → V3（reviseCount=2）
for _i in range(2):
    st.return_order(oid0, "张三", reason=f"第{_i + 1}次修改")
    st.submit_revision(oid0, _src_b if _i == 0 else _src_c, editor="李四", tier="高剪")
o3 = st.load_order(oid0)
check("A2 两轮修改后版本 V3", int(o3.get("version") or 0), 3)
check("A3 reviseCount=2（按版本 V2/V3/V4，不含首次）", int(o3.get("reviseCount") or 0), 2)
check("A4 未满 3 次规则建议 +0", main_window.count_adjust_suggest(o3), 0)
# 手动 +1
_base3 = float(o3.get("count") or 0)
o4 = st.adjust_order_count(oid0, "张三", 1, fault="client", reason="客户反复改稿", kind="correct")
check("A5 人工 +1 后 countAdjust=1", float(o4.get("countAdjust") or 0), 1.0)
check("A6 人工 +1 后条数 = 规则折算 +1", float(o4.get("count") or 0), main_window.billing.norm_count(_base3 + 1))
check("A7 调整明细记录原因/责任方", (o4["adjustList"][0]["fault"], o4["adjustList"][0]["reason"]), ("client", "客户反复改稿"))
# 确认锁定：lockedCount 含人工调整
o5 = st.confirm_order(oid0, "张三")
check("A8 锁定条数含人工调整 +1", float(o5.get("lockedCount") or 0), main_window.billing.norm_count(_base3 + 1))
# -1 纠错
o6 = st.adjust_order_count(oid0, "张三", -1, fault="editor", reason="算错纠错", kind="correct")
check("A9 -1 纠错后条数回到规则值", float(o6.get("count") or 0), main_window.billing.norm_count(_base3))
check("A10 纠错后锁定条数同步回退", float(o6.get("lockedCount") or 0), main_window.billing.norm_count(_base3))
# 判定不加条（delta=0）
o7 = st.adjust_order_count(oid0, "张三", 0, fault="editor", reason="剪辑师内部返工不加条", kind="rule")
o7l = st.load_order(oid0)
check("A11 判定不加条：条数不变", float(o7l.get("count") or 0), main_window.billing.norm_count(_base3))
check("A12 判定不加条写入明细 declined=True", bool(o7l["adjustList"][-1].get("declined")), True)
check("A13 明细累计 3 条（+1 / -1 / 0）", len(o7l["adjustList"]), 3)
# 规则建议：rev=3 → +1、rev=4 → +2、rev=5 → +3；已加过会扣减
for rev, want in ((3, 1), (4, 2), (5, 3)):
    check(f"A14 reviseCount={rev} 规则建议 +{want}", main_window.count_adjust_suggest({"reviseCount": rev}), want)
check("A15 已按规则加 1 条后 rev=4 建议再 +1",
      main_window.count_adjust_suggest({"reviseCount": 4, "adjustList": [{"delta": 1, "kind": "rule", "declined": False}]}), 1)

# ============================================================
print("== B. 旧版本懒加载 ==")
# ============================================================
check("B1 versions 长度 3", len(o3.get("versions") or []), 3)
check("B2 旧版本为占位（_lazy=True 且无 storedRel）",
      (bool(o3["versions"][0].get("_lazy")) and not o3["versions"][0].get("storedRel")
       and bool(o3["versions"][1].get("_lazy"))), True)
check("B3 最新版是完整记录（非 _lazy，有 storedRel）",
      (not o3["versions"][-1].get("_lazy") and bool(o3["versions"][-1].get("storedRel"))), True)
_v1 = st.load_version_record(oid0, 1)
_v2 = st.load_version_record(oid0, 2)
check("B4 按需能读到旧版 V1/V2 记录", (isinstance(_v1, dict) and isinstance(_v2, dict)
                                      and bool(_v1.get("storedRel")) and bool(_v2.get("storedRel"))), True)

# ============================================================
print("== C. 调条窗口逻辑 ==")
# ============================================================
_od = {"orderId": "X", "editor": "李四", "tier": "高剪", "durationSec": 62.0, "count": 3,
       "countAdjust": 1, "reviseCount": 4, "version": 4,
       "adjustList": [{"delta": 1, "fault": "client", "reason": "r", "kind": "rule", "declined": False, "rev": 3}]}
dlg = main_window.CountAdjustDialog(None, _od)
check("C1 rev=4 已加1条 → 默认建议再 +1", dlg.spin.value(), 1.0)
dlg.spin.setValue(1.0)
dlg._on_ok()
rd = dlg.result_data()
check("C2 按建议 +1 记为 kind=rule", (rd["delta"], rd["kind"]), (1.0, "rule"))
dlg2 = main_window.CountAdjustDialog(None, _od)
dlg2.spin.setValue(-1.0)
dlg2._on_ok()
check("C3 负值纠错记为 kind=correct", (dlg2.result_data()["delta"], dlg2.result_data()["kind"]), (-1.0, "correct"))
dlg3 = main_window.CountAdjustDialog(None, _od)
dlg3.spin.setValue(0.0)
dlg3._on_ok()
check("C4 rev>=3 填 0 记为 rule + 判定不加条（delta=0）", (dlg3.result_data()["delta"], dlg3.result_data()["kind"]), (0.0, "rule"))

# ============================================================
print("== D/E. 待确认页：调条 UI / 自动确认 / 分页 ==")
# ============================================================
_orig_toast_info, _orig_toast_warn = main_window.Toast.info, main_window.Toast.warn
main_window.Toast.info = staticmethod(lambda *a, **k: None)
main_window.Toast.warn = staticmethod(lambda *a, **k: None)

win = main_window.MainWindow()
win.resize(1340, 880)
win.show()
wait(0.25)
win._apply_identity("owner", "张三", save=False)
wait(0.4)
for nm in ("_stop_notify", "_stop_return_notify", "_stop_clean", "_stop_dir_watchers"):
    try:
        getattr(win, nm)()
    except Exception:
        pass
try:
    win.tabs.setCurrentIndex(2)
    app.processEvents()
    confirm = win.tabs.widget(2)
    # 先造一张待确认单（编辑器来源，状态 pending）用于调条 UI 与自动确认基线
    o_adj = st.submit_new(_src_a, owner="张三", editor="李四", source="editor", tier="高剪",
                          group_key="12.11示例客户群C文案策划剪辑", group_name="12.11示例客户群C文案策划剪辑")
    oid_adj = o_adj["orderId"]
    _ready = wait_until(lambda: any(o.get("orderId") == oid_adj for o in (confirm.orders_all or []))
                        and (confirm.worker is None or not confirm.worker.isRunning()), timeout=12)
    check("D1 待确认页加载到新单", _ready, True)

    # 调条 UI：假窗口返回 +1（客户原因）
    class _FakeDlg:
        last = None

        def __init__(self, parent, order, for_confirm=False):
            _FakeDlg.last = (order.get("orderId"), bool(for_confirm))
            self._d = {"delta": 1.0, "fault": "client", "reason": "客户改稿", "kind": "correct"}

        def exec(self):
            return main_window.QDialog.DialogCode.Accepted

        def result_data(self):
            return dict(self._d)

    _orig_dlg = main_window.CountAdjustDialog
    main_window.CountAdjustDialog = _FakeDlg
    try:
        upd = confirm._adjust_order(oid_adj)
    finally:
        main_window.CountAdjustDialog = _orig_dlg
    check("D2 调条成功返回更新后订单", isinstance(upd, dict) and float(upd.get("countAdjust") or 0), 1.0)
    check("D3 共享盘订单已写入人工 +1", float(st.load_order(oid_adj).get("countAdjust") or 0), 1.0)
    _card = confirm.card_for(oid_adj)
    _card_txt = " ".join(lb.text() for lb in _card.findChildren(QLabel)) if _card is not None else ""
    check("D4 卡片显示人工调条行", ("人工 +1 条" in _card_txt and "客户原因" in _card_txt), True)
    # 历史卡片（剪辑师可见）：显示调条 + 原因
    _wall_d = main_window.HistoryCardWall(thumbs.ThumbCache())
    _wall_d.set_rows([st.load_order(oid_adj)])
    _hcard = _wall_d.card_for(oid_adj)
    _h_txt = " ".join(lb.text() for lb in _hcard.findChildren(QLabel)) if _hcard is not None else ""
    check("D5 历史卡片显示人工调条与原因（剪辑师可见）", ("人工 +1 条" in _h_txt and "客户改稿" in _h_txt), True)

    # E. 自动确认
    confirm._ac_entry()["on"] = True
    confirm._ac_entry()["skip_rev3"] = True
    confirm._load_auto_confirm_ui()
    check("E1 自动确认勾选框已勾上", bool(confirm.chk_auto_confirm.isChecked()), True)
    wait_until(lambda: (getattr(confirm, "_scan_worker", None) is None
                        or not confirm._scan_worker.isRunning()), timeout=10)
    # 新来一单（开启后）→ 自动确认
    o_new = st.submit_new(_src_b, owner="张三", editor="李四", source="editor", tier="中剪",
                          group_key="B11.27示例客户群A文案剪辑", group_name="B11.27示例客户群A文案剪辑")
    oid_new = o_new["orderId"]
    confirm.process_new_orders([st.load_order(oid_new)])
    _ac_ok = wait_until(lambda: st.load_order(oid_new).get("status") == "locked", timeout=8)
    check("E2 开启后新来的单被自动确认锁定", _ac_ok, True)
    _n_loaded = st.load_order(oid_new)
    check("E3 自动确认操作人记为「自动确认（张三）」", _n_loaded.get("lockedBy"), "自动确认（张三）")
    wait(0.2)
    check("E4 开启前已有的待确认单未被自动确认", st.load_order(oid_adj).get("status"), "pending")
    _e5_ok = wait_until(lambda: any(o.get("orderId") == oid_new and o.get("status") == "locked"
                                    for o in (confirm.orders_all or [])), timeout=6)
    check("E5 页面 orders_all 中自动确认单状态已更新", _e5_ok, True)
    # 修改≥3次不自动确认
    o_r = st.submit_new(_src_c, owner="张三", editor="李四", source="editor", tier="高剪",
                        group_key="12.11示例客户群C文案策划剪辑", group_name="12.11示例客户群C文案策划剪辑")
    oid_r = o_r["orderId"]
    for _i in range(3):
        st.return_order(oid_r, "张三", reason=f"改{_i + 1}")
        st.submit_revision(oid_r, _src_c, editor="李四", tier="高剪")
    o_rl = st.load_order(oid_r)
    check("E6 构造修改 3 次的待确认单", (int(o_rl.get("reviseCount") or 0), o_rl.get("status")), (3, "pending"))
    confirm.process_new_orders([o_rl])
    wait(0.5)
    check("E7 修改≥3次的单不自动确认（留人工判定）", st.load_order(oid_r).get("status"), "pending")
    # 关闭自动确认
    confirm._ac_entry()["on"] = False
    confirm._load_auto_confirm_ui()
    check("E8 取消勾选后自动确认关闭", bool(confirm.chk_auto_confirm.isChecked()), False)

    # F1 待确认页卡片分页：35 张合成单 → 首批 30 张 → 显示更多 → 35 张
    def _syn(i, source="editor"):
        return {"orderId": f"D20261229-1300{i:02d}-SYN{i:02d}", "owner": "张三", "editor": "李四",
                "source": source, "tier": "高剪", "version": 1, "durationSec": 62.0, "count": 2,
                "groupKey": "12.11示例客户群C文案策划剪辑", "groupName": "12.11示例客户群C文案策划剪辑",
                "status": "pending", "statusText": "待确认",
                "submittedAt": f"2026-12-29T13:{i % 60:02d}:00", "lockedAt": None, "returnedAt": None,
                "returnedKind": "", "returnReason": "", "feedbackNotes": [], "feedbackImages": [],
                "filePath": "", "storedRel": "", "versions": [{"version": 1, "createdAt": "2026-12-29T13:00:00"}],
                "events": [{"type": "submit", "ts": "2026-12-29T13:00:00"}], "review": None, "note": "",
                "reviseCount": 0, "countAdjust": 0, "adjustList": []}

    confirm.orders_all = [_syn(i) for i in range(35)]
    confirm._fill_fp = None
    confirm._card_ctx = None
    confirm._fill(force=True)
    app.processEvents()
    check("F1 待确认首批只渲染 30 张", len(confirm._cards), 30)
    check("F1 出现「显示更多」条", not confirm.cards_more_bar.isHidden(), True)
    check("F1 提示条文案含 30 / 35", ("30 / 35" in confirm.cards_more_lbl.text()), True)
    confirm.btn_cards_more.click()
    app.processEvents()
    check("F2 点「显示更多」后渲染全部 35 张", len(confirm._cards), 35)
    check("F2 全部显示后提示条隐藏", confirm.cards_more_bar.isHidden(), True)
    # F3 筛选上下文变化重置为 30
    confirm.filter_combo.setCurrentText("待确认")
    app.processEvents()
    check("F3 筛选变化后卡片分页重置 30", len(confirm._cards), 30)

    # F4 交付记录卡片墙分页
    wall = main_window.HistoryCardWall(thumbs.ThumbCache())
    rows = []
    for i in range(35):
        rows.append({"orderId": f"H{i:03d}", "status": "pending", "statusText": "待确认", "source": "editor",
                     "tier": "高剪", "count": 2, "durationSec": 62.0, "version": 1,
                     "submittedAt": "2026-12-29T13:00:00", "lockedAt": "", "returnedAt": "",
                     "groupKey": "12.11示例客户群C文案策划剪辑", "groupName": "12.11示例客户群C文案策划剪辑",
                     "filePath": "", "feedbackNotes": [], "feedbackImages": [], "note": ""})
    wall.set_rows(rows)
    app.processEvents()
    check("F4 交付记录首批只渲染 30 张", wall.card_count(), 30)
    check("F4 显示更多条可见", not wall.more_bar.isHidden(), True)
    wall.btn_more.click()
    app.processEvents()
    check("F5 点显示更多后渲染 35 张", wall.card_count(), 35)
    check("F5 全部显示后隐藏", wall.more_bar.isHidden(), True)
    wall.set_rows(rows[:10])
    app.processEvents()
    check("F6 记录集合变化后重置分页", (wall.card_count(), wall.more_bar.isHidden()), (10, True))

    # H. 任务大厅近 3 天
    hall = win.tabs.widget(0)
    check("H1 勾选框文案=近 3 天未领", hall.chk_week.text(), "近 3 天未领")
    hall.chk_week.blockSignals(True)
    hall.chk_week.setChecked(True)
    hall.chk_week.blockSignals(False)
    check("H2 视图标签=近 3 天", hall._view_label(), "近 3 天")
    _td = date.today()
    check("H3 今天/2天前在视图内、3天前不在",
          (hall._in_current_view({"date": _td.isoformat()}),
           hall._in_current_view({"date": (_td - timedelta(days=2)).isoformat()}),
           hall._in_current_view({"date": (_td - timedelta(days=3)).isoformat()})), (True, True, False))

    # 版本切换旧版路径：懒加载占位可按需取到旧版文件
    confirm._ver_sel[oid0] = 1
    _o3_now = st.load_order(oid0)
    _p1 = confirm._version_path(_o3_now)
    _rel1 = (_v1 or {}).get("storedRel") or ""
    check("D6 切旧版 V1 能取到旧版文件路径", bool(_rel1) and _p1.replace("\\", "/").endswith(_rel1.replace("\\", "/")), True)
finally:
    main_window.Toast.info, main_window.Toast.warn = _orig_toast_info, _orig_toast_warn
    store_mod.SharedStore._migrations_marker_path = _orig_mpath
    try:
        for nm in ("_stop_notify", "_stop_return_notify", "_stop_clean", "_stop_dir_watchers"):
            getattr(win, nm)()
    except Exception:
        pass
    try:
        win._really_quit = True
        win.close()
        wait(0.2)
    except Exception:
        pass

# ============================================================
print("== G. 缩略图优先级通道 ==")
# ============================================================
tc = thumbs.ThumbCache()


class _FakePool:
    def __init__(self):
        self.started = []

    def start(self, task):
        self.started.append(task)


_fh, _fl = _FakePool(), _FakePool()
tc._pool_hi, tc._pool_lo = _fh, _fl
check("G1 高优先级请求走 hi 线程池", tc.request("k-hi", "p-hi", high=True), True)
check("G2 低优先级请求走 lo 线程池", tc.request("k-lo", "p-lo"), True)
check("G3 路由正确", (len(_fh.started), len(_fl.started)), (1, 1))
check("G4 重复请求（pending 中）不重复入队", tc.request("k-hi", "p-hi", high=True), False)

# ============================================================
print("== I. 检测限流 + fps 迁移 ==")
# ============================================================
check("I1 最大帧数/最长检测时长常量", (detect_mod.MAX_FRAMES, detect_mod.MAX_DURATION_SEC), (90, 180))
_fdir = TMP / "frames"
_n = media.extract_frames(_src_c, _fdir, fps=1.0, width=160, max_frames=2, max_sec=10)
check("I2 extract_frames max_frames=2 最多抽 2 帧", 1 <= _n <= 2, True)
_cfg1 = {"detect": {"fps": 1.0}}
check("I3 fps=1.0 迁移到 0.5 并打标记", (app_config.migrate_detect_fps_20(_cfg1), _cfg1["detect"]["fps"]), (True, 0.5))
check("I4 第二次迁移不再改动", app_config.migrate_detect_fps_20(_cfg1), False)
_cfg2 = {"detect": {"fps": 2.0}}
app_config.migrate_detect_fps_20(_cfg2)
check("I5 用户自定义 fps=2.0 不被改", _cfg2["detect"]["fps"], 2.0)

# 收尾
try:
    shutil.rmtree(str(TMP), ignore_errors=True)
except Exception:
    pass

print()
print("失败项：", len(fails), fails)
