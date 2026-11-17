"""轮盘页码在悬停、翻页和执行反馈期间可见，单页不增加提示。"""
import unittest
import main
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication
from action_registry import ACTIONS
from action_wheel import ActionWheel

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)

class RecordingWheel(ActionWheel):
    def __init__(self):
        super().__init__()
        self.painted_texts = []

    def _draw_text(self, painter, rect, flags, text, elide=False):
        # 只记录字符串，不让测试替身持有生命周期受 paintEvent 限制的 QPainter。
        self.painted_texts.append(text)
        super()._draw_text(painter, rect, flags, text, elide)


class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.wheel = RecordingWheel()
        self.wheel.setAttribute(Qt.WA_DontShowOnScreen)
        self.wheel.resize(500, 500)
        self.wheel.motion_enabled = False
        self.wheel.set_items(ACTIONS[:20], [])
        self.wheel.show()

    def tearDown(self):
        self.wheel.close()
        self.wheel.deleteLater()
        APP.processEvents()

    def painted_text(self):
        self.wheel.painted_texts.clear()
        self.assertFalse(self.wheel.grab().isNull())
        return list(self.wheel.painted_texts)

    def test_page_indicator_survives_hover_and_tracks_page_change(self):
        for index in (-1, 0, 8):
            self.wheel.select_index(index)
            text = self.painted_text()
            self.assertIn('第 1/2 页', text)
            self.assertIn('滚轮翻页', text)
        self.wheel.turn_page(1)
        self.assertIn('第 2/2 页', self.painted_text())
        self.wheel.turn_page(1)
        self.assertIn('第 1/2 页', self.painted_text())

    def test_single_page_retains_cancel_hint_without_page_badge(self):
        self.wheel.set_items(ACTIONS[:8], [])
        text = self.painted_text()
        self.assertIn('点击取消', text)
        self.assertNotIn('滚轮翻页', text)
        self.assertFalse(any(t.startswith('第 ') for t in text))

    def test_busy_feedback_keeps_page_indicator(self):
        self.wheel.busy = True
        self.wheel.feedback_title = '正在处理'
        self.wheel.feedback_hint = '点击取消任务'
        text = self.painted_text()
        self.assertIn('第 1/2 页', text)
        self.assertIn('正在处理', text)
        self.assertIn('点击取消任务', text)

if __name__ == '__main__':
    unittest.main()
