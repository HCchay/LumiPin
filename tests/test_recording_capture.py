"""DDA 输出映射与跨屏回退，不操作真实桌面。"""
import unittest


class CaptureMappingTests(unittest.TestCase):
    def test_negative_desktop_coordinates_map_to_correct_adapter_output(self):
        from recording_capture import DesktopOutput, select_output
        left=DesktopOutput(1,2,'left',(-2560,0,0,1440),1)
        main=DesktopOutput(0,0,'main',(0,0,1920,1080),1)
        selected=select_output((-2400,30,320,180),[main,left])
        self.assertEqual(selected.output,left)
        self.assertEqual(selected.offset,(160,30))
        self.assertEqual(selected.size,(320,180))

    def test_spanning_rotated_or_unmapped_area_requires_fallback(self):
        from recording_capture import DesktopOutput, select_output
        outputs=[DesktopOutput(0,0,'left',(-1920,0,0,1080),1),
                 DesktopOutput(0,1,'main',(0,0,1920,1080),1),
                 DesktopOutput(1,0,'portrait',(1920,0,3000,1920),2)]
        self.assertIsNone(select_output((-10,0,20,20),outputs))
        self.assertIsNone(select_output((2000,20,100,100),outputs))
        self.assertIsNone(select_output((4000,20,100,100),outputs))
        self.assertEqual(select_output((1800,980,120,100),outputs).output.index,1)
        with self.assertRaises(ValueError):select_output((0,0,0,100),outputs)


class DdaPipeTests(unittest.TestCase):
    def test_partial_pipe_reads_keep_pixels_exact_and_close_stops_owned_process(self):
        import subprocess,sys
        from unittest.mock import patch
        from recording_capture import DesktopOutput, CaptureArea, DdaStream
        original=subprocess.Popen;children=[]
        script=("import sys; a=bytes([3,2,1,255])*40; "
                "[(sys.stdout.buffer.write(a[i:i+13]),sys.stdout.buffer.flush()) for i in range(0,len(a),13)]; "
                "sys.stdin.buffer.read(1); sys.stdout.buffer.write(bytes([9,8,7,255])*40);sys.stdout.buffer.flush(); "
                "sys.stdin.buffer.read(1)")
        def producer(command,**kwargs):
            self.assertIn('d3d11va=desktop:1',command)
            self.assertTrue(any('output_idx=2' in arg for arg in command))
            kwargs['stdin']=subprocess.PIPE
            child=original([sys.executable,'-u','-c',script],**kwargs)
            children.append(child);return child
        area=CaptureArea(DesktopOutput(1,2,'test',(0,0,100,100)),(4,6),(8,5))
        stream=DdaStream('ffmpeg',area,30,timeout=1)
        try:
            with patch('recording_capture.subprocess.Popen',side_effect=producer):
                first=stream.read()
                self.assertEqual(first.size,(8,5))
                self.assertEqual(first.getpixel((7,4)),(1,2,3))
                children[0].stdin.write(b'x');children[0].stdin.flush()
                second=stream.read()
                self.assertEqual(second.getpixel((0,0)),(7,8,9))
        finally:
            stream.close();self.assertTrue(stream.wait(3))
        self.assertTrue(all(child.poll() is not None for child in children))

    def test_stalled_capture_times_out_and_can_be_closed_immediately(self):
        import subprocess,sys,time
        from unittest.mock import patch
        from recording_capture import DesktopOutput, CaptureArea, DdaStream
        original=subprocess.Popen;children=[]
        def producer(command,**kwargs):
            child=original([sys.executable,'-c','import time;time.sleep(60)'],**kwargs)
            children.append(child);return child
        area=CaptureArea(DesktopOutput(0,0,'test',(0,0,100,100)),(0,0),(8,5))
        stream=DdaStream('ffmpeg',area,30,timeout=.15)
        try:
            with patch('recording_capture.subprocess.Popen',side_effect=producer):
                with self.assertRaises(TimeoutError):stream.read()
            began=time.monotonic();stream.close()
            self.assertLess(time.monotonic()-began,.1)
            self.assertTrue(stream.wait(3))
            self.assertTrue(all(child.poll() is not None for child in children))
        finally:stream.close();stream.wait(3)


class CaptureFallbackTests(unittest.TestCase):
    def test_cross_screen_uses_entire_original_rectangle_without_spawning_dda(self):
        from unittest.mock import Mock,patch
        from PIL import Image
        from recording_capture import DesktopOutput, DesktopCapture
        outputs=[DesktopOutput(0,0,'left',(-1920,0,0,1080)),DesktopOutput(0,1,'main',(0,0,1920,1080))]
        fallback=Mock(return_value=Image.new('RGB',(20,20),'blue'))
        source=DesktopCapture((-10,0,20,20),30,fallback,outputs=outputs,ffmpeg='ffmpeg')
        try:
            with patch('recording_capture.subprocess.Popen',side_effect=AssertionError('跨屏不应启动 DDA')):
                self.assertEqual(source().getpixel((0,0)),(0,0,255))
            fallback.assert_called_once_with(-10,0,20,20)
            self.assertEqual(source.backend,'gdi')
        finally:source.close()

    def test_dda_failure_after_first_frame_falls_back_once_and_keeps_dimensions(self):
        import subprocess,sys
        from unittest.mock import Mock,patch
        from PIL import Image
        from recording_capture import DesktopOutput, DesktopCapture
        original=subprocess.Popen;children=[]
        def producer(command,**kwargs):
            script="import sys;sys.stdout.buffer.write(bytes([3,2,1,255])*40);sys.stdout.buffer.flush()"
            child=original([sys.executable,'-u','-c',script],**kwargs)
            children.append(child);return child
        fallback=Mock(return_value=Image.new('RGB',(8,5),'blue'))
        source=DesktopCapture((4,6,8,5),30,fallback,
            outputs=[DesktopOutput(0,0,'main',(0,0,100,100))],ffmpeg='ffmpeg')
        try:
            with patch('recording_capture.subprocess.Popen',side_effect=producer):
                self.assertEqual(source().getpixel((0,0)),(1,2,3))
                self.assertEqual(source().getpixel((0,0)),(0,0,255))
                self.assertEqual(source().size,(8,5))
            self.assertEqual(len(children),1)
            self.assertEqual(source.backend,'gdi')
            self.assertTrue(source.fallback_reason)
            self.assertEqual(fallback.call_count,2)
        finally:source.close();self.assertTrue(source.wait(3))

class CaptureFlowControlTests(unittest.TestCase):
    def test_slow_consumer_receives_latest_frame_instead_of_old_queue(self):
        import subprocess,sys,tempfile,time
        from pathlib import Path
        from unittest.mock import patch
        from recording_capture import DesktopOutput,CaptureArea,DdaStream
        original=subprocess.Popen;children=[]
        with tempfile.TemporaryDirectory() as folder:
            marker=Path(folder)/'produced.txt'
            script=("import sys;from pathlib import Path;"
                    "sys.stdout.buffer.write(bytes([0,0,0,255])*4096);sys.stdout.buffer.flush();"
                    "sys.stdin.buffer.read(1);"
                    "[(sys.stdout.buffer.write(bytes([i%256,0,0,255])*4096),sys.stdout.buffer.flush()) for i in range(1,1000)];"
                    f"Path({str(marker)!r}).write_text('ready');sys.stdin.buffer.read(1)")
            def producer(command,**kwargs):
                kwargs['stdin']=subprocess.PIPE
                child=original([sys.executable,'-u','-c',script],**kwargs)
                children.append(child);return child
            stream=DdaStream('ffmpeg',CaptureArea(DesktopOutput(0,0,'test',(0,0,100,100)),(0,0),(64,64)),timeout=2)
            try:
                with patch('recording_capture.subprocess.Popen',side_effect=producer):
                    self.assertEqual(stream.read().getpixel((0,0)),(0,0,0))
                    children[0].stdin.write(b'x');children[0].stdin.flush()
                    deadline=time.monotonic()+3
                    while not marker.exists() and time.monotonic()<deadline:time.sleep(.01)
                    self.assertTrue(marker.exists())
                    time.sleep(.05)  # 模拟编码消费者短暂繁忙，不读取采集画面。
                    self.assertEqual(stream.read().getpixel((0,0)),(0,0,231))
            finally:stream.close();self.assertTrue(stream.wait(3))

    def test_close_during_wait_does_not_switch_to_gdi_or_leave_child_running(self):
        import subprocess,sys,threading,time
        from unittest.mock import Mock,patch
        from recording_capture import DesktopOutput,DesktopCapture
        from task_control import TaskCancelled
        original=subprocess.Popen;children=[];errors=[]
        entered=threading.Event()
        def producer(command,**kwargs):
            child=original([sys.executable,'-c','import time;time.sleep(60)'],**kwargs)
            children.append(child);entered.set();return child
        fallback=Mock(side_effect=AssertionError('关闭后不能回退采集'))
        source=DesktopCapture((0,0,64,64),30,fallback,
            outputs=[DesktopOutput(0,0,'test',(0,0,100,100))],ffmpeg='ffmpeg')
        def run():
            try:source()
            except Exception as exc:errors.append(exc)
        thread=threading.Thread(target=run)
        try:
            with patch('recording_capture.subprocess.Popen',side_effect=producer):
                thread.start();self.assertTrue(entered.wait(2))
                began=time.monotonic();source.close()
                self.assertLess(time.monotonic()-began,.1)
                thread.join(2);self.assertFalse(thread.is_alive())
                self.assertTrue(source.wait(3))
            self.assertIsInstance(errors[0],TaskCancelled)
            fallback.assert_not_called()
            self.assertTrue(all(child.poll() is not None for child in children))
        finally:source.close();thread.join(3);source.wait(3)
