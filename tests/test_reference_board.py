"""参考画布的真实 Qt 编辑、持久化、失败保护与截图联动，不操作用户桌面。"""
from contextlib import contextmanager
import copy
import json
import os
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
from PyQt5.QtCore import QObject, pyqtSignal, QMimeData, QPoint, QPointF, QRect, QSaveFile, QTimer, Qt, QUrl
from PyQt5.QtGui import QColor, QContextMenuEvent, QDragEnterEvent, QDropEvent, QImage
from PyQt5.QtWidgets import QApplication, QMessageBox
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

    def test_plain_image_copy_and_export_preserve_exact_alpha_rgb_and_dimensions(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        source = QImage(625, 920, QImage.Format_ARGB32)
        source.fill(QColor(215, 46, 46, 80))
        source.setText('Comment', '不随画布发送的来源说明')
        for alpha in range(256):
            source.setPixelColor(alpha, 2, QColor(215, 46, 46, alpha))
        item = board.add_image(source, point=QPointF(-122.1, 155))
        item.setScale(.77)
        board.view.scale(.6, .6)
        board.copy_selected()
        self.wait_copy()
        path = self.base / '透明光效.png'
        board.export_to(path, selected_only=True)
        self.wait_export()
        for image in (clipboard.mime.imageData(), QImage.fromData(bytes(clipboard.mime.data('image/png'))),
                      QImage(str(path))):
            self.assertEqual(image.size(), source.size())
            self.assertEqual(image.pixelColor(1, 2), source.pixelColor(1, 2))
            self.assertEqual(image, source)
            self.assertFalse(image.textKeys())

    def test_composite_dimensions_ignore_roundoff_but_keep_fractional_edge(self):
        from reference_export import render_image
        image = QImage(625, 920, QImage.Format_ARGB32)
        image.fill(Qt.green)
        item = self.board.add_image(image)
        h = 400 * 920 / 625
        for gap, expected_width in ((0, 1250), (.001, 1251)):
            layers = [(item.asset, 0, 0, 400, h), (item.asset, 400 + gap, 0, 400, h)]
            result = render_image(layers, self.board.assets)
            self.assertEqual((result['width'], result['height']), (expected_width, 920))

    def test_single_layer_still_respects_resize_and_pixel_budget(self):
        from reference_export import render_image
        item = self.board.add_image(self.image())
        stretched = render_image([(item.asset, 0, 0, 160, 120)], self.board.assets)
        self.assertEqual((stretched['width'], stretched['height']), (160, 120))
        with patch('reference_export.MAX_PIXELS', 5000), patch('reference_export.MAX_SIDE', 100):
            result = render_image([(item.asset, 0, 0, 160, 100)], self.board.assets)
        self.assertTrue(result['reduced'])
        self.assertLessEqual(max(result['width'], result['height']), 100)
        self.assertLessEqual(result['width'] * result['height'], 5000)

    def test_export_distant_images_keeps_subpixel_coverage_at_both_edges(self):
        source = QImage(96, 40, QImage.Format_ARGB32)
        source.fill(Qt.red)
        self.board.add_image(source, point=QPointF(-850000, 0))
        source.fill(Qt.blue)
        self.board.add_image(source, point=QPointF(850000, 0))
        path = self.base / '相距很远.png'
        self.assertTrue(self.board.export_to(path))
        self.wait_export()
        image = QImage(str(path))
        self.assertEqual((image.width(), image.height()), (16384, 1))
        first, last = image.pixelColor(0, 0), image.pixelColor(image.width()-1, 0)
        self.assertGreater(first.alpha(), 0)
        self.assertGreater(last.alpha(), 0)
        self.assertGreater(first.red(), first.blue())
        self.assertGreater(last.blue(), last.red())
        self.assertEqual(image.pixelColor(image.width()//2, 0).alpha(), 0)

    def test_export_respects_layer_order(self):
        self.board.add_image(self.image('red'),point=QPointF(0,0))
        self.board.add_image(self.image('blue'),point=QPointF(0,0))
        path=self.base/'叠放.png'
        self.board.export_to(path)
        self.wait_export()
        self.assertEqual(QImage(str(path)).pixelColor(50,50),QColor('blue'))

    def test_repeated_export_assets_reuse_only_matching_decode_sizes(self):
        import reference_export

        item = self.board.add_image(self.image('red'), name='复用原图', point=QPointF())
        self.wait_imports()
        key = item.asset
        layers = [(key, 0, 0, 100, 100), (key, 110, 0, 100, 100), (key, 220, 0, 200, 200)]
        assets = {key: self.board.assets[key]}
        with patch.object(reference_export, 'MAX_SIDE', 120), \
                patch.object(reference_export, '_reader', wraps=reference_export._reader) as reader:
            result = reference_export.render_image(layers, assets)
            self.assertEqual(reader.call_count, 3)  # 一次尺寸读取，两种输出尺寸各解码一次。
        with patch.object(reference_export, 'MAX_SIDE', 120), patch.object(reference_export, '_DECODE_CACHE_BYTES', 0):
            uncached = reference_export.render_image(layers, assets)
        self.assertEqual(result['image'], uncached['image'])
        self.assertTrue(result['reduced'])
        self.assertEqual(result['image'].pixelColor(10, 10), QColor('red'))
        self.assertEqual(result['image'].pixelColor(100, 35), QColor('red'))

    def test_frosted_export_samples_large_area_without_copying_original_pixels(self):
        import reference_export

        image = QImage(1600, 900, QImage.Format_ARGB32)
        image.fill(QColor('white'))
        item = self.board.add_image(image, name='模糊底图', point=QPointF())
        self.wait_imports()
        key = item.asset
        backdrop = dict(tool='rect', color='#555555', start=[100, 100], end=[1500, 800],
                        width=3, z=1, layer_z=1, backdrop='blur_dark')
        original_copy = QImage.copy

        def bounded_copy(source, *args):
            if args:
                self.assertLessEqual(args[0].width(), 360, '不应复制整块高清模糊底衬')
            return original_copy(source, *args)

        with patch.object(QImage, 'copy', new=bounded_copy):
            result = reference_export.render_image([(key, 0, 0, 1600, 900, 0)],
                                                   {key: self.board.assets[key]}, annotations=[backdrop])
        self.assertEqual(result['image'].pixelColor(20, 20), QColor('white'))
        self.assertLess(result['image'].pixelColor(800, 450).lightness(), 180)

    def test_frosted_export_bounded_sampling_preserves_alpha_on_crop_edges(self):
        from reference_annotations import blur_premultiplied_qimage
        from reference_export import _blur_export_backdrop

        image = QImage(1300, 800, QImage.Format_ARGB32_Premultiplied)
        image.fill(QColor(200, 100, 60, 128))
        interior = QRect(100, 150, 1000, 600)
        expected = blur_premultiplied_qimage(image.copy(interior), blur_radius=10, max_side=360)
        self.assertEqual(_blur_export_backdrop(image, interior, 10), expected)

        at_bottom = _blur_export_backdrop(image, QRect(100, 200, 1000, 600), 10)
        self.assertEqual(at_bottom.size(), expected.size())
        self.assertEqual(at_bottom.pixelColor(180, 100), expected.pixelColor(180, 100))

        across_edges = _blur_export_backdrop(image, QRect(400, 300, 1200, 800), 10)
        self.assertEqual((across_edges.width(), across_edges.height()), (360, 240))
        self.assertEqual(across_edges.pixelColor(140, 60).alpha(), 128)
        self.assertEqual(across_edges.pixelColor(350, 60).alpha(), 0)
        self.assertEqual(across_edges.pixelColor(140, 230).alpha(), 0)

    def test_plus_minus_reorder_images_and_preserve_multiselection_undo_and_exports(self):
        clipboard = self.isolated_copy_clipboard()
        red, blue, green = [self.board.add_image(self.image(color), name=color, point=QPointF())
                            for color in ('red', 'blue', 'green')]
        green.setSelected(False)
        red.setSelected(True)
        blue.setSelected(True)
        original = self.board.board_snapshot()
        # 路由到测试窗口的 QShortcut，不依赖平台为隐藏窗口授予前台焦点。
        APP.setActiveWindow(self.board)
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

    def test_right_click_displays_complete_menu_and_layer_submenu_immediately(self):
        from actions_bar import MacVectorMenu
        from reference_annotations import ReferenceAnnotationItem

        image = self.board.add_image(self.image('black'), point=QPointF())
        annotation = ReferenceAnnotationItem(dict(
            tool='highlight', color='#ff0000', start=[15, 15], end=[100, 80], width=3, z=1,
        ))
        self.board.scene.addItem(annotation)
        view = self.board.view
        view.centerOn(image.sceneBoundingRect().center())
        viewport = view.viewport()
        point = view.mapFromScene(image.mapToScene(QPointF(5, 5)))
        global_point = viewport.mapToGlobal(point)
        opened = []
        frames = []
        blank_actions = []
        original_init = MacVectorMenu.__init__

        def hide_from_desktop(menu, *args, **kwargs):
            original_init(menu, *args, **kwargs)
            menu.setAttribute(Qt.WA_DontShowOnScreen)
            opened.append(menu)

        def inspect(menu):
            rows = [menu.actionGeometry(action) for action in menu.actions() if not action.isSeparator()]
            work_area = menu.screen().availableGeometry()
            # 滚动菜单可以在首帧只展示屏内的动作。通常尺寸下仍检查整份菜单没有被裁切。
            complete = bool(rows) and all(not rect.isEmpty() for rect in rows) and work_area.contains(menu.geometry())
            if menu.sizeHint().height() <= work_area.height():
                complete = complete and all(menu.rect().contains(rect) for rect in rows)
            else:
                complete = complete and menu.rect().contains(rows[0])
            frames.append((menu.title(), menu.windowOpacity(), complete))

        def inspect_blank():
            menu = APP.activePopupWidget()
            if isinstance(menu, MacVectorMenu):
                inspect(menu)
                blank_actions.append([a.text().split('\t')[0] for a in menu.actions() if not a.isSeparator()])
                menu.close()

        def click_layer_action():
            submenu = APP.activePopupWidget()
            if not isinstance(submenu, MacVectorMenu) or submenu.title() != '调整层级':
                return
            inspect(submenu)
            front = next(action for action in submenu.actions() if action.text() == '移到最前')
            QTest.mouseClick(submenu, Qt.LeftButton, pos=submenu.actionGeometry(front).center())

        def open_layers():
            menu = APP.activePopupWidget()
            if not isinstance(menu, MacVectorMenu):
                return
            inspect(menu)
            layers = next(action for action in menu.actions() if action.text() == '调整层级')
            menu.setActiveAction(layers)
            QTest.keyClick(menu, Qt.Key_Right)
            QTimer.singleShot(0, click_layer_action)

        def close_menus():
            for menu in reversed(opened):
                menu.close()

        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(close_menus)
        general = APP.isEffectEnabled(Qt.UI_General)
        APP.setEffectEnabled(Qt.UI_General, True)
        animate_menu = APP.isEffectEnabled(Qt.UI_AnimateMenu)
        APP.setEffectEnabled(Qt.UI_AnimateMenu, True)
        try:
            with patch.object(MacVectorMenu, '__init__', new=hide_from_desktop):
                # 某些绘制取消手势不会附带 QContextMenuEvent，下一次右键仍应正常打开。
                self.board.set_active_tool('arrow')
                QTest.mouseClick(viewport, Qt.RightButton, pos=point)
                self.assertEqual(self.board.active_tool, 'select')
                QTimer.singleShot(0, open_layers)
                timeout.start(1000)
                QTest.mouseClick(viewport, Qt.RightButton, pos=point)
                if not opened:
                    APP.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, point, global_point))
                self.isolated_copy_clipboard()
                view.centerOn(10000, 10000)
                blank = viewport.rect().center()
                self.assertIsNone(view.itemAt(blank))
                area = self.board.screen().availableGeometry()
                # 同一空白处反复打开，含屏幕右下角的翻转定位。不能等动画结束后才检查。
                for target in (area.center(), area.bottomRight() - QPoint(1, 1), area.center()):
                    opened.clear()
                    QTimer.singleShot(0, inspect_blank)
                    timeout.start(1000)
                    APP.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, blank, target))
            self.assertTrue(APP.isEffectEnabled(Qt.UI_AnimateMenu))
        finally:
            timeout.stop()
            APP.setEffectEnabled(Qt.UI_AnimateMenu, animate_menu)
            APP.setEffectEnabled(Qt.UI_General, general)

        self.assertEqual(frames, [('', 1.0, True), ('调整层级', 1.0, True)] + [('', 1.0, True)] * 3)
        self.assertEqual(blank_actions, [['在此添加图片…', '粘贴到这里', '截图加入', '全选', '适应全部']] * 3)
        self.assertGreater(image.zValue(), annotation.zValue())

    def test_blank_menu_recovers_from_collapsed_size_before_first_click(self):
        self.isolated_copy_clipboard()
        self.board.showMinimized()
        self.board.restore_from_taskbar()
        APP.processEvents()
        viewport = self.board.view.viewport()
        point = viewport.rect().center()
        area = self.board.screen().availableGeometry()
        target = area.bottomRight() - QPoint(12, 12)

        def show_collapsed(menu, position):
            menu.setAttribute(Qt.WA_DontShowOnScreen)
            # 模拟弹窗沿用了临时尺寸，扣掉四周阴影后只有一条白边。
            menu.resize(100, 36)
            menu.move(position)
            menu.show()
            try:
                self.assertTrue(area.contains(menu.geometry()))
                for action in menu.actions():
                    rect = menu.actionGeometry(action)
                    self.assertFalse(rect.isEmpty())
                    self.assertTrue(menu.rect().contains(rect))
                last = menu.actions()[-1]
                self.assertEqual(last.text(), '截图加入')
                QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(last).center())
            finally:
                menu.close()

        with patch('actions_bar.MacVectorMenu.exec_', new=show_collapsed), \
                patch.object(self.board, 'request_capture') as capture:
            self.board.show_group_menu(target, point=self.board.view.mapToScene(point))
        capture.assert_called_once_with(point=self.board.view.mapToScene(point))

    def _context_actions(self, point, reason=QContextMenuEvent.Mouse):
        viewport = self.board.view.viewport()
        event = QContextMenuEvent(reason, point, viewport.mapToGlobal(point))
        actions = {}
        def inspect(menu, _position):
            actions.update((a.text().split('\t')[0], a) for a in menu.actions() if not a.isSeparator())
        with patch('actions_bar.MacVectorMenu.exec_', new=inspect):
            APP.sendEvent(viewport, event)
        return actions

    def test_blank_menu_pastes_at_clicked_scene_point_and_fits_existing_content(self):
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('green'))
        view = self.board.view
        view.scale(1.5, 1.5)
        view.centerOn(-310, 180)
        point = view.viewport().rect().center() + QPoint(30, 15)
        target = view.mapToScene(point)
        actions = self._context_actions(point)
        self.assertIn('粘贴到这里', actions)
        self.assertTrue(all(action.isEnabled() for action in actions.values()))
        self.assertNotIn('删除选中项', actions)
        actions['粘贴到这里'].trigger()
        self.wait_imports()
        item, = self.board.image_items()
        self.assertEqual(item.pos(), target)
        self.assertEqual(view.mapFromScene(item.pos()), point)
        self.board.scene.clearSelection()
        view.centerOn(10000, 12000)
        actions = self._context_actions(point)
        actions['适应全部'].trigger()
        self.assertTrue(view.viewport().rect().contains(view.mapFromScene(item.sceneBoundingRect().center())))
        actions['全选'].trigger()
        self.assertEqual(self.board.selected_image_items(), [item])

    def test_blank_menu_adds_files_at_click_without_changing_toolbar_target(self):
        self.isolated_copy_clipboard()
        path = self.base/'图片.png'
        self.assertTrue(self.image().save(str(path)))
        view = self.board.view
        point = view.viewport().rect().center() + QPoint(40, 10)
        target = view.mapToScene(point)
        actions = self._context_actions(point)
        self.assertIn('在此添加图片…', actions)
        with patch('reference_board.QFileDialog.getOpenFileNames', return_value=([str(path)], '')):
            actions['在此添加图片…'].trigger()
            self.wait_imports()
            self.assertEqual(self.board.image_items()[0].pos(), target)
            self.assertEqual(view.mapFromScene(target), point)
            center = view.mapToScene(view.viewport().rect().center())
            self.board._toolbar_buttons[0].click()
            self.wait_imports()
        self.assertEqual(self.board.selected_image_items()[0].pos(), center)

    def _enable_board_capture(self):
        """走画布信号、延迟启动、遮罩框选和图片解码，只替换桌面取图和历史写入。"""
        from PyQt5.QtWidgets import QWidget
        self.isolated_copy_clipboard()
        controller = main.LumiPinController.__new__(main.LumiPinController)
        controller.reference_board = self.board
        controller.config = ConfigManager(str(self.base/'config'))
        self.addCleanup(controller.config.history_store.close)
        controller.dock = QWidget()
        self.addCleanup(controller.dock.deleteLater)
        controller.search = SimpleNamespace(hide_for_capture=Mock(), restore_after_capture=Mock())
        controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock(), get_region_at=lambda *a, **k: (QRect(), ''))
        controller.pin_windows = []
        controller.active_overlay = None
        controller._capture_transition_pending = False
        controller._queue_capture_history = Mock(return_value='')
        self.board.captureRequested.connect(controller.capture_to_reference)
        desktop = QImage(640, 400, QImage.Format_RGB32)
        desktop.fill(QColor('white'))

        def create(*args, **kwargs):
            overlay = CaptureOverlay(*args, **kwargs)
            overlay.setAttribute(Qt.WA_DontShowOnScreen)
            self.addCleanup(overlay.deleteLater)
            return overlay

        self.enterContext(patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)))
        self.enterContext(patch('main.grab_screen_rect', return_value=desktop))
        self.enterContext(patch('main.CaptureOverlay', side_effect=create))
        self.enterContext(patch('capture_overlay.set_window_virtual_geometry'))
        self.enterContext(patch('capture_overlay.prewarm_ocr_worker'))
        self.enterContext(patch('actions_bar.prewarm_ocr_worker'))
        return controller

    def _finish_board_capture(self, controller, *, cancel=False):
        deadline = time.monotonic() + 3
        while controller.active_overlay is None and time.monotonic() < deadline:
            QTest.qWait(10)
        overlay = controller.active_overlay
        self.assertIsNotNone(overlay)
        if cancel:
            QTest.keyClick(overlay, Qt.Key_Escape)
        else:
            QTest.mousePress(overlay, Qt.LeftButton, pos=QPoint(30, 40))
            QTest.mouseRelease(overlay, Qt.LeftButton, pos=QPoint(220, 140))
        while controller.active_overlay is not None and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertIsNone(controller.active_overlay)
        self.wait_imports()
        self.assertTrue(self.board.isVisible())

    def test_right_click_capture_uses_clicked_position_and_cancel_does_not_redirect_toolbar(self):
        controller = self._enable_board_capture()
        view = self.board.view
        view.scale(1.5, 1.5)
        view.centerOn(-310, 180)
        center = view.viewport().rect().center()
        click = center + QPoint(-125, 31)
        position = view.mapToScene(click)
        self._context_actions(click)['截图加入'].trigger()
        self._finish_board_capture(controller)
        item, = self.board.image_items()
        self.assertEqual(item.pos(), position)
        self.assertEqual(view.mapFromScene(item.pos()), click)
        self.board.undo()
        self.assertFalse(self.board.image_items())
        self._context_actions(click)['截图加入'].trigger()
        self._finish_board_capture(controller, cancel=True)
        self.assertFalse(self.board.image_items())
        target = view.mapToScene(center)
        self.board._toolbar_buttons[2].click()
        self._finish_board_capture(controller)
        item, = self.board.image_items()
        self.assertEqual(item.pos(), target)
        self.assertEqual(controller._queue_capture_history.call_count, 2)

    def test_capture_keeps_original_group_when_import_changes_selection(self):
        controller = self._enable_board_capture()
        board = self.board
        first = board.add_image(self.image(), point=QPointF())
        board.add_image(self.image('green'), point=QPointF(200, 0))
        board.select_all()
        self.assertTrue(board.group_selected('目标组'))
        group = first.group_id
        board._toolbar_buttons[2].click()
        board.add_image_async(self.image('blue'), name='后台图片', point=QPointF(800, 800))
        self.wait_imports()
        self.assertIsNone(board.selected_group_id())
        self._finish_board_capture(controller)
        self.assertEqual(len(board.groups()[group]), 3)
        self.assertFalse(next(i for i in board.image_items() if i.name == '后台图片').group_id)
        board.undo()
        self.assertEqual(len(board.groups()[group]), 2)

    def test_capture_from_replaced_board_does_not_enter_the_new_document(self):
        controller = self._enable_board_capture()
        self.board.request_capture()
        self.board._new_empty()
        self._finish_board_capture(controller)
        self.assertFalse(self.board.image_items())
        self.assertTrue(self.board.stack.isClean())
        self.assertIn('画布已切换', self.board.status.text())
        controller._queue_capture_history.assert_called_once()

    def test_capture_command_uses_the_group_selected_at_launch(self):
        board = self.board
        controller = self._enable_board_capture()
        first = board.add_image(self.image(), point=QPointF())
        board.add_image(self.image('blue'), point=QPointF(180, 0))
        board.select_all()
        board.group_selected('原组')
        controller.execute_command('capture-reference')
        board.scene.clearSelection()
        self._finish_board_capture(controller)
        self.assertEqual(len(board.groups()[first.group_id]), 3)

    def test_capture_during_session_restore_survives_both_completion_orders(self):
        board = self.board
        controller = self._enable_board_capture()
        board.add_image(self.image(), name='上次的图片', point=QPointF(8100, -6000))
        board.view.centerOn(8100, -6000)
        read = board._read_project
        for restore_first in (True, False):
            with self.subTest(restore_first=restore_first):
                board.done(0)
                self.wait_imports()
                release = threading.Event()
                def slow_read(*args):
                    if not release.wait(4):
                        raise TimeoutError('等候截图超时')
                    return read(*args)

                with patch.object(board, '_read_project', side_effect=slow_read):
                    try:
                        board.show()
                        self.assertEqual(board._project_load, 'restore')
                        board.request_capture()
                        if restore_first:
                            release.set()
                            self.wait_imports()
                        else:
                            controller._queue_capture_history.side_effect = lambda *_: release.set()
                        self._finish_board_capture(controller)
                    finally:
                        release.set()
                self.assertCountEqual([i.name for i in board.image_items()], ['截图', '上次的图片'])
                shot = next(i for i in board.image_items() if i.name == '截图')
                self.assertTrue(board.view.viewport().rect().contains(board.view.mapFromScene(shot.pos())))
                board.undo()
                self.assertEqual([i.name for i in board.image_items()], ['上次的图片'])

    def test_consecutive_captures_fill_free_space_without_changing_earlier_images(self):
        board = self.board
        controller = self._enable_board_capture()
        board.resize(760, 570)
        board.view.centerOn(6000, 1200)
        for _ in range(4):
            before = board.item_states()
            board.request_capture()
            self._finish_board_capture(controller)
            images = board.image_items()
            self.assertEqual(len(images), len(before)+1)
            viewport = board.view.mapToScene(board.view.viewport().rect()).boundingRect()
            self.assertTrue(all(viewport.contains(i.sceneBoundingRect()) for i in images))
            for n, image in enumerate(images):
                for other in images[n+1:]:
                    self.assertFalse(image.sceneBoundingRect().intersects(other.sceneBoundingRect()))
            if before:
                after = board.item_states()
                board.undo()
                self.assertEqual(board.item_states(), before)
                board.redo()
                self.assertEqual(board.item_states(), after)
                self.assertEqual(board.view.mapToScene(board.view.viewport().rect()).boundingRect(), viewport)
                self.assertTrue(all(state in after for state in before))

    def test_capture_auto_position_avoids_group_frame_and_annotation_but_respects_explicit_point(self):
        from reference_board import group_frame
        from reference_annotations import ReferenceAnnotationItem
        board = self.board
        board.add_image(self.image(), point=QPointF(-180, -80))
        board.add_image(self.image(), point=QPointF(0, -80))
        board.select_all()
        self.assertTrue(board.group_selected('标题也需要避开'))
        board.scene.clearSelection()
        group = group_frame(next(iter(board.groups().values())))
        mark = ReferenceAnnotationItem(dict(tool='highlight', color='#ff0000',
                                            start=[-160, 80], end=[140, 165], width=3, z=1))
        board.scene.addItem(mark)
        board.view.scale(.8, .8)
        board.view.centerOn(group.center())
        board.add_image_async(self.image('blue'), name='自动')
        self.wait_imports()
        auto, = board.selected_image_items()
        self.assertFalse(auto.sceneBoundingRect().intersects(group))
        self.assertFalse(auto.sceneBoundingRect().intersects(mark.sceneBoundingRect()))
        self.assertFalse(auto.group_id)
        board.add_image_async(self.image('green'), name='指定', point=auto.pos())
        self.wait_imports()
        explicit, = board.selected_image_items()
        self.assertEqual(explicit.pos(), auto.pos())

    def test_capture_auto_position_staggers_queued_shots_when_zoomed_in(self):
        board = self.board
        board.resize(760, 570)
        board.view.scale(4, 4)
        for n in range(10):
            board.add_image_async(self.image(), name=f'第{n}张')
        self.wait_imports()
        self.assertEqual(board.view.transform().m11(), 4)
        viewport = board.view.mapToScene(board.view.viewport().rect()).boundingRect()
        images = board.image_items()
        self.assertTrue(all(viewport.contains(i.sceneBoundingRect().center()) for i in images))
        self.assertEqual(len({(i.x(), i.y()) for i in images}), 10)

    def _assert_images_separated(self, count):
        items = self.board.image_items()
        self.assertEqual(len(items), count)
        visible = self.board.view.mapToScene(self.board.view.viewport().rect()).boundingRect()
        bounds = [item.sceneBoundingRect() for item in items]
        for index, rect in enumerate(bounds):
            self.assertTrue(visible.contains(rect), (visible, rect))
            self.assertFalse(any(rect.intersects(other) for other in bounds[index+1:]), bounds)

    def test_unpositioned_pastes_use_free_space_and_keep_earlier_edits(self):
        from reference_board import encode_image
        board = self.board
        board.resize(772, 580)
        clipboard = self.isolated_copy_clipboard()
        APP.setActiveWindow(board)
        board.view.setFocus()
        APP.processEvents()
        for index, color in enumerate(('red', 'blue', 'green', 'yellow')):
            mime = QMimeData()
            if index % 2:
                mime.setData('image/png', encode_image(self.image(color)))
            else:
                mime.setImageData(self.image(color))
            clipboard.setMimeData(mime)
            QTest.keyClick(board.view, Qt.Key_V, Qt.ControlModifier)
            if index == 0:
                self.wait_imports()
                first = board.item_states()[0]
                original_view = board.document()['view']
        clipboard.setMimeData(QMimeData())
        self.wait_imports()
        self._assert_images_separated(4)
        self.assertEqual(board.document()['view'], original_view)
        self.assertEqual(board.item_states()[0], first)
        self.assertEqual([QImage.fromData(board.assets[s['asset']]).pixelColor(0, 0)
                          for s in board.item_states()], list(map(QColor, ('red', 'blue', 'green', 'yellow'))))
        final = board.item_states()
        board.undo()
        self.assertEqual(board.item_states(), final[:-1])
        board.redo()
        self.assertEqual(board.item_states(), final)

    def test_repeated_paste_during_render_avoids_source_and_group(self):
        from reference_board import group_frame
        board = self.board
        self.isolated_copy_clipboard()
        board.add_image(self.image(), point=QPointF(-140, 0))
        board.add_image(self.image(), point=QPointF(60, 0))
        board.select_all()
        board.group_selected('保持原位')
        members = next(iter(board.groups().values()))
        frame = group_frame(members)
        source = board.add_image(self.image('blue'), point=frame.bottomLeft()+QPointF(40, 30))
        board.view.scale(.6, .6)
        board.view.centerOn(frame.center())
        original = board.item_states()
        with self.pending_copy():
            board.paste()
            board.paste()
        self._assert_images_separated(5)
        self.assertEqual(board.item_states()[:3], original)
        for item in board.image_items()[:2]:
            self.assertFalse(item.group_id)
            self.assertFalse(frame.intersects(item.sceneBoundingRect()))
            self.assertEqual(QImage.fromData(board.assets[source.asset]), QImage.fromData(board.assets[item.asset]))

    def test_pasting_file_list_uses_viewport_even_for_later_files(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.resize(772, 580)
        board.view.scale(.7, .7)
        urls = []
        for i in range(13):
            path = self.base / f'图 {i}.png'
            self.assertTrue(self.image().save(str(path)))
            urls.append(QUrl.fromLocalFile(str(path)))
        clipboard.mime.setUrls(urls)
        board.paste()
        self.wait_imports()
        self._assert_images_separated(13)
        self.assertEqual([s['name'] for s in board.item_states()], [u.fileName() for u in urls])
        self.assertEqual(board.view.transform().m11(), .7)

    def test_decode_does_not_recenter_after_pan_and_queued_pastes_stay_in_original_view(self):
        from reference_board import encode_image
        board = self.board
        board.resize(772, 580)
        board._finish_entrance_motion()
        view = board.view
        view.centerOn(-1200, 400)
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('blue'))
        original = view.mapToScene(view.viewport().rect()).boundingRect()
        anchor = view.mapToScene(view.viewport().rect().center())
        entered, release = threading.Event(), threading.Event()

        def slow_encode(image):
            entered.set()
            if not release.wait(4):
                raise TimeoutError('等待测试平移超时')
            return encode_image(image)

        with patch('reference_board.encode_image', side_effect=slow_encode):
            try:
                for _ in range(3):
                    board.paste()
                self.assertTrue(entered.wait(1))
                view.scale(1.5, 1.5)
                view.centerOn(2000, 3000)
                moved = board.document()['view']
            finally:
                release.set()
            self.wait_imports()
        self.assertEqual(board.document()['view'], moved)
        self.assertEqual(board.image_items()[-1].pos(), anchor)
        bounds = [item.sceneBoundingRect() for item in board.image_items()]
        self.assertEqual(len(bounds), 3)
        self.assertTrue(all(original.contains(r) for r in bounds))
        self.assertFalse(any(a.intersects(b) for n, a in enumerate(bounds) for b in bounds[n+1:]))
        board.undo()
        board.redo()
        self.assertEqual(board.document()['view'], moved)

    def test_large_pastes_stagger_without_changing_pixels_or_zoom(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.resize(772, 580)
        board.view.scale(2.5, 2.5)
        image = QImage(1400, 800, QImage.Format_ARGB32)
        image.fill(QColor(40, 60, 90, 80))
        clipboard.mime.setImageData(image)
        for _ in range(5):
            board.paste()
        self.wait_imports()
        self.assertEqual(len({(i.x(), i.y()) for i in board.image_items()}), 5)
        self.assertEqual(board.view.transform().m11(), 2.5)
        self.assertEqual(len(board.assets), 1)
        self.assertEqual(QImage.fromData(next(iter(board.assets.values()))), image)
        visible = board.view.mapToScene(board.view.viewport().rect()).boundingRect()
        self.assertTrue(all(visible.contains(i.sceneBoundingRect().center()) for i in board.image_items()))

    def test_paste_prefers_visible_space_over_floating_toolbar(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.resize(770, 510)
        board.view.resetTransform()
        board.add_image(self.image(), point=QPointF(-2000, 0))
        board.view.centerOn(0, 0)
        APP.processEvents()
        bar = board.annotation_bar
        viewport = board.view.viewport()
        bar_rect = QRect(viewport.mapFromGlobal(bar.mapToGlobal(QPoint())), bar.size())
        image = QImage(164, 142, QImage.Format_ARGB32)
        image.fill(Qt.red)
        clipboard.mime.setImageData(image)
        board.paste()
        self.wait_imports()
        added, = board.selected_image_items()
        rect = board.view.mapFromScene(added.sceneBoundingRect()).boundingRect()
        self.assertTrue(viewport.rect().contains(rect))
        self.assertFalse(bar_rect.intersects(rect), (bar_rect, rect))

    def test_select_all_refreshes_once_for_images_and_marks(self):
        from reference_annotations import ReferenceAnnotationItem
        self.board.add_image(self.image())
        self.board.add_image(self.image('green'))
        self.board.scene.addItem(ReferenceAnnotationItem(dict(
            tool='highlight', color='#ff0000', start=[15, 15], end=[100, 80], width=3, z=1,
        )))
        self.board.scene.clearSelection()
        with patch.object(self.board, 'update_status', wraps=self.board.update_status) as refresh:
            self.board.select_all()
        self.assertEqual(len(self.board.scene.selectedItems()), 3)
        self.assertEqual(refresh.call_count, 1)

    def test_group_menu_folds_only_on_short_screens_and_keeps_group_actions(self):
        self.isolated_copy_clipboard().mime.setImageData(self.image('green'))
        first = self.board.add_image(self.image(), point=QPointF())
        self.board.add_image(self.image('blue'), point=QPointF(200, 0))
        self.board.select_all()
        self.assertTrue(self.board.group_selected('同组'))
        point = self.board.view.mapFromScene(first.sceneBoundingRect().center())
        screen = Mock()
        with patch.object(QApplication, 'screenAt', return_value=screen):
            screen.availableGeometry.return_value = QRect(0, 0, 1280, 800)
            normal = self._context_actions(point)
            self.assertIn('重命名分组…', normal)
            self.assertNotIn('分组操作', normal)
            screen.availableGeometry.return_value = QRect(0, 0, 320, 240)
            compact = self._context_actions(point)
        self.assertIn('分组操作', compact)
        self.assertIn('删除选中项', compact)
        self.assertLessEqual(compact['删除选中项'].parent().sizeHint().height(), 240)
        submenu = compact['分组操作'].menu()
        self.assertLessEqual(submenu.sizeHint().height(), 240)
        self.assertTrue(any(a.text().startswith('粘贴到此组') for a in submenu.actions()))
        self.assertIn('截图加入此组', [a.text() for a in submenu.actions()])
        self.assertTrue(all(a.isEnabled() for a in submenu.actions()))
        next(a for a in submenu.actions() if a.text().startswith('解散组')).trigger()
        self.assertFalse(self.board.groups())
        self.board.stack.undo()
        self.assertEqual(len(self.board.groups()), 1)

    def test_rejected_text_blocks_right_click_without_losing_selection_or_error(self):
        self.isolated_copy_clipboard()
        board = self.board
        item = board.add_image(self.image())
        board.begin_new_text_annotation(QPoint(30, 30), QPointF())
        board.text_editor.editor.setPlainText('字' * 4001)
        blank = QPoint(12, 12)
        viewport = board.view.viewport()
        self.assertIsNone(board.view.itemAt(blank))
        with patch('actions_bar.MacVectorMenu.exec_') as menu:
            QTest.mouseClick(viewport, Qt.RightButton, pos=blank)
            APP.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, blank, viewport.mapToGlobal(blank)))
            menu.assert_not_called()
        self.assertTrue(board.text_editor.isVisible())
        self.assertEqual(board.selected_image_items(), [item])
        self.assertIn('4000', board.status.text())
        board.text_editor.editor.setPlainText('修正后')
        with patch('actions_bar.MacVectorMenu.exec_'):
            QTest.mouseClick(viewport, Qt.RightButton, pos=blank)
        self.assertFalse(board.text_editor.isVisible())
        self.assertEqual([a.text for a in board.annotation_items()], ['修正后'])
        self.assertIn('粘贴到这里', self._context_actions(blank))

    def test_layer_menu_only_enables_moves_that_can_change_selection_order(self):
        board = self.board
        images = [board.add_image(self.image(), point=QPointF(i*200, 0)) for i in range(3)]
        for indices, up, down in (((0,), True, False), ((2,), False, True), ((0, 2), True, True),
                                  ((1, 2), False, True), ((0, 1, 2), False, False)):
            with self.subTest(indices=indices):
                board.scene.clearSelection()
                board.view.select_items([images[i] for i in indices])
                point = board.view.mapFromScene(images[indices[0]].sceneBoundingRect().center())
                action = self._context_actions(point)['调整层级']
                self.assertEqual(action.isEnabled(), up or down)
                self.assertEqual([a.isEnabled() for a in action.menu().actions()], [up, down, up, down])
                self.assertCountEqual(board.selected_image_items(), [images[i] for i in indices])

    def test_group_context_menu_add_and_paste_target_only_the_chosen_group(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        first = board.add_image(self.image(), point=QPointF(0, 0))
        board.add_image(self.image('blue'), point=QPointF(200, 0))
        board.select_all()
        self.assertTrue(board.group_selected('目标组'))
        target = first.group_id
        point = board.view.mapFromScene(first.sceneBoundingRect().center())

        def group_actions():
            actions = self._context_actions(point)
            if '分组操作' in actions:
                return {a.text().split('\t')[0]: a for a in actions['分组操作'].menu().actions()}
            return actions

        self.assertFalse(group_actions()['粘贴到此组'].isEnabled())
        clipboard.mime.setImageData(self.image('green'))
        actions = group_actions()
        actions['粘贴到此组'].trigger()
        board.scene.clearSelection()
        self.wait_imports()
        self.assertEqual(len(board.groups()[target]), 3)
        board.undo()
        self.assertEqual(len(board.groups()[target]), 2)
        path = self.base / '添加到组.png'
        self.assertTrue(self.image('cyan').save(str(path)))
        actions = group_actions()
        with patch('reference_board.QFileDialog.getOpenFileNames', return_value=([str(path)], '')):
            actions['添加图片到组…'].trigger()
        self.wait_imports()
        self.assertIn(path.name, [i.name for i in board.groups()[target]])
        actions = group_actions()
        board.scene.clearSelection()
        actions['粘贴到此组'].trigger()
        self.assertFalse(board.import_jobs.busy)
        self.assertIn('选中内容已变化', board.status.text())

    def test_group_capture_appends_without_moving_existing_images(self):
        controller = self._enable_board_capture()
        board = self.board
        first = board.add_image(self.image(), name='已有 A', point=QPointF())
        board.add_image(self.image('blue'), name='已有 B', point=QPointF(210, 0))
        board.select_all()
        self.assertTrue(board.group_selected('分组'))
        positions = {item.name: item.pos() for item in board.image_items()}
        click = board.view.mapFromScene(first.sceneBoundingRect().center())
        actions = self._context_actions(click)
        if '分组操作' in actions:
            actions = {a.text(): a for a in actions['分组操作'].menu().actions()}
        self.assertIn('截图加入此组', actions)
        actions['截图加入此组'].trigger()
        self._finish_board_capture(controller)
        items = board.groups()[first.group_id]
        self.assertEqual(len(items), 3)
        shot = next(item for item in items if item.name == '截图')
        for old in items:
            if old is not shot:
                self.assertEqual(old.pos(), positions[old.name])
                self.assertFalse(shot.sceneBoundingRect().intersects(old.sceneBoundingRect()))

    def test_group_rapid_pastes_and_batch_files_append_without_rearranging_existing_members(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        first = board.add_image(self.image(), point=QPointF())
        board.add_image(self.image('blue'), point=QPointF(200, 0))
        board.select_all()
        self.assertTrue(board.group_selected('参考图'))
        group = first.group_id
        original = board.board_snapshot()
        for color in ('yellow', 'green', 'cyan'):
            mime = QMimeData()
            mime.setImageData(self.image(color))
            clipboard.setMimeData(mime)
            board.paste()
        paths = [self.base / f'{i}.png' for i in range(2)]
        for path in paths:
            self.assertTrue(self.image('black').save(str(path)))
        board.add_files(paths)
        board.scene.clearSelection()
        self.wait_imports()
        members = sorted(board.groups()[group], key=lambda i: i.zValue())
        self.assertEqual(len(members), 7)
        self.assertEqual([i.name for i in members[-2:]], [p.name for p in paths])
        self.assertEqual([i.state() for i in members[:2]], sorted(original['items'], key=lambda i: i['z']))
        rects = [i.sceneBoundingRect() for i in members]
        self.assertFalse(any(a.intersects(b) for n, a in enumerate(rects) for b in rects[n+1:]), rects)
        self.assertEqual(rects[2].top(), rects[3].top())
        self.assertGreater(rects[3].left(), rects[2].right())
        self.assertGreater(rects[4].top(), rects[3].bottom())
        for _ in range(5):
            board.undo()
        self.assertEqual(board.board_snapshot(), original)

    def test_group_file_picker_does_not_add_to_another_group_when_selection_changes(self):
        board = self.board
        board.add_image(self.image(), point=QPointF())
        board.add_image(self.image('blue'), point=QPointF(200, 0))
        board.select_all()
        self.assertTrue(board.group_selected('目标组'))

        def change_selection(*args):
            board.scene.clearSelection()
            return ['other.png'], ''

        with patch('reference_board.QFileDialog.getOpenFileNames', side_effect=change_selection), \
                patch.object(board, 'add_files') as add:
            board.choose_images()
        add.assert_not_called()
        self.assertIn('目标分组已变化', board.status.text())

    def test_keyboard_context_menu_keeps_selection_even_when_pointer_is_over_another_image(self):
        first = self.board.add_image(self.image(), point=QPointF(-185, 0))
        second = self.board.add_image(self.image('blue'), point=QPointF(10, 0))
        self.board.scene.clearSelection()
        first.setSelected(True)
        view = self.board.view
        view.centerOn(0, 50)
        point = view.mapFromScene(second.sceneBoundingRect().center())
        actions = self._context_actions(point, QContextMenuEvent.Keyboard)
        self.assertEqual(self.board.selected_image_items(), [first])
        self.assertIn('调整层级', actions)
        self.assertNotIn('打组…', actions)
        self.assertFalse(any('分组' in title or '解散组' in title for title in actions))
        self._context_actions(point)
        self.assertEqual(self.board.selected_image_items(), [second])

    def _press_in_board_menu(self, point, key, modifiers=Qt.NoModifier, *, layers=False, before_key=None,
                             show=None):
        """让 QMenu 真正接管按键，并记录关菜单前的状态。"""
        from actions_bar import MacVectorMenu

        opened, visible, errors = [], [], []
        init = MacVectorMenu.__init__
        def hidden(menu, *args, **kwargs):
            init(menu, *args, **kwargs)
            menu.setAttribute(Qt.WA_DontShowOnScreen)
            opened.append(menu)
        def close_all():
            for menu in reversed(opened):
                menu.close()
        def press():
            try:
                root = APP.activePopupWidget()
                self.assertIsInstance(root, MacVectorMenu)
                if layers:
                    root.setActiveAction(next(a for a in root.actions() if a.menu()))
                    QTest.keyClick(root, Qt.Key_Right)
                    self.assertEqual(APP.activePopupWidget().title(), '调整层级')
                if before_key:
                    before_key()
                QTest.keyClick(APP.activePopupWidget(), key, modifiers)
                visible.extend(menu.title() for menu in opened if menu.isVisible())
            except Exception as error:
                errors.append(error)
            finally:
                close_all()

        APP.setActiveWindow(self.board)
        self.board.view.setFocus()
        viewport = self.board.view.viewport()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(press)
        with patch.object(MacVectorMenu, '__init__', new=hidden):
            timer.start(0)
            if show:
                show()
            else:
                APP.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, point, viewport.mapToGlobal(point)))
        timer.stop()
        if errors:
            raise errors[0]
        self.assertTrue(opened)
        return visible

    def test_menu_shortcuts_reorder_once_from_parent_and_submenu(self):
        board = self.board
        first, second, third = [board.add_image(self.image(), point=QPointF(x, 0)) for x in (-180, 0, 180)]
        board.view.centerOn(0, 50)
        point = board.view.mapFromScene(first.sceneBoundingRect().center())
        index = board.stack.index()
        for up, modifiers in ((Qt.Key_Plus, Qt.NoModifier), (Qt.Key_Equal, Qt.ShiftModifier),
                              (Qt.Key_Plus, Qt.ShiftModifier), (Qt.Key_Plus, Qt.KeypadModifier)):
            self.assertEqual(self._press_in_board_menu(point, up, modifiers), [])
            self.assertEqual(board._ordered_layers(), [second, first, third])
            self.assertEqual(board.stack.index(), index + 1)
            self.assertEqual(self._press_in_board_menu(point, Qt.Key_Minus, Qt.KeypadModifier, layers=True), [])
            self.assertEqual(board._ordered_layers(), [first, second, third])
            index += 2
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_Minus), [''])
        self.assertEqual(board.stack.index(), index)

    def test_menu_shortcuts_follow_click_target_and_reject_stale_delete(self):
        board = self.board
        first = board.add_image(self.image('red'), point=QPointF(-140, 0))
        second = board.add_image(self.image('blue'), point=QPointF(60, 0))
        board.view.centerOn(0, 50)
        point = board.view.mapFromScene(first.sceneBoundingRect().center())
        clipboard = self.isolated_copy_clipboard()
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_C, Qt.ControlModifier, layers=True), [])
        self.wait_copy()
        self.assertEqual(QImage.fromData(bytes(clipboard.mime.data('image/png'))).pixelColor(10, 10), QColor('red'))
        def change_selection():
            board.scene.clearSelection()
            second.setSelected(True)
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_Delete, before_key=change_selection), [])
        self.assertCountEqual(board.image_items(), [first, second])
        self.assertIn('选中内容已变化', board.status.text())
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_Delete), [])
        self.assertEqual(board.image_items(), [second])
        board.stack.undo()
        self.assertEqual(len(board.image_items()), 2)

    def test_menu_paste_shortcut_uses_right_click_point_and_honors_disabled(self):
        clipboard = self.isolated_copy_clipboard()
        view = self.board.view
        point = view.viewport().rect().center() + QPoint(25, -15)
        target = view.mapToScene(point)
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_V, Qt.ControlModifier), [''])
        self.assertFalse(self.board.image_items())
        clipboard.mime.setImageData(self.image('blue'))
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_V, Qt.ControlModifier), [])
        self.wait_imports()
        item, = self.board.image_items()
        self.assertEqual(item.pos(), target)

    def test_menu_escape_only_closes_current_level(self):
        board = self.board
        first = board.add_image(self.image(), point=QPointF(-140, 0))
        board.add_image(self.image(), point=QPointF(60, 0))
        board.view.centerOn(0, 50)
        point = board.view.mapFromScene(first.sceneBoundingRect().center())
        index = board.stack.index()
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_Escape, layers=True), [''])
        self.assertEqual(self._press_in_board_menu(point, Qt.Key_Escape), [])
        self.assertEqual(board.selected_image_items(), [first])
        self.assertEqual(board.stack.index(), index)

    def test_shortcuts_in_compact_tool_menu_use_current_history_and_folded_tools(self):
        board = self.board
        board.add_image(self.image())
        bar = board.annotation_bar
        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 400, 300))
        def show_tools():
            # 仅让工具项折叠，弹出时仍使用真实的屏幕工作区。
            screen.geometry = lambda: QRect(0, 0, 400, 300)
            with patch.object(QApplication, 'screenAt', return_value=screen):
                bar.show_tools_menu()
        def press(key, modifiers=Qt.NoModifier):
            self.assertEqual(self._press_in_board_menu(None, key, modifiers, show=show_tools), [])
        press(Qt.Key_1)
        self.assertEqual(board.active_tool, 'rect')
        press(Qt.Key_V)
        self.assertEqual(board.active_tool, 'select')
        for mods, key in ((Qt.ControlModifier, Qt.Key_Y), (Qt.ControlModifier | Qt.ShiftModifier, Qt.Key_Z)):
            press(Qt.Key_Z, Qt.ControlModifier)
            self.assertFalse(board.image_items())
            press(key, mods)
            self.assertEqual(len(board.image_items()), 1)

    def test_pending_import_cannot_redirect_delete_from_open_menu(self):
        first = self.board.add_image(self.image(), name='原图')
        self.board.add_image_async(self.image('blue'), name='后台导入')
        def click_delete(menu, _position):
            self.wait_imports()
            next(a for a in menu.actions() if a.text().startswith('删除选中项')).trigger()
        with patch('actions_bar.MacVectorMenu.exec_', new=click_delete):
            self.board.show_group_menu(self.board.pos())
        self.assertCountEqual([i.name for i in self.board.image_items()], ['原图', '后台导入'])
        self.assertIn('选中', self.board.status.text())
        point = self.board.view.mapFromScene(first.sceneBoundingRect().center())
        self.board.scene.clearSelection()
        first.setSelected(True)
        self._context_actions(point, QContextMenuEvent.Keyboard)['删除选中项'].trigger()
        self.assertEqual([i.name for i in self.board.image_items()], ['后台导入'])

    def test_replacing_board_cancels_paste_from_old_blank_menu(self):
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('green'))
        def replace_before_paste(menu, _position):
            self.board._new_empty()
            next(a for a in menu.actions() if a.text().split('\t')[0] == '粘贴到这里').trigger()
        with patch('actions_bar.MacVectorMenu.exec_', new=replace_before_paste):
            self.board.show_group_menu(self.board.pos(), point=QPointF(150, 100))
        self.wait_imports()
        self.assertFalse(self.board.image_items())
        self.assertTrue(self.board.stack.isClean())

    def test_rename_does_not_apply_to_a_different_group_after_import(self):
        a = self.board.add_image(self.image(), point=QPointF())
        self.board.add_image(self.image(), point=QPointF(200, 0))
        self.board.select_all()
        self.assertTrue(self.board.group_selected('原分组'))
        b = self.board.add_image(self.image(), point=QPointF(1000, 0))
        self.board.add_image(self.image(), point=QPointF(1200, 0))
        b.setSelected(True)
        self.assertTrue(self.board.group_selected('其他分组'))
        self.board.scene.clearSelection()
        a.setSelected(True)
        def change_selection(*args, **kwargs):
            self.board.add_image(self.image(), point=b.sceneBoundingRect().center())
            return '新名字', True
        with patch('reference_board.QInputDialog.getText', side_effect=change_selection):
            self.board.rename_group()
        self.assertEqual(b.group_name, '其他分组')

    def test_replaced_board_discards_pending_arrow_edit_and_file_picker(self):
        from reference_annotations import ReferenceAnnotationItem
        arrow = ReferenceAnnotationItem(dict(tool='arrow', color='#ff0000', start=[0, 0], end=[160, 40], width=3, z=1))
        self.board.scene.addItem(arrow)
        def replace_during_edit(*args, **kwargs):
            self.board._new_empty()
            return '箭头', True
        with patch('reference_board.QInputDialog.getText', side_effect=replace_during_edit):
            self.board.edit_arrow_label(arrow)
        def replace_during_picker(*args, **kwargs):
            self.board._new_empty()
            return ['旧画布图片.png'], ''
        with patch('reference_board.QFileDialog.getOpenFileNames', side_effect=replace_during_picker), \
                patch.object(self.board, 'add_files') as add_files:
            self.board.choose_images()
        add_files.assert_not_called()
        self.assertTrue(self.board.stack.isClean())

    def test_annotation_layer_menu_and_keys_change_overlap_between_images_and_marks(self):
        from reference_annotations import ReferenceAnnotationItem
        image = self.board.add_image(self.image('black'), point=QPointF())
        arrow = ReferenceAnnotationItem(dict(tool='arrow', color='#0000ff', start=[20,45], end=[120,45], width=7, z=1))
        highlight = ReferenceAnnotationItem(dict(tool='highlight', color='#ff0000', start=[10,15], end=[145,80], width=3, z=2))
        self.board.scene.addItem(arrow)
        self.board.scene.addItem(highlight)
        self.board.scene.clearSelection()
        arrow.setSelected(True)
        APP.setActiveWindow(self.board)
        APP.processEvents()
        self.assertGreater(highlight.zValue(), arrow.zValue())

        def move_to_front(menu, _):
            layers = next(action.menu() for action in menu.actions() if action.text() == '调整层级')
            next(action for action in layers.actions() if action.text() == '移到最前').trigger()
        with patch('actions_bar.MacVectorMenu.exec_', new=move_to_front):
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
            self.assertIn('导出图片', self.board.restart_block_reason())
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

    def test_output_conflict_during_encoding_preserves_external_file_and_allows_retry(self):
        import reference_export
        import reference_document
        self.board.add_image(self.image('red'))
        for suffix, module, method, save in (
            ('.png', reference_export, 'render_image', self.board.export_all),
            ('.lumiref', reference_document, 'validate', self.board.save_as),
        ):
            for existing in (False, True):
                with self.subTest(suffix=suffix, existing=existing):
                    path = self.base / (('已有' if existing else '新增') + suffix)
                    if existing:
                        path.write_bytes(b'initial')
                    real = getattr(module, method)

                    def write_elsewhere(*args, **kwargs):
                        result = real(*args, **kwargs)
                        path.write_bytes(b'external version')
                        return result

                    with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(path), '')), \
                            patch.object(module, method, side_effect=write_elsewhere):
                        save()
                        self.wait_imports()
                        self.wait_copy()
                    self.assertEqual(path.read_bytes(), b'external version')
                    self.assertIn('未覆盖', self.board.status.text())
                    self.assertFalse(self.board.stack.isClean())
                    self.assertIsNone(self.board.file_path)
                    self.assertFalse(list(self.base.glob('*.tmp')))
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(path), '')):
            self.board.save_as()
            self.wait_imports()
        self.assertTrue(self.board.stack.isClean())
        self.assertEqual(len(load_document(path)[0]['items']), 1)

    def test_changes_while_confirming_extension_are_not_authorized_for_overwrite(self):
        self.board.add_image(self.image('blue'))
        for suffix, save in (('.png', self.board.export_all), ('.lumiref', self.board.save_as)):
            target = self.base/('成品' + suffix)
            target.write_bytes(b'original')

            def confirm(*args):
                target.write_bytes(b'changed during confirmation')
                return QMessageBox.Yes

            with self.subTest(suffix=suffix), \
                    patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(self.base/'成品'), '')), \
                    patch.object(QMessageBox, 'question', side_effect=confirm):
                save()
                self.wait_imports()
                self.wait_copy()
                self.assertEqual(target.read_bytes(), b'changed during confirmation')
                self.assertIn('未覆盖', self.board.status.text())

    def test_new_output_is_exclusive_even_at_final_rename(self):
        board = self.board
        board.add_image(self.image('blue'))
        publish = 'rename' if os.name == 'nt' else 'link'
        original = getattr(os, publish)

        def race(temporary, destination, *args, **kwargs):
            if Path(destination) == path:
                path.write_bytes(b'last instant')
            return original(temporary, destination, *args, **kwargs)

        for suffix in ('.png', '.lumiref'):
            path = self.base / ('同时创建' + suffix)
            with self.subTest(suffix=suffix), patch.object(os, publish, race):
                if suffix == '.png':
                    self.assertTrue(board.export_to(path))
                    self.wait_copy()
                else:
                    board.save_async(path)
                    self.wait_imports()
                self.assertEqual(path.read_bytes(), b'last instant')
                self.assertIn('未覆盖', board.status.text())
                self.assertFalse(list(self.base.glob('*.tmp')))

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

    def test_export_selected_keeps_original_pixels_during_picker_import(self):
        first = self.board.add_image(self.image('red'), name='原选区', point=QPointF())
        path = self.base/'选中.png'
        def choose(*args, **kwargs):
            self.board.add_image_async(self.image('blue'), name='后台导入', point=QPointF(200, 0))
            self.wait_imports()
            self.assertFalse(first.isSelected())
            return str(path), ''
        with patch('reference_board.QFileDialog.getSaveFileName', side_effect=choose):
            self.board.export_selected()
        self.wait_export()
        self.assertEqual(QImage(str(path)).pixelColor(10, 10), QColor('red'))
        self.assertEqual([item.name for item in self.board.selected_image_items()], ['后台导入'])

    def test_export_validates_text_before_picker_and_includes_text_only_board(self):
        self.board.begin_new_text_annotation(QPoint(20, 30), QPointF(20, 30))
        self.board.text_editor.editor.setPlainText('字' * 4001)
        path = self.base/'文字.png'
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(path), '')) as picker:
            self.board.export_all()
            picker.assert_not_called()
            self.assertTrue(self.board.text_editor.isVisible())
            self.assertIn('4000', self.board.status.text())
            self.board.text_editor.editor.setPlainText('确认文字后导出')
            self.board.export_all()
            picker.assert_called_once()
        self.wait_export()
        self.assertFalse(QImage(str(path)).isNull())

    def test_export_all_freezes_group_and_annotation_before_filename_picker(self):
        self.board.add_image(self.image('red'), point=QPointF())
        self.board.add_image(self.image('blue'), point=QPointF(220, 0))
        self.board.select_all()
        self.board.group_selected('导出时的组名')
        self.board.begin_new_text_annotation(QPoint(20, 30), QPointF(20, 30))
        self.board.text_editor.editor.setPlainText('随图标注')
        self.board.text_editor.commit()
        expected = self.base/'原画面.png'
        self.assertTrue(self.board.export_to(expected))
        self.wait_export()
        actual = self.base/'导出结果.png'
        def choose(*args, **kwargs):
            self.board.rename_selected_group('导出后的改名')
            self.board.annotation_items()[0].text = '已变更'
            self.board.add_image(self.image('green'), point=QPointF(1200, 0))
            return str(actual.with_suffix('')), ''
        with patch('reference_board.QFileDialog.getSaveFileName', side_effect=choose):
            self.board.export_all()
        self.wait_export()
        self.assertEqual(QImage(str(actual)), QImage(str(expected)))
        self.assertEqual(len(self.board.image_items()), 3)

    def test_replacing_board_during_export_dialog_preserves_existing_file(self):
        self.board.add_image(self.image('red'))
        target = self.base/'已存在.png'
        target.write_bytes(b'original')
        def choose(*args, **kwargs):
            self.board._new_empty()
            self.board.add_image(self.image('blue'))
            return str(target), ''
        with patch('reference_board.QFileDialog.getSaveFileName', side_effect=choose):
            self.board.export_all()
        self.wait_copy()
        self.assertEqual(target.read_bytes(), b'original')
        self.assertIn('画布已切换', self.board.status.text())

    def test_auto_suffix_confirmation_protects_png_and_project(self):
        self.board.add_image(self.image())
        for suffix, save in (('.png', self.board.export_all), ('.lumiref', self.board.save_as)):
            stem = self.base/'成品.v2'
            target = self.base/('成品.v2' + suffix)
            target.write_bytes(b'original')
            with self.subTest(suffix=suffix), \
                    patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(stem), '')), \
                    patch.object(QMessageBox, 'question', return_value=QMessageBox.No) as confirm:
                save()
                self.wait_imports()
                self.wait_copy()
                self.assertEqual(target.read_bytes(), b'original')
                confirm.assert_called_once()
                self.assertIn(target.name, confirm.call_args.args[2])
                self.assertIsNone(self.board.file_path)

    def test_confirmed_suffix_overwrite_rechecks_board_after_question(self):
        self.board.add_image(self.image('red'))
        path = self.base/'成品.png'
        path.write_bytes(b'original')
        def replace(*args):
            self.board._new_empty()
            self.board.add_image(self.image('blue'))
            return QMessageBox.Yes
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(path.with_suffix('')), '')), \
                patch.object(QMessageBox, 'question', side_effect=replace):
            self.board.export_all()
        self.wait_copy()
        self.assertEqual(path.read_bytes(), b'original')
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(path.with_suffix('')), '')), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            self.board.export_all()
        self.wait_export()
        self.assertEqual(QImage(str(path)).pixelColor(0, 0), QColor('blue'))

    def test_export_shortcuts_in_full_and_compact_menus_render_intended_scope(self):
        board = self.board
        board.add_image(self.image('red'), point=QPointF(0, 0))
        board.add_image(self.image('blue'), point=QPointF(200, 0))
        for show in (board.show_export_menu, board.show_board_actions):
            for selected in (True, False):
                path = self.base / f'{show.__name__}-{selected}.png'
                modifiers = Qt.ControlModifier | Qt.ShiftModifier if selected else Qt.ControlModifier
                with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(path), '')) as dialog:
                    self.assertEqual(self._press_in_board_menu(None, Qt.Key_E, modifiers, show=show), [])
                    dialog.assert_called_once()
                self.wait_export()
                output = QImage(str(path))
                self.assertEqual(output.width(), 160 if selected else 360)
                self.assertEqual(output.pixelColor(10, 10), QColor('blue' if selected else 'red'))

    def test_stale_export_menu_cannot_copy_or_export_later_selection(self):
        clipboard = self.isolated_copy_clipboard()
        self.board.add_image(self.image('red'))
        for compact in (False, True):
            def choose(menu, _point):
                if compact:
                    menu = next(a.menu() for a in menu.actions() if a.text() == '导出图片')
                self.board.add_image(self.image('blue'), point=QPointF(200, 0))
                next(a for a in menu.actions() if a.text().startswith('复制选中内容')).trigger()
                next(a for a in menu.actions() if a.text().startswith('导出选中')).trigger()
            with self.subTest(compact=compact), \
                    patch('actions_bar.MacVectorMenu.exec_', new=choose), \
                    patch('reference_board.QFileDialog.getSaveFileName', return_value=('', '')) as picker:
                (self.board.show_board_actions if compact else self.board.show_export_menu)()
                self.wait_copy()
                self.assertEqual(clipboard.mime.text(), '原剪贴板')
                picker.assert_not_called()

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

    @contextmanager
    def pending_copy(self, *, error=False):
        from reference_export import render_clipboard_image
        release = threading.Event()
        started = threading.Event()

        def delayed(*args, **kwargs):
            first = not started.is_set()
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待粘贴请求超时')
            if error and first:
                raise ValueError('合成测试失败')
            return render_clipboard_image(*args, **kwargs)

        with patch('reference_board.render_clipboard_image', side_effect=delayed) as render:
            try:
                self.assertTrue(self.board.copy_selected())
                yield render
            finally:
                release.set()
                self.wait_copy()
                self.wait_imports()

    def test_rapid_copy_freezes_curves_and_reuses_complete_paint_cache(self):
        import reference_annotations as marks
        from reference_export import render_clipboard_image
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        image = board.add_image(self.image('white'), point=QPointF())
        marks_by_tool = []
        for z, tool in enumerate(('pencil', 'marker'), 1):
            points = [[10, 14*z], [24, 80], [40, 31*z], [70, 56], [140, 28*z]]
            mark = marks.ReferenceAnnotationItem(dict(tool=tool, start=points[0], end=points[-1],
                                                    points=points, width=3, z=z, anchor_id=image.uid))
            board.scene.addItem(mark)
            marks_by_tool.append(mark)
        board.view.viewport().grab()
        # 模拟拖动中的临时偏移，复制后原笔迹继续移动且被撤销历史释放。
        marks_by_tool[0].setPos(5, 2)
        layers, assets, groups, _ = board._render_snapshot(True)
        expected = render_clipboard_image(layers, assets, None, groups=groups, annotations=board.annotation_states())
        with patch.object(marks, 'serialize_annotation', wraps=marks.serialize_annotation) as convert, \
                patch.object(marks, '_extend_stroke', wraps=marks._extend_stroke) as rebuild:
            with self.pending_copy():
                for mark in marks_by_tool:
                    mark.setPos(30, 20)
                    mark.bake_pos()
                board.delete_selected()
                board.stack.clear()
                self.assertFalse(board.assets)
        self.assertEqual(clipboard.mime.imageData(), expected['image'])
        self.assertEqual(convert.call_count, 0)
        self.assertEqual(rebuild.call_count, 0)

    def test_rapid_copy_of_scaled_curves_matches_png_after_project_reopen(self):
        from reference_annotations import ReferenceAnnotationItem
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        image = board.add_image(self.image('white'), point=QPointF(-6, 10))
        image.setScale(1.25 * 1.0015 ** 240)
        points = [image.mapToScene(QPointF(x, y)) for x, y in [(20, 30), (34, 25), (50, 35), (76, 22), (119, 53)]]
        xy = [[p.x(), p.y()] for p in points]
        pen = ReferenceAnnotationItem(dict(tool='pencil', start=xy[0], end=xy[-1], points=xy,
                                           width=7.4633, z=1, anchor_id=image.uid))
        board.scene.addItem(pen)
        board.view.viewport().grab()
        self.assertTrue(board.copy_selected())
        self.wait_copy()
        project = self.base/'缩放笔迹.lumiref'
        board.save_to(project)
        board.load_path(project)
        output = self.base/'重开后.png'
        self.assertTrue(board.export_to(output))
        self.wait_export()
        copied = QImage.fromData(bytes(clipboard.mime.data('image/png')))
        self.assertEqual(copied, QImage(str(output)))

    def test_rapid_copy_with_unpainted_last_point_keeps_the_full_stroke(self):
        from reference_annotations import ReferenceAnnotationItem
        from reference_export import render_clipboard_image
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        pen = ReferenceAnnotationItem(dict(tool='pencil', start=[0, 0], end=[25, 0],
                                           points=[[0, 0], [12, 22], [25, 0]], width=4))
        board.scene.addItem(pen)
        pen.setSelected(True)
        board.view.viewport().grab()
        pen.prepareGeometryChange()
        pen.end = QPointF(40, 62)
        pen.points.append(pen.end)
        expected = render_clipboard_image([], {}, None, annotations=[pen.state()])
        self.assertTrue(board.copy_selected())
        self.wait_copy()
        self.assertEqual(clipboard.mime.imageData(), expected['image'])

    def test_rapid_copy_coalesces_superseded_selections_and_freezes_latest_pixels(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        writes = []
        clipboard.dataChanged.connect(lambda: writes.append(clipboard.mime.imageData().pixelColor(20, 20)))
        red, green, blue = [board.add_image(self.image(c), point=QPointF(i*200, 0))
                            for i, c in enumerate(('red', 'green', 'blue'))]
        board.restore_selection({red.uid})
        with self.pending_copy() as render:
            for item in (green, red, green, blue):
                board.restore_selection({item.uid})
                self.assertTrue(board.copy_selected())
            self.assertTrue(board.copy_selected())
            board.paste(point=QPointF(500, 210))
            board.restore_selection({red.uid})
            self.assertFalse(writes)
        self.assertEqual(render.call_count, 2)
        self.assertEqual(writes, [QColor('blue')])
        self.assertEqual(board.image_items()[0].pos(), QPointF(500, 210))
        self.assertEqual(QImage.fromData(board.assets[board.image_items()[0].asset]).pixelColor(20, 20), QColor('blue'))
        self.assertEqual(board._queued_image_bytes, 0)

    def test_rapid_copy_paste_pairs_keep_own_pixels_and_save_order(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        red = board.add_image(self.image('red'), point=QPointF())
        blue = board.add_image(self.image('blue'), point=QPointF(200, 0))
        path = self.base/'两次粘贴之间.lumiref'
        board.restore_selection({red.uid})
        with self.pending_copy():
            board.paste(point=QPointF(0, 200))
            board.save_async(path)
            board.restore_selection({blue.uid})
            self.assertTrue(board.copy_selected())
            board.paste(point=QPointF(200, 200))
            board.paste(point=QPointF(400, 200))
            board.undo()
        doc, saved = load_document(path)
        self.assertEqual(len(doc['items']), 3)
        self.assertEqual(QImage.fromData(saved[doc['items'][-1]['asset']]).pixelColor(5, 5), QColor('red'))
        self.assertEqual(clipboard.mime.imageData().pixelColor(5, 5), QColor('blue'))
        self.assertEqual(len(board.image_items()), 4)
        self.assertEqual(board.image_items()[0].pos(), QPointF(200, 200))
        self.assertEqual(board.assets[board.image_items()[0].asset], bytes(clipboard.mime.data('image/png')))
        self.assertFalse(board.stack.isClean())
        board.undo()
        self.assertTrue(board.stack.isClean())
        self.assertEqual(board._queued_image_bytes, 0)
        self.assertFalse(board._pending_imports)

    def test_rapid_copy_failure_releases_only_its_pastes_and_keeps_next_copy(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        blue = board.add_image(self.image('blue'), point=QPointF())
        board.add_image(self.image('red'), point=QPointF(200, 0))
        path = self.base/'复制失败后保存.lumiref'
        with self.pending_copy(error=True):
            board.paste(point=QPointF(0, 200))
            board.save_async(path)
            board.restore_selection({blue.uid})
            self.assertTrue(board.copy_selected())
            board.paste(point=QPointF(200, 200))
        self.assertEqual(len(load_document(path)[0]['items']), 2)
        self.assertEqual(clipboard.mime.imageData().pixelColor(2, 2), QColor('blue'))
        self.assertEqual(len(board.image_items()), 3)
        self.assertEqual(board.image_items()[0].pos(), QPointF(200, 200))
        self.assertFalse(board._pending_imports)
        self.assertEqual(board._queued_image_bytes, 0)

    def test_rapid_copy_external_update_keeps_both_requested_pastes(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        blue = board.add_image(self.image('blue'), point=QPointF())
        board.add_image(self.image('red'), point=QPointF(200, 0))
        later = QMimeData()
        later.setText('别的程序刚复制的文字')
        with self.pending_copy():
            board.paste(point=QPointF(0, 200))
            board.restore_selection({blue.uid})
            self.assertTrue(board.copy_selected())
            board.paste(point=QPointF(200, 200))
            clipboard.setMimeData(later)
        self.assertIs(clipboard.mime, later)
        self.assertEqual([QImage.fromData(board.assets[item.asset]).pixelColor(5, 5)
                          for item in board.image_items()[:2]], [QColor('blue'), QColor('red')])

    def test_rapid_copy_close_finishes_each_requested_paste_but_skips_unused_copy(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        blue = board.add_image(self.image('blue'), point=QPointF())
        red = board.add_image(self.image('red'), point=QPointF(200, 0))
        with self.pending_copy() as render:
            board.paste(point=QPointF(0, 200))
            board.restore_selection({blue.uid})
            self.assertTrue(board.copy_selected())
            board.paste(point=QPointF(200, 200))
            board.restore_selection({red.uid})
            self.assertTrue(board.copy_selected())
            board.done(0)
        self.assertEqual(render.call_count, 2)
        self.assertEqual(clipboard.mime.text(), '原剪贴板')
        doc, assets = load_document(board.session_path)
        self.assertEqual(len(doc['items']), 4)
        self.assertEqual([QImage.fromData(assets[item['asset']]).pixelColor(5, 5)
                          for item in doc['items'][2:]], [QColor('red'), QColor('blue')])
        self.assertFalse(board._pending_imports)

    def test_rapid_copy_during_file_export_keeps_file_and_clipboard_independent(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        blue = board.add_image(self.image('blue'), point=QPointF())
        board.add_image(self.image('red'), point=QPointF(200, 0))
        path = self.base/'先导出红图.png'
        self.assertTrue(board.export_to(path, selected_only=True))
        board.restore_selection({blue.uid})
        self.assertTrue(board.copy_selected())
        board.paste(point=QPointF(200, 200))
        self.wait_copy()
        self.wait_imports()
        self.assertEqual(QImage(str(path)).pixelColor(2, 2), QColor('red'))
        self.assertEqual(clipboard.mime.imageData().pixelColor(2, 2), QColor('blue'))
        self.assertEqual(board.assets[board.image_items()[0].asset], bytes(clipboard.mime.data('image/png')))

    def test_rapid_copy_after_failed_export_still_copies_and_reports_both_results(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.add_image(self.image('blue'), point=QPointF())
        path = self.base/'输出冲突.png'
        with patch('reference_board.export_png', side_effect=OSError('测试写入冲突')):
            self.assertTrue(board.export_to(path))
            self.assertTrue(board.copy_selected())
            self.wait_copy()
        self.assertFalse(path.exists())
        self.assertEqual(clipboard.mime.imageData().pixelColor(2, 2), QColor('blue'))
        self.assertIn('导出失败', board.status.text())
        self.assertIn('已复制', board.status.text())

    def test_immediate_paste_keeps_new_pixels_and_orders_save_between_pastes(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('green'))
        board.add_image(self.image('red'), point=QPointF())
        board.add_image(self.image('blue'), point=QPointF(200, 0))
        board.select_all()
        path = self.base/'快速保存.lumiref'
        board.save_to(path)
        center = board.view.mapToScene(board.view.viewport().rect().center())
        with self.pending_copy():
            board.paste()
            board.view.centerOn(-1500, -2100)
            board.save()
            board.paste(point=QPointF(510, 220))
            QTest.qWait(30)
            self.assertEqual(len(board.image_items()), 2)
            self.assertTrue(board.import_jobs.busy)
        newest, first = board.image_items()[:2]
        self.assertEqual(first.pos(), center)
        self.assertEqual(newest.pos(), QPointF(510, 220))
        self.assertEqual(first.asset, newest.asset)
        self.assertEqual(board.assets[first.asset], bytes(clipboard.mime.data('image/png')))
        merged = QImage.fromData(board.assets[first.asset])
        self.assertEqual(merged.width(), 360)
        self.assertEqual(merged.pixelColor(10, 10), QColor('red'))
        self.assertEqual(merged.pixelColor(180, 10).alpha(), 0)
        self.assertEqual(merged.pixelColor(220, 10), QColor('blue'))
        self.assertEqual(len(load_document(path)[0]['items']), 3)
        self.assertFalse(board.stack.isClean())
        board.undo()
        self.assertTrue(board.stack.isClean())
        board.undo()
        self.assertEqual(len(board.image_items()), 2)

    def test_paste_here_works_before_copy_finishes_with_text_in_clipboard(self):
        board = self.board
        self.isolated_copy_clipboard()
        board.add_image(self.image('red'))
        with self.pending_copy():
            board.view.centerOn(-1000, -1200)
            point = board.view.viewport().rect().center() + QPoint(5, 5)
            pos = board.view.mapToScene(point)
            action = self._context_actions(point)['粘贴到这里']
            self.assertTrue(action.isEnabled())
            action.trigger()
            board.view.centerOn(120, 30)
        self.assertEqual(len(board.image_items()), 2)
        self.assertEqual(board.image_items()[0].pos(), pos)

    def test_pending_paste_uses_group_at_request_time_and_releases_budget(self):
        board = self.board
        self.isolated_copy_clipboard()
        board.add_image(self.image('red'), point=QPointF())
        board.add_image(self.image('blue'), point=QPointF(200, 0))
        board.select_all()
        self.assertTrue(board.group_selected('原组'))
        group = board.selected_group_id()
        with self.pending_copy():
            board.paste()
            board.scene.clearSelection()
            board.view.centerOn(900, 700)
        self.assertEqual(len(board.groups()[group]), 3)
        self.assertEqual(board._queued_image_bytes, 0)
        board.undo()
        self.assertEqual(len(board.groups()[group]), 2)

    def test_pending_paste_failure_releases_saves_and_preserves_previous_clipboard(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('green'))
        board.add_image(self.image('red'))
        path = self.base/'继续保存.lumiref'
        with self.pending_copy(error=True):
            board.paste()
            board.save_async(path)
        self.assertEqual(len(board.image_items()), 1)
        self.assertEqual(len(load_document(path)[0]['items']), 1)
        self.assertEqual(clipboard.mime.imageData().pixelColor(5, 5), QColor('green'))
        board.paste()
        self.wait_imports()
        self.assertEqual(len(board.image_items()), 2)

    def test_oversized_pending_paste_reports_failure_without_blocking_a_retry(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.add_image(self.image('red'))
        with patch('reference_board.MAX_IMAGE_BYTES', 5), self.pending_copy():
            board.paste()
        self.assertTrue(clipboard.mime.hasImage())
        self.assertIn('未粘贴', board.status.text())
        self.assertEqual(len(board.image_items()), 1)
        self.assertEqual(board._queued_image_bytes, 0)
        board.paste()
        self.wait_imports()
        self.assertEqual(len(board.image_items()), 2)

    def test_immediate_paste_honors_clipboard_changes_in_request_order(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.add_image(self.image('red'))
        with self.pending_copy():
            board.paste(point=QPointF(400, 0))
            later = QMimeData()
            later.setImageData(self.image('blue'))
            clipboard.setMimeData(later)
            board.paste(point=QPointF(600, 0))
        self.assertIs(clipboard.mime, later)
        self.assertEqual(len(board.image_items()), 3)
        for item, color in zip(board.image_items(), ('blue', 'red', 'red')):
            self.assertEqual(QImage.fromData(board.assets[item.asset]).pixelColor(5, 5), QColor(color))

    def test_close_after_immediate_paste_keeps_recovery_without_changing_clipboard(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.add_image(self.image('red'))
        with self.pending_copy():
            board.paste(point=QPointF(300, 0))
            board.done(0)
        self.assertEqual(clipboard.mime.text(), '原剪贴板')
        document, _ = load_document(board.session_path)
        self.assertEqual(len(document['items']), 2)
        self.assertEqual(document['items'][1]['x'], 300)

    def test_undo_cancels_only_latest_pending_paste_before_older_edits(self):
        board = self.board
        self.isolated_copy_clipboard()
        board.add_image(self.image('red'), name='原图', point=QPointF())
        with self.pending_copy():
            board.paste(point=QPointF(150, 0))
            board.paste(point=QPointF(400, 0))
            board.add_image(self.image('blue'), name='后加', point=QPointF(900, 0))
            board.undo()
            self.assertEqual([item.name for item in board.image_items()], ['原图'])
            board.undo()
            self.assertEqual([item.name for item in board.image_items()], ['原图'])
        self.assertEqual([item.pos().x() for item in board.image_items()], [150, 0])
        board.undo()
        self.assertEqual([item.name for item in board.image_items()], ['原图'])

    def test_wheel_burst_cannot_merge_across_pending_paste(self):
        from PyQt5.QtGui import QWheelEvent

        board = self.board
        self.isolated_copy_clipboard()
        item = board.add_image(self.image('red'), point=QPointF())
        item.setSelected(True)
        vp = board.view.viewport()
        pos = QPointF(vp.rect().center())

        def zoom():
            APP.sendEvent(vp, QWheelEvent(pos, pos, QPoint(), QPoint(0, 120), Qt.NoButton,
                                         Qt.ControlModifier, Qt.NoScrollPhase, False))

        with patch('reference_board.monotonic', return_value=1.0):
            zoom()
            before_paste = board.board_snapshot()
            with self.pending_copy():
                board.paste(point=QPointF(400, 0))
                zoom()
                zoom()
                board.undo()
                self.assertEqual(board.board_snapshot(), before_paste)
                board.undo()
            self.assertEqual(board.board_snapshot(), before_paste)
            board.undo()
            self.assertEqual(board.image_items()[0].scale(), 1.0)

    def test_undo_during_clipboard_image_encoding_keeps_original(self):
        from reference_board import encode_image
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('blue'))
        board.add_image(self.image('red'), name='原图')
        release, started = threading.Event(), threading.Event()

        def delay(image):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待撤销超时')
            return encode_image(image)

        with patch('reference_board.encode_image', side_effect=delay):
            try:
                board.paste()
                self.assertTrue(started.wait(2))
                board.undo()
            finally:
                release.set()
                self.wait_imports()
        self.assertEqual([item.name for item in board.image_items()], ['原图'])
        self.assertEqual(board._queued_image_bytes, 0)

    def test_copy_shortcut_during_drag_preserves_motion_until_release(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QMouseEvent, QShortcutEvent, QKeySequence
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.add_image(self.image('red'), point=QPointF())
        vp = board.view.viewport()
        start = board.view.mapFromScene(QPointF(60, 40))
        shortcut = next(s for s in board._shortcuts if s.key() == QKeySequence('Ctrl+C'))

        def move(delta):
            APP.sendEvent(vp, QMouseEvent(QEvent.MouseMove, start + delta,
                                         Qt.NoButton, Qt.LeftButton, Qt.NoModifier))

        QTest.mousePress(vp, Qt.LeftButton, pos=start)
        move(QPoint(30, 15))
        APP.sendEvent(shortcut, QShortcutEvent(shortcut.key(), shortcut.id()))
        self.assertEqual(board.image_items()[0].pos(), QPointF(30, 15))
        move(QPoint(55, 30))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=start + QPoint(55, 30))
        self.wait_copy()
        self.assertEqual(clipboard.mime.imageData().pixelColor(0, 0), QColor('red'))
        self.assertEqual(board.image_items()[0].pos(), QPointF(55, 30))
        board.undo()
        self.assertEqual(board.image_items()[0].pos(), QPointF())

        board.set_active_tool('arrow')
        QTest.mousePress(vp, Qt.LeftButton, pos=start)
        move(QPoint(12, 12))
        APP.sendEvent(shortcut, QShortcutEvent(shortcut.key(), shortcut.id()))
        self.assertFalse(board.export_task.busy)
        move(QPoint(90, 42))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=start + QPoint(90, 42))
        arrow, = board.annotation_items()
        self.assertEqual(arrow.end - arrow.start, QPointF(90, 42))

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
        self.assertEqual(clipboard.mime.imageData().pixelColor(180,50).alpha(), 0)
        self.assertEqual(self.board.board_snapshot(), before)
        self.assertEqual(self.board.stack.index(), stack_index)

    def test_selected_export_and_copy_include_incoming_arrows_but_not_unselected_hosts(self):
        from reference_annotations import ReferenceAnnotationItem, bind_annotation_anchors
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        a = board.add_image(self.image('white'), point=QPointF())
        b = board.add_image(self.image('green'), point=QPointF(320, 0))

        def add(tool, start, end):
            ann = ReferenceAnnotationItem(dict(tool=tool, start=start, end=end, color='#ff0000', width=5))
            board.scene.addItem(ann)
            bind_annotation_anchors(ann, board.image_items())
            return ann

        incoming = add('arrow', [-80, 25], [100, 25])
        incoming_line = add('line', [-55, 45], [80, 45])
        outgoing = add('arrow', [80, 65], [200, 65])
        across = add('arrow', [60, 82], [390, 82])
        free = add('line', [0, -150], [40, -120])
        self.assertEqual((incoming.anchor_id, incoming.end_anchor_id), ('', a.uid))
        board.restore_selection({a.uid})
        expected = {incoming.uid, incoming_line.uid, outgoing.uid}
        self.assertEqual({s['id'] for s in board._render_snapshot(True)[3]}, expected)
        self.assertTrue(board.copy_selected())
        self.wait_copy()
        png = QImage.fromData(bytes(clipboard.mime.data('image/png')))
        self.assertGreater(png.width(), 280)
        self.assertLess(png.width(), 340)
        self.assertLess(png.pixelColor(50, 25).green(), 30)
        self.assertGreater(png.pixelColor(50, 25).alpha(), 200)
        out = self.base/'保留指向图片的箭头.png'
        self.assertTrue(board.export_to(out, selected_only=True))
        self.wait_export()
        self.assertEqual(QImage(str(out)), png)
        board.restore_selection({b.uid})
        self.assertFalse(board._render_snapshot(True)[3])
        board.restore_selection({a.uid, b.uid})
        self.assertEqual({s['id'] for s in board._render_snapshot(True)[3]}, expected | {across.uid})
        board.restore_selection({a.uid, free.uid, across.uid})
        self.assertEqual({s['id'] for s in board._render_snapshot(True)[3]}, expected | {free.uid, across.uid})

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

    def test_file_paste_undo_before_decode_protects_existing_edit_and_queued_save(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        source = self.base/'source.png'
        self.assertTrue(self.image('green').save(str(source)))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source))])
        clipboard.setMimeData(mime)
        board.add_image(self.image(), name='原图', point=QPointF())
        board.scene.clearSelection()
        before = board.board_snapshot()
        target = self.base/'saved.lumiref'
        APP.setActiveWindow(board)
        board.view.setFocus()
        gate = board.import_jobs.reserve(None, None)
        try:
            point = board.view.mapFromScene(QPointF(-50, -50))
            self._context_actions(point)['粘贴到这里'].trigger()
            board.save_async(target)
            QTest.keyClick(board.view, Qt.Key_Z, Qt.ControlModifier)
            self.assertEqual(board.board_snapshot(), before)
            self.assertIn('已取消', board.status.text())
        finally:
            gate(None)
            self.wait_imports()
        self.assertEqual(board.board_snapshot(), before)
        self.assertEqual(load_document(target)[0]['items'], before['items'])
        self.assertTrue(board.stack.isClean())

    def test_file_batch_cancel_remaining_skips_reads_and_keeps_finished_images(self):
        from PyQt5.QtGui import QImageReader
        board = self.board
        board.add_image(self.image(), name='原图')
        paths = [self.base/f'{index}.png' for index in range(4)]
        for path in paths:
            self.assertTrue(self.image('blue').save(str(path)))
        read = QImageReader.read
        calls = []
        entered, release = threading.Event(), threading.Event()

        def blocked(reader):
            if not reader.autoTransform():
                return read(reader)
            calls.append(1)
            if len(calls) == 2:
                entered.set()
                release.wait(4)
            return read(reader)

        with patch.object(QImageReader, 'read', blocked):
            try:
                board.add_files(paths)
                deadline = time.monotonic() + 3
                while not entered.is_set() and time.monotonic() < deadline:
                    QTest.qWait(10)
                self.assertTrue(entered.is_set())
                self.assertIn('1/4', board.status.text())
                bar = board.annotation_bar
                self.assertIn('取消剩余导入', bar.undo_btn.toolTip())
                bar.undo_btn.click()
                self.assertCountEqual([item.name for item in board.image_items()], ['原图', '0.png'])
                self.assertIn('3 张', board.status.text())
                board.save_async(self.base/'partial.lumiref')
            finally:
                release.set()
                self.wait_imports()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(load_document(self.base/'partial.lumiref')[0]['items']), 2)
        board.undo()
        self.assertEqual([item.name for item in board.image_items()], ['原图'])
        board.redo()
        self.assertEqual(len(board.image_items()), 2)
        self.assertTrue(board.stack.isClean())

    def test_file_batch_cancel_slow_read_allows_save_and_next_import_before_old_result(self):
        from io import BytesIO
        from PyQt5.QtGui import QImageReader
        board = self.board
        board.add_image(self.image(), name='原图')
        slow = self.base/'网络盘.png'
        following = self.base/'新图.png'
        self.assertTrue(self.image('blue').save(str(slow)))
        self.assertTrue(self.image('green').save(str(following)))
        original = slow.read_bytes()
        entered, release = threading.Event(), threading.Event()
        open_path, qt_read = Path.open, QImageReader.read

        def wait_for_disk():
            entered.set()
            if not release.wait(6):
                raise TimeoutError('测试未释放慢文件')

        class SlowStream(BytesIO):
            def read(self, size=-1):
                wait_for_disk()
                return super().read(size)

        def open_file(path, *args, **kwargs):
            return SlowStream(original) if path == slow else open_path(path, *args, **kwargs)

        def read_directly(reader):
            # 直接把文件名交给 Qt 时，磁盘等待会占住共享解码锁。
            if reader.fileName() and Path(reader.fileName()) == slow:
                wait_for_disk()
            return qt_read(reader)

        with patch.object(Path, 'open', open_file), patch.object(QImageReader, 'read', read_directly):
            try:
                board.add_files([slow, slow])
                first = board.import_jobs.task.future
                self.assertTrue(entered.wait(2))
                board.save_async(self.base/'before.lumiref')
                board.undo()
                board.add_files([following])
                board.save_async(self.base/'after.lumiref')
                deadline = time.monotonic() + 3
                while board.import_jobs.busy and time.monotonic() < deadline:
                    QTest.qWait(10)
                self.assertFalse(board.import_jobs.busy, '已取消的磁盘读取阻塞了新任务')
                self.assertFalse(first.done())
                self.assertEqual(len(load_document(self.base/'before.lumiref')[0]['items']), 1)
                self.assertEqual(len(load_document(self.base/'after.lumiref')[0]['items']), 2)
            finally:
                release.set()
                first.result(timeout=5)
                APP.processEvents()
        self.assertCountEqual([item.name for item in board.image_items()], ['原图', following.name])
        self.assertFalse(board._pending_imports)
        self.assertTrue(board.stack.isClean())

    def test_file_batch_undo_prompt_tracks_newer_image_paste(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('blue'))
        source = self.base/'source.png'
        self.assertTrue(self.image().save(str(source)))
        gate = board.import_jobs.reserve(None, None)
        try:
            board.add_files([source, source])
            self.assertIn('Ctrl+Z 取消本次导入', board.status.text())
            board.paste()
            self.assertIn('取消本次粘贴', board.annotation_bar.undo_btn.toolTip())
            self.assertNotIn('Ctrl+Z 取消本次导入', board.status.text())
            board.undo()
        finally:
            gate(None)
            self.wait_imports()
        self.assertEqual(len(board.image_items()), 2)
        self.assertEqual(board._queued_image_bytes, 0)

    def test_file_batch_cancel_latest_in_order_with_clipboard_and_new_edit(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('blue'))
        source = self.base/'source.png'
        self.assertTrue(self.image('green').save(str(source)))
        board.add_image(self.image(), name='原图')
        gate = board.import_jobs.reserve(None, None)
        try:
            board.add_files([source])
            board.paste()
            board.add_files([source, source])
            board.add_image(self.image(), name='后加入')
            board.undo()
            self.assertEqual([item.name for item in board.image_items()], ['原图'])
            board.undo()
            self.assertIn('取消本次粘贴', board.annotation_bar.undo_btn.toolTip())
            board.undo()
            self.assertIn('取消本次导入', board.annotation_bar.undo_btn.toolTip())
        finally:
            gate(None)
            self.wait_imports()
        self.assertCountEqual([item.name for item in board.image_items()], ['原图', source.name])
        self.assertEqual(board._queued_image_bytes, 0)

    def test_pending_capture_undo_does_not_delete_original_or_discard_next_batch(self):
        board = self.board
        source = self.base/'source.png'
        self.assertTrue(self.image('blue').save(str(source)))
        board.add_image(self.image(), name='原图')
        gate = board.import_jobs.reserve(None, None)
        try:
            board.add_image_async(self.image('green'))
            self.assertIn('取消加入截图', board.annotation_bar.undo_btn.toolTip())
            board.undo()
            board.add_files([source])
        finally:
            gate(None)
            self.wait_imports()
        self.assertCountEqual([item.name for item in board.image_items()], ['原图', source.name])
        self.assertEqual(board._queued_image_bytes, 0)
        self.assertFalse(board._pending_imports)

    def test_file_drag_only_advertises_copy_and_rejects_move_only_sources(self):
        from PyQt5.QtGui import QDragMoveEvent
        board = self.board
        point = board.view.viewport().rect().center()
        source = self.base/'source.png'
        self.assertTrue(self.image().save(str(source)))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source))])
        for cls, handler in ((QDragEnterEvent, board.view.dragEnterEvent),
                             (QDragMoveEvent, board.view.dragMoveEvent),
                             (QDropEvent, board.view.dropEvent)):
            for actions in (Qt.MoveAction, Qt.LinkAction, Qt.MoveAction | Qt.CopyAction):
                event = cls(point, actions, mime, Qt.LeftButton, Qt.ShiftModifier)
                handler(event)
                if actions & Qt.CopyAction:
                    self.assertTrue(event.isAccepted())
                    self.assertEqual(event.dropAction(), Qt.CopyAction)
                else:
                    self.assertFalse(event.isAccepted())
        self.wait_imports()
        self.assertEqual([item.name for item in board.image_items()], [source.name])

    def test_file_import_detects_mislabeled_jpeg_and_keeps_multichunk_bitmap(self):
        wrong = self.base/'扩展名错误.png'
        self.assertTrue(self.image('blue').save(str(wrong), 'JPEG'))
        bitmap = self.base/'大图.bmp'
        image = QImage(1020, 900, QImage.Format_RGB32)
        image.fill(QColor('green'))
        image.setPixelColor(1019, 899, QColor('blue'))
        self.assertTrue(image.save(str(bitmap)))
        self.assertGreater(bitmap.stat().st_size, 2 * 1024 * 1024)
        self.board.add_files([wrong, bitmap])
        self.wait_imports()
        images = {item.name: QImage.fromData(self.board.assets[item.asset]) for item in self.board.image_items()}
        self.assertCountEqual(images, [wrong.name, bitmap.name])
        self.assertEqual(images[wrong.name], QImage(str(wrong)))
        self.assertEqual(images[bitmap.name], image)

    def test_file_import_limits_bytes_even_if_source_grows_after_stat(self):
        from io import BytesIO
        from reference_board import _read_import_image
        source = self.base/'growing.png'
        source.write_bytes(b'small')
        stream = BytesIO(b'x' * 2000)
        with patch.object(Path, 'open', return_value=stream), patch('reference_board.MAX_IMAGE_BYTES', 1000):
            with self.assertRaisesRegex(ValueError, '超过'):
                _read_import_image(source, None)
        self.assertTrue(stream.closed)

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

    def test_history_labels_match_next_action_in_toolbar_and_compact_menu(self):
        from actions_bar import MacVectorMenu
        board = self.board
        bar = board.annotation_bar
        self.isolated_copy_clipboard()
        board.add_image(self.image(), point=QPointF())
        self.assertIn('加入图片', bar.undo_btn.toolTip())
        QTest.keyClick(board.view, Qt.Key_Right)
        self.assertIn('微调位置', bar.undo_btn.accessibleName())
        board.delete_selected()
        self.assertIn('移除图片', bar.undo_btn.toolTip())
        board.undo()
        self.assertIn('移除图片', bar.redo_btn.toolTip())
        with self.pending_copy():
            board.paste(point=QPointF(400, 0))
            self.assertIn('取消本次粘贴', bar.undo_btn.toolTip())

            def inspect(menu, pos):
                undo, redo = menu.actions()[-2:]
                self.assertIn('取消本次粘贴', undo.text())
                self.assertTrue(undo.text().endswith('\tCtrl+Z'))
                self.assertIn('移除图片', redo.text())
                self.assertTrue(redo.text().endswith('\tCtrl+Y'))
                undo.trigger()
                self.assertIn('微调位置', undo.text())

            with patch.object(MacVectorMenu, 'exec_', new=inspect):
                bar.show_tools_menu()
        self.assertEqual(len(board.image_items()), 1)
        self.assertIn('微调位置', bar.undo_btn.toolTip())
        board.redo()
        self.assertFalse(bar.redo_btn.isEnabled())
        self.assertNotIn('移除图片', bar.redo_btn.toolTip())

    def test_history_labels_and_all_tools_fit_short_screen_menu(self):
        from actions_bar import MacVectorMenu
        board = self.board
        board.add_image(self.image(), point=QPointF())
        board.set_active_tool('marker')
        bar = board.annotation_bar
        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 400, 300))

        def inspect(menu, pos):
            self.assertLessEqual(menu.sizeHint().height(), 300)
            self.assertLessEqual(menu.sizeHint().width(), 400)
            actions = menu.actions()
            self.assertIn('加入图片', actions[-2].text())
            self.assertTrue(any(a.text().startswith('橡皮擦') for a in actions))
            tools = []
            for action in actions[:-3]:
                if action.menu():
                    self.assertLessEqual(action.menu().sizeHint().height(), 300)
                    tools.extend(action.menu().actions())
                else:
                    tools.append(action)
            self.assertCountEqual([a.property('vector_icon') for a in tools], bar.tool_buttons)
            self.assertEqual([a.property('vector_icon') for a in tools if a.isChecked()], ['marker'])
            next(a for a in tools if a.property('vector_icon') == 'text').trigger()

        with patch.object(QApplication, 'screenAt', return_value=screen), patch.object(MacVectorMenu, 'exec_', new=inspect):
            bar.show_tools_menu()
        self.assertEqual(board.active_tool, 'text')

    def test_discarded_history_frees_only_unreachable_images(self):
        board = self.board
        board.stack.setUndoLimit(4)
        keys = []
        for color in ('red', 'blue', 'green'):
            image = board.add_image(self.image(color), point=QPointF())
            keys.append(image.asset)
            board.delete_selected()
        self.assertFalse(board.image_items())
        self.assertEqual(set(board.assets), set(keys[1:]))
        self.assertEqual(set(board._images), set(keys[1:]))
        for expected in (keys[2], None, keys[1], None):
            board.undo()
            actual = [item.asset for item in board.image_items()]
            self.assertEqual(actual, [expected] if expected else [])
        board.redo()
        board.redo()
        self.assertEqual(set(board.assets), set(keys[1:]))
        board.redo()
        board.stack.clear()
        self.assertEqual(set(board.assets), {keys[2]})
        self.assertEqual(set(board._images), {keys[2]})

    def test_discarded_history_after_new_edit_preserves_shared_png_and_export(self):
        board = self.board
        a = board.add_image(self.image('blue'), point=QPointF())
        b = board.add_image(self.image('red'), point=QPointF(200, 0))
        board.add_image(self.image('blue'), point=QPointF(400, 0))
        blue, red = a.asset, b.asset
        board.undo()
        board.undo()
        self.assertTrue(board.stack.canRedo())
        self.assertEqual(set(board.assets), {blue, red})
        QTest.keyClick(board.view, Qt.Key_Right)
        self.assertFalse(board.stack.canRedo())
        self.assertEqual(set(board.assets), {blue})
        self.assertEqual(set(board._images), {blue})
        board.undo()
        self.assertEqual(board.image_items()[0].pos(), QPointF())
        path = self.base/'保留共用图片.lumiref'
        board.save_to(path)
        self.assertEqual(load_document(path)[1], {blue: board.assets[blue]})

    def test_replacement_import_can_reuse_redo_budget_only_after_success(self):
        board = self.board
        first = board.add_image(self.image('blue'), point=QPointF())
        key = first.asset
        limit = board.image_for(key).image.sizeInBytes()
        with patch('reference_board.THUMB_BUDGET', limit):
            # 超限不能丢掉已撤销图片或提前截断重做。
            board.undo()
            with patch('reference_board.THUMB_BUDGET', limit - 1):
                with self.assertRaisesRegex(ValueError, '预览'):
                    board.add_image(self.image('green'), point=QPointF())
            self.assertTrue(board.stack.canRedo())
            board.redo()
            self.assertEqual(board.image_items()[0].asset, key)
            with self.assertRaisesRegex(ValueError, '预览'):
                board.add_image(self.image('green'), point=QPointF())
            board.undo()
            new = board.add_image(self.image('green'), point=QPointF()).asset
            self.assertFalse(board.stack.canRedo())
            self.assertEqual(set(board.assets), {new})
            self.assertEqual(set(board._images), {new})
            board.undo()
            board.redo()
            self.assertEqual(board.image_items()[0].asset, new)

    def test_save_splits_rapid_wheel_and_key_repeat_at_written_state(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QKeyEvent, QWheelEvent
        board = self.board
        board.add_image(self.image(), point=QPointF()).setSelected(True)
        path = self.base/'连续调整.lumiref'
        board.save_to(path)
        view = board.view
        vp = view.viewport()
        pos = QPointF(vp.rect().center())

        def wheel(first):
            APP.sendEvent(vp, QWheelEvent(pos, pos, QPoint(), QPoint(0, 120), Qt.NoButton,
                                         Qt.ControlModifier, Qt.NoScrollPhase, False))

        def nudge(first):
            APP.sendEvent(view, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, '', not first, 1))

        with patch('reference_board.monotonic', return_value=1.0):
            for edit in (wheel, nudge):
                with self.subTest(edit=edit.__name__):
                    edit(True)
                    saved = board.item_states()
                    # 不处理事件，保证后台写入回调在接下来的滚轮或按键之后才交付。
                    board.save()
                    edit(False)
                    edit(False)
                    latest = board.item_states()
                    self.assertNotEqual(saved, latest)
                    self.wait_imports()
                    self.assertEqual(load_document(path)[0]['items'], saved)
                    self.assertFalse(board.stack.isClean())
                    board.undo()
                    self.assertEqual(board.item_states(), saved)
                    self.assertTrue(board.stack.isClean())
                    board.redo()
                    self.assertEqual(board.item_states(), latest)
                    self.assertFalse(board.stack.isClean())

    def test_queued_save_splits_at_actual_snapshot_and_survives_history_trim(self):
        from PyQt5.QtGui import QWheelEvent
        board = self.board
        board.stack.setUndoLimit(2)
        image = board.add_image(self.image('blue'), point=QPointF())
        key = image.asset
        path = self.base/'排队保存.lumiref'
        vp = board.view.viewport()
        pos = QPointF(vp.rect().center())
        image.setSelected(True)

        def zoom():
            APP.sendEvent(vp, QWheelEvent(pos, pos, QPoint(), QPoint(0, 120), Qt.NoButton,
                                         Qt.ControlModifier, Qt.NoScrollPhase, False))

        with patch('reference_board.monotonic', return_value=1.0):
            resume = board.import_jobs.reserve(None, None)
            board.save_async(path)
            zoom()
            saved = board.item_states()
            resume(None)
            zoom()
            self.assertEqual(board.stack.command(0).text(), '缩放图片')
            board.delete_selected()
            board.add_image(self.image('green'), point=QPointF())
            QTest.keyClick(board.view, Qt.Key_Left)
            self.assertNotIn(key, board.assets)
        self.wait_imports()
        doc, data = load_document(path)
        self.assertEqual(doc['items'], saved)
        self.assertEqual(QImage.fromData(data[key]).pixelColor(3, 3), QColor('blue'))
        self.assertFalse(board.stack.isClean())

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
            self.assertIn('后续修改尚未保存', self.board.status.text())
            doc,_=load_document(path)
            self.assertEqual((doc['items'][0]['x'],doc['items'][0]['y']),(10,20))
            self.board.stack.undo()
            self.assertTrue(self.board.stack.isClean(), '撤销到实际写入的版本应恢复已保存状态')
            self.board.stack.undo()
            self.assertFalse(self.board.stack.isClean(), '第一次保存的版本已被覆盖')
            self.board.stack.redo()
            self.assertTrue(self.board.stack.isClean())
            self.board.stack.redo()
            self.assertFalse(self.board.stack.isClean())
            self.board.save()
            self.wait_imports()
            self.assertTrue(self.board.stack.isClean())
            self.assertNotIn('尚未保存', self.board.status.text())
        finally:
            release.set()

    def test_ctrl_s_during_save_as_keeps_writing_to_the_new_project(self):
        item = self.board.add_image(self.image(), point=QPointF())
        original, new = self.base/'原文件.lumiref', self.base/'新文件.lumiref'
        self.board.save_to(original)
        before = original.read_bytes()
        started, release = threading.Event(), threading.Event()
        written = []

        def slow_save(path, document, assets, **kwargs):
            written.append(Path(path))
            if len(written) == 1:
                started.set()
                if not release.wait(4):
                    raise RuntimeError('等待第二次保存超时')
            return save_document(path, document, assets, **kwargs)

        with patch('reference_board.save_document', side_effect=slow_save), \
                patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(new), '')):
            try:
                self.board.save_as()
                self.assertTrue(started.wait(2))
                before_move = self.board.item_states()
                item.setPos(140, 220)
                self.board.record_change(before_move, '移动图片')
                self.board.save()  # Ctrl+S
            finally:
                release.set()
                self.wait_imports()
        self.assertEqual(written, [new, new])
        self.assertEqual(original.read_bytes(), before)
        document, _ = load_document(new)
        self.assertEqual((document['items'][0]['x'], document['items'][0]['y']), (140, 220))
        self.assertEqual(self.board.file_path, new)
        self.assertTrue(self.board.stack.isClean())

    def test_failed_save_as_never_falls_back_to_overwriting_original(self):
        board = self.board
        original = self.base/'母版.lumiref'
        failed = self.base/'新画布.lumiref'
        new = self.base/'重新选择.lumiref'
        board.add_image(self.image('blue'))
        board.save_to(original)
        before = original.read_bytes()
        board.add_image(self.image('red'))
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(failed), '')), \
                patch('reference_board.save_document', side_effect=PermissionError('disk busy')):
            board.save_as()
            self.wait_imports()
        self.assertIn('disk busy', board.status.toolTip())
        for restore in (False, True):
            with self.subTest(restore=restore):
                if restore:
                    board.save_session()
                    board._new_empty()
                    board.load_path(board.session_path, session=True)
                with patch('reference_board.QFileDialog.getSaveFileName', return_value=('', '')) as picker:
                    board.save()
                    self.wait_imports()
                self.assertEqual(original.read_bytes(), before)
                self.assertEqual(Path(picker.call_args.args[2]), failed)
                self.assertTrue(board.save_copy_button.isVisible())
                self.assertFalse(board.stack.isClean())
                self.assertEqual(board.file_path, original)
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(new), '')):
            board.save()
            self.wait_imports()
        self.assertEqual(board.file_path, new)
        self.assertEqual(original.read_bytes(), before)
        self.assertFalse(failed.exists())
        doc, _ = load_document(new)
        self.assertEqual(len(doc['items']), 2)
        self.assertNotIn('retry_save_path', doc)
        self.assertFalse(board.save_copy_button.isVisible())

    def test_inaccessible_save_as_location_does_not_redirect_ctrl_s(self):
        board = self.board
        original = self.base/'原版.lumiref'
        board.add_image(self.image('red'))
        board.save_to(original)
        before = original.read_bytes()
        board.add_image(self.image('blue'))
        target = self.base/'只读目录'/'新版本.lumiref'
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(target), '')), \
                patch('reference_board.OutputTarget.capture', side_effect=PermissionError('denied')):
            board.save_as()
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=('', '')) as picker:
            board.save()
            self.wait_imports()
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(Path(picker.call_args.args[2]), target)
        self.assertFalse(board.stack.isClean())

    def test_earlier_write_cannot_clear_newer_failed_save_as(self):
        board = self.board
        original = self.base/'原版.lumiref'
        destination = self.base/'新版.lumiref'
        board.add_image(self.image('red'))
        board.save_to(original)
        board.add_image(self.image('blue'))
        started, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待另存为超时')
            return save_document(*args, **kwargs)

        with patch('reference_board.save_document', side_effect=slow):
            try:
                board.save()
                self.assertTrue(started.wait(2))
                board.add_image(self.image('green'))
                with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(destination), '')), \
                        patch('reference_board.OutputTarget.capture', side_effect=PermissionError('denied')):
                    board.save_as()
            finally:
                release.set()
                self.wait_imports()
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=('', '')) as picker:
            board.save()
            self.wait_imports()
        self.assertEqual(len(load_document(original)[0]['items']), 2)
        self.assertEqual(len(board.image_items()), 3)
        self.assertEqual(Path(picker.call_args.args[2]), destination)

    def test_queued_save_cannot_overwrite_conflict_or_replace_board(self):
        board = self.board
        board.add_image(self.image('red'))
        target = self.base/'新文件.lumiref'
        started, release = threading.Event(), threading.Event()

        def stalled(*args, **kwargs):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待外部写入超时')
            return save_document(*args, **kwargs)

        with patch('reference_board.save_document', side_effect=stalled), \
                patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(target), '')), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.Save):
            try:
                board.new()
                self.assertTrue(started.wait(2))
                target.write_bytes(b'from another application')
                board.save()
            finally:
                release.set()
                self.wait_imports()
        self.assertEqual(target.read_bytes(), b'from another application')
        self.assertIsNone(board.file_path)
        self.assertFalse(board.stack.isClean())
        self.assertEqual(len(board.image_items()), 1)
        self.assertIn('未覆盖', board.status.text())

    def test_project_changed_since_load_or_session_restore_needs_save_as(self):
        board = self.board
        original = self.base/'原文件.lumiref'
        board.add_image(self.image('red'))
        board.save_to(original)
        board.load_path(original)
        board.add_image(self.image('blue'))
        board.save_session()
        original.write_bytes(b'edited after opening')
        for restore in (False, True):
            with self.subTest(restore=restore):
                if restore:
                    board.load_path(board.session_path, session=True)
                board.save()
                self.wait_imports()
                self.assertEqual(original.read_bytes(), b'edited after opening')
                self.assertFalse(board.stack.isClean())
                self.assertIn('未覆盖', board.status.text())
                self.assertIn('另存', board.save_copy_button.text())
                self.assertTrue(board.save_copy_button.isVisible())
                self.assertGreaterEqual(board.status.width(), board.status.sizeHint().width())
                self.assertTrue(board.rect().contains(board.save_copy_button.geometry()))
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=('', '')) as picker:
            QTest.mouseClick(board.save_copy_button, Qt.LeftButton)
            self.assertEqual(Path(picker.call_args.args[2]), self.base/'原文件 - 副本.lumiref')
        self.assertTrue(board.save_copy_button.isVisible())
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=('', '')) as picker:
            board.save()
            self.assertEqual(Path(picker.call_args.args[2]), self.base/'原文件 - 副本.lumiref')
        new = self.base/'副本.lumiref'
        with patch('reference_board.QFileDialog.getSaveFileName', return_value=(str(new), '')):
            QTest.mouseClick(board.save_copy_button, Qt.LeftButton)
            self.wait_imports()
        self.assertFalse(board.save_copy_button.isVisible())
        self.assertTrue(board.stack.isClean())
        self.assertEqual(len(load_document(new)[0]['items']), 2)
        self.assertEqual(original.read_bytes(), b'edited after opening')

    def test_restored_file_version_survives_normal_saves_without_leaking_into_project(self):
        board = self.board
        path = self.base/'原文件.lumiref'
        board.add_image(self.image('blue'))
        board.save_to(path)
        for index in range(2):
            board.save_session()
            board.load_path(board.session_path, session=True)
            board.add_image(self.image('red'))
            with patch('reference_board.QFileDialog.getSaveFileName') as picker:
                board.save()
                self.wait_imports()
                picker.assert_not_called()
            doc, _ = load_document(path)
            self.assertEqual(len(doc['items']), index + 2)
            self.assertNotIn('file_version', doc)
            self.assertNotIn('file_path', doc)
            self.assertTrue(board.stack.isClean())
            self.assertFalse(board.save_copy_button.isVisible())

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

    def test_undo_new_or_edited_text_keeps_intervening_import_as_separate_step(self):
        self.board.add_image(self.image(), name='底图')
        self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(30, 30))
        self.board.text_editor.editor.setPlainText('初稿')
        self.board.add_image_async(self.image('blue'), name='第二张', point=QPointF(300, 0))
        self.wait_imports()
        self.board.text_editor.commit()
        self.board.stack.undo()
        self.assertFalse(self.board.annotation_items())
        self.assertCountEqual([i.name for i in self.board.image_items()], ['底图', '第二张'])
        self.board.stack.redo()
        self.board.edit_text_annotation(self.board.annotation_items()[0])
        self.board.text_editor.editor.setPlainText('定稿')
        self.board.add_image_async(self.image('green'), name='第三张', point=QPointF(600, 0))
        self.wait_imports()
        self.board.text_editor.commit()
        self.board.stack.undo()
        self.assertEqual(self.board.annotation_items()[0].text, '初稿')
        self.assertEqual(len(self.board.image_items()), 3)
        self.board.stack.undo()
        self.assertCountEqual([i.name for i in self.board.image_items()], ['底图', '第二张'])
        self.board.stack.redo()
        self.board.stack.redo()
        self.assertEqual(self.board.annotation_items()[0].text, '定稿')
        self.assertEqual(len(self.board.image_items()), 3)

    def test_text_reedit_keeps_style_controls_and_only_edits_the_draft(self):
        for label, x in [('第一条', 30), ('第二条', 230)]:
            self.board.begin_new_text_annotation(QPoint(x, 30), QPointF(x, 30))
            self.board.text_editor.editor.setPlainText(label)
            self.board.text_editor.commit()
        before = self.board.board_snapshot()
        index = self.board.stack.index()
        first = next(a for a in self.board.annotation_items() if a.text == '第一条')
        self.board.select_all()
        self.board.edit_text_annotation(first)
        self.board.palette_bar.set_color('#001122')
        self.board.palette_bar.set_font_size(26)
        self.board.text_editor.cancel()
        self.assertEqual(self.board.board_snapshot(), before)
        self.assertEqual(self.board.stack.index(), index)
        self.board.scene.clearSelection()
        first.setSelected(True)
        self.board.edit_text_annotation(first)
        self.assertTrue(self.board.palette_bar.isVisible() or self.board.annotation_bar.style_button.isVisible())
        self.board.palette_bar.set_color('#223344')
        self.board.text_editor.commit()
        self.assertEqual(first.color, '#223344')
        self.assertEqual(self.board.stack.index(), index + 1)
        self.board.stack.undo()
        self.assertEqual(self.board.board_snapshot(), before)

    def test_zoomed_text_color_and_backdrop_preserve_size_until_explicit_resize(self):
        self.board.set_active_tool('text')
        self.board.palette_bar.set_font_size(16)
        self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(30, 30))
        self.board.text_editor.editor.setPlainText('保持字号')
        self.board.text_editor.commit()
        self.board.set_active_tool('select')
        label, = self.board.annotation_items()
        original = label.font_size
        for zoom in (6.0, 0.25, 1.27):
            self.board.view.resetTransform()
            self.board.view.scale(zoom, zoom)
            self.board.edit_text_annotation(label)
            size = self.board.text_editor.editor.font().pixelSize()
            self.board.palette_bar.set_color('#336699')
            self.board.palette_bar.primary_pill.click()
            self.assertEqual(self.board.text_editor.editor.font().pixelSize(), size)
            self.board.text_editor.commit()
            self.assertEqual(label.font_size, original)
        self.board.edit_text_annotation(label)
        self.board.palette_bar.set_font_size(28)
        self.board.text_editor.commit()
        self.assertAlmostEqual(label.font_size, self.board._ui_px_to_scene(28))

    def test_inline_pending_ime_never_saves_partial_text_and_ctrl_s_saves_after_commit(self):
        from PyQt5.QtGui import QInputMethodEvent
        board = self.board
        APP.setActiveWindow(board)
        board.add_image(self.image())
        target = self.base/'draft.lumiref'
        board.save_to(target)
        before = target.read_bytes()
        board.begin_new_text_annotation(QPoint(30, 30), QPointF(30, 30))
        editor = board.text_editor.editor
        editor.insertPlainText('前缀')
        APP.sendEvent(editor, QInputMethodEvent('zhong', []))
        with patch('reference_annotations.QGuiApplication.inputMethod'):
            board.save()
            self.wait_imports()
            self.assertEqual(target.read_bytes(), before)
            self.assertTrue(board.text_editor.isVisible())
            self.assertIn('输入法', board.status.text())
            with self.assertRaisesRegex(ValueError, '输入法'):
                board.save_session()
            self.assertFalse(board.session_path.exists())
            board.hud_close_btn.click()
            self.assertTrue(editor.isVisible())
            self.assertTrue(editor.is_composing())
        commit = QInputMethodEvent()
        commit.setCommitString('中文')
        APP.sendEvent(editor, commit)
        QTest.keyClick(editor, Qt.Key_S, Qt.ControlModifier)
        self.wait_imports()
        self.assertFalse(board.text_editor.isVisible())
        self.assertEqual([a['text'] for a in load_document(target)[0]['annotations']], ['前缀中文'])
        self.assertTrue(board.stack.isClean())

    def test_close_keeps_oversize_text_draft_editable_until_it_can_be_saved(self):
        self.board.add_image(self.image(), name='已导入图片')
        self.board.save_session()
        original = self.board.session_path.read_bytes()
        self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(30, 30))
        draft = '文字说明' * 1001
        self.board.text_editor.editor.setPlainText(draft)

        self.board.hud_close_btn.click()
        self.wait_imports()
        self.assertTrue(self.board.isVisible())
        self.assertTrue(self.board.text_editor.isVisible())
        self.assertEqual(self.board.text_editor.editor.toPlainText(), draft)
        self.assertIn('4000', self.board.status.text())
        self.assertEqual(self.board.session_path.read_bytes(), original)

        self.board.text_editor.editor.setPlainText('整理后的文字说明')
        self.board.done(0)
        self.wait_imports()
        self.board.ensure_loaded()
        self.wait_imports()
        self.assertEqual([item.name for item in self.board.image_items()], ['已导入图片'])
        self.assertEqual([ann.text for ann in self.board.annotation_items()], ['整理后的文字说明'])

    def test_saving_an_unreadable_manifest_keeps_the_previous_recovery_file(self):
        self.board.add_image(self.image(), name='已保存图片')
        self.board.save_session()
        original = self.board.session_path.read_bytes()
        base_document, _ = load_document(self.board.session_path)
        self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(30, 30))
        self.board.text_editor.editor.setPlainText('要保留的说明' * 100)
        self.board.text_editor.commit()
        self.board.add_image_async(self.image('blue'), name='正在导入的图片')
        limit = len(json.dumps(base_document, ensure_ascii=False).encode('utf-8')) + 10
        with patch('reference_document.MAX_MANIFEST_BYTES', limit):
            self.board.done(0)
            self.wait_imports()
        self.assertEqual(self.board.session_path.read_bytes(), original)
        self.assertTrue(self.board.isVisible())
        self.assertEqual({item.name for item in self.board.image_items()}, {'已保存图片', '正在导入的图片'})
        self.assertEqual(len(self.board.annotation_items()), 1)
        self.assertIn('画布清单过大', self.board.status.text())

    def test_oversize_draft_blocks_replacing_project_or_quitting_the_app(self):
        self.board.add_image(self.image())
        project = self.base / '已保存.lumiref'
        self.board.save_to(project)
        original = project.read_bytes()
        self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(30, 30))
        draft = '未完成的说明' * 1000
        self.board.text_editor.editor.setPlainText(draft)

        self.board.save()
        self.board.new()
        self.wait_imports()
        self.assertEqual(self.board.file_path, project)
        self.assertEqual(project.read_bytes(), original)

        controller = Mock(reference_board=self.board, _quit_pending=False)
        controller.actions.prepare_quit.return_value = True
        controller.search.defer_quit_for_saves.return_value = False
        main.LumiPinController.quit_app(controller)
        self.wait_imports()
        controller.app.quit.assert_not_called()
        self.assertFalse(controller._quit_pending)
        self.assertEqual(self.board.text_editor.editor.toPlainText(), draft)
        self.assertTrue(self.board.text_editor.isVisible())
        self.board.text_editor.cancel()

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

    def test_save_during_open_cannot_overwrite_the_previous_project(self):
        self.board.add_image(self.image(), name='旧画布')
        original, target = self.base/'old.lumiref', self.base/'target.lumiref'
        self.board.save_to(original)
        document, assets = load_document(original)
        document['items'][0]['name'] = '另一份画布'
        save_document(target, document, assets)
        original_bytes = original.read_bytes()
        read_project = self.board._read_project
        started, release = threading.Event(), threading.Event()

        def slow_read(path, cancel):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待保存快捷键超时')
            return read_project(path, cancel)

        with patch.object(self.board, '_read_project', side_effect=slow_read), \
                patch('reference_board.QFileDialog.getOpenFileName', return_value=(str(target), '')), \
                patch('reference_board.QFileDialog.getSaveFileName') as save_dialog:
            try:
                self.board.open()
                self.assertTrue(started.wait(2))
                self.board.save()
                self.board.save_as()
            finally:
                release.set()
                self.wait_imports()

        save_dialog.assert_not_called()
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(self.board.file_path, target)
        self.assertEqual(self.board.image_items()[0].name, '另一份画布')
        self.board.add_image(self.image('blue'), name='打开后添加的图片')
        self.board.save()
        self.wait_imports()
        updated, _ = load_document(target)
        self.assertEqual({item['name'] for item in updated['items']}, {'另一份画布', '打开后添加的图片'})
        self.assertEqual(original.read_bytes(), original_bytes)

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

    @patch('main.startup_manager.launch_arguments')
    def test_restart_preserves_pending_copy_from_minimized_board(self, launch):
        controller = Mock(reference_board=self.board, pin_windows=[], _quit_pending=False)
        controller._capture_in_progress.return_value = False
        controller.search.defer_quit_for_saves.return_value = False
        clipboard = self.isolated_copy_clipboard()
        self.board.add_image(self.image('red'))
        with self.pending_copy():
            self.board.minimize_to_taskbar()
            main.LumiPinController.quit_app(controller, restart=True)
            self.wait_imports()
            controller.app.quit.assert_not_called()
            launch.assert_not_called()
            self.assertIn('复制图片', controller.hud_toast.show_toast.call_args.args[1])
        self.assertEqual(clipboard.mime.imageData().pixelColor(0, 0), QColor('red'))
        main.LumiPinController.quit_app(controller, restart=True)
        self.wait_imports()
        controller.app.quit.assert_called_once()

    @patch('main.startup_manager.launch_arguments')
    def test_restart_preserves_a_drag_and_saves_final_position_on_retry(self, launch):
        controller = Mock(reference_board=self.board, pin_windows=[], _quit_pending=False)
        controller._capture_in_progress.return_value = False
        controller.search.defer_quit_for_saves.return_value = False
        view = self.board.view
        image = self.board.add_image(self.image(), point=QPointF())
        view.resetTransform()
        view.centerOn(image.body.center())
        start = view.mapFromScene(image.body.center())
        QTest.mousePress(view.viewport(), Qt.LeftButton, pos=start)
        try:
            main.LumiPinController.quit_app(controller, restart=True)
            self.wait_imports()
            launch.assert_not_called()
            controller.app.quit.assert_not_called()
            self.assertIn('鼠标', controller.hud_toast.show_toast.call_args.args[1])
        finally:
            QTest.mouseRelease(view.viewport(), Qt.LeftButton, pos=start + QPoint(20, 10))
        self.assertEqual(image.pos(), QPointF(20, 10))
        main.LumiPinController.quit_app(controller, restart=True)
        self.wait_imports()
        controller.app.quit.assert_called_once()
        item, = load_document(self.board.session_path)[0]['items']
        self.assertEqual((item['x'], item['y']), (20, 10))

    def test_app_quit_waits_for_pending_import_and_saved_recovery(self):
        path=self.base/'quit-pending.png'
        self.image('blue').save(str(path))
        self.board.add_files([str(path)])
        controller=Mock()
        controller.reference_board=self.board
        controller._quit_pending = False
        controller.search.defer_quit_for_saves.return_value = False
        controller.actions.prepare_quit.return_value=True
        saved_at_quit=[]
        controller.app.quit.side_effect=lambda: saved_at_quit.append(load_document(self.board.session_path)[0])
        main.LumiPinController.quit_app(controller)
        self.wait_imports()
        controller.app.quit.assert_called_once()
        self.assertEqual([i['name'] for i in saved_at_quit[0]['items']],['quit-pending.png'])
        controller.hud_toast.show_toast.assert_not_called()

    def test_app_quit_saves_open_text_and_draft_started_during_write(self):
        self.board.begin_new_text_annotation(QPoint(10, 10), QPointF(20, 20))
        self.board.text_editor.editor.setPlainText('退出前还在编辑')
        self.board.hide()
        self.assertFalse(self.board.text_editor.isVisible())
        controller = Mock()
        controller.reference_board = self.board
        controller._quit_pending = False
        controller.search.defer_quit_for_saves.return_value = False
        controller.actions.prepare_quit.return_value = True
        started, release = threading.Event(), threading.Event()
        snapshots = []

        def slow_save(path, document, assets, **kwargs):
            snapshots.append([ann['text'] for ann in document.get('annotations', [])])
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待测试编辑超时')
            return save_document(path, document, assets, **kwargs)

        with patch('reference_board.save_document', side_effect=slow_save):
            try:
                main.LumiPinController.quit_app(controller)
                self.assertTrue(started.wait(2))
                self.assertEqual(snapshots[0], ['退出前还在编辑'])
                self.board.show()
                self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(150, 20))
                self.board.text_editor.editor.setPlainText('保存期间输入')
            finally:
                release.set()
                self.wait_imports()
        controller.app.quit.assert_called_once()
        doc, _ = load_document(self.board.session_path)
        self.assertCountEqual([ann['text'] for ann in doc['annotations']], ['退出前还在编辑', '保存期间输入'])

    def test_new_board_prompts_to_save_when_only_open_text_changed(self):
        self.board.begin_new_text_annotation(QPoint(10, 10), QPointF(20, 20))
        self.board.text_editor.editor.setPlainText('尚未存档的文字')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel) as prompt:
            self.board.new()
        prompt.assert_called_once()
        self.assertEqual([ann.text for ann in self.board.annotation_items()], ['尚未存档的文字'])

    def test_save_then_new_keeps_draft_started_during_write(self):
        path = self.base/'saved.lumiref'
        self.board.save_to(path)
        self.board.begin_new_text_annotation(QPoint(10, 10), QPointF(20, 20))
        self.board.text_editor.editor.setPlainText('这次要保存的文字')
        started, release = threading.Event(), threading.Event()

        def slow_save(path, document, assets, **kwargs):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待测试编辑超时')
            return save_document(path, document, assets, **kwargs)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Save), \
                patch('reference_board.save_document', side_effect=slow_save):
            try:
                self.board.new()
                self.assertTrue(started.wait(2))
                self.board.begin_new_text_annotation(QPoint(30, 30), QPointF(150, 20))
                self.board.text_editor.editor.setPlainText('还在写的新文字')
            finally:
                release.set()
                self.wait_imports()
        self.assertTrue(self.board.text_editor.isVisible())
        self.assertEqual(self.board.text_editor.editor.toPlainText(), '还在写的新文字')
        self.assertEqual(self.board.file_path, path)
        doc, _ = load_document(path)
        self.assertEqual([ann['text'] for ann in doc['annotations']], ['这次要保存的文字'])

    def test_save_then_new_does_not_write_the_empty_board_to_the_old_file(self):
        self.board.add_image(self.image(), name='原画布图片')
        original = self.base/'saved.lumiref'
        self.board.save_to(original)
        self.board.add_image(self.image('blue'), name='新图片')
        started, release = threading.Event(), threading.Event()

        def slow_save(path, document, assets, **kwargs):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待第二次保存超时')
            return save_document(path, document, assets, **kwargs)

        with patch('reference_board.save_document', side_effect=slow_save), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.Save):
            try:
                self.board.new()
                self.assertTrue(started.wait(2))
                self.board.save()
            finally:
                release.set()
                self.wait_imports()

        document, _ = load_document(original)
        self.assertEqual({item['name'] for item in document['items']}, {'原画布图片', '新图片'})
        self.assertFalse(self.board.image_items())
        self.assertIsNone(self.board.file_path)

    def test_queued_image_import_keeps_current_board_when_saving_before_new(self):
        original = self.base/'saved.lumiref'
        self.board.save_to(original)
        self.board.add_image(self.image(), name='这次要保存')
        started, release = threading.Event(), threading.Event()

        def slow_save(path, document, assets, **kwargs):
            started.set()
            if not release.wait(4):
                raise RuntimeError('等待图片入队超时')
            return save_document(path, document, assets, **kwargs)

        with patch('reference_board.save_document', side_effect=slow_save), \
                patch.object(QMessageBox, 'question', return_value=QMessageBox.Save):
            try:
                self.board.new()
                self.assertTrue(started.wait(2))
                self.board.add_image_async(self.image('blue'), name='保存时加入的截图')
            finally:
                release.set()
                self.wait_imports()

        document, _ = load_document(original)
        self.assertEqual([item['name'] for item in document['items']], ['这次要保存'])
        self.assertEqual({item.name for item in self.board.image_items()}, {'这次要保存', '保存时加入的截图'})
        self.assertEqual(self.board.file_path, original)
        self.assertFalse(self.board.stack.isClean())

    def test_imports_queued_during_restore_use_the_restored_viewport(self):
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setImageData(self.image('green'))
        restored_center = QPointF(18000, -12000)
        self.board.add_image(self.image(), name='上次打开的图片', point=restored_center)
        self.board.view.centerOn(restored_center)
        self.board.save_session()
        self.board._new_empty()
        files = [self.base / f'导入-{index}.png' for index in range(2)]
        for path in files:
            self.assertTrue(self.image('blue').save(str(path)))
        read_project = self.board._read_project
        release = threading.Event()

        def slow_read(path, cancel):
            if not release.wait(4):
                raise RuntimeError('等待图片入队超时')
            return read_project(path, cancel)

        explicit = QPointF(40, 60)
        with patch.object(self.board, '_read_project', side_effect=slow_read):
            self.board.load_path_async(self.board.session_path, session=True)
            try:
                self.board.add_image_async(self.image('blue'), name='恢复时截图')
                self.board.add_files(files)
                self.board.paste()
                self.board.add_image_async(self.image('green'), name='显式位置', point=explicit)
            finally:
                release.set()
            self.wait_imports()

        items = {item.name: item for item in self.board.image_items()}
        view = self.board.view
        viewport = view.viewport().rect()
        self.assertIn('上次打开的图片', items)
        self.assertTrue(viewport.contains(view.mapFromScene(restored_center)))
        for name in ('恢复时截图', '剪贴板图片', *(path.name for path in files)):
            self.assertTrue(viewport.contains(view.mapFromScene(items[name].pos())), name)
        self.assertEqual(items[files[1].name].pos() - items[files[0].name].pos(), QPointF(36, 36))
        self.assertEqual(items['显式位置'].pos(), explicit)

    def test_draft_started_during_session_restore_keeps_original_recovery(self):
        self.board.add_image(self.image(), name='上次打开的图片')
        self.board.save_session()
        original = self.board.session_path.read_bytes()
        self.board._new_empty()
        read_project = self.board._read_project
        release = threading.Event()

        def slow_read(path, cancel):
            if not release.wait(4):
                raise RuntimeError('等待测试编辑超时')
            return read_project(path, cancel)

        with patch.object(self.board, '_read_project', side_effect=slow_read):
            self.board.load_path_async(self.board.session_path, session=True)
            try:
                self.board.begin_new_text_annotation(QPoint(10, 10), QPointF(20, 20))
                self.board.text_editor.editor.setPlainText('恢复期间的新文字')
            finally:
                release.set()
                self.wait_imports()
        self.assertTrue(self.board.text_editor.isVisible())
        self.assertIn('已保留当前内容', self.board.status.text())
        self.assertEqual(self.board.session_path.read_bytes(), original)
        self.board.done(0)
        self.wait_imports()
        backups = list(self.base.glob('session.lumiref.recovery-*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        doc, _ = load_document(self.board.session_path)
        self.assertEqual([ann['text'] for ann in doc['annotations']], ['恢复期间的新文字'])

    def test_close_and_app_quit_share_queue_without_deadlock_or_empty_overwrite(self):
        self.board.add_image(self.image('blue'))
        controller=Mock()
        controller.reference_board=self.board
        controller._quit_pending = False
        controller.search.defer_quit_for_saves.return_value = False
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
        controller._quit_pending = False
        controller.search.defer_quit_for_saves.return_value = False
        controller.actions.prepare_quit.return_value=True
        with patch('reference_document.os.replace',side_effect=OSError('disk busy')):
            main.LumiPinController.quit_app(controller)
            self.wait_imports()
        controller.app.quit.assert_not_called()
        controller.actions.close.assert_not_called()
        self.assertFalse(controller._quit_pending)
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

    def test_initial_canvas_fits_small_work_area_and_wraps_tools(self):
        available = QRect(-1100, 24, 1100, 730)
        with patch('ui_theme._scale_cache', 1.5), patch('window_layout.dialog_work_area', return_value=available):
            board = ReferenceBoard(self.base / 'small-screen.lumiref')
            board.setAttribute(Qt.WA_DontShowOnScreen)
            try:
                board.show()
                APP.processEvents()
                board._finish_entrance_motion()
                self.assertTrue(available.contains(board.geometry()))
                for button in (board.hud_close_btn, *board._toolbar_buttons):
                    self.assertTrue(available.contains(QRect(button.mapToGlobal(QPoint()), button.size())), button.text())
                self.assertEqual(len({button.y() for button in board._toolbar_buttons}), 2)
                board.resize(1650, board.height())
                APP.processEvents()
                self.assertEqual(len({button.y() for button in board._toolbar_buttons}), 1)
                next_area = QRect(0, 0, 1100, 730)
                with patch.object(board, 'screen', return_value=SimpleNamespace(availableGeometry=lambda: next_area)):
                    board.hide()
                    board.show()
                    APP.processEvents()
                    board._finish_entrance_motion()
                self.assertTrue(next_area.contains(board.geometry()))
                self.assertEqual(len({button.y() for button in board._toolbar_buttons}), 2)
            finally:
                board.hide()
                board.import_jobs.close()
                board.preview_cache.close()
                board.export_task.close()
                board.deleteLater()

    def test_compact_canvas_keeps_board_actions_and_annotation_tools_accessible(self):
        from actions_bar import MacVectorMenu

        available = QRect(0, 0, 400, 300)
        with patch('window_layout.dialog_work_area', return_value=available):
            board = ReferenceBoard(self.base / 'compact-screen.lumiref')
            board.setAttribute(Qt.WA_DontShowOnScreen)
            self.addCleanup(self.cleanup_compact_board, board)
            board.show()
            APP.processEvents()
            board._finish_entrance_motion()
            self.assertTrue(available.contains(board.geometry()))
            self.assertTrue(board.view.rect().contains(board.annotation_bar.geometry()), board.annotation_bar.geometry())
            self.assertTrue(board.hud_close_btn.isVisible())
            self.assertTrue(board.header_more_button.isVisible())
            self.assertTrue(all(board.rect().contains(QRect(button.mapTo(board, QPoint()), button.size()))
                                for button in board._toolbar_buttons if button.isVisible()))

            board.add_image(self.image())

            def choose_export(menu, _point):
                export = next(action.menu() for action in menu.actions() if action.text() == '导出图片')
                action = next(action for action in export.actions() if action.text() == '导出全部图片…\tCtrl+E')
                self.assertTrue(action.isEnabled())
                action.trigger()

            with patch.object(MacVectorMenu, 'exec_', new=choose_export), patch.object(board, '_choose_export') as export:
                QTest.mouseClick(board.header_more_button, Qt.LeftButton)
                export.assert_called_once_with(False)

            def choose(menu, _point):
                next(action for action in menu.actions() if action.text().startswith('橡皮擦')).trigger()

            with patch.object(MacVectorMenu, 'exec_', new=choose):
                QTest.mouseClick(board.annotation_bar.more_button, Qt.LeftButton)
            self.assertEqual(board.active_tool, 'eraser')

            board.set_active_tool('text')
            APP.processEvents()
            self.assertTrue(board.annotation_bar.style_button.isVisible())
            self.assertFalse(board.palette_bar.isVisible())
            self.assertTrue(board.view.rect().contains(board.annotation_bar.geometry()))
            self.assertGreater(board.annotation_bar.y(), 0)

            def choose_callout(menu, _point):
                next(action for action in menu.actions() if action.text() == '气泡引线底').trigger()

            with patch.object(MacVectorMenu, 'exec_', new=choose_callout):
                QTest.mouseClick(board.annotation_bar.style_button, Qt.LeftButton)
            self.assertEqual(board.palette_bar.text_backdrop, 'callout')

            board.resize(1120, 680)
            APP.processEvents()
            self.assertTrue(board.export_button.isVisible())
            self.assertFalse(board.header_more_button.isVisible())
            self.assertEqual(board._toolbar_buttons[0].text(), '添加图片')
            self.assertTrue(board.palette_bar.isVisible())
            self.assertFalse(board.annotation_bar.more_button.isVisible())

    def cleanup_compact_board(self, board):
        board.hide()
        board.import_jobs.close()
        board.preview_cache.close()
        board.export_task.close()
        board.deleteLater()

    def test_windows_maximize_respects_current_monitor_taskbar_and_keeps_resize_limits(self):
        import ctypes
        from ctypes import wintypes
        from PyQt5 import sip

        # MINMAXINFO 的五个 POINT 依次是保留位、最大化尺寸、相对位置、最小和最大拖动尺寸。
        values = (wintypes.POINT * 5)()
        values[3].x, values[3].y = 700, 440
        values[4].x, values[4].y = 8192, 8192
        msg = wintypes.MSG()
        msg.lParam = ctypes.addressof(values)
        raw = sip.voidptr(ctypes.addressof(msg))
        for monitor, work in (
            (QRect(2560, 0, 2560, 1440), QRect(2560, 0, 2560, 1392)),
            (QRect(-1920, -240, 1920, 1080), QRect(-1872, -240, 1872, 1080)),
            (QRect(0, -1080, 1920, 1080), QRect(0, -1040, 1920, 1040)),
        ):
            screen = SimpleNamespace(geometry=lambda: monitor, availableGeometry=lambda: work)
            with patch.object(self.board, 'screen', return_value=screen):
                msg.message = 0x0024  # WM_GETMINMAXINFO
                values[1].x, values[1].y = monitor.width(), monitor.height()
                handled = self.board.nativeEvent(b'windows_generic_MSG', raw)
                self.assertFalse(handled[0])
                self.assertEqual((values[1].x, values[1].y), (work.width(), work.height()))
                self.assertEqual((values[2].x, values[2].y), (work.x()-monitor.x(), work.y()-monitor.y()))
                self.assertEqual((values[3].x, values[3].y), (700, 440))
                self.assertEqual((values[4].x, values[4].y), (8192, 8192))
                msg.message = 0
                values[1].y = 123
                self.board.nativeEvent(b'windows_generic_MSG', raw)
                self.assertEqual(values[1].y, 123)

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

    def test_raw_png_paste_and_drag_preserve_transparency_and_position(self):
        from reference_board import encode_image
        clipboard = self.isolated_copy_clipboard()
        board = self.board
        view = board.view
        viewport = view.viewport()
        source = QImage(55, 36, QImage.Format_ARGB32)
        source.fill(Qt.transparent)
        source.setPixelColor(9, 11, QColor(220, 170, 30, 87))
        png = encode_image(source)
        for fmt in ('image/png', 'application/x-qt-windows-mime;value="PNG"'):
            with self.subTest(fmt=fmt):
                mime = QMimeData()
                mime.setData(fmt, png)
                clipboard.setMimeData(mime)
                point = viewport.rect().center() + QPoint(23, 15)
                target = view.mapToScene(point)
                action = self._context_actions(point)['粘贴到这里']
                self.assertTrue(action.isEnabled())
                action.trigger()
                self.wait_imports()
                item, = board.image_items()
                self.assertEqual(item.pos(), target)
                self.assertEqual(QImage.fromData(board.assets[item.asset]), source)
                board.undo()
                target = view.mapToScene(point)
                enter = QDragEnterEvent(point, Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
                APP.sendEvent(viewport, enter)
                self.assertTrue(enter.isAccepted())
                drop = QDropEvent(QPointF(point), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
                APP.sendEvent(viewport, drop)
                self.assertTrue(drop.isAccepted())
                self.wait_imports()
                item, = board.image_items()
                self.assertEqual(item.pos(), target)
                self.assertEqual(QImage.fromData(board.assets[item.asset]), source)
                board.undo()
                self.assertEqual(board._queued_image_bytes, 0)

    def test_copy_as_path_in_menu_preserves_point_order_and_reports_missing_file(self):
        clipboard = self.isolated_copy_clipboard()
        paths = [self.base/'缺失.png', self.base/'头像 #1.PNG', self.base/'背景 2.png']
        for path, color in zip(paths[1:], ('blue', 'red')):
            self.assertTrue(self.image(color).save(str(path)))
        clipboard.mime.setText('\r\n'.join(f'"{p}"' for p in paths) + '\r\n')
        view = self.board.view
        point = view.viewport().rect().center() + QPoint(-80, 25)
        target = view.mapToScene(point)
        with patch.object(Path, 'stat', side_effect=AssertionError('打开菜单不应探测文件')):
            action = self._context_actions(point)['粘贴到这里']
            self.assertTrue(action.isEnabled())
        action.trigger()
        clipboard.setMimeData(QMimeData())
        self.wait_imports()
        items = self.board._ordered_layers()
        self.assertEqual([i.name for i in items], [p.name for p in paths[1:]])
        self.assertEqual([i.pos() for i in items], [target, target + QPointF(36, 36)])
        self.assertIn('1 张未加入', self.board.status.text())
        self.assertIn(paths[0].name, self.board.status.toolTip())

    def test_wheel_path_text_pastes_more_than_pin_limit_and_appends_to_original_group(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        paths = [self.base/f'图 {i}.png' for i in range(17)]
        for path in paths:
            self.assertTrue(self.image('cyan').save(str(path)))
        clipboard.mime.setText('\n'.join(map(str, paths)))
        APP.setActiveWindow(board)
        board.view.setFocus()
        QTest.keyClick(board.view, Qt.Key_V, Qt.ControlModifier)
        self.wait_imports()
        self.assertEqual([i.name for i in board._ordered_layers()], [p.name for p in paths])
        board.undo()
        self.assertEqual(len(board.image_items()), 16)
        board.select_all()
        self.assertTrue(board.group_selected('参考组'))
        group = board.selected_group_id()
        clipboard.mime.setText(str(paths[-1]))
        first = board._ordered_layers()[0]
        board.view.centerOn(first.sceneBoundingRect().center())
        actions = self._context_actions(board.view.mapFromScene(first.sceneBoundingRect().center()))
        if '分组操作' in actions:
            actions = {a.text().split('\t')[0]: a for a in actions['分组操作'].menu().actions()}
        actions['粘贴到此组'].trigger()
        board.scene.clearSelection()
        self.wait_imports()
        self.assertEqual(len(board.groups()[group]), 17)
        self.assertEqual(board._ordered_layers()[-1].name, paths[-1].name)

    def test_path_text_rejects_notes_and_prefers_real_clipboard_pixels(self):
        clipboard = self.isolated_copy_clipboard()
        point = self.board.view.viewport().rect().center()
        path = self.base / '本地图.png'
        self.assertTrue(self.image('red').save(str(path)))
        for text in ('相对.png', 'https://example.invalid/a.png', f'{path}\n备注', f'"{path}',
                     f'{path}\n{self.base}/备注.txt', f'"{path}" "{path}"', f'{path}:abc.png',
                     r'\\.\pipe\image.png', f'{path} https://example.invalid/a.png'):
            with self.subTest(text=text):
                clipboard.mime.setText(text)
                self.assertFalse(self._context_actions(point)['粘贴到这里'].isEnabled())
        clipboard.mime.setText(str(path))
        clipboard.mime.setImageData(self.image('blue'))
        self.board.paste()
        self.wait_imports()
        item, = self.board.image_items()
        self.assertEqual(QImage.fromData(self.board.assets[item.asset]).pixelColor(0, 0), QColor('blue'))

    def test_oversized_path_list_never_queues_image_reads(self):
        clipboard = self.isolated_copy_clipboard()
        path = self.base / '参考.png'
        clipboard.mime.setText(f'"{path}"\n' * 1001)
        point = self.board.view.viewport().rect().center()
        self.assertFalse(self._context_actions(point)['粘贴到这里'].isEnabled())
        with patch.object(self.board, 'add_files') as add_files:
            self.board.paste()
            add_files.assert_not_called()
        self.assertIn('1000', self.board.status.text())
        self.assertFalse(self.board._pending_imports)

    def test_paste_retry_clears_stale_import_error_without_dismissing_save_warning(self):
        board = self.board
        clipboard = self.isolated_copy_clipboard()
        board.status.set_save_problem('保存冲突，未覆盖')
        board.paste()
        self.assertIn('请复制', board.status.text())
        clipboard.mime.setImageData(self.image())
        board.paste()
        self.wait_imports()
        self.assertEqual(len(board.image_items()), 1)
        self.assertIn('未覆盖', board.status.text())
        board.status.set_save_problem()
        path = self.base/'重试.png'
        clipboard.setMimeData(QMimeData())
        clipboard.mime.setUrls([QUrl.fromLocalFile(str(path))])
        board.paste()
        self.wait_imports()
        self.assertIn(path.name, board.status.toolTip())
        self.assertTrue(self.image().save(str(path)))
        board.paste()
        self.assertIn('正在导入', board.status.text())
        self.wait_imports()
        self.assertEqual(len(board.image_items()), 2)
        self.assertIn('2 张', board.status.toolTip())
        self.assertNotIn(path.name, board.status.toolTip())

    def test_remote_url_alone_disables_paste_but_embedded_pixels_still_work(self):
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setUrls([QUrl('https://example.invalid/remote.png')])
        viewport = self.board.view.viewport()
        point = viewport.rect().center()
        self.assertFalse(self._context_actions(point)['粘贴到这里'].isEnabled())
        event = QDragEnterEvent(point, Qt.CopyAction, clipboard.mime, Qt.LeftButton, Qt.NoModifier)
        APP.sendEvent(viewport, event)
        self.assertFalse(event.isAccepted())
        clipboard.mime.setImageData(self.image('blue'))
        self.assertTrue(self._context_actions(point)['粘贴到这里'].isEnabled())

    def test_mixed_clipboard_keeps_png_alpha_and_can_fall_back_to_native_image(self):
        from reference_board import encode_image
        clipboard = self.isolated_copy_clipboard()
        image = QImage(14, 9, QImage.Format_ARGB32)
        image.fill(QColor(100, 200, 30, 73))
        data = encode_image(image)
        for raw, expected in ((data, image), (data[:24], self.image('blue'))):
            mime = QMimeData()
            mime.setImageData(self.image('blue'))
            mime.setData('image/png', raw)
            clipboard.setMimeData(mime)
            self.board.paste()
            clipboard.setMimeData(QMimeData())
            self.wait_imports()
            item, = self.board.image_items()
            self.assertEqual(QImage.fromData(self.board.assets[item.asset]).pixelColor(1, 1), expected.pixelColor(1, 1))
            self.assertEqual(self.board._queued_image_bytes, 0)
            self.board.undo()

    def test_invalid_native_image_does_not_block_valid_png(self):
        from reference_board import encode_image
        clipboard = self.isolated_copy_clipboard()
        image = self.image('green')
        clipboard.mime.setData('application/x-qt-image', b'not a native bitmap')
        clipboard.mime.setData('image/png', encode_image(image))
        self.board.paste()
        self.wait_imports()
        item, = self.board.image_items()
        self.assertEqual(QImage.fromData(self.board.assets[item.asset]).pixelColor(0, 0), image.pixelColor(0, 0))
        self.assertEqual(self.board._queued_image_bytes, 0)

    def test_raw_png_invalid_data_does_not_change_board_or_leave_pending_paste(self):
        clipboard = self.isolated_copy_clipboard()
        clipboard.mime.setData('image/png', b'not-png')
        self.board.paste()
        self.wait_imports()
        self.assertEqual(self.board.image_items(), [])
        self.assertIn('图片', self.board.status.text())
        self.assertEqual(self.board._queued_image_bytes, 0)
        self.assertEqual(self.board._pending_imports, [])

    def test_import_mime_urls_and_image(self):
        source = self.base/'image.png'
        self.image().save(str(source))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source)), QUrl('https://example.com/no-download.png')])
        self.board.import_mime(mime, QPointF(1, 2))
        mime = QMimeData()
        mime.setImageData(self.image('blue'))
        self.board.import_mime(mime)
        mime = QMimeData()
        mime.setUrls([QUrl('https://example.com/copied-image.png')])
        mime.setImageData(self.image('green'))
        clipboard = self.isolated_copy_clipboard()
        clipboard.setMimeData(mime)
        self.board.paste()
        self.wait_imports()
        self.assertCountEqual(
            [QImage.fromData(self.board.assets[item.asset]).pixelColor(0, 0).name() for item in self.board.image_items()],
            ['#ff0000', '#0000ff', '#008000'],
        )

    def test_fast_pan_and_rubber_band_end_at_release_without_creating_history(self):
        view = self.board.view
        viewport = view.viewport()
        item = self.board.add_image(self.image(), point=QPointF())
        self.board.scene.clearSelection()
        view.resetTransform()
        view.centerOn(item.body.center())
        index = self.board.stack.index()
        center = viewport.rect().center()
        for button in (Qt.MiddleButton, Qt.LeftButton):
            if button == Qt.LeftButton:
                QTest.keyPress(view, Qt.Key_Space)
            original = view.mapToScene(center)
            QTest.mousePress(viewport, button, pos=center)
            QTest.mouseRelease(viewport, button, pos=center + QPoint(18, 12))
            if button == Qt.LeftButton:
                QTest.keyRelease(view, Qt.Key_Space)
            self.assertEqual(original - view.mapToScene(center), QPointF(18, 12))
        QTest.mousePress(viewport, Qt.LeftButton, pos=view.mapFromScene(QPointF(-30, -25)))
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=view.mapFromScene(QPointF(190, 125)))
        self.assertTrue(item.isSelected())
        self.assertEqual(self.board.stack.index(), index)

    def test_zoomed_icon_body_can_move_and_handle_keeps_a_constant_screen_radius(self):
        from ui_theme import SF
        v = self.board.view
        vp = v.viewport()
        item = self.board.add_image(self.image().copy(0, 0, 16, 16), point=QPointF())
        for zoom, scale in ((8, 1), (1, 8), (2, 2)):
            with self.subTest(zoom=zoom, scale=scale):
                item.setScale(scale)
                v.resetTransform()
                v.scale(zoom, zoom)
                v.centerOn(item.mapToScene(item.body.center()))
                APP.processEvents()
                corner = v.mapFromScene(item.mapToScene(item.body.bottomRight()))
                shot = vp.grab().toImage()
                ratio = shot.devicePixelRatio()
                def blue(dx):
                    c = shot.pixelColor(round((corner.x()+dx)*ratio), round(corner.y()*ratio))
                    return c.blue() > 220 and c.red() < 75
                self.assertTrue(blue(2))
                self.assertFalse(blue(round(SF(8))))
                center = v.mapFromScene(item.mapToScene(item.body.center()))
                original = item.pos()
                QTest.mousePress(vp, Qt.LeftButton, pos=center)
                QTest.mouseRelease(vp, Qt.LeftButton, pos=center + QPoint(32, 16))
                self.assertEqual(item.pos() - original, QPointF(32 / zoom, 16 / zoom))
                self.assertAlmostEqual(item.scale(), scale)

    def test_small_resize_handle_hit_area_includes_outside_and_vertical_drag(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QMouseEvent
        view = self.board.view
        vp = view.viewport()
        self.board.add_image(self.image(), point=QPointF())
        view.resetTransform()
        view.scale(.25, .25)
        view.centerOn(80, 50)
        for offset, delta in ((QPoint(-4, -4), QPoint(20, 0)), (QPoint(3, 3), QPoint(0, 15))):
            with self.subTest(offset=offset):
                item, = self.board.image_items()
                item.setSelected(True)
                start = view.mapFromScene(item.mapToScene(item.body.bottomRight())) + offset
                APP.sendEvent(vp, QMouseEvent(QEvent.MouseMove, start, Qt.NoButton, Qt.NoButton, Qt.NoModifier))
                self.assertEqual(vp.cursor().shape(), Qt.SizeFDiagCursor)
                QTest.mousePress(vp, Qt.LeftButton, pos=start)
                QTest.mouseRelease(vp, Qt.LeftButton, pos=start + delta)
                self.assertEqual(item.pos(), QPointF())
                self.assertGreater(item.scale(), 1)
                self.assertEqual(item.group_id, '')
                self.board.stack.undo()
                self.assertEqual(self.board.image_items()[0].scale(), 1)

    def test_fast_resize_uses_release_distance_and_can_return_to_start(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QMouseEvent
        item = self.board.add_image(self.image(), point=QPointF())
        view = self.board.view
        view.resetTransform()
        view.centerOn(item.body.center())
        vp = view.viewport()
        start = view.mapFromScene(item.mapToScene(item.body.bottomRight()))
        index = self.board.stack.index()
        for dx in (0, 48):
            QTest.mousePress(vp, Qt.LeftButton, pos=start)
            APP.sendEvent(vp, QMouseEvent(QEvent.MouseMove, start + QPoint(12, 9), Qt.NoButton,
                                         Qt.LeftButton, Qt.NoModifier))
            QTest.mouseRelease(vp, Qt.LeftButton, pos=start + QPoint(dx, 0))
            self.assertAlmostEqual(item.scale(), 1 + dx / item.body.width())
            self.assertEqual(self.board.stack.index(), index + bool(dx))

    def test_notice_copy_then_paste_restores_latest_selection_and_resets_on_new(self):
        board = self.board
        self.isolated_copy_clipboard()
        board.add_image(self.image(), point=QPointF())
        with self.pending_copy():
            board.paste(point=QPointF(200, 0))
        board.scene.clearSelection()
        self.assertIn('已复制为图片', board.status.text())
        self.assertTrue(board.status.result_timer.isActive())
        board.status.result_timer.start(1)
        QTest.qWait(40)
        self.assertIn('2 张', board.status.text())
        self.assertIn('F 适应全部', board.status.toolTip())
        board.select_all()
        board.copy_selected()
        self.wait_copy()
        board._new_empty()
        self.assertFalse(board.status.result_timer.isActive())
        self.assertIn('0 张', board.status.text())

    def test_notice_batch_reports_all_failures_and_first_valid_file_uses_drop_point(self):
        board = self.board
        origin = QPointF(33, 72)
        good = self.base/'good.png'
        self.assertTrue(self.image().save(str(good)))
        broken = self.base/'broken.png'
        broken.write_bytes(b'invalid image')
        board.add_files([self.base/'missing.png', good, broken, good], point=origin)
        self.wait_imports()
        board.scene.clearSelection()
        self.assertIn('已加入 2 张', board.status.text())
        self.assertIn('2 张未加入', board.status.text())
        self.assertIn('missing.png', board.status.toolTip())
        self.assertIn('broken.png', board.status.toolTip())
        self.assertCountEqual([image.pos() for image in board.image_items()], [origin, origin + QPointF(36, 36)])

    def test_notice_conflict_survives_selection_and_returns_after_copy_until_saved(self):
        board = self.board
        self.isolated_copy_clipboard()
        path = self.base/'原画布.lumiref'
        board.add_image(self.image())
        board.save_to(path)
        path.write_bytes(b'external update')
        board.save()
        self.wait_imports()
        board.scene.clearSelection()
        self.assertIn('未覆盖', board.status.text())
        board.select_all()
        board.copy_selected()
        self.wait_copy()
        self.assertIn('已复制', board.status.text())
        self.assertIn('保存未完成', board.hud_title_lbl.text())
        board.status.result_timer.start(1)
        QTest.qWait(40)
        self.assertIn('未覆盖', board.status.text())
        self.assertIn(str(path), board.status.toolTip())
        board.save_async(self.base/'副本.lumiref')
        self.wait_imports()
        self.assertFalse(board.save_copy_button.isVisible())
        self.assertNotIn('保存未完成', board.hud_title_lbl.text())
        self.assertNotIn('未覆盖', board.status.text())
        self.assertEqual(path.read_bytes(), b'external update')

    def test_notice_quick_save_as_shows_last_destination(self):
        board = self.board
        board.add_image(self.image())
        for name in ('旧画布.lumiref', '新副本.lumiref'):
            board.save_async(self.base/name)
            self.wait_imports()
            self.assertIn(name, board.status.text())
            self.assertIn(str(self.base/name), board.status.toolTip())

    def test_notice_save_failure_fits_and_same_path_can_retry(self):
        board = self.board
        path = self.base/'画布.lumiref'
        board.add_image(self.image())
        board.save_to(path)
        board.setMinimumSize(300, 220)
        board.resize(400, 490)
        reason = 'disk busy '*12 + '\n详细原因'
        with patch('reference_board.save_document', side_effect=OSError(reason)):
            board.save()
            self.wait_imports()
        board.update_status()
        APP.processEvents()
        status = board.status
        self.assertIn('保存失败', status.text())
        self.assertLessEqual(status.fontMetrics().horizontalAdvance(status.text()), status.contentsRect().width())
        self.assertNotIn('\n', status.text())
        self.assertIn(reason.strip(), status.toolTip())
        self.assertTrue(board.save_copy_button.isVisible())
        with patch('reference_board.QFileDialog.getSaveFileName') as picker:
            board.save()
            self.assertIn('保存中', board.hud_title_lbl.text())
            self.wait_imports()
            picker.assert_not_called()
        self.assertNotIn('保存中', board.hud_title_lbl.text())
        self.assertIn('已保存', status.text())
        self.assertFalse(board.save_copy_button.isVisible())

    def test_compact_status_keeps_whole_shortcuts_and_preserves_save_warnings_on_resize(self):
        board = self.board
        board.add_image(self.image(), point=QPointF())
        board.setMinimumSize(280, 220)
        status = board.status
        for width in (1250, 570, 400, 320, 1050):
            board.resize(width, 490)
            APP.processEvents()
            self.assertLessEqual(status.fontMetrics().horizontalAdvance(status.text()), status.contentsRect().width())
            self.assertIn('方向键', status.text())
            self.assertIn('Shift', status.toolTip())
            self.assertNotIn('Ctrl+G', status.toolTip())
        board.add_image(self.image('blue'), point=QPointF(180, 0))
        board.select_all()
        self.assertIn('Ctrl+G', status.toolTip())
        board.group_selected('主题')
        self.assertIn('F2', status.toolTip())
        status.setText('保存冲突，未覆盖')
        status.setToolTip('请另存为副本')
        board.save_copy_button.show()
        board.resize(430, 480)
        APP.processEvents()
        self.assertEqual(status.text(), '保存冲突，未覆盖')
        self.assertEqual(status.toolTip(), '请另存为副本')

    def test_arrow_keys_nudge_selection_at_any_zoom_and_an_empty_board_still_pans(self):
        b = self.board
        v = b.view
        a = b.add_image(self.image(), point=QPointF())
        c = b.add_image(self.image('blue'), point=QPointF(180, 0))
        b.select_all()
        v.setFocus()
        v.resetTransform()
        v.scale(.5, .5)
        v.centerOn(160, 50)
        center = v.viewport().rect().center()
        origin = v.mapToScene(center)
        before = b.board_snapshot()
        QTest.keyClick(v, Qt.Key_Right)
        QTest.keyClick(v, Qt.Key_Up, Qt.ShiftModifier)
        self.assertEqual(a.pos(), QPointF(1, -10))
        self.assertEqual(c.pos(), QPointF(181, -10))
        self.assertEqual(v.mapToScene(center), origin)
        b.undo()
        self.assertEqual({i.pos().y() for i in b.image_items()}, {0})
        b.undo()
        self.assertEqual(b.board_snapshot(), before)
        self.assertEqual(len(b.selected_image_items()), 2)
        b.scene.clearSelection()
        QTest.keyClick(v, Qt.Key_Right)
        self.assertNotEqual(v.mapToScene(center), origin)
        self.assertEqual(b.board_snapshot(), before)

    def test_arrow_hold_is_one_edit_but_taps_and_imports_remain_separate(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QKeyEvent
        b = self.board
        v = b.view
        image = b.add_image(self.image(), point=QPointF())
        idx = b.stack.index()
        def repeat():
            APP.sendEvent(v, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, '', True, 1))
        QTest.keyClick(v, Qt.Key_Right)
        QTest.keyPress(v, Qt.Key_Right)
        for _ in range(7):
            repeat()
        self.assertEqual(image.pos(), QPointF(9, 0))
        self.assertEqual(b.stack.index(), idx + 2)
        new = b.add_image(self.image('green'), point=QPointF(260, 40))
        repeat()
        QTest.keyRelease(v, Qt.Key_Right)
        self.assertEqual(new.pos(), QPointF(260, 40))
        b.undo()
        self.assertEqual(b.selected_image_items()[0].pos(), QPointF(9, 0))
        b.undo()
        self.assertEqual(b.selected_image_items()[0].pos(), QPointF(1, 0))
        b.redo()
        self.assertEqual(b.selected_image_items()[0].pos(), QPointF(9, 0))

    def test_nudge_speed_changes_while_held_without_merging_across_save(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QKeyEvent
        board = self.board
        v = board.view
        item = board.add_image(self.image(), point=QPointF())
        index = board.stack.index()
        QTest.keyPress(v, Qt.Key_Right)
        APP.sendEvent(v, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.ShiftModifier, '', True, 1))
        self.assertEqual(item.pos(), QPointF(11, 0))
        self.assertEqual(board.stack.index(), index + 1)
        board.save_to(self.base / '微调途中.lumiref')
        APP.sendEvent(v, QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier, '', True, 1))
        QTest.keyRelease(v, Qt.Key_Right)
        self.assertEqual(item.pos(), QPointF(12, 0))
        self.assertFalse(board.stack.isClean())
        board.undo()
        self.assertEqual(item.pos(), QPointF(11, 0))
        self.assertTrue(board.stack.isClean())
        board.undo()
        self.assertEqual(item.pos(), QPointF())

    def test_undo_and_redo_restore_the_edited_selection_including_after_delete(self):
        b = self.board
        v = b.view
        left = b.add_image(self.image(), point=QPointF())
        right = b.add_image(self.image('green'), point=QPointF(230, 0))
        b.select_all()
        chosen = {left.uid, right.uid}
        start = v.mapFromScene(left.mapToScene(left.body.center()))
        QTest.mousePress(v.viewport(), Qt.LeftButton, pos=start)
        QTest.mouseRelease(v.viewport(), Qt.LeftButton, pos=start + QPoint(25, 10))
        for operation in (b.undo, b.redo):
            b.scene.clearSelection()
            operation()
            self.assertEqual({i.uid for i in b.scene.selectedItems()}, chosen)
        b.delete_selected()
        self.assertFalse(b.image_items())
        b.undo()
        self.assertEqual({i.uid for i in b.scene.selectedItems()}, chosen)
        b.redo()
        self.assertFalse(b.scene.selectedItems())

    def test_arrow_keys_respect_text_cursor_and_do_not_interrupt_a_drag(self):
        b = self.board
        v = b.view
        image = b.add_image(self.image(), point=QPointF())
        idx = b.stack.index()
        b.begin_new_text_annotation(QPoint(20, 30), QPointF(10, 10))
        editor = b.text_editor.editor
        editor.setPlainText('图层编号')
        QTest.keyClick(editor, Qt.Key_Right)
        QTest.keyClick(editor, Qt.Key_Right, Qt.ShiftModifier)
        self.assertEqual(editor.textCursor().selectedText(), '层')
        self.assertEqual(image.pos(), QPointF())
        b.text_editor.cancel()
        v.resetTransform()
        v.centerOn(image.body.center())
        start = v.mapFromScene(image.body.center())
        QTest.mousePress(v.viewport(), Qt.LeftButton, pos=start)
        QTest.keyClick(v, Qt.Key_Right)
        QTest.mouseRelease(v.viewport(), Qt.LeftButton, pos=start + QPoint(20, 10))
        self.assertEqual(image.pos(), QPointF(20, 10))
        self.assertEqual(b.stack.index(), idx + 1)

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

    def test_reopening_keeps_same_center_pixel_at_fractional_zoom(self):
        board = self.board
        board._finish_entrance_motion()
        board.add_image(self.image())
        path = self.base / 'center.lumiref'
        for w, h in ((754, 470), (755, 471), (754, 471), (755, 470)):
            board.resize(w, h)
            APP.processEvents()
            for zoom, x, y in ((.675, 419.5, 127.5), (.41, -380.5, 1250.25)):
                board.view.resetTransform()
                board.view.scale(zoom, zoom)
                board.view.centerOn(x, y)
                expected = board.document()['view']
                for _ in range(3):
                    board.save_to(path)
                    board.load_path(path)
                    APP.processEvents()
                    self.assertEqual(board.document()['view'], expected)

    def test_session_restores_window_before_first_show_without_sharing_layout(self):
        board = self.board
        board.config = ConfigManager(str(self.base / 'config'))
        board._finish_entrance_motion()
        board.add_image(self.image())
        board.top_button.setChecked(False)
        board.toggle_top(False)
        board.setGeometry(28, 38, 734, 474)
        APP.processEvents()
        normal = board.geometry()
        board.save_to(self.base / 'shared.lumiref')
        board.toggle_maximized()
        APP.processEvents()
        board.view.scale(.675, .675)
        board.view.centerOn(420.5, 127.75)
        expected = board.document()['view']
        board.minimize_to_taskbar()
        saved, failed = Mock(), Mock()
        board.flush_session(saved, failed)
        self.wait_imports()
        saved.assert_called_once()
        failed.assert_not_called()
        restored = ReferenceBoard(board.session_path, config=ConfigManager(str(self.base / 'config')))
        self.addCleanup(self.cleanup_compact_board, restored)
        restored.setAttribute(Qt.WA_DontShowOnScreen)
        self.assertFalse(restored.isVisible())
        restored.ensure_loaded()
        restored.show()
        self.assertTrue(restored.isMaximized())
        self.assertFalse(restored.isMinimized())
        deadline = time.monotonic() + 5
        while restored.import_jobs.busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(restored.import_jobs.busy)
        self.assertEqual(restored.document()['view'], expected)
        self.assertFalse(restored.top_button.isChecked())
        restored.toggle_maximized()
        APP.processEvents()
        self.assertEqual(restored.geometry(), normal)
        restored.resize(758, 488)
        current = restored.geometry()
        restored.load_path(self.base / 'shared.lumiref')
        self.assertEqual(restored.geometry(), current)
        self.assertEqual(set(load_document(self.base / 'shared.lumiref')[0]),
                         {'version', 'items', 'view', 'always_on_top'})

    def test_close_remembers_normal_window_even_when_entrance_is_interrupted(self):
        config = ConfigManager(str(self.base / 'config'))
        board = self.board
        board.config = config
        board._finish_entrance_motion()
        board.hide()
        board.setGeometry(35, 45, 723, 469)
        board.show()
        target = QRect(board._lumipin_target_pos, board.size())
        board.done(0)
        self.wait_imports()
        restored = ReferenceBoard(self.base / 'empty.lumiref', config=config)
        self.addCleanup(self.cleanup_compact_board, restored)
        restored.setAttribute(Qt.WA_DontShowOnScreen)
        restored.show()
        APP.processEvents()
        self.assertFalse(restored.isMaximized())
        self.assertEqual(restored.geometry(), target)

    def test_restore_window_ignores_invalid_data_and_clamps_missing_display(self):
        config = ConfigManager(str(self.base / 'config'))
        for rect in (None, [1, 2], [True, 45, 720, 460], [0, 0, 10**20, 450],
                     [43000, -15000, 725, 468]):
            config.set('ReferenceBoard.Window', {'normal': rect, 'maximized': False}, auto_save=False)
            restored = ReferenceBoard(self.base / 'new.lumiref', config=config)
            self.addCleanup(self.cleanup_compact_board, restored)
            restored.setAttribute(Qt.WA_DontShowOnScreen)
            restored.show()
            restored._finish_entrance_motion()
            area = restored.screen().availableGeometry()
            self.assertTrue(area.contains(restored.geometry()))
            self.assertFalse(restored.isMaximized())
            if rect and rect[0] == 43000:
                self.assertLessEqual((area.center() - restored.geometry().center()).manhattanLength(), 2)
                self.assertEqual(restored.width(), max(725, restored.minimumWidth()))
            restored.hide()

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
        # 大窗口适应小图时可能已经达到 8 倍上限；从 1 倍验证普通滚轮仍可继续放大。
        self.board.view.resetTransform()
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
