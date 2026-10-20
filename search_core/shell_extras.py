"""Shell 图标提取和资源管理器空白处操作；快捷键由 Qt 宿主管理。"""
import ctypes
from ctypes import wintypes
import logging
import os
import queue
import struct
import subprocess
import threading
import time
import zlib

log = logging.getLogger(__name__)


def extract_icon_png(path, size=32):
    """提取 Shell HICON 并转换成 PNG；所有 GDI 资源在 finally 释放。"""
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    class SHFILEINFO(ctypes.Structure):
        _fields_ = [("hIcon", wintypes.HICON), ("iIcon", ctypes.c_int),
            ("dwAttributes", wintypes.DWORD), ("szDisplayName", wintypes.WCHAR * 260),
            ("szTypeName", wintypes.WCHAR * 80)]
    class HEADER(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
            ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("compression", wintypes.DWORD),
            ("image", wintypes.DWORD), ("x", wintypes.LONG), ("y", wintypes.LONG),
            ("used", wintypes.DWORD), ("important", wintypes.DWORD)]
    shell.SHGetFileInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(SHFILEINFO), wintypes.UINT, wintypes.UINT]
    shell.SHGetFileInfoW.restype = ctypes.c_size_t
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    gdi.CreateDIBSection.restype = wintypes.HBITMAP
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi.SelectObject.restype = wintypes.HANDLE
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    user.DestroyIcon.argtypes = [wintypes.HICON]
    user.DrawIconEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.HICON,
        ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.HBRUSH, wintypes.UINT]
    info = SHFILEINFO()
    if not shell.SHGetFileInfoW(path, 0, ctypes.byref(info), ctypes.sizeof(info), 0x100):
        return None
    dc = bitmap = previous = None
    try:
        dc = gdi.CreateCompatibleDC(None)
        header = HEADER(ctypes.sizeof(HEADER), size, -size, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        bitmap = gdi.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        if not dc or not bitmap:
            return None
        previous = gdi.SelectObject(dc, bitmap)
        if not user.DrawIconEx(dc, 0, 0, info.hIcon, size, size, 0, None, 3):
            return None
        raw = ctypes.string_at(bits, size * size * 4)
        pixels = bytearray()
        for row in range(size):
            pixels.append(0)
            for col in range(size):
                b, g, r, a = raw[(row * size + col) * 4:(row * size + col) * 4 + 4]
                # DrawIconEx 的半透明颜色为预乘 alpha，PNG 需要还原。
                if a:
                    r, g, b = (min(255, v * 255 // a) for v in (r, g, b))
                pixels.extend((r, g, b, a))
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(pixels))) + chunk(b"IEND", b"")
    finally:
        if previous:
            gdi.SelectObject(dc, previous)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if dc:
            gdi.DeleteDC(dc)
        user.DestroyIcon(info.hIcon)


class ExplorerGesture:
    """鼠标钩子只收集坐标，后台用 UI Automation 判断空白区域。"""
    def __init__(self, callback):
        self.callback = callback
        self.enabled = True
        self.middle_enabled = True
        self.events = queue.Queue(maxsize=4)
        self.stop_event = threading.Event()
        self.thread_id = 0
        self.last_click = (0, 0, 0, 0)
        self.error = ""

    def start(self):
        threading.Thread(target=self._hook, daemon=True, name="LumiPinExplorerMouse").start()
        threading.Thread(target=self._worker, daemon=True, name="LumiPinExplorerHitTest").start()

    def _hook(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32")
        self.thread_id = kernel.GetCurrentThreadId()
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        class MOUSE(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]
        user.WindowFromPoint.argtypes = [wintypes.POINT]
        user.WindowFromPoint.restype = wintypes.HWND
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user.SetWindowsHookExW.argtypes = [ctypes.c_int, proc_type, wintypes.HINSTANCE, wintypes.DWORD]
        user.SetWindowsHookExW.restype = wintypes.HHOOK
        user.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user.CallNextHookEx.restype = ctypes.c_ssize_t
        user.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        hook = None
        def handler(code, wp, lp):
            try:
                if code >= 0 and self.enabled and (wp == 0x201 or (wp == 0x207 and self.middle_enabled)):
                    event = ctypes.cast(lp, ctypes.POINTER(MOUSE)).contents
                    if not event.flags & 2:
                        point = event.pt
                        hwnd = user.GetAncestor(user.WindowFromPoint(point), 2)
                        name = ctypes.create_unicode_buffer(128)
                        user.GetClassNameW(hwnd, name, 128)
                        if name.value in ("CabinetWClass", "ExploreWClass"):
                            now = time.monotonic()
                            last_time, lx, ly, last_hwnd = self.last_click
                            double = wp == 0x201 and hwnd == last_hwnd and 0 < now-last_time <= user.GetDoubleClickTime()/1000 and abs(lx-point.x) <= 4 and abs(ly-point.y) <= 4
                            self.last_click = (0 if double else now, point.x, point.y, hwnd)
                            if wp == 0x207 or double:
                                try:
                                    self.events.put_nowait((point.x, point.y, hwnd))
                                except queue.Full:
                                    pass
            except Exception:
                log.exception("Explorer 鼠标事件失败")
            return user.CallNextHookEx(hook, code, wp, lp)
        self.proc = proc_type(handler)
        hook = user.SetWindowsHookExW(14, self.proc, None, 0)
        if not hook:
            self.error = str(ctypes.WinError(ctypes.get_last_error()))
            return
        msg = wintypes.MSG()
        try:
            while not self.stop_event.is_set() and user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user.TranslateMessage(ctypes.byref(msg))
                user.DispatchMessageW(ctypes.byref(msg))
        finally:
            user.UnhookWindowsHookEx(hook)

    def _worker(self):
        while not self.stop_event.is_set():
            try:
                x, y, hwnd = self.events.get(timeout=.2)
            except queue.Empty:
                continue
            # 只接受列表背景，文件项、导航树、地址栏、滚动条均不触发。
            command = f"""Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
$e=[System.Windows.Automation.AutomationElement]::FromPoint([System.Windows.Point]::new({x},{y}))
$c=$e.Current
if (($c.ControlType -eq [System.Windows.Automation.ControlType]::List) -or (($c.ControlType -eq [System.Windows.Automation.ControlType]::Pane) -and ($c.ClassName -eq 'UIItemsView'))) {{ 'BLANK' }}
"""
            try:
                result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                    capture_output=True, text=True, timeout=3, creationflags=0x08000000)
                if result.returncode == 0 and result.stdout.strip() == "BLANK" and self.enabled and not self.stop_event.is_set():
                    self.callback(x, y, hwnd)
            except (OSError, subprocess.TimeoutExpired):
                log.debug("Explorer 空白区域识别超时或不可用")

    def stop(self):
        self.stop_event.set()
        if self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x12, 0, 0)
