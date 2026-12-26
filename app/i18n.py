# -*- coding: utf-8 -*-
"""界面语言（中文 / English）与角色称谓显示。

设计：
- 界面源码里的文案仍是中文原文（便于维护、也便于中文模式下按管理员配置的称谓统一替换）；
- 通过 `tr()` 把中文原文映射为英文（内置词典 + 动态句式正则），未命中词典的长提示保留中文；
- `install_qt_hooks()` 在程序启动时挂钩 Qt 的常用文字 setter / 弹窗方法与全局事件过滤器，
  让新老界面、对话框、动态刷新的按钮/标签都能自动走翻译，无需逐处修改源码；
- 语言默认 `zh`；英文模式为 `en`。语言保存在本机 data/config.json 的 `language` 键。
- 中文模式下，若管理员在全局设置里改了角色称谓（如「号主」→「老板」），`tr()` 会把界面原文里的
  角色词统一替换为配置的称谓（单次替换缓存，避免重复替换叠加）。
"""
import re

LANG = "zh"
_DEFAULT_TERMS = {"owner": "号主", "editor": "剪辑师", "admin": "管理员"}
_TERMS = dict(_DEFAULT_TERMS)
_TERM_WORD_TO_KEY = {v: k for k, v in _DEFAULT_TERMS.items()}
_TERM_RE = re.compile("|".join(re.escape(w) for w in sorted(_DEFAULT_TERMS.values(), key=len, reverse=True)))
_OUT_CACHE = set()
_HOOKS_INSTALLED = False

# ---------------------------------------------------------------------------
# 英文词典（键 = 界面中文原文；英文模式下未命中的文案保持中文）
# ---------------------------------------------------------------------------
EN = {
    # 角色 / 通用词
    "号主": "Owner",
    "剪辑师": "Editor",
    "管理员": "Admin",
    "号主自剪": "Owner Self-edit",
    "号主称谓": "Owner label",
    "剪辑师称谓": "Editor label",
    "管理员称谓": "Admin label",
    "号主名称": "Owner name",
    "剪辑师名称": "Editor name",
    "管理员名称": "Admin name",
    "管理员密码": "Admin password",
    "管理员账号": "Admin account",
    "身份": "Role",
    "身份名称": "Name",
    "当前身份": "Current role",
    "未登录": "Not signed in",
    "登录": "Sign In",
    "登录失败": "Sign-in failed",
    "切换身份": "Switch Role",
    "退出": "Quit",
    "关于": "About",
    "备份": "Back up",
    "备份失败": "Backup failed",
    "备份间隔": "Backup interval",
    "本机设置": "Local Settings",
    "全局设置": "Global Settings",
    "保存设置": "Save Settings",
    "保存本机设置": "Save Local Settings",
    "保存全局设置": "Save Global Settings",
    "保存并应用档位": "Save & Apply Tiers",
    "已保存": "Saved",
    "保存失败": "Save failed",
    "恢复默认设置": "Restore Defaults",
    "恢复默认档位": "Restore Default Tiers",
    "恢复默认三档": "Restore Default 3 Tiers",
    "已恢复": "Restored",
    "恢复失败": "Restore failed",
    "刷新": "Refresh",
    "刷新记录": "Refresh Records",
    "刷新日志": "Refresh Log",
    "刷新目录列表": "Refresh Folders",
    "取消": "Cancel",
    "关闭": "Close",
    "确定": "OK",
    "好的": "OK",
    "知道了": "Got it",
    "保存": "Save",
    "删除": "Delete",
    "删除记录": "Delete Record",
    "删除客群": "Delete Group",
    "删除所选号主": "Delete Selected Owner",
    "删除所选剪辑师": "Delete Selected Editor",
    "删除所选管理员": "Delete Selected Admin",
    "删除所选分段": "Delete Selected Segment",
    "移除": "Remove",
    "移除所选": "Remove Selected",
    "移除这条任务的个人标签（不改任务名与领取状态）": "Remove this task's personal tag (keeps task name and claim state)",
    "添加": "Add",
    "添加号主": "Add Owner",
    "添加剪辑师": "Add Editor",
    "添加管理员": "Add Admin",
    "新增号主": "New Owner",
    "新增剪辑师": "New Editor",
    "新增档位": "New Tier",
    "添加分段": "Add Segment",
    "添加检测命中截图": "Add Detected Screenshot",
    "编辑": "Edit",
    "编辑所选": "Edit Selected",
    "修改客群": "Change Group",
    "修改我的密码": "Change My Password",
    "重置所选管理员密码": "Reset Selected Admin Password",
    "恢复": "Restore",
    "从回收站恢复": "Restore from Recycle Bin",
    "恢复默认": "Restore Default",
    "浏览": "Browse",
    "浏览…": "Browse…",
    "打开位置": "Open Location",
    "打开文件夹": "Open Folder",
    "打开数据目录": "Open Data Folder",
    "打开全部截图": "Open All Screenshots",
    "打开所选截图": "Open Selected Screenshots",
    "立即备份": "Back Up Now",
    "正在备份…": "Backing up…",
    "正在中断…": "Aborting…",
    "正在提交…": "Submitting…",
    "正在清理…": "Cleaning…",
    "正在统计…": "Calculating…",
    "正在扫描共享盘…": "Scanning shared drive…",
    "正在读取回收站…": "Loading recycle bin…",
    "正在读取交付记录…": "Loading delivery records…",
    "正在读取客户群列表…": "Loading client groups…",
    "正在统计已退回成片…": "Calculating returned clips…",
    "正在中断复制，清理未完成的文件…": "Aborting copy, cleaning incomplete files…",
    "扫描中…": "Scanning…",
    "扫描失败": "Scan failed",
    "统计中…": "Calculating…",
    "统计失败": "Calculation failed",
    "准备扫描…": "Ready to scan…",
    "首帧加载中…": "Loading thumbnail…",
    "检测中…": "Detecting…",
    "读取失败": "Load failed",
    "读取交付记录失败": "Failed to load delivery records",
    "回收站读取失败": "Failed to load recycle bin",
    "提交失败": "Submit failed",
    "提交成功": "Submitted",
    "删除失败": "Delete failed",
    "修改失败": "Update failed",
    "添加失败": "Add failed",
    "打开失败": "Open failed",
    "备份失败": "Backup failed",
    "恢复失败": "Restore failed",
    "名称重复": "Duplicate name",
    "名称不能为空": "Name is required",
    "名称不合法": "Invalid name",
    "名称": "Name",
    "缺少名称": "Missing name",
    "缺少密码": "Missing password",
    "缺少身份名称": "Missing role name",
    "输入有误": "Invalid input",
    "未找到该身份": "Role not found",
    "请填写数据根目录。": "Please fill in the data root folder.",
    "请填写管理员名称。": "Please fill in the admin name.",
    "请输入管理员密码。": "Please enter the admin password.",
    "请填写档位名称。": "Please fill in the tier name.",
    "请填写查找内容": "Find text required",
    "请填写问题描述": "Problem description required",
    "两次输入的密码不一致": "Passwords do not match",
    "两次输入的密码不一致。": "Passwords do not match.",
    "密码": "Password",
    "新密码": "New Password",
    "确认密码": "Confirm Password",
    "确认新密码": "Confirm New Password",
    "原密码": "Current Password",
    "旧密码": "Old Password",
    "首次使用": "First-time Setup",
    "数据根目录": "Data root folder",
    "共享盘根目录": "Shared drive root",
    "本地工作根目录": "Local work root",
    "本地工作目录模板": "Local folder template",
    "数据位置与备份": "Data Location & Backup",
    "任务大厅": "Task Hall",
    "任务大厅自动刷新": "Task Hall auto refresh",
    "交付成片": "Deliver Clips",
    "待确认": "Confirm",
    "号主确认": "Owner Confirm",
    "统计": "Statistics",
    "设置": "Settings",
    "管理中心": "Admin Center",
    "账号管理": "Accounts",
    "档位与计条规则": "Tiers & Counting Rules",
    "维护与关于": "Maintenance & About",
    "维护": "Maintenance",
    "条数统计": "Item Statistics",
    "客户群": "Client Group",
    "客户群：": "Client group:",
    "客群": "Client group",
    "状态": "Status",
    "备注": "Note",
    "备注：": "Note:",
    "说明(可选)": "Description (optional)",
    "操作": "Actions",
    "日期": "Date",
    "单号": "Order No.",
    "单号：": "Order No.:",
    "时长": "Duration",
    "档位": "Tier",
    "档位名称": "Tier name",
    "档位与规则": "Tiers & Rules",
    "规则类型": "Rule type",
    "计条规则": "Counting rule",
    "计条规则有误": "Invalid counting rule",
    "试算": "Preview",
    "试算：时长": "Preview: duration",
    "折算权重": "Conversion weight",
    "成品": "Final clip",
    "成片": "Clip",
    "成片时长": "Clip duration",
    "成片：": "Clip:",
    "成片数": "Clips",
    "条数": "Items",
    "条数精度": "Item precision",
    "条数精度与统计口径": "Item Precision & Statistics Basis",
    "月统计口径": "Monthly basis",
    "按确认锁定日归月（默认）": "By confirmation lock date (default)",
    "按提交日归月": "By submission date",
    "套餐期「1 个月」按几天算": "Days per package month",
    "套餐期「1 个月」按几天算": "Days per package month",
    "本机界面语言": "Interface language",
    "界面语言": "Interface language",
    "中文（简体）": "简体中文",
    "简体中文": "简体中文",
    "中文": "简体中文",
    "温度": "Temperature",
    "筛选": "Filter",
    "全部剪辑师": "All editors",
    "全部号主": "All owners",
    "搜索客户群": "Search client group",
    "按号主分标签": "Grouped by owner",
    "查看日期": "View date",
    "今天": "Today",
    "明天": "Tomorrow",
    "近 7 天未领": "Unclaimed · 7 days",
    "按号主分标签（默认你的号主，可切换其他号主领取）；点『领取』＝ 改名为（剪辑师）并复制到你的本地目录":
        "Tabs by owner (your owner is first; switch to claim for others). Click 'Claim' to rename as (Editor) and copy to your local folder",
    "近 7 天未领任务（按号主分标签，可切换其他号主领取）":
        "Unclaimed tasks in the last 7 days (tabs by owner; switch to claim for others)",
    "回收站": "Recycle Bin",
    "回收站（已删除的任务包）": "Recycle Bin (deleted tasks)",
    "回收站（已删除的交付记录）": "Recycle Bin (deleted delivery records)",
    "确认删除": "Confirm Delete",
    "确认删除任务": "Confirm Task Deletion",
    "确认删除号主": "Confirm Owner Deletion",
    "确认删除角色": "Confirm Role Deletion",
    "确认放弃任务": "Confirm Task Release",
    "确认重命名": "Confirm Rename",
    "确认指派剪辑师": "Confirm Editor Assignment",
    "确认完成": "Confirm Complete",
    "确认删除剪辑师": "Confirm Editor Deletion",
    "确认删除管理员": "Confirm Admin Deletion",
    "全部清理确认": "Confirm Clean All",
    "清空选择": "Clear Selection",
    "清空列表": "Clear List",
    "清除标签": "Clear Tag",
    "清除缓存（清理历史成片）": "Clear Cache (old clips)",
    "清除缓存完成": "Cache cleared",
    "清理已退回成片": "Clean Returned Clips",
    "清理已退回成片完成": "Returned clips cleaned",
    "清理": "Clean",
    "批量删除": "Batch Delete",
    "批量放弃": "Batch Release",
    "批量移动": "Batch Move",
    "批量重命名": "Batch Rename",
    "批量重命名任务": "Batch Rename Tasks",
    "批量操作": "Batch Actions",
    "已选 0 项": "0 selected",
    "搜索当前号主任务…": "Search current owner's tasks…",
    "中断复制": "Stop Copying",
    "复制到本地": "Copy to Local",
    "跳过复制（只领单）": "Skip copy (claim only)",
    "领取": "Claim",
    "领取成功": "Claimed",
    "待领取": "Unclaimed",
    "已领取：": "Claimed:",
    "已锁定": "Locked",
    "已退回": "Returned",
    "已删除": "Deleted",
    "已恢复": "Restored",
    "已保存": "Saved",
    "已修改": "Modified",
    "已改档": "Tier changed",
    "已改名为：": "Renamed to:",
    "已添加": "Added",
    "已清理": "Cleaned",
    "已选中": "Selected",
    "未选中": "Not selected",
    "未选择": "Not selected",
    "未设置": "Not set",
    "未归类": "Uncategorized",
    "无": "None",
    "无路径": "No path",
    "（无路径）": "(no path)",
    "（无）": "(none)",
    "（自剪）": "(self-edit)",
    "（当前）": "(current)",
    "（请先选择客户群）": "(select a client group first)",
    "（不设进度）": "(no progress)",
    "（新客户群：提交时自动建『首单』合同）": "(new group: a first-order contract is created on submit)",
    "无法预览": "Preview unavailable",
    "无法打开独立窗口": "Cannot open separate window",
    "无首帧": "No thumbnail",
    "打不开": "Cannot open",
    "提交交付": "Submit Delivery",
    "提交反馈": "Submit Feedback",
    "填写反馈": "Submit Feedback",
    "提交": "Submit",
    "预览": "Preview",
    "返修": "Rework",
    "返修原单": "Rework Original",
    "去返修": "Go to Rework",
    "退回": "Return",
    "退回修改": "Return for Revision",
    "检测": "Detect",
    "手动检测": "Manual detect",
    "内容检测": "Content Detection",
    "启用": "Enable",
    "启用 / 停用所选": "Enable / Disable Selected",
    "下载": "Download",
    "独立窗口": "Separate Window",
    "导出 Excel": "Export Excel",
    "添加截图": "Add Screenshot",
    "插入截图…": "Insert Screenshot…",
    "粘贴截图（Ctrl+V）": "Paste Screenshot (Ctrl+V)",
    "截图": "Screenshot",
    "自动附带": "Auto attach",
    "问题类型": "Issue type",
    "问题描述（必填）": "Description (required)",
    "说明(可选)": "Notes (optional)",
    "反馈": "Feedback",
    "Bug 反馈": "Bug Report",
    "Bug反馈": "Bug Report",
    "一键反馈给剪辑师": "Send Feedback to Editor",
    "任务标签": "Task Tag",
    "保存标签": "Save Tag",
    "进度标签": "Progress Tag",
    "制作顺序": "Production Order",
    "交付类型": "Delivery Type",
    "交付信息": "Delivery Info",
    "交付记录": "Delivery Records",
    "我的交付记录": "My Delivery Records",
    "交付记录保留": "Keep delivery records",
    "只搜索当前号主标签下的任务：客户群名 / 任务名 / 状态备注 / 领取人 / 我的标签（进度、顺序、备注）；\n多个关键词用空格分开（需同时包含）；按 Esc 清空":
        "Search only tasks under the current owner tab: group / task / status note / claimer / my tag (progress, order, note);\nseparate keywords with spaces (all must match); press Esc to clear",
    "选中一单查看检测结果": "Select an order to view detection results",
    "查看号主反馈": "View owner feedback",
    "查看指定日期（可选未来日期，如明天）的任务；默认今天": "View tasks for this date (future dates allowed); defaults to today",
    "保存我的号主目录": "Save My Owner Folder",
    "我的号主目录": "My Owner Folder",
    "默认号主": "Default owner",
    "号主名称（≤20字）": "Owner name (≤20 chars)",
    "剪辑师名称（≤20字）": "Editor name (≤20 chars)",
    "管理员名称": "Admin name",
    "管理员名称（≤24字）": "Admin name (≤24 chars)",
    "填写你的号主名称": "Enter your owner name",
    "填写管理员为你创建的剪辑师名称": "Enter the editor name created by admin",
    "选择或输入客户群": "Select or enter client group",
    "选择或填写你在共享盘根下的目录名（如 张三），也可直接填完整路径（如 Z:\\张三）。\n月份目录（11月、12月、1月…）与日期目录（1201、1202…）由程序自动识别，无需手动配置。":
        "Choose or type your folder name under the shared root (e.g. ZhangSan), or a full path (e.g. Z:\\ZhangSan).\nMonth folders (11月, 12月, …) and date folders (1201, 1202, …) are detected automatically.",
    "留空 = 按合同自动（如 3个月）": "Blank = use contract (e.g. 3 months)",
    "留空 = 无备注（统计表里显示 —）": "Blank = no note (shown as — in stats)",
    "留空 = 删除这段文字": "Blank = delete this text",
    "留空 = 恢复自动本期": "Blank = restore auto current period",
    "留空 = 恢复自动累计": "Blank = restore auto cumulative",
    "留空则自动按计条规则生成说明": "Blank = auto-generate from counting rule",
    "固定条数": "Fixed items",
    "每单固定": "Fixed per order",
    "每单固定条数 N": "Fixed items per order: N",
    "每单固定条数（不看时长）": "Fixed items per order (ignore duration)",
    "每单固定算 N 条（不看时长）": "Always N items per order (ignore duration)",
    "条（不看时长）": "items (ignore duration)",
    "每 N 秒累加": "Accumulate every N seconds",
    "每 X 秒 1 条": "1 item per X seconds",
    "每 X 秒 1 条（向上取整）": "1 item per X seconds (round up)",
    "每 X 秒 1 条，不足 X 秒按 1 条向上取整": "1 item per X seconds; partial time rounds up to 1 item",
    "每 X 秒算 1 条": "1 item per X seconds",
    "秒 = 1 条（向上取整，如 91 秒也按 2 条）": "sec = 1 item (round up; e.g. 91s → 2 items)",
    "分段累加（按时间段分别计算，默认档位规则用这个）": "Segmented accumulation (per time segment; default tier rule)",
    "分段累加": "Segmented accumulation",
    "封面": "Cover",
    "颜色(十六进制)": "Color (hex)",
    "条": "items",
    "份": "copies",
    "天": "days",
    "分钟": "min",
    "秒": "sec",
    "帧/秒": "fps",
    "每": "Every",
    "上移": "Move Up",
    "下移": "Move Down",
    "查找": "Find",
    "替换为": "Replace with",
    "目录": "Folder",
    "数值": "Value",
    "密码": "Password",
    "扫码": "Scan",
    "直播": "Live",
    "扫码直播": "Scan / Live",
    "去返修": "Go to Rework",
    "返修原单": "Rework Original",
    "重新载入": "Reload",
    "重新统计": "Recalculate",
    "预览成片": "Preview Clip",
    "另存副本": "Save a Copy",
    "打开": "Open",
    "打开原单": "Open Original",
    "开始检测": "Start Detection",
    "停止检测": "Stop Detection",
    "按最终版时长": "By final version duration",
    "按合同": "By contract",
    "到期日覆盖": "Expiry override",
    "套餐期覆盖": "Package period override",
    "应用到全部": "Apply to All",
    "客户群显示名称": "Group display name",
    "客户群累计截至": "Cumulative up to",
    "当日统计日期": "Daily statistics date",
    "统计月份": "Statistics month",
    "月": "Month",
    "年": "Year",
    "第": "No.",
    "期": "Period",
    "次": "times",
    "张": "clips",
    "位": "people",
    "备用": "Backup",
    "关于本软件": "About",
    "登录": "Sign In",
    # 报表表头 / 值
    "人员": "Person",
    "身份": "Role",
    "本月成片数": "Clips this month",
    "本月条数": "Items this month",
    "其中号主自剪": "of which owner self-edit",
    "剪辑交付": "Editor delivery",
    "待确认单数": "Pending orders",
    "待确认条数": "Pending items",
    "已退回单数": "Returned orders",
    "已退回条数": "Returned items",
    "客户群": "Client group",
    "累计成片数": "Total clips",
    "累计条数": "Total items",
    "今日新增": "Added today",
    "本期条数": "Current period items",
    "期次": "Period",
    "套餐期/到期": "Package / Expiry",
    "剪辑师 + 自剪": "Editor + self-edit",
    "剪辑师月总数": "Editor Monthly Total",
    "客户群累计": "Client Group Cumulative",
    "当日折算条数": "Daily Converted Items",
    "合计": "Total",
    "总计": "Total",
    "未开启（开源版默认关闭）· 如需使用可由管理员在『管理中心 → 全局设置』开启":
        "Disabled (off by default). Admin can enable it in Admin Center → Global Settings.",
    "高剪": "High-cut",
    "中剪": "Mid-cut",
    "普剪": "Standard-cut",
    "高剪条数": "High-cut items",
    "中剪条数": "Mid-cut items",
    "普剪条数": "Standard-cut items",
    "扫描共享盘失败": "Shared drive scan failed",
    "本地已有同名目录": "Folder already exists locally",
    "测试扫描结果": "Test Scan Result",
    "创建管理员并进入": "Create Admin & Enter",
    "导出成功": "Export successful",
    "导出失败": "Export failed",
    "已导出": "Exported",
    "没有可导出的数据": "No data to export",
    "没有可统计的数据": "No data to calculate",
    "统计范围": "Statistics scope",
    "全部号主": "All owners",
    "仅本人": "Self only",
    "本人及名下剪辑师": "Self and managed editors",
    "退出登录": "Sign Out",
    "切换账号": "Switch Account",
    "置顶": "Pin",
    "取消置顶": "Unpin",
    "拖动排序": "Drag to reorder",
    "新建档位": "New Tier",
    "档位设置": "Tier Settings",
    "交付": "Deliver",
    "待确认成片": "Clips to confirm",
    "待确认成片（0）": "Clips to confirm (0)",
    "暂无数据": "No data",
    "暂无记录": "No records",
    "加载中…": "Loading…",
    "保存成功": "Saved",
    "操作成功": "Done",
    "操作失败": "Operation failed",
    "选择目录": "Choose Folder",
    "选择文件夹": "Choose Folder",
    "打开文件": "Open File",
    "另存为": "Save As",
    "是否继续？": "Continue?",
    "确定要删除吗？": "Delete?",
}

# 动态句式（整串匹配后替换）
_PATTERNS = [
    (re.compile(r"^(.+)（待领 (\d+)）$"), r"\1 (\2 pending)"),
    (re.compile(r"^(.+)：共 (\d+) 个任务包，待领取 (\d+) 个；点击切换查看/领取$"),
     r"\1: \2 tasks, \3 unclaimed; click to switch"),
    (re.compile(r"^上次刷新 (.+) · 查看 (.+) · (.+)：(\d+) 个任务包，待领取 (\d+) 个$"),
     r"Last refresh \1 · View \2 · \3: \4 tasks, \5 unclaimed"),
    (re.compile(r"^上次刷新 (.+) · 查看 (.+) · (.+)：(\d+) 个任务包，待领取 (\d+) 个 ｜ 全部号主共 (\d+) 个，待领取 (\d+) 个$"),
     r"Last refresh \1 · View \2 · \3: \4 tasks, \5 unclaimed | All owners: \6 tasks, \7 unclaimed"),
    (re.compile(r"^每 (\d+) 分钟自动刷新 · 约 (\d+) 分钟后$"),
     r"Auto refresh every \1 min · in ~\2 min"),
    (re.compile(r"^已选 (\d+) 项$"), r"\1 selected"),
    (re.compile(r"^共 (\d+) 个成片 · 合计 ([\d.]+) 条$"), r"\1 clips · \2 items total"),
    (re.compile(r"^共 (\d+) 个成片 · 合计 ([\d.]+) 条 · 已选 (\d+) 项$"), r"\1 clips · \2 items total · \3 selected"),
    (re.compile(r"^([\d.]+) 条$"), r"\1 items"),
    (re.compile(r"^共 (\d+) 条$"), r"\1 items"),
    (re.compile(r"^(\d+) 个任务包$"), r"\1 tasks"),
    (re.compile(r"^(\d+) 个客户群$"), r"\1 groups"),
    (re.compile(r"^(\d+) 天$"), r"\1 days"),
    (re.compile(r"^(\d+) 分钟$"), r"\1 min"),
    (re.compile(r"^(\d+) 份$"), r"\1 copies"),
    (re.compile(r"^(\d+)月(\d+)日$"), r"\1/\2"),
    (re.compile(r"^查看 (.+)$"), r"View \1"),
    (re.compile(r"^(.+)（已选 (\d+) 项）$"), r"\1 (\2 selected)"),
    (re.compile(r"^已登录：(.+)$"), r"Signed in: \1"),
    (re.compile(r"^当前身份：(.+)$"), r"Current role: \1"),
    (re.compile(r"^(.+)条数$"), r"\1 items"),
    (re.compile(r"^(.+)单数$"), r"\1 orders"),
    (re.compile(r"^共 (\d+) 个任务包，待领取 (\d+) 个$"), r"\1 tasks, \2 unclaimed"),
    (re.compile(r"^已选 (\d+) 项，合计 ([\d.]+) 条$"), r"\1 selected, \2 items"),
    (re.compile(r"^当天新增 (\d+) 单 / ([\d.]+) 条$"), r"Added today: \1 orders / \2 items"),
    (re.compile(r"^已开启（(.+)，抽帧 ([\d.]+) 帧/秒）(.*)$"), r"Enabled (\1, \2 fps)\3"),
    (re.compile(r"^已锁定 (\d+) 单 / 待确认 (\d+) 单$"), r"Locked \1 / Pending \2"),
    (re.compile(r"^(.+)（(\d+) 个客户群）$"), r"\1 (\2 groups)"),
    (re.compile(r"^(.+)（共 (\d+) 条）$"), r"\1 (\2 items)"),
]


def set_language(lang: str):
    global LANG
    new = "en" if str(lang or "").strip().lower().startswith("en") else "zh"
    if new != LANG:
        LANG = new
        _OUT_CACHE.clear()
    return LANG


def get_language() -> str:
    return LANG


def is_en() -> bool:
    return LANG == "en"


def set_terms(terms):
    """管理员在全局设置里保存称谓后调用；后续所有界面/导出都按新称谓显示。"""
    global _TERMS
    out = dict(_DEFAULT_TERMS)
    if isinstance(terms, dict):
        for k in out:
            v = str(terms.get(k) or "").strip()
            if v:
                out[k] = v[:12]
    if out != _TERMS:
        _TERMS = out
        _OUT_CACHE.clear()
    return dict(_TERMS)


def get_terms() -> dict:
    return dict(_TERMS)


def apply_terms(text: str) -> str:
    """中文模式：把原文里的默认角色词替换为管理员配置的称谓。"""
    if not isinstance(text, str) or not text:
        return text
    if _TERMS == _DEFAULT_TERMS:
        return text
    return _TERM_RE.sub(lambda m: _TERMS.get(_TERM_WORD_TO_KEY.get(m.group(0), ""), m.group(0)), text)


def _translate_en(s: str) -> str:
    if not s:
        return s
    v = EN.get(s)
    if v is not None:
        return v
    # 末尾全角冒号：拆开查词后补半角冒号
    if s.endswith("："):
        v = EN.get(s[:-1].rstrip())
        if v is not None:
            return v + ":"
    # 末尾省略号
    if s.endswith("…"):
        v = EN.get(s[:-1].rstrip())
        if v is not None:
            return v + "…"
    for pat, rep in _PATTERNS:
        if pat.match(s):
            try:
                return pat.sub(rep, s)
            except Exception:
                pass
    return s


def tr(text):
    """把界面中文原文转成当前语言（中文模式做称谓替换；英文模式查词典，未命中原样返回）。"""
    if not isinstance(text, str) or not text:
        return text
    if text in _OUT_CACHE:
        return text
    s = text.strip()
    if not s:
        return text
    stripped_l = text[:len(text) - len(text.lstrip())]
    stripped_r = text[len(text.rstrip()):]
    if LANG == "en":
        out = _translate_en(s)
    else:
        out = apply_terms(s)
    if out == s:
        return text
    _OUT_CACHE.add(out)
    return stripped_l + out + stripped_r


