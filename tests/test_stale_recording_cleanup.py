"""验证启动后会在后台线程清理异常退出遗留的录屏临时目录，且清理失败不影响运行。"""
import threading
import unittest
from unittest.mock import patch

import main


class StaleRecordingCleanupTests(unittest.TestCase):
    def schedule_and_run(self, cleanup):
        """捕获计时器回调后手动触发，并等待后台线程结束，不依赖事件循环。"""
        scheduled, created = [], []
        real_thread = threading.Thread

        def make_thread(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            created.append(thread)
            return thread

        with patch("main.QTimer.singleShot", side_effect=lambda ms, fn: scheduled.append((ms, fn))), \
                patch("recording_encoded.cleanup_stale_temp_dirs", side_effect=cleanup) as mocked:
            main._schedule_stale_recording_cleanup()
            self.assertEqual(len(scheduled), 1)
            delay, start = scheduled[0]
            self.assertGreaterEqual(delay, 1000)  # 启动稳定后再清理，不与界面初始化争抢资源
            mocked.assert_not_called()  # 计时器触发前不做任何磁盘操作
            with patch("threading.Thread", side_effect=make_thread):
                start()
            self.assertEqual(len(created), 1)
            created[0].join(5)
            self.assertFalse(created[0].is_alive())
        return mocked, created[0]

    def test_cleanup_runs_once_on_daemon_background_thread(self):
        callers = []

        def cleanup():
            callers.append(threading.current_thread())
            return 2

        mocked, thread = self.schedule_and_run(cleanup)
        mocked.assert_called_once_with()
        self.assertIs(callers[0], thread)
        self.assertIsNot(callers[0], threading.main_thread())
        self.assertTrue(thread.daemon)
        self.assertEqual(thread.name, "LumiRecordTempCleanup")

    def test_cleanup_failure_is_logged_instead_of_raised(self):
        def cleanup():
            raise OSError("拒绝访问")

        with self.assertLogs("main", level="WARNING") as logs:
            self.schedule_and_run(cleanup)
        self.assertTrue(any("录屏临时目录" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
