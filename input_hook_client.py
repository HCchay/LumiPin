"""主进程侧的输入钩子桥接：拉起 / 监管 input_hook_host 子进程，把状态同步过去、把事件路由回来。

- 默认不启用；只有 main() 调用 enable_out_of_process() 后，各钩子使用方才会改走独立进程。
  测试与 --selftest 之外的导入场景保持原有进程内钩子，行为不变。
- 设置环境变量 LUMIPIN_INPROC_HOOKS=1 可强制回到进程内模式（回退开关）。
- 子进程 60 秒内异常重启超过 3 次时，自动切换回进程内模式并提示用户。
"""
import atexit
import collections
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from multiprocessing.connection import Client

import app_paths

log = logging.getLogger("lumipin.input_hook")

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
HOST_SCRIPT = os.path.join(_APP_DIR, "input_hook_host.py")
DEFAULT_LOG = str(app_paths.data_dir() / "input_hook.log")

CONNECT_TIMEOUT = 8.0      # 子进程启动并建立管道的最长等待
SILENCE_TIMEOUT = 6.0      # 超过该时长收不到任何消息（含心跳）即视为子进程卡死
RESTART_WINDOW = 60.0
RESTART_LIMIT = 3

_enabled = False
_bridge = None
_lock = threading.Lock()


def enable_out_of_process():
    """启用独立钩子进程；返回是否启用。"""
    global _enabled
    if os.environ.get("LUMIPIN_INPROC_HOOKS") == "1" or sys.platform != "win32":
        return False
    # 打包版没有 .py 宿主脚本，由 LumiPin.exe --host input_hook 启动，不检查脚本文件。
    if not app_paths.is_frozen() and not os.path.exists(HOST_SCRIPT):
        return False
    _enabled = True
    atexit.register(shutdown)
    return True


def shared_bridge():
    """未启用时返回 None，使用方据此走原来的进程内钩子。"""
    global _bridge
    if not _enabled:
        return None
    with _lock:
        if _bridge is None:
            _bridge = InputHookBridge()
        return _bridge


def shutdown():
    bridge = _bridge
    if bridge is not None:
        bridge.close()


def _append_log(text, path=DEFAULT_LOG):
    """主进程侧的少量关键日志与子进程写同一个文件，方便对照排查。"""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [main {os.getpid()}] {text}\n")
    except OSError:
        pass


class InputHookBridge:
    def __init__(self, main_pid=None, host_script=HOST_SCRIPT, log_path=DEFAULT_LOG, python=None):
        self.main_pid = main_pid or os.getpid()
        self.host_script = host_script
        self.log_path = log_path
        self.python = python or sys.executable
        self.consumers = {}
        self.lock = threading.RLock()
        self.closed = False
        self.fallen_back = False
        self.thread = None
        self.proc = None
        self.conn = None
        self.restarts = collections.deque()
        self.stats = {}
        self.connected = threading.Event()
        self._pending_state = None
        self._last_sent = None
        self._wake = threading.Event()
        self._reinstalls_seen = 0

    # ------------------------------------------------------------------ 使用方注册
    def attach(self, kind, consumer):
        """kind 为 panel / keyboard / explorer；已回退或已关闭时返回 False，调用方改走进程内。"""
        with self.lock:
            if self.closed or self.fallen_back:
                return False
            self.consumers[kind] = consumer
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._supervise, daemon=True, name="LumiInputHookBridge")
                self.thread.start()
        self.push_state()
        return True

    def detach(self, kind, consumer):
        with self.lock:
            if self.consumers.get(kind) is consumer:
                del self.consumers[kind]
            empty = not self.consumers
        if empty:
            self._stop_child()
        else:
            self.push_state()

    def close(self):
        with self.lock:
            self.closed = True
            self.consumers.clear()
        self._stop_child()

    # ------------------------------------------------------------------ 状态同步
    def build_state(self):
        with self.lock:
            consumers = dict(self.consumers)
        state = {"main_pid": self.main_pid}
        panel = consumers.get("panel")
        if panel is not None:
            settings = panel.settings or {}
            state["panel"] = {
                "enabled": bool(panel.enabled),
                "panel_visible": bool(panel.panel_visible),
                # 系统把滚轮发给焦点窗口时，落在这个窗口（轮盘）上的滚轮由钩子转交；0 表示不转交。
                "wheel_target": int(getattr(panel, "wheel_target", 0) or 0),
                "settings": {
                    "mouse_button": settings.get("mouse_button"),
                    "right_drag": bool(settings.get("right_drag")),
                    "drag_distance": settings.get("drag_distance", 24),
                    "drag_exclude": tuple(settings.get("drag_exclude", ()) or ()),
                },
            }
        keyboard = consumers.get("keyboard")
        if keyboard is not None:
            state["keyboard"] = {"enabled": bool(keyboard.enabled), "ctrl_g": bool(keyboard.on_ctrl_g)}
        explorer = consumers.get("explorer")
        if explorer is not None:
            state["explorer"] = {"enabled": bool(explorer.enabled), "middle_enabled": bool(explorer.middle_enabled)}
        return state

    def push_state(self):
        """只有状态真正变化时才发送；重复的界面状态通知也不会产生额外管道流量。"""
        state = self.build_state()
        with self.lock:
            if state == self._last_sent:
                return
            self._last_sent = state
            self._pending_state = state
        self._wake.set()

    # ------------------------------------------------------------------ 子进程监管
    def _supervise(self):
        while True:
            with self.lock:
                if self.closed or not self.consumers:
                    return
            started = time.monotonic()
            try:
                self._run_once()
            except Exception as exc:
                with self.lock:
                    expected = self.closed or not self.consumers
                if not expected:  # 正常关闭时管道断开属于预期，不记为异常。
                    log.warning("输入钩子进程异常：%s", exc)
                    _append_log(f"输入钩子进程异常：{exc!r}", self.log_path)
            finally:
                self._cleanup_child()
            with self.lock:
                if self.closed or not self.consumers:
                    return
            now = time.monotonic()
            self.restarts.append(now)
            while self.restarts and now - self.restarts[0] > RESTART_WINDOW:
                self.restarts.popleft()
            if len(self.restarts) > RESTART_LIMIT:
                self._fallback()
                return
            # 刚连上就断的情况稍等再拉起，避免空转。
            time.sleep(0.5 if now - started > 5 else 1.0)

    def _spawn(self):
        address = rf"\\.\pipe\lumipin-input-{os.getpid()}-{secrets.token_hex(6)}"
        authkey = secrets.token_bytes(32)
        env = dict(os.environ)
        env["LUMIPIN_HOOK_KEY"] = authkey.hex()
        env["PYTHONIOENCODING"] = "utf-8"
        if app_paths.is_frozen():
            # 打包版没有独立的 python.exe 与 .py 宿主脚本，由主程序带参数启动，见 main.py 的 --host 分派。
            command = [sys.executable, "--host", "input_hook"]
        else:
            command = [self.python, self.host_script]
        args = command + ["--parent", str(os.getpid()), "--address", address, "--log", self.log_path]
        self.proc = subprocess.Popen(args, env=env, cwd=os.path.dirname(self.host_script),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=0x08000000,
                                     startupinfo=app_paths.child_startupinfo())
        return address, authkey

    def _connect(self, address, authkey):
        deadline = time.monotonic() + CONNECT_TIMEOUT
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"钩子进程启动后立即退出，返回码 {self.proc.returncode}")
            try:
                return Client(address, family="AF_PIPE", authkey=authkey)
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() > deadline:
                    raise TimeoutError("等待钩子进程管道超时")
                time.sleep(0.05)

    def _run_once(self):
        address, authkey = self._spawn()
        conn = self._connect(address, authkey)
        with self.lock:
            self.conn = conn
            # 新连接一律重发完整状态。
            self._last_sent = None
        stop = threading.Event()
        sender = threading.Thread(target=self._sender, args=(conn, stop), daemon=True, name="LumiInputHookSender")
        sender.start()
        self.push_state()
        last_message = time.monotonic()
        try:
            while True:
                with self.lock:
                    if self.closed or not self.consumers:
                        return
                if stop.is_set():
                    raise ConnectionError("发送管道已断开")
                if conn.poll(1.0):
                    message = conn.recv()
                    last_message = time.monotonic()
                    self._handle(message)
                elif time.monotonic() - last_message > SILENCE_TIMEOUT:
                    raise TimeoutError("钩子进程长时间无响应")
                if self.proc.poll() is not None:
                    raise RuntimeError(f"钩子进程已退出，返回码 {self.proc.returncode}")
        finally:
            stop.set()
            self._wake.set()
            self.connected.clear()

    def _sender(self, conn, stop):
        while not stop.is_set():
            self._wake.wait(2.0)
            self._wake.clear()
            if stop.is_set():
                return
            with self.lock:
                state, self._pending_state = self._pending_state, None
            try:
                conn.send(("state", state) if state is not None else ("ping",))
            except (OSError, EOFError, ValueError):
                stop.set()
                return

    def _stop_child(self):
        with self.lock:
            conn, proc = self.conn, self.proc
        if conn is not None:
            try:
                conn.send(("quit",))
            except (OSError, EOFError, ValueError):
                pass
        if proc is not None:
            try:
                proc.wait(1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
            except OSError:
                pass

    def _cleanup_child(self):
        with self.lock:
            conn, proc = self.conn, self.proc
            self.conn = self.proc = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(2)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def _fallback(self):
        """多次异常后回到进程内钩子，保证功能可用。"""
        with self.lock:
            self.fallen_back = True
            consumers = dict(self.consumers)
            self.consumers.clear()
        _append_log("输入钩子进程多次异常，已切换回进程内模式", self.log_path)
        for consumer in consumers.values():
            consumer._bridge = None
            try:
                consumer._start_inproc()
            except Exception:
                log.exception("切换回进程内钩子失败")
        panel = consumers.get("panel")
        if panel is not None:
            panel.failed("输入钩子进程多次异常，已切换回进程内模式")

    # ------------------------------------------------------------------ 事件路由
    def _handle(self, message):
        if not isinstance(message, tuple) or not message:
            return
        kind = message[0]
        with self.lock:
            consumers = dict(self.consumers)
        if kind == "heartbeat":
            self.stats = message[1]
            reinstalls = int(self.stats.get("reinstalls", 0))
            if reinstalls > self._reinstalls_seen:
                self._reinstalls_seen = reinstalls
                log.warning("输入钩子被系统移除后已自动重装（累计 %d 次）", reinstalls)
            return
        if kind == "hello":
            info = message[1]
            self.stats = {"hello": info}
            self._reinstalls_seen = 0
            self.connected.set()
            panel = consumers.get("panel")
            if panel is not None:
                panel.ready.set()
                if not info.get("mouse"):
                    panel.failed("鼠标入口注册失败，可先使用快捷键或工作台按钮")
            explorer = consumers.get("explorer")
            if explorer is not None and not info.get("mouse"):
                explorer.error = "鼠标钩子注册失败"
            return
        target = {"open": "panel", "release": "panel", "outside": "panel", "wheel": "panel",
                  "double_ctrl": "keyboard", "ctrl_g": "keyboard",
                  "explorer_middle": "explorer"}.get(kind)
        consumer = consumers.get(target) if target else None
        if consumer is None:
            return
        try:
            consumer._on_bridge_event(message)
        except Exception:
            log.exception("输入事件处理失败：%s", kind)
