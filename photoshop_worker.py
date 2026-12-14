"""一次一进程的 Photoshop 调用：分阶段时限，不重试有副作用的操作。"""
import atexit
import math
import os
from pathlib import Path
import queue
import threading
import time
import uuid

import app_paths
from ocr_protocol import encode_json, read_json, write_frame, MAX_HEADER_BYTES
# 协议常量放在独立模块，host 不必导入本文件；这里继续导出 VERSION / UNCERTAIN / ACTIONS 兼容既有导入。
from photoshop_protocol import (
    VERSION, UNCERTAIN, ACTIONS, PROBE, BUSY_MESSAGE, TEMPORARY_PREFIX, temporary_name,
)
from task_control import TaskCancelled, check_cancelled
from worker_process import WorkerProcess

# 与 main.py 的 error.log 同目录；单文件上限 1 MiB，另保留一份 .1 旧日志。
LOG_PATH = app_paths.data_dir() / 'photoshop_worker.log'
# 导出与置入可能处理大文档并包含文件选择框，允许 selecting 阶段且执行阶段放宽到 180 秒；其余动作仍为 60 秒。
HEAVY_ACTIONS = ('export_png', 'place_psd', 'place_files')
DIALOG_ACTIONS = HEAVY_ACTIONS + ('rename_layers',)
# 执行状态未确认后，按这些间隔（秒）复查残留的 PNG 临时文件，累计约 16 分钟。
CLEANUP_DELAYS = (10, 20, 30, 60, 120, 240, 480)
# 临时文件的大小和修改时间至少保持这么久不变，才视为 Photoshop 已写完。
QUIET_SECONDS = 5.0
CLOSE_WAIT_SECONDS = 0.2


def _is_temporary(path):
    name = path.name
    if not (name.startswith(TEMPORARY_PREFIX) and name.endswith('.png')):
        return False
    try:
        return temporary_name(name[len(TEMPORARY_PREFIX):-4]) == name
    except ValueError:
        return False


class PhotoshopWorker:
    def __init__(self, startup_timeout=15, execution_timeout=60, selection_timeout=600, command=None,
                 heavy_execution_timeout=180, probe_timeout=4, log_path=None,
                 cleanup_delays=CLEANUP_DELAYS, quiet_seconds=QUIET_SECONDS):
        self.limits = {'connecting': startup_timeout, 'executing': execution_timeout, 'selecting': selection_timeout}
        self.heavy_execution_timeout = heavy_execution_timeout
        self.probe_timeout = probe_timeout
        if any(not math.isfinite(v) or v <= 0
               for v in (*self.limits.values(), heavy_execution_timeout, probe_timeout)):
            raise ValueError('Photoshop 时限必须是大于零的有限数')
        # 源码版为 python.exe -B 宿主脚本；打包版为 LumiPin.exe --host photoshop。
        self.command = command or app_paths.host_command(
            'photoshop', Path(__file__).with_name('photoshop_worker_host.py'))
        self.log_path = log_path
        self.cleanup_delays = tuple(cleanup_delays)
        self.quiet_seconds = quiet_seconds
        self._request_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._child = None
        self._unconfirmed = False
        self._temporaries = {}  # 待清理的临时文件 → 上次观察到的 (大小, 修改时间)
        self._cleanup_timers = set()

    @property
    def pid(self):
        with self._state_lock:
            return self._child.proc.pid if self._child else None

    @property
    def unconfirmed(self):
        """上一次动作是否处于“执行状态未确认”；为 True 时下一次写操作会先做只读探测。"""
        with self._state_lock:
            return self._unconfirmed

    def _check(self, cancel):
        check_cancelled(cancel)
        if self._closed.is_set():
            raise TaskCancelled()

    def _execution_limit(self, action):
        if action == PROBE:
            return self.probe_timeout
        if action in HEAVY_ACTIONS:
            return self.heavy_execution_timeout
        return self.limits['executing']

    def run(self, action, window, cancel=None, *, sources=()):
        if action not in ACTIONS:
            raise ValueError('未注册的 Photoshop 动作')
        if window.executable != 'photoshop.exe' or not window.hwnd or not window.pid:
            raise ValueError('原 Photoshop 窗口无效，请重新唤出轮盘')
        self._check(cancel)
        # 不排队：前一次可能仍在 Photoshop 内执行，不能积压写操作。
        if not self._request_lock.acquire(blocking=False):
            raise RuntimeError('上一次 Photoshop 动作仍在处理，请稍后检查结果')
        try:
            self._check(cancel)
            if self.unconfirmed:
                self._confirm(window, cancel)
            if action == 'place_files':
                from photoshop_protocol import validate_place_sources
                return self._session(action, window, cancel, sources=validate_place_sources(sources))
            return self._session(action, window, cancel)
        finally:
            self._request_lock.release()

    def _confirm(self, window, cancel):
        """上次结果未确认：先只读探测 Photoshop 能否响应，成功才继续；绝不自动重放上一次动作。"""
        try:
            self._session(PROBE, window, cancel)
        except TaskCancelled:
            raise
        except Exception as exc:
            raise RuntimeError(BUSY_MESSAGE) from exc
        with self._state_lock:
            self._unconfirmed = False
        self._sweep_temporaries()  # Photoshop 已能响应，上次残留的临时文件通常已写完，可立即清理。

    def _session(self, action, window, cancel, *, sources=()):
        request = dict(version=VERSION, id=uuid.uuid4().hex, action=action,
                       window=dict(hwnd=int(window.hwnd), pid=int(window.pid), executable=window.executable))
        if action == 'place_files':
            request['sources'] = list(sources)
        expected = None
        if action == 'export_png':
            request['temporary'] = uuid.uuid4().hex
            expected = temporary_name(request['temporary'])
        limits = dict(self.limits, executing=self._execution_limit(action))
        events = queue.Queue(maxsize=8)
        deadline = time.monotonic() + limits['connecting']
        with self._state_lock:
            self._check(cancel)
            self._child = child = WorkerProcess(self.command, prefix='lumipin-ps-', log_path=self.log_path)
        definite = False
        temporary = None
        try:
            def exchange():
                try:
                    ready = read_json(child.proc.stdout, MAX_HEADER_BYTES)
                    if ready != {'ready': VERSION, 'pid': child.proc.pid}:
                        raise ValueError('Photoshop 握手失败')
                    write_frame(child.proc.stdin, encode_json(request))
                    # 最多两次阶段通知、一次临时文件通知和一个结果，防止异常进程无限刷新时限。
                    for _ in range(4):
                        result = read_json(child.proc.stdout, MAX_HEADER_BYTES)
                        if not isinstance(result, dict) or result.get('id') != request['id']:
                            raise ValueError('Photoshop 请求编号不匹配')
                        events.put_nowait(('message', result))
                        if result.get('type') == 'result':
                            return
                    raise ValueError('Photoshop 阶段通知过多')
                except Exception as exc:
                    events.put_nowait(('error', exc))

            child.thread = threading.Thread(target=exchange, daemon=True, name='LumiPsPipe')
            child.thread.start()
            phase = 'connecting'
            while True:
                self._check(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'Photoshop {limits[phase]:g} 秒未完成当前步骤。' + UNCERTAIN)
                try:
                    kind, message = events.get(timeout=.03)
                except queue.Empty:
                    continue
                self._check(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'Photoshop {limits[phase]:g} 秒未完成当前步骤。' + UNCERTAIN)
                if kind == 'error':
                    raise RuntimeError('Photoshop 工作进程通信中断。' + UNCERTAIN) from message
                if message.get('type') == 'phase':
                    new_phase = message.get('phase')
                    allowed = ('selecting', 'executing') if phase == 'connecting' else ('executing',) if phase == 'selecting' else ()
                    if new_phase not in allowed or (new_phase == 'selecting' and action not in DIALOG_ACTIONS):
                        raise RuntimeError('Photoshop 工作进程阶段异常。' + UNCERTAIN)
                    phase = new_phase
                    deadline = time.monotonic() + limits[phase]
                elif message.get('type') == 'temporary':
                    path = message.get('path')
                    if (expected is None or temporary is not None or phase != 'selecting'
                            or not isinstance(path, str) or not Path(path).is_absolute()
                            or Path(path).name != expected):
                        raise RuntimeError('Photoshop 工作进程消息异常。' + UNCERTAIN)
                    temporary = Path(path)
                elif message.get('type') == 'result' and type(message.get('ok')) is bool and isinstance(message.get('message'), str):
                    uncertain = message.get('uncertain', False)
                    if type(uncertain) is not bool or (uncertain and message['ok']):
                        raise RuntimeError('Photoshop 工作进程结果无效。' + UNCERTAIN)
                    definite = not uncertain
                    detail = message['message']
                    if not message['ok']:
                        if uncertain and not detail.endswith(UNCERTAIN):
                            detail += '。' + UNCERTAIN
                        raise RuntimeError(detail)
                    return detail
                else:
                    raise RuntimeError('Photoshop 工作进程结果无效。' + UNCERTAIN)
        except BaseException:
            if not definite:
                # 超时、取消、通信中断或结果无效：Photoshop 可能仍在执行，下次写操作前须先探测。
                self._mark_unconfirmed(temporary)
            raise
        finally:
            with self._state_lock:
                if self._child is child:
                    self._child = None
            child.close()

    def _mark_unconfirmed(self, temporary):
        with self._state_lock:
            self._unconfirmed = True
            if temporary is None or not _is_temporary(temporary) or temporary in self._temporaries:
                return
            self._temporaries[temporary] = None
        self._schedule_cleanup(temporary, 0)

    def _schedule_cleanup(self, path, index):
        if index >= len(self.cleanup_delays):
            return
        timer = threading.Timer(self.cleanup_delays[index], self._cleanup_tick, (path, index))
        timer.daemon = True
        with self._state_lock:
            if self._closed.is_set() or path not in self._temporaries:
                return
            self._cleanup_timers.add(timer)
        timer.start()

    def _cleanup_tick(self, path, index):
        with self._state_lock:
            self._cleanup_timers.discard(threading.current_thread())
            if path not in self._temporaries:
                return
        self._remove_temporary(path)
        if index + 1 >= len(self.cleanup_delays):
            with self._state_lock:
                self._temporaries.pop(path, None)  # 复查轮次用完后不再跟踪。
            return
        # 即使本轮已删除也继续复查：Photoshop 若稍后才写出文件，后续轮次还能清理。
        self._schedule_cleanup(path, index + 1)

    def _remove_temporary(self, path):
        """只删除本类登记的临时文件：大小与修改时间稳定且已安静一段时间才删；被占用或仍在写入时跳过。"""
        if not _is_temporary(path):
            return False
        try:
            stat = path.stat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        signature = (stat.st_size, stat.st_mtime_ns)
        with self._state_lock:
            if path not in self._temporaries:
                return False
            previous, self._temporaries[path] = self._temporaries[path], signature
        if previous is not None and previous != signature:
            return False  # 与上次观察相比仍在变化，说明 Photoshop 可能还在写入。
        if time.time() - stat.st_mtime < self.quiet_seconds:
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False  # 文件仍被占用，留给下一轮。
        return True

    def _sweep_temporaries(self):
        """探测确认 Photoshop 已空闲后立即清理一次；清理成功的文件不再跟踪。"""
        with self._state_lock:
            paths = list(self._temporaries)
        for path in paths:
            if self._remove_temporary(path):
                with self._state_lock:
                    self._temporaries.pop(path, None)

    def close(self):
        """拒绝后续请求并结束当前进程树；等待与清理交给后台线程，调用线程不被长时间阻塞。"""
        self._closed.set()
        with self._state_lock:
            child, self._child = self._child, None
            timers, self._cleanup_timers = self._cleanup_timers, set()
        for timer in timers:
            timer.cancel()
        if child is not None:
            child.kill()  # 关闭 Job 即结束整棵进程树，后台清理来不及完成也不会留下孤儿进程。
            reaper = threading.Thread(target=child.close, daemon=True, name='LumiPsReap')
            reaper.start()
            reaper.join(CLOSE_WAIT_SECONDS)
        # 退出前再按稳定性规则清理一次残留临时文件；仍在写入或被占用的保持原样。
        self._sweep_temporaries()


_shared = PhotoshopWorker(log_path=LOG_PATH)


def run_photoshop_action(action, window, native, cancel, *, sources=()):
    check_cancelled(cancel)
    if not native.valid(window) or (action != 'place_files' and native.foreground() != window.hwnd):
        raise ValueError('原 Photoshop 窗口已切换，请重新唤出轮盘')
    if os.environ.get('LUMIPIN_INPROC_PS_WORKER') == '1':
        # 仅故障排查时回退；进程内 COM 无法强行取消。
        from photoshop_actions import run_photoshop_action as inprocess
        return inprocess(action, window, native, cancel, sources=sources) if action == 'place_files' else inprocess(action, window, native, cancel)
    return _shared.run(action, window, cancel, sources=sources) if action == 'place_files' else _shared.run(action, window, cancel)


def shutdown():
    _shared.close()


atexit.register(shutdown)
