"""Spine 3.8 关键帧精简与「烘焙 / 精简」混合队列。

接口约定（界面层只依赖这里列出的名字）：
- ``is_spine_data_path(path)``：是否为可精简的 3.8 导出数据（.skel / .skel.bytes / .json）。
- ``KeyoptFileResult`` / ``KeyoptBatchResult``：精简结果。
- ``SpineBatchResult``：混合队列结果，items 按表格行顺序排列，元素为 KeyoptFileResult 或 BakeFileResult。
- ``run_keyopt_batch(paths, quality, output_directory, cancel, progress)``：仅精简。
- ``run_spine_batch(paths, options, data_directory, cancel, progress, bake_runner, project_runner)``：
  先精简数据文件，再精简 3.8 工程（spine_keyopt_project），最后把其余 .spine 交给烘焙。
"""
import math
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

QUALITY_PX = {'precise': 0.1, 'balanced': 0.5, 'compact': 1.0}
COLOR_TOL = 2 / 255
DATA_SUFFIXES = ('.skel.bytes', '.skel', '.json')
OUTPUT_FOLDER = '关键帧优化'
MAX_FILES = 500


def is_spine_data_path(path, sniff=True):
    """按扩展名识别 3.8 导出数据；.json 额外读取前 4 KB 粗略确认是 Spine 骨架。"""
    name = Path(path).name.lower()
    if not name.endswith(DATA_SUFFIXES):
        return False
    if not sniff:
        return True
    try:
        if not Path(path).is_file():
            return False
        if not name.endswith('.json'):
            return True
        with open(path, 'rb') as stream:
            head = stream.read(4096).decode('utf-8', errors='ignore')
    except OSError:
        return False
    return '"skeleton"' in head and ('"spine"' in head or '"bones"' in head)


def _count(items, *states):
    return sum(getattr(item, 'status', '') in states for item in items)


@dataclass(frozen=True)
class KeyoptFileResult:
    source: str
    status: str                 # 'success' / 'failed' / 'cancelled'
    output: str = ''            # 输出的骨架文件
    output_dir: str = ''
    error: str = ''
    keys_before: int = 0        # 全部帧数（含事件、drawOrder）
    keys_after: int = 0
    size_before: int = 0        # 字节
    size_after: int = 0
    max_world_px: float = 0.0   # 骨骼 / 顶点最大世界坐标偏差（像素）
    max_color: float = 0.0      # 颜色最大偏差（以 1/255 为单位）
    warnings: tuple = ()
    details: tuple = ()         # 精简 .spine 工程时每个骨架一行的明细（skel / json 精简为空）


@dataclass(frozen=True)
class KeyoptBatchResult:
    items: tuple
    error: str = ''

    @property
    def success(self):
        return _count(self.items, 'success', 'ok')

    @property
    def failed(self):
        return _count(self.items, 'failed')

    @property
    def cancelled(self):
        return _count(self.items, 'cancelled')

    @property
    def skipped(self):
        return 0


@dataclass(frozen=True)
class SpineBatchResult:
    items: tuple
    request: str = ''
    error: str = ''
    cleanup_pending: bool = False

    @property
    def success(self):
        return _count(self.items, 'success', 'ok')

    @property
    def failed(self):
        return _count(self.items, 'failed')

    @property
    def cancelled(self):
        return _count(self.items, 'cancelled')

    @property
    def skipped(self):
        return 0


_ATLAS_SUFFIXES = ('.atlas.txt', '.atlas')   # 同名 atlas 的查找顺序：.atlas.txt 优先
_NO_ATLAS = '未找到同名 atlas（.atlas.txt / .atlas），只输出了骨架文件'
_LONG_PREFIX = '\\\\?\\'             # Windows 长路径前缀 \\?\
_LONG_UNC_PREFIX = '\\\\?\\UNC\\'    # 长路径形式的网络路径 \\?\UNC\server\share
_TEMP_PREFIX = '.kopt-'              # 写出时临时文件的固定短前缀（不带原文件名，避免超出文件名长度限制）
_REPLACE_RETRIES = 3                 # os.replace 遇到 PermissionError 时的重试次数（同步盘、杀毒软件可能短暂占用文件）
_REPLACE_DELAY = 0.2                 # 每次重试前等待的秒数


@dataclass
class _Plan:
    """单个文件的输出规划；error 非空表示规划阶段已判失败，不再读取。"""
    source: str                  # 调用方传入的原始路径（结果里原样带回）
    folder: str = ''             # 源文件所在目录（绝对路径）
    out_dir: str = ''
    output: str = ''             # 骨架输出路径（文件名与源文件相同）
    copies: list = field(default_factory=list)      # [(源, 目标)]，atlas 在前、页面图片在后
    warnings: list = field(default_factory=list)    # 规划阶段得到的 I/O 提示
    atlas_missing: bool = False  # 没找到同名 atlas；读取后若是二进制骨架再提示
    error: str = ''


def _output_root(output_directory):
    """自定义输出目录：空白返回 ''（各文件写到源目录下的 OUTPUT_FOLDER）；只接受带盘符或 UNC 的完整路径。

    与 spine_bake.plan_jobs 一致，先展开 %USERPROFILE% 这类环境变量再校验；
    Windows 下 \\导出、C:导出 这类缺盘符或缺根目录的写法仍然算不完整路径。
    """
    text = str(output_directory or '').strip()
    if not text:
        return ''
    text = os.path.expandvars(text)
    if not os.path.isabs(text) or (os.name == 'nt' and not os.path.splitdrive(text)[0]):
        raise ValueError('输出目录请填写完整路径，例如 D:\\导出')
    return os.path.normpath(text)


def _path_key(path):
    r"""比较路径用：解析符号链接 / 联接点，去掉 \\?\ 与 \\?\UNC\ 长路径前缀，再按系统规则统一大小写与分隔符。"""
    real = os.path.realpath(path)
    if real[:len(_LONG_UNC_PREFIX)].upper() == _LONG_UNC_PREFIX:
        real = '\\\\'+real[len(_LONG_UNC_PREFIX):]
    elif real.startswith(_LONG_PREFIX):
        real = real[len(_LONG_PREFIX):]
    return os.path.normcase(real)


def _file_id(path):
    """文件标识 (st_dev, st_ino)；文件不存在、无法访问，或文件系统不提供文件编号（st_ino 为 0）时返回 None。"""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return (info.st_dev, info.st_ino) if info.st_ino else None


def _io_error_text(exc):
    """OSError → “无法读写文件：原因（路径）”；os.replace 出错时优先显示目标路径。"""
    reason = exc.strerror or str(exc) or type(exc).__name__
    name = exc.filename2 or exc.filename
    if isinstance(name, bytes):
        name = os.fsdecode(name)
    return f'无法读写文件：{reason}（{name}）' if name else f'无法读写文件：{reason}'


def _summary(text, fallback='失败'):
    """终态事件里的错误摘要：只取第一行，最多 200 字。"""
    lines = str(text or '').strip().splitlines()
    return lines[0][:200] if lines else fallback


def _error_text(exc):
    """规划 / 处理时的通用异常 → 结果里的提示；意外异常带上类型名，方便同事截图反馈。"""
    if isinstance(exc, OSError):
        return _io_error_text(exc)
    if isinstance(exc, MemoryError):
        return '内存不足，无法处理这个文件'
    if isinstance(exc, ValueError):
        return str(exc) or type(exc).__name__
    detail = str(exc)
    head = f'精简时出现内部错误（{type(exc).__name__}）'
    return f'{head}：{detail}' if detail else head


def _data_stem(name):
    """去掉 .skel.bytes / .skel / .json（大小写不敏感）后的文件名，用来找同名 atlas。"""
    lower = name.lower()
    for suffix in DATA_SUFFIXES:
        if lower.endswith(suffix):
            return name[:-len(suffix)]
    return os.path.splitext(name)[0]


def _find_atlas(folder, stem, listings):
    """在源目录找同名 atlas（.atlas.txt 优先，其次 .atlas），文件名大小写不敏感；返回磁盘上的实际路径或 ''。"""
    names = listings.get(folder)
    if names is None:
        try:
            entries = os.listdir(folder)
        except OSError:
            entries = []
        names = listings[folder] = {}
        for entry in entries:
            names.setdefault(entry.lower(), []).append(entry)
    for suffix in _ATLAS_SUFFIXES:
        wanted = stem + suffix
        # 大小写完全一致的文件排在前面，其余按目录顺序
        for entry in sorted(names.get(wanted.lower(), ()), key=lambda value: value != wanted):
            path = os.path.join(folder, entry)
            if os.path.isfile(path):
                return path
    return ''


def _atlas_pages(atlas):
    """atlas 页面图片名：第一个非空行，以及每个空行之后的第一个非空行（去掉首尾空白）。"""
    with open(atlas, 'rb') as stream:
        text = stream.read().decode('utf-8-sig', errors='replace')
    pages, expect = [], True
    for line in text.split('\n'):
        value = line.strip()
        if not value:
            expect = True
        elif expect:
            pages.append(value)
            expect = False
    return pages


def _page_relative(page):
    """页面名 → 相对 atlas 目录的规范路径；绝对路径或规范化后跑出 atlas 目录时返回 ''。"""
    relative = os.path.normpath(page)
    if (os.path.splitdrive(relative)[0] or os.path.isabs(relative) or relative.startswith(('/', '\\'))
            or relative == os.pardir or relative.startswith(os.pardir + os.sep)):
        return ''
    return relative


def _plan_file(plan, root, listings):
    """填写输出目录、骨架输出与附带文件复制清单；返回 [(类别, 源, 目标)] 供冲突检查。"""
    source = os.path.abspath(plan.source)
    plan.folder, name = os.path.split(source)
    plan.out_dir = root or os.path.join(plan.folder, OUTPUT_FOLDER)
    plan.output = os.path.join(plan.out_dir, name)
    targets = [('data', source, plan.output)]
    atlas = _find_atlas(plan.folder, _data_stem(name), listings)
    if not atlas:
        plan.atlas_missing = True
        return targets
    plan.copies.append((atlas, os.path.join(plan.out_dir, os.path.basename(atlas))))
    seen = set()
    for page in _atlas_pages(atlas):
        relative = _page_relative(page)
        if not relative:
            plan.warnings.append(f'atlas 引用的图片路径超出所在文件夹，未复制：{page}')
            continue
        image = os.path.join(plan.folder, relative)
        if not os.path.isfile(image):
            plan.warnings.append(f'未找到 atlas 引用的图片：{page}')
            continue
        if os.path.normcase(relative) not in seen:
            seen.add(os.path.normcase(relative))
            plan.copies.append((image, os.path.join(plan.out_dir, relative)))
    targets += [('copy', src, dst) for src, dst in plan.copies]
    return targets


class _Guard:
    r"""本批全部源文件（骨架、atlas、页面图片）的保护表：任何输出都不能覆盖其中的文件。

    先比路径 key；目标已经存在时再比文件标识 (st_dev, st_ino)，用来拦住硬链接、
    \\localhost\D$\… 这类路径不同、实际是同一个文件的情况。
    """

    def __init__(self):
        self.entries = {}    # 路径 key → [类别 'data' / 'asset', 提示里显示的路径, 用到它的批次下标集合]
        self._ids = None     # 路径 key → 文件标识；第一次遇到已存在的目标时才计算，每个源文件只 stat 一次
        self._owners = {}    # 文件标识 → 路径 key

    def add(self, kind, path, index):
        try:
            key = _path_key(path)
        except (OSError, ValueError):
            return    # 路径本身无效，规划该项时会报错
        entry = self.entries.setdefault(key, [kind, path, set()])
        if kind == 'data' and entry[0] != 'data':
            entry[0], entry[1] = kind, path     # 同一个文件既是骨架又被 atlas 引用时，按骨架提示
        entry[2].add(index)

    def _identities(self):
        if self._ids is None:
            self._ids = {}
            for key, (_, path, _) in self.entries.items():
                ident = _file_id(path)
                if ident is not None:          # stat 失败或没有文件编号的源文件跳过
                    self._ids[key] = ident
                    self._owners.setdefault(ident, key)
        return self._ids

    def lookup(self, key, target, prefer):
        """目标命中的受保护源文件 key，未命中返回 ''；文件标识与 prefer（本项自己的源文件）相同时优先返回 prefer。"""
        if key in self.entries:
            return key
        ident = _file_id(target)
        if ident is None:
            return ''
        if self._identities().get(prefer) == ident:
            return prefer
        return self._owners.get(ident, '')

    def message(self, hit, own, index):
        kind, path, owners = self.entries[hit]
        if kind == 'data':
            if hit == own:
                return '输出文件与源文件相同，请换一个输出目录'
            return f'输出文件会覆盖本批中的另一个源文件：{path}，请换一个输出目录'
        if owners - {index}:
            return f'输出文件会覆盖本批中另一个文件用到的 atlas / 贴图：{path}，请换一个输出目录'
        return f'输出文件会覆盖本文件用到的 atlas / 贴图：{path}，请换一个输出目录'


def _check_targets(plan, index, targets, guard, claims):
    """输出不能覆盖本批任何源文件；同一目标被不同源文件占用时后一个失败。检查通过后才登记占用。

    claims：目标路径 key → ((类别, 源文件 key), 最先认领它的批次文件)。
    同一个 atlas / png 被多个任务认领（源和目标都相同）不算冲突，处理时只复制一次。
    附带文件的源和目标是同一个文件时不算覆盖，从复制清单里去掉（只跳过复制）。
    """
    own = _path_key(plan.source)
    pending, same = {}, set()
    for kind, src, dst in targets:
        key, origin = _path_key(dst), (kind, _path_key(src))
        identical = kind == 'copy' and key == origin[1]
        if not identical:
            hit = guard.lookup(key, dst, origin[1])
            identical = kind == 'copy' and hit == origin[1]
            if hit and not identical:
                return guard.message(hit, own, index)
        if identical:
            same.add((src, dst))
        holder = claims.get(key) or pending.get(key)
        if holder is not None and holder[0] != origin:
            return (f'输出文件 {os.path.basename(dst)} 与本批的 {holder[1]} 冲突（会写到同一个位置），'
                    '请换一个输出目录或分批处理')
        pending.setdefault(key, (origin, plan.source))
    for key, value in pending.items():
        claims.setdefault(key, value)
    plan.copies = [pair for pair in plan.copies if pair not in same]
    return ''


def _plan_batch(paths, root):
    """整批规划：第一遍规划全部文件并收集源文件，第二遍逐项检查冲突；返回与 paths 同序的 _Plan 列表。"""
    guard, listings, staged = _Guard(), {}, []
    for index, path in enumerate(paths):
        plan, targets = _Plan(path), []
        try:
            targets = _plan_file(plan, root, listings)
        except Exception as exc:
            plan.error = _error_text(exc)
        # 规划失败的项，已经找到的源文件（至少是骨架本身）也要保护
        guard.add('data', path, index)
        for src, _ in plan.copies:
            guard.add('asset', src, index)
        staged.append((plan, targets))
    claims = {}
    for index, (plan, targets) in enumerate(staged):
        if plan.error:
            continue
        try:
            plan.error = _check_targets(plan, index, targets, guard, claims)
        except Exception as exc:
            plan.error = _error_text(exc)
    return [plan for plan, _ in staged]


def _relocated(value, folder, out_dir):
    """JSON 里 images / audio 的相对路径改成从输出目录指回原位置；字段不存在、绝对路径或无需改动时返回 None。

    空字符串（或只有空白）表示 JSON 所在目录，和 "./" 一样改写，并补上结尾 "/"。
    """
    if not isinstance(value, str):
        return None
    relative = value if value.strip() else './'
    if os.path.isabs(relative) or os.path.splitdrive(relative)[0] or relative.startswith(('/', '\\')):
        return None
    target = os.path.normpath(os.path.join(folder, relative))
    try:
        result = os.path.relpath(target, out_dir)
    except ValueError:
        result = target     # 跨盘无法写成相对路径，改用绝对路径
    result = result.replace('\\', '/')
    if relative.endswith(('/', '\\')) and not result.endswith('/'):
        result += '/'
    return None if result == value else result


def _relocate_json_paths(fmt, data, plan):
    """仅 JSON：把 skeleton.images / audio 改写为从输出目录出发的路径（图片本身不复制）。"""
    images = _relocated(getattr(data, 'images_path', None), plan.folder, plan.out_dir)
    audio = _relocated(getattr(data, 'audio_path', None), plan.folder, plan.out_dir)
    if images is not None or audio is not None:
        data.set_json_paths(images=fmt.UNCHANGED if images is None else images,
                            audio=fmt.UNCHANGED if audio is None else audio)


def _write_atomic(target, payload):
    """先写同目录临时文件（flush + fsync），再 os.replace 覆盖目标；失败时删掉临时文件，旧文件保持不变。

    - payload 为 bytes，或可读的二进制文件对象（复制 atlas / png 时使用）。
    - 临时文件名用固定短前缀，不带原文件名，长文件名也不会超出长度限制。
    - os.replace 遇到 PermissionError（同步盘、杀毒软件短暂占用）时最多重试 _REPLACE_RETRIES 次，其他错误不重试。
    """
    handle = tempfile.NamedTemporaryFile(dir=os.path.dirname(target), delete=False, prefix=_TEMP_PREFIX,
                                         suffix='.tmp')
    try:
        with handle:
            if isinstance(payload, (bytes, bytearray, memoryview)):
                handle.write(payload)
            else:
                shutil.copyfileobj(payload, handle, 1024*1024)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(_REPLACE_RETRIES+1):
            try:
                os.replace(handle.name, target)
                break
            except PermissionError:
                if attempt >= _REPLACE_RETRIES:
                    raise
                time.sleep(_REPLACE_DELAY)
    except BaseException:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def _copy_once(source, target, copied):
    """复制 atlas / png：同一目标本批只复制一次；源和目标是同一个文件时跳过。"""
    key = _path_key(target)
    if key in copied or key == _path_key(source):
        return
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(source, 'rb') as stream:
        _write_atomic(target, stream)
    copied.add(key)


def _process(fmt, engine, plan, tolerance, cancel, step, copied):
    """读取 → 精简 → 改写 JSON 路径 → 复制附带文件 → 最后写出骨架；异常交给 _run_one 分类。

    骨架放在最后写：附带文件复制失败时，上一次输出的骨架保持不动，不会出现“已覆盖、却显示失败”。
    """
    step('读取骨架数据', 0.05)
    data = fmt.load_spine_data(plan.source)
    keys_before = int(data.key_count())
    size_before = os.path.getsize(plan.source)

    def relay(fraction, message=''):
        # engine 的进度为本文件内 0~1，映射到 0.05~0.9
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            value = 0.0
        value = min(1.0, max(0.0, value)) if math.isfinite(value) else 0.0
        step(str(message or '精简关键帧'), 0.05+0.85*value)

    report = engine.optimize_skeleton(data, tolerance, cancel=cancel, progress=relay, color_tolerance=COLOR_TOL)
    notes = [str(text) for text in (report.warnings or ())]
    if data.format == 'json':
        _relocate_json_paths(fmt, data, plan)
    elif plan.atlas_missing:
        notes.append(_NO_ATLAS)
    step('写出精简结果', 0.95)
    payload = bytes(data.encode())
    os.makedirs(plan.out_dir, exist_ok=True)
    for source, target in plan.copies:
        _copy_once(source, target, copied)
    _write_atomic(plan.output, payload)
    notes += plan.warnings
    return KeyoptFileResult(plan.source, 'success', output=plan.output, output_dir=plan.out_dir,
                            keys_before=keys_before, keys_after=int(data.key_count()),
                            size_before=size_before, size_after=len(payload),
                            max_world_px=float(report.max_world_px), max_color=float(report.max_color),
                            warnings=tuple(dict.fromkeys(notes)))


def _run_one(fmt, engine, index, plan, tolerance, cancel, emit, copied):
    """处理单个文件并把异常归类为 failed / cancelled；同一文件内的 fraction 单调不减。"""
    last = 0.0

    def step(message, fraction):
        nonlocal last
        last = max(last, fraction)
        emit({'index': index, 'message': message, 'fraction': last})

    try:
        return _process(fmt, engine, plan, tolerance, cancel, step, copied)
    except engine.OptimizeCancelled:
        return KeyoptFileResult(plan.source, 'cancelled', error='已取消')
    except (fmt.SpineVersionError, fmt.SpineFormatError) as exc:
        return KeyoptFileResult(plan.source, 'failed', error=str(exc) or type(exc).__name__)
    except Exception as exc:
        # OSError → “无法读写文件”；MemoryError → 内存不足；ValueError 保留原文；其他写成“内部错误（类型名）”
        return KeyoptFileResult(plan.source, 'failed', error=_error_text(exc))


def run_keyopt_batch(paths, quality='balanced', output_directory='', cancel=None, progress=None):
    """逐个精简数据文件；单个文件出错只记失败，不影响后续文件。

    - quality 取 QUALITY_PX 的键，未知值按 'balanced'；超过 MAX_FILES 个文件抛 ValueError。
    - output_directory 为空：写到各源文件目录下的 OUTPUT_FOLDER；非空时先展开环境变量，必须是完整路径，否则抛 ValueError。
    - 先整批规划输出（任何输出都不能覆盖本批的骨架、atlas、页面图片，同批重名时后一个失败），再逐个处理；
      文件名保持不变，同名 atlas 与页面图片先复制，骨架最后写出。
    - progress(event)：进行中 {'index', 'message', 'fraction', 'elapsed'}；
      终态 {'index', 'status', 'result', 'fraction': 1.0, 'message'}。index 为 paths 内的下标。
    """
    paths = tuple(str(path) for path in paths)
    if len(paths) > MAX_FILES:
        raise ValueError(f'每批最多 {MAX_FILES} 个文件，请分批处理')
    tolerance = QUALITY_PX[quality if isinstance(quality, str) and quality in QUALITY_PX else 'balanced']
    root = _output_root(output_directory)
    if not paths:
        return KeyoptBatchResult(())
    try:
        # 读写与算法模块依赖 numpy，只在真正处理时加载，保持本模块顶层轻量。
        import spine38_format as fmt
        import spine_keyopt_engine as engine
    except ImportError as exc:
        raise RuntimeError(f'无法加载关键帧精简模块：{exc}') from exc
    started = time.monotonic()

    def emit(event):
        if progress is None:
            return
        event['elapsed'] = time.monotonic()-started
        try:
            progress(event)
        except Exception:
            pass    # 界面回调出错不影响文件处理，结束后界面仍按 result.items 回填

    plans = _plan_batch(paths, root)
    items, copied, stopped = [], set(), False
    for index, plan in enumerate(plans):
        stopped = stopped or (cancel is not None and cancel.is_set())
        if stopped:
            item = KeyoptFileResult(plan.source, 'cancelled', error='未开始')
        elif plan.error:
            item = KeyoptFileResult(plan.source, 'failed', error=plan.error)
        else:
            item = _run_one(fmt, engine, index, plan, tolerance, cancel, emit, copied)
            stopped = item.status == 'cancelled'
        items.append(item)
        emit({'index': index, 'status': item.status, 'result': item, 'fraction': 1.0,
              'message': '完成' if item.status == 'success' else _summary(item.error)})
    return KeyoptBatchResult(tuple(items))


def run_spine_batch(paths, options, data_directory, cancel, progress, bake_runner, project_runner=None):
    """混合队列：先精简 skel/json，再精简 3.8 工程，最后把其余 .spine 整组交给 bake_runner；事件 index 映射回表格行。

    - .spine 按保存版本分流（spine_keyopt_project.spine_kind）：3.8 保存的工程走“精简工程”，在原工程旁生成
      「<原名>_精简.spine」；其他版本或识别不了版本的工程照旧走“烘焙 + 精简”。
    - 有数据文件时先校验输出目录：不是完整路径就直接抛 ValueError，整批（含工程与烘焙）都不开始。
    - project_runner(paths, options, cancel, progress)：默认 spine_keyopt_project.run_project_batch（测试时可替换）；
      抛出异常时这一组全部记为失败，不影响数据文件与烘焙两组。
    """
    from spine_bake import BakeFileResult
    from spine_keyopt_project import run_project_batch, spine_kind
    paths = tuple(str(path) for path in paths)
    kinds = [spine_kind(path) for path in paths]
    data_rows = [row for row, kind in enumerate(kinds) if kind == 'data']
    project_rows = [row for row, kind in enumerate(kinds) if kind == 'project']
    bake_rows = [row for row, kind in enumerate(kinds) if kind == 'bake']
    if data_rows:
        # 避免混排时出现“烘焙成功、精简全部报路径错误”；提示由界面状态栏显示
        _output_root(getattr(options, 'output_directory', ''))
    items = [None]*len(paths)

    def relay(rows):
        def emit(event):
            if progress is None:
                return
            event = dict(event)
            index = event.get('index')
            if isinstance(index, int) and 0 <= index < len(rows):
                event['index'] = rows[index]
            else:
                event.pop('index', None)
            progress(event)
        return emit

    errors, request, cleanup_pending = [], '', False
    if data_rows:
        quality = getattr(options, 'quality', 'balanced')
        output_directory = getattr(options, 'output_directory', '')
        try:
            batch = run_keyopt_batch(tuple(paths[row] for row in data_rows), quality, output_directory,
                                     cancel, relay(data_rows))
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            batch = KeyoptBatchResult(tuple(KeyoptFileResult(paths[row], 'failed', error=message)
                                            for row in data_rows), message)
        for row, item in zip(data_rows, batch.items):
            items[row] = item
        if batch.error:
            errors.append(batch.error)
    if project_rows and not (cancel is not None and cancel.is_set()):
        # 前面的数据文件组已被取消时不再调用：避免“找不到 Spine.com”之类的开始前检查把这一组记成失败，
        # 这些行由末尾统一记为“已取消 · 未开始”。
        runner = project_runner or run_project_batch
        try:
            batch = runner(tuple(paths[row] for row in project_rows), options, cancel, relay(project_rows))
        except Exception as exc:
            # 找不到 Spine.com、环境变量不完整等开始前的检查失败：这一组都记为失败，提示写进批次错误
            message = str(exc) or type(exc).__name__
            batch = KeyoptBatchResult(tuple(KeyoptFileResult(paths[row], 'failed', error=message)
                                            for row in project_rows), message)
        for row, item in zip(project_rows, batch.items):
            items[row] = item
        if batch.error:
            errors.append(batch.error)
    if bake_rows:
        try:
            bake = bake_runner(tuple(paths[row] for row in bake_rows), options, data_directory,
                               cancel, relay(bake_rows))
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            for row in bake_rows:
                items[row] = BakeFileResult(paths[row], 'failed', error=message)
            errors.append(message)
        else:
            for row, item in zip(bake_rows, bake.items):
                items[row] = item
            request, cleanup_pending = str(bake.request or ''), bool(bake.cleanup_pending)
            if bake.error:
                errors.append(bake.error)
    stopped = cancel is not None and cancel.is_set()
    for row, item in enumerate(items):
        if item is None:
            factory = BakeFileResult if row in bake_rows else KeyoptFileResult
            items[row] = factory(paths[row], 'cancelled' if stopped else 'failed',
                                 error='未开始' if stopped else '没有返回结果')
    return SpineBatchResult(tuple(items), request, '\n'.join(errors), cleanup_pending)
