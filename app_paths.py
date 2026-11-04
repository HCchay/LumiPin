"""程序目录、随包资源目录与用户数据目录的统一入口。

- 源码运行：程序与资源都在仓库目录，数据仍写在仓库内 userdata，与以往一致。
- 打包运行（PyInstaller onedir）：exe 所在目录只放程序，随包资源在 sys._MEIPASS（_internal），
  数据写入 %LOCALAPPDATA%\\LumiPin；程序目录只读或被整体替换升级都不影响已有数据。
- 设置环境变量 LUMIPIN_DATA_DIR 可指定其他数据目录，便于测试与排查。

本模块只用标准库，不导入 Qt / numpy，子进程宿主也可以放心使用。
"""
import os
from pathlib import Path
import sys

DATA_DIR_ENV = "LUMIPIN_DATA_DIR"
# 打包版在 %LOCALAPPDATA% 下的目录名；spine_export 的 logs\spine 也在这里。
DATA_DIR_NAME = "LumiPin"

# 与各模块原先的 os.path.abspath(__file__) 写法一致，不解析符号链接，源码版路径保持不变。
_SOURCE_DIR = Path(os.path.dirname(os.path.abspath(__file__)))


def is_frozen() -> bool:
    """是否为 PyInstaller 打包后的程序。"""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """打包版为 LumiPin.exe 所在目录；源码版为仓库目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return _SOURCE_DIR


def resource_dir() -> Path:
    """随程序分发的只读资源目录：打包版为 sys._MEIPASS（_internal），源码版为仓库目录。"""
    if is_frozen():
        bundle = getattr(sys, "_MEIPASS", None)
        return Path(bundle) if bundle else app_dir()
    return _SOURCE_DIR


def data_dir() -> Path:
    """用户数据目录（配置、历史、索引、日志）。只计算路径，不创建目录。

    优先级：环境变量 LUMIPIN_DATA_DIR → 打包版 %LOCALAPPDATA%\\LumiPin → 源码版仓库内 userdata。
    """
    override = os.environ.get(DATA_DIR_ENV, "").strip().strip('"')
    if override:
        return Path(os.path.abspath(os.path.expanduser(os.path.expandvars(override))))
    if is_frozen():
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / DATA_DIR_NAME
    return _SOURCE_DIR / "userdata"
