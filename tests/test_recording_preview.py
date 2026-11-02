"""解码邮箱的取消、合并及资源释放行为，不操作真实桌面。"""
import sys
import threading
import time
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from recording_preview import RecordingDecoder
from task_control import check_cancelled

APP=QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


class PreviewMailboxTests(unittest.TestCase):
    def test_scrub_requests_coalesce_and_old_recording_releases_after_read(self):
        decoder=RecordingDecoder()
        gate,entered,released=threading.Event(),threading.Event(),threading.Event()
        outputs,executed=[],[]
        decoder.ready.connect(outputs.append)
        class Resource:
            def close(self):
                self.was_after_read=gate.is_set()
                released.set()
        resource=Resource()
        def slow(cancel):
            entered.set()
            gate.wait(3)
            check_cancelled(cancel)
            return 'old'
        try:
            decoder.request('frame','old',slow)
            self.assertTrue(entered.wait(1))
            for value in range(100):
                decoder.request('frame',value,lambda cancel,v=value:(executed.append(v),v)[1])
            decoder.retire(resource)
            self.assertFalse(released.is_set())
            gate.set()
            self.assertTrue(decoder.wait(3))
            QTest.qWait(20)
            self.assertEqual(executed,[99])
            self.assertEqual(outputs,[('frame',99,99,None)])
            self.assertTrue(resource.was_after_read)
        finally:
            gate.set();decoder.close();decoder.wait(3)

    def test_close_returns_without_waiting_and_suppresses_late_result(self):
        decoder=RecordingDecoder()
        gate,entered=threading.Event(),threading.Event()
        outputs=[]
        decoder.ready.connect(outputs.append)
        def slow(cancel):
            entered.set();gate.wait(3)
            return 'late'
        try:
            decoder.request('strip',1,slow)
            self.assertTrue(entered.wait(1))
            began=time.monotonic();decoder.close()
            self.assertLess(time.monotonic()-began,.1)
            gate.set();self.assertTrue(decoder.wait(3));QTest.qWait(20)
            self.assertEqual(outputs,[])
        finally:
            gate.set();decoder.close();decoder.wait(3)
