"""纯数据离线 OCR 核心：不依赖 Qt、窗口或 pro_features。

输入像素字节和行跨度，输出文本及 (x, y, width, height) 普通整数坐标。
保留 RapidOCR / Windows OCR 回退、预处理、分行与符号修正行为。
"""
import json
import os
import re
import subprocess
import tempfile
import time
import traceback
from typing import Dict, List, Tuple

import numpy as np
from PIL import Image
from ocr_protocol import validate_pixels


def image_from_pixels(pixels: bytes, width: int, height: int, stride: int, pixel_format: str = "RGBA") -> Image.Image:
    """按真实行跨度读取像素；不把行尾填充当作图像，也不借用 Qt 内存。"""
    mode = validate_pixels(pixels, width, height, stride, pixel_format)
    return Image.frombytes(mode, (width, height), pixels, "raw", pixel_format, stride, 1)


def recognize(pixels: bytes, width: int, height: int, stride: int, pixel_format: str = "RGBA", language: str = "auto") -> Tuple[str, List[Dict]]:
    """可序列化的识别入口，返回值不包含 Qt 或 PIL 对象。"""
    image = image_from_pixels(pixels, width, height, stride, pixel_format)
    return OcrEngine.recognize_with_layout(image, language)


class OcrEngine:
    """
    离线 OCR 文字识别引擎
    调用 Windows 原生 WinRT Windows.Media.Ocr 引擎，无需联网即可识别中英文截图文本。
    针对小尺寸截图或紧贴边缘的单词截图（如 96×33 px 的 "MPower"），自动执行背景色留白扩边与双三次超分放大。
    """

    EMPTY_HINT = "（未检测到可识别的文字，请确保选区包含清晰文本）"
    RAPID_RETRY_SECONDS = 60
    _rapid_ocr_engine = None
    _rapid_ocr_failed = False
    _rapid_ocr_failed_at = None
    _warm = False

    @classmethod
    def _get_rapid_ocr(cls):
        """获取进程内单例 RapidOCR (PP-OCRv4 ONNX) 高精度离线识别引擎"""
        if cls._rapid_ocr_engine is not None:
            return cls._rapid_ocr_engine
        # 加载失败只在短时间内跳过，避免偶发的文件占用或内存不足让本进程永久退回 Windows OCR。
        if cls._rapid_ocr_failed and cls._rapid_ocr_failed_at is not None \
                and time.monotonic() - cls._rapid_ocr_failed_at < cls.RAPID_RETRY_SECONDS:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            cls._rapid_ocr_engine = RapidOCR()
            cls._rapid_ocr_failed = False
            cls._rapid_ocr_failed_at = None
            return cls._rapid_ocr_engine
        except Exception:
            traceback.print_exc()  # 工作进程的 stderr 会写入限长日志，便于排查。
            cls._rapid_ocr_failed = True
            cls._rapid_ocr_failed_at = time.monotonic()
            return None

    @classmethod
    def warmup(cls) -> bool:
        """提前加载 RapidOCR 并用极小白图推理一次，让首次真实识别不再等待模型初始化。"""
        engine = cls._get_rapid_ocr()
        if engine is None:
            return False
        if not cls._warm:
            engine(np.full((32, 32, 3), 255, dtype=np.uint8))
            cls._warm = True
        return True

    @classmethod
    def is_warm(cls) -> bool:
        return cls._rapid_ocr_engine is not None and cls._warm

    @staticmethod
    def is_error_or_empty_text(text: str) -> bool:
        s = (text or "").strip()
        if not s:
            return True
        return (
            s == OcrEngine.EMPTY_HINT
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
    def preprocess_for_ocr(image: Image.Image) -> Tuple[Image.Image, int, float]:
        """
        对输入 PIL.Image 进行 OCR 友好型预处理：
        1. 若图像过小（宽 < 260 或 高 < 90），按 2x~3x 双三次插值放大；
        2. 采样四角像素主背景色，在四周扩展 36px 均匀留白，防止紧贴边缘的字符或符号被漏检。
        返回 (padded_pil_img, pad_px, scale_factor)
        """
        from PIL import ImageOps

        pil_img = image.convert("RGB")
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
    def recognize_with_layout_rapidocr(image: Image.Image) -> Tuple[str, List[Dict]]:
        """
        使用进程内 RapidOCR (PP-OCRv4 ONNX) 提取高精度文本、符号及精确行/词坐标框。
        返回 (full_text, blocks)，若未安装或未识别到则返回 ("", [])。
        """
        if image.width <= 0 or image.height <= 0:
            return "", []
        ocr_engine = OcrEngine._get_rapid_ocr()
        if ocr_engine is None:
            return "", []

        orig_w, orig_h = image.size
        try:
            padded_pil, pad, scale = OcrEngine.preprocess_for_ocr(image)
            img_np = np.array(padded_pil)
            res, _ = ocr_engine(img_np)
            OcrEngine._warm = True  # 真实推理同样完成了首次初始化，后续预热可直接跳过。
            if not res:
                return "", []

            def _map_rect(rx1: float, ry1: float, rx2: float, ry2: float) -> Tuple[int, int, int, int]:
                ox1 = max(0, min(orig_w - 1, int(round((rx1 - pad) / scale))))
                oy1 = max(0, min(orig_h - 1, int(round((ry1 - pad) / scale))))
                ox2 = max(ox1 + 1, min(orig_w, int(round((rx2 - pad) / scale))))
                oy2 = max(oy1 + 1, min(orig_h, int(round((ry2 - pad) / scale))))
                return (ox1, oy1, ox2 - ox1, oy2 - oy1)

            raw_items: List[Dict] = []
            for item in res:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                box, txt = item[0], str(item[1] or "").strip()
                if not txt:
                    continue
                txt = OcrEngine.normalize_ocr_symbols(txt)
                if not txt:
                    continue
                xs = [ float(pt[0]) for pt in box ]
                ys = [ float(pt[1]) for pt in box ]
                rc = _map_rect(min(xs), min(ys), max(xs), max(ys))
                raw_items.append({"text": txt, "rect": rc})

            if not raw_items:
                return "", []

            # 按视觉行 (Y 中心高度重叠度) 进行行聚类，并在同行内按 X 从左到右排序
            raw_items.sort(key=lambda it: it["rect"][1] + it["rect"][3] * 0.5)
            row_groups: List[List[Dict]] = []
            for it in raw_items:
                cy = it["rect"][1] + it["rect"][3] * 0.5
                h = max(1, it["rect"][3])
                placed = False
                for grp in row_groups:
                    grp_cy = sum(g["rect"][1] + g["rect"][3] * 0.5 for g in grp) / len(grp)
                    grp_h = sum(max(1, g["rect"][3]) for g in grp) / len(grp)
                    if abs(cy - grp_cy) <= max(8.0, min(h, grp_h) * 0.58):
                        grp.append(it)
                        placed = True
                        break
                if not placed:
                    row_groups.append([it])

            blocks: List[Dict] = []
            full_lines: List[str] = []
            for grp in row_groups:
                grp.sort(key=lambda g: g["rect"][0])
                min_x = min(g["rect"][0] for g in grp)
                min_y = min(g["rect"][1] for g in grp)
                max_r = max(g["rect"][0] + g["rect"][2] for g in grp)
                max_b = max(g["rect"][1] + g["rect"][3] for g in grp)
                avg_h = sum(max(1, g["rect"][3]) for g in grp) / len(grp)

                joined_parts = [grp[0]["text"]]
                for prev_g, cur_g in zip(grp, grp[1:]):
                    gap = cur_g["rect"][0] - (prev_g["rect"][0] + prev_g["rect"][2])
                    if gap > max(22.0, avg_h * 1.4):
                        joined_parts.append("   " + cur_g["text"])
                    else:
                        joined_parts.append(" " + cur_g["text"])
                line_txt = OcrEngine.normalize_ocr_symbols("".join(joined_parts))
                full_lines.append(line_txt)
                blocks.append(
                    {
                        "text": line_txt,
                        "rect": (min_x, min_y, max(1, max_r - min_x), max(1, max_b - min_y)),
                        "words": [{"text": g["text"], "rect": g["rect"]} for g in grp],
                    }
                )

            return "\n".join(full_lines), blocks
        except Exception:
            traceback.print_exc()  # 仍按原逻辑回退，但把原因留给工作进程日志。
            return "", []

    @staticmethod
    def recognize_image_text(image: Image.Image) -> str:
        if image.width <= 0 or image.height <= 0:
            return ""

        # 通道 1: 优先使用进程内高精度 RapidOCR (PP-OCRv4 ONNX)，对代码符号、标点、中英混排识别率最高
        rapid_txt, _ = OcrEngine.recognize_with_layout_rapidocr(image)
        if rapid_txt.strip():
            return rapid_txt.strip()

        # 通道 2: 回退至 Windows 原生 WinRT OcrEngine
        tmp_file = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp_path = tmp_file.name
        tmp_file.close()

        try:
            padded_pil, _, _ = OcrEngine.preprocess_for_ocr(image)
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

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{tmp_path.replace(chr(39), chr(39) * 2)}')) ([Windows.Storage.StorageFile])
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
            text = OcrEngine.normalize_ocr_symbols((proc.stdout or "").strip())
            if not text:
                return OcrEngine.EMPTY_HINT
            return text
        except Exception as e:
            return f"（离线 OCR 识别异常: {e}）"
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass


    @staticmethod
    def recognize_with_layout(image: Image.Image, lang_tag: str = "auto") -> Tuple[str, List[Dict]]:
        """
        提取文本及每行/每个词块的精确坐标框:
        1. 优先调用进程内 RapidOCR (PP-OCRv4 ONNX) 深度学习模型：精准保留中英混排、代码符号（->、<Config_Key>、!=、$、%）、数字与标点；
        2. 当指定了特殊小语种或 RapidOCR 未检出时，回退至 Windows WinRT OcrEngine。
        返回 (full_text, blocks)
        其中每个 block 为: {"text": str, "rect": (x, y, w, h), "words": [{"text": str, "rect": (x, y, w, h)}]}
        """
        if image.width <= 0 or image.height <= 0:
            return "", []

        # 通道 1: 针对 auto / 中英文场景，优先调用高精度 RapidOCR 深度学习引擎（彻底解决符号吞字、横杠变“一”、竖线变“《”与乱拆行）
        if lang_tag in ("auto", "zh-Hans-CN", "zh-Hans-fast", "en-US"):
            rapid_text, rapid_blocks = OcrEngine.recognize_with_layout_rapidocr(image)
            if rapid_text and rapid_blocks:
                return rapid_text, rapid_blocks

        orig_w, orig_h = image.size
        tmp_file = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp_path = tmp_file.name
        tmp_file.close()

        actual_lang = "zh-Hans-CN" if lang_tag == "zh-Hans-fast" else lang_tag

        try:
            padded_pil, pad, scale = OcrEngine.preprocess_for_ocr(image)
            padded_pil.save(tmp_path, "PNG")
            lang_init_ps = (
                "$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()"
                if actual_lang == "auto"
                else f"$langObj = New-Object Windows.Globalization.Language('{actual_lang.replace(chr(39), chr(39) * 2)}'); $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)"
            )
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

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{tmp_path.replace(chr(39), chr(39) * 2)}')) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

{lang_init_ps}
if ($null -eq $engine) {{
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}}
$result = $null
if ($null -ne $engine) {{
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
}}
if ($null -eq $result -or $result.Lines.Count -eq 0) {{
    foreach ($tag in @('zh-Hans-CN', 'en-US')) {{
        try {{
            $lang2 = New-Object Windows.Globalization.Language($tag)
            if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang2)) {{
                $eng2 = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang2)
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
$linesOut = @()
if ($null -ne $result) {{
    foreach ($line in $result.Lines) {{
        $wordsOut = @()
        $minX = 999999; $minY = 999999; $maxX = 0; $maxY = 0
        foreach ($w in $line.Words) {{
            $r = $w.BoundingRect
            if ($r.X -lt $minX) {{ $minX = $r.X }}
            if ($r.Y -lt $minY) {{ $minY = $r.Y }}
            if (($r.X + $r.Width) -gt $maxX) {{ $maxX = $r.X + $r.Width }}
            if (($r.Y + $r.Height) -gt $maxY) {{ $maxY = $r.Y + $r.Height }}
            $wordsOut += @{{
                t = $w.Text
                x = [int]$r.X
                y = [int]$r.Y
                w = [int]$r.Width
                h = [int]$r.Height
            }}
        }}
        $cleanText = ($line.Text -replace '([\\u4e00-\\u9fa5])\\s+([\\u4e00-\\u9fa5])', '$1$2' -replace '([\\u4e00-\\u9fa5])\\s+([\\u4e00-\\u9fa5])', '$1$2')
        $linesOut += @{{
            text = $cleanText
            x = [int]$minX
            y = [int]$minY
            w = [int]([Math]::Max(1, $maxX - $minX))
            h = [int]([Math]::Max(1, $maxY - $minY))
            words = $wordsOut
        }}
    }}
}}
$stream.Dispose()
ConvertTo-Json -InputObject $linesOut -Depth 4 -Compress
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
            raw_json = (proc.stdout or "").strip()
            blocks: List[Dict] = []
            full_lines: List[str] = []

            def _map_rect(rx: int, ry: int, rw: int, rh: int) -> Tuple[int, int, int, int]:
                ox1 = max(0, min(orig_w - 1, int(round((rx - pad) / scale))))
                oy1 = max(0, min(orig_h - 1, int(round((ry - pad) / scale))))
                ox2 = max(ox1 + 1, min(orig_w, int(round((rx + rw - pad) / scale))))
                oy2 = max(oy1 + 1, min(orig_h, int(round((ry + rh - pad) / scale))))
                return (ox1, oy1, ox2 - ox1, oy2 - oy1)

            if raw_json:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                if isinstance(parsed, list):
                    for item in parsed:
                        txt = OcrEngine.normalize_ocr_symbols(str(item.get("text", "")).strip())
                        if not txt:
                            continue
                        full_lines.append(txt)
                        words_list = []
                        for w_item in item.get("words", []) or []:
                            words_list.append(
                                {
                                    "text": str(w_item.get("t", "")),
                                    "rect": _map_rect(
                                        int(w_item.get("x", 0)),
                                        int(w_item.get("y", 0)),
                                        int(w_item.get("w", 10)),
                                        int(w_item.get("h", 10)),
                                    ),
                                }
                            )
                        blocks.append(
                            {
                                "text": txt,
                                "rect": _map_rect(
                                    int(item.get("x", 0)),
                                    int(item.get("y", 0)),
                                    int(item.get("w", 20)),
                                    int(item.get("h", 16)),
                                ),
                                "words": words_list,
                            }
                        )
            return "\n".join(full_lines), blocks
        except Exception:
            traceback.print_exc()  # 仍按原逻辑回退，但把原因留给工作进程日志。
            return "", []
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

