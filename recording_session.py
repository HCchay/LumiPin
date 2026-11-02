"""有界录屏流水线：采集与编码各自运行，界面只接收合并后的缩略预览。"""
import queue
import threading
import time
from PIL import Image
from task_control import TaskCancelled


class RecordingSession:
    def __init__(self, store, capture, *, fps=30, queue_frames=3, notify=None, finished=None,
                 close_capture=None, prepare=None, stop_timeout=2.0):
        self.store, self.capture = store, capture
        self.fps = max(1, min(60, float(fps)))
        self.notify, self.finished = notify, finished
        self.close_capture, self.prepare = close_capture, prepare
        self._queue = queue.Queue(maxsize=max(1, int(queue_frames)))
        self._stop_timeout = max(.05, float(stop_timeout))
        self._stop_requested_at = None
        self._stop = threading.Event()
        self._abort = threading.Event()
        self._ready = threading.Event()
        self._captured = threading.Event()
        self._done = threading.Event()
        self._mail_lock = threading.Lock()
        self._latest = None
        self._pending_notification = False
        self.frame_times = []
        self.error = ''
        self.dropped = 0
        self.max_queued = 0
        self.started_at = 0.0
        self._started = False

    def start(self):
        if self._started:
            raise RuntimeError('录制会话不能重复启动')
        self._started = True
        self._capture_thread = threading.Thread(target=self._capture, name='LumiRecordCapture', daemon=True)
        self._encode_thread = threading.Thread(target=self._encode, name='LumiRecordEncode', daemon=True)
        self._capture_thread.start()
        self._encode_thread.start()

    def _capture(self):
        try:
            self._ready.wait()
            self.started_at = time.perf_counter()
            next_frame = self.started_at
            while not self._stop.is_set():
                image = self.capture()
                stamp = time.perf_counter()
                if self._abort.is_set() or self._done.is_set():
                    break
                if image is not None and image.width > 0 and image.height > 0:
                    # 满队列时淘汰旧待编码帧，保持最近画面；实际时间戳保留停留时长。
                    try:
                        self._queue.put_nowait((stamp, image))
                    except queue.Full:
                        try:
                            self._queue.get_nowait()
                            self.dropped += 1
                        except queue.Empty:
                            pass
                        self._queue.put_nowait((stamp, image))
                    self.max_queued = max(self.max_queued, self._queue.qsize())
                next_frame = max(next_frame + 1/self.fps, stamp)
                self._stop.wait(max(0, next_frame-time.perf_counter()))
        except Exception as exc:
            if not self._stop.is_set():
                self.error = str(exc) or type(exc).__name__
            self._stop.set()
        finally:
            self._captured.set()

    def _encode(self):
        last_preview = 0.0
        try:
            self.store.clear()
            if self.prepare:
                self.prepare(self.store, self._stop)
            self._ready.set()
            while not self._abort.is_set():
                if self._captured.is_set() and self._queue.empty():
                    break
                try:
                    stamp, image = self._queue.get(timeout=.05)
                except queue.Empty:
                    stopped_at = self._stop_requested_at
                    if stopped_at is not None and time.monotonic()-stopped_at >= self._stop_timeout:
                        raise TimeoutError('屏幕采集停止等待超时')
                    continue
                self.store.append(image)
                self.frame_times.append(stamp)
                if stamp-last_preview >= .12 or len(self.frame_times) == 1:
                    last_preview = stamp
                    thumbnail = image.copy()
                    thumbnail.thumbnail((960,540), Image.Resampling.BILINEAR)
                    with self._mail_lock:
                        self._latest = (thumbnail, stamp, len(self.frame_times))
                        send = not self._pending_notification
                        self._pending_notification = True
                    if send and self.notify:
                        self.notify()
            if not self._abort.is_set():
                self.store.finish()
                if not self.frame_times and not self.error:
                    self.error = '未捕获到可用画面'
        except TaskCancelled:
            pass  # 用户在试编码期间停止，不继续试下一个后端。
        except Exception as exc:
            if not self._abort.is_set():
                self.error = str(exc) or type(exc).__name__
                # 磁盘不足发生在下一帧接收前时，已有待提交片段仍可完成。
                try:
                    self.store.finish()
                except Exception:
                    pass
        finally:
            self._stop.set()
            self._ready.set()
            if self.close_capture:
                try:
                    self.close_capture()
                except Exception:
                    pass
            remaining = self._stop_timeout
            if self._stop_requested_at is not None:
                remaining = max(0, self._stop_requested_at + self._stop_timeout - time.monotonic())
            if not self._captured.wait(remaining) and not self.error:
                self.error = '屏幕采集停止等待超时'
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            self.frame_times = self.frame_times[:len(self.store)]
            if self._abort.is_set():
                try:
                    self.store.close()
                except Exception as exc:
                    self.error = self.error or str(exc)
            self._done.set()
            if self.finished:
                try:
                    self.finished()
                except RuntimeError:
                    pass  # 录屏窗口已销毁，不投递旧结果。

    def take_preview(self):
        with self._mail_lock:
            value, self._latest = self._latest, None
            self._pending_notification = False
            return value

    def stop(self):
        if self._stop_requested_at is None:
            self._stop_requested_at = time.monotonic()
        self._stop.set()
        if self.close_capture:
            try:
                self.close_capture()
            except Exception as exc:
                self.error = self.error or str(exc)

    def cancel(self):
        self._abort.set()
        self.stop()
        interrupt = getattr(self.store, 'interrupt', None)
        if interrupt:
            interrupt()

    def wait(self, timeout=None):
        return self._done.wait(timeout)

    @property
    def done(self):
        return self._done.is_set()
