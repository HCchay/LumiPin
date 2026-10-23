"""Unity 原生菜单解析与来源校验；不调用用户的 Unity 菜单。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from unity_actions import UnityMenu, copy_asset_paths, valid_asset_paths, reveal_asset_folder


class UnityTests(unittest.TestCase):
    def test_valid_relative_paths_and_dedup(self):
        self.assertEqual(valid_asset_paths('Assets\\UI\\按钮.png\nPackages/test/a.asset\nAssets/UI/按钮.png'),
                         ['Assets/UI/按钮.png', 'Packages/test/a.asset'])
        for text in ('', 'Hierarchy/Canvas', 'C:/Assets/a.png', 'Assets/../secret'):
            with self.assertRaises(ValueError):
                valid_asset_paths(text)

    def test_wrong_source_and_midflight_focus_change_do_not_invoke(self):
        menus = Mock()
        menus.find.return_value = (101, 50245)
        native = Mock()
        native.valid.return_value = True
        native.foreground.return_value = 101
        window = SimpleNamespace(hwnd=101, pid=456, executable='explorer.exe')
        with self.assertRaises(ValueError):
            copy_asset_paths(window, native, menus)
        menus.find.assert_not_called()
        window.executable = 'unity.exe'
        native.foreground.side_effect = [101, 202]
        with self.assertRaises(ValueError):
            copy_asset_paths(window, native, menus)
        menus.invoke.assert_not_called()

    def test_fresh_menu_id_and_changed_shortcut_label(self):
        menu = UnityMenu.__new__(UnityMenu)
        user = Mock()
        menu.user = user
        labels = {1: ['&File', '&Assets'], 2: ['Open', 'Copy Path\tCustomShortcut']}
        user.GetMenu.return_value = 1
        user.GetMenuItemCount.side_effect = lambda handle: len(labels[handle])
        def read(handle, index, buffer, count, flags):
            buffer.value = labels[handle][index]
            return len(buffer.value)
        user.GetMenuStringW.side_effect = read
        user.GetSubMenu.return_value = 2
        user.GetMenuItemID.return_value = 53123
        user.GetMenuState.return_value = 0
        window = SimpleNamespace(hwnd=101, pid=456)
        self.assertEqual(menu.find(window), (101, 53123))
        menu.invoke(101, 53123)
        user.PostMessageW.assert_called_once_with(101, 0x111, 53123, 0)
        user.GetMenuState.return_value = 3
        with self.assertRaises(ValueError):
            menu.find(window)
        user.GetMenuState.return_value = 0
        labels[2] = ['Open']
        with self.assertRaises(ValueError):
            menu.find(window)

    def test_floating_window_never_uses_another_process_owner(self):
        menu = UnityMenu.__new__(UnityMenu)
        menu.user = Mock()
        menu.user.GetMenu.return_value = 0
        menu.user.GetAncestor.return_value = 202
        with self.assertRaisesRegex(ValueError, '原 Unity 主窗口'):
            menu.find(SimpleNamespace(hwnd=101, pid=456))
        menu.user.PostMessageW.assert_not_called()

    def test_reveal_uses_native_show_in_explorer_and_checks_source(self):
        menu, native = Mock(), Mock()
        window = SimpleNamespace(hwnd=101, pid=456, executable='unity.exe')
        native.valid.return_value = True
        native.foreground.return_value = 101
        menu.find.return_value = (101, 50012)
        reveal_asset_folder(window, native, menu)
        self.assertIn('Show in Explorer', menu.find.call_args.args[1])
        menu.invoke.assert_called_once_with(101, 50012)
        menu.invoke.reset_mock()
        native.foreground.side_effect = [101, 202]
        with self.assertRaises(ValueError):
            reveal_asset_folder(window, native, menu)
        menu.invoke.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
