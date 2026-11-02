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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ocr_worker import OcrWorker
from task_control import TaskCancelled
import ocr_protocol as protocol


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
 (directory / 'entered').write_text(request['language'])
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

    def worker(self, timeout=3, idle=30, mode='normal'):
        worker = OcrWorker(timeout, idle, [sys.executable, '-B', str(self.host), str(ROOT), str(self.base), mode])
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
