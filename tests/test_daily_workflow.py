"""日常流程回归：隔离配置、模拟网络、隐藏窗口，不操作用户实例。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 必须先初始化 ONNX，再加载 Qt DLL。
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from PIL import Image
from PyQt5.QtCore import Qt, QRect, QTimer
from PyQt5.QtGui import QImage, QColor
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtTest import QTest
from background_tasks import LatestTask
from task_control import TaskCancelled, check_cancelled
from config_manager import ConfigManager
from pin_window import OcrResultDialog
from pro_features import RecognitionEngine, TranslateDialog, ScreenRecorderDialog
from recording_store import DiskFrameStore
from search_hub import SearchHub
from search_service import validate_settings
import recognition_service as recognition

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def wait_until(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    if not predicate():
        raise AssertionError("后台任务未在时限内结束")
    APP.processEvents()


class DailyWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config = ConfigManager(str(self.base / "user"))
        self.image = QImage(240, 100, QImage.Format_RGB32)
        self.image.fill(QColor("white"))
        recognition._ocr_cache.clear()
        recognition._translation_cache.clear()
        self.dialogs = []

    def keep(self, dialog):
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.dialogs.append(dialog)
        return dialog

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.done(0)
            task = getattr(dialog, "task", getattr(dialog, "_export_task", None))
            if task:
                task._pool.shutdown(wait=True)
            dialog.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def test_latest_task_drops_stale_results_and_keeps_event_loop_live(self):
        task = LatestTask()
        values, beats = [], []
        gate, started = threading.Event(), threading.Event()
        timer = QTimer()
        timer.timeout.connect(lambda: beats.append(1))
        timer.start(10)
        task.succeeded.connect(values.append)
        try:
            def slow(cancel):
                started.set()
                gate.wait(2)
                return "old"
            start = time.perf_counter()
            task.start(slow)
            self.assertLess(time.perf_counter() - start, .2)
            self.assertTrue(started.wait(1))
            old = task.future
            task.start(lambda cancel: "new")
            wait_until(lambda: values == ["new"])
            QTest.qWait(50)
            self.assertGreaterEqual(len(beats), 2)
            gate.set()
            old.result(2)
            APP.processEvents()
            self.assertEqual(values, ["new"])
            task.start(lambda cancel: (time.sleep(.1), "cancelled")[1])
            task.cancel()
            task._pool.shutdown(wait=True)
            APP.processEvents()
            self.assertEqual(values, ["new"])
        finally:
            gate.set()
            timer.stop()
            task.close()

    def test_recognition_reuses_pixels_language_and_never_caches_failure(self):
        with patch.object(RecognitionEngine, "recognize_with_layout", return_value=("Player settings", [])) as engine:
            recognition.recognize_image(self.image)
            recognition.recognize_image(self.image.copy())
            self.assertEqual(engine.call_count, 1)
            recognition.recognize_image(self.image, "en-US")
            self.image.setPixelColor(0, 0, QColor("black"))
            recognition.recognize_image(self.image)
            self.assertEqual(engine.call_count, 3)
        recognition._ocr_cache.clear()
        with patch.object(RecognitionEngine, "recognize_with_layout", return_value=("", [])) as engine:
            recognition.recognize_image(self.image)
            recognition.recognize_image(self.image)
            self.assertEqual(engine.call_count, 2)

    def test_history_links_translation_and_distinguishes_edited_images(self):
        history = self.config.history_store
        path = history.save(self.image, (0, 0, 240, 100), 25)
        saved = recognition.record_recognition(history, self.image, "Player settings", path, "玩家设置")
        self.assertEqual(path, saved)
        self.assertEqual(len(history.records()), 1)
        self.assertEqual(history.search("玩家设置")[0]["image_path"], path)
        rotated = QImage(100, 240, QImage.Format_RGB32)
        rotated.fill(QColor("white"))
        other = recognition.record_recognition(history, rotated, "different shape", path)
        self.assertNotEqual(path, other)
        self.image.setPixelColor(0, 0, QColor("black"))
        edited = recognition.record_recognition(history, self.image, "Changed", path)
        self.assertNotEqual(path, edited)
        self.assertEqual(len(history.records()), 3)
        event = threading.Event()
        event.set()
        with self.assertRaises(TaskCancelled):
            recognition.record_recognition(history, self.image, "must not write", edited, cancel=event)
        self.assertFalse(history.search("must not write"))

    def test_translation_cache_invalidates_when_settings_change(self):
        with patch.object(RecognitionEngine, "translate_text", return_value="玩家设置") as engine:
            for _ in range(2):
                self.assertEqual(recognition.translate_text_cached("Player settings", "zh-CN", settings={}), "玩家设置")
            self.assertEqual(engine.call_count, 1)
            recognition.translate_text_cached("Player settings", "zh-CN", settings={"model": "other"})
            self.assertEqual(engine.call_count, 2)
        recognition._translation_cache.clear()
        with patch.object(RecognitionEngine, "translate_text", return_value="【翻译失败】网络不可用"):
            with self.assertRaises(ValueError):
                recognition.translate_text_cached("hello", "zh-CN", settings={})
        self.assertFalse(recognition._translation_cache)

    def test_history_write_failure_still_delivers_copyable_ocr_text(self):
        dialog = self.keep(OcrResultDialog("", self.image, config=self.config))
        with patch("pin_window.recognize_image", return_value=("Player settings", [])), \
                patch.object(self.config.history_store, "ensure_image", side_effect=OSError("磁盘已满")), \
                patch("recognition_service.logging.exception"):
            dialog._on_lang_changed()
            wait_until(lambda: not dialog.task.busy)
        self.assertEqual(dialog.editor.toPlainText(), "Player settings")
        self.assertTrue(dialog.copy_btn.isEnabled())
        self.assertIn("历史未保存", dialog.char_count_lbl.text())

    def test_ocr_cancel_does_not_write_history_and_retry_succeeds(self):
        dialog = self.keep(OcrResultDialog("", self.image, config=self.config))
        gate, entered = threading.Event(), threading.Event()
        def delayed(image, language, cancel):
            entered.set()
            gate.wait(2)
            check_cancelled(cancel)
            return "cancelled text", []
        with patch("pin_window.recognize_image", side_effect=delayed):
            dialog._on_lang_changed()
            self.assertTrue(entered.wait(1))
            dialog._cancel_recognition()
            gate.set()
            dialog.task.future.result(2)
            APP.processEvents()
        self.assertEqual(dialog.editor.toPlainText(), "")
        self.assertEqual(self.config.history_store.records(), [])
        with patch("pin_window.recognize_image", return_value=("Player settings", [])):
            dialog._on_lang_changed()
            wait_until(lambda: not dialog.task.busy)
        self.assertEqual(dialog.editor.toPlainText(), "Player settings")
        self.assertEqual(len(self.config.history_store.search("Player")), 1)

    def test_translation_failure_disables_stale_copy_and_cancel_closes_cleanly(self):
        dialog = self.keep(TranslateDialog(self.image, initial_text="Player settings", config=self.config))
        with patch("pro_features.translate_text_cached", return_value="玩家设置"):
            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
        self.assertTrue(dialog.copy_btn.isEnabled())
        with patch("pro_features.translate_text_cached", side_effect=ValueError("测试失败")):
            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
        self.assertFalse(dialog.copy_btn.isEnabled())
        self.assertFalse(dialog._valid_translation)

    def test_blank_formula_and_undecodable_stripes_do_not_invent_result(self):
        with patch.object(RecognitionEngine, "recognize_with_layout", return_value=("", [])):
            self.assertEqual(RecognitionEngine.recognize_latex(self.image), "")
        for x in range(0, self.image.width(), 4):
            for y in range(self.image.height()):
                self.image.setPixelColor(x, y, QColor("black"))
        self.assertEqual(RecognitionEngine.recognize_barcodes(self.image), [])

    def test_close_during_translation_discards_result_and_history_write(self):
        dialog = self.keep(TranslateDialog(self.image, initial_text="Player settings", config=self.config))
        gate, entered = threading.Event(), threading.Event()
        def delayed(*args):
            entered.set()
            gate.wait(2)
            return "不应回写的译文"
        with patch("pro_features.translate_text_cached", side_effect=delayed):
            dialog._run_translation()
            self.assertTrue(entered.wait(1))
            dialog.done(0)
            gate.set()
            dialog.task._pool.shutdown(wait=True)
            APP.processEvents()
        self.assertFalse(dialog._valid_translation)
        self.assertEqual(self.config.history_store.records(), [])

    def recorder(self):
        dialog = self.keep(ScreenRecorderDialog(QRect(20, 20, 100, 80)))
        for color in ("red", "green", "blue"):
            dialog.recorded_frames.append(Image.new("RGB", (100, 80), color))
        return dialog

    def test_export_cancel_preserves_file_and_clip_then_retry_exports_pixels(self):
        dialog = self.recorder()
        path = self.base / "clip.gif"
        path.write_bytes(b"original")
        gate, entered = threading.Event(), threading.Event()
        beats = []
        timer = QTimer()
        timer.timeout.connect(lambda: beats.append(1))
        timer.start(10)
        def delayed(frames, output, durations, cancel, progress):
            entered.set()
            gate.wait(2)
            check_cancelled(cancel)
        with patch("pro_features.export_gif_stream", side_effect=delayed):
            dialog._start_export(dialog.recorded_frames[:], str(path), durations=80)
            self.assertTrue(entered.wait(1))
            QTest.qWait(90)
            self.assertGreaterEqual(len(beats), 2)
            dialog._cancel_export()
            gate.set()
            wait_until(lambda: not dialog._export_running)
        timer.stop()
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(len(dialog.recorded_frames), 3)
        self.assertTrue(dialog.rec_btn.isEnabled())
        self.assertEqual(list(self.base.glob(".LumiPin-*")), [])
        dialog._start_export(dialog.recorded_frames[:], str(path), durations=80)
        wait_until(lambda: not dialog._export_running)
        with Image.open(path) as gif:
            self.assertEqual(gif.n_frames, 3)
            self.assertEqual(gif.convert("RGB").getpixel((0, 0)), (255, 0, 0))

    def test_close_during_export_defers_cache_release_until_worker_stops(self):
        dialog = self.recorder()
        store = dialog.recorded_frames
        gate, entered = threading.Event(), threading.Event()
        def delayed(frames, output, durations, cancel, progress):
            entered.set()
            gate.wait(2)
            self.assertEqual(frames[0].getpixel((0, 0)), (255, 0, 0))
            check_cancelled(cancel)
        path = self.base / "cancel.gif"
        with patch("pro_features.export_gif_stream", side_effect=delayed):
            dialog._start_export(store[:], str(path), durations=80)
            self.assertTrue(entered.wait(1))
            dialog.done(0)
            self.assertGreater(store.disk_bytes, 0)
            gate.set()
            dialog._export_task._pool.shutdown(wait=True)
            APP.processEvents()
        wait_until(lambda: store.disk_bytes == 0)
        self.assertTrue(store.closed)
        self.assertFalse(path.exists())

    def test_failed_export_preserves_destination_and_restores_controls(self):
        dialog = self.recorder()
        path = self.base / "clip.gif"
        path.write_bytes(b"original")
        with patch("pro_features.export_gif_stream", side_effect=OSError("测试磁盘故障")):
            dialog._start_export(dialog.recorded_frames[:], str(path), durations=80)
            wait_until(lambda: not dialog._export_running)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertIn("导出失败", dialog.clip_hint_lbl.text())
        self.assertTrue(dialog.rec_btn.isEnabled())
        self.assertEqual(list(self.base.glob(".LumiPin-*")), [])


class SaveAndIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        config = ConfigManager(str(self.base / "user"))
        config.set("Search", validate_settings({"roots": [str(self.base)]}))
        self.controller = SimpleNamespace(config=config, dock=QWidget(), active_overlay=None,
            hud_toast=SimpleNamespace(show_toast=Mock()))
        self.hub = SearchHub(self.controller, start=False, legacy=self.base / "absent")
        self.hub.window.setAttribute(Qt.WA_DontShowOnScreen)
        self.image = QImage(40, 30, QImage.Format_RGB32)
        self.image.fill(QColor("red"))

    def tearDown(self):
        self.hub.close()
        for pool in (self.hub.service._maintenance, self.hub.service._query_pool,
                     self.hub.service._ocr_pool, self.hub.window._preview_pool,
                     self.hub.window._icon_pool):
            pool.shutdown(wait=True)
        self.hub.window.deleteLater()
        self.controller.dock.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def test_save_remembers_directory_and_uses_unique_files(self):
        saved = []
        self.hub.quick_save(self.image, saved_callback=saved.append)
        self.assertIsNotNone(self.hub._pending_image)
        first = self.base / "first.png"
        with patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(first), "PNG")):
            self.hub._folder_chosen(str(self.base))
        with patch.object(self.hub, "save_image") as choose:
            self.hub.quick_save(self.image, saved_callback=saved.append)
            self.hub.quick_save(self.image, saved_callback=saved.append)
            choose.assert_not_called()
        self.assertEqual(len(set(saved)), 3)
        for path in saved:
            self.assertEqual(QImage(path).pixelColor(0, 0), QColor("red"))
        self.controller.config.set("Capture.QuickSaveDirectory", str(self.base / "offline"))
        with patch.object(self.hub, "save_image") as choose:
            self.hub.quick_save(self.image)
            choose.assert_called_once()

    def test_capture_and_pin_save_always_prompt_folder_selection(self):
        import main
        ctrl = main.LumiPinController.__new__(main.LumiPinController)
        ctrl.config = self.controller.config
        ctrl.dock = self.controller.dock
        ctrl._should_restore_dock = False
        ctrl.active_overlay = None
        ctrl.pin_windows = []
        ctrl.search = self.hub
        ctrl.hud_toast = self.controller.hud_toast
        self.controller.config.set("Capture.QuickSaveDirectory", str(self.base))
        with patch.object(self.hub, "save_image") as choose:
            ctrl._on_capture_completed(self.image, QRect(0, 0, 40, 30), [], "save")
            ctrl._on_long_shot_finished(self.image, QRect(0, 0, 1, 1).topLeft(), "save")
            pin = SimpleNamespace(closed=SimpleNamespace(connect=Mock()))
            ctrl._register_pin(pin)
            pin.save_handler(self.image, None)
            self.assertEqual(choose.call_count, 3)

    def test_non_index_settings_preserve_watcher_and_do_not_rebuild(self):
        service = self.hub.service
        service.configure(service.settings)
        service._config_future.result(5)
        live = service.live
        settings = dict(service.settings, hotkey="Alt+Space", double_ctrl=False,
                        web_search={"test": ["测试", "https://example.com/?q={q}"]})
        with patch.object(service.engine, "rebuild_index_sync") as rebuild:
            service.configure(settings)
            service._maintenance.submit(lambda: None).result(5)
            self.assertIs(service.live, live)
            rebuild.assert_not_called()
            service.configure(dict(settings, exclude_rules=["*.tmp"]))
            service._config_future.result(5)
            self.assertIsNot(service.live, live)
            rebuild.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
