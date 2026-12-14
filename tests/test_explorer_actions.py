"""只使用临时文件；Photoshop 启动参数模拟验证，不打开用户文档。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from PyQt5.QtCore import Qt, QPoint, QRect
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from explorer_actions import RenameHistory, rename_identities, rename_preview, open_in_photoshop
from rename_dialog import BatchRenameDialog
from task_control import TaskCancelled
import ui_theme

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def wait_for(check):
    end = time.monotonic() + 5
    while not check() and time.monotonic() < end:
        QTest.qWait(10)
    assert check(), '等待后台任务超时'


class TempFileCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.history = RenameHistory(self.root/'data')

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, name, content='content'):
        path = self.root/name
        path.write_text(content, encoding='utf-8')
        return path


class FileTests(TempFileCase):
    def test_rules_preserve_extension_and_stable_number_order(self):
        a, b = self.file('图 乙.PNG'), self.file('图 甲.psd')
        rows = rename_preview([b, a], prefix='UI_', suffix='_完成', find='图', replace='按钮')
        self.assertEqual(rows[0][1].name, 'UI_按钮 乙_完成.PNG')
        rows = rename_preview([b, a], numbered=True, base='切图', start=9, digits=3)
        self.assertEqual([b.name for a, b in rows], ['切图_009.PNG', '切图_010.psd'])

    def test_only_selected_files_change(self):
        a, meta = self.file('图.png'), self.file('图.png.meta', 'guid')
        rows = rename_preview([a], prefix='新_')
        self.assertEqual(len(rows), 1)
        self.history.apply(rows)
        self.assertEqual(meta.read_text(encoding='utf-8'), 'guid')

    def test_unity_project_assets_are_left_to_unity(self):
        assets = self.root/'Assets'
        assets.mkdir()
        resource = assets/'icon.png'
        resource.write_bytes(b'image')
        # 普通同名 Assets 目录仍能改名。
        self.assertEqual(len(rename_preview([resource], prefix='new_')), 1)
        settings = self.root/'ProjectSettings'
        settings.mkdir()
        (settings/'ProjectVersion.txt').write_text('m_EditorVersion: 2022.3.0f1')
        for selection in ([resource], [assets]):
            with self.assertRaisesRegex(ValueError, 'Unity'):
                rename_preview(selection, prefix='new_')
        self.assertTrue(resource.exists())

    def test_apply_persistent_undo_preserves_bytes(self):
        a, b = self.file('甲.png', 'AAA'), self.file('乙.psd', 'BBB')
        self.assertEqual(self.history.apply(rename_preview([a, b], prefix='新_')), 2)
        self.assertFalse(a.exists())
        self.assertEqual((self.root/'新_甲.png').read_text(), 'AAA')
        self.assertEqual(RenameHistory(self.root/'data').undo(), 2)
        self.assertEqual(a.read_text(), 'AAA')
        self.assertEqual(b.read_text(), 'BBB')
        self.assertFalse(self.history.records())

    def test_swaps_and_case_only_can_undo(self):
        a, b = self.file('one.png', 'one'), self.file('two.png', 'two')
        self.history.apply([(a, b), (b, a)])
        self.assertEqual(a.read_text(), 'two')
        self.history.undo()
        self.assertEqual(a.read_text(), 'one')
        upper = a.with_name('ONE.PNG')
        self.history.apply([(a, upper)])
        self.assertIn('ONE.PNG', os.listdir(self.root))
        self.history.undo()
        self.assertIn('one.png', os.listdir(self.root))

    def test_duplicate_and_existing_targets_are_rejected(self):
        a, b = self.file('a.png'), self.file('b.png')
        with self.assertRaises(ValueError):
            rename_preview([a, b], find='b', replace='a')
        with self.assertRaises(ValueError):
            rename_preview([a], find='a', replace='b')
        self.assertTrue(a.exists() and b.exists())

    def test_illegal_names_and_nested_selection_rejected(self):
        a = self.file('a.png')
        for name in ('../bad', 'CON', 'bad?', 'b'*256):
            with self.subTest(name=name), self.assertRaises(ValueError):
                rename_preview([a], find='a', replace=name)
        folder = self.root/'folder'
        folder.mkdir()
        child = folder/'child'
        child.touch()
        with self.assertRaises(ValueError):
            rename_preview([folder, child], prefix='new_')

    def test_directory_can_rename_and_undo(self):
        folder = self.root/'folder.v1'
        folder.mkdir()
        (folder/'inside.txt').write_text('keep')
        self.history.apply(rename_preview([folder], suffix='_new'))
        self.assertTrue((self.root/'folder.v1_new'/'inside.txt').is_file())
        self.history.undo()
        self.assertTrue((folder/'inside.txt').is_file())

    def test_failure_rolls_back_without_overwrite(self):
        a, b = self.file('a.png', 'one'), self.file('b.png', 'two')
        real_rename = os.rename
        calls = 0
        def fail_once(source, target):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise PermissionError('模拟占用')
            return real_rename(source, target)
        with patch('explorer_actions.os.rename', side_effect=fail_once), self.assertRaisesRegex(ValueError, '已恢复原名称'):
            self.history.apply(rename_preview([a, b], prefix='new_'))
        self.assertEqual((a.read_text(), b.read_text()), ('one', 'two'))
        self.assertFalse(list(self.root.glob('.lumipin-rename-*')))

    def test_batch_invalid_before_first_rename_keeps_the_previous_undo_record(self):
        previous = self.file('上一批.png', 'previous')
        self.history.apply(rename_preview([previous], prefix='新_'))
        saved = self.history.path.read_bytes()
        a = self.file('当前批.png', 'current')
        moved = self.root/'外部已移走.png'
        rows = rename_preview([a], prefix='另_')

        def remove_after_read(paths):
            identities = rename_identities(paths)
            a.rename(moved)
            return identities

        with patch('explorer_actions.rename_identities', side_effect=remove_after_read):
            with self.assertRaises(ValueError):
                self.history.apply(rows)
        self.assertEqual(self.history.path.read_bytes(), saved)
        self.assertEqual(self.history.recovery_status(), (True, False))
        self.assertEqual(moved.read_text(encoding='utf-8'), 'current')

    def test_missing_unstarted_entry_does_not_prevent_restoring_already_staged_files(self):
        previous = self.file('上一批.png', 'previous')
        self.history.apply(rename_preview([previous], prefix='已改_'))
        saved = self.history.path.read_bytes()
        a, b = self.file('a.png', 'one'), self.file('b.png', 'two')
        moved = self.root/'外部移动的文件.png'
        real_rename = os.rename

        def move_during_staging(source, target):
            real_rename(source, target)
            if source == a and b.exists():
                real_rename(b, moved)

        with patch('explorer_actions.os.rename', side_effect=move_during_staging):
            with self.assertRaisesRegex(ValueError, '已恢复原名称'):
                self.history.apply(rename_preview([a, b], prefix='新_'))
        self.assertEqual(a.read_text(encoding='utf-8'), 'one')
        self.assertEqual(moved.read_text(encoding='utf-8'), 'two')
        self.assertFalse(list(self.root.glob('.lumipin-rename-*')))
        self.assertEqual(self.history.path.read_bytes(), saved)

    def test_recovering_interrupted_batch_restores_the_previous_successful_undo(self):
        previous = self.file('上一批.png', 'previous')
        self.history.apply(rename_preview([previous], prefix='已改_'))
        a, b = self.file('a.png', 'one'), self.file('b.png', 'two')
        real_rename = os.rename

        def fail_after_staging_a(source, target):
            if source == a:
                return real_rename(source, target)
            raise PermissionError('模拟文件持续占用')

        with patch('explorer_actions.os.rename', side_effect=fail_after_staging_a):
            with self.assertRaisesRegex(ValueError, '恢复记录已保留'):
                self.history.apply(rename_preview([a, b], prefix='新_'))
        self.assertEqual(self.history.recovery_status(), (True, True))
        reopened = RenameHistory(self.root/'data')
        reopened.undo()
        self.assertEqual(reopened.recovery_status(), (True, False))
        self.assertEqual(a.read_text(encoding='utf-8'), 'one')
        self.assertEqual(b.read_text(encoding='utf-8'), 'two')
        reopened.undo()
        self.assertEqual(previous.read_text(encoding='utf-8'), 'previous')

    def test_recovery_journal_after_rollback_failure(self):
        a, b = self.file('a.png', 'one'), self.file('b.png', 'two')
        real_rename = os.rename
        calls = 0
        def fail(source, target):
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise PermissionError('模拟持续占用')
            return real_rename(source, target)
        with patch('explorer_actions.os.rename', side_effect=fail), self.assertRaisesRegex(ValueError, '恢复记录已保留'):
            self.history.apply(rename_preview([a, b], prefix='new_'))
        untouched = self.file('other.png')
        with self.assertRaisesRegex(ValueError, '先点击'):
            self.history.apply(rename_preview([untouched], prefix='new_'))
        RenameHistory(self.root/'data').undo()
        self.assertEqual((a.read_text(), b.read_text()), ('one', 'two'))

    def test_undo_does_not_overwrite_new_file(self):
        a = self.file('a.png', 'original')
        self.history.apply(rename_preview([a], prefix='new_'))
        a.write_text('unrelated')
        with self.assertRaises(ValueError):
            self.history.undo()
        self.assertEqual(a.read_text(), 'unrelated')
        self.assertEqual((self.root/'new_a.png').read_text(), 'original')

    def test_undo_rejects_replaced_file(self):
        a = self.file('a.png', 'original')
        self.history.apply(rename_preview([a], prefix='new_'))
        new = self.root/'new_a.png'
        new.rename(self.root/'moved.png')
        new.write_text('different')
        with self.assertRaises(ValueError):
            self.history.undo()
        self.assertEqual(new.read_text(), 'different')

    def test_interrupted_undo_can_recover_the_staged_files_on_retry(self):
        a, b = self.file('a.png', 'one'), self.file('b.png', 'two')
        self.history.apply(rename_preview([a, b], prefix='new_'))
        rename = os.rename
        calls = 0

        def fail_second(source, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError('模拟文件占用')
            return rename(source, target)

        with patch('explorer_actions.os.rename', side_effect=fail_second), self.assertRaises(PermissionError):
            self.history.undo()
        self.assertEqual(self.history.recovery_status(), (True, True))
        self.assertTrue(list(self.root.glob('.lumipin-rename-*')))
        self.assertEqual(self.history.undo(), 2)
        self.assertEqual((a.read_text(), b.read_text()), ('one', 'two'))
        self.assertFalse(list(self.root.glob('.lumipin-rename-*')))

    def test_photoshop_multi_selection_argument_array(self):
        a, b = self.file('中文 空格.png'), self.file('test.psd')
        exe = self.root/'Photoshop.exe'
        with patch('explorer_actions.photoshop_executable', return_value=exe), patch('explorer_actions.subprocess.Popen') as launch:
            message = open_in_photoshop([str(a), str(b), str(a)], None)
            launch.assert_called_once_with([str(exe), str(a), str(b)], shell=False, close_fds=True)
            self.assertIn('2', message)
            with self.assertRaises(ValueError):
                open_in_photoshop([str(a), str(self.root)], None)
            self.assertEqual(launch.call_count, 1)
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(TaskCancelled):
                open_in_photoshop([str(a)], cancel)
            self.assertEqual(launch.call_count, 1)


class DialogTests(TempFileCase):
    def dialog(self):
        a, b = self.file('图一.png', 'one'), self.file('图二.png', 'two')
        dialog = BatchRenameDialog([a, b], self.root/'data')
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(self.close_dialog, dialog)
        dialog.show()
        wait_for(lambda: len(dialog.rows) == 2)
        return dialog, a, b

    @staticmethod
    def close_dialog(dialog):
        dialog.preview_task._pool.shutdown(wait=True)
        dialog.write_task._pool.shutdown(wait=True)
        APP.processEvents()
        dialog.reject()
        dialog.deleteLater()
        APP.processEvents()

    def test_preview_apply_and_undo_buttons(self):
        dialog, a, b = self.dialog()
        self.assertFalse(dialog.apply_btn.isEnabled())
        dialog.prefix.setText('新_')
        wait_for(lambda: dialog.apply_btn.isEnabled())
        self.assertTrue(a.exists())  # 预览无写操作。
        dialog._apply()
        dialog.reject()
        self.assertTrue(dialog.isVisible())  # 改名中不可销毁。
        wait_for(lambda: dialog.operation is None and bool(dialog.rows))
        self.assertFalse(a.exists())
        self.assertFalse(dialog.apply_btn.isEnabled())
        self.assertTrue(dialog.undo_btn.isEnabled())
        dialog._undo()
        wait_for(lambda: dialog.operation is None and bool(dialog.rows))
        self.assertEqual(a.read_text(), 'one')
        self.assertFalse(dialog.undo_btn.isEnabled())

    def test_small_work_area_keeps_preview_apply_and_undo_accessible(self):
        area = QRect(0, 0, 400, 300)
        with patch('window_layout.dialog_work_area', return_value=area):
            dialog, a, b = self.dialog()
            wait_for(lambda: area.contains(dialog.geometry()))
            visible = (dialog.hud_close_btn, dialog.table, dialog.status, dialog.apply_btn, dialog.undo_btn)
            rects = [QRect(widget.mapTo(dialog, QPoint()), widget.size()) for widget in visible]
            self.assertTrue(all(dialog.rect().contains(rect) for rect in rects), rects)
            self.assertFalse(any(left.intersects(right) for i, left in enumerate(rects) for right in rects[i + 1:]))
            self.assertGreaterEqual(dialog.table.viewport().height(), dialog.table.rowHeight(0))

            rules = dialog.rules_scroll
            view = rules.viewport()
            for field in (dialog.numbered, dialog.start, dialog.prefix):
                rules.reveal(field)
                self.assertTrue(view.rect().contains(QRect(field.mapTo(view, QPoint()), field.size())))
            QTest.keyClicks(dialog.prefix, 'UI_')
            wait_for(lambda: dialog.apply_btn.isEnabled())
            self.assertEqual(dialog.table.item(0, 1).text(), 'UI_图一.png')
            QTest.mouseClick(dialog.apply_btn, Qt.LeftButton)
            wait_for(lambda: dialog.undo_btn.isEnabled())
            self.assertTrue((self.root / 'UI_图一.png').exists())
            QTest.mouseClick(dialog.undo_btn, Qt.LeftButton)
            wait_for(lambda: dialog.operation is None and bool(dialog.rows))
            self.assertTrue(a.exists() and b.exists())

    def test_undo_record_read_is_off_ui_thread_and_does_not_enable_stale_preview(self):
        dialog, a, b = self.dialog()
        entered, release = threading.Event(), threading.Event()
        calls = []
        caller = threading.get_ident()
        recovery_status = dialog.history.recovery_status

        def slow_recovery_status():
            calls.append(threading.get_ident())
            if calls[-1] != caller and len(calls) == 1:
                entered.set()
                release.wait(3)
            return recovery_status()

        with patch.object(dialog.history, 'recovery_status', side_effect=slow_recovery_status):
            try:
                dialog.prefix.setText('旧_')
                self.assertNotIn(caller, calls)
                wait_for(entered.is_set)
                old = dialog.preview_task.future
                dialog.prefix.setText('新_')
                self.assertFalse(dialog.apply_btn.isEnabled())
                dialog._apply()
                self.assertTrue(a.exists() and b.exists())
                wait_for(lambda: dialog.apply_btn.isEnabled())
                self.assertEqual([new.name for _, new in dialog.rows], ['新_图一.png', '新_图二.png'])
            finally:
                release.set()
            old.result(3)
            APP.processEvents()
        self.assertNotIn(caller, calls)
        self.assertEqual([new.name for _, new in dialog.rows], ['新_图一.png', '新_图二.png'])

    def test_write_failure_checks_recovery_on_the_worker_before_allowing_another_apply(self):
        dialog, a, b = self.dialog()
        dialog.prefix.setText('UI_')
        wait_for(lambda: dialog.apply_btn.isEnabled())
        caller = threading.get_ident()
        entered, release = threading.Event(), threading.Event()
        threads = []

        def recovery_status():
            threads.append(threading.get_ident())
            if threads[-1] != caller:
                entered.set()
                release.wait(3)
            return True, True

        with patch.object(dialog.history, 'apply', side_effect=OSError('磁盘暂不可用')), \
                patch.object(dialog.history, 'recovery_status', side_effect=recovery_status):
            try:
                dialog.apply_btn.click()
                wait_for(entered.is_set)
                QTest.qWait(5)
                self.assertTrue(dialog.isVisible())
                self.assertFalse(dialog.apply_btn.isEnabled())
                self.assertFalse(dialog.undo_btn.isEnabled())
            finally:
                release.set()
            wait_for(lambda: dialog.operation is None)
        self.assertTrue(threads)
        self.assertNotIn(caller, threads)
        self.assertTrue(dialog.undo_btn.isEnabled())
        self.assertFalse(dialog.refresh_btn.isVisible())
        self.assertIn('上次改名尚未恢复', dialog.status.text())
        self.assertTrue(a.exists() and b.exists())

    def test_conflict_disables_apply_and_stale_preview(self):
        dialog, a, b = self.dialog()
        dialog.find.setText('二')
        dialog.replace.setText('一')
        wait_for(lambda: '重名' in dialog.status.text())
        self.assertFalse(dialog.apply_btn.isEnabled())
        dialog.replace.setText('三')
        dialog.replace.setText('四')
        wait_for(lambda: dialog.apply_btn.isEnabled())
        self.assertIn('图四.png', [p.name for _, p in dialog.rows])
        self.assertTrue(a.exists() and b.exists())

    def test_applying_preview_does_not_rename_a_replacement_at_the_same_path(self):
        dialog, a, b = self.dialog()
        dialog.prefix.setText('UI_')
        wait_for(lambda: dialog.apply_btn.isEnabled())
        original = a.with_name('预览后被移走的原图.png')
        a.rename(original)
        a.write_text('new file', encoding='utf-8')

        dialog.apply_btn.click()
        wait_for(lambda: dialog.operation is None)
        self.assertTrue(a.exists())
        self.assertEqual(a.read_text(encoding='utf-8'), 'new file')
        self.assertEqual(original.read_text(encoding='utf-8'), 'one')
        self.assertTrue(b.exists())
        self.assertFalse(dialog.history.records())
        self.assertFalse(dialog.apply_btn.isEnabled())
        self.assertIn('重新核对', dialog.status.text())
        dialog.refresh_btn.click()
        wait_for(lambda: dialog.apply_btn.isEnabled())

    def test_file_replacement_during_preview_requires_a_new_preview(self):
        dialog, a, b = self.dialog()
        started, release = threading.Event(), threading.Event()

        def slow_preview(paths, **options):
            started.set()
            release.wait(3)
            return rename_preview(paths, **options)

        with patch('rename_dialog.rename_preview', side_effect=slow_preview):
            try:
                dialog.prefix.setText('UI_')
                wait_for(started.is_set)
                original = a.with_name('原图.png')
                a.rename(original)
                a.write_text('new image', encoding='utf-8')
            finally:
                release.set()
            wait_for(lambda: dialog.refresh_btn.isVisible())
        self.assertFalse(dialog.apply_btn.isEnabled())
        self.assertIn('重新核对', dialog.status.text())
        self.assertEqual(original.read_text(encoding='utf-8'), 'one')
        self.assertTrue(b.exists())

    def test_pending_recovery_is_visible_and_blocks_new_rename_in_preview(self):
        dialog, _, _ = self.dialog()
        previous = self.file('上一批.png')
        self.history.apply(rename_preview([previous], prefix='已改_'))
        self.history._save(self.history.records(), pending=True)
        dialog.prefix.setText('UI_')
        wait_for(lambda: bool(dialog.rows))
        self.assertFalse(dialog.apply_btn.isEnabled())
        self.assertTrue(dialog.undo_btn.isEnabled())
        self.assertIn('上次改名尚未恢复', dialog.status.text())
        dialog.undo_btn.click()
        wait_for(lambda: dialog.operation is None and bool(dialog.rows))
        self.assertTrue(previous.exists())
        self.assertIn('已恢复 1 项', dialog.status.text())

    def test_damaged_undo_record_does_not_crash_the_preview_or_change_files(self):
        dialog, a, b = self.dialog()
        self.history.path.parent.mkdir(exist_ok=True, parents=True)
        self.history.path.write_text('[]', encoding='utf-8')
        dialog.prefix.setText('UI_')
        wait_for(lambda: bool(dialog.rows))
        self.assertFalse(dialog.apply_btn.isEnabled())
        self.assertFalse(dialog.undo_btn.isEnabled())
        self.assertIn('撤销记录', dialog.status.text())
        self.assertEqual(self.history.path.read_text(encoding='utf-8'), '[]')
        self.assertTrue(a.exists() and b.exists())

    def test_retarget_does_not_replace_a_batch_during_write(self):
        dialog, a, b = self.dialog()
        new = self.file('下一批.png', 'next')
        gate, started = threading.Event(), threading.Event()
        real_apply = dialog.history.apply
        def blocked(rows, **kwargs):
            started.set()
            gate.wait(3)
            return real_apply(rows, **kwargs)
        dialog.prefix.setText('已改_')
        wait_for(lambda: dialog.apply_btn.isEnabled())
        with patch.object(dialog.history, 'apply', side_effect=blocked):
            try:
                dialog._apply()
                wait_for(started.is_set)
                self.assertFalse(dialog.set_targets([new]))
                self.assertEqual(dialog.paths, [a, b])
                self.assertFalse(dialog.apply_btn.isEnabled())
            finally:
                gate.set()
            wait_for(lambda: dialog.operation is None and bool(dialog.rows))
        self.assertEqual(new.read_text(), 'next')
        self.assertFalse(a.exists())
        self.assertEqual((self.root/'已改_图一.png').read_text(), 'one')

    def test_retarget_discards_a_late_preview_for_previous_selection(self):
        dialog, a, b = self.dialog()
        new = self.file('下一批.png', 'next')
        gate, started = threading.Event(), threading.Event()
        def slow_preview(paths, **options):
            if paths == [a, b]:
                started.set()
                gate.wait(3)
            return rename_preview(paths, **options)
        with patch('rename_dialog.rename_preview', side_effect=slow_preview):
            try:
                dialog.prefix.setText('UI_')
                wait_for(started.is_set)
                old_future = dialog.preview_task.future
                self.assertTrue(dialog.set_targets([new]))
                self.assertFalse(dialog.apply_btn.isEnabled())
                wait_for(lambda: dialog.apply_btn.isEnabled())
                self.assertEqual(dialog.rows, [(new, self.root/'UI_下一批.png')])
            finally:
                gate.set()
            old_future.result(timeout=3)
            QTest.qWait(30)
            self.assertEqual(dialog.rows, [(new, self.root/'UI_下一批.png')])
        self.assertTrue(a.exists() and b.exists() and new.exists())

    def test_layout_light_dark_scaling(self):
        old_scale, old_theme = ui_theme._scale_cache, ui_theme.get_theme_mode()
        self.addCleanup(setattr, ui_theme, '_scale_cache', old_scale)
        self.addCleanup(ui_theme.set_theme_mode, old_theme)
        output = Path(tempfile.gettempdir())/'LumiPin-rename-checks'
        output.mkdir(exist_ok=True)
        a = self.file('界面按钮_很长的中文名称.png')
        for scale in (1, 1.5, 2):
            for theme in ('light', 'dark'):
                ui_theme._scale_cache = scale
                ui_theme.set_theme_mode(theme)
                dialog = BatchRenameDialog([a], self.root/'data')
                dialog.setAttribute(Qt.WA_DontShowOnScreen)
                dialog.show()
                wait_for(lambda: bool(dialog.rows))
                QTest.qWait(230)
                area = dialog.screen().availableGeometry()
                self.assertTrue(area.contains(dialog.geometry()), dialog.geometry())
                for widget in (dialog.apply_btn, dialog.undo_btn, dialog.table, dialog.status):
                    self.assertTrue(dialog.rect().contains(QRect(widget.mapTo(dialog, QPoint()), widget.size())))
                if area.height() >= ui_theme.S(360):
                    self.assertGreater(dialog.table.viewport().height(), ui_theme.S(80))
                else:
                    self.assertGreaterEqual(dialog.table.viewport().height(), dialog.table.rowHeight(0) * 2)
                dialog.grab().save(str(output/f'rename-{theme}-{scale:g}.png'))
                self.close_dialog(dialog)


if __name__ == '__main__':
    unittest.main(verbosity=2)
