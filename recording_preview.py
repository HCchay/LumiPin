"""录屏解码串行邮箱：每类只保留最新请求，缓存关闭排在读取之后。

程序退出（aboutToQuit）时停止所有解码器、取消进行中的录制，并在约 3 秒的总时限内
等待后台线程释放旧缓存、删除临时文件（包括改在后台重试删除的临时目录）；
没有后台工作时立即返回。
"""
import logging
import threading
import time
import weakref
from PyQt5.QtCore import QCoreApplication, QObject, pyqtSignal
from recording_encoded import wait_for_removals
from recording_session import cancel_live_sessions
from task_control import check_cancelled, TaskCancelled

_LOG = logging.getLogger(__name__)
QUIT_WAIT_SECONDS = 3.0       # 退出时等待后台线程收尾的总时限
_STATES = weakref.WeakSet()   # 各解码器的邮箱状态；工作线程持有状态，解码器销毁后仍能等待收尾
_REGISTRY_LOCK = threading.Lock()
_hooked_app = None            # 已连接 aboutToQuit 的应用对象（弱引用），同一应用只连接一次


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
        _register(self._state)

    def _start_locked(self):
        state = self._state
        if state.thread is None:
            state.thread = threading.Thread(target=self._run,
                args=(state, weakref.ref(self)), name='LumiRecordDecode', daemon=True)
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


def _register(state):
    """登记解码器状态；首次有应用对象时连接一次 aboutToQuit，退出前等待后台线程收尾。"""
    global _hooked_app
    with _REGISTRY_LOCK:
        _STATES.add(state)
        try:
            app = QCoreApplication.instance()
            if app is None or (_hooked_app is not None and _hooked_app() is app):
                return
            app.aboutToQuit.connect(_wait_on_quit)
            _hooked_app = weakref.ref(app)
        except Exception:
            _LOG.debug('无法连接退出信号，退出时不等待录屏后台线程', exc_info=True)


def wait_for_shutdown(timeout=QUIT_WAIT_SECONDS):
    """停止所有解码器并取消进行中的录制，在总时限内等待后台线程收尾，返回是否全部按时结束。

    解码器丢弃还没开始的读取请求，已经排队的旧缓存释放照常执行；录制按取消处理，
    由录制线程关闭缓存。关闭缓存时暂时删不掉、改在后台重试删除的临时目录也一并等待。
    没有后台线程时立即返回。
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _REGISTRY_LOCK:
        states = list(_STATES)
    for state in states:
        RecordingDecoder._shutdown(state)
    sessions = cancel_live_sessions()
    current = threading.current_thread()
    finished = True
    for state in states:
        with state.condition:
            thread = state.thread
        if thread is None or thread is current:
            continue
        thread.join(max(0.0, deadline - time.monotonic()))
        finished = finished and not thread.is_alive()
    for session in sessions:
        finished = session.join(max(0.0, deadline - time.monotonic())) and finished
    # 放在最后：上面的解码器和录制线程关闭缓存时，可能刚把临时目录交给后台删除。
    finished = wait_for_removals(max(0.0, deadline - time.monotonic())) and finished
    return finished


def _wait_on_quit():
    try:
        if not wait_for_shutdown():
            _LOG.warning('退出时录屏后台线程未在 %.0f 秒内结束，遗留的临时文件由下次启动时清理', QUIT_WAIT_SECONDS)
    except Exception:
        _LOG.exception('退出时等待录屏后台线程失败')
