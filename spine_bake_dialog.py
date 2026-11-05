"""烘焙参数适配，复用转换工作台的队列、隐藏恢复和结果显示。

同一工作台也接收 Spine 3.8 导出的 .skel / .skel.bytes / .json：.spine 按保存版本分流，3.8 保存的工程走
“精简工程”（在原工程旁生成「原名_精简.spine」），其他版本或识别不了版本的工程走“烘焙 + 精简”；
数据文件走“仅精简”。几类可以混排，由 spine_keyopt.run_spine_batch 统一调度，结果按表格行顺序回填。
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
from spine_keyopt_project import PROJECT_SUFFIX, spine_kind
from ui_theme import S, is_dark_mode

BAKE_ONLY_TIP = '只对需要烘焙的 .spine 工程生效（非 3.8 保存）；队列里没有这类工程时不可用'
CLI_TIP = '烘焙与精简 3.8 工程都会用到；队列里只有 skel / json 时不可用'
WARNED_LABEL = '成功（有提示）'
STATUS_LABELS = {'ok': '成功', 'success': '成功', 'failed': '失败', 'cancelled': '已取消', 'skipped': '未处理'}
# 方式列的（文字, 悬停说明），键与 spine_keyopt_project.spine_kind 的分流结果一致。
METHOD_LABELS = {
    'project': ('精简工程', f'Spine 3.8 工程：精简关键帧，在原工程旁生成“原名{PROJECT_SUFFIX}.spine”，原工程不变'),
    'bake': ('烘焙 + 精简', '.spine 工程（非 3.8 保存或识别不了版本）：烘焙物理骨骼并精简关键帧，输出新工程文件夹'),
    'data': ('仅精简', 'Spine 3.8 导出数据：只精简关键帧，不烘焙'),
}
# 精简工程结果的固定提醒：新工程由 Spine 导入精简后的数据生成，下面几项不会从原工程带过来。
PROJECT_REMINDERS = (
    '首次导出前请重新设置导出选项（格式、扩展名、输出位置、图集）',
    '骨架尺寸（Size）由 Spine 打开后重新计算，导出前可以确认一下',
    '只包含原工程已保存的内容，Spine 里尚未保存的修改不会带过来',
)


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
        # 剩余宽度都留给输出列；四列平分时默认窗口下摘要会被截断。方式列只有“精简工程 / 烘焙 + 精简 / 仅精简”三种文字，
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
        # 目标版本 / 帧率与高级设置里的烘焙引擎、Node.js、图片目录只影响烘焙；保留标签引用，
        # 队列里没有需要烘焙的 .spine 时一起变灰。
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
            '· 需要烘焙的 .spine：在各工程旁新建带图片的工程文件夹，同名自动编号',
            f'· skel / json：写到原文件旁的“{OUTPUT_FOLDER}”文件夹，文件名不变（再次处理会覆盖上次结果），'
            '并复制 atlas 与贴图',
            '填写后：以上两类结果都写到这个文件夹（请填写完整路径）',
            f'3.8 工程的精简结果固定写在原工程旁（原名{PROJECT_SUFFIX}.spine），不受此项影响')))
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
        # 烘焙引擎、Node.js、图片目录只影响烘焙；Spine CLI 与单工程超时在精简 3.8 工程时也会用到。
        # 两类控件分开记录（标签、输入框、选择按钮），由 _refresh 按队列内容分别变灰。
        self._bake_rows, self._cli_rows = [], []
        for row, (label, editor, directory) in enumerate((('烘焙引擎',self.engine,True),
                ('Node.js',self.node,False),('Spine CLI',self.spine,False),('图片目录',self.images,True))):
            caption = QLabel(label, self)
            advanced.addWidget(caption, row, 0)
            advanced.addWidget(editor, row, 1)
            button = RecorderVectorButton('选择', self)
            if directory:
                button.clicked.connect(lambda checked=False,e=editor,t=label: self._directory(e,'选择'+t))
            else:
                button.clicked.connect(lambda checked=False,e=editor,t=label: self._program(e,t))
            advanced.addWidget(button, row, 2)
            (self._cli_rows if editor is self.spine else self._bake_rows).extend((caption, editor, button))
        self.timeout = spin('timeout', 1800, 1, 86400)
        self.timeout.setSuffix(' 秒')
        timeout_label = QLabel('单工程超时', self)
        advanced.addWidget(timeout_label, 4, 0)
        advanced.addWidget(self.timeout, 4, 1)
        self._cli_rows.extend((timeout_label, self.timeout))
        source = ('烘焙引擎与 Node.js 已随包附带，只调用本机已安装的 Spine.com；' if bundled_node else
                  '只调用已安装的 Node.js 和 Spine.com；')
        note = QLabel(source + '使用已有的 4.3.26 及目标版本缓存；精简 3.8 工程只用本机已缓存的 3.8 版本。'
                      '默认 CPU 串行处理，不下载或更改独立工具设置。', self)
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
        for widget in self._bake_only_widgets():
            widget.setToolTip(BAKE_ONLY_TIP)
        for widget in self._cli_widgets()[:-1]:
            widget.setToolTip(CLI_TIP)
        # 四行分别说明两类 .spine、skel / json 的输出方式和通用规则；每行控制在默认窗口宽度内，不折行。
        self.hint.setText('\n'.join((
            f'.spine（3.8）：精简工程 · 在原工程旁生成“原名{PROJECT_SUFFIX}.spine”，打开微调后自行导出',
            '.spine（其他版本）：烘焙 + 精简 · 输出带图片的新工程文件夹，同名自动编号',
            f'.skel / .json：仅精简（限 Spine 3.8 导出）· 文件名不变，默认写到原文件旁“{OUTPUT_FOLDER}”'
            '并附带 atlas 与贴图',
            '原文件不改写 · 关闭窗口后继续后台处理')))
        # 多了“方式”列和四行说明：默认窗口比父类的 640×620 稍宽稍高，精简摘要能完整显示，队列也能多看到几行；
        # 打开时仍由 fit_dialog_to_screen 按屏幕可用区域收紧。
        self.resize(S(740), S(680))
        self._bake_ready = True
        self._cleanup_poll = QTimer(self)
        self._cleanup_poll.setInterval(500)
        self._cleanup_poll.timeout.connect(self._refresh)
        self._sync_queue()
        self.refresh_hud_theme()
        self._refresh()

    def _bake_only_widgets(self):
        """只影响烘焙的控件：目标版本、帧率，以及高级设置里的烘焙引擎、Node.js、图片目录三行。"""
        return (self.target_label, self.target, self.fps_label, self.fps, *self._bake_rows)

    def _cli_widgets(self):
        """烘焙与精简 3.8 工程都会用到的控件（要调用 Spine 命令行）：“高级设置”开关、Spine CLI 与单工程超时；
        高级设置容器放在最后（容器本身不设 tooltip，避免子控件都弹出同一句）。"""
        return (self.advanced_toggle, *self._cli_rows, self.advanced)

    def refresh_hud_theme(self):
        super().refresh_hud_theme()
        # 全局样式给 QLabel / QCheckBox 指定了固定文字色，禁用时不会自动变灰；在设置区补一条禁用色
        # （与矢量输入框的禁用色一致），队列里用不到烘焙或命令行时，对应的标签和“高级设置”也能看出不可用。
        settings = getattr(self, 'settings', None)
        if settings is not None:
            muted = '#636366' if is_dark_mode() else '#AEAEB2'
            settings.setStyleSheet(f'QLabel:disabled, QCheckBox:disabled {{ color: {muted}; }}')

    def _quality_tip(self):
        """质量档位说明：skel / json 与 3.8 工程精简按 QUALITY_PX 的像素偏差，未知档位按“均衡”处理。"""
        lines = ['skel / json 与 3.8 工程精简允许的最大偏差：']
        for row in range(self.quality.count()):
            pixels = QUALITY_PX.get(self.quality.itemData(row), QUALITY_PX['balanced'])
            lines.append(f'· {self.quality.itemText(row)}：{pixels:g} px')
        lines.append(f'· 颜色：统一 ≤ {COLOR_TOL*255:g}/255')
        lines.append('需要烘焙的 .spine 使用烘焙引擎的同名预设')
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
                # .spine 工程按保存版本走“精简工程”或“烘焙 + 精简”；3.8 导出的 .skel / .skel.bytes / .json
                # （嗅探确认是骨架数据）走“仅精简”。
                accepted = path.is_file() and (path.suffix.casefold() == '.spine' or is_spine_data_path(path))
                (good if accepted else skipped).append(str(path))
        return VideoSelection(tuple(good), tuple(skipped))

    def _kind(self, path):
        """队列项的处理方式（'project' / 'bake' / 'data'），规则与 run_spine_batch 相同。

        .spine 要读文件头识别保存版本，而 _refresh 在运行中和清理轮询时会频繁调用，所以按路径缓存；
        _sync_queue 会清掉已移出队列的项，开始处理前整体重新识别一次。
        """
        kinds = getattr(self, '_kinds', None)
        if kinds is None:
            kinds = self._kinds = {}
        key = str(path)
        if key not in kinds:
            kinds[key] = spine_kind(key)
        return kinds[key]

    def _has_bake(self):
        return any(self._kind(path) == 'bake' for path in self.paths)

    def _has_project(self):
        return any(self._kind(path) == 'project' for path in self.paths)

    def set_files(self, paths):
        changed = super().set_files(paths)
        if changed and getattr(self, '_bake_ready', False):
            self._sync_queue()
        return changed

    def _sync_queue(self, fresh=False):
        """填写方式列并更新选区标签；fresh=True 时重新识别全部 .spine 的保存版本（开始处理前调用）。"""
        kinds = getattr(self, '_kinds', None)
        if kinds is not None:
            if fresh:
                kinds.clear()
            else:
                queued = {str(path) for path in self.paths}
                for key in [key for key in kinds if key not in queued]:
                    del kinds[key]
        for row, source in enumerate(self.paths):
            text, detail = METHOD_LABELS[self._kind(source)]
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
        if self.job.busy:
            return
        # 开始前重新识别各 .spine 的保存版本（工程可能刚在 Spine 里另存过），方式列和清理门控都按最新结果判断。
        self._sync_queue(fresh=True)
        has_bake = self._has_bake()
        # 清理门控只针对烘焙：队列里有需要烘焙的 .spine 时，才需要等上一批烘焙进程确认停止。
        if (has_bake and has_pending_cleanup()) or not 1 <= len(self.paths) <= MAX_FILES:
            # 方式列可能刚按最新版本改过（例如工程另存成了 4.x），刷新一次，让开始按钮和清理轮询跟上新的分流结果。
            self._refresh()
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
        # 依次精简 skel / json、精简 3.8 工程，最后把其余 .spine 整组交给烘焙；bake_runner 运行时才查找
        # run_bake_batch，精简工程默认使用 spine_keyopt_project.run_project_batch，便于测试替换。
        self.job.start(lambda cancel, progress: run_spine_batch(
            paths, options, directory, cancel, progress, bake_runner=lambda *args: run_bake_batch(*args)))

    def _refresh(self):
        super()._refresh()
        if not getattr(self, '_bake_ready', False):
            return
        busy = self.job.busy
        has_bake, has_project = self._has_bake(), self._has_project()
        # 队列里只有 skel / json 时，要调用 Spine 命令行的设置（高级设置）变灰；没有需要烘焙的 .spine 时，
        # 烘焙专属设置变灰。空队列保持可用，便于先选好参数再添加文件；运行中由外层 settings 容器统一禁用，
        # 结束后按这里的状态恢复。
        for widget in self._cli_widgets():
            widget.setEnabled(has_bake or has_project or not self.paths)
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
        """精简行：状态列显示结果，输出列显示帧数、体积与最大偏差，完整信息放在 tooltip。

        3.8 工程的结果行不显示体积（新工程文件的大小和导出数据不是一回事，体积只在 tooltip 里按导出二进制给出），
        tooltip 另外列出多骨架工程的逐骨架明细和首次导出前的固定提醒。
        """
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
        if str(item.source).lower().endswith('.spine'):
            details = tuple(str(text) for text in (getattr(item, 'details', ()) or ()))
            lines = ['新工程：'+str(item.output)] if item.output else []
            lines.append(f'关键帧：{before} → {after}'+change)
            if len(details) > 1:
                lines += ['各骨架：', *('· '+text for text in details)]
            lines += [f'导出体积（二进制）：{_kb(item.size_before)} KB → {_kb(item.size_after)} KB',
                      f'最大位置偏差：{pixels:.3f} px',
                      f'最大颜色偏差：{color:.2f}/255',
                      '请注意：', *('· '+text for text in PROJECT_REMINDERS)]
            summary = f'帧 {before}→{after} · {pixels:.2f} px'
        else:
            lines = ['输出：'+str(item.output or output_dir)] if (item.output or output_dir) else []
            lines += [f'关键帧：{before} → {after}'+change,
                      f'体积：{_kb(item.size_before)} KB → {_kb(item.size_after)} KB',
                      f'最大位置偏差：{pixels:.3f} px',
                      f'最大颜色偏差：{color:.2f}/255']
            summary = f'帧 {before}→{after} · {_kb(item.size_before)}→{_kb(item.size_after)} KB · {pixels:.2f} px'
        if notes:
            lines.append(notes)
        self._cell(index, 2, summary, '\n'.join(lines))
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
