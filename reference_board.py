"""参考图画布：多图整理、自由视角、可撤销编辑与嵌入图片的本地文件。"""
import hashlib
import math
from pathlib import Path
import shutil
import uuid

from PyQt5.QtCore import QBuffer, QEvent, QIODevice, QMimeData, QPoint, QPointF, QRect, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QImageReader, QKeySequence, QPainter, QPainterPath, QPainterPathStroker, QPen
from PyQt5.QtWidgets import (
    QApplication, QAbstractButton, QDialog, QFileDialog, QGraphicsItem, QGraphicsObject, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QInputDialog, QLabel, QMessageBox, QShortcut, QSizeGrip, QUndoCommand, QUndoStack, QVBoxLayout,
)
from pro_features import ProHudDialog, RecorderVectorButton
from ui_theme import S, SF, is_dark_mode, ui_scale
from reference_document import load_document, save_document, MAX_IMAGE_BYTES
from reference_layout import pack_for_viewport
from background_tasks import LatestTask
from reference_export import export_png, render_clipboard_image
from reference_jobs import ReferenceJobs
from reference_preview import DetailCache, THUMB_BUDGET, decode_preview as decode_image
from reference_annotations import (
    ANNOTATION_TOOLS,
    ReferenceAnnotationBar,
    ReferenceAnnotationItem,
    ReferencePaletteBar,
    VectorTextEditorPopup,
    apply_shift_constraint,
    bind_annotation_anchors,
    build_callout_bubble_path,
    default_callout_tip,
    effective_callout_tip,
    measure_text_layout,
    sync_annotations_with_image_transforms,
)
from task_control import TaskCancelled, check_cancelled
from actions_bar import MacVectorMenu


def encode_image(image):
    if image.isNull() or image.width() * image.height() > 40_000_000:
        raise ValueError('图片为空或超过 4000 万像素，请缩小后加入')
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, 'PNG'):
        raise ValueError('无法读取该图片')
    data = bytes(buffer.data())
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError('单张图片超过 64 MiB，请缩小后加入')
    return data


class ReferenceItem(QGraphicsObject):
    def __init__(self, state, preview, provider):
        super().__init__()
        self.uid, self.asset, self.name = state['id'], state['asset'], state.get('name', '')
        self.group_id, self.group_name = state.get('group_id', ''), state.get('group_name', '')
        self._provider = provider
        size = preview.source_size
        self.body = QRectF(0, 0, min(400, size.width()), min(400, size.width()) * size.height()/size.width())
        self.setFlags(QGraphicsItem.ItemIsMovable | QGraphicsItem.ItemIsSelectable)
        self.refresh_tooltip()
        self.setPos(state['x'], state['y'])
        self.setScale(state['scale'])
        self.setZValue(state['z'])
        self._resize_origin = None

    def refresh_tooltip(self):
        if self.group_id:
            self.setToolTip(f'{self.group_name} · {self.name}\n拖动整组 · Ctrl+滚轮缩放整组 · F2 改名 · Ctrl+Shift+G 解散')
        else:
            self.setToolTip(self.name + '\n拖动移动 · 拖入分组加入 · 拖右下角缩放 · Ctrl+滚轮缩放选中图片')

    @property
    def preview_image(self):
        return self._provider(self.asset, 0)

    def boundingRect(self):
        return self.body.adjusted(-2, -2, 7, 7)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        target = painter.worldTransform().mapRect(self.body)
        side = max(target.width(), target.height()) * painter.device().devicePixelRatioF()
        image = self._provider(self.asset, side)
        painter.drawImage(self.body, image, QRectF(image.rect()))
        if self.isSelected():
            pen = QPen(QColor('#1688ff'), 2)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(self.body)
            painter.setBrush(QColor('#1688ff'))
            if not self.group_id:
                painter.drawEllipse(self.body.bottomRight(), 6, 6)

    def mousePressEvent(self, event):
        if not self.group_id and event.button() == Qt.LeftButton and self.isSelected() and (event.pos()-self.body.bottomRight()).manhattanLength() < 24:
            self._resize_origin = (event.scenePos(), self.scale())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._resize_origin:
            start, scale = self._resize_origin
            factor = 1 + (event.scenePos().x()-start.x()) / max(1, self.body.width()*scale)
            self.setScale(max(.05, min(20, scale*factor)))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._resize_origin:
            self._resize_origin = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def state(self):
        state = dict(id=self.uid, asset=self.asset, name=self.name, x=self.x(), y=self.y(), scale=self.scale(), z=self.zValue())
        if self.group_id:
            state.update(group_id=self.group_id, group_name=self.group_name)
        return state


def item_bounds(items):
    bounds = QRectF()
    for item in items:
        bounds = bounds.united(item.sceneBoundingRect())
    return bounds


def group_frame(items):
    return item_bounds(items).adjusted(-12, -36, 12, 12)


class ReferenceView(QGraphicsView):
    changed = pyqtSignal(object)
    filesDropped = pyqtSignal(object, object)

    def __init__(self, board):
        super().__init__(board.scene, board)
        self.board = board
        self.setFrameShape(QGraphicsView.NoFrame)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.NoAnchor)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self._pan = None
        self._wheel_anchor = None
        self._before = None
        self._before_img_transforms = None
        self._before_ann_map = None
        self._space = False
        self._group_drag = None
        self._handle_drag = None
        self._callout_body_drag = None
        self._callout_draft = None
        self._drawing_item = None
        self._draw_before = None
        self._erasing = False
        self._erase_before = None
        self._erased_any = False
        self._last_erase_pt = None
        self._suppress_next_context_menu = False
        self._drop_items = ()
        self._drop_target = None

    def apply_tool_cursor(self):
        if self._space:
            self.setCursor(Qt.OpenHandCursor)
            return
        tool = getattr(self.board, 'active_tool', 'select')
        if tool == 'select':
            self.setDragMode(QGraphicsView.RubberBandDrag)
            self.unsetCursor()
            self.viewport().unsetCursor()
        elif tool == 'text':
            self.setDragMode(QGraphicsView.NoDrag)
            is_callout = hasattr(self.board, 'palette_bar') and self.board.palette_bar.text_backdrop == 'callout'
            self.viewport().setCursor(Qt.CrossCursor if is_callout else Qt.IBeamCursor)
        elif tool == 'eraser':
            self.setDragMode(QGraphicsView.NoDrag)
            self.viewport().setCursor(Qt.PointingHandCursor)
        else:
            self.setDragMode(QGraphicsView.NoDrag)
            self.viewport().setCursor(Qt.CrossCursor)

    def cancel_active_stroke(self):
        if self._callout_draft is not None:
            self._callout_draft = None
            self.viewport().update()
        self._callout_body_drag = None
        if self._drawing_item is not None:
            self.scene().removeItem(self._drawing_item)
            self._drawing_item.deleteLater()
            self._drawing_item = None
            self._draw_before = None
        if self._erasing:
            self._erasing = False
            self._last_erase_pt = None
            if self._erased_any and self._erase_before is not None:
                self.board.apply_board_state(self._erase_before['items'], self._erase_before['annotations'])
            self._erase_before = None
            self._erased_any = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self.board, '_reposition_floating_bars'):
            self.board._reposition_floating_bars()

    def drawBackground(self, painter, rect):
        dark = is_dark_mode()
        painter.fillRect(rect, QColor('#20242b' if dark else '#f0f3f8'))
        zoom = self.transform().m11()
        step = 32 / max(zoom, .02)
        painter.setPen(QPen(QColor('#363d48' if dark else '#d1d9e5'), 0))
        left, top = math.floor(rect.left()/step)*step, math.floor(rect.top()/step)*step
        for x in range(int(rect.width()/step)+2):
            for y in range(int(rect.height()/step)+2):
                painter.drawPoint(QPointF(left+x*step, top+y*step))
        for group in self.board.groups().values():
            frame = group_frame(group)
            if not frame.intersects(rect):
                continue
            selected = any(item.isSelected() for item in group)
            dropping = group[0].group_id == self._drop_target
            painter.setPen(QPen(QColor('#8b6cf5' if selected or dropping else '#8c96aa'), 0))
            painter.setBrush(QColor(139,108,245,65 if dropping else (24 if selected else 10)))
            painter.drawRoundedRect(frame, 8, 8)
            label = QRectF(frame.x()+10,frame.y()+5,max(1,frame.width()-20),24)
            painter.setPen(QColor('#d2c4ff' if dark else '#66519b'))
            text = painter.fontMetrics().elidedText(('松开加入 · ' if dropping else '')+group[0].group_name, Qt.ElideRight, int(label.width()))
            painter.drawText(label, Qt.AlignLeft|Qt.AlignVCenter, text)

    def group_at_header(self, point):
        if self.itemAt(self.mapFromScene(point)) is not None:
            return []  # 被其他图片遮住的标题不可抢走图片点击。
        for members in self.board.groups().values():
            frame = group_frame(members)
            if QRectF(frame.x(),frame.y(),frame.width(),30).contains(point):
                return members
        return []

    def select_group(self, members, modifiers=Qt.NoModifier):
        remove = bool(modifiers & Qt.ControlModifier) and all(i.isSelected() for i in members)
        self.scene().blockSignals(True)
        try:
            if not modifiers & Qt.ControlModifier and not all(i.isSelected() for i in members):
                self.scene().clearSelection()
            for item in members:
                item.setSelected(not remove)
        finally:
            self.scene().blockSignals(False)
        self.board._selection_changed()
        return not remove

    def drawForeground(self, painter, rect):
        if self._callout_draft is not None:
            press_vp, press_scene, cur_scene = self._callout_draft
            cur_vp = self.mapFromScene(cur_scene)
            if math.hypot(cur_vp.x() - press_vp.x(), cur_vp.y() - press_vp.y()) >= S(5):
                fs = self.board._ui_px_to_scene(self.board.palette_bar.current_font_size)
                _, _, _, box, rad = measure_text_layout('  #FFFFFF  ', fs, cur_scene, backdrop='callout')
                preview_path = build_callout_bubble_path(box, rad, press_scene, fs)
                painter.save()
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.fillPath(preview_path.translated(fs * 0.03, fs * 0.13), QColor(0, 0, 0, 56))
                col = QColor(self.board.palette_bar.current_color)
                col.setAlpha(215)
                painter.fillPath(preview_path, col)
                painter.restore()

        if (
            hasattr(self.board, 'text_editor')
            and self.board.text_editor.isVisible()
            and self.board.palette_bar.text_backdrop == 'callout'
            and self.board._editing_text_state is not None
        ):
            ed_geom = self.board.text_editor.geometry()
            vp_tl = self.viewport().mapFrom(self.board.view, ed_geom.topLeft())
            ed_scene_rc = self.mapToScene(QRect(vp_tl, ed_geom.size())).boundingRect()
            fs = self.board._ui_px_to_scene(self.board.palette_bar.current_font_size)
            ctx = self.board._editing_text_state
            if ctx[0] == 'new':
                callout_tip = ctx[3] if len(ctx) > 3 else None
                tip_scene = callout_tip if callout_tip is not None else default_callout_tip(ed_scene_rc, fs)
            else:
                tip_scene = ctx[1].callout_box_and_tip()[2]
            rad = SF(7.5) / max(0.02, self.transform().m11())
            live_path = build_callout_bubble_path(ed_scene_rc, rad, tip_scene, fs)
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.fillPath(live_path.translated(fs * 0.03, fs * 0.13), QColor(0, 0, 0, 68))
            painter.fillPath(live_path, QColor(self.board.palette_bar.current_color))
            painter.restore()

        if self.scene().items():
            return
        painter.save()
        painter.resetTransform()
        painter.setPen(QColor('#aeb8c9' if is_dark_mode() else '#69788e'))
        font = painter.font()
        font.setPointSize(18)
        painter.setFont(font)
        area = QRectF(self.viewport().rect())
        painter.drawText(area.adjusted(15, -24, -15, -24), Qt.AlignCenter, '拖入图片，建立参考画布')
        font.setPointSize(10)
        painter.setFont(font)
        painter.drawText(area.adjusted(15, 38, -15, 38), Qt.AlignCenter, '也可粘贴图片，或从 LumiPin 截图与贴图加入')
        painter.restore()

    def _erase_at(self, scene_pt, prev_pt=None):
        # 按自上而下顺序擦除命中的标注图元；支持连续扫掠路径相交，快速划过细边框也不漏判
        zoom = max(0.02, self.transform().m11())
        tol = 8.0 / zoom
        sweep = QPainterPath()
        if prev_pt is not None and math.hypot(scene_pt.x() - prev_pt.x(), scene_pt.y() - prev_pt.y()) > 1e-4:
            seg = QPainterPath(prev_pt)
            seg.lineTo(scene_pt)
            stroker = QPainterPathStroker()
            stroker.setWidth(tol * 2.0)
            stroker.setCapStyle(Qt.RoundCap)
            sweep = stroker.createStroke(seg)
        else:
            sweep.addEllipse(scene_pt, tol, tol)
        for item in self.scene().items(Qt.DescendingOrder):
            if not isinstance(item, ReferenceAnnotationItem):
                continue
            local_sweep = item.mapFromScene(sweep)
            if item.hit_point(scene_pt, zoom) or item.shape().intersects(local_sweep):
                self.scene().removeItem(item)
                item.deleteLater()
                self._erased_any = True

    def mousePressEvent(self, event):
        self._drop_items = ()
        self._set_drop_target(None)
        if hasattr(self.board, 'text_editor') and self.board.text_editor.isVisible():
            self.board.text_editor.commit()
            event.accept()
            return
        if event.button() == Qt.MiddleButton or (self._space and event.button() == Qt.LeftButton):
            self._pan = event.pos()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        active_tool = getattr(self.board, 'active_tool', 'select')
        scene_pt = self.mapToScene(event.pos())

        if active_tool != 'select':
            if event.button() == Qt.RightButton:
                self.cancel_active_stroke()
                self._suppress_next_context_menu = True
                self.board.set_active_tool('select')
                event.accept()
                return
            if event.button() != Qt.LeftButton:
                event.accept()
                return
            if active_tool == 'text':
                hit = self.itemAt(event.pos())
                if isinstance(hit, ReferenceAnnotationItem) and hit.tool == 'text':
                    self.board.edit_text_annotation(hit)
                elif self.board.palette_bar.text_backdrop == 'callout':
                    self._callout_draft = (QPoint(event.pos()), scene_pt, scene_pt)
                else:
                    self.board.begin_new_text_annotation(event.pos(), scene_pt)
                event.accept()
                return
            if active_tool == 'eraser':
                self._erase_before = self.board.board_snapshot()
                self._erased_any = False
                self._erasing = True
                self._last_erase_pt = scene_pt
                self._erase_at(scene_pt)
                event.accept()
                return
            if active_tool in ANNOTATION_TOOLS:
                self._draw_before = self.board.board_snapshot()
                self.scene().clearSelection()
                self._drawing_item = self.board.create_drawing_annotation(active_tool, scene_pt)
                event.accept()
                return

        item = None
        if event.button() == Qt.LeftButton:
            sel_anns = self.board.selected_annotation_items()
            if len(sel_anns) == 1 and not self.board.selected_image_items():
                ann = sel_anns[0]
                hid = ann.handle_at(ann.mapFromScene(scene_pt), self.transform().m11())
                if hid != ReferenceAnnotationItem.HANDLE_NONE:
                    self._before = self.board.board_snapshot()
                    self._handle_drag = (ann, hid)
                    event.accept()
                    return

            if not (event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier)):
                hit_ann = self.itemAt(event.pos())
                if (
                    isinstance(hit_ann, ReferenceAnnotationItem)
                    and hit_ann.tool == 'text'
                    and hit_ann.backdrop == 'callout'
                    and (not hit_ann.isSelected() or len(self.scene().selectedItems()) == 1)
                ):
                    if not hit_ann.isSelected():
                        self.scene().clearSelection()
                        hit_ann.setSelected(True)
                    hit_ann.bake_pos()
                    self._before = self.board.board_snapshot()
                    self._callout_body_drag = (hit_ann, scene_pt, QPointF(hit_ann.start), False)
                    event.accept()
                    return

        self._before = self.board.board_snapshot()
        self._before_img_transforms = self.board._image_transform_map()
        self._before_ann_map = {a['id']: a for a in self._before['annotations']}
        if event.button() == Qt.LeftButton:
            members = self.group_at_header(scene_pt)
            if members:
                if self.select_group(members, event.modifiers()):
                    self._group_drag = (
                        scene_pt,
                        [(i, QPointF(i.pos())) for i in self.scene().selectedItems()],
                    )
                event.accept()
                return
            item = self.itemAt(event.pos())
            if isinstance(item, ReferenceItem) and item.group_id:
                if not self.select_group(self.board.groups()[item.group_id], event.modifiers()):
                    event.accept()
                    return
                # 组已按 Ctrl 语义处理选择，避免 Qt 再把被点中的单张取消选中。
                if event.modifiers() & Qt.ControlModifier:
                    event.accept()
                    return
        super().mousePressEvent(event)
        if (event.button() == Qt.LeftButton and isinstance(item, ReferenceItem)
                and not item.group_id and item._resize_origin is None):
            selected_imgs = self.board.selected_image_items()
            if selected_imgs and all(not member.group_id for member in selected_imgs):
                self._drop_items = tuple(member.uid for member in selected_imgs)

    def _set_drop_target(self, group_id):
        if group_id != self._drop_target:
            self._drop_target = group_id
            self.viewport().update()

    def mouseMoveEvent(self, event):
        if self._pan is not None:
            delta = event.pos()-self._pan
            self._pan = event.pos()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value()-delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value()-delta.y())
            event.accept()
            return
        if self._callout_draft is not None:
            press_vp, press_scene, _ = self._callout_draft
            self._callout_draft = (press_vp, press_scene, self.mapToScene(event.pos()))
            self.viewport().update()
            event.accept()
            return
        if self._callout_body_drag is not None:
            ann, origin_scene, orig_start, moved = self._callout_body_drag
            delta = self.mapToScene(event.pos()) - origin_scene
            if not moved and math.hypot(delta.x(), delta.y()) * max(0.1, self.transform().m11()) < 2.0:
                event.accept()
                return
            self._callout_body_drag = (ann, origin_scene, orig_start, True)
            ann.prepareGeometryChange()
            ann.start = orig_start + delta
            ann.invalidate_backdrop_cache()
            ann.update()
            event.accept()
            return
        if self._drawing_item is not None:
            scene_pt = self.mapToScene(event.pos())
            ann = self._drawing_item
            shift = bool(event.modifiers() & Qt.ShiftModifier)
            ann.prepareGeometryChange()
            if ann.tool in ('pencil', 'marker'):
                min_step = 1.5 / max(0.1, self.transform().m11())
                if not ann.points or math.hypot(scene_pt.x() - ann.points[-1].x(), scene_pt.y() - ann.points[-1].y()) >= min_step:
                    ann.points.append(scene_pt)
                ann.end = scene_pt
            else:
                constraint_tool = 'arrow' if ann.tool == 'serial' else ann.tool
                ann.end = apply_shift_constraint(constraint_tool, ann.start, scene_pt) if shift else scene_pt
            ann.invalidate_backdrop_cache()
            ann.update()
            event.accept()
            return
        if self._erasing:
            cur_pt = self.mapToScene(event.pos())
            self._erase_at(cur_pt, self._last_erase_pt)
            self._last_erase_pt = cur_pt
            event.accept()
            return
        if self._handle_drag is not None:
            ann, hid = self._handle_drag
            ann.move_handle(hid, ann.mapFromScene(self.mapToScene(event.pos())), bool(event.modifiers() & Qt.ShiftModifier))
            event.accept()
            return
        if self._group_drag is not None:
            start, positions = self._group_drag
            delta = self.mapToScene(event.pos())-start
            for item, position in positions:
                item.setPos(position+delta)
            if self._before_img_transforms is not None and self._before_ann_map is not None:
                sync_annotations_with_image_transforms(
                    self._before_img_transforms,
                    self.board._image_transform_map(),
                    self._before_ann_map,
                    self.board.annotation_items(),
                )
            self.viewport().update()
            event.accept()
            return

        if getattr(self.board, 'active_tool', 'select') != 'select':
            event.accept()
            return

        super().mouseMoveEvent(event)
        if event.buttons() & Qt.LeftButton and self._before_img_transforms is not None and self._before_ann_map is not None:
            sync_annotations_with_image_transforms(
                self._before_img_transforms,
                self.board._image_transform_map(),
                self._before_ann_map,
                self.board.annotation_items(),
            )
        elif not event.buttons() and not self._space:
            sel_anns = self.board.selected_annotation_items()
            if len(sel_anns) == 1 and not self.board.selected_image_items():
                ann = sel_anns[0]
                hid = ann.handle_at(ann.mapFromScene(self.mapToScene(event.pos())), self.transform().m11())
                if hid in (ReferenceAnnotationItem.HANDLE_TL, ReferenceAnnotationItem.HANDLE_BR):
                    self.viewport().setCursor(Qt.SizeFDiagCursor)
                elif hid in (ReferenceAnnotationItem.HANDLE_TR, ReferenceAnnotationItem.HANDLE_BL):
                    self.viewport().setCursor(Qt.SizeBDiagCursor)
                elif hid in (ReferenceAnnotationItem.HANDLE_START, ReferenceAnnotationItem.HANDLE_END):
                    self.viewport().setCursor(Qt.CrossCursor)
                else:
                    self.viewport().unsetCursor()
            else:
                self.viewport().unsetCursor()
        if self._drop_items:
            self._set_drop_target(self.board.group_at(self.mapToScene(event.pos())))
        if self.board.groups():
            self.viewport().update()

    def mouseReleaseEvent(self, event):
        if self._pan is not None:
            self._pan = None
            self.apply_tool_cursor()
            event.accept()
            return
        if self._callout_draft is not None and event.button() == Qt.LeftButton:
            press_vp, press_scene, _ = self._callout_draft
            self._callout_draft = None
            release_vp = event.pos()
            release_scene = self.mapToScene(release_vp)
            self.viewport().update()
            if math.hypot(release_vp.x() - press_vp.x(), release_vp.y() - press_vp.y()) >= S(6):
                self.board.begin_new_text_annotation(release_vp, release_scene, callout_tip=press_scene)
            else:
                self.board.begin_new_text_annotation(press_vp, press_scene, callout_tip=None)
            event.accept()
            return
        if self._callout_body_drag is not None and event.button() == Qt.LeftButton:
            ann, _, _, moved = self._callout_body_drag
            self._callout_body_drag = None
            if moved:
                bind_annotation_anchors(ann, self.board.image_items())
                self.board.record_board_change(self._before, '移动气泡框')
            self._before = None
            event.accept()
            return
        if self._drawing_item is not None and event.button() == Qt.LeftButton:
            ann = self._drawing_item
            before = self._draw_before
            self._drawing_item = None
            self._draw_before = None
            min_drag = 3.0 / max(0.1, self.transform().m11())
            dist = math.hypot(ann.end.x() - ann.start.x(), ann.end.y() - ann.start.y())
            if ann.tool in ('rect', 'ellipse', 'highlight', 'arrow', 'line') and dist < min_drag:
                self.scene().removeItem(ann)
                ann.deleteLater()
            else:
                if ann.tool == 'serial' and not ann.has_dual_anchors():
                    ann.end = QPointF(ann.start)
                bind_annotation_anchors(ann, self.board.image_items())
                ann.invalidate_backdrop_cache()
                ann.update()
                self.board.record_board_change(before, '添加标注')
            event.accept()
            return
        if self._erasing and event.button() == Qt.LeftButton:
            self._erasing = False
            self._last_erase_pt = None
            if self._erased_any and self._erase_before is not None:
                self.board.record_board_change(self._erase_before, '擦除标注')
            self._erase_before = None
            self._erased_any = False
            event.accept()
            return
        if self._handle_drag is not None and event.button() == Qt.LeftButton:
            ann, _ = self._handle_drag
            self._handle_drag = None
            bind_annotation_anchors(ann, self.board.image_items())
            self.board.record_board_change(self._before, '调整标注')
            self._before = None
            event.accept()
            return
        if getattr(self.board, 'active_tool', 'select') != 'select':
            event.accept()
            return
        if self._group_drag is not None:
            self._group_drag = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        if self._before_img_transforms is not None and self._before_ann_map is not None:
            sync_annotations_with_image_transforms(
                self._before_img_transforms,
                self.board._image_transform_map(),
                self._before_ann_map,
                self.board.annotation_items(),
            )
        for ann in self.board.annotation_items():
            if ann.pos() != QPointF(0.0, 0.0):
                bind_annotation_anchors(ann, self.board.image_items())

        joined = False
        if self._before is not None and self._drop_items and event.button() == Qt.LeftButton:
            before_items = {item['id']: item for item in self._before['items']}
            members = [item for item in self.board.image_items() if item.uid in self._drop_items]
            moved = any(
                item.uid in before_items and (item.x(), item.y()) != (before_items[item.uid]['x'], before_items[item.uid]['y'])
                for item in members
            )
            if moved:
                joined = self.board._assign_group(members, self.board.group_at(self.mapToScene(event.pos())))
                if joined:
                    self.board._selection_changed()
        self._drop_items = ()
        self._set_drop_target(None)
        if self._before is not None:
            img_changed = self.board.item_states() != self._before['items']
            label = '加入分组' if joined else ('移动或缩放图片' if img_changed else '移动标注')
            self.board.record_board_change(self._before, label)
            self._before = None
        self._before_img_transforms = None
        self._before_ann_map = None

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            hit = self.itemAt(event.pos())
            if isinstance(hit, ReferenceAnnotationItem):
                self._group_drag = self._before = self._handle_drag = self._callout_body_drag = None
                if hit.tool == 'text':
                    self.board.edit_text_annotation(hit)
                    event.accept()
                    return
                if hit.tool == 'arrow':
                    self.board.edit_arrow_label(hit)
                    event.accept()
                    return
        members = self.group_at_header(self.mapToScene(event.pos()))
        if members and event.button() == Qt.LeftButton:
            self.scene().clearSelection()
            self.select_group(members)
            self._group_drag = self._before = None
            self.board.rename_group()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        if self._suppress_next_context_menu:
            self._suppress_next_context_menu = False
            event.accept()
            return
        members = self.group_at_header(self.mapToScene(event.pos()))
        item = self.itemAt(event.pos())
        if members:
            self.select_group(members)
        elif item is not None and not item.isSelected():
            self.scene().clearSelection()
            item.setSelected(True)
        self.board.show_group_menu(event.globalPos())
        event.accept()

    def wheelEvent(self, event):
        dy = event.angleDelta().y()
        if dy == 0:
            event.accept()
            return
        factor = 1.0015 ** dy
        sel_imgs = self.board.selected_image_items()
        sel_anns = self.board.selected_annotation_items()
        if event.modifiers() & Qt.ControlModifier and (sel_imgs or sel_anns):
            before = self.board.board_snapshot()
            if sel_imgs:
                before_transforms = self.board._image_transform_map()
                before_anns = {a['id']: a for a in before['annotations']}
                for members in self.board.layout_units(sel_imgs):
                    applied = max(max(.05/i.scale() for i in members), min(factor, min(20/i.scale() for i in members)))
                    anchor = item_bounds(members).topLeft()
                    for item in members:
                        if item.group_id:
                            item.setPos(anchor+(item.pos()-anchor)*applied)
                        item.setScale(item.scale()*applied)
                sync_annotations_with_image_transforms(
                    before_transforms,
                    self.board._image_transform_map(),
                    before_anns,
                    self.board.annotation_items(),
                )
                self.board.record_board_change(before, '缩放图片')
            else:
                bounds = QRectF()
                for ann in sel_anns:
                    ann.bake_pos()
                    bounds = bounds.united(ann.visual_rect())
                anchor = bounds.topLeft()
                applied = max(0.5, min(2.0, factor))
                for ann in sel_anns:
                    ann.prepareGeometryChange()
                    ann.start = anchor + (ann.start - anchor) * applied
                    ann.end = anchor + (ann.end - anchor) * applied
                    if ann.points:
                        ann.points = [anchor + (pt - anchor) * applied for pt in ann.points]
                    ann.width = max(0.05, min(1500.0, ann.width * applied))
                    ann.font_size = max(0.4, min(4000.0, ann.font_size * applied))
                    ann.invalidate_backdrop_cache()
                    ann.update()
                self.board.record_board_change(before, '缩放标注')
                self.board._sync_palette_from_selection()
        else:
            vp_pos_f = QPointF(event.posF())
            scene_anchor = None
            if self._wheel_anchor is not None:
                saved_vp, saved_scene = self._wheel_anchor
                if (saved_vp - vp_pos_f).manhattanLength() <= 0.5:
                    proj_vp = self.viewportTransform().map(saved_scene)
                    if abs(proj_vp.x() - vp_pos_f.x()) <= 1.5 and abs(proj_vp.y() - vp_pos_f.y()) <= 1.5:
                        scene_anchor = saved_scene
            if scene_anchor is None:
                inv_tf, ok = self.viewportTransform().inverted()
                scene_anchor = inv_tf.map(vp_pos_f) if ok else self.mapToScene(event.pos())
                self._wheel_anchor = (QPointF(vp_pos_f), scene_anchor)

            zoom = self.transform().m11()
            target = max(.02, min(8.0, zoom * factor))
            if abs(target - zoom) > 1e-12:
                self.scale(target / zoom, target / zoom)
                cur_vp = self.viewportTransform().map(scene_anchor)
                hs = self.horizontalScrollBar()
                vs = self.verticalScrollBar()
                hs.setValue(hs.value() + int(round(cur_vp.x() - vp_pos_f.x())))
                vs.setValue(vs.value() + int(round(cur_vp.y() - vp_pos_f.y())))
            if self.board.active_tool == 'select' and self.board.selected_annotation_items():
                self.board._sync_palette_from_selection()
        self.board.update_status()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space and not event.isAutoRepeat():
            if not (hasattr(self.board, 'text_editor') and self.board.text_editor.isVisible()):
                self._space = True
                self.setCursor(Qt.OpenHandCursor)
                event.accept()
                return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_Space and not event.isAutoRepeat():
            if self._space:
                self._space = False
                self.apply_tool_cursor()
                event.accept()
                return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._drop_items = ()
        self._set_drop_target(None)
        self._space = False
        self._pan = None
        self._group_drag = None
        self._handle_drag = None
        self.apply_tool_cursor()
        super().focusOutEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        self._set_drop_target(self.board.group_at(self.mapToScene(event.pos())))
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._set_drop_target(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        point = self.mapToScene(event.pos())
        self.board.import_mime(event.mimeData(), point)
        self._set_drop_target(None)
        event.acceptProposedAction()


class LayoutCommand(QUndoCommand):
    def __init__(self, board, before, after, label):
        super().__init__(label)
        self.board = board
        self.before = board._normalize_snapshot(before)
        self.after = board._normalize_snapshot(after)
        self.first = True

    def redo(self):
        if self.first:
            self.first = False
        else:
            self.board.apply_board_state(self.after['items'], self.after['annotations'])
        self.board.update_status()

    def undo(self):
        self.board.apply_board_state(self.before['items'], self.before['annotations'])
        self.board.update_status()


class ReferenceBoard(ProHudDialog):
    captureRequested = pyqtSignal()

    def __init__(self, session_path, parent=None, *, config=None):
        super().__init__(parent)
        self.config = config
        self._ai_dialogs = set()
        # 参考画布是独立工作窗口，提供任务栏入口；不改变识字等其他 HUD 子弹窗。
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                            Qt.WindowSystemMenuHint | Qt.WindowMinimizeButtonHint | Qt.WindowMaximizeButtonHint)
        self._restore_without_animation = False
        self._normal_window_geometry = None
        self._maximized_before_minimize = False
        self.setWindowTitle('LumiPin · 参考画布')
        self.setMinimumSize(S(700), S(440))
        self.resize(S(1100), S(720))
        self.session_path = Path(session_path)
        self.file_path = None
        self.assets = {}
        self._images = {}
        self._loaded = False
        self._session_protected = False
        self._pending_close = None
        self._queued_image_bytes = 0
        self.import_jobs = ReferenceJobs(self)
        QApplication.instance().aboutToQuit.connect(self.import_jobs.close)
        self.scene = QGraphicsScene(self)
        self.preview_cache = DetailCache(lambda key: self.assets.get(key), self)
        self.preview_cache.changed.connect(self._preview_changed)
        self._preview_view = None
        QApplication.instance().aboutToQuit.connect(self.preview_cache.close)
        self.scene.setSceneRect(-1e7, -1e7, 2e7, 2e7)
        self.stack = QUndoStack(self)
        self.stack.setUndoLimit(50)
        self.stack.indexChanged.connect(self.update_status)
        self._selecting_group = False
        self._syncing_palette = False
        self.active_tool = 'select'
        self._bar_user_offset = QPoint(0, 0)
        self._editing_text_state = None
        self._edited_text_style_dirty = False
        self.scene.selectionChanged.connect(self._selection_changed)
        self.view = ReferenceView(self)
        self.annotation_bar = ReferenceAnnotationBar(self.view)
        self.palette_bar = ReferencePaletteBar(parent=self.view)
        self.palette_bar.hide()
        self.text_editor = VectorTextEditorPopup(self.view)
        self.annotation_bar.toolSelected.connect(self._on_bar_tool_selected)
        self.annotation_bar.undoRequested.connect(self.stack.undo)
        self.annotation_bar.redoRequested.connect(self.stack.redo)
        self.annotation_bar.barDragged.connect(self._on_annotation_bar_dragged)
        self.palette_bar.colorChanged.connect(self._on_palette_color_changed)
        self.palette_bar.widthChanged.connect(self._on_palette_width_changed)
        self.palette_bar.fontSizeChanged.connect(self._on_palette_font_size_changed)
        self.palette_bar.fillToggled.connect(self._on_palette_fill_toggled)
        self.palette_bar.rectBackdropToggled.connect(self._on_palette_rect_backdrop_toggled)
        self.palette_bar.textBackdropChanged.connect(self._on_palette_text_backdrop_changed)
        self.palette_bar.arrowModeChanged.connect(self._on_palette_arrow_mode_changed)
        self.text_editor.committed.connect(self._on_text_editor_committed)
        self.text_editor.cancelled.connect(self._on_text_editor_cancelled)
        self.text_editor.visibilityChanged.connect(lambda vis: self._set_board_shortcuts_enabled(not vis))
        self.text_editor.editor.textChanged.connect(self.view.viewport().update)
        self.top_button = RecorderVectorButton('置顶', self, icon_name='pin')
        self.top_button.setCheckable(True)
        self.top_button.setChecked(True)
        self.top_button.clicked.connect(self.toggle_top)
        self.export_button = RecorderVectorButton('导出图片', self, icon_name='save')
        self.export_button.clicked.connect(self.show_export_menu)
        self.group_button = RecorderVectorButton('打组', self, icon_name='table')
        self.group_button.setToolTip('多选图片后打组（Ctrl+G） · 右键可重命名或解散组')
        self.group_button.clicked.connect(self.create_group)
        self.ai_button = RecorderVectorButton('AI 对比', self, icon_name='ask_ai')
        self.ai_button.setToolTip('选中 2～6 张图片，对比布局、配色与可借鉴的设计')
        self.ai_button.setEnabled(False)
        self.ai_button.clicked.connect(self.compare_selected_images)
        self.minimize_button = RecorderVectorButton('−', self, radius=7.0)
        self.minimize_button.setFixedSize(S(28),S(28))
        self.minimize_button.setAutoDefault(False)
        self.minimize_button.setToolTip('最小化到任务栏')
        self.minimize_button.setAccessibleName('最小化')
        self.minimize_button.clicked.connect(self.minimize_to_taskbar)
        self.maximize_button = RecorderVectorButton('', self, icon_name='window_maximize', radius=7.0)
        self.maximize_button.setFixedSize(S(28), S(28))
        self.maximize_button.setAutoDefault(False)
        self.maximize_button.setToolTip('最大化（双击标题栏）')
        self.maximize_button.setAccessibleName('最大化')
        self.maximize_button.clicked.connect(self.toggle_maximized)
        self._clipboard_revision = 0
        QApplication.clipboard().dataChanged.connect(self._clipboard_changed)
        self._export_operation = '导出'
        self.export_task = LatestTask(self, 'LumiReferenceExport')
        self.export_task.busyChanged.connect(lambda busy: self.export_button.setEnabled(not busy))
        self.export_task.succeeded.connect(self._export_ready)
        self.export_task.failed.connect(lambda message: self.status.setText(f'{self._export_operation}失败：{message}'))
        QApplication.instance().aboutToQuit.connect(self.export_task.close)
        root = QVBoxLayout(self)
        pad = self._shadow_pad
        root.setContentsMargins(pad+S(16), pad+S(12), pad+S(16), pad+S(12))
        root.addLayout(self.build_hud_header('paste_pin', '#8b6cf5', '参考画布', right_widgets=[self.ai_button, self.group_button, self.export_button, self.top_button, self.minimize_button, self.maximize_button]))
        self.hud_title_lbl.installEventFilter(self)
        toolbar = QHBoxLayout()
        for text, icon, callback in (
            ('添加图片', 'paste_pin', self.choose_images), ('粘贴', 'paste_pin', self.paste),
            ('截图加入', 'capture', self.request_capture), ('智能排列', 'table', self.arrange),
            ('适应', 'magnifier', self.fit_all), ('保存', 'save', self.save),
            ('打开', 'history', self.open), ('新建', 'capture', self.new),
        ):
            button = RecorderVectorButton(text, self, icon_name=icon)
            button.clicked.connect(callback)
            toolbar.addWidget(button)
        toolbar.addStretch(1)
        root.addLayout(toolbar)
        root.addWidget(self.view, 1)
        footer = QHBoxLayout()
        self.status = QLabel('', self)
        self.status.setObjectName('dlgSubTitle')
        footer.addWidget(self.status, 1)
        self.size_grip = QSizeGrip(self)
        footer.addWidget(self.size_grip)
        root.addLayout(footer)
        self._shortcuts = []
        for key, callback in (
            ('Ctrl+C', self.copy_selected), ('Ctrl+V', self.paste), ('Ctrl+O', self.open), ('Ctrl+S', self.save),
            ('Ctrl+Shift+S', self.save_as), ('Ctrl+N', self.new), ('Ctrl+Z', self.stack.undo),
            ('Ctrl+Shift+Z', self.stack.redo), ('Ctrl+Y', self.stack.redo),
            ('Delete', self.delete_selected), ('Ctrl+A', self.select_all), ('F', self.fit_all),
            ('Ctrl+P', self.arrange), ('Ctrl+E', self.export_all),
            ('Ctrl+Shift+E', self.export_selected), ('Ctrl+G', self.create_group),
            ('Ctrl+Shift+G', self.ungroup_selected), ('F2', self.rename_group),
            ('+', lambda: self.adjust_layer_order(1)),
            ('Shift++', lambda: self.adjust_layer_order(1)),
            ('Shift+=', lambda: self.adjust_layer_order(1)),
            ('Num++', lambda: self.adjust_layer_order(1)),
            ('-', lambda: self.adjust_layer_order(-1)),
            ('Num+-', lambda: self.adjust_layer_order(-1)),
            ('V', lambda: self.set_active_tool('select')),
            ('1', lambda: self.set_active_tool('rect')),
            ('2', lambda: self.set_active_tool('ellipse')),
            ('3', lambda: self.set_active_tool('highlight')),
            ('4', lambda: self.set_active_tool('pencil')),
            ('5', lambda: self.set_active_tool('marker')),
            ('6', lambda: self.set_active_tool(self.palette_bar.arrow_subtool)),
            ('8', lambda: self.set_active_tool('text')),
            ('9', lambda: self.set_active_tool('serial')),
            ('E', lambda: self.set_active_tool('eraser')),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
        self._reposition_floating_bars()
        self.update_status()

    def ensure_loaded(self):
        if self._loaded:
            return
        self._loaded = True
        if self.session_path.exists():
            self.load_path_async(self.session_path, session=True)

    def showEvent(self, event):
        self._pending_close = None
        self.ensure_loaded()
        self._reposition_floating_bars()
        # 系统发出的显示事件（从任务栏恢复、重新露出）可能连续到达多次，
        # 只有程序主动 show() 才播放入场动画，否则每次恢复都会把窗口下移一段。
        if event.spontaneous() or self.isMinimized() or self.isMaximized() or self._restore_without_animation:
            # 从任务栏恢复不重放位移动画，保留原窗口位置和画布视角。
            if not self.isMinimized():
                self._restore_without_animation = False
                self.setWindowOpacity(1.0)
            QDialog.showEvent(self,event)
            return
        super().showEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            if self.text_editor.isVisible():
                self.text_editor.cancel()
            elif self.active_tool != 'select':
                self.view.cancel_active_stroke()
                self.set_active_tool('select')
            elif self.scene.selectedItems():
                self.scene.clearSelection()
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.WindowStateChange:
            if self.isMinimized():
                self._restore_without_animation = True
                self._maximized_before_minimize = bool(event.oldState() & Qt.WindowMaximized)
            if hasattr(self, 'maximize_button'):
                maximized = self.isMaximized()
                self.maximize_button._explicit_icon = 'window_restore' if maximized else 'window_maximize'
                self.maximize_button.setAccessibleName('还原' if maximized else '最大化')
                self.maximize_button.setToolTip('还原窗口（双击标题栏）' if maximized else '最大化（双击标题栏）')
                self.maximize_button.update()
                if hasattr(self, 'size_grip'):
                    self.size_grip.setVisible(not maximized)
        super().changeEvent(event)

    def toggle_maximized(self):
        self._finish_entrance_motion()
        self._restore_without_animation = True
        self._drag_offset = None
        if self.isMaximized():
            self.showNormal()
            if self._normal_window_geometry is not None:
                self.setGeometry(self._normal_window_geometry)
        else:
            self._normal_window_geometry = QRect(self.geometry())
            self.showMaximized()

    def eventFilter(self, obj, event):
        if (obj is getattr(self, 'hud_title_lbl', None) and event.type() == QEvent.MouseButtonDblClick
                and event.button() == Qt.LeftButton):
            self.toggle_maximized()
            return True
        return super().eventFilter(obj, event)

    def mouseDoubleClickEvent(self, event):
        if (event.button() == Qt.LeftButton and event.pos().y() <= self.hud_close_btn.geometry().bottom()+S(4)
                and not isinstance(self.childAt(event.pos()), QAbstractButton)):
            self.toggle_maximized()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event):
        if self.isMaximized() and event.button() == Qt.LeftButton:
            # 最大化后不把整屏窗口拖离工作区；双击标题栏或点还原再移动。
            self._drag_offset = None
            event.accept()
            return
        super().mousePressEvent(event)

    def _finish_entrance_motion(self):
        """结束进行中的入场动画并停在目标位置，避免记录或恢复到动画中途的位置。"""
        animation = getattr(self,'_lumipin_enter_anim',None)
        if animation is not None and animation.state() == animation.Running:
            animation.stop()
            self.move(getattr(self,'_lumipin_target_pos',self.pos()))
        self.setWindowOpacity(1.0)

    def minimize_to_taskbar(self):
        self._finish_entrance_motion()
        self._restore_without_animation = True
        self.showMinimized()

    def restore_from_taskbar(self):
        self._restore_without_animation = True
        if self._maximized_before_minimize:
            self.showMaximized()
        else:
            self.showNormal()

    def _set_board_shortcuts_enabled(self, enabled):
        for shortcut in getattr(self, '_shortcuts', ()):
            shortcut.setEnabled(bool(enabled))

    def image_items(self):
        return [item for item in self.scene.items() if isinstance(item, ReferenceItem)]

    def annotation_items(self):
        return [item for item in self.scene.items() if isinstance(item, ReferenceAnnotationItem)]

    def selected_image_items(self):
        return [item for item in self.scene.selectedItems() if isinstance(item, ReferenceItem)]

    def selected_annotation_items(self):
        return [item for item in self.scene.selectedItems() if isinstance(item, ReferenceAnnotationItem)]

    def compare_selected_images(self):
        from screenshot_ai import MAX_REFERENCE_IMAGES
        from screenshot_ai_dialog import ScreenshotAIDialog
        from window_layout import set_dialog_anchor
        items = sorted(self.selected_image_items(), key=lambda item: (item.scenePos().y(), item.scenePos().x(), item.uid))
        if not 2 <= len(items) <= MAX_REFERENCE_IMAGES:
            self.status.setText('请选中 2～6 张图片后点击 AI 对比（Ctrl+单击或框选）')
            return
        # 只保留当前选区的不可变原图字节；后续移动、删图或换工程不会改变本次问答。
        references = tuple((item.name or f'参考图 {index+1}', self.assets[item.asset]) for index, item in enumerate(items))
        preview = QImage(96*len(items), 88, QImage.Format_ARGB32_Premultiplied)
        preview.fill(Qt.transparent)
        painter = QPainter(preview)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setPen(QColor('#777777'))
        for index, item in enumerate(items):
            thumb = item.preview_image.scaled(88, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            painter.drawText(QRectF(index*96, 0, 96, 20), Qt.AlignCenter, f'图 {index+1}')
            painter.drawImage(QPointF(index*96+(96-thumb.width())/2, 22+(64-thumb.height())/2), thumb)
        painter.end()
        if self.config is None:
            from config_manager import ConfigManager
            self.config = ConfigManager()
        dialog = ScreenshotAIDialog(preview, self.config, self, reference_images=references)
        set_dialog_anchor(dialog, QRect(self.view.mapToGlobal(QPoint(0, 0)), self.view.size()))
        self._ai_dialogs.add(dialog)
        dialog.finished.connect(lambda _, d=dialog: self._ai_dialogs.discard(d))
        dialog.destroyed.connect(lambda _, d=dialog: self._ai_dialogs.discard(d))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def item_states(self):
        # 同 z 时 Qt 以插入顺序叠放，保存和撤销也按这个顺序重建。
        return [item.state() for item in reversed(self.image_items())]

    def annotation_states(self):
        return [ann.state() for ann in sorted(reversed(self.annotation_items()), key=lambda a: a.z_order)]

    def board_snapshot(self):
        return {'items': self.item_states(), 'annotations': self.annotation_states()}

    def _normalize_snapshot(self, snap):
        if isinstance(snap, dict):
            return {'items': list(snap.get('items', [])), 'annotations': list(snap.get('annotations', []))}
        return {'items': list(snap), 'annotations': self.annotation_states()}

    def _image_transform_map(self):
        return {it.uid: (it.x(), it.y(), it.scale()) for it in self.image_items()}

    def _current_view_zoom(self):
        return max(0.02, self.view.transform().m11())

    def _ui_px_to_scene(self, ui_px):
        return SF(float(ui_px)) / self._current_view_zoom()

    def _scene_to_ui_px(self, scene_val):
        return float(scene_val) * self._current_view_zoom() / max(1.0, ui_scale())

    def _sample_canvas_backdrop(self, scene_box, prev_key=None, *, under=None):
        """采样底层参考图片的局部区域供模糊压暗底衬使用；几何未变时直接命中缓存。"""
        bw, bh = scene_box.width(), scene_box.height()
        if bw < 0.08 or bh < 0.08:
            return ((), None)
        overlapping = [
            it for it in reversed(self.image_items())
            if (under is None or it.zValue() < under)
            and it.sceneBoundingRect().intersects(scene_box) and it.asset in self._images
        ]
        if not overlapping:
            return ((), None)
        qbox = (round(scene_box.x(), 3), round(scene_box.y(), 3), round(bw, 3), round(bh, 3))
        img_sig = tuple(
            (it.uid, it.asset, round(it.x(), 2), round(it.y(), 2), round(it.scale(), 4), round(it.zValue(), 2))
            for it in overlapping
        )
        sig = (qbox, img_sig)
        if prev_key is not None and sig == prev_key:
            return (sig, None)
        scale_f = min(32.0, 200.0 / max(0.2, max(bw, bh)))
        pw = max(2, int(round(bw * scale_f)))
        ph = max(2, int(round(bh * scale_f)))
        patch = QImage(pw, ph, QImage.Format_ARGB32_Premultiplied)
        patch.fill(Qt.transparent)
        painter = QPainter(patch)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.scale(pw / bw, ph / bh)
        painter.translate(-scene_box.x(), -scene_box.y())
        for it in overlapping:
            rect = it.mapRectToScene(it.body)
            src = self._images[it.asset].image
            painter.drawImage(rect, src, QRectF(src.rect()))
        painter.end()
        return (sig, patch)

    def _reposition_floating_bars(self):
        if not hasattr(self, 'annotation_bar') or not hasattr(self, 'palette_bar'):
            return
        self.annotation_bar.adjustSize()
        vw = max(1, self.view.width())
        vh = max(1, self.view.height())
        bw, bh = self.annotation_bar.width(), self.annotation_bar.height()
        base_x = (vw - bw) // 2 + self._bar_user_offset.x()
        base_y = vh - bh - S(6) + self._bar_user_offset.y()
        ax = max(S(2), min(base_x, max(S(2), vw - bw - S(2))))
        ay = max(S(2), min(base_y, max(S(2), vh - bh - S(2))))
        self.annotation_bar.move(ax, ay)
        self.annotation_bar.raise_()

        if self.palette_bar.isVisible():
            self.palette_bar.adjustSize()
            pw, ph = self.palette_bar.width(), self.palette_bar.height()
            px = max(S(2), min(ax + (bw - pw) // 2, max(S(2), vw - pw - S(2))))
            py = ay - ph + S(10)
            if py < S(2):
                py = min(max(S(2), vh - ph - S(2)), ay + bh - S(10))
            self.palette_bar.move(px, py)
            self.palette_bar.raise_()
        if hasattr(self, 'text_editor') and self.text_editor.isVisible():
            self.text_editor.raise_()

    def _on_annotation_bar_dragged(self, delta):
        self._bar_user_offset += delta
        self._reposition_floating_bars()

    def set_active_tool(self, tool_name):
        if self.text_editor.isVisible():
            self.text_editor.commit()
        self.view.cancel_active_stroke()
        if tool_name == 'arrow':
            tool_name = self.palette_bar.arrow_subtool
        self.active_tool = tool_name
        self.annotation_bar.select_tool(tool_name, emit_signal=False)
        self.view.apply_tool_cursor()
        self._refresh_palette_visibility()
        self.update_status()

    def _on_bar_tool_selected(self, tool_name):
        if tool_name == 'arrow':
            tool_name = self.palette_bar.arrow_subtool
        if self.text_editor.isVisible():
            self.text_editor.commit()
        self.view.cancel_active_stroke()
        self.active_tool = tool_name
        self.view.apply_tool_cursor()
        self._refresh_palette_visibility()
        self.update_status()

    def _refresh_palette_visibility(self):
        if self.active_tool in ANNOTATION_TOOLS:
            self.palette_bar.configure_for_tool(self.active_tool)
            self.palette_bar.show()
        elif self.active_tool == 'select':
            sel_anns = self.selected_annotation_items()
            if sel_anns:
                self._sync_palette_from_selection()
                self.palette_bar.show()
            else:
                self.palette_bar.hide()
        else:
            self.palette_bar.hide()
        self._reposition_floating_bars()

    def _sync_palette_from_selection(self):
        sel_anns = self.selected_annotation_items()
        if not sel_anns:
            if self.active_tool == 'select':
                self.palette_bar.hide()
            return
        ann = sel_anns[-1]
        self._syncing_palette = True
        try:
            ui_w = max(1, min(24, int(round(self._scene_to_ui_px(ann.width)))))
            ui_fs = max(10, min(72, int(round(self._scene_to_ui_px(ann.font_size)))))
            if ann.tool != 'text':
                self.palette_bar.current_width = ui_w
            self.palette_bar.set_color(ann.color, emit_signal=False)
            if ann.tool == 'rect':
                self.palette_bar.rect_blur_backdrop = (ann.backdrop == 'blur_dark')
                self.palette_bar.is_filled = bool(ann.fill) and not self.palette_bar.rect_blur_backdrop
            elif ann.tool == 'ellipse':
                self.palette_bar.is_filled = bool(ann.fill)
            elif ann.tool == 'text':
                self.palette_bar.text_backdrop = ann.backdrop
            elif ann.tool in ('arrow', 'line'):
                self.palette_bar.arrow_subtool = ann.tool
            self.palette_bar.configure_for_tool(ann.tool, font_size=ui_fs if ann.tool == 'text' else None)
            if self.active_tool == 'select':
                self.palette_bar.show()
                self._reposition_floating_bars()
        finally:
            self._syncing_palette = False

    def _apply_style_to_selected_annotations(self, mutator):
        if self._syncing_palette:
            return
        sel_anns = self.selected_annotation_items()
        if self.active_tool == 'select' and sel_anns:
            before = self.board_snapshot()
            for ann in sel_anns:
                ann.prepareGeometryChange()
                mutator(ann)
                ann.sync_z_value()
                ann.invalidate_backdrop_cache()
                ann.update()
            self.record_board_change(before, '修改标注样式')

    def _on_palette_color_changed(self, hex_code):
        if self._syncing_palette:
            return
        if self.text_editor.isVisible():
            self._edited_text_style_dirty = True
            self.text_editor.update_live_style(
                hex_code,
                SF(self.palette_bar.current_font_size),
                self.palette_bar.text_backdrop,
            )
            self.view.viewport().update()
            self.text_editor.editor.setFocus()
        self._apply_style_to_selected_annotations(lambda ann: setattr(ann, 'color', hex_code))

    def _on_palette_width_changed(self, val):
        if self._syncing_palette:
            return
        scene_w = self._ui_px_to_scene(val)
        def mutate(ann):
            if ann.tool == 'text':
                return
            ann.width = scene_w
            if ann.tool == 'serial':
                ann.font_size = self._ui_px_to_scene(11.0 + val * 1.4)
            elif ann.tool in ('arrow', 'line'):
                ann.font_size = self._ui_px_to_scene(max(12.0, 11.0 + val * 0.75))
        self._apply_style_to_selected_annotations(mutate)

    def _on_palette_font_size_changed(self, fs_px):
        if self._syncing_palette:
            return
        if self.text_editor.isVisible():
            self._edited_text_style_dirty = True
            self.text_editor.update_live_style(
                self.palette_bar.current_color,
                SF(fs_px),
                self.palette_bar.text_backdrop,
            )
            self.view.viewport().update()
            self.text_editor.editor.setFocus()
        scene_fs = self._ui_px_to_scene(fs_px)
        def mutate(ann):
            if ann.tool == 'text':
                ann.font_size = scene_fs
        self._apply_style_to_selected_annotations(mutate)

    def _on_palette_fill_toggled(self, checked):
        if self._syncing_palette:
            return
        def mutate(ann):
            if ann.tool in ('rect', 'ellipse'):
                ann.fill = bool(checked)
                if checked and ann.tool == 'rect' and ann.backdrop == 'blur_dark':
                    ann.backdrop = 'none'
        self._apply_style_to_selected_annotations(mutate)

    def _on_palette_rect_backdrop_toggled(self, checked):
        if self._syncing_palette:
            return
        def mutate(ann):
            if ann.tool == 'rect':
                ann.backdrop = 'blur_dark' if checked else 'none'
                if checked:
                    ann.fill = False
        self._apply_style_to_selected_annotations(mutate)

    def _on_palette_text_backdrop_changed(self, mode):
        if self._syncing_palette:
            return
        if self.active_tool == 'text':
            self.view.apply_tool_cursor()
        if self.text_editor.isVisible():
            self._edited_text_style_dirty = True
            self.text_editor.update_live_style(
                self.palette_bar.current_color,
                SF(self.palette_bar.current_font_size),
                mode,
            )
            self.view.viewport().update()
            self.text_editor.editor.setFocus()
        def mutate(ann):
            if ann.tool == 'text':
                ann.backdrop = mode
                if mode == 'callout':
                    _, _, _, box, _ = measure_text_layout(ann.text, ann.font_size, ann.start, backdrop='callout')
                    ann.end = effective_callout_tip(box, ann.start, ann.end, ann.font_size)
                bind_annotation_anchors(ann, self.image_items())
        self._apply_style_to_selected_annotations(mutate)

    def _on_palette_arrow_mode_changed(self, subtool):
        if self._syncing_palette:
            return
        if self.active_tool in ('arrow', 'line'):
            self.active_tool = subtool
            self.annotation_bar.select_tool(subtool, emit_signal=False)
        def mutate(ann):
            if ann.tool in ('arrow', 'line'):
                ann.tool = subtool
        self._apply_style_to_selected_annotations(mutate)

    def next_annotation_z(self):
        anns = self.annotation_items()
        return (max(a.z_order for a in anns) + 1.0) if anns else 1.0

    def next_serial_number(self):
        serials = [a.serial_num for a in self.annotation_items() if a.tool == 'serial']
        return (max(serials) + 1) if serials else 1

    def create_drawing_annotation(self, tool_name, scene_pt):
        backdrop = 'blur_dark' if (tool_name == 'rect' and self.palette_bar.rect_blur_backdrop) else 'none'
        fill = bool(self.palette_bar.is_filled) and backdrop == 'none'
        ui_w = float(self.palette_bar.current_width)
        if tool_name == 'serial':
            scene_fs = self._ui_px_to_scene(11.0 + ui_w * 1.4)
        elif tool_name in ('arrow', 'line'):
            scene_fs = self._ui_px_to_scene(max(12.0, 11.0 + ui_w * 0.75))
        else:
            scene_fs = self._ui_px_to_scene(self.palette_bar.current_font_size)
        state = {
            'id': uuid.uuid4().hex,
            'tool': tool_name,
            'color': self.palette_bar.current_color,
            'width': self._ui_px_to_scene(ui_w),
            'fill': fill,
            'backdrop': backdrop,
            'start': [scene_pt.x(), scene_pt.y()],
            'end': [scene_pt.x(), scene_pt.y()],
            'points': [[scene_pt.x(), scene_pt.y()]] if tool_name in ('pencil', 'marker') else [],
            'text': '',
            'font_size': scene_fs,
            'serial_num': self.next_serial_number() if tool_name == 'serial' else 1,
            'z': self.next_annotation_z(),
        }
        ann = ReferenceAnnotationItem(state, backdrop_provider=self._sample_canvas_backdrop)
        self._add_scene_layer(ann)
        return ann

    def begin_new_text_annotation(self, viewport_pt, scene_pt, callout_tip=None):
        if self.text_editor.isVisible():
            self.text_editor.commit()
        self._edited_text_style_dirty = False
        tip_copy = QPointF(callout_tip) if callout_tip is not None else None
        self._editing_text_state = ('new', QPointF(scene_pt), self.board_snapshot(), tip_copy)
        font_px = SF(self.palette_bar.current_font_size)
        pos_in_view = self.view.viewport().mapTo(self.view, viewport_pt)
        self.text_editor.open_at(
            pos_in_view,
            '',
            self.palette_bar.current_color,
            font_px,
            self.palette_bar.text_backdrop,
        )
        self.view.viewport().update()

    def edit_text_annotation(self, ann):
        if self.text_editor.isVisible():
            self.text_editor.commit()
        ann.bake_pos()
        before = self.board_snapshot()
        self._edited_text_style_dirty = False
        self._editing_text_state = ('edit', ann, before)
        ann.setVisible(False)
        visual_ui_fs = max(10, min(72, int(round(self._scene_to_ui_px(ann.font_size)))))
        self._syncing_palette = True
        try:
            self.palette_bar.set_color(ann.color, emit_signal=False)
            self.palette_bar.text_backdrop = ann.backdrop
            self.palette_bar.configure_for_tool('text', font_size=visual_ui_fs)
        finally:
            self._syncing_palette = False
        vp_pt = self.view.mapFromScene(ann.start)
        pos_in_view = self.view.viewport().mapTo(self.view, vp_pt)
        font_px = ann.font_size * self._current_view_zoom()
        self.text_editor.open_at(pos_in_view, ann.text, ann.color, font_px, ann.backdrop)
        self.view.viewport().update()

    def _on_text_editor_committed(self, text):
        ctx = self._editing_text_state
        style_dirty = self._edited_text_style_dirty
        self._editing_text_state = None
        self._edited_text_style_dirty = False
        self.view.viewport().update()
        if ctx is None:
            return
        mode = ctx[0]
        if mode == 'new':
            scene_pt, before = ctx[1], ctx[2]
            callout_tip = ctx[3] if len(ctx) > 3 else None
            if not text.strip():
                return
            bd = self.palette_bar.text_backdrop
            scene_fs = self._ui_px_to_scene(self.palette_bar.current_font_size)
            if bd == 'callout':
                _, _, _, box, _ = measure_text_layout(text, scene_fs, scene_pt, backdrop='callout')
                end_pt = callout_tip if callout_tip is not None else default_callout_tip(box, scene_fs)
            else:
                end_pt = QPointF(scene_pt)
            state = {
                'id': uuid.uuid4().hex,
                'tool': 'text',
                'color': self.palette_bar.current_color,
                'width': self._ui_px_to_scene(self.palette_bar.current_width),
                'fill': False,
                'backdrop': bd,
                'start': [scene_pt.x(), scene_pt.y()],
                'end': [end_pt.x(), end_pt.y()],
                'points': [],
                'text': text,
                'font_size': scene_fs,
                'serial_num': 1,
                'z': self.next_annotation_z(),
            }
            ann = ReferenceAnnotationItem(state, backdrop_provider=self._sample_canvas_backdrop)
            self._add_scene_layer(ann)
            bind_annotation_anchors(ann, self.image_items())
            ann.invalidate_backdrop_cache()
            ann.update()
            self.record_board_change(before, '添加文字标注')
        elif mode == 'edit':
            _, ann, before = ctx
            if ann.scene() is None:
                return
            ann.setVisible(True)
            if text.strip():
                ann.prepareGeometryChange()
                ann.text = text
                if style_dirty:
                    ann.color = self.palette_bar.current_color
                    ann.font_size = self._ui_px_to_scene(self.palette_bar.current_font_size)
                ann.backdrop = self.palette_bar.text_backdrop
                if ann.backdrop == 'callout':
                    _, _, _, box, _ = measure_text_layout(ann.text, ann.font_size, ann.start, backdrop='callout')
                    ann.end = effective_callout_tip(box, ann.start, ann.end, ann.font_size)
                bind_annotation_anchors(ann, self.image_items())
                ann.invalidate_backdrop_cache()
                ann.update()
                self.record_board_change(before, '编辑文字标注')
            else:
                self.scene.removeItem(ann)
                ann.deleteLater()
                self.record_board_change(before, '移除文字标注')

    def _on_text_editor_cancelled(self):
        ctx = self._editing_text_state
        self._editing_text_state = None
        self._edited_text_style_dirty = False
        self.view.viewport().update()
        if ctx is not None and ctx[0] == 'edit':
            ann = ctx[1]
            if ann.scene() is not None:
                ann.setVisible(True)
                ann.update()

    def edit_arrow_label(self, ann):
        text, ok = QInputDialog.getText(self, '箭头说明文字', '在箭头中部显示说明胶囊（留空则移除）：', text=ann.text)
        if ok:
            before = self.board_snapshot()
            ann.prepareGeometryChange()
            ann.text = text.strip()
            ann.update()
            self.record_board_change(before, '编辑箭头说明')

    def groups(self):
        groups = {}
        for item in self.image_items():
            if item.group_id:
                groups.setdefault(item.group_id,[]).append(item)
        return groups

    def group_at(self, point):
        """按放开位置找接收组；重叠时优先较小的组框，不依赖图片遮挡。"""
        candidates = []
        for group_id,members in self.groups().items():
            frame = group_frame(members)
            if frame.contains(point):
                candidates.append((frame.width()*frame.height(),-max(i.zValue() for i in members),group_id))
        return min(candidates)[2] if candidates else None

    def _assign_group(self, items, group_id):
        members = self.groups().get(group_id)
        if not members:
            return False
        name = members[0].group_name
        changed = False
        for item in items:
            if isinstance(item, ReferenceItem) and not item.group_id:
                item.group_id,item.group_name = group_id,name
                item.refresh_tooltip()
                changed = True
        return changed

    def layout_units(self, items):
        units = {}
        img_only = [i for i in items if isinstance(i, ReferenceItem)]
        for item in sorted(img_only,key=lambda i:(i.zValue(),i.uid)):
            key = ('group',item.group_id) if item.group_id else ('image',item.uid)
            units.setdefault(key,[]).append(item)
        return list(units.values())

    def _selection_changed(self):
        if self._selecting_group:
            return
        self._selecting_group = True
        try:
            selected = {i.group_id for i in self.selected_image_items() if i.group_id}
            for item in self.image_items():
                if item.group_id in selected:
                    item.setSelected(True)
        finally:
            self._selecting_group = False
        self._sync_palette_from_selection()
        self.update_status()

    def create_group(self):
        members = self.selected_image_items()
        if len(members) < 2:
            self.status.setText('请先选中至少两张图片，再打组')
            return
        name,ok = QInputDialog.getText(self,'创建分组','分组名称：',text=f'分组 {len(self.groups())+1}')
        if ok:
            self.group_selected(name)

    def group_selected(self, name):
        name = name.strip()
        members = self.selected_image_items()
        if len(members) < 2 or not name or len(name)>80:
            self.status.setText('请选择至少两张图片，名称需为 1～80 个字符')
            return False
        before = self.board_snapshot()
        before_transforms = self._image_transform_map()
        before_anns = {a['id']: a for a in before['annotations']}
        group_id = uuid.uuid4().hex
        for item in members:
            item.group_id, item.group_name = group_id,name
            item.refresh_tooltip()
        # 创建分组同时收紧成员间距；一次撤销可恢复打组前的全部位置与附着标注。
        self._compact_members(members)
        sync_annotations_with_image_transforms(
            before_transforms, self._image_transform_map(), before_anns, self.annotation_items()
        )
        self.record_board_change(before,'创建分组')
        return True

    def _compact_members(self, members):
        members = sorted(members,key=lambda i:(i.zValue(),i.uid))
        if len(members)<2:
            return
        rects = [item.sceneBoundingRect() for item in members]
        origin = QPointF(min(r.left() for r in rects), min(r.top() for r in rects))
        viewport = self.view.viewport().size()
        positions = pack_for_viewport([(r.width(),r.height()) for r in rects],
                                      (max(1,viewport.width()-32),max(1,viewport.height()-32)))
        for item,rect,(x,y) in zip(members,rects,positions):
            delta = origin+QPointF(x,y)-rect.topLeft()
            # 消除缩放后的小数抵消误差，重复整理不能产生空撤销步骤。
            delta = QPointF(0 if abs(delta.x())<1e-8 else delta.x(), 0 if abs(delta.y())<1e-8 else delta.y())
            item.setPos(item.pos()+delta)

    def compact_selected_groups(self):
        selected_ids = {i.group_id for i in self.selected_image_items() if i.group_id}
        if not selected_ids:
            self.status.setText('请先选中需要整理的分组')
            return
        before = self.board_snapshot()
        before_transforms = self._image_transform_map()
        before_anns = {a['id']: a for a in before['annotations']}
        members = []
        for group_id, group in self.groups().items():
            if group_id in selected_ids:
                self._compact_members(group)
                members.extend(group)
        sync_annotations_with_image_transforms(
            before_transforms, self._image_transform_map(), before_anns, self.annotation_items()
        )
        self.record_board_change(before,'整理组内图片')
        member_uids = {i.uid for i in members}
        attached = [a for a in self.annotation_items() if a.anchor_id in member_uids or a.end_anchor_id in member_uids]
        self.fit_items(list(members) + attached)

    def selected_group_id(self):
        selected = self.selected_image_items()
        groups = {i.group_id for i in selected}
        return next(iter(groups)) if len(groups)==1 and '' not in groups else None

    def rename_group(self):
        group_id = self.selected_group_id()
        if not group_id:
            self.status.setText('请先选中一个分组')
            return
        name,ok = QInputDialog.getText(self,'重命名分组','分组名称：',text=self.groups()[group_id][0].group_name)
        if ok:
            self.rename_selected_group(name)

    def rename_selected_group(self, name):
        name = name.strip()
        group_id = self.selected_group_id()
        if not group_id or not name or len(name)>80:
            self.status.setText('请选择一个分组，名称需为 1～80 个字符')
            return False
        before = self.board_snapshot()
        for item in self.groups()[group_id]:
            item.group_name = name
            item.refresh_tooltip()
        self.record_board_change(before,'重命名分组')
        return True

    def ungroup_selected(self):
        groups = {i.group_id for i in self.selected_image_items() if i.group_id}
        before = self.board_snapshot()
        for item in self.image_items():
            if item.group_id in groups:
                item.group_id = item.group_name = ''
                item.refresh_tooltip()
        self.record_board_change(before,'解散分组')

    def _ordered_layers(self):
        return [item for item in self.scene.items(Qt.AscendingOrder)
                if isinstance(item, (ReferenceItem, ReferenceAnnotationItem))]

    def _add_scene_layer(self, item):
        ordered = self._ordered_layers()
        self.scene.addItem(item)
        if not any(isinstance(previous, ReferenceAnnotationItem) and previous.layer_z is not None for previous in ordered):
            return
        is_image = isinstance(item, ReferenceItem)
        if not is_image and not (item.tool == 'rect' and item.backdrop == 'blur_dark'):
            return  # 新绘制的普通标注默认位于图片与已手动排序项的上方。
        insert = max((i + 1 for i, previous in enumerate(ordered) if isinstance(previous, ReferenceItem)), default=0)
        if not is_image:
            while (insert < len(ordered) and ordered[insert].tool == 'rect'
                   and ordered[insert].backdrop == 'blur_dark'):
                insert += 1
        left = ordered[insert - 1].zValue() if insert else -1
        right = ordered[insert].zValue() if insert < len(ordered) else left + 2
        z = (left + right) / 2
        if z > 10000 or not left < z < right:
            ordered.insert(insert, item)
            self._apply_layer_order(ordered)
        elif is_image:
            item.setZValue(z)
        else:
            item.layer_z = z
            item.sync_z_value()

    def _apply_layer_order(self, ordered):
        for z, item in enumerate(ordered):
            if isinstance(item, ReferenceItem):
                item.setZValue(z)
            else:
                item.layer_z = z
                item.sync_z_value()
                item.invalidate_backdrop_cache()

    def adjust_layer_order(self, direction, *, to_edge=False):
        """调整图片和标注的共同叠放顺序，保持多选项的相对层级。"""
        if self.text_editor.isVisible():
            return False
        stack = self._ordered_layers()
        selected = {item for item in stack if item.isSelected()}
        if not selected:
            self.status.setText('请先选中图片或标注')
            return False
        if to_edge:
            chosen = [item for item in stack if item in selected]
            others = [item for item in stack if item not in selected]
            ordered = others + chosen if direction > 0 else chosen + others
        else:
            ordered = stack.copy()
            indices = range(len(stack) - 2, -1, -1) if direction > 0 else range(1, len(stack))
            for index in indices:
                neighbor = index + direction
                if ordered[index] in selected and ordered[neighbor] not in selected:
                    ordered[index], ordered[neighbor] = ordered[neighbor], ordered[index]
        if ordered == stack:
            self.status.setText('选中内容已在最前' if direction > 0 else '选中内容已在最后')
            return False
        before = self.board_snapshot()
        self._apply_layer_order(ordered)
        if to_edge:
            label = '移到最前' if direction > 0 else '移到最后'
        else:
            label = '上移一层' if direction > 0 else '下移一层'
        self.record_board_change(before, label)
        return True

    def show_group_menu(self, position):
        menu = MacVectorMenu(parent=self)
        sel_imgs = self.selected_image_items()
        sel_anns = self.selected_annotation_items()
        if len(sel_anns) == 1 and not sel_imgs and sel_anns[0].tool in ('text', 'arrow'):
            target_ann = sel_anns[0]
            edit_act = menu.add_vector_action('编辑标注文字…', icon_name='text')
            if target_ann.tool == 'text':
                edit_act.triggered.connect(lambda: self.edit_text_annotation(target_ann))
            else:
                edit_act.triggered.connect(lambda: self.edit_arrow_label(target_ann))
            menu.addSeparator()
        copy_action = menu.add_vector_action('复制为图片  Ctrl+C', icon_name='copy')
        copy_action.setEnabled(bool(sel_imgs or sel_anns) and not self.export_task.busy)
        copy_action.triggered.connect(self.copy_selected)
        if sel_imgs or sel_anns:
            layers = MacVectorMenu('调整层级', menu)
            menu.addMenu(layers)
            for label, direction, edge in (
                ('上移一层\t+', 1, False), ('下移一层\t−', -1, False),
                ('移到最前', 1, True), ('移到最后', -1, True),
            ):
                action = layers.add_vector_action(label)
                action.triggered.connect(lambda checked=False, d=direction, e=edge: self.adjust_layer_order(d, to_edge=e))
        menu.addSeparator()
        create = menu.add_vector_action('打组…  Ctrl+G',icon_name='table')
        create.setEnabled(len(sel_imgs)>=2)
        create.triggered.connect(self.create_group)
        rename = menu.add_vector_action('重命名分组…  F2',icon_name='edit')
        rename.setEnabled(bool(self.selected_group_id()))
        rename.triggered.connect(self.rename_group)
        compact = menu.add_vector_action('整理组内图片',icon_name='table')
        compact.setEnabled(any(i.group_id for i in sel_imgs))
        compact.triggered.connect(self.compact_selected_groups)
        dissolve = menu.add_vector_action('解散组  Ctrl+Shift+G',icon_name='table')
        dissolve.setEnabled(any(i.group_id for i in sel_imgs))
        dissolve.triggered.connect(self.ungroup_selected)
        menu.addSeparator()
        compare = menu.add_vector_action('AI 对比选中图片…', icon_name='ask_ai')
        compare.setEnabled(2 <= len(sel_imgs) <= 6)
        compare.triggered.connect(self.compare_selected_images)
        if sel_imgs or sel_anns:
            menu.addSeparator()
            del_act = menu.add_vector_action('删除选中项  Delete', icon_name='close')
            del_act.triggered.connect(self.delete_selected)
        menu.exec_(position)
        menu.deleteLater()

    def image_for(self, key):
        if key not in self._images:
            self._images[key] = decode_image(self.assets[key])
        return self._images[key]

    def preview_for(self, key, side=0):
        marker = (self.view.transform().m11(), self.view.horizontalScrollBar().value(),
                  self.view.verticalScrollBar().value(), self.view.viewport().width(), self.view.viewport().height())
        if marker != self._preview_view:
            self._preview_view = marker
            self.preview_cache.new_view()
        return self.preview_cache.image_for(key, side, self._images[key])

    def _preview_changed(self, key):
        for item in self.image_items():
            if item.asset == key:
                item.update()

    def apply_board_state(self, item_states, annotation_states=()):
        if hasattr(self, 'text_editor') and self.text_editor.isVisible():
            self._editing_text_state = None
            self.text_editor.hide()
        self.scene.blockSignals(True)
        try:
            self.scene.clear()
            for state in item_states:
                self.scene.addItem(ReferenceItem(state, self.image_for(state['asset']), self.preview_for))
            for ann_state in annotation_states:
                self.scene.addItem(ReferenceAnnotationItem(ann_state, backdrop_provider=self._sample_canvas_backdrop))
        finally:
            self.scene.blockSignals(False)
        self._refresh_palette_visibility()

    def apply_items(self, states):
        self.apply_board_state(states, self.annotation_states())

    def record_change(self, before, label):
        after = self.item_states()
        if before != after:
            self.preview_cache.new_view()
            self.stack.push(LayoutCommand(self, {'items': before, 'annotations': self.annotation_states()}, self.board_snapshot(), label))

    def record_board_change(self, before_snapshot, label):
        if before_snapshot is None:
            return
        before = self._normalize_snapshot(before_snapshot)
        after = self.board_snapshot()
        if before != after:
            self.preview_cache.new_view()
            self.stack.push(LayoutCommand(self, before, after, label))

    def update_status(self, *args):
        if not hasattr(self, 'status'):
            return
        if hasattr(self, 'annotation_bar'):
            self.annotation_bar.set_undo_redo_enabled(self.stack.canUndo(), self.stack.canRedo())
        count = len(self.image_items())
        ann_count = len(self.annotation_items())
        selected = len(self.scene.selectedItems())
        if hasattr(self, 'ai_button'):
            self.ai_button.setEnabled(2 <= len(self.selected_image_items()) <= 6)
        groups = self.groups()
        copy_hint = ' · Ctrl+C 复制为图片' if selected else ''
        ann_part = f' · {ann_count} 标注' if ann_count else ''
        mode_hint = 'Esc 退回选择' if getattr(self, 'active_tool', 'select') != 'select' else 'V/1-9 标注 · Ctrl+G 打组'
        self.status.setText(
            f'{count} 张 · {len(groups)} 组{ann_part} · 选中 {selected} · {self.view.transform().m11():.0%}{copy_hint}   |   滚轮缩放 · 空格/中键平移 · {mode_hint}'
        )
        self.view.viewport().update()
        title = self.file_path.stem if self.file_path else '参考画布'
        self.hud_title_lbl.setText(title + (' · 已修改' if not self.stack.isClean() else ''))

    def _import_destination(self, point):
        # 在入队时绑定目标，不让异步解码期间的选择变化把图片送到另一个组。
        if point is not None:
            return QPointF(point),self.group_at(point)
        group_id = self.selected_group_id()
        if group_id:
            bounds = item_bounds(self.groups()[group_id])
            return QPointF(bounds.left()+2,bounds.bottom()+16),group_id
        return self.view.mapToScene(self.view.viewport().rect().center()),None

    def add_image(self, image, name='截图', point=None):
        self.ensure_loaded()
        if len(self.image_items()) >= 1000:
            raise ValueError('画布最多容纳 1000 张图片')
        data = encode_image(image)
        position,group_id = self._import_destination(point)
        return self._add_prepared(data, hashlib.sha256(data).hexdigest(), decode_image(data), name, position, group_id)

    def _add_prepared(self, data, key, preview, name, point, group_id=None):
        if len(self.image_items()) >= 1000:
            raise ValueError('画布最多容纳 1000 张图片')
        if key not in self.assets and sum(map(len, self.assets.values()))+len(data) > 512*1024*1024:
            raise ValueError('画布图片总大小超过 512 MiB，请另建画布')
        preview = self._images.get(key) or preview
        total_bytes = sum(im.image.sizeInBytes() for k, im in self._images.items() if k != key)
        if total_bytes+preview.image.sizeInBytes() > THUMB_BUDGET:
            raise ValueError('画布预览内存已达上限，请另建画布')
        self.assets[key] = data
        self._images[key] = preview
        before = self.board_snapshot()
        point = point if point is not None else self.view.mapToScene(self.view.viewport().rect().center())
        z = max((state['z'] for state in before['items']), default=-1) + 1
        if z > 10000:
            # 旧工程可能已经用到文件允许的最大层级；按当前叠放顺序腾出位置。
            for layer, existing in enumerate(reversed(self.image_items())):
                existing.setZValue(layer)
            z = len(before['items'])
        item = ReferenceItem(
            dict(id=uuid.uuid4().hex, asset=key, name=name, x=point.x(), y=point.y(), scale=1, z=z),
            preview,
            self.preview_for,
        )
        self.scene.clearSelection()
        self._add_scene_layer(item)
        self._assign_group([item],group_id)
        item.setSelected(True)
        if not before['items'] and not before['annotations']:
            self.view.centerOn(item.sceneBoundingRect().center())
        self.record_board_change(before, '加入图片')
        self.update_status()
        return item

    def add_image_async(self, image, name='截图', point=None):
        self.ensure_loaded()
        if image.isNull() or image.width()*image.height() > 40_000_000:
            raise ValueError('图片为空或超过 4000 万像素，请缩小后加入')
        size = image.sizeInBytes()
        if self._queued_image_bytes + size > 256*1024*1024:
            raise ValueError('待处理图片已达内存上限，请稍后再加入')
        # QImage 隐式共享提供调用时快照，后续剪贴板或截图内容变化不会改动它。
        snapshot = QImage(image)
        position,group_id = self._import_destination(point)
        self._queued_image_bytes += size
        def prepare(cancel):
            data = encode_image(snapshot)
            check_cancelled(cancel)
            return data, hashlib.sha256(data).hexdigest(), decode_image(data)
        def ready(prepared):
            # 即使交付因画布容量失败，也只扣除一次排队内存。
            self._add_prepared(*prepared, name, position, group_id)
            self._queued_image_bytes -= size
        def failed(message):
            self._queued_image_bytes -= size
            self.status.setText(f'{name}：{message}')
        self.import_jobs.submit(prepare, ready, failed)

    def add_files(self, paths, point=None):
        self.ensure_loaded()
        point,group_id = self._import_destination(point)
        for index, value in enumerate(paths):
            path = Path(value)
            position = point + QPointF(index*36, index*36)
            def prepare(cancel, path=path):
                if not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
                    raise ValueError('文件不存在或超过 64 MiB')
                reader = QImageReader(str(path))
                reader.setAutoTransform(True)
                size = reader.size()
                if not size.isValid() or size.width()*size.height() > 40_000_000:
                    raise ValueError('格式不支持或图片过大')
                image = reader.read()
                check_cancelled(cancel)
                data = encode_image(image)
                del image
                check_cancelled(cancel)
                return data, hashlib.sha256(data).hexdigest(), decode_image(data)
            self.import_jobs.submit(
                prepare,
                lambda prepared, name=path.name, pos=position: self._add_prepared(*prepared, name, pos, group_id),
                lambda message, name=path.name: self.status.setText(f'{name}：{message}'),
            )

    def choose_images(self):
        paths, _ = QFileDialog.getOpenFileNames(self, '添加参考图片', '', '图片 (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff)')
        self.add_files(paths)

    def import_mime(self, mime, point=None):
        if mime.hasUrls():
            self.add_files([u.toLocalFile() for u in mime.urls() if u.isLocalFile()], point)
        elif mime.hasImage():
            try:
                self.add_image_async(QImage(mime.imageData()), '剪贴板图片', point)
            except Exception as exc:
                self.status.setText(str(exc))

    def paste(self):
        self.import_mime(QApplication.clipboard().mimeData())

    def request_capture(self):
        self.hide()
        self.captureRequested.emit()

    def select_all(self):
        for item in self.scene.items():
            item.setSelected(True)

    def delete_selected(self):
        sel_imgs = self.selected_image_items()
        sel_anns = self.selected_annotation_items()
        if not sel_imgs and not sel_anns:
            return
        before = self.board_snapshot()
        deleted_img_ids = {img.uid for img in sel_imgs}
        to_remove = list(sel_imgs) + list(sel_anns)
        removed_ids = {it.uid for it in to_remove}
        if deleted_img_ids:
            for ann in self.annotation_items():
                if ann.uid in removed_ids:
                    continue
                if ann.anchor_id in deleted_img_ids and (not ann.end_anchor_id or ann.end_anchor_id in deleted_img_ids):
                    to_remove.append(ann)
                    removed_ids.add(ann.uid)
                else:
                    if ann.anchor_id in deleted_img_ids:
                        ann.anchor_id = ''
                    if ann.end_anchor_id in deleted_img_ids:
                        ann.end_anchor_id = ''
        for item in to_remove:
            self.scene.removeItem(item)
            item.deleteLater()
        self.record_board_change(before, '移除图片' if sel_imgs else '移除标注')
        self._refresh_palette_visibility()

    def arrange(self):
        # 只选中一个组时，按钮直接整理组内，避免对整组零位移而看起来无效。
        if self.selected_group_id():
            self.compact_selected_groups()
            return
        items = self.selected_image_items()
        if len(items) < 2:
            items = self.image_items()
        if not items:
            return
        before = self.board_snapshot()
        before_transforms = self._image_transform_map()
        before_anns = {a['id']: a for a in before['annotations']}
        # 固定排序使连续点击结果稳定，不受上一轮排列后坐标变化影响。
        units = self.layout_units(items)
        bounds = [group_frame(unit) if unit[0].group_id else item_bounds(unit) for unit in units]
        origin = QPointF(min(r.left() for r in bounds), min(r.top() for r in bounds))
        sizes = [(r.width(),r.height()) for r in bounds]
        viewport = self.view.viewport().size()
        positions = pack_for_viewport(sizes, (max(1, viewport.width()-32), max(1, viewport.height()-32)))
        for unit,rect,(x,y) in zip(units,bounds,positions):
            delta = origin+QPointF(x,y)-rect.topLeft()
            for item in unit:
                item.setPos(item.pos()+delta)
        sync_annotations_with_image_transforms(
            before_transforms, self._image_transform_map(), before_anns, self.annotation_items()
        )
        self.record_board_change(before, '排列图片')
        img_uids = {i.uid for i in items}
        attached = [a for a in self.annotation_items() if a.anchor_id in img_uids or a.end_anchor_id in img_uids]
        self.fit_items(list(items) + attached)

    def fit_all(self):
        self.fit_items(self.scene.items())

    def fit_items(self, items):
        if items:
            bounds = QRectF()
            for item in items:
                if isinstance(item, ReferenceAnnotationItem):
                    bounds = bounds.united(item.mapRectToScene(item.visual_rect()))
                else:
                    bounds = bounds.united(item.sceneBoundingRect())
            for unit in self.layout_units(items):
                if unit[0].group_id:
                    bounds = bounds.united(group_frame(unit))
            viewport = self.view.viewport().size()
            zoom = min(max(1, viewport.width()-32)/max(1.0, bounds.width()), max(1, viewport.height()-32)/max(1.0, bounds.height()))
            target = max(.02, min(8, zoom))
            self.view.resetTransform()
            self.view.scale(target, target)
            self.view.centerOn(bounds.center())
        else:
            self.view.resetTransform()
            self.view.centerOn(0, 0)
        if self.active_tool == 'select' and self.selected_annotation_items():
            self._sync_palette_from_selection()
        self.update_status()

    def toggle_top(self, checked):
        self._finish_entrance_motion()
        geometry = self.geometry()
        maximized = self.isMaximized()
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) != bool(checked):
            # 切换置顶会重建原生窗口并重新显示；这次显示只是恢复原位，不重放入场动画。
            self._restore_without_animation = True
            self.setWindowFlag(Qt.WindowStaysOnTopHint, checked)
        if maximized:
            self.showMaximized()
        else:
            self.show()
            self.setGeometry(geometry)

    def document(self):
        center = self.view.mapToScene(self.view.viewport().rect().center())
        anns = self.annotation_states()
        version = 3 if anns else (2 if self.groups() else 1)
        doc = dict(
            version=version,
            items=self.item_states(),
            view={'center': [center.x(), center.y()], 'zoom': self.view.transform().m11()},
            always_on_top=self.top_button.isChecked(),
        )
        if anns:
            doc['annotations'] = anns
        return doc

    def save_to(self, path):
        if self.text_editor.isVisible():
            self.text_editor.commit()
        save_document(path, self.document(), self.assets)
        self.file_path = Path(path)
        self.stack.setClean()
        self.update_status()

    def show_export_menu(self):
        menu = MacVectorMenu(parent=self)
        all_action = menu.add_vector_action('导出全部图片…', icon_name='save')
        all_action.setEnabled(bool(self.scene.items()))
        all_action.triggered.connect(self.export_all)
        selected_action = menu.add_vector_action('导出选中图片…', icon_name='capture')
        selected_action.setEnabled(bool(self.scene.selectedItems()))
        selected_action.triggered.connect(self.export_selected)
        copy_action = menu.add_vector_action('复制选中内容为图片  Ctrl+C', icon_name='copy')
        copy_action.setEnabled(bool(self.scene.selectedItems()) and not self.export_task.busy)
        copy_action.triggered.connect(self.copy_selected)
        menu.exec_(self.export_button.mapToGlobal(QPoint(0,self.export_button.height())))
        menu.deleteLater()

    def export_all(self):
        self._choose_export(False)

    def export_selected(self):
        self._choose_export(True)

    def _choose_export(self, selected_only):
        if self.export_task.busy:
            return
        items = self.scene.selectedItems() if selected_only else self.scene.items()
        if not items:
            self.status.setText('请先选中要导出的图片' if selected_only else '请先加入图片')
            return
        suggested = self.file_path.with_suffix('.png') if self.file_path else Path('参考画布.png')
        path,_ = QFileDialog.getSaveFileName(self, '导出选中图片' if selected_only else '导出全部图片', str(suggested), 'PNG 图片 (*.png)')
        if path:
            if not path.lower().endswith('.png'):
                path += '.png'
            self.export_to(path, selected_only=selected_only)

    def _render_snapshot(self, selected_only):
        # GUI 线程只取不可变快照；后台不读取图元，也不使用低分辨率预览缓存。
        ordered_scene = self.scene.items(Qt.AscendingOrder)
        img_items = [
            item for item in ordered_scene
            if isinstance(item, ReferenceItem) and (not selected_only or item.isSelected())
        ]
        if selected_only:
            sel_img_uids = {item.uid for item in img_items}
            ann_items = [
                ann for ann in ordered_scene
                if isinstance(ann, ReferenceAnnotationItem) and (
                    ann.isSelected()
                    or (ann.anchor_id in sel_img_uids and (not ann.end_anchor_id or ann.end_anchor_id in sel_img_uids))
                )
            ]
        else:
            ann_items = [ann for ann in ordered_scene if isinstance(ann, ReferenceAnnotationItem)]
        if not img_items and not ann_items:
            self.status.setText('没有可导出的图片')
            return False
        layers = []
        grouped = {}
        for item in img_items:
            rect = item.mapRectToScene(item.body)
            layers.append((item.asset,rect.x(),rect.y(),rect.width(),rect.height(),item.zValue()))
            if item.group_id:
                name,bounds = grouped.get(item.group_id,(item.group_name,QRectF()))
                grouped[item.group_id] = (name,bounds.united(rect))
        groups = tuple((name,r.x(),r.y(),r.width(),r.height()) for name,r in grouped.values())
        annotations = tuple(ann.state() for ann in ann_items)
        assets = {item.asset:self.assets[item.asset] for item in img_items}
        return layers, assets, groups, annotations

    def export_to(self, path, selected_only=False):
        if self.export_task.busy:
            return False
        if self.text_editor.isVisible():
            self.text_editor.commit()
        snapshot = self._render_snapshot(selected_only)
        if not snapshot:
            return False
        layers, assets, groups, annotations = snapshot
        self._export_operation = '导出'
        self.status.setText('正在导出 PNG…')
        self.export_task.start(lambda cancel: export_png(path,layers,assets,cancel,groups=groups,annotations=annotations))
        return True

    def _clipboard_changed(self):
        self._clipboard_revision += 1

    def copy_selected(self):
        if self.text_editor.isVisible():
            self.text_editor.editor.copy()
            return False
        if self.export_task.busy:
            self.status.setText('正在处理图片，请稍后再复制')
            return False
        snapshot = self._render_snapshot(True)
        if not snapshot:
            self.status.setText('请先选中要复制的图片或标注')
            return False
        layers, assets, groups, annotations = snapshot
        revision = self._clipboard_revision
        def work(cancel):
            result = render_clipboard_image(layers, assets, cancel, groups=groups, annotations=annotations)
            result['clipboard_revision'] = revision
            return result
        self._export_operation = '复制'
        self.status.setText('正在合成选中图片…')
        self.export_task.start(work)
        return True

    def _export_ready(self, result):
        if 'image' in result:
            if result['clipboard_revision'] != self._clipboard_revision:
                self.status.setText('剪贴板已更新，未覆盖；请重新按 Ctrl+C 复制图片')
                return
            mime = QMimeData()
            mime.setImageData(result['image'])
            mime.setData('image/png', result['png'])
            QApplication.clipboard().setMimeData(mime)
            suffix = ' · 已按大图上限等比缩小' if result['reduced'] else ''
            self.status.setText(f"已复制为图片 · {result['width']} × {result['height']}{suffix} · 可直接粘贴发送")
            return
        suffix = ' · 已按大图上限等比缩小' if result['reduced'] else ''
        self.status.setText(f"已导出 {Path(result['path']).name} · {result['width']} × {result['height']}{suffix}")

    def save_async(self, path, on_saved=None):
        if self.text_editor.isVisible():
            self.text_editor.commit()
        snapshot = {}
        def prepare():
            document = self.document()
            snapshot.update(document=document, index=self.stack.index())
            assets = dict(self.assets)
            def write(cancel):
                check_cancelled(cancel)
                save_document(path, document, assets)
            return write
        def ready(_):
            self.file_path = Path(path)
            # 写盘期间的新编辑仍须保存，不能让较早快照把它标记为已保存。
            unchanged = (
                self.stack.index() == snapshot['index']
                and self.item_states() == snapshot['document']['items']
                and self.annotation_states() == snapshot['document'].get('annotations', [])
            )
            if unchanged:
                self.stack.setClean()
            self.update_status()
            if callable(on_saved) and unchanged:
                on_saved()
        self.import_jobs.submit(prepare, ready,
                                lambda message: self.status.setText(f'保存失败：{message}'),
                                prepare=True)

    def save(self, on_saved=None):
        if self.file_path:
            self.save_async(self.file_path, on_saved)
        else:
            self.save_as(on_saved)

    def save_as(self, on_saved=None):
        path, _ = QFileDialog.getSaveFileName(self, '保存参考画布', str(self.file_path or '参考画布.lumiref'), 'LumiPin 参考画布 (*.lumiref)')
        if path:
            if not path.lower().endswith('.lumiref'):
                path += '.lumiref'
            self.save_async(path, on_saved)

    @staticmethod
    def _read_project(path, cancel=None):
        document, assets = load_document(path)
        # 全部解码验证成功后才替换现有画布，损坏文件不会清掉当前工作。
        images = {}
        total_bytes = 0
        for key, data in assets.items():
            check_cancelled(cancel)
            preview = decode_image(data)
            total_bytes += preview.image.sizeInBytes()
            if total_bytes > THUMB_BUDGET:
                raise ValueError('画布缩略图内存超过 64 MiB')
            images[key] = preview
        return document, assets, images

    def load_path(self, path, session=False):
        self._apply_project(path, session, self._read_project(path))

    def load_path_async(self, path, session=False):
        self.status.setText('正在恢复画布…' if session else '正在打开画布…')
        snapshot = {}
        def prepare():
            snapshot.update(items=self.item_states(), annotations=self.annotation_states(), index=self.stack.index(), protected=False)
            def read(cancel):
                try:
                    return self._read_project(path, cancel)
                except TaskCancelled:
                    raise
                except Exception:
                    if session:
                        backup = self.session_path.with_name(self.session_path.name + '.recovery-' + uuid.uuid4().hex[:8])
                        try:
                            shutil.copy2(self.session_path, backup)
                        except OSError:
                            snapshot['protected'] = True
                    raise
            return read
        def failed(message):
            if session:
                self._session_protected = snapshot.get('protected', False)
                self.status.setText(f'上次画布未能恢复：{message}；原文件已保留')
            else:
                self.status.setText(f'打开失败：{message}')
        def ready(project):
            if (
                self.item_states() != snapshot['items']
                or self.annotation_states() != snapshot['annotations']
                or self.stack.index() != snapshot['index']
            ):
                failed('读取期间画布有修改，已保留当前内容，请重新打开')
                return
            visible = self.isVisible()
            self._apply_project(path, session, project)
            if visible:
                self.show()  # 置顶标志变化可能暂时隐藏原窗口。
        self.import_jobs.submit(prepare, ready, failed, prepare=True)

    def _apply_project(self, path, session, project):
        document, assets, images = project
        self.preview_cache.clear()
        self.assets, self._images = assets, images
        self.apply_board_state(document['items'], document.get('annotations', []))
        self.set_active_tool('select')
        self.stack.clear()
        self.file_path = Path(document['file_path']) if session and document.get('file_path') else (None if session else Path(path))
        if session and document.get('dirty'):
            self.stack.resetClean()
        view = document.get('view', {'zoom':1, 'center':[0,0]})
        self.view.resetTransform()
        self.view.scale(view['zoom'], view['zoom'])
        self.view.centerOn(*view['center'])
        self.top_button.setChecked(bool(document.get('always_on_top', True)))
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self.top_button.isChecked())
        self._loaded = True
        self.update_status()

    def _allow_replace(self, after_save=None):
        if self.import_jobs.busy:
            self.status.setText('正在处理图片或保存，请完成后再打开或新建画布')
            return False
        if self.stack.isClean():
            return True
        answer = QMessageBox.question(self, '保存当前画布', '当前画布有修改，是否先保存？', QMessageBox.Save|QMessageBox.Discard|QMessageBox.Cancel, QMessageBox.Save)
        if answer == QMessageBox.Cancel:
            return False
        if answer == QMessageBox.Save:
            self.save(on_saved=after_save)
            return False
        return True

    def open(self):
        path, _ = QFileDialog.getOpenFileName(self, '打开参考画布', '', 'LumiPin 参考画布 (*.lumiref)')
        def replace():
            self.load_path_async(path)
        if path and self._allow_replace(replace):
            replace()

    def new(self):
        if self._allow_replace(self._new_empty):
            self._new_empty()

    def _new_empty(self):
        if self.text_editor.isVisible():
            self.text_editor.cancel()
        self.view.cancel_active_stroke()
        self.set_active_tool('select')
        self.scene.clear()
        self.stack.clear()
        self.assets.clear()
        self._images.clear()
        self.preview_cache.clear()
        self.file_path = None
        self.fit_all()

    def _session_document(self):
        if self._session_protected:
            if self.file_path and self.stack.isClean():
                return None  # 用户已另存；继续保护无法备份的旧恢复副本。
            raise RuntimeError('原恢复文件无法备份，已保留原文件；请手动另存当前画布')
        if not self._loaded:
            return None
        document = self.document()
        document['file_path'] = str(self.file_path) if self.file_path else ''
        document['dirty'] = not self.stack.isClean()
        return document

    def save_session(self):
        if self.import_jobs.busy:
            raise RuntimeError('画布仍在处理图片或保存，请稍后再退出')
        if self.text_editor.isVisible():
            self.text_editor.commit()
        document = self._session_document()
        if document is not None:
            save_document(self.session_path, document, self.assets)

    def flush_session(self, on_saved, on_failed, valid=None):
        """等已有任务交付后写入最新快照；写盘期间的新编辑也必须落盘。"""
        snapshot = {}
        def prepare():
            if valid is not None and not valid():
                return lambda cancel: None
            document = self._session_document()
            snapshot['document'] = document
            assets = dict(self.assets)
            def write(cancel):
                check_cancelled(cancel)
                if document is not None:
                    save_document(self.session_path, document, assets)
            return write
        def ready(_):
            def drained():
                if valid is not None and not valid():
                    return
                try:
                    if snapshot['document'] != self._session_document():
                        self.flush_session(on_saved, on_failed, valid)
                    else:
                        on_saved()
                except Exception as exc:
                    on_failed(str(exc))
            # 等排队导入实际交付后再核对，而不是让两个保存任务互相等待。
            self.import_jobs.when_idle(drained)
        self.import_jobs.submit(prepare, ready, on_failed, prepare=True)

    def done(self, result):
        for dialog in list(self._ai_dialogs):
            self._ai_dialogs.discard(dialog)
            dialog.close()
        if self.text_editor.isVisible():
            self.text_editor.commit()
        self.view.cancel_active_stroke()
        self.export_task.cancel()
        if self._pending_close is not None:
            return
        token = object()
        self._pending_close = token
        self.hide()
        def saved():
            self._pending_close = None
            super(ReferenceBoard, self).done(result)
            # 持久化成功且未重新打开，才释放预览与撤销历史。
            self.scene.clear()
            self.stack.clear()
            self.assets.clear()
            self._images.clear()
            self.preview_cache.clear()
            self._loaded = False
        def failed(message):
            if self._pending_close is not token:
                return
            self._pending_close = None
            self.show()
            self.status.setText(f'本地恢复副本保存失败，画布已保留：{message}')
        self.flush_session(saved, failed, lambda: self._pending_close is token)
