"""表格/公式识别不能阻塞 Qt；关闭窗口必须取消且丢弃晚到结果。"""
import sys
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from pro_features import TableRecognizeDialog, LatexFormulaDialog, RecognitionEngine
from task_control import TaskCancelled

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


class RecognitionUiTests(unittest.TestCase):
    def test_table_and_formula_leave_event_loop_responsive_and_cancel_on_close(self):
        for cls, method in ((TableRecognizeDialog, 'recognize_table'), (LatexFormulaDialog, 'recognize_latex')):
            with self.subTest(dialog=cls.__name__):
                started, stopped = threading.Event(), threading.Event()
                def recognize(image, cancel=None):
                    self.assertIsNotNone(cancel)
                    started.set()
                    if cancel.wait(4):
                        stopped.set()
                        raise TaskCancelled()
                    raise AssertionError('窗口没有取消 OCR')
                with patch.object(RecognitionEngine, method, side_effect=recognize):
                    image = QImage(50, 30, QImage.Format_RGB32)
                    image.fill(Qt.white)
                    dialog = cls(image)
                    dialog.setAttribute(Qt.WA_DontShowOnScreen)
                    beats = []
                    timer = QTimer()
                    timer.timeout.connect(lambda: beats.append(1))
                    timer.start(10)
                    try:
                        deadline = time.monotonic()+2
                        while not started.is_set() and time.monotonic()<deadline:
                            QTest.qWait(10)
                        self.assertTrue(started.is_set())
                        QTest.qWait(60)
                        self.assertGreaterEqual(len(beats), 3)
                        dialog.reject()
                        self.assertTrue(stopped.wait(1))
                        dialog.task._pool.shutdown(wait=True)
                        APP.processEvents()
                    finally:
                        timer.stop()
                        dialog.done(0)
                        dialog.deleteLater()
                        APP.processEvents()


if __name__ == '__main__':
    unittest.main()
