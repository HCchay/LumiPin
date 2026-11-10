"""独立输入钩子进程：只用 ctypes 与标准库，不导入 Qt / numpy。

职责：
- 在同一线程安装 WH_KEYBOARD_LL 与 WH_MOUSE_LL，回调内只做轻量判断，事件投递到有上限的队列；
- 发送线程把事件、心跳（回调耗时 P50 / P99 / 最大值、丢弃数、重装次数）写入命名管道；
- 主线程接收主进程同步过来的状态（动作台是否可用 / 是否可见 / 侧键配置等）；
- watchdog 检测"进程还活着，但钩子已被系统静默移除"的情况并自动重装；
  前台或光标下是更高权限（UIPI）窗口、锁屏等情况，输入本来就不经过钩子，不据此判定；
- 父进程退出时立即自行退出。

启动方式（由 input_hook_client 负责）：
    python input_hook_host.py --parent <PID> --address \\\\.\\pipe\\lumipin-input-... --log <path>
认证密钥通过环境变量 LUMIPIN_HOOK_KEY（hex）传入，不出现在命令行中。
"""
import argparse
import ctypes
from ctypes import wintypes
import logging
import os
import queue
import sys
import threading
import time
from multiprocessing.connection import Listener

from input_gestures import (
    MOUSE_EVENT_NAMES, MouseGesture, DoubleCtrlDetector, LatencyRing, mouse_button_name,
)

log = logging.getLogger("lumipin.input_hook_host")

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_QUIT = 0x0012
LLMHF_INJECTED, LLMHF_LOWER_IL_INJECTED = 0x1, 0x2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_INTEGRITY_LEVEL = 25  # TOKEN_INFORMATION_CLASS.TokenIntegrityLevel
MEDIUM_INTEGRITY = 0x2000

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class INPUTUNION(ctypes.Union):
    _fields_ = [("keyboard", KEYBDINPUT), ("mouse", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("type", wintypes.DWORD), ("value", INPUTUNION)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _bind():
    """集中声明 Win32 签名，避免 64 位句柄被截断。"""
    for name, args, result in (
        ("SetWindowsHookExW", [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD], wintypes.HHOOK),
        ("CallNextHookEx", [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM], ctypes.c_ssize_t),
        ("UnhookWindowsHookEx", [wintypes.HHOOK], wintypes.BOOL),
        ("GetMessageW", [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT], wintypes.BOOL),
        ("PeekMessageW", [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT], wintypes.BOOL),
        ("PostThreadMessageW", [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
        ("MsgWaitForMultipleObjects", [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD, wintypes.DWORD], wintypes.DWORD),
        ("TranslateMessage", [ctypes.POINTER(wintypes.MSG)], wintypes.BOOL),
        ("DispatchMessageW", [ctypes.POINTER(wintypes.MSG)], ctypes.c_ssize_t),
        ("WindowFromPoint", [wintypes.POINT], wintypes.HWND),
        ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
        ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetForegroundWindow", [], wintypes.HWND),
        ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        ("GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetAsyncKeyState", [ctypes.c_int], ctypes.c_short),
        ("SendInput", [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int], wintypes.UINT),
        ("GetLastInputInfo", [ctypes.POINTER(LASTINPUTINFO)], wintypes.BOOL),
        ("GetCursorPos", [ctypes.POINTER(wintypes.POINT)], wintypes.BOOL),
        ("OpenDesktopW", [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("SetThreadDesktop", [wintypes.HANDLE], wintypes.BOOL),
    ):
        fn = getattr(user32, name)
        fn.argtypes, fn.restype = args, result
    for name, args, result in (
        ("GetTickCount", [], wintypes.DWORD),
        ("GetCurrentThreadId", [], wintypes.DWORD),
        ("GetCurrentProcess", [], wintypes.HANDLE),
        ("SetPriorityClass", [wintypes.HANDLE, wintypes.DWORD], wintypes.BOOL),
        ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        ("QueryFullProcessImageNameW", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ("CreateEventW", [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
        ("SetEvent", [wintypes.HANDLE], wintypes.BOOL),
    ):
        fn = getattr(kernel32, name)
        fn.argtypes, fn.restype = args, result
    for name, args, result in (
        ("OpenProcessToken", [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL),
        ("GetTokenInformation", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("GetSidSubAuthorityCount", [ctypes.c_void_p], ctypes.POINTER(ctypes.c_ubyte)),
        ("GetSidSubAuthority", [ctypes.c_void_p, wintypes.DWORD], ctypes.POINTER(wintypes.DWORD)),
    ):
        fn = getattr(advapi32, name)
        fn.argtypes, fn.restype = args, result


def tick_age(now, then):
    """GetTickCount 约 49.7 天回绕一次，按 32 位无符号差值计算"距今毫秒数"。"""
    return (now - then) & 0xFFFFFFFF


def hooks_look_removed(now, last_input, kb_tick, mouse_tick, cursor_moved, grace_ms=3000):
    """判断钩子是否可能已被系统静默移除（纯函数，便于测试）。

    - 最近一次系统输入比两个钩子的最后回调都新 grace_ms 以上：说明这次输入没被任何钩子看到；
    - 光标已移动、且最近输入比鼠标钩子最后回调新 grace_ms 以上：鼠标钩子大概率失效。
      （只看光标会把 SetCursorPos 这类程序移动光标误判为失效，所以必须同时满足输入时间条件。）
    """
    input_age = tick_age(now, last_input)
    kb_age, mouse_age = tick_age(now, kb_tick), tick_age(now, mouse_tick)
    if input_age + grace_ms < min(kb_age, mouse_age):
        return "input_missed"
    if cursor_moved and input_age + grace_ms < mouse_age:
        return "mouse_missed"
    return ""


def newer_tick(now, *ticks):
    """返回距 now 最近的一个 GetTickCount 值（按回绕后的毫秒差比较）。"""
    return min(ticks, key=lambda tick: tick_age(now, tick))


def input_hidden_from_hooks(own_level, level):
    """UIPI：普通权限进程的低级钩子看不到发往更高完整性级别窗口的输入（纯函数，便于测试）。

    读不到级别（如受保护进程）时按"看不到"处理：宁可少判一次，也不在用户操作时反复重装。
    """
    return level is None or level > own_level


def process_integrity(pid):
    """读取进程令牌的完整性级别 RID（低 0x1000 / 中 0x2000 / 高 0x3000 / 系统 0x4000），失败返回 None。"""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            raw = (ctypes.c_byte * 256)()
            need = wintypes.DWORD()
            if not advapi32.GetTokenInformation(token, TOKEN_INTEGRITY_LEVEL, raw, ctypes.sizeof(raw),
                                                ctypes.byref(need)):
                return None
            # TOKEN_MANDATORY_LABEL 开头是指向同一缓冲区内 SID 的指针，SID 的最后一个子授权就是级别。
            sid = ctypes.cast(raw, ctypes.POINTER(ctypes.c_void_p))[0]
            count = advapi32.GetSidSubAuthorityCount(sid)[0]
            if not count:
                return None
            return int(advapi32.GetSidSubAuthority(sid, count - 1)[0])
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(handle)


def process_exe(pid):
    """返回进程映像文件名（小写），失败返回空串。"""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return os.path.basename(buffer.value).casefold()
        return ""
    finally:
        kernel32.CloseHandle(handle)


class HookHost:
    def __init__(self, parent_pid, address, authkey, main_pid=None):
        self.parent_pid = parent_pid
        self.main_pid = main_pid or parent_pid
        self.address = address
        self.authkey = authkey
        # state 为 None 时一律放行，直到主进程第一次同步状态。
        self.state = None
        self.events = queue.Queue(maxsize=256)
        self.dropped = 0
        self.reinstalls = 0
        self.kb_latency = LatencyRing()
        self.mouse_latency = LatencyRing()
        self.gesture = MouseGesture()
        self.detector = DoubleCtrlDetector()
        self.source = (0, 0, "", "")
        self._exe_cache = (None, "")
        now = kernel32.GetTickCount()
        self.kb_tick = self.mouse_tick = now
        self.mouse_point = (0, 0)
        self.hook_thread_id = 0
        self.kb_hook = None
        self.mouse_hook = None
        self.hooks_ready = threading.Event()
        self.stopping = threading.Event()
        self._commands = []
        self._command_lock = threading.Lock()
        self._command_event = kernel32.CreateEventW(None, False, False, None)  # 自动复位
        self.conn = None
        self._stall_ms = int(os.environ.get("LUMIPIN_HOOK_TEST_STALL_MS", "0") or 0)
        self._stall_after = time.monotonic() + 1.0
        # 权限隔离（UIPI）：用于排除"输入发往更高权限窗口、本来就不经过钩子"的情况，仅 watchdog 线程使用。
        self.own_level = None
        self._level_memo = {}
        # 离开这类窗口后的判定基准：基准时刻、当时的光标位置、上一次采样是否仍处于隐藏状态。
        # 一直保留到鼠标钩子在基准之后看到输入为止（之后基准不再影响判定）。
        self._hidden_tick = None
        self._hidden_point = None
        self._hidden_active = False
        self._hidden_logged = set()
        self._hidden_failed = False
        self._kb_proc = HOOKPROC(self._keyboard_guarded)
        self._mouse_proc = HOOKPROC(self._mouse_guarded)

    # ------------------------------------------------------------------ 事件队列
    def emit(self, message):
        """回调内只投递、不等待管道；队列满时丢弃最旧的一条并计数。"""
        try:
            self.events.put_nowait(message)
        except queue.Full:
            try:
                self.events.get_nowait()
            except queue.Empty:
                pass
            self.dropped += 1
            try:
                self.events.put_nowait(message)
            except queue.Full:
                self.dropped += 1

    # ------------------------------------------------------------------ 窗口快照
    def _snapshot(self):
        hwnd = user32.GetForegroundWindow() or 0
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid = pid.value
        identity, exe = self._exe_cache
        if identity != (hwnd, pid):
            exe = process_exe(pid)
            self._exe_cache = ((hwnd, pid), exe)
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title, 512)
        return (int(hwnd), pid, exe, title.value)

    @staticmethod
    def _modifiers_down():
        return any(user32.GetAsyncKeyState(k) & 0x8000 for k in (0x10, 0x11, 0x12, 0x5B, 0x5C))

    @staticmethod
    def replay_right():
        events = (INPUT * 2)(INPUT(type=0, mouse=MOUSEINPUT(flags=0x8)),
                             INPUT(type=0, mouse=MOUSEINPUT(flags=0x10)))
        user32.SendInput(2, events, ctypes.sizeof(INPUT))

    # ------------------------------------------------------------------ 鼠标回调
    def _mouse_guarded(self, code, message, pointer):
        started = time.perf_counter_ns()
        try:
            if code >= 0 and self._mouse(message, pointer):
                return 1
        except Exception:
            log.exception("鼠标钩子回调失败")
        finally:
            self.mouse_latency.add((time.perf_counter_ns() - started) // 1000)
        return user32.CallNextHookEx(None, code, message, pointer)

    def _mouse(self, message, pointer):
        """返回 True 表示吞掉该事件。逻辑与 action_mouse.PanelMouseHook 保持一致。"""
        self.mouse_tick = kernel32.GetTickCount()
        event = ctypes.cast(pointer, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        point = (event.pt.x, event.pt.y)
        self.mouse_point = point
        if self._stall_ms and time.monotonic() > self._stall_after:
            # 仅测试用：卡住一次，让系统按超时规则移除钩子，用来验证 watchdog 能否自动重装。
            stall, self._stall_ms = self._stall_ms, 0
            time.sleep(stall / 1000.0)
        state = self.state
        if state is None:
            return False
        panel = state.get("panel")
        swallow = False
        if panel is not None and message == 0x20A and self._wheel_to_panel(panel, event):
            return True
        if panel is not None and not (message == 0x200 and not self.gesture.right):
            swallow = self._panel(panel, state.get("main_pid", self.main_pid), message, event, point)
        if not swallow and message == 0x207:
            explorer = state.get("explorer")
            if explorer and explorer.get("enabled") and explorer.get("middle_enabled") \
                    and not event.flags & LLMHF_LOWER_IL_INJECTED:
                hwnd = user32.GetAncestor(user32.WindowFromPoint(event.pt), 2)
                name = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, name, 128)
                if name.value in ("CabinetWClass", "ExploreWClass"):
                    self.emit(("explorer_middle", point[0], point[1], int(hwnd or 0)))
        return swallow

    def _wheel_to_panel(self, panel, event):
        """系统把滚轮发给焦点窗口时，不抢焦点的轮盘自己收不到滚轮：落在轮盘上的滚轮转交主进程翻页。"""
        target = int(panel.get("wheel_target") or 0)
        if not target or not panel.get("panel_visible"):
            return False
        if int(user32.GetAncestor(user32.WindowFromPoint(event.pt), 2) or 0) != target:
            return False
        self.emit(("wheel", ctypes.c_short(event.mouseData >> 16).value))
        return True

    def _panel(self, panel, main_pid, message, event, point):
        if event.flags & LLMHF_INJECTED:  # 合成输入（包括补发普通右键）不再参与识别。
            return False
        name = MOUSE_EVENT_NAMES.get(message, "")
        button = mouse_button_name(message, event.mouseData)
        visible = bool(panel.get("panel_visible"))
        if visible and message in (0x201, 0x204):
            self.emit(("outside", point))
        settings = panel.get("settings") or {}
        allowed, drag_allowed = bool(panel.get("enabled")), True
        if name.endswith("_down"):
            self.source = self._snapshot()
            pid, exe = self.source[1], self.source[2]
            allowed = allowed and (pid != main_pid or visible)
            drag_allowed = (pid != main_pid and not self._modifiers_down()
                            and exe not in settings.get("drag_exclude", ()))
        swallow, signals = self.gesture.feed(name, point, button, settings, allowed, drag_allowed)
        for signal in signals:
            if signal == "open":
                self.emit(("open", self.source, point))
            elif signal == "release":
                self.emit(("release", point))
            else:
                self.replay_right()
        return swallow

    # ------------------------------------------------------------------ 键盘回调
    def _keyboard_guarded(self, code, message, pointer):
        started = time.perf_counter_ns()
        try:
            if code >= 0 and pointer:
                self.kb_tick = kernel32.GetTickCount()
                state = self.state
                keyboard = state.get("keyboard") if state else None
                if keyboard and (keyboard.get("enabled") or keyboard.get("ctrl_g")):
                    vk = ctypes.cast(pointer, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents.vkCode
                    result = self.detector.feed(message, vk)
                    if result == "double_ctrl":
                        self.emit(("double_ctrl",))
                    elif result == "ctrl_g" and keyboard.get("ctrl_g"):
                        self.emit(("ctrl_g",))
        except Exception:
            log.exception("键盘钩子回调失败")
        finally:
            self.kb_latency.add((time.perf_counter_ns() - started) // 1000)
        # 键盘事件从不吞掉。
        return user32.CallNextHookEx(None, code, message, pointer)

    # ------------------------------------------------------------------ 钩子线程
    def _install(self):
        self.kb_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc, None, 0)
        if not self.kb_hook:
            log.error("键盘钩子注册失败：%s", ctypes.WinError(ctypes.get_last_error()))
        self.mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, None, 0)
        if not self.mouse_hook:
            log.error("鼠标钩子注册失败：%s", ctypes.WinError(ctypes.get_last_error()))

    def _uninstall(self):
        """卸载两个钩子，返回卸载失败的钩子名称（便于在日志里区分"真被移除"与"其实仍有效"）。"""
        failed = []
        for attr, label in (("kb_hook", "键盘"), ("mouse_hook", "鼠标")):
            hook = getattr(self, attr)
            if hook:
                # 已被系统移除的句柄卸载会失败，忽略即可。
                if not user32.UnhookWindowsHookEx(hook):
                    failed.append(label)
            setattr(self, attr, None)
        return failed

    def command(self, name):
        """向钩子线程下达指令（reinstall / test_drop / quit）。

        用内核事件对象唤醒，而不是 PostThreadMessage：后者跨桌面投递会失败，
        钩子线程绑定到 Default 桌面后，其他线程可能仍在启动桌面上。
        """
        with self._command_lock:
            self._commands.append(name)
        kernel32.SetEvent(self._command_event)

    def _apply_commands(self):
        with self._command_lock:
            commands, self._commands = self._commands, []
        for name in commands:
            if name == "quit":
                return False
            if name == "test_drop" and self.mouse_hook:
                # 仅测试用：卸载鼠标钩子但保留句柄，模拟"系统静默移除、进程无感知"。
                user32.UnhookWindowsHookEx(self.mouse_hook)
                log.info("测试：已模拟鼠标钩子被系统静默移除")
            elif name == "reinstall":
                failed = self._uninstall()
                self._install()
                now = kernel32.GetTickCount()
                self.kb_tick = self.mouse_tick = now
                point = wintypes.POINT()
                if user32.GetCursorPos(ctypes.byref(point)):
                    self.mouse_point = (point.x, point.y)
                self.reinstalls += 1
                log.warning("检测到输入钩子可能被系统移除，已重新注册（第 %d 次；旧句柄卸载失败：%s）",
                            self.reinstalls, "、".join(failed) or "无")
        return True

    def hook_thread(self):
        attach_default_desktop()
        self.hook_thread_id = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # 先建立消息队列。
        self._install()
        self.hooks_ready.set()
        handles = (wintypes.HANDLE * 1)(self._command_event)
        try:
            running = True
            while running:
                # 低级钩子回调依赖本线程的消息泵；同时等待指令事件。
                result = user32.MsgWaitForMultipleObjects(1, handles, False, 0xFFFFFFFF, 0x04FF)  # QS_ALLINPUT
                if result == 0:
                    running = self._apply_commands()
                    continue
                while running and user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                    if msg.message == WM_QUIT:
                        running = False
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._uninstall()
            if self.gesture.right and not self.gesture.right[1]:
                self.replay_right()
            self.gesture.right = None

    # ------------------------------------------------------------------ 权限隔离（UIPI）
    def _own_level(self):
        if self.own_level is None:
            self.own_level = process_integrity(os.getpid()) or MEDIUM_INTEGRITY
        return self.own_level

    def _window_level(self, hwnd):
        """返回 (PID, 完整性级别)；按 (窗口, PID) 缓存，避免每秒重复打开进程。"""
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        key = (int(hwnd), pid.value)
        if key not in self._level_memo:
            if len(self._level_memo) >= 64:
                self._level_memo.clear()
            self._level_memo[key] = process_integrity(pid.value) if pid.value else None
        return pid.value, self._level_memo[key]

    def _input_hidden(self):
        """当前输入是否可能不经过本进程的钩子；是则返回 (位置, PID, 级别)，否则返回 None。

        - 前台为空：锁屏、UAC 安全桌面等，输入发生在别的桌面上；
        - 前台窗口（键盘输入）或光标下窗口（鼠标输入）属于更高完整性级别的进程，
          如以管理员身份运行的游戏、任务管理器：UIPI 不把这部分输入交给普通权限进程的
          低级钩子，但 GetLastInputInfo 照样会更新。
        """
        try:
            own = self._own_level()
            hwnd = user32.GetForegroundWindow() or 0
            if not hwnd:
                return ("前台", 0, None)
            pid, level = self._window_level(hwnd)
            if input_hidden_from_hooks(own, level):
                return ("前台", pid, level)
            point = wintypes.POINT()
            if user32.GetCursorPos(ctypes.byref(point)):
                under = user32.WindowFromPoint(point) or 0
                if under:
                    pid, level = self._window_level(under)
                    if input_hidden_from_hooks(own, level):
                        return ("光标下", pid, level)
        except Exception:
            if not self._hidden_failed:
                self._hidden_failed = True
                log.exception("读取窗口完整性级别失败，按原规则判断钩子状态")
        return None

    def _removal_reason(self, now, last_input, moved, point=None):
        """在 hooks_look_removed 的基础上，排除"输入本来就不经过钩子"的情况，返回判定原因。

        不排除的话，用户在管理员权限窗口里操作时，watchdog 会每 10 秒误判一次并重装钩子。
        point 为本次采样的光标位置（watchdog 传入，省略时沿用传入的 moved）。
        """
        hidden = self._input_hidden()
        if hidden:
            # 这段时间的输入不经过钩子：把本次采样记为基准，离开后只按基准之后的输入判断。
            self._hidden_tick, self._hidden_active = now, True
            if point is not None:
                self._hidden_point = point
            if hooks_look_removed(now, last_input, self.kb_tick, self.mouse_tick, moved):
                self._log_hidden(hidden)
            return ""
        if self._hidden_active:
            # 刚离开：上一次采样到真正离开之间的输入（含切换窗口的按键、鼠标移动）同样没经过钩子，
            # 基准顺延到离开后的第一次采样。
            self._hidden_tick, self._hidden_active = now, False
            if point is not None:
                self._hidden_point = point
        kb_tick, mouse_tick = self.kb_tick, self.mouse_tick
        if self._hidden_tick is not None:
            if newer_tick(now, mouse_tick, self._hidden_tick) != self._hidden_tick:
                # 鼠标钩子在基准之后已看到输入：基准不再影响判定（键盘一侧也已被更新的鼠标时刻覆盖），清除。
                # 不按时长清除：离开后长时间无操作时，GetLastInputInfo 仍停留在隐藏期间的输入上，
                # 改回旧的钩子时刻比较会误判为"输入被漏看"。
                self._hidden_tick = self._hidden_point = None
            else:
                kb_tick = newer_tick(now, kb_tick, self._hidden_tick)
                mouse_tick = self._hidden_tick
                if point is not None and self._hidden_point is not None:
                    # 鼠标钩子在基准之后还没看到输入：光标是否移动以基准时的位置为准，
                    # 避免把隐藏期间（钩子看不到）的移动，算成离开后只用键盘时鼠标钩子漏看。
                    moved = point != self._hidden_point
        return hooks_look_removed(now, last_input, kb_tick, mouse_tick, moved)

    def _log_hidden(self, hidden):
        """同一进程只记录一次，避免长时间停留在这类窗口时刷屏。"""
        where, pid, level = hidden
        if pid in self._hidden_logged:
            return
        if len(self._hidden_logged) >= 64:
            self._hidden_logged.clear()
        self._hidden_logged.add(pid)
        if not pid:
            log.info("前台窗口为空（锁屏或安全桌面），这段时间的输入不经过钩子，暂不判定钩子失效")
            return
        log.info("%s窗口所属进程 %s（PID %d，完整性级别 %s）权限高于本进程（%#x），其输入不经过钩子，暂不判定钩子失效",
                 where, process_exe(pid) or "未知", pid, "未知" if level is None else hex(level), self._own_level())

    # ------------------------------------------------------------------ 监视线程
    def watchdog(self):
        last_reinstall = 0.0
        suspect = 0
        info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        point = wintypes.POINT()
        drop_ms = int(os.environ.get("LUMIPIN_HOOK_TEST_DROP_MS", "0") or 0)
        drop_at = time.monotonic() + drop_ms / 1000.0 if drop_ms else 0
        # 与钩子线程处于同一桌面，GetLastInputInfo / GetCursorPos 读到的才是同一套输入。
        attach_default_desktop()
        while not self.stopping.wait(1.0):
            if drop_at and time.monotonic() >= drop_at:
                drop_at = 0
                self.command("test_drop")
            if not user32.GetLastInputInfo(ctypes.byref(info)):
                continue
            cursor = (point.x, point.y) if user32.GetCursorPos(ctypes.byref(point)) else None
            moved = cursor is not None and cursor != self.mouse_point
            reason = self._removal_reason(kernel32.GetTickCount(), info.dwTime, moved, cursor)
            missing = not self.kb_hook or not self.mouse_hook
            # 连续两次判定才重装，避免"输入刚发生、回调还没来得及执行"的瞬间误判。
            suspect = suspect + 1 if (reason or missing) else 0
            if suspect >= 2 and time.monotonic() - last_reinstall >= 10.0:
                last_reinstall = time.monotonic()
                suspect = 0
                log.info("触发钩子重装：%s", reason or "注册失败重试")
                self.command("reinstall")

    def parent_monitor(self):
        handle = kernel32.OpenProcess(0x00100000, False, self.parent_pid)  # SYNCHRONIZE
        if not handle:
            log.error("无法监视父进程 %s，直接退出", self.parent_pid)
            self.shutdown(1)
            return
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        log.info("父进程已退出，钩子进程随之退出")
        self.shutdown(0)

    def sender(self):
        last_beat = 0.0
        while not self.stopping.is_set():
            try:
                message = self.events.get(timeout=0.5)
            except queue.Empty:
                message = None
            try:
                if message is not None:
                    self.conn.send(message)
                if time.monotonic() - last_beat >= 2.0:
                    last_beat = time.monotonic()
                    self.conn.send(("heartbeat", self.stats()))
            except (OSError, EOFError, ValueError):
                log.info("管道已断开，钩子进程退出")
                self.shutdown(0)
                return

    def stats(self):
        return {"kb": self.kb_latency.summary(), "mouse": self.mouse_latency.summary(),
                "dropped": self.dropped, "reinstalls": self.reinstalls,
                "hooks": {"kb": bool(self.kb_hook), "mouse": bool(self.mouse_hook)}}

    # ------------------------------------------------------------------ 生命周期
    def shutdown(self, code=0):
        if self.stopping.is_set():
            os._exit(code)
        self.stopping.set()
        self.command("quit")
        # 给钩子线程一点时间卸载钩子、补发未完成的右键。
        deadline = time.monotonic() + 1.0
        while self.hook_thread_id and time.monotonic() < deadline and self._hook_alive():
            time.sleep(0.02)
        logging.shutdown()
        os._exit(code)

    def _hook_alive(self):
        thread = getattr(self, "_hook_thread", None)
        return bool(thread and thread.is_alive())

    def run(self):
        threading.Thread(target=self.parent_monitor, daemon=True, name="ParentMonitor").start()
        self._hook_thread = threading.Thread(target=self.hook_thread, daemon=True, name="InputHooks")
        self._hook_thread.start()
        self.hooks_ready.wait(5.0)
        listener = Listener(self.address, family="AF_PIPE", authkey=self.authkey)
        try:
            self.conn = listener.accept()
        except Exception:
            log.exception("主进程连接失败")
            self.shutdown(1)
        finally:
            listener.close()
        self.conn.send(("hello", {"pid": os.getpid(), "kb": bool(self.kb_hook), "mouse": bool(self.mouse_hook)}))
        threading.Thread(target=self.sender, daemon=True, name="Sender").start()
        threading.Thread(target=self.watchdog, daemon=True, name="HookWatchdog").start()
        while True:
            try:
                message = self.conn.recv()
            except (OSError, EOFError):
                log.info("主进程已关闭管道")
                self.shutdown(0)
                return
            kind = message[0] if isinstance(message, tuple) and message else None
            if kind == "state":
                self.state = message[1]
            elif kind == "quit":
                self.shutdown(0)
                return


def attach_default_desktop():
    """绑定到交互式桌面 WinSta0\\Default，避免从隔离环境启动时钩子落在虚拟桌面。"""
    try:
        desk = user32.OpenDesktopW("Default", 0, False, 0x01FF)
        if desk:
            return bool(user32.SetThreadDesktop(desk))
    except Exception:
        pass
    return False


def _setup_logging(path):
    if not path:
        logging.basicConfig(level=logging.WARNING)
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > 1024 * 1024:
            os.replace(path, path + ".1")
    except OSError:
        pass
    logging.basicConfig(filename=path, level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s [host %(process)d] %(levelname)s %(message)s")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", type=int, required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--log", default="")
    args = parser.parse_args(argv)
    _setup_logging(args.log)
    key = os.environ.pop("LUMIPIN_HOOK_KEY", "")
    if not key:
        log.error("缺少认证密钥，退出")
        return 2
    _bind()
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # Per-Monitor V2，与主进程坐标一致
    except Exception:
        pass
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x8000)  # ABOVE_NORMAL
    sys.setswitchinterval(0.002)  # 缩短 GIL 切换间隔，让钩子回调更快拿到执行权
    HookHost(args.parent, args.address, bytes.fromhex(key)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
