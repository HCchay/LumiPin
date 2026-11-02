"""启动项回归：测试使用模拟注册表，不修改当前用户设置。"""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import startup_manager as startup
from config_manager import ConfigManager


class StartupTests(unittest.TestCase):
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

    @patch.object(startup, "startup_command", return_value="LumiPin.exe --autostart")
    def test_access_denied_is_reported(self, command):
        self.registry.CreateKeyEx.side_effect = PermissionError("denied")
        with self.assertRaises(PermissionError):
            startup.set_enabled(True)
        self.assertFalse(startup.is_enabled())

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


if __name__ == "__main__":
    unittest.main()
