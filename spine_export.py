"""LumiPin 的 Spine 3.8 单页批量导出；不依赖 Quicker 或旧脚本路径。

在工作线程调用 export_spine_batch；cancel 接受 Event 或无参数 callable，
progress 接受字典。只向本任务临时目录导出，验证后才发布到工程旁。
缩放、附件探测、锁和发布算法移植自已验收的 SpineQuicker/core.py。
"""
from __future__ import annotations

import ctypes
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class SpineOptions:
    max_page: int = 1024
    packing: str = 'polygons'
    spine_exe: str | None = None
    version: str = '3.8.84'
    timeout: float = 900  # 每个工程的总时限（含探测及缩放尝试），秒。
    premultiply_alpha: bool = False  # 默认直通 Alpha（premultiplyAlpha=False, bleed=True），避免半透明区域被预乘压黑。


@dataclass
class ExportResult:
    project: str
    status: str
    output_dir: str | None = None
    backup_dir: str | None = None
    scale: float | None = None
    error: str = ''
    log_path: str | None = None


@dataclass
class BatchResult:
    items: list[ExportResult] = field(default_factory=list)

    @property
    def success(self):
        return sum(x.status == 'success' for x in self.items)

    @property
    def failed(self):
        return sum(x.status == 'failed' for x in self.items)

    @property
    def skipped(self):
        return sum(x.status == 'skipped' for x in self.items)

    @property
    def cancelled(self):
        return sum(x.status == 'cancelled' for x in self.items)


class ExportCancelled(RuntimeError):
    pass


class ExportTimeout(RuntimeError):
    pass


class ImageTooLarge(RuntimeError):
    def __init__(self, message):
        detail = next((s for s in message.splitlines() if 'does not fit within max page size' in s.lower()), message)
        super().__init__(detail)
        m = re.search(r'max page size\s+(\d+)x(\d+).*:\s*.*?(?:\s|\[)(\d+)[x,](\d+)\]?\s*$', detail, re.I)
        self.ratio = min((int(m[1]) - 4) / int(m[3]), (int(m[2]) - 4) / int(m[4])) * .98 if m else None


def _cancelled(cancel):
    return bool(cancel and (cancel.is_set() if hasattr(cancel, 'is_set') else cancel()))


def _check_cancel(cancel):
    if _cancelled(cancel):
        raise ExportCancelled('已取消；旧导出结果未修改。')


def _input_list(paths):
    if isinstance(paths, (str, os.PathLike)):
        return [paths]
    return list(paths)


def validate_spine_files(paths):
    """严格验证全部选中项并去重，返回 list[Path]；不递归扫描目录。"""
    values, seen, result = _input_list(paths), set(), []
    if not values:
        raise ValueError('请选择一个或多个 .spine 工程。')
    for value in values:
        if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
            raise ValueError('工程路径为空或格式不正确。')
        p = Path(value).expanduser().resolve()
        if p.suffix.lower() != '.spine' or not p.is_file():
            raise ValueError('请选择存在的 .spine 工程：' + str(p))
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            result.append(p)
    return result


def find_spine_executable(explicit=None):
    """只查本机，不下载、不安装；优先使用可输出日志的 Spine.com。"""
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file():
            raise RuntimeError('找不到 Spine 程序：' + str(p))
        return str(p)
    candidates = [Path(os.environ.get(k, 'C:/Program Files')) / 'Spine' / 'Spine.com'
                  for k in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA')]
    command = shutil.which('Spine.com')
    if command:
        candidates.insert(0, Path(command))
    candidates.append(Path('D:/Spine/Spine.com'))
    for p in candidates:
        if p.is_file():
            return str(p.resolve())
    raise RuntimeError('未找到已安装的 Spine.com。请在窗口选择本机合法授权的 Spine 程序；本工具不会安装软件。')


def _preflight(options):
    if options.max_page not in (512, 1024, 2048):
        raise ValueError('图集尺寸只支持 512、1024、2048。')
    if options.packing not in ('rectangles', 'polygons'):
        raise ValueError('打包方式只支持 rectangles、polygons。')
    if options.version != '3.8.84':
        raise ValueError('此模块固定使用已验收的 Spine 3.8.84。')
    if not math.isfinite(options.timeout) or options.timeout <= 0:
        raise ValueError('超时秒数必须为正数。')
    if not isinstance(options.premultiply_alpha, bool):
        raise ValueError('预乘 Alpha 选项必须为布尔值。')
    exe = find_spine_executable(options.spine_exe)
    cached = Path.home() / 'Spine' / 'updates' / options.version
    if not cached.is_file() or cached.stat().st_size == 0:
        raise RuntimeError('本机尚无 Spine 3.8.84 版本缓存。请先使用合法授权的 Spine 安装该版本；本工具不会下载旧版或更改授权。')
    return exe


class _WindowsJob:
    """进程在挂起时加入专属 Job，避免 launcher 的子进程漏停。"""
    def __init__(self, proc, kill_on_close=True):
        from ctypes import wintypes as w

        class BASIC(ctypes.Structure):
            _fields_ = [('ProcessTime', ctypes.c_int64), ('JobTime', ctypes.c_int64),
                        ('Flags', w.DWORD), ('Min', ctypes.c_size_t), ('Max', ctypes.c_size_t),
                        ('Active', w.DWORD), ('Affinity', ctypes.c_size_t),
                        ('Priority', w.DWORD), ('Scheduling', w.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ('ReadOps', 'WriteOps', 'OtherOps', 'ReadBytes', 'WriteBytes', 'OtherBytes')]

        class EXT(ctypes.Structure):
            _fields_ = [('Basic', BASIC), ('IO', IO), ('ProcessMemory', ctypes.c_size_t),
                        ('JobMemory', ctypes.c_size_t), ('PeakProcess', ctypes.c_size_t), ('PeakJob', ctypes.c_size_t)]

        self.k = ctypes.WinDLL('kernel32', use_last_error=True)
        self.k.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        self.k.CreateJobObjectW.restype = w.HANDLE
        self.k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        self.k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.k.CloseHandle.argtypes = [w.HANDLE]
        self.handle = self.k.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = EXT()
            info.Basic.Flags = 0x2000 if kill_on_close else 0  # 烘焙控制器失联时先走 stdin EOF 清理。
            if not self.k.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not self.k.AssignProcessToJobObject(self.handle, w.HANDLE(int(proc._handle))):
                raise ctypes.WinError(ctypes.get_last_error())
            resume = ctypes.WinDLL('ntdll').NtResumeProcess
            resume.argtypes = [w.HANDLE]
            if resume(w.HANDLE(int(proc._handle))) != 0:
                raise RuntimeError('无法启动本任务的 Spine 进程。')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle = None

    def terminate(self):
        from ctypes import wintypes as w
        self.k.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        if self.handle and not self.k.TerminateJobObject(self.handle, 130):
            raise ctypes.WinError(ctypes.get_last_error())

    def active_processes(self):
        from ctypes import wintypes as w
        class ACCOUNTING(ctypes.Structure):
            _fields_ = [(name,ctypes.c_int64) for name in ('User','Kernel','PeriodUser','PeriodKernel')] + [
                (name,w.DWORD) for name in ('Faults','Total','Active','Terminated')]
        self.k.QueryInformationJobObject.argtypes = [w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.DWORD,ctypes.c_void_p]
        info=ACCOUNTING()
        if not self.k.QueryInformationJobObject(self.handle,1,ctypes.byref(info),ctypes.sizeof(info),None):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.Active


def _stop_process(proc, job):
    if job:
        job.close()
    elif os.name != 'nt':
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


_ERROR = re.compile(r'^\s*ERROR(?:\s|:)|Spine integrity check failed', re.M | re.I)
_SIZE_ERROR = re.compile(r'does not fit within max page size|image.*(?:too large|exceed|max(?:imum)? (?:width|height|size))|(?:too large|exceed).*(?:image|page)|cannot fit.*(?:image|page)', re.I)


def _read_diagnostics(path, start):
    # 日志可较长；按块扫描，内存最多保留末尾 64 KiB 和第一条明确错误。
    tail, carry, first_error = b'', '', ''
    with open(path, 'rb') as f:
        f.seek(start)
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            tail = (tail + chunk)[-65536:]
            text = carry + chunk.decode('utf-8', 'replace')
            for line in text.splitlines():
                if not first_error and _ERROR.search(line):
                    first_error = line[:4096]
            carry = text[-8192:]
    return tail.decode('utf-8', 'replace'), first_error


def _run_spine(exe, version, project, settings, root, options, cancel, log_path):
    _check_cancel(cancel)
    sf = Path(root) / 'settings.json'
    sf.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
    job, proc = None, None
    with open(log_path, 'ab', buffering=0) as log:
        log.write(('\nSpine %s / %s\n' % (version, settings['class'])).encode('utf-8'))
        start = log.tell()
        try:
            kwargs = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(root))
            if os.name == 'nt':
                kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW | 0x4  # CREATE_SUSPENDED
            else:
                kwargs['start_new_session'] = True
            proc = subprocess.Popen([exe, '-u', version, '-i', str(project), '-e', str(sf)], **kwargs)
            if os.name == 'nt':
                job = _WindowsJob(proc)
            deadline = time.monotonic() + options.timeout
            while proc.poll() is None:
                _check_cancel(cancel)
                if time.monotonic() >= deadline:
                    raise ExportTimeout('Spine 本次导出超过 %.1f 秒，已停止本任务进程；旧结果未修改。' % options.timeout)
                if os.path.getsize(log_path) > 32 * 1024 * 1024:
                    raise RuntimeError('本任务日志超过 32 MiB，已停止导出；请检查 Spine 日志。')
                time.sleep(.05)
            _check_cancel(cancel)
        finally:
            if proc is not None:
                _stop_process(proc, job)
    tail, error = _read_diagnostics(log_path, start)
    if proc.returncode or error:
        detail = (error + '\n' + '\n'.join(tail.splitlines()[-30:])).strip()
        if _SIZE_ERROR.search(detail):
            raise ImageTooLarge(detail)
        if re.search(r'licen[cs]e|activat|授权|激活', detail, re.I):
            raise RuntimeError('Spine 授权或激活失败。请在已安装的 Spine 中检查合法授权。\n' + detail)
        raise RuntimeError('Spine 退出码 %s\n%s' % (proc.returncode, detail))


def _validate_names(names):
    """骨架名同时用于文件名；按 Windows 不区分大小写检查冲突。"""
    seen = set()
    for name in names:
        if (not name or name in ('.', '..') or name.endswith((' ', '.'))
                or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)
                or name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL',
                    *('COM%d' % i for i in range(1, 10)), *('LPT%d' % i for i in range(1, 10))}):
            raise RuntimeError('骨架或工程名称不能用于 Windows 文件名：' + name)
        key = name.casefold()
        if key in seen:
            raise RuntimeError('骨架名称重复或大小写冲突：' + name)
        seen.add(key)


def _probe(project, root, run):
    out = Path(root) / 'probe'
    out.mkdir()
    run({'class': 'export-json', 'output': out.as_posix(), 'extension': '.json',
         'nonessential': True, 'cleanUp': False, 'prettyPrint': True, 'packAtlas': None, 'warnings': True})
    files = sorted(out.rglob('*.json'))
    if not files:
        raise RuntimeError('工程没有可导出的骨架。')
    if any(f.parent != out for f in files):
        raise RuntimeError('骨架名称产生嵌套目录，无法安全导出。')
    names = tuple(f.stem for f in files)
    _validate_names(names)
    total_paths = 0
    for file in files:
        data = json.loads(file.read_text(encoding='utf-8-sig'))
        images = (project.parent / (data.get('skeleton', {}).get('images') or 'images')).resolve()
        skins = data.get('skins', [])
        if isinstance(skins, dict):
            skins = [{'attachments': v} for v in skins.values()]
        paths = set()
        for skin in skins:
            for attachments in skin.get('attachments', {}).values():
                for name, att in attachments.items():
                    if att.get('type', 'region') in ('region', 'mesh', 'linkedmesh', 'weightedmesh', 'weightedlinkedmesh'):
                        paths.add(att.get('path') or att.get('name') or name)
        total_paths += len(paths)
        missing = []
        for p in sorted(paths):
            stem = images / p
            candidates = [stem] if stem.suffix.lower() in ('.png', '.jpg', '.jpeg') else [Path(str(stem) + ext) for ext in ('.png', '.jpg', '.jpeg')]
            if not any(c.is_file() for c in candidates):
                missing.append(p)
        if missing:
            raise RuntimeError('骨架 %s 缺少 %d 张附件图片，图片目录：%s\n%s' % (file.stem, len(missing), images, '\n'.join(missing[:30])))
    if not total_paths:
        raise RuntimeError('未发现可打包的图片附件。')
    return names


def _png_size(path):
    from PIL import Image
    with Image.open(path) as image:
        if image.format != 'PNG':
            raise RuntimeError('图集不是有效 PNG：' + str(path))
        size = image.size
        image.verify()
    with Image.open(path) as image:
        image.load()  # 检查 IDAT 是否完整，不能只信 24 字节文件头。
    return size


def _verify_skel(path, version):
    with open(path, 'rb') as f:
        data = f.read(4096)
    offset = 0

    def string():
        nonlocal offset
        length, shift = 0, 0
        for _ in range(5):
            b = data[offset]
            offset += 1
            length |= (b & 127) << shift
            if not b & 128:
                break
            shift += 7
        else:
            raise ValueError('字符串长度无效')
        if not length:
            return ''
        end = offset + length - 1
        if end > len(data):
            raise ValueError('字符串截断')
        result = data[offset:end].decode('utf-8')
        offset = end
        return result

    try:
        string()  # Spine 3.8 二进制头：hash、version，然后四个浮点数。
        actual = string()
        if actual != version or len(data) < offset + 17:
            raise ValueError('版本或长度不匹配')
        if not all(math.isfinite(x) for x in struct.unpack('>ffff', data[offset:offset + 16])):
            raise ValueError('骨架边界无效')
    except (IndexError, ValueError, UnicodeError, struct.error) as exc:
        raise RuntimeError('骨架不是有效的 Spine %s 二进制：%s' % (version, path)) from exc


def _verify(out, limit, version='3.8.84', expected_names=None):
    out = Path(out).resolve()
    skels, atlases = list(out.rglob('*.skel.bytes')), list(out.rglob('*.atlas.txt'))
    if not skels or len(atlases) != 1 or any(f.parent != out for f in skels + atlases):
        raise RuntimeError('输出必须包含全部骨架的 .skel.bytes 和一个共用的 .atlas.txt，且不能有嵌套目录。')
    actual_names = tuple(f.name[:-len('.skel.bytes')] for f in skels)
    _validate_names(actual_names)
    if expected_names is not None:
        _validate_names(expected_names)
        if set(actual_names) != set(expected_names):
            missing = sorted(set(expected_names) - set(actual_names))
            extra = sorted(set(actual_names) - set(expected_names))
            raise RuntimeError('输出骨架集合不完整或名称改变；缺少：%s；多出：%s。' % (missing, extra))
    for skel in skels:
        _verify_skel(skel, version)
    lines = atlases[0].read_text(encoding='utf-8-sig').splitlines()
    pages, page_files = [], set()
    for i, line in enumerate(lines[:-1]):
        if line and not line[0].isspace() and lines[i + 1].strip().startswith('size:'):
            target = (out / line).resolve()
            if os.path.commonpath([str(out), str(target)]) != str(out):
                raise RuntimeError('Atlas 图片路径超出输出目录。')
            if target in page_files:
                raise RuntimeError('Atlas 重复声明同一 PNG 页面。')
            page_files.add(target)
            actual = _png_size(target)
            declared = tuple(int(v.strip()) for v in lines[i + 1].split(':', 1)[1].split(','))
            if declared != actual:
                raise RuntimeError('Atlas 声明尺寸与 PNG 实际尺寸不一致：' + line)
            pages.append(actual)
    if not pages:
        raise RuntimeError('Atlas 未找到有效页面。')
    if page_files != {p.resolve() for p in out.rglob('*.png')}:
        raise RuntimeError('输出 PNG 集合与 Atlas 页面不一致。')
    return len(pages) == 1 and all(max(p) <= limit for p in pages), pages


@contextmanager
def _output_lock(target):
    # 锁文件保留，避免删除/重建时发生并发竞态。
    f = open(str(target) + '.lock', 'a+b')
    locked = False
    try:
        if os.fstat(f.fileno()).st_size == 0:
            f.write(b'0')
            f.flush()
        f.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise RuntimeError('同一骨架已有导出任务运行，请稍后重试。') from exc
        yield
    finally:
        if locked:
            f.seek(0)
            if os.name == 'nt':
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()


def _publish(source, target):
    backup = None
    if os.path.lexists(target):
        # Windows junction 同样拒绝覆盖。
        if not target.is_dir() or target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
            raise RuntimeError('输出目标不是普通目录，拒绝覆盖：' + str(target))
        backup = Path(str(target) + '_备份_' + uuid.uuid4().hex[:12])
        os.rename(target, backup)
    try:
        os.rename(source, target)
    except BaseException:
        if backup is not None:
            try:
                os.rename(backup, target)
            except OSError as rollback:
                raise RuntimeError('发布失败，旧结果仍安全保存在：%s；自动恢复失败：%s' % (backup, rollback)) from rollback
        raise
    return backup


def _export_one(project, options, exe, cancel, emit, log_path):
    deadline = time.monotonic() + options.timeout

    def check_task():
        _check_cancel(cancel)
        if time.monotonic() >= deadline:
            raise ExportTimeout('此工程导出超过 %.1f 秒，已停止本任务进程；旧结果未修改。' % options.timeout)

    # 与最终目录同盘；TemporaryDirectory 只清本任务创建的目录。
    with tempfile.TemporaryDirectory(prefix='.lumipin-spine-', dir=project.parent) as root:
        def run(settings):
            check_task()
            remaining = replace(options, timeout=deadline - time.monotonic())
            return _run_spine(exe, options.version, project, settings, root, remaining, cancel, log_path)

        names = _probe(project, root, run)
        name = names[0] if len(names) == 1 else project.stem
        _validate_names((name,))
        target = project.parent / (name + '_导出')
        emit('probe', '已探测 %d 个骨架，共用单页图集：%s' % (len(names), '、'.join(names)))
        with _output_lock(target):
            good, bad, best, scale = None, 1.0, None, 1.0
            for attempt in range(1, 25):
                check_task()
                out = Path(root) / ('attempt-%02d' % attempt)
                out.mkdir()
                emit('attempt', '第 %d 次导出，scale=%.4f' % (attempt, scale), attempt=attempt, scale=scale)
                pma = bool(options.premultiply_alpha)
                pack = {'maxWidth': options.max_page, 'maxHeight': options.max_page,
                        'scale': [scale], 'packing': options.packing, 'stripWhitespaceX': True,
                        'stripWhitespaceY': True, 'rotation': True, 'pot': True,
                        'multipleOfFour': True, 'paddingX': 2, 'paddingY': 2, 'edgePadding': True,
                        'premultiplyAlpha': pma, 'bleed': not pma,
                        'format': 'RGBA8888', 'atlasExtension': '.atlas.txt', 'outputFormat': 'png',
                        'limitMemory': True, 'scaleResampling': ['bicubic'], 'filterMin': 'Linear',
                        'filterMag': 'Linear', 'wrapX': 'ClampToEdge', 'wrapY': 'ClampToEdge'}
                shrink = .75
                try:
                    run({'class': 'export-binary', 'output': out.as_posix(), 'packAtlas': pack,
                         'packSource': 'attachments', 'packTarget': 'single', 'extension': '.skel.bytes',
                         'warnings': True, 'nonessential': False, 'cleanUp': False})
                    ok, pages = _verify(out, options.max_page, options.version, names)
                except (ExportCancelled, ExportTimeout):
                    raise  # 用户取消/超时不发布此前候选。
                except ImageTooLarge as exc:
                    emit('shrink', str(exc))
                    ok, pages = False, []
                    if exc.ratio is not None and 0 < exc.ratio < shrink:
                        shrink = exc.ratio
                except (RuntimeError, OSError, ValueError) as exc:
                    if best is None:
                        raise
                    emit('warning', '提高比例时遇到错误，保留此前合格结果：' + str(exc))
                    break
                emit('verified', '真实 PNG 页面：' + str(pages), pages=pages)
                if ok:
                    good, best = scale, out
                    if scale == 1.0:
                        break
                else:
                    bad = scale
                if best is not None and bad - good <= .01:
                    break
                if good is None:
                    if scale <= .02:
                        break
                    scale = max(.02, round(scale * shrink, 4))
                else:
                    scale = round((good + bad) / 2, 4)
            if best is None:
                raise RuntimeError('在 scale 1.0 至 0.02 范围内未找到合格单页图集；旧输出未修改。')
            check_task()
            if not _verify(best, options.max_page, options.version, names)[0]:
                raise RuntimeError('发布前复验未通过；旧输出未修改。')
            check_task()
            backup = _publish(best, target)
            return ExportResult(str(project), 'success', str(target), str(backup) if backup else None, good, log_path=str(log_path))


def export_spine_batch(paths, options=None, cancel=None, progress=None):
    """批量同步 API。个别失败继续；取消项 cancelled，剩余项 skipped。

    progress: event(start/attempt/shrink/verified/warning/done)、index(1 起)、
    total、project、message；attempt 还含 attempt/scale；done 含 status。
    回调异常不影响文件安全。每个输入项都对应一个 ExportResult，重复项 skipped。
    """
    options = options or SpineOptions()
    values = _input_list(paths)
    if not values:
        return BatchResult([ExportResult('', 'failed', error='请选择一个或多个 .spine 工程。')])
    batch, seen, stopped = BatchResult(), set(), False
    try:
        exe, setup_error = _preflight(options), None
    except Exception as exc:
        exe, setup_error = None, str(exc)
    for index, value in enumerate(values, 1):
        project_text, log_path = str(value), None

        def emit(event, message, **extra):
            if log_path:
                try:
                    with open(log_path, 'ab') as log:
                        log.write((message[:65536] + '\n').encode('utf-8', 'replace'))
                except OSError:
                    pass  # 通知写入失败不能将已经发布的成功误报成失败。
            if progress:
                try:
                    progress(dict(event=event, index=index, total=len(values), project=project_text, message=message, **extra))
                except Exception:
                    pass

        if stopped:
            item = ExportResult(project_text, 'skipped', error='批量任务已取消，未启动此工程。')
        elif _cancelled(cancel):
            item = ExportResult(project_text, 'cancelled', error='已取消，未启动此工程。')
            stopped = True
        else:
            try:
                project = validate_spine_files([value])[0]
                project_text = str(project)
                key = os.path.normcase(project_text)
                if key in seen:
                    item = ExportResult(project_text, 'skipped', error='重复选择的工程已跳过。')
                else:
                    seen.add(key)
                    if setup_error:
                        raise RuntimeError(setup_error)
                    logs = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'LumiPin' / 'logs' / 'spine'
                    logs.mkdir(parents=True, exist_ok=True)
                    log_path = logs / (time.strftime('%Y%m%d-%H%M%S-') + uuid.uuid4().hex + '.log')
                    emit('start', '开始导出：' + project_text)
                    item = _export_one(project, options, exe, cancel, emit, log_path)
            except ExportCancelled as exc:
                item = ExportResult(project_text, 'cancelled', error=str(exc), log_path=str(log_path) if log_path else None)
                stopped = True
            except Exception as exc:
                item = ExportResult(project_text, 'failed', error=str(exc), log_path=str(log_path) if log_path else None)
        batch.items.append(item)
        emit('done', item.error or ('成功：' + str(item.output_dir)), status=item.status)
    return batch
