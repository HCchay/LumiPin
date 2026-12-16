"""Windows 独立升级程序。只在 LumiPin 正常退出后替换程序文件，不动用户数据目录。"""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


EXE = 'LumiPin.exe'
HELPER = 'LumiPinUpdate.exe'
MANIFEST = '_internal/lumipin-build.json'
WORK_PREFIX = '.lumipin-update-'
# 保留顶层的用户文件、外部预设、快捷方式、卸载程序等。
MANAGED = (EXE, '_internal', '使用说明.txt')


def version_tuple(version):
    if not isinstance(version, str) or not re.fullmatch(r'(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){2}', version, re.ASCII):
        raise ValueError('版本号应为三段数字')
    return tuple(map(int, version.split('.')))


def check_layout(folder, version, *, incoming=False):
    """同时用于主程序和独立升级程序，旧版本号以程序构建信息为准。"""
    version_tuple(version)
    for path in (folder, folder / '_internal', folder / EXE, folder / MANIFEST, folder / '_internal' / HELPER):
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise ValueError('程序目录中存在重定向，请手动升级')
    if not (folder / EXE).is_file() or not (folder / '_internal' / HELPER).is_file():
        raise ValueError('缺少 LumiPin 主程序或升级程序')
    info = json.loads((folder / MANIFEST).read_text(encoding='utf-8'))
    if not isinstance(info, dict) or info.get('product') != 'LumiPin' or info.get('version') != version + '.0':
        raise ValueError('程序构建信息与版本不一致')
    if incoming and info.get('dirty') is not False:
        raise ValueError('只允许安装正式构建的升级包')
    return info


def _wait_for_exit(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if ctypes.get_last_error() == 87:  # 已退出
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(handle, 90000) != 0:
            raise RuntimeError('原程序尚未退出，未替换任何文件')
    finally:
        kernel.CloseHandle(handle)


def _move(source, destination):
    # 退出后图片处理子进程和杀毒软件可能还短暂占用文件。
    for attempt in range(41):
        try:
            source.rename(destination)
            return
        except PermissionError:
            if attempt == 40:
                raise
            time.sleep(.2)


def _start(folder, version):
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
    if version:
        # 先在无托盘、无 IPC 的模式下验证入口和 Qt 运行库，失败时不污染用户配置。
        probe = subprocess.run([str(folder / EXE), '--update-probe', version], cwd=folder, env=env, timeout=45)
        if probe.returncode:
            raise RuntimeError('新版启动自检未通过')
    app = subprocess.Popen([str(folder / EXE), '--autostart'], cwd=folder, env=env)
    if version:
        try:
            code = app.wait(timeout=8)
        except subprocess.TimeoutExpired:
            return
        raise RuntimeError(f'新版启动后提前退出（{code}）')


def install(work, current, target, *, start=_start):
    """同卷改名。先留好旧文件，再放入新版，失败时按相反顺序恢复。"""
    folder, new, backup = work.parent, work / 'LumiPin', work / 'previous'
    if version_tuple(target) <= version_tuple(current):
        raise ValueError('不能重复安装或降级')
    check_layout(folder, current)
    moved, added = [], []
    try:
        check_layout(new, target, incoming=True)
        backup.mkdir()
        for name in MANAGED:
            if (new / name).exists() and (folder / name).exists():
                _move(folder / name, backup / name)
                moved.append(name)
        # 主程序最后就位，缩短不完整的新版可以被启动的时间。
        for name in reversed(MANAGED):
            if (new / name).exists():
                _move(new / name, folder / name)
                added.append(name)
        start(folder, target)
    except Exception as exc:
        try:
            for name in reversed(added):
                _move(folder / name, new / name)
            for name in reversed(moved):
                _move(backup / name, folder / name)
        except Exception as rollback:
            raise RuntimeError(f'自动恢复未完成，请保留备份目录：\n{backup}\n{rollback}') from exc
        start(folder, None)
        raise RuntimeError(f'升级未完成，已重新启动原版本。\n{exc}') from exc
    shutil.rmtree(backup, ignore_errors=True)


def main():
    work = Path(sys.executable).resolve().parent
    if (not getattr(sys, 'frozen', False) or len(sys.argv) != 4
            or not work.name.startswith(WORK_PREFIX) or Path(sys.executable).name != HELPER):
        return 2
    try:
        pid = int(sys.argv[1])
        if pid < 1:
            return 2
        version_tuple(sys.argv[2])
        version_tuple(sys.argv[3])
    except ValueError:
        return 2
    try:
        _wait_for_exit(pid)
        install(work, sys.argv[2], sys.argv[3])
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, str(exc), 'LumiPin 更新未完成', 0x40010)
        return 1
    finally:
        # 升级程序自身仍被 Windows 占用，主程序启动后再清理。
        if not (work / 'previous').exists() or not any((work / 'previous').iterdir()):
            shutil.rmtree(work / 'LumiPin', ignore_errors=True)
            (work / 'finished').touch()
    return 0


if __name__ == '__main__':
    sys.exit(main())
