"""PS 图层另存 PSD 的入口、选择保护、分层保存与文件发布。"""
import json
from pathlib import Path
import re
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

from action_registry import ActionRegistry
from photoshop_actions import run_photoshop_action
from photoshop_protocol import VerifiedPhotoshopFailure, temporary_name
from photoshop_save_layers import PSD_DESTINATION_SCRIPT, save_layers_psd
from photoshop_worker import HEAVY_ACTIONS, _is_temporary
from task_control import TaskCancelled


class SaveLayersTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = self.folder/'图层 (1) & 目标.psd'
        self.window = Mock(hwnd=101, executable='photoshop.exe')
        self.native = Mock()
        self.native.foreground.return_value = 101
        self.stop = threading.Event()
        self.app = Mock()
        self.temporary = []
        self.name = temporary_name('a'*32, 'save_layers_psd')
        self.header = struct.pack('>4sH6xHIIHH', b'8BPS', 1, 4, 24, 32, 8, 3)
        self.output = self.header + bytes(12 + 2 + 32*24*4)

    def ready(self, path=None):
        return 'ready:42:53,12,9\n' + quote(str(path or self.dest))

    def save(self):
        return save_layers_psd(self.app, self.window, self.native, self.stop, self.name, self.temporary.append)

    def fake(self, result='written:32,24', output=None, after=None, path=None):
        def execute(script):
            if script == PSD_DESTINATION_SCRIPT:
                return self.ready(path)
            self.assertIn('activeDocument.id !== 42', script)
            self.assertIn('join(",") !== "53,12,9"', script)
            self.assertIn('opts.layers = true', script)
            self.assertIn('copy.close(SaveOptions.DONOTSAVECHANGES)', script)
            self.assertNotIn('source.save', script)
            self.assertNotIn('.flatten(', script)
            dest = Path(json.loads(re.search(r'new File\(("[^\n]+")\)', script)[1]))
            self.assertEqual(dest.parent, self.folder)
            self.assertNotEqual(dest, self.dest)
            dest.write_bytes(self.output if output is None else output)
            if after:
                after()
            return result
        self.app.DoJavaScript.side_effect = execute

    def test_registered_and_dispatches_via_com(self):
        registry = ActionRegistry()
        action, = registry.applicable('photoshop', query='图层另存 PSD')
        self.assertEqual((action.kind, action.value), ('photoshop', 'save_layers_psd'))
        self.assertIn(action.value, HEAVY_ACTIONS)
        for profile in ('unity', 'explorer', 'general'):
            self.assertFalse(registry.applicable(profile, query='图层另存 PSD'))
        self.fake(path=self.dest.with_suffix(''))
        phases = []
        with patch('pythoncom.CoInitialize'), patch('pythoncom.CoUninitialize') as release, \
                patch('win32com.client.GetActiveObject', return_value=self.app):
            result = run_photoshop_action(action.value, self.window, self.native, self.stop,
                                          phases.append, self.name, self.temporary.append)
        release.assert_called_once()
        self.assertEqual(self.dest.read_bytes(), self.output)
        self.assertEqual(result, '已另存 PSD：' + str(self.dest))
        self.assertEqual(phases, ['selecting', 'executing'])
        self.assertEqual(self.temporary, [self.folder/self.name])
        self.assertFalse(self.temporary[0].exists())

    def test_no_overwrite_even_when_a_file_appears_while_saving(self):
        self.fake(after=lambda: self.dest.write_bytes(b'original'))
        result = self.save()
        new = self.dest.with_name(self.dest.stem + '_2.psd')
        self.assertTrue(result.endswith(str(new)))
        self.assertEqual(self.dest.read_bytes(), b'original')
        self.assertEqual(new.read_bytes(), self.output)
        self.assertFalse(self.temporary[0].exists())

    def test_cancel_no_document_no_selection_and_invalid_destination(self):
        self.app.DoJavaScript.return_value = 'cancelled'
        self.assertIn('已取消', self.save())
        for result in ('no_document', 'no_selection', 'too_large', 'ready:42:5\nrelative.psd',
                       self.ready().replace('53,12,9', '53);'), 'ready:42:\n' + quote(str(self.dest))):
            self.app.DoJavaScript.return_value = result
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.save()
        self.assertEqual(self.temporary, [])

    def test_changed_selection_or_document_and_save_error(self):
        for result in ('selection_changed', 'document_changed', 'copy_failed', 'size_changed', 'failed:bad'):
            self.fake(result=result)
            with self.subTest(result=result), self.assertRaises(VerifiedPhotoshopFailure):
                self.save()
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_wrong_version_incomplete_or_wrong_size_rejected(self):
        for data in (b'bad', self.header, self.header + b'\xff'*20, self.output.replace(b'8BPS\x00\x01', b'8BPS\x00\x02')):
            self.fake(output=data)
            with self.assertRaisesRegex(VerifiedPhotoshopFailure, '校验失败'):
                self.save()
        self.fake(result='written:32,40')
        with self.assertRaisesRegex(VerifiedPhotoshopFailure, '校验失败'):
            self.save()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_lost_focus_or_cancel_does_not_publish(self):
        self.fake(after=self.stop.set)
        self.native.foreground.return_value = 202
        with self.assertRaisesRegex(ValueError, '窗口已切换'):
            self.save()
        self.assertEqual(self.temporary, [])
        self.native.foreground.return_value = 101
        with self.assertRaises(TaskCancelled):
            self.save()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_publication_error_keeps_existing_document(self):
        self.dest.write_bytes(b'original')
        self.fake()
        with patch('photoshop_save_layers._publish_new', side_effect=PermissionError()), \
                self.assertRaisesRegex(VerifiedPhotoshopFailure, '目录权限'):
            self.save()
        self.assertEqual(self.dest.read_bytes(), b'original')
        self.assertFalse(self.temporary[0].exists())

    def test_temporary_is_exclusive_and_only_matching_name_can_be_cleaned(self):
        self.fake()
        path = self.folder/self.name
        path.write_bytes(b'mine')
        with self.assertRaises(FileExistsError):
            self.save()
        self.assertEqual(path.read_bytes(), b'mine')
        self.assertTrue(_is_temporary(path))
        for name in ('other.psd', '../outside.psd', self.name + '.bak', self.name.replace('.psd', '.png')):
            self.name = name
            self.assertFalse(_is_temporary(self.folder/name))
            with self.assertRaisesRegex(ValueError, '临时文件名无效'):
                self.save()
        self.assertEqual(self.temporary, [])
