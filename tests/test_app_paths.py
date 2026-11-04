"""程序 / 资源 / 数据目录入口：源码版保持原位置，打包版写入 %LOCALAPPDATA%\\LumiPin，环境变量可覆盖。"""
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import app_paths

ROOT = Path(__file__).resolve().parents[1]


def same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


class AppPathsTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(app_paths.DATA_DIR_ENV, None)
        self.temp = tempfile.TemporaryDirectory(prefix="LumiPaths-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def frozen(self, folder):
        """模拟 PyInstaller onedir：folder/LumiPin.exe 与 folder/_internal。"""
        for item in (patch.object(sys, "frozen", True, create=True),
                     patch.object(sys, "executable", str(folder / "LumiPin.exe")),
                     patch.object(sys, "_MEIPASS", str(folder / "_internal"), create=True)):
            item.start()
            self.addCleanup(item.stop)

    def test_source_mode_keeps_repository_locations(self):
        self.assertFalse(app_paths.is_frozen())
        self.assertTrue(same(app_paths.app_dir(), ROOT))
        self.assertTrue(same(app_paths.resource_dir(), ROOT))
        self.assertTrue(same(app_paths.data_dir(), ROOT / "userdata"))

    def test_frozen_mode_uses_exe_folder_bundle_and_local_appdata(self):
        folder = self.root / "解压 目录" / "LumiPin"
        os.environ["LOCALAPPDATA"] = str(self.root / "Local")
        self.frozen(folder)
        self.assertTrue(app_paths.is_frozen())
        self.assertTrue(same(app_paths.app_dir(), folder))
        self.assertTrue(same(app_paths.resource_dir(), folder / "_internal"))
        self.assertTrue(same(app_paths.data_dir(), self.root / "Local" / "LumiPin"))
        self.assertFalse(app_paths.data_dir().exists())  # 只计算路径，不创建目录

    def test_frozen_without_localappdata_falls_back_to_home(self):
        os.environ.pop("LOCALAPPDATA", None)
        self.frozen(self.root / "LumiPin")
        self.assertTrue(same(app_paths.data_dir(), Path.home() / "AppData" / "Local" / "LumiPin"))

    def test_environment_override_wins_in_both_modes(self):
        custom = self.root / "自定义 数据"
        os.environ[app_paths.DATA_DIR_ENV] = f'"{custom}"'
        self.assertTrue(same(app_paths.data_dir(), custom))
        self.frozen(self.root / "LumiPin")
        self.assertTrue(same(app_paths.data_dir(), custom))
        os.environ[app_paths.DATA_DIR_ENV] = "relative-data"
        self.assertTrue(app_paths.data_dir().is_absolute())

    def test_config_manager_default_follows_data_dir(self):
        from config_manager import ConfigManager
        os.environ[app_paths.DATA_DIR_ENV] = str(self.root / "data")
        config = ConfigManager()
        self.assertTrue(same(config.base_dir, self.root / "data"))
        self.assertTrue((self.root / "data" / "Config" / "LumiPinConfig.json").is_file())

    def test_main_logs_default_to_data_dir(self):
        import main
        root = logging.getLogger()
        saved_level, saved_handlers = root.level, list(root.handlers)

        def restore():
            for handler in list(root.handlers):
                if handler not in saved_handlers:
                    root.removeHandler(handler)
                    handler.close()
            root.setLevel(saved_level)

        self.addCleanup(restore)
        os.environ[app_paths.DATA_DIR_ENV] = str(self.root / "logs")
        path = main._configure_file_logging()
        self.assertTrue(same(Path(path).parent, self.root / "logs"))

    def test_worker_logs_and_caches_live_in_data_dir(self):
        import input_hook_client
        import ocr_worker
        import photoshop_worker
        import recording_backend
        expected = app_paths.data_dir()
        for path in (input_hook_client.DEFAULT_LOG, ocr_worker.LOG_PATH, photoshop_worker.LOG_PATH,
                     recording_backend.CACHE_PATH):
            self.assertTrue(same(Path(path).parent, expected), path)

    def test_frozen_build_does_not_look_for_legacy_search_next_to_program(self):
        import legacy_import
        source_directory, _ = legacy_import.search_source()
        self.assertTrue(same(source_directory, ROOT.parent / legacy_import.LEGACY_SEARCH_DIRECTORY))
        folder = self.root / "LumiPin"
        os.environ[app_paths.DATA_DIR_ENV] = str(self.root / "data")
        self.frozen(folder)
        directory, database = legacy_import.search_source()
        self.assertTrue(same(directory.parent, self.root / "data"))
        self.assertFalse(database.exists())
        explicit, _ = legacy_import.search_source(self.root / "old")
        self.assertTrue(same(explicit, self.root / "old"))


if __name__ == "__main__":
    unittest.main()
