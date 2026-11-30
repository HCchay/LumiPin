"""参考画布的真实 Qt 编辑、持久化、失败保护与截图联动，不操作用户桌面。"""
import copy
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtCore import QObject, pyqtSignal, QMimeData, QPointF, QRect, QSaveFile, QTimer, Qt, QUrl
from PyQt5.QtGui import QColor, QImage
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from reference_board import ReferenceBoard
from reference_document import load_document, save_document
from capture_overlay import CaptureOverlay
from config_manager import ConfigManager
from reference_export import export_png

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


class IsolatedImageClipboard(QObject):
    dataChanged = pyqtSignal()
    def __init__(self):
        super().__init__()
        self.mime = QMimeData()
        self.mime.setText('原剪贴板')
    def setMimeData(self, mime):
        self.mime = mime
        self.dataChanged.emit()
    def mimeData(self):
        return self.mime


class ReferenceBoardTests(unittest.TestCase):
    def test_ai_compare_snapshots_only_selected_images_in_spatial_order(self):
        from screenshot_ai_dialog import ScreenshotAIDialog
        from PyQt5.QtCore import QCoreApplication, QEvent
        self.board.config = ConfigManager(str(self.base/'config'))
        self.assertFalse(self.board.ai_button.isEnabled())
        self.board.add_image(self.image('red'), name='左图', point=QPointF(0, 0))
        self.board.add_image(self.image('blue'), name='右图', point=QPointF(300, 0))
        self.board.add_image(self.image('green'), name='不发送', point=QPointF(0, 500))
        self.wait_imports()
        self.board.scene.clearSelection()
        for item in self.board.image_items():
            item.setSelected(item.name != '不发送')
        self.assertTrue(self.board.ai_button.isEnabled())
        before = self.board.board_snapshot()
        with patch.object(ScreenshotAIDialog, 'show'), patch.object(ScreenshotAIDialog, 'raise_'), \
                patch.object(ScreenshotAIDialog, 'activateWindow'):
            self.board.compare_selected_images()
        dialog = next(iter(self.board._ai_dialogs))
        self.assertEqual([name for name, _ in dialog.reference_images], ['左图', '右图'])
        self.assertIsNone(dialog.request.reply)
        self.assertEqual(self.board.board_snapshot(), before)
        self.board.scene.clearSelection()
        self.assertFalse(self.board.ai_button.isEnabled())
        self.assertEqual(len(dialog.reference_images), 2)
        with patch.object(dialog.request, 'cancel') as cancel:
            self.board.done(0)
            self.wait_imports()
            self.assertTrue(cancel.called)
        self.assertFalse(self.board._ai_dialogs)
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.board = ReferenceBoard(self.base/'session.lumiref')
        self.board.setAttribute(Qt.WA_DontShowOnScreen)
        self.board.show()
        APP.processEvents()
        self.addCleanup(self.cleanup_board)

    def cleanup_board(self):
        self.wait_imports()
        self.board.done(0)
        self.wait_imports()
        self.board.preview_cache.close()
        self.board.preview_cache.task._pool.shutdown(wait=True)
        self.board.import_jobs.close()
        self.board.import_jobs.task._pool.shutdown(wait=True)
        self.board.export_task.close()
        self.board.export_task._pool.shutdown(wait=True)
        self.board.deleteLater()
        APP.processEvents()

    def wait_imports(self):
        deadline=time.monotonic()+8
        while self.board.import_jobs.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.import_jobs.busy)
        APP.processEvents()

    def wait_export(self):
        deadline=time.monotonic()+8
        while self.board.export_task.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.export_task.busy)
        self.assertIn('已导出',self.board.status.text())

    def test_export_all_png_preserves_layout_alpha_and_does_not_change_project(self):
        self.board.add_image(self.image('red'),point=QPointF(-100,-50))
        self.board.add_image(self.image('blue'),point=QPointF(100,-50))
        states=self.board.item_states()
        clean=self.board.stack.isClean()
        path=self.base/'全部.png'
        self.assertTrue(self.board.export_to(path))
        self.wait_export()
        output=QImage(str(path))
        self.assertEqual((output.width(),output.height()),(360,100))
        self.assertEqual(output.pixelColor(10,10),QColor('red'))
        self.assertEqual(output.pixelColor(210,10),QColor('blue'))
        self.assertEqual(output.pixelColor(180,50).alpha(),0)
        self.assertEqual(output.pixelColor(0,0),QColor('red'))  # 没有蓝色选中框或控制点。
        self.assertEqual(self.board.item_states(),states)
        self.assertEqual(self.board.stack.isClean(),clean)
        self.assertIsNone(self.board.file_path)

    def test_export_selected_uses_original_pixels_not_preview_or_current_view(self):
        self.board.add_image(self.image(),point=QPointF(-9000,-9000))
        image=QImage(2100,1050,QImage.Format_ARGB32)
        image.fill(QColor('white'))
        for x in range(90,110):
            image.setPixelColor(x,100,QColor('black') if x%2 else QColor('red'))
        item=self.board.add_image(image,point=QPointF(300,200))
        self.assertLessEqual(item.preview_image.width(),2048)
        self.board.view.scale(.1,.1)
        path=self.base/'选中.png'
        self.board.export_to(path,selected_only=True)
        self.wait_export()
        output=QImage(str(path))
        self.assertEqual(output.size(),image.size())
        for x in range(90,110):
            self.assertEqual(output.pixelColor(x,100),image.pixelColor(x,100))

    def test_export_respects_layer_order(self):
        self.board.add_image(self.image('red'),point=QPointF(0,0))
        self.board.add_image(self.image('blue'),point=QPointF(0,0))
        path=self.base/'叠放.png'
        self.board.export_to(path)
        self.wait_export()
        self.assertEqual(QImage(str(path)).pixelColor(50,50),QColor('blue'))

    def test_plus_minus_reorder_images_and_preserve_multiselection_undo_and_exports(self):
        clipboard = self.isolated_copy_clipboard()
        red, blue, green = [self.board.add_image(self.image(color), name=color, point=QPointF())
                            for color in ('red', 'blue', 'green')]
        green.setSelected(False)
        red.setSelected(True)
        blue.setSelected(True)
        original = self.board.board_snapshot()
        self.board.activateWindow()
        self.board.top_button.setFocus()
        APP.processEvents()

        QTest.keyClick(self.board.top_button, Qt.Key_Equal, Qt.ShiftModifier)
        self.assertEqual([state['name'] for state in self.board.item_states()], ['green', 'red', 'blue'])
        index = self.board.stack.index()
        QTest.keyClick(self.board.view, Qt.Key_Plus, Qt.KeypadModifier)
        self.assertEqual(self.board.stack.index(), index)
        QTest.keyClick(self.board.view, Qt.Key_Minus, Qt.KeypadModifier)
        self.assertEqual(self.board.board_snapshot(), original)
        self.board.stack.undo()
        self.assertEqual([state['name'] for state in self.board.item_states()], ['green', 'red', 'blue'])
        self.board.stack.redo()
        self.assertEqual(self.board.board_snapshot(), original)
        self.board.stack.undo()
        self.board.select_all()

        self.assertTrue(self.board.copy_selected())
        self.wait_copy()
        copied = QImage.fromData(bytes(clipboard.mime.data('image/png')))
        self.assertEqual(copied.pixelColor(50, 50), QColor('blue'))
        path = self.base/'reordered.png'
        self.assertTrue(self.board.export_to(path))
        self.wait_export()
        self.assertEqual(QImage(str(path)), copied)

        project = self.base/'reordered.lumiref'
        self.board.save_to(project)
        self.board.load_path(project)
        self.wait_imports()
        self.assertEqual([item.name for item in self.board.image_items()], ['blue', 'red', 'green'])

    def test_annotation_layer_menu_and_keys_change_overlap_between_images_and_marks(self):
        from reference_annotations import ReferenceAnnotationItem
        image = self.board.add_image(self.image('black'), point=QPointF())
        arrow = ReferenceAnnotationItem(dict(tool='arrow', color='#0000ff', start=[20,45], end=[120,45], width=7, z=1))
        highlight = ReferenceAnnotationItem(dict(tool='highlight', color='#ff0000', start=[10,15], end=[145,80], width=3, z=2))
        self.board.scene.addItem(arrow)
        self.board.scene.addItem(highlight)
        self.board.scene.clearSelection()
        arrow.setSelected(True)
        self.board.activateWindow()
        APP.processEvents()
        self.assertGreater(highlight.zValue(), arrow.zValue())

        def move_to_front(menu, _):
            layers = next(action.menu() for action in menu.actions() if action.text() == '调整层级')
            next(action for action in layers.actions() if action.text() == '移到最前').trigger()
        with patch('reference_board.MacVectorMenu.exec_', new=move_to_front):
            self.board.show_group_menu(self.board.pos())
        self.assertGreater(arrow.zValue(), highlight.zValue())
        self.assertEqual(image.zValue(), 0)
        front = self.base/'arrow-front.png'
        self.assertTrue(self.board.export_to(front))
        self.wait_export()
        front_sample = QImage(str(front)).pixelColor(100, 45)
        self.assertEqual(front_sample, QColor('blue'))

        QTest.keyClick(self.board.view, Qt.Key_Minus)
        self.assertGreater(highlight.zValue(), arrow.zValue())
        back = self.base/'arrow-back.png'
        self.assertTrue(self.board.export_to(back))
        self.wait_export()
        self.assertGreater(QImage(str(back)).pixelColor(100, 45).red(), front_sample.red())

        QTest.keyClick(self.board.view, Qt.Key_Minus)
        self.assertLess(arrow.zValue(), image.zValue())
        self.board.select_all()
        clipboard = self.isolated_copy_clipboard()
        self.assertTrue(self.board.copy_selected())
        self.wait_copy()
        copied = QImage.fromData(bytes(clipboard.mime.data('image/png')))
        self.assertEqual(copied.pixelColor(100, 45).blue(), 0)
        cross = self.base/'crossed-layers.lumiref'
        self.board.save_to(cross)
        self.board.load_path(cross)
        self.wait_imports()
        self.assertLess(next(ann for ann in self.board.annotation_items() if ann.tool == 'arrow').zValue(),
                        self.board.image_items()[0].zValue())

    def test_export_background_does_not_block_ui_and_close_cancels(self):
        self.board.add_image(self.image())
        started=threading.Event()
        heartbeats=[]
        def slow(path,layers,assets,cancel,**kwargs):
            started.set()
            cancel.wait(4)
            return export_png(path,layers,assets,cancel,**kwargs)
        timer=QTimer(self.board)
        timer.timeout.connect(lambda:heartbeats.append(1))
        timer.start(10)
        path=self.base/'取消.png'
        with patch('reference_board.export_png',side_effect=slow):
            self.board.export_to(path)
            QTest.qWait(120)
            self.assertTrue(started.is_set())
            self.assertGreater(len(heartbeats),3)
            self.assertFalse(self.board.export_button.isEnabled())
            self.assertFalse(self.board.export_to(path))
            self.board.done(0)
            self.board.export_task._pool.shutdown(wait=True)
        timer.stop()
        self.assertFalse(path.exists())

    def test_export_failed_commit_keeps_existing_file(self):
        item=self.board.add_image(self.image())
        path=self.base/'已有.png'
        original=b'previous file bytes'
        path.write_bytes(original)
        class FailedCommit(QSaveFile):
            def commit(self):
                return False
            def errorString(self):
                return 'test commit failure'
        with patch('reference_export.QSaveFile',FailedCommit):
            with self.assertRaisesRegex(OSError,'commit failure'):
                export_png(path,[(item.asset,0,0,160,100)],self.board.assets)
        self.assertEqual(path.read_bytes(),original)

    def test_export_large_scene_is_bounded_and_reports_reduction(self):
        item=self.board.add_image(self.image())
        with patch('reference_export.MAX_PIXELS',10000),patch('reference_export.MAX_SIDE',200):
            result=export_png(self.base/'缩小.png',[(item.asset,0,0,160,100),(item.asset,100000,0,160,100)],self.board.assets)
        self.assertTrue(result['reduced'])
        self.assertLessEqual(result['width'],200)
        self.assertLessEqual(result['width']*result['height'],10000)

    def test_export_empty_selection_does_not_open_save_dialog(self):
        self.board.add_image(self.image())
        self.board.scene.clearSelection()
        with patch('reference_board.QFileDialog.getSaveFileName') as dialog:
            self.board.export_selected()
        dialog.assert_not_called()
        self.assertIn('请先选中',self.board.status.text())

    def isolated_copy_clipboard(self):
        clipboard = IsolatedImageClipboard()
        clipboard.dataChanged.connect(self.board._clipboard_changed)
        self.enterContext(patch.object(QApplication, 'clipboard', return_value=clipboard))
        return clipboard

    def wait_copy(self):
        deadline = time.monotonic()+8
        while self.board.export_task.busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.export_task.busy)

    def test_ctrl_c_copies_selection_as_one_image_without_save_dialog(self):
        from PyQt5.QtGui import QShortcutEvent, QKeySequence
        clipboard = self.isolated_copy_clipboard()
        red = self.board.add_image(self.image('red'), point=QPointF(-100,-50))
        blue = self.board.add_image(self.image('blue'), point=QPointF(100,-50))
        self.board.add_image(self.image('green'), point=QPointF(900,900))
        self.board.scene.clearSelection()
        red.setSelected(True); blue.setSelected(True)
        before = self.board.board_snapshot()
        stack_index = self.board.stack.index()
        self.board.view.scale(.1,.1)
        shortcut = next(s for s in self.board._shortcuts if s.key() == QKeySequence('Ctrl+C'))
        with patch('reference_board.QFileDialog.getSaveFileName') as save_dialog:
            QApplication.sendEvent(shortcut, QShortcutEvent(shortcut.key(), shortcut.id()))
            self.wait_copy()
            save_dialog.assert_not_called()
        self.assertIn('已复制为图片', self.board.status.text())
        self.assertTrue(clipboard.mime.hasImage())
        output = QImage.fromData(bytes(clipboard.mime.data('image/png')))
        self.assertEqual(output.size(), clipboard.mime.imageData().size())
        self.assertEqual((output.width(),output.height()), (360,100))
        self.assertEqual(output.pixelColor(0,0), QColor('red'))
        self.assertEqual(output.pixelColor(210,10), QColor('blue'))
        self.assertEqual(output.pixelColor(180,50).alpha(), 0)
        self.assertEqual(self.board.board_snapshot(), before)
        self.assertEqual(self.board.stack.index(), stack_index)

    def test_copy_keeps_group_frame_name_and_attached_callout(self):
        from reference_annotations import ReferenceAnnotationItem
        clipboard = self.isolated_copy_clipboard()
        item = self.board.add_image(self.image('red'), point=QPointF(0,0))
        item.group_id, item.group_name = 'group', '素材组'
        ann = ReferenceAnnotationItem(dict(tool='text', text='img_AvatarFrame_97', backdrop='callout',
            start=[220,20], end=[100,40], font_size=22, anchor_id=item.uid))
        self.board.scene.addItem(ann)
        ann.setSelected(False)
        snapshot = self.board._render_snapshot(True)
        self.assertEqual(len(snapshot[2]), 1)
        self.assertEqual(len(snapshot[3]), 1)
        self.assertTrue(self.board.copy_selected())
        self.wait_copy()
        copied = QImage.fromData(bytes(clipboard.mime.data('image/png')))
        path = self.base/'expected-copy.png'
        export_png(path,snapshot[0],snapshot[1],groups=snapshot[2],annotations=snapshot[3])
        self.assertEqual(copied, QImage(str(path)))
        self.assertGreater(copied.width(), 300)
        self.assertGreater(copied.height(), 100)

    def test_empty_selection_and_render_failure_preserve_clipboard(self):
        clipboard = self.isolated_copy_clipboard()
        self.assertFalse(self.board.copy_selected())
        self.assertEqual(clipboard.mime.text(), '原剪贴板')
        self.board.add_image(self.image())
        with patch('reference_board.render_clipboard_image', side_effect=ValueError('图片无法读取')):
            self.assertTrue(self.board.copy_selected())
            self.wait_copy()
        self.assertIn('复制失败', self.board.status.text())
        self.assertEqual(clipboard.mime.text(), '原剪贴板')

    def test_async_copy_does_not_overwrite_new_clipboard_contents(self):
        from reference_export import render_clipboard_image
        clipboard = self.isolated_copy_clipboard()
        self.board.add_image(self.image())
        gate = threading.Event()
        self.addCleanup(gate.set)
        def slow(*args, **kwargs):
            gate.wait(3)
            return render_clipboard_image(*args, **kwargs)
        with patch('reference_board.render_clipboard_image', side_effect=slow):
            self.assertTrue(self.board.copy_selected())
            later = QMimeData(); later.setText('用户新复制的内容')
            clipboard.setMimeData(later)
            gate.set()
            self.wait_copy()
        self.assertEqual(clipboard.mime.text(), '用户新复制的内容')
        self.assertIn('未覆盖', self.board.status.text())

    def test_closing_board_discards_pending_copy(self):
        from reference_export import render_clipboard_image
        clipboard = self.isolated_copy_clipboard()
        self.board.add_image(self.image())
        gate = threading.Event()
        self.addCleanup(gate.set)
        def slow(*args, **kwargs):
            gate.wait(3)
            return render_clipboard_image(*args, **kwargs)
        with patch('reference_board.render_clipboard_image', side_effect=slow):
            self.assertTrue(self.board.copy_selected())
            self.board.done(0)
            gate.set()
            self.board.export_task._pool.shutdown(wait=True)
            APP.processEvents()
        self.assertEqual(clipboard.mime.text(), '原剪贴板')

    def test_copy_in_text_editor_uses_text_copy(self):
        self.isolated_copy_clipboard()
        with patch.object(self.board.text_editor, 'isVisible', return_value=True), \
                patch.object(self.board.text_editor.editor, 'copy') as copy_text:
            self.assertFalse(self.board.copy_selected())
            copy_text.assert_called_once()
        self.assertFalse(self.board.export_task.busy)

    def image(self, color='red'):
        image = QImage(160, 100, QImage.Format_RGBA8888)
        image.fill(QColor(color))
        return image

    def test_file_import_decodes_off_ui_thread_and_keeps_original_pixels(self):
        from PyQt5.QtGui import QImageReader
        path=self.base/'large.png'
        image=QImage(3000,1800,QImage.Format_RGB32)
        image.fill(QColor('blue'))
        image.save(str(path))
        ui_thread=threading.get_ident()
        calls=[]
        read=QImageReader.read
        def tracked(reader):
            calls.append(threading.get_ident())
            return read(reader)
        with patch.object(QImageReader,'read',tracked):
            self.board.add_files([str(path)])
            deadline=time.monotonic()+5
            while not self.board.scene.items() and time.monotonic()<deadline:
                QTest.qWait(10)
        self.assertTrue(calls)
        self.assertNotIn(ui_thread,calls)
        self.assertEqual(len(self.board.scene.items()),1)
        embedded=next(iter(self.board.assets.values()))
        self.assertEqual(QImage.fromData(embedded).size(),image.size())

    def test_import_batches_remain_responsive_and_close_restores_all_images(self):
        from PyQt5.QtGui import QImageReader
        paths=[]
        for color in ('red','blue'):
            path=self.base/(color+'.png')
            self.image(color).save(str(path))
            paths.append(str(path))
        entered=threading.Event()
        release=threading.Event()
        read=QImageReader.read
        def blocked(reader):
            entered.set()
            release.wait(3)
            return read(reader)
        beats=[]
        timer=QTimer(self.board)
        timer.timeout.connect(lambda: beats.append(1))
        timer.start(10)
        try:
            with patch.object(QImageReader,'read',blocked):
                self.board.add_files(paths[:1])
                self.board.add_files(paths[1:])
                QTest.qWait(100)
                self.assertTrue(entered.is_set())
                self.assertGreater(len(beats),2)
                self.board.done(0)
                self.assertFalse(self.board.isVisible())
                release.set()
                self.wait_imports()
            self.assertFalse(self.board.assets)
            self.board.ensure_loaded()
            self.wait_imports()
            self.assertEqual({i.name for i in self.board.scene.items()},{'red.png','blue.png'})
        finally:
            release.set()
            timer.stop()

    def test_save_runs_off_ui_thread_and_does_not_mark_later_edits_clean(self):
        self.board.add_image(self.image())
        path=self.base/'async-save.lumiref'
        self.board.save_to(path)
        before=self.board.item_states()
        self.board.scene.items()[0].setPos(10,20)
        self.board.record_change(before,'移动')
        entered=threading.Event()
        release=threading.Event()
        threads=[]
        write=zipfile.ZipFile.writestr
        def slow(archive,*args,**kwargs):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
            return write(archive,*args,**kwargs)
        try:
            with patch.object(zipfile.ZipFile,'writestr',slow):
                self.board.save()
                QTest.qWait(70)
                self.assertTrue(entered.is_set())
                self.assertNotIn(threading.get_ident(),threads)
                before=self.board.item_states()
                self.board.scene.items()[0].setPos(30,40)
                self.board.record_change(before,'再次移动')
                release.set()
                self.wait_imports()
            self.assertFalse(self.board.stack.isClean())
            doc,_=load_document(path)
            self.assertEqual((doc['items'][0]['x'],doc['items'][0]['y']),(10,20))
            self.board.save()
            self.wait_imports()
            self.assertTrue(self.board.stack.isClean())
        finally:
            release.set()

    def test_screenshot_entry_encodes_off_ui_thread_and_preserves_snapshot(self):
        controller=main.LumiPinController.__new__(main.LumiPinController)
        controller.reference_board=self.board
        source=self.image('red')
        threads=[]
        save=QImage.save
        def tracked(image,*args,**kwargs):
            threads.append(threading.get_ident())
            return save(image,*args,**kwargs)
        with patch.object(QImage,'save',tracked):
            controller.add_to_reference(source)
            source.fill(QColor('blue'))
            self.wait_imports()
        self.assertTrue(threads)
        self.assertNotIn(threading.get_ident(),threads)
        self.assertEqual(len(self.board.scene.items()),1)
        data=next(iter(self.board.assets.values()))
        self.assertEqual(QImage.fromData(data).pixelColor(10,10),QColor('red'))

    def test_failed_recovery_save_after_import_keeps_board_visible_and_retryable(self):
        path=self.base/'pending.png'
        self.image().save(str(path))
        self.board.add_files([str(path)])
        self.board.done(0)
        with patch('reference_document.os.replace',side_effect=OSError('disk busy')):
            self.wait_imports()
        self.assertTrue(self.board.isVisible())
        self.assertEqual(len(self.board.scene.items()),1)
        self.assertFalse(self.board.stack.isClean())
        self.board.done(0)
        self.wait_imports()
        self.assertFalse(self.board.assets)
        self.board.ensure_loaded()
        self.wait_imports()
        self.assertEqual(len(self.board.scene.items()),1)

    def test_open_reads_and_decodes_off_ui_thread_without_losing_original_pixels(self):
        from PyQt5.QtGui import QImageReader
        self.board.add_image(self.image('blue'))
        path=self.base/'open.lumiref'
        self.board.save_to(path)
        self.board.new()
        threads=[]
        read=QImageReader.read
        def tracked(reader):
            threads.append(threading.get_ident())
            return read(reader)
        with patch('reference_board.QFileDialog.getOpenFileName',return_value=(str(path),'')):
            with patch.object(QImageReader,'read',tracked):
                self.board.open()
                self.wait_imports()
        self.assertTrue(threads)
        self.assertNotIn(threading.get_ident(),threads)
        self.assertEqual(len(self.board.scene.items()),1)
        self.assertEqual(QImage.fromData(next(iter(self.board.assets.values()))).pixelColor(1,1),QColor('blue'))
        self.assertEqual(self.board.file_path,path)

    def test_close_saves_off_ui_thread_and_reopening_preserves_new_edits(self):
        self.board.add_image(self.image())
        entered=threading.Event()
        release=threading.Event()
        threads=[]
        import os
        fsync=os.fsync
        def slow(fd):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
            return fsync(fd)
        try:
            with patch('reference_document.os.fsync',slow):
                self.board.done(0)
                QTest.qWait(70)
                self.assertTrue(entered.is_set())
                self.assertNotIn(threading.get_ident(),threads)
                self.assertFalse(self.board.isVisible())
                self.board.show()
                original=self.board.item_states()
                self.board.scene.items()[0].setPos(123,456)
                self.board.record_change(original,'重新打开后移动')
                release.set()
                self.wait_imports()
            self.assertTrue(self.board.isVisible())
            self.assertEqual(len(self.board.scene.items()),1)
            self.assertFalse(self.board.stack.isClean())
            self.board.done(0)
            self.wait_imports()
            self.assertFalse(self.board.assets)
            self.board.ensure_loaded()
            self.wait_imports()
            item=self.board.scene.items()[0]
            self.assertEqual((item.x(),item.y()),(123,456))
        finally:
            release.set()

    def test_app_quit_waits_for_pending_import_and_saved_recovery(self):
        path=self.base/'quit-pending.png'
        self.image('blue').save(str(path))
        self.board.add_files([str(path)])
        controller=Mock()
        controller.reference_board=self.board
        controller._reference_quit_pending=False
        controller.actions.prepare_quit.return_value=True
        saved_at_quit=[]
        controller.app.quit.side_effect=lambda: saved_at_quit.append(load_document(self.board.session_path)[0])
        main.LumiPinController.quit_app(controller)
        self.wait_imports()
        controller.app.quit.assert_called_once()
        self.assertEqual([i['name'] for i in saved_at_quit[0]['items']],['quit-pending.png'])
        controller.hud_toast.show_toast.assert_not_called()

    def test_close_and_app_quit_share_queue_without_deadlock_or_empty_overwrite(self):
        self.board.add_image(self.image('blue'))
        controller=Mock()
        controller.reference_board=self.board
        controller._reference_quit_pending=False
        controller.actions.prepare_quit.return_value=True
        self.board.done(0)
        main.LumiPinController.quit_app(controller)
        main.LumiPinController.quit_app(controller)  # 重复退出不追加另一条保存链。
        self.wait_imports()
        controller.app.quit.assert_called_once()
        doc,assets=load_document(self.board.session_path)
        self.assertEqual(len(doc['items']),1)
        self.assertEqual(QImage.fromData(next(iter(assets.values()))).pixelColor(1,1),QColor('blue'))

    def test_app_quit_save_failure_keeps_instance_and_retry_succeeds(self):
        self.board.add_image(self.image())
        controller=Mock()
        controller.reference_board=self.board
        controller._reference_quit_pending=False
        controller.actions.prepare_quit.return_value=True
        with patch('reference_document.os.replace',side_effect=OSError('disk busy')):
            main.LumiPinController.quit_app(controller)
            self.wait_imports()
        controller.app.quit.assert_not_called()
        controller.actions.close.assert_not_called()
        self.assertFalse(controller._reference_quit_pending)
        self.assertEqual(len(self.board.scene.items()),1)
        main.LumiPinController.quit_app(controller)
        self.wait_imports()
        controller.app.quit.assert_called_once()

    def test_many_large_images_fit_preview_budget_and_keep_original_export(self):
        for index in range(22):
            image=QImage(2048,2048,QImage.Format_ARGB32)
            image.fill(QColor.fromHsv(index*13,255,200))
            self.board.add_image(image,name=str(index),point=QPointF(index*450,0))
        self.assertEqual(len(self.board.scene.items()),22)
        self.board.select_all()
        self.assertTrue(self.board.group_selected('大图组'))
        self.board.stack.undo()
        self.assertEqual(len(self.board.scene.items()),22)
        self.board.scene.clearSelection()
        chosen=next(i for i in self.board.scene.items() if i.name=='0')
        chosen.setSelected(True)
        output=self.base/'original-detail.png'
        self.board.export_to(output,selected_only=True)
        self.wait_export()
        exported=QImage(str(output))
        self.assertEqual((exported.width(),exported.height()),(2048,2048))
        self.assertEqual(exported.pixelColor(100,100).getRgb(),(200,0,0,255))

    def test_visible_zoom_requests_sharp_preview_without_changing_geometry(self):
        from PyQt5.QtGui import QPainter
        image=QImage(2100,1050,QImage.Format_ARGB32)
        image.fill(QColor('red'))
        item=self.board.add_image(image)
        original=item.state()
        body=QRect(item.body.toRect())
        self.board.view.resetTransform()
        self.board.view.scale(4,4)
        self.board.view.centerOn(item.sceneBoundingRect().center())
        surface=QImage(self.board.view.size(),QImage.Format_ARGB32)
        surface.fill(Qt.transparent)
        painter=QPainter(surface)
        self.board.view.render(painter)
        painter.end()
        deadline=time.monotonic()+5
        while self.board.preview_cache.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.preview_cache.busy)
        self.assertGreaterEqual(item.preview_image.width(),1600)
        self.assertLessEqual(item.preview_image.width(),2048)
        self.assertEqual(item.body.toRect(),body)
        self.assertEqual(item.state(),original)

    def test_minimize_restore_cycles_preserve_canvas_with_and_without_topmost(self):
        self.board.add_image(self.image(),point=QPointF(23,45))
        original=self.board.item_states()
        index=self.board.stack.index()
        for topmost in (True,False):
            self.board.top_button.setChecked(topmost)
            self.board.toggle_top(topmost)
            QTest.qWait(220)
            geometry=self.board.geometry()
            view=self.board.document()['view']
            for _ in range(3):
                with patch.object(self.board.export_task,'cancel') as cancel:
                    QTest.mouseClick(self.board.minimize_button,Qt.LeftButton)
                    APP.processEvents()
                    self.assertTrue(self.board.isMinimized())
                    self.assertTrue(self.board.assets)
                    self.board.showNormal()
                    APP.processEvents()
                    cancel.assert_not_called()
                self.assertFalse(self.board.isMinimized())
                self.assertEqual(self.board.geometry(),geometry)
                self.assertEqual(self.board.item_states(),original)
                self.assertEqual(self.board.stack.index(),index)
                self.assertEqual(self.board.document()['view'],view)
                self.assertEqual(bool(self.board.windowFlags() & Qt.WindowStaysOnTopHint),topmost)

    def test_controller_entry_restores_minimized_board(self):
        self.board.add_image(self.image())
        controller=main.LumiPinController.__new__(main.LumiPinController)
        controller.reference_board=self.board
        self.board.minimize_to_taskbar()
        self.assertTrue(self.board.isMinimized())
        self.assertIs(controller.show_reference_board(),self.board)
        self.assertFalse(self.board.isMinimized())
        self.assertTrue(self.board.isVisible())
        self.assertEqual(len(self.board.scene.items()),1)

    def test_canvas_is_standalone_window_with_native_minimize_hint(self):
        self.assertEqual(self.board.windowFlags() & Qt.WindowType_Mask,Qt.Window)
        self.assertTrue(self.board.windowFlags() & Qt.WindowMinimizeButtonHint)
        self.assertIsNone(self.board.parentWidget())

    def test_maximize_restore_keeps_window_geometry_content_and_zoom(self):
        self.board.add_image(self.image(),point=QPointF(23,45))
        self.board._finish_entrance_motion()
        geometry=self.board.geometry()
        states=self.board.item_states()
        index=self.board.stack.index()
        zoom=self.board.view.transform().m11()
        self.assertTrue(self.board.windowFlags() & Qt.WindowMaximizeButtonHint)
        for _ in range(2):
            QTest.mouseClick(self.board.maximize_button,Qt.LeftButton)
            APP.processEvents()
            self.assertTrue(self.board.isMaximized())
            self.assertFalse(self.board.isFullScreen())
            self.assertEqual(self.board.maximize_button.accessibleName(),'还原')
            self.assertFalse(self.board.size_grip.isVisible())
            QTest.mouseClick(self.board.maximize_button,Qt.LeftButton)
            APP.processEvents()
            self.assertFalse(self.board.isMaximized())
            self.assertEqual(self.board.geometry(),geometry)
            self.assertEqual(self.board.item_states(),states)
            self.assertEqual(self.board.stack.index(),index)
            self.assertEqual(self.board.view.transform().m11(),zoom)
            self.assertEqual(self.board.maximize_button.accessibleName(),'最大化')

    def test_title_double_click_and_minimize_restore_preserve_maximized_state(self):
        self.board._finish_entrance_motion()
        geometry=self.board.geometry()
        QTest.mouseDClick(self.board.hud_title_lbl,Qt.LeftButton)
        self.assertTrue(self.board.isMaximized())
        for topmost in (False,True):
            self.board.top_button.setChecked(topmost)
            self.board.toggle_top(topmost)
            APP.processEvents()
            self.assertTrue(self.board.isMaximized())
            self.board.minimize_to_taskbar()
            self.assertTrue(self.board.isMinimized())
            controller=main.LumiPinController.__new__(main.LumiPinController)
            controller.reference_board=self.board
            controller.show_reference_board()
            self.assertTrue(self.board.isMaximized())
            self.assertFalse(self.board.isMinimized())
        QTest.mouseDClick(self.board.hud_title_lbl,Qt.LeftButton)
        APP.processEvents()
        self.assertFalse(self.board.isMaximized())
        self.assertEqual(self.board.geometry(),geometry)

    def test_add_arrange_multiselect_delete_and_undo(self):
        for i in range(3):
            self.board.add_image(self.image(), point=QPointF(i*10, i*20))
        self.board.select_all()
        original = self.board.item_states()
        self.board.arrange()
        arranged = self.board.item_states()
        self.assertNotEqual(original, arranged)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(), original)
        self.board.stack.redo()
        self.assertEqual(self.board.item_states(), arranged)
        self.board.select_all()
        self.board.delete_selected()
        self.assertEqual(len(self.board.scene.items()), 0)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(), arranged)
        self.assertEqual(len(self.board.assets), 1)  # 相同图片只嵌入一次。

    def test_embedded_images_restore_without_original_files(self):
        source = self.base/'source.png'
        self.image().save(str(source))
        self.board.add_files([str(source)])
        self.wait_imports()
        item = self.board.scene.items()[0]
        item.setScale(1.7)
        item.setPos(345, -210)
        original = self.board.item_states()
        target = self.base/'共享中文画布.lumiref'
        self.board.save_to(target)
        source.unlink()
        self.board.load_path(target)
        self.assertEqual(self.board.item_states(), original)
        self.assertFalse(self.board.scene.items()[0].preview_image.isNull())
        doc, _ = load_document(target)
        self.assertNotIn('file_path', doc)

    def test_portrait_arrangement_fits_all_and_repeat_does_not_drift(self):
        self.board.resize(860,1200)
        APP.processEvents()
        image=QImage(640,360,QImage.Format_RGB32)
        image.fill(QColor('blue'))
        for i in range(6):
            self.board.add_image(image, point=QPointF(i*30,i*20))
        self.board.select_all()
        before=self.board.item_states()
        self.board.arrange()
        after=self.board.item_states()
        for old,new in zip(before,after):
            self.assertEqual(old['scale'],new['scale'])
        view=self.board.view
        visible=view.mapToScene(view.viewport().rect()).boundingRect()
        self.assertTrue(all(visible.contains(item.sceneBoundingRect()) for item in self.board.scene.items()))
        self.assertEqual(len({round(s['x'],6) for s in after}),2)
        self.assertEqual(len({round(s['y'],6) for s in after}),3)
        self.board.arrange()
        self.assertEqual(self.board.item_states(),after)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)
        self.board.stack.redo()
        self.assertEqual(self.board.item_states(),after)

    def test_selected_arrangement_fits_selection_and_leaves_distant_image_unchanged(self):
        distant=self.board.add_image(self.image(),point=QPointF(100000,100000))
        original=distant.state()
        a=self.board.add_image(self.image(),point=QPointF(0,0))
        b=self.board.add_image(self.image(),point=QPointF(10,10))
        a.setSelected(True)
        b.setSelected(True)
        self.board.arrange()
        self.assertEqual(distant.state(),original)
        visible=self.board.view.mapToScene(self.board.view.viewport().rect()).boundingRect()
        self.assertTrue(visible.contains(a.sceneBoundingRect()))
        self.assertTrue(visible.contains(b.sceneBoundingRect()))
        self.assertFalse(visible.intersects(distant.sceneBoundingRect()))

    def test_close_releases_images_and_restores_session_and_dirty_state(self):
        self.board.add_image(self.image())
        self.board.save_to(self.base/'project.lumiref')
        before = self.board.item_states()
        self.board.scene.items()[0].setPos(-600, 900)
        self.board.record_change(before, '移动')
        expected = self.board.item_states()
        self.board.done(0)
        self.wait_imports()
        self.assertFalse(self.board.assets)
        self.assertFalse(self.board._images)
        self.assertFalse(self.board.scene.items())
        self.board.ensure_loaded()
        self.wait_imports()
        self.assertEqual(self.board.item_states(), expected)
        self.assertEqual(self.board.file_path, self.base/'project.lumiref')
        self.assertFalse(self.board.stack.isClean())

    def test_atomic_save_failure_preserves_previous_file(self):
        self.board.add_image(self.image())
        path = self.base/'protected.lumiref'
        self.board.save_to(path)
        previous = path.read_bytes()
        self.board.add_image(self.image('blue'))
        with patch('reference_document.os.replace', side_effect=OSError('busy')):
            with self.assertRaises(OSError):
                self.board.save_to(path)
        self.assertEqual(path.read_bytes(), previous)
        self.assertFalse(list(self.base.glob('*.tmp')))

    def test_corrupt_document_does_not_replace_current_canvas(self):
        self.board.add_image(self.image())
        original = self.board.item_states()
        path = self.base/'broken.lumiref'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('manifest.json', json.dumps({'version':1,'items':[{'asset':'../../outside'}]}))
        with self.assertRaises(ValueError):
            self.board.load_path(path)
        self.assertEqual(self.board.item_states(), original)

    def test_digest_and_nonfinite_geometry_are_rejected(self):
        self.board.add_image(self.image())
        document = self.board.document()
        document['items'][0]['x'] = float('nan')
        with self.assertRaises(ValueError):
            save_document(self.base/'bad.lumiref', document, self.board.assets)
        document['items'][0]['x'] = 0
        assets = dict(self.board.assets)
        assets[next(iter(assets))] = b'not image'
        with self.assertRaises(ValueError):
            save_document(self.base/'bad.lumiref', document, assets)

    def test_import_mime_urls_and_image(self):
        source = self.base/'image.png'
        self.image().save(str(source))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source)), QUrl('https://example.com/no-download.png')])
        self.board.import_mime(mime, QPointF(1, 2))
        mime = QMimeData()
        mime.setImageData(self.image('blue'))
        self.board.import_mime(mime)
        self.wait_imports()
        self.assertEqual(len(self.board.scene.items()), 2)

    def test_mouse_drag_is_undoable(self):
        self.board.add_image(self.image(), point=QPointF(0,0))
        self.board.fit_all()
        item = self.board.scene.items()[0]
        point = self.board.view.mapFromScene(item.sceneBoundingRect().center())
        original = item.pos()
        QTest.mousePress(self.board.view.viewport(), Qt.LeftButton, pos=point)
        # QtTest.mouseMove 不携带按键状态，用真实 QMouseEvent 模拟该控件的拖动。
        from PyQt5.QtGui import QMouseEvent
        from PyQt5.QtCore import QEvent, QPoint
        moved = point+QPoint(30,20)
        APP.sendEvent(self.board.view.viewport(), QMouseEvent(QEvent.MouseMove, moved, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QTest.mouseRelease(self.board.view.viewport(), Qt.LeftButton, pos=moved)
        self.assertNotEqual(item.pos(), original)
        self.board.stack.undo()
        self.assertEqual(self.board.scene.items()[0].pos(), original)

    def test_top_flag_and_view_transform_round_trip(self):
        self.board.add_image(self.image())
        self.board.top_button.setChecked(False)
        self.board.toggle_top(False)
        self.board.view.resetTransform()
        self.board.view.scale(.7,.7)
        self.board.view.centerOn(100, 200)
        self.board.save_to(self.base/'view.lumiref')
        self.board.load_path(self.base/'view.lumiref')
        self.assertFalse(bool(self.board.windowFlags() & Qt.WindowStaysOnTopHint))
        self.assertAlmostEqual(self.board.view.transform().m11(), .7)

    def test_corner_resize_and_wheel_zoom_are_separate_and_undoable(self):
        from PyQt5.QtGui import QMouseEvent, QWheelEvent
        from PyQt5.QtCore import QEvent, QPoint
        item = self.board.add_image(self.image(), point=QPointF(0, 0))
        self.board.fit_all()
        viewport = self.board.view.viewport()
        corner = self.board.view.mapFromScene(item.mapToScene(item.body.bottomRight()))
        moved = corner + QPoint(30, 0)
        QTest.mousePress(viewport, Qt.LeftButton, pos=corner)
        APP.sendEvent(viewport, QMouseEvent(QEvent.MouseMove, moved, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=moved)
        self.assertGreater(item.scale(), 1)
        self.board.stack.undo()
        item = self.board.scene.items()[0]
        self.assertAlmostEqual(item.scale(), 1)
        item.setSelected(True)
        position = QPointF(viewport.rect().center())
        def wheel(modifiers):
            APP.sendEvent(viewport, QWheelEvent(position, position, QPoint(), QPoint(0, 120), Qt.NoButton, modifiers, Qt.NoScrollPhase, False))
        zoom = self.board.view.transform().m11()
        wheel(Qt.NoModifier)
        self.assertGreater(self.board.view.transform().m11(), zoom)
        self.assertAlmostEqual(item.scale(), 1)
        zoom = self.board.view.transform().m11()
        wheel(Qt.ControlModifier)
        self.assertGreater(item.scale(), 1)
        self.assertAlmostEqual(self.board.view.transform().m11(), zoom)
        self.board.stack.undo()
        self.assertAlmostEqual(self.board.scene.items()[0].scale(), 1)

    def test_capture_reference_releases_overlay_and_routes_pixels(self):
        config = ConfigManager(str(self.base/'config'))
        detector = SimpleNamespace(get_region_at=lambda *a, **k: (QRect(0,0,50,50), 'test'))
        image = QImage(640,400,QImage.Format_RGB32)
        image.fill(QColor('white'))
        with patch('capture_overlay.set_window_virtual_geometry'):
            overlay = CaptureOverlay(image, QRect(0,0,640,400), detector, config, auto_reference=True)
        overlay.setAttribute(Qt.WA_DontShowOnScreen)
        outputs = []
        overlay.captureCompleted.connect(lambda *args: outputs.append(args))
        overlay.selection_rect = QRect(10,10,100,80)
        overlay.state = overlay.STATE_LOCKED
        overlay._refresh_crop_cache()
        overlay._on_action_triggered('reference')
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0][3], 'reference')
        self.assertFalse(outputs[0][0].isNull())
        self.assertFalse(overlay.isVisible())
        overlay.deleteLater()
        APP.processEvents()


if __name__ == '__main__':
    unittest.main()
