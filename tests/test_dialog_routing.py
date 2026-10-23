"""目录框导航前后控件可见性变化时，不得误入确认选择的分支。"""
import sys
import tempfile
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

    def test_folder_remains_folder_after_bottom_edit_becomes_hidden(self):
        for visible in (True, False):
            with self.subTest(visible=visible):
                self.controls({10:("Edit",1152,visible),20:("Edit",41477,True)})
                with patch.object(i.FileAppPluginHost,"navigate_dialog_via_address_bar",return_value=True) as nav:
                    self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
                    nav.assert_called_once_with(100,self.directory.name)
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
        self.controls({20:("Edit",1148,True)})
        self.user.SendMessageW.return_value = 0
        self.user.SendMessageTimeoutW.return_value = 1
        self.assertTrue(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
        self.assertEqual(self.user.SendMessageTimeoutW.call_args.args[1],i.WM_COMMAND)

    def test_folder_button_prevents_confirmation_even_if_edit_uses_file_id(self):
        self.controls({20:("Edit",1148,True),30:("Button",1,True)})
        with patch.object(i.FileAppPluginHost,'get_window_title',return_value='选择文件夹'),patch.object(i.FileAppPluginHost,'navigate_dialog_via_address_bar',return_value=False):
            self.assertFalse(i.FileAppPluginHost.jump_file_dialog_to_path(100,self.directory.name))
        self.user.SendMessageW.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()


if __name__ == "__main__":
    unittest.main()
