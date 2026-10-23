"""调用 Unity 原生复制路径菜单，不安装插件、不写入工程。"""
import ctypes
from ctypes import wintypes as w


class UnityMenu:
    def __init__(self):
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        signatures = {
            'GetMenu': ([w.HWND], w.HMENU),
            'GetSubMenu': ([w.HMENU, ctypes.c_int], w.HMENU),
            'GetMenuItemCount': ([w.HMENU], ctypes.c_int),
            'GetMenuStringW': ([w.HMENU, w.UINT, w.LPWSTR, ctypes.c_int, w.UINT], ctypes.c_int),
            'GetMenuItemID': ([w.HMENU, ctypes.c_int], w.UINT),
            'GetMenuState': ([w.HMENU, w.UINT, w.UINT], w.UINT),
            'GetAncestor': ([w.HWND, w.UINT], w.HWND),
            'GetWindowThreadProcessId': ([w.HWND, ctypes.POINTER(w.DWORD)], w.DWORD),
            'PostMessageW': ([w.HWND, w.UINT, w.WPARAM, w.LPARAM], w.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.user, name)
            function.argtypes, function.restype = args, result

    def _item(self, menu, labels):
        matches = []
        for index in range(self.user.GetMenuItemCount(menu)):
            text = ctypes.create_unicode_buffer(512)
            self.user.GetMenuStringW(menu, index, text, len(text), 0x400)
            label = text.value.split('\t')[0].replace('&', '').strip()
            if label in labels:
                matches.append(index)
        if len(matches) != 1:
            raise ValueError('未找到 Unity 对应的资源菜单，请在 Project 窗口选择资源后重试')
        return matches[0]

    def find(self, window, labels=None):
        owner = window.hwnd
        menu = self.user.GetMenu(owner)
        if not menu:
            owner = self.user.GetAncestor(window.hwnd, 3)  # GA_ROOTOWNER，兼容浮动 Project 窗口。
            pid = w.DWORD()
            self.user.GetWindowThreadProcessId(owner, ctypes.byref(pid))
            if pid.value != window.pid:
                raise ValueError('无法定位原 Unity 主窗口，请回到 Unity 主窗口重试')
            menu = self.user.GetMenu(owner)
        if not menu:
            raise ValueError('无法读取 Unity 菜单，请回到 Unity 主窗口重试')
        assets_index = self._item(menu, {'Assets', '资源', '资产'})
        assets = self.user.GetSubMenu(menu, assets_index)
        copy_index = self._item(assets, labels or {'Copy Path', '复制路径', '复制资源路径'})
        command = self.user.GetMenuItemID(assets, copy_index)
        state = self.user.GetMenuState(assets, copy_index, 0x400)
        if state == 0xFFFFFFFF or state & 3 or not 0 < command < 65536:
            raise ValueError('当前资源动作不可用，请在 Unity 的 Project 窗口选择资源')
        return owner, command

    def invoke(self, owner, command):
        if not self.user.PostMessageW(owner, 0x111, command, 0):  # WM_COMMAND，ID 来自本次菜单读取。
            raise ValueError('Unity 未接受资源菜单命令，请检查权限或稍后重试')


def _invoke_asset_menu(window, native, menus=None, labels=None):
    if window.executable != 'unity.exe' or not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('原 Unity 窗口已切换，未执行资源动作')
    menus = menus or UnityMenu()
    owner, command = menus.find(window) if labels is None else menus.find(window, labels)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('原 Unity 窗口已切换，未执行资源动作')
    menus.invoke(owner, command)


def copy_asset_paths(window, native, menus=None):
    _invoke_asset_menu(window, native, menus)


def reveal_asset_folder(window, native, menus=None):
    _invoke_asset_menu(window, native, menus, {'Show in Explorer', 'Reveal in Explorer',
                       '在资源管理器中显示', '在文件资源管理器中显示', '在资源管理器中查看'})


def valid_asset_paths(text):
    paths = [line.strip().replace('\\', '/') for line in text.splitlines() if line.strip()]
    if not paths or any(not (p in ('Assets', 'Packages') or p.startswith(('Assets/', 'Packages/')))
                        or '..' in p.split('/') for p in paths):
        raise ValueError('未取得 Unity 资源路径，请在 Project 窗口选择资源后重试')
    return list(dict.fromkeys(paths))
