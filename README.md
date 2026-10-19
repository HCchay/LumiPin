# LumiPin (流光贴) · 100% 纯矢量多屏截屏、贴图与视觉识别工作台

**LumiPin（流光贴）** 是一款面向 Windows 平台的高清多显示器截屏、置顶贴图、长截图、屏幕录制与智能视觉识别工具。界面采用 **100% 纯矢量 Apple HUD 架构**（`QPainterPath` + 2x 超采样距离场阴影缓存 + `paint_vector_icon` 纯矢量图标直绘），支持跟随 Windows 系统深色 / 浅色（Dark / Light）主题实时无缝切换。

---

## ✨ 核心特性

- **全虚拟桌面跨屏截屏**：基于 Win32 GDI `BitBlt` 实现多显示器虚拟桌面 1:1 物理像素捕获，支持选区跨屏拖拽、拉伸与微调。
- **智能窗口与控件吸附 (`UiRegionDetector`)**：结合 Win32 与 DWM 边界探测，毫秒级自动识别顶层窗口与子控件区域。
- **丰富的实时矢量标注工具栏 (`ActionsBar` & `PixColorPalette`)**：
  - 几何图形（矩形 / 椭圆，支持描边与填充切换）
  - 折线箭头 / 直线箭头、荧光高亮、画笔、马克笔、递增序号标签
  - 局部放大镜、文字标注、全区域平铺防伪水印
  - 特效处理：像素化马赛克、高斯模糊、智能 AI 背景擦除
  - 完整的多步撤销（Undo）与重做（Redo）栈
- **置顶悬浮贴图 (`PinWindow`)**：
  - 支持将截屏、剪贴板图像、多行文本或 `#HEX` 色值一键贴在屏幕最顶层
  - 滚轮无级缩放、`Ctrl + 滚轮` 调整透明度、双击缩略图折叠、贴图上二次矢量标注、外框显隐（`B`）、水平镜像（`H`）与鼠标穿透模式（`Ctrl+Shift+M`）
- **专业扩展套件 (`pro_features.py`)**：
  - **纵向滚动长截图 (`LongShotDialog`)**：自动滚动与特征点智能拼接
  - **屏幕录制工作台 (`ScreenRecorderController`)**：支持 MP4 / GIF 高清区域录制、帧率选择、点击水波纹与实时鼠标轨迹提示
  - **离线 OCR 文字提取 (`OcrResultDialog`)**、**智能图文翻译 (`ImageTranslationDialog`)**、**表格识别导出 (`TableExtractDialog`)**、**数学公式识别 (`FormulaExtractDialog`)** 与 **二维码/条形码识别 (`BarcodeResultDialog`)**
- **100% 纯矢量黑白双主题架构**：
  - 所有悬浮栏、二级调色板、右键菜单（`MacVectorMenu`）、灵动胶囊通知（`HudToastWidget`）与无边框 HUD 子窗口均采用纯矢量几何路径与抗锯齿文本实时绘制，在高分屏下清晰锐利，拒绝位图缩放发糊。

---

## ⌨️ 默认全局快捷键

| 快捷键 | 功能说明 |
| :--- | :--- |
| `F1` / `Ctrl + 1` | 启动跨屏区域截屏与标注 |
| `F2` / `Ctrl + 2` | 将剪贴板内容（图片 / 文本 / 色号）贴到屏幕 |
| `Ctrl + Shift + T` | 恢复最近一次历史截图贴图 |
| `Ctrl + Shift + M` | 清除所有贴图窗口的鼠标穿透状态 |

---

## 🚀 快速开始

### 1. 安装依赖

推荐使用 Python 3.10 ~ 3.12 环境：

```bash
pip install -r requirements.txt
```

### 2. 启动程序

双击运行 `启动LumiPin(流光贴).bat`，或在终端执行：

```bash
python main.py
```

### 3. 命令行参数支持（可配合 Quicker / AHK 联动）

基于本地回环单实例 IPC 通道（`127.0.0.1:47892`），重复调用会毫秒级唤醒已驻留进程：

```bash
python main.py --capture      # 触发截屏
python main.py --pin          # 触发剪贴板贴图
python main.py --ocr          # 框选截图并直接提取文字 (OCR)
python main.py --longshot     # 启动滚动长截图
python main.py --record       # 打开屏幕录制工作台
python main.py --settings     # 打开首选项设置中心
python main.py --quit         # 优雅退出后台常驻实例
python main.py --selftest     # 运行全模块双主题渲染与排版自检
```

---

## 📂 目录结构

- `main.py`：主入口、单实例 IPC 服务、桌面悬浮工作台（`FloatingLauncherDock`）、灵动胶囊通知（`HudToastWidget`）与设置中心（`ConfigurationWindow`）
- `capture_overlay.py`：全虚拟桌面截屏遮罩、选区交互与 RGB/HEX 放大镜取色器
- `actions_bar.py`：主工具栏、二级调色板与 100% 纯矢量图标渲染引擎（`paint_vector_icon`）
- `annotation_canvas.py`：矢量标注图元渲染、马赛克/高斯模糊/水印合成与撤销重做栈
- `pin_window.py`：置顶贴图窗口、悬停胶囊与贴图二次标注
- `pro_features.py`：无边框 Apple HUD 子窗口套件（OCR、翻译、表格、公式、条码、长截图、屏幕录制）
- `vision_engine.py`：本地 OCR 引擎与长截图特征拼接算法
- `win_utils.py`：Win32 / DWM 窗口边界探测、多显示器 DPI 感知与系统全局热键管理
- `ui_theme.py`：深浅双主题（Dark / Light）配色令牌与自适应样式表
- `brand_icon.py`：LumiPin 纯矢量品牌徽章绘制
- `config_manager.py`：配置持久化与历史截图记录管理
