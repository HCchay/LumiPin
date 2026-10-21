"""结果窗口跟随截图来源，覆盖负坐标屏、跨屏、边缘与首次显示动画。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QDialog
from PyQt5 import sip
from pin_window import OcrResultDialog
from pro_features import ProHudDialog, TranslateDialog
from window_layout import fit_dialog_to_screen, set_dialog_anchor

APP = QApplication.instance() or QApplication([])


class ResultPositionTests(unittest.TestCase):
    def dialog(self, cls=QDialog, *args, **kwargs):
        dialog = cls(*args, **kwargs)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(lambda: sip.delete(dialog))
        return dialog

    def test_center_on_source_and_keep_manual_position_on_refit(self):
        dialog = self.dialog()
        source = QRect(1000, 500, 200, 100)
        set_dialog_anchor(dialog, source)
        area = QRect(0, 0, 1920, 1080)
        fit_dialog_to_screen(dialog, QSize(600, 400), area)
        self.assertEqual(dialog.geometry().center(), source.center())
        dialog.move(220, 120)
        fit_dialog_to_screen(dialog, QSize(600, 400), area)
        self.assertEqual(dialog.pos(), QPoint(220, 120))

    def test_edges_negative_coordinates_and_large_dialog(self):
        area = QRect(-1366, -100, 1366, 728)
        for corner in (area.topLeft(), area.topRight(), area.bottomLeft(), area.bottomRight()):
            for size in (QSize(600, 400), QSize(1568, 1228)):
                dialog = self.dialog()
                set_dialog_anchor(dialog, QRect(corner, QSize(20, 20)))
                safe = fit_dialog_to_screen(dialog, size, area)
                self.assertTrue(safe.contains(dialog.geometry()), str(dialog.geometry()))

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
        source = QRect(area.center()-QPoint(60, 30), QSize(120, 60))
        for cls, args in ((OcrResultDialog, ('测试',)), (TranslateDialog, (QImage(), 'test'))):
            with patch('pro_features.QTimer.singleShot'):
                dialog = self.dialog(cls, *args)
            set_dialog_anchor(dialog, source)
            dialog.show()
            safe = area.adjusted(8, 8, -8, -8)
            self.assertTrue(safe.contains(dialog.geometry()), str(dialog.geometry()))
            self.assertLessEqual((dialog.geometry().center()-source.center()).manhattanLength(), 2)
            animation = dialog._lumipin_enter_anim
            self.assertEqual(animation.animationCount(), 1)  # 只有淡入，没有改变位置的动画。
            self.assertEqual(dialog.pos(), dialog._lumipin_target_pos)
            dialog.hide()

    def test_nested_translation_inherits_original_source(self):
        parent = self.dialog(ProHudDialog)
        source = QRect(-1600, 200, 300, 200)
        set_dialog_anchor(parent, source)
        with patch('pro_features.QTimer.singleShot'):
            child = self.dialog(TranslateDialog, QImage(), 'test', parent=parent)
        self.assertEqual(child._lumipin_source_rect, source)
        source.moveLeft(0)
        self.assertEqual(child._lumipin_source_rect.x(), -1600)


if __name__ == '__main__':
    unittest.main(verbosity=2)
