"""统一宿主适配：窗口、全局入口、保存联动的生命周期。"""
import os
from pathlib import Path
import time
import uuid
import logging

from PyQt5.QtCore import QObject, QTimer, QSaveFile, QIODevice, pyqtSignal
from PyQt5.QtGui import QImageWriter
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox
from search_core.interop import DoubleCtrlHookListener, FileDialogAutoSwitchMonitor, ShellInterop
from search_core.shell_extras import ExplorerGesture
from search_service import SearchService, TOOL_ACTIONS
from search_ui import SearchWindow


def save_image_atomic(image, path, quality=100):
    """编码成功后再替换目标文件，避免失败时留下半张图或破坏旧文件。"""
    target = QSaveFile(path)
    if not target.open(QIODevice.WriteOnly):
        return False
    writer = QImageWriter(target, Path(path).suffix.lstrip(".").encode("ascii", errors="ignore"))
    writer.setQuality(quality)
    if not writer.write(image):
        target.cancelWriting()
        return False
    return target.commit()


class SearchHub(QObject):
    command = pyqtSignal(str)

    def __init__(self, controller, start=True, legacy=None):
        super().__init__()
        self.controller = controller
        self.service = SearchService(controller.config, legacy=legacy, start=start)
        self.window = SearchWindow(self)
        self.window.folderChosen.connect(self._folder_chosen)
        self.window.rejected.connect(self._cancel_save)
        self._pending_image = None
        self._saved_callback = None
        self._revision = None
        self._closed = False
        self.command.connect(self._handle_command)
        self.hook = DoubleCtrlHookListener(
            lambda: self.command.emit("toggle") if self.service.settings["double_ctrl"] else None,
        )
        self.hook.enabled = bool(self.service.settings["double_ctrl"])
        self.gesture = ExplorerGesture(lambda *_: self.command.emit("folders"))
        self.gesture.enabled = self.service.settings["explorer_menu"]
        self.monitor = FileDialogAutoSwitchMonitor(auto_switch_on_open=self.service.settings["dialog_follow"])
        if start:
            self.hook.start()
            self.gesture.start()
            self.monitor.start()
        self.poll = QTimer(self)
        self.poll.setInterval(500)
        self.poll.timeout.connect(self._poll)
        self.service.liveNotificationFailed.connect(self._enable_polling_fallback)
        # 正常依赖提交后的 indexChanged；仅故障或明确回退时固定检查。
        if start and os.environ.get('LUMIPIN_POLLING') == '1':
            self.poll.start()

    def _handle_command(self, command):
        # 正在框选截图或设置弹窗时，避免全局按键抢走输入焦点。
        overlay = self.controller.active_overlay
        if (overlay and overlay.isVisible()) or QApplication.activeModalWidget():
            return
        if command == "folders":
            self._cancel_save()
            self.window.present(folders_only=True)
        elif command == "show":
            self.show()
        else:
            self.toggle()

    def show(self, scope="files", initial=""):
        if self._closed:
            return
        overlay = self.controller.active_overlay
        if (overlay and overlay.isVisible()) or QApplication.activeModalWidget():
            return
        self._cancel_save()
        self.window.present(scope=scope, initial=initial)

    def run_tool(self, command):
        """只分发内置动作；让搜索窗口收起后再进行屏幕抓取。"""
        if self._closed or command not in {item[0] for item in TOOL_ACTIONS}:
            return
        if command == "history":
            self.show(scope="history")
        else:
            QTimer.singleShot(0, lambda: None if self._closed else self.controller.execute_command(command))

    def toggle(self):
        overlay = self.controller.active_overlay
        if (overlay and overlay.isVisible()) or QApplication.activeModalWidget():
            return
        if self.window.isVisible():
            self.window.reject()
        else:
            self.show()

    def hide_for_capture(self):
        self.window.reject()

    def _enable_polling_fallback(self):
        if not self._closed and not self.poll.isActive():
            logging.warning('搜索增量通知异常，回退到 500 ms 修订检查')
            self.poll.start()

    def _poll(self):
        if self._closed:
            return
        # 实时索引与全盘索引的修订一起比较，全局通知失败时也能靠轮询刷新。
        live, index = self.service.live, self.service.global_index
        current = (getattr(live, 'revision', None), getattr(index, 'revision', None))
        if current != self._revision:
            self._revision = current
            if live or index:
                self.window.refresh()

    def apply_settings(self):
        settings = self.controller.config.get("Search")
        if settings != self.service.settings or (self.service.live and self.service.live.errors):
            self.service.configure(settings, force=bool(self.service.live and self.service.live.errors))
        self.hook.enabled = bool(settings["double_ctrl"])
        self.gesture.enabled = settings["explorer_menu"]
        self.monitor.auto_switch_on_open = settings["dialog_follow"]
        self.window.refresh_hud_theme()

    def save_image(self, image, title="保存图片", saved_callback=None):
        if image.isNull():
            return
        self._pending_image = image.copy()
        self._saved_callback = saved_callback
        self._save_title = title
        self.window.present(folders_only=True, saving=True)

    def quick_save(self, image, title="保存图片", saved_callback=None):
        """首轮选择位置，此后直接保存为新文件；另存为仍走目录选择。"""
        if image.isNull():
            return
        directory = self.controller.config.get("Capture.QuickSaveDirectory", "")
        if not directory or not os.path.isdir(directory):
            self.save_image(image, title, saved_callback)
            return
        path = str(Path(directory) / f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.png")
        if not save_image_atomic(image, path, int(self.controller.config.get("Capture.SaveQuality", 100))):
            self.controller.hud_toast.show_toast("快速保存失败", "请选择其他目录重试", duration_ms=2500)
            self.save_image(image, title, saved_callback)
            return
        self._saved(path, saved_callback)

    def _saved(self, path, callback):
        self.controller.config.set("Capture.QuickSaveDirectory", str(Path(path).parent))
        if callback:
            try:
                callback(path)
            except Exception:
                logging.exception("图片已保存，但历史关联更新失败")
                self.controller.hud_toast.show_toast("图片已保存", "历史关联未更新，可直接打开保存目录", duration_ms=2500)
                return
        if self.service.live:
            self.service.live.pending.put(path)
        self.controller.hud_toast.show_toast("图片已保存", path, icon_name="check", duration_ms=2000)

    def _cancel_save(self):
        self._pending_image = None
        self._saved_callback = None

    def _folder_chosen(self, folder):
        if self._pending_image is None:
            ShellInterop.execute_item(folder)
            return
        # 接管图片快照后清空窗口状态；文件对话框取消不会写入文件。
        image = self._pending_image
        callback = self._saved_callback
        title = self._save_title
        self._cancel_save()
        default = str(Path(folder) / f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}.png")
        path, selected = QFileDialog.getSaveFileName(self.controller.dock, title, default,
            "PNG 高清无损 (*.png);;JPEG 图像 (*.jpg *.jpeg);;WebP 图像 (*.webp)")
        if not path:
            return
        if not Path(path).suffix:
            path += ".jpg" if selected.startswith("JPEG") else ".webp" if selected.startswith("WebP") else ".png"
        if not save_image_atomic(image, path, int(self.controller.config.get("Capture.SaveQuality", 100))):
            QMessageBox.warning(self.controller.dock, "保存失败", "图片未能保存，请检查格式、目录权限与可用空间。")
            return
        self._saved(path, callback)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.poll.stop()
        self.hook.stop()
        self.gesture.stop()
        self.monitor.auto_switch_on_open = False
        self.monitor.stop()
        self.window.hide()
        self.window.close_workers()
        self.service.close()
