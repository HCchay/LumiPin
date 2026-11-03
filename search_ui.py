"""Qt 搜索窗口、目录选择与统一设置页。"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer, QSize, QRectF, QEvent, QBuffer, QIODevice, pyqtSignal
from PyQt5.QtGui import QColor, QCursor, QFontMetrics, QImageReader, QPainter, QPainterPath, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QStyledItemDelegate, QVBoxLayout, QWidget, QInputDialog, QTabBar,
)
from actions_bar import MacVectorMenu, paint_vector_icon
from pro_features import ProHudDialog, RecorderVectorButton, RecorderVectorComboBox
from ui_theme import S, is_dark_mode, make_font
from search_core.interop import FileAppPluginHost, ShellInterop
from search_core.shell_extras import extract_icon_png
from search_service import validate_settings


class SearchScopeBar(QTabBar):
    """直接展示三个范围；保留原范围控件的数据接口。"""
    currentIndexChanged = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDrawBase(False)
        self.setExpanding(False)
        self.setAccessibleName("搜索范围")
        self.currentChanged.connect(self.currentIndexChanged.emit)

    def addItem(self, title, value):
        index = self.addTab(title)
        self.setTabData(index, value)

    def currentData(self):
        return self.tabData(self.currentIndex())

    def findData(self, value):
        return next((i for i in range(self.count()) if self.tabData(i) == value), -1)


class SearchResultList(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.empty_title = "开始查找"
        self.empty_detail = "输入名称，或选择截图历史与工具"

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count():
            return
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.Antialiasing)
        dark = is_dark_mode()
        center = self.viewport().rect().center()
        paint_vector_icon(painter, "magnifier", "#727985" if dark else "#929aa6",
                          QRectF(center.x() - S(14), center.y() - S(58), S(28), S(28)))
        painter.setFont(make_font(15, True))
        painter.setPen(QColor("#e8eaee" if dark else "#343a43"))
        painter.drawText(self.viewport().rect().adjusted(S(12), 0, -S(12), 0),
                         Qt.AlignCenter, self.empty_title)
        painter.setFont(make_font(12))
        painter.setPen(QColor("#a0a6af" if dark else "#6b7280"))
        detail = painter.fontMetrics().elidedText(self.empty_detail, Qt.ElideRight,
                                                 max(1, self.viewport().width() - S(30)))
        painter.drawText(self.viewport().rect().adjusted(S(12), S(55), -S(12), 0),
                         Qt.AlignCenter, detail)


class ResultDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        result = index.data(Qt.UserRole)
        if result is None:
            return
        from PyQt5.QtWidgets import QStyle
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        history = result.action_type == "history_pin"
        dark = is_dark_mode()
        painter.save()
        painter.setRenderHint(painter.Antialiasing)
        r = option.rect.adjusted(S(3), S(2), -S(3), -S(2))
        if selected or hovered:
            path = QPainterPath()
            path.addRoundedRect(QRectF(r), S(7), S(7))
            painter.fillPath(path, QColor(("#263c55" if dark else "#eaf3ff") if selected
                                         else ("#292c31" if dark else "#f0f2f5")))
        icon_size = S(42 if history else 26)
        icon_y = r.center().y() - icon_size // 2
        decoration = index.data(Qt.DecorationRole)
        if decoration and not decoration.isNull():
            decoration.paint(painter, r.x() + S(10), icon_y, icon_size, icon_size)
        else:
            paint_vector_icon(painter, "save" if result.is_dir else "rect",
                "#98989d" if dark else "#636366",
                QRectF(r.x() + S(10), r.y() + S(15), S(24), S(24)))
        x = r.x() + S(66 if history else 48)
        width = r.right() - x - S(14)
        painter.setFont(make_font(14, selected))
        title = ("★ " if result.is_pinned else "") + result.title
        painter.setPen(QColor("#f5f5f7" if dark else "#1d1d1f"))
        painter.drawText(x, r.y() + S(29 if history else 24), QFontMetrics(painter.font()).elidedText(title, Qt.ElideRight, width))
        painter.setFont(make_font(11))
        painter.setPen(QColor("#98989d" if dark else "#636366"))
        painter.drawText(x, r.y() + S(50 if history else 45), QFontMetrics(painter.font()).elidedText(
            result.subtitle or result.path, Qt.ElideMiddle, width))
        painter.restore()

    def sizeHint(self, option, index):
        result = index.data(Qt.UserRole)
        return QSize(S(600), S(72 if result and result.action_type == "history_pin" else 60))


class SearchWindow(ProHudDialog):
    folderChosen = pyqtSignal(str)
    previewReady = pyqtSignal(int, object, str)
    iconReady = pyqtSignal(str, bytes)

    def __init__(self, hub):
        super().__init__(hub.controller.dock)
        self.hub = hub
        self.service = hub.service
        self.setWindowTitle("LumiPin · 搜索")
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.resize(S(730), S(620))
        self.token = 0
        self._display_token = -1
        self._query_token = 0  # 只随查询文本、范围或模式变化递增；索引刷新不改变它
        self._display_query = -1  # 当前列表所属的查询版本
        self.folder_mode = False
        self._pending_restore = ""
        self._menu_open = False
        self._deferred_results = None
        self._preview_token = 0
        self._preview_future = None
        self._preview_pool = ThreadPoolExecutor(1, thread_name_prefix="LumiPreview")
        self._icon_pool = ThreadPoolExecutor(1, thread_name_prefix="LumiFileIcons")
        self._icons = {}
        self._icons_pending = set()
        self._closed = False
        self._context = None
        self._refresh_context = False

        layout = QVBoxLayout(self)
        pad = self._shadow_pad + S(14)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(S(12))
        self.settings_btn = RecorderVectorButton("", self, icon_name="settings")
        self.settings_btn.setFixedSize(S(30), S(30))
        self.settings_btn.setToolTip("搜索与联动设置")
        self.settings_btn.clicked.connect(self._settings)
        self.scope = SearchScopeBar(self)
        for title, value in (("文件", "files"), ("截图历史", "history"), ("工具", "tools")):
            self.scope.addItem(title, value)
        self.scope.setMinimumWidth(S(120))
        layout.addLayout(self.build_hud_header("magnifier", "#0071e3", "搜索",
            right_widgets=[self.settings_btn]))
        self.query = QLineEdit(self)
        self.query.setFont(make_font(17))
        self.query.setObjectName("searchQuery")
        self.query.setMinimumHeight(S(48))
        self.query.setPlaceholderText("搜索文件、文件夹，或输入 pic: 查看图片")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self._query_changed)
        self.query.installEventFilter(self)
        layout.addWidget(self.query)
        layout.addWidget(self.scope, 0, Qt.AlignLeft)
        self.results = SearchResultList(self)
        self.results.setMouseTracking(True)
        self.results.setItemDelegate(ResultDelegate(self.results))
        self.results.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results.installEventFilter(self)
        self.results.itemActivated.connect(lambda _: self.execute_selected())
        self.results.currentItemChanged.connect(self._selection_changed)
        self.results.setContextMenuPolicy(Qt.CustomContextMenu)
        self.results.customContextMenuRequested.connect(self.show_actions)
        layout.addWidget(self.results, 1)
        self.preview = QLabel(self)
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setFixedHeight(S(175))
        self.preview.hide()
        layout.addWidget(self.preview)
        self.status = QLabel("正在加载索引…", self)
        self.status.setObjectName("searchStatus")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        row = QHBoxLayout()
        self.help = QLabel("↑↓ 选择   Enter 打开   Tab 操作   Alt+P 预览", self)
        self.help.setObjectName("searchHelp")
        row.addWidget(self.help, 1)
        self.browse_btn = RecorderVectorButton("浏览目录", self)
        self.browse_btn.clicked.connect(self._browse)
        self.browse_btn.hide()
        row.addWidget(self.browse_btn)
        self.pin_btn = RecorderVectorButton("贴到屏幕", self, icon_name="pin")
        self.pin_btn.clicked.connect(self.pin_selected)
        self.pin_btn.hide()
        row.addWidget(self.pin_btn)
        self.open_btn = RecorderVectorButton("打开", self, primary=True)
        self.open_btn.clicked.connect(self.execute_selected)
        row.addWidget(self.open_btn)
        layout.addLayout(row)
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(75)
        self.debounce.timeout.connect(self._request)
        self.scope.currentIndexChanged.connect(self._scope_changed)
        self.service.resultsReady.connect(self._received)
        self.service.statusChanged.connect(self.status.setText)
        self.service.indexChanged.connect(self.refresh)
        self.service.historyChanged.connect(self.refresh)
        self.service.ocrFinished.connect(self.status.setText)
        self.previewReady.connect(self._show_preview)
        self.iconReady.connect(self._show_icon)
        self.refresh_hud_theme()

    def refresh_hud_theme(self):
        super().refresh_hud_theme()
        dark = is_dark_mode()
        fg, bg = ("#f5f5f7", "#2c2c2e") if dark else ("#1d1d1f", "#f5f5f7")
        muted = "#a0a6af" if dark else "#66707d"
        accent = "#78b7ff" if dark else "#0064c8"
        selected = "#263c55" if dark else "#eaf3ff"
        border = "#42464e" if dark else "#dce1e8"
        self.setStyleSheet(self.styleSheet() + f"""
            QListWidget {{background: transparent; border: none; color: {fg}; outline: none;}}
            QLineEdit#searchQuery {{background: {bg}; color: {fg}; border: 1px solid {border};
                border-radius: {S(10)}px; padding: {S(9)}px {S(12)}px; font-size: {S(18)}px;}}
            QLineEdit#searchQuery:focus {{border: 1px solid {accent};}}
            QLabel#searchStatus, QLabel#searchHelp {{color: {muted}; font-size: {S(12)}px;}}
            QTabBar::tab {{color: {muted}; background: transparent; border: none;
                border-radius: {S(7)}px; padding: {S(7)}px {S(18)}px; margin-right: {S(4)}px;
                font-family: 'Microsoft YaHei UI'; font-size: {S(13)}px;}}
            QTabBar::tab:selected {{color: {accent}; background: {selected}; font-weight: 600;}}
            QTabBar::tab:hover {{background: {selected};}}
            QTabBar::tab:focus {{border: 1px solid {accent};}}
        """)

    def present(self, folders_only=False, initial="", scope="files", saving=False):
        self.folder_mode = folders_only
        self.saving = bool(folders_only and saving)
        self.scope.blockSignals(True)
        self.scope.setCurrentIndex(max(0, self.scope.findData(scope)))
        self.scope.blockSignals(False)
        self.scope.setVisible(not folders_only)
        self._context = FileAppPluginHost.capture_foreground_context(
            {int(w.winId()) for w in QApplication.topLevelWidgets()})
        self._refresh_context = True
        self.hud_title_lbl.setText("选择保存目录" if self.saving else ("打开文件夹" if folders_only else "搜索"))
        self.query.setPlaceholderText("搜索文件夹或粘贴完整目录路径" if folders_only else "搜索文件、图片、应用 · 支持拼音与 ext: / pic:")
        self.browse_btn.setVisible(folders_only)
        self.open_btn.setText("选择此目录" if self.saving else "打开")
        self.help.setText("Enter 选择目录   Esc 取消" if self.saving else "↑↓ 选择   Enter 打开   Tab 操作   Alt+P 预览")
        self.query.setText(initial)
        if not folders_only:
            self._scope_changed()
        self.preview.hide()
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        self.resize(min(S(730), area.width() - S(30)), min(S(550), area.height() - S(30)))
        self.move(area.center() - self.rect().center())
        self.refresh_hud_theme()
        self.show()
        self.raise_()
        self.activateWindow()
        self.query.setFocus()
        self._query_changed()

    def _scope_changed(self, *_):
        if self.folder_mode:
            return
        scope = self.scope.currentData()
        self.query.setPlaceholderText({
            "files": "搜索文件、图片、应用 · 输入 > 查找工具动作",
            "history": "搜索截图名称、日期或已识别文字",
            "tools": "搜索截图、贴图、识字、恢复、设置",
        }[scope])
        self._query_changed()

    def _settings(self):
        self.hide()
        self.hub.controller.open_settings(search_page=True)

    def _query_changed(self):
        self.token += 1  # 立即失效旧结果，不能等防抖结束后才失效。
        self._query_token += 1
        self._pending_restore = ""
        self.open_btn.setEnabled(False)
        self.pin_btn.setEnabled(False)
        self.debounce.start()

    def _request(self):
        self.service.search(self.token, self.query.text(), self.folder_mode, self._refresh_context,
                            self.scope.currentData())
        self._refresh_context = False

    def refresh(self):
        # 索引变化只更换请求序号丢弃过期回包；查询文本未变时，当前列表仍可回车、贴图和打开菜单。
        if self.isVisible():
            current = self.current()
            self._pending_restore = current.path if current else ""
            self.token += 1
            self.debounce.start()

    def _received(self, token, items):
        if token != self.token or self._closed:
            return
        if self._menu_open:
            self._deferred_results = (token, items)
            return
        self._display_token = token
        # 同一查询的刷新回包以此刻的选中项为准（等待期间用户可能又移动了选择）；新查询沿用之前记下的项。
        current = self.current()
        same_query = self._display_query == self._query_token
        restore = (current.path if current else "") if same_query else self._pending_restore
        self._display_query = self._query_token
        scope = self.scope.currentData()
        self.results.empty_title = "没有找到匹配项" if self.query.text().strip() else (
            "还没有截图记录" if scope == "history" else "开始查找")
        self.results.empty_detail = (
            "试试其他名称、日期或已识别的文字" if scope == "history" else
            "全盘索引仍在建立，结果会自动补充" if self.service.global_index and self.service.global_index.indexing else
            "换个关键词，或到设置中检查搜索范围")
        from PyQt5.QtGui import QIcon
        self.results.blockSignals(True)
        self.results.clear()
        selected = 0
        for index, item in enumerate(items):
            row = QListWidgetItem()
            row.setData(Qt.UserRole, item)
            row.setToolTip(item.path)
            if item.path in self._icons:
                row.setIcon(self._icons[item.path])
            self.results.addItem(row)
            if item.path == restore:
                selected = index
            if index < 30 and item.action_type in ("open_path", "switch_folder", "history_pin"):
                self._request_icon(item.path)
        self.results.setCurrentRow(selected if items else -1)
        self.results.blockSignals(False)
        self.results.scrollToItem(self.results.currentItem()) if items else None
        self._selection_changed()
        self.status.setText(f"{len(items)} 项结果" + (" · 继续输入可缩小范围" if len(items) >= 100 else "")
                            if items else ("暂无匹配截图；可通过操作菜单命名或识字后搜索内容。"
                            if self.scope.currentData() == "history" else "未找到匹配项；请检查关键词或搜索范围。"))
        if scope == "files" and self.service.global_index:
            self.status.setText(self.status.text() + " · " + self.service.global_index.status_text)

    def current(self):
        item = self.results.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _actionable(self):
        """当前列表是否属于输入框里的查询；后台刷新期间仍返回 True。"""
        return self._display_query == self._query_token

    @staticmethod
    def is_image(item):
        return bool(item and not item.is_dir and Path(item.path).suffix.lower() in
                    {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff"})

    def _selection_changed(self, *_):
        item = self.current()
        self.open_btn.setEnabled(item is not None and self._actionable())
        self.pin_btn.setEnabled(self._actionable())
        self.pin_btn.setVisible(not self.folder_mode and self.is_image(item))
        if not self.folder_mode:
            action = item.action_type if item else ""
            self.open_btn.setText("贴到屏幕" if action == "history_pin" else
                                 "执行" if action == "lumipin_command" else "打开")
            enter = "贴图" if action == "history_pin" else "执行" if action == "lumipin_command" else "打开"
            self.help.setText(f"↑↓ 选择   Enter {enter}   Tab 操作   Alt+P 预览")
            self.pin_btn.setVisible(self.is_image(item) and action != "history_pin")
        if self.preview.isVisible():
            self._request_preview()

    def execute_selected(self):
        if not self._actionable():
            return
        item = self.current()
        if not item:
            return
        if self.folder_mode:
            if not os.path.isdir(item.path):
                self.status.setText("目录已不可用，请重新选择。")
                return
            self.hide()
            self.folderChosen.emit(item.path)
            return
        if item.action_type == "history_pin":
            self.pin_selected()
            return
        if item.action_type == "lumipin_command":
            self.hide()
            self.hub.run_tool(item.extra_data)
            return
        if item.action_type == "fill_query":
            self.query.setText(item.extra_data or item.path)
            return
        if item.action_type == "copy_text":
            QApplication.clipboard().setText(item.extra_data or item.path)
            self.status.setText("已复制")
            return
        if self._context and self._context.is_file_dialog and os.path.exists(item.path):
            ok = FileAppPluginHost.jump_file_dialog_to_path(self._context.hwnd, item.path)
        else:
            ok = ShellInterop.execute_item(item.path, item.action_type)
        if ok:
            self.service.engine.record_usage(item.path)
            self.hide()
        else:
            self.status.setText("打开失败，文件可能已移动或暂不可访问。")

    def pin_selected(self):
        if not self._actionable():
            return
        item = self.current()
        if self.is_image(item):
            if self.hub.controller.pin_from_file(item.path):
                self.service.engine.record_usage(item.path)
                self.hide()
            else:
                self.status.setText("无法读取这张图片。")

    def show_actions(self, point=None):
        if self.folder_mode or not self._actionable():
            return
        if point is not None:
            row = self.results.itemAt(point)
            if row:
                self.results.setCurrentItem(row)
        item = self.current()
        if not item:
            return
        menu = MacVectorMenu(self)
        menu.addAction("贴到屏幕" if item.action_type == "history_pin" else
                       "执行" if item.action_type == "lumipin_command" else "打开", self.execute_selected)
        if self.is_image(item) and item.action_type != "history_pin":
            menu.addAction("贴到屏幕", self.pin_selected)
        if os.path.exists(item.path):
            history = item.action_type == "history_pin"
            menu.addAction(("取消长期保留" if item.is_pinned else "长期保留") if history else
                           ("取消收藏" if item.is_pinned else "收藏"), lambda: self._toggle_pin(item.path))
            if history:
                menu.addAction("命名截图…", lambda: self._rename_history(item))
                menu.addAction("重新识字并加入搜索" if item.extra_data else "识字并加入搜索",
                               lambda: self.service.recognize_history(item.path))
                if item.extra_data:
                    menu.addAction("复制识别文字", lambda: QApplication.clipboard().setText(item.extra_data))
            menu.addAction("在资源管理器中定位", lambda: ShellInterop.open_folder_and_select_item(item.path))
            menu.addAction("在此打开终端", lambda: ShellInterop.open_terminal_at(item.path))
            menu.addAction("复制路径", lambda: QApplication.clipboard().setText(item.path))
            menu.addAction("复制名称", lambda: QApplication.clipboard().setText(Path(item.path).name))
            if not history:
                menu.addSeparator()
                menu.addAction("从搜索中排除", lambda: self._exclude(item.path))
        if self.scope.currentData() == "files" and self.service.engine.excluded_count:
            menu.addAction("恢复所有排除项", self._restore)
        self._menu_open = True
        try:
            menu.exec_(self.results.mapToGlobal(point) if point is not None else QCursor.pos())
        finally:
            self._menu_open = False
            if self._deferred_results:
                result, self._deferred_results = self._deferred_results, None
                self._received(*result)

    def _toggle_pin(self, path):
        item = self.current()
        if item and item.action_type == "history_pin":
            if not self._update_history(path, keep=not item.is_pinned):
                return
        elif item and item.action_type in ("open_path", "switch_folder"):
            self.service.engine.toggle_pin(path)
        self.refresh()

    def _rename_history(self, item):
        title, ok = QInputDialog.getText(self, "命名截图", "名称（留空恢复日期名称）：", text=item.title)
        if ok:
            if self._update_history(item.path, title=title.strip()[:160]):
                self.refresh()

    def _update_history(self, path, **changes):
        try:
            if self.service.history.update(path, **changes):
                return True
            self.status.setText("历史记录已清理，请重新搜索。")
        except OSError:
            self.status.setText("未能保存修改，请检查历史目录的可写权限与可用空间。")
        return False

    def _exclude(self, path):
        self.service.engine.exclude_path(path)
        self.refresh()

    def _restore(self):
        self.service.engine.clear_exclusions()
        self.refresh()

    def _browse(self):
        folder = QFileDialog.getExistingDirectory(self, "选择保存目录" if self.saving else "选择文件夹")
        if folder:
            self.hide()
            self.folderChosen.emit(folder)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress:
            key = event.key()
            if key in (Qt.Key_Down, Qt.Key_Up):
                count = self.results.count()
                if count:
                    self.results.setCurrentRow((self.results.currentRow() + (1 if key == Qt.Key_Down else -1)) % count)
                    self.results.scrollToItem(self.results.currentItem())
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self.pin_selected() if event.modifiers() & Qt.ControlModifier else self.execute_selected()
                return True
            if key == Qt.Key_Tab:
                self.show_actions()
                return True
            if key == Qt.Key_Space and obj is self.results:
                self.toggle_preview()
                return True
            if key == Qt.Key_P and event.modifiers() & Qt.ControlModifier:
                if self.current() and not self.folder_mode:
                    self._toggle_pin(self.current().path)
                return True
            if key == Qt.Key_P and event.modifiers() & Qt.AltModifier:
                self.toggle_preview()
                return True
        return super().eventFilter(obj, event)

    def toggle_preview(self):
        self.preview.setVisible(not self.preview.isVisible())
        if self.preview.isVisible():
            self._request_preview()

    def _request_preview(self):
        item = self.current()
        self._preview_token += 1
        token = self._preview_token
        if self._preview_future:
            self._preview_future.cancel()
        if not item:
            self.preview.clear()
            return
        self.preview.setText("正在读取预览…")
        self._preview_future = self._preview_pool.submit(self._load_preview, token, item)

    def _load_preview(self, token, item):
        image, text = None, ""
        try:
            if self.is_image(item):
                reader = QImageReader(item.path)
                reader.setAutoTransform(True)
                reader.setScaledSize(reader.size().scaled(S(620), S(165), Qt.KeepAspectRatio))
                image = reader.read()
                if image.isNull():
                    text = "图片无法预览"
            elif item.is_dir:
                names = []
                with os.scandir(item.path) as entries:
                    for entry in entries:
                        names.append(entry.name)
                        if len(names) >= 12:
                            break
                text = "   ·   ".join(names) or "空文件夹"
            elif Path(item.path).suffix.lower() in {".txt", ".md", ".py", ".json", ".cs", ".log", ".yaml"}:
                with open(item.path, encoding="utf-8", errors="replace") as file:
                    text = "\n".join(file.read(2048).splitlines()[:7])
            else:
                text = item.path
        except OSError as exc:
            text = f"暂时无法预览：{exc}"
        if not self._closed:
            self.previewReady.emit(token, image, text)

    def _show_preview(self, token, image, text):
        if token != self._preview_token:
            return
        if image is not None and not image.isNull():
            self.preview.setPixmap(QPixmap.fromImage(image))
        else:
            self.preview.setText(text)

    def _request_icon(self, path):
        if path in self._icons or path in self._icons_pending or self._closed:
            return
        self._icons_pending.add(path)
        def read():
            try:
                if Path(path).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                    reader = QImageReader(path)
                    reader.setAutoTransform(True)
                    reader.setScaledSize(reader.size().scaled(S(48), S(48), Qt.KeepAspectRatio))
                    image = reader.read()
                    buffer = QBuffer()
                    buffer.open(QIODevice.WriteOnly)
                    image.save(buffer, "PNG")
                    data = bytes(buffer.data())
                else:
                    data = extract_icon_png(path, S(24)) or b""
            except Exception:
                data = b""
            if not self._closed:
                self.iconReady.emit(path, data)
        self._icon_pool.submit(read)

    def _show_icon(self, path, data):
        from PyQt5.QtGui import QIcon
        pixmap = QPixmap()
        pixmap.loadFromData(data)
        icon = QIcon(pixmap)
        if len(self._icons) > 512:
            self._icons.clear()
        self._icons[path] = icon
        self._icons_pending.discard(path)
        for i in range(self.results.count()):
            row = self.results.item(i)
            if row.data(Qt.UserRole).path == path:
                row.setIcon(icon)

    def close_workers(self):
        self._closed = True
        self.debounce.stop()
        self._preview_pool.shutdown(wait=False, cancel_futures=True)
        self._icon_pool.shutdown(wait=False, cancel_futures=True)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and not self.isActiveWindow():
            if not self.folder_mode and not self._menu_open and not QApplication.activeModalWidget():
                self.hide()


class SearchSettingsPage(QWidget):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setObjectName("searchSettingsPage")
        settings = validate_settings(config.get("Search", {}))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(S(9))
        title = QLabel("搜索与联动", self)
        title.setObjectName("searchPageTitle")
        title.setFont(make_font(20, True))
        layout.addWidget(title)
        from pro_features import VectorCardFrame

        def section(caption):
            card = VectorCardFrame(self, radius=10)
            inner = QVBoxLayout(card)
            inner.setContentsMargins(S(14), S(14), S(14), S(14))
            inner.setSpacing(S(10))
            label = QLabel(caption, card)
            label.setObjectName("searchSectionTitle")
            inner.addWidget(label)
            layout.addWidget(card)
            return inner

        launch = section("唤出与联动")
        self.hotkey = RecorderVectorComboBox(self)
        self.hotkey.addItems(["Ctrl+Alt+Space", "Alt+Space", "Ctrl+Shift+Space"])
        self.hotkey.setCurrentText(settings["hotkey"])
        hotkey_row = QHBoxLayout()
        hotkey_row.addWidget(QLabel("搜索快捷键", self), 1)
        hotkey_row.addWidget(self.hotkey)
        launch.addLayout(hotkey_row)
        self.double_ctrl = QCheckBox("双击 Ctrl 呼出搜索", self)
        self.double_ctrl.setChecked(settings["double_ctrl"])
        launch.addWidget(self.double_ctrl)
        self.explorer = QCheckBox("资源管理器空白处中键呼出搜索", self)
        self.explorer.setChecked(settings["explorer_menu"])
        launch.addWidget(self.explorer)
        self.follow = QCheckBox("打开 / 保存对话框跟随资源管理器目录", self)
        self.follow.setChecked(settings["dialog_follow"])
        launch.addWidget(self.follow)

        folders = section("文件索引")
        folders.addWidget(QLabel("搜索范围（留空为全盘）", self))
        self.roots = QPlainTextEdit("\n".join(settings["roots"] or []), self)
        self.roots.setPlaceholderText("默认搜索全部本机固定磁盘；填写目录可缩小范围，每行一个")
        self.roots.setFixedHeight(S(86))
        folders.addWidget(self.roots)
        add = RecorderVectorButton("添加目录", self, icon_name="save")
        add.clicked.connect(self._add)
        folders.addWidget(add, 0, Qt.AlignLeft)
        folders.addWidget(QLabel("排除规则", self))
        self.rules = QPlainTextEdit("\n".join(settings["exclude_rules"]), self)
        self.rules.setPlaceholderText("每行一项，例如 *.tmp 或 node_modules")
        self.rules.setFixedHeight(S(62))
        folders.addWidget(self.rules)
        tip = QLabel("首次全盘索引在后台建立，随后保存并跟随文件变更更新。按文件名与目录搜索，不读取文件正文。"
                     "系统目录、回收站、版本库元数据及临时缓存不索引；网络盘与移动盘请手动添加目录。", self)
        tip.setObjectName("searchSettingsHint")
        folders.addWidget(tip)

        web = section("网页搜索")
        self.web = QPlainTextEdit("\n".join(f"{k} | {v[0]} | {v[1]}" for k, v in settings["web_search"].items()), self)
        self.web.setPlaceholderText("关键字 | 名称 | https://网址?q={q}")
        self.web.setFixedHeight(S(70))
        web.addWidget(self.web)
        layout.addStretch()
        self.refresh_theme()

    def refresh_theme(self):
        dark = is_dark_mode()
        fg, muted, bg, border = ("#f5f5f7", "#98989d", "#2c2c2e", "#48484a") if dark else (
            "#1d1d1f", "#636366", "#f5f5f7", "#d1d1d6")
        for label in self.findChildren(QLabel):
            label.setWordWrap(True)
        self.setStyleSheet(f"""
            QWidget#searchSettingsPage {{background: transparent;}}
            QLabel {{color: {fg}; background: transparent; font-family: 'Microsoft YaHei UI'; font-size: {S(13)}px;}}
            QLabel#searchPageTitle {{font-size: {S(20)}px; font-weight: 600;}}
            QLabel#searchSectionTitle {{font-size: {S(14)}px; font-weight: 600;}}
            QLabel#searchSettingsHint {{color: {muted}; font-size: {S(12)}px;}}
            QPlainTextEdit {{background: {bg}; color: {fg}; border: 1px solid {border};
                border-radius: {S(7)}px; padding: {S(8)}px; font-family: 'Microsoft YaHei UI'; font-size: {S(13)}px;}}
            QCheckBox {{color: {fg}; background: transparent; font-family: 'Microsoft YaHei UI';
                font-size: {S(13)}px; spacing: {S(7)}px;}}
            QCheckBox::indicator {{width: {S(16)}px; height: {S(16)}px;}}
        """)

    def _add(self):
        folder = QFileDialog.getExistingDirectory(self, "添加索引目录")
        if folder:
            self.roots.appendPlainText(folder)

    def value(self):
        web = {}
        for line in self.web.toPlainText().splitlines():
            if line.strip():
                parts = [part.strip() for part in line.split("|", 2)]
                if len(parts) != 3:
                    raise ValueError("网页搜索格式：关键字 | 名称 | https://网址?q={q}")
                web[parts[0]] = parts[1:]
        return validate_settings({
            "roots": [p.strip() for p in self.roots.toPlainText().splitlines() if p.strip()] or None,
            "exclude_rules": [p.strip() for p in self.rules.toPlainText().splitlines() if p.strip()],
            "web_search": web, "hotkey": self.hotkey.currentText(),
            "double_ctrl": self.double_ctrl.isChecked(), "explorer_menu": self.explorer.isChecked(),
            "dialog_follow": self.follow.isChecked(),
        })
