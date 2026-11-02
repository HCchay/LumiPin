"""验证重启与普通退出共享任务保护，不触发真实进程或关闭用户窗口。"""
import unittest
from unittest.mock import Mock, patch

from main import LumiPinController, _parse_cli_command


class RestartTests(unittest.TestCase):
    def controller(self, allowed=True):
        controller = Mock()
        controller.reference_board = None
        controller._reference_quit_pending = False
        controller.actions.prepare_quit.return_value = allowed
        controller._restart_command = None
        return controller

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

    def test_restart_cli_routes_to_same_guarded_exit(self):
        self.assertEqual(_parse_cli_command(['main.py', '--restart']), 'restart')
        controller = self.controller()
        LumiPinController.execute_command(controller, 'restart')
        controller.quit_app.assert_called_once_with(restart=True)


if __name__ == '__main__':
    unittest.main()
