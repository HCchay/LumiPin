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
from pro_features import TranslateDialog
import actions_bar

APP = QApplication.instance() or QApplication([])
# setUp 会把预热入口换成桩；先保存真实函数，供专门的测试调用。
REAL_PREWARM_OCR_WORKER = actions_bar.prewarm_ocr_worker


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
        # 预热会真的拉起 OCR 工作进程，测试中统一替换为桩。
        self.prewarm = self.enterContext(patch('capture_overlay.prewarm_ocr_worker'))
        self.button_prewarm = self.enterContext(patch('actions_bar.prewarm_ocr_worker'))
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
        self.enterContext(patch.object(TranslateDialog, 'exec_', new=show_result))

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

    def overlay(self, auto_ocr=True, connect=False, auto_translate=False, auto_reference=False, auto_ai=False):
        overlay = CaptureOverlay(self.image, QRect(0, 0, 640, 400), self.detector, self.config, auto_ocr=auto_ocr, auto_translate=auto_translate, auto_reference=auto_reference, auto_ai=auto_ai)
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

    def test_ocr_and_translate_captures_prewarm_worker_but_other_captures_do_not(self):
        self.overlay(auto_ocr=True)
        self.overlay(auto_ocr=False, auto_translate=True)
        self.assertEqual(self.prewarm.call_count, 2)
        self.overlay(auto_ocr=False)
        self.overlay(auto_ocr=False, auto_reference=True)
        self.assertEqual(self.prewarm.call_count, 2)

    def test_only_ocr_and_translate_buttons_prewarm_on_hover(self):
        from actions_bar import ToolButton
        overlay = self.overlay(auto_ocr=False)
        buttons = {b.icon_name: b for b in overlay.actions_bar.findChildren(ToolButton)}
        for name in ('long_shot', 'record', 'undo'):
            buttons[name].hovered.emit()
        self.button_prewarm.assert_not_called()
        buttons['ocr'].hovered.emit()
        buttons['translate'].hovered.emit()
        self.assertEqual(self.button_prewarm.call_count, 2)

    def test_tool_button_hover_signal_and_prewarm_never_raises(self):
        from PyQt5.QtCore import QEvent
        import actions_bar
        button = actions_bar.ToolButton('ocr', '识字')
        seen = []
        button.hovered.connect(lambda: seen.append(True))
        button.enterEvent(QEvent(QEvent.Enter))
        self.assertEqual(seen, [True])
        button.deleteLater()
        # 模块里的入口已被 setUp 换成桩，这里用导入时保存的真实函数，只替换底层 ocr_worker.prewarm。
        with patch('ocr_worker.prewarm', return_value=True) as prewarm:
            self.assertTrue(REAL_PREWARM_OCR_WORKER())
        prewarm.assert_called_once_with()
        with patch('ocr_worker.prewarm', side_effect=RuntimeError('boom')), \
                self.assertLogs('actions_bar', level='WARNING'):
            self.assertFalse(REAL_PREWARM_OCR_WORKER())

    def test_controller_syncs_ocr_idle_seconds_and_tolerates_failure(self):
        self.assertEqual(self.config.get('OCR.IdleSeconds'), 300)
        with patch('ocr_worker.configure') as configure:
            self.controller._configure_ocr_worker()
        configure.assert_called_once_with(self.config)
        with patch('ocr_worker.configure', side_effect=RuntimeError('boom')), \
                self.assertLogs('main', level='WARNING'):
            self.controller._configure_ocr_worker()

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
            self.assertEqual(dialog._lumipin_source_rect, overlay.selection_rect)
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

    def test_capture_translation_submits_and_automatically_shows_translation(self):
        with patch('pro_features.recognize_image', return_value=('Player settings', [])), \
                patch('pro_features.translate_text_cached', return_value='玩家设置'):
            overlay = self.overlay(auto_ocr=False, connect=True, auto_translate=True)
            self.drag(overlay)
            self.assertFalse(overlay.isVisible())
            self.assertFalse(overlay.actions_bar.isVisible())
            wait_until(lambda: self.dialogs and self.dialogs[0].dst_edit.toPlainText() == '玩家设置')
            self.assertEqual(len(self.config.history_store.records()), 1)
            self.assertEqual(self.dialogs[0]._lumipin_source_rect, overlay.selection_rect)
            overlay._on_action_triggered('translate')
            self.assertEqual(len(self.dialogs), 1)

    def test_capture_translation_command_and_keyboard_cancel(self):
        with patch.object(self.controller, 'start_capture_with_delay') as start:
            self.controller.execute_command('capture-translate')
        start.assert_called_once_with(delay_ms=120, auto_translate=True)
        overlay = self.overlay(auto_ocr=False, auto_translate=True)
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        with patch.object(overlay, '_local_monitor_rect_at', return_value=QRect(0, 0, 640, 400)):
            QTest.keyClick(overlay, Qt.Key_A, Qt.ControlModifier)
        self.assertFalse(overlay.actions_bar.isVisible())
        QTest.keyClick(overlay, Qt.Key_Return)
        self.assertEqual(results[0][3], 'translate')
        cancelled = self.overlay(auto_ocr=False, auto_translate=True)
        cancelled.captureCompleted.connect(lambda *args: results.append(args))
        QTest.keyClick(cancelled, Qt.Key_Escape)
        self.assertEqual(len(results), 1)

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

    def test_toolbar_result_windows_receive_global_capture_region(self):
        overlay = self.overlay(auto_ocr=False)
        overlay.screen_geo.moveTopLeft(QPoint(-640, 100))
        self.drag(overlay)
        expected = overlay.selection_rect.translated(overlay.screen_geo.topLeft())
        for action, name in (("translate", "TranslateDialog"), ("table", "TableRecognizeDialog"),
                             ("latex", "LatexFormulaDialog"), ("barcode", "BarcodeDialog"),
                             ("save_preview", "SavePreviewDialog")):
            dialog = SimpleNamespace(exec_=Mock(return_value=0))
            with patch('capture_overlay.' + name, return_value=dialog):
                overlay._on_action_triggered(action)
            self.assertEqual(dialog._lumipin_source_rect, expected)
            dialog.exec_.assert_called_once()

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
            self.controller.start_capture_with_delay(auto_ocr=False, auto_translate=True)
        for callback in queued:
            callback()
        self.assertEqual([c.kwargs['auto_ocr'] for c in self.controller._do_start_capture.call_args_list], [True, False])
        self.assertEqual([c.kwargs['auto_translate'] for c in self.controller._do_start_capture.call_args_list], [False, True])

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
        def create(image, geometry, detector, config, auto_ocr=False, auto_translate=False, auto_reference=False, auto_ai=False):
            self.assertFalse(auto_reference)
            self.assertFalse(auto_ai)
            return self.overlay(auto_ocr=auto_ocr, auto_translate=auto_translate)
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=create):
            self.controller._do_start_capture(restore_dock=False, auto_ocr=True)
        self.assertTrue(self.controller.active_overlay.auto_ocr)

    def test_reference_capture_cancel_restores_board_without_destroying_overlay(self):
        self.controller.active_overlay = None
        self.controller.pin_windows = []
        self.controller.reference_board = None
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        self.controller.show_reference_board = Mock()
        def create(image, geometry, detector, config, **kwargs):
            return self.overlay(**kwargs)
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=create):
            self.controller._do_start_capture(restore_dock=False, auto_reference=True)
        overlay = self.controller.active_overlay
        self.assertTrue(overlay.isVisible())
        QTest.keyClick(overlay, Qt.Key_Escape)
        wait_until(lambda: self.controller.show_reference_board.called)
        self.assertFalse(overlay.isVisible())
        self.controller.show_reference_board.assert_called_once()


if __name__ == '__main__':
    unittest.main(verbosity=2)
