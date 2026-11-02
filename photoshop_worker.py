"""一次一进程的 Photoshop 调用：分阶段时限，不重试有副作用的操作。"""
import atexit
import math
import os
from pathlib import Path
import queue
import sys
import threading
import time
import uuid

from ocr_protocol import encode_json, read_json, write_frame, MAX_HEADER_BYTES
from task_control import TaskCancelled, check_cancelled
from worker_process import WorkerProcess

VERSION = 1
UNCERTAIN = 'Photoshop 执行状态未确认；请先到 Photoshop 检查结果，避免重复操作。停止等待不代表 Photoshop 已停止执行。'
ACTIONS = ('clear_guides', 'export_png', 'place_psd')


class PhotoshopWorker:
    def __init__(self, startup_timeout=15, execution_timeout=60, selection_timeout=600, command=None):
        self.limits = {'connecting': startup_timeout, 'executing': execution_timeout, 'selecting': selection_timeout}
        if any(not math.isfinite(v) or v <= 0 for v in self.limits.values()):
            raise ValueError('Photoshop 时限必须是大于零的有限数')
        python = Path(sys.executable)
        if python.name.lower() == 'pythonw.exe':
            python = python.with_name('python.exe')
        self.command = command or [str(python), '-B', str(Path(__file__).with_name('photoshop_worker_host.py'))]
        self._request_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._child = None

    @property
    def pid(self):
        with self._state_lock:
            return self._child.proc.pid if self._child else None

    def _check(self, cancel):
        check_cancelled(cancel)
        if self._closed.is_set():
            raise TaskCancelled()

    def run(self, action, window, cancel=None):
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
            request = dict(version=VERSION, id=uuid.uuid4().hex, action=action,
                           window=dict(hwnd=int(window.hwnd), pid=int(window.pid), executable=window.executable))
            events = queue.Queue(maxsize=8)
            deadline = time.monotonic() + self.limits['connecting']
            with self._state_lock:
                self._check(cancel)
                self._child = child = WorkerProcess(self.command, prefix='lumipin-ps-')

            def exchange():
                try:
                    ready = read_json(child.proc.stdout, MAX_HEADER_BYTES)
                    if ready != {'ready': VERSION, 'pid': child.proc.pid}:
                        raise ValueError('Photoshop 握手失败')
                    write_frame(child.proc.stdin, encode_json(request))
                    # 最多两次阶段通知和一个结果，防止异常进程无限刷新时限。
                    for _ in range(3):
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
                    raise TimeoutError(f'Photoshop {self.limits[phase]:g} 秒未完成当前步骤。' + UNCERTAIN)
                try:
                    kind, message = events.get(timeout=.03)
                except queue.Empty:
                    continue
                self._check(cancel)
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'Photoshop {self.limits[phase]:g} 秒未完成当前步骤。' + UNCERTAIN)
                if kind == 'error':
                    raise RuntimeError('Photoshop 工作进程通信中断。' + UNCERTAIN) from message
                if message.get('type') == 'phase':
                    new_phase = message.get('phase')
                    allowed = ('selecting', 'executing') if phase == 'connecting' else ('executing',) if phase == 'selecting' else ()
                    if new_phase not in allowed or (new_phase == 'selecting' and action == 'clear_guides'):
                        raise RuntimeError('Photoshop 工作进程阶段异常。' + UNCERTAIN)
                    phase = new_phase
                    deadline = time.monotonic() + self.limits[phase]
                elif message.get('type') == 'result' and type(message.get('ok')) is bool and isinstance(message.get('message'), str):
                    if not message['ok']:
                        raise RuntimeError(message['message'])
                    return message['message']
                else:
                    raise RuntimeError('Photoshop 工作进程结果无效。' + UNCERTAIN)
        finally:
            try:
                with self._state_lock:
                    if self._child:
                        child, self._child = self._child, None
                        child.close()
            finally:
                self._request_lock.release()

    def close(self):
        self._closed.set()
        with self._state_lock:
            if self._child:
                child, self._child = self._child, None
                child.close()


_shared = PhotoshopWorker()


def run_photoshop_action(action, window, native, cancel):
    check_cancelled(cancel)
    if not native.valid(window) or native.foreground() != window.hwnd:
        raise ValueError('原 Photoshop 窗口已切换，请重新唤出轮盘')
    if os.environ.get('LUMIPIN_INPROC_PS_WORKER') == '1':
        # 仅故障排查时回退；进程内 COM 无法强行取消。
        from photoshop_actions import run_photoshop_action as inprocess
        return inprocess(action, window, native, cancel)
    return _shared.run(action, window, cancel)


def shutdown():
    _shared.close()


atexit.register(shutdown)
