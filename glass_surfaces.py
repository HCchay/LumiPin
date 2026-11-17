"""通用窗口的矢量液体玻璃外观。

共享左上来光、弧面高光和内沿厚度；正文区保持较高遮蔽度。
不采集桌面、不启动定时刷新，也不修改图片内容；轮盘的快照折射仍由 wheel_glass 负责。
"""
from PyQt5.QtCore import Qt, QRectF, QPointF
from PyQt5.QtGui import QColor, QPainterPath, QLinearGradient, QRadialGradient


def _shape(rect, radius):
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def _ring(rect, radius, inset, width):
    path = QPainterPath()
    path.setFillRule(Qt.OddEvenFill)
    outer = rect.adjusted(inset, inset, -inset, -inset)
    inner = outer.adjusted(width, width, -width, -width)
    if outer.width() > 0 and outer.height() > 0:
        path.addRoundedRect(outer, max(0, radius-inset), max(0, radius-inset))
    if inner.width() > 0 and inner.height() > 0:
        path.addRoundedRect(inner, max(0, radius-inset-width), max(0, radius-inset-width))
    return path


def paint_surface(painter, rect, radius, dark, alpha, scale=1.0):
    """一次主体填充 + 内部高光带；所有细节收在轮廓内，不叠加圆角外沿。"""
    rect = QRectF(rect)
    if rect.width() <= 2 or rect.height() <= 2:
        return
    radius = min(max(0, radius), rect.width()/2, rect.height()/2)
    opacity = max(0, min(255, int(alpha)))
    if opacity == 0:
        return
    # 调用者的透明度仍有效；大窗口正文区与小工具栏使用同一组受控对比度。
    body_alpha = round(opacity * .95)
    edge_alpha = round(opacity * .82)
    base = (34, 38, 47) if dark else (246, 249, 255)
    top = (74, 82, 98) if dark else (255, 255, 255)
    bottom = (22, 25, 33) if dark else (222, 231, 244)
    band = min(.24, max(.008, 9*scale/rect.height()))
    fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    fill.setColorAt(0, QColor(*top, edge_alpha))
    fill.setColorAt(band, QColor(*base, body_alpha))
    fill.setColorAt(.55, QColor(*base, body_alpha))
    fill.setColorAt(1-band, QColor(*base, body_alpha))
    fill.setColorAt(1, QColor(*bottom, edge_alpha))
    painter.save()
    painter.setRenderHint(painter.Antialiasing, True)
    path = _shape(rect, radius)
    painter.fillPath(path, fill)

    # 弧面反光只落在内部，保证外沿仍只有一次抗锯齿覆盖。
    inner = rect.adjusted(.75*scale, .75*scale, -.75*scale, -.75*scale)
    if inner.width() > 2 and inner.height() > 2:
        glow = QRadialGradient(QPointF(rect.left()+rect.width()*.18, rect.top()-rect.height()*.12),
                               max(rect.width()*.85, rect.height()*.8))
        glow.setColorAt(0, QColor(225, 239, 255, round(opacity*(.055 if dark else .09))))
        glow.setColorAt(1, QColor(225, 239, 255, 0))
        painter.fillPath(_shape(inner, max(0, radius-.75*scale)), glow)

    # 厚度带与细亮边分开；无循环描边、无位图缩放、无全屏模糊。
    thickness = QLinearGradient(rect.topLeft(), rect.bottomRight())
    thickness.setColorAt(0, QColor(255, 255, 255, round(opacity*(.17 if dark else .38))))
    thickness.setColorAt(.38, QColor(255, 255, 255, 0))
    thickness.setColorAt(.68, QColor(100, 127, 170, round(opacity*.06)))
    thickness.setColorAt(1, QColor(222, 237, 255, round(opacity*(.10 if dark else .22))))
    painter.fillPath(_ring(rect, radius, .75*scale, min(3.2*scale, radius*.30)), thickness)

    rim = QLinearGradient(rect.topLeft(), rect.bottomRight())
    rim.setColorAt(0, QColor(255, 255, 255, round(opacity*(.72 if dark else .96))))
    rim.setColorAt(.42, QColor(235, 244, 255, round(opacity*.19)))
    rim.setColorAt(.68, QColor(102, 125, 162, round(opacity*.15)))
    rim.setColorAt(1, QColor(255, 255, 255, round(opacity*(.28 if dark else .66))))
    painter.fillPath(_ring(rect, radius, .65*scale, .9*scale), rim)
    painter.restore()


def paint_control(painter, rect, radius, base, border, dark, active=False, enabled=True, scale=1.0):
    """按钮/下拉框的同材质微曲面；蓝色主操作保持原有文字对比度。"""
    rect = QRectF(rect)
    if rect.width() <= 2 or rect.height() <= 2:
        return
    radius = min(max(0, radius), rect.width()/2, rect.height()/2)
    base, border = QColor(base), QColor(border)
    painter.save()
    painter.setRenderHint(painter.Antialiasing, True)
    fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    fill.setColorAt(0, base if active or not enabled else base.lighter(122 if dark else 103))
    fill.setColorAt(.48, base)
    fill.setColorAt(1, base.darker(106) if enabled else base)
    painter.fillPath(_shape(rect, radius), fill)
    painter.fillPath(_ring(rect, radius, .65*scale, .8*scale), border)
    if enabled:
        shine = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        shine.setColorAt(0, QColor(255, 255, 255, 85 if dark else 210))
        shine.setColorAt(.45, QColor(255, 255, 255, 0))
        shine.setColorAt(1, QColor(255, 255, 255, 12 if dark else 45))
        painter.fillPath(_ring(rect, radius, 1.4*scale, .65*scale), shine)
    painter.restore()
