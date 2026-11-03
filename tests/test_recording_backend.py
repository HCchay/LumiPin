"""录屏后端按真实编解码结果选择；不以编码器名称列表推断可用性。"""
import importlib.util
import os
import shutil
import tempfile
import unittest
from PIL import Image
from recording_encoded import EncodedFrameStore


class EncoderChoiceTests(unittest.TestCase):
    def setUp(self):
        # 兼容性缓存写到每个用例自己的临时文件，不读写正式 userdata，也不受其他用例结果影响。
        import recording_backend
        from unittest.mock import patch
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        env=patch.dict(os.environ,{recording_backend.CACHE_ENV:os.path.join(folder.name,'encoder_cache.json')})
        env.start();self.addCleanup(env.stop)
        recording_backend._MEMORY.clear();self.addCleanup(recording_backend._MEMORY.clear)

    @unittest.skipUnless(shutil.which('ffmpeg'),'需要本机 FFmpeg')
    def test_invalid_program_falls_back_to_working_lossless_encoder(self):
        from recording_backend import choose_encoder
        # Python 不是 FFmpeg，实际启动失败必须被隔离，不能影响软件后端。
        import sys
        choice=choose_encoder((111,73),candidates=[sys.executable,shutil.which('ffmpeg')],
                              prefer_hardware=False,timeout=1)
        self.assertEqual(choice.codec,'ffv1')
        self.assertEqual(os.path.normcase(choice.executable),os.path.normcase(shutil.which('ffmpeg')))
        with tempfile.TemporaryDirectory() as folder:
            store=EncodedFrameStore(folder,reserve_bytes=0,ffmpeg=choice.executable,codec=choice.codec)
            try:
                original=Image.new('RGB',(111,73),(17,28,93))
                store.append(original);store.finish()
                self.assertEqual(store[0].tobytes(),original.tobytes())
            finally:store.close()

    def test_hardware_process_failure_automatically_uses_software(self):
        import subprocess,sys
        from unittest.mock import patch
        from recording_backend import choose_encoder
        original=subprocess.Popen;attempted=[]
        def fail_gpu(command,**kwargs):
            attempted.append('h264_nvenc' in command)
            if 'h264_nvenc' in command:command=[sys.executable,'-c','raise SystemExit(7)']
            return original(command,**kwargs)
        with patch('recording_encoded.subprocess.Popen',side_effect=fail_gpu):
            choice=choose_encoder((127,79),candidates=[shutil.which('ffmpeg')],timeout=1)
        self.assertIn(True,attempted)
        self.assertIn(False,attempted)
        self.assertEqual(choice.codec,'ffv1')
        self.assertIn('软件',choice.note)

    def test_cancel_during_probe_kills_only_owned_encoder_and_does_not_fallback(self):
        import subprocess,sys,threading,time
        from unittest.mock import patch
        from recording_backend import choose_encoder
        from task_control import TaskCancelled
        original=subprocess.Popen;children=[];errors=[]
        entered,cancel=threading.Event(),threading.Event()
        def stall(command,**kwargs):
            child=original([sys.executable,'-c','import time;time.sleep(60)'],**kwargs)
            children.append(child);entered.set();return child
        def run():
            try:choose_encoder((131,83),candidates=[shutil.which('ffmpeg')],cancel=cancel,timeout=3)
            except Exception as exc:errors.append(exc)
        thread=threading.Thread(target=run)
        with patch('recording_encoded.subprocess.Popen',side_effect=stall):
            try:
                thread.start();self.assertTrue(entered.wait(2))
                began=time.monotonic();cancel.set();thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertLess(time.monotonic()-began,2)
                self.assertEqual(len(children),1)
                self.assertIsInstance(errors[0],TaskCancelled)
                self.assertTrue(all(child.poll() is not None for child in children))
            finally:
                cancel.set();thread.join(5)
                for child in children:
                    if child.poll() is None:child.kill();child.wait()

    @unittest.skipUnless(importlib.util.find_spec('imageio_ffmpeg'),'需要 imageio-ffmpeg 依赖')
    def test_discovery_does_not_run_unbounded_external_version_check(self):
        from unittest.mock import patch
        from recording_backend import encoder_candidates
        with patch('imageio_ffmpeg.get_ffmpeg_exe',side_effect=AssertionError('不应执行无超时检查')):
            candidates=encoder_candidates()
        self.assertTrue(any('imageio_ffmpeg' in str(path) for path in candidates))

    def test_successful_probe_is_reused_without_starting_another_process(self):
        from unittest.mock import patch
        from recording_backend import choose_encoder
        path=shutil.which('ffmpeg')
        first=choose_encoder((139,87),candidates=[path],prefer_hardware=False)
        with patch('recording_encoded.subprocess.Popen',side_effect=AssertionError('重复启动探测')):
            second=choose_encoder((139,87),candidates=[path],prefer_hardware=False)
        self.assertEqual(first,second)

    @unittest.skipUnless(os.environ.get('LUMIPIN_TEST_NVENC_FFMPEG'),'需要明确指定兼容的硬件测试编码器')
    def test_real_hardware_is_selected_only_after_exact_round_trip(self):
        from recording_backend import choose_encoder
        path=os.environ['LUMIPIN_TEST_NVENC_FFMPEG']
        choice=choose_encoder((143,91),candidates=[path])
        self.assertEqual(choice.codec,'nvenc')
        self.assertEqual(choice.executable,path)
