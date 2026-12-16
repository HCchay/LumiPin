"""托盘更新入口。自动检查只通知，用户选择更新后才下载并申请安全重启。"""
import threading

from PyQt5.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar, QVBoxLayout

import app_paths
from app_updates import RELEASES, check_latest, prepare_update
from background_tasks import LatestTask
from brand_icon import create_brand_icon, update_tray_icon
from config_manager import APP_VERSION
from pro_features import ProHudDialog, RecorderVectorButton
from task_control import TaskCancelled
from ui_theme import S
from window_layout import fit_dialog_to_screen


class UpdateDialog(ProHudDialog):
    def __init__(self, manager):
        super().__init__()
        self.setWindowTitle('LumiPin 更新')
        layout = QVBoxLayout(self)
        pad = self._shadow_pad + S(16)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(S(10))
        layout.addLayout(self.build_hud_header('history', '#007AFF', '软件更新'))
        self.title = QLabel(self)
        self.title.setTextFormat(Qt.PlainText)
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        layout.addWidget(self.title)
        self.notes = QPlainTextEdit(self)
        self.notes.setReadOnly(True)
        self.notes.setMinimumHeight(S(98))
        layout.addWidget(self.notes, 1)
        self.status = QLabel(self)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.progress = QProgressBar(self)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(S(6))
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        self.page = RecorderVectorButton('发布页', self, icon_name='info')
        self.page.clicked.connect(manager.open_page)
        row.addWidget(self.page)
        row.addStretch()
        self.later = RecorderVectorButton('稍后', self)
        self.later.clicked.connect(self.reject)
        row.addWidget(self.later)
        self.action = RecorderVectorButton('', self, primary=True)
        self.action.clicked.connect(manager.act)
        row.addWidget(self.action)
        layout.addLayout(row)
        self.resize(S(460), S(218))

    def present(self, title, message, action, *, notes='', progress=None, later='关闭'):
        self.title.setText(title)
        self.notes.setPlainText(notes)
        self.notes.setVisible(bool(notes))
        self.status.setText(message)
        self.progress.setVisible(progress is not None)
        if progress is not None:
            self.progress.setRange(0, 0 if progress < 0 else 100)
            self.progress.setValue(max(0, progress))
        self.later.setText(later)
        self.page.setVisible(action != '查看新版')
        self.action.setVisible(bool(action))
        self.action.setText(action)
        self.layout().activate()
        self.resize(S(460), max(self.minimumSizeHint().height(), S(358 if notes else 206)))
        if self.isVisible():
            fit_dialog_to_screen(self, self.size())


class UpdateManager(QObject):
    progress = pyqtSignal(str, int)
    INTERVAL = 6 * 60 * 60 * 1000

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.dialog = None
        self.available = self.prepared = None
        self._notified = None
        self._checking = False
        self._download_cancel = None
        self._closed = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._automatic)
        self.task = LatestTask(self, name='LumiUpdate')
        self.task.succeeded.connect(self._finished)
        self.task.failed.connect(self._error)
        self.progress.connect(self._progress, Qt.QueuedConnection)

    def start(self):
        self.timer.start(self.INTERVAL)
        QTimer.singleShot(30000, self._automatic)

    def _automatic(self):
        if (self._closed or self.task.busy or self.prepared or self._visible()
                or not self.controller.config.get('System.AutoCheckUpdates', True)):
            return
        self._check()

    def _check(self):
        self._checking = True
        self.task.start(lambda cancel: check_latest(APP_VERSION, cancel))

    def _visible(self):
        return self.dialog is not None and self.dialog.isVisible()

    def menu_text(self):
        if self.prepared:
            return '重启并更新 LumiPin'
        if self._download_cancel is not None:
            return '查看更新进度…'
        if self.available:
            return f'发现新版 v{self.available.version}…'
        return '检查更新…'

    def _sync_menu(self):
        self.controller.update_action.setText(self.menu_text())
        self.controller.tray.setIcon(update_tray_icon() if self.available else create_brand_icon())

    def open_page(self):
        QDesktopServices.openUrl(QUrl(self.available.page if self.available else RELEASES))

    def show(self):
        if self._closed:
            return
        if self.dialog is None:
            self.dialog = UpdateDialog(self)
            self.dialog.finished.connect(self._dismiss)
        if not self._visible():
            if self.prepared:
                self._ready()
            elif self._download_cancel is not None:
                self.dialog.present('正在取消下载', '取消后可重新尝试。', '', progress=-1)
            elif self.available:
                self._offer()
            else:
                self.dialog.present(f'LumiPin v{APP_VERSION}', '正在检查 GitHub 正式版…', '', progress=-1)
                if not self.task.busy:
                    self._check()
            self.dialog.show()
            fit_dialog_to_screen(self.dialog, self.dialog.size())
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _dismiss(self):
        if self._download_cancel is not None:
            self._download_cancel.set()

    def _offer(self):
        item = self.available
        packaged = app_paths.is_frozen()
        message = (f'{item.size / 1024**2:.1f} MB · 下载并校验后将自动重启，保留配置和历史。'
                   if packaged else '当前以源码运行。请在发布页下载 Windows 版，源码目录将保持原样。')
        self.dialog.present(f'v{APP_VERSION}  →  v{item.version}', message,
                            '立即更新' if packaged else '查看新版',
                            notes=item.notes or '此版本未提供更新说明。', later='稍后')

    def _ready(self):
        self.dialog.present('新版已就绪', '当前任务结束后，可直接重启应用更新，无需重新下载。',
                            '重启并更新', later='稍后')

    def act(self):
        if self.task.busy or self._closed:
            return
        if self.prepared:
            self.controller.quit_app(restart=True, update=self.prepared)
        elif not self.available:
            self.dialog.present(f'LumiPin v{APP_VERSION}', '正在检查 GitHub 正式版…', '', progress=-1)
            self._check()
        elif not app_paths.is_frozen():
            self.open_page()
        else:
            release = self.available
            stop = self._download_cancel = threading.Event()
            self.dialog.present(f'更新至 v{release.version}', '正在连接 GitHub…', '',
                                progress=0, later='取消下载')
            self._sync_menu()

            def download(cancel):
                try:
                    job = prepare_update(release, APP_VERSION, stop, self.progress.emit)
                except TaskCancelled:
                    return None
                if stop.is_set() or cancel.is_set():
                    job.discard()
                    return None
                return job
            self.task.start(download)

    def _progress(self, label, value):
        if self._download_cancel is not None and not self._download_cancel.is_set() and self._visible():
            self.dialog.progress.setValue(value)
            self.dialog.status.setText(f'{label} · {value}%')

    def _finished(self, result):
        if self._checking:
            self._checking = False
            self.available = result
            self._sync_menu()
            if self._visible():
                if result:
                    self._offer()
                else:
                    self.dialog.present(f'LumiPin v{APP_VERSION}', '当前没有更新的正式版。', '重新检查')
            elif (result and self._notified != result.version
                  and self.controller.config.get('System.AutoCheckUpdates', True)):
                self._notified = result.version
                self.controller.tray.showMessage(f'LumiPin v{result.version} 可用', '点击查看更新内容和升级选项')
            return
        stop, self._download_cancel = self._download_cancel, None
        if not result or stop.is_set() or not self._visible():
            if result:
                result.discard()
            if self._visible():
                self._offer()
            self._sync_menu()
            return
        self.prepared = result
        self._sync_menu()
        self._ready()
        self.act()

    def _error(self, message):
        self._checking = False
        self._download_cancel = None
        self.available = None
        self._sync_menu()
        if self._visible():
            self.dialog.present('暂时无法更新', message[:260], '重新检查')

    def close(self):
        self._closed = True
        self.timer.stop()
        self._dismiss()
        self.task.close()
        if self.prepared:
            self.prepared.discard()
        if self.dialog:
            self.dialog.hide()
