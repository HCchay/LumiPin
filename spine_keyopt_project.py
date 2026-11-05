# -*- coding: utf-8 -*-
"""Spine 3.8 工程（.spine）的关键帧精简：在原工程旁生成「<原名>_精简.spine」，原工程保持不动。

每个工程都在独立的临时目录里处理：
1. 检查：识别工程保存版本（只接受 3.8），选用本机已缓存的 Spine 编辑器版本，确认原工程所在文件夹可以写入。
2. 导出：用 Spine 命令行把工程副本导出为二进制骨架（含 nonessential 数据）。
3. 精简：逐个骨架调用 spine_keyopt_engine；某个骨架出错时原样保留它的导出数据，并在结果里提示。
4. 生成：把骨架文件夹导入成新工程（Spine 以文件名作为骨架名）。
5. 复核：新工程再导出一次，与精简结果做语义比对（setup 数据与全部时间轴），不一致就不发布。Spine 导入时
   会调整动画内时间轴的顺序、约束 / skin / 事件的定义顺序、带权重顶点内各影响的顺序、网格三角形的排列顺序，
   比对时按名字、（顶点, 骨骼）和三角形的顶点组配对，数值本身必须完全一致。
6. 发布：在原工程旁写入新工程；重名时依次使用 _精简_2、_精简_3……，绝不覆盖已有文件。

图片不复制：新工程沿用原工程里的相对图片路径，所以必须放在原工程旁才能正常显示。
原工程的图片 / 音频目录为空时，新工程里写成「./」：和空值一样按工程所在文件夹查找，
避免 Spine 导入时把它填成处理用的临时目录。
新工程不带原工程的导出设置，骨架尺寸也需要 Spine 重新计算，首次导出前请重新设置导出选项。

接口约定（spine_keyopt.run_spine_batch 与界面层只依赖这里列出的名字）：
- ``sniff_project_version(path)``：.spine 的保存版本字符串（如 '3.8.84'），识别不了返回 None。
- ``project_kind(path)`` / ``spine_kind(path)``：分流结果 'project'（精简工程）/ 'bake'（烘焙 + 精简）/
  'data'（仅精简导出数据）。
- ``run_project_batch(paths, options, cancel, progress, updates)``：逐个精简工程，返回 KeyoptBatchResult，
  事件格式与 spine_keyopt.run_keyopt_batch 相同。
"""
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from spine_bake import _cached_version_available, read_json
from spine_export import _WindowsJob, _stop_process, _validate_names
from spine_keyopt import (COLOR_TOL, MAX_FILES, QUALITY_PX, KeyoptBatchResult, KeyoptFileResult, _TEMP_PREFIX,
                          _error_text, _summary)

PROJECT_SUFFIX = '_精简'
#: 导出与复核共用的二进制导出设置：只要骨架数据，不打包图集、不做清理
EXPORT_SETTINGS = {'class': 'export-binary', 'extension': '.skel', 'nonessential': True, 'cleanUp': False,
                   'packAtlas': None, 'warnings': True}
_SNIFF_BYTES = 65536          # 嗅探版本时最多读取的压缩字节
_LOG_LIMIT = 32*1024*1024     # 单个任务日志的上限，超过就停止（与 spine_export 一致）
_LOG_KEEP = 50                # 日志目录里最多保留的精简工程日志份数，超出时先删最旧的
_LOG_NAME = re.compile(r'keyopt-\d{8}-\d{6}-[0-9a-f]{8}\.log')    # 只清理本模块写出的日志
_WORK_PREFIX = 'lumipin-keyopt-'    # 每个工程的临时处理目录前缀
_STALE_SECONDS = 2*86400      # 上次异常退出残留的临时处理目录，超过这个时长（秒）才清理
_POLL = 0.05                  # 等待 Spine 进程时的轮询间隔（秒）
_EXPECTED_SECONDS = 12.0      # 单次命令行调用的大致耗时，只用来推进进度条
_MAX_NUMBER = 999             # 重名编号上限：_精简_2 … _精简_999
_PUBLISH_RETRIES = 3          # 改名遇到 PermissionError（同步盘、杀毒软件短暂占用）时的重试次数
_PUBLISH_DELAY = 0.2          # 每次重试前等待的秒数
_MAX_DIFFS = 5                # 复核未通过时最多列出的差异条数
_REQUIRED_ENV = ('USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'SystemRoot', 'TEMP', 'PATH')


# ---------------------------------------------------------------------------
# 版本识别与分流
# ---------------------------------------------------------------------------
_VERSION_TEXT = re.compile(rb'(\d+)\.(\d+)\.(\d+)')
#: 工程里的字符串用最后一个字符的最高位作结束标记：版本号写成“x.y.” + 若干数字 + 带标记位的末位数字
_VERSION_MARKED = re.compile(rb'\d+\.\d+\.\d*[\xb0-\xb9]')
_CACHED_38 = re.compile(r'3\.8\.\d+')


def sniff_project_version(path):
    """读出 .spine 工程的保存版本（如 '3.8.84'）；读取失败或不是可识别的工程时返回 None。

    .spine 是 raw deflate 压缩流，解压后的开头就有版本号；这里只解开前 4 KB、取前 256 字节。
    先在原始字节里找“以带标记位的数字结尾”的 x.y.z，前后相邻的字节不会混进版本号；
    找不到时再逐字节去掉最高位后匹配 x.y.z（兼容没有标记位的数据）。
    """
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(_SNIFF_BYTES)
        head = zlib.decompressobj(-15).decompress(raw, 4096)[:256]
    except (OSError, ValueError, TypeError, zlib.error):
        return None
    marked = _VERSION_MARKED.search(head)
    if marked:
        text = marked.group(0)
        return (text[:-1]+bytes([text[-1] & 0x7F])).decode('ascii')
    match = _VERSION_TEXT.search(bytes(value & 0x7F for value in head))
    return match.group(0).decode('ascii') if match else None


def _version_tuple(text):
    return tuple(int(part) for part in str(text).split('.'))


def _is_38(version):
    return bool(version) and _version_tuple(version)[:2] == (3, 8)


def project_kind(path):
    """.spine 的处理方式：3.8 保存的工程 → 'project'（精简工程）；其他版本或识别失败 → 'bake'（烘焙 + 精简）。"""
    return 'project' if _is_38(sniff_project_version(path)) else 'bake'


def spine_kind(path):
    """队列分流：.spine 按保存版本返回 'project' / 'bake'，其他文件（skel / json）返回 'data'。"""
    return project_kind(path) if str(path).lower().endswith('.spine') else 'data'


def resolve_editor_version(project_version, updates=None):
    """选择用来打开工程的 Spine 编辑器版本，返回 (版本, 提示)。

    工程版本已缓存就直接用它（提示为空）；否则在缓存里比工程版本新的 3.8.x 中选最高的一个，并给出提示。
    不使用更旧的版本（可能读不了新版本保存的工程），也不下载；都没有时抛 ValueError。
    updates：版本缓存目录，默认 ~/Spine/updates（测试时可替换）。
    """
    cache = Path(updates) if updates else Path.home()/'Spine'/'updates'
    if _cached_version_available(cache/project_version):
        return project_version, ''
    wanted = _version_tuple(project_version)
    try:
        names = [entry.name for entry in cache.iterdir()]
    except OSError:
        names = []
    newer = sorted((_version_tuple(name), name) for name in names
                   if _CACHED_38.fullmatch(name) and _version_tuple(name) > wanted)
    for _, name in reversed(newer):
        if _cached_version_available(cache/name):
            return name, f'本机没有 Spine {project_version}，已改用 {name} 打开工程'
    raise ValueError(f'工程版本为 Spine {project_version}，本机没有安装该版本或更新的 3.8 版本；'
                     '请先在 Spine 启动器中安装，本工具不会自动下载')


# ---------------------------------------------------------------------------
# 取消与时限
# ---------------------------------------------------------------------------
class _Cancelled(Exception):
    """用户取消（内部使用，由 _run_one_project 转成 cancelled 结果）。"""


class ProjectKeyoptError(RuntimeError):
    """精简工程失败；消息直接显示给用户。"""


class _Budget:
    """单个工程的取消与时限检查；也直接作为精简引擎的 cancel 参数（引擎只调用 is_set）。"""

    def __init__(self, cancel, seconds):
        self.cancel, self.seconds = cancel, seconds
        self.deadline = time.monotonic()+seconds
        self.expired = False

    def is_set(self):
        if self.cancel is not None and self.cancel.is_set():
            return True
        if time.monotonic() >= self.deadline:
            self.expired = True
        return self.expired

    def check(self):
        """已取消抛 _Cancelled；超过时限抛 ProjectKeyoptError。"""
        if self.cancel is not None and self.cancel.is_set():
            raise _Cancelled()
        if self.expired or time.monotonic() >= self.deadline:
            self.expired = True
            raise ProjectKeyoptError(f'超过单工程时限 {self.seconds} 秒，已停止；原工程未改动')


# ---------------------------------------------------------------------------
# Spine 命令行
# ---------------------------------------------------------------------------
_ERROR_START = re.compile(r'^\s*(?:ERROR(?:\s|:)|Exception in thread\b)|Spine integrity check failed', re.I)
_EXCEPTION = re.compile(r'\b(?:[a-z_$][\w$]*\.)+[A-Z][\w$]*(?:Exception|Error)\b')
_CONTINUE = re.compile(r'^\s*(?:at\s|\.\.\.\s*\d+\s+more\b|Caused by:|Suppressed:)')
_CAUSED = re.compile(r'^\s*Caused by:')
_COMPLETE = re.compile(r'^\s*Complete\.\s*$', re.M)
_LICENSE = re.compile(r'licen[cs]e|activat|授权|激活', re.I)


def _error_blocks(text):
    """把日志切成错误块（每块是若干行）。

    ERROR 开头的行总是开启新块；块内的空行、堆栈行（at … / Caused by: …）和异常行接在当前块后面；
    不在块内时，异常行或 Caused by: 也会开启新块；其他行结束当前块。
    """
    blocks, current = [], None
    for line in text.splitlines():
        if _ERROR_START.search(line):
            current = [line]
            blocks.append(current)
        elif current is not None and (not line.strip() or _CONTINUE.match(line) or _EXCEPTION.search(line)):
            current.append(line)
        elif _EXCEPTION.search(line) or _CAUSED.match(line):
            current = [line]
            blocks.append(current)
        else:
            current = None
    return blocks


def _cli_problem(returncode, text):
    """判断一次命令行调用是否失败：成功返回 ''，失败返回“原因”或“原因\\n详情”。

    依次检查退出码、日志里有没有 Complete.、有没有错误块。欢迎页数据下载失败这类与本任务无关的
    错误块（含 welcome 字样）不计入；Spine 打不开工程时退出码可能仍是 0，所以三项都要看。
    """
    real = [block for block in _error_blocks(text) if 'welcome' not in '\n'.join(block).lower()]
    if returncode:
        reason = f'Spine 退出码 {returncode}'
    elif not _COMPLETE.search(text):
        reason = 'Spine 没有正常结束（日志里没有 Complete.）'
    elif real:
        reason = 'Spine 日志里有错误'
    else:
        return ''
    lines = [line.strip() for block in real for line in block if line.strip()]
    if _LICENSE.search('\n'.join(lines)):
        reason = 'Spine 授权或激活失败，请在 Spine 中检查授权'
    detail = [lines[0][:300]] if lines else []
    caused = [line[:300] for line in lines if _CAUSED.match(line)]
    if caused and caused[-1] not in detail:
        detail.append(caused[-1])
    if not detail:
        tail = [line.strip() for line in text.splitlines() if line.strip()]
        detail = [tail[-1][:300]] if tail else []
    return '\n'.join([reason, *detail])


def _prune_logs(root, keep):
    """只保留 root 里最新的 keep 份精简工程日志（文件名以时间开头，按名字排序即按时间），删不掉时忽略。

    只认 keyopt-<日期>-<时间>-<8 位十六进制>.log，同目录里 spine_export 等其他日志不受影响。
    """
    try:
        names = sorted(name for name in os.listdir(root) if _LOG_NAME.fullmatch(name))
    except OSError:
        return
    for name in names[:max(0, len(names)-keep)]:
        try:
            os.unlink(os.path.join(root, name))
        except OSError:
            pass


def _new_log_path():
    """本工程的命令行日志：%LOCALAPPDATA%\\LumiPin\\logs\\spine\\keyopt-<时间>-<随机>.log（只在失败时保留）。

    新建前先清理旧日志，连同这一份最多保留 _LOG_KEEP 份。
    """
    local = os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Local')
    root = os.path.join(local, 'LumiPin', 'logs', 'spine')
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        root = tempfile.gettempdir()
    _prune_logs(root, _LOG_KEEP-1)
    return os.path.join(root, f'keyopt-{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:8]}.log')


def _run_cli(exe, version, args, budget, log_path, cwd, action, tick):
    """运行一次 Spine 命令行并等待结束；取消、超时或出错时停止本次启动的整个进程树。

    - 日志追加写入 log_path：先写一行说明再记下起点，只判定本次调用新增的内容。
    - tick(已用秒数) 大约每秒调用一次，用来推进进度。
    - 失败时抛 ProjectKeyoptError('{action}失败：原因\\n详情\\n日志：路径')。
    """
    command = [str(exe), '-u', str(version), *[str(arg) for arg in args]]
    with open(log_path, 'ab', buffering=0) as log:
        log.write(f'\n==== {action}：{subprocess.list2cmdline(command)}\n'.encode('utf-8'))
        start = log.tell()
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(cwd))
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW | 0x4    # CREATE_SUSPENDED：加入 Job 后再恢复
        else:
            kwargs['start_new_session'] = True
        try:
            proc = subprocess.Popen(command, **kwargs)
        except OSError as exc:
            raise ProjectKeyoptError(f'无法启动 Spine：{exc.strerror or exc}') from exc
        job = None
        try:
            if os.name == 'nt':
                try:
                    job = _WindowsJob(proc)
                except (OSError, RuntimeError) as exc:
                    raise ProjectKeyoptError(f'无法启动 Spine：{exc}') from exc
            started, shown = time.monotonic(), 0
            while proc.poll() is None:
                budget.check()
                elapsed = time.monotonic()-started
                if elapsed >= shown+1:
                    shown = int(elapsed)
                    tick(elapsed)
                if os.path.getsize(log_path) > _LOG_LIMIT:
                    raise ProjectKeyoptError(f'{action}失败：Spine 日志超过 32 MiB，已停止\n日志：{log_path}')
                time.sleep(_POLL)
        finally:
            _stop_process(proc, job)
    budget.check()
    with open(log_path, 'rb') as stream:
        stream.seek(start)
        text = stream.read().decode('utf-8', 'replace')
    problem = _cli_problem(proc.returncode, text)
    if problem:
        raise ProjectKeyoptError(f'{action}失败：{problem}\n日志：{log_path}')


# ---------------------------------------------------------------------------
# 单个工程
# ---------------------------------------------------------------------------
@dataclass
class _SkeletonOutcome:
    """单个骨架的精简结果；error 非空表示没有精简、已原样保留导出数据。"""
    name: str                   # 骨架名（= 文件名去掉 .skel）
    file: str                   # 导出 / 精简目录里的文件名
    keys_before: int = 0
    keys_after: int = 0
    size_before: int = 0
    size_after: int = 0
    max_world_px: float = 0.0
    max_color: float = 0.0
    warnings: list = field(default_factory=list)
    error: str = ''
    parsed: bool = False        # 本工具能否读取这份数据；读不了的骨架无法复核，只给出提示


def _check_writable(folder):
    """在原工程所在文件夹试写一个临时文件，确认之后能发布新工程；只删除自己创建的文件。"""
    probe = os.path.join(folder, f'{_TEMP_PREFIX}{uuid.uuid4().hex[:8]}.tmp')
    try:
        handle = open(probe, 'xb')
    except OSError as exc:
        reason = exc.strerror or str(exc) or type(exc).__name__
        raise ProjectKeyoptError(f'原工程所在文件夹无法写入新文件（{reason}），请检查文件夹权限或只读设置') from exc
    handle.close()
    try:
        os.unlink(probe)
    except OSError:
        pass


def _exported_skeletons(folder, label):
    """导出目录里的骨架文件名（骨架名 + .skel），按名字排序；没有骨架、出现子文件夹或名字不合规时报错。"""
    try:
        entries = sorted(os.listdir(folder))
    except FileNotFoundError:
        entries = []
    if any(os.path.isdir(os.path.join(folder, entry)) for entry in entries):
        raise ProjectKeyoptError(f'{label}时得到了子文件夹（骨架名里可能含有 /），暂不支持这类工程')
    files = [entry for entry in entries
             if entry.lower().endswith('.skel') and os.path.isfile(os.path.join(folder, entry))]
    if not files:
        raise ProjectKeyoptError(f'{label}没有得到任何骨架文件')
    try:
        _validate_names([entry[:-len('.skel')] for entry in files])
    except RuntimeError as exc:
        raise ProjectKeyoptError(str(exc)) from exc
    return files


def _simplify_all(fmt, engine, files, export_dir, out_dir, tolerance, budget, step, lo, hi):
    """逐个精简导出的骨架，结果写到 out_dir（文件名不变）；进度在 lo~hi 之间按骨架均分。

    单个骨架读取失败或精简出错时原样复制导出数据并记录原因；读写文件出错（OSError）直接上抛。
    """
    outcomes, total = [], len(files)
    for order, file in enumerate(files):
        name = file[:-len('.skel')]
        begin, width = lo+(hi-lo)*order/total, (hi-lo)/total
        label = f'{name} · ' if total > 1 else ''
        source, target = os.path.join(export_dir, file), os.path.join(out_dir, file)
        item = _SkeletonOutcome(name, file, size_before=os.path.getsize(source))
        step(f'{label}读取骨架数据', begin)

        def relay(fraction, message='', begin=begin, width=width, label=label):
            # 引擎的进度为本骨架内 0~1，非有限值按 0 处理
            try:
                value = float(fraction)
            except (TypeError, ValueError):
                value = 0.0
            value = min(1.0, max(0.0, value)) if math.isfinite(value) else 0.0
            step(f'{label}{message or "精简关键帧"}', begin+width*value)

        try:
            data = fmt.load_spine_data(source)
            item.parsed = True
            item.keys_before = int(data.key_count())
            report = engine.optimize_skeleton(data, tolerance, cancel=budget, progress=relay,
                                              color_tolerance=COLOR_TOL)
            payload = bytes(data.encode())
        except engine.OptimizeCancelled:
            budget.check()
            raise _Cancelled() from None
        except OSError:
            raise
        except Exception as exc:
            item.error = _error_text(exc)
            shutil.copyfile(source, target)
            item.keys_after, item.size_after = item.keys_before, item.size_before
        else:
            with open(target, 'wb') as stream:
                stream.write(payload)
            item.keys_after, item.size_after = int(data.key_count()), len(payload)
            item.max_world_px, item.max_color = float(report.max_world_px), float(report.max_color)
            item.warnings = [str(text) for text in (report.warnings or ())]
        outcomes.append(item)
        budget.check()
    return outcomes


def _fill_empty_dirs(fmt, folder, outcomes):
    """导入前把空的图片 / 音频目录改成“./”，直接改写 folder 里的骨架文件。

    Spine 3.8 导入二进制数据时，会把空目录填成数据所在文件夹（这里是临时目录，新工程发布后就指向一个
    不存在的位置）；“./”导入后原样保存，和空值一样按工程所在文件夹解析，再导出时图片目录仍写成空。
    读不了头部的数据原样保留，复核时由头部比对给出提示。
    """
    for item in outcomes:
        path = os.path.join(folder, item.file)
        with open(path, 'rb') as stream:
            raw = stream.read()
        try:
            data, changed = fmt.fill_empty_binary_paths(raw)
        except ValueError:
            continue
        if changed:
            with open(path, 'wb') as stream:
                stream.write(data)


def _norm_dir(value):
    """比较 images / audio 目录用：统一分隔符并规范化，'.' 与空白都视为空。"""
    text = str(value or '').strip().replace('\\', '/')
    if not text:
        return ''
    text = posixpath.normpath(text)
    return '' if text == '.' else text


def _header_notes(expected, actual, prefix):
    """新工程导出数据的头部与精简结果不同（只影响编辑器设置，不影响动画）时给出提示。"""
    notes = []
    for label, a, b in (('图片目录', expected.images_path, actual.images_path),
                        ('音频目录', expected.audio_path, actual.audio_path)):
        if _norm_dir(a) != _norm_dir(b):
            notes.append(f'{prefix}新工程的{label}为“{b or "空"}”（原为“{a or "空"}”），请在 Spine 里确认')
    if expected.fps != actual.fps:
        def text(value):
            return '未设置' if value is None else f'{value:g}'
        notes.append(f'{prefix}新工程的帧率设置为 {text(actual.fps)}（原为 {text(expected.fps)}）')
    return notes


def _verify(fmt, outcomes, simplified_dir, verify_dir, version, project):
    """复核：新工程的导出结果必须与精简结果语义一致；返回提示列表，不一致时抛 ProjectKeyoptError。"""
    names = set(_exported_skeletons(verify_dir, '复核导出'))
    expected = {item.file for item in outcomes}
    if names != expected:
        parts = []
        missing, extra = sorted(expected-names), sorted(names-expected)
        if missing:
            parts.append('缺少骨架 '+'、'.join(file[:-len('.skel')] for file in missing))
        if extra:
            parts.append('多出骨架 '+'、'.join(file[:-len('.skel')] for file in extra))
        raise ProjectKeyoptError('复核未通过，未生成新工程：'+'；'.join(parts))
    problems, notes = [], []
    for item in outcomes:
        prefix = f'骨架 {item.name}：' if len(outcomes) > 1 else ''
        if not item.parsed:
            notes.append(f'{prefix}本工具读不了这份数据，无法复核，已原样保留')
            continue
        try:
            wanted = fmt.load_spine_data(os.path.join(simplified_dir, item.file))
            actual = fmt.load_spine_data(os.path.join(verify_dir, item.file))
        except (OSError, ValueError) as exc:
            problems.append(f'{prefix}无法读取复核数据（{exc}）')
            continue
        problems += [prefix+text for text in _compare_data(wanted, actual)]
        notes += _header_notes(wanted, actual, prefix)
    if problems:
        more = f'等 {len(problems)} 处' if len(problems) > _MAX_DIFFS else ''
        raise ProjectKeyoptError('复核未通过，未生成新工程：'+'；'.join(problems[:_MAX_DIFFS])+more)
    saved = sniff_project_version(project)
    if not _is_38(saved):
        raise ProjectKeyoptError(f'复核未通过，未生成新工程：新工程的版本不是 3.8（{saved or "未识别出版本"}）')
    if saved != version:
        notes.append(f'新工程由 Spine {saved} 保存（原工程为 {version}），请用 {saved} 或更新的 3.8 版本打开')
    return notes


def _claim(temp, target):
    """把临时文件改名为 target；target 已被占用时返回 False（换下一个编号），任何情况下都不覆盖已有文件。"""
    for attempt in range(_PUBLISH_RETRIES+1):
        try:
            if os.name == 'nt':
                os.rename(temp, target)     # Windows 的 rename 在目标已存在时报 FileExistsError
            else:
                os.link(temp, target)       # 其他系统用硬链接，目标已存在时同样报 FileExistsError
            return True
        except FileExistsError:
            return False
        except PermissionError:
            if attempt >= _PUBLISH_RETRIES:
                raise
            time.sleep(_PUBLISH_DELAY)
    return False


def _publish(project, folder, stem):
    """把新工程写到原工程旁：先写同目录临时文件并 fsync，再改名为第一个未被占用的名字，返回最终路径。"""
    handle, temp = tempfile.mkstemp(dir=folder, prefix=_TEMP_PREFIX, suffix='.tmp')
    try:
        with os.fdopen(handle, 'wb') as out, open(project, 'rb') as source:
            shutil.copyfileobj(source, out, 1024*1024)
            out.flush()
            os.fsync(out.fileno())
        for number in range(1, _MAX_NUMBER+1):
            suffix = PROJECT_SUFFIX if number == 1 else f'{PROJECT_SUFFIX}_{number}'
            target = os.path.join(folder, f'{stem}{suffix}.spine')
            if not os.path.lexists(target) and _claim(temp, target):
                return target
        raise ProjectKeyoptError(f'原工程旁的“{stem}{PROJECT_SUFFIX}”系列文件已经编到 {_MAX_NUMBER}，'
                                 '请先整理旧的精简工程再试')
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass


def _remove_tree(path):
    """删除临时目录；Spine 进程刚结束时文件可能还被占用，依次等 0.5、1、2 秒后再删，最多删 4 次。"""
    for delay in (0.5, 1.0, 2.0, None):
        shutil.rmtree(path, ignore_errors=True)
        if delay is None or not os.path.exists(path):
            return
        time.sleep(delay)


def _sweep_stale_work_dirs():
    """清理系统临时目录里残留的处理目录（上次异常退出时没删掉的）。

    只删除名字以 _WORK_PREFIX 开头、最后修改时间早于 _STALE_SECONDS 之前的普通文件夹；
    符号链接、目录联接（junction）和文件都不碰，删不掉时忽略。
    """
    cutoff = time.time()-_STALE_SECONDS
    try:
        with os.scandir(tempfile.gettempdir()) as entries:
            stale = []
            for entry in entries:
                try:
                    if (entry.name.startswith(_WORK_PREFIX) and not entry.is_symlink()
                            and not getattr(entry, 'is_junction', lambda: False)()
                            and entry.is_dir(follow_symlinks=False)
                            and entry.stat(follow_symlinks=False).st_mtime < cutoff):
                        stale.append(entry.path)
                except OSError:
                    continue
    except OSError:
        return
    for path in stale:
        shutil.rmtree(path, ignore_errors=True)


def _build_result(source, target, folder, outcomes, notes, verify_notes):
    """汇总各骨架的结果：帧数与体积求和，偏差取最大值；提示去重并按“版本 → 未精简 → 引擎 → 复核”排列。"""
    multi = len(outcomes) > 1
    warnings = list(notes)
    warnings += [f'骨架 {item.name} 未精简，已原样保留：{item.error}' for item in outcomes if item.error]
    for item in outcomes:
        warnings += [f'骨架 {item.name}：{text}' if multi else text for text in item.warnings]
    warnings += verify_notes
    details = tuple(f'{item.name}：未精简，已原样保留' if item.error else
                    f'{item.name}：帧 {item.keys_before}→{item.keys_after} · {item.max_world_px:.2f} px · '
                    f'颜色 {item.max_color:.2f}/255' for item in outcomes)
    return KeyoptFileResult(source, 'success', output=target, output_dir=folder,
                            keys_before=sum(item.keys_before for item in outcomes),
                            keys_after=sum(item.keys_after for item in outcomes),
                            size_before=sum(item.size_before for item in outcomes),
                            size_after=sum(item.size_after for item in outcomes),
                            max_world_px=max(item.max_world_px for item in outcomes),
                            max_color=max(item.max_color for item in outcomes),
                            warnings=tuple(dict.fromkeys(warnings)), details=details)


def _process_project(fmt, engine, source, exe, tolerance, budget, step, updates=None):
    """单个工程：检查 → 导出 → 精简 → 生成新工程 → 复核 → 发布。异常交给 _run_one_project 归类。

    进度区间：检查 0~0.02，导出 0.02~0.2，精简 0.2~0.6，生成 0.6~0.78，复核 0.78~0.93，比对 0.93，发布 0.95~1。
    成功或取消时删除命令行日志；其他失败时如果已经写过日志就保留，并在提示末尾附上日志位置。
    """
    step('检查工程', 0.0)
    path = Path(os.path.abspath(source))
    if not path.is_file():
        raise ProjectKeyoptError('找不到工程文件，可能已被移动或删除')
    version = sniff_project_version(path)
    if not _is_38(version):
        found = f'检测到 {version}' if version else '未识别出工程版本'
        raise ProjectKeyoptError(f'只支持 Spine 3.8 保存的工程（{found}）')
    editor, editor_note = resolve_editor_version(version, updates)
    folder = str(path.parent)
    _check_writable(folder)
    budget.check()
    log_path, work, keep_log = _new_log_path(), tempfile.mkdtemp(prefix=_WORK_PREFIX), True
    try:
        source_dir, simplified_dir, project_dir = (os.path.join(work, name)
                                                   for name in ('source', 'simplified', 'project'))
        for item in (source_dir, simplified_dir, project_dir):
            os.mkdir(item)
        copy = os.path.join(source_dir, 'source.spine')
        shutil.copyfile(path, copy)
        export_dir, verify_dir = os.path.join(work, 'export'), os.path.join(work, 'verify')
        project = os.path.join(project_dir, 'project.spine')
        settings = os.path.join(work, 'export.json')
        with open(settings, 'w', encoding='utf-8') as stream:
            json.dump(EXPORT_SETTINGS, stream)

        def cli(action, args, lo, hi):
            step(f'正在{action}', lo)

            def tick(elapsed):
                step(f'正在{action} · 已用 {int(elapsed)} 秒',
                     lo+(hi-lo)*0.9*min(1.0, elapsed/_EXPECTED_SECONDS))
            _run_cli(exe, editor, args, budget, log_path, work, action, tick)

        cli('导出骨架数据', ['-i', copy, '-o', export_dir, '-e', settings], 0.02, 0.2)
        files = _exported_skeletons(export_dir, '导出')
        outcomes = _simplify_all(fmt, engine, files, export_dir, simplified_dir, tolerance, budget, step, 0.2, 0.6)
        if all(item.error for item in outcomes):
            raise ProjectKeyoptError(f'全部骨架都无法精简，未生成新工程：{outcomes[0].error}')
        _fill_empty_dirs(fmt, simplified_dir, outcomes)
        cli('生成新工程', ['-i', simplified_dir, '-o', project, '-r'], 0.6, 0.78)
        if not os.path.isfile(project) or os.path.getsize(project) == 0:
            raise ProjectKeyoptError('生成新工程失败：Spine 没有写出工程文件')
        cli('复核新工程', ['-i', project, '-o', verify_dir, '-e', settings], 0.78, 0.93)
        step('比对复核结果', 0.93)
        verify_notes = _verify(fmt, outcomes, simplified_dir, verify_dir, version, project)
        budget.check()
        step('发布新工程', 0.95)
        target = _publish(project, folder, path.stem)
        keep_log = False
        return _build_result(str(source), target, folder, outcomes, [editor_note] if editor_note else [],
                             verify_notes)
    except _Cancelled:
        keep_log = False
        raise
    except Exception as exc:
        # 已经写过日志的失败（取消除外）保留日志，并在提示末尾附上位置；命令行失败的提示里已经带了，不重复
        text = _failure_text(exc)
        if '\n日志：' in text or not os.path.isfile(log_path):
            raise
        raise ProjectKeyoptError(f'{text}\n日志：{log_path}') from exc
    finally:
        _remove_tree(work)
        if not keep_log:
            try:
                os.unlink(log_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 语义比对（复核用）
# ---------------------------------------------------------------------------
_BONE_KINDS = ('rotate', 'translate', 'scale', 'shear')
_SLOT_KINDS = ('color', 'twoColor', 'attachment')
_CONSTRAINT_KINDS = ('ik', 'transform', 'pathPosition', 'pathSpacing', 'pathMix')
_ATTACHMENT_FIELDS = ('type', 'name', 'x', 'y', 'rotation', 'scale_x', 'scale_y', 'width', 'height',
                      'vertex_count', 'parent_skin', 'parent_key', 'inherit_deform')


def _same_entry(a, b):
    """骨骼 / 插槽 / 约束是否一致：dataclass 字段与其余 setup 数据（extra，不参与 ==）都要相同。"""
    return a == b and (a is None or a.extra == b.extra)


def _triangle_key(raw):
    """mesh 三角形（大端 short 数组的原始字节）与排列顺序无关的写法。

    Spine 导入时会调整三角形的排列顺序和三角形内的起始顶点（绕向不变）：每个三角形取字典序最小的轮换，
    再整体排序。字节数不是 6 的倍数时原样返回。
    """
    import numpy as np
    if len(raw) % 6:
        return raw
    rows = np.frombuffer(raw, dtype='>i2').reshape(-1, 3).tolist()
    return tuple(sorted(min(tuple(row[k:]+row[:k]) for k in range(3)) for row in rows))


def _attachment_extra(att):
    """附件的其余 setup 数据（extra）；mesh 的三角形换成与排列顺序无关的写法，其余各项原样比较。"""
    extra = att.extra
    if att.type == 'mesh' and len(extra) > 3 and isinstance(extra[3], bytes):
        return extra[:3]+(_triangle_key(extra[3]),)+extra[4:]
    return extra


def _skin_name(data, skin):
    """附件 / deform 的 skin：二进制数据里是下标，JSON 里是名字；统一换成名字。"""
    if isinstance(skin, int) and 0 <= skin < len(data.skins):
        return data.skins[skin]
    return skin


def _influence_order(a, b):
    """带权重顶点的影响配对：返回下标数组 order，使 b 的第 order[i] 个影响与 a 的第 i 个影响属于同一顶点、同一骨骼。

    Spine 导入时会调整同一顶点内各影响的顺序（数值不变）；顶点数或影响数不同、或配不上时返回 None。
    """
    import numpy as np
    if a.vertex_count != b.vertex_count or len(a.inf_bone) != len(b.inf_bone):
        return None
    pending = {}
    for index, key in enumerate(zip(b.inf_vertex.tolist(), b.inf_bone.tolist())):
        pending.setdefault(key, []).append(index)
    order = []
    for key in zip(a.inf_vertex.tolist(), a.inf_bone.tolist()):
        queue = pending.get(key)
        if not queue:
            return None
        order.append(queue.pop(0))
    return np.asarray(order, dtype=np.intp)


def _same_geometry(a, b):
    """两个附件的 setup 顶点是否一致（带权重时允许影响顺序不同）。"""
    import numpy as np
    if a is None or b is None:
        return a is b
    if a.weighted != b.weighted or a.vertex_count != b.vertex_count:
        return False
    if not a.weighted:
        return bool(np.array_equal(a.points, b.points))
    order = _influence_order(a, b)
    return (order is not None and bool(np.array_equal(a.inf_xy, b.inf_xy[order]))
            and bool(np.array_equal(a.inf_w, b.inf_w[order])))


def _event_token(fmt, data, token):
    """event 帧：开头的事件下标换成事件名（导入后事件的定义顺序可能变化），其余字节原样比较。"""
    if not isinstance(token, (bytes, bytearray)):
        return token
    reader = fmt._Reader(bytes(token))
    try:
        index = reader.varint()
    except fmt.SpineFormatError:
        return bytes(token)
    names = data.event_names
    return (names[index] if 0 <= index < len(names) else index, bytes(token[reader.pos:]))


def _draw_order(fmt, data, token):
    """drawOrder 帧 → 完整的绘制顺序（按 3.8 运行时的算法展开）；内容不合规时退回原始字节比较。"""
    if not isinstance(token, (bytes, bytearray)):
        return token
    raw, size = bytes(token), len(data.slots)
    reader = fmt._Reader(raw)
    order, unchanged, original = [-1]*size, [], 0
    try:
        for _ in range(reader.varint()):
            slot, offset = reader.varint(), reader.varint()
            if not original <= slot < size:
                return raw
            unchanged.extend(range(original, slot))
            place = slot+offset
            if not 0 <= place < size or order[place] != -1:
                return raw
            order[place], original = slot, slot+1
    except fmt.SpineFormatError:
        return raw
    unchanged.extend(range(original, size))
    for place in range(size-1, -1, -1):
        if order[place] == -1:
            if not unchanged:
                return raw
            order[place] = unchanged.pop()
    return tuple(order)


def _channel_key(data, channel):
    """时间轴的身份：按骨骼 / 插槽 / 约束 / 附件的名字，而不是下标或在动画里的排列位置。"""
    kind, target = channel.kind, channel.target
    if kind in _BONE_KINDS:
        return (kind, data.bones[target].name)
    if kind in _SLOT_KINDS:
        return (kind, data.slots[target].name)
    if kind in _CONSTRAINT_KINDS:
        constraint = data.constraints[target]
        return (kind, constraint.kind, constraint.name)
    if kind == 'deform':
        skin, slot, key = target
        return (kind, _skin_name(data, skin), data.slots[slot].name, key)
    return (kind,)


def _channel_groups(data, animation):
    """动画的时间轴按身份分组（同一身份出现多次时保持原顺序，按出现次序配对）。"""
    groups = {}
    for channel in animation.channels:
        groups.setdefault(_channel_key(data, channel), []).append(channel)
    return groups


def _channel_diff(fmt, expected, actual, a, b):
    """两条同身份时间轴的差异说明；一致时返回 ''。"""
    import numpy as np
    if len(a.times) != len(b.times):
        return f'帧数不同（{len(a.times)} / {len(b.times)}）'
    if not np.array_equal(a.times, b.times):
        return '帧时间不同'
    if a.kind == 'event':
        same = [_event_token(fmt, expected, v) for v in a.values] == [_event_token(fmt, actual, v) for v in b.values]
    elif a.kind == 'drawOrder':
        same = [_draw_order(fmt, expected, v) for v in a.values] == [_draw_order(fmt, actual, v) for v in b.values]
    elif a.kind == 'attachment':
        same = list(a.values) == list(b.values)
    elif a.kind == 'deform' and a.values.shape == b.values.shape:
        ga, gb = expected.deform_geometry(a), actual.deform_geometry(b)
        if ga.weighted and gb.weighted:
            order = _influence_order(ga, gb)
            rows = len(a.times)
            same = order is not None and bool(np.array_equal(a.values.reshape(rows, -1, 2),
                                                             b.values.reshape(rows, -1, 2)[:, order]))
        else:
            same = ga.weighted == gb.weighted and bool(np.array_equal(a.values, b.values))
    else:
        same = bool(np.array_equal(a.values, b.values))
    if not same:
        return '数值不同'
    if list(a.curves) != list(b.curves):
        return '曲线不同'
    if (a.steps or None) != (b.steps or None):
        return 'IK 弯曲方向 / 压缩 / 拉伸设置不同'
    return ''


def _describe(key):
    """时间轴身份 → 提示里的说明，例如“translate 骨骼 root”。"""
    kind = key[0]
    if kind in _BONE_KINDS:
        return f'{kind} 骨骼 {key[1]}'
    if kind in _SLOT_KINDS:
        return f'{kind} 插槽 {key[1]}'
    if kind in _CONSTRAINT_KINDS:
        return f'{kind} 约束 {key[2]}'
    if kind == 'deform':
        return f'deform {key[1]}/{key[2]}/{key[3]}'
    return kind


def _compare_data(expected, actual, limit=_MAX_DIFFS):
    """语义比对两份导出数据，返回差异说明列表（最多 limit 条，空列表表示一致）。

    允许的差异：动画内时间轴的排列顺序、约束 / skin / 事件的定义顺序、skin 成员列表的顺序、
    带权重顶点内各影响的顺序、mesh 三角形的排列顺序与起始顶点（绕向不变）；其余内容必须完全一致：
    骨骼与插槽的顺序和全部 setup 设置、约束设置、skin 成员、附件（含 UV、三角形、颜色等）、事件默认值，
    以及动画的帧时间、数值、曲线和事件内容。
    """
    import spine38_format as fmt
    diffs = []

    def add(text):
        diffs.append(text)
        return len(diffs) >= limit

    for label, left, right in (('骨骼', expected.bones, actual.bones), ('插槽', expected.slots, actual.slots)):
        if len(left) != len(right):
            return [f'{label}数量不同（{len(left)} / {len(right)}）']
        for a, b in zip(left, right):
            if not _same_entry(a, b):
                return [f'{label} {a.name} 的设置不同']
    by_name = [{(item.kind, item.name): item for item in data.constraints} for data in (expected, actual)]
    if all(len(table) == len(data.constraints) for table, data in zip(by_name, (expected, actual))):
        for key in sorted(set(by_name[0]) | set(by_name[1])):
            if not _same_entry(by_name[0].get(key), by_name[1].get(key)) and add(f'约束 {key[1]} 不同'):
                return diffs
    elif (len(expected.constraints) != len(actual.constraints)
          or not all(map(_same_entry, expected.constraints, actual.constraints))) and add('约束不同'):
        return diffs
    if set(expected.skins) != set(actual.skins) and add('skin 列表不同'):
        return diffs
    members = [{name: tuple(map(Counter, value)) for name, value in data.skin_members.items()}
               for data in (expected, actual)]
    for name in sorted(set(members[0]) & set(members[1]), key=str):
        if members[0][name] != members[1][name] and add(f'skin {name} 的骨骼 / 约束列表不同'):
            return diffs
    if set(expected.event_names) != set(actual.event_names) and add('事件列表不同'):
        return diffs
    defaults = [dict(zip(data.event_names, data.event_values)) for data in (expected, actual)]
    for name in sorted(set(defaults[0]) & set(defaults[1]), key=str):
        if defaults[0][name] != defaults[1][name] and add(f'事件 {name} 的默认值不同'):
            return diffs
    tables = [{(_skin_name(data, att.skin), data.slots[att.slot].name, att.key): att for att in data.attachments}
              for data in (expected, actual)]
    for key in sorted(set(tables[0]) | set(tables[1]), key=str):
        a, b = tables[0].get(key), tables[1].get(key)
        where = f'附件 {key[0]}/{key[1]}/{key[2]}'
        if a is None or b is None:
            if add(f'{where} {"缺失" if b is None else "多出"}'):
                return diffs
            continue
        if (any(getattr(a, name) != getattr(b, name) for name in _ATTACHMENT_FIELDS)
                or _attachment_extra(a) != _attachment_extra(b)):
            if add(f'{where} 的设置不同'):
                return diffs
        elif a.type != 'linkedmesh' and not _same_geometry(a.geometry, b.geometry):
            if add(f'{where} 的顶点不同'):
                return diffs
    animations = [{item.name: item for item in data.animations} for data in (expected, actual)]
    for name in sorted(set(animations[0]) | set(animations[1])):
        a, b = animations[0].get(name), animations[1].get(name)
        if a is None or b is None:
            if add(f'动画 {name} {"缺失" if b is None else "多出"}'):
                return diffs
            continue
        groups = (_channel_groups(expected, a), _channel_groups(actual, b))
        for key in sorted(set(groups[0]) | set(groups[1]), key=str):
            left, right = groups[0].get(key, []), groups[1].get(key, [])
            if len(left) != len(right):
                if add(f'动画 {name} 的 {_describe(key)} 时间轴{"缺失" if len(left) > len(right) else "多出"}'):
                    return diffs
                continue
            for ca, cb in zip(left, right):
                problem = _channel_diff(fmt, expected, actual, ca, cb)
                if problem and add(f'动画 {name} 的 {_describe(key)} {problem}'):
                    return diffs
    return diffs


# ---------------------------------------------------------------------------
# 批处理
# ---------------------------------------------------------------------------
def _check_environment():
    """Windows 环境变量缺失时 Spine 可能把版本缓存写到错误位置，提前停止（文案与 spine_bake 一致）。"""
    if os.name != 'nt':
        return
    missing = [key for key in _REQUIRED_ENV if not os.environ.get(key)]
    if missing:
        raise ValueError('当前进程的 Windows 环境不完整，已停止以保护 Spine 版本缓存。请从正常桌面入口启动 LumiPin；缺少：'
                         +'、'.join(missing))


def _find_spine(explicit='', settings_file=None):
    """查找 Spine.com，规则与 spine_bake.resolve_environment 相同。

    高级设置里指定了路径就只看它；否则依次查 SpineBake 独立程序的设置（%APPDATA%\\SpineBake\\settings.json
    的 spine 键）→ PATH → Program Files → LocalAppData。只接受已存在的、文件名为 Spine.com 的绝对路径。
    """
    legacy = ''
    if not explicit:
        settings = Path(settings_file) if settings_file else (
            Path(os.environ.get('APPDATA', str(Path.home()/'AppData/Roaming')))/'SpineBake/settings.json')
        try:
            value = read_json(settings, 65536)
            if isinstance(value, dict):
                legacy = value.get('spine', '')
        except (OSError, ValueError):
            pass
    program_files = Path(os.environ.get('ProgramFiles', 'C:/Program Files'))
    local = Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData/Local')))
    candidates = [explicit] if explicit else [legacy, shutil.which('Spine.com'), program_files/'Spine/Spine.com',
                                              local/'Spine/Spine.com']
    for raw in candidates:
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            continue
        path = Path(os.path.expandvars(str(raw).strip().strip('"'))).expanduser()
        if path.is_absolute() and path.name.casefold() == 'spine.com' and path.is_file():
            return path
    raise ValueError('未找到 Spine.com，请在高级设置指定已安装的程序；不会安装或下载依赖')


def _failure_text(exc):
    """异常 → 显示给用户的失败原因。

    ProjectKeyoptError（RuntimeError）与版本选择的 ValueError 都是写给用户看的完整提示，原样使用；
    其他异常交给 _error_text：OSError → “无法读写文件”；MemoryError → 内存不足；其他写成“内部错误（类型名）”。
    """
    if isinstance(exc, (RuntimeError, ValueError)):
        return str(exc) or type(exc).__name__
    return _error_text(exc)


def _run_one_project(fmt, engine, index, path, exe, tolerance, timeout, cancel, emit, updates):
    """处理单个工程并把异常归类为 failed / cancelled；同一工程内的 fraction 单调不减。"""
    last = 0.0

    def step(message, fraction):
        nonlocal last
        last = max(last, min(1.0, fraction))
        emit({'index': index, 'message': message, 'fraction': last})

    try:
        return _process_project(fmt, engine, path, exe, tolerance, _Budget(cancel, timeout), step, updates)
    except _Cancelled:
        return KeyoptFileResult(path, 'cancelled', error='已取消')
    except Exception as exc:
        return KeyoptFileResult(path, 'failed', error=_failure_text(exc))


def run_project_batch(paths, options, cancel=None, progress=None, updates=None, settings_file=None):
    """逐个精简 Spine 3.8 工程，在各自的原工程旁生成新工程；单个工程出错只记失败，不影响后续工程。

    - options：spine_bake.BakeOptions（或带同名属性的对象），用到 quality / spine / timeout。
      quality 取 QUALITY_PX 的键，未知值按 'balanced'；timeout 为单工程时限（1–86400 秒的整数）。
    - 开始前检查 Windows 环境、查找 Spine.com、校验时限，不满足时抛 ValueError，整批都不开始；
      超过 MAX_FILES 个文件同样抛 ValueError。检查通过后先清理系统临时目录里超过 2 天的残留处理目录。
    - progress(event)：进行中 {'index', 'message', 'fraction', 'elapsed'}；
      终态 {'index', 'status', 'result', 'fraction': 1.0, 'message'}。index 为 paths 内的下标。
    - updates / settings_file：版本缓存目录与 SpineBake 设置文件，默认使用本机位置（测试时可替换）。
    """
    paths = tuple(str(path) for path in paths)
    if len(paths) > MAX_FILES:
        raise ValueError(f'每批最多 {MAX_FILES} 个文件，请分批处理')
    if not paths:
        return KeyoptBatchResult(())
    _check_environment()
    exe = _find_spine(getattr(options, 'spine', '') or '', settings_file)
    timeout = getattr(options, 'timeout', 1800)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 86400:
        raise ValueError('单工程超时须为 1–86400 秒')
    quality = getattr(options, 'quality', 'balanced')
    tolerance = QUALITY_PX[quality if isinstance(quality, str) and quality in QUALITY_PX else 'balanced']
    try:
        # 读写与算法模块依赖 numpy，只在真正处理时加载，保持本模块顶层轻量。
        import spine38_format as fmt
        import spine_keyopt_engine as engine
    except ImportError as exc:
        raise RuntimeError(f'无法加载关键帧精简模块：{exc}') from exc
    _sweep_stale_work_dirs()
    started = time.monotonic()

    def emit(event):
        if progress is None:
            return
        event['elapsed'] = time.monotonic()-started
        try:
            progress(event)
        except Exception:
            pass    # 界面回调出错不影响工程处理，结束后界面仍按 result.items 回填

    items, stopped = [], False
    for index, path in enumerate(paths):
        stopped = stopped or (cancel is not None and cancel.is_set())
        if stopped:
            item = KeyoptFileResult(path, 'cancelled', error='未开始')
        else:
            item = _run_one_project(fmt, engine, index, path, exe, tolerance, timeout, cancel, emit, updates)
            stopped = item.status == 'cancelled'
        items.append(item)
        emit({'index': index, 'status': item.status, 'result': item, 'fraction': 1.0,
              'message': '完成' if item.status == 'success' else _summary(item.error)})
    return KeyoptBatchResult(tuple(items))
