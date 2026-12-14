# -*- coding: utf-8 -*-
"""
LumiPin 文件搜索与拼音匹配引擎。
提供 SQLite 索引、查询语法、排序、收藏、计算器和网页搜索。
"""

from __future__ import annotations

from contextlib import contextmanager

import ast
import fnmatch
import logging
import math
import operator
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import calendar
import datetime
import re


class PathLookup(dict):
    """只读快照保留原始路径，查找时忽略 Windows 路径大小写。"""
    def __init__(self, values=()):
        super().__init__(values)
        self.keys_by_identity = {os.path.normcase(k): k for k in self.keys()}

    def get(self, key, default=None):
        return super().get(self.keys_by_identity.get(os.path.normcase(key), key), default)

    def __contains__(self, key):
        return os.path.normcase(key) in self.keys_by_identity


class PathIdentitySet(set):
    def __init__(self, values=()):
        super().__init__(os.path.normcase(v) for v in values)

    def add(self, value):
        super().add(os.path.normcase(value))

    def __contains__(self, value):
        return super().__contains__(os.path.normcase(value))


@contextmanager
def index_connection(*args, **kwargs):
    """提交事务后显式关闭连接，避免 Windows 文件句柄滞留。"""
    conn = sqlite3.connect(*args, **kwargs)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def is_utf8_encodable(text: str) -> bool:
    """SQLite 绑定参数必须是合法 UTF-8；含孤立代理（lone surrogate）的文件名无法写入，需在入库前跳过。"""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


try:
    from pypinyin import Style, lazy_pinyin
    HAS_PYPINYIN = True
except ImportError:
    HAS_PYPINYIN = False


class ResultCategory(str, Enum):
    """搜索结果与推荐分类"""
    PINNED = "已置顶"
    OPENED_FOLDER = "当前打开的文件夹"
    RECENT = "最近推荐"
    FILTER_HINT = "搜索语法与过滤器"
    APPLICATION = "应用程序"
    CALCULATOR = "计算器"
    COMMAND = "系统与快捷命令"
    WEB_SEARCH = "网页搜索"
    FOLDER = "文件夹"
    FILE = "文件"


def format_file_size(size_bytes: int) -> str:
    """将字节数格式化为易读的 B / KB / MB / GB 字符串（1024 进制）"""
    if size_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(size_bytes)
    for unit in units:
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}".replace(".0 ", " ")
        val /= 1024.0
    return f"{size_bytes} B"


def format_mtime(mtime: float) -> str:
    """将时间戳格式化为 风格的简短日期（今日显示 HH:MM，今年显示 MM-DD，往年显示 YYYY-MM-DD）"""
    if mtime <= 0:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(mtime)
        now = datetime.datetime.now()
        if dt.date() == now.date():
            return f"今天 {dt.strftime('%H:%M')}"
        if dt.date() == (now.date() - datetime.timedelta(days=1)):
            return f"昨天 {dt.strftime('%H:%M')}"
        if dt.year == now.year:
            return dt.strftime("%m-%d %H:%M")
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def format_segmented_path(full_path: str, max_segments: int = 5) -> str:
    """
    将文件路径转换为分段面包屑路径（如 C: › 工作区 › 素材）
    """
    if not full_path or "://" in full_path:
        return full_path
    norm = os.path.normpath(full_path)
    parent = os.path.dirname(norm)
    if not parent or parent == norm:
        return norm
    parts = [p for p in parent.replace("/", "\\").split("\\") if p]
    if not parts:
        return parent
    if len(parts) > max_segments:
        parts = [parts[0], "…"] + parts[-(max_segments - 2):]
    return " › ".join(parts)


@dataclass
class SearchResultItem:
    """
    搜索结果数据与展示条目
    """
    title: str
    subtitle: str
    path: str
    category: ResultCategory
    score: float = 0.0
    matched_indices: List[int] = field(default_factory=list)
    action_type: str = "open_path"  # open_path | switch_folder | copy_text | open_url | run_cmd | fill_query
    extra_data: str = ""
    use_count: int = 0
    is_dir: bool = False
    size: int = 0
    mtime: float = 0.0
    is_pinned: bool = False
    highlight_keyword: str = ""
    file_pending: bool = False



class PinyinFuzzyMatcher:
    """
    拼音与模糊匹配规则
    支持：
    1. 大小写不敏感的精确匹配、前缀匹配、子串匹配
    2. 驼峰/首字母缩写跳字匹配（CamelCase / Acronym Fuzzy Match）
    3. 中文全拼（Full Pinyin）与拼音首字母简拼（Pinyin Initials）匹配与高亮索引映射
    """

    # 内置高频汉字首字母兜底表（当未安装 pypinyin 时依然可支持常见汉字首字母匹配）
    _FALLBACK_INITIALS: Dict[str, str] = {
        "微": "w", "信": "x", "丁": "d", "钉": "d", "飞": "f", "书": "s",
        "网": "w", "易": "y", "云": "y", "音": "y", "乐": "l", "腾": "t",
        "讯": "x", "会": "h", "议": "y", "百": "b", "度": "d", "盘": "p",
        "阿": "a", "里": "l", "夸": "k", "克": "k", "谷": "g", "歌": "g",
        "浏": "l", "览": "l", "器": "q", "记": "j", "事": "s", "本": "b",
        "计": "j", "算": "s", "画": "h", "图": "t", "截": "j", "工": "g",
        "具": "j", "控": "k", "制": "z", "面": "m", "板": "b", "任": "r",
        "务": "w", "管": "g", "理": "l", "资": "z", "源": "y", "设": "s",
        "置": "z", "终": "z", "端": "d", "命": "m", "令": "l", "提": "t",
        "示": "s", "符": "f", "文": "w", "档": "d", "下": "x", "载": "z",
        "桌": "z", "图": "t", "片": "p", "视": "s", "频": "p", "项": "x",
        "目": "m", "工": "g", "作": "z", "辅": "f", "助": "z", "测": "c",
        "试": "s", "脚": "j", "本": "b", "游": "y", "戏": "x", "引": "y",
        "擎": "q", "手": "s", "册": "c", "规": "g", "范": "f", "拆": "c",
        "解": "j", "分": "f", "析": "x", "复": "f", "刻": "k",
    }

    @classmethod
    def extract_pinyin_keys(cls, text: str) -> Tuple[str, str, List[Tuple[int, str, str]]]:
        """
        将输入文件名/标题转化为：
        - full_pinyin: 全拼拼接小写字符串
        - initials: 拼音首字母拼接小写字符串
        - char_tokens: [(原字符索引, 单字全拼, 首字母), ...]
        """
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in text)
        if not has_cjk:
            lower = text.lower()
            tokens = [(i, ch, ch) for i, ch in enumerate(lower)]
            return lower, lower, tokens

        tokens: List[Tuple[int, str, str]] = []
        if HAS_PYPINYIN:
            full_list = lazy_pinyin(text, style=Style.NORMAL, errors="default")
            init_list = lazy_pinyin(text, style=Style.FIRST_LETTER, errors="default")
            idx = 0
            # 逐字符对齐以保留原字符索引，确保 UI 高亮位置精准
            for i, ch in enumerate(text):
                if "\u4e00" <= ch <= "\u9fff":
                    py = lazy_pinyin(ch, style=Style.NORMAL)
                    full_py = py[0].lower() if py else ch.lower()
                    init_py = full_py[0] if full_py else ch.lower()
                    tokens.append((i, full_py, init_py))
                else:
                    c_low = ch.lower()
                    tokens.append((i, c_low, c_low))
        else:
            for i, ch in enumerate(text):
                if "\u4e00" <= ch <= "\u9fff":
                    init_py = cls._FALLBACK_INITIALS.get(ch, ch.lower())
                    tokens.append((i, init_py, init_py))
                else:
                    c_low = ch.lower()
                    tokens.append((i, c_low, c_low))

        full_str = "".join(t[1] for t in tokens)
        init_str = "".join(t[2] for t in tokens)
        return full_str, init_str, tokens

    @classmethod
    def score_match(
        cls,
        query: str,
        target: str,
        target_full_pinyin: str = "",
        target_initials: str = "",
    ) -> Tuple[float, List[int]]:
        """
        计算匹配得分与高亮字符下标：
        返回值：(score, matched_char_indices)
        score <= 0 表示未命中。
        """
        q = query.strip().lower()
        if not q or not target:
            return 0.0, []

        t_lower = target.lower()
        n_q = len(q)
        n_t = len(t_lower)

        # 1. 完全相等匹配 (Exact Match)
        if q == t_lower:
            return 200.0, list(range(n_t))

        # 2. 原文前缀匹配 (Prefix Match)
        if t_lower.startswith(q):
            length_bonus = max(0.0, 25.0 - (n_t - n_q) * 0.5)
            return 150.0 + length_bonus, list(range(n_q))

        # 3. 单词边界前缀匹配 (Word Boundary Match, 如 "st" 命中 "Sublime Text" 的 Text 或 Sublime)
        pos = t_lower.find(q)
        if pos != -1:
            is_boundary = pos == 0 or not t_lower[pos - 1].isalnum()
            base_score = 130.0 if is_boundary else 105.0
            pos_penalty = min(25.0, pos * 1.2)
            length_penalty = min(15.0, (n_t - n_q) * 0.3)
            return (
                base_score - pos_penalty - length_penalty,
                list(range(pos, pos + n_q)),
            )

        # 4. 拼音首字母简拼匹配 (如 "wx" 命中 "微信", "jsb" 命中 "记事本")
        if not target_initials or not target_full_pinyin:
            target_full_pinyin, target_initials, _ = cls.extract_pinyin_keys(target)

        if target_initials and len(target_initials) == n_t:
            init_pos = target_initials.find(q)
            if init_pos != -1:
                base_score = 128.0 if init_pos == 0 else 108.0
                pos_penalty = min(20.0, init_pos * 1.5)
                return (
                    base_score - pos_penalty,
                    list(range(init_pos, init_pos + n_q)),
                )

        # 5. 中文全拼/混拼前缀与子串匹配 (如 "weixin" 命中 "微信", "jishiben" 命中 "记事本")
        if target_full_pinyin and target_full_pinyin != t_lower:
            full_pos = target_full_pinyin.find(q)
            if full_pos != -1:
                # 映射回原字符串的字符索引
                _, _, tokens = cls.extract_pinyin_keys(target)
                matched_chars: List[int] = []
                cur = 0
                q_end = full_pos + n_q
                for char_idx, py_str, _ in tokens:
                    next_cur = cur + len(py_str)
                    if next_cur > full_pos and cur < q_end:
                        matched_chars.append(char_idx)
                    cur = next_cur
                base_score = 122.0 if full_pos == 0 else 98.0
                return base_score - min(18.0, full_pos * 0.8), matched_chars

        # 6. 跳字模糊匹配 / 驼峰与首字母子序列匹配 (Subsequence / Fuzzy Match)
        matched_indices: List[int] = []
        t_idx = 0
        consecutive_bonus = 0.0
        boundary_bonus = 0.0
        prev_match = -2

        for q_ch in q:
            found = -1
            # 第一遍：优先寻找单词边界或驼峰大写处的匹配字符（如 FileAppPlugin 中的 F, A, P）
            for scan_idx in range(t_idx, n_t):
                is_char_match = t_lower[scan_idx] == q_ch or (
                    target_initials
                    and len(target_initials) == n_t
                    and target_initials[scan_idx] == q_ch
                )
                if is_char_match:
                    is_boundary = (
                        scan_idx == 0
                        or not target[scan_idx - 1].isalnum()
                        or (target[scan_idx].isupper() and not target[scan_idx - 1].isupper())
                    )
                    if is_boundary:
                        found = scan_idx
                        break
            # 第二遍：若无边界/驼峰匹配，则回退到常规顺序匹配
            if found == -1:
                for scan_idx in range(t_idx, n_t):
                    if t_lower[scan_idx] == q_ch or (
                        target_initials
                        and len(target_initials) == n_t
                        and target_initials[scan_idx] == q_ch
                    ):
                        found = scan_idx
                        break
            if found == -1:
                return 0.0, []

            matched_indices.append(found)
            if found == prev_match + 1:
                consecutive_bonus += 6.0
            if found == 0 or not target[found - 1].isalnum() or (
                target[found].isupper() and not target[found - 1].isupper()
            ):
                boundary_bonus += 7.0
            prev_match = found
            t_idx = found + 1

        span = matched_indices[-1] - matched_indices[0] + 1
        compactness = n_q / max(1, span)
        fuzzy_score = (
            65.0
            + consecutive_bonus
            + boundary_bonus
            + compactness * 18.0
            - matched_indices[0] * 1.2
        )
        return max(10.0, fuzzy_score), matched_indices


class SafeMathEvaluator:
    """
    受限数学表达式求值器。
    使用 AST 安全解析算术表达式与常用数学函数，杜绝 eval 注入风险。
    """

    _ALLOWED_OPS = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
        ast.Pow: operator.pow,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos,
        ast.BitXor: operator.pow,  # 在计算器中允许 ^ 表示乘方
    }

    _ALLOWED_FUNCS = {
        "sin": math.sin,
        "cos": math.cos,
        "tan": math.tan,
        "sqrt": math.sqrt,
        "log": math.log,
        "log10": math.log10,
        "abs": abs,
        "round": round,
        "ceil": math.ceil,
        "floor": math.floor,
        "pow": pow,
    }

    _ALLOWED_CONSTS = {
        "pi": math.pi,
        "e": math.e,
    }

    @classmethod
    def try_evaluate(cls, query: str) -> Optional[SearchResultItem]:
        expr = query.strip()
        if expr.startswith("="):
            expr = expr[1:].strip()
        if not expr or len(expr) > 120:
            return None

        # 至少包含一个运算符或函数调用，或者以 '=' 开头，才视为数学表达式
        has_op_or_func = any(op in expr for op in ("+", "-", "*", "/", "%", "^", "(", ")")) or query.strip().startswith("=")
        if not has_op_or_func:
            return None

        # 排除普通文件路径（如 C:\... 或 D:/...）
        if ":" in expr or "\\" in expr:
            return None

        try:
            normalized_expr = expr.replace("^", "**")
            tree = ast.parse(normalized_expr, mode="eval")
            val = cls._eval_node(tree.body)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                if math.isnan(val) or math.isinf(val):
                    return None
                if isinstance(val, float) and val.is_integer():
                    formatted = str(int(val))
                elif isinstance(val, float):
                    formatted = f"{val:.8g}"
                else:
                    formatted = str(val)

                # 若只是单纯的数字输入且没有 '=' 前缀，不弹计算器卡片
                if formatted == expr and not query.strip().startswith("="):
                    return None

                return SearchResultItem(
                    title=f"{expr} = {formatted}",
                    subtitle="按 Enter 复制计算结果到剪贴板 (内置安全数学引擎)",
                    path=formatted,
                    category=ResultCategory.CALCULATOR,
                    score=260.0,
                    action_type="copy_text",
                    extra_data=formatted,
                )
        except Exception:
            return None
        return None

    @classmethod
    def _eval_node(cls, node: ast.AST) -> float:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id.lower() in cls._ALLOWED_CONSTS:
            return float(cls._ALLOWED_CONSTS[node.id.lower()])
        if isinstance(node, ast.UnaryOp) and type(node.op) in cls._ALLOWED_OPS:
            return cls._ALLOWED_OPS[type(node.op)](cls._eval_node(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in cls._ALLOWED_OPS:
            left = cls._eval_node(node.left)
            right = cls._eval_node(node.right)
            if isinstance(node.op, (ast.Pow, ast.BitXor)) and abs(right) > 1000:
                raise ValueError("Exponent too large")
            return cls._ALLOWED_OPS[type(node.op)](left, right)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn_name = node.func.id.lower()
            if fn_name in cls._ALLOWED_FUNCS:
                args = [cls._eval_node(arg) for arg in node.args]
                return float(cls._ALLOWED_FUNCS[fn_name](*args))
        raise ValueError("Unsupported syntax")


@dataclass
class IndexEntry:
    """内存与 SQLite 持久化的高速索引条目"""
    name: str
    name_lower: str
    full_pinyin: str
    initials: str
    path: str
    parent_dir: str
    is_dir: bool
    is_app: bool
    mtime: float
    size: int = 0


@dataclass
class ParsedSearchQuery:
    r"""
    高级搜索语法解析结果：
    - keywords: 普通模糊/拼音搜索词（AND 关系）
    - exact_phrases: 双引号精确短语（AND 关系，大小写不敏感子串）
    - exclude_keywords: 排除关键词或短语（-word / -"phrase"）
    - include_exts: 包含扩展名集合（ext:pdf;docx 或 *.pdf，多项之间为 OR 关系）
    - exclude_exts: 排除扩展名集合（-ext:tmp 或 -*.bak）
    - date_ranges: 修改时间闭区间列表 [(min_ts, max_ts), ...]（AND 关系）
    - size_ranges: 文件大小闭区间列表 [(min_bytes, max_bytes), ...]（AND 关系，仅限文件）
    - path_fragments: 以 \ 或 / 结尾的目录路径过滤片段（如 windows\ 或 工作\客户\）
    - folders_only: 是否仅搜索文件夹（folder:）
    - files_only: 是否仅搜索文件（file: 或含 size: 过滤时）
    - apps_only: 是否仅搜索应用程序（app:）
    - at_prefix: 若末尾输入 @xxx，用于弹出 过滤器快捷补全提示
    """
    raw_query: str = ""
    keywords: List[str] = field(default_factory=list)
    exact_phrases: List[str] = field(default_factory=list)
    exclude_keywords: List[str] = field(default_factory=list)
    include_exts: set = field(default_factory=set)
    exclude_exts: set = field(default_factory=set)
    date_ranges: List[Tuple[Optional[float], Optional[float]]] = field(default_factory=list)
    size_ranges: List[Tuple[Optional[int], Optional[int]]] = field(default_factory=list)
    path_fragments: List[str] = field(default_factory=list)
    folders_only: bool = False
    files_only: bool = False
    apps_only: bool = False
    at_prefix: Optional[str] = None

    @property
    def has_advanced_filters(self) -> bool:
        return bool(
            self.exact_phrases
            or self.exclude_keywords
            or self.include_exts
            or self.exclude_exts
            or self.date_ranges
            or self.size_ranges
            or self.path_fragments
            or self.folders_only
            or self.files_only
            or self.apps_only
        )


class AdvancedQueryParser:
    r"""
    高级搜索语法解析器
    支持：
    1. 扩展名与类型过滤器：ext:pdf;docx、*.pdf、-ext:tmp、-*.bak、doc:/pic:/video:/audio:/code:/folder:/file:/app:
    2. 修改日期过滤：date:today / yesterday / week / month / year / YYYY / YYYY-MM / YYYY-MM-DD / 区间 .. / > >= < <=
    3. 文件大小过滤：size:>10mb / size:<=500kb / size:10mb..1gb（缺省单位默认 MB，1024 进制，自动限定为文件）
    4. 双引号精确短语："annual report"（未闭合引号自动延伸到末尾）与排除项 -keyword / -"phrase"
    5. 目录路径过滤：以 \ 或 / 结尾的词元（如 windows\ 或 工作\客户\）匹配父目录路径片段
    6. 兼容中文全角冒号 `：` 与英文半角冒号 `:`
    7. `@` 过滤器快捷指令提示（@doc / @pic / @video / @audio / @code / @folder / @today / @week / @large）
    """

    CATEGORY_EXT_PRESETS: Dict[str, Tuple[str, List[str]]] = {
        "doc": ("文档 (PDF/Word/Excel/PPT/MD/TXT)", ["pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "rtf", "csv"]),
        "pic": ("图片 (PNG/JPG/WEBP/SVG/GIF/PSD)", ["png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico", "psd", "tga"]),
        "video": ("视频 (MP4/MKV/MOV/AVI/WEBM)", ["mp4", "mkv", "mov", "avi", "webm", "flv", "wmv"]),
        "audio": ("音频 (MP3/WAV/FLAC/AAC/OGG)", ["mp3", "wav", "flac", "aac", "ogg", "m4a", "wma"]),
        "code": ("代码与配置 (PY/CS/JS/TS/JSON/YAML/SH)", ["py", "cs", "js", "ts", "tsx", "jsx", "json", "yaml", "yml", "xml", "html", "css", "cpp", "h", "rs", "go", "java", "sh", "bat", "ps1", "sql"]),
        "archive": ("压缩包 (ZIP/7Z/RAR/TAR/GZ)", ["zip", "7z", "rar", "tar", "gz", "bz2", "xz"]),
    }

    AT_FILTER_SUGGESTIONS: List[Tuple[str, str, str]] = [
        ("@doc", "仅搜索文档文件 (PDF / Office / Markdown / TXT)", "doc: "),
        ("@pic", "仅搜索图片资产 (PNG / JPG / SVG / WEBP / GIF)", "pic: "),
        ("@video", "仅搜索视频文件 (MP4 / MKV / MOV / AVI)", "video: "),
        ("@audio", "仅搜索音频文件 (MP3 / WAV / FLAC / OGG)", "audio: "),
        ("@code", "仅搜索代码与脚本文件 (PY / CS / TS / JSON / C++)", "code: "),
        ("@folder", "仅搜索文件夹目录 (folder:)", "folder: "),
        ("@app", "仅搜索应用程序与快捷方式 (app:)", "app: "),
        ("@today", "筛选今天修改过的文件 (date:today)", "date:today "),
        ("@week", "筛选最近 7 天修改的文件 (date:week)", "date:week "),
        ("@month", "筛选最近 30 天修改的文件 (date:month)", "date:month "),
        ("@large", "筛选大于 10 MB 的大文件 (size:>10mb)", "size:>10mb "),
    ]

    _SIZE_UNITS: Dict[str, int] = {
        "b": 1,
        "kb": 1024,
        "k": 1024,
        "mb": 1024 ** 2,
        "m": 1024 ** 2,
        "gb": 1024 ** 3,
        "g": 1024 ** 3,
        "tb": 1024 ** 4,
        "t": 1024 ** 4,
    }

    @classmethod
    def tokenize(cls, raw_query: str) -> List[Tuple[str, bool, bool]]:
        """
        将查询字符串切分为 [(token_text, is_quoted, is_negated), ...]
        支持 -"exact phrase"、"exact phrase"（含未闭合引号自动到末尾）以及普通空白分隔词。
        """
        tokens: List[Tuple[str, bool, bool]] = []
        i = 0
        n = len(raw_query)
        while i < n:
            while i < n and raw_query[i].isspace():
                i += 1
            if i >= n:
                break

            is_negated = False
            if raw_query[i] == "-" and (i + 1 < n) and not raw_query[i + 1].isspace():
                is_negated = True
                i += 1

            if i < n and raw_query[i] == '"':
                i += 1
                start = i
                while i < n and raw_query[i] != '"':
                    i += 1
                phrase = raw_query[start:i]
                if i < n and raw_query[i] == '"':
                    i += 1
                if phrase:
                    tokens.append((phrase, True, is_negated))
            else:
                start = i
                while i < n and not raw_query[i].isspace():
                    i += 1
                word = raw_query[start:i]
                if word:
                    tokens.append((word, False, is_negated))
        return tokens

    @classmethod
    def _parse_size_value(cls, val_str: str) -> Optional[int]:
        s = val_str.strip().lower()
        if not s:
            return None
        m = re.match(r"^(\d+(?:\.\d+)?)\s*([a-z]*)$", s)
        if not m:
            return None
        num = float(m.group(1))
        unit = m.group(2) or "mb"  # 规范：缺省单位默认按 MB 处理
        mult = cls._SIZE_UNITS.get(unit)
        if mult is None:
            return None
        return int(num * mult)

    @classmethod
    def _parse_size_expr(cls, expr: str) -> Optional[Tuple[Optional[int], Optional[int]]]:
        s = expr.strip().lower()
        if not s:
            return None
        if ".." in s:
            left, right = s.split("..", 1)
            min_v = cls._parse_size_value(left) if left.strip() else None
            max_v = cls._parse_size_value(right) if right.strip() else None
            if min_v is None and max_v is None:
                return None
            return (min_v, max_v)
        for op in (">=", "<=", ">", "<"):
            if s.startswith(op):
                v = cls._parse_size_value(s[len(op):])
                if v is None:
                    return None
                if op == ">":
                    return (v + 1, None)
                if op == ">=":
                    return (v, None)
                if op == "<":
                    return (0, max(0, v - 1))
                if op == "<=":
                    return (0, v)
        v = cls._parse_size_value(s)
        if v is not None:
            return (v, v)
        return None

    @classmethod
    def _parse_single_date_span(cls, text: str, now: Optional[datetime.datetime] = None) -> Optional[Tuple[float, float]]:
        """将单个日期字面量转换为 (start_ts, end_ts) 闭区间"""
        s = text.strip().lower()
        if not s:
            return None
        now_dt = now or datetime.datetime.now()
        today_start = datetime.datetime(now_dt.year, now_dt.month, now_dt.day, 0, 0, 0)
        today_end = datetime.datetime(now_dt.year, now_dt.month, now_dt.day, 23, 59, 59, 999999)

        if s == "today":
            return (today_start.timestamp(), today_end.timestamp())
        if s == "yesterday":
            y_start = today_start - datetime.timedelta(days=1)
            y_end = today_end - datetime.timedelta(days=1)
            return (y_start.timestamp(), y_end.timestamp())
        if s == "week":
            w_start = now_dt - datetime.timedelta(days=7)
            return (w_start.timestamp(), today_end.timestamp())
        if s == "month":
            m_start = now_dt - datetime.timedelta(days=30)
            return (m_start.timestamp(), today_end.timestamp())
        if s == "year":
            y_start = now_dt - datetime.timedelta(days=365)
            return (y_start.timestamp(), today_end.timestamp())

        # YYYY
        if re.match(r"^\d{4}$", s):
            yr = int(s)
            if 1970 <= yr <= 2100:
                d0 = datetime.datetime(yr, 1, 1, 0, 0, 0)
                d1 = datetime.datetime(yr, 12, 31, 23, 59, 59, 999999)
                return (d0.timestamp(), d1.timestamp())
        # YYYY-MM or YYYY/MM
        m_ym = re.match(r"^(\d{4})[-/](\d{1,2})$", s)
        if m_ym:
            yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
            if 1970 <= yr <= 2100 and 1 <= mo <= 12:
                last_day = calendar.monthrange(yr, mo)[1]
                d0 = datetime.datetime(yr, mo, 1, 0, 0, 0)
                d1 = datetime.datetime(yr, mo, last_day, 23, 59, 59, 999999)
                return (d0.timestamp(), d1.timestamp())
        # YYYY-MM-DD or YYYY/MM/DD
        m_ymd = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
        if m_ymd:
            yr, mo, dy = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
            try:
                d0 = datetime.datetime(yr, mo, dy, 0, 0, 0)
                d1 = datetime.datetime(yr, mo, dy, 23, 59, 59, 999999)
                return (d0.timestamp(), d1.timestamp())
            except ValueError:
                return None
        return None

    @classmethod
    def _parse_date_expr(cls, expr: str, now: Optional[datetime.datetime] = None) -> Optional[Tuple[Optional[float], Optional[float]]]:
        s = expr.strip().lower()
        if not s:
            return None
        if ".." in s:
            left, right = s.split("..", 1)
            span_l = cls._parse_single_date_span(left, now=now) if left.strip() else None
            span_r = cls._parse_single_date_span(right, now=now) if right.strip() else None
            if span_l is None and span_r is None:
                return None
            return (span_l[0] if span_l else None, span_r[1] if span_r else None)

        for op in (">=", "<=", ">", "<"):
            if s.startswith(op):
                span = cls._parse_single_date_span(s[len(op):], now=now)
                if span is None:
                    return None
                if op == ">":
                    return (span[1] + 0.001, None)
                if op == ">=":
                    return (span[0], None)
                if op == "<":
                    return (None, span[0] - 0.001)
                if op == "<=":
                    return (None, span[1])

        span = cls._parse_single_date_span(s, now=now)
        return span

    @classmethod
    def parse(cls, raw_query: str, now: Optional[datetime.datetime] = None) -> ParsedSearchQuery:
        parsed = ParsedSearchQuery(raw_query=raw_query)
        tokens = cls.tokenize(raw_query)

        for tok, is_quoted, is_negated in tokens:
            if is_quoted:
                if is_negated:
                    parsed.exclude_keywords.append(tok.lower())
                else:
                    parsed.exact_phrases.append(tok.lower())
                continue

            # 支持 @ 过滤器提示或直接激活对应类型
            if tok.startswith("@") and not is_negated:
                at_key = tok[1:].lower()
                if at_key in cls.CATEGORY_EXT_PRESETS:
                    for ext in cls.CATEGORY_EXT_PRESETS[at_key][1]:
                        parsed.include_exts.add(f".{ext.lstrip('.')}")
                    continue
                if at_key == "folder":
                    parsed.folders_only = True
                    continue
                if at_key == "app":
                    parsed.apps_only = True
                    continue
                if at_key in ("today", "yesterday", "week", "month", "year"):
                    dr = cls._parse_date_expr(at_key, now=now)
                    if dr:
                        parsed.date_ranges.append(dr)
                    continue
                if at_key == "large":
                    parsed.size_ranges.append((10 * 1024 * 1024, None))
                    parsed.files_only = True
                    continue
                parsed.at_prefix = tok.lower()
                continue

            # 通配扩展名语法：*.pdf 或 -*.tmp
            if tok.startswith("*.") and len(tok) > 2:
                exts = [e.strip().lower().lstrip(".") for e in tok[2:].split(";") if e.strip()]
                for ext in exts:
                    if is_negated:
                        parsed.exclude_exts.add(f".{ext}")
                    else:
                        parsed.include_exts.add(f".{ext}")
                continue

            # 统一处理半角 `:` 与中文全角 `：` 操作符（排除盘符如 C:\）
            norm_tok = tok.replace("：", ":")
            if ":" in norm_tok and not re.match(r"^[a-zA-Z]:[\\/]", norm_tok):
                op_name, op_val = norm_tok.split(":", 1)
                op_low = op_name.lower()
                val_clean = op_val.strip()

                if op_low == "ext" and val_clean:
                    exts = [e.strip().lower().lstrip(".") for e in re.split(r"[;,]", val_clean) if e.strip()]
                    for ext in exts:
                        if is_negated:
                            parsed.exclude_exts.add(f".{ext}")
                        else:
                            parsed.include_exts.add(f".{ext}")
                    continue

                if op_low in cls.CATEGORY_EXT_PRESETS:
                    for ext in cls.CATEGORY_EXT_PRESETS[op_low][1]:
                        if is_negated:
                            parsed.exclude_exts.add(f".{ext}")
                        else:
                            parsed.include_exts.add(f".{ext}")
                    if val_clean:
                        parsed.keywords.append(val_clean)
                    continue

                if op_low in ("folder", "dir"):
                    parsed.folders_only = True
                    if val_clean:
                        parsed.keywords.append(val_clean)
                    continue

                if op_low == "file":
                    parsed.files_only = True
                    if val_clean:
                        parsed.keywords.append(val_clean)
                    continue

                if op_low == "app":
                    parsed.apps_only = True
                    if val_clean:
                        parsed.keywords.append(val_clean)
                    continue

                if op_low in ("date", "dm", "modified") and val_clean:
                    dr = cls._parse_date_expr(val_clean, now=now)
                    if dr is not None:
                        parsed.date_ranges.append(dr)
                        continue

                if op_low == "size" and val_clean:
                    sr = cls._parse_size_expr(val_clean)
                    if sr is not None:
                        parsed.size_ranges.append(sr)
                        parsed.files_only = True  # 规范：size: 过滤仅针对文件生效
                        continue

            # 以 \ 或 / 结尾的目录路径过滤词元（如 windows\ 或 工作\客户\）
            if (tok.endswith("\\") or tok.endswith("/")) and len(tok) > 1:
                frag = tok.replace("/", "\\").rstrip("\\").lower()
                if frag:
                    if is_negated:
                        parsed.exclude_keywords.append(frag)
                    else:
                        parsed.path_fragments.append(frag)
                    continue

            if is_negated:
                parsed.exclude_keywords.append(tok.lower())
            else:
                parsed.keywords.append(tok)

        return parsed


class FileSearchEngine:
    r"""
    应用与文件双层检索引擎：
    1. 应用与快捷方式索引（Start Menu / Desktop / PATH 常用工具）
    2. 高速文件与目录索引（用户目录 / 工作区目录 / 自定义索引目录，带 SQLite 缓存与增量扫描）
    3. 空输入智能推荐：已置顶项 (Pinned) + 当前打开的文件夹 (Quick Switch) + 最近打开与最近修改推荐 (Recents)
    4. 高级搜索语法 (`ext:`, `date:`, `size:`, `"精确短语"`, `-排除词`, `路径\`, `@` 过滤器)
    5. 网页搜索关键字（gg / bd / gh / bili / zh）与系统快捷命令（cmd / wt / calc / notepad / explorer）
    6. 精准度优先 + 使用频率自学习权重（Name Match Priority + Use Count History Boosting）
    """

    WEB_SEARCH_BANGS: Dict[str, Tuple[str, str]] = {
        "gg": ("Google 搜索", "https://www.google.com/search?q={q}"),
        "bd": ("百度搜索", "https://www.baidu.com/s?wd={q}"),
        "bi": ("Bing 搜索", "https://www.bing.com/search?q={q}"),
        "gh": ("GitHub 搜索", "https://github.com/search?q={q}"),
        "bili": ("Bilibili 搜索", "https://search.bilibili.com/all?keyword={q}"),
        "zh": ("知乎搜索", "https://www.zhihu.com/search?type=content&q={q}"),
    }

    SYSTEM_COMMANDS: List[Tuple[str, str, str, str]] = [
        ("cmd", "打开命令提示符 (Command Prompt)", "cmd.exe", "run_cmd"),
        ("wt", "打开 Windows Terminal 终端", "wt.exe", "run_cmd"),
        ("powershell", "打开 PowerShell 终端", "powershell.exe", "run_cmd"),
        ("calc", "打开系统计算器 (Calculator)", "calc.exe", "run_cmd"),
        ("notepad", "打开记事本 (Notepad)", "notepad.exe", "run_cmd"),
        ("mspaint", "打开画图 (Paint)", "mspaint.exe", "run_cmd"),
        ("taskmgr", "打开任务管理器 (Task Manager)", "taskmgr.exe", "run_cmd"),
        ("control", "打开控制面板 (Control Panel)", "control.exe", "run_cmd"),
        ("explorer", "打开文件资源管理器 (File Explorer)", "explorer.exe", "run_cmd"),
    ]

    SKIP_DIRS = {
        "$recycle.bin", "system volume information", "node_modules", ".git",
        "__pycache__", ".venv", "venv", "appdata", "temp", "tmp", "cache",
        "windows", "programdata", "$windows.~bt", "library", "obj", "bin",
    }

    APP_EXTENSIONS = {".lnk", ".exe", ".bat", ".cmd", ".appref-ms"}

    def __init__(
        self,
        db_path: Optional[Path] = None,
        custom_roots: Optional[List[Path]] = None,
        max_indexed_items: int = 35000,
    ) -> None:
        base_dir = Path(db_path).parent if db_path else Path(__file__).resolve().parent / "data"
        base_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or (base_dir / "index.db")
        # 数据库位置在引擎生命周期内不变，避免每个文件的祖先检查都访问文件系统。
        database_names = {os.path.normcase(os.path.abspath(self.db_path)),
                          os.path.normcase(str(self.db_path.resolve())),
                          os.path.normcase(str(self.db_path.parent / "global.db"))}
        self._internal_paths = frozenset(name+suffix for name in database_names
                                        for suffix in ("", "-wal", "-shm", "-journal"))
        self._internal_directories = frozenset(os.path.dirname(name) for name in database_names)
        self.max_indexed_items = max_indexed_items
        self.custom_roots = custom_roots or self._default_roots()

        self._entries: List[IndexEntry] = []
        self._use_counts: Dict[str, int] = {}
        self._last_used: Dict[str, float] = {}
        self._pinned_paths: Dict[str, float] = {}
        self._excluded_paths: set = set()
        self._lock = threading.RLock()
        self._mutation_lock = threading.RLock()
        self.exclude_rules = []
        self.cancel_event = threading.Event()
        self._is_indexing = False
        self._index_worker_running = False
        self._rebuild_requested = False
        self._last_index_count = 0
        self._last_index_duration_ms = 0.0

        self._init_db()
        self._load_from_db()

    @staticmethod
    def _default_roots() -> List[Path]:
        roots: List[Path] = []
        # 1. Windows 开始菜单程序目录（系统级 + 用户级）
        for env_key, rel in [
            ("APPDATA", r"Microsoft\Windows\Start Menu\Programs"),
            ("PROGRAMDATA", r"Microsoft\Windows\Start Menu\Programs"),
        ]:
            val = os.environ.get(env_key)
            if val:
                p = Path(val) / rel
                if p.exists():
                    roots.append(p)

        # 2. 用户常用目录（桌面、文档、下载）与当前活跃工作区
        user_profile = Path(os.path.expanduser("~"))
        for folder in ["Desktop", "Documents", "Downloads"]:
            p = user_profile / folder
            if p.exists():
                roots.append(p)

        return roots

    def _init_db(self) -> None:
        with index_connection(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_index (
                    path TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    name_lower TEXT NOT NULL,
                    full_pinyin TEXT NOT NULL,
                    initials TEXT NOT NULL,
                    parent_dir TEXT NOT NULL,
                    is_dir INTEGER NOT NULL,
                    is_app INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # 兼容旧版数据库平滑迁移 size 字段
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(file_index)")
            cols = {row[1] for row in cur.fetchall()}
            if "size" not in cols:
                try:
                    conn.execute("ALTER TABLE file_index ADD COLUMN size INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_history (
                    path TEXT PRIMARY KEY,
                    use_count INTEGER NOT NULL DEFAULT 0,
                    last_used REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pinned_items (
                    path TEXT PRIMARY KEY,
                    pinned_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS excluded_paths (
                    path TEXT PRIMARY KEY
                )
                """
            )
            conn.commit()

    def _load_from_db(self) -> None:
        with index_connection(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT path, use_count, last_used FROM usage_history")
            usage: Dict[str, int] = {}
            last_used: Dict[str, float] = {}
            for row in cur.fetchall():
                usage[row[0]] = int(row[1])
                last_used[row[0]] = float(row[2])

            cur.execute("SELECT path, pinned_at FROM pinned_items")
            pinned = {row[0]: float(row[1]) for row in cur.fetchall()}

            cur.execute("SELECT path FROM excluded_paths")
            excluded = {row[0] for row in cur.fetchall()}

            cur.execute(
                "SELECT name, name_lower, full_pinyin, initials, path, parent_dir, is_dir, is_app, mtime, size FROM file_index"
            )
            loaded = [
                IndexEntry(
                    name=r[0],
                    name_lower=r[1],
                    full_pinyin=r[2],
                    initials=r[3],
                    path=r[4],
                    parent_dir=r[5],
                    is_dir=bool(r[6]),
                    is_app=bool(r[7]),
                    mtime=float(r[8]),
                    size=int(r[9] or 0),
                )
                for r in cur.fetchall()
            ]

        with self._lock:
            self._use_counts = usage
            self._last_used = last_used
            self._pinned_paths = pinned
            self._excluded_paths = excluded
            self._entries = loaded
            self._last_index_count = len(loaded)

    def record_usage(self, path: str) -> None:
        """记录用户的选择频率与最后访问时间，用于 智能推荐与检索提权"""
        if not path:
            return
        now = time.time()
        with self._lock:
            path = next((key for key in self._use_counts if os.path.normcase(key) == os.path.normcase(path)), path)
            new_count = self._use_counts.get(path, 0) + 1
            self._use_counts[path] = new_count
            self._last_used[path] = now
        try:
            with index_connection(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO usage_history (path, use_count, last_used)
                    VALUES (?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        use_count = excluded.use_count,
                        last_used = excluded.last_used
                    """,
                    (path, new_count, now),
                )
                conn.commit()
        except Exception:
            pass

    def is_pinned(self, path: str) -> bool:
        with self._lock:
            return path in PathLookup(self._pinned_paths)

    def toggle_pin(self, path: str) -> bool:
        """切换文件/文件夹在启动器中的置顶状态（返回 True 表示已置顶，False 表示已取消置顶）"""
        if not path:
            return False
        now = time.time()
        with self._lock:
            path = next((key for key in self._pinned_paths if os.path.normcase(key) == os.path.normcase(path)), path)
            if path in self._pinned_paths:
                del self._pinned_paths[path]
                pinned_now = False
            else:
                self._pinned_paths[path] = now
                pinned_now = True
        try:
            with index_connection(self.db_path) as conn:
                if pinned_now:
                    conn.execute(
                        "INSERT OR REPLACE INTO pinned_items (path, pinned_at) VALUES (?, ?)",
                        (path, now),
                    )
                else:
                    conn.execute("DELETE FROM pinned_items WHERE path = ?", (path,))
                conn.commit()
        except Exception:
            pass
        return pinned_now

    def exclude_path(self, path: str) -> None:
        """将指定路径从推荐列表与搜索结果中排除"""
        if not path:
            return
        with self._lock:
            self._excluded_paths.add(path)
            for key in list(self._pinned_paths):
                if os.path.normcase(key) == os.path.normcase(path):
                    self._pinned_paths.pop(key)
        try:
            with index_connection(self.db_path) as conn:
                conn.execute("INSERT OR IGNORE INTO excluded_paths (path) VALUES (?)", (path,))
                conn.execute("DELETE FROM pinned_items WHERE path = ? COLLATE NOCASE", (path,))
                conn.commit()
        except Exception:
            pass

    def clear_exclusions(self) -> None:
        """恢复所有被排除的路径"""
        with self._lock:
            self._excluded_paths.clear()
        try:
            with index_connection(self.db_path) as conn:
                conn.execute("DELETE FROM excluded_paths")
                conn.commit()
        except Exception:
            pass

    @property
    def excluded_count(self) -> int:
        with self._lock:
            return len(self._excluded_paths)

    @property
    def pinned_count(self) -> int:
        with self._lock:
            return len(self._pinned_paths)

    @property
    def indexed_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def needs_size_backfill(self) -> bool:
        """若从旧版数据库迁移而来、所有文件大小均为 0，则需要触发一次重扫以补齐 文件大小元数据"""
        with self._lock:
            file_entries = [e for e in self._entries if not e.is_dir]
            return bool(file_entries) and all(e.size == 0 for e in file_entries)

    @property
    def is_indexing(self) -> bool:
        return self._is_indexing

    def rebuild_index_async(
        self, on_complete: Optional[Callable[[int, float], None]] = None
    ) -> None:
        """后台异步扫描并构建索引，不阻塞 UI 线程"""
        with self._lock:
            self._rebuild_requested = True
            if self._index_worker_running:
                return
            self._index_worker_running = True

        def _worker() -> None:
            while True:
                with self._lock:
                    self._rebuild_requested = False
                try:
                    count, elapsed_ms = self.rebuild_index_sync()
                    if on_complete:
                        on_complete(count, elapsed_ms)
                except Exception:
                    logging.exception("重建索引失败")
                with self._lock:
                    if not self._rebuild_requested:
                        self._index_worker_running = False
                        break

        t = threading.Thread(target=_worker, name="LumiPinIndexWorker", daemon=True)
        t.start()

    def rebuild_index_sync(self) -> Tuple[int, float]:
        with self._mutation_lock:
            try:
                return self._rebuild_index_sync()
            finally:
                self._is_indexing = False

    def is_internal_path(self, path: str) -> bool:
        return os.path.normcase(os.path.abspath(path)) in self._internal_paths

    def is_internal_notification(self, path: str, action: int) -> bool:
        normalized = os.path.normcase(os.path.abspath(path))
        # SQLite 创建/删除日志还会改变父目录时间戳，不能由此再次写库形成循环。
        # 仅忽略该目录的元数据通知；目录重命名及其中用户文件的变更仍正常处理。
        return normalized in self._internal_paths or (action == 3 and normalized in self._internal_directories)

    def is_rule_excluded(self, path: str) -> bool:
        normalized = os.path.normcase(os.path.abspath(path))
        if normalized in self._internal_paths:
            return True
        return any(fnmatch.fnmatch(normalized, rule.lower()) or
                   fnmatch.fnmatch(os.path.basename(normalized), rule.lower())
                   for rule in self.exclude_rules)

    def is_indexable_path(self, path: str) -> bool:
        """全量和增量共用深度、祖先目录排除及符号链接策略。"""
        absolute = os.path.abspath(path)
        normalized = os.path.normcase(absolute)
        for root in self.custom_roots:
            base = os.path.abspath(root)
            key = os.path.normcase(base)
            if normalized == key:
                return not os.path.islink(absolute)
            if not normalized.startswith(key.rstrip("\\") + "\\"):
                continue
            parts = Path(os.path.relpath(absolute, base)).parts
            if len(parts) > (5 if "start menu" in key else 4):
                continue
            current = base
            allowed = True
            for index, part in enumerate(parts):
                current = os.path.join(current, part)
                directory = index < len(parts) - 1 or os.path.isdir(current)
                if (part.startswith(".") or (directory and part.lower() in self.SKIP_DIRS)
                        or self.is_rule_excluded(current) or os.path.islink(current)):
                    allowed = False
                    break
            if allowed:
                return True
        return False

    def _rebuild_index_sync(self) -> Tuple[int, float]:
        """同步执行文件系统快速遍历（os.scandir）与拼音索引预计算（含文件大小与修改时间）"""
        self._is_indexing = True
        t0 = time.perf_counter()
        new_entries: List[IndexEntry] = []
        seen_paths = set()
        unencodable: List[str] = []  # 无法写入 SQLite 的路径（含孤立代理），重建结束后汇总记一条日志

        def _scan_dir(root_path: Path, max_depth: int, is_start_menu: bool) -> None:
            stack: List[Tuple[str, int]] = [(str(root_path), 0)]
            while stack and len(new_entries) < self.max_indexed_items and not self.cancel_event.is_set():
                curr_dir, depth = stack.pop()
                try:
                    with os.scandir(curr_dir) as it:
                        for entry in it:
                            if len(new_entries) >= self.max_indexed_items or self.cancel_event.is_set():
                                break
                            name = entry.name
                            if name.startswith("."):
                                continue
                            full_path = entry.path
                            if not is_utf8_encodable(full_path):
                                # 跳过该条目（目录也不再深入），其余照常收录，不让一个名称拖垮整次重建。
                                unencodable.append(full_path)
                                continue
                            if not self.is_indexable_path(full_path):
                                continue
                            if full_path in seen_paths:
                                continue

                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except OSError:
                                continue

                            if is_dir:
                                if name.lower() in self.SKIP_DIRS:
                                    continue
                                seen_paths.add(full_path)
                                full_py, init_py, _ = PinyinFuzzyMatcher.extract_pinyin_keys(name)
                                try:
                                    st = entry.stat(follow_symlinks=False)
                                    mtime = st.st_mtime
                                except OSError:
                                    mtime = 0.0
                                new_entries.append(
                                    IndexEntry(
                                        name=name,
                                        name_lower=name.lower(),
                                        full_pinyin=full_py,
                                        initials=init_py,
                                        path=full_path,
                                        parent_dir=curr_dir,
                                        is_dir=True,
                                        is_app=False,
                                        mtime=mtime,
                                        size=0,
                                    )
                                )
                                if depth + 1 < max_depth:
                                    stack.append((full_path, depth + 1))
                            else:
                                ext = os.path.splitext(name)[1].lower()
                                display_name = (
                                    os.path.splitext(name)[0]
                                    if ext in (".lnk", ".appref-ms")
                                    else name
                                )
                                is_app = is_start_menu or ext in self.APP_EXTENSIONS
                                seen_paths.add(full_path)
                                full_py, init_py, _ = PinyinFuzzyMatcher.extract_pinyin_keys(
                                    display_name
                                )
                                try:
                                    st = entry.stat(follow_symlinks=False)
                                    mtime = st.st_mtime
                                    fsize = int(st.st_size)
                                except OSError:
                                    mtime = 0.0
                                    fsize = 0
                                new_entries.append(
                                    IndexEntry(
                                        name=display_name,
                                        name_lower=display_name.lower(),
                                        full_pinyin=full_py,
                                        initials=init_py,
                                        path=full_path,
                                        parent_dir=curr_dir,
                                        is_dir=False,
                                        is_app=is_app,
                                        mtime=mtime,
                                        size=fsize,
                                    )
                                )
                except (PermissionError, OSError):
                    continue

        for root in self.custom_roots:
            is_sm = "start menu" in str(root).lower()
            _scan_dir(root, max_depth=5 if is_sm else 4, is_start_menu=is_sm)
        if unencodable:
            logging.warning("索引重建跳过 %d 个无法用 UTF-8 编码的名称（含孤立代理），示例：%r",
                            len(unencodable), unencodable[0])

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if self.cancel_event.is_set():
            return self.indexed_count, elapsed_ms

        try:
            with index_connection(self.db_path, timeout=15) as conn:
                conn.execute("DELETE FROM file_index")
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO file_index
                    (name, name_lower, full_pinyin, initials, path, parent_dir, is_dir, is_app, mtime, size)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e.name,
                            e.name_lower,
                            e.full_pinyin,
                            e.initials,
                            e.path,
                            e.parent_dir,
                            int(e.is_dir),
                            int(e.is_app),
                            e.mtime,
                            e.size,
                        )
                        for e in new_entries
                    ],
                )
                conn.commit()
        except Exception:
            logging.exception("索引写入失败，保留上一次内存结果")
            raise

        with self._lock:
            self._entries = new_entries
            self._last_index_count = len(new_entries)
            self._last_index_duration_ms = elapsed_ms
        self._is_indexing = False
        return len(new_entries), elapsed_ms

    @staticmethod
    def _match_path_fragments(parent_dir: str, fragments: List[str]) -> bool:
        """校验父目录路径是否按顺序包含指定的路径片段（如 windows\\ 或 工作\\客户\\）"""
        norm_parent = parent_dir.replace("/", "\\").lower()
        search_pos = 0
        for frag in fragments:
            idx = norm_parent.find(frag, search_pos)
            if idx == -1:
                return False
            search_pos = idx + len(frag)
        return True

    def _build_empty_query_recommendations(
        self,
        limit: int,
        opened_folders: Optional[List[Tuple[str, str]]],
        folders_only: bool,
    ) -> List[SearchResultItem]:
        """
        启动器空输入智能推荐：
        1. 📌 已置顶条目 (Pinned Items)
        2. ⚡ 当前打开的所有资源管理器文件夹 (Opened Explorer Folders / Quick Switch)
        3. 🕒 最近使用与最近修改的文件/文件夹 (Recent History + Recently Modified Files)
        """
        results: List[SearchResultItem] = []
        seen_paths: set = PathIdentitySet()

        with self._lock:
            entries_snapshot = list(self._entries)
            usage_snapshot = PathLookup(self._use_counts)
            last_used_snapshot = PathLookup(self._last_used)
            pinned_snapshot = PathLookup(self._pinned_paths)
            excluded_snapshot = PathIdentitySet(self._excluded_paths)

        entry_by_path: Dict[str, IndexEntry] = PathLookup({e.path: e for e in entries_snapshot})

        # 1. 📌 已置顶条目（按置顶时间倒序排列）
        pinned_sorted = sorted(pinned_snapshot.items(), key=lambda kv: kv[1], reverse=True)
        for p_path, p_time in pinned_sorted:
            if p_path in excluded_snapshot or p_path in seen_paths:
                continue
            entry = entry_by_path.get(p_path)
            if entry is not None:
                if folders_only and not entry.is_dir:
                    continue
                seen_paths.add(p_path)
                results.append(
                    SearchResultItem(
                        title=entry.name,
                        subtitle=format_segmented_path(entry.path),
                        path=entry.path,
                        category=ResultCategory.PINNED,
                        score=500.0 + p_time * 1e-9,
                        action_type="open_path",
                        use_count=usage_snapshot.get(p_path, 0),
                        is_dir=entry.is_dir,
                        size=entry.size,
                        mtime=entry.mtime,
                        is_pinned=True,
                    )
                )
            elif os.path.exists(p_path):
                is_d = os.path.isdir(p_path)
                if folders_only and not is_d:
                    continue
                try:
                    st = os.stat(p_path)
                    mt = st.st_mtime
                    sz = 0 if is_d else int(st.st_size)
                except OSError:
                    mt, sz = 0.0, 0
                seen_paths.add(p_path)
                results.append(
                    SearchResultItem(
                        title=os.path.basename(p_path.rstrip("\\/")) or p_path,
                        subtitle=format_segmented_path(p_path),
                        path=p_path,
                        category=ResultCategory.PINNED,
                        score=500.0 + p_time * 1e-9,
                        action_type="open_path",
                        use_count=usage_snapshot.get(p_path, 0),
                        is_dir=is_d,
                        size=sz,
                        mtime=mt,
                        is_pinned=True,
                    )
                )

        # 2. ⚡ 当前已打开的资源管理器窗口（支持全部打开的窗口一键切换）
        if opened_folders:
            for win_title, folder_path in opened_folders:
                if folder_path in excluded_snapshot or folder_path in seen_paths:
                    continue
                folder_name = os.path.basename(folder_path.rstrip("\\/")) or folder_path
                seen_paths.add(folder_path)
                results.append(
                    SearchResultItem(
                        title=folder_name,
                        subtitle=f"正在打开 ({win_title})  ·  {format_segmented_path(folder_path)}",
                        path=folder_path,
                        category=ResultCategory.OPENED_FOLDER,
                        score=400.0,
                        action_type="switch_folder",
                        is_dir=True,
                        is_pinned=(folder_path in pinned_snapshot),
                    )
                )

        # 3. 🕒 最近打开与高频历史条目
        if usage_snapshot:
            history_entries = [
                e for e in entries_snapshot
                if usage_snapshot.get(e.path, 0) > 0
                and e.path not in seen_paths
                and e.path not in excluded_snapshot
                and (not folders_only or e.is_dir)
            ]
            history_entries.sort(
                key=lambda x: (last_used_snapshot.get(x.path, 0.0), usage_snapshot.get(x.path, 0)),
                reverse=True,
            )
            for e in history_entries[: max(6, limit // 2)]:
                seen_paths.add(e.path)
                results.append(
                    SearchResultItem(
                        title=e.name,
                        subtitle=format_segmented_path(e.path),
                        path=e.path,
                        category=ResultCategory.RECENT,
                        score=300.0 + usage_snapshot.get(e.path, 0) * 5.0,
                        use_count=usage_snapshot.get(e.path, 0),
                        is_dir=e.is_dir,
                        size=e.size,
                        mtime=e.mtime,
                        is_pinned=(e.path in pinned_snapshot),
                    )
                )

        # 4. 🕒 若推荐位仍有余量，自动补充工作区与用户目录最近修改的文件/文件夹（开箱即用智能推荐）
        rem = limit - len(results)
        if rem > 0:
            recent_modified = [
                e for e in entries_snapshot
                if not e.is_app
                and e.path not in seen_paths
                and e.path not in excluded_snapshot
                and (not folders_only or e.is_dir)
                and e.mtime > 0
            ]
            recent_modified.sort(key=lambda e: e.mtime, reverse=True)
            for e in recent_modified[:rem]:
                seen_paths.add(e.path)
                results.append(
                    SearchResultItem(
                        title=e.name,
                        subtitle=format_segmented_path(e.path),
                        path=e.path,
                        category=ResultCategory.RECENT,
                        score=200.0,
                        use_count=usage_snapshot.get(e.path, 0),
                        is_dir=e.is_dir,
                        size=e.size,
                        mtime=e.mtime,
                        is_pinned=(e.path in pinned_snapshot),
                    )
                )

        return results[:limit]

    def search(
        self,
        query: str,
        limit: int = 30,
        opened_folders: Optional[List[Tuple[str, str]]] = None,
        folders_only: bool = False,
        extra_entries: Optional[List[IndexEntry]] = None,
    ) -> List[SearchResultItem]:
        r"""
        综合检索入口
        支持：
        - 空查询时展示 三段式智能推荐：【📌 已置顶】+【⚡ 当前打开的文件夹】+【🕒 最近推荐】
        - `@` 过滤器语法实时补全提示（@doc / @pic / @video / @code / @today / @large）
        - 高级搜索语法（`ext:`, `*.ext`, `date:`, `size:`, `"精确短语"`, `-排除词`, `目录\`）
        - 数学计算器实时求值
        - 网页搜索 Bangs (gg / bd / gh / bili / zh)
        - 系统内置命令与文件/文件夹/应用程序拼音模糊检索（名称匹配准确度优先于历史使用次数）
        """
        raw_q = query.strip()
        if not raw_q:
            return self._build_empty_query_recommendations(limit, opened_folders, folders_only)

        parsed = AdvancedQueryParser.parse(raw_q)
        if folders_only:
            parsed.folders_only = True

        results: List[SearchResultItem] = []

        # 0. 若用户正在输入 `@` 过滤器指令（如 "@" 或 "@d"），优先展示 过滤器快捷补全项
        if parsed.at_prefix is not None:
            prefix_low = parsed.at_prefix.lower()
            for at_cmd, desc, replacement in AdvancedQueryParser.AT_FILTER_SUGGESTIONS:
                if at_cmd.startswith(prefix_low) or prefix_low == "@":
                    results.append(
                        SearchResultItem(
                            title=f"{at_cmd}  —  {desc}",
                            subtitle=f"按 Enter 或 Tab 插入过滤器：{replacement.strip()}",
                            path=replacement,
                            category=ResultCategory.FILTER_HINT,
                            score=420.0,
                            action_type="fill_query",
                            extra_data=replacement,
                        )
                    )
            if results and not parsed.keywords and not parsed.exact_phrases:
                return results[:limit]

        with self._lock:
            entries_snapshot = list(self._entries)
            usage_snapshot = PathLookup(self._use_counts)
            pinned_snapshot = PathLookup(self._pinned_paths)
            excluded_snapshot = PathIdentitySet(self._excluded_paths)

        if extra_entries:
            known = {os.path.normcase(entry.path) for entry in entries_snapshot}
            entries_snapshot.extend(entry for entry in extra_entries
                                    if os.path.normcase(entry.path) not in known)

        # 1. 若存在当前打开的资源管理器路径，优先匹配 Quick Switch 候选
        if opened_folders and not parsed.files_only and not parsed.apps_only and not parsed.include_exts:
            q_for_folder = " ".join(parsed.keywords) if parsed.keywords else raw_q
            for win_title, folder_path in opened_folders:
                if folder_path in excluded_snapshot:
                    continue
                folder_name = os.path.basename(folder_path.rstrip("\\/")) or folder_path
                sc, indices = PinyinFuzzyMatcher.score_match(q_for_folder, folder_name)
                if sc > 0:
                    results.append(
                        SearchResultItem(
                            title=folder_name,
                            subtitle=f"正在打开 ({win_title})  ·  {format_segmented_path(folder_path)}",
                            path=folder_path,
                            category=ResultCategory.OPENED_FOLDER,
                            score=sc + 65.0,
                            matched_indices=indices,
                            action_type="switch_folder",
                            is_dir=True,
                            is_pinned=(folder_path in pinned_snapshot),
                        )
                    )

        # 2. 实时数学表达式计算器 (AST 安全求值)
        if not parsed.has_advanced_filters:
            calc_item = SafeMathEvaluator.try_evaluate(raw_q)
            if calc_item is not None:
                results.append(calc_item)

        # 3. 网页搜索关键字 (如 "gg rust uniffi", "bd lumipin")
        parts = raw_q.split(" ", 1)
        prefix_kw = parts[0].lower()
        if prefix_kw in self.WEB_SEARCH_BANGS and len(parts) > 1 and parts[1].strip():
            engine_label, url_tpl = self.WEB_SEARCH_BANGS[prefix_kw]
            search_term = parts[1].strip()
            from urllib.parse import quote_plus

            target_url = url_tpl.format(q=quote_plus(search_term))
            results.append(
                SearchResultItem(
                    title=f"{engine_label}: {search_term}",
                    subtitle=target_url,
                    path=target_url,
                    category=ResultCategory.WEB_SEARCH,
                    score=250.0,
                    action_type="open_url",
                    extra_data=target_url,
                )
            )

        # 4. 系统命令匹配
        if not parsed.folders_only and not parsed.files_only and not parsed.include_exts and not parsed.size_ranges:
            cmd_query = " ".join(parsed.keywords) if parsed.keywords else raw_q
            if cmd_query and not parsed.exact_phrases:
                for cmd_key, cmd_desc, cmd_bin, act_type in self.SYSTEM_COMMANDS:
                    sc, indices = PinyinFuzzyMatcher.score_match(cmd_query, cmd_key)
                    if sc > 0:
                        results.append(
                            SearchResultItem(
                                title=cmd_key,
                                subtitle=cmd_desc,
                                path=cmd_bin,
                                category=ResultCategory.COMMAND,
                                score=sc + 30.0,
                                matched_indices=indices,
                                action_type=act_type,
                            )
                        )

        # 5. 索引库多维检索（结合 高级语法过滤 + 排序权重）
        highlight_kw = (
            parsed.exact_phrases[0]
            if parsed.exact_phrases
            else (parsed.keywords[0] if parsed.keywords else "")
        )

        scored_items: List[SearchResultItem] = []
        for entry in entries_snapshot:
            if entry.path in excluded_snapshot:
                continue
            if parsed.folders_only and not entry.is_dir:
                continue
            if parsed.files_only and (entry.is_dir or entry.is_app):
                continue
            if parsed.apps_only and not entry.is_app:
                continue

            ext = os.path.splitext(entry.path)[1].lower()
            if parsed.include_exts:
                if entry.is_dir or ext not in parsed.include_exts:
                    continue
            if parsed.exclude_exts and ext in parsed.exclude_exts:
                continue

            if parsed.size_ranges:
                if entry.is_dir:
                    continue
                size_ok = True
                for min_s, max_s in parsed.size_ranges:
                    if min_s is not None and entry.size < min_s:
                        size_ok = False
                        break
                    if max_s is not None and entry.size > max_s:
                        size_ok = False
                        break
                if not size_ok:
                    continue

            if parsed.date_ranges:
                date_ok = True
                for min_t, max_t in parsed.date_ranges:
                    if min_t is not None and entry.mtime < min_t:
                        date_ok = False
                        break
                    if max_t is not None and entry.mtime > max_t:
                        date_ok = False
                        break
                if not date_ok:
                    continue

            if parsed.path_fragments:
                if not self._match_path_fragments(entry.parent_dir, parsed.path_fragments):
                    continue

            if parsed.exclude_keywords:
                haystack_ex = f"{entry.name_lower} {entry.path.lower()}"
                if any(ex in haystack_ex for ex in parsed.exclude_keywords):
                    continue

            matched_indices: List[int] = []
            base_match_score = 0.0

            # 精确短语匹配（不走拼音与跳字模糊）
            if parsed.exact_phrases:
                phrase_ok = True
                for phrase in parsed.exact_phrases:
                    pos = entry.name_lower.find(phrase)
                    if pos != -1:
                        base_match_score = max(base_match_score, 165.0 - min(20.0, pos * 0.8))
                        if not matched_indices:
                            matched_indices = list(range(pos, pos + len(phrase)))
                    elif phrase in entry.path.lower():
                        base_match_score = max(base_match_score, 115.0)
                    else:
                        phrase_ok = False
                        break
                if not phrase_ok:
                    continue

            # 普通关键词（支持拼音、首字母、跳字与路径联合匹配）
            if parsed.keywords:
                if len(parsed.keywords) == 1 and not parsed.exact_phrases:
                    sc, idxs = PinyinFuzzyMatcher.score_match(
                        parsed.keywords[0], entry.name, entry.full_pinyin, entry.initials
                    )
                    if sc <= 0:
                        continue
                    base_match_score = sc
                    matched_indices = idxs
                else:
                    full_target = f"{entry.name_lower} {entry.path.lower()} {entry.full_pinyin} {entry.initials}"
                    best_name_score = base_match_score
                    best_indices: List[int] = list(matched_indices)
                    all_matched = True
                    for tok in parsed.keywords:
                        tok_sc, tok_idx = PinyinFuzzyMatcher.score_match(
                            tok, entry.name, entry.full_pinyin, entry.initials
                        )
                        if tok_sc > best_name_score:
                            best_name_score = tok_sc
                            best_indices = tok_idx
                        elif tok_sc <= 0 and tok.lower() not in full_target:
                            all_matched = False
                            break
                    if not all_matched:
                        continue
                    # 多个关键词可能全部位于所属目录，例如 Event168/背景.png。
                    # 目录关联结果保留，但优先级低于文件名直接命中。
                    if best_name_score <= 0:
                        best_name_score = 85.0
                    base_match_score = best_name_score + 14.0 * (len(parsed.keywords) - 1)
                    matched_indices = best_indices
            elif not parsed.exact_phrases:
                # 仅输入了过滤器（如 `ext:py date:today` 或 `size:>1mb`），按最近修改时间赋予基础分
                base_match_score = 120.0 + min(25.0, entry.mtime * 1e-8)

            score = base_match_score

            # 应用程序与文件夹加权
            if entry.is_app:
                score += 18.0
                cat = ResultCategory.APPLICATION
            elif entry.is_dir:
                score += 8.0
                cat = ResultCategory.FOLDER
            else:
                cat = ResultCategory.FILE

            # 排序规则：匹配准确度优先于历史使用频率
            # 仅当名称匹配度较高（如前缀/精确/首字母连续匹配 >= 100）时给予全额历史提权，避免弱模糊匹配因历史次数反超精确匹配
            u_count = usage_snapshot.get(entry.path, 0)
            if u_count > 0:
                raw_boost = min(36.0, math.log2(u_count + 1) * 11.0)
                if base_match_score >= 105.0:
                    score += raw_boost
                else:
                    score += raw_boost * 0.28

            is_pin = entry.path in pinned_snapshot
            if is_pin:
                score += 15.0

            scored_items.append(
                SearchResultItem(
                    title=entry.name,
                    subtitle=format_segmented_path(entry.path),
                    path=entry.path,
                    category=cat,
                    score=score,
                    matched_indices=matched_indices,
                    action_type="open_path",
                    use_count=u_count,
                    is_dir=entry.is_dir,
                    size=entry.size,
                    mtime=entry.mtime,
                    is_pinned=is_pin,
                    highlight_keyword=highlight_kw,
                )
            )

        scored_items.sort(key=lambda item: (-item.score, -item.mtime, len(item.title), item.title.lower()))
        results.extend(scored_items[:limit])
        results.sort(key=lambda item: -item.score)
        return results[:limit]
