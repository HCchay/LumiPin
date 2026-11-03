"""独立输入钩子进程（第 2A 步）：纯逻辑、状态同步、事件路由、回退与真实子进程启动关闭。"""
import ctypes
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import input_hook_client
import input_hook_host
from input_gestures import DoubleCtrlDetector, LatencyRing, WM_KEYDOWN, WM_KEYUP, VK_LCONTROL, VK_G


class FakePanel:
    def __init__(self):
        self.settings = {"mouse_button": "x1", "right_drag": True, "drag_distance": 30,
                         "drag_exclude": ["blender.exe"], "unrelated": 1}
        self.enabled = False
        self.panel_visible = False
        self.ready = threading.Event()
        self.errors = []
        self.events = []
        self.inproc_started = False
        self._bridge = None

    def failed(self, text):
        self.errors.append(text)

    def _start_inproc(self):
        self.inproc_started = True

    def _on_bridge_event(self, message):
        self.events.append(message)


class PureLogicTests(unittest.TestCase):
    def test_detector_matches_original_hook_handler(self):
        from search_core import interop
        now = [100.0]
        clock = lambda: now[0]
        fired = []
        listener = interop.DoubleCtrlHookListener(lambda: fired.append("double_ctrl"), lambda: fired.append("ctrl_g"))
        detector = DoubleCtrlDetector(clock=clock)
        got = []
        sequence = [  # (消息, 虚拟键, 距上一步秒数)
            (WM_KEYDOWN, VK_LCONTROL, 0), (WM_KEYUP, VK_LCONTROL, .05),
            (WM_KEYDOWN, VK_LCONTROL, .05), (WM_KEYUP, VK_LCONTROL, .05),       # 双击
            (WM_KEYDOWN, VK_LCONTROL, 1), (WM_KEYDOWN, VK_G, .02), (WM_KEYUP, VK_G, .02),
            (WM_KEYUP, VK_LCONTROL, .02),                                        # Ctrl+G，不算干净抬起
            (WM_KEYDOWN, VK_LCONTROL, .05), (WM_KEYUP, VK_LCONTROL, .05),
            (WM_KEYDOWN, VK_LCONTROL, .5), (WM_KEYUP, VK_LCONTROL, .05),         # 间隔过长
            (WM_KEYDOWN, VK_LCONTROL, .01), (WM_KEYUP, VK_LCONTROL, .01),        # 间隔过短后再来一次
        ]
        event = interop.KBDLLHOOKSTRUCT()
        with patch.object(interop.time, "perf_counter", clock), \
                patch.object(interop.user32, "CallNextHookEx", return_value=0):
            for message, vk, delta in sequence:
                now[0] += delta
                event.vkCode = vk
                listener._low_level_handler(0, message, ctypes.addressof(event))
                result = detector.feed(message, vk)
                if result:
                    got.append(result)
        self.assertEqual(got, fired)
        self.assertIn("double_ctrl", got)
        self.assertIn("ctrl_g", got)

    def test_latency_ring_summary(self):
        ring = LatencyRing(size=100)
        self.assertEqual(ring.summary()["count"], 0)
        for value in range(1, 201):
            ring.add(value)
        summary = ring.summary()
        self.assertEqual(summary["count"], 200)
        self.assertEqual(summary["max_us"], 200)
        self.assertGreaterEqual(summary["p99_us"], summary["p50_us"])
        self.assertLessEqual(summary["p99_us"], 200)

    def test_hook_removal_detection_handles_tick_wraparound(self):
        self.assertEqual(input_hook_host.tick_age(5, 0xFFFFFFFF - 4), 10)
        now = 10_000
        # 最新输入被钩子看到了：不重装。
        self.assertEqual(input_hook_host.hooks_look_removed(now, now - 100, now - 100, now - 5000, False), "")
        # 最新输入比两个钩子最后回调都新 3 秒以上：判定失效。
        self.assertEqual(input_hook_host.hooks_look_removed(now, now - 100, now - 5000, now - 6000, False), "input_missed")
        # 光标被程序移动但没有新输入（如 SetCursorPos）：不误判。
        self.assertEqual(input_hook_host.hooks_look_removed(now, now - 8000, now - 100, now - 7000, True), "")
        # 光标移动且鼠标钩子长时间没看到输入：判定鼠标钩子失效。
        self.assertEqual(input_hook_host.hooks_look_removed(now, now - 200, now - 100, now - 7000, True), "mouse_missed")
        # 回绕附近同样成立。
        wrap = 1000
        self.assertEqual(input_hook_host.hooks_look_removed(wrap, wrap - 100, (wrap - 5000) & 0xFFFFFFFF,
                                                           (wrap - 6000) & 0xFFFFFFFF, False), "input_missed")

    def test_input_hidden_from_hooks_follows_integrity_levels(self):
        medium, high = 0x2000, 0x3000
        hidden = input_hook_host.input_hidden_from_hooks
        self.assertTrue(hidden(medium, high))      # 以管理员身份运行的窗口
        self.assertTrue(hidden(medium, None))      # 读不到级别（受保护进程等）
        self.assertFalse(hidden(medium, medium))
        self.assertFalse(hidden(medium, 0x1000))   # 低完整性（沙盒进程）的输入照样经过钩子
        self.assertFalse(hidden(high, high))       # 本进程也以管理员身份运行
        self.assertTrue(hidden(high, 0x4000))

    def test_newer_tick_handles_wraparound(self):
        self.assertEqual(input_hook_host.newer_tick(10_000, 9_000, 4_000), 9_000)
        self.assertEqual(input_hook_host.newer_tick(5, 0xFFFFFFF0, 2), 2)
        self.assertEqual(input_hook_host.newer_tick(5, 0xFFFFFFE0, 0xFFFFFFF0), 0xFFFFFFF0)

    def test_host_never_imports_qt(self):
        code = "import sys; import input_hook_host; print('PyQt5' in sys.modules, 'numpy' in sys.modules)"
        out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "False False", out.stderr)


class HostCallbackTests(unittest.TestCase):
    def setUp(self):
        input_hook_host._bind()
        self.host = input_hook_host.HookHost(os.getpid(), r"\\.\pipe\unused", b"k", main_pid=1234)
        self.host._snapshot = lambda: (0x10, 999, "notepad.exe", "记事本")
        self.host._modifiers_down = lambda: False
        self.replayed = []
        self.host.replay_right = lambda: self.replayed.append(1)

    def mouse(self, message, x=10, y=10, data=0, flags=0):
        event = input_hook_host.MSLLHOOKSTRUCT()
        event.pt.x, event.pt.y, event.mouseData, event.flags = x, y, data, flags
        return self.host._mouse(message, ctypes.addressof(event))

    def drain(self):
        items = []
        while not self.host.events.empty():
            items.append(self.host.events.get_nowait())
        return items

    def state(self, **panel):
        settings = {"mouse_button": "x1", "right_drag": True, "drag_distance": 24, "drag_exclude": ("blender.exe",)}
        base = {"enabled": True, "panel_visible": False, "settings": settings}
        base.update(panel)
        self.host.state = {"main_pid": 1234, "panel": base}

    def test_without_state_everything_passes_through(self):
        self.assertFalse(self.mouse(0x20B, data=1 << 16))
        self.assertFalse(self.mouse(0x204))
        self.assertEqual(self.drain(), [])

    def test_side_button_opens_and_releases(self):
        self.state()
        self.assertTrue(self.mouse(0x20B, data=1 << 16))
        self.assertTrue(self.mouse(0x20C, x=20, data=1 << 16))
        self.assertEqual(self.drain(), [("open", (0x10, 999, "notepad.exe", "记事本"), (10, 10)), ("release", (20, 10))])

    def test_plain_right_click_is_replayed_not_lost(self):
        self.state()
        self.assertTrue(self.mouse(0x204))
        self.assertTrue(self.mouse(0x205))
        self.assertEqual(self.replayed, [1])
        self.assertEqual(self.drain(), [])

    def test_disabled_injected_and_excluded_inputs_are_not_swallowed(self):
        self.state(enabled=False)
        self.assertFalse(self.mouse(0x20B, data=1 << 16))
        self.assertFalse(self.mouse(0x204))
        self.state()
        self.assertFalse(self.mouse(0x204, flags=1))  # 注入事件
        self.host._snapshot = lambda: (0x20, 999, "blender.exe", "")
        self.assertFalse(self.mouse(0x204))  # 排除列表中的程序不拦截右键
        self.host._snapshot = lambda: (0x30, 1234, "python.exe", "")
        self.assertFalse(self.mouse(0x20B, data=1 << 16))  # 主进程自身窗口，面板未显示时不唤出

    def test_outside_click_reported_when_panel_visible(self):
        self.state(panel_visible=True, enabled=False)
        self.mouse(0x201, x=5, y=6)
        self.assertEqual(self.drain(), [("outside", (5, 6))])

    def test_queue_drops_oldest_when_full(self):
        for i in range(300):
            self.host.emit(("n", i))
        self.assertEqual(self.host.dropped, 44)
        self.assertEqual(self.drain()[-1], ("n", 299))

    def test_process_integrity_and_exe_of_current_process(self):
        level = input_hook_host.process_integrity(os.getpid())
        self.assertIsInstance(level, int)
        self.assertGreaterEqual(level, 0x1000)
        self.assertIsNone(input_hook_host.process_integrity(0))
        self.assertTrue(input_hook_host.process_exe(os.getpid()).endswith(".exe"))
        self.assertEqual(input_hook_host.process_exe(0), "")

    def test_input_hidden_checks_foreground_then_cursor(self):
        levels = {11: (100, 0x2000), 22: (200, 0x3000), 33: (300, None)}
        self.host.own_level = 0x2000
        self.host._window_level = lambda hwnd: levels[hwnd]
        user32 = input_hook_host.user32

        def run(foreground, under):
            with patch.object(user32, "GetForegroundWindow", return_value=foreground), \
                    patch.object(user32, "GetCursorPos", return_value=True), \
                    patch.object(user32, "WindowFromPoint", return_value=under):
                return self.host._input_hidden()

        self.assertIsNone(run(11, 11))
        self.assertEqual(run(22, 11), ("前台", 200, 0x3000))     # 键盘输入发往管理员窗口
        self.assertEqual(run(11, 22), ("光标下", 200, 0x3000))   # 鼠标输入发往管理员窗口
        self.assertEqual(run(33, 11), ("前台", 300, None))
        self.assertEqual(run(0, 11), ("前台", 0, None))          # 锁屏 / UAC 安全桌面
        self.assertIsNone(run(11, 0))                            # 光标下取不到窗口时只看前台
        self.assertFalse(self.host._hidden_failed)

    def test_removal_reason_skips_input_hidden_from_hooks(self):
        now = 100_000
        self.host.kb_tick = self.host.mouse_tick = now - 6000
        hidden = [("前台", 200, 0x3000)]
        self.host._input_hidden = lambda: hidden[0]
        with patch.object(input_hook_host, "process_exe", return_value="game.exe"):
            # 输入发往管理员窗口：钩子本来看不到，不判定失效，同一进程只记一次日志。
            with self.assertLogs("lumipin.input_hook_host", "INFO") as logs:
                self.assertEqual(self.host._removal_reason(now, now - 100, False), "")
            self.assertIn("game.exe", logs.output[0])
            with self.assertNoLogs("lumipin.input_hook_host", "INFO"):
                self.assertEqual(self.host._removal_reason(now + 500, now + 400, True), "")
        # 刚切回普通窗口：离开前的输入（如 Alt+Tab）同样没经过钩子，仍不判定。
        hidden[0] = None
        self.assertEqual(self.host._removal_reason(now + 1500, now + 1000, False), "")
        # 离开 3 秒以上后的新输入仍没被钩子看到：照常判定失效。
        self.assertEqual(self.host._removal_reason(now + 7000, now + 6500, False), "input_missed")
        # 从未遇到这类窗口时，与 hooks_look_removed 一致。
        self.host._hidden_tick = None
        self.assertEqual(self.host._removal_reason(now, now - 100, False), "input_missed")
        # 离开后长时间无操作：GetLastInputInfo 仍停留在隐藏期间的输入上，不能因时间久了就判定失效。
        self.host._hidden_tick = now
        self.assertEqual(self.host._removal_reason(now + 70_000, now - 500, False), "")
        # 基准之后的新输入仍没被钩子看到：照常判定失效，基准保留。
        self.assertEqual(self.host._removal_reason(now + 70_000, now + 69_900, False), "input_missed")
        self.assertEqual(self.host._hidden_tick, now)
        # 鼠标钩子在基准之后已看到输入：基准不再影响判定，清除。
        self.host.mouse_tick = now + 1000
        self.assertEqual(self.host._removal_reason(now + 70_000, now + 69_900, False), "input_missed")
        self.assertIsNone(self.host._hidden_tick)

    def test_removal_reason_uses_cursor_at_leave_time_until_mouse_hook_sees_input(self):
        now = 100_000
        self.host.kb_tick = self.host.mouse_tick = now - 6000
        self.host.mouse_point = (10, 10)
        hidden = [("前台", 200, 0x3000)]
        self.host._input_hidden = lambda: hidden[0]
        self.host._log_hidden = lambda info: None
        # 在管理员窗口里移动鼠标：钩子看不到，mouse_point 仍是进入前的位置。
        self.assertEqual(self.host._removal_reason(now, now - 100, True, (480, 290)), "")
        hidden[0] = None
        # 离开后的第一次采样：光标停在 (500, 300)，以这一刻为基准（覆盖上次采样到离开之间的移动）。
        self.assertEqual(self.host._removal_reason(now + 1000, now + 900, True, (500, 300)), "")
        self.assertEqual((self.host._hidden_tick, self.host._hidden_point), (now + 1000, (500, 300)))
        # 切回普通窗口后只用键盘：键盘钩子看到了输入，光标没再动，不算鼠标钩子漏看。
        self.host.kb_tick = now + 9000
        self.assertEqual(self.host._removal_reason(now + 9000, now + 9000, True, (500, 300)), "")
        # 离开之后光标又动了、鼠标钩子却没看到：照常判定鼠标钩子失效。
        self.assertEqual(self.host._removal_reason(now + 9000, now + 9000, True, (520, 300)), "mouse_missed")
        # 鼠标钩子看到新输入后清除基准，回到按 mouse_point 判断。
        self.host.mouse_tick, self.host.mouse_point = now + 9500, (520, 300)
        self.assertEqual(self.host._removal_reason(now + 9600, now + 9500, False, (520, 300)), "")
        self.assertIsNone(self.host._hidden_tick)
        self.assertIsNone(self.host._hidden_point)

    def test_uninstall_reports_handles_that_could_not_be_removed(self):
        self.host.kb_hook, self.host.mouse_hook = 1, 2
        with patch.object(input_hook_host.user32, "UnhookWindowsHookEx", side_effect=lambda hook: hook == 1):
            self.assertEqual(self.host._uninstall(), ["鼠标"])
        self.assertIsNone(self.host.kb_hook)
        self.assertIsNone(self.host.mouse_hook)


class BridgeTests(unittest.TestCase):
    def test_state_is_deduplicated_and_trimmed(self):
        bridge = input_hook_client.InputHookBridge(main_pid=42)
        panel = FakePanel()
        with bridge.lock:
            bridge.consumers["panel"] = panel
        state = bridge.build_state()
        self.assertEqual(state["main_pid"], 42)
        self.assertEqual(state["panel"]["settings"]["drag_exclude"], ("blender.exe",))
        self.assertNotIn("unrelated", state["panel"]["settings"])
        bridge.push_state()
        self.assertIsNotNone(bridge._pending_state)
        bridge._pending_state = None
        bridge.push_state()
        self.assertIsNone(bridge._pending_state)  # 未变化不重复发送
        panel.panel_visible = True
        bridge.push_state()
        self.assertTrue(bridge._pending_state["panel"]["panel_visible"])

    def test_events_are_routed_to_matching_consumer(self):
        bridge = input_hook_client.InputHookBridge()
        panel, keyboard, explorer = FakePanel(), FakePanel(), FakePanel()
        with bridge.lock:
            bridge.consumers.update(panel=panel, keyboard=keyboard, explorer=explorer)
        for message in (("open", (1, 2, "a.exe", ""), (3, 4)), ("double_ctrl",), ("explorer_middle", 1, 2, 3),
                        ("ctrl_g",), ("unknown",)):
            bridge._handle(message)
        self.assertEqual([m[0] for m in panel.events], ["open"])
        self.assertEqual([m[0] for m in keyboard.events], ["double_ctrl", "ctrl_g"])
        self.assertEqual([m[0] for m in explorer.events], ["explorer_middle"])
        bridge._handle(("hello", {"pid": 1, "kb": True, "mouse": False}))
        self.assertTrue(panel.ready.is_set())
        self.assertEqual(len(panel.errors), 1)

    def test_repeated_crashes_fall_back_to_in_process_hooks(self):
        bridge = input_hook_client.InputHookBridge(host_script=str(ROOT / "missing_host_script.py"),
                                                   log_path=os.devnull)
        panel = FakePanel()
        with patch.object(input_hook_client, "RESTART_LIMIT", 1):
            self.assertTrue(bridge.attach("panel", panel))
            bridge.thread.join(15)
        self.assertFalse(bridge.thread.is_alive())
        self.assertTrue(bridge.fallen_back)
        self.assertTrue(panel.inproc_started)
        self.assertTrue(any("进程内" in text for text in panel.errors))
        self.assertFalse(bridge.attach("panel", panel))

    def test_real_host_starts_connects_and_shuts_down(self):
        from action_mouse import PanelMouseHook
        bridge = input_hook_client.InputHookBridge(log_path=os.devnull)
        errors = []
        hook = PanelMouseHook(lambda *a: None, lambda *a: None, errors.append)
        hook.enabled = False  # 不拦截任何真实输入
        with patch.object(input_hook_client, "shared_bridge", return_value=bridge):
            hook.start()
        try:
            self.assertTrue(hook.ready.wait(10), "钩子进程未在 10 秒内连上")
            self.assertEqual(errors, [])
            self.assertIsNone(hook.thread)  # 未启动进程内线程
            hello = bridge.stats.get("hello", {})
            self.assertTrue(hello.get("mouse") and hello.get("kb"), hello)
            proc = bridge.proc
            self.assertIsNotNone(proc)
            hook.settings = {"mouse_button": "x2", "right_drag": False}
            deadline = time.monotonic() + 5
            while "mouse" not in bridge.stats and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertIn("mouse", bridge.stats)  # 收到心跳
        finally:
            hook.stop()
        proc.wait(5)
        self.assertIsNotNone(proc.poll())
        bridge.thread.join(5)
        self.assertFalse(bridge.thread.is_alive())

    def test_disabled_by_default_and_env_switch(self):
        with patch.object(input_hook_client, "_enabled", False):
            self.assertIsNone(input_hook_client.shared_bridge())
        with patch.dict(os.environ, {"LUMIPIN_INPROC_HOOKS": "1"}), patch.object(input_hook_client, "_enabled", False):
            self.assertFalse(input_hook_client.enable_out_of_process())
            self.assertFalse(input_hook_client._enabled)


if __name__ == "__main__":
    unittest.main()
