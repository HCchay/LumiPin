# -*- coding: utf-8 -*-
"""
LumiPin 桌面置顶贴图与离线 OCR 弹窗。
支持图像、文本和色卡贴图，以及缩放、透明度、二次标注和鼠标穿透。
"""

import time
from typing import List, Optional
from PyQt5.QtCore import QEasingCurve, QPoint, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTransform,
    QWheelEvent,
)
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from actions_bar import ActionsBar, MacVectorMenu, ColorPalette, paint_vector_icon
from annotation_canvas import AnnotationItem, AnnotationRenderer, apply_shift_constraint
from config_manager import ConfigManager
from window_layout import set_dialog_anchor, ContentResultEdit
from pro_features import (
    BarcodeDialog,
    LatexFormulaDialog,
    RecognitionEngine,
    ProHudDialog,
    RecorderPreviewCanvas,
    RecorderVectorButton,
    RecorderVectorComboBox,
    SavePreviewDialog,
    TableRecognizeDialog,
    TranslateDialog,
    VectorCardFrame,
)
from ui_theme import (
    S,
    SF,
    Theme,
    _paint_vector_rounded_shadow,
    animate_window_entrance,
    is_dark_mode,
    make_font,
    paint_hud_card,
)
from vision_engine import OcrEngine, ImageVisionEngine
from win_utils import WindowSystem, get_monitor_rect_at
from background_tasks import LatestTask
from recognition_service import recognize_image, record_recognition


class OcrResultDialog(ProHudDialog):
    """识别结果展示与多语种切换窗口（无边框 Apple HUD 纯矢量深浅双主题自适应风格）"""

    historyUpdated = pyqtSignal(str)

    def __init__(self, recognized_text: str, preview_qimg: Optional[QImage] = None,
                 parent: Optional[QWidget] = None, config=None, history_path="", auto_start=False):
        super().__init__(parent)
        self.preview_qimg = preview_qimg
        self.config = config
        self.history_path = history_path
        self.task = LatestTask(self, "LumiOCR")
        self.task.succeeded.connect(self._recognized)
        self.task.failed.connect(lambda message: self.char_count_lbl.setText("识别失败，可重试：" + message))
        self.task.busyChanged.connect(self._recognition_busy)
        self.setWindowTitle("LumiPin (流光贴) · 多语种离线 OCR 文字识别")
        pad = self._shadow_pad
        self.resize(S(460), S(250))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(pad + S(18), pad + S(14), pad + S(18), pad + S(16))
        layout.setSpacing(S(10))

        # 顶栏右侧多语种切换下拉框
        self.lang_combo = RecorderVectorComboBox(self)
        self.lang_combo.setFixedWidth(S(160))
        self.lang_combo.setToolTip("识别语言 / 模型")
        for code, label in RecognitionEngine.OCR_LANGUAGES:
            self.lang_combo.addItem(label, code)
        self.lang_combo.currentIndexChanged.connect(self._on_lang_changed)

        layout.addLayout(
            self.build_hud_header(
                "ocr",
                "#0A84FF",
                "提取文字",
                "识别结果可编辑、复制或继续翻译",
                right_widgets=[self.lang_combo],
            )
        )

        # 中部主体：左侧选区缩略图（若有，使用纯矢量圆角画布） + 右侧纯矢量卡片包裹的可编辑文本框
        body_row = QHBoxLayout()
        body_row.setSpacing(S(12))
        self.preview_lbl = None
        if preview_qimg is not None and not preview_qimg.isNull():
            self.preview_lbl = RecorderPreviewCanvas("选区预览", self)
            self.preview_lbl.setFixedWidth(S(160))
            self.preview_lbl.hide()
            scaled_pix = QPixmap.fromImage(preview_qimg).scaled(
                S(180), S(300), Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            self.preview_lbl.setPixmap(scaled_pix)
            body_row.addWidget(self.preview_lbl)

        edit_card = VectorCardFrame(self, radius=10.0)
        edit_lay = QVBoxLayout(edit_card)
        edit_lay.setContentsMargins(S(10), S(8), S(10), S(8))
        self.editor = ContentResultEdit(edit_card)
        self.editor.setObjectName("borderlessEdit")
        self.editor.setMinimumHeight(S(48))
        self.editor.setPlainText(recognized_text)
        self.editor.textChanged.connect(self._update_stats)
        edit_lay.addWidget(self.editor, 1)
        body_row.addWidget(edit_card, 1)
        layout.addLayout(body_row, 1)

        # 底部状态与纯矢量动作栏
        btn_row = QHBoxLayout()
        btn_row.setSpacing(S(8))
        self.char_count_lbl = QLabel("", self)
        self.char_count_lbl.setObjectName("dlgSubTitle")
        self.char_count_lbl.setFont(make_font(11, bold=False, mono=True))
        self.char_count_lbl.setWordWrap(True)
        layout.addWidget(self.char_count_lbl)
        self._update_stats()
        self.preview_toggle = RecorderVectorButton("预览", self)
        self.preview_toggle.setCheckable(True)
        self.preview_toggle.setVisible(self.preview_lbl is not None)
        self.preview_toggle.toggled.connect(self._toggle_preview)
        btn_row.addWidget(self.preview_toggle)
        btn_row.addStretch(1)

        trans_btn = self.trans_btn = RecorderVectorButton("翻译", self, icon_name="translate")
        trans_btn.clicked.connect(self._open_translate)
        btn_row.addWidget(trans_btn)

        copy_btn = self.copy_btn = RecorderVectorButton("复制文字", self, primary=True, icon_name="copy")
        copy_btn.clicked.connect(self._copy_all)
        btn_row.addWidget(copy_btn)
        self.retry_btn = RecorderVectorButton("重新识字", self)
        self.retry_btn.clicked.connect(self._on_lang_changed)
        btn_row.addWidget(self.retry_btn)
        self.cancel_btn = RecorderVectorButton("取消识别", self)
        self.cancel_btn.clicked.connect(self._cancel_recognition)
        self.cancel_btn.hide()
        btn_row.addWidget(self.cancel_btn)

        layout.addLayout(btn_row)
        self._content_timer = QTimer(self)
        self._content_timer.setSingleShot(True)
        self._content_timer.setInterval(60)
        self._content_timer.timeout.connect(self._resize_content)
        self.editor.textChanged.connect(self._content_timer.start)
        if auto_start:
            QTimer.singleShot(0, self._on_lang_changed)

    def _toggle_preview(self, checked):
        if self.preview_lbl is not None:
            self.preview_lbl.setVisible(checked)
        self._content_timer.start()

    def _resize_content(self):
        from window_layout import fit_text_result
        extra = S(172) if self.preview_lbl is not None and not self.preview_lbl.isHidden() else 0
        fit_text_result(self, self.editor, minimum_width=632 if extra else 460, preview_width=extra)

    def showEvent(self, event):
        self._resize_content()
        super().showEvent(event)

    def _recognition_busy(self, busy):
        self.editor.setReadOnly(busy)
        self.copy_btn.setEnabled(not busy)
        self.trans_btn.setEnabled(not busy)
        self.retry_btn.setVisible(not busy)
        self.cancel_btn.setVisible(busy)
        self._content_timer.start()
        if busy:
            self.char_count_lbl.setText("正在本机识别…")

    def _cancel_recognition(self):
        self.task.cancel()
        self.char_count_lbl.setText("已取消识别")

    def _recognized(self, result):
        text, path = result
        self.editor.setPlainText(text)
        if path:
            self.history_path = path
            self.historyUpdated.emit(path)
        if not text:
            self.char_count_lbl.setText("未识别到文字，请调整选区后重试。")
        elif self.config and not path:
            self.char_count_lbl.setText("识别完成；历史未保存，可复制文字")

    def done(self, result):
        self.task.close()
        self._content_timer.stop()
        super().done(result)

    def _update_stats(self) -> None:
        stripped = self.editor.toPlainText().strip()
        line_cnt = len(stripped.splitlines()) if stripped else 0
        self.char_count_lbl.setText(f"共 {line_cnt} 行 · {len(stripped)} 个字符")

    def _on_lang_changed(self) -> None:
        if self.preview_qimg is None or self.preview_qimg.isNull():
            return
        lang_code = self.lang_combo.currentData() or "auto"
        image = self.preview_qimg.copy()
        config, path = self.config, self.history_path
        history = config.history_store if config else None
        max_count = config.get("Pin.MaxHistoryCount", 25) if config else 25
        def work(cancel):
            text, _ = recognize_image(image, lang_code, cancel)
            saved = record_recognition(history, image, text, path, max_count=max_count, cancel=cancel)
            return text, saved
        self.task.start(work)

    def _open_translate(self) -> None:
        qimg = (
            self.preview_qimg
            if (self.preview_qimg is not None and not self.preview_qimg.isNull())
            else QImage(100, 40, QImage.Format_ARGB32)
        )
        dlg = TranslateDialog(qimg, initial_text=self.editor.toPlainText(), parent=self,
                              config=self.config, history_path=self.history_path)
        dlg.exec_()

    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self.editor.toPlainText())
        self.accept()


class PinWindow(QWidget):
    """
    桌面 贴图悬浮窗
    支持图像贴图、文本贴图、色卡贴图，以及二次标注 (PinWindowMarkEdit)、
    鼠标穿透、滚轮缩放、透明度控制、边框显隐 (B) 与水平镜像 (H)。
    """

    closed = pyqtSignal(object)

    def __init__(
        self,
        qimage: QImage,
        screen_pos: QPoint,
        config: ConfigManager,
        annotations: Optional[List[AnnotationItem]] = None,
        pin_type: str = "pixmap",  # "pixmap" | "text" | "color"
        raw_text: str = "",
    ):
        super().__init__(None)
        self.config = config
        self.source_path = ""
        self.history_path = ""
        self.save_as_handler = None
        self.save_handler = None
        self.pin_type = pin_type
        self.raw_text = raw_text
        self.base_qimg = qimage.copy()
        self.annotations: List[AnnotationItem] = [a.clone() for a in (annotations or [])]
        self.redo_stack: List[AnnotationItem] = []
        self.shadow_pad = S(12)

        # 预构建马赛克与高斯模糊缓存以供二次标注使用
        self.mosaic_pixel_qimg: Optional[QImage] = None
        self.mosaic_blur_qimg: Optional[QImage] = None
        self._cached_pixmap: Optional[QPixmap] = None
        self._cached_with_highlight: bool = False

        self.scale_factor: float = 1.0
        self.opacity_level: float = float(self.config.get("Pin.DefaultOpacity", 100)) / 100.0
        self.rotation_deg: int = 0
        self.mirror_h: bool = False
        self.is_grayscale: bool = False
        self.show_border: bool = True
        self.is_topmost: bool = True
        self.is_mouse_through: bool = False
        self.is_not_record: bool = False
        self.is_thumbnail: bool = False

        # 二次标注状态 (对应 PinWindowMarkEdit)
        self.is_editing_mark: bool = False
        self.current_tool: str = ""
        self.arrow_subtool: str = "arrow"
        self.mosaic_subtool: str = "mosaic_brush"
        self.current_color: str = self.config.get("Mark.DefaultColor", "#f5222d")
        self.current_width: int = 4
        self.is_filled: bool = False
        self.mosaic_mode: str = "pixelate"
        self.watermark_text: str = self.config.get("Mark.Watermark.Text", "LumiPin 保密水印")
        self.serial_counter: int = self._compute_next_serial()
        self.active_item: Optional[AnnotationItem] = None
        self.selected_annotation: Optional[AnnotationItem] = None
        self._dragging_annotation: bool = False
        self._ann_drag_last_pt: QPointF = QPointF()

        # 拖拽、悬停快捷胶囊与 HUD 状态（配备 OutCubic 平滑过渡动画）
        self._dragging_window: bool = False
        self._drag_offset: QPoint = QPoint()
        self._hovered: bool = False
        self._hover_t: float = 0.0
        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(155)
        self._hover_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._hover_anim.valueChanged.connect(self._on_hover_anim_tick)

        self._hovered_btn_id: str = ""
        self._hover_btn_rects: List[tuple] = []
        self._hud_text: str = ""
        self._hud_t: float = 0.0
        self._hud_anim = QVariantAnimation(self)
        self._hud_anim.setDuration(150)
        self._hud_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._hud_anim.valueChanged.connect(self._on_hud_anim_tick)
        self._hud_anim.finished.connect(self._on_hud_anim_finished)
        self._hud_timer = QTimer(self)
        self._hud_timer.setSingleShot(True)
        self._hud_timer.timeout.connect(self._clear_hud)

        # 窗口属性设置：无边框、置顶、背景透明、不在任务栏占坑
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

        # 二次标注悬浮工具栏（独立无边框 Tool 子窗口，跟随贴图底部）
        self.actions_bar: Optional[ActionsBar] = None
        self.palette_bar: Optional[ColorPalette] = None

        self._update_window_geometry(anchor_global_pos=screen_pos)
        self.show()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        animate_window_entrance(self, dy=7, duration=200, spring=True)

    def _invalidate_cache(self) -> None:
        self._cached_pixmap = None

    def _compute_next_serial(self) -> int:
        nums = [a.serial_num for a in self.annotations if a.tool == "serial"]
        return (max(nums) + 1) if nums else 1

    def _ensure_mosaic_cache(self) -> None:
        if self.mosaic_pixel_qimg is None:
            block_sz = int(self.config.get("Mark.Mosaic.BlockSize", 12))
            self.mosaic_pixel_qimg = ImageVisionEngine.build_mosaic_cache(self.base_qimg, block_sz, "pixelate")
            self.mosaic_blur_qimg = ImageVisionEngine.build_mosaic_cache(self.base_qimg, block_sz, "blur")

    def render_flattened_qimage(self, include_selection_highlight: bool = False) -> QImage:
        """将底图与当前所有二次标注合并输出为最终高清 QImage"""
        out = self.base_qimg.copy()
        if self.annotations or self.active_item:
            self._ensure_mosaic_cache()
            p = QPainter(out)
            AnnotationRenderer.render_all(
                p,
                self.annotations,
                self.base_qimg,
                self.mosaic_pixel_qimg,
                self.mosaic_blur_qimg,
                QPointF(0, 0),
                self.active_item,
                self.selected_annotation if (include_selection_highlight and not self.is_grayscale) else None,
            )
            p.end()
        if self.is_grayscale:
            out = out.convertToFormat(QImage.Format_Grayscale8).convertToFormat(QImage.Format_ARGB32)
            if include_selection_highlight and self.selected_annotation is not None and self.selected_annotation in self.annotations:
                brc = self.selected_annotation.bounding_rect()
                if not brc.isEmpty():
                    p = QPainter(out)
                    p.setRenderHint(QPainter.Antialiasing, True)
                    p.setPen(QPen(QColor("#0A84FF"), 1.2, Qt.DashLine))
                    p.setBrush(Qt.NoBrush)
                    p.drawRoundedRect(brc, 3.0, 3.0)
                    p.end()
        if self.mirror_h:
            out = out.mirrored(True, False)
        if self.rotation_deg % 360 != 0:
            tr = QTransform().rotate(self.rotation_deg)
            out = out.transformed(tr, Qt.SmoothTransformation)
        return out

    def _get_display_pixmap(self) -> QPixmap:
        """获取当前贴图的 GPU QPixmap 缓存，拖拽/缩放窗口时 0 内存拷贝"""
        if self.active_item is not None or self._dragging_annotation:
            flat = self.render_flattened_qimage(include_selection_highlight=self.is_editing_mark)
            return QPixmap.fromImage(flat)
        if self._cached_pixmap is None or self._cached_with_highlight != self.is_editing_mark:
            flat = self.render_flattened_qimage(include_selection_highlight=self.is_editing_mark)
            self._cached_pixmap = QPixmap.fromImage(flat)
            self._cached_with_highlight = self.is_editing_mark
        return self._cached_pixmap

    def _content_size(self) -> QSize:
        if self.is_thumbnail:
            return QSize(S(72), S(72))
        bw = self.base_qimg.width()
        bh = self.base_qimg.height()
        if self.rotation_deg % 180 != 0:
            bw, bh = bh, bw
        w = max(S(36), int(round(bw * self.scale_factor)))
        h = max(S(36), int(round(bh * self.scale_factor)))
        return QSize(w, h)

    def _update_window_geometry(
        self,
        anchor_global_pos: Optional[QPoint] = None,
        zoom_pivot_global: Optional[QPoint] = None,
        old_size: Optional[QSize] = None,
    ) -> None:
        csz = self._content_size()
        total_w = csz.width() + self.shadow_pad * 2
        total_h = csz.height() + self.shadow_pad * 2

        if anchor_global_pos is not None:
            new_x = anchor_global_pos.x() - self.shadow_pad
            new_y = anchor_global_pos.y() - self.shadow_pad
        elif zoom_pivot_global is not None and old_size is not None and old_size.width() > 0 and old_size.height() > 0:
            # 以鼠标所在点为锚点平滑缩放
            old_top_left = self.pos() + QPoint(self.shadow_pad, self.shadow_pad)
            rel_x = (zoom_pivot_global.x() - old_top_left.x()) / float(old_size.width())
            rel_y = (zoom_pivot_global.y() - old_top_left.y()) / float(old_size.height())
            new_content_x = int(round(zoom_pivot_global.x() - rel_x * csz.width()))
            new_content_y = int(round(zoom_pivot_global.y() - rel_y * csz.height()))
            new_x = new_content_x - self.shadow_pad
            new_y = new_content_y - self.shadow_pad
        else:
            new_x = self.x()
            new_y = self.y()

        self.setGeometry(new_x, new_y, total_w, total_h)
        self._reposition_floating_bars()
        self.update()

    def _on_hover_anim_tick(self, val) -> None:
        self._hover_t = float(val)
        self.update()

    def _on_hud_anim_tick(self, val) -> None:
        self._hud_t = float(val)
        self.update()

    def _on_hud_anim_finished(self) -> None:
        if self._hud_t <= 0.02 and not self._hud_timer.isActive():
            self._hud_text = ""
            self.update()

    def show_hud(self, text: str, duration_ms: int = 1100) -> None:
        self._hud_text = text
        self._hud_anim.stop()
        self._hud_anim.setDuration(140)
        self._hud_anim.setStartValue(max(0.25, self._hud_t))
        self._hud_anim.setEndValue(1.0)
        self._hud_anim.start()
        self._hud_timer.start(duration_ms)
        self.update()

    def _clear_hud(self) -> None:
        self._hud_anim.stop()
        self._hud_anim.setDuration(165)
        self._hud_anim.setStartValue(self._hud_t if self._hud_t > 0.05 else 1.0)
        self._hud_anim.setEndValue(0.0)
        self._hud_anim.start()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self._hover_anim.stop()
        self._hover_anim.setDuration(155)
        self._hover_anim.setStartValue(self._hover_t)
        self._hover_anim.setEndValue(1.0)
        self._hover_anim.start()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._hovered_btn_id = ""
        self._hover_anim.stop()
        self._hover_anim.setDuration(140)
        self._hover_anim.setStartValue(self._hover_t)
        self._hover_anim.setEndValue(0.0)
        self._hover_anim.start()
        self.update()
        super().leaveEvent(event)

    # ================= 渲染绘制 =================
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        csz = self._content_size()
        content_rect = QRectF(self.shadow_pad, self.shadow_pad, csz.width(), csz.height())
        corner_r = SF(8.0)

        # 1. 绘制纯矢量梯度场平滑弥散圆角阴影 (macOS 悬浮窗弥散环境阴影，零锯齿)
        if self.config.get("Pin.ShadowEnabled", True):
            _paint_vector_rounded_shadow(
                painter,
                content_rect,
                corner_r,
                spread=float(self.shadow_pad),
                peak_alpha=68,
            )

        # 2. 绘制贴图主画面与标注（8px 圆角裁切，直接绘制 GPU 缓存 QPixmap）
        painter.save()
        clip_path = QPainterPath()
        clip_path.addRoundedRect(content_rect, corner_r, corner_r)
        painter.setClipPath(clip_path)
        painter.setOpacity(self.opacity_level)
        disp_pix = self._get_display_pixmap()
        painter.drawPixmap(content_rect, disp_pix, QRectF(0, 0, disp_pix.width(), disp_pix.height()))
        painter.restore()

        # 3. 绘制状态外边框（纯矢量 QPainterPath(Qt.OddEvenFill) 环路，消除 QPen drawRoundedRect 拐角锯齿）
        if self.is_mouse_through:
            pen = QPen(QColor("#FF9F0A"), SF(1.8), Qt.DashLine)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(content_rect, corner_r, corner_r)
        elif self.is_editing_mark:
            ring = QPainterPath()
            ring.setFillRule(Qt.OddEvenFill)
            ring.addRoundedRect(content_rect, corner_r, corner_r)
            in_rc = content_rect.adjusted(SF(2.0), SF(2.0), -SF(2.0), -SF(2.0))
            if in_rc.width() > 2.0 and in_rc.height() > 2.0:
                ring.addRoundedRect(in_rc, max(0.5, corner_r - SF(2.0)), max(0.5, corner_r - SF(2.0)))
            painter.fillPath(ring, QColor("#0A84FF"))
        elif self.show_border:
            # 苹果 macOS 贴图微光双层纯矢量细环：外圈深色定义轮廓 + 内圈微弱高光
            outer_ring = QPainterPath()
            outer_ring.setFillRule(Qt.OddEvenFill)
            outer_ring.addRoundedRect(content_rect, corner_r, corner_r)
            mid_rc = content_rect.adjusted(1.0, 1.0, -1.0, -1.0)
            if mid_rc.width() > 2.0 and mid_rc.height() > 2.0:
                outer_ring.addRoundedRect(mid_rc, max(0.5, corner_r - 1.0), max(0.5, corner_r - 1.0))
            painter.fillPath(outer_ring, QColor(0, 0, 0, 82))

            inner_ring = QPainterPath()
            inner_ring.setFillRule(Qt.OddEvenFill)
            if mid_rc.width() > 4.0 and mid_rc.height() > 4.0:
                inner_ring.addRoundedRect(mid_rc, max(0.5, corner_r - 1.0), max(0.5, corner_r - 1.0))
                in2_rc = mid_rc.adjusted(1.0, 1.0, -1.0, -1.0)
                inner_ring.addRoundedRect(in2_rc, max(0.5, corner_r - 2.0), max(0.5, corner_r - 2.0))
                painter.fillPath(inner_ring, QColor(255, 255, 255, 72))

        # 4. 若处于缩略图模式，绘制中心角标提示
        if self.is_thumbnail:
            badge_rect = QRectF(
                content_rect.right() - S(28),
                content_rect.bottom() - S(20),
                S(24),
                S(16),
            )
            badge_path = QPainterPath()
            badge_path.addRoundedRect(badge_rect, SF(4.0), SF(4.0))
            painter.fillPath(badge_path, QColor(10, 132, 255, 230))
            painter.setPen(QColor("#ffffff"))
            font_b = QFont(Theme.FONT_UI)
            font_b.setPixelSize(S(9))
            font_b.setBold(True)
            painter.setFont(font_b)
            painter.drawText(badge_rect, Qt.AlignCenter, "PIN")

        # 5. 右上角悬停快捷胶囊（Apple CleanShot X 风格：[标注] [识字] [复制] [关闭]，100% 纯矢量绘制 + 平滑淡入位移）
        self._hover_btn_rects.clear()
        ht = (
            (max(0.2, self._hover_t) if self._hover_anim.state() == QVariantAnimation.Running else 1.0)
            if self._hovered
            else self._hover_t
        )
        if (
            (self._hovered or ht > 0.02)
            and not self.is_editing_mark
            and not self.is_thumbnail
            and not self.is_mouse_through
            and content_rect.width() >= S(128)
            and content_rect.height() >= S(54)
        ):
            painter.save()
            painter.setOpacity(ht)
            slide_dy = (1.0 - ht) * -SF(4.0)
            dark = is_dark_mode()
            btn_specs = [
                ("mark", "pencil"),
                ("ocr", "ocr"),
                ("copy", "copy"),
                ("close", "close"),
            ]
            btn_sz = S(24)
            gap = S(3)
            pad_x = S(5)
            pill_w = pad_x * 2 + len(btn_specs) * btn_sz + (len(btn_specs) - 1) * gap
            pill_h = S(30)
            pill_rect = QRectF(
                content_rect.right() - pill_w - S(8),
                content_rect.top() + S(8) + slide_dy,
                pill_w,
                pill_h,
            )
            paint_hud_card(painter, pill_rect, pill_h * 0.5, shadow=True, alpha=238, dark=dark)

            cur_x = pill_rect.left() + pad_x
            cur_y = pill_rect.top() + (pill_h - btn_sz) * 0.5
            for btn_id, icon_name in btn_specs:
                b_rect = QRectF(cur_x, cur_y, btn_sz, btn_sz)
                if self._hovered:
                    self._hover_btn_rects.append((btn_id, b_rect))
                is_hov = self._hovered_btn_id == btn_id
                if is_hov:
                    if btn_id == "close":
                        bg_c = QColor(255, 69, 58, 70 if dark else 45)
                    else:
                        bg_c = QColor(255, 255, 255, 42) if dark else QColor(0, 0, 0, 22)
                    hov_path = QPainterPath()
                    hov_path.addRoundedRect(b_rect, SF(6.0), SF(6.0))
                    painter.fillPath(hov_path, bg_c)
                if btn_id == "close" and is_hov:
                    ic_color = "#FF453A" if dark else "#D70015"
                elif is_hov:
                    ic_color = "#FFFFFF" if dark else "#1D1D1F"
                else:
                    ic_color = Theme.HUD_ICON if dark else Theme.ICON_COLOR
                ic_sz = SF(15.0)
                icon_rc = QRectF(
                    b_rect.center().x() - ic_sz * 0.5,
                    b_rect.center().y() - ic_sz * 0.5,
                    ic_sz,
                    ic_sz,
                )
                paint_vector_icon(painter, icon_name, ic_color, icon_rc)
                cur_x += btn_sz + gap
            painter.restore()

        # 6. 绘制缩放/透明度自适应深浅主题 HUD 胶囊提示（带平滑淡入淡出）
        if self._hud_text:
            painter.save()
            hud_alpha_t = (
                self._hud_t
                if (self._hud_anim.state() == QVariantAnimation.Running or self._hud_t > 0.02)
                else 1.0
            )
            painter.setOpacity(hud_alpha_t)
            hud_dy = (1.0 - hud_alpha_t) * SF(3.5)
            dark = is_dark_mode()
            font = make_font(12, bold=True)
            painter.setFont(font)
            fm = painter.fontMetrics()
            tw = fm.horizontalAdvance(self._hud_text) + S(28)
            th = S(30)
            hud_rect = QRectF(
                content_rect.center().x() - tw * 0.5,
                content_rect.center().y() - th * 0.5 + hud_dy,
                tw,
                th,
            )
            paint_hud_card(painter, hud_rect, th * 0.5, shadow=True, alpha=244, dark=dark)
            painter.setPen(QColor(Theme.DARK_TEXT if dark else Theme.TEXT_MAIN))
            painter.drawText(hud_rect, Qt.AlignCenter, self._hud_text)
            painter.restore()

    # ================= 鼠标与滚轮交互 =================
    def _map_to_image_coords(self, local_pt: QPoint) -> QPointF:
        """将窗口坐标映射回原始未缩放图像的像素坐标"""
        x = (local_pt.x() - self.shadow_pad) / max(0.05, self.scale_factor)
        y = (local_pt.y() - self.shadow_pad) / max(0.05, self.scale_factor)
        x = max(0.0, min(float(self.base_qimg.width()), x))
        y = max(0.0, min(float(self.base_qimg.height()), y))
        return QPointF(x, y)

    def _effective_tool_name(self) -> str:
        if self.current_tool == "arrow":
            return self.arrow_subtool
        if self.current_tool == "mosaic_brush":
            return self.mosaic_subtool
        return self.current_tool

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MiddleButton:
            # 鼠标中键一键关闭贴图
            self.close_pin()
            return

        if event.button() == Qt.LeftButton:
            # 优先检测右上角悬停快捷胶囊按钮点击
            if self._hover_btn_rects and not self.is_editing_mark:
                pt_f = QPointF(event.pos())
                for btn_id, b_rect in self._hover_btn_rects:
                    if b_rect.contains(pt_f):
                        if btn_id == "mark":
                            self.toggle_mark_edit_mode()
                        elif btn_id == "ocr":
                            self.run_ocr()
                        elif btn_id == "copy":
                            self.copy_to_clipboard()
                        elif btn_id == "close":
                            self.close_pin()
                        return

            if (
                self.is_editing_mark
                and self.current_tool
                and not self.is_thumbnail
                and self.rotation_deg % 360 == 0
                and not self.mirror_h
            ):
                img_pt = self._map_to_image_coords(event.pos())
                # 若点中已有标注（且非自由画笔），优先选中并支持拖拽微调
                if self.current_tool not in ("eraser", "pencil", "marker", "mosaic_brush"):
                    for i in range(len(self.annotations) - 1, -1, -1):
                        if self.annotations[i].hit_test(img_pt):
                            self.selected_annotation = self.annotations[i]
                            self._dragging_annotation = True
                            self._ann_drag_last_pt = img_pt
                            self._invalidate_cache()
                            self.setCursor(Qt.SizeAllCursor)
                            self.update()
                            return
                self.selected_annotation = None
                self._invalidate_cache()
                self._start_annotation_at(img_pt)
                return

            self._dragging_window = True
            self._drag_offset = event.globalPos() - self.pos()
            self.setCursor(Qt.SizeAllCursor)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self.is_editing_mark and not self._dragging_window and self._hover_btn_rects:
            pt_f = QPointF(event.pos())
            new_hov = ""
            for btn_id, b_rect in self._hover_btn_rects:
                if b_rect.contains(pt_f):
                    new_hov = btn_id
                    break
            if new_hov != self._hovered_btn_id:
                self._hovered_btn_id = new_hov
                self.setCursor(Qt.PointingHandCursor if new_hov else Qt.ArrowCursor)
                self.update()

        if self.is_editing_mark:
            img_pt = self._map_to_image_coords(event.pos())
            if self._dragging_annotation and self.selected_annotation is not None:
                delta = img_pt - self._ann_drag_last_pt
                self._ann_drag_last_pt = img_pt
                self.selected_annotation.translate(delta.x(), delta.y())
                self._invalidate_cache()
                self.update()
                return
            if self.active_item is not None:
                self._update_annotation_at(img_pt, bool(event.modifiers() & Qt.ShiftModifier))
                return

        if self._dragging_window and (event.buttons() & Qt.LeftButton):
            # 允许自由跨屏幕拖拽贴图，不做单屏幕硬钳制
            self.move(event.globalPos() - self._drag_offset)
            self._reposition_floating_bars()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            if self._dragging_annotation:
                self._dragging_annotation = False
                self._invalidate_cache()
                self.setCursor(Qt.CrossCursor if (self.is_editing_mark and self.current_tool) else Qt.ArrowCursor)
                self.update()
                return

            if self.is_editing_mark and self.active_item is not None:
                img_pt = self._map_to_image_coords(event.pos())
                self._finish_annotation_at(img_pt, bool(event.modifiers() & Qt.ShiftModifier))
                return

            self._dragging_window = False
            self.setCursor(Qt.CrossCursor if (self.is_editing_mark and self.current_tool) else Qt.ArrowCursor)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            if self.is_editing_mark:
                img_pt = self._map_to_image_coords(event.pos())
                for i in range(len(self.annotations) - 1, -1, -1):
                    ann = self.annotations[i]
                    if ann.tool == "arrow" and ann.hit_test(img_pt):
                        self._dragging_annotation = False
                        self.active_item = None
                        txt, ok = QInputDialog.getText(
                            self,
                            "箭头标注文本说明",
                            "请输入显示在箭头上的标注说明文字：",
                            text=ann.text,
                        )
                        if ok:
                            ann.text = txt.strip()
                            self._invalidate_cache()
                            self.update()
                            self.show_hud("已更新箭头标注文字" if ann.text else "已清除箭头文字")
                        return
            else:
                # 双击在缩略图模式与正常尺寸间平滑切换
                self.toggle_thumbnail_mode()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return

        mods = event.modifiers()
        if mods & Qt.ControlModifier:
            # Ctrl + 滚轮：无级调节贴图透明度 (15% ~ 100%)
            step = 0.05 if delta > 0 else -0.05
            self.opacity_level = max(0.15, min(1.0, self.opacity_level + step))
            self.show_hud(f"透明度: {int(round(self.opacity_level * 100))}%")
        elif mods & Qt.ShiftModifier:
            # Shift + 滚轮：90 度旋转贴图
            self.rotation_deg = (self.rotation_deg + (90 if delta > 0 else -90)) % 360
            self._invalidate_cache()
            self._update_window_geometry()
            self.show_hud(f"旋转: {self.rotation_deg}°")
        else:
            # 滚轮：以当前鼠标悬停位置为中心无级缩放 (15% ~ 500%)
            if self.is_thumbnail:
                self.is_thumbnail = False
            old_sz = self._content_size()
            factor = 1.12 if delta > 0 else (1.0 / 1.12)
            self.scale_factor = max(0.15, min(5.0, self.scale_factor * factor))
            self._update_window_geometry(zoom_pivot_global=event.globalPos(), old_size=old_sz)
            self.show_hud(f"缩放: {int(round(self.scale_factor * 100))}%")

    def contextMenuEvent(self, event) -> None:
        # 图像贴图标注时，点击右键自动选择鼠标指向的文本范围进行标注
        if (
            self.is_editing_mark
            and self.current_tool in ("rect", "ellipse", "highlight", "marker", "mosaic_brush", "mosaic_rect")
            and not (QApplication.keyboardModifiers() & Qt.ShiftModifier)
        ):
            img_pt = self._map_to_image_coords(event.pos())
            box = RecognitionEngine.detect_text_region_at_point(self.base_qimg, img_pt)
            if not box.isEmpty():
                eff_tool = self._effective_tool_name()
                if eff_tool in ("marker", "pencil"):
                    target_tool = "highlight"
                elif eff_tool == "mosaic_brush":
                    target_tool = "mosaic_rect"
                else:
                    target_tool = eff_tool
                item = AnnotationItem(
                    tool=target_tool,
                    color=self.current_color,
                    width=self.current_width,
                    fill=self.is_filled,
                    start=box.topLeft(),
                    end=box.bottomRight(),
                    mosaic_mode=self.mosaic_mode,
                )
                self.annotations.append(item)
                self.redo_stack.clear()
                self._invalidate_cache()
                self.update()
                self.show_hud("已自动框选文本范围")
                return

        menu = MacVectorMenu(self)
        reference_handler = getattr(self, 'reference_handler', None)
        if reference_handler:
            menu.add_vector_action("paste_pin", "加入参考画布", lambda: reference_handler(self.render_flattened_qimage()))
            menu.addSeparator()
        if self.source_path:
            from search_core.interop import ShellInterop
            menu.add_vector_action("save", "定位来源文件", lambda: ShellInterop.open_folder_and_select_item(self.source_path))
            menu.add_vector_action("copy", "复制文件路径", lambda: QApplication.clipboard().setText(self.source_path))
            menu.addSeparator()

        act_edit = menu.add_vector_action(
            "pencil",
            "开启/关闭贴图标注\tSpace",
            self.toggle_mark_edit_mode,
        )
        act_edit.setCheckable(True)
        act_edit.setChecked(self.is_editing_mark)

        menu.add_vector_action(
            "ocr",
            "多语种离线 OCR 识字\tO",
            self.run_ocr,
        )

        menu.add_vector_action(
            "translate",
            "图像/文本翻译\tCtrl+Q",
            self.run_translate,
            accent=True,
        )

        menu.add_vector_action(
            "table",
            "识别表格为 Excel\tShift+Q",
            self.run_table_recognize,
            accent=True,
        )

        menu.add_vector_action(
            "latex",
            "识别数学公式 LaTeX\tShift+F",
            self.run_latex_recognize,
            accent=True,
        )

        menu.add_vector_action(
            "barcode",
            "识别工业条码/二维码\tShift+B",
            self.run_barcode_recognize,
            accent=True,
        )

        menu.addSeparator()

        menu.add_vector_action(
            "copy",
            "复制图像到剪贴板\tCtrl+C",
            self.copy_to_clipboard,
        )

        if self.raw_text:
            menu.add_vector_action(
                "text",
                "复制原始文本内容",
                lambda: QApplication.clipboard().setText(self.raw_text),
            )

        menu.add_vector_action(
            "save",
            "快速保存图片\tCtrl+S",
            self.save_to_file,
        )
        menu.add_vector_action("save", "另存为图片（选择目录）...", self.save_as_file)

        menu.add_vector_action(
            "save",
            "保存编码预览与 PDF 选项...\tCtrl+Shift+S",
            self.open_save_preview,
            accent=True,
        )

        menu.addSeparator()

        menu.add_vector_action(
            "",
            f"重置缩放为 100% (当前 {int(round(self.scale_factor * 100))}%)",
            self.reset_scale,
        )

        act_thumb = menu.add_vector_action(
            "",
            "切换紧凑缩略图模式\t双击",
            self.toggle_thumbnail_mode,
        )
        act_thumb.setCheckable(True)
        act_thumb.setChecked(self.is_thumbnail)

        menu.add_vector_action(
            "",
            "顺时针旋转 90°\tShift+滚轮",
            self.rotate_90,
        )

        act_mirror = menu.add_vector_action(
            "",
            "水平镜像翻转\tH",
            self.toggle_mirror_h,
        )
        act_mirror.setCheckable(True)
        act_mirror.setChecked(self.mirror_h)

        act_gray = menu.add_vector_action(
            "",
            "切换灰度图模式\tG",
            self.toggle_grayscale,
        )
        act_gray.setCheckable(True)
        act_gray.setChecked(self.is_grayscale)

        act_border = menu.add_vector_action(
            "",
            "显示彩色外边框\tB",
            self.toggle_border,
        )
        act_border.setCheckable(True)
        act_border.setChecked(self.show_border)

        menu.addSeparator()

        act_top = menu.add_vector_action(
            "",
            "始终置顶窗口",
            self.toggle_topmost,
        )
        act_top.setCheckable(True)
        act_top.setChecked(self.is_topmost)

        act_through = menu.add_vector_action(
            "",
            "开启鼠标穿透\tCtrl+Shift+M",
            lambda: self.set_mouse_through(not self.is_mouse_through),
        )
        act_through.setCheckable(True)
        act_through.setChecked(self.is_mouse_through)

        act_norecord = menu.add_vector_action(
            "",
            "防截屏/录屏隐身模式",
            self.toggle_not_record,
        )
        act_norecord.setCheckable(True)
        act_norecord.setChecked(self.is_not_record)

        menu.addSeparator()

        menu.add_vector_action(
            "close",
            "销毁此贴图\tEsc / 中键",
            self.close_pin,
            danger=True,
        )

        menu.exec_(event.globalPos())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape:
            if self.is_editing_mark:
                self.toggle_mark_edit_mode()
            else:
                self.close_pin()
        elif key in (Qt.Key_Delete, Qt.Key_Backspace) and self.selected_annotation is not None:
            if self.selected_annotation in self.annotations:
                self.annotations.remove(self.selected_annotation)
                self.redo_stack.append(self.selected_annotation)
            self.selected_annotation = None
            self._invalidate_cache()
            self.update()
        elif key == Qt.Key_Space:
            self.toggle_mark_edit_mode()
        elif key == Qt.Key_C and (mods & Qt.ControlModifier):
            self.copy_to_clipboard()
        elif key == Qt.Key_S and (mods & Qt.ControlModifier) and (mods & Qt.ShiftModifier):
            self.open_save_preview()
        elif key == Qt.Key_S and (mods & Qt.ControlModifier):
            self.save_to_file()
        elif key == Qt.Key_Q and (mods & Qt.ControlModifier):
            self.run_translate()
        elif key == Qt.Key_Q and (mods & Qt.ShiftModifier):
            self.run_table_recognize()
        elif key == Qt.Key_F and (mods & Qt.ShiftModifier):
            self.run_latex_recognize()
        elif key == Qt.Key_B and (mods & Qt.ShiftModifier):
            self.run_barcode_recognize()
        elif key == Qt.Key_Z and (mods & Qt.ControlModifier):
            self.undo_annotation()
        elif key == Qt.Key_Y and (mods & Qt.ControlModifier):
            self.redo_annotation()
        elif key == Qt.Key_O and not (mods & Qt.ControlModifier):
            self.run_ocr()
        elif key == Qt.Key_B and not (mods & Qt.ControlModifier):
            self.toggle_border()
        elif key == Qt.Key_H and not (mods & Qt.ControlModifier):
            self.toggle_mirror_h()
        elif key == Qt.Key_G and not (mods & Qt.ControlModifier):
            self.toggle_grayscale()

    # ================= 二次标注实现 (PinWindowMarkEdit) =================
    def toggle_mark_edit_mode(self) -> None:
        if self.is_thumbnail:
            self.toggle_thumbnail_mode()
        if self.rotation_deg % 360 != 0 or self.mirror_h:
            self.rotation_deg = 0
            self.mirror_h = False
            self._invalidate_cache()
            self._update_window_geometry()

        self.is_editing_mark = not self.is_editing_mark
        self._invalidate_cache()
        if self.is_editing_mark:
            self._ensure_mosaic_cache()
            if self.actions_bar is None:
                self.actions_bar = ActionsBar(None, compact_mode=True)
                self.actions_bar.setWindowFlags(
                    Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                )
                self.actions_bar.toolSelected.connect(self._on_bar_tool_selected)
                self.actions_bar.actionTriggered.connect(self._on_bar_action_triggered)
                self.actions_bar.barDragged.connect(self._on_bar_dragged)

                palette_colors = self.config.get("Mark.PaletteColors", Theme.PALETTE_COLORS)
                self.palette_bar = ColorPalette(palette_colors, self.current_color, None)
                self.palette_bar.setWindowFlags(
                    Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                )
                self.palette_bar.colorChanged.connect(lambda c: setattr(self, "current_color", c))
                self.palette_bar.widthChanged.connect(lambda w: setattr(self, "current_width", w))
                self.palette_bar.fillToggled.connect(lambda f: setattr(self, "is_filled", f))
                self.palette_bar.mosaicModeChanged.connect(lambda m: setattr(self, "mosaic_mode", m))
                self.palette_bar.subToolChanged.connect(self._on_subtool_changed)

            self.actions_bar.apply_theme()
            if self.palette_bar:
                self.palette_bar.apply_theme()
            self.actions_bar.show()
            self.actions_bar.select_tool_programmatically("rect")
            self._reposition_floating_bars()
            self.show_hud("已进入贴图标注模式")
        else:
            self.current_tool = ""
            self.selected_annotation = None
            if self.actions_bar:
                self.actions_bar.hide()
            if self.palette_bar:
                self.palette_bar.hide()
            self.setCursor(Qt.ArrowCursor)
            self.show_hud("已退出贴图标注")
        self.update()

    def _on_subtool_changed(self, subtool: str) -> None:
        if subtool in ("arrow", "line"):
            self.arrow_subtool = subtool
        elif subtool in ("mosaic_brush", "mosaic_rect"):
            self.mosaic_subtool = subtool

    def _on_bar_dragged(self, delta: QPoint) -> None:
        if self.actions_bar:
            self.actions_bar.move(self.actions_bar.pos() + delta)
            if self.palette_bar and self.palette_bar.isVisible():
                self.palette_bar.move(self.palette_bar.pos() + delta)

    def _reposition_floating_bars(self) -> None:
        if not self.is_editing_mark or self.actions_bar is None:
            return
        self.actions_bar.adjustSize()
        bar_w = self.actions_bar.width()
        bar_h = self.actions_bar.height()

        cx = self.x() + self.width() // 2
        cy = self.y() + self.height() // 2
        mon_rc = get_monitor_rect_at(cx, cy)
        mx, my, mw, mh = mon_rc.x(), mon_rc.y(), mon_rc.width(), mon_rc.height()

        bar_x = self.x() + self.shadow_pad
        bar_x = max(mx + S(6), min(bar_x, mx + mw - bar_w - S(6)))
        bar_y = self.y() + self.height() - self.shadow_pad + S(4)
        if bar_y + bar_h + S(48) > my + mh:
            bar_y = max(my + S(6), self.y() + self.shadow_pad - bar_h - S(4))

        self.actions_bar.move(bar_x, bar_y)
        if self.palette_bar and self.palette_bar.isVisible():
            self.palette_bar.adjustSize()
            pal_x = max(mx + S(6), min(bar_x, mx + mw - self.palette_bar.width() - S(6)))
            self.palette_bar.move(pal_x, bar_y + bar_h + S(4))

    def _on_bar_tool_selected(self, tool_name: str) -> None:
        self.current_tool = tool_name
        self.selected_annotation = None
        self._invalidate_cache()
        self.setCursor(Qt.CrossCursor if tool_name else Qt.ArrowCursor)
        if self.palette_bar:
            if tool_name and tool_name != "eraser":
                self.palette_bar.configure_for_tool(tool_name)
                self.palette_bar.show()
                self._reposition_floating_bars()
            else:
                self.palette_bar.hide()
        self.update()

    def _on_bar_action_triggered(self, action_name: str) -> None:
        if action_name == "undo":
            self.undo_annotation()
        elif action_name == "redo":
            self.redo_annotation()
        elif action_name == "save":
            self.save_to_file()
        elif action_name == "copy":
            self.copy_to_clipboard()
            self.toggle_mark_edit_mode()
        elif action_name == "close":
            self.toggle_mark_edit_mode()

    def _start_annotation_at(self, pt: QPointF) -> None:
        eff_tool = self._effective_tool_name()
        if eff_tool == "eraser":
            for i in range(len(self.annotations) - 1, -1, -1):
                if self.annotations[i].hit_test(pt):
                    removed = self.annotations.pop(i)
                    self.redo_stack.append(removed)
                    self._invalidate_cache()
                    self.update()
                    break
            return

        if eff_tool == "text":
            txt, ok = QInputDialog.getText(self, "添加贴图文字标注", "请输入标注文字：")
            if ok and txt.strip():
                item = AnnotationItem(
                    tool="text",
                    color=self.current_color,
                    width=self.current_width,
                    start=pt,
                    end=pt,
                    text=txt.strip(),
                    font_size=max(14, 12 + self.current_width * 2),
                )
                self.annotations.append(item)
                self.redo_stack.clear()
                self._invalidate_cache()
                self.update()
            return

        self.active_item = AnnotationItem(
            tool=eff_tool,
            color=self.current_color,
            width=self.current_width,
            fill=self.is_filled,
            start=pt,
            end=pt,
            points=[pt],
            serial_num=self.serial_counter if eff_tool == "serial" else 1,
            mosaic_mode=self.mosaic_mode,
        )
        self.update()

    def _update_annotation_at(self, pt: QPointF, shift_pressed: bool = False) -> None:
        if self.active_item is None:
            return
        if shift_pressed:
            pt = apply_shift_constraint(self.active_item.tool, self.active_item.start, pt)
        self.active_item.end = pt
        if self.active_item.tool in ("pencil", "marker", "mosaic_brush"):
            self.active_item.points.append(pt)
        self.update()

    def _finish_annotation_at(self, pt: QPointF, shift_pressed: bool = False) -> None:
        if self.active_item is None:
            return
        if shift_pressed:
            pt = apply_shift_constraint(self.active_item.tool, self.active_item.start, pt)
        self.active_item.end = pt
        if self.active_item.tool == "serial":
            self.serial_counter += 1
        self.annotations.append(self.active_item)
        self.redo_stack.clear()
        self.active_item = None
        self._invalidate_cache()
        self.update()

    def undo_annotation(self) -> None:
        if self.annotations:
            item = self.annotations.pop()
            if item.tool == "serial":
                self.serial_counter = max(1, self.serial_counter - 1)
            self.redo_stack.append(item)
            self.selected_annotation = None
            self._invalidate_cache()
            self.update()

    def redo_annotation(self) -> None:
        if self.redo_stack:
            item = self.redo_stack.pop()
            if item.tool == "serial":
                self.serial_counter = max(self.serial_counter, item.serial_num + 1)
            self.annotations.append(item)
            self._invalidate_cache()
            self.update()

    # ================= 贴图功能动作 =================
    def toggle_thumbnail_mode(self) -> None:
        self.is_thumbnail = not self.is_thumbnail
        self._update_window_geometry()
        self.show_hud("缩略图" if self.is_thumbnail else f"{int(round(self.scale_factor * 100))}%")

    def reset_scale(self) -> None:
        self.is_thumbnail = False
        self.scale_factor = 1.0
        self.rotation_deg = 0
        self.mirror_h = False
        self.is_grayscale = False
        self._invalidate_cache()
        self._update_window_geometry()
        self.show_hud("100%")

    def rotate_90(self) -> None:
        self.rotation_deg = (self.rotation_deg + 90) % 360
        self._invalidate_cache()
        self._update_window_geometry()
        self.show_hud(f"旋转: {self.rotation_deg}°")

    def toggle_mirror_h(self) -> None:
        self.mirror_h = not self.mirror_h
        self._invalidate_cache()
        self.update()
        self.show_hud("已水平镜像" if self.mirror_h else "已恢复正向")

    def toggle_grayscale(self) -> None:
        self.is_grayscale = not self.is_grayscale
        self._invalidate_cache()
        self.update()
        self.show_hud("已切换为灰度图" if self.is_grayscale else "已恢复彩色原图")

    def toggle_border(self) -> None:
        self.show_border = not self.show_border
        self.update()
        self.show_hud("显示外框" if self.show_border else "隐藏外框")

    def toggle_topmost(self) -> None:
        self.is_topmost = not self.is_topmost
        WindowSystem.set_window_topmost(int(self.winId()), self.is_topmost)
        self.show_hud("已置顶" if self.is_topmost else "取消置顶")

    def set_mouse_through(self, ignore: bool) -> None:
        self.is_mouse_through = ignore
        if ignore:
            self.opacity_level = min(self.opacity_level, 0.72)
        else:
            self.opacity_level = 1.0
        WindowSystem.set_window_ignore_mouse(int(self.winId()), ignore)
        self.show_hud("鼠标穿透已开启" if ignore else "鼠标穿透已关闭")
        self.update()

    def toggle_not_record(self) -> None:
        self.is_not_record = not self.is_not_record
        ok = WindowSystem.set_window_not_record(int(self.winId()), self.is_not_record)
        if ok:
            self.show_hud("防录屏已开启" if self.is_not_record else "防录屏已关闭")
        else:
            self.show_hud("当前系统不支持防录屏属性")

    def copy_to_clipboard(self) -> None:
        flat = self.render_flattened_qimage()
        QApplication.clipboard().setImage(flat)
        self.show_hud("已复制到剪贴板")

    def save_to_file(self) -> None:
        if self.save_handler:
            self.save_handler(self.render_flattened_qimage(), self._on_saved_file)
            return
        default_name = f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}.png"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "保存贴图",
            default_name,
            "PNG 高清无损 (*.png);;JPEG 图像 (*.jpg *.jpeg);;WebP 图像 (*.webp)",
        )
        if path:
            flat = self.render_flattened_qimage()
            quality = int(self.config.get("Capture.SaveQuality", 100))
            flat.save(path, None, quality)
            self.show_hud("已保存成功")

    def save_as_file(self):
        if self.save_as_handler:
            self.save_as_handler(self.render_flattened_qimage(), self._on_saved_file)
        else:
            self.save_to_file()

    def _on_saved_file(self, path: str) -> None:
        self.source_path = path
        if self.history_path:
            self.config.history_store.update(self.history_path, saved_path=path)
        self.show_hud("已保存成功")

    def run_ocr(self) -> None:
        flat = self.render_flattened_qimage()
        dlg = OcrResultDialog("", flat, self, config=self.config,
                              history_path=self.history_path, auto_start=True)
        dlg.historyUpdated.connect(lambda path: setattr(self, "history_path", path))
        set_dialog_anchor(dlg, self.geometry())
        dlg.exec_()

    def _apply_pinned_pro_image(self, qimg: QImage, hud_msg: str = "已更新渲染贴图") -> None:
        if qimg is None or qimg.isNull():
            return
        self.base_qimg = qimg.copy()
        self.annotations.clear()
        self.redo_stack.clear()
        self.selected_annotation = None
        self._invalidate_cache()
        self._update_window_geometry()
        self.update()
        self.show_hud(hud_msg, 1800)

    def run_translate(self) -> None:
        self.show_hud("正在识别并启动图像翻译...", 1500)
        QApplication.processEvents()
        flat = self.render_flattened_qimage()
        dlg = TranslateDialog(
            flat,
            "",
            on_pin_image=lambda img: self._apply_pinned_pro_image(img, "已切换为原位译文贴图"),
            parent=self,
            config=self.config, history_path=self.history_path,
        )
        dlg.historyUpdated.connect(lambda path: setattr(self, "history_path", path))
        set_dialog_anchor(dlg, self.geometry())
        dlg.exec_()

    def run_table_recognize(self) -> None:
        self.show_hud("正在智能解析表格结构...", 1500)
        QApplication.processEvents()
        flat = self.render_flattened_qimage()
        dlg = TableRecognizeDialog(flat, "", self)
        set_dialog_anchor(dlg, self.geometry())
        dlg.exec_()

    def run_latex_recognize(self) -> None:
        self.show_hud("正在识别数学公式 LaTeX...", 1500)
        QApplication.processEvents()
        flat = self.render_flattened_qimage()
        dlg = LatexFormulaDialog(
            flat,
            "",
            on_pin_image=lambda img: self._apply_pinned_pro_image(img, "已生成 LaTeX 数学公式贴图"),
            parent=self,
        )
        set_dialog_anchor(dlg, self.geometry())
        dlg.exec_()

    def run_barcode_recognize(self) -> None:
        self.show_hud("正在扫描工业条码与二维码...", 1500)
        QApplication.processEvents()
        flat = self.render_flattened_qimage()
        dlg = BarcodeDialog(flat, "", self)
        set_dialog_anchor(dlg, self.geometry())
        dlg.exec_()

    def open_save_preview(self) -> None:
        flat = self.render_flattened_qimage()
        dlg = SavePreviewDialog(flat, self)
        set_dialog_anchor(dlg, self.geometry())
        if dlg.exec_() == QDialog.Accepted:
            self.show_hud("已按预览参数导出保存", 1600)

    def close_pin(self) -> None:
        if self.actions_bar:
            self.actions_bar.close()
        if self.palette_bar:
            self.palette_bar.close()
        self.closed.emit(self)
        self.close()

    @staticmethod
    def create_from_text(text: str, pos: QPoint, config: ConfigManager) -> "PinWindow":
        """文本与色卡贴图：当剪贴板为文本或颜色代码时，生成精美的文本/色卡贴图"""
        stripped = text.strip()
        # 判断是否为 HEX 颜色值 (如 #1890ff) -> 生成 PinWindowColor 色卡贴图
        if stripped.startswith("#") and len(stripped) in (4, 7) and all(c in "0123456789abcdefABCDEF#" for c in stripped):
            w, h = S(248), S(124)
            qimg = QImage(w, h, QImage.Format_ARGB32)
            qimg.fill(QColor("#ffffff"))
            p = QPainter(qimg)
            p.setRenderHint(QPainter.Antialiasing, True)
            swatch_c = QColor(stripped)
            p.fillRect(QRectF(0, 0, w, S(76)), swatch_c)
            p.setPen(QColor("#262626"))
            font_hex = QFont(Theme.FONT_MONO)
            font_hex.setPixelSize(S(14))
            font_hex.setBold(True)
            p.setFont(font_hex)
            rgb_str = f"RGB({swatch_c.red()}, {swatch_c.green()}, {swatch_c.blue()})"
            p.drawText(QRectF(S(14), S(80), w - S(28), S(20)), Qt.AlignLeft | Qt.AlignVCenter, stripped.upper())
            p.setPen(QColor("#595959"))
            font_rgb = QFont(Theme.FONT_MONO)
            font_rgb.setPixelSize(S(11))
            p.setFont(font_rgb)
            p.drawText(QRectF(S(14), S(98), w - S(28), S(18)), Qt.AlignLeft | Qt.AlignVCenter, rgb_str)
            p.end()
            return PinWindow(qimg, pos, config, pin_type="color", raw_text=stripped)

        # 普通多行文本 -> 渲染为雅致卡片贴图 (PinWindowText)
        lines = stripped.splitlines()[:28] or [" "]
        font = QFont(Theme.FONT_UI)
        font.setPixelSize(S(13))
        fm = QFontMetrics(font)
        max_w = max([fm.horizontalAdvance(line) for line in lines] + [S(180)])
        line_h = fm.height() + S(7)

        card_w = min(S(680), max(S(240), max_w + S(36)))
        card_h = min(S(720), max(S(84), len(lines) * line_h + S(36)))

        qimg = QImage(card_w, card_h, QImage.Format_ARGB32)
        qimg.fill(QColor("#fffef9"))
        p = QPainter(qimg)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        # 顶部装饰细条
        p.fillRect(QRectF(0, 0, card_w, S(4)), QColor(Theme.BRAND_BLUE))
        p.setPen(QColor("#262626"))
        p.setFont(font)
        y = S(18) + fm.ascent()
        for line in lines:
            p.drawText(S(18), y, line)
            y += line_h
        p.end()
        return PinWindow(qimg, pos, config, pin_type="text", raw_text=stripped)
