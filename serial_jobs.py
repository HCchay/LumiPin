"""串行后台任务：完成一项并交付界面后才开始下一项。"""
from collections import deque
from dataclasses import dataclass
from typing import Callable
from PyQt5.QtCore import QObject, QTimer, pyqtSignal
from background_tasks import LatestTask


@dataclass(eq=False)
class _Job:
    work: Callable | None
    ready: Callable
    failed: Callable
    prepare: bool = False
    group: object | None = None


class SerialJobs(QObject):
    idle = pyqtSignal()

    def __init__(self, parent=None, *, name):
        super().__init__(parent)
        self._queue = deque()
        self._idle_callbacks = deque()
        self._active = None
        self._closed = False
        self.task = LatestTask(self, name)
        self.task.succeeded.connect(self._ready)
        self.task.failed.connect(self._failed)

    @property
    def busy(self):
        return self._active is not None or bool(self._queue) or bool(self._idle_callbacks)

    def when_idle(self, callback):
        self._idle_callbacks.append(callback)
        if self._active is None and not self._queue:
            QTimer.singleShot(0, self._start_next)

    def submit(self, work, ready, failed, *, prepare=False, group=None):
        if self._closed:
            return
        self._queue.append(_Job(work, ready, failed, prepare, group))
        if self._active is None:
            self._start_next()

    def cancel_group(self, group):
        """只撤回同一批可取消的读取任务，不触碰预留任务、保存和其他批次。"""
        if group is None or self._closed:
            return
        self._queue = deque(job for job in self._queue if job.group is not group)
        if self._active is not None and self._active.group is group and self.task.busy:
            # LatestTask 会丢弃迟到的结果，取消后不会再触发 _ready / _failed。
            self.task.cancel()
            self._finish()

    def reserve(self, ready, failed):
        """在界面线程预留顺序。结果到达后传入工作函数，传入 None 则取消，不占用工作线程等待。"""
        job = _Job(None, ready, failed)
        if not self._closed:
            self._queue.append(job)

        def resolve(work):
            if self._closed or job.work is not None or job not in self._queue:
                return
            if work is None:
                self._queue.remove(job)
            else:
                job.work = work
            self._start_next()

        return resolve

    def _start_next(self):
        if self._closed or self._active is not None:
            return
        if not self._queue:
            while self._idle_callbacks and self._active is None and not self._queue and not self._closed:
                self._idle_callbacks.popleft()()
            if not self.busy:
                self.idle.emit()
            return
        if self._queue[0].work is None:
            return
        self._active = self._queue.popleft()
        try:
            # 工厂在 GUI 线程快照当前状态，此时排在前面的任务已全部交付。
            work = self._active.work() if self._active.prepare else self._active.work
            self.task.start(work)
        except Exception as exc:
            self._failed(str(exc))

    def _ready(self, value):
        if self._active is None:
            return
        try:
            self._active.ready(value)
        except Exception as exc:
            self._active.failed(str(exc))
        finally:
            self._finish()

    def _failed(self, message):
        if self._active is None:
            return
        try:
            self._active.failed(message)
        finally:
            self._finish()

    def _finish(self):
        self._active = None
        # 在两项任务之间把事件循环交还给窗口绘制与用户输入。
        QTimer.singleShot(0, self._start_next)

    def close(self):
        self._closed = True
        self._queue.clear()
        self._idle_callbacks.clear()
        self._active = None
        self.task.close()
