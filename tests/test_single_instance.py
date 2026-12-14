"""单实例：启动前的互斥量检查、指令转交与提示（互斥量用测试专用名称，网络只用本机临时端口，不影响正在运行的 LumiPin）。"""
import os
import socket
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch

import main
from PyQt5.QtCore import QObject
from PyQt5.QtNetwork import QHostAddress, QTcpServer, QTcpSocket
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _test_mutex_name() -> str:
    return f"Local\\LumiPin.Test.{os.getpid()}.{uuid.uuid4().hex}"


class GateTests(unittest.TestCase):
    """_single_instance_gate 的各个分支：互斥量、转交、提示与日志都换成替身。"""

    def setUp(self):
        self.enterContext(patch.object(main, "_instance_mutex", None))
        self.acquire = self.enterContext(patch.object(main, "_acquire_instance_mutex"))
        self.forward = self.enterContext(patch.object(main, "_forward_to_running_instance", return_value=True))
        self.legacy = self.enterContext(patch.object(main, "_try_send_ipc_command", return_value=False))
        self.message = self.enterContext(patch.object(main, "_show_native_message"))
        self.log = self.enterContext(patch.object(main, "_log_startup_event"))
        self.close = self.enterContext(patch.object(main, "_close_handle"))

    def test_first_instance_keeps_mutex_and_starts(self):
        self.acquire.return_value = (101, False)
        self.assertIsNone(main._single_instance_gate(["main.py"]))
        self.assertEqual(main._instance_mutex, 101)
        self.legacy.assert_called_once_with("show-dock")
        self.forward.assert_not_called()
        self.close.assert_not_called()

    def test_old_version_without_mutex_still_receives_command(self):
        self.acquire.return_value = (101, False)
        self.legacy.return_value = True
        self.assertEqual(main._single_instance_gate(["main.py", "--capture"]), 0)
        self.legacy.assert_called_once_with("capture")
        self.close.assert_called_once_with(101)
        self.assertIsNone(main._instance_mutex)

    def test_running_instance_receives_command_and_no_second_copy_starts(self):
        self.acquire.return_value = (202, True)
        for argv, expected in ((["main.py"], "show-dock"),
                               (["main.py", "--autostart"], "autostart"),
                               (["main.py", "--capture"], "capture")):
            with self.subTest(argv=argv):
                self.forward.reset_mock()
                self.close.reset_mock()
                self.assertEqual(main._single_instance_gate(argv), 0)
                self.forward.assert_called_once_with(expected)
                self.close.assert_called_once_with(202)
        self.legacy.assert_not_called()
        self.message.assert_not_called()
        self.log.assert_not_called()
        self.assertIsNone(main._instance_mutex)

    def test_unresponsive_instance_only_prompts_for_plain_launch(self):
        self.acquire.return_value = (202, True)
        self.forward.return_value = False
        for argv, prompted in ((["main.py"], True),
                               (["main.py", "--autostart"], False),
                               (["main.py", "--capture"], False)):
            with self.subTest(argv=argv):
                self.message.reset_mock()
                self.log.reset_mock()
                # 不论是否送达都不再启动第二个实例。
                self.assertEqual(main._single_instance_gate(argv), 1)
                self.log.assert_called_once()
                self.assertEqual(self.message.called, prompted)
        self.legacy.assert_not_called()
        self.assertIsNone(main._instance_mutex)

    def test_prompt_explains_what_to_do(self):
        self.acquire.return_value = (202, True)
        self.forward.return_value = False
        main._single_instance_gate(["main.py"])
        text = self.message.call_args.args[0]
        self.assertIn("已经在运行", text)
        self.assertIn("托盘", text)
        self.assertIn("重新启动", text)

    def test_quit_without_running_instance_exits_without_starting(self):
        self.acquire.return_value = (101, False)
        for flag in ("--quit", "--exit"):
            with self.subTest(flag=flag):
                self.close.reset_mock()
                self.assertEqual(main._single_instance_gate(["main.py", flag]), 0)
                self.close.assert_called_once_with(101)
                self.assertIsNone(main._instance_mutex)

    def test_mutex_unavailable_falls_back_to_port_check(self):
        self.acquire.return_value = (None, False)
        self.assertIsNone(main._single_instance_gate(["main.py"]))
        self.legacy.assert_called_once_with("show-dock")
        self.assertIsNone(main._instance_mutex)


@unittest.skipUnless(os.name == "nt", "Windows 互斥量")
class MutexTests(unittest.TestCase):
    def test_second_acquire_sees_existing_instance_until_all_handles_close(self):
        name = _test_mutex_name()
        first, first_exists = main._acquire_instance_mutex(name)
        self.assertTrue(first)
        self.assertFalse(first_exists)
        second, second_exists = main._acquire_instance_mutex(name)
        self.assertTrue(second_exists)
        main._close_handle(second)
        main._close_handle(first)
        third, third_exists = main._acquire_instance_mutex(name)
        self.addCleanup(main._close_handle, third)
        self.assertTrue(third)
        self.assertFalse(third_exists)

    def test_release_is_idempotent_and_frees_the_name(self):
        name = _test_mutex_name()
        handle, _ = main._acquire_instance_mutex(name)
        with patch.object(main, "_instance_mutex", handle):
            main._release_instance_mutex()
            self.assertIsNone(main._instance_mutex)
            main._release_instance_mutex()
        fresh, exists = main._acquire_instance_mutex(name)
        self.addCleanup(main._close_handle, fresh)
        self.assertFalse(exists)

    def test_access_denied_counts_as_running_instance(self):
        # 管理员身份运行的实例创建的互斥量，普通权限 CreateMutexW 返回空句柄并报“拒绝访问”。
        fake = Mock()
        fake.CreateMutexW.return_value = None
        for error, expected in ((main._ERROR_ACCESS_DENIED, (None, True)), (87, (None, False))):
            with self.subTest(error=error), patch("ctypes.WinDLL", return_value=fake), \
                    patch("ctypes.get_last_error", return_value=error):
                self.assertEqual(main._acquire_instance_mutex(_test_mutex_name()), expected)


class _Listener(threading.Thread):
    """本机临时端口：记录收到的每条指令；可以延迟开始监听，也可以不回复确认。"""

    def __init__(self, port: int, *, delay: float = 0.0, reply: bytes = b"OK\n"):
        super().__init__(name="LumiTestListener", daemon=True)
        self.port, self.delay, self.reply = port, delay, reply
        self.received = []
        self.ready = threading.Event()
        self.stop = threading.Event()

    def payloads(self) -> list:
        """收到的非空指令。

        转交方连接超时后放弃的那次尝试，可能仍会在系统里完成握手，监听方因此多收到一个空连接；
        LumiPin 的 _read_ipc_socket 收到空内容会直接忽略，不算一次指令。
        """
        return [data for data in self.received if data]

    def run(self):
        time.sleep(self.delay)
        with socket.socket() as server:
            server.bind(("127.0.0.1", self.port))
            server.listen()
            server.settimeout(0.05)
            self.ready.set()
            while not self.stop.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                with conn:
                    conn.settimeout(3)
                    data = b""
                    try:
                        while not data.endswith(b"\n"):
                            chunk = conn.recv(64)
                            if not chunk:
                                break
                            data += chunk
                        self.received.append(data)
                        if self.reply:
                            conn.sendall(self.reply)
                        else:
                            conn.recv(64)  # 不回复，等对方超时后断开
                    except OSError:
                        pass


class ForwardTests(unittest.TestCase):
    def listener(self, **kwargs) -> _Listener:
        listener = _Listener(_free_port(), **kwargs)
        listener.start()
        self.addCleanup(listener.join, 5)
        self.addCleanup(listener.stop.set)
        return listener

    def test_waits_for_instance_that_is_still_starting(self):
        listener = self.listener(delay=0.8)
        ok = main._forward_to_running_instance("capture", port=listener.port, connect_window=10,
                                               ack_timeout=5, retry_interval=0.05)
        self.assertTrue(ok)
        self.assertEqual(listener.payloads(), [b"capture\n"])

    def test_sends_only_once_when_no_confirmation_arrives(self):
        listener = self.listener(reply=b"")
        self.assertTrue(listener.ready.wait(5))
        started = time.monotonic()
        ok = main._forward_to_running_instance("", port=listener.port, connect_window=10,
                                               ack_timeout=0.5, retry_interval=0.05)
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - started, 5)
        time.sleep(0.3)  # 如果客户端重发，第二条会在这段时间里被记录下来
        self.assertEqual(listener.payloads(), [b"show-dock\n"])

    def test_gives_up_when_nothing_listens(self):
        port = _free_port()
        started = time.monotonic()
        ok = main._forward_to_running_instance("show-dock", port=port, connect_window=0.3,
                                               ack_timeout=0.5, retry_interval=0.05)
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - started, 4)


class CommandListenerTests(unittest.TestCase):
    @staticmethod
    def wait_until(predicate):
        deadline = time.monotonic() + 4
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)

    def test_resumes_forwarding_after_a_temporary_port_conflict(self):
        occupied = QTcpServer()
        self.assertTrue(occupied.listen(QHostAddress.LocalHost, 0))
        self.addCleanup(occupied.close)
        port = occupied.serverPort()
        controller = main.LumiPinController.__new__(main.LumiPinController)
        controller.dock = QObject()
        controller.execute_command = Mock()
        with patch.object(main, "LUMIPIN_IPC_PORT", port):
            with self.assertLogs(main.__name__, level="WARNING"):
                controller._init_command_listener(True)
            self.addCleanup(controller.ipc_server.close)
            self.addCleanup(controller._ipc_retry_timer.stop)
            self.assertFalse(controller.ipc_server.isListening())
            self.assertTrue(controller._ipc_retry_timer.isActive())
            occupied.close()
            self.wait_until(controller.ipc_server.isListening)
            self.assertTrue(controller.ipc_server.isListening())
            self.assertFalse(controller._ipc_retry_timer.isActive())

        client = QTcpSocket()
        self.addCleanup(client.abort)
        client.connected.connect(lambda: client.write(b"search\n"))
        client.connectToHost(QHostAddress.LocalHost, port)
        self.wait_until(lambda: client.bytesAvailable() > 0)
        self.assertEqual(bytes(client.readAll()), b"OK\n")
        controller.execute_command.assert_called_once_with("search")


class StartupLogTests(unittest.TestCase):
    def test_event_is_appended_to_data_dir_log(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "数据 目录")
            with patch.dict(os.environ, {"LUMIPIN_DATA_DIR": target}):
                main._log_startup_event("指令 'capture' 未送达")
                main._log_startup_event("第二条")
            with open(os.path.join(target, "lumipin.log"), encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn(" WARNING lumipin.single_instance [MainThread] ", lines[0])
        self.assertTrue(lines[0].endswith("指令 'capture' 未送达"))
        self.assertTrue(lines[1].endswith("第二条"))


if __name__ == "__main__":
    unittest.main()
