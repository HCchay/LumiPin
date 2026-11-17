"""程序目录、随包资源目录与用户数据目录的统一入口。

- 源码运行：程序与资源都在仓库目录，数据仍写在仓库内 userdata，与以往一致。
- 打包运行（PyInstaller onedir）：exe 所在目录只放程序，随包资源在 sys._MEIPASS（_internal），
  数据写入 %LOCALAPPDATA%\\LumiPin；程序目录只读或被整体替换升级都不影响已有数据。
- 设置环境变量 LUMIPIN_DATA_DIR 可指定其他数据目录，便于测试与排查。
- 打包版没有独立的 python.exe：子进程宿主统一为 LumiPin.exe --host <name>，命令由 host_command 生成。
- 打包版随包附带 FFmpeg 与 SpineBake 引擎（含 Node），位置由 bundled_ffmpeg / bundled_spine_bake 给出，
  并优先于同事电脑上已安装的同名程序；源码版两者都返回 None，查找顺序不变。

本模块只用标准库，不导入 Qt / numpy，子进程宿主也可以放心使用。
"""
import os
from pathlib import Path
import subprocess
import sys

DATA_DIR_ENV = "LUMIPIN_DATA_DIR"
# 打包版在 %LOCALAPPDATA% 下的目录名；spine_export 的 logs\spine 也在这里。
DATA_DIR_NAME = "LumiPin"
# STARTUPINFO.dwFlags：子进程启动时不显示“后台工作中”光标。
STARTF_FORCEOFFFEEDBACK = 0x00000080
# 随包工具相对 resource_dir() 的位置；打包脚本（packaging/build_package.py）按同样的位置放置文件。
BUNDLED_FFMPEG_DIR = ("imageio_ffmpeg", "binaries")
BUNDLED_SPINE_BAKE_DIR = "spine-bake"
BUNDLED_PS_SHORTCUTS_DIR = ("presets", "photoshop")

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


def host_command(name: str, script) -> list:
    """OCR / PS 子进程宿主的启动命令。

    - 打包版：没有独立的 python.exe 与 .py 宿主脚本，统一为 [LumiPin.exe, "--host", name]，由 main.py 分派。
    - 源码版：[python.exe, "-B", 宿主脚本]；当前解释器若是 pythonw.exe，换成同目录的 python.exe，与原先写法一致。
    """
    if is_frozen():
        return [sys.executable, "--host", name]
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    return [str(python), "-B", str(script)]


def child_startupinfo():
    """子进程的 STARTUPINFO：关闭启动时的忙碌光标。

    打包版子进程同为窗口程序（LumiPin.exe），系统默认会在它启动后的几秒内显示“后台工作中”光标；
    OCR / PS 子进程没有消息循环，光标要等到超时才恢复。源码版的 python.exe 是控制台程序，设置后也没有副作用。
    subprocess 会复制这里的对象再补上标准句柄标志，本标志会保留。
    """
    if sys.platform != "win32":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= STARTF_FORCEOFFFEEDBACK
    return info


def bundled_ffmpeg():
    """打包版随包的 ffmpeg.exe（imageio-ffmpeg 自带的二进制）；源码版或文件缺失时返回 None。

    只查找文件，不运行；也不调用 imageio_ffmpeg.get_ffmpeg_exe()，它会不限时地运行一次 -version。
    """
    if not is_frozen():
        return None
    folder = resource_dir().joinpath(*BUNDLED_FFMPEG_DIR)
    try:
        for path in sorted(folder.glob("ffmpeg*.exe")):
            if path.is_file():
                return path
    except OSError:
        pass
    return None


def bundled_spine_bake():
    """打包版随包的 SpineBake 引擎目录；源码版或目录里没有 queue-cli.mjs 时返回 None。"""
    if not is_frozen():
        return None
    root = resource_dir() / BUNDLED_SPINE_BAKE_DIR
    return root if (root / "queue-cli.mjs").is_file() else None


def bundled_ps_shortcuts_dir() -> Path:
    """随程序分发的 Photoshop 快捷键预设模板目录（源码版与打包版均可用）。"""
    return resource_dir().joinpath(*BUNDLED_PS_SHORTCUTS_DIR)
