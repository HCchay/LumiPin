"""后台录制队列的时序、丢帧、预览合并与真实压缩存储。"""
import threading
import time
import unittest
from PIL import Image
from recording_session import RecordingSession


class SlowSink:
    def __init__(self):
        self.entered=threading.Event();self.release=threading.Event();self.frames=[];self.threads=[]
    def clear(self):self.frames.clear()
    def append(self,image):
        self.threads.append(threading.get_ident());self.entered.set();self.release.wait(2)
        self.frames.append(image.getpixel((0,0))[0])
    def finish(self):pass
    def close(self):pass
    def __len__(self):return len(self.frames)


class SessionTests(unittest.TestCase):
    def test_bounded_capture_and_encode_are_off_caller_thread_and_stop_drains(self):
        sink=SlowSink();threads=[];generated=[];notifications=[];enough=threading.Event()
        def capture():
            threads.append(threading.get_ident());generated.append(len(generated))
            if len(generated)>=10:enough.set()
            return Image.new('RGB',(8,8),(generated[-1],0,0))
        session=RecordingSession(sink,capture,fps=60,queue_frames=2,notify=lambda:notifications.append(1))
        session.start()
        try:
            self.assertTrue(sink.entered.wait(2));self.assertTrue(enough.wait(2))
            session.stop();sink.release.set()
            self.assertTrue(session.wait(3))
            self.assertNotIn(threading.get_ident(),threads+sink.threads)
            self.assertLessEqual(session.max_queued,2)
            self.assertGreater(session.dropped,0)
            self.assertEqual(len(session.frame_times),len(sink))
            self.assertEqual(sink.frames,sorted(set(sink.frames)))
            self.assertEqual(sink.frames[-1],generated[-1])
            self.assertEqual(len(notifications),1)
            self.assertIsNotNone(session.take_preview())
            self.assertEqual(session.error,'')
        finally:
            sink.release.set();session.cancel();session.wait(3)

    def test_stop_reports_stalled_capture_and_discards_its_late_frame(self):
        sink=SlowSink();entered=threading.Event();gate=threading.Event()
        def capture():
            entered.set();gate.wait(3)
            return Image.new('RGB',(8,8),'red')
        session=RecordingSession(sink,capture,stop_timeout=.1)
        try:
            session.start();self.assertTrue(entered.wait(1))
            session.stop()
            self.assertTrue(session.wait(1))
            self.assertIn('采集',session.error)
            self.assertEqual(len(sink),0)
            gate.set();session._capture_thread.join(1)
            self.assertEqual(len(sink),0)
        finally:
            gate.set();sink.release.set();session.cancel();session.wait(3)
