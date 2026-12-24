"""视频与 Spine 的批量工作台。关窗隐藏，任务及结果由宿主持有。"""
import os
from pathlib import Path
from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QWidget,
                             QSpinBox, QCheckBox, QLineEdit, QFileDialog, QComboBox,
                             QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView, QProgressBar,
                             QScrollArea, QFrame, QLayout)
from pro_features import (ProHudDialog, RecorderVectorButton, RecorderVectorComboBox,
                          VectorLineEdit, VectorProgressBar, VectorSpinBox)
from ui_theme import S, FS, is_dark_mode
from video_gif import GifOptions, select_videos, resolve_ffmpeg, convert_batch
from conversion_jobs import ConversionJob


class ConversionDialog(ProHudDialog):
    batchSucceeded = pyqtSignal(str)

    def __init__(self, kind, config, job=None):
        super().__init__()
        if kind not in ('gif', 'compress', 'spine', 'bake'):
            raise ValueError('未知转换类型')
        self.is_video = kind in ('gif', 'compress')
        self.kind, self.config = kind, config
        self.job = job or ConversionJob(self)
        self.paths, self.skipped = (), ()
        self._last_result = None
        self._outputs = {}
        self.namespace = {'gif': 'VideoGif', 'compress': 'VideoCompress', 'spine': 'SpineExport', 'bake': 'SpineBake'}[kind]
        saved = config.get(self.namespace, {}) or {}
        if not isinstance(saved, dict):
            saved = {}
        self.title = {'gif': '视频转 GIF', 'compress': '压缩视频', 'spine': 'Spine 单页导出', 'bake': 'Spine 烘焙 / 精简'}[kind]
        self.setWindowTitle('LumiPin · '+self.title)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SetNoConstraint)
        root.setContentsMargins(S(30), S(26), S(30), S(26))
        root.setSpacing(S(10))
        icon = {'gif':'gif','compress':'video_compress','spine':'save','bake':'play'}[kind]
        root.addLayout(self.build_hud_header(icon, '#0A84FF', self.title))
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
        self.settings = QWidget(self)
        grid = QGridLayout(self.settings)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(S(8))

        def spin(key, default, low, high):
            widget = VectorSpinBox(self)
            widget.setRange(low, high)
            try:
                widget.setValue(int(saved.get(key, default)))
            except (ValueError, TypeError):
                widget.setValue(default)
            return widget

        if kind == 'gif':
            self.fps = spin('fps', 30, 1, 60)
            # 不能命名为 self.width，否则会覆盖 QWidget.width()。
            self.max_width = spin('max_width', 720, 0, 10000)
            self.max_width.setSpecialValueText('原宽')
            grid.addWidget(QLabel('帧率'), 0, 0)
            grid.addWidget(self.fps, 0, 1)
            grid.addWidget(QLabel('最大宽度'), 0, 2)
            grid.addWidget(self.max_width, 0, 3)
            self.overwrite = QCheckBox('覆盖同名 GIF（关闭时自动编号）', self)
            self.overwrite.setChecked(bool(saved.get('overwrite', False)))
            grid.addWidget(self.overwrite, 1, 0, 1, 4)
            hint = '输出在原视频旁 · 只缩小不放大'
        elif kind == 'compress':
            def combo(key, choices):
                widget = RecorderVectorComboBox(self)
                for label, value in choices:
                    widget.addItem(label, value)
                widget.setCurrentIndex(max(0, widget.findData(saved.get(key, choices[0][1]))))
                return widget

            self.mode = combo('mode', [('按画质', 'quality'), ('限制体积', 'size')])
            self.quality = combo('crf', [('均衡 · CRF 23', 23), ('高清 · CRF 18', 18), ('更小 · CRF 28', 28)])
            self.target_mb = spin('target_mb', 20, 1, 10240)
            self.target_mb.setSuffix(' MB')
            self.resolution = combo('max_height', [('保持原尺寸', 0), ('最高 1080p', 1080),
                                                   ('最高 720p', 720), ('最高 480p', 480)])
            self.keep_audio = QCheckBox('保留声音', self)
            self.keep_audio.setChecked(bool(saved.get('keep_audio', True)))
            self.quality_label = QLabel(self)
            grid.addWidget(QLabel('压缩方式'), 0, 0)
            grid.addWidget(self.mode, 0, 1)
            grid.addWidget(self.quality_label, 0, 2)
            grid.addWidget(self.quality, 0, 3)
            grid.addWidget(self.target_mb, 0, 3)
            grid.addWidget(QLabel('分辨率'), 1, 0)
            grid.addWidget(self.resolution, 1, 1)
            grid.addWidget(self.keep_audio, 1, 2, 1, 2)
            hint = ''
        else:
            self.page = RecorderVectorComboBox(self)
            for number in (512, 1024, 2048):
                self.page.addItem(str(number), number)
            self.page.setCurrentIndex(max(0, self.page.findData(saved.get('max_page', 1024))))
            self.packing = RecorderVectorComboBox(self)
            for text, data in (('多边形', 'polygons'), ('矩形', 'rectangles')):
                self.packing.addItem(text, data)
            self.packing.setCurrentIndex(max(0, self.packing.findData(saved.get('packing', 'polygons'))))
            grid.addWidget(QLabel('单页上限'), 0, 0)
            grid.addWidget(self.page, 0, 1)
            grid.addWidget(QLabel('打包方式'), 0, 2)
            grid.addWidget(self.packing, 0, 3)
            self.premultiply_alpha = QCheckBox('预乘 Alpha（默认关闭，使用直通 Alpha 避免半透明变黑）', self)
            self.premultiply_alpha.setChecked(bool(saved.get('premultiply_alpha', False)))
            grid.addWidget(self.premultiply_alpha, 1, 0, 1, 4)
            hint = 'Spine 3.8.84 · 默认直通 Alpha 防发黑 · 输出“骨架名_导出” · 原输出先备份'
        self.timeout = spin('timeout', {'gif': 1800, 'compress': 3600}.get(kind, 900), 1, 86400)
        self.timeout.setSuffix(' 秒')
        timeout_label = QLabel('每文件超时' if self.is_video else '单工程超时')
        grid.addWidget(timeout_label, 2, 0)
        grid.addWidget(self.timeout, 2, 1, 1, 3)
        self.executable = VectorLineEdit(str(saved.get('executable', '') or ''), self)
        self.executable.setPlaceholderText('自动查找本机 FFmpeg' if self.is_video else '自动查找本机 Spine 3.8')
        self.browse = RecorderVectorButton('选择 FFmpeg' if self.is_video else '选择 Spine', self)
        self.browse.clicked.connect(self._browse)
        grid.addWidget(self.executable, 3, 0, 1, 3)
        grid.addWidget(self.browse, 3, 3)
        self.add_btn = RecorderVectorButton('添加文件' if self.is_video else '添加工程', self, icon_name='plus')
        self.add_btn.clicked.connect(self._add_files)
        if kind == 'compress':
            self.advanced = RecorderVectorButton('更多设置', self)
            self.advanced.setCheckable(True)
            self.advanced.toggled.connect(lambda checked: self.advanced.setText('收起设置' if checked else '更多设置'))
            for widget in (timeout_label, self.timeout, self.executable, self.browse):
                self.advanced.toggled.connect(widget.setVisible)
                widget.hide()
            grid.addWidget(self.add_btn, 4, 0, 1, 2)
            grid.addWidget(self.advanced, 4, 2, 1, 2)
        else:
            grid.addWidget(self.add_btn, 4, 0, 1, 4)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        content.addWidget(self.settings)
        self.hint = QLabel(hint, self)
        self.hint.setWordWrap(True)
        content.addWidget(self.hint)
        if kind == 'compress':
            self.mode.currentIndexChanged.connect(self._compression_mode)
            self._compression_mode()
        self.table = QTableWidget(0, 3, self)
        self.table.setHorizontalHeaderLabels(['源文件', '状态', '输出'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(S(30))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setMinimumHeight(S(130))
        self.table.setShowGrid(False)
        self.table.itemSelectionChanged.connect(self._show_detail)
        content.addWidget(self.table, 1)
        self.progress = VectorProgressBar(self)
        self.progress.setMinimumHeight(S(20))
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        root.addWidget(self.progress)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.detail = QLabel(self)
        self.detail.setWordWrap(True)
        self.detail.setMaximumHeight(S(66))
        self.detail.hide()
        root.addWidget(self.detail)
        footer = QHBoxLayout()
        self.open_btn = RecorderVectorButton('打开输出位置', self, icon_name='redo')
        self.open_btn.clicked.connect(self._open_output)
        footer.addWidget(self.open_btn)
        footer.addStretch()
        self.cancel_btn = RecorderVectorButton('取消任务', self, icon_name='close')
        self.cancel_btn.clicked.connect(self.job.cancel)
        footer.addWidget(self.cancel_btn)
        self.start_btn = RecorderVectorButton({'gif':'开始转换','compress':'开始压缩','spine':'开始导出','bake':'开始处理'}[kind], self,
                                              primary=True, icon_name='play')
        self.start_btn.clicked.connect(self._start)
        footer.addWidget(self.start_btn)
        root.addLayout(footer)
        self.job.changed.connect(self._refresh)
        self.resize(S(640), S(590 if kind == 'compress' else 620))
        self.refresh_hud_theme()
        self.set_files(())

    def refresh_hud_theme(self):
        super().refresh_hud_theme()
        # 输入框、下拉框与进度条均为纯矢量控件，按系统主题在 paintEvent 中自绘，这里只需重绘。
        for name in ('settings', 'progress'):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.update()

    def _compression_mode(self):
        limited = self.mode.currentData() == 'size'
        self.quality_label.setText('每个上限' if limited else '画质')
        self.quality.setVisible(not limited)
        self.target_mb.setVisible(limited)
        self.hint.setText(('两遍编码 · 每个视频单独限额' if limited else 'H.264 · 保持原帧率') +
                          ' · 在原片旁另存 MP4 · 仅保留更小的副本')

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(self, '选择已安装的程序', self.executable.text(), '程序 (*.exe)')
        if path:
            self.executable.setText(path)

    def _add_files(self):
        if self.job.busy:
            return
        from video_gif import VIDEO_EXTENSIONS
        file_filter = ('视频 ('+' '.join('*'+ext for ext in sorted(VIDEO_EXTENSIONS))+')'
                       if self.is_video else 'Spine 工程 (*.spine)')
        files, _ = QFileDialog.getOpenFileNames(self, '添加视频' if self.is_video else '添加 Spine 工程',
                                               '', file_filter)
        if files:
            self.set_files((*self.paths, *files))

    def set_files(self, paths):
        if self.job.busy:
            return False
        selection = select_videos(paths) if self.is_video else self._spine_selection(paths)
        if (selection.videos == self.paths and selection.skipped == self.skipped
                and (self.job.result is not None or self.job.error or self.job.cancelled)):
            return True  # 同一选区再次唤出用于查看结果；显式点击开始才重新执行。
        self.paths, self.skipped = selection.videos, selection.skipped
        self.job.reset()
        self._last_result, self._outputs = None, {}
        self.detail.hide()
        self.table.setRowCount(len(self.paths))
        for index, source in enumerate(self.paths):
            self._cell(index, 0, Path(source).name, source)
            self._cell(index, 1, '待处理')
            self._cell(index, 2, '—')
        size = ''
        if self.kind == 'compress' and self.paths:
            try:
                size = f' · {sum(Path(p).stat().st_size for p in self.paths) / 1e6:.2f} MB'
            except OSError:
                pass  # 选中文件已发生变化，启动压缩时按文件报告。
        self.selection_label.setText(f'已选 {len(self.paths)} 个'+('视频' if self.is_video else 'Spine 工程')+size+
                                     (f' · 已跳过 {len(self.skipped)} 项非支持文件/文件夹' if self.skipped else ''))
        self.selection_label.setToolTip('\n'.join(self.skipped))
        self.progress.setValue(0)
        self._refresh()
        return True

    @staticmethod
    def _spine_selection(paths):
        from video_gif import VideoSelection
        good, skipped, seen = [], [], set()
        for raw in paths:
            path = Path(raw).absolute()
            key = os.path.normcase(str(path))
            if key not in seen:
                seen.add(key)
                (good if path.is_file() and path.suffix.lower() == '.spine' else skipped).append(str(path))
        return VideoSelection(tuple(good), tuple(skipped))

    def _cell(self, row, column, text, detail=''):
        item = QTableWidgetItem(str(text))
        item.setToolTip(str(detail or text))
        self.table.setItem(row, column, item)

    def _start(self):
        if self.kind == 'bake':
            self.status.setText('Spine 烘焙请从对应烘焙入口打开，未调用单页导出')
            return
        if self.job.busy or not self.paths:
            return
        paths, skipped, executable = tuple(self.paths), tuple(self.skipped), self.executable.text().strip()
        if self.is_video:
            if self.kind == 'compress':
                from video_compress import CompressionOptions, compress_batch
                saved = dict(mode=self.mode.currentData(), target_mb=self.target_mb.value(),
                             crf=self.quality.currentData(), max_height=self.resolution.currentData(),
                             keep_audio=self.keep_audio.isChecked(), timeout=self.timeout.value(), executable=executable)
                options = CompressionOptions(crf=saved['crf'], max_height=saved['max_height'],
                                             target_mb=saved['target_mb'] if saved['mode'] == 'size' else 0,
                                             keep_audio=saved['keep_audio'], timeout=saved['timeout'])
                convert = compress_batch
            else:
                options = GifOptions(self.fps.value(), self.max_width.value(), self.timeout.value(), self.overwrite.isChecked())
                saved = dict(fps=options.fps, max_width=options.max_width, timeout=options.timeout,
                             overwrite=options.overwrite, executable=executable)
                convert = convert_batch
            def work(cancel, progress):
                from video_gif import VideoSelection
                progress({'message': '正在检查本机 FFmpeg…'})
                ffmpeg = resolve_ffmpeg(executable, cancel)
                return convert(VideoSelection(paths, skipped), options, ffmpeg, cancel, progress)
        else:
            from spine_export import SpineOptions, export_spine_batch
            options = SpineOptions(max_page=self.page.currentData(), packing=self.packing.currentData(),
                                   spine_exe=executable or None, timeout=self.timeout.value(),
                                   premultiply_alpha=self.premultiply_alpha.isChecked())
            saved = dict(max_page=options.max_page, packing=options.packing, timeout=options.timeout,
                         premultiply_alpha=options.premultiply_alpha, executable=executable)
            def work(cancel, progress):
                return export_spine_batch(paths, options, cancel, progress)
        try:
            self.config.set(self.namespace, saved)
        except OSError as exc:
            self.status.setText('设置保存失败：'+str(exc))
            return
        self._last_result, self._outputs = None, {}
        for index in range(len(paths)):
            self._cell(index, 1, '待处理')
            self._cell(index, 2, '—')
        self.detail.hide()
        self.progress.setValue(0)
        self.job.start(work)

    def _refresh(self):
        busy = self.job.busy
        self.settings.setEnabled(not busy)
        self.start_btn.setEnabled(not busy and bool(self.paths))
        self.cancel_btn.setEnabled(busy and not self.job.cancel_event.is_set())
        self.open_btn.setEnabled(bool(self._outputs))
        if busy:
            event = self.job.progress or {}
            index = int(event.get('index', 0)) - (1 if self.kind == 'spine' else 0)
            message = event.get('message', '')
            if 0 <= index < len(self.paths) and ('index' in event):
                status = event.get('status', '')
                stage = {'palette': '生成调色板', 'encode': '编码 GIF'}.get(event.get('stage'), '处理中')
                # 带终态但缺少 result 的事件按普通进度显示，避免取 event['result'] 时出错。
                if (self.kind in ('gif', 'compress', 'bake') and status in ('ok', 'success', 'failed', 'cancelled', 'skipped')
                        and event.get('result') is not None):
                    self._file_result(index, event['result'])
                    self.progress.setValue(round((index+1)*1000/max(1, len(self.paths))))
                else:
                    text = message or f'{stage} · 已运行 {event.get("elapsed", 0):.0f} 秒'
                    self._cell(index, 1, text, text)
                    fraction = event.get('fraction') or 0
                    self.progress.setValue(round((index+fraction)*1000/max(1, len(self.paths))))
                detail = (message or stage) if status not in ('ok', 'failed', 'cancelled') else '处理完成'
                message = f'{index+1}/{len(self.paths)} · '+Path(self.paths[index]).name+' · '+detail
            self.status.setText('正在取消，等待当前进程退出并清理临时文件…' if self.job.cancel_event.is_set()
                                else (message or '正在准备…')+' · 关闭窗口后继续后台处理')
        elif self.job.result is not None:
            result = self.job.result
            if self._last_result is not result:
                self._last_result = result
                items = result.files if self.is_video else result.items
                for index, item in enumerate(items):
                    self._file_result(index, item)
                if (not self.job.cancelled and not getattr(result, 'error', '') and len(items) == len(self.paths) and items
                        and len(self._outputs) == len(items)
                        and all(item.status in ('ok', 'success') for item in items)):
                    # 只在新批次全部成功时收起；重新打开查看历史结果时不再次自动隐藏。
                    self._batch_succeeded(items)
            summary = result.summary if self.is_video else (
                f'成功 {result.success} · 失败 {result.failed} · 取消 {result.cancelled} · 跳过 {result.skipped+len(self.skipped)}')
            if self.kind == 'compress' and len(result.files) == 1 and result.files[0].status == 'skipped':
                summary = result.files[0].error
            self.status.setText(('已取消 · ' if self.job.cancelled else '处理结束 · ')+summary)
            self.progress.setValue(1000)
        elif self.job.error:
            self.status.setText(self.job.error)
        elif self.job.cancelled:
            self.status.setText('已取消，未开始的文件未处理')
        else:
            self.status.setText('就绪，点击开始。' if self.paths else '请在资源管理器选中文件，再通过 X2 轮盘调用此动作。')
        self.open_btn.setEnabled(bool(self._outputs))

    def _batch_succeeded(self, items):
        """新批次全部成功时调用；默认收起窗口并发出成功提示，子类可按需改写。"""
        self.hide()
        self.batchSucceeded.emit(self.job.result.summary if self.kind == 'compress' else f'已成功输出 {len(items)} 项')

    def _file_result(self, index, item):
        status = item.status
        error = item.error or ''
        output = item.output if self.is_video else item.output_dir
        label = {'ok': '成功', 'success': '成功', 'failed': '失败', 'cancelled': '已取消', 'skipped': '未处理'}.get(status, status)
        if self.kind == 'compress' and output:
            label = item.reduction
        self._cell(index, 1, label, error or label)
        self._cell(index, 2, Path(output).name if output else '—', output or error)
        if output and status in ('ok', 'success'):
            self._outputs[index] = str(output)

    def _show_detail(self):
        row = self.table.currentRow()
        item = self.table.item(row, 1)
        text = item.toolTip() if item and item.text() in ('失败', '已取消', '未处理') else ''
        self.detail.setText(text[:400])
        self.detail.setToolTip(text)
        self.detail.setVisible(bool(text))

    def _open_output(self):
        output = self._outputs.get(self.table.currentRow()) or next(iter(self._outputs.values()), '')
        if output:
            path = Path(output)
            folder = path.parent if self.is_video else path
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def reject(self):
        self.hide()  # 窗口与任务独立；不取消、不销毁、保留进度和结果。

    def closeEvent(self, event):
        self.hide()
        event.accept()
