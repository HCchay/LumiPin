"""可选 Windows 实窗回归：短暂显示自己的背景和轮盘，采样合成后的首帧。

运行 python tests/probe_action_wheel_surface.py。只采样测试窗口内的一个像素，
不截取桌面、不发送按键、不注册鼠标钩子、不修改用户配置。运行期间请勿遮挡测试窗口。
"""
import ctypes
from ctypes import wintypes
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 先加载应用依赖，避免 Qt 与其他 Windows DLL 冲突。
from PyQt5.QtCore import Qt, QPoint
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtTest import QTest
from action_hub import ActionHub
from action_context import WindowContext
import ui_theme


def probe(background_path=None):
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    ui_theme._scale_cache = 1
    ui_theme.set_theme_mode("light")
    ui_theme.apply_app_theme(app)
    user, gdi, dwm = (ctypes.WinDLL(name) for name in ("user32", "gdi32", "dwmapi"))
    user.GetDC.argtypes, user.GetDC.restype = [wintypes.HWND], wintypes.HDC
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi.GetPixel.restype = wintypes.DWORD
    background = QWidget(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
    background.setStyleSheet("background:#202020")
    center = app.primaryScreen().availableGeometry().center()
    background.setGeometry(center.x()-340, center.y()-340, 680, 680)
    controller = SimpleNamespace(config={}, active_overlay=None,
                                 hud_toast=SimpleNamespace(show_toast=lambda *a, **kw: None),
                                 execute_command=lambda command: None, open_settings=lambda **kw: None)
    hub = ActionHub(controller, start=False)
    panel = hub.panel
    if background_path:
        panel.wheel.set_background(background_path)
    rows = []

    def sample():
        if dwm.DwmFlush() != 0:
            raise RuntimeError("Windows 合成器不可用，不能确认实窗首帧")
        point = panel.wheel.mapToGlobal(panel.wheel.geometry_values()[0].toPoint()) + QPoint(25, 20)
        dc = user.GetDC(None)
        try:
            color = gdi.GetPixel(dc, point.x(), point.y())
            if color == 0xFFFFFFFF:
                raise RuntimeError("无法读取测试窗口像素")
            return [color & 255, (color >> 8) & 255, (color >> 16) & 255]
        finally:
            user.ReleaseDC(None, dc)

    original_show, original_opacity = panel.show, panel.setWindowOpacity

    def traced_show():
        original_show()
        # 故意扩大 show 到 Qt 首次绘制的间隔，让缓存旧帧的回归必定可观测。
        time.sleep(.035)
        rows[-1]["before_paint"] = sample()

    def traced_opacity(value):
        original_opacity(value)
        if value == 1:
            time.sleep(.035)
            rows[-1]["first_frame"] = sample()

    panel.show, panel.setWindowOpacity = traced_show, traced_opacity
    try:
        background.show()
        background.raise_()
        QTest.qWait(150)
        for cycle in range(8):
            motion = cycle < 6
            rows.append({"cycle": cycle+1, "motion": motion, "reanchor": panel.isVisible()})
            panel.wheel.motion_enabled = motion
            point = center + (QPoint(40, -40) if cycle % 2 else QPoint())
            started = time.monotonic()
            hub._mouse_open(WindowContext(), (point.x(), point.y()))
            QTest.qWait(320)
            # 冷启动字体/图片提交可占用一次事件循环；完成帧需等真实首帧及动画结束，
            # 首帧采样仍在 show/opacity 边界进行，不放宽旧位图闪现的断言。
            deadline = started + 2
            while (panel._presenting or "first_frame" not in rows[-1] or
                   panel.wheel.open_animation.state() != panel.wheel.open_animation.Stopped) and time.monotonic() < deadline:
                QTest.qWait(20)
            assert not panel._presenting and "first_frame" in rows[-1], "原生首帧未提交"
            assert panel.wheel.open_animation.state() == panel.wheel.open_animation.Stopped, "动画未结束"
            QTest.qWait(20)  # 提交动画最后一帧的 update。
            rows[-1]["settled_after_ms"] = round((time.monotonic()-started)*1000)
            rows[-1]["settled"] = sample()
            pixel = panel.wheel.mapTo(panel, panel.wheel.geometry_values()[0].toPoint()) + QPoint(25, 20)
            color = panel.grab().toImage().pixelColor(pixel)
            # 半透明轮盘需合成到测试底色后，与 Windows 屏幕像素比较。
            alpha = color.alphaF()
            rows[-1]["expected"] = [round(c*alpha + 32*(1-alpha)) for c in (color.red(), color.green(), color.blue())]
            if cycle % 2:
                panel.hide()
            QTest.qWait(30 if cycle % 2 else 150)
        print(json.dumps(rows))
        for row in rows:
            assert all(abs(c-32) <= 2 for c in row["before_paint"]), row
            if row["motion"]:
                assert all(32+(expected-32)*.05 <= actual <= 32+(expected-32)*.42
                           for actual, expected in zip(row["first_frame"], row["expected"])), row
            else:
                assert all(abs(a-b) <= 3 for a, b in zip(row["first_frame"], row["expected"])), row
            assert all(abs(a-b) <= 3 for a, b in zip(row["settled"], row["expected"])), row
        print("PASS: 8 native compositor cycles, one-press reanchor, short reopen and reduced motion")
    finally:
        hub.close()
        background.close()
        app.processEvents()


if __name__ == "__main__":
    probe(sys.argv[1] if len(sys.argv) > 1 else None)
