"""轮盘不抢焦点：导航热键、WS_EX_NOACTIVATE、不抢焦点的右键菜单、前台守卫、滚轮转交与诊断辅助。

全屏程序（例如全屏的 Spine）一失去前台就会切换一次显示状态，看起来像“闪一下”。
这里验证轮盘及其右键菜单从弹出到收起都不会把前台从原程序拿走，同时按键与滚轮照常可用。
"""
import ctypes
import logging
import os
import sys
import tempfile
import unittest
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import main  # noqa: E402,F401  与 test_action_panel 一致，保证导入环境相同

from PyQt5 import sip  # noqa: E402
from PyQt5.QtCore import Qt, QEvent, QPoint, QPointF, QRect  # noqa: E402
from PyQt5.QtGui import QContextMenuEvent, QMouseEvent, QWheelEvent  # noqa: E402
from PyQt5.QtWidgets import QApplication, QMenu  # noqa: E402
from PyQt5.QtTest import QTest  # noqa: E402

import input_hook_client  # noqa: E402
import input_hook_host  # noqa: E402
from action_context import WindowContext, WindowsInput  # noqa: E402
from action_hub import ActionHub  # noqa: E402
from action_mouse import PanelMouseHook  # noqa: E402
from action_panel import ActionPanel  # noqa: E402
from config_manager import ConfigManager  # noqa: E402
from panel_focus import (GWL_EXSTYLE, HOTKEY_BASE, MOD_NOREPEAT, NAVIGATION_KEYS, WM_HOTKEY,  # noqa: E402
                         WS_EX_NOACTIVATE, NavigationHotkeys, ensure_no_activate, native_windows_available)
from test_action_panel import FakeNative, IsolatedClipboard, wait_until  # noqa: E402

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)

# Qt 键 → 导航热键 id（与 NavigationHotkeys 的编号规则一致）。
KEY_ID = {key: HOTKEY_BASE + index for index, (_, _, key) in enumerate(NAVIGATION_KEYS)}
WS_POPUP = 0x80000000
_WIN32 = None


def win32():
    """测试专用的 user32：私有 WinDLL，不改动全局 ctypes.windll.user32 上其他模块设置的 argtypes。"""
    global _WIN32
    if _WIN32 is None:
        dll = ctypes.WinDLL("user32", use_last_error=True)
        dll.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        dll.CreateWindowExW.restype = wintypes.HWND
        dll.DestroyWindow.argtypes = [wintypes.HWND]
        dll.DestroyWindow.restype = wintypes.BOOL
        dll.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        dll.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        dll.GetDesktopWindow.argtypes = []
        dll.GetDesktopWindow.restype = wintypes.HWND
        dll.GetForegroundWindow.argtypes = []
        dll.GetForegroundWindow.restype = wintypes.HWND
        dll.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        dll.PostMessageW.restype = wintypes.BOOL
        _WIN32 = dll
    return _WIN32


class FakeUser32:
    """记录 RegisterHotKey / UnregisterHotKey；fail 中的虚拟键注册失败（模拟被其他程序占用），boom 中的抛异常。"""

    def __init__(self, fail=(), boom=()):
        self.fail, self.boom = set(fail), set(boom)
        self.registered = {}
        self.calls = []

    def RegisterHotKey(self, hwnd, hotkey_id, modifiers, vk):
        self.calls.append(("register", hwnd, hotkey_id, modifiers, vk))
        if vk in self.boom:
            raise OSError("模拟异常")
        if vk in self.fail or (hwnd, hotkey_id) in self.registered:
            return 0
        self.registered[(hwnd, hotkey_id)] = (modifiers, vk)
        return 1

    def UnregisterHotKey(self, hwnd, hotkey_id):
        self.calls.append(("unregister", hwnd, hotkey_id))
        return 1 if self.registered.pop((hwnd, hotkey_id), None) else 0

    def count(self, kind):
        return sum(1 for call in self.calls if call[0] == kind)


class RecordingMenu(QMenu):
    """记录收到的按键，确认菜单打开时导航键转给了菜单。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.keys = []

    def keyPressEvent(self, event):
        self.keys.append(event.key())
        event.accept()


class ScriptedMenu(QMenu):
    """代替 QMenu.exec_ 的阻塞循环：由测试脚本检查菜单，并返回“用户选中”的动作（None 表示没选）。"""
    script = None
    created = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).created += 1

    def exec_(self, pos):
        return type(self).script(self, pos)


class NavigationHotkeysTests(unittest.TestCase):
    def test_only_navigation_keys_are_taken(self):
        # 只接管 Esc / Enter / 方向键 / 翻页；字母、数字、空格、Tab 等继续交给原程序（例如 Spine 的快捷键）。
        vks = {vk for vk, _, _ in NAVIGATION_KEYS}
        self.assertEqual(vks, {0x1B, 0x0D, 0x25, 0x26, 0x27, 0x28, 0x21, 0x22})
        self.assertFalse(vks & ({0x20, 0x09} | set(range(0x30, 0x3A)) | set(range(0x41, 0x5B))))
        # 热键 id 在应用程序可用范围内，且不与全局快捷键（从 1001 起的小号段）重叠。
        self.assertGreater(HOTKEY_BASE, 0x1000)
        self.assertLessEqual(HOTKEY_BASE + len(NAVIGATION_KEYS) - 1, 0xBFFF)

    def test_register_all_keys_escape_and_enter_do_not_repeat(self):
        fake = FakeUser32()
        nav = NavigationHotkeys(user32=fake)
        nav.bind(0x1234)
        self.assertTrue(nav.register())
        self.assertTrue(nav.active)
        self.assertEqual(nav.hwnd, 0x1234)
        expected = {(0x1234, HOTKEY_BASE + i): (MOD_NOREPEAT if once else 0, vk)
                    for i, (vk, once, _) in enumerate(NAVIGATION_KEYS)}
        self.assertEqual(fake.registered, expected)
        self.assertEqual(fake.registered[(0x1234, KEY_ID[Qt.Key_Escape])], (MOD_NOREPEAT, 0x1B))
        self.assertEqual(fake.registered[(0x1234, KEY_ID[Qt.Key_Return])], (MOD_NOREPEAT, 0x0D))
        self.assertEqual(fake.registered[(0x1234, KEY_ID[Qt.Key_Down])], (0, 0x28))  # 方向键允许按住连发
        for key, hotkey_id in KEY_ID.items():
            self.assertEqual(nav.key_for(hotkey_id), key)
        for bad in (HOTKEY_BASE + len(NAVIGATION_KEYS), 1001, None, "x"):
            self.assertIsNone(nav.key_for(bad))

    def test_busy_or_failing_keys_are_skipped(self):
        fake = FakeUser32(fail={0x0D}, boom={0x22})
        nav = NavigationHotkeys(user32=fake)
        nav.bind(7)
        self.assertTrue(nav.register())
        self.assertIsNone(nav.key_for(KEY_ID[Qt.Key_Return]))
        self.assertIsNone(nav.key_for(KEY_ID[Qt.Key_PageDown]))
        self.assertEqual(nav.key_for(KEY_ID[Qt.Key_Escape]), Qt.Key_Escape)
        self.assertEqual(len(fake.registered), len(NAVIGATION_KEYS) - 2)

    def test_register_is_idempotent_and_release_returns_keys(self):
        fake = FakeUser32()
        nav = NavigationHotkeys(user32=fake)
        nav.bind(7)
        nav.register()
        nav.register()
        self.assertEqual(fake.count("register"), len(NAVIGATION_KEYS))
        nav.release()
        self.assertFalse(nav.active)
        self.assertEqual(fake.registered, {})
        self.assertEqual(fake.count("unregister"), len(NAVIGATION_KEYS))
        nav.release()
        self.assertEqual(fake.count("unregister"), len(NAVIGATION_KEYS))
        self.assertIsNone(nav.key_for(KEY_ID[Qt.Key_Escape]))

    def test_bind_to_another_window_releases_old_registration(self):
        fake = FakeUser32()
        nav = NavigationHotkeys(user32=fake)
        nav.bind(1)
        nav.register()
        nav.bind(1)  # 同一窗口不重复释放
        self.assertTrue(nav.active)
        nav.bind(2)
        self.assertFalse(nav.active)
        self.assertEqual(fake.registered, {})
        nav.register()
        self.assertEqual({hwnd for hwnd, _ in fake.registered}, {2})

    def test_without_window_nothing_is_registered(self):
        fake = FakeUser32()
        nav = NavigationHotkeys(user32=fake)
        self.assertFalse(nav.register())
        nav.bind(0)
        self.assertFalse(nav.register())
        self.assertEqual(fake.calls, [])


@unittest.skipUnless(sys.platform == "win32", "仅 Windows")
class NativeWindowHelperTests(unittest.TestCase):
    def setUp(self):
        self.user32 = win32()
        self.hwnd = int(self.user32.CreateWindowExW(0, "STATIC", "LumiPin 测试窗口", WS_POPUP, 0, 0, 10, 10,
                                                   None, None, None, None) or 0)
        self.assertTrue(self.hwnd, ctypes.WinError(ctypes.get_last_error()))
        self.addCleanup(self.user32.DestroyWindow, self.hwnd)

    def exstyle(self, hwnd):
        return int(self.user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))

    def test_ensure_no_activate_adds_extended_style(self):
        self.assertFalse(self.exstyle(self.hwnd) & WS_EX_NOACTIVATE)
        self.assertTrue(ensure_no_activate(self.hwnd))
        self.assertTrue(self.exstyle(self.hwnd) & WS_EX_NOACTIVATE)
        self.assertTrue(ensure_no_activate(self.hwnd))  # 已带有时直接返回 True
        self.assertFalse(ensure_no_activate(0))
        self.assertFalse(ensure_no_activate(None))

    def test_windows_input_diagnostic_helpers(self):
        native = WindowsInput()
        self.assertFalse(hasattr(native, "activate_panel"))  # 不再连接输入线程去抢前台
        routing = native.wheel_routing()
        self.assertTrue(routing is None or isinstance(routing, int), routing)
        desktop = int(self.user32.GetDesktopWindow())
        self.assertEqual(native.window_class(desktop), "#32769")
        self.assertEqual(native.window_class(self.hwnd).lower(), "static")
        self.assertEqual(native.window_class(0), "")
        self.assertTrue(native.covers_monitor(desktop))
        self.assertFalse(native.covers_monitor(self.hwnd))
        self.assertFalse(native.covers_monitor(0))
        self.assertFalse(native.restore(WindowContext()))


class FocusPanelTests(unittest.TestCase):
    """测试面板（WA_DontShowOnScreen，不做原生调用）上的焦点、导航、菜单、前台守卫与滚轮逻辑。"""

    def setUp(self):
        self.enterContext(patch.object(QApplication, "clipboard", return_value=IsolatedClipboard()))
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.native = FakeNative()
        self.controller = SimpleNamespace(config=self.config, active_overlay=None,
            execute_command=Mock(), open_settings=Mock(), hud_toast=SimpleNamespace(show_toast=Mock()),
            pin_from_file=Mock(return_value=True), create_pin_window=Mock(),
            search=SimpleNamespace(gesture=SimpleNamespace(middle_enabled=True), show=Mock()))
        self.hub = ActionHub(self.controller, start=False, native=self.native)
        self.panel = self.hub.panel
        self.panel.setAttribute(Qt.WA_DontShowOnScreen)

    def tearDown(self):
        self.panel._menu, self.panel._menu_open, self.panel.busy = None, False, False
        self.hub.close()
        self.hub.worker._pool.shutdown(wait=True)
        self.panel.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def show(self, point=None):
        self.hub.show(point=point or QPoint(200, 200))
        APP.processEvents()
        self.assertTrue(self.panel.isVisible())

    def fake_nav(self):
        """换上假的导航热键（不注册系统热键），模拟轮盘显示期间已经接管了导航键。"""
        fake = FakeUser32()
        self.panel._nav = NavigationHotkeys(user32=fake)
        self.panel._nav.bind(0x77)
        self.panel._nav.register()
        return fake

    def hotkey(self, key):
        self.panel._on_hotkey(KEY_ID[key])

    @staticmethod
    def mouse(kind, button):
        buttons = Qt.NoButton if kind == QEvent.MouseButtonRelease else button
        return QMouseEvent(kind, QPointF(5, 5), button, buttons, Qt.NoModifier)

    # ------------------------------------------------------------------ 不激活显示
    def test_present_never_activates_or_steals_foreground(self):
        self.native.activate_panel = Mock()  # 旧实现靠它连接输入线程把前台抢过来
        self.assertTrue(self.panel.windowFlags() & Qt.WindowDoesNotAcceptFocus)
        self.assertTrue(self.panel.testAttribute(Qt.WA_ShowWithoutActivating))
        self.assertTrue(self.panel.testAttribute(Qt.WA_AlwaysShowToolTips))
        with patch.object(ActionPanel, "activateWindow") as activate:
            self.show()
            self.hub._mouse_open(self.native.window, (700, 500))  # 换位置重新唤出
            APP.processEvents()
        self.assertTrue(self.panel.isVisible())
        activate.assert_not_called()
        self.native.activate_panel.assert_not_called()
        self.assertEqual(self.native.restores, [])  # 唤出时来源窗口一直在前台，不需要切回
        self.assertFalse(hasattr(WindowsInput, "activate_panel"))

    def test_navigation_hotkeys_follow_panel_visibility(self):
        calls = []

        def record(hwnd):
            calls.append((int(hwnd), self.panel.isVisible()))
            return True

        fake = FakeUser32()
        self.panel._nav = NavigationHotkeys(user32=fake)
        with patch.object(ActionPanel, "_native", return_value=True), \
                patch("action_panel.ensure_no_activate", side_effect=record):
            self.show()
            hwnd = int(self.panel.winId())
            self.assertEqual(calls[0], (hwnd, False))  # 显示之前就带上 WS_EX_NOACTIVATE
            self.assertTrue(self.panel.navigation_active)
            self.assertEqual(self.panel._nav.hwnd, hwnd)
            self.assertEqual(len(fake.registered), len(NAVIGATION_KEYS))
            self.panel.set_navigation(False)
            self.assertFalse(self.panel.navigation_active)
            self.panel.set_navigation(True)
            self.assertTrue(self.panel.navigation_active)
            self.panel.hide()
            self.assertFalse(self.panel.navigation_active)  # 隐藏即释放，按键交还原程序
            self.panel.set_navigation(True)  # 隐藏状态下不注册
            self.assertFalse(self.panel.navigation_active)
        self.show()  # 测试面板（非原生窗口）不注册系统热键
        self.assertFalse(self.panel.navigation_active)
        self.assertEqual(fake.registered, {})

    # ------------------------------------------------------------------ 导航热键
    def test_hotkeys_move_execute_and_escape(self):
        self.show()
        self.fake_nav()
        self.hotkey(Qt.Key_Down)
        self.assertEqual(self.panel.wheel.hovered, 0)
        self.hotkey(Qt.Key_Return)
        self.controller.execute_command.assert_called_once_with("capture")
        self.assertFalse(self.panel.isVisible())
        self.assertFalse(self.panel.navigation_active)
        self.show()
        self.fake_nav()
        restores = len(self.native.restores)
        self.hotkey(Qt.Key_Escape)
        self.assertFalse(self.panel.isVisible())
        self.assertEqual(self.native.restores[restores:], [101])
        # 不是本组热键，或轮盘已隐藏：忽略。
        self.panel._on_hotkey(0x1234)
        self.hotkey(Qt.Key_Down)
        self.controller.execute_command.assert_called_once()

    def test_page_hotkeys_and_text_keys(self):
        self.show()
        turn = Mock()
        self.panel.wheel.turn_page = turn
        self.fake_nav()
        self.hotkey(Qt.Key_PageDown)
        self.hotkey(Qt.Key_PageUp)
        self.assertEqual([c.args for c in turn.call_args_list], [(1,), (-1,)])
        # 键盘事件路径保持原语义：字母、空格与 Ctrl+F 吞掉但不打开其他界面，Tab 等交给 Qt。
        self.assertTrue(self.panel._navigate(Qt.Key_A, "a"))
        self.assertTrue(self.panel._navigate(Qt.Key_Space, " "))
        self.assertTrue(self.panel._navigate(Qt.Key_F, "\x06", Qt.ControlModifier))
        self.assertFalse(self.panel._navigate(Qt.Key_Tab, "\t"))
        self.assertTrue(self.panel.isVisible())
        self.controller.execute_command.assert_not_called()

    def test_native_event_routes_registered_hotkeys_only(self):
        self.show()
        self.fake_nav()
        msg = wintypes.MSG()
        msg.message, msg.wParam = WM_HOTKEY, KEY_ID[Qt.Key_Down]
        handled = self.panel.nativeEvent(b"windows_generic_MSG", sip.voidptr(ctypes.addressof(msg)))
        self.assertEqual(tuple(handled), (True, 0))
        self.assertEqual(self.panel.wheel.hovered, 0)
        msg.wParam = 1001  # 全局快捷键的热键 id：不处理，交给 Qt 默认流程
        handled = self.panel.nativeEvent(b"windows_generic_MSG", sip.voidptr(ctypes.addressof(msg)))
        self.assertFalse(handled[0])
        self.assertEqual(self.panel.wheel.hovered, 0)

    # ------------------------------------------------------------------ 右键菜单
    def test_context_menu_is_a_non_activating_tool_window(self):
        self.show()
        first = self.panel.wheel.items[0].id
        was_favorite = first in self.hub.settings["favorites"]
        seen = {}

        def script(menu, pos):
            flags = menu.windowFlags()
            seen["type"] = int(flags & Qt.WindowType_Mask)
            seen["no_focus"] = bool(flags & Qt.WindowDoesNotAcceptFocus)
            seen["on_top"] = bool(flags & Qt.WindowStaysOnTopHint)
            seen["without_activating"] = menu.testAttribute(Qt.WA_ShowWithoutActivating)
            seen["tracked"] = self.panel._menu is menu and self.panel._menu_open
            favorite = menu.actions()[0]
            # Tool 窗口不会像 Popup 那样选中后自动收起，靠 triggered → close 收起。
            menu.setAttribute(Qt.WA_DontShowOnScreen)
            menu.show()
            favorite.trigger()
            seen["closed"] = not menu.isVisible()
            return favorite

        ScriptedMenu.script = script
        with patch("action_panel.QMenu", ScriptedMenu):
            self.panel._wheel_menu(self.panel.wheel.slot_point(0))
        self.assertEqual(seen["type"], int(Qt.Tool))
        self.assertTrue(seen["no_focus"])
        self.assertTrue(seen["on_top"])
        self.assertTrue(seen["without_activating"])
        self.assertTrue(seen["tracked"])
        self.assertTrue(seen["closed"])
        self.assertIsNone(self.panel._menu)
        self.assertFalse(self.panel._menu_open)
        self.assertNotEqual(first in self.hub.settings["favorites"], was_favorite)  # 所选菜单项照常执行
        # 菜单已打开时不再叠加第二个（例如连续右键）。
        ScriptedMenu.created = 0
        self.panel._menu_open = True
        with patch("action_panel.QMenu", ScriptedMenu):
            self.panel._wheel_menu(self.panel.wheel.slot_point(0))
        self.assertEqual(ScriptedMenu.created, 0)

    def test_navigation_goes_to_menu_while_it_is_open(self):
        self.show()
        self.fake_nav()
        menu = RecordingMenu(self.panel)
        menu.close = Mock()
        turn = Mock()
        self.panel.wheel.turn_page = turn
        self.panel._menu, self.panel._menu_open = menu, True
        for key in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Return):
            self.hotkey(key)
        self.assertTrue(self.panel._navigate(Qt.Key_Enter))
        self.assertEqual(menu.keys, [Qt.Key_Down, Qt.Key_Up, Qt.Key_Return, Qt.Key_Enter])
        for key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_PageDown, Qt.Key_PageUp):
            self.hotkey(key)  # 其余导航键在菜单打开时忽略
        self.assertEqual(len(menu.keys), 4)
        turn.assert_not_called()
        self.assertEqual(self.panel.wheel.hovered, -1)
        self.hotkey(Qt.Key_Escape)  # 只关菜单，轮盘保留
        menu.close.assert_called_once()
        self.assertTrue(self.panel.isVisible())
        self.controller.execute_command.assert_not_called()
        self.assertEqual(self.native.restores, [])

    def test_present_and_hide_close_an_open_menu(self):
        menu = Mock()
        self.panel._menu, self.panel._menu_open = menu, True
        self.show()
        menu.close.assert_called_once()
        self.fake_nav()
        self.panel.hide()
        self.assertEqual(menu.close.call_count, 2)
        self.assertFalse(self.panel.navigation_active)

    def test_menu_helpers_tolerate_missing_or_deleted_menu(self):
        self.panel.close_menu()  # 没有菜单时什么也不做
        self.assertFalse(self.panel.menu_contains(QPoint(0, 0)))
        menu = QMenu(self.panel)
        menu.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        menu.addAction("测试")
        menu.setGeometry(QRect(500, 500, 160, 80))
        menu.show()
        self.panel._menu, self.panel._menu_open = menu, True
        inside = menu.frameGeometry().center()
        outside = menu.frameGeometry().bottomRight() + QPoint(40, 40)
        self.assertTrue(self.panel.menu_contains(inside))
        self.assertFalse(self.panel.menu_contains(outside))
        self.panel._menu_open = False
        self.assertFalse(self.panel.menu_contains(inside))  # 菜单已收起
        self.panel._menu_open = True
        self.panel.close_menu()
        self.assertFalse(menu.isVisible())
        self.assertFalse(self.panel.menu_contains(inside))
        sip.delete(menu)
        self.assertFalse(self.panel.menu_contains(inside))  # 已删除的菜单不抛异常
        self.panel.close_menu()
        self.assertIsNone(self.panel._menu)

    def test_click_filter_while_menu_open(self):
        panel, menu = self.panel, Mock()
        f = panel._filter_menu_click
        # 左键：按下只关菜单，配对的松开一并吞掉，之后的点击照常。
        panel._menu, panel._menu_open = menu, True
        self.assertTrue(f(QEvent.MouseMove, self.mouse(QEvent.MouseMove, Qt.NoButton)))
        self.assertTrue(f(QEvent.MouseButtonPress, self.mouse(QEvent.MouseButtonPress, Qt.LeftButton)))
        menu.close.assert_called_once()
        panel._menu, panel._menu_open = None, False  # exec_ 返回后的复位
        self.assertFalse(f(QEvent.MouseMove, self.mouse(QEvent.MouseMove, Qt.NoButton)))
        self.assertTrue(f(QEvent.MouseButtonRelease, self.mouse(QEvent.MouseButtonRelease, Qt.LeftButton)))
        self.assertFalse(f(QEvent.MouseButtonRelease, self.mouse(QEvent.MouseButtonRelease, Qt.LeftButton)))
        # 右键：松开后紧跟的 ContextMenu 也吞掉，且只吞一次。
        panel._menu, panel._menu_open = menu, True
        self.assertTrue(f(QEvent.MouseButtonPress, self.mouse(QEvent.MouseButtonPress, Qt.RightButton)))
        panel._menu, panel._menu_open = None, False
        self.assertFalse(f(QEvent.MouseButtonRelease, self.mouse(QEvent.MouseButtonRelease, Qt.LeftButton)))
        self.assertTrue(f(QEvent.MouseButtonRelease, self.mouse(QEvent.MouseButtonRelease, Qt.RightButton)))
        context = QContextMenuEvent(QContextMenuEvent.Mouse, QPoint(5, 5))
        self.assertTrue(f(QEvent.ContextMenu, context))
        self.assertFalse(f(QEvent.ContextMenu, context))
        # 双击同样只关菜单；菜单没打开时的按下会清掉残留标记。
        panel._menu, panel._menu_open = menu, True
        self.assertTrue(f(QEvent.MouseButtonDblClick, self.mouse(QEvent.MouseButtonDblClick, Qt.LeftButton)))
        panel._menu, panel._menu_open = None, False
        self.assertFalse(f(QEvent.MouseButtonPress, self.mouse(QEvent.MouseButtonPress, Qt.LeftButton)))
        self.assertFalse(f(QEvent.MouseButtonRelease, self.mouse(QEvent.MouseButtonRelease, Qt.LeftButton)))
        self.assertEqual(menu.close.call_count, 3)

    def test_wheel_click_while_menu_open_does_not_run_action(self):
        self.show()
        target = self.panel.wheel.slot_point(0)
        menu = Mock()
        self.panel._menu, self.panel._menu_open = menu, True
        QTest.mousePress(self.panel.wheel, Qt.LeftButton, pos=target)
        menu.close.assert_called_once()
        self.panel._menu, self.panel._menu_open = None, False
        QTest.mouseRelease(self.panel.wheel, Qt.LeftButton, pos=target)
        self.controller.execute_command.assert_not_called()
        self.assertTrue(self.panel.isVisible())
        QTest.mouseClick(self.panel.wheel, Qt.LeftButton, pos=target)
        self.controller.execute_command.assert_called_once_with("capture")

    # ------------------------------------------------------------------ hub：前台守卫与鼠标
    def test_foreground_guard_grace_then_dismiss(self):
        self.show()
        self.hub._native_panel = lambda: True
        self.assertEqual(self.hub._present_foreground, 101)
        self.native.current = 555  # 唤出瞬间切到来源程序的子窗口只更新基准。
        with patch.object(self.native, 'shares_root_owner', return_value=True):
            self.hub._guard_foreground()
        self.assertTrue(self.panel.isVisible())
        self.assertEqual(self.hub._present_foreground, 555)
        self.hub._present_at -= 10  # 宽限期已过
        self.native.current = 0  # 切换过程中前台可能短暂为空
        self.hub._guard_foreground()
        self.native.current = 101  # 回到来源窗口不算离开
        self.hub._guard_foreground()
        self.assertTrue(self.panel.isVisible())
        menu = Mock()
        menu.effectiveWinId.return_value = 0x999
        self.panel._menu = menu
        self.native.current = 0x999  # 右键菜单自身
        self.hub._guard_foreground()
        self.assertTrue(self.panel.isVisible())
        self.panel._menu = None
        self.native.current = 777  # 切到其他程序：收起，且不把来源窗口抢回前台
        self.hub._guard_foreground()
        self.assertFalse(self.panel.isVisible())
        self.assertEqual(self.native.restores, [])

    def test_foreground_guard_does_not_extend_grace_to_another_app(self):
        self.show()
        self.native.window = WindowContext(777, 23456, 'unity.exe', '新场景')
        self.native.current = self.native.window.hwnd
        with patch.object(self.hub, '_native_panel', return_value=True):
            self.hub.run('capture')  # 动作到得比前台变化通知还早，也应先检查。
        self.assertFalse(self.panel.isVisible())
        self.controller.execute_command.assert_not_called()
        self.assertEqual(self.native.restores, [])

    def test_foreground_switch_during_preparation_does_not_become_the_opening_window(self):
        def switch_window():
            self.native.current = 777
            return False

        with patch.object(self.hub, '_native_panel', return_value=True), \
                patch.object(self.hub, '_check_selection_visibility', side_effect=switch_window):
            self.hub.show(point=QPoint(200, 200))
            self.hub._guard_foreground()
        self.assertFalse(self.panel.isVisible())
        self.assertEqual(self.native.restores, [])

    def test_same_process_independent_windows_do_not_share_an_owner(self):
        native = WindowsInput()
        source = WindowContext(101, 17, 'explorer.exe')
        with patch.object(native, 'valid', return_value=True), patch.object(native, 'pid', return_value=17), \
                patch.object(native.user, 'GetAncestor', side_effect=lambda h, _: {101: 101, 202: 101, 303: 303}[h]):
            self.assertTrue(native.shares_root_owner(source, 202))
            self.assertFalse(native.shares_root_owner(source, 303))

    def test_foreground_guard_pauses_navigation_while_busy(self):
        self.show()
        self.hub._native_panel = lambda: True
        self.hub._present_at -= 10
        self.panel.set_navigation = Mock()
        self.panel.busy = True
        self.native.current = 777
        self.hub._guard_foreground()
        self.hub._guard_foreground()
        self.assertTrue(self.panel.isVisible())  # 忙碌时不收起，只暂停导航热键
        self.panel.set_navigation.assert_called_once_with(False)
        self.assertTrue(self.hub._nav_paused)
        self.native.current = 101
        self.hub._guard_foreground()
        self.assertEqual(self.panel.set_navigation.call_args_list[-1].args, (True,))
        self.assertFalse(self.hub._nav_paused)

    def test_foreground_guard_skips_non_native_panel(self):
        self.show()
        self.hub._present_at -= 10
        self.native.current = 777
        self.hub._guard_foreground()  # 测试面板不是原生窗口：不做守卫
        self.assertTrue(self.panel.isVisible())

    def test_mouse_reopen_elsewhere_closes_menu_first(self):
        self.show()
        order = []
        self.panel.close_menu = Mock(side_effect=lambda: order.append(self.panel.isVisible()))
        self.hub._mouse_open(self.native.window, (640, 480))
        self.assertTrue(order)
        self.assertTrue(order[0])  # 先关菜单，再隐藏旧轮盘
        self.assertTrue(self.panel.isVisible())
        self.assertEqual(self.panel._opening_point, QPoint(640, 480))

    def test_outside_click_with_menu_open(self):
        self.show()
        panel = self.panel
        panel._menu_open = True
        panel.close_menu = Mock()
        panel.menu_contains = Mock(return_value=True)
        self.hub._outside_clicked((5, 5))  # 点在菜单上：交给菜单
        panel.close_menu.assert_not_called()
        self.assertTrue(panel.isVisible())
        panel.menu_contains.return_value = False
        center = panel.wheel.mapToGlobal(panel.wheel.rect().center())
        self.hub._outside_clicked((center.x(), center.y()))  # 点在轮盘上：由面板的事件过滤器处理
        panel.close_menu.assert_not_called()
        far = (center.x() + 2000, center.y() + 2000)
        panel.busy = True
        self.hub._outside_clicked(far)  # 忙碌时只关菜单
        panel.close_menu.assert_called_once()
        self.assertTrue(panel.isVisible())
        panel.busy = False
        self.hub._outside_clicked(far)  # 两者之外：关菜单并收起轮盘，不抢回前台
        self.assertFalse(panel.isVisible())
        self.assertEqual(self.native.restores, [])

    # ------------------------------------------------------------------ 滚轮转交
    def test_forwarded_wheel_turns_pages_like_wheel_event(self):
        self.show()
        turn = Mock()
        self.panel.wheel.turn_page = turn
        self.hub.mouse.wheel(120)  # 钩子回调 → wheelForwarded 信号 → _wheel_forwarded
        turn.assert_called_once_with(-1)
        turn.reset_mock()
        self.hub._wheel_forwarded(-120)
        turn.assert_called_once_with(1)
        turn.reset_mock()
        # 与轮盘自身的 wheelEvent 方向一致。
        event = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(), QPoint(0, 120), Qt.NoButton,
                            Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(self.panel.wheel, event)
        turn.assert_called_once_with(-1)
        turn.reset_mock()
        self.hub._wheel_forwarded(0)
        self.panel._menu_open = True
        self.hub._wheel_forwarded(120)
        self.panel._menu_open = False
        self.panel.busy = True
        self.hub._wheel_forwarded(120)
        self.panel.busy = False
        self.panel.hide()
        self.hub._wheel_forwarded(120)
        turn.assert_not_called()

    def test_wheel_target_follows_system_wheel_routing(self):
        self.assertEqual(self.hub._wheel_target(), 0)  # 测试面板不是原生窗口
        self.hub._native_panel = lambda: True
        hwnd = int(self.panel.winId())
        for routing, expected in ((2, 0), (0, hwnd), (1, hwnd), (None, hwnd)):
            self.native.wheel_routing = lambda value=routing: value
            self.assertEqual(self.hub._wheel_target(), expected, routing)
        self.native.wheel_routing = Mock(side_effect=OSError)
        self.assertEqual(self.hub._wheel_target(), hwnd)
        self.native.wheel_routing = lambda: 0
        self.show()
        self.assertEqual(self.hub.mouse.wheel_target, hwnd)
        self.panel.dismiss(False)
        self.assertEqual(self.hub.mouse.wheel_target, 0)

    # ------------------------------------------------------------------ 诊断日志
    def test_first_presents_log_source_and_foreground_at_info(self):
        self.hub._native_panel = lambda: True
        self.native.window_class = lambda hwnd: "LWJGL"
        self.native.covers_monitor = lambda hwnd: True
        with self.assertLogs("action_hub", level="DEBUG") as captured:
            for _ in range(ActionHub.PRESENT_INFO_LOGS + 1):
                self.show()
                self.panel.dismiss(False)
                APP.processEvents()
        records = [r for r in captured.records if r.getMessage().startswith("轮盘唤出：")]
        self.assertEqual([r.levelno for r in records],
                         [logging.INFO] * ActionHub.PRESENT_INFO_LOGS + [logging.DEBUG])
        message = records[0].getMessage()
        for part in ("photoshop.exe", "LWJGL", "铺满显示器：是", "0x65", "未变"):
            self.assertIn(part, message)


@unittest.skipUnless(native_windows_available(), "需要真实的 Windows 平台插件")
class RealWindowFocusTests(unittest.TestCase):
    """真实窗口：弹出不激活、带 WS_EX_NOACTIVATE，导航热键经 WM_HOTKEY 送到轮盘。"""

    def setUp(self):
        self.enterContext(patch.object(QApplication, "clipboard", return_value=IsolatedClipboard()))
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.native = FakeNative()
        self.controller = SimpleNamespace(config=self.config, active_overlay=None,
            execute_command=Mock(), open_settings=Mock(), hud_toast=SimpleNamespace(show_toast=Mock()),
            pin_from_file=Mock(return_value=True), create_pin_window=Mock(),
            search=SimpleNamespace(gesture=SimpleNamespace(middle_enabled=True), show=Mock()))
        self.hub = ActionHub(self.controller, start=False, native=self.native)
        self.panel = self.hub.panel
        self.user32 = win32()

    def tearDown(self):
        self.panel._nav.release()  # 无论测试结果如何都把导航键还给系统
        self.panel.hide()
        self.hub.close()
        self.hub.worker._pool.shutdown(wait=True)
        self.panel.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def present(self):
        self.hub.show(point=QPoint(320, 320))
        wait_until(lambda: not self.panel._presenting)
        return int(self.panel.winId())

    def test_present_keeps_foreground_and_hotkeys_reach_panel(self):
        hwnd = self.present()
        self.assertTrue(int(self.user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & WS_EX_NOACTIVATE)
        self.assertNotEqual(int(self.user32.GetForegroundWindow() or 0), hwnd)
        self.assertIsNot(QApplication.activeWindow(), self.panel)
        self.assertTrue(self.panel.navigation_active)
        self.assertEqual(self.panel._nav.hwnd, hwnd)
        registered = {key: hotkey_id for hotkey_id, key in self.panel._nav._registered.items()}
        if Qt.Key_Down not in registered or Qt.Key_Escape not in registered:
            self.skipTest("导航键被其他程序占用")
        self.assertTrue(self.user32.PostMessageW(hwnd, WM_HOTKEY, registered[Qt.Key_Down], 0x00280000))
        wait_until(lambda: self.panel.wheel.hovered == 0)
        self.assertTrue(self.user32.PostMessageW(hwnd, WM_HOTKEY, registered[Qt.Key_Escape], 0x001B0000))
        wait_until(lambda: not self.panel.isVisible())
        self.assertFalse(self.panel.navigation_active)
        self.assertEqual(self.native.restores[-1], 101)

    def test_context_menu_window_gets_no_activate_style(self):
        self.present()
        seen = {}

        def script(menu, pos):
            seen["style"] = int(self.user32.GetWindowLongPtrW(int(menu.winId()), GWL_EXSTYLE))
            return None

        ScriptedMenu.script = script
        with patch("action_panel.QMenu", ScriptedMenu):
            self.panel._wheel_menu(self.panel.wheel.slot_point(0))
        self.assertTrue(seen["style"] & WS_EX_NOACTIVATE)
        self.assertTrue(self.panel.isVisible())
        self.assertFalse(self.panel._menu_open)


class HostWheelTests(unittest.TestCase):
    """独立钩子进程：系统把滚轮发给焦点窗口时，落在轮盘上的滚轮转交主进程。"""
    TARGET = 0x4242

    def setUp(self):
        input_hook_host._bind()
        self.host = input_hook_host.HookHost(os.getpid(), r"\\.\pipe\unused", b"k", main_pid=1234)
        self.host._snapshot = lambda: (0x10, 999, "notepad.exe", "记事本")
        self.host._modifiers_down = lambda: False
        self.host.replay_right = lambda: None
        self.under = self.TARGET
        self.points = []

        def window_from_point(point):
            self.points.append((point.x, point.y))
            return 0x7777

        self.enterContext(patch.object(input_hook_host.user32, "WindowFromPoint", window_from_point))
        self.enterContext(patch.object(input_hook_host.user32, "GetAncestor",
                                       lambda hwnd, flag: self.under if (hwnd, flag) == (0x7777, 2) else 0))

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
        base = {"enabled": True, "panel_visible": True, "wheel_target": self.TARGET, "settings": settings}
        base.update(panel)
        self.host.state = {"main_pid": 1234, "panel": base}

    def test_wheel_over_panel_is_forwarded_and_swallowed(self):
        self.state()
        self.assertTrue(self.mouse(0x20A, x=300, y=200, data=120 << 16))
        self.assertTrue(self.mouse(0x20A, data=0xFF88 << 16, flags=1))  # 合成输入同样转交
        self.assertEqual(self.drain(), [("wheel", 120), ("wheel", -120)])
        self.assertEqual(self.points[0], (300, 200))

    def test_wheel_passes_through_when_not_targeted(self):
        self.state(wheel_target=0)  # 系统已把滚轮发给鼠标下的窗口
        self.assertFalse(self.mouse(0x20A, data=120 << 16))
        self.state(panel_visible=False)
        self.assertFalse(self.mouse(0x20A, data=120 << 16))
        self.state()
        self.under = 0x9999  # 鼠标下是别的窗口
        self.assertFalse(self.mouse(0x20A, data=120 << 16))
        self.under = self.TARGET
        self.assertFalse(self.mouse(0x20E, data=120 << 16))  # 水平滚轮不转交
        self.assertEqual(self.drain(), [])


class ClientWheelTests(unittest.TestCase):
    """主进程桥接：轮盘窗口句柄同步给钩子进程，转交来的滚轮送到 PanelMouseHook.wheel。"""

    @staticmethod
    def hook(wheel=None):
        hook = PanelMouseHook(Mock(), Mock(), Mock(), Mock(), wheel=wheel or Mock())
        hook.settings = {"mouse_button": "x1", "right_drag": True, "drag_distance": 24,
                         "drag_exclude": ["blender.exe"]}
        return hook

    def test_state_carries_wheel_target(self):
        bridge = input_hook_client.InputHookBridge(main_pid=42)
        hook = self.hook()
        with bridge.lock:
            bridge.consumers["panel"] = hook
        self.assertEqual(bridge.build_state()["panel"]["wheel_target"], 0)
        hook.wheel_target = 0x1234
        self.assertEqual(bridge.build_state()["panel"]["wheel_target"], 0x1234)

    def test_wheel_event_reaches_panel_callback(self):
        wheel = Mock()
        bridge = input_hook_client.InputHookBridge()
        hook = self.hook(wheel)
        with bridge.lock:
            bridge.consumers["panel"] = hook
        bridge._handle(("wheel", -120))
        wheel.assert_called_once_with(-120)

    def test_wheel_target_change_is_synced_once(self):
        hook = self.hook()
        pushes = []
        hook._bridge = SimpleNamespace(push_state=lambda: pushes.append(hook.wheel_target))
        hook.wheel_target = 0x55
        hook.wheel_target = 0x55
        hook.wheel_target = None
        self.assertEqual(pushes, [0x55, 0])


if __name__ == "__main__":
    unittest.main()
