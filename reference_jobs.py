"""画布串行后台任务：一张完成并交付界面后才解码下一张，限制在途内存。"""
from collections import deque
from PyQt5.QtCore import QObject, QTimer, pyqtSignal
from background_tasks import LatestTask


class ReferenceJobs(QObject):
    idle = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._queue = deque()
        self._idle_callbacks = deque()
        self._active = None
        self._closed = False
        self.task = LatestTask(self, 'LumiReferenceIO')
        self.task.succeeded.connect(self._ready)
        self.task.failed.connect(self._failed)

    @property
    def busy(self):
        return self._active is not None or bool(self._queue) or bool(self._idle_callbacks)

    def when_idle(self, callback):
        self._idle_callbacks.append(callback)
        if self._active is None and not self._queue:
            QTimer.singleShot(0, self._start_next)

    def submit(self, work, ready, failed, *, prepare=False):
        if self._closed:
            return
        self._queue.append((work, ready, failed, prepare))
        if self._active is None:
            self._start_next()

    def _start_next(self):
        if self._closed or self._active is not None:
            return
        if not self._queue:
            while self._idle_callbacks and self._active is None and not self._queue and not self._closed:
                self._idle_callbacks.popleft()()
            if not self.busy:
                self.idle.emit()
            return
        self._active = self._queue.popleft()
        try:
            # 工厂在 GUI 线程快照当前状态，排在它之前的导入已全部交付。
            work = self._active[0]() if self._active[3] else self._active[0]
            self.task.start(work)
        except Exception as exc:
            self._failed(str(exc))

    def _ready(self, value):
        if self._active is None:
            return
        try:
            self._active[1](value)
        except Exception as exc:
            self._active[2](str(exc))
        finally:
            self._finish()

    def _failed(self, message):
        if self._active is None:
            return
        try:
            self._active[2](message)
        finally:
            self._finish()

    def _finish(self):
        self._active = None
        # 在两张图片之间把事件循环交还给窗口绘制与用户输入。
        QTimer.singleShot(0, self._start_next)

    def close(self):
        self._closed = True
        self._queue.clear()
        self._idle_callbacks.clear()
        self._active = None
        self.task.close()
