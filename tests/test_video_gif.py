"""只生成临时视频；真实 FFmpeg 转换及取消/超时/原子发布回归。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import threading
import unittest
from unittest.mock import patch
from PIL import Image
import video_gif as gif
from task_control import TaskCancelled


class GifEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = gif.resolve_ffmpeg()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='LumiGifTest-')
        self.root = Path(self.tmp.name)
        self.cancel = threading.Event()

    def tearDown(self):
        self.tmp.cleanup()

    def video(self, name='测试视频.mp4', width=96, height=64):
        path = self.root/name
        code, _, error = gif.run_process([self.ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', f'testsrc2=size={width}x{height}:rate=30', '-t', '0.6',
            '-c:v', 'mpeg4', '-y', str(path)], None, 15)
        self.assertEqual(code, 0, error)
        return path

    def assert_clean(self):
        self.assertFalse(list(self.root.glob('.lumipin-gif-*')))

    def test_selection_mixed_dedup_folders_and_missing(self):
        video = self.video()
        text = self.root/'说明.txt'
        text.touch()
        selection = gif.select_videos([video, text, video, self.root, self.root/'missing.mov'])
        self.assertEqual(selection.videos, (str(video),))
        self.assertEqual(len(selection.skipped), 3)

    def test_real_special_paths_30fps_no_upscale_and_two_stages(self):
        source = self.video("中文 空格 &'[]; 视频.MP4")
        events = []
        result = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(), self.ffmpeg, self.cancel, events.append)
        self.assertEqual(result.files[0].status, 'ok', result)
        target = source.with_suffix('.gif')
        gif.verify_gif(target)
        with Image.open(target) as image:
            self.assertEqual(image.size, (96, 64))
            self.assertGreater(image.n_frames, 10)
            delays = []
            for index in range(image.n_frames):
                image.seek(index)
                delays.append(image.info.get('duration', 0))
            self.assertTrue(25 <= sum(delays)/len(delays) <= 40)
        self.assertEqual({e['stage'] for e in events if 'stage' in e}, {'palette', 'encode'})
        self.assert_clean()

    def test_real_resize_only_smaller(self):
        source = self.video(width=320, height=160)
        result = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(max_width=120), self.ffmpeg, self.cancel)
        with Image.open(result.outputs[0]) as image:
            self.assertEqual(image.size, (120, 60))

    def test_default_collision_numbering_keeps_existing(self):
        source = self.video()
        old = source.with_suffix('.gif')
        old.write_bytes(b'old output must stay')
        first = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(), self.ffmpeg, self.cancel)
        second = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(), self.ffmpeg, self.cancel)
        self.assertEqual(Path(first.outputs[0]).name, '测试视频_1.gif')
        self.assertEqual(Path(second.outputs[0]).name, '测试视频_2.gif')
        self.assertEqual(old.read_bytes(), b'old output must stay')
        self.assert_clean()

    def test_explicit_overwrite_publishes_validated_gif(self):
        source = self.video()
        old = source.with_suffix('.gif')
        old.write_bytes(b'old')
        result = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(overwrite=True), self.ffmpeg, self.cancel)
        self.assertEqual(result.outputs, (str(old),))
        gif.verify_gif(old)
        self.assert_clean()

    def test_individual_failure_does_not_stop_next_video(self):
        bad = self.root/'损坏.mp4'
        bad.write_bytes(b'broken')
        old = bad.with_suffix('.gif')
        old.write_bytes(b'keep')
        good = self.video('正常.mp4')
        result = gif.convert_batch(gif.select_videos([bad, good]), gif.GifOptions(overwrite=True), self.ffmpeg, self.cancel)
        self.assertEqual([r.status for r in result.files], ['failed', 'ok'])
        self.assertEqual(old.read_bytes(), b'keep')
        self.assertTrue(result.files[0].error)
        self.assert_clean()

    def test_cancel_at_second_file_preserves_first_success(self):
        first, second = self.video('first.mp4'), self.video('second.mp4')
        def progress(event):
            if event['index'] == 1 and event.get('stage') == 'encode':
                self.cancel.set()
        result = gif.convert_batch(gif.select_videos([first, second]), gif.GifOptions(), self.ffmpeg, self.cancel, progress)
        self.assertEqual([r.status for r in result.files], ['ok', 'cancelled'])
        self.assertTrue(first.with_suffix('.gif').exists())
        self.assertFalse(second.with_suffix('.gif').exists())
        self.assert_clean()

    def test_validation_failure_never_replaces_old_output(self):
        source = self.video()
        old = source.with_suffix('.gif')
        old.write_bytes(b'keep')
        with patch('video_gif.verify_gif', side_effect=ValueError('invalid GIF')):
            result = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(overwrite=True), self.ffmpeg, self.cancel)
        self.assertEqual(result.files[0].status, 'failed')
        self.assertEqual(old.read_bytes(), b'keep')
        self.assert_clean()

    def test_timeout_kills_only_own_process_and_cleans_partial(self):
        source = self.video()
        old = source.with_suffix('.gif')
        old.write_bytes(b'keep')
        def commands(ffmpeg, source, temporary, palette, options):
            script = 'import pathlib,sys,time;pathlib.Path(sys.argv[1]).write_bytes(b"partial");time.sleep(30)'
            return ([sys.executable, '-c', script, str(temporary)], [sys.executable, '-c', 'pass'])
        processes = []
        real_popen = gif.subprocess.Popen
        def launch(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        with patch('video_gif.build_commands', side_effect=commands), patch('video_gif.subprocess.Popen', side_effect=launch):
            result = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(timeout=1, overwrite=True), self.ffmpeg, self.cancel)
        self.assertEqual(result.files[0].status, 'failed')
        self.assertIn('超时', result.files[0].error)
        self.assertTrue(all(p.poll() is not None for p in processes))
        self.assertEqual(old.read_bytes(), b'keep')
        self.assert_clean()

    def test_mid_process_cancellation_and_bounded_log(self):
        timer = threading.Timer(.25, self.cancel.set)
        timer.start()
        try:
            with self.assertRaises(TaskCancelled):
                gif.run_process([sys.executable, '-c', 'import time;time.sleep(30)'], self.cancel, 5)
        finally:
            timer.cancel()
        code, out, error = gif.run_process([sys.executable, '-c',
            'import sys;sys.stdout.write("x"*200000);sys.stderr.write("y"*200000)'], None, 5)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out), 32768)
        self.assertLessEqual(len(error), 32768)

    def test_two_passes_share_one_file_timeout(self):
        source = self.video()
        real_run = gif.run_process
        def commands(ffmpeg, source, temporary, palette, options):
            return ([sys.executable, '-c', 'import time;time.sleep(1.2)'],
                    [sys.executable, '-c', 'import time;time.sleep(30)'])
        def execute(args, *rest, **kwargs):
            if Path(args[0]).stem.lower() == 'ffprobe':
                return 0, '{"format":{"duration":"0.6"}}', ''
            return real_run(args, *rest, **kwargs)
        with patch('video_gif.build_commands', side_effect=commands), \
                patch('video_gif.run_process', side_effect=execute) as run:
            result = gif.convert_batch(gif.select_videos([source]), gif.GifOptions(timeout=3), self.ffmpeg, self.cancel)
        self.assertEqual(result.files[0].status, 'failed')
        self.assertIn('超时', result.files[0].error)
        calls = [call for call in run.call_args_list if call.args[0][0] == sys.executable]
        self.assertEqual(len(calls), 2)
        self.assertLess(calls[1].args[2], calls[0].args[2]-1.0)
        self.assert_clean()

    def test_publish_parallel_commit_time_collision(self):
        source = self.root/'same.mp4'
        a, b = self.root/'one.tmp', self.root/'two.tmp'
        a.write_bytes(b'first')
        b.write_bytes(b'second')
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(gif.publish_gif, temp, source) for temp in (a, b)]
            outputs = [Path(f.result(timeout=3)) for f in futures]
        self.assertEqual(len(set(outputs)), 2)
        self.assertEqual({p.read_bytes() for p in outputs}, {b'first', b'second'})

    def test_missing_ffmpeg_does_not_download_or_launch(self):
        with patch('video_gif.ffmpeg_candidates', return_value=iter([self.root/'missing.exe'])), \
                patch('video_gif.run_process') as execute:
            with self.assertRaisesRegex(ValueError, '不会自动下载'):
                gif.resolve_ffmpeg()
            execute.assert_not_called()

    def test_executable_validation_and_argument_array(self):
        self.assertEqual(gif.resolve_ffmpeg(self.ffmpeg), self.ffmpeg)
        for options in (gif.GifOptions(fps=0), gif.GifOptions(max_width=-1), gif.GifOptions(timeout=86401)):
            with self.assertRaises(ValueError):
                options.validate()
        commands = gif.build_commands(self.ffmpeg, "中文 & 'a.mp4", 'out.gif', 'palette.png', gif.GifOptions())
        for command in commands:
            self.assertIn('-nostdin', command)
            self.assertEqual(command[command.index('-i')+1], "中文 & 'a.mp4")
        self.assertIn('palettegen=stats_mode=diff', commands[0][commands[0].index('-vf')+1])
        self.assertIn('dither=bayer:bayer_scale=5:diff_mode=rectangle', commands[1][commands[1].index('-filter_complex')+1])


if __name__ == '__main__':
    unittest.main(verbosity=2)
