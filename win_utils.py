# -*- coding: utf-8 -*-
"""
Windows 原生能力封装。
提供窗口与控件区域探测、置顶、鼠标穿透、录屏排除和全局快捷键。
"""

import ctypes
from ctypes import wintypes
from typing import Callable, Dict, List, Optional, Tuple
from PyQt5.QtCore import QAbstractNativeEventFilter, QRect

user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi
gdi32 = ctypes.windll.gdi32
shcore = ctypes.windll.shcore

# Win32 常量定义
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOZORDER = 0x0004

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

MONITOR_DEFAULTTONEAREST = 2

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_ssize_t, ctypes.c_ssize_t)

_win32_sigs_initialized = False


def _init_win32_signatures() -> None:
    """
    显式声明所有 Win32 / DWM / GDI 函数的 64 位参数与返回值签名，
    彻底防止 64 位 HWND / HMONITOR / HDC 句柄被默认 c_int 截断或负数常量触发 OverflowError。
    """
    global _win32_sigs_initialized
    if _win32_sigs_initialized:
        return

    # 窗口与显示器 API (使用 c_ssize_t 兼容 64 位句柄与 -1/-2 特殊常量)
    user32.IsWindowVisible.argtypes = [ctypes.c_ssize_t]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [ctypes.c_ssize_t]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [ctypes.c_ssize_t, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_ssize_t]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_ssize_t, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [ctypes.c_ssize_t, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.EnumWindows.argtypes = [WNDENUMPROC, ctypes.c_ssize_t]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumChildWindows.argtypes = [ctypes.c_ssize_t, WNDENUMPROC, ctypes.c_ssize_t]
    user32.EnumChildWindows.restype = wintypes.BOOL

    user32.SetWindowPos.argtypes = [
        ctypes.c_ssize_t,
        ctypes.c_ssize_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    user32.GetWindowLongW.argtypes = [ctypes.c_ssize_t, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [ctypes.c_ssize_t, ctypes.c_int, ctypes.c_long]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_ssize_t, wintypes.DWORD]
    user32.SetWindowDisplayAffinity.restype = wintypes.BOOL

    user32.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = ctypes.c_void_p
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [POINT]
    user32.WindowFromPoint.restype = ctypes.c_ssize_t
    user32.GetAncestor.argtypes = [ctypes.c_ssize_t, wintypes.UINT]
    user32.GetAncestor.restype = ctypes.c_ssize_t
    user32.SetForegroundWindow.argtypes = [ctypes.c_ssize_t]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.mouse_event.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    user32.mouse_event.restype = None

    dwmapi.DwmGetWindowAttribute.argtypes = [
        ctypes.c_ssize_t,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    # GDI 抓图 API
    user32.GetDC.restype = ctypes.c_void_p
    user32.GetDC.argtypes = [ctypes.c_ssize_t]
    user32.ReleaseDC.argtypes = [ctypes.c_ssize_t, ctypes.c_void_p]
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.BitBlt.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.restype = wintypes.BOOL

    _win32_sigs_initialized = True


_init_win32_signatures()


def enable_dpi_awareness() -> None:
    """开启 Per-Monitor DPI V2 感知，防止高分屏截图出现坐标偏移或模糊"""
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass


class UiRegionDetector:
    """
    智能窗口与子控件区域探测器
    性能优化版：
    1. 进入截图瞬间仅快照可见顶层窗口矩形 (< 2ms)，不在启动阶段递归遍历全系统数千个子句柄；
    2. 鼠标悬停到某个顶层窗口时，按需懒加载该窗口的子控件列表与窗口标题并做字典缓存，实现 0 卡顿丝滑探测。
    """

    MAX_CHILDREN_PER_WIN = 48

    def __init__(self):
        # 兼容旧接口的列表: [(QRect, title_or_class, is_child, hwnd), ...]
        self.regions: List[Tuple[QRect, str, bool, int]] = []
        self._top_windows: List[Tuple[QRect, int]] = []
        self._child_cache: Dict[int, List[Tuple[QRect, int]]] = {}
        self._title_cache: Dict[int, str] = {}

    @staticmethod
    def _is_top_window_valid(hwnd: int, exclude_hwnds: set) -> bool:
        if hwnd in exclude_hwnds:
            return False
        if not user32.IsWindowVisible(hwnd):
            return False
        if user32.IsIconic(hwnd):
            return False
        cloaked = ctypes.c_int(0)
        res = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        if res == 0 and cloaked.value != 0:
            return False
        return True

    @staticmethod
    def _get_win_rect(hwnd: int, use_dwm: bool = True) -> Optional[QRect]:
        rc = RECT()
        if use_dwm:
            res = dwmapi.DwmGetWindowAttribute(
                hwnd,
                DWMWA_EXTENDED_FRAME_BOUNDS,
                ctypes.byref(rc),
                ctypes.sizeof(rc),
            )
            if res != 0:
                user32.GetWindowRect(hwnd, ctypes.byref(rc))
        else:
            user32.GetWindowRect(hwnd, ctypes.byref(rc))

        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if w <= 10 or h <= 10:
            return None
        return QRect(rc.left, rc.top, w, h)

    def _get_title_and_class(self, hwnd: int) -> str:
        cached = self._title_cache.get(hwnd)
        if cached is not None:
            return cached

        title = ""
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            if 0 < length < 512:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
        except Exception:
            pass

        cls_name = ""
        try:
            cls_buf = ctypes.create_unicode_buffer(96)
            user32.GetClassNameW(hwnd, cls_buf, 96)
            cls_name = cls_buf.value
        except Exception:
            pass

        result = f"{title} [{cls_name}]" if title else (cls_name or "Window")
        self._title_cache[hwnd] = result
        return result

    def snapshot_all_win_rect(self, exclude_hwnds: Optional[set] = None) -> None:
        """
        对应 UiRegionDetector.dll!SnapshotAllWinRect
        极速快照当前桌面所有可见顶层窗口 (< 2ms)，子窗口与标题在鼠标悬停时按需加载。
        """
        if exclude_hwnds is None:
            exclude_hwnds = set()

        self.regions.clear()
        self._top_windows.clear()
        self._child_cache.clear()
        self._title_cache.clear()

        def _enum_top_callback(hwnd: int, lparam: int) -> bool:
            try:
                if not hwnd:
                    return True
                h_int = int(hwnd)
                if not self._is_top_window_valid(h_int, exclude_hwnds):
                    return True
                qrect = self._get_win_rect(h_int, use_dwm=True)
                if qrect is not None:
                    self._top_windows.append((qrect, h_int))
                    self.regions.append((qrect, "", False, h_int))
            except Exception:
                pass
            return True

        cb_top = WNDENUMPROC(_enum_top_callback)
        user32.EnumWindows(cb_top, 0)

    def _get_children_for_top(self, top_hwnd: int, top_rect: QRect) -> List[Tuple[QRect, int]]:
        cached = self._child_cache.get(top_hwnd)
        if cached is not None:
            return cached

        child_list: List[Tuple[QRect, int]] = []
        top_area = top_rect.width() * top_rect.height()

        def _enum_child_callback(ch_hwnd: int, lparam: int) -> bool:
            if len(child_list) >= self.MAX_CHILDREN_PER_WIN:
                return False
            try:
                if not ch_hwnd:
                    return True
                ch_int = int(ch_hwnd)
                if not user32.IsWindowVisible(ch_int):
                    return True
                crect = self._get_win_rect(ch_int, use_dwm=False)
                if crect is not None:
                    intersected = crect.intersected(top_rect)
                    iw, ih = intersected.width(), intersected.height()
                    if iw > 16 and ih > 16 and (iw * ih) < top_area * 0.96:
                        child_list.append((intersected, ch_int))
            except Exception:
                pass
            return True

        try:
            cb_child = WNDENUMPROC(_enum_child_callback)
            user32.EnumChildWindows(top_hwnd, cb_child, 0)
        except Exception:
            pass

        child_list.sort(key=lambda item: item[0].width() * item[0].height())
        self._child_cache[top_hwnd] = child_list
        return child_list

    def get_region_at(self, global_x: int, global_y: int, prefer_top_window: bool = False) -> Tuple[Optional[QRect], str]:
        """
        根据全局物理屏幕坐标返回命中的窗口或子控件区域。
        首先 O(K) 定位包含该点的最顶层窗口，再按需检查其内部子控件。
        """
        for top_rect, top_hwnd in self._top_windows:
            if top_rect.contains(global_x, global_y):
                if not prefer_top_window:
                    for crect, ch_hwnd in self._get_children_for_top(top_hwnd, top_rect):
                        if crect.contains(global_x, global_y):
                            return QRect(crect), self._get_title_and_class(ch_hwnd)
                return QRect(top_rect), self._get_title_and_class(top_hwnd)
        return None, ""


class WindowSystem:
    """
    系统窗口属性工具类
    包含窗口置顶、鼠标穿透、防录屏截屏捕获、光标键盘微调等底层操作。
    """

    @staticmethod
    def set_window_topmost(hwnd: int, topmost: bool) -> None:
        """设置窗口置顶状态"""
        try:
            flag = HWND_TOPMOST if topmost else HWND_NOTOPMOST
            user32.SetWindowPos(
                int(hwnd),
                flag,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    @staticmethod
    def set_window_ignore_mouse(hwnd: int, ignore: bool) -> None:
        """
        设置窗口鼠标穿透
        开启后鼠标点击与滚轮直接穿透窗口落到底层软件上，且不抢占焦点。
        """
        try:
            h = int(hwnd)
            ex_style = user32.GetWindowLongW(h, GWL_EXSTYLE)
            if ignore:
                ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
            else:
                ex_style &= ~WS_EX_TRANSPARENT
            user32.SetWindowLongW(h, GWL_EXSTYLE, ex_style)
        except Exception:
            pass

    @staticmethod
    def set_window_no_activate(hwnd: int, no_activate: bool = True) -> None:
        """设置窗口 WS_EX_NOACTIVATE 样式，使浮动控制栏显示或点击时不抢占底层浏览器焦点"""
        try:
            h = int(hwnd)
            ex_style = user32.GetWindowLongW(h, GWL_EXSTYLE)
            if no_activate:
                ex_style |= WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
            else:
                ex_style &= ~WS_EX_NOACTIVATE
            user32.SetWindowLongW(h, GWL_EXSTYLE, ex_style)
        except Exception:
            pass

    @staticmethod
    def focus_window_at_point(x: int, y: int, exclude_hwnds: Optional[set] = None) -> Optional[int]:
        """将屏幕坐标 (x, y) 下方的底层窗口（如浏览器页面）恢复为前台活动窗口，确保滚轮消息直达网页"""
        try:
            pt = POINT(int(x), int(y))
            hwnd = int(user32.WindowFromPoint(pt) or 0)
            if not hwnd:
                return None
            root_hwnd = int(user32.GetAncestor(hwnd, 2) or hwnd)  # GA_ROOT = 2
            if exclude_hwnds and (hwnd in exclude_hwnds or root_hwnd in exclude_hwnds):
                return None
            user32.SetForegroundWindow(root_hwnd)
            return root_hwnd
        except Exception:
            return None

    @staticmethod
    def send_mouse_wheel_at(
        x: int,
        y: int,
        delta: int = -240,
        target_rect: Optional[QRect] = None,
        exclude_hwnds: Optional[set] = None,
    ) -> None:
        """
        向底层窗口注入硬件级鼠标滚轮事件 (MOUSEEVENTF_WHEEL = 0x0800)。
        若当前鼠标指针不在长截图选区 target_rect 内，则自动将指针移至选区中心 (x, y) 后触发滚动。
        """
        try:
            pt = POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                if target_rect is not None and not target_rect.contains(int(pt.x), int(pt.y)):
                    user32.SetCursorPos(int(x), int(y))
            else:
                user32.SetCursorPos(int(x), int(y))

            WindowSystem.focus_window_at_point(int(x), int(y), exclude_hwnds=exclude_hwnds)
            wheel_dword = ctypes.c_ulong(int(delta) & 0xFFFFFFFF).value
            user32.mouse_event(0x0800, 0, 0, wheel_dword, 0)
        except Exception:
            pass

    @staticmethod
    def set_window_not_record(hwnd: int, exclude: bool) -> bool:
        """
        设置窗口不参与屏幕录制
        开启后该贴图窗口在系统截图或录屏软件中自动隐身。
        """
        try:
            affinity = WDA_EXCLUDEFROMCAPTURE if exclude else WDA_NONE
            res = user32.SetWindowDisplayAffinity(int(hwnd), wintypes.DWORD(affinity))
            return bool(res)
        except Exception:
            return False

    @staticmethod
    def adjust_mouse_by_key(dx: int, dy: int) -> None:
        """
        按像素偏移移动鼠标
        在截图选区阶段使用方向键 1px 像素级微调鼠标指针位置。
        """
        pt = POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            user32.SetCursorPos(pt.x + dx, pt.y + dy)


# 虚拟键码映射表
VK_MAP: Dict[str, int] = {
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
    "ESC": 0x1B,
    "SPACE": 0x20,
}
for c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    VK_MAP[c] = ord(c)
# 与动作台设置支持的 F1–F24 保持一致，兼容鼠标驱动常用的扩展功能键。
VK_MAP.update({f"F{i}": 0x70 + i - 1 for i in range(13, 25)})


class GlobalShortcutManager(QAbstractNativeEventFilter):
    """
    Windows 全局热键管理器
    通过 RegisterHotKey 注册系统级全局快捷键，即使窗口最小化到托盘也能毫秒级响应。
    """

    def __init__(self):
        super().__init__()
        self._callbacks: Dict[int, Callable[[], None]] = {}
        self._next_id = 1001

    def register_shortcut(self, key_seq: str, callback: Callable[[], None]) -> Optional[int]:
        """解析如 'Ctrl+1', 'F1', 'Ctrl+Shift+T' 并注册系统全局热键"""
        if not key_seq:
            return None
        parts = [p.strip().upper() for p in key_seq.split("+") if p.strip()]
        modifiers = MOD_NOREPEAT
        vk = 0
        for part in parts:
            if part in ("CTRL", "CONTROL"):
                modifiers |= MOD_CONTROL
            elif part == "SHIFT":
                modifiers |= MOD_SHIFT
            elif part == "ALT":
                modifiers |= MOD_ALT
            elif part in ("WIN", "META"):
                modifiers |= MOD_WIN
            elif part in VK_MAP:
                vk = VK_MAP[part]

        if vk == 0:
            return None

        hotkey_id = self._next_id
        self._next_id += 1
        ok = user32.RegisterHotKey(None, hotkey_id, modifiers, vk)
        if ok:
            self._callbacks[hotkey_id] = callback
            return hotkey_id
        else:
            print(f"[GlobalShortcutManager] 热键注册失败 (可能已被其他软件占用): {key_seq}")
            return None

    def unregister_all(self) -> None:
        for hotkey_id in list(self._callbacks.keys()):
            try:
                user32.UnregisterHotKey(None, hotkey_id)
            except Exception:
                pass
        self._callbacks.clear()

    def nativeEventFilter(self, event_type, message):
        """拦截 Qt 底层 Windows MSG 消息"""
        if event_type == b"windows_generic_MSG" or event_type == "windows_generic_MSG":
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    hotkey_id = int(msg.wParam)
                    cb = self._callbacks.get(hotkey_id)
                    if cb:
                        cb()
                        return True, 0
            except Exception:
                pass
        return False, 0


def get_virtual_desktop_rect() -> QRect:
    """返回所有显示器拼合后的虚拟桌面矩形（物理像素，可能包含负坐标）"""
    w = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    h = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    if w <= 0 or h <= 0:
        w = user32.GetSystemMetrics(0)
        h = user32.GetSystemMetrics(1)
        return QRect(0, 0, max(1, w), max(1, h))
    return QRect(
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        w,
        h,
    )


def grab_screen_rect(x: int, y: int, w: int, h: int):
    """
    使用 GDI BitBlt 抓取任意全局物理坐标矩形。失败时返回空 QImage。
    """
    import numpy as np
    from PyQt5.QtGui import QImage

    _init_win32_signatures()
    w, h = int(w), int(h)
    if w <= 0 or h <= 0:
        return QImage()

    hdc_screen = user32.GetDC(0)
    if not hdc_screen:
        return QImage()
    hdc_mem = hbmp = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            return QImage()
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            return QImage()
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        if not old_obj:
            return QImage()
        try:
            copied = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, int(x), int(y), SRCCOPY | CAPTUREBLT)
        finally:
            # GetDIBits 要求待读位图已经从设备上下文撤选。
            deselected = gdi32.SelectObject(hdc_mem, old_obj)
        if not copied or not deselected:
            return QImage()

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # 负值表示自上而下的行序
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        bmi_buf = ctypes.create_string_buffer(ctypes.sizeof(BITMAPINFOHEADER) + 16)
        ctypes.memmove(bmi_buf, ctypes.byref(bmi), ctypes.sizeof(BITMAPINFOHEADER))

        pixels = ctypes.create_string_buffer(w * h * 4)
        if gdi32.GetDIBits(hdc_screen, hbmp, 0, h, pixels, bmi_buf, 0) != h:
            return QImage()
    finally:
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        user32.ReleaseDC(0, hdc_screen)

    arr = np.frombuffer(pixels, dtype=np.uint8).reshape((h, w, 4))
    arr[:, :, 3] = 255
    img = QImage(arr.data, w, h, w * 4, QImage.Format_RGB32)
    return img.copy()


def grab_screen_rect_pil(x: int, y: int, w: int, h: int):
    """
    高速屏幕区域抓取（录屏专用）：
    - 使用纯 SRCCOPY 避免 CAPTUREBLT 在 Win10/11 下触发 DWM 同步刷新导致的掉帧与光标闪烁；
    - 直接从 Win32 DIB 缓冲区切片转为 PIL.Image(RGB)，省去 QImage 中转与多次全图内存拷贝。
    """
    import numpy as np
    from PIL import Image

    _init_win32_signatures()
    w = max(1, int(w))
    h = max(1, int(h))

    hdc_screen = user32.GetDC(0)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, int(x), int(y), SRCCOPY)

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # 负值表示自上而下的行序
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        bmi_buf = ctypes.create_string_buffer(ctypes.sizeof(BITMAPINFOHEADER) + 16)
        ctypes.memmove(bmi_buf, ctypes.byref(bmi), ctypes.sizeof(BITMAPINFOHEADER))

        pixels = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, pixels, bmi_buf, 0)
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(0, hdc_screen)

    bgra = np.frombuffer(pixels, dtype=np.uint8).reshape((h, w, 4))
    rgb = np.ascontiguousarray(bgra[:, :, 2::-1])
    return Image.fromarray(rgb, "RGB")


def set_window_virtual_geometry(hwnd: int, x: int, y: int, w: int, h: int, topmost: bool = True) -> None:
    """
    使用 Win32 SetWindowPos 强制将无边框顶层窗口铺满整个多显示器虚拟桌面，
    突破 Qt 默认将窗口限制在单块显示器内的行为。
    """
    try:
        insert_after = HWND_TOPMOST if topmost else HWND_NOTOPMOST
        user32.SetWindowPos(
            int(hwnd),
            insert_after,
            int(x),
            int(y),
            int(w),
            int(h),
            SWP_SHOWWINDOW,
        )
    except Exception:
        pass


def get_monitor_rect_at(global_x: int, global_y: int, work_area: bool = False) -> QRect:
    """根据全局物理坐标获取所在单块显示器的矩形边界（用于防止工具栏或放大镜被双屏接缝切断）"""
    try:
        pt = POINT(int(global_x), int(global_y))
        hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        if hmon:
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                rc = mi.rcWork if work_area else mi.rcMonitor
                w = rc.right - rc.left
                h = rc.bottom - rc.top
                if w > 0 and h > 0:
                    return QRect(rc.left, rc.top, w, h)
    except Exception:
        pass
    return get_virtual_desktop_rect()
