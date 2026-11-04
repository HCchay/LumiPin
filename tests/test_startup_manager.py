"""启动项回归：测试使用模拟注册表，不修改当前用户设置。"""
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

import startup_manager as startup
from config_manager import ConfigManager


class RegistryFixture:
    """用字典模拟 HKCU Run 项。"""

    def setUp(self):
        self.values = {"OtherApp": ("keep", startup.winreg.REG_SZ)}
        self.registry = MagicMock()
        self.registry.REG_SZ = startup.winreg.REG_SZ
        self.registry.QueryValueEx.side_effect = self.query
        self.registry.SetValueEx.side_effect = lambda key, name, reserved, kind, value: self.values.update({name: (value, kind)})
        self.registry.DeleteValue.side_effect = self.delete
        self.patch_registry = patch.object(startup, "winreg", self.registry)
        self.patch_registry.start()
        self.addCleanup(self.patch_registry.stop)

    def query(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def delete(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


class StartupTests(RegistryFixture, unittest.TestCase):
    def test_source_uses_pythonw_and_absolute_script_without_action_args(self):
        with tempfile.TemporaryDirectory(prefix="启动 测试 ") as folder:
            exe = Path(folder) / "python.exe"
            gui = Path(folder) / "pythonw.exe"
            gui.touch()
            with patch.object(startup.sys, "executable", str(exe)), patch.object(startup.sys, "frozen", False, create=True), patch.object(startup.sys, "argv", ["main.py", "--capture"]):
                self.assertEqual(startup.startup_command(), subprocess.list2cmdline(
                    [str(gui.resolve()), str(Path(startup.__file__).with_name("main.py").resolve()), "--autostart"]))

    def test_packaged_uses_executable_only(self):
        with patch.object(startup.sys, "frozen", True, create=True):
            self.assertEqual(startup.startup_command(), subprocess.list2cmdline(
                [str(Path(startup.sys.executable).resolve()), "--autostart"]))

    def test_missing_pythonw_does_not_register_console_python(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(startup.sys, "executable", str(Path(folder) / "python.exe")), patch.object(startup.sys, "frozen", False, create=True):
            with self.assertRaises(OSError):
                startup.set_enabled(True)
        self.registry.SetValueEx.assert_not_called()

    @patch.object(startup, "startup_command", return_value='"LumiPin.exe" --autostart')
    def test_enable_is_idempotent_and_updates_old_path(self, command):
        self.values["LumiPin"] = ("old-path", self.registry.REG_SZ)
        startup.set_enabled(True)
        startup.set_enabled(True)
        self.assertTrue(startup.is_enabled())
        self.registry.SetValueEx.assert_called_once()

    def test_disable_only_deletes_own_value_and_allows_missing(self):
        self.values["LumiPin"] = ("old", self.registry.REG_SZ)
        startup.set_enabled(False)
        startup.set_enabled(False)
        self.assertEqual(self.values, {"OtherApp": ("keep", self.registry.REG_SZ)})
        # 第二次已经没有启动项，不再以写权限打开注册表。
        self.registry.DeleteValue.assert_called_once()

    @patch.object(startup, "startup_command", return_value="LumiPin.exe --autostart")
    def test_access_denied_is_reported(self, command):
        self.registry.CreateKeyEx.side_effect = PermissionError("denied")
        with self.assertRaises(PermissionError):
            startup.set_enabled(True)
        self.assertFalse(startup.is_enabled())

    @patch.object(startup, "startup_command", return_value="LumiPin.exe --autostart")
    def test_readback_mismatch_raises_verify_error(self, command):
        # 安全软件拦截后仍返回成功时，写入被丢弃，读回不一致。
        self.registry.SetValueEx.side_effect = None
        with self.assertRaises(startup.StartupVerifyError):
            startup.set_enabled(True)
        self.assertNotIn("LumiPin", self.values)

    def test_blocked_errors_point_to_security_software(self):
        # winreg 的“拒绝访问”带 winerror=5，构造时会映射为 PermissionError。
        denied = OSError(None, "拒绝访问。", None, 5)
        for exc in (PermissionError("denied"), denied, startup.StartupVerifyError("读回不一致")):
            with self.subTest(exc=repr(exc)):
                self.assertTrue(startup.is_blocked_by_security_software(exc))
                message = startup.describe_error(exc)
                self.assertIn("安全软件", message)
                self.assertIn("信任区", message)

    def test_other_errors_keep_original_message(self):
        exc = OSError("未找到 pythonw.exe，无法在后台启动 LumiPin。")
        self.assertFalse(startup.is_blocked_by_security_software(exc))
        self.assertEqual(startup.describe_error(exc), "无法更新开机启动项：未找到 pythonw.exe，无法在后台启动 LumiPin。")

    @patch.object(startup, "set_enabled")
    def test_old_config_defaults_on_and_explicit_off_survives_reload(self, set_enabled):
        with tempfile.TemporaryDirectory() as folder:
            config_dir = Path(folder) / "Config"
            config_dir.mkdir()
            (config_dir / "LumiPinConfig.json").write_text(json.dumps({"System": {"ShowFloatingDock": False}}), encoding="utf-8")
            config = ConfigManager(folder)
            startup.sync_startup(config)
            set_enabled.assert_called_with(True)
            config.set("System.AutoStart", False)
            startup.sync_startup(ConfigManager(folder))
            set_enabled.assert_called_with(False)
            self.assertFalse(config.get("System.ShowFloatingDock"))


@patch.object(startup, "startup_command", return_value='"LumiPin.exe" --autostart')
class ApplierTests(RegistryFixture, unittest.TestCase):
    """后台登记器：线程启动函数换成记录器，由测试决定何时执行，验证合并与回调次数。"""

    def make(self):
        done, jobs = [], []
        applier = startup.StartupApplier(lambda enabled, error: done.append((enabled, error)),
                                         start_thread=jobs.append)
        return applier, done, jobs

    def test_needs_change_only_reads(self, command):
        self.assertTrue(startup.needs_change(True))
        self.assertFalse(startup.needs_change(False))
        self.values["LumiPin"] = ("old-path", self.registry.REG_SZ)
        self.assertTrue(startup.needs_change(True))
        self.assertTrue(startup.needs_change(False))
        self.values["LumiPin"] = (command.return_value, self.registry.REG_SZ)
        self.assertFalse(startup.needs_change(True))
        self.registry.CreateKeyEx.assert_not_called()
        self.registry.SetValueEx.assert_not_called()
        self.registry.DeleteValue.assert_not_called()

    def test_already_in_target_state_starts_no_thread(self, command):
        applier, done, jobs = self.make()
        self.assertFalse(applier.submit(False))
        self.values["LumiPin"] = (command.return_value, self.registry.REG_SZ)
        self.assertFalse(applier.submit(True))
        self.assertEqual((jobs, done), ([], []))
        self.assertFalse(applier.busy)

    def test_enable_runs_in_job_and_reports_once(self, command):
        applier, done, jobs = self.make()
        self.assertTrue(applier.submit(True))
        self.assertTrue(applier.busy)
        self.assertNotIn("LumiPin", self.values)  # 提交时不写注册表
        jobs[0]()
        self.assertEqual(done, [(True, None)])
        self.assertTrue(startup.is_enabled())
        self.assertFalse(applier.busy)

    def test_submits_while_busy_merge_into_latest_state(self, command):
        applier, done, jobs = self.make()
        applier.submit(True)
        applier.submit(False)
        applier.submit(True)
        applier.submit(False)
        self.assertEqual(len(jobs), 1)
        jobs[0]()
        # 只执行最后一次的目标状态：一直没有启动项，所以不写也不删。
        self.assertEqual(done, [(False, None)])
        self.registry.SetValueEx.assert_not_called()
        self.registry.DeleteValue.assert_not_called()

    def test_submit_during_blocked_write_runs_after_it_and_reports_final_result(self, command):
        applier, done, jobs = self.make()

        def blocked_write(*args):
            # 模拟写入被安全软件挂起期间，用户又在设置里关闭了开关。
            self.assertTrue(applier.submit(False))
            raise PermissionError(13, "拒绝访问。")

        self.registry.CreateKeyEx.side_effect = blocked_write
        applier.submit(True)
        with self.assertLogs("startup_manager", "WARNING"):
            jobs[0]()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(done, [(False, None)])
        self.assertFalse(applier.busy)

    def test_failure_is_reported_and_next_submit_starts_new_job(self, command):
        applier, done, jobs = self.make()
        self.registry.CreateKeyEx.side_effect = PermissionError(13, "拒绝访问。")
        applier.submit(True)
        with self.assertLogs("startup_manager", "WARNING"):
            jobs[0]()
        self.assertEqual(len(done), 1)
        self.assertTrue(done[0][0])
        self.assertIsInstance(done[0][1], PermissionError)
        self.assertFalse(applier.busy)
        self.assertTrue(applier.submit(True))
        self.assertEqual(len(jobs), 2)

    def test_callback_error_does_not_leave_applier_busy(self, command):
        applier = startup.StartupApplier(Mock(side_effect=RuntimeError("回调异常")), start_thread=lambda job: job())
        with self.assertLogs("startup_manager", "WARNING"):
            self.assertTrue(applier.submit(True))
        self.assertFalse(applier.busy)

    def test_default_runs_in_named_background_thread(self, command):
        finished = threading.Event()
        seen = []

        def on_done(enabled, error):
            seen.append((enabled, error, threading.current_thread().name))
            finished.set()

        applier = startup.StartupApplier(on_done)
        self.assertTrue(applier.submit(True))
        self.assertTrue(finished.wait(5))
        self.assertEqual(seen, [(True, None, "LumiAutoStart")])
        self.assertTrue(startup.is_enabled())


if __name__ == "__main__":
    unittest.main()
