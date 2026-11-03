"""纯数据 OCR 协议、模型输出及 Windows 回退；不加载用户界面。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ocr_engine as engine
from PIL import Image


class PixelInputTests(unittest.TestCase):
    def test_core_import_does_not_load_qt_app_or_models(self):
        script = "import ocr_engine, sys; assert not any(n == 'PyQt5' or n.startswith('PyQt5.') for n in sys.modules); assert 'pro_features' not in sys.modules; assert 'onnxruntime' not in sys.modules; assert 'rapidocr_onnxruntime' not in sys.modules"
        env = {**os.environ, 'OPENBLAS_NUM_THREADS': '1'}
        subprocess.run([sys.executable, '-B', '-c', script], cwd=Path(engine.__file__).parent,
                       env=env, check=True, capture_output=True, timeout=15)

    def test_padded_rgb_rows_ignore_padding(self):
        image = engine.image_from_pixels(bytes([255, 0, 0, 99, 0, 255, 0, 77]), 1, 2, 4, 'RGB')
        self.assertEqual(list(image.getdata()), [(255, 0, 0), (0, 255, 0)])

    def test_bgra_keeps_color_order_and_alpha(self):
        image = engine.image_from_pixels(bytes([30, 20, 10, 40]), 1, 1, 4, 'BGRA')
        self.assertEqual(image.getpixel((0, 0)), (10, 20, 30, 40))

    def test_invalid_buffers_fail_before_model_loading(self):
        for args in ((b'', 0, 1, 4), (b'1234', 1, 1, 3), (b'123', 1, 1, 4),
                     (b'12345', 1, 1, 4), (b'1234', 1.0, 1, 4), (b'1234', 1, 1, 4, 'bad')):
            with self.subTest(args=args), patch.object(engine.OcrEngine, '_get_rapid_ocr') as model:
                with self.assertRaises(ValueError):
                    engine.recognize(*args)
                model.assert_not_called()

    def test_language_and_pixels_reach_core_without_qt(self):
        with patch.object(engine.OcrEngine, 'recognize_with_layout', return_value=('texte', [])) as recognize:
            self.assertEqual(engine.recognize(b'\x01\x02\x03\xff', 1, 1, 4, language='fr-FR'), ('texte', []))
        image, language = recognize.call_args.args
        self.assertEqual(image.getpixel((0, 0)), (1, 2, 3, 255))
        self.assertEqual(language, 'fr-FR')


class ModelOutputTests(unittest.TestCase):
    def setUp(self):
        self.image = Image.new('RGB', (100, 30), 'white')

    def test_small_image_coordinates_return_to_original_and_words_are_sorted(self):
        # 小图被放大 3 倍、四周各补 36px；模型倒序输出同行两个词。
        rows = [
            ([[126, 51], [186, 51], [186, 81], [126, 81]], 'World', .99),
            ([[36, 51], [96, 51], [96, 81], [36, 81]], 'Hello', .99),
        ]
        with patch.object(engine.OcrEngine, '_get_rapid_ocr', return_value=lambda pixels: (rows, None)):
            result = engine.OcrEngine.recognize_with_layout_rapidocr(self.image)
        self.assertEqual(result, ('Hello World', [{
            'text': 'Hello World', 'rect': (0, 5, 50, 10), 'words': [
                {'text': 'Hello', 'rect': (0, 5, 20, 10)},
                {'text': 'World', 'rect': (30, 5, 20, 10)},
            ],
        }]))
        json.dumps(result)  # 跨进程结果不能夹带 QRect 等界面对象。

    def test_winrt_language_fallback_maps_line_and_word_boxes(self):
        payload = [{'text': 'Bonjour', 'x': 36, 'y': 51, 'w': 120, 'h': 30,
                    'words': [{'t': 'Bonjour', 'x': 36, 'y': 51, 'w': 120, 'h': 30}]}]
        with patch.object(engine.OcrEngine, 'recognize_with_layout_rapidocr') as rapid, \
                patch.object(engine.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(payload))) as run:
            text, blocks = engine.OcrEngine.recognize_with_layout(self.image, 'fr-FR')
        rapid.assert_not_called()
        self.assertEqual(text, 'Bonjour')
        self.assertEqual(blocks[0]['rect'], (0, 5, 40, 10))
        self.assertEqual(blocks[0]['words'][0]['rect'], (0, 5, 40, 10))
        self.assertIn("Language('fr-FR')", run.call_args.args[0][-1])
        self.assertEqual(run.call_args.kwargs['timeout'], 12)

    def test_rapid_empty_falls_back_and_temp_image_is_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(engine.tempfile, 'tempdir', directory), \
                    patch.object(engine.OcrEngine, '_get_rapid_ocr', return_value=None), \
                    patch.object(engine.subprocess, 'run', return_value=SimpleNamespace(stdout='[]')) as run:
                self.assertEqual(engine.OcrEngine.recognize_with_layout(self.image), ('', []))
                run.assert_called_once()
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_failed_winrt_cleans_up_and_preserves_empty_result_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(engine.tempfile, 'tempdir', directory), \
                    patch.object(engine.subprocess, 'run', side_effect=subprocess.TimeoutExpired('powershell', 12)), \
                    patch.object(engine.traceback, 'print_exc') as printed:
                self.assertEqual(engine.OcrEngine.recognize_with_layout(self.image, 'ja'), ('', []))
                self.assertEqual(list(Path(directory).iterdir()), [])
            printed.assert_called_once()  # 失败原因写入工作进程 stderr 日志，界面仍按空结果处理。


class RapidLoadRetryTests(unittest.TestCase):
    """RapidOCR 加载失败只在短时间内跳过；预热只推理一次极小白图。"""

    def setUp(self):
        for name, value in (('_rapid_ocr_engine', None), ('_rapid_ocr_failed', False),
                            ('_rapid_ocr_failed_at', None), ('_warm', False)):
            patcher = patch.object(engine.OcrEngine, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = []
        calls = self.calls

        class FakeRapid:
            def __init__(self):
                calls.append('load')

            def __call__(self, pixels):
                calls.append(pixels.shape)
                return [], None

        self.module = types.ModuleType('rapidocr_onnxruntime')
        self.module.RapidOCR = FakeRapid

    def test_failed_load_is_skipped_briefly_then_retried(self):
        with patch.dict(sys.modules, {'rapidocr_onnxruntime': None}), \
                patch.object(engine.traceback, 'print_exc') as printed:
            self.assertIsNone(engine.OcrEngine._get_rapid_ocr())
        printed.assert_called_once()  # 失败原因写到工作进程 stderr，再进入限长日志。
        with patch.dict(sys.modules, {'rapidocr_onnxruntime': self.module}):
            self.assertIsNone(engine.OcrEngine._get_rapid_ocr())
            self.assertFalse(engine.OcrEngine.warmup())
            self.assertEqual(self.calls, [])
            engine.OcrEngine._rapid_ocr_failed_at -= engine.OcrEngine.RAPID_RETRY_SECONDS + 1
            self.assertIsNotNone(engine.OcrEngine._get_rapid_ocr())
        self.assertEqual(self.calls, ['load'])
        self.assertFalse(engine.OcrEngine._rapid_ocr_failed)
        self.assertIsNone(engine.OcrEngine._rapid_ocr_failed_at)

    def test_warmup_runs_tiny_inference_once(self):
        with patch.dict(sys.modules, {'rapidocr_onnxruntime': self.module}):
            self.assertFalse(engine.OcrEngine.is_warm())
            self.assertTrue(engine.OcrEngine.warmup())
            self.assertTrue(engine.OcrEngine.warmup())
        self.assertEqual(self.calls, ['load', (32, 32, 3)])
        self.assertTrue(engine.OcrEngine.is_warm())

    def test_real_recognition_also_marks_engine_warm(self):
        with patch.dict(sys.modules, {'rapidocr_onnxruntime': self.module}):
            engine.OcrEngine._get_rapid_ocr()
        self.assertFalse(engine.OcrEngine.is_warm())
        self.assertEqual(engine.OcrEngine.recognize_with_layout_rapidocr(Image.new('RGB', (40, 20), 'white')), ('', []))
        self.assertTrue(engine.OcrEngine.is_warm())
        self.assertTrue(engine.OcrEngine.warmup())
        self.assertEqual(self.calls.count('load'), 1)
        self.assertEqual(len(self.calls), 2)  # 已热时预热不再推理。

    def test_bytearray_pixels_are_accepted(self):
        image = engine.image_from_pixels(bytearray([1, 2, 3, 255]), 1, 1, 4)
        self.assertEqual(image.getpixel((0, 0)), (1, 2, 3, 255))


if __name__ == '__main__':
    unittest.main()
