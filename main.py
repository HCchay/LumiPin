# -*- coding: utf-8 -*-
"""
LumiPin 桌面工具主入口。
统一管理跨屏截图、贴图、搜索、历史、系统托盘与全局快捷键。
"""

from copy import deepcopy
from functools import partial
import os
import socket
import sys
import time
import traceback
import weakref
from typing import Callable, List, Optional

# 限制 numpy 自带 OpenBLAS 的线程数，必须在任何模块导入 numpy / onnxruntime 之前设置。
# OpenBLAS 默认按逻辑核数为每个线程预留缓冲区：28 核机器上仅导入 numpy 就会增加约 749 MiB 私有提交内存，
# 设为 1 后只增加约 10 MiB。本程序没有 np.dot / matmul / linalg 这类 BLAS 运算，OCR 使用 onnxruntime 自己的线程池，不受影响。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

# 强制将工作目录与模块搜索路径锁定到脚本所在目录，确保从 Quicker 或任意外部路径直接调用均不报错
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(_APP_DIR)
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

# 兼容 pythonw.exe 无控制台模式下 sys.stdout / sys.stderr 为 None 导致 print 抛异常的问题
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _prepare_host_stdio() -> None:
    """子进程宿主的标准输入输出准备。

    打包版的内嵌解释器不会像 python.exe 那样把 0/1/2 号句柄切到二进制模式；OCR / PS 协议是二进制帧，
    文本模式下换行符会被改写，这里显式切换。stderr 写入工作进程日志，统一为 UTF-8，
    与源码版 PYTHONIOENCODING=utf-8 的效果一致。源码版重复设置没有副作用。
    """
    if sys.platform == "win32":
        import msvcrt

        for fd in (0, 1, 2):
            try:
                msvcrt.setmode(fd, os.O_BINARY)
            except OSError:
                pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            pass


def _run_host(args: List[str]) -> int:
    """打包版子进程入口：LumiPin.exe --host <input_hook|ocr|photoshop> [参数...]。

    打包版没有独立的 python.exe 与 .py 宿主脚本，输入钩子、OCR、PS 子进程都由主程序带参数启动。
    各分支显式导入，便于 PyInstaller 静态收集依赖；三个宿主都不导入 Qt。
    """
    name = args[0] if args else ""
    _prepare_host_stdio()
    if name == "input_hook":
        import input_hook_host

        return input_hook_host.main(list(args[1:]))
    if name == "ocr":
        import ocr_worker_host

        return ocr_worker_host.main()
    if name == "photoshop":
        import photoshop_worker_host

        return photoshop_worker_host.main()
    print(f"未知的子进程类型：{name!r}", file=sys.stderr)
    return 2


# 子进程分派必须放在单实例检查之前，否则 "--host ocr" 会被当作 ocr 指令转发给已运行的实例，
# 子进程也不应占用单实例互斥量。
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--host":
    try:
        _host_code = _run_host(sys.argv[2:])
    except Exception:
        # 打包版是窗口程序，未处理的异常会弹出对话框；后台子进程只把堆栈写入 stderr（工作进程日志）后退出。
        traceback.print_exc()
        _host_code = 1
    sys.exit(_host_code)

LUMIPIN_IPC_PORT = 47892


# 命令行 / IPC 可直接调用的指令白名单；与 LumiPinController.execute_command 的分支保持一致，新增指令时两处一起补。
CLI_COMMANDS = (
    "search",
    "actions",
    "history",
    "capture",
    "shot",
    "pin",
    "paste",
    "ocr",
    "capture-translate",
    "capture-ai",
    "reference-board",
    "capture-reference",
    "video-gif",
    "video-compress",
    "spine-export",
    "spine-bake",
    "restore",
    "toggle-dock",
    "show-dock",
    "hide-dock",
    "unthrough",
    "close-pins",
    "settings",
    "config",
    "restart",
    "quit",
    "exit",
)


def _parse_cli_command(argv: List[str]) -> str:
    """解析命令行参数中的动作指令（支持 Quicker / 命令行直接调用）"""
    if "--selftest" in argv:
        return ""
    for i, arg in enumerate(argv[1:], start=1):
        clean = arg.strip().strip('"').strip("'").lstrip("-").lower()
        if clean in ("pin-file", "pinfile") and i + 1 < len(argv):
            return f"pin-file:{argv[i + 1]}"
        if clean.startswith("pin-file="):
            return f"pin-file:{arg.split('=', 1)[1]}"
        if clean in CLI_COMMANDS:
            return clean
        # 如果直接传入了一个存在的本地图片路径，则自动作为贴图文件打开
        raw_path = arg.strip().strip('"').strip("'")
        if os.path.isfile(raw_path) and raw_path.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".webp")):
            return f"pin-file:{os.path.abspath(raw_path)}"
    return ""


def _try_send_ipc_command(cmd: str) -> bool:
    """尝试向已运行的 LumiPin 后台实例发送指令并等待 ACK 确认（耗时 < 10ms，无需加载 PyQt5）

    现在只用于兼容没有单实例互斥量的旧版本（见 _single_instance_gate）。
    """
    try:
        with socket.create_connection(("127.0.0.1", LUMIPIN_IPC_PORT), timeout=0.35) as sock:
            payload = ((cmd or "show-dock") + "\n").encode("utf-8")
            sock.sendall(payload)
            ack = sock.recv(16)
            return b"OK" in ack
    except OSError:
        return False


# 单实例：同一登录会话里只运行一个 LumiPin（源码版与打包版共用，同一时间只能运行其中一个）。
# 互斥量在加载 Qt 之前创建，覆盖整个启动过程；IPC 端口要等界面初始化完才开始监听，
# 只靠端口判断时，启动期间重复打开会出现第二个实例。
LUMIPIN_INSTANCE_MUTEX = "Local\\LumiPin.SingleInstance"
_ERROR_ACCESS_DENIED = 5
_ERROR_ALREADY_EXISTS = 183
_instance_mutex = None
_INSTANCE_BUSY_MESSAGE = (
    "LumiPin 已经在运行（可能还在启动中），暂时没有响应。请稍等片刻再试；"
    "如果一直这样，请在托盘右键 LumiPin，选择「重新启动」。"
)


def _acquire_instance_mutex(name: str = LUMIPIN_INSTANCE_MUTEX):
    """创建具名互斥量，返回 (句柄, 是否已有实例)；无法创建时返回 (None, False)，按没有互斥量处理。

    只看互斥量是否已存在，不等待所有权。句柄保留到事件循环结束（_release_instance_mutex）；
    进程异常退出时由系统关闭，不会留下误判。
    """
    if sys.platform != "win32":
        return None, False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, name)
        error = ctypes.get_last_error()
    except Exception:
        return None, False
    if not handle:
        # 以管理员身份运行的实例创建的互斥量，普通权限打开会被拒绝，同样说明已有实例。
        return None, error == _ERROR_ACCESS_DENIED
    return handle, error == _ERROR_ALREADY_EXISTS


def _close_handle(handle) -> None:
    if not handle:
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def _release_instance_mutex() -> None:
    """关闭本实例的互斥量句柄，之后再打开 LumiPin 会正常启动新实例；可重复调用。"""
    global _instance_mutex
    handle, _instance_mutex = _instance_mutex, None
    _close_handle(handle)


def _forward_to_running_instance(cmd: str, *, port: int = LUMIPIN_IPC_PORT, connect_window: float = 30.0,
                                 ack_timeout: float = 10.0, retry_interval: float = 0.25) -> bool:
    """把指令交给已在运行的实例，收到确认返回 True。

    对方可能还在启动、尚未开始监听，连接失败时在 connect_window 秒内反复重试。
    连上并发出指令后不再重发：对方先回复确认再执行，已送达的指令即使确认超时也可能稍后执行，
    重发会让同一个动作执行两次。
    """
    payload = ((cmd or "show-dock") + "\n").encode("utf-8")
    deadline = time.monotonic() + connect_window
    while True:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            break
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(retry_interval)
    with sock:
        try:
            sock.sendall(payload)
            sock.settimeout(ack_timeout)
            ack = sock.recv(16)
        except OSError:
            return False
    return b"OK" in ack


def _show_native_message(text: str) -> None:
    """不加载 Qt 的系统提示框：重复打开时已运行的实例没有响应才会用到。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        try:
            # 按显示器 DPI 绘制，高分屏上文字不发虚（-4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2）。
            user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass
        user32.MessageBoxW.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT)
        user32.MessageBoxW.restype = ctypes.c_int
        # MB_ICONINFORMATION | MB_SETFOREGROUND | MB_TOPMOST
        user32.MessageBoxW(None, text, "LumiPin", 0x40 | 0x10000 | 0x40000)
    except Exception:
        pass


def _log_startup_event(message: str) -> None:
    """单实例检查时写入 lumipin.log。此时还没有配置日志系统，也不加载 Qt，直接追加一行。"""
    try:
        import app_paths

        folder = str(app_paths.data_dir())
        os.makedirs(folder, exist_ok=True)
        now = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f",{int(now % 1 * 1000):03d}"
        with open(os.path.join(folder, "lumipin.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} WARNING lumipin.single_instance [MainThread] {message}\n")
    except Exception:
        pass


def _single_instance_gate(argv: List[str]) -> Optional[int]:
    """启动前的单实例检查：返回退出码表示本进程应直接退出，返回 None 表示继续正常启动。

    已有实例（哪怕还在启动中）时只把指令转交过去，不论是否送达都不再启动第二个实例；
    没送达时，直接双击打开的给出提示，登录自启与 Quicker / 命令行调用只写日志。
    """
    global _instance_mutex
    cmd = _parse_cli_command(argv)
    autostart = "--autostart" in argv
    # 登录启动只确保常驻，不改变已运行实例的工作台显示状态（对方收到 autostart 不做任何事）。
    forward = cmd or ("autostart" if autostart else "show-dock")
    handle, already = _acquire_instance_mutex()
    if already:
        _close_handle(handle)
        if _forward_to_running_instance(forward):
            return 0
        _log_startup_event(f"LumiPin 已在运行但没有响应，指令 {forward!r} 未送达，本次启动不再继续。")
        if not cmd and not autostart:
            _show_native_message(_INSTANCE_BUSY_MESSAGE)
        return 1
    _instance_mutex = handle
    # 兼容没有互斥量的旧版本：端口上已有实例在监听时照旧转交指令。
    if _try_send_ipc_command(forward):
        _release_instance_mutex()
        return 0
    if cmd in ("quit", "exit"):
        # 没有正在运行的实例，退出指令不需要启动程序。
        _release_instance_mutex()
        return 0
    return None


_UPDATE_PROBE = len(sys.argv) == 3 and sys.argv[1] == "--update-probe"
if __name__ == "__main__" and "--selftest" not in sys.argv and not _UPDATE_PROBE:
    _gate_code = _single_instance_gate(sys.argv)
    if _gate_code is not None:
        sys.exit(_gate_code)

# 默认由独立 OCR 进程加载模型；仅进程内回退需要在 Qt 前预加载 ONNX DLL。
if os.environ.get("LUMIPIN_INPROC_WORKER") == "1":
    try:
        import onnxruntime  # noqa: F401
    except Exception:
        pass

from PyQt5.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QProcess,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
    pyqtSlot,
)
from PyQt5.QtNetwork import QAbstractSocket, QHostAddress, QTcpServer
from PyQt5.QtGui import (
    QColor,
    QCursor,
    QFontMetrics,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
)
from PyQt5.QtWidgets import (
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from actions_bar import MacVectorMenu, paint_vector_icon
from brand_icon import paint_brand_logo_vector
from capture_overlay import CaptureOverlay, LongShotDialog
from clipboard_images import MAX_PENDING_BYTES, clipboard_pin_input
from config_manager import APP_VERSION, ConfigManager
from desktop_sort_settings import DesktopSortSettings
import app_paths
import startup_manager
from pin_window import OcrResultDialog, PinWindow, file_pin_layout
from search_ui import SearchSettingsPage
from search_hub import SearchHub
from action_hub import ActionHub
from action_settings import ActionSettingsPage
from pro_features import RecorderVectorButton, RecorderVectorComboBox, ScreenRecorderDialog, VectorCardFrame, VectorLineEdit
from ui_theme import (
    draw_aligned_text,
    FS,
    S,
    SF,
    Theme,
    MacToggleSwitch,
    VectorMicroAnimator,
    animate_window_entrance,
    animate_window_exit,
    apply_app_theme,
    get_adaptive_tooltip_qss,
    is_dark_mode,
    lerp_color,
    make_font,
    paint_hud_card,
    set_theme_mode,
)
from vision_engine import OcrEngine
from win_utils import (
    GlobalShortcutManager,
    UiRegionDetector,
    enable_dpi_awareness,
    get_monitor_rect_at,
    get_virtual_desktop_rect,
    grab_screen_rect,
)


def install_global_excepthook() -> None:
    """
    安装全局未捕获异常钩子：
    防止 PyQt5 槽函数或虚函数内偶发 Python 异常触发 qFatal() -> abort() 导致进程直接闪退。
    """
    log_dir = str(app_paths.data_dir())
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "error.log")

    def _excepthook(exc_type, exc_value, exc_tb):
        err_msg = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n{err_msg}\n")
        except Exception:
            pass
        try:
            if sys.stderr is not None:
                sys.stderr.write(f"[LumiPin Caught Exception]\n{err_msg}\n")
                sys.stderr.flush()
        except Exception:
            pass

    sys.excepthook = _excepthook


MAIN_LOG_MAX_BYTES = 1 << 20  # 单个日志文件约 1 MiB
MAIN_LOG_BACKUPS = 2          # 另保留 2 份旧日志，合计不超过约 3 MiB


def _configure_file_logging(log_dir: Optional[str] = None) -> Optional[str]:
    """把 logging 的 INFO 及以上写入数据目录下的 lumipin.log（源码版 userdata，打包版 %LOCALAPPDATA%\\LumiPin），按大小滚动。

    pythonw 运行时没有控制台，录屏后端选择、硬件编码回退、DDA 重建、索引与钩子等模块的日志原本看不到；
    写入文件后，用户反馈卡顿或异常时可以据此判断当时走的是哪条路径。
    只在常驻实例里调用（--selftest 等临时进程不写，避免两个进程同时滚动同一个文件）；
    重复调用不会重复添加。返回日志文件路径，无法创建时返回 None，不影响启动。
    """
    import logging
    import logging.handlers

    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, "_lumipin_main_log", False):
            return handler.baseFilename
    log_dir = log_dir or str(app_paths.data_dir())
    try:
        os.makedirs(log_dir, exist_ok=True)
        # delay=True：第一次真正写日志时才打开文件。
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(log_dir, "lumipin.log"), maxBytes=MAIN_LOG_MAX_BYTES,
            backupCount=MAIN_LOG_BACKUPS, encoding="utf-8", delay=True)
    except OSError:
        return None
    handler._lumipin_main_log = True
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    # 第三方库的 INFO 较多且对排查帮助不大，只保留警告及以上。
    for name in ("comtypes", "PIL", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return handler.baseFilename


def create_lumipin_app_icon() -> QIcon:
    """返回支持小尺寸光学校正与高清导出的自有品牌图标。"""
    from brand_icon import create_brand_icon
    return create_brand_icon()


class VectorRowDivider(QWidget):
    """纯矢量 1px 内部分割线控件（自动适配深浅色模式）"""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedHeight(1)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        col = QColor(255, 255, 255, 20) if is_dark_mode() else QColor(0, 0, 0, 18)
        p.fillRect(self.rect(), col)
        p.end()


class SettingsBrandWidget(QWidget):
    """设置中心左上角 100% 纯矢量品牌徽标与标题组件（零位图缩放，自动适配深浅色）"""

    def __init__(
        self,
        title: str = "LumiPin 流光贴",
        subtitle: str = "系统首选项",
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self._title = title
        self._subtitle = subtitle
        self.setFixedHeight(S(40))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        dark = is_dark_mode()
        logo_sz = float(S(32))
        logo_rc = QRectF(0.0, (self.height() - logo_sz) * 0.5, logo_sz, logo_sz)
        paint_brand_logo_vector(p, logo_rc)

        tx = logo_sz + float(S(10))
        tw = max(10.0, float(self.width()) - tx)
        p.setFont(make_font(14, bold=True))
        p.setPen(QColor("#F5F5F7" if dark else "#1D1D1F"))
        p.drawText(
            QRectF(tx, logo_rc.top() - SF(1.0), tw, SF(19.0)),
            Qt.AlignLeft | Qt.AlignVCenter,
            self._title,
        )

        p.setFont(make_font(11))
        p.setPen(QColor("#98989D" if dark else "#6E6E73"))
        p.drawText(
            QRectF(tx, logo_rc.top() + SF(17.0), tw, SF(16.0)),
            Qt.AlignLeft | Qt.AlignVCenter,
            self._subtitle,
        )
        p.end()


class SettingsNavButton(QPushButton):
    """
    设置中心左侧纯矢量分类导航按钮（自动适配深浅色模式）：
    - 选中态/悬停态采用 QPainterPath 单路径圆角胶囊填充，支持 OutCubic 微交互过渡；
    - 左侧彩色圆角图标徽章与内部矢量图标直接通过 QPainter 渲染，拒绝 QPixmap 位图锯齿。
    """

    def __init__(
        self,
        label_text: str,
        icon_name: str,
        badge_color: str,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(label_text, parent)
        self._icon_name = icon_name
        self._badge_color = QColor(badge_color)
        self._hovered = False
        self._anim = VectorMicroAnimator(self)
        self.setCheckable(True)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(S(36))

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        dark = is_dark_mode()
        dy = self._anim.y_offset() * 0.45
        rc = QRectF(self.rect()).adjusted(0.5, 0.5 + dy, -0.5, -0.5 + dy)
        r = min(SF(8.5), rc.height() * 0.5)
        checked = self.isChecked()
        ht = self._anim.hover_t

        if checked:
            bg_path = QPainterPath()
            bg_path.addRoundedRect(rc, r, r)
            p.fillPath(bg_path, QColor("#263c55" if dark else "#e5effc"))

            ring_path = QPainterPath()
            ring_path.setFillRule(Qt.OddEvenFill)
            ring_path.addRoundedRect(rc, r, r)
            in_rc = rc.adjusted(1.0, 1.0, -1.0, -1.0)
            if in_rc.width() > 2.0 and in_rc.height() > 2.0:
                ring_path.addRoundedRect(in_rc, max(0.5, r - 1.0), max(0.5, r - 1.0))
            p.fillPath(ring_path, QColor(255, 255, 255, 42))
        elif ht > 0.01 or self._hovered:
            alpha = int(round((18 if dark else 15) * max(ht, 1.0 if self._hovered else 0.0)))
            bg_path = QPainterPath()
            bg_path.addRoundedRect(rc, r, r)
            p.fillPath(bg_path, QColor(255, 255, 255, alpha) if dark else QColor(0, 0, 0, alpha))

        # 导航图标以中性色显示，仅当前页面使用蓝色。
        badge_sz = SF(22.0)
        bx = rc.left() + S(9)
        by = rc.center().y() - badge_sz * 0.5
        badge_rc = QRectF(bx, by, badge_sz, badge_sz)
        br = SF(6.0)
        badge_path = QPainterPath()
        badge_path.addRoundedRect(badge_rc, br, br)
        p.fillPath(badge_path, QColor("#324a66" if dark else "#d3e5fc") if checked
                   else QColor("#32353b" if dark else "#e6e9ee"))

        inner_sz = SF(14.0)
        off = (badge_sz - inner_sz) * 0.5
        paint_vector_icon(
            p,
            self._icon_name,
            ("#8ac0ff" if dark else "#0064c8") if checked else ("#b5bbc5" if dark else "#626c79"),
            QRectF(bx + off, by + off, inner_sz, inner_sz),
        )

        # 右侧导航文字
        p.setFont(make_font(12, bold=checked))
        p.setPen(QColor("#8ac0ff" if dark else "#0064c8") if checked else QColor("#EBEBF5" if dark else "#1D1D1F"))
        tx = badge_rc.right() + S(10)
        text_rc = QRectF(tx, rc.top(), max(10.0, rc.right() - tx - S(6)), rc.height())
        draw_aligned_text(p, text_rc, self.text())
        p.end()


class DarkHudDialog(QDialog):
    """通用无边框纯矢量 Apple HUD 模态弹窗基类（支持深浅色自适应、柔和阴影、圆角奇偶环描边与任意拖拽）"""

    def __init__(self, parent: Optional[QWidget] = None, radius: float = 14.0):
        super().__init__(parent)
        self._shadow_pad = S(12)
        self._card_radius = radius
        self._dragging = False
        self._drag_offset = QPoint()
        self.setWindowFlags(
            Qt.Dialog
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        animate_window_entrance(self, slide_dy=S(10), duration_ms=195, spring=False)

    def exec_(self) -> int:
        # 模态弹窗的父对象多为常驻窗口，关闭后延迟释放，避免每次打开都在内存里留下一份。
        result = super().exec_()
        self.deleteLater()
        return result

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        dark = is_dark_mode()
        pad = float(self._shadow_pad)
        card_rc = QRectF(
            pad,
            pad,
            max(20.0, float(self.width()) - pad * 2.0),
            max(20.0, float(self.height()) - pad * 2.0),
        )
        paint_hud_card(p, card_rc, SF(self._card_radius), shadow=True, alpha=248 if dark else 252, dark=dark)
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPos() - self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPos() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False
        super().mouseReleaseEvent(event)


from window_layout import dialog_work_area, fit_dialog_to_screen, set_dialog_anchor


class ConfigurationWindow(DarkHudDialog):
    """
    LumiPin 首选项设置中心
    100% 纯矢量 Apple HUD 架构（支持跟随 Windows 系统深色/浅色主题及手动切换）：
    - 无边框悬浮圆角主面板 + 连续径向渐变柔和环境投影 + 1px 奇偶环微光边缘
    - 左侧纯矢量品牌徽标 (SettingsBrandWidget) + 纯矢量彩色徽章导航栏 (SettingsNavButton)
    - 右侧纯矢量分组卡片 (VectorCardFrame) + 纯矢量输入框 (VectorLineEdit) / 下拉框 (RecorderVectorComboBox) / 胶囊拨杆 (MacToggleSwitch)
    """

    def __init__(self, config: ConfigManager, on_saved_callback, parent: Optional[QWidget] = None,
                 apply_autostart=None, desktop_sort_settings=None):
        super().__init__(parent, radius=14.0)
        self.config = config
        self.on_saved_callback = on_saved_callback
        # 传入时开机启动项改由后台线程登记（见 LumiPinController.request_autostart）；
        # 不传（自检、单元测试）时保持保存时同步写入。
        self._apply_autostart = apply_autostart
        self._desktop_sort = desktop_sort_settings or DesktopSortSettings(self)
        self._initial_desktop_sort = None
        self._initial_theme_mode = str(self.config.get("System.ThemeMode", "system") or "system")
        self._sidebar_w = S(204)
        self._card_rows = []
        self.setWindowTitle("LumiPin (流光贴) · 系统设置")
        pad = self._shadow_pad
        self._settings_size = QSize(S(760) + pad * 2, S(684) + pad * 2)
        self.resize(self._settings_size)

        root_row = QHBoxLayout(self)
        root_row.setSizeConstraint(QLayout.SetNoConstraint)
        root_row.setContentsMargins(pad, pad, pad, pad)
        root_row.setSpacing(0)

        # ================= 1. 左侧 macOS 风格纯矢量分类导航栏 =================
        sidebar = QWidget(self)
        self.sidebar = sidebar
        sidebar.setFixedWidth(self._sidebar_w)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(S(16), S(20), S(16), S(18))
        side_layout.setSpacing(S(6))

        self.brand_widget = SettingsBrandWidget("LumiPin 流光贴", "系统首选项", sidebar)
        side_layout.addWidget(self.brand_widget)
        side_layout.addSpacing(S(14))

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        nav_items = [
            ("keyboard", "#5856D6", "快捷键与工作台", 0),
            ("capture", "#30D158", "截图与取色", 1),
            ("pin", "#FF9F0A", "贴图与水印", 2),
            ("magnifier", "#0071e3", "搜索与联动", 3),
            ("keyboard", "#0071e3", "快捷动作", 4),
        ]
        for icon_name, badge_color, label_text, page_idx in nav_items:
            btn = SettingsNavButton(label_text, icon_name, badge_color, sidebar)
            if page_idx == 0:
                btn.setChecked(True)
            self.nav_group.addButton(btn, page_idx)
            side_layout.addWidget(btn)

        side_layout.addStretch(1)
        ver_lbl = QLabel(f"LumiPin {APP_VERSION}", sidebar)
        ver_lbl.setWordWrap(True)
        ver_lbl.setObjectName("brandSub")
        side_layout.addWidget(ver_lbl)
        root_row.addWidget(sidebar)

        # ================= 2. 右侧内容区 (Pure Vector Grouped Inset Cards) =================
        right_panel = QWidget(self)
        right_layout = QVBoxLayout(right_panel)
        self._right_layout = right_layout
        right_layout.setContentsMargins(S(26), S(18), S(26), S(18))
        right_layout.setSpacing(S(12))

        # 顶部右侧纯矢量关闭按钮行
        top_ctrl_row = QHBoxLayout()
        top_ctrl_row.setContentsMargins(0, 0, 0, 0)
        self.category_choice = RecorderVectorComboBox(right_panel)
        self.category_choice.setAccessibleName("设置分类")
        self.category_choice.setSizeAdjustPolicy(RecorderVectorComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.category_choice.setMinimumWidth(S(170))
        for _, _, label, _ in nav_items:
            self.category_choice.addItem(label)
        self.category_choice.hide()
        top_ctrl_row.addWidget(self.category_choice)
        top_ctrl_row.addStretch(1)
        close_top_btn = RecorderVectorButton("", right_panel, icon_name="close", radius=7.0)
        close_top_btn.setFixedSize(S(28), S(28))
        close_top_btn.setToolTip("关闭设置面板 (Esc)")
        close_top_btn.clicked.connect(self.reject)
        top_ctrl_row.addWidget(close_top_btn)
        right_layout.addLayout(top_ctrl_row)

        self.stack = QStackedWidget(right_panel)
        self.nav_group.idClicked.connect(self.stack.setCurrentIndex)
        self.category_choice.currentIndexChanged.connect(self.stack.setCurrentIndex)
        self.stack.currentChanged.connect(self._sync_category)

        # --- 页面 0：快捷键与工作台 ---
        page_hk = QWidget(self.stack)
        hk_vbox = QVBoxLayout(page_hk)
        hk_vbox.setContentsMargins(0, 0, 0, 0)
        hk_vbox.setSpacing(S(12))

        hk_title = QLabel("快捷键与工作台", page_hk)
        hk_title.setObjectName("pageHeaderTitle")
        hk_desc = QLabel("设置外观、桌面图标归类、悬浮工作台和全局快捷键。", page_hk)
        hk_desc.setObjectName("pageHeaderDesc")
        hk_desc.setWordWrap(True)
        hk_vbox.addWidget(hk_title)
        hk_vbox.addWidget(hk_desc)

        card_dock = VectorCardFrame(page_hk, bg_hex="#242426", border_hex="#38383A", radius=10.0)
        card_dock_vbox = QVBoxLayout(card_dock)
        card_dock_vbox.setContentsMargins(S(16), S(6), S(16), S(6))
        card_dock_vbox.setSpacing(0)

        self.cmb_theme_mode = RecorderVectorComboBox(card_dock)
        self.cmb_theme_mode.setMinimumWidth(S(250))
        self.cmb_theme_mode.addItem("跟随系统设置（自动切换深浅色）", "system")
        self.cmb_theme_mode.addItem("深色模式 (Apple Dark Vibrancy)", "dark")
        self.cmb_theme_mode.addItem("浅色模式 (Daylight Alabaster)", "light")
        idx_theme = self.cmb_theme_mode.findData(self._initial_theme_mode)
        if idx_theme >= 0:
            self.cmb_theme_mode.setCurrentIndex(idx_theme)
        self.cmb_theme_mode.currentIndexChanged.connect(self._on_theme_combo_changed)
        self._add_card_row(card_dock_vbox, "外观主题风格", self.cmb_theme_mode, add_divider=True)

        self.chk_autostart = MacToggleSwitch("", card_dock)
        self.chk_autostart.setToolTip("登录 Windows 后自动运行；保存设置后生效。")
        try:
            self.chk_autostart.setChecked(startup_manager.is_enabled())
        except OSError as exc:
            self.chk_autostart.setChecked(False)
            self.chk_autostart.setToolTip(f"无法读取启动项：{exc}")
        self._initial_autostart = self.chk_autostart.isChecked()
        self._add_card_row(card_dock_vbox, "开机自动启动", self.chk_autostart, add_divider=True)

        self.chk_updates = MacToggleSwitch("", card_dock)
        self.chk_updates.setChecked(bool(self.config.get("System.AutoCheckUpdates", True)))
        self.chk_updates.setToolTip("启动后及每 6 小时检查 GitHub 正式版。仅提醒，点击更新后才下载。")
        self._add_card_row(card_dock_vbox, "自动检查更新", self.chk_updates, add_divider=True)

        self.chk_desktop_sort = MacToggleSwitch("", card_dock)
        self.chk_desktop_sort.setAccessibleName("桌面图标自动归类")
        self._sort_label = self._add_card_row(card_dock_vbox, "桌面图标自动归类", self.chk_desktop_sort)
        self._sort_label.setBuddy(self.chk_desktop_sort)
        self._show_desktop_sort(None, "正在读取")
        self._sort_connected = False
        self.finished.connect(self._detach_desktop_sort)

        self.chk_show_dock = MacToggleSwitch("", card_dock)
        self.chk_show_dock.setChecked(bool(self.config.get("System.ShowFloatingDock", True)))
        self._add_card_row(card_dock_vbox, "显示桌面灵动胶囊工作台", self.chk_show_dock, add_divider=True)

        self.cmb_dock_close = RecorderVectorComboBox(card_dock)
        self.cmb_dock_close.setMinimumWidth(S(250))
        self.cmb_dock_close.addItem("弹窗询问（隐藏浮窗 / 退出程序）", "ask")
        self.cmb_dock_close.addItem("永久隐藏悬浮窗（保留后台热键）", "hide_dock")
        self.cmb_dock_close.addItem("直接彻底退出 LumiPin 程序", "quit_app")
        cur_close_act = self.config.get("System.DockCloseAction", "ask")
        idx_close = self.cmb_dock_close.findData(cur_close_act)
        if idx_close >= 0:
            self.cmb_dock_close.setCurrentIndex(idx_close)
        self._add_card_row(card_dock_vbox, "点击胶囊「×」按钮时", self.cmb_dock_close, add_divider=False)
        hk_vbox.addWidget(card_dock)

        card_hk = VectorCardFrame(page_hk, bg_hex="#242426", border_hex="#38383A", radius=10.0)
        card_hk_vbox = QVBoxLayout(card_hk)
        card_hk_vbox.setContentsMargins(S(16), S(6), S(16), S(6))
        card_hk_vbox.setSpacing(0)

        self.ed_cap1 = VectorLineEdit(self.config.get("Hotkeys.Capture", "F1"), card_hk, mono=True)
        self.ed_cap1.setFixedWidth(S(145))
        self.ed_cap1.setAlignment(Qt.AlignCenter)
        self.ed_cap2 = VectorLineEdit(self.config.get("Hotkeys.CaptureAlt", "Ctrl+1"), card_hk, mono=True)
        self.ed_cap2.setFixedWidth(S(145))
        self.ed_cap2.setAlignment(Qt.AlignCenter)
        self.ed_pin1 = VectorLineEdit(self.config.get("Hotkeys.PinClipboard", "F2"), card_hk, mono=True)
        self.ed_pin1.setFixedWidth(S(145))
        self.ed_pin1.setAlignment(Qt.AlignCenter)
        self.ed_pin2 = VectorLineEdit(self.config.get("Hotkeys.PinClipboardAlt", "Ctrl+2"), card_hk, mono=True)
        self.ed_pin2.setFixedWidth(S(145))
        self.ed_pin2.setAlignment(Qt.AlignCenter)

        hk_rows = [
            ("启动截屏主热键", self.ed_cap1),
            ("启动截屏备用热键", self.ed_cap2),
            ("剪贴板贴图主热键", self.ed_pin1),
            ("剪贴板贴图备用热键", self.ed_pin2),
        ]
        for idx_r, (lbl_txt, editor) in enumerate(hk_rows):
            self._add_card_row(card_hk_vbox, lbl_txt, editor, add_divider=(idx_r < len(hk_rows) - 1))
        hk_vbox.addWidget(card_hk)
        hk_vbox.addStretch(1)
        self._add_settings_page(page_hk)

        # --- 页面 1：跨屏截图与取色 ---
        page_cap = QWidget(self.stack)
        cap_vbox = QVBoxLayout(page_cap)
        cap_vbox.setContentsMargins(0, 0, 0, 0)
        cap_vbox.setSpacing(S(12))

        cap_title = QLabel("截图与取色", page_cap)
        cap_title.setObjectName("pageHeaderTitle")
        cap_desc = QLabel("调整智能窗口边界吸附、CleanShot 光学放大镜及色号格式。", page_cap)
        cap_desc.setObjectName("pageHeaderDesc")
        cap_desc.setWordWrap(True)
        cap_vbox.addWidget(cap_title)
        cap_vbox.addWidget(cap_desc)

        card_cap = VectorCardFrame(page_cap, bg_hex="#242426", border_hex="#38383A", radius=10.0)
        card_cap_vbox = QVBoxLayout(card_cap)
        card_cap_vbox.setContentsMargins(S(16), S(6), S(16), S(6))
        card_cap_vbox.setSpacing(0)

        self.chk_autodetect = MacToggleSwitch("", card_cap)
        self.chk_autodetect.setChecked(bool(self.config.get("Capture.AutoDetectWindow", True)))
        self._add_card_row(card_cap_vbox, "自动吸附窗口与子控件边界", self.chk_autodetect, add_divider=True)

        self.chk_magnifier = MacToggleSwitch("", card_cap)
        self.chk_magnifier.setToolTip("C 复制色号，Shift 切换色号格式")
        self.chk_magnifier.setChecked(bool(self.config.get("Capture.ShowMagnifier", True)))
        self._add_card_row(card_cap_vbox, "显示光学像素放大镜与取色胶囊", self.chk_magnifier, add_divider=True)

        self.cmb_color_fmt = RecorderVectorComboBox(card_cap)
        self.cmb_color_fmt.addItems(["HEX", "RGB"])
        self.cmb_color_fmt.setCurrentText(self.config.get("Capture.ColorFormat", "HEX"))
        self.cmb_color_fmt.setFixedWidth(S(120))
        self._add_card_row(card_cap_vbox, "默认取色器复制格式", self.cmb_color_fmt, add_divider=False)

        cap_vbox.addWidget(card_cap)
        cap_vbox.addStretch(1)
        self._add_settings_page(page_cap)

        # --- 页面 2：贴图与防伪水印偏好 ---
        page_pin = QWidget(self.stack)
        pin_vbox = QVBoxLayout(page_pin)
        pin_vbox.setContentsMargins(0, 0, 0, 0)
        pin_vbox.setSpacing(S(12))

        pin_title = QLabel("贴图与水印", page_pin)
        pin_title.setObjectName("pageHeaderTitle")
        pin_desc = QLabel("调整桌面圆角悬浮贴图阴影及默认平铺水印文案。", page_pin)
        pin_desc.setObjectName("pageHeaderDesc")
        pin_desc.setWordWrap(True)
        pin_vbox.addWidget(pin_title)
        pin_vbox.addWidget(pin_desc)

        card_pin = VectorCardFrame(page_pin, bg_hex="#242426", border_hex="#38383A", radius=10.0)
        card_pin_vbox = QVBoxLayout(card_pin)
        card_pin_vbox.setContentsMargins(S(16), S(6), S(16), S(6))
        card_pin_vbox.setSpacing(0)

        self.chk_shadow = MacToggleSwitch("", card_pin)
        self.chk_shadow.setChecked(bool(self.config.get("Pin.ShadowEnabled", True)))
        self._add_card_row(card_pin_vbox, "显示贴图柔和环境投影与微光边缘", self.chk_shadow, add_divider=True)

        self.ed_watermark = VectorLineEdit(self.config.get("Mark.Watermark.Text", "LumiPin 保密水印"), card_pin)
        self.ed_watermark.setMinimumWidth(S(220))
        self._add_card_row(card_pin_vbox, "默认防伪水印文字", self.ed_watermark, add_divider=False)

        pin_vbox.addWidget(card_pin)
        pin_vbox.addStretch(1)
        self._add_settings_page(page_pin)

        self.search_page = SearchSettingsPage(self.config, self.stack)
        self._add_settings_page(self.search_page)
        self.actions_page = ActionSettingsPage(self.config, self.stack)
        self._add_settings_page(self.actions_page)
        right_layout.addWidget(self.stack, 1)

        # 底部保存与取消栏
        btn_row = QHBoxLayout()
        btn_row.setSpacing(S(10))
        btn_row.addStretch(1)

        cancel_btn = RecorderVectorButton("取消", right_panel)
        cancel_btn.clicked.connect(self.reject)

        save_btn = RecorderVectorButton("完成并保存", right_panel, primary=True, icon_name="check")
        save_btn.clicked.connect(lambda checked=False: self._save_all())

        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        right_layout.addLayout(btn_row)

        root_row.addWidget(right_panel, 1)
        self.apply_theme_styles()

    def _add_settings_page(self, page):
        scroll = QScrollArea(self.stack)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setWidget(page)
        page.setAutoFillBackground(False)
        self.stack.addWidget(scroll)

    @property
    def page_scroll(self):
        return self.stack.currentWidget()

    def _sync_category(self, index):
        if index >= 0:
            self.nav_group.button(index).setChecked(True)
            self.category_choice.setCurrentIndex(index)

    def showEvent(self, event) -> None:
        area = dialog_work_area(self)
        compact = area.width() < S(680) or area.height() < S(500)
        self.sidebar.setVisible(not compact)
        self.category_choice.setVisible(compact)
        horizontal = S(12 if compact else 26)
        vertical = S(8 if compact else 18)
        self._right_layout.setContentsMargins(horizontal, vertical, horizontal, vertical)
        self._right_layout.setSpacing(S(6 if compact else 12))
        for combo in (self.cmb_theme_mode, self.cmb_dock_close):
            combo.setMinimumWidth(S(130 if compact else 250))
        self.ed_watermark.setMinimumWidth(S(120 if compact else 220))
        row_width = area.width() - 16 - 2 * self._shadow_pad - 2 * horizontal - S(40)
        for row in self._card_rows:
            label, control = row.itemAt(0).widget(), row.itemAt(1).widget()
            needed = label.fontMetrics().horizontalAdvance(label.text()) + S(12)
            needed += max(control.minimumWidth(), control.minimumSizeHint().width())
            stacked = compact and needed > row_width
            row.setDirection(QBoxLayout.TopToBottom if stacked else QBoxLayout.LeftToRight)
            row.setSpacing(S(4 if stacked else 12))
        self.search_page.set_compact_layout(compact)
        self.actions_page.set_compact_layout(compact)
        # 首屏容纳桌面开关及四个快捷键，小屏仍按可用工作区收缩。
        fit_dialog_to_screen(self, self._settings_size, area)
        QDialog.showEvent(self, event)
        if not self._sort_connected:
            self._sort_connected = True
            self._desktop_sort.state_changed.connect(self._show_desktop_sort)
            self._show_desktop_sort(None, "正在读取")
            self._desktop_sort.refresh()
        animate_window_entrance(self, slide_dy=0, duration_ms=195, spring=False)

    def _show_desktop_sort(self, enabled, message):
        self._initial_desktop_sort = enabled
        label = "桌面图标自动归类"
        tip = ("保存后生效。每分钟按类型将新增图标放入对应分区，文件路径不变。"
               "关闭后保留现有分区和排列。")
        if enabled is None:
            status = message if message in ("正在读取", "正在保存") else (
                "未配置" if "未配置" in message else "不可用")
            label += f"（{status}）"
            tip = message
        self._sort_label.setText(label)
        self._sort_label.setToolTip(tip)
        self.chk_desktop_sort.setToolTip(tip)
        self.chk_desktop_sort.setAccessibleDescription(tip)
        self.chk_desktop_sort.setChecked(bool(enabled))
        self.chk_desktop_sort.setEnabled(enabled is not None)

    def _detach_desktop_sort(self, _result):
        if self._sort_connected:
            self._desktop_sort.state_changed.disconnect(self._show_desktop_sort)
            self._sort_connected = False

    def apply_theme_styles(self) -> None:
        dark = is_dark_mode()
        scroll_handle = "#48484a" if dark else "#c7c7cc"
        scroll_style = f"""
            QScrollArea {{background: transparent; border: none;}}
            QScrollBar:vertical {{background: transparent; width: {S(8)}px; margin: 0;}}
            QScrollBar::handle:vertical {{background: {scroll_handle}; min-height: {S(24)}px;}}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{height: 0;}}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{background: transparent;}}
        """
        for index in range(self.stack.count()):
            self.stack.widget(index).setStyleSheet(scroll_style)
        fg_main = "#F5F5F7" if dark else "#1D1D1F"
        fg_desc = "#98989D" if dark else "#6E6E73"
        fg_sub = "#98989d" if dark else "#6e6e73"
        self.setStyleSheet(
            f"""
            QDialog {{
                background: transparent;
                font-family: "{Theme.FONT_UI}";
                font-size: {FS(13)}px;
            }}
            QLabel {{font-family: "{Theme.FONT_UI}";}}
            QLabel#pageHeaderTitle {{
                color: {fg_main};
                font-size: {FS(18)}px;
                font-weight: bold;
                background: transparent;
            }}
            QLabel#pageHeaderDesc {{
                color: {fg_desc};
                font-size: {FS(12)}px;
                background: transparent;
            }}
            QLabel#fieldLbl {{
                color: {fg_main};
                font-size: {FS(13)}px;
                background: transparent;
            }}
            QLabel#brandSub {{
                color: {fg_sub};
                font-size: {FS(11)}px;
                background: transparent;
            }}
            """
        )
        self.update()
        for child in self.findChildren(QWidget):
            child.update()

    def _on_theme_combo_changed(self, _idx: int) -> None:
        mode = str(self.cmb_theme_mode.currentData() or "system")
        set_theme_mode(mode)
        self.apply_theme_styles()
        if hasattr(self, "search_page"):
            self.search_page.refresh_theme()
        if hasattr(self, "actions_page"):
            self.actions_page.refresh_theme()
        if self.parentWidget() is not None:
            self.parentWidget().setStyleSheet(get_adaptive_tooltip_qss())
            self.parentWidget().update()

    def reject(self) -> None:
        # 取消时恢复打开前的主题模式
        set_theme_mode(self._initial_theme_mode)
        if self.parentWidget() is not None:
            self.parentWidget().setStyleSheet(get_adaptive_tooltip_qss())
            self.parentWidget().update()
        super().reject()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        dark = is_dark_mode()
        pad = float(self._shadow_pad)
        card_rc = QRectF(
            pad,
            pad,
            max(20.0, float(self.width()) - pad * 2.0),
            max(20.0, float(self.height()) - pad * 2.0),
        )
        r = SF(self._card_radius)
        paint_hud_card(p, card_rc, r, shadow=True, alpha=248 if dark else 252, dark=dark)

        if self.sidebar.isHidden():
            p.end()
            return
        # 左侧导航栏微暗/微亮材质分层 + 1px 垂直矢量分割线
        clip_path = QPainterPath()
        clip_path.addRoundedRect(card_rc.adjusted(1.0, 1.0, -1.0, -1.0), max(1.0, r - 1.0), max(1.0, r - 1.0))
        p.save()
        p.setClipPath(clip_path)
        side_x = card_rc.left() + float(self._sidebar_w)
        p.fillRect(
            QRectF(card_rc.left(), card_rc.top(), float(self._sidebar_w), card_rc.height()),
            QColor(0, 0, 0, 38) if dark else QColor(0, 0, 0, 11),
        )
        p.setPen(QPen(QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 20), 1.0))
        p.drawLine(QPointF(side_x + 0.5, card_rc.top() + 1.0), QPointF(side_x + 0.5, card_rc.bottom() - 1.0))
        p.restore()
        p.end()

    def _add_card_row(self, card_vbox: QVBoxLayout, label_text: str, control: QWidget, add_divider: bool = True) -> QLabel:
        """向纯矢量 Grouped Inset Card 中添加一行左标题 + 右控件 + 1px 矢量分割线"""
        row_widget = QWidget()
        row_widget.setMinimumHeight(S(44))
        row_layout = QBoxLayout(QBoxLayout.LeftToRight, row_widget)
        self._card_rows.append(row_layout)
        row_layout.setContentsMargins(0, S(6), 0, S(6))
        row_layout.setSpacing(S(12))

        lbl = QLabel(label_text, row_widget)
        lbl.setObjectName("fieldLbl")
        lbl.setWordWrap(True)
        row_layout.addWidget(lbl, 1)
        row_layout.addWidget(control, 0, Qt.AlignVCenter)
        card_vbox.addWidget(row_widget)

        if add_divider:
            card_vbox.addWidget(VectorRowDivider(row_widget))
        return lbl

    def _save_all(self) -> None:
        from PyQt5.QtWidgets import QMessageBox

        try:
            search_settings = self.search_page.value()
            actions_settings = self.actions_page.value()
            existing_hotkeys = [self.ed_cap1.text(), self.ed_cap2.text(),
                               self.ed_pin1.text(), self.ed_pin2.text(),
                               self.config.get("Hotkeys.RestoreLastCapture", ""),
                               self.config.get("Hotkeys.TogglePinThrough", "")]
            if search_settings["hotkey"].lower() in [k.strip().lower() for k in existing_hotkeys]:
                raise ValueError("搜索快捷键与截图或贴图快捷键重复，请选择其他组合。")
            from action_context import parse_shortcut
            if actions_settings["hotkey"]:
                action_keys = set(parse_shortcut(actions_settings["hotkey"]))
                for other in existing_hotkeys + [search_settings["hotkey"]]:
                    if not other.strip():
                        continue
                    try:
                        other_keys = set(parse_shortcut(other))
                    except ValueError:
                        continue
                    if action_keys == other_keys:
                        raise ValueError("动作台快捷键与其他快捷键重复，请换一个组合。")
            actions_settings = self.actions_page.persist_background(actions_settings)
        except ValueError as exc:
            QMessageBox.warning(self, "设置未保存", str(exc))
            return
        autostart = self.chk_autostart.isChecked()
        autostart_changed = autostart != self._initial_autostart
        synchronous_autostart = self._apply_autostart is None and autostart_changed
        if synchronous_autostart:
            try:
                startup_manager.set_enabled(autostart)
            except OSError as exc:
                QMessageBox.warning(self, "设置未保存", startup_manager.describe_error(exc))
                return
        previous = deepcopy(self.config.data)
        if self._apply_autostart is None or autostart_changed:
            # 后台登记模式下，避免未改动的开关覆盖正在处理的启动设置。
            self.config.set("System.AutoStart", autostart, auto_save=False)
        self.config.set("Search", search_settings, auto_save=False)
        self.config.set("Actions", actions_settings, auto_save=False)
        chosen_theme = str(self.cmb_theme_mode.currentData() or "system")
        self.config.set("System.ThemeMode", chosen_theme, auto_save=False)
        self.config.set("System.AutoCheckUpdates", self.chk_updates.isChecked(), auto_save=False)
        self.config.set("System.ShowFloatingDock", self.chk_show_dock.isChecked(), auto_save=False)
        self.config.set("System.DockCloseAction", self.cmb_dock_close.currentData() or "ask", auto_save=False)
        self.config.set("Hotkeys.Capture", self.ed_cap1.text().strip(), auto_save=False)
        self.config.set("Hotkeys.CaptureAlt", self.ed_cap2.text().strip(), auto_save=False)
        self.config.set("Hotkeys.PinClipboard", self.ed_pin1.text().strip(), auto_save=False)
        self.config.set("Hotkeys.PinClipboardAlt", self.ed_pin2.text().strip(), auto_save=False)
        self.config.set("Capture.AutoDetectWindow", self.chk_autodetect.isChecked(), auto_save=False)
        self.config.set("Capture.ShowMagnifier", self.chk_magnifier.isChecked(), auto_save=False)
        self.config.set("Capture.ColorFormat", self.cmb_color_fmt.currentText(), auto_save=False)
        self.config.set("Mark.Watermark.Text", self.ed_watermark.text().strip(), auto_save=False)
        self.config.set("Pin.ShadowEnabled", self.chk_shadow.isChecked(), auto_save=False)
        if not self.config.save():
            self.config.data = previous
            message = "配置写入失败。请检查配置目录的写入权限或磁盘空间，然后重试。"
            if synchronous_autostart:
                try:
                    startup_manager.set_enabled(self._initial_autostart)
                except OSError as exc:
                    message += "\n开机启动项恢复失败。" + startup_manager.describe_error(exc)
            QMessageBox.warning(self, "设置未保存", message)
            return
        set_theme_mode(chosen_theme)
        if self._apply_autostart is not None and autostart_changed:
            # 安全软件拦截时注册表写入可能被挂起几十秒：交给后台线程，其他设置已照常保存；
            # 结果由通知胶囊提示，失败时配置会改回实际状态。
            self._apply_autostart(autostart)
        # 计划任务是唯一状态来源，取消、未改动或配置保存失败时不触碰它。
        desktop_sort = self.chk_desktop_sort.isChecked()
        if self._initial_desktop_sort is not None and desktop_sort != self._initial_desktop_sort:
            self._desktop_sort.save(desktop_sort)
        if self.on_saved_callback:
            self.on_saved_callback()
        self.accept()


class LauncherBrandBadge(QWidget):
    """
    悬浮工作台左侧紧凑品牌握把：
    遵循 Apple 灵动岛极简原则，移除冗余标题文字，保留 6 点矢量拖拽握把与 100% 纯矢量品牌徽标。
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(S(44), S(34))
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("LumiPin (流光贴) · 按住此处可跨屏幕任意拖拽工作台位置")

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        dark = is_dark_mode()
        # 1. 左侧双列 6 点防滑握把（纯矢量圆点）
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(152, 152, 157, 190) if dark else QColor(142, 142, 147, 185))
        cy = self.height() * 0.5
        for row_idx in (-1, 0, 1):
            for col_idx in (0, 1):
                gx = float(S(5) + col_idx * S(4))
                gy = cy + float(row_idx * S(5))
                p.drawEllipse(QPointF(gx, gy), SF(1.15), SF(1.15))

        # 2. 24×24 纯矢量品牌图标（直接在 QPainter 上绘制 QPainterPath，零位图重采样）
        icon_sz = float(S(24))
        ix = float(S(16))
        iy = (self.height() - icon_sz) * 0.5
        paint_brand_logo_vector(p, QRectF(ix, iy, icon_sz, icon_sz))


class LauncherActionButton(QPushButton):
    """
    悬浮工作台自绘胶囊按钮 (支持深浅色双主题自适应)：
    100% 纯矢量渲染：左侧矢量图标 + 中间抗锯齿文字 + 右侧矢量键帽角标（如 F1 / F2），支持微交互动效。
    """

    def __init__(
        self,
        icon_name: str,
        label_text: str,
        shortcut_badge: str = "",
        is_primary: bool = False,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.icon_name = icon_name
        self.label_text = label_text
        self.shortcut_badge = shortcut_badge
        self.is_primary = is_primary
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)

        self.font_label = make_font(12, bold=is_primary)
        self.font_badge = make_font(10, bold=True, mono=True)
        self._recalc_size()

    def _recalc_size(self) -> None:
        fm_lbl = QFontMetrics(self.font_label)
        fm_bdg = QFontMetrics(self.font_badge)
        w = S(11) + S(16) + S(7) + fm_lbl.horizontalAdvance(self.label_text) + S(11)
        if self.shortcut_badge:
            w += fm_bdg.horizontalAdvance(self.shortcut_badge) + S(12) + S(4)
        self.setFixedSize(w, S(34))

    def paintEvent(self, event) -> None:
        from PyQt5.QtGui import QPainterPath

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        dark = is_dark_mode()
        hovered = self.underMouse()
        pressed = self.isDown()
        ht = max(self._anim.hover_t, 1.0 if hovered else 0.0)
        pt = max(self._anim.press_t, 1.0 if pressed else 0.0)
        dy = self._anim.y_offset()
        rect = QRectF(0.5, 0.5 + dy, self.width() - 1.0, self.height() - 1.0)
        radius = SF(8.5)  # 同心圆角: 外框 R=14.5, 按钮 R=8.5
        btn_path = QPainterPath()
        btn_path.addRoundedRect(rect, radius, radius)

        if self.is_primary:
            base_c = QColor(Theme.HUD_ACCENT)
            hover_c = QColor("#2997FF" if dark else "#007AFF")
            press_c = QColor("#0066CC")
            bg = lerp_color(lerp_color(base_c, hover_c, ht), press_c, pt)
            p.fillPath(btn_path, bg)
            icon_c = "#FFFFFF"
            text_c = QColor("#FFFFFF")
        elif dark:
            if ht > 0.01 or pt > 0.01:
                c_surf = QColor(Theme.DARK_SURFACE)
                c_hov = QColor(Theme.DARK_HOVER)
                bg = lerp_color(QColor(c_surf.red(), c_surf.green(), c_surf.blue(), 0), lerp_color(c_surf, c_hov, pt), max(ht, pt))
                p.fillPath(btn_path, bg)
            icon_c = "#FFFFFF" if ht > 0.35 else Theme.HUD_ICON
            text_c = QColor(Theme.DARK_TEXT)
        else:
            if ht > 0.01 or pt > 0.01:
                alpha = int(round(14 * ht + 12 * pt))
                p.fillPath(btn_path, QColor(0, 0, 0, alpha))
            icon_c = "#1D1D1F" if ht > 0.35 else "#3A3A3C"
            text_c = QColor("#1D1D1F")

        # 1. 直接在 QPainter 上绘制纯矢量图标（零位图光栅化失真）
        icon_sz = float(S(16))
        ix = float(S(11))
        iy = (self.height() - icon_sz) * 0.5 + dy
        paint_vector_icon(p, self.icon_name, icon_c, QRectF(ix, iy, icon_sz, icon_sz))

        # 2. 绘制按钮主文案
        p.setFont(self.font_label)
        p.setPen(text_c)
        fm_lbl = QFontMetrics(self.font_label)
        tx = ix + icon_sz + float(S(7))
        tw = float(fm_lbl.horizontalAdvance(self.label_text))
        draw_aligned_text(p, QRectF(tx, dy, tw + S(2), float(self.height())), self.label_text)

        # 3. 绘制纯矢量键帽角标 (如 F1 / F2)
        if self.shortcut_badge:
            p.setFont(self.font_badge)
            fm_bdg = QFontMetrics(self.font_badge)
            bw = float(fm_bdg.horizontalAdvance(self.shortcut_badge) + S(10))
            bh = float(S(19))
            bx = self.width() - bw - float(S(8))
            by = (self.height() - bh) * 0.5 + dy
            badge_rect = QRectF(bx, by, bw, bh)
            badge_path = QPainterPath()
            badge_path.addRoundedRect(badge_rect, SF(5.0), SF(5.0))
            if self.is_primary:
                p.fillPath(badge_path, QColor(255, 255, 255, int(round(52 + 18 * ht))))
                p.setPen(QColor("#FFFFFF"))
            elif dark:
                p.fillPath(badge_path, lerp_color(QColor(Theme.DARK_SURFACE), QColor(Theme.DARK_HOVER), ht))
                p.setPen(lerp_color(QColor(Theme.DARK_MUTED), QColor(Theme.DARK_TEXT), ht))
            else:
                p.fillPath(badge_path, QColor(0, 0, 0, int(round(14 + 8 * ht))))
                p.setPen(lerp_color(QColor("#6E6E73"), QColor("#1D1D1F"), ht))
            draw_aligned_text(p, badge_rect, self.shortcut_badge, Qt.AlignHCenter)


class LauncherSeparator(QWidget):
    """悬浮工作台内部的 1px 竖向分隔线（自动适配深浅色模式）"""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setFixedSize(S(9), S(34))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        sep_col = QColor(Theme.DARK_BORDER) if is_dark_mode() else QColor(0, 0, 0, 24)
        p.setPen(QPen(sep_col, max(1.0, SF(1.0))))
        x = self.width() * 0.5
        p.drawLine(QPointF(x, float(S(9))), QPointF(x, float(self.height() - S(9))))


class LauncherIconButton(QPushButton):
    """悬浮工作台右侧纯矢量图标按钮（设置 / 折叠 / 隐藏，自动适配深浅色模式与微交互动效）"""

    def __init__(self, icon_name: str, is_danger_hover: bool = False, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.icon_name = icon_name
        self.is_danger_hover = is_danger_hover
        self._anim = VectorMicroAnimator(self)
        self.setAttribute(Qt.WA_Hover, True)
        self.setFixedSize(S(32), S(34))
        self.setCursor(Qt.PointingHandCursor)

    def set_icon_name(self, icon_name: str) -> None:
        self.icon_name = icon_name
        self.update()

    def paintEvent(self, event) -> None:
        from PyQt5.QtGui import QPainterPath

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        dark = is_dark_mode()
        hovered = self.underMouse()
        ht = max(self._anim.hover_t, 1.0 if hovered else 0.0)
        dy = self._anim.y_offset()
        rect = QRectF(0.5, 0.5 + dy, self.width() - 1.0, self.height() - 1.0)
        radius = SF(8.5)

        if ht > 0.01:
            btn_path = QPainterPath()
            btn_path.addRoundedRect(rect, radius, radius)
            if self.is_danger_hover:
                p.fillPath(btn_path, QColor(255, 69, 58, int(round((46 if dark else 34) * ht))))
                icon_c = Theme.HUD_DANGER if ht > 0.35 else (Theme.DARK_MUTED if dark else "#6E6E73")
            elif dark:
                c_surf = QColor(Theme.DARK_SURFACE)
                p.fillPath(btn_path, QColor(c_surf.red(), c_surf.green(), c_surf.blue(), int(round(c_surf.alpha() * ht))))
                icon_c = "#FFFFFF" if ht > 0.35 else Theme.DARK_MUTED
            else:
                p.fillPath(btn_path, QColor(0, 0, 0, int(round(16 * ht))))
                icon_c = "#1D1D1F" if ht > 0.35 else "#6E6E73"
        else:
            icon_c = Theme.DARK_MUTED if dark else "#6E6E73"

        icon_sz = float(S(16))
        ix = (self.width() - icon_sz) * 0.5
        iy = (self.height() - icon_sz) * 0.5 + dy
        paint_vector_icon(p, self.icon_name, icon_c, QRectF(ix, iy, icon_sz, icon_sz))


class HudToastWidget(QWidget):
    """
    100% 纯矢量绘制的 Apple HUD 灵动悬浮胶囊通知组件（自适应深浅色模式）：
    - 替代 QSystemTrayIcon.showMessage（避免 Windows 10/11 原生气泡通知顶部显示「python.exe」宿主进程名）；
    - 左侧 30×30 纯矢量品牌徽标 (paint_brand_logo_vector) + 弹簧缩放状态角标 + 右侧粗体主标题与副标题；
    - 支持灵动岛弹簧滑入（OutBack）与丝滑上滑渐隐退场（OutCubic）。
    """

    _WRAP_FLAGS = Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap | Qt.TextWrapAnywhere

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._shadow_pad = S(12)
        self._title = ""
        self._subtitle = ""
        self._display_title = ""
        self._display_subtitle = ""
        self._title_rect = QRect()
        self._subtitle_rect = QRect()
        self._title_font = make_font(13, bold=True)
        self._subtitle_font = make_font(11)
        self._top_margin = 0
        self._icon_name = "check"
        self._badge_color = "#30D158"
        self._badge_scale = 1.0
        self._retry_button = None
        self._copy_button = None
        self._on_retry = None
        self.setWindowFlags(
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self._badge_anim = QVariantAnimation(self)
        self._badge_anim.setDuration(280)
        self._badge_anim.setEasingCurve(QEasingCurve.OutBack)
        self._badge_anim.valueChanged.connect(self._on_badge_scale_changed)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._dismiss_toast)

    def _on_badge_scale_changed(self, val) -> None:
        self._badge_scale = float(val)
        self.update()

    def _dismiss_toast(self) -> None:
        animate_window_exit(self, slide_dy=-min(S(12), self._top_margin), duration_ms=175)

    def hideEvent(self, event) -> None:
        self._hide_timer.stop()
        self._on_retry = None
        super().hideEvent(event)

    def _retry(self) -> None:
        callback = self._on_retry
        if callback is not None:
            self.hide()
            callback()

    def _copy_full_message(self) -> None:
        text = self._title if not self._subtitle else self._title + "\n" + self._subtitle
        QApplication.clipboard().setText(text)
        self._copy_button.setText("已复制")

    @classmethod
    def _fit_text_height(cls, text, metrics, width, available_height):
        if not text:
            return 0, False
        if available_height < metrics.height():
            return 0, True
        measured = metrics.boundingRect(QRect(0, 0, width, 0), int(cls._WRAP_FLAGS), text).height()
        spacing = max(1, metrics.lineSpacing())
        visible = metrics.height() + (available_height - metrics.height()) // spacing * spacing
        return min(measured, visible), measured > visible

    def _layout_content(self, max_width, max_height, buttons):
        pad = self._shadow_pad
        left, right = pad + S(56), pad + S(14)
        inset = pad + S(7)
        button_gap = S(6)
        button_width = max((max(S(52), button.sizeHint().width()) for button in buttons), default=0)
        button_width = min(button_width, max(1, max_width - left - right - S(46)))
        button_space = button_width + S(10) if buttons else 0
        title_metrics, sub_metrics = QFontMetrics(self._title_font), QFontMetrics(self._subtitle_font)
        natural_width = max((metrics.horizontalAdvance(line)
                             for text, metrics in ((self._display_title, title_metrics),
                                                   (self._display_subtitle, sub_metrics))
                             for line in text.splitlines()), default=1)
        width = min(max_width, left + right + button_space + natural_width)
        text_width = max(1, width - left - right - button_space)

        available_height = max(0, max_height - 2 * inset)
        title_limit = min(available_height, title_metrics.height() + title_metrics.lineSpacing())
        title_height, title_overflow = self._fit_text_height(self._display_title, title_metrics, text_width, title_limit)
        gap = S(3) if title_height and self._display_subtitle else 0
        subtitle_height, subtitle_overflow = self._fit_text_height(
            self._display_subtitle, sub_metrics, text_width, available_height - title_height - gap)
        text_height = title_height + gap + subtitle_height
        button_height = min(S(30), max(1, (available_height - max(0, len(buttons) - 1) * button_gap)
                                          // max(1, len(buttons))))
        buttons_height = len(buttons) * button_height + max(0, len(buttons) - 1) * button_gap
        compact_height = S(54 if self._subtitle else 40) + 2 * pad
        height = min(max_height, max(compact_height, 2 * inset + max(text_height, buttons_height)))
        self.setFixedSize(width, height)

        top = (height - text_height) // 2
        self._title_rect = QRect(left, top, text_width, title_height)
        self._subtitle_rect = QRect(left, top + title_height + gap, text_width, subtitle_height)
        button_top = (height - buttons_height) // 2
        for button in buttons:
            button.setGeometry(width - right - button_width, button_top, button_width, button_height)
            button_top += button_height + button_gap
        return title_overflow or subtitle_overflow

    def show_toast(
        self,
        title: str,
        subtitle: str = "",
        icon_name: str = "check",
        badge_color: str = "#30D158",
        duration_ms: int = 2000,
        *,
        on_retry: Optional[Callable[[], None]] = None,
    ) -> None:
        self._title = title
        self._subtitle = subtitle
        # 大量日志只排版开头，完整内容仍可复制。
        self._display_title = title[:4096]
        self._display_subtitle = subtitle[:4096]
        self._title_font = make_font(13, bold=True)
        self._subtitle_font = make_font(11)
        self.setAccessibleName(title)
        self.setAccessibleDescription(subtitle)
        self._icon_name = icon_name
        self._badge_color = badge_color
        self._on_retry = on_retry
        buttons = []
        if on_retry is not None:
            if self._retry_button is None:
                self._retry_button = RecorderVectorButton("重试", self, primary=True)
                self._retry_button.setFocusPolicy(Qt.NoFocus)
                self._retry_button.clicked.connect(self._retry)
            buttons.append(self._retry_button)
        if self._retry_button is not None:
            self._retry_button.setVisible(on_retry is not None)

        pt = QCursor.pos()
        mon_rc = get_monitor_rect_at(pt.x(), pt.y(), work_area=True)
        if mon_rc.isEmpty():
            mon_rc = QApplication.primaryScreen().availableGeometry()
        self._top_margin = min(S(32), mon_rc.height() // 8)
        max_width = max(1, min(S(620), mon_rc.width() - S(16)))
        max_height = max(1, min(S(240), mon_rc.height() - self._top_margin - S(8)))
        overflow = self._layout_content(max_width, max_height, buttons)
        overflow = overflow or (self._display_title != title or self._display_subtitle != subtitle)
        if overflow:
            if self._copy_button is None:
                self._copy_button = RecorderVectorButton("复制全文", self)
                self._copy_button.setFocusPolicy(Qt.NoFocus)
                self._copy_button.clicked.connect(self._copy_full_message)
            self._copy_button.setText("复制全文")
            buttons.append(self._copy_button)
            self._layout_content(max_width, max_height, buttons)
        if self._copy_button is not None:
            self._copy_button.setVisible(overflow)
        x = mon_rc.x() + (mon_rc.width() - self.width()) // 2
        y = mon_rc.y() + self._top_margin
        self.move(x, y)
        self._badge_scale = 1.0
        self.show()
        self.raise_()
        animate_window_entrance(self, slide_dy=-min(S(16), self._top_margin), duration_ms=250, spring=True)
        self._badge_anim.stop()
        self._badge_anim.setStartValue(0.35)
        self._badge_anim.setEndValue(1.0)
        self._badge_anim.start()
        self.update()
        self._hide_timer.start(max(600, int(duration_ms)))

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        dark = is_dark_mode()
        pad = float(self._shadow_pad)
        card_rc = QRectF(pad, pad, self.width() - pad * 2.0, self.height() - pad * 2.0)
        paint_hud_card(p, card_rc, SF(14.0), shadow=True, alpha=246 if dark else 252, dark=dark)

        # 左侧绘制 LumiPin 纯矢量品牌徽标 + 右下角完成状态弹簧小圆标
        logo_sz = float(S(30))
        lx = card_rc.left() + float(S(14))
        ly = card_rc.top() + max(0.0, min((card_rc.height() - logo_sz) * 0.5, S(12)))
        paint_brand_logo_vector(p, QRectF(lx, ly, logo_sz, logo_sz))

        base_dot = float(S(13))
        sc = max(0.35, float(self._badge_scale))
        dot_sz = base_dot * sc
        cx = lx + logo_sz - base_dot * 0.15
        cy = ly + logo_sz - base_dot * 0.15
        dot_rc = QRectF(cx - dot_sz * 0.5, cy - dot_sz * 0.5, dot_sz, dot_sz)
        dot_path = QPainterPath()
        dot_path.addEllipse(dot_rc)
        p.fillPath(dot_path, QColor(self._badge_color))
        inset = SF(2.2) * sc
        paint_vector_icon(p, self._icon_name, "#FFFFFF", dot_rc.adjusted(inset, inset, -inset, -inset))

        p.setFont(self._title_font)
        p.setPen(QColor("#F5F5F7" if dark else "#1D1D1F"))
        if not self._title_rect.isEmpty():
            p.drawText(QRectF(self._title_rect), int(self._WRAP_FLAGS), self._display_title)
        if not self._subtitle_rect.isEmpty():
            p.setFont(self._subtitle_font)
            p.setPen(QColor("#98989D" if dark else "#6E6E73"))
            p.drawText(QRectF(self._subtitle_rect), int(self._WRAP_FLAGS), self._display_subtitle)
        p.end()


class FloatingLauncherDock(QWidget):
    """
    LumiPin (流光贴) 桌面悬浮快捷工作台 (Apple 灵动岛胶囊栏，支持深色/浅色双主题自适应)
    遵循同心圆角公式 (R_outer = 14.5px, R_inner = 8.5px, Padding = 6px)，
    1px 内侧高光微光边缘 + 全矢量图标 + 独立键帽徽章设计 + 弹簧入场动效。
    """

    def __init__(self, app_ctrl: "LumiPinController"):
        super().__init__(None)
        self.app_ctrl = app_ctrl
        self._drag_offset = QPoint()
        self._dragging = False
        self._collapsed = False
        self._shadow_pad = S(12)

        self.setWindowTitle("LumiPin (流光贴) 悬浮工作台")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(get_adaptive_tooltip_qss())

        row = QHBoxLayout(self)
        row.setContentsMargins(
            self._shadow_pad + S(8),
            self._shadow_pad + S(6),
            self._shadow_pad + S(6),
            self._shadow_pad + S(6),
        )
        row.setSpacing(S(4))

        self.brand_badge = LauncherBrandBadge(self)
        row.addWidget(self.brand_badge)

        self.btn_cap = LauncherActionButton("capture", "截屏", "F1", is_primary=True, parent=self)
        self.btn_cap.setToolTip("启动跨屏幕智能窗口探测截屏与标注 (F1 / Ctrl+1)")
        self.btn_cap.clicked.connect(lambda checked=False: self.app_ctrl.start_capture_with_delay(auto_ocr=False))
        row.addWidget(self.btn_cap)

        self.collapsible_btns: List[QWidget] = []
        self.btn_actions = LauncherActionButton("keyboard", "动作", "", is_primary=False, parent=self)
        self.btn_actions.setToolTip("鼠标附近的快捷动作台（侧键 / 右键划动 / Ctrl+Alt+Q）")
        self.btn_actions.clicked.connect(lambda checked=False: self.app_ctrl.actions.toggle())
        row.addWidget(self.btn_actions)
        self.collapsible_btns.append(self.btn_actions)
        self.btn_search = LauncherActionButton("magnifier", "搜索", "", is_primary=False, parent=self)
        self.btn_search.setToolTip("搜索文件、图片与保存目录（双击 Ctrl）")
        self.btn_search.clicked.connect(lambda checked=False: self.app_ctrl.search.show())
        row.addWidget(self.btn_search)
        self.collapsible_btns.append(self.btn_search)

        self.btn_pin = LauncherActionButton("paste_pin", "贴图", "F2", is_primary=False, parent=self)
        self.btn_pin.setToolTip("将剪贴板中的图像、文本或 #HEX 色号贴到屏幕置顶 (F2 / Ctrl+2)")
        self.btn_pin.clicked.connect(lambda checked=False: self.app_ctrl.pin_from_clipboard())
        row.addWidget(self.btn_pin)
        self.collapsible_btns.append(self.btn_pin)

        self.btn_ocr = LauncherActionButton("ocr", "识字", "", is_primary=False, parent=self)
        self.btn_ocr.setToolTip("框选屏幕任意区域并调用离线 OCR 提取文字")
        self.btn_ocr.clicked.connect(lambda checked=False: self.app_ctrl.start_capture_with_delay(auto_ocr=True))
        row.addWidget(self.btn_ocr)
        self.collapsible_btns.append(self.btn_ocr)

        self.btn_hist = LauncherActionButton("history", "历史", "", is_primary=False, parent=self)
        self.btn_hist.setToolTip("查看与恢复最近截图贴图记录 (Ctrl+Shift+T)")
        self.btn_hist.clicked.connect(lambda checked=False: self._show_history_popup())
        row.addWidget(self.btn_hist)
        self.collapsible_btns.append(self.btn_hist)

        self.sep_tools = LauncherSeparator(self)
        row.addWidget(self.sep_tools)
        self.collapsible_btns.append(self.sep_tools)

        self.btn_cfg = LauncherIconButton("settings", is_danger_hover=False, parent=self)
        self.btn_cfg.setToolTip("打开 LumiPin (流光贴) 首选项设置中心")
        self.btn_cfg.clicked.connect(lambda checked=False: self.app_ctrl.open_settings())
        row.addWidget(self.btn_cfg)
        self.collapsible_btns.append(self.btn_cfg)

        self.btn_collapse = LauncherIconButton("chevron_left", is_danger_hover=False, parent=self)
        self.btn_collapse.setToolTip("折叠/展开快捷工作台")
        self.btn_collapse.clicked.connect(lambda checked=False: self._toggle_collapse())
        row.addWidget(self.btn_collapse)

        self.btn_min = LauncherIconButton("close", is_danger_hover=True, parent=self)
        self.btn_min.setToolTip("关闭悬浮工作台（可选择永久隐藏浮窗或彻底退出程序，右键可快捷设置）")
        self.btn_min.clicked.connect(lambda checked=False: self.app_ctrl.on_dock_close_clicked())
        row.addWidget(self.btn_min)
        self.collapsible_btns.append(self.btn_min)

        self.adjustSize()

        # 默认停靠在当前主显示器右上侧醒目且不挡视线的位置
        pt = QCursor.pos()
        mon_rc = get_monitor_rect_at(pt.x(), pt.y(), work_area=True)
        self.move(mon_rc.x() + mon_rc.width() - self.width() - S(32), mon_rc.y() + S(28))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        animate_window_entrance(self, slide_dy=-S(10), duration_ms=220, spring=True)

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        right_edge = self.x() + self.width()
        top_y = self.y()
        for w in self.collapsible_btns:
            w.setVisible(not self._collapsed)
        self.btn_collapse.set_icon_name("chevron_right" if self._collapsed else "chevron_left")
        self.adjustSize()
        self.move(right_edge - self.width(), top_y)
        animate_window_entrance(self, slide_dy=0, duration_ms=145, spring=False)
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        p = self._shadow_pad
        card_rect = QRectF(p, p, self.width() - p * 2, self.height() - p * 2)
        radius = SF(14.5)

        # Apple HUD 自适应深色/浅色磨砂主背景（柔和环境投影 + 1px 内外双层微光描边）
        paint_hud_card(painter, card_rect, radius, shadow=True)

    def _show_history_popup(self) -> None:
        self.app_ctrl.search.show(scope="history")

    def contextMenuEvent(self, event) -> None:
        """悬浮工作台右键快捷菜单：100% 纯矢量 Apple HUD 弹出菜单（自动适配深浅色模式）"""
        menu = MacVectorMenu(parent=self)

        act_hide = menu.add_vector_action(
            "永久隐藏悬浮窗（截图后不再自动弹出）",
            icon_name="chevron_right",
            icon_color=Theme.HUD_ICON,
        )
        act_hide.triggered.connect(lambda checked=False: self.app_ctrl.set_dock_enabled(False))

        act_quit = menu.add_vector_action(
            "彻底退出 LumiPin 程序",
            icon_name="close",
            icon_color=Theme.HUD_DANGER,
            danger=True,
        )
        act_quit.triggered.connect(lambda checked=False: self.app_ctrl.quit_app())

        menu.addSeparator()
        cur_mode = self.app_ctrl.config.get("System.DockCloseAction", "ask")
        for mode_key, mode_title in [
            ("hide_dock", "点击「×」时：永久隐藏悬浮窗（截图不再弹出）"),
            ("quit_app", "点击「×」时：直接彻底退出程序"),
            ("ask", "点击「×」时：弹窗询问"),
        ]:
            act_m = menu.add_vector_action(
                mode_title,
                checkable=True,
                checked=(cur_mode == mode_key),
            )
            act_m.triggered.connect(
                lambda checked=False, mk=mode_key: self.app_ctrl.config.set("System.DockCloseAction", mk, auto_save=True)
            )

        menu.addSeparator()
        act_cfg = menu.add_vector_action(
            "首选项设置...",
            icon_name="settings",
            icon_color=Theme.HUD_ICON,
        )
        act_cfg.triggered.connect(lambda checked=False: self.app_ctrl.open_settings())

        menu.exec_(event.globalPos())

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._drag_offset = event.globalPos() - self.pos()

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPos() - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False


class _AutoStartBridge(QObject):
    """把后台线程里的启动项登记结果转回界面线程。"""

    finished = pyqtSignal(bool, object)

    def __init__(self, handler) -> None:
        super().__init__()
        self._handler = handler
        self.finished.connect(self._deliver, Qt.QueuedConnection)

    @pyqtSlot(bool, object)
    def _deliver(self, enabled, error) -> None:
        self._handler(enabled, error)


class LumiPinController:
    """LumiPin (流光贴) 核心业务总控制器"""

    def __init__(self, app: QApplication, *, listen_for_commands=True):
        self.app = app
        from action_context import WindowsInput
        self._action_initial_source = WindowsInput().snapshot()
        self.config = ConfigManager()
        set_theme_mode(self.config.get("System.ThemeMode", "system"))
        self._configure_ocr_worker()
        self._last_effective_dark: bool = is_dark_mode()

        self.detector = UiRegionDetector()
        self.shortcut_mgr = GlobalShortcutManager()
        self.app.installNativeEventFilter(self.shortcut_mgr)

        self.active_overlay: Optional[CaptureOverlay] = None
        self._capture_transition_pending = False
        self._hidden_capture_results = []
        self.pin_windows: List[PinWindow] = []
        self.reference_board = None
        self._should_restore_dock: bool = False

        # 1. 创建悬浮工作台与纯矢量灵动通知胶囊（严格遵循配置 System.ShowFloatingDock，若已设为永久隐藏则不显示）
        self.dock = FloatingLauncherDock(self)
        self.hud_toast = HudToastWidget()
        # 保存后设置窗口可立即关闭，由主控制器接收异步回读结果。
        self._desktop_sort = DesktopSortSettings(self.app, self.hud_toast.show_toast)
        # 开机启动项在后台线程登记：安全软件拦截注册表写入时可能挂起几十秒，不能卡住界面线程。
        self._autostart_notify_success = False
        self._autostart_bridge = _AutoStartBridge(self._on_autostart_applied)
        self.autostart_applier = startup_manager.StartupApplier(self._autostart_bridge.finished.emit)
        if bool(self.config.get("System.ShowFloatingDock", True)):
            self.dock.show()

        # 搜索模块复用同一 Qt 应用、托盘与全局快捷键管理器。
        self.search = SearchHub(self)
        self._history_changed = self.search.service.historyChanged.emit
        self.app.aboutToQuit.connect(self.search.close)
        self.actions = ActionHub(self)
        self.app.aboutToQuit.connect(self.actions.close)

        # 2. 创建系统托盘图标与 100% 纯矢量右键菜单
        self.tray = QSystemTrayIcon(create_lumipin_app_icon(), self.app)
        self.tray.setToolTip("LumiPin (流光贴)\nF1/Ctrl+1: 跨屏截图 | F2/Ctrl+2: 贴图")
        self.tray_menu = MacVectorMenu()
        self.tray_history_menu = self.build_history_menu(self.tray_menu)
        from update_ui import UpdateManager
        self.updates = UpdateManager(self)
        self.tray.messageClicked.connect(self.updates.show)
        self.app.aboutToQuit.connect(self.updates.close)
        self._rebuild_tray_menu()
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

        # 3. 注册系统全局热键
        self.register_all_hotkeys()

        # 4. 启动本地回环 IPC 监听服务 (127.0.0.1:47892)，支持 Quicker / 命令行毫秒级单实例命令唤醒
        self._init_command_listener(listen_for_commands)

        # 5. 定时监听 Windows 系统深浅色主题切换（当处于 "system" 跟随系统模式时实时同步刷新 UI）
        self._theme_watch_timer = QTimer(self.dock)
        self._theme_watch_timer.setInterval(1500)
        self._theme_watch_timer.timeout.connect(self._poll_system_theme)
        self._theme_watch_timer.start()

    def _poll_system_theme(self) -> None:
        cur_dark = is_dark_mode()
        if cur_dark != self._last_effective_dark:
            self._last_effective_dark = cur_dark
            self.dock.setStyleSheet(get_adaptive_tooltip_qss())
            self.dock.update()
            self._rebuild_tray_menu()
            for w in QApplication.topLevelWidgets():
                if hasattr(w, "_refresh_theme_styles"):
                    try:
                        w._refresh_theme_styles()
                    except Exception:
                        pass
                w.update()

    def set_dock_enabled(self, enabled: bool) -> None:
        """设置是否显示桌面悬浮快捷工作台，并持久化写入配置（隐藏后触发截图或重启均不再弹出）"""
        enabled = bool(enabled)
        self.config.set("System.ShowFloatingDock", enabled, auto_save=True)
        if enabled:
            self.dock.show()
            self.dock.raise_()
        else:
            self._should_restore_dock = False
            self.dock.hide()
        self._rebuild_tray_menu()

    def on_dock_close_clicked(self) -> None:
        """处理悬浮工作台右上角「×」关闭按钮点击事件（100% 纯矢量自适应黑白双主题弹窗）"""
        action = self.config.get("System.DockCloseAction", "ask")
        if action == "quit_app":
            self.quit_app()
            return
        if action == "hide_dock":
            self.set_dock_enabled(False)
            return

        dark = is_dark_mode()
        title_fg = "#F5F5F7" if dark else "#1D1D1F"
        desc_fg = "#98989D" if dark else "#6E6E73"
        em_fg = "#F5F5F7" if dark else "#1D1D1F"
        danger_fg = "#FF453A" if dark else "#FF3B30"

        dlg = DarkHudDialog(self.dock, radius=14.0)
        dlg.setWindowTitle("LumiPin (流光贴) · 关闭悬浮工作台")
        pad = dlg._shadow_pad
        dlg.setFixedWidth(S(460) + pad * 2)
        dlg.setStyleSheet(
            f"""
            QDialog {{
                background: transparent;
                font-family: "{Theme.FONT_UI}";
            }}
            QLabel#titleLbl {{
                color: {title_fg};
                font-size: {FS(15)}px;
                font-weight: bold;
                background: transparent;
            }}
            QLabel#descLbl {{
                color: {desc_fg};
                font-size: {FS(12)}px;
                background: transparent;
            }}
            """
        )
        vbox = QVBoxLayout(dlg)
        vbox.setContentsMargins(pad + S(22), pad + S(18), pad + S(22), pad + S(18))
        vbox.setSpacing(S(14))

        title_lbl = QLabel("请选择点击「×」关闭按钮的操作方式", dlg)
        title_lbl.setObjectName("titleLbl")
        vbox.addWidget(title_lbl)

        info_card = VectorCardFrame(dlg, radius=10.0)
        info_vbox = QVBoxLayout(info_card)
        info_vbox.setContentsMargins(S(14), S(12), S(14), S(12))
        info_vbox.setSpacing(S(10))

        desc_lbl = QLabel(
            f"• <b style='color:{em_fg};'>永久隐藏悬浮窗</b>：关闭桌面悬浮条且<b style='color:{em_fg};'>后续触发截图或重启时不再自动弹出</b>，后台继续保留快捷键 (F1/F2) 与 Quicker 极速调用。<br>"
            f"• <b style='color:{danger_fg};'>彻底退出程序</b>：完全关闭 LumiPin 后台进程与系统托盘图标。",
            info_card,
        )
        desc_lbl.setObjectName("descLbl")
        desc_lbl.setWordWrap(True)
        info_vbox.addWidget(desc_lbl)
        info_vbox.addWidget(VectorRowDivider(info_card))

        chk_remember = MacToggleSwitch("记住我的选择，以后点击「×」直接执行（可在设置中修改）", info_card)
        chk_remember.setChecked(True)
        info_vbox.addWidget(chk_remember)
        vbox.addWidget(info_card)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(S(8))
        btn_hide = RecorderVectorButton("永久隐藏悬浮窗", dlg, primary=True, icon_name="check")
        btn_quit = RecorderVectorButton("彻底退出程序", dlg, danger=True, icon_name="close")
        btn_cancel = RecorderVectorButton("取消", dlg)

        btn_row.addWidget(btn_hide)
        btn_row.addWidget(btn_quit)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_cancel)
        vbox.addLayout(btn_row)

        choice = {"act": ""}

        def _choose(act_name: str) -> None:
            choice["act"] = act_name
            dlg.accept()

        btn_hide.clicked.connect(lambda checked=False: _choose("hide_dock"))
        btn_quit.clicked.connect(lambda checked=False: _choose("quit_app"))
        btn_cancel.clicked.connect(dlg.reject)

        if dlg.exec_() == QDialog.Accepted and choice["act"]:
            chosen = choice["act"]
            if chk_remember.isChecked():
                self.config.set("System.DockCloseAction", chosen, auto_save=True)
            if chosen == "quit_app":
                self.quit_app()
            elif chosen == "hide_dock":
                self.set_dock_enabled(False)

    def _init_command_listener(self, enabled: bool) -> None:
        self.ipc_server = QTcpServer(self.dock)
        self.ipc_server.newConnection.connect(self._on_ipc_connection)
        self._ipc_retry_timer = QTimer(self.ipc_server)
        self._ipc_retry_timer.setInterval(1500)
        self._ipc_retry_timer.timeout.connect(self._listen_for_commands)
        if enabled:
            self._listen_for_commands()

    def _listen_for_commands(self) -> None:
        import logging

        retrying = self._ipc_retry_timer.isActive()
        if self.ipc_server.listen(QHostAddress.LocalHost, LUMIPIN_IPC_PORT):
            self._ipc_retry_timer.stop()
            if retrying:
                logging.getLogger(__name__).info("本地指令端口 127.0.0.1:%d 恢复监听", LUMIPIN_IPC_PORT)
            return

        busy = self.ipc_server.serverError() == QAbstractSocket.AddressInUseError
        if not (busy and retrying):
            logging.getLogger(__name__).warning(
                "本地指令端口 127.0.0.1:%d 监听失败：%s", LUMIPIN_IPC_PORT, self.ipc_server.errorString())
        if busy and not retrying:
            self._ipc_retry_timer.start()
        elif not busy:
            self._ipc_retry_timer.stop()

    def _on_ipc_connection(self) -> None:
        while self.ipc_server.hasPendingConnections():
            conn = self.ipc_server.nextPendingConnection()
            if conn is None:
                continue
            if conn.bytesAvailable() > 0 or conn.waitForReadyRead(120):
                self._read_ipc_socket(conn)
            else:
                conn.readyRead.connect(lambda c=conn: self._read_ipc_socket(c))

    def _read_ipc_socket(self, conn) -> None:
        try:
            raw = bytes(conn.readAll()).decode("utf-8", errors="ignore").strip()
            if not raw:
                return
            conn.write(b"OK\n")
            conn.flush()
            conn.waitForBytesWritten(50)
            conn.disconnectFromHost()
            self.execute_command(raw)
        except Exception:
            pass

    def execute_command(self, cmd: str) -> None:
        """执行来自 Quicker / CLI / IPC 的动作指令"""
        c = cmd.strip()
        low = c.lower().lstrip("-")
        if low.startswith("pin-file:"):
            filepath = c.split(":", 1)[1].strip().strip('"')
            self.pin_from_file(filepath)
        elif low == "search":
            self.search.show()
        elif low == "actions":
            self.actions.toggle()
        elif low in ("video-compress", "video-gif", "video-merge", "spine-export", "spine-bake"):
            self.actions.show_conversion({'video-compress':'compress','video-gif':'gif','video-merge':'merge',
                                          'spine-export':'spine','spine-bake':'bake'}[low])
        elif low == "history":
            self.search.show(scope="history")
        elif low in ("capture", "shot"):
            # 预留 120ms 让 Quicker 弹出面板收起动画执行完毕后再抓取干净桌面
            self.start_capture_with_delay(auto_ocr=False, delay_ms=120)
        elif low in ("pin", "paste"):
            self.pin_from_clipboard()
        elif low == "ocr":
            self.start_capture_with_delay(auto_ocr=True, delay_ms=120)
        elif low == "capture-translate":
            self.start_capture_with_delay(delay_ms=120, auto_translate=True)
        elif low == "capture-ai":
            self.start_capture_with_delay(delay_ms=120, auto_ai=True)
        elif low == "reference-board":
            self.show_reference_board()
        elif low == "capture-reference":
            # 画布已打开时复用工具栏入口，在隐藏窗口之前记住选区和落点。
            if self.reference_board is not None and self.reference_board.isVisible():
                self.reference_board.request_capture()
            else:
                self.capture_to_reference()
        elif low == "restore":
            self.restore_last_history_pin()
        elif low == "toggle-dock":
            self.set_dock_enabled(not self.dock.isVisible())
        elif low == "show-dock":
            self.set_dock_enabled(True)
        elif low == "hide-dock":
            self.set_dock_enabled(False)
        elif low == "unthrough":
            self.clear_all_mouse_through()
        elif low == "close-pins":
            self.close_all_pins()
        elif low in ("settings", "config"):
            self.open_settings()
        elif low == "restart":
            self.quit_app(restart=True)
        elif low in ("quit", "exit"):
            self.quit_app()

    def register_all_hotkeys(self) -> None:
        self.shortcut_mgr.unregister_all()
        self._hotkey_errors = []
        for key_path, handler in [
            ("Actions.hotkey", self.actions.toggle),
            ("Search.hotkey", self.search.toggle),
            ("Hotkeys.Capture", self.start_capture),
            ("Hotkeys.CaptureAlt", self.start_capture),
            ("Hotkeys.PinClipboard", self.pin_from_clipboard),
            ("Hotkeys.PinClipboardAlt", self.pin_from_clipboard),
            ("Hotkeys.RestoreLastCapture", self.restore_last_history_pin),
            ("Hotkeys.TogglePinThrough", self.clear_all_mouse_through),
        ]:
            seq = self.config.get(key_path, "")
            if seq:
                if self.shortcut_mgr.register_shortcut(seq, handler) is None:
                    self._hotkey_errors.append(seq)
        if self._hotkey_errors:
            QTimer.singleShot(0, lambda: self.hud_toast.show_toast(
                "部分快捷键被占用", "、".join(self._hotkey_errors) + "；可从托盘打开功能",
                duration_ms=4500))

    def _rebuild_tray_menu(self) -> None:
        self.tray_menu.clear()
        board_action = self.tray_menu.add_vector_action("参考画布", icon_name="paste_pin", icon_color="#8b6cf5")
        board_action.triggered.connect(lambda checked=False: self.show_reference_board())
        actions_action = self.tray_menu.add_vector_action("快捷动作台", icon_name="keyboard", icon_color="#0071e3")
        actions_action.triggered.connect(lambda checked=False: self.actions.toggle())
        search_action = self.tray_menu.add_vector_action("搜索文件与图片", icon_name="magnifier", icon_color="#0071e3")
        search_action.triggered.connect(lambda checked=False: self.search.show())

        cap_hk = f"{self.config.get('Hotkeys.Capture', 'F1')} / {self.config.get('Hotkeys.CaptureAlt', 'Ctrl+1')}"
        act_cap = self.tray_menu.add_vector_action(
            f"跨屏截图\t{cap_hk}",
            icon_name="capture",
            icon_color="#0A84FF",
        )
        act_cap.triggered.connect(lambda checked=False: self.start_capture_with_delay(auto_ocr=False))

        pin_hk = f"{self.config.get('Hotkeys.PinClipboard', 'F2')} / {self.config.get('Hotkeys.PinClipboardAlt', 'Ctrl+2')}"
        act_pin = self.tray_menu.add_vector_action(
            f"贴图剪贴板\t{pin_hk}",
            icon_name="paste_pin",
            icon_color="#30D158",
        )
        act_pin.triggered.connect(lambda checked=False: self.pin_from_clipboard())

        act_ocr = self.tray_menu.add_vector_action(
            "截屏离线 OCR 识字",
            icon_name="ocr",
            icon_color="#FF9F0A",
        )
        act_ocr.triggered.connect(lambda checked=False: self.start_capture_with_delay(auto_ocr=True))

        for label, kind, icon in (("压缩视频…", "compress", "video_compress"),
                                  ("视频转 GIF…", "gif", "gif"), ("视频拼接…", "merge", "video_merge"),
                                  ("Spine 单页导出…", "spine", "save"),
                                  ("Spine 烘焙 / 精简…", "bake", "play")):
            conversion_action = self.tray_menu.add_vector_action(label, icon_name=icon, icon_color="#0A84FF")
            conversion_action.triggered.connect(lambda checked=False, k=kind: self.actions.show_conversion(k))

        self.tray_menu.addSeparator()

        hist_act = self.tray_menu.addMenu(self.tray_history_menu)
        hist_act.setProperty("vector_icon", "history")
        hist_act.setProperty("icon_color", Theme.HUD_ICON)

        act_unthrough = self.tray_menu.add_vector_action(
            "恢复所有鼠标穿透的贴图\tCtrl+Shift+M",
            icon_name="pin",
            icon_color=Theme.HUD_ICON,
        )
        act_unthrough.triggered.connect(lambda checked=False: self.clear_all_mouse_through())

        act_close_pins = self.tray_menu.add_vector_action(
            "关闭全部桌面贴图",
            icon_name="close",
            icon_color=Theme.HUD_ICON,
        )
        act_close_pins.triggered.connect(lambda checked=False: self.close_all_pins())

        self.tray_menu.addSeparator()

        dock_shown = bool(self.config.get("System.ShowFloatingDock", True))
        act_dock = self.tray_menu.add_vector_action(
            "显示桌面悬浮快捷工作台",
            checkable=True,
            checked=dock_shown,
        )
        act_dock.triggered.connect(lambda checked=False, target=not dock_shown: self.set_dock_enabled(target))

        act_cfg = self.tray_menu.add_vector_action(
            "首选项设置 (Configuration)...",
            icon_name="settings",
            icon_color=Theme.HUD_ICON,
        )
        act_cfg.triggered.connect(lambda checked=False: self.open_settings())

        updates = getattr(self, "updates", None)
        if updates is not None:
            self.update_action = self.tray_menu.add_vector_action(
                updates.menu_text(), icon_name="history", icon_color="#007AFF")
            self.update_action.triggered.connect(updates.show)

        act_about = self.tray_menu.add_vector_action(
            "关于 LumiPin (流光贴)",
            icon_name="info",
            icon_color=Theme.HUD_ICON,
        )
        act_about.triggered.connect(lambda checked=False: self.show_about())

        self.tray_menu.addSeparator()

        act_restart = self.tray_menu.add_vector_action(
            "重新启动 LumiPin",
            icon_name="history",
            icon_color=Theme.HUD_ICON,
        )
        act_restart.triggered.connect(lambda checked=False: self.quit_app(restart=True))

        act_quit = self.tray_menu.add_vector_action(
            "退出 LumiPin (流光贴)",
            icon_name="close",
            icon_color=Theme.HUD_DANGER,
            danger=True,
        )
        act_quit.triggered.connect(lambda checked=False: self.quit_app())

    def build_history_menu(self, parent_widget: QWidget) -> MacVectorMenu:
        menu = MacVectorMenu("截图历史", parent_widget, populate=self._refresh_history_menu)
        action = menu.add_vector_action("搜索全部截图历史…", icon_name="magnifier", icon_color="#0071e3")
        action.triggered.connect(lambda checked=False: self.search.show(scope="history"))
        menu.addSeparator()
        return menu

    def _refresh_history_menu(self, menu: MacVectorMenu) -> None:
        # 保留搜索入口和分隔线，只更新最近截图。
        for action in menu.actions()[2:]:
            menu.removeAction(action)
            action.deleteLater()
        records = self.config.list_history_records(include_pending=True)
        if not records:
            empty_act = menu.add_vector_action("（暂无历史截图记录）")
            empty_act.setEnabled(False)
            return
        for rec in records[:12]:
            title = rec.get("title") or rec.get("datetime", "")
            w, h = rec.get("width", 0), rec.get("height", 0)
            act = menu.add_vector_action(
                f"{'★ ' if rec.get('keep') else ''}{title}\t{w} × {h} px",
                icon_name="pin",
                icon_color="#0A84FF",
            )
            act.triggered.connect(lambda checked=False, path=rec["image_path"]: self.pin_from_file(path))

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.Trigger or reason == QSystemTrayIcon.DoubleClick:
            self.start_capture()

    # ================= 核心跨屏截屏与贴图动作 =================
    def _restore_dock_if_needed(self) -> None:
        """仅当截屏前悬浮窗处于开启状态且配置允许显示时，才在截屏结束后恢复显示"""
        should_restore, self._should_restore_dock = self._should_restore_dock, False
        if (should_restore and not getattr(self, '_quitting', False)
                and bool(self.config.get("System.ShowFloatingDock", True))):
            self.dock.show()

    def _capture_in_progress(self) -> bool:
        # 长截图和录制会暂时隐藏遮罩，直到真正关闭时才释放本次截图。
        return self._capture_transition_pending or self.active_overlay is not None

    def _hide_results_for_capture(self) -> None:
        self._hidden_capture_results = []
        for dialog in QApplication.topLevelWidgets():
            if (getattr(dialog, '_lumipin_capture_result', False) and dialog.parentWidget() is self.dock
                    and dialog.isVisible() and not dialog.isMinimized()):
                self._hidden_capture_results.append(weakref.ref(dialog))
                dialog.hide()

    def _restore_results_after_capture(self) -> None:
        hidden, self._hidden_capture_results = getattr(self, '_hidden_capture_results', ()), []
        if getattr(self, '_quitting', False):
            return
        for reference in hidden:
            dialog = reference()
            if dialog is None:
                continue
            try:
                show_without_activation = dialog.testAttribute(Qt.WA_ShowWithoutActivating)
                dialog.setAttribute(Qt.WA_ShowWithoutActivating)
                dialog.show()
                dialog.setAttribute(Qt.WA_ShowWithoutActivating, show_without_activation)
            except RuntimeError:
                continue  # 结果可能已关闭，Qt 已释放窗口。

    def start_capture_with_delay(self, auto_ocr: bool = False, delay_ms: int = 25, auto_translate: bool = False,
                                 auto_reference: bool = False, auto_ai: bool = False, *, reference_target=None) -> None:
        """从悬浮工作台、菜单或 Quicker 点击时，立即隐藏工作台并在指定延迟后抓取干净的全虚拟桌面"""
        if (self._capture_in_progress() or getattr(self, '_quitting', False)
                or QApplication.activeModalWidget() is not None):
            return
        self._capture_transition_pending = True
        if auto_reference and self.reference_board is not None:
            self.reference_board.hide()
        self.search.hide_for_capture()
        self._hide_results_for_capture()
        was_dock_visible = self.dock.isVisible() and bool(self.config.get("System.ShowFloatingDock", True))
        if self.dock.isVisible():
            self.dock.hide()

        def launch():
            self._capture_transition_pending = False
            self._do_start_capture(restore_dock=was_dock_visible, auto_ocr=auto_ocr,
                                   auto_translate=auto_translate, auto_reference=auto_reference, auto_ai=auto_ai,
                                   reference_target=reference_target)

        QTimer.singleShot(int(delay_ms), launch)

    def start_capture(self) -> None:
        self.start_capture_with_delay(delay_ms=15)

    def _do_start_capture(self, restore_dock: bool = True, auto_ocr: bool = False, auto_translate: bool = False,
                          auto_reference: bool = False, auto_ai: bool = False, *, reference_target=None) -> None:
        if self._capture_in_progress() or getattr(self, '_quitting', False):
            return

        self._should_restore_dock = bool(restore_dock and self.config.get("System.ShowFloatingDock", True))
        if QApplication.activeModalWidget() is not None:
            self._restore_capture_windows(auto_reference)
            return

        try:
            exclude = {int(self.dock.winId())}
            exclude.update(int(pin.winId()) for pin in self.pin_windows if pin.isVisible())
            if self.config.get("Capture.AutoDetectWindow", True):
                self.detector.snapshot_all_win_rect(exclude_hwnds=exclude)
            else:
                self.detector.regions.clear()

            virtual_geo = get_virtual_desktop_rect()
            full_qimg = grab_screen_rect(virtual_geo.x(), virtual_geo.y(), virtual_geo.width(), virtual_geo.height())
            if full_qimg.isNull():
                raise OSError("未能获取屏幕画面")
            overlay = CaptureOverlay(full_qimg, virtual_geo, self.detector, self.config, auto_ocr=auto_ocr,
                                     auto_translate=auto_translate, auto_reference=auto_reference, auto_ai=auto_ai)
        except (OSError, RuntimeError, MemoryError) as exc:
            import logging
            logging.getLogger(__name__).warning("截图启动失败：%s", exc)
            self._restore_capture_windows(auto_reference)
            self.hud_toast.show_toast("截图失败", "暂时无法读取屏幕画面，请稍后重试。")
            return

        self.active_overlay = overlay
        overlay_ref = weakref.ref(overlay)

        def closing():
            closed = overlay_ref()
            if closed is not None and closed is self.active_overlay and not self._capture_transition_pending:
                self._capture_transition_pending = True
                QTimer.singleShot(0, lambda: self._finish_capture_overlay(closed, auto_reference))

        overlay.captureClosed.connect(closing)
        # 落点只属于这次框选，取消、启动失败或重复触发都不能影响下一次截图。
        overlay.captureCompleted.connect(partial(self._on_capture_completed, reference_target=reference_target))
        overlay.show()
        overlay.activateWindow()

    def _finish_capture_overlay(self, overlay, auto_reference: bool) -> None:
        if self.active_overlay is not overlay:
            return
        try:
            self.active_overlay = None
            self._restore_capture_windows(auto_reference)
        finally:
            self._capture_transition_pending = False

    def _restore_capture_windows(self, auto_reference: bool) -> None:
        self._restore_dock_if_needed()
        self._restore_results_after_capture()
        self.search.restore_after_capture()
        if auto_reference:
            self._restore_reference_after_capture()

    def _show_capture_result(self, dialog, global_rect: QRect) -> None:
        set_dialog_anchor(dialog, global_rect)
        dialog._lumipin_capture_result = True
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _on_capture_completed(self, qimg: QImage, global_rect: QRect, annotations: list, action: str,
                              *, reference_target=None) -> None:
        if qimg.isNull():
            self._restore_dock_if_needed()
            self._restore_results_after_capture()
            return
        if action != "long_shot":
            self._restore_dock_if_needed()
            self._restore_results_after_capture()

        if action == "ai":
            from screenshot_ai_dialog import ScreenshotAIDialog
            dlg = ScreenshotAIDialog(qimg, self.config, self.dock)
            self._show_capture_result(dlg, global_rect)
            return

        if action == "pin":
            pin = self.create_pin_window(qimg, global_rect.topLeft(), annotations=annotations)
            # 恢复历史时保留截图当时的标注和遮挡，当前贴图仍可继续编辑。
            history_image = pin.render_flattened_qimage() if annotations else qimg
            pin.history_path = self._queue_capture_history(history_image, global_rect)
            return

        history_path = self._queue_capture_history(qimg, global_rect)

        if action == "reference":
            self.add_to_reference(qimg, destination=reference_target)
            return

        if action == "ocr":
            dlg = OcrResultDialog("", qimg, self.dock, config=self.config,
                                 history_path=history_path, auto_start=True,
                                 on_pin_image=lambda image: self.create_pin_window(image, global_rect.topLeft()))
            self._show_capture_result(dlg, global_rect)
            return

        if action == "translate":
            from pro_features import TranslateDialog
            dlg = TranslateDialog(qimg, "", on_pin_image=lambda image: self.create_pin_window(image, global_rect.topLeft()),
                                  parent=self.dock, config=self.config, history_path=history_path)
            self._show_capture_result(dlg, global_rect)
            return

        if action == "copy":
            QApplication.clipboard().setImage(qimg)
            self.hud_toast.show_toast(
                "LumiPin (流光贴) · 截图已复制到剪贴板",
                f"尺寸 {qimg.width()} × {qimg.height()} px（按 F2 可直接贴在屏幕上）",
                icon_name="check",
                badge_color="#30D158",
                duration_ms=2000,
            )
        elif action == "save":
            self.search.save_image(qimg, "保存截图",
                lambda path: self.config.history_store.update(history_path, saved_path=path))
        elif action == "long_shot":
            self._capture_transition_pending = True
            try:
                if self.active_overlay is not None:
                    self.active_overlay.hide()
                QApplication.processEvents()
                dlg = LongShotDialog(global_rect, qimg, None)
                dlg.finishedLongShot.connect(
                    lambda stitched_img, final_act: self._on_long_shot_finished(stitched_img, global_rect.topLeft(), final_act)
                )
                dlg.exec_()
            finally:
                self._restore_dock_if_needed()
                self._capture_transition_pending = False

    def _on_long_shot_finished(self, stitched_qimg: QImage, pos: QPoint, final_action: str) -> None:
        if stitched_qimg.isNull():
            return
        history_path = self._queue_capture_history(stitched_qimg, QRect(pos, stitched_qimg.size()))
        if final_action == "pin":
            pin = self.create_pin_window(stitched_qimg, pos)
            pin.history_path = history_path
        elif final_action == "copy":
            QApplication.clipboard().setImage(stitched_qimg)
            self.hud_toast.show_toast(
                "LumiPin (流光贴) · 长截图已复制到剪贴板",
                f"尺寸 {stitched_qimg.width()} × {stitched_qimg.height()} px（按 F2 可直接贴在屏幕上）",
                icon_name="check",
                badge_color="#30D158",
                duration_ms=2000,
            )
        elif final_action == "save":
            self.search.save_image(stitched_qimg, "保存长截图",
                lambda path: self.config.history_store.update(history_path, saved_path=path))

    def _queue_capture_history(self, image: QImage, rect: QRect) -> str:
        return self.config.save_history_record(
            image, rect.getRect(), background=True, on_changed=getattr(self, "_history_changed", None)
        )

    def create_pin_window(
        self,
        qimg: QImage,
        pos: QPoint,
        annotations: Optional[list] = None,
        *, initial_scale=1.0,
    ) -> PinWindow:
        pin = PinWindow(qimg, pos, self.config, annotations=annotations, initial_scale=initial_scale)
        self._register_pin(pin)
        return pin

    def _register_pin(self, pin: PinWindow) -> None:
        pin.reference_handler = self.add_to_reference
        pin.create_pin_handler = self.create_pin_window
        pin.save_handler = lambda image, callback: self.search.save_image(image, "保存贴图", callback)
        pin.save_as_handler = lambda image, callback: self.search.save_image(image, "贴图另存为", callback)
        pin.closed.connect(self._on_pin_closed)
        self.pin_windows.append(pin)

    def show_reference_board(self):
        if self.reference_board is None:
            from reference_board import ReferenceBoard
            self.reference_board = ReferenceBoard(self.config.base_dir / 'Reference' / 'last-session.lumiref', config=self.config)
            self.reference_board.captureRequested.connect(self.capture_to_reference)
        self.reference_board.ensure_loaded()
        if self.reference_board.isMinimized():
            self.reference_board.restore_from_taskbar()
        else:
            self.reference_board.show()
        self.reference_board.raise_()
        self.reference_board.activateWindow()
        return self.reference_board

    def add_to_reference(self, image, *, destination=None):
        board = self.show_reference_board()
        try:
            board.add_image_async(image, destination=destination)
        except Exception as exc:
            board.status.setText(str(exc))

    def capture_to_reference(self, destination=None):
        self.start_capture_with_delay(delay_ms=120, auto_reference=True, reference_target=destination)

    def _restore_reference_after_capture(self, *args):
        if not getattr(self, '_quitting', False):
            board = getattr(self, 'reference_board', None)
            if board is None or not board.isVisible():
                self.show_reference_board()

    def _on_pin_closed(self, pin_obj: PinWindow) -> None:
        if pin_obj in self.pin_windows:
            self.pin_windows.remove(pin_obj)

    def pin_from_clipboard(self) -> None:
        """
        对应 F2 / Ctrl+2 剪贴板贴图：
        自动识别剪贴板中的【图像】、【#HEX 颜色代码】或【多行文字】并生成对应的置顶贴图窗！
        """
        cursor = QCursor.pos()
        pos = cursor - QPoint(S(60), S(40))
        try:
            available = MAX_PENDING_BYTES - getattr(self, '_pin_pending_bytes', 0)
            source = clipboard_pin_input(QApplication.clipboard(), available)
            if source is not None:
                if source.text:
                    self._register_pin(PinWindow.create_from_text(source.text, pos, self.config))
                elif source.files or source.png or (getattr(self, '_pin_jobs', None) and self._pin_jobs.busy):
                    if source.queued_bytes > available:
                        raise ValueError("待处理图片已达内存上限，请稍后再试")
                    self._queue_pin_image(source, cursor)
                else:
                    self.create_pin_window(source.image, pos)
                return
        except (ValueError, RuntimeError) as exc:
            self.hud_toast.show_toast("无法贴图", str(exc))
            return

        # 若剪贴板为空，优先尝试恢复最近一次历史截图贴图；若历史也为空，则生成友好的提示贴图卡片
        if not self.restore_last_history_pin(notify_failure=False):
            tip_text = "LumiPin (流光贴) 贴图已就绪\n当前剪贴板暂无内容，您可以：\n1. 按 F1 框选截图后点击「贴图」\n2. 复制任意图片、文字或 #2563EB 色号后按 F2 贴到桌面"
            pin = PinWindow.create_from_text(tip_text, pos, self.config)
            self._register_pin(pin)

    def present_pin_images(self, images, cursor):
        pos = cursor - QPoint(S(60), S(40))
        if not images[0][0]:
            self.create_pin_window(images[0][1], pos)
            return
        area = get_monitor_rect_at(cursor.x(), cursor.y(), work_area=True)
        placements = file_pin_layout(images, pos, area)
        for (path, image), (point, scale) in zip(images, placements):
            pin = self.create_pin_window(image, point, initial_scale=scale)
            pin.source_path = path
            pin.history_path = path

    def _queue_pin_image(self, source, cursor):
        # 每次 F2 保留按下时的图片与落点，连续贴图按顺序交付。
        if getattr(self, '_pin_jobs', None) is None:
            from serial_jobs import SerialJobs
            self._pin_jobs = SerialJobs(name="LumiPinImages")
            self._pin_pending_bytes = 0
        size = source.queued_bytes
        self._pin_pending_bytes += size

        def ready(images):
            self.present_pin_images(images, cursor)
            self._pin_pending_bytes -= size

        def failed(message):
            self._pin_pending_bytes -= size
            self.hud_toast.show_toast("无法贴图", message)

        self._pin_jobs.submit(source.load_images, ready, failed)

    def pin_from_file(self, filepath: str) -> bool:
        # 截图历史可能还在编码。待写的路径和内存快照可以先用于贴图。
        path = os.path.abspath(filepath)
        pending = self.config.history_store.pending_image(path)
        qimg = pending if pending is not None else QImage(path)
        if qimg.isNull():
            return False
        pin = self.create_pin_window(qimg, self._pin_anchor_near_cursor())
        pin.history_path = path
        if pending is None:
            pin.source_path = path
        return True

    @staticmethod
    def _pin_anchor_near_cursor() -> QPoint:
        cursor = QCursor.pos()
        area = get_monitor_rect_at(cursor.x(), cursor.y(), work_area=True)
        if area.isEmpty():
            return cursor
        return QPoint(area.left() + min(S(220), area.width() // 4),
                      area.top() + min(S(160), area.height() // 4))

    def restore_last_history_pin(self, *, notify_failure=True) -> bool:
        records = self.config.list_history_records(include_pending=True)
        for latest in records:
            img_path = latest["image_path"]
            pending = latest.get("_image")
            qimg = pending if pending is not None else QImage(img_path)
            if qimg.isNull():
                continue
            position = None
            rect = latest.get("rect")
            if isinstance(rect, (list, tuple)) and len(rect) >= 2:
                try:
                    point = QPoint(int(rect[0]), int(rect[1]))
                except (OverflowError, ValueError, TypeError):
                    pass
                else:
                    if get_monitor_rect_at(point.x(), point.y(), work_area=True).contains(point):
                        position = point
            pin = self.create_pin_window(qimg, position if position is not None else self._pin_anchor_near_cursor())
            pin.history_path = img_path
            if pending is None:
                pin.source_path = img_path
            return True
        if notify_failure:
            self.hud_toast.show_toast("没有可恢复的截图", "可在截图历史中查看其他记录。")
        return False

    def clear_all_mouse_through(self) -> None:
        for pin in self.pin_windows:
            if pin.is_mouse_through:
                pin.set_mouse_through(False)

    def close_all_pins(self) -> None:
        if getattr(self, 'actions', None) is not None:
            self.actions.cancel_pending_pin()
        if getattr(self, '_pin_jobs', None) is not None:
            self._pin_jobs.close()
            self._pin_jobs = None
            self._pin_pending_bytes = 0
        for pin in list(self.pin_windows):
            pin.close_pin()

    def _configure_ocr_worker(self) -> None:
        """把 OCR.IdleSeconds（识字进程空闲多久后回收）同步给 OCR 工作进程；失败只记日志，不影响主程序。"""
        try:
            import ocr_worker
            ocr_worker.configure(self.config)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("同步 OCR 空闲回收时间失败", exc_info=True)

    def _on_settings_saved(self) -> None:
        set_theme_mode(self.config.get("System.ThemeMode", "system"))
        self._last_effective_dark = is_dark_mode()
        self.register_all_hotkeys()
        self.dock.setStyleSheet(get_adaptive_tooltip_qss())
        self.dock.update()
        if hasattr(self, "hud_toast"):
            self.hud_toast.update()
        if bool(self.config.get("System.ShowFloatingDock", True)):
            self.dock.show()
        else:
            self._should_restore_dock = False
            self.dock.hide()
        self._rebuild_tray_menu()
        self.search.apply_settings()
        self.actions.apply_settings()
        self._configure_ocr_worker()

    def request_autostart(self, enabled: bool, *, from_settings: bool = False) -> None:
        """在后台线程把开机启动项同步为 enabled，界面线程不等待注册表写入。

        启动时调用只在失败时提示；从首选项保存时（from_settings）成功也提示一次。
        """
        enabled = bool(enabled)
        if from_settings:
            self._autostart_notify_success = True
        if self.autostart_applier.submit(enabled):
            return
        # 启动项本来就是目标状态，不需要写注册表。
        if from_settings:
            self._on_autostart_applied(enabled, None)

    def _on_autostart_applied(self, enabled: bool, error) -> None:
        """启动项登记结束（已回到界面线程）：失败时提示，并把配置改回实际状态。"""
        import logging
        log = logging.getLogger(__name__)
        if self.autostart_applier.busy:
            return  # 期间又提交了新的目标状态，以最后一次的结果为准
        notify_success = self._autostart_notify_success
        self._autostart_notify_success = False
        quitting = getattr(self, "_quitting", False)
        if error is None:
            log.info("开机自动启动已%s", "开启" if enabled else "关闭")
            if notify_success and not quitting:
                if enabled:
                    self.hud_toast.show_toast("已开启开机自动启动", "下次登录 Windows 时会自动运行 LumiPin")
                else:
                    self.hud_toast.show_toast("已关闭开机自动启动", "下次登录 Windows 时不再自动运行")
            return
        print(f"[AutoStart] {error}")
        # 同时写入 lumipin.log：打包版没有控制台，同事反馈问题时可以据此确认原因。
        log.warning("开机自启%s失败：%r", "登记" if enabled else "取消", error)
        try:
            actual = startup_manager.is_enabled()
        except OSError:
            actual = False
        # 配置跟随实际状态：之后的启动不再反复写入（也不会每次都被安全软件拦一遍），
        # 用户把 LumiPin 加入信任区后可以在首选项里重新开启。
        self.config.set("System.AutoStart", actual, auto_save=True)
        if quitting:
            return
        blocked = startup_manager.is_blocked_by_security_software(error)
        if enabled:
            title = "开机自动启动未生效"
            hint = ("可能被安全软件拦截，已先关闭此项；加入信任区后可在首选项里重新开启。" if blocked
                    else "已先关闭此项，可在首选项设置中重新开启。")
        else:
            title = "关闭开机自动启动未生效"
            hint = "可能被安全软件拦截，可在首选项里再试一次。" if blocked else "可在首选项设置中再试一次。"
        self.hud_toast.show_toast(title, hint, icon_name="close", badge_color="#FF9F0A", duration_ms=4500)

    def open_settings(self, search_page=False, action_page=False) -> None:
        dlg = ConfigurationWindow(
            self.config,
            on_saved_callback=self._on_settings_saved,
            parent=self.dock,
            apply_autostart=lambda enabled: self.request_autostart(enabled, from_settings=True),
            desktop_sort_settings=self._desktop_sort,
        )
        dlg.stack.setCurrentIndex(3) if search_page else None
        dlg.stack.setCurrentIndex(4) if action_page else None
        dlg.exec_()

    def show_about(self) -> None:
        dark = is_dark_mode()
        body_fg = "#EBEBF5" if dark else "#1D1D1F"
        dlg = DarkHudDialog(self.dock, radius=14.0)
        dlg.setWindowTitle("关于 LumiPin (流光贴)")
        pad = dlg._shadow_pad
        dlg.setFixedWidth(S(480) + pad * 2)
        dlg.setStyleSheet(
            f"""
            QDialog {{
                background: transparent;
                font-family: "{Theme.FONT_UI}";
            }}
            QLabel#aboutBody {{
                color: {body_fg};
                font-family: "{Theme.FONT_UI}";
                font-size: {FS(12)}px;
                background: transparent;
            }}
            """
        )
        vbox = QVBoxLayout(dlg)
        vbox.setContentsMargins(pad + S(24), pad + S(20), pad + S(24), pad + S(18))
        vbox.setSpacing(S(14))

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        brand_w = SettingsBrandWidget(f"LumiPin · 流光贴 (v{APP_VERSION})", "截图 · 贴图 · 搜索", dlg)
        header_row.addWidget(brand_w, 1)
        close_btn = RecorderVectorButton("", dlg, icon_name="close", radius=7.0)
        close_btn.setFixedSize(S(28), S(28))
        close_btn.clicked.connect(dlg.accept)
        header_row.addWidget(close_btn, 0, Qt.AlignTop)
        vbox.addLayout(header_row)

        card = VectorCardFrame(dlg, radius=10.0)
        card_vbox = QVBoxLayout(card)
        card_vbox.setContentsMargins(S(16), S(14), S(16), S(14))
        body_lbl = QLabel(
            "把截图、参考图片和常用文件放在顺手的位置。"
            "<p><b>跨屏截图</b><br>窗口吸附、自由框选、取色与滚动长截图</p>"
            "<p><b>桌面贴图</b><br>缩放、透明度、二次标注与鼠标穿透</p>"
            "<p><b>统一搜索</b><br>查找文件、截图历史和常用动作</p>"
            "<p><b>识字与翻译</b><br>离线 OCR、图文翻译、表格、公式和条码识别</p>"
            "<p><b>屏幕录制</b><br>视频与 GIF 导出，支持键鼠记录和摄像头画中画</p>",
            card,
        )
        body_lbl.setObjectName("aboutBody")
        body_lbl.setWordWrap(True)
        card_vbox.addWidget(body_lbl)
        vbox.addWidget(card)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        ok_btn = RecorderVectorButton("我知道了", dlg, primary=True, icon_name="check")
        ok_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(ok_btn)
        vbox.addLayout(btn_row)

        dlg.exec_()

    def quit_app(self, *, restart: bool = False, update=None) -> None:
        if getattr(self, '_quit_pending', False):
            return

        def restart_block_reason():
            if self._capture_in_progress():
                return "截图尚未结束，请完成或取消截图后再重启。"
            if any(pin.is_editing_mark for pin in self.pin_windows):
                return "贴图正在标注，请保留需要的内容，按空格结束标注后再重启。"
            if update is not None and self.pin_windows:
                return "请先保存并关闭桌面贴图，再点击重启并更新。"
            # 截图、选中文字和画布打开的问答窗口有不同的父窗口，统一检查各自的工作状态。
            if QApplication.instance() is not None:
                from screenshot_ai_dialog import ScreenshotAIDialog
                for window in QApplication.topLevelWidgets():
                    if update is not None and isinstance(window, ScreenshotAIDialog) and window.isVisible():
                        return "请先保留需要的 AI 回答并关闭问答窗口，再重启更新。"
                    check = getattr(window, 'restart_block_reason', None)
                    if check and window.isVisible():
                        reason = check()
                        if reason:
                            return reason
            return ""

        def ready_windows():
            recorders = ScreenRecorderDialog.open_workspaces()
            for recorder in recorders:
                reason = recorder.quit_block_reason()
                if reason:
                    self.hud_toast.show_toast("录屏工作台仍在使用", reason, duration_ms=4500)
                    return None
            if restart:
                reason = restart_block_reason()
                if reason:
                    self.hud_toast.show_toast("暂未重新启动", reason, duration_ms=4500)
                    return None
            return recorders

        if not self.actions.prepare_quit() or ready_windows() is None:
            return
        board = getattr(self, 'reference_board', None)

        def after_image_saves():
            self._quit_pending = False
            self.quit_app(restart=restart, update=update)

        def finish():
            # 写入画布恢复副本时用户仍能开始新的截图、编辑或录制。
            recorders = ready_windows()
            if recorders is None:
                return
            if self.search.defer_quit_for_saves(after_image_saves):
                self._quit_pending = True
                self.hud_toast.show_toast("正在保存图片", "保存完成后将重新启动" if restart else "保存完成后将退出",
                                          duration_ms=3000)
                return
            restart_command = None
            if update is not None:
                try:
                    update.launch()
                except (OSError, ValueError) as exc:
                    self.hud_toast.show_toast("未能启动更新", str(exc), duration_ms=4500)
                    return
            elif restart:
                try:
                    restart_command = startup_manager.launch_arguments()
                except OSError as exc:
                    self.hud_toast.show_toast("无法重新启动", str(exc), duration_ms=4500)
                    return
            self._restart_command = restart_command
            self._quitting = True
            for recorder in recorders:
                recorder.done(QDialog.Rejected)
            self.actions.close()
            self.search.close()
            if hasattr(self, "_theme_watch_timer") and self._theme_watch_timer.isActive():
                self._theme_watch_timer.stop()
            if hasattr(self, "hud_toast"):
                self.hud_toast.hide()
            if hasattr(self, "_ipc_retry_timer"):
                self._ipc_retry_timer.stop()
            if hasattr(self, "ipc_server") and self.ipc_server.isListening():
                self.ipc_server.close()
            self.shortcut_mgr.unregister_all()
            self.app.removeNativeEventFilter(self.shortcut_mgr)
            self.close_all_pins()
            if board is not None:
                board.hide()
            self.tray.hide()
            self.app.quit()

        if board is None:
            finish()
            return
        self._quit_pending = True
        def saved():
            self._quit_pending = False
            # 保存期间可能又启动了动作，仍遵守正在执行任务的退出保护。
            if self.actions.prepare_quit():
                finish()
        def failed(message):
            self._quit_pending = False
            self.hud_toast.show_toast("参考画布保存失败", message, duration_ms=4500)
        board.flush_session(saved, failed)


def _schedule_stale_recording_cleanup(delay_ms: int = 5000) -> None:
    """启动稳定后在后台线程清理异常退出遗留的录屏临时目录。

    延迟执行、不阻塞界面；只处理长时间未修改且未被占用的 LumiPin-record-* 目录，
    清理失败只记日志，不影响程序运行。
    """
    import logging
    import threading

    def run() -> None:
        try:
            from app_updates import cleanup_finished
            cleanup_finished()
        except Exception:
            logging.getLogger(__name__).warning("清理旧升级程序失败", exc_info=True)
        try:
            from recording_encoded import cleanup_stale_temp_dirs
            removed = cleanup_stale_temp_dirs()
            if removed:
                logging.getLogger(__name__).info("已清理 %d 个遗留的录屏临时目录", removed)
        except Exception:
            logging.getLogger(__name__).warning("清理遗留录屏临时目录失败", exc_info=True)

    def start() -> None:
        threading.Thread(target=run, name="LumiRecordTempCleanup", daemon=True).start()

    QTimer.singleShot(int(delay_ms), start)


def main() -> None:
    install_global_excepthook()
    if "--selftest" not in sys.argv:
        _configure_file_logging()
    # 绑定独立 Windows AppUserModelID，避免任务栏与系统将进程识别为通用 python.exe
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LumiPin.Desktop.Capture.2.5")
    except Exception:
        pass
    # 启用 Per-Monitor DPI 感知并禁用 Qt 内部坐标二次缩放，保证跨显示器物理像素 1:1 严丝合缝
    enable_dpi_awareness()
    QApplication.setAttribute(Qt.AA_DisableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)
    from ocr_worker import shutdown as shutdown_ocr_worker
    app.aboutToQuit.connect(shutdown_ocr_worker)
    from photoshop_worker import shutdown as shutdown_photoshop_worker
    app.aboutToQuit.connect(shutdown_photoshop_worker)
    app.setApplicationName("LumiPin (流光贴)")
    app.setApplicationDisplayName("LumiPin (流光贴)")
    app.setOrganizationName("LumiPin")
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(create_lumipin_app_icon())
    # 统一全局字体与公共控件样式（修复部分标题回退为宋体、下拉框/滚动条原生样式突兀等问题）
    apply_app_theme(app)

    # 全局鼠标 / 键盘钩子放到独立的轻量进程，主界面忙碌时也不会拖慢系统输入；
    # 设置 LUMIPIN_INPROC_HOOKS=1 可回到进程内模式。必须在创建控制器（各钩子启动）之前调用。
    import input_hook_client
    input_hook_client.enable_out_of_process()

    controller = LumiPinController(app, listen_for_commands="--selftest" not in sys.argv)

    # 仅正常运行时同步，导入模块、测试和 --selftest 不修改系统启动项。
    if "--selftest" not in sys.argv:
        # 在后台线程登记，界面线程直接进入事件循环；旧配置缺少此项时默认开启。
        # 失败时由通知胶囊提示，并把配置改回实际状态（见 _on_autostart_applied）。
        controller.request_autostart(bool(controller.config.get("System.AutoStart", True)))
        controller.updates.start()
        # 升级程序会观察新版启动后的前 8 秒，等它退出后再清理，关闭自动检查也能回收空间。
        _schedule_stale_recording_cleanup(20000 if app_paths.is_frozen() else 5000)

    # 若通过 Quicker / 命令行冷启动并附带了动作指令，在事件循环启动后立即执行该动作
    init_cmd = _parse_cli_command(sys.argv)
    if init_cmd:
        QTimer.singleShot(60, lambda: controller.execute_command(init_cmd))

    # 支持命令行快速自检与 UI 排版度量审计模式 (--selftest)
    if "--selftest" in sys.argv:
        vrect = get_virtual_desktop_rect()
        print(f"[SelfTest] 虚拟桌面总区域: ({vrect.x()}, {vrect.y()}, {vrect.width()}x{vrect.height()})")

        t0 = time.perf_counter()
        controller.detector.snapshot_all_win_rect()
        t_snap = (time.perf_counter() - t0) * 1000.0
        print(f"[SelfTest] UiRegionDetector 顶层窗口快照耗时: {t_snap:.2f} ms (探测到 {len(controller.detector.regions)} 个区域)")

        t0 = time.perf_counter()
        full_img = grab_screen_rect(vrect.x(), vrect.y(), vrect.width(), vrect.height())
        t_grab = (time.perf_counter() - t0) * 1000.0
        print(f"[SelfTest] Win32 GDI 全虚拟桌面抓取耗时: {t_grab:.2f} ms ({full_img.width()}x{full_img.height()} px)")

        # 验证深色 (dark) 与浅色 (light) 两种主题下 FloatingLauncherDock、MacVectorMenu、ConfigurationWindow 与 HudToastWidget 的 100% 纯矢量渲染
        saved_mode = controller.config.get("System.ThemeMode", "system")
        for test_mode in ("dark", "light"):
            set_theme_mode(test_mode)
            controller._poll_system_theme()
            _ = controller.dock.grab()
            controller.dock._toggle_collapse()
            _ = controller.dock.grab()
            controller.dock._toggle_collapse()
            controller.tray_menu.adjustSize()
            _ = controller.tray_menu.grab()
            controller.hud_toast.show_toast(
                "LumiPin (流光贴) · 截图已复制到剪贴板",
                "尺寸 1920 × 1080 px（按 F2 可直接贴在屏幕上）",
                duration_ms=500,
            )
            _ = controller.hud_toast.grab()
            controller.hud_toast.hide()
            cfg_dlg = ConfigurationWindow(controller.config, None)
            for page_i in range(3):
                cfg_dlg.stack.setCurrentIndex(page_i)
                _ = cfg_dlg.grab()
            cfg_dlg.close()
        set_theme_mode(saved_mode)
        controller._poll_system_theme()
        print(f"[SelfTest] FloatingLauncherDock / MacVectorMenu / ConfigurationWindow / HudToastWidget 黑白双主题自适应渲染校验通过: {controller.dock.width()}x{controller.dock.height()} px (0 异常)")

        test_ov = CaptureOverlay(full_img, vrect, controller.detector, controller.config)
        # 分别验证深色/浅色双主题下自动窗口吸附态（放大镜+顶部胶囊栏）与手动选区态（尺寸角标+底部标注栏）的完整 paintEvent
        t0 = time.perf_counter()
        for test_mode in ("dark", "light"):
            set_theme_mode(test_mode)
            test_ov.actions_bar.apply_theme()
            test_ov.palette_bar.apply_theme()
            _ = test_ov.grab(QRect(0, 0, 800, 600))
            test_ov.state = CaptureOverlay.STATE_LOCKED
            test_ov.selection_rect = QRect(100, 100, 500, 360)
            for tool_key in ("rect", "arrow", "mosaic_brush", "watermark"):
                test_ov._on_tool_selected(tool_key)
                _ = test_ov.actions_bar.grab()
                _ = test_ov.palette_bar.grab()
                for btn in (
                    test_ov.palette_bar.mode_btn,
                    test_ov.palette_bar.sub_shape_btn,
                ):
                    if btn.isVisible() and btn.text():
                        txt_w = btn.fontMetrics().horizontalAdvance(btn.text())
                        assert btn.width() >= txt_w + S(16), f"SubPillBtn 宽度不足: {btn.text()} ({btn.width()} < {txt_w + S(16)})"
            _ = test_ov.grab(QRect(0, 0, 800, 600))
        set_theme_mode(saved_mode)
        t_ov_paint = (time.perf_counter() - t0) * 1000.0 / 4.0
        print(f"[SelfTest] CaptureOverlay + ActionsBar + ColorPalette 黑白双主题渲染与防截断校验通过: {t_ov_paint:.2f} ms")
        test_ov.close()

        hist_sub = controller.tray_history_menu
        hist_sub.aboutToShow.emit()
        hist_sub.adjustSize()
        _ = hist_sub.grab()
        hist_sub.close()

        ocr_dlg = OcrResultDialog("LumiPin 界面自检文本\n第二行测试", full_img.copy(0, 0, 320, 180))
        _ = ocr_dlg.grab()
        ocr_dlg.close()

        ls_dlg = LongShotDialog(QRect(100, 100, 320, 240), full_img.copy(0, 0, 320, 240))
        _ = ls_dlg.grab()
        ls_dlg.close()
        print("[SelfTest] OcrResultDialog / LongShotDialog 面板渲染校验通过 (0 异常)")

        # 测试色卡贴图、文本贴图与剪贴板贴图的完整 paintEvent
        test_pin = PinWindow.create_from_text("#2563eb", QPoint(vrect.x() + 300, vrect.y() + 200), controller.config)
        t0 = time.perf_counter()
        _ = test_pin.grab()
        test_pin.toggle_mark_edit_mode()
        _ = test_pin.grab()
        test_pin.toggle_mark_edit_mode()
        test_pin.toggle_grayscale()
        _ = test_pin.grab()
        test_pin.toggle_grayscale()
        t_pin_paint = (time.perf_counter() - t0) * 1000.0
        print(f"[SelfTest] PinWindow.paintEvent + 灰度图切换 + 贴图二次标注模式校验通过: {t_pin_paint:.2f} ms (0 异常)")
        test_pin.close_pin()

        # 验证图像识别与录制功能 引擎与全部子窗口无边框 Apple HUD 渲染（含黑白双主题）
        from pro_features import (
            AiEngineConfigDialog,
            BarcodeDialog,
            LatexFormulaDialog,
            RecognitionEngine,
            SmartEraseEngine,
            SavePreviewDialog,
            ScreenRecorderDialog,
            TableRecognizeDialog,
            TranslateDialog,
        )

        sample_crop = full_img.copy(0, 0, 360, 220)
        erased = SmartEraseEngine.erase_rect_region(sample_crop, QRect(20, 20, 120, 40))
        assert not erased.isNull(), "SmartEraseEngine 智能擦除返回空图像"
        auto_word_rc = RecognitionEngine.detect_word_rect_at(sample_crop, QPoint(80, 60))
        assert auto_word_rc.width() > 0 and auto_word_rc.height() > 0, "右键自动框选文字范围失败"

        trans_en2zh = RecognitionEngine.translate_text("Fast screenshot and desktop pin tool", "auto")
        trans_zh2en = RecognitionEngine.translate_text("智能图像与文本翻译功能已就绪", "auto")
        print(f"[SelfTest] AI 翻译自检 (英→中): {trans_en2zh}")
        print(f"[SelfTest] AI 翻译自检 (中→英): {trans_zh2en}")

        from video_merge_dialog import VideoMergeDialog
        for test_mode in ("dark", "light"):
            set_theme_mode(test_mode)
            merge_dlg = VideoMergeDialog(controller.config)
            sub_dialogs = (
                OcrResultDialog("LumiPin 界面自检文本\n第二行测试", sample_crop),
                LongShotDialog(QRect(100, 100, 320, 240), sample_crop),
                AiEngineConfigDialog(),
                TranslateDialog(sample_crop, "Hello LumiPin Pro\nFast Screenshot and Pin"),
                TableRecognizeDialog(sample_crop, "功能\t快捷键\t状态\n图像翻译\tCtrl+Q\t已就绪\n表格识别\tShift+Q\t已就绪"),
                LatexFormulaDialog(sample_crop, r"E = mc^2 + \int_{0}^{\infty} e^{-x^2} dx"),
                BarcodeDialog(sample_crop, "LumiPin barcode test"),
                SavePreviewDialog(sample_crop),
                ScreenRecorderDialog(QRect(100, 100, 360, 220)),
                merge_dlg,
            )
            for dlg in sub_dialogs:
                assert bool(dlg.windowFlags() & Qt.FramelessWindowHint), f"{type(dlg).__name__} 必须为无边框 Apple HUD 窗口"
                _ = dlg.grab()
                dlg.close()
            merge_dlg._probe_task.close()
            merge_dlg.job.close()
            merge_dlg.deleteLater()
        set_theme_mode(saved_mode)
        print("[SelfTest] 全部子窗口 (OCR/翻译/表格/公式/条码/导出/长截图/录制/AI配置) 无边框 Apple HUD 与黑白双主题自检通过 (0 异常)")

        controller.pin_from_clipboard()
        print(f"[SelfTest] pin_from_clipboard 贴图动作触发成功: 当前活动贴图数 = {len(controller.pin_windows)}")
        controller.close_all_pins()

        QTimer.singleShot(150, controller.quit_app)

    exit_code = app.exec_()
    # 退出或重启前写完本轮已确认的截图。
    controller.config.history_store.close()
    # 事件循环一结束就释放单实例互斥量：退出时个别后台线程（例如被安全软件挂起的注册表写入）
    # 可能让进程多停留几十秒，这期间重新打开或重新启动都应正常启动新实例。
    _release_instance_mutex()
    # 先结束事件循环、释放 IPC 和热键，再启动新实例，避免被旧实例拦截。
    restart_command = getattr(controller, "_restart_command", None)
    if restart_command:
        started, _ = QProcess.startDetached(restart_command[0], restart_command[1:], _APP_DIR)
        if not started:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(None, "重新启动失败", "LumiPin 已退出，但未能重新启动。请通过桌面快捷方式打开。")
            exit_code = 1
    sys.exit(exit_code)


if __name__ == "__main__":
    if _UPDATE_PROBE:
        # 升级器已替换程序文件，先验证 Qt 和主模块，禁止调用 IPC、安装钩子或写入个人配置。
        from update_ui import UpdateManager
        if not app_paths.is_frozen() or sys.argv[2] != APP_VERSION:
            sys.exit(2)
        probe = QApplication([])
        apply_app_theme(probe)
        sys.exit(0)
    main()

