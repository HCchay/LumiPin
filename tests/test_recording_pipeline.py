"""录屏采集与编码管线回归：双缓冲切段、硬件编码回退、兼容性缓存与失败分类、DDA 重建与低频重试、
临时目录清理、收尾竞态与退出时等待后台线程。

硬件编码默认用 FFV1 替身模拟（同样按 G/B/R 平面输入、无损输出），不依赖显卡；
设置 LUMIPIN_TEST_NVENC_FFMPEG 后另外验证真实 NVENC 与 FFV1 混合分段。
全部使用临时目录和临时兼容性缓存，不抓取用户桌面，也不读写正式 userdata。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageStat

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 保持生产入口的 ONNX / Qt DLL 加载顺序。
import main
import pro_features
import recording_backend
import recording_capture
import recording_encoded
import recording_preview
import recording_session
from recording_capture import CaptureArea, DdaStream, DesktopCapture, DesktopOutput
from recording_encoded import (CODEC_NAMES, TEMP_PREFIX, EncodedFrameStore, EncoderProcessError,
                               cleanup_stale_temp_dirs, find_ffmpeg)
from recording_preview import RecordingDecoder
from recording_session import QUEUE_HARD_BYTES, RecordingSession, _preview_image, queue_frames_for
from recording_store import export_gif_stream
from task_control import TaskCancelled
from PyQt5.QtCore import QRect
from PyQt5.QtWidgets import QApplication

FFMPEG = find_ffmpeg()
REAL_POPEN = subprocess.Popen
NVENC_FFMPEG = os.environ.get('LUMIPIN_TEST_NVENC_FFMPEG')
MIXED = CODEC_NAMES['nvenc'] + ' + ' + CODEC_NAMES['ffv1']
PALETTE = ((231, 76, 60), (46, 204, 113), (52, 152, 219), (241, 196, 15), (155, 89, 182), (26, 188, 156))
RED, GREEN, BLUE, BLACK = (255, 0, 0), (0, 255, 0), (0, 0, 255), (0, 0, 0)
NEEDS_FFMPEG = unittest.skipUnless(FFMPEG, '需要 imageio-ffmpeg 或本机 FFmpeg')
# 硬件片段起不来时的替身：像驱动报错一样写一行 stderr 后立即退出。
HARDWARE_FAILURE = [sys.executable, '-c',
                    'import sys;sys.stderr.write("OpenEncodeSessionEx failed: unsupported device (2)");sys.exit(7)']
# 包装真实编码器：编码器退出后再等 1 秒才退出，模拟写文件尾较慢的情况。
SLOW_EXIT = ('import subprocess,sys,time;'
             'code=subprocess.call(sys.argv[1:],stdin=sys.stdin,'
             'creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0));'
             'time.sleep(1);sys.exit(code)')
# 硬件编码器显存不足的替身：收下一帧（预热帧）后报错退出，或读完全部输入、收尾时才报错退出。
OUT_OF_MEMORY = 'OpenEncodeSessionEx failed: out of memory (10)'
NVENC_PREFIX = '[h264_nvenc @ 000001d2c3e4f5a0]'
DRIVER_TOO_OLD = (
    f'{NVENC_PREFIX} Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0\n'
    f'{NVENC_PREFIX} The minimum required Nvidia driver for nvenc is 610.00 or newer\n'
    '[vost#0:0/h264_nvenc @ 000001d2c3e4d080] [enc:h264_nvenc @ 000001d2c3e4ad80] Error while opening encoder '
    '- maybe incorrect parameters such as bit_rate, rate, width or height.\n'
    '[vf#0:0 @ 000001d2c56abc0] Error sending frames to consumers: Function not implemented')
OOM_AFTER_FRAME = ('import sys;w,h=map(int,sys.argv[sys.argv.index("-video_size")+1].split("x"));'
                   'sys.stdin.buffer.read(w*h*3);'
                   f'sys.stderr.write("{OUT_OF_MEMORY}");sys.exit(1)')
OOM_AT_EXIT = f'import sys;sys.stdin.buffer.read();sys.stderr.write("{OUT_OF_MEMORY}");sys.exit(1)'


def noise_frame(index, size=(65, 37)):
    """上半部分随机像素检验逐字节无损，下半部分纯色便于检验 GIF 等有损导出。"""
    width, height = size
    pixels = np.empty((height, width, 3), dtype=np.uint8)
    pixels[:height//2] = np.random.default_rng(index).integers(0, 256, (height//2, width, 3), dtype=np.uint8)
    pixels[height//2:] = PALETTE[index % len(PALETTE)]
    return Image.fromarray(pixels)


def ffv1_stand_in(command):
    """把硬件片段命令换成 FFV1：同样按 G/B/R 平面读取输入，输出无损，不需要显卡。"""
    size = command[command.index('-video_size') + 1]
    rate = command[command.index('-framerate') + 1]
    return [command[0], '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gbrp', '-video_size', size,
            '-framerate', rate, '-i', 'pipe:0', '-an', '-c:v', 'ffv1', '-level', '3', '-g', '1',
            '-pix_fmt', 'gbrp', '-flush_packets', '1', command[-1]]


class FakeHardware:
    """替换录屏编码子进程：前 ok 个硬件片段正常，之后的硬件片段立即失败；软件片段原样启动。"""
    def __init__(self, ok=None, real=False):
        self.ok, self.real = ok, real
        self.hardware = self.software = 0
        self._lock = threading.Lock()

    def __call__(self, command, **kwargs):
        command = list(command)
        hardware = 'h264_nvenc' in command
        with self._lock:
            if hardware:
                self.hardware += 1
                failed = self.ok is not None and self.hardware > self.ok
            else:
                self.software += 1
                failed = False
        if failed:
            command = HARDWARE_FAILURE
        elif hardware and not self.real:
            command = ffv1_stand_in(command)
        return REAL_POPEN(command, **kwargs)


def record_mixed(folder, frames, segment_frames=4):
    """首个硬件片段正常、之后的硬件片段起不来，录完全部帧后返回 (缓存, 替身, 回退通知)。"""
    store = EncodedFrameStore(folder, reserve_bytes=0, segment_frames=segment_frames, ffmpeg=FFMPEG, codec='nvenc')
    reasons = []
    store.on_hardware_failure = reasons.append
    fake = FakeHardware(ok=1)
    try:
        with patch('recording_encoded.subprocess.Popen', side_effect=fake):
            for frame in frames:
                store.append(frame)
            store.finish()
    except BaseException:
        store.close()
        raise
    return store, fake, reasons


class CacheIsolation:
    def isolate_cache(self):
        """兼容性缓存写到临时文件，不读写正式 userdata；返回缓存路径。"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)/'encoder_cache.json'
        environment = patch.dict(os.environ, {recording_backend.CACHE_ENV: str(path)})
        environment.start()
        self.addCleanup(environment.stop)
        recording_backend._MEMORY.clear()
        self.addCleanup(recording_backend._MEMORY.clear)
        return path


class QueueAndPreviewTests(unittest.TestCase):
    def test_queue_length_follows_memory_budget(self):
        cases = {(1920, 1080): 8, (2560, 1440): 4, (3840, 2160): 4, (5120, 2880): 3,
                 (7680, 4320): 1, (160, 90): 8, (10000, 8000): 1}
        for (width, height), frames in cases.items():
            with self.subTest(size=(width, height)):
                self.assertEqual(queue_frames_for(width, height), frames)
                if frames > 1:
                    self.assertLessEqual(frames*width*height*4, QUEUE_HARD_BYTES)

    def test_preview_scales_down_without_copying_small_frames(self):
        small = Image.new('RGB', (640, 360), 'red')
        self.assertIs(_preview_image(small), small)
        self.assertEqual(_preview_image(Image.new('RGB', (3840, 2160))).size, (960, 540))
        self.assertEqual(_preview_image(Image.new('RGB', (4000, 1000))).size, (960, 240))


class CountingStore:
    """只记录中断与关闭次数的录制缓存替身。"""
    def __init__(self):
        self.interrupts = self.closes = 0

    def clear(self):
        pass

    def append(self, image):
        pass

    def finish(self):
        pass

    def interrupt(self):
        self.interrupts += 1

    def close(self):
        self.closes += 1

    def __len__(self):
        return 0


class SlowCountingStore(CountingStore):
    """关闭要花一点时间的录制缓存替身，模拟退出时删除临时文件较慢。"""
    def __init__(self, delay):
        super().__init__()
        self.delay = delay

    def close(self):
        time.sleep(self.delay)
        super().close()


class SessionCancelTests(unittest.TestCase):
    def test_cancel_reports_whether_worker_still_owns_store(self):
        store = CountingStore()
        self.assertFalse(RecordingSession(store, lambda: None).cancel())
        self.assertEqual((store.interrupts, store.closes), (0, 0))

        store, entered = CountingStore(), threading.Event()
        def prepare(_store, stop):
            entered.set()
            stop.wait(5)
        session = RecordingSession(store, lambda: None, prepare=prepare)
        session.start()
        self.assertTrue(entered.wait(2))
        self.assertTrue(session.cancel())
        self.assertTrue(session.wait(5))
        self.assertEqual((store.interrupts, store.closes), (1, 1))

        store = CountingStore()
        session = RecordingSession(store, lambda: None)
        session.start()
        session.stop()
        self.assertTrue(session.wait(5))
        self.assertFalse(session.cancel())
        self.assertEqual((store.interrupts, store.closes), (0, 0))


class EncoderUnitTests(unittest.TestCase):
    def test_close_finishes_cleanup_after_wait_timeout_and_job_error(self):
        encoder = recording_encoded._Encoder([sys.executable, '-c', 'import sys;sys.stdin.buffer.read()'], 5)
        process, real_job = encoder.process, encoder.job
        fake_job = Mock()
        fake_job.close.side_effect = OSError('作业句柄已失效')
        encoder.job = fake_job
        try:
            with patch.object(process, 'wait', side_effect=subprocess.TimeoutExpired('ffmpeg', 3)):
                encoder.close()
            self.assertTrue(encoder.stopped.is_set())
            self.assertTrue(process.stdin.closed)
            self.assertTrue(encoder.errors.closed)
            self.assertFalse(encoder.watcher.is_alive())
            encoder.close()
            fake_job.close.assert_called_once_with()
        finally:
            if real_job is not None:
                real_job.close()
            process.kill()
            process.wait(5)

    def test_hardware_payload_is_gbr_planes_in_reused_buffer(self):
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0, ffmpeg=sys.executable, codec='nvenc')
            try:
                store._size = (65, 37)
                segment = recording_encoded._Segment(Path('unused.mkv'), True, store._encode_size(True))
                self.assertEqual(segment.encode_size, (256, 256))
                buffers = []
                for index in range(2):
                    frame = noise_frame(index)
                    red, green, blue = frame.split()
                    planes = []
                    for channel in (green, blue, red):
                        plane = Image.new('L', segment.encode_size)
                        plane.paste(channel, (0, 0))
                        planes.append(plane.tobytes())
                    self.assertEqual(bytes(store._payload(frame, segment)), b''.join(planes))
                    buffers.append(store._planes)
                self.assertIs(buffers[0], buffers[1])
                software = recording_encoded._Segment(Path('unused.mkv'), False, (65, 37))
                self.assertEqual(store._payload(frame, software), frame.tobytes())
            finally:
                store.close()

    def test_write_after_exit_reports_encoder_error_and_exit_code(self):
        script = 'import sys;sys.stderr.write("Driver does not support the required nvenc API version");sys.exit(3)'
        encoder = recording_encoded._Encoder([sys.executable, '-c', script], 5)
        try:
            # 远大于管道缓冲的一帧：编码器不读输入就退出时，写入一定失败。
            with self.assertRaises(EncoderProcessError) as caught:
                encoder.write(bytes(1024*1024))
            error = caught.exception
            self.assertIn('录屏编码器已退出', str(error))
            self.assertIn('Driver does not support', str(error))
            self.assertIn('nvenc API version', error.stderr)
            self.assertEqual((error.returncode, error.timed_out), (3, False))
        finally:
            encoder.close()

    def test_spare_waits_for_sealing_segments_until_late(self):
        store = EncodedFrameStore(segment_frames=20, ffmpeg=sys.executable)
        sealing = SimpleNamespace(done=threading.Event())
        try:
            # 写到一半（10 帧）且旧片段都已收尾才预启动；旧片段迟迟不收尾时，到约 85%（17 帧）也照常启动。
            store._sealing.append(sealing)
            self.assertEqual([store._spare_due(n) for n in (9, 10, 16, 17)], [False, False, False, True])
            sealing.done.set()
            self.assertEqual([store._spare_due(n) for n in (9, 10)], [False, True])
            store._sealing.clear()
            self.assertTrue(store._spare_due(10))
            store.segment_frames = 1
            self.assertTrue(store._spare_due(1))
        finally:
            store._sealing.clear()
            store.close()


class EncoderCacheTests(CacheIsolation, unittest.TestCase):
    def test_key_tracks_program_file_and_codec(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder)/'ffmpeg.exe'
            program.write_bytes(b'0123456789')
            key = recording_backend._program_key(program, 'nvenc')
            self.assertTrue(key.endswith('|nvenc'))
            self.assertEqual(key.split('|')[0], os.path.normcase(str(program.resolve())))
            self.assertNotEqual(recording_backend._program_key(program, 'ffv1'), key)
            program.write_bytes(b'0123456789A')
            replaced = recording_backend._program_key(program, 'nvenc')
            self.assertNotEqual(replaced, key)
            stat = program.stat()
            os.utime(program, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))
            self.assertNotEqual(recording_backend._program_key(program, 'nvenc'), replaced)

    def test_ttl_depends_on_failure_kind_and_expired_entries_are_ignored(self):
        self.isolate_cache()
        cases = {'ok': ('', None, recording_backend.SUCCESS_TTL),
                 'unsupported': ('Invalid argument', None, recording_backend.FAILURE_TTL),
                 'memory': ('CUDA out of memory', None, recording_backend.MEMORY_TTL),
                 'session_memory': (OUT_OF_MEMORY, True, recording_backend.MEMORY_TTL),
                 'recording': ('Invalid argument', True, recording_backend.TRANSIENT_TTL)}
        for key, (error, transient, ttl) in cases.items():
            entry = recording_backend._remember(key, error, transient=transient)
            self.assertEqual(entry['ok'], not error)
            self.assertAlmostEqual(entry['expires'] - entry['checked'], ttl, delta=1)
        transient_expired = time.time() + recording_backend.TRANSIENT_TTL + 60
        with patch.object(recording_backend, 'time', SimpleNamespace(time=lambda: transient_expired)):
            self.assertIsNone(recording_backend._lookup('recording'))
            self.assertFalse(recording_backend._lookup('memory')['ok'])  # 显存不足保留一小时
            self.assertFalse(recording_backend._lookup('unsupported')['ok'])
        memory_expired = time.time() + recording_backend.MEMORY_TTL + 60
        with patch.object(recording_backend, 'time', SimpleNamespace(time=lambda: memory_expired)):
            self.assertIsNone(recording_backend._lookup('memory'))
            self.assertIsNone(recording_backend._lookup('session_memory'))
            self.assertFalse(recording_backend._lookup('unsupported')['ok'])
            self.assertTrue(recording_backend._lookup('ok')['ok'])

    def test_corrupt_cache_file_is_ignored_and_rewritten(self):
        path = self.isolate_cache()
        path.write_text('{broken', encoding='utf-8')
        self.assertIsNone(recording_backend._lookup('missing'))
        recording_backend._remember('fresh', '')
        data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['version'], recording_backend.CACHE_VERSION)
        self.assertTrue(data['entries']['fresh']['ok'])

    def test_cancelled_probe_is_not_cached(self):
        path = self.isolate_cache()
        with patch('recording_backend._probe', side_effect=TaskCancelled()):
            with self.assertRaises(TaskCancelled):
                recording_backend.choose_encoder((64, 48), candidates=[sys.executable])
        self.assertFalse(path.exists())
        self.assertEqual(recording_backend._MEMORY.get(str(path), {}), {})

    def test_failed_prestart_forgets_cached_software_result(self):
        self.isolate_cache()
        key = recording_backend._program_key(sys.executable, 'ffv1')
        recording_backend._remember(key, '')
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0)
            try:
                with patch.dict(os.environ, {'LUMIPIN_SOFTWARE_RECORDING': '1'}), \
                        patch('recording_backend.encoder_candidates', return_value=[sys.executable]), \
                        patch('recording_encoded.subprocess.Popen', side_effect=OSError('无法启动编码器')):
                    with self.assertRaises(OSError):
                        recording_backend.prepare_recording_store(store, (64, 48))
                self.assertIsNone(recording_backend._lookup(key))
            finally:
                store.close()

    def test_runtime_error_before_encoder_runs_is_not_cached(self):
        path = self.isolate_cache()
        with patch('recording_encoded.subprocess.Popen', side_effect=PermissionError(13, '拒绝访问')), \
                self.assertLogs('recording_backend', 'INFO') as logs:
            with self.assertRaises(OSError) as caught:
                recording_backend.choose_encoder((64, 48), candidates=[sys.executable])
        self.assertIn('拒绝访问', str(caught.exception))
        for codec in ('nvenc', 'ffv1'):
            self.assertIsNone(recording_backend._lookup(recording_backend._program_key(sys.executable, codec)))
        self.assertFalse(path.exists())
        self.assertEqual(sum('不写缓存' in record.getMessage() for record in logs.records), 2)

    def test_probe_failure_kind_decides_cache_lifetime(self):
        backend = recording_backend
        def exited(stderr, returncode=1):
            return EncoderProcessError('录屏编码器已退出：' + stderr, stderr, returncode)
        cases = [
            (backend.ProbeMismatch('试编码后像素不一致'), 'nvenc', backend.FAILURE_TTL),
            (exited('Driver does not support the required nvenc API version'), 'nvenc', backend.FAILURE_TTL),
            (exited('Cannot load nvcuda.dll'), 'nvenc', backend.FAILURE_TTL),
            (exited("Unknown encoder 'ffv1'"), 'ffv1', backend.FAILURE_TTL),
            (exited(OUT_OF_MEMORY), 'nvenc', backend.MEMORY_TTL),
            (EncoderProcessError('硬件编码器启动超时', timed_out=True), 'nvenc', backend.TRANSIENT_TTL),
            # 软件编码的报错里出现硬件特征、或看不出原因的退出，都只按暂时失败记录。
            (exited('OpenEncodeSessionEx failed: unsupported device (2)'), 'ffv1', backend.TRANSIENT_TTL),
            (exited('Permission denied'), 'nvenc', backend.TRANSIENT_TTL),
            # FFmpeg 每行报错都带“[h264_nvenc @ …]”前缀，不能据此认定编码器不支持。
            (exited(f'{NVENC_PREFIX} EncodePicture failed!: generic error (20)'), 'nvenc', backend.TRANSIENT_TTL),
            (exited(f'{NVENC_PREFIX} OpenEncodeSessionEx failed: generic error (20): (no details)\n'
                    f'{NVENC_PREFIX} No capable devices found'), 'nvenc', backend.TRANSIENT_TTL),
            (exited(f'{NVENC_PREFIX} cuCtxCreate(&ctx->cu_context_internal, 0, cu_device) failed -> '
                    f'CUDA_ERROR_UNKNOWN: unknown error\n{NVENC_PREFIX} No capable devices found'),
             'nvenc', backend.TRANSIENT_TTL),
            (exited(f'{NVENC_PREFIX} OpenEncodeSessionEx failed: incompatible client key (21): (no details)\n'
                    f'{NVENC_PREFIX} No capable devices found'), 'nvenc', backend.TRANSIENT_TTL),
            (exited(f'{NVENC_PREFIX} OpenEncodeSessionEx failed: unsupported device (2): (no details)\n'
                    f'{NVENC_PREFIX} No capable devices found'), 'nvenc', backend.FAILURE_TTL),
            # 显卡不具备无损/4:4:4 编码能力时，-v error 下只剩这一行。
            (exited(f'{NVENC_PREFIX} No capable devices found'), 'nvenc', backend.FAILURE_TTL),
            # 本机 PATH 中 FFmpeg 9.0.1 的真实报错：要求的驱动版本高于已安装驱动。
            (exited(DRIVER_TOO_OLD, 4294967256), 'nvenc', backend.FAILURE_TTL),
            # 进程没有以非零退出码结束时，不能确定是编码器不支持。
            (exited('Cannot load nvcuda.dll', None), 'nvenc', backend.TRANSIENT_TTL),
            (exited('Cannot load nvcuda.dll', 0), 'nvenc', backend.TRANSIENT_TTL),
            # 编码器进程以外的异常来自运行环境，不写缓存。
            (PermissionError(13, '拒绝访问'), 'nvenc', None),
            (OSError('无法读取录制视频片段'), 'ffv1', None),
            (ImportError('No module named cv2'), 'ffv1', None),
        ]
        for error, codec, ttl in cases:
            with self.subTest(error=str(error), codec=codec):
                self.assertEqual(backend._probe_failure_ttl(error, codec), ttl)

    def test_prestart_failure_after_hardware_fallback_forgets_both_and_explains(self):
        self.isolate_cache()
        keys = [recording_backend._program_key(sys.executable, codec) for codec in ('nvenc', 'ffv1')]
        for key in keys:
            recording_backend._remember(key, '')
        detail = 'OpenEncodeSessionEx failed: unsupported device (2)'
        launch_errors = [EncoderProcessError('硬件编码器启动失败：' + detail, detail, 7), PermissionError(13, '拒绝访问')]
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0)
            try:
                choice = recording_backend.EncoderChoice(sys.executable, 'nvenc')
                with patch('recording_backend.choose_encoder', return_value=choice), \
                        patch.object(store, '_launch', side_effect=launch_errors):
                    with self.assertRaises(PermissionError) as caught:
                        recording_backend.prepare_recording_store(store, (64, 48))
                # 改用 FFV1 后仍起不来：异常里一并说明硬件失败的原因，两条缓存都清掉，下次重新试编码。
                message = str(caught.exception)
                for text in ('拒绝访问', '此前硬件编码启动失败', 'unsupported device'):
                    self.assertIn(text, message)
                for key in keys:
                    self.assertIsNone(recording_backend._lookup(key))
            finally:
                store.close()

    def test_hardware_failure_while_recording_keeps_memory_errors_longer(self):
        self.isolate_cache()
        key = recording_backend._program_key(sys.executable, 'nvenc')
        store = SimpleNamespace(fps=30, on_hardware_failure=None, configure_encoder=lambda executable, codec: None)
        choice = recording_backend.EncoderChoice(sys.executable, 'nvenc')
        with patch('recording_backend.choose_encoder', return_value=choice):
            recording_backend.prepare_recording_store(store, (64, 48))
        for reason, ttl in (('硬件编码器启动失败：' + OUT_OF_MEMORY, recording_backend.MEMORY_TTL),
                            ('硬件编码器启动失败：OpenEncodeSessionEx failed: unsupported device (2)',
                             recording_backend.TRANSIENT_TTL)):
            with self.subTest(reason=reason):
                store.on_hardware_failure(reason)
                entry = recording_backend._lookup(key)
                self.assertFalse(entry['ok'])
                self.assertAlmostEqual(entry['expires'] - entry['checked'], ttl, delta=1)


@NEEDS_FFMPEG
class EncoderChoiceTests(CacheIsolation, unittest.TestCase):
    def test_probe_result_is_shared_across_sizes_and_persisted(self):
        path = self.isolate_cache()
        first = recording_backend.choose_encoder((111, 73), candidates=[FFMPEG], prefer_hardware=False)
        recording_backend._MEMORY.clear()
        with patch('recording_encoded.subprocess.Popen', side_effect=AssertionError('不应重新试编码')) as popen:
            second = recording_backend.choose_encoder((1919, 1077), candidates=[FFMPEG], prefer_hardware=False)
        popen.assert_not_called()
        self.assertEqual(second, first)
        data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['version'], recording_backend.CACHE_VERSION)
        entry = data['entries'][recording_backend._program_key(FFMPEG, 'ffv1')]
        self.assertTrue(entry['ok'])
        self.assertAlmostEqual(entry['expires'] - entry['checked'], recording_backend.SUCCESS_TTL, delta=1)

    def test_oversized_capture_skips_hardware_probe(self):
        self.isolate_cache()
        fake = FakeHardware()
        with patch('recording_encoded.subprocess.Popen', side_effect=fake):
            choice = recording_backend.choose_encoder((4097, 300), candidates=[FFMPEG])
        self.assertEqual((fake.hardware, fake.software), (0, 1))
        self.assertEqual(choice.codec, 'ffv1')
        self.assertIn('尺寸上限', choice.note)

    def test_first_hardware_segment_failure_records_short_lived_failure(self):
        self.isolate_cache()
        fake = FakeHardware(ok=1)
        frames = [noise_frame(index) for index in range(3)]
        hardware_key = recording_backend._program_key(FFMPEG, 'nvenc')
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0, segment_frames=4)
            try:
                with patch.dict(os.environ, {'LUMIPIN_SOFTWARE_RECORDING': '0'}), \
                        patch('recording_backend.encoder_candidates', return_value=[FFMPEG]), \
                        patch('recording_encoded.subprocess.Popen', side_effect=fake):
                    # 试编码时硬件正常，录制首段起不来：直接用同一程序改走 FFV1，不再试编码。
                    with self.assertLogs('recording_encoded', 'WARNING') as logs:
                        choice = recording_backend.prepare_recording_store(store, (65, 37))
                    self.assertEqual(len(logs.records), 1)
                    self.assertEqual(choice.codec, 'nvenc')
                    self.assertEqual(store.codec, CODEC_NAMES['ffv1'])
                    self.assertIn('硬件编码器启动失败', store.hardware_fallback_reason)
                    for frame in frames:
                        store.append(frame)
                    store.finish()
                    self.assertEqual(store.segment_codecs, ['ffv1'])
                    self.assertEqual([store[index].tobytes() for index in range(3)], [f.tobytes() for f in frames])
                    recording_backend._MEMORY.clear()
                    entry = recording_backend._lookup(hardware_key)
                    self.assertFalse(entry['ok'])
                    self.assertAlmostEqual(entry['expires'] - entry['checked'], recording_backend.TRANSIENT_TTL, delta=1)
                    again = recording_backend.choose_encoder((65, 37), candidates=[FFMPEG])
                self.assertEqual(again.codec, 'ffv1')
                self.assertIn('硬件不可用', again.note)
                self.assertEqual(fake.hardware, 2)
            finally:
                store.close()

    def test_out_of_memory_in_hardware_probe_is_cached_as_temporary(self):
        self.isolate_cache()
        hardware_key = recording_backend._program_key(FFMPEG, 'nvenc')
        for name, script in (('首帧后退出', OOM_AFTER_FRAME), ('收尾时退出', OOM_AT_EXIT)):
            with self.subTest(name):
                recording_backend._forget(hardware_key)
                launched = []
                def popen(command, **kwargs):
                    command = list(command)
                    if 'h264_nvenc' in command:
                        launched.append(command)
                        command = [sys.executable, '-c', script, *command]
                    return REAL_POPEN(command, **kwargs)
                with patch('recording_encoded.subprocess.Popen', side_effect=popen):
                    choice = recording_backend.choose_encoder((64, 48), candidates=[FFMPEG])
                self.assertEqual((choice.codec, len(launched)), ('ffv1', 1))
                self.assertIn('硬件不可用', choice.note)
                entry = recording_backend._lookup(hardware_key)
                self.assertFalse(entry['ok'])
                self.assertIn('out of memory', entry['error'])
                self.assertAlmostEqual(entry['expires'] - entry['checked'], recording_backend.MEMORY_TTL, delta=1)
        self.assertLess(recording_backend.MEMORY_TTL, recording_backend.FAILURE_TTL)

    def test_cached_failures_are_retried_when_no_encoder_is_usable(self):
        self.isolate_cache()
        key = recording_backend._program_key(FFMPEG, 'ffv1')
        recording_backend._remember(key, "Unknown encoder 'ffv1'", ttl=recording_backend.FAILURE_TTL)
        with self.assertLogs('recording_backend', 'INFO') as logs:
            choice = recording_backend.choose_encoder((64, 48), candidates=[FFMPEG], prefer_hardware=False)
        self.assertEqual((choice.executable, choice.codec), (str(FFMPEG), 'ffv1'))
        self.assertTrue(recording_backend._lookup(key)['ok'])
        self.assertTrue(any('忽略失败缓存' in record.getMessage() for record in logs.records))


@NEEDS_FFMPEG
class SegmentPipelineTests(unittest.TestCase):
    def test_double_buffer_keeps_segment_switch_off_encode_thread(self):
        frames = [noise_frame(index, (96, 64)) for index in range(9)]
        main_thread = threading.current_thread().name
        for double_buffer in (True, False):
            with self.subTest(double_buffer=double_buffer), tempfile.TemporaryDirectory() as folder:
                launched = []
                def slow_exit(command, **kwargs):
                    launched.append(threading.current_thread().name)
                    return REAL_POPEN([sys.executable, '-c', SLOW_EXIT, *command], **kwargs)
                store = EncodedFrameStore(folder, reserve_bytes=0, segment_frames=4, ffmpeg=FFMPEG,
                                          double_buffer=double_buffer)
                try:
                    seals, takeovers = [], []
                    with patch('recording_encoded.subprocess.Popen', side_effect=slow_exit):
                        store.prestart((96, 64))
                        for index, frame in enumerate(frames):
                            began = time.perf_counter()
                            store.append(frame)
                            spent = time.perf_counter() - began
                            if index in (3, 7):  # 写满一段、封段的那一帧
                                seals.append(spent)
                            elif index in (4, 8):  # 接手预启动片段、写入新段首帧的那一帧
                                takeovers.append(spent)
                        store.finish()
                    if double_buffer:
                        # 旧段收尾和新段启动都不在编码线程等待；上限放宽到 0.8 秒，容忍测试机繁忙时进程启动变慢。
                        self.assertLess(max(seals + takeovers), .8)
                        self.assertEqual(launched, [main_thread] + ['LumiRecordSegmentStart']*2)
                    else:
                        self.assertGreater(min(seals), .9)
                        self.assertEqual(launched, [main_thread]*3)
                    self.assertEqual(store.segment_codecs, ['ffv1']*3)
                    self.assertEqual([store[index].tobytes() for index in range(9)], [f.tobytes() for f in frames])
                finally:
                    store.close()

    def test_slow_hardware_start_is_ready_before_segment_switch(self):
        frames = [noise_frame(index, (96, 64)) for index in range(17)]
        def slow_start(command, **kwargs):
            # 在启动编码器的线程里先等 0.3 秒再启动 FFV1 替身，模拟 NVENC 打开编码会话较慢。
            # 不再套一层 python 进程：测试机繁忙时，多启动一个解释器本身就可能要 1 秒左右，盖过这段延迟。
            time.sleep(.3)
            return REAL_POPEN(ffv1_stand_in(list(command)), **kwargs)
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0, segment_frames=8, ffmpeg=FFMPEG, codec='nvenc',
                                      double_buffer=True)
            ready, switches = [], []
            original = store._next_segment
            def next_segment():
                spare = store._spare
                ready.append(spare is not None and spare.ready.is_set())
                return original()
            try:
                with patch('recording_encoded.subprocess.Popen', side_effect=slow_start):
                    began = time.perf_counter()
                    store.prestart((96, 64))
                    # 首段是同步启动，耗时和预启动差不多，用它来定喂帧间隔：从半段预启动到切段隔 5 帧，
                    # 间隔取启动耗时的一半，留出约 2.5 倍余量。不忙时启动约 0.4 秒，间隔取下限 0.25 秒；
                    # 测试机繁忙、进程启动变慢时自动放慢（上限 1 秒），避免误报。
                    interval = min(1., max(.25, (time.perf_counter() - began)/2))
                    store._next_segment = next_segment
                    for index, frame in enumerate(frames):
                        began = time.perf_counter()
                        store.append(frame)
                        if index in (8, 16):  # 接手预启动片段的那一帧
                            switches.append(time.perf_counter() - began)
                        time.sleep(interval)
                    store.finish()
                # 硬件片段要写完预热帧、等到输出确认才算启动；半段时预启动，切段时应已就绪，不用临时等待。
                # 若预启动拖到最后一帧，窗口只有一个间隔，比启动耗时短，仍会失败；同步启动至少要 0.3 秒。
                self.assertEqual(ready, [True, True], f'喂帧间隔 {interval:.2f} 秒')
                self.assertLess(max(switches), .25, f'喂帧间隔 {interval:.2f} 秒')
                self.assertEqual(store.segment_codecs, ['nvenc']*3)
                self.assertEqual(store.codec, CODEC_NAMES['nvenc'])
                self.assertEqual([store[index].tobytes() for index in range(17)], [f.tobytes() for f in frames])
            finally:
                store.close()

    def test_hardware_failure_mid_recording_continues_with_ffv1(self):
        sizes = {2: (80, 37), 6: (50, 37)}
        frames = [noise_frame(index, sizes.get(index, (65, 37))) for index in range(10)]
        expected = [f if f.size == (65, 37) else recording_encoded._fit_frame(f, (65, 37)) for f in frames]
        with tempfile.TemporaryDirectory() as folder:
            with self.assertLogs('recording_encoded', 'WARNING') as logs:
                store, fake, reasons = record_mixed(folder, frames)
            try:
                self.assertEqual(len(logs.records), 1)
                self.assertEqual(fake.hardware, 2)
                self.assertEqual(store.segment_codecs, ['nvenc', 'ffv1', 'ffv1'])
                self.assertEqual(store.codec, MIXED)
                self.assertEqual(reasons, [store.hardware_fallback_reason])
                self.assertIn('硬件编码器启动失败', reasons[0])
                self.assertIn('unsupported device', reasons[0])
                self.assertEqual(store.resized_frames, 2)
                self.assertEqual(len(store), 10)
                for index in (9, 0, 4, 3, 8, 1, 2, 5, 6, 7):
                    self.assertEqual(store[index].tobytes(), expected[index].tobytes(), index)
                path = Path(folder)/'mixed.gif'
                export_gif_stream(store[:], path, 40)
                box = (0, 26, 65, 37)
                with Image.open(path) as gif:
                    self.assertEqual(gif.n_frames, 10)
                    for index, frame in enumerate(expected):
                        gif.seek(index)
                        actual = ImageStat.Stat(gif.convert('RGB').crop(box)).mean
                        wanted = ImageStat.Stat(frame.crop(box)).mean
                        self.assertLessEqual(max(abs(a - b) for a, b in zip(actual, wanted)), 12, index)
                store.clear()
                self.assertEqual((store.codec, store.hardware_fallback_reason, store.resized_frames,
                                  store.segment_codecs), (CODEC_NAMES['nvenc'], '', 0, []))
            finally:
                store.close()

    def test_mixed_segments_export_to_mp4_in_order(self):
        import cv2
        frames = [noise_frame(index) for index in range(10)]
        with tempfile.TemporaryDirectory() as folder:
            with self.assertLogs('recording_encoded', 'WARNING'):
                store, _fake, _reasons = record_mixed(folder, frames)
            try:
                self.assertEqual(store.segment_codecs, ['nvenc', 'ffv1', 'ffv1'])
                path = str(Path(folder)/'mixed.mp4')
                codec = pro_features.export_frames_to_video(store[:], path, 30)
                capture = cv2.VideoCapture(path)
                sizes, colors = [], []
                try:
                    while True:
                        ok, frame = capture.read()
                        if not ok:
                            break
                        sizes.append((frame.shape[1], frame.shape[0]))
                        colors.append(frame[26:36, :64].reshape(-1, 3).mean(axis=0)[::-1])
                finally:
                    capture.release()
                self.assertEqual(len(sizes), 10)
                self.assertEqual(set(sizes), {(66, 38) if codec == 'H.264' else (65, 37)})
                for index, color in enumerate(colors):
                    self.assertLessEqual(np.abs(color - PALETTE[index % len(PALETTE)]).max(), 24, index)
            finally:
                store.close()

    def test_frame_size_change_is_padded_instead_of_failing(self):
        frames = [Image.new('RGB', (64, 48), 'red'), Image.new('RGB', (32, 48), 'blue'),
                  Image.new('RGB', (128, 48), 'green')]
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0, ffmpeg=FFMPEG)
            try:
                for frame in frames:
                    store.append(frame)
                store.finish()
                self.assertEqual(store.resized_frames, 2)
                narrow, wide = store[1], store[2]
                self.assertEqual((narrow.getpixel((2, 24)), narrow.getpixel((32, 24))), (BLACK, BLUE))
                self.assertEqual((wide.getpixel((32, 2)), wide.getpixel((32, 24))), (BLACK, (0, 128, 0)))
                for index in (1, 2):
                    fitted = recording_encoded._fit_frame(frames[index], (64, 48))
                    self.assertEqual(store[index].tobytes(), fitted.tobytes())
            finally:
                store.close()


def locked_record_folder(root):
    """建好录制缓存的临时目录，并在里面打开一个文件不放，模拟编码器刚退出时文件还在被扫描、删不掉。"""
    store = EncodedFrameStore(root, reserve_bytes=0, ffmpeg=sys.executable)
    store._ensure_directory()
    folder = Path(store._temporary.name)
    return store, folder, open(folder/'000001.mkv', 'wb')


@unittest.skipUnless(os.name == 'nt', '依赖 Windows：目录内有打开的文件时目录不能改名')
class TempCleanupTests(unittest.TestCase):
    def test_only_old_unused_record_directories_are_removed(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            stamp = time.time() - 7200
            def make(name):
                folder = root/name
                folder.mkdir()
                (folder/'000001.mkv').write_bytes(b'x')
                return folder
            def age(folder):
                for child in folder.iterdir():
                    os.utime(child, (stamp, stamp))
                os.utime(folder, (stamp, stamp))
            old = make(TEMP_PREFIX + 'old')
            (old/'nested').mkdir()
            age(old)
            fresh = make(TEMP_PREFIX + 'fresh')
            busy = make(TEMP_PREFIX + 'busy')
            owner = open(busy/'.owner', 'ab')  # 模拟仍在录制的进程
            try:
                age(busy)
                other = make('other-dir')
                age(other)
                self.assertEqual(cleanup_stale_temp_dirs(3600, root), 1)
                self.assertEqual(sorted(p.name for p in root.iterdir()), sorted([fresh.name, busy.name, other.name]))
                stuck = make(TEMP_PREFIX + 'stuck')
                age(stuck)
                with patch('recording_encoded.shutil.rmtree', side_effect=OSError('文件被占用')):
                    self.assertEqual(cleanup_stale_temp_dirs(3600, root), 0)
                self.assertEqual(len(list(root.glob(TEMP_PREFIX + 'stuck.stale-*'))), 1)
                # 上次改名后没删掉的目录下次直接删除；正在使用的目录始终保留。
                self.assertEqual(cleanup_stale_temp_dirs(0, root), 2)
                self.assertEqual(sorted(p.name for p in root.iterdir()), sorted([busy.name, other.name]))
            finally:
                owner.close()

    @NEEDS_FFMPEG
    def test_directory_of_active_store_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0, ffmpeg=FFMPEG)
            active = None
            try:
                store.append(Image.new('RGB', (64, 48), 'red'))
                active = Path(store._temporary.name)
                self.assertEqual(cleanup_stale_temp_dirs(0, folder), 0)
                self.assertTrue((active/'.owner').is_file())
                store.finish()
                self.assertEqual(store[0].getpixel((5, 5)), RED)
            finally:
                store.close()
            self.assertIsNotNone(active)
            # 编码器刚退出时文件可能还在被安全软件扫描，目录会稍后在后台删除。
            self.assertTrue(recording_encoded.wait_for_removals(7))
            self.assertFalse(active.exists())

    def test_locked_directory_is_removed_in_background_after_close(self):
        with tempfile.TemporaryDirectory() as root:
            store, folder, locked = locked_record_folder(root)
            try:
                began = time.monotonic()
                store.close()
                # close 不等待：文件仍被占用时目录先留着，交给后台重试删除。
                self.assertLess(time.monotonic() - began, 1)
                self.assertTrue(folder.exists())
                self.assertIsNone(store._temporary)
            finally:
                locked.close()
            self.assertTrue(recording_encoded.wait_for_removals(7))
            self.assertFalse(folder.exists())

    def test_directory_still_locked_after_retries_is_left_for_next_start(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(recording_encoded, 'REMOVE_RETRY_DELAYS', (.01, .01)):
            store, folder, locked = locked_record_folder(root)
            with locked, self.assertLogs('recording_encoded', 'INFO') as logs:
                store.close()
                # 重试次数有限，后台线程按时结束，不会一直重试下去。
                self.assertTrue(recording_encoded.wait_for_removals(5))
                self.assertTrue(folder.exists())
            self.assertIn('下次启动时再清理', logs.output[-1])
            # 占用解除后，下次启动时的清理照常删除。
            self.assertEqual(cleanup_stale_temp_dirs(0, root), 1)
            self.assertFalse(folder.exists())


def scripted_streams(*scripts):
    """按脚本出画面的 DDA 替身：颜色=新画面，'stall'=暂时没有新画面（立即返回），
    'idle'=按调用方给的等待时长空等后仍没有新画面，'die'=采集进程退出；每次读取的等待时长记在 waits。"""
    created = []
    pending = [list(script) for script in scripts]

    class Stream:
        def __init__(self, executable, area, fps=30, timeout=3):
            self.executable, self.area = executable, area
            self.steps = pending.pop(0) if pending else []
            self.closed = False
            self.waits = []
            created.append(self)

        def start(self):
            pass

        @property
        def finished(self):
            return self.closed

        def read(self, wait=None):
            if self.closed:
                raise AssertionError('读取了已关闭的 DDA 采集')
            self.waits.append(wait)
            step = self.steps.pop(0) if self.steps else 'stall'
            if step == 'die':
                self.closed = True
                raise OSError('DDA 采集进程已退出')
            if step in ('stall', 'idle'):
                if wait is None:
                    raise TimeoutError('DDA 采集等待画面超时')
                if step == 'idle':
                    time.sleep(wait)
                return None
            return Image.new('RGB', self.area.size, step)

        def close(self):
            self.closed = True

        def wait(self, timeout=None):
            return True

    return Stream, created


class DesktopCaptureRecoveryTests(unittest.TestCase):
    RECTANGLE = (4, 6, 8, 5)

    def make_capture(self, *scripts, outputs=None, ffmpeg='C:/tools/ffmpeg.exe'):
        stream_class, created = scripted_streams(*scripts)
        for patcher in (patch('recording_capture.DdaStream', stream_class),
                        patch.dict(os.environ, {'LUMIPIN_GDI_RECORDING': '0'})):
            patcher.start()
            self.addCleanup(patcher.stop)
        if outputs is None:
            outputs = [DesktopOutput(0, 0, 'main', (0, 0, 100, 100))]
        capture = DesktopCapture(self.RECTANGLE, 30, lambda x, y, w, h: Image.new('RGB', (w, h), BLUE),
                                 outputs=outputs, ffmpeg=ffmpeg)
        capture.RESTART_DELAYS = (0, 0, 0)
        self.addCleanup(capture.close)
        return capture, created

    @staticmethod
    def colors(capture, count):
        return [capture().getpixel((0, 0)) for _ in range(count)]

    def test_interrupted_dda_fills_with_gdi_then_restarts(self):
        capture, created = self.make_capture([RED, 'die'], [GREEN, GREEN])
        self.assertEqual(self.colors(capture, 5), [RED, BLUE, BLUE, GREEN, GREEN])
        self.assertEqual((capture.dda_restarts, capture.gdi_frames, len(created), capture.backend), (1, 2, 2, 'dda'))
        self.assertEqual(created[1].area, created[0].area)

    def test_exhausted_restarts_retry_slowly_then_resume_normal_budget(self):
        capture, created = self.make_capture([RED, 'die'], ['die'], ['die'], ['die'], ['stall', GREEN, 'die'], [GREEN])
        self.assertEqual(self.colors(capture, 8), [RED] + [BLUE]*7)
        self.assertEqual((len(created), capture.dda_restarts, capture.backend), (4, 3, 'gdi'))
        self.assertAlmostEqual(capture._retry_at - time.monotonic(), capture.SLOW_RETRY, delta=1)
        # 低频重试到期前一直用 GDI 补帧，不重建 DDA，也不额外等待。
        began = time.perf_counter()
        self.assertEqual(self.colors(capture, 2), [BLUE]*2)
        self.assertLess(time.perf_counter() - began, .5)
        self.assertEqual(len(created), 4)
        capture._retry_at = time.monotonic()
        self.assertEqual(self.colors(capture, 3), [BLUE, BLUE, GREEN])  # 新进程出画面前照常用 GDI
        self.assertEqual(created[4].waits, [0, 0])
        self.assertEqual((capture.backend, capture.dda_restarts), ('dda', 4))
        # 接回后连续正常满 HEALTHY_RESET 再中断：重建次数重新计算，按正常退避立即重建。
        capture._healthy_since -= capture.HEALTHY_RESET
        self.assertEqual(capture().getpixel((0, 0)), BLUE)
        self.assertLessEqual(capture._retry_at, time.monotonic())
        self.assertEqual(self.colors(capture, 2), [BLUE, GREEN])
        self.assertEqual((len(created), capture.dda_restarts, capture.backend), (6, 5, 'dda'))

    def test_dda_failing_before_first_frame_uses_gdi_without_retry(self):
        capture, created = self.make_capture(['die'])
        self.assertEqual(self.colors(capture, 3), [BLUE]*3)
        self.assertEqual((len(created), capture.gdi_frames, capture.dda_restarts, capture._retry_at), (1, 3, 0, None))

    def test_short_stall_fills_with_gdi_and_long_stall_counts_as_failure(self):
        capture, created = self.make_capture([RED, 'stall', 'stall', GREEN, 'stall'])
        self.assertEqual(self.colors(capture, 4), [RED, BLUE, BLUE, GREEN])
        self.assertEqual(capture.backend, 'dda')
        capture.STALL_AFTER = 0
        self.assertEqual(capture().getpixel((0, 0)), BLUE)
        self.assertEqual(capture.backend, 'gdi')
        self.assertIn('超时', capture.fallback_reason)
        self.assertIsNotNone(capture._retry_at)

    def test_gdi_fill_follows_frame_rate_until_stall_timeout(self):
        capture, created = self.make_capture([RED, 'idle', 'idle', GREEN] + ['idle']*400)
        capture.FILL_AFTER, capture.STALL_AFTER = .2, 1.0
        self.assertEqual(self.colors(capture, 5), [RED, BLUE, BLUE, GREEN, BLUE])
        frame = 1/capture.fps
        waits = created[0].waits
        self.assertEqual(len(waits), 5)
        self.assertIsNone(waits[0])
        # 第一次补帧前等 FILL_AFTER，之后每次只等一帧；有新画面后重新从 FILL_AFTER 开始。
        for actual, expected in zip(waits[1:], (.2, frame, frame, .2)):
            self.assertAlmostEqual(actual, expected, places=6)
        fills = 1
        deadline = time.monotonic() + 5
        while capture.backend == 'dda' and time.monotonic() < deadline:
            self.assertEqual(capture().getpixel((0, 0)), BLUE)
            fills += 1
        self.assertEqual(capture.backend, 'gdi')
        self.assertIn('超时', capture.fallback_reason)
        self.assertGreaterEqual(fills, 10)  # 约 0.8 秒内按帧间隔补帧，而不是每次再等 FILL_AFTER
        self.assertTrue(all(wait <= frame + 1e-6 for wait in waits[5:]))

    def test_restart_budget_resets_after_healthy_period(self):
        capture, created = self.make_capture([RED, 'die'], *([GREEN, 'die'] for _ in range(5)))
        capture.HEALTHY_RESET = 0
        self.colors(capture, 13)
        self.assertEqual((capture.dda_restarts, capture.backend), (4, 'dda'))

    def test_dda_uses_verified_encoder_program(self):
        capture, created = self.make_capture([RED], ffmpeg=lambda: 'C:/verified/ffmpeg.exe')
        self.assertEqual(capture().getpixel((0, 0)), RED)
        self.assertEqual(created[0].executable, 'C:/verified/ffmpeg.exe')

    def test_dda_falls_back_to_first_candidate_without_verified_program(self):
        capture, created = self.make_capture([RED], ffmpeg=lambda: None)
        with patch('recording_encoded.find_ffmpeg', return_value='C:/candidate/ffmpeg.exe'):
            self.assertEqual(capture().getpixel((0, 0)), RED)
        self.assertEqual(created[0].executable, 'C:/candidate/ffmpeg.exe')

    def test_restart_relocates_output_after_display_change(self):
        outputs = [DesktopOutput(0, 0, 'main', (0, 0, 100, 100))]
        capture, created = self.make_capture([RED, 'die'], [GREEN], outputs=outputs)
        self.assertEqual(self.colors(capture, 2), [RED, BLUE])
        outputs.clear()
        self.assertEqual(capture().getpixel((0, 0)), BLUE)
        self.assertIn('显示布局', capture.fallback_reason)
        self.assertEqual(len(created), 1)
        outputs.append(DesktopOutput(1, 2, 'moved', (0, 0, 200, 200)))
        self.assertEqual(capture().getpixel((0, 0)), BLUE)
        self.assertEqual(created[-1].area.output.name, 'moved')
        self.assertEqual(capture().getpixel((0, 0)), GREEN)
        self.assertEqual(capture.dda_restarts, 2)

    def test_dda_stream_wait_returns_none_and_timeout_closes(self):
        area = CaptureArea(DesktopOutput(0, 0, 'main', (0, 0, 100, 100)), (0, 0), (2, 1))
        stream = DdaStream('ffmpeg.exe', area, timeout=.05)
        stream._thread = object()  # 不启动采集进程，只验证读取等待语义
        self.assertIsNone(stream.read(wait=0))
        self.assertFalse(stream._closed.is_set())
        with stream._condition:
            stream._latest = bytearray(b'\x01\x02\x03\x00\x04\x05\x06\x00')
            stream._version += 1
        self.assertEqual(stream.read(wait=0).tobytes(), bytes((3, 2, 1, 6, 5, 4)))
        with self.assertRaises(TimeoutError):
            stream.read()
        self.assertTrue(stream._closed.is_set())

    @unittest.skipUnless(os.name == 'nt', '仅 Windows 有 DXGI 与线程 DPI 感知')
    def test_desktop_outputs_rejects_thread_without_per_monitor_dpi(self):
        import ctypes
        results = {}
        def run(context, name):
            setter = ctypes.WinDLL('user32').SetThreadDpiAwarenessContext
            setter.argtypes, setter.restype = [ctypes.c_void_p], ctypes.c_void_p
            previous = setter(ctypes.c_void_p(context))
            try:
                results[name] = recording_capture.desktop_outputs()
            except Exception as exc:
                results[name] = exc
            finally:
                if previous:
                    setter(ctypes.c_void_p(previous))
        for context, name in ((-1, 'unaware'), (-4, 'per_monitor')):
            thread = threading.Thread(target=run, args=(context, name))
            thread.start()
            thread.join(10)
        self.assertIsInstance(results['unaware'], OSError)
        self.assertIn('DPI', str(results['unaware']))
        aware = results['per_monitor']
        if isinstance(aware, Exception):
            self.assertNotIn('DPI', str(aware))  # 无显卡的环境可能枚举失败，但不应是 DPI 防护
        else:
            self.assertIsInstance(aware, list)

    @unittest.skipUnless(os.name == 'nt', '仅 Windows 有线程 DPI 感知接口')
    def test_desktop_outputs_falls_back_to_per_monitor_v1_context(self):
        import ctypes
        def enumerate_with(results):
            calls = []
            def set_context(context):
                value = getattr(context, 'value', context) or 0
                value = value - (1 << 64) if value >= 1 << 63 else value
                calls.append(value)
                return results.get(value, 0x1234)
            user32 = SimpleNamespace(SetThreadDpiAwarenessContext=set_context,
                                     GetAwarenessFromDpiAwarenessContext=lambda context: 2)
            dxgi = SimpleNamespace(CreateDXGIFactory1=lambda *args: -1)  # 通过 DPI 检查后立即以 DXGI 失败结束
            fake = SimpleNamespace(**{name: getattr(ctypes, name) for name in dir(ctypes) if not name.startswith('__')})
            fake.WinDLL = lambda name, **kwargs: {'user32': user32, 'dxgi': dxgi}[name]
            with patch.object(recording_capture, 'ctypes', fake), self.assertRaises(OSError) as caught:
                recording_capture.desktop_outputs()
            return calls, str(caught.exception)
        # Windows 10 1607 没有 V2（-4）时改用 V1（-3），结束时恢复原来的上下文。
        calls, error = enumerate_with({-4: None})
        self.assertEqual(calls, [-4, -3, 0x1234])
        self.assertIn('DXGI', error)
        calls, error = enumerate_with({})
        self.assertEqual(calls, [-4, 0x1234])
        self.assertIn('DXGI', error)
        calls, error = enumerate_with({-4: None, -3: None})
        self.assertEqual(calls, [-4, -3])
        self.assertIn('按显示器', error)


class RecorderDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def make_dialog(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        dialog = pro_features.ScreenRecorderDialog(QRect(0, 0, 160, 90))
        store = dialog.recorded_frames
        store.directory, store.reserve_bytes = folder.name, 0
        if FFMPEG:
            store.configure_encoder(FFMPEG, 'ffv1')
        return dialog

    @NEEDS_FFMPEG
    def test_finished_recording_reports_dropped_frames_and_capture_stats(self):
        dialog = self.make_dialog()
        try:
            store = dialog.recorded_frames
            for color in ('red', 'green', 'blue'):
                store.append(Image.new('RGB', (160, 90), color))
            store.finish()
            dialog._record_source = SimpleNamespace(backend='dda', dda_restarts=1, gdi_frames=5,
                                                    fallback_reason='DDA 采集进程已退出')
            session = SimpleNamespace(done=True, frame_times=[0.0, .03, .06], started_at=0.0, error='',
                                      dropped=2, queue_frames=8, max_queued=8)
            dialog._record_session = session
            dialog._record_finished(session)
            self.assertEqual(dialog.clip_info_lbl.text(), '编码繁忙时跳过了 2 帧（约 40.0%） · 已保留 3 帧')
            tooltip = dialog.clip_info_lbl.toolTip()
            for text in ('待编码队列：上限 8 帧', 'DDA 重建 1 次', 'GDI 采集 5 帧',
                         '采集回退原因：DDA 采集进程已退出', '录制编码：FFV1'):
                self.assertIn(text, tooltip)
            quiet = SimpleNamespace(**{**vars(session), 'dropped': 0})
            dialog._record_session = quiet
            dialog._record_finished(quiet)
            self.assertEqual(dialog.clip_info_lbl.text(), '录制后剪辑与预览')
            # 出错时只显示错误本身，跳过的帧数留在悬停说明的队列统计里。
            failed = SimpleNamespace(**{**vars(session), 'error': '编码器出错'})
            dialog._record_session = failed
            dialog._record_finished(failed)
            self.assertEqual(dialog.clip_info_lbl.text(), '编码器出错 · 已保留 3 帧')
            self.assertIn('跳过 2 帧', dialog.clip_info_lbl.toolTip())
            # 准备编码器时就已结束，屏幕采集还没有开始。
            dialog._record_source = SimpleNamespace(backend='pending', dda_restarts=0, gdi_frames=0,
                                                    fallback_reason='')
            dialog._record_finished(failed)
            tooltip = dialog.clip_info_lbl.toolTip()
            self.assertIn('屏幕采集：未开始采集', tooltip)
            self.assertNotIn('最终为', tooltip)
        finally:
            dialog.done(0)
            dialog._preview_decoder.wait(5)

    @NEEDS_FFMPEG
    def test_close_releases_store_unless_session_still_owns_it(self):
        for owns in (False, True):
            with self.subTest(session_owns_store=owns):
                dialog = self.make_dialog()
                store = dialog.recorded_frames
                try:
                    store.append(Image.new('RGB', (160, 90), 'red'))
                    store.finish()
                    # 会话恰好在关闭窗口时收尾：cancel() 返回 False，窗口必须自己释放缓存。
                    session = Mock(done=False)
                    session.cancel.return_value = owns
                    dialog._record_session = session
                    dialog.done(0)
                    self.assertTrue(dialog._preview_decoder.wait(5))
                    session.cancel.assert_called_once_with()
                    self.assertEqual(store.closed, not owns)
                    if owns:
                        self.assertGreater(store.disk_bytes, 0)
                    else:
                        self.assertEqual(store.disk_bytes, 0)
                finally:
                    store.close()
                    dialog._preview_decoder.wait(5)

    def test_capture_source_uses_encoder_program_chosen_for_recording(self):
        dialog = self.make_dialog()
        try:
            dialog.recorded_frames.configure_encoder('C:/verified/ffmpeg.exe', 'ffv1')
            _capture, close_capture = dialog._record_capture_source()
            source = dialog._record_source
            self.assertIsInstance(source, DesktopCapture)
            self.assertEqual(source._resolve_executable(), 'C:/verified/ffmpeg.exe')
            close_capture()
        finally:
            dialog.done(0)
            dialog._preview_decoder.wait(5)

    def test_preview_decoder_thread_does_not_block_exit(self):
        decoder = RecordingDecoder()
        entered, gate = threading.Event(), threading.Event()
        def work(cancel):
            entered.set()
            gate.wait(5)
        try:
            decoder.request('frame', 0, work)
            self.assertTrue(entered.wait(2))
            self.assertTrue(decoder._state.thread.daemon)
        finally:
            gate.set()
            decoder.close()
            self.assertTrue(decoder.wait(5))


class ShutdownWaitTests(unittest.TestCase):
    """程序退出时等待录屏后台线程：空闲时立即返回，慢收尾等到结束，卡住时按总时限放弃。"""
    def setUp(self):
        # 换成空的登记表，不受其他用例遗留的解码器、会话和后台删除影响。
        for module, name in ((recording_preview, '_STATES'), (recording_session, '_LIVE_SESSIONS')):
            patcher = patch.object(module, name, weakref.WeakSet())
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(recording_encoded, '_REMOVALS', set())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_idle_decoders_return_immediately(self):
        decoders = [RecordingDecoder() for _ in range(2)]
        began = time.monotonic()
        self.assertTrue(recording_preview.wait_for_shutdown())
        self.assertLess(time.monotonic() - began, .2)
        self.assertTrue(all(decoder._state.closed for decoder in decoders))

    def test_waits_for_retired_store_and_cancelled_session(self):
        decoder = RecordingDecoder()
        retired, store, entered = SlowCountingStore(.2), SlowCountingStore(.5), threading.Event()
        def prepare(_store, stop):
            entered.set()
            stop.wait(5)
        session = RecordingSession(store, lambda: None, prepare=prepare)
        session.start()
        self.assertTrue(entered.wait(2))
        decoder.retire(retired)
        began = time.monotonic()
        self.assertTrue(recording_preview.wait_for_shutdown())
        self.assertLess(time.monotonic() - began, 2)
        # 解码器排队的旧缓存释放照常完成；进行中的录制按取消处理，由录制线程关闭缓存。
        self.assertEqual(retired.closes, 1)
        self.assertTrue(session.done)
        self.assertEqual((store.interrupts, store.closes), (1, 1))

    def test_stuck_worker_gives_up_after_total_timeout(self):
        decoder = RecordingDecoder()
        entered, gate = threading.Event(), threading.Event()
        class StuckStore:
            def close(self):
                entered.set()
                gate.wait(5)
        try:
            decoder.retire(StuckStore())
            self.assertTrue(entered.wait(2))
            began = time.monotonic()
            self.assertFalse(recording_preview.wait_for_shutdown(.3))
            self.assertLess(time.monotonic() - began, 1)
        finally:
            gate.set()
            self.assertTrue(decoder.wait(5))

    def test_quit_signal_is_connected_once(self):
        class FakeApp:
            def __init__(self):
                self.aboutToQuit = SimpleNamespace(connect=Mock())
        app = FakeApp()
        with patch.object(recording_preview, 'QCoreApplication', SimpleNamespace(instance=lambda: app)), \
                patch.object(recording_preview, '_hooked_app', None):
            decoders = [RecordingDecoder() for _ in range(2)]
            app.aboutToQuit.connect.assert_called_once_with(recording_preview._wait_on_quit)
        self.assertEqual(len(recording_preview._STATES), 2)
        for decoder in decoders:
            decoder.close()

    def test_quit_handler_logs_when_workers_do_not_finish(self):
        with patch.object(recording_preview, 'wait_for_shutdown', return_value=False), \
                self.assertLogs('recording_preview', 'WARNING'):
            recording_preview._wait_on_quit()

    @unittest.skipUnless(os.name == 'nt', '依赖 Windows：打开着的文件不能删除')
    def test_waits_for_background_removal_of_locked_directory(self):
        with tempfile.TemporaryDirectory() as root:
            store, folder, locked = locked_record_folder(root)
            release = threading.Timer(.2, locked.close)
            try:
                store.close()
                self.assertTrue(folder.exists())
                release.start()
                began = time.monotonic()
                self.assertTrue(recording_preview.wait_for_shutdown(3))
                self.assertLess(time.monotonic() - began, 2)
                self.assertFalse(folder.exists())
            finally:
                release.cancel()
                locked.close()

    @unittest.skipUnless(os.name == 'nt', '依赖 Windows：打开着的文件不能删除')
    def test_locked_directory_gives_up_after_total_timeout(self):
        with tempfile.TemporaryDirectory() as root:
            store, folder, locked = locked_record_folder(root)
            try:
                store.close()
                began = time.monotonic()
                self.assertFalse(recording_preview.wait_for_shutdown(.3))
                self.assertLess(time.monotonic() - began, 1)
                self.assertTrue(folder.exists())
            finally:
                locked.close()
            self.assertTrue(recording_encoded.wait_for_removals(7))
            self.assertFalse(folder.exists())


@unittest.skipUnless(NVENC_FFMPEG, '需明确指定兼容驱动的 FFmpeg（LUMIPIN_TEST_NVENC_FFMPEG）')
class RealHardwareFallbackTests(unittest.TestCase):
    def test_real_nvenc_segment_then_ffv1_segments_read_back_exactly(self):
        frames = [noise_frame(index, (640, 360)) for index in range(14)]
        with tempfile.TemporaryDirectory() as folder:
            store = EncodedFrameStore(folder, reserve_bytes=0, segment_frames=6, ffmpeg=NVENC_FFMPEG, codec='nvenc')
            reasons = []
            store.on_hardware_failure = reasons.append
            fake = FakeHardware(ok=1, real=True)
            try:
                with patch('recording_encoded.subprocess.Popen', side_effect=fake), \
                        self.assertLogs('recording_encoded', 'WARNING') as logs:
                    store.prestart((640, 360))
                    for frame in frames:
                        store.append(frame)
                    store.finish()
                self.assertEqual(len(logs.records), 1)
                self.assertEqual(fake.hardware, 2)
                self.assertEqual(store.segment_codecs, ['nvenc', 'ffv1', 'ffv1'])
                self.assertEqual(store.codec, MIXED)
                self.assertEqual(len(reasons), 1)
                for index in (13, 0, 6, 5, 7, 12, 1, 2, 3, 4, 8, 9, 10, 11):
                    self.assertEqual(store[index].tobytes(), frames[index].tobytes(), index)
                path = Path(folder)/'mixed.gif'
                export_gif_stream(store[:], path, 40)
                with Image.open(path) as gif:
                    self.assertEqual(gif.n_frames, 14)
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
