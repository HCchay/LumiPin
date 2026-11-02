"""参考画布 PNG 导出：原图合成、透明背景、有界分辨率、原子写入。"""
import math

from PyQt5.QtCore import QBuffer, QIODevice, QRectF, QSaveFile, QSize, Qt
from PyQt5.QtGui import QImage, QImageReader, QPainter
from task_control import check_cancelled

MAX_PIXELS = 40_000_000
MAX_SIDE = 16384
MAX_SOURCE_PIXELS = 40_000_000


def _reader(data):
    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.ReadOnly)
    return buffer, QImageReader(buffer)


def export_png(path, layers, assets, cancel=None):
    """layers 为按底到顶排序的 (图片标识, x, y, width, height)，不依赖 UI 对象。"""
    if not layers:
        raise ValueError('画布里还没有可导出的图片')
    bounds = QRectF()
    density = 0.0
    metadata = {}
    for key, x, y, w, h in layers:
        check_cancelled(cancel)
        if not all(math.isfinite(v) for v in (x,y,w,h)) or min(w,h) <= 0:
            raise ValueError('图片位置或尺寸无效')
        bounds = bounds.united(QRectF(x,y,w,h))
        if key not in metadata:
            buffer, reader = _reader(assets[key])
            size = reader.size()
            if not size.isValid() or size.width()*size.height() > MAX_SOURCE_PIXELS:
                raise ValueError('原图片尺寸无效或超过 4000 万像素')
            metadata[key] = (size.width(),size.height())
        iw,ih = metadata[key]
        density = max(density, iw/w, ih/h)
    original_density = density
    density = min(density, MAX_SIDE/bounds.width(), MAX_SIDE/bounds.height(),
                  math.sqrt(MAX_PIXELS/(bounds.width()*bounds.height())))
    width = max(1, math.ceil(bounds.width()*density))
    height = max(1, math.ceil(bounds.height()*density))
    # ceil 的边界误差不能让像素分配超过预算。
    if width*height > MAX_PIXELS:
        density *= math.sqrt(MAX_PIXELS/(width*height))*.99999
        width = max(1, math.ceil(bounds.width()*density))
        height = max(1, math.ceil(bounds.height()*density))
    image = QImage(width,height,QImage.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise ValueError('导出图像内存不足，请减少导出图片数量')
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    try:
        for key,x,y,w,h in layers:
            check_cancelled(cancel)
            buffer,reader = _reader(assets[key])
            iw,ih = metadata[key]
            target = QSize(max(1,math.ceil(w*density)),max(1,math.ceil(h*density)))
            if target.width() < iw and target.height() < ih:
                reader.setScaledSize(QSize(iw,ih).scaled(target,Qt.KeepAspectRatio))
            source = reader.read()
            if source.isNull():
                raise ValueError('原图片数据无法读取')
            painter.drawImage(QRectF((x-bounds.x())*density,(y-bounds.y())*density,w*density,h*density),source)
            del source
    finally:
        painter.end()
    check_cancelled(cancel)
    output = QSaveFile(str(path))
    output.setDirectWriteFallback(False)
    if not output.open(QIODevice.WriteOnly):
        raise OSError(output.errorString())
    try:
        if not image.save(output,'PNG'):
            raise OSError('PNG 编码或写入失败')
        check_cancelled(cancel)
        if not output.commit():
            raise OSError(output.errorString())
    except BaseException:
        output.cancelWriting()
        raise
    return dict(path=str(path), width=width, height=height, reduced=density < original_density-1e-9)
