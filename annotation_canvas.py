# -*- coding: utf-8 -*-
"""
LumiPin 标注图元与渲染引擎。
支持几何图形、画笔、箭头、文字、序号、水印、马赛克与局部放大。
"""

import copy
import math
from dataclasses import dataclass, field
from itertools import pairwise
from typing import List, Optional
from PyQt5.QtCore import QPointF, QRect, QRectF, Qt
from PyQt5.QtGui import (
    QAbstractTextDocumentLayout,
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPalette,
    QPen,
    QPolygonF,
    QTextDocument,
    QTextOption,
)


@dataclass
class AnnotationItem:
    """单个标注图元数据模型"""
    tool: str  # "rect", "ellipse", "highlight", "pencil", "marker", "arrow", "line", "magnifier", "text", "watermark", "serial", "mosaic_brush", "mosaic_rect"
    color: str = "#d84a2f"
    width: int = 3
    fill: bool = False
    start: QPointF = field(default_factory=lambda: QPointF(0, 0))
    end: QPointF = field(default_factory=lambda: QPointF(0, 0))
    points: List[QPointF] = field(default_factory=list)
    text: str = ""
    font_size: int = 18
    serial_num: int = 1
    mosaic_mode: str = "pixelate"  # "pixelate" | "blur" | "smart_erase"
    zoom_factor: float = 2.5
    text_background: str = "none"  # none / solid / dark
    text_width: int = 0  # 文本可用宽度，不含背景和尖角。0 表示按原始文字宽度绘制。

    def clone(self) -> "AnnotationItem":
        return AnnotationItem(
            tool=self.tool,
            color=self.color,
            width=self.width,
            fill=self.fill,
            start=QPointF(self.start),
            end=QPointF(self.end),
            points=[QPointF(p) for p in self.points],
            text=self.text,
            font_size=self.font_size,
            serial_num=self.serial_num,
            mosaic_mode=self.mosaic_mode,
            zoom_factor=self.zoom_factor,
            text_background=self.text_background,
            text_width=self.text_width,
        )

    def extend_to(self, point: QPointF) -> None:
        """移动和松开都记录笔迹，避免快速划线丢掉末段或重复记录同一点。"""
        self.end = point
        if self.tool in ("pencil", "marker", "mosaic_brush") and (not self.points or self.points[-1] != point):
            self.points.append(point)

    def translate(self, dx: float, dy: float) -> None:
        self.start = QPointF(self.start.x() + dx, self.start.y() + dy)
        self.end = QPointF(self.end.x() + dx, self.end.y() + dy)
        self.points = [QPointF(p.x() + dx, p.y() + dy) for p in self.points]

    def hit_test(self, pt: QPointF) -> bool:
        """检测点 pt (选区内局部坐标) 是否命中该标注图元，用于橡皮擦或拖拽移动"""
        margin = max(8.0, float(self.width) + 4.0)
        if self.tool in ("rect", "ellipse", "highlight", "mosaic_rect"):
            rect = QRectF(self.start, self.end).normalized().adjusted(-margin, -margin, margin, margin)
            return rect.contains(pt)
        elif self.tool in ("arrow", "arrow_line", "line"):
            if _dist_point_to_segment(pt, self.start, self.end) <= margin:
                return True
            if self.tool == "arrow" and self.text:
                mid = QPointF((self.start.x() + self.end.x()) * 0.5, (self.start.y() + self.end.y()) * 0.5)
                pill_w = max(48.0, len(self.text) * 14.0 + 20.0)
                pill_rc = QRectF(mid.x() - pill_w * 0.5, mid.y() - 16.0, pill_w, 32.0)
                if pill_rc.contains(pt):
                    return True
            return False
        elif self.tool in ("pencil", "marker", "mosaic_brush"):
            if len(self.points) == 1:
                point = self.points[0]
                return math.hypot(pt.x() - point.x(), pt.y() - point.y()) <= margin
            return any(_dist_point_to_segment(pt, a, b) <= margin for a, b in pairwise(self.points))
        elif self.tool == "serial":
            r = max(14.0, float(self.width) * 3.0)
            if math.hypot(pt.x() - self.start.x(), pt.y() - self.start.y()) <= r + 4.0:
                return True
            if math.hypot(self.end.x() - self.start.x(), self.end.y() - self.start.y()) > r + 8.0:
                return _dist_point_to_segment(pt, self.start, self.end) <= margin
            return False
        elif self.tool == "magnifier":
            radius = max(42.0, math.hypot(self.end.x() - self.start.x(), self.end.y() - self.start.y()))
            return math.hypot(pt.x() - self.start.x(), pt.y() - self.start.y()) <= radius + 6.0
        elif self.tool == "text":
            return self.bounding_rect().contains(pt)
        elif self.tool == "watermark":
            return False
        return False

    def bounding_rect(self) -> QRectF:
        """返回图元的视觉外接矩形（用于绘制选中高亮虚线框）"""
        if self.tool in ("rect", "ellipse", "highlight", "mosaic_rect", "arrow", "arrow_line", "line"):
            rc = QRectF(self.start, self.end).normalized().adjusted(-6, -6, 6, 6)
            if self.tool == "arrow" and self.text:
                mid = QPointF((self.start.x() + self.end.x()) * 0.5, (self.start.y() + self.end.y()) * 0.5)
                pill_w = max(48.0, len(self.text) * 14.0 + 20.0)
                pill_rc = QRectF(mid.x() - pill_w * 0.5, mid.y() - 16.0, pill_w, 32.0)
                rc = rc.united(pill_rc)
            return rc
        elif self.tool in ("pencil", "marker", "mosaic_brush") and self.points:
            xs = [p.x() for p in self.points]
            ys = [p.y() for p in self.points]
            pad = max(6.0, self.width * 2.0)
            return QRectF(min(xs) - pad, min(ys) - pad, (max(xs) - min(xs)) + pad * 2, (max(ys) - min(ys)) + pad * 2)
        elif self.tool == "serial":
            r = max(14.0, 9.0 + self.width * 1.2)
            base_rc = QRectF(self.start.x() - r - 4, self.start.y() - r - 4, (r + 4) * 2, (r + 4) * 2)
            if math.hypot(self.end.x() - self.start.x(), self.end.y() - self.start.y()) > r + 8.0:
                return base_rc.united(QRectF(self.start, self.end).normalized().adjusted(-6, -6, 6, 6))
            return base_rc
        elif self.tool == "magnifier":
            radius = max(42.0, math.hypot(self.end.x() - self.start.x(), self.end.y() - self.start.y())) + 4.0
            return QRectF(self.start.x() - radius, self.start.y() - radius, radius * 2, radius * 2)
        elif self.tool == "text":
            if self.text_background == "solid":
                return text_callout_path(text_annotation_rect(self), self.font_size).boundingRect().adjusted(-3, -3, 3, 3)
            return text_annotation_rect(self).adjusted(-3, -3, 3, 3)
        return QRectF()


@dataclass(frozen=True)
class _AnnotationListEdit:
    index: int
    item: AnnotationItem
    insert: bool


@dataclass(frozen=True)
class _AnnotationUpdate:
    item: AnnotationItem
    before: dict
    after: dict


class AnnotationHistory:
    """按操作记录图元增删、移动与属性修改。更新保留原图元身份和叠放顺序。"""

    def __init__(self, items: List[AnnotationItem]):
        self.items = items
        self._undo = [(_AnnotationListEdit(index, item, True),) for index, item in enumerate(items)]
        self._redo = []

    def clear(self):
        self.items.clear()
        self._undo.clear()
        self._redo.clear()

    def append(self, item):
        self._record((_AnnotationListEdit(len(self.items), item, True),))

    def remove(self, *items):
        removed = {id(item) for item in items}
        edits = tuple(_AnnotationListEdit(index, self.items[index], False)
                      for index in range(len(self.items) - 1, -1, -1)
                      if id(self.items[index]) in removed)
        if edits:
            self._record(edits)
        return bool(edits)

    def next_serial(self):
        return 1 + max((item.serial_num for item in self.items if item.tool == "serial"), default=0)

    def update(self, item, **values):
        changed = {key: value for key, value in values.items() if getattr(item, key) != value}
        if changed and any(existing is item for existing in self.items):
            before = {key: getattr(item, key) for key in changed}
            self._record((_AnnotationUpdate(item, before, changed),))

    def record_move(self, item, original):
        # 拖动期间实时移动，松开后才入栈。translate 会替换坐标与路径列表，保留两端快照。
        if item.start == original.start or not any(existing is item for existing in self.items):
            return
        def geometry(mark):
            return dict(start=mark.start, end=mark.end, points=mark.points)
        self._record((_AnnotationUpdate(item, geometry(original), geometry(item)),))

    def move(self, item, dx, dy):
        original = copy.copy(item)
        item.translate(dx, dy)
        self.record_move(item, original)

    def _record(self, edits):
        self._apply(edits, forward=True)
        self._undo.append(edits)
        self._redo.clear()

    def _apply(self, edits, forward):
        restored = None
        for edit in edits if forward else reversed(edits):
            if isinstance(edit, _AnnotationUpdate):
                for key, value in (edit.after if forward else edit.before).items():
                    setattr(edit.item, key, value)
                restored = edit.item
            elif edit.insert == forward:
                self.items.insert(edit.index, edit.item)
                restored = edit.item
            else:
                self.items.pop(edit.index)
        return restored

    def undo(self):
        return self._step(self._undo, self._redo, forward=False)

    def redo(self):
        return self._step(self._redo, self._undo, forward=True)

    def _step(self, source, destination, forward):
        if not source:
            return False, None
        edits = source.pop()
        restored = self._apply(edits, forward)
        destination.append(edits)
        return True, restored


def text_annotation_padding(item):
    return (item.font_size*.45, item.font_size*.25) if item.text_background != 'none' else (2, 2)


def _text_document(item):
    """沿用输入框的纯文本排版规则，保留用户换行和完整字形。"""
    document = QTextDocument()
    document.setUndoRedoEnabled(False)
    document.setDocumentMargin(0)
    document.setDefaultFont(QFont("Microsoft YaHei UI", item.font_size, QFont.Bold))
    option = document.defaultTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    document.setDefaultTextOption(option)
    document.setPlainText(item.text or ' ')
    document.setTextWidth(item.text_width or -1)
    return document


def text_annotation_rect(item, document=None):
    """渲染、选中和拖动共用文字及底色范围。"""
    document = document or _text_document(item)
    metrics = QFontMetricsF(document.defaultFont())
    width = max(1, item.text_width, document.idealWidth())
    rect = QRectF(item.start.x(), item.start.y() + item.font_size * 1.38 * .8 - metrics.ascent(),
                  width, document.size().height())
    pad_x, pad_y = text_annotation_padding(item)
    return rect.adjusted(-pad_x, -pad_y, pad_x, pad_y)


def text_annotation_colors(color, mode):
    foreground = QColor(color)
    if mode == 'solid':
        channels = [c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4
                    for c in (foreground.redF(), foreground.greenF(), foreground.blueF())]
        luminance = sum(c*w for c, w in zip(channels, (.2126, .7152, .0722)))
        return QColor('black' if luminance > .179 else 'white'), foreground
    if mode == 'dark':
        return QColor('white'), QColor(20, 22, 28, 225)
    return foreground, QColor(Qt.transparent)


def default_callout_tip(box: QRectF, font_size: float) -> QPointF:
    """为单击生成的文字气泡添加默认左下短尖角。"""
    fs = max(0.2, float(font_size))
    return QPointF(box.left() - fs * 0.95, box.bottom() + fs * 0.48)


def build_callout_bubble_path(box: QRectF, radius: float, tip: QPointF, font_size: float) -> QPainterPath:
    """用内缩矩形约束尖角根部，将它和圆角气泡框接成一条路径。"""
    body = QPainterPath()
    body.addRoundedRect(box, radius, radius)
    if box.contains(tip):
        return body

    fs = max(0.2, float(font_size))
    min_dim = min(box.width(), box.height())
    inset = min(max(radius, fs * 0.46), min_dim * 0.46)
    core = box.adjusted(inset, inset, -inset, -inset)
    ax = min(max(tip.x(), core.left()), core.right())
    ay = min(max(tip.y(), core.top()), core.bottom())
    dx = ax - tip.x()
    dy = ay - tip.y()
    dist = math.hypot(dx, dy)
    if dist < 1e-4:
        return body

    px, py = -dy / dist, dx / dist
    half_w = inset * 0.84
    tail = QPainterPath()
    tail.addPolygon(QPolygonF([
        tip,
        QPointF(ax + px * half_w, ay + py * half_w),
        QPointF(ax - px * half_w, ay - py * half_w),
    ]))
    tail.closeSubpath()
    return body.united(tail)


def text_callout_path(box, font_size):
    radius = min(font_size * .38, min(box.width(), box.height()) * .36)
    return build_callout_bubble_path(box, radius, default_callout_tip(box, font_size), font_size)


def fit_text_annotation(item, size, *, editing=False):
    """原地排版并移入画面。尖角和内边距计入范围，选中时的虚线外框不参与。"""
    pad_x, _ = text_annotation_padding(item)
    tip = item.font_size * .95 if item.text_background == 'solid' else 0
    limit = math.floor(size.width() - 2 * pad_x - tip)
    metrics = QFontMetricsF(QFont('Microsoft YaHei UI', item.font_size, QFont.Bold))
    natural = max(metrics.horizontalAdvance(line) for line in item.text.split('\n'))
    if editing or item.text_width or natural > limit:
        # 为输入光标留出空间，贴图沿用相同的边距。
        item.text_width = max(1, min(limit, math.ceil(natural) + 2))
    bounds = text_annotation_rect(item)
    if item.text_background == 'solid':
        bounds = text_callout_path(bounds, item.font_size).boundingRect()
    left = max(0, min(bounds.left(), size.width() - bounds.width()))
    top = max(0, min(bounds.top(), size.height() - bounds.height()))
    item.translate(left - bounds.left(), top - bounds.top())
    return bounds.width() <= size.width() + .01 and bounds.height() <= size.height() + .01


def apply_shift_constraint(tool: str, start: QPointF, end: QPointF) -> QPointF:
    """
    按住 Shift 键绘制时的几何正交约束：
    - 矩形/椭圆/打码框/高亮框：锁定 1:1 正方形或正圆
    - 箭头/直线：锁定 45° 倍数角（0°, 45°, 90°, 135°, 180°...）
    """
    dx = end.x() - start.x()
    dy = end.y() - start.y()
    if tool in ("rect", "ellipse", "highlight", "mosaic_rect"):
        side = max(abs(dx), abs(dy))
        sx = 1.0 if dx >= 0 else -1.0
        sy = 1.0 if dy >= 0 else -1.0
        return QPointF(start.x() + side * sx, start.y() + side * sy)
    elif tool in ("arrow", "arrow_line", "line"):
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            return end
        angle = math.atan2(dy, dx)
        snap_step = math.pi / 4.0  # 45 度
        snapped_angle = round(angle / snap_step) * snap_step
        return QPointF(start.x() + math.cos(snapped_angle) * dist, start.y() + math.sin(snapped_angle) * dist)
    return end


def _dist_point_to_segment(p: QPointF, a: QPointF, b: QPointF) -> float:
    vx, vy = b.x() - a.x(), b.y() - a.y()
    wx, wy = p.x() - a.x(), p.y() - a.y()
    c1 = vx * wx + vy * wy
    if c1 <= 0:
        return math.hypot(p.x() - a.x(), p.y() - a.y())
    c2 = vx * vx + vy * vy
    if c2 <= c1:
        return math.hypot(p.x() - b.x(), p.y() - b.y())
    b_ratio = c1 / c2
    pbx, pby = a.x() + b_ratio * vx, a.y() + b_ratio * vy
    return math.hypot(p.x() - pbx, p.y() - pby)


class AnnotationRenderer:
    """负责将所有 AnnotationItem 高清渲染到 QPainter 上"""

    @staticmethod
    def render_all(
        painter: QPainter,
        items: List[AnnotationItem],
        base_crop_qimg: QImage,
        mosaic_pixel_qimg: Optional[QImage],
        mosaic_blur_qimg: Optional[QImage],
        offset: QPointF = QPointF(0, 0),
        active_item: Optional[AnnotationItem] = None,
        selected_item: Optional[AnnotationItem] = None,
        mosaic_erase_qimg: Optional[QImage] = None,
    ) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.translate(offset)

        all_to_draw = list(items)
        if active_item is not None:
            all_to_draw.append(active_item)

        # 若包含智能擦除 (Pro) 且尚未传入缓存，则按需构建智能背景擦除底图
        if mosaic_erase_qimg is None and not base_crop_qimg.isNull():
            has_smart_erase = any(
                it.tool in ("mosaic_brush", "mosaic_rect") and it.mosaic_mode == "smart_erase"
                for it in all_to_draw
            )
            if has_smart_erase:
                from pro_features import SmartEraseEngine
                mosaic_erase_qimg = SmartEraseEngine.build_smart_erase_cache(base_crop_qimg)

        # 第一遍：先绘制底层马赛克与水印，保证后续箭头/文字/序号覆盖在马赛克之上
        for item in all_to_draw:
            if item.tool in ("mosaic_brush", "mosaic_rect", "watermark"):
                AnnotationRenderer._draw_single(
                    painter, item, base_crop_qimg, mosaic_pixel_qimg, mosaic_blur_qimg, mosaic_erase_qimg
                )

        # 第二遍：绘制常规几何、画笔、箭头、放大镜、文字、序号
        for item in all_to_draw:
            if item.tool not in ("mosaic_brush", "mosaic_rect", "watermark"):
                AnnotationRenderer._draw_single(
                    painter, item, base_crop_qimg, mosaic_pixel_qimg, mosaic_blur_qimg, mosaic_erase_qimg
                )

        # 第三遍：若当前有选中的标注图元，绘制精致的选中控制外框
        if selected_item is not None and selected_item in items:
            brc = selected_item.bounding_rect()
            if not brc.isEmpty():
                painter.save()
                painter.setPen(QPen(QColor("#1677ff"), 1.2, Qt.DashLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(brc, 3.0, 3.0)
                # 四个角点小圆柄
                painter.setPen(QPen(QColor("#1677ff"), 1.2))
                painter.setBrush(QColor("#ffffff"))
                for cpt in [brc.topLeft(), brc.topRight(), brc.bottomLeft(), brc.bottomRight()]:
                    painter.drawEllipse(cpt, 3.2, 3.2)
                painter.restore()

        painter.restore()

    @staticmethod
    def _draw_single(
        painter: QPainter,
        item: AnnotationItem,
        base_crop_qimg: QImage,
        mosaic_pixel_qimg: Optional[QImage],
        mosaic_blur_qimg: Optional[QImage],
        mosaic_erase_qimg: Optional[QImage] = None,
    ) -> None:
        qcolor = QColor(item.color)

        if item.tool == "rect":
            rect = QRectF(item.start, item.end).normalized()
            pen = QPen(qcolor, item.width, Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin)
            painter.setPen(pen)
            if item.fill:
                fill_c = QColor(qcolor)
                fill_c.setAlpha(60)
                painter.setBrush(QBrush(fill_c))
            else:
                painter.setBrush(Qt.NoBrush)
            painter.drawRect(rect)

        elif item.tool == "ellipse":
            rect = QRectF(item.start, item.end).normalized()
            pen = QPen(qcolor, item.width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            if item.fill:
                fill_c = QColor(qcolor)
                fill_c.setAlpha(60)
                painter.setBrush(QBrush(fill_c))
            else:
                painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(rect)

        elif item.tool == "highlight":
            rect = QRectF(item.start, item.end).normalized()
            hl_color = QColor(qcolor)
            hl_color.setAlpha(95)
            border_color = QColor(qcolor)
            border_color.setAlpha(180)
            painter.setPen(QPen(border_color, 1.5, Qt.SolidLine))
            painter.setBrush(QBrush(hl_color))
            painter.drawRoundedRect(rect, 3.0, 3.0)

        elif item.tool in ("pencil", "marker"):
            if not item.points:
                return
            draw_color = QColor(qcolor)
            pen_width = item.width
            if item.tool == "marker":
                draw_color.setAlpha(110)
                pen_width = max(14, item.width * 4)
                pen = QPen(draw_color, pen_width, Qt.SolidLine, Qt.SquareCap, Qt.RoundJoin)
            else:
                pen = QPen(draw_color, pen_width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            if len(item.points) == 1:
                painter.drawPoint(item.points[0])
            else:
                path = QPainterPath(item.points[0])
                for i in range(1, len(item.points) - 1):
                    mid = QPointF(
                        (item.points[i].x() + item.points[i + 1].x()) * 0.5,
                        (item.points[i].y() + item.points[i + 1].y()) * 0.5,
                    )
                    path.quadTo(item.points[i], mid)
                path.lineTo(item.points[-1])
                painter.drawPath(path)

        elif item.tool == "line":
            pen = QPen(qcolor, item.width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            painter.drawLine(item.start, item.end)

        elif item.tool == "arrow":
            AnnotationRenderer._draw_tapered_arrow(painter, item.start, item.end, qcolor, item.width, item.text)

        elif item.tool == "magnifier":
            AnnotationRenderer._draw_magnifier_lens(painter, item, base_crop_qimg, qcolor)

        elif item.tool == "serial":
            AnnotationRenderer._draw_serial_badge(painter, item, qcolor)

        elif item.tool == "text":
            if not item.text:
                return
            painter.save()
            document = _text_document(item)
            box = text_annotation_rect(item, document)
            foreground, background = text_annotation_colors(item.color, item.text_background)
            if item.text_background == 'solid':
                painter.fillPath(text_callout_path(box, item.font_size), background)
            elif background.alpha():
                painter.setPen(Qt.NoPen)
                painter.setBrush(background)
                radius = max(3.0, item.font_size * .3)
                painter.drawRoundedRect(box, radius, radius)
            painter.translate(box.topLeft() + QPointF(*text_annotation_padding(item)))
            context = QAbstractTextDocumentLayout.PaintContext()
            if item.text_background == 'none':
                painter.save()
                painter.translate(1.2, 1.2)
                context.palette.setColor(QPalette.Text, QColor(0, 0, 0, 120))
                document.documentLayout().draw(painter, context)
                painter.restore()
            context.palette.setColor(QPalette.Text, foreground)
            document.documentLayout().draw(painter, context)
            painter.restore()

        elif item.tool == "watermark":
            AnnotationRenderer._draw_watermark(
                painter,
                QRectF(0, 0, base_crop_qimg.width(), base_crop_qimg.height()),
                item.text or "LumiPin 保密水印",
                qcolor,
                item.font_size,
            )

        elif item.tool in ("mosaic_brush", "mosaic_rect"):
            if item.mosaic_mode == "smart_erase":
                src_mosaic = mosaic_erase_qimg
            elif item.mosaic_mode == "blur":
                src_mosaic = mosaic_blur_qimg
            else:
                src_mosaic = mosaic_pixel_qimg
            if src_mosaic is None or src_mosaic.isNull():
                return
            painter.save()
            if item.tool == "mosaic_rect":
                rect = QRectF(item.start, item.end).normalized()
                painter.setClipRect(rect)
                painter.drawImage(QPointF(0, 0), src_mosaic)
            else:
                if len(item.points) == 1:
                    path = QPainterPath()
                    r = max(12.0, float(item.width) * 2.5)
                    path.addEllipse(item.points[0], r, r)
                    painter.setClipPath(path)
                    painter.drawImage(QPointF(0, 0), src_mosaic)
                elif len(item.points) > 1:
                    raw_path = QPainterPath(item.points[0])
                    for p in item.points[1:]:
                        raw_path.lineTo(p)
                    stroker = QPainterPathStroker()
                    stroker.setWidth(max(20.0, float(item.width) * 5.0))
                    stroker.setCapStyle(Qt.RoundCap)
                    stroker.setJoinStyle(Qt.RoundJoin)
                    clip_path = stroker.createStroke(raw_path)
                    painter.setClipPath(clip_path)
                    painter.drawImage(QPointF(0, 0), src_mosaic)
            painter.restore()

    @staticmethod
    def _draw_tapered_arrow(
        painter: QPainter,
        start: QPointF,
        end: QPointF,
        color: QColor,
        width: int,
        comment_text: str = "",
    ) -> None:
        """绘制流线锥形箭头（尾部纤细，向箭头前端平滑加粗）+ Pro 双击箭头标注文字胶囊"""
        dx = end.x() - start.x()
        dy = end.y() - start.y()
        length = math.hypot(dx, dy)
        if length < 3.0:
            return

        angle = math.atan2(dy, dx)
        head_len = min(length * 0.48, max(14.0, width * 4.2))
        head_width = max(11.0, width * 3.1)
        neck_width = max(3.5, width * 1.15)
        tail_width = max(1.2, width * 0.25)

        ux, uy = math.cos(angle), math.sin(angle)
        px, py = -uy, ux

        neck_x = end.x() - ux * (head_len * 0.72)
        neck_y = end.y() - uy * (head_len * 0.72)

        wing_x = end.x() - ux * head_len
        wing_y = end.y() - uy * head_len

        poly = QPolygonF([
            QPointF(start.x() + px * tail_width * 0.5, start.y() + py * tail_width * 0.5),
            QPointF(neck_x + px * neck_width * 0.5, neck_y + py * neck_width * 0.5),
            QPointF(wing_x + px * head_width * 0.5, wing_y + py * head_width * 0.5),
            end,
            QPointF(wing_x - px * head_width * 0.5, wing_y - py * head_width * 0.5),
            QPointF(neck_x - px * neck_width * 0.5, neck_y - py * neck_width * 0.5),
            QPointF(start.x() - px * tail_width * 0.5, start.y() - py * tail_width * 0.5),
        ])

        painter.save()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(color))
        painter.drawPolygon(poly)

        if comment_text.strip():
            # 在箭头中点渲染 Pro 级圆角说明胶囊
            mid = QPointF((start.x() + end.x()) * 0.5, (start.y() + end.y()) * 0.5)
            font = QFont("Microsoft YaHei UI", max(10, 9 + width // 2), QFont.Bold)
            painter.setFont(font)
            fm = painter.fontMetrics()
            tw = fm.horizontalAdvance(comment_text)
            th = fm.height()
            pill_w = tw + 18.0
            pill_h = th + 10.0
            pill_rc = QRectF(mid.x() - pill_w * 0.5, mid.y() - pill_h * 0.5, pill_w, pill_h)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 90))
            painter.drawRoundedRect(pill_rc.translated(0, 2.0), pill_h * 0.5, pill_h * 0.5)
            painter.setPen(QPen(QColor("#ffffff"), 1.6))
            painter.setBrush(QBrush(color))
            painter.drawRoundedRect(pill_rc, pill_h * 0.5, pill_h * 0.5)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(pill_rc, Qt.AlignCenter, comment_text)

        painter.restore()

    @staticmethod
    def _draw_serial_badge(painter: QPainter, item: AnnotationItem, color: QColor) -> None:
        """绘制序号标记 (带投影圆章 + 居中粗体数字 + 可选指示小箭头)"""
        r = max(13.0, 9.0 + item.width * 1.2)
        center = item.start
        painter.save()

        # 如果拖拽了距离，先画从圆章指向 end 的引线箭头
        dist = math.hypot(item.end.x() - center.x(), item.end.y() - center.y())
        if dist > r + 8.0:
            AnnotationRenderer._draw_tapered_arrow(painter, center, item.end, color, max(3, item.width))

        # 底部投影
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 80))
        painter.drawEllipse(QPointF(center.x() + 1.0, center.y() + 1.8), r, r)

        # 圆章主体与白色描边
        painter.setPen(QPen(QColor("#ffffff"), 2.0))
        painter.setBrush(QBrush(color))
        painter.drawEllipse(center, r, r)

        # 序号数字
        font = QFont("Segoe UI", int(r * 0.78), QFont.Bold)
        painter.setFont(font)
        painter.setPen(QColor("#ffffff"))
        rect = QRectF(center.x() - r, center.y() - r, r * 2, r * 2)
        painter.drawText(rect, Qt.AlignCenter, str(item.serial_num))
        painter.restore()

    @staticmethod
    def _draw_magnifier_lens(painter: QPainter, item: AnnotationItem, base_crop_qimg: QImage, color: QColor) -> None:
        """绘制局部放大镜标注 (对应 Mark.EditItemOrder 中的 Magnifier 工具)"""
        if base_crop_qimg.isNull():
            return
        center = item.start
        dx = item.end.x() - center.x()
        dy = item.end.y() - center.y()
        radius = max(42.0, math.hypot(dx, dy))
        zoom = max(1.8, item.zoom_factor)

        src_half = radius / zoom
        src_rect = QRectF(
            center.x() - src_half,
            center.y() - src_half,
            src_half * 2.0,
            src_half * 2.0,
        )
        dst_rect = QRectF(
            center.x() - radius,
            center.y() - radius,
            radius * 2.0,
            radius * 2.0,
        )

        painter.save()
        # 投影外环
        painter.setPen(QPen(QColor(0, 0, 0, 95), 5.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(center, radius + 1.5, radius + 1.5)

        # 圆形裁剪并绘制放大后的局部图像
        clip = QPainterPath()
        clip.addEllipse(center, radius, radius)
        painter.setClipPath(clip)
        painter.fillRect(dst_rect, QColor("#1e1e1e"))
        painter.drawImage(dst_rect, base_crop_qimg, src_rect)
        painter.setClipping(False)

        # 放大镜双层外框（外层主题色 + 内层亮白高光环）
        painter.setPen(QPen(color, max(2.5, float(item.width))))
        painter.drawEllipse(center, radius, radius)
        painter.setPen(QPen(QColor(255, 255, 255, 210), 1.5))
        painter.drawEllipse(center, radius - 2.0, radius - 2.0)
        painter.restore()

    @staticmethod
    def _draw_watermark(painter: QPainter, bounds: QRectF, text: str, color: QColor, font_size: int) -> None:
        """绘制全图斜向防伪平铺水印"""
        painter.save()
        painter.setClipRect(bounds)
        wm_color = QColor(color)
        wm_color.setAlpha(48)
        painter.setPen(wm_color)
        font = QFont("Microsoft YaHei UI", max(14, font_size), QFont.Bold)
        painter.setFont(font)

        cx, cy = bounds.center().x(), bounds.center().y()
        painter.translate(cx, cy)
        painter.rotate(-25.0)

        diag = math.hypot(bounds.width(), bounds.height())
        step_x = max(180, len(text) * font_size + 70)
        step_y = max(100, font_size * 4)

        y = -diag
        row = 0
        while y < diag:
            x = -diag + (step_x // 2 if row % 2 else 0)
            while x < diag:
                painter.drawText(QPointF(x, y), text)
                x += step_x
            y += step_y
            row += 1
        painter.restore()
