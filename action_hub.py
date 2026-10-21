"""动作台宿主：先保存来源，再恢复焦点和读取输入，动作运行与 UI 生命周期分离。"""
import os
from pathlib import Path
import time
from PyQt5.QtCore import QObject, QPoint, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QImage, QCursor
from PyQt5.QtWidgets import QApplication
from action_context import WindowsInput, WindowContext, ActionContext, SelectionCapture, clipboard_context
from action_registry import ActionRegistry, EXECUTABLES, transform_text
from action_mouse import PanelMouseHook
from action_panel import ActionPanel, ActionTextResult
from action_settings import action_settings, background_path
from background_tasks import LatestTask
from photoshop_actions import run_photoshop_action
from ui_theme import S


class ActionHub(QObject):
    mouseOpened = pyqtSignal(object, object)
    mouseReleased = pyqtSignal(object)
    mouseFailed = pyqtSignal(str)
    outsideClicked = pyqtSignal(object)

    def __init__(self, controller, start=True, native=None):
        super().__init__()
        self.controller = controller
        self.native = native or WindowsInput()
        self.registry = ActionRegistry()
        self.panel = ActionPanel(self.registry)
        self._background_key = None
        self.selection = SelectionCapture(self.native, self)
        self.worker = LatestTask(self, "LumiAction")
        self.settings = action_settings(controller.config)
        self.source = getattr(controller, "_action_initial_source", WindowContext())
        self.context = None
        self.last_action = None
        self.closed = False
        self.last_show_ms = 0
        self._active_dialogs = set()
        self._rename_dialog = None
        self._keyboard_job = None
        self._keyboard_timer = QTimer(self)
        self._keyboard_timer.setInterval(15)
        self._keyboard_timer.timeout.connect(self._send_keys)
        self.worker.succeeded.connect(self._worker_done)
        self.worker.failed.connect(self._failed)
        self.panel.requested.connect(self.run)
        self.panel.orderChanged.connect(self._save_order)
        self.panel.favoriteChanged.connect(self._favorite)
        self.panel.dismissed.connect(self._dismissed)
        self.panel.cancelled.connect(self.cancel)
        self.panel.retryRequested.connect(self.retry)
        self.panel.settingsRequested.connect(self.open_settings)
        self.selection.ready.connect(self._execute)
        self.selection.failed.connect(self._failed)
        self.mouseOpened.connect(self._mouse_open)
        self.mouseReleased.connect(self._mouse_release)
        self.mouseFailed.connect(lambda text: controller.hud_toast.show_toast("动作台", text, duration_ms=4000))
        self.outsideClicked.connect(self._outside_clicked)
        self.mouse = PanelMouseHook(self.mouseOpened.emit, self.mouseReleased.emit, self.mouseFailed.emit, self.outsideClicked.emit)
        self.watch = QTimer(self)
        self.watch.setInterval(150)
        self.watch.timeout.connect(self._watch)
        self.apply_settings()
        if start:
            self._watch()
            self.mouse.start()
            self.watch.start()

    def _blocked(self):
        overlay = getattr(self.controller, "active_overlay", None)
        modal = QApplication.activeModalWidget()
        return bool((overlay and overlay.isVisible()) or (modal and modal is not self.panel))

    def _watch(self):
        if self.closed:
            return
        self.mouse.enabled = not self._blocked() and not self.panel.busy
        self.mouse.panel_visible = self.panel.isVisible()
        if not self.panel.isVisible() and not self.panel.busy:
            window = self.native.snapshot()
            if window.hwnd and window.pid != os.getpid():
                self.source = window

    def apply_settings(self):
        self.settings = action_settings(self.controller.config)
        self.mouse.settings = dict(self.settings)
        path = background_path(self.controller.config, self.settings)
        try:
            stat = path.stat() if path else None
            key = (str(path), stat.st_mtime_ns, stat.st_size) if stat else None
        except OSError:
            key = None
            path = None
        if key != self._background_key:
            self.panel.wheel.set_background(path)
            self._background_key = key
        gaps = bool(self.settings["background_gaps"])
        if self.panel.wheel.background_gaps != gaps:
            self.panel.wheel.background_gaps = gaps
            self.panel.wheel.update()
        opacity = self.settings["background_opacity"] / 100.0
        if self.panel.wheel.background_opacity != opacity:
            self.panel.wheel.background_opacity = opacity
            self.panel.wheel.update()
        self.panel.refresh_hud_theme()
        search = getattr(self.controller, "search", None)
        if search:
            search.gesture.middle_enabled = self.settings["mouse_button"] != "middle"

    def toggle(self):
        if self.panel.isVisible():
            self.panel.dismiss(True)
        else:
            self.show()

    def show(self, window=None, point=None, mouse=False):
        if self.closed or self._blocked() or self.panel.busy:
            return
        start = time.perf_counter()
        window = window or self.native.snapshot()
        if window.hwnd and window.pid != os.getpid():
            self.source = window
        # 唤出不读取可能昂贵的延迟渲染剪贴板；选择相关动作时再取快照。
        self.context = ActionContext(self.source)
        self.last_action = None
        self.panel.set_busy(False, "移动选择 · 点击执行 · 滚轮翻页 · Esc 收起")
        self._present(point, mouse)
        self.last_show_ms = (time.perf_counter()-start)*1000

    def _present(self, point=None, mouse=False):
        profile = EXECUTABLES.get(self.source.executable, "general")
        self.panel.present(profile, self.settings["order"], self.settings["favorites"], point, mouse)
        if not self.panel.testAttribute(Qt.WA_DontShowOnScreen):
            self.native.activate_panel(int(self.panel.winId()))
        self.mouse.panel_visible = True

    def _mouse_open(self, window, point):
        if self.closed or self._blocked() or self.panel.busy:
            return
        point = QPoint(*point)
        if self.panel.isVisible():
            # 原地再次按下仍可收起；换位置只需一次按下即可替换旧轮盘。
            if (point-self.panel._opening_point).manhattanLength() < S(12):
                self.panel.dismiss(True)
                return
            popup = QApplication.activePopupWidget()
            if popup and self.panel.isAncestorOf(popup):
                popup.close()
            # 不走 dismissed/restore，避免先抢回旧来源的焦点再重新唤出。
            # 复用同一窗口，hide 会作废旧首帧回调，present 在新位置重新展开。
            self.panel.hide()
        self.show(window, point, mouse=True)

    def _mouse_release(self, point):
        if self.settings["release_to_run"] and self.panel.isVisible() and not self.panel.busy:
            self.panel.release_at(QPoint(*point))

    def _outside_clicked(self, point):
        if (self.panel.isVisible() and not self.panel.busy and not self.panel._menu_open and
                not self.panel.contains_global(QPoint(*point))):
            self.panel.dismiss(False)

    def _dismissed(self, restore):
        self.mouse.panel_visible = False
        if self.panel.busy:
            self.cancel()
        if restore:
            self.native.restore(self.source)

    def _save_order(self, visible):
        self.settings["order"] = visible + [a for a in self.settings["order"] if a not in visible]
        self.controller.config.set("Actions", dict(self.settings))
        self.panel.order = self.settings["order"]
        self.panel.refresh()

    def _favorite(self, action_id):
        favorites = self.settings["favorites"]
        self.settings["favorites"] = [a for a in favorites if a != action_id] if action_id in favorites else favorites + [action_id]
        self.controller.config.set("Actions", dict(self.settings))
        self.panel.favorites = self.settings["favorites"]
        self.panel.refresh()

    def open_settings(self):
        self.panel.hide()
        self.controller.open_settings(action_page=True)

    def run(self, action_id):
        if self.closed or self.panel.busy or action_id not in self.registry.actions:
            return
        action = self.registry.actions[action_id]
        if action.profile not in ("general", EXECUTABLES.get(self.source.executable, "general")):
            return
        self.last_action = action
        self.panel.hide()
        self.mouse.panel_visible = False
        self.panel.set_busy(True, "正在获取输入…")
        if action.input.startswith("selection_"):
            self.selection.start(self.source, action.input)
        else:
            if action.input.startswith("clipboard"):
                self.context = clipboard_context(self.source)
            # 鼠标/键盘来源窗口不再被面板抢焦点；纯剪贴板动作无需强制激活。
            self._execute(self.context)

    def _execute(self, context):
        if self.closed or not self.last_action:
            return
        self.context = context
        action = self.last_action
        try:
            if context is None:
                raise ValueError("没有可用输入，请重新唤出动作台")
            if action.input == "clipboard_text" and not context.text.strip():
                raise ValueError("剪贴板中没有文字，请复制后重新唤出面板")
            if action.kind == "command":
                self.panel.set_busy(False)
                self.native.restore(context.window)
                self.controller.execute_command(action.value)
            elif action.kind == "keys":
                if not self.native.restore(context.window):
                    raise ValueError("无法恢复原窗口，未发送按键")
                self._keyboard_job = (context.window, action.value, time.monotonic()+1.2)
                self._keyboard_timer.start()
                self._send_keys()
            elif action.kind == "transform":
                self._present()
                self.panel.set_busy(True, "正在处理文字…")
                self._output_sequence = self.native.clipboard_sequence()
                self.worker.start(lambda cancel: transform_text(action.value, context.text, cancel))
            elif action.kind == "photoshop":
                if not self.native.restore(context.window):
                    raise ValueError("无法恢复 Photoshop 窗口，未执行动作")
                self.panel.set_busy(True, "正在清除参考线…")
                self.worker.start(lambda cancel: run_photoshop_action(action.value, context.window, self.native, cancel))
            elif action.kind == "translate":
                if not context.text.strip() and context.image.isNull():
                    raise ValueError("没有可翻译内容，请先选择文字或复制文字/图片")
                from pro_features import TranslateDialog
                dialog = TranslateDialog(context.image, initial_text=context.text if context.image.isNull() else "",
                                         config=self.controller.config)
                self._show_dialog(dialog)
            elif action.kind == "pin":
                self._pin_context(context)
                self._done("已创建贴图")
            elif action.kind == "unity_paths":
                from unity_actions import valid_asset_paths
                paths = valid_asset_paths(context.text)
                QApplication.clipboard().setText("\n".join(paths))
                self._done(f"已复制 {len(paths)} 个 Unity 资源路径")
            elif action.kind == "paths":
                paths = context.files
                text = "\n".join(Path(p).name if action.value == "names" else p for p in paths)
                if not text:
                    raise ValueError("没有选中文件")
                QApplication.clipboard().setText(text)
                self._done(f"已复制 {len(paths)} 个文件的" + ("名称" if action.value == "names" else "路径"))
            elif action.kind == "pin_file":
                if len(context.files) != 1:
                    raise ValueError("请只选择一张图片，再重新唤出面板")
                if not self.controller.pin_from_file(context.files[0]):
                    raise ValueError("选中文件不是可读取的图片")
                self._done("已将图片贴到屏幕")
            elif action.kind == "open_photoshop":
                from explorer_actions import open_in_photoshop
                self.panel.set_busy(True, "正在交给 Photoshop 打开…")
                self.worker.start(lambda cancel: open_in_photoshop(context.files, cancel))
            elif action.kind == "rename_files":
                if self._rename_dialog is None:
                    from rename_dialog import BatchRenameDialog
                    from window_layout import set_dialog_anchor
                    from PyQt5.QtCore import QRect
                    self._rename_dialog = BatchRenameDialog(context.files, self.controller.config.base_dir)
                    set_dialog_anchor(self._rename_dialog, QRect(self.panel._opening_point.x(), self.panel._opening_point.y(), 1, 1))
                    self._show_dialog(self._rename_dialog)
                else:
                    self.panel.set_busy(False)
                    self._rename_dialog.show()
                    self._rename_dialog.raise_()
                    self._rename_dialog.activateWindow()
            else:
                raise ValueError("动作尚未接入执行器")
        except Exception as exc:
            self._failed(str(exc) or type(exc).__name__)

    def _pin_context(self, context):
        if not context.image.isNull():
            self.controller.create_pin_window(context.image, QCursor.pos())
        elif context.files:
            if len(context.files) != 1 or not self.controller.pin_from_file(context.files[0]):
                raise ValueError("请只复制一张图片文件")
        elif context.text.strip():
            from pin_window import PinWindow
            pin = PinWindow.create_from_text(context.text, QCursor.pos(), self.controller.config)
            self.controller._register_pin(pin)
            pin.show()
        else:
            raise ValueError("剪贴板中没有图片或文字")

    def _show_dialog(self, dialog):
        self.panel.set_busy(False)
        self._active_dialogs.add(dialog)
        dialog.finished.connect(lambda result, d=dialog: self._release_dialog(d))
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _release_dialog(self, dialog):
        self._active_dialogs.discard(dialog)
        if dialog is self._rename_dialog:
            self._rename_dialog = None

    def _send_keys(self):
        if not self._keyboard_job:
            return
        window, keys, deadline = self._keyboard_job
        try:
            if self.native.foreground() != window.hwnd:
                raise ValueError("原窗口已切换，未发送按键；请重新唤出面板")
            if self.native.modifiers_down():
                if time.monotonic() > deadline:
                    raise ValueError("请松开快捷键后重试")
                return
            self.native.send_shortcut(window, keys)
            self._keyboard_timer.stop()
            self._keyboard_job = None
            self._done("已发送 " + keys)
        except ValueError as exc:
            self._keyboard_timer.stop()
            self._keyboard_job = None
            self._failed(str(exc))

    def _worker_done(self, result):
        if self.last_action and self.last_action.kind in ("photoshop", "open_photoshop"):
            self._done(result)
        else:
            self._transformed(result)

    def _transformed(self, text):
        # 用户处理期间已复制别的内容时，展示结果，不覆盖新的剪贴板。
        if self.native.clipboard_sequence() != self._output_sequence:
            self.panel.hide()
            self._show_dialog(ActionTextResult(text))
            return
        QApplication.clipboard().setText(text)
        self._done("处理完成，结果已复制到剪贴板")

    def _done(self, message):
        self.panel.set_busy(False, message)
        self.panel.hide()
        self.controller.hud_toast.show_toast("快捷动作", message, duration_ms=2200)

    def _failed(self, message):
        if not self.closed:
            self.panel.error(message)
            self._present()
            self.controller.hud_toast.show_toast("动作未完成", message, icon_name="close",
                                                 badge_color="#FF9F0A", duration_ms=4000)

    def retry(self):
        if self.last_action and not self.panel.busy:
            action = self.last_action
            self.panel.hide()
            self.panel.set_busy(True, "正在重试…")
            # 已取得的输入快照保留；失败在获取选区之前才重新读取。
            if action.input.startswith("selection_") and (not self.context or self.context.source != "selection"):
                self.selection.start(self.source, action.input)
            else:
                self._execute(self.context)

    def cancel(self):
        self.selection.cancel()
        self.worker.cancel()
        self._keyboard_timer.stop()
        self._keyboard_job = None
        self.panel.set_busy(False, "已取消；输入仍保留，可重试")
        if self.last_action is not None:
            self.panel.offer_retry("已取消；输入仍保留，可重试", title="已取消")

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.watch.stop()
        self.cancel()
        self.selection.close()
        self.worker.close()
        self.mouse.stop()
        self.panel.hide()
        for dialog in list(self._active_dialogs):
            dialog.reject()
