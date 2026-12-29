# -*- coding: utf-8 -*-
"""生成沙盘（T:/FrameTally/sandbox），用于联调，不碰真实 Z 盘。

沙盘内容：
  sandbox/Z/张三/{月}月/{月}{日} 等  —— 模拟共享盘任务目录（日期=运行当天）+ 快捷方式
  sandbox/Z/_系统/accounts.json
  sandbox/local             —— 模拟剪辑师本地工作根
  sandbox/_assets           —— 生成的测试成片（含二维码/手机号/车牌）
"""
import json
import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402
import qrcode  # noqa: E402

import config as appcfg  # noqa: E402
from store import SharedStore  # noqa: E402
from media import find_tool  # noqa: E402

SANDBOX = ROOT / "sandbox"
Z = SANDBOX / "Z"
LOCAL = SANDBOX / "local"
ASSETS = SANDBOX / "_assets"
FONT = "C:/Windows/Fonts/msyh.ttc"
FONT_B = "C:/Windows/Fonts/msyhbd.ttc"


def run(cmd):
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", "ignore")[-800:])


def make_card(path, with_qr=True, with_phone=True, with_plate=True, label="示例成片"):
    img = Image.new("RGB", (640, 360), (245, 247, 250))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 640, 74], fill=(30, 58, 138))
    d.text((22, 18), label, font=ImageFont.truetype(FONT_B, 30), fill="white")
    y = 110
    if with_qr:
        qr = qrcode.QRCode(border=1, box_size=6)
        qr.add_data("https://example.com/promo?from=video")
        qr.make(fit=True)
        qimg = qr.make_image(fill_color="black", back_color="white").convert("RGB").resize((132, 132))
        img.paste(qimg, (28, y + 6))
        d.text((180, y + 12), "扫码咨询 / 加微信", font=ImageFont.truetype(FONT, 28), fill=(17, 24, 39))
        d.text((180, y + 54), "二维码测试内容", font=ImageFont.truetype(FONT, 24), fill=(75, 85, 99))
        y += 152
    if with_phone:
        d.text((30, y), "合作电话 138-1234-5678", font=ImageFont.truetype(FONT, 34), fill=(185, 28, 28))
        y += 52
    if with_plate:
        d.text((30, y), "车牌号：京A12345", font=ImageFont.truetype(FONT, 34), fill=(15, 23, 42))
    img.save(path)


def make_video_from_card(card_png, out_mp4, seconds):
    ffmpeg = find_tool("ffmpeg")
    run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-loop", "1", "-framerate", "5",
         "-i", str(card_png), "-t", str(seconds), "-r", "5",
         "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(out_mp4)])


def make_plain_clip(out_mp4, seconds=2, color="0x94a3b8"):
    ffmpeg = find_tool("ffmpeg")
    run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"color=c={color}:s=320x180:r=5:d={seconds}",
         "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(out_mp4)])


def make_png(path, size=(320, 200), color=(203, 213, 225)):
    Image.new("RGB", size, color).save(path)


def make_lnk(lnk_path, target_path):
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        sh = win32com.client.Dispatch("WScript.Shell")
        sc = sh.CreateShortcut(str(lnk_path))
        sc.TargetPath = str(target_path)
        sc.Save()
        pythoncom.CoUninitialize()
        return True
    except Exception as e:
        print("  ! 创建快捷方式失败:", e)
        return False


def fill_material(folder: Path, n_videos=2, plans=("口播",), dummy_clip=None):
    dummy_clip = dummy_clip or (ASSETS / "素材占位.mp4")
    folder.mkdir(parents=True, exist_ok=True)
    for p in plans:
        sub = folder / p
        sub.mkdir(parents=True, exist_ok=True)
        for i in range(n_videos):
            shutil.copy2(dummy_clip, sub / f"IMG_{1000 + i}.MP4")
    make_png(folder / "封面.png")
    make_png(folder / "参考.png", color=(226, 232, 240))


def main():
    if SANDBOX.exists():
        # 仅清理本项目 sandbox 目录
        shutil.rmtree(SANDBOX, ignore_errors=True)
    for d in (Z, LOCAL, ASSETS):
        d.mkdir(parents=True, exist_ok=True)

    # ---------- 测试成片
    card_a = ASSETS / "card_qr_phone_plate.png"
    card_c = ASSETS / "card_phone.png"
    card_b = ASSETS / "card_plain.png"
    make_card(card_a, True, True, True, "成片A · 二维码+手机号+车牌")
    make_card(card_c, False, True, False, "成片C · 仅手机号")
    make_card(card_b, False, False, False, "成片B · 干净画面")
    v_a = ASSETS / "成片A_高剪_62s_含三类信息.mp4"
    v_b = ASSETS / "成片B_中剪_131s_无敏感信息.mp4"
    v_c = ASSETS / "成片C_高剪_95s_仅手机号.mp4"
    print("生成测试成片 …")
    make_video_from_card(card_a, v_a, 62)
    make_video_from_card(card_b, v_b, 131)
    make_video_from_card(card_c, v_c, 95)
    dummy = ASSETS / "素材占位.mp4"
    make_plain_clip(dummy, 2)

    # ---------- 共享盘结构 & 账号
    store = SharedStore(Z)
    store.ensure_layout()
    accounts = {
        "owners": [
            {"name": "张三", "root": "张三"},
            {"name": "王五", "root": "王五"},
        ],
        "editors": [
            {"name": "李四", "owners": ["张三"]},
            {"name": "王芳", "owners": ["张三", "王五"]},
        ],
    }
    store.save_accounts(accounts)
    store.create_admin("admin", "Admin@123456")

    # 预置一个客户群：示例服务（首单 9.10）——用于复购识别测试
    store.register_contract("示例服务示例套餐", "张三", "2026-09-10", "1个月", False,
                            full_name="9.10示例服务示例套餐")

    today = date.today()
    yday = today - timedelta(days=1)

    def ddir(root, d):
        return root / f"{d.month}月" / f"{d.month}{d.day:02d}"

    d1221 = ddir(Z / "张三", today)
    d1220 = ddir(Z / "张三", yday)
    d1221.mkdir(parents=True, exist_ok=True)
    d1220.mkdir(parents=True, exist_ok=True)

    # 1) 状态备注（等文案）+ 嵌套 1/ 子目录，3 个视频
    t1 = d1221 / "（等文案）A12.5示例客户群Bvlog一个月文案剪辑"
    fill_material(t1 / "1", 3, plans=("",))
    # 2) 未领取，单层
    t2 = d1221 / "B11.27示例客户群A文案剪辑一个月"
    fill_material(t2, 2, plans=("",))
    # 3) 已领取（李四）
    t3 = d1221 / "（李四）AB11.24示例客户群F文案剪辑一个月"
    fill_material(t3, 4, plans=("物料",))
    # 4) 已领取（王芳）
    t4 = d1221 / "（王芳）B12.3示例客户群D文案剪辑一个月"
    fill_material(t4, 1, plans=("",))
    # 5) 复购（未领）
    t5 = d1221 / "复购10.13示例服务4个月示例套餐"
    fill_material(t5, 5, plans=("口播",))
    # 6) 状态（暂时不剪）
    t6 = d1221 / "（暂时不剪）B11.29示例客户群G文案剪辑月一群"
    fill_material(t6, 3, plans=("",))
    # 7) 昨天未领
    t7 = d1220 / "B12.10示例客户群E一个月文案剪辑"
    fill_material(t7, 2, plans=("",))
    # 8) 快捷方式指向归档目录（2 个视频）
    archive = Z / "张三" / "归档素材" / "12.11示例客户群C文案策划剪辑一个月"
    fill_material(archive, 2, plans=("",))
    lnk = d1221 / "12.11示例客户群C文案策划剪辑一个月 - 快捷方式.lnk"
    make_lnk(lnk, archive)

    # 王五（另一个号主：李四默认大厅显示张三，但可切号主标签领取/向王五交片）
    d2 = ddir(Z / "王五", today)
    t8 = d2 / "B12.14示例客户群H策划剪辑一个月"
    fill_material(t8, 2, plans=("",))

    # 本机配置
    cfg = appcfg.load_config()
    cfg.update({
        "shared_root": str(Z).replace("\\", "/"),
        "local_root": str(LOCAL).replace("\\", "/"),
        "refresh_minutes": 30,
        "last_user": {"role": "owner", "name": "张三"},
    })
    cfg.setdefault("detect", {})
    cfg["detect"].update({"enabled": True, "fps": 0.5, "width": 640})
    appcfg.save_config(cfg)
    print("沙盘已生成：", SANDBOX)
    print("  共享盘:", Z)
    print("  本地  :", LOCAL)
    print("  成片  :", v_a.name, "|", v_b.name, "|", v_c.name)


if __name__ == "__main__":
    main()
