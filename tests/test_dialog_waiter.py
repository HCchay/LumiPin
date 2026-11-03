"""第 2B 步：对话框跟随线程改为「系统事件唤醒 + 低频兜底」的单元测试。"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from search_core import interop as i  # noqa: E402


class WinEventFilterTests(unittest.TestCase):
    def check(self, event, hwnd=10, obj=0, child=0, cls="#32770", fg=10):
        return i.winevent_is_relevant(event, hwnd, obj, child, lambda _h: cls, lambda: fg)

    def test_foreground_always_wakes(self):
        self.assertTrue(self.check(i.EVENT_SYSTEM_FOREGROUND, cls="Notepad", fg=0))

    def test_show_only_top_level_dialog(self):
        self.assertTrue(self.check(i.EVENT_OBJECT_SHOW))
        self.assertFalse(self.check(i.EVENT_OBJECT_SHOW, cls="Button"))
        self.assertFalse(self.check(i.EVENT_OBJECT_SHOW, obj=-4))  # OBJID_CLIENT 等非窗口对象
        self.assertFalse(self.check(i.EVENT_OBJECT_SHOW, child=3))
        self.assertFalse(self.check(i.EVENT_OBJECT_SHOW, hwnd=0))

    def test_namechange_only_foreground_explorer(self):
        self.assertTrue(self.check(i.EVENT_OBJECT_NAMECHANGE, cls="CabinetWClass"))
        self.assertTrue(self.check(i.EVENT_OBJECT_NAMECHANGE, cls="ExploreWClass"))
        self.assertFalse(self.check(i.EVENT_OBJECT_NAMECHANGE, cls="CabinetWClass", fg=99))
        self.assertFalse(self.check(i.EVENT_OBJECT_NAMECHANGE, cls="Chrome_WidgetWin_1"))

    def test_other_events_ignored(self):
        self.assertFalse(self.check(0x800B))  # EVENT_OBJECT_LOCATIONCHANGE


class FakeWaiter:
    def __init__(self, results=()):
        self.timeouts = []
        self.results = list(results)

    def wait(self, timeout):
        self.timeouts.append(timeout)
        return self.results.pop(0) if self.results else False


class MonitorWaitTests(unittest.TestCase):
    def setUp(self):
        self.monitor = i.FileDialogAutoSwitchMonitor()

    def test_polling_switch_keeps_fixed_interval(self):
        with patch.dict(os.environ, {"LUMIPIN_POLLING": "1"}):
            self.monitor._setup_waiter()
        self.assertIsNone(self.monitor._waiter)
        with patch.object(i.time, "sleep") as sleep:
            self.monitor._wait(False)
        sleep.assert_called_once_with(0.15)

    def test_install_failure_falls_back_to_polling(self):
        with patch.dict(os.environ, {"LUMIPIN_POLLING": ""}), \
                patch.object(i._WinEventWaiter, "install", return_value=False):
            self.monitor._setup_waiter()
        self.assertIsNone(self.monitor._waiter)

    def test_active_and_idle_intervals(self):
        fake = FakeWaiter()
        self.monitor._waiter = fake
        self.monitor._wait(True)
        self.monitor._wait(False)
        self.assertEqual(fake.timeouts, [0.15, 2.0])

    def test_setup_exception_closes_partially_installed_waiter(self):
        waiter = Mock()
        waiter.install.side_effect = OSError('second hook failed')
        with patch.dict(os.environ, {'LUMIPIN_POLLING': ''}), patch.object(i, '_WinEventWaiter', return_value=waiter):
            self.monitor._setup_waiter()
        waiter.close.assert_called_once()
        self.assertIsNone(self.monitor._waiter)

    def test_wait_failure_releases_resources_and_sleeps_on_every_fallback_tick(self):
        waiter = Mock()
        waiter.wait.side_effect = OSError('WAIT_FAILED')
        self.monitor._waiter = waiter
        with patch.object(i.time, 'sleep') as sleep:
            self.monitor._wait(False)
            self.monitor._wait(True)
        waiter.wait.assert_called_once()
        waiter.close.assert_called_once()
        self.assertIsNone(self.monitor._waiter)
        self.assertEqual([c.args for c in sleep.call_args_list], [(0.15,), (0.15,)])

    def test_title_subscription_failure_keeps_other_events(self):
        # 只放弃标题事件：等待器保留，前台停在该 Explorer 时用 0.5 秒兜底，不退回 150 ms 轮询。
        waiter = Mock()
        waiter.track_explorer.side_effect = OSError('hook failed')
        waiter.wait.return_value = False
        self.monitor._waiter = waiter
        self.monitor._running = True
        fake_user32 = Mock()
        fake_user32.GetWindowThreadProcessId.side_effect = lambda _h, ref: setattr(ref._obj, 'value', 77)
        with patch.object(i, 'user32', fake_user32), patch.object(i.time, 'sleep') as sleep, \
                self.assertLogs(level='WARNING'):
            self.monitor._track_foreground_explorer(10, 'CabinetWClass')
            self.monitor._wait(False)
        waiter.close.assert_not_called()
        sleep.assert_not_called()
        self.assertTrue(self.monitor._running)
        self.assertIs(self.monitor._waiter, waiter)
        waiter.wait.assert_called_once_with(0.5)

    def test_failed_title_subscription_retries_after_cooldown(self):
        waiter = Mock()
        waiter.track_explorer.side_effect = [OSError('hook failed'), None, None, None]
        waiter.wait.return_value = False
        self.monitor._waiter = waiter
        clock = [100.0]
        fake_user32 = Mock()
        fake_user32.GetWindowThreadProcessId.side_effect = lambda _h, ref: setattr(ref._obj, 'value', 77)
        with patch.object(i, 'user32', fake_user32), \
                patch.object(i.time, 'monotonic', side_effect=lambda: clock[0]), \
                self.assertLogs(level='WARNING'):
            self.monitor._track_foreground_explorer(10, 'CabinetWClass')  # 失败
            self.monitor._track_foreground_explorer(10, 'CabinetWClass')  # 冷却期内不重复订阅
            self.assertTrue(self.monitor._explorer_untracked)
            self.monitor._track_foreground_explorer(20, 'Notepad')  # 前台离开 Explorer
            self.assertFalse(self.monitor._explorer_untracked)
            clock[0] += 31
            self.monitor._track_foreground_explorer(10, 'CabinetWClass')  # 冷却后重试成功
        self.assertEqual([c.args for c in waiter.track_explorer.call_args_list], [(77,), (0,), (0,), (77,)])
        self.assertFalse(self.monitor._explorer_untracked)
        self.assertEqual(self.monitor._name_failed_pid, 0)
        self.monitor._wait(False)
        waiter.wait.assert_called_once_with(2.0)

    def test_cleanup_error_does_not_break_polling_fallback(self):
        waiter = Mock()
        waiter.wait.side_effect = OSError('wait failed')
        waiter.close.side_effect = OSError('cleanup failed')
        self.monitor._waiter = waiter
        with patch.object(i.time, 'sleep') as sleep, self.assertLogs(level='WARNING'):
            self.monitor._wait(False)
            self.monitor._wait(False)
        self.assertIsNone(self.monitor._waiter)
        self.assertEqual(sleep.call_count, 2)

    def test_event_wake_starts_short_burst(self):
        fake = FakeWaiter([True, False, False])
        self.monitor._waiter = fake
        clock = [100.0]
        with patch.object(i.time, "monotonic", side_effect=lambda: clock[0]):
            self.monitor._wait(False)  # 空闲等待中被事件唤醒
            self.monitor._wait(False)  # 唤醒后短时间内保持高频
            clock[0] += 5
            self.monitor._wait(False)  # 过了窗口回到低频
        self.assertEqual(fake.timeouts, [2.0, 0.15, 2.0])


@unittest.skipUnless(sys.platform == "win32", "需要 Windows")
class RealWaiterTests(unittest.TestCase):
    def setUp(self):
        self.waiter = i._WinEventWaiter()
        self.addCleanup(self.waiter.close)

    def test_timeout_returns_false(self):
        started = time.monotonic()
        self.assertFalse(self.waiter.wait(0.12))
        self.assertGreaterEqual(time.monotonic() - started, 0.1)

    def test_event_creation_failure_is_reported_before_install(self):
        user, kernel = Mock(), Mock()
        kernel.CreateEventW.return_value = 0
        with patch.object(i.ctypes, 'WinDLL', side_effect=[user, kernel]):
            with self.assertRaises(OSError):
                i._WinEventWaiter()
        user.SetWinEventHook.assert_not_called()

    def test_wait_failed_raises_immediately_without_spin(self):
        with patch.object(self.waiter, '_pump'), patch.object(self.waiter._u32, 'MsgWaitForMultipleObjects', return_value=self.waiter.WAIT_FAILED) as wait:
            with self.assertRaises(OSError):
                self.waiter.wait(5)
        wait.assert_called_once()

    def test_failed_title_subscription_is_not_cached(self):
        with patch.object(self.waiter, '_hook', side_effect=[0, 123]), patch.object(self.waiter._u32, 'UnhookWinEvent') as unhook:
            with self.assertRaises(OSError):
                self.waiter.track_explorer(321)
            self.assertEqual(self.waiter._name_pid, 0)
            self.assertEqual(self.waiter._name_hook, 0)
            self.waiter.track_explorer(321)
            self.assertEqual(self.waiter._name_pid, 321)
            self.assertEqual(self.waiter._name_hook, 123)
            self.waiter.uninstall()
            unhook.assert_called_once()

    def test_wake_returns_immediately(self):
        self.waiter.wake()
        started = time.monotonic()
        self.assertTrue(self.waiter.wait(5))
        self.assertLess(time.monotonic() - started, 0.5)

    def test_relevant_event_marks_dirty(self):
        self.waiter._on_event(None, i.EVENT_SYSTEM_FOREGROUND, 0, 0, 0, 0, 0)
        self.assertTrue(self.waiter.wait(5))
        self.assertEqual(self.waiter.wake_count, 1)
        # dirty 已被清掉，再等就是超时
        self.assertFalse(self.waiter.wait(0.05))

    def test_install_and_uninstall(self):
        if not self.waiter.install():
            self.skipTest("当前桌面不支持 SetWinEventHook")
        self.assertEqual(len(self.waiter._hooks), 2)
        # 标题变化只按前台 Explorer 进程订阅
        self.waiter.track_explorer(os.getppid() or 4)
        self.assertTrue(self.waiter._name_hook)
        self.waiter.track_explorer(0)
        self.assertEqual(self.waiter._name_hook, 0)
        self.waiter.track_explorer(os.getppid() or 4)
        self.waiter.uninstall()
        self.assertEqual(self.waiter._hooks, [])
        self.assertEqual(self.waiter._name_hook, 0)


if __name__ == "__main__":
    unittest.main()
