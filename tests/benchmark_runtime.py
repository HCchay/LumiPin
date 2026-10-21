"""隔离测量轮盘准备、首帧绘制与动画绘制；不注册输入钩子或读取用户配置。"""
import json
import statistics
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtCore import Qt, QPoint
from PyQt5.QtWidgets import QApplication
from action_panel import ActionPanel
from action_registry import ActionRegistry
import ui_theme


def measure():
    app = QApplication.instance() or QApplication([])
    ui_theme._scale_cache = 1
    ui_theme.set_theme_mode("light")
    panel = ActionPanel(ActionRegistry())
    panel.setAttribute(Qt.WA_DontShowOnScreen)
    prep, first_frame, frames = [], [], []
    for i in range(65):
        start = time.perf_counter()
        panel.present("photoshop", [], [], QPoint(600, 500))
        prepared = time.perf_counter()
        app.processEvents()
        app.processEvents()
        painted = time.perf_counter()
        if i >= 5:
            prep.append((prepared-start)*1000)
            first_frame.append((painted-start)*1000)
        panel.hide()
    panel.present("photoshop", [], [], QPoint(600, 500))
    app.processEvents()
    app.processEvents()
    wheel = panel.wheel
    wheel.motion_enabled = True
    wheel.animate_open()
    wheel.open_animation.pause()
    for _ in range(10):
        for ms in range(0, wheel.OPEN_MS+1, 10):
            wheel.open_animation.setCurrentTime(ms)
            start = time.perf_counter()
            panel.grab()
            frames.append((time.perf_counter()-start)*1000)
    panel.hide()
    def stats(values):
        return {"count": len(values), "median_ms": round(statistics.median(values), 3),
                "p95_ms": round(sorted(values)[int((len(values)-1)*.95)], 3)}
    return {"warm_prepare": stats(prep), "warm_first_frame": stats(first_frame),
            "animation_render": stats(frames),
            "scope": "hidden Qt windows; excludes hardware mouse and desktop compositor latency"}


if __name__ == "__main__":
    report = json.dumps(measure(), ensure_ascii=False, indent=2)
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(report, encoding="utf-8")
    print(report)
