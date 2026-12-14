"""开机启动项后台登记：控制器回调、跨线程转发与设置页保存（模拟注册表与通知，不修改当前用户设置）。"""
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

import main  # noqa: E402
from config_manager import ConfigManager  # noqa: E402


def _controller(*, busy=False, notify=False, quitting=False):
    controller = Mock()
    controller.autostart_applier.busy = busy
    controller._autostart_notify_success = notify
    controller._quitting = quitting
    return controller


class ControllerResultTests(unittest.TestCase):
    def failed(self, controller, enabled, error):
        with self.assertLogs("main", "WARNING"):
            main.LumiPinController._on_autostart_applied(controller, enabled, error)

    @patch("main.startup_manager.is_enabled", return_value=False)
    def test_blocked_enable_turns_setting_off_and_explains(self, is_enabled):
        controller = _controller()
        self.failed(controller, True, PermissionError(13, "拒绝访问。"))
        controller.config.set.assert_called_once_with("System.AutoStart", False, auto_save=True)
        controller.hud_toast.show_toast.assert_called_once()
        title, hint = controller.hud_toast.show_toast.call_args.args[:2]
        self.assertEqual(title, "开机自动启动未生效")
        self.assertIn("安全软件", hint)
        self.assertIn("首选项", hint)

    @patch("main.startup_manager.is_enabled", return_value=False)
    def test_other_enable_error_still_turns_setting_off(self, is_enabled):
        controller = _controller()
        self.failed(controller, True, OSError("未找到 pythonw.exe"))
        controller.config.set.assert_called_once_with("System.AutoStart", False, auto_save=True)
        hint = controller.hud_toast.show_toast.call_args.args[1]
        self.assertNotIn("安全软件", hint)

    @patch("main.startup_manager.is_enabled", return_value=True)
    def test_failed_disable_keeps_actual_state(self, is_enabled):
        controller = _controller(notify=True)
        self.failed(controller, False, PermissionError(13, "拒绝访问。"))
        controller.config.set.assert_called_once_with("System.AutoStart", True, auto_save=True)
        self.assertEqual(controller.hud_toast.show_toast.call_args.args[0], "关闭开机自动启动未生效")
        self.assertFalse(controller._autostart_notify_success)

    @patch("main.startup_manager.is_enabled", side_effect=OSError("未找到 pythonw.exe"))
    def test_unreadable_state_counts_as_off(self, is_enabled):
        controller = _controller()
        self.failed(controller, True, OSError("未找到 pythonw.exe"))
        controller.config.set.assert_called_once_with("System.AutoStart", False, auto_save=True)

    def test_success_at_startup_is_silent(self):
        controller = _controller()
        main.LumiPinController._on_autostart_applied(controller, True, None)
        controller.hud_toast.show_toast.assert_not_called()
        controller.config.set.assert_not_called()

    def test_success_from_settings_is_confirmed_once(self):
        controller = _controller(notify=True)
        main.LumiPinController._on_autostart_applied(controller, False, None)
        self.assertEqual(controller.hud_toast.show_toast.call_args.args[0], "已关闭开机自动启动")
        self.assertFalse(controller._autostart_notify_success)
        controller.config.set.assert_not_called()

    def test_result_while_new_request_pending_is_ignored(self):
        controller = _controller(busy=True, notify=True)
        main.LumiPinController._on_autostart_applied(controller, True, PermissionError(13, "拒绝访问。"))
        controller.config.set.assert_not_called()
        controller.hud_toast.show_toast.assert_not_called()
        self.assertTrue(controller._autostart_notify_success)

    @patch("main.startup_manager.is_enabled", return_value=False)
    def test_quitting_skips_toast_but_records_actual_state(self, is_enabled):
        controller = _controller(quitting=True)
        self.failed(controller, True, PermissionError(13, "拒绝访问。"))
        controller.config.set.assert_called_once_with("System.AutoStart", False, auto_save=True)
        controller.hud_toast.show_toast.assert_not_called()


class ControllerRequestTests(unittest.TestCase):
    def test_startup_request_is_submitted_without_waiting(self):
        controller = _controller()
        controller.autostart_applier.submit.return_value = True
        main.LumiPinController.request_autostart(controller, True)
        controller.autostart_applier.submit.assert_called_once_with(True)
        self.assertFalse(controller._autostart_notify_success)
        controller._on_autostart_applied.assert_not_called()

    def test_startup_request_already_in_state_is_silent(self):
        controller = _controller()
        controller.autostart_applier.submit.return_value = False
        main.LumiPinController.request_autostart(controller, True)
        controller._on_autostart_applied.assert_not_called()

    def test_settings_request_marks_success_notice(self):
        controller = _controller()
        controller.autostart_applier.submit.return_value = True
        main.LumiPinController.request_autostart(controller, False, from_settings=True)
        self.assertTrue(controller._autostart_notify_success)
        controller._on_autostart_applied.assert_not_called()

    def test_settings_request_already_in_state_reports_immediately(self):
        controller = _controller()
        controller.autostart_applier.submit.return_value = False
        main.LumiPinController.request_autostart(controller, True, from_settings=True)
        controller._on_autostart_applied.assert_called_once_with(True, None)


class BridgeTests(unittest.TestCase):
    def test_result_from_worker_thread_is_delivered_on_main_thread(self):
        seen = []
        bridge = main._AutoStartBridge(
            lambda enabled, error: seen.append((enabled, error, threading.current_thread() is threading.main_thread())))
        error = PermissionError(13, "拒绝访问。")
        worker = threading.Thread(target=bridge.finished.emit, args=(True, error))
        worker.start()
        worker.join(5)
        self.assertEqual(seen, [])  # 排队到界面线程，不在后台线程里直接执行
        deadline = time.monotonic() + 5
        while not seen and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(seen), 1)
        enabled, delivered, on_main = seen[0]
        self.assertTrue(enabled)
        self.assertIs(delivered, error)
        self.assertTrue(on_main)


class SettingsSaveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.config = ConfigManager(self.folder)
        # 界面线程不应再直接写注册表。
        self.enterContext(patch("main.startup_manager.set_enabled", side_effect=AssertionError("界面线程写了注册表")))
        self.enterContext(patch("main.startup_manager.is_enabled", return_value=False))

    def dialog(self, apply_autostart):
        dialog = main.ConfigurationWindow(self.config, None, apply_autostart=apply_autostart)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_toggle_goes_to_background_and_other_settings_still_save(self):
        apply = Mock()
        dialog = self.dialog(apply)
        dialog.chk_autostart.setChecked(True)
        dialog.ed_watermark.setText("测试水印")
        with patch("PyQt5.QtWidgets.QMessageBox.warning") as warning:
            dialog._save_all()
        warning.assert_not_called()
        apply.assert_called_once_with(True)
        self.assertEqual(dialog.result(), dialog.Accepted)
        stored = ConfigManager(self.folder)
        self.assertTrue(stored.get("System.AutoStart"))
        self.assertEqual(stored.get("Mark.Watermark.Text"), "测试水印")

    def test_untouched_toggle_keeps_pending_startup_request(self):
        # 启动时的登记还在后台进行：开关显示实际状态（关闭），用户没动它就不应覆盖配置。
        self.config.set("System.AutoStart", True)
        apply = Mock()
        dialog = self.dialog(apply)
        dialog.ed_watermark.setText("只改水印")
        dialog._save_all()
        apply.assert_not_called()
        stored = ConfigManager(self.folder)
        self.assertTrue(stored.get("System.AutoStart"))
        self.assertEqual(stored.get("Mark.Watermark.Text"), "只改水印")

    def test_settings_write_failure_preserves_form_for_retry(self):
        self.config.set("System.AutoStart", False)
        original = self.config.config_path.read_bytes()
        apply = Mock()
        saved = Mock()
        dialog = self.dialog(apply)
        dialog.on_saved_callback = saved
        dialog.chk_autostart.setChecked(True)
        dialog.ed_watermark.setText("重试后生效")
        dialog.ed_cap1.setText("F8")
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.show()
        APP.processEvents()
        save_button = next(button for button in dialog.findChildren(main.RecorderVectorButton)
                           if button.text() == "完成并保存")

        with patch("config_manager.os.replace", side_effect=PermissionError("test disk failure")), \
                patch("PyQt5.QtWidgets.QMessageBox.warning") as warning:
            QTest.mouseClick(save_button, Qt.LeftButton)

        warning.assert_called_once()
        apply.assert_not_called()
        saved.assert_not_called()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(self.config.config_path.read_bytes(), original)
        self.assertFalse(self.config.get("System.AutoStart"))
        self.assertEqual(self.config.get("Hotkeys.Capture"), "F1")
        self.assertTrue(dialog.chk_autostart.isChecked())
        self.assertEqual(dialog.ed_watermark.text(), "重试后生效")

        QTest.mouseClick(save_button, Qt.LeftButton)

        saved.assert_called_once()
        apply.assert_called_once_with(True)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.result(), dialog.Accepted)
        stored = ConfigManager(self.folder)
        self.assertEqual(stored.get("Mark.Watermark.Text"), "重试后生效")
        self.assertEqual(stored.get("Hotkeys.Capture"), "F8")
        self.assertTrue(stored.get("System.AutoStart"))

    def test_sync_startup_change_is_reverted_when_config_write_fails(self):
        self.config.set("System.AutoStart", False)
        dialog = self.dialog(None)
        dialog.chk_autostart.setChecked(True)
        with patch("main.startup_manager.set_enabled") as set_enabled, \
                patch("config_manager.os.replace", side_effect=PermissionError("test disk failure")), \
                patch("PyQt5.QtWidgets.QMessageBox.warning") as warning:
            dialog._save_all()

        self.assertEqual(set_enabled.call_args_list, [call(True), call(False)])
        warning.assert_called_once()
        self.assertFalse(self.config.get("System.AutoStart"))


if __name__ == "__main__":
    unittest.main()
