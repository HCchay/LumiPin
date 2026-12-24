"""快捷动作只使用透明轮盘；收藏、顺序和重试通过轮盘操作。"""
import logging
import time
from ctypes import wintypes
from PyQt5.QtCore import Qt, QEvent, QPoint, QPointF, QTimer, pyqtSignal
from PyQt5.QtGui import QCursor, QGuiApplication, QKeyEvent
from PyQt5.QtWidgets import QApplication, QDialog, QVBoxLayout, QLabel, QPushButton, QPlainTextEdit, QMenu
from ui_theme import S, is_dark_mode
from action_wheel import ActionWheel
from action_registry import selection_allows, order_group
import wheel_glass
from panel_focus import (WM_HOTKEY, NavigationHotkeys, activate_over_graphics_window,
                         ensure_no_activate, native_windows_available, raise_without_activation)

log = logging.getLogger(__name__)


class ActionPanel(QDialog):
    stateChanged = pyqtSignal()
    requested = pyqtSignal(str)
    orderChanged = pyqtSignal(object)
    favoriteChanged = pyqtSignal(str)
    dismissed = pyqtSignal(bool)
    settingsRequested = pyqtSignal()
    cancelled = pyqtSignal()
    retryRequested = pyqtSignal()
    # 轮盘刚隐藏（换位置重定位）后的这段时间内，玻璃截图前先等合成器把旧轮盘从屏幕上撤下。
    GLASS_SETTLE_S = .15
    # 前几次弹出把玻璃材质的耗时写进日志（info），之后降为 debug，方便实测又不刷屏。
    GLASS_INFO_LOGS = 5

    def __init__(self, registry, parent=None, background_path=None):
        super().__init__(parent)
        self.registry = registry
        self.profile, self.order, self.favorites = "general", [], []
        # 资源管理器选区的类型摘要（action_registry.SelectionTraits）；None 表示未知，入口全部显示。
        self.selection = None
        self.busy = False
        self._menu_open = False
        self._menu = None
        # 菜单打开时点在轮盘上：这一下只用来关闭菜单，配对的松开（右键还有随后的 ContextMenu）一并吞掉。
        self._eat_click = None
        # 轮盘不抢焦点，显示期间改用导航热键接收 Esc / Enter / 方向键 / 翻页。
        self._nav = NavigationHotkeys()
        self._presenting = False
        self.graphics_source = 0
        self._present_generation = 0
        self._awaiting_first_paint = False
        # 暂缓显现：资源管理器唤出时先等选区读取结果，首帧提交后也保持透明，由 hub 调用 release_reveal 放行。
        self._reveal_held = False
        self._retry_available = False
        self._theme_key = None
        self._hidden_at = float("-inf")
        self._glass_warned = False
        self._glass_logs = 0
        # 最近一次玻璃材质的耗时（毫秒）：(等待合成, 截图, 合成) 与总计；改用静态玻璃时保留上次的值。
        self.last_glass_timing = None
        self.last_glass_ms = 0.0
        self.setWindowTitle("LumiPin · 快捷轮盘")
        # 不抢焦点：全屏程序（如全屏 Spine）一失去前台就会切换显示状态，看起来就是“闪一下”。
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        # 轮盘不再是活动窗口，提示文字要显式允许在非活动窗口上显示。
        self.setAttribute(Qt.WA_AlwaysShowToolTips)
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
        if self._menu_open:
            return
        menu = QMenu(self)
        # 菜单同样不抢焦点：用置顶的 Tool 窗口代替 Popup。点菜单外由事件过滤器和 hub 负责关闭，
        # 键盘经导航热键转发；选中后由 triggered 关闭，exec_ 照常返回所选动作。
        menu.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WA_ShowWithoutActivating)
        menu.triggered.connect(menu.close)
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
        if self._native():
            ensure_no_activate(int(menu.winId()))
        self._menu = menu
        self._menu_open = True
        try:
            selected = menu.exec_(self.wheel.mapToGlobal(pos))
        finally:
            self._menu_open = False
            self._menu = None
            menu.deleteLater()
        if selected in handlers:
            handlers[selected]()

    def contains_global(self, point):
        local = self.wheel.mapFromGlobal(point)
        center, outer, _ = self.wheel.geometry_values()
        delta = QPointF(local)-center
        # 包含悬停外扩的可见边缘，高 DPI 下按缩放后的幅度保留容差。
        return delta.x()**2+delta.y()**2 <= (outer+max(4, S(3)))**2

    def menu_contains(self, point):
        """右键菜单打开时，全局逻辑坐标 point 是否落在菜单上。"""
        menu = self._menu
        if menu is None or not self._menu_open:
            return False
        try:
            return menu.isVisible() and menu.frameGeometry().contains(point)
        except RuntimeError:  # 菜单已被删除
            return False

    def close_menu(self):
        """关闭右键菜单（若打开）；exec_ 随之返回 None。"""
        menu = self._menu
        if menu is None:
            return
        try:
            menu.close()
        except RuntimeError:  # 菜单已被删除
            self._menu = None

    def _native(self):
        """是否为真实的原生窗口：测试里的 WA_DontShowOnScreen 或 offscreen 平台不做原生调用。"""
        return not self.testAttribute(Qt.WA_DontShowOnScreen) and native_windows_available()

    def set_navigation(self, enabled):
        """开启或暂停导航热键；hub 在前台切到其他程序时暂停，切回来时恢复。"""
        if enabled and self.isVisible() and self._native():
            hwnd = int(self.winId())
            ensure_no_activate(hwnd)
            self._nav.bind(hwnd)
            self._nav.register()
        else:
            self._nav.release()

    @property
    def navigation_active(self):
        return self._nav.active

    @staticmethod
    def _popup_screen(pos):
        return QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()

    @staticmethod
    def _popup_side(screen):
        safe = screen.availableGeometry().adjusted(8, 8, -8, -8)
        return round(520 * min(S(100)/100, safe.width()/520, safe.height()/520))

    def _fit_popup(self, pos):
        screen = self._popup_screen(pos)
        safe = screen.availableGeometry().adjusted(8, 8, -8, -8)
        side = self._popup_side(screen)
        self.refresh_hud_theme()
        self.resize(side, side)
        self.layout().activate()
        center = self.wheel.mapTo(self, self.wheel.geometry_values()[0].toPoint())
        self.move(max(safe.left(), min(pos.x()-center.x(), safe.right()-side+1)),
                  max(safe.top(), min(pos.y()-center.y(), safe.bottom()-side+1)))

    def prewarm_glass(self):
        """玻璃材质：按各块屏幕上的轮盘尺寸在后台预先生成几何缓存，弹出时只做截图和合成。"""
        wheel = self.wheel
        if wheel.background_mode != "glass":
            return
        sides = list(dict.fromkeys(self._popup_side(screen) for screen in QGuiApplication.screens()))
        for side in sides[:wheel_glass.CACHE_LIMIT]:
            wheel_glass.prewarm(wheel_glass.geometry_key(side, side, S(8), S(5), wheel.glass_style))

    def _prepare_glass(self, pos, recent):
        """显示前截取轮盘背后的画面合成玻璃；条件不满足或任一步失败都改用静态玻璃，不影响弹出。"""
        wheel = self.wheel
        wheel.clear_glass()
        if wheel.background_mode != "glass" or self.devicePixelRatioF() != 1:
            return
        if not wheel_glass.transparency_enabled():
            return
        key = wheel_glass.geometry_key(wheel.width(), wheel.height(), S(8), S(5), wheel.glass_style)
        geo = wheel_glass.cached_geometry(key)
        if geo is None:
            # 几何缓存还没生成（刚切换风格或换到不同尺寸的屏幕）：本次用静态玻璃，后台生成后下次即可使用。
            wheel_glass.prewarm(key)
            return
        dark = is_dark_mode()
        try:
            start = time.perf_counter()
            if recent:
                wheel_glass.flush_compositor()
            flushed = time.perf_counter()
            origin = self.geometry().topLeft() + wheel.pos()
            bounds = self._popup_screen(pos).geometry()
            shot = wheel_glass.capture(origin.x(), origin.y(), geo.width, geo.height, geo.margin,
                                       (bounds.x(), bounds.y(), bounds.width(), bounds.height()))
            captured = time.perf_counter()
            image = wheel_glass.render(shot, geo, dark)
            done = time.perf_counter()
        except Exception:  # noqa: BLE001  截图或合成失败只影响外观，本次改用静态玻璃
            level = logging.DEBUG if self._glass_warned else logging.WARNING
            self._glass_warned = True
            log.log(level, "轮盘玻璃材质生成失败，本次改用静态玻璃", exc_info=True)
            return
        wheel.set_glass(image, geo.shadows, wheel_glass.SHADOW_STRENGTH[dark])
        self.last_glass_timing = tuple(round((b-a)*1000, 2) for a, b in
                                       ((start, flushed), (flushed, captured), (captured, done)))
        self.last_glass_ms = round((done-start)*1000, 2)
        level = logging.INFO if self._glass_logs < self.GLASS_INFO_LOGS else logging.DEBUG
        self._glass_logs += 1
        log.log(level, "轮盘玻璃材质：等待合成 %.1f ms，截图 %.1f ms，合成 %.1f ms（%d×%d，%s）",
                *self.last_glass_timing, geo.width, geo.height, geo.style)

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
        elif self.wheel.in_center(point) and not self.wheel.page_badge_at(point):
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

    def present(self, profile, order, favorites, point=None, mouse=False, hold=False):
        # 仍在显示或刚隐藏（换位置重定位）时，玻璃截图前要先等合成器把旧轮盘撤下。
        recent = self.isVisible() or time.monotonic()-self._hidden_at < self.GLASS_SETTLE_S
        self.close_menu()
        self._presenting = True
        self._present_generation += 1
        self._awaiting_first_paint = True
        # hold：首帧提交后先保持透明，等 release_reveal 再显现（资源管理器先等选区读取结果，入口一次到位）。
        self._reveal_held = bool(hold)
        # Windows 会复用上次合成位图；等首帧提交后再显现，防止反复唤出闪烁。
        self.setWindowOpacity(0)
        self.wheel.prepare_open()
        pos = point or QCursor.pos()
        self.profile, self.order, self.favorites = profile, list(order), list(favorites)
        self.wheel.page = 0
        self.refresh()
        self._opening_point = QPoint(pos)
        self._fit_popup(pos)
        self._prepare_glass(pos, recent)
        if self._native():
            # 显示前就带上 WS_EX_NOACTIVATE：弹出和点击都不会把前台从原程序抢过来。
            ensure_no_activate(int(self.winId()))
        # show / raise_ 对 Tool 窗口都带 SWP_NOACTIVATE；不再调用 activateWindow。
        self.show()
        self.raise_()
        self.setFocus()
        self.set_navigation(True)
        self.update()

    def _finish_present(self, generation):
        if generation != self._present_generation or not self.isVisible():
            return
        if self._reveal_held:
            return  # 首帧已提交，但还在等选区读取结果：继续保持透明，release_reveal 时再显现。
        self.setWindowOpacity(1)
        if self._native():
            raise_without_activation(int(self.winId()))
            if self.graphics_source:
                active = activate_over_graphics_window(int(self.winId()), self.graphics_source)
                log.info("图形窗口轮盘首帧：切至前台 %s", active)
        self.wheel.start_open()
        self._presenting = False

    @property
    def reveal_held(self):
        """是否正在暂缓显现（窗口已显示但保持透明，等选区读取结果）。"""
        return self._reveal_held

    def release_reveal(self):
        """结束暂缓显现。入口可能刚按读取结果换过：作废已排队的首帧回调，按当前入口重新提交一帧后再显现，
        不会露出换入口之前的画面（首帧还没画时，这一帧就是首帧）。"""
        if not self._reveal_held:
            return
        self._reveal_held = False
        if self._presenting and self.isVisible():
            self._present_generation += 1
            self._awaiting_first_paint = True
            self.update()

    def hideEvent(self, event):
        self._hidden_at = time.monotonic()
        # 快速开合时，上一轮排队中的首帧回调不得重新显示或启动动画。
        self._present_generation += 1
        self._awaiting_first_paint = False
        self._presenting = False
        self._reveal_held = False
        self._nav.release()
        self.close_menu()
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
        # 轮盘已显现时入口淡入淡出；还没显现（仍透明）时直接切换，显现时就是最终入口。
        wheel.set_items(kept + added, self.favorites, animate=not self._presenting)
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
        self.wheel.setToolTip(message if busy else "点击扇区执行 · 点击页码或滚轮翻页 · 点击中心收起 · 右键更多操作")
        self.wheel.update()

    def offer_retry(self, message, title="动作未完成"):
        self._show_error(message, title, can_retry=True)

    def _show_error(self, message, title, *, can_retry):
        self.set_busy(False)
        self._retry_available = can_retry
        self.wheel.feedback_title = title
        self.wheel.feedback_hint = "点击重试" if can_retry else "请检查文件"
        self.wheel.setToolTip(message)
        self.wheel.update()

    def error(self, message, *, can_retry=True):
        self._show_error(message, "动作未完成", can_retry=can_retry)

    def dismiss(self, restore=False):
        self.hide()
        self.dismissed.emit(restore)

    def reject(self):
        self.dismiss(True)

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and not self.testAttribute(Qt.WA_DontShowOnScreen) and not self._presenting and self.isVisible() and not self.isActiveWindow() and not self._menu_open and not self.busy:
            self.dismiss(False)
        super().changeEvent(event)

    def nativeEvent(self, event_type, message):
        # 导航热键：RegisterHotKey 绑定在轮盘窗口上，WM_HOTKEY 直接投递到这里。
        if event_type == b"windows_generic_MSG" or event_type == "windows_generic_MSG":
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY and self._nav.key_for(msg.wParam) is not None:
                    self._on_hotkey(int(msg.wParam))
                    return True, 0
            except Exception:  # noqa: BLE001  解析失败交给 Qt 默认处理
                log.debug("轮盘导航热键消息解析失败", exc_info=True)
        return super().nativeEvent(event_type, message)

    def _on_hotkey(self, hotkey_id):
        key = self._nav.key_for(hotkey_id)
        if key is None or not self.isVisible():
            return
        try:
            self._navigate(key)
        except Exception:  # noqa: BLE001  按键处理出错不能拖垮常驻进程
            log.exception("轮盘导航热键处理失败")

    def _navigate(self, key, text="", modifiers=Qt.NoModifier):
        """处理一次导航按键（键盘事件与导航热键共用）；返回 True 表示已处理。"""
        menu = self._menu
        if menu is not None and self._menu_open:
            # 右键菜单打开时：Esc 只关菜单，上下和回车转给菜单，其余导航键忽略。
            if key == Qt.Key_Escape:
                self.close_menu()
            elif key in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Return, Qt.Key_Enter):
                QApplication.sendEvent(menu, QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))
            return True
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
            wheel = self.wheel
            if not wheel.items:
                return True
            step = 1 if key in (Qt.Key_Down, Qt.Key_Right) else -1
            if wheel.hovered < 0:
                first = wheel.page * wheel.PAGE_SIZE
                last = min(first + wheel.PAGE_SIZE, len(wheel.items)) - 1
                wheel.select_index(first if step > 0 else last)
            else:
                wheel.select_index(max(0, min(len(wheel.items) - 1, wheel.hovered + step)))
            return True
        if key in (Qt.Key_PageDown, Qt.Key_PageUp):
            self.wheel.turn_page(1 if key == Qt.Key_PageDown else -1)
            return True
        # 字母、空格及 Ctrl+F 不再隐式打开另一种动作界面。
        if text.isprintable() or key == Qt.Key_F and modifiers & Qt.ControlModifier:
            return True
        return False

    def _filter_menu_click(self, kind, event):
        """菜单打开时点在轮盘上：这一下只关闭菜单，配对的松开与右键菜单事件一并吞掉。"""
        if kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            if self._menu_open:
                self._eat_click = event.button()
                self.close_menu()
                return True
            self._eat_click = None
            return False
        if kind == QEvent.MouseMove:
            return self._menu_open
        if self._eat_click is None:
            return False
        if kind == QEvent.MouseButtonRelease:
            if event.button() != self._eat_click:
                return False
            if self._eat_click != Qt.RightButton:
                self._eat_click = None
            return True
        # ContextMenu：只吞右键松开后紧跟的那一次。
        if self._eat_click == Qt.RightButton:
            self._eat_click = None
            return True
        return False

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.KeyPress:
            if self._navigate(event.key(), event.text(), event.modifiers()):
                return True
        elif kind in self._MENU_CLICK_EVENTS and self._filter_menu_click(kind, event):
            return True
        return super().eventFilter(obj, event)

    _MENU_CLICK_EVENTS = (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick, QEvent.MouseButtonRelease,
                          QEvent.MouseMove, QEvent.ContextMenu)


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
