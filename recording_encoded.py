"""录屏的持续压缩暂存：有界片段、惰性随机读取、独立编码器超时保护。"""
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
import shutil
import os
import subprocess
import tempfile
import threading
import time
from PIL import Image
from recording_store import FrameView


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


class _Encoder:
    """看门线程只终止本对象创建的编码器，阻塞的管道写入也能退出。"""
    def __init__(self, command, timeout):
        self.timeout = timeout
        self.deadline = 0.0
        self.timed_out = False
        self.stopped = threading.Event()
        self.errors = tempfile.TemporaryFile()
        self.job = None
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=self.errors, bufsize=0,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) | (0x4 if os.name == 'nt' else 0))
            if os.name == 'nt':
                from spine_export import _WindowsJob
                self.job = _WindowsJob(self.process)
        except Exception:
            if hasattr(self, 'process'):
                if self.process.poll() is None:
                    self.process.kill()
                self.process.wait(timeout=3)
            self.errors.close()
            raise
        self.watcher = threading.Thread(target=self._watch, name='LumiRecordEncoderWatch', daemon=True)
        self.watcher.start()

    def _watch(self):
        while not self.stopped.wait(.05):
            if self.deadline and time.monotonic() >= self.deadline and self.process.poll() is None:
                self.timed_out = True
                self.process.kill()
                return

    def write(self, data):
        self.deadline = time.monotonic() + self.timeout
        try:
            remaining = memoryview(data)
            while remaining:
                written = self.process.stdin.write(remaining)
                if not written:
                    raise OSError('编码器停止接收录屏数据')
                remaining = remaining[written:]
        except (BrokenPipeError, OSError) as exc:
            raise OSError('录屏编码器响应超时' if self.timed_out else '录屏编码器已退出') from exc
        finally:
            self.deadline = 0.0

    def finish(self):
        self.deadline = time.monotonic() + self.timeout
        try:
            self.process.stdin.close()
            self.process.wait(timeout=self.timeout + 1)
            if self.timed_out or self.process.returncode:
                self.errors.seek(0)
                message = self.errors.read(4096).decode('utf-8', 'replace')[-1200:]
                raise OSError('录屏编码器响应超时' if self.timed_out else '录屏编码失败：' + message)
        finally:
            self.close()

    def close(self):
        self.stopped.set()
        if self.job:
            self.job.close()
            self.job = None
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=3)
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        self.watcher.join(timeout=.3)
        self.errors.close()


class EncodedFrameStore(Sequence):
    """不透明录屏帧以无损 RGB 视频片段保存；append 应在录制工作线程调用。

    finish 后可随机读取、切片和惰性导出。读取时只保留最多两个解码器，
    不把整段像素放进内存。编码失败保留已经完整提交的片段。
    """
    def __init__(self, directory=None, reserve_bytes=512*1024*1024, segment_frames=120,
                 fps=30, ffmpeg=None, io_timeout=10, codec="ffv1"):
        self.directory = str(directory or tempfile.gettempdir())
        self.reserve_bytes = reserve_bytes
        self.segment_frames = max(1, int(segment_frames))
        self.fps = max(1, min(60, float(fps)))
        self.ffmpeg = ffmpeg or find_ffmpeg()
        self.io_timeout = io_timeout
        if codec not in ('ffv1', 'nvenc'):
            raise ValueError('未知录屏编码器')
        self.codec = 'H.264 RGB lossless (NVENC)' if codec == 'nvenc' else 'FFV1'
        self._hardware = codec == 'nvenc'
        self._lock = threading.RLock()
        self._segments = []
        self._starts = []
        self._count = 0
        self._length = 0
        self._pending = 0
        self._encoder = None
        self._finishing = None
        self._temporary = None
        self._current = None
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
            if self._length or self._encoder is not None or self.closed:
                raise RuntimeError('录制已开始，不能切换编码器')
            if codec not in ('ffv1', 'nvenc'):
                raise ValueError('未知录屏编码器')
            self.ffmpeg = executable
            self._hardware = codec == 'nvenc'
            self.codec = 'H.264 RGB lossless (NVENC)' if self._hardware else 'FFV1'

    def __len__(self):
        return self._length

    @property
    def disk_bytes(self):
        with self._lock:
            current = self._current.stat().st_size if self._current and self._current.exists() else 0
            return self._sealed_bytes + current

    def _check_space(self, raw_bytes):
        now = time.monotonic()
        needed = self.reserve_bytes + raw_bytes*2
        if now-self._free_checked_at >= .5 or self._free_estimate < needed:
            self._free_estimate = shutil.disk_usage(self.directory).free
            self._free_checked_at = now
        if self._free_estimate < needed:
            raise OSError('临时磁盘剩余空间不足，已停止录制；完整片段仍可导出。')
        self._free_estimate -= raw_bytes*2

    def _start_segment(self):
        if not self.ffmpeg:
            raise OSError('未找到 FFmpeg，无法启动压缩录屏缓存')
        if self._temporary is None:
            self._temporary = tempfile.TemporaryDirectory(prefix='LumiPin-record-', dir=self.directory)
        self._current = Path(self._temporary.name)/f'{len(self._segments):06d}.mkv'
        w,h = self._size
        self._encode_size = (max(256, w+w%2), max(256, h+h%2)) if self._hardware else (w,h)
        ew,eh = self._encode_size
        raw_format = ['-pix_fmt', 'yuv444p', '-color_range', 'pc', '-colorspace', 'rgb'] if self._hardware else ['-pix_fmt', 'rgb24']
        codec_args = (['-c:v', 'h264_nvenc', '-preset', 'p1', '-tune', 'lossless',
                       '-profile:v', 'high444p', '-rc', 'constqp', '-qp', '0', '-pix_fmt', 'yuv444p',
                       '-colorspace', 'rgb', '-color_range', 'pc', '-bf', '0', '-g', '30', '-zerolatency', '1', '-delay', '0', '-surfaces', '4']
                      if self._hardware else
                      ['-c:v', 'ffv1', '-level', '3', '-g', '1', '-slicecrc', '1', '-threads', '2', '-pix_fmt', 'bgr0'])
        command = [self.ffmpeg, '-y', '-v', 'error', '-filter_threads', '1', '-f', 'rawvideo', *raw_format,
                   '-video_size', f'{ew}x{eh}', '-framerate', str(self.fps), '-i', 'pipe:0', '-an',
                   *codec_args, '-flush_packets', '1', str(self._current)]
        self._encoder = _Encoder(command, self.io_timeout)

    def append(self, image):
        with self._lock:
            if self.closed:
                raise OSError('录制缓存已关闭')
            if image.width <= 0 or image.height <= 0:
                raise ValueError('录屏帧尺寸无效')
            if self._size is not None and image.size != self._size:
                raise ValueError('同一录屏的帧尺寸必须一致')
            self._check_space(image.width*image.height*3)
            self._size = image.size
            if self._encoder is None:
                self._start_segment()
            try:
                rgb = image.convert('RGB')
                if self._hardware:
                    if rgb.size != self._encode_size:
                        padded = Image.new('RGB', self._encode_size)
                        padded.paste(rgb)
                        rgb = padded
                    # 直接以 G/B/R 平面编码，输入和输出都标记全范围 RGB，
                    # 避免 RGB/YUV 换算或有限范围扩展改变游戏 UI 像素。
                    payload = b''.join(rgb.getchannel(channel).tobytes() for channel in ('G','B','R'))
                else:
                    payload = rgb.tobytes()
                self._encoder.write(payload)
                self._pending += 1
                self._length = self._count + self._pending
                if self._pending >= self.segment_frames:
                    self.finish()
            except Exception:
                self._discard_current()
                raise

    def finish(self):
        with self._lock:
            if self._encoder is None:
                return
            encoder, self._encoder = self._encoder, None
            self._finishing = encoder
            try:
                encoder.finish()
                if not self._current.exists() or not self._current.stat().st_size:
                    raise OSError('录屏编码器没有生成有效片段')
                self._starts.append(self._count)
                self._segments.append((self._current, self._pending))
                self._count += self._pending
                self._sealed_bytes += self._current.stat().st_size
                self._pending = 0
                self._current = None
            except Exception:
                self._discard_current()
                raise
            finally:
                self._finishing = None

    def interrupt(self):
        """取消时不等待写入锁，仅中断本缓存拥有的编码器管道。"""
        encoder = self._encoder or self._finishing
        if encoder and encoder.process.poll() is None:
            try:
                encoder.process.kill()
            except OSError:
                pass

    def _discard_current(self):
        if self._encoder is not None:
            self._encoder.close()
            self._encoder = None
        if self._current is not None:
            self._current.unlink(missing_ok=True)
            self._current = None
        self._pending = 0
        self._length = self._count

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
            path, count = self._segments[segment]
            local_index = index-self._starts[segment]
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
        self._discard_current()
        for capture in self._captures.values():
            capture.release()
        self._captures.clear()
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None
        self._segments.clear()
        self._starts.clear()
        self._count = self._sealed_bytes = self._length = 0
        self._size = None

    def clear(self):
        with self._lock:
            if self._readers:
                raise OSError('导出任务尚未结束，请稍候再录制')
            self._cleanup()
            self.closed = False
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
