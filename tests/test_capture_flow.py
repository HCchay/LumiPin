"""截图识字真实 Qt 交互链；隔离历史和 OCR 工作，不抓取用户屏幕。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import main  # 先加载 ONNX，再加载 Qt DLL。
from PyQt5.QtCore import Qt, QRect, QPoint
from PyQt5.QtGui import QImage, QColor
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtTest import QTest
from capture_overlay import CaptureOverlay
from config_manager import ConfigManager
from pin_window import OcrResultDialog

APP = QApplication.instance() or QApplication([])


def wait_until(predicate):
    deadline = time.monotonic() + 4
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate(), '异步结果超时'


class CaptureFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.image = QImage(640, 400, QImage.Format_RGB32)
        self.image.fill(QColor('white'))
        self.windows = []
        self.dialogs = []
        self.detector = SimpleNamespace(get_region_at=lambda *a, **k: (QRect(20, 20, 200, 100), '测试窗口'))
        self.enterContext(patch('capture_overlay.set_window_virtual_geometry'))
        self.controller = main.LumiPinController.__new__(main.LumiPinController)
        self.controller.config = self.config
        self.controller.dock = QWidget()
        self.controller._should_restore_dock = False
        self.controller.search = SimpleNamespace(hide_for_capture=Mock())
        self.controller.hud_toast = SimpleNamespace(show_toast=Mock())
        def show_result(dialog):
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            self.dialogs.append(dialog)
            dialog.show()
            return 0
        self.enterContext(patch.object(OcrResultDialog, 'exec_', new=show_result))

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.reject()
            dialog.task._pool.shutdown(wait=True)
            dialog.deleteLater()
        for overlay in self.windows:
            overlay.close()
            overlay.deleteLater()
        self.controller.dock.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def overlay(self, auto_ocr=True, connect=False):
        overlay = CaptureOverlay(self.image, QRect(0, 0, 640, 400), self.detector, self.config, auto_ocr=auto_ocr)
        overlay.setAttribute(Qt.WA_DontShowOnScreen)
        self.windows.append(overlay)
        if connect:
            overlay.captureCompleted.connect(self.controller._on_capture_completed)
        overlay.show()
        return overlay

    def drag(self, overlay, start=QPoint(30, 40), end=QPoint(220, 140)):
        QTest.mousePress(overlay, Qt.LeftButton, pos=start)
        QTest.mouseMove(overlay, end)
        QTest.mouseRelease(overlay, Qt.LeftButton, pos=end)

    def test_release_opens_result_and_starts_ocr_without_toolbar_or_confirmation(self):
        gate = threading.Event()
        def recognize(*args):
            gate.wait(2)
            return '自动识字结果', []
        with patch('pin_window.recognize_image', side_effect=recognize) as recognize_mock:
            overlay = self.overlay(connect=True)
            self.drag(overlay)
            self.assertFalse(overlay.isVisible())
            self.assertFalse(overlay.actions_bar.isVisible())
            self.assertEqual(len(self.dialogs), 1)
            dialog = self.dialogs[0]
            wait_until(lambda: dialog.task.busy)
            self.assertTrue(dialog.isVisible())
            self.assertIn('正在本机识别', dialog.char_count_lbl.text())
            self.assertFalse(dialog.copy_btn.isEnabled())
            gate.set()
            wait_until(lambda: dialog.editor.toPlainText() == '自动识字结果')
            self.assertEqual(recognize_mock.call_count, 1)
            self.assertTrue(dialog.copy_btn.isEnabled())
            records = self.config.history_store.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]['ocr_text'], '自动识字结果')
            overlay._on_action_triggered('ocr')
            self.assertEqual(len(self.dialogs), 1)

    def test_window_click_submits_once_with_global_rect(self):
        overlay = self.overlay()
        overlay.screen_geo.moveTopLeft(QPoint(-640, 100))
        overlay.hover_rect = QRect(20, 20, 200, 100)
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        QTest.mouseClick(overlay, Qt.LeftButton, pos=QPoint(50, 50))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][1], QRect(-620, 120, 200, 100))
        self.assertEqual(results[0][3], 'ocr')
        self.assertEqual(results[0][0].size(), QRect(0, 0, 200, 100).size())

    def test_tiny_selection_and_escape_do_not_submit(self):
        overlay = self.overlay()
        overlay.hover_rect = None
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        self.drag(overlay, QPoint(30, 30), QPoint(32, 32))
        self.assertTrue(overlay.isVisible())
        self.assertEqual(overlay.state, overlay.STATE_HOVER)
        QTest.keyClick(overlay, Qt.Key_Escape)
        self.assertFalse(overlay.isVisible())
        self.assertEqual(results, [])

    def test_regular_capture_still_allows_annotation_then_ocr(self):
        overlay = self.overlay(auto_ocr=False, connect=True)
        self.drag(overlay)
        self.assertTrue(overlay.isVisible())
        self.assertTrue(overlay.actions_bar.isVisible())
        self.assertEqual(self.dialogs, [])
        with patch('pin_window.recognize_image', return_value=('工具栏识字', [])):
            overlay._on_action_triggered('ocr')
            self.assertFalse(overlay.isVisible())
            wait_until(lambda: self.dialogs[0].editor.toPlainText() == '工具栏识字')

    def test_cancel_does_not_change_next_normal_capture(self):
        overlay = self.overlay()
        QTest.keyClick(overlay, Qt.Key_Escape)
        normal = self.overlay(auto_ocr=False)
        results = []
        normal.captureCompleted.connect(lambda *args: results.append(args))
        self.drag(normal)
        self.assertEqual(results, [])
        self.assertTrue(normal.actions_bar.isVisible())
        normal._on_action_triggered('copy')
        self.assertEqual(results[0][3], 'copy')

    def test_delayed_requests_keep_their_own_capture_purpose(self):
        queued = []
        self.controller._do_start_capture = Mock()
        with patch('main.QTimer.singleShot', side_effect=lambda delay, callback: queued.append(callback)):
            self.controller.start_capture_with_delay(auto_ocr=True)
            self.controller.start_capture_with_delay(auto_ocr=False)
        for callback in queued:
            callback()
        self.assertEqual([c.kwargs['auto_ocr'] for c in self.controller._do_start_capture.call_args_list], [True, False])

    def test_failed_ocr_stays_in_result_and_retry_needs_no_new_capture(self):
        with patch('pin_window.recognize_image', side_effect=RuntimeError('测试失败')):
            overlay = self.overlay(connect=True)
            self.drag(overlay)
            wait_until(lambda: self.dialogs and '识别失败' in self.dialogs[0].char_count_lbl.text())
        dialog = self.dialogs[0]
        self.assertTrue(dialog.isVisible())
        self.assertFalse(overlay.isVisible())
        with patch('pin_window.recognize_image', return_value=('重试结果', [])):
            QTest.mouseClick(dialog.retry_btn, Qt.LeftButton)
            wait_until(lambda: dialog.editor.toPlainText() == '重试结果')

    def test_keyboard_fullscreen_selection_uses_enter_for_ocr(self):
        overlay = self.overlay()
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        with patch.object(overlay, '_local_monitor_rect_at', return_value=QRect(0, 0, 320, 400)):
            QTest.keyClick(overlay, Qt.Key_A, Qt.ControlModifier)
            self.assertEqual(overlay.selection_rect.width(), 320)
            QTest.keyClick(overlay, Qt.Key_A, Qt.ControlModifier)
            self.assertEqual(overlay.selection_rect.width(), 640)
        self.assertFalse(overlay.actions_bar.isVisible())
        QTest.keyClick(overlay, Qt.Key_Return)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][3], 'ocr')

    def test_controller_passes_ocr_purpose_into_capture_overlay(self):
        self.controller.active_overlay = None
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        def create(image, geometry, detector, config, auto_ocr=False):
            return self.overlay(auto_ocr=auto_ocr)
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=create):
            self.controller._do_start_capture(restore_dock=False, auto_ocr=True)
        self.assertTrue(self.controller.active_overlay.auto_ocr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
