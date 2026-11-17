"""参考画布图片合成：原图、透明背景、有界分辨率，支持剪贴板与 PNG 导出。"""
import math

from PyQt5.QtCore import QBuffer, QIODevice, QPointF, QRectF, QSaveFile, QSize, Qt
from PyQt5.QtGui import QColor, QFont, QImage, QImageReader, QPainter, QPen, QTextLayout, QTextOption
from reference_annotations import annotation_visual_bounds, blur_premultiplied_qimage, render_annotation_state
from task_control import check_cancelled

MAX_PIXELS = 40_000_000
MAX_SIDE = 16384
MAX_SOURCE_PIXELS = 40_000_000


def _reader(data):
    buffer = QBuffer()
    buffer.setData(data)
    buffer.open(QIODevice.ReadOnly)
    return buffer, QImageReader(buffer)


def render_image(layers, assets, cancel=None, *, groups=(), annotations=()):
    """layers 为图片标识及矩形；groups 为组名及成员矩形；annotations 为标注快照。"""
    if not layers and not annotations:
        raise ValueError('画布里还没有可导出的图片')
    bounds = QRectF()
    density = 2.0 if not layers else 0.0
    metadata = {}
    occupied = []
    for key, x, y, w, h in layers:
        check_cancelled(cancel)
        if not all(math.isfinite(v) for v in (x,y,w,h)) or min(w,h) <= 0:
            raise ValueError('图片位置或尺寸无效')
        rect = QRectF(x,y,w,h)
        bounds = bounds.united(rect)
        occupied.append(rect)
        if key not in metadata:
            buffer, reader = _reader(assets[key])
            size = reader.size()
            if not size.isValid() or size.width()*size.height() > MAX_SOURCE_PIXELS:
                raise ValueError('原图片尺寸无效或超过 4000 万像素')
            metadata[key] = (size.width(),size.height())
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
    ordered_annotations = sorted(annotations, key=lambda a: (a.get('z', 0), a.get('id', '')))
    for ann in ordered_annotations:
        check_cancelled(cancel)
        ann_rect = annotation_visual_bounds(ann)
        if not ann_rect.isEmpty():
            bounds = bounds.united(ann_rect)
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
        painter.scale(density,density)
        painter.translate(-bounds.x(),-bounds.y())
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setPen(QColor('#66519b'))
        for layout,position in titles:
            check_cancelled(cancel)
            layout.draw(painter,position)
        if ordered_annotations:
            def _sample_export_backdrop(scene_box):
                px_rc = QRectF(
                    (scene_box.x() - bounds.x()) * density,
                    (scene_box.y() - bounds.y()) * density,
                    scene_box.width() * density,
                    scene_box.height() * density,
                )
                aligned = px_rc.toAlignedRect()
                clipped = aligned.intersected(image.rect())
                if clipped.isEmpty():
                    return None
                cropped = image.copy(clipped)
                if clipped != aligned and aligned.width() > 0 and aligned.height() > 0:
                    full = QImage(aligned.size(), QImage.Format_ARGB32_Premultiplied)
                    full.fill(Qt.transparent)
                    sub_p = QPainter(full)
                    sub_p.drawImage(clipped.topLeft() - aligned.topLeft(), cropped)
                    sub_p.end()
                    cropped = full
                return blur_premultiplied_qimage(cropped, blur_radius=max(6.0, 8.5 * density), max_side=360)

            backdrop_rects = [a for a in ordered_annotations if a.get('tool') == 'rect' and a.get('backdrop') == 'blur_dark']
            foreground_anns = [a for a in ordered_annotations if not (a.get('tool') == 'rect' and a.get('backdrop') == 'blur_dark')]
            for ann in backdrop_rects:
                check_cancelled(cancel)
                render_annotation_state(painter, ann, backdrop_sampler=_sample_export_backdrop)
            for ann in foreground_anns:
                check_cancelled(cancel)
                render_annotation_state(painter, ann, backdrop_sampler=_sample_export_backdrop)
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


def export_png(path, layers, assets, cancel=None, *, groups=(), annotations=()):
    result = render_image(layers, assets, cancel, groups=groups, annotations=annotations)
    image = result.pop('image')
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
    return dict(path=str(path), **result)
