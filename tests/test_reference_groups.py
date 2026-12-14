"""命名分组：真实 Qt 拖动、选择、布局、导出及工程恢复。"""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt5.QtGui import QColor, QImage, QMouseEvent, QWheelEvent, QDragEnterEvent, QDropEvent
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from reference_board import ReferenceBoard, group_frame
from reference_document import load_document, save_document

APP=QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.base=Path(self.temp.name)
        self.board=ReferenceBoard(self.base/'session.lumiref')
        self.board.setAttribute(Qt.WA_DontShowOnScreen)
        self.board.show()
        APP.processEvents()

    def wait_imports(self):
        deadline=time.monotonic()+8
        while self.board.import_jobs.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        self.assertFalse(self.board.import_jobs.busy)
        APP.processEvents()

    def tearDown(self):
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
        self.temp.cleanup()

    def image(self,color='red'):
        image=QImage(160,100,QImage.Format_RGB32)
        image.fill(QColor(color))
        return image

    def pair(self):
        a=self.board.add_image(self.image(),point=QPointF(0,0))
        b=self.board.add_image(self.image('blue'),point=QPointF(210,10))
        self.board.select_all()
        self.assertTrue(self.board.group_selected('角色参考'))
        self.board.fit_all()
        return a,b

    def drag(self,start,delta=QPoint(40,25)):
        viewport=self.board.view.viewport()
        end=start+delta
        QTest.mousePress(viewport,Qt.LeftButton,pos=start)
        APP.sendEvent(viewport,QMouseEvent(QEvent.MouseMove,end,Qt.NoButton,Qt.LeftButton,Qt.NoModifier))
        QTest.mouseRelease(viewport,Qt.LeftButton,pos=end)

    def test_create_name_rename_ungroup_are_undoable_without_pixel_changes(self):
        a=self.board.add_image(self.image(),point=QPointF(0,0))
        b=self.board.add_image(self.image(),point=QPointF(300,50))
        self.board.select_all()
        before=self.board.item_states()
        with patch('reference_board.QInputDialog.getText',return_value=('  技能参考  ',True)):
            self.board.create_group()
        grouped=self.board.item_states()
        self.assertEqual({i.group_name for i in (a,b)},{'技能参考'})
        self.assertEqual(a.group_id,b.group_id)
        self.assertTrue(self.board.rename_selected_group('改名'))
        renamed=self.board.item_states()
        self.board.ungroup_selected()
        ungrouped=[{k:v for k,v in state.items() if k not in ('group_id','group_name')} for state in grouped]
        self.assertEqual(self.board.item_states(),ungrouped)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),renamed)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),grouped)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)
        self.board.stack.redo()
        self.assertEqual(self.board.item_states(),grouped)

    def test_dragging_member_moves_every_member_equally_and_undo_restores(self):
        a,b=self.pair()
        before=self.board.item_states()
        delta=b.pos()-a.pos()
        point=self.board.view.mapFromScene(a.sceneBoundingRect().center())
        original=QPointF(a.pos())
        self.board.scene.clearSelection()
        self.drag(point)
        self.assertNotEqual(a.pos(),original)
        self.assertEqual(b.pos()-a.pos(),delta)
        self.assertEqual(len(self.board.scene.selectedItems()),2)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)

    def test_fast_header_drag_and_drop_into_group_use_release_position(self):
        a, b = self.pair()
        view = self.board.view
        viewport = view.viewport()
        view.resetTransform()
        view.centerOn(210, 120)
        frame = group_frame((a, b))
        start = view.mapFromScene(QPointF(frame.center().x(), frame.top() + 15))
        original = a.pos(), b.pos()
        QTest.mousePress(viewport, Qt.LeftButton, pos=start)
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=start + QPoint(28, 12))
        self.assertEqual((a.pos(), b.pos()), tuple(p + QPointF(28, 12) for p in original))
        c = self.board.add_image(self.image('green'), point=QPointF(310, 200))
        before = self.board.item_states()
        origin = c.mapToScene(c.body.center())
        target = view.mapFromScene(group_frame((a, b)).center())
        QTest.mousePress(viewport, Qt.LeftButton, pos=view.mapFromScene(origin))
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=target)
        self.assertEqual(c.group_id, a.group_id)
        self.assertEqual(c.mapToScene(c.body.center()), view.mapToScene(target))
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(), before)

    def test_hover_does_not_scan_group_members(self):
        self.pair()
        viewport = self.board.view.viewport()
        with patch.object(self.board, 'groups', wraps=self.board.groups) as groups:
            APP.sendEvent(viewport, QMouseEvent(
                QEvent.MouseMove, viewport.rect().center(), Qt.NoButton, Qt.NoButton, Qt.NoModifier,
            ))
            groups.assert_not_called()

    def test_dragging_header_moves_group_and_double_click_renames(self):
        a,b=self.pair()
        original=QPointF(a.pos())
        rect=group_frame([a,b])
        point=self.board.view.mapFromScene(QPointF(rect.center().x(),rect.top()+15))
        self.drag(point)
        self.assertNotEqual(a.pos(),original)
        rect=group_frame([a,b])
        point=self.board.view.mapFromScene(QPointF(rect.center().x(),rect.top()+15))
        with patch('reference_board.QInputDialog.getText',return_value=('头像',True)):
            QTest.mouseDClick(self.board.view.viewport(),Qt.LeftButton,pos=point)
        self.assertEqual(a.group_name,'头像')
        self.assertEqual(b.group_name,'头像')

    def test_ctrl_click_toggles_entire_group_and_blank_clears(self):
        a,b=self.pair()
        point=self.board.view.mapFromScene(a.sceneBoundingRect().center())
        QTest.mouseClick(self.board.view.viewport(),Qt.LeftButton,Qt.ControlModifier,pos=point)
        self.assertEqual(self.board.scene.selectedItems(),[])
        QTest.mouseClick(self.board.view.viewport(),Qt.LeftButton,Qt.ControlModifier,pos=point)
        self.assertEqual(len(self.board.scene.selectedItems()),2)
        QTest.mouseClick(self.board.view.viewport(),Qt.LeftButton,pos=QPoint(2,2))
        self.assertEqual(self.board.scene.selectedItems(),[])

    def test_ctrl_wheel_scales_group_geometry_and_is_undoable(self):
        a,b=self.pair()
        before=self.board.item_states()
        relative=b.pos()-a.pos()
        viewport=self.board.view.viewport()
        position=QPointF(viewport.rect().center())
        APP.sendEvent(viewport,QWheelEvent(position,position,QPoint(),QPoint(0,120),Qt.NoButton,Qt.ControlModifier,Qt.NoScrollPhase,False))
        self.assertGreater(a.scale(),1)
        self.assertAlmostEqual(a.scale(),b.scale())
        self.assertAlmostEqual((b.pos()-a.pos()).x(),relative.x()*a.scale())
        self.assertAlmostEqual((b.pos()-a.pos()).y(),relative.y()*a.scale())
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)

    def test_arrangement_preserves_group_internal_positions(self):
        a,b=self.pair()
        relative=b.pos()-a.pos()
        c=self.board.add_image(self.image(),point=QPointF(-5000,-5000))
        self.board.select_all()
        self.board.arrange()
        self.assertEqual(b.pos()-a.pos(),relative)
        self.assertFalse(group_frame([a,b]).intersects(c.sceneBoundingRect()))
        after=self.board.item_states()
        self.board.arrange()
        self.assertEqual(self.board.item_states(),after)

    def test_save_load_close_restore_and_ungrouped_legacy_version(self):
        self.pair()
        before=self.board.item_states()
        path=self.base/'分组.lumiref'
        self.board.save_to(path)
        doc,_=load_document(path)
        self.assertEqual(doc['version'],2)
        self.board.load_path(path)
        self.assertEqual(self.board.item_states(),before)
        self.board.done(0)
        self.wait_imports()
        self.assertFalse(self.board.scene.items())
        self.board.ensure_loaded()
        self.wait_imports()
        self.assertEqual(self.board.item_states(),before)
        self.board.select_all()
        self.board.ungroup_selected()
        self.board.save_to(self.base/'旧版兼容.lumiref')
        doc,_=load_document(self.base/'旧版兼容.lumiref')
        self.assertEqual(doc['version'],1)
        self.board.load_path(self.base/'旧版兼容.lumiref')
        self.assertFalse(self.board.groups())

    def test_conflicting_group_names_rejected(self):
        self.pair()
        document=self.board.document()
        document['items'][0]['group_name']='不一致'
        with self.assertRaisesRegex(ValueError,'名称不一致'):
            save_document(self.base/'bad.lumiref',document,self.board.assets)

    def test_delete_selected_group_and_undo(self):
        a,b=self.pair()
        before=self.board.item_states()
        self.board.scene.clearSelection()
        a.setSelected(True)
        self.board.delete_selected()
        self.assertFalse(self.board.scene.items())
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)

    def test_export_selected_group_contains_name_frame_and_original_images(self):
        a,b=self.pair()
        self.board.scene.clearSelection()
        b.setSelected(True)
        path=self.base/'组.png'
        self.board.export_to(path,selected_only=True)
        deadline=time.monotonic()+5
        while self.board.export_task.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        output=QImage(str(path))
        self.assertEqual(output.width(),369)  # 图片两侧各保留 12 场景单位的组内留白。
        title_height=output.height()-112
        self.assertGreater(title_height,16)
        self.assertTrue(any(output.pixelColor(x,y).alpha()
                            for y in range(title_height) for x in range(output.width())))
        self.assertEqual(output.pixelColor(12,title_height),QColor('red'))
        self.assertEqual(output.pixelColor(207,title_height+20),QColor('blue'))
        self.assertGreater(output.pixelColor(182,title_height+50).alpha(),0)
        self.assertLess(output.pixelColor(182,title_height+50).alpha(),40)
        self.assertGreater(output.pixelColor(0,title_height+50).alpha(),40)
        self.assertEqual(output.pixelColor(0,0).alpha(),0)  # 圆角外仍透明。

    def test_export_long_group_name_keeps_last_character_and_ignores_unselected_images(self):
        a,b=self.pair()
        self.board.add_image(self.image('green'),point=QPointF(10000,10000))
        self.board.scene.clearSelection()
        a.setSelected(True)
        for item in (a,b):
            item.moveBy(-600,-300)
        outputs=[]
        for suffix in ('A','B'):
            self.assertTrue(self.board.rename_selected_group('中文参考图标题测试'*8+suffix))
            before=self.board.item_states()
            path=self.base/f'长组名{suffix}.png'
            self.board.export_to(path,selected_only=True)
            deadline=time.monotonic()+5
            while self.board.export_task.busy and time.monotonic()<deadline:
                QTest.qWait(10)
            self.assertFalse(self.board.export_task.busy)
            outputs.append(QImage(str(path)))
            self.assertEqual(self.board.item_states(),before)
        first,second=outputs
        self.assertEqual(first.width(),369)
        self.assertEqual(first.size(),second.size())
        title_height=first.height()-112
        self.assertGreater(title_height,40)  # 长组名应换行，不能只输出省略号。
        self.assertNotEqual(first.copy(0,0,369,title_height),second.copy(0,0,369,title_height))
        self.assertEqual(first.copy(12,title_height,345,100),second.copy(12,title_height,345,100))
        self.assertEqual(first.pixelColor(12,title_height),QColor('red'))

    def test_export_group_title_does_not_paint_over_another_image(self):
        a,b=self.pair()
        self.board.rename_selected_group('中文参考图标题测试'*8)
        # 另一张图片紧邻组上方，长标题需留出空间，不能覆盖其原像素。
        top=self.board.add_image(self.image('green'),point=QPointF(a.x(),a.y()-110))
        path=self.base/'标题避让.png'
        self.board.export_to(path)
        deadline=time.monotonic()+5
        while self.board.export_task.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        output=QImage(str(path))
        image_top=output.height()-222
        self.assertGreater(image_top,0)
        self.assertTrue(all(output.pixelColor(x,y)==QColor('green')
                            for y in range(image_top,image_top+100) for x in range(12,172)))

    def test_group_creation_compacts_scattered_members_only_in_one_undo(self):
        outside=self.board.add_image(self.image(),point=QPointF(3000,3000))
        outside_state=outside.state()
        members=[self.board.add_image(self.image(),point=point) for point in
                 (QPointF(0,0),QPointF(2000,0),QPointF(0,1500))]
        for item in members:
            item.setSelected(True)
        before=self.board.item_states()
        before_frame=group_frame(members)
        self.board.group_selected('紧凑组')
        after=self.board.item_states()
        after_frame=group_frame(members)
        self.assertLess(after_frame.width()*after_frame.height(),before_frame.width()*before_frame.height()*.1)
        self.assertEqual(outside.state(),outside_state)
        self.assertFalse(after_frame.contains(outside.sceneBoundingRect()))
        for i,item in enumerate(members):
            self.assertEqual(item.scale(),1)
            self.assertTrue(after_frame.contains(item.sceneBoundingRect()))
            for other in members[:i]:
                self.assertFalse(item.sceneBoundingRect().intersects(other.sceneBoundingRect()))
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)
        self.board.stack.redo()
        self.assertEqual(self.board.item_states(),after)

    def test_existing_scattered_group_compacts_on_smart_arrange_and_stays_stable(self):
        a,b=self.pair()
        b.setPos(2000,1800)  # 模拟旧工程中保留了分散位置的分组。
        old_frame=group_frame([a,b])
        outside=self.board.add_image(self.image(),point=QPointF(5000,5000))
        outside_state=outside.state()
        self.board.scene.clearSelection()
        a.setSelected(True)
        before=self.board.item_states()
        self.board.arrange()
        after=self.board.item_states()
        frame=group_frame([a,b])
        self.assertLess(frame.width()*frame.height(),old_frame.width()*old_frame.height()*.1)
        self.assertEqual(outside.state(),outside_state)
        self.assertEqual(a.group_id,b.group_id)
        self.assertEqual(a.group_name,'角色参考')
        self.board.compact_selected_groups()
        self.assertEqual(self.board.item_states(),after)
        self.board.stack.undo()
        self.assertEqual(self.board.item_states(),before)

    def test_compact_scaled_group_repeat_does_not_add_empty_undo_steps(self):
        a,b=self.pair()
        a.setScale(.713)
        b.setScale(1.319)
        a.setPos(-1234.123,2345.789)
        b.setPos(345.456,-234.19)
        self.board.compact_selected_groups()
        before=self.board.item_states()
        count=self.board.stack.count()
        for _ in range(5):
            self.board.compact_selected_groups()
        self.assertEqual(self.board.item_states(),before)
        self.assertEqual(self.board.stack.count(),count)

    def test_cancel_and_invalid_name_do_not_change_state(self):
        self.pair()
        before=self.board.item_states()
        with patch('reference_board.QInputDialog.getText',return_value=('未采用',False)):
            self.board.create_group()
            self.board.rename_group()
        self.assertEqual(self.board.item_states(),before)
        self.assertFalse(self.board.rename_selected_group('   '))
        self.assertFalse(self.board.group_selected('a'*81))
        self.assertEqual(self.board.item_states(),before)


    def test_drag_new_member_into_group_updates_frame_and_one_undo_restores(self):
        a,b=self.pair()
        c=self.board.add_image(self.image('green'),point=QPointF(450,330))
        group_id=a.group_id
        self.board.fit_all();APP.processEvents()
        before=self.board.item_states();old_positions=(QPointF(a.pos()),QPointF(b.pos()))
        count=self.board.stack.count()
        start=self.board.view.mapFromScene(c.sceneBoundingRect().center())
        target=self.board.view.mapFromScene(group_frame([a,b]).center())
        self.drag(start,target-start)
        self.assertEqual(c.group_id,group_id)
        self.assertEqual(c.group_name,'角色参考')
        self.assertEqual((a.pos(),b.pos()),old_positions)
        self.assertTrue(group_frame(self.board.groups()[group_id]).contains(c.sceneBoundingRect()))
        self.assertEqual(len(self.board.scene.selectedItems()),3)
        after=self.board.item_states()
        self.assertEqual(self.board.stack.count(),count+1)
        self.board.stack.undo();self.assertEqual(self.board.item_states(),before)
        self.board.stack.redo();self.assertEqual(self.board.item_states(),after)
        path=self.base/'加入后.lumiref';self.board.save_to(path)
        self.board.load_path(path);self.assertEqual(self.board.item_states(),after)


    def test_file_drop_adds_all_imported_images_to_drop_group(self):
        a,b=self.pair();group_id=a.group_id
        paths=[]
        for number,color in enumerate(('green','yellow','cyan')):
            path=self.base/f'新图片{number}.png';self.assertTrue(self.image(color).save(str(path)))
            paths.append(path)
        mime=QMimeData();mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
        viewport=self.board.view.viewport()
        target=self.board.view.mapFromScene(group_frame([a,b]).center())
        enter=QDragEnterEvent(target,Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
        APP.sendEvent(viewport,enter);self.assertTrue(enter.isAccepted())
        drop=QDropEvent(QPointF(target),Qt.CopyAction,mime,Qt.LeftButton,Qt.NoModifier)
        APP.sendEvent(viewport,drop);self.assertTrue(drop.isAccepted())
        self.wait_imports()
        self.assertEqual(len(self.board.scene.items()),5)
        self.assertEqual(len(self.board.groups()[group_id]),5)
        self.assertEqual({i.group_name for i in self.board.scene.items()},{'角色参考'})


    def test_drag_multi_selection_joins_together_but_existing_group_does_not_merge(self):
        a,b=self.pair();group_id=a.group_id
        c=self.board.add_image(self.image('green'),point=QPointF(450,330))
        d=self.board.add_image(self.image('yellow'),point=QPointF(650,330))
        self.board.scene.clearSelection();c.setSelected(True);d.setSelected(True)
        self.board.fit_all();APP.processEvents()
        before=self.board.item_states()
        start=self.board.view.mapFromScene(c.sceneBoundingRect().center())
        target=self.board.view.mapFromScene(group_frame([a,b]).center())
        self.drag(start,target-start)
        self.assertEqual(len(self.board.groups()[group_id]),4)
        self.board.stack.undo();self.assertEqual(self.board.item_states(),before)
        members=[i for i in self.board.scene.items() if not i.group_id]
        for item in members:item.setSelected(True)
        self.board.group_selected('第二组')
        second=members[0].group_id
        start=self.board.view.mapFromScene(members[0].sceneBoundingRect().center())
        self.drag(start,target-start)
        self.assertEqual(set(self.board.groups()),{group_id,second})
        self.assertEqual(len(self.board.groups()[second]),2)

    def test_click_and_resize_over_group_do_not_accidentally_join(self):
        a,b=self.pair()
        c=self.board.add_image(self.image('green'),point=QPointF(450,330))
        c.setPos(group_frame([a,b]).center()-c.body.center())
        self.board.fit_all();APP.processEvents()
        point=self.board.view.mapFromScene(c.sceneBoundingRect().center())
        QTest.mouseClick(self.board.view.viewport(),Qt.LeftButton,pos=point)
        self.assertEqual(c.group_id,'')
        old_scale=c.scale()
        corner=self.board.view.mapFromScene(c.mapToScene(c.body.bottomRight()))
        self.drag(corner,QPoint(-20,-10))
        self.assertLess(c.scale(),old_scale)
        self.assertEqual(c.group_id,'')
        self.assertEqual(len(self.board.groups()[a.group_id]),2)

    def test_paste_into_selected_group_keeps_target_through_rename_and_selection_change(self):
        a,b=self.pair();group_id=a.group_id
        mime=QMimeData();mime.setImageData(self.image('green'))
        self.board.import_mime(mime)
        self.board.rename_selected_group('新名称')
        self.board.scene.clearSelection()
        self.wait_imports()
        members=self.board.groups()[group_id]
        self.assertEqual(len(members),3)
        self.assertEqual({i.group_name for i in members},{'新名称'})
        added=next(i for i in members if i.name=='剪贴板图片')
        self.assertGreater(added.y(),max(a.sceneBoundingRect().bottom(),b.sceneBoundingRect().bottom()))
        self.board.stack.undo();self.assertEqual(len(self.board.groups()[group_id]),2)
        self.board.stack.redo();self.assertEqual(len(self.board.groups()[group_id]),3)

    def test_async_import_does_not_resurrect_dissolved_group(self):
        a,b=self.pair()
        path=self.base/'稍后加入.png';self.image('green').save(str(path))
        self.board.add_files([path],point=group_frame([a,b]).center())
        self.board.ungroup_selected()
        self.wait_imports()
        self.assertEqual(len(self.board.scene.items()),3)
        self.assertEqual(self.board.groups(),{})
        self.assertTrue(all(not i.group_name for i in self.board.scene.items()))


if __name__=='__main__':
    unittest.main()
