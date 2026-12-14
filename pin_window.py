# -*- coding: utf-8 -*-
"""
LumiPin 桌面置顶贴图与离线 OCR 弹窗。
支持图像、文本和色卡贴图，以及缩放、透明度、二次标注和鼠标穿透。
"""

from dataclasses import replace
import time
from typing import Callable, List, Optional
from weakref import ref
from PyQt5.QtCore import QEasingCurve, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer, QVariantAnimation, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QContextMenuEvent,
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
from annotation_canvas import AnnotationHistory, AnnotationItem, AnnotationRenderer, apply_shift_constraint, fit_text_annotation
from config_manager import ConfigManager
from window_layout import clamp_window_rect, set_dialog_anchor, ContentResultEdit, toolbar_positions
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
                 parent: Optional[QWidget] = None, config=None, history_path="", auto_start=False,
                 *, on_pin_image: Optional[Callable[[QImage], None]] = None):
        super().__init__(parent)
        self.preview_qimg = preview_qimg
        self.config = config
        self.history_path = history_path
        self._on_pin_image = on_pin_image
        self._recognized_source = ("", [])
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
        self.lang_combo.setVisible(self.preview_lbl is not None)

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
        self.retry_btn.setVisible(self.preview_lbl is not None)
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
        self._update_stats()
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
        self._update_text_actions()
        self.retry_btn.setVisible(not busy and self.preview_lbl is not None)
        self.cancel_btn.setVisible(busy)
        self._content_timer.start()
        if busy:
            self.char_count_lbl.setText("正在本机识别…")

    def _cancel_recognition(self):
        self.task.cancel()
        self.char_count_lbl.setText("已取消识别")

    def _recognized(self, result):
        text, layout, path = result
        if not text:
            self.char_count_lbl.setText(
                "未识别到文字，已保留当前结果。" if self.editor.toPlainText().strip()
                else "未识别到文字，请调整选区后重试。"
            )
            return
        self._recognized_source = (text, layout)
        self.editor.setPlainText(text)
        if path:
            self._update_history_path(path)
        elif self.config:
            self.char_count_lbl.setText("识别完成；历史未保存，可复制文字")

    def _update_history_path(self, path):
        self.history_path = path
        self.historyUpdated.emit(path)

    def done(self, result):
        self.task.close()
        self._content_timer.stop()
        super().done(result)

    def _update_stats(self) -> None:
        stripped = self.editor.toPlainText().strip()
        line_cnt = len(stripped.splitlines()) if stripped else 0
        self.char_count_lbl.setText(f"共 {line_cnt} 行 · {len(stripped)} 个字符")
        self._update_text_actions()

    def _update_text_actions(self) -> None:
        available = not self.task.busy and bool(self.editor.toPlainText().strip())
        self.copy_btn.setEnabled(available)
        self.trans_btn.setEnabled(available)

    def _on_lang_changed(self) -> None:
        if self.preview_qimg is None or self.preview_qimg.isNull():
            return
        lang_code = self.lang_combo.currentData() or "auto"
        image = self.preview_qimg.copy()
        config, path = self.config, self.history_path
        history = config.history_store if config else None
        max_count = config.get("Pin.MaxHistoryCount", 25) if config else 25
        def work(cancel):
            text, layout = recognize_image(image, lang_code, cancel)
            saved = record_recognition(history, image, text, path, max_count=max_count, cancel=cancel)
            return text, layout, saved
        self.task.start(work)

    def _open_translate(self) -> None:
        text = self.editor.toPlainText()
        if self.task.busy or not text.strip():
            return
        image = self.preview_qimg if self.preview_lbl is not None else QImage()
        dlg = TranslateDialog(image, initial_text=text, parent=self,
                              config=self.config, history_path=self.history_path,
                              on_pin_image=self._on_pin_image, recognized_source=self._recognized_source)
        dlg.historyUpdated.connect(self._update_history_path)
        if self._on_pin_image is not None:
            dlg.pinTranslatedRequested.connect(self.accept)
        dlg.exec_()

    def _copy_all(self) -> None:
        text = self.editor.toPlainText()
        if self.task.busy or not text.strip():
            return
        QApplication.clipboard().setText(text)
        self.accept()


def _pin_size(width, height, scale):
    # 最小可拖动尺寸只约束长边。单独把短边拉到 36 会把细长的界面切图拉变形。
    scale = max(scale, S(36) / max(width, height, 1))
    return QSize(max(1, round(width * scale)), max(1, round(height * scale)))


def file_pin_layout(images, anchor, area):
    """按复制顺序排放独立贴图。优先完整显示，缩放只影响窗口，不改变源像素。"""
    pad = S(12)
    minimum = S(36)
    count = len(images)
    best = None
    for columns in range(1, count + 1):
        rows = (count + columns - 1) // columns
        width = area.width() // columns - 2 * pad
        height = area.height() // rows - 2 * pad
        if min(width, height) < minimum:
            continue
        cells = []
        for _, image in images:
            scale = min(1., width / image.width(), height / image.height())
            size = _pin_size(image.width(), image.height(), scale)
            cells.append((size.width(), size.height(), scale))
        # 用实际图片尺寸收紧每一列和每一行，避免小图散落在整个屏幕上。
        widths = [max(w for w, _, _ in cells[i::columns]) + 2 * pad for i in range(columns)]
        heights = [max(h for _, h, _ in cells[i:i+columns]) + 2 * pad for i in range(0, count, columns)]
        score = (sum(w * h for w, h, _ in cells), -sum(widths) * sum(heights),
                 -abs(sum(widths) / sum(heights) - area.width() / area.height()))
        if best is None or score > best[0]:
            best = score, cells, widths, heights
    if best is None:
        raise ValueError('当前屏幕放不下这批贴图，请分批贴图')
    _, cells, widths, heights = best
    block = QRect(anchor - QPoint(pad, pad), QSize(sum(widths), sum(heights)))
    origin = clamp_window_rect(block, area).topLeft()
    placements = []
    for i, (w, h, scale) in enumerate(cells):
        row, column = divmod(i, len(widths))
        x = sum(widths[:column]) + (widths[column] - w) // 2
        y = sum(heights[:row]) + (heights[row] - h) // 2
        placements.append((origin + QPoint(x, y), scale))
    return placements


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
        *, initial_scale: float = 1.0,
    ):
        super().__init__(None)
        self.config = config
        self.source_path = ""
        self.history_path = ""
        self._closed = False
        self.save_as_handler = None
        self.save_handler = None
        self.create_pin_handler = None
        self.pin_type = pin_type
        self.raw_text = raw_text
        self.base_qimg = qimage.copy()
        self.annotations: List[AnnotationItem] = [a.clone() for a in (annotations or [])]
        self.annotation_history = AnnotationHistory(self.annotations)
        self.shadow_pad = S(12)

        # 普通标注无需滤镜，马赛克按实际使用的模式建立缓存。
        self.mosaic_pixel_qimg: Optional[QImage] = None
        self.mosaic_blur_qimg: Optional[QImage] = None
        self._mosaic_orientation = None
        self._edit_base = None
        self._cached_pixmap: Optional[QPixmap] = None
        self._cached_with_highlight: bool = False

        self.scale_factor = initial_scale
        self._minimum_scale = min(0.15, initial_scale)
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
        self.active_item: Optional[AnnotationItem] = None
        self.selected_annotation: Optional[AnnotationItem] = None
        self._dragging_annotation: bool = False
        self._drag_original = None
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
        if not self.is_editing_mark:
            self._edit_base = None

    def _view_transform(self):
        """同一矩阵用于贴图像素、矢量标注和鼠标反算。历史记录始终保留原图坐标。"""
        transform = QTransform().rotate(self.rotation_deg).scale(-1 if self.mirror_h else 1, 1)
        return QImage.trueMatrix(transform, self.base_qimg.width(), self.base_qimg.height())

    def _oriented_base(self):
        # Qt 合并镜像与四分之一圈旋转时会走预乘路径，低透明度像素的 RGB 会丢精度。
        # 分两步做无插值的像素搬移。只在标注期间复用结果，避免每次移动鼠标都转换整图。
        key = self.base_qimg.cacheKey(), self.mirror_h, self.rotation_deg
        if self._edit_base is not None and self._edit_base[0] == key:
            return self._edit_base[1]
        self._edit_base = None
        image = self.base_qimg.mirrored(True, False) if self.mirror_h else self.base_qimg
        if self.rotation_deg:
            image = image.transformed(QTransform().rotate(self.rotation_deg))
        if self.is_editing_mark and image is not self.base_qimg:
            self._edit_base = key, image
        return image

    def _view_annotation(self, item, transform):
        if transform.isIdentity() and item.tool != 'text':
            return item
        # 只转换坐标，文字、箭头说明和序号在当前视图中始终正向阅读。
        shown = replace(item, start=transform.map(item.start), end=transform.map(item.end),
                        points=[transform.map(p) for p in item.points])
        if shown.tool == 'text':
            size = transform.mapRect(QRectF(self.base_qimg.rect())).size()
            # 旋转后的窄边可能需要更多行。仅对显示副本缩字，转回后仍按原字号绘制。
            while not fit_text_annotation(shown, size) and shown.font_size > 1:
                shown.font_size = max(1, int(shown.font_size * .9))
                shown.start, shown.end = transform.map(item.start), transform.map(item.end)
        return shown

    def _hits_annotation(self, item, point):
        if item.tool == 'text' or (item.tool == 'arrow' and item.text):
            transform = self._view_transform()
            return self._view_annotation(item, transform).hit_test(transform.map(point))
        return item.hit_test(point)

    def _ensure_mosaic_cache(self, base) -> None:
        orientation = (self.rotation_deg, self.mirror_h)
        if self._mosaic_orientation != orientation:
            self.mosaic_pixel_qimg = self.mosaic_blur_qimg = None
            self._mosaic_orientation = orientation
        modes = {item.mosaic_mode for item in (*self.annotations, self.active_item)
                 if item is not None and item.tool in ("mosaic_brush", "mosaic_rect")}
        if not modes:
            return
        block_sz = int(self.config.get("Mark.Mosaic.BlockSize", 12))
        if modes - {"blur", "smart_erase"} and self.mosaic_pixel_qimg is None:
            self.mosaic_pixel_qimg = ImageVisionEngine.build_mosaic_cache(base, block_sz, "pixelate")
        if "blur" in modes and self.mosaic_blur_qimg is None:
            self.mosaic_blur_qimg = ImageVisionEngine.build_mosaic_cache(base, block_sz, "blur")

    def render_flattened_qimage(self, include_selection_highlight: bool = False) -> QImage:
        """将底图与当前所有二次标注合并输出为最终高清 QImage"""
        transform = self._view_transform()
        base = self._oriented_base()
        out = QImage(base)
        selected = None
        if self.annotations or self.active_item:
            self._ensure_mosaic_cache(base)
            annotations = []
            for item in self.annotations:
                shown = self._view_annotation(item, transform)
                annotations.append(shown)
                if include_selection_highlight and item is self.selected_annotation:
                    selected = shown
            active = self._view_annotation(self.active_item, transform) if self.active_item else None
            p = QPainter(out)
            AnnotationRenderer.render_all(
                p,
                annotations,
                base,
                self.mosaic_pixel_qimg,
                self.mosaic_blur_qimg,
                QPointF(0, 0),
                active,
                selected if not self.is_grayscale else None,
            )
            p.end()
        if self.is_grayscale:
            # Grayscale8 没有透明通道。以合并标注后的透明度为准，保留柔边和镂空。
            alpha = out.convertToFormat(QImage.Format_Alpha8) if out.hasAlphaChannel() else None
            out = out.convertToFormat(QImage.Format_Grayscale8).convertToFormat(QImage.Format_ARGB32)
            if alpha is not None:
                out.setAlphaChannel(alpha)
            if selected is not None:
                brc = selected.bounding_rect()
                if not brc.isEmpty():
                    p = QPainter(out)
                    p.setRenderHint(QPainter.Antialiasing, True)
                    p.setPen(QPen(QColor("#0A84FF"), 1.2, Qt.DashLine))
                    p.setBrush(Qt.NoBrush)
                    p.drawRoundedRect(brc, 3.0, 3.0)
                    p.end()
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
        return _pin_size(bw, bh, self.scale_factor)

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
        size = self._content_size()
        transform = self._view_transform()
        area = transform.mapRect(QRectF(self.base_qimg.rect()))
        x = (local_pt.x() - self.shadow_pad) * area.width() / size.width()
        y = (local_pt.y() - self.shadow_pad) * area.height() / size.height()
        return transform.inverted()[0].map(QPointF(max(0., min(area.width(), x)), max(0., min(area.height(), y))))

    def _can_mark_image(self) -> bool:
        return self.is_editing_mark and bool(self.current_tool) and not self.is_thumbnail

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

            if self._can_mark_image():
                img_pt = self._map_to_image_coords(event.pos())
                # 若点中已有标注（且非自由画笔），优先选中并支持拖拽微调
                if self.current_tool not in ("eraser", "pencil", "marker", "mosaic_brush"):
                    for i in range(len(self.annotations) - 1, -1, -1):
                        if self._hits_annotation(self.annotations[i], img_pt):
                            self.selected_annotation = self.annotations[i]
                            self._sync_selected_style()
                            self._dragging_annotation = True
                            self._drag_original = self.selected_annotation.clone()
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
                self._move_selected_to(img_pt)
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

    def _move_selected_to(self, point):
        delta = point - self._ann_drag_last_pt
        if not delta.isNull():
            self.selected_annotation.translate(delta.x(), delta.y())
            self._ann_drag_last_pt = point

    def _finish_mark_drag(self, point=None):
        if self._dragging_annotation and self.selected_annotation is not None:
            if point is not None:
                self._move_selected_to(point)
            self.annotation_history.record_move(self.selected_annotation, self._drag_original)
        self._dragging_annotation = False
        self._drag_original = None

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            if self._dragging_annotation:
                self._finish_mark_drag(self._map_to_image_coords(event.pos()))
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
            if self.is_editing_mark and not self.is_thumbnail:
                img_pt = self._map_to_image_coords(event.pos())
                for i in range(len(self.annotations) - 1, -1, -1):
                    ann = self.annotations[i]
                    if ann.tool in ("arrow", "text") and self._hits_annotation(ann, img_pt):
                        self._finish_mark_drag()
                        self.active_item = None
                        txt, ok = QInputDialog.getText(
                            self,
                            "编辑贴图文字" if ann.tool == "text" else "箭头标注文本说明",
                            "请输入标注文字：" if ann.tool == "text" else "请输入显示在箭头上的标注说明文字：",
                            text=ann.text,
                        )
                        if ok:
                            if ann.tool == "text" and not txt.strip():
                                return
                            self.annotation_history.update(ann, text=txt.strip())
                            self._invalidate_cache()
                            self.update()
                            self.show_hud("已更新标注文字" if ann.text else "已清除箭头文字")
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
            # 批量贴图可能以低于 15% 的比例放入工作区，滚轮缩小时不能反向跳大。
            if self.is_thumbnail:
                self.is_thumbnail = False
            old_sz = self._content_size()
            factor = 1.12 if delta > 0 else (1.0 / 1.12)
            self.scale_factor = max(self._minimum_scale, min(5.0, self.scale_factor * factor))
            self._update_window_geometry(zoom_pivot_global=event.globalPos(), old_size=old_sz)
            self.show_hud(f"缩放: {int(round(self.scale_factor * 100))}%")

    def contextMenuEvent(self, event) -> None:
        # 图像贴图标注时，点击右键自动选择鼠标指向的文本范围进行标注
        if (
            event.reason() == QContextMenuEvent.Mouse
            and self._can_mark_image()
            and self.current_tool in ("rect", "ellipse", "highlight", "marker", "mosaic_brush", "mosaic_rect")
            and not (event.modifiers() & Qt.ShiftModifier)
            and QRect(QPoint(self.shadow_pad, self.shadow_pad), self._content_size()).contains(event.pos())
        ):
            transform = self._view_transform()
            img_pt = transform.map(self._map_to_image_coords(event.pos()))
            box = RecognitionEngine.detect_text_region_at_point(self._oriented_base(), img_pt)
            if not box.isEmpty():
                box = transform.inverted()[0].mapRect(box)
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
                self.annotation_history.append(item)
                self._invalidate_cache()
                self.update()
                self.show_hud("已自动框选文本范围")
                return

        menu = MacVectorMenu(parent=self, animate=False)
        handlers = {}
        accent_color = Theme.HUD_ACCENT if is_dark_mode() else Theme.ACCENT

        def add(label, handler, icon="", *, accent=False, danger=False, checked=None):
            action = menu.add_vector_action(label, icon_name=icon, icon_color=accent_color if accent else "",
                                            danger=danger, checkable=checked is not None, checked=bool(checked))
            handlers[action] = handler

        reference_handler = getattr(self, 'reference_handler', None)
        if reference_handler:
            add("加入参考画布", lambda: reference_handler(self.render_flattened_qimage()), "paste_pin")
            menu.addSeparator()
        if self.source_path:
            from search_core.interop import ShellInterop
            add("定位来源文件", lambda: ShellInterop.open_folder_and_select_item(self.source_path), "save")
            add("复制文件路径", lambda: QApplication.clipboard().setText(self.source_path), "copy")
            menu.addSeparator()

        add("开启/关闭贴图标注\tSpace", self.toggle_mark_edit_mode, "pencil", checked=self.is_editing_mark)
        add("多语种离线 OCR 识字\tO", self.run_ocr, "ocr")
        add("图像/文本翻译\tCtrl+Q", self.run_translate, "translate", accent=True)
        add("识别表格为 Excel\tShift+Q", self.run_table_recognize, "table", accent=True)
        add("识别数学公式 LaTeX\tShift+F", self.run_latex_recognize, "latex", accent=True)
        add("识别工业条码/二维码\tShift+B", self.run_barcode_recognize, "barcode", accent=True)

        menu.addSeparator()
        add("复制图像到剪贴板\tCtrl+C", self.copy_to_clipboard, "copy")
        if self.raw_text:
            add("复制原始文本内容", lambda: QApplication.clipboard().setText(self.raw_text), "text")
        add("快速保存图片\tCtrl+S", self.save_to_file, "save")
        add("另存为图片（选择目录）...", self.save_as_file, "save")
        add("保存编码预览与 PDF 选项...\tCtrl+Shift+S", self.open_save_preview, "save", accent=True)

        menu.addSeparator()
        add(f"重置缩放为 100% (当前 {int(round(self.scale_factor * 100))}%)", self.reset_scale)
        add("切换紧凑缩略图模式\t双击", self.toggle_thumbnail_mode, checked=self.is_thumbnail)
        add("顺时针旋转 90°\tShift+滚轮", self.rotate_90)
        add("水平镜像翻转\tH", self.toggle_mirror_h, checked=self.mirror_h)
        add("切换灰度图模式\tG", self.toggle_grayscale, checked=self.is_grayscale)
        add("显示彩色外边框\tB", self.toggle_border, checked=self.show_border)

        menu.addSeparator()
        add("始终置顶窗口", self.toggle_topmost, checked=self.is_topmost)
        add("开启鼠标穿透\tCtrl+Shift+M", lambda: self.set_mouse_through(not self.is_mouse_through),
            checked=self.is_mouse_through)
        add("防截屏/录屏隐身模式", self.toggle_not_record, checked=self.is_not_record)

        menu.addSeparator()
        add("销毁此贴图\tEsc / 中键", self.close_pin, "close", danger=True)
        event.accept()
        try:
            chosen = menu.exec_(event.globalPos())
        finally:
            menu.deleteLater()
        if chosen in handlers:
            handlers[chosen]()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Escape:
            if self.is_editing_mark:
                self.toggle_mark_edit_mode()
            else:
                self.close_pin()
        elif key in (Qt.Key_Delete, Qt.Key_Backspace) and self.selected_annotation is not None:
            self._finish_mark_drag()
            self.annotation_history.remove(self.selected_annotation)
            self.selected_annotation = None
            self._invalidate_cache()
            self.update()
        elif (self.is_editing_mark and self.selected_annotation is not None
              and key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down)
              and mods in (Qt.NoModifier, Qt.ShiftModifier)):
            self._finish_mark_drag()
            step = 10 if mods & Qt.ShiftModifier else 1
            dx = step * ((key == Qt.Key_Right) - (key == Qt.Key_Left))
            dy = step * ((key == Qt.Key_Down) - (key == Qt.Key_Up))
            inverse = self._view_transform().inverted()[0]
            delta = inverse.map(QPointF(dx, dy)) - inverse.map(QPointF())
            self.annotation_history.move(self.selected_annotation, delta.x(), delta.y())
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
            if mods & Qt.ShiftModifier:
                self.redo_annotation()
            else:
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
        self._finish_mark_drag()
        self.active_item = None
        if self.is_thumbnail:
            self.toggle_thumbnail_mode()
        self.is_editing_mark = not self.is_editing_mark
        self._invalidate_cache()
        if self.is_editing_mark:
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
                self.palette_bar.set_text_background(self.config.get("Mark.TextBackground", "solid"))
                self.palette_bar.setWindowFlags(
                    Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                )
                self.palette_bar.colorChanged.connect(lambda c: self._change_style('color', c))
                self.palette_bar.widthChanged.connect(lambda w: self._change_style('width', w))
                self.palette_bar.fillToggled.connect(lambda f: self._change_style('fill', f))
                self.palette_bar.mosaicModeChanged.connect(self._on_palette_mosaic_mode_changed)
                self.palette_bar.textBackgroundChanged.connect(self._on_text_background_changed)
                self.palette_bar.subToolChanged.connect(self._on_subtool_changed)

            self.actions_bar.apply_theme()
            if self.palette_bar:
                self.palette_bar.apply_theme()
            self.actions_bar.select_tool_programmatically("rect")
            self.actions_bar.show()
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
            self._reposition_floating_bars(requested=self.actions_bar.pos() + delta)

    def _on_palette_mosaic_mode_changed(self, mode):
        self.mosaic_mode = mode
        self._on_bar_dragged(QPoint())

    def _on_text_background_changed(self, mode):
        self.config.set("Mark.TextBackground", mode)
        if self.selected_annotation is not None and self.selected_annotation.tool == "text":
            self.annotation_history.update(self.selected_annotation, text_background=mode)
            self._invalidate_cache()
            self.update()
        self._reposition_floating_bars()

    def _change_style(self, key, value):
        setting = {'color': 'current_color', 'width': 'current_width', 'fill': 'is_filled'}[key]
        setattr(self, setting, value)
        item = self.selected_annotation
        if item is None or (key == 'fill' and item.tool not in ('rect', 'ellipse')):
            return
        self.annotation_history.update(item, **{key: value})
        self._invalidate_cache()
        self.update()

    def _sync_selected_style(self):
        item, palette = self.selected_annotation, self.palette_bar
        if item is None or palette is None or not self.is_editing_mark:
            return
        self.current_color, self.current_width = item.color, item.width
        # 选中、撤销时只回显样式，不能把回显再记为一次修改。
        with QSignalBlocker(palette):
            palette.set_color(item.color)
            palette.set_width_display(item.width)
            if item.tool in ('rect', 'ellipse'):
                self.is_filled = palette.is_filled = item.fill
                if self.current_tool in ('rect', 'ellipse'):
                    palette.mode_btn.setChecked(item.fill)
            elif item.tool == self.current_tool == 'text':
                palette.set_text_background(item.text_background)
        if palette.isVisible():
            self._reposition_floating_bars()

    def _reposition_floating_bars(self, *, requested=None) -> None:
        if not self.is_editing_mark or self.actions_bar is None:
            return
        source = self.geometry().adjusted(self.shadow_pad, self.shadow_pad, -self.shadow_pad, -self.shadow_pad)
        anchor = source.center()
        if requested is not None:
            cursor = self.actions_bar.drag_cursor_position
            anchor = cursor if cursor is not None else requested + self.actions_bar.rect().center()
        margin = S(6)
        monitor = get_monitor_rect_at(anchor.x(), anchor.y(), work_area=True)
        area = monitor.adjusted(margin, margin, -margin, -margin)

        self.actions_bar.fit_width(area.width())
        palette_size = None
        if self.palette_bar and self.current_tool and self.current_tool != "eraser":
            self.palette_bar.fit_width(area.width())
            palette_size = self.palette_bar.size()
        bar_pos, palette_pos = toolbar_positions(source, area, self.actions_bar.size(), palette_size,
                                                 align_right=False, requested=requested)
        self.actions_bar.move(bar_pos)
        if palette_pos is not None:
            self.palette_bar.move(palette_pos)

    def _on_bar_tool_selected(self, tool_name: str) -> None:
        self._finish_mark_drag()
        self.current_tool = tool_name
        self.selected_annotation = None
        self._invalidate_cache()
        self.setCursor(Qt.CrossCursor if tool_name else Qt.ArrowCursor)
        if self.palette_bar:
            if tool_name and tool_name != "eraser":
                self.palette_bar.configure_for_tool(tool_name)
                self._reposition_floating_bars()
                self.palette_bar.show()
            else:
                self.palette_bar.hide()
                self._reposition_floating_bars()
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
            for item in reversed(self.annotations):
                if self._hits_annotation(item, pt):
                    self.annotation_history.remove(item)
                    if item is self.selected_annotation:
                        self.selected_annotation = None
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
                    text_background=(self.palette_bar.text_background if self.palette_bar else
                                     self.config.get("Mark.TextBackground", "solid")),
                )
                self.annotation_history.append(item)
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
            serial_num=self.annotation_history.next_serial() if eff_tool == "serial" else 1,
            mosaic_mode=self.mosaic_mode,
        )
        self.update()

    def _update_annotation_at(self, pt: QPointF, shift_pressed: bool = False) -> None:
        if self.active_item is None:
            return
        if shift_pressed:
            pt = apply_shift_constraint(self.active_item.tool, self.active_item.start, pt)
        self.active_item.extend_to(pt)
        self.update()

    def _finish_annotation_at(self, pt: QPointF, shift_pressed: bool = False) -> None:
        if self.active_item is None:
            return
        if shift_pressed:
            pt = apply_shift_constraint(self.active_item.tool, self.active_item.start, pt)
        self.active_item.extend_to(pt)
        self.annotation_history.append(self.active_item)
        self.active_item = None
        self._invalidate_cache()
        self.update()

    def undo_annotation(self) -> None:
        self._finish_mark_drag()
        changed, restored = self.annotation_history.undo()
        if changed:
            self.selected_annotation = restored
            self._sync_selected_style()
            self._invalidate_cache()
            self.update()

    def redo_annotation(self) -> None:
        self._finish_mark_drag()
        changed, restored = self.annotation_history.redo()
        if changed:
            self.selected_annotation = restored
            self._sync_selected_style()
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
        # 内部先镜像后旋转。反向旋转后，H 始终沿眼前画面的左右方向翻转。
        self.rotation_deg = (-self.rotation_deg) % 360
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
            self._save_with_handler(self.save_handler)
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
            self._save_with_handler(self.save_as_handler)
        else:
            self.save_to_file()

    def _save_with_handler(self, handler) -> None:
        history = self.config.history_store
        history_path = self.history_path
        pin_ref = ref(self)

        def saved(path):
            if history_path:
                history.update(history_path, saved_path=path)
            pin = pin_ref()
            if pin is not None and not pin._closed:
                pin.source_path = path
                if pin.isVisible():
                    pin.show_hud("已保存成功")

        handler(self.render_flattened_qimage(), saved)

    def run_ocr(self) -> None:
        flat = self.render_flattened_qimage()
        create_pin = self.create_pin_handler
        dlg = OcrResultDialog("", flat, self, config=self.config,
                              history_path=self.history_path, auto_start=True,
                              on_pin_image=(lambda image: create_pin(image, self.pos())) if create_pin else None)
        dlg.historyUpdated.connect(lambda path: setattr(self, "history_path", path))
        set_dialog_anchor(dlg, self.geometry())
        dlg.exec_()

    def _apply_pinned_pro_image(self, qimg: QImage, hud_msg: str = "已更新渲染贴图") -> None:
        if qimg is None or qimg.isNull():
            return
        self.base_qimg = qimg.copy()
        self.mosaic_pixel_qimg = None
        self.mosaic_blur_qimg = None
        self.annotation_history.clear()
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
        self.close()

    def closeEvent(self, event) -> None:
        super().closeEvent(event)
        if not event.isAccepted() or self._closed:
            return
        self._closed = True
        self._hud_timer.stop()
        self._hover_anim.stop()
        self._hud_anim.stop()
        for bar in (self.actions_bar, self.palette_bar):
            if bar is not None:
                bar.close()
                bar.deleteLater()
        self.actions_bar = self.palette_bar = None
        self.closed.emit(self)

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
