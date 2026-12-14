"""结果窗口跟随截图来源，覆盖负坐标屏、跨屏、边缘与首次显示动画。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QDialog
from PyQt5.QtTest import QTest
from PyQt5 import sip
from pin_window import OcrResultDialog
from pro_features import ProHudDialog, TranslateDialog
from window_layout import beside_source, fit_dialog_to_screen, set_dialog_anchor
import ui_theme

APP = QApplication.instance() or QApplication([])


class ResultPositionTests(unittest.TestCase):
    def setUp(self):
        # 位置测试只测界面。翻译启动由窗口自己的定时器触发，屏蔽启动方法而非全局 QTimer。
        self.enterContext(patch.object(TranslateDialog, '_init_ocr_and_translate', return_value=None))
        request = self.enterContext(patch('pro_features.translate_text_cached', return_value='模拟译文'))
        self.addCleanup(request.assert_not_called)

    def dialog(self, cls=QDialog, *args, **kwargs):
        dialog = cls(*args, **kwargs)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(lambda: sip.delete(dialog))
        return dialog

    def test_toast_wraps_long_paths_inside_a_secondary_monitor(self):
        old = ui_theme._scale_cache
        ui_theme._scale_cache = 1.5
        self.addCleanup(setattr, ui_theme, '_scale_cache', old)
        toast = self.dialog(main.HudToastWidget)
        area = QRect(-900, 70, 640, 380)
        retry = Mock()
        path = 'C:\\' + ('a' * 230) + '.png'
        with patch('main.get_monitor_rect_at', return_value=area):
            toast.show_toast('移动未完成', '目标暂不可用', on_retry=retry)
            short_height = toast.height()
            toast.show_toast('移动未完成', '文件路径\n' + path, on_retry=retry)
        self.assertTrue(area.contains(toast.geometry()), toast.geometry())
        self.assertGreater(toast.height(), short_height)
        self.assertTrue(toast.rect().contains(toast._retry_button.geometry()))
        self.assertFalse(toast._subtitle_rect.intersects(toast._retry_button.geometry()))
        toast._retry_button.click()
        retry.assert_called_once_with()

    def test_overflowing_toast_can_copy_the_full_message_without_losing_retry(self):
        toast = self.dialog(main.HudToastWidget)
        area = QRect(0, 0, 800, 460)
        title = '参考画布保存失败'
        detail = '详情\n' + '此段需要保留以便核对文件。\n' * 120
        retry = Mock()
        with patch('main.get_monitor_rect_at', return_value=area), patch.object(QApplication, 'clipboard') as clipboard:
            toast.show_toast(title, detail, on_retry=retry)
            self.assertTrue(area.contains(toast.geometry()))
            self.assertTrue(toast._copy_button.isVisible())
            self.assertFalse(toast._copy_button.geometry().intersects(toast._retry_button.geometry()))
            toast._copy_button.click()
            clipboard.return_value.setText.assert_called_once_with(title + '\n' + detail)
            retry.assert_not_called()
            toast._retry_button.click()
            retry.assert_called_once_with()
            toast.show_toast('已保存')
            self.assertTrue(toast._copy_button.isHidden())
            self.assertTrue(toast._retry_button.isHidden())

    def test_result_size_tracks_short_long_and_edited_content(self):
        old = ui_theme._scale_cache
        ui_theme._scale_cache = 1
        self.addCleanup(setattr, ui_theme, '_scale_cache', old)
        for cls, args in ((OcrResultDialog, ('短句',)), (TranslateDialog, (QImage(), 'test'))):
            dialog = self.dialog(cls, *args)
            editor = dialog.editor if cls is OcrResultDialog else dialog.dst_edit
            editor.setPlainText('请点击保存。')
            dialog.show()
            QTest.qWait(230)
            compact = dialog.size()
            self.assertLessEqual(compact.width(), 520)
            self.assertLess(compact.height(), 390)
            self.assertEqual(editor.verticalScrollBar().maximum(), 0)
            editor.setPlainText('这是一段较长内容，需要自动换行并在超出窗口高度后滚动查看。\n'*100)
            QTest.qWait(230)
            self.assertGreater(dialog.height(), compact.height())
            self.assertGreater(editor.verticalScrollBar().maximum(), 0)
            editor.setPlainText('请点击保存。')
            QTest.qWait(230)
            self.assertEqual(dialog.size(), compact)
            dialog.hide()

    def test_source_expansion_and_preview_remain_usable_at_high_scale(self):
        old = ui_theme._scale_cache
        self.addCleanup(setattr, ui_theme, '_scale_cache', old)
        image = QImage(300, 150, QImage.Format_RGB32)
        image.fill(Qt.white)
        area = QRect(0, 0, 1366, 728)
        for scale in (1, 1.5, 2):
            ui_theme._scale_cache = scale
            for cls, args in ((OcrResultDialog, ('短句', image)), (TranslateDialog, (image, 'test'))):
                dialog = self.dialog(cls, *args)
                set_dialog_anchor(dialog, QRect(30, 80, 200, 100))
                with patch('window_layout.dialog_work_area', return_value=area):
                    dialog.show()
                    editor = dialog.editor if cls is OcrResultDialog else dialog.dst_edit
                    editor.setPlainText('需要对照的内容。\n'*25)
                    QTest.qWait(230)
                    if cls is OcrResultDialog:
                        self.assertTrue(dialog.preview_lbl.isHidden())
                        dialog.preview_toggle.click()
                    else:
                        dialog.source_toggle.click()
                    QTest.qWait(230)
                    self.assertTrue(area.adjusted(8, 8, -8, -8).contains(dialog.geometry()), (scale, cls.__name__, dialog.geometry(), dialog.minimumSize()))
                    copy_rect = QRect(dialog.copy_btn.mapTo(dialog, QPoint()), dialog.copy_btn.size())
                    self.assertTrue(dialog.rect().contains(copy_rect), (scale, copy_rect, dialog.size()))
                    self.assertGreaterEqual(editor.height(), ui_theme.S(40))
                    dialog.hide()

    def test_long_results_use_scroll_in_the_space_above_a_wide_screenshot(self):
        self.enterContext(patch.object(ui_theme, '_scale_cache', 1))
        area = QRect(0, 0, 1280, 800)
        source = QRect(190, 375, 900, 315)
        with patch('window_layout.dialog_work_area', return_value=area):
            for cls, args in ((OcrResultDialog, ('短句',)), (TranslateDialog, (QImage(), 'test'))):
                with self.subTest(dialog=cls.__name__):
                    dialog = self.dialog(cls, *args)
                    set_dialog_anchor(dialog, source)
                    dialog.show()
                    QTest.qWait(240)
                    editor = dialog.editor if cls is OcrResultDialog else dialog.dst_edit
                    editor.setPlainText('简短结果。')
                    QTest.qWait(200)
                    short_height = dialog.height()
                    self.assertLess(dialog.geometry().bottom(), source.top())
                    editor.setPlainText('模拟较长的结果，需要滚动阅读和对照。\n' * 100)
                    QTest.qWait(250)
                    self.assertGreater(dialog.height(), short_height)
                    self.assertLess(dialog.geometry().bottom(), source.top())
                    self.assertGreater(editor.verticalScrollBar().maximum(), 0)
                    button = QRect(dialog.copy_btn.mapTo(dialog, QPoint()), dialog.copy_btn.size())
                    self.assertTrue(dialog.rect().contains(button))
                    self.assertTrue(area.adjusted(8, 8, -8, -8).contains(dialog.geometry()))
                    dialog.hide()

    def test_result_stays_on_its_initial_side_when_more_text_needs_width(self):
        self.enterContext(patch.object(ui_theme, '_scale_cache', 1))
        area = QRect(0, 0, 1460, 900)
        source = QRect(720, 300, 230, 140)
        dialog = self.dialog(OcrResultDialog, '短句')
        set_dialog_anchor(dialog, source)
        with patch('window_layout.dialog_work_area', return_value=area):
            dialog.show()
            QTest.qWait(240)
            self.assertGreater(dialog.x(), source.right())
            initial_width = dialog.width()
            dialog.editor.setPlainText('同一行较长的文本' * 32)
            QTest.qWait(250)
            self.assertGreater(dialog.width(), initial_width)
            self.assertGreater(dialog.x(), source.right())
            self.assertTrue(area.adjusted(8, 8, -8, -8).contains(dialog.geometry()))
            dialog.hide()

    def test_resizing_result_preserves_manually_moved_position(self):
        dialog = self.dialog(OcrResultDialog, '短句')
        set_dialog_anchor(dialog, QRect(50, 80, 150, 100))
        with patch('window_layout.dialog_work_area', return_value=QRect(0, 0, 1920, 1080)):
            dialog.show()
            dialog._lumipin_enter_anim.stop()
            QTest.mousePress(dialog, Qt.LeftButton, pos=QPoint(20, 15))
            from PyQt5.QtGui import QMouseEvent
            from PyQt5.QtCore import QEvent, QPointF
            move = QMouseEvent(QEvent.MouseMove, QPointF(20, 15), QPointF(420, 215),
                               Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
            dialog.mouseMoveEvent(move)
            QTest.mouseRelease(dialog, Qt.LeftButton, pos=QPoint(20, 15))
            self.assertTrue(dialog._lumipin_user_positioned)
            dialog.move(400, 200)
            position = dialog.pos()
            dialog.editor.setPlainText('较长的识别结果。\n'*50)
            QTest.qWait(230)
            self.assertEqual(dialog.pos(), position)
            dialog.hide()

    def test_beside_source_and_keep_manual_position_on_refit(self):
        dialog = self.dialog()
        source = QRect(1000, 500, 200, 100)
        set_dialog_anchor(dialog, source)
        area = QRect(0, 0, 1920, 1080)
        fit_dialog_to_screen(dialog, QSize(600, 400), area)
        self.assertEqual(dialog.x(), source.right()+13)
        self.assertFalse(dialog.geometry().intersects(source))
        dialog.move(220, 120)
        fit_dialog_to_screen(dialog, QSize(600, 400), area)
        self.assertEqual(dialog.pos(), QPoint(220, 120))

    def test_resize_animation_is_fast_continuous_and_retargets_from_current_frame(self):
        dialog = self.dialog(ProHudDialog)
        dialog.setGeometry(200, 150, 460, 250)
        dialog.show()
        dialog._lumipin_enter_anim.stop()
        dialog.setGeometry(200, 150, 460, 250)
        area = QRect(0, 0, 1920, 1080)
        start = QRect(dialog.geometry())
        fit_dialog_to_screen(dialog, QSize(640, 540), area, animate=True)
        animation = dialog._lumipin_resize_anim
        self.assertEqual(animation.duration(), 100)
        self.assertEqual(dialog.geometry(), start)
        animation.pause()
        frames = []
        for ms in (20, 40, 60):
            animation.setCurrentTime(ms)
            frames.append(dialog.height())
            self.assertTrue(area.contains(dialog.geometry()))
        self.assertEqual(frames, sorted(frames))
        self.assertTrue(start.height() < frames[0] < frames[-1] < 540)
        intermediate = QRect(dialog.geometry())
        fit_dialog_to_screen(dialog, QSize(480, 280), area, animate=True)
        self.assertEqual(animation.startValue(), intermediate)
        self.assertEqual(dialog.geometry(), intermediate)
        animation.pause()
        animation.setCurrentTime(100)
        self.assertEqual(dialog.size(), QSize(480, 280))
        fit_dialog_to_screen(dialog, QSize(640, 540), area, animate=True)
        dialog.hide()
        self.assertEqual(animation.state(), animation.Stopped)

    def test_edges_negative_coordinates_and_large_dialog(self):
        area = QRect(-1366, -100, 1366, 728)
        for corner in (area.topLeft(), area.topRight(), area.bottomLeft(), area.bottomRight()):
            for size in (QSize(600, 400), QSize(1568, 1228)):
                dialog = self.dialog()
                set_dialog_anchor(dialog, QRect(corner, QSize(20, 20)))
                safe = fit_dialog_to_screen(dialog, size, area)
                self.assertTrue(safe.contains(dialog.geometry()), str(dialog.geometry()))

    def test_each_side_avoids_source_when_space_is_available(self):
        safe = QRect(8, 8, 1584, 884)
        size = QSize(600, 400)
        cases = [(QRect(30, 200, 300, 200), 'right'),
                 (QRect(1260, 200, 300, 200), 'left'),
                 (QRect(400, 30, 800, 200), 'bottom'),
                 (QRect(400, 660, 800, 200), 'top')]
        for source, side in cases:
            rect = QRect(beside_source(source, size, safe), size)
            self.assertTrue(safe.contains(rect))
            self.assertFalse(rect.intersects(source))
            if side == 'right':
                self.assertEqual(rect.left(), source.right()+13)
            elif side == 'left':
                self.assertEqual(rect.right(), source.left()-13)
            elif side == 'bottom':
                self.assertEqual(rect.top(), source.bottom()+13)
            else:
                self.assertEqual(rect.bottom(), source.top()-13)

    def test_crowded_screen_minimizes_overlap_against_all_possible_positions(self):
        safe = QRect(-20, 5, 30, 25)
        size = QSize(19, 18)
        for source in (QRect(-16, 9, 22, 17), QRect(-25, 0, 40, 40), QRect(-18, 7, 15, 15)):
            def covered(rect):
                overlap = rect.intersected(source)
                return max(0, overlap.width())*max(0, overlap.height())
            rect = QRect(beside_source(source, size, safe), size)
            minimum = min(covered(QRect(QPoint(x, y), size))
                          for x in range(safe.left(), safe.right()-size.width()+2)
                          for y in range(safe.top(), safe.bottom()-size.height()+2))
            self.assertTrue(safe.contains(rect))
            self.assertEqual(covered(rect), minimum)

    def test_cross_screen_uses_largest_source_overlap_not_cursor(self):
        left = QRect(-1920, 0, 1920, 1080)
        right = QRect(0, 0, 2560, 1440)
        screens = [SimpleNamespace(geometry=lambda: left, availableGeometry=lambda: left),
                   SimpleNamespace(geometry=lambda: right, availableGeometry=lambda: right)]
        dialog = self.dialog()
        set_dialog_anchor(dialog, QRect(-100, 200, 900, 400))
        with patch('window_layout.QGuiApplication.screens', return_value=screens), \
                patch('window_layout.QCursor.pos', side_effect=AssertionError('不应按鼠标定位')):
            safe = fit_dialog_to_screen(dialog, QSize(700, 500))
        self.assertEqual(safe, right.adjusted(8, 8, -8, -8))
        self.assertTrue(safe.contains(dialog.geometry()))

    def test_real_ocr_and_translation_show_at_source_without_slide(self):
        area = APP.primaryScreen().availableGeometry()
        source = QRect(area.topLeft()+QPoint(25, 25), QSize(120, 60))
        for cls, args in ((OcrResultDialog, ('测试',)), (TranslateDialog, (QImage(), 'test'))):
            dialog = self.dialog(cls, *args)
            set_dialog_anchor(dialog, source)
            dialog.show()
            safe = area.adjusted(8, 8, -8, -8)
            self.assertTrue(safe.contains(dialog.geometry()), str(dialog.geometry()))
            self.assertFalse(dialog.geometry().intersects(source))
            animation = dialog._lumipin_enter_anim
            self.assertEqual(animation.animationCount(), 1)  # 只有淡入，没有改变位置的动画。
            self.assertEqual(dialog.pos(), dialog._lumipin_target_pos)
            dialog.hide()

    def test_nested_translation_inherits_original_source(self):
        parent = self.dialog(ProHudDialog)
        source = QRect(-1600, 200, 300, 200)
        set_dialog_anchor(parent, source)
        child = self.dialog(TranslateDialog, QImage(), 'test', parent=parent)
        self.assertEqual(child._lumipin_source_rect, source)
        source.moveLeft(0)
        self.assertEqual(child._lumipin_source_rect.x(), -1600)

    def test_exec_schedules_delete_later_on_parented_hud_dialogs(self):
        from PyQt5.QtWidgets import QWidget
        host = QWidget()
        self.addCleanup(host.deleteLater)
        for cls, args in ((OcrResultDialog, ('结果', QImage(), host)), (main.DarkHudDialog, (host,))):
            dialog = cls(*args)
            with patch.object(QDialog, 'exec_', return_value=QDialog.Accepted):
                self.assertEqual(dialog.exec_(), QDialog.Accepted)
            QTest.qWait(10)
            self.assertTrue(sip.isdeleted(dialog))


if __name__ == '__main__':
    unittest.main(verbosity=2)
