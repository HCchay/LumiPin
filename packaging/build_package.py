# -*- coding: utf-8 -*-
"""LumiPin 同事版打包脚本：PyInstaller 文件夹版（onedir），随包附带 SpineBake、Node.js 与 FFmpeg。

用法（任意目录下用 Python 3.12 运行；本机需要已安装 uv 与 git，首次构建需要联网）：

    python packaging/build_package.py                  # 完整构建，输出 dist/LumiPin 文件夹与 zip
    python packaging/build_package.py --skip-zip       # 只生成 dist/LumiPin，便于先在本机验证
    python packaging/build_package.py --refresh-venv   # 删除并重新创建打包用虚拟环境

主要步骤：
  1. 记录源码提交号；已跟踪文件有未提交的改动时，版本号带 -dirty；
  2. 用 uv 创建独立虚拟环境（默认 %LOCALAPPDATA%\\LumiPinBuild\\venv，可用 --venv 指定），
     按 packaging/requirements.txt 精确安装并逐个核对，再把 PyQt5 自带的旧版 VC 运行库换成系统版本；
  3. 渲染图标、写入 Windows 版本信息，生成 spec 并运行 PyInstaller；
  4. 用系统里较新的 VC 运行库替换包内旧版（避免 onnxruntime 与 Qt 自带的旧版冲突），删除用不到的软件 OpenGL；
  5. 从 SpineBake 仓库的固定提交导出生产文件，附带官方 Node.js（校验 SHA-256）与生产依赖，生成清单并自检；
  6. 写入构建信息与使用说明，扫描包内是否含有 API Key、用户数据等不应分发的内容；
  7. 统计体积，打成 zip，并生成同名 .sha256 校验文件。

脚本不会修改源码、用户数据或正在运行的 LumiPin；除虚拟环境外，中间文件都放在 build/package 下，可以随时删除。

虚拟环境的路径只能包含英文、数字等 ASCII 字符：PyQt5 会把自身位置写进内嵌的 qt.conf，路径里的中文会变成
“?”，Qt 随之找不到插件目录。这会让 PyInstaller 漏收 Qt 插件，渲染图标时也会因找不到平台插件而停住。
仓库所在目录含中文没有关系，构建产物和缓存仍放在仓库的 build、dist 下。
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from ctypes import wintypes
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import app_paths  # noqa: E402  只用标准库；随包工具的位置以它为准，避免两处写法不一致

PACKAGING = REPO / "packaging"
BUILD = REPO / "build" / "package"
DIST = REPO / "dist"
APP_NAME = "LumiPin"
APP_DIST = DIST / APP_NAME
INTERNAL = APP_DIST / "_internal"
REQUIREMENTS = PACKAGING / "requirements.txt"
USAGE_TEMPLATE = PACKAGING / "使用说明.txt"
PYTHON_REQUEST = "3.12.14"

NODE_VERSION = "24.16.0"
NODE_FOLDER = f"node-v{NODE_VERSION}-win-x64"
NODE_ARCHIVE = f"{NODE_FOLDER}.zip"
NODE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/{NODE_ARCHIVE}"
NODE_SHA256 = "edaca9bd58ec8e92037dac4e877d52f6b8f430b81c18b57e264b4e2fb111cd56"

# SpineBake：已通过自带测试与 LumiPin 契约测试的提交；文件清单与该提交的 Build-Portable.ps1 保持一致。
SPINEBAKE_REF = "9b51580f522f339ccd4722b1abaafa0916930f6b"
SPINEBAKE_FILES = (
    "target-runtime.mjs", "target-versions.mjs", "target-versions.json", "bake.mjs", "diagnostics.mjs",
    "gpu-bridge.mjs", "gpu-fit-worker.mjs", "gpu-fit.wgsl", "image-validation.mjs", "key-counts.mjs",
    "output-safety.mjs", "preflight.mjs", "project.mjs", "quality.mjs", "quality-presets.json",
    "queue-cli.mjs", "queue.mjs", "simplify.mjs", "verify.mjs", "export38.json", "export38-binary.json",
    "package.json", "package-lock.json", "README.md", "THIRD_PARTY.md",
    "progress.mjs", "USER-GUIDE.md", "DATA-HANDLING.md", "RELEASE-NOTES.md", "verify-delivery.mjs",
    "delivery.mjs", "editor-failure.mjs", "failure-help.json", "verify-package.mjs", "PORTABLE-README.md",
    "diagnostic-summary.mjs", "diagnostics-cli.mjs", "queue-history.mjs", "history-cli.mjs",
)
SPINEBAKE_DIRS = ("verification-runtime", "licenses")
# 生产依赖必须齐全；webgpu 属于可选依赖（GPU 实验功能），同事版默认 CPU 串行处理，不随包。
SPINEBAKE_DEPENDENCIES = ("@esotericsoftware/spine-core", "pngjs", "spine41", "spine42")
SPINEBAKE_OMITTED = ("webgpu",)

# 子进程宿主由 main.py --host 静态导入；这里再声明一次，防止以后改成延迟导入时被漏收。
# Spine 关键帧精简的读写与算法模块在 spine_keyopt.run_keyopt_batch 内按需导入，同样显式声明；
# 精简 3.8 工程的 spine_keyopt_project 由 spine_keyopt.run_spine_batch 按需导入，也一并列出。
HIDDEN_IMPORTS = ("input_hook_host", "ocr_worker_host", "photoshop_worker_host",
                  "spine_keyopt", "spine38_format", "spine_keyopt_engine", "spine_keyopt_project",
                  "video_merge", "video_merge_dialog", "video_compress")
EXCLUDES = ("pypinyin", "tkinter", "_tkinter", "tests", "pytest", "IPython", "matplotlib")

# 只替换与 System32 同名的 VC 运行库；numpy.libs 等改过名的私有副本互不影响，保持原样。
VC_RUNTIME_NAMES = (
    "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "msvcp140_atomic_wait.dll", "msvcp140_codecvt_ids.dll",
    "vcruntime140.dll", "vcruntime140_1.dll", "vcruntime140_threads.dll", "concrt140.dll",
)
# Qt 的软件 OpenGL 兜底库（约 20 MB）；LumiPin 只用 QPainter 光栅绘制，不创建 OpenGL 上下文。
DROP_FILES = ("opengl32sw.dll",)

# 安全扫描：OpenAI 风格密钥、配置里疑似密钥的字段名、不应分发的用户数据文件。
# OpenSSH 的 FIDO 安全密钥算法名（如 sk-ssh-ed25519-cert-v01@openssh.com，随 FFmpeg 内的 libssh 打包）是公开标识符，不算密钥。
OPENAI_STYLE_KEY = re.compile(rb"sk-(?!(?:ssh-ed25519|ecdsa-sha2-nistp\d+)(?:-cert-v01)?@openssh\.com)"
                              rb"[A-Za-z0-9][A-Za-z0-9_-]{19,}")
SECRET_FIELD = re.compile(r"api[_-]?key|secret|token|password|passwd|access[_-]?key|^key$", re.IGNORECASE)
FORBIDDEN_NAMES = {"lumipinconfig.json", "pixpinconfig.json"}
FORBIDDEN_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3", ".log")
SCAN_CHUNK = 8 << 20

TOTAL_STEPS = 9


class BuildError(RuntimeError):
    """构建中止；消息会直接显示给运行脚本的人。"""


# ------------------------------------------------------------------ 通用小工具

def log(message: str = "") -> None:
    print(message, flush=True)


def step(index: int, title: str) -> None:
    log(f"\n[{index}/{TOTAL_STEPS}] {title}")


def clean_env(**extra: str) -> dict:
    """子进程环境：去掉可能把其他 Python 环境或其他 Qt 插件目录混进来的变量。"""
    dropped = {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV", "QT_QPA_PLATFORM",
               "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"}
    env = {key: value for key, value in os.environ.items() if key.upper() not in dropped}
    env.update(extra)
    return env


def run(command, *, cwd=None, env=None, timeout=None, check=True) -> subprocess.CompletedProcess:
    command = [str(part) for part in command]
    try:
        result = subprocess.run(command, cwd=cwd, env=env or clean_env(), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError as exc:
        raise BuildError(f"找不到程序：{command[0]}（{exc}）") from exc
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"命令超过 {timeout} 秒仍未结束，已停止：{' '.join(command)}") from exc
    if check and result.returncode != 0:
        output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip().splitlines()
        tail = "\n".join(output[-40:])
        raise BuildError(f"命令失败（退出码 {result.returncode}）：{' '.join(command)}\n{tail}")
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def human_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def remove_tree(path: Path, hint: str) -> None:
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise BuildError(f"无法删除 {path}：{exc}\n{hint}") from exc


# ------------------------------------------------------------------ 1. 源码版本

def app_version() -> tuple:
    text = (REPO / "config_manager.py").read_text(encoding="utf-8")
    match = re.search(r'"Version"\s*:\s*"(\d+)\.(\d+)\.(\d+)\.(\d+)"', text)
    if not match:
        raise BuildError('没有在 config_manager.py 里找到 "Version": "x.y.z.w"')
    return tuple(int(part) for part in match.groups())


def source_revision() -> tuple:
    git = ["git", "-c", "core.quotepath=false"]
    commit = run([*git, "rev-parse", "--short=7", "HEAD"], cwd=REPO, timeout=120).stdout.strip()
    dirty = bool(run([*git, "status", "--porcelain", "--untracked-files=no"], cwd=REPO, timeout=300).stdout.strip())
    others = run([*git, "ls-files", "--others", "--exclude-standard"], cwd=REPO, timeout=300).stdout.splitlines()
    untracked = [path for path in others
                 if path.endswith(".py") and ("/" not in path or path.startswith("search_core/"))]
    return commit, dirty, untracked


# ------------------------------------------------------------------ 2. 虚拟环境

def find_uv() -> Path:
    for candidate in (shutil.which("uv"), Path.home() / ".local" / "bin" / "uv.exe"):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise BuildError("没有找到 uv。请先安装 uv（https://docs.astral.sh/uv/），再重新运行。")


def parse_requirements(path: Path) -> dict:
    pins = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)", line)
        if not match:
            raise BuildError(f"{path.name} 只接受“包名==版本”的精确写法：{raw}")
        pins[normalize_name(match.group(1))] = match.group(2)
    return pins


def installed_packages(uv: Path, python: Path) -> dict:
    packages = {}
    for line in run([uv, "pip", "freeze", "--python", python], timeout=300).stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)", line)
        if not match:
            raise BuildError(f"虚拟环境里有无法核对版本的包：{line}")
        packages[normalize_name(match.group(1))] = match.group(2)
    return packages


def check_venv_location(venv: Path) -> None:
    """PyQt5 内嵌的 qt.conf 会把路径里的非 ASCII 字符写成“?”，所以虚拟环境只能放在纯英文路径下。"""
    if not str(venv).isascii():
        raise BuildError(f"虚拟环境路径含有中文等非 ASCII 字符：{venv}\n"
                         "PyQt5 在这类路径下找不到 Qt 插件，打出的包会缺少界面插件。"
                         "请用 --venv 指定只含英文、数字的目录，例如 --venv D:\\LumiPinBuild\\venv。")


def check_venv_qt(python: Path) -> str:
    """确认 PyQt5 报告的插件目录真实存在（PyInstaller 按这个目录收集 Qt 插件）；只加载 QtCore，不会弹窗。"""
    probe = ("import os, sys\n"
             "from PyQt5.QtCore import QLibraryInfo\n"
             "path = QLibraryInfo.location(QLibraryInfo.PluginsPath)\n"
             "print(path)\n"
             "sys.exit(0 if os.path.isfile(os.path.join(path, 'platforms', 'qwindows.dll')) else 3)\n")
    result = run([python, "-c", probe], env=clean_env(PYTHONIOENCODING="utf-8"), timeout=60, check=False)
    path = (result.stdout or "").strip()
    if result.returncode != 0:
        detail = path or (result.stderr or "").strip()[-400:]
        raise BuildError(f"PyQt5 报告的 Qt 插件目录里没有 platforms/qwindows.dll：{detail}\n"
                         "通常是虚拟环境路径含非 ASCII 字符，或 PyQt5-Qt5 没有装完整；可加 --refresh-venv 重建。")
    return path


def prepare_venv(uv: Path, venv: Path, refresh: bool) -> tuple:
    venv = Path(os.path.abspath(venv))
    check_venv_location(venv)
    python = venv / "Scripts" / "python.exe"
    stamp_file = venv / "lumipin-build-stamp.txt"
    pins = parse_requirements(REQUIREMENTS)
    stamp = hashlib.sha256(REQUIREMENTS.read_bytes() + PYTHON_REQUEST.encode()).hexdigest()
    reuse = (not refresh and python.is_file() and stamp_file.is_file()
             and stamp_file.read_text(encoding="ascii", errors="replace").strip() == stamp)
    if reuse:
        log(f"  依赖清单没有变化，沿用已有的虚拟环境：{venv}")
    else:
        if venv.is_dir() and any(venv.iterdir()) and not (venv / "pyvenv.cfg").is_file():
            raise BuildError(f"{venv} 已存在但不是虚拟环境；为避免误删其中的文件，请用 --venv 换一个空目录。")
        remove_tree(venv, "请关闭正在使用该虚拟环境的程序后重试。")
        BUILD.mkdir(parents=True, exist_ok=True)
        venv.parent.mkdir(parents=True, exist_ok=True)
        log(f"  创建虚拟环境（Python {PYTHON_REQUEST}）：{venv}")
        run([uv, "venv", "--python", PYTHON_REQUEST, venv], cwd=BUILD, timeout=600)
        log("  按 requirements.txt 安装依赖（首次需要联网下载，约几分钟）")
        run([uv, "pip", "install", "--python", python, "-r", REQUIREMENTS], cwd=BUILD, timeout=3600)
    installed = installed_packages(uv, python)
    extra = sorted(set(installed) - set(pins))
    missing = sorted(set(pins) - set(installed))
    wrong = sorted(name for name in set(pins) & set(installed) if pins[name] != installed[name])
    if extra or missing or wrong:
        lines = [f"  多装：{name}=={installed[name]}" for name in extra]
        lines += [f"  缺少：{name}=={pins[name]}" for name in missing]
        lines += [f"  版本不同：{name} 期望 {pins[name]}，实际 {installed[name]}" for name in wrong]
        raise BuildError("虚拟环境与 requirements.txt 不一致（可加 --refresh-venv 重建，"
                         "或把新增的下级依赖写进清单）：\n" + "\n".join(lines))
    stamp_file.write_text(stamp + "\n", encoding="ascii")
    # PyQt5-Qt5 自带 14.26 版 VC 运行库。PyInstaller 分析依赖时会在同一进程里先导入 PyQt5、再导入 onnxruntime，
    # 旧版 msvcp140.dll 会让新版 onnxruntime 直接崩溃（0xC0000005），所以先换成 System32 的新版，与包内的处理一致。
    replaced, _kept = align_vc_runtime(venv / "Lib" / "site-packages")
    if replaced:
        log(f"  虚拟环境内 {len(replaced)} 个旧版 VC 运行库已换成系统版本（{replaced[0][1]}）")
    version = run([python, "-c", "import sys; print(sys.version.split()[0])"], timeout=60).stdout.strip()
    plugins = check_venv_qt(python)
    log(f"  虚拟环境 Python {version}，已核对 {len(installed)} 个包；Qt 插件目录 {plugins}")
    return python, installed, version


# ------------------------------------------------------------------ 3. 图标、版本信息与 spec

def render_icon(python: Path) -> Path:
    icon = BUILD / "LumiPin.ico"
    # 找不到 Qt 平台插件时，Qt 会弹出看不见的错误框并一直等待，所以这里必须限时。
    result = run([python, PACKAGING / "render_icon.py", icon],
                 env=clean_env(QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"), timeout=120)
    log("  " + (result.stdout.strip().splitlines() or ["已生成图标"])[-1])
    return icon


def write_version_file(version: tuple, product_version: str) -> Path:
    path = BUILD / "version_info.txt"
    dotted = ".".join(str(part) for part in version)
    strings = [("FileDescription", "LumiPin 流光贴"), ("FileVersion", dotted), ("InternalName", APP_NAME),
               ("OriginalFilename", f"{APP_NAME}.exe"), ("ProductName", APP_NAME),
               ("ProductVersion", product_version)]
    table = ",\n".join(f"        StringStruct({key!r}, {value!r})" for key, value in strings)
    path.write_text(f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={version!r},
    prodvers={version!r},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('080404B0', [
{table}
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
""", encoding="utf-8")
    return path


def write_spec(icon: Path, version_file: Path) -> Path:
    spec = BUILD / f"{APP_NAME}.spec"
    presets_dir = REPO / "presets" / "photoshop"
    preset_datas = [(str(presets_dir), "presets/photoshop")] if presets_dir.is_dir() else []
    spec.write_text(f"""# -*- mode: python ; coding: utf-8 -*-
# 由 packaging/build_package.py 生成，每次构建都会覆盖，请不要手工修改。
from PyInstaller.utils.hooks import collect_data_files

# rapidocr 的模型与配置；imageio-ffmpeg 自带的 ffmpeg.exe（位置与 app_paths.BUNDLED_FFMPEG_DIR 一致）。
datas = collect_data_files('rapidocr_onnxruntime')
datas += collect_data_files('imageio_ffmpeg', subdir='binaries')
datas += {preset_datas!r}

a = Analysis(
    [{str(REPO / 'main.py')!r}],
    pathex=[{str(REPO)!r}],
    binaries=[],
    datas=datas,
    hiddenimports={list(HIDDEN_IMPORTS)!r},
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes={list(EXCLUDES)!r},
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name={APP_NAME!r},
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon={str(icon)!r},
    version={str(version_file)!r},
    contents_directory='_internal',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name={APP_NAME!r},
)
""", encoding="utf-8")
    return spec


# ------------------------------------------------------------------ 4. PyInstaller

def run_pyinstaller(python: Path, spec: Path) -> None:
    remove_tree(APP_DIST, "请先退出正在运行的打包版 LumiPin（托盘菜单 → 退出），"
                          "并关闭打开着该文件夹的资源管理器窗口后重试。")
    log_path = BUILD / "pyinstaller.log"
    command = [python, "-m", "PyInstaller", "--noconfirm", "--clean",
               "--distpath", DIST, "--workpath", BUILD / "pyinstaller", spec]
    started = time.monotonic()
    with log_path.open("w", encoding="utf-8") as stream:
        try:
            result = subprocess.run([str(part) for part in command], cwd=REPO, stdout=stream,
                                    stderr=subprocess.STDOUT, env=clean_env(PYTHONIOENCODING="utf-8"),
                                    timeout=3600)
        except subprocess.TimeoutExpired as exc:
            raise BuildError(f"PyInstaller 超过 1 小时仍未结束，已停止；日志：{log_path}") from exc
    if result.returncode != 0:
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-60:]
        raise BuildError("PyInstaller 构建失败，日志末尾：\n" + "\n".join(tail) + f"\n完整日志：{log_path}")
    if not (APP_DIST / f"{APP_NAME}.exe").is_file() or not INTERNAL.is_dir():
        raise BuildError(f"PyInstaller 没有生成预期的 {APP_DIST / (APP_NAME + '.exe')}")
    platform_plugin = INTERNAL / "PyQt5" / "Qt5" / "plugins" / "platforms" / "qwindows.dll"
    if not platform_plugin.is_file():
        raise BuildError(f"包里缺少 Qt 平台插件 {platform_plugin.relative_to(APP_DIST)}，"
                         f"同事电脑上会无法启动；请检查日志：{log_path}")
    log(f"  完成，用时 {time.monotonic() - started:.0f} 秒；日志：{log_path}")
    report_missing_modules()


def build_updater(python: Path, icon: Path) -> None:
    # 主程序退出后其运行库才能替换，升级程序必须能独立运行。
    log("  构建独立升级程序 LumiPinUpdate.exe")
    target = BUILD / "updater"
    target.mkdir(parents=True, exist_ok=True)
    run([python, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed", "--noupx",
         "--name", "LumiPinUpdate", "--icon", icon, "--distpath", target / "dist",
         "--workpath", target / "work", "--specpath", target, REPO / "update_installer.py"],
        cwd=REPO, timeout=600)
    shutil.copyfile(target / "dist" / "LumiPinUpdate.exe", INTERNAL / "LumiPinUpdate.exe")


def report_missing_modules() -> None:
    """只提示由 LumiPin 自己的模块导入、却没能收集到的模块；第三方库的可选依赖缺失属于正常现象。"""
    warn = BUILD / "pyinstaller" / APP_NAME / f"warn-{APP_NAME}.txt"
    if not warn.is_file():
        return
    own = {path.stem for path in REPO.glob("*.py")}
    own |= {"search_core"} | {f"search_core.{path.stem}" for path in (REPO / "search_core").glob("*.py")}
    notes = []
    for line in warn.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"missing module named '?([^'\s]+)'? - imported by (.+)$", line)
        if not match:
            continue
        module, importers = match.groups()
        ours = [f"{name}（{kinds}）" for name, kinds in re.findall(r"([\w.]+) \(([^)]*)\)", importers)
                if name in own]
        if ours:
            notes.append(f"  · {module} ← {'，'.join(ours)}")
    if notes:
        log(f"  提示：以下模块由 LumiPin 代码导入但没有打进包（通常是可选依赖，可对照 {warn.name} 确认）：")
        for note in notes[:20]:
            log(note)


# ------------------------------------------------------------------ 5. 运行库整理

class _FixedFileInfo(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        "dwSignature", "dwStrucVersion", "dwFileVersionMS", "dwFileVersionLS", "dwProductVersionMS",
        "dwProductVersionLS", "dwFileFlagsMask", "dwFileFlags", "dwFileOS", "dwFileType", "dwFileSubtype",
        "dwFileDateMS", "dwFileDateLS")]


def file_version(path: Path):
    """读取 PE 文件的 FileVersion（四段整数）；没有版本资源时返回 None。"""
    version = ctypes.WinDLL("version", use_last_error=True)
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    version.GetFileVersionInfoW.restype = wintypes.BOOL
    version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                       ctypes.POINTER(wintypes.UINT)]
    version.VerQueryValueW.restype = wintypes.BOOL
    handle = wintypes.DWORD()
    size = version.GetFileVersionInfoSizeW(str(path), ctypes.byref(handle))
    if not size:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
        return None
    pointer, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)) or not pointer.value:
        return None
    info = _FixedFileInfo.from_address(pointer.value)
    if info.dwSignature != 0xFEEF04BD:
        return None
    return (info.dwFileVersionMS >> 16, info.dwFileVersionMS & 0xFFFF,
            info.dwFileVersionLS >> 16, info.dwFileVersionLS & 0xFFFF)


def dotted(version) -> str:
    return ".".join(str(part) for part in version) if version else "未知"


def align_vc_runtime(root: Path) -> tuple:
    """把 root 下与 System32 同名、但版本更旧的 VC 运行库换成 System32 的版本。

    返回 (替换记录, 保留记录)，每条记录是 (相对路径, 说明)。改过名的私有副本（如 numpy.libs）不在名单内，保持原样。
    """
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    replaced, kept = [], []
    for path in sorted(root.rglob("*.dll")):
        name = path.name.lower()
        if name not in VC_RUNTIME_NAMES:
            continue
        relative = path.relative_to(root).as_posix()
        source = system32 / name
        new = file_version(source) if source.is_file() else None
        old = file_version(path)
        if new is None or old is None or new <= old:
            reason = "系统中没有可比较的版本" if new is None or old is None else f"包内 {dotted(old)} 不旧于系统 {dotted(new)}"
            kept.append((relative, reason))
            continue
        shutil.copy2(source, path)
        replaced.append((relative, f"{dotted(old)} → {dotted(new)}"))
    return replaced, kept


def tidy_runtime() -> None:
    replaced, kept = align_vc_runtime(APP_DIST)
    for relative, reason in kept:
        log(f"  保留 {relative}：{reason}")
    for relative, change in replaced:
        log(f"  替换 {relative}：{change}")
    log(f"  VC 运行库：替换 {len(replaced)} 个，保留 {len(kept)} 个")
    for name in DROP_FILES:
        for path in APP_DIST.rglob(name):
            size = path.stat().st_size
            path.unlink()
            log(f"  删除 {path.relative_to(APP_DIST).as_posix()}（{human_size(size)}）")


# ------------------------------------------------------------------ 6. 随包 SpineBake 与 Node

def check_portable_list(git: list, ref: str) -> None:
    """与该提交的 Build-Portable.ps1 对照文件清单；SpineBake 增删文件时提醒同步本脚本。"""
    script = run([*git, "show", f"{ref}:Build-Portable.ps1"], timeout=120).stdout
    groups = re.findall(r"\$portableFiles\s*(?:=|\+)\s*@\(([^)]*)\)", script)
    directories = re.search(r"\$portableDirectory\s+in\s+@\(([^)]*)\)", script)
    if len(groups) != 2 or not directories:
        raise BuildError("没能在 Build-Portable.ps1 里找到便携版文件清单，请人工核对 SPINEBAKE_FILES。")
    names = {name for group in groups for name in re.findall(r"'([^']+)'", group)}
    folders = set(re.findall(r"'([^']+)'", directories.group(1)))
    if names != set(SPINEBAKE_FILES) or folders != set(SPINEBAKE_DIRS):
        lines = [f"  脚本有、这里没有：{name}" for name in sorted((names - set(SPINEBAKE_FILES)) | (folders - set(SPINEBAKE_DIRS)))]
        lines += [f"  这里有、脚本没有：{name}" for name in sorted((set(SPINEBAKE_FILES) - names) | (set(SPINEBAKE_DIRS) - folders))]
        raise BuildError("SpineBake 便携版文件清单有变化，请同步 SPINEBAKE_FILES / SPINEBAKE_DIRS：\n" + "\n".join(lines))


def export_spinebake(repository: Path, ref: str, engine: Path) -> tuple:
    if not (repository / ".git").exists():
        raise BuildError(f"没有找到 SpineBake 仓库：{repository}（可用 --spinebake-repo 指定）")
    git = ["git", "-c", "core.quotepath=false", "-C", repository]
    full = run([*git, "rev-parse", "--verify", f"{ref}^{{commit}}"], timeout=120).stdout.strip()
    tree = set(run([*git, "ls-tree", "-r", "--name-only", full], timeout=120).stdout.splitlines())
    missing = [name for name in SPINEBAKE_FILES if name not in tree]
    missing += [name + "/" for name in SPINEBAKE_DIRS if not any(path.startswith(name + "/") for path in tree)]
    if missing:
        raise BuildError(f"SpineBake 提交 {full[:7]} 中缺少文件：{'、'.join(missing)}")
    check_portable_list(git, full)
    try:
        archive = subprocess.run([str(part) for part in (*git, "archive", "--format=tar", full, "--",
                                                           *SPINEBAKE_FILES, *SPINEBAKE_DIRS)],
                                 capture_output=True, env=clean_env(), timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise BuildError("导出 SpineBake 文件超过 300 秒仍未结束，已停止。") from exc
    if archive.returncode != 0:
        raise BuildError("导出 SpineBake 文件失败：" + archive.stderr.decode("utf-8", "replace").strip())
    remove_tree(engine, "请关闭占用随包引擎目录的程序后重试。")
    engine.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as bundle:
        bundle.extractall(engine, filter="data")
    version = json.loads((engine / "package.json").read_text(encoding="utf-8-sig"))["version"]
    log(f"  导出 SpineBake {version}（提交 {full[:7]}）：{len(SPINEBAKE_FILES)} 个文件 + {len(SPINEBAKE_DIRS)} 个目录")
    return full, version


def download(url: str, target: Path, expected: str) -> None:
    log(f"  下载 {url}")
    temp = target.with_name(f"{target.name}.{os.getpid()}.part")
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as response, temp.open("wb") as stream:
            while chunk := response.read(1 << 20):
                stream.write(chunk)
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise BuildError(f"{target.name} 的 SHA-256 与官方值不一致，已丢弃下载的文件。")
        os.replace(temp, target)
    except OSError as exc:
        raise BuildError(f"下载失败：{url}（{exc}）") from exc
    finally:
        if temp.exists():
            temp.unlink()


def node_toolchain() -> Path:
    """官方 Node 压缩包缓存在 build/package/cache；校验 SHA-256 后整包解压（npm ci 需要其中的 npm）。"""
    cache = BUILD / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / NODE_ARCHIVE
    if not archive.is_file() or sha256_file(archive) != NODE_SHA256:
        download(NODE_URL, archive, NODE_SHA256)
    log(f"  Node {NODE_VERSION} 压缩包 SHA-256 校验通过")
    folder = cache / NODE_FOLDER
    marker = folder / ".lumipin-extracted"
    if not (marker.is_file() and marker.read_text(encoding="ascii", errors="replace").strip() == NODE_SHA256):
        remove_tree(folder, "请关闭占用 Node 缓存目录的程序后重试。")
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                parts = Path(info.filename).parts
                if not info.filename.startswith(NODE_FOLDER + "/") or ".." in parts or Path(info.filename).is_absolute():
                    raise BuildError(f"Node 压缩包里有异常路径：{info.filename}")
            bundle.extractall(cache)
        marker.write_text(NODE_SHA256 + "\n", encoding="ascii")
    for required in ("node.exe", "LICENSE", "node_modules/npm/bin/npm-cli.js"):
        if not (folder / required).is_file():
            raise BuildError(f"Node 工具链不完整，缺少 {required}；可删除 {folder} 后重试。")
    return folder


def install_engine(engine: Path, node_folder: Path) -> None:
    runtime = engine / "runtime"
    runtime.mkdir()
    shutil.copy2(node_folder / "node.exe", runtime / "node.exe")
    shutil.copy2(node_folder / "LICENSE", runtime / "LICENSE-node.txt")
    log("  安装 SpineBake 生产依赖（npm ci，跳过开发与可选依赖）")
    env = clean_env(npm_config_update_notifier="false", npm_config_cache=str(BUILD / "cache" / "npm"),
                    npm_config_fund="false", npm_config_audit="false")
    run([node_folder / "node.exe", node_folder / "node_modules" / "npm" / "bin" / "npm-cli.js", "ci",
         "--omit=dev", "--omit=optional", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=engine, env=env, timeout=1200)
    modules = engine / "node_modules"
    unexpected = [name for name in SPINEBAKE_OMITTED if (modules / name).exists()]
    if unexpected:
        raise BuildError(f"随包引擎里出现了不应安装的可选依赖：{'、'.join(unexpected)}")
    missing = [name for name in SPINEBAKE_DEPENDENCIES if not (modules / name / "package.json").is_file()]
    if missing:
        raise BuildError(f"随包引擎缺少生产依赖：{'、'.join(missing)}")


def write_engine_manifest(engine: Path, version: str) -> int:
    """与 Build-Portable.ps1 相同格式的 package-manifest.json，供 verify-package.mjs 逐个核对。"""
    files = []
    for path in engine.rglob("*"):
        if path.is_file():
            relative = path.relative_to(engine).as_posix()
            if relative != "package-manifest.json":
                files.append({"path": relative, "bytes": path.stat().st_size, "sha256": sha256_file(path)})
    files.sort(key=lambda item: item["path"].lower())
    manifest = {"schemaVersion": 1, "product": "SpineBake", "version": version, "releaseReady": False,
                "nodeVersion": NODE_VERSION, "nodeArchiveSha256": NODE_SHA256, "files": files}
    (engine / "package-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                                  encoding="utf-8")
    return len(files)


def verify_engine(engine: Path) -> None:
    node = engine / "runtime" / "node.exe"
    output = run([node, "verify-package.mjs", engine], cwd=engine, timeout=300).stdout.strip().splitlines()
    try:
        report = json.loads(output[-1])
    except (IndexError, ValueError) as exc:
        raise BuildError(f"verify-package.mjs 输出无法识别：{output[-3:]}") from exc
    if not report.get("passed"):
        raise BuildError(f"随包引擎自检未通过：{report}")
    log(f"  verify-package 通过：{report.get('files')} 个文件逐个核对")
    probe = ("await import('./queue.mjs');await import('./project.mjs');"
             "await import('./verify.mjs');await import('./bake.mjs');console.log('ok');")
    result = run([node, "--input-type=module", "-e", probe], cwd=engine, timeout=120)
    if result.stdout.strip().splitlines()[-1:] != ["ok"]:
        raise BuildError("随包引擎模块加载自检没有返回 ok")
    log("  随包 Node 能正常加载 queue / project / verify / bake 模块")


def bundle_spinebake(repository: Path, ref: str) -> dict:
    engine = INTERNAL / app_paths.BUNDLED_SPINE_BAKE_DIR
    full, version = export_spinebake(repository, ref, engine)
    node_folder = node_toolchain()
    install_engine(engine, node_folder)
    count = write_engine_manifest(engine, version)
    log(f"  生成 package-manifest.json：{count} 个文件")
    verify_engine(engine)
    return {"commit": full, "version": version}


def check_ffmpeg() -> str:
    folder = INTERNAL.joinpath(*app_paths.BUNDLED_FFMPEG_DIR)
    candidates = sorted(path for path in folder.glob("ffmpeg*.exe") if path.is_file())
    if not candidates:
        raise BuildError(f"包内没有找到 FFmpeg：{folder}")
    first = run([candidates[0], "-hide_banner", "-version"], timeout=60).stdout.strip().splitlines()[:1]
    log(f"  随包 FFmpeg 可以运行：{candidates[0].name}（{first[0] if first else '无版本输出'}）")
    return candidates[0].name


# ------------------------------------------------------------------ 7. 构建信息与使用说明

def write_build_info(info: dict) -> None:
    (INTERNAL / "lumipin-build.json").write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8")


def write_usage(replacements: dict) -> None:
    text = USAGE_TEMPLATE.read_bytes().decode("utf-8-sig")
    for key, value in replacements.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = re.findall(r"\{\{\w+\}\}", text)
    if leftover:
        raise BuildError(f"使用说明里有未替换的占位符：{'、'.join(sorted(set(leftover)))}")
    text = text.replace("\r\n", "\n").replace("\n", "\r\n")  # 记事本等工具都能正常显示
    (APP_DIST / USAGE_TEMPLATE.name).write_bytes(("\ufeff" + text).encode("utf-8"))


# ------------------------------------------------------------------ 8. 安全扫描

def secret_values() -> list:
    """收集本机配置与环境变量里疑似密钥的值，只用于比对，绝不输出。"""
    values = set()

    def walk(node, key=""):
        if isinstance(node, dict):
            for child_key, child in node.items():
                walk(child, str(child_key))
        elif isinstance(node, list):
            for child in node:
                walk(child, key)
        elif isinstance(node, str) and len(node) >= 8 and SECRET_FIELD.search(key) and "hotkey" not in key.lower():
            values.add(node)

    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    for folder in (REPO / "userdata" / "Config", local / app_paths.DATA_DIR_NAME / "Config"):
        if folder.is_dir():
            for path in folder.glob("*.json"):
                try:
                    walk(json.loads(path.read_text(encoding="utf-8-sig")))
                except (OSError, ValueError):
                    continue
    for name, value in os.environ.items():
        if SECRET_FIELD.search(name) and len(value) >= 12:
            values.add(value)
    patterns = set()
    for value in values:
        patterns.add(value.encode("utf-8"))
        patterns.add(value.encode("utf-16-le"))
    return sorted(patterns, key=len, reverse=True)


def scan_file(path: Path, patterns: list) -> list:
    """分块扫描单个文件，返回疑似泄露的位置（只有偏移量，不含内容）。"""
    overlap = max([len(pattern) for pattern in patterns] + [256])
    hits = set()
    tail, offset = b"", 0
    with path.open("rb") as stream:
        while chunk := stream.read(SCAN_CHUNK):
            data, base = tail + chunk, offset - len(tail)
            for match in OPENAI_STYLE_KEY.finditer(data):
                start = match.start()
                if start == 0 or not data[start - 1:start].isalnum():
                    hits.add((base + start, "疑似 sk- 密钥"))
            for pattern in patterns:
                index = data.find(pattern)
                while index >= 0:
                    hits.add((base + index, "与本机配置里的密钥相同"))
                    index = data.find(pattern, index + 1)
            offset += len(chunk)
            tail = data[-overlap:]
    return sorted(hits)


def security_scan() -> None:
    patterns = secret_values()
    problems = []
    for path in sorted(APP_DIST.rglob("*")):
        relative = path.relative_to(APP_DIST)
        name = path.name.lower()
        if "userdata" in (part.lower() for part in relative.parts):
            problems.append(f"{relative.as_posix()}：用户数据目录不应打包")
        elif path.is_file() and (name in FORBIDDEN_NAMES or name.endswith(FORBIDDEN_SUFFIXES)):
            problems.append(f"{relative.as_posix()}：配置、数据库或日志文件不应打包")
    files = [path for path in APP_DIST.rglob("*") if path.is_file()]
    # PYZ 里的源码是压缩后的字节码，直接扫打进包的源码文件本身。
    sources = sorted(REPO.glob("*.py")) + sorted((REPO / "search_core").glob("*.py"))
    for path in files + sources:
        for offset, reason in scan_file(path, patterns):
            label = path.relative_to(APP_DIST).as_posix() if path.is_relative_to(APP_DIST) else f"源码 {path.name}"
            problems.append(f"{label} 偏移 {offset}：{reason}")
    log(f"  扫描 {len(files)} 个包内文件与 {len(sources)} 个源码文件；比对本机密钥 {len(patterns) // 2} 个")
    if problems:
        raise BuildError("安全扫描发现不应分发的内容（未显示具体值）：\n" +
                         "\n".join("  " + item for item in problems[:30]) +
                         ("\n  ……" if len(problems) > 30 else ""))
    log("  未发现密钥、用户配置、数据库或日志文件")


# ------------------------------------------------------------------ 9. 体积与压缩包

def report_size() -> tuple:
    total = count = 0
    groups: dict = {}
    longest = ""
    for path in APP_DIST.rglob("*"):
        if not path.is_file():
            continue
        size = path.stat().st_size
        total += size
        count += 1
        relative = path.relative_to(DIST).as_posix()
        if len(relative) > len(longest):
            longest = relative
        parts = path.relative_to(APP_DIST).parts
        if parts[0] == "_internal":
            key = "_internal/" + (parts[1] if len(parts) > 2 else "（根目录文件）")
        else:
            key = parts[0]
        groups[key] = groups.get(key, 0) + size
    log(f"  文件夹合计 {human_size(total)}，{count} 个文件")
    for key, size in sorted(groups.items(), key=lambda item: item[1], reverse=True)[:12]:
        log(f"    {human_size(size):>10}  {key}")
    log(f"  最长相对路径 {len(longest)} 个字符：{longest}")
    if len(longest) > 200:
        log("  提示：路径偏长，建议同事解压到较短的目录（如 D:\\Tools）")
    return total, count


def make_zip(name: str) -> tuple:
    target = DIST / name
    temp = DIST / (name + ".tmp")
    files = sorted(path for path in APP_DIST.rglob("*") if path.is_file())
    with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6,
                         strict_timestamps=False) as bundle:
        for path in files:
            bundle.write(path, path.relative_to(DIST).as_posix())
    os.replace(temp, target)
    digest = sha256_file(target)
    (DIST / (name + ".sha256")).write_text(f"{digest}  {name}\n", encoding="ascii")
    return target, digest


# ------------------------------------------------------------------ 主流程

def build(args) -> None:
    started = time.monotonic()
    if os.name != "nt":
        raise BuildError("只能在 Windows 上打包。")
    if sys.version_info < (3, 12):
        raise BuildError("请用 Python 3.12 或更新版本运行本脚本。")

    step(1, "检查源码版本")
    version = app_version()
    commit, dirty, untracked = source_revision()
    build_id = commit + ("-dirty" if dirty else "")
    display = ".".join(str(part) for part in version[:3])
    log(f"  LumiPin {display}，提交 {build_id}")
    if dirty:
        log("  提示：已跟踪文件有未提交的改动，版本号带 -dirty；正式发给同事前建议先提交。")
    if untracked:
        log(f"  提示：有未纳入 git 的源码文件，若被导入也会打进包：{'、'.join(untracked)}")

    step(2, "准备打包用虚拟环境")
    uv = find_uv()
    python, installed, python_version = prepare_venv(uv, args.venv, args.refresh_venv)

    step(3, "生成图标、版本信息与 spec")
    icon = render_icon(python)
    version_file = write_version_file(version, f"{display} ({build_id})")
    spec = write_spec(icon, version_file)
    log(f"  spec：{spec}")

    step(4, "运行 PyInstaller（约几分钟）")
    run_pyinstaller(python, spec)
    build_updater(python, icon)

    step(5, "整理运行库")
    tidy_runtime()

    step(6, "随包 SpineBake、Node.js 与 FFmpeg")
    spinebake = bundle_spinebake(args.spinebake_repo, args.spinebake_ref)
    ffmpeg = check_ffmpeg()

    step(7, "写入构建信息与使用说明")
    now = dt.datetime.now().astimezone()
    write_build_info({
        "product": APP_NAME, "version": ".".join(str(part) for part in version), "commit": commit,
        "dirty": dirty, "builtAt": now.isoformat(timespec="seconds"), "python": python_version,
        "pyinstaller": installed.get("pyinstaller", ""), "spineBake": spinebake, "node": NODE_VERSION,
        "ffmpeg": ffmpeg,
    })
    write_usage({"VERSION": display, "BUILD": build_id, "DATE": now.strftime("%Y-%m-%d")})
    if (REPO / "presets" / "photoshop").is_dir():
        shutil.copytree(REPO / "presets" / "photoshop", APP_DIST / "presets" / "photoshop", dirs_exist_ok=True)
    log(f"  {INTERNAL.name}/lumipin-build.json、{USAGE_TEMPLATE.name}、presets/photoshop")

    step(8, "安全扫描")
    security_scan()

    step(9, "体积统计与压缩包")
    total, count = report_size()
    if args.skip_zip:
        log("  已按 --skip-zip 跳过压缩包")
    else:
        name = f"{APP_NAME}-{display}-{now:%Y%m%d}-{build_id}-win64.zip"
        log("  正在压缩（约一两分钟）")
        target, digest = make_zip(name)
        log(f"  压缩包：{target}（{human_size(target.stat().st_size)}）")
        log(f"  SHA-256：{digest}")
    log(f"\n构建完成，用时 {time.monotonic() - started:.0f} 秒：{APP_DIST / (APP_NAME + '.exe')}")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    parser = argparse.ArgumentParser(description="LumiPin 同事版打包（PyInstaller 文件夹版）")
    parser.add_argument("--refresh-venv", action="store_true", help="删除并重新创建打包用虚拟环境")
    parser.add_argument("--venv", type=Path, default=local / "LumiPinBuild" / "venv",
                        help="打包用虚拟环境位置，路径只能含 ASCII 字符（默认 %%LOCALAPPDATA%%\\LumiPinBuild\\venv）")
    parser.add_argument("--skip-zip", action="store_true", help="只生成 dist/LumiPin 文件夹，不打压缩包")
    parser.add_argument("--spinebake-repo", type=Path, default=local / "Programs" / "spine-baker",
                        help="SpineBake 仓库位置（默认 %%LOCALAPPDATA%%\\Programs\\spine-baker）")
    parser.add_argument("--spinebake-ref", default=SPINEBAKE_REF, help="导出 SpineBake 的提交（默认是验证过的固定提交）")
    args = parser.parse_args(argv)
    try:
        build(args)
    except BuildError as exc:
        log(f"\n构建失败：{exc}")
        return 1
    except KeyboardInterrupt:
        log("\n已取消构建。")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
