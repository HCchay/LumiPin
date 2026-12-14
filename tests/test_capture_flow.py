"""截图识字真实 Qt 交互链；隔离历史和 OCR 工作，不抓取用户屏幕。"""
import ctypes
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import main  # 先加载 ONNX，再加载 Qt DLL。
from PyQt5.QtCore import Qt, QRect, QRectF, QPoint, QPointF, QTimer, QMimeData, QUrl, QEvent
from PyQt5.QtGui import QContextMenuEvent, QImage, QColor, QInputMethodEvent, QKeyEvent, QWheelEvent, QMouseEvent, QTransform
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtTest import QTest
from annotation_canvas import AnnotationItem
from capture_overlay import CaptureOverlay
from config_manager import ConfigManager
from pin_window import OcrResultDialog, PinWindow
from pro_features import RecognitionEngine, TranslateDialog
from vision_engine import qimage_to_pil
import actions_bar

APP = QApplication.instance() or QApplication([])
# setUp 会把预热入口换成桩；先保存真实函数，供专门的测试调用。
REAL_PREWARM_OCR_WORKER = actions_bar.prewarm_ocr_worker


def wait_until(predicate):
    deadline = time.monotonic() + 4
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate(), '异步结果超时'


class CaptureFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.image = QImage(640, 400, QImage.Format_RGB32)
        self.image.fill(QColor('white'))
        self.windows = []
        self.dialogs = []
        self.detector = SimpleNamespace(get_region_at=lambda *a, **k: (QRect(20, 20, 200, 100), '测试窗口'))
        self.enterContext(patch('capture_overlay.set_window_virtual_geometry'))
        # 预热会真的拉起 OCR 工作进程，测试中统一替换为桩。
        self.prewarm = self.enterContext(patch('capture_overlay.prewarm_ocr_worker'))
        self.button_prewarm = self.enterContext(patch('actions_bar.prewarm_ocr_worker'))
        self.controller = main.LumiPinController.__new__(main.LumiPinController)
        self.controller.config = self.config
        self.controller.dock = QWidget()
        self.controller.active_overlay = None
        self.controller._capture_transition_pending = False
        self.controller._should_restore_dock = False
        self.controller.search = SimpleNamespace(hide_for_capture=Mock(), restore_after_capture=Mock())
        self.controller.hud_toast = SimpleNamespace(show_toast=Mock())
        def show_result(dialog):
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            self.dialogs.append(dialog)
            dialog.show()
            return 0
        present_result = self.controller._show_capture_result

        def show_capture_result(dialog, rect):
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            self.dialogs.append(dialog)
            present_result(dialog, rect)
            dialog.setAttribute(Qt.WA_DeleteOnClose, False)

        self.enterContext(patch.object(self.controller, '_show_capture_result', side_effect=show_capture_result))
        self.enterContext(patch.object(OcrResultDialog, 'exec_', new=show_result))
        self.enterContext(patch.object(TranslateDialog, 'exec_', new=show_result))

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.reject()
            dialog.task._pool.shutdown(wait=True)
            dialog.deleteLater()
        for overlay in self.windows:
            overlay.close()
            overlay.deleteLater()
        self.controller.dock.deleteLater()
        APP.processEvents()
        self.config.history_store.close()
        self.tmp.cleanup()

    def overlay(self, auto_ocr=True, connect=False, auto_translate=False, auto_reference=False, auto_ai=False):
        overlay = CaptureOverlay(self.image, QRect(0, 0, 640, 400), self.detector, self.config, auto_ocr=auto_ocr, auto_translate=auto_translate, auto_reference=auto_reference, auto_ai=auto_ai)
        overlay.setAttribute(Qt.WA_DontShowOnScreen)
        self.windows.append(overlay)
        if connect:
            overlay.captureCompleted.connect(self.controller._on_capture_completed)
        overlay.show()
        return overlay

    def drag(self, overlay, start=QPoint(30, 40), end=QPoint(220, 140)):
        QTest.mousePress(overlay, Qt.LeftButton, pos=start)
        QTest.mouseMove(overlay, end)
        QTest.mouseRelease(overlay, Qt.LeftButton, pos=end)

    def test_delete_and_eraser_are_undoable_in_screenshot_and_pin(self):
        overlay = self.overlay(auto_ocr=False)
        overlay.state = overlay.STATE_LOCKED
        overlay.selection_rect = QRect(20, 20, 500, 300)
        with patch.object(PinWindow, "show"):
            pin = PinWindow(self.image, QPoint(20, 20), self.config)
        self.windows.append(pin)

        for view, start, finish in (
            (overlay, overlay._start_drawing_annotation, overlay._finish_drawing_annotation),
            (pin, pin._start_annotation_at, pin._finish_annotation_at),
        ):
            with self.subTest(window=type(view).__name__):
                view.current_tool = "rect"
                for x in (40, 140, 240):
                    start(QPointF(x, 40))
                    finish(QPointF(x+50, 90))
                original = list(view.annotations)
                view.selected_annotation = original[1]
                QTest.keyClick(view, Qt.Key_Delete)
                self.assertEqual(view.annotations, [original[0], original[2]])
                QTest.keyClick(view, Qt.Key_Z, Qt.ControlModifier)
                self.assertEqual(view.annotations, original)
                QTest.keyClick(view, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
                self.assertEqual(view.annotations, [original[0], original[2]])
                QTest.keyClick(view, Qt.Key_Z, Qt.ControlModifier)
                view.current_tool = "eraser"
                start(QPointF(240, 40))
                self.assertEqual(view.annotations, original[:2])
                QTest.keyClick(view, Qt.Key_Z, Qt.ControlModifier)
                self.assertEqual(view.annotations, original)
                QTest.keyClick(view, Qt.Key_Y, Qt.ControlModifier)
                self.assertEqual(view.annotations, original[:2])

    def test_new_capture_region_cannot_redo_old_markup(self):
        overlay = self.overlay(auto_ocr=False)
        overlay.state = overlay.STATE_LOCKED
        overlay.selection_rect = QRect(20, 20, 260, 140)
        overlay.current_tool = "rect"
        overlay._start_drawing_annotation(QPointF(40, 40))
        overlay._finish_drawing_annotation(QPointF(80, 90))
        QTest.keyClick(overlay, Qt.Key_Z, Qt.ControlModifier)
        overlay.current_tool = ""
        self.drag(overlay, QPoint(380, 190), QPoint(550, 300))
        self.assertEqual(overlay.state, overlay.STATE_LOCKED)
        self.assertGreater(overlay.selection_rect.x(), 300)
        QTest.keyClick(overlay, Qt.Key_Y, Qt.ControlModifier)
        self.assertFalse(overlay.annotations)

    def test_pin_explorer_files_and_quoted_paths_fit_cursor_screen_with_original_pixels(self):
        root = Path(self.tmp.name)
        paths = [root / '角色 #1.PNG', root / '背景 02.png', root / '卡片.png', root / '横条.png']
        originals = []
        for path, (w, h) in zip(paths, [(1200, 600), (350, 800), (140, 140), (3200, 48)]):
            original = QImage(w, h, QImage.Format_ARGB32)
            original.fill(QColor(200, 120, 30, 77))
            self.assertTrue(original.save(str(path)))
            originals.append(original)
        area = QRect(-1024, -100, 1024, 710)
        controller = self.controller
        controller.pin_windows = []
        self.addCleanup(controller.close_all_pins)
        controller.restore_last_history_pin = Mock(return_value=True)
        clipboard = self.enterContext(patch.object(QApplication, 'clipboard')).return_value
        self.enterContext(patch.object(PinWindow, 'show'))
        self.enterContext(patch.object(main.QCursor, 'pos', return_value=area.bottomRight()))
        self.enterContext(patch('main.get_monitor_rect_at', return_value=area))
        for selected, quoted in ((paths[:1], False), (paths, False), (paths, True)):
            with self.subTest(count=len(selected), quoted=quoted):
                controller.close_all_pins()
                mime = QMimeData()
                if quoted:
                    mime.setText('\r\n'.join(f'"{p}"' for p in selected))
                else:
                    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in selected])
                clipboard.mimeData.return_value = mime
                clipboard.text.return_value = mime.text()
                controller.pin_from_clipboard()
                if getattr(controller, '_pin_jobs', None):
                    wait_until(lambda: not controller._pin_jobs.busy)
                pins = controller.pin_windows
                self.assertEqual([p.source_path for p in pins], list(map(str, selected)))
                for i, pin in enumerate(pins):
                    self.assertEqual(pin.render_flattened_qimage(), originals[i])
                    self.assertTrue(area.contains(pin.geometry()), pin.geometry())
                    self.assertTrue(all(not pin.geometry().intersects(other.geometry()) for other in pins[:i]))
                    size = pin._content_size()
                    self.assertEqual(size.height(), round(originals[i].height() * pin.scale_factor))
                    self.assertEqual(size.width(), round(originals[i].width() * pin.scale_factor))
        controller.restore_last_history_pin.assert_not_called()

    def test_pin_unreadable_file_in_batch_never_opens_half_a_batch_or_history(self):
        root = Path(self.tmp.name)
        first, bad = root/'一.png', root/'二.png'
        self.assertTrue(self.image.save(str(first)))
        bad.write_bytes(b'broken')
        m = QMimeData()
        m.setUrls([QUrl.fromLocalFile(str(p)) for p in (first, bad)])
        cb = self.enterContext(patch.object(QApplication, 'clipboard')).return_value
        cb.mimeData.return_value = m
        cb.text.return_value = ''
        self.controller.pin_windows = []
        self.addCleanup(self.controller.close_all_pins)
        self.controller.restore_last_history_pin = Mock(return_value=True)
        with patch.object(PinWindow, 'show'):
            self.controller.pin_from_clipboard()
            self.controller.restore_last_history_pin.assert_not_called()
            wait_until(lambda: self.controller.hud_toast.show_toast.called)
        self.assertIn(bad.name, self.controller.hud_toast.show_toast.call_args.args[1])
        self.assertFalse(self.controller.pin_windows)

    def test_pin_text_color_and_non_file_urls_never_probe_disk_or_use_history(self):
        self.controller.pin_windows = []
        self.controller.restore_last_history_pin = Mock(return_value=True)
        self.addCleanup(self.controller.close_all_pins)
        cb = self.enterContext(patch.object(QApplication, 'clipboard')).return_value
        for text in ('#2563EB', '普通文字\n第二行', 'https://example.invalid/test.png'):
            mime = QMimeData()
            mime.setText(text)
            cb.mimeData.return_value = mime
            cb.text.return_value = text
            with patch.object(PinWindow, 'show'), patch('os.path.isfile', side_effect=AssertionError('不访问文件')):
                self.controller.pin_from_clipboard()
            self.assertEqual(self.controller.pin_windows[-1].raw_text, text)
        self.assertEqual(len(self.controller.pin_windows), 3)
        self.controller.restore_last_history_pin.assert_not_called()

    def test_pin_png_keeps_full_size_and_alpha_over_native_bitmap(self):
        from reference_board import encode_image
        source = QImage(371, 178, QImage.Format_ARGB32)
        source.fill(Qt.transparent)
        source.setPixelColor(9, 7, QColor(100, 210, 90, 77))
        data = encode_image(source)
        bitmap = source.convertToFormat(QImage.Format_RGB32)
        controller = self.controller
        controller.create_pin_window = Mock()
        controller.restore_last_history_pin = Mock(return_value=True)
        clipboard = self.enterContext(patch.object(QApplication, 'clipboard')).return_value
        clipboard.text.return_value = ''
        for fmt, native, raw, expected in (
            ('image/png', QImage(), data, source),
            ('application/x-qt-windows-mime;value="PNG"', bitmap, data, source),
            ('image/png', bitmap, data[:24], bitmap),
            (None, bitmap, None, bitmap),
        ):
            with self.subTest(fmt=fmt, native=not native.isNull()):
                mime = QMimeData()
                if fmt:
                    mime.setData(fmt, raw)
                if not native.isNull():
                    mime.setImageData(native)
                clipboard.mimeData.return_value = mime
                clipboard.image.return_value = native
                controller.create_pin_window.reset_mock()
                controller.restore_last_history_pin.reset_mock()
                controller.pin_from_clipboard()
                controller.restore_last_history_pin.assert_not_called()
                wait_until(lambda: controller.create_pin_window.called)
                self.assertEqual(controller.create_pin_window.call_args.args[0], expected)
        controller.hud_toast.show_toast.assert_not_called()

    def test_pin_bad_png_does_not_restore_unrelated_history(self):
        mime = QMimeData()
        mime.setData('image/png', b'not a png')
        clipboard = self.enterContext(patch.object(QApplication, 'clipboard')).return_value
        clipboard.mimeData.return_value = mime
        clipboard.text.return_value = ''
        self.controller.restore_last_history_pin = Mock(return_value=True)
        self.controller.create_pin_window = Mock()
        self.controller.pin_from_clipboard()
        self.controller.restore_last_history_pin.assert_not_called()
        self.controller.hud_toast.show_toast.assert_called_once()
        self.controller.create_pin_window.assert_not_called()

    def test_pin_png_queue_keeps_trigger_order_and_close_cancels_pending_images(self):
        from reference_board import encode_image
        controller = self.controller
        controller.pin_windows = []
        controller.create_pin_window = Mock()
        clipboard = self.enterContext(patch.object(QApplication, "clipboard")).return_value
        mime = QMimeData()
        clipboard.mimeData.return_value = mime
        frames = []
        for color in ('red', 'blue', 'green'):
            image = QImage(40, 24, QImage.Format_ARGB32)
            image.fill(QColor(color))
            frames.append(image)
        started, release = threading.Event(), threading.Event()
        from clipboard_images import decode_pin_png as decode

        def blocked(data, fallback):
            started.set()
            if not release.wait(2):
                raise TimeoutError('未释放贴图解码')
            return decode(data, fallback)

        with patch('clipboard_images.decode_pin_png', side_effect=blocked), \
                patch.object(main.QCursor, 'pos', side_effect=[QPoint(x, 100) for x in (10, 30, 50, 70)]):
            try:
                for frame in frames[:2]:
                    mime.setData('image/png', encode_image(frame))
                    controller.pin_from_clipboard()
                self.assertTrue(started.wait(1))
                mime.clear()
                mime.setImageData(frames[2])
                clipboard.image.return_value = frames[2]
                controller.pin_from_clipboard()
                controller.create_pin_window.assert_not_called()
                release.set()
                wait_until(lambda: controller.create_pin_window.call_count == 3)
                pins = controller.create_pin_window.call_args_list
                self.assertEqual([pin.args[0] for pin in pins], frames)
                self.assertEqual([pin.args[1].x() - pins[0].args[1].x() for pin in pins], [0, 20, 40])
                self.assertEqual(controller._pin_pending_bytes, 0)

                started.clear()
                release.clear()
                mime.setData('image/png', encode_image(frames[0]))
                controller.pin_from_clipboard()
                self.assertTrue(started.wait(1))
                future = controller._pin_jobs.task.future
                controller.close_all_pins()
                release.set()
                future.result(timeout=2)
                APP.processEvents()
                self.assertEqual(controller.create_pin_window.call_count, 3)
                self.assertEqual(controller._pin_pending_bytes, 0)
                controller.hud_toast.show_toast.assert_not_called()
            finally:
                release.set()
                controller.close_all_pins()

    def test_pin_gray_copy_and_send_preserve_alpha_after_mirroring(self):
        source = QImage(41, 23, QImage.Format_ARGB32)
        source.fill(Qt.transparent)
        source.setPixelColor(3, 4, QColor(230, 50, 80, 77))
        source.setPixelColor(4, 4, QColor(70, 110, 170))
        with patch.object(PinWindow, 'show'):
            pin = PinWindow(source, QPoint(20, 20), self.config)
        self.windows.append(pin)
        pin.mirror_h = True
        QTest.keyClick(pin, Qt.Key_G)
        with patch.object(QApplication, 'clipboard') as clipboard:
            QTest.keyClick(pin, Qt.Key_C, Qt.ControlModifier)
            image = clipboard.return_value.setImage.call_args.args[0]
        self.assertEqual(image.size(), source.size())
        self.assertEqual([image.pixelColor(x, 4).alpha() for x in (0, 37, 36)], [0, 77, 255])
        color = image.pixelColor(37, 4)
        self.assertEqual(color.red(), color.green())
        self.assertEqual(color.green(), color.blue())
        self.assertGreater(color.red(), 80)
        self.assertEqual(pin.render_flattened_qimage(), image)
        QTest.keyClick(pin, Qt.Key_G)
        self.assertEqual(pin.render_flattened_qimage(), source.mirrored(True, False))

    def test_pin_context_menu_can_send_image_to_reference_board(self):
        with patch.object(PinWindow, "show"):
            pin = PinWindow(self.image, QPoint(20, 20), self.config)
        self.windows.append(pin)
        pin.reference_handler = Mock()

        menu_type = actions_bar.MacVectorMenu
        original_init = menu_type.__init__
        original_show = menu_type.showEvent
        effects_at_popup = []
        first_action_rects = []

        def init_hidden(menu, *args, **kwargs):
            original_init(menu, *args, **kwargs)
            menu.setAttribute(Qt.WA_DontShowOnScreen)
            menu.aboutToShow.connect(lambda: effects_at_popup.append(APP.isEffectEnabled(Qt.UI_AnimateMenu)))
            timeout.timeout.connect(menu.close)

        def show_and_select(menu, event):
            original_show(menu, event)
            action = next(action for action in menu.actions() if action.text() == "加入参考画布")
            rect = menu.actionGeometry(action)
            first_action_rects.append((menu.windowOpacity(), not rect.isEmpty() and menu.rect().contains(rect)))
            QTimer.singleShot(0, lambda: QTest.mouseClick(menu, Qt.LeftButton, pos=rect.center()))

        timeout = QTimer()
        timeout.setSingleShot(True)
        general = APP.isEffectEnabled(Qt.UI_General)
        APP.setEffectEnabled(Qt.UI_General, True)
        animate_menu = APP.isEffectEnabled(Qt.UI_AnimateMenu)
        APP.setEffectEnabled(Qt.UI_AnimateMenu, True)
        try:
            with patch.object(menu_type, '__init__', new=init_hidden), \
                    patch.object(menu_type, 'showEvent', new=show_and_select):
                local = QPoint(25, 25)
                timeout.start(1000)
                pin.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Mouse, local, pin.mapToGlobal(local)))
            self.assertTrue(APP.isEffectEnabled(Qt.UI_AnimateMenu))
        finally:
            timeout.stop()
            APP.setEffectEnabled(Qt.UI_AnimateMenu, animate_menu)
            APP.setEffectEnabled(Qt.UI_General, general)

        self.assertEqual(effects_at_popup, [False])
        self.assertEqual(first_action_rects, [(1.0, True)])
        pin.reference_handler.assert_called_once()
        self.assertEqual(pin.reference_handler.call_args.args[0].size(), self.image.size())

    def test_menu_uses_clicked_screen_even_when_windows_still_reports_primary(self):
        menu = main.MacVectorMenu(animate=False)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        actions = [menu.add_vector_action(f'操作 {i}') for i in range(6)]
        full = APP.primaryScreen().availableGeometry()
        split = full.center().x()
        left = full.adjusted(0, 0, split - full.right(), 0)
        right = full.adjusted(split + 1 - full.left(), 0, 0, 0)
        work = QRect(right)
        work.setHeight(menu.sizeHint().height() - menu.actionGeometry(actions[-1]).height())
        primary = SimpleNamespace(geometry=lambda: left, availableGeometry=lambda: left)
        secondary = SimpleNamespace(geometry=lambda: right, availableGeometry=lambda: work)
        target = work.bottomRight() - QPoint(8, 8)
        frames = []

        def inspect():
            frames.append((menu.geometry(), menu.rect().contains(menu.actionGeometry(actions[-1]))))
            menu.close()

        try:
            with patch.object(menu, 'screen', return_value=primary), \
                    patch.object(QApplication, 'screenAt', side_effect=lambda p: secondary if right.contains(p) else primary):
                QTimer.singleShot(0, inspect)
                menu.exec_(target)
                menu.popup(target)
                inspect()
                # Qt 内部弹出的子菜单没有经过 Python 的 exec_ 或 popup。
                menu.move(work.topLeft())
                menu.show()
                self.assertTrue(right.contains(menu.geometry()))
                menu.close()
                menu.popup(left.center())
                self.assertTrue(left.contains(menu.geometry()))
            self.assertEqual(len(frames), 2)
            for geometry, reachable in frames:
                self.assertTrue(work.contains(geometry))
                self.assertTrue(reachable)
        finally:
            menu.close()
            menu.deleteLater()

    def test_menu_recovers_native_size_overwritten_during_edge_reposition(self):
        menu = main.MacVectorMenu(animate=False)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        actions = [menu.add_vector_action(f'操作 {i}') for i in range(4)]
        work = APP.primaryScreen().availableGeometry()
        expected = menu.sizeHint()
        menu.resize(expected)
        menu.move(work.bottomRight() - QPoint(12, 12))
        original_move = menu.move

        def move_with_native_resize(*args):
            # Windows 在副屏上首次避开任务栏时会同步回写尚未显示的 HWND 的初始尺寸。
            original_move(*args)
            menu.resize(100, 30)

        try:
            with patch.object(menu, 'move', side_effect=move_with_native_resize):
                menu.show()
            self.assertEqual(menu.size(), expected)
            self.assertTrue(work.contains(menu.geometry()))
            self.assertTrue(menu.rect().contains(menu.actionGeometry(actions[-1])))
        finally:
            menu.close()
            menu.deleteLater()

    def test_menu_fits_above_taskbar_and_reuses_full_spacing_on_next_open(self):
        menu = main.MacVectorMenu(animate=False)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        first = menu.add_vector_action('添加图片到组…', 'image_add')
        menu.add_vector_action('截图加入此组', 'capture')
        menu.addSeparator()
        menu.add_vector_action('重命名分组…\tF2', 'text')
        menu.add_vector_action('整理组内图片', 'table')
        last = menu.add_vector_action('解散组\tCtrl+Shift+G', 'ungroup')
        menu.add_vector_action('隐藏操作').setVisible(False)
        clicked = Mock()
        last.triggered.connect(clicked)
        full = APP.primaryScreen().geometry()
        hint = menu.sizeHint()
        row = menu.actionGeometry(first).height()
        work = QRect(0, 0, full.width(), hint.height() - row)
        screen = SimpleNamespace(geometry=lambda: full, availableGeometry=lambda: work)
        try:
            with patch.object(menu, 'screen', return_value=screen):
                menu.popup(work.bottomRight() - QPoint(1, 1))
                self.assertTrue(work.contains(menu.geometry()))
                rect = menu.actionGeometry(last)
                self.assertTrue(menu.rect().contains(rect))
                self.assertLess(menu.actionGeometry(first).height(), row)
                QTest.mouseClick(menu, Qt.LeftButton, pos=rect.center())
                clicked.assert_called_once()
            # 即使没有任务栏，菜单只比整屏高一点时也不能把末项画进下方阴影。
            small = QRect(0, 0, full.width(), hint.height() - actions_bar.S(10))
            with patch.object(menu, 'screen', return_value=SimpleNamespace(
                    geometry=lambda: small, availableGeometry=lambda: small)):
                menu.popup(small.topLeft())
                self.assertTrue(small.contains(menu.geometry()))
                self.assertLess(menu.actionGeometry(last).bottom(), menu.height() - actions_bar.S(10))
                menu.close()
            menu.popup(full.center())
            self.assertEqual(menu.actionGeometry(first).height(), row)
            self.assertEqual(menu.sizeHint(), hint)
        finally:
            menu.close()
            menu.deleteLater()

    def test_menu_scrolls_when_only_work_area_is_too_short_for_compact_rows(self):
        menu = main.MacVectorMenu(animate=False)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        actions = [menu.add_vector_action(f'操作 {i}') for i in range(7)]
        full = APP.primaryScreen().geometry()
        work = QRect(0, 0, full.width(), menu.sizeHint().height() // 2)
        screen = SimpleNamespace(geometry=lambda: full, availableGeometry=lambda: work)
        try:
            with patch.object(menu, 'screen', return_value=screen):
                menu.popup(work.center())
                self.assertTrue(work.contains(menu.geometry()))
                self.assertFalse(menu.rect().contains(menu.actionGeometry(actions[-1])))
                QTest.keyClick(menu, Qt.Key_End)
                self.assertEqual(menu.activeAction(), actions[-1])
                self.assertTrue(menu.rect().contains(menu.actionGeometry(actions[-1])))
                QTest.keyClick(menu, Qt.Key_Home)
                self.assertTrue(menu.rect().contains(menu.actionGeometry(actions[0])))
        finally:
            menu.close()
            menu.deleteLater()

    def test_long_menu_scrolls_to_the_last_action_and_clicks_it(self):
        menu = main.MacVectorMenu(animate=False)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        screen = APP.primaryScreen().availableGeometry()
        actions = [menu.add_vector_action(f"文件操作 {index + 1}", "copy")
                   for index in range(screen.height() // 20 + 5)]
        last = actions[-1]
        try:
            menu.popup(screen.topLeft())
            APP.processEvents()
            self.assertTrue(menu.isVisible())
            self.assertEqual(len({menu.actionGeometry(action).x() for action in actions}), 1)
            self.assertFalse(menu.rect().contains(menu.actionGeometry(last)))
            with patch.object(actions_bar, 'draw_aligned_text') as draw_text:
                menu.grab()
            self.assertNotIn(last.text(), [call.args[2] for call in draw_text.call_args_list])

            center = menu.rect().center()
            for _ in actions:
                event = QWheelEvent(QPointF(center), QPointF(menu.mapToGlobal(center)),
                                    QPoint(), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
                APP.sendEvent(menu, event)
            rect = menu.actionGeometry(last)
            self.assertTrue(menu.rect().contains(rect))
            self.assertTrue(screen.contains(menu.mapToGlobal(rect.center())))
            with patch.object(actions_bar, 'draw_aligned_text') as draw_text:
                menu.grab()
            drawn_rect = next(call.args[1] for call in draw_text.call_args_list if call.args[2] == last.text())
            self.assertTrue(QRectF(rect).contains(drawn_rect))

            triggered = Mock()
            last.triggered.connect(triggered)
            QTest.mouseClick(menu, Qt.LeftButton, pos=rect.center())
            triggered.assert_called_once()
        finally:
            menu.close()
            menu.deleteLater()

    def test_auto_box_reads_a_local_band_and_stays_inside_image(self):
        image = QImage(180, 2400, QImage.Format_RGB32)
        image.fill(QColor("white"))
        point = QPointF(179, 2399)
        with patch("pro_features.qimage_to_pil", wraps=qimage_to_pil) as convert:
            region = RecognitionEngine.detect_text_region_at_point(image, point)
        self.assertLessEqual(convert.call_args.args[0].height(), 98)
        self.assertTrue(region.contains(point))
        self.assertTrue(QRectF(image.rect()).contains(region))
        with patch("pro_features.qimage_to_pil") as convert:
            cached = RecognitionEngine.detect_text_region_at_point(
                image, point, cached_blocks=[{"rect": QRect(165, 2390, 15, 10)}]
            )
        convert.assert_not_called()
        self.assertTrue(QRectF(image.rect()).contains(cached))
        self.assertTrue(cached.contains(point))

    def mark_pin(self, *, image=None):
        with patch.object(PinWindow, 'show'):
            pin = PinWindow(image if image is not None else self.image, QPoint(20, 20), self.config)
        self.windows.append(pin)
        pin.setAttribute(Qt.WA_DontShowOnScreen)
        self.enterContext(patch.object(pin, 'show_hud'))
        self.enterContext(patch('pin_window.get_monitor_rect_at', return_value=QRect(0, 0, 1280, 840)))
        for cls in (actions_bar.ActionsBar, actions_bar.ColorPalette):
            original = cls.__init__
            def hidden(widget, *args, init=original, **kwargs):
                init(widget, *args, **kwargs)
                widget.setAttribute(Qt.WA_DontShowOnScreen)
            self.enterContext(patch.object(cls, '__init__', new=hidden))
        return pin

    def test_pin_marking_preserves_orientation_and_copied_pixel_positions(self):
        self.image.setPixelColor(63, 108, QColor('blue'))
        pin = self.mark_pin()
        clipboard = self.enterContext(patch.object(QApplication, 'clipboard')).return_value
        for rotation in (0, 90, 180, 270):
            for mirror in (False, True):
                with self.subTest(rotation=rotation, mirror=mirror):
                    pin.reset_scale()
                    if mirror:
                        pin.toggle_mirror_h()
                    for _ in range(rotation // 90):
                        pin.rotate_90()
                    pin.scale_factor = .5
                    pin._update_window_geometry()
                    expected = self.image.mirrored(mirror, False).transformed(QTransform().rotate(rotation))
                    QTest.keyClick(pin, Qt.Key_Space)
                    self.assertEqual(pin.render_flattened_qimage(), expected)
                    self.assertEqual(pin._content_size(), expected.size() / 2)
                    pin.current_color = '#ff0000'
                    pad = QPoint(pin.shadow_pad, pin.shadow_pad)
                    self.drag(pin, pad + QPoint(18, 25), pad + QPoint(111, 132))
                    self.assertEqual(len(pin.annotations), 1)
                    QTest.keyClick(pin, Qt.Key_C, Qt.ControlModifier)
                    copied = clipboard.setImage.call_args.args[0]
                    self.assertEqual(copied.size(), expected.size())
                    for edge in ((36, 97), (222, 97), (130, 50), (130, 264)):
                        self.assertEqual(copied.pixelColor(*edge), QColor('red'))
                    self.assertEqual(copied.pixelColor(127, 128), QColor('white'))
                    QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
                    QTest.keyClick(pin, Qt.Key_Escape)
                    self.assertEqual(pin.render_flattened_qimage(), expected)
                    self.assertEqual(pin.base_qimg, self.image)

    def test_quick_brush_strokes_include_release_and_allow_mid_segment_selection(self):
        pin = self.mark_pin()
        pin.toggle_mark_edit_mode()
        overlay = self.overlay(auto_ocr=False)
        overlay.state = overlay.STATE_LOCKED
        overlay.selection_rect = QRect(20, 30, 560, 320)
        for view, pad in ((overlay, overlay.selection_rect.topLeft()),
                          (pin, QPoint(pin.shadow_pad, pin.shadow_pad))):
            for index, tool in enumerate(('pencil', 'marker', 'mosaic_brush')):
                with self.subTest(view=type(view).__name__, tool=tool):
                    view.current_tool = tool
                    start = QPoint(60, 60 + index * 70)
                    end = start + QPoint(120, 0)
                    QTest.mousePress(view, Qt.LeftButton, pos=pad + start)
                    QTest.mouseRelease(view, Qt.LeftButton, pos=pad + end)
                    item = view.annotations[-1]
                    self.assertEqual(item.tool, tool)
                    self.assertEqual(item.points, [QPointF(start), QPointF(end)])
                    self.assertTrue(item.hit_test(QPointF(start + QPoint(60, 0))))
                    self.assertFalse(item.hit_test(QPointF(start + QPoint(60, 40))))

    def test_pin_drag_is_one_undo_step_even_after_view_changes(self):
        pin = self.mark_pin()
        pin.toggle_mark_edit_mode()
        pad = QPoint(pin.shadow_pad, pin.shadow_pad)
        self.drag(pin, pad+QPoint(40, 60), pad+QPoint(160, 150))
        self.drag(pin, pad+QPoint(230, 220), pad+QPoint(290, 275))
        initial = pin.render_flattened_qimage()
        start = pad + QPoint(80, 120)
        QTest.mousePress(pin, Qt.LeftButton, pos=start)
        for dx in (5, 16, 37):
            APP.sendEvent(pin, QMouseEvent(QEvent.MouseMove, QPointF(start + QPoint(dx, 13)),
                                            Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QTest.mouseRelease(pin, Qt.LeftButton, pos=start+QPoint(37, 13))
        moved = pin.render_flattened_qimage()
        self.assertNotEqual(moved, initial)
        pin.rotate_90()
        QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(len(pin.annotations), 2)
        self.assertEqual(pin.render_flattened_qimage(), initial.transformed(QTransform().rotate(90)))
        QTest.keyClick(pin, Qt.Key_Y, Qt.ControlModifier)
        self.assertEqual(pin.render_flattened_qimage(), moved.transformed(QTransform().rotate(90)))

    def test_pin_arrows_follow_screen_direction_after_rotation_and_mirroring(self):
        pin = self.mark_pin()
        pin.toggle_mark_edit_mode()
        pin.rotate_90()
        pin.toggle_mirror_h()
        pad = QPoint(pin.shadow_pad, pin.shadow_pad)
        self.drag(pin, pad+QPoint(40, 60), pad+QPoint(160, 150))
        QTest.mouseClick(pin, Qt.LeftButton, pos=pad+QPoint(55, 66))
        original = pin.render_flattened_qimage()
        QTest.keyClick(pin, Qt.Key_Right, Qt.ShiftModifier)
        QTest.keyClick(pin, Qt.Key_Up)
        moved = pin.render_flattened_qimage()
        self.assertEqual(moved.copy(40, 48, 150, 120), original.copy(30, 49, 150, 120))
        QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(pin.render_flattened_qimage(), original)

    def test_capture_drag_nudge_and_style_are_separate_undo_steps(self):
        view = self.overlay(auto_ocr=False)
        view.state = view.STATE_LOCKED
        view.selection_rect = QRect(20, 30, 560, 320)
        view.current_tool = ''
        item = AnnotationItem(tool='rect', start=QPointF(20, 40), end=QPointF(130, 115))
        view.annotation_history.append(item)
        view.annotation_history.append(AnnotationItem(tool='ellipse', start=QPointF(200, 60), end=QPointF(245, 120)))
        self.drag(view, QPoint(65, 85), QPoint(100, 112))
        self.assertEqual(item.start, QPointF(55, 67))
        QTest.keyClick(view, Qt.Key_Down, Qt.ShiftModifier)
        self.assertEqual(item.start, QPointF(55, 77))
        old_color = item.color
        view._on_color_changed('#3366ff')
        self.assertEqual(item.color, '#3366ff')
        QTest.keyClick(view, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(item.color, old_color)
        for point in (QPointF(55, 67), QPointF(20, 40)):
            QTest.keyClick(view, Qt.Key_Z, Qt.ControlModifier)
            self.assertEqual(item.start, point)
            self.assertIs(view.annotations[0], item)
            self.assertEqual(len(view.annotations), 2)
        QTest.keyClick(view, Qt.Key_Y, Qt.ControlModifier)
        self.assertEqual(item.start, QPointF(55, 67))
        view._on_width_changed(10)
        QTest.keyClick(view, Qt.Key_Y, Qt.ControlModifier)
        self.assertEqual(item.start, QPointF(55, 67))
        self.assertEqual(item.width, 10)

    def test_pin_selected_color_width_and_fill_change_immediately_and_undo(self):
        pin = self.mark_pin()
        pin.toggle_mark_edit_mode()
        pad = QPoint(pin.shadow_pad, pin.shadow_pad)
        self.drag(pin, pad+QPoint(40, 60), pad+QPoint(160, 150))
        QTest.mouseClick(pin, Qt.LeftButton, pos=pad+QPoint(70, 90))
        item = pin.selected_annotation
        original = pin.render_flattened_qimage()
        pin.palette_bar.set_color('#1c41ff')
        pin.palette_bar._on_width_selected(10)
        pin.palette_bar.mode_btn.click()
        self.assertEqual((item.color, item.width, item.fill), ('#1c41ff', 10, True))
        self.assertNotEqual(pin.render_flattened_qimage(), original)
        for _ in range(3):
            QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        self.assertIs(pin.selected_annotation, item)
        self.assertEqual(pin.render_flattened_qimage(), original)

    def test_pin_mirror_flips_visible_pixels_and_preserves_partial_alpha_after_rotation(self):
        source = QImage(256, 140, QImage.Format_ARGB32)
        source.fill(Qt.transparent)
        for x in range(256):
            source.setPixelColor(x, 61, QColor(57, 111, 200, x))
        pin = self.mark_pin(image=source)
        pin.toggle_mark_edit_mode()
        for _ in range(4):
            pin.rotate_90()
            before = pin.render_flattened_qimage()
            QTest.keyClick(pin, Qt.Key_H)
            self.assertEqual(pin.render_flattened_qimage(), before.mirrored(True, False))
            QTest.keyClick(pin, Qt.Key_H)
            self.assertEqual(pin.render_flattened_qimage(), before)
        self.assertEqual(pin.render_flattened_qimage(), source)

    def test_pin_rotated_label_stays_readable_editable_and_undoable(self):
        pin = self.mark_pin()
        pin.rotate_90()
        pin.toggle_mirror_h()
        pin.toggle_mark_edit_mode()
        pin.actions_bar.select_tool_programmatically('text')
        pin.palette_bar.set_text_background('solid')
        pad = QPoint(pin.shadow_pad, pin.shadow_pad)
        point = pad + QPoint(74, 110)
        with patch('pin_window.QInputDialog.getText', return_value=('角色 21', True)):
            QTest.mouseClick(pin, Qt.LeftButton, pos=point)
        label, = pin.annotations
        self.assertEqual(label.text_background, 'solid')
        original = pin.render_flattened_qimage()
        expected = self.image.transformed(QTransform().rotate(90)).mirrored(True, False)
        reference = label.clone()
        reference.start = reference.end = QPointF(74, 110)
        from annotation_canvas import AnnotationRenderer
        from PyQt5.QtGui import QPainter
        painter = QPainter(expected)
        AnnotationRenderer.render_all(painter, [reference], expected, None, None)
        painter.end()
        self.assertEqual(original, expected)
        with patch('pin_window.QInputDialog.getText', return_value=('新说明', True)):
            QTest.mouseDClick(pin, Qt.LeftButton, pos=point + QPoint(40, 10))
        self.assertEqual(label.text, '新说明')
        QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(pin.render_flattened_qimage(), original)
        pin.palette_bar.mode_btn.click()
        self.assertEqual(label.text_background, 'dark')
        self.assertEqual(self.config.get('Mark.TextBackground'), 'dark')
        QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(pin.render_flattened_qimage(), original)
        self.assertEqual(pin.palette_bar.text_background, 'solid')
        pin.current_tool = 'eraser'
        QTest.mouseClick(pin, Qt.LeftButton, pos=point + QPoint(40, 10))
        self.assertFalse(pin.annotations)
        QTest.keyClick(pin, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(pin.render_flattened_qimage(), original)

    def test_pin_auto_box_uses_the_visible_zoomed_position(self):
        image = self.image.scaled(96, 64)
        with patch.object(PinWindow, "show"):
            pin = PinWindow(image, QPoint(20, 20), self.config)
        self.windows.append(pin)
        pin.is_editing_mark = True
        pin.current_tool = "rect"
        pin.scale_factor = .15
        pin._update_window_geometry()
        size = pin._content_size()
        dx, dy = size.width() // 2, size.height() // 2
        local = QPoint(pin.shadow_pad + dx, pin.shadow_pad + dy)
        event = QContextMenuEvent(QContextMenuEvent.Mouse, local, pin.mapToGlobal(local))
        region = QRectF(10, 10, 20, 8)
        with patch.object(RecognitionEngine, "detect_text_region_at_point", return_value=region) as detect:
            pin.contextMenuEvent(event)
        point = detect.call_args.args[1]
        self.assertAlmostEqual(point.x(), dx * image.width() / size.width())
        self.assertAlmostEqual(point.y(), dy * image.height() / size.height())
        self.assertEqual(pin.annotations[-1].start, region.topLeft())

        pin.undo_annotation()
        for rotation, mirror in ((0, True), (90, False), (270, True)):
            with self.subTest(rotation=rotation, mirror=mirror), \
                    patch.object(RecognitionEngine, "detect_text_region_at_point", return_value=region) as detect:
                pin.rotation_deg, pin.mirror_h = rotation, mirror
                pin._update_window_geometry()
                pin.contextMenuEvent(event)
                shown, point = detect.call_args.args
                self.assertEqual(shown, image.mirrored(mirror, False).transformed(QTransform().rotate(rotation)))
                self.assertAlmostEqual(point.x(), dx * shown.width() / pin._content_size().width())
                self.assertAlmostEqual(point.y(), dy * shown.height() / pin._content_size().height())
                rendered = pin.render_flattened_qimage()
                self.assertNotEqual(rendered.pixelColor(15, 10), shown.pixelColor(15, 10))
                pin.undo_annotation()

        with patch.object(RecognitionEngine, "detect_text_region_at_point", return_value=region) as detect, \
                patch("pin_window.MacVectorMenu.exec_", return_value=None) as menu:
            for attribute, value, click, modifiers in (
                ("is_thumbnail", True, local, Qt.NoModifier),
                ("mirror_h", False, QPoint(0, 0), Qt.NoModifier),
                ("mirror_h", False, local, Qt.ShiftModifier),
            ):
                with self.subTest(attribute=attribute, click=click, modifiers=modifiers), \
                        patch.object(pin, attribute, value):
                    pin.contextMenuEvent(QContextMenuEvent(
                        QContextMenuEvent.Mouse, click, pin.mapToGlobal(click), modifiers
                    ))
            detect.assert_not_called()
            self.assertEqual(menu.call_count, 3)
            self.assertFalse(pin.annotations)

    def test_pin_builds_mosaic_only_when_needed_and_never_reuses_old_pixels(self):
        image = QImage(64, 40, QImage.Format_RGB32)
        image.fill(QColor("red"))
        with patch.object(PinWindow, "show"):
            pin = PinWindow(image, QPoint(20, 20), self.config)
        self.windows.append(pin)
        pin.annotation_history.append(AnnotationItem(tool="rect", start=QPointF(2, 2), end=QPointF(14, 10)))
        pin.render_flattened_qimage()
        self.assertIsNone(pin.mosaic_pixel_qimg)
        self.assertIsNone(pin.mosaic_blur_qimg)

        mark = AnnotationItem(tool="mosaic_rect", start=QPointF(15, 10), end=QPointF(35, 30))
        pin.annotation_history.append(mark)
        self.assertEqual(pin.render_flattened_qimage().pixelColor(20, 15), QColor("red"))
        self.assertIsNotNone(pin.mosaic_pixel_qimg)
        self.assertIsNone(pin.mosaic_blur_qimg)

        image.fill(QColor("blue"))
        pin._apply_pinned_pro_image(image)
        self.assertIsNone(pin.mosaic_pixel_qimg)
        self.assertIsNone(pin.mosaic_blur_qimg)
        pin.annotation_history.append(mark.clone())
        self.assertEqual(pin.render_flattened_qimage().pixelColor(20, 15), QColor("blue"))

    def test_text_background_cycles_and_survives_copy_save_and_undo(self):
        from PyQt5.QtCore import QPointF
        from annotation_canvas import text_annotation_rect
        for action in ('copy', 'save'):
            with self.subTest(action=action):
                self.config.set('Mark.TextBackground', 'none')
                overlay = self.overlay(auto_ocr=False)
                overlay.state = overlay.STATE_LOCKED
                overlay.selection_rect = QRect(0, 0, 400, 240)
                overlay._on_tool_selected('text')
                overlay.palette_bar.mode_btn.click()
                self.assertEqual(overlay.palette_bar.text_background, 'solid')
                overlay._start_drawing_annotation(QPointF(40, 55))
                overlay.inline_text_edit.setText('截图文字')
                overlay._commit_inline_text()
                item = overlay.annotations[0]
                self.assertEqual(item.text_background, 'solid')
                self.assertEqual(item.clone().text_background, 'solid')
                box = text_annotation_rect(item)
                sample = QPoint(int(box.left()+3), int(box.center().y()))
                self.assertTrue(item.hit_test(QPointF(sample)))
                tip_sample = QPoint(int(box.left()-6), int(box.bottom()-1))
                self.assertTrue(item.hit_test(QPointF(tip_sample)))
                expected = QColor(item.color)
                self.assertEqual(overlay.render_final_crop().pixelColor(sample), expected)
                self.assertEqual(overlay.render_final_crop().pixelColor(tip_sample), expected)
                overlay._on_action_triggered('undo')
                self.assertFalse(overlay.annotations)
                overlay._on_action_triggered('redo')
                self.assertEqual(overlay.annotations[0].text_background, 'solid')
                # 同一按钮修改已输入的文字，切回无底后背景恢复为原截图。
                overlay.palette_bar.mode_btn.click()
                self.assertEqual(item.text_background, 'dark')
                self.assertLess(overlay.render_final_crop().pixelColor(sample).red(), 60)
                overlay.palette_bar.mode_btn.click()
                self.assertEqual(item.text_background, 'none')
                self.assertEqual(overlay.render_final_crop().pixelColor(sample), QColor('white'))
                overlay.palette_bar.mode_btn.click()
                outputs = []
                overlay.captureCompleted.connect(lambda image, rect, items, kind: outputs.append((image.copy(), kind)))
                overlay._on_action_triggered(action)
                self.assertEqual(outputs[0][1], action)
                self.assertEqual(outputs[0][0].pixelColor(sample), expected)
                self.assertEqual(outputs[0][0].pixelColor(tip_sample), expected)

    def _editing_capture(self, mode='solid'):
        self.config.set('Mark.TextBackground', mode)
        overlay = self.overlay(auto_ocr=False)
        overlay.resize(640, 400)
        overlay.state = overlay.STATE_LOCKED
        overlay.selection_rect = QRect(30, 40, 480, 260)
        APP.setActiveWindow(overlay)
        overlay.actions_bar.select_tool_programmatically('text')
        overlay._start_drawing_annotation(QPointF(430, 232))
        APP.processEvents()
        return overlay, overlay.inline_text_edit

    def test_inline_enter_commits_once_then_separate_enter_copies(self):
        for mods in (Qt.NoModifier, Qt.ControlModifier):
            with self.subTest(mods=mods):
                overlay, editor = self._editing_capture()
                result = []
                overlay.captureCompleted.connect(lambda *args: result.append(args[-1]))
                editor.insert('确认这句')
                QTest.keyClick(editor, Qt.Key_Return, mods)
                self.assertTrue(overlay.isVisible())
                self.assertFalse(editor.isVisible())
                self.assertEqual([a.text for a in overlay.annotations], ['确认这句'])
                APP.sendEvent(overlay, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, mods, '', True))
                self.assertEqual(result, [])
                QTest.keyClick(overlay, Qt.Key_Return)
                self.assertEqual(result, ['copy'])

    def test_inline_escape_cancels_candidate_then_draft_then_capture(self):
        overlay, editor = self._editing_capture()
        editor.insert('已有文字')
        APP.sendEvent(editor, QInputMethodEvent("shu'ru", []))
        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertTrue(editor.isVisible())
        self.assertEqual(editor.text(), '已有文字')
        self.assertFalse(editor.is_composing())
        APP.sendEvent(editor, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier, '', True))
        self.assertTrue(editor.isVisible())
        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertFalse(editor.isVisible())
        self.assertTrue(overlay.isVisible())
        self.assertFalse(overlay.annotations)
        APP.sendEvent(overlay, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier, '', True))
        self.assertTrue(overlay.isVisible())
        QTest.keyClick(overlay, Qt.Key_Escape)
        self.assertFalse(overlay.isVisible())

    def test_inline_ime_sizes_preview_in_all_backgrounds_and_stays_in_crop(self):
        from annotation_canvas import text_annotation_rect
        for mode in ('solid', 'dark', 'none'):
            with self.subTest(mode=mode):
                overlay, editor = self._editing_capture(mode)
                editor.setText('🙂后缀')
                editor.setCursorPosition(2)
                short_width = editor.width()
                APP.sendEvent(editor, QInputMethodEvent("zhong'wen'shu'ru", []))
                self.assertGreater(editor.width(), short_width + 50)
                self.assertEqual(editor.display_text(), "🙂zhong'wen'shu'ru后缀")
                self.assertTrue(overlay.selection_rect.contains(editor.geometry()))
                commit = QInputMethodEvent()
                commit.setCommitString('中文输入')
                APP.sendEvent(editor, commit)
                QTest.keyClick(editor, Qt.Key_Return)
                item, = overlay.annotations
                self.assertEqual(item.text, '🙂中文输入后缀')
                bounds = QRectF(0, 0, overlay.selection_rect.width(), overlay.selection_rect.height())
                self.assertTrue(bounds.adjusted(-.01, -.01, .01, .01).contains(text_annotation_rect(item)))
                overlay.close()

    def test_inline_unresolved_ime_blocks_output_and_tool_changes_until_commit(self):
        overlay, editor = self._editing_capture()
        result = []
        overlay.captureCompleted.connect(lambda image, rect, items, name: result.append((name, [i.text for i in items])))
        editor.insert('保留')
        APP.sendEvent(editor, QInputMethodEvent('wen', []))
        with patch('capture_overlay.QApplication.inputMethod') as ime:
            QTest.keyClick(editor, Qt.Key_Return)
            QTest.mouseClick(overlay, Qt.LeftButton, pos=QPoint(120, 100))
            overlay.actions_bar.select_tool_programmatically('rect')
            overlay._on_action_triggered('save')
            self.assertEqual(result, [])
            self.assertTrue(editor.isVisible())
            self.assertEqual(editor.text(), '保留')
            self.assertEqual(overlay.current_tool, 'text')
            self.assertTrue(overlay.actions_bar.tool_buttons['text'].isChecked())
            self.assertIn('输入法', overlay._hud_text)
            self.assertFalse(overlay.annotations)
            def commit_candidate():
                event = QInputMethodEvent()
                event.setCommitString('文字')
                APP.sendEvent(editor, event)
            ime.return_value.commit.side_effect = commit_candidate
            overlay._on_action_triggered('save')
        self.assertEqual(result, [('save', ['保留文字'])])

    def test_inline_palette_and_undo_do_not_finish_the_editor_or_trigger_capture_shortcuts(self):
        overlay, editor = self._editing_capture()
        editor.setText('前缀')
        editor.insert('内容')
        QTest.mouseClick(overlay.palette_bar.mode_btn, Qt.LeftButton)
        self.assertTrue(editor.isVisible())
        self.assertTrue(editor.hasFocus())
        self.assertFalse(overlay.annotations)
        overlay._on_action_triggered('undo')
        self.assertEqual(editor.text(), '前缀')
        overlay._on_action_triggered('redo')
        self.assertEqual(editor.text(), '前缀内容')
        QTest.keyClick(editor, Qt.Key_O, Qt.ControlModifier)
        self.assertTrue(editor.isVisible())
        self.assertFalse(overlay.annotations)
        QTest.keyClick(editor, Qt.Key_Return)
        self.assertEqual(overlay.annotations[0].text_background, 'dark')

    def test_inline_long_caption_wraps_and_renders_the_last_word_in_all_modes(self):
        from annotation_canvas import text_annotation_rect, text_callout_path
        text = '需要保留：img_AvatarFrame_97 _ 资源加载完成后在屏幕下方显示第二条提示，按确定回到原页面。'
        for mode, action in (('solid', 'copy'), ('dark', 'save'), ('none', 'copy')):
            with self.subTest(mode=mode):
                overlay, editor = self._editing_capture(mode)
                editor.insert('需要保留：')
                one_line = editor.height()
                editor.insert(text[len('需要保留：'):])
                APP.processEvents()
                self.assertGreater(editor.height(), 2 * one_line)
                self.assertTrue(overlay.selection_rect.contains(editor.geometry()))
                self.assertEqual(editor.verticalScrollBar().maximum(), 0)
                self.assertEqual(editor.horizontalScrollBar().maximum(), 0)
                delivered = []
                overlay.captureCompleted.connect(lambda image, rect, items, kind: delivered.append((image, items, kind)))
                overlay._on_action_triggered(action)
                image, items, kind = delivered[0]
                self.assertEqual(kind, action)
                item, = items
                self.assertEqual(item.text, text)
                box = text_annotation_rect(item)
                bounds = text_callout_path(box, item.font_size).boundingRect() if mode == 'solid' else box
                self.assertTrue(QRectF(image.rect()).adjusted(-.01, -.01, .01, .01).contains(bounds))
                self.assertEqual(text_annotation_rect(item.clone()), box)
                # 只改句尾最后一个等宽字，最终图片最后一行也必须变化。
                other = item.clone()
                other.text = text[:-2] + '图。'
                overlay.annotations[0] = other
                alternate = overlay.render_final_crop()
                last_row = QRect(0, int(box.bottom())-one_line, image.width(), one_line)
                self.assertNotEqual(image.copy(last_row), alternate.copy(last_row))

    def test_inline_shift_enter_and_multiline_paste_stay_editable_until_commit(self):
        overlay, editor = self._editing_capture()
        editor.insert('标题🙂')
        QTest.keyClick(editor, Qt.Key_Return, Qt.ShiftModifier)
        self.assertTrue(editor.isVisible())
        self.assertFalse(overlay.annotations)
        editor.insert('说明一\n说明二')
        self.assertEqual(editor.text(), '标题🙂\n说明一\n说明二')
        QTest.keyClick(editor, Qt.Key_Return)
        self.assertEqual(overlay.annotations[0].text, '标题🙂\n说明一\n说明二')
        overlay._on_action_triggered('undo')
        self.assertFalse(overlay.annotations)
        overlay._on_action_triggered('redo')
        self.assertEqual(overlay.annotations[0].text, '标题🙂\n说明一\n说明二')

    def test_inline_oversized_caption_keeps_draft_and_blocks_partial_output(self):
        overlay, editor = self._editing_capture()
        delivered = []
        overlay.captureCompleted.connect(lambda *args: delivered.append(args[-1]))
        text = '这段文字超过选区高度，需要留在输入框里。' * 14
        editor.insert(text)
        for action in ('copy', 'save', 'pin'):
            overlay._on_action_triggered(action)
            self.assertFalse(delivered)
            self.assertTrue(editor.isVisible())
            self.assertEqual(editor.text(), text)
            self.assertFalse(overlay.annotations)
            self.assertIn('选区', overlay._hud_text)
            self.assertTrue(overlay.inline_hint.isVisible())
            self.assertFalse(overlay.inline_hint.geometry().intersects(editor.geometry()))
        editor.selectAll()
        editor.insert('缩短后的文字')
        overlay._on_action_triggered('copy')
        self.assertEqual(delivered, ['copy'])

    def test_inline_ctrl_wheel_refits_the_draft_and_allows_saving_same_text(self):
        overlay, editor = self._editing_capture()
        text = '超出选区的测试文字。' * 12
        editor.insert(text)
        before = editor.font().pointSize()
        cursor = editor.textCursor().position()
        for _ in range(3):
            point = editor.viewport().rect().center()
            wheel = QWheelEvent(QPointF(point), QPointF(editor.viewport().mapToGlobal(point)),
                                QPoint(), QPoint(0, -120), Qt.NoButton, Qt.ControlModifier, Qt.NoScrollPhase, False)
            APP.sendEvent(editor.viewport(), wheel)
        self.assertLess(editor.font().pointSize(), before)
        self.assertEqual(editor.textCursor().position(), cursor)
        self.assertEqual(editor.text(), text)
        self.assertEqual(editor.verticalScrollBar().maximum(), 0)
        delivered = []
        overlay.captureCompleted.connect(lambda image, rect, items, action: delivered.append((action, items[0])))
        QTest.keyClick(editor, Qt.Key_S, Qt.ControlModifier)
        self.assertEqual(delivered[0][0], 'save')
        self.assertEqual(delivered[0][1].text, text)
        self.assertEqual(delivered[0][1].font_size, editor.font().pointSize())

    def test_inline_multiline_pin_matches_capture_and_refits_after_rotation(self):
        from annotation_canvas import text_annotation_rect, text_callout_path
        overlay, editor = self._editing_capture()
        text = '我在控制台选中了 event 168 的文件。按这个按钮可以把它们全部复制到目标目录。'
        editor.insert(text)
        QTest.keyClick(editor, Qt.Key_Return)
        expected = overlay.render_final_crop()
        with patch.object(PinWindow, 'show'):
            pin = PinWindow(overlay.crop_base_qimg, QPoint(), self.config, annotations=overlay.annotations)
        self.windows.append(pin)
        original = pin.annotations[0].clone()
        self.assertEqual(pin.render_flattened_qimage(), expected)
        for angle in (90, 180, 270, 0):
            for mirror in (True, False):
                pin.rotation_deg, pin.mirror_h = angle, mirror
                shown = pin._view_annotation(pin.annotations[0], pin._view_transform())
                body = text_callout_path(text_annotation_rect(shown), shown.font_size).boundingRect()
                output = pin.render_flattened_qimage()
                self.assertTrue(QRectF(output.rect()).adjusted(-.01, -.01, .01, .01).contains(body))
                self.assertEqual(shown.text, text)
                self.assertEqual(pin.annotations[0], original)
        self.assertEqual(pin.render_flattened_qimage(), expected)

    def test_inline_background_change_refits_committed_caption_and_undo_restores_position(self):
        from annotation_canvas import text_annotation_rect, text_callout_path
        overlay, editor = self._editing_capture('none')
        editor.insert('靠近边缘的说明')
        QTest.keyClick(editor, Qt.Key_Return)
        item, = overlay.annotations
        position = QPointF(item.start)
        overlay.palette_bar.mode_btn.click()
        self.assertEqual(item.text_background, 'solid')
        path = text_callout_path(text_annotation_rect(item), item.font_size)
        self.assertTrue(QRectF(0, 0, 480, 260).adjusted(-.01, -.01, .01, .01).contains(path.boundingRect()))
        overlay._on_action_triggered('undo')
        self.assertEqual(item.text_background, 'none')
        self.assertEqual(item.start, position)

    def test_default_bubble_grows_while_typing_and_fits_near_crop_edge(self):
        from PyQt5.QtCore import QPointF, QRectF
        from annotation_canvas import text_annotation_rect, text_callout_path
        overlay = self.overlay(auto_ocr=False)
        overlay.state = overlay.STATE_LOCKED
        overlay.selection_rect = QRect(30, 40, 400, 240)
        overlay._on_tool_selected('text')
        self.assertEqual(overlay.palette_bar.mode_btn.text(), '气泡底')

        overlay._start_drawing_annotation(QPointF(388, 228))
        overlay.inline_text_edit.setText('气')
        short_width = overlay.inline_text_edit.width()
        overlay.inline_text_edit.setText('更长的截图文字标注')
        self.assertGreater(overlay.inline_text_edit.width(), short_width)
        editor = overlay.inline_text_edit.geometry()
        self.assertTrue(overlay.selection_rect.contains(editor))
        preview_item = overlay._inline_annotation(overlay.inline_text_edit.text())
        box = text_annotation_rect(preview_item).translated(QPointF(overlay.selection_rect.topLeft()))
        sample = QPoint(int(box.left()-6), int(box.bottom()-1))
        preview = overlay.grab().toImage()
        self.assertEqual(preview.pixelColor(sample), QColor(overlay.current_color))

        overlay._commit_inline_text()
        item = overlay.annotations[0]
        path = text_callout_path(text_annotation_rect(item), item.font_size)
        bounds = QRectF(0, 0, 400, 240)
        self.assertTrue(bounds.adjusted(-.01, -.01, .01, .01).contains(path.boundingRect()))

    def test_text_background_preference_and_contrast(self):
        from annotation_canvas import text_annotation_colors
        self.config.set('Mark.TextBackground', 'dark')
        overlay = self.overlay(auto_ocr=False)
        self.assertEqual(overlay.palette_bar.text_background, 'dark')
        self.assertEqual(text_annotation_colors('#ffffff', 'solid')[0], QColor('black'))
        self.assertEqual(text_annotation_colors('#000000', 'solid')[0], QColor('white'))
        overlay.palette_bar.configure_for_tool('rect')
        overlay.palette_bar.mode_btn.click()
        self.assertTrue(overlay.is_filled)
        self.assertEqual(overlay.palette_bar.text_background, 'dark')

    def test_inline_bubble_uses_readable_text_in_final_pixels(self):
        from annotation_canvas import text_annotation_rect
        for fill, ink in [('#1166ce', '#ffffff'), ('#ffd60a', '#000000')]:
            with self.subTest(fill=fill):
                overlay, editor = self._editing_capture()
                overlay._on_color_changed(fill)
                editor.insert('黑白文字 Aa')
                QTest.keyClick(editor, Qt.Key_Return)
                image = overlay.render_final_crop()
                box = text_annotation_rect(overlay.annotations[0]).adjusted(10, 6, -10, -6).toRect()
                pixels = [image.pixel(x, y) for y in range(box.top(), box.bottom())
                          for x in range(box.left(), box.right())]
                self.assertGreater(pixels.count(QColor(fill).rgb()), 100)
                self.assertGreater(pixels.count(QColor(ink).rgb()), 50)

    def test_ocr_and_translate_captures_prewarm_worker_but_other_captures_do_not(self):
        self.overlay(auto_ocr=True)
        self.overlay(auto_ocr=False, auto_translate=True)
        self.assertEqual(self.prewarm.call_count, 2)
        self.overlay(auto_ocr=False)
        self.overlay(auto_ocr=False, auto_reference=True)
        self.assertEqual(self.prewarm.call_count, 2)

    def test_only_ocr_and_translate_buttons_prewarm_on_hover(self):
        from actions_bar import ToolButton
        overlay = self.overlay(auto_ocr=False)
        buttons = {b.icon_name: b for b in overlay.actions_bar.findChildren(ToolButton)}
        for name in ('long_shot', 'record', 'undo'):
            buttons[name].hovered.emit()
        self.button_prewarm.assert_not_called()
        buttons['ocr'].hovered.emit()
        buttons['translate'].hovered.emit()
        self.assertEqual(self.button_prewarm.call_count, 2)

    def test_tool_button_hover_signal_and_prewarm_never_raises(self):
        from PyQt5.QtCore import QEvent
        import actions_bar
        button = actions_bar.ToolButton('ocr', '识字')
        seen = []
        button.hovered.connect(lambda: seen.append(True))
        button.enterEvent(QEvent(QEvent.Enter))
        self.assertEqual(seen, [True])
        button.deleteLater()
        # 模块里的入口已被 setUp 换成桩，这里用导入时保存的真实函数，只替换底层 ocr_worker.prewarm。
        with patch('ocr_worker.prewarm', return_value=True) as prewarm:
            self.assertTrue(REAL_PREWARM_OCR_WORKER())
        prewarm.assert_called_once_with()
        with patch('ocr_worker.prewarm', side_effect=RuntimeError('boom')), \
                self.assertLogs('actions_bar', level='WARNING'):
            self.assertFalse(REAL_PREWARM_OCR_WORKER())

    def test_controller_syncs_ocr_idle_seconds_and_tolerates_failure(self):
        self.assertEqual(self.config.get('OCR.IdleSeconds'), 300)
        with patch('ocr_worker.configure') as configure:
            self.controller._configure_ocr_worker()
        configure.assert_called_once_with(self.config)
        with patch('ocr_worker.configure', side_effect=RuntimeError('boom')), \
                self.assertLogs('main', level='WARNING'):
            self.controller._configure_ocr_worker()

    def test_release_opens_result_and_starts_ocr_without_toolbar_or_confirmation(self):
        gate = threading.Event()
        def recognize(*args):
            gate.wait(2)
            return '自动识字结果', []
        with patch('pin_window.recognize_image', side_effect=recognize) as recognize_mock:
            overlay = self.overlay(connect=True)
            self.drag(overlay)
            self.assertFalse(overlay.isVisible())
            self.assertFalse(overlay.actions_bar.isVisible())
            self.assertEqual(len(self.dialogs), 1)
            dialog = self.dialogs[0]
            self.assertEqual(dialog._lumipin_source_rect, overlay.selection_rect)
            wait_until(lambda: dialog.task.busy)
            self.assertTrue(dialog.isVisible())
            self.assertIn('正在本机识别', dialog.char_count_lbl.text())
            self.assertFalse(dialog.copy_btn.isEnabled())
            gate.set()
            wait_until(lambda: dialog.editor.toPlainText() == '自动识字结果')
            self.assertEqual(recognize_mock.call_count, 1)
            self.assertTrue(dialog.copy_btn.isEnabled())
            wait_until(lambda: self.config.history_store.records())
            records = self.config.history_store.records()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]['ocr_text'], '自动识字结果')
            overlay._on_action_triggered('ocr')
            self.assertEqual(len(self.dialogs), 1)

    def test_capture_translation_submits_and_automatically_shows_translation(self):
        with patch('pro_features.recognize_image', return_value=('Player settings', [])), \
                patch('pro_features.translate_text_cached', return_value='玩家设置'):
            overlay = self.overlay(auto_ocr=False, connect=True, auto_translate=True)
            self.drag(overlay)
            self.assertFalse(overlay.isVisible())
            self.assertFalse(overlay.actions_bar.isVisible())
            wait_until(lambda: self.dialogs and self.dialogs[0].dst_edit.toPlainText() == '玩家设置')
            wait_until(lambda: self.config.history_store.records())
            self.assertEqual(len(self.config.history_store.records()), 1)
            self.assertEqual(self.dialogs[0]._lumipin_source_rect, overlay.selection_rect)
            overlay._on_action_triggered('translate')
            self.assertEqual(len(self.dialogs), 1)

    def test_capture_ocr_can_pin_the_translated_image_using_its_recognized_blocks(self):
        blocks = [{'text': 'Player settings', 'rect': QRect(5, 5, 124, 24)}]
        translated_image = self.image.copy(0, 0, 160, 100)
        translated_image.fill(QColor('blue'))
        self.controller.pin_windows = []
        with patch('pin_window.recognize_image', return_value=('Player settings', blocks)), \
                patch('pro_features.recognize_image', return_value=('Player settings', blocks)) as repeated_ocr, \
                patch('pro_features.translate_text_cached', return_value='玩家设置'), \
                patch.object(RecognitionEngine, 'render_image_to_image_translation',
                             return_value=(translated_image, 'Player settings → 玩家设置')) as render, \
                patch.object(self.controller, 'create_pin_window', wraps=self.controller.create_pin_window) as pin, \
                patch.object(PinWindow, 'show'):
            overlay = self.overlay(connect=True)
            self.drag(overlay)
            ocr = self.dialogs[0]
            wait_until(lambda: ocr.editor.toPlainText() == 'Player settings')
            ocr.trans_btn.click()
            translation = self.dialogs[1]
            translation.mode_combo.setCurrentIndex(translation.mode_combo.findData('img2img'))
            wait_until(lambda: translation.pin_img_btn.isVisible())
            translation.pin_img_btn.click()
            pin.assert_called_once_with(translated_image, overlay.selection_rect.topLeft())
            self.assertEqual(len(self.controller.pin_windows), 1)
            created = self.controller.pin_windows[0]
            self.windows.append(created)
            self.assertEqual(created.base_qimg, translated_image)
            self.assertFalse(translation.isVisible())
            self.assertFalse(ocr.isVisible())
            self.assertEqual(translation._lumipin_source_rect, ocr._lumipin_source_rect)
            self.assertEqual(render.call_args.args[1], blocks)
            self.assertEqual(ocr.history_path, translation.history_path)
            repeated_ocr.assert_not_called()

    def test_pin_ocr_translation_creates_a_separate_pin_and_preserves_the_original(self):
        self.controller.pin_windows = []
        translated_image = self.image.copy()
        translated_image.fill(QColor('blue'))
        blocks = [{'text': 'Text on the original pin', 'rect': QRect(5, 5, 140, 24)}]
        with patch.object(PinWindow, 'show'), \
                patch('pin_window.recognize_image', return_value=('Text on the original pin', blocks)), \
                patch('pro_features.translate_text_cached', return_value='原贴图上的文字'), \
                patch.object(RecognitionEngine, 'render_image_to_image_translation',
                             return_value=(translated_image, 'Text on the original pin → 原贴图上的文字')):
            original = self.controller.create_pin_window(self.image, QPoint(60, 80))
            self.windows.append(original)
            original.run_ocr()
            ocr = self.dialogs[0]
            wait_until(lambda: not ocr.task.busy and ocr.trans_btn.isEnabled())
            ocr.trans_btn.click()
            translation = self.dialogs[1]
            translation.mode_combo.setCurrentIndex(translation.mode_combo.findData('img2img'))
            wait_until(lambda: translation.pin_img_btn.isVisible())
            translation.pin_img_btn.click()
            self.assertEqual(len(self.controller.pin_windows), 2)
            translated = self.controller.pin_windows[1]
            self.windows.append(translated)
            self.assertEqual(translated.base_qimg, translated_image)
            self.assertEqual(original.base_qimg, self.image)
            self.assertFalse(ocr.isVisible())

    def test_capture_translation_command_and_keyboard_cancel(self):
        with patch.object(self.controller, 'start_capture_with_delay') as start:
            self.controller.execute_command('capture-translate')
        start.assert_called_once_with(delay_ms=120, auto_translate=True)
        overlay = self.overlay(auto_ocr=False, auto_translate=True)
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        with patch.object(overlay, '_local_monitor_rect_at', return_value=QRect(0, 0, 640, 400)):
            QTest.keyClick(overlay, Qt.Key_A, Qt.ControlModifier)
        self.assertFalse(overlay.actions_bar.isVisible())
        QTest.keyClick(overlay, Qt.Key_Return)
        self.assertEqual(results[0][3], 'translate')
        cancelled = self.overlay(auto_ocr=False, auto_translate=True)
        cancelled.captureCompleted.connect(lambda *args: results.append(args))
        QTest.keyClick(cancelled, Qt.Key_Escape)
        self.assertEqual(len(results), 1)

    def test_window_click_submits_once_with_global_rect(self):
        overlay = self.overlay()
        overlay.screen_geo.moveTopLeft(QPoint(-640, 100))
        overlay.hover_rect = QRect(20, 20, 200, 100)
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        QTest.mouseClick(overlay, Qt.LeftButton, pos=QPoint(50, 50))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][1], QRect(-620, 120, 200, 100))
        self.assertEqual(results[0][3], 'ocr')
        self.assertEqual(results[0][0].size(), QRect(0, 0, 200, 100).size())

    def test_toolbar_result_windows_receive_global_capture_region(self):
        overlay = self.overlay(auto_ocr=False)
        overlay.screen_geo.moveTopLeft(QPoint(-640, 100))
        self.drag(overlay)
        expected = overlay.selection_rect.translated(overlay.screen_geo.topLeft())
        for action, name in (("translate", "TranslateDialog"), ("table", "TableRecognizeDialog"),
                             ("latex", "LatexFormulaDialog"), ("barcode", "BarcodeDialog"),
                             ("save_preview", "SavePreviewDialog")):
            dialog = SimpleNamespace(exec_=Mock(return_value=0))
            with patch('capture_overlay.' + name, return_value=dialog):
                overlay._on_action_triggered(action)
            self.assertEqual(dialog._lumipin_source_rect, expected)
            dialog.exec_.assert_called_once()

    def test_tiny_selection_and_escape_do_not_submit(self):
        overlay = self.overlay()
        overlay.hover_rect = None
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        self.drag(overlay, QPoint(30, 30), QPoint(32, 32))
        self.assertTrue(overlay.isVisible())
        self.assertEqual(overlay.state, overlay.STATE_HOVER)
        QTest.keyClick(overlay, Qt.Key_Escape)
        self.assertFalse(overlay.isVisible())
        self.assertEqual(results, [])

    def test_regular_capture_still_allows_annotation_then_ocr(self):
        overlay = self.overlay(auto_ocr=False, connect=True)
        self.drag(overlay)
        self.assertTrue(overlay.isVisible())
        self.assertTrue(overlay.actions_bar.isVisible())
        self.assertEqual(self.dialogs, [])
        with patch('pin_window.recognize_image', return_value=('工具栏识字', [])):
            overlay._on_action_triggered('ocr')
            self.assertFalse(overlay.isVisible())
            wait_until(lambda: self.dialogs[0].editor.toPlainText() == '工具栏识字')

    def test_small_monitor_keeps_capture_and_palette_on_screen_at_crop_edge(self):
        overlay = self.overlay(auto_ocr=False)
        monitor = QRect(160, 80, 400, 300)
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        with patch.object(overlay, '_local_monitor_rect_at', return_value=monitor):
            self.drag(overlay, QPoint(280, 148), QPoint(557, 376))
            overlay.actions_bar.select_tool_programmatically('text')
            QTest.qWait(180)
            bar, palette = overlay.actions_bar, overlay.palette_bar
            self.assertTrue(monitor.contains(bar.geometry()), bar.geometry())
            self.assertTrue(palette.isVisible())
            self.assertTrue(monitor.contains(palette.geometry()), palette.geometry())
            self.assertFalse(bar.geometry().intersects(palette.geometry()))

            overlay._on_toolbar_dragged(QPoint(900, 900))
            self.assertTrue(monitor.contains(bar.geometry()))
            self.assertTrue(monitor.contains(palette.geometry()))
            self.assertFalse(bar.geometry().intersects(palette.geometry()))

            def pick_eraser(menu, _point):
                next(action for action in menu.actions() if action.text().startswith('橡皮擦')).trigger()

            with patch.object(actions_bar.MacVectorMenu, 'exec_', new=pick_eraser):
                QTest.mouseClick(bar.more_button, Qt.LeftButton)
            self.assertEqual(overlay.current_tool, 'eraser')
            self.assertFalse(palette.isVisible())
            self.assertTrue(bar.save_button.isVisible())
            self.assertTrue(bar.copy_button.isVisible())
            QTest.mouseClick(bar.copy_button, Qt.LeftButton)
            self.assertEqual([result[3] for result in results], ['copy'])

    def test_pin_annotation_toolbars_fit_the_negative_monitor_work_area(self):
        monitor = QRect(-400, 100, 400, 300)
        with patch.object(PinWindow, 'show'):
            pin = PinWindow(self.image.scaled(240, 150), QPoint(-260, 280), self.config)
        pin.setAttribute(Qt.WA_DontShowOnScreen)
        self.windows.append(pin)
        main_init = actions_bar.ActionsBar.__init__
        palette_init = actions_bar.ColorPalette.__init__

        def init_main(bar, *args, **kwargs):
            main_init(bar, *args, **kwargs)
            bar.setAttribute(Qt.WA_DontShowOnScreen)

        def init_palette(bar, *args, **kwargs):
            palette_init(bar, *args, **kwargs)
            bar.setAttribute(Qt.WA_DontShowOnScreen)

        with patch.object(actions_bar.ActionsBar, '__init__', new=init_main), \
                patch.object(actions_bar.ColorPalette, '__init__', new=init_palette), \
                patch('pin_window.get_monitor_rect_at', return_value=monitor) as lookup, \
                patch.object(pin, 'show_hud'):
            pin.toggle_mark_edit_mode()
            bar, palette = pin.actions_bar, pin.palette_bar
            self.assertTrue(bar.isVisible() and palette.isVisible())
            self.assertTrue(monitor.contains(bar.geometry()), bar.geometry())
            self.assertTrue(monitor.contains(palette.geometry()), palette.geometry())
            self.assertFalse(bar.geometry().intersects(palette.geometry()))
            self.assertTrue(lookup.call_args.kwargs['work_area'])
            pin._on_bar_dragged(QPoint(-900, -900))
            self.assertTrue(monitor.contains(bar.geometry()))
            self.assertTrue(monitor.contains(palette.geometry()))
            with patch.object(pin, 'save_to_file') as save:
                QTest.mouseClick(bar.save_button, Qt.LeftButton)
                save.assert_called_once_with()
            pin.toggle_mark_edit_mode()

    def test_cancel_does_not_change_next_normal_capture(self):
        overlay = self.overlay()
        QTest.keyClick(overlay, Qt.Key_Escape)
        normal = self.overlay(auto_ocr=False)
        results = []
        normal.captureCompleted.connect(lambda *args: results.append(args))
        self.drag(normal)
        self.assertEqual(results, [])
        self.assertTrue(normal.actions_bar.isVisible())
        normal._on_action_triggered('copy')
        self.assertEqual(results[0][3], 'copy')

    def test_delayed_requests_keep_their_own_capture_purpose(self):
        queued = []
        self.controller._do_start_capture = Mock()
        with patch('main.QTimer.singleShot', side_effect=lambda delay, callback: queued.append(callback)):
            self.controller.start_capture_with_delay(auto_ocr=True)
            self.controller.start_capture_with_delay(auto_ocr=False, auto_translate=True)
            self.assertEqual(len(queued), 1)
            queued.pop(0)()
            self.controller.start_capture_with_delay(auto_translate=True)
            queued.pop(0)()
        self.assertEqual([c.kwargs['auto_ocr'] for c in self.controller._do_start_capture.call_args_list], [True, False])
        self.assertEqual([c.kwargs['auto_translate'] for c in self.controller._do_start_capture.call_args_list], [False, True])

    def test_failed_ocr_stays_in_result_and_retry_needs_no_new_capture(self):
        with patch('pin_window.recognize_image', side_effect=RuntimeError('测试失败')):
            overlay = self.overlay(connect=True)
            self.drag(overlay)
            wait_until(lambda: self.dialogs and '识别失败' in self.dialogs[0].char_count_lbl.text())
        dialog = self.dialogs[0]
        self.assertTrue(dialog.isVisible())
        self.assertFalse(overlay.isVisible())
        with patch('pin_window.recognize_image', return_value=('重试结果', [])):
            QTest.mouseClick(dialog.retry_btn, Qt.LeftButton)
            wait_until(lambda: dialog.editor.toPlainText() == '重试结果')

    def test_keyboard_fullscreen_selection_uses_enter_for_ocr(self):
        overlay = self.overlay()
        results = []
        overlay.captureCompleted.connect(lambda *args: results.append(args))
        with patch.object(overlay, '_local_monitor_rect_at', return_value=QRect(0, 0, 320, 400)):
            QTest.keyClick(overlay, Qt.Key_A, Qt.ControlModifier)
            self.assertEqual(overlay.selection_rect.width(), 320)
            QTest.keyClick(overlay, Qt.Key_A, Qt.ControlModifier)
            self.assertEqual(overlay.selection_rect.width(), 640)
        self.assertFalse(overlay.actions_bar.isVisible())
        QTest.keyClick(overlay, Qt.Key_Return)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][3], 'ocr')

    def test_controller_passes_ocr_purpose_into_capture_overlay(self):
        self.controller.active_overlay = None
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        def create(image, geometry, detector, config, auto_ocr=False, auto_translate=False, auto_reference=False, auto_ai=False):
            self.assertFalse(auto_reference)
            self.assertFalse(auto_ai)
            return self.overlay(auto_ocr=auto_ocr, auto_translate=auto_translate)
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=create):
            self.controller._do_start_capture(restore_dock=False, auto_ocr=True)
        self.assertTrue(self.controller.active_overlay.auto_ocr)

    def test_reference_capture_cancel_restores_board_without_destroying_overlay(self):
        self.controller.active_overlay = None
        self.controller.pin_windows = []
        self.controller.reference_board = None
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        self.controller.show_reference_board = Mock()
        def create(image, geometry, detector, config, **kwargs):
            return self.overlay(**kwargs)
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=create):
            self.controller._do_start_capture(restore_dock=False, auto_reference=True)
        overlay = self.controller.active_overlay
        self.assertTrue(overlay.isVisible())
        QTest.keyClick(overlay, Qt.Key_Escape)
        wait_until(lambda: self.controller.show_reference_board.called)
        self.assertFalse(overlay.isVisible())
        self.controller.show_reference_board.assert_called_once()

    def test_reference_request_during_scheduled_capture_keeps_board_visible(self):
        board = QWidget()
        board.setAttribute(Qt.WA_DontShowOnScreen)
        self.windows.append(board)
        self.controller.reference_board = board
        self.controller.active_overlay = None
        board.show()
        with patch('main.QTimer.singleShot') as schedule:
            self.controller.start_capture()
            self.controller.capture_to_reference()
        schedule.assert_called_once()
        self.assertTrue(board.isVisible())

    def test_empty_screenshot_restores_board_and_dock_without_overlay(self):
        board = QWidget()
        board.setAttribute(Qt.WA_DontShowOnScreen)
        self.windows.append(board)
        self.controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
        self.controller.dock.show()
        board.show()
        self.controller.reference_board = board
        self.controller.show_reference_board = Mock(side_effect=board.show)
        self.controller.active_overlay = None
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        queued = []
        with patch('main.QTimer.singleShot', side_effect=lambda delay, callback: queued.append(callback)), \
                patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=QImage()), patch('main.CaptureOverlay') as overlay:
            self.controller.capture_to_reference()
            self.assertFalse(board.isVisible())
            self.assertFalse(self.controller.dock.isVisible())
            queued.pop(0)()
        overlay.assert_not_called()
        self.assertTrue(board.isVisible())
        self.assertTrue(self.controller.dock.isVisible())
        self.controller.hud_toast.show_toast.assert_called_once()

    def test_cancelled_capture_restores_dock_on_close(self):
        self.controller.active_overlay = None
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=lambda *a, **k: self.overlay(**k)):
            self.controller._do_start_capture()
        overlay = self.controller.active_overlay
        self.assertFalse(self.controller.dock.isVisible())
        QTest.keyClick(overlay, Qt.Key_Escape)
        APP.processEvents()
        self.assertTrue(self.controller.dock.isVisible())

    def test_reference_capture_adds_one_image_to_the_same_board(self):
        board = QWidget()
        board.setAttribute(Qt.WA_DontShowOnScreen)
        self.windows.append(board)
        board.add_image_async = Mock()
        board.show()
        self.controller.reference_board = board
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())

        def show_board():
            board.show()
            return board

        self.controller.show_reference_board = Mock(side_effect=show_board)
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=lambda *a, **k: self.overlay(**k)) as factory, \
                patch.object(self.config, 'save_history_record', return_value=""):
            self.controller.capture_to_reference()
            self.controller.start_capture()
            wait_until(lambda: self.controller.active_overlay is not None)
            self.drag(self.controller.active_overlay)
            wait_until(lambda: self.controller.active_overlay is None)
            factory.assert_called_once()
        self.assertTrue(board.isVisible())
        self.controller.show_reference_board.assert_called_once()
        board.add_image_async.assert_called_once()
        self.assertFalse(board.add_image_async.call_args.args[0].isNull())

    def test_record_workspace_keeps_capture_ownership_while_the_overlay_is_hidden(self):
        self.controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
        self.controller.dock.show()
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())

        def during_recording():
            APP.processEvents()
            self.assertFalse(self.controller.active_overlay.isVisible())
            self.assertTrue(self.controller._capture_in_progress())
            with patch('main.QTimer.singleShot') as scheduled:
                self.controller.start_capture()
                scheduled.assert_not_called()

        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=lambda *a, **k: self.overlay(**k)), \
                patch('capture_overlay.ScreenRecorderDialog') as recorder:
            recorder.return_value.exec_.side_effect = during_recording
            self.controller._do_start_capture()
            overlay = self.controller.active_overlay
            self.drag(overlay)
            overlay._on_action_triggered('record')
            wait_until(lambda: self.controller.active_overlay is None)
        self.assertTrue(self.controller.dock.isVisible())

    def test_open_ocr_result_is_hidden_only_for_the_next_capture(self):
        self.controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())
        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image) as grab, \
                patch('main.CaptureOverlay', side_effect=lambda *a, **k: self.overlay(**k)), \
                patch('pin_window.recognize_image', return_value=('第一张截图', [])):
            self.controller.start_capture_with_delay(auto_ocr=True)
            wait_until(lambda: self.controller.active_overlay is not None)
            self.drag(self.controller.active_overlay)
            wait_until(lambda: self.controller.active_overlay is None)
            result = self.dialogs[0]
            wait_until(lambda: result.editor.toPlainText() == '第一张截图')
            self.assertTrue(result.isVisible())
            self.assertEqual(result.windowModality(), Qt.NonModal)

            grab.side_effect = lambda *args: self.image if not result.isVisible() else QImage()
            self.controller.start_capture()
            self.assertFalse(result.isVisible())
            wait_until(lambda: self.controller.active_overlay is not None)
            self.assertEqual(grab.call_count, 2)
            self.assertFalse(result.isVisible())
            QTest.keyClick(self.controller.active_overlay, Qt.Key_Escape)
            wait_until(lambda: self.controller.active_overlay is None)
            self.assertTrue(result.isVisible())

            grab.side_effect = None
            grab.return_value = QImage()
            self.controller.start_capture()
            self.assertFalse(result.isVisible())
            wait_until(lambda: self.controller.hud_toast.show_toast.called)
            self.assertEqual(grab.call_count, 3)
        self.assertTrue(result.isVisible())
        self.assertEqual(result.editor.toPlainText(), '第一张截图')

    def test_capture_shortcut_ignores_an_open_modal_dialog(self):
        with patch.object(QApplication, 'activeModalWidget', return_value=Mock()), \
                patch('main.QTimer.singleShot') as scheduled:
            self.controller.start_capture()
        scheduled.assert_not_called()
        self.assertIsNone(self.controller.active_overlay)
        self.assertFalse(self.controller._capture_transition_pending)

    def test_long_capture_keeps_dock_hidden_until_scrolling_finishes(self):
        self.controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
        self.controller.pin_windows = []
        self.controller.detector = SimpleNamespace(snapshot_all_win_rect=Mock())

        def during_scroll():
            APP.processEvents()
            self.assertFalse(self.controller.dock.isVisible())
            self.assertTrue(self.controller._capture_in_progress())

        with patch('main.get_virtual_desktop_rect', return_value=QRect(0, 0, 640, 400)), \
                patch('main.grab_screen_rect', return_value=self.image), \
                patch('main.CaptureOverlay', side_effect=lambda *a, **k: self.overlay(**k)), \
                patch('main.LongShotDialog') as dialog, \
                patch.object(self.config, 'save_history_record', return_value=""):
            dialog.return_value.exec_.side_effect = during_scroll
            self.controller._do_start_capture()
            overlay = self.controller.active_overlay
            self.drag(overlay)
            overlay._on_action_triggered('long_shot')
            wait_until(lambda: self.controller.active_overlay is None)
        dialog.return_value.exec_.assert_called_once()
        self.assertTrue(self.controller.dock.isVisible())

    def test_copy_and_restore_work_while_history_png_is_still_encoding(self):
        encoding = threading.Event()
        release = threading.Event()
        save_image = QImage.save
        store = self.config.history_store
        rect = QRect(100, 200, self.image.width(), self.image.height())
        clipboard = Mock()
        pin = SimpleNamespace()
        self.controller._history_changed = Mock()

        def slow_save(image, *args):
            self.assertIsNot(threading.current_thread(), threading.main_thread(),
                             "截图确认在界面线程写入历史 PNG")
            encoding.set()
            release.wait(3)
            return save_image(image, *args)

        with patch.object(QImage, "save", new=slow_save), \
                patch.object(QApplication, "clipboard", return_value=clipboard), \
                patch.object(self.controller, "create_pin_window", return_value=pin) as create_pin:
            try:
                self.controller._on_capture_completed(self.image, rect, [], "copy")
                self.assertTrue(encoding.wait(1))
                clipboard.setImage.assert_called_once_with(self.image)
                self.assertEqual(store.records(), [])
                self.assertTrue(self.controller.restore_last_history_pin())
                create_pin.assert_called_once_with(self.image, rect.topLeft())
                self.assertTrue(store.update(pin.history_path, saved_path="final.png"))
                from recognition_service import record_recognition
                self.assertEqual(record_recognition(store, self.image.copy(), "截图 OCR", pin.history_path),
                                 pin.history_path)
            finally:
                release.set()
            store.close()
        [record] = store.records()
        self.assertEqual(record["image_path"], pin.history_path)
        self.assertEqual(record["saved_path"], "final.png")
        self.assertEqual(record["ocr_text"], "截图 OCR")
        self.assertEqual(QImage(pin.history_path), self.image)
        self.assertEqual(self.controller._history_changed.call_count, 2)

    def test_restore_skips_corrupt_images_and_repositions_the_next_readable_capture(self):
        store = self.config.history_store
        older = store.save(self.image, (4000, -500, 640, 400), 25)
        broken = store.save(self.image, (10, 10, 640, 400), 25)
        Path(broken).write_bytes(b"not a PNG")
        current_monitor = QRect(-1440, 0, 1440, 900)
        with patch("main.QCursor.pos", return_value=QPoint(-750, 410)), \
                patch("main.get_monitor_rect_at", return_value=current_monitor), \
                patch.object(self.controller, "create_pin_window", return_value=SimpleNamespace()) as create:
            self.assertTrue(self.controller.restore_last_history_pin())
        self.assertEqual(create.call_args.args[0], self.image)
        self.assertTrue(current_monitor.contains(create.call_args.args[1]))
        self.assertEqual(create.return_value.source_path, older)

    def test_restore_accepts_legacy_metadata_with_an_invalid_position(self):
        store = self.config.history_store
        path = store.save(self.image, (0, 0, 640, 400), 25)
        record = store.records()[0]
        meta = store.directory / record.pop("_meta_name")
        record["rect"] = ["invalid"]
        store._write(meta, record)
        with patch("main.get_monitor_rect_at", return_value=QRect(0, 0, 1024, 768)), \
                patch.object(self.controller, "create_pin_window", return_value=SimpleNamespace()) as create:
            self.assertTrue(self.controller.restore_last_history_pin())
        self.assertEqual(create.return_value.history_path, path)

    def test_restore_reports_when_all_history_images_are_unreadable(self):
        broken = self.config.history_store.save(self.image, (20, 20, 640, 400), 25)
        Path(broken).write_bytes(b"not an image")
        with patch.object(self.controller, "create_pin_window") as create:
            self.assertFalse(self.controller.restore_last_history_pin())
            create.assert_not_called()
        self.controller.hud_toast.show_toast.assert_called_once()
        self.assertIn("没有可恢复的截图", self.controller.hud_toast.show_toast.call_args.args[0])

    def test_history_menu_measures_fresh_records_and_keeps_last_one_clickable(self):
        menu = self.controller.build_history_menu(self.controller.dock)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        full = APP.primaryScreen().geometry()
        row = menu.actionGeometry(menu.actions()[0]).height()
        # 6 行可见，但还要给上下阴影和分隔线留出空间，收紧行距后应刚好放得下。
        area = QRect(0, 0, full.width(), row * 6)
        screen = SimpleNamespace(geometry=lambda: full, availableGeometry=lambda: area)
        records = [dict(title=f'参考图 {i}', image_path=f'{i}.png') for i in range(5)]
        try:
            with patch.object(menu, 'screen', return_value=screen), \
                    patch.object(self.config, 'list_history_records', side_effect=[records, records[:1], records]), \
                    patch.object(self.controller, 'pin_from_file') as pin:
                for expected in (5, 1, 5):
                    menu.popup(area.bottomRight())
                    last = menu.actions()[-1]
                    rect = menu.actionGeometry(last)
                    self.assertTrue(menu.rect().contains(rect))
                    self.assertEqual(rect.height() == row, expected == 1)
                    QTest.mouseClick(menu, Qt.LeftButton, pos=rect.center())
                    pin.assert_called_with(f'{expected - 1}.png')
                self.assertEqual(pin.call_count, 3)
        finally:
            menu.close()
            menu.deleteLater()

    def test_long_history_title_leaves_space_for_dimensions_and_keeps_original_action(self):
        menu = self.controller.build_history_menu(self.controller.dock)
        menu.setAttribute(Qt.WA_DontShowOnScreen)
        area = QRect(0, 0, actions_bar.S(320), actions_bar.S(180))
        screen = SimpleNamespace(geometry=APP.primaryScreen().geometry, availableGeometry=lambda: area)
        title = '这是一个名称很长的截图' * 8 + '第 42 张'
        record = dict(title=title, width=1024, height=2048, image_path='original.png')
        try:
            with patch.object(menu, 'screen', return_value=screen), \
                    patch.object(self.config, 'list_history_records', return_value=[record]), \
                    patch.object(self.controller, 'pin_from_file') as pin:
                menu.popup(area.topLeft())
                last = menu.actions()[-1]
                self.assertTrue(last.text().startswith(title))
                menu.setActiveAction(last)
                with patch.object(actions_bar, 'draw_aligned_text') as draw:
                    menu.grab()
                texts = [(call.args[1], call.args[2]) for call in draw.call_args_list]
                title_rect, shown = next(info for info in texts if info[1].startswith('这是'))
                badge, = [rect for rect, text in texts if text == '1024 × 2048 px']
                self.assertLess(title_rect.right(), badge.left())
                self.assertTrue(QRectF(menu.rect()).contains(badge))
                self.assertIn('…', shown)
                self.assertTrue(shown.endswith('42 张'))
                QTest.mouseClick(menu, Qt.LeftButton, pos=badge.center().toPoint())
                pin.assert_called_once_with('original.png')
        finally:
            menu.close()
            menu.deleteLater()

    def test_reopening_history_menu_shows_and_pins_the_newest_capture(self):
        tray = main.MacVectorMenu(parent=self.controller.dock)
        menu = self.controller.build_history_menu(tray)
        self.controller.tray_menu = tray
        self.controller.tray_history_menu = menu
        self.controller._rebuild_tray_menu()
        self.controller._rebuild_tray_menu()
        self.assertEqual([action.menu() for action in tray.actions() if action.menu()], [menu])
        menu.aboutToShow.emit()
        self.assertIn("（暂无历史截图记录）", [action.text() for action in menu.actions()])
        store = self.config.history_store
        writing, release = threading.Event(), threading.Event()
        write_image = store._write_image

        def blocked_write(*args):
            writing.set()
            release.wait(3)
            return write_image(*args)

        with patch.object(store, "_write_image", side_effect=blocked_write):
            try:
                path = self.controller._queue_capture_history(self.image, QRect(0, 0, 640, 400))
                self.assertTrue(writing.wait(1))
                self.assertTrue(store.update(path, title="刚复制的截图"))
                menu.aboutToShow.emit()
                rows = [action for action in menu.actions() if action.text().startswith("刚复制的截图")]
                self.assertEqual(len(rows), 1, "菜单重开后仍在显示旧记录")
                pin = SimpleNamespace()
                with patch.object(self.controller, "create_pin_window", return_value=pin) as create:
                    rows[0].trigger()
                self.assertEqual(create.call_args.args[0], self.image)
                self.assertEqual(pin.history_path, path)
            finally:
                release.set()
                store.close()
        menu.aboutToShow.emit()
        rows = [action for action in menu.actions() if action.text().startswith("刚复制的截图")]
        self.assertEqual(len(rows), 1)
        persisted_pin = SimpleNamespace()
        with patch.object(self.controller, "create_pin_window", return_value=persisted_pin):
            rows[0].trigger()
        self.assertEqual(persisted_pin.source_path, path)

    def test_pin_save_result_keeps_the_history_association_at_submission(self):
        with patch.object(PinWindow, "show"):
            pin = PinWindow(self.image, QPoint(20, 20), self.config)
        self.windows.append(pin)
        pin.save_handler = Mock()
        rect = (20, 20, self.image.width(), self.image.height())
        original = self.config.save_history_record(self.image, rect)
        current = self.config.save_history_record(self.image, rect)
        pin.history_path = original
        pin.save_to_file()
        pin.history_path = current
        pin.save_handler.call_args.args[1]("输出文件.png")
        records = {record["image_path"]: record for record in self.config.list_history_records()}
        self.assertEqual(records[original]["saved_path"], "输出文件.png")
        self.assertNotIn("saved_path", records[current])

    def test_screenshot_pin_history_keeps_mosaic_and_live_pin_remains_editable(self):
        self.controller.pin_windows = []
        for y in range(52, 86):
            self.image.setPixelColor(52, y, QColor('black'))
        overlay = self.overlay(auto_ocr=False, connect=True)
        self.drag(overlay)
        overlay.annotation_history.append(AnnotationItem(
            tool='mosaic_rect', start=QPointF(12, 8), end=QPointF(68, 65)))
        expected = overlay.render_final_crop().convertToFormat(QImage.Format_ARGB32)

        with patch.object(PinWindow, 'show'):
            overlay._on_action_triggered('pin')
        pin, = self.controller.pin_windows
        self.windows.append(pin)
        self.assertEqual([item.tool for item in pin.annotations], ['mosaic_rect'])
        self.assertNotEqual(expected, pin.base_qimg.convertToFormat(QImage.Format_ARGB32))
        pin.close_pin()
        self.config.history_store.close()
        restored = QImage(pin.history_path).convertToFormat(QImage.Format_ARGB32)
        self.assertEqual(restored, expected)

    def test_window_close_cleans_annotation_tools_without_losing_pending_save(self):
        self.controller.pin_windows = []
        with patch.object(PinWindow, 'show'):
            pin = self.controller.create_pin_window(self.image, QPoint(20, 20))
        self.windows.append(pin)
        pin.setAttribute(Qt.WA_DontShowOnScreen)
        pin.show()
        toolbar, palette = QWidget(None, Qt.Tool), QWidget(None, Qt.Tool)
        self.windows.extend((toolbar, palette))
        for window in (toolbar, palette):
            window.setAttribute(Qt.WA_DontShowOnScreen)
            window.show()
        pin.actions_bar = toolbar
        pin.palette_bar = palette

        closed = Mock()
        pin.closed.connect(closed)
        pin.history_path = self.config.save_history_record(self.image, (20, 20, 640, 400))
        pin.save_handler = Mock()
        pin.save_to_file()
        finish_save = pin.save_handler.call_args.args[1]

        self.assertTrue(pin.close())
        self.assertFalse(toolbar.isVisible())
        self.assertFalse(palette.isVisible())
        self.assertEqual(self.controller.pin_windows, [])
        pin.close_pin()
        closed.assert_called_once_with(pin)
        finish_save('关闭后保存成功.png')
        record, = self.config.list_history_records()
        self.assertEqual(record['saved_path'], '关闭后保存成功.png')

    def test_gdi_errors_do_not_return_an_opaque_black_capture(self):
        from win_utils import grab_screen_rect
        for bitblt_ok, rows in ((False, 4), (True, 2)):
            with self.subTest(bitblt_ok=bitblt_ok, rows=rows), \
                    patch('win_utils._init_win32_signatures'), \
                    patch('win_utils.user32') as user, patch('win_utils.gdi32') as gdi:
                user.GetDC.return_value = 10
                gdi.CreateCompatibleDC.return_value = 20
                gdi.CreateCompatibleBitmap.return_value = 30
                gdi.SelectObject.side_effect = (40, 30)
                gdi.BitBlt.return_value = bitblt_ok
                gdi.GetDIBits.return_value = rows
                self.assertTrue(grab_screen_rect(0, 0, 4, 4).isNull())
                user.ReleaseDC.assert_called_once_with(0, 10)
                gdi.DeleteDC.assert_called_once_with(20)
                gdi.DeleteObject.assert_called_once_with(30)
                self.assertEqual(gdi.GetDIBits.call_count, int(bitblt_ok))

    def test_gdi_copies_owned_opaque_pixels_after_deselecting_bitmap(self):
        from win_utils import grab_screen_rect
        with patch('win_utils._init_win32_signatures'), \
                patch('win_utils.user32') as user, patch('win_utils.gdi32') as gdi:
            user.GetDC.return_value = 10
            gdi.CreateCompatibleDC.return_value = 20
            gdi.CreateCompatibleBitmap.return_value = 30
            gdi.SelectObject.side_effect = (40, 30)
            gdi.BitBlt.return_value = True

            def read_pixels(hdc, bitmap, start, height, pixels, bmi, usage):
                gdi.SelectObject.assert_called_with(20, 40)
                data = bytes((33, 22, 11, 0)) * 12
                ctypes.memmove(pixels, data, len(data))
                return height

            gdi.GetDIBits.side_effect = read_pixels
            captured = grab_screen_rect(0, 0, 4, 3)
        self.assertEqual(captured.pixelColor(1, 1).getRgb(), (11, 22, 33, 255))

if __name__ == '__main__':
    unittest.main(verbosity=2)
