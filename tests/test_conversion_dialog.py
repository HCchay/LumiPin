"""转换窗口隐藏/恢复、后台互斥、输入快照和缩放；使用隔离文件与模拟后端。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from PyQt5.QtCore import Qt, QRect
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from config_manager import ConfigManager
from conversion_dialog import ConversionDialog
from video_gif import GifBatchResult, GifFileResult
from spine_export import BatchResult, ExportResult
from window_layout import fit_dialog_to_screen
import ui_theme

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def wait_for(check):
    end = time.monotonic()+5
    while not check() and time.monotonic() < end:
        QTest.qWait(10)
    assert check(), '后台任务超时'


class ConversionDialogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='LumiConvertUi-')
        self.root = Path(self.tmp.name)
        self.config = ConfigManager(str(self.root/'userdata'))
        self.dialogs, self.gates = [], []

    def tearDown(self):
        for gate in self.gates:
            gate.set()
        for dialog in self.dialogs:
            dialog.job.cancel()
            if dialog.job.future:
                dialog.job.future.result(timeout=5)
            APP.processEvents()
            dialog.job.close()
            dialog.hide()
            dialog.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def file(self, name):
        path = self.root/name
        path.touch()
        return str(path)

    def dialog(self, kind='gif', files=()):
        dialog = ConversionDialog(kind, self.config)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.set_files(files)
        self.dialogs.append(dialog)
        dialog.show()
        return dialog

    def blocked_gif(self, selection, options, ffmpeg, cancel, progress):
        self.gates[0].wait(4)
        return GifBatchResult(tuple(GifFileResult(p, 'ok', str(Path(p).with_suffix('.gif')))
                                    for p in selection.videos), selection.skipped)

    def test_defaults_mixed_selection_and_empty_no_auto_start(self):
        source, text = self.file('视频.mp4'), self.file('说明.txt')
        dialog = self.dialog(files=[source, text])
        self.assertEqual(dialog.paths, (source,))
        self.assertEqual(len(dialog.skipped), 1)
        self.assertEqual((dialog.fps.value(), dialog.max_width.value(), dialog.timeout.value()), (30, 720, 1800))
        self.assertTrue(callable(dialog.width))
        self.assertFalse(dialog.overwrite.isChecked())
        self.assertFalse(dialog.job.busy)
        dialog.set_files([text])
        self.assertFalse(dialog.start_btn.isEnabled())
        dialog._start()
        self.assertIsNone(dialog.job.future)

    def test_empty_tray_dialog_can_add_and_append_inputs_without_auto_start(self):
        for kind, suffix in (('gif', '.mp4'), ('compress', '.mp4'), ('spine', '.spine')):
            with self.subTest(kind=kind):
                dialog = self.dialog(kind=kind)
                source, other = self.file(kind+'-first'+suffix), self.file(kind+'-other'+suffix)
                with patch('conversion_dialog.QFileDialog.getOpenFileNames', return_value=([source], '')):
                    dialog.add_btn.click()
                self.assertEqual(dialog.paths, (source,))
                self.assertTrue(dialog.start_btn.isEnabled())
                self.assertIsNone(dialog.job.future)
                with patch('conversion_dialog.QFileDialog.getOpenFileNames', return_value=([source, other], '')):
                    dialog.add_btn.click()
                self.assertEqual(dialog.paths, (source, other))
                with patch('conversion_dialog.QFileDialog.getOpenFileNames', return_value=([], '')):
                    dialog.add_btn.click()
                self.assertEqual(dialog.paths, (source, other))
                dialog.job.busy = True
                dialog._refresh()
                with patch('conversion_dialog.QFileDialog.getOpenFileNames') as picker:
                    dialog._add_files()
                picker.assert_not_called()
                self.assertFalse(dialog.add_btn.isEnabled())
                self.assertEqual(dialog.paths, (source, other))
                dialog.job.busy = False

    def test_hide_finish_same_selection_restore_keeps_results(self):
        source = self.file('中文 空格.mp4')
        gate = threading.Event()
        self.gates.append(gate)
        dialog = self.dialog(files=[source])
        with patch('conversion_dialog.resolve_ffmpeg', return_value='ffmpeg'), \
                patch('conversion_dialog.convert_batch', side_effect=self.blocked_gif) as convert:
            dialog._start()
            self.assertTrue(dialog.job.busy)
            dialog.reject()
            self.assertFalse(dialog.isVisible())
            gate.set()
            wait_for(lambda: not dialog.job.busy)
            dialog.set_files([source])
            dialog.show()
            self.assertIsNotNone(dialog.job.result)
            self.assertEqual(dialog.table.item(0, 1).text(), '成功')
            self.assertTrue(dialog.open_btn.isEnabled())
            self.assertEqual(convert.call_count, 1)
        with patch('conversion_dialog.QDesktopServices.openUrl') as open_url:
            dialog._open_output()
            self.assertEqual(Path(open_url.call_args.args[0].toLocalFile()), self.root)
        other = self.file('第二批.mov')
        self.assertTrue(dialog.set_files([other]))
        self.assertIsNone(dialog.job.result)
        self.assertFalse(dialog.open_btn.isEnabled())
        self.assertEqual(dialog.table.item(0, 0).text(), '第二批.mov')

    def test_busy_repeated_start_and_new_selection_cannot_replace_snapshot(self):
        source, other = self.file('first.mp4'), self.file('next.mp4')
        gate = threading.Event()
        self.gates.append(gate)
        dialog = self.dialog(files=[source])
        with patch('conversion_dialog.resolve_ffmpeg', return_value='ffmpeg'), \
                patch('conversion_dialog.convert_batch', side_effect=self.blocked_gif) as convert:
            dialog._start()
            first_future = dialog.job.future
            self.assertFalse(dialog.set_files([other]))
            dialog._start()
            self.assertIs(dialog.job.future, first_future)
            self.assertEqual(dialog.paths, (source,))
            dialog.max_width.setValue(100)
            gate.set()
            wait_for(lambda: not dialog.job.busy)
            self.assertEqual(convert.call_count, 1)
            self.assertEqual(convert.call_args.args[1].max_width, 720)

    def test_cancel_waits_for_cleanup_and_preserves_completed_outputs(self):
        source, second = self.file('first.mp4'), self.file('next.mp4')
        gate = threading.Event()
        self.gates.append(gate)
        def work(selection, options, ffmpeg, cancel, progress):
            cancel.wait(4)
            gate.wait(4)  # 模拟退出进程和清理临时文件。
            return GifBatchResult((GifFileResult(source, 'ok', str(self.root/'first.gif')),
                                   GifFileResult(second, 'cancelled', error='已取消')))
        dialog = self.dialog(files=[source, second])
        with patch('conversion_dialog.resolve_ffmpeg', return_value='ffmpeg'), patch('conversion_dialog.convert_batch', side_effect=work):
            dialog._start()
            dialog.job.cancel()
            APP.processEvents()
            self.assertTrue(dialog.job.busy)
            self.assertFalse(dialog.start_btn.isEnabled())
            gate.set()
            wait_for(lambda: not dialog.job.busy)
        self.assertTrue(dialog.job.cancelled)
        self.assertIn('成功 1', dialog.status.text())
        self.assertTrue(dialog.open_btn.isEnabled())

    def test_missing_program_is_clear_and_retryable(self):
        source = self.file('first.mp4')
        dialog = self.dialog(files=[source])
        with patch('conversion_dialog.resolve_ffmpeg', side_effect=ValueError('未找到 FFmpeg，不会自动下载')):
            dialog._start()
            wait_for(lambda: not dialog.job.busy)
        self.assertIn('未找到 FFmpeg', dialog.status.text())
        self.assertTrue(dialog.start_btn.isEnabled())
        self.assertFalse(dialog.open_btn.isEnabled())

    def test_success_auto_hides_once_and_result_can_be_reopened(self):
        for kind, filename in (('gif', '视频.mp4'), ('spine', '角色.spine')):
            source = self.file(filename)
            dialog = self.dialog(kind, [source])
            messages = []
            dialog.batchSucceeded.connect(messages.append)
            result = (GifBatchResult((GifFileResult(source, 'ok', str(self.root/'视频.gif')),)) if kind == 'gif'
                      else BatchResult([ExportResult(source, 'success', output_dir=str(self.root/'角色_导出'))]))
            dialog.job.start(lambda cancel, progress, value=result: value)
            wait_for(lambda: not dialog.job.busy)
            self.assertFalse(dialog.isVisible())
            self.assertEqual(len(messages), 1)
            dialog.set_files([source])
            dialog.show()
            dialog._refresh()
            self.assertTrue(dialog.isVisible())
            self.assertTrue(dialog.open_btn.isEnabled())
            self.assertEqual(len(messages), 1)

    def test_failure_and_partial_cancel_keep_window_visible(self):
        source, other = self.file('first.mp4'), self.file('next.mp4')
        for status in ('failed', 'cancelled'):
            dialog = self.dialog(files=[source, other])
            result = GifBatchResult((GifFileResult(source, 'ok', str(self.root/'first.gif')),
                                     GifFileResult(other, status, error='保留结果查看')))
            dialog.job.start(lambda cancel, progress, value=result: value)
            wait_for(lambda: not dialog.job.busy)
            self.assertTrue(dialog.isVisible())

    def test_spine_and_gif_jobs_are_independent(self):
        video, project = self.file('video.mp4'), self.file('工程.spine')
        gate = threading.Event()
        self.gates.append(gate)
        captured_options = []
        def spine(paths, options, cancel, progress):
            captured_options.append(options)
            gate.wait(4)
            return BatchResult([ExportResult(paths[0], 'success', output_dir=str(self.root/'骨架_导出'))])
        gif_dialog, spine_dialog = self.dialog(files=[video]), self.dialog('spine', [project, video])
        self.assertIn('3.8.84', spine_dialog.hint.text())
        self.assertEqual(spine_dialog.page.currentData(), 1024)
        self.assertEqual(spine_dialog.packing.currentData(), 'polygons')
        self.assertFalse(spine_dialog.premultiply_alpha.isChecked())
        self.assertEqual(spine_dialog.skipped, (video,))
        with patch('conversion_dialog.resolve_ffmpeg', return_value='ffmpeg'), \
                patch('conversion_dialog.convert_batch', side_effect=self.blocked_gif), \
                patch('spine_export.export_spine_batch', side_effect=spine):
            gif_dialog._start()
            spine_dialog._start()
            self.assertTrue(gif_dialog.job.busy and spine_dialog.job.busy)
            gif_dialog.job.cancel()
            self.assertFalse(spine_dialog.job.cancel_event.is_set())
            gate.set()
            wait_for(lambda: not gif_dialog.job.busy and not spine_dialog.job.busy)
        self.assertEqual(spine_dialog.table.item(0, 1).text(), '成功')
        self.assertTrue(spine_dialog.open_btn.isEnabled())
        self.assertIs(captured_options[0].premultiply_alpha, False)
        self.assertIs(self.config.get('SpineExport', {}).get('premultiply_alpha'), False)
        spine_dialog.premultiply_alpha.setChecked(True)
        with patch('spine_export.export_spine_batch', side_effect=spine):
            spine_dialog._start()
            wait_for(lambda: not spine_dialog.job.busy)
        self.assertIs(captured_options[1].premultiply_alpha, True)
        self.assertIs(self.config.get('SpineExport', {}).get('premultiply_alpha'), True)

    def test_close_button_and_escape_hide_without_destroying_job(self):
        dialog = self.dialog()
        QTest.keyClick(dialog, Qt.Key_Escape)
        self.assertFalse(dialog.isVisible())
        dialog.show()
        dialog.close()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.job._closed)

    def test_render_scaling_small_work_area_scroll_and_fixed_buttons(self):
        scale, theme = ui_theme._scale_cache, ui_theme.get_theme_mode()
        self.addCleanup(setattr, ui_theme, '_scale_cache', scale)
        self.addCleanup(ui_theme.set_theme_mode, theme)
        output = Path(tempfile.gettempdir())/'LumiPin-conversion-checks'
        output.mkdir(exist_ok=True)
        source, project = self.file('中文视频.mp4'), self.file('工程.spine')
        for factor in (1, 1.5, 2):
            ui_theme._scale_cache = factor
            for mode in ('light', 'dark'):
                ui_theme.set_theme_mode(mode)
                for kind, path in (('gif', source), ('spine', project)):
                    dialog = self.dialog(kind, [path])
                    safe = QRect(0, 0, 1000, 720)
                    fit_dialog_to_screen(dialog, dialog.size(), safe)
                    QTest.qWait(230)
                    self.assertTrue(safe.contains(dialog.geometry()))
                    for button in (dialog.start_btn, dialog.cancel_btn, dialog.open_btn, dialog.hud_close_btn):
                        self.assertTrue(dialog.rect().contains(QRect(button.mapTo(dialog, button.rect().topLeft()), button.size())))
                    if factor == 2:
                        self.assertGreater(dialog.scroll.verticalScrollBar().maximum(), 0)
                    dialog.grab().save(str(output/f'{kind}-{mode}-{factor:g}.png'))
                    dialog.hide()


if __name__ == '__main__':
    unittest.main(verbosity=2)
