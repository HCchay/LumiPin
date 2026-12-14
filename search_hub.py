"""统一宿主适配：窗口、全局入口、保存联动的生命周期。"""
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, replace
import os
from pathlib import Path
import tempfile
import time
from typing import Callable
import uuid
import logging

from PyQt5.QtCore import QObject, QTimer, QSaveFile, QIODevice, pyqtSignal
from PyQt5.QtGui import QImage, QImageWriter
from PyQt5.QtWidgets import QApplication, QDialog, QFileDialog
from search_core.interop import DoubleCtrlHookListener, FileDialogAutoSwitchMonitor, ShellInterop
from search_core.shell_extras import ExplorerGesture
from search_service import SearchService, TOOL_ACTIONS
from search_ui import SaveOverwriteDialog, SearchWindow
from serial_jobs import SerialJobs


@dataclass(frozen=True)
class _SaveDraft:
    image: QImage
    title: str
    callback: Callable[[str], None] | None
    revision: int = 0


def _write_complete_image(image, path, image_format, quality):
    target = QSaveFile(path)
    if not target.open(QIODevice.WriteOnly):
        return False
    writer = QImageWriter(target, image_format)
    writer.setQuality(quality)
    if not writer.write(image):
        target.cancelWriting()
        return False
    return target.commit()


def save_image_atomic(image, path, quality=100, *, overwrite=False):
    """完整编码后发布，同名目标仅在明确确认覆盖时才能替换。"""
    path = Path(path)
    image_format = path.suffix.lstrip(".").encode("ascii", errors="ignore")
    if overwrite:
        return _write_complete_image(image, str(path), image_format, quality)

    try:
        fd, staged = tempfile.mkstemp(prefix=".LumiPin-", suffix=".tmp", dir=path.parent)
    except OSError:
        return False
    try:
        os.close(fd)
        if not _write_complete_image(image, staged, image_format, quality):
            return False
        # Windows 的同卷 rename 遇到同名文件会失败，其他系统用独占创建硬链接发布。
        if os.name == "nt":
            os.rename(staged, path)
        else:
            os.link(staged, path)
        return True
    except FileExistsError:
        raise
    except OSError:
        return False
    finally:
        with suppress(OSError):
            os.unlink(staged)


class SearchHub(QObject):
    command = pyqtSignal(str)

    def __init__(self, controller, start=True, legacy=None):
        super().__init__()
        self.controller = controller
        self.service = SearchService(controller.config, legacy=legacy, start=start)
        self.window = SearchWindow(self)
        self.window.folderChosen.connect(self._folder_chosen)
        self.window.rejected.connect(self._cancel_save)
        self._pending_save: _SaveDraft | None = None
        self._save_queue: deque[tuple[_SaveDraft, str]] = deque()
        self._save_suspended = False
        self._save_revision = 0
        self._overwrite_prompt = None
        self._save_prompt_timer = QTimer(self)
        self._save_prompt_timer.setSingleShot(True)
        self._save_prompt_timer.timeout.connect(self._advance_save_queue)
        self._image_saves = SerialJobs(self, name="LumiImageSave")
        self._saving_paths = set()
        self._save_progress_timer = QTimer(self)
        self._save_progress_timer.setSingleShot(True)
        self._save_progress_timer.setInterval(220)
        self._save_progress_timer.timeout.connect(self._show_save_progress)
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
            if self._focus_pending_save():
                return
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
        if self._focus_pending_save():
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
        if self._focus_pending_save():
            return
        if self.window.isVisible():
            self.window.reject()
        else:
            self.show()

    def hide_for_capture(self):
        self._save_suspended = True
        if self._pending_save is not None:
            if self.window._cancel_path_action():
                self.window._query_changed()
            self.window.hide()
        else:
            self.window.reject()

    def restore_after_capture(self):
        if not self._save_suspended:
            return
        self._save_suspended = False
        if not self._focus_pending_save():
            self._advance_save_queue()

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
        if self._closed or image.isNull():
            return
        self._save_queue.append((_SaveDraft(QImage(image), title, saved_callback), ""))
        self._advance_save_queue()

    def _focus_pending_save(self):
        if self._pending_save is None:
            return False
        if not self._save_suspended and self._overwrite_prompt is None:
            self.window.show()
            self.window.raise_()
            self.window.activateWindow()
            self.window.query.setFocus()
        return True

    def _advance_save_queue(self):
        if self._closed or self._save_suspended or self._pending_save is not None or not self._save_queue:
            return
        if QApplication.activeModalWidget() or getattr(self.controller, "_quit_pending", False):
            self._save_prompt_timer.start(250)
            return
        draft, overwrite_path = self._save_queue.popleft()
        self._save_revision += 1
        draft = replace(draft, revision=self._save_revision)
        if overwrite_path:
            self._confirm_overwrite(draft, overwrite_path)
        else:
            self._open_save_picker(draft)

    def _open_save_picker(self, draft, folder=""):
        self._pending_save = draft
        self.window.present(folders_only=True, initial=folder, saving=True)

    def _can_resume_save(self, draft):
        overlay = self.controller.active_overlay
        return (not self._closed and not self._save_suspended and not self._save_queue
                and draft.revision == self._save_revision
                and self._pending_save is None and self._overwrite_prompt is None and not self.window.isVisible()
                and not getattr(self.controller, "_quit_pending", False)
                and not QApplication.activeModalWidget() and not (overlay and overlay.isVisible()))

    def _resume_save(self, draft, folder):
        if self._can_resume_save(draft):
            self._save_revision += 1
            self._open_save_picker(replace(draft, revision=self._save_revision), folder)

    def quick_save(self, image, title="保存图片", saved_callback=None):
        """首轮选择位置，此后直接保存为新文件；另存为仍走目录选择。"""
        if self._closed or image.isNull():
            return
        directory = self.controller.config.get("Capture.QuickSaveDirectory", "")
        if not directory or not os.path.isdir(directory):
            self.save_image(image, title, saved_callback)
            return
        path = str(Path(directory) / f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.png")
        if self._pending_save is None:
            self._save_revision += 1
        self._queue_image_save(_SaveDraft(QImage(image), title, saved_callback, self._save_revision), path)

    def _queue_image_save(self, draft, path, *, ask_overwrite=False, overwrite=False):
        if self._closed:
            return

        def show_problem(title, message):
            retry = (lambda: self._resume_save(draft, str(Path(path).parent))) if self._can_resume_save(draft) else None
            self.controller.hud_toast.show_toast(title, message, icon_name="close",
                                                 badge_color="#FF453A", duration_ms=6500 if retry else 3600,
                                                 on_retry=retry)

        key = os.path.normcase(os.path.abspath(path))
        if key in self._saving_paths:
            show_problem("该文件正在保存", "请稍等，或使用另一个文件名。")
            return
        if not self._saving_paths:
            self._save_progress_timer.start()
        self._saving_paths.add(key)
        quality = int(self.controller.config.get("Capture.SaveQuality", 100))

        def write(_):
            if ask_overwrite and os.path.lexists(path):
                return False
            try:
                if save_image_atomic(draft.image, path, quality, overwrite=overwrite):
                    return True
            except FileExistsError:
                raise OSError("保存期间出现了同名文件。可重试并更换文件名。") from None
            raise OSError("图片未能保存，请检查格式、目录权限和可用空间。")

        def complete():
            self._saving_paths.discard(key)
            if not self._saving_paths:
                self._save_progress_timer.stop()

        def ready(written):
            complete()
            if written:
                self._saved(path, draft.callback)
            else:
                # 查到同名文件时，后续图片可能已在选目录。保留这次确认，等当前选择完成。
                self._save_queue.append((draft, path))
                self._advance_save_queue()

        def failed(message):
            complete()
            show_problem("保存图片失败", message)

        self._image_saves.submit(write, ready, failed)

    def _confirm_overwrite(self, draft, path):
        prompt = SaveOverwriteDialog(path, self.controller.dock)
        self._pending_save = draft
        self._overwrite_prompt = prompt

        def finished(answer):
            self._overwrite_prompt = None
            prompt.deleteLater()
            QTimer.singleShot(0, lambda: self._apply_overwrite_choice(draft, path, answer))

        prompt.finished.connect(finished)
        prompt.show()

    def _apply_overwrite_choice(self, draft, path, answer):
        if self._closed or self._pending_save is not draft:
            return
        if answer == QDialog.Accepted:
            self._pending_save = None
            self._queue_image_save(draft, path, overwrite=True)
            self._advance_save_queue()
        else:
            self._open_save_picker(draft, str(Path(path).parent))

    def _show_save_progress(self):
        self.controller.hud_toast.show_toast("正在保存图片…", icon_name="save", badge_color="#0A84FF")

    def defer_quit_for_saves(self, callback):
        if not self._image_saves.busy:
            return False
        self._image_saves.when_idle(callback)
        return True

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
        self._pending_save = None
        self._save_revision += 1
        if self._save_queue and not self._closed:
            QTimer.singleShot(0, self._advance_save_queue)

    def _folder_chosen(self, folder):
        draft = self._pending_save
        if draft is None:
            ShellInterop.execute_item(folder)
            return
        # 原生文件名对话框会处理嵌套事件，期间仍让这张图片占用当前保存操作。
        default = str(Path(folder) / f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}.png")
        path, selected = QFileDialog.getSaveFileName(self.controller.dock, draft.title, default,
            "PNG 高清无损 (*.png);;JPEG 图像 (*.jpg *.jpeg);;WebP 图像 (*.webp)",
            options=QFileDialog.DontConfirmOverwrite)
        if self._closed or self._pending_save is not draft:
            return
        if not path:
            self._open_save_picker(draft, folder)
            return
        if not Path(path).suffix:
            path += ".jpg" if selected.startswith("JPEG") else ".webp" if selected.startswith("WebP") else ".png"
        self._pending_save = None
        self._queue_image_save(draft, path, ask_overwrite=True)
        self._advance_save_queue()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._save_queue.clear()
        self._cancel_save()
        if self._overwrite_prompt is not None:
            self._overwrite_prompt.close()
        self._save_prompt_timer.stop()
        self._save_progress_timer.stop()
        self._image_saves.close()
        self._saving_paths.clear()
        self.poll.stop()
        self.hook.stop()
        self.gesture.stop()
        self.monitor.auto_switch_on_open = False
        self.monitor.stop()
        self.window.hide()
        self.window.close_workers()
        self.service.close()
