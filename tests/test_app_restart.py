"""验证重启与普通退出共享任务保护，不触发真实进程或关闭用户窗口。"""
import os
import unittest
from unittest.mock import Mock, patch

from main import LumiPinController, _parse_cli_command
from PIL import Image
from PyQt5.QtCore import QRect, Qt
from PyQt5.QtWidgets import QApplication
from pro_features import ScreenRecorderDialog


class RestartTests(unittest.TestCase):
    def controller(self, allowed=True):
        controller = Mock()
        controller.reference_board = None
        controller._quit_pending = False
        controller._capture_in_progress.return_value = False
        controller.pin_windows = []
        controller.search.defer_quit_for_saves.return_value = False
        controller.actions.prepare_quit.return_value = allowed
        controller._restart_command = None
        return controller

    def recorder(self):
        self.app = QApplication.instance() or QApplication([])
        with patch.dict(os.environ, {"LUMIPIN_RAW_RECORDING": "1"}):
            recorder = ScreenRecorderDialog(QRect(0, 0, 160, 90))
        recorder.setAttribute(Qt.WA_DontShowOnScreen)
        recorder.region_overlay.setAttribute(Qt.WA_DontShowOnScreen)

        def clean():
            if not recorder._record_closing:
                recorder.done(0)
            recorder._preview_decoder.wait(5)

        self.addCleanup(clean)
        return recorder

    @patch('main.startup_manager.launch_arguments')
    def test_quit_and_restart_keep_recording_and_unexported_clips_open(self, launch):
        recorder = self.recorder()
        recorder.is_recording = True
        controller = self.controller()
        LumiPinController.quit_app(controller, restart=True)
        launch.assert_not_called()
        controller.app.quit.assert_not_called()
        self.assertIn("录屏", controller.hud_toast.show_toast.call_args.args[0])
        self.assertTrue(recorder.is_recording)

        recorder.is_recording = False
        recorder.recorded_frames.append(Image.new("RGB", (160, 90), "red"))
        recorder._finish_recording_ui()
        LumiPinController.quit_app(controller)
        controller.app.quit.assert_not_called()
        self.assertFalse(recorder.recorded_frames.closed)
        self.assertIn("未导出", controller.hud_toast.show_toast.call_args.args[1])

    def test_exit_rechecks_a_clip_that_started_exporting_during_board_save(self):
        recorder = self.recorder()
        controller = self.controller()
        controller.reference_board = Mock()
        LumiPinController.quit_app(controller)
        self.assertTrue(controller._quit_pending)
        recorder._export_running = True
        controller.reference_board.flush_session.call_args.args[0]()
        self.assertFalse(controller._quit_pending)
        controller.app.quit.assert_not_called()
        controller.actions.close.assert_not_called()
        self.assertIn("正在导出", controller.hud_toast.show_toast.call_args.args[1])

    def test_exported_clip_allows_quit_and_releases_its_workspace(self):
        recorder = self.recorder()
        recorder.recorded_frames.append(Image.new("RGB", (160, 90), "red"))
        recorder._finish_recording_ui()
        recorder._exported_clips.update({"已导出.gif": recorder.trim_slider.trim_range()})
        controller = self.controller()
        LumiPinController.quit_app(controller)
        controller.app.quit.assert_called_once()
        self.assertTrue(recorder._record_closing)
        self.assertTrue(recorder._preview_decoder.wait(5))
        self.assertTrue(recorder.recorded_frames.closed)

    @patch('main.startup_manager.launch_arguments')
    def test_restart_protects_a_capture_or_pin_edit_before_saving_the_board(self, launch):
        controller = self.controller()
        controller.reference_board = Mock()
        controller._capture_in_progress.return_value = True
        LumiPinController.quit_app(controller, restart=True)
        self.assertIn('截图', controller.hud_toast.show_toast.call_args.args[1])
        controller._capture_in_progress.return_value = False
        controller.pin_windows = [Mock(is_editing_mark=True)]
        LumiPinController.quit_app(controller, restart=True)
        self.assertIn('贴图', controller.hud_toast.show_toast.call_args.args[1])
        controller.reference_board.flush_session.assert_not_called()
        controller.close_all_pins.assert_not_called()
        controller.app.quit.assert_not_called()
        launch.assert_not_called()

    @patch('main.startup_manager.launch_arguments')
    def test_restart_rechecks_capture_started_while_board_was_saving(self, launch):
        controller = self.controller()
        controller.reference_board = Mock()
        LumiPinController.quit_app(controller, restart=True)
        self.assertTrue(controller._quit_pending)
        controller._capture_in_progress.return_value = True
        controller.reference_board.flush_session.call_args.args[0]()
        self.assertFalse(controller._quit_pending)
        launch.assert_not_called()
        controller.app.quit.assert_not_called()
        controller._capture_in_progress.return_value = False
        LumiPinController.quit_app(controller, restart=True)
        controller.reference_board.flush_session.call_args.args[0]()
        controller.app.quit.assert_called_once()

    @patch('main.startup_manager.launch_arguments')
    def test_busy_task_blocks_restart_before_launch_or_cleanup(self, launch):
        controller = self.controller(False)
        LumiPinController.quit_app(controller, restart=True)
        launch.assert_not_called()
        controller.actions.close.assert_not_called()
        controller.app.quit.assert_not_called()
        self.assertIsNone(controller._restart_command)

    @patch('main.startup_manager.launch_arguments', side_effect=OSError('missing runtime'))
    def test_missing_runtime_keeps_existing_instance(self, launch):
        controller = self.controller()
        LumiPinController.quit_app(controller, restart=True)
        controller.hud_toast.show_toast.assert_called_once()
        controller.app.quit.assert_not_called()
        self.assertIsNone(controller._restart_command)

    @patch('main.startup_manager.launch_arguments', return_value=['pythonw.exe', 'main.py', '--autostart'])
    def test_restart_prepares_fresh_command_and_releases_resources(self, launch):
        controller = self.controller()
        LumiPinController.quit_app(controller, restart=True)
        self.assertEqual(controller._restart_command, launch.return_value)
        controller._ipc_retry_timer.stop.assert_called_once()
        controller.ipc_server.close.assert_called_once()
        controller.shortcut_mgr.unregister_all.assert_called_once()
        controller.actions.close.assert_called_once()
        controller.app.quit.assert_called_once()

    @patch('main.startup_manager.launch_arguments')
    def test_normal_quit_does_not_restart(self, launch):
        controller = self.controller()
        LumiPinController.quit_app(controller)
        launch.assert_not_called()
        self.assertIsNone(controller._restart_command)
        controller.app.quit.assert_called_once()

    @patch('main.startup_manager.launch_arguments', return_value=['pythonw.exe', 'main.py', '--autostart'])
    def test_restart_resumes_after_confirmed_image_saves(self, launch):
        controller = self.controller()
        controller.search.defer_quit_for_saves.side_effect = (True, False)
        controller.quit_app.side_effect = lambda **options: LumiPinController.quit_app(controller, **options)
        controller.quit_app(restart=True)
        self.assertTrue(controller._quit_pending)
        controller.app.quit.assert_not_called()
        controller.search.close.assert_not_called()
        controller.search.defer_quit_for_saves.call_args.args[0]()
        self.assertFalse(controller._quit_pending)
        self.assertEqual(controller._restart_command, launch.return_value)
        controller.app.quit.assert_called_once()

    def test_restart_cli_routes_to_same_guarded_exit(self):
        self.assertEqual(_parse_cli_command(['main.py', '--restart']), 'restart')
        controller = self.controller()
        LumiPinController.execute_command(controller, 'restart')
        controller.quit_app.assert_called_once_with(restart=True)


if __name__ == '__main__':
    unittest.main()
