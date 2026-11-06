"""双圈八方向动作轮盘；绘制和命中共用几何，中心与扇区间隙不会执行动作。"""
import math
from PyQt5.QtCore import Qt, QPointF, QRectF, QSize, pyqtSignal, QVariantAnimation, QEasingCurve
from PyQt5.QtGui import QBrush, QColor, QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap
from PyQt5.QtWidgets import QWidget
from actions_bar import paint_vector_icon
from ui_theme import S, make_font, is_dark_mode


class ActionWheel(QWidget):
    activated = pyqtSignal(int)
    selected = pyqtSignal(int)
    pageChanged = pyqtSignal(int, int)
    cancelled = pyqtSignal()
    PAGE_SIZE = 16
    OPEN_MS = 100
    PAGE_MS = 130
    HOVER_MS = 90

    def __init__(self, parent=None):
        super().__init__(parent)
        self.items = []
        self.favorites = []
        self.page = 0
        self.hovered = -1
        self.reveal = 1.0
        self.highlight = 1.0
        self._background = QPixmap()
        self._background_scaled = QPixmap()
        self._background_size = None
        self.background_gaps = True
        self.background_opacity = 1.0
        # 背景模式：solid 纯色 / image 个人图片 / glass 玻璃材质（由面板在弹出前截取背后画面生成）。
        self.background_mode = "solid"
        self.glass_style = "liquid"
        self._glass = None
        self._glass_brush = None
        self._glass_shadows = ()
        self._glass_shadow_opacity = 0.0
        self._ring_cache = {}
        self.motion_enabled = True
        self.busy = False
        self.feedback_title = ""
        self.feedback_hint = ""
        # 跟随 Windows“动画效果”偏好；读取失败时仍可正常使用轮盘。
        try:
            import ctypes
            enabled = ctypes.c_int(1)
            if ctypes.WinDLL("user32").SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
                self.motion_enabled = bool(enabled.value)
        except (AttributeError, OSError):
            pass
        self.open_animation = QVariantAnimation(self)
        # 动画进度保持单调；只让尺寸回弹，透明度使用独立的单调淡入曲线。
        self.open_animation.setEasingCurve(QEasingCurve.Linear)
        self._scale_curve = QEasingCurve(QEasingCurve.OutBack)
        self._opacity_curve = QEasingCurve(QEasingCurve.OutCubic)
        self.open_animation.valueChanged.connect(self._reveal_changed)
        self.hover_animation = QVariantAnimation(self)
        self.hover_animation.setDuration(self.HOVER_MS)
        self.hover_animation.setEasingCurve(QEasingCurve.OutCubic)
        self.hover_animation.valueChanged.connect(self._highlight_changed)
        self.setMouseTracking(True)
        self.setMinimumSize(120, 120)

    def _reveal_changed(self, value):
        self.reveal = float(value)
        self.update()

    def set_background(self, path):
        """只在更换图片时读取文件，动画期间复用已缩放的位图。"""
        self._background = QPixmap(str(path)) if path else QPixmap()
        self._background_scaled = QPixmap()
        self._background_size = None
        self.update()

    def _paint_background(self, painter, center, outer):
        dpr = self.devicePixelRatioF()
        side = max(1, round(outer * 2 * dpr))
        key = (side, dpr)
        if self._background_size != key:
            scaled = self._background.scaled(side, side, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            self._background_scaled = scaled.copy((scaled.width()-side)//2, (scaled.height()-side)//2, side, side)
            self._background_scaled.setDevicePixelRatio(dpr)
            self._background_size = key
        painter.save()
        # 仅降低图片的不透明度，保留文字、图标和卡片本身的绘制透明度。
        painter.setOpacity(painter.opacity() * self.background_opacity)
        # 背景只占据原有块的形状，扇区、双圈和中心之间的间隔保持透明。
        clip = QPainterPath()
        clip.setFillRule(Qt.WindingFill)
        _, _, inner = self.geometry_values()
        clip.addEllipse(center, inner-S(5), inner-S(5))
        for slot in range(self.PAGE_SIZE):
            clip.addPath(self.sector(slot))
        if self.background_gaps:
            painter.setClipPath(clip)
        growth_clip = QPainterPath()
        radius = outer * (.32 + .68 * self.ring_growth(8))
        growth_clip.addEllipse(center, radius, radius)
        painter.setClipPath(growth_clip, Qt.IntersectClip)
        painter.drawPixmap(QRectF(center.x()-outer, center.y()-outer, outer*2, outer*2),
                           self._background_scaled, QRectF(self._background_scaled.rect()))
        painter.restore()

    def set_glass(self, image, shadows=(), shadow_opacity=0.0):
        """设置玻璃材质快照：image 与控件同尺寸；shadows 为 17 项 (x, y, QImage) 分块投影（16 个扇区 + 中心圆）。"""
        valid = image is not None and not image.isNull()
        self._glass = image if valid else None
        self._glass_brush = QBrush(image) if valid else None
        self._glass_shadows = tuple(shadows or ()) if valid else ()
        self._glass_shadow_opacity = float(shadow_opacity)
        self.update()

    def clear_glass(self):
        if self._glass_brush is not None or self._glass_shadows:
            self._glass = self._glass_brush = None
            self._glass_shadows = ()
            self.update()

    def _active_glass(self):
        # 尺寸变化（例如移到另一块屏幕）后快照不再对齐，本次改用纯色。
        if self.background_mode != "glass" or self._glass_brush is None or self._glass.size() != self.size():
            return None
        return self._glass_brush

    def _slot_opacity(self, slot):
        """单个扇区的绘制透明度：空槽更淡，忙碌或禁用时整体变淡。"""
        opacity = self.ring_opacity(slot) * (1 if self.isEnabled() and not self.busy else .45)
        return opacity * (.28 if self.page*self.PAGE_SIZE+slot >= len(self.items) else 1)

    def _paint_glass_shadows(self, painter, opacity):
        """投影全部画在玻璃之前（相邻块的投影会互相覆盖到），透明度跟随所在块，并随块的生长淡入。"""
        for slot, tile in enumerate(self._glass_shadows):
            if tile is None:
                continue
            x, y, image = tile
            alpha = opacity if slot >= self.PAGE_SIZE else self._slot_opacity(slot) * self.ring_growth(slot)
            if alpha > 0:
                painter.setOpacity(alpha * self._glass_shadow_opacity)
                painter.drawImage(x, y, image)

    def _glass_ring(self, slot, path):
        """悬停描边：沿扇区内侧 1.5 像素的环形路径，用 fillPath 填色；展开完成后按尺寸缓存。"""
        grown = self.ring_growth(slot) >= 1
        key = (self.width(), self.height(), slot, S(8))
        ring = self._ring_cache.get(key) if grown else None
        if ring is None:
            stroker = QPainterPathStroker()
            stroker.setWidth(3)
            stroker.setJoinStyle(Qt.MiterJoin)
            ring = stroker.createStroke(path).intersected(path)
            if grown:
                if len(self._ring_cache) >= 4 * self.PAGE_SIZE:
                    self._ring_cache.clear()
                self._ring_cache[key] = ring
        return ring

    def _highlight_changed(self, value):
        self.highlight = float(value)
        self.update()

    def prepare_open(self, page_change=False):
        """首次绘制前准备起始帧，避免先闪出上次结束时的完整轮盘。"""
        self.open_animation.stop()
        self.hover_animation.stop()
        self.reveal = 1.0
        if self.motion_enabled:
            origin = .35 if page_change else 0.0
            self.open_animation.setDuration(self.PAGE_MS if page_change else self.OPEN_MS)
            self.open_animation.setStartValue(origin)
            self.open_animation.setEndValue(1.0)
            self.open_animation.setCurrentTime(0)
            self.reveal = origin
        self.update()

    def start_open(self):
        if self.motion_enabled:
            self.open_animation.start()
        self.update()

    def animate_open(self, page_change=False):
        self.prepare_open(page_change)
        self.start_open()

    def _animate_hover(self):
        self.hover_animation.stop()
        self.highlight = 1.0
        if self.motion_enabled and self.hovered >= 0:
            self.highlight = 0.0
            self.hover_animation.setStartValue(0.0)
            self.hover_animation.setEndValue(1.0)
            self.hover_animation.start()
        self.update()

    def display_scale(self):
        return .94 + .06 * self._scale_curve.valueForProgress(self.reveal)

    def display_opacity(self):
        return .15 + .85 * self._opacity_curve.valueForProgress(self.reveal)

    def ring_growth(self, slot):
        """内外圈按总时长错峰生长；改变速度时保持相同的展开节奏。"""
        delay, duration = (0., .78) if slot < 8 else (.12, .88)
        progress = max(0., min(1., (self.reveal-delay)/duration))
        return self._opacity_curve.valueForProgress(progress)

    def ring_opacity(self, slot):
        return self.display_opacity() * (1 if slot < 8 else self.ring_growth(slot))

    def hideEvent(self, event):
        self.open_animation.stop()
        self.hover_animation.stop()
        super().hideEvent(event)

    def _logical_point(self, point):
        center, _, _ = self.geometry_values()
        return center + (QPointF(point)-center) / self.display_scale()

    def sizeHint(self):
        return QSize(S(500), S(500))

    @property
    def pages(self):
        return max(1, math.ceil(len(self.items) / self.PAGE_SIZE))

    def set_items(self, items, favorites):
        self.items, self.favorites = list(items), list(favorites)
        self.page = min(self.page, self.pages - 1)
        self.hovered = -1
        self.pageChanged.emit(self.page, self.pages)
        self.update()

    def geometry_values(self):
        outer = max(1, min(self.width(), self.height()) / 2 - S(8))
        return QPointF(self.width() / 2, self.height() / 2), outer, outer * .24

    def ring_radii(self, slot):
        _, outer, inner = self.geometry_values()
        split = outer * .59
        gap = outer * .014
        start, end = (inner, split-gap) if slot < 8 else (split+gap, outer)
        seed = .58 if slot < 8 else .22
        return start, start+(end-start)*(seed+(1-seed)*self.ring_growth(slot))

    def sector(self, slot):
        center, _, _ = self.geometry_values()
        inner, outer = self.ring_radii(slot)
        start, span = 90 - (slot % 8) * 45 + 21, -42
        rect = QRectF(center.x()-outer, center.y()-outer, outer*2, outer*2)
        inside = QRectF(center.x()-inner, center.y()-inner, inner*2, inner*2)
        path = QPainterPath()
        path.arcMoveTo(rect, start)
        path.arcTo(rect, start, span)
        path.arcTo(inside, start+span, -span)
        path.closeSubpath()
        return path

    def slot_point(self, slot):
        center, _, _ = self.geometry_values()
        inner, outer = self.ring_radii(slot)
        angle = math.radians((slot % 8) * 45 - 90)
        radius = (outer + inner) / 2
        return QPointF(center.x()+math.cos(angle)*radius,
                       center.y()+math.sin(angle)*radius).toPoint()

    def index_at(self, point):
        if not self.isEnabled() or self.busy:
            return -1
        point = self._logical_point(point)
        for slot in range(self.PAGE_SIZE):
            index = self.page * self.PAGE_SIZE + slot
            if (index < len(self.items) and self.ring_opacity(slot) >= .12
                    and self.sector(slot).contains(QPointF(point))):
                return index
        return -1

    def in_center(self, point):
        point = self._logical_point(point)
        center, _, inner = self.geometry_values()
        return math.hypot(point.x()-center.x(), point.y()-center.y()) < inner-S(5)

    def turn_page(self, step):
        if not self.isEnabled() or self.busy or self.pages < 2:
            return
        self.page = (self.page + step) % self.pages
        self.hovered = -1
        self.selected.emit(-1)
        self.pageChanged.emit(self.page, self.pages)
        self.animate_open(page_change=True)

    def select_index(self, index):
        if 0 <= index < len(self.items):
            self.page = index // self.PAGE_SIZE
            self.pageChanged.emit(self.page, self.pages)
        self.hovered = index
        self._animate_hover()

    def mouseMoveEvent(self, event):
        index = self.index_at(event.pos())
        if index != self.hovered:
            self.hovered = index
            self.selected.emit(index)
            self._animate_hover()

    def leaveEvent(self, event):
        self.hovered = -1
        self.selected.emit(-1)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.isEnabled():
            index = self.index_at(event.pos())
            if index >= 0:
                self.activated.emit(index)
            elif self.in_center(event.pos()):
                self.cancelled.emit()

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta:
            self.turn_page(-1 if delta > 0 else 1)
        event.accept()

    def _draw_text(self, painter, rect, flags, text, elide=False):
        """文字纯矢量直绘，随扇区变换和高分屏缩放保持清晰，不先栅格化为位图。"""
        painter.setRenderHint(QPainter.TextAntialiasing)
        if elide:
            text = painter.fontMetrics().elidedText(text, Qt.ElideRight, max(1, math.ceil(rect.width())))
        painter.drawText(rect, flags, text)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        dark = is_dark_mode()
        fg, muted = ("#f5f5f7", "#aaaab4") if dark else ("#202633", "#747d8c")
        surface, border = ("#292d36", "#3b414d") if dark else ("#f2f5f9", "#e0e6ef")
        blue = "#65b3ff" if dark else "#0071e3"
        center, outer, inner = self.geometry_values()
        painter.translate(center)
        painter.scale(self.display_scale(), self.display_scale())
        painter.translate(-center)
        # 字号与实际可用直径同步，保证高缩放下的小屏窗口仍能容纳轮盘。
        factor = min(1, outer / max(1, S(242)))
        opacity = self.display_opacity() * (1 if self.isEnabled() else .45)
        painter.setOpacity(opacity)
        glass = self._active_glass()
        textured = glass is None and not self._background.isNull()
        if glass is not None:
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            self._paint_glass_shadows(painter, opacity)
        elif textured:
            self._paint_background(painter, center, outer)
        for slot in range(self.PAGE_SIZE):
            index = self.page*self.PAGE_SIZE+slot
            ring_opacity = self.ring_opacity(slot) * (1 if self.isEnabled() and not self.busy else .45)
            if index >= len(self.items):
                painter.setOpacity(ring_opacity*.28)
                if glass is not None:
                    painter.fillPath(self.sector(slot), glass)
                    continue
                painter.setBrush(QColor(surface))
                painter.setPen(QPen(QColor(border), 1))
                painter.drawPath(self.sector(slot))
                continue
            painter.setOpacity(ring_opacity)
            action = self.items[index]
            active = index == self.hovered
            if glass is not None:
                # 玻璃块不描边，边缘由材质自身的高光勾勒；悬停时叠一层淡蓝，并沿内侧描一圈蓝边。
                path = self.sector(slot)
                painter.fillPath(path, glass)
                if active:
                    tint = QColor(101, 179, 255) if dark else QColor(0, 113, 227)
                    tint.setAlpha(round((52 if dark else 34) * self.highlight))
                    painter.fillPath(path, tint)
                    painter.fillPath(self._glass_ring(slot, path), QColor(blue))
            else:
                fill = QColor(surface)
                if active:
                    target = QColor("#173f64" if dark else "#e2efff")
                    fill = QColor(*(round(a+(b-a)*self.highlight) for a, b in
                                    zip(fill.getRgb()[:3], target.getRgb()[:3])))
                if textured:
                    fill.setAlpha(210 if active else (180 if dark else 150))
                painter.setBrush(fill)
                painter.setPen(QPen(QColor(blue if active else border), 1.5 if active else 1))
                painter.drawPath(self.sector(slot))
            painter.save()
            # 文字与图标随扇区向外移动，尚未长出的部分不越过扇区边缘。
            painter.setClipPath(self.sector(slot))
            point = self.slot_point(slot)
            icon_size = S(24)*factor*(1+.10*self.highlight if active else 1)
            paint_vector_icon(painter, action.icon, blue,
                              QRectF(point.x()-icon_size/2, point.y()-S(23)*factor, icon_size, icon_size))
            painter.setFont(make_font(11*factor, True))
            painter.setPen(QColor(fg))
            width = S(88 if slot < 8 else 112)*factor
            self._draw_text(painter, QRectF(point.x()-width/2, point.y()+S(7)*factor, width, S(22)*factor),
                            Qt.AlignHCenter | Qt.AlignTop, action.title, elide=True)
            if action.id in self.favorites:
                painter.setPen(QColor(blue))
                painter.setFont(make_font(9*factor))
                painter.drawText(QRectF(point.x()+S(17)*factor, point.y()-S(25)*factor,
                                       S(18)*factor, S(18)*factor), Qt.AlignCenter, "★")
            painter.restore()
        painter.setOpacity(opacity)
        if glass is not None:
            disc = QPainterPath()
            disc.addEllipse(center, inner-S(5), inner-S(5))
            painter.fillPath(disc, glass)
        else:
            center_fill = QColor("#232731" if dark else "#ffffff")
            if textured:
                center_fill.setAlpha(205 if dark else 180)
            painter.setBrush(center_fill)
            painter.setPen(QPen(QColor(border), 1))
            painter.drawEllipse(center, inner-S(5), inner-S(5))
        active = self.items[self.hovered] if 0 <= self.hovered < len(self.items) else None
        painter.setPen(QColor(fg))
        painter.setFont(make_font(12*factor, True))
        title = self.feedback_title or (active.title if active else "快捷轮盘")
        box = QRectF(center.x()-inner+S(10), center.y()-S(25)*factor, inner*2-S(20), S(45)*factor)
        self._draw_text(painter, box, Qt.AlignCenter | Qt.TextWordWrap, title)
        painter.setPen(QColor(muted))
        painter.setFont(make_font(10*factor))
        self._draw_text(painter, QRectF(center.x()-inner, center.y()+S(25)*factor, inner*2, S(20)*factor),
                        Qt.AlignCenter, self.feedback_hint or "点击取消")
