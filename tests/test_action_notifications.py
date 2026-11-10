"""轮盘状态通知：隐藏 Qt 窗口，不安装鼠标钩子或发送桌面输入。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import os
import tempfile
import unittest
from types import SimpleNamespace
from PyQt5.QtCore import Qt, QPoint
from PyQt5.QtWidgets import QApplication, QWidget, QDialog
from PyQt5.QtTest import QTest
from action_context import WindowContext
from action_hub import ActionHub
from config_manager import ConfigManager

APP=QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)

class Native:
    def __init__(self):
        self.window=WindowContext(101, 12345, 'photoshop.exe', 'test')
        self.reads=0
    def snapshot(self):
        self.reads+=1
        return self.window

class ActionNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.controller=SimpleNamespace(config=ConfigManager(self.tmp.name), active_overlay=None,
            hud_toast=SimpleNamespace(show_toast=lambda *a,**k:None))
        self.native=Native()
        self.hub=ActionHub(self.controller,start=False,native=self.native)
        self.hub.panel.setAttribute(Qt.WA_DontShowOnScreen)
    def tearDown(self):
        self.hub.close()
        self.hub.worker._pool.shutdown(wait=True)
        self.hub._visibility_task._pool.shutdown(wait=True)
        self.hub.panel.deleteLater();APP.processEvents()
        self.tmp.cleanup()
    def test_visible_busy_and_overlay_state_follow_without_timer_poll(self):
        panel=self.hub.panel
        self.hub.show(point=QPoint(200,200));QTest.qWait(20)
        self.assertTrue(self.hub.mouse.panel_visible)
        panel.set_busy(True);QTest.qWait(20)
        self.assertFalse(self.hub.mouse.enabled)
        panel.set_busy(False);QTest.qWait(20)
        self.assertTrue(self.hub.mouse.enabled)
        panel.hide();QTest.qWait(20)
        self.assertFalse(self.hub.mouse.panel_visible)
        overlay=QWidget();overlay.setAttribute(Qt.WA_DontShowOnScreen)
        self.controller.active_overlay=overlay
        try:
            for _ in range(2):
                overlay.show();QTest.qWait(20)
                self.assertFalse(self.hub.mouse.enabled)
                overlay.hide();QTest.qWait(20)
                self.assertTrue(self.hub.mouse.enabled)
            self.assertFalse(self.hub.watch.isActive())
        finally:
            overlay.close();overlay.deleteLater()

    def test_foreground_a_b_a_and_idle_do_not_require_polling(self):
        from unittest.mock import patch
        api=FakeWinEvents()
        with patch('foreground_events.ctypes.WinDLL',return_value=api):
            self.assertTrue(self.hub.foreground.start())
        for number,exe in ((101,'photoshop.exe'),(202,'unity.exe'),(101,'photoshop.exe')):
            self.native.window=WindowContext(number,12345,exe,'test')
            api.notify(number);QTest.qWait(20)
            self.assertEqual(self.hub.source,self.native.window)
        self.native.window=WindowContext(303,os.getpid(),'python.exe','LumiPin')
        api.notify(303);QTest.qWait(20)
        self.assertEqual(self.hub.source.hwnd,101)
        reads=self.native.reads;QTest.qWait(350)
        self.assertEqual(self.native.reads,reads)
        self.assertFalse(self.hub.watch.isActive())
        self.hub.close();api.notify(202);QTest.qWait(20)
        self.assertEqual(self.native.reads,reads)
        self.assertEqual(api.removed,[api.handle])

    def start_hub(self,api,mode='0'):
        from unittest.mock import patch
        self.hub.close()
        self.hub.worker._pool.shutdown(wait=True)
        self.hub._visibility_task._pool.shutdown(wait=True)
        self.hub.panel.deleteLater();APP.processEvents()
        # 仅替换 OS 事件入口与鼠标钩子启动，防止测试拦截用户输入。
        with patch('foreground_events.ctypes.WinDLL',return_value=api), \
                patch('action_mouse.PanelMouseHook.start'), \
                patch.dict(os.environ,{'LUMIPIN_POLLING':mode}):
            self.hub=ActionHub(self.controller,start=True,native=self.native)
        self.hub.panel.setAttribute(Qt.WA_DontShowOnScreen)

    def test_failed_subscription_retains_context_tracking_and_closes_timer(self):
        api=FakeWinEvents(handle=0)
        with self.assertLogs('foreground_events',level='WARNING'):
            self.start_hub(api)
        self.assertTrue(self.hub.watch.isActive())
        self.native.window=WindowContext(202,12345,'unity.exe','test')
        QTest.qWait(200)
        self.assertEqual(self.hub.source,self.native.window)
        self.hub.close();self.hub.foreground.failed.emit();QTest.qWait(20)
        self.assertFalse(self.hub.watch.isActive())

    def test_normal_start_is_idle_and_explicit_polling_skips_subscription(self):
        api=FakeWinEvents();self.start_hub(api)
        self.assertIsNotNone(api.callback)
        self.assertFalse(self.hub.watch.isActive())
        QTest.qWait(30);reads=self.native.reads;QTest.qWait(350)
        self.assertEqual(self.native.reads,reads)
        api=FakeWinEvents();self.start_hub(api,mode='1')
        self.assertIsNone(api.callback)
        self.native.window=WindowContext(202,12345,'unity.exe','test')
        QTest.qWait(200)
        self.assertEqual(self.hub.source,self.native.window)
        self.assertTrue(self.hub.watch.isActive())

    def test_modal_open_close_repeatedly_disables_and_restores_mouse(self):
        dialog=QDialog();dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.setWindowModality(Qt.ApplicationModal)
        try:
            for _ in range(2):
                dialog.show();QTest.qWait(20)
                self.assertFalse(self.hub.mouse.enabled)
                dialog.reject();QTest.qWait(20)
                self.assertTrue(self.hub.mouse.enabled)
        finally:dialog.close();dialog.deleteLater()

    def test_selection_prewarm_is_scheduled_only_after_start(self):
        from unittest.mock import patch
        def prewarm_calls(single):
            return [c.args for c in single.call_args_list if c.args and c.args[-1]==self.hub._prewarm_selection]
        self.hub.close()
        self.hub.worker._pool.shutdown(wait=True)
        self.hub._visibility_task._pool.shutdown(wait=True)
        self.hub.panel.deleteLater();APP.processEvents()
        # 未启动（start=False）时不预加载。
        with patch('action_hub.QTimer.singleShot') as single:
            self.hub=ActionHub(self.controller,start=False,native=self.native)
        self.hub.panel.setAttribute(Qt.WA_DontShowOnScreen)
        self.assertEqual(prewarm_calls(single),[])
        # 正常启动时，2 秒后在后台预加载一次。
        with patch('action_hub.QTimer.singleShot') as single:
            self.start_hub(FakeWinEvents())
        self.assertEqual(prewarm_calls(single),[(2000,self.hub._prewarm_selection)])

class NativeFunction:
    def __init__(self,call):self.call=call
    def __call__(self,*args):return self.call(*args)

class FakeWinEvents:
    def __init__(self,handle=0x123456789):
        self.handle=handle;self.callback=None;self.removed=[]
        self.SetWinEventHook=NativeFunction(self.install)
        self.UnhookWinEvent=NativeFunction(self.remove)
    def install(self,first,last,module,callback,pid,tid,flags):
        assert first==last==3
        self.callback=callback
        return self.handle
    def remove(self,handle):
        self.removed.append(handle)
        return True
    def notify(self,hwnd):
        self.callback(self.handle,3,hwnd,0,0,0,0)

class ForegroundEventsCleanupTests(unittest.TestCase):
    def start_events(self,api):
        from unittest.mock import patch
        from foreground_events import ForegroundEvents
        events=ForegroundEvents()
        with patch('foreground_events.ctypes.WinDLL',return_value=api):
            self.assertTrue(events.start())
        return events

    def test_destroyed_without_close_still_unhooks(self):
        from PyQt5 import sip
        api=FakeWinEvents()
        events=self.start_events(api)
        sip.delete(events)
        self.assertEqual(api.removed,[api.handle])

    def test_close_from_other_thread_retains_callback_instead_of_unhooking(self):
        import threading
        import foreground_events
        api=FakeWinEvents()
        events=self.start_events(api)
        retained=len(foreground_events._retained_callbacks)
        with self.assertLogs('foreground_events',level='WARNING'):
            worker=threading.Thread(target=events.close);worker.start();worker.join()
        # 非订阅线程不调用 UnhookWinEvent，改为保留回调并停用通知。
        self.assertEqual(api.removed,[])
        self.assertEqual(len(foreground_events._retained_callbacks),retained+1)
        received=[]
        events.changed.connect(lambda:received.append(1))
        api.notify(101);APP.processEvents()
        self.assertEqual(received,[])
        events.close()
        self.assertEqual(api.removed,[])
