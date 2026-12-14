"""共享缩略图与按需高清预览；原始 PNG 始终由工程独立保留。"""
from collections import OrderedDict
from dataclasses import dataclass
import math
import threading
from PyQt5.QtCore import QBuffer, QIODevice, QObject, QSize, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QImage, QImageReader
from background_tasks import LatestTask
from task_control import check_cancelled

THUMB_SIDE = 128
THUMB_BUDGET = 64 * 1024 * 1024
DETAIL_BUDGET = 128 * 1024 * 1024


class BoardImageReader(QImageReader):
    # Windows 上预览的 size() 和导出的 read() 同时进入 Qt 曾互相卡住。
    # 只串行化单次读取，排版、绘制、编码及预览缓存仍独立运行。
    _lock = threading.Lock()

    def size(self):
        with self._lock:
            return super().size()

    def read(self, *args):
        with self._lock:
            return super().read(*args)


@dataclass(frozen=True)
class Preview:
    image: QImage
    source_size: QSize


def read_image(data, side=None):
    """画布预览与剪贴板贴图共享解码锁和尺寸上限。贴图不指定边长，读原始分辨率。"""
    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.ReadOnly)
    reader = BoardImageReader(buffer)
    size = reader.size()
    if not size.isValid() or size.width()*size.height() > 40_000_000:
        raise ValueError('图片尺寸无效或超过 4000 万像素')
    if side is not None and max(size.width(), size.height()) > side:
        scaled = size.scaled(side, side, Qt.KeepAspectRatio)
        reader.setScaledSize(QSize(max(1, scaled.width()), max(1, scaled.height())))
    image = reader.read()
    if image.isNull():
        raise ValueError('图片内容损坏')
    return image, size


def decode_preview(data, side=THUMB_SIDE):
    image, size = read_image(data, side)
    # 统一为可直接绘制的四字节格式，避免 16 位 PNG 脱离像素预算。
    image = image.convertToFormat(QImage.Format_ARGB32_Premultiplied)
    return Preview(image, size)


class DetailCache(QObject):
    changed = pyqtSignal(str)

    def __init__(self, source, parent=None, budget=DETAIL_BUDGET):
        super().__init__(parent)
        self.source = source
        self.budget = budget
        self._images = OrderedDict()
        self._requests = OrderedDict()
        self._suppressed = set()
        self._active = None
        self._epoch = 0
        self._scheduled = False
        self._closed = False
        self.task = LatestTask(self, 'LumiReferencePreview')
        self.task.succeeded.connect(self._ready)
        self.task.failed.connect(self._failed)

    @property
    def bytes_used(self):
        return sum(image.sizeInBytes() for image in self._images.values())

    @property
    def busy(self):
        return self._active is not None or bool(self._requests)

    def image_for(self, key, side, thumbnail):
        if self._closed:
            return thumbnail.image
        cached = self._images.get(key)
        if cached is not None:
            self._images.move_to_end(key)
        target = min(2048, max(thumbnail.source_size.width(), thumbnail.source_size.height()),
                     max(1, int(math.sqrt(self.budget/4))), int(math.ceil(side/128))*128)
        current = cached if cached is not None else thumbnail.image
        if (target > max(current.width(), current.height()) and key not in self._suppressed
                and not (self._active and self._active[0] == key and self._active[1] >= target and self._active[2] == self._epoch)):
            self._requests[key] = target
            self._requests.move_to_end(key)
            while len(self._requests) > 64:
                self._requests.popitem(last=False)
            self._schedule()
        return current

    def _schedule(self):
        if not self._closed and not self._scheduled:
            self._scheduled = True
            QTimer.singleShot(0, self._next)

    def _next(self):
        self._scheduled = False
        if self._closed:
            return
        if self._active is not None or not self._requests:
            return
        key, side = self._requests.popitem(last=True)
        data = self.source(key)
        if data is None:
            self._schedule()
            return
        self._active = (key, side, self._epoch)
        def decode(cancel):
            check_cancelled(cancel)
            return decode_preview(data, side).image
        self.task.start(decode)

    def _ready(self, image):
        key, side, epoch = self._active
        self._active = None
        if epoch == self._epoch:
            self._images.pop(key, None)
            while self._images and self.bytes_used + image.sizeInBytes() > self.budget:
                evicted, _ = self._images.popitem(last=False)
                # 同一视角超预算时保留缩略图，避免重叠图片互相驱逐并不停解码。
                self._suppressed.add(evicted)
                self._requests.pop(evicted, None)
            if image.sizeInBytes() <= self.budget:
                self._images[key] = image
                self.changed.emit(key)
        self._schedule()

    def _failed(self, message):
        if self._active:
            self._suppressed.add(self._active[0])
        self._active = None
        self._schedule()

    def new_view(self):
        self._epoch += 1
        self._requests.clear()
        self._suppressed.clear()

    def discard(self, keys):
        """释放已无法恢复的图片，不打断其他图片的高清预览。"""
        for key in keys:
            self._requests.pop(key, None)
            self._images.pop(key, None)
            self._suppressed.discard(key)
        if self._active and self._active[0] in keys:
            self.task.cancel()
            self._active = None
            if self._requests:
                self._schedule()

    def clear(self):
        self.task.cancel()
        self._active = None
        self._images.clear()
        self.new_view()

    def close(self):
        self._closed = True
        self.clear()
        self.task.close()
