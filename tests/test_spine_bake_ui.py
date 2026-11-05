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
import zlib
from collections import Counter
from unittest.mock import patch
from PyQt5.QtCore import Qt,QRect
from PyQt5.QtWidgets import QApplication,QHeaderView
from PyQt5.QtGui import QFontDatabase
from PyQt5.QtTest import QTest,QSignalSpy
from config_manager import ConfigManager
from spine_bake import BakeBatchResult,BakeFileResult
from spine_bake_dialog import SpineBakeDialog,PROJECT_REMINDERS
from spine_keyopt import KeyoptFileResult,KeyoptBatchResult,SpineBatchResult,OUTPUT_FOLDER
from action_context import WindowContext
from ui_theme import S

# 最小的 Spine 3.8 导出 JSON：只用于界面识别，不做真实精简。
SPINE_JSON='{"skeleton": {"hash": "x", "spine": "3.8.99"}, "bones": []}'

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

    def data(self,name,text=None):
        """写入导出数据文件：skel 只需存在；json 需要写入骨架内容才会被识别。"""
        path=self.root/name
        if text is None:
            path.write_bytes(b'\x00skel')
        else:
            path.write_text(text,encoding='utf-8')
        return str(path)

    def project38(self,name='宠物 抽奖.spine',version='3.8.99'):
        """写入只够识别保存版本的 .spine：raw deflate 压缩、解压后开头带版本号（不是能打开的真实工程）。"""
        path=self.root/name
        packer=zlib.compressobj(9,zlib.DEFLATED,-15)
        path.write_bytes(packer.compress(b'\x00\x00'+version.encode('ascii')+b'\x00'*64)+packer.flush())
        return str(path)

    def test_simple_defaults_and_advanced_settings(self):
        dialog=self.dialog
        self.assertEqual(dialog.title,'Spine 烘焙 / 精简')
        self.assertEqual(dialog.start_btn.text(),'开始处理')
        self.assertEqual(dialog.add_btn.text(),'添加文件')
        self.assertEqual(dialog.timeout.value(),1800)
        self.assertEqual(dialog.fps.value(),60)
        self.assertEqual(dialog.target.currentData(),'3.8')
        self.assertEqual(dialog.quality.currentData(),'balanced')
        self.assertTrue(dialog.advanced.isHidden())
        self.assertFalse(dialog.start_btn.isEnabled())
        self.assertTrue(dialog.add_btn.isEnabled())
        self.assertFalse(dialog.job.busy)
        # 空队列时烘焙设置与命令行设置都保持可用，便于先选好参数再添加文件。
        for widget in (*dialog._cli_widgets(),*dialog._bake_only_widgets()):
            self.assertTrue(widget.isEnabled())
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

    def test_mixed_queue_lists_method_column_and_skips_unsupported(self):
        dialog=self.dialog
        project=self.source('英雄.spine')
        skel=self.data('英雄.skel.bytes')
        plain=self.data('配置.json','{"name": "不是骨架"}')
        skeleton=self.data('怪物.json',SPINE_JSON)
        picture=self.source('贴图.png')
        self.assertTrue(dialog.set_files([project,skel,plain,skeleton,picture,skel]))
        self.assertEqual(dialog.paths,(project,skel,skeleton))
        self.assertEqual(dialog.skipped,(plain,picture))
        table=dialog.table
        self.assertEqual([table.horizontalHeaderItem(column).text() for column in range(table.columnCount())],
                         ['源文件','方式','状态','输出'])
        self.assertEqual([table.item(row,0).text() for row in range(3)],['英雄.spine','英雄.skel.bytes','怪物.json'])
        self.assertEqual([table.item(row,1).text() for row in range(3)],['烘焙 + 精简','仅精简','仅精简'])
        self.assertEqual([table.item(row,2).text() for row in range(3)],['待处理']*3)
        self.assertEqual([table.item(row,3).text() for row in range(3)],['—']*3)
        self.assertEqual(dialog.selection_label.text(),'已选 3 个 Spine 文件 · 已跳过 2 项非支持文件/文件夹')
        for widget in dialog._bake_only_widgets():
            self.assertTrue(widget.isEnabled())
        self.assertTrue(dialog.start_btn.isEnabled())

    def test_data_only_queue_greys_bake_settings_and_skips_cleanup_gate(self):
        dialog=self.dialog
        skel=self.data('角色.skel')
        folder=self.root/OUTPUT_FOLDER
        done=KeyoptBatchResult((KeyoptFileResult(skel,'success',str(folder/'角色.skel'),str(folder),
                                                 keys_before=10,keys_after=4),))
        with patch('spine_bake_dialog.has_pending_cleanup',return_value=True), \
                patch('spine_keyopt.run_keyopt_batch',return_value=done) as keyopt:
            dialog.set_files([skel])
            self.assertEqual(dialog.table.item(0,1).text(),'仅精简')
            for widget in dialog._bake_only_widgets():
                self.assertFalse(widget.isEnabled())
            # 只有 skel / json 时用不到 Spine 命令行：高级设置（Spine CLI、单工程超时）一起变灰。
            for widget in dialog._cli_widgets():
                self.assertFalse(widget.isEnabled())
            for widget in (dialog.quality,dialog.output,dialog.output_browse,dialog.add_btn,dialog.clear_btn,
                           dialog.start_btn):
                self.assertTrue(widget.isEnabled())
            self.assertFalse(dialog._cleanup_poll.isActive())
            self.assertIn('.spine',dialog.target.toolTip())
            # 只有精简项时不用等待上一批烘焙进程清理，可以直接开始。
            dialog._start()
            wait(lambda:not dialog.job.busy)
            keyopt.assert_called_once()
            self.assertEqual(dialog.table.item(0,2).text(),'成功')
            # 加入 .spine 后烘焙设置恢复可用，同时重新受清理门控约束。
            dialog.set_files([skel,self.source()])
            for widget in dialog._bake_only_widgets():
                self.assertTrue(widget.isEnabled())
            for widget in dialog._cli_widgets():
                self.assertTrue(widget.isEnabled())
            self.assertFalse(dialog.start_btn.isEnabled())
            self.assertTrue(dialog._cleanup_poll.isActive())
        dialog._cleanup_poll.stop()

    def test_default_layout_fits_keyopt_summary_hint_and_placeholder(self):
        dialog=self.dialog
        header=dialog.table.horizontalHeader()
        self.assertEqual([header.sectionResizeMode(column) for column in range(4)],
                         [QHeaderView.Interactive]*3+[QHeaderView.Stretch])
        lines=dialog.hint.text().split('\n')
        self.assertEqual(len(lines),4)
        self.assertTrue(lines[0].startswith('.spine（3.8）：精简工程'))
        self.assertIn('_精简.spine',lines[0])
        self.assertTrue(lines[1].startswith('.spine（其他版本）：烘焙 + 精简'))
        self.assertTrue(lines[2].startswith('.skel / .json：仅精简'))
        self.assertIn(OUTPUT_FOLDER,lines[2])
        self.assertIn('原文件不改写',lines[3])
        self.assertIn('后台',lines[3])
        self.assertIn(OUTPUT_FOLDER,dialog.output.placeholderText())
        dialog.set_files([self.source(),self.data('角色.skel')])
        dialog.show()
        APP.processEvents()
        # 默认尺寸下：精简摘要、四行说明和输出位置占位文字都能完整显示，不截断、不折行。
        summary='帧 1200→300 · 200→50.0 KB · 0.46 px'
        self.assertLessEqual(dialog.table.fontMetrics().horizontalAdvance(summary)+S(12),dialog.table.columnWidth(3))
        self.assertGreaterEqual(dialog.table.columnWidth(1),
                                dialog.table.fontMetrics().horizontalAdvance('烘焙 + 精简')+S(12))
        for line in lines:
            self.assertLessEqual(dialog.hint.fontMetrics().horizontalAdvance(line),dialog.hint.width(),line)
        self.assertLessEqual(dialog.output.fontMetrics().horizontalAdvance(dialog.output.placeholderText())+S(20),
                             dialog.output.width())

    def test_bake_only_labels_visibly_grey_out_without_spine(self):
        dialog=self.dialog
        dialog.show()

        def contrast(widget):
            # 以控件区域内最常见的颜色为背景，取与背景差异最大的像素：文字变灰后反差应明显变小（深浅主题通用）。
            APP.processEvents()
            image=dialog.grab().toImage()
            rect=QRect(widget.mapTo(dialog,widget.rect().topLeft()),widget.size())
            pixels=[image.pixelColor(x,y).getRgb()[:3] for x in range(rect.left(),rect.right()+1)
                    for y in range(rect.top(),rect.bottom()+1)]
            background=Counter(pixels).most_common(1)[0][0]
            return max(sum(abs(a-b) for a,b in zip(pixel,background)) for pixel in pixels)

        dialog.set_files([self.source()])
        enabled=[contrast(widget) for widget in (dialog.target_label,dialog.fps_label,dialog.advanced_toggle)]
        dialog.set_files([self.data('角色.skel')])
        disabled=[contrast(widget) for widget in (dialog.target_label,dialog.fps_label,dialog.advanced_toggle)]
        for name,before,after in zip(('目标版本','帧率','高级设置'),enabled,disabled):
            self.assertLess(after,before*0.8,name)
        # 质量对精简同样生效，不应变灰。
        self.assertTrue(dialog.quality.isEnabled())

    def test_keyopt_rows_show_frames_size_deviation_and_open_output(self):
        dialog=self.dialog
        project=self.source()
        skel=self.data('角色.skel')
        dialog.set_files([project,skel])
        dialog.show()
        spy=QSignalSpy(dialog.batchSucceeded)
        folder=self.root/OUTPUT_FOLDER
        bake=BakeFileResult(project,'success',str(self.root/'out/spine/result.spine'),str(self.root/'out'),
                            str(self.root/'out/report.json'))
        keyopt=KeyoptFileResult(skel,'success',str(folder/'角色.skel'),str(folder),keys_before=1200,keys_after=300,
                                size_before=204800,size_after=51200,max_world_px=0.4567,max_color=1.5,
                                warnings=('3 条曲线已改为线性',))
        dialog.job.result=SpineBatchResult((bake,keyopt),'request.json')
        dialog._refresh()
        # 含精简项时全部成功也不自动收起，方便查看帧数与偏差。
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(spy),0)
        table=dialog.table
        self.assertEqual(table.item(0,2).text(),'成功')
        self.assertEqual(table.item(1,2).text(),'成功（有提示）')
        self.assertEqual(table.item(1,3).text(),'帧 1200→300 · 200→50.0 KB · 0.46 px')
        tip=table.item(1,3).toolTip()
        for text in (str(folder/'角色.skel'),'1200 → 300（减少 75.0%）','200 KB → 50.0 KB','0.457 px','1.50/255',
                     '3 条曲线已改为线性'):
            self.assertIn(text,tip)
        self.assertIn('成功 2',dialog.status.text())
        self.assertTrue(dialog.open_btn.isEnabled())
        with patch('conversion_dialog.QDesktopServices.openUrl') as opened:
            table.selectRow(1)
            self.assertFalse(dialog.detail.isHidden())
            self.assertIn('提示',dialog.detail.text())
            self.assertIn('3 条曲线已改为线性',dialog.detail.text())
            dialog._open_output()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()),folder)
            table.selectRow(0)
            self.assertTrue(dialog.detail.isHidden())
            dialog._open_output()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()),self.root/'out')

    def test_failed_keyopt_row_shows_reason(self):
        dialog=self.dialog
        skel=self.data('新版.skel')
        dialog.set_files([skel])
        dialog.show()
        reason='仅支持 Spine 3.8 导出文件（检测到 4.2）'
        dialog.job.result=SpineBatchResult((KeyoptFileResult(skel,'failed',error=reason),))
        dialog._refresh()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.table.item(0,2).text(),'失败')
        self.assertEqual(dialog.table.item(0,3).text(),'—')
        self.assertFalse(dialog.open_btn.isEnabled())
        self.assertIn('失败 1',dialog.status.text())
        dialog.table.selectRow(0)
        self.assertFalse(dialog.detail.isHidden())
        self.assertEqual(dialog.detail.text(),reason)

    def test_keyopt_success_stays_open_and_summarises_only_in_background(self):
        dialog=self.dialog
        skel=self.data('角色.skel')
        dialog.set_files([skel])
        dialog.show()
        spy=QSignalSpy(dialog.batchSucceeded)
        folder=self.root/OUTPUT_FOLDER
        def batch():
            return SpineBatchResult((KeyoptFileResult(skel,'success',str(folder/'角色.skel'),str(folder),
                                                      keys_before=10,keys_after=4),))
        dialog.job.result=batch()
        dialog._refresh()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(spy),0)
        self.assertTrue(dialog.open_btn.isEnabled())
        # 窗口已关闭、在后台完成时才发摘要提示；同一结果只提示一次。
        dialog.reject()
        dialog.job.result=batch()
        dialog._refresh()
        self.assertEqual(len(spy),1)
        self.assertEqual(spy[0][0],'已成功处理 1 项 · 精简关键帧 10→4')
        dialog._refresh()
        self.assertEqual(len(spy),1)

    def test_mixed_start_runs_keyopt_before_bake_and_fills_rows_in_order(self):
        dialog=self.dialog
        skel=self.data('角色.skel')
        project=self.source()
        skeleton=self.data('怪物.json',SPINE_JSON)
        dialog.set_files([skel,project,skeleton])
        dialog.quality.setCurrentIndex(dialog.quality.findData('compact'))
        folder=self.root/OUTPUT_FOLDER
        calls=[]
        def keyopt(paths,quality,output_directory,cancel,progress):
            calls.append(('keyopt',tuple(paths),quality,output_directory))
            items=[]
            for index,path in enumerate(paths):
                item=KeyoptFileResult(path,'success',str(folder/Path(path).name),str(folder),keys_before=8,
                                      keys_after=3,size_before=4096,size_after=2048,max_world_px=.3)
                progress(dict(index=index,message='精简关键帧',fraction=1,status='success',result=item,elapsed=0))
                items.append(item)
            return KeyoptBatchResult(tuple(items))
        def bake(paths,options,directory,cancel,progress):
            calls.append(('bake',tuple(paths),options,directory))
            return BakeBatchResult((BakeFileResult(paths[0],'failed',error='缺少 Spine.com'),),'request.json')
        with patch('spine_keyopt.run_keyopt_batch',side_effect=keyopt), \
                patch('spine_bake_dialog.run_bake_batch',side_effect=bake), \
                patch('spine_bake_dialog.has_pending_cleanup',return_value=False):
            dialog._start()
            wait(lambda:not dialog.job.busy)
        self.assertEqual([call[0] for call in calls],['keyopt','bake'])
        self.assertEqual(calls[0][1:],((skel,skeleton),'compact',''))
        self.assertEqual(calls[1][1],(project,))
        self.assertEqual(calls[1][2].quality,'compact')
        self.assertEqual(calls[1][3],self.config.base_dir)
        table=dialog.table
        self.assertEqual([table.item(row,2).text() for row in range(3)],['成功','失败','成功'])
        self.assertEqual(table.item(0,3).text(),'帧 8→3 · 4.0→2.0 KB · 0.30 px')
        self.assertEqual(table.item(1,3).text(),'—')
        self.assertIn('成功 2 · 失败 1',dialog.status.text())
        self.assertEqual(dialog.progress.value(),1000)
        self.assertEqual(self.config.get('SpineBake')['quality'],'compact')

    def test_mixed_progress_never_moves_backwards(self):
        dialog=self.dialog
        project=self.source()
        skel=self.data('角色.skel')
        other=self.source('第二个.spine')
        dialog.set_files([project,skel,other])
        folder=self.root/OUTPUT_FOLDER
        keyopt=KeyoptFileResult(skel,'success',str(folder/'角色.skel'),str(folder),keys_before=8,keys_after=3)
        bake=BakeFileResult(project,'success',str(self.root/'out/spine/result.spine'),str(self.root/'out'),
                            str(self.root/'out/report.json'))
        # 先精简第 2 行，再烘焙第 1、3 行：行号不按处理顺序递增，进度条也不能倒退。
        events=(dict(index=1,message='精简关键帧',fraction=.5,elapsed=0),
                dict(index=1,message='完成',fraction=1,status='success',result=keyopt,elapsed=0),
                dict(index=0,message='物理采样 · 2/8 帧',fraction=0,elapsed=1),
                dict(index=0,message='完成',fraction=1,status='success',result=bake,elapsed=2),
                dict(index=0,message='此项处理结束',fraction=1,elapsed=2),
                dict(index=2,message='准备工程',fraction=0,elapsed=0))
        values=[]
        try:
            dialog.job.busy=True
            for event in events:
                dialog.job.progress=event
                dialog._refresh()
                values.append(dialog.progress.value())
        finally:
            dialog.job.busy,dialog.job.progress=False,None
            dialog._refresh()
        self.assertEqual(values,[167,333,333,667,667,667])

    def test_heartbeat_after_finish_keeps_row_result(self):
        dialog=self.dialog
        project=self.source()
        skel=self.data('角色.skel')
        other=self.source('第二个.spine')
        dialog.set_files([project,skel,other])
        folder=self.root/OUTPUT_FOLDER
        keyopt=KeyoptFileResult(skel,'success',str(folder/'角色.skel'),str(folder),keys_before=8,keys_after=3)
        bake=BakeFileResult(project,'failed',error='缺少 Spine.com')
        # 烘焙心跳在单项结束后仍带着该行下标发送“此项处理结束”；已完成行的“成功 / 失败”不能被盖掉，
        # 还没完成的行照常显示进度文字。
        events=(dict(index=1,message='完成',fraction=1,status='success',result=keyopt,elapsed=0),
                dict(index=1,message='精简关键帧',fraction=.5,elapsed=0),
                dict(index=0,message='完成',fraction=1,status='failed',result=bake,elapsed=2),
                dict(index=0,message='此项处理结束 · 已用 3 秒',fraction=1,elapsed=3),
                dict(index=2,message='准备工程 · 已用 1 秒',fraction=0,elapsed=1))
        try:
            dialog.job.busy=True
            for event in events:
                dialog.job.progress=event
                dialog._refresh()
            statuses=[dialog.table.item(row,2).text() for row in range(3)]
        finally:
            dialog.job.busy,dialog.job.progress=False,None
            dialog._refresh()
        self.assertEqual(statuses,['失败','成功','准备工程 · 已用 1 秒'])

    def test_project38_queue_uses_project_method_and_cli_settings(self):
        dialog=self.dialog
        project=self.project38()
        try:
            with patch('spine_bake_dialog.has_pending_cleanup',return_value=True):
                dialog.set_files([project])
                table=dialog.table
                self.assertEqual(table.item(0,1).text(),'精简工程')
                self.assertIn('_精简.spine',table.item(0,1).toolTip())
                # 3.8 工程不烘焙：目标版本、帧率和高级设置里的烘焙引擎、Node.js、图片目录都变灰；
                # 要调用 Spine 命令行，所以“高级设置”开关、Spine CLI 与单工程超时保持可用。
                for widget in (*dialog._bake_only_widgets(),dialog.engine,dialog.node,dialog.images):
                    self.assertFalse(widget.isEnabled())
                for widget in (*dialog._cli_widgets(),dialog.spine,dialog.timeout):
                    self.assertTrue(widget.isEnabled())
                # 悬停说明写明各自的适用范围。
                self.assertIn('精简 3.8 工程',dialog.spine.toolTip())
                self.assertIn('精简 3.8 工程',dialog.timeout.toolTip())
                self.assertIn('需要烘焙',dialog.engine.toolTip())
                # 精简工程不用等待上一批烘焙进程清理，可以直接开始。
                self.assertTrue(dialog.start_btn.isEnabled())
                self.assertFalse(dialog._cleanup_poll.isActive())
                # 再加入需要烘焙的工程：方式列各自显示，烘焙设置恢复可用，开始按钮重新受清理门控约束。
                dialog.set_files([project,self.source()])
                self.assertEqual([table.item(row,1).text() for row in range(2)],['精简工程','烘焙 + 精简'])
                for widget in dialog._bake_only_widgets():
                    self.assertTrue(widget.isEnabled())
                self.assertFalse(dialog.start_btn.isEnabled())
                self.assertTrue(dialog._cleanup_poll.isActive())
        finally:
            dialog._cleanup_poll.stop()

    def test_project_result_row_shows_frames_deviation_and_reminders(self):
        dialog=self.dialog
        project=self.project38()
        dialog.set_files([project])
        dialog.show()
        spy=QSignalSpy(dialog.batchSucceeded)
        target=str(self.root/'宠物 抽奖_精简.spine')
        details=('pet：帧 9000→5300 · 0.46 px · 颜色 1.50/255','fx：帧 477→300 · 0.20 px · 颜色 0.00/255')
        note='本机没有 Spine 3.8.84，已改用 3.8.99 打开工程'
        item=KeyoptFileResult(project,'success',target,str(self.root),keys_before=9477,keys_after=5600,
                              size_before=307200,size_after=153600,max_world_px=.4567,max_color=1.5,
                              warnings=(note,),details=details)
        dialog.job.result=SpineBatchResult((item,))
        dialog._refresh()
        # 精简结果需要打开新工程查看，全部成功也不自动收起。
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(spy),0)
        table=dialog.table
        self.assertEqual(table.item(0,2).text(),'成功（有提示）')
        # 工程行不显示体积：新工程文件的大小和导出数据不是一回事，体积只在 tooltip 里按导出二进制给出。
        self.assertEqual(table.item(0,3).text(),'帧 9477→5600 · 0.46 px')
        tip=table.item(0,3).toolTip()
        for text in ('新工程：'+target,'关键帧：9477 → 5600（减少 40.9%）','各骨架：',*('· '+line for line in details),
                     '导出体积（二进制）：300 KB → 150 KB','最大位置偏差：0.457 px','最大颜色偏差：1.50/255',
                     '请注意：',*('· '+line for line in PROJECT_REMINDERS),note):
            self.assertIn(text,tip)
        with patch('conversion_dialog.QDesktopServices.openUrl') as opened:
            table.selectRow(0)
            self.assertFalse(dialog.detail.isHidden())
            self.assertIn(note,dialog.detail.text())
            dialog._open_output()
            # 打开的是原工程所在文件夹（新工程就在这里）。
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()),self.root)
        # 单骨架工程不列逐骨架明细，固定提醒照常显示。
        single=KeyoptFileResult(project,'success',target,str(self.root),keys_before=53,keys_after=45,
                                details=('目标：帧 53→45 · 0.10 px · 颜色 0.00/255',))
        dialog.job.result=SpineBatchResult((single,))
        dialog._refresh()
        self.assertEqual(table.item(0,2).text(),'成功')
        self.assertEqual(table.item(0,3).text(),'帧 53→45 · 0.00 px')
        self.assertNotIn('各骨架',table.item(0,3).toolTip())
        self.assertIn('请注意：',table.item(0,3).toolTip())

    def test_start_runs_data_then_project_then_bake_groups(self):
        dialog=self.dialog
        project=self.project38()
        other=self.source('新版.spine')
        skel=self.data('角色.skel')
        dialog.set_files([project,other,skel])
        table=dialog.table
        self.assertEqual([table.item(row,1).text() for row in range(3)],['精简工程','烘焙 + 精简','仅精简'])
        spine=str(self.root/'Spine'/'Spine.com')
        dialog.spine.setText(spine)
        dialog.timeout.setValue(600)
        dialog.quality.setCurrentIndex(dialog.quality.findData('compact'))
        folder=self.root/OUTPUT_FOLDER
        target=str(self.root/'宠物 抽奖_精简.spine')
        calls=[]
        def keyopt(paths,quality,output_directory,cancel,progress):
            calls.append(('keyopt',tuple(paths),quality))
            return KeyoptBatchResult((KeyoptFileResult(paths[0],'success',str(folder/'角色.skel'),str(folder),
                                                       keys_before=8,keys_after=3,size_before=4096,size_after=2048,
                                                       max_world_px=.3),))
        def project_batch(paths,options,cancel,progress):
            calls.append(('project',tuple(paths),options))
            item=KeyoptFileResult(paths[0],'success',target,str(self.root),keys_before=100,keys_after=40,
                                  max_world_px=.25,details=('pet：帧 100→40 · 0.25 px · 颜色 0.00/255',))
            progress(dict(index=0,message='完成',fraction=1,status='success',result=item,elapsed=0))
            return KeyoptBatchResult((item,))
        def bake(paths,options,directory,cancel,progress):
            calls.append(('bake',tuple(paths)))
            return BakeBatchResult((BakeFileResult(paths[0],'failed',error='缺少 Spine.com'),),'request.json')
        with patch('spine_keyopt.run_keyopt_batch',side_effect=keyopt), \
                patch('spine_keyopt_project.run_project_batch',side_effect=project_batch), \
                patch('spine_bake_dialog.run_bake_batch',side_effect=bake), \
                patch('spine_bake_dialog.has_pending_cleanup',return_value=False):
            dialog._start()
            wait(lambda:not dialog.job.busy)
        # 先精简 skel / json，再精简 3.8 工程，最后烘焙其余 .spine；各组只拿到自己的文件。
        self.assertEqual([call[0] for call in calls],['keyopt','project','bake'])
        self.assertEqual(calls[0][1:],((skel,),'compact'))
        self.assertEqual(calls[1][1],(project,))
        options=calls[1][2]
        self.assertEqual((options.quality,options.spine,options.timeout),('compact',spine,600))
        self.assertEqual(calls[2][1],(other,))
        self.assertEqual([table.item(row,2).text() for row in range(3)],['成功','失败','成功'])
        self.assertEqual(table.item(0,3).text(),'帧 100→40 · 0.25 px')
        self.assertEqual(table.item(1,3).text(),'—')
        self.assertEqual(table.item(2,3).text(),'帧 8→3 · 4.0→2.0 KB · 0.30 px')
        self.assertIn('成功 2 · 失败 1',dialog.status.text())
        saved=self.config.get('SpineBake')
        self.assertEqual((saved['spine'],saved['timeout']),(spine,600))

    def test_start_rechecks_project_version_and_prunes_cache(self):
        dialog=self.dialog
        project=self.source('另存.spine')
        keep=self.data('角色.skel')
        dialog.set_files([project,keep])
        self.assertEqual(dialog.table.item(0,1).text(),'烘焙 + 精简')
        # 识别结果按路径缓存：运行中和清理轮询时反复刷新，不会每次都重新读文件。
        with patch('spine_bake_dialog.spine_kind') as sniff:
            dialog._refresh()
            dialog._refresh()
        sniff.assert_not_called()
        # 工程刚在 Spine 3.8 里另存过：开始处理时重新识别，改走“精简工程”，也不再受烘焙清理门控约束。
        self.project38('另存.spine')
        seen=[]
        def project_batch(paths,options,cancel,progress):
            seen.append(tuple(paths))
            return KeyoptBatchResult(tuple(KeyoptFileResult(path,'failed',error='未找到 Spine.com') for path in paths))
        def keyopt(paths,quality,output_directory,cancel,progress):
            return KeyoptBatchResult(tuple(KeyoptFileResult(path,'failed',error='骨架数据不完整') for path in paths))
        with patch('spine_keyopt_project.run_project_batch',side_effect=project_batch), \
                patch('spine_keyopt.run_keyopt_batch',side_effect=keyopt), \
                patch('spine_bake_dialog.run_bake_batch') as bake, \
                patch('spine_bake_dialog.has_pending_cleanup',return_value=True):
            dialog._start()
            wait(lambda:not dialog.job.busy)
        self.assertEqual(seen,[(project,)])
        bake.assert_not_called()
        self.assertEqual(dialog.table.item(0,1).text(),'精简工程')
        self.assertEqual([dialog.table.item(row,2).text() for row in range(2)],['失败','失败'])
        # 移出队列的项不再留在识别缓存里。
        dialog.set_files([keep])
        self.assertEqual(set(dialog._kinds),{keep})
        self.assertEqual(dialog.table.item(0,1).text(),'仅精简')
        # 清空队列后两组设置都恢复可用，便于先选好参数再添加文件。
        dialog.set_files([])
        for widget in (*dialog._cli_widgets(),*dialog._bake_only_widgets()):
            self.assertTrue(widget.isEnabled())

    def test_start_gate_follows_project_saved_as_newer_version(self):
        dialog=self.dialog
        project=self.project38('另存.spine')
        try:
            with patch('spine_bake_dialog.has_pending_cleanup',return_value=True):
                dialog.set_files([project])
                self.assertEqual(dialog.table.item(0,1).text(),'精简工程')
                self.assertTrue(dialog.start_btn.isEnabled())
                self.assertFalse(dialog._cleanup_poll.isActive())
                # 工程刚在 Spine 4.x 里另存过：开始时重新识别，改走烘焙；上一批烘焙进程还没确认停止，
                # 这次不启动，开始按钮和清理轮询也按新的分流结果更新。
                self.project38('另存.spine',version='4.2.11')
                with patch.object(dialog.job,'start') as start:
                    dialog._start()
                start.assert_not_called()
                self.assertEqual(dialog.table.item(0,1).text(),'烘焙 + 精简')
                self.assertFalse(dialog.start_btn.isEnabled())
                self.assertTrue(dialog._cleanup_poll.isActive())
                for widget in dialog._bake_only_widgets():
                    self.assertTrue(widget.isEnabled())
            # 清理确认完成后，下一次轮询刷新就恢复开始按钮并停止轮询。
            with patch('spine_bake_dialog.has_pending_cleanup',return_value=False):
                dialog._refresh()
                self.assertTrue(dialog.start_btn.isEnabled())
                self.assertFalse(dialog._cleanup_poll.isActive())
        finally:
            dialog._cleanup_poll.stop()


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

    def test_selected_skel_opens_keyopt_only_queue(self):
        f=self.fixture
        source=Path(f.tmp.name)/'hero.skel.bytes'
        source.write_bytes(b'\x00skel')
        f.native.selected_files=lambda window,cancel: [str(source)]
        f.show()
        wait(lambda:not f.hub._visibility_task.busy)
        ids=[item.id for item in f.hub.panel.wheel.items]
        # 3.8 导出数据只开放「烘焙 / 精简」，单页导出仍只认 .spine 工程。
        self.assertIn('explorer.spine_bake',ids)
        self.assertNotIn('explorer.spine_export',ids)
        f.hub.run('explorer.spine_bake')
        wait(lambda:'bake' in f.hub._conversion_dialogs)
        dialog=f.hub._conversion_dialogs['bake']
        self.assertEqual(dialog.paths,(str(source),))
        self.assertEqual(dialog.table.item(0,1).text(),'仅精简')
        self.assertFalse(dialog.target.isEnabled())
        self.assertTrue(dialog.start_btn.isEnabled())
        dialog.reject()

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
            # 合并入口后，烘焙与精简相关的中英文 / 拼音关键词都只命中同一个命令。
            for query in ('Spine 烘焙','精简','skel','jingjian'):
                with self.subTest(query=query):
                    items.clear()
                    service._search(1,query,False,False,scope='tools')
                    self.assertEqual([item.extra_data for item in items],['spine-bake'])
        finally:
            service.close()
            service._maintenance.shutdown(wait=True)


if __name__=='__main__':
    unittest.main()
