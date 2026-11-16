"""固定轮廓的玻璃材质反馈：像素变化、命中稳定、快速交接与重开复位。"""
import math
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtCore import Qt, QPointF, QEvent
from PyQt5.QtGui import QImage, QColor, QPainter, QPainterPathStroker
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from action_registry import ACTIONS
from action_wheel import ActionWheel

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)

class MaterialMotionTests(unittest.TestCase):
    def setUp(self):
        self.wheel = ActionWheel()
        self.wheel.resize(500, 500)
        self.wheel.setAttribute(Qt.WA_DontShowOnScreen)
        self.wheel.set_items(ACTIONS[:16], [])
        image = QImage(500, 500, QImage.Format_ARGB32_Premultiplied)
        image.fill(QColor('#adb9c7'))
        self.wheel.background_mode = 'glass'
        self.wheel.set_glass(image)
        self.wheel.motion_enabled = True
        self.wheel.show()

    def tearDown(self):
        self.wheel.close()
        self.wheel.deleteLater()
        APP.processEvents()

    def hover(self, index, progress=1):
        self.wheel.select_index(index)
        self.wheel.hover_animation.pause()
        self.wheel.hover_animation.setCurrentTime(round(self.wheel.HOVER_MS*progress))

    def assert_geometry(self):
        wheel = self.wheel
        center, radius, inner = wheel.geometry_values()
        paths = [wheel.sector(i) for i in range(16)]
        for ring, edges in enumerate((tuple(i*45-22.5 for i in range(9)),)*2):
            self.assertAlmostEqual(edges[-1]-edges[0], 360)
            self.assertTrue(all(b-a > 30 for a, b in zip(edges, edges[1:])))
            r0, r1 = wheel.ring_radii(ring*8)
            # 在侧边中段直接测固定像素缝隙，动画中也必须留空。
            r = (r0+r1)/2
            half = radius*.014
            for i in range(8):
                theta = math.radians(edges[i+1]-90)
                middle = center+QPointF(math.cos(theta)*r, math.sin(theta)*r)
                tangent = QPointF(-math.sin(theta), math.cos(theta))
                for sign in (-1, 1):
                    gap_point = middle+tangent*(sign*(half-.3))
                    self.assertFalse(any(path.contains(gap_point) for path in paths))
                    inside = middle+tangent*(sign*(half+.6))
                    self.assertTrue(any(path.contains(inside) for path in paths))
        for i, path in enumerate(paths):
            self.assertEqual(wheel.index_at(wheel.slot_point(i)), i)
            for j in range(i+1, 16):
                self.assertFalse(path.intersects(paths[j]), (i, j))
            for point in path.toFillPolygon():
                r = math.hypot(point.x()-center.x(), point.y()-center.y())
                self.assertLessEqual(r, min(wheel.width(),wheel.height())/2-1.5, (i,r))
                self.assertGreaterEqual(r, inner-.3, (i,r))

    def test_all_sectors_stay_in_window_and_keep_constant_side_gaps(self):
        for index in range(16):
            self.wheel._reset_material_motion()
            self.hover(index)
            self.assert_geometry()

    def test_handoff_intermediate_frames_keep_shared_edges(self):
        for source, target in ((0,1), (0,8), (8,9), (7,0), (15,8)):
            self.wheel._reset_material_motion()
            self.hover(source)
            self.wheel.select_index(target)
            self.wheel.hover_animation.pause()
            for elapsed in (0, 15, 45, 90):
                self.wheel.hover_animation.setCurrentTime(elapsed)
                self.assert_geometry()

    def test_different_sizes_keep_paths_within_window_and_preserve_gaps(self):
        for side in (320, 750):
            self.wheel.resize(side, side)
            for source in (0, 9, 15):
                self.wheel._reset_material_motion()
                self.hover(source)
                self.assert_geometry()

    def test_hover_and_press_keep_all_paths_labels_and_hit_regions_fixed(self):
        paths = [self.wheel.sector(i) for i in range(16)]
        points = [self.wheel.slot_point(i) for i in range(16)]
        for focus in range(16):
            self.hover(focus, .5)
            self.wheel._pressed_index = focus
            self.wheel._press_changed(.7)
            for slot in range(16):
                self.assertEqual(self.wheel.sector(slot), paths[slot])
                self.assertEqual(self.wheel.slot_point(slot), points[slot])
                self.assertEqual(self.wheel.index_at(points[slot]), slot)

    def sample(self, slot):
        # 取文字图标之外的玻璃面，防止把中心标题变化误算为材质反馈。
        point = self.wheel.slot_point(slot)+QPointF(28, 0).toPoint()
        return self.wheel.grab().toImage().pixelColor(point)

    def test_both_rings_brighten_then_darken_without_changing_far_slot(self):
        for focus in (0, 8):
            self.wheel._reset_material_motion()
            self.wheel.hovered = -1
            idle = self.sample(focus)
            far = self.sample(4)
            self.hover(focus, .2)
            partial = self.sample(focus)
            self.wheel.hover_animation.setCurrentTime(self.wheel.HOVER_MS)
            hover = self.sample(focus)
            self.assertNotEqual(idle, partial)
            self.assertNotEqual(partial, hover)
            self.assertGreater(hover.lightness(), idle.lightness())
            self.assertEqual(self.sample(4), far)
            self.wheel._pressed_index = focus
            self.wheel._press_changed(1)
            pressed = self.sample(focus)
            self.assertLess(pressed.lightness(), hover.lightness())

    def test_release_runs_immediately(self):
        fired = []
        self.wheel.activated.connect(fired.append)
        self.hover(2)
        point = self.wheel.slot_point(2)
        QTest.mousePress(self.wheel, Qt.LeftButton, pos=point)
        self.wheel.press_animation.pause()
        self.wheel.press_animation.setCurrentTime(self.wheel.PRESS_MS)
        self.assertEqual(self.wheel.press, 1)
        self.assertFalse(fired)
        QTest.mouseRelease(self.wheel, Qt.LeftButton, pos=point)
        self.assertEqual(fired, [2])

    def test_hide_reopen_resets_feedback_and_keeps_100ms_open(self):
        self.hover(1)
        self.wheel._pressed_index = 1
        self.wheel._press_changed(1)
        self.wheel.hide()
        self.assertFalse(self.wheel._hover_levels)
        self.assertEqual(self.wheel.press, 0)
        self.wheel.prepare_open()
        self.assertEqual(self.wheel.open_animation.duration(), 100)
        self.assertEqual(self.wheel.reveal, 0)

    def test_reduced_motion_changes_material_immediately(self):
        self.wheel.motion_enabled = False
        self.wheel.select_index(8)
        self.assertEqual(self.wheel.hover_amount(8), 1)
        self.wheel._pressed_index = 8
        self.wheel._animate_press(1)
        self.assertEqual(self.wheel.press, 1)
        self.assert_geometry()

    def test_glass_fallback_and_empty_outer_slots_render(self):
        self.wheel.clear_glass()
        self.wheel.set_items(ACTIONS[:8], [])
        paths = [self.wheel.sector(i) for i in range(16)]
        self.hover(0)
        self.assertEqual(paths, [self.wheel.sector(i) for i in range(16)])
        self.assertFalse(self.wheel.grab().isNull())

    def test_glass_snapshot_is_reused_through_hover_and_press(self):
        brush = self.wheel._active_glass()
        for focus in (0, 9):
            self.hover(focus)
            self.wheel._pressed_index = focus
            self.wheel._press_changed(1)
            self.assertIs(self.wheel._active_glass(), brush)
        self.wheel.clear_glass()
        self.assertIsNone(self.wheel._active_glass())

    def test_pressed_corners_stay_contracted_until_release(self):
        for focus in (0, 8):
            self.wheel._reset_material_motion()
            self.wheel.hovered = -1
            self.hover(focus)
            expanded = self.wheel.visual_sector(focus)
            neighbor = self.wheel.visual_sector((focus+1)%16)
            point = self.wheel.slot_point(focus)
            self.wheel._pressed_index = focus
            self.wheel._animate_press(1)
            self.wheel.press_animation.pause()
            self.wheel.press_animation.setCurrentTime(self.wheel.PRESS_MS)
            contracted = self.wheel.visual_sector(focus)
            self.assertNotEqual(contracted, expanded)
            self.wheel.press_animation.setCurrentTime(self.wheel.PRESS_MS*3)
            self.assertEqual(self.wheel.visual_sector(focus), contracted)
            self.assertEqual(self.wheel.visual_sector((focus+1)%16), neighbor)
            self.assertEqual(self.wheel.slot_point(focus), point)
            self.assertEqual(self.wheel.index_at(point), focus)
            self.wheel._animate_press(0)
            self.wheel.press_animation.pause()
            self.wheel.press_animation.setCurrentTime(self.wheel.PRESS_MS)
            self.assertEqual(self.wheel.visual_sector(focus), expanded)

    def test_hover_handoff_does_not_snap_and_hide_clears_state(self):
        self.hover(0)
        previous = self.wheel.visual_sector(0)
        self.wheel.select_index(9)
        self.wheel.hover_animation.pause()
        self.wheel.hover_animation.setCurrentTime(0)
        self.assertEqual(self.wheel.visual_sector(0), previous)
        self.wheel.hover_animation.setCurrentTime(self.wheel.HOVER_MS)
        self.assertEqual(self.wheel.visual_sector(0), self.wheel.sector(0))
        self.wheel.hide()
        self.assertFalse(self.wheel._hover_levels)
        self.assertEqual(self.wheel.press, 0)

    def test_reduced_motion_keeps_hover_geometry_steady(self):
        self.wheel.motion_enabled = False
        self.wheel.select_index(0)
        before = self.wheel.visual_sector(0)
        APP.processEvents()
        self.assertEqual(self.wheel.visual_sector(0), before)

    def test_outline_expands_on_hover_contracts_on_press_and_restores(self):
        for focus in (0, 8):
            self.wheel._reset_material_motion()
            self.wheel.hovered = -1
            base = self.wheel.visual_sector(focus)
            point = self.wheel.slot_point(focus)
            self.hover(focus)
            expanded = self.wheel.visual_sector(focus)
            self.assertLess(expanded.boundingRect().top(), base.boundingRect().top())
            self.assertGreater(expanded.boundingRect().bottom(), base.boundingRect().bottom())
            # 取外弧中点外侧的新增区域，必须可命中。
            center = self.wheel.geometry_values()[0]
            edge = QPointF(center.x(), base.boundingRect().top()-.5)
            self.assertFalse(base.contains(edge))
            self.assertTrue(expanded.contains(edge))
            self.assertEqual(self.wheel.index_at(edge), focus)
            self.wheel._pressed_index = focus
            self.wheel._press_changed(1)
            contracted = self.wheel.visual_sector(focus)
            self.assertEqual(self.wheel.index_at(edge), focus)  # 内收不丢失边缘点击。
            self.assertGreater(contracted.boundingRect().top(), base.boundingRect().top())
            self.assertLess(contracted.boundingRect().bottom(), base.boundingRect().bottom())
            self.assertEqual(self.wheel.slot_point(focus), point)
            self.wheel._press_changed(0)
            self.assertEqual(self.wheel.visual_sector(focus), expanded)

    def test_animated_outlines_never_touch_neighbors(self):
        for size in (320, 500, 750):
            self.wheel.resize(size, size)
            for source, target in ((0,1), (0,8), (8,9), (15,8)):
                self.wheel._reset_material_motion()
                self.hover(source)
                self.hover(target, .5)
                paths = [self.wheel.visual_sector(i) for i in range(16)]
                for i, path in enumerate(paths):
                    for j in range(i+1, 16):
                        self.assertFalse(path.intersects(paths[j]), (size, i, j))

    def test_hover_outline_never_retracts_before_press(self):
        for focus in (0, 8):
            self.wheel._reset_material_motion()
            self.wheel.hovered = -1
            previous = self.wheel.visual_sector(focus)
            self.wheel.select_index(focus)
            self.wheel.hover_animation.pause()
            for ms in range(10, 201, 10):
                self.wheel.hover_animation.setCurrentTime(min(ms, self.wheel.HOVER_MS))
                current = self.wheel.visual_sector(focus)
                lost = previous.subtracted(current).toFillPolygon()
                area = abs(sum(lost[i].x()*lost[(i+1)%len(lost)].y()
                               -lost[(i+1)%len(lost)].x()*lost[i].y()
                               for i in range(len(lost))))/2 if len(lost) else 0
                self.assertLess(area, .1, (focus, ms, '悬停时收回的面积', area))
                previous = current

if __name__ == '__main__':
    unittest.main()
