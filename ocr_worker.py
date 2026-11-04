"""OCR 工作进程监管：串行复用、总时限、可取消、空闲回收、预热及父进程退出清理。"""
import atexit
import math
import os
from pathlib import Path
import sys
import threading
import time
import traceback
import uuid

import app_paths
from task_control import TaskCancelled, check_cancelled
from worker_process import BoundedLog, WorkerProcess as _Child
from ocr_protocol import (
    VERSION, MAX_HEADER_BYTES, MAX_RESULT_BYTES, encode_json,
    read_json, validate_pixels, write_frame,
)

DEFAULT_TIMEOUT = 60.0
DEFAULT_IDLE_SECONDS = 300.0
MIN_IDLE_SECONDS = 30.0
MAX_IDLE_SECONDS = 3600.0
PREWARM_DEBOUNCE_SECONDS = 10.0
CLOSE_WAIT_SECONDS = 0.2
HOST_SCRIPT = Path(__file__).with_name("ocr_worker_host.py")
# 与 main.py 的 error.log 同目录；单文件上限 1 MiB，另保留一份 .1 旧日志。
LOG_PATH = app_paths.data_dir() / "ocr_worker.log"


def _reap(children):
    for child in children:
        child.close()  # WorkerProcess.close 每步自带兜底，不会抛出。


class OcrWorker:
    def __init__(self, timeout=DEFAULT_TIMEOUT, idle_seconds=DEFAULT_IDLE_SECONDS, command=None,
                 queue_timeout=None, log_path=None):
        if timeout <= 0 or idle_seconds <= 0:
            raise ValueError("OCR 超时和空闲回收时间必须大于零")
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        self.command = command or [str(python), "-B", str(HOST_SCRIPT)]
        self.timeout = timeout
        self.idle_seconds = idle_seconds
        # 排队只受取消、关闭和这个宽松上限约束；识别时限从拿到执行权后才开始计算。
        self.queue_timeout = queue_timeout if queue_timeout and queue_timeout > 0 else timeout * 2
        self.log_path = log_path
        self._request_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._child = None
        self._retiring = None
        self._idle_timer = None
        self._idle_generation = 0
        self._busy = False
        self._warm = False

    @property
    def pid(self):
        with self._state_lock:
            return self._child.proc.pid if self._child else None

    @property
    def busy(self):
        return self._request_lock.locked()

    @property
    def warm(self):
        with self._state_lock:
            return self._warm and self._child is not None and self._child is not self._retiring

    def _check(self, cancel, deadline):
        check_cancelled(cancel)
        if self._closed.is_set():
            raise TaskCancelled()
        if time.monotonic() >= deadline:
            raise TimeoutError(f"识别超过 {self.timeout:g} 秒，已停止等待；请缩小截图后重试")

    def _acquire(self, cancel):
        """排队等待执行权：只响应取消、关闭和排队上限，此阶段从不回收热进程。"""
        limit = time.monotonic() + self.queue_timeout
        while not self._request_lock.acquire(timeout=.03):
            check_cancelled(cancel)
            if self._closed.is_set():
                raise TaskCancelled()
            if time.monotonic() >= limit:
                raise TimeoutError(f"OCR 正忙，排队超过 {self.queue_timeout:g} 秒；请稍后重试")

    def _begin(self):
        with self._state_lock:
            self._busy = True
            self._idle_generation += 1
            if self._idle_timer:
                self._idle_timer.cancel()
                self._idle_timer = None

    def _finish(self):
        try:
            with self._state_lock:
                self._busy = False
                self._schedule_idle()
        finally:
            self._request_lock.release()

    def _schedule_idle(self):
        # 调用方持有状态锁；识别与预热结束后都从这里重新开始空闲计时。
        if self._idle_timer:
            self._idle_timer.cancel()
            self._idle_timer = None
        child = self._child
        if child is None or child is self._retiring or self._busy or self._closed.is_set():
            return
        self._idle_generation += 1
        self._idle_timer = threading.Timer(self.idle_seconds, self._idle_expired,
                                           (child, self._idle_generation))
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def set_idle_seconds(self, seconds):
        if seconds <= 0:
            raise ValueError("OCR 空闲回收时间必须大于零")
        with self._state_lock:
            self.idle_seconds = seconds
            if self._idle_timer is not None:
                self._schedule_idle()  # 已在空闲计时：按新时长重新计时。

    def _ensure_child(self):
        with self._state_lock:
            if self._closed.is_set():
                raise TaskCancelled()
            if self._child is None or self._child is self._retiring:
                self._child = _Child(self.command, log_path=self.log_path)
                self._warm = False
            return self._child

    def _discard(self, child):
        """同步回收交换中断或协议异常的进程；只在它仍是当前进程时清空引用。"""
        child.close()
        with self._state_lock:
            if self._child is child:
                self._child = None
                self._warm = False
            if self._retiring is child:
                self._retiring = None

    def _note_warm(self, child, result):
        with self._state_lock:
            if self._child is child:
                self._warm = bool(result.get("warm"))

    def _idle_expired(self, child, generation):
        with self._state_lock:
            if self._busy or self._child is not child or generation != self._idle_generation:
                return
            self._idle_timer = None
            self._retiring = child
            self._warm = False
        try:
            child.close()  # 在锁外等待进程退出，不阻塞同时到来的请求或界面线程。
        finally:
            with self._state_lock:
                if self._child is child:
                    self._child = None
                if self._retiring is child:
                    self._retiring = None

    def _exchange(self, child, request, pixels, cancel, deadline):
        done, box = threading.Event(), {}
        def communicate():
            try:
                if not child.ready:
                    ready = read_json(child.proc.stdout, MAX_HEADER_BYTES)
                    if not isinstance(ready, dict) or ready.get("ready") != VERSION or ready.get("pid") != child.proc.pid:
                        raise ValueError("OCR 工作进程握手失败")
                    child.ready = True
                write_frame(child.proc.stdin, encode_json(request))
                write_frame(child.proc.stdin, pixels)
                result = read_json(child.proc.stdout, MAX_RESULT_BYTES)
                if not isinstance(result, dict) or result.get("id") != request["id"]:
                    raise ValueError("OCR 返回的请求编号不匹配")
                box["result"] = result
            except Exception as exc:
                box["error"] = exc
            finally:
                done.set()
        # 管道写入/读取也可能卡住，不能把超时仅加在等待识别结果之后。
        child.thread = threading.Thread(target=communicate, daemon=True, name="LumiOcrPipe")
        child.thread.start()
        try:
            while not done.wait(.03):
                self._check(cancel, deadline)
        except BaseException:
            # 交换已开始却没有完整结束，管道里可能残留半帧数据，只能回收这个进程。
            if not (done.is_set() and "result" in box):
                self._discard(child)
            raise
        if "error" in box:
            self._discard(child)
            raise box["error"]
        # 结果已完整读回、管道状态干净：此时取消只放弃结果，保留热进程。
        check_cancelled(cancel)
        if self._closed.is_set():
            raise TaskCancelled()
        return box["result"]

    def recognize(self, pixels, width, height, stride, pixel_format="RGBA", language="auto", cancel=None, operation="layout"):
        validate_pixels(pixels, width, height, stride, pixel_format)
        self._acquire(cancel)
        try:
            # 拿到执行权后才开始计时，排队等待不挤占本次识别的时限。
            deadline = time.monotonic() + self.timeout
            self._begin()
            request = dict(version=VERSION, id=uuid.uuid4().hex, width=width, height=height,
                           stride=stride, format=pixel_format, language=language, operation=operation)
            for attempt in range(2):
                self._check(cancel, deadline)
                child = self._ensure_child()
                try:
                    result = self._exchange(child, request, pixels, cancel, deadline)
                except (OSError, EOFError, ValueError) as exc:
                    # TimeoutError 是 OSError 的子类；超时不重试，避免等待时间翻倍。
                    if isinstance(exc, TimeoutError):
                        raise
                    if attempt:
                        raise RuntimeError("OCR 工作进程异常，已回收；请重试") from exc
                    continue  # OCR 无外部写入副作用，断管/崩溃在总时限内仅重试一次。
                if not result.get("ok"):
                    # 工作进程明确报告的识别失败不影响进程本身，保留热缓存。
                    self._note_warm(child, result)
                    raise RuntimeError(result.get("error") or "OCR 识别失败")
                if not isinstance(result.get("text"), str) or not isinstance(result.get("blocks"), list):
                    self._discard(child)
                    raise RuntimeError("OCR 工作进程返回无效结果")
                self._note_warm(child, result)
                return result["text"], result["blocks"]
        finally:
            self._finish()

    def warmup(self):
        """预热：空闲且未热时拉起进程并加载模型；正忙、已热或已关闭时直接返回 False。"""
        if self._closed.is_set() or not self._request_lock.acquire(blocking=False):
            return False
        try:
            if self.warm:
                return False
            deadline = time.monotonic() + self.timeout
            self._begin()
            child = self._ensure_child()
            result = self._exchange(child, dict(version=VERSION, id=uuid.uuid4().hex, operation="warmup"),
                                    b"", None, deadline)
            self._note_warm(child, result)
            return bool(result.get("ok"))
        finally:
            self._finish()  # 预热同样计入空闲回收。

    def close(self):
        """关闭并回收进程：调用线程只做标记与结束进程树，等待与清理交给后台线程。"""
        self._closed.set()
        with self._state_lock:
            timer, self._idle_timer = self._idle_timer, None
            children = list(dict.fromkeys(c for c in (self._child, self._retiring) if c is not None))
            self._child = self._retiring = None
            self._warm = False
        if timer:
            timer.cancel()
        if not children:
            return
        for child in children:
            child.kill()  # 关闭 Job 即结束整棵进程树，即使后台清理来不及完成也不会留下孤儿进程。
        reaper = threading.Thread(target=_reap, args=(children,), daemon=True, name="LumiOcrReap")
        reaper.start()
        reaper.join(CLOSE_WAIT_SECONDS)  # 常见情况下顺手清理完毕；慢时不再阻塞调用线程。


_shared = None
_shared_lock = threading.Lock()
_shutting_down = False
_idle_seconds = DEFAULT_IDLE_SECONDS
_prewarm_lock = threading.Lock()
_prewarm_thread = None
_prewarm_last = None


def _log_failure(message):
    BoundedLog(LOG_PATH).note(f"{message}\n{traceback.format_exc()}")


def idle_seconds_from(value, default=DEFAULT_IDLE_SECONDS):
    """把配置值换算为空闲回收秒数：非法值用默认值，合法值限定在 30～3600 秒。"""
    if isinstance(value, bool):
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(seconds):
        return default
    return min(MAX_IDLE_SECONDS, max(MIN_IDLE_SECONDS, seconds))


def configure(config=None, idle_seconds=None):
    """由界面层在读取或保存设置后调用（读取 OCR.IdleSeconds）；本模块不自行读取配置文件。"""
    global _idle_seconds
    value = idle_seconds
    if value is None and config is not None:
        try:
            value = config.get("OCR.IdleSeconds", DEFAULT_IDLE_SECONDS)
        except Exception:
            value = DEFAULT_IDLE_SECONDS
    seconds = idle_seconds_from(value)
    with _shared_lock:
        _idle_seconds = seconds
        worker = _shared
    if worker is not None:
        worker.set_idle_seconds(seconds)
    return seconds


def shared_worker():
    global _shared
    with _shared_lock:
        if _shutting_down:
            raise TaskCancelled()
        if _shared is None:
            _shared = OcrWorker(idle_seconds=_idle_seconds, log_path=LOG_PATH)
        return _shared


def _prewarm_run(worker):
    try:
        worker.warmup()
    except TaskCancelled:
        pass
    except Exception:
        _log_failure("OCR 预热失败")


def prewarm():
    """在用户明确要识字前调用：后台拉起进程并加载模型；幂等、去抖，从不阻塞调用线程。

    返回 True 表示已安排后台预热；已热、正忙、去抖窗口内、正在退出或进程内回退模式下返回 False。
    """
    global _prewarm_thread, _prewarm_last
    if os.environ.get("LUMIPIN_INPROC_WORKER") == "1":
        return False  # 回退模式下不提前把 ONNX 运行库载入界面进程。
    with _prewarm_lock:
        if _shutting_down:
            return False
        if _prewarm_thread is not None and _prewarm_thread.is_alive():
            return False
        now = time.monotonic()
        if _prewarm_last is not None and now - _prewarm_last < PREWARM_DEBOUNCE_SECONDS:
            return False
        try:
            worker = shared_worker()
        except TaskCancelled:
            return False
        if worker.busy or worker.warm:
            return False
        _prewarm_last = now
        _prewarm_thread = threading.Thread(target=_prewarm_run, args=(worker,), daemon=True,
                                           name="LumiOcrPrewarm")
        _prewarm_thread.start()
        return True


def recognize(*args, cancel=None, **kwargs):
    if os.environ.get("LUMIPIN_INPROC_WORKER") == "1":
        # 明确回退开关；进程内的原生推理不能被强行中断，只做协作取消。
        import ocr_engine
        check_cancelled(cancel)
        operation = kwargs.pop("operation", "layout")
        if operation == "layout":
            result = ocr_engine.recognize(*args, **kwargs)
        else:
            image = ocr_engine.image_from_pixels(*args)
            result = (ocr_engine.OcrEngine.recognize_image_text(image), []) if operation == "text" else ocr_engine.OcrEngine.recognize_with_layout_rapidocr(image)
        check_cancelled(cancel)
        return result
    return shared_worker().recognize(*args, cancel=cancel, **kwargs)


def shutdown():
    global _shutting_down
    with _shared_lock:
        _shutting_down = True
        worker = _shared
    if worker:
        worker.close()


atexit.register(shutdown)
