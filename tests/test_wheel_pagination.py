"""轮盘页码在悬停、翻页和执行反馈期间可见，单页不增加提示。"""
import unittest
from unittest.mock import patch
import main
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QSignalSpy, QTest
from PyQt5.QtWidgets import QApplication
from action_registry import ACTIONS
from action_wheel import ActionWheel

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)

class RecordingWheel(ActionWheel):
    def __init__(self):
        super().__init__()
        self.painted_texts = []
        self.text_layouts = {}

    def _draw_text(self, painter, rect, flags, text, elide=False):
        # 只记录字符串，不让测试替身持有生命周期受 paintEvent 限制的 QPainter。
        self.painted_texts.append(text)
        metrics = painter.fontMetrics()
        self.text_layouts[text] = (rect.width(), rect.height(), metrics.horizontalAdvance(text), metrics.height())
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
        self.wheel.text_layouts.clear()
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

    def test_page_badge_is_clickable_without_closing_or_running_the_wheel(self):
        wheel = self.wheel
        center = wheel.geometry_values()[0].toPoint()
        badge = center + QPoint(0, 11)
        cancelled = QSignalSpy(wheel.cancelled)
        activated = QSignalSpy(wheel.activated)
        QTest.mouseClick(wheel, Qt.LeftButton, pos=badge)
        self.assertEqual(wheel.page, 1)
        self.assertFalse(cancelled or activated)
        QTest.mousePress(wheel, Qt.LeftButton, pos=badge)
        QTest.mouseRelease(wheel, Qt.LeftButton, pos=wheel.slot_point(0))
        self.assertEqual(wheel.page, 1)
        self.assertFalse(cancelled or activated)
        QTest.mouseClick(wheel, Qt.LeftButton, pos=center - QPoint(0, 20))
        self.assertEqual(len(cancelled), 1)

    def test_small_high_dpi_wheel_draws_a_complete_page_number(self):
        with patch('ui_theme._scale_cache', 2):
            self.wheel.resize(284, 284)
            texts = self.painted_text()
            page = next((text for text in texts if '1/2' in text), None)
            self.assertIsNotNone(page)
            box_width, box_height, text_width, text_height = self.wheel.text_layouts[page]
            self.assertGreaterEqual(box_width, text_width)
            self.assertGreaterEqual(box_height, text_height)
            center = self.wheel.geometry_values()[0].toPoint()
            QTest.mouseClick(self.wheel, Qt.LeftButton, pos=center + QPoint(0, 6))
            self.assertEqual(self.wheel.page, 1)
            cancelled = QSignalSpy(self.wheel.cancelled)
            QTest.mouseClick(self.wheel, Qt.LeftButton, pos=center)
            self.assertEqual(len(cancelled), 1)

    def test_busy_wheel_keeps_badge_click_available_for_cancelling_the_task(self):
        self.wheel.busy = True
        cancelled = QSignalSpy(self.wheel.cancelled)
        center = self.wheel.geometry_values()[0].toPoint()
        QTest.mouseClick(self.wheel, Qt.LeftButton, pos=center + QPoint(0, 11))
        self.assertEqual(self.wheel.page, 0)
        self.assertEqual(len(cancelled), 1)

if __name__ == '__main__':
    unittest.main()
