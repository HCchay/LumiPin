"""录屏缓存、惰性导出、工作区布局回归；使用临时配置，不接触正式历史。"""
import gc
import json
import os
import sys
import tempfile
import unittest
import traceback
import time
import threading
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 保持生产入口的 ONNX / Qt DLL 加载顺序。
import main
import ui_theme
import pro_features
from recording_store import DiskFrameStore, FrameView, export_gif_stream
from window_layout import fit_dialog_to_screen
from config_manager import ConfigManager
from PIL import Image
from PyQt5.QtWidgets import QApplication, QPushButton
from PyQt5.QtCore import QRect, QSize, QPoint
from PyQt5.QtTest import QTest

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)
ARTIFACTS = Path(os.environ.get("LUMIPIN_TEST_OUTPUT", tempfile.gettempdir()))
ARTIFACTS.mkdir(parents=True, exist_ok=True)
EVENT_ERRORS = []
def qt_exception(kind, value, tb):
    message = ''.join(traceback.format_exception(kind, value, tb))
    EVENT_ERRORS.append(message)
    (ARTIFACTS / 'qt-errors.txt').write_text('\n'.join(EVENT_ERRORS), encoding='utf-8')
    print(message, file=sys.stderr)
sys.excepthook = qt_exception


def working_set():
    import ctypes
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [(name, ctypes.c_size_t) for name in
            ("peak", "working", "peakpaged", "paged", "peaknonpaged", "nonpaged", "pagefile", "peakpagefile")]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    get_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    assert get_info(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
    return counters.working


def wait_recorded_frames(dialog, count):
    deadline=time.monotonic()+5
    while len(dialog.recorded_frames)<count and time.monotonic()<deadline:
        QTest.qWait(10)
    if len(dialog.recorded_frames)<count:
        raise AssertionError('录制没有产生预期帧数：'+dialog.clip_info_lbl.text())


class RecordingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 编码器兼容性缓存写到临时目录，不改动正式 userdata；同一类内复用，避免每个用例重新试编码。
        cls.encoder_cache=tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.encoder_cache.cleanup()

    def setUp(self):
        # 通用录屏回归使用合成 GDI 边界；DDA 专项显式替换采集子进程。
        self.capture_env=patch.dict(os.environ,{'LUMIPIN_GDI_RECORDING':'1',
            'LUMIPIN_RECORDING_ENCODER_CACHE':str(Path(self.encoder_cache.name)/'encoder_cache.json')})
        self.capture_env.start()
        self.addCleanup(self.capture_env.stop)

    def tearDown(self):
        self.assertEqual(EVENT_ERRORS, [])
    def test_timeline_render_does_not_decode_on_ui_thread(self):
        reads=[]
        class SlowFrames:
            def __len__(self):return 3
            def __getitem__(self,index):
                reads.append(threading.get_ident())
                time.sleep(.04)
                return Image.new('RGB',(160,90),'red')
        slider=pro_features.TrimRangeSlider()
        slider.resize(400,70)
        try:
            slider.set_frames(SlowFrames())
            from PyQt5.QtGui import QPixmap
            target=QPixmap(slider.size())
            began=time.monotonic()
            slider.render(target)
            self.assertLess(time.monotonic()-began,.1)
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                QTest.qWait(20)
                slider.render(target)
                color=target.toImage().pixelColor(200,35)
                if color.red()>180 and color.green()<90:break
            self.assertGreater(color.red(),180)
            self.assertLess(color.green(),90)
            self.assertNotIn(threading.get_ident(),reads)
        finally:
            if hasattr(slider,'_decoder'):slider._decoder.close()
            slider.deleteLater()

    def test_scrubbing_decodes_in_background_and_latest_frame_wins(self):
        reads=[]
        class SlowFrames:
            def __len__(self):return 3
            def __getitem__(self,index):
                reads.append(threading.get_ident())
                time.sleep(.12)
                return Image.new('RGB',(160,90),('red','green','blue')[index])
        dialog=pro_features.ScreenRecorderDialog(QRect(0,0,160,90))
        dialog.recorded_frames=SlowFrames()
        try:
            began=time.monotonic()
            for index in (0,1,2):dialog._on_trim_preview(index)
            self.assertLess(time.monotonic()-began,.1)
            deadline=time.monotonic()+3
            color=None
            while time.monotonic()<deadline:
                QTest.qWait(20)
                pix=dialog.preview_lbl.pixmap()
                if pix is not None and not pix.isNull():
                    color=pix.toImage().pixelColor(pix.width()//2,pix.height()//2)
                    if color.blue()>200 and color.red()<20:break
            self.assertIsNotNone(color)
            self.assertGreater(color.blue(),200)
            self.assertLess(color.red(),20)
            self.assertNotIn(threading.get_ident(),reads)
        finally:
            dialog.done(0)

    def test_export_and_close_do_not_wait_for_background_video_read(self):
        import cv2
        dialog=pro_features.ScreenRecorderDialog(QRect(0,0,160,90))
        store=dialog.recorded_frames
        store.append(Image.new('RGB',(160,90),'red'))
        store.finish()
        entered,gate=threading.Event(),threading.Event()
        original=cv2.VideoCapture
        class SlowCapture:
            def __init__(self,*args):self.capture=original(*args)
            def __getattr__(self,name):return getattr(self.capture,name)
            def read(self):
                entered.set();gate.wait(3)
                return self.capture.read()
        with tempfile.TemporaryDirectory() as folder:
            try:
                with patch('cv2.VideoCapture',side_effect=SlowCapture):
                    dialog._on_trim_preview(0)
                    self.assertTrue(entered.wait(1))
                    began=time.monotonic()
                    frames=store[:]
                    dialog._start_export(frames,str(Path(folder)/'out.gif'),durations=80)
                    self.assertLess(time.monotonic()-began,.15)
                    began=time.monotonic();dialog.done(0)
                    self.assertLess(time.monotonic()-began,.15)
                    gate.set()
                    dialog._export_task._pool.shutdown(wait=True)
                    self.assertTrue(dialog._preview_decoder.wait(5))
                self.assertEqual(store.disk_bytes,0)
            finally:
                gate.set();dialog.done(0)
                dialog._export_task._pool.shutdown(wait=True)
                dialog._preview_decoder.wait(5)

    def test_record_again_replaces_old_clip_and_preview(self):
        dialog=pro_features.ScreenRecorderDialog(QRect(0,0,160,90))
        old=None
        try:
            for option in (dialog.chk_mouse,dialog.chk_key,dialog.chk_camera):option.setChecked(False)
            for color in ('red','blue'):
                with patch('pro_features.grab_screen_rect_pil',return_value=Image.new('RGB',(160,90),color)):
                    dialog._toggle_recording();wait_recorded_frames(dialog,3);dialog._toggle_recording()
                    deadline=time.monotonic()+5
                    while dialog.is_recording and time.monotonic()<deadline:QTest.qWait(10)
                self.assertFalse(dialog.is_recording)
                self.assertGreater(len(dialog.recorded_frames),0)
                expected=(255,0,0) if color=='red' else (0,0,255)
                self.assertEqual(dialog.recorded_frames[0].getpixel((0,0)),expected)
                if color=='red':old=dialog.recorded_frames
            self.assertIsNot(old,dialog.recorded_frames)
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                QTest.qWait(10)
                pix=dialog.preview_lbl.pixmap()
                if pix is not None:
                    pixel=pix.toImage().pixelColor(pix.width()//2,pix.height()//2)
                    if pixel.blue()>240 and pixel.red()<10:break
            self.assertGreater(pixel.blue(),240)
            self.assertLess(pixel.red(),10)
            self.assertTrue(old.closed)
            self.assertEqual(old.disk_bytes,0)
        finally:
            dialog.done(0)
            if dialog._record_session:dialog._record_session.wait(3)
            dialog._preview_decoder.wait(5)

    def test_empty_recording_clears_old_preview_and_allows_retry(self):
        from PyQt5.QtGui import QPixmap
        dialog=pro_features.ScreenRecorderDialog(QRect(0,0,160,90))
        try:
            old=QPixmap(160,90);old.fill(pro_features.QColor('red'))
            dialog.preview_lbl.setPixmap(old)
            with patch('pro_features.grab_screen_rect_pil',return_value=None):
                dialog._toggle_recording();QTest.qWait(90);dialog._toggle_recording()
                deadline=time.monotonic()+3
                while dialog.is_recording and time.monotonic()<deadline:QTest.qWait(10)
            self.assertFalse(dialog.is_recording)
            self.assertIsNone(dialog.preview_lbl.pixmap())
            self.assertIn('未',dialog.kept_info_lbl.text())
            self.assertNotIn('准备',dialog.clip_info_lbl.text())
            self.assertTrue(dialog.rec_btn.isEnabled())
            self.assertFalse(dialog.export_video_btn.isEnabled())
        finally:
            dialog.done(0)
            if dialog._record_session:dialog._record_session.wait(3)
            dialog._preview_decoder.wait(3)

    def test_record_button_uses_dda_pipe_then_stops_and_clips_exact_pixels(self):
        import subprocess
        from recording_capture import DesktopOutput
        dialog=pro_features.ScreenRecorderDialog(QRect(20,20,160,96))
        original=subprocess.Popen;captures=[]
        def controlled_source(command,**kwargs):
            if any('ddagrab=' in arg for arg in command):
                # 只替换系统桌面边界；实际 FFmpeg 管道、后台队列、压缩和解码全部保留。
                graph='nullsrc=s=160x96:r=30,format=gbrp,geq=r=18:g=53:b=91,format=bgra'
                command=[command[0],'-hide_banner','-loglevel','error','-nostdin','-re',
                         '-filter_threads','1','-f','lavfi','-i',graph,'-an','-c:v','rawvideo',
                         '-pix_fmt','bgra','-threads:v','1','-f','rawvideo','pipe:1']
                child=original(command,**kwargs);captures.append(child);return child
            return original(command,**kwargs)
        try:
            for option in (dialog.chk_mouse,dialog.chk_key,dialog.chk_camera):option.setChecked(False)
            with patch.dict(os.environ,{'LUMIPIN_GDI_RECORDING':'0'}),                  patch('recording_capture.desktop_outputs',return_value=[DesktopOutput(0,0,'test',(0,0,1000,1000))]),                  patch('recording_capture.subprocess.Popen',side_effect=controlled_source),                  patch('pro_features.grab_screen_rect_pil',side_effect=AssertionError('不应回退 GDI')):
                dialog._toggle_recording();wait_recorded_frames(dialog,5);dialog._toggle_recording()
                deadline=time.monotonic()+5
                while dialog.is_recording and time.monotonic()<deadline:QTest.qWait(10)
            self.assertFalse(dialog.is_recording)
            self.assertEqual(len(captures),1)
            self.assertGreaterEqual(len(dialog.recorded_frames),5)
            expected=Image.new('RGB',(160,96),(18,53,91)).tobytes()
            self.assertEqual(dialog.recorded_frames[0].tobytes(),expected)
            self.assertEqual(dialog.recorded_frames[-1].tobytes(),expected)
            self.assertEqual(len(dialog.frame_times),len(dialog.recorded_frames))
            for child in captures:child.wait(timeout=3)
            self.assertTrue(dialog.export_video_btn.isEnabled())
        finally:
            dialog.done(0)
            if dialog._record_session:dialog._record_session.wait(3)
            dialog._preview_decoder.wait(3)
            for child in captures:
                if child.poll() is None:child.kill();child.wait(timeout=3)

    def test_actual_record_button_captures_off_ui_thread_and_stops_into_clip(self):
        dialog=pro_features.ScreenRecorderDialog(QRect(20,20,160,96))
        threads=[]
        frame=Image.new('RGB',(160,96),(18,53,91))
        def capture(*args):
            threads.append(threading.get_ident())
            return frame.copy()
        try:
            for option in (dialog.chk_mouse,dialog.chk_key,dialog.chk_camera):
                option.setChecked(False)
            with patch('pro_features.grab_screen_rect_pil',side_effect=capture):
                dialog._toggle_recording()
                wait_recorded_frames(dialog,4)
                dialog._toggle_recording()
                deadline=time.monotonic()+5
                while getattr(dialog,'_record_stopping',False) and time.monotonic()<deadline:
                    QTest.qWait(10)
            self.assertTrue(threads)
            self.assertNotIn(threading.get_ident(),threads)
            self.assertFalse(dialog.is_recording)
            self.assertFalse(dialog.rec_timer.isActive())
            self.assertGreater(len(dialog.recorded_frames),2)
            self.assertEqual(len(dialog.frame_times),len(dialog.recorded_frames))
            self.assertEqual(dialog.recorded_frames[0].tobytes(),frame.tobytes())
            self.assertTrue(dialog.export_video_btn.isEnabled())
            self.assertLess(dialog.recorded_frames.disk_bytes,160*96*3*len(dialog.recorded_frames))
        finally:
            dialog.done(0)
            session=getattr(dialog,'_record_session',None)
            if session:session.wait(3)

    def test_close_interrupts_stalled_encoder_without_waiting_on_ui(self):
        import subprocess
        dialog=pro_features.ScreenRecorderDialog(QRect(0,0,512,512))
        children=[]
        real_popen=subprocess.Popen
        entered=threading.Event()
        def stalled(command,**kwargs):
            child=real_popen([sys.executable,'-c','import time; time.sleep(60)'],**kwargs)
            children.append(child);entered.set()
            return child
        try:
            for option in (dialog.chk_mouse,dialog.chk_key,dialog.chk_camera):option.setChecked(False)
            with patch('pro_features.grab_screen_rect_pil',return_value=Image.new('RGB',(512,512),'red')):
                with patch('recording_encoded.subprocess.Popen',side_effect=stalled):
                    dialog._toggle_recording()
                    # 先等待真实编码线程进入，再计量关闭耗时；整套测试运行时启动不保证在 150ms 内完成。
                    deadline=time.monotonic()+3
                    while not entered.is_set() and time.monotonic()<deadline:
                        QTest.qWait(10)
                    self.assertTrue(entered.is_set())
                    started=time.monotonic();dialog.done(0)
                    self.assertLess(time.monotonic()-started,.3)
                    self.assertTrue(dialog._record_session.wait(3))
            self.assertTrue(all(child.poll() is not None for child in children))
            self.assertTrue(dialog.recorded_frames.closed)
            self.assertEqual(dialog.recorded_frames.disk_bytes,0)
        finally:
            dialog.done(0)
            if dialog._record_session:dialog._record_session.wait(3)

    def test_overlay_options_can_change_while_worker_is_recording(self):
        dialog=pro_features.ScreenRecorderDialog(QRect(0,0,640,360))
        try:
            for option in (dialog.chk_mouse,dialog.chk_key,dialog.chk_camera):option.setChecked(False)
            frame=Image.new('RGB',(640,360),(12,34,56))
            with patch('pro_features.grab_screen_rect_pil',return_value=frame):
                dialog._toggle_recording();wait_recorded_frames(dialog,3)
                before=len(dialog.recorded_frames)
                dialog.chk_camera.setChecked(True);wait_recorded_frames(dialog,before+5)
                dialog._toggle_recording()
                deadline=time.monotonic()+5
                while dialog._record_stopping and time.monotonic()<deadline:QTest.qWait(10)
            self.assertEqual(dialog.recorded_frames[0].tobytes(),frame.tobytes())
            self.assertNotEqual(dialog.recorded_frames[-1].tobytes(),frame.tobytes())
            self.assertEqual(dialog.frame_times,sorted(dialog.frame_times))
        finally:
            dialog.done(0)
            if dialog._record_session:dialog._record_session.wait(3)

    def test_pixels_trim_reset_and_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            store = DiskFrameStore(folder, reserve_bytes=0)
            source = Image.new("RGBA", (32, 24), (13, 27, 81, 142))
            for i in range(4):
                frame = source.copy()
                frame.putpixel((0, 0), (i, 0, 0, 255))
                store.append(frame)
            self.assertEqual(store[-1].getpixel((0, 0)), (3, 0, 0, 255))
            self.assertEqual(store[1].getpixel((5, 5)), source.getpixel((5, 5)))
            view = store[1:4:2]
            self.assertIsInstance(view, FrameView)
            self.assertEqual([f.getpixel((0, 0))[0] for f in view], [1, 3])
            store.clear()
            self.assertEqual(len(store), 0)
            store.append(source)
            self.assertEqual(store.disk_bytes, 32 * 24 * 4)
            store.close()
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_full_disk_does_not_commit_partial_frame(self):
        store = DiskFrameStore(reserve_bytes=512)
        with patch("recording_store.shutil.disk_usage") as disk:
            disk.return_value.free = 0
            with self.assertRaises(OSError):
                store.append(Image.new("RGB", (20, 20)))
        self.assertEqual(len(store), 0)
        with patch("recording_store.shutil.disk_usage") as disk:
            disk.return_value.free = 2 * 1024 * 1024 * 1024
            for _ in range(10):
                store.append(Image.new("RGB", (20, 20), (12, 34, 56)))
            self.assertEqual(disk.call_count, 1)
            self.assertEqual(store[-1].getpixel((0, 0)), (12, 34, 56))
        store.close()

    def test_large_recording_is_not_retained_in_ram(self):
        store = DiskFrameStore(reserve_bytes=0)
        try:
            frame = Image.new("RGBA", (1920, 1080), (20, 70, 130, 255))
            store.append(frame)
            gc.collect()
            start = working_set()
            peak = start
            for i in range(119):
                store.append(frame)
                peak = max(peak, working_set())
            growth = peak - start
            self.assertLess(growth, 96 * 1024 * 1024)
            self.assertEqual(store.disk_bytes, 1920 * 1080 * 4 * 120)
            (ARTIFACTS / "memory.json").write_text(json.dumps({"frames": 120, "size": [1920, 1080], "raw_bytes": store.disk_bytes, "peak_working_set_growth": growth}), encoding="utf-8")
        finally:
            store.close()

    def test_gif_pixels_timing_and_loop(self):
        store = DiskFrameStore(reserve_bytes=0)
        with tempfile.TemporaryDirectory() as folder:
            try:
                for color in ("red", "green", "blue"):
                    store.append(Image.new("RGB", (40, 24), color))
                target = str(Path(folder) / "out.gif")
                export_gif_stream(store, target, [40, 80, 120])
                with Image.open(target) as gif:
                    self.assertEqual(gif.n_frames, 3)
                    self.assertEqual(gif.info["loop"], 0)
                    for i, color in enumerate(((255, 0, 0), (0, 128, 0), (0, 0, 255))):
                        gif.seek(i)
                        self.assertEqual(gif.convert("RGB").getpixel((10, 10)), color)
                        self.assertEqual(gif.info["duration"], [40, 80, 120][i])
                Path(target).write_bytes(b"existing")
                with self.assertRaises(IndexError):
                    export_gif_stream(store, target, [40])
                self.assertEqual(Path(target).read_bytes(), b"existing")
            finally:
                store.close()

    def test_scrubbing_timeline_and_video_jitter_stay_lazy(self):
        dialog = pro_features.ScreenRecorderDialog(QRect(20, 20, 100, 80))
        try:
            for i in range(4):
                dialog.recorded_frames.append(Image.new("RGB", (100, 80), (i * 50, 0, 0)))
            dialog.frame_times = [0, .03, .12, .15]
            dialog.trim_slider.set_frames(dialog.recorded_frames)
            dialog._on_trim_changed(1, 3)
            self.assertIs(dialog.trim_slider._frames, dialog.recorded_frames)
            frames, fps = dialog._trimmed_video_frames_and_fps()
            self.assertIsInstance(frames, FrameView)
            self.assertAlmostEqual(fps, 20)
            self.assertEqual([image.getpixel((0, 0))[0] for image in frames], [50, 50, 100, 150])
            dialog._show_frame_at(3)
            deadline=time.monotonic()+3
            while dialog.preview_lbl.pixmap() is None and time.monotonic()<deadline:QTest.qWait(10)
            self.assertIsNotNone(dialog.preview_lbl.pixmap())
            self.assertFalse(dialog.preview_lbl.pixmap().isNull())
            with tempfile.TemporaryDirectory() as folder:
                path = str(Path(folder) / "out.mp4")
                codec = pro_features.export_frames_to_video(frames, path, fps)
                import cv2
                video = cv2.VideoCapture(path)
                try:
                    self.assertTrue(video.isOpened(), codec)
                    self.assertEqual(round(video.get(cv2.CAP_PROP_FRAME_COUNT)), 4)
                    self.assertEqual(round(video.get(cv2.CAP_PROP_FRAME_WIDTH)), 100)
                    self.assertEqual(round(video.get(cv2.CAP_PROP_FRAME_HEIGHT)), 80)
                finally:
                    video.release()
        finally:
            dialog.done(0)

    def test_cache_failure_stops_capture_and_keeps_existing_clip(self):
        dialog = pro_features.ScreenRecorderDialog(QRect(20, 20, 100, 80))
        try:
            frame = Image.new("RGB", (100, 80), "red")
            dialog.recorded_frames.append(frame)
            dialog._rec_started_at = time.perf_counter()
            dialog.frame_times = [dialog._rec_started_at]
            dialog.is_recording = True
            dialog.rec_timer.start(1000)
            for option in (dialog.chk_mouse, dialog.chk_key, dialog.chk_camera):
                option.setChecked(False)
            with patch("pro_features.grab_screen_rect_pil", return_value=frame), patch.object(dialog.recorded_frames, "append", side_effect=OSError("缓存磁盘已满")):
                dialog._capture_tick()
            self.assertFalse(dialog.is_recording)
            self.assertFalse(dialog.rec_timer.isActive())
            self.assertEqual(len(dialog.recorded_frames), 1)
            self.assertEqual(dialog.clip_info_lbl.text(), "缓存磁盘已满")
            deadline=time.monotonic()+3
            while dialog.preview_lbl.pixmap() is None and time.monotonic()<deadline:QTest.qWait(10)
            self.assertIsNotNone(dialog.preview_lbl.pixmap())
            self.assertFalse(dialog.preview_lbl.pixmap().isNull())
            dialog._preview_target_area = lambda: QSize(1000, 800)
            for i in range(16):
                dialog.recorded_frames.append(frame)
                dialog._show_frame_at(i)
            self.assertLessEqual(sum(p.width() * p.height() * 4 for p in dialog._preview_cache.values()), 32 * 1024 * 1024)
        finally:
            dialog.done(0)


class LayoutTests(unittest.TestCase):
    def tearDown(self):
        self.assertEqual(EVENT_ERRORS, [])
    def test_small_work_area_at_200_percent(self):
        old = ui_theme._scale_cache
        ui_theme._scale_cache = 2.0
        ui_theme.apply_app_theme(APP)
        try:
            with tempfile.TemporaryDirectory() as folder:
                dialog = main.ConfigurationWindow(ConfigManager(folder), None)
                # 显式模拟 1366 × 728 工作区，无需修改 Windows 显示设置。
                area = QRect(0, 0, 1366, 728)
                dialog.show()
                QTest.qWait(250)
                safe = fit_dialog_to_screen(dialog, QSize(1568, 1228), available=area)
                APP.processEvents()
                self.assertTrue(safe.contains(dialog.geometry()), str(dialog.geometry()))
                buttons = [b for b in dialog.findChildren(QPushButton) if "保存" in b.text() or b.text() == "取消"]
                self.assertEqual(len(buttons), 2)
                for button in buttons:
                    rect = QRect(button.mapTo(dialog, QPoint()), button.size())
                    self.assertTrue(dialog.rect().contains(rect), str(rect))
                self.assertGreater(dialog.page_scroll.verticalScrollBar().maximum(), 0)
                for i in range(3):
                    dialog.nav_group.button(i).click()
                    APP.processEvents()
                    dialog.page_scroll.verticalScrollBar().setValue(dialog.page_scroll.verticalScrollBar().maximum())
                    dialog.grab().save(str(ARTIFACTS / f"settings-200-page-{i}.png"))
                dialog.hide()
        finally:
            ui_theme._scale_cache = old
            ui_theme.apply_app_theme(APP)


if __name__ == "__main__":
    unittest.main(verbosity=2)
