"""用实际 Qt 控件导出轮盘动效演示，不操作桌面鼠标或用户配置。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 在 Qt 前加载应用依赖，避免 Windows DLL 冲突。
from PIL import Image
from PyQt5.QtCore import Qt, QPoint
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication
from action_panel import ActionPanel
from action_registry import ActionRegistry
import ui_theme


def render(destination):
    app = QApplication.instance() or QApplication([])
    ui_theme._scale_cache = 1
    ui_theme.set_theme_mode("light")
    ui_theme.apply_app_theme(app)
    panel = ActionPanel(ActionRegistry())
    panel.setAttribute(Qt.WA_DontShowOnScreen)
    panel.present("photoshop", [], ["capture"], QPoint(700, 700), mouse=True)
    app.processEvents()
    wheel = panel.wheel
    wheel.motion_enabled = True
    frames, durations = [], []

    def capture(duration=20):
        image = panel.grab().toImage().convertToFormat(QImage.Format_RGBA8888)
        data = image.bits()
        data.setsize(image.byteCount())
        rgba = Image.frombytes("RGBA", (image.width(), image.height()), bytes(data))
        frame = Image.new("RGB", rgba.size, "#f5f6f8")
        frame.paste(rgba, mask=rgba.getchannel("A"))
        palette = frame.quantize(colors=255)
        palette.paste(255, mask=rgba.getchannel("A").point(lambda alpha: 255 if alpha == 0 else 0))
        palette.info["transparency"] = 255
        frames.append(palette)
        durations.append(duration)

    def animation(anim):
        anim.pause()
        times = sorted(set(range(0, anim.duration()+1, 20)) | {anim.duration()})
        for ms in times:
            anim.setCurrentTime(ms)
            capture()
        anim.stop()

    wheel.animate_open()
    animation(wheel.open_animation)
    settled_frame = len(frames)
    capture(500)
    for index in (0, 2, 5):
        wheel.select_index(index)
        animation(wheel.hover_animation)
        capture(450)
    wheel.select_index(9)
    animation(wheel.hover_animation)
    capture(700)
    wheel.select_index(11)
    animation(wheel.hover_animation)
    capture(700)
    destination.parent.mkdir(parents=True, exist_ok=True)
    frames[settled_frame].save(destination.with_suffix(".png"), transparency=255)
    frames[0].save(destination, save_all=True, append_images=frames[1:],
                   duration=durations, loop=0, transparency=255, disposal=2, optimize=False)
    panel.close()
    print(f"Rendered {len(frames)} frames to {destination.name}")


if __name__ == "__main__":
    render(Path(sys.argv[1]) if len(sys.argv) > 1 else
           Path(__file__).resolve().parents[1] / "docs" / "assets" / "action-wheel.gif")
