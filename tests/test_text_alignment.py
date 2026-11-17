"""验证真实字形像素的中心，防止再次按字体行框把中文文案画低。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from unittest.mock import patch
import main
from PyQt5.QtCore import Qt, QRectF
from PyQt5.QtGui import QImage, QPainter, QColor
from PyQt5.QtWidgets import QApplication
from ui_theme import draw_aligned_text, make_font

APP = QApplication.instance() or QApplication([])


class TextAlignmentTests(unittest.TestCase):
    def test_visible_glyphs_share_the_icon_center_at_different_dpi(self):
        for scale in (1, 1.25, 1.5, 2):
            for text in ('添加图片', '截图问 AI', '导出 PNG', 'Settings', 'gyp'):
                for bold in (False, True):
                    with self.subTest(scale=scale, text=text, bold=bold), patch('ui_theme._scale_cache', scale):
                        image = QImage(360, 100, QImage.Format_ARGB32_Premultiplied)
                        image.fill(Qt.transparent)
                        painter = QPainter(image)
                        painter.setFont(make_font(12, bold))
                        painter.setPen(QColor('black'))
                        rect = QRectF(10, 15, 340, 60)
                        draw_aligned_text(painter, rect, text)
                        painter.end()
                        rows = [y for y in range(100) if any(image.pixelColor(x, y).alpha() > 100 for x in range(360))]
                        self.assertTrue(rows)
                        # 每个像素的中心是 y+.5；允许栅格化最多 1 个物理像素的取整误差。
                        visible_center = (rows[0]+rows[-1]+1)/2
                        self.assertLessEqual(abs(visible_center-rect.center().y()), 1)

    def test_drawing_preserves_existing_painter_state(self):
        image = QImage(100, 100, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        painter.setClipRect(QRectF(5, 5, 80, 80))
        clip = painter.clipBoundingRect()
        draw_aligned_text(painter, QRectF(10, 10, 60, 30), '保存', Qt.AlignHCenter)
        self.assertEqual(painter.clipBoundingRect(), clip)
        painter.end()


if __name__ == '__main__':
    unittest.main()
