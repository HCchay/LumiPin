"""轮盘“不抢焦点”相关的原生辅助。

全屏程序（例如全屏的 Spine）一旦失去前台焦点，往往会切换一次显示状态，
重新得到焦点时再恢复，看起来就是“闪一下”。因此轮盘改为不激活显示：

- ``ensure_no_activate``：给顶层窗口加上 ``WS_EX_NOACTIVATE``，点击轮盘也不会把前台抢过来；
- ``NavigationHotkeys``：轮盘显示期间临时用 ``RegisterHotKey`` 接管 Esc / Enter / 方向键 /
  PageUp / PageDown，隐藏时立刻释放，其余按键（字母、空格等）继续交给原程序。
"""

from __future__ import annotations

import ctypes
import logging
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QGuiApplication

log = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000

# 热键 id 段：应用程序可用范围是 0x0000~0xBFFF，全局快捷键从 1001 起，这里单独占用 0xB100 起的一小段。
HOTKEY_BASE = 0xB100

# (虚拟键, 是否加 MOD_NOREPEAT, 对应的 Qt 键)
# Esc / Enter 只触发一次，避免按住时连续执行；方向键与翻页允许按住连发。
NAVIGATION_KEYS = (
    (0x1B, True, Qt.Key_Escape),
    (0x0D, True, Qt.Key_Return),
    (0x25, False, Qt.Key_Left),
    (0x26, False, Qt.Key_Up),
    (0x27, False, Qt.Key_Right),
    (0x28, False, Qt.Key_Down),
    (0x21, False, Qt.Key_PageUp),
    (0x22, False, Qt.Key_PageDown),
)

_USER32 = None


def _load_user32():
    """单独加载一份 user32，避免改动全局 ``ctypes.windll.user32`` 上其他模块设置的 argtypes。"""
    global _USER32
    if _USER32 is None and sys.platform == "win32":
        from ctypes import wintypes

        dll = ctypes.WinDLL("user32", use_last_error=True)
        dll.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        dll.RegisterHotKey.restype = wintypes.BOOL
        dll.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        dll.UnregisterHotKey.restype = wintypes.BOOL
        dll.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, *([ctypes.c_int] * 4), wintypes.UINT]
        dll.SetWindowPos.restype = wintypes.BOOL
        dll.GetForegroundWindow.argtypes = []
        dll.GetForegroundWindow.restype = wintypes.HWND
        dll.SetForegroundWindow.argtypes = [wintypes.HWND]
        dll.SetForegroundWindow.restype = wintypes.BOOL
        long_ptr = ctypes.c_ssize_t
        getter = getattr(dll, "GetWindowLongPtrW", None) or dll.GetWindowLongW
        setter = getattr(dll, "SetWindowLongPtrW", None) or dll.SetWindowLongW
        getter.argtypes = [wintypes.HWND, ctypes.c_int]
        getter.restype = long_ptr
        setter.argtypes = [wintypes.HWND, ctypes.c_int, long_ptr]
        setter.restype = long_ptr
        dll.lumipin_get_style = getter
        dll.lumipin_set_style = setter
        _USER32 = dll
    return _USER32


def native_windows_available() -> bool:
    """当前是否运行在真实的 Windows 平台插件上（offscreen / minimal 下不做原生调用）。"""
    if sys.platform != "win32" or QGuiApplication.instance() is None:
        return False
    try:
        return QGuiApplication.platformName() == "windows"
    except Exception:
        return False


def ensure_no_activate(hwnd: int) -> bool:
    """给顶层窗口加上 ``WS_EX_NOACTIVATE``；已经带有时直接返回 True，失败返回 False。"""
    hwnd = int(hwnd or 0)
    if not hwnd:
        return False
    try:
        api = _load_user32()
        if api is None:
            return False
        style = int(api.lumipin_get_style(hwnd, GWL_EXSTYLE))
        if style & WS_EX_NOACTIVATE:
            return True
        api.lumipin_set_style(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE)
        return bool(int(api.lumipin_get_style(hwnd, GWL_EXSTYLE)) & WS_EX_NOACTIVATE)
    except Exception:
        log.debug("设置 WS_EX_NOACTIVATE 失败 hwnd=0x%X", hwnd, exc_info=True)
        return False


def raise_without_activation(hwnd):
    api = _load_user32()
    if api is not None:
        # HWND_TOPMOST，保持位置、大小和当前焦点。
        return bool(api.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0013))
    return False


def activate_over_graphics_window(hwnd, source):
    """仅在触发窗口仍是前台时接管焦点，避免截图或绘制期间用户已经切走。"""
    api = _load_user32()
    if not api or api.GetForegroundWindow() != source:
        return False
    api.SetForegroundWindow(hwnd)
    return api.GetForegroundWindow() == hwnd


class NavigationHotkeys:
    """轮盘显示期间临时接管的导航热键：绑定到轮盘窗口，``WM_HOTKEY`` 直接投递给它。"""

    def __init__(self, user32=None, base: int = HOTKEY_BASE):
        self._user32 = user32
        self._base = int(base)
        self._hwnd = 0
        self._registered: dict[int, int] = {}

    @property
    def active(self) -> bool:
        return bool(self._registered)

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def _api(self):
        return self._user32 if self._user32 is not None else _load_user32()

    def bind(self, hwnd: int) -> None:
        """绑定接收热键消息的窗口；换窗口时先释放旧的注册。"""
        hwnd = int(hwnd or 0)
        if hwnd != self._hwnd:
            self.release()
            self._hwnd = hwnd

    def register(self) -> bool:
        """注册全部导航键；单个键被其他程序占用时记一条 debug 日志后跳过。可重复调用。"""
        if not self._hwnd:
            return False
        api = self._api()
        if api is None:
            return False
        for index, (vk, once, key) in enumerate(NAVIGATION_KEYS):
            hotkey_id = self._base + index
            if hotkey_id in self._registered:
                continue
            try:
                ok = bool(api.RegisterHotKey(self._hwnd, hotkey_id, MOD_NOREPEAT if once else 0, vk))
            except Exception:
                log.debug("导航热键注册异常 vk=0x%02X", vk, exc_info=True)
                ok = False
            if ok:
                self._registered[hotkey_id] = key
            else:
                log.debug("导航热键 vk=0x%02X 注册失败（可能已被其他程序占用），跳过", vk)
        return bool(self._registered)

    def release(self) -> None:
        """释放已注册的导航键，按键重新交还给前台程序。"""
        if not self._registered:
            return
        api = self._api()
        for hotkey_id in list(self._registered):
            try:
                if api is not None:
                    api.UnregisterHotKey(self._hwnd, hotkey_id)
            except Exception:
                log.debug("导航热键释放失败 id=0x%X", hotkey_id, exc_info=True)
        self._registered.clear()

    def key_for(self, hotkey_id: int):
        """把 ``WM_HOTKEY`` 的 wParam 换算成 Qt 键；不是本组热键时返回 None。"""
        try:
            return self._registered.get(int(hotkey_id))
        except (TypeError, ValueError):
            return None
