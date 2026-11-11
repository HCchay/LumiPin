"""对话框跟随目标：只认最近用过、仍在当前桌面上的资源管理器窗口的当前标签；
对话框打开期间只有资源管理器那边换了位置才重新跳转。全部用假的系统接口，不操作任何真实窗口。"""
import ctypes
import os
import sys
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from search_core import interop as i  # noqa: E402

Host = i.FileAppPluginHost


def handle(value):
    return value.value if hasattr(value, "value") else value


class FollowTargetTests(unittest.TestCase):
    """_query_follow_target / _pick_active_tab / _match_tab_by_title 的选择规则。"""

    def setUp(self):
        self.addCleanup(patch.stopall)
        self.user = Mock()
        patch.object(i, "user32", self.user).start()
        self.order = []  # EnumWindows 给出的 Z 序
        self.windows = {}  # hwnd -> 窗口状态
        self.tabs = []  # (窗口 HWND, 标题, 路径, 标签页窗口)
        self.active_view = {}
        self.user.EnumWindows.side_effect = lambda cb, data: [cb(h, 0) for h in self.order]
        self.user.IsWindowVisible.side_effect = lambda h: self.windows[handle(h)]["visible"]
        self.user.IsIconic.side_effect = lambda h: self.windows[handle(h)]["iconic"]
        patch.object(i, "_window_cloaked", side_effect=lambda h: self.windows[h]["cloaked"]).start()
        self.tab_view = patch.object(
            i, "_active_tab_view", side_effect=lambda h: self.active_view.get(h, 0)
        ).start()
        patch.object(
            Host, "get_window_class", side_effect=lambda h: self.windows.get(h, {}).get("cls", "")
        ).start()
        patch.object(
            Host, "get_window_title", side_effect=lambda h: self.windows.get(h, {}).get("title", "")
        ).start()
        self.read = patch.object(
            Host,
            "_read_shell_tabs",
            side_effect=lambda only_hwnd=0: [t for t in self.tabs if not only_hwnd or t[0] == only_hwnd],
        ).start()
        patch.object(Host, "_last_active_explorer_hwnd", 0).start()
        patch.object(Host, "_last_active_explorer_folder", None).start()
        patch.object(Host, "_last_active_explorer_title", None).start()

    def add_window(self, hwnd, title, *, iconic=False, cloaked=False, visible=True, cls="CabinetWClass"):
        self.order.append(hwnd)
        self.windows[hwnd] = {
            "title": title, "iconic": iconic, "cloaked": cloaked, "visible": visible, "cls": cls,
        }

    def follow(self, last=None, preferred=0):
        if last is not None:
            Host._last_active_explorer_hwnd = last
        return Host.query_opened_explorer_folders(
            preferred_explorer_hwnd=preferred, follow_target_only=True
        )

    def test_all_minimized_has_no_target_and_reads_nothing(self):
        self.add_window(1, "A - 文件资源管理器", iconic=True)
        self.add_window(2, "B - 文件资源管理器", iconic=True)
        self.tabs = [(1, "A", "C:\\A", 0), (2, "B", "C:\\B", 0)]
        for last in (0, 1, 2):
            with self.subTest(last=last):
                self.assertEqual(self.follow(last), [])
        self.read.assert_not_called()

    def test_last_window_minimized_closed_or_on_other_desktop_does_not_fall_back(self):
        self.add_window(1, "A - 文件资源管理器", iconic=True)
        self.add_window(2, "B - 文件资源管理器", cloaked=True)
        self.add_window(3, "C - 文件资源管理器")
        self.tabs = [(1, "A", "C:\\A", 0), (2, "B", "C:\\B", 0), (3, "C", "C:\\C", 0)]
        for last in (1, 2, 99):  # 99：已经关掉的窗口
            with self.subTest(last=last):
                self.assertEqual(self.follow(last), [])
        self.read.assert_not_called()
        self.assertEqual(self.follow(3), [("C", "C:\\C")])

    def test_without_history_uses_topmost_eligible_window(self):
        self.add_window(1, "A - 文件资源管理器", iconic=True)
        self.add_window(2, "B - 文件资源管理器", cloaked=True)
        self.add_window(3, "D - 文件资源管理器", visible=False)
        self.add_window(4, "记事本", cls="Notepad")
        self.add_window(5, "E - 文件资源管理器")
        self.add_window(6, "F - 文件资源管理器")
        self.tabs = [(h, n, "C:\\" + n, 0) for h, n in ((1, "A"), (2, "B"), (3, "D"), (5, "E"), (6, "F"))]
        self.assertEqual(self.follow(0), [("E", "C:\\E")])
        self.read.assert_called_once_with(only_hwnd=5)
        for hwnd in (5, 6):
            self.windows[hwnd]["iconic"] = True
        self.assertEqual(self.follow(0), [])

    def test_preferred_window_becomes_the_last_used_one(self):
        self.add_window(1, "A - 文件资源管理器")
        self.add_window(2, "B - 文件资源管理器")
        self.tabs = [(1, "A", "C:\\A", 0), (2, "B", "C:\\B", 0)]
        self.assertEqual(self.follow(1), [("A", "C:\\A")])
        self.assertEqual(self.follow(preferred=2), [("B", "C:\\B")])
        self.assertEqual(Host._last_active_explorer_hwnd, 2)

    def test_current_tab_outside_real_folder_does_not_fall_back_to_background_tab(self):
        self.add_window(1, "此电脑 和另外 1 个标签页 - 文件资源管理器")
        self.tabs = [(1, "此电脑", "", 11), (1, "Assets", "C:\\P\\Assets", 12)]
        self.active_view[1] = 11
        self.assertEqual(self.follow(1), [])
        self.tabs = [(1, "此电脑", "", 0)]
        self.assertEqual(self.follow(1), [])

    def test_tab_window_tells_apart_same_named_folders(self):
        self.add_window(1, "Assets 和另外 1 个标签页 - 文件资源管理器")
        self.tabs = [(1, "Assets", "C:\\A\\Assets", 11), (1, "Assets", "C:\\B\\Assets", 12)]
        self.active_view[1] = 12
        self.assertEqual(self.follow(1), [("Assets", "C:\\B\\Assets")])
        self.active_view[1] = 11
        self.assertEqual(self.follow(1), [("Assets", "C:\\A\\Assets")])

    def test_unmatched_tab_window_is_unknown_not_empty(self):
        # 标题本来能认出 Spine，但读得到标签页窗口时只信标签页窗口，对不上就算这一轮读不准
        self.add_window(1, "Spine 和另外 1 个标签页 - 文件资源管理器")
        self.tabs = [(1, "Spine", "C:\\X\\Spine", 11), (1, "Other", "C:\\X\\Other", 12)]
        for active in (0, 99):  # 找不到唯一可见的标签窗口 / 可见的标签窗口对不上任何一项
            with self.subTest(active=active):
                self.active_view[1] = active
                self.assertIsNone(self.follow(1))

    def test_title_decides_when_tab_windows_are_unavailable(self):
        self.add_window(1, "")
        self.tabs = [(1, "Spine", "C:\\X\\Spine", 0), (1, "Spine - 副本", "C:\\X\\Spine - 副本", 0)]
        for title, expected in (
            ("Spine - 副本 和另外 1 个标签页 - 文件资源管理器", [("Spine - 副本", "C:\\X\\Spine - 副本")]),
            ("Spine 和另外 1 个标签页 - 文件资源管理器", [("Spine", "C:\\X\\Spine")]),
            ("Spine2 和另外 1 个标签页 - 文件资源管理器", None),
        ):
            with self.subTest(title=title):
                self.windows[1]["title"] = title
                self.assertEqual(self.follow(1), expected)
        self.tab_view.assert_not_called()

    def test_title_tie_between_same_named_folders_is_unknown(self):
        self.add_window(1, "Assets 和另外 1 个标签页 - 文件资源管理器")
        self.tabs = [(1, "Assets", "C:\\A\\Assets", 0), (1, "Assets", "C:\\B\\Assets", 0)]
        self.assertIsNone(self.follow(1))
        # 同一个文件夹开了两个标签不算平局
        self.tabs = [(1, "Assets", "C:\\A\\Assets", 0), (1, "Assets", "c:\\a\\assets", 0)]
        self.assertEqual(self.follow(1), [("Assets", "C:\\A\\Assets")])

    def test_title_match_accepts_whole_names_and_full_path_titles_only(self):
        match = Host._match_tab_by_title
        tab = (1, "Spine", "C:\\Spine", 0)
        self.assertEqual(match("Spine", [tab]), tab)
        self.assertEqual(match("Spine - 文件资源管理器", [tab]), tab)
        self.assertIsNone(match("Spine2 - 文件资源管理器", [tab]))
        self.assertIsNone(match("", [tab]))
        # 标题栏显示完整路径时按路径认；上级目录 C:\X 只是前缀，不会被认中
        assets = (1, "Assets", "C:\\X\\Assets", 0)
        parent = (1, "X", "C:\\X", 0)
        self.assertEqual(match("C:\\X\\Assets - 文件资源管理器", [parent, assets]), assets)

    def test_single_tab_is_used_without_checking_tab_windows(self):
        self.add_window(1, "随便什么标题")
        self.tabs = [(1, "Spine", "C:\\X\\Spine", 0)]
        self.assertEqual(self.follow(1), [("Spine", "C:\\X\\Spine")])
        self.tab_view.assert_not_called()

    def test_unreadable_tabs_are_unknown(self):
        self.add_window(1, "A - 文件资源管理器")
        self.add_window(2, "B - 文件资源管理器")
        self.tabs = [(2, "B", "C:\\B", 0)]  # 只读到了别的窗口
        self.assertIsNone(self.follow(1))
        self.tabs = []
        self.assertIsNone(self.follow(1))

    def test_default_mode_still_lists_minimized_windows_and_skips_non_folders(self):
        self.add_window(1, "A - 文件资源管理器", iconic=True)
        self.add_window(2, "B 和另外 1 个标签页 - 文件资源管理器")
        self.tabs = [(1, "A", "C:\\A", 0), (2, "此电脑", "", 0), (2, "B", "C:\\B", 0)]
        self.assertEqual(Host.query_opened_explorer_folders(), [("A", "C:\\A"), ("B", "C:\\B")])
        self.read.assert_called_once_with()


HRESULT = ctypes.c_long
E_FAIL = -2147467259  # 0x80004005
QI_PROTO = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(i.GUID), ctypes.POINTER(ctypes.c_void_p))
RELEASE_PROTO = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
QUERY_SERVICE_PROTO = ctypes.WINFUNCTYPE(
    HRESULT, ctypes.c_void_p, ctypes.POINTER(i.GUID), ctypes.POINTER(i.GUID), ctypes.POINTER(ctypes.c_void_p)
)
GET_WINDOW_PROTO = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.POINTER(wintypes.HWND))


class FakeComObject:
    """用 ctypes 拼出的最小 COM 对象：vtable 槽位放 Python 回调，用来核对槽位下标与释放次数。"""

    def __init__(self, slots):
        self._callbacks = {index: proto(fn) for index, (proto, fn) in slots.items()}
        self._vtable = (ctypes.c_void_p * (max(slots) + 1))()
        for index, callback in self._callbacks.items():
            self._vtable[index] = ctypes.cast(callback, ctypes.c_void_p).value
        self._object = (ctypes.c_void_p * 1)(ctypes.addressof(self._vtable))
        self.ptr = ctypes.addressof(self._object)


def guid_text(guid):
    tail = "".join("%02X" % b for b in guid.Data4[2:])
    return "{%08X-%04X-%04X-%02X%02X-%s}" % (
        guid.Data1, guid.Data2, guid.Data3, guid.Data4[0], guid.Data4[1], tail,
    )


class NativeHelperTests(unittest.TestCase):
    """_window_cloaked / _active_tab_view / _shell_tab_view_hwnd 的底层调用；全部用假的系统接口。"""

    def test_window_cloaked_reads_dwm_cloaked_attribute(self):
        dwm = Mock()

        def reply(hr, value):
            def fake(hwnd, attr, ref, size):
                ref._obj.value = value
                return hr
            return fake

        with patch.object(i, "dwmapi", dwm):
            for hr, value, expected in ((0, 2, True), (0, 0, False), (-2147024809, 2, False)):
                with self.subTest(hr=hr, value=value):
                    dwm.DwmGetWindowAttribute.side_effect = reply(hr, value)
                    self.assertIs(i._window_cloaked(7), expected)
            hwnd, attr, _, size = dwm.DwmGetWindowAttribute.call_args.args
            self.assertEqual((handle(hwnd), handle(attr), handle(size)), (7, 14, 4))
            dwm.DwmGetWindowAttribute.side_effect = OSError("dwm 不可用")
            self.assertFalse(i._window_cloaked(7))

    def test_active_tab_view_requires_exactly_one_visible_tab_window(self):
        user = Mock()
        children = []
        visible = {}
        lookups = []

        def find(parent, after, class_name, title):
            lookups.append((handle(parent), class_name, title))
            index = 0 if after is None else children.index(after) + 1
            return children[index] if index < len(children) else None

        user.FindWindowExW.side_effect = find
        user.IsWindowVisible.side_effect = lambda h: visible[handle(h)]
        with patch.object(i, "user32", user):
            for kids, shown, expected in (
                ([], {}, 0),
                ([21, 22], {21: True, 22: False}, 21),
                ([21, 22], {21: False, 22: True}, 22),
                ([21, 22], {21: True, 22: True}, 0),
                ([21], {21: False}, 0),
            ):
                with self.subTest(kids=kids, shown=shown):
                    children[:] = kids
                    visible.clear()
                    visible.update(shown)
                    self.assertEqual(i._active_tab_view(5), expected)
        self.assertEqual({lookup for lookup in lookups}, {(5, "ShellTabWindowClass", None)})

    def make_objects(self, qi_hr=0, qs_hr=0, gw_hr=0):
        log = {"qi": [], "qs": [], "released": []}

        def release(this):
            log["released"].append(this)
            return 0

        def get_window(this, out):
            if gw_hr >= 0:
                out[0] = 0x4444
            return gw_hr

        browser = FakeComObject({2: (RELEASE_PROTO, release), 3: (GET_WINDOW_PROTO, get_window)})

        def query_service(this, sid, iid, out):
            log["qs"].append((bytes(sid.contents), bytes(iid.contents)))
            if qs_hr >= 0:
                out[0] = browser.ptr
            return qs_hr

        provider = FakeComObject({2: (RELEASE_PROTO, release), 3: (QUERY_SERVICE_PROTO, query_service)})

        def query_interface(this, iid, out):
            log["qi"].append(bytes(iid.contents))
            if qi_hr >= 0:
                out[0] = provider.ptr
            return qi_hr

        item = FakeComObject({0: (QI_PROTO, query_interface)})
        return item, provider, browser, log

    def test_shell_tab_view_hwnd_walks_service_provider_and_releases(self):
        item, provider, browser, log = self.make_objects()
        self.assertEqual(i._shell_tab_view_hwnd(item.ptr), 0x4444)
        self.assertEqual(log["qi"], [bytes(i.IID_IServiceProvider)])
        self.assertEqual(log["qs"], [(bytes(i.IID_IShellBrowser), bytes(i.IID_IShellBrowser))])
        self.assertEqual(log["released"], [browser.ptr, provider.ptr])

    def test_shell_tab_view_hwnd_failures_return_zero_and_release_what_was_acquired(self):
        for failed in ("qi", "qs", "gw"):
            with self.subTest(failed=failed):
                item, provider, browser, log = self.make_objects(
                    **{failed + "_hr": E_FAIL}
                )
                self.assertEqual(i._shell_tab_view_hwnd(item.ptr), 0)
                expected = {"qi": [], "qs": [provider.ptr], "gw": [browser.ptr, provider.ptr]}[failed]
                self.assertEqual(log["released"], expected)

    def test_interface_ids_match_the_system_definitions(self):
        self.assertEqual(guid_text(i.IID_IServiceProvider), "{6D5140C1-7436-11CE-8034-00AA006009FA}")
        self.assertEqual(guid_text(i.IID_IShellBrowser), "{000214E2-0000-0000-C000-000000000046}")
        try:
            import pythoncom
            from win32com.shell import shell
        except ImportError:
            return
        self.assertEqual(guid_text(i.IID_IServiceProvider), str(pythoncom.IID_IServiceProvider))
        self.assertEqual(guid_text(i.IID_IShellBrowser), str(shell.IID_IShellBrowser))


A, B, MINE = "C:\\A", "C:\\B", "C:\\Mine"
DIALOG, EXPLORER, OTHER = 100, 10, 50


class FollowMonitorTests(unittest.TestCase):
    """监视器只在资源管理器那边换了位置时跳转；读不准时沿用上一轮读准的目标。"""

    def setUp(self):
        self.addCleanup(patch.stopall)
        # 用 time.sleep(0.15) 驱动轮询节拍，走固定轮询路径
        patch.dict(os.environ, {"LUMIPIN_POLLING": "1"}).start()
        self.user = Mock()
        patch.object(i, "user32", self.user).start()
        self.clock = [10.0]
        patch.object(i.time, "monotonic", side_effect=lambda: self.clock[0]).start()
        patch.object(Host, "is_legacy_folder_dialog", return_value=False).start()
        patch.object(Host, "dialog_folder_matches", side_effect=lambda a, b: a == b).start()

    def run_frames(self, frames, alive=lambda step: True):
        """frames：(前台窗口, 跟随目标, 本轮之后用户在对话框里自己换到的目录)；目标为 None 表示这一轮读不准。"""
        monitor = i.FileDialogAutoSwitchMonitor()
        monitor._running = True
        step = [0]
        current = ["C:\\initial"]
        calls = []
        self.user.IsWindow.side_effect = lambda h: alive(step[0])
        self.user.GetForegroundWindow.side_effect = lambda: frames[step[0]][0]
        self.user.EnumWindows.side_effect = lambda cb, data: cb(DIALOG, 0) if alive(step[0]) else None
        self.user.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(
            ctypes.cast(p, ctypes.POINTER(wintypes.DWORD)).contents, "value", 999
        )

        def query(preferred_explorer_hwnd=0, follow_target_only=False):
            calls.append((step[0], preferred_explorer_hwnd, follow_target_only))
            if not follow_target_only:
                return []
            target = frames[step[0]][1]
            if target is None:
                return None
            return [("folder", target)] if target else []

        def navigate(hwnd, target):
            current[0] = target
            return True

        def tick(delay):
            if delay != 0.15:
                return
            frame = frames[step[0]]
            if len(frame) > 2 and frame[2]:
                current[0] = frame[2]
            step[0] += 1
            self.clock[0] += 1
            if step[0] == len(frames):
                monitor.stop()

        classes = {DIALOG: "#32770", EXPLORER: "CabinetWClass"}
        with patch.object(i.ShellInterop, "attach_to_default_desktop"), \
                patch.object(i.ole32, "CoInitialize"), \
                patch.object(i.time, "sleep", side_effect=tick), \
                patch.object(Host, "get_window_class", side_effect=lambda h: classes.get(h, "SpineWindow")), \
                patch.object(Host, "_check_is_file_dialog", return_value=True), \
                patch.object(Host, "is_dialog_ready", return_value=True), \
                patch.object(Host, "get_window_title", return_value="选择文件夹"), \
                patch.object(Host, "query_opened_explorer_folders", side_effect=query), \
                patch.object(Host, "get_dialog_current_folder", side_effect=lambda h: current[0]), \
                patch.object(Host, "jump_file_dialog_to_path", side_effect=navigate) as jump:
            monitor._poll_loop()
        self.user.SetForegroundWindow.assert_not_called()
        return [c.args[1] for c in jump.call_args_list], current[0], calls, monitor

    def test_no_target_when_dialog_opens_leaves_it_where_the_app_put_it(self):
        jumps, current, _, _ = self.run_frames([(OTHER, ""), (DIALOG, ""), (DIALOG, "")])
        self.assertEqual(jumps, [])
        self.assertEqual(current, "C:\\initial")

    def test_glancing_at_explorer_does_not_pull_back_manual_choice(self):
        jumps, current, calls, _ = self.run_frames([
            (DIALOG, A),
            (DIALOG, A, MINE),  # 用户在对话框里自己换到 Mine
            (EXPLORER, A),  # 切去资源管理器看一眼，目标没变
            (DIALOG, A),  # 回到对话框
            (DIALOG, A),
        ])
        self.assertEqual(jumps, [A])
        self.assertEqual(current, MINE)
        # 第 2 步只问跟随目标；前台是资源管理器的那一轮，第 1 步先按默认方式记下最近用过的窗口
        self.assertEqual([c for c in calls if not c[2]], [(2, EXPLORER, False)])
        self.assertEqual([c[:2] for c in calls if c[2]], [(0, 0), (1, 0), (2, EXPLORER), (3, 0), (4, 0)])

    def test_explorer_moving_elsewhere_is_followed(self):
        jumps, current, _, _ = self.run_frames([(DIALOG, A), (DIALOG, A, MINE), (EXPLORER, B), (DIALOG, B)])
        self.assertEqual(jumps, [A, B])
        self.assertEqual(current, B)

    def test_restoring_minimized_explorer_follows_again(self):
        jumps, current, _, _ = self.run_frames([
            (DIALOG, A),
            (DIALOG, A, MINE),
            (OTHER, ""),  # 资源管理器被最小化：没有目标，不跳
            (DIALOG, ""),
            (EXPLORER, A),  # 恢复并点了一下：目标从空变回 A，重新跟随
            (DIALOG, A),
        ])
        self.assertEqual(jumps, [A, A])
        self.assertEqual(current, A)

    def test_unknown_reads_keep_previous_target(self):
        jumps, current, _, monitor = self.run_frames([
            (DIALOG, A),
            (DIALOG, A, MINE),
            (DIALOG, None),  # 资源管理器正忙，这一轮读不准
            (DIALOG, A),
            (EXPLORER, None),
            (DIALOG, A),
        ])
        self.assertEqual(jumps, [A])
        self.assertEqual(current, MINE)
        self.assertEqual(monitor._follow_folders, {DIALOG: [("folder", A)]})

    def test_unknown_first_reads_wait_for_a_real_target(self):
        jumps, current, _, _ = self.run_frames([(DIALOG, None), (DIALOG, None), (DIALOG, A)])
        self.assertEqual(jumps, [A])
        self.assertEqual(current, A)

    def test_closed_dialog_drops_remembered_state(self):
        _, _, _, monitor = self.run_frames(
            [(DIALOG, A), (OTHER, A), (OTHER, A)], alive=lambda step: step < 1
        )
        self.assertEqual(monitor._follow_folders, {})
        self.assertEqual(monitor._requested_dialog_folders, {})
        self.assertEqual(monitor._switched_dialog_hwnds, {})


if __name__ == "__main__":
    unittest.main()
