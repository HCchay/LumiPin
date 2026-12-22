"""离屏验证桌面图标归类的读取、保存和失败恢复，不触碰 Windows 计划任务。"""
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PyQt5.QtCore import Qt, QRect, QPoint
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

import main  # noqa: E402
from config_manager import ConfigManager  # noqa: E402
from desktop_sort import DesktopSortError  # noqa: E402
from desktop_sort_settings import DesktopSortSettings  # noqa: E402


class DesktopSortSettingsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = ConfigManager(self.enterContext(tempfile.TemporaryDirectory()))
        self.notify = Mock()
        self.service = DesktopSortSettings(notify=self.notify)
        self.read = self.enterContext(patch("desktop_sort.is_enabled", return_value=True))
        self.write = self.enterContext(patch("desktop_sort.set_enabled"))
        self.enterContext(patch("main.startup_manager.is_enabled", return_value=False))
        self.enterContext(patch("main.dialog_work_area", return_value=QRect(0, 0, 1440, 900)))

    def wait_for(self, check):
        end = time.monotonic() + 3
        while not check() and time.monotonic() < end:
            QTest.qWait(10)
        self.assertTrue(check())

    def dialog(self, wait=True):
        dlg = main.ConfigurationWindow(self.cfg, None, apply_autostart=Mock(), desktop_sort_settings=self.service)
        self.addCleanup(dlg.deleteLater)
        dlg.setAttribute(Qt.WA_DontShowOnScreen)
        dlg.show()
        if wait:
            self.wait_for(lambda: self.service._task is None)
        return dlg

    def test_off_on_roundtrip_with_background_write_and_reopen(self):
        state = [True]
        threads = []
        def change(enabled):
            threads.append(threading.get_ident())
            state[0] = enabled
        self.read.side_effect = lambda: state[0]
        self.write.side_effect = change
        for enabled in (False, True):
            dlg = self.dialog()
            self.assertEqual(dlg.chk_desktop_sort.isChecked(), not enabled)
            QTest.mouseClick(dlg.chk_desktop_sort, Qt.LeftButton)
            self.write.assert_not_called()
            save = next(b for b in dlg.findChildren(main.RecorderVectorButton) if b.text() == "完成并保存")
            QTest.mouseClick(save, Qt.LeftButton)
            self.assertEqual(dlg.result(), dlg.Accepted)
            self.wait_for(lambda: self.service._task is None)
            self.write.assert_called_once_with(enabled)
            self.write.reset_mock()
            self.assertEqual(state[0], enabled)
        self.assertNotIn(threading.get_ident(), threads)
        self.assertEqual(self.notify.call_count, 2)

    def test_cancel_and_untouched_save_do_not_write(self):
        dlg = self.dialog()
        dlg.chk_desktop_sort.click()
        dlg.reject()
        dlg.show()
        self.wait_for(lambda: self.service._task is None)
        self.assertTrue(dlg.chk_desktop_sort.isChecked())
        dlg._save_all()
        self.assertEqual(self.read.call_count, 2)
        self.write.assert_not_called()

    def test_failed_config_write_never_toggles_task(self):
        dlg = self.dialog()
        dlg.chk_desktop_sort.click()
        with patch.object(self.cfg, "save", return_value=False), patch("PyQt5.QtWidgets.QMessageBox.warning"):
            dlg._save_all()
        self.assertTrue(dlg.isVisible())
        self.write.assert_not_called()
        dlg.reject()

    def test_missing_task_disables_only_this_switch(self):
        self.read.side_effect = DesktopSortError("未配置桌面归类任务")
        dlg = self.dialog()
        self.assertIn("未配置", dlg._sort_label.text())
        self.assertFalse(dlg.chk_desktop_sort.isEnabled())
        self.assertTrue(dlg.chk_autostart.isEnabled())
        dlg._save_all()
        self.write.assert_not_called()

    def test_slow_read_never_blocks_or_overwrites_task(self):
        gate = threading.Event()
        self.read.side_effect = lambda: gate.wait(2)
        try:
            dlg = self.dialog(wait=False)
            self.assertFalse(dlg.chk_desktop_sort.isEnabled())
            dlg._save_all()
            self.assertEqual(dlg.result(), dlg.Accepted)
        finally:
            gate.set()
        self.wait_for(lambda: self.service._task is None)
        self.write.assert_not_called()

    def test_failed_apply_refreshes_real_state_and_warns(self):
        self.write.side_effect = DesktopSortError("没有权限")
        dlg = self.dialog()
        dlg.chk_desktop_sort.click()
        dlg._save_all()
        self.wait_for(lambda: self.service._task is None)
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.notify.call_args.args[1], "没有权限")
        self.assertTrue(self.dialog().chk_desktop_sort.isChecked())

    def test_compact_layout_exposes_switch(self):
        with patch("main.dialog_work_area", return_value=QRect(0, 0, 400, 300)):
            dlg = self.dialog()
            QTest.qWait(210)
            scroll = dlg.page_scroll
            scroll.ensureWidgetVisible(dlg.chk_desktop_sort, 0, 0)
            APP.processEvents()
            port = scroll.viewport()
            switch = dlg.chk_desktop_sort
            self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(port.rect().contains(QRect(switch.mapTo(port, QPoint()), switch.size())))
            self.assertFalse(dlg._sort_label.geometry().intersects(switch.geometry()))
            dlg.reject()


if __name__ == "__main__":
    unittest.main()
