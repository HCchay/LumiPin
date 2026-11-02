"""真实隔离进程故障注入；不连接或修改用户的 Photoshop 文档。"""
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from photoshop_worker import PhotoshopWorker, run_photoshop_action, UNCERTAIN
from task_control import TaskCancelled
from ocr_protocol import encode_json, read_json, write_frame, MAX_HEADER_BYTES

ROOT = Path(__file__).resolve().parents[1]
WINDOW = SimpleNamespace(hwnd=101, pid=123, executable='photoshop.exe')
HOST = r'''
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ocr_protocol import *
base=Path(sys.argv[2])
with (base/'starts').open('a') as f: f.write(str(os.getpid())+'\n')
mode=(base/'mode').read_text()
if mode=='startup': time.sleep(60)
write_frame(sys.stdout.buffer,encode_json({'ready':1,'pid':os.getpid()}))
if mode=='not-reading': time.sleep(60)
r=read_json(sys.stdin.buffer,MAX_HEADER_BYTES)
(base/'entered').touch()
def send(**v): write_frame(sys.stdout.buffer,encode_json(dict(id=r['id'],**v)))
if mode=='crash': os._exit(9)
if mode=='partial':
 sys.stdout.buffer.write(b'\x64\x00\x00\x00{'); sys.stdout.buffer.flush(); time.sleep(60)
if mode in ('selection','select-hang'):
 send(type='phase',phase='selecting')
 time.sleep(.45 if mode=='selection' else 60)
send(type='phase',phase='executing')
if mode=='duplicate': send(type='phase',phase='executing')
if mode=='hang': time.sleep(60)
if mode=='bad-id':
 write_frame(sys.stdout.buffer,encode_json({'id':'wrong','type':'result','ok':True,'message':'bad'}))
else:
 send(type='result',ok=mode!='error',message='failed' if mode=='error' else str(os.getpid()))
'''


def wait_for(check, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return
        time.sleep(.01)
    raise AssertionError('等待测试进程超时')


@unittest.skipUnless(os.name == 'nt', 'Windows 工作进程')
class PhotoshopWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.host = self.base / 'fake.py'
        self.host.write_text(HOST, encoding='utf-8')
        self.mode('normal')

    def mode(self, value):
        (self.base/'mode').write_text(value)

    def worker(self, **kwargs):
        worker = PhotoshopWorker(command=[sys.executable, '-B', str(self.host), str(ROOT), str(self.base)], **kwargs)
        self.addCleanup(worker.close)
        return worker

    def background(self, worker, cancel=None):
        results = []
        def run():
            try:
                results.append(worker.run('place_psd', WINDOW, cancel))
            except Exception as exc:
                results.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 4)
        return thread, results

    def test_success_releases_process_and_next_request_starts_fresh(self):
        worker = self.worker()
        a = worker.run('clear_guides', WINDOW)
        self.assertIsNone(worker.pid)
        b = worker.run('place_psd', WINDOW)
        self.assertNotEqual(a, b)
        self.assertIsNone(worker.pid)

    def test_timeout_and_crash_never_retry_and_recover_on_next_user_request(self):
        for mode in ('startup', 'not-reading', 'partial', 'hang', 'select-hang', 'crash', 'bad-id', 'duplicate'):
            with self.subTest(mode=mode):
                self.mode(mode)
                worker = self.worker(startup_timeout=.5, execution_timeout=.2, selection_timeout=.2)
                before = len((self.base/'starts').read_text().splitlines()) if (self.base/'starts').exists() else 0
                start = time.monotonic()
                with self.assertRaisesRegex((TimeoutError, RuntimeError), '执行状态未确认'):
                    worker.run('place_psd', WINDOW)
                self.assertLess(time.monotonic()-start, 3)
                self.assertIsNone(worker.pid)
                self.assertEqual(len((self.base/'starts').read_text().splitlines()), before+1)
                self.mode('normal')
                worker.run('clear_guides', WINDOW)

    def test_selection_has_separate_budget_from_execution(self):
        self.mode('selection')
        worker = self.worker(execution_timeout=.2, selection_timeout=2)
        self.assertTrue(worker.run('place_psd', WINDOW).isdigit())

    def test_cancel_kills_private_child_but_allows_next_request(self):
        self.mode('hang')
        worker = self.worker()
        cancel = threading.Event()
        thread, results = self.background(worker, cancel)
        wait_for(lambda: (self.base/'entered').exists())
        child = worker._child
        cancel.set()
        thread.join(3)
        self.assertIsInstance(results[0], TaskCancelled)
        self.assertIsNotNone(child.proc.poll())
        self.assertFalse(Path(child.directory.name).exists())
        self.mode('normal')
        worker.run('place_psd', WINDOW)

    def test_concurrent_request_rejected_without_stopping_active_action(self):
        self.mode('hang')
        worker = self.worker()
        cancel = threading.Event()
        thread, _ = self.background(worker, cancel)
        wait_for(lambda: (self.base/'entered').exists())
        pid = worker.pid
        with self.assertRaisesRegex(RuntimeError, '仍在处理'):
            worker.run('clear_guides', WINDOW)
        self.assertEqual(worker.pid, pid)
        cancel.set()
        thread.join(3)

    def test_close_interrupts_and_rejects_further_requests(self):
        self.mode('hang')
        worker = self.worker()
        thread, results = self.background(worker)
        wait_for(lambda: (self.base/'entered').exists())
        child = worker._child
        worker.close()
        thread.join(3)
        self.assertIsInstance(results[0], TaskCancelled)
        self.assertIsNotNone(child.proc.poll())
        with self.assertRaises(TaskCancelled):
            worker.run('clear_guides', WINDOW)

    def test_pre_cancelled_or_invalid_action_does_not_start_process(self):
        worker = self.worker()
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(TaskCancelled):
            worker.run('clear_guides', WINDOW, cancel)
        with self.assertRaises(ValueError):
            worker.run('arbitrary_script', WINDOW)
        self.assertFalse((self.base/'starts').exists())

    def test_ps_timeout_does_not_drop_ocr_hot_worker(self):
        from ocr_worker import OcrWorker
        ocr_host = self.base/'ocr.py'
        ocr_host.write_text('''import os,sys
sys.path.insert(0,sys.argv[1])
from ocr_protocol import *
write_frame(sys.stdout.buffer,encode_json({'ready':1,'pid':os.getpid()}))
while True:
 r=read_json(sys.stdin.buffer,MAX_HEADER_BYTES)
 p=read_frame(sys.stdin.buffer,MAX_PIXELS_BYTES)
 write_frame(sys.stdout.buffer,encode_json({'id':r['id'],'ok':True,'text':str(os.getpid()),'blocks':[]}))
''', encoding='utf-8')
        ocr = OcrWorker(command=[sys.executable,'-B',str(ocr_host),str(ROOT)])
        self.addCleanup(ocr.close)
        first = ocr.recognize(b'1234',1,1,4)
        self.mode('hang')
        worker = self.worker(execution_timeout=.15)
        with self.assertRaises(TimeoutError):
            worker.run('clear_guides', WINDOW)
        self.assertEqual(ocr.recognize(b'1234',1,1,4), first)

    def test_import_does_not_load_qt_or_ocr_engine(self):
        result = subprocess.run([sys.executable,'-B','-c',
            "import photoshop_worker_host,sys; assert not any(k.startswith(('PyQt5','numpy','onnxruntime')) for k in sys.modules)"],
            cwd=ROOT, capture_output=True, timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_qt_keeps_responding_while_real_child_is_hung(self):
        from PyQt5.QtCore import QTimer
        from PyQt5.QtWidgets import QApplication
        from PyQt5.QtTest import QTest
        from background_tasks import LatestTask
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        self.mode('hang')
        worker = self.worker(execution_timeout=.4)
        task = LatestTask(name='PsWorkerTest')
        ticks, errors = [], []
        timer = QTimer()
        timer.timeout.connect(lambda: ticks.append(time.monotonic()))
        task.failed.connect(errors.append)
        try:
            timer.start(15)
            task.start(lambda cancel: worker.run('clear_guides', WINDOW, cancel))
            deadline = time.monotonic()+4
            while task.busy and time.monotonic()<deadline:
                QTest.qWait(15)
            self.assertFalse(task.busy)
            self.assertGreater(len(ticks),5)
            self.assertIn('执行状态未确认',errors[0])
        finally:
            timer.stop()
            task.close()
            task._pool.shutdown(wait=True)

    def test_spawn_failure_releases_lock_for_next_request(self):
        worker = self.worker()
        with patch('photoshop_worker.WorkerProcess',side_effect=OSError('spawn failed')):
            with self.assertRaises(OSError):
                worker.run('clear_guides',WINDOW)
        self.assertTrue(worker.run('clear_guides',WINDOW).isdigit())


class PhotoshopHostTests(unittest.TestCase):
    def test_script_proxy_distinguishes_file_picker_from_mutation(self):
        import photoshop_actions as actions
        phases = []
        app = Mock()
        proxy = actions._ProgressApp(app,phases.append)
        for picker, script in ((actions.PNG_DESTINATION_SCRIPT,actions._png_export_script(1,'C:/test.png')),
                               (actions.PSD_SOURCE_SCRIPT,actions._place_psd_script(1,'C:/test.psd'))):
            phases.clear()
            proxy.DoJavaScript(picker)
            proxy.DoJavaScript(script)
            self.assertEqual(phases,['selecting','executing'])

    def test_real_host_dispatch_reports_phases_and_returns_result(self):
        import photoshop_worker_host as host
        import photoshop_actions as actions
        source, output = io.BytesIO(), io.BytesIO()
        write_frame(source,encode_json(dict(version=1,id='test',action='clear_guides',window=vars(WINDOW))))
        source.seek(0)
        app = Mock()
        app.DoJavaScript.return_value = 'cleared:2'
        native = Mock()
        native.foreground.return_value = WINDOW.hwnd
        with patch.object(host,'TargetWindow',return_value=native), patch('pythoncom.CoInitialize'), \
                patch('pythoncom.CoUninitialize') as release, patch('win32com.client.GetActiveObject',return_value=app):
            host.serve(source,output)
        output.seek(0)
        read_json(output,MAX_HEADER_BYTES)
        self.assertEqual(read_json(output,MAX_HEADER_BYTES)['phase'],'executing')
        response = read_json(output,MAX_HEADER_BYTES)
        self.assertTrue(response['ok'])
        self.assertIn('2 条',response['message'])
        release.assert_called_once()
        app.DoJavaScript.assert_called_once_with(actions.CLEAR_GUIDES_SCRIPT)

    def test_inprocess_switch_is_explicit_and_invalid_focus_never_starts(self):
        native = Mock()
        native.foreground.return_value = WINDOW.hwnd
        with patch.dict(os.environ,{'LUMIPIN_INPROC_PS_WORKER':'1'}), \
                patch('photoshop_actions.run_photoshop_action',return_value='done') as old, \
                patch('photoshop_worker._shared.run') as isolated:
            self.assertEqual(run_photoshop_action('clear_guides',WINDOW,native,None),'done')
            isolated.assert_not_called()
            old.assert_called_once()
        native.foreground.return_value = 999
        with patch('photoshop_worker._shared.run') as isolated:
            with self.assertRaises(ValueError):
                run_photoshop_action('clear_guides',WINDOW,native,None)
            isolated.assert_not_called()


if __name__ == '__main__':
    unittest.main()
