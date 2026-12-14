# -*- coding: utf-8 -*-
"""
LumiPin Windows Shell 与文件管理器集成。
提供资源管理器定位、窗口上下文、系统文件对话框联动和全局键盘钩子。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from task_control import TaskCancelled, check_cancelled


_folder_follow_trace_states: Dict[int, Tuple[str, str]] = {}


def _trace_folder_follow(hwnd: int, event: str, target: str = "") -> None:
    """临时诊断只记录状态变化；默认关闭，不随后台轮询重复写日志。"""
    if os.environ.get("LUMIPIN_TRACE_FOLDER_FOLLOW") != "1":
        return
    state = (event, target)
    if _folder_follow_trace_states.get(hwnd) == state:
        return
    _folder_follow_trace_states[hwnd] = state
    if len(_folder_follow_trace_states) > 64:
        _folder_follow_trace_states.pop(next(iter(_folder_follow_trace_states)))
    logging.warning("LumiPin folder follow hwnd=%s event=%s target=%s", hwnd, event, target)


# ============================================================================
# Win32 / Shell32 / Ole32 / OleAut32 / DwmApi Native CTypes 声明
# (Windows API 与 COM 声明)
# ============================================================================

# 独立函数声明对象，避免与 LumiPin 的 win_utils 修改同一缓存函数的 argtypes。
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32")
oleaut32 = ctypes.WinDLL("oleaut32")
dwmapi = ctypes.WinDLL("dwmapi")
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_KEYUP = 0x0101
WM_SYSKEYUP = 0x0105
WM_COMMAND = 0x0111
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E

# 地址栏“转到”按钮的工具栏命令编号与查询消息。都是整数消息，跨进程不涉及指针，
# 32 位宿主（如 Spine）里也能读准；按钮名称则读不到（64 位进程读 32 位工具栏的辅助功能名称全是空的）。
ADDRESS_GO_COMMAND_ID = 0x64
TB_GETSTATE = 0x0412  # WM_USER + 18
TB_COMMANDTOINDEX = 0x0419  # WM_USER + 25
TBSTATE_ENABLED = 0x04
TBSTATE_HIDDEN = 0x08

# SHBrowseForFolder 旧版选择文件夹对话框消息 (BFFM_SETSELECTIONW = WM_USER + 103 = 0x0467)
BFFM_SETSELECTIONW = 0x0467

VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_RETURN = 0x0D
VK_G = 0x47

SW_RESTORE = 9
SW_SHOW = 5

# DWM 窗口圆角与深色模式属性 (Windows 11 / 10 DwmSetWindowAttribute)
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
# 窗口被 DWM 隐藏（如在其他虚拟桌面上）时，DwmGetWindowAttribute 读到非 0
DWMWA_CLOAKED = 14


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


LowLevelKeyboardProc = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
)

user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int,
    LowLevelKeyboardProc,
    wintypes.HINSTANCE,
    wintypes.DWORD,
]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [
    wintypes.HHOOK,
    ctypes.c_int,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL

user32.SendMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.PostMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
user32.GetDlgCtrlID.restype = ctypes.c_int
user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetDlgItem.restype = wintypes.HWND
user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
SMTO_ABORTIFHUNG = 0x0002
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetClientRect.restype = wintypes.BOOL

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

# Shell32 PIDL 导出声明
shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
shell32.ILCreateFromPathW.restype = ctypes.c_void_p
shell32.ILFree.argtypes = [ctypes.c_void_p]
shell32.ILFree.restype = None
shell32.SHOpenFolderAndSelectItems.argtypes = [
    ctypes.c_void_p,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.DWORD,
]
shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long


# ============================================================================
# 原生 COM IDispatch (IShellWindows) 零依赖封装
# 解决 Windows 11 多标签页 Explorer (DesktopWindowXamlSource) 无法通过旧版 ToolbarWindow32 读取路径的问题
# ============================================================================

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, l: int, w1: int, w2: int, *b: int) -> None:
        super().__init__(l, w1, w2, (ctypes.c_ubyte * 8)(*b))


CLSID_ShellWindows = GUID(
    0x9BA05972, 0xF6A8, 0x11CF, 0xA4, 0x42, 0x00, 0xA0, 0xC9, 0x0A, 0x8F, 0x39
)
IID_IDispatch = GUID(
    0x00020400, 0x0000, 0x0000, 0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46
)
IID_NULL = GUID(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
# 认出 Win11 多标签资源管理器的当前标签：IServiceProvider → IShellBrowser → IOleWindow::GetWindow
IID_IServiceProvider = GUID(
    0x6D5140C1, 0x7436, 0x11CE, 0x80, 0x34, 0x00, 0xAA, 0x00, 0x60, 0x09, 0xFA
)
IID_IShellBrowser = GUID(
    0x000214E2, 0x0000, 0x0000, 0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46
)

DISPATCH_METHOD = 1
DISPATCH_PROPERTYGET = 2
VT_I4 = 3
VT_BSTR = 8
VT_DISPATCH = 9
VT_I8 = 20
VT_UI4 = 19
VT_UI8 = 21
VT_INT = 22
VT_UINT = 23


class VARIANT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [
            ("lVal", ctypes.c_long),
            ("llVal", ctypes.c_longlong),
            ("bstrVal", ctypes.c_wchar_p),
            ("pdispVal", ctypes.c_void_p),
        ]

    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("u", _U),
    ]


class DISPPARAMS(ctypes.Structure):
    _fields_ = [
        ("rgvarg", ctypes.POINTER(VARIANT)),
        ("rgdispidNamedArgs", ctypes.POINTER(ctypes.c_long)),
        ("cArgs", wintypes.UINT),
        ("cNamedArgs", wintypes.UINT),
    ]


def _com_vtable_func(ptr: int, index: int, restype, *argtypes):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p)).contents.value
    func_ptr = ctypes.cast(
        vtable + index * ctypes.sizeof(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ).contents.value
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return prototype(func_ptr)


def _com_release(ptr: Optional[int]) -> None:
    if ptr:
        try:
            fn = _com_vtable_func(ptr, 2, wintypes.ULONG)
            fn(ptr)
        except Exception:
            pass


def _disp_invoke(
    pdisp: int,
    name: str,
    flags: int = DISPATCH_PROPERTYGET | DISPATCH_METHOD,
    *args: int,
):
    get_ids = _com_vtable_func(
        pdisp,
        5,
        ctypes.c_long,
        ctypes.POINTER(GUID),
        ctypes.POINTER(wintypes.LPWSTR),
        wintypes.UINT,
        wintypes.LCID,
        ctypes.POINTER(ctypes.c_long),
    )
    name_ptr = wintypes.LPWSTR(name)
    dispid = ctypes.c_long(0)
    hr = get_ids(
        pdisp,
        ctypes.byref(IID_NULL),
        ctypes.byref(name_ptr),
        1,
        0,
        ctypes.byref(dispid),
    )
    if hr < 0:
        return None

    c_args = len(args)
    if c_args > 0:
        var_args = (VARIANT * c_args)()
        for idx, val in enumerate(reversed(args)):
            var_args[idx].vt = VT_I4
            var_args[idx].u.lVal = int(val)
        dp = DISPPARAMS(var_args, None, c_args, 0)
    else:
        dp = DISPPARAMS(None, None, 0, 0)

    res = VARIANT()
    oleaut32.VariantInit(ctypes.byref(res))

    invoke_fn = _com_vtable_func(
        pdisp,
        6,
        ctypes.c_long,
        ctypes.c_long,
        ctypes.POINTER(GUID),
        wintypes.LCID,
        wintypes.WORD,
        ctypes.POINTER(DISPPARAMS),
        ctypes.POINTER(VARIANT),
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    hr = invoke_fn(
        pdisp,
        dispid.value,
        ctypes.byref(IID_NULL),
        0,
        flags,
        ctypes.byref(dp),
        ctypes.byref(res),
        None,
        None,
    )
    if hr < 0:
        return None

    if res.vt in (VT_I4, VT_UI4, VT_INT, VT_UINT):
        return int(res.u.lVal)
    if res.vt in (VT_I8, VT_UI8):
        return int(res.u.llVal)
    if res.vt == VT_BSTR:
        s = res.u.bstrVal or ""
        oleaut32.VariantClear(ctypes.byref(res))
        return s
    if res.vt == VT_DISPATCH:
        return res.u.pdispVal
    oleaut32.VariantClear(ctypes.byref(res))
    return None


def _shell_tab_view_hwnd(pdisp: int) -> int:
    """IShellWindows 中一个标签页自己的 ShellTabWindowClass 窗口；读取失败返回 0。

    Win11 多标签共用同一个顶层窗口，要和当前可见的标签窗口比对，才能认出哪个是当前标签。
    """
    provider = ctypes.c_void_p()
    browser = ctypes.c_void_p()
    try:
        query_interface = _com_vtable_func(
            pdisp, 0, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )
        hr = query_interface(
            pdisp, ctypes.byref(IID_IServiceProvider), ctypes.byref(provider)
        )
        if hr < 0 or not provider.value:
            return 0
        query_service = _com_vtable_func(
            provider.value,
            3,
            ctypes.c_long,
            ctypes.POINTER(GUID),
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = query_service(
            provider.value,
            ctypes.byref(IID_IShellBrowser),
            ctypes.byref(IID_IShellBrowser),
            ctypes.byref(browser),
        )
        if hr < 0 or not browser.value:
            return 0
        view = wintypes.HWND()
        get_window = _com_vtable_func(
            browser.value, 3, ctypes.c_long, ctypes.POINTER(wintypes.HWND)
        )
        if get_window(browser.value, ctypes.byref(view)) < 0:
            return 0
        return int(view.value or 0)
    except Exception:
        return 0
    finally:
        _com_release(browser.value)
        _com_release(provider.value)


def _window_cloaked(hwnd: int) -> bool:
    """窗口被 DWM 隐藏（在其他虚拟桌面上等）时返回 True；读取失败按未隐藏处理。"""
    value = ctypes.c_int(0)
    try:
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(DWMWA_CLOAKED),
            ctypes.byref(value),
            wintypes.DWORD(ctypes.sizeof(value)),
        )
    except Exception:
        return False
    return hr == 0 and value.value != 0


def _active_tab_view(hwnd: int) -> int:
    """资源管理器窗口当前标签的 ShellTabWindowClass 子窗口：只认唯一可见的一个，找不到或不唯一时返回 0。"""
    visible: List[int] = []
    child = None
    for _ in range(64):
        child = user32.FindWindowExW(wintypes.HWND(hwnd), child, "ShellTabWindowClass", None)
        if not child:
            break
        if user32.IsWindowVisible(wintypes.HWND(child)):
            visible.append(int(child))
    return visible[0] if len(visible) == 1 else 0


# ============================================================================
# 1. Shell Interop: 精准打开所在文件夹并高亮选中目标文件 (SHOpenFolderAndSelectItems)
# ============================================================================

class ShellInterop:
    """
    资源管理器定位与 Shell 操作
    """

    @staticmethod
    def attach_to_default_desktop() -> bool:
        """
        确保当前线程绑定到用户真实的交互式桌面 (WinSta0\\Default)。
        必须在创建任何窗口或调用 GetForegroundWindow / EnumWindows / SetWindowsHookExW 之前调用，
        防止从沙盒终端启动时进程落入隔离虚拟桌面导致无法监测或显示在用户桌面上。
        """
        try:
            h_desk = user32.OpenDesktopW("Default", 0, False, 0x01FF)
            if h_desk:
                ok = bool(user32.SetThreadDesktop(h_desk))
                return ok
        except Exception:
            pass
        return False

    @staticmethod
    def force_foreground_window(hwnd: int) -> None:
        """
        使用 AttachThreadInput 突破 Windows 前台激活锁，
        使双击 Ctrl 呼出的悬浮搜索框立即获得系统键盘焦点。
        """
        if not hwnd:
            return
        try:
            fg_hwnd = user32.GetForegroundWindow()
            fg_tid = (
                user32.GetWindowThreadProcessId(wintypes.HWND(fg_hwnd), None)
                if fg_hwnd
                else 0
            )
            cur_tid = kernel32.GetCurrentThreadId()
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
            user32.ShowWindow(wintypes.HWND(hwnd), SW_SHOW)
            user32.BringWindowToTop(wintypes.HWND(hwnd))
            user32.SetForegroundWindow(wintypes.HWND(hwnd))
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
        except Exception:
            pass

    @staticmethod
    def is_mouse_clicked_outside(x: int, y: int, w: int, h: int) -> bool:
        """
        检测鼠标左键/右键/中键是否在指定屏幕矩形区域 (x, y, w, h) 之外按下。
        即便悬浮窗为 overrideredirect 无边框且尚未被用户点击激活，点击外部任意位置也能可靠感知并自动收起。
        """
        try:
            lmb = bool(user32.GetAsyncKeyState(0x01) & 0x8000)
            rmb = bool(user32.GetAsyncKeyState(0x02) & 0x8000)
            mmb = bool(user32.GetAsyncKeyState(0x04) & 0x8000)
            if not (lmb or rmb or mmb):
                return False
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return False
            inside = (x <= pt.x <= x + w) and (y <= pt.y <= y + h)
            return not inside
        except Exception:
            return False

    @staticmethod
    def apply_dwm_modern_frame(hwnd: int) -> None:
        """
        调用 dwmapi.dll!DwmSetWindowAttribute 启用沉浸式深色边框与原生圆角阴影
        """
        if not hwnd:
            return
        try:
            dark_mode = ctypes.c_int(1)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(dark_mode),
                ctypes.sizeof(dark_mode),
            )
            corner_pref = ctypes.c_int(DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                DWMWA_WINDOW_CORNER_PREFERENCE,
                ctypes.byref(corner_pref),
                ctypes.sizeof(corner_pref),
            )
        except Exception:
            pass

    @staticmethod
    def open_folder_and_select_item(target_path: str, *, cancel=None) -> bool:
        """
        定位并选中文件：
        通过 ILCreateFromPathW + SHOpenFolderAndSelectItems 在已有或新开的 Explorer 窗口中精准高亮文件。
        """
        check_cancelled(cancel)
        norm_path = os.path.abspath(target_path)
        if not os.path.exists(norm_path):
            return False
        check_cancelled(cancel)

        initialized = ole32.CoInitialize(None) >= 0
        try:
            pidl = shell32.ILCreateFromPathW(norm_path)
            if pidl:
                try:
                    check_cancelled(cancel)
                    if shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0:
                        return True
                finally:
                    shell32.ILFree(pidl)
        finally:
            if initialized:
                ole32.CoUninitialize()

        try:
            check_cancelled(cancel)
            subprocess.Popen(["explorer.exe", f"/select,{norm_path}"])
            return True
        except OSError:
            return False

    @staticmethod
    def execute_item(path: str, action_type: str = "open_path", *, cancel=None) -> bool:
        """执行打开文件、打开网页或启动系统命令"""
        check_cancelled(cancel)
        try:
            if action_type == "open_url":
                webbrowser.open(path)
                return True
            if action_type == "run_cmd":
                subprocess.Popen(path, shell=True)
                return True
            if os.path.exists(path):
                check_cancelled(cancel)
                os.startfile(path)
                return True
            return False
        except TaskCancelled:
            raise
        except Exception:
            return False

    @staticmethod
    def open_terminal_at(target_path: str) -> bool:
        """在目标目录（或文件所在目录）打开终端"""
        folder = target_path if os.path.isdir(target_path) else os.path.dirname(target_path)
        if not folder or not os.path.exists(folder):
            folder = os.path.expanduser("~")
        try:
            subprocess.Popen(
                # PowerShell 单引号字符串里用两个单引号表示一个，防止目录名含 ' 时命令被截断。
                ["powershell.exe", "-NoExit", "-Command",
                 "Set-Location -LiteralPath '{}'".format(folder.replace("'", "''"))],
                cwd=folder,
                creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
            return True
        except Exception:
            return False


# ============================================================================
# 2. FileAppPlugin 架构: Explorer 实时目录读取与系统文件对话框 (#32770) 自动跟随与跳转
# ============================================================================

@dataclass
class ForegroundWindowContext:
    """
    前台窗口上下文
    记录呼出搜索窗口前的活动窗口上下文，用于判断当前是否处于文件对话框 (#32770) 或 Explorer 中
    """
    hwnd: int
    class_name: str
    title: str
    is_file_dialog: bool
    is_explorer: bool
    window_identity: Tuple[int, int] = (0, 0)


class FileAppPluginHost:
    """
    文件管理器与系统对话框集成：
    - IGetFolder: 通过原生 COM IShellWindows 实时枚举当前打开的 Windows Explorer 窗口及其所有标签页的真实文件夹路径（支持 Win10/Win11）
    - IOpenFolder: 支持现代 Common Item Dialog (Open/Save/Select Folder) 与传统 SHBrowseForFolder 对话框的一键无损跳转
    """

    # 记录最近激活过的 Explorer 文件夹路径，确保用户在 Explorer 切换到某个目录后，打开对话框时优先跳转到刚刚看过的那个目录
    _last_active_explorer_hwnd: int = 0
    _last_active_explorer_folder: Optional[str] = None
    _last_active_explorer_title: Optional[str] = None

    @staticmethod
    def _window_identity(hwnd: int) -> Tuple[int, int]:
        pid = wintypes.DWORD()
        tid = user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        return tid, pid.value

    @staticmethod
    def get_window_class(hwnd: int) -> str:
        if not hwnd:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
        return buf.value

    @staticmethod
    def get_window_title(hwnd: int) -> str:
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 2)
        user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
        return buf.value

    @staticmethod
    def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
        if not hwnd or not user32.IsWindow(wintypes.HWND(hwnd)):
            return None
        rc = RECT()
        if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return (rc.left, rc.top, rc.right, rc.bottom)
        return None

    @classmethod
    def capture_foreground_context(
        cls, ignore_hwnds: Optional[set] = None
    ) -> ForegroundWindowContext:
        hwnd = int(user32.GetForegroundWindow() or 0)
        if ignore_hwnds and hwnd in ignore_hwnds:
            return ForegroundWindowContext(0, "", "", False, False)

        cls_name = cls.get_window_class(hwnd)
        title = cls.get_window_title(hwnd)
        is_explorer = cls_name in ("CabinetWClass", "ExploreWClass")
        is_dialog = cls._check_is_file_dialog(hwnd, cls_name)
        return ForegroundWindowContext(
            hwnd=hwnd,
            class_name=cls_name,
            title=title,
            is_file_dialog=is_dialog,
            is_explorer=is_explorer,
            window_identity=cls._window_identity(hwnd) if is_dialog else (0, 0),
        )

    @classmethod
    def _check_is_file_dialog(cls, hwnd: int, cls_name: str) -> bool:
        """
        检测窗口是否为 Windows 标准打开/另存为/选择文件夹对话框 (#32770):
        支持：
        1. 现代 IFileDialog / IFileOpenDialog / IFileSaveDialog / PickFolders (含 DUIViewWndClassName / SHELLDLL_DefView + Edit)
        2. 传统 SHBrowseForFolder 选择文件夹对话框 (含 SHBrowseForFolder ShellNameSpace Control / SysTreeView32 id=100)
        """
        if cls_name != "#32770":
            return False

        markers = {
            "shell_view": False,
            "edit": False,
            "browse_for_folder": False,
        }

        def _enum_child(child_hwnd: int, _: int) -> bool:
            c_cls = cls.get_window_class(child_hwnd)
            if c_cls in ("DUIViewWndClassName", "SHELLDLL_DefView", "ToolbarWindow32"):
                markers["shell_view"] = True
            elif c_cls == "Edit":
                markers["edit"] = True
            elif c_cls == "SHBrowseForFolder ShellNameSpace Control":
                markers["browse_for_folder"] = True
            return True

        cb = WNDENUMPROC(_enum_child)
        user32.EnumChildWindows(wintypes.HWND(hwnd), cb, 0)
        return (markers["shell_view"] and markers["edit"]) or markers["browse_for_folder"]

    @classmethod
    def query_opened_explorer_folders(
        cls, preferred_explorer_hwnd: int = 0, follow_target_only: bool = False
    ) -> Optional[List[Tuple[str, str]]]:
        """
        查询已打开的资源管理器目录：
        1. 通过原生 COM `CLSID_ShellWindows` (`IShellWindows`) 直接向 Explorer 读取所有已打开窗口/标签页的 `HWND` 与 `Document.Folder.Self.Path`（耗时 <15ms，完美兼容 Windows 11 多标签页资源管理器与包含中文字符的目录）。
        2. 精准匹配 `preferred_explorer_hwnd` 或 Z-Order 最顶层的 Explorer 窗口及其当前激活标签页（通过比对窗口标题 / `ShellTabWindowClass` 标题），保证排在第一位的永远是用户当前正在看或刚刚点击过的那个文件夹！
        3. `follow_target_only=True` 时只返回对话框自动跟随的目标（至多 1 项），规则见 `_query_follow_target`，这一轮读不准时返回 None；默认行为不变，总是返回列表，搜索窗「已打开文件夹」列表仍包含最小化的窗口。
        """
        if preferred_explorer_hwnd:
            cls._last_active_explorer_hwnd = preferred_explorer_hwnd
        if follow_target_only:
            return cls._query_follow_target()

        # 收集当前桌面上所有可见 Explorer 窗口的 Z-order 顺序 (索引越小越靠前) 与窗口标题
        explorer_z_order: Dict[int, int] = {}
        explorer_win_titles: Dict[int, str] = {}

        def _enum_explorers(hwnd: int, _: int) -> bool:
            if user32.IsWindowVisible(wintypes.HWND(hwnd)):
                if cls.get_window_class(hwnd) in ("CabinetWClass", "ExploreWClass"):
                    idx = len(explorer_z_order)
                    explorer_z_order[hwnd] = idx
                    explorer_win_titles[hwnd] = cls.get_window_title(hwnd)
            return True

        cb_exp = WNDENUMPROC(_enum_explorers)
        user32.EnumWindows(cb_exp, 0)

        top_z_hwnd = next(iter(explorer_z_order.keys()), 0)
        active_exp_hwnd = (
            cls._last_active_explorer_hwnd
            if cls._last_active_explorer_hwnd in explorer_z_order
            else top_z_hwnd
        )

        # (tab_hwnd, tab_title, norm_path)；只保留停在真实文件夹的标签页
        raw_tabs: List[Tuple[int, str, str]] = [
            (tab_hwnd, title, norm)
            for tab_hwnd, title, norm, _ in cls._read_shell_tabs()
            if norm
        ]

        def _is_active_tab_of_window(tab_hwnd: int, tab_title: str, tab_path: str) -> bool:
            win_title = explorer_win_titles.get(tab_hwnd, "")
            if not win_title:
                return False
            if tab_title and (
                win_title.startswith(tab_title) or tab_title in win_title
            ):
                return True
            base = os.path.basename(tab_path)
            if base and (win_title.startswith(base) or base in win_title):
                return True
            return False

        # 排序规则：
        # 0: 用户最后激活的 Explorer 窗口 (active_exp_hwnd) 的当前激活标签页
        # 1: Z-Order 最顶层 Explorer 窗口 (top_z_hwnd) 的当前激活标签页
        # 2: active_exp_hwnd 的其他标签页
        # 3: 其他 Explorer 窗口的激活标签页（按 Z-Order 排序）
        # 4: 其余后台标签页
        def _tab_rank(entry: Tuple[int, str, str]) -> Tuple[int, int]:
            t_hwnd, t_title, t_path = entry
            z_idx = explorer_z_order.get(t_hwnd, 999)
            is_act_tab = _is_active_tab_of_window(t_hwnd, t_title, t_path)
            if t_hwnd == active_exp_hwnd and is_act_tab:
                return (0, z_idx)
            if t_hwnd == top_z_hwnd and is_act_tab:
                return (1, z_idx)
            if t_hwnd == active_exp_hwnd:
                return (2, z_idx)
            if is_act_tab:
                return (3, z_idx)
            return (4, z_idx)

        raw_tabs.sort(key=_tab_rank)

        results: List[Tuple[str, str]] = []
        seen_paths = set()
        for _, title, norm in raw_tabs:
            key = norm.lower()
            if key not in seen_paths:
                seen_paths.add(key)
                results.append((title, norm))

        if results:
            cls._last_active_explorer_folder = results[0][1]
            cls._last_active_explorer_title = results[0][0]

        return results

    @classmethod
    def _read_shell_tabs(cls, only_hwnd: int = 0) -> List[Tuple[int, str, str, int]]:
        """通过 IShellWindows 读取资源管理器标签页：(窗口 HWND, 标题, 文件夹路径, 标签页窗口)。

        标签页没停在真实文件夹（此电脑、主文件夹、搜索结果等）时，路径为空字符串，标题取 LocationName。
        only_hwnd 非 0 时只读取这个窗口的标签页，并读取各标签页自己的窗口，用来认出当前标签；
        为 0 时读取全部标签页，标签页窗口一律记为 0。
        """
        tabs: List[Tuple[int, str, str, int]] = []

        # 原生 COM IShellWindows 接口直接读取
        ole32.CoInitialize(None)
        p_shell_windows = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_ShellWindows),
            None,
            1 | 4,  # CLSCTX_INPROC_SERVER | CLSCTX_LOCAL_SERVER
            ctypes.byref(IID_IDispatch),
            ctypes.byref(p_shell_windows),
        )
        if hr >= 0 and p_shell_windows.value:
            try:
                count = (
                    _disp_invoke(p_shell_windows.value, "Count", DISPATCH_PROPERTYGET)
                    or 0
                )
                for i in range(count):
                    item = _disp_invoke(
                        p_shell_windows.value,
                        "Item",
                        DISPATCH_METHOD | DISPATCH_PROPERTYGET,
                        i,
                    )
                    if not item:
                        continue
                    try:
                        tab_hwnd = int(
                            _disp_invoke(item, "HWND", DISPATCH_PROPERTYGET) or 0
                        )
                        if only_hwnd and tab_hwnd != only_hwnd:
                            continue
                        loc_name = (
                            _disp_invoke(item, "LocationName", DISPATCH_PROPERTYGET)
                            or ""
                        )
                        loc_url = (
                            _disp_invoke(item, "LocationURL", DISPATCH_PROPERTYGET)
                            or ""
                        )
                        folder_path = ""

                        # 优先从 Document.Folder.Self.Path 获取真实文件系统路径
                        doc = _disp_invoke(item, "Document", DISPATCH_PROPERTYGET)
                        if doc:
                            try:
                                folder = _disp_invoke(
                                    doc, "Folder", DISPATCH_PROPERTYGET
                                )
                                if folder:
                                    try:
                                        self_item = _disp_invoke(
                                            folder, "Self", DISPATCH_PROPERTYGET
                                        )
                                        if self_item:
                                            try:
                                                folder_path = (
                                                    _disp_invoke(
                                                        self_item,
                                                        "Path",
                                                        DISPATCH_PROPERTYGET,
                                                    )
                                                    or ""
                                                )
                                            finally:
                                                _com_release(self_item)
                                    finally:
                                        _com_release(folder)
                            finally:
                                _com_release(doc)

                        # 若 LocationURL 是 file:/// 协议，也可解码作为兜底
                        if not folder_path and loc_url.lower().startswith("file:///"):
                            raw_p = urllib.parse.unquote(loc_url[8:]).replace("/", "\\")
                            if os.path.isdir(raw_p):
                                folder_path = raw_p

                        norm = ""
                        if folder_path and os.path.isdir(folder_path):
                            norm = os.path.normpath(folder_path)
                        if not (norm or loc_name):
                            # 位置名和路径都没读到（资源管理器正忙等），当作这一项没读到；
                            # 此电脑、主文件夹这类非文件夹位置总有位置名，不会被跳过。
                            continue
                        title = loc_name or os.path.basename(norm) or norm
                        view = _shell_tab_view_hwnd(item) if only_hwnd else 0
                        tabs.append((tab_hwnd, title, norm, view))
                    finally:
                        _com_release(item)
            finally:
                _com_release(p_shell_windows.value)
        return tabs

    @classmethod
    def _query_follow_target(cls) -> Optional[List[Tuple[str, str]]]:
        """对话框自动跟随的目标：最近用过的资源管理器窗口里，当前标签所在的文件夹（至多 1 项）。

        这个窗口须没有最小化、没有关闭、在当前虚拟桌面上（没被 DWM 隐藏），当前标签停在真实文件夹；
        任一条不满足就返回空列表，对话框留在应用自己打开的位置，不改用其他窗口。
        还不知道最近用的是哪个窗口时（LumiPin 刚启动），取 Z 序最上层的合格窗口。
        读不到这个窗口的标签、或认不准当前标签时（资源管理器正忙、正在切换标签等）返回 None，
        调用方应沿用上一次的结果，不要当成“没有目标”。
        """
        eligible: List[int] = []
        titles: Dict[int, str] = {}

        def _enum_eligible(hwnd: int, _: int) -> bool:
            if (
                user32.IsWindowVisible(wintypes.HWND(hwnd))
                and cls.get_window_class(hwnd) in ("CabinetWClass", "ExploreWClass")
                and not user32.IsIconic(wintypes.HWND(hwnd))
                and not _window_cloaked(hwnd)
            ):
                eligible.append(hwnd)
                titles[hwnd] = cls.get_window_title(hwnd)
            return True

        cb_eligible = WNDENUMPROC(_enum_eligible)
        user32.EnumWindows(cb_eligible, 0)

        last = cls._last_active_explorer_hwnd
        if last:
            target_hwnd = last if last in titles else 0
        else:
            target_hwnd = eligible[0] if eligible else 0
        if not target_hwnd:
            return []

        tab = cls._pick_active_tab(
            target_hwnd,
            titles[target_hwnd],
            cls._read_shell_tabs(only_hwnd=target_hwnd),
        )
        if tab is None:
            return None
        return [(tab[1], tab[2])] if tab[2] else []

    @classmethod
    def _pick_active_tab(
        cls, win_hwnd: int, win_title: str, tabs: List[Tuple[int, str, str, int]]
    ) -> Optional[Tuple[int, str, str, int]]:
        """认出窗口的当前标签：只有一个标签时直接用它；多个标签时比对标签页窗口，读不到标签页窗口才比对窗口标题。

        读不到标签或认不准时返回 None。
        """
        own = [tab for tab in tabs if tab[0] == win_hwnd]
        if len(own) <= 1:
            return own[0] if own else None
        if any(tab[3] for tab in own):
            # 能读到各标签页自己的窗口时只信这条路：和唯一可见的标签窗口比对，对不上就算认不准
            active_view = _active_tab_view(win_hwnd)
            hits = [tab for tab in own if active_view and tab[3] == active_view]
            return hits[0] if len(hits) == 1 else None
        return cls._match_tab_by_title(win_title, own)

    @staticmethod
    def _match_tab_by_title(
        win_title: str, tabs: List[Tuple[int, str, str, int]]
    ) -> Optional[Tuple[int, str, str, int]]:
        """按窗口标题认当前标签，标题形如“名字 - 文件资源管理器”或“名字 和另外 N 个标签页 - 文件资源管理器”。

        只认完整的名字：标题与名字相同，或以“名字 + 空格”开头；都对得上时取名字更长的
        （这样“Spine - 副本”不会被认成“Spine”）。最长的名字落在多个不同位置的标签上时
        （如两个同名文件夹）认不准，返回 None。
        """
        best_len = 0
        best: List[Tuple[int, str, str, int]] = []
        for tab in tabs:
            length = 0
            for name in (tab[1], tab[2], os.path.basename(tab[2])):
                if name and (
                    win_title == name or win_title.startswith(name + " ")
                ):
                    length = max(length, len(name))
            if not length:
                continue
            if length > best_len:
                best_len, best = length, [tab]
            elif length == best_len:
                best.append(tab)
        if len({(tab[1], tab[2].lower()) for tab in best}) != 1:
            return None
        return best[0]

    @classmethod
    def get_dialog_current_folder(cls, dialog_hwnd: int) -> str:
        """读取文件对话框当前所在的地址栏目录文本（用于判断是否已经跳转成功）"""
        if not dialog_hwnd or not user32.IsWindow(wintypes.HWND(dialog_hwnd)):
            return ""
        found_addr: List[str] = []

        def _enum_c(ch: int, _: int) -> bool:
            if (
                cls.get_window_class(ch) == "ToolbarWindow32"
                and user32.GetDlgCtrlID(wintypes.HWND(ch)) == 1001
            ):
                txt = cls.get_window_title(ch)
                for prefix in ("地址: ", "Address: "):
                    if txt.startswith(prefix):
                        found_addr.append(txt[len(prefix) :].strip())
                        return False
                if txt:
                    found_addr.append(txt.strip())
                    return False
            return True

        cb = WNDENUMPROC(_enum_c)
        user32.EnumChildWindows(wintypes.HWND(dialog_hwnd), cb, 0)
        return found_addr[0] if found_addr else ""

    @classmethod
    def is_legacy_folder_dialog(cls, dialog_hwnd: int) -> bool:
        found = [False]

        def check(child: int, _: int) -> bool:
            if cls.get_window_class(child) == "SHBrowseForFolder ShellNameSpace Control":
                found[0] = True
                return False
            return True

        user32.EnumChildWindows(wintypes.HWND(dialog_hwnd), WNDENUMPROC(check), 0)
        return found[0]

    @classmethod
    def is_dialog_ready(cls, dialog_hwnd: int) -> bool:
        """
        判断对话框是否已完成自身的初始导航（可安全跳转）：
        - 窗口可见；
        - 现代对话框：地址栏 ToolbarWindow32(id=1001) 已有文本（说明默认目录已加载完毕）；
        - 传统 SHBrowseForFolder：树控件存在即可。
        若在对话框初始导航尚未结束时发起跳转，会被它自己的默认目录导航覆盖，表现为“偶尔不生效”。
        """
        if not dialog_hwnd or not user32.IsWindow(wintypes.HWND(dialog_hwnd)):
            return False
        if not user32.IsWindowVisible(wintypes.HWND(dialog_hwnd)):
            return False
        if cls.get_dialog_current_folder(dialog_hwnd):
            return True
        return cls.is_legacy_folder_dialog(dialog_hwnd)

    @staticmethod
    def get_shell_display_name(path: str) -> str:
        """获取目录在资源管理器中的本地化显示名（如 Downloads -> 下载），用于比对地址栏文本"""
        class SHFILEINFOW(ctypes.Structure):
            _fields_ = [
                ("hIcon", wintypes.HICON),
                ("iIcon", ctypes.c_int),
                ("dwAttributes", wintypes.DWORD),
                ("szDisplayName", wintypes.WCHAR * 260),
                ("szTypeName", wintypes.WCHAR * 80),
            ]

        info = SHFILEINFOW()
        try:
            ok = shell32.SHGetFileInfoW(
                wintypes.LPCWSTR(path), 0, ctypes.byref(info), ctypes.sizeof(info), 0x200
            )  # SHGFI_DISPLAYNAME
            return info.szDisplayName if ok else ""
        except Exception:
            return ""

    @classmethod
    def dialog_folder_matches(cls, current_text: str, target_dir: str) -> bool:
        """判断对话框地址栏显示的目录是否就是目标目录（兼容完整路径与“下载/桌面”等本地化显示名）"""
        if not current_text or not target_dir:
            return False
        cur = current_text.strip().rstrip("\\").lower()
        tgt = os.path.normpath(target_dir).rstrip("\\").lower()
        if cur == tgt:
            return True
        if "\\" not in cur:
            disp = cls.get_shell_display_name(target_dir).lower()
            if cur in (disp, os.path.basename(tgt)):
                return True
        return False

    @classmethod
    def _edit_matches_path(cls, edit_hwnd: int, target_dir: str) -> bool:
        """确认输入框内仍是目标路径，宿主挂起或内容已被改写时停止。"""
        if not user32.IsWindow(wintypes.HWND(edit_hwnd)) or not user32.IsWindowVisible(wintypes.HWND(edit_hwnd)):
            return False
        utf16_length = len(target_dir.encode('utf-16-le', 'surrogatepass')) // 2
        buf = ctypes.create_unicode_buffer(utf16_length + 2)
        copied = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(
            wintypes.HWND(edit_hwnd), WM_GETTEXT, len(buf), ctypes.addressof(buf),
            SMTO_ABORTIFHUNG, 500, ctypes.byref(copied),
        ) or copied.value >= len(buf) - 1:
            return False
        return bool(buf.value) and os.path.normcase(os.path.normpath(buf.value)) == os.path.normcase(os.path.normpath(target_dir))

    @staticmethod
    def _write_edit_text_bounded(edit_hwnd: int, text: str) -> bool:
        buf = ctypes.create_unicode_buffer(text)
        handled = ctypes.c_size_t()
        return bool(user32.SendMessageTimeoutW(
            wintypes.HWND(edit_hwnd), WM_SETTEXT, 0, ctypes.addressof(buf),
            SMTO_ABORTIFHUNG, 500, ctypes.byref(handled),
        ) and handled.value)

    @classmethod
    def _is_address_edit(cls, child_hwnd: int) -> bool:
        """地址栏输入框：ComboBoxEx32 > ComboBox > Edit（控件 ID 41477）。"""
        if cls.get_window_class(child_hwnd) != "Edit" or user32.GetDlgCtrlID(wintypes.HWND(child_hwnd)) != 41477:
            return False
        combo = user32.GetParent(wintypes.HWND(child_hwnd))
        return cls.get_window_class(combo) == "ComboBox" and cls.get_window_class(
            user32.GetParent(wintypes.HWND(combo))
        ) == "ComboBoxEx32"

    @classmethod
    def _find_address_edit(cls, dialog_hwnd: int) -> int:
        """找到对话框的地址栏输入框；没有时返回 0。"""
        found = [0]

        def _enum_child(child_hwnd: int, _: int) -> bool:
            if not found[0] and cls._is_address_edit(child_hwnd):
                found[0] = child_hwnd
            return not found[0]

        user32.EnumChildWindows(wintypes.HWND(dialog_hwnd), WNDENUMPROC(_enum_child), 0)
        return found[0]

    @staticmethod
    def _read_edit_text_bounded(edit_hwnd: int) -> Optional[str]:
        """有界读取输入框全文；宿主无响应或长度异常时返回 None。"""
        length = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(
            wintypes.HWND(edit_hwnd), WM_GETTEXTLENGTH, 0, 0, SMTO_ABORTIFHUNG, 500, ctypes.byref(length),
        ):
            return None
        count = ctypes.c_int32(length.value & 0xFFFFFFFF).value
        if not 0 <= count <= 32767:
            return None
        buf = ctypes.create_unicode_buffer(count + 2)
        copied = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(
            wintypes.HWND(edit_hwnd), WM_GETTEXT, len(buf), ctypes.addressof(buf),
            SMTO_ABORTIFHUNG, 500, ctypes.byref(copied),
        ):
            return None
        return buf.value

    @classmethod
    def is_user_editing_address(cls, dialog_hwnd: int, target_dir: str) -> bool:
        """
        地址栏输入框可见，且内容既不是跟随目标、也不是对话框当前位置时，视为用户正在输入。
        读不到内容（宿主无响应等）也按正在输入处理：宁可少跳一次，也不覆盖用户的输入。
        """
        edit = cls._find_address_edit(dialog_hwnd)
        if not edit or not user32.IsWindowVisible(wintypes.HWND(edit)):
            return False
        text = cls._read_edit_text_bounded(edit)
        if text is None or not text.strip():
            return True
        text = text.strip()
        if cls.dialog_folder_matches(text, target_dir):
            return False
        current = cls.get_dialog_current_folder(dialog_hwnd).strip()
        # 点开地址栏时输入框显示当前位置；“桌面”等位置在面包屑上是显示名，输入框里是完整路径。
        return not current or not (current.lower() == text.lower() or cls.dialog_folder_matches(current, text))

    @staticmethod
    def _accessible_dispatch(control_hwnd: int):
        """取得本进程中的辅助功能 COM 代理；由 pywin32 管理 VARIANT 与引用。"""
        import pythoncom

        accessibility = ctypes.OleDLL("oleacc")
        accessibility.AccessibleObjectFromWindow.argtypes = [
            wintypes.HWND, wintypes.DWORD, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        accessibility.AccessibleObjectFromWindow.restype = ctypes.c_long
        pointer = ctypes.c_void_p()
        hr = accessibility.AccessibleObjectFromWindow(
            wintypes.HWND(control_hwnd), 0xFFFFFFFC, ctypes.byref(IID_IDispatch), ctypes.byref(pointer),
        )  # OBJID_CLIENT
        if hr < 0 or not pointer.value:
            return None
        try:
            # ObjectFromAddress 内部 QueryInterface，会为返回的 Python 对象单独增加引用。
            return pythoncom.ObjectFromAddress(pointer.value, pythoncom.IID_IDispatch)
        finally:
            _com_release(pointer.value)

    @classmethod
    def _invoke_address_go(cls, toolbar_hwnd: int, validate: Callable[[], bool]) -> bool:
        """只调用地址区段里明确命名的“转到”按钮，绝不调用对话框默认确认。"""
        import pythoncom

        pythoncom.CoInitialize()
        dispatch = None
        try:
            dispatch = cls._accessible_dispatch(toolbar_hwnd)
            if dispatch is None:
                _trace_folder_follow(toolbar_hwnd, "accessibility-unavailable")
                return False

            def prop(name: str, *args):
                return dispatch.Invoke(dispatch.GetIDsOfNames(name), 0, DISPATCH_PROPERTYGET, True, *args)

            observed = {}

            def is_go(child: int) -> bool:
                name = str(prop("accName", child) or "").strip().lower()
                role = prop("accRole", child)
                state = prop("accState", child)
                observed[child] = (name, role, state)
                return (
                    name.startswith(("转到", "go to ")) and role == 43
                    and isinstance(state, int) and not (state & (0x1 | 0x8000 | 0x10000))
                )

            count = prop("accChildCount")
            if not isinstance(count, int) or not 0 < count <= 32:
                return False
            for child in range(1, count + 1):
                if is_go(child) and validate() and is_go(child) and validate():
                    dispatch.Invoke(dispatch.GetIDsOfNames("accDoDefaultAction"), 0, DISPATCH_METHOD, False, child)
                    return True
            _trace_folder_follow(toolbar_hwnd, "address-button-state", repr(observed))
            return False
        except Exception as exc:
            _trace_folder_follow(toolbar_hwnd, "accessibility-error", str(exc))
            return False
        finally:
            dispatch = None
            pythoncom.CoUninitialize()

    @staticmethod
    def _toolbar_query(toolbar_hwnd: int, message: int, command_id: int) -> Optional[int]:
        """
        有界查询工具栏按钮（只用整数参数）；宿主无响应时返回 None。
        32 位工具栏返回的 -1 到 64 位进程里是 0xFFFFFFFF（不做符号扩展），统一按 32 位有符号数解读。
        """
        result = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(
            wintypes.HWND(toolbar_hwnd), message, command_id, 0, SMTO_ABORTIFHUNG, 500, ctypes.byref(result),
        ):
            return None
        return ctypes.c_int32(result.value & 0xFFFFFFFF).value

    @classmethod
    def _post_address_go_command(cls, toolbar_hwnd: int, validate: Callable[[], bool]) -> Optional[bool]:
        """
        按命令编号按下地址栏的“转到”按钮，效果与用户点击相同。
        “转到”只在地址栏处于编辑状态时出现，命令编号 0x64；按工具栏自己的做法把 WM_COMMAND
        投递给它的父窗口（msctls_progress32），由地址栏导航到输入框里的路径。
        返回 None：结构不符或没有这个编号，交给按名称查找；False：按钮不可用、宿主无响应或地址已变；True：已投递。
        """
        parent = user32.GetParent(wintypes.HWND(toolbar_hwnd))
        if not parent or cls.get_window_class(parent) != "msctls_progress32":
            return None
        index = cls._toolbar_query(toolbar_hwnd, TB_COMMANDTOINDEX, ADDRESS_GO_COMMAND_ID)
        if index is None:
            _trace_folder_follow(toolbar_hwnd, "address-go-query-timeout")
            return False
        if index < 0:
            return None
        state = cls._toolbar_query(toolbar_hwnd, TB_GETSTATE, ADDRESS_GO_COMMAND_ID)
        if state is None or state < 0 or not state & TBSTATE_ENABLED or state & TBSTATE_HIDDEN:
            _trace_folder_follow(toolbar_hwnd, "address-go-command-state", repr(state))
            return False
        if not validate():
            return False
        # wParam 低位是命令编号、高位 0（BN_CLICKED），lParam 是工具栏句柄，与工具栏自己发出的一致。
        return bool(user32.PostMessageW(wintypes.HWND(parent), WM_COMMAND, ADDRESS_GO_COMMAND_ID, toolbar_hwnd))

    @classmethod
    def navigate_dialog_via_address_bar(
        cls, dialog_hwnd: int, target_dir: str, *, can_navigate: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """
        通过顶部地址栏与其“转到”按钮跳转目录。
        「选择文件夹」对话框（如 Photoshop 的 Folder.selectDialog）收到「文件夹:」框路径 + 确定时
        会直接把该路径当作选择结果并关闭，因此这类对话框只能走地址栏。
        不发送回车、WM_CHAR 或对话框 IDOK；控件未准备好时保留待跟随目录。
        “转到”优先按命令编号投递（32 位宿主如 Spine 也能用），认不到编号时再按辅助功能名称查找。
        """
        allowed = can_navigate or (lambda: True)
        breadcrumb = [0]
        address_edit = [0]
        address_toolbar = [0]

        def _enum_child(child_hwnd: int, _: int) -> bool:
            c_cls = cls.get_window_class(child_hwnd)
            if c_cls == "ToolbarWindow32":
                parent = user32.GetParent(wintypes.HWND(child_hwnd))
                if user32.GetDlgCtrlID(wintypes.HWND(child_hwnd)) == 1001 and cls.get_window_class(parent) == "Breadcrumb Parent":
                    breadcrumb[0] = child_hwnd
                elif cls.get_window_class(parent) == "msctls_progress32" and cls.get_window_class(
                    user32.GetParent(wintypes.HWND(parent))
                ) == "Address Band Root":
                    address_toolbar[0] = child_hwnd
            elif c_cls == "Edit" and not address_edit[0] and cls._is_address_edit(child_hwnd):
                address_edit[0] = child_hwnd
            return True

        cb = WNDENUMPROC(_enum_child)
        user32.EnumChildWindows(wintypes.HWND(dialog_hwnd), cb, 0)
        if not breadcrumb[0] or not address_toolbar[0]:
            _trace_folder_follow(dialog_hwnd, "address-controls-unavailable", target_dir)
            return False

        if not address_edit[0] or not user32.IsWindowVisible(wintypes.HWND(address_edit[0])):
            if not allowed():
                return False
            # 点击面包屑最右侧空白处，让地址栏切换为可编辑输入框（不抢占系统前台焦点）。
            rc = RECT()
            user32.GetClientRect(wintypes.HWND(breadcrumb[0]), ctypes.byref(rc))
            x = max(1, rc.right - 4)
            y = max(1, (rc.bottom - rc.top) // 2)
            lparam = (y << 16) | (x & 0xFFFF)
            user32.PostMessageW(wintypes.HWND(breadcrumb[0]), 0x0201, 1, lparam)  # WM_LBUTTONDOWN
            user32.PostMessageW(wintypes.HWND(breadcrumb[0]), 0x0202, 0, lparam)  # WM_LBUTTONUP
            for _ in range(5):
                time.sleep(0.03)
                if not allowed():
                    return False
                # Photoshop 可在首次展开时才创建 Edit，导航后也可能重建；不能沿用旧句柄。
                address_edit[0] = 0
                user32.EnumChildWindows(wintypes.HWND(dialog_hwnd), cb, 0)
                if address_edit[0] and user32.IsWindowVisible(wintypes.HWND(address_edit[0])):
                    break
        if not address_edit[0] or not user32.IsWindowVisible(wintypes.HWND(address_edit[0])):
            _trace_folder_follow(dialog_hwnd, "address-edit-still-hidden", target_dir)
            return False

        if not allowed():
            return False
        if not cls._write_edit_text_bounded(address_edit[0], target_dir):
            _trace_folder_follow(dialog_hwnd, "address-text-not-accepted", target_dir)
            return False

        def still_current() -> bool:
            return (
                allowed() and bool(user32.IsWindow(wintypes.HWND(dialog_hwnd)))
                and cls._edit_matches_path(address_edit[0], target_dir) and allowed()
            )

        posted = cls._post_address_go_command(address_toolbar[0], still_current)
        if posted is not None:
            _trace_folder_follow(
                dialog_hwnd, "address-go-command-posted" if posted else "address-go-command-blocked", target_dir,
            )
            return posted
        # 认不到命令编号（例如以后的 Windows 改了地址栏）时，退回按名称查找“转到”按钮。
        started = cls._invoke_address_go(address_toolbar[0], still_current)
        _trace_folder_follow(dialog_hwnd, "address-go-invoked" if started else "address-go-unavailable", target_dir)
        return started

    @classmethod
    def jump_captured_file_dialog(cls, context: ForegroundWindowContext, path: str, *, cancel=None) -> bool:
        """从搜索跳转时只操作呼出搜索时记录的对话框。"""
        def allowed() -> bool:
            return (
                (cancel is None or not cancel.is_set()) and bool(context.window_identity[0])
                and bool(user32.IsWindowVisible(wintypes.HWND(context.hwnd)))
                and cls._window_identity(context.hwnd) == context.window_identity
                and cls.get_window_class(context.hwnd) == context.class_name
            )

        return (
            context.is_file_dialog and allowed() and os.path.exists(path)
            and cls.jump_file_dialog_to_path(context.hwnd, path, can_navigate=allowed)
        )

    @classmethod
    def _file_dialog_controls(cls, dialog_hwnd: int) -> Tuple[bool, bool, int]:
        legacy = False
        folder_picker = False
        filename_edits = []

        def check_save_edit(child: int) -> bool:
            # 系统另存为的文件名框使用 1001；只有这个控件结构与地址栏、搜索框无关。
            for parent_class in ('ComboBox', 'FloatNotifySink', 'DirectUIHWND', 'DUIViewWndClassName'):
                child = user32.GetParent(wintypes.HWND(child))
                if not child or cls.get_window_class(child) != parent_class:
                    return False
            return True

        def _enum_child(child: int, _: int) -> bool:
            nonlocal legacy, folder_picker
            kind = cls.get_window_class(child)
            if kind == 'SHBrowseForFolder ShellNameSpace Control':
                legacy = True
            elif kind == 'Button' and user32.GetDlgCtrlID(wintypes.HWND(child)) == 1:
                # 某些宿主复用文件名控件 ID，仍以“选择文件夹”按钮为准。
                label = cls.get_window_title(child).replace('&', '').strip().lower()
                if label in ('选择文件夹', '选择文件夹(s)', 'select folder', 'select a folder'):
                    folder_picker = True
            elif kind == 'Edit':
                ctrl_id = user32.GetDlgCtrlID(wintypes.HWND(child))
                if ctrl_id == 1152:
                    folder_picker = True  # 导航后底部控件可能隐藏，仍是选择文件夹对话框。
                elif user32.IsWindowVisible(wintypes.HWND(child)) and (
                    ctrl_id == 1148 or (ctrl_id == 1001 and check_save_edit(child))
                ):
                    filename_edits.append(child)
            return True

        user32.EnumChildWindows(wintypes.HWND(dialog_hwnd), WNDENUMPROC(_enum_child), 0)
        return legacy, folder_picker, filename_edits[0] if len(filename_edits) == 1 else 0

    @classmethod
    def _fill_dialog_file_path(cls, filename_edit: int, file_path: str) -> bool:
        return cls._write_edit_text_bounded(filename_edit, file_path) and cls._edit_matches_path(filename_edit, file_path)

    @classmethod
    def _wait_for_dialog_folder(cls, dialog_hwnd: int, target_dir: str, allowed: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + 1.5
        while allowed():
            if cls.dialog_folder_matches(cls.get_dialog_current_folder(dialog_hwnd), target_dir):
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        return False

    @classmethod
    def jump_file_dialog_to_path(
        cls, dialog_hwnd: int, target_path: str, *, can_navigate: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """
        【File Dialog 文件夹自动跟随 / Quick Switch】:
        支持三种常见的 Windows 文件/文件夹选择对话框：
        1. 标准打开/另存为对话框 (IFileOpenDialog / IFileSaveDialog, 包含 ComboBoxEx32/ComboBox 下的 Edit id=1148)
        2. 现代“选择文件夹”对话框 (IFileOpenDialog + FOS_PICKFOLDERS, 包含直接挂在 #32770 下的可见 Edit id=1152，且内部还有隐藏的 Edit id=41477)
        3. 传统“浏览文件夹”树形对话框 (SHBrowseForFolder, 包含 SHBrowseForFolder ShellNameSpace Control，响应 BFFM_SETSELECTIONW 消息)
        """
        allowed = can_navigate or (lambda: True)
        if not dialog_hwnd or not user32.IsWindow(wintypes.HWND(dialog_hwnd)) or not allowed():
            return False

        is_directory = os.path.isdir(target_path)
        target_dir = target_path if is_directory else os.path.dirname(target_path)
        if not target_dir or not os.path.exists(target_dir) or not allowed():
            return False
        target_dir = os.path.normpath(target_dir)

        cur_dlg_dir = cls.get_dialog_current_folder(dialog_hwnd)
        same_folder = cls.dialog_folder_matches(cur_dlg_dir, target_dir)
        file_path = os.path.abspath(target_path) if not is_directory and os.path.isfile(target_path) else None
        # 自动跟随的目标是目录；已经到位就不再检查或改写控件。
        if same_folder and file_path is None:
            return allowed()

        legacy, folder_picker, filename_edit = cls._file_dialog_controls(dialog_hwnd)
        if not allowed():
            return False

        if same_folder and (legacy or folder_picker):
            return True

        # 情况 A: 传统 SHBrowseForFolder 弹窗
        if legacy:
            path_buf = ctypes.create_unicode_buffer(target_dir)
            user32.SendMessageW(
                wintypes.HWND(dialog_hwnd),
                BFFM_SETSELECTIONW,
                1,
                ctypes.addressof(path_buf),
            )
            return True

        if folder_picker:
            # 不同宿主对「文件夹:」框 + 确定 的处理不一致（Photoshop 会直接确认关闭），只走地址栏。
            return cls.navigate_dialog_via_address_bar(dialog_hwnd, target_dir, can_navigate=can_navigate)

        # 仅已识别的文件名框可使用文件对话框导航；地址栏或未知 Edit 绝不进入 IDOK 分支。
        if not filename_edit:
            return False

        if same_folder:
            # 面包屑可能只显示目录名；填写完整文件路径，避免同名目录选错文件。
            return allowed() and cls._fill_dialog_file_path(filename_edit, file_path)

        # 写入被拒绝或控件内容已变时，确定按钮会处理旧文件名，必须先回读验证。
        original_text = cls._read_edit_text_bounded(filename_edit)
        if original_text is None or not allowed() or not cls._write_edit_text_bounded(filename_edit, target_dir):
            return False
        if not cls._edit_matches_path(filename_edit, target_dir):
            return False

        # 同步发送 IDOK (WM_COMMAND, wParam=1, lParam=hOkBtn) 触发对话框内部导航至该目录。
        # 不能用 PostMessage + 延时恢复：宿主程序稍慢时，恢复的旧文本会先于 IDOK 写回，
        # 「选择文件夹」框收到「空文本 / 当前目录名 + 确定」就会直接选中当前目录并关闭（实测复现）。
        ok_btn = user32.GetDlgItem(wintypes.HWND(dialog_hwnd), 1)
        if not allowed():
            return False
        handled = ctypes.c_size_t(0)
        delivered = user32.SendMessageTimeoutW(
            wintypes.HWND(dialog_hwnd),
            WM_COMMAND,
            1,
            ok_btn or 0,
            SMTO_ABORTIFHUNG,
            1500,
            ctypes.byref(handled),
        )
        if not delivered:
            # 宿主忙或卡住：IDOK 仍可能稍后处理，此时绝不改动输入框，交给下一轮重试校验。
            return False

        if file_path is not None:
            # 原生对话框在 IDOK 返回后仍可能异步导航并重置文件名框。
            if not cls._wait_for_dialog_folder(dialog_hwnd, target_dir, allowed):
                return False
            legacy, folder_picker, filename_edit = cls._file_dialog_controls(dialog_hwnd)
            return bool(
                filename_edit and not (legacy or folder_picker) and allowed()
                and cls._fill_dialog_file_path(filename_edit, file_path)
            )

        # 仅跟随目录时保留原文件名（例如另存为的默认名称）。
        if user32.IsWindow(wintypes.HWND(filename_edit)):
            # 若原文本恰好是上一次塞入的目录路径，则清空或仅保留文件夹名
            if original_text and os.path.normpath(original_text).lower() == target_dir.lower():
                original_text = ""
            cls._write_edit_text_bounded(filename_edit, original_text)
        return True


# ============================================================================
# 3. 文件对话框后台全自动静默监听器 (FileDialogAutoSwitchMonitor)
# 后台跟随当前资源管理器目录：
# - 无论悬浮窗是否弹出，常驻后台自动监测：
#   1) 当用户在任意软件弹出「打开 / 另存为 / 选择文件夹」对话框 (#32770) 时，后台直接静默将其切到当前已打开的 Explorer 目录！
#   2) 当文件对话框还开着时，用户去点击或切换任意一个已打开的 Explorer 窗口，对话框也会在后台立即实时同步跳转到该 Explorer 窗口的目录！
# ============================================================================

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_NAMECHANGE = 0x800C
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
_EXPLORER_CLASSES = ("CabinetWClass", "ExploreWClass")

WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)


def winevent_is_relevant(event: int, hwnd: int, id_object: int, id_child: int,
                         class_of: Callable[[int], str],
                         foreground: Callable[[], int]) -> bool:
    """判断一条 WinEvent 是否需要唤醒对话框跟随线程（纯函数，便于单测）。

    - 前台切换：一律唤醒（切到 Explorer / 对话框 / 其他软件都可能影响跟随目标）；
    - 窗口显示：只关心顶层 #32770（文件 / 文件夹选择对话框）；
    - 标题变化：只关心前台 Explorer 顶层窗口（切换目录或标签页时标题会跟着变）。
    """
    if event == EVENT_SYSTEM_FOREGROUND:
        return True
    if id_object != 0 or id_child != 0 or not hwnd:
        return False
    if event == EVENT_OBJECT_SHOW:
        return class_of(hwnd) == "#32770"
    if event == EVENT_OBJECT_NAMECHANGE:
        return hwnd == foreground() and class_of(hwnd) in _EXPLORER_CLASSES
    return False


class _WinEventWaiter:
    """在监控线程上订阅系统窗口事件，用「事件唤醒 + 低频兜底」替代固定间隔轮询。

    必须在调用 wait() 的同一线程上 install()：WINEVENT_OUTOFCONTEXT 的回调会投递到
    安装钩子的线程，只有在该线程抽取消息时才会执行。
    """

    QS_ALLINPUT = 0x04FF
    PM_REMOVE = 0x0001
    WAIT_OBJECT_0 = 0x0000
    WAIT_TIMEOUT = 0x0102
    WAIT_FAILED = 0xFFFFFFFF

    def __init__(self) -> None:
        # 使用私有 DLL 对象，避免与模块级 user32 的 argtypes 互相影响（单测也会替换模块级 user32）。
        self._u32 = ctypes.WinDLL("user32", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u, k = self._u32, self._k32
        u.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WINEVENTPROC,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ]
        u.SetWinEventHook.restype = wintypes.HANDLE
        u.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        u.UnhookWinEvent.restype = wintypes.BOOL
        u.MsgWaitForMultipleObjects.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
            wintypes.DWORD, wintypes.DWORD,
        ]
        u.MsgWaitForMultipleObjects.restype = wintypes.DWORD
        u.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT,
            wintypes.UINT, wintypes.UINT,
        ]
        u.PeekMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        k.CreateEventW.argtypes = [
            wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR,
        ]
        k.CreateEventW.restype = wintypes.HANDLE
        k.SetEvent.argtypes = [wintypes.HANDLE]
        k.CloseHandle.argtypes = [wintypes.HANDLE]

        self._hooks: List[int] = []
        self._name_hook = 0
        self._name_pid = 0
        self._proc = WINEVENTPROC(self._on_event)  # 必须持有引用，防止被回收
        self._dirty = False
        # 自动复位事件：stop() 时用来立即唤醒等待中的线程
        self._wake_event = k.CreateEventW(None, False, False, None)
        if not self._wake_event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.wake_count = 0

    def _class_of(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(64)
        self._u32.GetClassNameW(wintypes.HWND(hwnd), buf, 64)
        return buf.value

    def _foreground(self) -> int:
        return int(self._u32.GetForegroundWindow() or 0)

    def _on_event(self, _hook, event, hwnd, id_object, id_child, _thread, _time) -> None:
        try:
            if winevent_is_relevant(
                int(event), int(hwnd or 0), int(id_object), int(id_child),
                self._class_of, self._foreground,
            ):
                self._dirty = True
        except Exception:
            # 回调里不能抛异常；出错时宁可多唤醒一次
            self._dirty = True

    def install(self) -> bool:
        # 标题变化事件全系统非常频繁（浏览器、IDE、终端都在不停改文字），
        # 不全局订阅，只在前台是 Explorer 时按该进程订阅（见 track_explorer）。
        for event in (EVENT_SYSTEM_FOREGROUND, EVENT_OBJECT_SHOW):
            handle = self._hook(event, 0)
            if not handle:
                self.uninstall()
                return False
            self._hooks.append(handle)
        return True

    def _hook(self, event: int, process_id: int) -> int:
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        return int(self._u32.SetWinEventHook(
            event, event, None, self._proc, process_id, 0, flags
        ) or 0)

    def track_explorer(self, process_id: int) -> None:
        """前台 Explorer 所在进程变化时，改订阅该进程的标题变化事件；0 表示取消。"""
        if process_id == self._name_pid:
            return
        if self._name_hook:
            try:
                self._u32.UnhookWinEvent(wintypes.HANDLE(self._name_hook))
            except Exception:
                pass
            self._name_hook = 0
        self._name_pid = 0
        if process_id:
            self._name_hook = self._hook(EVENT_OBJECT_NAMECHANGE, process_id)
            if not self._name_hook:
                raise ctypes.WinError(ctypes.get_last_error())
            # 仅记录成功的订阅；失败不能让后续同一进程被误判为已订阅。
            self._name_pid = process_id

    def uninstall(self) -> None:
        self.track_explorer(0)
        for handle in self._hooks:
            try:
                self._u32.UnhookWinEvent(wintypes.HANDLE(handle))
            except Exception:
                pass
        self._hooks.clear()

    def wake(self) -> None:
        if self._wake_event:
            self._k32.SetEvent(self._wake_event)

    def close(self) -> None:
        self.uninstall()
        if self._wake_event:
            self._k32.CloseHandle(self._wake_event)
            self._wake_event = None

    def _pump(self) -> None:
        msg = wintypes.MSG()
        while self._u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, self.PM_REMOVE):
            self._u32.TranslateMessage(ctypes.byref(msg))
            self._u32.DispatchMessageW(ctypes.byref(msg))

    def wait(self, timeout_s: float) -> bool:
        """等待到相关事件发生或超时；返回 True 表示被事件唤醒。"""
        deadline = time.monotonic() + max(0.0, timeout_s)
        handles = (wintypes.HANDLE * 1)(self._wake_event)
        while True:
            self._pump()
            if self._dirty:
                self._dirty = False
                self.wake_count += 1
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            result = self._u32.MsgWaitForMultipleObjects(
                1, handles, False, max(1, int(remaining * 1000)), self.QS_ALLINPUT
            )
            if result == self.WAIT_OBJECT_0:
                return True  # stop() 主动唤醒
            if result == self.WAIT_TIMEOUT:
                return False
            if result == self.WAIT_FAILED:
                raise ctypes.WinError(ctypes.get_last_error())
            if result != self.WAIT_OBJECT_0 + 1:
                raise OSError(f"窗口事件等待返回异常状态：{result}")


class FileDialogAutoSwitchMonitor:
    """
    后台全自动静默目录跟随监听器：
    不需要弹出 搜索悬浮窗，完全在后台自动运行：
    1. 实时监测用户在 Explorer (`CabinetWClass`) 中浏览或激活的文件夹/标签页。
    2. 一旦检测到任何软件弹出标准文件/文件夹选择对话框 (`#32770`)，或者对话框打开期间资源管理器换了窗口、标签或目录，
       立即在后台静默将该 `#32770` 对话框切换到对应的 Explorer 目录，并自动校验跳转结果（防止应用初始化慢覆盖跳转）。
    3. 只跟随最近用过、没有最小化且在当前虚拟桌面上的资源管理器窗口；没有合格目标时不跳转，
       用户在对话框里自己选的位置不会因为切去资源管理器看一眼再回来而被拉回。
    4. 跳不过去时同一目标最多尝试 MAX_SWITCH_ATTEMPTS 次（约 3 秒）后停下，等资源管理器换了位置再重新开始；
       重试前发现用户正在地址栏里输入，立即停下，不覆盖。
    """

    def __init__(
        self,
        on_dialog_detected: Optional[
            Callable[[int, str, str, List[Tuple[str, str]]], None]
        ] = None,
        on_dialog_closed: Optional[Callable[[int], None]] = None,
        auto_switch_on_open: bool = True,
    ) -> None:
        self.on_dialog_detected = on_dialog_detected
        self.on_dialog_closed = on_dialog_closed
        self.auto_switch_on_open = auto_switch_on_open
        # LumiPin 已显式选定保存目录；自动跟随只作用于其他应用的对话框。
        self.ignore_process_id = os.getpid()

        self._running = False
        self._thread: Optional[threading.Thread] = None
        # 记录每个对话框 HWND 最近一次已确认成功同步的 Explorer 目录
        self._switched_dialog_hwnds: Dict[int, str] = {}
        # 记录 (dlg_hwnd, target_folder_lower) 的尝试次数，避免宿主软件初始目录慢加载覆盖首次跳转；
        # 用满 MAX_SWITCH_ATTEMPTS 次后停下，资源管理器那边换了位置时由轮询清零
        self._switch_attempts: Dict[Tuple[int, str], int] = {}
        self._switch_retry_after: Dict[Tuple[int, str], float] = {}
        self._requested_dialog_folders: Dict[int, str] = {}
        # 每个对话框上一轮读准的跟随目标；某一轮读不准时沿用，避免目标短暂变空再恢复时把对话框拉回去
        self._follow_folders: Dict[int, List[Tuple[str, str]]] = {}
        self._active_dialog_hwnd: int = 0
        # 系统事件等待器；在监控线程上创建，None 表示固定间隔轮询
        self._waiter: Optional[_WinEventWaiter] = None
        self._burst_until: float = 0.0
        # 标题事件订阅失败只影响「Explorer 内切换目录」这一项：记录失败的进程与重试时间，
        # 前台切换、对话框出现等其他事件订阅照常保留。
        self._name_failed_pid: int = 0
        self._name_retry_after: float = 0.0
        self._explorer_untracked: bool = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._poll_loop, name="LumiPinDialogAutoMonitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        waiter = self._waiter
        if waiter is not None:
            waiter.wake()

    # 有对话框打开时保持 150 ms 连续跟随；空闲时靠系统事件唤醒，2 秒兜底一次。
    ACTIVE_INTERVAL_S = 0.15
    IDLE_INTERVAL_S = 2.0
    # 事件唤醒后再高频跟随一小段时间：对话框刚显示时子控件可能还没建好，
    # 第一轮可能识别不到，短时间内多看几轮更稳妥。
    EVENT_BURST_S = 1.2
    # 前台是 Explorer、但标题事件订阅失败时，用较短间隔兜底感知目录切换。
    EXPLORER_UNTRACKED_INTERVAL_S = 0.5
    # 同一 Explorer 进程订阅失败后，隔一段时间再重试，避免每轮都调用 SetWinEventHook。
    NAME_HOOK_RETRY_S = 30.0
    # 同一对话框、同一目标最多尝试的次数（没能发起的也算）和间隔：约 3 秒内用完就停，
    # 不再反复改写地址栏，用户可以自己选位置；资源管理器换了位置后重新计数。
    MAX_SWITCH_ATTEMPTS = 4
    SWITCH_RETRY_INTERVAL_S = 0.75

    def _setup_waiter(self) -> None:
        """在监控线程上安装 WinEvent 钩子；设置 LUMIPIN_POLLING=1 或安装失败时回到固定轮询。"""
        self._waiter = None
        if os.environ.get("LUMIPIN_POLLING", "").strip() == "1":
            logging.info("对话框跟随：LUMIPIN_POLLING=1，使用固定 150 ms 轮询")
            return
        waiter = None
        try:
            waiter = _WinEventWaiter()
            if waiter.install():
                self._waiter = waiter
                return
            logging.warning("对话框跟随：SetWinEventHook 安装失败，回到固定轮询")
        except Exception:
            logging.exception("对话框跟随：事件订阅初始化失败，回到固定轮询")
        finally:
            if waiter is not None and self._waiter is not waiter:
                try:
                    waiter.close()
                except Exception:
                    logging.exception("对话框跟随：清理未完成的事件订阅失败，保持轮询")

    def _fallback_to_polling(self, reason: str) -> None:
        """在监控线程内释放事件资源；后续只走固定轮询，避免错误重试空转。"""
        waiter, self._waiter = self._waiter, None
        self._burst_until = 0.0
        try:
            if waiter is not None:
                waiter.close()
        except Exception:
            logging.exception("对话框跟随：事件资源清理失败，保持轮询")
        logging.warning("对话框跟随：%s，回到固定 150 ms 轮询", reason)

    def _track_foreground_explorer(self, fg_hwnd: int, fg_cls: str) -> None:
        """前台是 Explorer 时订阅其进程的标题变化（切换目录 / 标签页），否则取消订阅。

        订阅失败时只放弃这一项：前台切换与对话框出现事件继续生效，
        前台停留在该 Explorer 期间改用较短间隔兜底；冷却后再重试订阅。
        """
        waiter = self._waiter
        self._explorer_untracked = False
        if waiter is None:
            return
        process_id = 0
        if fg_hwnd and fg_cls in _EXPLORER_CLASSES:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(fg_hwnd), ctypes.byref(pid))
            process_id = int(pid.value)
        if (process_id and process_id == self._name_failed_pid
                and time.monotonic() < self._name_retry_after):
            # 冷却期内不重复订阅；同时释放可能残留的其他进程订阅。
            self._explorer_untracked = True
            process_id = 0
        try:
            waiter.track_explorer(process_id)
        except OSError:
            self._name_failed_pid = process_id
            self._name_retry_after = time.monotonic() + self.NAME_HOOK_RETRY_S
            self._explorer_untracked = True
            logging.warning(
                "对话框跟随：Explorer 标题事件订阅失败，仅这一项改为 %.1f 秒检查，%d 秒后重试",
                self.EXPLORER_UNTRACKED_INTERVAL_S, int(self.NAME_HOOK_RETRY_S),
            )
            return
        if process_id and process_id == self._name_failed_pid:
            self._name_failed_pid = 0

    def _wait(self, active: bool) -> None:
        waiter = self._waiter
        if waiter is None:
            time.sleep(self.ACTIVE_INTERVAL_S)
            return
        if not active and time.monotonic() < self._burst_until:
            active = True
        if active:
            timeout = self.ACTIVE_INTERVAL_S
        elif self._explorer_untracked:
            timeout = self.EXPLORER_UNTRACKED_INTERVAL_S
        else:
            timeout = self.IDLE_INTERVAL_S
        try:
            if waiter.wait(timeout):
                self._burst_until = time.monotonic() + self.EVENT_BURST_S
        except OSError:
            self._fallback_to_polling("系统事件等待失败")
            time.sleep(self.ACTIVE_INTERVAL_S)

    def _try_switch_dialog(self, dlg_hwnd: int, target_folder: str) -> None:
        """
        失败保持待跟随状态；只在地址匹配后记录成功，重试有间隔。
        每次尝试（包括没能发起的）都计数，满 MAX_SWITCH_ATTEMPTS 次后停下，直到资源管理器换了位置；
        重试前若用户正在地址栏里输入，立即停下，不覆盖。
        """
        attempt_key = (dlg_hwnd, target_folder.lower())
        attempts = self._switch_attempts.get(attempt_key, 0)
        if attempts >= self.MAX_SWITCH_ATTEMPTS:
            return
        now = time.monotonic()
        if now < self._switch_retry_after.get(attempt_key, 0):
            return
        if attempts and FileAppPluginHost.is_user_editing_address(dlg_hwnd, target_folder):
            # 直接用尽次数、不记成功：不覆盖用户的输入，也不把“停下”当成“已到达目录”。
            self._switch_attempts[attempt_key] = self.MAX_SWITCH_ATTEMPTS
            _trace_folder_follow(dlg_hwnd, "user-editing", target_folder)
            return
        self._switch_retry_after[attempt_key] = now + self.SWITCH_RETRY_INTERVAL_S
        attempts += 1
        self._switch_attempts[attempt_key] = attempts
        if FileAppPluginHost.jump_file_dialog_to_path(dlg_hwnd, target_folder):
            time.sleep(0.16)
            if not user32.IsWindow(wintypes.HWND(dlg_hwnd)):
                return
            after_dir = FileAppPluginHost.get_dialog_current_folder(dlg_hwnd)
            if FileAppPluginHost.dialog_folder_matches(after_dir, target_folder) or (
                not after_dir and FileAppPluginHost.is_legacy_folder_dialog(dlg_hwnd)
            ):
                self._switched_dialog_hwnds[dlg_hwnd] = target_folder
                self._switch_attempts.pop(attempt_key, None)
                self._switch_retry_after.pop(attempt_key, None)
                _trace_folder_follow(dlg_hwnd, "navigation-verified", target_folder)
                return
        if attempts >= self.MAX_SWITCH_ATTEMPTS:
            # 不能将“重试用尽”当成“已到达目录”：停在这里，等资源管理器换了位置再重新开始。
            _trace_folder_follow(dlg_hwnd, "retry-exhausted", target_folder)

    def _poll_loop(self) -> None:
        ShellInterop.attach_to_default_desktop()
        ole32.CoInitialize(None)
        # 钩子须在切换到 Default 桌面之后、在本线程上安装
        self._setup_waiter()
        active = False
        while self._running:
            if not self.auto_switch_on_open and not self.on_dialog_detected:
                self._wait(False)
                continue
            try:
                fg_hwnd = int(user32.GetForegroundWindow() or 0)
                fg_cls = FileAppPluginHost.get_window_class(fg_hwnd) if fg_hwnd else ""
                self._track_foreground_explorer(fg_hwnd, fg_cls)

                # 1. 若用户当前点击/激活了 Explorer 窗口，立即以该窗口为最高优先级刷新活跃文件夹
                if fg_cls in ("CabinetWClass", "ExploreWClass"):
                    FileAppPluginHost.query_opened_explorer_folders(
                        preferred_explorer_hwnd=fg_hwnd
                    )

                # 2. 查找当前屏幕上打开的所有 #32770 文件/文件夹选择对话框
                open_dialogs: List[int] = []
                if (
                    fg_hwnd
                    and fg_cls == "#32770"
                    and FileAppPluginHost._check_is_file_dialog(fg_hwnd, "#32770")
                ):
                    open_dialogs.append(fg_hwnd)

                def _find_visible_dialogs(hwnd: int, _: int) -> bool:
                    if hwnd not in open_dialogs and user32.IsWindowVisible(
                        wintypes.HWND(hwnd)
                    ):
                        if FileAppPluginHost.get_window_class(hwnd) == "#32770":
                            if FileAppPluginHost._check_is_file_dialog(hwnd, "#32770"):
                                open_dialogs.append(hwnd)
                    return True

                cb_dlg = WNDENUMPROC(_find_visible_dialogs)
                user32.EnumWindows(cb_dlg, 0)
                external_dialogs = []
                for dialog in open_dialogs:
                    process_id = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(wintypes.HWND(dialog), ctypes.byref(process_id))
                    if process_id.value != self.ignore_process_id:
                        external_dialogs.append(dialog)
                open_dialogs = external_dialogs
                # 有外部文件对话框时保持高频跟随，等待其就绪、重试与连续切换目录
                active = bool(open_dialogs)

                if open_dialogs:
                    dlg_hwnd = open_dialogs[0]
                    # 必须等待对话框完成初始控件与默认目录挂载后再执行跳转
                    if FileAppPluginHost.is_dialog_ready(dlg_hwnd):
                        # 只跟随最近用过、仍在桌面上的资源管理器窗口的当前标签；没有合格目标时为空，不跳转
                        opened_folders = FileAppPluginHost.query_opened_explorer_folders(
                            preferred_explorer_hwnd=(
                                fg_hwnd
                                if fg_cls in ("CabinetWClass", "ExploreWClass")
                                else 0
                            ),
                            follow_target_only=True,
                        )
                        if opened_folders is None:
                            # 这一轮读不准（资源管理器正忙、正在切换标签等）：沿用上一轮读准的目标，不算变化
                            opened_folders = self._follow_folders.get(dlg_hwnd, [])
                        else:
                            self._follow_folders[dlg_hwnd] = opened_folders
                        target_folder = opened_folders[0][1] if opened_folders else ""
                        requested = target_folder.lower()
                        # 只有资源管理器那边换了位置（窗口、标签、目录，或最小化后恢复）才重新跳转；
                        # 切去资源管理器看一眼再回来时目标不变，不会把用户在对话框里自己选的位置拉回。
                        if self._requested_dialog_folders.get(dlg_hwnd) != requested:
                            self._requested_dialog_folders[dlg_hwnd] = requested
                            self._switched_dialog_hwnds.pop(dlg_hwnd, None)
                            # A→B→A 仍须重新核对地址，不能沿用之前 A 的成功记录。
                            self._switch_attempts.pop((dlg_hwnd, requested), None)
                            self._switch_retry_after.pop((dlg_hwnd, requested), None)

                        prev_switched_folder = self._switched_dialog_hwnds.get(dlg_hwnd)
                        is_new_dialog = dlg_hwnd not in self._switched_dialog_hwnds
                        is_explorer_folder_changed = bool(
                            target_folder
                            and prev_switched_folder is not None
                            and target_folder.lower() != prev_switched_folder.lower()
                        )

                        if is_new_dialog or is_explorer_folder_changed:
                            dlg_title = FileAppPluginHost.get_window_title(dlg_hwnd)
                            cur_dlg_dir = FileAppPluginHost.get_dialog_current_folder(
                                dlg_hwnd
                            )

                            # 若对话框本身已处于目标目录，直接标记完成
                            if target_folder and FileAppPluginHost.dialog_folder_matches(
                                cur_dlg_dir, target_folder
                            ):
                                self._switched_dialog_hwnds[dlg_hwnd] = target_folder
                                _trace_folder_follow(dlg_hwnd, "already-at-target", target_folder)
                            elif self.auto_switch_on_open and target_folder:
                                self._try_switch_dialog(dlg_hwnd, target_folder)
                            else:
                                self._switched_dialog_hwnds[dlg_hwnd] = target_folder

                            self._active_dialog_hwnd = dlg_hwnd

                            if self.on_dialog_detected:
                                try:
                                    self.on_dialog_detected(
                                        dlg_hwnd,
                                        dlg_title,
                                        target_folder,
                                        opened_folders,
                                    )
                                except Exception:
                                    pass

                # 清理已关闭的对话框 HWND
                if self._active_dialog_hwnd and not user32.IsWindow(
                    wintypes.HWND(self._active_dialog_hwnd)
                ):
                    closed_hwnd = self._active_dialog_hwnd
                    self._active_dialog_hwnd = 0
                    self._switched_dialog_hwnds.pop(closed_hwnd, None)
                    if self.on_dialog_closed:
                        try:
                            self.on_dialog_closed(closed_hwnd)
                        except Exception:
                            pass

                for old_hwnd in list(self._switched_dialog_hwnds.keys()):
                    if not user32.IsWindow(wintypes.HWND(old_hwnd)):
                        self._switched_dialog_hwnds.pop(old_hwnd, None)
                for old_hwnd in list(self._requested_dialog_folders):
                    if not user32.IsWindow(wintypes.HWND(old_hwnd)):
                        self._requested_dialog_folders.pop(old_hwnd, None)
                for old_hwnd in list(self._follow_folders):
                    if not user32.IsWindow(wintypes.HWND(old_hwnd)):
                        self._follow_folders.pop(old_hwnd, None)
                for attempt_key in list(self._switch_retry_after):
                    if not user32.IsWindow(wintypes.HWND(attempt_key[0])):
                        self._switch_retry_after.pop(attempt_key, None)
                        self._switch_attempts.pop(attempt_key, None)

            except Exception:
                pass

            self._wait(active)

        waiter, self._waiter = self._waiter, None
        if waiter is not None:
            waiter.close()


# ============================================================================
# 4. Double-Ctrl 低级键盘钩子监听器 (WH_KEYBOARD_LL)
# ============================================================================

class DoubleCtrlHookListener:
    """
    全局双击 Ctrl 呼出检测器：
    - 精准识别纯双击 Ctrl（排除 Ctrl+C / Ctrl+V 等组合键误触）
    - 同时支持 Ctrl+G（在系统文件对话框中直接跳转到当前最前端的资源管理器目录）
    """

    def __init__(
        self,
        on_double_ctrl: Callable[[], None],
        on_ctrl_g: Optional[Callable[[], None]] = None,
        double_tap_interval_sec: float = 0.38,
    ) -> None:
        # _bridge 必须先于 enabled 赋值：enabled 的 setter 会触发状态同步。
        self._bridge = None
        self.on_double_ctrl = on_double_ctrl
        self.on_ctrl_g = on_ctrl_g
        self.double_tap_interval_sec = double_tap_interval_sec
        self.enabled = True

        self._hook_id: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._running = False

        self._ctrl_down = False
        self._other_key_pressed_during_ctrl = False
        self._last_clean_ctrl_release_time = 0.0
        self._hook_proc_ref: Optional[LowLevelKeyboardProc] = None

    # 独立钩子进程模式下需要同步给子进程；值不变时不产生通信。
    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        if getattr(self, "_enabled", None) != value:
            self._enabled = value
            bridge = self._bridge
            if bridge is not None:
                bridge.push_state()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        import input_hook_client
        bridge = input_hook_client.shared_bridge()
        if bridge is not None:
            self._bridge = bridge
            if bridge.attach("keyboard", self):
                return
            self._bridge = None
        self._start_inproc()

    def _start_inproc(self) -> None:
        """原有的进程内键盘钩子线程；独立进程不可用或多次异常时回到这里。"""
        if not self._running or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._message_loop, name="LumiPinDoubleCtrlHook", daemon=True
        )
        self._thread.start()

    def _on_bridge_event(self, message) -> None:
        """独立钩子进程识别出的双击 Ctrl / Ctrl+G，与原钩子回调一样直接调用回调。"""
        kind = message[0]
        try:
            if kind == "double_ctrl":
                self.on_double_ctrl()
            elif kind == "ctrl_g" and self.on_ctrl_g:
                self.on_ctrl_g()
        except Exception:
            pass

    def stop(self) -> None:
        self._running = False
        bridge, self._bridge = self._bridge, None
        if bridge is not None:
            bridge.detach("keyboard", self)
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT

    def _low_level_handler(
        self, n_code: int, w_param: int, l_param: int
    ) -> int:
        if n_code >= 0 and l_param:
            if not self.enabled and not self.on_ctrl_g:
                return user32.CallNextHookEx(self._hook_id, n_code, w_param, l_param)
            kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            vk = kb.vkCode
            is_keydown = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
            is_keyup = w_param in (WM_KEYUP, WM_SYSKEYUP)
            is_ctrl_vk = vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL)

            if is_ctrl_vk:
                if is_keydown:
                    if not self._ctrl_down:
                        self._ctrl_down = True
                        self._other_key_pressed_during_ctrl = False
                elif is_keyup:
                    was_clean = self._ctrl_down and not self._other_key_pressed_during_ctrl
                    self._ctrl_down = False
                    if was_clean:
                        now = time.perf_counter()
                        elapsed = now - self._last_clean_ctrl_release_time
                        if 0.04 <= elapsed <= self.double_tap_interval_sec:
                            self._last_clean_ctrl_release_time = 0.0
                            try:
                                self.on_double_ctrl()
                            except Exception:
                                pass
                        else:
                            self._last_clean_ctrl_release_time = now
                    else:
                        self._last_clean_ctrl_release_time = 0.0
            else:
                if is_keydown:
                    self._other_key_pressed_during_ctrl = True
                    self._last_clean_ctrl_release_time = 0.0
                    # 检测 Ctrl + G (手动强制将对话框跳转到最新 Explorer 目录)
                    if self._ctrl_down and vk == VK_G and self.on_ctrl_g:
                        try:
                            self.on_ctrl_g()
                        except Exception:
                            pass

        return user32.CallNextHookEx(self._hook_id, n_code, w_param, l_param)

    def _message_loop(self) -> None:
        ShellInterop.attach_to_default_desktop()
        self._thread_id = kernel32.GetCurrentThreadId()
        self._hook_proc_ref = LowLevelKeyboardProc(self._low_level_handler)
        h_mod = kernel32.GetModuleHandleW(None)
        self._hook_id = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, self._hook_proc_ref, wintypes.HINSTANCE(h_mod), 0
        )

        msg = wintypes.MSG()
        while self._running:
            b_ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if b_ret <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._hook_id:
            user32.UnhookWindowsHookEx(self._hook_id)
            self._hook_id = None
