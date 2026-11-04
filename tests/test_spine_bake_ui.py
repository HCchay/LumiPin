"""纯离屏 Qt 验证；不注册真实钩子、不操作用户窗口或启动真实 Spine。"""
import os
os.environ['QT_QPA_PLATFORM']='offscreen'
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import main
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from PyQt5.QtCore import Qt,QRect
from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QFontDatabase
from PyQt5.QtTest import QTest,QSignalSpy
from config_manager import ConfigManager
from spine_bake import BakeBatchResult,BakeFileResult
from spine_bake_dialog import SpineBakeDialog
from action_context import WindowContext

APP=QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)
for font_name in ('msyh.ttc','msyhbd.ttc','segoeui.ttf'):
    font=Path(os.environ.get('SystemRoot','C:/Windows'))/'Fonts'/font_name
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font))


def wait(check):
    deadline=time.monotonic()+5
    while not check() and time.monotonic()<deadline:
        QTest.qWait(10)
    assert check(),'烘焙界面任务未按时结束'


class BakeDialogTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='LumiBakeUI-')
        self.root=Path(self.temp.name)
        self.config=ConfigManager(self.root/'userdata')
        self.dialog=SpineBakeDialog(self.config)
        self.dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.gate=threading.Event()

    def tearDown(self):
        self.gate.set()
        self.dialog.job.cancel()
        if self.dialog.job.future:
            self.dialog.job.future.result(timeout=5)
        APP.processEvents()
        self.dialog.job.close()
        self.dialog.hide()
        self.dialog.deleteLater()
        APP.processEvents()
        self.temp.cleanup()

    def source(self,name='中文 空格.spine'):
        path=self.root/name
        path.touch()
        return str(path)

    def test_simple_defaults_and_advanced_settings(self):
        dialog=self.dialog
        self.assertEqual(dialog.title,'Spine 烘焙')
        self.assertEqual(dialog.timeout.value(),1800)
        self.assertEqual(dialog.fps.value(),60)
        self.assertEqual(dialog.target.currentData(),'3.8')
        self.assertEqual(dialog.quality.currentData(),'balanced')
        self.assertTrue(dialog.advanced.isHidden())
        self.assertFalse(dialog.start_btn.isEnabled())
        self.assertTrue(dialog.add_btn.isEnabled())
        self.assertFalse(dialog.job.busy)
        dialog.advanced_toggle.setChecked(True)
        self.assertFalse(dialog.advanced.isHidden())

    def test_advanced_notes_follow_bundled_engine_and_node(self):
        # 源码版：说明文字指向本机已安装的引擎与 Node.js。
        self.assertIn('已安装',self.dialog.engine.placeholderText())
        self.assertIn('本机 Node.js',self.dialog.node.placeholderText())
        self.assertNotIn('随包',self.dialog.environment_note.text())
        engine=self.root/'随包 引擎'
        (engine/'runtime').mkdir(parents=True)
        (engine/'runtime'/'node.exe').write_bytes(b'x')
        dialog=None
        try:
            with patch('app_paths.bundled_spine_bake',return_value=engine):
                dialog=SpineBakeDialog(self.config)
            self.assertEqual(dialog.engine.placeholderText(),'自动使用随包的 SpineBake 引擎')
            self.assertEqual(dialog.node.placeholderText(),'自动使用随包的 Node.js')
            self.assertIn('已随包附带',dialog.environment_note.text())
            self.assertIn('Spine.com',dialog.environment_note.text())
        finally:
            if dialog:
                dialog.job.close()
                dialog.deleteLater()
                APP.processEvents()

    def test_add_files_without_explorer_selection_and_skip_other_formats(self):
        source=self.source()
        unsupported=self.source('not-a-project.png')
        with patch('spine_bake_dialog.QFileDialog.getOpenFileNames',return_value=([source,unsupported,source],'')):
            self.dialog._add_files()
        self.assertEqual(self.dialog.paths,(source,))
        self.assertEqual(self.dialog.skipped,(unsupported,))
        self.assertTrue(self.dialog.start_btn.isEnabled())

    def test_busy_repeat_click_hide_cancel_restore_and_parameter_snapshot(self):
        source=self.source()
        dialog=self.dialog
        dialog.set_files([source])
        original=self.config.get('Actions')
        captured=[]
        def work(paths,options,directory,cancel,progress):
            captured.append((paths,options,directory))
            progress(dict(index=0,message='物理采样 · 2/8 帧',fraction=0))
            while not self.gate.wait(.02) and not cancel.is_set():
                pass
            return BakeBatchResult((BakeFileResult(source,'cancelled',error='已停止'),),'request.json')
        with patch('spine_bake_dialog.run_bake_batch',side_effect=work) as backend:
            dialog._start()
            dialog._start()
            wait(lambda:bool(captured))
            dialog.reject()
            self.assertFalse(dialog.isVisible())
            self.assertTrue(dialog.job.busy)
            self.assertFalse(dialog.set_files([self.source('other.spine')]))
            dialog.job.cancel()
            wait(lambda:not dialog.job.busy)
            self.assertEqual(backend.call_count,1)
        self.assertEqual(captured[0][0],(source,))
        self.assertEqual(captured[0][1].timeout,1800)
        self.assertEqual(self.config.get('Actions'),original)
        dialog.show()
        self.assertIn('取消',dialog.status.text())
        self.assertIsNotNone(dialog.job.result)

    def test_unconfirmed_batch_does_not_auto_hide_or_emit_success(self):
        source=self.source()
        dialog=self.dialog
        dialog.set_files([source])
        dialog.show()
        spy=QSignalSpy(dialog.batchSucceeded)
        item=BakeFileResult(source,'success',str(self.root/'out/spine/result.spine'),str(self.root/'out'),str(self.root/'out/report.json'))
        dialog.job.result=BakeBatchResult((item,),'request.json','控制器终态未确认')
        dialog._refresh()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(spy),0)
        self.assertIn('未确认',dialog.status.text())
        with patch('conversion_dialog.QDesktopServices.openUrl') as opened:
            dialog._open_output()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()),self.root/'out')

    def test_cleanup_completion_restores_start_without_replacing_results(self):
        source=self.source()
        dialog=self.dialog
        dialog.set_files([source])
        result=BakeBatchResult((BakeFileResult(source,'failed',error='未确认'),),'record',
                               '后台进程停止未确认',True)
        dialog.job.result=result
        with patch('spine_bake_dialog.has_pending_cleanup',return_value=True) as pending:
            dialog._refresh()
            self.assertFalse(dialog.start_btn.isEnabled())
            self.assertTrue(dialog._cleanup_poll.isActive())
            pending.return_value=False
            wait(lambda:dialog.start_btn.isEnabled())
            self.assertFalse(dialog._cleanup_poll.isActive())
            self.assertIs(dialog.job.result,result)
            self.assertEqual(dialog.paths,(source,))
            # 重开也立即刷新，不必等待下一次轮询；不启动新批次。
            pending.return_value=True
            dialog._refresh()
            pending.return_value=False
            dialog.set_files([source])
            dialog.show()
            self.assertTrue(dialog.start_btn.isEnabled())
            self.assertIsNone(dialog.job.future)
            self.assertIs(dialog.job.result,result)

    def test_confirmed_success_hides_once_and_reopening_keeps_result(self):
        source=self.source()
        dialog=self.dialog
        dialog.set_files([source])
        dialog.show()
        spy=QSignalSpy(dialog.batchSucceeded)
        item=BakeFileResult(source,'success',str(self.root/'out/spine/result.spine'),str(self.root/'out'),str(self.root/'out/report.json'))
        dialog.job.result=BakeBatchResult((item,),'request.json')
        dialog._refresh()
        self.assertFalse(dialog.isVisible())
        self.assertEqual(len(spy),1)
        dialog.set_files([source])
        dialog.show()
        dialog._refresh()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(spy),1)

    def test_small_offscreen_work_area_keeps_main_controls_available(self):
        import ui_theme
        previous=ui_theme._scale_cache
        dialog=None
        try:
            ui_theme._scale_cache=1.5
            dialog=SpineBakeDialog(self.config)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            dialog.advanced_toggle.setChecked(True)
            dialog.resize(800,560)
            dialog.show()
            APP.processEvents()
            for widget in (dialog.start_btn,dialog.cancel_btn,dialog.add_btn,dialog.output_browse):
                rect=QRect(widget.mapTo(dialog,widget.rect().topLeft()),widget.size())
                self.assertTrue(dialog.rect().contains(rect),widget.text())
            self.assertGreater(dialog.scroll.verticalScrollBar().maximum(),0)
        finally:
            ui_theme._scale_cache=previous
            if dialog:
                dialog.job.close()
                dialog.hide()
                dialog.deleteLater()


class BakeWheelTests(unittest.TestCase):
    def setUp(self):
        import test_action_panel
        self.fixture=test_action_panel.PanelTests()
        self.fixture.setUp()
        self.fixture.native.window=WindowContext(101,12345,'explorer.exe','临时样本')

    def tearDown(self):
        self.fixture.tearDown()

    def test_empty_selection_hides_spine_actions_and_does_not_open_queue(self):
        f=self.fixture
        f.native.selected_files=lambda window,cancel: []
        f.show()
        wait(lambda:not f.hub._visibility_task.busy)
        items=f.hub.panel.wheel.items
        self.assertNotIn('explorer.spine_bake',[item.id for item in items])
        self.assertNotIn('explorer.spine_export',[item.id for item in items])
        self.assertEqual(f.hub.panel.wheel.pages,1)
        snapshot=f.config.get('Actions') if hasattr(f,'config') else f.controller.config.get('Actions')
        f.hub.run('explorer.spine_bake')
        self.assertNotIn('bake',f.hub._conversion_dialogs)
        self.assertFalse(f.hub.panel.busy)
        self.assertEqual(f.controller.config.get('Actions'),snapshot)

    def test_selected_spine_shows_actions_and_populates_queue_across_pages(self):
        f=self.fixture
        source=Path(f.tmp.name)/'角色.SPINE'
        source.touch()
        f.native.selected_files=lambda window,cancel: [str(source)]
        f.show()
        wait(lambda:not f.hub._visibility_task.busy)
        items=f.hub.panel.wheel.items
        self.assertIn('explorer.spine_bake',[item.id for item in items])
        self.assertIn('explorer.spine_export',[item.id for item in items])
        self.assertEqual(f.hub.panel.wheel.pages, (len(items)+15)//16)
        self.assertIn('reference.board', [item.id for item in items])
        f.hub.run('explorer.spine_bake')
        wait(lambda:'bake' in f.hub._conversion_dialogs)
        dialog=f.hub._conversion_dialogs['bake']
        self.assertEqual(dialog.paths,(str(source),))
        self.assertTrue(dialog.add_btn.isEnabled())
        dialog.reject()
        f.native.selected_files=lambda window,cancel: []
        f.show()
        wait(lambda:not f.hub._visibility_task.busy)
        self.assertNotIn('explorer.spine_bake',[a.id for a in f.hub.panel.wheel.items])
        self.assertNotIn('explorer.spine_export',[a.id for a in f.hub.panel.wheel.items])

    def test_busy_bake_reopens_without_reading_new_selection(self):
        f=self.fixture
        source=Path(f.tmp.name)/'queue.spine'
        source.touch()
        f.native.selected_files=lambda window,cancel: [str(source)]
        f.show()
        f.hub.show_conversion('bake',[str(source)])
        dialog=f.hub._conversion_dialogs['bake']
        gate=threading.Event()
        def work(paths,options,directory,cancel,progress):
            while not gate.wait(.02) and not cancel.is_set():
                pass
            return BakeBatchResult((BakeFileResult(str(source),'cancelled'),),'request.json')
        try:
            with patch('spine_bake_dialog.run_bake_batch',side_effect=work) as backend:
                dialog._start()
                dialog.reject()
                f.show()
                wait(lambda:not f.hub._visibility_task.busy)
                with patch.object(f.hub.selection,'start') as capture:
                    f.hub.run('explorer.spine_bake')
                    capture.assert_not_called()
                self.assertIs(f.hub._conversion_dialogs['bake'],dialog)
                self.assertTrue(dialog.job.busy)
                self.assertFalse(f.hub.prepare_quit())
                self.assertEqual(dialog.paths,(str(source),))
                gate.set()
                wait(lambda:not dialog.job.busy)
                self.assertEqual(backend.call_count,1)
        finally:
            gate.set()

    def test_cli_commands_distinguish_baking_from_atlas_export(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        actions=Mock()
        host=SimpleNamespace(actions=actions)
        main.LumiPinController.execute_command(host,'spine-bake')
        actions.show_conversion.assert_called_with('bake')
        main.LumiPinController.execute_command(host,'spine-export')
        actions.show_conversion.assert_called_with('spine')

    def test_tools_search_exposes_the_bake_command(self):
        from search_service import SearchService
        f=self.fixture
        service=SearchService(f.controller.config,legacy=Path(f.tmp.name)/'missing',start=False)
        items=[]
        service.resultsReady.connect(lambda token,results:items.extend(results))
        try:
            service._search(1,'Spine 烘焙',False,False,scope='tools')
            self.assertEqual([item.extra_data for item in items],['spine-bake'])
        finally:
            service.close()
            service._maintenance.shutdown(wait=True)


if __name__=='__main__':
    unittest.main()
