"""轮盘玻璃材质：折射方向、几何缓存、合成尺寸、自适应着色、截图越界补齐与透明效果开关。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication

import wheel_glass
from action_registry import DEFAULT_ACTION_SETTINGS, GLASS_STYLES

APP = QApplication.instance() or QApplication([])


def _luma(bgr):
    bgr = bgr.astype(np.float32)
    return (0.114 * bgr[..., 0] + 0.587 * bgr[..., 1] + 0.299 * bgr[..., 2]) / 255.0


class WheelGlassTests(unittest.TestCase):
    def setUp(self):
        wheel_glass.clear_cache()
        self.addCleanup(wheel_glass.clear_cache)

    def test_style_keys_match_settings(self):
        self.assertEqual(tuple(wheel_glass.STYLES), tuple(key for key, _ in GLASS_STYLES))
        self.assertEqual(DEFAULT_ACTION_SETTINGS["glass_style"], wheel_glass.DEFAULT_STYLE)
        self.assertEqual(wheel_glass.normalize_style("neon"), wheel_glass.DEFAULT_STYLE)
        self.assertEqual(wheel_glass.geometry_key(520.0, 520, 8, 5, "neon"), (520, 520, 8, 5, "liquid"))

    def test_refraction_samples_towards_block_inside(self):
        side = 520
        fld = wheel_glass._field(side, side, 8, 5)
        ox, oy = wheel_glass._refraction_offsets(fld, wheel_glass.STYLES["liquid"], side)
        center, outer = side / 2.0, fld["outer"]
        # 顶部扇区外弧内侧 3 像素：向下（块内侧）取样。
        self.assertGreater(oy[int(center - outer + 3), int(center)], 1)

        def at(degrees, ratio):
            angle = np.radians(degrees)
            return (int(center - outer * ratio * np.sin(angle)), int(center + outer * ratio * np.cos(angle)))

        # 顶部外圈扇区跨 69°~111°：靠近 111° 侧边时向右（块内侧）取样，靠近 69° 侧边时向左。
        self.assertGreater(ox[at(110, .8)], 1)
        self.assertLess(ox[at(70, .8)], -1)
        # 扇区之间的间隙（112.5°）和中心圆内部远离边缘处不位移。
        self.assertEqual((ox[at(112.5, .8)], oy[at(112.5, .8)]), (0, 0))
        self.assertEqual(fld["label"][at(112.5, .8)], -1)
        self.assertEqual(fld["label"][int(center), int(center)], wheel_glass.CENTER)
        self.assertAlmostEqual(float(ox[int(center), int(center)]), 0, delta=.5)
        # 经典毛玻璃不折射。
        fx, fy = wheel_glass._refraction_offsets(fld, wheel_glass.STYLES["frosted"], side)
        self.assertEqual((float(np.abs(fx).max()), float(np.abs(fy).max())), (0.0, 0.0))

    def test_geometry_contains_shadows_and_highlights_for_every_block(self):
        geo = wheel_glass.build_geometry(wheel_glass.geometry_key(240, 240, 8, 5, "liquid"))
        self.assertEqual(len(geo.maps), 3)  # 液态玻璃带色散：B、G、R 各一张位移图
        self.assertEqual(len(geo.shadows), wheel_glass.CENTER + 1)
        for x, y, image in geo.shadows:
            self.assertGreaterEqual(min(x, y), 0)
            self.assertLessEqual(x + image.width(), 240)
            self.assertLessEqual(y + image.height(), 240)
            self.assertEqual(image.format(), QImage.Format_ARGB32_Premultiplied)
        for dark in (True, False):
            self.assertEqual(geo.alpha[dark].shape, (240, 240, 4))
            self.assertEqual(int(geo.alpha[dark][..., 3].max()), 0)  # 高光不改变不透明度
            self.assertGreater(int(geo.alpha[dark][..., 0].max()), 0)
        self.assertEqual(len(wheel_glass.build_geometry(wheel_glass.geometry_key(240, 240, 8, 5, "frosted")).maps), 1)
        with self.assertRaises(ValueError):
            wheel_glass.build_geometry(wheel_glass.geometry_key(12, 12, 8, 5, "liquid"))

    def test_prewarm_caches_geometry_with_lru_limit(self):
        keys = [wheel_glass.geometry_key(120 + 8 * i, 120 + 8 * i, 8, 5, "frosted") for i in range(4)]
        first = wheel_glass.prewarm(keys[0], wait=True)
        self.assertIsNotNone(first)
        self.assertIs(wheel_glass.cached_geometry(keys[0]), first)
        with patch.object(wheel_glass, "build_geometry") as build:
            self.assertIs(wheel_glass.prewarm(keys[0]), first)  # 已缓存：直接返回，不再启动后台线程
        build.assert_not_called()
        for key in keys[1:]:
            self.assertIsNotNone(wheel_glass.prewarm(key, wait=True))
        self.assertIsNone(wheel_glass.cached_geometry(keys[0]))  # 超过上限时淘汰最久未用的尺寸
        for key in keys[1:]:
            self.assertIsNotNone(wheel_glass.cached_geometry(key))

    def test_failed_geometry_is_not_retried(self):
        key = wheel_glass.geometry_key(140, 140, 8, 5, "liquid")
        with patch.object(wheel_glass, "build_geometry", side_effect=RuntimeError("测试失败")) as build, \
                self.assertLogs("wheel_glass", "WARNING"):
            self.assertIsNone(wheel_glass.prewarm(key, wait=True))
            self.assertIsNone(wheel_glass.prewarm(key, wait=True))
        self.assertEqual(build.call_count, 1)
        self.assertIsNone(wheel_glass.cached_geometry(key))

    def test_render_matches_widget_size_for_every_style(self):
        rng = np.random.default_rng(7)
        for style in wheel_glass.STYLES:
            # 奇数尺寸需要补边到缩小倍数的整数倍；301×299 的经典毛玻璃缩小倍数为 4。
            for width, height in ((160, 160), (161, 157), (301, 299)):
                with self.subTest(style=style, size=(width, height)):
                    geo = wheel_glass.build_geometry(wheel_glass.geometry_key(width, height, 8, 5, style))
                    m = geo.margin
                    shot = rng.integers(0, 256, (height + 2 * m, width + 2 * m, 4), dtype=np.uint8)
                    for dark in (True, False):
                        image = wheel_glass.render(shot, geo, dark)
                        self.assertEqual((image.width(), image.height()), (width, height))
                        self.assertEqual(image.format(), QImage.Format_RGB32)
                    with self.assertRaises(ValueError):
                        wheel_glass.render(shot[1:], geo, True)
        self.assertEqual(wheel_glass.sampling("frosted", 299)[0], 4)

    def test_render_keeps_uniform_background_uniform_inside_blocks(self):
        geo = wheel_glass.build_geometry(wheel_glass.geometry_key(240, 240, 8, 5, "liquid"))
        m = geo.margin
        shot = np.full((240 + 2 * m, 240 + 2 * m, 4), 128, np.uint8)
        image = wheel_glass.render(shot, geo, True)
        # 背景均匀时折射不产生图案；块中央远离边缘，没有高光，颜色与着色后的背景一致。
        middle = image.pixelColor(120, 120 - int(geo.side * .2))
        self.assertLess(max(middle.red(), middle.green(), middle.blue())
                        - min(middle.red(), middle.green(), middle.blue()), 12)

    def test_tint_keeps_text_contrast_on_extreme_backgrounds(self):
        for style, st in wheel_glass.STYLES.items():
            with self.subTest(style=style):
                white = np.full((4, 4, 3), 255, np.uint8)
                black = np.zeros((4, 4, 3), np.uint8)
                on_white = wheel_glass._tint(white, np.full((4, 4), 255, np.uint8), st, True)
                self.assertLessEqual(float(_luma(on_white).max()), wheel_glass.LUMA_LIMIT[True] + .02)
                on_black = wheel_glass._tint(black, np.zeros((4, 4), np.uint8), st, False)
                self.assertGreaterEqual(float(_luma(on_black).min()), wheel_glass.LUMA_LIMIT[False] - .02)
                # 亮度适中的背景只按风格比例着色。
                gray = np.full((4, 4, 3), 90, np.uint8)
                mixed = wheel_glass._tint(gray, np.full((4, 4), 90, np.uint8), st, True)
                expected = 90 * (1 - st["tint"][0]) + wheel_glass.TINT[True][0] * st["tint"][0]
                self.assertAlmostEqual(float(mixed[0, 0, 0]), expected, delta=1.5)

    def test_capture_clamps_to_screen_and_mirrors_outside(self):
        calls = []

        def fake_grab(x, y, width, height):
            calls.append((x, y, width, height))
            pixels = np.zeros((height, width, 4), np.uint8)
            pixels[..., 0] = np.arange(height)[:, None]
            pixels[..., 1] = np.arange(width)[None, :]
            return pixels

        with patch.object(wheel_glass, "_grab", side_effect=fake_grab):
            shot = wheel_glass.capture(-10, 5, 100, 80, 20, (0, 0, 1920, 1080))
        # 左侧超出屏幕 30 像素、上方 15 像素：只截屏幕内部分，其余镜像补齐。
        self.assertEqual(calls, [(0, 0, 110, 105)])
        self.assertEqual(shot.shape, (120, 140, 4))
        self.assertEqual((shot[15, 30, 0], shot[14, 30, 0], shot[0, 30, 0], shot[16, 30, 0]), (0, 0, 14, 1))
        self.assertEqual((shot[15, 30, 1], shot[15, 29, 1], shot[15, 0, 1]), (0, 0, 29))
        with patch.object(wheel_glass, "_grab") as grab:
            with self.assertRaises(OSError):
                wheel_glass.capture(5000, 5000, 100, 100, 10, (0, 0, 1920, 1080))
            grab.assert_not_called()
        with patch.object(wheel_glass, "_grab", side_effect=fake_grab):
            inside = wheel_glass.capture(100, 100, 50, 40, 8, (0, 0, 1920, 1080))
        self.assertEqual(inside.shape, (56, 66, 4))
        self.assertEqual(calls[-1], (92, 92, 66, 56))

    def test_real_screen_grab_returns_requested_size(self):
        try:
            pixels = wheel_glass._grab(0, 0, 9, 7)
        except OSError as exc:  # 无交互桌面的环境可能拿不到屏幕设备上下文
            self.skipTest(str(exc))
        self.assertEqual((pixels.shape, pixels.dtype), ((7, 9, 4), np.uint8))
        wheel_glass.flush_compositor()  # 合成器不可用时直接跳过，不抛异常

    def test_transparency_setting(self):
        with patch("winreg.OpenKey", MagicMock()), patch("winreg.QueryValueEx", return_value=(0, 4)):
            self.assertFalse(wheel_glass.transparency_enabled())
        with patch("winreg.OpenKey", MagicMock()), patch("winreg.QueryValueEx", return_value=(1, 4)):
            self.assertTrue(wheel_glass.transparency_enabled())
        with patch("winreg.OpenKey", side_effect=OSError("没有这个键")):
            self.assertTrue(wheel_glass.transparency_enabled())


if __name__ == "__main__":
    unittest.main()
