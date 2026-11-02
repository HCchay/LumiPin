"""共享识别缓存；同一张图在识字、翻译和历史间复用，不保留图像副本。"""
from collections import OrderedDict
from copy import deepcopy
import hashlib
import logging
import threading
from task_control import check_cancelled

_ocr_cache = OrderedDict()
_translation_cache = OrderedDict()
_ocr_lock = threading.RLock()
_translation_lock = threading.RLock()
_LIMIT = 32


def image_key(image):
    from PyQt5.QtGui import QImage
    image = image.convertToFormat(QImage.Format_RGBA8888)
    ptr = image.constBits()
    ptr.setsize(image.sizeInBytes())
    return (image.width(), image.height(), hashlib.sha256(bytes(ptr)).digest())


def recognize_image(image, language="auto", cancel=None):
    from pro_features import RecognitionEngine
    from vision_engine import OcrEngine
    check_cancelled(cancel)
    key = (image_key(image), language)
    # ONNX 初始化与识别串行化；等待期间可取消。
    while not _ocr_lock.acquire(timeout=.05):
        check_cancelled(cancel)
    try:
        check_cancelled(cancel)
        if key in _ocr_cache:
            _ocr_cache.move_to_end(key)
            return deepcopy(_ocr_cache[key])
        text, blocks = RecognitionEngine.recognize_with_layout(image, language, cancel=cancel)
        check_cancelled(cancel)
        if OcrEngine.is_error_or_empty_text(text):
            return "", []
        value = (text.strip(), blocks)
        _ocr_cache[key] = deepcopy(value)
        while len(_ocr_cache) > _LIMIT:
            _ocr_cache.popitem(last=False)
        return value
    finally:
        _ocr_lock.release()


def record_recognition(history, image, text, preferred_path="", translation="", max_count=25, cancel=None):
    check_cancelled(cancel)
    if history is None or not text or image is None or image.isNull():
        return preferred_path
    try:
        path = history.ensure_image(image, preferred_path, max_count)
        check_cancelled(cancel)
        if path:
            changes = {"ocr_text": text}
            if translation:
                changes["translation_text"] = translation
            if history.update(path, **changes):
                return path
    except OSError:
        logging.exception("识别结果已生成，但截图历史未能写入")
    return ""


def translate_text_cached(text, target, cancel=None, settings=None):
    from pro_features import RecognitionEngine
    from config_manager import ConfigManager
    import os
    check_cancelled(cancel)
    settings = ConfigManager().get("AI", {}) if settings is None else settings
    # 配置变化后不复用旧引擎结果；只保留摘要，不在日志中输出配置或凭据。
    signature = hashlib.sha256(repr((settings, [
        os.environ.get(k, "") for k in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ARK_API_KEY")
    ])).encode()).digest()
    key = (text, target, signature)
    with _translation_lock:
        if key in _translation_cache:
            _translation_cache.move_to_end(key)
            return _translation_cache[key]
    value = RecognitionEngine.translate_text(text, target, cancel=cancel)
    check_cancelled(cancel)
    if not value or value.startswith(("【离线模式", "[Offline Mode", "【翻译失败")):
        raise ValueError("翻译未完成，请检查网络或引擎设置后重试。")
    if not value.startswith("【离线词典"):
        with _translation_lock:
            _translation_cache[key] = value
            while len(_translation_cache) > 128:
                _translation_cache.popitem(last=False)
    return value
