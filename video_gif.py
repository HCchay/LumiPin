"""视频转 GIF 引擎：独立进程、有界日志、可取消、同目录临时文件验证后发布。"""
from collections import deque
from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time

import app_paths
from task_control import TaskCancelled, check_cancelled

VIDEO_EXTENSIONS = frozenset(('.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm',
                              '.ts', '.m4v', '.3gp', '.mpg', '.mpeg', '.rmvb', '.mts', '.m2ts'))


@dataclass(frozen=True)
class GifOptions:
    fps: int = 30
    max_width: int = 720
    timeout: int = 1800
    overwrite: bool = False

    def validate(self):
        for value, lower, upper in ((self.fps, 1, 60), (self.max_width, 0, 10000), (self.timeout, 1, 86400)):
            if not isinstance(value, int) or isinstance(value, bool) or not lower <= value <= upper:
                raise ValueError('参数范围：帧率 1–60，宽度 0–10000，单文件超时 1–86400 秒')


@dataclass(frozen=True)
class VideoSelection:
    videos: tuple
    skipped: tuple


@dataclass(frozen=True)
class GifFileResult:
    source: str
    status: str
    output: str = ''
    error: str = ''


@dataclass(frozen=True)
class GifBatchResult:
    files: tuple
    skipped: tuple = ()

    @property
    def outputs(self):
        return tuple(item.output for item in self.files if item.status == 'ok')

    @property
    def summary(self):
        count = {status: sum(item.status == status for item in self.files) for status in ('ok', 'failed', 'cancelled')}
        return f'成功 {count["ok"]} · 失败 {count["failed"]} · 取消/未开始 {count["cancelled"]} · 跳过 {len(self.skipped)}'


def select_videos(paths):
    videos, skipped, seen = [], [], set()
    for raw in paths:
        path = Path(raw).absolute()
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        (videos if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS else skipped).append(str(path))
    return VideoSelection(tuple(videos), tuple(skipped))


def run_process(args, cancel, timeout, progress=None):
    """只启动自己的子进程；持续排空管道，最多保留各 32KiB 日志。"""
    check_cancelled(cancel)
    started = time.monotonic()
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    kwargs = {}
    if os.name == 'nt':
        flags |= 0x4  # CREATE_SUSPENDED：加入专属 Job 前不能让 shim 启动编码子进程。
    else:
        kwargs['start_new_session'] = True
    process = subprocess.Popen([str(arg) for arg in args], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                               creationflags=flags, **kwargs)
    job = None
    try:
        if os.name == 'nt':
            # 仅复用进程树容器，不调用 Spine；正常退出也回收 shim 遗留的子进程。
            from spine_export import _WindowsJob
            job = _WindowsJob(process)
    except BaseException:
        # Job 初始化失败时进程仍挂起，必须关闭自己的进程及管道。
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()
        raise
    tails = [deque(maxlen=8), deque(maxlen=8)]
    state, lock = {}, threading.Lock()

    def drain(stream, index):
        pending = b''
        try:
            while True:
                block = stream.read1(4096)
                if not block:
                    break
                with lock:
                    tails[index].append(block)
                if index == 0 and progress:
                    pending += block
                    while b'\n' in pending:
                        line, pending = pending.split(b'\n', 1)
                        key, separator, value = line.partition(b'=')
                        if separator and key in (b'out_time_us', b'frame', b'speed'):
                            with lock:
                                state[key.decode('ascii')] = value.decode('ascii', errors='replace').strip()
                    pending = pending[-4096:]
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=drain, args=(stream, index), daemon=True)
               for index, stream in enumerate((process.stdout, process.stderr))]
    try:
        for reader in readers:
            reader.start()
        while process.poll() is None:
            check_cancelled(cancel)
            if time.monotonic() - started >= timeout:
                raise TimeoutError('转换超时，已终止当前文件')
            if progress:
                with lock:
                    current = dict(state)
                progress(current)
            if cancel is not None:
                cancel.wait(.1)
            else:
                time.sleep(.1)
        check_cancelled(cancel)
        if time.monotonic() - started >= timeout:
            raise TimeoutError('转换超时，已终止当前文件')
    finally:
        if job:
            job.close()
        elif os.name != 'nt':
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        for reader in readers:
            if reader.ident:
                reader.join(timeout=5)
        process.stdout.close()
        process.stderr.close()
    with lock:
        output, error = (b''.join(tail).decode('utf-8', errors='replace') for tail in tails)
    return process.returncode, output, error


def ffmpeg_candidates(configured=''):
    if configured.strip():
        yield Path(os.path.expandvars(configured.strip().strip('"'))).expanduser()
        return
    # 打包版先用随包的 FFmpeg（与程序一起测试过），再找本机安装的版本；源码版这里是 None，顺序不变。
    bundled = app_paths.bundled_ffmpeg()
    if bundled:
        yield bundled
    found = shutil.which('ffmpeg')
    if found:
        yield Path(found)
    local = Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData'/'Local')))
    for folder in (local/'QuickerVideoGif'/'bin', local/'Microsoft'/'WinGet'/'Links',
                   Path(os.environ.get('ProgramData', 'C:/ProgramData'))/'chocolatey'/'bin',
                   Path.home()/'scoop'/'shims', Path('C:/ffmpeg/bin'), Path('C:/Program Files/ffmpeg/bin'),
                   Path('C:/tools/ffmpeg/bin')):
        yield folder/'ffmpeg.exe'
    # 只读已安装包的二进制目录，不调用可能触发下载的 imageio 自动安装逻辑。
    spec = importlib.util.find_spec('imageio_ffmpeg')
    if spec and spec.origin:
        yield from (Path(spec.origin).parent/'binaries').glob('ffmpeg*.exe')
    for root in (local/'ffmpeg', local/'Microsoft'/'WinGet'/'Packages'):
        pending = deque([root])
        for _ in range(2000):
            if not pending:
                break
            folder = pending.popleft()
            yield folder/'ffmpeg.exe'
            try:
                pending.extend(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink() and not p.is_junction())
            except OSError:
                pass


def resolve_ffmpeg(configured='', cancel=None):
    seen, deadline = set(), time.monotonic()+20
    for path in ffmpeg_candidates(configured):
        check_cancelled(cancel)
        if time.monotonic() >= deadline:
            break
        key = os.path.normcase(str(path.absolute()))
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        try:
            code, output, _ = run_process([path, '-nostdin', '-version'], cancel, min(3, max(.1, deadline-time.monotonic())))
            if code == 0 and 'ffmpeg version' in output.lower():
                return str(path.absolute())
        except (OSError, TimeoutError):
            continue
    raise ValueError('未找到可运行的 FFmpeg。可用“选择 FFmpeg”指定已安装的 ffmpeg.exe，或安装后重试；不会自动下载。')


def build_commands(ffmpeg, source, temporary, palette, options):
    scale = f"scale='min({options.max_width},iw)':-1:flags=lanczos," if options.max_width else ''
    common = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'warning', '-nostats', '-progress', 'pipe:1']
    resize = f'fps={options.fps},{scale}'.rstrip(',')
    # 分两遍读取源视频，保留调色板画质，避免 split 为等待全片调色板缓存大量视频帧。
    palette_command = common + ['-i', str(source), '-map', '0:v:0', '-vf', resize+',palettegen=stats_mode=diff',
                                '-an', '-frames:v', '1', '-threads', '1', '-update', '1', '-y', str(palette)]
    filters = f'[0:v:0]{resize}[v];[v][1:v:0]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle[gif]'
    encode_command = common + ['-i', str(source), '-i', str(palette), '-filter_complex', filters,
                               '-map', '[gif]', '-an', '-loop', '0', '-y', str(temporary)]
    return palette_command, encode_command


def verify_gif(path):
    from PIL import Image
    with open(path, 'rb') as stream:
        if stream.read(6) not in (b'GIF87a', b'GIF89a'):
            raise ValueError('输出不是有效 GIF')
        stream.seek(-1, os.SEEK_END)
        if stream.read(1) != b';':
            raise ValueError('GIF 输出未完成')
    with Image.open(path) as image:
        if image.format != 'GIF' or min(image.size) < 1:
            raise ValueError('GIF 输出校验失败')
        image.load()


def publish_gif(temporary, source, overwrite=False, cancel=None):
    target, number = Path(source).with_suffix('.gif'), 0
    while True:
        check_cancelled(cancel)
        candidate = target if not number else target.with_name(f'{target.stem}_{number}.gif')
        try:
            if overwrite:
                os.replace(temporary, candidate)
            elif os.name == 'nt':
                os.rename(temporary, candidate)  # Windows 不替换现存目标；提交瞬间再次检查冲突。
            else:
                os.link(temporary, candidate)  # POSIX rename 会覆盖，使用排他创建硬链接。
                Path(temporary).unlink()
            return str(candidate)
        except FileExistsError:
            if overwrite:
                raise
            number += 1


def convert_file(ffmpeg, source, options, cancel, progress):
    source = Path(source)
    started = time.monotonic()
    if not source.is_file():
        raise ValueError('源视频已不存在，请重新选择')
    descriptor, name = tempfile.mkstemp(prefix='.lumipin-gif-', suffix='.gif', dir=source.parent)
    os.close(descriptor)
    temporary = Path(name)
    palette = None
    try:
        descriptor, palette_name = tempfile.mkstemp(prefix='.lumipin-gif-', suffix='.png', dir=source.parent)
        os.close(descriptor)
        palette = Path(palette_name)
        duration = None
        probe = Path(ffmpeg).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
        if probe.is_file():
            try:
                code, text, _ = run_process([probe, '-v', 'error', '-show_entries', 'format=duration',
                                              '-of', 'json', str(source)], cancel, min(5, options.timeout))
                if code == 0:
                    value = float(json.loads(text)['format']['duration'])
                    duration = value if value > 0 else None
            except (OSError, ValueError, KeyError, TimeoutError):
                pass
        remaining = options.timeout-(time.monotonic()-started)
        if remaining <= 0:
            raise TimeoutError('转换超时，已终止当前文件')

        def update(state, stage):
            try:
                seconds = max(0, int(state.get('out_time_us', 0))/1_000_000)
            except ValueError:
                seconds = 0
            fraction = min(.99, seconds/duration) if duration else None
            if fraction is not None:
                fraction = .45*fraction if stage == 'palette' else .45+.55*fraction
            progress({'seconds': seconds, 'fraction': fraction, 'stage': stage,
                      'elapsed': time.monotonic()-started})

        for stage, command in zip(('palette', 'encode'), build_commands(ffmpeg, source, temporary, palette, options)):
            remaining = options.timeout-(time.monotonic()-started)
            if remaining <= 0:
                raise TimeoutError('转换超时，未发布输出')
            progress({'seconds': 0, 'fraction': 0 if stage == 'palette' else .45, 'stage': stage,
                      'elapsed': time.monotonic()-started})
            code, _, error = run_process(command, cancel, remaining, lambda state: update(state, stage))
            if code:
                raise ValueError(error.strip()[-1800:] or f'FFmpeg 退出码 {code}')
        check_cancelled(cancel)
        verify_gif(temporary)
        if time.monotonic()-started >= options.timeout:
            raise TimeoutError('转换超时，未发布输出')
        return publish_gif(temporary, source, options.overwrite, cancel)
    finally:
        temporary.unlink(missing_ok=True)
        if palette is not None:
            palette.unlink(missing_ok=True)


def convert_batch(selection, options, ffmpeg, cancel, progress=lambda event: None):
    options.validate()
    results = []
    for index, source in enumerate(selection.videos):
        if cancel.is_set():
            results.extend(GifFileResult(path, 'cancelled', error='未开始') for path in selection.videos[index:])
            break
        progress({'index': index, 'source': source, 'status': 'running', 'fraction': 0, 'seconds': 0})
        try:
            output = convert_file(ffmpeg, source, options, cancel,
                                  lambda event: progress(dict(event, index=index, source=source, status='running')))
            result = GifFileResult(source, 'ok', output=output)
        except TaskCancelled:
            result = GifFileResult(source, 'cancelled', error='已取消')
        except (OSError, ValueError, TimeoutError) as exc:
            result = GifFileResult(source, 'failed', error=(str(exc) or type(exc).__name__)[-2000:])
        results.append(result)
        progress({'index': index, 'source': source, 'status': result.status, 'result': result})
    return GifBatchResult(tuple(results), selection.skipped)
