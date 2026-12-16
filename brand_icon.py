# -*- coding: utf-8 -*-
"""LumiPin 自有品牌图形：取景框与轻盈图像页，针对 16~32px 托盘/工作台小尺寸进行整数像素网格对齐（Pixel-Hinted），消除抗锯齿糊边。"""
from functools import lru_cache
from PyQt5.QtCore import Qt, QRect, QRectF, QPointF
from PyQt5.QtGui import QIcon, QPixmap, QPainter, QPen, QColor, QLinearGradient


# 小尺寸 (size <= 32) 手工像素级网格对齐参数: (inset, thickness, arm_len, center_xy, center_wh, radius)
_SMALL_PIXEL_GRID = {
    16: (2, 1, 4, 6, 4, 3.5),
    20: (2, 2, 4, 7, 6, 4.5),
    24: (3, 2, 6, 9, 6, 5.5),
    28: (4, 2, 7, 10, 8, 6.5),
    32: (4, 3, 8, 12, 8, 7.0),
}


def _render_small_pixel_crisp(size: int) -> QPixmap:
    """
    针对 16/20/24/28/32px 托盘与工作台小图标进行 100% 整数像素网格对齐渲染：
    - 外框铺满 (0, 0, size, size) 整数边界，四条直边 0 亚像素发虚；
    - 内部取景框与中心画面关闭直线抗锯齿羽化，全部落在整数像素格上，保留 2~5px 纯净蓝底负空间通道。
    """
    inset, t, arm, c_xy, c_wh, radius = _SMALL_PIXEL_GRID[size]
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)

    # 1. 绘制高对比度流光蓝圆角底板（仅圆角处启用抗锯齿，四条直边严格贴合 0 与 size 整数边界）
    p.setRenderHint(QPainter.Antialiasing, True)
    gradient = QLinearGradient(QPointF(0, 0), QPointF(size, size))
    gradient.setColorAt(0.0, QColor("#3898ff"))
    gradient.setColorAt(1.0, QColor("#0d55d9"))
    p.setPen(Qt.NoPen)
    p.setBrush(gradient)
    p.drawRoundedRect(QRectF(0.0, 0.0, float(size), float(size)), radius, radius)

    # 2. 内部取景框四角与中心方块：关闭抗锯齿，按精确整数像素格填充纯白 (#ffffff)，彻底杜绝半透明灰边粘连
    p.setRenderHint(QPainter.Antialiasing, False)
    p.setBrush(QColor("#ffffff"))

    x0 = inset
    y0 = inset
    x1 = size - inset
    y1 = size - inset

    # 左上角 L 型取景框
    p.drawRect(QRect(x0, y0, arm, t))
    p.drawRect(QRect(x0, y0, t, arm))
    # 右上角 L 型取景框
    p.drawRect(QRect(x1 - arm, y0, arm, t))
    p.drawRect(QRect(x1 - t, y0, t, arm))
    # 左下角 L 型取景框
    p.drawRect(QRect(x0, y1 - t, arm, t))
    p.drawRect(QRect(x0, y1 - arm, t, arm))
    # 右下角 L 型取景框
    p.drawRect(QRect(x1 - arm, y1 - t, arm, t))
    p.drawRect(QRect(x1 - t, y1 - arm, t, arm))

    # 中心聚焦图像块（与四周 L 型取景框之间保持至少 2px 纯蓝无羽化隔离带）
    p.drawRect(QRect(c_xy, c_xy, c_wh, c_wh))

    p.end()
    return pix


def _render_large_vector(size: int) -> QPixmap:
    """针对 40px~1024px 中大尺寸渲染高清矢量取景框与双层图像卡片。"""
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.scale(size / 64.0, size / 64.0)

    gradient = QLinearGradient(QPointF(4, 2), QPointF(60, 62))
    gradient.setColorAt(0.0, QColor("#3898ff"))
    gradient.setColorAt(1.0, QColor("#0d55d9"))
    p.setPen(Qt.NoPen)
    p.setBrush(gradient)
    p.drawRoundedRect(QRectF(2.0, 2.0, 60.0, 60.0), 14.0, 14.0)

    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor("#ffffff"), 4.0, Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin))
    for points in (
        (12, 23, 12, 12, 23, 12),
        (41, 12, 52, 12, 52, 23),
        (52, 41, 52, 52, 41, 52),
        (23, 52, 12, 52, 12, 41),
    ):
        p.drawLine(QPointF(points[0], points[1]), QPointF(points[2], points[3]))
        p.drawLine(QPointF(points[2], points[3]), QPointF(points[4], points[5]))

    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 82))
    p.drawRoundedRect(QRectF(25.0, 25.0, 16.0, 16.0), 3.0, 3.0)
    p.setBrush(QColor("#ffffff"))
    p.drawRoundedRect(QRectF(22.0, 22.0, 16.0, 16.0), 3.0, 3.0)
    p.end()
    return pix


def paint_brand_logo_vector(p: QPainter, rect: QRectF) -> None:
    """
    在目标 QPainter 的浮点矩形 rect 内直接绘制 100% 纯矢量 LumiPin 品牌徽标：
    - 零位图缓存、零重采样模糊；
    - 流光蓝圆角底板 + 四角纯矢量取景框路径 + 中心双层悬浮图像卡片。
    """
    from PyQt5.QtGui import QPainterPath

    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.translate(rect.x(), rect.y())
    sx = rect.width() / 64.0
    sy = rect.height() / 64.0
    p.scale(sx, sy)

    # 1. 流光蓝斜向线性渐变圆角底板
    gradient = QLinearGradient(QPointF(2.0, 2.0), QPointF(62.0, 62.0))
    gradient.setColorAt(0.0, QColor("#3898ff"))
    gradient.setColorAt(1.0, QColor("#0d55d9"))
    bg_path = QPainterPath()
    bg_path.addRoundedRect(QRectF(2.0, 2.0, 60.0, 60.0), 14.5, 14.5)
    p.fillPath(bg_path, gradient)

    # 2. 内侧顶部微光高光环
    rim_path = QPainterPath()
    rim_path.setFillRule(Qt.OddEvenFill)
    rim_path.addRoundedRect(QRectF(2.6, 2.6, 58.8, 58.8), 13.9, 13.9)
    rim_path.addRoundedRect(QRectF(4.4, 4.4, 55.2, 55.2), 12.1, 12.1)
    p.fillPath(rim_path, QColor(255, 255, 255, 48))

    # 3. 四角纯矢量连续取景框路径
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor("#ffffff"), 4.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    brackets = QPainterPath()
    for x1, y1, x2, y2, x3, y3 in (
        (13.0, 23.5, 13.0, 13.0, 23.5, 13.0),
        (40.5, 13.0, 51.0, 13.0, 51.0, 23.5),
        (51.0, 40.5, 51.0, 51.0, 40.5, 51.0),
        (23.5, 51.0, 13.0, 51.0, 13.0, 40.5),
    ):
        brackets.moveTo(x1, y1)
        brackets.lineTo(x2, y2)
        brackets.lineTo(x3, y3)
    p.drawPath(brackets)

    # 4. 中心双层悬浮图像卡片（纯矢量圆角路径）
    back_card = QPainterPath()
    back_card.addRoundedRect(QRectF(25.0, 25.0, 16.5, 16.5), 3.6, 3.6)
    p.fillPath(back_card, QColor(255, 255, 255, 92))

    front_card = QPainterPath()
    front_card.addRoundedRect(QRectF(21.5, 21.5, 16.5, 16.5), 3.6, 3.6)
    p.fillPath(front_card, QColor("#ffffff"))

    p.restore()


@lru_cache(maxsize=1)
def create_brand_icon() -> QIcon:
    icon = QIcon()
    for size in (16, 20, 24, 28, 32, 40, 48, 64, 128, 256, 512, 1024):
        if size in _SMALL_PIXEL_GRID:
            pix = _render_small_pixel_crisp(size)
        else:
            pix = _render_large_vector(size)
        icon.addPixmap(pix)
    return icon


@lru_cache(maxsize=1)
def update_tray_icon() -> QIcon:
    """保留小尺寸的像素对齐，只给托盘图标加上新版本提示。"""
    icon = QIcon()
    for size in (*_SMALL_PIXEL_GRID, 40, 48, 64):
        pix = create_brand_icon().pixmap(size, size)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor('white'), max(1., size / 20)))
        painter.setBrush(QColor('#FF3B30'))
        painter.drawEllipse(QRectF(size * .63, size * .035, size * .33, size * .33))
        painter.end()
        icon.addPixmap(pix)
    return icon

