"""双圈八方向动作轮盘；绘制和命中共用几何，中心与扇区间隙不会执行动作。
扇区四角为圆角，半径与玻璃材质的几何场共用（wheel_glass.corner_radius）；
扇区边框用「原轮廓 + 内缩轮廓」奇偶填充的环形路径 fillPath 绘制，不用 QPen 描边。
入口增减（例如资源管理器读到选区类型后补上或撤下入口）在原位置淡入淡出，不直接跳变。"""
import math
from PyQt5.QtCore import Qt, QPointF, QRectF, QSize, pyqtSignal, QVariantAnimation, QEasingCurve
from PyQt5.QtGui import QBrush, QColor, QFontMetrics, QGradient, QPainter, QPainterPath, QPen, QPixmap, QLinearGradient
from PyQt5.QtWidgets import QWidget
from actions_bar import paint_vector_icon
from action_registry import DEFAULT_ACTION_SETTINGS
from ui_theme import S, make_font, is_dark_mode
from wheel_glass import corner_radius, fit_corner


def _polar(cx, cy, radius, degrees):
    """Qt 角度（逆时针为正，0° 在 3 点钟方向）上距 (cx, cy) radius 的点。"""
    angle = math.radians(degrees)
    return QPointF(cx + radius * math.cos(angle), cy - radius * math.sin(angle))


def _circle(point, radius):
    return QRectF(point.x() - radius, point.y() - radius, radius * 2, radius * 2)


def wedge_path(center, r0, r1, start, end, rho=0.0, inset=0.0):
    """圆环扇区路径：外弧从 start 顺时针到 end（Qt 角度，start > end），四角按半径 rho 倒圆角。
    inset > 0 时返回整体向内收缩 inset 的轮廓（圆角圆心不变、半径相应减小），与原轮廓组成描边环。"""
    cx, cy = center.x(), center.y()
    rho = fit_corner(rho, r0, r1)
    a0, a1 = r0 + inset, r1 - inset
    path = QPainterPath()
    if a1 - a0 < .01:
        return path
    fillet = rho - inset
    if fillet < 1e-3:
        # 直角（或内缩量不小于圆角半径）：侧边向内平移 inset 后与内外弧相交。
        d1 = math.degrees(math.asin(min(1.0, inset / a1)))
        d0 = math.degrees(math.asin(min(1.0, inset / max(a0, 1e-6))))
        path.moveTo(_polar(cx, cy, a1, start - d1))
        path.arcTo(_circle(center, a1), start - d1, end - start + 2 * d1)
        path.arcTo(_circle(center, a0), end + d0, start - end - 2 * d0)
        path.closeSubpath()
        return path
    # 圆角圆心：外弧一侧距轮盘圆心 r1-rho，内弧一侧距 r0+rho，与侧边都相距 rho。
    d1 = math.degrees(math.asin(rho / (r1 - rho)))
    d0 = math.degrees(math.asin(rho / (r0 + rho)))
    oa, ob, ib, ia = start - d1, end + d1, end + d0, start - d0
    path.moveTo(_polar(cx, cy, a1, oa))
    path.arcTo(_circle(center, a1), oa, ob - oa)
    path.arcTo(_circle(_polar(cx, cy, r1 - rho, ob), fillet), ob, end - 90 - ob)
    path.arcTo(_circle(_polar(cx, cy, r0 + rho, ib), fillet), end - 90, ib - end - 90)
    path.arcTo(_circle(center, a0), ib, ia - ib)
    path.arcTo(_circle(_polar(cx, cy, r0 + rho, ia), fillet), ia + 180, start - ia - 90)
    path.arcTo(_circle(_polar(cx, cy, r1 - rho, oa), fillet), start + 90, oa - start - 90)
    path.closeSubpath()
    return path


class ActionWheel(QWidget):
    activated = pyqtSignal(int)
    selected = pyqtSignal(int)
    pageChanged = pyqtSignal(int, int)
    cancelled = pyqtSignal()
    PAGE_SIZE = 16
    OPEN_MS = 100
    PAGE_MS = 130
    HOVER_MS = 90
    PRESS_MS = 55
    # 入口增减的淡入淡出时长（OutCubic）；Windows 关闭“动画效果”时直接切换。
    CHANGE_MS = 140

    def __init__(self, parent=None):
        super().__init__(parent)
        self.items = []
        self.favorites = []
        self.page = 0
        self.hovered = -1
        self.reveal = 1.0
        self.highlight = 1.0
        self._hover_levels = {}
        self._hover_start = {}
        self._pressed_index = -1
        self._page_pressed = False
        self._page_hovered = False
        self.press = 0.0
        self._background = QPixmap()
        self._background_scaled = QPixmap()
        self._background_size = None
        self.background_gaps = True
        self.background_opacity = 1.0
        self.background_mode = DEFAULT_ACTION_SETTINGS["background_mode"]
        self.glass_style = DEFAULT_ACTION_SETTINGS["glass_style"]
        self._glass = None
        self._glass_brush = None
        self._glass_shadows = ()
        self._glass_shadow_opacity = 0.0
        self._sector_cache_key, self._sector_cache = None, {}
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
        self.press_animation = QVariantAnimation(self)
        self.press_animation.setDuration(self.PRESS_MS)
        self.press_animation.setEasingCurve(QEasingCurve.OutCubic)
        self.press_animation.valueChanged.connect(self._press_changed)
        # 入口增减的过渡：change 从 0 走到 1；_appearing 是新出现的入口 id，
        # _leaving 是正在原位置淡出的入口（旧列表中的绝对索引 → 动作）。
        self.change = 1.0
        self._appearing = frozenset()
        self._leaving = {}
        self.change_animation = QVariantAnimation(self)
        self.change_animation.setDuration(self.CHANGE_MS)
        self.change_animation.setStartValue(0.0)
        self.change_animation.setEndValue(1.0)
        self.change_animation.setEasingCurve(QEasingCurve.OutCubic)
        self.change_animation.valueChanged.connect(self._change_progress)
        self.change_animation.finished.connect(self._change_finished)
        self.setMouseTracking(True)
        self.setMinimumSize(120, 120)

    def _reveal_changed(self, value):
        self.reveal = float(value)
        self.update()

    def set_background(self, path):
        """只在更换图片时读取文件，动画期间复用已缩放的位图。"""
        self._background = QPixmap(str(path)) if path else QPixmap()
        # 面板也可直接传入图片，此时没有设置页替它切换模式。
        if not self._background.isNull():
            self.background_mode = "image"
            self.clear_glass()
        else:
            self.background_mode = DEFAULT_ACTION_SETTINGS["background_mode"]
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
        # 尺寸变化（例如移到另一块屏幕）后快照不再对齐，本次用静态玻璃。
        if self.background_mode != "glass" or self._glass_brush is None or self._glass.size() != self.size():
            return None
        return self._glass_brush

    @staticmethod
    def _static_glass(dark):
        """未取得快照时保留弧面高光。底色不透明，尊重系统透明效果开关。"""
        gradient = QLinearGradient(0, 0, .35, 1)
        gradient.setCoordinateMode(QGradient.ObjectBoundingMode)
        colors = (("#626b7a", "#3c4351", "#282e3a", "#3a414f") if dark else
                  ("#ffffff", "#f0f4fa", "#dce4ef", "#edf2f9"))
        for stop, color in zip((0, .24, .8, 1), colors):
            gradient.setColorAt(stop, QColor(color))
        return QBrush(gradient)

    def _slot_opacity(self, slot):
        """单个扇区的绘制透明度：空槽更淡，忙碌或禁用时整体变淡；入口淡入淡出时随进度过渡。"""
        opacity = self.ring_opacity(slot) * (1 if self.isEnabled() and not self.busy else .45)
        _, shown, _, fading, empty = self._slot_weights(slot)
        return opacity * min(1.0, .28*empty + shown + fading)

    def _slot_weights(self, slot):
        """槽位的叠加权重：(入口, 入口显现度, 淡出中的入口, 淡出度, 空槽占位显现度)。
        没有过渡时入口为 1、占位为 0（空槽反之）；淡入淡出期间三者按进度此消彼长，合计不超过 1。"""
        index = self.page*self.PAGE_SIZE+slot
        action = self.items[index] if index < len(self.items) else None
        shown = 0.0 if action is None else (self.change if action.id in self._appearing else 1.0)
        gone = self._leaving.get(index)
        fading = 0.0 if gone is None else 1.0-self.change
        return action, shown, gone, fading, max(0.0, 1.0-shown-fading)

    def _paint_glass_shadows(self, painter, opacity):
        """投影全部画在玻璃之前（相邻块的投影会互相覆盖到），透明度跟随所在块，并随块的生长淡入。"""
        for slot, tile in enumerate(self._glass_shadows):
            if tile is None:
                continue
            x, y, image = tile
            alpha = opacity if slot >= self.PAGE_SIZE else self._slot_opacity(slot) * self.ring_growth(slot)
            if alpha > 0:
                painter.save()
                painter.setOpacity(alpha * self._glass_shadow_opacity)
                painter.drawImage(x, y, image)
                painter.restore()

    def _highlight_changed(self, value):
        self.highlight = float(value)
        keys = set(self._hover_start)
        if self.hovered >= 0:
            keys.add(self.hovered)
        self._hover_levels = {index: start + ((1.0 if index == self.hovered else 0.0)-start)*self.highlight
                              for index in keys for start in (self._hover_start.get(index, 0.0),)}
        self._hover_levels = {index: level for index, level in self._hover_levels.items() if level > .001}
        self.update()

    def _press_changed(self, value):
        self.press = float(value)
        self.update()

    def _animate_press(self, target):
        self.press_animation.stop()
        if abs(self.press-target) < .001:
            return
        if self.motion_enabled:
            self.press_animation.setStartValue(self.press)
            self.press_animation.setEndValue(float(target))
            self.press_animation.start()
        else:
            self.press = float(target)
        self.update()

    def _reset_material_motion(self):
        self.hover_animation.stop()
        self.press_animation.stop()
        self._hover_levels.clear()
        self._hover_start.clear()
        self.highlight = 0.0
        self._pressed_index, self.press = -1, 0.0

    def hover_amount(self, slot):
        index = self.page*self.PAGE_SIZE + slot
        return self._hover_levels.get(index, self.highlight if index == self.hovered else 0.0)

    def prepare_open(self, page_change=False):
        """首次绘制前准备起始帧，避免先闪出上次结束时的完整轮盘。"""
        self.open_animation.stop()
        self._reset_material_motion()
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
        self._hover_start = dict(self._hover_levels)
        self.highlight = 1.0
        if self.motion_enabled and (self.hovered >= 0 or self._hover_start):
            self.highlight = 0.0
            self.hover_animation.setStartValue(0.0)
            self.hover_animation.setEndValue(1.0)
            self.hover_animation.start()
        else:
            self._hover_levels = {self.hovered: 1.0} if self.hovered >= 0 else {}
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
        self._reset_material_motion()
        self._stop_change()
        self._page_pressed = False
        self._set_page_hover(False)
        super().hideEvent(event)

    def _logical_point(self, point):
        center, _, _ = self.geometry_values()
        return center + (QPointF(point)-center) / self.display_scale()

    def sizeHint(self):
        return QSize(S(500), S(500))

    @property
    def pages(self):
        return max(1, math.ceil(len(self.items) / self.PAGE_SIZE))

    def set_items(self, items, favorites, animate=False):
        """替换入口。animate 为真且轮盘正在显示时，新出现的入口淡入、撤下的入口在原位置淡出；
        Windows 关闭“动画效果”时直接切换。"""
        previous = self.items
        self._stop_change()
        self.items, self.favorites = list(items), list(favorites)
        if animate and self.motion_enabled and self.isVisible():
            self._begin_change(previous)
        self.page = min(self.page, self.pages - 1)
        self.hovered = -1
        self._reset_material_motion()
        self.pageChanged.emit(self.page, self.pages)
        self.update()

    def _begin_change(self, previous):
        """对比新旧入口：新出现的淡入；撤下的入口只在原位置空出或换成新入口时淡出，
        被已有入口顶替的位置直接显示新内容，避免两段文字长时间叠在一起。"""
        before = {a.id for a in previous}
        after = {a.id for a in self.items}
        appearing = frozenset(after - before)
        leaving = {index: action for index, action in enumerate(previous)
                   if action.id not in after
                   and (index >= len(self.items) or self.items[index].id in appearing)}
        if appearing or leaving:
            self._appearing, self._leaving = appearing, leaving
            self.change = 0.0
            self.change_animation.start()

    def _change_progress(self, value):
        self.change = float(value)
        self.update()

    def _change_finished(self):
        self._stop_change()
        self.update()

    def _stop_change(self):
        """结束入口淡入淡出，回到没有过渡的状态（不触发重绘）。"""
        self.change_animation.stop()
        self._appearing, self._leaving = frozenset(), {}
        self.change = 1.0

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

    def sector(self, slot, inset=0.0):
        """扇区路径（四角为圆角）；inset > 0 时返回向内收缩 inset 像素的轮廓，供描边环使用。"""
        center, _, _ = self.geometry_values()
        inner, outer = self.ring_radii(slot)
        if self.background_mode == 'glass':
            start = (slot % 8)*45-22.5
            end = start+45
            _, radius, _ = self.geometry_values()
            half_gap = radius*.014
            state = (self.width(), self.height(), S(8), self.reveal)
            if self._sector_cache_key != state:
                self._sector_cache_key, self._sector_cache = state, {}
            cached = self._sector_cache.get((slot,inset))
            if cached is not None:
                return QPainterPath(cached)
            # 基础轮廓共用固定射线，各退半个间隙；绘制反馈由 visual_sector 处理。
            path = wedge_path(center, inner-half_gap, outer+half_gap, 90-start, 90-end,
                              corner_radius(min(self.width(), self.height()))+half_gap, half_gap+inset)
            self._sector_cache[(slot,inset)] = QPainterPath(path)
            return path
        start = 90 - (slot % 8) * 45 + 21
        return wedge_path(center, inner, outer, start, start - 42,
                          corner_radius(min(self.width(), self.height())), inset)

    def visual_sector(self, slot, inset=0.0, *, hit_test=False):
        """边线沿法线外扩/内收，保持圆弧同心；四角随按下内收，内容不缩放。"""
        if self.background_mode != 'glass' or not self.isEnabled() or self.busy:
            return self.sector(slot, inset)
        index = self.page*self.PAGE_SIZE+slot
        hover = self.hover_amount(slot)
        pressed = self.press if self._pressed_index == index and not hit_test else 0.0
        center, radius, _ = self.geometry_values()
        # 500px 下每条边悬停外扩约 2.5px，按下缩至原轮廓内约 2px。
        # 幅度同时受像素尺寸与间隙约束，快速划过时邻块也不会相碰。
        grow = min(S(3), radius*.010)*hover
        shrink = min(S(2), radius*.008)
        offset = -grow*(1-pressed)+shrink*pressed
        if pressed <= 0 and abs(offset) < .0001:
            return self.sector(slot, inset)
        inner, outer = self.ring_radii(slot)
        half_gap = radius*.014
        start = 90-(slot % 8)*45+22.5
        # 四角只跟随按下状态，不再与悬停外扩叠加一段反向的内收脉冲。
        extra = min(S(9), radius*.0375)*pressed
        return wedge_path(center, inner-half_gap, outer+half_gap, start, start-45,
                          corner_radius(min(self.width(), self.height()))+half_gap+extra,
                          half_gap+inset+offset)

    def sector_ring(self, slot, width):
        """扇区内侧宽 width 像素的描边环：原轮廓 + 内缩轮廓，奇偶填充后用 fillPath 填色。"""
        ring = self.visual_sector(slot)
        ring.addPath(self.visual_sector(slot, width))
        ring.setFillRule(Qt.OddEvenFill)
        return ring

    def slot_point(self, slot):
        center, _, _ = self.geometry_values()
        inner, outer = self.ring_radii(slot)
        angle = math.radians((slot % 8)*45-90)
        radius = (outer + inner) / 2
        return QPointF(center.x()+math.cos(angle)*radius,
                       center.y()+math.sin(angle)*radius).toPoint()

    def index_at(self, point):
        if not self.isEnabled() or self.busy:
            return -1
        point = self._logical_point(point)
        # 扩出的可见边线也能点击；内收期间保留原命中范围，避免边缘按下后失去悬停。
        for slot in range(self.PAGE_SIZE):
            index = self.page * self.PAGE_SIZE + slot
            if (index < len(self.items) and self.ring_opacity(slot) >= .12
                    and (self.sector(slot).contains(QPointF(point))
                         or self.visual_sector(slot, hit_test=True).contains(QPointF(point)))):
                return index
        return -1

    def in_center(self, point):
        point = self._logical_point(point)
        center, _, inner = self.geometry_values()
        return math.hypot(point.x()-center.x(), point.y()-center.y()) < inner-S(5)

    @staticmethod
    def _scaled_font(size, factor, bold=False):
        font = make_font(size, bold)
        font.setPixelSize(max(9, round(font.pixelSize() * factor)))
        return font

    def _page_badge(self, center, radius, factor):
        compact = radius < 34
        font = self._scaled_font(9, factor, True)
        height = max(S(19) * factor, QFontMetrics(font).height() + 2)
        top = center.y() + (max(1.0, radius * .08) if compact else S(2) * factor)
        width = min(radius * 1.6, S(72) * factor)
        rect = QRectF(center.x() - width / 2, top, width, height)
        text = f'{self.page + 1}/{self.pages} ›' if compact else f'第 {self.page + 1}/{self.pages} 页'
        return rect, font, text

    def page_badge_at(self, point):
        if not self.isEnabled() or self.busy or self.pages < 2 or not self.in_center(point):
            return False
        center, outer, inner = self.geometry_values()
        rect, _, _ = self._page_badge(center, inner - S(5), self._content_scale(outer))
        return rect.contains(self._logical_point(point))

    @staticmethod
    def _content_scale(outer):
        return min(1, outer / max(1, S(242)))

    def _set_page_hover(self, hovered):
        if hovered == self._page_hovered:
            return
        self._page_hovered = hovered
        if hovered:
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()
        self.update()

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
        self._set_page_hover(self.page_badge_at(event.pos()))
        index = self.index_at(event.pos())
        if self._pressed_index >= 0 and index != self._pressed_index:
            self._animate_press(0)
        if index != self.hovered:
            self.hovered = index
            self.selected.emit(index)
            self._animate_hover()

    def leaveEvent(self, event):
        self._set_page_hover(False)
        self.hovered = -1
        self.selected.emit(-1)
        self._animate_hover()
        self._animate_press(0)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._page_pressed = self.page_badge_at(event.pos())
            self._pressed_index = self.index_at(event.pos())
            if self._pressed_index >= 0:
                self._animate_press(1)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        pressed_page = False
        if event.button() == Qt.LeftButton:
            self._animate_press(0)
            pressed_page, self._page_pressed = self._page_pressed, False
        if event.button() == Qt.LeftButton and self.isEnabled():
            on_page = self.page_badge_at(event.pos())
            if pressed_page or on_page:
                if pressed_page and on_page:
                    self.turn_page(1)
                return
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

    def _paint_item(self, painter, slot, path, action, active, style):
        """绘制玻璃或图片底色、悬停效果、图标、标题和收藏星标。"""
        dark, fg, surface, border, blue, factor, glass, textured = style
        highlight = self.hover_amount(slot) if active else 0.0
        if glass is not None:
            painter.fillPath(path, glass)
            pressed = self.press if self._pressed_index == self.page*self.PAGE_SIZE+slot else 0.0
            if highlight > 0 or pressed > 0:
                # 复用玻璃纹理；表面透光与边缘高光随悬停增强，按下时收敛并压暗。
                shine = highlight * (1-.7*pressed)
                bounds = path.boundingRect()
                tint = QColor(101, 179, 255) if dark else QColor(0, 113, 227)
                tint.setAlpha(round((30 if dark else 14)*highlight))
                painter.fillPath(path, tint)
                gloss = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
                gloss.setColorAt(0, QColor(255, 255, 255, round(130*shine)))
                gloss.setColorAt(.32+.18*highlight, QColor(235, 248, 255, round(72*shine)))
                gloss.setColorAt(1, QColor(255, 255, 255, 0))
                painter.fillPath(path, gloss)
                if pressed > 0:
                    painter.fillPath(path, QColor(12, 30, 55, round(42*pressed)))
                light = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
                light.setColorAt(0, QColor(255, 255, 255, round(245*shine)))
                light.setColorAt(.5, QColor(215, 240, 255, round(150*shine)))
                light.setColorAt(1, QColor(100, 170, 255, round(85*shine)))
                painter.fillPath(self.sector_ring(slot, 1.3), light)
        else:
            fill = QColor(surface)
            if active:
                target = QColor("#173f64" if dark else "#e2efff")
                fill = QColor(*(round(a+(b-a)*highlight) for a, b in
                                zip(fill.getRgb()[:3], target.getRgb()[:3])))
            if textured:
                fill.setAlpha(210 if active else (180 if dark else 150))
            # 先填充扇区，再沿内侧叠一圈边框环；圆角处不会出现描边溢出或断裂。
            painter.fillPath(path, fill)
            painter.fillPath(self.sector_ring(slot, 1.5 if active else 1), QColor(blue if active else border))
        painter.save()
        # 文字与图标随扇区向外移动，尚未长出的部分不越过扇区边缘。
        painter.setClipPath(path)
        point = self.slot_point(slot)
        icon_size = S(24)*factor*(1 if self.background_mode == 'glass' else (1+.10*highlight if active else 1))
        paint_vector_icon(painter, action.icon, blue,
                          QRectF(point.x()-icon_size/2, point.y()-S(23)*factor, icon_size, icon_size))
        painter.setFont(self._scaled_font(11, factor, True))
        painter.setPen(QColor(fg))
        bounds = (self.sector(slot) if self.background_mode == 'glass' else path).boundingRect()
        half_width = min(point.x() - bounds.left(), bounds.right() - point.x()) - max(1, S(2) * factor)
        width = max(1, min(S(88 if slot < 8 else 112) * factor, 2 * half_width))
        label_height = max(S(22)*factor, painter.fontMetrics().height())
        self._draw_text(painter, QRectF(point.x()-width/2, point.y()+S(7)*factor, width, label_height),
                        Qt.AlignHCenter | Qt.AlignTop, action.title, elide=True)
        if action.id in self.favorites:
            painter.setPen(QColor(blue))
            painter.setFont(self._scaled_font(9, factor))
            painter.drawText(QRectF(point.x()+S(17)*factor, point.y()-S(25)*factor,
                                   S(18)*factor, S(18)*factor), Qt.AlignCenter, "★")
        painter.restore()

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
        factor = self._content_scale(outer)
        opacity = self.display_opacity() * (1 if self.isEnabled() else .45)
        painter.setOpacity(opacity)
        glass = self._active_glass()
        textured = self.background_mode == "image" and not self._background.isNull()
        if glass is not None:
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            self._paint_glass_shadows(painter, opacity)
        elif textured:
            self._paint_background(painter, center, outer)
        else:
            glass = self._static_glass(dark)
        style = (dark, fg, surface, border, blue, factor, glass, textured)
        for slot in range(self.PAGE_SIZE):
            index = self.page*self.PAGE_SIZE+slot
            ring_opacity = self.ring_opacity(slot) * (1 if self.isEnabled() and not self.busy else .45)
            path = self.visual_sector(slot)
            action, shown, gone, fading, empty = self._slot_weights(slot)
            painter.save()
            if empty > 0:
                # 空槽画一块淡淡的占位；入口淡入淡出时，占位与入口按进度此消彼长。
                painter.setOpacity(ring_opacity*.28*empty)
                if glass is not None:
                    painter.fillPath(path, glass)
                else:
                    painter.fillPath(path, QColor(surface))
                    painter.fillPath(self.sector_ring(slot, 1), QColor(border))
            if shown > 0:
                painter.setOpacity(ring_opacity*shown)
                self._paint_item(painter, slot, path, action, index == self.hovered or self.hover_amount(slot) > .001, style)
            if fading > 0:
                # 正在淡出的入口画在最上层，不再显示悬停效果。
                painter.setOpacity(ring_opacity*fading)
                self._paint_item(painter, slot, path, gone, False, style)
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
        self._paint_center_text(painter, center, inner - S(5), factor, dark, fg, muted, blue)

    def _paint_center_text(self, painter, center, radius, factor, dark, fg, muted, blue):
        disc = QPainterPath()
        disc.addEllipse(center, radius, radius)
        painter.setClipPath(disc, Qt.IntersectClip)
        active = self.items[self.hovered] if 0 <= self.hovered < len(self.items) else None
        painter.setPen(QColor(fg))
        painter.setFont(self._scaled_font(12, factor, True))
        title = self.feedback_title or (active.title if active else "快捷轮盘")
        multiple_pages = self.pages > 1
        compact = radius < 34
        badge_info = self._page_badge(center, radius, factor) if multiple_pages else None
        if compact:
            title = self.feedback_title or (active.title if active else "收起")
            height = painter.fontMetrics().height()
            y = center.y() - (radius * .87 if multiple_pages else height / 2)
            box = QRectF(center.x() - radius * .75, y, radius * 1.5, height)
            if badge_info is None or box.bottom() <= badge_info[0].top():
                self._draw_text(painter, box, Qt.AlignCenter, title, elide=True)
        else:
            y = center.y() - S(37 if multiple_pages else 25) * factor
            box = QRectF(center.x() - radius * .86, y, radius * 1.72, S(34 if multiple_pages else 45) * factor)
            self._draw_text(painter, box, Qt.AlignCenter | Qt.TextWordWrap, title)
        if badge_info:
            badge, font, label = badge_info
            pill = QPainterPath()
            pill.addRoundedRect(badge, badge.height() / 2, badge.height() / 2)
            tint = QColor(blue)
            tint.setAlpha((85 if dark else 54) if self._page_hovered and not self.busy else (45 if dark else 24))
            painter.fillPath(pill, tint)
            painter.setFont(font)
            painter.setPen(QColor(blue))
            self._draw_text(painter, badge, Qt.AlignCenter, label, elide=True)
        if compact:
            return
        painter.setPen(QColor(fg if multiple_pages else muted))
        painter.setFont(self._scaled_font(9 if multiple_pages else 10, factor))
        hint = self.feedback_hint or ("滚轮翻页" if multiple_pages else "点击取消")
        help_height = max(S(20)*factor, painter.fontMetrics().height())
        self._draw_text(painter, QRectF(center.x()-radius, center.y()+S(25)*factor, radius*2, help_height),
                        Qt.AlignCenter, hint, elide=True)
