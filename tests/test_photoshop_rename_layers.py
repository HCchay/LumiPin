"""Photoshop 批量命名的预览、提交与来源校验。"""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from action_registry import ActionRegistry
from photoshop_actions import _ProgressApp
from photoshop_rename_layers import RENAME_LAYER_PLAN_SCRIPT, rename_layers
from photoshop_worker import DIALOG_ACTIONS


class PhotoshopRenameLayersTests(unittest.TestCase):
    def setUp(self):
        self.app = Mock()
        self.window = SimpleNamespace(hwnd=10)
        self.native = Mock()
        self.native.foreground.return_value = 10
        self.plan = f'ready:49\n91\t{quote("图层 010")}\t{quote("皮肤 001")}'

    def test_action_routes_preview_and_write_as_separate_worker_phases(self):
        registry = ActionRegistry()
        action, = registry.applicable('photoshop', query='批量命名')
        self.assertIn(action.value, DIALOG_ACTIONS)
        self.assertFalse(registry.applicable('unity', query='批量命名'))
        self.app.DoJavaScript.side_effect = [self.plan, 'renamed:1']
        phases = []
        self.assertIn('已命名 1 个图层', rename_layers(_ProgressApp(self.app, phases.append),
                                                    self.window, self.native, None))
        self.assertEqual(phases, ['selecting', 'executing'])
        self.assertEqual(self.app.DoJavaScript.call_args_list[0].args, (RENAME_LAYER_PLAN_SCRIPT,))
        script = self.app.DoJavaScript.call_args_list[1].args[0]
        self.assertIn('activeDocument.id !== 49', script)
        self.assertIn('[91,', script)

    def test_cancel_or_window_change_does_not_write(self):
        self.app.DoJavaScript.return_value = 'cancelled'
        self.assertEqual(rename_layers(self.app, self.window, self.native, None), '已取消批量命名')
        self.app.DoJavaScript.assert_called_once()
        self.app.DoJavaScript.reset_mock()
        self.app.DoJavaScript.return_value = self.plan
        self.native.foreground.return_value = 11
        with self.assertRaisesRegex(ValueError, '窗口已切换'):
            rename_layers(self.app, self.window, self.native, None)
        self.app.DoJavaScript.assert_called_once()
