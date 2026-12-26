# -*- coding: utf-8 -*-
"""开源版管理员密码重置 / 补建管理员（命令行工具，离线可用）。

适用场景
  - 管理员忘记密码且没有其他管理员可代为重置；
  - 首次使用但误删了 accounts.json 里的管理员条目。

用法（在软件根目录执行）
  python tools/reset_admin.py <数据根目录> <管理员名称> <新密码>

示例
  python tools/reset_admin.py Z:/剪辑交付数据 admin NewPass2026

说明
  - 数据根目录 = 首次设置向导里填写的「数据根目录」（其下应有 _系统/accounts.json，或为空目录由本工具创建）；
  - 已存在同名管理员：重置密码并清除失败计数 / 锁定；
  - 不存在：新建该管理员；
  - 密码规则与界面一致：6~128 位，不能全为同一字符，不能与管理员名称相同。
"""
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import security  # noqa: E402
import store  # noqa: E402


def main(argv):
    if len(argv) < 4:
        print(__doc__)
        return 2
    root, name, password = argv[1].strip(), argv[2].strip(), argv[3]
    if not root:
        print("错误：数据根目录不能为空")
        return 2
    problem = security.password_problem(password, name)
    if problem:
        print("错误：" + problem)
        return 2
    root_p = Path(root)
    if root_p.exists() and not root_p.is_dir():
        print(f"错误：{root} 不是目录")
        return 2
    st = store.SharedStore(root_p)
    try:
        existed = name in st.admin_names()
        st.set_admin_password(name, password)
    except Exception as e:
        print("失败：" + str(e))
        return 1
    print(f"{'已重置' if existed else '已创建'}管理员「{name}」的密码；数据根目录：{st.root}")
    print("请妥善保管新密码，并建议登录后在『管理中心 → 账号管理』修改为只有你知道的密码。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
