"""OCR 私有标准输入/输出管道：有长度上限的 JSON 与像素帧，不使用 pickle。"""
import json
import struct

VERSION = 1
MAX_PIXELS_BYTES = 256 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024


def validate_pixels(pixels, width, height, stride, pixel_format):
    modes = {"RGBA": ("RGBA", 4), "BGRA": ("RGBA", 4), "RGB": ("RGB", 3), "L": ("L", 1)}
    if pixel_format not in modes:
        raise ValueError("不支持的 OCR 像素格式")
    mode, channels = modes[pixel_format]
    if any(type(value) is not int for value in (width, height, stride)):
        raise ValueError("OCR 图像尺寸与行跨度必须为整数")
    if width <= 0 or height <= 0 or stride < width * channels:
        raise ValueError("OCR 图像尺寸或行跨度无效")
    if not isinstance(pixels, (bytes, bytearray)) or len(pixels) != stride * height:
        raise ValueError("OCR 像素长度与尺寸不符")
    if len(pixels) > MAX_PIXELS_BYTES:
        raise ValueError("截图过大，请缩小选区后识别（像素数据上限 256 MiB）")
    return mode


def read_exact(stream, length):
    """读满 length 字节：预分配缓冲并用 readinto 原地填充，省去分段拼接与整块复制。"""
    data = bytearray(length)
    view = memoryview(data)
    readinto = getattr(stream, "readinto", None)
    filled = 0
    while filled < length:
        if readinto is not None:
            count = readinto(view[filled:])
        else:
            part = stream.read(length - filled)
            count = None if part is None else len(part)
            if count:
                view[filled:filled + count] = part
        if count is None:
            # 非阻塞流暂时无数据；本协议只用阻塞管道，出现即视为管道状态异常。
            raise BlockingIOError("OCR 工作进程管道暂无数据")
        if not count:
            raise EOFError("OCR 工作进程管道已关闭")
        filled += count
    return data


def read_frame(stream, limit):
    length = struct.unpack("<I", read_exact(stream, 4))[0]
    if length > limit:
        raise ValueError("OCR 管道数据超出长度上限")
    return read_exact(stream, length)


def write_frame(stream, data):
    # 原始 FileIO.write 允许短写，须循环直到整帧写完。
    for part in (struct.pack("<I", len(data)), data):
        pending = memoryview(part)
        while pending:
            written = stream.write(pending)
            if not written:
                raise BrokenPipeError("OCR 工作进程未接收数据")
            pending = pending[written:]
    stream.flush()


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read_json(stream, limit):
    return json.loads(read_frame(stream, limit).decode("utf-8"))
