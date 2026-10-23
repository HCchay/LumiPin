"""只用临时 Python shim 检查进程树，不操作真实 Spine 或桌面。"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import video_gif
from task_control import TaskCancelled


def active(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return False
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return kernel.WaitForSingleObject(handle, 0) == 258
    finally:
        kernel.CloseHandle(handle)


@unittest.skipUnless(os.name == 'nt', '本轮验证 Windows Job')
class ProcessTreeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='gif-tree-')
        self.root = Path(self.temp.name)
        self.marker, self.pidfile = self.root/'marker', self.root/'pid'
        self.unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'],
                                          stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)

    def tearDown(self):
        self.unrelated.kill()
        self.unrelated.wait(timeout=5)
        if self.pidfile.exists():
            pid = int(self.pidfile.read_text())
            if active(pid):
                subprocess.run([str(Path(os.environ['SystemRoot'])/'System32/taskkill.exe'),'/PID',str(pid),'/F'],
                               stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW,timeout=5,check=False)
        self.temp.cleanup()

    def command(self, natural_exit=False):
        child = self.root/'child.py'
        child.write_text('import os,pathlib,sys,time\n'
                         'pathlib.Path(sys.argv[2]).write_text(str(os.getpid()))\n'
                         'p=pathlib.Path(sys.argv[1]);end=time.monotonic()+15;n=0\n'
                         'while time.monotonic()<end:\n n+=1\n p.write_text(str(n))\n time.sleep(.02)\n')
        wrapper = self.root/'wrapper.py'
        wrapper.write_text('import pathlib,subprocess,sys,time\n'
                           'subprocess.Popen([sys.executable,sys.argv[1],sys.argv[2],sys.argv[3]],'
                           'stdout=sys.stdout,stderr=sys.stderr,creationflags=subprocess.CREATE_NO_WINDOW)\n'
                           'deadline=time.monotonic()+4\n'
                           'while not pathlib.Path(sys.argv[3]).exists() and time.monotonic()<deadline:time.sleep(.01)\n'
                           + ('' if natural_exit else 'time.sleep(30)\n'))
        return [sys.executable,str(wrapper),str(child),str(self.marker),str(self.pidfile)]

    def assert_stopped(self):
        self.assertTrue(self.pidfile.exists(), '孙进程必须实际启动过')
        pid = int(self.pidfile.read_text())
        deadline = time.monotonic()+2
        while active(pid) and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertFalse(active(pid), '孙进程仍在运行')
        self.assertIsNone(self.unrelated.poll(), '不能终止无关进程')

    def test_cancel_stops_grandchild_with_inherited_pipes(self):
        cancel = threading.Event()
        def progress(_):
            if self.marker.exists():
                cancel.set()
        started = time.monotonic()
        with self.assertRaises(TaskCancelled):
            video_gif.run_process(self.command(),cancel,5,progress)
        self.assertLess(time.monotonic()-started,3)
        self.assert_stopped()

    def test_timeout_stops_grandchild_with_inherited_pipes(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            video_gif.run_process(self.command(),threading.Event(),1)
        self.assertLess(time.monotonic()-started,3)
        self.assert_stopped()

    def test_natural_wrapper_exit_reclaims_grandchild(self):
        started = time.monotonic()
        code, _, _ = video_gif.run_process(self.command(natural_exit=True),None,5)
        self.assertEqual(code,0)
        self.assertLess(time.monotonic()-started,3)
        self.assert_stopped()

    def test_job_initialization_failure_closes_suspended_process(self):
        processes=[]
        actual=subprocess.Popen
        def launch(*args,**kwargs):
            process=actual(*args,**kwargs)
            processes.append(process)
            return process
        with patch('video_gif.subprocess.Popen',side_effect=launch), \
                patch('spine_export._WindowsJob',side_effect=OSError('fixture job init failed')):
            with self.assertRaisesRegex(OSError,'fixture job init failed'):
                video_gif.run_process(self.command(),None,5)
        self.assertEqual(len(processes),1)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0].stdout.closed and processes[0].stderr.closed)
        self.assertFalse(self.pidfile.exists(),'挂起状态下不得启动孙进程')


if __name__=='__main__':
    unittest.main(verbosity=2)
