"""捕获调用来源；只有用户选择需要选区的动作后才临时复制，按序列号保护剪贴板。"""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field, replace
import os
import time
from PyQt5.QtCore import QObject, QTimer, QMimeData, pyqtSignal
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication
from background_tasks import LatestTask, check_cancelled


FILE_SELECTION_INPUTS = ("selection_files", "selection_optional_files")
EXPLORER_TAB_CHANGED = "资源管理器标签页已切换，请重新唤出轮盘"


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


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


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
    explorer_tab: int = 0


def bind_explorer_tab(native, window):
    """固定本次动作的 Explorer 标签；旧版 Explorer 或无法识别标签时仍使用顶层窗口。"""
    if window.executable != 'explorer.exe' or window.explorer_tab:
        return window
    tab = native.active_explorer_tab(window.hwnd)
    return replace(window, explorer_tab=tab) if tab else window


def explorer_tab_matches(native, window):
    return not window.explorer_tab or native.active_explorer_tab(window.hwnd) == window.explorer_tab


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
            ("WindowFromPoint", [wintypes.POINT], wintypes.HWND),
            ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            ("MonitorFromWindow", [wintypes.HWND, wintypes.DWORD], wintypes.HMONITOR),
            ("GetMonitorInfoW", [wintypes.HMONITOR, ctypes.c_void_p], wintypes.BOOL),
            ("SystemParametersInfoW", [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT], wintypes.BOOL),
            ("GetAsyncKeyState", [ctypes.c_int], ctypes.c_short),
            ("GetClipboardSequenceNumber", [], wintypes.DWORD),
            ("GetClipboardOwner", [], wintypes.HWND),
            ("SendInput", [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int], wintypes.UINT),
            ("FindWindowExW", [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR], wintypes.HWND),
            ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
            ("IsWindowEnabled", [wintypes.HWND], wintypes.BOOL),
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

    def snapshot(self, hwnd=None):
        hwnd = self.foreground() if hwnd is None else int(hwnd)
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

    def photoshop_window(self):
        """只选择已运行的 PS 主窗口；多个实例时拒绝猜测 COM 将连接哪一个。"""
        windows = []
        hwnd = 0
        for _ in range(64):
            hwnd = int(self.user.FindWindowExW(0, hwnd, 'Photoshop', None) or 0)
            if not hwnd:
                break
            window = self.snapshot(hwnd)
            if window.executable == 'photoshop.exe' and self.user.IsWindowVisible(hwnd):
                windows.append(window)
        if not windows:
            raise ValueError('请先打开 Photoshop 和要置入图片的文档')
        if len({window.pid for window in windows}) != 1:
            raise ValueError('检测到多个 Photoshop 实例，请只保留一个实例后重试')
        return windows[0]

    def valid(self, window):
        return bool(window.hwnd and self.user.IsWindow(window.hwnd) and self.pid(window.hwnd) == window.pid)

    def shares_root_owner(self, window, hwnd):
        """同一程序的独立顶层窗口也要分别处理，只接纳具有同一所有者的弹窗。"""
        if not hwnd or not self.valid(window) or self.pid(hwnd) != window.pid:
            return False
        root_owner = self.user.GetAncestor(window.hwnd, 3)  # GA_ROOTOWNER
        return bool(root_owner and root_owner == self.user.GetAncestor(hwnd, 3))

    def enabled(self, window):
        return bool(self.user.IsWindowEnabled(window.hwnd))

    def restore(self, window):
        if not self.valid(window):
            return False
        if self.foreground() != window.hwnd:
            self._bring_to_front(window.hwnd)
        return self.foreground() == window.hwnd

    def _bring_to_front(self, hwnd):
        """把窗口切回前台：只用 BringWindowToTop + SetForegroundWindow，不再连接输入线程（AttachThreadInput）。

        轮盘不抢焦点后来源窗口通常一直在前台，这里基本不会真正切换；系统不允许时如实返回 False。
        """
        self.user.BringWindowToTop(hwnd)
        self.user.SetForegroundWindow(hwnd)
        return self.foreground() == hwnd

    def wheel_routing(self):
        """读取滚轮路由（SPI_GETMOUSEWHEELROUTING）：2 表示滚轮发给鼠标下的窗口；读取失败返回 None。"""
        value = wintypes.UINT()
        try:
            if self.user.SystemParametersInfoW(0x201C, 0, ctypes.byref(value), 0):
                return int(value.value)
        except (OSError, ctypes.ArgumentError):
            pass
        return None

    def window_class(self, hwnd):
        """窗口类名（诊断日志用）；取不到时返回空字符串。"""
        if not hwnd:
            return ""
        buffer = ctypes.create_unicode_buffer(256)
        try:
            length = self.user.GetClassNameW(hwnd, buffer, 256)
        except (OSError, ctypes.ArgumentError):
            return ""
        return buffer.value[:length] if length > 0 else ""

    def covers_monitor(self, hwnd):
        """窗口是否铺满所在显示器（全屏程序通常如此，诊断日志用）。"""
        if not hwnd:
            return False
        rect = wintypes.RECT()
        info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        try:
            if not self.user.GetWindowRect(hwnd, ctypes.byref(rect)):
                return False
            monitor = self.user.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
            if not monitor or not self.user.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return False
        except (OSError, ctypes.ArgumentError):
            return False
        screen = info.rcMonitor
        return (rect.left <= screen.left and rect.top <= screen.top
                and rect.right >= screen.right and rect.bottom >= screen.bottom)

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

    def _process_image(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ''
        try:
            buffer, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            if self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return os.path.normcase(buffer.value)
            return ''
        finally:
            self.kernel.CloseHandle(handle)

    def clipboard_belongs_to(self, window):
        owner = self.clipboard_owner_pid()
        if owner == window.pid:
            return True
        if window.executable not in ('feishu.exe', 'lark.exe') or not owner:
            return False
        # 不能仅凭同名放行：必须同安装路径、同一应用实例的父子/兄弟进程。
        source_image = self._process_image(window.pid)
        if not source_image or source_image != self._process_image(owner):
            return False
        from process_family import process_snapshot, same_app_family
        return same_app_family(window.pid, owner, window.executable, process_snapshot())

    def prewarm_selection(self):
        """预加载读取资源管理器选区要用的 pywin32 COM 组件，需在后台线程调用。
        只创建一次 Shell.Application 对象并随即释放，不枚举、也不访问任何资源管理器窗口。
        pywin32 首次 import pythoncom 时会在当前线程隐式初始化 COM，且没有配对的释放；
        因此放在用完即退出的独立线程里调用，对其他线程没有影响。"""
        import pythoncom
        import win32com.client
        from win32com.shell import shell  # noqa: F401  多标签窗口按可见标签匹配时要用，顺带加载
        pythoncom.CoInitialize()
        try:
            # 返回的对象不保存，语句结束即释放，早于 CoUninitialize。
            win32com.client.Dispatch("Shell.Application")
        finally:
            pythoncom.CoUninitialize()

    def selected_files(self, window, cancel):
        """后台读取来源 Explorer 的选区，不依赖文件复制的剪贴板格式。"""
        if window.executable != "explorer.exe" or not self.valid(window):
            return None
        import pythoncom
        check_cancelled(cancel)
        window = bind_explorer_tab(self, window)
        if not explorer_tab_matches(self, window):
            return None
        pythoncom.CoInitialize()
        try:
            # COM 对象都在辅助方法里创建，随方法返回一起释放，早于 CoUninitialize。
            paths = self._explorer_selection(window, cancel)
        finally:
            pythoncom.CoUninitialize()
        check_cancelled(cancel)
        return paths if explorer_tab_matches(self, window) else None

    def _explorer_selection(self, window, cancel):
        """在已初始化 COM 的线程里读取来源窗口的选中项；取消时直接返回，不在这里抛出异常。"""
        import pythoncom
        import win32com.client
        errors = (pythoncom.com_error, AttributeError, TypeError, ValueError)
        try:
            views = []
            for view in win32com.client.Dispatch("Shell.Application").Windows():
                try:
                    if int(view.HWND) == window.hwnd:
                        views.append(view)
                except errors:
                    continue  # 已关闭窗口的残留条目读取 HWND 会报错，跳过即可。
            if window.explorer_tab:
                # 每个标签页共用顶层句柄。即使 COM 暂时只枚举到一个视图，也要确认它属于来源标签。
                views = self._tab_views(window.explorer_tab, views)
            if len(views) != 1:
                return None  # 认不准是哪个标签时交给来源窗口复制，不拼接其他标签的选区。
            items = views[0].Document.SelectedItems()
            paths = []
            for index in range(items.Count):
                if cancel is not None and cancel.is_set():
                    return None  # 不在这里抛出取消，避免异常回溯让 COM 对象活到 CoUninitialize 之后。
                item = items.Item(index)
                path = str(item.Path)
                if item.IsFileSystem and os.path.isabs(path):
                    paths.append(os.path.normpath(path))
            return tuple(paths)
        except errors:
            return None

    def _tab_views(self, tab, views):
        """按 IShellBrowser 的窗口句柄匹配本次动作的来源标签。"""
        import pythoncom
        from win32com.shell import shell
        matched = []
        for view in views:
            try:
                browser = view._oleobj_.QueryInterface(pythoncom.IID_IServiceProvider).QueryService(
                    shell.IID_IShellBrowser, shell.IID_IShellBrowser)
                if int(browser.GetWindow()) == tab:
                    matched.append(view)
            except (pythoncom.com_error, AttributeError, TypeError, ValueError):
                continue
        return matched

    def active_explorer_tab(self, hwnd):
        """返回顶层窗口里唯一可见的 ShellTabWindowClass 子窗口；找不到或不唯一时返回 0。"""
        if not hwnd:
            return 0
        visible, child = [], None
        for _ in range(64):
            child = self.user.FindWindowExW(hwnd, child, "ShellTabWindowClass", None)
            if not child:
                break
            if self.user.IsWindowVisible(child):
                visible.append(int(child))
        return visible[0] if len(visible) == 1 else 0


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
        if window.executable in self.TERMINALS and kind != 'selection_optional_text':
            self.failed.emit("终端中请先复制内容，再使用剪贴板动作")
            return
        if not self.native.restore(window):
            self.failed.emit("无法恢复原窗口，未读取选区；请重新唤出面板")
            return
        if window.executable in self.TERMINALS:
            self.ready.emit(ActionContext(window, source='selection'))
            return  # 搜索允许没有选区；终端不发送 Ctrl+C，以免中断命令。
        if kind in FILE_SELECTION_INPUTS:
            window = bind_explorer_tab(self.native, window)
        self.window, self.kind = window, kind
        self.active, self.sent = True, False
        if not self._check_source():
            return
        self.deadline = time.monotonic() + 1.2
        if kind in FILE_SELECTION_INPUTS and hasattr(self.native, "selected_files"):
            if self.file_task is None:
                self.file_task = LatestTask(self, "LumiFileSelection")
                self.file_task.succeeded.connect(self._files_ready)
                self.file_task.failed.connect(lambda message: self._files_ready(None))
            self.file_task.start(lambda cancel: self.native.selected_files(window, cancel))
            return
        self.timer.start()
        self._poll()

    def _files_ready(self, files):
        if not self.active or not self._check_source():
            return
        if files is None:
            self.deadline = time.monotonic() + 1.2
            self.timer.start()
            self._poll()
        elif not files:
            if self.kind == 'selection_optional_files':
                self.active = False
                self.ready.emit(ActionContext(self.window, source='selection'))
            else:
                self._fail("未选中文件，请在资源管理器中选择文件后重试")
        else:
            self.active = False
            self.ready.emit(ActionContext(self.window, files=tuple(files), source="selection"))

    def _poll(self):
        if not self.active or not self._check_source():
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
            if self.window.explorer_tab and not self._check_source():
                return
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
            optional_fast = self.kind == 'selection_optional_text' and self.window.executable not in ('feishu.exe', 'lark.exe')
            self.deadline = time.monotonic() + (.3 if optional_fast else .8)
        sequence = self.native.clipboard_sequence()
        if sequence != self.sequence:
            belongs = (self.native.clipboard_belongs_to(self.window) if hasattr(self.native, 'clipboard_belongs_to')
                       else self.native.clipboard_owner_pid() == self.window.pid)
            # Unity 的原生 Copy Path 会使用无所有者剪贴板，GetClipboardOwner 为 NULL。
            # 只在本次明确调用该命令、来源窗口仍是前台且序列已更新时，校验资源路径后接收。
            unity_ownerless = (not belongs and self.kind == 'selection_unity_paths'
                               and self.window.executable == 'unity.exe'
                               and self.native.clipboard_owner_pid() == 0)
            if unity_ownerless:
                from unity_actions import valid_asset_paths
                mime = QApplication.clipboard().mimeData()
                try:
                    if mime is None or not mime.hasText() or mime.hasUrls():
                        raise ValueError('没有资源路径文本')
                    text = '\n'.join(valid_asset_paths(mime.text()))
                except ValueError:
                    if time.monotonic() < self.deadline:
                        return  # 等待可能的延迟文本；不读取旧内容、不覆盖外部更新。
                    self._fail('未取得 Unity 资源路径，请在 Project 窗口选择资源后重试')
                    return
                if self.native.clipboard_sequence() != sequence:
                    return  # 文本读取期间又被更新，下一帧重新判断来源。
                belongs = True
            if not belongs:
                self._fail("剪贴板被其他程序更新，已停止读取")
                return
            if unity_ownerless:
                result = ActionContext(self.window, text=text)
            elif self.kind == 'selection_optional_text':
                mime = QApplication.clipboard().mimeData()
                text = mime.text() if mime and mime.hasText() and not mime.hasUrls() else ''
                if not text and mime and not mime.hasUrls() and time.monotonic() < self.deadline:
                    return  # 飞书可能先发布剪贴板格式，再由辅助进程补上选中文字。
                result = ActionContext(self.window, text=text)
            else:
                result = clipboard_context(self.window, files_only=self.kind in FILE_SELECTION_INPUTS)
            if self.window.explorer_tab and not self._check_source():
                return
            if self.kind in FILE_SELECTION_INPUTS and not result.files and time.monotonic() < self.deadline:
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
            if self.kind in ('selection_optional_text', 'selection_optional_files'):
                self.timer.stop()
                self.active = False
                self.original = None
                self.ready.emit(ActionContext(self.window, source='selection'))
            else:
                self._fail("未取得新的复制内容，请先选择内容或使用剪贴板动作")

    def _check_source(self):
        if not self.native.valid(self.window) or self.native.foreground() != self.window.hwnd:
            self._fail("原窗口已切换，已停止获取选区")
            return False
        if self.kind in FILE_SELECTION_INPUTS and not explorer_tab_matches(self.native, self.window):
            self._fail(EXPLORER_TAB_CHANGED)
            return False
        return True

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
