"""窗口后台任务：取消后丢弃结果，新请求不会被旧请求覆盖。"""
from concurrent.futures import ThreadPoolExecutor
import threading
import weakref
from PyQt5.QtCore import QObject, pyqtSignal
from task_control import TaskCancelled, check_cancelled


class LatestTask(QObject):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)
    busyChanged = pyqtSignal(bool)
    _completed = pyqtSignal(int, object, object)

    def __init__(self, parent=None, name="LumiTask"):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(2, thread_name_prefix=name)
        self._closed = threading.Event()
        self._cancel = threading.Event()
        self._lifetime = {"cancel": self._cancel}
        self._generation = 0
        self.future = None
        self.busy = False
        self._completed.connect(self._deliver)
        pool, closed, lifetime = self._pool, self._closed, self._lifetime
        # 避免在 Qt 子对象析构信号中进入 Python 闭包，GC 批量回收时可能访问失效对象。
        self._finalizer = weakref.finalize(self, self._release, pool, closed, lifetime)

    @staticmethod
    def _release(pool, closed, lifetime):
        closed.set()
        lifetime["cancel"].set()
        pool.shutdown(wait=False, cancel_futures=True)

    def start(self, work):
        if self._closed.is_set():
            return
        self.cancel()
        self._cancel = threading.Event()
        self._lifetime["cancel"] = self._cancel
        token, event = self._generation, self._cancel
        self.busy = True
        self.busyChanged.emit(True)
        self.future = self._pool.submit(self._execute, token, event, work)

    def _execute(self, token, event, work):
        result, error = None, None
        try:
            check_cancelled(event)
            result = work(event)
            check_cancelled(event)
        except TaskCancelled:
            return
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        if not self._closed.is_set() and not event.is_set():
            try:
                self._completed.emit(token, result, error)
            except RuntimeError:
                pass  # 所属窗口已销毁。

    def _deliver(self, token, result, error):
        if token != self._generation or self._closed.is_set():
            return
        self.busy = False
        self.busyChanged.emit(False)
        if error is None:
            self.succeeded.emit(result)
        else:
            self.failed.emit(error)

    def cancel(self):
        self._generation += 1
        self._cancel.set()
        if self.future:
            self.future.cancel()
        if self.busy:
            self.busy = False
            self.busyChanged.emit(False)

    def close(self):
        self.cancel()
        self._finalizer()
