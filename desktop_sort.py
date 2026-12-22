"""仅查询和切换当前用户已有的桌面归类计划任务。"""

import ctypes
import locale
import os
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ET


class DesktopSortError(OSError):
    """可直接显示给用户的桌面归类错误。"""


def _task_name() -> str:
    try:
        return rf"\{os.getlogin()}-DesktopLayout-Minute"
    except OSError as exc:
        raise DesktopSortError("无法获取当前 Windows 用户") from exc


def _schtasks() -> str:
    # 不通过 PATH 或当前目录查找可执行文件。
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise DesktopSortError("无法获取 Windows 系统目录")
    return str(Path(buffer.value) / "schtasks.exe")


def _decode(data: bytes) -> str:
    # 重定向后可能是带或不带 BOM 的 UTF-16，也可能使用本机代码页。
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if b"\0" in data[:16]:
        return data.decode("utf-16-le" if data[:1] != b"\0" else "utf-16-be", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Python 3.10 尚无 locale.getencoding，mbcs 按 Windows 当前 ANSI 代码页解码。
        encoding = getattr(locale, "getencoding", None)
        return data.decode(encoding() if encoding else "mbcs", errors="replace")


def _run(name: str, option: str) -> str:
    query = option == "/XML"
    command = [_schtasks(), "/Query" if query else "/Change", "/TN", name, option]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DesktopSortError("桌面归类任务响应超时") from exc
    except OSError as exc:
        raise DesktopSortError("无法调用 Windows 任务计划程序") from exc
    if result.returncode:
        error = _decode(result.stderr or result.stdout).lower()
        if query and any(token in error for token in ("找不到", "不存在", "cannot find", "does not exist", "not found")):
            raise DesktopSortError("未配置桌面归类任务")
        if "拒绝访问" in error or "access is denied" in error:
            raise DesktopSortError("没有权限访问桌面归类任务")
        raise DesktopSortError("无法读取桌面归类任务" if query else "无法切换桌面归类任务")
    return _decode(result.stdout)


def _query(name: str) -> tuple[bool, Path]:
    xml = _run(name, "/XML")
    try:
        root = ET.fromstring(xml.strip())
    except ET.ParseError as exc:
        raise DesktopSortError("无法解析桌面归类任务") from exc

    # 默认已启用时 schtasks 会省略 Enabled。触发器的同名节点不表示任务开关。
    state = root.findtext("{*}Settings/{*}Enabled", "true").strip().lower()
    if state not in ("true", "false", "1", "0"):
        raise DesktopSortError("无法识别桌面归类任务状态")
    actions = root.findall("{*}Actions/*")
    action = root.find("{*}Actions/{*}Exec")
    if len(actions) != 1 or action is None:
        raise DesktopSortError("桌面归类任务的执行操作不匹配")
    command = action.findtext("{*}Command", "").strip()
    if command.startswith('"') and command.endswith('"'):
        command = command[1:-1]
    program = Path(command)
    if (not program.is_absolute() or program.drive.startswith("\\")
            or program.name.lower() != "desksort.exe"
            or action.findtext("{*}Arguments", "").strip() != "--scan"):
        raise DesktopSortError("桌面归类任务的执行操作不匹配")
    return state in ("true", "1"), program


def is_enabled() -> bool:
    """读取任务的实际启用状态。"""
    return _query(_task_name())[0]


def set_enabled(enabled: bool) -> None:
    """只变更启用状态。关闭时允许程序已经被移走。"""
    name = _task_name()
    current, program = _query(name)
    if current == enabled:
        return
    if enabled:
        try:
            exists = program.is_file()
        except OSError as exc:
            raise DesktopSortError("无法检查桌面归类程序") from exc
        if not exists:
            raise DesktopSortError("未找到桌面归类程序 DeskSort.exe")
    _run(name, "/Enable" if enabled else "/Disable")
    if _query(name)[0] != enabled:
        raise DesktopSortError("桌面归类开关未生效")
