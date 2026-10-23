"""轮盘转换任务生命周期：独立于窗口，取消后仍保留已完成结果。"""
from concurrent.futures import ThreadPoolExecutor
import threading
from PyQt5.QtCore import QObject, pyqtSignal
from task_control import TaskCancelled


class ConversionJob(QObject):
    changed = pyqtSignal()
    _delivered = pyqtSignal(int, str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pool = ThreadPoolExecutor(1, thread_name_prefix='LumiConvert')
        self._generation = 0
        self._closed = False
        self.cancel_event = threading.Event()
        self.future = None
        self.busy = False
        self.result = self.progress = None
        self.error = ''
        self.cancelled = False
        self._delivered.connect(self._receive)

    def reset(self):
        if self.busy:
            return False
        self.result = self.progress = None
        self.error = ''
        self.cancelled = False
        return True

    def start(self, work):
        if self.busy or self._closed:
            return False
        self.reset()
        self._generation += 1
        generation = self._generation
        self.cancel_event = threading.Event()
        event = self.cancel_event
        self.busy = True
        self.changed.emit()
        self.future = self._pool.submit(self._execute, generation, event, work)
        return True

    def _emit(self, generation, kind, value):
        if not self._closed:
            try:
                self._delivered.emit(generation, kind, value)
            except RuntimeError:
                pass

    def _execute(self, generation, event, work):
        try:
            # 与 LatestTask 不同，取消时也交付批次结果，保留已成功输出的文件列表。
            result = work(event, lambda value: self._emit(generation, 'progress', value))
            self._emit(generation, 'done', (result, '', event.is_set()))
        except TaskCancelled:
            self._emit(generation, 'done', (None, '', True))
        except Exception as exc:
            self._emit(generation, 'done', (None, (str(exc) or type(exc).__name__)[-3000:], event.is_set()))

    def _receive(self, generation, kind, value):
        if self._closed or generation != self._generation:
            return
        if kind == 'progress':
            self.progress = value
        else:
            self.result, self.error, self.cancelled = value
            self.busy = False  # 子进程退出和临时文件清理完成后，才允许开始下一批。
        self.changed.emit()

    def cancel(self):
        if self.busy:
            self.cancel_event.set()
            self.changed.emit()

    def close(self):
        self._closed = True
        self.cancel_event.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
