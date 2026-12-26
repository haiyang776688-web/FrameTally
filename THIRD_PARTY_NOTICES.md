# 第三方组件与许可说明（THIRD_PARTY_NOTICES）

本项目以 **GNU Affero General Public License v3.0（AGPL-3.0）** 发布，详见 `LICENSE`。
运行与打包时还会用到以下第三方组件，它们分别遵循各自的许可协议；本项目不修改、不重新授权这些组件。

| 组件 | 用途 | 许可 | 说明 |
| --- | --- | --- | --- |
| Python | 运行时 | PSF License | https://www.python.org/ |
| PySide6 / Qt | 桌面界面 | LGPL-3.0 / GPL-3.0（以 PySide6 实际许可为准） | 本项目未修改 Qt / PySide6 源码；如需分发，请遵守 LGPL 动态链接与可替换要求 |
| FFmpeg | 读取视频时长、抽帧、缩略图 | 取决于所用构建（LGPL-2.1+ 或 GPL） | 本仓库不包含 FFmpeg 二进制，请自行按所用构建的许可获取与分发 |
| openpyxl | 导出 Excel 统计表 | MIT | https://openpyxl.readthedocs.io/ |
| NumPy | 数值计算（检测/抽帧） | BSD-3-Clause | https://numpy.org/ |
| OpenCV | 视频解码与图像读写（检测/抽帧） | Apache-2.0 | https://opencv.org/ |
| zxing-cpp | 二维码/条码识别（内容检测，可选） | Apache-2.0 | https://github.com/zxing-cpp/zxing-cpp |
| RapidOCR / onnxruntime | 文字识别（内容检测，可选） | Apache-2.0 / MIT | 仅在开启内容检测且本机安装后使用 |
| pywin32 | Windows 快捷方式、托盘/热键等系统集成 | PSF License | 仅 Windows 使用 |
| PyInstaller | 打包为单目录可执行程序（构建期） | GPL-2.0 with exception | 仅构建时使用，不影响源码许可 |

## 说明

- 上表仅列出主要直接依赖，完整依赖树以 `pip` / 打包环境中的实际版本为准。
- 可选依赖（NumPy / OpenCV / zxing-cpp / RapidOCR / onnxruntime）只在管理员开启「内容检测」时才会被调用；本项目默认关闭内容检测。
- 各组件版权归其各自作者所有，使用前请阅读对应项目的许可原文。
