"""Qt 图像生命周期、坐标兼容及识别适配；不显示窗口。"""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 保留现有 ONNX / Qt DLL 初始化顺序。
from PyQt5.QtCore import QRect
from PyQt5.QtGui import QColor, QImage
import ocr_qt_adapter as adapter
from vision_engine import OcrEngine
from pro_features import RecognitionEngine


class OcrAdapterTests(unittest.TestCase):
    def test_owned_pixels_survive_original_image_mutation_and_release(self):
        image = QImage(3, 2, QImage.Format_RGB888)
        image.fill(QColor(10, 20, 30))
        payload = adapter.image_payload(image)
        image.fill(QColor('black'))
        del image
        decoded = adapter.ocr_engine.image_from_pixels(*payload)
        self.assertEqual(decoded.size, (3, 2))
        self.assertEqual(list(decoded.getdata()), [(10, 20, 30, 255)] * 6)

    def test_premultiplied_alpha_is_unpremultiplied_before_ocr(self):
        image = QImage(1, 1, QImage.Format_ARGB32_Premultiplied)
        image.fill(QColor(100, 50, 20, 128))
        pixel = adapter.ocr_engine.image_from_pixels(*adapter.image_payload(image)).getpixel((0, 0))
        self.assertTrue(all(abs(a-b) <= 1 for a, b in zip(pixel, (100, 50, 20, 128))))

    def test_layout_adapter_preserves_text_and_nested_qrects(self):
        result = ('Hello', [{'text': 'Hello', 'rect': (1, 2, 30, 10),
                             'words': [{'text': 'Hello', 'rect': (1, 2, 30, 10)}]}])
        image = QImage(40, 20, QImage.Format_RGBA8888)
        image.fill(QColor('white'))
        with patch.object(adapter.ocr_worker, 'recognize', return_value=result) as recognize:
            text, blocks = RecognitionEngine.recognize_with_layout(image, 'ja')
        self.assertEqual(text, 'Hello')
        self.assertEqual(blocks[0]['rect'], QRect(1, 2, 30, 10))
        self.assertEqual(blocks[0]['words'][0]['rect'], QRect(1, 2, 30, 10))
        self.assertEqual(result[1][0]['rect'], (1, 2, 30, 10))
        self.assertEqual(recognize.call_args.kwargs, {'language': 'ja', 'cancel': None})

    def test_null_images_do_not_start_model(self):
        with patch.object(adapter.ocr_worker, 'recognize') as recognize:
            self.assertEqual(RecognitionEngine.recognize_with_layout(QImage()), ('', []))
            self.assertEqual(OcrEngine.recognize_qimage(QImage()), '')
            self.assertEqual(OcrEngine.recognize_with_layout_rapidocr(QImage()), ('', []))
        recognize.assert_not_called()


if __name__ == '__main__':
    unittest.main()
