"""侧键按下 / 右键划动唤出；状态机可隔离测试，原始输入仅由钩子线程处理。"""
import ctypes
from ctypes import wintypes
import os
import threading
import logging
from action_context import WindowsInput, WindowContext, INPUT, MOUSEINPUT
# 状态机已移到不依赖 Qt 的 input_gestures，供独立钩子进程复用；这里保留导出，旧的导入路径不变。
from input_gestures import MouseGesture  # noqa: F401
import input_hook_client


class PanelMouseHook:
    def __init__(self, opened, released, failed, outside=lambda point: None, wheel=lambda delta: None):
        # _bridge 必须最先设置：下面给属性赋值时会触发状态同步。
        self._bridge = None
        self.opened, self.released, self.failed = opened, released, failed
        self.outside = outside
        self.wheel = wheel
        self._settings = {}
        self._enabled = True
        self._panel_visible = False
        # 系统把滚轮发给焦点窗口时，落在这个窗口（轮盘）上的滚轮由钩子转交；0 表示不转交。
        self._wheel_target = 0
        self.stopped = threading.Event()
        self.ready = threading.Event()
        self.thread_id = 0
        self.thread = None
        self.gesture = MouseGesture()
        self.source = None

    # 以下四个属性在独立钩子进程模式下需要同步给子进程；值不变时不产生通信。
    @property
    def settings(self):
        return self._settings

    @settings.setter
    def settings(self, value):
        self._settings = value
        self._sync()

    @property
    def enabled(self):
        return self._enabled

    @enabled.setter
    def enabled(self, value):
        if self._enabled != value:
            self._enabled = value
            self._sync()

    @property
    def panel_visible(self):
        return self._panel_visible

    @panel_visible.setter
    def panel_visible(self, value):
        if self._panel_visible != value:
            self._panel_visible = value
            self._sync()

    @property
    def wheel_target(self):
        return self._wheel_target

    @wheel_target.setter
    def wheel_target(self, value):
        value = int(value or 0)
        if self._wheel_target != value:
            self._wheel_target = value
            self._sync()

    def _sync(self):
        bridge = self._bridge
        if bridge is not None:
            bridge.push_state()

    def start(self):
        if self.thread or self._bridge is not None:
            return
        bridge = input_hook_client.shared_bridge()
        if bridge is not None:
            self._bridge = bridge
            if bridge.attach("panel", self):
                return
            self._bridge = None
        self._start_inproc()

    def _start_inproc(self):
        """原有的进程内钩子线程；独立进程不可用或多次异常时回到这里。"""
        if self.thread or self.stopped.is_set():
            return
        self.thread = threading.Thread(target=self._run, daemon=True, name="LumiActionMouse")
        self.thread.start()

    def _on_bridge_event(self, message):
        """独立钩子进程转来的事件，在桥接接收线程中调用（与原钩子线程一样只发 Qt 信号）。"""
        kind = message[0]
        if kind == "open":
            self.source = WindowContext(*message[1])
            self.opened(self.source, tuple(message[2]))
        elif kind == "release":
            self.released(tuple(message[1]))
        elif kind == "outside":
            self.outside(tuple(message[1]))
        elif kind == "wheel":
            self.wheel(int(message[1]))

    def _run(self):
        native = WindowsInput()
        user, kernel = native.user, native.kernel
        self.thread_id = kernel.GetCurrentThreadId()
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        class MOUSE(ctypes.Structure):
            _fields_ = [("point", wintypes.POINT), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]
        user.SetWindowsHookExW.argtypes = [ctypes.c_int, proc_type, wintypes.HINSTANCE, wintypes.DWORD]
        user.SetWindowsHookExW.restype = wintypes.HHOOK
        user.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user.CallNextHookEx.restype = ctypes.c_ssize_t
        user.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        hook = None
        def replay_right():
            events = (INPUT * 2)(INPUT(type=0, mouse=MOUSEINPUT(flags=0x8)),
                                 INPUT(type=0, mouse=MOUSEINPUT(flags=0x10)))
            user.SendInput(2, events, ctypes.sizeof(INPUT))
        def callback(code, message, pointer):
            if code >= 0:
                if message == 0x200 and not self.gesture.right:
                    return user.CallNextHookEx(hook, code, message, pointer)
                event = ctypes.cast(pointer, ctypes.POINTER(MOUSE)).contents
                target = self._wheel_target
                if message == 0x20A and target and self.panel_visible:
                    # 与独立钩子进程一致：落在轮盘上的滚轮转交给轮盘翻页（合成输入同样转交）。
                    if int(user.GetAncestor(user.WindowFromPoint(event.point), 2) or 0) == target:
                        self.wheel(ctypes.c_short(event.data >> 16).value)
                        return 1
                if not event.flags & 1:  # 合成输入（包括补发普通右键）不再参与识别。
                    names = {0x200: "move", 0x204: "right_down", 0x205: "right_up",
                             0x207: "side_down", 0x208: "side_up",
                             0x20B: "side_down", 0x20C: "side_up"}
                    name = names.get(message, "")
                    button = "middle" if message in (0x207, 0x208) else ("x1" if event.data >> 16 == 1 else "x2")
                    point = (event.point.x, event.point.y)
                    if self.panel_visible and message in (0x201, 0x204):
                        self.outside(point)
                    allowed, drag_allowed = self.enabled, True
                    if name.endswith("_down"):
                        self.source = native.snapshot()
                        allowed = allowed and (self.source.pid != os.getpid() or self.panel_visible)
                        drag_allowed = (self.source.pid != os.getpid() and not native.modifiers_down()
                                        and self.source.executable not in self.settings.get("drag_exclude", ()))
                    swallow, signals = self.gesture.feed(name, point, button, self.settings, allowed, drag_allowed)
                    for signal in signals:
                        if signal == "open":
                            self.opened(self.source, point)
                        elif signal == "release":
                            self.released(point)
                        else:
                            replay_right()
                    if swallow:
                        return 1
            return user.CallNextHookEx(hook, code, message, pointer)
        def guarded(code, message, pointer):
            try:
                return callback(code, message, pointer)
            except Exception:
                logging.exception("动作台鼠标事件处理失败")
                return user.CallNextHookEx(hook, code, message, pointer)
        self.proc = proc_type(guarded)
        message = wintypes.MSG()
        user.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
        hook = user.SetWindowsHookExW(14, self.proc, None, 0)
        self.ready.set()
        if not hook:
            self.failed("鼠标入口注册失败，可先使用快捷键或工作台按钮")
            return
        try:
            while not self.stopped.is_set() and user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user.TranslateMessage(ctypes.byref(message))
                user.DispatchMessageW(ctypes.byref(message))
        finally:
            user.UnhookWindowsHookEx(hook)
            if self.gesture.right and not self.gesture.right[1]:
                replay_right()
            self.gesture.right = None

    def stop(self):
        self.stopped.set()
        bridge, self._bridge = self._bridge, None
        if bridge is not None:
            bridge.detach("panel", self)
        if self.thread_id:
            ctypes.WinDLL("user32").PostThreadMessageW(self.thread_id, 0x12, 0, 0)
