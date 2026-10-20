"""本机离线 OCR 计时与界面样张；翻译样张使用固定测试译文，不发起网络请求。"""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import json
import statistics
import tempfile
import time
from unittest.mock import patch
from PyQt5.QtCore import Qt, QTimer, QPoint, QRect
from PyQt5.QtGui import QImage, QPainter, QColor, QFont
from PyQt5.QtWidgets import QApplication, QPushButton
from PyQt5.QtTest import QTest
from background_tasks import LatestTask
from config_manager import ConfigManager
from pin_window import OcrResultDialog
from pro_features import TranslateDialog
import recognition_service as recognition
import ui_theme

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)
output = Path(os.environ.get("LUMIPIN_TEST_ARTIFACTS", str(Path(tempfile.gettempdir()) / "LumiPin-speed-checks")))
output.mkdir(parents=True, exist_ok=True)
image = QImage(900, 220, QImage.Format_RGB32)
image.fill(QColor("white"))
painter = QPainter(image)
painter.setPen(QColor("#202020"))
painter.setFont(QFont("Microsoft YaHei", 24))
painter.drawText(30, 70, "LumiPin Player settings 42")
painter.drawText(30, 145, "截图历史搜索测试")
painter.end()
image.save(str(output / "ocr-sample.png"))
recognition._ocr_cache.clear()
task = LatestTask()
beats, results, errors = [], [], []
timer = QTimer()
timer.timeout.connect(lambda: beats.append(time.perf_counter()))
timer.start(10)
task.succeeded.connect(results.append)
task.failed.connect(errors.append)
start = time.perf_counter()
task.start(lambda cancel: recognition.recognize_image(image, cancel=cancel))
dispatch_ms = (time.perf_counter() - start) * 1000
deadline = time.monotonic() + 90
while task.busy and time.monotonic() < deadline:
    QTest.qWait(10)
cold_seconds = time.perf_counter() - start
timer.stop()
task.close()
task._pool.shutdown(wait=True)
if errors or not results:
    raise RuntimeError(errors or "本机 OCR 超时")
text, blocks = results[0]
assert "LumiPin" in text and "42" in text, repr(text)
repeats = []
for _ in range(20):
    start = time.perf_counter()
    assert recognition.recognize_image(image) == (text, blocks)
    repeats.append((time.perf_counter() - start) * 1000)
report = {
    "sample_size": [image.width(), image.height()],
    "ocr_text": text, "first_ocr_seconds": cold_seconds,
    "background_dispatch_ms": dispatch_ms, "ui_timer_ticks_during_ocr": len(beats),
    "ui_max_tick_gap_ms": max((b-a)*1000 for a, b in zip(beats, beats[1:])) if len(beats)>1 else None,
    "cache_repeat_count": len(repeats),
    "cache_repeat_median_ms": statistics.median(repeats),
    "cache_repeat_max_ms": max(repeats),
    "translation": "rendered with fixed test text; no network request",
}

with tempfile.TemporaryDirectory() as folder:
    config = ConfigManager(folder)
    for scale in (1, 1.5, 2):
        ui_theme._scale_cache = scale
        for mode in ("light", "dark"):
            ui_theme.set_theme_mode(mode)
            ui_theme.apply_app_theme(APP)
            ocr = OcrResultDialog(text, image, config=config)
            ocr.setAttribute(Qt.WA_DontShowOnScreen)
            ocr.show()
            with patch("pro_features.translate_text_cached", return_value="LumiPin 玩家设置 42\n截图历史搜索测试"):
                translation = TranslateDialog(image, initial_text=text, config=config)
                translation.setAttribute(Qt.WA_DontShowOnScreen)
                translation.show()
                QTest.qWait(300)
                translation.task.future.result(5)
                APP.processEvents()
                for name, dialog in (("ocr", ocr), ("translation", translation)):
                    for button in dialog.findChildren(QPushButton):
                        if button.isVisible():
                            bounds = QRect(button.mapTo(dialog, QPoint()), button.size())
                            assert dialog.rect().contains(bounds), (name, scale, button.text(), bounds)
                    dialog.grab().save(str(output / f"{name}-{mode}-{scale:g}.png"))
                    dialog.done(0)
                    dialog.task._pool.shutdown(wait=True)
                    dialog.deleteLater()
                APP.processEvents()
(output / "daily-performance.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(report, ensure_ascii=False, indent=2))
