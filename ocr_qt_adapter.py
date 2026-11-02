"""OCR 的 Qt 边界：复制图像像素，并将纯数据坐标恢复为 QRect。"""
from PyQt5.QtCore import QRect
from PyQt5.QtGui import QImage

import ocr_engine
import ocr_worker


def image_payload(image):
    """持有独立 bytes，后台处理不依赖原 QImage 的生命周期。"""
    converted = image.convertToFormat(QImage.Format_RGBA8888)
    ptr = converted.constBits()
    ptr.setsize(converted.sizeInBytes())
    return bytes(ptr), converted.width(), converted.height(), converted.bytesPerLine(), "RGBA"


def qt_layout(result):
    text, blocks = result
    return text, [
        {**block, "rect": QRect(*block["rect"]), "words": [
            {**word, "rect": QRect(*word["rect"])} for word in block.get("words", [])
        ]}
        for block in blocks
    ]


def recognize_with_layout(image, language="auto", cancel=None):
    if image.isNull():
        return "", []
    return qt_layout(ocr_worker.recognize(*image_payload(image), language=language, cancel=cancel))


class OcrEngine:
    """保留现有 QImage 调用接口；模型和算法状态只由纯数据核心持有。"""

    EMPTY_HINT = ocr_engine.OcrEngine.EMPTY_HINT
    is_error_or_empty_text = staticmethod(ocr_engine.OcrEngine.is_error_or_empty_text)
    normalize_ocr_symbols = staticmethod(ocr_engine.OcrEngine.normalize_ocr_symbols)

    @staticmethod
    def preprocess_for_ocr(image):
        return ocr_engine.OcrEngine.preprocess_for_ocr(ocr_engine.image_from_pixels(*image_payload(image)))

    @staticmethod
    def recognize_with_layout_rapidocr(image, cancel=None):
        if image.isNull():
            return "", []
        return qt_layout(ocr_worker.recognize(*image_payload(image), operation="rapid", cancel=cancel))

    @staticmethod
    def recognize_qimage(image, cancel=None):
        if image.isNull():
            return ""
        text, _ = ocr_worker.recognize(*image_payload(image), operation="text", cancel=cancel)
        return text
