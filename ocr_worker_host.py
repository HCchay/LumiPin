"""独立 OCR 工作进程；不导入 Qt，模型在多次请求间保持热缓存。"""
import os
import sys

# 在 numpy / ONNX 载入前限制 BLAS；与主入口保持一致。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

from ocr_protocol import (
    VERSION, MAX_HEADER_BYTES, MAX_PIXELS_BYTES, MAX_RESULT_BYTES,
    encode_json, read_frame, read_json, validate_pixels, write_frame,
)


def _failure(request_id, message):
    return {"id": request_id, "ok": False, "error": str(message)[:2000]}


def serve(source, output):
    # 保留载入前的握手，超时覆盖库初始化、模型加载与推理整个过程。
    write_frame(output, encode_json({"ready": VERSION, "pid": os.getpid()}))
    import ocr_engine
    while True:
        try:
            request = read_json(source, MAX_HEADER_BYTES)
        except EOFError:
            return
        # 请求头后总跟一帧像素（预热为空帧）：先完整读走再校验，坏请求也不会打乱后续帧。
        pixels = read_frame(source, MAX_PIXELS_BYTES)
        request_id = request.get("id") if isinstance(request, dict) else None
        try:
            if not isinstance(request, dict) or request.get("version") != VERSION:
                raise ValueError("OCR 协议版本不匹配")
            if request_id is None:
                raise ValueError("OCR 请求缺少编号")
            operation = request.get("operation", "layout")
            if operation == "warmup":
                # 只加载模型并用极小图推理一次，不涉及任何截图数据。
                if not ocr_engine.OcrEngine.warmup():
                    raise RuntimeError("RapidOCR 模型暂不可用")
                text, blocks = "", []
            else:
                width, height, stride = (request[k] for k in ("width", "height", "stride"))
                pixel_format = request["format"]
                language = request.get("language", "auto")
                if not isinstance(language, str) or len(language) > 64:
                    raise ValueError("OCR 语言参数无效")
                validate_pixels(pixels, width, height, stride, pixel_format)
                if operation == "layout":
                    text, blocks = ocr_engine.recognize(pixels, width, height, stride, pixel_format, language)
                else:
                    image = ocr_engine.image_from_pixels(pixels, width, height, stride, pixel_format)
                    if operation == "rapid":
                        text, blocks = ocr_engine.OcrEngine.recognize_with_layout_rapidocr(image)
                    elif operation == "text":
                        text, blocks = ocr_engine.OcrEngine.recognize_image_text(image), []
                    else:
                        raise ValueError("未注册的 OCR 操作")
                    del image
            response = {"id": request_id, "ok": True, "text": text, "blocks": blocks}
        except Exception as exc:
            response = _failure(request_id, exc)
        finally:
            del pixels  # 空闲时只保留模型，不保留上一张截图。
        warm = ocr_engine.OcrEngine.is_warm()
        response["warm"] = warm
        encoded = encode_json(response)
        if len(encoded) > MAX_RESULT_BYTES:
            encoded = encode_json(dict(_failure(request_id, "识别结果过大，请缩小截图选区"), warm=warm))
        write_frame(output, encoded)
        del encoded, response


def main():
    # 独立保留协议句柄，再把 Python 和原生库 stdout 重定向到 stderr，防止日志污染结果。
    source = sys.stdin.buffer
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        sys.stdout = sys.stderr
        serve(source, output)


if __name__ == "__main__":
    main()
