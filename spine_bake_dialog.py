"""烘焙参数适配，复用转换工作台的队列、隐藏恢复和结果显示。"""
from dataclasses import asdict
from pathlib import Path
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import QWidget, QGridLayout, QLabel, QLineEdit, QComboBox, QSpinBox, QCheckBox, QFileDialog
import app_paths
from conversion_dialog import ConversionDialog
from pro_features import RecorderVectorButton
from spine_bake import BakeOptions, engine_root, catalogs, run_bake_batch, has_pending_cleanup, identity
from ui_theme import S


class SpineBakeDialog(ConversionDialog):
    def __init__(self, config, job=None):
        super().__init__('bake', config, job)
        saved = config.get('SpineBake', {}) or {}
        if not isinstance(saved, dict):
            saved = {}
        previous = self.settings
        layout = self.scroll.widget().layout()
        index = layout.indexOf(previous)
        layout.removeWidget(previous)
        previous.hide()
        previous.deleteLater()
        self.settings = QWidget(self)
        grid = QGridLayout(self.settings)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(S(8))
        self.target = QComboBox(self)
        self.quality = QComboBox(self)
        try:
            targets, qualities = catalogs(engine_root(saved.get('engine_directory', '')))
        except (OSError, ValueError, KeyError, TypeError):
            targets = {value:{'id':value} for value in ('3.8','4.3')}
            qualities = {key:{'name':title} for key,title in
                         (('precise','高保真'),('balanced','均衡（推荐）'),('compact','优先精简'))}
        for target in sorted(targets, key=lambda value: (value not in ('3.8','4.3'), value)):
            self.target.addItem('Spine '+target, target)
        self.target.setCurrentIndex(max(0, self.target.findData(saved.get('target', '3.8'))))
        for quality, preset in qualities.items():
            self.quality.addItem(preset['name'], quality)
        self.quality.setCurrentIndex(max(0, self.quality.findData(saved.get('quality', 'balanced'))))

        def spin(name, default, low, high):
            widget = QSpinBox(self)
            widget.setRange(low, high)
            try:
                widget.setValue(int(saved.get(name, default)))
            except (ValueError, TypeError):
                widget.setValue(default)
            return widget

        self.fps = spin('fps', 60, 1, 240)
        grid.addWidget(QLabel('目标版本', self), 0, 0)
        grid.addWidget(self.target, 0, 1)
        grid.addWidget(QLabel('质量', self), 0, 2)
        grid.addWidget(self.quality, 0, 3)
        grid.addWidget(QLabel('帧率', self), 1, 0)
        grid.addWidget(self.fps, 1, 1)
        self.add_btn = RecorderVectorButton('添加工程', self, icon_name='plus')
        self.add_btn.clicked.connect(self._add_files)
        self.clear_btn = RecorderVectorButton('清空队列', self)
        self.clear_btn.clicked.connect(lambda: self.set_files(()))
        grid.addWidget(self.add_btn, 1, 2)
        grid.addWidget(self.clear_btn, 1, 3)
        self.output = QLineEdit(str(saved.get('output_directory', '') or ''), self)
        self.output.setPlaceholderText('留空：在各源工程旁生成新文件夹')
        self.output_browse = RecorderVectorButton('输出位置', self, icon_name='save')
        self.output_browse.clicked.connect(lambda: self._directory(self.output, '选择烘焙输出文件夹'))
        grid.addWidget(self.output, 2, 0, 1, 3)
        grid.addWidget(self.output_browse, 2, 3)
        self.advanced_toggle = QCheckBox('高级设置', self)
        grid.addWidget(self.advanced_toggle, 3, 0, 1, 4)
        self.advanced = QWidget(self)
        advanced = QGridLayout(self.advanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.setSpacing(S(8))
        # 打包版随包附带烘焙引擎与 Node.js，留空时的默认来源与源码版不同，说明文字按实际来源显示。
        bundled_engine = app_paths.bundled_spine_bake()
        bundled_node = bool(bundled_engine) and (bundled_engine / 'runtime' / 'node.exe').is_file()
        self.engine = QLineEdit(str(saved.get('engine_directory', '') or ''), self)
        self.engine.setPlaceholderText('自动使用随包的 SpineBake 引擎' if bundled_engine else '自动使用已安装的 SpineBake 引擎')
        self.node = QLineEdit(str(saved.get('node', '') or ''), self)
        self.node.setPlaceholderText('自动使用随包的 Node.js' if bundled_node else '复用本机 Node.js 或独立工具设置')
        self.spine = QLineEdit(str(saved.get('spine', '') or ''), self)
        self.spine.setPlaceholderText('复用本机 Spine.com 或独立工具设置')
        self.images = QLineEdit(str(saved.get('images', '') or ''), self)
        self.images.setPlaceholderText('留空使用各工程自己的图片引用')
        for row, (label, editor, directory) in enumerate((('烘焙引擎',self.engine,True),
                ('Node.js',self.node,False),('Spine CLI',self.spine,False),('图片目录',self.images,True))):
            advanced.addWidget(QLabel(label, self), row, 0)
            advanced.addWidget(editor, row, 1)
            button = RecorderVectorButton('选择', self)
            if directory:
                button.clicked.connect(lambda checked=False,e=editor,t=label: self._directory(e,'选择'+t))
            else:
                button.clicked.connect(lambda checked=False,e=editor,t=label: self._program(e,t))
            advanced.addWidget(button, row, 2)
        self.timeout = spin('timeout', 1800, 1, 86400)
        self.timeout.setSuffix(' 秒')
        advanced.addWidget(QLabel('单工程超时', self), 4, 0)
        advanced.addWidget(self.timeout, 4, 1)
        source = ('烘焙引擎与 Node.js 已随包附带，只调用本机已安装的 Spine.com；' if bundled_node else
                  '只调用已安装的 Node.js 和 Spine.com；')
        note = QLabel(source + '使用已有的 4.3.26 及目标版本缓存。默认 CPU 串行处理，不下载或更改独立工具设置。', self)
        note.setWordWrap(True)
        self.environment_note = note
        advanced.addWidget(note, 5, 0, 1, 3)
        grid.addWidget(self.advanced, 4, 0, 1, 4)
        self.advanced.hide()
        self.advanced_toggle.toggled.connect(self.advanced.setVisible)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.insertWidget(index, self.settings)
        self.hint.setText('输出带图片的新工程文件夹 · 原工程不改写 · 同名自动编号 · 关闭窗口后继续后台处理')
        self._bake_ready = True
        self._cleanup_poll = QTimer(self)
        self._cleanup_poll.setInterval(500)
        self._cleanup_poll.timeout.connect(self._refresh)
        self.refresh_hud_theme()
        self._refresh()

    def _directory(self, editor, title):
        value = QFileDialog.getExistingDirectory(self, title, editor.text())
        if value:
            editor.setText(value)

    def _program(self, editor, title):
        value, _ = QFileDialog.getOpenFileName(self, '选择'+title, editor.text(),
            '命令行程序 (node.exe Spine.com)' if editor is self.node else 'Spine 命令行 (Spine.com)')
        if value:
            editor.setText(value)

    def _add_files(self):
        if self.job.busy:
            return
        files, _ = QFileDialog.getOpenFileNames(self, '添加 Spine 工程', '', 'Spine 工程 (*.spine)')
        if files:
            self.set_files((*self.paths, *files))

    @staticmethod
    def _spine_selection(paths):
        from video_gif import VideoSelection
        good, skipped, seen = [], [], set()
        for raw in paths:
            path = Path(raw).absolute()
            key = identity(path)
            if key not in seen:
                seen.add(key)
                (good if path.is_file() and path.suffix.casefold() == '.spine' else skipped).append(str(path))
        return VideoSelection(tuple(good), tuple(skipped))

    def _start(self):
        if self.job.busy or has_pending_cleanup() or not 1 <= len(self.paths) <= 500:
            return
        options = BakeOptions(target=self.target.currentData(), quality=self.quality.currentData(),
                              fps=self.fps.value(), output_directory=self.output.text().strip(),
                              engine_directory=self.engine.text().strip(), node=self.node.text().strip(),
                              spine=self.spine.text().strip(), images=self.images.text().strip(),
                              timeout=self.timeout.value())
        try:
            self.config.set('SpineBake', asdict(options))
        except OSError as exc:
            self.status.setText('设置保存失败：'+str(exc))
            return
        paths = tuple(self.paths)
        self._last_result, self._outputs = None, {}
        self.detail.hide()
        self.progress.setValue(0)
        for index in range(len(paths)):
            self._cell(index, 1, '待处理')
            self._cell(index, 2, '—')
        directory = self.config.base_dir
        self.job.start(lambda cancel, progress: run_bake_batch(paths, options, directory, cancel, progress))

    def _refresh(self):
        super()._refresh()
        if not getattr(self, '_bake_ready', False):
            return
        if len(self.paths) > 500:
            self.start_btn.setEnabled(False)
            self.status.setText('每批最多 500 个工程，请清空后分批添加')
        elif not self.job.busy and not self.paths:
            self.status.setText('请点击“添加工程”，或在资源管理器选中 .spine 后通过 X2 轮盘调用')
        if not self.job.busy and self.job.result is not None and self.job.result.error:
            self.status.setText(self.status.text()+'\n'+self.job.result.error.splitlines()[0][:240])
            self.status.setToolTip(self.job.result.error)
        elif not self.job.busy and self.job.error:
            self.status.setText(self.job.error.splitlines()[0][:240])
            self.status.setToolTip(self.job.error)
        if has_pending_cleanup():
            self.start_btn.setEnabled(False)
            self._cleanup_poll.start()
        else:
            self._cleanup_poll.stop()

    def showEvent(self, event):
        super().showEvent(event)
        # 重开已有结果时也重读清理状态；不改变队列，不自动重新开始。
        self._refresh()
