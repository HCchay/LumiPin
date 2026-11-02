"""索引通知驱动刷新：使用临时文件和隐藏 Qt 窗口，不注册系统热键。"""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import main
import tempfile
import unittest
from search_core.engine import FileSearchEngine
from search_core.live_index import LiveIndex


class LiveNotificationTests(unittest.TestCase):
    def test_callback_observes_committed_search_results_and_ignores_duplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);root=base/'assets';root.mkdir()
            engine=FileSearchEngine(base/'index.db',[root]);engine.rebuild_index_sync()
            seen=[]
            live=LiveIndex(engine,changed=lambda:seen.append([item.path for item in engine.search('event168')]))
            try:
                target=root/'event168.png';target.write_bytes(b'example')
                live.sync_paths([str(target)])
                self.assertEqual(seen,[[str(target)]])
                live.sync_paths([str(target)])
                self.assertEqual(len(seen),1)
                target.unlink();live.sync_paths([str(target)])
                self.assertEqual(seen,[[str(target)],[]])
                live.stop()
                target.write_bytes(b'after close');live.sync_paths([str(target)])
                self.assertEqual(len(seen),2)
            finally:live.stop()

import os
import time
from types import SimpleNamespace
from unittest.mock import patch
from PyQt5.QtCore import Qt,QObject,QEvent
from PyQt5.QtWidgets import QApplication,QWidget
from PyQt5.QtTest import QTest
from config_manager import ConfigManager
from search_service import validate_settings
from search_hub import SearchHub

APP=QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def wait_for(predicate,seconds=4):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        if predicate():return
        QTest.qWait(10)
    raise AssertionError('等待索引通知或窗口结果超时')


class IgnoreNativeActivation(QObject):
    def eventFilter(self, watched, event):
        # 隐藏测试窗口没有真实桌面焦点；只屏蔽 OS 激活噪声，保留显式隐藏/显示。
        return event.type()==QEvent.ActivationChange


class SearchNotificationFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name)
        self.root=self.base/'assets';self.root.mkdir()
        config=ConfigManager(self.base/'user')
        config.set('Search',validate_settings({'roots':[str(self.root)]}))
        self.controller=SimpleNamespace(config=config,dock=QWidget(),active_overlay=None,
            hud_toast=SimpleNamespace(show_toast=lambda *a,**k:None))
        self.controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
        self.hub=SearchHub(self.controller,start=False,legacy=self.base/'absent')
        self.window=self.hub.window;self.window.setAttribute(Qt.WA_DontShowOnScreen)
        self.activation=IgnoreNativeActivation(self.window)
        self.window.installEventFilter(self.activation)
        self.context=patch('search_service.FileAppPluginHost.query_opened_explorer_folders',return_value=[])
        self.context.start();self.addCleanup(self.context.stop)
        self.hub.service.configure(self.hub.service.settings)
        self.hub.service._config_future.result(5)
        wait_for(lambda:bool(self.hub.service.live.handles))
        QTest.qWait(30)

    def tearDown(self):
        self.hub.close()
        for pool in (self.hub.service._maintenance,self.hub.service._query_pool,self.hub.service._ocr_pool,
                     self.window._preview_pool,self.window._icon_pool):pool.shutdown(wait=True)
        self.window.close();self.controller.dock.close();APP.processEvents()
        self.tmp.cleanup()

    def paths(self):
        return [self.window.results.item(i).data(Qt.UserRole).path for i in range(self.window.results.count())]

    def test_create_rename_back_delete_updates_visible_results_without_polling(self):
        received=[]
        self.hub.service.resultsReady.connect(lambda *args:received.append(args))
        self.hub.show(initial='event168')
        wait_for(lambda:bool(received) and not self.window.debounce.isActive())
        self.assertFalse(self.hub.poll.isActive())
        target=self.root/'event168.txt';target.write_text('initial')
        wait_for(lambda:str(target) in self.paths())
        renamed=self.root/'event168-renamed.txt';target.rename(renamed)
        wait_for(lambda:str(renamed) in self.paths() and str(target) not in self.paths())
        renamed.rename(target)
        wait_for(lambda:str(target) in self.paths() and str(renamed) not in self.paths())
        target.unlink();wait_for(lambda:str(target) not in self.paths())
        self.window.hide();token=self.window.token
        target.write_text('hidden change')
        wait_for(lambda:bool(self.hub.service.engine.search('event168')))
        QTest.qWait(100);self.assertEqual(self.window.token,token)
        self.hub.show(initial='event168');wait_for(lambda:str(target) in self.paths())

    def test_failed_notification_falls_back_without_losing_committed_results(self):
        self.hub.show(initial='event168')
        wait_for(lambda:not self.window.debounce.isActive())
        def broken_consumer():raise RuntimeError('模拟通知接收失败')
        self.hub.service.live.changed=broken_consumer
        target=self.root/'event168.txt'
        with self.assertLogs('search_core.live_index',level='ERROR'):
            target.write_text('fallback')
            wait_for(lambda:self.hub.poll.isActive() and str(target) in self.paths())
        self.assertTrue(self.hub.service.engine.search('event168'))
        live=self.hub.service.live
        self.hub.close()
        live.notification_failed();QTest.qWait(30)
        self.assertFalse(self.hub.poll.isActive())

    def test_old_watcher_callbacks_are_ignored_after_reconfigure_and_close(self):
        service=self.hub.service;old=service.live
        other=self.base/'other';other.mkdir()
        service.configure(validate_settings({'roots':[str(other)]}))
        service._config_future.result(5)
        wait_for(lambda:service.live is not old and bool(service.live.handles))
        QTest.qWait(30)
        signals=[];service.indexChanged.connect(lambda:signals.append(1))
        old.changed();old.notification_failed();QTest.qWait(30)
        self.assertEqual(signals,[])
        self.assertFalse(self.hub.poll.isActive())
        current=service.live
        self.hub.close();current.changed();current.notification_failed();QTest.qWait(30)
        self.assertEqual(signals,[])
        self.assertFalse(self.hub.poll.isActive())
