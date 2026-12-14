"""画布与贴图共用的剪贴板图片读取。只在主线程访问系统剪贴板。"""
from dataclasses import dataclass, field
from functools import lru_cache
import os
from pathlib import Path
import re

from PyQt5.QtGui import QImage, QImageReader, QPixmap

from reference_document import MAX_IMAGE_BYTES
from task_control import check_cancelled


_PNG_FORMATS = ('image/png', 'application/x-qt-windows-mime;value="PNG"')
MAX_PENDING_BYTES = 256 * 1024 * 1024
MAX_FILE_PINS = 16


@lru_cache(maxsize=1)
def image_suffixes():
    # 在主线程查询一次 Qt 已安装的图片插件，轮盘分类与剪贴板共用。
    return frozenset({'.' + bytes(fmt).decode('ascii').lower()
                      for fmt in QImageReader.supportedImageFormats()} | {'.jfif', '.jpe'})


# 只认盘符、共享目录和对应的长路径写法，排除设备、数据流、通配符及拼接的网址。
_WINDOWS_FILE = re.compile(
    r'(?:[a-z]:[\\/]|[\\/]{2}(?![.?][\\/])|[\\/]{2}\?[\\/](?:[a-z]:[\\/]|UNC[\\/]))'
    r'[^:<>"|?*\x00-\x1f]+', re.IGNORECASE,
)


def image_paths_from_text(text, *, limit=None):
    """资源管理器「复制为路径」带引号，轮盘直接按行分隔。只识别整段路径，不访问磁盘。"""
    paths = []
    for match in re.finditer(r'[^\r\n]+', text):
        line = match.group().strip()
        if not line:
            continue
        if line.startswith('"') and line.endswith('"'):
            line = line[1:-1]
        if len(line) > 32767 or (os.name == 'nt' and not _WINDOWS_FILE.fullmatch(line)):
            return ()
        if '"' in line or '\0' in line:
            return ()
        path = Path(line)
        if not path.is_absolute() or path.suffix.lower() not in image_suffixes():
            return ()
        if limit is not None and len(paths) >= limit:
            raise ValueError(f'一次最多粘贴 {limit} 张图片，请分批复制路径')
        paths.append(line)
    return tuple(paths)


def png_format(mime):
    return next((fmt for fmt in _PNG_FORMATS if mime.hasFormat(fmt)), None)


def native_image(mime):
    # 部分来源只声明了 Qt 位图格式，实际返回字节或字符串。不能当图片或文件路径加载。
    native = mime.imageData()
    if isinstance(native, QPixmap):
        return native.toImage()
    return QImage(native) if isinstance(native, QImage) else QImage()


def snapshot_png(mime, available):
    """优先保留原始 PNG。位图可能已经去掉透明度，仅在 PNG 损坏时回退。"""
    fmt = png_format(mime)
    if not fmt:
        return None
    raw = mime.data(fmt)
    if raw.size() > MAX_IMAGE_BYTES or not raw.startsWith(b'\x89PNG\r\n\x1a\n'):
        if mime.hasImage():
            return None
        raise ValueError('单张图片超过 64 MiB' if raw.size() > MAX_IMAGE_BYTES else 'PNG 图片内容损坏')
    if raw.size() > available:
        raise ValueError('待处理图片已达内存上限，请稍后再试')
    fallback = native_image(mime) if mime.hasImage() else QImage()
    if fallback.sizeInBytes() > available - raw.size():
        fallback = QImage()
    return bytes(raw), fallback


def decode_pin_png(data, fallback):
    from reference_preview import read_image
    try:
        image, _ = read_image(data)
    except ValueError:
        if fallback.isNull():
            raise
        return fallback
    # 索引色 PNG 不能直接用 QPainter 标注。
    return image.convertToFormat(QImage.Format_ARGB32)


@dataclass(frozen=True)
class PinInput:
    """贴图触发时的快照。文件只保存路径，进入工作线程后再访问磁盘。"""
    files: tuple = ()
    png: bytes = b''
    image: QImage = field(default_factory=QImage)
    text: str = ''

    @property
    def queued_bytes(self):
        return len(self.png) + self.image.sizeInBytes()

    def load_images(self, cancel):
        if self.files:
            return _read_files(self.files, cancel)
        image = decode_pin_png(self.png, self.image) if self.png else self.image
        return [('', image)]


def file_pin_input(paths):
    if not paths or any(Path(p).suffix.lower() not in image_suffixes() for p in paths):
        raise ValueError('请只选择可读取的图片文件')
    if len(paths) > MAX_FILE_PINS:
        raise ValueError(f'一次最多贴 {MAX_FILE_PINS} 张，更多图片可粘贴到参考画布')
    return PinInput(files=tuple(os.path.normpath(p) for p in paths))


def clipboard_pin_input(clipboard, available=MAX_PENDING_BYTES):
    mime = clipboard.mimeData()
    if mime is None:
        return None
    if mime.hasUrls():
        urls = mime.urls()
        if urls and all(url.isLocalFile() for url in urls):
            files = [url.toLocalFile() for url in urls]
            if all(Path(p).suffix.lower() in image_suffixes() for p in files):
                return file_pin_input(files)
    png = snapshot_png(mime, available)
    if png is not None:
        return PinInput(png=png[0], image=png[1])
    if mime.hasImage():
        image = clipboard.image()
        if image.isNull():
            raise ValueError('剪贴板图片无法读取，请重新复制')
        return PinInput(image=QImage(image))
    text = clipboard.text().strip()
    if not text:
        if mime.hasUrls():
            raise ValueError('请复制本地图片文件')
        return None
    paths = image_paths_from_text(text)
    if paths:
        return file_pin_input(paths)
    return PinInput(text=text)


def _read_files(paths, cancel):
    from reference_preview import BoardImageReader
    images = []
    available = MAX_PENDING_BYTES
    for path in paths:
        check_cancelled(cancel)
        name = Path(path).name
        if not os.path.isfile(path):
            raise ValueError(f'找不到图片「{name}」，请重新选择')
        reader = BoardImageReader(path)
        reader.setAutoTransform(True)
        size = reader.size()
        pixels = size.width() * size.height()
        if size.isEmpty() or pixels > 40_000_000:
            raise ValueError(f'「{name}」格式不支持或超过 4000 万像素')
        if pixels * 4 > available:
            raise ValueError('这批图片解码后超过 256 MiB，请分批贴图')
        check_cancelled(cancel)
        image = reader.read().convertToFormat(QImage.Format_ARGB32)
        if image.isNull():
            raise ValueError(f'「{name}」读取失败，请检查图片是否损坏')
        available -= image.sizeInBytes()
        images.append((path, image))
    return images
