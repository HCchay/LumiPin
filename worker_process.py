"""受 Windows Job 管理的私有工作进程；OCR 与 Photoshop 分别持有独立实例。"""
import logging
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import traceback

import app_paths

LOG_LIMIT = 1024 * 1024
_logger = logging.getLogger("lumipin.worker")
_log_locks = {}
_log_locks_guard = threading.Lock()


def _shared_lock(path):
    """同一日志文件在进程内共用一把锁，避免多个工作进程同时轮换。"""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _log_locks_guard:
        return _log_locks.setdefault(key, threading.Lock())


class BoundedLog:
    """有大小上限的追加日志：超限时轮换为 .1，只保留一份旧日志；任何失败都不抛出。"""

    def __init__(self, path, limit=LOG_LIMIT):
        self.path = Path(path)
        self.limit = max(1, int(limit))
        self._lock = _shared_lock(self.path)

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        data = bytes(data[:self.limit])
        if not data:
            return True
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    size = self.path.stat().st_size
                except FileNotFoundError:
                    size = 0
                if size + len(data) > self.limit:
                    try:
                        os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                    except FileNotFoundError:
                        pass
                    except OSError:
                        return False  # 轮换失败时宁可丢弃本条，也不让日志无限增长。
                with open(self.path, "ab") as stream:
                    stream.write(data)
                return True
            except Exception:
                return False

    def note(self, text):
        return self.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")


class WorkerProcess:
    def __init__(self, command, prefix="lumipin-ocr-", log_path=None, log_limit=LOG_LIMIT):
        self._close_lock = threading.RLock()
        self._kill_lock = threading.Lock()
        self._closed = False
        self._stderr_thread = None
        self.log = BoundedLog(log_path, log_limit) if log_path else None
        # 句柄偶发占用时不让清理失败打断回收流程；残留目录由系统临时目录兜底。
        self.directory = tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
        self.job = None
        self.thread = None
        self.ready = False
        self.proc = None
        env = dict(os.environ, OPENBLAS_NUM_THREADS="1", PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", TMP=self.directory.name,
                   TEMP=self.directory.name, TMPDIR=self.directory.name)
        try:
            # 挂起创建并先加入专属 Job；WinRT 的 PowerShell 后代也随 OCR 一起回收。
            # 有日志路径时 stderr 写入限长日志，便于排查模型加载或 COM 异常；否则仍丢弃。
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE if self.log else subprocess.DEVNULL,
                                         bufsize=0, env=env,
                                         cwd=str(Path(__file__).parent),
                                         startupinfo=app_paths.child_startupinfo(),
                                         creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            if self.log is not None:
                self._stderr_thread = threading.Thread(
                    target=self._pump_stderr, args=(self.proc.stderr, self.proc.pid, log_limit),
                    daemon=True, name=f"{prefix}stderr")
                self._stderr_thread.start()
            from spine_export import _WindowsJob  # 只复用已有进程树容器，不执行 Spine 动作。
            self.job = _WindowsJob(self.proc)
        except BaseException:
            self.close()
            raise

    def _pump_stderr(self, stream, pid, limit):
        """持续读空 stderr：单个进程最多记录 limit 字节，超出后继续读但丢弃，保证管道不会写满。"""
        announced = truncated = False
        written = 0
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if not announced:
                    announced = True
                    self.log.note(f"--- pid={pid} stderr ---")
                if truncated:
                    continue
                part = chunk[:limit - written]
                self.log.write(part)
                written += len(part)
                if written >= limit:
                    truncated = True
                    self.log.note(f"--- pid={pid} 输出过多，后续内容已省略 ---")
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _record(self, message, error=False):
        text = f"{message}\n{traceback.format_exc()}" if error else message
        if self.log is not None:
            self.log.note(text)
        else:
            _logger.warning(text)

    def kill(self):
        """立即结束整棵进程树：不等待、不抛异常、可重复调用。"""
        with self._kill_lock:
            job, self.job = self.job, None
        if job is not None:
            try:
                job.close()  # Job 设置了 KILL_ON_JOB_CLOSE，关闭句柄即回收全部后代。
            except Exception:
                self._record("关闭工作进程 Job 失败", error=True)
        proc = self.proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                self._record("结束工作进程失败", error=True)

    def close(self, timeout=3):
        """回收进程、线程、管道与临时目录；每一步单独兜底，永不抛异常，可重复调用。"""
        with self._close_lock:  # 并发调用者等首个调用完成，返回时进程与目录都已回收。
            if self._closed:
                return
            self.kill()
            proc = self.proc
            if proc is not None:
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self._record(f"工作进程 {proc.pid} 在 {timeout} 秒内未退出")
                except Exception:
                    self._record("等待工作进程退出失败", error=True)
            current = threading.current_thread()
            for thread in (self.thread, self._stderr_thread):
                if thread is not None and thread is not current:
                    try:
                        thread.join(timeout=1)
                    except Exception:
                        self._record("等待工作进程读写线程失败", error=True)
            if proc is not None:
                for pipe in (proc.stdin, proc.stdout):
                    if pipe:
                        try:
                            pipe.close()
                        except Exception:
                            self._record("关闭工作进程管道失败", error=True)
            try:
                self.directory.cleanup()
            except Exception:
                self._record("清理工作进程临时目录失败", error=True)
            self._closed = True
