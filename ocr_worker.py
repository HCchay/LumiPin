"""OCR 工作进程监管：串行复用、总时限、可取消、空闲回收及父进程退出清理。"""
import atexit
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from task_control import TaskCancelled, check_cancelled
from ocr_protocol import (
    VERSION, MAX_HEADER_BYTES, MAX_RESULT_BYTES, encode_json,
    read_json, validate_pixels, write_frame,
)

DEFAULT_TIMEOUT = 60.0
DEFAULT_IDLE_SECONDS = 300.0
HOST_SCRIPT = Path(__file__).with_name("ocr_worker_host.py")


class _Child:
    def __init__(self, command):
        self.directory = tempfile.TemporaryDirectory(prefix="lumipin-ocr-")
        self.job = None
        self.thread = None
        self.ready = False
        self.proc = None
        env = dict(os.environ, OPENBLAS_NUM_THREADS="1", PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", TMP=self.directory.name,
                   TEMP=self.directory.name, TMPDIR=self.directory.name)
        try:
            # 挂起创建并先加入专属 Job；WinRT 的 PowerShell 后代也随 OCR 一起回收。
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=0, env=env,
                                         cwd=str(HOST_SCRIPT.parent),
                                         creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            from spine_export import _WindowsJob  # 只复用已有进程树容器，不执行 Spine 动作。
            self.job = _WindowsJob(self.proc)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.job:
            self.job.close()
            self.job = None
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=3)
            if self.thread and self.thread is not threading.current_thread():
                self.thread.join(timeout=1)
            for pipe in (self.proc.stdin, self.proc.stdout):
                if pipe:
                    pipe.close()
        self.directory.cleanup()


class OcrWorker:
    def __init__(self, timeout=DEFAULT_TIMEOUT, idle_seconds=DEFAULT_IDLE_SECONDS, command=None):
        if timeout <= 0 or idle_seconds <= 0:
            raise ValueError("OCR 超时和空闲回收时间必须大于零")
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        self.command = command or [str(python), "-B", str(HOST_SCRIPT)]
        self.timeout = timeout
        self.idle_seconds = idle_seconds
        self._request_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._child = None
        self._idle_timer = None
        self._idle_generation = 0
        self._busy = False

    @property
    def pid(self):
        with self._state_lock:
            return self._child.proc.pid if self._child else None

    def _check(self, cancel, deadline):
        check_cancelled(cancel)
        if self._closed.is_set():
            raise TaskCancelled()
        if time.monotonic() >= deadline:
            raise TimeoutError(f"识别超过 {self.timeout:g} 秒，已停止等待；请缩小截图后重试")

    def _drop_child(self):
        # 调用方持有状态锁，避免空闲计时器回收新请求正在复用的进程。
        if self._child:
            child, self._child = self._child, None
            child.close()

    def _idle_expired(self, child, generation):
        with self._state_lock:
            if not self._busy and self._child is child and generation == self._idle_generation:
                self._idle_timer = None
                self._drop_child()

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
        while not done.wait(.03):
            self._check(cancel, deadline)
        self._check(cancel, deadline)
        if "error" in box:
            raise box["error"]
        return box["result"]

    def recognize(self, pixels, width, height, stride, pixel_format="RGBA", language="auto", cancel=None, operation="layout"):
        validate_pixels(pixels, width, height, stride, pixel_format)
        deadline = time.monotonic() + self.timeout
        while not self._request_lock.acquire(timeout=.03):
            self._check(cancel, deadline)
        try:
            self._check(cancel, deadline)
            with self._state_lock:
                self._busy = True
                self._idle_generation += 1
                if self._idle_timer:
                    self._idle_timer.cancel()
                    self._idle_timer = None
            request = dict(version=VERSION, id=uuid.uuid4().hex, width=width, height=height,
                           stride=stride, format=pixel_format, language=language, operation=operation)
            for attempt in range(2):
                self._check(cancel, deadline)
                with self._state_lock:
                    self._check(cancel, deadline)
                    if self._child is None:
                        self._child = _Child(self.command)
                    child = self._child
                try:
                    result = self._exchange(child, request, pixels, cancel, deadline)
                except (OSError, EOFError, ValueError) as exc:
                    # TimeoutError 是 OSError 的子类；超时不重试，避免等待时间翻倍。
                    if isinstance(exc, TimeoutError):
                        raise
                    with self._state_lock:
                        self._drop_child()
                    if attempt:
                        raise RuntimeError("OCR 工作进程异常，已回收；请重试") from exc
                    continue  # OCR 无外部写入副作用，断管/崩溃在总时限内仅重试一次。
                if not result.get("ok"):
                    raise RuntimeError(result.get("error") or "OCR 识别失败")
                if not isinstance(result.get("text"), str) or not isinstance(result.get("blocks"), list):
                    raise RuntimeError("OCR 工作进程返回无效结果")
                return result["text"], result["blocks"]
        except BaseException:
            with self._state_lock:
                self._drop_child()
            raise
        finally:
            with self._state_lock:
                self._busy = False
                if self._child and not self._closed.is_set():
                    self._idle_generation += 1
                    self._idle_timer = threading.Timer(self.idle_seconds, self._idle_expired,
                                                       (self._child, self._idle_generation))
                    self._idle_timer.daemon = True
                    self._idle_timer.start()
            self._request_lock.release()

    def close(self):
        self._closed.set()
        with self._state_lock:
            if self._idle_timer:
                self._idle_timer.cancel()
                self._idle_timer = None
            self._drop_child()


_shared = None
_shared_lock = threading.Lock()
_shutting_down = False


def shared_worker():
    global _shared
    with _shared_lock:
        if _shutting_down:
            raise TaskCancelled()
        if _shared is None:
            _shared = OcrWorker()
        return _shared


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
