"""打包版子进程：main.py --host 分派，以及 LumiPin.exe --host 启动命令与忙碌光标设置。"""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import app_paths

ROOT = Path(__file__).resolve().parents[1]
# 只用于拼接命令，不要求真实存在。
FROZEN_EXE = str(ROOT / "dist" / "LumiPin" / "LumiPin.exe")

# 在子进程里以 __main__ 身份执行 main.py：宿主模块换成记录调用的替身，并禁止单实例 IPC 转发，
# 即使分派失效也不会把指令发给正在运行的 LumiPin（_try_send_ipc_command 只捕获 OSError）。
DRIVER = r'''
import json, msvcrt, os, runpy, socket, sys, types

calls, binary = [], []


def _no_ipc(*args, **kwargs):
    raise AssertionError("--host 不应转发给已运行的实例")


socket.create_connection = _no_ipc
_real_setmode = msvcrt.setmode


def _setmode(fd, mode):
    binary.append([fd, mode == os.O_BINARY])
    return _real_setmode(fd, mode)


msvcrt.setmode = _setmode

for module in ("input_hook_host", "ocr_worker_host", "photoshop_worker_host"):
    fake = types.ModuleType(module)

    def main(*args, _module=module):
        if os.environ.get("HOST_DRIVER_RAISE") == "1":
            raise RuntimeError("宿主异常")
        calls.append({
            "module": _module,
            "args": [list(a) for a in args],
            "qt": any(m == "PyQt5" or m.startswith("PyQt5.") for m in sys.modules),
            "onnx": "onnxruntime" in sys.modules,
        })
        return 0

    fake.main = main
    sys.modules[module] = fake

sys.argv = ["main.py", "--host"] + sys.argv[1:]
code = "no-exit"
try:
    runpy.run_path("main.py", run_name="__main__")
except SystemExit as exc:
    code = exc.code
sys.__stdout__.write(json.dumps({"code": code, "calls": calls, "binary": binary}) + "\n")
sys.__stdout__.flush()
'''


def _drive(*args, env=None):
    run_env = dict(os.environ, PYTHONIOENCODING="utf-8")
    run_env.pop("HOST_DRIVER_RAISE", None)
    run_env.update(env or {})
    done = subprocess.run([sys.executable, "-B", "-c", DRIVER, *args], cwd=str(ROOT), env=run_env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise AssertionError(f"驱动脚本没有输出结果：\nstdout={done.stdout}\nstderr={done.stderr}")
    return json.loads(lines[-1]), done.stderr


@contextlib.contextmanager
def _frozen():
    """模拟 PyInstaller 打包后的 sys.frozen / sys.executable。"""
    with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", FROZEN_EXE):
        yield FROZEN_EXE


@unittest.skipUnless(os.name == "nt", "Windows 子进程分派")
class HostDispatchTests(unittest.TestCase):
    def test_input_hook_receives_remaining_arguments_without_ipc(self):
        rest = ["--parent", "123", "--address", r"\\.\pipe\lumipin-test", "--log", "hook.log"]
        result, _ = _drive("input_hook", *rest)
        self.assertEqual(result["code"], 0)
        self.assertEqual([c["module"] for c in result["calls"]], ["input_hook_host"])
        self.assertEqual(result["calls"][0]["args"], [rest])
        self.assertFalse(result["calls"][0]["qt"])

    def test_ocr_and_photoshop_hosts_skip_qt_and_switch_stdio_to_binary(self):
        for name, module in (("ocr", "ocr_worker_host"), ("photoshop", "photoshop_worker_host")):
            with self.subTest(name=name):
                result, _ = _drive(name)
                self.assertEqual(result["code"], 0)
                self.assertEqual([c["module"] for c in result["calls"]], [module])
                call = result["calls"][0]
                self.assertEqual(call["args"], [])
                self.assertFalse(call["qt"])
                self.assertFalse(call["onnx"])
                # 打包版内嵌解释器的 0/1/2 号句柄默认是文本模式，必须全部切到二进制。
                self.assertEqual(sorted(fd for fd, ok in result["binary"] if ok), [0, 1, 2])

    def test_unknown_host_exits_with_code_2(self):
        result, stderr = _drive("bogus")
        self.assertEqual(result["code"], 2)
        self.assertEqual(result["calls"], [])
        self.assertIn("bogus", stderr)

    def test_host_exception_goes_to_stderr_with_exit_code_1(self):
        result, stderr = _drive("ocr", env={"HOST_DRIVER_RAISE": "1"})
        self.assertEqual(result["code"], 1)
        self.assertIn("RuntimeError", stderr)
        self.assertIn("宿主异常", stderr)

    def test_real_ocr_host_handshake_through_main(self):
        """源码版真实走一遍 main.py --host ocr：握手帧完整，标准输入关闭后正常退出。"""
        from ocr_protocol import MAX_HEADER_BYTES, VERSION, read_json

        code = (
            "import runpy, socket, sys\n"
            "def _no_ipc(*a, **k):\n"
            "    raise AssertionError('--host 不应转发给已运行的实例')\n"
            "socket.create_connection = _no_ipc\n"
            "sys.argv = ['main.py', '--host', 'ocr']\n"
            "runpy.run_path('main.py', run_name='__main__')\n"
        )
        env = dict(os.environ, PYTHONIOENCODING="utf-8", OPENBLAS_NUM_THREADS="1")
        proc = subprocess.Popen([sys.executable, "-B", "-c", code], cwd=str(ROOT), env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            ready = read_json(proc.stdout, MAX_HEADER_BYTES)
            self.assertEqual(ready, {"ready": VERSION, "pid": proc.pid})
            _, err = proc.communicate(timeout=60)  # 关闭标准输入，宿主读到 EOF 后返回
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()


@unittest.skipUnless(os.name == "nt", "Windows 子进程启动参数")
class ChildCommandTests(unittest.TestCase):
    def test_host_command_in_source_and_frozen_modes(self):
        script = ROOT / "ocr_worker_host.py"
        with mock.patch.object(sys, "executable", r"C:\Py\pythonw.exe"):
            self.assertEqual(app_paths.host_command("ocr", script), [r"C:\Py\python.exe", "-B", str(script)])
        with mock.patch.object(sys, "executable", r"C:\Py\python.exe"):
            self.assertEqual(app_paths.host_command("ocr", script), [r"C:\Py\python.exe", "-B", str(script)])
        with _frozen() as exe:
            self.assertEqual(app_paths.host_command("photoshop", script), [exe, "--host", "photoshop"])

    def test_child_startupinfo_turns_off_busy_cursor(self):
        info = app_paths.child_startupinfo()
        self.assertTrue(info.dwFlags & app_paths.STARTF_FORCEOFFFEEDBACK)
        self.assertIsNot(info, app_paths.child_startupinfo())  # 每次新建，调用方互不影响

    def test_ocr_and_photoshop_workers_use_host_argument_when_frozen(self):
        import ocr_worker
        import photoshop_worker

        with _frozen() as exe:
            ocr = ocr_worker.OcrWorker()
            ps = photoshop_worker.PhotoshopWorker()
        self.addCleanup(ocr.close)
        self.addCleanup(ps.close)
        self.assertEqual(ocr.command, [exe, "--host", "ocr"])
        self.assertEqual(ps.command, [exe, "--host", "photoshop"])
        # 源码版命令保持原样：解释器 -B 宿主脚本。
        source = ocr_worker.OcrWorker()
        self.addCleanup(source.close)
        self.assertEqual(source.command[1:], ["-B", str(ocr_worker.HOST_SCRIPT)])

    def test_worker_process_passes_startupinfo(self):
        import worker_process

        with mock.patch.object(worker_process.subprocess, "Popen", side_effect=OSError("stop")) as popen:
            with self.assertRaises(OSError):
                worker_process.WorkerProcess(["missing"], prefix="lumipin-test-")
        info = popen.call_args.kwargs["startupinfo"]
        self.assertTrue(info.dwFlags & app_paths.STARTF_FORCEOFFFEEDBACK)

    def test_input_hook_spawns_main_exe_when_frozen(self):
        import input_hook_client as client

        with tempfile.TemporaryDirectory() as folder, _frozen() as exe, \
                mock.patch.object(client.subprocess, "Popen") as popen:
            bridge = client.InputHookBridge(log_path=os.path.join(folder, "hook.log"))
            address, _ = bridge._spawn()
        self.assertEqual(popen.call_args.args[0],
                         [exe, "--host", "input_hook", "--parent", str(os.getpid()),
                          "--address", address, "--log", bridge.log_path])
        kwargs = popen.call_args.kwargs
        self.assertTrue(kwargs["startupinfo"].dwFlags & app_paths.STARTF_FORCEOFFFEEDBACK)
        self.assertEqual(kwargs["cwd"], os.path.dirname(client.HOST_SCRIPT))

    def test_input_hook_source_command_unchanged(self):
        import input_hook_client as client

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(client.subprocess, "Popen") as popen:
            bridge = client.InputHookBridge(log_path=os.path.join(folder, "hook.log"))
            bridge._spawn()
        args = popen.call_args.args[0]
        self.assertEqual(args[:3], [sys.executable, client.HOST_SCRIPT, "--parent"])
        self.assertTrue(popen.call_args.kwargs["startupinfo"].dwFlags & app_paths.STARTF_FORCEOFFFEEDBACK)

    def test_input_hook_enabled_without_script_only_when_frozen(self):
        import input_hook_client as client

        missing = str(ROOT / "missing_input_hook_host.py")
        env = {k: v for k, v in os.environ.items() if k != "LUMIPIN_INPROC_HOOKS"}
        for frozen, expected in ((True, True), (False, False)):
            with self.subTest(frozen=frozen):
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.object(client, "HOST_SCRIPT", missing), \
                        mock.patch.object(client, "_enabled", False), \
                        mock.patch.object(client.atexit, "register"), \
                        (_frozen() if frozen else contextlib.nullcontext()):
                    self.assertEqual(client.enable_out_of_process(), expected)


if __name__ == "__main__":
    unittest.main()
