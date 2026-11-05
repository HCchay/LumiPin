"""烘焙参数适配，复用转换工作台的队列、隐藏恢复和结果显示。

同一工作台也接收 Spine 3.8 导出的 .skel / .skel.bytes / .json：.spine 走“烘焙 + 精简”，
数据文件走“仅精简”。两类可以混排，由 spine_keyopt.run_spine_batch 统一调度，结果按表格行顺序回填。
"""
from dataclasses import asdict
from pathlib import Path
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (QWidget, QGridLayout, QLabel, QLineEdit, QComboBox, QSpinBox, QCheckBox, QFileDialog,
                             QHeaderView)
import app_paths
from conversion_dialog import ConversionDialog
from pro_features import RecorderVectorButton
from spine_bake import BakeOptions, engine_root, catalogs, run_bake_batch, has_pending_cleanup, identity
from spine_keyopt import (KeyoptFileResult, QUALITY_PX, COLOR_TOL, OUTPUT_FOLDER, MAX_FILES,
                          is_spine_data_path, run_spine_batch)
from ui_theme import S, is_dark_mode

BAKE_ONLY_TIP = '只对 .spine 工程（烘焙）生效；队列里没有 .spine 时不可用'
WARNED_LABEL = '成功（有提示）'
STATUS_LABELS = {'ok': '成功', 'success': '成功', 'failed': '失败', 'cancelled': '已取消', 'skipped': '未处理'}


def _kb(size):
    """字节数换算为 KB 文本：不足 100 KB 保留一位小数，否则取整。"""
    value = max(0, int(size or 0))/1024
    return f'{value:.1f}' if value < 100 else f'{value:.0f}'


class SpineBakeDialog(ConversionDialog):
    def __init__(self, config, job=None):
        super().__init__('bake', config, job)
        # 表格增加“方式”列；父类仍按「源文件 / 状态 / 输出」三列编号写入，由 _cell 换算到第 0、2、3 列。
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(['源文件', '方式', '状态', '输出'])
        header = self.table.horizontalHeader()
        # 精简行的输出摘要（帧 a→b · x→y KB · 0.50 px）比较长：源文件、方式、状态三列给固定初始宽度（可拖动调整），
        # 剩余宽度都留给输出列；四列平分时默认窗口下摘要会被截断。方式列只有“烘焙 + 精简 / 仅精简”两种文字，
        # 固定宽度比按内容收紧多留一点间距，不容易和状态列的文字连在一起读。
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        for column, width in ((0, 170), (1, 92), (2, 118)):
            self.table.setColumnWidth(column, S(width))
        self._finished_rows = set()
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
        # 目标版本 / 帧率 / 高级设置只影响 .spine 烘焙；保留标签引用，队列里没有 .spine 时一起变灰。
        self.target_label = QLabel('目标版本', self)
        self.fps_label = QLabel('帧率', self)
        grid.addWidget(self.target_label, 0, 0)
        grid.addWidget(self.target, 0, 1)
        grid.addWidget(QLabel('质量', self), 0, 2)
        grid.addWidget(self.quality, 0, 3)
        grid.addWidget(self.fps_label, 1, 0)
        grid.addWidget(self.fps, 1, 1)
        self.add_btn = RecorderVectorButton('添加文件', self, icon_name='plus')
        self.add_btn.clicked.connect(self._add_files)
        self.clear_btn = RecorderVectorButton('清空队列', self)
        self.clear_btn.clicked.connect(lambda: self.set_files(()))
        grid.addWidget(self.add_btn, 1, 2)
        grid.addWidget(self.clear_btn, 1, 3)
        self.output = QLineEdit(str(saved.get('output_directory', '') or ''), self)
        # 占位文字只写要点，避免在默认宽度下被截断；完整规则见 tooltip。
        self.output.setPlaceholderText(f'留空：写到原文件旁（skel / json 放进“{OUTPUT_FOLDER}”）')
        self.output.setToolTip('\n'.join((
            '留空时：',
            '· .spine：在各工程旁新建带图片的工程文件夹，同名自动编号',
            f'· skel / json：写到原文件旁的“{OUTPUT_FOLDER}”文件夹，文件名不变（再次处理会覆盖上次结果），'
            '并复制 atlas 与贴图',
            '填写后：两类结果都写到这个文件夹（请填写完整路径）')))
        self.output_browse = RecorderVectorButton('输出位置', self, icon_name='save')
        self.output_browse.clicked.connect(lambda: self._directory(self.output, '选择输出文件夹'))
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
        self.quality.setToolTip(self._quality_tip())
        for widget in self._bake_only_widgets()[:-1]:
            widget.setToolTip(BAKE_ONLY_TIP)
        # 三行分别说明 .spine、skel / json 的输出方式和通用规则；每行控制在默认窗口宽度内，不折行。
        self.hint.setText('\n'.join((
            '.spine：烘焙 + 精简 · 输出带图片的新工程文件夹，同名自动编号',
            f'.skel / .json：仅精简（限 Spine 3.8 导出）· 文件名不变，默认写到原文件旁“{OUTPUT_FOLDER}”'
            '并附带 atlas 与贴图',
            '原文件不改写 · 关闭窗口后继续后台处理')))
        # 多了“方式”列和三行说明：默认窗口比父类的 640×620 稍宽稍高，精简摘要能完整显示，队列也能多看到几行；
        # 打开时仍由 fit_dialog_to_screen 按屏幕可用区域收紧。
        self.resize(S(740), S(660))
        self._bake_ready = True
        self._cleanup_poll = QTimer(self)
        self._cleanup_poll.setInterval(500)
        self._cleanup_poll.timeout.connect(self._refresh)
        self._sync_queue()
        self.refresh_hud_theme()
        self._refresh()

    def _bake_only_widgets(self):
        """只影响 .spine 烘焙的控件；高级设置容器放在最后（容器本身不设 tooltip，避免子控件都弹出同一句）。"""
        return (self.target_label, self.target, self.fps_label, self.fps, self.advanced_toggle, self.advanced)

    def refresh_hud_theme(self):
        super().refresh_hud_theme()
        # 全局样式给 QLabel / QCheckBox 指定了固定文字色，禁用时不会自动变灰；在设置区补一条禁用色
        # （与矢量输入框的禁用色一致），队列里没有 .spine 时，烘焙专属的标签和“高级设置”也能看出不可用。
        settings = getattr(self, 'settings', None)
        if settings is not None:
            muted = '#636366' if is_dark_mode() else '#AEAEB2'
            settings.setStyleSheet(f'QLabel:disabled, QCheckBox:disabled {{ color: {muted}; }}')

    def _quality_tip(self):
        """质量档位说明：skel / json 精简按 QUALITY_PX 的像素偏差，未知档位按“均衡”处理。"""
        lines = ['skel / json 精简允许的最大偏差：']
        for row in range(self.quality.count()):
            pixels = QUALITY_PX.get(self.quality.itemData(row), QUALITY_PX['balanced'])
            lines.append(f'· {self.quality.itemText(row)}：{pixels:g} px')
        lines.append(f'· 颜色：统一 ≤ {COLOR_TOL*255:g}/255')
        lines.append('.spine 烘焙使用烘焙引擎的同名预设')
        return '\n'.join(lines)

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
        files, _ = QFileDialog.getOpenFileNames(self, '添加 Spine 文件', '',
                                                'Spine 文件 (*.spine *.skel *.skel.bytes *.json)')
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
                # .spine 工程走烘焙；3.8 导出的 .skel / .skel.bytes / .json（嗅探确认是骨架数据）走精简。
                accepted = path.is_file() and (path.suffix.casefold() == '.spine' or is_spine_data_path(path))
                (good if accepted else skipped).append(str(path))
        return VideoSelection(tuple(good), tuple(skipped))

    @staticmethod
    def _is_bake(path):
        # 与 run_spine_batch 的分组规则保持一致：.spine 走烘焙，其余数据文件只精简。
        return str(path).lower().endswith('.spine')

    def _has_bake(self):
        return any(self._is_bake(path) for path in self.paths)

    def set_files(self, paths):
        changed = super().set_files(paths)
        if changed and getattr(self, '_bake_ready', False):
            self._sync_queue()
        return changed

    def _sync_queue(self):
        """填写方式列并更新选区标签；.spine 为“烘焙 + 精简”，skel / json 为“仅精简”。"""
        for row, source in enumerate(self.paths):
            if self._is_bake(source):
                text, detail = '烘焙 + 精简', '.spine 工程：烘焙物理骨骼并精简关键帧，输出新工程'
            else:
                text, detail = '仅精简', 'Spine 3.8 导出数据：只精简关键帧，不烘焙'
            super()._cell(row, 1, text, detail)
        self.selection_label.setText(f'已选 {len(self.paths)} 个 Spine 文件'+
                                     (f' · 已跳过 {len(self.skipped)} 项非支持文件/文件夹' if self.skipped else ''))

    def _cell(self, row, column, text, detail=''):
        # 运行中，已完成行的状态列只接受结果回填：烘焙心跳在单项结束后仍会带着该行下标发送
        # “此项处理结束 · 已用 N 秒”，不拦下的话“成功 / 失败”会被这句话盖掉，直到整批结束才恢复。
        if (column == 1 and self.job.busy and not getattr(self, '_writing_result', False)
                and row in getattr(self, '_finished_rows', ())):
            return
        # 父类按三列编号（源文件 / 状态 / 输出）写入；四列表格里对应第 0、2、3 列，方式列由 _sync_queue 直接写。
        if self.table.columnCount() > 3:
            column = {0: 0, 1: 2, 2: 3}.get(column, column)
        super()._cell(row, column, text, detail)

    def _start(self):
        has_bake = self._has_bake()
        # 清理门控只针对烘焙：队列里有 .spine 时，才需要等上一批烘焙进程确认停止。
        if self.job.busy or (has_bake and has_pending_cleanup()) or not 1 <= len(self.paths) <= MAX_FILES:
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
        self._finished_rows = set()
        self.detail.hide()
        self.progress.setValue(0)
        for index in range(len(paths)):
            self._cell(index, 1, '待处理')
            self._cell(index, 2, '—')
        directory = self.config.base_dir
        # 先精简 skel / json，再把 .spine 整组交给烘焙；bake_runner 运行时才查找 run_bake_batch，便于测试替换。
        self.job.start(lambda cancel, progress: run_spine_batch(
            paths, options, directory, cancel, progress, bake_runner=lambda *args: run_bake_batch(*args)))

    def _refresh(self):
        super()._refresh()
        if not getattr(self, '_bake_ready', False):
            return
        busy = self.job.busy
        has_bake = self._has_bake()
        # 队列里只有 skel / json（没有 .spine）时，烘焙专属设置变灰；空队列保持可用，便于先选好烘焙参数再添加工程。
        # 运行中由外层 settings 容器统一禁用，结束后按这里的状态恢复。
        for widget in self._bake_only_widgets():
            widget.setEnabled(has_bake or not self.paths)
        if busy:
            self._sync_progress()
        if len(self.paths) > MAX_FILES:
            self.start_btn.setEnabled(False)
            self.status.setText(f'每批最多 {MAX_FILES} 个文件，请清空后分批添加')
        elif not busy and not self.paths:
            self.status.setText('请点击“添加文件”，或在资源管理器选中 .spine / .skel / .json 后通过 X2 轮盘调用')
        error = ''
        if not busy and self.job.result is not None and getattr(self.job.result, 'error', ''):
            error = self.job.result.error
            self.status.setText(self.status.text()+'\n'+error.splitlines()[0][:240])
        elif not busy and self.job.error:
            error = self.job.error
            self.status.setText(error.splitlines()[0][:240])
        self.status.setToolTip(error)
        if has_bake and has_pending_cleanup():
            self.start_btn.setEnabled(False)
            self._cleanup_poll.start()
        else:
            self._cleanup_poll.stop()

    def _sync_progress(self):
        """混合队列先精简再烘焙，行号不按处理顺序递增；进度按“已完成行数 + 当前行进度”计算，避免倒退。"""
        total = max(1, len(self.paths))
        finished = getattr(self, '_finished_rows', set())
        event = self.job.progress or {}
        index, fraction = event.get('index'), 0.0
        if isinstance(index, int) and 0 <= index < len(self.paths) and index not in finished:
            try:
                fraction = min(1.0, max(0.0, float(event.get('fraction') or 0)))
            except (TypeError, ValueError):
                fraction = 0.0
        self.progress.setValue(round(min(total, len(finished)+fraction)*1000/total))

    def _file_result(self, index, item):
        # 结果回填期间允许改写已完成行的状态列（见 _cell）。
        self._writing_result = True
        try:
            if isinstance(item, KeyoptFileResult):
                self._keyopt_result(index, item)
            else:
                super()._file_result(index, item)
        finally:
            self._writing_result = False
        finished = getattr(self, '_finished_rows', None)
        if finished is not None:
            finished.add(index)

    def _keyopt_result(self, index, item):
        """精简行：状态列显示结果，输出列显示帧数、体积与最大偏差，完整信息放在 tooltip。"""
        status, error = item.status, item.error or ''
        warnings = tuple(str(text) for text in (item.warnings or ()) if str(text).strip())
        notes = ('提示：\n'+'\n'.join('· '+text for text in warnings)) if warnings else ''
        ok = status in ('ok', 'success')
        label = WARNED_LABEL if ok and warnings else STATUS_LABELS.get(status, status)
        detail = error or notes or label
        if error and notes:
            detail += '\n'+notes
        self._cell(index, 1, label, detail)
        if not ok:
            self._cell(index, 2, '—', error or label)
            return
        before, after = int(item.keys_before or 0), int(item.keys_after or 0)
        pixels, color = float(item.max_world_px or 0), float(item.max_color or 0)
        output_dir = str(item.output_dir or (Path(item.output).parent if item.output else ''))
        change = ''
        if before > 0:
            ratio = (before-after)*100/before
            change = f'（减少 {ratio:.1f}%）' if ratio >= 0 else f'（增加 {-ratio:.1f}%）'
        lines = ['输出：'+str(item.output or output_dir)] if (item.output or output_dir) else []
        lines += [f'关键帧：{before} → {after}'+change,
                  f'体积：{_kb(item.size_before)} KB → {_kb(item.size_after)} KB',
                  f'最大位置偏差：{pixels:.3f} px',
                  f'最大颜色偏差：{color:.2f}/255']
        if notes:
            lines.append(notes)
        self._cell(index, 2, f'帧 {before}→{after} · {_kb(item.size_before)}→{_kb(item.size_after)} KB · {pixels:.2f} px',
                   '\n'.join(lines))
        if output_dir:
            self._outputs[index] = output_dir

    def _show_detail(self):
        row = self.table.currentRow()
        item = self.table.item(row, 2 if self.table.columnCount() > 3 else 1)
        text = item.toolTip() if item and item.text() in ('失败', '已取消', '未处理', WARNED_LABEL) else ''
        self.detail.setText(text[:400])
        self.detail.setToolTip(text)
        self.detail.setVisible(bool(text))

    def _batch_succeeded(self, items):
        keyopt = [item for item in items if isinstance(item, KeyoptFileResult)]
        if not keyopt:
            super()._batch_succeeded(items)
            return
        # 含精简项时不自动收起，方便查看帧数与偏差；只有窗口已关闭、在后台处理时才发摘要提示。
        if not self.isVisible():
            before = sum(int(item.keys_before or 0) for item in keyopt)
            after = sum(int(item.keys_after or 0) for item in keyopt)
            self.batchSucceeded.emit(f'已成功处理 {len(items)} 项 · 精简关键帧 {before}→{after}')

    def showEvent(self, event):
        super().showEvent(event)
        # 重开已有结果时也重读清理状态；不改变队列，不自动重新开始。
        self._refresh()
