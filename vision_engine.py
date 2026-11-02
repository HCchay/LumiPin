# -*- coding: utf-8 -*-
"""
LumiPin 图像处理与识别引擎。
提供滤镜、长截图特征拼接和本机离线 OCR。
"""

import os
from typing import Dict, List, Optional, Tuple
import numpy as np
from PIL import Image, ImageFilter

if os.environ.get("LUMIPIN_INPROC_WORKER") == "1":
    try:
        import onnxruntime  # noqa: F401
    except Exception:
        pass

from PyQt5.QtCore import QBuffer, QIODevice, QRect
from PyQt5.QtGui import QImage, QPixmap


def qimage_to_pil(qimg: QImage) -> Image.Image:
    """将 QImage 高速转换为 PIL.Image (RGBA)"""
    qimg_rgba = qimg.convertToFormat(QImage.Format_RGBA8888)
    width = qimg_rgba.width()
    height = qimg_rgba.height()
    ptr = qimg_rgba.bits()
    ptr.setsize(qimg_rgba.byteCount())
    arr = np.frombuffer(ptr, np.uint8).reshape((height, qimg_rgba.bytesPerLine() // 4, 4))
    arr = arr[:, :width, :].copy()
    return Image.fromarray(arr, "RGBA")


def pil_to_qimage(pil_img: Image.Image) -> QImage:
    """将 PIL.Image 高速转换为 QImage"""
    if pil_img.mode != "RGBA":
        pil_img = pil_img.convert("RGBA")
    arr = np.array(pil_img, dtype=np.uint8)
    h, w, ch = arr.shape
    bytes_per_line = ch * w
    qimg = QImage(arr.data, w, h, bytes_per_line, QImage.Format_RGBA8888)
    return qimg.copy()


class ImageVisionEngine:
    """马赛克/高斯模糊滤镜与图像特征拼接算法"""

    @staticmethod
    def build_mosaic_cache(src_qimg: QImage, block_size: int = 12, mode: str = "pixelate") -> QImage:
        """
        生成马赛克或模糊图像缓存
        预先生成整张选区图的像素化马赛克或高斯模糊图层，供马赛克画笔/矩形框实时采样（60FPS 零卡顿）。
        """
        if src_qimg.isNull() or src_qimg.width() <= 0 or src_qimg.height() <= 0:
            return src_qimg

        pil_img = qimage_to_pil(src_qimg)
        w, h = pil_img.size
        block_size = max(4, int(block_size))

        if mode == "blur":
             blurred = pil_img.filter(ImageFilter.GaussianBlur(radius=block_size * 0.85))
             return pil_to_qimage(blurred)
        else:
            small_w = max(1, w // block_size)
            small_h = max(1, h // block_size)
            small = pil_img.resize((small_w, small_h), Image.Resampling.BILINEAR)
            pixelated = small.resize((w, h), Image.Resampling.NEAREST)
            return pil_to_qimage(pixelated)

    @staticmethod
    def stitch_vertical_frames(frames: List[QImage]) -> QImage:
        """
        长截图纵向自动特征拼接算法 (对应 LongShotWidget 拼接管线)
        自动跳过顶部与底部固定悬浮栏（如浏览器标签栏/底部状态栏），利用行梯度特征块匹配计算滚动偏移量并无缝融合。
        """
        if not frames:
            return QImage()
        if len(frames) == 1:
            return frames[0].copy()

        pil_frames = [qimage_to_pil(f).convert("RGB") for f in frames]
        np_frames = [np.array(p, dtype=np.int16) for p in pil_frames]

        base = np_frames[0]
        h, w, _ = base.shape

        # 排除顶部 12% 和底部 12% 可能固定不动的导航栏/状态栏
        top_margin = int(h * 0.12)
        bot_margin = int(h * 0.12)
        strip_h = max(24, min(64, int(h * 0.10)))

        stitched = base.copy()

        for idx in range(1, len(np_frames)):
            prev = np_frames[idx - 1]
            curr = np_frames[idx]
            if curr.shape[1] != w or curr.shape[0] != h:
                continue

            # 在水平方向取中间 70% 区域避免右侧滚动条与边缘干扰
            x1 = int(w * 0.15)
            x2 = int(w * 0.85)

            # 若当前帧与上一帧中间核心区域几乎无变化（未滚动），直接跳过
            mid_y1 = max(0, top_margin)
            mid_y2 = max(mid_y1 + 1, h - bot_margin)
            frame_diff = float(np.mean(np.abs(curr[mid_y1:mid_y2, x1:x2] - prev[mid_y1:mid_y2, x1:x2])))
            if frame_diff < 2.5:
                continue

            # 在上一帧下半部分 [40% ~ 88%-strip_h] 中挑选纹理/文字边缘最丰富的特征条带作为锚点，防止纯色空白行误匹配
            max_ref_y = h - bot_margin - strip_h
            min_ref_y = min(max(top_margin + 8, int(h * 0.40)), max_ref_y)
            ref_y = max_ref_y
            best_energy = -1.0
            cand_step = max(8, strip_h // 2)
            for cy in range(min_ref_y, max_ref_y + 1, cand_step):
                patch = prev[cy : cy + strip_h, x1:x2]
                if patch.shape[0] < 4 or patch.shape[1] < 4:
                    continue
                energy = float(np.mean(np.abs(patch[2:, :] - patch[:-2, :]))) + float(
                    np.mean(np.abs(patch[:, 2:] - patch[:, :-2]))
                )
                if energy > best_energy:
                    best_energy = energy
                    ref_y = cy

            template = prev[ref_y : ref_y + strip_h, x1:x2]

            best_y = -1
            best_sad = float("inf")

            # 向下滚动后，原本在 ref_y 的内容在 curr 中会向上移动至 [top_margin, ref_y]
            search_end = ref_y + 1
            step = 2
            for y in range(top_margin, search_end, step):
                candidate = curr[y : y + strip_h, x1:x2]
                sad = float(np.mean(np.abs(template - candidate)))
                if sad < best_sad:
                    best_sad = sad
                    best_y = y

            # 在最佳位置附近做 1px 精搜
            if best_y != -1:
                for y in range(max(top_margin, best_y - 2), min(search_end, best_y + 3)):
                    candidate = curr[y : y + strip_h, x1:x2]
                    sad = float(np.mean(np.abs(template - candidate)))
                    if sad < best_sad:
                        best_sad = sad
                        best_y = y

            # 计算真实向下滚动的像素位移 scroll_dy
            if best_y != -1 and best_sad < 28.0:
                scroll_dy = ref_y - best_y
                if scroll_dy <= 6:
                    continue
                keep_stitched = stitched[: stitched.shape[0] - bot_margin]
                new_start_y = max(top_margin, (h - bot_margin) - scroll_dy)
                new_part = curr[new_start_y:]
                stitched = np.vstack([keep_stitched, new_part])
            elif frame_diff > 14.0:
                # 若用户单次大幅翻页超出重叠区且画面明显变化，去除顶部/底部固定区顺延拼接
                keep_stitched = stitched[: stitched.shape[0] - bot_margin]
                new_part = curr[top_margin:]
                stitched = np.vstack([keep_stitched, new_part])

        res_pil = Image.fromarray(np.clip(stitched, 0, 255).astype(np.uint8), "RGB")
        return pil_to_qimage(res_pil)


# 兼容既有导入路径，Qt 转换集中到独立适配层。
from ocr_qt_adapter import OcrEngine  # noqa: E402,F401
