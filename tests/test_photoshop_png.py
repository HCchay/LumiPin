"""PNG 动作的文件发布与异常清理；真实画布语义另用 Photoshop 独立文档验证。"""
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image
import photoshop_actions as ps
from task_control import TaskCancelled


class PhotoshopPngTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.destination = self.folder/'中文 & 文件.png'
        self.window = Mock(hwnd=101, executable='photoshop.exe')
        self.native = Mock()
        self.native.valid.return_value = True
        self.native.foreground.return_value = 101
        self.cancel = threading.Event()
        self.app = Mock()

    def fake_export(self, payload='png', returned='written:32,24', after=None):
        def execute(script):
            if script == ps.PNG_DESTINATION_SCRIPT:
                return 'ready:17\n' + quote(str(self.destination))
            output = Path(json.loads(re.search(r'new File\(("[^\n]+")\)', script)[1]))
            if payload == 'png':
                Image.new('RGBA', (32, 24), (255, 0, 0, 128)).save(output)
            else:
                output.write_bytes(b'corrupt png')
            if after:
                after(output)
            return returned
        self.app.DoJavaScript.side_effect = execute

    def export(self):
        return ps._export_png(self.app,self.window,self.native,self.cancel)

    def test_png_success_overwrites_confirmed_destination(self):
        # 保存框里用户已确认覆盖同名文件，因此直接覆盖目标，不另起编号。
        self.destination.write_bytes(b'previous png')
        self.destination.with_stem(self.destination.stem+'-2').write_bytes(b'previous second')
        self.fake_export()
        message = self.export()
        output = self.destination
        self.assertIn(str(output),message)
        self.assertNotEqual(self.destination.read_bytes(),b'previous png')
        self.assertEqual(self.destination.with_stem(self.destination.stem+'-2').read_bytes(),b'previous second')
        self.assertFalse(self.destination.with_stem(self.destination.stem+'-3').exists())
        with Image.open(output) as image:
            self.assertEqual(image.size,(32,24))
            self.assertEqual(image.getpixel((0,0)),(255,0,0,128))
        self.assertEqual(list(self.folder.glob('.lumipin-png-*')),[])

    def test_no_document_cancel_and_malformed_destination(self):
        for returned, error in (('no_document','没有打开文档'),('broken','保存位置'),('ready:17\nrelative.png','保存位置')):
            with self.subTest(returned=returned):
                self.app.DoJavaScript.side_effect = None
                self.app.DoJavaScript.return_value = returned
                with self.assertRaisesRegex(ValueError,error):
                    self.export()
        self.app.DoJavaScript.return_value='cancelled'
        self.assertEqual(self.export(),'已取消导出 PNG')
        self.assertEqual(list(self.folder.iterdir()),[])

    def test_corrupt_size_mismatch_and_changed_document_never_publish(self):
        for payload, returned in (('bad','written:32,24'),('png','written:16,16'),('png','document_changed'),('png','unexpected')):
            with self.subTest(payload=payload,returned=returned):
                self.fake_export(payload,returned)
                with self.assertRaises(ValueError):
                    self.export()
                self.assertEqual(list(self.folder.iterdir()),[])

    def test_focus_change_and_cancel_do_not_export(self):
        self.fake_export()
        self.native.foreground.return_value=999
        with self.assertRaisesRegex(ValueError,'窗口已切换'):
            self.export()
        self.assertEqual(self.app.DoJavaScript.call_count,1)
        self.native.foreground.return_value=101
        self.cancel.set()
        with self.assertRaises(TaskCancelled):
            self.export()
        self.assertEqual(list(self.folder.iterdir()),[])

    def test_export_failure_cancel_and_publish_failure_remove_temporary(self):
        for failure in ('script','cancel','publish'):
            with self.subTest(failure=failure):
                self.cancel.clear()
                def after(output):
                    if failure=='script':
                        raise RuntimeError('Photoshop save failed')
                    if failure=='cancel':
                        self.cancel.set()
                self.fake_export(after=after)
                with patch.object(ps,'_publish_png',side_effect=OSError('disk unavailable')) if failure=='publish' else patch.object(ps,'_publish_png',wraps=ps._publish_png):
                    with self.assertRaises((RuntimeError,TaskCancelled,OSError)):
                        self.export()
                self.assertEqual(list(self.folder.iterdir()),[])

    def test_wrapper_dispatches_export_and_releases_com(self):
        with patch('win32com.client.GetActiveObject',return_value=self.app), patch('pythoncom.CoInitialize'), patch('pythoncom.CoUninitialize') as release, patch.object(ps,'_export_png',return_value='exported') as export:
            self.assertEqual(ps.run_photoshop_action('export_png',self.window,self.native,self.cancel),'exported')
        export.assert_called_once_with(self.app,self.window,self.native,self.cancel)
        release.assert_called_once()

    def test_destination_script_always_prompts_save_dialog(self):
        self.assertIn('.saveDlg(', ps.PNG_DESTINATION_SCRIPT)
        self.assertIn('File.saveDialog(', ps.PNG_DESTINATION_SCRIPT)


if __name__=='__main__':
    unittest.main(verbosity=2)
