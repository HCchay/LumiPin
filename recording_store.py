# -*- coding: utf-8 -*-
"""录屏原始帧的磁盘暂存与惰性剪辑视图，不在列表中保留整段像素。"""
import os
import shutil
import tempfile
import threading
import time
from bisect import bisect_right
from collections.abc import Sequence
from numbers import Real
from task_control import check_cancelled
from PIL import Image, GifImagePlugin

_GIF_TICK_MS = 10
_GIF_MIN_TICKS = 2
_GIF_MAX_TICKS = 65535


class FrameView(Sequence):
    def __init__(self, source, indices):
        self.source = source
        self.indices = indices

    def __len__(self):
        return len(self.indices)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return FrameView(self.source, self.indices[index])
        return self.source[self.indices[index]]

    def __iter__(self):
        previous = None
        for index in self.indices:
            if index != previous:
                frame = self.source[index]
                previous = index
            yield frame


class _TimedFrameIndices(Sequence):
    """每个采集帧只存一个开始帧号，长停顿由索引映射补帧。"""

    def __init__(self, starts, ticks):
        self.starts = starts
        self.ticks = ticks

    def __len__(self):
        return len(self.ticks)

    def __getitem__(self, index):
        tick = self.ticks[index]
        if isinstance(index, slice):
            return _TimedFrameIndices(self.starts, tick)
        return bisect_right(self.starts, tick) - 1


def resample_video_frames(frames, timestamps, fps, last_frame_seconds):
    """将剪辑时间轴量化到固定帧率，保留首尾，并按真实间距停留。"""
    origin = timestamps[0]
    duration = timestamps[-1] - origin + last_frame_seconds
    count = max(2, round(duration * fps))
    starts = [0]
    starts.extend(max(1, min(count - 1, round((stamp - origin) * fps))) for stamp in timestamps[1:])
    return FrameView(frames, _TimedFrameIndices(starts, range(count)))


class DiskFrameStore(Sequence):
    """顺序写入、按索引读取无损 RGB/RGBA 像素；关闭时自动删除临时文件。"""
    def __init__(self, directory=None, reserve_bytes=512 * 1024 * 1024):
        self.directory = directory or tempfile.gettempdir()
        self.reserve_bytes = reserve_bytes
        self._file = None
        self._entries = []
        self.disk_bytes = 0
        self.closed = False
        self._lock = threading.RLock()
        self._readers = 0
        self._free_estimate = 0
        self._free_checked_at = 0.0
        self._dirty = False

    def __len__(self):
        return len(self._entries)

    def append(self, image):
        with self._lock:
            if self.closed:
                raise OSError("录制缓存已关闭")
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGB")
            length = image.width * image.height * len(image.getbands())
            now = time.monotonic()
            needed = self.reserve_bytes + length
            if (self._free_estimate < needed + 64 * 1024 * 1024
                    or now - self._free_checked_at >= 0.5):
                self._free_estimate = shutil.disk_usage(self.directory).free
                self._free_checked_at = now
            if self._free_estimate < needed:
                raise OSError("临时磁盘剩余空间不足，已停止录制；已录制内容仍可导出。")
            if self._file is None:
                self._file = tempfile.TemporaryFile(
                    prefix="LumiPin-record-", suffix=".raw", dir=self.directory, buffering=4 * 1024 * 1024)
            payload = image.tobytes()
            self._file.seek(self.disk_bytes)
            try:
                remaining = memoryview(payload)
                while remaining:
                    written = self._file.write(remaining)
                    if not written:
                        raise OSError("无法写入录制缓存")
                    remaining = remaining[written:]
            except OSError:
                self._file.flush()
                self._file.truncate(self.disk_bytes)
                raise
            self._dirty = True
            self._free_estimate = max(0, self._free_estimate - length)
            self._entries.append((self.disk_bytes, length, image.size, image.mode))
            self.disk_bytes += length

    def __getitem__(self, index):
        # 切片只记录索引，不应等待后台解码器或磁盘读取锁。
        if isinstance(index, slice):
            return FrameView(self, range(len(self))[index])
        with self._lock:
            offset, length, size, mode = self._entries[index]
            if self._dirty and self._file is not None:
                self._file.flush()
                self._dirty = False
            self._file.seek(offset)
            payload = self._file.read(length)
            if len(payload) != length:
                raise OSError("录制缓存不完整，无法读取这一帧")
            return Image.frombytes(mode, size, payload)

    def clear(self):
        with self._lock:
            if self._readers:
                raise OSError("导出任务尚未结束，请稍候再录制")
            if self._file is not None:
                self._file.seek(0)
                self._file.truncate(0)
            self._entries.clear()
            self.disk_bytes = 0
            self.closed = False
            self._free_estimate = 0
            self._free_checked_at = 0.0
            self._dirty = False

    def retain_reader(self):
        with self._lock:
            if self.closed:
                raise OSError("录制缓存已关闭")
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
                    self._close_file()
        return release

    def _close_file(self):
        if self._file is not None:
            self._file.close()
            self._file = None
        self._entries.clear()
        self.disk_bytes = 0

    def close(self):
        with self._lock:
            self.closed = True
            if not self._readers:
                self._close_file()

    def __del__(self):
        self.close()


def export_gif_stream(frames, path, durations, cancel=None, progress=None):
    """逐帧编码 GIF，避免 Pillow 的 save_all 在内部累积全部帧。"""
    if not frames:
        raise ValueError("没有可导出的帧")
    folder = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".LumiPin-gif-", suffix=".gif", dir=folder)
    try:
        with os.fdopen(fd, "wb") as output:
            elapsed_ms = 0.0
            written_ticks = 0
            for i, source in enumerate(frames):
                check_cancelled(cancel)
                frame = source.convert("RGB").quantize(colors=256)
                if i == 0:
                    blocks, _ = GifImagePlugin.getheader(frame, info={"loop": 0})
                    for block in blocks:
                        output.write(block)
                duration = durations if isinstance(durations, Real) else durations[i]
                elapsed_ms += max(_GIF_MIN_TICKS * _GIF_TICK_MS, duration)
                # GIF 只能记录 10ms 的倍数，量化累计时间，避免逐帧舍入改变整体播放速度。
                next_tick = max(written_ticks + _GIF_MIN_TICKS, round(elapsed_ms / _GIF_TICK_MS))
                remaining = next_tick - written_ticks
                written_ticks = next_tick
                while remaining:
                    check_cancelled(cancel)
                    ticks = min(_GIF_MAX_TICKS, remaining)
                    if remaining - ticks == 1:
                        ticks -= 1  # 给最后一个片段留下 20ms，避免产生过短的重复帧。
                    for block in GifImagePlugin.getdata(frame, duration=ticks * _GIF_TICK_MS,
                                                       disposal=2, include_color_table=True):
                        output.write(block)
                    remaining -= ticks
                if progress:
                    progress(i + 1, len(frames))
            output.write(b";")
        check_cancelled(cancel)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
