"""捕获调用来源；只有用户选择需要选区的动作后才临时复制，按序列号保护剪贴板。"""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import os
import time
from PyQt5.QtCore import QObject, QTimer, QMimeData, pyqtSignal
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication
from background_tasks import LatestTask, check_cancelled


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class INPUTUNION(ctypes.Union):
    _fields_ = [("keyboard", KEYBDINPUT), ("mouse", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("type", wintypes.DWORD), ("value", INPUTUNION)]


def parse_shortcut(sequence):
    parts = [p.strip().upper() for p in sequence.split("+")]
    modifier = {"CTRL": 0x11, "ALT": 0x12, "SHIFT": 0x10, "WIN": 0x5B}
    if not parts or any(p not in modifier for p in parts[:-1]) or len(set(parts)) != len(parts):
        raise ValueError("快捷键格式示例：Ctrl+Alt+Q")
    key = parts[-1]
    if len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key)
    elif key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        vk = 0x70 + int(key[1:]) - 1
    elif key == "SPACE":
        vk = 0x20
    else:
        raise ValueError("快捷键需要字母、数字、空格或 F1–F24")
    return [modifier[p] for p in parts[:-1]] + [vk]


@dataclass(frozen=True)
class WindowContext:
    hwnd: int = 0
    pid: int = 0
    executable: str = ""
    title: str = ""


@dataclass
class ActionContext:
    window: WindowContext
    text: str = ""
    files: tuple = ()
    image: QImage = field(default_factory=QImage)
    source: str = "clipboard"


class WindowsInput:
    def __init__(self):
        # 独立 DLL 包装，避免覆盖原截图模块的 ctypes 签名。
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        u, k = self.user, self.kernel
        for name, args, result in (
            ("GetForegroundWindow", [], wintypes.HWND),
            ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            ("GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            ("IsWindow", [wintypes.HWND], wintypes.BOOL),
            ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
            ("BringWindowToTop", [wintypes.HWND], wintypes.BOOL),
            ("AttachThreadInput", [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL),
            ("GetAsyncKeyState", [ctypes.c_int], ctypes.c_short),
            ("GetClipboardSequenceNumber", [], wintypes.DWORD),
            ("GetClipboardOwner", [], wintypes.HWND),
            ("SendInput", [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int], wintypes.UINT),
        ):
            fn = getattr(u, name)
            fn.argtypes, fn.restype = args, result
        k.OpenProcess.argtypes, k.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        self._last_identity = None
        self._last_exe = ""

    def pid(self, hwnd):
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def foreground(self):
        return int(self.user.GetForegroundWindow() or 0)

    def snapshot(self):
        hwnd = self.foreground()
        pid = self.pid(hwnd)
        if (hwnd, pid) != self._last_identity:
            self._last_identity, self._last_exe = (hwnd, pid), ""
            handle = self.kernel.OpenProcess(0x1000, False, pid)
            if handle:
                try:
                    buffer, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
                    if self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                        self._last_exe = os.path.basename(buffer.value).casefold()
                finally:
                    self.kernel.CloseHandle(handle)
        title = ctypes.create_unicode_buffer(512)
        self.user.GetWindowTextW(hwnd, title, 512)
        return WindowContext(hwnd, pid, self._last_exe, title.value)

    def valid(self, window):
        return bool(window.hwnd and self.user.IsWindow(window.hwnd) and self.pid(window.hwnd) == window.pid)

    def restore(self, window):
        if not self.valid(window):
            return False
        if self.foreground() != window.hwnd:
            self.activate_panel(window.hwnd)
        return self.foreground() == window.hwnd

    def activate_panel(self, hwnd):
        """仅在明确唤出或执行时短暂连接输入线程，finally 保证分离。"""
        foreground_thread = self.user.GetWindowThreadProcessId(self.foreground(), None)
        current_thread = self.kernel.GetCurrentThreadId()
        attached = False
        try:
            if foreground_thread and foreground_thread != current_thread:
                attached = bool(self.user.AttachThreadInput(foreground_thread, current_thread, True))
            self.user.BringWindowToTop(hwnd)
            self.user.SetForegroundWindow(hwnd)
        finally:
            if attached:
                self.user.AttachThreadInput(foreground_thread, current_thread, False)
        return self.foreground() == hwnd

    def modifiers_down(self):
        return any(self.user.GetAsyncKeyState(k) & 0x8000 for k in (0x10, 0x11, 0x12, 0x5B, 0x5C))

    def send_shortcut(self, window, sequence):
        if not self.valid(window) or self.foreground() != window.hwnd:
            raise ValueError("原窗口已失去焦点，未发送按键；请重新唤出面板")
        if self.modifiers_down():
            raise ValueError("请松开 Ctrl、Alt、Shift 或 Win 后重试")
        keys = parse_shortcut(sequence)
        events = [INPUT(type=1, keyboard=KEYBDINPUT(vk=k)) for k in keys]
        events += [INPUT(type=1, keyboard=KEYBDINPUT(vk=k, flags=2)) for k in reversed(keys)]
        array = (INPUT * len(events))(*events)
        sent = self.user.SendInput(len(events), array, ctypes.sizeof(INPUT))
        if sent != len(events):
            if sent:
                releases = (INPUT * len(keys))(*(INPUT(type=1, keyboard=KEYBDINPUT(vk=k, flags=2)) for k in reversed(keys)))
                self.user.SendInput(len(keys), releases, ctypes.sizeof(INPUT))
            raise ValueError("系统未接受按键，请检查目标程序的权限级别")

    def clipboard_sequence(self):
        return self.user.GetClipboardSequenceNumber()

    def clipboard_owner_pid(self):
        return self.pid(self.user.GetClipboardOwner())

    def selected_files(self, window, cancel):
        """后台读取来源 Explorer 的选区，不依赖文件复制的剪贴板格式。"""
        if window.executable != "explorer.exe" or not self.valid(window):
            return None
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            check_cancelled(cancel)
            shell = win32com.client.Dispatch("Shell.Application")
            views = [view for view in shell.Windows() if int(view.HWND) == window.hwnd]
            # 多标签无法唯一匹配时交给来源窗口复制，不拼接其他标签的选区。
            if len(views) != 1:
                return None
            items = views[0].Document.SelectedItems()
            paths = []
            for index in range(items.Count):
                check_cancelled(cancel)
                item = items.Item(index)
                path = str(item.Path)
                if item.IsFileSystem and os.path.isabs(path):
                    paths.append(os.path.normpath(path))
            return tuple(paths)
        except (pythoncom.com_error, AttributeError):
            return None
        finally:
            pythoncom.CoUninitialize()


def clipboard_context(window, clipboard=None, files_only=False):
    clipboard = clipboard or QApplication.clipboard()
    mime = clipboard.mimeData()
    if mime is None:
        return ActionContext(window)
    files = tuple(os.path.normpath(url.toLocalFile()) for url in mime.urls() if url.isLocalFile())
    if files_only:
        return ActionContext(window, files=files)
    return ActionContext(window, mime.text() if mime.hasText() else "", files,
                         clipboard.image().copy() if mime.hasImage() else QImage())


class SelectionCapture(QObject):
    ready = pyqtSignal(object)
    failed = pyqtSignal(str)
    TERMINALS = {"windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe"}

    def __init__(self, native, parent=None):
        super().__init__(parent)
        self.native = native
        self.timer = QTimer(self)
        self.timer.setInterval(15)
        self.timer.timeout.connect(self._poll)
        self.active = False
        self.original = None
        self.file_task = None

    def start(self, window, kind):
        self.cancel()
        if window.executable in self.TERMINALS:
            self.failed.emit("终端中请先复制内容，再使用剪贴板动作")
            return
        if not self.native.restore(window):
            self.failed.emit("无法恢复原窗口，未读取选区；请重新唤出面板")
            return
        self.window, self.kind = window, kind
        self.active, self.sent = True, False
        self.deadline = time.monotonic() + 1.2
        if kind == "selection_files" and hasattr(self.native, "selected_files"):
            if self.file_task is None:
                self.file_task = LatestTask(self, "LumiFileSelection")
                self.file_task.succeeded.connect(self._files_ready)
                self.file_task.failed.connect(lambda message: self._files_ready(None))
            self.file_task.start(lambda cancel: self.native.selected_files(window, cancel))
            return
        self.timer.start()
        self._poll()

    def _files_ready(self, files):
        if not self.active:
            return
        if not self.native.valid(self.window) or self.native.foreground() != self.window.hwnd:
            self._fail("原窗口已切换，已停止获取选区")
            return
        if files is None:
            self.deadline = time.monotonic() + 1.2
            self.timer.start()
            self._poll()
        elif not files:
            self._fail("未选中文件，请在资源管理器中选择文件后重试")
        else:
            self.active = False
            self.ready.emit(ActionContext(self.window, files=tuple(files), source="selection"))

    def _poll(self):
        if not self.active:
            return
        if not self.native.valid(self.window) or self.native.foreground() != self.window.hwnd:
            self._fail("原窗口已切换，已停止获取选区")
            return
        if not self.sent:
            if self.native.modifiers_down():
                if time.monotonic() > self.deadline:
                    self._fail("请松开快捷键后重试")
                return
            cb = QApplication.clipboard()
            old = cb.mimeData()
            self.original = QMimeData()
            if old:
                for fmt in old.formats():
                    self.original.setData(fmt, old.data(fmt))
                if old.hasImage():
                    self.original.setImageData(cb.image())
            self.sequence = self.native.clipboard_sequence()
            try:
                if self.kind == "selection_unity_paths":
                    from unity_actions import copy_asset_paths
                    copy_asset_paths(self.window, self.native)
                else:
                    self.native.send_shortcut(self.window, "Ctrl+C")
            except ValueError as exc:
                self._fail(str(exc))
                return
            self.sent = True
            self.deadline = time.monotonic() + .8
        sequence = self.native.clipboard_sequence()
        if sequence != self.sequence:
            if self.native.clipboard_owner_pid() != self.window.pid:
                self._fail("剪贴板被其他程序更新，已停止读取")
                return
            result = clipboard_context(self.window, files_only=self.kind == "selection_files")
            if self.kind == "selection_files" and not result.files and time.monotonic() < self.deadline:
                return  # Explorer 延迟发布文件列表时，等待完整数据，不把第一帧空数据当成失败。
            result.source = "selection"
            self.active = False
            self.timer.stop()
            # 只恢复本次复制产生的剪贴板，不覆盖期间用户主动复制的新内容。
            if self.original is not None and sequence == self.native.clipboard_sequence():
                QApplication.clipboard().setMimeData(self.original)
            self.original = None
            if self.kind == "selection_files" and not result.files:
                self.failed.emit("未获得选中文件，请在资源管理器中选择后重试")
            elif self.kind == "selection_text" and not result.text.strip():
                self.failed.emit("未获得选中文字，请先选择文字或使用剪贴板动作")
            else:
                self.ready.emit(result)
        elif time.monotonic() > self.deadline:
            self._fail("未取得新的复制内容，请先选择内容或使用剪贴板动作")

    def _fail(self, message):
        self.cancel()
        self.failed.emit(message)

    def cancel(self):
        self.timer.stop()
        self.active = False
        self.original = None
        if self.file_task is not None:
            self.file_task.cancel()

    def close(self):
        self.cancel()
        if self.file_task is not None:
            self.file_task.close()
