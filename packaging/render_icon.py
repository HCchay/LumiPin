# -*- coding: utf-8 -*-
"""把 LumiPin 品牌图形渲染成多尺寸 .ico，供 PyInstaller 写入 LumiPin.exe。

由 build_package.py 用打包虚拟环境里的 Python 调用（需要 PyQt5 与 Pillow）：

    python packaging/render_icon.py <输出 .ico 路径>

小尺寸（16~32px）沿用托盘图标的整数像素对齐画法，其余尺寸用矢量画法，与程序内图标保持一致。
"""
import importlib.util
import io
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _point_qt_to_plugins() -> None:
    """显式告诉 Qt 插件目录（与 PyInstaller 运行时钩子的做法相同）。

    PyQt5 内嵌的 qt.conf 会把路径中的中文写成“?”；没有这一步时，Qt 找不到平台插件，
    会弹出看不见的错误框并一直等待。QT_PLUGIN_PATH 按 Unicode 读取，不受影响。
    """
    spec = importlib.util.find_spec("PyQt5")
    for location in (spec.submodule_search_locations or []) if spec else []:
        plugins = Path(location) / "Qt5" / "plugins"
        if (plugins / "platforms").is_dir():
            os.environ.setdefault("QT_PLUGIN_PATH", str(plugins))
            return


_point_qt_to_plugins()

from PIL import Image  # noqa: E402
from PyQt5.QtCore import QBuffer, QByteArray, QIODevice  # noqa: E402
from PyQt5.QtGui import QGuiApplication  # noqa: E402

import brand_icon  # noqa: E402

# Windows 资源管理器、任务栏和“属性”对话框常用的尺寸；256 作为基准图。
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def render(size: int) -> Image.Image:
    """按程序内相同的规则选择画法，返回 RGBA 图像。"""
    if size in brand_icon._SMALL_PIXEL_GRID:
        pixmap = brand_icon._render_small_pixel_crisp(size)
    else:
        pixmap = brand_icon._render_large_vector(size)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.WriteOnly)
    if not pixmap.save(buffer, "PNG"):
        raise RuntimeError(f"图标渲染失败：{size}px")
    buffer.close()
    image = Image.open(io.BytesIO(bytes(data))).convert("RGBA")
    if image.size != (size, size):
        raise RuntimeError(f"图标尺寸不符：期望 {size}px，实际 {image.size}")
    return image


def main(argv) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    target = Path(argv[1]).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    images = {size: render(size) for size in ICON_SIZES}
    base = images[max(ICON_SIZES)]
    others = [images[size] for size in ICON_SIZES if size != max(ICON_SIZES)]
    base.save(target, format="ICO", sizes=[(size, size) for size in ICON_SIZES], append_images=others)
    del app
    with Image.open(target) as check:
        written = sorted(check.info.get("sizes", set()))
    missing = sorted(set((size, size) for size in ICON_SIZES) - set(written))
    if missing:
        raise RuntimeError(f"图标缺少尺寸：{missing}")
    print(f"已生成图标：{target}（{len(written)} 种尺寸）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
