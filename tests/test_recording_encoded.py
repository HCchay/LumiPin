"""真实 FFmpeg 压缩暂存、随机剪辑与生命周期，不抓取用户桌面。"""
import os
import subprocess
import sys
import time
from unittest.mock import patch
import shutil
import tempfile
import unittest
from pathlib import Path
from PIL import Image
from recording_encoded import EncodedFrameStore, wait_for_removals


@unittest.skipUnless(shutil.which('ffmpeg'),'需要本机 FFmpeg')
class EncodedStoreTests(unittest.TestCase):
    def test_lossless_pixels_lazy_trim_and_small_disk_footprint(self):
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder, reserve_bytes=0, segment_frames=4)
            try:
                expected=[]
                for i in range(9):
                    frame=Image.new('RGB',(128,72),(i*20,31,81))
                    frame.putpixel((3,5),(i,177,23))
                    expected.append(frame.tobytes())
                    store.append(frame)
                store.finish()
                self.assertEqual(len(store),9)
                for i in (8,0,5,3):
                    self.assertEqual(store[i].tobytes(),expected[i])
                self.assertEqual([f.tobytes() for f in store[1:8:2]],expected[1:8:2])
                self.assertLess(store.disk_bytes,128*72*3*9//4)
                self.assertFalse(list(Path(folder).rglob('*.raw')))
            finally:
                store.close()
            # 编码器刚退出时文件可能还在被安全软件扫描，目录会稍后在后台删除。
            self.assertTrue(wait_for_removals(7))
            self.assertFalse(list(Path(folder).iterdir()))

    def test_single_frame_segment_can_be_revisited_repeatedly(self):
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0)
            try:
                frame=Image.new('RGB',(100,80),(17,29,91))
                store.append(frame)
                for _ in range(4):
                    self.assertEqual(store[0].tobytes(),frame.tobytes())
                store.append(Image.new('RGB',(100,80),'blue'))
                self.assertEqual(store[1].getpixel((1,1)),(0,0,255))
                self.assertEqual(store[0].tobytes(),frame.tobytes())
            finally:
                store.close()

    def test_reader_keeps_clip_alive_until_export_releases_it(self):
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0)
            store.append(Image.new('RGB',(80,40),'red'))
            release=store.retain_reader()
            with self.assertRaises(OSError):
                store.clear()
            store.close()
            self.assertEqual(store[0].getpixel((5,5)),(255,0,0))
            self.assertTrue(list(Path(folder).iterdir()))
            release();release()
            self.assertTrue(wait_for_removals(7))
            self.assertFalse(list(Path(folder).iterdir()))
            store.clear()
            store.append(Image.new('RGB',(80,40),'blue'))
            store.finish()
            self.assertEqual(store[0].getpixel((5,5)),(0,0,255))
            store.close()

    def test_stalled_encoder_is_killed_without_blocking_forever(self):
        real_popen=subprocess.Popen
        children=[]
        def stalled(command,**kwargs):
            child=real_popen([sys.executable,'-c','import time; time.sleep(60)'],**kwargs)
            children.append(child)
            return child
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0,io_timeout=.2)
            started=time.monotonic()
            try:
                with patch('recording_encoded.subprocess.Popen',side_effect=stalled):
                    with self.assertRaises(OSError):
                        store.append(Image.new('RGB',(512,512),'red'))
                self.assertLess(time.monotonic()-started,3)
                self.assertEqual(len(store),0)
                self.assertTrue(all(p.poll() is not None for p in children))
            finally:
                store.close()

    def test_failed_later_encoder_keeps_completed_segment(self):
        real_popen=subprocess.Popen
        calls=[]
        def fail_second(command,**kwargs):
            calls.append(1)
            # 双缓冲会在片段写到一半时预启动下一段；从第二个编码器起全部失败。
            if len(calls)>=2:
                command=[sys.executable,'-c','raise SystemExit(3)']
            return real_popen(command,**kwargs)
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0,segment_frames=2)
            try:
                with patch('recording_encoded.subprocess.Popen',side_effect=fail_second):
                    store.append(Image.new('RGB',(512,512),'red'))
                    store.append(Image.new('RGB',(512,512),'blue'))
                    with self.assertRaises(OSError):
                        store.append(Image.new('RGB',(512,512),'green'))
                        store.finish()
                self.assertEqual(len(store),2)
                self.assertEqual(store[0].getpixel((2,2)),(255,0,0))
                self.assertEqual(store[1].getpixel((2,2)),(0,0,255))
            finally:
                store.close()

    def test_disk_full_preserves_accepted_frames_and_streamed_gif(self):
        from recording_store import export_gif_stream
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0)
            try:
                store.append(Image.new('RGB',(128,72),'red'))
                with patch('recording_encoded.shutil.disk_usage') as usage, patch('recording_encoded.time.monotonic',return_value=time.monotonic()+1):
                    usage.return_value.free=0
                    with self.assertRaises(OSError):
                        store.append(Image.new('RGB',(128,72),'blue'))
                store.finish()
                self.assertEqual(len(store),1)
                path=Path(folder)/'out.gif'
                export_gif_stream(store,path,80)
                with Image.open(path) as gif:
                    self.assertEqual(gif.convert('RGB').getpixel((1,1)),(255,0,0))
                    self.assertEqual(gif.info['duration'],80)
            finally:
                store.close()

    @unittest.skipUnless(os.environ.get('LUMIPIN_TEST_NVENC_FFMPEG'),'需明确指定兼容驱动的 FFmpeg')
    def test_hardware_rgb_is_exact_and_odd_capture_size_is_preserved(self):
        import numpy as np
        pixels=np.random.default_rng(7).integers(0,256,(3,73,111,3),dtype=np.uint8)
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0,codec='nvenc',
                ffmpeg=os.environ['LUMIPIN_TEST_NVENC_FFMPEG'])
            try:
                for frame in pixels:
                    store.append(Image.fromarray(frame))
                store.finish()
                for i in (2,0,1):
                    self.assertEqual(store[i].size,(111,73))
                    self.assertEqual(store[i].tobytes(),pixels[i].tobytes())
            finally:
                store.close()
