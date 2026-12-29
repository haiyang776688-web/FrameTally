# -*- coding: utf-8 -*-
"""崩溃诊断日志（仅本机 data/）测试：不上传、不联网。"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import crashlog

fails = []


def check(name, got, want):
    ok = got == want
    print(("  OK  " if ok else " FAIL ") + f"{name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        fails.append(name)


check("不含共享盘上传函数", hasattr(crashlog, "upload_crash_reports"), False)
check("仅本机说明", "不上传" in (crashlog.__doc__ or ""), True)

d = Path(tempfile.mkdtemp(prefix="ft_crashlog_"))
state = crashlog.init_runtime_logs(d, version="2.0.3")
check("faulthandler 已启用", state.get("faulthandler"), True)
prev = crashlog.begin_run(d, version="2.0.3")
check("running.flag 写入", (d / "running.flag").is_file(), True)
check("首次启动无异常退出标记", prev, None)
crashlog.log_error(d, "perf.startup", "init=3ms app=311ms window=382ms show=386ms version=2.0.3")
check("error.log 记录启动打点", "perf.startup" in (d / "error.log").read_text(encoding="utf-8"), True)
check("latest_logs 返回 error.log", any("error.log" in str(p) for p in crashlog.latest_logs(d)), True)
check("dumps 目录存在", crashlog.dumps_dir_for(d).parent == d, True)
report = crashlog.build_crash_report(d, version="2.0.3", who="号主-张三")
check("报告含版本与身份", ("2.0.3" in report and "张三" in report), True)
crashlog.end_run(d, reason="normal")
check("正常退出删除 running.flag", (d / "running.flag").exists(), False)
crashlog.disable()

print("\n失败项：", len(fails), fails)
sys.exit(1 if fails else 0)
