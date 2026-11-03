"""验证常驻实例的文件日志：写入指定目录下的 lumipin.log、按大小滚动、重复调用不重复添加、失败不抛错。"""
import logging
import os
import tempfile
import unittest

import main

_QUIET = ("comtypes", "PIL", "urllib3")


class MainFileLoggingTests(unittest.TestCase):
    def setUp(self):
        self.root = logging.getLogger()
        self.saved_level = self.root.level
        self.saved_handlers = list(self.root.handlers)
        self.saved_quiet = {name: logging.getLogger(name).level for name in _QUIET}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.restore)  # 后注册先执行：先关闭日志文件，再删除临时目录

    def restore(self):
        for handler in list(self.root.handlers):
            if handler not in self.saved_handlers:
                self.root.removeHandler(handler)
                handler.close()
        self.root.setLevel(self.saved_level)
        for name, level in self.saved_quiet.items():
            logging.getLogger(name).setLevel(level)

    def added_handlers(self):
        return [h for h in self.root.handlers if getattr(h, "_lumipin_main_log", False)]

    def test_info_is_written_to_rotating_file_once(self):
        path = main._configure_file_logging(self.temp.name)
        self.assertEqual(os.path.basename(path), "lumipin.log")
        self.assertEqual(main._configure_file_logging(self.temp.name), path)  # 重复调用不重复添加
        handlers = self.added_handlers()
        self.assertEqual(len(handlers), 1)
        self.assertEqual(handlers[0].maxBytes, main.MAIN_LOG_MAX_BYTES)
        self.assertEqual(handlers[0].backupCount, main.MAIN_LOG_BACKUPS)
        self.assertLessEqual(self.root.level, logging.INFO)

        logging.getLogger("recording_backend").info("录屏后端：%s", "nvenc")
        logging.getLogger("comtypes").info("第三方库的 INFO 不写入")
        handlers[0].flush()
        with open(path, encoding="utf-8") as file:
            text = file.read()
        self.assertIn("INFO recording_backend", text)
        self.assertIn("录屏后端：nvenc", text)
        self.assertNotIn("第三方库的 INFO 不写入", text)

    def test_unusable_directory_returns_none_without_raising(self):
        blocker = os.path.join(self.temp.name, "not-a-directory")
        with open(blocker, "w", encoding="utf-8"):
            pass
        self.assertIsNone(main._configure_file_logging(os.path.join(blocker, "sub")))
        self.assertEqual(self.added_handlers(), [])


if __name__ == "__main__":
    unittest.main()
