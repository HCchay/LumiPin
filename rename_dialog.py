"""资源管理器批量改名：规则预览、显式应用及持久化的单步撤销。"""
import os
from pathlib import Path
from PyQt5.QtCore import Qt, QSize, QTimer
from PyQt5.QtWidgets import (QVBoxLayout, QHBoxLayout, QGridLayout, QLayout, QWidget, QLabel,
                             QLineEdit, QCheckBox, QTableWidget,
                             QTableWidgetItem, QHeaderView, QAbstractItemView)
from background_tasks import LatestTask
from explorer_actions import (RENAME_RECOVERY_REQUIRED, RENAME_SELECTION_CHANGED, RenameHistory,
                              rename_identities, rename_preview)
from pro_features import ProHudDialog, RecorderVectorButton, VectorSpinBox
from task_control import check_cancelled
from ui_theme import S
import window_layout


class _NumberField(VectorSpinBox):
    def wheelEvent(self, event):
        # 滚动规则区时不改变改名编号，避免预览在滚动中被意外刷新。
        event.ignore()


class BatchRenameDialog(ProHudDialog):
    def __init__(self, paths, base_dir, parent=None):
        super().__init__(parent)
        self.setWindowTitle('LumiPin · 批量重命名')
        self.paths = [Path(p).absolute() for p in paths]
        self.history = RenameHistory(base_dir)
        self.rows = []
        self._preview_sources = {}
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
        root.setSizeConstraint(QLayout.SetNoConstraint)
        root.addLayout(self.build_hud_header('text', '#0071e3', '批量重命名'))
        self.rules_scroll = window_layout.FormScrollArea(self)
        self.rules_scroll.setMinimumHeight(S(50))
        root.addWidget(self.rules_scroll)
        rules_body = self.rules_scroll.widget().layout()
        self.hint = QLabel('保留文件扩展名 · 同名不覆盖 · 只修改选中的文件或文件夹', self)
        self.hint.setWordWrap(True)
        rules_body.addWidget(self.hint)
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
        self.numbering = QWidget(self.rules)
        numbering = QHBoxLayout(self.numbering)
        numbering.setContentsMargins(0, 0, 0, 0)
        numbering.setSpacing(S(8))
        self.start = _NumberField(self)
        self.start.setRange(0, 999999)
        self.start.setValue(1)
        self.digits = _NumberField(self)
        self.digits.setRange(1, 8)
        self.digits.setValue(3)
        for label, spin in (('起始', self.start), ('位数', self.digits)):
            numbering.addWidget(QLabel(label))
            numbering.addWidget(spin)
            spin.valueChanged.connect(self._schedule_preview)
        form.addWidget(self.numbering, 2, 2, 1, 2)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        rules_body.addWidget(self.rules)
        self.table = QTableWidget(0, 2, self)
        self.table.setHorizontalHeaderLabels(['原名称', '新名称'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(S(30))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        root.addWidget(self.table, 1)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        footer = QHBoxLayout()
        self.undo_btn = RecorderVectorButton('撤销上次', self, icon_name='undo')
        self.undo_btn.setToolTip('撤销本机最近一批改名；关闭窗口后记录仍保留')
        self.undo_btn.clicked.connect(self._undo)
        footer.addWidget(self.undo_btn)
        self.refresh_btn = RecorderVectorButton('刷新预览', self)
        self.refresh_btn.clicked.connect(self._schedule_preview)
        self.refresh_btn.hide()
        footer.addWidget(self.refresh_btn)
        footer.addStretch()
        self.apply_btn = RecorderVectorButton('应用改名', self, primary=True, icon_name='check')
        self.apply_btn.clicked.connect(self._apply)
        footer.addWidget(self.apply_btn)
        root.addLayout(footer)
        self.resize(S(680), S(520))
        self.refresh_hud_theme()
        self._schedule_preview()

    def showEvent(self, event):
        super().showEvent(event)
        self.fit_work_area()

    def fit_work_area(self, *, animate=False):
        area = window_layout.dialog_work_area(self)
        narrow = area.width() < S(530)
        compact = narrow or area.height() < S(535)
        horizontal = S(17 if compact else 30)
        vertical = S(16 if compact else 26)
        self.layout().setContentsMargins(horizontal, vertical, horizontal, vertical)
        self.layout().setSpacing(S(5 if compact else 12))
        preview_height = S(150)
        if compact:
            preview_height = max(S(88), min(preview_height, area.height() // 3))
        self.table.setStyleSheet('QTableWidget { padding: 0px; }' if compact else '')
        self.table.setMinimumHeight(preview_height)

        form = self.rules.layout()
        form.addWidget(self.base, 2, 1, 1, 3 if narrow else 1)
        if narrow:
            form.addWidget(self.numbering, 3, 0, 1, 4)
        else:
            form.addWidget(self.numbering, 2, 2, 1, 2)
        self.rules_scroll.widget().layout().insertWidget(1 if compact else 0, self.hint)
        window_layout.fit_dialog_to_screen(self, QSize(S(680), S(520)), area, animate=animate)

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
        # 编号输入框为纯矢量控件，按系统主题自绘，这里只需重绘。
        if hasattr(self, 'start'):
            self.start.update()
            self.digits.update()

    def _read_undo_state(self):
        try:
            can_undo, pending = self.history.recovery_status()
        except (OSError, ValueError) as exc:
            return False, f'无法读取撤销记录：{exc}'
        return can_undo, RENAME_RECOVERY_REQUIRED if pending else ''

    def _set_undo_state(self, state):
        can_undo, blocked = state
        self.undo_btn.setEnabled(not self.operation and can_undo)
        return blocked

    def _schedule_preview(self, *args):
        if self.operation:
            return
        self.preview_task.cancel()
        self.rows = []
        self._preview_sources = {}
        self.apply_btn.setEnabled(False)
        self.undo_btn.setEnabled(False)
        self.refresh_btn.hide()
        self.table.setRowCount(0)
        self.status.setText('正在生成预览…')
        for widget in (self.base, self.start, self.digits):
            widget.setEnabled(self.numbered.isChecked())
        self.timer.start()

    def _preview(self):
        options = dict(prefix=self.prefix.text(), suffix=self.suffix.text(), find=self.find.text(),
                       replace=self.replace.text(), numbered=self.numbered.isChecked(),
                       base=self.base.text(), start=self.start.value(), digits=self.digits.value())
        paths = list(self.paths)
        def work(cancel):
            undo_state = self._read_undo_state()
            check_cancelled(cancel)
            try:
                identities = rename_identities(paths)
                rows = rename_preview(paths, **options)
                check_cancelled(cancel)
                if rename_identities(source for source, _ in rows) != identities:
                    raise ValueError(RENAME_SELECTION_CHANGED)
            except (OSError, ValueError) as exc:
                return [], {}, undo_state, str(exc)
            return rows, identities, undo_state, ''
        self.preview_task.start(work)

    def _preview_ready(self, result):
        rows, self._preview_sources, undo_state, error = result
        blocked = self._set_undo_state(undo_state)
        if error:
            self._preview_failed(error, blocked=blocked)
            return
        self.rows = rows
        self.table.setRowCount(len(rows))
        changes = sum(str(a) != str(b) for a, b in rows)
        for index, (source, target) in enumerate(rows):
            for column, path in enumerate((source, target)):
                item = QTableWidgetItem(path.name)
                item.setToolTip(str(path))
                self.table.setItem(index, column, item)
        message = blocked or (f'将修改 {changes} 项' if changes else '设置改名规则后，预览将在这里更新')
        self.status.setText((self.notice + ' · ' if self.notice else '') + message)
        self.apply_btn.setEnabled(bool(changes) and not self.operation and not blocked)

    def _preview_failed(self, message, *, blocked=''):
        self.rows = []
        self._preview_sources = {}
        self.apply_btn.setEnabled(False)
        self.status.setText(blocked or message)
        self.refresh_btn.setVisible(not blocked and message == RENAME_SELECTION_CHANGED)

    def _begin_write(self, operation):
        self.timer.stop()
        self.preview_task.cancel()
        self.operation = operation
        self.rules.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.refresh_btn.hide()
        self.undo_btn.setEnabled(False)
        self.hud_close_btn.setEnabled(False)
        self.status.setText('正在改名…' if operation == 'apply' else '正在恢复原名称…')

    def _start_write(self, operation, mutate):
        self._begin_write(operation)

        def work(cancel):
            try:
                return mutate(), '', None
            except (OSError, ValueError) as exc:
                # 文件占用或回滚异常后，读取恢复记录也可能阻塞，和改名一起留在后台。
                return None, str(exc), self._read_undo_state()

        self.write_task.start(work)

    def _apply(self):
        if self.operation or not self.rows or not self.apply_btn.isEnabled():
            return
        rows = list(self.rows)
        expected_sources = self._preview_sources
        def mutate():
            count = self.history.apply(rows, expected_sources=expected_sources)
            return count, {str(a): str(b) for a, b in rows}
        self._start_write('apply', mutate)

    def _undo(self):
        if self.operation or not self.undo_btn.isEnabled():
            return
        def mutate():
            records = self.history.records()
            count = self.history.undo()
            return count, {r['new']: r['old'] for r in records}
        self._start_write('undo', mutate)

    def _write_done(self, result):
        changes, error, undo_state = result
        if changes is None:
            self._write_failed(error, undo_state=undo_state)
            return
        count, mapping = changes
        normalized = {os.path.normcase(old): new for old, new in mapping.items()}
        self.paths = [Path(normalized.get(os.path.normcase(p), p)) for p in self.paths]
        self.notice = f'已改名 {count} 项' if self.operation == 'apply' else f'已恢复 {count} 项'
        # 清空规则，避免同一次点击后再次误加前后缀。
        for edit in (self.prefix, self.suffix, self.find, self.replace, self.base):
            edit.clear()
        self.numbered.setChecked(False)
        self.operation = None
        self.rules.setEnabled(True)
        self.hud_close_btn.setEnabled(True)
        self._schedule_preview()

    def _write_failed(self, message, *, undo_state=(False, '')):
        operation = self.operation
        self.operation = None
        self.notice = ''
        self.rules.setEnabled(True)
        self.hud_close_btn.setEnabled(True)
        self.rows = []
        self._preview_sources = {}
        self.table.setRowCount(0)
        self.apply_btn.setEnabled(False)
        blocked = self._set_undo_state(undo_state)
        self.status.setText(message if not blocked or blocked in message else f'{message} · {blocked}')
        self.refresh_btn.setVisible(operation == 'apply' and not blocked)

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
