"""鼠标中心的双圈动作轮盘，保留搜索、收藏和独立排序视图。"""
from PyQt5.QtCore import Qt, QEvent, QPoint, QPointF, QRectF, QSize, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen, QCursor, QGuiApplication
from PyQt5.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QPlainTextEdit,
                             QListWidget, QListWidgetItem, QListView, QAbstractItemView,
                             QStyledItemDelegate, QStyle, QMenu)
from actions_bar import paint_vector_icon
from ui_theme import S, FS, make_font, is_dark_mode, paint_hud_card
from action_registry import PROFILES
from action_wheel import ActionWheel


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
        self._present_generation = 0
        self._awaiting_first_paint = False
        self._radial = True
        self._feedback = False
        self._retry_available = False
        self._density = S(100) / 100
        self._theme_key = None
        self.setWindowTitle("LumiPin · 快捷动作")
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.installEventFilter(self)
        root = QVBoxLayout(self)
        root.setContentsMargins(S(24), S(20), S(24), S(20))
        root.setSpacing(S(10))
        header = QHBoxLayout()
        self.title = QLabel("快捷轮盘", self)
        self.title.setFont(make_font(16, True))
        header.addWidget(self.title)
        header.addStretch()
        self.manage_btn = QPushButton("排序", self)
        self.manage_btn.setCheckable(True)
        self.manage_btn.clicked.connect(self._toggle_manage)
        header.addWidget(self.manage_btn)
        self.settings_btn = QPushButton("设置", self)
        self.settings_btn.clicked.connect(self.settingsRequested)
        header.addWidget(self.settings_btn)
        close = QPushButton("×", self)
        self.close_btn = close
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
        self.wheel = ActionWheel(self)
        self.wheel.activated.connect(lambda index: self.run(self.list.item(index)))
        self.wheel.selected.connect(lambda index: self.list.setCurrentRow(index))
        self.wheel.cancelled.connect(lambda: self.dismiss(True))
        self.wheel.installEventFilter(self)
        self.wheel.setContextMenuPolicy(Qt.CustomContextMenu)
        self.wheel.customContextMenuRequested.connect(self._wheel_menu)
        self.wheel.setToolTip("点击扇区执行 · 点击中心取消 · 右键搜索、排序与设置")
        root.addWidget(self.wheel, 1)
        pages = QHBoxLayout()
        self.previous_btn = QPushButton("‹", self)
        self.next_btn = QPushButton("›", self)
        self.page_label = QLabel(self)
        self.page_label.setAlignment(Qt.AlignCenter)
        self.previous_btn.clicked.connect(lambda: self.wheel.turn_page(-1))
        self.next_btn.clicked.connect(lambda: self.wheel.turn_page(1))
        pages.addStretch()
        pages.addWidget(self.previous_btn)
        pages.addWidget(self.page_label)
        pages.addWidget(self.next_btn)
        pages.addStretch()
        root.addLayout(pages)
        self.wheel.pageChanged.connect(self._page_changed)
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
        self.list.hide()
        self.empty = QLabel("没有匹配的动作，试试“截图”或“翻译”", self)
        self.empty.setWordWrap(True)
        root.addWidget(self.empty)
        self.status = QLabel("移动选择 · 点击执行 · 滚轮翻页 · Esc 收起", self)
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

    def _page_changed(self, page, count):
        self.page_label.setText(f"{page+1} / {count}" if count > 1 else f"{len(self.wheel.items)} 个动作 · 双圈")
        for button in (self.previous_btn, self.next_btn):
            button.setEnabled(count > 1 and not self.busy)
            button.hide()

    def _toggle_manage(self, checked, update_status=True):
        if not checked and not self._presenting:
            self.wheel.prepare_open()
        self._radial = not checked
        self.list.setVisible(checked)
        self.wheel.setVisible(not checked)
        for widget in (self.title, self.manage_btn, self.settings_btn, self.close_btn,
                       self.context_label, self.query, self.status):
            widget.setVisible(checked)
        for widget in (self.previous_btn, self.next_btn, self.page_label):
            widget.hide()
        self.cancel_btn.setVisible(checked and self.busy)
        self.retry_btn.setVisible(checked and self._retry_available)
        self.empty.setVisible(checked and not self.list.count())
        self._page_changed(self.wheel.page, self.wheel.pages)
        self.manage_btn.setText("返回轮盘" if checked else "排序")
        if update_status:
            self.status.setText("拖动排序 · 右键收藏 / 调整位置" if checked else
                                "移动选择 · 点击执行 · 滚轮翻页 · Esc 收起")
        self.layout().activate()
        self.list.reflow()
        if self.isVisible() and not self._presenting:
            self._fit_popup(self._opening_point)
            if self._radial:
                self.wheel.start_open()
                self.setFocus()
            else:
                self.query.setFocus()

    def _wheel_menu(self, pos):
        menu = QMenu(self)
        index = self.wheel.index_at(pos)
        favorite = None
        if index >= 0:
            action = self.wheel.items[index]
            favorite = menu.addAction("取消收藏" if action.id in self.favorites else "收藏到前面")
            menu.addSeparator()
        search = menu.addAction("搜索动作…")
        arrange = menu.addAction("调整顺序与收藏…")
        settings = menu.addAction("触发方式与设置…")
        menu.addSeparator()
        close = menu.addAction("关闭轮盘")
        self._menu_open = True
        try:
            selected = menu.exec_(self.wheel.mapToGlobal(pos))
        finally:
            self._menu_open = False
        if favorite is not None and selected == favorite:
            self.favoriteChanged.emit(action.id)
        elif selected in (search, arrange):
            self.manage_btn.setChecked(True)
            self._toggle_manage(True)
            self.query.setFocus() if selected == search else self.list.setFocus()
        elif selected == settings:
            self.settingsRequested.emit()
        elif selected == close:
            self.dismiss(True)

    def contains_global(self, point):
        if self._radial:
            local = self.wheel.mapFromGlobal(point)
            center, outer, _ = self.wheel.geometry_values()
            delta = QPointF(local)-center
            return delta.x()**2+delta.y()**2 <= (outer+4)**2
        return self.geometry().contains(point)

    def _fit_popup(self, pos):
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        safe = screen.availableGeometry().adjusted(8, 8, -8, -8)
        base_width, base_height = (520, 520) if self._radial else (560, 598)
        self._density = min(S(100)/100, safe.width()/base_width, safe.height()/base_height)
        self.refresh_hud_theme()
        width, height = round(base_width*self._density), round(base_height*self._density)
        self.resize(width, height)
        self.layout().activate()
        self.list.reflow()
        center = self.wheel.mapTo(self, self.wheel.geometry_values()[0].toPoint()) if self._radial else QPoint(width//2, height//2)
        self.move(max(safe.left(), min(pos.x()-center.x(), safe.right()-width+1)),
                  max(safe.top(), min(pos.y()-center.y(), safe.bottom()-height+1)))

    def release_at(self, global_point):
        if self.busy or not self.isVisible() or self.manage_btn.isChecked() or self._menu_open:
            return
        # 窗口在屏幕边缘被移动后，首次原地松手仍然不执行扇区。
        if (global_point-self._opening_point).manhattanLength() < S(12):
            return
        point = self.wheel.mapFromGlobal(global_point)
        index = self.wheel.index_at(point)
        if index >= 0:
            self.run(self.list.item(index))
        elif self.wheel.in_center(point):
            self.dismiss(True)

    def refresh_hud_theme(self):
        dark = is_dark_mode()
        key = (self._density, self._radial, S(100), dark)
        if key == self._theme_key:
            return
        self._theme_key = key
        D = lambda value: max(1, round(value * self._density))
        ratio = self._density / (S(100) / 100)
        self.layout().setContentsMargins(*((0, 0, 0, 0) if self._radial else (D(24), D(20), D(24), D(20))))
        self.layout().setSpacing(0 if self._radial else D(10))
        self.query.setFixedHeight(D(36))
        self.close_btn.setFixedWidth(D(28))
        self.title.setFont(make_font(16*ratio, True))
        self.context_label.setFont(make_font(11*ratio))
        self.page_label.setFont(make_font(10*ratio))
        self.status.setFont(make_font(10*ratio))
        fg, muted, surface, border = ("#f5f5f7", "#a7a7ad", "#29292d", "#44444a") if dark else ("#1d1d1f", "#636366", "#ffffff", "#d8dbe2")
        self.setStyleSheet(f'''
            QLabel {{color:{fg}; background:transparent; font-family:"Microsoft YaHei UI";}}
            QLineEdit {{color:{fg}; background:{surface}; border:1px solid {border};
                border-radius:{D(8)}px; padding:0 {D(10)}px; font-size:{D(13)}px;}}
            QLineEdit:focus {{border-color:#0071e3;}}
            QListWidget {{background:transparent; border:0; outline:0;}}
            QScrollBar:vertical {{background:transparent; width:{S(6)}px; margin:0;}}
            QScrollBar::handle:vertical {{background:{border}; border-radius:{S(3)}px; min-height:{S(24)}px;}}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{height:0;}}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{background:transparent;}}
            QPushButton {{color:{fg}; background:{surface}; border:1px solid {border};
                border-radius:{D(6)}px; padding:{D(5)}px {D(8)}px; font-size:{D(12)}px;}}
            QPushButton:hover {{border-color:#0071e3;}}
            QMenu {{color:{fg}; background:{surface}; padding:6px;}}
            QMenu::item {{padding:7px 16px;}}
            QMenu::item:selected {{background:#0071e3; color:white;}}
        ''')
        self.context_label.setStyleSheet(f"color:{muted}")
        self.status.setStyleSheet(f"color:{muted}")
        self.list.viewport().update()
        self.wheel.update()

    def paintEvent(self, event):
        if self._awaiting_first_paint:
            self._awaiting_first_paint = False
            generation = self._present_generation
            # 返回事件循环后，子控件绘制及原生合成位图提交才已完成。
            QTimer.singleShot(0, lambda: self._finish_present(generation))
        if self._radial:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        margin, radius = 10*self._density, 15*self._density
        paint_hud_card(p, QRectF(margin, margin, self.width()-margin*2, self.height()-margin*2), radius, shadow=True)
        p.end()

    def present(self, profile, order, favorites, point=None, mouse=False):
        self._presenting = True
        self._present_generation += 1
        self._awaiting_first_paint = True
        # Windows 会在再次 show 时复用透明窗口的上一张合成位图。
        # 先遮住原生窗口，等当前首帧真正提交后再显示，不能只重置 Qt 动画值。
        self.setWindowOpacity(0)
        self.wheel.prepare_open()
        pos = point or QCursor.pos()
        self.profile, self.order, self.favorites = profile, list(order), list(favorites)
        self._mouse_mode = mouse
        self.manage_btn.setChecked(self._feedback)
        self._toggle_manage(self._feedback, update_status=False)
        self.wheel.page = 0
        self.query.blockSignals(True)
        self.query.clear()
        self.query.blockSignals(False)
        self.context_label.setText("通用动作" + (f"  ＋  {PROFILES[profile]} 专属" if profile != "general" else "  ·  随手调用"))
        self.refresh()
        self._opening_point = QPoint(pos)
        self._fit_popup(pos)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus() if self._radial else self.query.setFocus()
        self.update()

    def _finish_present(self, generation):
        if generation != self._present_generation or not self.isVisible():
            return
        self.setWindowOpacity(1)
        if self._radial:
            self.wheel.start_open()
        self._presenting = False

    def hideEvent(self, event):
        # 快速开合时，上一轮排队中的首帧回调不得重新显示或启动动画。
        self._present_generation += 1
        self._awaiting_first_paint = False
        self._presenting = False
        super().hideEvent(event)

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
        self.empty.setVisible(not actions and not self._radial)
        if actions:
            self.list.setCurrentRow(-1 if self._radial else 0)
        self.list.reflow()
        self.wheel.set_items(actions, self.favorites)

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
        self._feedback = busy
        self._retry_available = False
        self.list.setEnabled(not busy)
        self.wheel.setEnabled(not busy)
        self.manage_btn.setEnabled(not busy)
        self._page_changed(self.wheel.page, self.wheel.pages)
        self.list.setDragDropMode(QAbstractItemView.NoDragDrop if busy or self.query.text().strip() else QAbstractItemView.InternalMove)
        self.query.setEnabled(not busy)
        self.settings_btn.setEnabled(not busy)
        self.cancel_btn.setVisible(busy)
        self.retry_btn.hide()
        if message:
            self.status.setText(message)

    def error(self, message):
        self.set_busy(False, message)
        self._feedback = True
        self._retry_available = True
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
            if self._radial and ((event.text().isprintable() and not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier))
                                 or (event.key() == Qt.Key_F and event.modifiers() & Qt.ControlModifier)):
                self.manage_btn.setChecked(True)
                self._toggle_manage(True)
                if not event.modifiers() & Qt.ControlModifier:
                    self.query.insert(event.text())
                return True
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self.run(self.list.currentItem())
                return True
            if ((obj is self.query and event.key() in (Qt.Key_Down, Qt.Key_Up)) or
                    (self._radial and event.key() in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Left, Qt.Key_Right))):
                step = 1 if event.key() in (Qt.Key_Down, Qt.Key_Right) else -1
                self.list.setCurrentRow(max(0, min(self.list.count()-1, self.list.currentRow()+step)))
                self.wheel.select_index(self.list.currentRow())
                return True
            if event.key() in (Qt.Key_PageDown, Qt.Key_PageUp):
                self.wheel.turn_page(1 if event.key() == Qt.Key_PageDown else -1)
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
