# -*- coding: utf-8 -*-
"""
LumiPin (流光贴) · 图像识别、翻译、录制与导出面板
主要功能：
1. 图像翻译 / 文本翻译 (Ctrl + Q)：支持 17 种目标语言，「图片到文本」与「图片到图片（原位译文贴图）」双模式
2. 表格识别 (Shift + Q)：智能行列聚类解析表格，支持可视化编辑并导出 Excel (.xlsx / .csv) 或 Markdown
3. 屏幕录制记录键鼠操作 & 摄像头画中画 & 录屏后首尾端点剪辑
4. 长截图自动裁剪：支持反向滑动回退裁剪与智能首尾冗余裁剪
5. LaTeX 数学公式识别 (Shift + F) 与公式渲染贴图
6. 智能擦除 (Smart Erase)：在马赛克工具中提供无痕背景平滑擦除模式，抹去隐私文字不留突兀感
7. 保存编码预览与 PDF 分页/页边距选项 (Ctrl + Shift + S)：实时预览编码效果与精确文件大小
8. 多语种文本识别 (Multilingual OCR)：支持中/英/日/韩/法/德/西/葡等语种切换与轻量极速模型
9. 条码与二维码识别 (Shift + B)：使用本机 OpenCV 解码器，具体类型取决于安装的组件
10. 双击箭头标注添加标注文本 (Arrow Comment)
11. 图像贴图标注时右键自动选择文本范围 (Right-Click Auto-Detect Text Range)
"""

import csv
import ctypes
import html
import io
import json
import math
import os
import re
import shutil
import tempfile
import time
import weakref
import urllib.parse
import urllib.request
from bisect import bisect_right
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
import app_paths
from recording_store import DiskFrameStore, export_gif_stream, resample_video_frames
from recording_encoded import EncodedFrameStore, EncoderProcessError, write_video_stream
from recording_session import RecordingSession, queue_frames_for
from recording_preview import RecordingDecoder
from recording_backend import prepare_recording_store
from recording_capture import DesktopCapture

# 必须在导入 PyQt5 之前优先加载 onnxruntime，避免 Windows 下 PyQt5 旧版 msvcp140.dll 引发 DLL 初始化冲突
try:
    if os.environ.get("LUMIPIN_INPROC_WORKER") == "1":
        import onnxruntime  # noqa: F401
except Exception:
    pass

from background_tasks import LatestTask, check_cancelled, TaskCancelled
from recognition_service import recognize_image, translate_text_cached, record_recognition

from PyQt5.QtCore import QBuffer, QEvent, QIODevice, QPoint, QPointF, QRect, QRectF, QSize, QSignalBlocker, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QTransform,
)
from PyQt5.QtPrintSupport import QPrinter
from PyQt5.QtWidgets import (
    QApplication,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QSizePolicy,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from actions_bar import paint_vector_icon
from config_manager import ConfigManager
from glass_surfaces import paint_control
from ui_theme import (
    draw_aligned_text,
    FS,
    S,
    SF,
    MacToggleSwitch,
    Theme,
    VectorMicroAnimator,
    _paint_vector_rounded_shadow,
    animate_window_entrance,
    get_adaptive_menu_qss,
    get_adaptive_tooltip_qss,
    get_dark_hud_menu_qss,
    get_dark_hud_tooltip_qss,
    is_dark_mode,
    lerp_color,
    make_font,
    paint_dark_hud_card,
    paint_glass_card,
    paint_hud_card,
)
from vision_engine import OcrEngine, pil_to_qimage, qimage_to_pil
from window_layout import FormScrollArea, fit_dialog_to_screen, set_dialog_anchor
from win_utils import (
    WindowSystem,
    get_monitor_rect_at,
    get_virtual_desktop_rect,
    grab_screen_rect,
    grab_screen_rect_pil,
    set_window_virtual_geometry,
)


# ============================================================================
# 1. 智能擦除引擎 (Smart Erase Engine)
# ============================================================================
class SmartEraseEngine:
    """
    【智能擦除 (Smart Erase)】：
    将隐私文字或前景细节用周围背景色平滑内插融合抹去，避免传统马赛克方格的突兀感。
    """

    @staticmethod
    def build_smart_erase_cache(src_qimg: QImage, radius: int = 14) -> QImage:
        if src_qimg.isNull() or src_qimg.width() <= 0 or src_qimg.height() <= 0:
            return src_qimg

        pil_img = qimage_to_pil(src_qimg).convert("RGB")
        w, h = pil_img.size

        # 通过强降采样提取局部纯背景底色场 + 高斯平滑消除全部文字笔画高频信息
        scale = max(6, min(24, radius))
        small_w = max(2, w // scale)
        small_h = max(2, h // scale)
        # 使用中值滤波滤除细小文字笔画，再放大并做高斯平滑融合
        med = pil_img.filter(ImageFilter.MedianFilter(size=5))
        bg_small = med.resize((small_w, small_h), Image.Resampling.BILINEAR)
        bg_smooth = bg_small.resize((w, h), Image.Resampling.BICUBIC)
        bg_smooth = bg_smooth.filter(ImageFilter.GaussianBlur(radius=max(3.0, radius * 0.45)))

        return pil_to_qimage(bg_smooth.convert("RGBA"))

    @staticmethod
    def erase_rect_region(src_qimg: QImage, rect: QRect, radius: int = 14) -> QImage:
        """对指定矩形区域执行智能背景融合擦除并返回处理后的完整图像"""
        if src_qimg.isNull():
            return src_qimg
        out = src_qimg.copy()
        erased_bg = SmartEraseEngine.build_smart_erase_cache(src_qimg, radius=radius)
        p = QPainter(out)
        p.setRenderHint(QPainter.Antialiasing)
        clip_rc = rect.intersected(out.rect())
        if not clip_rc.isEmpty():
            p.drawImage(clip_rc, erased_bg, clip_rc)
        p.end()
        return out


# ============================================================================
# 2. 多语种坐标级 OCR、文本行检测、表格识别、公式识别、条码识别与翻译引擎
# ============================================================================
class RecognitionEngine:
    """提供多语种 OCR 词块坐标检测、表格行列还原、LaTeX 公式转换、工业条码识别与图像翻译"""

    OCR_LANGUAGES: List[Tuple[str, str]] = [
        ("auto", "跟随系统语言 (默认)"),
        ("zh-Hans-CN", "简体中文 (标准模型)"),
        ("zh-Hans-fast", "简体中文 (轻量极速模型 3.2+)"),
        ("zh-Hant-TW", "繁体中文"),
        ("en-US", "英语 (English)"),
        ("ja", "日语 (日本語)"),
        ("ko", "韩语 (한국어)"),
        ("fr-FR", "法语 (Français)"),
        ("de-DE", "德语 (Deutsch)"),
        ("es-ES", "西班牙语 (Español)"),
        ("pt-BR", "葡萄牙语 (Português)"),
    ]

    TRANSLATE_LANGUAGES: List[Tuple[str, str]] = [
        ("auto", "智能互译 (中 ↔ 英自动识别)"),
        ("zh-CN", "简体中文"),
        ("zh-TW", "繁体中文"),
        ("en", "英语 (English)"),
        ("ja", "日语 (日本語)"),
        ("ko", "韩语 (한국어)"),
        ("fr", "法语 (Français)"),
        ("de", "德语 (Deutsch)"),
        ("es", "西班牙语 (Español)"),
        ("pt", "葡萄牙语 (Português)"),
        ("id", "印尼语 (Bahasa Indonesia)"),
        ("ms", "马来语 (Bahasa Melayu)"),
        ("it", "意大利语 (Italiano)"),
        ("ru", "俄语 (Русский)"),
        ("th", "泰语 (ไทย)"),
        ("vi", "越南语 (Tiếng Việt)"),
        ("ar", "阿拉伯语 (العربية)"),
        ("tr", "土耳其语 (Türkçe)"),
    ]

    @staticmethod
    def recognize_with_layout(qimg: QImage, lang_tag: str = "auto", cancel=None) -> Tuple[str, List[Dict]]:
        """Qt 兼容入口；算法在无界面依赖的 OCR 核心执行。"""
        from ocr_qt_adapter import recognize_with_layout
        return recognize_with_layout(qimg, lang_tag, cancel=cancel)

    @staticmethod
    def detect_text_region_at_point(
        qimg: QImage, pt: QPointF, cached_blocks: Optional[List[Dict]] = None
    ) -> QRectF:
        """优先命中已有文字块，否则从点击位置附近的像素边缘估计文本行。"""
        if qimg.isNull():
            return QRectF()
        bounds = QRectF(qimg.rect())
        ix, iy = int(pt.x()), int(pt.y())
        if cached_blocks:
            for blk in cached_blocks:
                rc: QRect = blk.get("rect", QRect())
                if rc.adjusted(-6, -4, 6, 4).contains(ix, iy):
                    return QRectF(rc.adjusted(-3, -2, 3, 2)).intersected(bounds)

        w, image_height = qimg.width(), qimg.height()
        ix = max(0, min(w - 1, ix))
        iy = max(0, min(image_height - 1, iy))
        radius = 48
        # 只读搜索高度内的像素，多取上方一行给纵向梯度。全宽保留长文本行的边界。
        first_row = max(0, iy - radius - 1)
        end_row = min(image_height, iy + radius + 1)
        band_image = qimg.copy(0, first_row, w, end_row - first_row)
        arr = np.array(qimage_to_pil(band_image).convert("L"), dtype=np.int16)
        h = arr.shape[0]
        iy -= first_row

        # 计算水平方向与垂直方向局部对比度（检测文字笔画密集区）
        gx = np.abs(np.diff(arr, axis=1, prepend=arr[:, :1]))
        gy = np.abs(np.diff(arr, axis=0, prepend=arr[:1, :]))
        edge = (gx + gy) > 24

        # 先在鼠标点击位置上下搜索文本行的上下边界 (top, bottom)
        win_x1 = max(0, ix - 60)
        win_x2 = min(w, ix + 60)
        row_density = np.mean(edge[:, win_x1:win_x2], axis=1)

        top = iy
        while top > 0 and row_density[top] > 0.03 and (iy - top) < radius:
            top -= 1
        bottom = iy
        while bottom < h - 1 and row_density[bottom] > 0.03 and (bottom - iy) < radius:
            bottom += 1

        if bottom - top < 8:
            top = max(0, iy - 11)
            bottom = min(h - 1, iy + 11)

        # 在该文本行高度带内，向左右两侧扩展寻找连续文字段边界 (left, right)
        band = edge[top : bottom + 1, :]
        col_has_ink = np.mean(band, axis=0) > 0.04

        # 允许文字间距（最多连续 14px 空白不断开）
        left = ix
        gap = 0
        while left > 0:
            if col_has_ink[left]:
                gap = 0
            else:
                gap += 1
                if gap > 14:
                    left += gap
                    break
            left -= 1

        right = ix
        gap = 0
        while right < w - 1:
            if col_has_ink[right]:
                gap = 0
            else:
                gap += 1
                if gap > 14:
                    right -= gap
                    break
            right += 1

        if right - left < 16:
            left = max(0, ix - 45)
            right = min(w - 1, ix + 45)

        box = QRectF(max(0, left - 4), max(0, first_row + top - 3), right - left + 8, bottom - top + 6)
        return box.intersected(bounds)

    @staticmethod
    def detect_word_rect_at(qimg: QImage, pt: QPoint, cached_blocks: Optional[List[Dict]] = None) -> QRect:
        """检测指定点处的文本行/词块范围并返回 QRect"""
        rcf = RecognitionEngine.detect_text_region_at_point(qimg, QPointF(pt), cached_blocks=cached_blocks)
        return rcf.toRect()

    @staticmethod
    def recognize_table(qimg: QImage, cancel=None) -> List[List[str]]:
        """
        【表格识别 (Shift + Q)】：
        利用带坐标的词块与文本行，通过 Y 轴行聚类 + X 轴列边界聚类自动还原二维表格结构。
        """
        _, blocks = RecognitionEngine.recognize_with_layout(qimg, cancel=cancel)
        if not blocks:
            return [["（未检测到表格文本，请确保选区包含清晰表格内容）"]]

        # 收集所有独立词块（若行内多个词间距较大则拆分为单元格，否则合并为同一单元格）
        cells: List[Dict] = []
        for blk in blocks:
            words = blk.get("words", [])
            if not words:
                rc = blk["rect"]
                cells.append({"text": blk["text"], "x": rc.x(), "y": rc.y(), "w": rc.width(), "h": rc.height()})
                continue

            words_sorted = sorted(words, key=lambda w: w["rect"].x())
            curr_cell = {
                "text": words_sorted[0]["text"],
                "x": words_sorted[0]["rect"].x(),
                "y": words_sorted[0]["rect"].y(),
                "r": words_sorted[0]["rect"].right(),
                "b": words_sorted[0]["rect"].bottom(),
            }
            for w_item in words_sorted[1:]:
                w_rc = w_item["rect"]
                gap = w_rc.x() - curr_cell["r"]
                avg_h = max(12, curr_cell["b"] - curr_cell["y"])
                # 若两个词之间水平间距超过字高的 1.15 倍，视为不同列单元格
                if gap > avg_h * 1.15:
                    cells.append(
                        {
                            "text": curr_cell["text"].strip(),
                            "x": curr_cell["x"],
                            "y": curr_cell["y"],
                            "w": curr_cell["r"] - curr_cell["x"],
                            "h": curr_cell["b"] - curr_cell["y"],
                        }
                    )
                    curr_cell = {
                        "text": w_item["text"],
                        "x": w_rc.x(),
                        "y": w_rc.y(),
                        "r": w_rc.right(),
                        "b": w_rc.bottom(),
                    }
                else:
                    sep = "" if re.search(r"[\u4e00-\u9fa5]", curr_cell["text"]) else " "
                    curr_cell["text"] += sep + w_item["text"]
                    curr_cell["r"] = max(curr_cell["r"], w_rc.right())
                    curr_cell["b"] = max(curr_cell["b"], w_rc.bottom())

            cells.append(
                {
                    "text": curr_cell["text"].strip(),
                    "x": curr_cell["x"],
                    "y": curr_cell["y"],
                    "w": curr_cell["r"] - curr_cell["x"],
                    "h": curr_cell["b"] - curr_cell["y"],
                }
            )

        # 按 Y 中心坐标聚类为表格行 (Rows)
        cells.sort(key=lambda c: c["y"] + c["h"] * 0.5)
        rows_clusters: List[List[Dict]] = []
        for c in cells:
            cy = c["y"] + c["h"] * 0.5
            placed = False
            for row in rows_clusters:
                row_cy = sum(item["y"] + item["h"] * 0.5 for item in row) / len(row)
                avg_h = sum(item["h"] for item in row) / len(row)
                if abs(cy - row_cy) <= max(10.0, avg_h * 0.65):
                    row.append(c)
                    placed = True
                    break
            if not placed:
                rows_clusters.append([c])

        # 确定全局列锚点 (Column X Anchors)
        col_anchors: List[float] = []
        for row in rows_clusters:
            row.sort(key=lambda c: c["x"])
            for c in row:
                cx = c["x"]
                matched_col = False
                for idx, anchor in enumerate(col_anchors):
                    if abs(cx - anchor) <= 42.0:
                        col_anchors[idx] = (anchor + cx) * 0.5
                        matched_col = True
                        break
                if not matched_col:
                    col_anchors.append(float(cx))
        col_anchors.sort()

        if not col_anchors:
            return [[blk["text"]] for blk in blocks]

        table_matrix: List[List[str]] = []
        for row in rows_clusters:
            row_vals = [""] * len(col_anchors)
            for c in row:
                best_col = min(range(len(col_anchors)), key=lambda idx: abs(c["x"] - col_anchors[idx]))
                if row_vals[best_col]:
                    row_vals[best_col] += " " + c["text"]
                else:
                    row_vals[best_col] = c["text"]
            # 若单行原本包含制表符或多空格分隔，也自动展开
            if len(col_anchors) == 1 and row_vals[0]:
                parts = re.split(r"\s{2,}|\t|\|", row_vals[0])
                if len(parts) > 1:
                    row_vals = [p.strip() for p in parts if p.strip()]
            table_matrix.append(row_vals)

        # 对齐所有行的列数
        max_cols = max(len(r) for r in table_matrix) if table_matrix else 1
        for r in table_matrix:
            while len(r) < max_cols:
                r.append("")

        return table_matrix

    @staticmethod
    def recognize_latex(qimg: QImage, cancel=None) -> str:
        """
        【LaTeX 公式识别 (Shift + F)】：
        将截图中的数学公式、希腊字母、上下标、分式、根号、积分求和与矩阵符号转换为标准 LaTeX 代码。
        """
        raw_text, _ = RecognitionEngine.recognize_with_layout(qimg, "en-US", cancel=cancel)
        if OcrEngine.is_error_or_empty_text(raw_text):
            raw_text, _ = RecognitionEngine.recognize_with_layout(qimg, "auto", cancel=cancel)

        txt = raw_text.strip()
        if OcrEngine.is_error_or_empty_text(txt):
            return ""

        # 数学符号到 LaTeX 宏映射表
        symbol_map = {
            "α": r"\alpha ",
            "β": r"\beta ",
            "γ": r"\gamma ",
            "δ": r"\delta ",
            "ε": r"\epsilon ",
            "θ": r"\theta ",
            "λ": r"\lambda ",
            "μ": r"\mu ",
            "π": r"\pi ",
            "σ": r"\sigma ",
            "φ": r"\phi ",
            "ω": r"\omega ",
            "Δ": r"\Delta ",
            "Σ": r"\sum ",
            "∑": r"\sum ",
            "Π": r"\prod ",
            "∏": r"\prod ",
            "∫": r"\int ",
            "∞": r"\infty ",
            "√": r"\sqrt",
            "±": r"\pm ",
            "×": r"\times ",
            "÷": r"\div ",
            "≤": r"\le ",
            "≥": r"\ge ",
            "≠": r"\ne ",
            "≈": r"\approx ",
            "≡": r"\equiv ",
            "∈": r"\in ",
            "∉": r"\notin ",
            "⊂": r"\subset ",
            "⊆": r"\subseteq ",
            "∪": r"\cup ",
            "∩": r"\cap ",
            "∀": r"\forall ",
            "∃": r"\exists ",
            "∂": r"\partial ",
            "∇": r"\nabla ",
            "→": r"\rightarrow ",
            "⇒": r"\Rightarrow ",
            "↔": r"\leftrightarrow ",
            "⇔": r"\Leftrightarrow ",
            "²": "^{2}",
            "³": "^{3}",
            "¹": "^{1}",
            "⁰": "^{0}",
        }
        for k, v in symbol_map.items():
            txt = txt.replace(k, v)

        # 将形如 a/b 的简单代数分式转换为 \frac{a}{b}
        txt = re.sub(r"\b([a-zA-Z0-9]+)\s*/\s*([a-zA-Z0-9]+)\b", r"\\frac{\1}{\2}", txt)
        # 将形如 x2, a1 (字母紧跟数字) 智能识别为下标或上标
        txt = re.sub(r"\b([a-zA-Z])([0-9]+)\b", r"\1_{\2}", txt)

        lines = [line.strip() for line in txt.splitlines() if line.strip()]
        if len(lines) > 1:
            joined = " \\\\\n  ".join(lines)
            return f"\\begin{{aligned}}\n  {joined}\n\\end{{aligned}}"
        return lines[0]

    @staticmethod
    def render_latex_card(latex_code: str) -> QImage:
        """将 LaTeX 公式源码渲染为高对比度雅致公式卡片贴图 (对应贴图菜单 LaTeX 贴图)"""
        clean_code = latex_code.strip().strip("$")
        lines = [ln.strip() for ln in clean_code.splitlines() if ln.strip()] or [clean_code]

        font = QFont("Cambria Math", 16, QFont.Bold)
        mono_font = QFont("Consolas", 11)
        fm = QFontMetrics(font)

        # 将常见 LaTeX 符号还原为优美的可读数学排版符号用于卡片主视图展示
        pretty_preview = clean_code
        preview_replacements = [
            (r"\begin{aligned}", ""),
            (r"\end{aligned}", ""),
            (r"\\", "\n"),
            (r"\alpha", "α"),
            (r"\beta", "β"),
            (r"\gamma", "γ"),
            (r"\delta", "δ"),
            (r"\theta", "θ"),
            (r"\lambda", "λ"),
            (r"\pi", "π"),
            (r"\sigma", "σ"),
            (r"\omega", "ω"),
            (r"\Delta", "Δ"),
            (r"\sum", "∑"),
            (r"\prod", "∏"),
            (r"\int", "∫"),
            (r"\infty", "∞"),
            (r"\pm", "±"),
            (r"\times", "×"),
            (r"\div", "÷"),
            (r"\le", "≤"),
            (r"\ge", "≥"),
            (r"\ne", "≠"),
            (r"\approx", "≈"),
            (r"\partial", "∂"),
            (r"\nabla", "∇"),
            (r"\rightarrow", "→"),
            (r"\Rightarrow", "⇒"),
        ]
        for k, v in preview_replacements:
            pretty_preview = pretty_preview.replace(k, v)
        pretty_preview = re.sub(r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)", pretty_preview)
        pretty_preview = re.sub(r"\\sqrt\{([^{}]+)\}", r"√(\1)", pretty_preview)
        pretty_preview = pretty_preview.strip() or clean_code

        preview_lines = [ln.strip() for ln in pretty_preview.splitlines() if ln.strip()] or [pretty_preview]
        max_w = max([fm.horizontalAdvance(ln) for ln in preview_lines] + [280])
        card_w = min(760, max(340, max_w + 64))
        card_h = max(130, 74 + len(preview_lines) * 34 + len(lines) * 18)

        img = QImage(card_w, card_h, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        # 绘制卡片背景与顶部学术蓝装饰条
        p.setPen(QPen(QColor("#cbd5e1"), 1.5))
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(1, 1, card_w - 2, card_h - 2), 10, 10)

        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#2563eb"))
        p.drawRoundedRect(QRectF(14, 12, 58, 20), 4, 4)
        p.setPen(QColor("#ffffff"))
        p.setFont(QFont("Segoe UI", 9, QFont.Bold))
        p.drawText(QRectF(14, 12, 58, 20), Qt.AlignCenter, "LaTeX")

        # 绘制渲染后的数学公式大字
        p.setFont(font)
        p.setPen(QColor("#0f172a"))
        y_cursor = 58
        for ln in preview_lines:
            p.drawText(QPointF(24, y_cursor), ln)
            y_cursor += 32

        # 底部展示 LaTeX 源码小字
        p.setPen(QPen(QColor("#e2e8f0"), 1.0))
        p.drawLine(QPointF(16, y_cursor - 14), QPointF(card_w - 16, y_cursor - 14))
        p.setFont(mono_font)
        p.setPen(QColor("#64748b"))
        for ln in lines[:3]:
            p.drawText(QPointF(20, y_cursor + 4), ln[:75])
            y_cursor += 18

        p.end()
        return img

    @staticmethod
    def recognize_barcodes(qimg: QImage) -> List[Dict[str, str]]:
        """
        【工业条码识别 (Code128 / EAN13 / UPCA / Code39 / DataMatrix / PDF417 / QR)】：
        使用本机 OpenCV 解码器；支持的条码类型取决于安装的解码组件。
        """
        results: List[Dict[str, str]] = []
        if qimg.isNull():
            return results

        # 尝试 OpenCV QRCodeDetector / BarcodeDetector
        try:
            import cv2  # type: ignore

            pil_rgb = qimage_to_pil(qimg).convert("RGB")
            arr_bgr = np.array(pil_rgb)[:, :, ::-1].copy()
            qr_det = cv2.QRCodeDetector()
            ok, decoded_info, _, _ = qr_det.detectAndDecodeMulti(arr_bgr)
            if ok and decoded_info:
                for val in decoded_info:
                    if val:
                        results.append({"type": "QR Code (二维码)", "data": val})
            if hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector"):
                bar_det = cv2.barcode.BarcodeDetector()
                ok_b, bar_info, bar_type, _ = bar_det.detectAndDecode(arr_bgr)
                if ok_b and bar_info:
                    for val, btype in zip(bar_info, bar_type):
                        if val:
                            results.append({"type": f"工业条码 ({btype})", "data": val})
        except Exception:
            pass

        # 只接受解码器返回的数据；条纹特征和附近文字不能作为解码成功的依据。

        # 去重
        seen = set()
        unique_res = []
        for r in results:
            if r["data"] not in seen:
                seen.add(r["data"])
                unique_res.append(r)
        return unique_res

    @staticmethod
    def detect_source_lang(text: str) -> str:
        """
        智能检测源文本主语种：支持中文(zh-CN)、日语(ja)、韩语(ko)、俄语(ru)与拉丁语系(en)。
        预先剥离文件路径、URL、快捷键组合与下划线代码标识符，避免含大量符号/路径的中文句子被误判为英文。
        """
        stripped = re.sub(r"https?://\S+", " ", text)
        stripped = re.sub(r"[A-Za-z]:[/\\]\S+", " ", stripped)
        stripped = re.sub(r"\b[\w.-]+/[\w./-]+", " ", stripped)
        stripped = re.sub(
            r"\b(?:Ctrl|Alt|Shift|Win|Cmd|Tab|Esc|Enter|Space)(?:\s*\+\s*[A-Za-z0-9_]+)+\b",
            " ",
            stripped,
            flags=re.IGNORECASE,
        )
        stripped = re.sub(r"\b[A-Za-z0-9]+_[A-Za-z0-9_.]+\b", " ", stripped)

        ja_kana = len(re.findall(r"[\u3040-\u30ff]", stripped))
        ko_hangul = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff]", stripped))
        ru_cyrillic = len(re.findall(r"[\u0400-\u04ff]", stripped))
        zh_hanzi = len(re.findall(r"[\u4e00-\u9fff]", stripped))
        latin_letters = len(re.findall(r"[A-Za-z]", stripped))

        weighted_total = max(1.0, latin_letters + zh_hanzi * 2.0 + ja_kana * 2.0 + ko_hangul * 2.0 + ru_cyrillic * 1.5)
        if ja_kana * 2.0 / weighted_total > 0.15:
            return "ja"
        if ko_hangul * 2.0 / weighted_total > 0.18:
            return "ko"
        if ru_cyrillic * 1.5 / weighted_total > 0.22:
            return "ru"
        if (zh_hanzi * 2.0) / weighted_total >= 0.45:
            return "zh-CN"
        return "en"

    @staticmethod
    def resolve_target_lang(text: str, target_lang_code: str = "auto") -> Tuple[str, str]:
        """
        根据源文本自动解析 (src_lang, resolved_target_lang)：
        - 当 target_lang_code 为 "auto" 时：中文自动译为英文 ("en")，外文自动译为简体中文 ("zh-CN")
        - 当源文本已经是纯中文且 target_lang_code 仍为 "zh-CN" 时：自动切换为译成英文 ("en")，避免中文翻中文无变化
        """
        src_lang = RecognitionEngine.detect_source_lang(text)
        if target_lang_code in ("auto", ""):
            resolved_target = "en" if src_lang == "zh-CN" else "zh-CN"
            return src_lang, resolved_target
        if src_lang == "zh-CN" and target_lang_code == "zh-CN":
            # 若仅含单行或所有非空行均为中文，自动互译为英文
            non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
            has_foreign_line = any(RecognitionEngine.detect_source_lang(ln) != "zh-CN" for ln in non_empty)
            if not has_foreign_line:
                return src_lang, "en"
        return src_lang, target_lang_code

    @staticmethod
    def _has_meaningful_translation(src: str, dst: str) -> bool:
        """校验译文是否发生了实质性的词汇翻译（过滤仅改变了符号周围空格的假翻译）"""
        if not dst or not dst.strip():
            return False
        s_core = re.sub(r"[\s\W_]+", "", src, flags=re.UNICODE).lower()
        d_core = re.sub(r"[\s\W_]+", "", dst, flags=re.UNICODE).lower()
        return bool(d_core) and (s_core != d_core)

    @staticmethod
    def _translate_via_llm(text: str, target_lang_code: str) -> Optional[str]:
        """可选：通过 OpenAI 兼容大模型接口（DeepSeek / 豆包 / 通义千问 / OpenAI）执行 AI 翻译"""
        try:
            cfg = ConfigManager()
            provider = str(cfg.get("AI.Provider", "auto") or "auto")
            if provider == "neural":
                return None
            api_key = (
                str(cfg.get("AI.ApiKey", "") or "").strip()
                or os.environ.get("DEEPSEEK_API_KEY", "").strip()
                or os.environ.get("OPENAI_API_KEY", "").strip()
                or os.environ.get("ARK_API_KEY", "").strip()
            )
            if not api_key:
                return None
            base_url = str(cfg.get("AI.BaseUrl", "https://api.deepseek.com/v1") or "https://api.deepseek.com/v1").strip().rstrip("/")
            model = str(cfg.get("AI.Model", "deepseek-chat") or "deepseek-chat").strip()

            lang_name_map = dict(RecognitionEngine.TRANSLATE_LANGUAGES)
            target_label = lang_name_map.get(target_lang_code, target_lang_code)

            endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            payload = {
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"你是一个专业、精准的桌面截图 AI 翻译助手。请将用户提供的文本准确、自然地翻译为【{target_label}】（语言代码: {target_lang_code}）。"
                            "严格保持原有的段落换行结构、代码符号（如 ->、<...>、|、!=、$、*.*）与专业术语准确性，只输出翻译后的纯文本，不要添加任何解释或前缀。"
                        ),
                    },
                    {"role": "user", "content": text},
                ],
                "temperature": 0.2,
                "max_tokens": 2048,
            }
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "User-Agent": "LumiPin-AI-Translator/2.4",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                resp_data = json.loads(resp.read().decode("utf-8", errors="replace"))
                choices = resp_data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    content = (msg.get("content") or "").strip()
                    if content:
                        return content
        except Exception:
            pass
        return None

    @staticmethod
    def _clean_translated_symbols(text: str) -> str:
        """
        清理翻译引擎因 HTML 实体转义或标点全角化导致的符号错乱：
        - 修复 `<` / `>` / `&` 被转义为 `&lt;` / `&gt;` 后分号 `;` 被误译为中文全角分号 `；`（如 `->；`、`<；system>；`、`&amp；`）
        - 修复代码操作符与通配符被全角化（如 `！=` -> `!=`、`*。*` -> `*.*`、`- >` -> `->`、`|值` -> `| 值`）
        """
        if not text:
            return ""
        s = html.unescape(text)
        s = re.sub(r"&gt\s*[;；]", ">", s, flags=re.IGNORECASE)
        s = re.sub(r"&lt\s*[;；]", "<", s, flags=re.IGNORECASE)
        s = re.sub(r"&amp\s*[;；]", "&", s, flags=re.IGNORECASE)
        s = re.sub(r"&quot\s*[;；]", '"', s, flags=re.IGNORECASE)
        s = re.sub(r"&#0*39\s*[;；]", "'", s, flags=re.IGNORECASE)
        s = html.unescape(s)
        # 清理紧跟在尖括号后的误译全角分号（例如 `->；`、`<；Config_Key>；`）
        s = re.sub(r"([<>])\s*；", r"\1", s)
        s = re.sub(r"-\s*>\s*；?", "->", s)
        s = re.sub(r"=\s*>\s*；?", "=>", s)
        s = re.sub(r"[!！]\s*=", "!=", s)
        s = re.sub(r"\*\s*[.。]\s*\*", "*.*", s)
        s = re.sub(r"<\s+([^<>]+?)\s*>", r"<\1>", s)
        s = re.sub(r"<\s*([^<>]+?)\s+>", r"<\1>", s)
        s = re.sub(r"\|\s*(?=[\u4e00-\u9fa5A-Za-z0-9])", "| ", s)
        return s.strip()

    @staticmethod
    def _call_google_gtx_raw(text: str, sl: str, tl: str) -> Optional[str]:
        """底层调用单次 Google GTX 翻译请求"""
        try:
            url = (
                f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={urllib.parse.quote(sl)}"
                f"&tl={urllib.parse.quote(tl)}&dt=t&q={urllib.parse.quote(text)}"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=3.2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, list) and data and isinstance(data[0], list):
                    translated_parts = [seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0]]
                    if translated_parts:
                        return RecognitionEngine._clean_translated_symbols("".join(translated_parts))
        except Exception:
            pass
        return None

    @staticmethod
    def _translate_via_google_gtx(text: str, src_lang: str, resolved_target: str) -> Optional[str]:
        """
        免配置高精度神经网络翻译通道 1：Google GTX 翻译接口
        针对多行含符号/路径/中英混排的截图，自动过滤已处于目标语种的行并显式指定源语言 `sl`，
        防止 `sl=auto` 被符号或单行中文干扰而漏译英文行。
        """
        lines = text.splitlines()
        non_empty_indices = [i for i, ln in enumerate(lines) if ln.strip()]
        if not non_empty_indices:
            return text

        # 单行直接指定显式源语言请求
        if len(non_empty_indices) == 1:
            sl = src_lang if src_lang != resolved_target else "auto"
            return RecognitionEngine._call_google_gtx_raw(text, sl, resolved_target)

        # 多行场景：筛选需要翻译的行（若某行本身已是目标语言且不含待译外文词组，则原样保留，避免反向错译）
        indices_to_translate = []
        for idx in non_empty_indices:
            ln = lines[idx].strip()
            ln_src = RecognitionEngine.detect_source_lang(ln)
            if ln_src == resolved_target:
                continue
            indices_to_translate.append(idx)

        if not indices_to_translate:
            indices_to_translate = non_empty_indices

        batch_sl = src_lang if src_lang != resolved_target else "auto"
        batch_input = "\n".join(lines[i].strip() for i in indices_to_translate)
        batch_out = RecognitionEngine._call_google_gtx_raw(batch_input, batch_sl, resolved_target)
        if not batch_out:
            return None

        batch_out_lines = [ln.strip() for ln in batch_out.splitlines() if ln.strip()]
        out_lines = list(lines)
        if len(batch_out_lines) == len(indices_to_translate):
            for idx, trans_ln in zip(indices_to_translate, batch_out_lines):
                # 若整批翻译中某一行因符号密集未被翻译，单独对该行补发一次显式语种翻译
                if not RecognitionEngine._has_meaningful_translation(lines[idx], trans_ln):
                    ln_src = RecognitionEngine.detect_source_lang(lines[idx])
                    retry_ln = RecognitionEngine._call_google_gtx_raw(
                        lines[idx].strip(), ln_src if ln_src != resolved_target else "auto", resolved_target
                    )
                    if retry_ln:
                        trans_ln = retry_ln
                out_lines[idx] = trans_ln
            return "\n".join(out_lines)
        return batch_out

    @staticmethod
    def _translate_via_youdao_m(text: str, src_lang: str, target_lang_code: str) -> Optional[str]:
        """国内免配置低延迟通道 2：有道神经网络翻译接口 (支持中/英/日/韩/法/俄/西双向直译，带按行语种过滤与 HTML 实体净化)"""
        yd_type_map = {
            ("zh-CN", "en"): "ZH_CN2EN",
            ("zh-CN", "ja"): "ZH_CN2JA",
            ("zh-CN", "ko"): "ZH_CN2KR",
            ("zh-CN", "fr"): "ZH_CN2FR",
            ("zh-CN", "ru"): "ZH_CN2RU",
            ("zh-CN", "es"): "ZH_CN2SP",
            ("en", "zh-CN"): "EN2ZH_CN",
            ("ja", "zh-CN"): "JA2ZH_CN",
            ("ko", "zh-CN"): "KR2ZH_CN",
            ("fr", "zh-CN"): "FR2ZH_CN",
            ("ru", "zh-CN"): "RU2ZH_CN",
            ("es", "zh-CN"): "SP2ZH_CN",
        }
        yd_type = yd_type_map.get((src_lang, target_lang_code))
        if not yd_type:
            if target_lang_code in ("zh-CN", "en") and src_lang in ("zh-CN", "en", "ja", "ko", "fr", "ru", "es"):
                yd_type = "AUTO"
            else:
                return None

        try:
            lines = text.splitlines()
            non_empty_indices = [i for i, ln in enumerate(lines) if ln.strip()]
            if not non_empty_indices:
                return text

            # 仅对非目标语种的行发起翻译，防止中英混排截图中已有的中文行被 EN2ZH_CN 强行乱译
            indices_to_translate = [
                i for i in non_empty_indices if RecognitionEngine.detect_source_lang(lines[i]) != target_lang_code
            ]
            if not indices_to_translate:
                indices_to_translate = non_empty_indices

            # 保护美元金额 `$19.99` 避免被有道误吞 `$` 变 `。99`
            prepared_lines = [
                re.sub(r"\$(\d+(?:\.\d+)?)", r"USD \1", lines[i].strip()) for i in indices_to_translate
            ]
            joined_input = "\n".join(prepared_lines)
            data = urllib.parse.urlencode({"inputtext": joined_input, "type": yd_type}).encode("utf-8")
            req = urllib.request.Request(
                "https://m.youdao.com/translate",
                data=data,
                headers={
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                raw_html = resp.read().decode("utf-8", errors="replace")
            m_ul = re.search(r'<ul id="translateResult">\s*(.*?)\s*</ul>', raw_html, re.S)
            if m_ul:
                raw_li_list = [
                    re.sub(r"</?(?:li|ul|p|span|div|br)\b[^>]*>", "", item, flags=re.IGNORECASE)
                    for item in re.findall(r"<li>(.*?)</li>", m_ul.group(1), re.S)
                ]
                trans_lines = [
                    RecognitionEngine._clean_translated_symbols(ln)
                    for raw_item in raw_li_list
                    for ln in raw_item.splitlines()
                    if ln.strip()
                ]
                if trans_lines:
                    if len(trans_lines) == len(indices_to_translate):
                        out_lines = list(lines)
                        for idx, trans_line in zip(indices_to_translate, trans_lines):
                            out_lines[idx] = trans_line
                        return "\n".join(out_lines)
                    return "\n".join(trans_lines)
        except Exception:
            pass
        return None

    @staticmethod
    def _translate_via_youdao_jsonapi(text: str, src_lang: str, target_lang_code: str) -> Optional[str]:
        """国内免配置低延迟通道 3：有道 JSONAPI v4 神经网络翻译 (仅限单行中↔英快速互译)"""
        if target_lang_code not in ("zh-CN", "en") or "\n" in text.strip():
            return None
        try:
            url = (
                "https://dict.youdao.com/jsonapi_s?doctype=json&jsonversion=4"
                f"&q={urllib.parse.quote(text)}"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            fanyi = data.get("fanyi")
            if isinstance(fanyi, dict) and fanyi.get("tran"):
                return RecognitionEngine._clean_translated_symbols(str(fanyi["tran"]).strip())
        except Exception:
            pass
        return None

    @staticmethod
    def _translate_via_mymemory(text: str, src_lang: str, target_lang_code: str) -> Optional[str]:
        """国内免配置全语种通道 4：MyMemory 17 语种神经网络翻译网关 (覆盖德/葡/意/泰/越/阿/土/繁中等全部语种)"""
        try:
            src_norm = "zh-CN" if src_lang.startswith("zh") else src_lang
            if src_norm == target_lang_code:
                src_norm = "en" if target_lang_code.startswith("zh") else "zh-CN"
            langpair = f"{src_norm}|{target_lang_code}"
            url = (
                "https://api.mymemory.translated.net/get?"
                f"q={urllib.parse.quote(text[:1500])}&langpair={urllib.parse.quote(langpair)}"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            resp_data = data.get("responseData")
            if isinstance(resp_data, dict):
                translated = RecognitionEngine._clean_translated_symbols(str(resp_data.get("translatedText") or "").strip())
                if translated and "MYMEMORY WARNING" not in translated.upper():
                    return translated
        except Exception:
            pass
        return None

    @staticmethod
    def _split_camelcase_identifier(text: str) -> str:
        """若输入为单个驼峰/帕斯卡命名标识符（如 MPower / PinWindow / GetWindowRect），自动拆分词界辅助精准翻译"""
        s = text.strip()
        if not s or " " in s or "\n" in s:
            return s
        if re.match(r"^[A-Za-z][A-Za-z0-9_]*$", s):
            spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s.replace("_", " ")).strip()
            if spaced != s:
                return spaced
        return s

    @staticmethod
    def translate_text(text: str, target_lang_code: str = "auto", cancel=None) -> str:
        """
        多通道 AI 智能翻译引擎：
        1. 自动识别源语言，解决中文默认翻中文无效果的问题（支持 `auto` 智能中英互译与 17 种目标语言）；
        2. 翻译前先经过 `OcrEngine.normalize_ocr_symbols` 还原 OCR 符号粘连，翻译后经 `_clean_translated_symbols` 消除 HTML 实体转义污染；
        3. 若配置了 AI 大模型 API Key（DeepSeek / 豆包 / 通义千问 / OpenAI），优先调用大模型精准翻译；
        4. 默认优先调用对符号、括号、尖括号与路径保留最完整的 Google GTX 神经网络通道，并配备有道 NMT / 有道 JSONAPI / MyMemory 多级热备；
        5. 纯内网离线环境自动回退到本地双语词典。
        """
        check_cancelled(cancel)
        clean = OcrEngine.normalize_ocr_symbols(text.strip())
        if not clean or OcrEngine.is_error_or_empty_text(clean):
            return ""

        src_lang, resolved_target = RecognitionEngine.resolve_target_lang(clean, target_lang_code)

        # 通道 1: OpenAI 兼容 AI 大模型翻译 (当用户配置了 API Key 时启用)
        llm_res = RecognitionEngine._translate_via_llm(clean, resolved_target)
        if llm_res and RecognitionEngine._has_meaningful_translation(clean, llm_res):
            return RecognitionEngine._clean_translated_symbols(llm_res)

        # 针对单个驼峰复合词（例如 MPower -> M Power，避免机器翻译将 MP+ower 误拆为“国会议员”）
        check_cancelled(cancel)
        neural_query = RecognitionEngine._split_camelcase_identifier(clean)

        # 通道 2: Google GTX 神经网络翻译 (对各种符号 `->`、`<tag>`、`!=`、`$19.99`、`*.*` 保留最完整精准)
        check_cancelled(cancel)
        gtx_res = RecognitionEngine._translate_via_google_gtx(neural_query, src_lang, resolved_target)
        if gtx_res and RecognitionEngine._has_meaningful_translation(neural_query, gtx_res):
            return gtx_res

        # 通道 3: 国内直连有道移动端神经网络翻译 (支持多行对齐、按行语种过滤与 HTML 实体分号污染净化)
        check_cancelled(cancel)
        yd_res = RecognitionEngine._translate_via_youdao_m(neural_query, src_lang, resolved_target)
        if yd_res and RecognitionEngine._has_meaningful_translation(neural_query, yd_res):
            return yd_res

        # 通道 4: 国内直连有道 JSONAPI v4 神经网络翻译
        check_cancelled(cancel)
        yd_json_res = RecognitionEngine._translate_via_youdao_jsonapi(neural_query, src_lang, resolved_target)
        if yd_json_res and RecognitionEngine._has_meaningful_translation(neural_query, yd_json_res):
            return yd_json_res

        # 通道 5: 国内直连 MyMemory 17 语种全覆盖翻译网关
        check_cancelled(cancel)
        mm_res = RecognitionEngine._translate_via_mymemory(neural_query, src_lang, resolved_target)
        if mm_res and RecognitionEngine._has_meaningful_translation(neural_query, mm_res):
            return mm_res

        # 若为单字母前缀驼峰词（如 MPower -> M Power），对核心词根二次求译组合
        if neural_query != clean and " " in neural_query:
            parts = neural_query.split()
            translated_parts = []
            for p_word in parts:
                check_cancelled(cancel)
                if len(p_word) == 1:
                    translated_parts.append(p_word)
                else:
                    sub_t = (
                        RecognitionEngine._translate_via_google_gtx(p_word, src_lang, resolved_target)
                        or RecognitionEngine._translate_via_youdao_m(p_word, src_lang, resolved_target)
                        or RecognitionEngine._translate_via_mymemory(p_word, src_lang, resolved_target)
                        or p_word
                    )
                    translated_parts.append(sub_t)
            joined = " ".join(translated_parts).strip()
            if joined and joined.lower() != neural_query.lower():
                return f"{joined} ({neural_query})"

        # 通道 6: 纯离线内网环境回退词典
        check_cancelled(cancel)
        offline_dict_en_to_zh = {
            "file": "文件",
            "edit": "编辑",
            "view": "视图",
            "window": "窗口",
            "help": "帮助",
            "settings": "设置",
            "configuration": "配置",
            "screenshot": "截图",
            "capture": "捕获",
            "pin": "贴图",
            "save": "保存",
            "copy": "复制",
            "close": "关闭",
            "cancel": "取消",
            "confirm": "确认",
            "translate": "翻译",
            "table": "表格",
            "formula": "公式",
            "barcode": "条码",
            "error": "错误",
            "warning": "警告",
            "success": "成功",
            "hello": "你好",
            "world": "世界",
            "power": "动力 / 功率 / 电源",
        }
        offline_dict_zh_to_en = {v: k.capitalize() for k, v in offline_dict_en_to_zh.items()}

        if resolved_target.startswith("zh"):
            out = neural_query
            for en_w, zh_w in offline_dict_en_to_zh.items():
                out = re.sub(rf"\b{en_w}\b", zh_w, out, flags=re.IGNORECASE)
            return f"【离线词典，仅供参考】\n{out}" if out != neural_query else f"【离线模式 · 请检查网络连接】\n{clean}"
        else:
            out = clean
            for zh_w, en_w in offline_dict_zh_to_en.items():
                out = out.replace(zh_w, en_w + " ")
            return f"【离线词典，仅供参考】\n{out.strip()}" if out != clean else f"[Offline Mode - Check Network]\n{clean}"

    @staticmethod
    def render_image_to_image_translation(
        qimg: QImage, blocks: List[Dict], target_lang_code: str = "auto", translations=None, cancel=None
    ) -> Tuple[QImage, str]:
        """
        【图片到图片翻译 (Image-to-Image In-Place Translation)】：
        在原图上智能擦除原文字区块，并在原位自适应字号绘制翻译后的目标语言文字！
        同时返回 (translated_qimg, full_translated_text)。
        """
        if qimg.isNull():
            return qimg, ""

        erased_bg = SmartEraseEngine.build_smart_erase_cache(qimg, radius=12)
        out_img = qimg.copy()
        p = QPainter(out_img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        translated_lines: List[str] = []
        for blk in blocks:
            src_txt = blk.get("text", "").strip()
            rc: QRect = blk.get("rect", QRect())
            if not src_txt or rc.isEmpty():
                continue

            check_cancelled(cancel)
            dst_txt = translations.get(src_txt, "") if translations is not None else RecognitionEngine.translate_text(src_txt, target_lang_code, cancel=cancel)
            translated_lines.append(f"{src_txt}  →  {dst_txt}")

            # 1. 用智能擦除背景覆盖原文字区域
            pad_rc = rc.adjusted(-3, -2, 3, 2)
            p.drawImage(pad_rc, erased_bg, pad_rc)

            # 2. 采样该区域背景平均亮度以决定使用深色还是浅色文字
            cx = max(0, min(erased_bg.width() - 1, pad_rc.center().x()))
            cy = max(0, min(erased_bg.height() - 1, pad_rc.center().y()))
            bg_c = erased_bg.pixelColor(cx, cy)
            luma = 0.299 * bg_c.red() + 0.587 * bg_c.green() + 0.114 * bg_c.blue()
            text_color = QColor("#0f172a") if luma > 135 else QColor("#f8fafc")

            # 3. 自适应计算能够放入原矩形框的字号
            font_px = max(11, min(28, int(rc.height() * 0.78)))
            font = QFont("Microsoft YaHei UI", 10, QFont.Bold)
            font.setPixelSize(font_px)
            fm = QFontMetrics(font)
            if fm.horizontalAdvance(dst_txt) > pad_rc.width() and len(dst_txt) > 0:
                ratio = pad_rc.width() / float(max(1, fm.horizontalAdvance(dst_txt)))
                font.setPixelSize(max(10, int(font_px * max(0.58, ratio))))

            p.setFont(font)
            p.setPen(text_color)
            p.drawText(QRectF(pad_rc), Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, dst_txt)

        p.end()
        return out_img, "\n".join(translated_lines)


# ============================================================================
# 3. 扩展功能对话框 (Pro Feature Dialogs)
# ============================================================================
class VectorCardFrame(QFrame):
    """纯矢量绘制的深浅双色自适应圆角卡片容器（消除 QSS border-radius 双重抗锯齿环造成的边缘锯齿）"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        bg_hex: str = "#242426",
        border_hex: str = "#38383A",
        radius: float = 10.0,
    ):
        super().__init__(parent)
        self._dark_bg = QColor(bg_hex)
        self._dark_border = QColor(border_hex)
        self._light_bg = QColor(242, 242, 247, 235)
        self._light_border = QColor(15, 23, 42, 24)
        self._radius = radius
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = min(SF(self._radius), rc.width() * 0.5, rc.height() * 0.5)
        dark = is_dark_mode()

        # 内嵌卡片沿用同一玻璃光线，但保持较实的内容底色。
        paint_control(p, rc, r, self._dark_bg if dark else self._light_bg,
                      self._dark_border if dark else self._light_border,
                      dark, scale=SF(1))
        p.end()


class RecorderPreviewCanvas(QLabel):
    """
    纯矢量画面预览画布：
    - 使用 QPainterPath 单路径填充深浅自适应底板与矢量圆角纹理（QBrush + SmoothPixmapTransform），告别 QLabel 矩形贴图硬切角；
    - 支持悬停时在画面中央浮现纯矢量半透明播放/暂停徽章；
    - 边框采用 Odd-Even 闭合矢量环，边缘丝滑无锯齿。
    """

    def __init__(self, placeholder_text: str = "", parent: Optional[QWidget] = None):
        super().__init__(placeholder_text, parent)
        self._frame_pix: Optional[QPixmap] = None
        self._hovered: bool = False
        self._can_play: bool = False
        self._is_playing: bool = False
        self.setAttribute(Qt.WA_Hover, True)
        self.setAlignment(Qt.AlignCenter)

    def setPixmap(self, pix: Optional[QPixmap]) -> None:  # type: ignore[override]
        self._frame_pix = pix if (pix is not None and not pix.isNull()) else None
        self.update()

    def pixmap(self) -> Optional[QPixmap]:  # type: ignore[override]
        return self._frame_pix

    def set_playback_state(self, can_play: bool, is_playing: bool) -> None:
        if self._can_play != can_play or self._is_playing != is_playing:
            self._can_play = can_play
            self._is_playing = is_playing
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
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = min(SF(10.0), rc.width() * 0.5, rc.height() * 0.5)
        dark = is_dark_mode()

        bg_path = QPainterPath()
        bg_path.addRoundedRect(rc, r, r)
        p.fillPath(bg_path, QColor("#121214") if dark else QColor("#E5E5EA"))

        if self._frame_pix is not None and not self._frame_pix.isNull():
            dpr = self._frame_pix.devicePixelRatio() or 1.0
            pw = self._frame_pix.width() / dpr
            ph = self._frame_pix.height() / dpr
            dx = rc.center().x() - pw * 0.5
            dy = rc.center().y() - ph * 0.5
            img_rc = QRectF(dx, dy, pw, ph).intersected(rc.adjusted(2.0, 2.0, -2.0, -2.0))
            img_r = min(SF(6.0), img_rc.width() * 0.5, img_rc.height() * 0.5)

            img_path = QPainterPath()
            img_path.addRoundedRect(img_rc, img_r, img_r)
            brush = QBrush(self._frame_pix)
            brush.setTransform(QTransform.fromTranslate(dx, dy))
            p.fillPath(img_path, brush)

            # 画面外圈 1px 微光矢量框，凸显画面边界
            frame_ring = QPainterPath()
            frame_ring.setFillRule(Qt.OddEvenFill)
            frame_ring.addRoundedRect(img_rc, img_r, img_r)
            in_img = img_rc.adjusted(1.0, 1.0, -1.0, -1.0)
            if in_img.width() > 2.0 and in_img.height() > 2.0:
                frame_ring.addRoundedRect(in_img, max(0.5, img_r - 1.0), max(0.5, img_r - 1.0))
            p.fillPath(frame_ring, QColor(255, 255, 255, 26) if dark else QColor(15, 23, 42, 28))

            # 悬停在可回放画面上时，中央显示纯矢量半透明播放/暂停悬浮圆章
            if self._can_play and self._hovered:
                badge_r = SF(22.0)
                cx, cy = rc.center().x(), rc.center().y()
                badge_rc = QRectF(cx - badge_r, cy - badge_r, badge_r * 2.0, badge_r * 2.0)
                paint_dark_hud_card(p, badge_rc, badge_r, shadow=True, alpha=215)
                icon_rc = QRectF(cx - SF(9.0), cy - SF(9.0), SF(18.0), SF(18.0))
                paint_vector_icon(p, "pause" if self._is_playing else "play", "#FFFFFF", icon_rc)
        else:
            p.setFont(make_font(12))
            p.setPen(QColor(Theme.DARK_MUTED if dark else Theme.TEXT_SECONDARY))
            p.drawText(rc.adjusted(S(16), S(16), -S(16), -S(16)), Qt.AlignCenter | Qt.TextWordWrap, self.text())

        # 外圈 1px 闭合矢量环
        ring_path = QPainterPath()
        ring_path.setFillRule(Qt.OddEvenFill)
        ring_path.addRoundedRect(rc, r, r)
        inner_rc = rc.adjusted(1.0, 1.0, -1.0, -1.0)
        if inner_rc.width() > 2.0 and inner_rc.height() > 2.0:
            ring_path.addRoundedRect(inner_rc, max(0.5, r - 1.0), max(0.5, r - 1.0))
        border_col = (
            QColor("#0A84FF" if dark else "#0071E3")
            if (self._can_play and self._hovered)
            else (QColor("#2C2C2E") if dark else QColor("#D1D1D6"))
        )
        p.fillPath(ring_path, border_col)
        p.end()


class RecorderVectorButton(QPushButton):
    """
    纯矢量深浅双主题自适应按钮：
    - 完全绕开 QSS border-radius，使用 QPainterPath 单路径填充 + Odd-Even 1px 内环描边 + 微交互动效；
    - 自动将按钮文案中的「▶ / ⏸ / ● / ■」或指定的 icon_name 渲染为高精度纯矢量图标（paint_vector_icon）。
    """

    _PREFIX_ICON_MAP = {
        "▶": "play",
        "⏸": "pause",
        "●": "record_dot",
        "■": "stop_square",
    }

    def __init__(
        self,
        text: str = "",
        parent: Optional[QWidget] = None,
        primary: bool = False,
        danger: bool = False,
        icon_name: str = "",
        radius: float = 8.0,
    ):
        super().__init__(text, parent)
        self._primary = primary
        self._danger = danger
        self._explicit_icon = icon_name
        self._radius = radius
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(S(34))

    def set_danger_mode(self, danger: bool) -> None:
        if self._danger != danger:
            self._danger = danger
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def _resolve_icon_and_label(self) -> Tuple[str, str]:
        raw = (self.text() or "").strip()
        icon_name = self._explicit_icon
        for sym, mapped in self._PREFIX_ICON_MAP.items():
            if raw.startswith(sym):
                icon_name = mapped
                raw = raw[len(sym) :].strip()
                break
        return icon_name, raw

    def sizeHint(self) -> QSize:
        icon_name, label = self._resolve_icon_and_label()
        if icon_name and not label:
            return QSize(max(self.minimumWidth(), S(30)), max(self.minimumHeight(), S(30)))
        # 尺寸测量与 paintEvent 使用同一字号和字重，避免高 DPI 下文字被截断。
        fm = QFontMetrics(make_font(12, bold=(self._primary or self._danger or self.isChecked())))
        tw = fm.horizontalAdvance(label) if label else 0
        iw = S(18) if icon_name else 0
        gap = S(6) if (icon_name and label) else 0
        w = max(S(68), tw + iw + gap + S(28))
        return QSize(w, max(self.minimumHeight(), S(34)))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        ht = max(self._anim.hover_t, 1.0 if self._hovered else 0.0)
        pt = max(self._anim.press_t, 1.0 if self.isDown() else 0.0)
        dy = self._anim.y_offset() * 0.65
        rc = QRectF(self.rect()).adjusted(0.5, 0.5 + dy, -0.5, -0.5 + dy)
        r = min(SF(self._radius), rc.width() * 0.5, rc.height() * 0.5)
        enabled = self.isEnabled()
        checked = self.isCheckable() and self.isChecked()
        dark = is_dark_mode()
        icon_name, label = self._resolve_icon_and_label()

        # 纯图标关闭按钮（无文字 + icon_name == "close"）支持细腻的红色微光悬停态
        is_icon_close = (icon_name == "close" and not label)

        if not enabled:
            if dark:
                bg_col = QColor("#242426")
                border_col = QColor("#2C2C2E")
                fg_hex = "#636366"
            else:
                bg_col = QColor("#F2F2F7")
                border_col = QColor("#E5E5EA")
                fg_hex = "#AEAEB2"
        elif is_icon_close and (ht > 0.01 or pt > 0.01):
            base_bg = QColor("#2C2C2E" if dark else "#FFFFFF")
            hov_bg = QColor(255, 69, 58, int(round(36 * ht + 16 * pt)))
            bg_col = lerp_color(base_bg, hov_bg, max(ht, pt))
            border_col = lerp_color(QColor("#38383A" if dark else "#D1D1D6"), QColor(255, 69, 58, 120), max(ht, pt))
            fg_hex = ("#FF453A" if dark else "#D70015") if max(ht, pt) > 0.35 else ("#F5F5F7" if dark else "#1D1D1F")
        elif self._danger:
            bg_col = lerp_color(lerp_color(QColor("#FF3B30"), QColor("#FF453A"), ht), QColor("#D70015"), pt)
            border_col = QColor(255, 255, 255, 42)
            fg_hex = "#FFFFFF"
        elif self._primary or checked:
            base_c = QColor("#0A84FF" if dark else "#0071E3")
            hov_c = QColor("#2997FF" if dark else "#007AFF")
            prs_c = QColor("#0062CC")
            bg_col = lerp_color(lerp_color(base_c, hov_c, ht), prs_c, pt)
            border_col = QColor(255, 255, 255, 42)
            fg_hex = "#FFFFFF"
        else:
            if dark:
                bg_col = lerp_color(lerp_color(QColor("#2C2C2E"), QColor("#3A3A3C"), ht), QColor("#48484A"), pt)
                border_col = lerp_color(lerp_color(QColor("#38383A"), QColor("#545458"), ht), QColor("#636366"), pt)
                fg_hex = "#F5F5F7"
            else:
                bg_col = lerp_color(lerp_color(QColor("#FFFFFF"), QColor("#E5E5EA"), ht), QColor("#D1D1D6"), pt)
                border_col = lerp_color(lerp_color(QColor("#D1D1D6"), QColor("#C7C7CC"), ht), QColor("#AEAEB2"), pt)
                fg_hex = "#1D1D1F"

        paint_control(p, rc, r, bg_col, border_col, dark,
                      active=self._primary or self._danger or checked,
                      enabled=enabled, scale=SF(1))

        font = make_font(12, bold=(self._primary or self._danger or checked))
        p.setFont(font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(label) if label else 0
        icon_sz = SF(13.0 if is_icon_close else 14.0) if icon_name else 0.0
        gap = SF(6.0) if (icon_name and label) else 0.0
        total_w = icon_sz + gap + tw
        start_x = rc.center().x() - total_w * 0.5

        if icon_name:
            icon_rc = QRectF(start_x, rc.center().y() - icon_sz * 0.5, icon_sz, icon_sz)
            icon_col = fg_hex
            if enabled and not self._primary and not self._danger and not checked and not is_icon_close:
                if icon_name in ("video", "play", "pause", "ocr", "translate", "table", "latex", "barcode", "save", "pin", "copy", "settings", "longshot"):
                    icon_col = "#0A84FF" if dark else "#0071E3"
                elif icon_name == "gif":
                    icon_col = "#30D158" if dark else "#248A3D"
            paint_vector_icon(p, icon_name, icon_col, icon_rc)
            start_x += icon_sz + gap

        if label:
            p.setPen(QColor(fg_hex))
            text_rc = QRectF(start_x, rc.top(), tw + SF(4.0), rc.height())
            draw_aligned_text(p, text_rc, label)

        p.end()


class RecorderVectorComboBox(QComboBox):
    """纯矢量深浅双主题自适应下拉选择框：圆角底板、1px 奇偶环描边与右侧矢量 V 型箭头全部由 QPainter 矢量直出"""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(S(30))
        self._apply_popup_style()

    def _apply_popup_style(self) -> None:
        dark = is_dark_mode()
        pop_bg = "#2C2C2E" if dark else "#FFFFFF"
        pop_fg = "#F5F5F7" if dark else "#1D1D1F"
        pop_bd = "#48484A" if dark else "#D1D1D6"
        sel_bg = "#0A84FF" if dark else "#0071E3"
        self.setStyleSheet(
            f"""
            QComboBox {{
                background: transparent;
                border: none;
                padding: 0 {S(26)}px 0 {S(10)}px;
                color: {pop_fg};
                font-family: "{Theme.FONT_UI}";
                font-size: {FS(12)}px;
            }}
            QComboBox QAbstractItemView {{
                background-color: {pop_bg};
                color: {pop_fg};
                selection-background-color: {sel_bg};
                selection-color: #FFFFFF;
                border: 1px solid {pop_bd};
                outline: 0px;
                padding: {S(4)}px;
            }}
            """
        )

    def showPopup(self) -> None:
        self._apply_popup_style()
        super().showPopup()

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

        ht = max(self._anim.hover_t, 1.0 if self._hovered else 0.0)
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = min(SF(8.0), rc.width() * 0.5, rc.height() * 0.5)
        enabled = self.isEnabled()
        dark = is_dark_mode()

        if dark:
            bg_col = QColor("#2C2C2E") if enabled else QColor("#242426")
            if not enabled:
                border_col = QColor("#2C2C2E")
                fg_col = QColor("#636366")
            else:
                border_col = lerp_color(QColor("#38383A"), QColor("#0A84FF"), ht)
                fg_col = QColor("#F5F5F7")
            arrow_hex = "#AEAEB2" if enabled else "#636366"
        else:
            bg_col = QColor("#FFFFFF") if enabled else QColor("#F2F2F7")
            if not enabled:
                border_col = QColor("#E5E5EA")
                fg_col = QColor("#AEAEB2")
            else:
                border_col = lerp_color(QColor("#D1D1D6"), QColor("#0071E3"), ht)
                fg_col = QColor("#1D1D1F")
            arrow_hex = "#515154" if enabled else "#AEAEB2"

        paint_control(p, rc, r, bg_col, border_col, dark,
                      enabled=enabled, scale=SF(1))

        p.setFont(make_font(12))
        p.setPen(fg_col)
        text_rc = rc.adjusted(S(10), 0, -S(24), 0)
        draw_aligned_text(p, text_rc, self.currentText())

        arrow_sz = SF(12.0)
        arrow_rc = QRectF(rc.right() - S(19), rc.center().y() - arrow_sz * 0.5, arrow_sz, arrow_sz)
        paint_vector_icon(p, "chevron_down", arrow_hex, arrow_rc)
        p.end()


def _paint_vector_field(p: QPainter, rect: QRectF, radius: float, bg: QColor, border: QColor, bw: float = 1.0) -> None:
    """输入类控件共用的纯矢量底板：单路径填充 + 奇偶环描边，不依赖 QSS border-radius。"""
    fill_path = QPainterPath()
    fill_path.addRoundedRect(rect, radius, radius)
    p.fillPath(fill_path, bg)
    ring_path = QPainterPath()
    ring_path.setFillRule(Qt.OddEvenFill)
    ring_path.addRoundedRect(rect, radius, radius)
    inner = rect.adjusted(bw, bw, -bw, -bw)
    if inner.width() > 2.0 and inner.height() > 2.0:
        ring_path.addRoundedRect(inner, max(0.5, radius - bw), max(0.5, radius - bw))
    p.fillPath(ring_path, border)


def _field_colors(dark: bool, focused: bool, hovered: bool, enabled: bool = True):
    if not enabled:
        return (QColor("#242426"), QColor("#2C2C2E")) if dark else (QColor("#F2F2F7"), QColor("#E5E5EA"))
    if dark:
        bg = QColor("#141416") if focused else (QColor("#202022") if hovered else QColor("#1C1C1E"))
        border = QColor("#0A84FF") if focused else (QColor("#545458") if hovered else QColor("#38383A"))
    else:
        bg = QColor("#FFFFFF") if focused else (QColor("#F2F2F7") if hovered else QColor("#F5F5F7"))
        border = QColor("#007AFF") if focused else (QColor("#AEAEB2") if hovered else QColor("#D1D1D6"))
    return bg, border


class VectorLineEdit(QLineEdit):
    """纯矢量绘制的自适应深浅色圆角输入框（消除 QSS border-radius 造成的锯齿与双层混色）"""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None, mono: bool = False):
        super().__init__(text, parent)
        self._mono = mono
        self._hovered = False
        self._last_dark: Optional[bool] = None
        self.setAttribute(Qt.WA_Hover, True)
        self.setMinimumHeight(S(30))
        self._sync_text_qss(is_dark_mode())

    def _sync_text_qss(self, dark: bool) -> None:
        if self._last_dark is dark:
            return
        self._last_dark = dark
        font_fam = Theme.FONT_MONO if self._mono else Theme.FONT_UI
        font_wt = "bold" if self._mono else "normal"
        fg_hex = "#F5F5F7" if dark else "#1D1D1F"
        self.setStyleSheet(
            f"""
            QLineEdit {{
                background: transparent;
                border: none;
                padding: 0 {S(10)}px;
                color: {fg_hex};
                selection-background-color: #0A84FF;
                selection-color: #FFFFFF;
                font-family: "{font_fam}";
                font-size: {FS(12)}px;
                font-weight: {font_wt};
            }}
            QLineEdit:disabled {{ color: {"#636366" if dark else "#AEAEB2"}; }}
            """
        )

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        dark = is_dark_mode()
        self._sync_text_qss(dark)

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = min(SF(7.0), rc.width() * 0.5, rc.height() * 0.5)
        focused = self.hasFocus()
        bg_col, border_col = _field_colors(dark, focused, self._hovered, self.isEnabled())
        _paint_vector_field(p, rc, r, bg_col, border_col, 1.4 if focused else 1.0)
        p.end()

        super().paintEvent(event)


class VectorSpinBox(QSpinBox):
    """纯矢量圆角数字输入框：底板、描边与右侧上下箭头均由 QPainterPath 直绘，不使用 QSS border-radius。"""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._hovered = False
        self._last_dark: Optional[bool] = None
        self.setAttribute(Qt.WA_Hover, True)
        self.setMinimumHeight(S(30))
        self._sync_qss(is_dark_mode())

    def _sync_qss(self, dark: bool) -> None:
        if self._last_dark is dark:
            return
        self._last_dark = dark
        fg = "#F5F5F7" if dark else "#1D1D1F"
        muted = "#636366" if dark else "#AEAEB2"
        self.setStyleSheet(
            f"""
            QSpinBox {{
                background: transparent;
                border: none;
                padding: 0 {S(20)}px 0 {S(10)}px;
                color: {fg};
                selection-background-color: #0A84FF;
                selection-color: #FFFFFF;
                font-family: "{Theme.FONT_UI}";
                font-size: {FS(12)}px;
            }}
            QSpinBox:disabled {{ color: {muted}; }}
            QSpinBox::up-button, QSpinBox::down-button {{
                subcontrol-origin: border;
                width: {S(18)}px;
                background: transparent;
                border: none;
            }}
            QSpinBox::up-button {{ subcontrol-position: top right; }}
            QSpinBox::down-button {{ subcontrol-position: bottom right; }}
            QSpinBox::up-arrow, QSpinBox::down-arrow {{ image: none; width: 0; height: 0; }}
            """
        )

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.update()

    def paintEvent(self, event) -> None:
        dark = is_dark_mode()
        self._sync_qss(dark)
        enabled = self.isEnabled()
        focused = self.hasFocus() or self.lineEdit().hasFocus()

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = min(SF(7.0), rc.width() * 0.5, rc.height() * 0.5)
        bg_col, border_col = _field_colors(dark, focused, self._hovered, enabled)
        _paint_vector_field(p, rc, r, bg_col, border_col, 1.4 if focused else 1.0)
        p.end()

        super().paintEvent(event)

        # 上下箭头用纯矢量三角形直绘，按当前可增减状态变灰。
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        on = QColor("#AEAEB2") if dark else QColor("#515154")
        off = QColor("#48484A") if dark else QColor("#C7C7CC")
        cx = rc.right() - SF(10.0)
        half_w, tri_h, gap = SF(3.6), SF(3.2), SF(2.2)
        cy = rc.center().y()
        steps = self.stepEnabled()
        up = QPainterPath()
        up.moveTo(cx - half_w, cy - gap)
        up.lineTo(cx + half_w, cy - gap)
        up.lineTo(cx, cy - gap - tri_h)
        up.closeSubpath()
        p.fillPath(up, on if enabled and steps & QSpinBox.StepUpEnabled else off)
        down = QPainterPath()
        down.moveTo(cx - half_w, cy + gap)
        down.lineTo(cx + half_w, cy + gap)
        down.lineTo(cx, cy + gap + tri_h)
        down.closeSubpath()
        p.fillPath(down, on if enabled and steps & QSpinBox.StepDownEnabled else off)
        p.end()


class VectorProgressBar(QProgressBar):
    """纯矢量圆角进度条：轨道、进度块与文字全部在 paintEvent 中矢量直绘。"""

    def paintEvent(self, event) -> None:
        dark = is_dark_mode()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = min(SF(5.0), rc.height() * 0.5)
        track, border = (QColor("#1C1C1E"), QColor("#38383A")) if dark else (QColor("#FFFFFF"), QColor("#D1D1D6"))
        _paint_vector_field(p, rc, r, track, border)

        span = self.maximum() - self.minimum()
        ratio = (self.value() - self.minimum()) / span if span > 0 else 0.0
        ratio = max(0.0, min(1.0, ratio))
        if ratio > 0.0:
            inner = rc.adjusted(1.5, 1.5, -1.5, -1.5)
            width = max(inner.height(), inner.width() * ratio)
            chunk_rc = QRectF(inner.left(), inner.top(), min(inner.width(), width), inner.height())
            cr = min(max(0.5, r - 1.5), chunk_rc.height() * 0.5)
            chunk = QPainterPath()
            chunk.addRoundedRect(chunk_rc, cr, cr)
            p.fillPath(chunk, QColor("#0A84FF"))

        if self.isTextVisible() and self.text():
            p.setFont(make_font(11))
            p.setPen(QColor("#F5F5F7") if dark or ratio >= 0.5 else QColor("#1D1D1F"))
            p.drawText(rc, Qt.AlignCenter, self.text())
        p.end()


class HudIconBadge(QWidget):
    """Apple HUD 顶栏彩色圆角矢量图标徽章（与首选项设置窗口完全一致）"""

    def __init__(self, icon_name: str, color_hex: str = "#0A84FF", size_px: int = 28, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._icon_name = icon_name
        self._color_hex = color_hex
        self.setFixedSize(S(size_px), S(size_px))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rc = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        r = SF(7.0)
        path = QPainterPath()
        path.addRoundedRect(rc, r, r)
        p.fillPath(path, QColor(self._color_hex))

        ring = QPainterPath()
        ring.setFillRule(Qt.OddEvenFill)
        ring.addRoundedRect(rc, r, r)
        in_rc = rc.adjusted(1.0, 1.0, -1.0, -1.0)
        if in_rc.width() > 2.0 and in_rc.height() > 2.0:
            ring.addRoundedRect(in_rc, max(0.5, r - 1.0), max(0.5, r - 1.0))
        p.fillPath(ring, QColor(255, 255, 255, 48))

        pad = max(SF(4.5), rc.width() * 0.175)
        paint_vector_icon(p, self._icon_name, "#FFFFFF", rc.adjusted(pad, pad, -pad, -pad))
        p.end()


def _base_pro_dialog_qss() -> str:
    """无边框 Apple HUD 子窗口深浅双主题自适应样式（外框、卡片、按钮与下拉框均由纯矢量 QPainter 接管）"""
    dark = is_dark_mode()
    card_c = "#1C1C1E" if dark else "#FFFFFF"
    bdr_c = "#38383A" if dark else "#D1D1D6"
    txt_main = "#F5F5F7" if dark else "#1D1D1F"
    txt_sub = "#98989D" if dark else "#6E6E73"
    badge_bg = "rgba(10, 132, 255, 36)" if dark else "#E8F2FF"
    badge_fg = "#64D2FF" if dark else "#0066CC"
    badge_bdr = "rgba(10, 132, 255, 95)" if dark else "#B3D7FF"
    accent_c = "#0A84FF" if dark else "#0071E3"
    hdr_bg = "#2C2C2E" if dark else "#F2F2F7"
    sel_bg = "rgba(10, 132, 255, 72)" if dark else "rgba(0, 113, 227, 45)"

    return (
        f"""
        QDialog {{
            background: transparent;
            font-family: "{Theme.FONT_UI}";
        }}
        QLabel {{
            background: transparent;
            border: none;
            color: {txt_main};
            font-family: "{Theme.FONT_UI}";
            font-size: {FS(12)}px;
        }}
        QLabel#dlgTitle {{
            color: {txt_main};
            font-size: {FS(14)}px;
            font-weight: bold;
        }}
        QLabel#dlgSubTitle {{
            color: {txt_sub};
            font-size: {FS(11)}px;
        }}
        QLabel#proBadge {{
            background-color: {badge_bg};
            color: {badge_fg};
            border: 1px solid {badge_bdr};
            border-radius: {S(6)}px;
            padding: {S(2)}px {S(8)}px;
            font-size: {FS(11)}px;
            font-weight: bold;
        }}
        QPlainTextEdit, QTextBrowser, QTableWidget, QLineEdit {{
            font-family: "{Theme.FONT_UI}", "{Theme.FONT_MONO}";
            font-size: {FS(13)}px;
            border: 1px solid {bdr_c};
            border-radius: {S(8)}px;
            padding: {S(8)}px;
            background-color: {card_c};
            color: {txt_main};
            selection-background-color: {sel_bg};
            selection-color: {txt_main};
        }}
        QPlainTextEdit#borderlessEdit, QTableWidget#borderlessTable {{
            border: none;
            background: transparent;
            padding: {S(4)}px;
        }}
        QPlainTextEdit:focus, QLineEdit:focus {{
            border: 1.5px solid {accent_c};
        }}
        QPlainTextEdit#borderlessEdit:focus {{
            border: none;
        }}
        QHeaderView::section {{
            background-color: {hdr_bg};
            color: {txt_main};
            border: none;
            border-right: 1px solid {bdr_c};
            border-bottom: 1px solid {bdr_c};
            padding: {S(5)}px {S(8)}px;
            font-size: {FS(12)}px;
            font-weight: bold;
        }}
        QTableCornerButton::section {{
            background-color: {hdr_bg};
            border: none;
            border-right: 1px solid {bdr_c};
            border-bottom: 1px solid {bdr_c};
        }}
        QCheckBox {{
            color: {txt_sub};
            font-size: {FS(12)}px;
            spacing: {S(6)}px;
        }}
        QSlider::groove:horizontal {{
            height: {S(5)}px;
            border-radius: {S(2)}px;
            background: {"#38383A" if dark else "#D1D1D6"};
        }}
        QSlider::sub-page:horizontal {{
            border-radius: {S(2)}px;
            background: {accent_c};
        }}
        QSlider::handle:horizontal {{
            width: {S(14)}px;
            height: {S(14)}px;
            margin: -{S(5)}px 0;
            border-radius: {S(7)}px;
            background: #FFFFFF;
            border: 1.5px solid {accent_c};
        }}
        QScrollBar:vertical {{
            background: transparent;
            width: {S(8)}px;
            margin: {S(2)}px;
        }}
        QScrollBar::handle:vertical {{
            background: {"#48484A" if dark else "#C7C7CC"};
            border-radius: {S(4)}px;
            min-height: {S(28)}px;
        }}
        QScrollBar::handle:vertical:hover {{
            background: {"#636366" if dark else "#AEAEB2"};
        }}
        QScrollBar:horizontal {{
            background: transparent;
            height: {S(8)}px;
            margin: {S(2)}px;
        }}
        QScrollBar::handle:horizontal {{
            background: {"#48484A" if dark else "#C7C7CC"};
            border-radius: {S(4)}px;
            min-width: {S(28)}px;
        }}
        QScrollBar::handle:horizontal:hover {{
            background: {"#636366" if dark else "#AEAEB2"};
        }}
        QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
            width: 0px;
            height: 0px;
            border: none;
            background: transparent;
        }}
        """
    )


class HudTitleLabel(QLabel):
    """顶栏标题与徽章共用可见中心线，保留 QLabel 的布局与无障碍文本。"""
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        painter.setFont(self.font())
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        text = painter.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        draw_aligned_text(painter, QRectF(rect), text, self.alignment())
        painter.end()


class ProHudDialog(QDialog):
    """
    无边框 Apple HUD 通用子窗口基类（对齐首选项设置与录屏工作台）：
    - 移除系统原生 Windows 标题栏，使用 2x 超采样离屏高斯阴影 HUD 圆角底板（paint_hud_card）；
    - 顶栏统一配备彩色矢量图标徽章（HudIconBadge）、主副标题、自定义右侧工具区与纯矢量关闭按钮；
    - 支持按住窗口空白处或顶栏任意拖拽移动，并实时响应系统深浅主题切换与入场动效。
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._shadow_pad = S(12)
        self._drag_offset: Optional[QPoint] = None
        self.setStyleSheet(_base_pro_dialog_qss())
        # 从识字结果继续打开翻译时，沿用最初的截图区域。
        from window_layout import set_dialog_anchor
        set_dialog_anchor(self, getattr(parent, "_lumipin_source_rect", None))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        from window_layout import fit_dialog_to_screen
        if getattr(self, "_lumipin_anchor_pending", False):
            fit_dialog_to_screen(self, self.size())
        # 来源定位的弹窗原地淡入，避免边缘处位移动画越出工作区。
        anchored = getattr(self, "_lumipin_source_rect", None) is not None
        animate_window_entrance(self, slide_dy=0 if anchored else S(10), duration_ms=195, spring=False)

    def hideEvent(self, event):
        animation = getattr(self, "_lumipin_resize_anim", None)
        if animation is not None:
            animation.stop()
        super().hideEvent(event)

    def exec_(self) -> int:
        # 识字 / 翻译等弹窗挂在常驻的 dock 或贴图下，关闭后延迟释放，避免反复打开时内存持续增长。
        # deleteLater 在回到事件循环后才执行，调用方紧接着读取控件状态仍然安全。
        result = super().exec_()
        self.deleteLater()
        return result

    def refresh_hud_theme(self) -> None:
        self.setStyleSheet(_base_pro_dialog_qss())
        for child in self.findChildren(QWidget):
            if hasattr(child, "_apply_popup_style"):
                child._apply_popup_style()
            child.update()
        self.update()

    def build_hud_header(
        self,
        icon_name: str,
        badge_color: str,
        title_text: str,
        subtitle_text: str = "",
        right_widgets: Optional[List[QWidget]] = None,
    ) -> QHBoxLayout:
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(S(8))

        badge = HudIconBadge(icon_name, badge_color, size_px=26, parent=self)
        top_row.addWidget(badge)

        self.hud_title_lbl = HudTitleLabel(title_text, self)
        self.hud_title_lbl.setObjectName("dlgTitle")
        if subtitle_text:
            self.hud_title_lbl.setToolTip(subtitle_text)
        top_row.addWidget(self.hud_title_lbl)
        top_row.addStretch(1)

        if right_widgets:
            for w in right_widgets:
                top_row.addWidget(w)

        self.hud_close_btn = RecorderVectorButton("", self, icon_name="close", radius=7.0)
        self.hud_close_btn.setFixedSize(S(28), S(28))
        self.hud_close_btn.setToolTip("关闭窗口 (Esc)")
        self.hud_close_btn.clicked.connect(self.reject)
        top_row.addWidget(self.hud_close_btn)
        return top_row

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pad = self._shadow_pad
        body = QRectF(self.rect().adjusted(pad, pad, -pad, -pad))
        paint_hud_card(p, body, SF(14.0), shadow=True, alpha=248)
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            child = self.childAt(event.pos())
            if child is None or isinstance(child, (QLabel, HudIconBadge)):
                animation = getattr(self, "_lumipin_resize_anim", None)
                if animation is not None:
                    animation.stop()
                self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self._lumipin_user_positioned = True
            self.move(event.globalPos() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class AiEngineConfigDialog(ProHudDialog):
    """AI 翻译引擎配置弹窗：支持内置免配置神经网络翻译，或接入 DeepSeek / 豆包 / 通义千问 / OpenAI 大模型"""

    def __init__(self, parent: Optional[QWidget] = None, config: Optional[ConfigManager] = None):
        super().__init__(parent)
        self.cfg = config or ConfigManager()
        self.setWindowTitle("AI 翻译引擎设置")
        pad = self._shadow_pad + S(12)
        self.resize(S(480), S(390))

        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SetNoConstraint)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(S(8))
        layout.addLayout(self.build_hud_header("settings", "#0A84FF", "翻译引擎设置"))

        self.form_scroll = FormScrollArea(self)
        layout.addWidget(self.form_scroll, 1)
        body = self.form_scroll.widget()
        form = body.layout()
        self.provider_combo = RecorderVectorComboBox(body)
        self.provider_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.provider_combo.addItem("自动选择", "auto")
        self.provider_combo.addItem("仅使用免配置翻译", "neural")
        self.provider_combo.addItem("优先使用自定义模型", "llm")
        cur_p = str(self.cfg.get("AI.Provider", "auto") or "auto")
        idx_p = self.provider_combo.findData(cur_p)
        if idx_p >= 0:
            self.provider_combo.setCurrentIndex(idx_p)

        self.url_edit = QLineEdit(str(self.cfg.get("AI.BaseUrl", "https://api.deepseek.com/v1") or ""), body)
        self.url_edit.setPlaceholderText("例如 https://api.deepseek.com/v1 或豆包/千问兼容地址")
        self.model_edit = QLineEdit(str(self.cfg.get("AI.Model", "deepseek-chat") or ""), body)
        self.model_edit.setPlaceholderText("例如 deepseek-chat / gpt-4o-mini / qwen-plus")
        self.key_edit = QLineEdit(str(self.cfg.get("AI.ApiKey", "") or ""), body)
        self.key_edit.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        self.key_edit.setPlaceholderText("按需填写自定义模型使用的密钥")
        for title, field in (("优先引擎", self.provider_combo), ("API 地址", self.url_edit),
                             ("模型名称", self.model_edit), ("API Key", self.key_edit)):
            label = QLabel(title, body)
            label.setBuddy(field)
            field.setAccessibleName(title)
            form.addWidget(label)
            form.addWidget(field)
        self.status = QLabel(body)
        self.status.setWordWrap(True)
        self.status.hide()
        form.addWidget(self.status)
        form.addStretch()

        btn_row = QHBoxLayout()
        btn_row.setSpacing(S(8))
        btn_row.addStretch(1)
        cancel_btn = RecorderVectorButton("取消", self)
        cancel_btn.clicked.connect(self.reject)
        save_btn = RecorderVectorButton("保存并立即生效", self, primary=True, icon_name="check")
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        fit_dialog_to_screen(self, QSize(S(480), max(S(390), self.layout().sizeHint().height())))

    def _save(self) -> None:
        previous = self.cfg.get("AI")
        settings = dict(previous) if isinstance(previous, dict) else {}
        settings.update(
            Provider=self.provider_combo.currentData() or "auto",
            BaseUrl=self.url_edit.text().strip() or "https://api.deepseek.com/v1",
            Model=self.model_edit.text().strip() or "deepseek-chat",
            ApiKey=self.key_edit.text().strip(),
        )
        self.cfg.set("AI", settings, auto_save=False)
        if not self.cfg.save():
            self.cfg.set("AI", previous, auto_save=False)
            self.status.setText("设置保存失败。请检查配置目录权限或磁盘空间，然后重试。")
            self.status.show()
            self.form_scroll.widget().layout().activate()
            self.form_scroll.reveal(self.status)
            return
        self.accept()


class TranslateDialog(ProHudDialog):
    """
    【图像翻译 / 文本翻译 (Ctrl + Q)】：
    支持「图片到文本」与「图片到图片（原位译文覆盖）」双模式，支持智能中英互译、17 种目标语言与一键生成译文贴图。
    """

    pinTranslatedRequested = pyqtSignal(QImage)
    historyUpdated = pyqtSignal(str)
    _ocr_ready = pyqtSignal(object, object)

    def __init__(
        self,
        src_qimg: QImage,
        initial_text: str = "",
        parent: Optional[QWidget] = None,
        on_pin_callback: Optional[Callable[[QImage], None]] = None,
        on_pin_image: Optional[Callable[[QImage], None]] = None,
        config=None,
        history_path="",
        *,
        recognized_source=None,
    ):
        super().__init__(parent)
        self.src_qimg = src_qimg.copy() if not src_qimg.isNull() else QImage()
        clean_init = "" if OcrEngine.is_error_or_empty_text(initial_text) else initial_text.strip()
        self.initial_text = clean_init
        self._source_edited = False
        self.on_pin_callback = on_pin_image or on_pin_callback
        self._recognized_source = recognized_source or ("", [])
        self.translated_qimg = QImage()
        self.config = config
        self.history_path = history_path
        self._valid_translation = False
        self.task = LatestTask(self, "LumiTranslate")
        self.task.succeeded.connect(self._translation_ready)
        self.task.failed.connect(self._translation_failed)
        self.task.busyChanged.connect(self._translation_busy)
        self._ocr_ready.connect(self._show_recognized_source)

        self.setWindowTitle("LumiPin (流光贴) · 图像与文本智能翻译 (Ctrl+Q)")
        pad = self._shadow_pad
        self.resize(S(460), S(320))

        root = QVBoxLayout(self)
        root.setContentsMargins(pad + S(18), pad + S(10), pad + S(18), pad + S(12))
        root.setSpacing(S(6))

        # 顶栏右侧纯矢量控制组件
        self.mode_combo = RecorderVectorComboBox(self)
        self.mode_combo.setFixedWidth(S(115))
        self.mode_combo.setToolTip("翻译模式")
        self.mode_combo.addItem("文字翻译", "img2text")
        if self.src_qimg.isNull():
            self.mode_combo.hide()
        else:
            self.mode_combo.addItem("图片翻译", "img2img")
        self.mode_combo.currentIndexChanged.connect(self._run_translation)

        self.lang_combo = RecorderVectorComboBox(self)
        self.lang_combo.setFixedWidth(S(145))
        self.lang_combo.setToolTip("目标语言")
        for code, label in RecognitionEngine.TRANSLATE_LANGUAGES:
            self.lang_combo.addItem(label, code)
        self.lang_combo.currentIndexChanged.connect(self._run_translation)

        retrans_btn = self.retrans_btn = RecorderVectorButton("立即翻译", self, icon_name="translate")
        retrans_btn.setMinimumHeight(S(30))
        retrans_btn.clicked.connect(self._run_translation)

        ai_cfg_btn = RecorderVectorButton("引擎设置", self, icon_name="settings")
        ai_cfg_btn.setMinimumHeight(S(30))
        ai_cfg_btn.clicked.connect(self._open_ai_config)

        root.addLayout(
            self.build_hud_header(
                "translate",
                "#5E5CE6",
                "翻译",
                "支持 17 语种互译与原位贴图覆盖 (Ctrl+Q)",
                right_widgets=[ai_cfg_btn],
            )
        )
        options_row = QHBoxLayout()
        options_row.setSpacing(S(8))
        for control in (self.mode_combo, self.lang_combo):
            options_row.addWidget(control)
        options_row.addStretch(1)
        options_row.addWidget(retrans_btn)
        root.addLayout(options_row)

        # 中部双栏：左侧纯矢量圆角画布预览，右侧上下双矢量卡片（原文编辑框 + 译文结果框）
        mid_row = QHBoxLayout()
        mid_row.setSpacing(S(12))

        self.img_preview_lbl = RecorderPreviewCanvas("纯文本翻译模式", self)
        self.img_preview_lbl.setFixedWidth(S(220))
        self.img_preview_lbl.hide()
        mid_row.addWidget(self.img_preview_lbl, 4)

        right_col = QVBoxLayout()
        right_col.setSpacing(S(6))

        src_card = self.source_card = VectorCardFrame(self, radius=10.0)
        src_lay = QVBoxLayout(src_card)
        src_lay.setContentsMargins(S(10), S(4), S(10), S(4))
        src_lay.setSpacing(S(4))
        source_row = QHBoxLayout()
        self.source_toggle = RecorderVectorButton("展开原文", src_card)
        self.source_toggle.setCheckable(True)
        self.source_toggle.setToolTip("查看、修改或粘贴原文")
        source_row.addWidget(self.source_toggle)
        source_row.addStretch(1)
        source_tip = QLabel("可编辑后重新翻译", src_card)
        source_tip.setObjectName("dlgSubTitle")
        source_row.addWidget(source_tip)
        src_lay.addLayout(source_row)
        self.src_edit = QPlainTextEdit(src_card)
        self.src_edit.setObjectName("borderlessEdit")
        self.src_edit.setPlaceholderText("正在识别图中文字，或直接在此输入/粘贴需要翻译的文本...")
        if self.initial_text:
            self.src_edit.setPlainText(self.initial_text)
        self.src_edit.setMinimumHeight(S(40))
        self.src_edit.setMaximumHeight(S(105))
        self.src_edit.hide()
        self.source_toggle.toggled.connect(self.src_edit.setVisible)
        self.source_toggle.toggled.connect(
            lambda checked: self.source_toggle.setText("收起原文" if checked else "展开原文"))
        src_lay.addWidget(self.src_edit, 1)
        right_col.addWidget(src_card, 0)

        dst_card = VectorCardFrame(self, radius=10.0)
        dst_lay = QVBoxLayout(dst_card)
        dst_lay.setContentsMargins(S(10), S(6), S(10), S(6))
        dst_lay.setSpacing(S(4))
        self.dst_hdr = QLabel("译文", dst_card)
        self.dst_hdr.setObjectName("dlgSubTitle")
        dst_lay.addWidget(self.dst_hdr)
        from window_layout import ContentResultEdit
        self.dst_edit = ContentResultEdit(dst_card)
        self.dst_edit.setObjectName("borderlessEdit")
        self.dst_edit.setMinimumHeight(S(48))
        self.dst_edit.setReadOnly(True)
        self.dst_edit.setStyleSheet(f"font-family: '{Theme.FONT_UI}'; font-size: {S(16)}px;")
        self.dst_edit.setPlaceholderText("正在生成译文...")
        dst_lay.addWidget(self.dst_edit, 1)
        right_col.addWidget(dst_card, 3)

        # 兼容旧属性引用 self.text_edit
        self.text_edit = self.dst_edit

        mid_row.addLayout(right_col, 5)
        root.addLayout(mid_row, 1)

        # 底部操作栏
        bot_row = QHBoxLayout()
        bot_row.setSpacing(S(8))
        self.status_lbl = QLabel("准备翻译…", self)
        self.status_lbl.setObjectName("dlgSubTitle")
        self.status_lbl.setWordWrap(True)
        root.addWidget(self.status_lbl)
        self.copy_source_btn = RecorderVectorButton("复制原文", self, icon_name="copy")
        self.copy_source_btn.clicked.connect(self._copy_source)
        self.copy_source_btn.hide()
        bot_row.addWidget(self.copy_source_btn)
        bot_row.addStretch(1)

        pin_img_btn = self.pin_img_btn = RecorderVectorButton("贴出译文图", self, icon_name="pin")
        pin_img_btn.clicked.connect(self._pin_translated_image)
        bot_row.addWidget(pin_img_btn)
        pin_img_btn.hide()

        copy_btn = self.copy_btn = RecorderVectorButton("复制译文", self, primary=True, icon_name="copy")
        copy_btn.setToolTip("复制译文并关闭窗口")
        copy_btn.setEnabled(False)
        copy_btn.clicked.connect(self._copy_and_close)
        bot_row.addWidget(copy_btn)

        self.cancel_btn = RecorderVectorButton("取消", self)
        self.cancel_btn.clicked.connect(self._cancel_translation)
        self.cancel_btn.hide()
        bot_row.addWidget(self.cancel_btn)
        root.addLayout(bot_row)

        self._content_timer = QTimer(self)
        self._content_timer.setSingleShot(True)
        self._content_timer.setInterval(60)
        self._content_timer.timeout.connect(self._resize_content)
        self.dst_edit.textChanged.connect(self._content_timer.start)
        self.dst_edit.textChanged.connect(self._sync_result_controls)
        self.src_edit.textChanged.connect(self._source_changed)
        self.source_toggle.toggled.connect(lambda checked: self._content_timer.start())
        self._auto_start_timer = QTimer(self)
        self._auto_start_timer.setSingleShot(True)
        self._auto_start_timer.timeout.connect(self._init_ocr_and_translate)
        self._auto_start_timer.start(30)

    def _resize_content(self):
        from window_layout import fit_text_result
        extra = S(232) if not self.img_preview_lbl.isHidden() else 0
        fit_text_result(self, self.dst_edit, minimum_width=692 if extra else 460, preview_width=extra)

    def showEvent(self, event) -> None:
        self._resize_content()
        super().showEvent(event)

    def _open_ai_config(self) -> None:
        dlg = AiEngineConfigDialog(self, config=self.config)
        if dlg.exec_() == QDialog.Accepted:
            self.config = dlg.cfg
            self._run_translation()

    def _init_ocr_and_translate(self) -> None:
        if self.task.future is None:
            self._run_translation()

    def _translation_busy(self, busy):
        self.src_edit.setReadOnly(busy)
        self.cancel_btn.setVisible(busy)
        self._content_timer.start()
        self._sync_result_controls()

    def _sync_result_controls(self):
        available = not self.task.busy and self._valid_translation
        image_mode = self.mode_combo.currentData() == "img2img"
        self.dst_edit.setReadOnly(not available or image_mode)
        self.copy_btn.setEnabled(available and bool(self.dst_edit.toPlainText().strip()))
        self.pin_img_btn.setVisible(self._can_pin_translated_image())

    def _can_pin_translated_image(self):
        return (self._valid_translation and not self.task.busy and self.mode_combo.currentData() == "img2img"
                and not self.translated_qimg.isNull()
                and (self.on_pin_callback is not None or self.receivers(self.pinTranslatedRequested) > 0))

    def _clear_translation(self):
        self._valid_translation = False
        self.translated_qimg = QImage()
        self.dst_edit.clear()
        self.dst_hdr.setText("译文")
        self.copy_source_btn.hide()
        self._sync_result_controls()

    def _source_changed(self):
        self._source_edited = True
        if self.mode_combo.currentData() == "img2img":
            return
        self._clear_translation()
        self.task.cancel()
        self.dst_edit.setPlaceholderText("等待重新翻译")
        self.status_lbl.setText("原文已修改，请重新翻译")

    def _cancel_translation(self):
        self.task.cancel()
        self.dst_edit.setPlaceholderText("翻译已取消")
        self.status_lbl.setText("已取消；可以修改原文或语言后重新翻译")
        self._show_source_fallback()

    def _translation_failed(self, message):
        self._clear_translation()
        self.status_lbl.setText(message)
        self.dst_edit.setPlaceholderText("翻译未完成，请重试")
        self._show_source_fallback()

    def _show_source_fallback(self):
        if self.mode_combo.currentData() != "img2img":
            self.source_toggle.setChecked(True)
        self.copy_source_btn.setVisible(bool(self._source_to_copy()))

    def _source_to_copy(self):
        if self.mode_combo.currentData() == "img2img":
            return self._recognized_source[0].strip()
        return self.src_edit.toPlainText().strip()

    def _copy_source(self):
        source = self._source_to_copy()
        if not self.task.busy and not self.copy_source_btn.isHidden() and source:
            QApplication.clipboard().setText(source)
            self.status_lbl.setText("已复制原文，可重新翻译")

    def _show_recognized_source(self, cancel, recognized_source):
        # 信号在 GUI 事件循环交付，届时任务可能已经取消或被新请求替换。
        if not cancel.is_set() and self.task.busy:
            self._keep_recognized_source(recognized_source)
            self.status_lbl.setText("已识别文字，正在翻译…")

    def _keep_recognized_source(self, recognized_source):
        self._recognized_source = recognized_source
        recognized, _ = recognized_source
        if recognized and not self._source_edited and not self.src_edit.toPlainText().strip():
            with QSignalBlocker(self.src_edit):
                self.src_edit.setPlainText(recognized)

    def _translation_ready(self, result):
        recognized_source, translated, image, path, target = result
        self._keep_recognized_source(recognized_source)
        self.initial_text = self.src_edit.toPlainText()
        self.translated_qimg = image
        self._valid_translation = bool(translated)
        self.dst_edit.setPlainText(translated)
        self._sync_result_controls()
        if self.mode_combo.currentData() == "img2img":
            self._update_image_preview(image)
        self.dst_hdr.setText("译文 · " + dict(RecognitionEngine.TRANSLATE_LANGUAGES).get(target, target))
        self.status_lbl.setText("离线词典结果，仅供参考" if translated.startswith("【离线词典") else "翻译完成")
        if self.config and not path and not self.src_qimg.isNull():
            self.status_lbl.setText("翻译完成；历史未保存，可复制译文")
        self.retrans_btn.setText("重新翻译")
        if path:
            self.history_path = path
            self.historyUpdated.emit(path)

    def _run_translation(self) -> None:
        self._auto_start_timer.stop()
        target = self.lang_combo.currentData() or "auto"
        image_mode = self.mode_combo.currentData() == "img2img"
        self.img_preview_lbl.setVisible(image_mode)
        self.source_card.setVisible(not image_mode)
        source = "" if image_mode else self.src_edit.toPlainText().strip()
        if not image_mode and not source and (self._source_edited or self.src_qimg.isNull()):
            # 清空原文是明确编辑，切换语言或切回文字模式时不再使用旧的识别内容。
            self.task.cancel()
            self._clear_translation()
            self.dst_edit.setPlaceholderText("输入原文后可翻译")
            self.status_lbl.setText("请输入或粘贴要翻译的原文")
            self._show_source_fallback()
            return
        image = self.src_qimg.copy()
        recognized_source = self._recognized_source
        config, path = self.config, self.history_path
        history = config.history_store if config else None
        max_count = config.get("Pin.MaxHistoryCount", 25) if config else 25
        settings = dict(config.get("AI", {})) if config else None
        self._clear_translation()
        if image_mode:
            self._update_image_preview(image)
        self.dst_edit.setPlaceholderText("正在生成译文…")
        self.status_lbl.setText("正在识别并翻译…" if not (source or recognized_source[0]) else "正在翻译…")

        def work(cancel):
            recognized, layout = recognized_source
            if not image.isNull() and ((image_mode and not layout) or not (source or recognized)):
                recognized, layout = recognize_image(image, cancel=cancel)
                check_cancelled(cancel)
                if recognized:
                    self._ocr_ready.emit(cancel, (recognized, layout))
            check_cancelled(cancel)
            text = source or recognized
            if image_mode and not layout:
                raise ValueError("未识别到文字位置，可切换为文字翻译后输入原文。")
            if not text:
                raise ValueError("未识别到文字，可展开原文输入或粘贴内容。")
            _, resolved_target = RecognitionEngine.resolve_target_lang(text, target)
            if image_mode:
                translations = {}
                for block in layout:
                    block_text = block.get("text", "").strip()
                    if block_text and block_text not in translations:
                        translations[block_text] = translate_text_cached(block_text, resolved_target, cancel, settings)
                rendered, translated = RecognitionEngine.render_image_to_image_translation(
                    image, layout, resolved_target, translations=translations, cancel=cancel)
            else:
                translated = translate_text_cached(text, target, cancel, settings)
                rendered = image
            saved = record_recognition(history, image, text, path, translated, max_count, cancel)
            return (recognized, layout), translated, rendered, saved, resolved_target
        self.task.start(work)

    def done(self, result):
        self._auto_start_timer.stop()
        self.task.close()
        self._content_timer.stop()
        super().done(result)

    def _update_image_preview(self, qimg: QImage) -> None:
        if qimg.isNull():
            self.img_preview_lbl.setPixmap(None)
            self.img_preview_lbl.setText("纯文本翻译模式")
            return
        pix = QPixmap.fromImage(qimg).scaled(
            QSize(S(290), S(380)), Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self.img_preview_lbl.setPixmap(pix)

    def _pin_translated_image(self) -> None:
        if not self._can_pin_translated_image():
            return
        try:
            if self.on_pin_callback:
                self.on_pin_callback(self.translated_qimg)
        except (OSError, RuntimeError):
            self.status_lbl.setText("译文图未能贴出，可重试或复制译文。")
            return
        self.pinTranslatedRequested.emit(self.translated_qimg)
        self.accept()

    def _copy_and_close(self) -> None:
        text = self.dst_edit.toPlainText().strip()
        if not self._valid_translation or self.task.busy or not text:
            return
        QApplication.clipboard().setText(text)
        self.accept()


class TableRecognizeDialog(ProHudDialog):
    """
    【表格识别 (Shift + Q)】：
    识别图像中的表格行列结构，提供可编辑表格预览，支持一键导出 Excel (.csv / .xlsx) 或复制为 Excel / Markdown 格式。
    """

    def __init__(self, src_qimg: QImage, initial_text_or_parent=None, parent: Optional[QWidget] = None):
        if isinstance(initial_text_or_parent, QWidget) and parent is None:
            parent = initial_text_or_parent
            self.initial_text = ""
        else:
            self.initial_text = str(initial_text_or_parent or "")
        super().__init__(parent)
        self.src_qimg = src_qimg.copy()
        self.setWindowTitle("LumiPin (流光贴) · 表格识别与 Excel 导出 (Shift+Q)")
        pad = self._shadow_pad
        self.resize(S(740) + pad * 2, S(480) + pad * 2)

        root = QVBoxLayout(self)
        root.setContentsMargins(pad + S(18), pad + S(14), pad + S(18), pad + S(16))
        root.setSpacing(S(10))

        root.addLayout(
            self.build_hud_header(
                "table",
                "#30D158",
                "智能表格识别与结构化导出",
                "可直接双击任意单元格微调文字，一键复制至 Excel 或导出 CSV / Markdown (Shift+Q)",
            )
        )

        table_card = VectorCardFrame(self, radius=10.0)
        table_lay = QVBoxLayout(table_card)
        table_lay.setContentsMargins(S(8), S(8), S(8), S(8))
        self.table_widget = QTableWidget(table_card)
        self.table_widget.setObjectName("borderlessTable")
        self.table_widget.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table_lay.addWidget(self.table_widget, 1)
        root.addWidget(table_card, 1)

        bot_row = QHBoxLayout()
        bot_row.setSpacing(S(8))
        self.info_lbl = QLabel("正在解析表格行列结构...", self)
        self.info_lbl.setObjectName("dlgSubTitle")
        bot_row.addWidget(self.info_lbl, 1)

        copy_md_btn = RecorderVectorButton("复制 Markdown 表格", self, icon_name="copy")
        copy_md_btn.clicked.connect(self._copy_as_markdown)
        bot_row.addWidget(copy_md_btn)

        copy_tsv_btn = RecorderVectorButton("复制 Excel 粘贴格式", self, icon_name="table")
        copy_tsv_btn.clicked.connect(self._copy_as_tsv)
        bot_row.addWidget(copy_tsv_btn)

        export_btn = RecorderVectorButton("导出保存为 Excel 文件...", self, primary=True, icon_name="save")
        export_btn.clicked.connect(self._export_excel)
        bot_row.addWidget(export_btn)

        close_btn = RecorderVectorButton("关闭", self)
        close_btn.clicked.connect(self.reject)
        bot_row.addWidget(close_btn)
        root.addLayout(bot_row)

        self._recognition_closed = False
        self._result_buttons = (copy_md_btn, copy_tsv_btn, export_btn)
        for button in self._result_buttons:
            button.setEnabled(False)
        self.task = LatestTask(self, "LumiTable")
        self.task.succeeded.connect(self._table_ready)
        self.task.failed.connect(self.info_lbl.setText)
        QTimer.singleShot(30, self._populate_table)

    def _populate_table(self) -> None:
        if self._recognition_closed:
            return
        raw_init = "" if OcrEngine.is_error_or_empty_text(self.initial_text) else self.initial_text
        if raw_init and ("\t" in raw_init or "  " in raw_init):
            matrix = [re.split(r"\t|\s{2,}", line.strip()) for line in raw_init.splitlines() if line.strip()]
            self._table_ready(matrix)
        else:
            image = self.src_qimg.copy()
            self.task.start(lambda cancel: RecognitionEngine.recognize_table(image, cancel=cancel))

    def _table_ready(self, matrix) -> None:
        rows = len(matrix)
        cols = max(len(r) for r in matrix) if rows > 0 else 1
        self.table_widget.setRowCount(rows)
        self.table_widget.setColumnCount(cols)
        for r_idx, row_data in enumerate(matrix):
            for c_idx, val in enumerate(row_data):
                self.table_widget.setItem(r_idx, c_idx, QTableWidgetItem(val))
        self.info_lbl.setText(f"已识别 {rows} 行 × {cols} 列（可直接粘贴至 Excel 或导出文件）")
        for button in self._result_buttons:
            button.setEnabled(bool(rows))

    def done(self, result):
        self._recognition_closed = True
        self.task.close()
        super().done(result)

    def _collect_matrix(self) -> List[List[str]]:
        rows = self.table_widget.rowCount()
        cols = self.table_widget.columnCount()
        mat: List[List[str]] = []
        for r in range(rows):
            row_vals = []
            for c in range(cols):
                it = self.table_widget.item(r, c)
                row_vals.append(it.text().strip() if it else "")
            mat.append(row_vals)
        return mat

    def _copy_as_tsv(self) -> None:
        mat = self._collect_matrix()
        tsv = "\n".join("\t".join(r) for r in mat)
        QApplication.clipboard().setText(tsv)
        self.info_lbl.setText("已复制为 Excel 制表符格式，可直接在 Excel 中按 Ctrl+V 粘贴！")

    def _copy_as_markdown(self) -> None:
        mat = self._collect_matrix()
        if not mat:
            return
        cols = len(mat[0])
        lines = [
            "| " + " | ".join(mat[0]) + " |",
            "| " + " | ".join(["---"] * cols) + " |",
        ]
        for r in mat[1:]:
            lines.append("| " + " | ".join(r) + " |")
        QApplication.clipboard().setText("\n".join(lines))
        self.info_lbl.setText("已复制为 Markdown 表格语法！")

    def _export_excel(self) -> None:
        default_name = f"LumiPin_Table_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "导出表格为 Excel (CSV/XLSX)",
            default_name,
            "Excel CSV 表格 (*.csv);;Excel 工作簿 (*.xlsx)",
        )
        if not file_path:
            return
        mat = self._collect_matrix()
        # 使用带 UTF-8-SIG BOM 的标准 CSV 编码，Excel 双击可直接完美打开不乱码
        with open(file_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerows(mat)
        self.accept()


class LatexFormulaDialog(ProHudDialog):
    """
    【LaTeX 公式识别 (Shift + F) 与公式贴图】：
    识别图像中的数学公式为 LaTeX 代码，提供实时公式卡片渲染预览，支持一键复制或直接作为公式贴图钉在桌面。
    """

    def __init__(
        self,
        src_qimg: QImage,
        initial_text_or_parent=None,
        parent: Optional[QWidget] = None,
        on_pin_callback: Optional[Callable[[QImage], None]] = None,
        on_pin_image: Optional[Callable[[QImage], None]] = None,
    ):
        if isinstance(initial_text_or_parent, QWidget) and parent is None:
            parent = initial_text_or_parent
            self.initial_text = ""
        else:
            self.initial_text = str(initial_text_or_parent or "")
        super().__init__(parent)
        self.src_qimg = src_qimg.copy()
        self.on_pin_callback = on_pin_image or on_pin_callback
        self.rendered_card: QImage = QImage()

        self.setWindowTitle("LumiPin (流光贴) · LaTeX 数学公式识别与渲染 (Shift+F)")
        pad = self._shadow_pad
        self.resize(S(680) + pad * 2, S(470) + pad * 2)

        root = QVBoxLayout(self)
        root.setContentsMargins(pad + S(18), pad + S(14), pad + S(18), pad + S(16))
        root.setSpacing(S(10))

        root.addLayout(
            self.build_hud_header(
                "latex",
                "#FF9F0A",
                "LaTeX 数学公式识别与实时渲染",
                "支持编辑源码实时预览公式排版，或一键生成高清公式贴图 (Shift+F)",
            )
        )

        self.preview_lbl = RecorderPreviewCanvas("正在渲染数学公式预览...", self)
        self.preview_lbl.setMinimumHeight(S(145))
        root.addWidget(self.preview_lbl)

        code_card = VectorCardFrame(self, radius=10.0)
        code_lay = QVBoxLayout(code_card)
        code_lay.setContentsMargins(S(10), S(8), S(10), S(8))
        self.code_edit = QPlainTextEdit(code_card)
        self.code_edit.setObjectName("borderlessEdit")
        self.code_edit.setPlaceholderText("正在识别数学公式为 LaTeX 源码...")
        self.code_edit.textChanged.connect(self._update_formula_preview)
        code_lay.addWidget(self.code_edit, 1)
        root.addWidget(code_card, 1)

        bot_row = QHBoxLayout()
        bot_row.setSpacing(S(8))

        copy_inline_btn = RecorderVectorButton("复制行内公式 ($...$)", self, icon_name="copy")
        copy_inline_btn.clicked.connect(lambda: self._copy_wrapped("$", "$"))
        bot_row.addWidget(copy_inline_btn)

        copy_block_btn = RecorderVectorButton("复制独立公式 ($$...$$)", self, icon_name="copy")
        copy_block_btn.clicked.connect(lambda: self._copy_wrapped("$$\n", "\n$$"))
        bot_row.addWidget(copy_block_btn)

        pin_btn = RecorderVectorButton("生成 LaTeX 公式贴图", self, icon_name="pin")
        pin_btn.clicked.connect(self._pin_formula_card)
        bot_row.addWidget(pin_btn)

        bot_row.addStretch(1)
        copy_raw_btn = RecorderVectorButton("复制 LaTeX 源码", self, primary=True, icon_name="check")
        copy_raw_btn.clicked.connect(lambda: self._copy_wrapped("", ""))
        bot_row.addWidget(copy_raw_btn)

        root.addLayout(bot_row)

        self._recognition_closed = False
        self._result_buttons = (copy_inline_btn, copy_block_btn, pin_btn, copy_raw_btn)
        for button in self._result_buttons:
            button.setEnabled(False)
        self.task = LatestTask(self, "LumiFormula")
        self.task.succeeded.connect(self._formula_ready)
        self.task.failed.connect(self._formula_failed)
        QTimer.singleShot(30, self._run_recognize)

    def _run_recognize(self) -> None:
        if self._recognition_closed:
            return
        if self.initial_text.strip():
            self._formula_ready(self.initial_text.strip())
            return
        self.code_edit.setReadOnly(True)
        image = self.src_qimg.copy()
        self.task.start(lambda cancel: RecognitionEngine.recognize_latex(image, cancel=cancel))

    def _formula_ready(self, latex_str):
        self.code_edit.setReadOnly(False)
        self.code_edit.setPlainText(latex_str)
        self._update_formula_preview()

    def _formula_failed(self, message):
        self.code_edit.setReadOnly(False)
        self.preview_lbl.setText(message)

    def done(self, result):
        self._recognition_closed = True
        self.task.close()
        super().done(result)

    def _update_formula_preview(self) -> None:
        code = self.code_edit.toPlainText().strip()
        for button in getattr(self, '_result_buttons', ()):
            button.setEnabled(bool(code))
        if not code:
            self.rendered_card = QImage()
            self.preview_lbl.setText("未识别到公式，可在下方粘贴 LaTeX 源码。")
            return
        self.rendered_card = RecognitionEngine.render_latex_card(code)
        pix = QPixmap.fromImage(self.rendered_card).scaled(
            QSize(S(620), S(135)), Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self.preview_lbl.setPixmap(pix)

    def _copy_wrapped(self, prefix: str, suffix: str) -> None:
        code = self.code_edit.toPlainText().strip()
        QApplication.clipboard().setText(f"{prefix}{code}{suffix}")
        self.accept()

    def _pin_formula_card(self) -> None:
        if not self.rendered_card.isNull() and self.on_pin_callback:
            self.on_pin_callback(self.rendered_card)
            self.accept()


class BarcodeDialog(ProHudDialog):
    """【工业条码与二维码识别 (Shift + B)】"""

    def __init__(self, src_qimg: QImage, initial_text_or_parent=None, parent: Optional[QWidget] = None):
        if isinstance(initial_text_or_parent, QWidget) and parent is None:
            parent = initial_text_or_parent
            self.initial_text = ""
        else:
            self.initial_text = str(initial_text_or_parent or "")
        super().__init__(parent)
        self.src_qimg = src_qimg.copy()
        self.setWindowTitle("LumiPin (流光贴) · 工业条码与二维码识别 (Shift+B)")
        pad = self._shadow_pad
        self.resize(S(580) + pad * 2, S(360) + pad * 2)

        root = QVBoxLayout(self)
        root.setContentsMargins(pad + S(18), pad + S(14), pad + S(18), pad + S(16))
        root.setSpacing(S(10))

        root.addLayout(
            self.build_hud_header(
                "barcode",
                "#64D2FF",
                "工业条码与 QR 二维码识别",
                "仅展示成功解码的内容；条码类型取决于本机解码组件",
            )
        )

        res_card = VectorCardFrame(self, radius=10.0)
        res_lay = QVBoxLayout(res_card)
        res_lay.setContentsMargins(S(10), S(8), S(10), S(8))
        self.result_edit = QPlainTextEdit(res_card)
        self.result_edit.setObjectName("borderlessEdit")
        res_lay.addWidget(self.result_edit, 1)
        root.addWidget(res_card, 1)

        bot_row = QHBoxLayout()
        bot_row.setSpacing(S(8))
        bot_row.addStretch(1)
        copy_btn = RecorderVectorButton("复制编码结果", self, primary=True, icon_name="copy")
        copy_btn.clicked.connect(self._copy_and_close)
        bot_row.addWidget(copy_btn)
        close_btn = RecorderVectorButton("关闭", self)
        close_btn.clicked.connect(self.reject)
        bot_row.addWidget(close_btn)
        root.addLayout(bot_row)

        QTimer.singleShot(25, self._run_scan)

    def _run_scan(self) -> None:
        items = RecognitionEngine.recognize_barcodes(self.src_qimg)
        if not items:
            self.result_edit.setPlainText("（未在当前选区检测到二维码或标准工业条码，请确保条码条纹清晰完整）")
            return
        lines = []
        for idx, it in enumerate(items, 1):
            lines.append(f"[{idx}] 类型: {it['type']}\n    内容: {it['data']}")
        self.result_edit.setPlainText("\n\n".join(lines))

    def _copy_and_close(self) -> None:
        if not self._valid_translation or self.task.busy:
            return
        QApplication.clipboard().setText(self.result_edit.toPlainText().strip())
        self.accept()


# ============================================================================
# 4. 保存编码预览与 PDF 分页选项弹窗 (Save Preview & PDF Pagination)
# ============================================================================
class SavePreviewDialog(ProHudDialog):
    """
    【保存编码预览与 PDF 选项 (Ctrl+Shift+S)】：
    - 导出前实时预览不同格式 (PNG / JPEG / WebP / PDF) 与质量参数转换后的画质效果及精确文件大小 (KB)；
    - 选择 PDF 时支持配置【页边距 (无边距/窄/标准/宽)】与【分页选项 (单页连续不分页 / A4 自动分页)】。
    """

    def __init__(self, flat_qimg: QImage, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.flat_qimg = flat_qimg.copy()
        self.encoded_bytes: bytes = b""

        self.setWindowTitle("LumiPin (流光贴) · 保存编码实时预览与 PDF 导出选项 (Ctrl+Shift+S)")
        pad = self._shadow_pad
        self.resize(S(760) + pad * 2, S(520) + pad * 2)

        root = QVBoxLayout(self)
        root.setContentsMargins(pad + S(18), pad + S(14), pad + S(18), pad + S(16))
        root.setSpacing(S(10))

        self.size_info_lbl = QLabel("计算编码体积中...", self)
        self.size_info_lbl.setObjectName("proBadge")
        self.size_info_lbl.setFont(make_font(11, bold=True, mono=True))

        root.addLayout(
            self.build_hud_header(
                "save",
                "#0A84FF",
                "保存编码实时预览与 PDF 分页设置",
                "实时对比不同压缩格式画质与文件体积 (Ctrl+Shift+S)",
                right_widgets=[self.size_info_lbl],
            )
        )

        # 参数控制卡片
        ctrl_card = VectorCardFrame(self, radius=10.0)
        ctrl_row = QHBoxLayout(ctrl_card)
        ctrl_row.setContentsMargins(S(12), S(8), S(12), S(8))
        ctrl_row.setSpacing(S(10))

        ctrl_row.addWidget(QLabel("导出格式:", ctrl_card))
        self.fmt_combo = RecorderVectorComboBox(ctrl_card)
        self.fmt_combo.setMinimumWidth(S(165))
        self.fmt_combo.addItem("PNG 无损图像 (*.png)", "PNG")
        self.fmt_combo.addItem("JPEG 压缩图像 (*.jpg)", "JPG")
        self.fmt_combo.addItem("WebP 高效图像 (*.webp)", "WEBP")
        self.fmt_combo.addItem("PDF 文档 (*.pdf)", "PDF")
        self.fmt_combo.currentIndexChanged.connect(self._on_format_changed)
        ctrl_row.addWidget(self.fmt_combo)

        self.qual_lbl = QLabel("编码画质: 92%", ctrl_card)
        ctrl_row.addWidget(self.qual_lbl)
        self.qual_slider = QSlider(Qt.Horizontal, ctrl_card)
        self.qual_slider.setRange(10, 100)
        self.qual_slider.setValue(92)
        self.qual_slider.setFixedWidth(S(130))
        self.qual_slider.valueChanged.connect(self._on_quality_changed)
        ctrl_row.addWidget(self.qual_slider)

        # PDF 专属选项（页边距 & 分页模式）
        self.pdf_margin_lbl = QLabel("页边距:", ctrl_card)
        ctrl_row.addWidget(self.pdf_margin_lbl)
        self.pdf_margin_combo = RecorderVectorComboBox(ctrl_card)
        self.pdf_margin_combo.addItem("标准边距 (12mm)", 12)
        self.pdf_margin_combo.addItem("窄边距 (5mm)", 5)
        self.pdf_margin_combo.addItem("无边距 (0mm)", 0)
        self.pdf_margin_combo.addItem("宽边距 (22mm)", 22)
        self.pdf_margin_combo.currentIndexChanged.connect(self._refresh_encoding_preview)
        ctrl_row.addWidget(self.pdf_margin_combo)

        self.pdf_page_lbl = QLabel("分页:", ctrl_card)
        ctrl_row.addWidget(self.pdf_page_lbl)
        self.pdf_page_combo = RecorderVectorComboBox(ctrl_card)
        self.pdf_page_combo.addItem("A4 自动纵向分页", "a4_paged")
        self.pdf_page_combo.addItem("单页连续完整长图", "single_page")
        self.pdf_page_combo.currentIndexChanged.connect(self._refresh_encoding_preview)
        ctrl_row.addWidget(self.pdf_page_combo)

        ctrl_row.addStretch(1)
        root.addWidget(ctrl_card)

        # 实时编码画质预览区（纯矢量圆角画布）
        self.preview_lbl = RecorderPreviewCanvas("正在生成编码画质预览...", self)
        root.addWidget(self.preview_lbl, 1)

        # 底部按钮
        bot_row = QHBoxLayout()
        bot_row.setSpacing(S(8))
        bot_row.addStretch(1)
        save_btn = RecorderVectorButton("立即导出保存...", self, primary=True, icon_name="save")
        save_btn.clicked.connect(self._save_now)
        bot_row.addWidget(save_btn)

        cancel_btn = RecorderVectorButton("取消", self)
        cancel_btn.clicked.connect(self.reject)
        bot_row.addWidget(cancel_btn)
        root.addLayout(bot_row)

        self._on_format_changed()

    def _on_format_changed(self) -> None:
        fmt = self.fmt_combo.currentData()
        is_pdf = fmt == "PDF"
        is_lossy = fmt in ("JPG", "WEBP")
        self.qual_lbl.setVisible(is_lossy)
        self.qual_slider.setVisible(is_lossy)
        self.pdf_margin_lbl.setVisible(is_pdf)
        self.pdf_margin_combo.setVisible(is_pdf)
        self.pdf_page_lbl.setVisible(is_pdf)
        self.pdf_page_combo.setVisible(is_pdf)
        self._refresh_encoding_preview()

    def _on_quality_changed(self, val: int) -> None:
        self.qual_lbl.setText(f"编码画质: {val}%")
        self._refresh_encoding_preview()

    def _refresh_encoding_preview(self) -> None:
        if self.flat_qimg.isNull():
            return
        fmt = self.fmt_combo.currentData()
        qual = self.qual_slider.value()

        if fmt == "PDF":
            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            self.flat_qimg.save(buf, "JPG", 90)
            est_kb = (len(buf.data()) + 4096) / 1024.0
            buf.close()

            page_mode = self.pdf_page_combo.currentData()
            preview_img = self.flat_qimg.copy()
            pages_count = 1
            if page_mode == "a4_paged":
                p = QPainter(preview_img)
                page_h = int(preview_img.width() * 1.414)  # A4 比例 1 : 1.414
                if page_h > 40:
                    pen = QPen(QColor("#ef4444"), max(2, preview_img.width() // 220), Qt.DashLine)
                    p.setPen(pen)
                    y = page_h
                    while y < preview_img.height():
                        p.drawLine(0, y, preview_img.width(), y)
                        pages_count += 1
                        y += page_h
                p.end()

            self.size_info_lbl.setText(
                f"PDF ({pages_count} 页) · {self.flat_qimg.width()}×{self.flat_qimg.height()} · 约 {est_kb:.1f} KB"
            )
            pix = QPixmap.fromImage(preview_img).scaled(
                QSize(S(680), S(320)), Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            self.preview_lbl.setPixmap(pix)
            return

        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        self.flat_qimg.save(buf, fmt, qual if fmt in ("JPG", "WEBP") else -1)
        self.encoded_bytes = bytes(buf.data())
        buf.close()

        kb = len(self.encoded_bytes) / 1024.0
        self.size_info_lbl.setText(
            f"{fmt} · {self.flat_qimg.width()}×{self.flat_qimg.height()} · {kb:.1f} KB"
        )

        decoded = QImage.fromData(self.encoded_bytes)
        if not decoded.isNull():
            pix = QPixmap.fromImage(decoded).scaled(
                QSize(S(680), S(320)), Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            self.preview_lbl.setPixmap(pix)

    def _save_now(self) -> None:
        fmt = self.fmt_combo.currentData()
        ext = fmt.lower()
        default_name = f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出文件", default_name, f"{fmt} 文件 (*.{ext})"
        )
        if not file_path:
            return

        if fmt == "PDF":
            self._export_to_pdf(file_path)
        else:
            with open(file_path, "wb") as f:
                f.write(self.encoded_bytes)
        self.accept()

    def _export_to_pdf(self, file_path: str) -> None:
        printer = QPrinter(QPrinter.HighResolution)
        printer.setOutputFormat(QPrinter.PdfFormat)
        printer.setOutputFileName(file_path)

        margin_mm = int(self.pdf_margin_combo.currentData() or 12)
        printer.setPageMargins(margin_mm, margin_mm, margin_mm, margin_mm, QPrinter.Millimeter)

        painter = QPainter(printer)
        page_rect = printer.pageRect()
        img_w = self.flat_qimg.width()
        img_h = self.flat_qimg.height()

        if self.pdf_page_combo.currentData() == "single_page" or img_h <= img_w * 1.5:
            scaled = self.flat_qimg.scaled(
                page_rect.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            painter.drawImage(0, 0, scaled)
        else:
            # A4 自动多页切分导出
            scale = page_rect.width() / float(max(1, img_w))
            slice_h_in_src = int(page_rect.height() / scale)
            y_offset = 0
            first_page = True
            while y_offset < img_h:
                if not first_page:
                    printer.newPage()
                first_page = False
                cur_h = min(slice_h_in_src, img_h - y_offset)
                sub_img = self.flat_qimg.copy(0, y_offset, img_w, cur_h)
                dst_h = int(cur_h * scale)
                painter.drawImage(QRect(0, 0, page_rect.width(), dst_h), sub_img)
                y_offset += cur_h
        painter.end()


# ============================================================================
# 5. 屏幕录制 (记录键鼠操作 + 摄像头画中画) 与 录制后首尾剪辑面板
# ============================================================================
class TrimRangeSlider(QWidget):
    """
    录屏剪辑用的「单轨道首尾帧选择器 + 播放进度游标」：
    - 轨道里按时间均匀铺一排帧缩略图（胶片条），一眼就能看出每一段大概是什么内容；
    - 左右两个手柄分别确认首帧和尾帧，保留区间用蓝色框住，被裁掉的部分压暗显示；
    - 区间内带白色竖线播放游标（Playhead），播放预览时实时移动，也可直接点击或拖动游标预览任意帧；
    - 按住区间中部可以整体平移；点击轨道空白处，最近的手柄会直接移过去；
    - 键盘 ←/→ 微调当前手柄 1 帧，Shift + ←/→ 一次 10 帧，Home/End 跳到两端，Tab 切换首尾手柄。
    """

    rangeChanged = pyqtSignal(int, int)  # (首帧索引, 尾帧索引)，均含端点
    previewRequested = pyqtSignal(int)  # 请求在预览区显示某一帧

    HIT_NONE, HIT_START, HIT_END, HIT_BODY, HIT_PLAYHEAD = 0, 1, 2, 3, 4

    def __init__(self, parent: Optional[QWidget] = None, decoder=None):
        super().__init__(parent)
        self._decoder = decoder if decoder is not None else RecordingDecoder(self)
        self._decoder.ready.connect(self._strip_ready)
        self._strip_generation = 0
        self._frames: List[Image.Image] = []
        self._count = 0
        self._start = 0
        self._end = 0
        self._playhead = 0
        self._active = self.HIT_START  # 键盘微调作用的手柄
        self._drag = self.HIT_NONE
        self._hover = self.HIT_NONE
        self._body_anchor_idx = 0
        self._body_anchor_range = (0, 0)
        self._strip_cache: Optional[QPixmap] = None
        self._strip_key: Optional[Tuple[int, int, int]] = None
        self._handle_w = S(12)
        self.set_compact_height(False)
        self.setMinimumWidth(S(240))
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setEnabled(False)

    def set_compact_height(self, compact: bool) -> None:
        self._track_h = S(30 if compact else 46)
        self.setFixedHeight(self._track_h + S(10))

    # ---------------- 数据接口 ----------------
    def set_frames(self, frames: List[Image.Image], trim_range: Optional[Tuple[int, int]] = None) -> None:
        """载入录制帧，默认保留全部，也可恢复已有剪辑区间。"""
        # 保留惰性帧序列；转成 list 会把整段磁盘缓存重新加载到内存。
        self._decoder.cancel('strip')
        self._strip_generation += 1
        self._frames = frames
        self._count = len(self._frames)
        last = max(0, self._count - 1)
        start, end = trim_range if trim_range is not None else (0, last)
        self._start = max(0, min(start, last))
        self._end = max(self._start, min(end, last))
        self._playhead = self._start
        self._active = self.HIT_START
        self._drag = self.HIT_NONE
        self._strip_cache = None
        self._strip_key = None
        self.setEnabled(self._count > 0)
        self.update()
        if self._count > 0:
            self.rangeChanged.emit(self._start, self._end)

    def trim_range(self) -> Tuple[int, int]:
        return self._start, self._end

    def playhead(self) -> int:
        return self._playhead

    def set_playhead(self, idx: int) -> None:
        """设置当前播放游标所在的帧索引并重绘轨道"""
        if self._count <= 0:
            self._playhead = 0
            return
        clamped = max(self._start, min(idx, self._end))
        if clamped != self._playhead:
            self._playhead = clamped
            self.update()

    # ---------------- 坐标换算 ----------------
    def _track_rect(self) -> QRectF:
        hw = float(self._handle_w)
        top = (self.height() - self._track_h) / 2.0
        return QRectF(hw, top, max(1.0, self.width() - hw * 2), float(self._track_h))

    def _slot_w(self) -> float:
        return self._track_rect().width() / max(1, self._count)

    def _x_start(self, idx: int) -> float:
        """首帧手柄位于该帧格子的左边缘"""
        return self._track_rect().left() + idx * self._slot_w()

    def _x_end(self, idx: int) -> float:
        """尾帧手柄位于该帧格子的右边缘"""
        return self._track_rect().left() + (idx + 1) * self._slot_w()

    def _x_playhead(self, idx: int) -> float:
        """播放游标在保留区间内的横坐标"""
        xs = self._x_start(self._start)
        xe = self._x_end(self._end)
        if self._end <= self._start:
            return (xs + xe) * 0.5
        t = max(0.0, min(1.0, (idx - self._start) / float(self._end - self._start)))
        return xs + t * (xe - xs)

    def _idx_at(self, x: float) -> int:
        tr = self._track_rect()
        idx = int((x - tr.left()) / self._slot_w())
        return max(0, min(self._count - 1, idx))

    def _hit_test(self, x: float) -> int:
        if self._count <= 0:
            return self.HIT_NONE
        hw = self._handle_w
        tol = S(5)
        xs = self._x_start(self._start)
        xe = self._x_end(self._end)
        on_start = xs - hw - tol <= x <= xs + tol
        on_end = xe - tol <= x <= xe + hw + tol
        if on_start and on_end:
            # 区间很短、两个手柄挨在一起时，按离哪个手柄中心更近来判定
            return self.HIT_START if abs(x - (xs - hw / 2)) <= abs(x - (xe + hw / 2)) else self.HIT_END
        if on_start:
            return self.HIT_START
        if on_end:
            return self.HIT_END
        if xs < x < xe:
            xp = self._x_playhead(self._playhead)
            if abs(x - xp) <= S(6):
                return self.HIT_PLAYHEAD
            return self.HIT_BODY
        return self.HIT_NONE

    def _apply_range(self, s: int, e: int, preview_idx: int) -> None:
        s = max(0, min(s, self._count - 1))
        e = max(s, min(e, self._count - 1))
        changed = (s, e) != (self._start, self._end)
        self._start, self._end = s, e
        self._playhead = max(s, min(preview_idx, e))
        self.update()
        if changed:
            self.rangeChanged.emit(s, e)
        self.previewRequested.emit(self._playhead)

    def _update_cursor(self, hit: int) -> None:
        if not self.isEnabled():
            self.unsetCursor()
        elif hit in (self.HIT_START, self.HIT_END, self.HIT_PLAYHEAD):
            self.setCursor(Qt.SizeHorCursor)
        elif hit == self.HIT_BODY:
            self.setCursor(Qt.ClosedHandCursor if self._drag == self.HIT_BODY else Qt.OpenHandCursor)
        else:
            self.setCursor(Qt.PointingHandCursor)

    # ---------------- 鼠标与键盘交互 ----------------
    def mousePressEvent(self, event) -> None:
        if self._count <= 0 or event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        x = float(event.pos().x())
        hit = self._hit_test(x)
        if hit == self.HIT_NONE:
            # 点击轨道空白处：把最近的手柄直接移过去，并继续跟随拖动
            idx = self._idx_at(x)
            if idx < self._start:
                self._drag = self._active = self.HIT_START
                self._apply_range(idx, self._end, idx)
            else:
                self._drag = self._active = self.HIT_END
                self._apply_range(self._start, idx, idx)
        elif hit == self.HIT_PLAYHEAD:
            self._drag = self.HIT_PLAYHEAD
            idx = max(self._start, min(self._idx_at(x), self._end))
            self._playhead = idx
            self.previewRequested.emit(idx)
        elif hit == self.HIT_BODY:
            idx = max(self._start, min(self._idx_at(x), self._end))
            self._playhead = idx
            # 全选状态下区间无法左右平移，直接拖动游标逐帧预览；已裁剪子区间时支持拖动平移区间
            if self._start == 0 and self._end == self._count - 1:
                self._drag = self.HIT_PLAYHEAD
            else:
                self._drag = self.HIT_BODY
                self._body_anchor_idx = idx
                self._body_anchor_range = (self._start, self._end)
            self.previewRequested.emit(idx)
        else:
            self._drag = self._active = hit
            target_idx = self._start if hit == self.HIT_START else self._end
            self._playhead = target_idx
            self.previewRequested.emit(target_idx)
        self._update_cursor(hit if hit != self.HIT_NONE else self._drag)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._count <= 0:
            return super().mouseMoveEvent(event)
        x = float(event.pos().x())
        tr = self._track_rect()
        slot = self._slot_w()
        if self._drag == self.HIT_START:
            idx = int(round((x - tr.left()) / slot))
            idx = max(0, min(idx, self._end))
            self._apply_range(idx, self._end, idx)
        elif self._drag == self.HIT_END:
            idx = int(round((x - tr.left()) / slot)) - 1
            idx = max(self._start, min(idx, self._count - 1))
            self._apply_range(self._start, idx, idx)
        elif self._drag == self.HIT_PLAYHEAD:
            idx = max(self._start, min(self._idx_at(x), self._end))
            if idx != self._playhead:
                self._playhead = idx
                self.update()
                self.previewRequested.emit(idx)
        elif self._drag == self.HIT_BODY:
            s0, e0 = self._body_anchor_range
            length = e0 - s0
            delta = self._idx_at(x) - self._body_anchor_idx
            new_s = max(0, min(s0 + delta, self._count - 1 - length))
            preview = new_s if self._active == self.HIT_START else new_s + length
            self._apply_range(new_s, new_s + length, preview)
        else:
            hit = self._hit_test(x)
            if hit != self._hover:
                self._hover = hit
                self.update()
            self._update_cursor(hit)
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._drag != self.HIT_NONE:
            self._drag = self.HIT_NONE
            self._update_cursor(self._hit_test(float(event.pos().x())))
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover != self.HIT_NONE:
            self._hover = self.HIT_NONE
            self.update()
        super().leaveEvent(event)

    def focusNextPrevChild(self, next_child: bool) -> bool:
        # 有录制帧时，Tab 用来在首帧 / 尾帧手柄之间切换，而不是跳到下一个控件
        if self._count > 0 and self.hasFocus():
            self._active = self.HIT_END if self._active == self.HIT_START else self.HIT_START
            target_idx = self._start if self._active == self.HIT_START else self._end
            self._playhead = target_idx
            self.previewRequested.emit(target_idx)
            self.update()
            return True
        return super().focusNextPrevChild(next_child)

    def keyPressEvent(self, event) -> None:
        if self._count <= 0:
            return super().keyPressEvent(event)
        key = event.key()
        step = 10 if event.modifiers() & Qt.ShiftModifier else 1
        is_start = self._active == self.HIT_START
        cur = self._start if is_start else self._end
        if key == Qt.Key_Left:
            target = cur - step
        elif key == Qt.Key_Right:
            target = cur + step
        elif key == Qt.Key_Home:
            target = 0
        elif key == Qt.Key_End:
            target = self._count - 1
        else:
            return super().keyPressEvent(event)
        if is_start:
            target = max(0, min(target, self._end))
            self._apply_range(target, self._end, target)
        else:
            target = max(self._start, min(target, self._count - 1))
            self._apply_range(self._start, target, target)
        event.accept()

    # ---------------- 绘制 ----------------
    def _strip_ready(self, result):
        kind, key, image, error = result
        if kind != 'strip' or key != self._strip_key:
            return
        if error:
            self.setToolTip('缩略图读取失败：' + error)
            return
        self._strip_cache = QPixmap.fromImage(image)
        self.update()

    def _ensure_strip(self, w: int, h: int) -> QPixmap:
        """绘制只取缓存；解码和拼图在串行工作线程完成。"""
        key = (self._strip_generation, w, h, self._count)
        if self._strip_cache is not None and self._strip_key == key:
            return self._strip_cache
        strip = QPixmap(max(1, w), max(1, h))
        strip.fill(QColor('#0f172a'))
        self._strip_cache, self._strip_key = strip, key
        frames, count, min_width = self._frames, self._count, S(28)
        if not count:
            return strip
        def build(cancel):
            check_cancelled(cancel)
            fw, fh = frames[0].size
            tile_w = max(float(min_width), h * fw / max(1, fh))
            tiles = max(1, min(48, int(math.ceil(w / tile_w))))
            tile_w = w / float(tiles)
            image = QImage(max(1, w), max(1, h), QImage.Format_ARGB32_Premultiplied)
            image.fill(QColor('#0f172a'))
            painter = QPainter(image)
            try:
                for i in range(tiles):
                    check_cancelled(cancel)
                    idx = min(count - 1, int((i + 0.5) * count / tiles))
                    frame = frames[idx]
                    scale = max(tile_w / fw, h / max(1, fh))
                    tw, th = max(1, int(fw * scale + .5)), max(1, int(fh * scale + .5))
                    thumb = frame.resize((tw, th), Image.Resampling.BILINEAR)
                    left = max(0, (tw - int(math.ceil(tile_w))) // 2)
                    top = max(0, (th - h) // 2)
                    thumb = thumb.crop((left, top, left + int(math.ceil(tile_w)), top + h))
                    painter.drawImage(QPointF(i * tile_w, 0), pil_to_qimage(thumb.convert('RGBA')))
                    if i > 0:
                        painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
                        painter.drawLine(QPointF(i * tile_w, 0), QPointF(i * tile_w, h))
            finally:
                painter.end()
            return image
        self._decoder.request('strip', key, build)
        return strip

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        tr = self._track_rect()
        radius = SF(8.0)

        track_path = QPainterPath()
        track_path.addRoundedRect(tr, radius, radius)

        if self._count <= 0:
            # 未录制：纯矢量单次填充自适应圆角轨道 + 内侧 1px 奇偶环边框（彻底消除虚线圆角折线锯齿）
            dark = is_dark_mode()
            p.fillPath(track_path, QColor("#141416" if dark else "#EFEFF4"))
            rim_path = QPainterPath()
            rim_path.setFillRule(Qt.OddEvenFill)
            rim_path.addRoundedRect(tr.adjusted(0.5, 0.5, -0.5, -0.5), max(0.0, radius - 0.5), max(0.0, radius - 0.5))
            rim_path.addRoundedRect(tr.adjusted(1.5, 1.5, -1.5, -1.5), max(0.0, radius - 1.5), max(0.0, radius - 1.5))
            p.fillPath(rim_path, QColor(255, 255, 255, 26) if dark else QColor(0, 0, 0, 22))
            p.setPen(QColor(Theme.DARK_MUTED if dark else Theme.TEXT_MUTED))
            p.setFont(make_font(11))
            p.drawText(tr, Qt.AlignCenter, "录制后可剪辑")
            p.end()
            return

        hw = float(self._handle_w)
        xs = self._x_start(self._start)
        xe = self._x_end(self._end)

        # 1. 帧缩略图胶片条：用 QBrush 纹理直接填充圆角矢量路径（严禁使用 1-bit 非抗锯齿 setClipPath）
        strip_pix = self._ensure_strip(int(tr.width()), int(tr.height()))
        strip_brush = QBrush(strip_pix)
        strip_brush.setTransform(QTransform.fromTranslate(tr.left(), tr.top()))
        p.fillPath(track_path, strip_brush)

        # 被裁掉的左/右区间：用 QPainterPath 布尔交集绘制半透明遮罩，圆角边缘保持解析抗锯齿
        dim = QColor(12, 12, 14, 182)
        if xs > tr.left():
            left_rc = QPainterPath()
            left_rc.addRect(QRectF(tr.left(), tr.top(), xs - tr.left(), tr.height()))
            p.fillPath(track_path.intersected(left_rc), dim)
        if xe < tr.right():
            right_rc = QPainterPath()
            right_rc.addRect(QRectF(xe, tr.top(), tr.right() - xe, tr.height()))
            p.fillPath(track_path.intersected(right_rc), dim)

        # 轨道内侧 1px 奇偶矢量环微光边框
        rim_path = QPainterPath()
        rim_path.setFillRule(Qt.OddEvenFill)
        rim_path.addRoundedRect(tr.adjusted(0.5, 0.5, -0.5, -0.5), max(0.0, radius - 0.5), max(0.0, radius - 0.5))
        rim_path.addRoundedRect(tr.adjusted(1.5, 1.5, -1.5, -1.5), max(0.0, radius - 1.5), max(0.0, radius - 1.5))
        p.fillPath(rim_path, QColor(255, 255, 255, 32))

        # 2. 保留区间选框：左右手柄 + 上下边条连成一个整体纯矢量奇偶路径
        accent = QColor(Theme.HUD_ACCENT)
        bar = float(S(3))
        outer = QRectF(xs - hw, tr.top() - S(3), (xe - xs) + hw * 2, tr.height() + S(6))
        inner = QRectF(xs, tr.top() - S(3) + bar, max(0.0, xe - xs), tr.height() + S(6) - bar * 2)
        frame_path = QPainterPath()
        frame_path.setFillRule(Qt.OddEvenFill)
        frame_path.addRoundedRect(outer, SF(6.0), SF(6.0))
        frame_path.addRoundedRect(inner, SF(2.0), SF(2.0))
        p.fillPath(frame_path, accent)

        # 3. 手柄：当前激活或悬停的手柄加深，中间画纯矢量圆角握把胶囊
        cy = tr.center().y()
        for which, cx in ((self.HIT_START, xs - hw / 2.0), (self.HIT_END, xe + hw / 2.0)):
            highlighted = which == self._drag or which == self._hover or (self.hasFocus() and which == self._active)
            if highlighted:
                hx = xs - hw if which == self.HIT_START else xe
                h_path = QPainterPath()
                h_path.addRoundedRect(QRectF(hx, outer.top(), hw, outer.height()), SF(5.0), SF(5.0))
                p.fillPath(h_path, accent.darker(122))
            grip_h = float(S(9) if highlighted else S(7))
            grip_w = max(1.2, SF(1.6))
            for dx in (-SF(2.2), SF(2.2)):
                g_path = QPainterPath()
                g_path.addRoundedRect(
                    QRectF(cx + dx - grip_w * 0.5, cy - grip_h, grip_w, grip_h * 2.0),
                    grip_w * 0.5,
                    grip_w * 0.5,
                )
                p.fillPath(g_path, QColor(255, 255, 255, 240))

        # 4. 播放进度游标（Playhead）：纯矢量圆角阴影 + 竖线 + 顶部圆形滑块
        xp = max(xs + 1.0, min(xe - 1.0, self._x_playhead(self._playhead)))
        line_top = outer.top() + 1.0
        line_bot = outer.bottom() - 1.0
        shadow_stem = QPainterPath()
        shadow_stem.addRoundedRect(QRectF(xp - SF(1.8), line_top, SF(3.6), line_bot - line_top), SF(1.8), SF(1.8))
        p.fillPath(shadow_stem, QColor(0, 0, 0, 175))
        white_stem = QPainterPath()
        white_stem.addRoundedRect(QRectF(xp - SF(1.0), line_top, SF(2.0), line_bot - line_top), SF(1.0), SF(1.0))
        p.fillPath(white_stem, QColor(255, 255, 255, 252))

        knob_r = SF(4.6) if self._hover == self.HIT_PLAYHEAD or self._drag == self.HIT_PLAYHEAD else SF(3.9)
        knob_c = QPointF(xp, outer.top() + S(2))
        sh_grad = QRadialGradient(QPointF(knob_c.x(), knob_c.y() + SF(0.8)), knob_r + SF(2.0))
        sh_grad.setColorAt(0.0, QColor(0, 0, 0, 120))
        sh_grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        sh_knob = QPainterPath()
        sh_knob.addEllipse(knob_c, knob_r + SF(2.0), knob_r + SF(2.0))
        p.fillPath(sh_knob, sh_grad)

        outer_knob = QPainterPath()
        outer_knob.addEllipse(knob_c, knob_r + 1.0, knob_r + 1.0)
        p.fillPath(outer_knob, accent.darker(130))
        inner_knob = QPainterPath()
        inner_knob.addEllipse(knob_c, knob_r, knob_r)
        p.fillPath(inner_knob, QColor("#ffffff"))
        p.end()


def paint_recording_overlays(pil_frame, mouse_position, keys_list, need_cam, rate):
    """只绘制 QImage，不访问 QWidget；可在采集工作线程运行。"""
    w, h = pil_frame.size
    lx, ly = mouse_position if mouse_position is not None else (-9999, -9999)
    mouse_in = 0 <= lx < w and 0 <= ly < h
    if not mouse_in and not keys_list and not need_cam:
        return pil_frame

    qimg = pil_to_qimage(pil_frame)
    p = QPainter(qimg)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)

    # 1. 纯矢量鼠标位置柔和光环与外圈奇偶矢量环
    if mouse_in:
        r = max(8.0, 15.0 * rate)
        center = QPointF(float(lx), float(ly))

        halo = QRadialGradient(center, r * 1.25)
        halo.setColorAt(0.0, QColor(250, 204, 21, 130))
        halo.setColorAt(0.72, QColor(250, 204, 21, 80))
        halo.setColorAt(1.0, QColor(250, 204, 21, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(center, r * 1.25, r * 1.25)

        ring = QPainterPath()
        ring.setFillRule(Qt.OddEvenFill)
        ring.addEllipse(center, r, r)
        ring.addEllipse(center, max(1.0, r - 1.8), max(1.0, r - 1.8))
        p.fillPath(ring, QColor(234, 88, 12, 225))

        p.setBrush(QColor(239, 68, 68, 245))
        p.drawEllipse(center, 3.2, 3.2)

    # 2. 纯矢量键盘按键 HUD 胶囊
    if keys_list:
        key_txt = " + ".join(keys_list)
        font = make_font(11, bold=True)
        p.setFont(font)
        tw = p.fontMetrics().horizontalAdvance(key_txt)
        pill_w = float(tw + 26)
        pill_h = 28.0
        pill_rc = QRectF(12.0, float(h) - pill_h - 12.0, pill_w, pill_h)
        paint_dark_hud_card(p, pill_rc, pill_h * 0.5, shadow=True, alpha=230)
        p.setPen(QColor("#F5F5F7"))
        p.drawText(pill_rc, Qt.AlignCenter, key_txt)

    # 3. 纯矢量摄像头画中画 (PiP) 圆角悬浮视窗
    if need_cam:
        pip_w = float(min(156, max(92, w // 4)))
        pip_h = round(pip_w * 0.72)
        pip_rc = QRectF(float(w) - pip_w - 12.0, float(h) - pip_h - 12.0, pip_w, pip_h)
        pip_r = 10.0
        paint_dark_hud_card(p, pip_rc, pip_r, shadow=True, alpha=240)

        # 蓝色高光矢量内框
        pip_ring = QPainterPath()
        pip_ring.setFillRule(Qt.OddEvenFill)
        pip_ring.addRoundedRect(pip_rc, pip_r, pip_r)
        in_pip = pip_rc.adjusted(1.5, 1.5, -1.5, -1.5)
        pip_ring.addRoundedRect(in_pip, max(1.0, pip_r - 1.5), max(1.0, pip_r - 1.5))
        p.fillPath(pip_ring, QColor(10, 132, 255, 220))

        # 左上角 LIVE 绿点 + 矢量摄像机与文案
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#30D158"))
        p.drawEllipse(QPointF(pip_rc.left() + 12.0, pip_rc.top() + 12.0), 3.5, 3.5)

        cam_icon_rc = QRectF(pip_rc.center().x() - 9.0, pip_rc.center().y() - 15.0, 18.0, 18.0)
        paint_vector_icon(p, "video", "#64D2FF", cam_icon_rc)

        p.setFont(make_font(9, bold=True))
        p.setPen(QColor("#EBEBF5"))
        p.drawText(
            QRectF(pip_rc.left(), pip_rc.center().y() + 4.0, pip_rc.width(), 18.0),
            Qt.AlignCenter,
            "CAM PiP LIVE",
        )

    p.end()
    return qimage_to_pil(qimg)


def _find_ffmpeg() -> Optional[str]:
    """查找 ffmpeg：打包版先用随包的二进制；其次 PATH，再其次 imageio-ffmpeg 自带的二进制（若已安装）"""
    bundled = app_paths.bundled_ffmpeg()
    if bundled:
        return str(bundled)
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def export_frames_to_video(frames, file_path: str, fps: float, cancel=None, progress=None) -> str:
    """逐帧编码；取消时终止编码器，调用方负责原子发布目标文件。"""
    check_cancelled(cancel)
    if not frames:
        raise ValueError("没有可导出的帧")
    w, h = frames[0].size
    fps = max(1.0, min(60.0, float(fps)))

    def rgb(image):
        image = image.convert("RGB") if image.mode != "RGB" else image
        return image.resize((w, h), Image.Resampling.BILINEAR) if image.size != (w, h) else image

    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{w}x{h}", "-framerate", f"{fps:.4f}", "-i", "-",
               "-vf", f"pad={w + w % 2}:{h + h % 2}:0:0:color=black",
               "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
               "-movflags", "+faststart", file_path]
        try:
            write_video_stream(cmd, (rgb(frame).tobytes() for frame in frames), len(frames), cancel, progress)
            if os.path.exists(file_path) and os.path.getsize(file_path):
                return "H.264"
        except TaskCancelled:
            raise
        except EncoderProcessError as exc:
            if exc.timed_out:
                raise
        except Exception:
            pass
    check_cancelled(cancel)
    import cv2
    writer = cv2.VideoWriter(file_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    if not writer.isOpened():
        raise RuntimeError("没有找到可用的视频编码器")
    try:
        for i, frame in enumerate(frames):
            check_cancelled(cancel)
            writer.write(cv2.cvtColor(np.asarray(rgb(frame)), cv2.COLOR_RGB2BGR))
            if progress:
                progress(i + 1, len(frames))
    finally:
        writer.release()
    return "MPEG-4"


class RecordRegionOverlay(QWidget):
    """
    录屏区域纯矢量悬浮指示框（100% QPainterPath 解析矢量渲染）：
    - 边框画在录制区域外侧，不会盖住要录的内容；鼠标点击与滚轮完全穿透到底下的软件，也不抢焦点；
    - 开启 WDA_EXCLUDEFROMCAPTURE，指示框自身不会出现在录制画面里；
    - 三种状态：待录制（冰蓝取景框 + 磨砂状态胶囊）→ 录制中（珊瑚红取景框 + 渐变 REC 胶囊）→ 已停止（银灰取景框 + 完成胶囊）。
    """

    STATE_READY, STATE_RECORDING, STATE_STOPPED = 0, 1, 2

    def __init__(self, target_global_rect: QRect, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.target_rect = QRect(target_global_rect)
        self.state = self.STATE_READY
        self.elapsed_s = 0.0
        self.frame_count = 0
        # 预留充足的矢量阴影与抗锯齿呼吸边距，避免分层透明窗口边缘裁切圆角
        self.pad = S(16)
        self.badge_h = S(30)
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

        # 提示胶囊优先放在区域上方，上方没空间就放下方，都没有（如全屏录制）则放在区域内左上角
        vdesk = get_virtual_desktop_rect()
        need = self.badge_h + S(12)
        t = self.target_rect
        if t.top() - self.pad - need >= vdesk.top():
            self.badge_pos = "above"
            outer = t.adjusted(-self.pad, -self.pad - need, self.pad, self.pad)
        elif t.bottom() + self.pad + need <= vdesk.bottom():
            self.badge_pos = "below"
            outer = t.adjusted(-self.pad, -self.pad, self.pad, self.pad + need)
        else:
            self.badge_pos = "inside"
            outer = t.adjusted(-self.pad, -self.pad, self.pad, self.pad)
        self.outer_geo = outer.intersected(vdesk)
        self.setGeometry(self.outer_geo)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        hwnd = int(self.winId())
        g = self.outer_geo
        set_window_virtual_geometry(hwnd, g.x(), g.y(), g.width(), g.height(), topmost=True)
        WindowSystem.set_window_ignore_mouse(hwnd, True)
        WindowSystem.set_window_not_record(hwnd, True)

    def set_state(self, state: int) -> None:
        self.state = state
        self.update()

    def update_status(self, elapsed_s: float, frame_count: int) -> None:
        self.elapsed_s = max(0.0, float(elapsed_s))
        self.frame_count = int(frame_count)
        self.update()

    def _badge_text(self) -> str:
        w, h = self.target_rect.width(), self.target_rect.height()
        mm, ss = int(self.elapsed_s // 60), int(self.elapsed_s % 60)
        if self.state == self.STATE_RECORDING:
            return f"REC  {mm:02d}:{ss:02d}  ·  {w} × {h}  ·  {self.frame_count} 帧"
        if self.state == self.STATE_STOPPED:
            return f"已停止  {mm:02d}:{ss:02d}  ·  共 {self.frame_count} 帧  ·  可在面板中剪辑并导出"
        return f"录制区域  {w} × {h}  ·  点击面板中的「开始录制」"

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        local = QRectF(self.target_rect.translated(-self.outer_geo.topLeft()))
        safe_rc = QRectF(self.rect()).adjusted(float(S(4)), float(S(4)), -float(S(4)), -float(S(4)))
        inner_box = local.adjusted(-2.0, -2.0, 2.0, 2.0).intersected(safe_rc.adjusted(2.5, 2.5, -2.5, -2.5))
        outer_box = inner_box.adjusted(-2.5, -2.5, 2.5, 2.5)

        if self.state == self.STATE_RECORDING:
            accent_c = QColor("#FF453A")
        elif self.state == self.STATE_READY:
            accent_c = QColor(Theme.HUD_ACCENT)
        else:
            accent_c = QColor("#98989D")

        # 1. 纯矢量奇偶环取景框（外层深色柔和衬底环 + 内层高饱和状态环，彻底避免双层画笔描边叠加锯齿）
        halo_ring = QPainterPath()
        halo_ring.setFillRule(Qt.OddEvenFill)
        halo_ring.addRoundedRect(outer_box.adjusted(-1.5, -1.5, 1.5, 1.5), SF(6.0), SF(6.0))
        halo_ring.addRoundedRect(inner_box.adjusted(0.5, 0.5, -0.5, -0.5), SF(2.0), SF(2.0))
        p.fillPath(halo_ring, QColor(15, 15, 18, 185))

        main_ring = QPainterPath()
        main_ring.setFillRule(Qt.OddEvenFill)
        main_ring.addRoundedRect(outer_box, SF(4.5), SF(4.5))
        main_ring.addRoundedRect(inner_box, SF(2.0), SF(2.0))
        p.fillPath(main_ring, accent_c)

        # 四角纯矢量圆角 L 型取景护角（一体式平滑圆弧转角，无 SquareCap 拼缝台阶）
        arm = float(min(S(18), outer_box.width() * 0.28, outer_box.height() * 0.28))
        if arm >= 6.0:
            c_rad = SF(4.5)
            corner_path = QPainterPath()
            # 左上
            corner_path.moveTo(outer_box.left(), outer_box.top() + arm)
            corner_path.lineTo(outer_box.left(), outer_box.top() + c_rad)
            corner_path.quadTo(outer_box.left(), outer_box.top(), outer_box.left() + c_rad, outer_box.top())
            corner_path.lineTo(outer_box.left() + arm, outer_box.top())
            # 右上
            corner_path.moveTo(outer_box.right() - arm, outer_box.top())
            corner_path.lineTo(outer_box.right() - c_rad, outer_box.top())
            corner_path.quadTo(outer_box.right(), outer_box.top(), outer_box.right(), outer_box.top() + c_rad)
            corner_path.lineTo(outer_box.right(), outer_box.top() + arm)
            # 左下
            corner_path.moveTo(outer_box.left(), outer_box.bottom() - arm)
            corner_path.lineTo(outer_box.left(), outer_box.bottom() - c_rad)
            corner_path.quadTo(outer_box.left(), outer_box.bottom(), outer_box.left() + c_rad, outer_box.bottom())
            corner_path.lineTo(outer_box.left() + arm, outer_box.bottom())
            # 右下
            corner_path.moveTo(outer_box.right() - arm, outer_box.bottom())
            corner_path.lineTo(outer_box.right() - c_rad, outer_box.bottom())
            corner_path.quadTo(outer_box.right(), outer_box.bottom(), outer_box.right(), outer_box.bottom() - c_rad)
            corner_path.lineTo(outer_box.right(), outer_box.bottom() - arm)

            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 245) if self.state == self.STATE_RECORDING else accent_c.lighter(120), SF(3.0), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(corner_path)

        # 2. 状态胶囊（100% 纯矢量 9-Patch 连续径向渐变阴影 + 单次矢量胶囊填充 + 奇偶环内高光）
        text = self._badge_text()
        font = make_font(11, bold=self.state == self.STATE_RECORDING)
        p.setFont(font)
        th = float(self.badge_h)
        tw = min(float(self.width() - S(16)), float(p.fontMetrics().horizontalAdvance(text) + S(42)))
        if self.badge_pos == "above":
            by = max(float(S(6)), outer_box.top() - th - float(S(6)))
        elif self.badge_pos == "below":
            by = min(float(self.height() - th - S(6)), outer_box.bottom() + float(S(6)))
        else:
            by = local.top() + float(S(10))
        bx = max(
            float(S(8)),
            min(
                outer_box.left() + (float(S(10)) if self.badge_pos == "inside" else 0.0),
                float(self.width()) - tw - float(S(8)),
            ),
        )
        badge = QRectF(bx, by, tw, th)
        r = th * 0.5

        if self.state == self.STATE_RECORDING:
            _paint_vector_rounded_shadow(
                p, badge, r, spread=float(S(8)), peak_alpha=84, y_offset=float(SF(1.4))
            )
            pill_path = QPainterPath()
            pill_path.addRoundedRect(badge, r, r)
            bg_grad = QLinearGradient(badge.topLeft(), badge.bottomLeft())
            bg_grad.setColorAt(0.0, QColor(255, 86, 74, 248))
            bg_grad.setColorAt(1.0, QColor(224, 48, 38, 248))
            p.fillPath(pill_path, bg_grad)

            rim_path = QPainterPath()
            rim_path.setFillRule(Qt.OddEvenFill)
            rim_path.addRoundedRect(badge.adjusted(0.65, 0.65, -0.65, -0.65), max(0.0, r - 0.65), max(0.0, r - 0.65))
            rim_path.addRoundedRect(badge.adjusted(1.65, 1.65, -1.65, -1.65), max(0.0, r - 1.65), max(0.0, r - 1.65))
            p.fillPath(rim_path, QColor(255, 255, 255, 72))

            text_color = QColor("#ffffff")
            pulse_on = int(self.elapsed_s * 2) % 2 == 0
            dot_color = QColor("#ffffff") if pulse_on else QColor(255, 255, 255, 95)
            dot_center = QPointF(badge.left() + S(15), badge.center().y())
            if pulse_on:
                glow = QRadialGradient(dot_center, SF(7.0))
                glow.setColorAt(0.0, QColor(255, 255, 255, 110))
                glow.setColorAt(1.0, QColor(255, 255, 255, 0))
                glow_path = QPainterPath()
                glow_path.addEllipse(dot_center, SF(7.0), SF(7.0))
                p.fillPath(glow_path, glow)
            dot_path = QPainterPath()
            dot_path.addEllipse(dot_center, SF(4.0), SF(4.0))
            p.fillPath(dot_path, dot_color)
        else:
            paint_hud_card(p, badge, r, shadow=True, alpha=246)
            text_color = QColor(Theme.DARK_TEXT if is_dark_mode() else Theme.TEXT_MAIN)
            ic_rc = QRectF(badge.left() + S(8), badge.center().y() - S(7), S(14), S(14))
            if self.state == self.STATE_READY:
                paint_vector_icon(p, "record_dot", Theme.HUD_ACCENT, ic_rc)
            else:
                paint_vector_icon(p, "check", "#30D158", ic_rc)

        p.setFont(font)
        p.setPen(text_color)
        p.drawText(badge.adjusted(S(28), 0, -S(12), 0), Qt.AlignVCenter | Qt.AlignLeft, text)
        p.end()


def _dark_recorder_qss() -> str:
    """录屏悬浮工作台深浅双主题自适应样式（圆角卡片、按钮与下拉框已全部由纯矢量 QPainter 接管）"""
    dark = is_dark_mode()
    lbl_col = "#EBEBF5" if dark else "#1D1D1F"
    title_col = "#F5F5F7" if dark else "#1D1D1F"
    return (
        f"""
        QDialog {{
            background: transparent;
            font-family: "{Theme.FONT_UI}";
        }}
        QLabel {{
            background: transparent;
            border: none;
            color: {lbl_col};
        }}
        QLabel#dlgTitle {{
            color: {title_col};
            font-size: {FS(14)}px;
            font-weight: bold;
        }}
        """
        + get_adaptive_tooltip_qss(dark)
        + get_adaptive_menu_qss(dark)
    )


@dataclass(frozen=True)
class _PreviousRecording:
    frames: Union[DiskFrameStore, EncodedFrameStore]
    release: weakref.finalize
    timestamps: List[float]
    started_at: float
    interval_ms: Optional[int]
    trim_range: Tuple[int, int]
    playhead: int
    exported_clips: Dict[str, Tuple[int, int]]


class ScreenRecorderDialog(QDialog):
    """
    【屏幕录制时记录鼠标/键盘操作 + 摄像头画中画 + 屏幕录制后剪辑】：
    1. 支持开启【记录鼠标点击波纹】、【记录键盘操作提示】、【调整鼠标动画速率】、【摄像头画中画录制】；
    2. 停止录制后直接进入【首尾端点剪辑模式】，支持在窗口内直接播放预览剪辑区间，并在同一条帧缩略图轨道上拖动首帧 / 尾帧手柄或播放游标，导出 MP4 视频或 GIF 动图；
    3. 打开面板后在屏幕上用边框标出录制区域（准备 / 录制中 / 已停止 三种状态），边框与面板本身不会被录进画面；
    4. 全工作台壳体、预览画布、按钮、下拉框、剪辑轨道与录屏内嵌叠加层均为 100% 纯矢量渲染，支持黑白两套主题自适应。
    """

    exportProgress = pyqtSignal(int, int)
    exportStopped = pyqtSignal(object, str)
    recordPreview = pyqtSignal(object)
    recordFinished = pyqtSignal(object)

    CLIP_HINT_TEXT = "拖动两端手柄确认首帧 / 尾帧 · 点击「播放」或按空格键预览"

    def __init__(
        self,
        target_global_rect: QRect,
        parent: Optional[QWidget] = None,
        on_pin_callback: Optional[Callable[[QImage], None]] = None,
    ):
        super().__init__(parent)
        self.target_rect = QRect(target_global_rect)
        self.on_pin_callback = on_pin_callback
        self._export_running = False
        self._last_export_path = ""
        self._exported_clips: Dict[str, Tuple[int, int]] = {}
        self._export_task = LatestTask(self, "LumiExport")
        self.exportProgress.connect(self._export_progress)
        self.exportStopped.connect(self._export_stopped, Qt.QueuedConnection)
        self._raw_recording = os.environ.get('LUMIPIN_RAW_RECORDING') == '1'
        self.recorded_frames = DiskFrameStore() if self._raw_recording else EncodedFrameStore()
        self._record_session = None
        self._record_source = None  # 本次录制的桌面采集源，结束时读取 DDA/GDI 统计
        self._record_stopping = False
        self._record_closing = False
        self.recordPreview.connect(self._record_preview_ready)
        self.recordFinished.connect(self._record_finished)
        self._preview_decoder = RecordingDecoder(self)
        self._preview_decoder.ready.connect(self._preview_ready)
        self._preview_key = None
        self._preview_generation = 0
        self._frame_finalizer = weakref.finalize(self, self._preview_decoder.retire, self.recorded_frames)
        self._previous_recording: Optional[_PreviousRecording] = None
        self.is_recording = False
        self.is_playing = False
        self._playback_started_at = 0.0
        self._playback_origin = 0.0
        self.trim_start_idx = 0
        self.trim_end_idx = 0
        self.playhead_idx = 0
        self.target_fps = 30  # 默认 30 FPS 流畅录制
        self.frame_interval_ms = int(round(1000.0 / self.target_fps))
        self._recorded_interval_ms: Optional[int] = None
        self.frame_times: List[float] = []  # 每帧实际采样时间，用于预览回放与导出时还原真实播放速度
        self._rec_started_at = 0.0
        self._last_preview_t = 0.0
        self._last_hud_t = 0.0
        self._preview_cache: Dict[int, QPixmap] = {}
        self._preview_cache_area = QSize()
        self._shadow_pad = S(12)
        self._drag_offset: Optional[QPoint] = None
        dark = is_dark_mode()

        self.setWindowTitle("LumiPin (流光贴) · 屏幕录制与剪辑工作台")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._preferred_size = QSize(S(780) + self._shadow_pad * 2, S(570) + self._shadow_pad * 2)
        self.setStyleSheet(_dark_recorder_qss())

        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SetNoConstraint)

        # 顶部纯矢量标题栏（支持按住拖拽移动悬浮工作台）+ 录制帧率档位选择 + 右上角矢量关闭按钮
        top_row = QHBoxLayout()
        top_row.setSpacing(S(8))

        rec_dot_lbl = QLabel(self)
        rec_dot_lbl.setFixedSize(S(14), S(14))
        self._header_dot = rec_dot_lbl
        top_row.addWidget(rec_dot_lbl)

        title_lbl = QLabel(
            f"屏幕录制 · {self.target_rect.width()} × {self.target_rect.height()}", self
        )
        title_lbl.setObjectName("dlgTitle")
        title_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        title_lbl.setWordWrap(True)
        top_row.addWidget(title_lbl, 1)
        top_row.addWidget(QLabel("帧率", self))
        self.fps_combo = RecorderVectorComboBox(self)
        for fps in (30, 24, 15, 10):
            self.fps_combo.addItem(f"{fps} FPS", fps)
        self.fps_combo.setCurrentIndex(0)
        self.fps_combo.setAccessibleName("录制帧率")
        self.fps_combo.setToolTip("选择每秒抓取的画面帧数：默认 30 FPS 适合导出流畅视频，10 / 15 FPS 适合生成小体积 GIF")
        self.fps_combo.currentIndexChanged.connect(self._on_fps_changed)
        top_row.addWidget(self.fps_combo)

        self.top_close_btn = RecorderVectorButton("", self, icon_name="close", radius=7.0)
        self.top_close_btn.setFixedSize(S(28), S(28))
        self.top_close_btn.setAccessibleName("关闭录屏工作台")
        self.top_close_btn.setToolTip("关闭录屏工作台 (Esc)")
        self.top_close_btn.clicked.connect(self.reject)
        top_row.addWidget(self.top_close_btn)
        root.addLayout(top_row)

        self.workspace_scroll = QScrollArea(self)
        self.workspace_scroll.setFrameShape(QFrame.NoFrame)
        self.workspace_scroll.setWidgetResizable(True)
        self.workspace_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.workspace_scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        workspace = QWidget(self.workspace_scroll)
        body = QVBoxLayout(workspace)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(S(10))
        self.workspace_scroll.setWidget(workspace)
        root.addWidget(self.workspace_scroll, 1)

        # 空间不足时允许选项换行，预览和剪辑在中间滚动。
        self._options_layout = QBoxLayout(QBoxLayout.LeftToRight)
        self._options_layout.setSpacing(S(8))
        self._input_options = QBoxLayout(QBoxLayout.LeftToRight)
        self._input_options.setSpacing(S(12))
        self.chk_mouse = MacToggleSwitch("记录鼠标点击", workspace, compact=True)
        self.chk_mouse.setChecked(True)
        self.chk_mouse.setToolTip("显示鼠标位置和点击高亮")
        self._input_options.addWidget(self.chk_mouse, 0, Qt.AlignLeft)

        self.chk_key = MacToggleSwitch("显示键盘操作", workspace, compact=True)
        self.chk_key.setChecked(True)
        self._input_options.addWidget(self.chk_key, 0, Qt.AlignLeft)
        self._options_layout.addLayout(self._input_options)

        self._effect_options = QBoxLayout(QBoxLayout.LeftToRight)
        self._effect_options.setSpacing(S(12))
        speed_row = QHBoxLayout()
        speed_row.setSpacing(S(12))
        speed_row.addWidget(QLabel("鼠标速率", workspace))
        self.mouse_speed_combo = RecorderVectorComboBox(workspace)
        self.mouse_speed_combo.setAccessibleName("鼠标动画速率")
        self.mouse_speed_combo.addItem("标准 (1.0x)", 1.0)
        self.mouse_speed_combo.addItem("柔和慢放 (0.7x)", 0.7)
        self.mouse_speed_combo.addItem("灵动快放 (1.5x)", 1.5)
        speed_row.addWidget(self.mouse_speed_combo)
        self._effect_options.addLayout(speed_row)

        self.chk_camera = MacToggleSwitch("摄像头画中画", workspace, compact=True)
        self.chk_camera.setChecked(False)
        self._effect_options.addWidget(self.chk_camera, 0, Qt.AlignLeft)
        self._options_layout.addLayout(self._effect_options, 1)
        body.addLayout(self._options_layout)

        # 画面实时预览与回放区（纯矢量圆角画布，停止录制后点击画面也可直接播放 / 暂停）
        self.preview_lbl = RecorderPreviewCanvas("点击下方「开始录制」捕获目标选区动态画面", workspace)
        self.preview_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.preview_lbl.installEventFilter(self)
        body.addWidget(self.preview_lbl, 1)

        # 录制后剪辑与播放预览区：左侧纯矢量播放按钮 + 右侧带缩略图与进度游标的首尾帧轨道
        self.clip_box = VectorCardFrame(workspace, bg_hex="#242426", border_hex="#38383A", radius=10.0)
        self.clip_box.setObjectName("clipBox")
        clip_layout = QVBoxLayout(self.clip_box)
        clip_layout.setContentsMargins(S(14), S(10), S(14), S(10))
        clip_layout.setSpacing(S(6))

        head_row = QHBoxLayout()
        head_row.setSpacing(S(10))
        self.clip_info_lbl = QLabel("录制后剪辑与预览", self.clip_box)
        self.clip_info_lbl.setStyleSheet(
            f"font-weight: bold; color: {'#F5F5F7' if dark else '#1D1D1F'}; border: none;"
        )
        self.clip_info_lbl.setTextFormat(Qt.PlainText)
        self.clip_info_lbl.setWordWrap(True)
        head_row.addWidget(self.clip_info_lbl, 1)
        self.clip_hint_lbl = QLabel(self.CLIP_HINT_TEXT, self.clip_box)
        self.clip_hint_lbl.setTextFormat(Qt.PlainText)
        self.clip_hint_lbl.setWordWrap(True)
        self.clip_hint_lbl.setStyleSheet(
            f"color: {Theme.DARK_MUTED if dark else Theme.TEXT_SECONDARY}; font-size: {FS(11)}px; border: none;"
        )
        self.chk_loop = MacToggleSwitch("循环预览", self.clip_box, compact=True)
        self.chk_loop.setChecked(True)
        self.chk_loop.setToolTip("开启后在首帧与尾帧之间循环播放预览")
        head_row.addWidget(self.chk_loop)
        clip_layout.addLayout(head_row)
        clip_layout.addWidget(self.clip_hint_lbl)

        track_row = QHBoxLayout()
        track_row.setSpacing(S(8))
        self.play_btn = RecorderVectorButton("▶ 播放", self.clip_box)
        self.play_btn.setEnabled(False)
        self.play_btn.setFixedSize(S(82), S(46))
        self.play_btn.setToolTip("在窗口中预览播放剪辑区间（快捷键：空格键 / 直接点击上方画面）")
        self.play_btn.clicked.connect(self._toggle_playback)
        track_row.addWidget(self.play_btn)

        self.trim_slider = TrimRangeSlider(self.clip_box, decoder=self._preview_decoder)
        self.trim_slider.setMinimumWidth(S(120))
        self.trim_slider.rangeChanged.connect(self._on_trim_changed)
        self.trim_slider.previewRequested.connect(self._on_trim_preview)
        track_row.addWidget(self.trim_slider, 1)
        clip_layout.addLayout(track_row)

        stat_row = QHBoxLayout()
        stat_row.setSpacing(S(8))
        self.start_info_lbl = QLabel("首帧：—", self.clip_box)
        self.kept_info_lbl = QLabel("尚未录制", self.clip_box)
        self.kept_info_lbl.setAlignment(Qt.AlignCenter)
        self.kept_info_lbl.setStyleSheet(
            f"color: {Theme.HUD_ACCENT if dark else Theme.ACCENT}; font-weight: bold; border: none;"
        )
        self.end_info_lbl = QLabel("尾帧：—", self.clip_box)
        self.end_info_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        stat_row.addWidget(self.start_info_lbl, 1)
        stat_row.addWidget(self.kept_info_lbl, 2)
        stat_row.addWidget(self.end_info_lbl, 1)
        clip_layout.addLayout(stat_row)
        body.addWidget(self.clip_box)

        # 底部纯矢量控制按钮
        self._actions_layout = QGridLayout()
        self._actions_layout.setSpacing(S(8))
        self._actions_layout.setColumnStretch(5, 1)
        self._compact_actions = None
        self.rec_btn = RecorderVectorButton("● 开始录制", self, primary=True)
        self.rec_btn.setObjectName("primaryBtn")
        self.rec_btn.clicked.connect(self._toggle_recording)
        self.export_video_btn = RecorderVectorButton("导出 MP4", self, icon_name="video")
        self.export_video_btn.setEnabled(False)
        self.export_video_btn.setToolTip("把首帧到尾帧之间的片段导出为 MP4 视频（H.264）")
        self.export_video_btn.clicked.connect(self._export_trimmed_video)
        self.export_gif_btn = RecorderVectorButton("导出 GIF", self, icon_name="gif")
        self.export_gif_btn.setEnabled(False)
        self.export_gif_btn.setToolTip("把首帧到尾帧之间的片段导出为循环播放的 GIF 动图")
        self.export_gif_btn.clicked.connect(self._export_trimmed_gif)
        self.cancel_export_btn = RecorderVectorButton("取消导出", self)
        self.cancel_export_btn.clicked.connect(self._cancel_export)
        self.cancel_export_btn.hide()
        self.reveal_export_btn = RecorderVectorButton("定位文件", self, icon_name="redo")
        self.reveal_export_btn.clicked.connect(self._reveal_export)
        self.reveal_export_btn.hide()
        self.bottom_close_btn = RecorderVectorButton("关闭", self)
        self.bottom_close_btn.clicked.connect(self.reject)
        root.addLayout(self._actions_layout)

        self._record_options = [None]
        for option in (self.chk_mouse, self.chk_key, self.chk_camera):
            option.toggled.connect(self._sync_record_options)
        self.mouse_speed_combo.currentIndexChanged.connect(self._sync_record_options)
        self._sync_record_options()
        self.rec_timer = QTimer(self)
        # 使用高精度多媒体定时器（1ms 级精度），避免默认 CoarseTimer（15.6ms 粒度）造成采样抖动与漏帧
        self.rec_timer.setTimerType(Qt.PreciseTimer)
        self.rec_timer.timeout.connect(self._capture_tick)

        self.play_timer = QTimer(self)
        self.play_timer.setTimerType(Qt.PreciseTimer)
        self.play_timer.setSingleShot(True)
        self.play_timer.timeout.connect(self._playback_tick)

        # 录制区域指示框：画在选区外侧、鼠标穿透、不会被录进画面
        self.region_overlay = RecordRegionOverlay(self.target_rect)
        center = self.target_rect.center()
        set_dialog_anchor(self, self.target_rect)
        self._fit_work_area(get_monitor_rect_at(center.x(), center.y(), work_area=True))

    def paintEvent(self, event) -> None:
        """绘制纯矢量深浅双主题自适应悬浮工作台圆角壳体、连续径向阴影与标题栏状态指示标"""
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pad = float(self._shadow_pad)
        card_rc = QRectF(pad, pad, self.width() - pad * 2.0, self.height() - pad * 2.0)
        paint_hud_card(p, card_rc, SF(14.0), shadow=True)

        # 在标题栏左侧绘制纯矢量状态圆章
        if hasattr(self, "_header_dot") and self._header_dot is not None:
            dot_geo = QRectF(self._header_dot.geometry())
            cx, cy = dot_geo.center().x(), dot_geo.center().y()
            accent = QColor("#FF453A") if self.is_recording else QColor("#0A84FF")
            halo = QRadialGradient(QPointF(cx, cy), SF(7.0))
            c_mid = QColor(accent)
            c_mid.setAlpha(95)
            c_zero = QColor(accent)
            c_zero.setAlpha(0)
            halo.setColorAt(0.0, c_mid)
            halo.setColorAt(1.0, c_zero)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(QPointF(cx, cy), SF(7.0), SF(7.0))
            p.setBrush(accent)
            p.drawEllipse(QPointF(cx, cy), SF(4.0), SF(4.0))
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            child = self.childAt(event.pos())
            if child is None or isinstance(child, QLabel) and child is not self.preview_lbl:
                self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPos() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            pos = event.globalPos()
            self._fit_work_area(get_monitor_rect_at(pos.x(), pos.y(), work_area=True))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _on_fps_changed(self) -> None:
        fps = int(self.fps_combo.currentData() or 30)
        self.target_fps = max(5, min(60, fps))
        self.frame_interval_ms = max(15, int(round(1000.0 / self.target_fps)))

    def _fit_work_area(self, available: QRect) -> None:
        # 保留正常字号。空间窄时把控制区换行，空间矮时优先缩小预览。
        compact = available.width() < self._preferred_size.width() + 16
        short = available.height() < S(300)
        layout = self.layout()
        pad = self._shadow_pad
        side = pad + S(12 if short else 18)
        layout.setContentsMargins(side, pad + S(8 if short else 14), side, pad + S(8 if short else 16))
        layout.setSpacing(S(6 if short else 10))
        self._options_layout.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self._input_options.setDirection(QBoxLayout.TopToBottom if available.width() < S(380) else QBoxLayout.LeftToRight)
        self._effect_options.setDirection(QBoxLayout.TopToBottom if available.width() < S(510) else QBoxLayout.LeftToRight)
        self._arrange_actions(available.width() < S(650) + 16)
        self.bottom_close_btn.setVisible(not compact)
        self.preview_lbl.setMinimumHeight(S(96 if available.height() < self._preferred_size.height() + 16 else 220))
        self.trim_slider.set_compact_height(short)
        self.play_btn.setFixedHeight(S(40 if short else 46))
        fit_dialog_to_screen(self, self._preferred_size, available)

    def _arrange_actions(self, compact: bool) -> None:
        if self._compact_actions == compact:
            return
        self._compact_actions = compact
        buttons = (self.rec_btn, self.export_video_btn, self.export_gif_btn,
                   self.cancel_export_btn, self.reveal_export_btn, self.bottom_close_btn)
        # 取消和定位对应不同状态，共用一个位置。
        cells = ((0, 0), (1, 0), (1, 1), (0, 1), (0, 1), (0, 4)) if compact else (
            (0, 0), (0, 1), (0, 2), (0, 3), (0, 3), (0, 4)
        )
        for button, (row, column) in zip(buttons, cells):
            self._actions_layout.removeWidget(button)
            self._actions_layout.addWidget(button, row, column, Qt.AlignLeft)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # 面板自身对屏幕采集隐身：即使和录制区域有重叠，也不会出现在录制画面里
        WindowSystem.set_window_not_record(int(self.winId()), True)
        self.region_overlay.show()
        animate_window_entrance(self, dy=8, duration=175, spring=False)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.preview_lbl:
            if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                if not self.is_recording and len(self.recorded_frames) > 0:
                    self._toggle_playback()
                    return True
            elif event.type() == QEvent.Resize:
                self._preview_cache.clear()
                if not self.is_recording and 0 <= self.playhead_idx < len(self.recorded_frames):
                    self._show_frame_at(self.playhead_idx, fast=False)
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Space and not self.is_recording and len(self.recorded_frames) > 0:
            self._toggle_playback()
            event.accept()
            return
        super().keyPressEvent(event)

    def _set_export_enabled(self, enabled: bool) -> None:
        self.export_video_btn.setEnabled(enabled)
        self.export_gif_btn.setEnabled(enabled)
        self.play_btn.setEnabled(enabled)
        self.preview_lbl.set_playback_state(enabled, self.is_playing)
        if enabled:
            self.preview_lbl.setCursor(Qt.PointingHandCursor)
            self.preview_lbl.setToolTip("点击画面播放 / 暂停预览（快捷键：空格键）")
        else:
            self.preview_lbl.unsetCursor()
            self.preview_lbl.setToolTip("")

    # ---------------- 窗口内预览播放控制 ----------------
    def _toggle_playback(self) -> None:
        if self.is_playing:
            self._stop_playback()
        else:
            self._start_playback()

    def _start_playback(self) -> None:
        if self._export_running:
            return
        if self.is_recording or not self.recorded_frames:
            return
        if self.playhead_idx < self.trim_start_idx or self.playhead_idx >= self.trim_end_idx:
            self.playhead_idx = self.trim_start_idx
        self.is_playing = True
        self._playback_started_at = time.perf_counter()
        self._playback_origin = self._frame_sec(self.playhead_idx)
        self.play_btn.setText("⏸ 暂停")
        self.preview_lbl.set_playback_state(True, True)
        self._render_playhead_frame()
        self._playback_tick()

    def _stop_playback(self) -> None:
        if not self.is_playing and not self.play_timer.isActive():
            return
        self.play_timer.stop()
        self.is_playing = False
        self.play_btn.setText("▶ 播放")
        self.preview_lbl.set_playback_state(len(self.recorded_frames) > 0 and not self.is_recording, False)
        if 0 <= self.playhead_idx < len(self.recorded_frames):
            self._show_frame_at(self.playhead_idx, fast=False)

    def _clip_frame_duration_ms(self, idx: int) -> float:
        """剪辑区间内按实际时间停留，尾帧使用同一段录屏的平均帧间隔。"""
        n = len(self.frame_times)
        if n == len(self.recorded_frames) and 0 <= idx < min(self.trim_end_idx, n - 1):
            return (self.frame_times[idx + 1] - self.frame_times[idx]) * 1000.0
        return self._effective_interval_ms()

    def _frame_duration_ms(self, idx: int) -> int:
        return max(15, min(2**31 - 1, round(self._clip_frame_duration_ms(idx))))

    def _render_playhead_frame(self) -> None:
        if not (0 <= self.playhead_idx < len(self.recorded_frames)):
            return
        self.trim_slider.set_playhead(self.playhead_idx)
        self._show_frame_at(self.playhead_idx, fast=False)
        self._update_trim_stat_labels()

    def _playback_tick(self) -> None:
        if not self.is_playing or self.is_recording or not self.recorded_frames:
            self._stop_playback()
            return
        now = time.perf_counter()
        first, last = self.trim_start_idx, self.trim_end_idx
        clip_start = self._frame_sec(first)
        clip_end = self._frame_sec(last) + self._frame_duration_ms(last) / 1000.0
        position = self._playback_origin + now - self._playback_started_at
        if position >= clip_end:
            if not self.chk_loop.isChecked() or first == last:
                if self.playhead_idx != last:
                    self.playhead_idx = last
                    self._render_playhead_frame()
                self._stop_playback()
                return
            position = clip_start + (position - clip_start) % (clip_end - clip_start)
            self._playback_origin = position
            self._playback_started_at = now

        # 根据时间位置选帧。一次事件循环迟到时直接追上，后续帧不累加这次延迟。
        if len(self.frame_times) == len(self.recorded_frames):
            current = bisect_right(self.frame_times, self.frame_times[0] + position, first, last + 1) - 1
        else:
            current = int(position * 1000.0 / self._effective_interval_ms())
        current = max(first, min(last, current))
        if current != self.playhead_idx:
            self.playhead_idx = current
            self._render_playhead_frame()
        next_position = self._frame_sec(current + 1) if current < last else clip_end
        remaining_ms = math.ceil((next_position - position - (time.perf_counter() - now)) * 1000.0)
        wait_ms = max(1, min(2**31 - 1, remaining_ms))
        self.play_timer.start(wait_ms)

    def _toggle_recording(self) -> None:
        if self._export_running or self._record_stopping:
            return
        self._stop_playback()
        if not self.is_recording:
            self._on_fps_changed()
            try:
                next_frames = DiskFrameStore() if self._raw_recording else EncodedFrameStore()
            except OSError as exc:
                self.clip_info_lbl.setText("无法开始录制")
                self.clip_info_lbl.setToolTip(str(exc))
                return
            self._preview_decoder.cancel()
            self._preview_generation += 1
            self._preview_key = None
            if self.recorded_frames:
                # 先保留上一段的缓存。新录制有可用帧时再释放，无需复制任何画面。
                self._previous_recording = _PreviousRecording(
                    self.recorded_frames, self._frame_finalizer, self.frame_times, self._rec_started_at,
                    self._recorded_interval_ms, self.trim_slider.trim_range(), self.playhead_idx, self._exported_clips
                )
            else:
                self._frame_finalizer()
            self._exported_clips = {}
            self.recorded_frames = next_frames
            self._frame_finalizer = weakref.finalize(self, self._preview_decoder.retire, self.recorded_frames)
            self.frame_times = []
            self._recorded_interval_ms = self.frame_interval_ms
            self._preview_cache.clear()
            self.preview_lbl.setPixmap(None)
            self.preview_lbl.setText('正在等待录制画面…')
            self.clip_info_lbl.setText('正在准备录制…')
            self.preview_lbl.set_playback_state(False, False)
            self.playhead_idx = 0
            self._rec_started_at = time.perf_counter()
            self._last_preview_t = 0.0
            self._last_hud_t = 0.0
            self.is_recording = True
            self.fps_combo.setEnabled(False)
            self.rec_btn.set_danger_mode(True)
            self.rec_btn.setText("■ 停止录制")
            self._set_export_enabled(False)
            self.clip_info_lbl.setToolTip("")
            self._reset_clip_hint()
            self.clip_hint_lbl.hide()
            self.chk_loop.hide()
            self.trim_slider.set_frames([])
            self.start_info_lbl.setText("首帧：—")
            self.kept_info_lbl.setText("录制中…")
            self.end_info_lbl.setText("尾帧：—")
            self.region_overlay.set_state(RecordRegionOverlay.STATE_RECORDING)
            self.region_overlay.update_status(0.0, 0)
            self.update()
            if self._raw_recording:
                self._capture_tick()
                if self.is_recording:
                    self.rec_timer.start(self.frame_interval_ms)
            else:
                self.recorded_frames.fps = self.target_fps
                capture_size = (self.target_rect.width(), self.target_rect.height())
                capture, close_capture = self._record_capture_source()
                session = RecordingSession(
                    self.recorded_frames, capture, fps=self.target_fps, close_capture=close_capture,
                    queue_frames=queue_frames_for(self.target_rect.width(), self.target_rect.height()),
                    notify=lambda: self.recordPreview.emit(session), finished=lambda: self.recordFinished.emit(session),
                    prepare=lambda store, cancel: prepare_recording_store(store, capture_size, cancel))
                self._record_session = session
                session.start()
        elif self._record_session is not None:
            self._record_stopping = True
            self.rec_btn.setEnabled(False)
            self.rec_btn.setText('正在完成录制…')
            if not self._record_session.done:
                self._record_session.stop()
            # 即使线程已结束，也等完成信号一次性交付帧和时间戳。
        else:
            self._finish_recording_ui()

    def _finish_recording_ui(self) -> bool:
        self._record_stopping = False
        self.rec_btn.setEnabled(True)
        self.is_recording = False
        self.rec_timer.stop()
        self.fps_combo.setEnabled(True)
        self.rec_btn.set_danger_mode(False)
        self.rec_btn.setText("● 重新录制")
        previous, self._previous_recording = self._previous_recording, None
        restored = previous if not self.recorded_frames else None
        if restored is not None:
            self._frame_finalizer()
            self.recorded_frames = restored.frames
            self._frame_finalizer = restored.release
            self.frame_times = restored.timestamps
            self._rec_started_at = restored.started_at
            self._recorded_interval_ms = restored.interval_ms
            self._exported_clips = restored.exported_clips
        elif previous is not None:
            previous.release()
        total = len(self.recorded_frames)
        if self.frame_times:
            elapsed = max(0.0, self.frame_times[-1] - self._rec_started_at)
            self.region_overlay.update_status(elapsed, total)
        self.region_overlay.set_state(RecordRegionOverlay.STATE_STOPPED)
        self.clip_hint_lbl.show()
        self.chk_loop.show()
        self.update()
        if total > 0:
            self.clip_info_lbl.setText("本次未录到可用画面，已恢复上一段" if restored is not None else "录制后剪辑与预览")
            self.playhead_idx = restored.playhead if restored is not None else 0
            trim_range = restored.trim_range if restored is not None else None
            self.trim_slider.set_frames(self.recorded_frames, trim_range)
            self.trim_slider.setFocus(Qt.OtherFocusReason)
            self.workspace_scroll.ensureWidgetVisible(self.trim_slider, 0, S(12))
            self._set_export_enabled(True)
            self._show_frame_at(self.playhead_idx, fast=False)
        else:
            self.preview_lbl.setPixmap(None)
            self.preview_lbl.setText('未录到画面，请重新录制')
            self.kept_info_lbl.setText('未录到画面')
            self.clip_info_lbl.setText('未录到画面，可以重新录制')
            self.clip_hint_lbl.setText('请检查录制区域后重试')
            self._set_export_enabled(False)
        return restored is not None

    def _sync_record_options(self, *args):
        self._record_options[0] = (self.chk_mouse.isChecked(), self.chk_key.isChecked(),
                                   self.chk_camera.isChecked(), float(self.mouse_speed_combo.currentData() or 1))

    def _record_capture_source(self):
        rectangle = (self.target_rect.x(), self.target_rect.y(), self.target_rect.width(), self.target_rect.height())
        options = self._record_options
        store = self.recorded_frames
        # DDA 与编码使用同一个已验证的 FFmpeg；采集在 prepare 设置好编码器之后才开始。
        source = DesktopCapture(rectangle, self.target_fps, grab_screen_rect_pil,
                                ffmpeg=lambda: getattr(store, 'ffmpeg', None))
        self._record_source = source
        def capture():
            image = source()
            if image is None:
                return None
            mouse_on, key_on, camera_on, rate = options[0]
            mouse, keys = None, []
            if mouse_on or key_on:
                from win_utils import user32, POINT
                if mouse_on:
                    point = POINT()
                    if user32.GetCursorPos(ctypes.byref(point)):
                        mouse = (point.x-rectangle[0], point.y-rectangle[1])
                if key_on:
                    keys = [name for code,name in ((0x11,'Ctrl'),(0x10,'Shift'),(0x12,'Alt'))
                            if user32.GetAsyncKeyState(code) & 0x8000]
            return paint_recording_overlays(image, mouse, keys, camera_on, rate)
        return capture, source.close

    def _record_preview_ready(self, session):
        if session is not self._record_session:
            return
        preview = session.take_preview()
        if preview is None or self._record_closing or not self.is_recording:
            return
        image, stamp, count = preview
        self._rec_started_at = session.started_at
        elapsed = max(0, stamp-session.started_at)
        fps = (count-1)/elapsed if elapsed > .25 and count > 1 else self.target_fps
        self.clip_info_lbl.setText(f'正在录制中… {int(elapsed//60):02d}:{int(elapsed%60):02d} · 已捕获 {count} 帧 ({fps:.0f} FPS)')
        self.region_overlay.update_status(elapsed,count)
        self._show_pil_frame(image, fast=True)

    def _record_finished(self, session):
        if session is not self._record_session or self._record_closing:
            return
        self.frame_times = list(session.frame_times)
        self._rec_started_at = session.started_at
        kept = len(self.recorded_frames)
        details = self._record_stats_lines(session)
        restored = self._finish_recording_ui()
        notes = [session.error] if session.error else []
        if session.dropped and not session.error:
            # 队列满时淘汰的是待编码的旧帧，按实际采集到的帧数估算比例。
            # 出错时只显示错误本身，跳过的帧数仍在悬停说明的队列统计里。
            ratio = session.dropped * 100.0 / max(1, kept + session.dropped)
            notes.append(f'编码繁忙时跳过了 {session.dropped} 帧（约 {ratio:.1f}%）')
        if restored:
            details = notes + details
        elif notes:
            self.clip_info_lbl.setText(' · '.join(notes) + f' · 已保留 {kept} 帧')
        self.clip_info_lbl.setToolTip('\n'.join(details))
        import logging
        logging.getLogger(__name__).info('录制结束：保留 %d 帧；%s', kept, '；'.join(details))

    def _record_stats_lines(self, session):
        """录制结束后的诊断信息，放在提示文字的悬停说明里，便于排查跳帧和回退原因。"""
        store, source = self.recorded_frames, self._record_source
        lines = [f'待编码队列：上限 {session.queue_frames} 帧，最多排队 {session.max_queued} 帧，'
                 f'跳过 {session.dropped} 帧']
        if source is not None:
            if source.backend == 'pending':
                # 准备编码器时就已结束（出错或停止），屏幕采集还没有开始。
                lines.append('屏幕采集：未开始采集')
            else:
                backend = {'dda': 'DDA', 'gdi': 'GDI'}.get(source.backend, source.backend)
                lines.append(f'屏幕采集：最终为 {backend}，DDA 重建 {source.dda_restarts} 次，'
                             f'GDI 采集 {source.gdi_frames} 帧')
            if source.fallback_reason:
                lines.append('采集回退原因：' + source.fallback_reason)
        codec = getattr(store, 'codec', '')
        if codec:
            lines.append('录制编码：' + codec)
        reason = getattr(store, 'hardware_fallback_reason', '')
        if reason:
            lines.append('硬件编码改用 FFV1：' + reason)
        resized = getattr(store, 'resized_frames', 0)
        if resized:
            lines.append(f'画面尺寸变化：{resized} 帧已等比缩放并补边')
        return lines

    def _paint_vector_frame_overlays(self, pil_frame, need_mouse, need_key, need_cam):
        position = QCursor.pos() if need_mouse else None
        mouse = (position.x()-self.target_rect.x(), position.y()-self.target_rect.y()) if position else None
        mods = QApplication.keyboardModifiers() if need_key else Qt.NoModifier
        keys = [name for flag,name in ((Qt.ControlModifier,'Ctrl'),(Qt.ShiftModifier,'Shift'),(Qt.AltModifier,'Alt')) if mods & flag]
        return paint_recording_overlays(pil_frame, mouse, keys, need_cam, float(self.mouse_speed_combo.currentData() or 1))

    def _capture_tick(self) -> None:
        pil_frame = grab_screen_rect_pil(
            self.target_rect.x(),
            self.target_rect.y(),
            self.target_rect.width(),
            self.target_rect.height(),
        )
        if pil_frame is None or pil_frame.width <= 0 or pil_frame.height <= 0:
            return

        need_mouse = self.chk_mouse.isChecked()
        need_key = self.chk_key.isChecked()
        need_cam = self.chk_camera.isChecked()
        if need_mouse or need_key or need_cam:
            pil_frame = self._paint_vector_frame_overlays(pil_frame, need_mouse, need_key, need_cam)

        now = time.perf_counter()
        try:
            self.recorded_frames.append(pil_frame)
        except OSError as error:
            # 若这次已有可用帧，保留本段。首帧写失败时恢复上一段。
            if self._finish_recording_ui():
                self.clip_info_lbl.setToolTip(str(error))
            else:
                self.clip_info_lbl.setText(str(error))
            return
        self.frame_times.append(now)
        elapsed = max(0.0, now - self._rec_started_at)
        count = len(self.recorded_frames)

        # 录制过程中对 UI 预览与悬浮框文字做节流刷新（~8 Hz），避免高频缩放与重绘挤占主线程导致抓帧丢失
        if count == 1 or (now - self._last_hud_t) >= 0.15:
            self._last_hud_t = now
            actual_fps = (count - 1) / elapsed if elapsed > 0.25 and count >= 2 else float(self.target_fps)
            self.clip_info_lbl.setText(
                f"正在录制中… {int(elapsed // 60):02d}:{int(elapsed % 60):02d} · 已捕获 {count} 帧 ({actual_fps:.0f} FPS)"
            )
            self.region_overlay.update_status(elapsed, count)

        if count == 1 or (now - self._last_preview_t) >= 0.12:
            self._last_preview_t = now
            self._show_pil_frame(pil_frame, fast=True)

    def _frame_sec(self, idx: int) -> float:
        total = len(self.recorded_frames)
        if len(self.frame_times) == total and total >= 2 and 0 <= idx < total:
            return max(0.0, self.frame_times[idx] - self.frame_times[0])
        return max(0, idx) * self._effective_interval_ms() / 1000.0

    def _update_trim_stat_labels(self) -> None:
        total = len(self.recorded_frames)
        if total <= 0:
            return
        s = self.trim_start_idx
        e = self.trim_end_idx
        cur = max(s, min(self.playhead_idx, e))
        sec = self._effective_interval_ms() / 1000.0
        kept = e - s + 1
        s_sec = self._frame_sec(s)
        e_sec = max(s_sec, self._frame_sec(e)) + sec
        cur_sec = self._frame_sec(cur)
        kept_sec = max(sec, e_sec - s_sec)
        self.start_info_lbl.setText(f"首帧：第 {s + 1} 帧 · {s_sec:.2f} s")
        self.kept_info_lbl.setText(
            f"当前：第 {cur + 1} 帧 ({cur_sec:.2f} s)  ·  保留 {kept} / {total} 帧 ({kept_sec:.1f} s)"
        )
        self.end_info_lbl.setText(f"尾帧：第 {e + 1} 帧 · {e_sec:.2f} s")

    def _on_trim_changed(self, s: int, e: int) -> None:
        """单轨道首尾手柄区间变化：同步剪辑区间与下方首帧 / 尾帧 / 保留时长信息"""
        total = len(self.recorded_frames)
        if total <= 0:
            return
        s = max(0, min(s, total - 1))
        e = max(s, min(e, total - 1))
        self.trim_start_idx = s
        self.trim_end_idx = e
        self.playhead_idx = max(s, min(self.playhead_idx, e))
        self.trim_slider.set_playhead(self.playhead_idx)
        self._update_trim_stat_labels()

    def _on_trim_preview(self, idx: int) -> None:
        """拖动首尾手柄或播放游标时：暂停自动播放并在预览区显示对应帧，方便精准确认剪辑点"""
        if self.is_playing:
            self._stop_playback()
        if 0 <= idx < len(self.recorded_frames):
            self.playhead_idx = idx
            self.trim_slider.set_playhead(idx)
            self._show_frame_at(idx, fast=False)
            self._update_trim_stat_labels()

    def _preview_target_area(self) -> QSize:
        area = self.preview_lbl.contentsRect().size() - QSize(S(12), S(12))
        if area.width() < S(40) or area.height() < S(40):
            return QSize(S(610), S(220))
        return area

    def _show_frame_at(self, idx: int, fast: bool = False) -> None:
        """只提交最新帧；磁盘读取、解码和缩放均不占用界面线程。"""
        if self._record_closing or not (0 <= idx < len(self.recorded_frames)):
            return
        area = self._preview_target_area()
        if area != self._preview_cache_area:
            self._preview_cache.clear()
            self._preview_cache_area = QSize(area)
        key = (self._preview_generation, idx, area.width(), area.height())
        previous = self._preview_key
        self._preview_key = key
        pix = self._preview_cache.get(idx)
        if pix is not None:
            self._preview_decoder.cancel('frame')
            self.preview_lbl.setPixmap(pix)
            return
        if key == previous:
            return
        frames = self.recorded_frames
        def decode(cancel):
            check_cancelled(cancel)
            frame = frames[idx]
            check_cancelled(cancel)
            return pil_to_qimage(frame).scaled(area, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._preview_decoder.request('frame', key, decode)

    def _preview_ready(self, result):
        kind, key, image, error = result
        if kind != 'frame' or key != self._preview_key or self._record_closing:
            return
        if error:
            self._preview_key = None
            self.clip_hint_lbl.setText('预览读取失败：' + error)
            return
        pix = QPixmap.fromImage(image)
        budget = 32 * 1024 * 1024
        cost = pix.width() * pix.height() * 4
        while self._preview_cache and sum(p.width() * p.height() * 4 for p in self._preview_cache.values()) + cost > budget:
            self._preview_cache.pop(next(iter(self._preview_cache)))
        if cost <= budget:
            self._preview_cache[key[1]] = pix
        self.preview_lbl.setPixmap(pix)

    def _show_pil_frame(self, pil_img: Image.Image, fast: bool = False) -> None:
        qimg = pil_to_qimage(pil_img)
        area = self._preview_target_area()
        # 始终使用双线性平滑插值（SmoothTransformation），避免录制实时预览出现最近邻采样锯齿
        pix = QPixmap.fromImage(qimg).scaled(area, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.preview_lbl.setPixmap(pix)

    def _effective_interval_ms(self) -> float:
        """按实际采样时间戳估算平均帧间隔（定时器在高负载时会变慢），保证导出后的播放速度与真实一致"""
        interval_ms = float(self._recorded_interval_ms or self.frame_interval_ms)
        n = len(self.frame_times)
        if n >= 2:
            avg = (self.frame_times[-1] - self.frame_times[0]) * 1000.0 / (n - 1)
            return max(interval_ms * 0.8, min(1000.0, avg))
        return interval_ms

    def _trimmed_frames(self) -> Sequence[Image.Image]:
        if not self.recorded_frames:
            return []
        return self.recorded_frames[self.trim_start_idx : self.trim_end_idx + 1]

    def _trimmed_video_frames_and_fps(self) -> Tuple[Sequence[Image.Image], float]:
        """按录制帧率与真实采样时间生成惰性的 MP4 帧序列。"""
        sub_frames = self._trimmed_frames()
        if not sub_frames:
            return [], float(self.target_fps)
        interval = self._recorded_interval_ms or self.frame_interval_ms
        fps = float(max(1, min(60, round(1000.0 / interval))))
        s, e = self.trim_start_idx, self.trim_end_idx
        if len(self.frame_times) == len(self.recorded_frames) and e > s:
            last_frame_seconds = self._effective_interval_ms() / 1000.0
            return resample_video_frames(sub_frames, self.frame_times[s:e + 1], fps, last_frame_seconds), fps
        return sub_frames, fps

    def _trimmed_gif_durations_ms(self, count: int) -> Union[float, List[float]]:
        """保留高精度帧间隔，在写入 GIF 时统一量化到文件格式支持的精度。"""
        s, e = self.trim_start_idx, self.trim_end_idx
        if len(self.frame_times) == len(self.recorded_frames) and (e - s + 1) == count and count >= 2:
            return [self._clip_frame_duration_ms(i) for i in range(s, e + 1)]
        return self._effective_interval_ms()

    def _ask_export_path(self, title: str, ext: str, filter_text: str) -> str:
        default_name = f"LumiPin_Record_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
        suggested = os.path.join(os.path.dirname(self._last_export_path), default_name)
        file_path, _ = QFileDialog.getSaveFileName(self, title, suggested, filter_text)
        if file_path and not file_path.lower().endswith(f".{ext}"):
            file_path += f".{ext}"
        return file_path

    def _reset_clip_hint(self) -> None:
        self.clip_hint_lbl.setText(self.CLIP_HINT_TEXT)
        self.clip_hint_lbl.setToolTip("")
        muted = Theme.DARK_MUTED if is_dark_mode() else Theme.TEXT_SECONDARY
        self.clip_hint_lbl.setStyleSheet(f"color: {muted}; font-size: {FS(11)}px; border: none;")

    def _show_export_done(self, file_path: str, desc: str) -> None:
        self._last_export_path = file_path
        self.reveal_export_btn.setToolTip(file_path)
        self.reveal_export_btn.show()
        # 导出结果放在右侧提示位，左侧标题保持完整；悬停可查看完整路径
        name = os.path.basename(file_path)
        if len(name) > 28:
            name = name[:12] + "…" + name[-12:]
        self.clip_hint_lbl.setText(f"✓ 已导出 {name}（{desc}）")
        self.clip_hint_lbl.setToolTip(file_path)
        success_color = "#30D158" if is_dark_mode() else "#167437"
        self.clip_hint_lbl.setStyleSheet(f"color: {success_color}; font-size: {FS(11)}px; font-weight: 600; border: none;")
        self.clip_hint_lbl.show()
        self.workspace_scroll.ensureWidgetVisible(self.clip_hint_lbl, 0, S(8))

    def _reveal_export(self):
        from search_core.interop import ShellInterop
        if self._last_export_path and not ShellInterop.open_folder_and_select_item(self._last_export_path):
            self._reset_clip_hint()
            self.clip_hint_lbl.setText("无法定位已导出的文件")
            self.clip_hint_lbl.setToolTip(self._last_export_path)

    def _set_export_busy(self, busy):
        self._export_running = busy
        self.rec_btn.setEnabled(not busy)
        self.trim_slider.setEnabled(not busy)
        self._set_export_enabled(not busy and bool(self.recorded_frames))
        self.cancel_export_btn.setVisible(busy)
        self.reveal_export_btn.setVisible(not busy and bool(self._last_export_path))

    def _export_stopped(self, result, error):
        if self._record_closing:
            return
        self._set_export_busy(False)
        if result is not None:
            path, description, trim_range = result
            key = os.path.normcase(path)
            if trim_range is not None:
                self._exported_clips[key] = trim_range
            else:
                self._exported_clips.pop(key, None)
            self._show_export_done(path, description)
        elif error:
            reason = error.strip().splitlines()[0] if error.strip() else "无法写入文件"
            if len(reason) > 28:
                reason = reason[:27] + "…"
            self.clip_hint_lbl.setText("导出失败：" + reason)
            self.clip_hint_lbl.setToolTip(error + "\n录制片段仍保留，可重新导出")
        else:
            self.clip_hint_lbl.setText("已取消导出，录制片段仍保留")

    def _cancel_export(self):
        self._export_task.cancel()
        self.clip_hint_lbl.setText("正在取消导出…")
        self.cancel_export_btn.setEnabled(False)

    def _export_progress(self, done, total):
        if self._export_running and self.cancel_export_btn.isEnabled():
            self.clip_hint_lbl.setText(f"正在导出 {done}/{total} 帧")

    def _start_export(self, frames, file_path, fps=None, durations=None, *, trim_range=None):
        if self._export_running:
            return
        file_path = os.path.abspath(file_path)
        store = self.recorded_frames
        self._set_export_busy(True)
        self.cancel_export_btn.setEnabled(True)
        self._reset_clip_hint()
        self.clip_hint_lbl.setText("正在准备导出…")
        self.workspace_scroll.ensureWidgetVisible(self.clip_hint_lbl, 0, S(8))
        last = [-1]
        result, error = None, ""
        def progress(done, total):
            percent = done * 100 // max(1, total)
            if percent != last[0]:
                last[0] = percent
                try:
                    self.exportProgress.emit(done, total)
                except RuntimeError:
                    pass
        def encode(cancel):
            folder = os.path.dirname(file_path)
            fd, temporary = tempfile.mkstemp(prefix=".LumiPin-export-", suffix=os.path.splitext(file_path)[1], dir=folder)
            os.close(fd)
            try:
                if durations is not None:
                    export_gif_stream(frames, temporary, durations, cancel=cancel, progress=progress)
                    description = "GIF 动图"
                else:
                    codec = export_frames_to_video(frames, temporary, fps, cancel=cancel, progress=progress)
                    description = f"MP4 · {codec} · {fps:.1f} FPS"
                check_cancelled(cancel)
                os.replace(temporary, file_path)
                return file_path, description, trim_range
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        def work(cancel):
            nonlocal result, error
            try:
                release = store.retain_reader()
                try:
                    check_cancelled(cancel)
                    result = encode(cancel)
                finally:
                    release()
            except TaskCancelled:
                pass
            except Exception as exc:
                if not cancel.is_set():
                    error = str(exc) or type(exc).__name__
        self._export_task.start(work)
        def finished(_future):
            try:
                # 文件一旦原子替换成功，迟到的取消只能丢弃普通任务回调，不能改变导出结果。
                self.exportStopped.emit(result, error)
            except RuntimeError:
                pass
        self._export_task.future.add_done_callback(finished)

    def _export_trimmed_video(self) -> None:
        if self._export_running:
            return
        self._stop_playback()
        frames, fps = self._trimmed_video_frames_and_fps()
        if not frames:
            return
        trim_range = self.trim_slider.trim_range()
        path = self._ask_export_path("导出剪辑后的 MP4 视频", "mp4", "MP4 视频 (*.mp4)")
        if path:
            self._start_export(frames, path, fps=fps, trim_range=trim_range)

    def _export_trimmed_gif(self) -> None:
        if self._export_running:
            return
        self._stop_playback()
        frames = self._trimmed_frames()
        if not frames:
            return
        trim_range = self.trim_slider.trim_range()
        durations = self._trimmed_gif_durations_ms(len(frames))
        path = self._ask_export_path("导出剪辑后的 GIF 动图", "gif", "GIF 动图 (*.gif)")
        if path:
            self._start_export(frames, path, durations=durations, trim_range=trim_range)

    @classmethod
    def open_workspaces(cls):
        app = QApplication.instance()
        if app is None:
            return ()
        return tuple(window for window in app.topLevelWidgets()
                     if isinstance(window, cls) and not window._record_closing)

    def _has_unexported_clip(self) -> bool:
        return bool(self.recorded_frames) and self.trim_slider.trim_range() not in self._exported_clips.values()

    def quit_block_reason(self) -> str:
        if self._record_stopping:
            return "正在完成录制，请等待剪辑预览出现。"
        if self.is_recording:
            return "正在录制，请先停止录制并处理剪辑。"
        if self._export_running:
            return "录屏正在导出，请等待导出完成。"
        if self._has_unexported_clip():
            return "当前剪辑尚未导出，请先导出，或在录屏工作台确认放弃。"
        return ""

    def _confirm_discard(self) -> bool:
        prompt = QMessageBox(QMessageBox.Warning, "当前剪辑尚未导出",
                             "关闭窗口会放弃当前录制。可以返回后导出 MP4 或 GIF。",
                             QMessageBox.Discard | QMessageBox.Cancel, self)
        prompt.button(QMessageBox.Discard).setText("放弃并关闭")
        prompt.button(QMessageBox.Cancel).setText("返回录屏")
        prompt.setDefaultButton(QMessageBox.Cancel)
        prompt.setEscapeButton(QMessageBox.Cancel)
        return prompt.exec_() == QMessageBox.Discard

    def reject(self) -> None:
        if self._record_closing or self._record_stopping:
            return
        if self.is_recording:
            self._toggle_recording()
            return
        if self._export_running:
            self.clip_hint_lbl.setText("正在导出，完成后可关闭窗口")
            return
        if self._has_unexported_clip() and not self._confirm_discard():
            return
        super().reject()

    def done(self, result: int) -> None:
        """关闭录屏窗口并释放本会话持有的采集、预览和导出资源。"""
        self._record_closing = True
        self._stop_playback()
        self.rec_timer.stop()
        self.is_recording = False
        self.region_overlay.hide()
        self.region_overlay.close()
        self._export_task.close()
        self.trim_slider.set_frames([])
        self._preview_decoder.cancel()
        previous, self._previous_recording = self._previous_recording, None
        if previous is not None:
            previous.release()
        session = self._record_session
        # cancel() 返回 False 表示会话恰好已收尾、不会再关闭缓存，交给下面的分支释放。
        if session is not None and not session.done and session.cancel():
            self._frame_finalizer.detach()  # 会话工作线程负责最终关闭缓存。
        else:
            future = self._export_task.future
            if future is not None and not future.done():
                # 导出可能尚在等待读取锁：先等它结束，再释放对应录制缓存。
                store, decoder = self.recorded_frames, self._preview_decoder
                self._frame_finalizer.detach()
                future.add_done_callback(lambda _future: decoder.retire(store))
            else:
                self._frame_finalizer()
        self._preview_decoder.close()
        self._preview_cache.clear()
        super().done(result)
