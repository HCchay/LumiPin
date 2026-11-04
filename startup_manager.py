"""当前用户的 Windows 登录启动项，不需要管理员权限。"""

import logging
from pathlib import Path
import subprocess
import sys
import threading
import time

import winreg


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "LumiPin"

_log = logging.getLogger(__name__)


class StartupVerifyError(OSError):
    """写入启动项后读回的内容不一致：常见于安全软件拦截了写入却仍返回成功。"""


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


def _value_exists() -> bool:
    """是否存在 LumiPin 启动项（不论内容是否指向当前程序）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, VALUE_NAME)
            return True
    except FileNotFoundError:
        return False


def needs_change(enabled: bool) -> bool:
    """实际启动项与目标状态是否不同。只读注册表，读取不会被安全软件挂起。"""
    if enabled:
        return not is_enabled()
    return _value_exists()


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
            raise StartupVerifyError("写入启动项后读回的内容不一致。")
    else:
        if not _value_exists():
            return
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                                0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            pass


def sync_startup(config) -> None:
    """旧配置缺少此项时默认开启，用户明确关闭后保持关闭。"""
    set_enabled(bool(config.get("System.AutoStart", True)))


def is_blocked_by_security_software(exc: BaseException) -> bool:
    """判断启动项修改是否多半被安全软件拦截。

    当前用户的 Run 项本身不需要管理员权限。实测打包版在火绒防护下写入时返回
    “拒绝访问”（WinError 5），而同一会话里的 PowerShell、python 都能以写权限打开该项，
    所以拒绝访问和“写入后读回不一致”都按安全软件拦截提示，而不是让用户去排查权限。
    """
    return (isinstance(exc, (PermissionError, StartupVerifyError))
            or getattr(exc, "winerror", None) == 5)


def describe_error(exc: OSError) -> str:
    """设置页弹窗用的说明：被拦截时提示加入信任区，其他错误保留原始信息便于排查。"""
    if is_blocked_by_security_software(exc):
        return ("Windows 没有接受开机启动项的修改，可能被火绒等安全软件拦截了。"
                "可将 LumiPin 所在文件夹加入信任区后重试。")
    return f"无法更新开机启动项：{exc}"


def _start_daemon_thread(target) -> None:
    threading.Thread(target=target, name="LumiAutoStart", daemon=True).start()


class StartupApplier:
    """在后台线程修改启动项，界面线程不等待注册表写入。

    实测火绒拦截打包版写 Run 项时，SetValueEx 会被挂起约 40 秒才返回“拒绝访问”；
    放在界面线程里，这段时间整个程序都没有响应。这里同一时间只运行一个写入任务，
    忙碌期间再次提交只记住最后一次的目标状态，当前任务结束后接着处理；
    全部处理完才调用一次 on_done(enabled, error)，error 为 None 表示成功。
    on_done 在后台线程里调用，界面层需要自己转回主线程。
    """

    def __init__(self, on_done, start_thread=None):
        self._on_done = on_done
        self._start_thread = start_thread or _start_daemon_thread
        self._lock = threading.Lock()
        self._busy = False
        self._pending = None

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def submit(self, enabled: bool) -> bool:
        """提交目标状态。启动项已经是目标状态时返回 False，不启动线程，也不会回调。"""
        enabled = bool(enabled)
        with self._lock:
            if self._busy:
                self._pending = enabled
                return True
        try:
            if not needs_change(enabled):
                return False
        except OSError:
            pass  # 读取失败时照常交给后台写入，由回调报告具体原因
        with self._lock:
            self._pending = enabled
            if self._busy:
                return True
            self._busy = True
        try:
            self._start_thread(self._run)
        except Exception:
            with self._lock:
                self._busy = False
                self._pending = None
            raise
        return True

    def _run(self) -> None:
        enabled, error = None, None
        while True:
            with self._lock:
                target, self._pending = self._pending, None
                if target is None:
                    self._busy = False
                    break
            enabled, error = target, None
            started = time.monotonic()
            try:
                set_enabled(target)
            except Exception as exc:  # 后台线程里的异常必须交给回调，不能静默丢失
                error = exc
                _log.warning("%s开机启动项失败（耗时 %.1f 秒）：%r", "登记" if target else "删除",
                             time.monotonic() - started, exc)
        try:
            self._on_done(enabled, error)
        except Exception:
            _log.warning("开机启动项结果回调失败", exc_info=True)
