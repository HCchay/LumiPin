"""受 Windows Job 管理的私有工作进程；OCR 与 Photoshop 分别持有独立实例。"""
import os
from pathlib import Path
import subprocess
import tempfile
import threading


class WorkerProcess:
    def __init__(self, command, prefix="lumipin-ocr-"):
        self.directory = tempfile.TemporaryDirectory(prefix=prefix)
        self.job = None
        self.thread = None
        self.ready = False
        self.proc = None
        env = dict(os.environ, OPENBLAS_NUM_THREADS="1", PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", TMP=self.directory.name,
                   TEMP=self.directory.name, TMPDIR=self.directory.name)
        try:
            # 挂起创建并先加入专属 Job；WinRT 的 PowerShell 后代也随 OCR 一起回收。
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=0, env=env,
                                         cwd=str(Path(__file__).parent),
                                         creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            from spine_export import _WindowsJob  # 只复用已有进程树容器，不执行 Spine 动作。
            self.job = _WindowsJob(self.proc)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.job:
            self.job.close()
            self.job = None
        if self.proc:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=3)
            if self.thread and self.thread is not threading.current_thread():
                self.thread.join(timeout=1)
            for pipe in (self.proc.stdin, self.proc.stdout):
                if pipe:
                    pipe.close()
        self.directory.cleanup()

