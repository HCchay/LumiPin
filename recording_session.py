"""有界录屏流水线：采集与编码各自运行，界面只接收合并后的缩略预览。

已启动、尚未收尾的会话登记在模块级弱引用集合里，程序退出时由 cancel_live_sessions 统一取消。
"""
import queue
import threading
import time
import weakref
from PIL import Image
from task_control import TaskCancelled

QUEUE_SOFT_BYTES = 64*1024*1024   # 待编码队列的常规内存预算
QUEUE_HARD_BYTES = 192*1024*1024  # 无论帧数下限如何都不超过的内存上限
QUEUE_MIN_FRAMES = 4              # 切段或编码短暂繁忙时至少能缓冲的帧数
QUEUE_MAX_FRAMES = 8
PREVIEW_SIZE = (960, 540)
_LIVE_SESSIONS = weakref.WeakSet()  # 已启动的会话；会话收尾且不再被引用后自动移除
_LIVE_LOCK = threading.Lock()


def queue_frames_for(width, height):
    """按 RGBA 单帧估算队列长度：常规 4～8 帧，超大画面受硬上限约束，至少 1 帧。"""
    frame = max(1, int(width)*int(height)*4)
    frames = max(QUEUE_MIN_FRAMES, min(QUEUE_MAX_FRAMES, QUEUE_SOFT_BYTES//frame))
    return max(1, min(frames, QUEUE_HARD_BYTES//frame))


def _preview_image(image):
    """缩略预览直接按比例缩小，不先复制整帧；不需要缩小时复用原图（采集帧之后不再修改）。"""
    width, height = image.size
    scale = min(1.0, PREVIEW_SIZE[0]/width, PREVIEW_SIZE[1]/height)
    if scale >= 1:
        return image
    size = (max(1, round(width*scale)), max(1, round(height*scale)))
    return image.resize(size, Image.Resampling.BILINEAR, reducing_gap=2.0)


def cancel_live_sessions():
    """取消所有已启动、尚未收尾的录制会话（程序退出时使用），返回这些会话供调用方等待。

    取消后由各会话的工作线程关闭缓存、删除临时文件，与关闭录屏窗口时的处理一致。
    """
    with _LIVE_LOCK:
        sessions = [session for session in _LIVE_SESSIONS if not session.done]
    for session in sessions:
        try:
            session.cancel()
        except Exception:
            pass
    return sessions


class RecordingSession:
    def __init__(self, store, capture, *, fps=30, queue_frames=3, notify=None, finished=None,
                 close_capture=None, prepare=None, stop_timeout=2.0):
        self.store, self.capture = store, capture
        self.fps = max(1, min(60, float(fps)))
        self.notify, self.finished = notify, finished
        self.close_capture, self.prepare = close_capture, prepare
        self.queue_frames = max(1, int(queue_frames))
        self._queue = queue.Queue(maxsize=self.queue_frames)
        self._stop_timeout = max(.05, float(stop_timeout))
        self._stop_requested_at = None
        self._stop = threading.Event()
        self._abort = threading.Event()
        self._ready = threading.Event()
        self._captured = threading.Event()
        self._done = threading.Event()
        self._mail_lock = threading.Lock()
        self._final_lock = threading.Lock()  # 取消与工作线程收尾互斥，确定由谁关闭缓存
        self._finalized = False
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
        with _LIVE_LOCK:
            _LIVE_SESSIONS.add(self)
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
                    thumbnail = _preview_image(image)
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
            with self._final_lock:
                # 此后取消不再由本线程关闭缓存，cancel() 返回 False，调用方自行释放。
                self._finalized = True
                abort = self._abort.is_set()
            if abort:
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
        """放弃本次录制。返回 True 表示工作线程尚未收尾，会负责关闭缓存；
        返回 False 表示会话未启动或已收尾，缓存需由调用方释放。"""
        with self._final_lock:
            self._abort.set()
            owns = self._started and not self._finalized
        self.stop()
        if owns:
            interrupt = getattr(self.store, 'interrupt', None)
            if interrupt:
                interrupt()
        return owns

    def wait(self, timeout=None):
        return self._done.wait(timeout)

    def join(self, timeout=None):
        """等待采集和编码两个工作线程都退出（程序退出时使用），返回是否已全部退出。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        current = threading.current_thread()
        for thread in (getattr(self, '_capture_thread', None), getattr(self, '_encode_thread', None)):
            if thread is None or thread is current:
                continue
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        return True

    @property
    def done(self):
        return self._done.is_set()
