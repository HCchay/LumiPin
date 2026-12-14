# -*- coding: utf-8 -*-
"""
参考画布矢量标注、毛玻璃模糊压暗底衬、图片锚点跟随与悬浮工具栏。
"""

import math
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import uuid

import numpy as np
from PIL import Image, ImageFilter
from PyQt5.QtCore import QByteArray, QDataStream, QEvent, QIODevice, QPoint, QPointF, QRect, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QInputMethodEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPolygonF,
    QTextLayout,
    QTextOption,
    QTransform,
    QWheelEvent,
)
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFrame,
    QGraphicsItem,
    QGraphicsObject,
    QHBoxLayout,
    QPlainTextEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from actions_bar import (
    ActionsGapLine,
    ColorSwatchButton,
    MacVectorMenu,
    MoveGripHandle,
    PalettePillButton,
    PaletteWidthBadge,
    SizeDotButton,
    ToolButton,
)
from annotation_canvas import (_dist_point_to_segment, apply_shift_constraint,
                               build_callout_bubble_path, default_callout_tip)
from reference_document import MAX_ANNOTATION_TEXT_LENGTH
from reference_menu import TOOL_KEYS, ReferenceMenu
from ui_theme import (
    ACCENT,
    HUD_ACCENT,
    S,
    SF,
    Theme,
    animate_window_entrance,
    get_adaptive_tooltip_qss,
    is_dark_mode,
    paint_hud_card,
)

ANNOTATION_TEXT_LIMIT_MESSAGE = f"单条文字标注最多 {MAX_ANNOTATION_TEXT_LENGTH} 字，请拆成多条。"

ANNOTATION_TOOLS = (
    "rect",
    "ellipse",
    "highlight",
    "arrow",
    "line",
    "pencil",
    "marker",
    "text",
    "serial",
)
BACKDROP_MODES = ("none", "blur_dark", "solid", "callout")
DUAL_ANCHOR_TOOLS = ("arrow", "line")

# 模糊压暗底板矩形置于图片与分组框之上、常规文字/箭头/框选之下，后补底板也不会盖住已有文字
BACKDROP_RECT_Z_BASE = 15000.0
ANNOTATION_Z_BASE = 20000.0


def annotation_z(tool, backdrop, z, layer_z=None):
    if layer_z is not None:
        return layer_z
    base = BACKDROP_RECT_Z_BASE if tool == 'rect' and backdrop == 'blur_dark' else ANNOTATION_Z_BASE
    return base + z


# 固定高分辨率基准矢量字号（关闭栅格 Hinting），配合 QPainter 浮点缩放消除任意视图倍率下的整数阶跃与字距抖动
_TEXT_REF_PX = 64.0
TEXT_SIZE_PRESETS = {2: 12, 4: 16, 8: 24}


def make_scene_font(pixel_size: float, bold: bool = True, family: str = "Microsoft YaHei UI") -> QFont:
    """按给定整数像素高度创建抗锯齿字体（用于内联编辑框等屏幕像素级控件）。"""
    font = QFont(family)
    font.setPixelSize(max(8, int(round(pixel_size))))
    font.setBold(bold)
    font.setStyleStrategy(QFont.PreferAntialias | QFont.PreferQuality)
    return font


def _make_ref_font(bold: bool = True, family: str = "Microsoft YaHei UI") -> QFont:
    """创建无栅格对齐 Hinting 的高分基准矢量字体，供场景浮点字号无损等比缩放。"""
    font = QFont(family)
    font.setPixelSize(int(_TEXT_REF_PX))
    font.setBold(bold)
    font.setHintingPreference(QFont.PreferNoHinting)
    font.setStyleStrategy(QFont.PreferAntialias | QFont.PreferQuality)
    return font


def _serial_radius(width: float, font_size: float) -> float:
    """按场景线宽与字号计算自增序号圆章半径（完全随比例缩放，无硬编码固定场景像素下限）。"""
    w = max(0.05, float(width))
    fs = float(font_size) if font_size and font_size > 0 else (11.0 + w * 1.4)
    return max(w * 1.8, fs * 0.80)


def callout_text_color(bg_color: QColor) -> QColor:
    """根据实心气泡底色的感知亮度自动返回纯白 (#ffffff) 或深灰黑 (#1c1c1e) 高对比文字色。"""
    lum = 0.299 * bg_color.red() + 0.587 * bg_color.green() + 0.114 * bg_color.blue()
    return QColor("#1c1c1e") if lum > 186.0 else QColor("#ffffff")


def effective_callout_tip(box: QRectF, start: QPointF, end: QPointF, font_size: float) -> QPointF:
    """若 end 尚未拉开或落在文本框近旁/内部且与 start 重合，则退回默认左下短尖角，否则使用实际 end。"""
    fs = max(0.2, float(font_size))
    if math.hypot(end.x() - start.x(), end.y() - start.y()) < max(0.05, fs * 0.16):
        return default_callout_tip(box, fs)
    return end


def measure_text_layout(
    text: str,
    font_size: float,
    start: QPointF,
    backdrop: str = "blur_dark",
) -> Tuple[List[str], float, QRectF, QRectF, float]:
    """
    测量多行标注文字的排版信息（基于无 Hinting 高分基准字体等比缩放，支持任意浮点场景字号）。
    返回: (lines, line_height, text_inner_rect, backdrop_box_rect, corner_radius)
    """
    raw = text if text else " "
    lines = raw.splitlines() or [" "]
    fs = max(0.2, float(font_size))
    scale = fs / _TEXT_REF_PX
    ref_font = _make_ref_font(bold=True)
    fm = QFontMetricsF(ref_font)
    line_h = fm.height() * 1.04 * scale
    max_w_ref = max((fm.horizontalAdvance(line) if line else _TEXT_REF_PX * 0.5) for line in lines)
    max_w = max(max_w_ref, _TEXT_REF_PX * 0.6) * scale
    total_h = line_h * len(lines)
    inner = QRectF(start.x(), start.y(), max_w, total_h)
    if backdrop == "callout":
        pad_x = fs * 0.68
        pad_y = fs * 0.30
        box = inner.adjusted(-pad_x, -pad_y, pad_x, pad_y)
        radius = min(fs * 0.46, min(box.width(), box.height()) * 0.32)
    else:
        pad_x = fs * 0.44
        pad_y = fs * 0.16
        box = inner.adjusted(-pad_x, -pad_y, pad_x, pad_y)
        radius = min(fs * 0.42, min(box.width(), box.height()) * 0.28)
    return lines, line_h, inner, box, radius


def _add_odd_even_ring(rect: QRectF, radius: float, stroke_w: float) -> QPainterPath:
    """构建纯矢量内外奇偶环路，避免 drawRoundedRect 同时设画笔与画刷产生圆角毛刺。"""
    ring = QPainterPath()
    ring.setFillRule(Qt.OddEvenFill)
    ring.addRoundedRect(rect, radius, radius)
    inner = rect.adjusted(stroke_w, stroke_w, -stroke_w, -stroke_w)
    if inner.width() > 1e-3 and inner.height() > 1e-3:
        in_r = max(0.0, radius - stroke_w)
        ring.addRoundedRect(inner, in_r, in_r)
    return ring


def blur_premultiplied_qimage(src: QImage, blur_radius: float = 7.0, max_side: int = 220) -> QImage:
    """
    对预乘 Alpha 图像块做高斯模糊，半透明或透明边缘不产生黑边光晕；
    自动限制采样边长保证交互帧率与内存受控。
    """
    if src.isNull() or src.width() <= 1 or src.height() <= 1:
        return src
    work = src
    longest = max(work.width(), work.height())
    eff_radius = float(blur_radius)
    if longest > max_side > 8:
        ratio = max_side / float(longest)
        target_w = max(2, int(round(work.width() * ratio)))
        target_h = max(2, int(round(work.height() * ratio)))
        work = work.scaled(target_w, target_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        eff_radius = max(2.2, eff_radius * ratio)
    rgba_pre = work.convertToFormat(QImage.Format_RGBA8888_Premultiplied)
    w, h = rgba_pre.width(), rgba_pre.height()
    ptr = rgba_pre.bits()
    ptr.setsize(rgba_pre.byteCount())
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape((h, rgba_pre.bytesPerLine() // 4, 4))[:, :w, :].copy()
    blurred = Image.fromarray(arr, "RGBA").filter(ImageFilter.GaussianBlur(radius=max(1.5, eff_radius)))
    out_arr = np.asarray(blurred, dtype=np.uint8).copy()
    # 保证高斯滤波浮点舍入后仍满足预乘约束 R,G,B <= A
    alpha = out_arr[:, :, 3:4]
    np.minimum(out_arr[:, :, :3], alpha, out=out_arr[:, :, :3])
    out = QImage(out_arr.data, w, h, w * 4, QImage.Format_RGBA8888_Premultiplied)
    return out.copy()


def _paint_frosted_dark_box(
    painter: QPainter,
    box: QRectF,
    radius: float,
    blurred_patch: Optional[QImage],
    dark_alpha: int = 166,
    rim_color: Optional[QColor] = None,
    rim_width: float = 1.0,
) -> None:
    """在目标矩形内绘制「高斯模糊 + 半透压暗 + 纯矢量细边」圆角毛玻璃底板。"""
    if box.width() < 0.05 or box.height() < 0.05:
        return
    clip_path = QPainterPath()
    clip_path.addRoundedRect(box, radius, radius)
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    if blurred_patch is not None and not blurred_patch.isNull():
        painter.save()
        painter.setClipPath(clip_path)
        painter.drawImage(box, blurred_patch, QRectF(blurred_patch.rect()))
        painter.restore()
    painter.fillPath(clip_path, QColor(16, 18, 24, dark_alpha))
    edge_col = rim_color if rim_color is not None else QColor(255, 255, 255, 42)
    ring = _add_odd_even_ring(box, radius, max(0.04, rim_width))
    painter.fillPath(ring, edge_col)
    painter.restore()


def _draw_tapered_arrow(
    painter: QPainter,
    start: QPointF,
    end: QPointF,
    color: QColor,
    width: float,
    comment_text: str = "",
    label_font_size: float = 0.0,
) -> None:
    """绘制与截图标注一致的流线锥形箭头及中点说明文字胶囊（纯矢量等比路径渲染）。"""
    dx = end.x() - start.x()
    dy = end.y() - start.y()
    length = math.hypot(dx, dy)
    u = max(0.05, float(width))
    if length < max(0.15, u * 0.55):
        return

    angle = math.atan2(dy, dx)
    head_len = min(length * 0.48, u * 4.6)
    head_width = u * 3.35
    neck_width = u * 1.15
    tail_width = u * 0.28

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
    path = QPainterPath()
    path.addPolygon(poly)
    path.closeSubpath()
    painter.fillPath(path, color)

    label = comment_text.strip()
    if label:
        mid = QPointF((start.x() + end.x()) * 0.5, (start.y() + end.y()) * 0.5)
        lbl_fs = max(0.25, float(label_font_size) if label_font_size > 0 else u * 3.5)
        scale = lbl_fs / _TEXT_REF_PX
        ref_font = _make_ref_font(bold=True)
        fm = QFontMetricsF(ref_font)
        tw = fm.horizontalAdvance(label) * scale
        th = fm.height() * scale
        pill_w = tw + lbl_fs * 1.15
        pill_h = th + lbl_fs * 0.52
        pill_rc = QRectF(mid.x() - pill_w * 0.5, mid.y() - pill_h * 0.5, pill_w, pill_h)
        rad = pill_h * 0.5

        shadow_path = QPainterPath()
        shadow_path.addRoundedRect(pill_rc.translated(0.0, lbl_fs * 0.13), rad, rad)
        painter.fillPath(shadow_path, QColor(0, 0, 0, 88))

        pill_path = QPainterPath()
        pill_path.addRoundedRect(pill_rc, rad, rad)
        painter.fillPath(pill_path, color)
        painter.fillPath(_add_odd_even_ring(pill_rc, rad, max(0.06, lbl_fs * 0.11)), QColor("#ffffff"))

        fg = QColor("#1c1c1e") if color.lightness() > 185 else QColor("#ffffff")
        painter.save()
        painter.translate(mid.x(), mid.y())
        painter.scale(scale, scale)
        painter.setFont(ref_font)
        painter.setPen(fg)
        local_rc = QRectF(-pill_w * 0.5 / scale, -pill_h * 0.5 / scale, pill_w / scale, pill_h / scale)
        painter.drawText(local_rc, Qt.AlignCenter, label)
        painter.restore()

    painter.restore()


def _draw_serial_badge(
    painter: QPainter,
    start: QPointF,
    end: QPointF,
    width: float,
    serial_num: int,
    color: QColor,
    font_size: float = 0.0,
) -> None:
    """绘制自增序号圆章与可选指示箭头（纯矢量浮点缩放，适配任意画布缩放倍率）。"""
    r = _serial_radius(width, font_size)
    painter.save()
    dist = math.hypot(end.x() - start.x(), end.y() - start.y())
    if dist > r * 1.55:
        _draw_tapered_arrow(painter, start, end, color, max(0.05, width))

    shadow = QPainterPath()
    shadow.addEllipse(QPointF(start.x() + r * 0.07, start.y() + r * 0.13), r, r)
    painter.fillPath(shadow, QColor(0, 0, 0, 80))

    outer_rc = QRectF(start.x() - r, start.y() - r, r * 2.0, r * 2.0)
    circle = QPainterPath()
    circle.addEllipse(outer_rc)
    painter.fillPath(circle, color)

    ring_w = max(0.06, r * 0.14)
    ring = QPainterPath()
    ring.setFillRule(Qt.OddEvenFill)
    ring.addEllipse(outer_rc)
    if r - ring_w > 1e-3:
        ring.addEllipse(outer_rc.adjusted(ring_w, ring_w, -ring_w, -ring_w))
    painter.fillPath(ring, QColor("#ffffff"))

    num_fs = max(0.25, r * 1.06)
    scale = num_fs / _TEXT_REF_PX
    ref_font = _make_ref_font(bold=True, family="Segoe UI")
    fg = QColor("#1c1c1e") if color.lightness() > 185 else QColor("#ffffff")
    painter.save()
    painter.translate(start.x(), start.y())
    painter.scale(scale, scale)
    painter.setFont(ref_font)
    painter.setPen(fg)
    half_ref = r / scale
    painter.drawText(QRectF(-half_ref, -half_ref, half_ref * 2.0, half_ref * 2.0), Qt.AlignCenter, str(serial_num))
    painter.restore()
    painter.restore()


def annotation_visual_bounds(state: dict) -> QRectF:
    """计算单个标注状态字典在场景坐标系下的完整视觉包围盒（用于视图适应与高清导出边界）。"""
    tool = state["tool"]
    width = max(0.05, float(state.get("width", 4.0)))
    font_size = float(state.get("font_size", 16.0))
    sx, sy = state["start"]
    ex, ey = state["end"]
    start, end = QPointF(sx, sy), QPointF(ex, ey)

    if tool == "text":
        text = state.get("text", "")
        if not text:
            return QRectF(start.x(), start.y(), 0.5, 0.5)
        fs = max(0.2, font_size)
        bd = state.get("backdrop", "blur_dark")
        _, _, inner, box, _ = measure_text_layout(text, fs, start, backdrop=bd)
        if bd == "callout":
            tip = effective_callout_tip(box, start, end, fs)
            pad = max(0.12, fs * 0.22)
            return box.united(QRectF(tip.x(), tip.y(), 0.01, 0.01)).adjusted(-pad, -pad, pad, pad)
        if bd in ("blur_dark", "solid"):
            pad = max(0.1, fs * 0.12)
            return box.adjusted(-pad, -pad, pad, pad)
        pad = max(0.1, fs * 0.18)
        return inner.adjusted(-pad, -pad, pad, pad)

    if tool in ("pencil", "marker"):
        pts = state.get("points") or [[sx, sy]]
        eff_w = width * 4.0 if tool == "marker" else width
        pad = eff_w * 0.65
        if isinstance(pts, QPolygonF):
            return pts.boundingRect().adjusted(-pad, -pad, pad, pad)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return QRectF(min(xs) - pad, min(ys) - pad, (max(xs) - min(xs)) + pad * 2.0, (max(ys) - min(ys)) + pad * 2.0)

    if tool == "serial":
        r = _serial_radius(width, font_size)
        outer = r * 1.22
        rc = QRectF(start.x() - outer, start.y() - outer, outer * 2.0, outer * 2.0)
        if math.hypot(end.x() - start.x(), end.y() - start.y()) > r * 1.55:
            head_pad = width * 3.4
            rc = rc.united(QRectF(start, end).normalized().adjusted(-head_pad, -head_pad, head_pad, head_pad))
        return rc

    if tool == "arrow":
        head_pad = width * 2.4
        rc = QRectF(start, end).normalized().adjusted(-head_pad, -head_pad, head_pad, head_pad)
        label = state.get("text", "").strip()
        if label:
            mid = QPointF((start.x() + end.x()) * 0.5, (start.y() + end.y()) * 0.5)
            lbl_fs = max(0.25, font_size if font_size > 0 else width * 3.5)
            scale = lbl_fs / _TEXT_REF_PX
            fm = QFontMetricsF(_make_ref_font(bold=True))
            pw = fm.horizontalAdvance(label) * scale + lbl_fs * 1.35
            ph = fm.height() * scale + lbl_fs * 0.72
            rc = rc.united(QRectF(mid.x() - pw * 0.5, mid.y() - ph * 0.5, pw, ph))
        return rc

    pad = max(0.1, width * 0.75)
    return QRectF(start, end).normalized().adjusted(-pad, -pad, pad, pad)


def _extend_stroke(path, points, first=1):
    """连接相邻采样点的中点。末尾直线仅在绘制时补齐，下一帧仍可继续追加曲线。"""
    for idx in range(first, len(points) - 1):
        point = points[idx]
        path.quadTo(point, (point + points[idx + 1]) * .5)


def render_annotation_state(
    painter: QPainter,
    state: dict,
    backdrop_sampler: Optional[Callable[[QRectF], Optional[QImage]]] = None,
) -> None:
    """
    在场景坐标系下渲染单个标注字典；画布实时绘制与 PNG 高清导出共用同一套纯矢量逻辑。
    backdrop_sampler(box_in_scene) -> 已模糊的底层采样 QImage（无图片重叠时可返回 None）。
    """
    tool = state["tool"]
    qcolor = QColor(state.get("color", "#ff453a"))
    width = max(0.05, float(state.get("width", 4.0)))
    font_size = float(state.get("font_size", 16.0))
    fill = bool(state.get("fill", False))
    backdrop = state.get("backdrop", "none")
    start = QPointF(*state["start"])
    end = QPointF(*state["end"])

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

    if tool == "rect":
        rect = QRectF(start, end).normalized()
        if rect.width() < 0.05 and rect.height() < 0.05:
            painter.restore()
            return
        if backdrop == "blur_dark":
            radius = min(width * 2.5, min(rect.width(), rect.height()) * 0.16)
            blurred = backdrop_sampler(rect) if backdrop_sampler is not None else None
            rim = QColor(qcolor)
            rim.setAlpha(188)
            _paint_frosted_dark_box(
                painter,
                rect,
                radius,
                blurred,
                dark_alpha=162,
                rim_color=rim,
                rim_width=max(0.05, width * 0.55),
            )
        else:
            radius = min(width * 0.9, min(rect.width(), rect.height()) * 0.15)
            if fill:
                fill_c = QColor(qcolor)
                fill_c.setAlpha(58)
                fill_path = QPainterPath()
                fill_path.addRoundedRect(rect, radius, radius)
                painter.fillPath(fill_path, fill_c)
            ring = _add_odd_even_ring(rect, radius, width)
            painter.fillPath(ring, qcolor)

    elif tool == "ellipse":
        rect = QRectF(start, end).normalized()
        if fill:
            fill_c = QColor(qcolor)
            fill_c.setAlpha(58)
            fill_path = QPainterPath()
            fill_path.addEllipse(rect)
            painter.fillPath(fill_path, fill_c)
        painter.setPen(QPen(qcolor, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(rect)

    elif tool == "highlight":
        rect = QRectF(start, end).normalized()
        radius = min(width * 1.0, min(rect.width(), rect.height()) * 0.2)
        hl_c = QColor(qcolor)
        hl_c.setAlpha(92)
        fill_path = QPainterPath()
        fill_path.addRoundedRect(rect, radius, radius)
        painter.fillPath(fill_path, hl_c)
        bd_c = QColor(qcolor)
        bd_c.setAlpha(180)
        painter.fillPath(_add_odd_even_ring(rect, radius, max(0.05, width * 0.38)), bd_c)

    elif tool in ("pencil", "marker"):
        raw_pts = state.get("points") or []
        pts = raw_pts if isinstance(raw_pts, QPolygonF) else [QPointF(*p) for p in raw_pts]
        if not pts:
            painter.restore()
            return
        draw_c = QColor(qcolor)
        pen_w = width
        if tool == "marker":
            draw_c.setAlpha(110)
            pen_w = width * 4.0
            pen = QPen(draw_c, pen_w, Qt.SolidLine, Qt.SquareCap, Qt.RoundJoin)
        else:
            pen = QPen(draw_c, pen_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        if len(pts) == 1:
            r = pen_w * 0.5
            dot = QPainterPath()
            dot.addEllipse(pts[0], r, r)
            painter.fillPath(dot, draw_c)
        else:
            prefix = state.get('_stroke_prefix')
            if prefix is None:
                path = QPainterPath(pts[0])
                _extend_stroke(path, pts)
            else:
                path = QPainterPath(prefix)
            path.lineTo(pts[-1])
            painter.drawPath(path)

    elif tool == "line":
        painter.setPen(QPen(qcolor, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawLine(start, end)

    elif tool == "arrow":
        _draw_tapered_arrow(
            painter,
            start,
            end,
            qcolor,
            width,
            state.get("text", ""),
            label_font_size=font_size,
        )

    elif tool == "serial":
        _draw_serial_badge(
            painter,
            start,
            end,
            width,
            int(state.get("serial_num", 1)),
            qcolor,
            font_size=font_size,
        )

    elif tool == "text":
        text = state.get("text", "")
        if not text:
            painter.restore()
            return
        fs = max(0.2, font_size)
        lines, line_h, _, box, radius = measure_text_layout(text, fs, start, backdrop=backdrop)
        rim_w = max(0.05, fs * 0.065)
        if backdrop == "callout":
            tip = effective_callout_tip(box, start, end, fs)
            bubble_path = build_callout_bubble_path(box, radius, tip, fs)
            painter.fillPath(bubble_path.translated(fs * 0.03, fs * 0.13), QColor(0, 0, 0, 74))
            painter.fillPath(bubble_path, qcolor)
            lum = 0.299 * qcolor.red() + 0.587 * qcolor.green() + 0.114 * qcolor.blue()
            if lum > 225.0:
                stroker = QPainterPathStroker()
                stroker.setWidth(max(0.06, fs * 0.07))
                stroker.setJoinStyle(Qt.RoundJoin)
                painter.fillPath(stroker.createStroke(bubble_path), QColor(0, 0, 0, 42))
            fg_color = callout_text_color(qcolor)
            shadow_c = QColor(0, 0, 0, 40) if fg_color.lightness() > 200 else QColor(0, 0, 0, 0)
            shadow_off_ref = _TEXT_REF_PX * 0.045
        else:
            if backdrop == "blur_dark":
                blurred = backdrop_sampler(box) if backdrop_sampler is not None else None
                _paint_frosted_dark_box(painter, box, radius, blurred, dark_alpha=168, rim_width=rim_w)
            elif backdrop == "solid":
                solid_path = QPainterPath()
                solid_path.addRoundedRect(box, radius, radius)
                painter.fillPath(solid_path, QColor(20, 22, 28, 222))
                painter.fillPath(_add_odd_even_ring(box, radius, rim_w), QColor(255, 255, 255, 42))
            fg_color = qcolor
            # 深色背景底上若选了深黑文字，加柔和浅色衬边保证不融入底色
            if backdrop in ("blur_dark", "solid") and qcolor.lightness() < 68:
                shadow_c = QColor(255, 255, 255, 175)
                shadow_off_ref = _TEXT_REF_PX * 0.06
            else:
                shadow_c = QColor(0, 0, 0, 128)
                shadow_off_ref = _TEXT_REF_PX * 0.068

        scale = fs / _TEXT_REF_PX
        ref_font = _make_ref_font(bold=True)
        fm = QFontMetricsF(ref_font)
        line_h_ref = line_h / scale
        painter.save()
        painter.translate(start.x(), start.y())
        painter.scale(scale, scale)
        painter.setFont(ref_font)
        for idx, line in enumerate(lines):
            y_base = idx * line_h_ref + fm.ascent() + (line_h_ref - fm.height()) * 0.5
            if shadow_c.alpha() > 0:
                painter.setPen(shadow_c)
                painter.drawText(QPointF(shadow_off_ref, y_base + shadow_off_ref), line)
            painter.setPen(fg_color)
            painter.drawText(QPointF(0.0, y_base), line)
        painter.restore()

    painter.restore()


@dataclass(frozen=True)
class _StrokeSnapshot:
    """编辑时共享 Qt 的写时复制数据，曲线缓存不参与判断笔迹是否改变。"""

    points: QPolygonF
    prefix: Optional[QPainterPath] = field(compare=False)
    count: int = field(compare=False)

    def transformed(self, origin: QPointF, target: QPointF, scale: float):
        if scale == 1.0 and origin == target:
            return self
        transform = QTransform.fromTranslate(target.x(), target.y())
        transform.scale(scale, scale).translate(-origin.x(), -origin.y())
        prefix = transform.map(self.prefix) if self.prefix is not None else None
        return _StrokeSnapshot(transform.map(self.points), prefix, self.count)


def _rounded_stroke(points: QPolygonF, *, as_list: bool):
    """统一工程与输出精度。长笔迹用 Qt 值流批量读写，避免逐点跨越 Python 和 Qt。"""
    if len(points) >= 256:
        # Qt 5 的 QPolygonF 流为 4 字节点数和成对的双精度坐标，只解析本函数生成的数据。
        data = QByteArray()
        stream = QDataStream(data, QIODevice.WriteOnly)
        stream.setVersion(QDataStream.Qt_5_0)
        stream << points
        if stream.status() == QDataStream.Ok and len(data) == 4 + len(points) * 16:
            xy = np.frombuffer(data, dtype='>f8', offset=4)
            scaled = xy * 10000
            nearest = np.rint(scaled)
            rounded = nearest / 10000
            # 放大后恰好落在 .5 的值存在二次舍入风险，沿用工程原先的 Python round。
            for i in np.flatnonzero(np.abs(scaled - nearest) == .5):
                rounded[i] = round(float(xy[i]), 4)
            if as_list:
                return rounded.reshape(-1, 2).tolist()
            if np.array_equal(xy, rounded):
                return points
            packed = data[:4] + rounded.astype('>f8').tobytes()
            reader = QDataStream(packed, QIODevice.ReadOnly)
            reader.setVersion(QDataStream.Qt_5_0)
            result = QPolygonF()
            reader >> result
            if reader.status() == QDataStream.Ok and len(result) == len(points):
                return result
    if as_list:
        return [[round(p.x(), 4), round(p.y(), 4)] for p in points]
    result = QPolygonF([QPointF(round(p.x(), 4), round(p.y(), 4)) for p in points])
    return points if result == points else result


def serialize_annotation(state: dict) -> dict:
    """写入工程文件时才展开笔迹坐标。"""
    stroke = state.get('points')
    if isinstance(stroke, _StrokeSnapshot):
        return dict(state, points=_rounded_stroke(stroke.points, as_list=True))
    return state


def prepare_render_annotation(state: dict) -> dict:
    """后台处理笔迹快照，与保存再打开工程后的坐标精度一致。"""
    stroke = state.get('points')
    if not isinstance(stroke, _StrokeSnapshot):
        return state
    points = _rounded_stroke(stroke.points, as_list=False)
    result = dict(state, points=points)
    # 松开鼠标时最后一笔可能尚未重绘。坐标变化或缓存不完整时按完整笔迹重建。
    if stroke.prefix is not None and stroke.count == len(points) and points is stroke.points:
        result['_stroke_prefix'] = stroke.prefix
    return result


class ReferenceAnnotationItem(QGraphicsObject):
    """参考画布上的单个矢量标注图元。"""

    HANDLE_NONE = 0
    HANDLE_START = 1
    HANDLE_END = 2
    HANDLE_TL = 3
    HANDLE_TR = 4
    HANDLE_BL = 5
    HANDLE_BR = 6

    def __init__(self, state: dict, backdrop_provider: Optional[Callable[[QRectF], Tuple[tuple, Optional[QImage]]]] = None):
        super().__init__()
        self._backdrop_provider = backdrop_provider
        self._blur_cache_key: Optional[tuple] = None
        self._blur_cache_img: Optional[QImage] = None
        self._active_handle: int = self.HANDLE_NONE
        self.uid: str = state.get("id") or uuid.uuid4().hex
        self.tool: str = state["tool"]
        self.color: str = state.get("color", "#ff453a")
        self.width: float = float(state.get("width", 4.0))
        self.fill: bool = bool(state.get("fill", False))
        default_bd = "blur_dark" if self.tool == "text" else "none"
        self.backdrop: str = state.get("backdrop", default_bd)
        self.start: QPointF = QPointF(*state.get("start", (0.0, 0.0)))
        self.end: QPointF = QPointF(*state.get("end", (self.start.x(), self.start.y())))
        points = state.get("points", [])
        self.points = points if isinstance(points, _StrokeSnapshot) else [QPointF(*p) for p in points]
        self.text: str = state.get("text", "")
        self.font_size: float = float(state.get("font_size", 16.0))
        self.serial_num: int = int(state.get("serial_num", 1))
        self.z_order: float = float(state.get("z", 0.0))
        self.layer_z = state.get("layer_z")
        self.anchor_id: str = state.get("anchor_id", "")
        self.end_anchor_id: str = state.get("end_anchor_id", "")

        self.setFlags(QGraphicsItem.ItemIsMovable | QGraphicsItem.ItemIsSelectable)
        self.sync_z_value()

    @property
    def points(self) -> QPolygonF:
        return self._points

    @points.setter
    def points(self, points):
        # 工程仍保存普通坐标数组。画布中用 Qt 的共享数据，平移和撤销无需逐点创建 Python 对象。
        if isinstance(points, _StrokeSnapshot):
            self._points = QPolygonF(points.points)
            self._stroke_prefix = QPainterPath(points.prefix) if points.prefix is not None else None
            self._stroke_count = points.count
            return
        self._points = QPolygonF(points)
        self._stroke_prefix = None
        self._stroke_count = 0

    def stroke_snapshot(self) -> _StrokeSnapshot:
        prefix = QPainterPath(self._stroke_prefix) if self._stroke_prefix is not None else None
        return _StrokeSnapshot(QPolygonF(self.points), prefix, self._stroke_count)

    def sync_z_value(self) -> None:
        self.setZValue(annotation_z(self.tool, self.backdrop, self.z_order, self.layer_z))

    def has_dual_anchors(self) -> bool:
        if self.tool in DUAL_ANCHOR_TOOLS:
            return True
        if self.tool == "text" and self.backdrop == "callout":
            return True
        if self.tool == "serial":
            r = _serial_radius(self.width, self.font_size)
            return math.hypot(self.end.x() - self.start.x(), self.end.y() - self.start.y()) > r * 1.55
        return False

    def callout_box_and_tip(self) -> Tuple[QRectF, float, QPointF]:
        """返回气泡文本图元在局部坐标系下的 (圆角框矩形, 圆角半径, 引线尖角顶点)。"""
        fs = max(0.2, self.font_size)
        _, _, _, box, radius = measure_text_layout(self.text, fs, self.start, backdrop="callout")
        tip = effective_callout_tip(box, self.start, self.end, fs)
        return box, radius, tip

    def invalidate_backdrop_cache(self) -> None:
        self._blur_cache_key = None
        self._blur_cache_img = None

    def bake_pos(self) -> None:
        """将 Qt 交互拖动产生的临时 pos() 折叠进几何坐标并归零 pos()，保持序列化坐标纯粹。"""
        offset = self.pos()
        if offset.x() == 0.0 and offset.y() == 0.0:
            return
        self.prepareGeometryChange()
        self.start = self.start + offset
        self.end = self.end + offset
        if self.points:
            self.points.translate(offset)
            if self._stroke_prefix is not None:
                self._stroke_prefix.translate(offset)
        self.setPos(0.0, 0.0)
        self.invalidate_backdrop_cache()

    def state(self) -> dict:
        return serialize_annotation(self.edit_state())

    def edit_state(self) -> dict:
        offset = self.pos()
        points = self.stroke_snapshot() if self.points else []
        if points and not offset.isNull():
            points = points.transformed(QPointF(), offset, 1.0)
        sx, sy = self.start.x() + offset.x(), self.start.y() + offset.y()
        ex, ey = self.end.x() + offset.x(), self.end.y() + offset.y()
        data = {
            "id": self.uid,
            "tool": self.tool,
            "color": self.color,
            "width": round(float(self.width), 4),
            "fill": bool(self.fill),
            "backdrop": self.backdrop,
            "start": [round(sx, 4), round(sy, 4)],
            "end": [round(ex, 4), round(ey, 4)],
            "points": points,
            "text": self.text,
            "font_size": round(float(self.font_size), 4),
            "serial_num": int(self.serial_num),
            "z": round(float(self.z_order), 4),
        }
        if self.layer_z is not None:
            data["layer_z"] = self.layer_z
        if self.anchor_id:
            data["anchor_id"] = self.anchor_id
        if self.end_anchor_id:
            data["end_anchor_id"] = self.end_anchor_id
        return data

    def _local_state(self) -> dict:
        return {
            "tool": self.tool,
            "color": self.color,
            "width": self.width,
            "fill": self.fill,
            "backdrop": self.backdrop,
            "start": [self.start.x(), self.start.y()],
            "end": [self.end.x(), self.end.y()],
            "points": self.points,
            "text": self.text,
            "font_size": self.font_size,
            "serial_num": self.serial_num,
        }

    def visual_rect(self) -> QRectF:
        return annotation_visual_bounds(self._local_state())

    def boundingRect(self) -> QRectF:
        pad = max(4.0, self.width * 2.5)
        return self.visual_rect().adjusted(-pad, -pad, pad, pad)

    def shape(self) -> QPainterPath:
        """精确几何点击碰撞区域（自适应当前视图缩放保持舒适屏幕像素拾取宽度），避免抢走下方图片点击。"""
        views = self.scene().views() if self.scene() is not None else []
        view_zoom = max(0.05, views[0].transform().m11()) if views else 1.0
        px = 1.0 / view_zoom
        w = max(0.05, self.width)
        margin = max(6.5 * px, w * 1.8)
        path = QPainterPath()
        if self.tool in ("arrow", "line"):
            seg = QPainterPath(self.start)
            seg.lineTo(self.end)
            stroker = QPainterPathStroker()
            stroker.setWidth(max(13.0 * px, w * 3.0))
            stroker.setCapStyle(Qt.RoundCap)
            path = stroker.createStroke(seg)
            if self.tool == "arrow" and self.text.strip():
                mid = QPointF((self.start.x() + self.end.x()) * 0.5, (self.start.y() + self.end.y()) * 0.5)
                lbl_fs = max(0.25, self.font_size if self.font_size > 0 else w * 3.5)
                scale = lbl_fs / _TEXT_REF_PX
                fm = QFontMetricsF(_make_ref_font(bold=True))
                pw = fm.horizontalAdvance(self.text.strip()) * scale + lbl_fs * 1.25
                ph = fm.height() * scale + lbl_fs * 0.65
                pill = QPainterPath()
                pill.addRoundedRect(QRectF(mid.x() - pw * 0.5, mid.y() - ph * 0.5, pw, ph), ph * 0.5, ph * 0.5)
                path = path.united(pill)
            return path

        if self.tool in ("pencil", "marker") and self.points:
            if len(self.points) == 1:
                path.addEllipse(self.points[0], margin, margin)
                return path
            raw = QPainterPath()
            raw.addPolygon(self.points)
            stroker = QPainterPathStroker()
            eff_w = max(13.0 * px, w * 4.2) if self.tool == "marker" else max(12.0 * px, w + 8.0 * px)
            stroker.setWidth(eff_w)
            stroker.setCapStyle(Qt.RoundCap)
            stroker.setJoinStyle(Qt.RoundJoin)
            return stroker.createStroke(raw)

        if self.tool == "rect" and not self.fill and self.backdrop == "none":
            rect = QRectF(self.start, self.end).normalized()
            if rect.width() > margin * 2.5 and rect.height() > margin * 2.5:
                outer = QPainterPath()
                outer.setFillRule(Qt.OddEvenFill)
                outer.addRect(rect.adjusted(-margin, -margin, margin, margin))
                outer.addRect(rect.adjusted(margin, margin, -margin, -margin))
                if self.isSelected():
                    for pt in self._handle_points().values():
                        h_path = QPainterPath()
                        h_path.addEllipse(pt, margin * 1.2, margin * 1.2)
                        outer = outer.united(h_path)
                return outer

        if self.tool == "ellipse" and not self.fill:
            rect = QRectF(self.start, self.end).normalized()
            if rect.width() > margin * 2.5 and rect.height() > margin * 2.5:
                outer = QPainterPath()
                outer.setFillRule(Qt.OddEvenFill)
                outer.addEllipse(rect.adjusted(-margin, -margin, margin, margin))
                outer.addEllipse(rect.adjusted(margin, margin, -margin, -margin))
                if self.isSelected():
                    for pt in self._handle_points().values():
                        h_path = QPainterPath()
                        h_path.addEllipse(pt, margin * 1.2, margin * 1.2)
                        outer = outer.united(h_path)
                return outer

        if self.tool == "serial":
            r = _serial_radius(self.width, self.font_size) + 4.0 * px
            path.addEllipse(self.start, r, r)
            if self.has_dual_anchors():
                seg = QPainterPath(self.start)
                seg.lineTo(self.end)
                stroker = QPainterPathStroker()
                stroker.setWidth(max(12.0 * px, w * 2.8))
                stroker.setCapStyle(Qt.RoundCap)
                path = path.united(stroker.createStroke(seg))
            return path

        if self.tool == "text" and self.backdrop == "callout":
            box, radius, tip = self.callout_box_and_tip()
            fs = max(0.2, self.font_size)
            bubble = build_callout_bubble_path(box, radius, tip, fs)
            stroker = QPainterPathStroker()
            stroker.setWidth(max(10.0 * px, fs * 0.25))
            stroker.setCapStyle(Qt.RoundCap)
            stroker.setJoinStyle(Qt.RoundJoin)
            hit_path = bubble.united(stroker.createStroke(bubble))
            if self.isSelected():
                tip_h = QPainterPath()
                tip_h.addEllipse(tip, max(10.0 * px, fs * 0.35), max(10.0 * px, fs * 0.35))
                hit_path = hit_path.united(tip_h)
            return hit_path

        pad = max(3.0 * px, w * 0.8)
        path.addRect(self.visual_rect().adjusted(-pad, -pad, pad, pad))
        return path

    def hit_point(self, scene_pt: QPointF, view_zoom: float = 1.0) -> bool:
        local = self.mapFromScene(scene_pt)
        tol = max(self.width * 1.8, 8.0 / max(0.08, view_zoom))
        if not self.boundingRect().adjusted(-tol, -tol, tol, tol).contains(local):
            return False
        if self.tool in ("arrow", "line"):
            if _dist_point_to_segment(local, self.start, self.end) <= tol:
                return True
        return self.shape().contains(local)

    def _handle_points(self) -> Dict[int, QPointF]:
        if self.tool in ("arrow", "line"):
            return {self.HANDLE_START: self.start, self.HANDLE_END: self.end}
        if self.tool == "text" and self.backdrop == "callout":
            _, _, tip = self.callout_box_and_tip()
            return {self.HANDLE_END: tip}
        if self.tool == "serial" and self.has_dual_anchors():
            return {self.HANDLE_START: self.start, self.HANDLE_END: self.end}
        if self.tool in ("rect", "ellipse", "highlight"):
            rc = QRectF(self.start, self.end).normalized()
            return {
                self.HANDLE_TL: rc.topLeft(),
                self.HANDLE_TR: rc.topRight(),
                self.HANDLE_BL: rc.bottomLeft(),
                self.HANDLE_BR: rc.bottomRight(),
            }
        return {}

    def handle_at(self, local_pt: QPointF, view_zoom: float = 1.0) -> int:
        if not self.isSelected():
            return self.HANDLE_NONE
        tol = 10.0 / max(0.08, view_zoom)
        for hid, pt in self._handle_points().items():
            if math.hypot(local_pt.x() - pt.x(), local_pt.y() - pt.y()) <= tol:
                return hid
        return self.HANDLE_NONE

    def move_handle(self, handle_id: int, local_pt: QPointF, shift: bool = False,
                    *, initial_bounds: Optional[QRectF] = None) -> None:
        self.prepareGeometryChange()
        if handle_id == self.HANDLE_START:
            pt = apply_shift_constraint(self.tool, self.end, local_pt) if shift else local_pt
            self.start = pt
        elif handle_id == self.HANDLE_END:
            if self.tool == "text" and self.backdrop == "callout":
                box, _, _ = self.callout_box_and_tip()
                pt = apply_shift_constraint("arrow", box.center(), local_pt) if shift else local_pt
            else:
                pt = apply_shift_constraint(self.tool, self.start, local_pt) if shift else local_pt
            self.end = pt
        elif handle_id in (self.HANDLE_TL, self.HANDLE_TR, self.HANDLE_BL, self.HANDLE_BR):
            # 越过对角后左右或上下会交换，固定点仍取自按下时的边框。
            rc = initial_bounds if initial_bounds is not None else QRectF(self.start, self.end).normalized()
            anchor_map = {
                self.HANDLE_TL: rc.bottomRight(),
                self.HANDLE_TR: rc.bottomLeft(),
                self.HANDLE_BL: rc.topRight(),
                self.HANDLE_BR: rc.topLeft(),
            }
            anchor = anchor_map[handle_id]
            moving = apply_shift_constraint(self.tool, anchor, local_pt) if shift else local_pt
            self.start = anchor
            self.end = moving
        self.invalidate_backdrop_cache()
        self.update()

    def _sample_backdrop_scene(self, local_box: QRectF) -> Optional[QImage]:
        if self._backdrop_provider is None:
            return None
        scene_box = self.mapRectToScene(local_box)
        if self.layer_z is None:
            sig, raw_patch = self._backdrop_provider(scene_box, self._blur_cache_key)
        else:
            sig, raw_patch = self._backdrop_provider(scene_box, self._blur_cache_key, under=self.layer_z)
        if sig == self._blur_cache_key:
            return self._blur_cache_img
        if raw_patch is None:
            self._blur_cache_key = sig
            self._blur_cache_img = None
            return None
        blurred = blur_premultiplied_qimage(raw_patch, blur_radius=7.5, max_side=200)
        self._blur_cache_key = sig
        self._blur_cache_img = blurred
        return blurred

    def paint(self, painter: QPainter, option, widget=None) -> None:
        state = self._local_state()
        if self.tool in ('pencil', 'marker') and len(self.points) > 1:
            if self._stroke_prefix is None:
                self._stroke_prefix = QPainterPath(self.points[0])
            if self._stroke_count != len(self.points):
                _extend_stroke(self._stroke_prefix, self.points, max(1, self._stroke_count - 1))
                self._stroke_count = len(self.points)
            state['_stroke_prefix'] = self._stroke_prefix
        render_annotation_state(painter, state, backdrop_sampler=self._sample_backdrop_scene)
        if not self.isSelected():
            return

        zoom = max(0.05, painter.worldTransform().m11())
        inv = 1.0 / zoom
        accent = QColor("#0a84ff" if is_dark_mode() else "#0071e3")
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        handles = self._handle_points()
        if self.tool not in ("arrow", "line"):
            base_rc = self.callout_box_and_tip()[0] if (self.tool == "text" and self.backdrop == "callout") else self.visual_rect()
            brc = base_rc.adjusted(-3.0 * inv, -3.0 * inv, 3.0 * inv, 3.0 * inv)
            pen = QPen(accent, 1.3 * inv, Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(brc)
        r = 4.2 * inv
        for pt in handles.values():
            outer = QPainterPath()
            outer.addEllipse(pt, r, r)
            painter.fillPath(outer, QColor("#ffffff"))
            ring = QPainterPath()
            ring.setFillRule(Qt.OddEvenFill)
            ring.addEllipse(pt, r, r)
            ring.addEllipse(pt, max(0.5 * inv, r - 1.5 * inv), max(0.5 * inv, r - 1.5 * inv))
            painter.fillPath(ring, accent)
        painter.restore()


def top_image_uid_at(images: Iterable, scene_pt: QPointF) -> str:
    """查找包含 scene_pt 的最上层参考图 uid；空白处返回空字符串。"""
    candidates = []
    for img in images:
        if img.sceneBoundingRect().contains(scene_pt):
            candidates.append((img.zValue(), img.uid))
    return max(candidates)[1] if candidates else ""


def bind_annotation_anchors(ann: ReferenceAnnotationItem, images: Sequence) -> None:
    """按落点自动绑定参考图锚点：单点/框类绑定所属图片，箭头/引线两端独立绑定，页边气泡自动绑定所指参考图。"""
    ann.bake_pos()
    if ann.tool == "text" and ann.backdrop == "callout":
        box, _, tip = ann.callout_box_and_tip()
        ann.end = tip
        u_start = top_image_uid_at(images, ann.start) or top_image_uid_at(images, box.center())
        u_end = top_image_uid_at(images, tip)
        # 若尖角指在图内而文本框摆在图外留白处（或反之），统一跟随该图片移动与缩放
        ann.anchor_id = u_start or u_end
        ann.end_anchor_id = u_end or u_start
        return

    if ann.has_dual_anchors():
        ann.anchor_id = top_image_uid_at(images, ann.start)
        ann.end_anchor_id = top_image_uid_at(images, ann.end)
        return

    ann.end_anchor_id = ""
    if ann.tool in ("text", "serial"):
        uid = top_image_uid_at(images, ann.start)
        if not uid:
            uid = top_image_uid_at(images, ann.visual_rect().center())
        ann.anchor_id = uid
    elif ann.tool in ("rect", "ellipse", "highlight"):
        center = QRectF(ann.start, ann.end).center()
        ann.anchor_id = top_image_uid_at(images, center) or top_image_uid_at(images, ann.start)
    elif ann.tool in ("pencil", "marker") and ann.points:
        center = ann.visual_rect().center()
        ann.anchor_id = top_image_uid_at(images, center) or top_image_uid_at(images, ann.points[0])
    else:
        ann.anchor_id = ""


def sync_annotations_with_image_transforms(
    before_images: Dict[str, Tuple[float, float, float]],
    current_images: Dict[str, Tuple[float, float, float]],
    before_annotations: Dict[str, dict],
    annotations: Sequence[ReferenceAnnotationItem],
    *,
    previous_images: Optional[Dict[str, Tuple[float, float, float]]] = None,
) -> bool:
    """
    当参考图片发生平移、缩放或智能排列时，让附着在其上的标注同步跟随变换；
    即使图片与附着标注被同时框选，也严格按锚点变换一次，避免双重位移。
    """
    # 松手前可以拖回起点；上一帧已移动过的锚点也需要用起始快照重新计算。
    affected_uids = {
        uid
        for uid, cur in current_images.items()
        if uid in before_images and (
            cur != before_images[uid] or (previous_images is not None and cur != previous_images.get(uid, cur))
        )
    }
    if not affected_uids:
        return False

    def transform_pt(pt_xy: Sequence[float], uid: str) -> Tuple[QPointF, float]:
        ox, oy, os_ = before_images[uid]
        nx, ny, ns_ = current_images[uid]
        ratio = ns_ / max(os_, 1e-6)
        return QPointF(nx + (pt_xy[0] - ox) * ratio, ny + (pt_xy[1] - oy) * ratio), ratio

    updated = False
    for ann in annotations:
        st = before_annotations.get(ann.uid)
        if st is None:
            continue
        a1 = st.get("anchor_id", "")
        a2 = st.get("end_anchor_id", "")
        a1_affected = a1 in affected_uids
        a2_affected = a2 in affected_uids
        if not a1_affected and not a2_affected:
            continue

        ann.prepareGeometryChange()
        ann.setPos(0.0, 0.0)
        is_dual = (
            st["tool"] in DUAL_ANCHOR_TOOLS
            or (st["tool"] == "serial" and bool(a2))
            or (st["tool"] == "text" and st.get("backdrop") == "callout" and bool(a1 or a2))
        )
        style_scale = None
        if is_dual:
            ann.start, ratio = transform_pt(st["start"], a1) if a1_affected else (QPointF(*st["start"]), 1.0)
            ann.end = transform_pt(st["end"], a2)[0] if a2_affected else QPointF(*st["end"])
            if a1_affected and (a1 == a2 or st["tool"] == "text"):
                style_scale = ratio
        elif a1_affected:
            ann.start, style_scale = transform_pt(st["start"], a1)
            ann.end, _ = transform_pt(st["end"], a1)
            points = st.get("points")
            if isinstance(points, _StrokeSnapshot):
                origin = QPointF(*before_images[a1][:2])
                target = QPointF(*current_images[a1][:2])
                ann.points = points.transformed(origin, target, style_scale)
            elif points:
                ann.points = [transform_pt(p, a1)[0] for p in points]
        if style_scale is not None:
            if abs(style_scale - 1.0) > 1e-6:
                ann.width = max(0.05, min(1500.0, float(st["width"]) * style_scale))
                ann.font_size = max(0.4, min(4000.0, float(st["font_size"]) * style_scale))
            else:
                ann.width = st["width"]
                ann.font_size = st["font_size"]
        ann.invalidate_backdrop_cache()
        ann.update()
        updated = True
    return updated


class AnnotationTextEdit(QPlainTextEdit):
    """输入法预编辑不属于 toPlainText，等 Qt 处理完候选事件后再通知尺寸更新。"""
    compositionChanged = pyqtSignal()

    def inputMethodEvent(self, event):
        super().inputMethodEvent(event)
        self.compositionChanged.emit()

    def display_lines(self):
        lines = []
        block = self.document().begin()
        while block.isValid():
            text = block.text()
            layout = block.layout()
            preedit = layout.preeditAreaText()
            if preedit:
                # Qt 的位置使用 UTF-16 偏移，中文前有 emoji 时也不能插错位置。
                offset = max(0, layout.preeditAreaPosition()) * 2
                encoded = text.encode('utf-16-le')
                text = encoded[:offset].decode('utf-16-le') + preedit + encoded[offset:].decode('utf-16-le')
            lines.extend(text.split('\n'))
            block = block.next()
        return lines or ['']

    def is_composing(self):
        block = self.document().begin()
        while block.isValid():
            if block.layout().preeditAreaText():
                return True
            block = block.next()
        return False


class VectorTextEditorPopup(QWidget):
    """画布内联多行文字输入卡片（纯矢量圆角毛玻璃深色衬底，Enter 换行，Ctrl+Enter 或点外部提交）。"""

    committed = pyqtSignal(str)
    commitRejected = pyqtSignal(str)
    cancelled = pyqtSignal()
    visibilityChanged = pyqtSignal(bool)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._color = "#ff453a"
        self._backdrop_mode = "blur_dark"
        self._anchor = QPoint(S(4), S(4))
        self.commit_error = ""
        self.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(S(8), S(4), S(8), S(4))
        layout.setSpacing(0)

        self.editor = AnnotationTextEdit(self)
        # 单字也能收紧；不用多行编辑控件默认的最小尺寸撑大气泡。
        self.editor.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.editor.setFrameShape(QFrame.NoFrame)
        self.editor.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.editor.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.editor.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.editor.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.editor.document().setDocumentMargin(1.0)
        self.editor.installEventFilter(self)
        self.editor.textChanged.connect(self._auto_resize)
        self.editor.compositionChanged.connect(self._auto_resize)
        layout.addWidget(self.editor)

    def update_live_style(self, color_hex: str, pixel_font_size: float, backdrop_mode: str = "blur_dark") -> None:
        self._color = color_hex
        self._backdrop_mode = backdrop_mode
        disp_px = max(9, min(120, int(round(pixel_font_size))))
        qcol = QColor(color_hex)
        if backdrop_mode == "callout":
            fg_hex = callout_text_color(qcol).name()
            sel_bg = "rgba(0, 0, 0, 72)" if fg_hex == "#ffffff" else "#0a84ff"
        else:
            fg_hex = "#ffffff" if qcol.lightness() < 68 else color_hex
            sel_bg = "#0a84ff"
        self.editor.setStyleSheet(
            f"QPlainTextEdit {{ background: transparent; border: none; padding: 0; color: {fg_hex}; "
            f"font-family: 'Microsoft YaHei UI'; font-size: {disp_px}px; font-weight: bold; "
            f"selection-background-color: {sel_bg}; }}"
        )
        font = make_scene_font(disp_px, bold=True)
        self.editor.setFont(font)
        self._auto_resize()

    def open_at(
        self,
        viewport_pt: QPoint,
        initial_text: str,
        color_hex: str,
        pixel_font_size: float,
        backdrop_mode: str = "blur_dark",
    ) -> None:
        self._anchor = viewport_pt - QPoint(S(7), S(4))
        self.editor.blockSignals(True)
        self.editor.setPlainText(initial_text)
        self.editor.blockSignals(False)
        self.update_live_style(color_hex, pixel_font_size, backdrop_mode)
        cursor = self.editor.textCursor()
        cursor.movePosition(cursor.End)
        self.editor.setTextCursor(cursor)

        self.show()
        self.raise_()
        self.editor.setFocus()
        self.editor.horizontalScrollBar().setValue(0)

    def _auto_resize(self) -> None:
        lines = self.editor.display_lines()
        fm = QFontMetricsF(self.editor.font())
        max_w = max((fm.horizontalAdvance(line) for line in lines), default=0.0)
        parent_rc = self.parentWidget().rect() if self.parentWidget() else QRect(0, 0, 800, 600)
        margins = self.layout().contentsMargins()
        # 外层留白与文档边距分别计算；禁止继承通用输入框的 padding，避免开头被横向卷走。
        doc_margin = self.editor.document().documentMargin()
        extra_w = margins.left() + margins.right() + math.ceil(2 * doc_margin) + self.editor.cursorWidth() + S(4)
        max_width = max(1, parent_rc.width() - S(8))
        w = min(max_width, math.ceil(max(max_w, fm.horizontalAdvance(" "))) + extra_w)
        text_width = max(1, w - extra_w)
        text_height = 0.0
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        option.setTabStopDistance(self.editor.tabStopDistance())
        for paragraph in lines:
            layout = QTextLayout(paragraph or " ", self.editor.font())
            layout.setTextOption(option)
            layout.beginLayout()
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(text_width)
                text_height += line.height() + max(0.0, line.leading())
            layout.endLayout()
        wanted_h = math.ceil(text_height + 2 * doc_margin) + margins.top() + margins.bottom() + S(4)
        h = min(max(1, parent_rc.height() - S(8)), wanted_h)
        # 输入事件会先按旧宽度排版；未超出画布高度时禁止临时滚动条占宽，避免持续误换行。
        self.editor.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded if wanted_h > h else Qt.ScrollBarAlwaysOff)
        self.setFixedSize(w, h)
        self.layout().activate()
        self.move(max(S(4), min(self._anchor.x(), parent_rc.width() - w - S(4))),
                  max(S(4), min(self._anchor.y(), parent_rc.height() - h - S(4))))
        self.editor.horizontalScrollBar().setValue(0)
        self.update()

    def eventFilter(self, obj, event) -> bool:
        if obj is self.editor and event.type() == QEvent.KeyPress:
            key = event.key()
            mods = event.modifiers()
            if key == Qt.Key_Escape and event.isAutoRepeat():
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter) and (mods & Qt.ControlModifier):
                self.commit()
                return True
            if key == Qt.Key_Escape:
                if self.editor.is_composing():
                    # Esc 先取消本次拼音候选，保留整个文字编辑会话。
                    QGuiApplication.inputMethod().reset()
                    if self.editor.is_composing():
                        self.editor.inputMethodEvent(QInputMethodEvent())
                    return True
                self.cancel()
                return True
        return super().eventFilter(obj, event)

    def commit(self) -> bool:
        # 切走截图或暂时隐藏画布时，编辑器仍持有尚未提交的文字。
        self.commit_error = ""
        if self.isHidden():
            return True
        # 点击画布完成编辑时，先请输入法确认候选，不能直接读取尚未提交的文档。
        if self.editor.is_composing():
            QGuiApplication.inputMethod().commit()
        text = self.editor.toPlainText().strip("\r\n")
        if self.editor.is_composing():
            self.commit_error = "请先确认输入法候选词，再完成文字编辑。"
        elif len(text) > MAX_ANNOTATION_TEXT_LENGTH:
            self.commit_error = ANNOTATION_TEXT_LIMIT_MESSAGE
        if self.commit_error:
            self.editor.setFocus()
            self.commitRejected.emit(self.commit_error)
            return False
        self.hide()
        self.committed.emit(text)
        return True

    def cancel(self) -> None:
        if not self.isVisible():
            return
        if self.editor.is_composing():
            QGuiApplication.inputMethod().reset()
        self.hide()
        self.cancelled.emit()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.visibilityChanged.emit(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.visibilityChanged.emit(False)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rc = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        rad = SF(7.5)
        bg_path = QPainterPath()
        bg_path.addRoundedRect(rc, rad, rad)
        if self._backdrop_mode == "callout":
            qcol = QColor(self._color)
            p.fillPath(bg_path, qcol)
            rim_c = QColor(255, 255, 255, 115) if callout_text_color(qcol).lightness() > 200 else QColor(0, 0, 0, 68)
            p.fillPath(_add_odd_even_ring(rc, rad, 1.2), rim_c)
        else:
            p.fillPath(bg_path, QColor(18, 20, 26, 224))
            rim_c = QColor(self._color)
            if rim_c.lightness() < 65:
                rim_c = QColor(HUD_ACCENT if is_dark_mode() else ACCENT)
            rim_c.setAlpha(215)
            p.fillPath(_add_odd_even_ring(rc, rad, 1.4), rim_c)


class ReferencePaletteBar(QWidget):
    """参考画布专用二级属性与调色栏：支持粗细/字号独立调节、半透填充、模糊压暗底衬切换及 9 色取色。"""

    colorChanged = pyqtSignal(str)
    widthChanged = pyqtSignal(int)
    fontSizeChanged = pyqtSignal(int)
    fillToggled = pyqtSignal(bool)
    rectBackdropToggled = pyqtSignal(bool)
    textBackdropChanged = pyqtSignal(str)
    arrowModeChanged = pyqtSignal(str)

    def __init__(self, palette_colors: Optional[List[str]] = None, default_color: str = "#ff453a", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.shadow_pad = S(10)
        self.palette_colors = list(palette_colors or Theme.PALETTE_COLORS)
        self.current_color = default_color
        self.current_width = 4
        self.current_font_size = 16
        self.is_filled = False
        self.rect_blur_backdrop = False
        self.text_backdrop = "blur_dark"  # 默认模糊+压暗背景底
        self._last_flat_text_backdrop = "blur_dark"
        self.arrow_subtool = "arrow"
        self._active_tool = "rect"
        self._last_dark: Optional[bool] = None
        self._size_btns: Dict[int, SizeDotButton] = {}
        self._color_btns: Dict[str, ColorSwatchButton] = {}
        self._init_ui()

    def _init_ui(self) -> None:
        self.setStyleSheet(get_adaptive_tooltip_qss())
        pad = self.shadow_pad
        layout = QHBoxLayout(self)
        layout.setContentsMargins(pad + S(8), pad + S(5), pad + S(8), pad + S(5))
        layout.setSpacing(S(5))

        for w_val, dot_r, tip in [
            (2, 2.3, "细线条 (2px) / 小字号 (12px) | 在调色栏上滚轮可微调"),
            (4, 4.0, "标准线条 (4px) / 标准字号 (16px) | 在调色栏上滚轮可微调"),
            (8, 6.2, "粗线条 (8px) / 大字号 (24px) | 在调色栏上滚轮可微调"),
        ]:
            btn = SizeDotButton(w_val, dot_r, tip, self)
            btn.clicked.connect(lambda checked=False, val=w_val: self._on_width_clicked(val))
            layout.addWidget(btn)
            self._size_btns[w_val] = btn
        self._size_btns[4].setChecked(True)

        self.width_badge = PaletteWidthBadge("4px", self)
        self.width_badge.setToolTip("当前视觉粗细 / 字号（支持鼠标滚轮在 10px~72px 间微调字号，1px~24px 间微调线宽）")
        layout.addWidget(self.width_badge)

        self.primary_pill = PalettePillButton("模糊压暗底", icon_name="blur", parent=self)
        self.primary_pill.clicked.connect(self._on_primary_pill_clicked)
        layout.addWidget(self.primary_pill)

        self.secondary_pill = PalettePillButton("模糊压暗底", icon_name="blur", parent=self)
        self.secondary_pill.clicked.connect(self._on_secondary_pill_clicked)
        self.secondary_pill.hide()
        layout.addWidget(self.secondary_pill)

        self.gap_line = ActionsGapLine(self)
        layout.addWidget(self.gap_line)

        for hx in self.palette_colors:
            cbtn = ColorSwatchButton(hx, is_rainbow=False, parent=self)
            cbtn.setToolTip(f"选择颜色 {hx.upper()}")
            cbtn.clicked.connect(lambda checked=False, code=hx: self.set_color(code))
            layout.addWidget(cbtn)
            self._color_btns[hx.lower()] = cbtn

        self.more_color_btn = ColorSwatchButton(HUD_ACCENT, is_rainbow=True, parent=self)
        self.more_color_btn.setToolTip("自定义任意颜色…")
        self.more_color_btn.clicked.connect(self._pick_custom_color)
        layout.addWidget(self.more_color_btn)

        self._refresh_color_swatches()
        self.apply_theme()

    def apply_theme(self) -> None:
        self._last_dark = is_dark_mode()
        self.setStyleSheet(get_adaptive_tooltip_qss())
        for child in self.findChildren(QWidget):
            child.update()
        self.update()

    def fit_width(self, width):
        layout = self.layout()
        left, top, right, bottom = layout.getContentsMargins()
        gaps = max(0, sum(not layout.itemAt(index).isEmpty() for index in range(layout.count())) - 1)
        controls_width = layout.sizeHint().width() - left - right - gaps * layout.spacing()
        regular_padding = self.shadow_pad + S(8)
        tight = controls_width + 2 * regular_padding + gaps * S(5) > width
        padding = self.shadow_pad + S(2) if tight else regular_padding
        layout.setContentsMargins(padding, top, padding, bottom)
        layout.setSpacing(S(3 if tight else 5))
        self.adjustSize()

    def _sync_size_dots(self) -> None:
        if self._active_tool == "text":
            fs = int(round(self.current_font_size))
            for val, btn in self._size_btns.items():
                preset_fs = TEXT_SIZE_PRESETS.get(val, 16)
                btn.setChecked(fs == preset_fs)
                btn.setToolTip(f"字号预设 {preset_fs}px | 在调色栏上滚轮可微调 (10px~72px)")
                btn.update()
        else:
            w = int(round(self.current_width))
            for val, btn in self._size_btns.items():
                btn.setChecked(w == val)
                btn.setToolTip(f"线条粗细 {val}px | 在调色栏上滚轮可微调 (1px~24px)")
                btn.update()

    def configure_for_tool(self, tool_name: str, font_size: Optional[float] = None) -> None:
        self._active_tool = tool_name
        self.secondary_pill.hide()
        if tool_name == "text":
            if font_size is not None:
                self.current_font_size = max(10, min(72, int(round(font_size))))
            self.width_badge.setText(f"{int(round(self.current_font_size))}px")
            self._sync_text_backdrop_pill()
            self.primary_pill.show()
            self.secondary_pill.show()
        else:
            self.width_badge.setText(f"{int(round(self.current_width))}px")
            if tool_name == "rect":
                self.primary_pill.set_pill_content("半透填充", "highlight")
                self.primary_pill.setToolTip("切换空心边框 / 半透明实心填充（按住 Shift 画正方形）")
                self.primary_pill.setChecked(self.is_filled and not self.rect_blur_backdrop)
                self.primary_pill.show()

                self.secondary_pill.set_pill_content("模糊压暗底", "blur")
                self.secondary_pill.setToolTip("将矩形框切换为模糊压暗毛玻璃底板，铺在图片上方便写字和画箭头")
                self.secondary_pill.setChecked(self.rect_blur_backdrop)
                self.secondary_pill.show()
            elif tool_name == "ellipse":
                self.primary_pill.set_pill_content("半透填充", "highlight")
                self.primary_pill.setToolTip("切换空心边框 / 半透明实心填充（按住 Shift 画正圆）")
                self.primary_pill.setChecked(self.is_filled)
                self.primary_pill.show()
            elif tool_name in ("arrow", "line"):
                self.primary_pill.set_pill_content("直线模式", "line")
                self.primary_pill.setToolTip("在【流线锥形箭头】与【笔直连接线】之间切换（按住 Shift 锁定 45° 角）")
                self.primary_pill.setChecked(tool_name == "line")
                self.primary_pill.show()
            else:
                self.primary_pill.hide()

        self._sync_size_dots()
        self.adjustSize()
        self.update()

    def _sync_text_backdrop_pill(self) -> None:
        if self.text_backdrop in ("blur_dark", "solid", "none"):
            self._last_flat_text_backdrop = self.text_backdrop
        meta = {
            "blur_dark": ("模糊压暗底", "blur", True),
            "solid": ("纯色半透底", "highlight", True),
            "none": ("无背景底", "text", False),
        }
        flat_key = self._last_flat_text_backdrop if self._last_flat_text_backdrop in meta else "blur_dark"
        label, icon, flat_checked = meta[flat_key]
        is_callout = self.text_backdrop == "callout"
        self.primary_pill.set_pill_content(label, icon)
        self.primary_pill.setToolTip("点击切换常规文字底衬：【模糊压暗底（默认）】→【纯色半透底】→【无背景底】")
        self.primary_pill.setChecked((not is_callout) and flat_checked)

        self.secondary_pill.set_pill_content("气泡引线底", "callout")
        self.secondary_pill.setToolTip(
            "切换带引线尖角的实心配置气泡底（按住目标拖向空白处即可拉出指向引线，单击生成默认短尖角；选中已有文字也可一键互转）"
        )
        self.secondary_pill.setChecked(is_callout)

    def set_font_size(self, fs_px: int, emit_signal: bool = True) -> None:
        clamped = max(10, min(72, int(round(fs_px))))
        self.current_font_size = clamped
        if self._active_tool == "text":
            self.width_badge.setText(f"{clamped}px")
            self._sync_size_dots()
            self.adjustSize()
            self.update()
        if emit_signal:
            self.fontSizeChanged.emit(clamped)

    def _on_width_clicked(self, val: int) -> None:
        if self._active_tool == "text":
            preset_fs = TEXT_SIZE_PRESETS.get(val, max(10, min(72, val)))
            self.set_font_size(preset_fs, emit_signal=True)
            return
        self.current_width = max(1, min(24, int(round(val))))
        self._sync_size_dots()
        self.width_badge.setText(f"{self.current_width}px")
        self.adjustSize()
        self.update()
        self.widthChanged.emit(self.current_width)

    def wheelEvent(self, event: QWheelEvent) -> None:
        step = 1 if event.angleDelta().y() > 0 else -1
        if step != 0:
            if self._active_tool == "text":
                cur = int(round(self.current_font_size))
                if step > 0:
                    delta = 1 if cur < 24 else 2
                else:
                    delta = -1 if cur <= 24 else -2
                new_fs = max(10, min(72, cur + delta))
                if new_fs != cur:
                    self.set_font_size(new_fs, emit_signal=True)
            else:
                new_w = max(1, min(24, int(round(self.current_width)) + step))
                if new_w != self.current_width:
                    self._on_width_clicked(new_w)
        event.accept()

    def _on_primary_pill_clicked(self, checked: bool) -> None:
        if self._active_tool == "text":
            order = ["blur_dark", "solid", "none"]
            if self.text_backdrop == "callout":
                self.text_backdrop = self._last_flat_text_backdrop if self._last_flat_text_backdrop in order else "blur_dark"
            else:
                idx = (order.index(self.text_backdrop) + 1) % len(order) if self.text_backdrop in order else 0
                self.text_backdrop = order[idx]
                self._last_flat_text_backdrop = self.text_backdrop
            self._sync_text_backdrop_pill()
            self.adjustSize()
            self.textBackdropChanged.emit(self.text_backdrop)
        elif self._active_tool in ("rect", "ellipse"):
            self.is_filled = checked
            if checked and self._active_tool == "rect" and self.rect_blur_backdrop:
                self.rect_blur_backdrop = False
                self.secondary_pill.setChecked(False)
                self.rectBackdropToggled.emit(False)
            self.fillToggled.emit(checked)
        elif self._active_tool in ("arrow", "line"):
            self.arrow_subtool = "line" if checked else "arrow"
            self._active_tool = self.arrow_subtool
            self.arrowModeChanged.emit(self.arrow_subtool)

    def _on_secondary_pill_clicked(self, checked: bool) -> None:
        if self._active_tool == "text":
            if checked:
                if self.text_backdrop in ("blur_dark", "solid", "none"):
                    self._last_flat_text_backdrop = self.text_backdrop
                self.text_backdrop = "callout"
            else:
                self.text_backdrop = self._last_flat_text_backdrop or "blur_dark"
            self._sync_text_backdrop_pill()
            self.adjustSize()
            self.textBackdropChanged.emit(self.text_backdrop)
        elif self._active_tool == "rect":
            self.rect_blur_backdrop = checked
            if checked and self.is_filled:
                self.is_filled = False
                self.primary_pill.setChecked(False)
                self.fillToggled.emit(False)
            self.rectBackdropToggled.emit(checked)

    def set_color(self, hex_code: str, emit_signal: bool = True) -> None:
        self.current_color = hex_code
        self._refresh_color_swatches()
        if emit_signal:
            self.colorChanged.emit(hex_code)

    def _pick_custom_color(self) -> None:
        from PyQt5.QtWidgets import QColorDialog

        col = QColorDialog.getColor(QColor(self.current_color), self.window(), "选择标注颜色")
        if col.isValid():
            self.set_color(col.name())

    def show_style_menu(self, point):
        menu = MacVectorMenu(parent=self.window(), animate=False)
        text_tool = self._active_tool == 'text'
        dimension = '字号' if text_tool else '线宽'
        current = self.current_font_size if text_tool else self.current_width
        for size, button in self._size_btns.items():
            value = TEXT_SIZE_PRESETS[size] if text_tool else size
            action = menu.add_vector_action(f'{dimension} {value}px', checkable=True, checked=button.isChecked())
            action.triggered.connect(button.click)
        custom = menu.add_vector_action(f'自定义{dimension}（{current}px）…')
        custom.triggered.connect(self._pick_custom_size)

        for button in (self.primary_pill, self.secondary_pill):
            if not button.isHidden():
                action = menu.add_vector_action(button.text(), checkable=True, checked=button.isChecked())
                action.triggered.connect(button.click)
        colors = MacVectorMenu('颜色', menu, animate=False)
        for hex_code, button in self._color_btns.items():
            action = colors.add_vector_action(hex_code.upper(), icon_name='ellipse', icon_color=hex_code,
                                              checkable=True, checked=button.is_selected)
            action.triggered.connect(button.click)
        colors.add_vector_action('自定义颜色…', icon_name='palette').triggered.connect(self._pick_custom_color)
        menu.addMenu(colors).setProperty('vector_icon', 'palette')
        try:
            menu.exec_(point)
        finally:
            menu.deleteLater()

    def _pick_custom_size(self):
        from PyQt5.QtWidgets import QInputDialog

        if self._active_tool == 'text':
            value, ok = QInputDialog.getInt(self.window(), '自定义字号', '字号（px）', self.current_font_size, 10, 72)
            if ok:
                self.set_font_size(value)
        else:
            value, ok = QInputDialog.getInt(self.window(), '自定义线宽', '线宽（px）', self.current_width, 1, 24)
            if ok:
                self._on_width_clicked(value)

    def _refresh_color_swatches(self) -> None:
        low = self.current_color.lower()
        matched = False
        for hx, btn in self._color_btns.items():
            sel = hx == low
            if sel:
                matched = True
            btn.is_selected = sel
            btn.update()
        self.more_color_btn.is_selected = not matched
        self.more_color_btn.update()

    def paintEvent(self, event) -> None:
        if self._last_dark != is_dark_mode():
            self.apply_theme()
        p = QPainter(self)
        pad = float(self.shadow_pad)
        card_rc = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        paint_hud_card(p, card_rc, SF(11.0), shadow=True, alpha=244)


class ReferenceAnnotationBar(QWidget):
    """参考画布底部居中悬浮标注栏（默认激活「选择/移动」模式，与截图工具栏同款纯矢量视觉）。"""

    toolSelected = pyqtSignal(str)
    undoRequested = pyqtSignal()
    redoRequested = pyqtSignal()
    barDragged = pyqtSignal(QPoint)
    styleRequested = pyqtSignal(QPoint)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.shadow_pad = S(10)
        self.active_tool: str = "select"
        self.tool_buttons: Dict[str, ToolButton] = {}
        self._last_dark: Optional[bool] = None
        self._init_ui()

    def _init_ui(self) -> None:
        self.setStyleSheet(get_adaptive_tooltip_qss())
        pad = self.shadow_pad
        layout = QHBoxLayout(self)
        layout.setContentsMargins(pad + S(7), pad + S(5), pad + S(7), pad + S(5))
        layout.setSpacing(S(3))

        self.grip = MoveGripHandle(self)
        self.grip.dragged.connect(self.barDragged.emit)
        layout.addWidget(self.grip)

        def tool_button(name, title, detail=""):
            key = TOOL_KEYS[name]
            if name == "select":
                key += " / Esc"
            tip = f"{title} ({key})" + (f" | {detail}" if detail else "")
            button = ToolButton(name, tip, checkable=True, parent=self)
            button.setAccessibleName(title)
            return button

        select_btn = tool_button("select", "选择 / 移动模式", "拖动参考图或标记 · 空白处拉框多选")
        select_btn.setChecked(True)
        select_btn.clicked.connect(lambda checked=False: self.select_tool("select"))
        self.tool_buttons["select"] = select_btn
        layout.addWidget(select_btn)

        self.leading_gap = ActionsGapLine(self)
        layout.addWidget(self.leading_gap)

        drawing_tools = [
            ("rect", "矩形框", "按住 Shift 画正方形 | 可在调色栏切换半透填充或模糊压暗底板"),
            ("ellipse", "椭圆框", "按住 Shift 画正圆"),
            ("highlight", "荧光区域高亮框", ""),
            ("arrow", "流线箭头 / 直线", "按住 Shift 锁定 45° 角 | 双击箭头可加说明文字"),
            ("pencil", "自由画笔", ""),
            ("marker", "荧光记号笔", ""),
            ("text", "文字标注", "默认带模糊压暗底衬 | Enter 换行，Ctrl+Enter 完成，双击改字"),
            ("serial", "自增序号圆章", "点击盖章，拖拽可拉出指示箭头"),
            ("eraser", "橡皮擦", "点击或擦过标记即可删除"),
        ]
        for name, title, detail in drawing_tools:
            btn = tool_button(name, title, detail)
            btn.clicked.connect(lambda checked, t=name: self._on_tool_button_clicked(t, checked))
            self.tool_buttons[name] = btn
            layout.addWidget(btn)

        self.trailing_gap = ActionsGapLine(self)
        layout.addWidget(self.trailing_gap)

        self.undo_btn = ToolButton("undo", "撤销 (Ctrl+Z)", checkable=False, parent=self)
        self.undo_btn.clicked.connect(self.undoRequested.emit)
        layout.addWidget(self.undo_btn)

        self.redo_btn = ToolButton("redo", "重做 (Ctrl+Y)", checkable=False, parent=self)
        self.redo_btn.clicked.connect(self.redoRequested.emit)
        layout.addWidget(self.redo_btn)

        # 菜单展开期间也可能有粘贴完成。共用动作，让名称与可用状态同步更新。
        self._history_actions = []
        for button in (self.undo_btn, self.redo_btn):
            action = QAction(self)
            action.setProperty('vector_icon', button.icon_name)
            action.triggered.connect(button.click)
            self._history_actions.append(action)
        self.set_history_actions(None, None)

        self.more_button = ToolButton('more', '更多标注工具、撤销与重做', parent=self)
        self.more_button.setAccessibleName('更多标注工具')
        self.more_button.clicked.connect(self.show_tools_menu)
        layout.addWidget(self.more_button)
        self.more_button.hide()
        self.style_button = ToolButton('palette', '标注样式与颜色', parent=self)
        self.style_button.setAccessibleName('标注样式')
        self.style_button.clicked.connect(lambda: self.styleRequested.emit(
            self.style_button.mapToGlobal(self.style_button.rect().topLeft())))
        layout.addWidget(self.style_button)
        self.style_button.hide()
        self._full_width = layout.sizeHint().width()
        self._visible_controls = None

        self.apply_theme()
        self.adjustSize()

    def fit_width(self, width, compact_palette=False):
        style_width = self.style_button.width() + self.layout().spacing() if compact_palette else 0
        compact = width < self._full_width + style_width
        quick_tools = set(self.tool_buttons)
        if compact:
            quick_tools = {'select'}
            fixed = [self.grip, self.tool_buttons['select'], self.more_button]
            if compact_palette:
                fixed.append(self.style_button)
            layout = self.layout()
            margin = layout.contentsMargins()
            gap = layout.spacing()
            remaining = width - margin.left() - margin.right() - sum(button.width() for button in fixed)
            remaining -= (len(fixed) - 1) * gap
            active = 'arrow' if self.active_tool == 'line' else self.active_tool
            for name in dict.fromkeys((active, 'rect', 'arrow', 'text')):
                if name in quick_tools or name not in self.tool_buttons:
                    continue
                cost = self.tool_buttons[name].width() + gap
                if cost <= remaining:
                    quick_tools.add(name)
                    remaining -= cost
        state = (compact, compact_palette, quick_tools)
        if state == self._visible_controls:
            return
        self._visible_controls = state
        for name, button in self.tool_buttons.items():
            button.setVisible(name in quick_tools)
        for button in (self.leading_gap, self.trailing_gap, self.undo_btn, self.redo_btn):
            button.setVisible(not compact)
        self.more_button.setVisible(compact)
        self.style_button.setVisible(compact_palette)

    def show_tools_menu(self):
        menu = ReferenceMenu(parent=self.window(), animate=False)
        position = self.more_button.mapToGlobal(self.more_button.rect().topLeft())
        actions = {}
        for name, button in self.tool_buttons.items():
            title = f'{button.accessibleName()}\t{TOOL_KEYS[name]}'
            action = menu.add_vector_action(title, icon_name=name, checkable=True, checked=button.isChecked())
            action.triggered.connect(button.click)
            actions[name] = action
        menu.addSeparator()
        menu.addActions(self._history_actions)
        try:
            # 高缩放的小屏优先让撤销、重做直接可见，复用各工具的快捷键和勾选状态。
            screen = QApplication.screenAt(position) or self.screen()
            if screen and menu.sizeHint().height() > screen.availableGeometry().height():
                for title, names in (
                    ('形状与箭头', ('rect', 'ellipse', 'highlight', 'arrow')),
                    ('画笔与记号笔', ('pencil', 'marker')),
                    ('文字与序号', ('text', 'serial')),
                ):
                    group = ReferenceMenu(title, menu, animate=False)
                    heading = menu.insertMenu(actions[names[0]], group)
                    active = next((name for name in names if actions[name].isChecked()), names[0])
                    heading.setProperty('vector_icon', active)
                    for name in names:
                        group.addAction(actions[name])
                        menu.removeAction(actions[name])
            menu.exec_(position)
        finally:
            menu.deleteLater()

    def apply_theme(self) -> None:
        self._last_dark = is_dark_mode()
        self.setStyleSheet(get_adaptive_tooltip_qss())
        for child in self.findChildren(QWidget):
            child.update()
        self.update()

    def set_history_actions(self, undo: Optional[str], redo: Optional[str]) -> None:
        for action, button, label, default, key in (
            (self._history_actions[0], self.undo_btn, undo, '撤销', 'Ctrl+Z'),
            (self._history_actions[1], self.redo_btn, redo, '重做', 'Ctrl+Y'),
        ):
            title = label or default
            if button.accessibleName() != title:
                button.setAccessibleName(title)
                button.setToolTip(f'{title} ({key})')
                action.setText(f'{title}\t{key}')
            button.setEnabled(bool(label))
            action.setEnabled(bool(label))

    def _on_tool_button_clicked(self, tool_name: str, checked: bool) -> None:
        # 再次点击已激活的标注工具则退回「选择 / 移动」模式
        target = tool_name if checked else "select"
        self.select_tool(target)

    def select_tool(self, tool_name: str, emit_signal: bool = True) -> None:
        ui_key = "arrow" if tool_name == "line" else tool_name
        if ui_key not in self.tool_buttons:
            ui_key = "select"
        self.active_tool = tool_name
        for key, btn in self.tool_buttons.items():
            btn.setChecked(key == ui_key)
            btn.update()
        if emit_signal:
            self.toolSelected.emit(tool_name)
        self.update()

    def paintEvent(self, event) -> None:
        if self._last_dark != is_dark_mode():
            self.apply_theme()
        p = QPainter(self)
        pad = float(self.shadow_pad)
        card_rc = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        paint_hud_card(p, card_rc, SF(12.0), shadow=True, alpha=244)
