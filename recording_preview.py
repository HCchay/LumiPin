"""录屏解码串行邮箱：每类只保留最新请求，缓存关闭排在读取之后。"""
import logging
import threading
import weakref
from PyQt5.QtCore import QObject, pyqtSignal
from task_control import check_cancelled, TaskCancelled


class _Mailbox:
    def __init__(self):
        self.condition = threading.Condition()
        self.pending = {}
        self.cleanup = []
        self.active = None
        self.closed = False
        self.thread = None


class RecordingDecoder(QObject):
    ready = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = _Mailbox()
        self._finalizer = weakref.finalize(self, self._shutdown, self._state)

    def _start_locked(self):
        state = self._state
        if state.thread is None:
            state.thread = threading.Thread(target=self._run,
                args=(state, weakref.ref(self)), name='LumiRecordDecode', daemon=False)
            state.thread.start()

    def request(self, kind, key, work):
        state = self._state
        with state.condition:
            if state.closed:
                return
            if state.active and state.active[0] == kind:
                state.active[1].set()
            state.pending[kind] = (key, work)
            self._start_locked()
            state.condition.notify()

    def cancel(self, kind=None):
        state = self._state
        with state.condition:
            if kind is None:
                state.pending.clear()
            else:
                state.pending.pop(kind, None)
            if state.active and (kind is None or state.active[0] == kind):
                state.active[1].set()

    def retire(self, source):
        """不在界面线程等待正在解码的缓存锁。"""
        state = self._state
        with state.condition:
            if not any(item is source for item in state.cleanup):
                state.cleanup.append(source)
            self._start_locked()
            state.condition.notify()

    @staticmethod
    def _shutdown(state):
        with state.condition:
            state.closed = True
            state.pending.clear()
            if state.active:
                state.active[1].set()
            state.condition.notify_all()

    def close(self):
        self._finalizer()

    def wait(self, timeout=None):
        """供正常退出/测试等待有界读取与清理；界面关闭不调用。"""
        with self._state.condition:
            thread = self._state.thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

    @staticmethod
    def _run(state, owner):
        while True:
            with state.condition:
                if state.cleanup:
                    cleanup = state.cleanup.pop(0)
                    job = None
                elif state.pending:
                    # 拖动当前帧优先，胶片条只占一个待处理槽。
                    kind = 'frame' if 'frame' in state.pending else next(iter(state.pending))
                    key, work = state.pending.pop(kind)
                    cancel = threading.Event()
                    state.active = (kind, cancel)
                    job = (kind, key, work, cancel)
                    cleanup = None
                else:
                    state.thread = None
                    return
            if cleanup is not None:
                try:
                    cleanup.close()
                except Exception:
                    logging.getLogger(__name__).exception('录屏旧缓存释放失败')
                continue
            kind, key, work, cancel = job
            result, error = None, None
            try:
                result = work(cancel)
                check_cancelled(cancel)
            except TaskCancelled:
                pass
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            with state.condition:
                state.active = None
                deliver = not state.closed and not cancel.is_set()
            if deliver:
                target = owner()
                if target is not None:
                    try:
                        target.ready.emit((kind, key, result, error))
                    except RuntimeError:
                        pass
                    del target
            # 不让最后一个任务闭包在空闲期间继续持有旧录屏缓存。
            job = work = result = cleanup = None
