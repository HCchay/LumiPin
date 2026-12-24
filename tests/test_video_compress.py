"""压缩引擎回归：真实静音样片、两遍编码、输出保护和异常清理。"""
from dataclasses import replace
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from video_compress import CompressionOptions, compress_batch
from video_gif import resolve_ffmpeg, run_process, select_videos
from video_merge import probe_video


class VideoCompressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = resolve_ffmpeg()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        fixture = Path(folder.name) / 'raw.avi'
        code, _, err = run_process([cls.ffmpeg, '-nostdin', '-loglevel', 'error', '-f', 'lavfi',
                                   '-i', 'testsrc2=size=540x960:rate=24', '-t', '1.5', '-c:v', 'rawvideo',
                                   '-an', str(fixture)], None, 20)
        if code:
            raise AssertionError(err)
        cls.fixture = fixture

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='素材 & 片段-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "片段 · 'A'.AVI"
        shutil.copyfile(self.fixture, self.source)
        self.cancel = threading.Event()

    def compress(self, files=None, events=None, **opts):
        return compress_batch(select_videos(files or [self.source]), CompressionOptions(**opts),
                              self.ffmpeg, self.cancel, events if events else lambda e: None)

    def test_batch_skips_nonvideos_continues_after_bad_file_and_never_overwrites(self):
        bad = self.root / '坏文件.mp4'
        bad.write_bytes(b'no video')
        existing = self.root / (self.source.stem + '_压缩.mp4')
        existing.write_bytes(b'keep me')
        result = self.compress([bad, self.source, self.root, self.source], max_height=1080)
        self.assertEqual([r.status for r in result.files], ['failed', 'ok'])
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(existing.read_bytes(), b'keep me')
        item = result.files[1]
        self.assertLess(item.after, item.before)
        self.assertEqual(Path(item.output).name, existing.stem + '_1.mp4')
        info = probe_video(self.ffmpeg, item.output)
        self.assertEqual((info.width, info.height, info.fps, info.has_audio), (540, 960, 24, False))
        self.assertFalse(list(self.root.glob('.lumipin-*')))

    def test_two_pass_portrait_and_size_cap(self):
        events = []
        item = self.compress(events=events.append, target_mb=1, max_height=480).files[0]
        self.assertEqual(item.status, 'ok', item.error)
        self.assertLessEqual(item.after, 1_000_000)
        self.assertTrue(any('第二遍' in e.get('message', '') for e in events))
        info = probe_video(self.ffmpeg, item.output)
        self.assertLessEqual(info.width, 480)
        self.assertLessEqual(info.height, 854)
        self.assertAlmostEqual(info.width / info.height, 9 / 16, places=2)
        self.assertFalse(list(self.root.glob('.lumipin-*')))
        small = self.compress([item.output], target_mb=1).files[0]
        self.assertEqual(small.status, 'skipped')
        self.assertFalse(small.output)

    def test_cancel_during_encoding_stops_queue_and_cleans_up(self):
        other = self.root / '下一个.avi'
        other.touch()

        def stop(event):
            if '压缩中' in event.get('message', ''):
                self.cancel.set()

        result = self.compress([self.source, other], events=stop)
        self.assertEqual([r.status for r in result.files], ['cancelled', 'cancelled'])
        self.assertEqual(set(self.root.iterdir()), {self.source, other})

    def test_failed_verification_and_timeout_publish_nothing(self):
        for method, error in [('verify_mp4', ValueError('校验失败')), ('run_process', TimeoutError('超时'))]:
            with self.subTest(method=method), patch('video_compress.' + method, side_effect=error):
                item = self.compress().files[0]
                self.assertEqual(item.status, 'failed')
                self.assertIn(str(error), item.error)
                self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_larger_or_over_budget_outputs_are_never_published(self):
        info = probe_video(self.ffmpeg, self.source)

        def encode(args, *_):
            if args[-1] != '-':
                with Path(args[-1]).open('wb') as fp:
                    fp.truncate(self.source.stat().st_size + 1)
            return 0, '', ''

        with patch('video_compress.run_process', side_effect=encode), \
             patch('video_compress.verify_mp4', return_value=replace(info, video_codec='h264')):
            self.assertEqual(self.compress().files[0].status, 'skipped')
            self.assertEqual(self.compress(target_mb=1).files[0].status, 'failed')
            self.assertEqual(list(self.root.iterdir()), [self.source])


if __name__ == '__main__':
    unittest.main()
