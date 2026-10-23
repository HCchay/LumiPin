"""资源管理器批量改名：规则预览、显式应用及持久化的单步撤销。"""
from pathlib import Path
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (QVBoxLayout, QHBoxLayout, QGridLayout, QWidget, QLabel,
                             QLineEdit, QCheckBox, QSpinBox, QTableWidget,
                             QTableWidgetItem, QHeaderView, QAbstractItemView)
from background_tasks import LatestTask
from explorer_actions import RenameHistory, rename_preview
from pro_features import ProHudDialog, RecorderVectorButton
from ui_theme import S, FS, is_dark_mode


class BatchRenameDialog(ProHudDialog):
    def __init__(self, paths, base_dir, parent=None):
        super().__init__(parent)
        self.setWindowTitle('LumiPin · 批量重命名')
        self.paths = [Path(p).absolute() for p in paths]
        self.history = RenameHistory(base_dir)
        self.rows = []
        self.operation = None
        self.notice = ''
        self.preview_task = LatestTask(self, 'LumiRenamePreview')
        self.write_task = LatestTask(self, 'LumiRenameWrite')
        self.preview_task.succeeded.connect(self._preview_ready)
        self.preview_task.failed.connect(self._preview_failed)
        self.write_task.succeeded.connect(self._write_done)
        self.write_task.failed.connect(self._write_failed)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._preview)
        root = QVBoxLayout(self)
        root.setContentsMargins(S(30), S(26), S(30), S(26))
        root.setSpacing(S(12))
        root.addLayout(self.build_hud_header('text', '#0071e3', '批量重命名'))
        hint = QLabel('保留文件扩展名 · 同名不覆盖 · 只修改选中的文件或文件夹', self)
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.rules = QWidget(self)
        form = QGridLayout(self.rules)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(S(10))
        form.setVerticalSpacing(S(8))
        self.prefix, self.suffix, self.find, self.replace, self.base = [QLineEdit(self) for _ in range(5)]
        for widget, placeholder in ((self.prefix, '例如：UI_'), (self.suffix, '例如：_完成'),
                                    (self.find, '要替换的文字'), (self.replace, '留空则删除匹配文字'),
                                    (self.base, '留空保留各自原名')):
            widget.setPlaceholderText(placeholder)
            widget.textChanged.connect(self._schedule_preview)
        for row, (left, first, right, second) in enumerate((('前缀', self.prefix, '后缀', self.suffix),
                                                         ('查找', self.find, '替换为', self.replace))):
            form.addWidget(QLabel(left), row, 0)
            form.addWidget(first, row, 1)
            form.addWidget(QLabel(right), row, 2)
            form.addWidget(second, row, 3)
        self.numbered = QCheckBox('添加编号', self)
        self.numbered.toggled.connect(self._schedule_preview)
        form.addWidget(self.numbered, 2, 0)
        form.addWidget(self.base, 2, 1)
        numbering = QHBoxLayout()
        numbering.setSpacing(S(8))
        self.start = QSpinBox(self)
        self.start.setRange(0, 999999)
        self.start.setValue(1)
        self.digits = QSpinBox(self)
        self.digits.setRange(1, 8)
        self.digits.setValue(3)
        for label, spin in (('起始', self.start), ('位数', self.digits)):
            numbering.addWidget(QLabel(label))
            numbering.addWidget(spin)
            spin.valueChanged.connect(self._schedule_preview)
        form.addLayout(numbering, 2, 2, 1, 2)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        root.addWidget(self.rules)
        self.table = QTableWidget(0, 2, self)
        self.table.setHorizontalHeaderLabels(['原名称', '新名称'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(S(30))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        self.table.setMinimumHeight(S(150))
        root.addWidget(self.table, 1)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        footer = QHBoxLayout()
        self.undo_btn = RecorderVectorButton('撤销上次', self, icon_name='undo')
        self.undo_btn.setToolTip('撤销本机最近一批改名；关闭窗口后记录仍保留')
        self.undo_btn.clicked.connect(self._undo)
        footer.addWidget(self.undo_btn)
        footer.addStretch()
        self.apply_btn = RecorderVectorButton('应用改名', self, primary=True, icon_name='check')
        self.apply_btn.clicked.connect(self._apply)
        footer.addWidget(self.apply_btn)
        root.addLayout(footer)
        self.resize(S(680), S(520))
        self.refresh_hud_theme()
        self._schedule_preview()

    def set_targets(self, paths):
        """重复唤出载入当前选区；写入中保持原批次，绝不换掉正在执行的目标。"""
        if self.operation:
            return False
        self.paths = [Path(p).absolute() for p in paths]
        self.notice = ''
        # 保留规则方便连续处理；立即作废旧预览，新的异步预览完成前禁止应用。
        self._schedule_preview()
        return True

    def refresh_hud_theme(self):
        super().refresh_hud_theme()
        if hasattr(self, 'start'):
            dark = is_dark_mode()
            bg, fg, border = ('#1C1C1E', '#F5F5F7', '#38383A') if dark else ('#FFFFFF', '#1D1D1F', '#D1D1D6')
            style = (f'QSpinBox {{background:{bg}; color:{fg}; border:1px solid {border};'
                     f'border-radius:{S(7)}px; padding:{S(5)}px; min-height:{S(24)}px; font-size:{FS(12)}px;}}'
                     'QSpinBox:disabled {color:#888888;}')
            self.start.setStyleSheet(style)
            self.digits.setStyleSheet(style)

    def _undo_enabled(self):
        try:
            self.undo_btn.setEnabled(not self.operation and bool(self.history.records()))
        except (OSError, ValueError):
            self.undo_btn.setEnabled(False)

    def _schedule_preview(self, *args):
        if self.operation:
            return
        self.preview_task.cancel()
        self.rows = []
        self.apply_btn.setEnabled(False)
        self.table.setRowCount(0)
        self.status.setText('正在生成预览…')
        for widget in (self.base, self.start, self.digits):
            widget.setEnabled(self.numbered.isChecked())
        self._undo_enabled()
        self.timer.start()

    def _preview(self):
        options = dict(prefix=self.prefix.text(), suffix=self.suffix.text(), find=self.find.text(),
                       replace=self.replace.text(), numbered=self.numbered.isChecked(),
                       base=self.base.text(), start=self.start.value(), digits=self.digits.value())
        paths = list(self.paths)
        self.preview_task.start(lambda cancel: rename_preview(paths, **options))

    def _preview_ready(self, rows):
        self.rows = rows
        self.table.setRowCount(len(rows))
        changes = sum(str(a) != str(b) for a, b in rows)
        for index, (source, target) in enumerate(rows):
            for column, path in enumerate((source, target)):
                item = QTableWidgetItem(path.name)
                item.setToolTip(str(path))
                self.table.setItem(index, column, item)
        message = f'将修改 {changes} 项' if changes else '设置改名规则后，预览将在这里更新'
        self.status.setText((self.notice + ' · ' if self.notice else '') + message)
        self.apply_btn.setEnabled(bool(changes) and not self.operation)

    def _preview_failed(self, message):
        self.rows = []
        self.apply_btn.setEnabled(False)
        self.status.setText(message)

    def _begin_write(self, operation):
        self.timer.stop()
        self.preview_task.cancel()
        self.operation = operation
        self.rules.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.undo_btn.setEnabled(False)
        self.hud_close_btn.setEnabled(False)
        self.status.setText('正在改名…' if operation == 'apply' else '正在恢复原名称…')

    def _apply(self):
        if self.operation or not self.rows or not self.apply_btn.isEnabled():
            return
        rows = list(self.rows)
        self._begin_write('apply')
        def work(cancel):
            count = self.history.apply(rows)
            return count, {str(a): str(b) for a, b in rows}
        self.write_task.start(work)

    def _undo(self):
        if self.operation:
            return
        self._begin_write('undo')
        def work(cancel):
            records = self.history.records()
            count = self.history.undo()
            return count, {r['new']: r['old'] for r in records}
        self.write_task.start(work)

    def _write_done(self, result):
        count, mapping = result
        self.paths = [Path(mapping.get(str(p), str(p))) for p in self.paths]
        self.notice = f'已改名 {count} 项' if self.operation == 'apply' else f'已恢复 {count} 项'
        # 清空规则，避免同一次点击后再次误加前后缀。
        for edit in (self.prefix, self.suffix, self.find, self.replace, self.base):
            edit.clear()
        self.numbered.setChecked(False)
        self.operation = None
        self.rules.setEnabled(True)
        self.hud_close_btn.setEnabled(True)
        self._schedule_preview()

    def _write_failed(self, message):
        self.operation = None
        self.notice = ''
        self.rules.setEnabled(True)
        self.hud_close_btn.setEnabled(True)
        self.rows = []
        self.apply_btn.setEnabled(False)
        self.status.setText(message)
        self._undo_enabled()

    def done(self, result):
        if self.operation:
            return  # 不在文件改名中途销毁窗口或取消后台任务。
        self.timer.stop()
        self.preview_task.close()
        self.write_task.close()
        super().done(result)

    def reject(self):
        self.done(0)

    def closeEvent(self, event):
        if self.operation:
            event.ignore()
        else:
            super().closeEvent(event)
