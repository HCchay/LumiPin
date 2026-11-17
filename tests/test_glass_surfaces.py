"""玻璃材质的像素边界、正文对比度与 DPI 回归，不读取真实桌面。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from unittest.mock import patch
import main
from PyQt5.QtCore import Qt, QRectF
from PyQt5.QtGui import QImage, QColor, QPainter
from PyQt5.QtWidgets import QApplication
from glass_surfaces import paint_surface, paint_control
from ui_theme import paint_hud_card

APP = QApplication.instance() or QApplication([])


def luminance(color):
    rgb = [v/255 for v in (color.red(), color.green(), color.blue())]
    linear = [v/12.92 if v <= .04045 else ((v+.055)/1.055)**2.4 for v in rgb]
    return sum(a*b for a, b in zip(linear, (.2126, .7152, .0722)))


class GlassTests(unittest.TestCase):
    def test_transparent_corners_and_readable_centers_at_all_scales(self):
        for dark in (False, True):
            for scale in (1, 1.5, 2):
                with self.subTest(dark=dark, scale=scale):
                    image = QImage(int(360*scale), int(240*scale), QImage.Format_ARGB32_Premultiplied)
                    image.fill(Qt.transparent)
                    painter = QPainter(image)
                    paint_surface(painter, QRectF(image.rect()), 18*scale, dark, 248, scale)
                    painter.end()
                    self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
                    center = image.pixelColor(image.width()//2, image.height()//2)
                    self.assertGreaterEqual(center.alpha(), 230)
                    self.assertLess(center.alpha(), 255)
                    # 对最不利桌面底色合成后，主文字保持至少 7:1 对比度。
                    bg = 255 if dark else 0
                    opacity = center.alphaF()
                    composite = QColor(*[round(v*opacity+bg*(1-opacity)) for v in center.getRgb()[:3]])
                    fg = QColor('#f5f5f7' if dark else '#1d1d1f')
                    lum = sorted((luminance(fg), luminance(composite)))
                    self.assertGreater((lum[1]+.05)/(lum[0]+.05), 7)
                    self.assertGreater(image.pixelColor(image.width()//2, int(1*scale)).lightness(), center.lightness())

    def test_existing_hud_entry_points_use_shared_surface(self):
        image = QImage(300, 200, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        for dark in (False, True):
            with patch('glass_surfaces.paint_surface') as surface:
                paint_hud_card(painter, QRectF(10, 10, 280, 180), 14, shadow=False, dark=dark)
                self.assertEqual(surface.call_count, 1)
                self.assertEqual(surface.call_args.args[3], dark)
        painter.end()

    def test_controls_preserve_transparent_corners_and_painter_state(self):
        for active in (False, True):
            image = QImage(120, 40, QImage.Format_ARGB32_Premultiplied)
            image.fill(Qt.transparent)
            painter = QPainter(image)
            painter.setOpacity(.8)
            pen = painter.pen()
            paint_control(painter, QRectF(0, 0, 120, 40), 9, QColor('#0071e3'), QColor('#808080'), False, active=active)
            self.assertEqual(painter.opacity(), .8)
            self.assertEqual(painter.pen(), pen)
            painter.end()
            self.assertEqual(image.pixelColor(0, 0).alpha(), 0)

    def test_zero_alpha_and_empty_surfaces_do_not_paint(self):
        image = QImage(30, 30, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        paint_surface(painter, QRectF(0, 0, 30, 30), 8, False, 0)
        paint_surface(painter, QRectF(), 8, False, 250)
        painter.end()
        self.assertEqual(image.pixelColor(15, 15).alpha(), 0)


if __name__ == '__main__':
    unittest.main()
