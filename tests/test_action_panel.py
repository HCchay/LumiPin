"""动作台：隐藏 Qt 窗口、虚拟前台输入和真实只读 Win32 ABI 检查，不触碰用户窗口。"""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import ctypes
import json
import statistics
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from PyQt5.QtCore import Qt, QPoint, QPointF, QRect, QMimeData, QUrl, QEvent, QEasingCurve
from PyQt5.QtGui import QImage, QColor, QMouseEvent
from PyQt5.QtWidgets import QApplication, QWidget, QPushButton
from PyQt5.QtTest import QTest
from config_manager import ConfigManager
from action_context import WindowContext, ActionContext, SelectionCapture, WindowsInput, INPUT, parse_shortcut
from action_registry import ActionRegistry, DEFAULT_ACTION_SETTINGS, EXECUTABLES
from action_registry import PENDING_SELECTION, SelectionTraits, selection_allows
from action_mouse import MouseGesture, PanelMouseHook
from action_hub import ActionHub, classify_selection
from action_settings import ActionSettingsPage
from task_control import check_cancelled, TaskCancelled
import ui_theme

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)
GENERAL_ACTION_COUNT = len(ActionRegistry().applicable("general"))
OUTPUT = Path(os.environ.get("LUMIPIN_ACTION_ARTIFACTS", str(Path(tempfile.gettempdir()) / "LumiPin-action-checks")))
OUTPUT.mkdir(parents=True, exist_ok=True)

class IsolatedClipboard:
    """不使用系统剪贴板，避免测试覆盖用户内容或受其他进程剪贴板锁影响。"""
    def __init__(self):
        self.mime = QMimeData()

    def mimeData(self):
        return self.mime

    def setMimeData(self, mime):
        self.mime = mime

    def setText(self, text):
        self.mime = QMimeData()
        self.mime.setText(text)

    def text(self):
        return self.mime.text()

    def image(self):
        value = self.mime.imageData()
        return value if isinstance(value, QImage) else QImage()

    def setImage(self, image):
        self.mime = QMimeData()
        self.mime.setImageData(image)


def wait_until(check, timeout=4):
    end = time.monotonic() + timeout
    while not check() and time.monotonic() < end:
        QTest.qWait(10)
    if not check():
        raise AssertionError("等待动作超时")
    APP.processEvents()


class FakeNative:
    def __init__(self):
        self.window = WindowContext(101, 12345, "photoshop.exe", "测试文档")
        self.current = self.window.hwnd
        self.exists = True
        self.allow_restore = True
        self.mods = False
        self.sent = []
        self.restores = []
        self.sequence = 1
        self.owner = self.window.pid
        self.copy_text = "选中的文字"
        self.copy_files = ()
        self.copy_changes = True
        self.explorer_tab = 0

    def active_explorer_tab(self, hwnd):
        return self.explorer_tab

    def snapshot(self):
        return self.window

    def valid(self, window):
        return self.exists and window.hwnd == self.window.hwnd and window.pid == self.window.pid

    def foreground(self):
        return self.current

    def shares_root_owner(self, window, hwnd):
        return self.valid(window) and window.hwnd == hwnd

    def restore(self, window):
        self.restores.append(window.hwnd)
        if self.valid(window) and self.allow_restore:
            self.current = window.hwnd
            return True
        return False

    def modifiers_down(self):
        return self.mods

    def send_shortcut(self, window, keys):
        if not self.valid(window) or self.current != window.hwnd:
            raise ValueError("测试焦点丢失")
        self.sent.append((window.hwnd, keys))
        if keys == "Ctrl+C" and self.copy_changes:
            mime = QMimeData()
            if self.copy_files:
                mime.setUrls([QUrl.fromLocalFile(p) for p in self.copy_files])
            else:
                mime.setText(self.copy_text)
            QApplication.clipboard().setMimeData(mime)
            self.sequence += 1

    def clipboard_sequence(self):
        return self.sequence

    def clipboard_owner_pid(self):
        return self.owner


class MouseTests(unittest.TestCase):
    def setUp(self):
        self.g = MouseGesture()
        self.settings = dict(DEFAULT_ACTION_SETTINGS)
        # 右键拖动默认关闭；这里显式开启，继续覆盖拖动手势本身的逻辑。
        self.settings["right_drag"] = True

    def test_right_drag_is_off_by_default_and_right_click_passes_through(self):
        defaults = dict(DEFAULT_ACTION_SETTINGS)
        self.assertFalse(defaults["right_drag"])
        self.assertEqual(self.g.feed("right_down", (100, 100), "x1", defaults), (False, []))
        self.assertEqual(self.g.feed("move", (160, 100), "x1", defaults), (False, []))

    def feed(self, event, point=(100, 100), button="x1", **kwargs):
        return self.g.feed(event, point, button, self.settings, **kwargs)

    def test_side_key_is_immediate_and_both_edges_are_consumed(self):
        self.assertEqual(self.feed("side_down"), (True, ["open"]))
        self.assertEqual(self.feed("side_up"), (True, ["release"]))
        self.assertEqual(self.feed("side_down", button="x2"), (False, []))

    def test_disabled_mouse_and_inactive_key_pass_through(self):
        self.assertEqual(self.feed("side_down", allowed=False), (False, []))
        self.settings["mouse_button"] = "none"
        self.assertEqual(self.feed("side_down"), (False, []))
        self.assertEqual(self.feed("right_down", drag_allowed=False), (False, []))

    def test_right_click_is_replayed_once_without_opening_panel(self):
        self.assertEqual(self.feed("right_down"), (True, []))
        self.assertEqual(self.feed("move", (105, 108)), (False, []))
        self.assertEqual(self.feed("right_up"), (True, ["replay_right"]))
        self.assertEqual(self.feed("right_up"), (False, []))

    def test_right_drag_opens_before_release_and_never_replays_context_menu(self):
        self.feed("right_down")
        self.assertEqual(self.feed("move", (124, 100)), (False, ["open"]))
        self.assertEqual(self.feed("move", (160, 100)), (False, []))
        self.assertEqual(self.feed("right_up", (160, 100)), (True, ["release"]))

    def test_disabling_during_press_still_consumes_matching_release(self):
        self.feed("side_down")
        self.settings["mouse_button"] = "none"
        self.assertEqual(self.feed("side_up", allowed=False), (True, ["release"]))
        self.feed("right_down")
        self.assertEqual(self.feed("move", (160, 100), allowed=False), (False, []))
        self.assertEqual(self.feed("right_up", allowed=False), (True, ["replay_right"]))

    def test_native_hook_can_install_and_shutdown_without_intercepting_input(self):
        errors = []
        hook = PanelMouseHook(lambda *args: None, lambda *args: None, errors.append)
        hook.enabled = False
        hook.start()
        try:
            self.assertTrue(hook.ready.wait(2))
            self.assertEqual(errors, [])
        finally:
            hook.stop()
            hook.thread.join(2)
        self.assertFalse(hook.thread.is_alive())

    def test_win32_abi_and_invalid_window_fail_closed(self):
        self.assertEqual(ctypes.sizeof(INPUT), 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
        native = WindowsInput()
        self.assertFalse(native.restore(WindowContext()))
        with self.assertRaises(ValueError):
            native.send_shortcut(WindowContext(), "Ctrl+S")
        self.assertEqual(parse_shortcut("Shift+Ctrl+Q"), [0x10, 0x11, ord("Q")])
        with self.assertRaises(ValueError):
            parse_shortcut("Ctrl+BadKey")
        from win_utils import VK_MAP
        self.assertEqual(VK_MAP["F24"], parse_shortcut("F24")[-1])
        releases = []
        def partial_send(count, events, size):
            releases.append([(events[i].keyboard.vk, events[i].keyboard.flags) for i in range(count)])
            return 1 if len(releases) == 1 else count
        with patch.object(native, "valid", return_value=True), \
                patch.object(native, "foreground", return_value=101), \
                patch.object(native, "modifiers_down", return_value=False), \
                patch.object(native.user, "SendInput", side_effect=partial_send):
            with self.assertRaises(ValueError):
                native.send_shortcut(WindowContext(101, 1), "Ctrl+S")
        self.assertEqual(releases[1], [(ord("S"), 2), (0x11, 2)])


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(QApplication, "clipboard", return_value=IsolatedClipboard()))
        self.native = FakeNative()
        self.capture = SelectionCapture(self.native)
        self.results, self.errors = [], []
        self.capture.ready.connect(self.results.append)
        self.capture.failed.connect(self.errors.append)
        QApplication.clipboard().setText("原剪贴板")

    def tearDown(self):
        self.capture.close()
        if self.capture.file_task:
            self.capture.file_task._pool.shutdown(wait=True)

    def test_selected_text_is_returned_and_original_clipboard_restored(self):
        self.capture.start(self.native.window, "selection_text")
        self.assertEqual(self.results[0].text, "选中的文字")
        self.assertEqual(self.results[0].source, "selection")
        self.assertEqual(QApplication.clipboard().text(), "原剪贴板")

    def test_file_selection_preserves_unicode_paths(self):
        self.native.copy_files = (r"C:\素材\角色 图.png", r"C:\素材\背景.png")
        self.capture.start(self.native.window, "selection_files")
        self.assertEqual(self.results[0].files, self.native.copy_files)
        self.assertEqual(QApplication.clipboard().text(), "原剪贴板")

    def test_feishu_delayed_text_from_same_app_helper_is_accepted(self):
        self.native.window = WindowContext(101, 12345, 'feishu.exe', '飞书')
        self.native.copy_changes = False
        self.native.clipboard_belongs_to = Mock(return_value=True)
        self.capture.start(self.native.window, 'selection_optional_text')
        self.native.owner = 23456
        self.native.sequence += 1
        QApplication.clipboard().setText('')
        self.capture._poll()
        self.assertTrue(self.capture.active)
        self.assertFalse(self.results)
        QApplication.clipboard().setText('event 168')
        self.capture._poll()
        self.assertEqual(self.results[0].text, 'event 168')
        self.assertEqual(QApplication.clipboard().text(), '原剪贴板')

    def test_feishu_process_family_does_not_trust_other_instances_or_programs(self):
        from process_family import same_app_family
        tree = {10:(1,'feishu.exe'), 11:(10,'feishu.exe'), 12:(10,'feishu.exe'),
                20:(1,'feishu.exe'), 21:(20,'feishu.exe'), 30:(10,'other.exe')}
        self.assertTrue(same_app_family(11, 12, 'feishu.exe', tree))
        self.assertFalse(same_app_family(11, 21, 'feishu.exe', tree))
        self.assertFalse(same_app_family(11, 30, 'feishu.exe', tree))
        native = WindowsInput()
        window = WindowContext(101, 11, 'feishu.exe')
        with patch.object(native, 'clipboard_owner_pid', return_value=12), \
                patch.object(native, '_process_image', side_effect=['c:/feishu/feishu.exe','c:/fake/feishu.exe']):
            self.assertFalse(native.clipboard_belongs_to(window))
        with patch.object(native, 'clipboard_owner_pid', return_value=12), \
                patch.object(native, '_process_image', return_value='c:/feishu/feishu.exe'), \
                patch('process_family.process_snapshot', return_value=tree):
            self.assertTrue(native.clipboard_belongs_to(window))

    def test_explorer_selection_reads_all_file_types_without_copy_or_image_decode(self):
        paths = (r"C:\素材\角色 图.png", r"C:\素材\说明.pdf", r"C:\素材\无扩展名", r"C:\素材\目录")
        self.native.selected_files = Mock(return_value=paths)
        self.capture.start(self.native.window, "selection_files")
        wait_until(lambda: bool(self.results))
        self.assertEqual(self.results[0].files, paths)
        self.assertEqual(self.native.sent, [])
        self.assertEqual(QApplication.clipboard().text(), "原剪贴板")

    def test_explorer_reader_filters_by_source_window_not_extension(self):
        native = WindowsInput()
        window = WindowContext(101, 12345, "explorer.exe", "文件夹")
        paths = (r"C:\素材\角色.png", r"C:\素材\文件.zip", r"C:\素材\目录")
        items = SimpleNamespace(Count=len(paths), Item=lambda i: SimpleNamespace(Path=paths[i], IsFileSystem=True))
        view = SimpleNamespace(HWND=101, Document=SimpleNamespace(SelectedItems=lambda: items))
        other = SimpleNamespace(HWND=999, Document=SimpleNamespace(SelectedItems=Mock(side_effect=AssertionError('其他窗口'))))
        with patch.object(native, 'valid', return_value=True), \
                patch('win32com.client.Dispatch', return_value=SimpleNamespace(Windows=lambda: [other, view])):
            self.assertEqual(native.selected_files(window, threading.Event()), paths)
        with patch.object(native, 'valid', return_value=True), \
                patch('win32com.client.Dispatch', return_value=SimpleNamespace(Windows=lambda: [view, view])):
            self.assertIsNone(native.selected_files(window, threading.Event()))

    def test_explorer_reader_picks_visible_tab_and_skips_stale_views(self):
        import pythoncom
        native = WindowsInput()
        window = WindowContext(101, 12345, 'explorer.exe', '文件夹')
        def tab(paths, tab_hwnd, hook=None):
            def item(index):
                if hook:
                    hook()
                return SimpleNamespace(Path=paths[index], IsFileSystem=True)
            items = SimpleNamespace(Count=len(paths), Item=item)
            oleobj = Mock()
            oleobj.QueryInterface.return_value.QueryService.return_value.GetWindow.return_value = tab_hwnd
            return SimpleNamespace(HWND=101, _oleobj_=oleobj, Document=SimpleNamespace(SelectedItems=lambda: items))
        class Stale:
            @property
            def HWND(self):
                raise pythoncom.com_error(-2147023174, 'stale', None, None)
        first, second = tab((r'C:\素材\第一个标签.png',), 444), tab((r'C:\素材\角色.spine',), 555)
        def read(views, active=0):
            with patch.object(native, 'valid', return_value=True), \
                    patch('win32com.client.Dispatch', return_value=SimpleNamespace(Windows=lambda: views)), \
                    patch.object(native, 'active_explorer_tab', return_value=active):
                return native.selected_files(window, threading.Event())
        # Win11 多标签共用一个顶层窗口：只读取当前可见标签的选区；认不准时返回 None，交给复制兜底。
        self.assertEqual(read([Stale(), first, second], 555), (r'C:\素材\角色.spine',))
        self.assertIsNone(read([first, second], 0))
        self.assertIsNone(read([first, second], 999))
        self.assertIsNone(read([first], 555))  # COM 暂时只列出了另一标签的残留视图。
        self.assertEqual(read([second], 555), (r'C:\素材\角色.spine',))
        switched = tab((r'C:\素材\旧标签.png',), 444, hook=lambda: setattr(active, 'hwnd', 555))
        active = SimpleNamespace(hwnd=444)
        with patch.object(native, 'valid', return_value=True), \
                patch('win32com.client.Dispatch', return_value=SimpleNamespace(Windows=lambda: [switched, second])), \
                patch.object(native, 'active_explorer_tab', side_effect=lambda hwnd: active.hwnd):
            self.assertIsNone(native.selected_files(window, threading.Event()))
        # 已关闭窗口的残留条目读取 HWND 会报错，跳过后不影响单标签读取。
        self.assertEqual(read([Stale(), first]), (r'C:\素材\第一个标签.png',))
        self.assertEqual(native.active_explorer_tab(0), 0)
        self.assertIsInstance(native.active_explorer_tab(ctypes.windll.user32.GetDesktopWindow()), int)
        # 读取中途取消：抛出 TaskCancelled，COM 只反初始化一次。
        cancel = threading.Event()
        pending = tab((r'C:\素材\a.png', r'C:\素材\b.png'), 444, hook=cancel.set)
        with patch.object(native, 'valid', return_value=True), \
                patch('win32com.client.Dispatch', return_value=SimpleNamespace(Windows=lambda: [pending])), \
                patch('pythoncom.CoUninitialize', wraps=pythoncom.CoUninitialize) as release:
            with self.assertRaises(TaskCancelled):
                native.selected_files(window, cancel)
            release.assert_called_once()

    def test_selection_prewarm_only_creates_shell_object(self):
        import pythoncom
        native = WindowsInput()
        with patch('win32com.client.Dispatch', return_value=Mock(spec=[])) as dispatch, \
                patch('pythoncom.CoUninitialize', wraps=pythoncom.CoUninitialize) as release:
            self.assertIsNone(native.prewarm_selection())
        # 只创建一次 Shell 对象（不枚举窗口、不读取选区），COM 初始化与反初始化成对。
        dispatch.assert_called_once_with('Shell.Application')
        release.assert_called_once_with()

    def test_file_copy_fallback_waits_for_urls_and_does_not_decode_image(self):
        self.native.selected_files = Mock(return_value=None)
        self.native.copy_changes = False
        self.capture.start(self.native.window, "selection_files")
        wait_until(lambda: self.capture.sent)
        self.native.sequence += 1
        QApplication.clipboard().setText('')
        self.capture._poll()
        self.assertTrue(self.capture.active)
        self.assertFalse(self.errors)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(r"C:\素材\角色.png")])
        mime.setImageData(QImage(10, 10, QImage.Format_RGB32))
        QApplication.clipboard().setMimeData(mime)
        with patch.object(QApplication.clipboard(), 'image', side_effect=AssertionError('文件路径不解码图片')):
            self.capture._poll()
        self.assertEqual(self.results[0].files, (r"C:\素材\角色.png",))

    def test_file_read_does_not_use_empty_or_stale_selection(self):
        gate = threading.Event()
        self.native.selected_files = lambda window, cancel: (gate.wait(2), (r'C:\stale.png',))[1]
        self.capture.start(self.native.window, 'selection_files')
        self.native.current = 999
        gate.set()
        wait_until(lambda: bool(self.errors))
        self.assertFalse(self.results)
        self.assertFalse(self.native.sent)
        self.native.current = 101
        self.native.selected_files = Mock(return_value=())
        self.capture.start(self.native.window, 'selection_files')
        wait_until(lambda: not self.capture.active)
        self.assertFalse(self.results)
        self.assertFalse(self.native.sent)

    def test_explorer_tab_switch_cancels_delayed_file_selection_and_fallback(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        for kind, response in (
            ('selection_files', (r'C:\标签一\previous.png',)),
            ('selection_optional_files', None),
        ):
            with self.subTest(kind=kind):
                self.results.clear()
                self.errors.clear()
                self.native.sent.clear()
                self.native.explorer_tab = 444
                started, release = threading.Event(), threading.Event()

                def read(window, cancel):
                    started.set()
                    release.wait(2)
                    return response

                self.native.selected_files = read
                self.capture.start(self.native.window, kind)
                try:
                    wait_until(started.is_set)
                    self.native.explorer_tab = 555
                finally:
                    release.set()
                wait_until(lambda: bool(self.results or self.errors or self.native.sent))
                self.assertFalse(self.results)
                self.assertFalse(self.native.sent)
                self.assertEqual(QApplication.clipboard().text(), '原剪贴板')
                self.assertIn('标签页已切换', self.errors[0])

    def test_explorer_tab_switch_during_clipboard_fallback_ignores_the_new_copy(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.explorer_tab = 444
        self.native.selected_files = Mock(return_value=None)
        self.native.copy_changes = False
        self.capture.start(self.native.window, 'selection_files')
        wait_until(lambda: self.capture.sent)
        self.native.explorer_tab = 555
        self.native.sequence += 1
        clipboard = QApplication.clipboard()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(r'C:\标签二\current.png')])
        clipboard.setMimeData(mime)
        self.capture._poll()
        self.assertFalse(self.results)
        self.assertIn('标签页已切换', self.errors[0])
        self.assertEqual(clipboard.mimeData().urls(), mime.urls())

    def test_no_copy_change_never_uses_unrelated_old_clipboard(self):
        self.native.copy_changes = False
        self.capture.start(self.native.window, "selection_text")
        self.capture.deadline = 0
        self.capture._poll()
        self.assertEqual(self.results, [])
        self.assertTrue(self.errors)
        self.assertEqual(QApplication.clipboard().text(), "原剪贴板")

    def test_foreground_change_and_external_clipboard_write_abort(self):
        self.native.copy_changes = False
        self.capture.start(self.native.window, "selection_text")
        self.native.sequence += 1
        self.native.owner = 9999
        QApplication.clipboard().setText("用户新复制")
        self.capture._poll()
        self.assertEqual(self.results, [])
        self.assertEqual(QApplication.clipboard().text(), "用户新复制")
        self.capture.start(self.native.window, "selection_text")
        self.native.current = 999
        self.capture._poll()
        self.assertFalse(self.capture.active)

    def test_unity_native_copy_accepts_ownerless_resource_paths(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '工程')
        self.native.copy_changes = False
        self.native.owner = 0
        self.native.clipboard_belongs_to = Mock(return_value=False)
        with patch('unity_actions.copy_asset_paths') as invoke:
            self.capture.start(self.native.window, 'selection_unity_paths')
            invoke.assert_called_once_with(self.native.window, self.native)
        self.native.sequence += 1
        QApplication.clipboard().setText('Assets\\UI\\按钮.png\nPackages/example/test.asset')
        self.capture._poll()
        self.assertEqual(self.results[0].text, 'Assets/UI/按钮.png\nPackages/example/test.asset')
        self.assertFalse(self.errors)
        self.assertEqual(QApplication.clipboard().text(), '原剪贴板')
        self.assertFalse(self.native.sent, 'Unity 路径不使用 Ctrl+C')

    def test_unity_ownerless_delayed_text_waits_but_invalid_text_is_not_accepted(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '工程')
        self.native.owner = 0
        self.native.copy_changes = False
        with patch('unity_actions.copy_asset_paths'):
            self.capture.start(self.native.window, 'selection_unity_paths')
        self.native.sequence += 1
        QApplication.clipboard().setText('')
        self.capture._poll()
        self.assertTrue(self.capture.active)
        self.assertFalse(self.errors)
        QApplication.clipboard().setText('外部更新的无关文字')
        self.capture.deadline = 0
        self.capture._poll()
        self.assertFalse(self.results)
        self.assertTrue(self.errors)
        self.assertEqual(QApplication.clipboard().text(), '外部更新的无关文字')

    def test_unity_ownerless_exception_does_not_trust_stale_other_app_or_changed_source(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '工程')
        self.native.owner = 0
        self.native.copy_changes = False
        QApplication.clipboard().setText('Assets/stale.png')
        with patch('unity_actions.copy_asset_paths'):
            self.capture.start(self.native.window, 'selection_unity_paths')
        self.capture.deadline = 0
        self.capture._poll()
        self.assertFalse(self.results, '没有新的剪贴板序列不能使用旧路径')
        self.errors.clear()
        with patch('unity_actions.copy_asset_paths'):
            self.capture.start(self.native.window, 'selection_unity_paths')
        self.native.owner = 9999
        self.native.sequence += 1
        QApplication.clipboard().setText('Assets/from_other_program.png')
        self.capture._poll()
        self.assertFalse(self.results)
        self.assertIn('其他程序', self.errors[-1])
        self.native.owner = 0
        with patch('unity_actions.copy_asset_paths'):
            self.capture.start(self.native.window, 'selection_unity_paths')
        self.native.sequence += 1
        self.native.current = 999
        self.capture._poll()
        self.assertFalse(self.results)

    def test_ownerless_clipboard_not_accepted_by_general_selection(self):
        self.native.copy_changes = False
        self.native.owner = 0
        self.capture.start(self.native.window, 'selection_text')
        self.native.sequence += 1
        QApplication.clipboard().setText('Assets/not_a_unity_command.png')
        self.capture._poll()
        self.assertFalse(self.results)
        self.assertIn('其他程序', self.errors[-1])

    def test_terminal_never_receives_ctrl_c_and_held_modifiers_wait(self):
        self.capture.start(WindowContext(101, 12345, "pwsh.exe"), "selection_text")
        self.assertEqual(self.native.sent, [])
        self.native.mods = True
        self.capture.start(self.native.window, "selection_text")
        self.assertEqual(self.native.sent, [])
        self.native.mods = False
        self.capture._poll()
        self.assertEqual(self.native.sent, [(101, "Ctrl+C")])


class SelectionTypeTests(unittest.TestCase):
    """资源管理器选区类型：只看扩展名和是否为文件，决定轮盘显示哪些资源管理器入口。"""
    SUFFIXES = frozenset({'.png', '.gif', '.jpg'})
    COMMON = ['explorer.paths', 'explorer.names', 'explorer.rename']

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make(self, name, data=b'\x00'):
        path = self.root/name
        path.write_bytes(data)
        return str(path)

    def test_classify_selection_by_suffix_and_file_state(self):
        png, upper, psd, gif = self.make('角色.png'), self.make('背景.PNG'), self.make('界面.psd'), self.make('动图.gif')
        txt, mp4 = self.make('说明.txt'), self.make('片段.mp4')
        spine, skel = self.make('角色.spine'), self.make('角色.skel.bytes')
        skeleton = self.make('骨架.json', b'{"skeleton": {"spine": "3.8.99"}, "bones": []}')
        plain = self.make('配置.json', b'{"name": 1}')
        folder, spine_dir = self.root/'目录', self.root/'工程.spine'
        folder.mkdir()
        spine_dir.mkdir()
        traits = SelectionTraits
        cases = (
            ((), traits()),
            ((str(folder),), traits(count=1)),
            ((png,), traits(count=1, only_images=True, photoshop=True)),
            ((png, upper), traits(count=2, only_images=True, photoshop=True)),
            ((png, txt), traits(count=2, photoshop=True)),
            ((psd,), traits(count=1, photoshop=True)),
            ((png, str(folder)), traits(count=2)),  # 含文件夹时 Photoshop 打不开，不显示。
            ((txt,), traits(count=1)),
            ((gif,), traits(count=1, only_images=True, photoshop=True)),  # GIF 不算视频。
            ((mp4,), traits(count=1, video=True)),
            ((str(self.root/'已删除.mp4'),), traits(count=1)),
            ((spine,), traits(count=1, spine=True)),
            ((str(spine_dir),), traits(count=1)),
            ((skel,), traits(count=1, spine_data=True)),
            ((skeleton,), traits(count=1, spine_data=True)),
            ((plain,), traits(count=1)),
            ((mp4, spine, skel, png), traits(count=4, photoshop=True, video=True, spine=True, spine_data=True)),
        )
        for paths, expected in cases:
            with self.subTest(paths=[Path(p).name for p in paths]):
                self.assertEqual(classify_selection(paths, self.SUFFIXES, threading.Event()), expected)
        cancel = threading.Event()
        cancel.set()
        for paths in ((png,), (txt,)):
            with self.subTest(cancelled=paths), self.assertRaises(TaskCancelled):
                classify_selection(paths, self.SUFFIXES, cancel)

    def test_selection_rules_only_filter_explorer_entries(self):
        registry = ActionRegistry()
        others = [a for a in registry.actions.values() if a.profile != 'explorer']
        explorer = [a for a in registry.applicable('explorer') if a.profile == 'explorer']
        # 通用、Photoshop、Unity 动作不受选区影响。
        for selection in (None, PENDING_SELECTION, SelectionTraits()):
            self.assertTrue(all(selection_allows(a, selection) for a in others))
        def shown(selection):
            return [a.id for a in explorer if selection_allows(a, selection)]
        self.assertEqual(shown(None), [a.id for a in explorer])
        self.assertEqual(shown(PENDING_SELECTION), self.COMMON)
        self.assertEqual(shown(SelectionTraits()), [])
        self.assertEqual(shown(SelectionTraits(count=1, only_images=True, photoshop=True)),
                         self.COMMON + ['explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'])
        self.assertEqual(shown(SelectionTraits(count=1, spine_data=True)), self.COMMON + ['explorer.spine_bake'])

    def test_type_entries_sort_after_common_file_entries(self):
        registry = ActionRegistry()
        types = ['explorer.group', 'explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place', 'explorer.video_compress', 'explorer.video_gif', 'explorer.video_merge',
                 'explorer.spine_export', 'explorer.spine_bake']
        self.assertEqual([a.id for a in registry.applicable('explorer')][-(len(self.COMMON)+len(types)):], self.COMMON + types)
        # 收藏只在各自分组内靠前：类型入口始终排在复制路径、文件名和批量重命名之后。
        favorites = ['explorer.photoshop', 'explorer.rename']
        ids = [a.id for a in registry.applicable('explorer', favorites=favorites)][-(len(self.COMMON)+len(types)):]
        self.assertEqual(ids, ['explorer.rename', 'explorer.paths', 'explorer.names', 'explorer.photoshop',
                               'explorer.group', 'explorer.pin', 'explorer.photoshop_place', 'explorer.video_compress', 'explorer.video_gif', 'explorer.video_merge',
                               'explorer.spine_export', 'explorer.spine_bake'])


class PhotoshopActionTests(unittest.TestCase):
    def test_clear_and_empty_result_and_com_cleanup(self):
        from photoshop_actions import run_photoshop_action, CLEAR_GUIDES_SCRIPT
        native = FakeNative()
        for result, message in (("cleared:2", "已清除 2 条参考线"), ("empty", "当前文档没有参考线")):
            app = Mock()
            app.DoJavaScript.return_value = result
            with patch("win32com.client.GetActiveObject", return_value=app), \
                    patch("pythoncom.CoInitialize") as initialize, patch("pythoncom.CoUninitialize") as release:
                actual = run_photoshop_action("clear_guides", native.window, native, threading.Event())
                self.assertIn(message, actual)
                app.DoJavaScript.assert_called_once_with(CLEAR_GUIDES_SCRIPT)
                initialize.assert_called_once()
                release.assert_called_once()

    def test_focus_change_and_missing_document_do_not_claim_success(self):
        from photoshop_actions import run_photoshop_action
        native, app = FakeNative(), Mock()
        with patch("win32com.client.GetActiveObject", return_value=app):
            native.current = 999
            with self.assertRaisesRegex(ValueError, "窗口已切换"):
                run_photoshop_action("clear_guides", native.window, native, threading.Event())
            app.DoJavaScript.assert_not_called()
            native.current = native.window.hwnd
            app.DoJavaScript.return_value = "no_document"
            with self.assertRaisesRegex(ValueError, "没有打开文档"):
                run_photoshop_action("clear_guides", native.window, native, threading.Event())

    def test_invalid_source_never_connects_to_photoshop(self):
        from photoshop_actions import run_photoshop_action
        native = FakeNative()
        with patch("win32com.client.GetActiveObject") as connect:
            with self.assertRaises(ValueError):
                run_photoshop_action("clear_guides", WindowContext(101, 12345, "unity.exe"), native, threading.Event())
            native.exists = False
            with self.assertRaises(ValueError):
                run_photoshop_action("clear_guides", native.window, native, threading.Event())
            connect.assert_not_called()


class PanelTests(unittest.TestCase):
    def test_selected_text_ai_uses_selection_capture_and_restores_clipboard(self):
        from screenshot_ai_dialog import ScreenshotAIDialog
        self.show()
        QApplication.clipboard().setText('原剪贴板')
        self.native.copy_text = '选中的报错内容'
        with patch.object(ScreenshotAIDialog, 'show'), patch.object(ScreenshotAIDialog, 'raise_'), \
                patch.object(ScreenshotAIDialog, 'activateWindow'):
            self.hub.run('ai.selection')
            wait_until(lambda: bool(self.hub._active_dialogs))
        dialog = next(iter(self.hub._active_dialogs))
        self.assertEqual(dialog.source_text, '选中的报错内容')
        self.assertEqual(dialog.turns, [])
        self.assertIsNone(dialog.request.reply)
        self.assertFalse(self.hub.panel.busy)
        self.assertEqual(QApplication.clipboard().text(), '原剪贴板')
        self.assertIn((101, 'Ctrl+C'), self.native.sent)

    def test_empty_selected_text_ai_does_not_fall_back_to_clipboard(self):
        self.show()
        QApplication.clipboard().setText('不应发送的旧剪贴板')
        self.native.copy_text = ''
        self.hub.run('ai.selection')
        wait_until(lambda: not self.hub.panel.busy)
        self.assertFalse(self.hub._active_dialogs)
        self.assertEqual(QApplication.clipboard().text(), '不应发送的旧剪贴板')

    def setUp(self):
        self.enterContext(patch.object(QApplication, "clipboard", return_value=IsolatedClipboard()))
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.native = FakeNative()
        self.controller = SimpleNamespace(config=self.config, active_overlay=None,
            execute_command=Mock(), open_settings=Mock(), hud_toast=SimpleNamespace(show_toast=Mock()),
            present_pin_images=Mock(), create_pin_window=Mock(),
            search=SimpleNamespace(gesture=SimpleNamespace(middle_enabled=True), show=Mock()))
        self.hub = ActionHub(self.controller, start=False, native=self.native)
        self.hub.panel.setAttribute(Qt.WA_DontShowOnScreen)

    def tearDown(self):
        self.hub.close()
        self.hub.worker._pool.shutdown(wait=True)
        self.hub.panel.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def show(self):
        self.hub.show(point=QPoint(200, 200))
        APP.processEvents()
        self.assertTrue(self.hub.panel.isVisible())

    def test_lazy_open_profile_filter_and_keyboard_execution(self):
        with patch("action_hub.clipboard_context", side_effect=AssertionError("唤出不应读取剪贴板")):
            self.show()
        panel = self.hub.panel
        ids = [a.id for a in panel.wheel.items]
        self.assertIn("photoshop.save", ids)
        self.assertNotIn("unity.save", ids)
        QTest.keyClick(panel, Qt.Key_Down)
        QTest.keyClick(panel, Qt.Key_Return)
        self.controller.execute_command.assert_called_once_with("capture")
        self.assertFalse(panel.isVisible())

    def test_arrow_keys_and_escape_restore_source_without_execution(self):
        self.show()
        panel = self.hub.panel
        QTest.keyClick(panel, Qt.Key_Down)
        self.assertEqual(panel.wheel.hovered, 0)
        QTest.keyClick(panel, Qt.Key_Escape)
        self.assertFalse(panel.isVisible())
        self.assertEqual(self.native.restores[-1], 101)
        self.controller.execute_command.assert_not_called()

    def test_keyboard_starts_from_the_displayed_page_after_turning(self):
        self.show()
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        requested = []
        panel.requested.disconnect()
        panel.requested.connect(requested.append)

        for key, target in ((Qt.Key_Down, wheel.PAGE_SIZE), (Qt.Key_Up, len(wheel.items) - 1)):
            with self.subTest(key=key):
                QTest.keyClick(panel, Qt.Key_PageDown)
                self.assertEqual(wheel.page, 1)
                QTest.keyClick(panel, key)
                self.assertEqual((wheel.page, wheel.hovered), (1, target))
                QTest.keyClick(panel, Qt.Key_Return)
                self.assertEqual(requested[-1], wheel.items[target].id)
                QTest.keyClick(panel, Qt.Key_PageUp)

    def test_photoshop_clear_guides_runs_directly_without_touching_clipboard(self):
        self.show()
        self.assertIn("photoshop.clear_guides", [a.id for a in self.hub.panel.wheel.items])
        QApplication.clipboard().setText("保留剪贴板")
        with patch("action_hub.run_photoshop_action", return_value="已清除 2 条参考线") as run:
            self.hub.run("photoshop.clear_guides")
            wait_until(lambda: not self.hub.worker.busy)
            self.assertEqual(run.call_args.args[0], "clear_guides")
            self.assertEqual(run.call_args.args[1], self.native.window)
        self.assertFalse(self.hub.panel.isVisible())
        self.assertEqual(QApplication.clipboard().text(), "保留剪贴板")
        self.controller.hud_toast.show_toast.assert_called_with("快捷动作", "已清除 2 条参考线", duration_ms=2200)
        self.native.window = WindowContext(202, 12346, "unity.exe")
        self.show()
        self.assertNotIn("photoshop.clear_guides", [a.id for a in self.hub.panel.wheel.items])
        with patch("action_hub.run_photoshop_action") as run:
            self.hub.run("photoshop.clear_guides")
            run.assert_not_called()

    def test_photoshop_export_png_is_contextual_and_closes_after_success(self):
        self.show()
        self.assertIn('photoshop.export_png', [a.id for a in self.hub.panel.wheel.items])
        QApplication.clipboard().setText('保留剪贴板')
        with patch('action_hub.run_photoshop_action', return_value='已导出 PNG：test.png') as run:
            self.hub.run('photoshop.export_png')
            wait_until(lambda: not self.hub.worker.busy)
            self.assertEqual(run.call_args.args[0], 'export_png')
        self.assertFalse(self.hub.panel.isVisible())
        self.assertEqual(QApplication.clipboard().text(), '保留剪贴板')
        self.native.window = WindowContext(202, 12346, 'unity.exe')
        self.show()
        self.assertNotIn('photoshop.export_png', [a.id for a in self.hub.panel.wheel.items])
        with patch('action_hub.run_photoshop_action') as run:
            self.hub.run('photoshop.export_png')
            run.assert_not_called()

    def test_photoshop_save_layers_psd_closes_after_export(self):
        self.show()
        self.assertIn('photoshop.save_layers_psd', [a.id for a in self.hub.panel.wheel.items])
        with patch('action_hub.run_photoshop_action', return_value='已另存 PSD：选中图层.psd') as run:
            self.hub.run('photoshop.save_layers_psd')
            wait_until(lambda: not self.hub.worker.busy)
            self.assertEqual(run.call_args.args[0], 'save_layers_psd')
        self.assertFalse(self.hub.panel.isVisible())

    def test_photoshop_place_psd_waits_for_picker_and_closes_after_success(self):
        self.show()
        self.assertIn('photoshop.place_psd', [a.id for a in self.hub.panel.wheel.items])
        QApplication.clipboard().setText('保留剪贴板')
        with patch('action_hub.run_photoshop_action', return_value='已置入智能对象：素材') as run:
            self.hub.run('photoshop.place_psd')
            self.assertFalse(self.hub._watchdog.isActive())
            wait_until(lambda: not self.hub.worker.busy)
            self.assertEqual(run.call_args.args[0], 'place_psd')
        self.assertFalse(self.hub.panel.isVisible())
        self.assertEqual(QApplication.clipboard().text(), '保留剪贴板')

    def test_mouse_click_runs_single_action_and_release_can_run_hovered_action(self):
        self.show()
        panel = self.hub.panel
        target = panel.wheel.slot_point(0)
        QTest.mouseClick(panel.wheel, Qt.LeftButton, pos=target)
        self.controller.execute_command.assert_called_once_with("capture")
        self.show()
        self.hub.settings["release_to_run"] = True
        point = panel.wheel.mapToGlobal(target)
        self.hub._mouse_release((point.x(), point.y()))
        self.assertEqual(self.controller.execute_command.call_count, 2)

    def test_mouse_reanchors_in_one_press_and_preserves_source(self):
        panel = self.hub.panel
        source = self.native.window
        self.hub._mouse_open(source, (500, 450))
        APP.processEvents()
        own_window = WindowContext(int(panel.winId()), os.getpid(), "pythonw.exe")
        self.hub.settings["release_to_run"] = True
        with patch("action_hub.clipboard_context", side_effect=AssertionError("重定位不应读取剪贴板")):
            # 不等待动画完成，连续替换也应只有一个轮盘且旧回调不会复活。
            for point in ((800, 450), (950, 600), (650, 500)):
                generation = panel._present_generation
                self.hub._mouse_open(own_window, point)
                self.assertIs(self.hub.panel, panel)
                self.assertTrue(panel.isVisible())
                self.assertEqual(panel._opening_point, QPoint(*point))
                self.assertGreater(panel._present_generation, generation)
                self.assertEqual(self.hub.source, source)
                self.assertEqual(self.hub.context.window, source)
                self.hub._mouse_release(point)
                self.controller.execute_command.assert_not_called()
        QTest.qWait(160)
        self.assertEqual(panel.windowOpacity(), 1)
        self.assertFalse(panel._presenting)
        self.assertEqual(self.native.restores, [])
        # 原地重按继续保留快速收起的习惯，不受窗口边缘避让影响。
        self.hub._mouse_open(own_window, (650, 500))
        self.assertFalse(panel.isVisible())
        self.assertEqual(self.native.restores, [source.hwnd])

    def test_mouse_reanchor_updates_external_source_and_respects_busy(self):
        self.show()
        panel = self.hub.panel
        window = WindowContext(202, 23456, "unity.exe", "测试场景")
        self.hub._mouse_open(window, (800, 500))
        self.assertTrue(panel.isVisible())
        self.assertEqual(self.hub.source, window)
        self.assertEqual(self.hub.context.window, window)
        self.assertEqual(panel.profile, "unity")
        self.assertEqual(self.native.restores, [])
        panel.set_busy(True, "正在处理")
        self.hub._mouse_open(window, (900, 600))
        self.assertTrue(panel.isVisible())
        self.assertTrue(panel.busy)
        self.assertEqual(panel._opening_point, QPoint(800, 500))
        panel.set_busy(False)

    def test_reopening_at_same_pointer_after_app_switch_uses_new_context(self):
        self.hub._mouse_open(self.native.window, (500, 450))
        other = WindowContext(202, 23456, 'unity.exe', '新场景')
        self.native.window = other
        self.native.current = other.hwnd
        self.hub._mouse_open(other, (500, 450))
        self.assertTrue(self.hub.panel.isVisible())
        self.assertEqual(self.hub.source, other)
        self.assertEqual(self.hub.panel.profile, 'unity')
        self.assertEqual(self.native.restores, [])

    def test_delayed_mouse_trigger_does_not_show_actions_for_previous_app(self):
        previous = self.native.window
        self.native.window = WindowContext(202, 23456, 'unity.exe', '新场景')
        self.native.current = self.native.window.hwnd
        with patch.object(self.hub, '_native_panel', return_value=True):
            self.hub._mouse_open(previous, (500, 450))
        self.assertFalse(self.hub.panel.isVisible())
        self.assertEqual(self.native.restores, [])

    def test_order_favorites_persist_and_group_boundaries_are_preserved(self):
        self.show()
        panel = self.hub.panel
        panel.move_action(0, 2)
        self.assertEqual(panel.wheel.items[2].id, "capture")
        self.hub._favorite("history")
        self.assertEqual(panel.wheel.items[0].id, "history")
        stored = ConfigManager(self.tmp.name).get("Actions")
        self.assertIn("history", stored["favorites"])
        self.assertEqual(stored["order"][2], "capture")
        previous = list(self.hub.settings["order"])
        panel.move_action(0, 1)  # 收藏不能跨入非收藏组。
        boundary = next(i for i, action in enumerate(panel.wheel.items) if action.profile != 'general')
        panel.move_action(boundary-1, boundary)  # 通用动作不能跨入软件专属组。
        self.assertEqual(self.hub.settings["order"], previous)

    def test_wheel_pages_center_gaps_and_release_guard(self):
        opening = APP.primaryScreen().availableGeometry().center()
        self.hub.show(point=opening, mouse=True)
        APP.processEvents()
        panel = self.hub.panel
        wheel = panel.wheel
        center = wheel.geometry_values()[0].toPoint()
        self.assertEqual(wheel.index_at(center), -1)
        QApplication.sendEvent(wheel, QMouseEvent(QEvent.MouseMove, QPointF(wheel.slot_point(2)),
                                                Qt.NoButton, Qt.NoButton, Qt.NoModifier))
        self.assertEqual(wheel.hovered, 2)
        self.assertEqual(panel.wheel.hovered, 2)
        self.assertLess((wheel.mapToGlobal(center)-opening).manhattanLength(), 3)
        self.hub.settings["release_to_run"] = True
        self.hub._mouse_release((opening.x(), opening.y()))
        self.controller.execute_command.assert_not_called()
        self.assertTrue(panel.isVisible())
        self.assertEqual(wheel.pages, 2)
        # 固定展开进度，避免系统调度使等待 60ms 后仍未收到动画帧。
        wheel.open_animation.pause()
        wheel.open_animation.setCurrentTime(60)
        save_index = next(i for i, action in enumerate(wheel.items) if action.id == 'photoshop.save')
        self.assertEqual(wheel.index_at(wheel.slot_point(save_index)), save_index)
        self.assertEqual(wheel.index_at(wheel.slot_point(15)), 15)
        point = wheel.mapToGlobal(wheel.slot_point(save_index))
        self.hub._mouse_release((point.x(), point.y()))
        self.assertEqual(self.native.sent, [(101, "Ctrl+S")])
        self.show()
        QTest.mouseClick(wheel, Qt.LeftButton, pos=wheel.geometry_values()[0].toPoint())
        self.assertFalse(panel.isVisible())
        # Photoshop 现共 18 项（第 1 页 16 项 + 第 2 页 2 项），第二页仍按同样的双圈几何命中，未填满的槽位返回 -1。
        wheel.turn_page(1)
        self.assertEqual(wheel.page, 1)
        self.assertEqual(wheel.index_at(wheel.slot_point(0)), 16)
        self.assertEqual(wheel.index_at(wheel.slot_point(1)), 17)
        self.assertEqual(wheel.index_at(wheel.slot_point(15)), -1)

    def test_wheel_motion_restarts_and_can_be_disabled(self):
        self.show()
        wheel = self.hub.panel.wheel
        wheel.motion_enabled = True
        wheel.animate_open()
        self.assertLess(wheel.reveal, 1)
        self.assertEqual(wheel.index_at(wheel.slot_point(0)), 0)
        QTest.qWait(70)
        wheel.animate_open()
        QTest.qWait(260)
        self.assertAlmostEqual(wheel.reveal, 1)
        wheel.motion_enabled = False
        wheel.animate_open()
        self.assertEqual(wheel.reveal, 1)
        self.assertEqual(wheel.open_animation.state(), wheel.open_animation.Stopped)

    def test_first_show_paint_never_flashes_the_previous_opaque_frame(self):
        panel = self.hub.panel
        panel.wheel.motion_enabled = True
        original_show = panel.show
        first_pixels = []
        def paint_when_shown():
            original_show()
            # 在 show 边界强制绘制，覆盖 Windows 首帧早于后续 Python 语句的情况。
            image = panel.grab().toImage()
            center = panel.wheel.mapTo(panel, panel.wheel.geometry_values()[0].toPoint())
            first_pixels.append(image.pixelColor(center).alpha())
        with patch.object(panel, "show", side_effect=paint_when_shown):
            for pause in (260, 20, 260):
                self.hub.show(point=QPoint(700, 700))
                QTest.qWait(pause)
                panel.hide()
        self.assertEqual(len(first_pixels), 3)
        self.assertTrue(all(0 < alpha < 100 for alpha in first_pixels), first_pixels)
        self.assertEqual(panel.wheel.open_animation.state(), panel.wheel.open_animation.Stopped)

    def test_fade_is_monotonic_while_scale_keeps_its_spring(self):
        self.show()
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        wheel.motion_enabled = True
        wheel.animate_open()
        wheel.open_animation.pause()
        alphas, scales = [], []
        for ms in range(0, wheel.OPEN_MS+1, 20):
            wheel.open_animation.setCurrentTime(ms)
            image = panel.grab().toImage()
            center = wheel.mapTo(panel, wheel.geometry_values()[0].toPoint())
            alphas.append(image.pixelColor(center).alpha())
            scales.append(wheel.display_scale())
            self.assertEqual(wheel.index_at(wheel.slot_point(0)), 0)
        self.assertEqual(alphas, sorted(alphas), alphas)
        self.assertLess(alphas[0], 100)
        self.assertEqual(alphas[-1], 255)
        self.assertGreater(max(scales), 1)
        self.assertAlmostEqual(scales[-1], 1)

    def test_rings_grow_outward_and_visible_sectors_remain_clickable(self):
        self.show()
        wheel = self.hub.panel.wheel
        wheel.motion_enabled = True
        wheel.animate_open()
        wheel.open_animation.pause()
        inner_edges, outer_edges = [], []
        for ms in range(0, wheel.OPEN_MS+1, 20):
            wheel.open_animation.setCurrentTime(ms)
            inner_edges.append(wheel.ring_radii(0)[1])
            outer_edges.append(wheel.ring_radii(9)[1])
            if ms <= wheel.OPEN_MS*.12:
                self.assertEqual(wheel.index_at(wheel.slot_point(9)), -1)
            for slot in (0, 2, 7, 9, 11):
                if wheel.ring_opacity(slot) >= .12:
                    center = wheel.geometry_values()[0]
                    point = center+(QPointF(wheel.slot_point(slot))-center)*wheel.display_scale()
                    self.assertEqual(wheel.index_at(point), slot)
            if ms == 60:
                self.assertGreater(wheel.ring_growth(0), wheel.ring_growth(9))
        self.assertEqual(inner_edges, sorted(inner_edges))
        self.assertEqual(outer_edges, sorted(outer_edges))
        self.assertEqual(wheel.ring_growth(0), 1)
        self.assertEqual(wheel.ring_growth(9), 1)
        wheel.motion_enabled = False
        wheel.animate_open()
        self.assertEqual(wheel.ring_growth(9), 1)
        self.assertEqual(wheel.index_at(wheel.slot_point(9)), 9)

    def test_cancelled_first_paint_cannot_reveal_a_later_open(self):
        panel = self.hub.panel
        panel.wheel.motion_enabled = True
        panel.present("general", [], [], QPoint(700, 700))
        cancelled_generation = panel._present_generation
        panel.hide()
        panel._finish_present(cancelled_generation)
        self.assertFalse(panel.isVisible())
        self.assertEqual(panel.wheel.open_animation.state(), panel.wheel.open_animation.Stopped)
        panel.present("general", [], [], QPoint(760, 700))
        panel._finish_present(cancelled_generation)
        self.assertEqual(panel.windowOpacity(), 0)
        self.assertTrue(panel._presenting)
        QTest.qWait(300)
        self.assertEqual(panel.windowOpacity(), 1)
        self.assertFalse(panel._presenting)
        self.assertEqual(panel.wheel.reveal, 1)

    def test_popup_is_only_a_transparent_wheel_and_corners_dismiss(self):
        self.show()
        panel = self.hub.panel
        QTest.qWait(260)
        self.assertEqual(panel.layout().count(), 1)
        self.assertIs(panel.layout().itemAt(0).widget(), panel.wheel)
        self.assertEqual(panel.width(), panel.height())
        image = panel.grab().toImage()
        self.assertEqual(image.pixelColor(1, 1).alpha(), 0)
        center = panel.wheel.mapTo(panel, panel.wheel.geometry_values()[0].toPoint())
        self.assertGreater(image.pixelColor(center).alpha(), 220)
        corner = panel.mapToGlobal(QPoint(1, 1))
        self.assertFalse(panel.contains_global(corner))
        self.hub._outside_clicked((corner.x(), corner.y()))
        self.assertFalse(panel.isVisible())

    def test_background_keeps_transparent_corners_and_reuses_scaled_image(self):
        panel = self.hub.panel
        source = Path(self.tmp.name) / "background.png"
        sample = QImage(300, 200, QImage.Format_RGB32)
        sample.fill(QColor("#205080"))
        sample.save(str(source))
        panel.wheel.set_background(source)
        source.unlink()  # 后续唤出不应重新读文件。
        self.show()
        wheel = panel.wheel
        wheel.motion_enabled = True
        for cycle in range(3):
            wheel.animate_open()
            wheel.open_animation.pause()
            alphas = []
            for ms in range(0, wheel.OPEN_MS+1, 20):
                wheel.open_animation.setCurrentTime(ms)
                rendered = panel.grab().toImage()
                # 取中心圆内、标题文字上方的一点：正中心落在“快捷轮盘”字形边缘，
                # 字形抗锯齿会随尺寸回弹变化，不能代表淡入透明度是否单调。
                origin, _, inner = wheel.geometry_values()
                probe = wheel.mapTo(panel, (origin + QPointF(0, -(inner-ui_theme.S(5))*.85)).toPoint())
                alphas.append(rendered.pixelColor(probe).alpha())
                self.assertEqual(rendered.pixelColor(1, 1).alpha(), 0)
            self.assertLess(alphas[0], 100)
            center_alpha = 205 if ui_theme.is_dark_mode() else 180
            self.assertAlmostEqual(alphas[-1], round(center_alpha + (255-center_alpha)*wheel.background_opacity), delta=1)
            self.assertEqual(alphas, sorted(alphas))
            center, outer, inner = wheel.geometry_values()
            # 分别检查两圈之间、中心周围，以及内外圈相邻扇区之间的透明间隔。
            import math
            gap_points = [center + QPointF(0, -outer*.59), center + QPointF(0, -(inner-ui_theme.S(2.5)))]
            angle = math.radians(-67.5)
            gap_points += [center + QPointF(math.cos(angle)*outer*r, math.sin(angle)*outer*r)
                           for r in (.40, .80)]
            for point in gap_points:
                local = point.toPoint()
                pixel = wheel.mapTo(panel, local)
                self.assertEqual(rendered.pixelColor(pixel).alpha(), 0, pixel)
                self.assertEqual(wheel.index_at(local), -1)
            cached = wheel._background_scaled.cacheKey()
            panel.grab()
            self.assertEqual(wheel._background_scaled.cacheKey(), cached)
            panel.hide()
            self.show()
        wheel.set_background(Path(self.tmp.name) / "missing.png")
        self.assertTrue(wheel._background.isNull())
        wheel.motion_enabled = False
        wheel.animate_open()
        self.assertEqual(panel.grab().toImage().pixelColor(1, 1).alpha(), 0)

    def test_wheel_fits_small_work_area_at_200_percent(self):
        from action_panel import ActionPanel
        old = ui_theme._scale_cache
        panel = None
        try:
            ui_theme._scale_cache = 2
            panel = ActionPanel(ActionRegistry())
            panel.setAttribute(Qt.WA_DontShowOnScreen)
            area = QRect(0, 0, 1366, 728)
            screen = SimpleNamespace(availableGeometry=lambda: area)
            with patch("action_panel.QGuiApplication.screenAt", return_value=screen):
                panel.present("photoshop", [], [], QPoint(1300, 700))
            APP.processEvents()
            QTest.qWait(260)
            self.assertTrue(area.contains(panel.geometry()))
            for button in panel.findChildren(QPushButton):
                if button.isVisible():
                    self.assertTrue(panel.rect().contains(QRect(button.mapTo(panel, QPoint()), button.size())))
            panel.grab().save(str(OUTPUT / "wheel-small-200.png"))
        finally:
            if panel:
                panel.hide()
                panel.deleteLater()
            ui_theme._scale_cache = old

    def test_wheel_edge_release_and_menu_do_not_run_actions(self):
        self.hub.show(point=QPoint(99999, 99999), mouse=True)
        panel = self.hub.panel
        self.assertTrue(panel.screen().availableGeometry().contains(panel.geometry()))
        panel.release_at(QPoint(99999, 99999))
        self.controller.execute_command.assert_not_called()
        panel._menu_open = True
        self.hub.settings["release_to_run"] = True
        point = panel.wheel.mapToGlobal(panel.wheel.slot_point(0))
        self.hub._mouse_release((point.x(), point.y()))
        self.controller.execute_command.assert_not_called()
        panel._menu_open = False
        self.assertTrue(panel.wheel.isVisible())

    def test_x2_release_over_page_badge_waits_for_a_deliberate_click(self):
        panel = self.hub.panel
        wheel = panel.wheel
        wheel.motion_enabled = False
        area = QRect(-400, 0, 400, 300)
        screen = SimpleNamespace(availableGeometry=lambda: area)
        with patch.object(panel, '_popup_screen', return_value=screen):
            self.hub.show(point=area.bottomRight() - QPoint(4, 4), mouse=True)
        APP.processEvents()
        self.assertTrue(area.contains(panel.geometry()))
        self.assertGreater(wheel.pages, 1)
        center, outer, inner = wheel.geometry_values()
        badge = wheel._page_badge(center, inner - ui_theme.S(5), wheel._content_scale(outer))[0].center().toPoint()
        point = wheel.mapToGlobal(badge)
        self.hub.settings['release_to_run'] = True
        self.hub._mouse_release((point.x(), point.y()))
        self.assertTrue(panel.isVisible())
        self.assertEqual(wheel.page, 0)
        QTest.mouseClick(wheel, Qt.LeftButton, pos=badge)
        self.assertEqual(wheel.page, 1)
        self.assertTrue(panel.isVisible())
        self.assertFalse(self.native.sent)
        self.controller.execute_command.assert_not_called()

    def test_typing_space_and_ctrl_f_never_open_a_grid(self):
        self.show()
        panel = self.hub.panel
        for target in (panel, panel.wheel):
            QTest.keyClicks(target, "capture ")
            QTest.keyClick(target, Qt.Key_F, Qt.ControlModifier)
            QTest.keyClick(target, Qt.Key_Tab)
            self.assertTrue(panel.wheel.isVisible())
            self.assertEqual(panel.layout().count(), 1)
            self.assertEqual(panel.width(), panel.height())
            self.assertEqual(panel.grab().toImage().pixelColor(1, 1).alpha(), 0)
        self.controller.execute_command.assert_not_called()

    def test_wheel_context_menu_keeps_favorites_order_and_settings(self):
        self.show()
        panel = self.hub.panel
        def choose(label):
            def select(menu, pos):
                entries = {a.text(): a for a in menu.actions()}
                self.assertNotIn("搜索动作…", entries)
                self.assertNotIn("调整顺序与收藏…", entries)
                return entries[label]
            with patch("action_panel.QMenu.exec_", new=select):
                panel._wheel_menu(panel.wheel.slot_point(0))
        choose("向后移动")
        self.assertEqual(panel.wheel.items[1].id, "capture")
        choose("收藏到前面")
        self.assertIn("ocr", self.hub.settings["favorites"])
        choose("触发方式与设置…")
        self.controller.open_settings.assert_called_once_with(action_page=True)

    def test_outside_click_dismisses_without_stealing_other_app_focus(self):
        self.show()
        self.hub._outside_clicked((-9999, -9999))
        self.assertFalse(self.hub.panel.isVisible())
        self.assertFalse(self.native.restores)

    def test_hotkey_dispatch_waits_for_modifier_release_and_checks_foreground(self):
        self.show()
        self.native.mods = True
        self.hub.run("photoshop.save")
        self.assertFalse(self.native.sent)
        self.native.mods = False
        self.hub._send_keys()
        self.assertEqual(self.native.sent, [(101, "Ctrl+S")])
        self.show()
        self.native.allow_restore = False
        self.hub.run("photoshop.undo")
        self.assertEqual(len(self.native.sent), 1)
        self.assertTrue(self.hub.panel._retry_available)
        self.assertTrue(self.hub.panel.wheel.isVisible())
        self.assertEqual(self.hub.panel.layout().count(), 1)

    def test_transform_runs_and_cancel_discards_late_clipboard_result(self):
        QApplication.clipboard().setText("A\n\nB  ")
        self.show()
        self.hub.run("text.clean")
        wait_until(lambda: not self.hub.worker.busy)
        self.assertEqual(QApplication.clipboard().text(), "A\nB")
        gate, started = threading.Event(), threading.Event()
        def delayed(kind, text, cancel):
            started.set()
            gate.wait(2)
            check_cancelled(cancel)
            return "late"
        self.show()
        with patch("action_hub.transform_text", side_effect=delayed):
            self.hub.run("text.clean")
            self.assertTrue(started.wait(1))
            panel = self.hub.panel
            self.assertTrue(panel.wheel.isVisible())
            self.assertEqual(panel.layout().count(), 1)
            self.assertEqual(panel.wheel.index_at(panel.wheel.slot_point(0)), -1)
            QTest.mouseClick(panel.wheel, Qt.LeftButton, pos=panel.wheel.geometry_values()[0].toPoint())
            self.assertFalse(panel.busy)
            self.assertTrue(panel._retry_available)
            gate.set()
            self.hub.worker.future.result(2)
            APP.processEvents()
        self.assertEqual(QApplication.clipboard().text(), "A\nB")

    def test_transform_failure_preserves_input_for_retry(self):
        QApplication.clipboard().setText('A\n\nB')
        self.show()
        with patch("action_hub.transform_text", side_effect=ValueError("临时失败")):
            self.hub.run("text.clean")
            wait_until(lambda: not self.hub.worker.busy)
        self.assertEqual(self.hub.context.text, 'A\n\nB')
        self.assertTrue(self.hub.panel._retry_available)
        self.assertTrue(self.hub.panel.wheel.isVisible())
        self.assertEqual(self.hub.panel.layout().count(), 1)
        panel = self.hub.panel
        QTest.mouseClick(panel.wheel, Qt.LeftButton, pos=panel.wheel.geometry_values()[0].toPoint())
        wait_until(lambda: not self.hub.worker.busy)
        self.assertEqual(QApplication.clipboard().text(), 'A\nB')

    def test_search_uses_selected_text_and_preserves_clipboard(self):
        self.native.copy_text = '  角色\n  按钮  '
        QApplication.clipboard().setText('之前的剪贴板')
        self.show()
        self.hub.run('search')
        self.controller.search.show.assert_called_once_with(initial='角色 按钮')
        self.assertEqual(QApplication.clipboard().text(), '之前的剪贴板')
        self.assertFalse(self.hub.panel.isVisible())

    def test_search_without_selection_opens_blank_instead_of_old_clipboard(self):
        self.native.copy_changes = False
        QApplication.clipboard().setText('不应搜索的旧内容')
        self.show()
        self.hub.run('search')
        self.hub.selection.deadline = 0
        self.hub.selection._poll()
        self.controller.search.show.assert_called_once_with(initial='')
        self.assertEqual(QApplication.clipboard().text(), '不应搜索的旧内容')

    def test_search_of_file_selection_and_terminal_does_not_use_paths_or_interrupt(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.copy_files = (r'C:\素材\按钮.png',)
        self.show()
        self.hub.run('search')
        self.controller.search.show.assert_called_once_with(initial='')
        self.controller.search.show.reset_mock()
        self.native.sent.clear()
        self.native.window = WindowContext(101, 12345, 'pwsh.exe', '终端')
        self.show()
        self.hub.run('search')
        self.assertFalse(self.native.sent)
        self.controller.search.show.assert_called_once_with(initial='')

    def test_search_source_switch_does_not_open_or_steal_focus(self):
        self.native.copy_changes = False
        self.show()
        self.hub.run('search')
        self.native.current = 999
        self.hub.selection._poll()
        self.controller.search.show.assert_not_called()
        self.assertFalse(self.hub.panel.isVisible())

    def test_unity_search_slot_becomes_native_reveal_with_same_order_and_favorite(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '工程')
        self.hub.settings['order'] = ['search', 'capture']
        self.hub.settings['favorites'] = ['search']
        self.show()
        items = self.hub.panel.wheel.items
        self.assertEqual(items[0].id, 'search')
        self.assertEqual(items[0].title, '定位文件')
        with patch('unity_actions.reveal_asset_folder') as reveal, patch.object(self.hub.selection, 'start') as capture:
            self.hub.run('search')
            capture.assert_not_called()
            reveal.assert_called_once_with(self.native.window, self.native)
        self.assertFalse(self.native.sent)
        self.controller.search.show.assert_not_called()
        self.native.window = WindowContext(101, 12345, 'photoshop.exe', '文档')
        self.show()
        self.assertEqual(self.hub.panel.wheel.items[0].id, 'search')
        self.assertEqual(self.hub.panel.wheel.items[0].title, '搜索文件')

    def test_new_clipboard_during_processing_is_not_overwritten(self):
        QApplication.clipboard().setText("input")
        self.show()
        gate, started = threading.Event(), threading.Event()
        def delayed(*args):
            started.set()
            gate.wait(2)
            return "result"
        with patch("action_hub.transform_text", side_effect=delayed), patch.object(self.hub, "_show_dialog") as show_result:
            self.hub.run("text.clean")
            self.assertTrue(started.wait(1))
            QApplication.clipboard().setText("new clipboard")
            self.native.sequence += 1
            gate.set()
            wait_until(lambda: not self.hub.worker.busy)
            self.assertEqual(QApplication.clipboard().text(), "new clipboard")
            show_result.assert_called_once()
            show_result.call_args.args[0].deleteLater()

    def test_file_action_receives_selected_paths_and_context_guard_blocks_other_profile(self):
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        self.native.copy_files = (r"C:\素材\角色.png",)
        self.show()
        self.hub.run("photoshop.save")
        self.assertFalse(self.native.sent)
        self.hub.run("explorer.paths")
        self.assertEqual(QApplication.clipboard().text(), r"C:\素材\角色.png")

    def test_explorer_photoshop_uses_selection_without_overwriting_clipboard(self):
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        self.native.copy_files = (r"C:\素材\角色.png", r"C:\素材\角色.psd")
        self.show()
        QApplication.clipboard().setText('keep')
        with patch('explorer_actions.open_in_photoshop', return_value='已发送 2 个文件到 Photoshop') as execute:
            self.hub.run('explorer.photoshop')
            wait_until(lambda: not self.hub.worker.busy)
            self.assertEqual(tuple(execute.call_args.args[0]), self.native.copy_files)
        self.assertFalse(self.hub.panel.isVisible())
        self.assertEqual(QApplication.clipboard().text(), 'keep')

    def test_explorer_place_works_when_windows_denies_ps_activation(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.copy_files = (r'C:\素材\角色.png', r'C:\素材\角色.psb')
        target = WindowContext(202, 34567, 'photoshop.exe', '目标文档')
        self.native.photoshop_window = Mock(return_value=target)
        self.show()
        self.native.valid = Mock(side_effect=lambda window: window in (self.native.window, target))
        restore = self.native.restore
        self.native.restore = Mock(side_effect=lambda window: False if window == target else restore(window))
        QApplication.clipboard().setText('keep')
        with patch('action_hub.run_photoshop_action', return_value='已置入 2 个智能对象') as execute:
            self.hub.run('explorer.photoshop_place')
            wait_until(lambda: not self.hub.worker.busy)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[:3], ('place_files', target, self.native))
            self.assertEqual(execute.call_args.kwargs['sources'], self.native.copy_files)
            self.assertEqual(self.native.current, self.native.window.hwnd)
        self.assertFalse(self.hub.panel.isVisible())
        self.assertEqual(QApplication.clipboard().text(), 'keep')

    def test_explorer_place_does_not_start_ps_when_not_running(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.copy_files = (r'C:\素材\角色.png',)
        self.native.photoshop_window = Mock(side_effect=ValueError('请先打开 Photoshop'))
        self.show()
        with patch('action_hub.run_photoshop_action') as execute:
            self.hub.run('explorer.photoshop_place')
            execute.assert_not_called()
        self.assertFalse(self.hub.worker.busy)

    def test_unity_resource_paths_use_native_menu_and_keep_relative_paths(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '测试工程')
        self.show()
        def copy(window, native):
            QApplication.clipboard().setText('Assets/UI/按钮.png\nPackages/test/icon.png')
            native.sequence += 1
        with patch('unity_actions.copy_asset_paths', side_effect=copy) as invoke:
            self.hub.run('unity.paths')
            invoke.assert_called_once_with(self.native.window, self.native)
        self.assertEqual(QApplication.clipboard().text(), 'Assets/UI/按钮.png\nPackages/test/icon.png')
        self.assertFalse(self.native.sent)
        self.assertFalse(self.hub.panel.isVisible())

    def test_unity_invalid_copy_preserves_previous_clipboard(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '测试工程')
        self.show()
        QApplication.clipboard().setText('keep')
        def copy(window, native):
            QApplication.clipboard().setText('场景中的物体')
            native.sequence += 1
        with patch('unity_actions.copy_asset_paths', side_effect=copy):
            self.hub.run('unity.paths')
        self.assertEqual(QApplication.clipboard().text(), 'keep')
        self.assertTrue(self.hub.panel._retry_available)

    def test_unity_copy_no_result_does_not_reuse_old_path(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '测试工程')
        self.show()
        QApplication.clipboard().setText('Assets/old.png')
        with patch('unity_actions.copy_asset_paths'):
            self.hub.run('unity.paths')
            wait_until(lambda: not self.hub.selection.active)
        self.assertEqual(QApplication.clipboard().text(), 'Assets/old.png')
        self.assertTrue(self.hub.panel._retry_available)

    def test_watchdog_cancels_hung_selection_and_wheel_can_reopen(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        gate = threading.Event()
        self.addCleanup(gate.set)
        # 模拟 Explorer COM 卡住：读取选区一直不返回。
        self.native.selected_files = lambda window, cancel: (gate.wait(5), (r'C:\素材\角色.png',))[1]
        self.hub.SELECTION_TIMEOUT_MS = 80
        self.show()
        self.hub.run('explorer.paths')
        self.assertTrue(self.hub.panel.busy)
        wait_until(lambda: not self.hub.panel.busy)
        self.assertFalse(self.hub.selection.active)
        self.controller.hud_toast.show_toast.assert_called()
        self.assertEqual(self.controller.hud_toast.show_toast.call_args[0][0], '动作超时')
        gate.set()  # 迟到的结果应被丢弃，不再触发后续动作。
        APP.processEvents()
        self.hub.show(point=QPoint(220, 220))
        APP.processEvents()
        self.assertTrue(self.hub.panel.isVisible())

    def test_photoshop_process_timeout_returns_uncertain_and_wheel_recovers(self):
        from photoshop_worker import UNCERTAIN
        def timeout(*args):
            time.sleep(.1)
            raise TimeoutError(UNCERTAIN)
        self.show()
        with patch('action_hub.run_photoshop_action', side_effect=timeout) as run:
            self.hub.run('photoshop.clear_guides')
            self.assertTrue(self.hub.panel.busy)
            self.assertFalse(self.hub._watchdog.isActive())
            wait_until(lambda: not self.hub.panel.busy)
            self.assertFalse(self.hub.panel._retry_available)
            self.assertFalse(self.hub.panel.isVisible())
            self.hub.retry()
            self.assertEqual(run.call_count, 1)
        self.assertFalse(self.hub.worker.busy)
        self.assertIn('执行状态未确认', self.controller.hud_toast.show_toast.call_args[0][1])
        self.hub.show(point=QPoint(220, 220))
        self.assertTrue(self.hub.panel.isVisible())

    def test_cancel_pending_photoshop_warns_about_unconfirmed_result(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.show()
        with patch('action_hub.run_photoshop_action', side_effect=lambda *args: (gate.wait(3), '完成')[1]) as run:
            self.hub.run('photoshop.clear_guides')
            wait_until(lambda: run.call_count == 1)
            self.hub.cancel()
            self.assertIn('执行状态未确认', self.controller.hud_toast.show_toast.call_args[0][1])
            self.assertFalse(self.hub.panel._retry_available)
            self.assertFalse(self.hub.panel.busy)
            self.hub.retry()
            self.assertEqual(run.call_count, 1)
            gate.set()
            QTest.qWait(40)
            self.assertEqual(run.call_count, 1)

    def test_late_selection_failure_does_not_reopen_wheel_after_app_switch(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.native.selected_files = lambda window, cancel: (gate.wait(2), (r'C:\素材\角色.png',))[1]
        self.show()
        with patch.object(self.hub, '_present', wraps=self.hub._present) as present:
            self.hub.run('explorer.paths')
            self.native.current = 999  # 读取期间用户主动切到另一个软件。
            gate.set()
            wait_until(lambda: not self.hub.selection.active)
            self.assertFalse(self.hub.panel.isVisible())
            present.assert_not_called()
            self.assertEqual(self.native.current, 999)
            self.assertTrue(self.hub.panel._retry_available)

    def test_unity_retry_reads_new_selection_after_invalid_result(self):
        self.native.window = WindowContext(101, 12345, 'unity.exe', '测试工程')
        self.show()
        copies = iter(('场景中的物体', 'Assets/UI/按钮.png'))
        def copy(window, native):
            QApplication.clipboard().setText(next(copies))
            native.sequence += 1
        with patch('unity_actions.copy_asset_paths', side_effect=copy) as invoke:
            self.hub.run('unity.paths')
            self.assertTrue(self.hub.panel._retry_available)
            self.hub.retry()
            self.assertEqual(invoke.call_count, 2)
        self.assertEqual(QApplication.clipboard().text(), 'Assets/UI/按钮.png')
        self.assertFalse(self.hub.panel.isVisible())

    def test_group_mixed_explorer_selection_in_a_unique_new_folder(self):
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        root = Path(self.tmp.name)
        (root / "新建文件夹").mkdir()
        file = root / "photo.png"
        file.write_bytes(b"image")
        folder = root / "project"
        folder.mkdir()
        (folder / "keep.txt").write_text("keep")
        self.native.selected_files = Mock(return_value=(str(file), str(folder)))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.hub.run("explorer.group")
        target = root / "新建文件夹 (2)"
        wait_until(lambda: (target / "project" / "keep.txt").is_file() and not self.hub.worker.busy)
        self.assertEqual((target / file.name).read_bytes(), b"image")
        self.assertFalse(file.exists())
        self.assertFalse(folder.exists())

    def test_quit_waits_for_batch_rename_or_undo_to_finish(self):
        for operation in ("apply", "undo"):
            with self.subTest(operation=operation):
                self.hub._rename_dialog = SimpleNamespace(operation=operation)
                self.assertFalse(self.hub.prepare_quit())
                self.assertIn("重命名", self.controller.hud_toast.show_toast.call_args.args[0])
        self.hub._rename_dialog = None
        self.assertTrue(self.hub.prepare_quit())

    def test_group_move_stops_selection_watchdog_before_touching_files(self):
        from group_files import group_files
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        root = Path(self.tmp.name)
        sources = (root / "one.png", root / "two.txt")
        for path in sources:
            path.touch()
        self.native.selected_files = Mock(return_value=tuple(map(str, sources)))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        entered, release = threading.Event(), threading.Event()

        def delayed(files, cancel):
            entered.set()
            release.wait(3)
            return group_files(files, cancel)

        with patch("group_files.group_files", side_effect=delayed):
            try:
                self.hub.run("explorer.group")
                wait_until(entered.is_set)
                self.assertFalse(self.hub._watchdog.isActive())
                self.assertTrue(self.hub.panel.busy)
                self.assertFalse(self.hub.prepare_quit())
            finally:
                release.set()
            wait_until(lambda: not self.hub.panel.busy)
        self.assertTrue((root / "新建文件夹" / "one.png").exists())

    def test_group_recovery_reports_when_a_moved_file_can_no_longer_be_returned(self):
        from group_files import group_files
        root = Path(self.tmp.name)
        first, second = root / "photo.png", root / "keep.txt"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        elsewhere = root / "externally-moved.png"
        rename = Path.rename

        def interrupted(source, target):
            if source == second:
                rename(Path(target).parent / first.name, elsewhere)
                raise PermissionError("test move interrupted")
            return rename(source, target)

        with patch.object(Path, "rename", new=interrupted):
            result = group_files((first, second), threading.Event())
        self.assertFalse(result.completed)
        self.assertIn(first.name, result.message)
        self.assertIn("未能移回", result.message)
        self.assertEqual(elsewhere.read_bytes(), b"first")
        self.assertEqual(second.read_bytes(), b"second")

    def test_group_does_not_report_success_when_an_item_leaves_during_a_later_move(self):
        from group_files import group_files
        root = Path(self.tmp.name)
        first, second = root / "photo.png", root / "keep.txt"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        elsewhere = root / "移动中的照片.png"
        rename = Path.rename

        def move(source, target):
            if source == second:
                rename(Path(target).parent / first.name, elsewhere)
            return rename(source, target)

        with patch.object(Path, 'rename', new=move):
            result = group_files((first, second), threading.Event())
        self.assertFalse(result.completed)
        self.assertIn(first.name, result.message)
        self.assertEqual(elsewhere.read_bytes(), b"first")
        self.assertEqual(second.read_bytes(), b"second")

    def test_group_stops_when_its_new_folder_is_replaced(self):
        from group_files import group_files
        root = Path(self.tmp.name)
        first, second = root / "photo.png", root / "keep.txt"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        elsewhere = root / "迁走的新文件夹"
        rename = Path.rename

        def move(source, target):
            result = rename(source, target)
            if source == first:
                folder = Path(target).parent
                rename(folder, elsewhere)
                folder.mkdir()
                (folder / "保留.txt").write_bytes(b"another folder")
            return result

        with patch.object(Path, 'rename', new=move):
            result = group_files((first, second), threading.Event())
        self.assertFalse(result.completed)
        self.assertEqual((elsewhere / first.name).read_bytes(), b"first")
        self.assertEqual(second.read_bytes(), b"second")
        self.assertEqual((root / "新建文件夹" / "保留.txt").read_bytes(), b"another folder")

    def test_group_rollback_does_not_remove_an_empty_replacement_folder(self):
        from group_files import group_files
        root = Path(self.tmp.name)
        first, second = root / "photo.png", root / "keep.txt"
        first.touch()
        second.touch()
        rename = Path.rename

        def interrupted(source, target):
            folder = Path(target).parent
            rename(folder, root / "迁走的新文件夹")
            folder.mkdir()
            raise PermissionError("test move interrupted")

        with patch.object(Path, 'rename', new=interrupted), self.assertRaisesRegex(ValueError, '已恢复原位置'):
            group_files((first, second), threading.Event())
        self.assertTrue(first.is_file())
        self.assertTrue(second.is_file())
        self.assertTrue((root / "新建文件夹").is_dir())

    def test_group_partial_rollback_preserves_a_same_name_file_and_disables_retry(self):
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        root = Path(self.tmp.name)
        first, second = root / "photo.png", root / "keep.txt"
        first.write_bytes(b"original")
        second.write_bytes(b"untouched")
        self.native.selected_files = Mock(return_value=(str(first), str(second)))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        rename = Path.rename

        def interrupted(source, target):
            if source == second:
                first.write_bytes(b"new file at original location")
                raise PermissionError("test failure")
            return rename(source, target)

        with patch.object(Path, "rename", new=interrupted):
            self.hub.run("explorer.group")
            wait_until(lambda: not self.hub.panel.busy)
        self.assertEqual(first.read_bytes(), b"new file at original location")
        self.assertEqual(second.read_bytes(), b"untouched")
        self.assertEqual((root / "新建文件夹" / first.name).read_bytes(), b"original")
        self.assertFalse(self.hub.panel._retry_available)
        self.assertIsNone(self.hub.last_action)
        self.assertIn("未能移回", self.controller.hud_toast.show_toast.call_args.args[1])

    def test_group_recovery_restores_files_when_their_original_locations_are_available(self):
        from group_files import group_files
        root = Path(self.tmp.name)
        first, second = root / "photo.png", root / "keep.txt"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        rename = Path.rename

        def interrupted(source, target):
            if source == second:
                raise PermissionError("test failure")
            return rename(source, target)

        with patch.object(Path, "rename", new=interrupted), self.assertRaisesRegex(ValueError, "已恢复原位置"):
            group_files((first, second), threading.Event())
        self.assertEqual(first.read_bytes(), b"first")
        self.assertEqual(second.read_bytes(), b"second")
        self.assertFalse((root / "新建文件夹").exists())

    def test_group_retry_reads_the_current_explorer_selection(self):
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        root = Path(self.tmp.name)
        older = root / "old.png", root / "old.txt"
        newer = root / "new.png", root / "new.txt"
        for path in (*older, *newer):
            path.touch()
        selected = Mock(return_value=tuple(map(str, older)))
        self.native.selected_files = selected
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        from group_files import group_files
        failures = iter([True])

        def fail_once(files, cancel):
            if next(failures, False):
                raise ValueError("模拟首次移动失败")
            return group_files(files, cancel)

        with patch("group_files.group_files", side_effect=fail_once) as group:
            self.hub.run("explorer.group")
            wait_until(lambda: self.hub.panel._retry_available)
            selected.return_value = tuple(map(str, newer))
            self.hub.retry()
            wait_until(lambda: group.call_count == 2 and not self.hub.panel.busy)
        self.assertEqual(group.call_args.args[0], tuple(map(str, newer)))
        self.assertTrue(all(path.exists() for path in older))

    def test_explorer_rename_dialog_single_instance_and_release(self):
        self.native.window = WindowContext(101, 12345, "explorer.exe", "素材")
        path = Path(self.tmp.name)/'角色.png'
        path.write_bytes(b'original')
        self.native.copy_files = (str(path),)
        from rename_dialog import BatchRenameDialog
        def make_dialog(*args):
            dialog = BatchRenameDialog(*args)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            return dialog
        self.show()
        with patch('rename_dialog.BatchRenameDialog', side_effect=make_dialog) as create:
            self.hub.run('explorer.rename')
            dialog = self.hub._rename_dialog
            self.assertIsNotNone(dialog)
            wait_until(lambda: bool(dialog.rows))
            self.assertEqual(dialog.paths, [path])
            self.show()
            self.hub.run('explorer.rename')
            self.assertEqual(create.call_count, 1)
            self.assertEqual(path.read_bytes(), b'original')
            dialog.reject()
            dialog.preview_task._pool.shutdown(wait=True)
            dialog.write_task._pool.shutdown(wait=True)
            self.assertIsNone(self.hub._rename_dialog)

    def test_explorer_rename_retargets_existing_dialog_to_current_selection(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        old, new = Path(self.tmp.name)/'上一批.png', Path(self.tmp.name)/'新一批.png'
        old.write_bytes(b'old')
        new.write_bytes(b'new')
        self.native.copy_files = (str(old),)
        from rename_dialog import BatchRenameDialog
        def make_dialog(*args):
            dialog = BatchRenameDialog(*args)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            return dialog
        self.show()
        small_area = QRect(0, 0, 400, 300)
        larger_area = QRect(0, 0, 1000, 740)
        with patch('rename_dialog.BatchRenameDialog', side_effect=make_dialog) as create, \
                patch('window_layout.dialog_work_area', return_value=small_area) as work_area:
            self.hub.run('explorer.rename')
            dialog = self.hub._rename_dialog
            try:
                wait_until(lambda: bool(dialog.rows))
                self.assertTrue(small_area.contains(dialog.geometry()))
                dialog.prefix.setText('UI_')
                wait_until(lambda: dialog.apply_btn.isEnabled())
                self.native.copy_files = (str(new),)
                work_area.return_value = larger_area
                self.show()
                self.hub.run('explorer.rename')
                self.assertEqual(create.call_count, 1)
                self.assertEqual(dialog.paths, [new])
                self.assertFalse(dialog.apply_btn.isEnabled())
                wait_until(lambda: dialog.apply_btn.isEnabled() and dialog.width() > small_area.width())
                self.assertTrue(larger_area.contains(dialog.geometry()))
                dialog._apply()
                wait_until(lambda: dialog.operation is None)
                self.assertEqual(old.read_bytes(), b'old')
                self.assertFalse(new.exists())
                self.assertEqual((new.parent/'UI_新一批.png').read_bytes(), b'new')
            finally:
                dialog.preview_task._pool.shutdown(wait=True)
                dialog.write_task._pool.shutdown(wait=True)
                APP.processEvents()
                dialog.reject()

    def test_spine_entries_only_show_for_selected_spine_files(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        root = Path(self.tmp.name)
        project, image, folder = root/'角色.SPINE', root/'图片.png', root/'目录.spine'
        project.touch()
        image.touch()
        folder.mkdir()
        ids = {'explorer.spine_export', 'explorer.spine_bake'}
        QApplication.clipboard().setText('保留剪贴板')
        # 读不到选区（None）时按未知处理，入口全部显示。
        for paths, visible in (((), False), ((str(image),), False), ((str(folder),), False),
                               ((str(root/'missing.spine'),), False), ((str(project),), True),
                               ((str(image), str(project)), True), ((), False), (None, True)):
            with self.subTest(paths=paths):
                self.native.selected_files = Mock(return_value=paths)
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
                actual = {a.id for a in self.hub.panel.wheel.items}
                self.assertEqual(ids & actual, ids if visible else set())
                self.hub.panel.refresh()  # 收藏或排序刷新不能绕过筛选。
                self.assertEqual(ids & {a.id for a in self.hub.panel.wheel.items}, ids if visible else set())
        self.assertEqual(QApplication.clipboard().text(), '保留剪贴板')
        # 只选图片时执行烘焙会被拦下。
        self.native.selected_files = Mock(return_value=(str(image),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        with patch.object(self.hub.selection, 'start') as capture:
            self.hub.run('explorer.spine_bake')
            capture.assert_not_called()

    def test_spine_data_selection_only_shows_bake_entry(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        root = Path(self.tmp.name)
        skel, binary, project = root/'角色.skel', root/'角色.skel.bytes', root/'角色.spine'
        skeleton, plain = root/'骨架.json', root/'配置.json'
        for path in (skel, binary, project):
            path.write_bytes(b'\x00')
        skeleton.write_text('{"skeleton": {"hash": "x", "spine": "3.8.99"}, "bones": []}', encoding='utf-8')
        plain.write_text('{"name": "配置"}', encoding='utf-8')
        export, bake = 'explorer.spine_export', 'explorer.spine_bake'
        # 3.8 导出的 skel / json 只开放「烘焙 / 精简」；普通 json 与不存在的文件两个入口都不显示。
        for paths, expected in (((str(skel),), {bake}), ((str(binary),), {bake}), ((str(skeleton),), {bake}),
                                ((str(plain),), set()), ((str(root/'missing.skel'),), set()),
                                ((str(plain), str(skel)), {bake}), ((str(skel), str(project)), {export, bake})):
            with self.subTest(paths=paths):
                self.native.selected_files = Mock(return_value=paths)
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
                self.assertEqual({export, bake} & {a.id for a in self.hub.panel.wheel.items}, expected)
                self.hub.panel.refresh()  # 收藏或排序刷新同样不能绕过筛选。
                self.assertEqual({export, bake} & {a.id for a in self.hub.panel.wheel.items}, expected)
        self.native.selected_files = Mock(return_value=(str(skel),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.assertTrue(self.hub.panel.selection.spine_data)
        self.assertFalse(self.hub.panel.selection.spine)
        # 只选中 skel 时，执行单页导出会被拦下；烘焙 / 精简正常进入取选区流程。
        with patch.object(self.hub.selection, 'start') as capture:
            self.hub.run('explorer.spine_export')
            capture.assert_not_called()
            self.hub.run('explorer.spine_bake')
            capture.assert_called_once()

    def test_spine_visibility_slow_or_stale_selection_never_blocks_or_leaks(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        project = Path(self.tmp.name)/'角色.spine'
        project.touch()
        gate, started, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        def slow(window, cancel):
            started.set()
            gate.wait(3)
            finished.set()
            return (str(project),)
        self.native.selected_files = slow
        self.show()
        wait_until(started.is_set)
        self.assertTrue(self.hub.panel.isVisible())
        self.assertFalse(self.hub.panel.busy)
        self.assertEqual(self.hub.panel.selection, PENDING_SELECTION)
        self.native.selected_files = Mock(return_value=())
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        gate.set()
        wait_until(finished.is_set)
        QTest.qWait(30)
        self.assertEqual(self.hub.panel.selection.count, 0)
        self.assertNotIn('explorer.spine_export', [a.id for a in self.hub.panel.wheel.items])

    def test_switching_explorer_tabs_discards_delayed_wheel_actions(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        QApplication.clipboard().setText('原剪贴板')
        self.native.explorer_tab = 444
        project = Path(self.tmp.name) / '上一标签.spine'
        next_image = Path(self.tmp.name) / '当前标签.png'
        project.touch()
        next_image.touch()
        started, release = threading.Event(), threading.Event()

        def read(window, cancel):
            started.set()
            release.wait(2)
            return (str(project),)

        self.native.selected_files = read
        self.show()
        try:
            wait_until(started.is_set)
            self.native.explorer_tab = 555
        finally:
            release.set()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.assertEqual(self.hub.panel.selection, PENDING_SELECTION)
        self.assertFalse(self.hub.panel.reveal_held)
        self.assertNotIn('explorer.spine_export', [action.id for action in self.hub.panel.wheel.items])
        self.hub.run('explorer.paths')
        self.assertIn('标签页已切换', self.controller.hud_toast.show_toast.call_args.args[1])
        self.assertFalse(self.native.sent)
        self.assertEqual(QApplication.clipboard().text(), '原剪贴板')

        self.native.selected_files = Mock(return_value=(str(next_image),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.hub.run('explorer.paths')
        wait_until(lambda: not self.hub.panel.busy)
        self.assertEqual(QApplication.clipboard().text(), str(next_image))

    def test_wheel_clipboard_pin_reads_original_png_and_retries_with_latest_content(self):
        from reference_board import encode_image
        self.show()
        cb = QApplication.clipboard()
        cb.mime.setData('image/png', b'broken')
        self.hub.run('pin')
        wait_until(lambda: self.hub.panel._retry_available)
        image = QImage(171, 99, QImage.Format_ARGB32)
        image.fill(QColor(90, 40, 240, 85))
        cb.mime.setData('image/png', encode_image(image))
        cb.mime.setImageData(image.convertToFormat(QImage.Format_RGB32))
        self.hub.retry()
        wait_until(lambda: not self.hub.panel.busy)
        self.controller.present_pin_images.assert_called_once_with([('', image)], QPoint(200, 200))
        self.assertFalse(self.hub.panel.isVisible())

    def test_explorer_several_images_pin_in_order_without_using_clipboard(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        paths = tuple(str(Path(self.tmp.name) / name) for name in ('角色 1.png', '场景 #.PNG'))
        image = QImage(380, 123, QImage.Format_ARGB32)
        image.fill(QColor(222, 12, 130, 90))
        for path in paths:
            self.assertTrue(image.save(path))
        self.native.selected_files = Mock(return_value=paths)
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.assertIn('explorer.pin', [a.id for a in self.hub.panel.wheel.items])
        with patch.object(QApplication, 'clipboard', side_effect=AssertionError('不应读取剪贴板')):
            self.hub.run('explorer.pin')
            wait_until(lambda: not self.hub.panel.busy)
        self.controller.present_pin_images.assert_called_once_with([(p, image) for p in paths], QPoint(200, 200))
        self.assertFalse(self.hub.panel.isVisible())

    def test_delayed_file_pins_respect_close_all_and_explorer_tab_switch(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.explorer_tab = 444
        path = str(Path(self.tmp.name) / '贴图.png')
        Path(path).touch()
        self.native.selected_files = Mock(return_value=(path,))
        self.controller.actions = self.hub
        self.controller.pin_windows = []
        for close in (True, False):
            started, release = threading.Event(), threading.Event()
            def load(paths, cancel):
                started.set()
                release.wait(2)
                return [(path, QImage(20, 10, QImage.Format_RGB32))]

            with patch('clipboard_images._read_files', side_effect=load):
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
                self.hub.run('explorer.pin')
                try:
                    wait_until(started.is_set)
                    future = self.hub.worker.future
                    if close:
                        main.LumiPinController.close_all_pins(self.controller)
                        self.assertFalse(self.hub.panel.busy)
                    else:
                        self.native.explorer_tab = 555
                finally:
                    release.set()
                future.result(timeout=2)
                wait_until(lambda: not self.hub.panel.busy)
                self.controller.present_pin_images.assert_not_called()
                self.assertFalse(self.hub.panel.isVisible())
        self.assertIn('标签页已切换', self.controller.hud_toast.show_toast.call_args.args[1])

    def test_explorer_retry_does_not_reuse_files_from_a_previous_tab(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.explorer_tab = 444
        image = Path(self.tmp.name) / '上一标签.png'
        image.touch()
        self.native.selected_files = Mock(return_value=(str(image),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.native.selected_files.reset_mock()
        self.hub.run('explorer.pin')
        wait_until(lambda: self.hub.panel._retry_available)
        self.assertIn(image.name, self.controller.hud_toast.show_toast.call_args.args[1])
        self.native.explorer_tab = 555
        self.hub.retry()
        self.native.selected_files.assert_called_once()
        self.controller.present_pin_images.assert_not_called()
        self.assertFalse(self.hub.panel.isVisible())
        self.assertFalse(self.hub.panel._retry_available)
        self.assertIn('标签页已切换', self.controller.hud_toast.show_toast.call_args.args[1])

    def test_selection_read_failure_shows_all_entries(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.selected_files = Mock(side_effect=RuntimeError('Explorer unavailable'))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        # 读取失败按未知处理：入口全部显示，不因为读不到选区而消失。
        self.assertIsNone(self.hub.panel.selection)
        ids = {a.id for a in self.hub.panel.wheel.items}
        for action_id in ('explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place', 'explorer.video_gif',
                          'explorer.spine_export', 'explorer.spine_bake'):
            self.assertIn(action_id, ids)
        self.assertFalse(self.hub.panel.busy)
        self.assertFalse(self.hub.panel._retry_available)
        # 读取失败时不再暂缓，轮盘照常显现。
        wait_until(lambda: self.hub.panel.windowOpacity() == 1)
        self.assertFalse(self.hub.panel.reveal_held)

    def test_video_gif_entry_only_shows_for_selected_videos(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        root = Path(self.tmp.name)
        video, upper, image, folder = root/'片段.mp4', root/'录屏.MP4', root/'图片.png', root/'目录.mp4'
        for path in (video, upper, image):
            path.touch()
        folder.mkdir()
        gif = 'explorer.video_gif'
        # 只有存在的视频文件才显示「视频转 GIF」；同名目录、已删除的文件和其他类型都不显示，后缀不区分大小写。
        # 读不到选区（None）时按未知处理，入口全部显示。
        for paths, visible in (((), False), (None, True), ((str(image),), False), ((str(folder),), False),
                               ((str(root/'missing.mp4'),), False), ((str(video),), True),
                               ((str(upper),), True), ((str(image), str(video)), True)):
            with self.subTest(paths=paths):
                self.native.selected_files = Mock(return_value=paths)
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
                self.assertEqual(gif in {a.id for a in self.hub.panel.wheel.items}, visible)
                self.assertEqual('explorer.video_compress' in {a.id for a in self.hub.panel.wheel.items}, visible)
                self.hub.panel.refresh()  # 收藏或排序刷新不能绕过筛选。
                self.assertEqual(gif in {a.id for a in self.hub.panel.wheel.items}, visible)
                self.assertEqual('explorer.video_compress' in {a.id for a in self.hub.panel.wheel.items}, visible)
        # 没选视频时直接执行也会被拦下，不去读取选区。
        self.native.selected_files = Mock(return_value=(str(image),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        with patch.object(self.hub.selection, 'start') as capture:
            self.hub.run(gif)
            capture.assert_not_called()
        # 只选 .spine 时「视频转 GIF」让出位置，「Spine 烘焙 / 精简」和其余动作都在双圈第一页。
        project = root/'角色.spine'
        project.touch()
        self.native.selected_files = Mock(return_value=(str(project),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        ids = [a.id for a in self.hub.panel.wheel.items]
        self.assertNotIn(gif, ids)
        self.assertIn('explorer.spine_bake', ids)
        self.assertEqual(self.hub.panel.wheel.pages, 1, ids)

    def test_explorer_entries_follow_selection_types(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        root = Path(self.tmp.name)
        files = [root/name for name in ('角色.png', '背景.png', '界面.psd', '片段.mp4', '角色.spine', '角色.skel',
                                         '说明.txt', '动图.gif')]
        for path in files:
            path.write_bytes(b'\x00')
        png, png2, psd, mp4, spine, skel, txt, gif = files
        folder = root/'目录'
        folder.mkdir()
        common = ['explorer.paths', 'explorer.names', 'explorer.rename']
        everything = common + ['explorer.group', 'explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place', 'explorer.video_compress', 'explorer.video_gif', 'explorer.video_merge',
                               'explorer.spine_export', 'explorer.spine_bake']
        cases = (((), [], 1), ((folder,), common, 1),
                 ((png,), common + ['explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'], 2),
                 ((png, png2), common + ['explorer.group', 'explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'], 2), ((psd,), common + ['explorer.photoshop', 'explorer.photoshop_place'], 1),
                 ((mp4,), common + ['explorer.video_compress', 'explorer.video_gif', 'explorer.video_merge'], 2),
                 ((spine,), common + ['explorer.spine_export', 'explorer.spine_bake'], 1),
                 ((skel,), common + ['explorer.spine_bake'], 1), ((txt,), common, 1),
                 ((gif,), common + ['explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'], 2), (None, everything, 2))
        for paths, expected, pages in cases:
            with self.subTest(paths=paths):
                self.native.selected_files = Mock(return_value=None if paths is None else tuple(map(str, paths)))
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
                ids = [a.id for a in self.hub.panel.wheel.items]
                # 通用动作位置不变；资源管理器入口按选区类型排在后面。
                self.assertEqual(ids[GENERAL_ACTION_COUNT:], expected)
                self.assertEqual(self.hub.panel.wheel.pages, pages)
                self.hub.panel.refresh()  # 收藏或排序刷新得到同样的顺序。
                self.assertEqual([a.id for a in self.hub.panel.wheel.items], ids)
        # 选中 txt 时贴图和 Photoshop 入口不显示，直接执行也会被拦下；复制路径正常进入取选区流程。
        self.native.selected_files = Mock(return_value=(str(txt),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        with patch.object(self.hub.selection, 'start') as capture:
            self.hub.run('explorer.pin')
            self.hub.run('explorer.photoshop')
            capture.assert_not_called()
            self.hub.run('explorer.paths')
            capture.assert_called_once()

    def test_selection_types_append_without_moving_shown_entries(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        image = Path(self.tmp.name)/'角色.png'
        image.write_bytes(b'\x00')
        self.config.set('Actions', dict(self.hub.settings, favorites=['explorer.photoshop']))
        self.hub.apply_settings()
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.native.selected_files = lambda window, cancel: (gate.wait(3), (str(image),))[1]
        self.show()
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        # 读取选区期间只显示通用文件入口，类型入口还不能执行。
        self.assertEqual(panel.selection, PENDING_SELECTION)
        before = [a.id for a in wheel.items]
        self.assertEqual(before[GENERAL_ACTION_COUNT:], ['explorer.paths', 'explorer.names', 'explorer.rename'])
        self.assertEqual(len(before), GENERAL_ACTION_COUNT + 3)
        with patch.object(self.hub.selection, 'start') as capture:
            self.hub.run('explorer.photoshop')
            capture.assert_not_called()
        wheel.select_index(10)
        gate.set()
        wait_until(lambda: not self.hub._visibility_task.busy)
        ids = [a.id for a in wheel.items]
        # 结果到达后，已显示的入口和悬停位置都不变，类型入口只追加在末尾（收藏的 Photoshop 在前）。
        self.assertEqual(ids[:len(before)], before)
        self.assertEqual(ids[len(before):], ['explorer.photoshop', 'explorer.pin', 'explorer.photoshop_place'])
        self.assertEqual(wheel.hovered, 10)
        panel.refresh()
        self.assertEqual([a.id for a in wheel.items], ids)

    def test_empty_selection_keeps_general_entries_and_hover(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.native.selected_files = lambda window, cancel: (gate.wait(3), ())[1]
        self.show()
        wheel = self.hub.panel.wheel
        before = [a.id for a in wheel.items]
        wheel.select_index(3)
        gate.set()
        wait_until(lambda: not self.hub._visibility_task.busy)
        # 确认没有选中项：复制和改名入口收起，通用动作和悬停位置不变。
        self.assertEqual([a.id for a in wheel.items], before[:GENERAL_ACTION_COUNT])
        self.assertEqual(wheel.hovered, 3)

    def test_selection_timeout_shows_all_entries_and_ignores_late_result(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        gate, finished = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        def slow(window, cancel):
            gate.wait(3)
            finished.set()
            return ()
        self.native.selected_files = slow
        self.hub._visibility_timer.setInterval(300)
        self.show()
        before = [a.id for a in self.hub.panel.wheel.items]
        self.assertEqual(len(before), GENERAL_ACTION_COUNT + 3)
        wait_until(lambda: self.hub.panel.selection is None)
        # 超时后轮盘已经显现（先按“读取中”显现，或超时时放行），不会一直保持透明。
        wait_until(lambda: self.hub.panel.windowOpacity() == 1)
        # 读取超时按未知处理：已显示的入口不动，其余入口追加在后面，共 2 页。
        ids = [a.id for a in self.hub.panel.wheel.items]
        self.assertEqual(ids[:len(before)], before)
        self.assertEqual(len(ids), GENERAL_ACTION_COUNT + 12)
        self.assertEqual(self.hub.panel.wheel.pages, 2)
        gate.set()
        wait_until(finished.is_set)
        QTest.qWait(30)
        self.assertIsNone(self.hub.panel.selection)
        self.assertEqual([a.id for a in self.hub.panel.wheel.items], ids)

    def _record_reveals(self):
        """记录每次显现（窗口透明度设为 1）那一刻的入口与淡入淡出状态。"""
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        reveals, original = [], panel.setWindowOpacity
        def spy(value):
            if value == 1:
                reveals.append(([a.id for a in wheel.items], dict(wheel._leaving), set(wheel._appearing)))
            original(value)
        self.enterContext(patch.object(panel, 'setWindowOpacity', side_effect=spy))
        return reveals

    def test_explorer_waits_for_selection_before_reveal(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        image = Path(self.tmp.name)/'角色.png'
        image.write_bytes(b'\x00')
        self.hub.REVEAL_WAIT_MS = 2000
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        reveals = self._record_reveals()
        common = ['explorer.paths', 'explorer.names', 'explorer.rename']
        for paths, expected in (((), []), ((str(image),), common + ['explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'])):
            with self.subTest(paths=paths):
                reveals.clear()
                gate = threading.Event()
                self.addCleanup(gate.set)
                self.native.selected_files = lambda window, cancel, gate=gate, paths=paths: (gate.wait(3), paths)[1]
                self.show()
                QTest.qWait(60)
                # 读取还没返回：窗口已经显示，但保持透明，不先露出“读取中”的入口。
                self.assertTrue(panel.isVisible())
                self.assertTrue(panel.reveal_held)
                self.assertTrue(panel._presenting)
                self.assertEqual(panel.windowOpacity(), 0)
                self.assertEqual(reveals, [])
                gate.set()
                wait_until(lambda: panel.windowOpacity() == 1)
                ids = [a.id for a in wheel.items]
                self.assertEqual(ids[GENERAL_ACTION_COUNT:], expected)
                # 只显现一次，显现时已是最终入口：没有入口先出现再消失，也不需要淡入淡出。
                self.assertEqual(reveals, [(ids, {}, set())])
                self.assertFalse(panel.reveal_held)
                self.assertFalse(panel._presenting)
                self.assertEqual(wheel.change_animation.state(), wheel.change_animation.Stopped)
                panel.hide()

    def test_slow_selection_reveals_pending_entries_then_fades_changes(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        image = Path(self.tmp.name)/'角色.png'
        image.write_bytes(b'\x00')
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        # 入口增减的淡入淡出：140 ms，OutCubic。
        self.assertEqual(wheel.CHANGE_MS, 140)
        self.assertEqual(wheel.change_animation.duration(), wheel.CHANGE_MS)
        self.assertEqual(wheel.change_animation.easingCurve().type(), QEasingCurve.OutCubic)
        wheel.motion_enabled = True
        self.hub.REVEAL_WAIT_MS = 30
        reveals = self._record_reveals()
        common = ['explorer.paths', 'explorer.names', 'explorer.rename']
        for paths in ((), (str(image),)):
            with self.subTest(paths=paths):
                reveals.clear()
                gate = threading.Event()
                self.addCleanup(gate.set)
                self.native.selected_files = lambda window, cancel, gate=gate, paths=paths: (gate.wait(3), paths)[1]
                self.show()
                # 等满时限仍未读到：先按“读取中”的入口显现，展开动画照常播放。
                wait_until(lambda: panel.windowOpacity() == 1
                           and wheel.open_animation.state() == wheel.open_animation.Stopped)
                pending = [a.id for a in wheel.items]
                self.assertEqual(pending[GENERAL_ACTION_COUNT:], common)
                self.assertEqual(reveals, [(pending, {}, set())])
                self.assertEqual(panel.selection, PENDING_SELECTION)
                wheel.change_animation.setDuration(5000)  # 拉长过渡，方便逐段检查
                gate.set()
                wait_until(lambda: not self.hub._visibility_task.busy)
                self.assertEqual(wheel.change_animation.state(), wheel.change_animation.Running)
                ids = [a.id for a in wheel.items]
                if paths:
                    # 新入口追加在末尾淡入，已有入口不动；淡入中的新入口可以直接点中。
                    self.assertEqual(ids[:len(pending)], pending)
                    self.assertEqual(ids[len(pending):], ['explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'])
                    self.assertEqual(wheel._appearing, {'explorer.pin', 'explorer.photoshop', 'explorer.photoshop_place'})
                    self.assertEqual(wheel._leaving, {})
                    self.assertEqual(wheel.index_at(wheel.slot_point(len(pending))), len(pending))
                    slots, leaving = (len(pending), len(pending) + 1), False
                else:
                    # 没有选中项：三个文件入口在原位置淡出，淡出中的入口不能再点中。
                    self.assertEqual(ids, pending[:GENERAL_ACTION_COUNT])
                    self.assertEqual({i: a.id for i, a in wheel._leaving.items()},
                                     dict(enumerate(common, start=GENERAL_ACTION_COUNT)))
                    self.assertEqual(wheel._appearing, frozenset())
                    self.assertEqual(wheel.index_at(wheel.slot_point(GENERAL_ACTION_COUNT)), -1)
                    slots, leaving = tuple(range(GENERAL_ACTION_COUNT, len(pending))), True
                wheel.change_animation.pause()
                track = []
                for ms in (0, 1000, 2500, 4000, 4999):
                    wheel.change_animation.setCurrentTime(ms)
                    # 没有变化的入口全程完整显示。
                    self.assertEqual(wheel._slot_weights(0)[1:], (1.0, None, 0.0, 0.0))
                    weights = [wheel._slot_weights(slot) for slot in slots]
                    for _, shown, _, fading, empty in weights:
                        # 入口、淡出项与空槽占位此消彼长，合计始终为 1，不会叠出过亮或过暗的一帧。
                        self.assertAlmostEqual(shown + fading + empty, 1)
                    self.assertEqual(len({w[3] if leaving else w[1] for w in weights}), 1)
                    track.append(weights[0][3] if leaving else weights[0][1])
                    self.assertFalse(panel.grab().isNull())
                self.assertEqual(track, sorted(set(track), reverse=leaving))
                self.assertAlmostEqual(track[0], 1 if leaving else 0)
                self.assertAlmostEqual(track[-1], 0 if leaving else 1, places=3)
                # 播放到终点后回到没有过渡的状态。
                wheel.change_animation.setCurrentTime(5000)
                self.assertEqual(wheel.change_animation.state(), wheel.change_animation.Stopped)
                self.assertEqual((wheel.change, wheel._leaving, wheel._appearing), (1.0, {}, frozenset()))
                self.assertEqual(len(reveals), 1)
                panel.hide()

    def test_selection_changes_switch_directly_without_motion_or_when_hidden(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        wheel.motion_enabled = False
        self.hub.REVEAL_WAIT_MS = 0
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.native.selected_files = lambda window, cancel: (gate.wait(3), ())[1]
        self.show()
        wait_until(lambda: panel.windowOpacity() == 1)
        self.assertEqual(len(wheel.items), GENERAL_ACTION_COUNT + 3)
        gate.set()
        wait_until(lambda: not self.hub._visibility_task.busy)
        # Windows 关闭“动画效果”时直接切换，不做淡入淡出。
        self.assertEqual(len(wheel.items), GENERAL_ACTION_COUNT)
        self.assertEqual(wheel.change_animation.state(), wheel.change_animation.Stopped)
        self.assertEqual((wheel.change, wheel._leaving, wheel._appearing), (1.0, {}, frozenset()))
        # 收藏、排序引起的刷新也直接切换，只有读到选区后的入口增减才淡入淡出。
        wheel.motion_enabled = True
        self.hub._favorite(wheel.items[3].id)
        self.assertEqual(wheel.change_animation.state(), wheel.change_animation.Stopped)
        # 轮盘没在显示时同样直接切换。
        items = list(wheel.items)
        panel.hide()
        wheel.set_items(items[:5], panel.favorites, animate=True)
        self.assertEqual(len(wheel.items), 5)
        self.assertEqual(wheel.change_animation.state(), wheel.change_animation.Stopped)
        self.assertEqual((wheel.change, wheel._leaving, wheel._appearing), (1.0, {}, frozenset()))

    def test_hidden_or_stale_hold_never_reveals_later(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        panel = self.hub.panel
        self.hub.REVEAL_WAIT_MS = 2000
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.native.selected_files = lambda window, cancel: (gate.wait(3), ())[1]
        self.show()
        QTest.qWait(30)
        self.assertTrue(panel.reveal_held)
        self.assertTrue(self.hub._reveal_timer.isActive())
        # 上一次唤出的过期结果不能提前放行显现，也不能改动入口。
        self.hub._selection_visibility_ready((self.hub._selection_generation-1, SelectionTraits(), (1.0, .1, 0)))
        QTest.qWait(30)
        self.assertTrue(panel.reveal_held)
        self.assertTrue(self.hub._visibility_timer.isActive())
        self.assertEqual(panel.windowOpacity(), 0)
        self.assertEqual(panel.selection, PENDING_SELECTION)
        # 等待期间收起：之后到达的结果、等待时限和重复放行都不能再把轮盘显示出来。
        panel.dismiss(False)
        self.assertFalse(panel.isVisible())
        self.assertFalse(panel.reveal_held)
        self.assertFalse(self.hub._reveal_timer.isActive())
        self.hub._reveal_timeout()
        panel.release_reveal()
        gate.set()
        wait_until(lambda: not self.hub._visibility_task.busy)
        QTest.qWait(30)
        self.assertFalse(panel.isVisible())
        self.assertEqual(panel.windowOpacity(), 0)
        # 只隐藏、没走收起流程（例如退出时）也一样：等待时限到了不会再显示。
        later = threading.Event()
        self.addCleanup(later.set)
        self.native.selected_files = lambda window, cancel: (later.wait(3), ())[1]
        self.hub.REVEAL_WAIT_MS = 50
        self.show()
        panel.hide()
        QTest.qWait(120)
        self.assertFalse(panel.isVisible())
        self.assertEqual(panel.windowOpacity(), 0)
        later.set()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.assertFalse(panel.isVisible())

    def test_selection_prewarm_runs_in_background_without_reading_selection(self):
        self.native.prewarm_selection = Mock()
        self.native.selected_files = Mock(side_effect=AssertionError('预加载不应读取选区'))
        threads, real_thread = [], threading.Thread
        def make(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            threads.append(thread)
            return thread
        with patch('action_hub.threading.Thread', side_effect=make):
            self.hub._prewarm_selection()
        self.assertEqual(len(threads), 1)
        threads[0].join(5)
        self.assertEqual((threads[0].name, threads[0].daemon, threads[0].is_alive()),
                         ('LumiSelectionPrewarm', True, False))
        self.native.prewarm_selection.assert_called_once_with()
        self.native.selected_files.assert_not_called()
        # 预加载失败只写一条 debug 日志，不影响之后照常读取。
        threads.clear()
        self.native.prewarm_selection = Mock(side_effect=OSError('COM 不可用'))
        with patch('action_hub.threading.Thread', side_effect=make), self.assertLogs('action_hub', 'DEBUG') as logs:
            self.hub._prewarm_selection()
            threads[0].join(5)
        self.assertEqual([r.levelname for r in logs.records], ['DEBUG'])
        self.assertIn('预加载失败', logs.records[0].getMessage())
        # 退出后不再预加载。
        threads.clear()
        self.hub.close()
        with patch('action_hub.threading.Thread', side_effect=make):
            self.hub._prewarm_selection()
        self.assertEqual(threads, [])

    def test_selection_timing_is_logged_at_info_for_first_reads_only(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.hub.REVEAL_WAIT_MS = 2000  # 结果一定先于等待时限到达，日志记录额外等待的时长
        self.native.selected_files = Mock(return_value=())
        with self.assertLogs('action_hub', 'DEBUG') as logs:
            for _ in range(self.hub.SELECTION_INFO_LOGS + 1):
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
            # 读取较慢、先按“读取中”显现的一次，和读取失败的一次。
            gate = threading.Event()
            self.addCleanup(gate.set)
            self.native.selected_files = lambda window, cancel: (gate.wait(3), ())[1]
            self.hub.REVEAL_WAIT_MS = 0
            self.show()
            wait_until(lambda: self.hub.panel.windowOpacity() == 1)
            gate.set()
            wait_until(lambda: not self.hub._visibility_task.busy)
            self.native.selected_files = Mock(side_effect=RuntimeError('Explorer unavailable'))
            self.show()
            wait_until(lambda: not self.hub._visibility_task.busy)
        lines = [(r.levelname, r.getMessage()) for r in logs.records if r.getMessage().startswith('资源管理器选区')]
        # 前 5 次写 info，之后降为 debug。
        self.assertEqual([level for level, _ in lines], ['INFO']*5 + ['DEBUG']*3, lines)
        self.assertTrue(all('COM 读取' in text and '额外等待' in text for _, text in lines[:6]), lines)
        self.assertIn('已先按“读取中”显示', lines[6][1])
        self.assertIn('读取失败', lines[7][1])

    def test_type_entries_reorder_only_within_their_group(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.show()  # 测试替身没有选区读取器，入口全部显示。
        panel = self.hub.panel
        ids = [a.id for a in panel.wheel.items]
        self.assertEqual(len(ids), GENERAL_ACTION_COUNT + 12)
        rename, pin = ids.index('explorer.rename'), ids.index('explorer.pin')
        self.assertEqual(ids[rename + 1:pin], ['explorer.group'])
        previous = list(self.hub.settings['order'])
        panel.move_action(rename, pin)  # 通用文件入口不能跨入类型入口组。
        self.assertEqual(self.hub.settings['order'], previous)
        panel.move_action(pin, pin + 1)
        self.assertEqual(panel.wheel.items[pin].id, 'explorer.photoshop')
        self.assertEqual(panel.wheel.items[pin + 1].id, 'explorer.pin')

    def test_conversion_entries_use_current_explorer_snapshot_with_pagination(self):
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        video = Path(self.tmp.name)/'中文 视频.mp4'
        project = Path(self.tmp.name)/'角色.spine'
        video.touch()
        project.touch()
        self.native.copy_files = (str(video), str(project))
        self.native.selected_files = lambda window, cancel: self.native.copy_files
        from conversion_dialog import ConversionDialog
        def create(*args):
            dialog = ConversionDialog(*args)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            return dialog
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        actions = self.hub.panel.wheel.items
        self.assertEqual(self.hub.panel.wheel.pages, (len(actions) + 15) // 16)
        self.assertIn('reference.board', [a.id for a in actions])
        self.assertIn('explorer.video_gif', [a.id for a in actions])
        self.assertIn('explorer.spine_export', [a.id for a in actions])
        with patch('conversion_dialog.ConversionDialog', side_effect=create):
            self.hub.run('explorer.video_gif')
            wait_until(lambda: 'gif' in self.hub._conversion_dialogs)
            gif = self.hub._conversion_dialogs['gif']
            self.assertEqual(gif.paths, (str(video),))
            self.assertEqual(gif.skipped, (str(project),))
            self.assertFalse(self.hub.panel.busy)
            self.assertFalse(gif.job.busy)
            self.show()
            wait_until(lambda: not self.hub._visibility_task.busy)
            self.hub.run('explorer.spine_export')
            wait_until(lambda: 'spine' in self.hub._conversion_dialogs)
            spine = self.hub._conversion_dialogs['spine']
            self.assertEqual(spine.paths, (str(project),))
            self.assertIsNot(gif.job, spine.job)

    def test_busy_conversion_reopens_without_recapturing_or_replacing_queue(self):
        from conversion_dialog import ConversionDialog
        from video_gif import GifBatchResult, GifFileResult
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        video = Path(self.tmp.name)/'视频.mp4'
        video.touch()
        self.native.copy_files = (str(video),)
        self.native.selected_files = lambda window, cancel: self.native.copy_files
        def create(*args):
            dialog = ConversionDialog(*args)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            return dialog
        gate = threading.Event()
        def work(selection, options, ffmpeg, cancel, progress):
            gate.wait(4)
            return GifBatchResult((GifFileResult(str(video), 'ok', str(video.with_suffix('.gif'))),))
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        with patch('conversion_dialog.ConversionDialog', side_effect=create), \
                patch('conversion_dialog.resolve_ffmpeg', return_value='ffmpeg'), \
                patch('conversion_dialog.convert_batch', side_effect=work):
            self.hub.run('explorer.video_gif')
            wait_until(lambda: 'gif' in self.hub._conversion_dialogs)
            dialog = self.hub._conversion_dialogs['gif']
            try:
                dialog._start()
                dialog.reject()
                self.show()
                wait_until(lambda: not self.hub._visibility_task.busy)
                with patch.object(self.hub.selection, 'start') as capture:
                    self.hub.run('explorer.video_gif')
                    capture.assert_not_called()
                self.assertTrue(dialog.isVisible())
                self.assertTrue(dialog.job.busy)
                # 退出前先展示任务，禁止丢掉正在执行的批次。
                self.assertFalse(self.hub.prepare_quit())
                self.controller.execute_command.assert_not_called()
                self.hub.run('capture')
                self.controller.execute_command.assert_called_once_with('capture')
            finally:
                gate.set()
                wait_until(lambda: not dialog.job.busy)
            self.assertTrue(self.hub.prepare_quit())
            self.assertEqual(dialog.table.item(0, 1).text(), '成功')

    def test_compress_first_page_mixed_selection_and_size_controls(self):
        from video_compress import CompressionResult, CompressionBatch
        source = Path(self.tmp.name) / '预览.MOV'
        text = source.with_suffix('.txt')
        source.touch()
        text.touch()
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.copy_files = (str(source), str(text))
        self.native.selected_files = lambda window, cancel: self.native.copy_files
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        self.assertIn('explorer.video_compress', [a.id for a in self.hub.panel.wheel.items[:16]])
        self.hub.run('explorer.video_compress')
        wait_until(lambda: 'compress' in self.hub._conversion_dialogs)
        dialog = self.hub._conversion_dialogs['compress']
        self.assertEqual(dialog.paths, (str(source),))
        self.assertEqual(dialog.skipped, (str(text),))
        self.assertEqual(dialog.quality.currentData(), 23)
        self.assertTrue(dialog.target_mb.isHidden())
        dialog.mode.setCurrentIndex(dialog.mode.findData('size'))
        self.assertTrue(dialog.quality.isHidden())
        self.assertFalse(dialog.target_mb.isHidden())
        dialog.target_mb.setValue(15)
        dialog.keep_audio.setChecked(False)
        dialog.advanced.click()
        self.assertFalse(dialog.timeout.isHidden())
        item = CompressionResult(str(source), 'ok', 'out.mp4', before=30000000, after=14000000)
        with patch('conversion_dialog.resolve_ffmpeg', return_value='ffmpeg'), \
                patch('video_compress.compress_batch', return_value=CompressionBatch((item,), dialog.skipped)) as work:
            QTest.mouseClick(dialog.start_btn, Qt.LeftButton)
            wait_until(lambda: not dialog.job.busy)
        selection, options = work.call_args.args[:2]
        self.assertEqual(selection.videos, dialog.paths)
        self.assertEqual((options.target_mb, options.keep_audio), (15, False))
        self.assertFalse(dialog.isVisible())
        self.assertIn('16.00 MB', dialog.status.text())
        self.assertEqual(self.config.get('VideoCompress')['mode'], 'size')

    def test_video_gif_real_encoding_through_explorer_action_and_ui_click(self):
        from video_gif import resolve_ffmpeg, run_process, verify_gif
        from conversion_dialog import ConversionDialog
        source = Path(self.tmp.name)/"中文 & '视频.mp4"
        ffmpeg = resolve_ffmpeg()
        code, _, error = run_process([ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'testsrc2=size=96x64:rate=30', '-t', '0.6', '-c:v', 'mpeg4', '-y', str(source)], None, 15)
        self.assertEqual(code, 0, error)
        self.native.window = WindowContext(101, 12345, 'explorer.exe', '素材')
        self.native.copy_files = (str(source),)
        self.native.selected_files = lambda window, cancel: self.native.copy_files
        self.config.set('Actions.mouse_button', 'x2')
        self.config.set('Actions.right_drag', False)
        self.config.set('Actions.order', ['explorer.paths', 'pin'])
        self.config.set('Actions.favorites', ['explorer.paths'])
        before = dict(self.config.get('Actions'))
        self.hub.apply_settings()
        def create(*args):
            dialog = ConversionDialog(*args)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            return dialog
        self.show()
        wait_until(lambda: not self.hub._visibility_task.busy)
        with patch('conversion_dialog.ConversionDialog', side_effect=create):
            self.hub.run('explorer.video_gif')
            wait_until(lambda: 'gif' in self.hub._conversion_dialogs)
            dialog = self.hub._conversion_dialogs['gif']
            QTest.mouseClick(dialog.start_btn, Qt.LeftButton)
            self.assertTrue(dialog.job.busy)
            QTest.keyClick(dialog, Qt.Key_Escape)
            self.assertFalse(dialog.isVisible())
            wait_until(lambda: not dialog.job.busy, timeout=15)
            verify_gif(source.with_suffix('.gif'))
            self.show()
            wait_until(lambda: not self.hub._visibility_task.busy)
            self.hub.run('explorer.video_gif')
            wait_until(lambda: not self.hub.panel.busy)
            self.assertIs(self.hub._conversion_dialogs['gif'], dialog)
            self.assertEqual(dialog.table.item(0, 1).text(), '成功')
            self.assertTrue(dialog.open_btn.isEnabled())
            self.assertEqual(self.config.get('Actions'), before)

    def test_plain_text_translation_uses_snapshot_without_requiring_screenshot(self):
        self.native.copy_text = "Player settings"
        self.show()
        from pro_features import TranslateDialog
        dialogs = []
        def show_hidden(dialog):
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            dialogs.append(dialog)
            self.hub.panel.set_busy(False)
            dialog._run_translation()
        with patch.object(self.hub, "_show_dialog", side_effect=show_hidden), \
                patch("pro_features.translate_text_cached", return_value="玩家设置"):
            self.hub.run("translate.selection")
            wait_until(lambda: dialogs and not dialogs[0].task.busy)
            dialog = dialogs[0]
            self.assertEqual(dialog.dst_edit.toPlainText(), "玩家设置")
            self.assertTrue(dialog.src_qimg.isNull())
            self.assertEqual(dialog.status_lbl.text(), "翻译完成")
            self.assertEqual(self.config.history_store.records(), [])
            dialog.done(0)
            dialog.task._pool.shutdown(wait=True)
            dialog.deleteLater()

    def test_capture_translation_replaces_clipboard_and_preserves_layout(self):
        self.config.set("Actions.order", ["pin", "translate.clipboard", "ocr"])
        self.config.set("Actions.favorites", ["translate.clipboard"])
        self.hub.apply_settings()
        self.assertEqual(self.hub.settings["order"], ["pin", "translate.capture", "ocr"])
        self.assertEqual(self.hub.settings["favorites"], ["translate.capture"])
        self.assertNotIn("translate.clipboard", self.hub.registry.actions)
        self.show()
        with patch("action_hub.clipboard_context", side_effect=AssertionError("截图翻译无需剪贴板")):
            self.hub.run("translate.capture")
        self.controller.execute_command.assert_called_once_with("capture-translate")
        self.assertFalse(self.hub.panel.isVisible())
        self.assertFalse(self.hub.panel.busy)

    def test_trigger_settings_and_existing_hotkey_collision(self):
        page = ActionSettingsPage(self.config)
        self.assertEqual(page.value()["mouse_button"], "x1")
        page.hotkey.setText("Ctrl+Oops")
        with self.assertRaises(ValueError):
            page.value()
        dialog = main.ConfigurationWindow(self.config, None)
        dialog.actions_page.hotkey.setText("Ctrl+1")
        with patch("PyQt5.QtWidgets.QMessageBox.warning") as warning:
            dialog._save_all()
        warning.assert_called_once()
        self.assertEqual(self.config.get("Actions.hotkey"), "Ctrl+Alt+Q")
        dialog.reject()
        page.deleteLater()

    def test_background_settings_import_is_local_and_applies_without_restart(self):
        from action_settings import action_settings, background_path
        page = ActionSettingsPage(self.config)
        self.addCleanup(page.deleteLater)
        self.assertEqual(page.value()["background_mode"], "glass")
        source = Path(self.tmp.name) / "个人图片.png"
        sample = QImage(60, 60, QImage.Format_RGB32)
        sample.fill(QColor("#205080"))
        sample.save(str(source))
        before = dict(self.config.get("Actions"))
        with patch("action_settings.QFileDialog.getOpenFileName", return_value=(str(source), "")):
            page.choose_background.click()
        self.assertEqual(self.config.get("Actions"), before)
        self.assertFalse((Path(self.tmp.name) / "Assets").exists())
        page.background_gaps.setChecked(False)
        self.assertEqual(page.background_opacity.value(), 60)
        page.background_opacity.setValue(100)
        values = page.persist_background(page.value())
        self.assertFalse(Path(values["background_image"]).is_absolute())
        self.config.set("Actions", values)
        saved = background_path(self.config, values)
        self.assertEqual(saved.read_bytes(), source.read_bytes())
        source.unlink()
        self.hub.apply_settings()
        self.assertFalse(self.hub.panel.wheel._background.isNull())
        self.assertFalse(self.hub.panel.wheel.background_gaps)
        self.show()
        wheel = self.hub.panel.wheel
        wheel.motion_enabled = False
        wheel.animate_open()
        center, outer, _ = wheel.geometry_values()
        point = wheel.mapTo(self.hub.panel, (center + QPointF(0, -outer*.59)).toPoint())
        self.assertGreater(self.hub.panel.grab().toImage().pixelColor(point).alpha(), 200)
        cached = wheel._background.cacheKey()
        scaled = wheel._background_scaled.cacheKey()
        for percent in (60, 0, 100):
            self.config.set("Actions.background_opacity", percent)
            self.hub.apply_settings()
            self.assertAlmostEqual(self.hub.panel.grab().toImage().pixelColor(point).alpha(),
                                   round(255*percent/100), delta=1)
            self.assertEqual(wheel._background.cacheKey(), cached)
            self.assertEqual(wheel._background_scaled.cacheKey(), scaled)
        self.config.set("Actions.background_gaps", True)
        self.hub.apply_settings()
        self.assertEqual(self.hub.panel.grab().toImage().pixelColor(point).alpha(), 0)
        cached = self.hub.panel.wheel._background.cacheKey()
        self.hub.apply_settings()
        self.assertEqual(self.hub.panel.wheel._background.cacheKey(), cached)
        self.assertEqual(action_settings(ConfigManager(self.tmp.name))["background_image"], values["background_image"])
        self.config.set("Actions", dict(values, background_mode="solid"))
        self.hub.apply_settings()
        self.assertTrue(self.hub.panel.wheel._background.isNull())
        with tempfile.TemporaryDirectory() as other:
            self.assertEqual(action_settings(ConfigManager(other))["background_mode"], "glass")

    def test_background_save_button_imports_and_refreshes_live_wheel(self):
        source = Path(self.tmp.name) / "背景.png"
        sample = QImage(40, 40, QImage.Format_RGB32)
        sample.fill(Qt.blue)
        sample.save(str(source))
        dialog = main.ConfigurationWindow(self.config, self.hub.apply_settings)
        self.addCleanup(dialog.deleteLater)
        with patch("action_settings.QFileDialog.getOpenFileName", return_value=(str(source), "")):
            dialog.actions_page.choose_background.click()
        dialog.actions_page.background_opacity.setValue(35)
        with patch("PyQt5.QtWidgets.QMessageBox.warning") as warning:
            dialog._save_all()
        warning.assert_not_called()
        self.assertEqual(dialog.result(), dialog.Accepted)
        self.assertEqual(self.config.get("Actions.background_mode"), "image")
        self.assertEqual(ConfigManager(self.tmp.name).get("Actions.background_opacity"), 35)
        self.assertAlmostEqual(self.hub.panel.wheel.background_opacity, .35)
        self.assertFalse(self.hub.panel.wheel._background.isNull())

    def test_background_migration_preserves_legacy_images_and_upgrades_solid(self):
        from action_settings import action_settings
        legacy = Path(self.tmp.name) / "Assets" / "action-wheel-background.png"
        legacy.parent.mkdir()
        sample = QImage(40, 40, QImage.Format_RGB32)
        sample.fill(Qt.white)
        sample.save(str(legacy))
        for prior in ({}, {"background_mode": None}):
            self.config.set("Actions", prior)
            migrated = action_settings(ConfigManager(self.tmp.name))
            self.assertEqual(migrated["background_mode"], "image")
            self.assertEqual(migrated["background_image"], "Assets/action-wheel-background.png")
        self.config.set("Actions", dict(background_mode="solid", mouse_button="x2",
                                        background_image="Assets/saved.png"))
        upgraded = ConfigManager(self.tmp.name)
        self.assertEqual(upgraded.get("Actions.background_mode"), "glass")
        self.assertEqual(upgraded.get("Actions.mouse_button"), "x2")
        self.assertEqual(upgraded.get("Actions.background_image"), "Assets/saved.png")
        self.assertEqual(action_settings(self.config)["background_mode"], "glass")

    def test_cancel_and_invalid_settings_do_not_import_selected_background(self):
        source = Path(self.tmp.name) / "待选图片.png"
        sample = QImage(40, 40, QImage.Format_RGB32)
        sample.fill(Qt.white)
        sample.save(str(source))
        dialog = main.ConfigurationWindow(self.config, None)
        self.addCleanup(dialog.deleteLater)
        before = dict(self.config.get("Actions"))
        with patch("action_settings.QFileDialog.getOpenFileName", return_value=(str(source), "")):
            dialog.actions_page.choose_background.click()
        dialog.actions_page.hotkey.setText("Ctrl+1")
        with patch("PyQt5.QtWidgets.QMessageBox.warning"):
            dialog._save_all()
        dialog.reject()
        self.assertEqual(self.config.get("Actions"), before)
        self.assertFalse((Path(self.tmp.name) / "Assets").exists())

    def _glass_settings(self, style="liquid"):
        # 切到玻璃材质；拦下后台预热线程，返回记录预热调用的 mock。
        import wheel_glass
        self.config.set("Actions.background_mode", "glass")
        self.config.set("Actions.glass_style", style)
        with patch.object(wheel_glass, "prewarm") as prewarm:
            self.hub.apply_settings()
        return prewarm

    def test_glass_background_settings_round_trip_and_rows(self):
        from action_settings import action_settings
        def shown(page, name):
            field = getattr(page, name)
            label = page._look.labelForField(field)
            return field.isVisibleTo(page) and (label is None or label.isVisibleTo(page))
        rows = ("glass_style", "glass_note", "background_gaps", "background_opacity")
        page = ActionSettingsPage(self.config)
        self.addCleanup(page.deleteLater)
        self.assertEqual(page.value()["background_mode"], "glass")
        self.assertEqual([page.background_mode.itemData(i) for i in range(page.background_mode.count())],
                         ["glass", "image"])
        self.assertEqual([shown(page, name) for name in rows], [True, True, False, False])
        self.assertEqual(page.background_name.text(), "使用玻璃材质")
        self.assertEqual([page.glass_style.itemText(i) for i in range(page.glass_style.count())],
                         ["液态玻璃", "折中", "经典毛玻璃"])
        self.assertEqual(page.glass_style.currentData(), "liquid")
        page.glass_style.setCurrentIndex(page.glass_style.findData("frosted"))
        values = page.persist_background(page.value())
        self.assertEqual((values["background_mode"], values["glass_style"], values["background_image"]),
                         ("glass", "frosted", ""))
        self.config.set("Actions", values)
        stored = action_settings(ConfigManager(self.tmp.name))
        self.assertEqual((stored["background_mode"], stored["glass_style"]), ("glass", "frosted"))
        again = ActionSettingsPage(self.config)
        self.addCleanup(again.deleteLater)
        self.assertEqual((again.background_mode.currentData(), again.glass_style.currentData()),
                         ("glass", "frosted"))
        self.assertEqual([shown(again, name) for name in rows], [True, True, False, False])
        again.background_mode.setCurrentIndex(again.background_mode.findData("image"))
        self.assertEqual([shown(again, name) for name in rows], [False, False, True, True])
        # 配置被手动改坏时回到默认外观，列表等不可哈希的值也不会报错。
        for mode, style, expected in (("chrome", "frosted", ("glass", "frosted")),
                                      ("glass", "neon", ("glass", "liquid")),
                                      (["glass"], 3, ("glass", "liquid"))):
            self.config.set("Actions.background_mode", mode)
            self.config.set("Actions.glass_style", style)
            settings = action_settings(self.config)
            self.assertEqual((settings["background_mode"], settings["glass_style"]), expected)

    def test_glass_present_captures_behind_wheel_before_show(self):
        import math
        import numpy as np
        import wheel_glass
        prewarm = self._glass_settings("balanced")
        self.assertTrue(prewarm.call_args_list)
        self.assertTrue(all(call.args[0][4] == "balanced" for call in prewarm.call_args_list))
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        built = {}
        def geometry(key):
            if key not in built:
                built[key] = wheel_glass.build_geometry(key)
            return built[key]
        calls = []
        def capture(x, y, width, height, margin, bounds):
            calls.append((QPoint(x, y), width, height, margin, panel.isVisible()))
            shot = np.zeros((height + 2 * margin, width + 2 * margin, 4), np.uint8)
            shot[..., 2] = 220  # BGRA：偏红的背景
            return shot
        with patch.object(wheel_glass, "cached_geometry", side_effect=geometry), \
                patch.object(wheel_glass, "transparency_enabled", return_value=True), \
                patch.object(wheel_glass, "capture", side_effect=capture):
            self.show()
        # 截图发生在显示之前，范围正好是轮盘控件所在的屏幕矩形，四周带模糊所需的边距。
        self.assertEqual(len(calls), 1)
        origin, width, height, margin, visible = calls[0]
        self.assertFalse(visible)
        self.assertEqual(origin, panel.geometry().topLeft() + wheel.pos())
        self.assertEqual((width, height), (wheel.width(), wheel.height()))
        self.assertEqual(margin, wheel_glass.sampling("balanced", min(width, height))[1])
        self.assertIsNotNone(wheel._active_glass())
        self.assertEqual(len(panel.last_glass_timing), 3)
        wheel.motion_enabled = False
        wheel.animate_open()
        image = panel.grab().toImage()
        center, outer, inner = wheel.geometry_values()
        def pixel(offset):
            return image.pixelColor(wheel.mapTo(panel, (center + offset).toPoint()))
        # 中心圆上方（避开标题文字）和 0 号扇区左侧（避开图标、名称和收藏星标）都是不透明的偏红玻璃。
        angle = math.radians(14)
        for offset in (QPointF(0, -(inner - ui_theme.S(5)) * .7),
                       QPointF(-math.sin(angle) * outer * .5, -math.cos(angle) * outer * .5)):
            color = pixel(offset)
            self.assertGreater(color.alpha(), 200)
            self.assertGreater(color.red(), color.blue() + 40)
        # 内外圈之间的缝隙露出背后的桌面，只有很淡的投影。
        self.assertLess(pixel(QPointF(0, -outer * .59)).alpha(), 150)

    def test_glass_without_cached_geometry_opens_static_and_prewarms(self):
        import wheel_glass
        self._glass_settings()
        wheel = self.hub.panel.wheel
        with patch.object(wheel_glass, "cached_geometry", return_value=None), \
                patch.object(wheel_glass, "transparency_enabled", return_value=True), \
                patch.object(wheel_glass, "prewarm") as prewarm, \
                patch.object(wheel_glass, "capture") as capture:
            self.show()
        # 几何缓存还没生成时本次用静态玻璃，不截图，并在后台补上当前尺寸的缓存。
        capture.assert_not_called()
        self.assertIsNone(wheel._active_glass())
        prewarm.assert_called_once_with(wheel_glass.geometry_key(
            wheel.width(), wheel.height(), ui_theme.S(8), ui_theme.S(5), "liquid"))

    def test_glass_falls_back_to_static_when_transparency_off_or_capture_fails(self):
        import wheel_glass
        self._glass_settings()
        panel, wheel = self.hub.panel, self.hub.panel.wheel
        geo = SimpleNamespace(width=1, height=1, margin=0, style="liquid", shadows=())
        stale = QImage(64, 64, QImage.Format_RGB32)
        stale.fill(Qt.red)
        wheel.set_glass(stale)
        with patch.object(wheel_glass, "cached_geometry", return_value=geo), \
                patch.object(wheel_glass, "transparency_enabled", return_value=False), \
                patch.object(wheel_glass, "capture") as capture:
            self.show()
        # 系统「透明效果」关闭：不截图，旧快照也不再使用。
        capture.assert_not_called()
        self.assertIsNone(wheel._glass_brush)
        for dark in (True, False):
            brush = wheel._static_glass(dark)
            stops = brush.gradient().stops()
            self.assertTrue(all(color.alpha() == 255 for _, color in stops))
            self.assertGreater(stops[0][1].lightness(), stops[2][1].lightness())
        with patch.object(wheel, "_static_glass", wraps=wheel._static_glass) as fallback:
            wheel.grab()
            self.assertTrue(fallback.called)
        for first in (True, False):
            panel.hide()
            wheel.set_glass(stale)
            with patch.object(wheel_glass, "cached_geometry", return_value=geo), \
                    patch.object(wheel_glass, "transparency_enabled", return_value=True), \
                    patch.object(wheel_glass, "capture", side_effect=OSError("截图失败")) as capture:
                # 截图失败照常弹出静态玻璃轮盘；第一次写 WARNING，之后降为 DEBUG，不刷屏。
                with (self.assertLogs("action_panel", "WARNING") if first
                      else self.assertNoLogs("action_panel", "WARNING")):
                    self.show()
            capture.assert_called_once()
            self.assertIsNone(wheel._glass_brush)
            self.assertTrue(panel.isVisible())

    def test_glass_reposition_flushes_compositor_before_capture(self):
        import wheel_glass
        from action_panel import ActionPanel
        self._glass_settings()
        panel = self.hub.panel
        geo = SimpleNamespace(width=1, height=1, margin=0, style="liquid", shadows=())
        order = []
        with patch.object(wheel_glass, "cached_geometry", return_value=geo), \
                patch.object(wheel_glass, "transparency_enabled", return_value=True), \
                patch.object(wheel_glass, "flush_compositor", side_effect=lambda: order.append("flush")), \
                patch.object(wheel_glass, "capture", side_effect=lambda *args: order.append("capture")), \
                patch.object(wheel_glass, "render", return_value=QImage()):
            self.show()
            self.assertEqual(order, ["capture"])
            del order[:]
            # 轮盘开着时换位置再按：先隐藏旧轮盘，等合成器刷新后再截图，玻璃里不会留下旧轮盘。
            self.hub._mouse_open(self.native.window, (520, 420))
            self.assertTrue(panel.isVisible())
            self.assertEqual(order, ["flush", "capture"])
            del order[:]
            panel.hide()
            panel._hidden_at -= ActionPanel.GLASS_SETTLE_S + 1
            self.show()
            self.assertEqual(order, ["capture"])

    def test_apply_settings_syncs_glass_mode_and_prewarms_only_for_glass(self):
        import wheel_glass
        wheel = self.hub.panel.wheel
        with patch.object(wheel_glass, "prewarm") as prewarm:
            self.hub.apply_settings()
        self.assertTrue(prewarm.called)
        self.assertEqual((wheel.background_mode, wheel.glass_style), ("glass", "liquid"))
        image = QImage(64, 64, QImage.Format_RGB32)
        image.fill(Qt.red)
        wheel.set_glass(image)
        self.assertIsNotNone(wheel._glass_brush)
        # 切到玻璃材质：同步模式与风格、丢弃旧快照，并按各块屏幕的轮盘尺寸预热（去重、有上限）。
        prewarm = self._glass_settings("frosted")
        self.assertEqual((wheel.background_mode, wheel.glass_style), ("glass", "frosted"))
        self.assertIsNone(wheel._glass_brush)
        keys = [call.args[0] for call in prewarm.call_args_list]
        self.assertTrue(0 < len(keys) <= wheel_glass.CACHE_LIMIT)
        self.assertEqual(len(keys), len(set(keys)))
        for key in keys:
            self.assertEqual(key[0], key[1])
            self.assertEqual(key[2:], (ui_theme.S(8), ui_theme.S(5), "frosted"))
        self.config.set("Actions.background_mode", "image")
        with patch.object(wheel_glass, "prewarm") as prewarm:
            self.hub.apply_settings()
        prewarm.assert_not_called()
        self.assertEqual(wheel.background_mode, "image")

    def test_panel_bounds_render_and_warm_open_timings(self):
        old = ui_theme._scale_cache
        timings = []
        try:
            for scale in (1, 1.5, 2):
                ui_theme._scale_cache = scale
                for mode in ("light", "dark"):
                    ui_theme.set_theme_mode(mode)
                    ui_theme.apply_app_theme(APP)
                    # 控件固定尺寸随创建时缩放，使用新窗口验证。
                    from action_panel import ActionPanel
                    panel = ActionPanel(ActionRegistry())
                    panel.setAttribute(Qt.WA_DontShowOnScreen)
                    panel.present("photoshop", [], ["capture"], QPoint(99999, 99999))
                    APP.processEvents()
                    self.assertTrue(panel.screen().availableGeometry().contains(panel.geometry()))
                    QTest.qWait(260)
                    for slot in range(12):
                        self.assertEqual(panel.wheel.index_at(panel.wheel.slot_point(slot)), slot)
                    for button in panel.findChildren(QPushButton):
                        if button.isVisible():
                            bounds = QRect(button.mapTo(panel, QPoint()), button.size())
                            self.assertTrue(panel.rect().contains(bounds))
                    panel.grab().save(str(OUTPUT / f"actions-{mode}-{scale:g}.png"))
                    panel.hide()
                    panel.deleteLater()
            ui_theme._scale_cache = 1
            for i in range(30):
                self.hub.show(point=QPoint(300, 200))
                APP.processEvents()
                timings.append(self.hub.last_show_ms)
                self.hub.panel.hide()
            (OUTPUT / "panel-performance.json").write_text(json.dumps({
                "runs": len(timings), "median_prepare_and_show_ms": statistics.median(timings),
                "max_prepare_and_show_ms": max(timings),
                "boundary": "hidden Qt render; excludes physical mouse hook scheduling and real display latency"
            }, indent=2), encoding="utf-8")
            self.assertLess(statistics.median(timings), 100)
        finally:
            ui_theme._scale_cache = old
            ui_theme.apply_app_theme(APP)


if __name__ == "__main__":
    unittest.main(verbosity=2)
