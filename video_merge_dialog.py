"""视频拼接 HUD 工作台：支持智能阶段排序、拖拽/按钮调序、单段重复次数、无损秒出及一键转 GIF。"""
import os
from pathlib import Path
import subprocess

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from background_tasks import LatestTask
from conversion_jobs import ConversionJob
from pro_features import (
    ProHudDialog,
    RecorderVectorButton,
    RecorderVectorComboBox,
    VectorLineEdit,
    VectorProgressBar,
    VectorSpinBox,
)
from ui_theme import S
from video_gif import VIDEO_EXTENSIONS, resolve_ffmpeg, select_videos
from video_merge import (
    MERGE_MODES,
    ClipItem,
    MergeOptions,
    can_lossless_concat,
    merge_videos,
    probe_video,
    smart_sort_paths,
    stage_label,
    suggest_output_path,
)


class _ClipQueueTable(QTableWidget):
    """支持鼠标行内拖拽调序与外部资源管理器视频拖入的列表。"""

    def __init__(self, owner: 'VideoMergeDialog'):
        super().__init__(0, 4, owner)
        self._owner = owner
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)

    def dragEnterEvent(self, event):
        if not self._owner.job.busy and (event.source() is self or event.mimeData().hasUrls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self._owner.job.busy and (event.source() is self or event.mimeData().hasUrls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if self._owner.job.busy:
            event.ignore()
            return
        if event.mimeData().hasUrls() and event.source() is not self:
            local_files = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if local_files:
                self._owner.append_files(local_files)
            event.setDropAction(Qt.CopyAction)
            event.accept()
            return
        if event.source() is self:
            src = self.currentRow()
            target_idx = self.indexAt(event.pos())
            dst = target_idx.row() if target_idx.isValid() else self.rowCount() - 1
            if src >= 0 and dst >= 0 and src != dst:
                self._owner.move_clip(src, dst)
            event.setDropAction(Qt.IgnoreAction)
            event.accept()
            return
        event.ignore()


class VideoMergeDialog(ProHudDialog):
    batchSucceeded = pyqtSignal(str)
    sendToGif = pyqtSignal(tuple)

    def __init__(self, config, job=None):
        super().__init__()
        self.kind = 'merge'
        self.config = config
        self.job = job or ConversionJob(self)
        self._probe_task = LatestTask(self, 'LumiVideoProbe')
        self._probe_task.succeeded.connect(self._on_probes_ready)
        self._clips: list[ClipItem] = []
        self.skipped: tuple[str, ...] = ()
        self._probes: dict[str, object] = {}
        self._last_result = None
        self.last_output: str = ''
        self._syncing_spin = False

        self.namespace = 'VideoMerge'
        saved = config.get(self.namespace, {}) or {}
        if not isinstance(saved, dict):
            saved = {}

        self.title = '视频拼接'
        self.setWindowTitle('LumiPin · ' + self.title)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAcceptDrops(True)

        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SetNoConstraint)
        root.setContentsMargins(S(30), S(26), S(30), S(26))
        root.setSpacing(S(10))
        root.addLayout(self.build_hud_header('video_merge', '#0A84FF', self.title))

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setMinimumHeight(S(100))
        self.scroll.setStyleSheet('QScrollArea, QScrollArea > QWidget > QWidget {background:transparent;}')
        body = QWidget(self)
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(S(10))
        self.scroll.setWidget(body)
        root.addWidget(self.scroll, 1)

        self.selection_label = QLabel(self)
        self.selection_label.setWordWrap(True)
        content.addWidget(self.selection_label)

        # 片段队列操作栏
        bar_wrap = QWidget(self)
        bar = QHBoxLayout(bar_wrap)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(S(6))
        self.add_btn = RecorderVectorButton('添加视频', self, icon_name='plus')
        self.add_btn.clicked.connect(self._add_files)
        self.up_btn = RecorderVectorButton('上移', self)
        self.up_btn.clicked.connect(lambda: self._step_selected(-1))
        self.down_btn = RecorderVectorButton('下移', self)
        self.down_btn.clicked.connect(lambda: self._step_selected(1))
        self.swap_btn = RecorderVectorButton('互换顺序', self, icon_name='redo')
        self.swap_btn.setToolTip('两段视频时一键上下互换；多段时与相邻片段互换')
        self.swap_btn.clicked.connect(self._swap_order)
        self.remove_btn = RecorderVectorButton('移除', self)
        self.remove_btn.clicked.connect(self._remove_selected)
        self.clear_btn = RecorderVectorButton('清空', self)
        self.clear_btn.clicked.connect(self.clear_clips)

        for btn in (self.add_btn, self.up_btn, self.down_btn, self.swap_btn, self.remove_btn, self.clear_btn):
            bar.addWidget(btn)
        bar.addStretch(1)
        self.repeat_label = QLabel('本段播放', self)
        self.repeat_spin = VectorSpinBox(self)
        self.repeat_spin.setRange(1, 20)
        self.repeat_spin.setSuffix(' 次')
        self.repeat_spin.setToolTip('设置当前选中视频连续重复播放的次数（如让 loop 片段连播 2～3 次）')
        self.repeat_spin.valueChanged.connect(self._on_repeat_changed)
        bar.addWidget(self.repeat_label)
        bar.addWidget(self.repeat_spin)
        content.addWidget(bar_wrap)
        self.clip_bar = bar_wrap

        # 片段列表
        self.table = _ClipQueueTable(self)
        self.table.setHorizontalHeaderLabels(['顺序', '视频片段（可拖拽调序）', '播放', '视频规格'])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setColumnWidth(0, S(78))
        self.table.setColumnWidth(2, S(64))
        self.table.setColumnWidth(3, S(186))
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(S(30))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setMinimumHeight(S(126))
        self.table.setShowGrid(False)
        self.table.itemSelectionChanged.connect(self._sync_selection_controls)
        content.addWidget(self.table, 1)

        # 参数设置区
        self.settings = QWidget(self)
        grid = QGridLayout(self.settings)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(S(8))

        self.mode_combo = RecorderVectorComboBox(self)
        for mode_key, mode_title in MERGE_MODES:
            self.mode_combo.addItem(mode_title, mode_key)
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(saved.get('mode', 'concat'))))
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)

        self.timeout = VectorSpinBox(self)
        self.timeout.setRange(1, 86400)
        try:
            self.timeout.setValue(int(saved.get('timeout', 1800)))
        except (ValueError, TypeError):
            self.timeout.setValue(1800)
        self.timeout.setSuffix(' 秒')

        grid.addWidget(QLabel('拼接模式', self), 0, 0)
        grid.addWidget(self.mode_combo, 0, 1)
        grid.addWidget(QLabel('单次超时', self), 0, 2)
        grid.addWidget(self.timeout, 0, 3)

        self.lossless_auto = QCheckBox('智能无损优先（同规格前后拼接直接无损秒出）', self)
        self.lossless_auto.setChecked(bool(saved.get('lossless_auto', True)))
        self.lossless_auto.toggled.connect(self._update_hint_and_placeholder)
        self.overwrite = QCheckBox('覆盖同名输出（关闭时自动编号）', self)
        self.overwrite.setChecked(bool(saved.get('overwrite', False)))
        grid.addWidget(self.lossless_auto, 1, 0, 1, 2)
        grid.addWidget(self.overwrite, 1, 2, 1, 2)

        self.output_edit = VectorLineEdit('', self)
        self.output_browse = RecorderVectorButton('保存位置', self, icon_name='save')
        self.output_browse.clicked.connect(self._browse_output)
        grid.addWidget(self.output_edit, 2, 0, 1, 3)
        grid.addWidget(self.output_browse, 2, 3)

        self.executable = VectorLineEdit(str(saved.get('executable', '') or ''), self)
        self.executable.setPlaceholderText('自动查找本机或随包 FFmpeg')
        self.browse = RecorderVectorButton('选择 FFmpeg', self)
        self.browse.clicked.connect(self._browse_ffmpeg)
        grid.addWidget(self.executable, 3, 0, 1, 3)
        grid.addWidget(self.browse, 3, 3)

        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        content.addWidget(self.settings)

        self.hint = QLabel(self)
        self.hint.setWordWrap(True)
        content.addWidget(self.hint)

        self.progress = VectorProgressBar(self)
        self.progress.setMinimumHeight(S(20))
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        root.addWidget(self.progress)

        self.status = QLabel(self)
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        footer = QHBoxLayout()
        self.open_btn = RecorderVectorButton('打开输出位置', self, icon_name='redo')
        self.open_btn.clicked.connect(self._open_output)
        footer.addWidget(self.open_btn)
        self.to_gif_btn = RecorderVectorButton('转为 GIF', self, icon_name='gif')
        self.to_gif_btn.setToolTip('将刚刚合成好的 MP4 直接送入「视频转 GIF」工作台')
        self.to_gif_btn.clicked.connect(self._send_to_gif)
        footer.addWidget(self.to_gif_btn)
        footer.addStretch()
        self.cancel_btn = RecorderVectorButton('取消任务', self, icon_name='close')
        self.cancel_btn.clicked.connect(self.job.cancel)
        footer.addWidget(self.cancel_btn)
        self.start_btn = RecorderVectorButton('开始拼接', self, primary=True, icon_name='play')
        self.start_btn.clicked.connect(self._start)
        footer.addWidget(self.start_btn)
        root.addLayout(footer)

        self.job.changed.connect(self._refresh)
        self.resize(S(680), S(650))
        self.refresh_hud_theme()
        self.set_files(())

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(c.path for c in self._clips)

    def refresh_hud_theme(self):
        super().refresh_hud_theme()
        for name in ('clip_bar', 'settings', 'progress', 'table'):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.update()

    _refresh_theme_styles = refresh_hud_theme

    def dragEnterEvent(self, event):
        if not self.job.busy and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if self.job.busy or not event.mimeData().hasUrls():
            event.ignore()
            return
        local_files = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if local_files:
            self.append_files(local_files)
        event.acceptProposedAction()

    def _browse_ffmpeg(self):
        path, _ = QFileDialog.getOpenFileName(self, '选择已安装的 FFmpeg', self.executable.text(), '程序 (*.exe)')
        if path:
            self.executable.setText(path)
            self._schedule_probe()

    def _browse_output(self):
        default_target = self.output_edit.text().strip() or suggest_output_path(self.paths, self.mode_combo.currentData())
        path, _ = QFileDialog.getSaveFileName(self, '选择拼接视频保存位置', default_target, 'MP4 视频 (*.mp4)')
        if path:
            if Path(path).suffix.lower() != '.mp4':
                path += '.mp4'
            self.output_edit.setText(path)

    def _add_files(self):
        if self.job.busy:
            return
        file_filter = '视频 (' + ' '.join('*' + ext for ext in sorted(VIDEO_EXTENSIONS)) + ')'
        files, _ = QFileDialog.getOpenFileNames(self, '添加要拼接的视频片段', '', file_filter)
        if files:
            self.append_files(files)

    def clear_clips(self):
        if self.job.busy:
            return
        self._clips = []
        self.skipped = ()
        self._reset_job_view()
        self._rebuild_table()
        self._refresh()

    def append_files(self, raw_paths) -> bool:
        if self.job.busy:
            return False
        selection = select_videos(raw_paths)
        existing_keys = {os.path.normcase(c.path) for c in self._clips}
        added = [p for p in selection.videos if os.path.normcase(p) not in existing_keys]
        if not self._clips and added:
            added = list(smart_sort_paths(added))
        for path in added:
            self._clips.append(ClipItem(path, 1))
        self.skipped = selection.skipped
        if added:
            self._reset_job_view()
        self._rebuild_table(select_row=len(self._clips) - 1 if added else self.table.currentRow())
        self._schedule_probe()
        self._refresh()
        return True

    def set_files(self, paths) -> bool:
        if self.job.busy:
            return False
        selection = select_videos(paths)
        ordered = smart_sort_paths(selection.videos)
        if (ordered == self.paths and selection.skipped == self.skipped
                and (self.job.result is not None or self.job.error or self.job.cancelled)):
            return True
        self._clips = [ClipItem(p, 1) for p in ordered]
        self.skipped = selection.skipped
        self._reset_job_view()
        self._rebuild_table(select_row=0 if self._clips else -1)
        self._schedule_probe()
        self._refresh()
        return True

    def _reset_job_view(self):
        self.job.reset()
        self._last_result = None
        self.last_output = ''
        self.progress.setValue(0)

    def move_clip(self, src_row: int, dst_row: int):
        if self.job.busy or not (0 <= src_row < len(self._clips)) or not (0 <= dst_row < len(self._clips)):
            return
        if src_row == dst_row:
            return
        item = self._clips.pop(src_row)
        self._clips.insert(dst_row, item)
        self._reset_job_view()
        self._rebuild_table(select_row=dst_row)
        self._refresh()

    def _step_selected(self, delta: int):
        row = self.table.currentRow()
        if row < 0:
            return
        self.move_clip(row, row + delta)

    def _swap_order(self):
        if self.job.busy or len(self._clips) < 2:
            return
        if len(self._clips) == 2:
            self.move_clip(0, 1)
            return
        row = self.table.currentRow()
        if row < 0:
            self.move_clip(0, 1)
        elif row + 1 < len(self._clips):
            self.move_clip(row, row + 1)
        else:
            self.move_clip(row, row - 1)

    def _remove_selected(self):
        if self.job.busy:
            return
        row = self.table.currentRow()
        if 0 <= row < len(self._clips):
            self._clips.pop(row)
            self._reset_job_view()
            next_row = min(row, len(self._clips) - 1)
            self._rebuild_table(select_row=next_row)
            self._refresh()

    def _on_repeat_changed(self, value: int):
        if self._syncing_spin or self.job.busy:
            return
        row = self.table.currentRow()
        if 0 <= row < len(self._clips):
            clip = self._clips[row]
            if clip.repeat != value:
                self._clips[row] = ClipItem(clip.path, int(value))
                self._reset_job_view()
                cell = self.table.item(row, 2)
                if cell is not None:
                    cell.setText(f'{value}×')
                self._update_hint_and_placeholder()
                self._refresh()

    def _on_mode_changed(self):
        is_concat = self.mode_combo.currentData() == 'concat'
        self.lossless_auto.setEnabled(is_concat)
        self._update_hint_and_placeholder()

    def _rebuild_table(self, select_row: int = -1):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._clips))
        for row, clip in enumerate(self._clips):
            tag = stage_label(clip.path)
            order_text = f'{row + 1} · {tag}' if tag else str(row + 1)
            c0 = QTableWidgetItem(order_text)
            c0.setTextAlignment(Qt.AlignCenter)
            c1 = QTableWidgetItem(Path(clip.path).name)
            c1.setToolTip(clip.path)
            c2 = QTableWidgetItem(f'{clip.repeat}×')
            c2.setTextAlignment(Qt.AlignCenter)
            probe = self._probes.get(os.path.normcase(clip.path))
            spec_text = probe.summary if probe is not None else '读取中…'
            c3 = QTableWidgetItem(spec_text)
            c3.setToolTip(spec_text)
            for col, item in enumerate((c0, c1, c2, c3)):
                self.table.setItem(row, col, item)
        if 0 <= select_row < len(self._clips):
            self.table.selectRow(select_row)
        self.table.blockSignals(False)
        self._sync_selection_controls()
        self._update_hint_and_placeholder()

    def _sync_selection_controls(self):
        busy = self.job.busy
        row = self.table.currentRow()
        has_sel = 0 <= row < len(self._clips)
        self.up_btn.setEnabled(not busy and has_sel and row > 0)
        self.down_btn.setEnabled(not busy and has_sel and row + 1 < len(self._clips))
        self.swap_btn.setEnabled(not busy and len(self._clips) >= 2)
        self.remove_btn.setEnabled(not busy and has_sel)
        self.clear_btn.setEnabled(not busy and bool(self._clips))
        self.add_btn.setEnabled(not busy)
        self.repeat_spin.setEnabled(not busy and has_sel)
        if has_sel:
            self._syncing_spin = True
            self.repeat_spin.setValue(self._clips[row].repeat)
            self._syncing_spin = False

    def _update_hint_and_placeholder(self):
        mode = self.mode_combo.currentData() or 'concat'
        suggested = suggest_output_path(self.paths, mode)
        if suggested:
            self.output_edit.setPlaceholderText(f'留空默认：{Path(suggested).name}（保存在首段视频同目录）')
            self.output_edit.setToolTip(f'默认输出路径：{suggested}')
        else:
            self.output_edit.setPlaceholderText('留空默认保存在首段视频同目录（自动识别公共前缀命名）')
            self.output_edit.setToolTip('')

        skip_note = f' · 已跳过 {len(self.skipped)} 项非视频' if self.skipped else ''
        total_segs = sum(c.repeat for c in self._clips)
        repeat_note = f'（共播放 {total_segs} 段）' if total_segs > len(self._clips) else ''
        self.selection_label.setText(f'当前队列 {len(self._clips)} 段视频{repeat_note}{skip_note}')
        self.selection_label.setToolTip('\n'.join(self.skipped))

        probes = [self._probes.get(os.path.normcase(c.path)) for c in self._clips]
        if len(self._clips) >= 2 and all(p is not None for p in probes):
            if mode == 'concat' and self.lossless_auto.isChecked() and can_lossless_concat(probes):
                self.hint.setText('已就绪：各段编码与分辨率一致，将采用 FFmpeg 无损直拷秒出（0 画质损失）')
            elif mode == 'concat':
                p0 = probes[0]
                self.hint.setText(f'已就绪：将自动对齐至首段规格（{p0.width}×{p0.height} · {p0.fps:g}fps）进行高清 H.264 编码')
            else:
                label = '左右并排' if mode == 'hstack' else '上下并排'
                self.hint.setText(f'已就绪：将合成{label}同屏对比视频（较短片段停留在末帧直至全片结束）')
        else:
            self.hint.setText('支持识别 movein / loop / moveout 自动排好初始顺序，也可直接上下拖拽列表行调整顺序')

    def _schedule_probe(self):
        missing = [c.path for c in self._clips if os.path.normcase(c.path) not in self._probes]
        if not missing:
            self._update_hint_and_placeholder()
            return
        configured_ff = self.executable.text().strip()

        def work(cancel):
            ffmpeg = resolve_ffmpeg(configured_ff, cancel)
            found = {}
            for p in missing:
                key = os.path.normcase(p)
                if key not in found:
                    try:
                        found[key] = probe_video(ffmpeg, p, cancel, timeout=10.0)
                    except Exception:
                        found[key] = None
            return found

        self._probe_task.start(work)

    def _on_probes_ready(self, found: dict):
        if not isinstance(found, dict):
            return
        for key, probe in found.items():
            if probe is not None:
                self._probes[key] = probe
        for row, clip in enumerate(self._clips):
            cell = self.table.item(row, 3)
            if cell is None:
                continue
            probe = self._probes.get(os.path.normcase(clip.path))
            text = probe.summary if probe is not None else '待合成时校验'
            cell.setText(text)
            cell.setToolTip(text)
        self._update_hint_and_placeholder()

    def _start(self):
        if self.job.busy or len(self._clips) < 2:
            return
        clips_snapshot = tuple(self._clips)
        executable = self.executable.text().strip()
        options = MergeOptions(
            mode=self.mode_combo.currentData() or 'concat',
            lossless_auto=self.lossless_auto.isChecked(),
            output_path=self.output_edit.text().strip(),
            overwrite=self.overwrite.isChecked(),
            timeout=self.timeout.value(),
        )
        saved = dict(
            mode=options.mode,
            lossless_auto=options.lossless_auto,
            overwrite=options.overwrite,
            timeout=options.timeout,
            executable=executable,
        )
        try:
            self.config.set(self.namespace, saved)
        except OSError as exc:
            self.status.setText('设置保存失败：' + str(exc))
            return

        self._last_result = None
        self.last_output = ''
        self.progress.setValue(0)

        def work(cancel, progress):
            progress({'message': '正在检查本机 FFmpeg…', 'fraction': 0.01})
            ffmpeg = resolve_ffmpeg(executable, cancel)
            return merge_videos(clips_snapshot, options, ffmpeg, cancel, progress)

        self.job.start(work)

    def _refresh(self):
        busy = self.job.busy
        self.settings.setEnabled(not busy)
        self.table.setEnabled(not busy)
        self._sync_selection_controls()
        self.start_btn.setEnabled(not busy and len(self._clips) >= 2)
        self.cancel_btn.setEnabled(busy and not self.job.cancel_event.is_set())

        event = self.job.progress or {}
        if busy:
            if self.job.cancel_event.is_set():
                self.status.setText('正在取消任务并清理临时文件…')
            else:
                self.status.setText(event.get('message') or '正在拼接视频…')
                frac = event.get('fraction')
                if frac is not None:
                    self.progress.setValue(max(10, min(990, int(float(frac) * 1000))))
        elif self.job.error:
            self.status.setText(self.job.error)
        elif self.job.cancelled:
            self.status.setText('任务已取消，原视频未做任何修改')
        elif self.job.result is not None:
            result = self.job.result
            self.last_output = result.output
            self.progress.setValue(1000)
            self.status.setText(result.summary)
            if result is not self._last_result:
                self._last_result = result
                self.batchSucceeded.emit(result.summary)
        elif not self._clips:
            self.status.setText('请添加或拖入至少 2 段视频（也可在资源管理器选中视频后从动作轮盘唤出）')
        elif len(self._clips) == 1:
            self.status.setText('已载入 1 段视频，请再添加至少 1 段视频后开始拼接')
        else:
            self.status.setText('确认列表顺序后点击“开始拼接”')

        self.open_btn.setEnabled(bool(self.last_output) and not busy)
        self.to_gif_btn.setEnabled(bool(self.last_output) and not busy)

    def _open_output(self):
        if not self.last_output:
            return
        out = Path(self.last_output)
        if os.name == 'nt' and out.exists():
            try:
                subprocess.Popen(['explorer.exe', f'/select,{os.path.normpath(str(out))}'])
                return
            except OSError:
                pass
        folder = out.parent if out.parent.exists() else Path.cwd()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _send_to_gif(self):
        if self.last_output and Path(self.last_output).is_file():
            self.sendToGif.emit((self.last_output,))

    def closeEvent(self, event):
        event.ignore()
        self.hide()

    def reject(self):
        self.hide()
