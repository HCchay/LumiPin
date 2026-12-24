# -*- coding: utf-8 -*-
"""
LumiPin 悬浮动作栏、二级调色板与矢量图标。
提供标注工具切换、参数调整和图标渲染。
"""

import logging
import math
from typing import Callable, Dict, List, Optional
from PyQt5.QtCore import QPoint, QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PyQt5.QtWidgets import (
    QApplication,
    QColorDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QMenu,
    QProxyStyle,
    QPushButton,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ui_theme import (
    draw_aligned_text,
    ACCENT,
    DARK_BORDER,
    DARK_HOVER,
    DARK_SURFACE,
    DARK_TEXT,
    FS,
    HUD_ACCENT,
    HUD_DANGER,
    HUD_ICON,
    ICON_COLOR,
    S,
    SF,
    TEXT_MAIN,
    Theme,
    VectorMicroAnimator,
    animate_window_entrance,
    get_adaptive_tooltip_qss,
    is_dark_mode,
    lerp_color,
    make_font,
    paint_hud_card,
)


def prewarm_ocr_worker() -> bool:
    """用户即将识字或翻译时调用：在后台提前拉起 OCR 工作进程并加载模型。

    实际工作由 ocr_worker.prewarm() 在后台线程完成（自带 10 秒去抖，已热、正忙或正在退出时直接跳过），
    这里不会阻塞界面；任何异常只记日志，不影响之后正常识字。
    """
    try:
        import ocr_worker
        return bool(ocr_worker.prewarm())
    except Exception:
        logging.getLogger(__name__).warning("OCR 预热未能安排", exc_info=True)
        return False


def paint_vector_icon(p: QPainter, icon_name: str, color_hex: str = ICON_COLOR, rect: Optional[QRectF] = None) -> None:
    """
    100% 纯矢量图标直接绘制函数：
    在目标 QPainter 的浮点矩形 rect 内直接基于 22×22 逻辑矢量坐标系绘制，
    彻底消除 QPixmap 离屏光栅化与 Qt.FastTransformation 缩放导致的锯齿与像素重采样失真。
    """
    if rect is None:
        rect = QRectF(0.0, 0.0, 22.0, 22.0)
    else:
        rect = QRectF(rect)

    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    p.translate(rect.x(), rect.y())
    scale_f = min(rect.width(), rect.height()) / 22.0
    p.scale(rect.width() / 22.0, rect.height() / 22.0)

    c = QColor(color_hex)
    # 根据实际渲染尺寸自适应微调线宽，防止小尺寸（如 14~16px）下密集笔画粘连发糊
    base_w = 1.8 if scale_f >= 0.82 else 1.95
    pen = QPen(c, base_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)

    if icon_name == "more":
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        for x in (5.0, 11.0, 17.0):
            p.drawEllipse(QPointF(x, 11.0), 1.45, 1.45)
    elif icon_name == "ask_ai":
        # 对话气泡和星芒，缩小到轮盘图标尺寸仍可辨认。
        p.drawRoundedRect(QRectF(4, 4, 16, 13), 3, 3)
        p.drawLine(QPointF(8, 17), QPointF(8, 21))
        p.drawLine(QPointF(8, 21), QPointF(12, 17))
        p.drawLine(QPointF(12, 7), QPointF(12, 14))
        p.drawLine(QPointF(8.5, 10.5), QPointF(15.5, 10.5))
    elif icon_name == "window_maximize":
        p.drawRoundedRect(QRectF(4, 4, 14, 14), 1.2, 1.2)
    elif icon_name == "window_restore":
        path = QPainterPath()
        path.moveTo(8, 7)
        path.lineTo(8, 3.5)
        path.lineTo(18.5, 3.5)
        path.lineTo(18.5, 14)
        path.lineTo(15, 14)
        p.drawPath(path)
        p.drawRoundedRect(QRectF(3.5, 7.5, 11, 11), 1.2, 1.2)
    elif icon_name == "layers":
        p.drawPolygon(QPolygonF([QPointF(2.5, 7), QPointF(11, 3), QPointF(19.5, 7), QPointF(11, 11)]))
        for y in (11, 15):
            p.drawPolyline(QPolygonF([QPointF(2.5, y), QPointF(11, y + 4), QPointF(19.5, y)]))
    elif icon_name == "ungroup":
        p.drawRoundedRect(QRectF(3, 3, 7, 7), 1.5, 1.5)
        p.drawRoundedRect(QRectF(12, 12, 7, 7), 1.5, 1.5)
        p.drawPolyline(QPolygonF([QPointF(14, 3), QPointF(19, 3), QPointF(19, 8)]))
        p.drawPolyline(QPolygonF([QPointF(3, 14), QPointF(3, 19), QPointF(8, 19)]))
    elif icon_name == "trash":
        p.drawLine(QPointF(3, 6), QPointF(19, 6))
        p.drawLine(QPointF(8.5, 3), QPointF(13.5, 3))
        p.drawPolyline(QPolygonF([QPointF(5, 6), QPointF(6, 19), QPointF(16, 19), QPointF(17, 6)]))
        for x in (9, 13):
            p.drawLine(QPointF(x, 10), QPointF(x, 15))
    elif icon_name == "rect":
        p.drawRoundedRect(QRectF(3.5, 4.5, 15.0, 13.0), 2.4, 2.4)
    elif icon_name == "ellipse":
        p.drawEllipse(QRectF(3.0, 4.5, 16.0, 13.0))
    elif icon_name == "highlight":
        # 荧光区域高亮特效：清晰圆角外框 + 内部高对比柔光色带 + 右上角星芒高光点
        hl = QColor(color_hex)
        hl.setAlpha(88)
        fill_path = QPainterPath()
        fill_path.addRoundedRect(QRectF(5.2, 7.2, 11.6, 7.6), 1.6, 1.6)
        p.fillPath(fill_path, hl)
        p.setPen(QPen(c, base_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(3.2, 4.8, 15.6, 12.4), 2.6, 2.6)
    elif icon_name == "pencil":
        path = QPainterPath()
        path.moveTo(4.0, 16.5)
        path.cubicTo(7.0, 7.5, 12.5, 16.5, 18.0, 5.0)
        p.drawPath(path)
    elif icon_name == "marker":
        # 荧光记号笔特效：几何斜切马克笔头 + 底部清晰荧光横线（消除旋转填充重叠发糊）
        body = QPainterPath()
        body.moveTo(13.8, 3.6)
        body.lineTo(17.8, 7.6)
        body.lineTo(10.2, 15.2)
        body.lineTo(5.6, 15.2)
        body.lineTo(5.6, 10.6)
        body.closeSubpath()
        p.drawPath(body)
        p.drawLine(QPointF(11.4, 6.0), QPointF(15.4, 10.0))
        hl_bar = QColor(color_hex)
        hl_bar.setAlpha(180)
        p.setPen(QPen(hl_bar, 2.2, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(4.5, 18.4), QPointF(17.5, 18.4))
    elif icon_name == "arrow":
        path = QPainterPath()
        path.moveTo(4.5, 17.5)
        path.lineTo(17.5, 4.5)
        path.moveTo(10.5, 4.5)
        path.lineTo(17.5, 4.5)
        path.lineTo(17.5, 11.5)
        p.drawPath(path)
    elif icon_name == "line":
        p.drawLine(QPointF(4.5, 17.5), QPointF(17.5, 4.5))
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        p.drawEllipse(QPointF(4.5, 17.5), 1.6, 1.6)
        p.drawEllipse(QPointF(17.5, 4.5), 1.6, 1.6)
    elif icon_name == "magnifier":
        p.drawEllipse(QRectF(3.5, 3.5, 11.2, 11.2))
        p.setPen(QPen(c, base_w + 0.3, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(13.2, 13.2), QPointF(18.5, 18.5))
        p.setPen(QPen(c, 1.55, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(9.1, 6.8), QPointF(9.1, 11.4))
        p.drawLine(QPointF(6.8, 9.1), QPointF(11.4, 9.1))
    elif icon_name == "text":
        p.setPen(QPen(c, 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QPointF(5.0, 5.0), QPointF(17.0, 5.0))
        p.drawLine(QPointF(5.0, 5.0), QPointF(5.0, 7.2))
        p.drawLine(QPointF(17.0, 5.0), QPointF(17.0, 7.2))
        p.drawLine(QPointF(11.0, 5.0), QPointF(11.0, 17.5))
        p.drawLine(QPointF(8.2, 17.5), QPointF(13.8, 17.5))
    elif icon_name == "watermark":
        # 全图防伪水印特效：采用清晰实线圆角印章框 + 对角防伪矢量斜杠（彻底消除旋转虚线发糊）
        p.setPen(QPen(c, base_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawRoundedRect(QRectF(3.2, 5.0, 15.6, 12.0), 2.4, 2.4)
        p.drawLine(QPointF(6.5, 13.8), QPointF(15.5, 8.2))
        p.setPen(QPen(c, 1.45, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(6.5, 9.0), QPointF(10.2, 9.0))
        p.drawLine(QPointF(11.8, 13.0), QPointF(15.5, 13.0))
    elif icon_name == "serial":
        p.setBrush(QBrush(c))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QRectF(3.5, 3.5, 15.0, 15.0))
        num_c = QColor("#1c1c1e") if c.lightness() > 165 else QColor("#ffffff")
        p.setPen(QPen(num_c, 1.95, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QPointF(9.5, 8.2), QPointF(11.2, 6.8))
        p.drawLine(QPointF(11.2, 6.8), QPointF(11.2, 15.2))
        p.drawLine(QPointF(9.2, 15.2), QPointF(13.2, 15.2))
    elif icon_name in ("mosaic_brush", "pixelate"):
        # 像素马赛克特效：清晰圆角外框 + 2×2 对角高对比棋盘格（消除 0.2px 亚像素缝隙粘连发糊）
        p.setPen(QPen(c, 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        outer = QRectF(3.5, 3.5, 15.0, 15.0)
        p.drawRoundedRect(outer, 2.6, 2.6)
        p.setPen(Qt.NoPen)
        c_strong = QColor(color_hex)
        c_soft = QColor(color_hex)
        c_soft.setAlpha(72)
        p.setBrush(c_strong)
        p.drawRoundedRect(QRectF(5.5, 5.5, 5.2, 5.2), 1.0, 1.0)
        p.drawRoundedRect(QRectF(11.3, 11.3, 5.2, 5.2), 1.0, 1.0)
        p.setBrush(c_soft)
        p.drawRoundedRect(QRectF(11.3, 5.5, 5.2, 5.2), 1.0, 1.0)
        p.drawRoundedRect(QRectF(5.5, 11.3, 5.2, 5.2), 1.0, 1.0)
    elif icon_name == "blur":
        # 高斯模糊特效：清晰水滴/柔焦多层矢量同心圆环
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(c, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(11.0, 3.5)
        path.cubicTo(15.5, 8.8, 17.0, 11.5, 17.0, 14.0)
        path.cubicTo(17.0, 17.2, 14.3, 19.0, 11.0, 19.0)
        path.cubicTo(7.7, 19.0, 5.0, 17.2, 5.0, 14.0)
        path.cubicTo(5.0, 11.5, 6.5, 8.8, 11.0, 3.5)
        p.drawPath(path)
        c_inner = QColor(color_hex)
        c_inner.setAlpha(135)
        p.setPen(QPen(c_inner, 1.5, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(8.0, 11.2, 6.0, 5.2), -20 * 16, -140 * 16)
    elif icon_name in ("smart_erase", "ai", "sparkle"):
        # AI 引擎 / 智能擦除星芒特效：100% 纯矢量四芒星 + 伴星路径
        star = QPainterPath()
        star.moveTo(10.5, 2.8)
        star.quadTo(10.5, 9.2, 17.0, 9.2)
        star.quadTo(10.5, 9.2, 10.5, 15.6)
        star.quadTo(10.5, 9.2, 4.0, 9.2)
        star.quadTo(10.5, 9.2, 10.5, 2.8)
        star.closeSubpath()
        p.setPen(QPen(c, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        fill_c = QColor(color_hex)
        fill_c.setAlpha(65)
        p.setBrush(fill_c)
        p.drawPath(star)
        # 右下角小伴星
        p.setPen(QPen(c, 1.55, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(16.8, 14.2), QPointF(16.8, 19.0))
        p.drawLine(QPointF(14.4, 16.6), QPointF(19.2, 16.6))
    elif icon_name == "eraser":
        body = QPainterPath()
        body.moveTo(12.6, 4.0)
        body.lineTo(18.0, 9.4)
        body.lineTo(10.4, 17.0)
        body.lineTo(5.0, 17.0)
        body.lineTo(3.8, 15.8)
        body.lineTo(3.8, 12.8)
        body.closeSubpath()
        p.drawPath(body)
        p.drawLine(QPointF(8.2, 8.4), QPointF(13.6, 13.8))
        p.drawLine(QPointF(10.4, 17.0), QPointF(18.2, 17.0))
    elif icon_name == "undo":
        path = QPainterPath()
        path.moveTo(8.5, 6.5)
        path.lineTo(4.0, 10.5)
        path.lineTo(8.5, 14.5)
        p.drawPath(path)
        arc = QPainterPath()
        arc.moveTo(4.5, 10.5)
        arc.cubicTo(14.0, 10.5, 18.0, 11.8, 17.0, 17.0)
        p.drawPath(arc)
    elif icon_name == "redo":
        path = QPainterPath()
        path.moveTo(13.5, 6.5)
        path.lineTo(18.0, 10.5)
        path.lineTo(13.5, 14.5)
        p.drawPath(path)
        arc = QPainterPath()
        arc.moveTo(17.5, 10.5)
        arc.cubicTo(8.0, 10.5, 4.0, 11.8, 5.0, 17.0)
        p.drawPath(arc)
    elif icon_name in ("long_shot", "longshot"):
        p.drawRoundedRect(QRectF(5.0, 2.5, 12.0, 17.0), 2.2, 2.2)
        p.drawLine(QPointF(11.0, 6.0), QPointF(11.0, 15.2))
        p.drawLine(QPointF(8.5, 12.8), QPointF(11.0, 15.2))
        p.drawLine(QPointF(13.5, 12.8), QPointF(11.0, 15.2))
    elif icon_name == "ocr":
        # 四角扫描取景框 + 内部对齐扫描横线（纯矢量连续路径）
        brackets = QPainterPath()
        for x1, y1, x2, y2, x3, y3 in (
            (3.5, 7.2, 3.5, 3.5, 7.2, 3.5),
            (14.8, 3.5, 18.5, 3.5, 18.5, 7.2),
            (3.5, 14.8, 3.5, 18.5, 7.2, 18.5),
            (14.8, 18.5, 18.5, 18.5, 18.5, 14.8),
        ):
            brackets.moveTo(x1, y1)
            brackets.lineTo(x2, y2)
            brackets.lineTo(x3, y3)
        p.drawPath(brackets)
        p.drawLine(QPointF(7.2, 8.2), QPointF(14.8, 8.2))
        p.drawLine(QPointF(7.2, 11.2), QPointF(13.0, 11.2))
        p.drawLine(QPointF(7.2, 14.2), QPointF(14.8, 14.2))
    elif icon_name == "pin":
        pin_c = QColor(color_hex)
        p.setPen(QPen(pin_c, 1.85, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QPointF(7.0, 4.0), QPointF(15.0, 4.0))
        p.drawLine(QPointF(8.5, 4.0), QPointF(8.0, 10.5))
        p.drawLine(QPointF(13.5, 4.0), QPointF(14.0, 10.5))
        p.drawLine(QPointF(5.5, 11.0), QPointF(16.5, 11.0))
        p.drawLine(QPointF(11.0, 11.0), QPointF(11.0, 18.5))
    elif icon_name == "save":
        p.drawRoundedRect(QRectF(4.0, 4.0, 14.0, 14.0), 2.2, 2.2)
        p.drawRoundedRect(QRectF(7.0, 4.0, 7.0, 4.8), 0.8, 0.8)
        p.drawRoundedRect(QRectF(6.5, 11.8, 9.0, 6.2), 1.0, 1.0)
    elif icon_name == "copy" or icon_name == "check":
        p.setPen(QPen(QColor(color_hex), 2.1, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(4.5, 11.5)
        path.lineTo(9.5, 16.5)
        path.lineTo(18.0, 6.0)
        p.drawPath(path)
    elif icon_name == "close":
        close_c = QColor(color_hex)
        p.setPen(QPen(close_c, 2.0, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(5.8, 5.8), QPointF(16.2, 16.2))
        p.drawLine(QPointF(16.2, 5.8), QPointF(5.8, 16.2))
    elif icon_name == "capture":
        p.drawRoundedRect(QRectF(4.5, 4.5, 13.0, 13.0), 2.2, 2.2)
        p.drawLine(QPointF(2.2, 4.5), QPointF(6.0, 4.5))
        p.drawLine(QPointF(4.5, 2.2), QPointF(4.5, 6.0))
        p.drawLine(QPointF(16.0, 17.5), QPointF(19.8, 17.5))
        p.drawLine(QPointF(17.5, 16.0), QPointF(17.5, 19.8))
    elif icon_name == "image_add":
        p.drawRoundedRect(QRectF(3, 5, 16, 13), 2, 2)
        p.drawPolyline(QPolygonF([QPointF(4, 16), QPointF(8, 11), QPointF(11, 14), QPointF(14, 11), QPointF(18, 16)]))
        p.drawPoint(QPointF(14, 8))
    elif icon_name == "folder_open":
        p.drawPolyline(QPolygonF([QPointF(3, 17), QPointF(3, 5), QPointF(9, 5), QPointF(11, 7),
                                  QPointF(18, 7), QPointF(18, 10), QPointF(20, 10), QPointF(17, 17), QPointF(3, 17)]))
        p.drawPolyline(QPolygonF([QPointF(3, 17), QPointF(6, 10), QPointF(18, 10)]))
    elif icon_name == "file_new":
        p.drawPolygon(QPolygonF([QPointF(5, 3), QPointF(13, 3), QPointF(17, 7), QPointF(17, 19), QPointF(5, 19)]))
        p.drawPolyline(QPolygonF([QPointF(13, 3), QPointF(13, 7), QPointF(17, 7)]))
        p.drawLine(QPointF(8.5, 12.5), QPointF(13.5, 12.5))
        p.drawLine(QPointF(11, 10), QPointF(11, 15))
    elif icon_name == "paste_pin":
        p.drawRoundedRect(QRectF(4.5, 5.0, 13.0, 14.0), 2.2, 2.2)
        p.drawRoundedRect(QRectF(8.0, 3.0, 6.0, 3.2), 1.2, 1.2)
        p.drawLine(QPointF(8.0, 10.5), QPointF(14.0, 10.5))
        p.drawLine(QPointF(8.0, 14.0), QPointF(12.0, 14.0))
    elif icon_name == "history":
        p.drawEllipse(QRectF(3.5, 3.5, 15.0, 15.0))
        path = QPainterPath()
        path.moveTo(11.0, 7.0)
        path.lineTo(11.0, 11.2)
        path.lineTo(14.2, 13.0)
        p.drawPath(path)
    elif icon_name == "settings":
        p.drawEllipse(QRectF(7.8, 7.8, 6.4, 6.4))
        for angle_deg in range(0, 360, 45):
            rad = math.radians(angle_deg)
            x1 = 11.0 + math.cos(rad) * 5.2
            y1 = 11.0 + math.sin(rad) * 5.2
            x2 = 11.0 + math.cos(rad) * 7.8
            y2 = 11.0 + math.sin(rad) * 7.8
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    elif icon_name == "chevron_left":
        p.setPen(QPen(c, 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(13.5, 5.5)
        path.lineTo(8.0, 11.0)
        path.lineTo(13.5, 16.5)
        p.drawPath(path)
    elif icon_name == "chevron_right":
        p.setPen(QPen(c, 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(8.5, 5.5)
        path.lineTo(14.0, 11.0)
        path.lineTo(8.5, 16.5)
        p.drawPath(path)
    elif icon_name == "chevron_down":
        p.setPen(QPen(c, 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(6.0, 8.5)
        path.lineTo(11.0, 13.5)
        path.lineTo(16.0, 8.5)
        p.drawPath(path)
    elif icon_name == "keyboard":
        p.drawRoundedRect(QRectF(2.5, 5.5, 17.0, 11.0), 2.0, 2.0)
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        for kx in (6.0, 9.3, 12.6, 16.0):
            p.drawEllipse(QPointF(kx, 9.0), 0.9, 0.9)
        p.setPen(QPen(c, 1.5, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(7.0, 13.2), QPointF(15.0, 13.2))
    elif icon_name == "palette":
        p.drawEllipse(QRectF(3.2, 3.2, 15.6, 15.6))
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        for pt in (QPointF(8.0, 8.5), QPointF(11.5, 7.2), QPointF(14.5, 9.8), QPointF(8.5, 13.2)):
            p.drawEllipse(pt, 1.3, 1.3)
    elif icon_name == "info":
        p.drawEllipse(QRectF(3.5, 3.5, 15.0, 15.0))
        p.drawLine(QPointF(11.0, 10.2), QPointF(11.0, 15.0))
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        p.drawEllipse(QPointF(11.0, 7.2), 1.0, 1.0)
    elif icon_name == "translate":
        # 双语互译图标：精简笔画密度，左上角「T」字卡 + 右下角「A」字卡，小尺寸下依然锐利分明
        p.setPen(QPen(c, 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawRoundedRect(QRectF(2.6, 2.8, 10.0, 9.6), 2.2, 2.2)
        p.drawLine(QPointF(5.2, 5.6), QPointF(10.0, 5.6))
        p.drawLine(QPointF(7.6, 5.6), QPointF(7.6, 10.0))
        p.drawRoundedRect(QRectF(9.4, 9.6, 10.0, 9.6), 2.2, 2.2)
        a_path = QPainterPath()
        a_path.moveTo(12.2, 16.8)
        a_path.lineTo(14.4, 11.8)
        a_path.lineTo(16.6, 16.8)
        p.drawPath(a_path)
        p.drawLine(QPointF(12.9, 15.2), QPointF(15.9, 15.2))
    elif icon_name == "table":
        p.setPen(QPen(c, 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawRoundedRect(QRectF(3.2, 4.0, 15.6, 14.0), 2.2, 2.2)
        p.drawLine(QPointF(3.2, 8.8), QPointF(18.8, 8.8))
        p.drawLine(QPointF(3.2, 13.5), QPointF(18.8, 13.5))
        p.drawLine(QPointF(9.2, 4.0), QPointF(9.2, 18.0))
    elif icon_name == "latex":
        path = QPainterPath()
        path.moveTo(16.8, 5.0)
        path.lineTo(5.8, 5.0)
        path.lineTo(11.6, 11.0)
        path.lineTo(5.8, 17.0)
        path.lineTo(16.8, 17.0)
        p.drawPath(path)
    elif icon_name == "barcode":
        p.setPen(QPen(c, 1.75, Qt.SolidLine, Qt.RoundCap))
        for bx in (4.5, 8.0, 11.2, 14.5, 17.5):
            p.drawLine(QPointF(bx, 5.2), QPointF(bx, 16.8))
        p.setPen(QPen(QColor("#ff453a"), 1.65, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(2.5, 11.0), QPointF(19.5, 11.0))
    elif icon_name == "record":
        p.drawRoundedRect(QRectF(2.8, 5.5, 12.2, 11.0), 2.2, 2.2)
        poly = QPolygonF([QPointF(15.0, 9.2), QPointF(19.2, 6.8), QPointF(19.2, 15.2), QPointF(15.0, 12.8)])
        p.drawPolygon(poly)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#ff453a"))
        p.drawEllipse(QPointF(8.9, 11.0), 2.4, 2.4)
    elif icon_name == "play":
        path = QPainterPath()
        path.moveTo(6.8, 4.8)
        path.lineTo(17.6, 11.0)
        path.lineTo(6.8, 17.2)
        path.closeSubpath()
        p.setPen(QPen(c, 1.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(c)
        p.drawPath(path)
    elif icon_name == "pause":
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        p.drawRoundedRect(QRectF(5.6, 4.8, 3.6, 12.4), 1.2, 1.2)
        p.drawRoundedRect(QRectF(12.8, 4.8, 3.6, 12.4), 1.2, 1.2)
    elif icon_name == "record_dot":
        ring_c = QColor(color_hex)
        ring_c.setAlpha(90)
        p.setPen(QPen(ring_c, 1.5))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(11.0, 11.0), 7.2, 7.2)
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        p.drawEllipse(QPointF(11.0, 11.0), 4.6, 4.6)
    elif icon_name == "stop_square":
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        p.drawRoundedRect(QRectF(5.5, 5.5, 11.0, 11.0), 2.4, 2.4)
    elif icon_name == "video":
        p.drawRoundedRect(QRectF(2.8, 5.5, 12.0, 11.0), 2.2, 2.2)
        poly = QPolygonF([QPointF(14.8, 9.2), QPointF(19.2, 6.8), QPointF(19.2, 15.2), QPointF(14.8, 12.8)])
        p.drawPolygon(poly)
    elif icon_name == "gif":
        p.drawRoundedRect(QRectF(2.5, 4.8, 17.0, 12.4), 2.4, 2.4)
        p.setPen(QPen(c, 1.55, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        # G
        g_path = QPainterPath()
        g_path.moveTo(8.6, 8.8)
        g_path.cubicTo(5.2, 8.5, 5.2, 13.8, 8.6, 13.4)
        g_path.lineTo(8.6, 11.3)
        g_path.lineTo(7.3, 11.3)
        p.drawPath(g_path)
        # I
        p.drawLine(QPointF(11.2, 8.8), QPointF(11.2, 13.4))
        # F
        f_path = QPainterPath()
        f_path.moveTo(16.4, 8.8)
        f_path.lineTo(13.8, 8.8)
        f_path.lineTo(13.8, 13.4)
        f_path.moveTo(13.8, 11.1)
        f_path.lineTo(15.8, 11.1)
        p.drawPath(f_path)
    elif icon_name in ("select", "cursor"):
        cursor = QPainterPath()
        cursor.moveTo(5.6, 3.4)
        cursor.lineTo(5.6, 17.0)
        cursor.lineTo(9.4, 13.6)
        cursor.lineTo(11.8, 18.6)
        cursor.lineTo(14.0, 17.6)
        cursor.lineTo(11.6, 12.6)
        cursor.lineTo(16.4, 12.6)
        cursor.closeSubpath()
        fill_c = QColor(color_hex)
        fill_c.setAlpha(42)
        p.setPen(QPen(c, 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(fill_c)
        p.drawPath(cursor)
    elif icon_name in ("callout", "bubble"):
        bubble = QPainterPath()
        bubble.addRoundedRect(QRectF(4.4, 3.8, 14.4, 10.6), 2.6, 2.6)
        tail = QPainterPath()
        tail.moveTo(2.8, 18.6)
        tail.lineTo(6.6, 12.2)
        tail.lineTo(10.6, 13.8)
        tail.closeSubpath()
        unified = bubble.united(tail)
        fill_c = QColor(color_hex)
        fill_c.setAlpha(46)
        p.setPen(QPen(c, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(fill_c)
        p.drawPath(unified)
        p.setPen(QPen(c, 1.5, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(7.8, 7.7), QPointF(15.4, 7.7))
        p.drawLine(QPointF(7.8, 10.7), QPointF(12.8, 10.7))
    elif icon_name in ("ps_backdrop", "backdrop_toggle"):
        # 深灰背景 ↔ 透明棋盘格切换图标：圆角外框斜切一分为二（左上实心深底 + 右下简洁双格透明棋盘）
        box = QRectF(3.6, 3.6, 14.8, 14.8)
        outer = QPainterPath()
        outer.addRoundedRect(box, 2.6, 2.6)
        dark_half = QPainterPath()
        dark_half.moveTo(2.0, 20.0)
        dark_half.lineTo(2.0, 2.0)
        dark_half.lineTo(20.0, 2.0)
        dark_half.closeSubpath()
        solid_fill = QColor(color_hex)
        solid_fill.setAlpha(155)
        p.fillPath(outer.intersected(dark_half), solid_fill)

        light_half = QPainterPath()
        light_half.moveTo(2.0, 20.0)
        light_half.lineTo(20.0, 2.0)
        light_half.lineTo(20.0, 20.0)
        light_half.closeSubpath()
        checker = QPainterPath()
        checker.addRect(QRectF(11.0, 11.0, 3.7, 3.7))
        checker.addRect(QRectF(14.7, 7.3, 3.7, 3.7))
        checker.addRect(QRectF(7.3, 14.7, 3.7, 3.7))
        check_fill = QColor(color_hex)
        check_fill.setAlpha(68)
        p.fillPath(outer.intersected(light_half).intersected(checker), check_fill)

        p.setPen(QPen(c, 1.55, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPath(outer)
        p.drawLine(QPointF(5.2, 16.8), QPointF(16.8, 5.2))
    elif icon_name in ("ps_shortcuts_import", "ps_shortcuts_export"):
        # 快捷键预设导入/获取图标：下半部圆角迷你键盘，上半部成对的向下导入/向上提取箭头
        kbd_box = QPainterPath()
        kbd_box.addRoundedRect(QRectF(2.6, 11.0, 16.8, 7.8), 2.0, 2.0)
        kbd_fill = QColor(color_hex)
        kbd_fill.setAlpha(36)
        p.fillPath(kbd_box, kbd_fill)
        p.setPen(QPen(c, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPath(kbd_box)

        keys = QPainterPath()
        for kx in (5.2, 8.6, 12.0, 15.4):
            keys.addRoundedRect(QRectF(kx, 13.0, 1.4, 1.4), 0.4, 0.4)
        keys.addRoundedRect(QRectF(7.2, 15.8, 7.6, 1.3), 0.5, 0.5)
        p.fillPath(keys, c)

        p.setPen(QPen(c, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        arrow = QPainterPath()
        if icon_name == "ps_shortcuts_import":
            arrow.moveTo(11.0, 2.4)
            arrow.lineTo(11.0, 8.8)
            arrow.moveTo(8.3, 6.2)
            arrow.lineTo(11.0, 8.9)
            arrow.lineTo(13.7, 6.2)
        else:
            arrow.moveTo(11.0, 8.9)
            arrow.lineTo(11.0, 2.5)
            arrow.moveTo(8.3, 5.2)
            arrow.lineTo(11.0, 2.5)
            arrow.lineTo(13.7, 5.2)
        p.drawPath(arrow)

    elif icon_name == "video_compress":
        # 上下边线向中间收拢，中心保留播放标识。
        lines = QPainterPath()
        for y, sign in ((3, 1), (19, -1)):
            lines.moveTo(2.5, y + 4 * sign)
            lines.lineTo(2.5, y)
            lines.lineTo(19.5, y)
            lines.lineTo(19.5, y + 4 * sign)
        p.drawPath(lines)
        play = QPainterPath()
        play.moveTo(8, 6.5)
        play.lineTo(15.5, 11)
        play.lineTo(8, 15.5)
        play.closeSubpath()
        p.fillPath(play, c)

    elif icon_name == "video_merge":
        # 视频拼接图标：左右两枚圆角胶片帧由无缝桥接扣相连，左侧带播放三角（奇偶环纯矢量填充）
        frames = QPainterPath()
        frames.setFillRule(Qt.OddEvenFill)
        frames.addRoundedRect(QRectF(1.8, 5.0, 8.4, 12.0), 2.1, 2.1)
        frames.addRoundedRect(QRectF(3.4, 6.6, 5.2, 8.8), 1.0, 1.0)
        frames.addRoundedRect(QRectF(11.8, 5.0, 8.4, 12.0), 2.1, 2.1)
        frames.addRoundedRect(QRectF(13.4, 6.6, 5.2, 8.8), 1.0, 1.0)
        p.fillPath(frames, c)

        bridge = QPainterPath()
        bridge.addRoundedRect(QRectF(8.8, 9.8, 4.4, 2.4), 1.0, 1.0)
        bridge.moveTo(5.0, 8.9)
        bridge.lineTo(5.0, 13.1)
        bridge.lineTo(7.8, 11.0)
        bridge.closeSubpath()
        bridge.addRoundedRect(QRectF(14.7, 9.2, 2.6, 1.5), 0.6, 0.6)
        bridge.addRoundedRect(QRectF(14.7, 11.5, 2.6, 1.5), 0.6, 0.6)
        p.fillPath(bridge, c)

    p.restore()


class ActionsGapLine(QFrame):
    """垂直分割线（深浅双色自适应半透细线）"""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(S(9), S(20))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        line_c = QColor(255, 255, 255, 34) if is_dark_mode() else QColor(0, 0, 0, 28)
        p.setPen(QPen(line_c, max(1.0, SF(1.0))))
        cx = self.width() * 0.5
        p.drawLine(QPointF(cx, SF(2.5)), QPointF(cx, self.height() - SF(2.5)))


class MoveGripHandle(QWidget):
    """工具栏左侧可拖拽 6 点握把（深浅双色自适应）"""

    dragged = pyqtSignal(QPoint)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(S(14), S(28))
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("按住可自由拖动工具栏位置")
        self._drag_last_global: Optional[QPoint] = None

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 72) if is_dark_mode() else QColor(0, 0, 0, 62))
        cx = self.width() * 0.5
        cy = self.height() * 0.5
        r = SF(1.2)
        for dy in (-SF(5.0), 0.0, SF(5.0)):
            for dx in (-SF(2.2), SF(2.2)):
                p.drawEllipse(QPointF(cx + dx, cy + dy), r, r)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_last_global = event.globalPos()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_last_global is not None and (event.buttons() & Qt.LeftButton):
            delta = event.globalPos() - self._drag_last_global
            self._drag_last_global = event.globalPos()
            self.dragged.emit(delta)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_last_global = None


class ToolButton(QToolButton):
    """
    Apple Sonoma 深浅双色自适应矢量工具按钮：
    支持纯图标按钮与带文案的胶囊按钮（variant: "default" | "primary" | "pill" | "danger"）。
    遵循嵌套圆角契约 (外容器 R=S(12), Padding=S(5), 内部按钮 R=S(7)) 与微交互动效。
    """

    # 鼠标移入时发出；识字/翻译按钮据此提前在后台预热 OCR 工作进程。
    hovered = pyqtSignal()

    def __init__(
        self,
        icon_name: str,
        tip: str,
        checkable: bool = False,
        parent: Optional[QWidget] = None,
        label_text: str = "",
        variant: str = "default",
    ):
        super().__init__(parent)
        self.icon_name = icon_name
        self.label_text = label_text
        self.variant = variant
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCheckable(checkable)
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self._label_font = make_font(12, bold=(variant == "primary"))

        h = S(32)
        icon_px = S(18) if label_text else S(20)
        self._icon_px = icon_px
        if label_text:
            fm = QFontMetrics(self._label_font)
            w = icon_px + S(6) + fm.horizontalAdvance(label_text) + S(20)
            self.setFixedSize(max(S(64), w), h)
        else:
            self.setFixedSize(S(33), h)

        base_col = "#ffffff" if variant == "primary" else HUD_ICON
        self._normal_col = base_col
        self._active_col = "#ffffff" if variant == "primary" else HUD_ACCENT
        self._danger_col = HUD_DANGER

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)
        self.hovered.emit()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        dark = is_dark_mode()
        accent_hex = HUD_ACCENT if dark else ACCENT
        ht = max(self._anim.hover_t, 1.0 if self._hovered else 0.0)
        pt = max(self._anim.press_t, 1.0 if self.isDown() else 0.0)
        dy = self._anim.y_offset()
        pad = SF(1.5)
        rc = QRectF(self.rect()).adjusted(pad, pad + dy, -pad, -pad + dy)
        rad = SF(7.0)
        if not self.isEnabled():
            p.setOpacity(0.35)

        btn_path = QPainterPath()
        btn_path.addRoundedRect(rc, rad, rad)

        if self.variant == "primary":
            base_c = QColor(accent_hex)
            hov_c = QColor("#2094ff" if dark else "#1A86FF")
            prs_c = QColor("#0066CC")
            bg = lerp_color(lerp_color(base_c, hov_c, ht), prs_c, pt)
            p.fillPath(btn_path, bg)
        elif self.variant == "pill":
            if dark:
                bg = lerp_color(QColor(DARK_SURFACE), QColor(DARK_HOVER), ht)
                rim_c = QColor(255, 255, 255, 28)
            else:
                bg = lerp_color(QColor("#ECECF1"), QColor("#E2E2E8"), ht)
                rim_c = QColor(0, 0, 0, 22)
            p.fillPath(btn_path, bg)
            rim = QPainterPath()
            rim.setFillRule(Qt.OddEvenFill)
            rim.addRoundedRect(rc.adjusted(0.6, 0.6, -0.6, -0.6), max(1.0, rad - 0.6), max(1.0, rad - 0.6))
            rim.addRoundedRect(rc.adjusted(1.5, 1.5, -1.5, -1.5), max(1.0, rad - 1.5), max(1.0, rad - 1.5))
            p.fillPath(rim, rim_c)
        elif self.variant == "danger":
            if ht > 0.01:
                p.fillPath(btn_path, QColor(255, 69, 58, int(round((52 if dark else 34) * ht))))
        else:
            if self.isChecked():
                p.fillPath(btn_path, QColor(10, 132, 255, 58) if dark else QColor(0, 122, 255, 34))
                rim = QPainterPath()
                rim.setFillRule(Qt.OddEvenFill)
                rim.addRoundedRect(rc.adjusted(0.6, 0.6, -0.6, -0.6), max(1.0, rad - 0.6), max(1.0, rad - 0.6))
                rim.addRoundedRect(rc.adjusted(1.7, 1.7, -1.7, -1.7), max(1.0, rad - 1.7), max(1.0, rad - 1.7))
                p.fillPath(rim, QColor(accent_hex))
            elif ht > 0.01:
                c_hov = QColor(DARK_HOVER) if dark else QColor(0, 0, 0, 18)
                p.fillPath(btn_path, QColor(c_hov.red(), c_hov.green(), c_hov.blue(), int(round(c_hov.alpha() * ht))))

        normal_ic = "#ffffff" if self.variant == "primary" else (HUD_ICON if dark else ICON_COLOR)
        hover_ic = "#ffffff" if dark else "#1D1D1F"
        if self.variant == "danger" and ht > 0.35:
            icon_col = self._danger_col
        elif self.isChecked() and self.icon_name not in ("serial", "highlight", "pin", "copy", "close"):
            icon_col = "#ffffff" if self.variant == "primary" else accent_hex
        elif ht > 0.35 and self.variant != "primary":
            icon_col = hover_ic
        else:
            icon_col = normal_ic

        isz = float(self._icon_px)
        if self.label_text:
            p.setFont(self._label_font)
            fm = QFontMetrics(self._label_font)
            tw = float(fm.horizontalAdvance(self.label_text))
            gap = float(S(5))
            total_w = isz + gap + tw
            start_x = (self.width() - total_w) * 0.5
            iy = (self.height() - isz) * 0.5 + dy
            paint_vector_icon(p, self.icon_name, icon_col, QRectF(start_x, iy, isz, isz))
            lbl_col = "#ffffff" if self.variant == "primary" else (DARK_TEXT if dark else TEXT_MAIN)
            p.setPen(QColor(lbl_col))
            text_rc = QRectF(start_x + isz + gap, dy, tw + S(4), float(self.height()))
            draw_aligned_text(p, text_rc, self.label_text)
        else:
            ix = (self.width() - isz) * 0.5
            iy = (self.height() - isz) * 0.5 + dy
            paint_vector_icon(p, self.icon_name, icon_col, QRectF(ix, iy, isz, isz))

        if self.hasFocus():
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(accent_hex), SF(1.4)))
            p.drawRoundedRect(rc, rad, rad)


class ColorSwatchButton(QPushButton):
    """抗锯齿圆角高光色卡按钮（深浅双色自适应二级调色面板，100% 奇偶环填充消除描边毛刺，带悬停微缩放）"""

    def __init__(self, hex_code: str, is_rainbow: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.hex_code = hex_code
        self.is_rainbow = is_rainbow
        self.is_selected = False
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(S(24), S(24))

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        dark = is_dark_mode()
        ht = max(self._anim.hover_t, 1.0 if self._hovered else 0.0)
        center = QPointF(self.width() * 0.5, self.height() * 0.5 + self._anim.y_offset() * 0.5)
        r = min(self.width(), self.height()) * 0.5 - SF(3.2) + SF(0.55) * ht

        if self.is_selected:
            sel_ring = QColor("#ffffff") if dark else QColor(ACCENT)
            outer_rc = QRectF(SF(1.0), SF(1.0), self.width() - SF(2.0), self.height() - SF(2.0))
            ring_path = QPainterPath()
            ring_path.setFillRule(Qt.OddEvenFill)
            ring_path.addRoundedRect(outer_rc, SF(6.0), SF(6.0))
            in_rc = outer_rc.adjusted(SF(1.7), SF(1.7), -SF(1.7), -SF(1.7))
            ring_path.addRoundedRect(in_rc, max(1.0, SF(6.0) - SF(1.7)), max(1.0, SF(6.0) - SF(1.7)))
            p.fillPath(ring_path, sel_ring)
        elif ht > 0.01:
            hov_ring = QColor(255, 255, 255, int(round(130 * ht))) if dark else QColor(0, 0, 0, int(round(95 * ht)))
            outer_rc = QRectF(SF(1.6), SF(1.6), self.width() - SF(3.2), self.height() - SF(3.2))
            ring_path = QPainterPath()
            ring_path.setFillRule(Qt.OddEvenFill)
            ring_path.addRoundedRect(outer_rc, SF(5.5), SF(5.5))
            in_rc = outer_rc.adjusted(SF(1.2), SF(1.2), -SF(1.2), -SF(1.2))
            ring_path.addRoundedRect(in_rc, max(1.0, SF(5.5) - SF(1.2)), max(1.0, SF(5.5) - SF(1.2)))
            p.fillPath(ring_path, hov_ring)

        inner_r = r - SF(1.0)
        inner = QRectF(center.x() - inner_r, center.y() - inner_r, inner_r * 2, inner_r * 2)
        swatch_rad = SF(4.5)
        swatch_path = QPainterPath()
        swatch_path.addRoundedRect(inner, swatch_rad, swatch_rad)

        if self.is_rainbow:
            grad = QConicalGradient(center, 0.0)
            grad.setColorAt(0.0, QColor("#ff453a"))
            grad.setColorAt(0.2, QColor("#ff9f0a"))
            grad.setColorAt(0.4, QColor("#30d158"))
            grad.setColorAt(0.6, QColor("#0a84ff"))
            grad.setColorAt(0.8, QColor("#bf5af2"))
            grad.setColorAt(1.0, QColor("#ff453a"))
            p.fillPath(swatch_path, QBrush(grad))
            border_c = QColor(255, 255, 255, 58) if dark else QColor(0, 0, 0, 42)
        else:
            c = QColor(self.hex_code)
            p.fillPath(swatch_path, c)
            if dark:
                border_c = QColor(255, 255, 255, 65) if c.lightness() < 55 else QColor(0, 0, 0, 45)
            else:
                border_c = QColor(0, 0, 0, 55) if c.lightness() > 200 else QColor(0, 0, 0, 28)

        bdr_ring = QPainterPath()
        bdr_ring.setFillRule(Qt.OddEvenFill)
        bdr_ring.addRoundedRect(inner, swatch_rad, swatch_rad)
        in_sw = inner.adjusted(1.0, 1.0, -1.0, -1.0)
        bdr_ring.addRoundedRect(in_sw, max(0.5, swatch_rad - 1.0), max(0.5, swatch_rad - 1.0))
        p.fillPath(bdr_ring, border_c)


class SizeDotButton(QPushButton):
    """抗锯齿画笔粗细档位圆点按钮（深浅双色自适应 HUD 面板，100% 奇偶环填充 + 微交互动效）"""

    def __init__(self, width_val: int, dot_radius: float, tip: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.width_val = width_val
        self.dot_radius = SF(dot_radius)
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCheckable(True)
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(S(28), S(28))

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        dark = is_dark_mode()
        accent_c = QColor(HUD_ACCENT if dark else ACCENT)
        ht = max(self._anim.hover_t, 1.0 if self._hovered else 0.0)
        pad = SF(1.5)
        rc = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        rad = SF(6.0)
        btn_path = QPainterPath()
        btn_path.addRoundedRect(rc, rad, rad)
        if self.isChecked():
            p.fillPath(btn_path, QColor(10, 132, 255, 52) if dark else QColor(0, 122, 255, 32))
            ring = QPainterPath()
            ring.setFillRule(Qt.OddEvenFill)
            ring.addRoundedRect(rc, rad, rad)
            in_rc = rc.adjusted(1.0, 1.0, -1.0, -1.0)
            ring.addRoundedRect(in_rc, max(0.5, rad - 1.0), max(0.5, rad - 1.0))
            p.fillPath(ring, accent_c)
        elif ht > 0.01:
            c_hov = QColor(DARK_HOVER) if dark else QColor(0, 0, 0, 18)
            p.fillPath(btn_path, QColor(c_hov.red(), c_hov.green(), c_hov.blue(), int(round(c_hov.alpha() * ht))))

        p.setPen(Qt.NoPen)
        if self.isChecked():
            dot_c = QColor("#ffffff") if dark else accent_c
        else:
            dot_c = QColor(HUD_ICON if dark else ICON_COLOR)
        p.setBrush(dot_c)
        dr = self.dot_radius + SF(0.35) * ht
        p.drawEllipse(rc.center(), dr, dr)


class PaletteWidthBadge(QWidget):
    """二级调色板等宽数字粗细/字号徽章（100% 纯矢量圆角环 + TextAntialiasing 文本直出）"""

    def __init__(self, text: str = "4px", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._text = text
        self._font = make_font(11, bold=True, mono=True)
        self.setFixedSize(S(44), S(24))

    def setText(self, text: str) -> None:
        self._text = text
        self.update()

    def text(self) -> str:
        return self._text

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        dark = is_dark_mode()
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = SF(5.5)
        bg_c = QColor(DARK_SURFACE) if dark else QColor("#ECECF1")
        bd_c = QColor(DARK_BORDER) if dark else QColor("#D2D2D7")
        fg_c = QColor(DARK_TEXT) if dark else QColor(TEXT_MAIN)

        path = QPainterPath()
        path.addRoundedRect(rc, r, r)
        p.fillPath(path, bg_c)

        ring = QPainterPath()
        ring.setFillRule(Qt.OddEvenFill)
        ring.addRoundedRect(rc, r, r)
        in_rc = rc.adjusted(1.0, 1.0, -1.0, -1.0)
        if in_rc.width() > 2.0 and in_rc.height() > 2.0:
            ring.addRoundedRect(in_rc, max(0.5, r - 1.0), max(0.5, r - 1.0))
        p.fillPath(ring, bd_c)

        p.setFont(self._font)
        p.setPen(fg_c)
        draw_aligned_text(p, rc, self._text, Qt.AlignHCenter)
        p.end()


class PalettePillButton(QPushButton):
    """
    二级调色板纯矢量特效/子模式胶囊按钮：
    - 彻底移除 QSS border-radius，改用 QPainterPath 奇偶环填充与 TextAntialiasing 矢量文本 + 微交互动效；
    - 支持左侧内嵌纯矢量特效图标（如 pixelate / blur / smart_erase / rect / line / watermark）。
    """

    def __init__(self, text: str, icon_name: str = "", parent: Optional[QWidget] = None):
        super().__init__(text, parent)
        self._icon_name = icon_name
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self._font = make_font(12, bold=False)
        self.setCheckable(True)
        self.setFixedHeight(S(26))
        self.setCursor(Qt.PointingHandCursor)
        self.set_pill_content(text, icon_name)

    def set_pill_content(self, text: str, icon_name: str = "") -> None:
        self.setText(text)
        self._icon_name = icon_name
        fm = QFontMetrics(self._font)
        icon_extra = S(18) if icon_name else 0
        safe_w = fm.horizontalAdvance(text) + icon_extra + S(22)
        self.setFixedWidth(max(S(68), safe_w))
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        dark = is_dark_mode()
        ht = max(self._anim.hover_t, 1.0 if self._hovered else 0.0)
        dy = self._anim.y_offset() * 0.5
        rc = QRectF(self.rect()).adjusted(0.8, 0.8 + dy, -0.8, -0.8 + dy)
        r = SF(6.5)

        if self.isChecked():
            bg_c = QColor(10, 132, 255, 62) if dark else QColor(0, 122, 255, 36)
            bd_c = QColor(HUD_ACCENT if dark else ACCENT)
            fg_hex = "#FFFFFF" if dark else "#0051A8"
            ic_hex = "#64D2FF" if dark else "#0066CC"
        else:
            bg_norm = QColor(DARK_SURFACE) if dark else QColor("#ECECF1")
            bg_hov = QColor(DARK_HOVER) if dark else QColor("#E2E2E8")
            bd_norm = QColor(DARK_BORDER) if dark else QColor("#D2D2D7")
            bd_hov = QColor("#52525b" if dark else "#B8B8BF")
            bg_c = lerp_color(bg_norm, bg_hov, ht)
            bd_c = lerp_color(bd_norm, bd_hov, ht)
            fg_hex = DARK_TEXT if dark else TEXT_MAIN
            ic_hex = fg_hex if ht > 0.35 else (HUD_ICON if dark else ICON_COLOR)

        path = QPainterPath()
        path.addRoundedRect(rc, r, r)
        p.fillPath(path, bg_c)

        ring = QPainterPath()
        ring.setFillRule(Qt.OddEvenFill)
        ring.addRoundedRect(rc, r, r)
        in_rc = rc.adjusted(1.0, 1.0, -1.0, -1.0)
        if in_rc.width() > 2.0 and in_rc.height() > 2.0:
            ring.addRoundedRect(in_rc, max(0.5, r - 1.0), max(0.5, r - 1.0))
        p.fillPath(ring, bd_c)

        txt = self.text() or ""
        p.setFont(self._font)
        fm = QFontMetrics(self._font)
        tw = float(fm.horizontalAdvance(txt))
        if self._icon_name:
            isz = SF(14.0)
            gap = SF(4.5)
            total_w = isz + gap + tw
            sx = rc.center().x() - total_w * 0.5
            iy = rc.center().y() - isz * 0.5
            paint_vector_icon(p, self._icon_name, ic_hex, QRectF(sx, iy, isz, isz))
            p.setPen(QColor(fg_hex))
            draw_aligned_text(p, QRectF(sx + isz + gap, rc.top(), tw + S(4), rc.height()), txt)
        else:
            p.setPen(QColor(fg_hex))
            draw_aligned_text(p, rc, txt, Qt.AlignHCenter)
        p.end()


class _ScrollableMenuStyle(QProxyStyle):
    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.SH_Menu_Scrollable:
            return 1
        return super().styleHint(hint, option, widget, returnData)


class MacVectorMenu(QMenu):
    """
    100% 纯矢量绘制的 Apple HUD 弹出菜单（支持深色/浅色双主题自适应，用于系统托盘、贴图右键菜单、动作栏更多菜单）：
    - 采用无边框透明窗口 + paint_hud_card 2x 超采样高斯投影与奇偶环微光描边，彻底消除 Windows 原生菜单白边与 QSS 圆角锯齿；
    - 菜单项图标、勾选标记（check）、子菜单箭头（chevron_right）与右侧快捷键键帽徽章全部由 QPainter 纯矢量直出。
    """

    def __init__(self, title: str = "", parent: Optional[QWidget] = None, *, animate: bool = True,
                 compact: bool = False, populate: Optional[Callable[["MacVectorMenu"], None]] = None):
        super().__init__(title, parent)
        self._animate = animate
        self._shadow_pad = S(10)
        style = _ScrollableMenuStyle()
        style.setParent(self)
        self.setStyle(style)
        self.setWindowFlags(
            Qt.Popup
            | Qt.FramelessWindowHint
            | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFont(make_font(12))
        self._row_pad = S(6 if compact else 7)
        self._scroll_reserve = 0
        self._tight_rows = False
        self._popup_point = None
        self._apply_row_padding(self._row_pad)
        if populate is not None:
            # 截图历史等动态菜单要先刷新数据，再测量这一轮的行数和尺寸。
            self.aboutToShow.connect(lambda: populate(self))
        self.aboutToShow.connect(self._fit_work_area)

    def _apply_row_padding(self, row_pad: int) -> None:
        p = self._shadow_pad
        self.setStyleSheet(
            f"""
            QMenu {{
                background-color: transparent;
                border: none;
                padding: {p + S(6)}px {p + S(6)}px;
                font-family: "{Theme.FONT_UI}";
                font-size: {FS(12)}px;
            }}
            QMenu::item {{
                padding: {row_pad}px {S(28)}px {row_pad}px {S(34)}px;
                margin: {S(1)}px {S(4)}px;
                border-radius: {S(7)}px;
                background: transparent;
                color: transparent;
            }}
            QMenu::separator {{
                height: {S(9)}px;
                background: transparent;
                margin: 0px;
            }}
            """
        )

    def _popup_screen(self, *, positioned=False):
        # Windows 上新建菜单的 HWND 可能到显示后才更新所属屏幕。跨屏画布以点击位置为准。
        screen = self.screen()
        point = self._popup_point
        if point is None:
            # Qt 内部弹出的子菜单没有显式落点，排版时参考父菜单，显示时采用 Qt 的实际位置。
            if positioned:
                point = self.geometry().center()
            elif isinstance(self.parentWidget(), QMenu):
                point = self.parentWidget().geometry().center()
        if point is not None and not screen.geometry().contains(point):
            return QApplication.screenAt(point) or screen
        return screen

    def _fit_work_area(self) -> None:
        # Qt 5 在弹出前按整屏决定是否滚动。事后只缩小窗口会让任务栏占用的几行无法访问。
        self._scroll_reserve = 0
        screen = self._popup_screen()
        available = screen.availableGeometry().height()
        height = super().sizeHint().height()
        if height <= available:
            return
        rows = sum(a.isVisible() and not a.isSeparator() for a in self.actions())
        if not rows:
            return
        pad = self._row_pad - math.ceil((height - available) / (2 * rows))
        if pad >= S(2):
            self._tight_rows = True
            self._apply_row_padding(pad)
        elif height <= screen.geometry().height():
            # 保留文字和图标的点击空间。仅在 Qt 计算弹出布局时把任务栏计入所需高度。
            self._scroll_reserve = screen.geometry().height() - available

    def sizeHint(self):
        hint = super().sizeHint()
        if self._scroll_reserve:
            hint.setHeight(hint.height() + self._scroll_reserve)
        return hint

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if self._tight_rows:
            self._tight_rows = False
            self._apply_row_padding(self._row_pad)

    def showEvent(self, event) -> None:
        self._scroll_reserve = 0
        super().showEvent(event)
        # Windows 上跨屏移动可能同步回写尚未显示的 HWND 的 100×30 初始尺寸。
        # 先记住完整尺寸，用它避开任务栏，移动结束后再定尺寸，确保首帧有内容。
        area = self._popup_screen(positioned=True).availableGeometry()
        size = self.size().expandedTo(self.sizeHint()).boundedTo(area.size())
        self.move(max(area.left(), min(self.x(), area.right() + 1 - size.width())),
                  max(area.top(), min(self.y(), area.bottom() + 1 - size.height())))
        self.resize(size)
        if self._animate:
            animate_window_entrance(self, slide_dy=0, duration_ms=160, spring=False)

    def popup(self, pos, atAction=None):
        self._popup_point = QPoint(pos)
        try:
            return super().popup(pos, atAction)
        finally:
            self._popup_point = None

    def exec_(self, *args):
        self._popup_point = QPoint(args[0]) if args and isinstance(args[0], QPoint) else None
        # Qt 的菜单特效会先显示临时的裁切窗口。透明菜单用完整尺寸绘制，入场由 showEvent 控制。
        animate = QApplication.isEffectEnabled(Qt.UI_AnimateMenu)
        if animate:
            QApplication.setEffectEnabled(Qt.UI_AnimateMenu, False)
        try:
            return super().exec_(*args)
        finally:
            self._popup_point = None
            if animate:
                QApplication.setEffectEnabled(Qt.UI_AnimateMenu, True)

    def add_vector_action(
        self,
        text: str,
        icon_name: str = "",
        icon_color: str = "",
        danger: bool = False,
        checkable: bool = False,
        checked: bool = False,
    ):
        act = self.addAction(text)
        if icon_name:
            act.setProperty("vector_icon", icon_name)
        if icon_color:
            act.setProperty("icon_color", icon_color)
        if danger:
            act.setProperty("danger", True)
        if checkable:
            act.setCheckable(True)
            act.setChecked(checked)
        return act

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        dark = is_dark_mode()
        pad = float(self._shadow_pad)
        card_rc = QRectF(
            pad,
            pad,
            max(16.0, float(self.width()) - pad * 2.0),
            max(16.0, float(self.height()) - pad * 2.0),
        )
        paint_hud_card(p, card_rc, SF(12.0), shadow=True, alpha=246 if dark else 252, dark=dark)

        sep_col = QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 18)
        default_icon_hex = "#EBEBF5" if dark else "#3A3A3C"
        disabled_hex = "#636366" if dark else "#AEAEB2"
        normal_fg_hex = "#F5F5F7" if dark else "#1D1D1F"
        muted_hex = "#98989D" if dark else "#6E6E73"

        rows = []
        for action in self.actions():
            if action.isVisible():
                rect = self.actionGeometry(action)
                if not rect.isEmpty():
                    # 长标题可能把 Qt 的逻辑行撑到屏幕外，右侧键帽仍须画在可见菜单内。
                    rect.setWidth(min(rect.width(), self.width() - 2 * rect.left()))
                    rows.append((action, QRectF(rect)))
        style = self.style()
        margin = (style.pixelMetric(QStyle.PM_MenuVMargin, None, self)
                  + style.pixelMetric(QStyle.PM_MenuPanelWidth, None, self))
        viewport = QRectF(self.rect()).adjusted(0.0, margin, 0.0, -margin)
        if rows:
            scroller_height = style.pixelMetric(QStyle.PM_MenuScrollerHeight, None, self)
            # Qt 负责滚轮、键盘和滚动区域命中。绘制裁到同一可见区域，给上下箭头留出空间。
            p.setPen(QPen(QColor(muted_hex), SF(1.4), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for edge, offset in ((viewport.top(), 1), (viewport.bottom(), -1)):
                has_more = rows[0][1].top() < edge if offset > 0 else rows[-1][1].bottom() > edge
                if not has_more:
                    continue
                x = viewport.center().x()
                y = edge + offset * scroller_height / 2
                p.drawPolyline(QPolygonF([
                    QPointF(x - SF(4), y + offset * SF(2)),
                    QPointF(x, y - offset * SF(2)),
                    QPointF(x + SF(4), y + offset * SF(2)),
                ]))
                if offset > 0:
                    viewport.setTop(edge + scroller_height)
                else:
                    viewport.setBottom(edge - scroller_height)

        p.setClipRect(viewport)
        active_act = self.activeAction()
        for act, row in rows:
            if not viewport.intersects(row):
                continue
            if act.isSeparator():
                y = row.center().y()
                p.setPen(QPen(sep_col, 1.0))
                p.drawLine(
                    QPointF(row.left() + S(6), y),
                    QPointF(row.right() - S(6), y),
                )
                continue

            item_rc = row.adjusted(-S(1), 1.0, S(1), -1.0)
            enabled = act.isEnabled()
            hovered = (act == active_act) and enabled
            is_danger = bool(act.property("danger"))

            if hovered:
                hl_path = QPainterPath()
                hl_r = min(SF(7.0), item_rc.height() * 0.5)
                hl_path.addRoundedRect(item_rc, hl_r, hl_r)
                p.fillPath(hl_path, QColor("#FF453A") if is_danger else QColor("#0A84FF"))

            # 1. 左侧纯矢量图标或勾选标记
            icon_sz = SF(16.0)
            icon_rc = QRectF(
                item_rc.left() + S(9),
                item_rc.center().y() - icon_sz * 0.5,
                icon_sz,
                icon_sz,
            )
            vec_icon = str(act.property("vector_icon") or "")
            if act.isCheckable() and act.isChecked():
                chk_col = "#FFFFFF" if hovered else "#0A84FF"
                paint_vector_icon(p, "check", chk_col, icon_rc)
            elif vec_icon:
                if not enabled:
                    ic_col = disabled_hex
                elif hovered:
                    ic_col = "#FFFFFF"
                elif is_danger:
                    ic_col = "#FF453A"
                else:
                    raw_ic = str(act.property("icon_color") or "")
                    if not raw_ic or raw_ic.upper() == Theme.HUD_ICON.upper():
                        ic_col = default_icon_hex
                    else:
                        ic_col = raw_ic
                paint_vector_icon(p, vec_icon, ic_col, icon_rc)

            # 2. 拆分主标题与右侧快捷键文本
            raw_text = act.text() or ""
            if "\t" in raw_text:
                title_txt, shortcut_txt = raw_text.split("\t", 1)
            else:
                title_txt, shortcut_txt = raw_text, ""

            if not enabled:
                fg_col = QColor(disabled_hex)
            elif hovered:
                fg_col = QColor("#FFFFFF")
            elif is_danger:
                fg_col = QColor("#FF453A")
            else:
                fg_col = QColor(normal_fg_hex)

            p.setFont(make_font(12, bold=hovered))
            p.setPen(fg_col)
            text_rc = QRectF(
                item_rc.left() + S(31),
                item_rc.top(),
                item_rc.width() - S(42),
                item_rc.height(),
            )
            sc_rc = None
            if act.menu() is not None:
                text_rc.setRight(item_rc.right() - S(23))
            elif shortcut_txt:
                sc_font = make_font(10, bold=True, mono=True)
                sc_w = QFontMetrics(sc_font, p.device()).horizontalAdvance(shortcut_txt) + SF(12.0)
                sc_h = min(SF(19.0), item_rc.height() - SF(6.0))
                if sc_w + S(40) <= text_rc.width():
                    sc_rc = QRectF(item_rc.right() - S(8) - sc_w, item_rc.center().y() - sc_h * .5, sc_w, sc_h)
                    text_rc.setRight(sc_rc.left() - S(8))
            # 保留首尾以辨别带相同前缀的截图名称，原始动作及其文件路径不变。
            shown = p.fontMetrics().elidedText(title_txt, Qt.ElideMiddle, max(0, int(text_rc.width())))
            draw_aligned_text(p, text_rc, shown)

            # 3. 右侧子菜单矢量箭头或快捷键胶囊键帽
            if act.menu() is not None:
                arr_sz = SF(12.0)
                arr_rc = QRectF(
                    item_rc.right() - S(18),
                    item_rc.center().y() - arr_sz * 0.5,
                    arr_sz,
                    arr_sz,
                )
                arr_col = "#FFFFFF" if hovered else muted_hex
                paint_vector_icon(p, "chevron_right", arr_col, arr_rc)
            elif sc_rc is not None:
                p.setFont(sc_font)
                sc_r = min(SF(5.0), sc_rc.height() * 0.5)
                sc_path = QPainterPath()
                sc_path.addRoundedRect(sc_rc, sc_r, sc_r)
                if hovered:
                    badge_bg = QColor(255, 255, 255, 48)
                    badge_ring = QColor(255, 255, 255, 72)
                elif dark:
                    badge_bg = QColor(255, 255, 255, 20)
                    badge_ring = QColor(255, 255, 255, 30)
                else:
                    badge_bg = QColor(0, 0, 0, 14)
                    badge_ring = QColor(0, 0, 0, 24)
                p.fillPath(sc_path, badge_bg)

                ring_path = QPainterPath()
                ring_path.setFillRule(Qt.OddEvenFill)
                ring_path.addRoundedRect(sc_rc, sc_r, sc_r)
                in_rc = sc_rc.adjusted(0.8, 0.8, -0.8, -0.8)
                if in_rc.width() > 2.0 and in_rc.height() > 2.0:
                    ring_path.addRoundedRect(in_rc, max(0.5, sc_r - 0.8), max(0.5, sc_r - 0.8))
                p.fillPath(ring_path, badge_ring)

                p.setPen(QColor("#FFFFFF") if hovered else QColor(muted_hex))
                draw_aligned_text(p, sc_rc, shortcut_txt, Qt.AlignHCenter)

        p.end()


class ColorPalette(QWidget):
    """
    对应 ColorPalette.dll!ColorPalette 二级属性与调色面板（深浅双色自适应 HUD 风格）
    支持：画笔粗细三档切换、工具子模式切换（填充/箭头or直线/画笔or矩形打码/高斯模糊/改水印词）、9 色预设色板 + 自定义取色器。
    """

    colorChanged = pyqtSignal(str)
    widthChanged = pyqtSignal(int)
    fillToggled = pyqtSignal(bool)
    mosaicModeChanged = pyqtSignal(str)
    subToolChanged = pyqtSignal(str)
    watermarkTextChanged = pyqtSignal(str)
    textBackgroundChanged = pyqtSignal(str)

    def __init__(self, palette_colors: List[str], default_color: str = "#ff453a", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.shadow_pad = S(12)
        self.palette_colors = palette_colors
        self.current_color = default_color
        self.current_width = 4
        self.is_filled = False
        self.text_background = "none"
        self.mosaic_mode = "pixelate"
        self.arrow_subtool = "arrow"  # "arrow" | "line"
        self.mosaic_subtool = "mosaic_brush"  # "mosaic_brush" | "mosaic_rect"

        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._size_btns: Dict[int, SizeDotButton] = {}
        self._color_btns: Dict[str, ColorSwatchButton] = {}
        self._pill_font = make_font(12, bold=False)
        self._last_dark: Optional[bool] = None
        self._init_ui()

    def apply_theme(self) -> None:
        dark = is_dark_mode()
        self._last_dark = dark
        self.setStyleSheet(get_adaptive_tooltip_qss())
        for child in self.findChildren(QWidget):
            child.update()
        self.update()

    def showEvent(self, event) -> None:
        if self._last_dark != is_dark_mode():
            self.apply_theme()
        super().showEvent(event)
        animate_window_entrance(self, slide_dy=0, duration_ms=160, spring=False)

    def _init_ui(self) -> None:
        self.apply_theme()
        pad = self.shadow_pad
        root = QVBoxLayout(self)
        root.setContentsMargins(pad + S(8), pad + S(5), pad + S(8), pad + S(5))
        root.setSpacing(S(4))
        layout = QHBoxLayout()
        layout.setSpacing(S(5))
        root.addLayout(layout)

        # 1. 粗细档位按钮 (小 2px / 中 4px / 大 8px)
        for w_val, dot_r, tip in [
            (2, 2.3, "细线条 (2px) | 滚轮可无级调节"),
            (4, 4.0, "中等线条 (4px) | 滚轮可无级调节"),
            (8, 6.2, "粗线条 (8px) | 滚轮可无级调节"),
        ]:
            btn = SizeDotButton(w_val, dot_r, tip, self)
            btn.clicked.connect(lambda checked, val=w_val: self._on_width_selected(val))
            layout.addWidget(btn)
            self._size_btns[w_val] = btn

        self._size_btns[4].setChecked(True)

        # 等宽数字粗细/字号指示器 (100% 纯矢量圆角徽章)
        self.width_badge_lbl = PaletteWidthBadge("4px", self)
        self.width_badge_lbl.setToolTip("当前画笔粗细 / 字号（支持滚轮无级调节）")
        layout.addWidget(self.width_badge_lbl)

        # 2. 子模式特效胶囊按钮 1 & 2（100% 纯矢量特效图标 + 矢量抗锯齿文本）
        self.mode_btn = PalettePillButton("半透填充", icon_name="highlight", parent=self)
        self.mode_btn.clicked.connect(self._on_mode_btn_clicked)
        layout.addWidget(self.mode_btn)

        self.sub_shape_btn = PalettePillButton("矩形框打码", icon_name="rect", parent=self)
        self.sub_shape_btn.clicked.connect(self._on_sub_shape_clicked)
        self.sub_shape_btn.hide()
        layout.addWidget(self.sub_shape_btn)

        self.gap_line = ActionsGapLine(self)
        layout.addWidget(self.gap_line)

        # 3. 预设色卡矩阵
        for hex_code in self.palette_colors:
            cbtn = ColorSwatchButton(hex_code, is_rainbow=False, parent=self)
            cbtn.setToolTip(f"选择颜色 {hex_code.upper()}")
            cbtn.clicked.connect(lambda checked=False, hx=hex_code: self.set_color(hx))
            layout.addWidget(cbtn)
            self._color_btns[hex_code.lower()] = cbtn

        # 4. 彩虹色轮自定义取色按钮
        self.more_btn = ColorSwatchButton(HUD_ACCENT, is_rainbow=True, parent=self)
        self.more_btn.setToolTip("打开调色盘自定义任意颜色...")
        self.more_btn.clicked.connect(self._pick_custom_color)
        layout.addWidget(self.more_btn)

        self._refresh_color_styles()
        self._controls = [layout.itemAt(index).widget() for index in range(layout.count())]
        self._rows = [layout]
        self._packed_controls = None

    def fit_width(self, width):
        root = self.layout()
        margins = root.contentsMargins()
        available = width - margins.left() - margins.right()
        gap = S(5)
        rows = [[]]
        used = 0
        for widget in self._controls:
            if widget.isHidden():
                continue
            if rows[-1] and used + gap + widget.width() > available:
                rows.append([])
                used = 0
            used += widget.width() + (gap if rows[-1] else 0)
            rows[-1].append(widget)
        if rows != self._packed_controls:
            self._packed_controls = rows
            for row in self._rows:
                while row.count():
                    row.takeAt(0)
                root.removeItem(row)
                row.deleteLater()
            self._rows = []
            for widgets in rows:
                row = QHBoxLayout()
                row.setSpacing(gap)
                for widget in widgets:
                    row.addWidget(widget)
                row.addStretch()
                root.addLayout(row)
                self._rows.append(row)
        self.adjustSize()

    def _set_pill_text(self, btn: PalettePillButton, text: str, icon_name: str = "") -> None:
        """设置胶囊按钮纯矢量特效图标与文案，并按实际像素宽度预留安全内边距"""
        btn.set_pill_content(text, icon_name)

    def paintEvent(self, event) -> None:
        if self._last_dark != is_dark_mode():
            self.apply_theme()
        p = QPainter(self)
        pad = float(self.shadow_pad)
        card_rc = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        paint_hud_card(p, card_rc, SF(11.0), shadow=True, alpha=244)

    def configure_for_tool(self, tool_name: str) -> None:
        """根据当前激活的标注工具动态切换子工具栏选项（含纯矢量特效图标）"""
        self.sub_shape_btn.hide()
        is_mosaic = tool_name in ("mosaic_brush", "mosaic_rect")
        for cbtn in self._color_btns.values():
            cbtn.setVisible(not is_mosaic)
        self.more_btn.setVisible(not is_mosaic)
        self.gap_line.setVisible(not is_mosaic)

        if tool_name in ("rect", "ellipse"):
            self.mode_btn.setVisible(True)
            self.mode_btn.setCheckable(True)
            self._set_pill_text(self.mode_btn, "半透填充", icon_name="highlight")
            self.mode_btn.setToolTip("切换空心边框 / 半透明实心填充 (按住 Shift 可画正方/正圆)")
            self.mode_btn.setChecked(self.is_filled)
        elif tool_name in ("arrow", "line"):
            self.mode_btn.setVisible(True)
            self.mode_btn.setCheckable(True)
            self._set_pill_text(self.mode_btn, "直线模式", icon_name="line")
            self.mode_btn.setToolTip("在【流线锥形箭头】与【笔直连接线】之间切换 (按住 Shift 锁定 45° 角)")
            self.mode_btn.setChecked(tool_name == "line")
        elif is_mosaic:
            self.mode_btn.setVisible(True)
            self.mode_btn.setCheckable(True)
            mode_label_map = {
                "pixelate": ("像素马赛克", "pixelate"),
                "blur": ("高斯模糊", "blur"),
                "smart_erase": ("智能擦除", "smart_erase"),
            }
            lbl, ic_name = mode_label_map.get(self.mosaic_mode, ("像素马赛克", "pixelate"))
            self._set_pill_text(self.mode_btn, lbl, icon_name=ic_name)
            self.mode_btn.setToolTip("点击循环切换：【像素马赛克】 -> 【高斯模糊】 -> 【智能擦除 (背景融合无痕抹除)】")
            self.mode_btn.setChecked(self.mosaic_mode in ("blur", "smart_erase"))

            self.sub_shape_btn.setVisible(True)
            self._set_pill_text(self.sub_shape_btn, "矩形框打码", icon_name="rect")
            self.sub_shape_btn.setToolTip("切换【自由画笔涂抹】与【矩形框区域打码】")
            self.sub_shape_btn.setChecked(tool_name == "mosaic_rect")
        elif tool_name == "text":
            self.mode_btn.setVisible(True)
            self.mode_btn.setCheckable(False)
            self.set_text_background(self.text_background)
            self.mode_btn.setToolTip("点击切换：无底色 → 气泡底 → 深色底。气泡使用所选颜色，文字自动适配黑白。")
        elif tool_name == "watermark":
            self.mode_btn.setVisible(True)
            self.mode_btn.setCheckable(False)
            self._set_pill_text(self.mode_btn, "修改水印词...", icon_name="watermark")
            self.mode_btn.setToolTip("设置全图防伪斜向水印文字内容")
        else:
            self.mode_btn.setVisible(False)
        self.adjustSize()
        self.update()

    def set_width_display(self, val: int, suffix: str = "px") -> None:
        """同步更新数值徽章与三档圆点状态"""
        self.current_width = val
        self.width_badge_lbl.setText(f"{val}{suffix}")
        for k, b in self._size_btns.items():
            b.setChecked(k == val)
            b.update()

    def _on_width_selected(self, val: int) -> None:
        self.set_width_display(val)
        self.widthChanged.emit(val)

    def _on_mode_btn_clicked(self, checked: bool) -> None:
        txt = self.mode_btn.text()
        if txt in ("文字无底", "气泡底", "深色底"):
            modes = ('none', 'solid', 'dark')
            self.set_text_background(modes[(modes.index(self.text_background)+1) % len(modes)])
            self.textBackgroundChanged.emit(self.text_background)
        elif txt == "半透填充":
            self.is_filled = checked
            self.fillToggled.emit(checked)
        elif txt == "直线模式":
            self.arrow_subtool = "line" if checked else "arrow"
            self.subToolChanged.emit(self.arrow_subtool)
        elif txt in ("像素马赛克", "高斯模糊", "智能擦除"):
            cycle = ["pixelate", "blur", "smart_erase"]
            idx = (cycle.index(self.mosaic_mode) + 1) % len(cycle) if self.mosaic_mode in cycle else 0
            self.mosaic_mode = cycle[idx]
            mode_label_map = {
                "pixelate": ("像素马赛克", "pixelate"),
                "blur": ("高斯模糊", "blur"),
                "smart_erase": ("智能擦除", "smart_erase"),
            }
            lbl, ic_name = mode_label_map[self.mosaic_mode]
            self._set_pill_text(self.mode_btn, lbl, icon_name=ic_name)
            self.mode_btn.setChecked(self.mosaic_mode in ("blur", "smart_erase"))
            self.adjustSize()
            self.mosaicModeChanged.emit(self.mosaic_mode)
        elif txt == "修改水印词...":
            text, ok = QInputDialog.getText(self.window(), "设置防伪水印文字", "请输入水印内容：")
            if ok and text.strip():
                self.watermarkTextChanged.emit(text.strip())

    def set_text_background(self, mode: str) -> None:
        self.text_background = mode if mode in ('none', 'solid', 'dark') else 'none'
        label = {'none': '文字无底', 'solid': '气泡底', 'dark': '深色底'}[self.text_background]
        self._set_pill_text(self.mode_btn, label, icon_name='callout' if self.text_background == 'solid' else 'highlight')
        self.adjustSize()

    def _on_sub_shape_clicked(self, checked: bool) -> None:
        self.mosaic_subtool = "mosaic_rect" if checked else "mosaic_brush"
        self.subToolChanged.emit(self.mosaic_subtool)

    def set_color(self, hex_code: str) -> None:
        self.current_color = hex_code
        self._refresh_color_styles()
        self.colorChanged.emit(hex_code)

    def _pick_custom_color(self) -> None:
        col = QColorDialog.getColor(QColor(self.current_color), self.window(), "选择标注颜色")
        if col.isValid():
            self.set_color(col.name())

    def _refresh_color_styles(self) -> None:
        curr_low = self.current_color.lower()
        matched_preset = False
        for hx, btn in self._color_btns.items():
            is_sel = hx == curr_low
            if is_sel:
                matched_preset = True
            btn.is_selected = is_sel
            btn.update()
        self.more_btn.is_selected = not matched_preset
        self.more_btn.update()


class ActionsBar(QWidget):
    """
    主悬浮标注动作栏（Apple Sonoma 深浅双色自适应 HUD 架构）
    - 第一组（高频核心标注）：矩形、椭圆、箭头、画笔、荧光笔、文字、序号、马赛克、橡皮擦（低频高亮框/放大镜/水印收纳至更多菜单，同时保留快捷键支持）
    - 第二组（历史控制）：撤销、重做
    - 第三组（高价值捕获与 AI 动作）：长截图、录屏、OCR 识字、翻译 + 更多菜单（表格/公式/扫码/放大镜/水印）
    - 第四组（主次分明终结操作）：贴图胶囊、保存、#0A84FF 主操作「复制」胶囊、关闭
    """

    toolSelected = pyqtSignal(str)
    actionTriggered = pyqtSignal(str)
    barDragged = pyqtSignal(QPoint)

    def __init__(self, parent: Optional[QWidget] = None, compact_mode: bool = False):
        super().__init__(parent)
        self.shadow_pad = S(12)
        self.compact_mode = compact_mode
        self.active_tool: Optional[str] = None
        self.tool_buttons: Dict[str, ToolButton] = {}
        self.advanced_menu: Optional[MacVectorMenu] = None
        self._overflow_buttons = ()
        self._visible_controls = None
        self._last_dark: Optional[bool] = None
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._init_ui()

    def apply_theme(self) -> None:
        dark = is_dark_mode()
        self._last_dark = dark
        self.setStyleSheet(get_adaptive_tooltip_qss())
        if self.advanced_menu is not None:
            self.advanced_menu.update()
        self.update()

    def showEvent(self, event) -> None:
        if self._last_dark != is_dark_mode():
            self.apply_theme()
        super().showEvent(event)
        animate_window_entrance(self, slide_dy=0, duration_ms=165, spring=False)

    def _init_ui(self) -> None:
        self.setStyleSheet(get_adaptive_tooltip_qss())
        pad = self.shadow_pad
        layout = QHBoxLayout(self)
        layout.setContentsMargins(pad + S(7), pad + S(5), pad + S(7), pad + S(5))
        layout.setSpacing(S(3))

        # 左侧拖拽握把
        self.grip = MoveGripHandle(self)
        self.grip.dragged.connect(self.barDragged.emit)
        layout.addWidget(self.grip)

        # 标注工具全集（保持 self.tool_buttons 完整以兼容数字快捷键 1~9 与自动化测试）
        all_drawing_tools = [
            ("rect", "矩形框 (1) | 按住 Shift 画正方形 | 右键自动框选文本范围"),
            ("ellipse", "椭圆框 (2) | 按住 Shift 画正圆"),
            ("arrow", "流线箭头 / 直线 (6) | 双击已画箭头可添加标注文字"),
            ("pencil", "自由画笔 (4)"),
            ("marker", "荧光记号笔 (5) | 右键自动框选文本范围"),
            ("text", "文字输入标注 (8)"),
            ("serial", "自增序号圆章 (9) | 拖拽可带指示箭头"),
            ("mosaic_brush", "马赛克 / 高斯模糊 / 智能擦除 (M)"),
            ("eraser", "橡皮擦 (E) | 或点击图元后按 Delete 删除"),
            # 折叠至「更多」菜单但保持快捷键直达的低频工具：
            ("highlight", "荧光区域高亮框 (3) | 右键自动框选文本范围"),
            ("magnifier", "局部放大镜标注 (7)"),
            ("watermark", "全图防伪斜向水印"),
        ]
        folded_tools = {"highlight", "magnifier", "watermark"}

        for name, tip in all_drawing_tools:
            btn = ToolButton(name, tip, checkable=True, parent=self)
            btn.clicked.connect(lambda checked, t=name: self._on_tool_clicked(t, checked))
            self.tool_buttons[name] = btn
            if name in folded_tools:
                btn.hide()
            else:
                layout.addWidget(btn)

        layout.addWidget(ActionsGapLine(self))

        # 撤销与重做
        for act_name, tip in [("undo", "撤销上一步标注 (Ctrl+Z)"), ("redo", "重做标注 (Ctrl+Y)")]:
            btn = ToolButton(act_name, tip, checkable=False, parent=self)
            btn.clicked.connect(lambda checked=False, a=act_name: self.actionTriggered.emit(a))
            layout.addWidget(btn)

        if not self.compact_mode:
            layout.addWidget(ActionsGapLine(self))
            # 提权展示高价值特色能力：长截图、GIF/MP4 录屏、离线 OCR、翻译
            promoted_actions = [
                ("long_shot", "滚动长截图拼接 | 支持网页鼠标穿透滚轮与自动滚动 (L)"),
                ("record", "屏幕录制 (GIF / MP4) | 支持 30FPS、轨道裁剪与内嵌预览 (R)"),
                ("ocr", "多语种离线 OCR 提取图中文字 (O)"),
                ("translate", "图像/文本双语翻译 | 支持原位图片翻译 (Ctrl+Q)"),
            ]
            for act_name, tip in promoted_actions:
                btn = ToolButton(act_name, tip, checkable=False, parent=self)
                btn.clicked.connect(lambda checked=False, a=act_name: self.actionTriggered.emit(a))
                if act_name in ("ocr", "translate"):
                    # 鼠标移到识字/翻译按钮上就开始后台预热，点下去时少等模型加载；调用时再取模块函数，便于测试替换。
                    btn.hovered.connect(lambda: prewarm_ocr_worker())
                layout.addWidget(btn)

            # 更多高级能力与低频标注收纳菜单（100% 纯矢量 MacVectorMenu）
            self.advanced_menu = MacVectorMenu(parent=self)
            for act_name, label, ic_col in [
                ("table", "表格识别导出 (Excel / Markdown)\tShift+Q", "#30D158"),
                ("latex", "数学公式识别 (LaTeX 源码)\tShift+F", "#BF5AF2"),
                ("barcode", "二维码 / 条形码识别\tShift+B", "#FF9F0A"),
            ]:
                action = self.advanced_menu.add_vector_action(label, act_name, ic_col)
                action.setData(act_name)
                action.triggered.connect(lambda checked=False, a=act_name: self.actionTriggered.emit(a))

            self.advanced_menu.addSeparator()
            for t_name, t_label, t_col in [
                ("magnifier", "局部放大镜标注\t7", "#64D2FF"),
                ("highlight", "荧光区域高亮框\t3", "#FFD60A"),
                ("watermark", "全图防伪斜向水印", "#0A84FF"),
            ]:
                t_act = self.advanced_menu.add_vector_action(t_label, t_name, t_col)
                t_act.setData(t_name)
                t_act.triggered.connect(lambda checked=False, tn=t_name: self.select_tool_programmatically(tn))

        self.more_button = ToolButton("more", "更多标注与截图工具", parent=self)
        self.more_button.setAccessibleName("更多工具")
        self.more_button.clicked.connect(self._open_advanced_menu)
        layout.addWidget(self.more_button)
        self.more_button.setVisible(not self.compact_mode)

        layout.addWidget(ActionsGapLine(self))

        # 终结动作组：贴图 (次主胶囊)、保存、复制 (#0A84FF 主胶囊)、关闭
        if not self.compact_mode:
            pin_btn = ToolButton(
                "pin",
                "贴图到屏幕置顶 (Ctrl+T / P)",
                checkable=False,
                parent=self,
                label_text="贴图",
                variant="pill",
            )
            pin_btn.clicked.connect(lambda checked=False: self.actionTriggered.emit("pin"))
            layout.addWidget(pin_btn)

        self.save_button = ToolButton(
            "save",
            "保存图片 (Ctrl+S) | 保存编码预览与 PDF 选项 (Ctrl+Shift+S)",
            checkable=False,
            parent=self,
        )
        self.save_button.clicked.connect(lambda checked=False: self.actionTriggered.emit("save"))
        layout.addWidget(self.save_button)

        self.copy_button = ToolButton(
            "copy",
            "复制到剪贴板并完成 (Enter / 双击选区)",
            checkable=False,
            parent=self,
            label_text="复制",
            variant="primary",
        )
        self.copy_button.clicked.connect(lambda checked=False: self.actionTriggered.emit("copy"))
        layout.addWidget(self.copy_button)

        self.close_button = ToolButton(
            "close",
            "取消并退出截图 (Esc / 右键)",
            checkable=False,
            parent=self,
            variant="danger",
        )
        self.close_button.clicked.connect(lambda checked=False: self.actionTriggered.emit("close"))
        layout.addWidget(self.close_button)

        self._bar_widgets = tuple(layout.itemAt(index).widget() for index in range(layout.count()))
        self._bar_buttons = {widget.icon_name: widget for widget in self._bar_widgets if isinstance(widget, ToolButton)}
        self._full_width = layout.sizeHint().width()

        self.apply_theme()
        self.adjustSize()

    def fit_width(self, width):
        if width >= self._full_width:
            visible = set(self._bar_widgets)
            if self.compact_mode:
                visible.remove(self.more_button)
            self._overflow_buttons = ()
        else:
            visible = {self.grip, self.more_button, self.save_button, self.copy_button, self.close_button}
            layout = self.layout()
            margins = layout.contentsMargins()
            gap = layout.spacing()
            available = width - margins.left() - margins.right() - sum(widget.width() for widget in visible)
            available -= (len(visible) - 1) * gap
            priority = (self.active_tool, 'ocr', 'pin', 'rect', 'arrow', 'text', 'translate', 'undo', 'redo')
            for name in priority:
                button = self._bar_buttons.get(name)
                if button is not None and button not in visible and button.width() + gap <= available:
                    visible.add(button)
                    available -= button.width() + gap
            self._overflow_buttons = tuple(widget for widget in self._bar_widgets
                                           if isinstance(widget, ToolButton) and widget not in visible)
        if visible != self._visible_controls:
            self._visible_controls = visible
            for widget in self._bar_widgets:
                widget.setVisible(widget in visible)
        self.adjustSize()

    @property
    def drag_cursor_position(self):
        return self.grip._drag_last_global

    def _open_advanced_menu(self) -> None:
        point = self.more_button.mapToGlobal(self.more_button.rect().bottomLeft())
        if not self._overflow_buttons:
            if self.advanced_menu is not None:
                self.advanced_menu.exec_(point)
            return

        menu = MacVectorMenu(parent=self, animate=False)
        for button in self._overflow_buttons:
            title = button.toolTip().split(' | ', 1)[0]
            action = menu.add_vector_action(title, icon_name=button.icon_name,
                                            checkable=button.isCheckable(), checked=button.isChecked())
            action.setEnabled(button.isEnabled())
            action.triggered.connect(button.click)
        if self.advanced_menu is not None:
            menu.addSeparator()
            menu.addActions(self.advanced_menu.actions())
        try:
            menu.exec_(point)
        finally:
            menu.deleteLater()

    def paintEvent(self, event) -> None:
        if self._last_dark != is_dark_mode():
            self.apply_theme()
        p = QPainter(self)
        pad = float(self.shadow_pad)
        card_rc = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        paint_hud_card(p, card_rc, SF(12.0), shadow=True, alpha=244)

    def _on_tool_clicked(self, tool_name: str, checked: bool) -> None:
        if checked:
            self.active_tool = tool_name
            for k, btn in self.tool_buttons.items():
                if k != tool_name:
                    btn.setChecked(False)
                    btn.update()
            self.toolSelected.emit(tool_name)
        else:
            self.active_tool = None
            self.toolSelected.emit("")
        self.update()

    def select_tool_programmatically(self, tool_name: str) -> None:
        if tool_name in self.tool_buttons:
            self.tool_buttons[tool_name].setChecked(True)
            self._on_tool_clicked(tool_name, True)

