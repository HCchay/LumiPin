"""目录框导航前后控件可见性变化时，不得误入确认选择的分支。"""
import ctypes
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from search_core import interop as i


def hwnd(value):
    return value.value if hasattr(value, "value") else value


class DialogRoutingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.user = Mock()
        self.user.IsWindow.return_value = True
        self.addCleanup(patch.stopall)
        patch.object(i, "user32", self.user).start()
        patch.object(i.FileAppPluginHost, "get_dialog_current_folder", return_value="").start()

    def controls(self, items):
        self.user.EnumChildWindows.side_effect = lambda parent, cb, data: [cb(h, 0) for h in items]
        self.user.GetDlgCtrlID.side_effect = lambda h: items[hwnd(h)][1]
        self.user.IsWindowVisible.side_effect = lambda h: items[hwnd(h)][2]
        patch.object(i.FileAppPluginHost, "get_window_class", side_effect=lambda h: items[hwnd(h)][0]).start()

    def file_name_edit(self, *, read_timeout=False, reject_write=False, replaced_text=None, confirm_timeout=False):
        self.controls({20: ("Edit", 1148, True)})
        self.file_name = "原文件名.psd"

        def dispatch(handle, message, wp, lp, flags, timeout, result):
            if message == i.WM_GETTEXTLENGTH:
                if read_timeout:
                    return 0
                result._obj.value = len(self.file_name)
            elif message == i.WM_GETTEXT:
                count = min(len(self.file_name), wp - 1)
                buf = ctypes.create_unicode_buffer(self.file_name[:count])
                ctypes.memmove(lp, buf, ctypes.sizeof(buf))
                result._obj.value = count
            elif message == i.WM_SETTEXT:
                result._obj.value = int(not reject_write)
                if not reject_write:
                    self.file_name = ctypes.wstring_at(lp) if replaced_text is None else replaced_text
            elif message == i.WM_COMMAND and confirm_timeout:
                return 0
            return 1

        self.user.SendMessageTimeoutW.side_effect = dispatch

        def unbounded(handle, message, wp, lp):
            result = ctypes.c_size_t()
            dispatch(handle, message, wp, lp, 0, 0, ctypes.byref(result))
            return result.value

        self.user.SendMessageW.side_effect = unbounded

    def message_sequence(self):
        return [call.args[1] for call in self.user.SendMessageTimeoutW.call_args_list]

    def test_folder_remains_folder_after_bottom_edit_becomes_hidden(self):
        for visible in (True, False):
            with self.subTest(visible=visible):
                self.controls({10:("Edit",1152,visible),20:("Edit",41477,True)})
                with patch.object(i.FileAppPluginHost,"navigate_dialog_via_address_bar",return_value=True) as nav:
                    self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
                    nav.assert_called_once_with(100,self.directory.name,can_navigate=None)
                self.user.SendMessageW.assert_not_called()
                self.user.SendMessageTimeoutW.assert_not_called()

    def test_unknown_or_address_only_edit_never_receives_confirmation(self):
        for control_id in (0, 41477, 999):
            with self.subTest(control_id=control_id):
                self.controls({20:("Edit",control_id,True)})
                self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
                self.user.SendMessageW.assert_not_called()
                self.user.SendMessageTimeoutW.assert_not_called()

    def test_legacy_browse_with_edit_uses_selection_message_only(self):
        self.controls({10:("SHBrowseForFolder ShellNameSpace Control",0,True),20:("Edit",1152,True)})
        self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
        self.assertEqual(self.user.SendMessageW.call_args.args[1],i.BFFM_SETSELECTIONW)
        self.user.SendMessageTimeoutW.assert_not_called()
        self.user.PostMessageW.assert_not_called()

    def test_unavailable_folder_address_does_not_fall_back_to_idok(self):
        self.controls({10:("Edit",1152,False),20:("Edit",1148,True)})
        with patch.object(i.FileAppPluginHost,"navigate_dialog_via_address_bar",return_value=False):
            self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
        self.user.SendMessageW.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_known_file_name_edit_keeps_existing_file_dialog_navigation(self):
        self.file_name_edit()
        self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
        self.assertEqual(self.message_sequence(), [
            i.WM_GETTEXTLENGTH, i.WM_GETTEXT, i.WM_SETTEXT, i.WM_GETTEXT, i.WM_COMMAND, i.WM_SETTEXT,
        ])
        self.assertEqual(self.file_name, "原文件名.psd")
        self.user.SendMessageW.assert_not_called()

    def test_file_in_current_directory_is_filled_without_confirming(self):
        self.file_name_edit()
        target = Path(self.directory.name) / "选中的图片.png"
        target.touch()
        with patch.object(i.FileAppPluginHost, 'get_dialog_current_folder', return_value=str(target.parent)):
            self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100, str(target)))
        self.assertEqual(self.file_name, str(target))
        self.assertEqual(self.message_sequence(), [i.WM_SETTEXT, i.WM_GETTEXT])

    def test_matching_breadcrumb_display_name_fills_unambiguous_file_path(self):
        self.file_name_edit()
        target = Path(self.directory.name) / "素材" / "选中的图片.png"
        target.parent.mkdir()
        target.touch()
        with patch.object(i.FileAppPluginHost, 'get_dialog_current_folder', return_value=target.parent.name), \
                patch.object(i.FileAppPluginHost, 'get_shell_display_name', return_value=target.parent.name):
            self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100, str(target)))
        self.assertEqual(self.file_name, str(target))
        self.assertNotIn(i.WM_COMMAND, self.message_sequence())

    def test_same_folder_follows_without_touching_folder_picker_fields(self):
        target = Path(self.directory.name) / "选中的图片.png"
        target.touch()
        self.controls({10: ("Edit", 1152, True)})
        with patch.object(i.FileAppPluginHost, 'get_dialog_current_folder', return_value=str(target.parent)):
            self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100, str(target)))
        self.user.SendMessageW.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_rejected_file_name_in_current_directory_returns_failure(self):
        self.file_name_edit(reject_write=True)
        target = Path(self.directory.name) / "选中的图片.png"
        target.touch()
        with patch.object(i.FileAppPluginHost, 'get_dialog_current_folder', return_value=str(target.parent)):
            self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100, str(target)))
        self.assertEqual(self.file_name, "原文件名.psd")
        self.assertEqual(self.message_sequence(), [i.WM_SETTEXT])

    def test_native_save_file_name_is_recognized_by_control_ancestry(self):
        self.file_name_edit()
        self.controls({
            20: ('Edit', 1001, True), 21: ('ComboBox', 0, True), 22: ('FloatNotifySink', 0, True),
            23: ('DirectUIHWND', 0, True), 24: ('DUIViewWndClassName', 0, True),
        })
        self.user.GetParent.side_effect = lambda h: {20: 21, 21: 22, 22: 23, 23: 24}.get(hwnd(h), 0)
        target = Path(self.directory.name) / '需要另存.png'
        target.touch()
        with patch.object(i.FileAppPluginHost, 'get_dialog_current_folder', return_value=str(target.parent)):
            self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100, str(target)))
        self.assertEqual(self.file_name, str(target))
        self.assertEqual(self.message_sequence(), [i.WM_SETTEXT, i.WM_GETTEXT])

    def test_cross_folder_file_name_waits_for_new_location_and_rebuilt_edit(self):
        self.file_name_edit()
        target = Path(self.directory.name) / '跨目录.png'
        target.touch()
        folder_reads = []

        def dialog_folder(_):
            folder_reads.append(1)
            if len(folder_reads) == 3:
                self.file_name = '导航时重置的名称.txt'
                self.controls({30: ('Edit', 1148, True)})
                return str(target.parent)
            return r'C:\起始目录'

        with patch.object(i.FileAppPluginHost, 'get_dialog_current_folder', side_effect=dialog_folder), \
                patch.object(i.time, 'sleep'):
            self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100, str(target)))
        self.assertEqual(self.file_name, str(target))
        self.assertEqual(hwnd(self.user.SendMessageTimeoutW.call_args.args[0]), 30)
        self.assertEqual(self.message_sequence().count(i.WM_COMMAND), 1)

    def test_read_failure_or_unverified_directory_never_confirms(self):
        for options in (
            {"read_timeout": True},
            {"reject_write": True},
            {"replaced_text": "原文件名.psd"},
            {"replaced_text": str(Path(self.directory.name) / "已有.psd")},
        ):
            with self.subTest(options=options):
                self.user.reset_mock()
                self.file_name_edit(**options)
                self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100, self.directory.name))
                self.assertNotIn(i.WM_COMMAND, self.message_sequence())
                self.assertEqual(self.file_name, options.get("replaced_text", "原文件名.psd"))
                self.user.SendMessageW.assert_not_called()

    def test_confirm_timeout_does_not_restore_file_name_before_delayed_navigation(self):
        self.file_name_edit(confirm_timeout=True)
        self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100, self.directory.name))
        self.assertEqual(self.message_sequence()[-1], i.WM_COMMAND)
        self.assertEqual(self.file_name, self.directory.name)

    def test_search_jump_does_not_touch_a_different_dialog_on_reused_handle(self):
        captured = i.ForegroundWindowContext(100, "#32770", "另存为", True, False, (23, 45))
        self.user.IsWindowVisible.return_value = True
        with patch.object(i.FileAppPluginHost, '_window_identity', return_value=(56, 78)):
            self.assertFalse(i.FileAppPluginHost.jump_captured_file_dialog(captured, self.directory.name))
        self.user.EnumChildWindows.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_cancel_after_reading_back_filename_never_sends_confirmation(self):
        self.file_name_edit()
        cancel = threading.Event()
        matches = i.FileAppPluginHost._edit_matches_path

        def read_and_cancel(*args):
            matched = matches(*args)
            cancel.set()
            return matched

        with patch.object(i.FileAppPluginHost, '_edit_matches_path', side_effect=read_and_cancel):
            self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(
                100, self.directory.name, can_navigate=lambda: not cancel.is_set(),
            ))
        self.assertNotIn(i.WM_COMMAND, self.message_sequence())

    def test_folder_button_prevents_confirmation_even_if_edit_uses_file_id(self):
        self.controls({20:("Edit",1148,True),30:("Button",1,True)})
        with patch.object(i.FileAppPluginHost,'get_window_title',return_value='选择文件夹'),patch.object(i.FileAppPluginHost,'navigate_dialog_via_address_bar',return_value=False):
            self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
        self.user.SendMessageW.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()


if __name__ == "__main__":
    unittest.main()
