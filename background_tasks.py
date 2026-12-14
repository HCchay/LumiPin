"""窗口后台任务：取消后丢弃结果，新请求不会被旧请求覆盖。"""
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
import threading
import weakref
from PyQt5.QtCore import QCoreApplication, QObject, QRunnable, QThreadPool, Qt, pyqtSignal
from task_control import TaskCancelled, check_cancelled


class _QtWork(QRunnable):
    def __init__(self, future, work, args):
        super().__init__()
        self.future = future
        self.work = work
        self.args = args

    def run(self):
        if not self.future.set_running_or_notify_cancel():
            return
        try:
            result = self.work(*self.args)
        except BaseException as exc:
            self.future.set_exception(exc)
        else:
            self.future.set_result(result)


class _QtExecutor:
    """字体绘制使用 Qt 管理的线程，保留 LatestTask 的 Future 和取消语义。"""

    def __init__(self):
        # 由应用统一释放线程，避免关闭一个画布时在 GUI 线程等待其渲染结束。
        app = QCoreApplication.instance()
        self._threads = app.findChild(QThreadPool, 'LumiQtTasks', Qt.FindDirectChildrenOnly)
        if self._threads is None:
            self._threads = QThreadPool(app)
            self._threads.setObjectName('LumiQtTasks')
            self._threads.setMaxThreadCount(2)
        self._lock = threading.Lock()
        self._pending = set()
        self._closed = False

    def submit(self, work, *args):
        future = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError('任务已关闭')
            self._pending.add(future)
            future.add_done_callback(self._forget)
            self._threads.start(_QtWork(future, work, args))
        return future

    def _forget(self, future):
        with self._lock:
            self._pending.discard(future)

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._lock:
            self._closed = True
            pending = tuple(self._pending)
        if cancel_futures:
            for future in pending:
                future.cancel()
        if wait:
            for future in pending:
                try:
                    future.exception()
                except CancelledError:
                    pass


class LatestTask(QObject):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)
    busyChanged = pyqtSignal(bool)
    _completed = pyqtSignal(int, object, object)

    def __init__(self, parent=None, name="LumiTask", *, qt_threads=False):
        super().__init__(parent)
        self._pool = _QtExecutor() if qt_threads else ThreadPoolExecutor(2, thread_name_prefix=name)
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
