"""当前用户的 Windows 登录启动项，不需要管理员权限。"""

from pathlib import Path
import subprocess
import sys

import winreg


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "LumiPin"


def launch_arguments() -> list[str]:
    """源码使用 pythonw；打包版使用自身，绝不继承截图等临时参数。"""
    executable = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        args = [str(executable)]
    else:
        executable = executable.with_name("pythonw.exe")
        if not executable.is_file():
            raise OSError("未找到 pythonw.exe，无法在后台启动 LumiPin。")
        script = Path(__file__).resolve().with_name("main.py")
        args = [str(executable), str(script)]
    return args + ["--autostart"]


def startup_command() -> str:
    return subprocess.list2cmdline(launch_arguments())


def is_enabled() -> bool:
    """读取实际启动项，设置页不会把注册失败显示成已开启。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, kind = winreg.QueryValueEx(key, VALUE_NAME)
            return kind == winreg.REG_SZ and value == startup_command()
    except FileNotFoundError:
        return False


def set_enabled(enabled: bool) -> None:
    """只修改 LumiPin 自己的启动项；重复应用不重复写注册表。"""
    if enabled:
        command = startup_command()
        if is_enabled():
            return
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY,
                               0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)
        if not is_enabled():
            raise OSError("Windows 启动项写入后校验失败。")
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                                0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            pass


def sync_startup(config) -> None:
    """旧配置缺少此项时默认开启，用户明确关闭后保持关闭。"""
    set_enabled(bool(config.get("System.AutoStart", True)))
