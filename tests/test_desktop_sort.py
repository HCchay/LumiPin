"""模拟 schtasks 的输出，测试不会访问或修改真实任务。"""

from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import desktop_sort as sort


PROGRAM = r"C:\工具\DeskSort.exe"
TASK = r"\testuser-DesktopLayout-Minute"
EXEC = f'<Exec><Command>"{PROGRAM}"</Command><Arguments>--scan</Arguments></Exec>'


def result(stdout=b"", code=0, stderr=b""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def task(state=None, actions=EXEC, encoding="utf-16"):
    # 本机启用时省略 Settings/Enabled，输出可能为声明 UTF-16 的本机编码文本。
    enabled = "" if state is None else f"<Enabled>{state}</Enabled>"
    xml = ('<?xml version="1.0" encoding="UTF-16"?>\r\r\n'
           '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
           '<RegistrationInfo><Description>桌面归类</Description></RegistrationInfo>'
           '<Triggers><TimeTrigger><Enabled>false</Enabled></TimeTrigger></Triggers>'
           f'<Settings>{enabled}</Settings><Actions>{actions}</Actions></Task>')
    return result(xml.encode(encoding))


class DesktopSortTests(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(sort.subprocess, "run"))
        self.enterContext(patch.object(sort.os, "getlogin", return_value="testuser"))
        self.isfile = self.enterContext(patch.object(Path, "is_file", autospec=True, return_value=True))

    def test_reads_task_state_not_trigger_with_bom_native_and_utf8(self):
        with patch.object(sort.locale, "getencoding", return_value="cp936", create=True):
            for encoding in ("utf-16", "utf-16-le", "cp936", "utf-8-sig"):
                with self.subTest(encoding=encoding):
                    self.run.return_value = task(encoding=encoding)
                    self.assertTrue(sort.is_enabled())
                    self.run.return_value = task("false", encoding=encoding)
                    self.assertFalse(sort.is_enabled())
        self.isfile.assert_not_called()

    def test_legacy_python_uses_windows_code_page(self):
        with patch.object(sort.locale, "getencoding", None, create=True):
            self.run.return_value = task("false", encoding="cp936")
            self.assertFalse(sort.is_enabled())

    def test_enable_and_disable_query_change_verify_only(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.run.reset_mock()
                self.isfile.reset_mock()
                self.run.side_effect = [task("false" if enabled else None), result(),
                                        task(None if enabled else "false")]
                self.assertIsNone(sort.set_enabled(enabled))
                change = "/Enable" if enabled else "/Disable"
                query = ["/Query", "/TN", TASK, "/XML"]
                self.assertEqual([c.args[0][1:] for c in self.run.call_args_list],
                                 [query, ["/Change", "/TN", TASK, change], query])
                for call in self.run.call_args_list:
                    exe = Path(call.args[0][0])
                    self.assertTrue(exe.is_absolute())
                    self.assertEqual(exe.name.lower(), "schtasks.exe")
                    self.assertFalse(call.kwargs.get("shell"))
                    self.assertEqual(call.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
                    self.assertGreater(call.kwargs["timeout"], 0)
                if enabled:
                    self.isfile.assert_called_once_with(Path(PROGRAM))
                else:
                    self.isfile.assert_not_called()

    def test_same_state_only_queries(self):
        for enabled in (True, False):
            self.run.reset_mock()
            self.run.return_value = task(str(enabled).lower())
            sort.set_enabled(enabled)
            self.run.assert_called_once()
            self.assertEqual(self.run.call_args.args[0][1], "/Query")

    def test_absent_task_is_never_created(self):
        self.run.return_value = result(code=1, stderr="错误: 系统找不到指定的文件。".encode("utf-16"))
        with self.assertRaisesRegex(sort.DesktopSortError, "^未配置桌面归类任务$"):
            sort.set_enabled(True)
        self.run.assert_called_once()

    def test_unknown_actions_never_changed(self):
        for actions in ("", EXEC + EXEC, EXEC + "<ComHandler/>", EXEC.replace("--scan", "--scan --reset"),
                        EXEC.replace(PROGRAM, r"C:\工具\OtherDeskSort.exe"),
                        EXEC.replace(PROGRAM, "DeskSort.exe"),
                        EXEC.replace(PROGRAM, r"\\host\share\DeskSort.exe")):
            with self.subTest(actions=actions):
                self.run.reset_mock()
                self.run.return_value = task("false", actions)
                with self.assertRaisesRegex(sort.DesktopSortError, "执行操作不匹配"):
                    sort.set_enabled(True)
                self.run.assert_called_once()
        self.isfile.assert_not_called()

    def test_missing_program_blocks_enable_only(self):
        self.isfile.return_value = False
        self.run.return_value = task("false")
        with self.assertRaisesRegex(sort.DesktopSortError, "DeskSort.exe"):
            sort.set_enabled(True)
        self.run.assert_called_once()

    def test_malformed_xml_or_unrecognized_state_is_not_overwritten(self):
        for response in (result(b"<Task"), task("invalid")):
            self.run.reset_mock()
            self.run.return_value = response
            with self.assertRaises(sort.DesktopSortError):
                sort.set_enabled(False)
            self.run.assert_called_once()

    def test_failed_change_and_readback_mismatch_raise(self):
        self.run.side_effect = [task(), result(code=1, stderr=b"Access is denied.")]
        with self.assertRaisesRegex(sort.DesktopSortError, "权限"):
            sort.set_enabled(False)
        self.run.side_effect = [task(), result(), task()]
        with self.assertRaisesRegex(sort.DesktopSortError, "未生效"):
            sort.set_enabled(False)

    def test_launch_failure_and_timeout_are_ui_errors(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("schtasks", 5)):
            self.run.side_effect = error
            with self.assertRaises(sort.DesktopSortError):
                sort.is_enabled()
