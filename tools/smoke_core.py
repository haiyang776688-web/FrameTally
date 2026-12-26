# -*- coding: utf-8 -*-
"""开源版核心链路冒烟测试（无需界面 / 无需 ffmpeg）。

覆盖：管理员创建与密码校验 → 账号体系 → 全局设置 / 自定义档位与规则 →
交付 / 确认 / 改档 / 退回 / 返修 → 统计表与 Excel 导出 → 本机目录模板 → 备份。

运行：python tools/smoke_core.py
"""
import shutil
import sys
import tempfile
import zipfile
from datetime import date
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import billing  # noqa: E402
import gsettings  # noqa: E402
import library  # noqa: E402
import report  # noqa: E402
import rules  # noqa: E402
import store  # noqa: E402
from store import SharedStore  # noqa: E402

FAILS = []


def check(cond, label, extra=""):
    if not cond:
        FAILS.append(f"{label} {extra}".strip())
        print("  FAIL", label, extra)
    return cond


def main():
    tmp = Path(tempfile.mkdtemp(prefix="kaifa_smoke_"))
    try:
        _run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print(f"\nFAILURES: {len(FAILS)}")
        for f in FAILS:
            print(" -", f)
        return 1
    print("\nSMOKE_OK")
    return 0


def _run(tmp: Path):
    root = tmp / "shared"
    st = SharedStore(root)
    st.ensure_layout()

    # ---------- 管理员
    check(not st.has_admin(), "初始应无管理员")
    st.create_admin("admin", "Admin@12345")
    check(st.has_admin(), "创建管理员后 has_admin")
    ok, msg = st.verify_admin("admin", "Admin@12345")
    check(ok, "管理员正确密码登录", msg)
    ok, msg = st.verify_admin("admin", "wrong-password")
    check(not ok, "错误密码应被拒绝")
    try:
        st.create_admin("admin", "Admin@12345")
        check(False, "重复管理员名应报错")
    except ValueError:
        pass
    try:
        st.remove_admin("admin")
        check(False, "唯一管理员不应被删除")
    except ValueError:
        pass
    st.set_admin_password("admin", "NewAdmin@123")
    ok, _ = st.verify_admin("admin", "NewAdmin@123")
    check(ok, "重置管理员密码后可用新密码登录")

    # ---------- 号主 / 剪辑师
    st.add_owner("张三", "张三")
    st.add_editor("李四", "张三")
    accts = st.load_accounts(fresh=True)
    check([o["name"] for o in accts["owners"]] == ["张三"], "号主列表")
    check([e["name"] for e in accts["editors"]] == ["李四"], "剪辑师列表")
    check([a["name"] for a in accts["admins"]] == ["admin"], "管理员不属于号主/剪辑师")

    # ---------- 默认全局设置
    s = st.load_settings(fresh=True)
    check(billing.TIERS == ["高剪", "中剪", "普剪"], "默认档位", str(billing.TIERS))
    check(billing.count_for("高剪", 95) == 2, "高剪95s=2")
    check(billing.count_for("中剪", 131) == 2, "中剪131s=2")
    check(gsettings.option("detect_enabled") is False, "检测默认关闭")

    # ---------- 自定义档位与规则 + 条数精度
    st.save_settings({
        "version": 1,
        "tiers": [
            {"name": "A档", "enabled": True, "color": "#111111", "weight": 1.5,
             "rule": {"type": "per_seconds", "seconds": 60}},
            {"name": "B档", "enabled": True, "color": "#222222", "weight": 1,
             "rule": {"type": "fixed", "count": 2}},
            {"name": "停用档", "enabled": False, "color": "#333333", "weight": 1,
             "rule": {"type": "fixed", "count": 9}},
        ],
        "terms": {"owner": "老板", "editor": "剪辑", "admin": "超管"},
        "options": {"count_step": 1.0, "local_dir_template": "{month2}/{date}/{folder}",
                    "month_by": "submit", "detect_enabled": True, "detect_mode": "auto"},
    })
    check(billing.TIERS == ["A档", "B档"], "启用档位生效", str(billing.TIERS))
    check(billing.base_tier_name() == "B档", "基准档位=最后一个启用档位")
    check(billing.TIER_WEIGHTS.get("A档") == 1.5, "折算权重")
    check(billing.count_for("A档", 61) == 2, "A档61s: ceil(61/60)=2")
    check(billing.count_for("B档", 30) == 2, "B档固定2条")
    check(billing.count_for("停用档", 30) == 9, "停用档历史规则保留")
    check(billing.count_for("不存在档位", 30) == 2, "未知档位回退基准档(最后一个启用档)规则")
    check(gsettings.term("owner") == "老板", "称谓生效")
    check(gsettings.option("count_step") == 1.0, "条数精度生效")
    check(gsettings.option("local_dir_template") == "{month2}/{date}/{folder}", "目录模板生效")

    # ---------- 本机目录模板
    cfg = {"local_root": str(tmp / "local"), "local_dir_template": "{month2}/{date}/{folder}"}
    p1 = library.local_dir_for(cfg, "", "1221", "任务包")
    check(str(p1).replace("\\", "/").endswith("/local/12/1221/任务包"), "自定义目录模板", str(p1))
    cfg2 = {"local_root": str(tmp / "local"), "local_dir_template": ""}
    p2 = library.local_dir_for(cfg2, "", "1221", "任务包")
    check(str(p2).replace("\\", "/").endswith("/local/12/1221/任务包"), "cfg 为空回退全局模板", str(p2))

    # ---------- 交付 → 确认 → 统计（不依赖 ffmpeg：桩掉时长读取）
    orig_probe = store.probe_duration
    store.probe_duration = lambda p: 95.0
    try:
        video = tmp / "成片.mp4"
        video.write_bytes(b"fake-video-bytes")
        o1 = st.submit_new(video, owner="张三", editor="李四", tier="A档",
                           group_key="示例客户群", group_name="示例客户群")
        check(o1["tier"] == "A档" and o1["count"] == 2, "交付计条 A档95s=2", str(o1.get("count")))
        check(o1["status"] == "pending", "新单待确认")
        o1 = st.confirm_order(o1["orderId"], "张三")
        check(o1["status"] == "locked" and o1["lockedCount"] == 2, "确认锁定")

        o2 = st.submit_new(video, owner="张三", editor="李四", tier="B档",
                           group_key="示例客户群", group_name="示例客户群")
        check(o2["count"] == 2, "B档固定2条")
        o2 = st.confirm_order(o2["orderId"], "张三")
        o2 = st.change_tier(o2["orderId"], "A档", "张三")
        check(o2["tier"] == "A档" and o2["lockedTier"] == "A档" and o2["lockedCount"] == 2,
              "已锁定单改档重算", f"{o2.get('tier')}/{o2.get('lockedCount')}")
        try:
            st.change_tier(o2["orderId"], "不存在档位", "张三")
            check(False, "非法档位应被拒绝")
        except ValueError:
            pass

        # 退回 → 返修重交
        o3 = st.submit_new(video, owner="张三", editor="李四", tier="A档",
                           group_key="G2", group_name="G2客户")
        o3 = st.return_order(o3["orderId"], "张三", reason="字幕错字")
        check(o3["status"] == "returned", "退回")
        o3 = st.submit_revision(o3["orderId"], video, editor="李四", tier="A档", note="已改")
        check(o3["status"] == "pending" and o3["version"] == 2, "返修重交 v2")

        # ---------- 统计
        orders = st.all_orders()
        h1, r1 = report.editor_month_table(orders, date.today().year, date.today().month)
        check("A档条数" in h1 and "B档条数" in h1 and "普剪条数" not in h1, "表1动态档位列", str(h1))
        row = next((x for x in r1 if x["人员"] == "李四"), None)
        check(row is not None and row["本月条数"] == 4, "表1月条数=4", str(row and row.get("本月条数")))
        check(row is not None and row["A档条数"] == 4, "表1 A档条数=4", str(row and row.get("A档条数")))
        h2, r2 = report.editor_daily_table(orders, date.today())
        check("折算B档条数" in h2, "表1-B按基准档位命名列", str(h2))
        row2 = next((x for x in r2 if x["人员"] == "李四"), None)
        check(row2 is not None and row2["折算B档条数"] == 6.0, "表1-B折算=4×1.5=6", str(row2))
        hg, rg = report.group_cumulative_table(orders, st.load_groups(), date.today())
        check(len(rg) >= 2, "表2客户群累计", str(rg))
        xls = tmp / "统计.xlsx"
        report.export_excel(xls, h1, r1, hg, rg, {"year": date.today().year, "month": date.today().month,
                                                  "as_of": date.today()}, t3_headers=h2, t3_rows=r2)
        check(xls.is_file() and xls.stat().st_size > 1000, "Excel 导出")
    finally:
        store.probe_duration = orig_probe

    # ---------- 备份
    res = st.backup_system(keep=3)
    check(res.get("ok") and Path(res["file"]).is_file(), "系统备份 zip")
    check(zipfile.ZipFile(res["file"]).namelist(), "备份包非空")

    # ---------- 重置默认设置
    st.save_settings(gsettings.default_settings())
    check(billing.TIERS == ["高剪", "中剪", "普剪"], "恢复默认档位")
    p3 = library.local_dir_for(cfg2, "", "1221", "任务包")
    check(str(p3).replace("\\", "/").endswith("/local/12月/1221/任务包"), "默认目录模板", str(p3))

    # ---------- 统计范围隔离（号主只看本人及名下剪辑师；剪辑师只看本人）
    _test_scope(tmp)


def _test_scope(tmp: Path):
    root = tmp / "scope_shared"
    st = SharedStore(root)
    st.ensure_layout()
    st.create_admin("admin", "Admin@12345")
    st.add_owner("甲", "甲")
    st.add_owner("乙", "乙")
    st.add_editor("戊", "甲")
    st.add_editor("己", "乙")
    st.load_settings(fresh=True)

    orig_probe = store.probe_duration
    store.probe_duration = lambda p: 95.0
    try:
        video = tmp / "scope_video.mp4"
        video.write_bytes(b"fake-video-bytes")
        o1 = st.submit_new(video, owner="甲", editor="戊", tier="高剪", group_key="G甲", group_name="甲客户群")
        st.confirm_order(o1["orderId"], "甲")
        o2 = st.submit_new(video, owner="甲", editor="甲", source="owner_self", tier="中剪",
                           group_key="G甲", group_name="甲客户群")
        o3 = st.submit_new(video, owner="乙", editor="己", tier="普剪", group_key="G乙", group_name="乙客户群")
        st.confirm_order(o3["orderId"], "乙")
        # 乙的待确认（未锁定）单：不应计入乙的累计，也不应出现在甲的任何统计里
        st.submit_new(video, owner="乙", editor="己", tier="高剪", group_key="G乙", group_name="乙客户群")
        # 戊给乙做一张单（跨号主交付）：不应出现在甲/戊的统计里
        o5 = st.submit_new(video, owner="乙", editor="戊", tier="高剪", group_key="G乙", group_name="乙客户群")
        st.confirm_order(o5["orderId"], "乙")

        orders = st.all_orders()
        groups = st.load_groups()
        year, month, today = date.today().year, date.today().month, date.today()

        # --- 号主 甲
        oa, ga, sa = report.scope_data(orders, groups, "owner", "甲")
        check(sa.get("owner_scope") == "甲", "号主甲 scope 标识")
        check(all(o.get("owner") == "甲" for o in oa) and len(oa) == 2, "号主甲只拿到本人订单", str(len(oa)))
        check(set(ga["groups"].keys()) == {"G甲"}, "号主甲只拿到本人客户群", str(list(ga["groups"].keys())))
        h1, r1 = report.editor_month_table(oa, year, month)
        h2, r2 = report.group_cumulative_table(oa, ga, today)
        h3, r3 = report.editor_daily_table(oa, today)
        names1 = {x["人员"] for x in r1}
        check(names1 == {"戊", "甲"}, "号主甲表1只含名下人员", str(names1))
        check({x["客户群"] for x in r2} == {"甲客户群"}, "号主甲表2只有本人客户群", str([x["客户群"] for x in r2]))
        g甲 = next(x for x in r2 if x["客户群"] == "甲客户群")
        check(g甲["累计成片数"] == 2, "号主甲客户群累计只算本人单", str(g甲["累计成片数"]))
        check(sum(x["本月条数"] for x in r1) == 2 + 1, "号主甲月条数合计=戊2+自剪1",
              str([(x["人员"], x["本月条数"]) for x in r1]))
        check("己" not in names1, "号主甲看不到其他号主剪辑师")
        # 待确认单不应计入客户群累计；中剪95s=1条（2分钟内1条）
        check(g甲["累计条数"] == 3, "号主甲累计条数=3", str(g甲["累计条数"]))

        # 导出标题带范围说明
        xls = tmp / "scope_owner.xlsx"
        xls_args = {"year": year, "month": month, "as_of": today, "scope_note": "仅号主 甲 本人及名下剪辑师数据"}
        report.export_excel(xls, h1, r1, h2, r2, xls_args, t3_headers=h3, t3_rows=r3)
        try:
            from openpyxl import load_workbook
            wb = load_workbook(xls, read_only=True)
            ws = wb[wb.sheetnames[0]]
            title_cells = str(ws.cell(1, 1).value or "")
            check("仅号主 甲" in title_cells, "导出标题含范围说明", title_cells[:60])
            wb.close()
        except Exception as e:
            check(False, "读取导出标题失败", str(e))

        # --- 号主 乙
        ob, gb, sb = report.scope_data(orders, groups, "owner", "乙")
        check(all(o.get("owner") == "乙" for o in ob) and len(ob) == 3, "号主乙只拿到本人订单", str(len(ob)))
        check(set(gb["groups"].keys()) == {"G乙"}, "号主乙只拿到本人客户群", str(list(gb["groups"].keys())))
        _, r2b = report.group_cumulative_table(ob, gb, today)
        check({x["客户群"] for x in r2b} == {"乙客户群"}, "号主乙表2只有本人客户群")
        # 己（普剪95s=1条）+ 戊给乙的跨号主单（高剪95s=2条）；待确认单不计
        g乙 = r2b[0]
        check(g乙["累计成片数"] == 2, "号主乙累计只算已锁定本人单", str(g乙["累计成片数"]))
        _, r1b = report.editor_month_table(ob, year, month)
        check({x["人员"] for x in r1b} == {"己", "戊"}, "号主乙表1含为其服务过的剪辑师", str([x["人员"] for x in r1b]))
        check(sum(x["本月条数"] for x in r1b) == 3, "号主乙月条数合计=己1+戊2",
              str([(x["人员"], x["本月条数"]) for x in r1b]))

        # --- 剪辑师 戊：只算本人交付的单（不含号主自剪、不含其他剪辑师的单）；跨号主的客户群只算本人条数
        oe, ge, se = report.scope_data(orders, groups, "editor", "戊")
        check(se.get("filter_editor") == "戊", "剪辑师戊 scope 标识")
        check(len(oe) == 2 and all(o.get("editor") == "戊" and o.get("source") != "owner_self" for o in oe),
              "剪辑师只保留本人非自剪订单", str([(o.get("owner"), o.get("editor"), o.get("source")) for o in oe]))
        check(set(ge["groups"].keys()) == {"G甲", "G乙"}, "剪辑师戊客户群只含本人交付过的群",
              str(list(ge["groups"].keys())))
        _, r2e = report.group_cumulative_table(oe, ge, today)
        emap = {x["客户群"]: x["累计成片数"] for x in r2e}
        check(emap == {"甲客户群": 1, "乙客户群": 1}, "剪辑师表2只算本人交付", str(emap))
        _, r1e = report.editor_month_table(oe, year, month)
        check({x["人员"] for x in r1e} == {"戊"}, "剪辑师表1只有本人行", str([x["人员"] for x in r1e]))

        # --- 剪辑师 己
        oe2, ge2, _ = report.scope_data(orders, groups, "editor", "己")
        check(set(ge2["groups"].keys()) == {"G乙"}, "剪辑师己客户群只含本人交付过的群", str(list(ge2["groups"].keys())))
        _, r2e2 = report.group_cumulative_table(oe2, ge2, today)
        check(r2e2 and r2e2[0]["累计成片数"] == 1, "剪辑师己表2只算本人已锁定单", str(r2e2))
    finally:
        store.probe_duration = orig_probe


if __name__ == "__main__":
    sys.exit(main())
