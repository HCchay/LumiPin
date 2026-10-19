# -*- coding: utf-8 -*-
"""
计算机视觉、图像滤镜、长截图拼接与离线 OCR 引擎
对应 PixPin 逆向出的核心动态库：
- PixVision.dll (BlurImage, DecodeQRCode, 长截图图像特征匹配拼接)
- PixOCR2.dll (PixOcrObject, TextBlockList 离线文字识别)
"""

import os
import re
import subprocess
import tempfile
from typing import Dict, List, Optional, Tuple
import numpy as np
from PIL import Image, ImageFilter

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


class PixVisionEngine:
    """对应 PixVision.dll 的马赛克/高斯模糊滤镜与图像特征拼接算法"""

    @staticmethod
    def build_mosaic_cache(src_qimg: QImage, block_size: int = 12, mode: str = "pixelate") -> QImage:
        """
        对应 PixVision.dll!BlurImage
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


class PixOcrEngine:
    """
    离线 OCR 文字识别引擎 (对应逆向模块: PixOCR2.dll)
    调用 Windows 原生 WinRT Windows.Media.Ocr 引擎，无需联网即可识别中英文截图文本。
    针对小尺寸截图或紧贴边缘的单词截图（如 96×33 px 的 "MPower"），自动执行背景色留白扩边与双三次超分放大。
    """

    EMPTY_HINT = "（未检测到可识别的文字，请确保选区包含清晰文本）"
    _rapid_ocr_engine = None
    _rapid_ocr_failed = False

    @classmethod
    def _get_rapid_ocr(cls):
        """获取进程内单例 RapidOCR (PP-OCRv4 ONNX) 高精度离线识别引擎"""
        if cls._rapid_ocr_engine is not None:
            return cls._rapid_ocr_engine
        if cls._rapid_ocr_failed:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            cls._rapid_ocr_engine = RapidOCR()
            return cls._rapid_ocr_engine
        except Exception:
            cls._rapid_ocr_failed = True
            return None

    @staticmethod
    def is_error_or_empty_text(text: str) -> bool:
        s = (text or "").strip()
        if not s:
            return True
        return (
            s == PixOcrEngine.EMPTY_HINT
            or s.startswith("（未检测到可识别的文字")
            or s.startswith("（离线 OCR 识别异常")
            or s.startswith("（未识别到文字")
        )

    @staticmethod
    def normalize_ocr_symbols(text: str) -> str:
        """
        针对混合中英文、代码、UI 符号的 OCR 文本进行符号规范化修复：
        1. 修复 OCR 将竖线分隔符 `|` 误识别为 `I` 或 `《`（如 `<Config_Key> IValue` -> `<Config_Key> | Value`）；
        2. 修复 OCR 将连字符/箭头 `-`、`->` 误识别为汉字 `一`（如 `一 >` -> `->`，`UTF 一 8` -> `UTF-8`）；
        3. 修复被拆散的复合运算符（`- >` -> `->`, `= >` -> `=>`, `! =` -> `!=`, `> =` -> `>=`, `< =` -> `<=`）；
        4. 修复中文标点两侧多余空格及英文方括号内全角斜杠（`[HDR ／ Bloom]` -> `[HDR / Bloom]`）。
        """
        if not text:
            return ""
        out_lines = []
        for raw_ln in text.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            # 1. 修复箭头与比较运算符中间的误识与空格
            ln = re.sub(r"[一\-]\s*>", "->", ln)
            ln = re.sub(r"=\s*>", "=>", ln)
            ln = re.sub(r"[!！]\s*=", "!=", ln)
            ln = re.sub(r">\s*=", ">=", ln)
            ln = re.sub(r"<\s*=", "<=", ln)
            ln = re.sub(r"=\s*=", "==", ln)
            # 2. 修复竖线 `|` 在右尖括号/右方括号/右圆括号后紧跟大写单词时被误识为 `I` 或 `《`
            ln = re.sub(r"(?<=[>\]\)])\s+I\s*(?=[A-Z][a-z])", " | ", ln)
            ln = re.sub(r"(?<=[A-Za-z0-9_>\]\)])\s*《\s*(?=[A-Za-z0-9_<\[])", " | ", ln)
            # 3. 修复两个英文/数字之间的汉字“一”为连字符“-”，以及 0FF -> OFF
            ln = re.sub(r"(?<=[A-Za-z0-9_\]\)])\s*一\s*(?=[A-Za-z0-9_\[\(])", "-", ln)
            ln = re.sub(r"\b0FF\b", "OFF", ln)
            # 4. 修复英文单词之间的全角斜杠与全角百分号
            ln = re.sub(r"(?<=[A-Za-z0-9\s])／(?=[A-Za-z0-9\s])", "/", ln)
            ln = ln.replace("％", "%")
            # 5. 修复行首序号紧贴英文（如 `2.Path:` -> `2. Path:`）
            ln = re.sub(r"^(\d+)\.(?=[A-Za-z\u4e00-\u9fa5])", r"\1. ", ln)
            # 6. 消除中文字符之间以及中文与中文标点之间的多余空格
            ln = re.sub(r"([\u4e00-\u9fa5])\s+([\u4e00-\u9fa5])", r"\1\2", ln)
            ln = re.sub(r"([\u4e00-\u9fa5])\s+([\u4e00-\u9fa5])", r"\1\2", ln)
            ln = re.sub(r"([\u4e00-\u9fa5])\s*([，。！？；：、）》】])", r"\1\2", ln)
            ln = re.sub(r"([（《【])\s*([\u4e00-\u9fa5A-Za-z0-9])", r"\1\2", ln)
            ln = re.sub(r"([：:])\s+([\u4e00-\u9fa5])", r"\1\2", ln)
            out_lines.append(ln)
        return "\n".join(out_lines)

    @staticmethod
    def preprocess_for_ocr(qimg: QImage) -> Tuple[Image.Image, int, float]:
        """
        对输入 QImage 进行 OCR 友好型预处理：
        1. 若图像过小（宽 < 260 或 高 < 90），按 2x~3x 双三次插值放大；
        2. 采样四角像素主背景色，在四周扩展 36px 均匀留白，防止紧贴边缘的字符或符号被漏检。
        返回 (padded_pil_img, pad_px, scale_factor)
        """
        from PIL import ImageOps

        pil_img = qimage_to_pil(qimg).convert("RGB")
        w, h = pil_img.size
        scale = 1.0
        if w < 130 or h < 45:
            scale = 3.0
        elif w < 260 or h < 90:
            scale = 2.0

        if scale > 1.0:
            resample_mode = getattr(getattr(Image, "Resampling", Image), "BICUBIC", Image.BICUBIC)
            pil_img = pil_img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), resample_mode)

        # 采样四角颜色均值作为留白背景色，保证边缘对比度自然连续
        sw, sh = pil_img.size
        corners = [
            pil_img.getpixel((0, 0)),
            pil_img.getpixel((sw - 1, 0)),
            pil_img.getpixel((0, sh - 1)),
            pil_img.getpixel((sw - 1, sh - 1)),
        ]
        bg_color = tuple(int(sum(c[i] for c in corners) / 4) for i in range(3))
        pad = 36
        padded = ImageOps.expand(pil_img, border=pad, fill=bg_color)
        return padded, pad, scale

    @staticmethod
    def recognize_with_layout_rapidocr(qimg: QImage) -> Tuple[str, List[Dict]]:
        """
        使用进程内 RapidOCR (PP-OCRv4 ONNX) 提取高精度文本、符号及精确行/词坐标框。
        返回 (full_text, blocks)，若未安装或未识别到则返回 ("", [])。
        """
        if qimg.isNull() or qimg.width() <= 0 or qimg.height() <= 0:
            return "", []
        ocr_engine = PixOcrEngine._get_rapid_ocr()
        if ocr_engine is None:
            return "", []

        orig_w, orig_h = qimg.width(), qimg.height()
        try:
            padded_pil, pad, scale = PixOcrEngine.preprocess_for_ocr(qimg)
            img_np = np.array(padded_pil)
            res, _ = ocr_engine(img_np)
            if not res:
                return "", []

            def _map_rect(rx1: float, ry1: float, rx2: float, ry2: float) -> QRect:
                ox1 = max(0, min(orig_w - 1, int(round((rx1 - pad) / scale))))
                oy1 = max(0, min(orig_h - 1, int(round((ry1 - pad) / scale))))
                ox2 = max(ox1 + 1, min(orig_w, int(round((rx2 - pad) / scale))))
                oy2 = max(oy1 + 1, min(orig_h, int(round((ry2 - pad) / scale))))
                return QRect(ox1, oy1, ox2 - ox1, oy2 - oy1)

            raw_items: List[Dict] = []
            for item in res:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                box, txt = item[0], str(item[1] or "").strip()
                if not txt:
                    continue
                txt = PixOcrEngine.normalize_ocr_symbols(txt)
                if not txt:
                    continue
                xs = [ float(pt[0]) for pt in box ]
                ys = [ float(pt[1]) for pt in box ]
                rc = _map_rect(min(xs), min(ys), max(xs), max(ys))
                raw_items.append({"text": txt, "rect": rc})

            if not raw_items:
                return "", []

            # 按视觉行 (Y 中心高度重叠度) 进行行聚类，并在同行内按 X 从左到右排序
            raw_items.sort(key=lambda it: it["rect"].y() + it["rect"].height() * 0.5)
            row_groups: List[List[Dict]] = []
            for it in raw_items:
                cy = it["rect"].y() + it["rect"].height() * 0.5
                h = max(1, it["rect"].height())
                placed = False
                for grp in row_groups:
                    grp_cy = sum(g["rect"].y() + g["rect"].height() * 0.5 for g in grp) / len(grp)
                    grp_h = sum(max(1, g["rect"].height()) for g in grp) / len(grp)
                    if abs(cy - grp_cy) <= max(8.0, min(h, grp_h) * 0.58):
                        grp.append(it)
                        placed = True
                        break
                if not placed:
                    row_groups.append([it])

            blocks: List[Dict] = []
            full_lines: List[str] = []
            for grp in row_groups:
                grp.sort(key=lambda g: g["rect"].x())
                min_x = min(g["rect"].x() for g in grp)
                min_y = min(g["rect"].y() for g in grp)
                max_r = max(g["rect"].x() + g["rect"].width() for g in grp)
                max_b = max(g["rect"].y() + g["rect"].height() for g in grp)
                avg_h = sum(max(1, g["rect"].height()) for g in grp) / len(grp)

                joined_parts = [grp[0]["text"]]
                for prev_g, cur_g in zip(grp, grp[1:]):
                    gap = cur_g["rect"].x() - (prev_g["rect"].x() + prev_g["rect"].width())
                    if gap > max(22.0, avg_h * 1.4):
                        joined_parts.append("   " + cur_g["text"])
                    else:
                        joined_parts.append(" " + cur_g["text"])
                line_txt = PixOcrEngine.normalize_ocr_symbols("".join(joined_parts))
                full_lines.append(line_txt)
                blocks.append(
                    {
                        "text": line_txt,
                        "rect": QRect(min_x, min_y, max(1, max_r - min_x), max(1, max_b - min_y)),
                        "words": [{"text": g["text"], "rect": g["rect"]} for g in grp],
                    }
                )

            return "\n".join(full_lines), blocks
        except Exception:
            return "", []

    @staticmethod
    def recognize_qimage(qimg: QImage) -> str:
        if qimg.isNull() or qimg.width() <= 0 or qimg.height() <= 0:
            return ""

        # 通道 1: 优先使用进程内高精度 RapidOCR (PP-OCRv4 ONNX)，对代码符号、标点、中英混排识别率最高
        rapid_txt, _ = PixOcrEngine.recognize_with_layout_rapidocr(qimg)
        if rapid_txt.strip():
            return rapid_txt.strip()

        # 通道 2: 回退至 Windows 原生 WinRT OcrEngine
        tmp_file = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp_path = tmp_file.name
        tmp_file.close()

        try:
            padded_pil, _, _ = PixOcrEngine.preprocess_for_ocr(qimg)
            padded_pil.save(tmp_path, "PNG")
            ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]

function Await($WinRtTask, $ResultType) {{
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{tmp_path}')) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$result = $null
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -ne $engine) {{
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
}}
if ($null -eq $result -or $result.Lines.Count -eq 0) {{
    foreach ($tag in @('zh-Hans-CN', 'en-US')) {{
        try {{
            $lang = New-Object Windows.Globalization.Language($tag)
            if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {{
                $eng2 = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
                if ($null -ne $eng2) {{
                    $res2 = Await ($eng2.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                    if ($null -ne $res2 -and $res2.Lines.Count -gt 0) {{
                        $result = $res2
                        break
                    }}
                }}
            }}
        }} catch {{}}
    }}
}}
if ($null -ne $result) {{
    foreach ($line in $result.Lines) {{
        Write-Output $line.Text
    }}
}}
$stream.Dispose()
"""
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
            text = PixOcrEngine.normalize_ocr_symbols((proc.stdout or "").strip())
            if not text:
                return PixOcrEngine.EMPTY_HINT
            return text
        except Exception as e:
            return f"（离线 OCR 识别异常: {e}）"
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

