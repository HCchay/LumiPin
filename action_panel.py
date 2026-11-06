"""快捷动作只使用透明轮盘；收藏、顺序和重试通过轮盘操作。"""
from PyQt5.QtCore import Qt, QEvent, QPoint, QPointF, QTimer, pyqtSignal
from PyQt5.QtGui import QCursor, QGuiApplication
from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLabel, QPushButton, QPlainTextEdit, QMenu
from ui_theme import S, is_dark_mode
from action_wheel import ActionWheel
from action_registry import selection_allows, order_group


class ActionPanel(QDialog):
    stateChanged = pyqtSignal()
    requested = pyqtSignal(str)
    orderChanged = pyqtSignal(object)
    favoriteChanged = pyqtSignal(str)
    dismissed = pyqtSignal(bool)
    settingsRequested = pyqtSignal()
    cancelled = pyqtSignal()
    retryRequested = pyqtSignal()

    def __init__(self, registry, parent=None, background_path=None):
        super().__init__(parent)
        self.registry = registry
        self.profile, self.order, self.favorites = "general", [], []
        # 资源管理器选区的类型摘要（action_registry.SelectionTraits）；None 表示未知，入口全部显示。
        self.selection = None
        self.busy = False
        self._menu_open = False
        self._presenting = False
        self._present_generation = 0
        self._awaiting_first_paint = False
        self._retry_available = False
        self._theme_key = None
        self.setWindowTitle("LumiPin · 快捷轮盘")
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.installEventFilter(self)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.wheel = ActionWheel(self)
        if background_path:
            self.wheel.set_background(background_path)
        self.wheel.activated.connect(self.run)
        self.wheel.cancelled.connect(self._center_clicked)
        self.wheel.installEventFilter(self)
        self.wheel.setContextMenuPolicy(Qt.CustomContextMenu)
        self.wheel.customContextMenuRequested.connect(self._wheel_menu)
        root.addWidget(self.wheel)
        self.set_busy(False)
        self.refresh_hud_theme()

    def _center_clicked(self):
        if self.busy:
            self.cancelled.emit()
        elif self._retry_available:
            self.retryRequested.emit()
        else:
            self.dismiss(True)

    def move_action(self, source, target):
        items = self.wheel.items
        if self.busy or not (0 <= source < len(items) and 0 <= target < len(items)):
            return
        # 收藏优先、通用动作在前；资源管理器的类型入口单独成组。只调整同一分组内的顺序。
        a, b = items[source], items[target]
        if order_group(a, self.favorites) != order_group(b, self.favorites):
            return
        ids = [a.id for a in items]
        ids.insert(target, ids.pop(source))
        self.orderChanged.emit(ids)

    def _wheel_menu(self, pos):
        menu = QMenu(self)
        handlers = {}
        def add(label, callback, enabled=True):
            entry = menu.addAction(label)
            entry.setEnabled(enabled)
            handlers[entry] = callback
        index = self.wheel.index_at(pos)
        if index >= 0:
            action = self.wheel.items[index]
            add("取消收藏" if action.id in self.favorites else "收藏到前面",
                lambda: self.favoriteChanged.emit(action.id))
            for step, label in ((-1, "向前移动"), (1, "向后移动")):
                target = index + step
                neighbor = self.wheel.items[target] if 0 <= target < len(self.wheel.items) else None
                enabled = (neighbor is not None
                           and order_group(neighbor, self.favorites) == order_group(action, self.favorites))
                add(label, lambda target=target: self.move_action(index, target), enabled)
            menu.addSeparator()
        if self.busy:
            add("取消处理", self.cancelled.emit)
        elif self._retry_available:
            add("重试上次动作", self.retryRequested.emit)
        add("触发方式与设置…", self.settingsRequested.emit, not self.busy)
        menu.addSeparator()
        add("关闭轮盘", lambda: self.dismiss(True))
        self._menu_open = True
        try:
            selected = menu.exec_(self.wheel.mapToGlobal(pos))
        finally:
            self._menu_open = False
            menu.deleteLater()
        if selected in handlers:
            handlers[selected]()

    def contains_global(self, point):
        local = self.wheel.mapFromGlobal(point)
        center, outer, _ = self.wheel.geometry_values()
        delta = QPointF(local)-center
        return delta.x()**2+delta.y()**2 <= (outer+4)**2

    def _fit_popup(self, pos):
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        safe = screen.availableGeometry().adjusted(8, 8, -8, -8)
        side = round(520 * min(S(100)/100, safe.width()/520, safe.height()/520))
        self.refresh_hud_theme()
        self.resize(side, side)
        self.layout().activate()
        center = self.wheel.mapTo(self, self.wheel.geometry_values()[0].toPoint())
        self.move(max(safe.left(), min(pos.x()-center.x(), safe.right()-side+1)),
                  max(safe.top(), min(pos.y()-center.y(), safe.bottom()-side+1)))

    def release_at(self, global_point):
        if self.busy or not self.isVisible() or self._menu_open:
            return
        # 屏幕边缘避让后，首次原地松手仍然不执行动作。
        if (global_point-self._opening_point).manhattanLength() < S(12):
            return
        point = self.wheel.mapFromGlobal(global_point)
        index = self.wheel.index_at(point)
        if index >= 0:
            self.run(index)
        elif self.wheel.in_center(point):
            self.dismiss(True)

    def refresh_hud_theme(self):
        dark = is_dark_mode()
        key = (S(100), dark)
        if key == self._theme_key:
            return
        self._theme_key = key
        fg, surface = ("#f5f5f7", "#29292d") if dark else ("#1d1d1f", "#ffffff")
        self.setStyleSheet(f'''
            QMenu {{color:{fg}; background:{surface}; padding:6px;}}
            QMenu::item {{padding:7px 16px;}}
            QMenu::item:selected {{background:#0071e3; color:white;}}
            QMenu::item:disabled {{color:#888888;}}
        ''')
        self.wheel.update()

    def paintEvent(self, event):
        if self._awaiting_first_paint:
            self._awaiting_first_paint = False
            generation = self._present_generation
            # 返回事件循环后，子控件绘制及原生合成位图提交才已完成。
            QTimer.singleShot(0, lambda: self._finish_present(generation))

    def present(self, profile, order, favorites, point=None, mouse=False):
        self._presenting = True
        self._present_generation += 1
        self._awaiting_first_paint = True
        # Windows 会复用上次合成位图；等首帧提交后再显现，防止反复唤出闪烁。
        self.setWindowOpacity(0)
        self.wheel.prepare_open()
        pos = point or QCursor.pos()
        self.profile, self.order, self.favorites = profile, list(order), list(favorites)
        self.wheel.page = 0
        self.refresh()
        self._opening_point = QPoint(pos)
        self._fit_popup(pos)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        self.update()

    def _finish_present(self, generation):
        if generation != self._present_generation or not self.isVisible():
            return
        self.setWindowOpacity(1)
        self.wheel.start_open()
        self._presenting = False

    def hideEvent(self, event):
        # 快速开合时，上一轮排队中的首帧回调不得重新显示或启动动画。
        self._present_generation += 1
        self._awaiting_first_paint = False
        self._presenting = False
        super().hideEvent(event)

    def refresh(self):
        # 资源管理器入口按选区类型显示，规则集中在 action_registry.SELECTION_RULES；收藏或排序刷新同样经过筛选。
        actions = [a for a in self.registry.applicable(self.profile, self.order, self.favorites)
                   if selection_allows(a, self.selection)]
        self.wheel.set_items(actions, self.favorites)

    def update_selection(self, selection):
        """后台读到选区类型后更新入口：已显示的入口和悬停项保持原位，新入口只追加在末尾，防止换位误触。"""
        if selection == self.selection:
            return
        self.selection = selection
        if not self.isVisible():
            return  # 下次显示时 refresh 会按同样的顺序重新排列。
        wheel = self.wheel
        index = wheel.hovered
        hovered = wheel.items[index].id if 0 <= index < len(wheel.items) else None
        kept = [a for a in wheel.items if selection_allows(a, selection)]
        shown = {a.id for a in kept}
        added = [a for a in self.registry.applicable(self.profile, self.order, self.favorites)
                 if a.id not in shown and selection_allows(a, selection)]
        wheel.set_items(kept + added, self.favorites)
        if hovered is not None and index < len(wheel.items) and wheel.items[index].id == hovered:
            wheel.hovered = index
            wheel.update()

    def run(self, index):
        if not self.busy and self.isVisible() and 0 <= index < len(self.wheel.items):
            self.requested.emit(self.wheel.items[index].id)

    def set_busy(self, busy, message=""):
        changed = self.busy != busy
        self.busy = self.wheel.busy = busy
        self._retry_available = False
        self.wheel.feedback_title = "正在处理" if busy else ""
        self.wheel.feedback_hint = "点击取消" if busy else ""
        if changed:
            self.stateChanged.emit()
        self.wheel.setToolTip(message if busy else "点击扇区执行 · 点击中心收起 · 右键收藏、调整顺序与设置")
        self.wheel.update()

    def offer_retry(self, message, title="动作未完成"):
        self.set_busy(False)
        self._retry_available = True
        self.wheel.feedback_title = title
        self.wheel.feedback_hint = "点击重试"
        self.wheel.setToolTip(message)
        self.wheel.update()

    def error(self, message):
        self.offer_retry(message)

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
            key = event.key()
            if key == Qt.Key_Escape:
                self.dismiss(True)
                return True
            if self.busy:
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                if self._retry_available and self.wheel.hovered < 0:
                    self.retryRequested.emit()
                else:
                    self.run(self.wheel.hovered)
                return True
            if key in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Left, Qt.Key_Right):
                step = 1 if key in (Qt.Key_Down, Qt.Key_Right) else -1
                self.wheel.select_index(max(0, min(len(self.wheel.items)-1, self.wheel.hovered+step)))
                return True
            if key in (Qt.Key_PageDown, Qt.Key_PageUp):
                self.wheel.turn_page(1 if key == Qt.Key_PageDown else -1)
                return True
            # 字母、空格及 Ctrl+F 不再隐式打开另一种动作界面。
            if event.text().isprintable() or key == Qt.Key_F and event.modifiers() & Qt.ControlModifier:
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
