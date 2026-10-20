"""鼠标旁的轻量动作面板：固定位置、当前软件动作、搜索、收藏与拖动排序。"""
from PyQt5.QtCore import Qt, QEvent, QPoint, QRectF, QSize, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen, QCursor, QGuiApplication
from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QPlainTextEdit,
                             QListWidget, QListWidgetItem, QListView, QAbstractItemView,
                             QStyledItemDelegate, QStyle, QMenu)
from actions_bar import paint_vector_icon
from ui_theme import S, FS, make_font, is_dark_mode, paint_hud_card
from action_registry import PROFILES


class ActionDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        action = index.data(Qt.UserRole)
        if not action:
            return
        dark = is_dark_mode()
        selected = bool(option.state & QStyle.State_Selected)
        hover = bool(option.state & QStyle.State_MouseOver)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(S(3), S(3), -S(3), -S(3))
        painter.setBrush(QColor("#153b61" if dark else "#eaf3ff") if selected else
                         QColor("#333338" if dark else "#edf0f5") if hover else QColor("#29292d" if dark else "#f5f6f8"))
        painter.setPen(QPen(QColor("#0a84ff") if selected else QColor("#3b3b40" if dark else "#e4e6eb"), 1))
        painter.drawRoundedRect(rect, S(10), S(10))
        paint_vector_icon(painter, action.icon, "#5aafff" if dark else "#0071e3",
                          QRectF(rect.left()+S(12), rect.top()+S(10), S(22), S(22)))
        badge = ("★ " if index.data(Qt.UserRole + 1) else "") + {"photoshop": "PS", "unity": "Unity", "explorer": "文件"}.get(action.profile, "")
        if badge:
            painter.setFont(make_font(11))
            painter.setPen(QColor("#5aafff" if dark else "#0071e3"))
            painter.drawText(rect.adjusted(0, S(6), -S(10), 0), Qt.AlignRight | Qt.AlignTop, badge)
        painter.setFont(make_font(12, True))
        painter.setPen(QColor("#f5f5f7" if dark else "#1d1d1f"))
        title = painter.fontMetrics().elidedText(action.title, Qt.ElideRight, int(rect.width()-S(20)))
        painter.drawText(rect.adjusted(S(11), S(37), -S(8), 0), Qt.AlignLeft | Qt.AlignTop, title)
        painter.setFont(make_font(10))
        painter.setPen(QColor("#a7a7ad" if dark else "#636366"))
        hint = action.hint or PROFILES.get(action.profile, "通用")
        hint = painter.fontMetrics().elidedText(hint, Qt.ElideRight, int(rect.width()-S(20)))
        painter.drawText(rect.adjusted(S(11), S(58), -S(8), 0), Qt.AlignLeft | Qt.AlignTop, hint)
        painter.restore()


class ActionList(QListWidget):
    reordered = pyqtSignal()

    def reflow(self):
        width = max(1, (self.viewport().width()-2)//3)
        size = QSize(width, S(88))
        if size != self.gridSize():
            self.setGridSize(size)
        for i in range(self.count()):
            self.item(i).setSizeHint(QSize(max(1, width-S(2)), S(86)))
        self.doItemsLayout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def dropEvent(self, event):
        source, target = self.currentItem(), self.itemAt(event.pos())
        if event.source() is self and source and target:
            self.move_row(self.row(source), self.row(target))
            event.acceptProposedAction()
        else:
            event.ignore()

    def move_row(self, source, target):
        if 0 <= source < self.count() and 0 <= target < self.count():
            self.insertItem(target, self.takeItem(source))
            self.setCurrentRow(target)
            self.reordered.emit()


class ActionPanel(QDialog):
    requested = pyqtSignal(str)
    orderChanged = pyqtSignal(object)
    favoriteChanged = pyqtSignal(str)
    dismissed = pyqtSignal(bool)
    settingsRequested = pyqtSignal()
    cancelled = pyqtSignal()
    retryRequested = pyqtSignal()

    def __init__(self, registry, parent=None):
        super().__init__(parent)
        self.registry = registry
        self.profile, self.order, self.favorites = "general", [], []
        self.busy = False
        self._menu_open = False
        self._mouse_mode = False
        self._presenting = False
        self.setWindowTitle("LumiPin · 快捷动作")
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        root = QVBoxLayout(self)
        root.setContentsMargins(S(24), S(20), S(24), S(20))
        root.setSpacing(S(10))
        header = QHBoxLayout()
        self.title = QLabel("快捷动作", self)
        self.title.setFont(make_font(16, True))
        header.addWidget(self.title)
        header.addStretch()
        self.settings_btn = QPushButton("设置", self)
        self.settings_btn.clicked.connect(self.settingsRequested)
        header.addWidget(self.settings_btn)
        close = QPushButton("×", self)
        close.setFixedWidth(S(28))
        close.clicked.connect(lambda: self.dismiss(True))
        header.addWidget(close)
        root.addLayout(header)
        self.context_label = QLabel(self)
        self.context_label.setFont(make_font(11))
        root.addWidget(self.context_label)
        self.query = QLineEdit(self)
        self.query.setPlaceholderText("搜索动作 · 输入名称或拼音")
        self.query.setFixedHeight(S(36))
        self.query.textChanged.connect(self.refresh)
        self.query.installEventFilter(self)
        root.addWidget(self.query)
        self.list = ActionList(self)
        self.list.setViewMode(QListView.IconMode)
        self.list.setFlow(QListView.LeftToRight)
        self.list.setWrapping(True)
        self.list.setResizeMode(QListView.Adjust)
        self.list.setMovement(QListView.Snap)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.list.setMouseTracking(True)
        self.list.setItemDelegate(ActionDelegate(self.list))
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.itemClicked.connect(lambda item: self.run(item))
        self.list.itemActivated.connect(lambda item: self.run(item))
        self.list.reordered.connect(self._reordered)
        self.list.installEventFilter(self)
        self.list.viewport().installEventFilter(self)
        root.addWidget(self.list, 1)
        self.empty = QLabel("没有匹配的动作，试试“截图”或“翻译”", self)
        self.empty.setWordWrap(True)
        root.addWidget(self.empty)
        self.status = QLabel("右键收藏 / 调整位置 · Esc 收起", self)
        self.status.setWordWrap(True)
        self.status.setFont(make_font(10))
        footer = QHBoxLayout()
        footer.addWidget(self.status, 1)
        self.cancel_btn = QPushButton("取消", self)
        self.cancel_btn.clicked.connect(self.cancelled)
        footer.addWidget(self.cancel_btn)
        self.retry_btn = QPushButton("重试", self)
        self.retry_btn.clicked.connect(self.retryRequested)
        footer.addWidget(self.retry_btn)
        root.addLayout(footer)
        self.set_busy(False)
        self.retry_btn.hide()
        self.refresh_hud_theme()

    def refresh_hud_theme(self):
        dark = is_dark_mode()
        fg, muted, surface, border = ("#f5f5f7", "#a7a7ad", "#29292d", "#44444a") if dark else ("#1d1d1f", "#636366", "#ffffff", "#d8dbe2")
        self.setStyleSheet(f'''
            QLabel {{color:{fg}; background:transparent; font-family:"Microsoft YaHei UI";}}
            QLineEdit {{color:{fg}; background:{surface}; border:1px solid {border};
                border-radius:{S(8)}px; padding:0 {S(10)}px; font-size:{FS(12)}px;}}
            QLineEdit:focus {{border-color:#0071e3;}}
            QListWidget {{background:transparent; border:0; outline:0;}}
            QScrollBar:vertical {{background:transparent; width:{S(6)}px; margin:0;}}
            QScrollBar::handle:vertical {{background:{border}; border-radius:{S(3)}px; min-height:{S(24)}px;}}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{height:0;}}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{background:transparent;}}
            QPushButton {{color:{fg}; background:{surface}; border:1px solid {border};
                border-radius:{S(6)}px; padding:{S(5)}px {S(8)}px; font-size:{FS(11)}px;}}
            QPushButton:hover {{border-color:#0071e3;}}
            QMenu {{color:{fg}; background:{surface}; padding:6px;}}
            QMenu::item {{padding:7px 16px;}}
            QMenu::item:selected {{background:#0071e3; color:white;}}
        ''')
        self.context_label.setStyleSheet(f"color:{muted}")
        self.status.setStyleSheet(f"color:{muted}")
        self.list.viewport().update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        paint_hud_card(p, QRectF(S(10), S(10), self.width()-S(20), self.height()-S(20)), S(15), shadow=True)
        p.end()

    def present(self, profile, order, favorites, point=None, mouse=False):
        self.profile, self.order, self.favorites = profile, list(order), list(favorites)
        self._mouse_mode = mouse
        self.query.blockSignals(True)
        self.query.clear()
        self.query.blockSignals(False)
        self.context_label.setText("通用动作" + (f"  ＋  {PROFILES[profile]} 专属" if profile != "general" else "  ·  随手调用"))
        self.refresh_hud_theme()
        self.refresh()
        pos = point or QCursor.pos()
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        safe = screen.availableGeometry().adjusted(8, 8, -8, -8)
        width, height = min(S(522), safe.width()), min(S(550), safe.height())
        self.resize(width, height)
        self.layout().activate()
        self.list.reflow()
        self.move(max(safe.left(), min(pos.x()-S(38), safe.right()-width+1)),
                  max(safe.top(), min(pos.y()-S(26), safe.bottom()-height+1)))
        self._presenting = True
        self.show()
        self.raise_()
        self.activateWindow()
        self.query.setFocus()
        self._presenting = False

    def refresh(self):
        self.list.clear()
        query = self.query.text().strip()
        actions = self.registry.applicable(self.profile, self.order, self.favorites, query)
        for action in actions:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, action)
            item.setData(Qt.UserRole+1, action.id in self.favorites)
            item.setToolTip(action.title + "\n" + (action.hint or PROFILES[action.profile]))
            item.setSizeHint(QSize(S(150), S(86)))
            self.list.addItem(item)
        self.list.setDragDropMode(QAbstractItemView.NoDragDrop if query or self.busy else QAbstractItemView.InternalMove)
        self.empty.setVisible(not actions)
        if actions:
            self.list.setCurrentRow(0)
        self.list.reflow()

    def run(self, item):
        if item and not self.busy and self.isVisible():
            self.requested.emit(item.data(Qt.UserRole).id)

    def _reordered(self):
        if self.query.text().strip():
            return
        visible = [self.list.item(i).data(Qt.UserRole).id for i in range(self.list.count())]
        self.orderChanged.emit(visible)

    def _menu(self, pos):
        item = self.list.itemAt(pos)
        if not item or self.busy:
            return
        action = item.data(Qt.UserRole)
        menu = QMenu(self)
        favorite = menu.addAction("取消收藏" if action.id in self.favorites else "收藏到本组前面")
        previous = menu.addAction("向前移动")
        following = menu.addAction("向后移动")
        self._menu_open = True
        selected = menu.exec_(self.list.viewport().mapToGlobal(pos))
        self._menu_open = False
        if selected == favorite:
            self.favoriteChanged.emit(action.id)
        elif selected in (previous, following):
            index = self.list.row(item)
            target = index + (-1 if selected == previous else 1)
            if 0 <= target < self.list.count():
                self.list.insertItem(target, self.list.takeItem(index))
                self._reordered()

    def set_busy(self, busy, message=""):
        self.busy = busy
        self.list.setEnabled(not busy)
        self.list.setDragDropMode(QAbstractItemView.NoDragDrop if busy or self.query.text().strip() else QAbstractItemView.InternalMove)
        self.query.setEnabled(not busy)
        self.settings_btn.setEnabled(not busy)
        self.cancel_btn.setVisible(busy)
        self.retry_btn.hide()
        if message:
            self.status.setText(message)

    def error(self, message):
        self.set_busy(False, message)
        self.retry_btn.show()

    def dismiss(self, restore=False):
        self.hide()
        self.dismissed.emit(restore)

    def reject(self):
        self.dismiss(True)

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and not self.testAttribute(Qt.WA_DontShowOnScreen) and not self._presenting and self.isVisible() and not self.isActiveWindow() and not self._menu_open and not self.busy:
            self.dismiss(False)
        super().changeEvent(event)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Escape:
                self.dismiss(True)
                return True
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self.run(self.list.currentItem())
                return True
            if obj is self.query and event.key() in (Qt.Key_Down, Qt.Key_Up):
                step = 1 if event.key() == Qt.Key_Down else -1
                self.list.setCurrentRow(max(0, min(self.list.count()-1, self.list.currentRow()+step)))
                return True
            if obj is self.list and event.text().isprintable() and not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier):
                self.query.setFocus()
                self.query.insert(event.text())
                return True
        return super().eventFilter(obj, event)


class ActionTextResult(QDialog):
    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.setWindowTitle("LumiPin · 处理结果")
        self.resize(S(600), S(400))
        root = QVBoxLayout(self)
        root.addWidget(QLabel("剪贴板已有新内容，处理结果保留在这里。", self))
        editor = QPlainTextEdit(text, self)
        editor.setReadOnly(True)
        root.addWidget(editor)
        copy = QPushButton("复制处理结果", self)
        def copy_result():
            from PyQt5.QtWidgets import QApplication
            QApplication.clipboard().setText(text)
            self.accept()
        copy.clicked.connect(copy_result)
        root.addWidget(copy)
