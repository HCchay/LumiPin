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
