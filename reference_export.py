"""参考画布图片合成：原图、透明背景、有界分辨率，支持剪贴板与 PNG 导出。"""
from collections import Counter, OrderedDict
import math
import os
from pathlib import Path
import tempfile

from PIL import Image
from PyQt5.QtCore import QBuffer, QIODevice, QPointF, QRectF, QSaveFile, QSize, Qt
from PyQt5.QtGui import QColor, QFont, QImage, QPainter, QPen, QTextLayout, QTextOption
from reference_annotations import (
    annotation_visual_bounds, annotation_z, blur_premultiplied_qimage, prepare_render_annotation,
    render_annotation_state,
)
from reference_document import OutputTarget
from reference_preview import BoardImageReader
from task_control import check_cancelled

MAX_PIXELS = 40_000_000
MAX_SIDE = 16384
MAX_SOURCE_PIXELS = 40_000_000
_DECODE_CACHE_BYTES = 32 * 1024 * 1024
_BACKDROP_SAMPLE_SIDE = 360


def _reader(data):
    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.ReadOnly)
    return buffer, BoardImageReader(buffer)


def _pixel_extent(value):
    # 缩放往返后的 920.0000000000001 仍是 920。真正的亚像素边缘则需要向上取整。
    nearest = round(value)
    return max(1, nearest if math.isclose(value, nearest, rel_tol=1e-12, abs_tol=1e-9) else math.ceil(value))


def _plain_image(reader, cancel):
    # 单图无需合成。8 位预乘再还原时，低透明度像素可能丢失大部分 RGB 信息。
    image = reader.read()
    if image.isNull():
        raise ValueError('原图片数据无法读取')
    check_cancelled(cancel)
    image = image.convertToFormat(QImage.Format_ARGB32)
    if image.textKeys():
        # 保持原来画布输出不携带来源注释的行为，只复制像素并让结果独立持有内存。
        image = QImage(image.constBits(), image.width(), image.height(), image.bytesPerLine(), image.format()).copy()
    if image.isNull():
        raise ValueError('导出图像内存不足')
    return dict(image=image, width=image.width(), height=image.height(), reduced=False)


def _blur_export_backdrop(image, area, radius):
    clipped = area.intersected(image.rect())
    if clipped.isEmpty():
        return None

    # 导出图是 32 位预乘 Alpha。完整落在图内时借用原图行步长，Qt 可直接做原有的高质量缩小。
    stride = image.bytesPerLine()
    offset = clipped.y() * stride + clipped.x() * 4
    end = offset + clipped.height() * stride
    if clipped == area and min(area.width(), area.height()) <= 1:
        return image.copy(area)  # 极细区域不做模糊，避免返回仍与画布共享像素的视图。
    bits = image.constBits()
    bits.setsize(image.sizeInBytes())
    pixels = memoryview(bits)
    if clipped == area and end <= len(pixels):
        view = QImage(pixels[offset:end], area.width(), area.height(), stride, image.format())
        return blur_premultiplied_qimage(view, blur_radius=radius, max_side=_BACKDROP_SAMPLE_SIDE)

    # 越过边界或最后一行缺少完整步长时，按四个独立通道缩小有效区域，避免复制高清裁片或重复预乘。
    ratio = min(1.0, _BACKDROP_SAMPLE_SIDE / max(area.width(), area.height()))
    width, height = area.width(), area.height()
    if ratio < 1.0:
        width, height = max(2, round(width * ratio)), max(2, round(height * ratio))
        radius = max(2.2, radius * ratio)
    dx, dy = width / area.width(), height / area.height()
    left = min(width - 1, round((clipped.x() - area.x()) * dx))
    top = min(height - 1, round((clipped.y() - area.y()) * dy))
    right = max(left + 1, round((clipped.right() + 1 - area.x()) * dx))
    bottom = max(top + 1, round((clipped.bottom() + 1 - area.y()) * dy))
    mapped = Image.frombuffer('CMYK', (image.width(), image.height()), pixels, 'raw', 'CMYK', stride, 1)
    box = (clipped.x(), clipped.y(), clipped.right() + 1, clipped.bottom() + 1)
    patch_w, patch_h = right - left, bottom - top
    sample_pixels = mapped.resize((patch_w, patch_h), Image.Resampling.BOX, box=box).tobytes()
    sample = QImage(sample_pixels, patch_w, patch_h, patch_w * 4, image.format())
    if clipped != area:
        padded = QImage(width, height, image.format())
        padded.fill(Qt.transparent)
        painter = QPainter(padded)
        painter.drawImage(left, top, sample)
        painter.end()
        sample = padded
    return blur_premultiplied_qimage(sample, blur_radius=radius, max_side=_BACKDROP_SAMPLE_SIDE)


def render_image(layers, assets, cancel=None, *, groups=(), annotations=()):
    """layers 为图片标识及矩形；groups 为组名及成员矩形；annotations 为标注快照。"""
    if not layers and not annotations:
        raise ValueError('画布里还没有可导出的图片')
    bounds = QRectF()
    density = 2.0 if not layers else 0.0
    metadata = {}
    remaining = Counter()
    occupied = []
    paint_order = []
    for index, layer in enumerate(layers):
        key, x, y, w, h = layer[:5]
        z = layer[5] if len(layer) == 6 else index
        paint_order.append((z, layer[:5], None))
        check_cancelled(cancel)
        if not all(math.isfinite(v) for v in (x,y,w,h)) or min(w,h) <= 0:
            raise ValueError('图片位置或尺寸无效')
        rect = QRectF(x,y,w,h)
        bounds = bounds.united(rect)
        occupied.append(rect)
        remaining[key] += 1
        if key not in metadata:
            buffer, reader = _reader(assets[key])
            size = reader.size()
            if size.isEmpty() or size.width()*size.height() > MAX_SOURCE_PIXELS:
                raise ValueError('原图片尺寸无效或超过 4000 万像素')
            metadata[key] = (size.width(),size.height())
            if (len(layers) == 1 and not groups and not annotations
                    and max(size.width(), size.height()) <= MAX_SIDE and size.width()*size.height() <= MAX_PIXELS
                    and math.isclose(size.width()*h, size.height()*w, rel_tol=1e-9)):
                return _plain_image(reader, cancel)
        iw,ih = metadata[key]
        density = max(density, iw/w, ih/h)
    # 在后台按场景尺寸排版完整组名；标题参与边界计算，不随当前视图缩放。
    titles = []
    frames = []
    font = QFont('Microsoft YaHei UI')
    font.setPixelSize(16)
    font.setWeight(QFont.DemiBold)
    for name,x,y,w,h in groups:
        check_cancelled(cancel)
        if not all(math.isfinite(v) for v in (x,y,w,h)) or min(w,h) <= 0:
            raise ValueError('分组位置或尺寸无效')
        layout = QTextLayout(name,font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        title_width = max(20,w)
        height = 2.0
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(title_width-4)
            line.setPosition(QPointF(2,height))
            height += line.height()
        layout.endLayout()
        title = QRectF(x,y-height-10,title_width,height+2)
        # 长标题可能占用上一排图片的位置；只上移标题，不改图片原有排列。
        for obstacle in sorted(occupied,key=lambda r:r.bottom(),reverse=True):
            if title.intersects(obstacle.adjusted(0,-8,0,8)):
                title.moveBottom(obstacle.top()-8)
        occupied.append(title)
        frame = QRectF(x,y,w,h).united(title).adjusted(-12,-8,12,12)
        frames.append(frame)
        bounds = bounds.united(frame)
        titles.append((layout,title.topLeft()))
    for state in annotations:
        check_cancelled(cancel)
        ann = prepare_render_annotation(state)
        z = annotation_z(ann['tool'], ann.get('backdrop'), ann.get('z', 0), ann.get('layer_z'))
        paint_order.append((z, None, ann))
        ann_rect = annotation_visual_bounds(ann)
        if not ann_rect.isEmpty():
            bounds = bounds.united(ann_rect)
    original_density = density
    density = min(density, MAX_SIDE/bounds.width(), MAX_SIDE/bounds.height(),
                  math.sqrt(MAX_PIXELS/(bounds.width()*bounds.height())))
    width = _pixel_extent(bounds.width()*density)
    height = _pixel_extent(bounds.height()*density)
    # 依次试算保留当前宽或高时另一边允许的最大整数尺寸，取缩放较少的方案。
    if width*height > MAX_PIXELS:
        density = max((MAX_PIXELS // height) / bounds.width(), (MAX_PIXELS // width) / bounds.height())
        width = _pixel_extent(bounds.width()*density)
        height = _pixel_extent(bounds.height()*density)
    image = QImage(width,height,QImage.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise ValueError('导出图像内存不足，请减少导出图片数量')
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    try:
        # 组框先绘制到图片下方，使用固定的非选中样式，避免导出蓝色选区效果。
        painter.save()
        painter.scale(density,density)
        painter.translate(-bounds.x(),-bounds.y())
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor('#8c96aa'),1))
        painter.setBrush(QColor(139,108,245,18))
        for frame in frames:
            check_cancelled(cancel)
            # 让描边完全落在导出边界内，避免最外侧边框被裁掉一半。
            painter.drawRoundedRect(frame.adjusted(.5,.5,-.5,-.5),8,8)
        painter.restore()
        painter.scale(density,density)
        painter.translate(-bounds.x(),-bounds.y())
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setPen(QColor('#66519b'))
        for layout,position in titles:
            check_cancelled(cancel)
            layout.draw(painter,position)

        def _sample_export_backdrop(scene_box):
            px_rc = QRectF(
                (scene_box.x() - bounds.x()) * density,
                (scene_box.y() - bounds.y()) * density,
                scene_box.width() * density,
                scene_box.height() * density,
            )
            return _blur_export_backdrop(image, px_rc.toAlignedRect(), max(6.0, 8.5 * density))

        decoded = OrderedDict()
        decoded_bytes = 0
        for _, layer, ann in sorted(paint_order, key=lambda entry: entry[0]):
            check_cancelled(cancel)
            if ann is not None:
                render_annotation_state(painter, ann, backdrop_sampler=_sample_export_backdrop)
                continue
            key, x, y, w, h = layer
            iw, ih = metadata[key]
            target = QSize(_pixel_extent(w*density), _pixel_extent(h*density))
            decode_size = QSize(iw, ih)
            if target.width() < iw and target.height() < ih:
                # 间距很大时短边可能被 Qt 取整到 0，合法的原图也会解码失败。
                decode_size = decode_size.scaled(target, Qt.KeepAspectRatio).expandedTo(QSize(1, 1))
            variant = (key, decode_size.width(), decode_size.height())
            remaining[key] -= 1
            source = decoded.get(variant)
            if source is None:
                buffer, reader = _reader(assets[key])
                if decode_size != QSize(iw, ih):
                    reader.setScaledSize(decode_size)
                source = reader.read()
                if source.isNull():
                    raise ValueError('原图片数据无法读取')
                size = source.sizeInBytes()
                if remaining[key] and size <= _DECODE_CACHE_BYTES:
                    while decoded_bytes + size > _DECODE_CACHE_BYTES:
                        decoded_bytes -= decoded.popitem(last=False)[1].sizeInBytes()
                    decoded[variant] = source
                    decoded_bytes += size
            elif remaining[key]:
                decoded.move_to_end(variant)
            else:
                decoded_bytes -= decoded.pop(variant).sizeInBytes()
            if min(w, h) * density < 1:
                # 只在图像投影小于一个像素时按覆盖率混合，避免整张图被舍入成透明。
                painter.save()
                painter.setRenderHint(QPainter.Antialiasing)
                painter.drawImage(QRectF(x, y, w, h), source)
                painter.restore()
            else:
                painter.drawImage(QRectF(x, y, w, h), source)
            del source
    finally:
        painter.end()
    check_cancelled(cancel)
    return dict(image=image, width=width, height=height, reduced=density < original_density-1e-9)


def render_clipboard_image(layers, assets, cancel=None, *, groups=(), annotations=()):
    """后台合成并编码 PNG；Qt 图片格式与 PNG 双格式兼顾聊天软件和透明通道。"""
    result = render_image(layers, assets, cancel, groups=groups, annotations=annotations)
    buffer = QBuffer()
    if not buffer.open(QIODevice.WriteOnly) or not result['image'].save(buffer, 'PNG'):
        raise OSError('剪贴板图片编码失败')
    check_cancelled(cancel)
    result['png'] = bytes(buffer.data())
    return result


def export_png(path, layers, assets, cancel=None, *, groups=(), annotations=(), target=None):
    if target is None:
        target = OutputTarget.capture(path)
    elif target.path != Path(path):
        raise ValueError('导出路径与确认的文件不一致')
    target.check()
    result = render_image(layers, assets, cancel, groups=groups, annotations=annotations)
    image = result.pop('image')
    check_cancelled(cancel)
    # QSaveFile.commit 会直接替换同名文件。先提交到同目录的暂存文件，再按确认时的版本发布。
    fd, temporary = tempfile.mkstemp(prefix='.LumiPin-', suffix='.tmp', dir=target.path.parent)
    try:
        os.close(fd)
        _write_png(temporary, image, cancel)
        check_cancelled(cancel)
        target.publish(temporary)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return dict(path=str(path), **result)


def _write_png(path, image, cancel):
    output = QSaveFile(path)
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
