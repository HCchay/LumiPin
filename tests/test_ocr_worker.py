"""用真实私有子进程验证 OCR 超时、取消、复用、空闲退出及进程树清理。"""
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ocr_worker import OcrWorker
from task_control import TaskCancelled
import ocr_protocol as protocol
import worker_process


HOST = r'''
import os, sys, time, subprocess
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ocr_protocol import *
directory = Path(sys.argv[2])
mode = sys.argv[3]
with (directory / 'starts').open('a') as f: f.write(str(os.getpid()) + '\n')
if mode == 'not-ready': time.sleep(60)
write_frame(sys.stdout.buffer, encode_json({'ready': VERSION, 'pid': os.getpid()}))
if mode == 'not-reading': time.sleep(60)
while True:
 try:
  request = read_json(sys.stdin.buffer, MAX_HEADER_BYTES)
  pixels = read_frame(sys.stdin.buffer, MAX_PIXELS_BYTES)
 except EOFError: break
 lang = request.get('language', request.get('operation', ''))
 (directory / 'entered').write_text(lang)
 if request.get('operation') == 'warmup':
  write_frame(sys.stdout.buffer, encode_json({'id':request['id'], 'ok':True, 'text':'', 'blocks':[], 'warm':True}))
  continue
 if lang == 'error':
  write_frame(sys.stdout.buffer, encode_json({'id':request['id'], 'ok':False, 'error':'识别失败测试'}))
  continue
 if request['language'] == 'crash' or (request['language']=='crash-once' and not (directory / 'crashed').exists()):
  (directory / 'crashed').touch()
  os._exit(7)
 if request['language'] == 'tree':
  child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], creationflags=0x08000000)
  (directory / 'grandchild').write_text(str(child.pid))
  Path(os.environ['TEMP'], 'partial.png').write_bytes(b'temporary')
 if mode == 'partial':
  sys.stdout.buffer.write(b'\x64\x00\x00\x00{'); sys.stdout.buffer.flush()
  time.sleep(60)
 if request['language'] in ('hang','tree'): time.sleep(60)
 if request['language'] == 'slow': time.sleep(.4)
 if request['language'] == 'slow1': time.sleep(1)
 write_frame(sys.stdout.buffer, encode_json({'id':request['id'], 'ok':True, 'text':str(os.getpid()), 'blocks':[]}))
'''


def alive(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle, 0) == 258
    finally:
        kernel.CloseHandle(handle)


def wait_for(predicate, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError('等待状态超时')


@unittest.skipUnless(os.name == 'nt', 'Windows Job 进程树')
class OcrWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.host = self.base / 'host.py'
        self.host.write_text(HOST, encoding='utf-8')

    def worker(self, timeout=3, idle=30, mode='normal', **kwargs):
        worker = OcrWorker(timeout, idle, [sys.executable, '-B', str(self.host), str(ROOT), str(self.base), mode], **kwargs)
        self.addCleanup(worker.close)
        return worker

    def recognize(self, worker, language='auto', cancel=None):
        return worker.recognize(b'\xff'*4, 1, 1, 4, language=language, cancel=cancel)

    def background(self, worker, language, cancel=None):
        result = []
        def work():
            try:
                result.append(self.recognize(worker, language, cancel))
            except Exception as exc:
                result.append(exc)
        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join, 4)
        return thread, result

    def test_reuses_one_worker_then_releases_idle_memory_and_restarts(self):
        worker = self.worker(idle=.2)
        a = self.recognize(worker)[0]
        child = worker._child
        self.assertEqual(self.recognize(worker)[0], a)
        wait_for(lambda: worker.pid is None)
        self.assertIsNotNone(child.proc.poll())
        self.assertFalse(Path(child.directory.name).exists())
        self.assertNotEqual(self.recognize(worker)[0], a)

    def test_idle_timer_does_not_kill_busy_request(self):
        worker = self.worker(idle=.1)
        first = self.recognize(worker)[0]
        self.assertEqual(self.recognize(worker, 'slow')[0], first)

    def test_expired_old_timer_cannot_reclaim_newly_used_worker(self):
        worker = self.worker()
        first = self.recognize(worker)[0]
        child, generation = worker._child, worker._idle_generation
        self.recognize(worker)
        worker._idle_expired(child, generation)
        self.assertEqual(str(worker.pid), first)

    def test_crash_retries_once_and_recovers(self):
        worker = self.worker()
        self.recognize(worker, 'crash-once')
        self.assertEqual(len((self.base/'starts').read_text().splitlines()), 2)
        self.assertTrue(alive(worker.pid))

    def test_repeated_crash_is_bounded_and_next_request_can_start(self):
        worker = self.worker()
        with self.assertRaises(RuntimeError):
            self.recognize(worker, 'crash')
        self.assertEqual(len((self.base/'starts').read_text().splitlines()), 2)
        self.assertIsNone(worker.pid)
        self.recognize(worker)

    def test_deadline_includes_startup_write_and_partial_response(self):
        for mode in ('not-ready', 'not-reading', 'partial'):
            with self.subTest(mode=mode):
                worker = self.worker(timeout=.6, mode=mode)
                start = time.monotonic()
                with self.assertRaises(TimeoutError):
                    worker.recognize(b'\xff'*(1024*1024), 512, 512, 2048)
                self.assertLess(time.monotonic()-start, 3)
                self.assertIsNone(worker.pid)

    def test_cancel_running_request_kills_worker_and_can_recognize_again(self):
        worker = self.worker()
        cancel = threading.Event()
        thread, result = self.background(worker, 'hang', cancel)
        wait_for(lambda: (self.base/'entered').exists())
        pid = worker.pid
        cancel.set()
        thread.join(3)
        self.assertIsInstance(result[0], TaskCancelled)
        wait_for(lambda: not alive(pid))
        self.recognize(worker)

    def test_cancel_queued_request_does_not_kill_other_request(self):
        worker = self.worker()
        first_cancel = threading.Event()
        first, _ = self.background(worker, 'hang', first_cancel)
        wait_for(lambda: (self.base/'entered').exists())
        pid = worker.pid
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(TaskCancelled):
            self.recognize(worker, cancel=cancel)
        self.assertEqual(worker.pid, pid)
        self.assertTrue(alive(pid))
        first_cancel.set()
        first.join(3)

    def test_close_interrupts_active_wait_and_refuses_new_work(self):
        worker = self.worker()
        thread, result = self.background(worker, 'hang')
        wait_for(lambda: (self.base/'entered').exists())
        pid = worker.pid
        worker.close()
        thread.join(3)
        self.assertIsInstance(result[0], TaskCancelled)
        wait_for(lambda: not alive(pid))
        with self.assertRaises(TaskCancelled):
            self.recognize(worker)

    def test_timeout_cleans_descendants_and_temporary_images(self):
        worker = self.worker(timeout=1)
        thread, result = self.background(worker, 'tree')
        wait_for(lambda: (self.base/'grandchild').exists())
        child = worker._child
        grandchild = int((self.base/'grandchild').read_text())
        thread.join(4)
        self.assertIsInstance(result[0], TimeoutError)
        wait_for(lambda: not alive(grandchild))
        self.assertFalse(Path(child.directory.name).exists())

    def test_invalid_pixels_do_not_start_worker(self):
        worker = self.worker()
        with self.assertRaises(ValueError):
            worker.recognize(b'x', 1, 1, 4)
        self.assertIsNone(worker.pid)

    def test_parent_exit_releases_job_even_without_python_cleanup(self):
        script = self.base / 'parent.py'
        script.write_text(
            'import sys,os\n'
            f'sys.path.insert(0,{str(ROOT)!r})\n'
            'from ocr_worker import OcrWorker\n'
            f'w=OcrWorker(command={[sys.executable, '-B', str(self.host), str(ROOT), str(self.base), 'normal']!r})\n'
            "w.recognize(b'1234',1,1,4)\n"
            'os._exit(0)\n', encoding='utf-8')
        subprocess.run([sys.executable, '-B', str(script)], check=True, timeout=10)
        pid = int((self.base/'starts').read_text().strip())
        wait_for(lambda: not alive(pid))

    def test_pre_cancel_with_free_lock_keeps_hot_worker(self):
        worker = self.worker()
        first = self.recognize(worker)[0]
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(TaskCancelled):
            self.recognize(worker, cancel=cancel)
        self.assertEqual(str(worker.pid), first)
        self.assertTrue(alive(worker.pid))
        self.assertEqual(self.recognize(worker)[0], first)

    def test_queue_wait_does_not_count_against_recognition_timeout(self):
        worker = self.worker(timeout=1.6)
        first = self.recognize(worker)[0]  # 先拉起进程，排除启动耗时的干扰
        a, first_result = self.background(worker, 'slow1')
        wait_for(lambda: worker.busy)
        b, second_result = self.background(worker, 'slow1')
        a.join(4)
        b.join(4)
        # 第二个请求排队约 1 秒、执行约 1 秒；时限从拿到执行权后才开始算，所以两个都能完成。
        self.assertEqual(first_result, [(first, [])])
        self.assertEqual(second_result, [(first, [])])

    def test_queue_limit_rejects_without_touching_active_request(self):
        worker = self.worker(queue_timeout=.2)
        cancel = threading.Event()
        thread, _ = self.background(worker, 'hang', cancel)
        wait_for(lambda: (self.base/'entered').exists())
        pid = worker.pid
        start = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, '排队'):
            self.recognize(worker)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(worker.pid, pid)
        self.assertTrue(alive(pid))
        cancel.set()
        thread.join(3)

    def test_host_reported_failure_keeps_hot_worker(self):
        worker = self.worker()
        first = self.recognize(worker)[0]
        with self.assertRaisesRegex(RuntimeError, '识别失败测试'):
            self.recognize(worker, 'error')
        self.assertEqual(str(worker.pid), first)
        self.assertEqual(self.recognize(worker)[0], first)
        self.assertEqual(len((self.base/'starts').read_text().splitlines()), 1)

    def test_warmup_starts_process_once_and_skips_when_warm_busy_or_closed(self):
        worker = self.worker()
        self.assertFalse(worker.warm)
        self.assertTrue(worker.warmup())
        self.assertTrue(worker.warm)
        pid = worker.pid
        self.assertFalse(worker.warmup())  # 已热：不重复预热。
        self.assertEqual(self.recognize(worker)[0], str(pid))  # 预热好的进程直接用于识别。
        self.assertEqual(len((self.base/'starts').read_text().splitlines()), 1)
        cancel = threading.Event()
        thread, _ = self.background(worker, 'hang', cancel)
        wait_for(lambda: (self.base/'entered').read_text() == 'hang')
        self.assertFalse(worker.warmup())  # 正忙：直接返回，不排队。
        cancel.set()
        thread.join(3)
        worker.close()
        self.assertFalse(worker.warmup())

    def test_idle_seconds_change_reschedules_waiting_idle_timer(self):
        worker = self.worker(idle=30)
        self.recognize(worker)
        child = worker._child
        worker.set_idle_seconds(.2)
        wait_for(lambda: worker.pid is None)
        self.assertIsNotNone(child.proc.poll())
        with self.assertRaises(ValueError):
            worker.set_idle_seconds(0)

    def test_close_returns_quickly_even_if_cleanup_is_slow(self):
        worker = self.worker()
        self.recognize(worker)
        pid, child = worker.pid, worker._child
        real_close = worker_process.WorkerProcess.close

        def slow_close(target, timeout=3):
            time.sleep(1.5)
            real_close(target, timeout)

        with patch.object(worker_process.WorkerProcess, 'close', slow_close):
            start = time.monotonic()
            worker.close()
            self.assertLess(time.monotonic() - start, .8)
            wait_for(lambda: not alive(pid))  # Job 已关闭，进程树立即结束。
            wait_for(lambda: not Path(child.directory.name).exists(), timeout=6)


class FakeWorker:
    def __init__(self, busy=False, warm=False):
        self.busy, self.warm = busy, warm
        self.calls = 0

    def warmup(self):
        self.calls += 1
        return True


class ModuleSettingsTests(unittest.TestCase):
    """模块级预热与空闲回收配置；只用假工作进程，日志写到临时目录。"""

    def setUp(self):
        import ocr_worker
        self.module = ocr_worker
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / 'ocr_worker.log'
        for name, value in (('_prewarm_thread', None), ('_prewarm_last', None), ('_shutting_down', False),
                            ('_shared', None), ('_idle_seconds', ocr_worker.DEFAULT_IDLE_SECONDS),
                            ('LOG_PATH', self.log)):
            patcher = patch.object(ocr_worker, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {'LUMIPIN_INPROC_WORKER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def prewarm(self, fake):
        with patch.object(self.module, 'shared_worker', return_value=fake):
            started = self.module.prewarm()
        if started:
            self.module._prewarm_thread.join(5)
        return started

    def test_idle_seconds_are_clamped_and_invalid_values_use_default(self):
        for value, expected in ((True, 300), ('abc', 300), (None, 300), (float('nan'), 300),
                                (float('inf'), 300), ([], 300), (10, 30), (99999, 3600),
                                ('120', 120), (600, 600)):
            with self.subTest(value=value):
                self.assertEqual(self.module.idle_seconds_from(value), expected)

    def test_configure_reads_setting_and_updates_existing_worker(self):
        config = Mock()
        config.get.return_value = 10
        shared = Mock()
        self.module._shared = shared
        self.assertEqual(self.module.configure(config), 30)
        config.get.assert_called_once_with('OCR.IdleSeconds', 300)
        shared.set_idle_seconds.assert_called_once_with(30)
        self.assertEqual(self.module._idle_seconds, 30)
        config.get.side_effect = RuntimeError('配置损坏')
        self.assertEqual(self.module.configure(config), 300)
        self.assertEqual(self.module.configure(idle_seconds=45), 45)
        self.assertEqual(self.module.configure(), 300)

    def test_shared_worker_uses_configured_idle_seconds_and_log_path(self):
        self.module.configure(idle_seconds=45)
        worker = self.module.shared_worker()
        self.addCleanup(worker.close)
        self.assertEqual(worker.idle_seconds, 45)
        self.assertEqual(worker.log_path, self.log)
        self.assertIs(self.module.shared_worker(), worker)

    def test_prewarm_runs_in_background_and_debounces(self):
        fake = FakeWorker()
        self.assertTrue(self.prewarm(fake))
        self.assertEqual(fake.calls, 1)
        self.assertFalse(self.prewarm(fake))  # 10 秒去抖窗口内不重复安排。
        self.module._prewarm_last -= self.module.PREWARM_DEBOUNCE_SECONDS + 1
        self.assertTrue(self.prewarm(fake))
        self.assertEqual(fake.calls, 2)

    def test_prewarm_skips_busy_warm_shutdown_and_inprocess_mode(self):
        for fake in (FakeWorker(busy=True), FakeWorker(warm=True)):
            self.assertFalse(self.prewarm(fake))
            self.assertEqual(fake.calls, 0)
        self.module._shutting_down = True
        self.assertFalse(self.prewarm(FakeWorker()))
        self.module._shutting_down = False
        with patch.object(self.module, 'shared_worker', side_effect=TaskCancelled()):
            self.assertFalse(self.module.prewarm())
        with patch.dict(os.environ, {'LUMIPIN_INPROC_WORKER': '1'}), \
                patch.object(self.module, 'shared_worker') as shared:
            self.assertFalse(self.module.prewarm())
            shared.assert_not_called()

    def test_prewarm_never_blocks_caller_and_logs_failures(self):
        gate = threading.Event()

        class SlowFailing(FakeWorker):
            def warmup(self):
                gate.wait(5)
                raise RuntimeError('模型加载失败')

        with patch.object(self.module, 'shared_worker', return_value=SlowFailing()):
            start = time.monotonic()
            self.assertTrue(self.module.prewarm())
            self.assertLess(time.monotonic() - start, .5)
            self.assertFalse(self.module.prewarm())  # 上一次预热仍在后台进行。
        gate.set()
        self.module._prewarm_thread.join(5)
        text = self.log.read_text('utf-8')
        self.assertIn('OCR 预热失败', text)
        self.assertIn('模型加载失败', text)


class HostServeTests(unittest.TestCase):
    """直接驱动工作进程的 serve 循环；识别与模型加载均为替身。"""

    GOOD = dict(version=1, id='ok', width=1, height=1, stride=4, format='RGBA', language='auto')

    def serve(self, *requests):
        import ocr_worker_host as host
        source, output = io.BytesIO(), io.BytesIO()
        for header, pixels in requests:
            protocol.write_frame(source, protocol.encode_json(header))
            protocol.write_frame(source, pixels)
        source.seek(0)
        host.serve(source, output)
        end = output.tell()
        output.seek(0)
        self.assertEqual(protocol.read_json(output, protocol.MAX_HEADER_BYTES)['ready'], protocol.VERSION)
        responses = []
        while output.tell() < end:
            responses.append(protocol.read_json(output, protocol.MAX_RESULT_BYTES))
        return responses

    def test_bad_requests_get_errors_and_service_continues(self):
        missing_id = {k: v for k, v in self.GOOD.items() if k != 'id'}
        with patch('ocr_engine.recognize', return_value=('hi', [])) as recognize, \
                patch('ocr_engine.OcrEngine.is_warm', return_value=False):
            responses = self.serve((dict(version=99, id='old'), b''), (missing_id, b'\xff' * 4),
                                   ([1, 2], b'xyz'), (self.GOOD, b'\x01\x02\x03\xff'))
        self.assertEqual([r['id'] for r in responses], ['old', None, None, 'ok'])
        self.assertIn('版本', responses[0]['error'])
        self.assertIn('编号', responses[1]['error'])
        self.assertIn('版本', responses[2]['error'])
        self.assertEqual(responses[3], {'id': 'ok', 'ok': True, 'text': 'hi', 'blocks': [], 'warm': False})
        recognize.assert_called_once()
        self.assertEqual(recognize.call_args.args, (b'\x01\x02\x03\xff', 1, 1, 4, 'RGBA', 'auto'))

    def test_warmup_loads_model_without_pixels(self):
        with patch('ocr_engine.OcrEngine.warmup', return_value=True) as warmup, \
                patch('ocr_engine.OcrEngine.is_warm', return_value=True), \
                patch('ocr_engine.recognize') as recognize:
            responses = self.serve((dict(version=1, id='w', operation='warmup'), b''))
        warmup.assert_called_once()
        recognize.assert_not_called()
        self.assertEqual(responses, [{'id': 'w', 'ok': True, 'text': '', 'blocks': [], 'warm': True}])
        with patch('ocr_engine.OcrEngine.warmup', return_value=False), \
                patch('ocr_engine.OcrEngine.is_warm', return_value=False):
            response, = self.serve((dict(version=1, id='w2', operation='warmup'), b''))
        self.assertFalse(response['ok'])
        self.assertIn('RapidOCR', response['error'])
        self.assertFalse(response['warm'])


class ProtocolTests(unittest.TestCase):
    def test_partial_writes_round_trip(self):
        class ShortWriter(io.BytesIO):
            def write(self, data):
                return super().write(data[:3])
        stream = ShortWriter()
        protocol.write_frame(stream, b'hello world')
        stream.seek(0)
        self.assertEqual(protocol.read_frame(stream, 100), b'hello world')

    def test_rejects_oversized_frame_before_reading_body(self):
        with self.assertRaises(ValueError):
            protocol.read_frame(io.BytesIO(struct.pack('<I', 1000)), 100)

    def test_read_exact_fills_buffer_from_short_reads(self):
        class Trickle(io.RawIOBase):
            def __init__(self, data):
                self.data, self.pos = data, 0

            def readable(self):
                return True

            def readinto(self, buffer):
                count = min(3, len(buffer), len(self.data) - self.pos)
                buffer[:count] = self.data[self.pos:self.pos + count]
                self.pos += count
                return count

        result = protocol.read_frame(Trickle(struct.pack('<I', 11) + b'hello world'), 100)
        self.assertEqual(result, b'hello world')
        self.assertIsInstance(result, bytearray)
        with self.assertRaises(EOFError):
            protocol.read_exact(Trickle(b'abc'), 5)

    def test_read_exact_without_readinto_and_non_blocking_stream(self):
        class ReadOnly:
            def __init__(self, data):
                self.data = data

            def read(self, size):
                part, self.data = self.data[:min(2, size)], self.data[min(2, size):]
                return part

        class NonBlocking(io.RawIOBase):
            def readable(self):
                return True

            def readinto(self, buffer):
                return None

        self.assertEqual(protocol.read_exact(ReadOnly(b'abcdef'), 5), b'abcde')
        with self.assertRaises(EOFError):
            protocol.read_exact(ReadOnly(b'ab'), 5)
        with self.assertRaises(BlockingIOError):
            protocol.read_exact(NonBlocking(), 4)

    def test_validate_pixels_accepts_bytearray_only_as_extra_type(self):
        self.assertEqual(protocol.validate_pixels(bytearray(4), 1, 1, 4, 'RGBA'), 'RGBA')
        with self.assertRaises(ValueError):
            protocol.validate_pixels(memoryview(bytes(4)), 1, 1, 4, 'RGBA')

    def test_host_import_chain_does_not_load_qt(self):
        script = ("import ocr_worker_host, ocr_engine, ocr_protocol, sys; "
                  "loaded = [n for n in sys.modules if n == 'PyQt5' or n.startswith('PyQt5.')]; "
                  "assert not loaded, loaded")
        env = dict(os.environ, OPENBLAS_NUM_THREADS='1')
        result = subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT, env=env,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_main_import_does_not_load_onnx(self):
        env = dict(os.environ, LUMIPIN_INPROC_WORKER='0', OPENBLAS_NUM_THREADS='1')
        subprocess.run([sys.executable, '-B', '-c', "import main,sys; assert 'onnxruntime' not in sys.modules; assert 'rapidocr_onnxruntime' not in sys.modules"],
                       env=env, cwd=ROOT, capture_output=True, check=True, timeout=20)

    def test_explicit_inprocess_fallback_and_cancellation(self):
        import ocr_worker
        with patch.dict(os.environ, {'LUMIPIN_INPROC_WORKER': '1'}), \
                patch('ocr_engine.recognize', return_value=('text', [])), \
                patch.object(ocr_worker, 'shared_worker') as shared:
            self.assertEqual(ocr_worker.recognize(b'1234', 1, 1, 4), ('text', []))
            shared.assert_not_called()
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(TaskCancelled):
                ocr_worker.recognize(b'1234', 1, 1, 4, cancel=cancel)


if __name__ == '__main__':
    unittest.main()
