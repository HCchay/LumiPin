"""LumiPin 设置页与本机桌面归类任务之间的异步连接。"""
from PyQt5.QtCore import QObject, pyqtSignal

import desktop_sort
from background_tasks import LatestTask


class DesktopSortSettings(QObject):
    # None 表示还在读取、保存或当前不可用，不能用默认的关闭值覆盖计划任务。
    state_changed = pyqtSignal(object, str)

    def __init__(self, parent=None, notify=None):
        super().__init__(parent)
        self._notify = notify
        self._task = None
        self._saving = False

    def refresh(self):
        if self._task is None:
            self._start(None)

    def save(self, enabled: bool):
        if self._task is None:
            self._start(enabled)

    def _start(self, enabled):
        self._saving = enabled is not None
        self._task = LatestTask(self, name="LumiDesktopSort")
        self._task.succeeded.connect(self._ready)
        self._task.failed.connect(self._failed)
        self.state_changed.emit(None, "正在保存" if self._saving else "正在读取")

        def run(_cancel):
            if enabled is None:
                return desktop_sort.is_enabled()
            desktop_sort.set_enabled(enabled)
            return enabled

        self._task.start(run)

    def _finish(self):
        self._task.close()
        self._task.deleteLater()
        self._task = None
        saving, self._saving = self._saving, False
        return saving

    def _ready(self, enabled):
        saved = self._finish()
        self.state_changed.emit(enabled, "")
        if saved and self._notify:
            if enabled:
                self._notify("已开启桌面图标自动归类", "每分钟将新增图标放入对应分区。")
            else:
                self._notify("已暂停桌面图标自动归类", "现有分区和图标位置保持不变。")

    def _failed(self, error):
        if self._finish():
            if self._notify:
                self._notify("桌面图标归类设置未生效", error, icon_name="close",
                             badge_color="#FF9F0A", duration_ms=4500)
            # 任务写入超时时也可能已被 Windows 接受，重新读取确认。
            self.refresh()
        else:
            self.state_changed.emit(None, error)
