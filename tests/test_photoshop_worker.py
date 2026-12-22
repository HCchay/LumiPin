"""真实隔离进程故障注入；不连接或修改用户的 Photoshop 文档。"""
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from photoshop_worker import PhotoshopWorker, run_photoshop_action, UNCERTAIN
from photoshop_protocol import BUSY_MESSAGE, temporary_name
from task_control import TaskCancelled
from ocr_protocol import encode_json, read_json, write_frame, MAX_HEADER_BYTES

ROOT = Path(__file__).resolve().parents[1]
WINDOW = SimpleNamespace(hwnd=101, pid=123, executable='photoshop.exe')
HOST = r'''
import os, sys, time, json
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
(base/'sources').write_text(json.dumps(r.get('sources')),encoding='utf-8')
with (base/'actions').open('a') as f: f.write(r['action']+'\n')
(base/'entered').touch()
def send(**v): write_frame(sys.stdout.buffer,encode_json(dict(id=r['id'],**v)))
if mode=='crash': os._exit(9)
if r['action']=='probe' and mode in ('probe-hang','probe-error'):
 send(type='phase',phase='executing')
 if mode=='probe-hang': time.sleep(60)
 send(type='result',ok=False,message='Photoshop 暂时无法响应'); sys.exit(0)
if mode in ('export-hang','export-bad'):
 out=base/'out'; out.mkdir(exist_ok=True)
 ext='psd' if r['action']=='save_layers_psd' else 'png'
 tmp=out/('.lumipin-'+ext+'-'+r['temporary']+'.'+ext) if mode=='export-hang' else out/'final.png'
 if mode=='export-hang': tmp.write_bytes(b'partial')
 send(type='phase',phase='selecting'); send(type='temporary',path=str(tmp)); send(type='phase',phase='executing')
 time.sleep(60)
if mode=='partial':
 sys.stdout.buffer.write(b'\x64\x00\x00\x00{'); sys.stdout.buffer.flush(); time.sleep(60)
if mode in ('selection','select-hang'):
 send(type='phase',phase='selecting')
 time.sleep(.45 if mode=='selection' else 60)
send(type='phase',phase='executing')
if mode=='duplicate': send(type='phase',phase='executing')
if mode=='hang': time.sleep(60)
if mode=='slow-exec' and r['action']!='probe': time.sleep(.5)
if mode=='reported-uncertain' and r['action']!='probe':
 send(type='result',ok=False,uncertain=True,message='无法确认 Photoshop 置入结果'); sys.exit(0)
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
    def test_selected_paths_cross_process_without_file_picker(self):
        import json
        worker = self.worker()
        paths = [str(self.base/'图片.png'), str(self.base/'素材.psb')]
        worker.run('place_files', WINDOW, sources=paths)
        self.assertEqual(json.loads((self.base/'sources').read_text(encoding='utf-8')), paths)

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
                worker = self.worker(startup_timeout=.5, execution_timeout=.2, selection_timeout=.2,
                                     heavy_execution_timeout=.2)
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

    def actions(self):
        path = self.base/'actions'
        return path.read_text().splitlines() if path.exists() else []

    def timed_out(self, worker, action='place_psd'):
        with self.assertRaisesRegex((TimeoutError, RuntimeError), '执行状态未确认'):
            worker.run(action, WINDOW)
        self.assertTrue(worker.unconfirmed)

    def test_unconfirmed_result_probes_before_next_write_and_never_replays(self):
        self.mode('hang')
        worker = self.worker(execution_timeout=.2, heavy_execution_timeout=.2)
        self.timed_out(worker)
        self.mode('normal')
        worker.run('clear_guides', WINDOW)
        self.assertFalse(worker.unconfirmed)
        worker.run('clear_guides', WINDOW)
        # 只探测一次；上一次的 place_psd 绝不会被自动重放。
        self.assertEqual(self.actions(), ['place_psd', 'probe', 'clear_guides', 'clear_guides'])

    def test_worker_probes_after_a_reported_uncertain_result(self):
        worker = self.worker()
        self.mode('reported-uncertain')
        with self.assertRaisesRegex(RuntimeError, '执行状态未确认'):
            worker.run('place_psd', WINDOW)
        self.assertTrue(worker.unconfirmed)
        self.mode('normal')
        worker.run('clear_guides', WINDOW)
        self.assertEqual(self.actions(), ['place_psd', 'probe', 'clear_guides'])
        self.assertFalse(worker.unconfirmed)

    def test_failed_probe_rejects_with_busy_message_until_photoshop_responds(self):
        self.mode('hang')
        worker = self.worker(execution_timeout=.2, heavy_execution_timeout=.2, probe_timeout=.3)
        self.timed_out(worker)
        for mode in ('probe-hang', 'probe-error', 'crash'):
            with self.subTest(mode=mode):
                self.mode(mode)
                start = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, re.escape(BUSY_MESSAGE)):
                    worker.run('clear_guides', WINDOW)
                self.assertLess(time.monotonic() - start, 3)
                self.assertTrue(worker.unconfirmed)
                self.assertIsNone(worker.pid)
        self.assertEqual(self.actions(), ['place_psd', 'probe', 'probe', 'probe'])
        self.mode('normal')
        self.assertTrue(worker.run('export_png', WINDOW).isdigit())
        self.assertEqual(self.actions()[-2:], ['probe', 'export_png'])

    def test_cancel_during_probe_keeps_waiting_state(self):
        self.mode('hang')
        worker = self.worker(execution_timeout=.2, heavy_execution_timeout=.2)
        self.timed_out(worker)
        self.mode('probe-hang')
        (self.base/'entered').unlink()
        cancel = threading.Event()
        results = []
        thread = threading.Thread(target=lambda: results.append(self.capture(worker, cancel)))
        thread.start()
        self.addCleanup(thread.join, 4)
        wait_for(lambda: (self.base/'entered').exists())
        cancel.set()
        thread.join(3)
        self.assertIsInstance(results[0], TaskCancelled)
        self.assertTrue(worker.unconfirmed)
        self.assertEqual(self.actions(), ['place_psd', 'probe'])

    def capture(self, worker, cancel):
        try:
            return worker.run('clear_guides', WINDOW, cancel)
        except Exception as exc:
            return exc

    def test_execution_budget_depends_on_action(self):
        defaults = PhotoshopWorker(command=['unused'])
        self.assertEqual([defaults._execution_limit(a) for a in ('clear_guides', 'export_png', 'place_psd', 'probe')],
                         [60, 180, 180, 4])
        for bad in (dict(heavy_execution_timeout=0), dict(probe_timeout=float('nan'))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                PhotoshopWorker(command=['unused'], **bad)
        self.mode('slow-exec')
        worker = self.worker(execution_timeout=.2, heavy_execution_timeout=3)
        self.assertTrue(worker.run('place_psd', WINDOW).isdigit())
        self.timed_out(worker, 'clear_guides')

    def test_unconfirmed_psd_cleans_only_the_work_file(self):
        out = self.base/'out'
        out.mkdir()
        original = out/'原稿.psd'
        original.write_bytes(b'original')
        self.mode('export-hang')
        worker = self.worker(heavy_execution_timeout=.3, cleanup_delays=(1,) + (.3,)*5, quiet_seconds=0)
        self.timed_out(worker, 'save_layers_psd')
        temporary, = out.glob('.lumipin-psd-*.psd')
        wait_for(lambda: not temporary.exists())
        self.assertEqual(original.read_bytes(), b'original')

    def test_unconfirmed_export_temporary_is_cleaned_later_and_others_are_kept(self):
        out = self.base/'out'
        out.mkdir()
        final = out/'final.png'
        final.write_bytes(b'user')
        untracked = out/temporary_name('b'*32)
        untracked.write_bytes(b'other')
        self.mode('export-hang')
        worker = self.worker(heavy_execution_timeout=.3, cleanup_delays=(1,) + (.3,)*5, quiet_seconds=0)
        self.timed_out(worker, 'export_png')
        temporary = [p for p in out.iterdir() if p not in (final, untracked)]
        self.assertEqual(len(temporary), 1)
        wait_for(lambda: not temporary[0].exists())
        self.assertEqual(final.read_bytes(), b'user')
        self.assertEqual(untracked.read_bytes(), b'other')
        self.assertTrue(worker.unconfirmed)  # 清理文件不代表 Photoshop 已空闲，仍要先探测。

    def test_successful_probe_and_close_sweep_temporaries(self):
        for finish in ('probe', 'close'):
            with self.subTest(finish=finish):
                self.mode('export-hang')
                worker = self.worker(heavy_execution_timeout=.3, cleanup_delays=(60,), quiet_seconds=0)
                self.timed_out(worker, 'export_png')
                temporary = list((self.base/'out').glob('.lumipin-png-*.png'))
                self.assertEqual(len(temporary), 1)
                self.assertTrue(temporary[0].exists())
                if finish == 'probe':
                    self.mode('normal')
                    worker.run('clear_guides', WINDOW)
                else:
                    worker.close()
                self.assertFalse(temporary[0].exists())

    def test_cleanup_skips_locked_or_growing_files(self):
        out = self.base/'out'
        out.mkdir()
        worker = self.worker(cleanup_delays=(.2,)*30, quiet_seconds=.4)
        growing = out/temporary_name('c'*32)
        locked = out/temporary_name('d'*32)
        growing.write_bytes(b'1')
        locked.write_bytes(b'1')
        handle = locked.open('rb')  # 模拟 Photoshop 仍占用文件。
        self.addCleanup(handle.close)
        worker._mark_unconfirmed(growing)
        worker._mark_unconfirmed(locked)
        end = time.monotonic() + 1.2
        appended = 0
        while time.monotonic() < end:
            with growing.open('ab') as stream:
                stream.write(b'x')
            appended += 1
            time.sleep(.05)
        # 写入期间从未被删除（否则追加会重建文件，长度对不上）。
        self.assertEqual(growing.stat().st_size, 1 + appended)
        wait_for(lambda: not growing.exists())  # 停止写入并安静一段时间后才清理。
        self.assertTrue(locked.exists())
        handle.close()
        wait_for(lambda: not locked.exists())

    def test_bad_temporary_message_is_rejected_and_never_tracked(self):
        out = self.base/'out'
        out.mkdir()
        final = out/'final.png'
        final.write_bytes(b'user')
        self.mode('export-bad')
        worker = self.worker(cleanup_delays=(.1,), quiet_seconds=0)
        with self.assertRaisesRegex(RuntimeError, '消息异常'):
            worker.run('export_png', WINDOW)
        self.assertTrue(worker.unconfirmed)
        self.assertEqual(worker._temporaries, {})
        time.sleep(.3)
        self.assertEqual(final.read_bytes(), b'user')


class PhotoshopHostTests(unittest.TestCase):
    def test_selected_files_dispatch_from_background_and_reject_modal_before_com(self):
        import photoshop_worker_host as host
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'selected.png'
            path.write_bytes(b'fixture')
            request = dict(version=1, id='background', action='place_files',
                           window=vars(WINDOW), sources=[str(path)])
            native = Mock()
            native.foreground.return_value = 999
            app = Mock()
            app.DoJavaScript.return_value = 'placed_files:1'
            with patch.object(host, 'TargetWindow', return_value=native), \
                    patch('pythoncom.CoInitialize'), patch('pythoncom.CoUninitialize'), \
                    patch('win32com.client.GetActiveObject', return_value=app) as connect:
                result = self.serve(request)[-1]
                self.assertTrue(result['ok'], result)
                self.assertIn('1 个智能对象', result['message'])
                app.DoJavaScript.assert_called_once()
                app.reset_mock()
                connect.reset_mock()
                native.enabled.return_value = False
                result = self.serve(request)[-1]
                self.assertFalse(result['ok'])
                self.assertIn('对话框', result['message'])
                connect.assert_not_called()
                app.DoJavaScript.assert_not_called()

    def test_place_replies_distinguish_preflight_rollback_and_uncertain_outcomes(self):
        import photoshop_worker_host as host
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'selected.png'
            path.touch()
            request = dict(version=1, id='placement-result', action='place_files',
                           window=vars(WINDOW), sources=[str(path)])
            app = Mock()
            with patch.object(host, 'TargetWindow', return_value=Mock()), \
                    patch('pythoncom.CoInitialize'), patch('pythoncom.CoUninitialize'), \
                    patch('win32com.client.GetActiveObject', return_value=app):
                for response, uncertain, text in (
                    ('no_document', False, '没有打开文档'),
                    ('same_document', False, '不能将文档置入自身'),
                    ('place_failed:invalid', False, '已撤回'),
                    ('place_uncertain:history', True, '执行状态未确认'),
                ):
                    with self.subTest(response=response):
                        app.DoJavaScript.return_value = response
                        result = self.serve(request)[-1]
                        self.assertFalse(result['ok'])
                        self.assertEqual(result.get('uncertain', False), uncertain)
                        self.assertEqual(UNCERTAIN in result['message'], uncertain)
                        self.assertIn(text, result['message'])

    def test_selected_files_supervisor_allows_background_but_rejects_closed_window(self):
        native = Mock()
        native.foreground.return_value = 999
        paths = [str(ROOT / 'selected.png')]
        with patch.dict(os.environ, {'LUMIPIN_INPROC_PS_WORKER': '0'}), \
                patch('photoshop_worker._shared.run', return_value='done') as isolated:
            self.assertEqual(run_photoshop_action('place_files', WINDOW, native, None, sources=paths), 'done')
            isolated.assert_called_once_with('place_files', WINDOW, None, sources=paths)
            isolated.reset_mock()
            native.valid.return_value = False
            with self.assertRaises(ValueError):
                run_photoshop_action('place_files', WINDOW, native, None, sources=paths)
            isolated.assert_not_called()

    def test_selected_paths_are_forwarded_and_invalid_payload_rejected(self):
        import photoshop_worker_host as host
        paths = ['C:/素材/图片.png']
        request = dict(version=1, id='files', action='place_files', window=vars(WINDOW), sources=paths)
        with patch.object(host, 'TargetWindow', return_value=Mock()), \
                patch('photoshop_actions.run_photoshop_action', return_value='placed') as run:
            result = self.serve(request)
            self.assertTrue(result[-1]['ok'])
            self.assertEqual(run.call_args.kwargs['sources'], tuple(paths))
        request['sources'] = ['relative.png']
        with patch.object(host, 'TargetWindow') as target:
            with self.assertRaises(ValueError):
                self.serve(request)
            target.assert_not_called()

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
        native.close.assert_called_once()

    def serve(self, request):
        import photoshop_worker_host as host
        source, output = io.BytesIO(), io.BytesIO()
        write_frame(source, encode_json(request))
        source.seek(0)
        host.serve(source, output)
        end = output.tell()
        output.seek(0)
        messages = []
        while output.tell() < end:
            messages.append(read_json(output, MAX_HEADER_BYTES))
        return messages[1:]  # 去掉握手帧

    def test_layer_conversion_actions_report_batch_results(self):
        import photoshop_actions as actions
        import photoshop_worker_host as host

        native = Mock()
        native.foreground.return_value = WINDOW.hwnd
        app = Mock()
        with patch.object(host, 'TargetWindow', return_value=native), \
                patch('win32com.client.GetActiveObject', return_value=app):
            cases = (
                ('convert_smart_object', actions.CONVERT_SMART_OBJECT_SCRIPT, (
                    ('converted:3', True, '3 个智能对象'),
                    ('already_smart', True, '已经是智能对象'),
                    ('no_selection', False, '选中要转换的图层'),
                    ('convert_failed', False, '已恢复转换前的状态'),
                )),
                ('rasterize_layers', actions.RASTERIZE_LAYERS_SCRIPT, (
                    ('rasterized:2', True, '已栅格化 2 个图层'),
                    ('nothing_to_rasterize', True, '没有需要栅格化的图层'),
                    ('no_selection', False, '选中要栅格化的图层'),
                    ('rasterize_failed', False, '已恢复操作前的状态'),
                )),
            )
            common = (
                ('no_document', False, '没有打开文档'),
                ('restore_failed', False, '未能恢复历史状态'),
            )
            for action, script, responses in cases:
                request = dict(version=1, id='convert', action=action, window=vars(WINDOW))
                for response, ok, message in responses + common:
                    with self.subTest(action=action, response=response):
                        app.DoJavaScript.reset_mock()
                        app.DoJavaScript.return_value = response
                        phase, result = self.serve(request)
                        self.assertEqual(phase['phase'], 'executing')
                        self.assertEqual(result['ok'], ok)
                        self.assertIn(message, result['message'])
                        app.DoJavaScript.assert_called_once_with(script)

    def test_smart_object_script_never_converts_multiple_layers_at_once(self):
        from photoshop_actions import CONVERT_SMART_OBJECT_SCRIPT

        node = shutil.which('node')
        if not node:
            self.skipTest('Node 未安装，跳过 ExtendScript 模拟执行')
        harness = r'''
const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(0, "utf8");
const stringIDToTypeID = value => value;
const LayerKind = { SMARTOBJECT: "smart" }, DialogModes = { NO: 0 };
const layers = {
    10: { id: 10, kind: "pixel", visible: false },
    20: { id: 20, kind: "smart", visible: true },
    30: { id: 30, kind: "pixel", visible: true },
    40: { id: 40, kind: "pixel", visible: true },
    50: { id: 50, kind: "smart", visible: true, hasUserMask: true },
    60: { id: 60, kind: "smart", visible: true, hasVectorMask: true },
};
let selected = [10, 20, 50, 60, 30], history = 0;
const conversions = [];
const doc = {
    get activeLayer() { return layers[selected[selected.length - 1]]; },
    suspendHistory(name, code) { history++; eval(code); },
};
const app = { documents: [doc], activeDocument: doc };
function ActionReference() {
    this.putIdentifier = (type, id) => { this.id = id; };
    this.putProperty = () => {};
    this.putEnumerated = () => {};
}
function ActionDescriptor() {
    this.putReference = (key, ref) => { this.id = ref.id; };
    this.putBoolean = () => {};
    this.putEnumerated = () => { this.add = true; };
}
function executeActionGet(ref) {
    if (ref.id !== undefined) {
        const layer = layers[ref.id];
        return {
            hasKey: key => key === "smartObject" ? layer.kind === "smart" : true,
            getBoolean: key => Boolean(layer[key]),
        };
    }
    return { hasKey: () => true, getList: () => ({
        count: selected.length, getReference: i => ({ getIdentifier: () => selected[i] }),
    }) };
}
function executeAction(event, desc) {
    if (event === "select") {
        selected = desc.add ? selected.concat(desc.id) : [desc.id];
        return;
    }
    assert.equal(event, "newPlacedLayer");
    assert.equal(selected.length, 1);
    const id = selected[0], result = id + 100;
    conversions.push(id);
    layers[result] = { id: result, kind: "smart", visible: true };
    delete layers[id];
    selected = [result];
}
assert.equal(eval(source), "converted:4");
assert.deepEqual(conversions, [10, 50, 60, 30]);
assert.deepEqual(selected, [110, 20, 150, 160, 130]);
assert.equal(layers[110].visible, false);
assert.equal(layers[40].kind, "pixel");
assert.equal(eval(source), "already_smart");
assert.equal(history, 1);
'''
        subprocess.run([node, '-e', harness], input=CONVERT_SMART_OBJECT_SCRIPT,
                       encoding='utf-8', check=True, timeout=10)

    def test_probe_is_read_only_and_reports_version(self):
        import photoshop_worker_host as host
        import pythoncom
        app = Mock(Version='25.0')
        native = Mock()
        request = dict(version=1, id='p', action='probe', window=vars(WINDOW))
        with patch.object(host, 'TargetWindow', return_value=native), patch('pythoncom.CoInitialize'), \
                patch('pythoncom.CoUninitialize') as release, patch('win32com.client.GetActiveObject', return_value=app):
            phase, result = self.serve(request)
        self.assertEqual(phase['phase'], 'executing')
        self.assertEqual((result['ok'], result['message']), (True, '25.0'))
        app.DoJavaScript.assert_not_called()
        release.assert_called_once()
        native.close.assert_called_once()
        error = pythoncom.com_error(-2147221021, 'Operation unavailable', None, None)
        with patch.object(host, 'TargetWindow', return_value=Mock()), patch('pythoncom.CoInitialize'), \
                patch('pythoncom.CoUninitialize'), patch('win32com.client.GetActiveObject', side_effect=error):
            _, result = self.serve(request)
        # 探测本身不改文档，失败时不附带“执行状态未确认”。
        self.assertEqual((result['ok'], result['message']), (False, 'Photoshop 暂时无法响应'))

    def test_export_forwards_parent_named_temporary(self):
        for action in ('export_png', 'save_layers_psd'):
            with self.subTest(action=action):
                self._check_export_temporary(action)

    def _check_export_temporary(self, action):
        import photoshop_worker_host as host
        token = 'c' * 32
        folder = Path(tempfile.gettempdir())

        def fake_run(action, window, native, cancel, progress=None, temporary_name=None, on_temporary=None):
            progress('selecting')
            on_temporary(folder / temporary_name)
            progress('executing')
            return 'exported'

        request = dict(version=1, id='e', action=action, window=vars(WINDOW), temporary=token)
        with patch.object(host, 'TargetWindow', return_value=Mock()), \
                patch('photoshop_actions.run_photoshop_action', side_effect=fake_run) as run:
            messages = self.serve(request)
        self.assertEqual(run.call_args.kwargs['temporary_name'], temporary_name(token, action))
        self.assertEqual([m.get('phase') or m['type'] for m in messages], ['selecting', 'temporary', 'executing', 'result'])
        self.assertEqual(messages[1]['path'], str(folder / temporary_name(token, action)))
        self.assertTrue(messages[3]['ok'])

    def test_malformed_temporary_token_is_rejected_before_touching_desktop(self):
        import photoshop_worker_host as host
        request = dict(version=1, id='e', action='export_png', window=vars(WINDOW), temporary='../evil')
        with patch.object(host, 'TargetWindow') as target:
            with self.assertRaisesRegex(ValueError, '请求无效'):
                self.serve(request)
        target.assert_not_called()

    def fake_dlls(self, open_result=77, bind_ok=True):
        user, kernel = Mock(), Mock()
        user.OpenDesktopW.return_value = open_result
        user.GetThreadDesktop.return_value = 55
        user.SetThreadDesktop.side_effect = [bind_ok, True]
        user.CloseDesktop.return_value = True
        kernel.GetCurrentThreadId.return_value = 9
        return user, kernel, (lambda name, **_: user if name == 'user32' else kernel)

    def test_target_window_restores_original_desktop_and_closes_handle(self):
        import photoshop_worker_host as host
        user, kernel, loader = self.fake_dlls()
        with patch.object(host.ctypes, 'WinDLL', side_effect=loader):
            native = host.TargetWindow()
            native.close()
            native.close()
        user.GetThreadDesktop.assert_called_once_with(9)
        self.assertEqual([c.args for c in user.SetThreadDesktop.call_args_list], [(77,), (55,)])
        user.CloseDesktop.assert_called_once_with(77)

    def test_target_window_closes_handle_when_binding_fails(self):
        import photoshop_worker_host as host
        user, _, loader = self.fake_dlls(bind_ok=False)
        with patch.object(host.ctypes, 'WinDLL', side_effect=loader):
            with self.assertRaisesRegex(RuntimeError, '无法连接当前桌面'):
                host.TargetWindow()
        user.CloseDesktop.assert_called_once_with(77)
        user, _, loader = self.fake_dlls(open_result=None)
        with patch.object(host.ctypes, 'WinDLL', side_effect=loader):
            with self.assertRaises(RuntimeError):
                host.TargetWindow()
        user.CloseDesktop.assert_not_called()

    def test_host_import_does_not_load_parent_supervisor(self):
        result = subprocess.run([sys.executable, '-B', '-c',
            "import photoshop_worker_host,sys; loaded=[k for k in ('photoshop_worker','worker_process','task_control') if k in sys.modules]; "
            "assert not loaded, loaded; assert not any(k=='PyQt5' or k.startswith('PyQt5.') for k in sys.modules)"],
            cwd=ROOT, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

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
