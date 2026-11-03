"""公共工作进程容器：限长日志、stderr 采集与永不抛出的回收；只启动自带的小脚本进程。"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from ocr_protocol import read_exact
from worker_process import BoundedLog, WorkerProcess


class BoundedLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'sub' / 'w.log'

    def test_rotates_to_single_backup_and_stays_bounded(self):
        log = BoundedLog(self.path, limit=100)
        for i in range(50):
            self.assertTrue(log.write(f'{i:03d}{"x" * 27}\n'))
        backup = self.path.with_name('w.log.1')
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ['w.log', 'w.log.1'])
        self.assertLessEqual(self.path.stat().st_size, 100)
        self.assertLessEqual(backup.stat().st_size, 100)
        self.assertIn(b'049', self.path.read_bytes())

    def test_oversized_entry_is_truncated_and_failures_return_false(self):
        log = BoundedLog(self.path, limit=10)
        self.assertTrue(log.write(b'0123456789abcdef'))
        self.assertEqual(self.path.read_bytes(), b'0123456789')
        # 轮换失败时丢弃本条，不让日志超过上限，也不抛出。
        with patch('worker_process.os.replace', side_effect=PermissionError('busy')):
            self.assertFalse(log.write('more'))
        self.assertEqual(self.path.read_bytes(), b'0123456789')
        blocker = Path(self.temp.name) / 'file'
        blocker.write_text('x')
        self.assertFalse(BoundedLog(blocker / 'x.log').write('hello'))

    def test_note_adds_timestamp(self):
        log = BoundedLog(self.path)
        self.assertTrue(log.note('模型加载失败'))
        self.assertRegex(self.path.read_text('utf-8'), r'^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] 模型加载失败\n$')


@unittest.skipUnless(os.name == 'nt', 'Windows Job 工作进程')
class WorkerProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / 'worker.log'

    def spawn(self, code, **kwargs):
        kwargs.setdefault('log_path', self.log)
        child = WorkerProcess([sys.executable, '-B', '-c', code], prefix='lumipin-test-', **kwargs)
        self.addCleanup(child.close)
        return child

    def test_stderr_goes_to_bounded_log_with_pid_header(self):
        child = self.spawn("import sys; sys.stderr.write('模型加载失败\\n'); sys.stderr.flush()")
        child.proc.wait(10)
        child.close()
        text = self.log.read_text('utf-8')
        self.assertIn(f'pid={child.proc.pid}', text)
        self.assertIn('模型加载失败', text)

    def test_stderr_flood_is_truncated_without_blocking_child(self):
        code = ("import sys\n"
                "for _ in range(48): sys.stderr.buffer.write(b'x' * 65536)\n"
                "sys.stderr.flush(); sys.stdout.buffer.write(b'done'); sys.stdout.flush()\n")
        child = self.spawn(code, log_limit=4096)
        box = []
        reader = threading.Thread(target=lambda: box.append(read_exact(child.proc.stdout, 4)), daemon=True)
        reader.start()
        reader.join(15)
        # 若 stderr 没有被持续读空，子进程会卡在写满的管道上，读不到 done。
        self.assertEqual(box, [b'done'])
        child.proc.wait(10)
        child.close()
        backup = self.log.with_name('worker.log.1')
        total = self.log.stat().st_size + (backup.stat().st_size if backup.exists() else 0)
        self.assertLessEqual(total, 2 * 4096)
        self.assertIn(f'pid={child.proc.pid} 输出过多', self.log.read_text('utf-8'))

    def test_without_log_path_stderr_is_discarded(self):
        child = self.spawn("import sys; sys.stderr.write('x' * 100000)", log_path=None)
        self.assertIsNone(child.proc.stderr)
        self.assertEqual(child.proc.wait(10), 0)

    def test_close_survives_failing_steps_and_is_idempotent(self):
        child = self.spawn('import time; time.sleep(30)')
        job = child.job
        directory = child.directory
        with patch.object(job, 'close', side_effect=OSError('job')), \
                patch.object(child.proc, 'wait', side_effect=subprocess.TimeoutExpired('x', 3)), \
                patch.object(directory, 'cleanup', side_effect=PermissionError('busy')):
            child.close()
            child.close()
            child.kill()
        try:
            # Job 关闭失败时仍会直接结束进程；其余失败步骤只记日志。
            self.assertIsNotNone(child.proc.wait(5))
            text = self.log.read_text('utf-8')
            for message in ('关闭工作进程 Job 失败', '未退出', '清理工作进程临时目录失败'):
                self.assertIn(message, text)
        finally:
            job.close()
            directory.cleanup()

    def test_kill_is_repeatable_and_close_waits_for_concurrent_close(self):
        child = self.spawn('import time; time.sleep(30)')
        child.kill()
        child.kill()
        self.assertIsNotNone(child.proc.wait(5))
        closers = [threading.Thread(target=child.close) for _ in range(3)]
        for thread in closers:
            thread.start()
        for thread in closers:
            thread.join(5)
        self.assertFalse(Path(child.directory.name).exists())
        child.kill()

    def test_spawn_failure_cleans_directory_and_reraises(self):
        created = []
        real = tempfile.TemporaryDirectory

        def track(*args, **kwargs):
            created.append(real(*args, **kwargs))
            return created[-1]

        with patch('worker_process.tempfile.TemporaryDirectory', side_effect=track), \
                patch('worker_process.subprocess.Popen', side_effect=OSError('spawn failed')):
            with self.assertRaises(OSError):
                WorkerProcess(['missing'], prefix='lumipin-test-', log_path=self.log)
        self.assertFalse(Path(created[0].name).exists())


if __name__ == '__main__':
    unittest.main()
