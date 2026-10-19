# -*- coding: utf-8 -*-
"""
PixPin 标注图元与渲染引擎
对应逆向出的标注工具集 (PixPinConfig.json -> Mark.EditItemOrder):
1. Geometry (矩形 / 椭圆) & HighLight (区域高亮框)
2. Pencil (画笔) & Marker (荧光记号笔)
3. Arrow (流线型箭头) / BrokenLine (折线) / Magnifier (局部放大镜标注)
4. Text (文字输入) & Watermark (全图防伪斜向水印)
5. Serial (自增序号圆标 1, 2, 3...)
6. Mosaic (像素马赛克画笔 / 高斯模糊涂抹)
7. Eraser (橡皮擦)
支持完整的 Undo / Redo 历史栈与图元拖拽微调。
"""

import copy
import math
from dataclasses import dataclass, field
from typing import List, Optional
from PyQt5.QtCore import QPointF, QRect, QRectF, Qt
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPolygonF,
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
        )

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
            for p in self.points:
                if math.hypot(pt.x() - p.x(), pt.y() - p.y()) <= max(margin, self.width * 0.7):
                    return True
            return False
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
            lines = (self.text or " ").splitlines() or [" "]
            max_len = max(len(line) for line in lines)
            w = max(40.0, max_len * self.font_size * 0.95)
            h = max(24.0, len(lines) * self.font_size * 1.45)
            rect = QRectF(self.start.x() - 4, self.start.y() - 4, w + 8, h + 8)
            return rect.contains(pt)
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
            lines = (self.text or " ").splitlines() or [" "]
            max_len = max(len(line) for line in lines)
            w = max(44.0, max_len * self.font_size * 0.92)
            h = max(24.0, len(lines) * self.font_size * 1.42)
            return QRectF(self.start.x() - 6, self.start.y() - 4, w + 12, h + 8)
        return QRectF()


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
                from pro_features import PixSmartEraseEngine
                mosaic_erase_qimg = PixSmartEraseEngine.build_smart_erase_cache(base_crop_qimg)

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
            AnnotationRenderer._draw_pixpin_arrow(painter, item.start, item.end, qcolor, item.width, item.text)

        elif item.tool == "magnifier":
            AnnotationRenderer._draw_magnifier_lens(painter, item, base_crop_qimg, qcolor)

        elif item.tool == "serial":
            AnnotationRenderer._draw_serial_badge(painter, item, qcolor)

        elif item.tool == "text":
            if not item.text:
                return
            painter.save()
            font = QFont("Microsoft YaHei UI", item.font_size, QFont.Bold)
            painter.setFont(font)
            # 先画柔和深色文字投影增强可读性
            shadow_color = QColor(0, 0, 0, 120)
            lines = item.text.splitlines()
            line_h = item.font_size * 1.38
            for idx, line in enumerate(lines):
                y_pos = item.start.y() + (idx + 1) * line_h - (line_h * 0.2)
                painter.setPen(shadow_color)
                painter.drawText(QPointF(item.start.x() + 1.2, y_pos + 1.2), line)
                painter.setPen(qcolor)
                painter.drawText(QPointF(item.start.x(), y_pos), line)
            painter.restore()

        elif item.tool == "watermark":
            AnnotationRenderer._draw_watermark(
                painter,
                QRectF(0, 0, base_crop_qimg.width(), base_crop_qimg.height()),
                item.text or "PixPin 保密水印",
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
    def _draw_pixpin_arrow(
        painter: QPainter,
        start: QPointF,
        end: QPointF,
        color: QColor,
        width: int,
        comment_text: str = "",
    ) -> None:
        """绘制 PixPin 标志性的流线锥形箭头（尾部纤细，向箭头前端平滑加粗）+ Pro 双击箭头标注文字胶囊"""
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
        """绘制 PixPin 序号标记 (带投影圆章 + 居中粗体数字 + 可选指示小箭头)"""
        r = max(13.0, 9.0 + item.width * 1.2)
        center = item.start
        painter.save()

        # 如果拖拽了距离，先画从圆章指向 end 的引线箭头
        dist = math.hypot(item.end.x() - center.x(), item.end.y() - center.y())
        if dist > r + 8.0:
            AnnotationRenderer._draw_pixpin_arrow(painter, center, item.end, color, max(3, item.width))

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
