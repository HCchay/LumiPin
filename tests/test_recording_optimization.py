"""录屏缓存、惰性导出、工作区布局回归；使用临时配置，不接触正式历史。"""
import gc
import json
import os
import sys
import tempfile
import unittest
import traceback
import time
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


class RecordingTests(unittest.TestCase):
    def tearDown(self):
        self.assertEqual(EVENT_ERRORS, [])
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
