"""日常流程回归：隔离配置、模拟网络、隐藏窗口，不操作用户实例。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 必须先初始化 ONNX，再加载 Qt DLL。
import os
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

    def test_ocr_retry_with_no_text_keeps_the_previously_edited_result(self):
        dialog = self.keep(OcrResultDialog('', self.image, config=self.config))
        blocks = [{"text": "Initial OCR", "rect": QRect(5, 5, 100, 24)}]
        with patch('pin_window.recognize_image', side_effect=[('Initial OCR', blocks), ('', [])]):
            dialog._on_lang_changed()
            wait_until(lambda: not dialog.task.busy)
            dialog.editor.setPlainText('手动校正后的结果')
            dialog.lang_combo.setCurrentIndex(1)
            wait_until(lambda: not dialog.task.busy)

        self.assertEqual(dialog.editor.toPlainText(), '手动校正后的结果')
        self.assertTrue(dialog.copy_btn.isEnabled())
        self.assertIn('未识别到文字', dialog.char_count_lbl.text())
        self.assertEqual(dialog._recognized_source, ('Initial OCR', blocks))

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

    def test_edited_translation_source_requires_new_result_before_copying(self):
        dialog = self.keep(TranslateDialog(QImage(), initial_text="Player settings", config=self.config))
        with patch("pro_features.translate_text_cached", side_effect=["玩家设置", "初始设置"]) as translate:
            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
            self.assertTrue(dialog.copy_btn.isEnabled())
            dialog.src_edit.setPlainText("Default settings")
            self.assertFalse(dialog.copy_btn.isEnabled())
            with patch.object(QApplication, "clipboard") as clipboard:
                dialog._copy_and_close()
                clipboard.return_value.setText.assert_not_called()
            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
        self.assertEqual([call.args[0] for call in translate.call_args_list], ["Player settings", "Default settings"])
        self.assertEqual(dialog.dst_edit.toPlainText(), "初始设置")
        self.assertTrue(dialog.copy_btn.isEnabled())

    def test_clearing_source_does_not_translate_stale_ocr_after_switching_modes(self):
        blocks = [{"text": "Previous OCR", "rect": QRect(5, 5, 100, 24)}]
        dialog = self.keep(TranslateDialog(self.image, initial_text='Previous OCR', config=self.config,
                                           recognized_source=('Previous OCR', blocks)))
        with patch('pro_features.translate_text_cached', return_value='译文') as translate, \
                patch.object(RecognitionEngine, 'render_image_to_image_translation',
                             return_value=(self.image, '图片译文')):
            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
            dialog.src_edit.clear()
            dialog.lang_combo.setCurrentIndex(dialog.lang_combo.findData('fr'))
            wait_until(lambda: not dialog.task.busy)
            translate.assert_called_once()
            self.assertEqual(dialog.src_edit.toPlainText(), '')
            self.assertFalse(dialog.copy_btn.isEnabled())

            dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData('img2img'))
            wait_until(lambda: not dialog.task.busy)
            dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData('img2text'))
            wait_until(lambda: not dialog.task.busy)
            self.assertEqual(translate.call_count, 2)
            self.assertEqual(dialog.src_edit.toPlainText(), '')

            dialog.src_edit.setPlainText('New text')
            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
        self.assertEqual(translate.call_args.args[0], 'New text')
        self.assertTrue(dialog.copy_btn.isEnabled())

    def test_image_translation_keeps_the_text_draft_and_uses_the_recognized_source(self):
        dialog = self.keep(TranslateDialog(self.image, initial_text="Original draft", config=self.config))
        blocks = [{"text": "Visible button", "rect": QRect(5, 5, 120, 24)}]
        with patch("pro_features.recognize_image", return_value=("Visible button", blocks)) as ocr, \
                patch("pro_features.translate_text_cached", side_effect=["可见按钮", "我的文字译文"]) as translate, \
                patch.object(RecognitionEngine, "render_image_to_image_translation",
                             return_value=(self.image, "Visible button → 可见按钮")):
            dialog.src_edit.setPlainText("Edited text draft")
            dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("img2img"))
            wait_until(lambda: not dialog.task.busy)
            self.assertTrue(dialog.dst_edit.isReadOnly())
            self.assertEqual(dialog.src_edit.toPlainText(), "Edited text draft")
            self.assertIn("可见按钮", dialog.dst_edit.toPlainText())
            self.assertTrue(self.config.history_store.search("Visible button"))
            self.assertFalse(self.config.history_store.search("Edited text draft"))
            dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("img2text"))
            wait_until(lambda: not dialog.task.busy)
        ocr.assert_called_once()
        self.assertEqual([call.args[0] for call in translate.call_args_list], ["Visible button", "Edited text draft"])
        self.assertEqual(translate.call_args_list[0].args[1], "zh-CN")
        self.assertEqual(dialog.dst_edit.toPlainText(), "我的文字译文")

    def test_cancel_and_change_language_discards_old_translation_and_history(self):
        dialog = self.keep(TranslateDialog(self.image, initial_text="Player settings", config=self.config))
        entered, release = threading.Event(), threading.Event()

        def delayed(text, target, cancel, settings):
            if target == "auto":
                entered.set()
                release.wait(3)
                return "旧译文"
            return "Nouvelle traduction"

        with patch("pro_features.translate_text_cached", side_effect=delayed):
            try:
                dialog._run_translation()
                self.assertTrue(entered.wait(1))
                previous = dialog.task.future
                self.assertTrue(dialog.dst_edit.isReadOnly())
                dialog._cancel_translation()
                self.assertEqual(dialog.dst_edit.placeholderText(), "翻译已取消")
                dialog.lang_combo.setCurrentIndex(dialog.lang_combo.findData("fr"))
                wait_until(lambda: dialog.dst_edit.toPlainText() == "Nouvelle traduction")
            finally:
                release.set()
            previous.result(2)
            APP.processEvents()
        self.assertEqual(dialog.dst_edit.toPlainText(), "Nouvelle traduction")
        self.assertTrue(self.config.history_store.search("Nouvelle traduction"))
        self.assertFalse(self.config.history_store.search("旧译文"))

    def test_screenshot_translation_keeps_recognized_text_when_engine_fails(self):
        dialog = self.keep(TranslateDialog(self.image, config=self.config))
        entered, release = threading.Event(), threading.Event()
        def fail_translation(*args):
            entered.set()
            release.wait(3)
            raise ValueError("翻译网络不可用")

        with patch("pro_features.recognize_image", return_value=("Visible button", [])) as ocr:
            with patch("pro_features.translate_text_cached", side_effect=fail_translation):
                try:
                    dialog._run_translation()
                    self.assertTrue(entered.wait(1))
                    APP.processEvents()
                    self.assertEqual(dialog.src_edit.toPlainText(), "Visible button")
                    self.assertTrue(dialog.task.busy)
                finally:
                    release.set()
                wait_until(lambda: not dialog.task.busy)
            self.assertEqual(dialog.src_edit.toPlainText(), "Visible button")
            self.assertTrue(dialog.source_toggle.isChecked())
            self.assertFalse(dialog.copy_btn.isEnabled())
            with patch.object(QApplication, "clipboard") as clipboard:
                dialog.copy_source_btn.click()
                clipboard.return_value.setText.assert_called_once_with("Visible button")
            with patch("pro_features.translate_text_cached", return_value="可见按钮"):
                dialog._run_translation()
                wait_until(lambda: not dialog.task.busy)
        ocr.assert_called_once()
        self.assertEqual(dialog.dst_edit.toPlainText(), "可见按钮")

    def test_cancel_discards_a_queued_ocr_preview_from_the_cancelled_request(self):
        dialog = self.keep(TranslateDialog(self.image, config=self.config))
        entered, release = threading.Event(), threading.Event()
        def old_translation(*args):
            entered.set()
            release.wait(3)
            return "旧识字的译文"

        with patch("pro_features.recognize_image", return_value=("Old OCR", [])), \
                patch("pro_features.translate_text_cached", side_effect=old_translation):
            try:
                dialog._run_translation()
                self.assertTrue(entered.wait(1))
                pending = dialog.task.future
                # GUI 尚未处理排队中的 OCR 信号，此时取消。
                dialog._cancel_translation()
            finally:
                release.set()
            pending.result(2)
            APP.processEvents()
        self.assertEqual(dialog.src_edit.toPlainText(), "")
        self.assertEqual(dialog.dst_edit.toPlainText(), "")
        self.assertTrue(dialog.copy_source_btn.isHidden())
        self.assertFalse(self.config.history_store.records())

    def test_image_translation_can_copy_ocr_after_failure_and_retry_a_failed_pin(self):
        pin = Mock(side_effect=[OSError("test pin failed"), None])
        dialog = self.keep(TranslateDialog(self.image, initial_text="Text draft", config=self.config, on_pin_image=pin))
        blocks = [{"text": "Visible button", "rect": QRect(5, 5, 120, 24)}]
        with patch("pro_features.recognize_image", return_value=("Visible button", blocks)) as ocr, \
                patch("pro_features.translate_text_cached", side_effect=[ValueError("翻译不可用"), "可见按钮"]), \
                patch.object(RecognitionEngine, "render_image_to_image_translation",
                             return_value=(self.image, "Visible button → 可见按钮")):
            dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("img2img"))
            wait_until(lambda: not dialog.task.busy)
            self.assertTrue(dialog.pin_img_btn.isHidden())
            with patch.object(QApplication, "clipboard") as clipboard:
                dialog.copy_source_btn.click()
                clipboard.return_value.setText.assert_called_once_with("Visible button")
            self.assertEqual(dialog.src_edit.toPlainText(), "Text draft")

            dialog._run_translation()
            wait_until(lambda: not dialog.task.busy)
            self.assertTrue(dialog.copy_source_btn.isHidden())
            dialog.pin_img_btn.click()
            self.assertEqual(pin.call_count, 1)
            self.assertIn("可重试", dialog.status_lbl.text())
            self.assertTrue(dialog.copy_btn.isEnabled())
            dialog.pin_img_btn.click()
        self.assertEqual(pin.call_count, 2)
        self.assertEqual(ocr.call_count, 1)

    def test_empty_ocr_result_does_not_copy_or_open_translation(self):
        dialog = self.keep(OcrResultDialog("", self.image, config=self.config))
        self.assertFalse(dialog.copy_btn.isEnabled())
        self.assertFalse(dialog.trans_btn.isEnabled())
        with patch.object(QApplication, "clipboard") as clipboard, patch("pin_window.TranslateDialog") as translate:
            dialog._copy_all()
            dialog._open_translate()
            clipboard.return_value.setText.assert_not_called()
            translate.assert_not_called()
        dialog.editor.setPlainText("可继续翻译的文字")
        self.assertTrue(dialog.copy_btn.isEnabled())
        self.assertTrue(dialog.trans_btn.isEnabled())

    def test_ocr_text_without_image_opens_pure_text_translation(self):
        dialog = self.keep(OcrResultDialog("Visible button", config=self.config))
        with patch("pin_window.TranslateDialog") as translate:
            dialog._open_translate()
            self.assertTrue(translate.call_args.args[0].isNull())
            self.assertEqual(translate.call_args.kwargs["initial_text"], "Visible button")
        translated = self.keep(TranslateDialog(QImage(), initial_text="Visible button", config=self.config))
        self.assertEqual(translated.mode_combo.findData("img2img"), -1)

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
        self.assertIn("导出失败：测试磁盘故障", dialog.clip_hint_lbl.text())
        self.assertIn("录制片段仍保留", dialog.clip_hint_lbl.toolTip())
        self.assertTrue(dialog.rec_btn.isEnabled())
        self.assertEqual(list(self.base.glob(".LumiPin-*")), [])

    def test_cancel_after_output_commit_reports_saved_file(self):
        dialog = self.recorder()
        path = self.base / "clip.gif"
        committed, finish = threading.Event(), threading.Event()
        replace = os.replace

        def hold_after_replace(source, target):
            replace(source, target)
            if Path(target) != path:
                return
            committed.set()
            if not finish.wait(3):
                raise RuntimeError("等待导出收尾超时")

        with patch("pro_features.os.replace", side_effect=hold_after_replace):
            try:
                dialog._start_export(dialog.recorded_frames[:], str(path), durations=80)
                self.assertTrue(committed.wait(2))
                dialog._cancel_export()
            finally:
                finish.set()
                wait_until(lambda: not dialog._export_running)
        self.assertTrue(path.is_file())
        self.assertIn("已导出", dialog.clip_hint_lbl.text())
        self.assertEqual(dialog.clip_hint_lbl.toolTip(), str(path))

    def test_recording_output_can_be_located_and_sets_next_save_directory(self):
        dialog = self.recorder()
        folder = self.base / "视频 输出"
        folder.mkdir()
        path = folder / "首个片段.gif"
        self.assertTrue(dialog.reveal_export_btn.isHidden())
        dialog._start_export(dialog.recorded_frames[:], str(path), durations=80)
        wait_until(lambda: not dialog._export_running)
        self.assertFalse(dialog.reveal_export_btn.isHidden())
        with patch("search_core.interop.ShellInterop.open_folder_and_select_item", return_value=True) as reveal:
            dialog.reveal_export_btn.click()
        reveal.assert_called_once_with(str(path))
        with patch("pro_features.QFileDialog.getSaveFileName", return_value=("", "")) as save:
            dialog._ask_export_path("导出 MP4", "mp4", "MP4 (*.mp4)")
        self.assertEqual(Path(save.call_args.args[2]).parent, folder)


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
        self.hub._image_saves.task._pool.shutdown(wait=True)
        for pool in (self.hub.service._maintenance, self.hub.service._query_pool,
                     self.hub.service._ocr_pool, self.hub.window._preview_pool,
                     self.hub.window._icon_pool):
            pool.shutdown(wait=True)
        self.hub.window.deleteLater()
        self.controller.dock.deleteLater()
        APP.processEvents()
        self.controller.config.history_store.close()
        self.tmp.cleanup()

    def test_save_remembers_directory_and_uses_unique_files(self):
        saved = []
        self.hub.quick_save(self.image, saved_callback=saved.append)
        self.assertIsNotNone(self.hub._pending_save)
        first = self.base / "first.png"
        with patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(first), "PNG")):
            self.hub._folder_chosen(str(self.base))
        wait_until(lambda: len(saved) == 1)
        with patch.object(self.hub, "save_image") as choose:
            self.hub.quick_save(self.image, saved_callback=saved.append)
            self.hub.quick_save(self.image, saved_callback=saved.append)
            choose.assert_not_called()
        wait_until(lambda: len(saved) == 3)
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
            choose.call_args_list[0].args[2]("截图.png")
            choose.call_args_list[1].args[2]("长截图.png")
        ctrl.config.history_store.close()
        self.assertEqual({record["saved_path"] for record in ctrl.config.list_history_records()},
                         {"截图.png", "长截图.png"})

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
