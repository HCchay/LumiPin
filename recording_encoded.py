"""录屏的持续压缩暂存：有界片段、惰性随机读取、独立编码器超时保护。

片段写到一半时在后台预启动下一段编码器，写满后旧片段在后台收尾，
切段时编码线程不等待 FFmpeg 写完文件尾；硬件编码的新片段起不来时，
后续片段改用 FFV1 继续录制，已完成的硬件片段照常读取。
编码器进程出错时抛出 EncoderProcessError，附带 FFmpeg 的报错文字和退出码，
供后端区分“编码器确实不支持”和“运行环境的暂时问题”。
关闭缓存时，编码器刚写完的文件可能还在被安全软件扫描、暂时删不掉，
这时临时目录改在后台稍后重试删除，不让调用方（可能是界面线程）等待；进程退出前会再稍等片刻。
"""
from bisect import bisect_right
from collections import OrderedDict, deque
from collections.abc import Sequence
from pathlib import Path
import atexit
import logging
import shutil
import os
import subprocess
import tempfile
import threading
import time
import uuid
from PIL import Image, ImageOps
from recording_store import FrameView
from task_control import TaskCancelled, check_cancelled

_LOG = logging.getLogger(__name__)
TEMP_PREFIX = 'LumiPin-record-'
CODEC_NAMES = {'nvenc': 'H.264 RGB lossless (NVENC)', 'ffv1': 'FFV1'}


def encoder_candidates():
    """仅查找文件；可用性由有超时/取消保护的实际试编码判断。"""
    paths = [os.environ.get('LUMIPIN_RECORDING_FFMPEG'), os.environ.get('IMAGEIO_FFMPEG_EXE')]
    try:
        import imageio_ffmpeg
        binaries = Path(imageio_ffmpeg.__file__).parent / 'binaries'
        paths.extend(str(path) for path in sorted(binaries.glob('ffmpeg*'))
                     if path.is_file() and (os.name != 'nt' or path.suffix.lower() == '.exe'))
    except (ImportError, OSError, TypeError):
        pass
    paths.append(shutil.which('ffmpeg'))
    unique = {}
    for path in paths:
        if path and Path(path).is_file():
            absolute = str(Path(path).resolve())
            unique.setdefault(os.path.normcase(absolute), absolute)
    return list(unique.values())


def find_ffmpeg():
    candidates = encoder_candidates()
    return candidates[0] if candidates else None


def cleanup_stale_temp_dirs(max_age_seconds=3600, directory=None):
    """删除异常退出后遗留的录屏临时目录，返回删除数量。

    建议程序启动后在后台线程调用一次。目录及其中文件超过 max_age_seconds 未修改才处理；
    先改名再删除，仍被编码器、解码器或录制缓存占用的目录会因改名失败而跳过。
    """
    removed = 0
    try:
        cutoff = time.time() - max(0.0, float(max_age_seconds))
        for folder in Path(directory or tempfile.gettempdir()).glob(TEMP_PREFIX + '*'):
            try:
                if folder.is_symlink() or getattr(folder, 'is_junction', lambda: False)() or not folder.is_dir():
                    continue
                newest = folder.stat().st_mtime
                for child in folder.iterdir():
                    try:
                        newest = max(newest, child.stat().st_mtime)
                    except OSError:
                        pass
                if newest > cutoff:
                    continue
                staged = folder
                if '.stale-' not in folder.name:
                    staged = folder.with_name(f'{folder.name}.stale-{uuid.uuid4().hex[:8]}')
                    folder.rename(staged)
                shutil.rmtree(staged, ignore_errors=True)
                removed += not staged.exists()
            except Exception:
                continue
    except Exception:
        pass
    return removed


REMOVE_RETRY_DELAYS = (.05, .1, .2, .4, .8, 1.6, 3.2)  # 后台重试删除的间隔（秒），合计约 6 秒
EXIT_WAIT_SECONDS = 1.0             # 进程退出前最多再等多久，让后台删除做完
_REMOVALS = set()                   # 正在后台重试删除临时目录的线程
_REMOVALS_LOCK = threading.RLock()  # 可重入：垃圾回收触发的 __del__ 可能在持锁时再次进入


def _remove_later(path):
    """在后台线程里按递增间隔重试删除目录，不阻塞调用方；返回是否已安排。

    编码器刚退出时，安全软件常会扫描它写过的文件，扫描期间（实测约 0.1 秒）文件删不掉，
    稍等片刻就能删除。重试约 6 秒仍删不掉的目录，留给下次启动时的 cleanup_stale_temp_dirs。
    """
    path = str(path)
    delays = tuple(REMOVE_RETRY_DELAYS)
    registry = _REMOVALS

    def run():
        try:
            for delay in delays:
                time.sleep(delay)
                shutil.rmtree(path, ignore_errors=True)
                if not os.path.lexists(path):
                    return
            _LOG.info('录屏临时目录暂时无法删除，下次启动时再清理：%s', path)
        except Exception:
            _LOG.debug('后台删除录屏临时目录失败：%s', path, exc_info=True)
        finally:
            with _REMOVALS_LOCK:
                registry.discard(threading.current_thread())

    thread = threading.Thread(target=run, name='LumiRecordTempRemove', daemon=True)
    with _REMOVALS_LOCK:
        try:
            thread.start()
        except RuntimeError:
            # 解释器正在退出等情况下起不了新线程，目录留给下次启动时清理。
            _LOG.info('录屏临时目录暂时无法删除，下次启动时再清理：%s', path)
            return False
        # 在锁内登记：线程收尾时要拿同一把锁，不会在登记之前就把自己移除。
        registry.add(thread)
    return True


def wait_for_removals(timeout=None):
    """等待后台重试删除临时目录的线程结束，返回是否全部结束。

    timeout 是总时限（秒），None 表示一直等；没有后台删除时立即返回 True。
    """
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    current = threading.current_thread()
    with _REMOVALS_LOCK:
        threads = tuple(_REMOVALS)
    threads = [thread for thread in threads if thread is not current]
    for thread in threads:
        thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
    return not any(thread.is_alive() for thread in threads)


def _wait_at_exit():
    """进程退出前再稍等后台删除，避免刚关闭的缓存目录因进程结束而留到下次启动。"""
    try:
        wait_for_removals(EXIT_WAIT_SECONDS)
    except Exception:
        pass


atexit.register(_wait_at_exit)


class EncoderProcessError(OSError):
    """FFmpeg 编码器进程出错：附带报错文字、退出码和是否超时，供后端判断失败类型。

    只在编码器进程实际运行之后抛出；进程本身没能启动（找不到程序、没有权限、作业对象失败等）
    仍是普通 OSError。
    """
    def __init__(self, message, stderr='', returncode=None, timed_out=False):
        super().__init__(message)
        self.stderr = stderr or ''
        self.returncode = returncode
        self.timed_out = bool(timed_out)

    def prefixed(self, prefix='', suffix=''):
        """返回加了前后缀说明的新异常，保留报错文字、退出码和超时标记。"""
        return EncoderProcessError(f'{prefix}{self}{suffix}', self.stderr, self.returncode, self.timed_out)


def _annotated(exc, suffix):
    """在异常信息后追加说明，尽量保留原异常类型和编码器报错。"""
    if isinstance(exc, EncoderProcessError):
        return exc.prefixed(suffix=suffix)
    message = (str(exc) or type(exc).__name__) + suffix
    try:
        return type(exc)(message)
    except Exception:
        return OSError(message)


class _Encoder:
    """看门线程只终止本对象创建的编码器，阻塞的管道写入也能退出。"""
    def __init__(self, command, timeout, cancel=None):
        check_cancelled(cancel)
        self.timeout = timeout
        self.cancel = cancel
        self.deadline = 0.0
        self.timed_out = False
        self.stopped = threading.Event()
        self.errors = tempfile.TemporaryFile()
        self.job = None
        self.process = None
        self.watcher = None
        self._close_lock = threading.Lock()  # 收尾线程与取消可能同时关闭，作业句柄只释放一次
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=self.errors, bufsize=0,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) | (0x4 if os.name == 'nt' else 0))
            if os.name == 'nt':
                from spine_export import _WindowsJob
                self.job = _WindowsJob(self.process)
            self.watcher = threading.Thread(target=self._watch, name='LumiRecordEncoderWatch', daemon=True)
            self.watcher.start()
        except Exception:
            self.close()
            raise

    def _watch(self):
        while not self.stopped.wait(.05):
            if self.cancel is not None and self.cancel.is_set():
                self.kill()
                return
            if self.deadline and time.monotonic() >= self.deadline and self.process.poll() is None:
                self.timed_out = True
                self.kill()
                return

    def write(self, data, timeout=None):
        check_cancelled(self.cancel)
        self.deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        try:
            remaining = memoryview(data).cast('B')
            while remaining:
                written = self.process.stdin.write(remaining)
                if not written:
                    raise OSError('编码器停止接收录屏数据')
                remaining = remaining[written:]
        except (OSError, ValueError) as exc:
            self.deadline = 0.0  # 下面等待进程退出时不再触发看门线程的超时判断
            check_cancelled(self.cancel)
            raise self.exit_error() from exc
        finally:
            self.deadline = 0.0

    def error_text(self):
        try:
            self.errors.seek(0)
            return self.errors.read(4096).decode('utf-8', 'replace')[-1200:].strip()
        except (OSError, ValueError):
            return ''

    def exit_error(self):
        """编码器停止接收数据时稍等进程退出，再带上报错文字和退出码生成异常。"""
        process = self.process
        try:
            process.wait(timeout=1)
        except Exception:
            pass  # 仍未退出时退出码为空，由调用方按原流程关闭进程
        detail = self.error_text()
        message = '录屏编码器响应超时' if self.timed_out else '录屏编码器已退出'
        return EncoderProcessError(message + (f'：{detail}' if detail else ''), detail,
                                   process.returncode, self.timed_out)

    def seal(self):
        """关闭输入让编码器写完文件尾，不在调用线程等待；看门线程限定收尾时长。"""
        self.deadline = time.monotonic() + self.timeout
        try:
            self.process.stdin.close()
        except (OSError, ValueError):
            pass

    def wait_exit(self):
        try:
            try:
                self.process.wait(timeout=self.timeout + 1)
            except subprocess.TimeoutExpired:
                self.timed_out = True
            check_cancelled(self.cancel)
            if self.timed_out or self.process.returncode:
                detail = self.error_text()
                message = '录屏编码器响应超时' if self.timed_out else '录屏编码失败'
                raise EncoderProcessError(message + (f'：{detail}' if detail else ''), detail,
                                          self.process.returncode, self.timed_out)
        finally:
            self.close()

    def finish(self):
        self.seal()
        self.wait_exit()

    def kill(self):
        with self._close_lock:
            job, self.job = self.job, None
        if job is not None:
            try:
                job.close()
            except Exception:
                pass
        process = self.process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

    def close(self):
        """逐步释放；任一步失败或等待超时都不跳过后续清理，可重复调用。"""
        self.stopped.set()
        self.kill()
        process = self.process
        if process is not None:
            try:
                process.wait(timeout=3)
            except Exception:
                pass
            try:
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
            except Exception:
                pass
        watcher = self.watcher
        if watcher is not None and watcher is not threading.current_thread():
            try:
                watcher.join(timeout=.3)
            except Exception:
                pass
        try:
            self.errors.close()
        except Exception:
            pass


def write_video_stream(command, packets, total, cancel=None, progress=None):
    """逐帧写入 FFmpeg，等待管道或文件尾时均可取消。"""
    encoder = _Encoder(command, timeout=60, cancel=cancel)
    try:
        for index in range(total):
            check_cancelled(cancel)
            encoder.write(next(packets), timeout=10)
            if progress:
                progress(index + 1, total)
        encoder.finish()
    finally:
        encoder.close()


class _Segment:
    """单个编码片段；后台收尾线程只写本对象字段，不取缓存锁。"""
    def __init__(self, path, hardware, encode_size):
        self.path = path
        self.hardware = hardware
        self.encode_size = encode_size
        self.encoder = None
        self.skip = 0  # 片段开头的预热帧数，读取时跳过
        self.pending = 0
        self.bytes = 0
        self.error = ''
        self.failure = None  # 收尾失败时的原异常，提交时原样抛出，保留编码器报错和退出码
        self.start_error = ''
        self.fallback_reason = ''
        self.cancelled = False
        self.ready = threading.Event()
        self.done = threading.Event()
        self.thread = None

    def release(self):
        """关闭编码器并删除未完成的文件，可重复调用。"""
        encoder, self.encoder = self.encoder, None
        if encoder is not None:
            encoder.close()
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def discard(self):
        self.cancelled = True
        self.release()


def _finish_segment(segment):
    """等待编码器写完文件尾并检查结果。"""
    try:
        encoder = segment.encoder
        if encoder is None:
            raise OSError('录制已取消')
        encoder.wait_exit()
        size = segment.path.stat().st_size if segment.path.exists() else 0
        if not size:
            raise OSError('录屏编码器没有生成有效片段')
        segment.bytes = size
    except Exception as exc:
        segment.error = str(exc) or type(exc).__name__
        segment.failure = exc
    finally:
        segment.encoder = None
        segment.done.set()


def _has_output(path):
    try:
        with open(path, 'rb') as file:
            return file.seek(0, 2) > 0
    except OSError:
        return False


def _fit_frame(image, size):
    """录制途中分辨率或缩放比例变化时，等比缩放并居中补黑边，保持片段尺寸一致。"""
    return ImageOps.pad(image.convert('RGB'), size, Image.Resampling.BILINEAR, color=(0, 0, 0))


class EncodedFrameStore(Sequence):
    """不透明录屏帧以无损 RGB 视频片段保存；append 应在录制工作线程调用。

    finish 后可随机读取、切片和惰性导出。读取时只保留最多两个解码器，
    不把整段像素放进内存。编码失败保留已经完整提交的片段。
    double_buffer 为真时提前启动下一段并在后台收尾旧段；硬件编码会先写一帧黑色预热帧，
    confirm_start 为真时等到输出文件出现数据才算启动成功，预热帧在读取时跳过。
    """
    def __init__(self, directory=None, reserve_bytes=512*1024*1024, segment_frames=120,
                 fps=30, ffmpeg=None, io_timeout=10, codec="ffv1", *, double_buffer=True,
                 start_timeout=5.0, confirm_start=True, hardware_fallback=True):
        self.directory = str(directory or tempfile.gettempdir())
        self.reserve_bytes = reserve_bytes
        self.segment_frames = max(1, int(segment_frames))
        self.fps = max(1, min(60, float(fps)))
        self.ffmpeg = ffmpeg or find_ffmpeg()
        self.io_timeout = io_timeout
        if codec not in CODEC_NAMES:
            raise ValueError('未知录屏编码器')
        self.codec = CODEC_NAMES[codec]
        self._hardware = self._configured_hardware = codec == 'nvenc'
        self.double_buffer = bool(double_buffer)
        self.start_timeout = max(.2, float(start_timeout))
        self.confirm_start = bool(confirm_start)
        self.hardware_fallback = bool(hardware_fallback)
        self.on_hardware_failure = None
        self.hardware_fallback_reason = ''
        self.resized_frames = 0
        self.segment_codecs = []
        self._lock = threading.RLock()
        self._aux_lock = threading.Lock()  # 只保护片段编号与 _owned，持有期间不做阻塞操作
        self._segments = []
        self._starts = []
        self._count = 0
        self._length = 0
        self._current = None
        self._spare = None
        self._sealing = deque()
        self._owned = set()
        self._retired = []
        self._serial = 0
        self._planes = None
        self._interrupted = False
        self._temporary = None
        self._owner_file = None
        self._size = None
        self._captures = OrderedDict()
        self._readers = 0
        self.closed = False
        self._sealed_bytes = 0
        self._free_checked_at = 0.0
        self._free_estimate = 0

    def configure_encoder(self, executable, codec):
        """开始接收画面前设置已验证的后端，不改变已有片段的编码参数。"""
        with self._lock:
            if self._length or self._current is not None or self._sealing or self.closed:
                raise RuntimeError('录制已开始，不能切换编码器')
            if codec not in CODEC_NAMES:
                raise ValueError('未知录屏编码器')
            self.ffmpeg = executable
            self._hardware = self._configured_hardware = codec == 'nvenc'
            self.codec = CODEC_NAMES[codec]
            self.hardware_fallback_reason = ''

    def __len__(self):
        return self._length

    @property
    def disk_bytes(self):
        with self._lock:
            total = self._sealed_bytes
            for segment in (*self._sealing, self._current):
                if segment is not None:
                    try:
                        total += segment.path.stat().st_size
                    except OSError:
                        pass
            return total

    def _check_space(self, raw_bytes):
        now = time.monotonic()
        needed = self.reserve_bytes + raw_bytes*2
        if now-self._free_checked_at >= .5 or self._free_estimate < needed:
            self._free_estimate = shutil.disk_usage(self.directory).free
            self._free_checked_at = now
        if self._free_estimate < needed:
            raise OSError('临时磁盘剩余空间不足，已停止录制；完整片段仍可导出。')
        self._free_estimate -= raw_bytes*2

    def _ensure_directory(self):
        if not self.ffmpeg:
            raise OSError('未找到 FFmpeg，无法启动压缩录屏缓存')
        if self._temporary is None:
            self._temporary = tempfile.TemporaryDirectory(prefix=TEMP_PREFIX, dir=self.directory,
                                                          ignore_cleanup_errors=True)
            try:
                # 录制期间保持打开：启动时清理旧目录会因无法改名而跳过正在使用的目录。
                self._owner_file = open(Path(self._temporary.name)/'.owner', 'wb')
            except OSError:
                self._owner_file = None

    def _segment_path(self):
        with self._aux_lock:
            self._serial += 1
            return Path(self._temporary.name)/f'{self._serial:06d}.mkv'

    def _encode_size(self, hardware):
        w,h = self._size
        return (max(256, w+w%2), max(256, h+h%2)) if hardware else (w,h)

    def _new_segment(self, hardware):
        self._ensure_directory()
        return _Segment(self._segment_path(), hardware, self._encode_size(hardware))

    def _command(self, segment):
        ew,eh = segment.encode_size
        raw_format = ['-pix_fmt', 'yuv444p', '-color_range', 'pc', '-colorspace', 'rgb'] if segment.hardware else ['-pix_fmt', 'rgb24']
        codec_args = (['-c:v', 'h264_nvenc', '-preset', 'p1', '-tune', 'lossless',
                       '-profile:v', 'high444p', '-rc', 'constqp', '-qp', '0', '-pix_fmt', 'yuv444p',
                       '-colorspace', 'rgb', '-color_range', 'pc', '-bf', '0', '-g', '30', '-zerolatency', '1', '-delay', '0', '-surfaces', '4']
                      if segment.hardware else
                      ['-c:v', 'ffv1', '-level', '3', '-g', '1', '-slicecrc', '1', '-threads', '2', '-pix_fmt', 'bgr0'])
        return [self.ffmpeg, '-y', '-v', 'error', '-filter_threads', '1', '-f', 'rawvideo', *raw_format,
                '-video_size', f'{ew}x{eh}', '-framerate', str(self.fps), '-i', 'pipe:0', '-an',
                *codec_args, '-flush_packets', '1', str(segment.path)]

    def _disown(self, segment):
        with self._aux_lock:
            self._owned.discard(segment)

    def _check_halted(self, segment, cancel=None):
        if cancel is not None and cancel.is_set():
            raise TaskCancelled()
        if self._interrupted or self.closed or segment.cancelled:
            raise OSError('录制已取消')

    def _launch(self, segment, cancel=None):
        """启动片段编码器；硬件片段先写预热帧，并按需等到输出文件出现数据。"""
        with self._aux_lock:
            self._owned.add(segment)
        try:
            self._check_halted(segment, cancel)
            encoder = segment.encoder = _Encoder(self._command(segment), self.io_timeout)
            self._check_halted(segment, cancel)
            if segment.hardware:
                ew,eh = segment.encode_size
                # NVENC 收到首帧才真正打开编码器；先写一帧黑色预热帧确认可用，读取时跳过。
                try:
                    encoder.write(bytes(ew*eh*3), timeout=self.start_timeout)
                except EncoderProcessError as exc:
                    # 异常已带上 FFmpeg 的报错，回退原因和暂时失败判断都依赖这段文字。
                    raise exc.prefixed('硬件编码器启动失败：') from exc
                segment.skip = 1
                if self.confirm_start:
                    deadline = time.monotonic() + self.start_timeout
                    while not _has_output(segment.path):
                        self._check_halted(segment, cancel)
                        if encoder.process.poll() is not None:
                            detail = encoder.error_text()
                            raise EncoderProcessError('硬件编码器启动失败：' + (detail or '进程已退出'),
                                                      detail, encoder.process.returncode)
                        if time.monotonic() >= deadline:
                            raise EncoderProcessError('硬件编码器启动超时', encoder.error_text(), timed_out=True)
                        time.sleep(.02)
                    self._check_halted(segment, cancel)
        except BaseException:
            segment.release()
            self._disown(segment)
            raise

    def _prepare_into(self, segment, cancel=None):
        """启动片段；硬件编码失败且未被取消时，在同一片段对象上改用 FFV1 重试。"""
        try:
            self._launch(segment, cancel)
            return
        except TaskCancelled:
            raise
        except Exception as exc:
            if (not segment.hardware or not self.hardware_fallback or segment.cancelled
                    or self._interrupted or self.closed):
                raise
            reason = str(exc) or type(exc).__name__
        segment.hardware = False
        segment.fallback_reason = reason
        segment.skip = 0
        segment.path = self._segment_path()
        segment.encode_size = self._encode_size(False)
        try:
            self._launch(segment, cancel)
        except TaskCancelled:
            raise
        except Exception as exc:
            if segment.cancelled or self._interrupted or self.closed:
                raise
            # 两种编码都没起来时一并说明硬件失败的原因，便于判断是驱动问题还是运行环境问题。
            raise _annotated(exc, f'（此前硬件编码启动失败：{reason[-300:]}）') from exc

    def _prepare_spare(self, segment):
        try:
            self._prepare_into(segment)
        except BaseException as exc:
            segment.start_error = str(exc) or type(exc).__name__
        finally:
            segment.ready.set()

    def _spare_due(self, pending):
        """当前片段写到一半、且旧片段都已收尾时预启动下一段；写到约 85% 仍未收尾也照常启动。

        避免旧片段收尾和新片段启动的两个 FFmpeg 同时抢 CPU 与显卡，又不拖到切段时才同步启动。
        """
        half = max(1, self.segment_frames//2)
        if pending < half:
            return False
        late = max(half, self.segment_frames*17//20)
        return pending >= late or all(segment.done.is_set() for segment in self._sealing)

    def _start_spare(self):
        if self._spare is not None or self._interrupted or self.closed:
            return
        segment = self._spare = self._new_segment(self._hardware)
        segment.thread = threading.Thread(target=self._prepare_spare, args=(segment,),
                                          name='LumiRecordSegmentStart', daemon=True)
        segment.thread.start()

    def _note_fallback(self, reason):
        """硬件编码改用 FFV1：只在首次发生时记录并通知，后续片段直接用 FFV1。"""
        if not self._hardware:
            return
        mixed = bool(self._count or self._sealing)
        self._hardware = False
        self.hardware_fallback_reason = reason
        self.codec = CODEC_NAMES['nvenc'] + ' + ' + CODEC_NAMES['ffv1'] if mixed else CODEC_NAMES['ffv1']
        _LOG.warning('硬件编码片段无法启动，后续片段改用 FFV1：%s', reason)
        callback = self.on_hardware_failure
        if callback is not None:
            try:
                callback(reason)
            except Exception:
                _LOG.exception('记录硬件编码失败结果时出错')

    def _accept(self, segment):
        if segment.fallback_reason:
            self._note_fallback(segment.fallback_reason)

    def _next_segment(self):
        spare, self._spare = self._spare, None
        if spare is not None:
            spare.ready.wait(2*self.start_timeout + self.io_timeout)
            encoder = spare.encoder
            if (spare.ready.is_set() and not spare.start_error and encoder is not None
                    and encoder.process.poll() is None):
                self._accept(spare)
                return spare
            if spare.fallback_reason:
                self._note_fallback(spare.fallback_reason)
            _LOG.info('预启动的录屏片段不可用，改为同步启动：%s', spare.start_error or '编码器已退出或启动超时')
            self._retire(spare)
        segment = self._new_segment(self._hardware)
        self._prepare_into(segment)
        self._accept(segment)
        return segment

    def prestart(self, size, cancel=None):
        """开始采集前启动首个片段的编码器；硬件编码起不来时直接改用 FFV1。"""
        size = tuple(map(int, size))
        if len(size) != 2 or min(size) <= 0:
            raise ValueError('录屏尺寸无效')
        with self._lock:
            if self.closed:
                raise OSError('录制缓存已关闭')
            if self._length or self._current is not None or self._sealing:
                return
            self._size = size
            try:
                segment = self._new_segment(self._hardware)
                self._prepare_into(segment, cancel)
            except BaseException:
                self._size = None
                raise
            self._accept(segment)
            self._current = segment

    def _payload(self, image, segment):
        if image.mode != 'RGB':
            image = image.convert('RGB')
        if not segment.hardware:
            return image.tobytes()
        import numpy as np
        ew,eh = segment.encode_size
        w,h = image.size
        planes = self._planes
        if planes is None or planes.shape != (3, eh, ew):
            planes = self._planes = np.zeros((3, eh, ew), dtype=np.uint8)
        # 直接以 G/B/R 平面编码，输入和输出都标记全范围 RGB，
        # 避免 RGB/YUV 换算或有限范围扩展改变游戏 UI 像素。
        # 按单通道打包后放进平面缓冲，比整帧转数组再跨步拆分更快（4K 约省四分之一）。
        # 平面缓冲在片段间复用，补边区域始终为黑色；写入管道完成后才会被下一帧覆盖。
        for plane, band in zip(planes, ('G', 'B', 'R')):
            plane[:h, :w] = np.frombuffer(image.tobytes('raw', band), dtype=np.uint8).reshape(h, w)
        return memoryview(planes).cast('B')

    def append(self, image):
        with self._lock:
            if self.closed:
                raise OSError('录制缓存已关闭')
            if image.width <= 0 or image.height <= 0:
                raise ValueError('录屏帧尺寸无效')
            self._collect()
            if self._size is None:
                self._size = image.size
            elif image.size != self._size:
                image = _fit_frame(image, self._size)
                self.resized_frames += 1
            self._check_space(self._size[0]*self._size[1]*3)
            if self._current is None:
                self._current = self._next_segment()
            segment = self._current
            try:
                segment.encoder.write(self._payload(image, segment))
            except Exception:
                self._discard_current()
                raise
            segment.pending += 1
            self._length += 1
            if self.double_buffer and self._spare is None and self._spare_due(segment.pending):
                self._start_spare()
            if segment.pending >= self.segment_frames:
                self._seal_current()

    def _seal_current(self):
        segment, self._current = self._current, None
        if segment.encoder is not None:
            segment.encoder.seal()
        self._sealing.append(segment)
        if self.double_buffer:
            segment.thread = threading.Thread(target=_finish_segment, args=(segment,),
                                              name='LumiRecordSegmentFinish', daemon=True)
            segment.thread.start()
        else:
            _finish_segment(segment)
            self._collect()

    def _commit(self, segment):
        self._starts.append(self._count)
        self._segments.append((segment.path, segment.pending, segment.skip))
        self.segment_codecs.append('nvenc' if segment.hardware else 'ffv1')
        self._count += segment.pending
        self._sealed_bytes += segment.bytes

    def _collect(self):
        """按顺序提交已收尾的片段；某段失败时丢弃它及之后的片段，错误只报告一次。"""
        while self._sealing and self._sealing[0].done.is_set():
            segment = self._sealing.popleft()
            self._disown(segment)
            if segment.error:
                error, failure = segment.error, segment.failure
                self._retire(segment)
                doomed = [*self._sealing, self._current, self._spare]
                self._sealing.clear()
                self._current = self._spare = None
                for other in doomed:
                    self._retire(other)
                self._length = self._count
                if isinstance(failure, OSError):
                    raise failure  # 保留编码器报错和退出码，供后端区分失败类型
                raise OSError(error)
            self._commit(segment)

    def finish(self):
        with self._lock:
            current = self._current
            if current is not None:
                if current.pending:
                    self._seal_current()
                else:
                    self._current = None
                    self._retire(current)
            spare, self._spare = self._spare, None
            self._retire(spare)
            for segment in tuple(self._sealing):
                if not segment.done.wait(self.io_timeout + 5):
                    segment.error = segment.error or '录屏编码器响应超时'
                    segment.discard()
                    segment.done.set()
            self._collect()

    def interrupt(self):
        """取消时不等待写入锁，仅中断本缓存拥有的编码器管道，包括正在启动的片段。"""
        self._interrupted = True
        with self._aux_lock:
            segments = tuple(self._owned)
        for segment in segments:
            encoder = segment.encoder
            if encoder is not None:
                encoder.kill()

    def _retire(self, segment):
        """丢弃片段；后台线程可能仍在退出，清理目录前统一等待。"""
        if segment is None:
            return
        segment.discard()
        self._disown(segment)
        thread = segment.thread
        if thread is not None and thread.is_alive():
            self._retired.append(segment)

    def _discard_current(self):
        current, self._current = self._current, None
        if current is not None:
            self._length -= current.pending
            self._retire(current)

    def __getitem__(self, index):
        # 切片只记录索引，不应等待后台解码器或磁盘读取锁。
        if isinstance(index, slice):
            return FrameView(self, range(len(self))[index])
        with self._lock:
            self.finish()
            if index < 0:
                index += len(self)
            if not 0 <= index < len(self):
                raise IndexError(index)
            import cv2
            segment = bisect_right(self._starts, index)-1
            path, count, skip = self._segments[segment]
            local_index = index-self._starts[segment]+skip
            capture = self._captures.get(segment)
            if capture is None:
                capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG,
                    [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 3000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
                if not capture.isOpened():
                    capture.release()
                    raise OSError('无法读取录制视频片段')
                self._captures[segment] = capture
                while len(self._captures) > 2:
                    self._captures.popitem(last=False)[1].release()
            self._captures.move_to_end(segment)
            positioned = True
            if round(capture.get(cv2.CAP_PROP_POS_FRAMES)) != local_index:
                positioned = capture.set(cv2.CAP_PROP_POS_FRAMES, local_index)
            success, frame = capture.read() if positioned else (False, None)
            if not success:
                # 某些单帧 Matroska 的索引回跳失败；重新打开并顺序读到目标，
                # 片段本身有固定帧数上限，不读取整段录屏到内存。
                capture.release()
                capture = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG,
                    [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 3000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
                self._captures[segment] = capture
                for _ in range(local_index+1):
                    success, frame = capture.read()
                    if not success:
                        raise OSError('录制视频片段不完整')
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            if image.size != self._size:
                image = image.crop((0, 0, *self._size))
            return image

    def retain_reader(self):
        with self._lock:
            if self.closed:
                raise OSError('录制缓存已关闭')
            self.finish()
            self._readers += 1
        released = False
        def release():
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                self._readers -= 1
                if self.closed and not self._readers:
                    self._cleanup()
        return release

    def _cleanup(self):
        doomed = [self._current, self._spare, *self._sealing]
        self._current = self._spare = None
        self._sealing.clear()
        for segment in doomed:
            self._retire(segment)
        with self._aux_lock:
            owned = tuple(self._owned)
            self._owned.clear()
        for segment in owned:
            self._retire(segment)
        retired, self._retired = self._retired, []
        for segment in retired:
            thread = segment.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(2)
        for capture in self._captures.values():
            capture.release()
        self._captures.clear()
        owner, self._owner_file = self._owner_file, None
        if owner is not None:
            try:
                owner.close()
            except OSError:
                pass
        if self._temporary is not None:
            name = self._temporary.name
            self._temporary.cleanup()
            self._temporary = None
            if os.path.lexists(name):
                # 编码器刚退出时，安全软件常会扫描它写过的文件，扫描期间删不掉；
                # 改在后台稍后重试，这里不等待（调用方可能是界面线程）。
                _remove_later(name)
        self._segments.clear()
        self._starts.clear()
        self.segment_codecs.clear()
        self._count = self._sealed_bytes = self._length = 0
        self._size = None
        self._planes = None

    def clear(self):
        with self._lock:
            if self._readers:
                raise OSError('导出任务尚未结束，请稍候再录制')
            self._cleanup()
            self.closed = False
            self._interrupted = False
            self._hardware = self._configured_hardware
            self.codec = CODEC_NAMES['nvenc' if self._hardware else 'ffv1']
            self.hardware_fallback_reason = ''
            self.resized_frames = 0
            self._free_checked_at = 0.0

    def close(self):
        with self._lock:
            self.closed = True
            if not self._readers:
                self._cleanup()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
