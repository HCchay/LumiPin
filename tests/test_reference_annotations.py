# -*- coding: utf-8 -*-
"""参考画布矢量标注、模糊压暗底衬、图片锚点跟随、v3 持久化与高清导出测试。"""

import copy
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt5.QtCore import QEvent, QPoint, QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QFontDatabase, QImage, QInputMethodEvent, QMouseEvent, QPainter, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from reference_annotations import BACKDROP_RECT_Z_BASE, ANNOTATION_Z_BASE
from reference_board import ReferenceBoard, group_frame
from reference_document import load_document, save_document

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


class ReferenceAnnotationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Windows 的 Qt 离屏插件可能没有加载系统字体，导致字形像素检查取到空图。
        if APP.platformName() == 'offscreen' and not QFontDatabase().families():
            fonts = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'Fonts'
            for name in ('msyh.ttc', 'msyhbd.ttc'):
                font_id = QFontDatabase.addApplicationFont(str(fonts / name))
                if font_id >= 0:
                    cls.addClassCleanup(QFontDatabase.removeApplicationFont, font_id)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.board = ReferenceBoard(self.base / "session.lumiref")
        self.board.setAttribute(Qt.WA_DontShowOnScreen)
        self.board.show()
        APP.processEvents()
        self.addCleanup(self.cleanup_board)

    def cleanup_board(self):
        self.wait_imports()
        self.board.done(0)
        self.wait_imports()
        self.board.preview_cache.close()
        self.board.preview_cache.task._pool.shutdown(wait=True)
        self.board.import_jobs.close()
        self.board.import_jobs.task._pool.shutdown(wait=True)
        self.board.export_task.close()
        self.board.export_task._pool.shutdown(wait=True)
        self.board.deleteLater()
        APP.processEvents()

    def wait_imports(self):
        deadline = time.monotonic() + 8
        while self.board.import_jobs.busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.import_jobs.busy)
        APP.processEvents()

    def wait_export(self):
        deadline = time.monotonic() + 8
        while self.board.export_task.busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.export_task.busy)
        APP.processEvents()

    def solid_image(self, color="white", w=240, h=160):
        img = QImage(w, h, QImage.Format_RGBA8888)
        img.fill(QColor(color))
        return img

    def striped_image(self, w=240, h=160):
        """左半边高对比黑白细条纹，右半边纯亮白，用于验证模糊平滑与压暗效果。"""
        img = QImage(w, h, QImage.Format_RGBA8888)
        for y in range(h):
            for x in range(w):
                if x < w // 2:
                    c = QColor("#ffffff") if (x // 2) % 2 == 0 else QColor("#000000")
                else:
                    c = QColor("#ffffff")
                img.setPixelColor(x, y, c)
        return img

    def drag_scene(self, start_scene: QPointF, end_scene: QPointF, modifiers=Qt.NoModifier):
        vp = self.board.view.viewport()
        p0 = self.board.view.mapFromScene(start_scene)
        p1 = self.board.view.mapFromScene(end_scene)
        QTest.mousePress(vp, Qt.LeftButton, modifiers, pos=p0)
        mid = QPoint((p0.x() + p1.x()) // 2, (p0.y() + p1.y()) // 2)
        APP.sendEvent(vp, QMouseEvent(QEvent.MouseMove, mid, Qt.NoButton, Qt.LeftButton, modifiers))
        APP.sendEvent(vp, QMouseEvent(QEvent.MouseMove, p1, Qt.NoButton, Qt.LeftButton, modifiers))
        QTest.mouseRelease(vp, Qt.LeftButton, modifiers, pos=p1)
        APP.processEvents()

    def click_scene(self, pt_scene: QPointF, button=Qt.LeftButton, modifiers=Qt.NoModifier):
        vp = self.board.view.viewport()
        pos = self.board.view.mapFromScene(pt_scene)
        QTest.mouseClick(vp, button, modifiers, pos=pos)
        APP.processEvents()

    def _move_held(self, pos):
        APP.sendEvent(self.board.view.viewport(),
                      QMouseEvent(QEvent.MouseMove, pos, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))

    def test_quick_strokes_use_release_point_even_without_a_move_event(self):
        view = self.board.view
        vp = view.viewport()
        start = vp.rect().center() - QPoint(50, 40)
        end = start + QPoint(100, 16)
        for tool in ('arrow', 'marker', 'pencil', 'rect'):
            with self.subTest(tool=tool):
                self.board.set_active_tool(tool)
                mods = Qt.ShiftModifier if tool == 'rect' else Qt.NoModifier
                QTest.mousePress(vp, Qt.LeftButton, mods, pos=start)
                QTest.mouseRelease(vp, Qt.LeftButton, mods, pos=end)
                marks = self.board.annotation_items()
                self.assertEqual(len(marks), 1)
                mark = marks[0]
                expected = start + QPoint(100, 100) if tool == 'rect' else end
                self.assertEqual(mark.end, view.mapToScene(expected))
                if tool in ('pencil', 'marker'):
                    self.assertEqual(list(mark.points), [view.mapToScene(start), view.mapToScene(end)])
                self.board.stack.undo()
                self.assertFalse(self.board.annotation_items())

    def test_fast_eraser_crossing_a_line_records_one_undo_step(self):
        view = self.board.view
        vp = view.viewport()
        center = vp.rect().center()
        self.board.set_active_tool('line')
        self.drag_scene(view.mapToScene(center - QPoint(55, 0)), view.mapToScene(center + QPoint(55, 0)))
        self.assertEqual(len(self.board.annotation_items()), 1)
        self.board.set_active_tool('eraser')
        QTest.mousePress(vp, Qt.LeftButton, pos=center - QPoint(0, 45))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=center + QPoint(0, 45))
        self.assertFalse(self.board.annotation_items())
        self.board.stack.undo()
        self.assertEqual(len(self.board.annotation_items()), 1)

    def test_release_moves_image_and_its_arrow_to_final_point_in_one_step(self):
        board = self.board
        v = board.view
        vp = v.viewport()
        image = board.add_image(self.solid_image(), point=QPointF())
        v.resetTransform()
        v.scale(.5, .5)
        v.centerOn(120, 80)
        board.set_active_tool('arrow')
        self.drag_scene(QPointF(40, 30), QPointF(100, 30))
        board.set_active_tool('select')
        arrow, = board.annotation_items()
        before = board.board_snapshot()
        index = board.stack.index()
        start = v.mapFromScene(QPointF(60, 115))
        QTest.mousePress(vp, Qt.LeftButton, pos=start)
        self._move_held(start + QPoint(14, 9))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=start + QPoint(48, 30))
        self.assertEqual(image.pos(), QPointF(96, 60))
        self.assertEqual(arrow.end, QPointF(196, 90))
        self.assertEqual(board.stack.index(), index + 1)
        after = board.board_snapshot()
        board.stack.undo()
        self.assertEqual(board.board_snapshot(), before)
        board.stack.redo()
        self.assertEqual(board.board_snapshot(), after)

    def test_release_moves_bubble_body_and_tip_independently_then_rebinds(self):
        from reference_annotations import ReferenceAnnotationItem
        board = self.board
        v = board.view
        vp = v.viewport()
        first = board.add_image(self.solid_image(), point=QPointF())
        second = board.add_image(self.solid_image(), point=QPointF(310, 0))
        v.resetTransform()
        v.centerOn(240, 120)
        mark = ReferenceAnnotationItem(dict(tool='text', text='图层', backdrop='callout',
            start=[130, 200], end=[80, 70], font_size=18, z=2,
            anchor_id=first.uid, end_anchor_id=first.uid))
        board.scene.addItem(mark)
        board.scene.clearSelection()
        start = v.mapFromScene(mark.callout_box_and_tip()[0].center())
        QTest.mousePress(vp, Qt.LeftButton, pos=start)
        QTest.mouseRelease(vp, Qt.LeftButton, pos=start + QPoint(55, 30))
        self.assertEqual(mark.start, QPointF(185, 230))
        self.assertEqual(mark.end, QPointF(80, 70))
        before_tip = board.board_snapshot()
        QTest.mousePress(vp, Qt.LeftButton, pos=v.mapFromScene(mark.end))
        self._move_held(v.mapFromScene(QPointF(120, 80)))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=v.mapFromScene(QPointF(365, 70)))
        self.assertEqual(mark.end, QPointF(365, 70))
        self.assertEqual(mark.end_anchor_id, second.uid)
        self.assertEqual(mark.start, QPointF(185, 230))
        board.stack.undo()
        self.assertEqual(board.board_snapshot(), before_tip)

    def test_corner_crossing_keeps_opposite_corner_fixed_until_release(self):
        board = self.board
        v = board.view
        v.resetTransform()
        v.centerOn(120, 80)
        board.set_active_tool('rect')
        self.drag_scene(QPointF(30, 30), QPointF(150, 100))
        board.set_active_tool('select')
        rect, = board.annotation_items()
        rect.setSelected(True)
        before = board.board_snapshot()
        vp = v.viewport()
        QTest.mousePress(vp, Qt.LeftButton, pos=v.mapFromScene(rect.start))
        self._move_held(v.mapFromScene(QPointF(175, 75)))
        self._move_held(v.mapFromScene(QPointF(190, 60)))
        fixed = QPointF(rect.start)
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.ShiftModifier, pos=v.mapFromScene(QPointF(200, 40)))
        self.assertEqual(fixed, QPointF(150, 100))
        self.assertEqual(rect.start, fixed)
        self.assertEqual(rect.end, QPointF(210, 40))
        board.stack.undo()
        self.assertEqual(board.board_snapshot(), before)

    def test_cancel_resize_keeps_import_and_ignores_later_mouse_release(self):
        board = self.board
        v = board.view
        image = board.add_image(self.solid_image(), name='原图', point=QPointF())
        v.resetTransform()
        v.centerOn(image.body.center())
        vp = v.viewport()
        corner = v.mapFromScene(image.body.bottomRight())
        index = board.stack.index()
        QTest.mousePress(vp, Qt.LeftButton, pos=corner)
        self._move_held(corner + QPoint(0, 40))
        self.assertGreater(image.scale(), 1)
        board.add_image_async(self.solid_image('blue'), name='新图', point=QPointF(310, 0))
        self.wait_imports()
        QTest.keyClick(v, Qt.Key_Escape)
        QTest.mouseRelease(vp, Qt.LeftButton, pos=corner + QPoint(100, 60))
        self.assertEqual({i.name: i.scale() for i in board.image_items()}, {'原图': 1, '新图': 1})
        self.assertEqual(board.stack.index(), index + 1)
        self.assertEqual(board.stack.undoText(), '加入图片')
        self.assertNotEqual(vp.cursor().shape(), Qt.SizeFDiagCursor)

    def test_nudge_group_with_attached_marks_moves_each_anchor_once(self):
        from reference_annotations import ReferenceAnnotationItem
        board = self.board
        a = board.add_image(self.solid_image(), point=QPointF())
        c = board.add_image(self.solid_image(), point=QPointF(310, 0))
        board.select_all()
        board.group_selected('图标')
        distant = board.add_image(self.solid_image(), point=QPointF(800, 0))
        def mark(**state):
            ann = ReferenceAnnotationItem(dict(width=2, z=2, **state))
            board.scene.addItem(ann)
            return ann
        arrow = mark(tool='arrow', start=[20, 25], end=[810, 60], anchor_id=a.uid, end_anchor_id=distant.uid)
        rect = mark(tool='rect', start=[10, 30], end=[85, 80], anchor_id=a.uid)
        other = mark(tool='pencil', start=[805, 40], end=[860, 50], anchor_id=distant.uid,
                     points=[[805, 40], [860, 50]])
        board.scene.clearSelection()
        a.setSelected(True)
        rect.setSelected(True)
        before = board.board_snapshot()
        origins = (a.pos(), c.pos())
        chosen = {a.uid, c.uid, rect.uid}
        with patch.object(other, 'state', side_effect=AssertionError('不应遍历无关笔迹')):
            QTest.keyClick(board.view, Qt.Key_Left, Qt.ShiftModifier)
        self.assertEqual((a.pos(), c.pos()), tuple(p - QPointF(10, 0) for p in origins))
        self.assertEqual(arrow.start, QPointF(10, 25))
        self.assertEqual(arrow.end, QPointF(810, 60))
        self.assertEqual(rect.start, QPointF(0, 30))
        after = board.board_snapshot()
        board.scene.clearSelection()
        board.undo()
        self.assertEqual(board.board_snapshot(), before)
        self.assertEqual({item.uid for item in board.scene.selectedItems()}, chosen)
        board.redo()
        self.assertEqual(board.board_snapshot(), after)

    def test_nudge_attached_strokes_without_reserializing_preserves_render_and_history(self):
        from reference_annotations import ReferenceAnnotationItem, render_annotation_state
        board = self.board
        image = board.add_image(self.solid_image(), point=QPointF())
        pen = ReferenceAnnotationItem(dict(tool='marker', start=[10, 40], end=[10, 40],
                                           points=[[10, 40]], width=4, z=2, anchor_id=image.uid))
        board.scene.addItem(pen)

        def render(live):
            result = self.solid_image()
            painter = QPainter(result)
            try:
                if live:
                    pen.paint(painter, None)
                else:
                    render_annotation_state(painter, pen.state())
            finally:
                painter.end()
            return result

        for pt in ((17, 12), (55, 64), (71, 48), (140, 95)):
            pen.prepareGeometryChange()
            pen.end = QPointF(*pt)
            pen.points.append(pen.end)
            self.assertEqual(render(True), render(False))
        before = render(True)
        with patch.object(pen, 'state', side_effect=AssertionError('微调时不应重新序列化画笔')):
            QTest.keyClick(board.view, Qt.Key_Down, Qt.ShiftModifier)
        after = render(True)
        self.assertNotEqual(after, before)
        self.assertEqual(after, render(False))
        board.undo()
        self.assertEqual(render(True), before)
        board.redo()
        self.assertEqual(render(True), after)

    def _ctrl_wheel(self, dy=120, phase=Qt.NoScrollPhase):
        vp = self.board.view.viewport()
        pos = vp.rect().center()
        APP.sendEvent(vp, QWheelEvent(QPointF(pos), QPointF(vp.mapToGlobal(pos)), QPoint(), QPoint(0, dy),
                                     Qt.NoButton, Qt.ControlModifier, phase, False))

    def test_fast_stroke_drag_save_resize_and_redo_reuse_drawn_curves(self):
        from reference_annotations import ReferenceAnnotationItem, _extend_stroke
        board = self.board
        view = board.view
        vp = view.viewport()
        image = board.add_image(self.solid_image(), point=QPointF())
        view.resetTransform()
        view.centerOn(120, 80)
        points = [[25, 43], [33, 36], [61, 22], [79, 55], [115, 20]]
        pen = ReferenceAnnotationItem(dict(tool='pencil', start=points[0], end=points[-1], points=points,
                                           width=3, z=2, anchor_id=image.uid))
        board.scene.addItem(pen)
        image.setSelected(True)
        initial = board.board_snapshot()
        vp.grab()
        with patch('reference_annotations._extend_stroke', wraps=_extend_stroke) as rebuild:
            start = view.mapFromScene(QPointF(20, 130))
            end = start + QPoint(27, 12)
            QTest.mousePress(vp, Qt.LeftButton, pos=start)
            self._move_held(end)
            vp.grab()
            self.assertEqual(pen.points[1], QPointF(60, 48))
            path = self.base/'按住图片时保存.lumiref'
            board.save_to(path)
            self.assertEqual(load_document(path)[0]['annotations'][0]['points'], points)
            QTest.mouseRelease(vp, Qt.LeftButton, pos=end)
            knob = image.mapToScene(image.body.bottomRight())
            self.drag_scene(knob, knob + QPointF(60, 40))
            self.assertGreater(image.scale(), 1)
            self._ctrl_wheel()
            vp.grab()
            self.assertEqual(pen.points[1], image.mapToScene(QPointF(33, 36)))
            final = board.board_snapshot()
            for _ in range(3):
                board.undo()
            self.assertEqual(board.board_snapshot(), initial)
            for _ in range(3):
                board.redo()
            vp.grab()
            self.assertEqual(board.board_snapshot(), final)
            self.assertEqual(rebuild.call_count, 0)

    def test_dense_curve_render_and_project_use_identical_rounding(self):
        from reference_annotations import ReferenceAnnotationItem, prepare_render_annotation
        values = [0.0, 2.12345, -0.00005, 0.00015, 0.03125, -0.03125, 0.09375,
                  -1234.567891, 9876543.21095, -9999999.99995, 1e7]
        coords = [[values[i % len(values)], (i - 1200) / 20000] for i in range(2500)]
        expected = [[round(x, 4), round(y, 4)] for x, y in coords]
        pen = ReferenceAnnotationItem(dict(tool='pencil', points=coords))
        state = pen.edit_state()
        rounded = prepare_render_annotation(state)['points']
        self.assertEqual([[p.x(), p.y()] for p in rounded], expected)
        self.assertEqual(pen.state()['points'], expected)
        self.assertEqual([[p.x(), p.y()] for p in pen.points], coords)
        restored = ReferenceAnnotationItem(pen.state())
        saved = restored.edit_state()
        self.assertIs(prepare_render_annotation(saved)['points'], saved['points'].points)

    def test_save_boundary_does_not_serialize_curves_again_on_each_nudge(self):
        from reference_annotations import ReferenceAnnotationItem, serialize_annotation
        board = self.board
        image = board.add_image(self.solid_image(), point=QPointF())
        pen = ReferenceAnnotationItem(dict(tool='pencil', start=[11, 10], end=[80, 15],
                                           points=[[11, 10], [50, 30], [80, 15]], width=2, z=2, anchor_id=image.uid))
        board.scene.addItem(pen)
        image.setSelected(True)
        path = self.base/'保存时继续微调.lumiref'
        board.save_async(path)
        QTest.keyClick(board.view, Qt.Key_Right)
        self.wait_imports()
        self.assertFalse(board.stack.isClean())
        with patch('reference_annotations.serialize_annotation', wraps=serialize_annotation) as convert, \
                patch('reference_board.serialize_annotation', wraps=serialize_annotation) as convert_gesture:
            for _ in range(4):
                QTest.keyClick(board.view, Qt.Key_Right)
            for _ in range(5):
                board.undo()
            self.assertEqual(convert.call_count + convert_gesture.call_count, 0)
        self.assertTrue(board.stack.isClean())
        self.assertEqual(board.annotation_states(), load_document(path)[0]['annotations'])

    def test_wheel_burst_undo_respects_pause_selection_save_and_control_release(self):
        board = self.board
        a = board.add_image(self.solid_image(), point=QPointF())
        b = board.add_image(self.solid_image(), point=QPointF(280, 0))
        board.restore_selection({a.uid})
        idx = board.stack.index()
        with patch('reference_board.monotonic', return_value=1.0) as clock:
            for _ in range(4):
                self._ctrl_wheel()
            self.assertEqual(board.stack.index(), idx + 1)
            clock.return_value += 0.5
            self._ctrl_wheel()
            board.restore_selection({b.uid})
            self._ctrl_wheel()
            self.assertEqual(board.stack.index(), idx + 3)
            saved = board.board_snapshot()
            board.save_to(self.base/'缩放.lumiref')
            self._ctrl_wheel()
            self._ctrl_wheel()
            QTest.keyRelease(board.view, Qt.Key_Control)
            self._ctrl_wheel()
            self.assertEqual(board.stack.index(), idx + 5)
            board.undo()
            board.undo()
            self.assertTrue(board.stack.isClean())
            self.assertEqual(board.board_snapshot(), saved)
            board.undo()
            self._ctrl_wheel()
            self.assertEqual(board.stack.index(), idx + 3)
            self.assertFalse(board.stack.canRedo())

    def test_wheel_burst_group_at_fractional_positions_restores_saved_points(self):
        from reference_annotations import ReferenceAnnotationItem
        board = self.board
        a = board.add_image(self.solid_image(), point=QPointF(3.99, -112.531))
        b = board.add_image(self.solid_image(), point=QPointF(201.23456, 1.098))
        a.setScale(.312345)
        b.setScale(1.234567)
        for item in (a, b):
            item.group_id, item.group_name = 'group1', '图组'
        board.restore_selection({a.uid, b.uid})
        points = [[204.0023, 2.09], [237.5535, 66.5], [251.3456, 118.3456]]
        pen = ReferenceAnnotationItem(dict(tool='marker', start=points[0], end=points[-1], points=points,
                                           width=2.5311, z=3, anchor_id=b.uid))
        board.scene.addItem(pen)
        original = board.board_snapshot()
        board.stack.setClean()
        with patch('reference_board.monotonic', return_value=1.0):
            for dy in (120, 120, 120, -120, -120, -120):
                self._ctrl_wheel(dy)
        self.assertEqual(board.board_snapshot(), original)
        self.assertTrue(board.stack.isClean())

    def test_wheel_burst_return_to_start_and_standalone_marker(self):
        from reference_annotations import ReferenceAnnotationItem, _extend_stroke
        board = self.board
        image = board.add_image(self.solid_image(), point=QPointF())
        pen = ReferenceAnnotationItem(dict(tool='marker', start=[10, 10], end=[55, 34],
                                           points=[[10, 10], [26, 32], [55, 34]], width=4, z=2, anchor_id=image.uid))
        board.scene.addItem(pen)
        board.restore_selection({image.uid})
        board.view.viewport().grab()
        idx = board.stack.index()
        original = board.board_snapshot()
        with patch('reference_board.monotonic', return_value=1.0):
            for _ in range(30):
                self._ctrl_wheel()
                self._ctrl_wheel(-120)
            self.assertEqual(board.board_snapshot(), original)
            self.assertEqual(board.stack.index(), idx)
            board.restore_selection({pen.uid})
            with patch('reference_annotations._extend_stroke', wraps=_extend_stroke) as rebuild:
                self._ctrl_wheel()
                self._ctrl_wheel()
                board.view.viewport().grab()
                self.assertEqual(rebuild.call_count, 0)
            self.assertGreater(pen.width, 4)
            self.assertEqual(board.stack.index(), idx + 1)
            self._ctrl_wheel(0, Qt.ScrollEnd)
            self._ctrl_wheel()
            self.assertEqual(board.stack.index(), idx + 2)
            board.undo()
            board.undo()
            self.assertEqual(board.board_snapshot(), original)

    def test_nudge_freehand_rebinds_and_single_callout_keeps_tip(self):
        from reference_annotations import ReferenceAnnotationItem
        board = self.board
        image = board.add_image(self.solid_image(), point=QPointF())
        pen = ReferenceAnnotationItem(dict(tool='pencil', start=[-9, 40], end=[-6, 45],
                                           points=[[-9, 40], [-6, 45]], width=3, z=2))
        board.scene.addItem(pen)
        board.scene.clearSelection()
        pen.setSelected(True)
        before = board.board_snapshot()
        QTest.keyClick(board.view, Qt.Key_Right, Qt.ShiftModifier)
        self.assertEqual(list(pen.points), [QPointF(1, 40), QPointF(4, 45)])
        self.assertEqual(pen.anchor_id, image.uid)
        board.undo()
        self.assertEqual(board.board_snapshot(), before)
        callout = ReferenceAnnotationItem(dict(tool='text', text='注释', backdrop='callout',
            start=[270, 140], end=[85, 50], anchor_id=image.uid, end_anchor_id=image.uid, z=3))
        board.scene.addItem(callout)
        board.scene.clearSelection()
        callout.setSelected(True)
        QTest.keyClick(board.view, Qt.Key_Down)
        self.assertEqual(callout.start, QPointF(270, 141))
        self.assertEqual(callout.end, QPointF(85, 50))
        board.undo()
        self.assertEqual(board.selected_annotation_items()[0].start, QPointF(270, 140))

    def test_import_between_mouse_moves_keeps_selection_and_separate_undo_steps(self):
        board = self.board
        image = board.add_image(self.solid_image(), name='原图', point=QPointF())
        board.view.centerOn(120, 80)
        board.set_active_tool('arrow')
        self.drag_scene(QPointF(30, 35), QPointF(110, 35))
        board.set_active_tool('select')
        before = board.board_snapshot()
        original = image.pos()
        pos = board.view.mapFromScene(QPointF(55, 100))
        viewport = board.view.viewport()
        QTest.mousePress(viewport, Qt.LeftButton, pos=pos)
        self._move_held(pos + QPoint(20, 12))
        board.add_image_async(self.solid_image('blue'), name='导入一', point=QPointF(330, 0))
        source = self.base/'导入二.png'
        self.assertTrue(self.solid_image('green').save(str(source)))
        board.add_files([source], point=QPointF(600, 0))
        self.wait_imports()
        selected = board.selected_image_items()
        self._move_held(pos + QPoint(50, 35))
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=pos + QPoint(50, 35))
        self.assertEqual(selected, [image])
        self.assertEqual(image.pos(), original + QPointF(50, 35))
        self.assertEqual(board.annotation_items()[0].start, QPointF(80, 70))
        self.assertEqual({i.name: i.pos() for i in board.image_items() if i != image},
                         {'导入一': QPointF(330, 0), '导入二.png': QPointF(600, 0)})
        after = board.board_snapshot()
        board.stack.undo()
        self.assertEqual(len(board.image_items()), 3)
        self.assertEqual(board.annotation_states(), before['annotations'])
        self.assertEqual(board.item_states()[0], before['items'][0])
        board.stack.undo()
        self.assertCountEqual([i.name for i in board.image_items()], ['原图', '导入一'])
        board.stack.undo()
        self.assertEqual(board.board_snapshot(), before)
        for _ in range(3):
            board.stack.redo()
        self.assertEqual(board.board_snapshot(), after)

    def test_stroke_import_undo_and_cancel_never_restore_partial_marks(self):
        board = self.board
        viewport = board.view.viewport()
        for tool in ('arrow', 'eraser'):
            for cancel in (False, True):
                with self.subTest(tool=tool, cancel=cancel):
                    board._new_empty()
                    board.add_image(self.solid_image(), point=QPointF())
                    if tool == 'eraser':
                        board.set_active_tool('arrow')
                        self.drag_scene(QPointF(40, 50), QPointF(120, 50))
                    board.set_active_tool(tool)
                    before = board.board_snapshot()
                    index = board.stack.index()
                    pos = board.view.mapFromScene(QPointF(55, 50))
                    QTest.mousePress(viewport, Qt.LeftButton, pos=pos)
                    self._move_held(pos + QPoint(20, 18))
                    board.add_image_async(self.solid_image('blue'), name='后台导入', point=QPointF(330, 0))
                    self.wait_imports()
                    self._move_held(pos + QPoint(50, 35))
                    if cancel:
                        QTest.keyClick(board, Qt.Key_Escape)
                    QTest.mouseRelease(viewport, Qt.LeftButton, pos=pos + QPoint(50, 35))
                    after = board.board_snapshot()
                    self.assertEqual(len(after['items']), 2)
                    self.assertEqual(board.stack.index(), index + (1 if cancel else 2))
                    if not cancel:
                        self.assertNotEqual(after['annotations'], before['annotations'])
                        board.stack.undo()
                    self.assertEqual(len(board.image_items()), 2)
                    self.assertEqual(board.annotation_states(), before['annotations'])
                    board.stack.undo()
                    self.assertEqual(board.board_snapshot(), before)
                    board.stack.redo()
                    if not cancel:
                        board.stack.redo()
                    self.assertEqual(board.board_snapshot(), after)

    def test_undo_shortcut_during_pen_stroke_cancels_only_unfinished_edit(self):
        from PyQt5.QtGui import QKeySequence, QShortcutEvent
        board = self.board
        board.add_image(self.solid_image())
        before = board.board_snapshot()
        index = board.stack.index()
        board.set_active_tool('pencil')
        vp = board.view.viewport()
        point = vp.rect().center()
        QTest.mousePress(vp, Qt.LeftButton, pos=point)
        self._move_held(point + QPoint(10, 14))
        undo = next(k for k in board._shortcuts if k.key() == QKeySequence('Ctrl+Z'))
        APP.sendEvent(undo, QShortcutEvent(undo.key(), undo.id()))
        self.assertEqual(board.stack.index(), index)
        self.assertEqual(board.board_snapshot(), before)
        self._move_held(point + QPoint(50, 35))
        QTest.mouseRelease(vp, Qt.LeftButton, pos=point + QPoint(50, 35))
        self.assertEqual(board.board_snapshot(), before)
        self.assertEqual(board.active_tool, 'pencil')

    def test_import_while_pressed_without_motion_does_not_add_empty_move(self):
        board = self.board
        board.add_image(self.solid_image())
        index = board.stack.index()
        viewport = board.view.viewport()
        point = viewport.rect().center()
        QTest.mousePress(viewport, Qt.LeftButton, pos=point)
        board.add_image_async(self.solid_image('blue'), point=QPointF(340, 0))
        self.wait_imports()
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=point)
        self.assertEqual(board.stack.index(), index + 1)
        self.assertEqual(board.stack.undoText(), '加入图片')

    def test_save_during_stroke_keeps_completed_import_and_clean_state_in_sync(self):
        board = self.board
        board.add_image(self.solid_image(), point=QPointF())
        board.set_active_tool('arrow')
        viewport = board.view.viewport()
        pos = board.view.mapFromScene(QPointF(50, 50))
        path = self.base/'按住左键时保存.lumiref'
        for cancel in (True, False):
            QTest.mousePress(viewport, Qt.LeftButton, pos=pos)
            self._move_held(pos + QPoint(40, 20))
            if cancel:
                board.add_image_async(self.solid_image('green'), point=QPointF(330, 0))
            board.save_async(path)
            self.wait_imports()
            saved, _ = load_document(path)
            self.assertEqual(len(saved['items']), 2)
            self.assertFalse(saved.get('annotations'))
            if cancel:
                QTest.keyClick(board, Qt.Key_Escape)
            QTest.mouseRelease(viewport, Qt.LeftButton, pos=pos + QPoint(40, 20))
            self.assertEqual(board.stack.isClean(), cancel)
            board.set_active_tool('arrow')
        self.assertEqual(len(board.annotation_items()), 1)
        board.stack.undo()
        self.assertTrue(board.stack.isClean())
        self.assertFalse(board.annotation_items())

    def test_losing_focus_while_dragging_restores_original_and_keeps_import(self):
        from PyQt5.QtGui import QFocusEvent
        board = self.board
        image = board.add_image(self.solid_image(), name='原图', point=QPointF())
        viewport = board.view.viewport()
        point = board.view.mapFromScene(image.body.center())
        QTest.mousePress(viewport, Qt.LeftButton, pos=point)
        self._move_held(point + QPoint(30, 25))
        board.add_image_async(self.solid_image('blue'), name='新图', point=QPointF(310, 0))
        self.wait_imports()
        APP.sendEvent(board.view, QFocusEvent(QEvent.FocusOut, Qt.ActiveWindowFocusReason))
        self._move_held(point + QPoint(60, 40))
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=point + QPoint(60, 40))
        self.assertEqual({i.name: i.pos() for i in board.image_items()},
                         {'原图': QPointF(), '新图': QPointF(310, 0)})
        self.assertEqual(board.stack.undoText(), '加入图片')

    def test_delete_while_dragging_cannot_corrupt_next_import(self):
        from PyQt5.QtGui import QKeySequence, QShortcutEvent
        board = self.board
        board.add_image(self.solid_image(), name='原图', point=QPointF())
        viewport = board.view.viewport()
        point = viewport.rect().center()
        QTest.mousePress(viewport, Qt.LeftButton, pos=point)
        self._move_held(point + QPoint(20, 12))
        delete = next(k for k in board._shortcuts if k.key() == QKeySequence('Delete'))
        APP.sendEvent(delete, QShortcutEvent(delete.key(), delete.id()))
        board.add_image_async(self.solid_image('blue'), name='新图', point=QPointF(330, 0))
        self.wait_imports()
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=point + QPoint(20, 12))
        self.assertEqual([i.name for i in board.image_items()], ['新图'])
        self.assertEqual(board.stack.undoText(), '加入图片')
        board.undo()
        self.assertFalse(board.image_items())
        board.undo()
        self.assertEqual([(i.name, i.pos()) for i in board.image_items()], [('原图', QPointF())])

    def test_toolbar_history_uses_text_draft_until_commit_or_cancel(self):
        board = self.board
        board.add_image(self.solid_image(), name='底图')
        bar = board.annotation_bar
        board.begin_new_text_annotation(QPoint(20, 20), QPointF(20, 20))
        editor = board.text_editor.editor
        self.assertFalse(bar.undo_btn.isEnabled())
        QTest.keyClicks(editor, 'caption')
        self.assertTrue(bar.undo_btn.isEnabled())
        self.assertIn('文字输入', bar.undo_btn.toolTip())
        bar.undo_btn.click()
        self.assertTrue(board.text_editor.isVisible())
        self.assertEqual(editor.toPlainText(), '')
        self.assertEqual(len(board.image_items()), 1)
        self.assertFalse(bar.undo_btn.isEnabled())
        self.assertTrue(bar.redo_btn.isEnabled())
        self.assertIn('文字输入', bar.redo_btn.toolTip())
        board.add_image_async(self.solid_image('green'), name='新图', point=QPointF(300, 0))
        self.wait_imports()
        self.assertFalse(bar.undo_btn.isEnabled())
        bar.redo_btn.click()
        self.assertEqual(editor.toPlainText(), 'caption')
        self.assertFalse(bar.redo_btn.isEnabled())
        board.text_editor.commit()
        bar.undo_btn.click()
        self.assertEqual(len(board.image_items()), 2)
        self.assertFalse(board.annotation_items())
        self.assertTrue(bar.redo_btn.isEnabled())
        board.begin_new_text_annotation(QPoint(40, 40), QPointF(40, 40))
        self.assertFalse(bar.redo_btn.isEnabled())
        board.text_editor.cancel()
        self.assertTrue(bar.redo_btn.isEnabled())
        self.assertIn('添加文字标注', bar.redo_btn.toolTip())
        bar.redo_btn.click()
        self.assertEqual(board.annotation_items()[0].text, 'caption')

    def test_first_image_does_not_pan_away_from_callout_or_text_draft(self):
        board = self.board
        view = board.view
        vp = view.viewport()
        for callout in (True, False):
            with self.subTest(callout=callout):
                board._new_empty()
                board.set_active_tool('text')
                board.palette_bar.text_backdrop = 'callout' if callout else 'none'
                start = vp.rect().center()
                end = start + QPoint(45, 20) if callout else start
                original = view.mapToScene(end)
                QTest.mousePress(vp, Qt.LeftButton, pos=start)
                if not callout:
                    QTest.mouseRelease(vp, Qt.LeftButton, pos=end)
                board.add_image_async(self.solid_image('green'), point=QPointF(500, 400))
                self.wait_imports()
                if callout:
                    QTest.mouseRelease(vp, Qt.LeftButton, pos=end)
                board.text_editor.editor.setPlainText('落点')
                board.text_editor.commit()
                self.assertEqual(view.mapToScene(end), original)
                self.assertEqual(board.annotation_items()[0].start, original)

    def test_toolbar_modes_escape_and_right_click_return_to_select(self):
        self.assertEqual(self.board.active_tool, "select")
        self.assertFalse(self.board.palette_bar.isVisible())

        self.board.set_active_tool("rect")
        self.assertEqual(self.board.active_tool, "rect")
        self.assertTrue(self.board.palette_bar.isVisible())
        self.assertTrue(self.board.palette_bar.secondary_pill.isVisible())

        # Esc 退回选择模式且不关闭画布窗口
        QTest.keyClick(self.board, Qt.Key_Escape)
        APP.processEvents()
        self.assertEqual(self.board.active_tool, "select")
        self.assertTrue(self.board.isVisible())
        self.assertFalse(self.board.palette_bar.isVisible())

        # 绘制模式下右键取消并退回选择模式
        self.board.set_active_tool("arrow")
        self.assertEqual(self.board.active_tool, "arrow")
        vp = self.board.view.viewport()
        QTest.mouseClick(vp, Qt.RightButton, pos=QPoint(80, 80))
        APP.processEvents()
        self.assertEqual(self.board.active_tool, "select")

    def test_draw_all_tools_inline_multiline_text_and_eraser(self):
        self.board.view.resetTransform()
        self.board.view.centerOn(0, 0)

        # 1. Shift 正方形矩形
        self.board.set_active_tool("rect")
        self.drag_scene(QPointF(-200, -150), QPointF(-120, -100), Qt.ShiftModifier)
        rects = [a for a in self.board.annotation_items() if a.tool == "rect"]
        self.assertEqual(len(rects), 1)
        rc = QRectF(rects[0].start, rects[0].end).normalized()
        self.assertAlmostEqual(rc.width(), rc.height(), places=2)

        # 2. Shift 正圆椭圆 + 半透填充
        self.board.set_active_tool("ellipse")
        self.board.palette_bar.primary_pill.click()
        self.drag_scene(QPointF(-80, -150), QPointF(-20, -110), Qt.ShiftModifier)
        ellipses = [a for a in self.board.annotation_items() if a.tool == "ellipse"]
        self.assertEqual(len(ellipses), 1)
        self.assertTrue(ellipses[0].fill)

        # 3. 高亮框
        self.board.set_active_tool("highlight")
        self.drag_scene(QPointF(20, -150), QPointF(110, -110))

        # 4. 箭头 + 双击添加中部说明文字胶囊 + 直线模式切换
        self.board.set_active_tool("arrow")
        self.drag_scene(QPointF(-200, -40), QPointF(-60, -40))
        arrows = [a for a in self.board.annotation_items() if a.tool == "arrow"]
        self.assertEqual(len(arrows), 1)
        mid_vp = self.board.view.mapFromScene(QPointF(-130, -40))
        with patch("reference_board.QInputDialog.getText", return_value=("对齐基线", True)):
            QTest.mouseDClick(self.board.view.viewport(), Qt.LeftButton, pos=mid_vp)
        self.assertEqual(arrows[0].text, "对齐基线")

        self.board.palette_bar.primary_pill.click()
        self.assertEqual(self.board.active_tool, "line")
        self.drag_scene(QPointF(-40, -40), QPointF(60, -40), Qt.ShiftModifier)
        self.assertEqual(len([a for a in self.board.annotation_items() if a.tool == "line"]), 1)

        # 5. 画笔与荧光记号笔
        self.board.set_active_tool("pencil")
        self.drag_scene(QPointF(-200, 30), QPointF(-120, 60))
        self.board.set_active_tool("marker")
        self.drag_scene(QPointF(-90, 30), QPointF(-10, 50))

        # 6. 自增序号圆章（单击 #1 + 拖拽引线 #2）
        self.board.set_active_tool("serial")
        self.click_scene(QPointF(80, 40))
        self.drag_scene(QPointF(140, 40), QPointF(200, 90))
        serials = sorted([a for a in self.board.annotation_items() if a.tool == "serial"], key=lambda s: s.serial_num)
        self.assertEqual([s.serial_num for s in serials], [1, 2])
        self.assertFalse(serials[0].has_dual_anchors())
        self.assertTrue(serials[1].has_dual_anchors())

        # 7. 内联多行文字输入（输入数字与单字母不应误触画布单键工具切换）
        self.board.set_active_tool("text")
        self.click_scene(QPointF(-180, 110))
        self.assertTrue(self.board.text_editor.isVisible())
        QTest.keyClicks(self.board.text_editor.editor, "123vfe ")
        self.board.text_editor.editor.insertPlainText("第一行")
        QTest.keyClick(self.board.text_editor.editor, Qt.Key_Return)
        self.board.text_editor.editor.insertPlainText("第二行备注")
        self.assertEqual(self.board.active_tool, "text")
        QTest.keyClick(self.board.text_editor.editor, Qt.Key_Return, Qt.ControlModifier)
        APP.processEvents()
        self.assertFalse(self.board.text_editor.isVisible())
        texts = [a for a in self.board.annotation_items() if a.tool == "text"]
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0].text, "123vfe 第一行\n第二行备注")
        self.assertEqual(texts[0].backdrop, "blur_dark")

        total_count = len(self.board.annotation_items())
        self.assertEqual(total_count, 10)

        # 8. 橡皮擦连续擦除并一步撤销恢复
        self.board.set_active_tool("eraser")
        self.drag_scene(QPointF(-210, -130), QPointF(-100, -130))
        self.assertLess(len(self.board.annotation_items()), total_count)
        self.board.stack.undo()
        self.assertEqual(len(self.board.annotation_items()), total_count)
        self.board.stack.redo()
        self.assertLess(len(self.board.annotation_items()), total_count)

    def test_text_default_blur_dark_backdrop_blurs_and_darkens_bright_and_striped_pixels(self):
        img_item = self.board.add_image(self.striped_image(240, 160), point=QPointF(0, 0))
        self.board.view.resetTransform()
        self.board.view.centerOn(120, 80)

        # 在跨左右半区（条纹+纯白）处创建白色文字标注
        self.board.palette_bar.set_color("#ffffff")
        self.board.set_active_tool("text")
        self.click_scene(QPointF(50, 60))
        self.board.text_editor.editor.setPlainText("对比度清晰测试文字")
        self.board.text_editor.commit()
        APP.processEvents()

        ann = self.board.annotation_items()[0]
        self.assertEqual(ann.backdrop, "blur_dark")
        self.assertEqual(ann.anchor_id, img_item.uid)

        # 渲染场景局部图像以验证实时画布毛玻璃压暗与模糊平滑
        scene_rc = img_item.sceneBoundingRect()
        rendered = QImage(int(scene_rc.width()), int(scene_rc.height()), QImage.Format_ARGB32_Premultiplied)
        rendered.fill(Qt.transparent)
        self.board.scene.clearSelection()
        painter = QPainter(rendered)
        self.board.scene.render(painter, QRectF(rendered.rect()), scene_rc)
        painter.end()

        box = ann.visual_rect().adjusted(4, 3, -4, -3)
        sample_y = int(round(box.top() - scene_rc.top() + 2))  # 位于顶部内边距区，避开文字笔画

        # 右半区原本为 255 纯白，经压暗底衬后亮度显著下降
        white_x = int(round(max(135, min(box.right() - 8, 165)) - scene_rc.left()))
        darkened_px = rendered.pixelColor(white_x, sample_y)
        self.assertLess(darkened_px.lightness(), 135)

        # 左半区原本为 0/255 交替跳变条纹，经高斯模糊+压暗后相邻像素差大幅平滑
        stripe_start_x = int(round(max(10, box.left() + 8) - scene_rc.left()))
        diffs = [
            abs(rendered.pixelColor(x + 1, sample_y).red() - rendered.pixelColor(x, sample_y).red())
            for x in range(stripe_start_x, stripe_start_x + 16)
        ]
        self.assertLess(max(diffs), 60)

        # 在选择模式下点击文字，切换底衬三态并支持撤销
        self.board.set_active_tool("select")
        ann.setSelected(True)
        APP.processEvents()
        self.assertTrue(self.board.palette_bar.isVisible())
        self.board.palette_bar.primary_pill.click()
        self.assertEqual(ann.backdrop, "solid")
        self.board.palette_bar.primary_pill.click()
        self.assertEqual(ann.backdrop, "none")
        self.board.stack.undo()
        self.assertEqual(self.board.annotation_items()[0].backdrop, "solid")
        self.board.stack.undo()
        self.assertEqual(self.board.annotation_items()[0].backdrop, "blur_dark")

    def test_live_backdrop_reads_local_visible_images_in_layer_order(self):
        self.board.add_image(self.solid_image('red', 120, 100), point=QPointF())
        upper = self.board.add_image(self.solid_image('blue', 120, 100), point=QPointF(10, 10))
        self.board.add_image(self.solid_image('green', 120, 100), point=QPointF(500, 500))
        region = QRectF(30, 30, 35, 25)
        without_full_scan = patch.object(self.board, 'image_items', side_effect=AssertionError('底衬不应遍历整张画布'))
        with without_full_scan:
            signature, image = self.board._sample_canvas_backdrop(region)
            self.assertEqual(image.pixelColor(image.rect().center()), QColor('blue'))
            self.assertEqual(self.board._sample_canvas_backdrop(region, signature), (signature, None))
            _, below = self.board._sample_canvas_backdrop(region, under=upper.zValue())
            self.assertEqual(below.pixelColor(below.rect().center()), QColor('red'))
            upper.setVisible(False)
            hidden, image = self.board._sample_canvas_backdrop(region, signature)
            self.assertNotEqual(hidden, signature)
            self.assertEqual(image.pixelColor(image.rect().center()), QColor('red'))
            upper.setVisible(True)
            upper.setPos(300, 0)
            self.assertEqual(self.board._sample_canvas_backdrop(region, hidden), (hidden, None))

    def test_later_frosted_rect_backdrop_stays_below_existing_text(self):
        self.board.add_image(self.solid_image("white", 240, 160), point=QPointF(0, 0))
        self.board.view.resetTransform()
        self.board.view.centerOn(120, 80)

        # 先写亮黄色无底衬文字
        self.board.palette_bar.set_color("#ffd60a")
        self.board.palette_bar.text_backdrop = "none"
        self.board.set_active_tool("text")
        self.click_scene(QPointF(40, 55))
        self.board.text_editor.editor.setPlainText("前景文字")
        self.board.text_editor.commit()

        # 后补一块模糊压暗矩形底板覆盖同一区域
        self.board.set_active_tool("rect")
        self.board.palette_bar.secondary_pill.click()
        self.assertTrue(self.board.palette_bar.rect_blur_backdrop)
        self.drag_scene(QPointF(20, 35), QPointF(180, 110))

        text_ann = next(a for a in self.board.annotation_items() if a.tool == "text")
        rect_ann = next(a for a in self.board.annotation_items() if a.tool == "rect")
        self.assertEqual(rect_ann.backdrop, "blur_dark")
        self.assertGreaterEqual(rect_ann.zValue(), BACKDROP_RECT_Z_BASE)
        self.assertLess(rect_ann.zValue(), ANNOTATION_Z_BASE)
        self.assertGreater(text_ann.zValue(), rect_ann.zValue())

        out_path = self.base / "layered_backdrop.png"
        self.assertTrue(self.board.export_to(out_path))
        self.wait_export()
        out_img = QImage(str(out_path))
        # 导出图中矩形内部应能找到未被底板压暗遮盖的高饱和亮黄色文字像素
        has_bright_yellow = any(
            out_img.pixelColor(x, y).red() > 220
            and out_img.pixelColor(x, y).green() > 185
            and out_img.pixelColor(x, y).blue() < 60
            for y in range(35, 105)
            for x in range(35, 160)
        )
        self.assertTrue(has_bright_yellow)

    def test_anchor_following_drag_multiselect_resize_wheel_and_arrange(self):
        img_a = self.board.add_image(self.solid_image("red", 200, 120), point=QPointF(0, 0))
        img_b = self.board.add_image(self.solid_image("blue", 200, 120), point=QPointF(300, 0))
        self.board.fit_all()

        # 在 img_a 内画框，跨 img_a -> img_b 画箭头，空白处放自由序号
        self.board.set_active_tool("rect")
        self.drag_scene(QPointF(20, 20), QPointF(100, 80))
        self.board.set_active_tool("arrow")
        self.drag_scene(QPointF(150, 60), QPointF(350, 60))
        self.board.set_active_tool("serial")
        self.click_scene(QPointF(0, -180))
        self.board.set_active_tool("select")

        rect_ann = next(a for a in self.board.annotation_items() if a.tool == "rect")
        arrow_ann = next(a for a in self.board.annotation_items() if a.tool == "arrow")
        free_ann = next(a for a in self.board.annotation_items() if a.tool == "serial")
        self.assertEqual(rect_ann.anchor_id, img_a.uid)
        self.assertEqual(arrow_ann.anchor_id, img_a.uid)
        self.assertEqual(arrow_ann.end_anchor_id, img_b.uid)
        self.assertEqual(free_ann.anchor_id, "")

        # 1. 拖动 img_a：框跟随平移，跨图箭头仅起点跟随，终点仍钉在 img_b 上
        orig_rect_start = QPointF(rect_ann.start)
        orig_arrow_start = QPointF(arrow_ann.start)
        orig_arrow_end = QPointF(arrow_ann.end)
        orig_free_start = QPointF(free_ann.start)
        orig_img_a = QPointF(img_a.pos())
        self.board.scene.clearSelection()
        self.drag_scene(QPointF(140, 100), QPointF(190, 140))
        delta = img_a.pos() - orig_img_a
        self.assertGreater(abs(delta.x()), 10)
        self.assertAlmostEqual(rect_ann.start.x(), orig_rect_start.x() + delta.x(), places=2)
        self.assertAlmostEqual(rect_ann.start.y(), orig_rect_start.y() + delta.y(), places=2)
        self.assertAlmostEqual(arrow_ann.start.x(), orig_arrow_start.x() + delta.x(), places=2)
        self.assertAlmostEqual(arrow_ann.end.x(), orig_arrow_end.x(), places=2)
        self.assertAlmostEqual(free_ann.start.x(), orig_free_start.x(), places=4)
        self.assertAlmostEqual(free_ann.start.y(), orig_free_start.y(), places=4)

        # 2. 同时多选 img_a 与其附着 rect_ann 一起拖动：严禁产生双倍位移
        pre_multi_img = QPointF(img_a.pos())
        pre_multi_rect = QPointF(rect_ann.start)
        self.board.scene.clearSelection()
        img_a.setSelected(True)
        rect_ann.setSelected(True)
        self.drag_scene(img_a.sceneBoundingRect().center(), img_a.sceneBoundingRect().center() + QPointF(40, 30))
        d2 = img_a.pos() - pre_multi_img
        self.assertGreater(abs(d2.x()), 10)
        self.assertAlmostEqual(rect_ann.start.x() - pre_multi_rect.x(), d2.x(), places=2)
        self.assertAlmostEqual(rect_ann.start.y() - pre_multi_rect.y(), d2.y(), places=2)

        # 3. Ctrl + 滚轮缩放 img_a：附着框相对位置与线宽等比缩放
        self.board.scene.clearSelection()
        img_a.setSelected(True)
        rel_before = (rect_ann.start - img_a.pos()) / img_a.scale()
        vp = self.board.view.viewport()
        pos_f = QPointF(vp.rect().center())
        APP.sendEvent(vp, QWheelEvent(pos_f, pos_f, QPoint(), QPoint(0, 120), Qt.NoButton, Qt.ControlModifier, Qt.NoScrollPhase, False))
        rel_after = (rect_ann.start - img_a.pos()) / img_a.scale()
        self.assertAlmostEqual(rel_before.x(), rel_after.x(), places=2)
        self.assertAlmostEqual(rel_before.y(), rel_after.y(), places=2)

        # 4. 智能排列：附着框与跨图箭头保持各自图片相对锚点
        self.board.scene.clearSelection()
        self.board.arrange()
        rel_arranged = (rect_ann.start - img_a.pos()) / img_a.scale()
        self.assertAlmostEqual(rel_before.x(), rel_arranged.x(), places=2)
        self.assertAlmostEqual(rel_before.y(), rel_arranged.y(), places=2)
        self.assertTrue(img_b.sceneBoundingRect().contains(arrow_ann.end))

        # 5. 从上边线中点移动整框，四角用于缩放。换图后尺寸不变，锚点改绑。
        self.board.scene.clearSelection()
        rect_ann.setSelected(True)
        bounds = QRectF(rect_ann.start, rect_ann.end).normalized()
        grip = QPointF(bounds.center().x(), bounds.top())
        self.drag_scene(grip, grip + img_b.sceneBoundingRect().center() - bounds.center())
        moved = QRectF(rect_ann.start, rect_ann.end).normalized()
        self.assertAlmostEqual(moved.width(), bounds.width(), places=3)
        self.assertAlmostEqual(moved.height(), bounds.height(), places=3)
        self.assertTrue(img_b.sceneBoundingRect().contains(moved.center()))
        self.assertEqual(rect_ann.anchor_id, img_b.uid)

    def test_drag_group_back_to_origin_restores_cross_image_arrow(self):
        a = self.board.add_image(self.solid_image('red'), point=QPointF())
        b = self.board.add_image(self.solid_image('blue'), point=QPointF(260, 0))
        self.board.select_all()
        self.assertTrue(self.board.group_selected('参考图'))
        outside = self.board.add_image(self.solid_image('green'), point=QPointF(0, 360))
        self.board.fit_all()
        self.board.set_active_tool('arrow')
        self.drag_scene(a.mapToScene(QPointF(40, 40)), QPointF(40, 390))
        self.board.set_active_tool('select')
        arrow = self.board.annotation_items()[0]
        self.assertEqual(arrow.anchor_id, a.uid)
        self.assertEqual(arrow.end_anchor_id, outside.uid)

        before = self.board.board_snapshot()
        history = self.board.stack.index()
        frame = group_frame([a, b])
        view = self.board.view
        viewport = view.viewport()
        start = view.mapFromScene(QPointF(frame.center().x(), frame.top() + 15))
        moved = start + QPoint(55, 35)
        QTest.mousePress(viewport, Qt.LeftButton, pos=start)
        APP.sendEvent(viewport, QMouseEvent(QEvent.MouseMove, moved, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        moved_arrow = arrow.state()
        APP.sendEvent(viewport, QMouseEvent(QEvent.MouseMove, start, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        returned = self.board.board_snapshot()
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=start)
        self.assertNotEqual(moved_arrow['start'], before['annotations'][0]['start'])
        self.assertEqual(moved_arrow['end'], before['annotations'][0]['end'])
        self.assertEqual(returned, before)
        self.assertEqual(self.board.stack.index(), history)

    def test_resize_image_back_to_original_restores_annotation_geometry_and_stroke(self):
        image = self.board.add_image(self.solid_image('red'), point=QPointF())
        self.board.fit_all()
        self.board.set_active_tool('rect')
        self.drag_scene(QPointF(20, 20), QPointF(100, 80))
        self.board.set_active_tool('select')
        annotation = self.board.annotation_items()[0]
        self.assertEqual(annotation.anchor_id, image.uid)
        self.board.scene.clearSelection()
        image.setSelected(True)

        before = self.board.board_snapshot()
        history = self.board.stack.index()
        view = self.board.view
        viewport = view.viewport()
        start = view.mapFromScene(image.mapToScene(image.body.bottomRight()))
        QTest.mousePress(viewport, Qt.LeftButton, pos=start)
        moved = start + QPoint(80, 0)
        APP.sendEvent(viewport, QMouseEvent(QEvent.MouseMove, moved, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        enlarged_width = annotation.width
        enlarged_scale = image.scale()
        APP.sendEvent(viewport, QMouseEvent(QEvent.MouseMove, start, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        returned = self.board.board_snapshot()
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=start)
        self.assertGreater(enlarged_width, before['annotations'][0]['width'])
        self.assertGreater(enlarged_scale, before['items'][0]['scale'])
        self.assertEqual(returned, before)
        self.assertEqual(self.board.stack.index(), history)

    def test_delete_host_image_cascades_single_anchor_and_preserves_cross_arrow_with_undo(self):
        img_a = self.board.add_image(self.solid_image("red", 180, 120), point=QPointF(0, 0))
        img_b = self.board.add_image(self.solid_image("blue", 180, 120), point=QPointF(260, 0))
        self.board.fit_all()

        self.board.set_active_tool("rect")
        self.drag_scene(QPointF(20, 20), QPointF(80, 70))
        self.board.set_active_tool("arrow")
        self.drag_scene(QPointF(120, 60), QPointF(300, 60))
        self.board.set_active_tool("select")

        self.board.scene.clearSelection()
        img_a.setSelected(True)
        self.board.delete_selected()

        # 仅附着在 img_a 上的矩形随图片一并移除；跨图箭头保留并清空起点锚点
        self.assertEqual(len(self.board.image_items()), 1)
        self.assertEqual(len(self.board.annotation_items()), 1)
        surviving_arrow = self.board.annotation_items()[0]
        self.assertEqual(surviving_arrow.tool, "arrow")
        self.assertEqual(surviving_arrow.anchor_id, "")
        self.assertEqual(surviving_arrow.end_anchor_id, img_b.uid)

        # 一次撤销完整恢复图片、附着矩形与跨图箭头双锚点
        self.board.stack.undo()
        self.assertEqual(len(self.board.image_items()), 2)
        self.assertEqual(len(self.board.annotation_items()), 2)
        restored_arrow = next(a for a in self.board.annotation_items() if a.tool == "arrow")
        self.assertEqual(restored_arrow.anchor_id, img_a.uid)
        self.assertEqual(restored_arrow.end_anchor_id, img_b.uid)

    def test_lumiref_v3_save_load_session_restore_and_validation(self):
        img = self.board.add_image(self.solid_image("green", 200, 140), point=QPointF(10, 20))
        # 无标注、无分组时仍保持 v1 兼容
        self.assertEqual(self.board.document()["version"], 1)

        self.board.set_active_tool("text")
        self.click_scene(QPointF(30, 50))
        self.board.text_editor.editor.setPlainText("持久化测试\n第二行")
        self.board.text_editor.commit()
        self.board.set_active_tool("arrow")
        self.drag_scene(QPointF(20, 30), QPointF(150, 100))

        expected_anns = self.board.annotation_states()
        doc = self.board.document()
        self.assertEqual(doc["version"], 3)
        self.assertEqual(len(doc["annotations"]), 2)

        proj_path = self.base / "annotated.lumiref"
        self.board.save_to(proj_path)
        loaded_doc, _ = load_document(proj_path)
        self.assertEqual(loaded_doc["version"], 3)
        self.assertEqual(loaded_doc["annotations"], expected_anns)

        # 关闭会话后重新打开自动恢复标注与锚点
        self.board.done(0)
        self.wait_imports()
        self.assertEqual(len(self.board.annotation_items()), 0)
        self.board.ensure_loaded()
        self.wait_imports()
        self.assertEqual(self.board.annotation_states(), expected_anns)
        self.assertEqual(self.board.annotation_items()[0].anchor_id, img.uid)

        # 非法标注字段必须被严格拦截
        bad_doc = copy.deepcopy(self.board.document())
        bad_doc["annotations"][0]["backdrop"] = "invalid_mode"
        with self.assertRaisesRegex(ValueError, "背景底"):
            save_document(self.base / "bad.lumiref", bad_doc, self.board.assets)

        bad_color_doc = copy.deepcopy(self.board.document())
        bad_color_doc["annotations"][0]["color"] = "red"
        with self.assertRaisesRegex(ValueError, "颜色"):
            save_document(self.base / "bad2.lumiref", bad_color_doc, self.board.assets)

    def test_export_selected_includes_attached_annotations_at_hd_density_and_standalone_annotations(self):
        # 1600x1000 大图（画布显示宽 400 -> 导出自动 4x 密度）+ 远端未选中图片
        hd_img = QImage(1600, 1000, QImage.Format_ARGB32)
        hd_img.fill(QColor("#ffffff"))
        target = self.board.add_image(hd_img, point=QPointF(0, 0))
        self.board.add_image(self.solid_image("green", 200, 200), point=QPointF(5000, 5000))
        self.board.view.resetTransform()
        self.board.view.centerOn(200, 125)

        self.board.palette_bar.set_color("#ff3b30")
        self.board.set_active_tool("arrow")
        self.drag_scene(QPointF(40, 60), QPointF(220, 60))
        self.board.set_active_tool("text")
        self.click_scene(QPointF(50, 120))
        self.board.text_editor.editor.setPlainText("高清标注导出")
        self.board.text_editor.commit()
        self.board.set_active_tool("select")

        # 仅选中主参考图（不手动多选标注），导出选中图片也应自动带上其附着标注
        self.board.scene.clearSelection()
        target.setSelected(True)
        out_selected = self.base / "selected_with_ann.png"
        self.assertTrue(self.board.export_to(out_selected, selected_only=True))
        self.wait_export()
        exported = QImage(str(out_selected))
        self.assertEqual((exported.width(), exported.height()), (1600, 1000))
        # 4x 密度下 (130, 60) -> (520, 240) 应为鲜明红色箭头像素
        arrow_px = exported.pixelColor(520, 240)
        self.assertGreater(arrow_px.red(), 220)
        self.assertLess(arrow_px.green(), 80)
        # 4x 密度下文字背景底区域应被压暗（不再是 255 纯白）
        bd_px = exported.pixelColor(220, 495)
        self.assertLess(bd_px.lightness(), 150)

        # 纯标注无图片画布也可单独导出 PNG
        self.board._new_empty()
        self.board.set_active_tool("serial")
        self.click_scene(QPointF(0, 0))
        pure_ann_out = self.base / "pure_ann.png"
        self.assertTrue(self.board.export_to(pure_ann_out))
        self.wait_export()
        pure_img = QImage(str(pure_ann_out))
        self.assertFalse(pure_img.isNull())
        self.assertGreater(pure_img.width(), 20)

    def test_handle_drag_and_double_click_text_reedit(self):
        img_a = self.board.add_image(self.solid_image("red", 200, 140), point=QPointF(0, 0))
        img_b = self.board.add_image(self.solid_image("blue", 200, 140), point=QPointF(280, 0))
        self.board.view.resetTransform()
        self.board.view.centerOn(220, 70)

        self.board.set_active_tool("arrow")
        self.drag_scene(QPointF(50, 60), QPointF(160, 60))
        arrow = self.board.annotation_items()[0]
        self.assertEqual(arrow.anchor_id, img_a.uid)
        self.assertEqual(arrow.end_anchor_id, img_a.uid)

        # 在选择模式下拖拽箭头终点控制柄到 img_b 上，终点锚点自动重绑到 img_b
        self.board.set_active_tool("select")
        arrow.setSelected(True)
        self.drag_scene(arrow.end, QPointF(340, 70))
        self.assertEqual(arrow.anchor_id, img_a.uid)
        self.assertEqual(arrow.end_anchor_id, img_b.uid)
        self.board.stack.undo()
        restored = self.board.annotation_items()[0]
        self.assertEqual(restored.end_anchor_id, img_a.uid)

        # 添加文字并在选择模式下双击原位再次编辑
        self.board.set_active_tool("text")
        self.click_scene(QPointF(40, 100))
        self.board.text_editor.editor.setPlainText("初始文案")
        self.board.text_editor.commit()
        self.board.set_active_tool("select")
        txt = next(a for a in self.board.annotation_items() if a.tool == "text")
        vp_pt = self.board.view.mapFromScene(txt.visual_rect().center())
        QTest.mouseDClick(self.board.view.viewport(), Qt.LeftButton, pos=vp_pt)
        APP.processEvents()
        self.assertTrue(self.board.text_editor.isVisible())
        self.board.text_editor.editor.setPlainText("更新后的文案")
        self.board.text_editor.commit()
        self.assertEqual(txt.text, "更新后的文案")
        self.board.stack.undo()
        txt_after_undo = next(a for a in self.board.annotation_items() if a.tool == "text")
        self.assertEqual(txt_after_undo.text, "初始文案")

    @patch('ui_theme._scale_cache', 1.0)
    def test_zoomed_hd_banner_16px_text_matches_visual_screen_size_and_allows_small_sizes(self):
        """复现大图适应放大（约 3.2x 视图缩放）场景：16px 文字实际屏幕渲染高度与设定一致，且可调小至 10px~12px。"""
        import numpy as np

        self.board.resize(1400, 820)
        APP.processEvents()
        banner = QImage(1920, 600, QImage.Format_ARGB32)
        banner.fill(QColor("#ffffff"))
        self.board.add_image(banner, point=QPointF(0, 0))
        self.board.fit_all()
        APP.processEvents()

        zoom = self.board.view.transform().m11()
        self.assertGreater(zoom, 2.8)  # 400 场景宽在 1400 宽视口中适应放大超过 3x

        # 先把矩形粗细设为 2px，再切到文字工具：文字字号应保持独立默认 16px，不被矩形线宽带乱
        self.board.set_active_tool("rect")
        self.board.palette_bar._size_btns[2].click()
        self.assertEqual(self.board.palette_bar.width_badge.text(), "2px")
        self.drag_scene(QPointF(40, 20), QPointF(130, 42))

        self.board.set_active_tool("text")
        self.assertEqual(self.board.palette_bar.current_font_size, 16)
        self.assertEqual(self.board.palette_bar.width_badge.text(), "16px")

        # 支持点小圆点切到 12px、滚轮继续下调到 10px（不再锁死 >= 16）
        self.board.palette_bar._size_btns[2].click()
        self.assertEqual(self.board.palette_bar.current_font_size, 12)
        self.assertEqual(self.board.palette_bar.width_badge.text(), "12px")
        for _ in range(4):
            pos_f = QPointF(self.board.palette_bar.rect().center())
            APP.sendEvent(
                self.board.palette_bar,
                QWheelEvent(pos_f, pos_f, QPoint(), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False),
            )
        self.assertEqual(self.board.palette_bar.current_font_size, 10)
        self.assertEqual(self.board.palette_bar.width_badge.text(), "10px")

        # 切回标准 16px 并在右侧输入红色 "FFE6C1"
        self.board.palette_bar._size_btns[4].click()
        self.assertEqual(self.board.palette_bar.width_badge.text(), "16px")
        self.board.palette_bar.set_color("#ff453a")
        self.click_scene(QPointF(260, 40))
        self.assertTrue(self.board.text_editor.isVisible())
        self.assertEqual(self.board.text_editor.editor.font().pixelSize(), 16)
        self.board.text_editor.editor.setPlainText("FFE6C1")
        self.board.text_editor.commit()
        APP.processEvents()

        txt = next(a for a in self.board.annotation_items() if a.tool == "text")
        # 场景字号已按当前视图缩放率换算，保证屏幕视觉尺寸就是 16px（而非 16 * 3.3 = 53px）
        self.assertAlmostEqual(txt.font_size * zoom, 16.0, places=2)

        # 按当前 3.3x 视图实际缩放率渲染到屏幕像素缓冲区，实测红色字墨像素高度与底衬总高度
        raw_box_rc = self.board.view.mapFromScene(txt.visual_rect()).boundingRect()
        screen_vis_rc = raw_box_rc.adjusted(-6, -6, 6, 6)
        vp_shot = QImage(screen_vis_rc.width(), screen_vis_rc.height(), QImage.Format_ARGB32_Premultiplied)
        vp_shot.fill(Qt.white)
        self.board.scene.clearSelection()
        painter = QPainter(vp_shot)
        src_scene_rc = self.board.view.mapToScene(screen_vis_rc).boundingRect()
        self.board.scene.render(painter, QRectF(vp_shot.rect()), src_scene_rc)
        painter.end()

        ptr = vp_shot.bits()
        ptr.setsize(vp_shot.byteCount())
        arr = np.frombuffer(ptr, dtype=np.uint8).reshape((vp_shot.height(), vp_shot.width(), 4))
        # BGRA 中 R > 180 且 B < 90 的像素即为红色文字笔画
        red_rows = np.where((arr[:, :, 2] > 180) & (arr[:, :, 0] < 90))[0]
        ink_h_px = int(red_rows.max() - red_rows.min() + 1)
        self.assertGreaterEqual(ink_h_px, 11)
        self.assertLessEqual(ink_h_px, 17)  # 16px 字号大写字母真实笔画高度约 12~15px，绝不膨胀到 40~55px
        self.assertLessEqual(raw_box_rc.height(), 34)  # 含毛玻璃底衬实际屏幕高度约 26~31px，紧凑干练

        # 在选择模式下重新点选该文字，调色栏仍准确回显 "16px"；高倍缩放至 6x 保存 .lumiref 也通过校验
        self.board.set_active_tool("select")
        txt.setSelected(True)
        APP.processEvents()
        self.assertEqual(self.board.palette_bar.width_badge.text(), "16px")

        self.board.view.resetTransform()
        self.board.view.scale(6.0, 6.0)
        self.board.set_active_tool("text")
        self.board.palette_bar.set_font_size(12)
        self.click_scene(QPointF(200, 75))
        self.board.text_editor.editor.setPlainText("高倍微字")
        self.board.text_editor.commit()
        hi_zoom_path = self.base / "hi_zoom.lumiref"
        self.board.save_to(hi_zoom_path)
        loaded_doc, _ = load_document(hi_zoom_path)
        self.assertEqual(len(loaded_doc["annotations"]), 3)

    def test_wheel_zoom_stays_locked_to_mouse_cursor_across_tools_and_fit(self):
        """无论是刚执行完适应、未移动鼠标，还是处于标注工具模式，滚轮缩放始终严格以鼠标光标处场景点为中心且连续多步零累积漂移。"""
        self.board.resize(1280, 800)
        APP.processEvents()
        self.board.add_image(self.solid_image("red", 1600, 900), point=QPointF(0, 0))
        self.board.fit_all()
        APP.processEvents()

        viewport = self.board.view.viewport()
        cursor_pt = QPointF(940.0, 175.0)  # 明显偏离视口中心的右上区域

        for tool_mode in ("select", "rect", "arrow", "text"):
            self.board.set_active_tool(tool_mode)
            inv_tf, ok = self.board.view.viewportTransform().inverted()
            self.assertTrue(ok)
            expected_scene = inv_tf.map(cursor_pt)

            for delta_y in (120, 120, 120, -120, -120, -120):
                APP.sendEvent(
                    viewport,
                    QWheelEvent(cursor_pt, cursor_pt, QPoint(), QPoint(0, delta_y), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False),
                )
                proj_vp = self.board.view.viewportTransform().map(expected_scene)
                self.assertLessEqual(abs(proj_vp.x() - cursor_pt.x()), 1.0)
                self.assertLessEqual(abs(proj_vp.y() - cursor_pt.y()), 1.0)

    def test_callout_bubble_drag_create_contrast_independent_handles_anchor_and_export(self):
        """气泡引线底：按住目标拖向页边落框、白/深自适应文字对比度、框体与尖角独立拖动、页边跨界锚点跟随与 4x 高清导出。"""
        import math
        import numpy as np
        from reference_annotations import callout_text_color

        # 对比度规则：红/蓝/绿等中深色底 -> 纯白字，亮黄/纯白浅色底 -> 深灰黑字
        self.assertEqual(callout_text_color(QColor("#ff453a")).name(), "#ffffff")
        self.assertEqual(callout_text_color(QColor("#0a84ff")).name(), "#ffffff")
        self.assertEqual(callout_text_color(QColor("#ffd60a")).name(), "#1c1c1e")
        self.assertEqual(callout_text_color(QColor("#ffffff")).name(), "#1c1c1e")

        self.board.resize(1280, 800)
        APP.processEvents()
        hd_img = QImage(1600, 1000, QImage.Format_ARGB32)
        hd_img.fill(QColor("#2c3e50"))  # 深蓝灰底图（400x250 场景尺寸）
        img_item = self.board.add_image(hd_img, point=QPointF(0, 0))
        self.board.view.resetTransform()
        self.board.view.centerOn(240, 130)
        APP.processEvents()

        # 切换到文字工具 -> 点击右侧「气泡引线底」胶囊
        self.board.set_active_tool("text")
        self.assertTrue(self.board.palette_bar.secondary_pill.isVisible())
        self.board.palette_bar.secondary_pill.click()
        self.assertEqual(self.board.palette_bar.text_backdrop, "callout")
        self.board.palette_bar.set_color("#ff453a")

        # 从图片内部目标点 (60, 50) 按住拖到图片右侧外部留白 (435, 110) 松手输入 "#FFFFFF"
        target_pt = QPointF(60.0, 50.0)
        bubble_pt = QPointF(435.0, 110.0)
        self.drag_scene(target_pt, bubble_pt)
        self.assertTrue(self.board.text_editor.isVisible())
        self.board.text_editor.editor.setPlainText("#FFFFFF")
        self.board.text_editor.commit()
        APP.processEvents()

        callout = self.board.annotation_items()[0]
        self.assertEqual(callout.backdrop, "callout")
        self.assertAlmostEqual(callout.end.x(), target_pt.x(), delta=1.5)
        self.assertAlmostEqual(callout.end.y(), target_pt.y(), delta=1.5)
        self.assertAlmostEqual(callout.start.x(), bubble_pt.x(), delta=1.5)
        self.assertAlmostEqual(callout.start.y(), bubble_pt.y(), delta=1.5)
        # 即使气泡框在图片右侧外部留白，因尖角指在 img_item 内，两端均自动绑定 img_item
        self.assertEqual(callout.anchor_id, img_item.uid)
        self.assertEqual(callout.end_anchor_id, img_item.uid)

        # 在选择模式下单独拖动气泡框本体 -> 气泡移动，尖角仍严格锁死在原目标点 (60, 50)
        self.board.set_active_tool("select")
        box, _, _ = callout.callout_box_and_tip()
        moved_bubble_center = box.center() + QPointF(20.0, 35.0)
        self.drag_scene(box.center(), moved_bubble_center)
        self.assertAlmostEqual(callout.start.x(), bubble_pt.x() + 20.0, delta=2.0)
        self.assertAlmostEqual(callout.start.y(), bubble_pt.y() + 35.0, delta=2.0)
        self.assertAlmostEqual(callout.end.x(), target_pt.x(), delta=1.5)
        self.assertAlmostEqual(callout.end.y(), target_pt.y(), delta=1.5)

        # 单独拖动尖角控制圆点 -> 尖角改指新目标 (110, 80)，气泡框本体保持不动
        saved_start = QPointF(callout.start)
        new_tip = QPointF(110.0, 80.0)
        self.drag_scene(callout.end, new_tip)
        self.assertAlmostEqual(callout.end.x(), new_tip.x(), delta=2.0)
        self.assertAlmostEqual(callout.end.y(), new_tip.y(), delta=2.0)
        self.assertAlmostEqual(callout.start.x(), saved_start.x(), delta=0.5)
        self.assertAlmostEqual(callout.start.y(), saved_start.y(), delta=0.5)

        # 拖动底层参考图片 (+50, +30) -> 页边外部的气泡框与图内的尖角同步跟随参考图移动
        before = self.board.board_snapshot()
        before_tf = self.board._image_transform_map()
        before_anns = {a["id"]: a for a in before["annotations"]}
        img_item.setPos(50.0, 30.0)
        from reference_annotations import sync_annotations_with_image_transforms

        sync_annotations_with_image_transforms(before_tf, self.board._image_transform_map(), before_anns, self.board.annotation_items())
        self.assertAlmostEqual(callout.start.x(), saved_start.x() + 50.0, delta=1.0)
        self.assertAlmostEqual(callout.end.x(), new_tip.x() + 50.0, delta=1.0)

        # 切到文字工具并切回「模糊压暗底」画一条普通文字，再选中它一键切换为「气泡引线底」
        self.board.set_active_tool("text")
        self.board.palette_bar.secondary_pill.click()  # 切回模糊压暗底
        self.assertEqual(self.board.palette_bar.text_backdrop, "blur_dark")
        self.click_scene(QPointF(120.0, 160.0))
        self.board.text_editor.editor.setPlainText("字号 24px")
        self.board.text_editor.commit()
        plain_txt = [a for a in self.board.annotation_items() if a.text == "字号 24px"][0]
        self.assertEqual(plain_txt.backdrop, "blur_dark")

        self.board.set_active_tool("select")
        self.board.scene.clearSelection()
        plain_txt.setSelected(True)
        APP.processEvents()
        self.board.palette_bar.secondary_pill.click()
        self.assertEqual(plain_txt.backdrop, "callout")
        self.assertGreater(math.hypot(plain_txt.end.x() - plain_txt.start.x(), plain_txt.end.y() - plain_txt.start.y()), 5.0)

        proj_file = self.base / "callout_spec.lumiref"
        self.board.save_to(proj_file)
        loaded_doc, _ = load_document(proj_file)
        self.assertEqual([a["backdrop"] for a in loaded_doc["annotations"]], ["callout", "callout"])

        # 导出选中图片（包含伸出图片右边界的页边配置气泡，完整不裁边，且气泡内有红色底与纯白文字像素）
        self.board.scene.clearSelection()
        img_item.setSelected(True)
        png_out = self.base / "callout_export.png"
        self.assertTrue(self.board.export_to(png_out, selected_only=True))
        self.wait_export()
        exported = QImage(str(png_out))
        self.assertGreater(exported.width(), 1650)  # 页边气泡已自动计入导出包围盒扩展宽度
        ptr = exported.bits()
        ptr.setsize(exported.byteCount())
        arr = np.frombuffer(ptr, dtype=np.uint8).reshape((exported.height(), exported.width(), 4))
        # 右侧页边气泡区域（x > 1600）存在高饱和红色气泡像素与纯白文字像素
        margin_slice = arr[:, 1605:, :]
        has_coral_red = np.any((margin_slice[:, :, 2] > 220) & (margin_slice[:, :, 1] < 100) & (margin_slice[:, :, 3] > 220))
        has_white_text = np.any((margin_slice[:, :, 0] > 235) & (margin_slice[:, :, 1] > 235) & (margin_slice[:, :, 2] > 235))
        self.assertTrue(bool(has_coral_red))
        self.assertTrue(bool(has_white_text))

    def test_inline_text_editor_fits_asset_name_without_clipping(self):
        import math
        from PyQt5.QtGui import QFontMetricsF
        popup = self.board.text_editor
        popup.open_at(QPoint(200, 150), 'img_AvatarFrame_97', '#ff453a', 28, 'callout')
        APP.processEvents()
        text_width = QFontMetricsF(popup.editor.font()).horizontalAdvance(popup.editor.toPlainText())
        needed = math.ceil(text_width + 2*popup.editor.document().documentMargin() + popup.editor.cursorWidth())
        self.assertGreaterEqual(popup.editor.viewport().width(), needed)
        self.assertEqual(popup.editor.horizontalScrollBar().value(), 0)

    def test_inline_text_editor_short_input_has_no_fixed_wide_empty_box(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), '5', '#ff453a', 28, 'callout')
        APP.processEvents()
        self.assertLess(popup.width(), 80)
        self.assertEqual(popup.editor.verticalScrollBar().maximum(), 0)
        self.assertTrue(popup.rect().contains(popup.editor.geometry()))

    def test_inline_text_editor_grows_past_old_width_cap_before_wrapping(self):
        self.board.resize(1400, self.board.height())
        APP.processEvents()
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), 'W' * 27, '#ff453a', 28, 'callout')
        APP.processEvents()
        self.assertGreater(popup.width(), 640)
        self.assertEqual(popup.editor.document().firstBlock().layout().lineCount(), 1)
        self.assertEqual(popup.editor.verticalScrollBar().maximum(), 0)

    def test_inline_text_editor_typing_expands_without_stale_wrapping(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), '5', '#ff453a', 28, 'callout')
        APP.processEvents()
        initial_height = popup.height()
        QTest.keyClicks(popup.editor, '678901234567890')
        APP.processEvents()
        self.assertEqual(popup.height(), initial_height)
        self.assertEqual(popup.editor.document().firstBlock().layout().lineCount(), 1)
        self.assertEqual(popup.editor.verticalScrollBar().value(), 0)
        self.assertFalse(popup.editor.verticalScrollBar().isVisible())
        for _ in range(15):
            QTest.keyClick(popup.editor, Qt.Key_Backspace)
        APP.processEvents()
        self.assertLess(popup.width(), 80)
        self.assertEqual(popup.editor.toPlainText(), '5')

    def test_inline_text_editor_sizes_uncommitted_ime_text(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), '', '#ff453a', 28, 'callout')
        APP.processEvents()
        small_width = popup.width()
        APP.sendEvent(popup.editor, QInputMethodEvent("sa'ke'la'mei'tuo", []))
        APP.processEvents()
        self.assertGreater(popup.width(), small_width + 100)
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.editor.toPlainText(), '')
        self.assertEqual(popup.editor.document().firstBlock().layout().lineCount(), 1)
        event = QInputMethodEvent()
        event.setCommitString('萨克拉门托')
        APP.sendEvent(popup.editor, event)
        APP.processEvents()
        self.assertEqual(popup.editor.toPlainText(), '萨克拉门托')
        self.assertEqual(popup.editor.document().firstBlock().layout().preeditAreaText(), '')
        self.assertTrue(popup.isVisible())

    def test_inline_text_editor_ime_in_middle_preserves_suffix_and_emoji(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), '🙂后缀\n第二行', '#ff453a', 28, 'callout')
        cursor = popup.editor.textCursor()
        cursor.setPosition(2)  # 一个 emoji 占两个 UTF-16 单元。
        popup.editor.setTextCursor(cursor)
        APP.sendEvent(popup.editor, QInputMethodEvent("zhong'wen", []))
        APP.processEvents()
        self.assertEqual(popup.editor.display_lines(), ["🙂zhong'wen后缀", '第二行'])
        self.assertEqual(popup.editor.toPlainText(), '🙂后缀\n第二行')
        event = QInputMethodEvent()
        event.setCommitString('中文')
        APP.sendEvent(popup.editor, event)
        APP.processEvents()
        self.assertEqual(popup.editor.toPlainText(), '🙂中文后缀\n第二行')

    def test_inline_text_editor_escape_cancels_only_composition_first(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), '已有文字', '#ff453a', 28, 'callout')
        APP.sendEvent(popup.editor, QInputMethodEvent("sa'ke", []))
        QTest.keyClick(popup.editor, Qt.Key_Escape)
        APP.processEvents()
        self.assertTrue(popup.isVisible())
        self.assertFalse(popup.editor.is_composing())
        self.assertEqual(popup.editor.toPlainText(), '已有文字')
        QTest.keyClick(popup.editor, Qt.Key_Escape)
        self.assertFalse(popup.isVisible())

    def test_inline_text_editor_finish_asks_ime_to_commit_before_reading(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(100, 100), '前缀', '#ff453a', 28, 'callout')
        APP.sendEvent(popup.editor, QInputMethodEvent("sa'ke", []))
        results = []
        popup.committed.connect(results.append)
        def commit_candidate():
            event = QInputMethodEvent()
            event.setCommitString('萨克')
            APP.sendEvent(popup.editor, event)
        with patch('reference_annotations.QGuiApplication.inputMethod') as ime:
            ime.return_value.commit.side_effect = commit_candidate
            popup.commit()
            ime.return_value.commit.assert_called_once()
        self.assertEqual(results, ['前缀萨克'])

    def test_inline_text_editor_grows_shrinks_and_stays_inside_board(self):
        popup = self.board.text_editor
        parent_rect = popup.parentWidget().rect()
        popup.open_at(parent_rect.bottomRight() - QPoint(8, 8), '短文字', '#ff453a', 28, 'callout')
        APP.processEvents()
        small_size = popup.size()
        popup.editor.insertPlainText('_AvatarFrame_97_补充文字')
        APP.processEvents()
        self.assertGreater(popup.width(), small_size.width())
        self.assertTrue(parent_rect.contains(popup.geometry()))
        popup.editor.setPlainText('一行\n第二行\n第三行')
        APP.processEvents()
        self.assertGreater(popup.height(), small_size.height())
        self.assertTrue(parent_rect.contains(popup.geometry()))
        popup.editor.setPlainText('短文字')
        APP.processEvents()
        self.assertEqual(popup.size(), small_size)

    def test_inline_text_editor_wraps_long_text_and_allows_vertical_scroll(self):
        popup = self.board.text_editor
        popup.open_at(QPoint(30, 30), 'img_AvatarFrame_97', '#ff453a', 28, 'callout')
        APP.processEvents()
        one_line_height = popup.height()
        popup.editor.setPlainText('img_AvatarFrame_97' * 20)
        APP.processEvents()
        self.assertGreater(popup.height(), one_line_height)
        self.assertGreater(popup.editor.document().firstBlock().layout().lineCount(), 1)
        self.assertEqual(popup.editor.verticalScrollBar().maximum(), 0)
        popup.editor.setPlainText('\n'.join(['可滚动文字'] * 80))
        APP.processEvents()
        self.assertGreater(popup.editor.verticalScrollBar().maximum(), 0)
        self.assertTrue(popup.parentWidget().rect().contains(popup.geometry()))



if __name__ == "__main__":
    unittest.main()
