"""在隔离图像和脚本返回值上验证图层去黑。"""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from action_registry import ActionRegistry
from photoshop_protocol import ACTIONS
from photoshop_remove_black import _convert_black_to_alpha, remove_black


class PhotoshopRemoveBlackTests(unittest.TestCase):
    def test_color_and_opacity_preserve_black_composite(self):
        with tempfile.TemporaryDirectory() as root:
            source, result = Path(root) / 'source.png', Path(root) / 'result.png'
            image = Image.new('RGBA', (4, 1))
            image.putdata([(0, 0, 0, 255), (128, 64, 16, 255), (32, 64, 128, 128), (255, 32, 16, 255)])
            image.save(source)
            self.assertEqual(_convert_black_to_alpha(source, result, image.size, None), (True, True))
            with Image.open(result) as processed:
                self.assertEqual([processed.getpixel((x, 0)) for x in range(4)],
                                 [(0, 0, 0, 0), (255, 128, 32, 128), (64, 128, 255, 64), (255, 32, 16, 255)])
                black = Image.new('RGBA', image.size, (0, 0, 0, 255))
                self.assertEqual(Image.alpha_composite(black, image).tobytes(),
                                 Image.alpha_composite(black, processed).tobytes())

    def test_no_change_or_all_black_does_not_write_a_png(self):
        with tempfile.TemporaryDirectory() as root:
            source, result = Path(root) / 'source.png', Path(root) / 'result.png'
            for color, expected in (((255, 32, 16, 255), (False, True)), ((0, 0, 0, 255), (True, False))):
                with self.subTest(color=color):
                    Image.new('RGBA', (1, 1), color).save(source)
                    self.assertEqual(_convert_black_to_alpha(source, result, (1, 1), None), expected)
                    self.assertFalse(result.exists())

    def test_denoise_removes_near_black_with_a_soft_alpha_transition(self):
        with tempfile.TemporaryDirectory() as root:
            source, result = Path(root) / 'source.png', Path(root) / 'result.png'
            image = Image.new('RGBA', (2, 18))
            for alpha in range(18):
                image.putpixel((0, alpha), (alpha, 0, 0, 255))
                image.putpixel((1, alpha), (255, 0, 0, alpha))
            image.save(source)

            self.assertEqual(_convert_black_to_alpha(source, result, image.size, None), (True, True))
            with Image.open(result) as processed:
                self.assertEqual(processed.getpixel((1, 4)), (0, 0, 0, 0))
                self.assertEqual(processed.getpixel((0, 4)), (0, 0, 0, 0))
                self.assertEqual(processed.getpixel((0, 5)), (255, 0, 0, 1))
                self.assertEqual(processed.getpixel((0, 10)), (255, 0, 0, 8))
                self.assertEqual(processed.getpixel((1, 10)), (255, 0, 0, 8))
                self.assertEqual(processed.getpixel((0, 16)), (255, 0, 0, 16))
                ramp = [processed.getpixel((0, a))[3] for a in range(18)]
                self.assertEqual(ramp, sorted(ramp))
                self.assertLessEqual(max(b - a for a, b in zip(ramp, ramp[1:])), 2)

    def test_window_change_aborts_before_applying_result(self):
        app, native = Mock(), Mock()
        app.DoJavaScript.return_value = 'ready:3,4,5,16,16'
        native.foreground.return_value = 2
        with patch('photoshop_remove_black._convert_black_to_alpha', return_value=(True, True)):
            with self.assertRaisesRegex(ValueError, '窗口已切换'):
                remove_black(app, SimpleNamespace(hwnd=1), native, None)
        app.DoJavaScript.assert_called_once()

    def test_action_is_photoshop_only_and_uses_worker_protocol(self):
        registry = ActionRegistry()
        found, = registry.applicable('photoshop', query='去黑')
        self.assertEqual((found.title, found.kind), ('图层去黑', 'photoshop'))
        self.assertIn(found.value, ACTIONS)
        self.assertFalse(registry.applicable('general', query='去黑'))
