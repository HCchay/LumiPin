# -*- coding: utf-8 -*-
"""
LumiPin 跨显示器截图遮罩、取色放大镜与长截图组件。
支持窗口吸附、自由选区、跨屏移动和滚动截图预览。
"""

import math
from typing import List, Optional, Tuple
from PyQt5.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QImage,
    QInputMethodEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextOption,
    QWheelEvent,
)
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from actions_bar import ActionsBar, ColorPalette, prewarm_ocr_worker
from annotation_canvas import (AnnotationHistory, AnnotationItem, AnnotationRenderer, apply_shift_constraint, fit_text_annotation,
                               text_annotation_colors, text_annotation_padding, text_annotation_rect, text_callout_path)
from config_manager import ConfigManager
from window_layout import set_dialog_anchor, toolbar_positions
from pro_features import (
    BarcodeDialog,
    HudIconBadge,
    LatexFormulaDialog,
    RecorderPreviewCanvas,
    RecorderVectorButton,
    SavePreviewDialog,
    ScreenRecorderDialog,
    TableRecognizeDialog,
    TranslateDialog,
)
from ui_theme import (
    ACCENT,
    DARK_MUTED,
    DARK_SURFACE,
    DARK_TEXT,
    FS,
    HUD_ACCENT,
    MacToggleSwitch,
    S,
    SF,
    TEXT_MAIN,
    TEXT_SECONDARY,
    get_adaptive_tooltip_qss,
    is_dark_mode,
    make_font,
    paint_dark_hud_card,
    paint_glass_card,
    paint_hud_card,
)
from vision_engine import ImageVisionEngine
from win_utils import (
    WindowSystem,
    UiRegionDetector,
    get_monitor_rect_at,
    grab_screen_rect,
    set_window_virtual_geometry,
)


class LongShotBorderOverlay(QWidget):
    """
    长截图选区镂空穿透指示框（100% 纯矢量渲染）：
    - 绘制在 target_global_rect 外侧，预留充裕矢量阴影呼吸边距，绝不污染采样区内部像素；
    - 开启 Win32 WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE 与 WDA_EXCLUDEFROMCAPTURE，
      鼠标滚轮与点击 100% 穿透到底层网页，且系统 GDI 抓图自动隐身。
    """

    def __init__(self, target_global_rect: QRect, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.target_rect = QRect(target_global_rect)
        self.pad = S(14)
        self.top_badge_h = S(30)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self.outer_geo = QRect(
            self.target_rect.x() - self.pad,
            self.target_rect.y() - self.pad - self.top_badge_h,
            self.target_rect.width() + self.pad * 2,
            self.target_rect.height() + self.pad * 2 + self.top_badge_h,
        )
        self.setGeometry(self.outer_geo)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        hwnd = int(self.winId())
        set_window_virtual_geometry(
            hwnd,
            self.outer_geo.x(),
            self.outer_geo.y(),
            self.outer_geo.width(),
            self.outer_geo.height(),
            topmost=True,
        )
        WindowSystem.set_window_ignore_mouse(hwnd, True)
        WindowSystem.set_window_not_record(hwnd, True)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)

        # 采样区外侧纯矢量奇偶闭合环（避免多层描边在同一亚像素边界重复混色产生锯齿）
        inner_box = QRectF(
            float(self.pad) - 2.0,
            float(self.top_badge_h + self.pad) - 2.0,
            float(self.target_rect.width()) + 4.0,
            float(self.target_rect.height()) + 4.0,
        )
        outer_box = inner_box.adjusted(-2.0, -2.0, 2.0, 2.0)
        halo_box = outer_box.adjusted(-1.5, -1.5, 1.5, 1.5)

        halo_ring = QPainterPath()
        halo_ring.setFillRule(Qt.OddEvenFill)
        halo_ring.addRoundedRect(halo_box, SF(5.5), SF(5.5))
        halo_ring.addRoundedRect(inner_box, SF(2.0), SF(2.0))
        painter.fillPath(halo_ring, QColor(0, 0, 0, 85))

        main_ring = QPainterPath()
        main_ring.setFillRule(Qt.OddEvenFill)
        main_ring.addRoundedRect(outer_box, SF(4.0), SF(4.0))
        main_ring.addRoundedRect(inner_box, SF(2.0), SF(2.0))
        painter.fillPath(main_ring, QColor(HUD_ACCENT))

        # 顶部悬浮胶囊提示（自适应深浅主题纯矢量材质 + 矢量阴影）
        dark = is_dark_mode()
        tip_text = f"长截图采样区  {self.target_rect.width()} × {self.target_rect.height()}  ·  在框内滚动滚轮，或点击「自动滚屏」"
        font = make_font(11, bold=False)
        painter.setFont(font)
        tw = min(self.width() - self.pad * 2, painter.fontMetrics().horizontalAdvance(tip_text) + S(36))
        th = S(26)
        by = max(float(S(6)), inner_box.top() - th - float(S(6)))
        badge_rc = QRectF(inner_box.left(), by, float(tw), float(th))
        paint_hud_card(painter, badge_rc, th * 0.5, shadow=True, alpha=244, dark=dark)
        # 左侧品牌蓝状态圆点
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(HUD_ACCENT if dark else ACCENT))
        painter.drawEllipse(QPointF(badge_rc.left() + S(13), badge_rc.center().y()), SF(3.5), SF(3.5))
        painter.setPen(QColor(DARK_TEXT if dark else TEXT_MAIN))
        painter.drawText(badge_rc.adjusted(S(24), 0, -S(10), 0), Qt.AlignVCenter | Qt.AlignLeft, tip_text)


class LongShotDialog(QDialog):
    """
    纵向滚动长截图控制器与实时预览面板（自适应深浅主题 HUD 风格）
    支持任意显示器（或跨屏区域）的纵向滚动采样、Win32 自动向下滚屏、实时特征拼接与反向滚动自动裁剪。
    """

    finishedLongShot = pyqtSignal(QImage, str)  # (stitched_qimg, action: "pin" | "copy" | "save")

    def __init__(self, target_global_rect: QRect, initial_crop: QImage, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.target_rect = QRect(target_global_rect)
        self.frames: List[QImage] = [initial_crop.copy()]
        self.stitched_qimg: QImage = initial_crop.copy()
        self._drag_offset: Optional[QPoint] = None
        self._unchanged_auto_ticks: int = 0

        # 创建选区外侧穿透指示框
        self.border_overlay = LongShotBorderOverlay(self.target_rect, None)

        self.setWindowTitle("LumiPin (流光贴) · 滚动长截图")
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._shadow_pad = S(10)
        self.resize(S(392) + self._shadow_pad * 2, S(600) + self._shadow_pad * 2)

        # 将面板放置在目标选区外侧（优先右侧，次选左侧，再次选底部/顶部角落）
        mon_geo = get_monitor_rect_at(self.target_rect.center().x(), self.target_rect.center().y(), work_area=True)
        panel_x = self.target_rect.right() + S(14)
        if panel_x + self.width() > mon_geo.right():
            left_cand = self.target_rect.left() - self.width() - S(14)
            if left_cand >= mon_geo.left():
                panel_x = left_cand
            else:
                panel_x = mon_geo.right() - self.width() - S(12)
        panel_y = max(mon_geo.top() + S(20), min(self.target_rect.top(), mon_geo.bottom() - self.height() - S(10)))
        self.move(panel_x, panel_y)

        dark = is_dark_mode()
        txt_main = DARK_TEXT if dark else TEXT_MAIN
        txt_muted = DARK_MUTED if dark else TEXT_SECONDARY
        badge_fg = "#64d2ff" if dark else "#0066CC"
        badge_bg = "rgba(10, 132, 255, 36)" if dark else "rgba(0, 122, 255, 22)"

        self.setStyleSheet(
            get_adaptive_tooltip_qss(dark)
            + f"""
            QLabel {{
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: {FS(12)}px;
                color: {txt_main};
                background: transparent;
            }}
            """
        )

        layout = QVBoxLayout(self)
        sp = self._shadow_pad
        layout.setContentsMargins(sp + S(16), sp + S(14), sp + S(16), sp + S(16))
        layout.setSpacing(S(10))

        # 顶部带纯矢量彩色徽章的标题行（支持按住拖拽移动面板）+ 右上角矢量关闭按钮
        header_row = QHBoxLayout()
        header_row.setSpacing(S(10))
        badge_icon = HudIconBadge("longshot", "#0A84FF", size_px=28, parent=self)
        header_row.addWidget(badge_icon)

        title = QLabel("滚动长截图", self)
        title.setFont(make_font(14, bold=True))
        header_row.addWidget(title, 1)

        close_btn = RecorderVectorButton("", self, icon_name="close", radius=7.0)
        close_btn.setFixedSize(S(28), S(28))
        close_btn.setToolTip("取消长截图 (Esc)")
        close_btn.clicked.connect(self.reject)
        header_row.addWidget(close_btn)
        layout.addLayout(header_row)

        self.info_label = QLabel(
            "在蓝色虚线框内滚动鼠标滚轮即可自动拼接；也可以点「自动滚屏」，让页面自己往下滚。",
            self,
        )
        self.info_label.setWordWrap(True)
        self.info_label.setStyleSheet(f"color: {txt_muted};")
        layout.addWidget(self.info_label)

        self.size_badge = QLabel(
            f"已捕获 1 帧   ·   {self.stitched_qimg.width()} × {self.stitched_qimg.height()} px",
            self,
        )
        self.size_badge.setFont(make_font(12, bold=True, mono=True))
        self.size_badge.setAlignment(Qt.AlignCenter)
        self.size_badge.setFixedHeight(S(32))
        self.size_badge.setStyleSheet(
            f"color: {badge_fg}; background-color: {badge_bg}; border: 1px solid rgba(10, 132, 255, 95); border-radius: {S(8)}px;"
        )
        layout.addWidget(self.size_badge)

        # 实时长图缩略预览区（纯矢量圆角画布，长图在其中居中）
        self.preview_label = RecorderPreviewCanvas("正在捕获长图预览...", self)
        self.preview_label.setMinimumHeight(S(240))
        layout.addWidget(self.preview_label, 1)

        self.auto_crop_chk = MacToggleSwitch("往回滚动时，自动裁掉多出来的部分", self, compact=True, dark=dark)
        self.auto_crop_chk.setChecked(True)
        layout.addWidget(self.auto_crop_chk)

        # 第一行：采集控制（全部纯矢量按钮）
        btn_row1 = QHBoxLayout()
        btn_row1.setSpacing(S(6))

        self.auto_scroll_btn = RecorderVectorButton("自动滚屏", self)
        self.auto_scroll_btn.setCheckable(True)
        self.auto_scroll_btn.setChecked(False)
        self.auto_scroll_btn.setToolTip("自动向选区内的网页或文档发送向下滚轮信号并实时拼接，到底后自动停止")
        self.auto_scroll_btn.clicked.connect(self._toggle_auto_scroll)
        btn_row1.addWidget(self.auto_scroll_btn)

        cap_btn = RecorderVectorButton("立即采样", self)
        cap_btn.setToolTip("手动抓取一帧当前画面并拼接")
        cap_btn.clicked.connect(self.capture_next_frame)
        btn_row1.addWidget(cap_btn)

        trim_btn = RecorderVectorButton("回退一帧", self)
        trim_btn.setToolTip("当长截图滚过头时，一键裁剪掉末尾多余的一帧画面")
        trim_btn.clicked.connect(self.trim_tail_frame)
        btn_row1.addWidget(trim_btn)

        self.auto_btn = RecorderVectorButton("暂停监听", self)
        self.auto_btn.setCheckable(True)
        self.auto_btn.setChecked(False)
        self.auto_btn.setToolTip("暂停后滚动网页不会再自动拼接，方便先调整页面位置")
        self.auto_btn.clicked.connect(self._toggle_auto_timer)
        btn_row1.addWidget(self.auto_btn)
        layout.addLayout(btn_row1)

        # 分割线
        sep = QLabel(self)
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background-color: {'rgba(255, 255, 255, 24)' if dark else 'rgba(0, 0, 0, 18)'};")
        layout.addWidget(sep)

        # 第二行：完成输出（全部纯矢量按钮）
        btn_row2 = QHBoxLayout()
        btn_row2.setSpacing(S(6))
        pin_btn = RecorderVectorButton("贴图", self, icon_name="pin")
        pin_btn.clicked.connect(lambda: self._complete("pin"))
        btn_row2.addWidget(pin_btn)

        save_btn = RecorderVectorButton("保存", self, icon_name="save")
        save_btn.clicked.connect(lambda: self._complete("save"))
        btn_row2.addWidget(save_btn)

        cancel_btn = RecorderVectorButton("取消", self)
        cancel_btn.clicked.connect(self.reject)
        btn_row2.addWidget(cancel_btn)

        copy_btn = RecorderVectorButton("复制完成", self, primary=True, icon_name="copy")
        copy_btn.clicked.connect(lambda: self._complete("copy"))
        btn_row2.addWidget(copy_btn, 1)
        layout.addLayout(btn_row2)

        self._update_preview()

        # 监听手动滚轮采样的定时器 (380ms 高响应采样)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.capture_next_frame)
        self.timer.start(380)

        # 自动向下驱动滚轮的定时器
        self.scroll_timer = QTimer(self)
        self.scroll_timer.timeout.connect(self._perform_auto_scroll_step)

    def _own_hwnds(self) -> set:
        s = {int(self.winId())}
        if self.border_overlay is not None:
            s.add(int(self.border_overlay.winId()))
        return s

    def _restore_target_focus(self) -> None:
        """将焦点交还给采样区中心点底下的浏览器/文档窗口，使鼠标滚轮无需先点击即可直接滚动网页"""
        cx, cy = self.target_rect.center().x(), self.target_rect.center().y()
        WindowSystem.focus_window_at_point(cx, cy, exclude_hwnds=self._own_hwnds())
        WindowSystem.set_window_topmost(int(self.winId()), True)
        if self.border_overlay is not None:
            WindowSystem.set_window_topmost(int(self.border_overlay.winId()), True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        hwnd = int(self.winId())
        # 开启防截屏隐身：即使目标选区是全屏、控制面板压在选区之上，GDI 抓图也会自动穿透面板
        WindowSystem.set_window_not_record(hwnd, True)
        WindowSystem.set_window_no_activate(hwnd, True)
        self.border_overlay.show()
        QTimer.singleShot(0, self._update_preview)
        QTimer.singleShot(50, self._restore_target_focus)

    def closeEvent(self, event) -> None:
        self.timer.stop()
        self.scroll_timer.stop()
        if self.border_overlay is not None:
            self.border_overlay.close()
        super().closeEvent(event)

    def reject(self) -> None:
        self.timer.stop()
        self.scroll_timer.stop()
        if self.border_overlay is not None:
            self.border_overlay.close()
        super().reject()

    def paintEvent(self, event) -> None:
        """自绘自适应深浅主题圆角卡片背景（含柔和投影与 1px 奇偶闭合环描边）"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        p = self._shadow_pad
        card = QRectF(p, p, self.width() - p * 2, self.height() - p * 2)
        paint_hud_card(painter, card, SF(14.0), shadow=True, alpha=244)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and event.pos().y() <= self._shadow_pad + S(52):
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPos() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            self._restore_target_focus()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        """即使用户光标停留在长截图控制面板上滚动滚轮，也自动将滚轮消息转发给采样区内的底层网页"""
        delta = event.angleDelta().y()
        if delta != 0:
            cx, cy = self.target_rect.center().x(), self.target_rect.center().y()
            WindowSystem.send_mouse_wheel_at(
                cx,
                cy,
                delta=delta,
                target_rect=self.target_rect,
                exclude_hwnds=self._own_hwnds(),
            )
            QTimer.singleShot(180, self.capture_next_frame)
            event.accept()
            return
        super().wheelEvent(event)

    def _toggle_auto_scroll(self, checked: bool) -> None:
        if checked:
            self._unchanged_auto_ticks = 0
            self.auto_scroll_btn.setText("停止滚屏")
            if not self.timer.isActive():
                self.timer.start(380)
                self.auto_btn.setChecked(False)
                self.auto_btn.setText("暂停监听")
            # 立即激活底层网页并启动自动滚屏
            self._restore_target_focus()
            self.scroll_timer.start(520)
            self._perform_auto_scroll_step()
        else:
            self.scroll_timer.stop()
            self.auto_scroll_btn.setText("自动滚屏")
            self._restore_target_focus()

    def _perform_auto_scroll_step(self) -> None:
        cx, cy = self.target_rect.center().x(), self.target_rect.center().y()
        prev_h = self.stitched_qimg.height()
        WindowSystem.send_mouse_wheel_at(
            cx,
            cy,
            delta=-260,
            target_rect=self.target_rect,
            exclude_hwnds=self._own_hwnds(),
        )
        QTimer.singleShot(220, lambda: self._after_auto_scroll_capture(prev_h))

    def _after_auto_scroll_capture(self, prev_h: int) -> None:
        if not self.scroll_timer.isActive():
            return
        self.capture_next_frame()
        if self.stitched_qimg.height() <= prev_h:
            self._unchanged_auto_ticks += 1
            if self._unchanged_auto_ticks >= 5:
                self.scroll_timer.stop()
                self.auto_scroll_btn.setChecked(False)
                self.auto_scroll_btn.setText("自动滚屏")
                self.size_badge.setText(
                    f"已到底部 ({len(self.frames)} 帧) · {self.stitched_qimg.width()} × {self.stitched_qimg.height()} px"
                )
        else:
            self._unchanged_auto_ticks = 0

    def _toggle_auto_timer(self, paused: bool) -> None:
        if not paused:
            self.timer.start(380)
            self.auto_btn.setText("暂停监听")
            self._restore_target_focus()
        else:
            self.timer.stop()
            self.auto_btn.setText("恢复监听")
            if self.scroll_timer.isActive():
                self.scroll_timer.stop()
                self.auto_scroll_btn.setChecked(False)
                self.auto_scroll_btn.setText("自动滚屏")

    def trim_tail_frame(self) -> None:
        """长截图回退并裁剪末尾多余帧"""
        if len(self.frames) > 1:
            self.frames.pop()
            self.stitched_qimg = ImageVisionEngine.stitch_vertical_frames(self.frames)
            self.size_badge.setText(
                f"已回退至 {len(self.frames)} 帧   ·   {self.stitched_qimg.width()} × {self.stitched_qimg.height()} px"
            )
            self._update_preview()
        self._restore_target_focus()

    def _is_frame_similar(self, img_a: QImage, img_b: QImage, threshold: float = 14.0) -> bool:
        """快速采样对比两帧画面是否高度一致"""
        if img_a.size() != img_b.size() or img_a.isNull() or img_b.isNull():
            return False
        w, h = img_a.width(), img_a.height()
        diff_sum = 0
        samples = 0
        for y in range(int(h * 0.15), int(h * 0.85), max(4, h // 14)):
            for x in range(int(w * 0.15), int(w * 0.85), max(8, w // 12)):
                ca = img_a.pixelColor(x, y)
                cb = img_b.pixelColor(x, y)
                diff_sum += abs(ca.red() - cb.red()) + abs(ca.green() - cb.green()) + abs(ca.blue() - cb.blue())
                samples += 1
        return (diff_sum / max(1, samples)) < threshold

    def capture_next_frame(self) -> None:
        new_qimg = grab_screen_rect(
            self.target_rect.x(),
            self.target_rect.y(),
            self.target_rect.width(),
            self.target_rect.height(),
        )
        if new_qimg.isNull():
            return

        # 若画面与最后一帧几乎一致（用户尚未滚动），直接跳过，避免无意义的重复计算
        if self.frames and self._is_frame_similar(new_qimg, self.frames[-1], threshold=4.5):
            return

        # 检测用户是否向相反方向回滚到上一帧，自动裁剪掉尾部多余部分
        if self.auto_crop_chk.isChecked() and len(self.frames) >= 2:
            if self._is_frame_similar(new_qimg, self.frames[-2], threshold=13.0):
                self.trim_tail_frame()
                return

        self.frames.append(new_qimg)
        new_stitched = ImageVisionEngine.stitch_vertical_frames(self.frames)
        if new_stitched.height() > self.stitched_qimg.height():
            self.stitched_qimg = new_stitched
            self.size_badge.setText(
                f"已合成 {len(self.frames)} 帧   ·   {self.stitched_qimg.width()} × {self.stitched_qimg.height()} px"
            )
            self._update_preview()
        else:
            self.frames.pop()

    def _update_preview(self) -> None:
        pix = QPixmap.fromImage(self.stitched_qimg)
        avail = self.preview_label.contentsRect().size()
        tw = max(S(120), avail.width() - S(14))
        th = max(S(120), max(avail.height(), S(240)) - S(14))
        scaled = pix.scaled(
            QSize(tw, th), Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self.preview_label.setPixmap(scaled)

    def _complete(self, action: str) -> None:
        self.timer.stop()
        self.scroll_timer.stop()
        if self.border_overlay is not None:
            self.border_overlay.close()
        self.finishedLongShot.emit(self.stitched_qimg, action)
        self.accept()


class InlineTextEdit(QTextEdit):
    """把气泡和文字一起绘制，编辑时覆盖同一区域的截图工具栏。"""
    compositionChanged = pyqtSignal()
    returnPressed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.bubble = QPainterPath()
        self.bubble_color = QColor()
        self._preedit = ""
        self.setAcceptRichText(False)
        self.setFrameShape(self.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.FixedPixelWidth)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)

    def text(self):
        return self.toPlainText()

    def setText(self, value):
        self.setPlainText(value)
        self.moveCursor(self.textCursor().End)

    def insert(self, text):
        self.insertPlainText(text)

    def setCursorPosition(self, position):
        cursor = self.textCursor()
        cursor.setPosition(position)
        self.setTextCursor(cursor)

    def is_composing(self):
        return bool(self._preedit)

    def inputMethodEvent(self, event):
        self._preedit = event.preeditString()
        super().inputMethodEvent(event)
        self.compositionChanged.emit()

    def display_text(self):
        if not self._preedit:
            return self.text()
        # Qt 光标使用 UTF-16 偏移。拼音只参与尺寸计算，不写入标注。
        data = self.text().encode('utf-16-le', 'surrogatepass')
        offset = self.textCursor().position() * 2
        return data[:offset].decode('utf-16-le', 'replace') + self._preedit + data[offset:].decode('utf-16-le', 'replace')

    def cancel_composition(self):
        if self.hasFocus():
            QApplication.inputMethod().reset()
        if self.is_composing():
            self.inputMethodEvent(QInputMethodEvent())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if not event.isAutoRepeat():
                if event.modifiers() & Qt.ShiftModifier and not self.is_composing():
                    self.insertPlainText('\n')
                else:
                    self.returnPressed.emit()
            event.accept()
            return
        if event.key() == Qt.Key_Escape or (
                event.modifiers() & Qt.ControlModifier and event.key() in (Qt.Key_S, Qt.Key_T)):
            event.ignore()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            self.parentWidget().wheelEvent(event)
        else:
            super().wheelEvent(event)
            event.accept()

    def event(self, event):
        # QTextEdit 的 paintEvent 仅覆盖文字视口，尖角和内边距在外层绘制。
        if event.type() == QEvent.Paint and not self.bubble.isEmpty():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.fillPath(self.bubble, self.bubble_color)
            painter.end()
        return super().event(event)


class _InlineHint(QWidget):
    """在文字框上层显示短提示，避免长文本遮住提交失败的原因。"""
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFont(make_font(13, bold=True))
        self.hide()

    def show_near(self, editor, area, text):
        self.resize(self.fontMetrics().horizontalAdvance(text) + S(42), S(38))
        x = editor.center().x() - self.width() // 2
        y = editor.top() - self.height() - S(2)
        if editor.top() - self.height() < area.top():
            y = editor.bottom() + S(2)
        self.move(max(area.left(), min(x, area.right() + 1 - self.width())),
                  max(area.top(), min(y, area.bottom() + 1 - self.height())))
        self.show()
        self.raise_()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self.parentWidget()._draw_hud_pill(painter, self.rect())


class CaptureOverlay(QWidget):
    """
    LumiPin全屏跨显示器截屏与智能框选组件
    工作流阶段：
    - STATE_HOVER (0): 移动鼠标时由 UiRegionDetector 自动高亮窗口/子控件，伴随放大镜取色器；单击直接锁定该窗口，或拖拽自定义框选。
    - STATE_SELECTING (1): 正在拖拽框选新区域（支持直接横跨多块显示器框选）。
    - STATE_LOCKED (2): 选区已确定，展示 8 个控制柄 (可跨显示器自由平移或微调大小) + ActionsBar 悬浮工具栏 + 标注画布。
    """

    captureCompleted = pyqtSignal(QImage, QRect, list, str)
    captureClosed = pyqtSignal()
    # 参数: (base_crop_qimg, global_rect, annotations_list, action: "pin" | "copy" | "save" | "long_shot" | "ocr")

    STATE_HOVER = 0
    STATE_SELECTING = 1
    STATE_LOCKED = 2

    HANDLE_NONE = 0
    HANDLE_TL = 1
    HANDLE_T = 2
    HANDLE_TR = 3
    HANDLE_R = 4
    HANDLE_BR = 5
    HANDLE_B = 6
    HANDLE_BL = 7
    HANDLE_L = 8
    HANDLE_MOVE = 9

    def closeEvent(self, event):
        super().closeEvent(event)
        if event.isAccepted():
            self.captureClosed.emit()

    def __init__(self, full_screen_qimg: QImage, virtual_geometry: QRect, detector: UiRegionDetector, config: ConfigManager, auto_ocr: bool = False, auto_translate: bool = False, auto_reference: bool = False, auto_ai: bool = False):
        super().__init__(None)
        self.full_qimg = full_screen_qimg
        # 预上传为显存 QPixmap，彻底避免每次 paintEvent 将百万像素 QImage 从内存拷往 GPU
        self.full_pixmap = QPixmap.fromImage(full_screen_qimg)
        self.screen_geo = QRect(virtual_geometry)  # 覆盖所有显示器的完整虚拟桌面矩形
        self.detector = detector
        self.config = config
        # 每次截图单独持有用途，取消或并发唤出不会污染下一次普通截图。
        self.auto_ocr = bool(auto_ocr)
        self.auto_action = "ai" if auto_ai else ("reference" if auto_reference else ("translate" if auto_translate else ("ocr" if auto_ocr else "")))
        if self.auto_action in ("ocr", "translate"):
            # 识字/翻译截图：用户框选期间在后台预热 OCR 工作进程，松手后少等模型加载。
            prewarm_ocr_worker()
        self._ocr_submitted = False
        self.dpr = full_screen_qimg.devicePixelRatio() or 1.0

        self.state = self.STATE_HOVER
        self.hover_rect: Optional[QRect] = None
        self.hover_info: str = ""
        self.selection_rect: QRect = QRect()
        self.drag_start_pt: QPoint = QPoint()
        self.drag_origin_rect: QRect = QRect()
        self.active_handle: int = self.HANDLE_NONE
        self.cursor_pos: QPoint = QCursor.pos() - self.screen_geo.topLeft()
        self.color_format: str = self.config.get("Capture.ColorFormat", "HEX")
        self.prefer_top_window: bool = False  # 按 Tab 可切换“精确子控件”与“整个顶层窗口”

        # 标注系统状态
        self.annotations: List[AnnotationItem] = []
        self.annotation_history = AnnotationHistory(self.annotations)
        self.active_item: Optional[AnnotationItem] = None
        self.selected_annotation: Optional[AnnotationItem] = None
        self.moving_annotation: Optional[AnnotationItem] = None
        self._move_original = None
        self.move_annot_last_pt: QPointF = QPointF()

        self.current_tool: str = ""
        self.current_color: str = self.config.get("Mark.DefaultColor", "#d84a2f")
        self.current_width: int = 4
        self.is_filled: bool = False
        self.mosaic_mode: str = "pixelate"
        self.watermark_text: str = self.config.get("Mark.Watermark.Text", "LumiPin 保密水印")

        # 浮动 HUD 提示胶囊 (例如滚轮调粗细提示)
        self._hud_text: str = ""
        self._hud_timer = QTimer(self)
        self._hud_timer.setSingleShot(True)
        self._hud_timer.timeout.connect(self._clear_hud)

        # 选区马赛克/模糊缓存
        self.crop_base_qimg: QImage = QImage()
        self.mosaic_pixel_qimg: Optional[QImage] = None
        self.mosaic_blur_qimg: Optional[QImage] = None
        self._cached_crop_rect: QRect = QRect()

        # 画布内嵌文字输入框 (对应 Text 工具直写体验)
        self.inline_text_edit = InlineTextEdit(self)
        self.inline_text_edit.hide()
        self.inline_hint = _InlineHint(self)
        self.inline_text_edit.returnPressed.connect(self._commit_inline_text)
        # 调色和切换底色也会暂时移走焦点，只有明确的提交操作才结束编辑。
        self.inline_text_edit.compositionChanged.connect(self._layout_inline_text)
        self.inline_text_edit.textChanged.connect(self._layout_inline_text)
        self._text_insert_pt: QPointF = QPointF()

        # 悬浮动作栏与二级调色盘
        self.actions_bar = ActionsBar(self, compact_mode=False)
        self.actions_bar.hide()
        self.actions_bar.toolSelected.connect(self._on_tool_selected)
        self.actions_bar.actionTriggered.connect(self._on_action_triggered)
        self.actions_bar.barDragged.connect(self._on_toolbar_dragged)

        palette_colors = self.config.get("Mark.PaletteColors", ["#d84a2f", "#1890ff", "#52c41a"])
        self.palette_bar = ColorPalette(palette_colors, self.current_color, self)
        self.palette_bar.set_text_background(self.config.get("Mark.TextBackground", "solid"))
        self.palette_bar.hide()
        self.palette_bar.colorChanged.connect(self._on_color_changed)
        self.palette_bar.widthChanged.connect(self._on_width_changed)
        self.palette_bar.fillToggled.connect(self._on_fill_toggled)
        self.palette_bar.mosaicModeChanged.connect(self._on_mosaic_mode_changed)
        self.palette_bar.subToolChanged.connect(self._on_sub_tool_changed)
        self.palette_bar.watermarkTextChanged.connect(self._on_watermark_text_changed)
        self.palette_bar.textBackgroundChanged.connect(self._on_text_background_changed)

        # 全屏无边框置顶窗口初始化（横跨所有显示器）
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setGeometry(self.screen_geo)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.CrossCursor)

        # 初始探测当前光标所在窗口
        self._update_hover_detection(self.cursor_pos)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # 强制使用 Win32 SetWindowPos 将窗口铺满整个多显示器虚拟桌面，防止被系统限制在主显示器
        set_window_virtual_geometry(
            int(self.winId()),
            self.screen_geo.x(),
            self.screen_geo.y(),
            self.screen_geo.width(),
            self.screen_geo.height(),
            topmost=True,
        )

    def show_hud(self, text: str, duration_ms: int = 1000) -> None:
        self._hud_text = text
        self._hud_timer.start(duration_ms)
        if self.inline_text_edit.isVisible():
            editor = self.inline_text_edit.geometry()
            area = self._local_monitor_rect_at(editor.center())
            self.inline_hint.show_near(editor, area if not area.isEmpty() else self.rect(), text)
        self.update()

    def _clear_hud(self) -> None:
        self._hud_text = ""
        self.inline_hint.hide()
        self.update()

    def _local_monitor_rect_at(self, local_pt: QPoint) -> QRect:
        """返回局部坐标点所在的那块物理显示器的局部矩形边界"""
        global_pt = local_pt + self.screen_geo.topLeft()
        mon_global = get_monitor_rect_at(global_pt.x(), global_pt.y(), work_area=False)
        return mon_global.translated(-self.screen_geo.topLeft()).intersected(self.rect())

    def _update_hover_detection(self, local_pt: QPoint) -> None:
        global_pt = local_pt + self.screen_geo.topLeft()
        rect, info = self.detector.get_region_at(
            global_pt.x(), global_pt.y(), prefer_top_window=self.prefer_top_window
        )
        if rect is not None:
            local_rect = rect.translated(-self.screen_geo.topLeft()).intersected(self.rect())
            self.hover_rect = local_rect
            self.hover_info = info
        else:
            self.hover_rect = self._local_monitor_rect_at(local_pt)
            self.hover_info = "当前显示器全屏"

    def _refresh_crop_cache(self, force_mosaic: bool = False) -> None:
        if self.selection_rect.isEmpty():
            return
        if self._cached_crop_rect != self.selection_rect:
            self.crop_base_qimg = self._grab_sub_qimage(self.selection_rect)
            self._cached_crop_rect = QRect(self.selection_rect)
            self.mosaic_pixel_qimg = None
            self.mosaic_blur_qimg = None

        if force_mosaic and self.mosaic_pixel_qimg is None and not self.crop_base_qimg.isNull():
            block_sz = int(self.config.get("Mark.Mosaic.BlockSize", 12))
            self.mosaic_pixel_qimg = ImageVisionEngine.build_mosaic_cache(
                self.crop_base_qimg, block_sz, "pixelate"
            )
            self.mosaic_blur_qimg = ImageVisionEngine.build_mosaic_cache(
                self.crop_base_qimg, block_sz, "blur"
            )

    def _grab_sub_qimage(self, logical_rect: QRect) -> QImage:
        """支持跨屏幕虚拟桌面坐标的无损裁剪"""
        r = logical_rect.normalized().intersected(self.rect())
        px = int(round(r.x() * self.dpr))
        py = int(round(r.y() * self.dpr))
        pw = max(1, int(round(r.width() * self.dpr)))
        ph = max(1, int(round(r.height() * self.dpr)))
        sub = self.full_qimg.copy(px, py, pw, ph)
        sub.setDevicePixelRatio(1.0)
        if sub.width() != r.width() or sub.height() != r.height():
            sub = sub.scaled(r.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        return sub

    def render_final_crop(self) -> QImage:
        """合成选区底图与所有已绘制的标注图元"""
        self._refresh_crop_cache(
            force_mosaic=any(a.tool in ("mosaic_brush", "mosaic_rect") for a in self.annotations)
        )
        out = self.crop_base_qimg.copy()
        if self.annotations or self.active_item:
            p = QPainter(out)
            AnnotationRenderer.render_all(
                p,
                self.annotations,
                self.crop_base_qimg,
                self.mosaic_pixel_qimg,
                self.mosaic_blur_qimg,
                QPointF(0, 0),
                self.active_item,
                selected_item=None,
            )
            p.end()
        return out

    # ================= 核心绘制管线 =================
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # 1. 绘制全屏多显示器抓图底图 (直接绘制预上传的 QPixmap，耗时 < 0.5ms)
        painter.drawPixmap(0, 0, self.full_pixmap)

        # 确定当前高亮/选中的矩形
        active_rect = (
            self.hover_rect
            if self.state == self.STATE_HOVER
            else self.selection_rect.normalized()
        )

        # 2. 绘制选区外半透明暗色遮罩 (使用 4 条无重叠矩形条带替代昂贵的 QPainterPath OddEvenFill)
        mask_color = QColor(8, 12, 20, 122)
        W, H = self.width(), self.height()
        if active_rect and not active_rect.isEmpty():
            ax, ay, aw, ah = active_rect.x(), active_rect.y(), active_rect.width(), active_rect.height()
            ar = ax + aw
            ab = ay + ah
            if ay > 0:
                painter.fillRect(0, 0, W, ay, mask_color)
            if ab < H:
                painter.fillRect(0, ab, W, H - ab, mask_color)
            if ax > 0 and ah > 0:
                painter.fillRect(0, ay, ax, ah, mask_color)
            if ar < W and ah > 0:
                painter.fillRect(ar, ay, W - ar, ah, mask_color)
        else:
            painter.fillRect(0, 0, W, H, mask_color)

        # 3. 绘制选区内的标注图元
        if self.state == self.STATE_LOCKED and active_rect and not active_rect.isEmpty():
            self._refresh_crop_cache(
                force_mosaic=(
                    self.current_tool in ("mosaic_brush", "mosaic_rect")
                    or any(a.tool in ("mosaic_brush", "mosaic_rect") for a in self.annotations)
                )
            )
            painter.save()
            painter.setClipRect(active_rect)
            AnnotationRenderer.render_all(
                painter,
                self.annotations,
                self.crop_base_qimg,
                self.mosaic_pixel_qimg,
                self.mosaic_blur_qimg,
                QPointF(active_rect.topLeft()),
                self.active_item,
                selected_item=self.selected_annotation,
            )
            painter.restore()

        # 4. 绘制选区 Apple 风格锐利双层发丝线边框与 8 个抗锯齿调整控制柄
        if active_rect and not active_rect.isEmpty():
            border_color = QColor(HUD_ACCENT) if self.state != self.STATE_HOVER else QColor("#64d2ff")
            border_w = 1.6 if self.state == self.STATE_HOVER else 1.5
            # 外层 1px 暗场衬线 + 内侧微光与品牌蓝主框，确保在极亮或极暗背景下都锐利清晰
            painter.setPen(QPen(QColor(0, 0, 0, 110), border_w + 1.4))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(active_rect)

            painter.setPen(QPen(QColor(255, 255, 255, 110), border_w + 0.6))
            painter.drawRect(active_rect)

            painter.setPen(QPen(border_color, border_w))
            painter.drawRect(active_rect)

            if self.state == self.STATE_LOCKED:
                self._draw_resize_handles(painter, active_rect, border_color)

            # 5. 绘制选区左上角尺寸与窗口信息胶囊标签
            self._draw_dimension_badge(painter, active_rect)

        # 6. 在 HOVER 或 SELECTING 或调整大小阶段，绘制跟随光标的 CleanShot X 风格放大镜取色器
        if (
            self.config.get("Capture.ShowMagnifier", True)
            and (
                self.state in (self.STATE_HOVER, self.STATE_SELECTING)
                or (self.state == self.STATE_LOCKED and self.active_handle in range(1, 9))
            )
        ):
            self._draw_magnifier_loupe(painter, self.cursor_pos, active_rect)

        # 7. 绘制浮动 HUD 胶囊 (如画笔粗细调节提示)
        if self._hud_text and not self.inline_hint.isVisible() and active_rect and not active_rect.isEmpty():
            self._draw_hud_pill(painter, active_rect)

    def _draw_resize_handles(self, painter: QPainter, rect: QRect, color: QColor) -> None:
        painter.save()
        r = SF(4.4)
        for _, pt in self._get_handle_points(rect):
            # Apple / CleanShot X 精致白芯蓝环控制柄 + 柔和环境微阴影
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 95))
            painter.drawEllipse(QPointF(pt.x(), pt.y() + 1.0), r + 1.0, r + 1.0)

            painter.setPen(QPen(color, 1.7))
            painter.setBrush(QBrush(QColor("#ffffff")))
            painter.drawEllipse(QPointF(pt), r, r)
        painter.restore()

    def _get_handle_points(self, rect: QRect) -> List[Tuple[int, QPoint]]:
        l, t, r, b = rect.left(), rect.top(), rect.right(), rect.bottom()
        cx, cy = rect.center().x(), rect.center().y()
        return [
            (self.HANDLE_TL, QPoint(l, t)),
            (self.HANDLE_T, QPoint(cx, t)),
            (self.HANDLE_TR, QPoint(r, t)),
            (self.HANDLE_R, QPoint(r, cy)),
            (self.HANDLE_BR, QPoint(r, b)),
            (self.HANDLE_B, QPoint(cx, b)),
            (self.HANDLE_BL, QPoint(l, b)),
            (self.HANDLE_L, QPoint(l, cy)),
        ]

    def _draw_dimension_badge(self, painter: QPainter, rect: QRect) -> None:
        painter.save()
        dark = is_dark_mode()
        w, h = rect.width(), rect.height()
        size_part = f"{w} × {h}"
        extra_part = ""
        if self.state == self.STATE_HOVER and self.hover_info:
            info_short = self.hover_info[:28] + ("..." if len(self.hover_info) > 28 else "")
            extra_part = f"{info_short}   Tab 切换层级"
        elif self.state == self.STATE_LOCKED:
            extra_part = "可拖拽平移  ·  双击复制"
        if self.auto_action:
            verb = {"translate":"翻译", "reference":"加入画布", "ai":"问 AI"}.get(self.auto_action, "识字")
            extra_part = {self.STATE_SELECTING: f"松开自动{verb} · Esc 取消",
                          self.STATE_LOCKED: f"Enter {verb} · Esc 取消"}.get(self.state, f"框选{verb} · Esc 取消")

        font_size = make_font(12, bold=True, mono=True)
        font_extra = make_font(11, bold=False, mono=False)

        painter.setFont(font_size)
        w_size = painter.fontMetrics().horizontalAdvance(size_part)

        w_extra = 0
        if extra_part:
            painter.setFont(font_extra)
            w_extra = painter.fontMetrics().horizontalAdvance(extra_part)

        pad_x = S(12)
        sep_gap = S(18) if extra_part else 0
        tw = w_size + w_extra + pad_x * 2 + sep_gap
        th = S(26)

        bx = max(S(8), min(rect.left(), self.width() - tw - S(8)))
        by = rect.top() - th - S(8)
        if by < S(8):
            by = rect.top() + S(8)

        badge_rc = QRectF(bx, by, tw, th)
        paint_hud_card(painter, badge_rc, th * 0.5, shadow=True, alpha=240, dark=dark)

        # 绘制等宽尺寸文本
        painter.setFont(font_size)
        painter.setPen(QColor("#F5F5F7" if dark else "#1D1D1F"))
        painter.drawText(
            QRectF(bx + pad_x, by, w_size + S(4), th),
            Qt.AlignLeft | Qt.AlignVCenter,
            size_part,
        )

        # 绘制 1px 分割竖线与辅助提示文本
        if extra_part:
            sep_x = bx + pad_x + w_size + sep_gap * 0.5
            painter.setPen(QPen(QColor(255, 255, 255, 38) if dark else QColor(0, 0, 0, 28), 1.0))
            painter.drawLine(QPointF(sep_x, by + S(6)), QPointF(sep_x, by + th - S(6)))

            painter.setFont(font_extra)
            painter.setPen(QColor(DARK_MUTED if dark else TEXT_SECONDARY))
            painter.drawText(
                QRectF(bx + pad_x + w_size + sep_gap, by, w_extra + S(6), th),
                Qt.AlignLeft | Qt.AlignVCenter,
                extra_part,
            )
        painter.restore()

    def _draw_hud_pill(self, painter: QPainter, active_rect: QRect) -> None:
        painter.save()
        dark = is_dark_mode()
        font = make_font(13, bold=True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(self._hud_text) + S(28)
        th = S(32)
        cx = active_rect.center().x()
        cy = active_rect.center().y()
        rc = QRectF(cx - tw * 0.5, cy - th * 0.5, tw, th)
        paint_hud_card(painter, rc, th * 0.5, shadow=True, alpha=244, dark=dark)
        painter.setPen(QColor("#F5F5F7" if dark else "#1D1D1F"))
        painter.drawText(rc, Qt.AlignCenter, self._hud_text)
        painter.restore()

    def _get_pixel_color_at(self, local_pt: QPoint) -> QColor:
        px = max(0, min(self.full_qimg.width() - 1, int(round(local_pt.x() * self.dpr))))
        py = max(0, min(self.full_qimg.height() - 1, int(round(local_pt.y() * self.dpr))))
        return self.full_qimg.pixelColor(px, py)

    def _format_color_str(self, c: QColor) -> str:
        if self.color_format == "RGB":
            return f"RGB({c.red()}, {c.green()}, {c.blue()})"
        return c.name().upper()

    def _draw_magnifier_loupe(self, painter: QPainter, pos: QPoint, active_rect: Optional[QRect]) -> None:
        """
        CleanShot X / macOS 风格紧凑圆角像素镜片 + 自适应深浅主题悬浮胶囊信息栏：
        - 上部：15×11 超椭圆像素放大镜片（带双层高光金属镜圈与中心像素准星）
        - 下部：独立分离 6px 的 HUD 胶囊栏（圆角色块 + #HEX/RGB + 坐标 + 极简按键提示）
        """
        painter.save()
        dark = is_dark_mode()
        loupe_w = S(186)
        lens_h = S(118)
        gap_h = S(6)
        pill_h = S(54)
        total_h = lens_h + gap_h + pill_h

        # 获取当前光标所在物理显示器的边界，防止放大镜被双屏中间接缝切断
        mon_rc = self._local_monitor_rect_at(pos)

        lx = pos.x() + S(22)
        ly = pos.y() + S(24)
        if lx + loupe_w + S(12) > mon_rc.right():
            lx = pos.x() - loupe_w - S(22)
        if ly + total_h + S(12) > mon_rc.bottom():
            ly = pos.y() - total_h - S(22)

        lens_rect = QRectF(lx, ly, loupe_w, lens_h)
        lens_r = SF(16.0)

        # 1. 绘制上部超椭圆像素放大镜片阴影与镜面裁剪
        paint_dark_hud_card(painter, lens_rect, lens_r, shadow=True, alpha=248)

        cols, rows = 15, 11
        cell_w = loupe_w / cols
        cell_h = lens_h / rows

        painter.save()
        clip = QPainterPath()
        clip.addRoundedRect(lens_rect.adjusted(1.0, 1.0, -1.0, -1.0), lens_r - 1.0, lens_r - 1.0)
        painter.setClipPath(clip)

        half_c = cols // 2
        half_r = rows // 2
        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        painter.fillRect(lens_rect, QColor("#09090b"))
        src_x = int(round((pos.x() - half_c) * self.dpr))
        src_y = int(round((pos.y() - half_r) * self.dpr))
        src_w = int(round(cols * self.dpr))
        src_h = int(round(rows * self.dpr))
        painter.drawPixmap(lens_rect, self.full_pixmap, QRectF(src_x, src_y, src_w, src_h))
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # 细微像素网格线
        painter.setPen(QPen(QColor(255, 255, 255, 22), 0.5))
        for r in range(1, rows):
            y_line = ly + r * cell_h
            painter.drawLine(QPointF(lx, y_line), QPointF(lx + loupe_w, y_line))
        for c in range(1, cols):
            x_line = lx + c * cell_w
            painter.drawLine(QPointF(x_line, ly), QPointF(x_line, ly + lens_h))

        # 中心十字柔和导引带与中心像素双环取景框
        cx_cell = lx + half_c * cell_w
        cy_cell = ly + half_r * cell_h
        painter.fillRect(QRectF(cx_cell, ly, cell_w, lens_h), QColor(10, 132, 255, 24))
        painter.fillRect(QRectF(lx, cy_cell, loupe_w, cell_h), QColor(10, 132, 255, 24))

        painter.setPen(QPen(QColor(0, 0, 0, 190), 2.2))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(QRectF(cx_cell - 0.5, cy_cell - 0.5, cell_w + 1.0, cell_h + 1.0), 1.5, 1.5)
        painter.setPen(QPen(QColor("#ffffff"), 1.4))
        painter.drawRoundedRect(QRectF(cx_cell, cy_cell, cell_w, cell_h), 1.2, 1.2)
        painter.restore()

        # 镜片双层高光金属边缘
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(0, 0, 0, 180), 1.2))
        painter.drawRoundedRect(lens_rect, lens_r, lens_r)
        painter.setPen(QPen(QColor(255, 255, 255, 68), 1.0))
        painter.drawRoundedRect(lens_rect.adjusted(1.0, 1.0, -1.0, -1.0), lens_r - 1.0, lens_r - 1.0)

        # 2. 绘制下部独立悬浮的自适应深浅主题胶囊信息栏
        pill_rect = QRectF(lx, ly + lens_h + gap_h, loupe_w, pill_h)
        paint_hud_card(painter, pill_rect, SF(12.0), shadow=True, alpha=244, dark=dark)

        center_color = self._get_pixel_color_at(pos)
        global_pt = pos + self.screen_geo.topLeft()
        color_str = self._format_color_str(center_color)

        pad_l = S(10)
        row1_y = pill_rect.top() + S(7)
        swatch_sz = S(15)
        swatch_rc = QRectF(lx + pad_l, row1_y + S(2), swatch_sz, swatch_sz)
        painter.setPen(QPen(QColor(255, 255, 255, 95) if dark else QColor(0, 0, 0, 48), 1.0))
        painter.setBrush(center_color)
        painter.drawRoundedRect(swatch_rc, SF(4.0), SF(4.0))

        font_mono_md = make_font(11, bold=True, mono=True)
        painter.setFont(font_mono_md)
        painter.setPen(QColor("#F5F5F7" if dark else "#1D1D1F"))
        painter.drawText(
            QRectF(lx + pad_l + swatch_sz + S(7), row1_y, S(92), S(19)),
            Qt.AlignLeft | Qt.AlignVCenter,
            color_str,
        )

        font_coord = make_font(10, bold=False, mono=True)
        painter.setFont(font_coord)
        painter.setPen(QColor(DARK_MUTED if dark else TEXT_SECONDARY))
        coord_str = f"{global_pt.x()}, {global_pt.y()}"
        painter.drawText(
            QRectF(lx + pad_l, row1_y, loupe_w - pad_l * 2, S(19)),
            Qt.AlignRight | Qt.AlignVCenter,
            coord_str,
        )

        # 第二行：极简键帽提示
        row2_y = pill_rect.top() + S(30)
        font_tip = make_font(10, bold=False, mono=False)
        painter.setFont(font_tip)
        fm_tip = painter.fontMetrics()

        pill1_txt = "C 复制色号"
        pill2_txt = "Shift 切换"
        p1_w = fm_tip.horizontalAdvance(pill1_txt) + S(12)
        p2_w = fm_tip.horizontalAdvance(pill2_txt) + S(12)
        kh = S(18)

        p1_rc = QRectF(lx + pad_l, row2_y, p1_w, kh)
        p2_rc = QRectF(lx + pad_l + p1_w + S(6), row2_y, p2_w, kh)

        for prc, ptxt in ((p1_rc, pill1_txt), (p2_rc, pill2_txt)):
            painter.setPen(QPen(QColor(255, 255, 255, 26) if dark else QColor(0, 0, 0, 22), 1.0))
            painter.setBrush(QColor(DARK_SURFACE if dark else "#E8E8ED"))
            painter.drawRoundedRect(prc, SF(4.5), SF(4.5))
            painter.setPen(QColor(DARK_MUTED if dark else TEXT_SECONDARY))
            painter.drawText(prc, Qt.AlignCenter, ptxt)

        painter.restore()

    # ================= 鼠标、滚轮与键盘交互 =================
    def _hit_test_handle(self, pos: QPoint) -> int:
        if self.selection_rect.isEmpty():
            return self.HANDLE_NONE
        for h_id, h_pt in self._get_handle_points(self.selection_rect):
            if math.hypot(pos.x() - h_pt.x(), pos.y() - h_pt.y()) <= 9.0:
                return h_id
        if self.selection_rect.contains(pos):
            return self.HANDLE_MOVE
        return self.HANDLE_NONE

    def _update_cursor_for_handle(self, handle: int) -> None:
        cursor_map = {
            self.HANDLE_TL: Qt.SizeFDiagCursor,
            self.HANDLE_BR: Qt.SizeFDiagCursor,
            self.HANDLE_TR: Qt.SizeBDiagCursor,
            self.HANDLE_BL: Qt.SizeBDiagCursor,
            self.HANDLE_T: Qt.SizeVerCursor,
            self.HANDLE_B: Qt.SizeVerCursor,
            self.HANDLE_L: Qt.SizeHorCursor,
            self.HANDLE_R: Qt.SizeHorCursor,
            self.HANDLE_MOVE: Qt.SizeAllCursor,
        }
        if self.current_tool:
            self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(cursor_map.get(handle, Qt.CrossCursor))

    def wheelEvent(self, event: QWheelEvent) -> None:
        """在选区锁定阶段滚动滚轮：无级调节当前标注画笔/线条粗细 (1px ~ 24px)"""
        if self.state == self.STATE_LOCKED:
            delta = event.angleDelta().y()
            if delta != 0:
                step = 1 if delta > 0 else -1
                self.current_width = max(1, min(24, self.current_width + step))
                self._on_width_changed(self.current_width)
                self.palette_bar.set_width_display(self.current_width)
                self.show_hud(f"字号 {self._inline_font_size()} pt" if self.inline_text_edit.isVisible()
                              else f"线条粗细: {self.current_width} px", 850)
                self.update()
                event.accept()
                return
        super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self._commit_inline_text():
            event.accept()
            return

        if event.button() == Qt.RightButton:
            # 右键逻辑：若正在标注或有选中图元则先取消工具，若在 LOCKED 状态则重选区域；若在 HOVER 状态则退出截屏
            if self.state == self.STATE_LOCKED:
                self._finish_annotation_move()
                if self.current_tool:
                    self.actions_bar._on_tool_clicked(self.current_tool, False)
                    if self.current_tool in self.actions_bar.tool_buttons:
                        self.actions_bar.tool_buttons[self.current_tool].setChecked(False)
                    self.current_tool = ""
                    self.palette_bar.hide()
                    self.update()
                    return
                self.annotation_history.clear()
                self.selected_annotation = None
                self.actions_bar.hide()
                self.palette_bar.hide()
                self.state = self.STATE_HOVER
                self._update_hover_detection(event.pos())
                self.update()
            else:
                self.close()
            return

        if event.button() != Qt.LeftButton:
            return

        pos = event.pos()
        self.cursor_pos = pos

        if self.state == self.STATE_HOVER:
            self.state = self.STATE_SELECTING
            self.drag_start_pt = pos
            self.selection_rect = QRect(pos, pos)
            self.update()
            return

        if self.state == self.STATE_LOCKED:
            # 1. 先检查是否点中已存在的标注图元（支持选中、拖拽移动或按 Delete 删除）
            if self.selection_rect.contains(pos) and self.current_tool != "eraser":
                local_annot_pt = QPointF(pos - self.selection_rect.topLeft())
                for item in reversed(self.annotations):
                    if item.hit_test(local_annot_pt):
                        self.selected_annotation = item
                        if not self.current_tool:
                            self.moving_annotation = item
                            self._move_original = item.clone()
                            self.move_annot_last_pt = local_annot_pt
                            self.setCursor(Qt.SizeAllCursor)
                            self.update()
                            return
                        break
                else:
                    self.selected_annotation = None

            # 2. 如果已激活标注工具且点击在选区内部 -> 开始绘制新标注
            if self.current_tool and self.selection_rect.contains(pos):
                local_annot_pt = QPointF(pos - self.selection_rect.topLeft())
                self._start_drawing_annotation(local_annot_pt)
                return

            # 3. 检查是否命中 8 个控制柄或选区内部跨屏平移
            h = self._hit_test_handle(pos)
            if h != self.HANDLE_NONE:
                self.active_handle = h
                self.drag_start_pt = pos
                self.drag_origin_rect = QRect(self.selection_rect)
                self.actions_bar.hide()
                self.palette_bar.hide()
            elif not self.current_tool:
                # 在选区外空白处重新拖拽新选区
                self.state = self.STATE_SELECTING
                self.drag_start_pt = pos
                self.selection_rect = QRect(pos, pos)
                self.annotation_history.clear()
                self.selected_annotation = None
                self.actions_bar.hide()
                self.palette_bar.hide()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.pos()
        self.cursor_pos = pos

        if self.state == self.STATE_HOVER:
            self._update_hover_detection(pos)
            self.update()
            return

        if self.state == self.STATE_SELECTING:
            if event.modifiers() & Qt.ShiftModifier:
                # 按住 Shift 框选正方形截图区
                end_ptf = apply_shift_constraint("rect", QPointF(self.drag_start_pt), QPointF(pos))
                self.selection_rect = QRect(self.drag_start_pt, end_ptf.toPoint()).normalized()
            else:
                self.selection_rect = QRect(self.drag_start_pt, pos).normalized()
            self.update()
            return

        if self.state == self.STATE_LOCKED:
            # 正在绘制新标注图元
            if self.active_item is not None:
                local_pt = QPointF(
                    max(0, min(self.selection_rect.width(), pos.x() - self.selection_rect.left())),
                    max(0, min(self.selection_rect.height(), pos.y() - self.selection_rect.top())),
                )
                if event.modifiers() & Qt.ShiftModifier:
                    local_pt = apply_shift_constraint(self.active_item.tool, self.active_item.start, local_pt)
                self._update_drawing_annotation(local_pt)
                return

            # 正在拖拽已有标注图元
            if self.moving_annotation is not None:
                local_pt = QPointF(pos - self.selection_rect.topLeft())
                dx = local_pt.x() - self.move_annot_last_pt.x()
                dy = local_pt.y() - self.move_annot_last_pt.y()
                self.moving_annotation.translate(dx, dy)
                self.move_annot_last_pt = local_pt
                self.update()
                return

            # 正在拖拽选区 8 个控制柄或跨显示器平移选区
            if self.active_handle != self.HANDLE_NONE:
                dx = pos.x() - self.drag_start_pt.x()
                dy = pos.y() - self.drag_start_pt.y()
                r = QRect(self.drag_origin_rect)

                if self.active_handle == self.HANDLE_MOVE:
                    r.translate(dx, dy)
                    # 允许在完整的多显示器虚拟桌面 (0..self.width(), 0..self.height()) 内自由跨屏移动！
                    if r.left() < 0:
                        r.moveLeft(0)
                    if r.top() < 0:
                        r.moveTop(0)
                    if r.right() > self.width():
                        r.moveRight(self.width())
                    if r.bottom() > self.height():
                        r.moveBottom(self.height())
                else:
                    if self.active_handle in (self.HANDLE_TL, self.HANDLE_L, self.HANDLE_BL):
                        r.setLeft(r.left() + dx)
                    if self.active_handle in (self.HANDLE_TR, self.HANDLE_R, self.HANDLE_BR):
                        r.setRight(r.right() + dx)
                    if self.active_handle in (self.HANDLE_TL, self.HANDLE_T, self.HANDLE_TR):
                        r.setTop(r.top() + dy)
                    if self.active_handle in (self.HANDLE_BL, self.HANDLE_B, self.HANDLE_BR):
                        r.setBottom(r.bottom() + dy)
                    r = r.normalized().intersected(self.rect())

                if r.width() >= 10 and r.height() >= 10:
                    self.selection_rect = r
                self.update()
                return

            # 仅悬停移动时更新鼠标指针形状
            h = self._hit_test_handle(pos)
            self._update_cursor_for_handle(h)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.LeftButton:
            return
        pos = event.pos()

        if self.state == self.STATE_SELECTING:
            if (pos - self.drag_start_pt).manhattanLength() < 6 and self.hover_rect is not None:
                self.selection_rect = QRect(self.hover_rect)
            else:
                if event.modifiers() & Qt.ShiftModifier:
                    end_ptf = apply_shift_constraint("rect", QPointF(self.drag_start_pt), QPointF(pos))
                    self.selection_rect = QRect(self.drag_start_pt, end_ptf.toPoint()).normalized()
                else:
                    self.selection_rect = QRect(self.drag_start_pt, pos).normalized()

            if self.selection_rect.width() < 8 or self.selection_rect.height() < 8:
                self.state = self.STATE_HOVER
                self.update()
                return

            self.state = self.STATE_LOCKED
            self._refresh_crop_cache()
            if self.auto_action:
                self._on_action_triggered(self.auto_action)
                return
            self._position_and_show_toolbars()
            self.update()
            return

        if self.state == self.STATE_LOCKED:
            if self.active_item is not None:
                local_pt = QPointF(
                    max(0, min(self.selection_rect.width(), pos.x() - self.selection_rect.left())),
                    max(0, min(self.selection_rect.height(), pos.y() - self.selection_rect.top())),
                )
                if event.modifiers() & Qt.ShiftModifier:
                    local_pt = apply_shift_constraint(self.active_item.tool, self.active_item.start, local_pt)
                self._finish_drawing_annotation(local_pt)
                return

            if self.moving_annotation is not None:
                self._finish_annotation_move(pos)
                self.update()
                return

            if self.active_handle != self.HANDLE_NONE:
                self.active_handle = self.HANDLE_NONE
                self._refresh_crop_cache()
                self._position_and_show_toolbars()
                self.update()

    def _finish_annotation_move(self, pos=None):
        if self.moving_annotation is None:
            return
        if pos is not None:
            delta = QPointF(pos - self.selection_rect.topLeft()) - self.move_annot_last_pt
            if not delta.isNull():
                self.moving_annotation.translate(delta.x(), delta.y())
        self.annotation_history.record_move(self.moving_annotation, self._move_original)
        self.moving_annotation = self._move_original = None

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and self.state == self.STATE_LOCKED:
            # 标注功能：双击箭头标注添加标注说明文字 (Arrow Comment)
            if self.selection_rect.contains(event.pos()):
                local_annot_pt = QPointF(event.pos() - self.selection_rect.topLeft())
                for ann in reversed(self.annotations):
                    if ann.tool == "arrow" and ann.hit_test(local_annot_pt):
                        txt, ok = QInputDialog.getText(
                            self,
                            "箭头标注说明文字",
                            "请输入显示在箭头上的说明文本：",
                            QLineEdit.Normal,
                            ann.text,
                        )
                        if ok:
                            self.annotation_history.update(ann, text=txt.strip())
                            self.show_hud("已更新箭头标注文字" if ann.text else "已清除箭头文字")
                            self.update()
                        return

            if (
                not self.current_tool
                and self.selection_rect.contains(event.pos())
                and self.config.get("Capture.CopyAndCloseOnDoubleClick", True)
            ):
                self._on_action_triggered(self.auto_action or "copy")

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()

        if key in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter) and event.isAutoRepeat():
            event.accept()
            return

        editor = self.inline_text_edit
        if editor.isVisible():
            if key == Qt.Key_Escape:
                if editor.is_composing():
                    editor.cancel_composition()
                    editor.setFocus()
                else:
                    editor.hide()
                    self._clear_hud()
                    self.setFocus()
            elif key in (Qt.Key_Return, Qt.Key_Enter):
                self._commit_inline_text()
            elif key == Qt.Key_S and mods & Qt.ControlModifier:
                self._on_action_triggered("save_preview" if mods & Qt.ShiftModifier else "save")
            elif key == Qt.Key_T and mods & Qt.ControlModifier:
                self._on_action_triggered("pin")
            # 不让文字输入框未处理的按键触发 OCR、长截图等单键动作。
            event.accept()
            return

        if key == Qt.Key_Escape:
            self.close()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter) and self.state == self.STATE_LOCKED:
            self._on_action_triggered(self.auto_action or "copy")
            return

        # Delete / Backspace 删除当前选中的标注图元
        if key in (Qt.Key_Delete, Qt.Key_Backspace) and self.state == self.STATE_LOCKED:
            self._finish_annotation_move()
            if self.annotation_history.remove(self.selected_annotation):
                self.selected_annotation = None
                self.update()
                return

        # Ctrl+A：第一次选中当前显示器全屏，第二次选中所有显示器拼接全屏
        if key == Qt.Key_A and (mods & Qt.ControlModifier):
            mon_rc = self._local_monitor_rect_at(self.cursor_pos)
            if self.state == self.STATE_LOCKED and self.selection_rect == mon_rc:
                self.selection_rect = QRect(0, 0, self.width(), self.height())
                self.show_hud("已全选跨显示器完整虚拟桌面", 1100)
            else:
                self.selection_rect = mon_rc
                self.show_hud("已全选当前显示器 (再次按 Ctrl+A 全选双屏)", 1200)
            self.state = self.STATE_LOCKED
            self._refresh_crop_cache()
            if self.auto_action:
                verb = {"translate":"翻译", "reference":"加入画布", "ai":"问 AI"}.get(self.auto_action, "识字")
                self.show_hud(f"Enter {verb} · Ctrl+A 切换全屏范围 · Esc 取消", 1600)
            else:
                self._position_and_show_toolbars()
            self.update()
            return

        # Shift 切换放大镜颜色格式 HEX / RGB (仅当未在拖拽绘制时)
        if key == Qt.Key_Shift and self.active_item is None and self.state == self.STATE_HOVER:
            self.color_format = "RGB" if self.color_format == "HEX" else "HEX"
            self.config.set("Capture.ColorFormat", self.color_format)
            self.update()
            return

        # Tab 键在“精确子控件识别”与“顶层大窗口识别”之间切换
        if key == Qt.Key_Tab and self.state == self.STATE_HOVER:
            self.prefer_top_window = not self.prefer_top_window
            self._update_hover_detection(self.cursor_pos)
            self.update()
            return

        # C 键一键复制放大镜当前像素颜色值 (或 Ctrl+C 复制选区图像)
        if key == Qt.Key_C:
            if mods & Qt.ControlModifier:
                if self.state == self.STATE_LOCKED:
                    self._on_action_triggered("copy")
            elif self.state == self.STATE_HOVER:
                c = self._get_pixel_color_at(self.cursor_pos)
                c_str = self._format_color_str(c)
                QApplication.clipboard().setText(c_str)
                self.close()
            return

        # 数字键 1~9 及 M / E 快速切换标注工具
        if self.state == self.STATE_LOCKED and not (mods & Qt.ControlModifier):
            quick_tool_map = {
                Qt.Key_1: "rect",
                Qt.Key_2: "ellipse",
                Qt.Key_3: "highlight",
                Qt.Key_4: "pencil",
                Qt.Key_5: "marker",
                Qt.Key_6: "arrow",
                Qt.Key_7: "magnifier",
                Qt.Key_8: "text",
                Qt.Key_9: "serial",
                Qt.Key_M: "mosaic_brush",
                Qt.Key_E: "eraser",
            }
            if key in quick_tool_map:
                self.actions_bar.select_tool_programmatically(quick_tool_map[key])
                return

        # Ctrl+T 或 P 键：一键贴图到屏幕 (Pin)
        if (key == Qt.Key_T and (mods & Qt.ControlModifier)) or (key == Qt.Key_P and not (mods & Qt.ControlModifier)):
            if self.state == self.STATE_LOCKED:
                self._on_action_triggered("pin")
            return

        # Ctrl+Shift+S 保存编码预览与 PDF 选项 (Pro) / Ctrl+S 保存图片
        if key == Qt.Key_S and (mods & Qt.ControlModifier) and self.state == self.STATE_LOCKED:
            if mods & Qt.ShiftModifier:
                self._on_action_triggered("save_preview")
            else:
                self._on_action_triggered("save")
            return

        # 扩展功能快捷键：Ctrl+Q 翻译 / Shift+Q 表格识别 / Shift+F 公式识别 / Shift+B 条码识别 / R 屏幕录制
        if self.state == self.STATE_LOCKED:
            if key == Qt.Key_Q and (mods & Qt.ControlModifier):
                self._on_action_triggered("translate")
                return
            if key == Qt.Key_Q and (mods & Qt.ShiftModifier):
                self._on_action_triggered("table")
                return
            if key == Qt.Key_F and (mods & Qt.ShiftModifier):
                self._on_action_triggered("latex")
                return
            if key == Qt.Key_B and (mods & Qt.ShiftModifier):
                self._on_action_triggered("barcode")
                return
            if key == Qt.Key_R and not (mods & Qt.ControlModifier):
                self._on_action_triggered("record")
                return

        # Ctrl+Z 撤销，Ctrl+Shift+Z 或 Ctrl+Y 重做
        if key == Qt.Key_Z and (mods & Qt.ControlModifier):
            self._on_action_triggered("redo" if mods & Qt.ShiftModifier else "undo")
            return
        if key == Qt.Key_Y and (mods & Qt.ControlModifier):
            self._on_action_triggered("redo")
            return

        # O 键触发 OCR，L 键触发长截图
        if key == Qt.Key_O and self.state == self.STATE_LOCKED:
            self._on_action_triggered("ocr")
            return
        if key == Qt.Key_L and self.state == self.STATE_LOCKED:
            self._on_action_triggered("long_shot")
            return

        # 方向键 1px (按住 Shift 10px) 像素级微调光标或选区
        step = 10 if (mods & Qt.ShiftModifier) else 1
        dx, dy = 0, 0
        if key == Qt.Key_Left:
            dx = -step
        elif key == Qt.Key_Right:
            dx = step
        elif key == Qt.Key_Up:
            dy = -step
        elif key == Qt.Key_Down:
            dy = step

        if dx != 0 or dy != 0:
            if self.state == self.STATE_HOVER:
                WindowSystem.adjust_mouse_by_key(dx, dy)
            elif self.state == self.STATE_LOCKED:
                if self.selected_annotation is not None:
                    self._finish_annotation_move()
                    self.annotation_history.move(self.selected_annotation, dx, dy)
                else:
                    self.selection_rect.translate(dx, dy)
                    self._refresh_crop_cache()
                    self._position_and_show_toolbars()
                self.update()

    # ================= 标注工具栏定位与绘制逻辑 =================
    def _on_toolbar_dragged(self, delta: QPoint) -> None:
        cursor = self.actions_bar.drag_cursor_position
        point = self.mapFromGlobal(cursor) if cursor is not None else self.actions_bar.geometry().center() + delta
        monitor = self._local_monitor_rect_at(point)
        self._place_toolbars(monitor, requested=self.actions_bar.pos() + delta)

    def _position_and_show_toolbars(self) -> None:
        if self.auto_action:
            return
        self.actions_bar.apply_theme()
        self.palette_bar.apply_theme()

        # 以选区右下角所在的物理显示器作为参考边界，避免工具栏被双屏接缝劈成两半
        anchor_pt = QPoint(
            max(0, min(self.width() - 1, self.selection_rect.right())),
            max(0, min(self.height() - 1, self.selection_rect.bottom())),
        )
        mon_rc = self._local_monitor_rect_at(anchor_pt)
        if self.current_tool and self.current_tool != "eraser":
            self.palette_bar.configure_for_tool(self.current_tool)
        self._place_toolbars(mon_rc)

    def _place_toolbars(self, monitor, *, requested=None):
        margin = S(6)
        area = (monitor if not monitor.isEmpty() else self.rect()).adjusted(margin, margin, -margin, -margin)
        self.actions_bar.fit_width(area.width())
        palette_size = None
        if self.current_tool and self.current_tool != "eraser":
            self.palette_bar.fit_width(area.width())
            palette_size = self.palette_bar.size()
        main_pos, palette_pos = toolbar_positions(self.selection_rect, area, self.actions_bar.size(), palette_size,
                                                   requested=requested)
        self.actions_bar.move(main_pos)
        self.actions_bar.show()
        self.actions_bar.raise_()

        if palette_pos is not None:
            self.palette_bar.move(palette_pos)
            self.palette_bar.show()
            self.palette_bar.raise_()
        else:
            self.palette_bar.hide()

    def _on_tool_selected(self, tool_name: str) -> None:
        if not self._commit_inline_text():
            self.actions_bar.active_tool = 'text'
            for name, button in self.actions_bar.tool_buttons.items():
                button.setChecked(name == 'text')
            return

        # 如果选择的是防伪水印工具，直接添加/切换全图水印图层
        if tool_name == "watermark":
            existing = [a for a in self.annotations if a.tool == "watermark"]
            if existing:
                self.annotation_history.remove(*existing)
            else:
                self.annotation_history.append(
                    AnnotationItem(
                        tool="watermark",
                        color=self.current_color,
                        text=self.watermark_text,
                        font_size=20,
                    )
                )
            self.current_tool = "watermark"
            self._position_and_show_toolbars()
            self.update()
            return

        # 映射子工具状态（例如 arrow 支持切换 line，mosaic_brush 支持切换 mosaic_rect）
        if tool_name == "arrow":
            self.current_tool = self.palette_bar.arrow_subtool
        elif tool_name == "mosaic_brush":
            self.current_tool = self.palette_bar.mosaic_subtool
        else:
            self.current_tool = tool_name

        self._update_cursor_for_handle(self.HANDLE_NONE)
        self._position_and_show_toolbars()
        self.update()

    def _on_sub_tool_changed(self, sub_tool: str) -> None:
        self.current_tool = sub_tool
        self.palette_bar.configure_for_tool(sub_tool)
        self._position_and_show_toolbars()
        self.update()

    def _on_color_changed(self, hex_code: str) -> None:
        self.current_color = hex_code
        if self.selected_annotation is not None:
            self.annotation_history.update(self.selected_annotation, color=hex_code)
        for a in self.annotations:
            if a.tool == "watermark" and self.current_tool == "watermark":
                self.annotation_history.update(a, color=hex_code)
        if self.inline_text_edit.isVisible():
            self._style_inline_text()
            self._layout_inline_text()
            self.inline_text_edit.setFocus()
        self.update()

    def _on_text_background_changed(self, mode: str) -> None:
        if self.selected_annotation is not None and self.selected_annotation.tool == 'text':
            item = self.selected_annotation
            changed = item.clone()
            changed.text_background = mode
            if not fit_text_annotation(changed, self.selection_rect.size(), editing=True):
                self.palette_bar.set_text_background(item.text_background)
                self.show_hud('当前选区放不下这种底色，已保留原样', 1800)
                return
            self.annotation_history.update(item, text_background=mode, text_width=changed.text_width,
                                           start=changed.start, end=changed.end)
        self.config.set("Mark.TextBackground", mode)
        if self.inline_text_edit.isVisible():
            self._style_inline_text()
            self._layout_inline_text()
        self._position_and_show_toolbars()
        if self.inline_text_edit.isVisible():
            self.inline_text_edit.raise_()
            self.inline_text_edit.setFocus()
        self.update()

    def _inline_font_size(self) -> int:
        return max(14, 12 + self.current_width * 2)

    def _style_inline_text(self) -> None:
        font_sz = self._inline_font_size()
        mode = self.palette_bar.text_background
        foreground, _ = text_annotation_colors(self.current_color, mode)
        self.inline_text_edit.setStyleSheet(
            'QTextEdit {background: transparent; border: none; padding: 0;'
            f'color: {foreground.name()}; font-family: "Microsoft YaHei UI"; font-size: {font_sz}pt; font-weight: bold;'
            '}'
        )
        self.inline_text_edit.setFont(QFont('Microsoft YaHei UI', font_sz, QFont.Bold))

    def _inline_annotation(self, text: str, *, require_fit=False) -> Optional[AnnotationItem]:
        item = AnnotationItem(
            tool="text",
            color=self.current_color,
            width=self.current_width,
            start=QPointF(self._text_insert_pt),
            end=QPointF(self._text_insert_pt),
            text=text,
            font_size=self._inline_font_size(),
            text_background=self.palette_bar.text_background,
        )
        fits = fit_text_annotation(item, self.selection_rect.size(), editing=True)
        return item if fits or not require_fit else None

    def _layout_inline_text(self) -> None:
        if self.inline_hint.isVisible():
            self._clear_hud()
        origin = self.selection_rect.topLeft()
        editor = self.inline_text_edit
        item = self._inline_annotation(editor.display_text() or '文字')
        box = text_annotation_rect(item).translated(QPointF(origin))
        _, background = text_annotation_colors(item.color, item.text_background)
        if item.text_background == 'solid':
            bubble = text_callout_path(box, item.font_size)
        else:
            if not background.alpha():
                # 无底色只在编辑期间补对比，浅色文字也能看清。
                background, _ = text_annotation_colors(item.color, 'solid')
                background.setAlpha(235)
            bubble = QPainterPath()
            bubble.addRoundedRect(box, 5, 5)
        extent = bubble.boundingRect().toAlignedRect().intersected(self.selection_rect)
        editor.bubble = bubble.translated(-extent.x(), -extent.y())
        editor.bubble_color = background
        editor.setGeometry(extent)
        pad_x, pad_y = text_annotation_padding(item)
        body = box.adjusted(pad_x, pad_y, -pad_x, -pad_y).toAlignedRect().intersected(extent)
        if not body.isEmpty():
            editor.setViewportMargins(body.left() - extent.left(), body.top() - extent.top(),
                                      extent.right() - body.right(), extent.bottom() - body.bottom())
        else:
            editor.setViewportMargins(0, 0, 0, 0)
        editor.setLineWrapColumnOrWidth(item.text_width)
        editor.ensureCursorVisible()
        editor.update()

    def _on_width_changed(self, width_val: int) -> None:
        self.current_width = width_val
        if self.selected_annotation is not None:
            self.annotation_history.update(self.selected_annotation, width=width_val)
        if self.inline_text_edit.isVisible():
            self._style_inline_text()
            self._layout_inline_text()
            self.inline_text_edit.setFocus()
        self.update()

    def _on_fill_toggled(self, filled: bool) -> None:
        self.is_filled = filled
        if self.selected_annotation is not None and self.selected_annotation.tool in ("rect", "ellipse"):
            self.annotation_history.update(self.selected_annotation, fill=filled)
        self.update()

    def _on_mosaic_mode_changed(self, mode: str) -> None:
        self.mosaic_mode = mode
        if self.palette_bar.isVisible():
            self._on_toolbar_dragged(QPoint())
        self.update()

    def _on_watermark_text_changed(self, text: str) -> None:
        self.watermark_text = text
        self.config.set("Mark.Watermark.Text", text)
        for a in self.annotations:
            if a.tool == "watermark":
                a.text = text
        self.update()

    def _start_drawing_annotation(self, local_pt: QPointF) -> None:
        if self.current_tool == "eraser":
            for item in reversed(self.annotations):
                if item.hit_test(local_pt):
                    self.annotation_history.remove(item)
                    if item is self.selected_annotation:
                        self.selected_annotation = None
                    self.update()
                    break
            return

        if self.current_tool == "text":
            self.selected_annotation = None
            self._text_insert_pt = local_pt
            self._style_inline_text()
            self.inline_text_edit.setText("")
            self._layout_inline_text()
            self.inline_text_edit.show()
            self.inline_text_edit.raise_()
            self.inline_text_edit.setFocus()
            return

        if self.current_tool in ("mosaic_brush", "mosaic_rect"):
            self._refresh_crop_cache(force_mosaic=True)

        self.active_item = AnnotationItem(
            tool=self.current_tool,
            color=self.current_color,
            width=self.current_width,
            fill=self.is_filled,
            start=local_pt,
            end=local_pt,
            points=[local_pt],
            serial_num=self.annotation_history.next_serial() if self.current_tool == "serial" else 1,
            mosaic_mode=self.mosaic_mode,
        )
        self.selected_annotation = None
        self.update()

    def _update_drawing_annotation(self, local_pt: QPointF) -> None:
        if self.active_item is None:
            return
        if self.active_item.tool == "eraser":
            return
        self.active_item.extend_to(local_pt)
        self.update()

    def _finish_drawing_annotation(self, local_pt: QPointF) -> None:
        if self.active_item is None:
            return
        self.active_item.extend_to(local_pt)
        self.annotation_history.append(self.active_item)
        self.selected_annotation = self.active_item
        self.active_item = None
        self.update()

    def _commit_inline_text(self) -> bool:
        editor = self.inline_text_edit
        if not editor.isVisible():
            return True
        if editor.is_composing():
            editor.setFocus()
            QApplication.inputMethod().commit()
            if editor.is_composing():
                self.show_hud("请先确认输入法候选词", 1600)
                return False
        txt = editor.text().strip()
        if txt:
            item = self._inline_annotation(txt, require_fit=True)
            if item is None:
                self.show_hud("文字超出选区，请缩短文字或用 Ctrl + 滚轮调小字号", 2400)
                editor.setFocus()
                return False
            self.annotation_history.append(item)
            self.selected_annotation = item
        editor.hide()
        self._clear_hud()
        self.update()
        self.setFocus()
        return True

    def _emit_pinned_pro_image(self, qimg: QImage) -> None:
        if qimg is None or qimg.isNull():
            return
        global_sel = self.selection_rect.translated(self.screen_geo.topLeft())
        self.captureCompleted.emit(qimg, global_sel, [], "pin")
        self.close()

    def _on_action_triggered(self, action_name: str) -> None:
        editor = self.inline_text_edit
        if editor.isVisible() and action_name in ("undo", "redo"):
            editor.setFocus()
            if not editor.is_composing():
                if action_name == "undo":
                    editor.undo()
                else:
                    editor.redo()
            return
        if action_name != "close" and not self._commit_inline_text():
            return

        if action_name in ("undo", "redo"):
            self._finish_annotation_move()
            history = self.annotation_history
            changed, restored = history.undo() if action_name == "undo" else history.redo()
            if changed:
                if restored is not None or not any(item is self.selected_annotation for item in self.annotations):
                    self.selected_annotation = restored
                self.update()
        elif action_name in ("ocr", "reference", "ai") or (action_name == "translate" and self.auto_action == "translate"):
            if self._ocr_submitted or self.selection_rect.isEmpty():
                return
            self._ocr_submitted = True
            flat_img = self.render_final_crop()
            global_sel = self.selection_rect.translated(self.screen_geo.topLeft())
            # 先退出全屏遮罩，再由控制器显示结果并异步识别，不在界面线程等待 OCR。
            self.close()
            self.captureCompleted.emit(flat_img, global_sel, list(self.annotations), action_name)
        elif action_name == "translate":
            flat_img = self.render_final_crop()
            dlg = TranslateDialog(flat_img, "", on_pin_image=self._emit_pinned_pro_image, parent=self)
            set_dialog_anchor(dlg, self.selection_rect.translated(self.screen_geo.topLeft()))
            dlg.exec_()
        elif action_name == "table":
            flat_img = self.render_final_crop()
            dlg = TableRecognizeDialog(flat_img, "", self)
            set_dialog_anchor(dlg, self.selection_rect.translated(self.screen_geo.topLeft()))
            dlg.exec_()
        elif action_name == "latex":
            flat_img = self.render_final_crop()
            dlg = LatexFormulaDialog(flat_img, "", on_pin_image=self._emit_pinned_pro_image, parent=self)
            set_dialog_anchor(dlg, self.selection_rect.translated(self.screen_geo.topLeft()))
            dlg.exec_()
        elif action_name == "barcode":
            flat_img = self.render_final_crop()
            dlg = BarcodeDialog(flat_img, "", self)
            set_dialog_anchor(dlg, self.selection_rect.translated(self.screen_geo.topLeft()))
            dlg.exec_()
        elif action_name == "save_preview":
            flat_img = self.render_final_crop()
            dlg = SavePreviewDialog(flat_img, self)
            set_dialog_anchor(dlg, self.selection_rect.translated(self.screen_geo.topLeft()))
            if dlg.exec_() == QDialog.Accepted:
                self.close()
        elif action_name == "record":
            global_sel = self.selection_rect.translated(self.screen_geo.topLeft())
            self.hide()
            QApplication.processEvents()
            dlg = ScreenRecorderDialog(global_sel, None)
            dlg.exec_()
            self.close()
        elif action_name == "long_shot":
            self._refresh_crop_cache()
            global_sel = self.selection_rect.translated(self.screen_geo.topLeft())
            crop_img = self.crop_base_qimg.copy()
            annot_copy = list(self.annotations)
            self.actions_bar.hide()
            self.palette_bar.hide()
            self.hide()
            self.captureCompleted.emit(crop_img, global_sel, annot_copy, "long_shot")
            self.close()
        elif action_name in ("pin", "copy", "save"):
            self._refresh_crop_cache()
            global_sel = self.selection_rect.translated(self.screen_geo.topLeft())
            if action_name == "pin":
                self.captureCompleted.emit(self.crop_base_qimg, global_sel, self.annotations, "pin")
            else:
                flat_img = self.render_final_crop()
                self.captureCompleted.emit(flat_img, global_sel, self.annotations, action_name)
            self.close()
        elif action_name == "close":
            self.close()
