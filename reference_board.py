"""参考图画布：多图整理、自由视角、可撤销编辑与嵌入图片的本地文件。"""
import ctypes
from ctypes import wintypes
import hashlib
import math
from collections import deque
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
import shutil
import stat
from time import monotonic
from typing import Callable
import uuid

from PyQt5.QtCore import QByteArray, QBuffer, QEvent, QIODevice, QMimeData, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QContextMenuEvent, QImage, QKeySequence, QMouseEvent, QPainter, QPainterPath, QPainterPathStroker, QPen, QRegion
from PyQt5.QtWidgets import (
    QApplication, QAbstractButton, QDialog, QFileDialog, QGraphicsItem, QGraphicsObject, QGraphicsScene, QGraphicsView, QGridLayout,
    QHBoxLayout, QInputDialog, QLabel, QMessageBox, QShortcut, QSizeGrip, QUndoCommand, QUndoStack, QVBoxLayout,
)
from pro_features import ProHudDialog, RecorderVectorButton
from ui_theme import S, SF, is_dark_mode, ui_scale
from window_layout import clamp_window_rect
from reference_document import (
    MAX_BOARD_IMAGES, MAX_DOCUMENT_BYTES, MAX_IMAGE_BYTES, OutputConflict, OutputTarget, load_document, save_document,
)
from reference_layout import pack_for_viewport
from background_tasks import LatestTask
from clipboard_images import MAX_PENDING_BYTES, image_paths_from_text, native_image, png_format, snapshot_png
from reference_export import export_png, render_clipboard_image
from serial_jobs import SerialJobs
from reference_preview import BoardImageReader, DetailCache, THUMB_BUDGET, decode_preview as decode_image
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
    serialize_annotation,
    sync_annotations_with_image_transforms,
)
from task_control import TaskCancelled, check_cancelled
from reference_menu import KEY_ALIASES, TOOL_KEYS, ReferenceMenu


class _MinMaxInfo(ctypes.Structure):
    _fields_ = [(name, wintypes.POINT) for name in
                ('ptReserved', 'ptMaxSize', 'ptMaxPosition', 'ptMinTrackSize', 'ptMaxTrackSize')]


def _import_paths(mime):
    if mime.hasUrls():
        return [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]
    # 图像来源常附带文本，只有纯路径文本才当作文件列表导入。
    if mime.hasText() and not mime.hasImage() and not png_format(mime):
        return image_paths_from_text(mime.text(), limit=MAX_BOARD_IMAGES)
    return ()


def _can_import_mime(mime):
    # 打开菜单或拖动时只判断格式与路径语法，不读取图片、访问文件系统或下载链接。
    try:
        return mime is not None and bool(mime.hasImage() or png_format(mime) or _import_paths(mime))
    except ValueError:
        return False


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


def _read_import_image(path, cancel):
    # 磁盘或共享目录可能长时间无响应，读取文件时不要占用预览、导出共用的 Qt 解码锁。
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_IMAGE_BYTES:
        raise ValueError('不是普通文件或超过 64 MiB')
    check_cancelled(cancel)
    data = QByteArray()
    data.reserve(info.st_size)
    with path.open('rb') as stream:
        while True:
            check_cancelled(cancel)
            chunk = stream.read(min(1024 * 1024, MAX_IMAGE_BYTES - len(data) + 1))
            if not chunk:
                break
            if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                raise ValueError('文件超过 64 MiB')
            data.append(chunk)
    check_cancelled(cancel)
    buffer = QBuffer(data)
    buffer.open(QIODevice.ReadOnly)
    # 网页图片的扩展名可能不可靠。TGA 等格式可能猜错尺寸并在解码时才失败，再按扩展名重试。
    suffix = path.suffix[1:].lower().encode('ascii', 'ignore')
    for hint in (b'', suffix) if suffix else (b'',):
        check_cancelled(cancel)
        buffer.seek(0)
        reader = BoardImageReader(buffer, hint)
        reader.setAutoTransform(True)
        size = reader.size()
        if not size.isValid():
            continue
        if size.width() * size.height() > 40_000_000:
            raise ValueError('图片超过 4000 万像素')
        check_cancelled(cancel)
        image = reader.read()
        if not image.isNull():
            return image
    raise ValueError('图片损坏或格式不支持')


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


def _group_append_position(members, item):
    """组内自动添加只排新图。末行右侧还有位置就续排，否则在组底另起一行。"""
    rects = [member.sceneBoundingRect() for member in members]
    left = min(rect.left() for rect in rects)
    right = max(rect.right() for rect in rects)
    last = max(rects, key=lambda rect: rect.bottom())
    gap = 16  # 与组内智能排列的默认行列间距相同。
    row_right = max(rect.right() for rect in rects if rect.bottom() > last.top() - gap + 1e-8)
    bounds = item.boundingRect()
    if row_right + gap + bounds.width() <= right + 1e-8:
        start = QPointF(row_right + gap, last.top())
    else:
        start = QPointF(left, last.bottom() + gap)
    return start - bounds.topLeft()


def _nearest_corner(region, preferred):
    """把目标点投到各块可放置区域上，等距时优先向右、向下。"""
    candidates = (
        QPointF(max(r.left(), min(preferred.x(), r.right())),
                max(r.top(), min(preferred.y(), r.bottom()))) for r in region.rects()
    )
    def score(p):
        delta = p - preferred
        return QPointF.dotProduct(delta, delta), -p.x(), -p.y()
    return min(candidates, key=score)


def _free_origins(region, obstacles, width, height, gap):
    """将障碍物向左上扩展新图的尺寸，剩下的点都可作为新图左上角。"""
    free = QRegion(region)
    for rect in obstacles:
        blocked = QRect(QPoint(math.floor(rect.left()-width-gap)+1, math.floor(rect.top()-height-gap)+1),
                        QPoint(math.ceil(rect.right()+gap)-1, math.ceil(rect.bottom()+gap)-1))
        free -= QRegion(blocked)
        if free.isEmpty():
            break
    return free


def _auto_image_position(item, viewport, occupied, overlays):
    """截图和粘贴共用空位。只移动新图，空间不足时优先避开画布内容。"""
    current = item.sceneBoundingRect()
    if (viewport.contains(current) and not any(current.intersects(rect) for rect in occupied)
            and not any(current.intersects(rect) for rect in overlays)):
        return item.pos()

    w, h = current.width(), current.height()
    preferred = viewport.center() - QPointF(w/2, h/2)
    offset = item.boundingRect().topLeft()
    # 先留出与组内排列相同的空隙，视野较挤时再允许贴边。
    limits = QRect(QPoint(math.ceil(viewport.left()), math.ceil(viewport.top())),
                   QPoint(math.floor(viewport.right()-w), math.floor(viewport.bottom()-h)))
    if limits.isValid():
        fallback = None
        for gap in (16, 0):
            free = _free_origins(limits, occupied, w, h, gap)
            if free.isEmpty():
                continue
            clear = _free_origins(free, overlays, w, h, 2)
            if not clear.isEmpty():
                return _nearest_corner(clear, preferred) - offset
            if fallback is None:
                fallback = free
        if fallback is not None:
            return _nearest_corner(fallback, preferred) - offset

    # 放不下整张时允许局部重叠，只避开已有图片的左上角。把新图中心留在视口中间一半，
    # 避免连续加入时新图越来越偏。能完整显示时仍限制在视口内。
    span = QPointF(viewport.width()/4, viewport.height()/4)
    area = QRectF(preferred-span, preferred+span).toAlignedRect()
    if limits.isValid():
        area = area.intersected(limits)
    step = min(20.0, area.width()/10, area.height()/10)
    free = QRegion(area)
    for rect in occupied:
        corner = rect.topLeft()
        free -= QRegion(QRectF(corner.x()-step, corner.y()-step, step*2, step*2).toAlignedRect())
        if free.isEmpty():
            return preferred - offset
    return _nearest_corner(free, preferred) - offset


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
        self._wheel_series = None
        self._last_wheel_time = 0.0
        # 一次左键操作共享一个起点。后台导入只把新图片补到起点，不记录未松手的中间帧。
        self._before = None
        self._before_img_transforms = None
        self._previous_img_transforms = None
        self._before_ann_map = None
        self._space = False
        self._nudge_hold = None
        self._last_drag_pos = None
        self._resize_drag = None
        self._group_drag = None
        self._handle_drag = None
        self._callout_body_drag = None
        self._callout_draft = None
        self._drawing_item = None
        self._erasing = False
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

    def reset_gesture(self):
        """场景重建之前放开图元引用，防止松手时继续访问已销毁的对象。"""
        self._wheel_series = None
        self._nudge_hold = None
        if self._resize_drag is not None:
            self.viewport().unsetCursor()
        self._before = None
        self._before_img_transforms = self._previous_img_transforms = self._before_ann_map = None
        self._last_drag_pos = None
        self._resize_drag = None
        self._group_drag = self._handle_drag = self._callout_body_drag = None
        self._callout_draft = self._drawing_item = None
        self._erasing = self._erased_any = False
        self._last_erase_pt = None
        self._drop_items = ()
        self._set_drop_target(None)

    def cancel_active_stroke(self):
        before = self._before
        if before is None and self._callout_draft is None:
            return False
        drawing = self._drawing_item
        self.reset_gesture()
        grabber = self.scene().mouseGrabberItem()
        if grabber is not None:
            grabber.ungrabMouse()
        if drawing is not None:
            self.scene().removeItem(drawing)
            drawing.deleteLater()
        if before is not None and self.board._edit_snapshot() != before:
            selected = {item.uid for item in self.scene().selectedItems()}
            self.board.apply_board_state(before['items'], before['annotations'])
            if selected:
                self.select_items([item for item in self.scene().items() if item.uid in selected])
        self.viewport().update()
        self.board.update_status()
        return True

    @property
    def gesture_start(self):
        return self._before

    @property
    def editing_gesture(self):
        return self._before is not None or self._callout_draft is not None

    def visible_scene_rect(self):
        return self.mapToScene(self.viewport().rect()).boundingRect()

    def center_first_image(self, item, requested_viewport):
        # 第一张图可能在用户拖引线、输入文字或平移时才解码完成，不能改变鼠标对应的场景坐标。
        if requested_viewport is not None and requested_viewport != self.visible_scene_rect():
            return
        if self._pan is None and self._callout_draft is None and self.board._editing_text_state is None:
            self.centerOn(item.sceneBoundingRect().center())

    def include_import(self, item):
        """保留拖动前的几何与擦除前的标注，只同步新图和可能被重排的层级。"""
        images = {image.uid: image.zValue() for image in self.board.image_items()}
        items = [dict(state, z=images[state['id']]) for state in self._before['items']]
        items.append(item.state())
        layers = {ann.uid: ann.layer_z for ann in self.board.annotation_items() if ann.layer_z is not None}
        annotations = [
            dict(state, layer_z=layers[state['id']]) if state['id'] in layers else state
            for state in self._before['annotations']
        ]
        self._before = {'items': items, 'annotations': annotations}
        return self._before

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

    def select_items(self, members, modifiers=Qt.NoModifier):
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

    def _resize_grip(self, item):
        # 在视口坐标中计算，蓝点和操作范围均不随图片或画布的缩放变化。
        corner = self.mapFromScene(item.mapToScene(item.body.bottomRight()))
        side = max(item.body.width(), item.body.height()) * item.scale() * self.transform().m11()
        # 极小图把手柄稍向外移，中心仍然可以用来拖动图片。
        offset = max(0, round(SF(8) - side * .3))
        return corner + QPoint(offset, offset)

    def _resize_item_at(self, pos):
        radius = S(9)
        reach = radius + S(8)
        area = QRect(pos, QSize(1, 1)).adjusted(-reach, -reach, reach, reach)
        closest, best = None, radius * radius + 1
        for item in self.items(area, Qt.IntersectsItemBoundingRect):
            if isinstance(item, ReferenceItem) and item.isSelected() and not item.group_id:
                delta = self._resize_grip(item) - pos
                distance = delta.x() ** 2 + delta.y() ** 2
                if distance < best:
                    closest, best = item, distance
        return closest

    def drawForeground(self, painter, rect):
        if getattr(self.board, 'active_tool', 'select') == 'select':
            painter.save()
            painter.resetTransform()
            painter.setPen(QPen(QColor('white'), SF(1.2)))
            painter.setBrush(QColor('#1688ff'))
            for item in self.board.selected_image_items():
                if not item.group_id:
                    painter.drawEllipse(QPointF(self._resize_grip(item)), SF(5), SF(5))
            painter.restore()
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
                callout_tip = ctx[2]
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
        self._wheel_series = None
        if self.editing_gesture:
            if event.button() == Qt.MiddleButton:
                event.accept()
                return
            self.cancel_active_stroke()
            if event.button() == Qt.RightButton and self.board.active_tool == 'select':
                self._suppress_next_context_menu = True
                event.accept()
                return
        self._drop_items = ()
        self._set_drop_target(None)
        if event.button() == Qt.RightButton:
            # 只拦截本次取消绘制附带的菜单事件，下次右键重新判断。
            self._suppress_next_context_menu = False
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
                self._before = self.board._edit_snapshot()
                self._erased_any = False
                self._erasing = True
                self._last_erase_pt = scene_pt
                self._erase_at(scene_pt)
                event.accept()
                return
            if active_tool in ANNOTATION_TOOLS:
                self._before = self.board._edit_snapshot()
                self.scene().clearSelection()
                self._drawing_item = self.board.create_drawing_annotation(active_tool, scene_pt)
                event.accept()
                return

        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        self._last_drag_pos = event.pos()
        sel_anns = self.board.selected_annotation_items()
        if len(sel_anns) == 1 and not self.board.selected_image_items():
            ann = sel_anns[0]
            hid = ann.handle_at(ann.mapFromScene(scene_pt), self.transform().m11())
            if hid != ReferenceAnnotationItem.HANDLE_NONE:
                self._before = self.board._edit_snapshot()
                self._handle_drag = (ann, hid, QRectF(ann.start, ann.end).normalized())
                event.accept()
                return

        item = self.itemAt(event.pos())
        if (
            isinstance(item, ReferenceAnnotationItem)
            and item.tool == 'text'
            and item.backdrop == 'callout'
            and not (event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier))
            and (not item.isSelected() or len(self.scene().selectedItems()) == 1)
        ):
            if not item.isSelected():
                self.scene().clearSelection()
                item.setSelected(True)
            item.bake_pos()
            self._before = self.board._edit_snapshot()
            self._callout_body_drag = (item, scene_pt, QPointF(item.start), False)
            event.accept()
            return

        self._before = self.board._edit_snapshot()
        self._before_img_transforms = self.board._image_transform_map()
        self._previous_img_transforms = self._before_img_transforms
        self._before_ann_map = {a['id']: a for a in self._before['annotations']}
        resize_item = self._resize_item_at(event.pos())
        if resize_item is not None and not (event.modifiers() & Qt.ControlModifier):
            self._resize_drag = resize_item, scene_pt, resize_item.scale()
            self.viewport().setCursor(Qt.SizeFDiagCursor)
            event.accept()
            return
        members = self.group_at_header(scene_pt)
        if members:
            if self.select_items(members, event.modifiers()):
                self._group_drag = (
                    scene_pt,
                    [(i, QPointF(i.pos())) for i in self.scene().selectedItems()],
                )
            event.accept()
            return
        if isinstance(item, ReferenceItem) and item.group_id:
            # 组已按 Ctrl 语义处理选择，避免 Qt 再把被点中的单张取消选中。
            selected = self.select_items(self.board.groups()[item.group_id], event.modifiers())
            if not selected or event.modifiers() & Qt.ControlModifier:
                event.accept()
                return
        super().mousePressEvent(event)
        if isinstance(item, ReferenceItem) and not item.group_id:
            selected_imgs = self.board.selected_image_items()
            if selected_imgs and all(not member.group_id for member in selected_imgs):
                self._drop_items = tuple(member.uid for member in selected_imgs)

    def _set_drop_target(self, group_id):
        if group_id != self._drop_target:
            self._drop_target = group_id
            self.viewport().update()

    def _sync_drag_annotations(self):
        if self._before_img_transforms is None:
            return
        current = self.board._image_transform_map()
        previous = self._previous_img_transforms
        if self._before_ann_map and (current != previous or current != self._before_img_transforms):
            sync_annotations_with_image_transforms(
                self._before_img_transforms, current, self._before_ann_map,
                self.board.annotation_items(), previous_images=previous,
            )
        self._previous_img_transforms = current
        # 组框和缩小后的手柄都可能超出图元的局部重绘范围。
        if current != previous and any(item.group_id or item.scale() * self.transform().m11() < 1
                                       for item in self.board.selected_image_items()):
            self.viewport().update()

    def _update_drawing_item(self, event, *, final=False):
        ann = self._drawing_item
        point = self.mapToScene(event.pos())
        ann.prepareGeometryChange()
        if ann.tool in ('pencil', 'marker'):
            # 移动时按屏幕距离采样，松开时保留最后一段，避免快速划线只留下一个点。
            last = ann.points[-1] if ann.points else None
            min_step = 0 if final else 1.5 / max(0.1, self.transform().m11())
            if last is None or (point != last and math.hypot(point.x() - last.x(), point.y() - last.y()) >= min_step):
                ann.points.append(point)
        elif event.modifiers() & Qt.ShiftModifier:
            tool = 'arrow' if ann.tool == 'serial' else ann.tool
            point = apply_shift_constraint(tool, ann.start, point)
        ann.end = point
        ann.invalidate_backdrop_cache()
        ann.update()

    def _pan_to(self, pos):
        delta = pos - self._pan
        self._pan = pos
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
        self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())

    def mouseMoveEvent(self, event):
        if self._pan is not None:
            self._pan_to(event.pos())
            event.accept()
            return
        if self._last_drag_pos is not None:
            self._last_drag_pos = event.pos()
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
            self._update_drawing_item(event)
            event.accept()
            return
        if self._erasing:
            cur_pt = self.mapToScene(event.pos())
            self._erase_at(cur_pt, self._last_erase_pt)
            self._last_erase_pt = cur_pt
            event.accept()
            return
        if self._handle_drag is not None:
            ann, hid, bounds = self._handle_drag
            ann.move_handle(hid, ann.mapFromScene(self.mapToScene(event.pos())),
                            bool(event.modifiers() & Qt.ShiftModifier), initial_bounds=bounds)
            event.accept()
            return
        if self._resize_drag is not None:
            item, origin, scale = self._resize_drag
            delta = self.mapToScene(event.pos()) - origin
            x, y = delta.x(), delta.y()
            # 按水平和垂直拖动距离加权。纯横拖沿用原手感，竖拖按高度，始终保持比例。
            weight = item.body.width() * abs(x) + item.body.height() * abs(y)
            change = (x * abs(x) + y * abs(y)) / weight if weight else 0
            item.setScale(max(.05, min(20, scale + change)))
            self._sync_drag_annotations()
            event.accept()
            return
        if self._group_drag is not None:
            start, positions = self._group_drag
            delta = self.mapToScene(event.pos())-start
            for item, position in positions:
                item.setPos(position+delta)
            self._sync_drag_annotations()
            event.accept()
            return

        if getattr(self.board, 'active_tool', 'select') != 'select':
            event.accept()
            return

        super().mouseMoveEvent(event)
        if event.buttons() & Qt.LeftButton:
            self._sync_drag_annotations()
        elif not event.buttons() and not self._space:
            sel_anns = self.board.selected_annotation_items()
            if not (event.modifiers() & Qt.ControlModifier) and self._resize_item_at(event.pos()) is not None:
                self.viewport().setCursor(Qt.SizeFDiagCursor)
            elif len(sel_anns) == 1 and not self.board.selected_image_items():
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

    def mouseReleaseEvent(self, event):
        if self._pan is not None:
            self._pan_to(event.pos())
            self._pan = None
            self.apply_tool_cursor()
            event.accept()
            return
        if event.button() != Qt.LeftButton:
            super().mouseReleaseEvent(event)
            return
        if self._callout_draft is not None:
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
        # Qt 可能合并最后几次移动。仅在当前视图补齐这段拖动，让图元、框选和锚点
        # 使用同一个松手位置，随后统一写入一次历史。单击和已取消的操作不补发。
        if self._before is not None and self._last_drag_pos is not None and self._last_drag_pos != event.pos():
            self.mouseMoveEvent(QMouseEvent(
                QEvent.MouseMove, event.localPos(), event.windowPos(), event.screenPos(),
                Qt.NoButton, event.buttons() | Qt.LeftButton, event.modifiers(),
            ))
        self._last_drag_pos = None
        before = self._before
        self._before = None
        if self._callout_body_drag is not None:
            ann, _, _, moved = self._callout_body_drag
            self._callout_body_drag = None
            if moved:
                bind_annotation_anchors(ann, self.board.image_items())
                self.board.record_board_change(before, '移动气泡框')
            event.accept()
            return
        if self._drawing_item is not None:
            self._update_drawing_item(event, final=True)
            ann = self._drawing_item
            self._drawing_item = None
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
        if self._erasing:
            release = self.mapToScene(event.pos())
            if release != self._last_erase_pt:
                self._erase_at(release, self._last_erase_pt)
            self._erasing = False
            self._last_erase_pt = None
            if self._erased_any:
                self.board.record_board_change(before, '擦除标注')
            self._erased_any = False
            event.accept()
            return
        if self._handle_drag is not None:
            ann = self._handle_drag[0]
            self._handle_drag = None
            bind_annotation_anchors(ann, self.board.image_items())
            self.board.record_board_change(before, '调整标注')
            event.accept()
            return
        if getattr(self.board, 'active_tool', 'select') != 'select':
            event.accept()
            return
        resized = self._resize_drag is not None
        if resized or self._group_drag is not None:
            self._resize_drag = self._group_drag = None
            self.viewport().unsetCursor()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        self._sync_drag_annotations()
        for ann in self.board.annotation_items():
            if ann.pos() != QPointF(0.0, 0.0):
                bind_annotation_anchors(ann, self.board.image_items())

        joined = False
        selection_before_join = None
        if before is not None and self._drop_items:
            before_items = {item['id']: item for item in before['items']}
            members = [item for item in self.board.image_items() if item.uid in self._drop_items]
            moved = any(
                item.uid in before_items and (item.x(), item.y()) != (before_items[item.uid]['x'], before_items[item.uid]['y'])
                for item in members
            )
            if moved:
                selection_before_join = self.board.selection_ids()
                joined = self.board._assign_group(members, self.board.group_at(self.mapToScene(event.pos())))
                if joined:
                    self.board._selection_changed()
        self._drop_items = ()
        self._set_drop_target(None)
        if before is not None:
            img_changed = self.board.item_states() != before['items']
            label = '移动图片' if img_changed else '移动标注'
            if joined:
                label = '加入分组'
            elif resized:
                label = '缩放图片'
            self.board.record_board_change(before, label, selection_before=selection_before_join)
        self._before_img_transforms = None
        self._previous_img_transforms = None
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
            self.select_items(members)
            self._group_drag = self._before = None
            self.board.rename_group()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        # 点编辑器外部时 mousePressEvent 已尝试提交。被拒绝后仍由编辑器持有草稿，
        # 不可再清选区、覆盖长度提示或通过画布菜单更改底下的图片。
        if self.board.text_editor.isVisible():
            event.accept()
            return
        if event.reason() == QContextMenuEvent.Keyboard:
            # 菜单键和 Shift+F10 针对现有选区，系统提供的鼠标位置可能在另一张图上。
            viewport = self.viewport()
            bounds = item_bounds(self.scene().selectedItems())
            visible = self.mapFromScene(bounds).boundingRect().intersected(viewport.rect())
            pos = (visible if not bounds.isEmpty() and not visible.isEmpty() else viewport.rect()).center()
            self.board.show_group_menu(viewport.mapToGlobal(pos))
            event.accept()
            return
        if self._suppress_next_context_menu:
            self._suppress_next_context_menu = False
            event.accept()
            return
        point = self.mapToScene(event.pos())
        members = self.group_at_header(point)
        item = self.itemAt(event.pos())
        if members:
            self.select_items(members)
        elif item is None:
            self.scene().clearSelection()
        elif not item.isSelected():
            self.scene().clearSelection()
            item.setSelected(True)
        self.board.show_group_menu(event.globalPos(), point=point)
        event.accept()

    def _scale_images(self, images, before, factor):
        # 笔迹相对这一串滚轮的起点计算，避免每一次滚动都舍入坐标和笔宽。
        previous = self.board._last_edit()
        origin = before
        if (isinstance(previous, LayoutCommand) and previous.wheel_series is self._wheel_series
                and previous.after == before):
            origin = previous.before
        initial = {s['id']: (s['x'], s['y'], s['scale']) for s in origin['items']}
        for members in self.board.layout_units(images):
            applied = max(max(.05 / i.scale() for i in members), min(factor, min(20 / i.scale() for i in members)))
            anchor = item_bounds(members).topLeft()
            for item in members:
                x, y, scale = initial[item.uid]
                target = max(.05, min(20.0, item.scale() * applied))
                if math.isclose(target, scale, rel_tol=1e-12):
                    # 来回滚动抵消时精确还原，避免浮点误差让已保存的画布显示为已修改。
                    item.setPos(x, y)
                    item.setScale(scale)
                else:
                    if item.group_id:
                        item.setPos(anchor + (item.pos() - anchor) * applied)
                    item.setScale(target)
        sync_annotations_with_image_transforms(
            initial, self.board._image_transform_map(),
            {a['id']: a for a in origin['annotations']}, self.board.annotation_items(),
            previous_images={s['id']: (s['x'], s['y'], s['scale']) for s in before['items']},
        )

    def wheelEvent(self, event):
        dy = event.angleDelta().y()
        if event.phase() == Qt.ScrollBegin or (event.phase() == Qt.ScrollEnd and not dy):
            self._wheel_series = None
        if dy == 0 or (self._before is not None and event.modifiers() & Qt.ControlModifier):
            # 按住拖动时不再另开一次图元缩放，普通滚轮仍可调整视图。
            event.accept()
            return
        factor = 1.0015 ** dy
        sel_imgs = self.board.selected_image_items()
        sel_anns = self.board.selected_annotation_items()
        if event.modifiers() & Qt.ControlModifier and (sel_imgs or sel_anns):
            # 连续拨动滚轮算一次调节。不能跨过撤销分支或仍可取消的异步粘贴。
            now = monotonic()
            if (self._wheel_series is None or now - self._last_wheel_time > 0.35
                    or self.board.stack.isClean() or self.board.stack.canRedo() or self.board._can_cancel_import()):
                self._wheel_series = object()
            self._last_wheel_time = now
            before = self.board._edit_snapshot()
            if sel_imgs:
                self._scale_images(sel_imgs, before, factor)
                self.board.record_board_change(before, '缩放图片', wheel_series=self._wheel_series)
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
                        ann.points = ann.stroke_snapshot().transformed(anchor, anchor, applied)
                    ann.width = max(0.05, min(1500.0, ann.width * applied))
                    ann.font_size = max(0.4, min(4000.0, ann.font_size * applied))
                    ann.invalidate_backdrop_cache()
                    ann.update()
                self.board.record_board_change(before, '缩放标注', wheel_series=self._wheel_series)
                self.board._sync_palette_from_selection()
            if event.phase() == Qt.ScrollEnd:
                self._wheel_series = None
        else:
            self._wheel_series = None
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
        key = event.key()
        mods = event.modifiers() & ~Qt.KeypadModifier
        if (key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down)
                and mods in (Qt.NoModifier, Qt.ShiftModifier)):
            if self.editing_gesture or self._pan is not None:
                # 拖动时交给 QGraphicsView 会滚动画布，松手位置也会跟着偏移。
                event.accept()
                return
            if self.board.active_tool == 'select' and not self.board.text_editor.isVisible() and not self._space:
                step = 10 if mods & Qt.ShiftModifier else 1
                delta = QPointF(step * ((key == Qt.Key_Right) - (key == Qt.Key_Left)),
                                step * ((key == Qt.Key_Down) - (key == Qt.Key_Up)))
                if not event.isAutoRepeat():
                    self._nudge_hold = None
                if self._nudge_hold is not None or (not event.isAutoRepeat() and self.scene().selectedItems()):
                    self._nudge_hold = self.board.nudge_selection(delta, self._nudge_hold)
                    event.accept()
                    return
        if event.key() == Qt.Key_Space and not event.isAutoRepeat():
            if not (hasattr(self.board, 'text_editor') and self.board.text_editor.isVisible()):
                self._space = True
                self.setCursor(Qt.OpenHandCursor)
                event.accept()
                return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_Control and not event.isAutoRepeat():
            self._wheel_series = None
        if not event.isAutoRepeat() and event.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            self._nudge_hold = None
        if event.key() == Qt.Key_Space and not event.isAutoRepeat():
            if self._space:
                self._space = False
                self.apply_tool_cursor()
                event.accept()
                return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._wheel_series = None
        self._nudge_hold = None
        self.cancel_active_stroke()
        self._space = False
        self._pan = None
        self.apply_tool_cursor()
        super().focusOutEvent(event)

    @staticmethod
    def _accept_copy(event, *, moving=False):
        # 画布只嵌入副本，不能把 Shift 拖入向来源程序回报成移动。
        if not (event.possibleActions() & Qt.CopyAction) or (not moving and not _can_import_mime(event.mimeData())):
            event.ignore()
            return False
        event.setDropAction(Qt.CopyAction)
        event.accept()
        return True

    def dragEnterEvent(self, event):
        self._accept_copy(event)

    def dragMoveEvent(self, event):
        # 进入和放下时校验数据，移动中不反复枚举文件。
        if not self._accept_copy(event, moving=True):
            self._set_drop_target(None)
            return
        self._set_drop_target(self.board.group_at(self.mapToScene(event.pos())))

    def dragLeaveEvent(self, event):
        self._set_drop_target(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._set_drop_target(None)
        if not self._accept_copy(event):
            return
        point = self.mapToScene(event.pos())
        self.board.import_mime(event.mimeData(), point)


class _BoardHistory(QUndoStack):
    """只在历史记录实际丢弃时回收图片，连续滚轮和长按合并时不用扫描画布。"""

    trimmed = pyqtSignal()

    def push(self, command):
        replaces_redo = self.canRedo()
        first = self.command(0) if self.count() and self.count() == self.undoLimit() else None
        super().push(command)
        if replaces_redo or (first is not None and (not self.count() or self.command(0) is not first)):
            self.trimmed.emit()

    def clear(self):
        super().clear()
        self.trimmed.emit()


class LayoutCommand(QUndoCommand):
    def __init__(self, board, before, after, label, *, selection_before=None, wheel_series=None):
        super().__init__(label)
        self.wheel_series = wheel_series
        self.board = board
        self.before = board._normalize_snapshot(before)
        self.after = board._normalize_snapshot(after)
        self.after_ids = board.selection_ids()
        self.before_ids = self.after_ids if selection_before is None else selection_before
        self.first = True

    @cached_property
    def asset_keys(self):
        # 只有滚轮缩放会合并两个布局命令，合并不改变图片集合。
        return frozenset(item['asset'] for state in (self.before, self.after) for item in state['items'])

    def id(self):
        return 2 if self.wheel_series is not None else -1

    def mergeWith(self, other):
        if (not isinstance(other, LayoutCommand) or self.wheel_series is not other.wheel_series
                or self.after_ids != other.before_ids or self.after != other.before):
            return False
        self.after = other.after
        self.setObsolete(self.before == self.after)
        return True

    def redo(self):
        if self.first:
            self.first = False
        else:
            self.board.apply_board_state(self.after['items'], self.after['annotations'], selected=self.after_ids)
        self.board.update_status()

    def undo(self):
        self.board.apply_board_state(self.before['items'], self.before['annotations'], selected=self.before_ids)
        self.board.update_status()


class _NudgeCommand(QUndoCommand):
    """只记本次移动涉及的坐标。长按时合并同一次按键，普通点按仍能逐步撤销。"""

    def __init__(self, board, selected, delta, hold, before, after):
        super().__init__('微调位置')
        self.board = board
        self.selected = selected
        self.delta = delta
        self.hold = hold
        self.sealed = False
        self.before, self.after = before, after
        self.first = True

    def id(self):
        return 1

    def mergeWith(self, other):
        if self.sealed or not isinstance(other, _NudgeCommand) or self.hold is not other.hold:
            return False
        self.after = other.after
        return True

    @staticmethod
    def positions(images, marks):
        return (
            {i.uid: i.pos() for i in images},
            {m.uid: (m.start, m.end, m.stroke_snapshot(), m.anchor_id, m.end_anchor_id) for m in marks},
        )

    def _apply(self, positions):
        images, marks = positions
        for item in self.board.scene.items():
            if item.uid in images:
                item.setPos(images[item.uid])
            elif item.uid in marks:
                item.prepareGeometryChange()
                item.start, item.end, points, item.anchor_id, item.end_anchor_id = marks[item.uid]
                item.points = points
                item.invalidate_backdrop_cache()
                item.update()
        self.board.restore_selection(self.selected)

    def redo(self):
        if not self.first:
            self._apply(self.after)
        self.first = False

    def undo(self):
        self._apply(self.before)


@dataclass(frozen=True)
class _ImageDestination:
    """在发起操作时记录落点。截图、导入等耗时操作结束时，选区可能已经改变。"""
    document: object
    position: QPointF | None
    group_id: str | None
    explicit: bool = False
    viewport: QRectF | None = None


@dataclass(eq=False)
class _PendingImport:
    document: object
    previous: QUndoCommand | None
    undo_label: str
    resolve: Callable | None = None
    queued_bytes: int = 0
    file_count: int = 0
    processed: int = 0


@dataclass(eq=False)
class _CopyRequest:
    revision: int
    snapshot: tuple
    pastes: list[_PendingImport] = field(default_factory=list)

    def needs_pixels(self):
        return any(item.resolve is not None for item in self.pastes)


class _BoardStatus(QLabel):
    """短时反馈结束后，优先恢复保存警告，其次显示最新选区提示。"""
    def __init__(self, parent):
        super().__init__(parent)
        self._variants = self._summary = ('',)
        self._save_problem = None
        self._result_kind = None
        self.result_timer = QTimer(self)
        self.result_timer.setSingleShot(True)
        self.result_timer.timeout.connect(self.restore_summary)

    def _present(self, variants, detail=''):
        self._variants = variants
        self.setToolTip(detail or variants[0])
        self._fit_summary()

    def set_summary(self, *variants):
        self._summary = variants
        if not self.result_timer.isActive():
            self.restore_summary()

    def restore_summary(self):
        self.result_timer.stop()
        if self._save_problem:
            text, detail = self._save_problem
            self._present((text,), detail)
        else:
            self._present(self._summary)

    @property
    def has_save_problem(self):
        return self._save_problem is not None

    def set_save_problem(self, text='', detail=''):
        self._save_problem = (' '.join(text.splitlines()), detail or text) if text else None
        self.restore_summary()

    def show_result(self, text, detail='', *, error=False, kind=None):
        self._result_kind = kind
        self._present((' '.join(text.splitlines()),), detail or text)
        self.result_timer.start(6000 if error else 2500)

    def show_import_error(self, text, detail=''):
        self.show_result(text, detail, error=True, kind='import')

    def begin_import(self):
        # 新一轮导入不再沿用上一次失败提示，保存冲突与复制结果仍然保留。
        if self.result_timer.isActive() and self._result_kind == 'import':
            self.restore_summary()

    def show_saved(self, path, unchanged):
        # 连续保存时更新文件名，保留还在显示的导入报错或复制结果。
        if self.result_timer.isActive() and self._result_kind != 'save':
            return
        message = f'已保存 · {path.name}' if unchanged else '已保存上一版 · 后续修改尚未保存'
        self.show_result(message, f'{message}\n{path}', kind='save')

    def setText(self, text):
        self.result_timer.stop()
        self._present((' '.join(text.splitlines()),), text)

    def _fit_summary(self):
        if not self._variants:
            return
        width = self.contentsRect().width()
        metrics = self.fontMetrics()
        for text in self._variants:
            if metrics.horizontalAdvance(text) <= width:
                super().setText(text)
                return
        super().setText(metrics.elidedText(self._variants[-1], Qt.ElideRight, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_summary()


class ReferenceBoard(ProHudDialog):
    captureRequested = pyqtSignal(object)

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
        self._positioned_once = False
        self.setWindowTitle('LumiPin · 参考画布')
        self.setMinimumSize(S(700), S(440))
        self.resize(S(1650), S(1080))
        self.session_path = Path(session_path)
        self._project_target = None
        self._retry_save_path = None
        self._document_identity = object()
        self._pending_save_target = None
        self._pending_clean_snapshot = None
        self.assets = {}
        self._images = {}
        self._loaded = False
        self._project_load = None
        self._session_protected = False
        self._session_backup_required = False
        self._pending_close = None
        self._queued_image_bytes = 0
        self.import_jobs = SerialJobs(self, name="LumiReferenceIO")
        QApplication.instance().aboutToQuit.connect(self.import_jobs.close)
        self.scene = QGraphicsScene(self)
        self.preview_cache = DetailCache(lambda key: self.assets.get(key), self)
        self.preview_cache.changed.connect(self._preview_changed)
        self._preview_view = None
        QApplication.instance().aboutToQuit.connect(self.preview_cache.close)
        self.scene.setSceneRect(-1e7, -1e7, 2e7, 2e7)
        self.stack = _BoardHistory(self)
        self.stack.setUndoLimit(50)
        self.stack.trimmed.connect(self._release_unused_assets)
        self.stack.indexChanged.connect(self._restore_saved_checkpoint)
        self.stack.indexChanged.connect(self.update_status)
        self._selecting_group = False
        self._syncing_palette = False
        self.active_tool = 'select'
        self._bar_user_offset = QPoint(0, 0)
        self._editing_text_state = None
        self._edited_font_size = None
        self.scene.selectionChanged.connect(self._selection_changed)
        self.view = ReferenceView(self)
        self.annotation_bar = ReferenceAnnotationBar(self.view)
        self.palette_bar = ReferencePaletteBar(parent=self.view)
        self._palette_requested = False
        self.palette_bar.hide()
        self.text_editor = VectorTextEditorPopup(self.view)
        self.annotation_bar.toolSelected.connect(self._on_bar_tool_selected)
        self.annotation_bar.undoRequested.connect(self.undo)
        self.annotation_bar.redoRequested.connect(self.redo)
        self.annotation_bar.barDragged.connect(self._on_annotation_bar_dragged)
        self.annotation_bar.styleRequested.connect(self.palette_bar.show_style_menu)
        self.palette_bar.colorChanged.connect(self._on_palette_color_changed)
        self.palette_bar.widthChanged.connect(self._on_palette_width_changed)
        self.palette_bar.fontSizeChanged.connect(self._on_palette_font_size_changed)
        self.palette_bar.fillToggled.connect(self._on_palette_fill_toggled)
        self.palette_bar.rectBackdropToggled.connect(self._on_palette_rect_backdrop_toggled)
        self.palette_bar.textBackdropChanged.connect(self._on_palette_text_backdrop_changed)
        self.palette_bar.arrowModeChanged.connect(self._on_palette_arrow_mode_changed)
        self.text_editor.committed.connect(self._on_text_editor_committed)
        self.text_editor.committed.connect(self._restore_saved_checkpoint)
        self.text_editor.committed.connect(self._refresh_palette_visibility)
        self.text_editor.cancelled.connect(self._on_text_editor_cancelled)
        self.text_editor.cancelled.connect(self._restore_saved_checkpoint)
        self.text_editor.cancelled.connect(self._refresh_palette_visibility)
        self.text_editor.visibilityChanged.connect(lambda vis: self._set_board_shortcuts_enabled(not vis))
        self.text_editor.visibilityChanged.connect(self._sync_history_buttons)
        self.text_editor.editor.undoAvailable.connect(self._sync_history_buttons)
        self.text_editor.editor.redoAvailable.connect(self._sync_history_buttons)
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
        self.header_more_button = RecorderVectorButton('更多', self, icon_name='more')
        self.header_more_button.setToolTip('画布操作：打组、导出图片、置顶、AI 对比')
        self.header_more_button.clicked.connect(self.show_board_actions)
        self.header_more_button.hide()
        self._header_actions = (self.ai_button, self.group_button, self.export_button, self.top_button)
        self._header_compact = None
        self._clipboard_revision = 0
        self._copies: deque[_CopyRequest] = deque()
        self._render_notice = ('', False)
        self._pending_imports: list[_PendingImport] = []
        QApplication.clipboard().dataChanged.connect(self._clipboard_changed)
        self._export_operation = '导出'
        self.export_task = LatestTask(self, qt_threads=True)
        self.export_task.busyChanged.connect(lambda busy: self.export_button.setEnabled(not busy))
        self.export_task.succeeded.connect(self._export_ready)
        self.export_task.failed.connect(self._export_failed)
        QApplication.instance().aboutToQuit.connect(self.export_task.close)
        root = QVBoxLayout(self)
        pad = self._shadow_pad
        root.setContentsMargins(pad+S(16), pad+S(12), pad+S(16), pad+S(12))
        header = self.build_hud_header('paste_pin', '#8b6cf5', '参考画布', right_widgets=[
            *self._header_actions, self.header_more_button, self.minimize_button, self.maximize_button,
        ])
        root.addLayout(header)
        self._header_full_width = header.sizeHint().width()
        self.hud_title_lbl.installEventFilter(self)
        self.hud_title_lbl.setMinimumWidth(1)
        self._toolbar = QGridLayout()
        self._toolbar.setSpacing(S(6))
        self._toolbar_buttons = []
        self._toolbar_labels = []
        self._toolbar_icon_only = None
        self._toolbar_columns = 0
        for text, icon, callback in (
            ('添加图片', 'image_add', self.choose_images), ('粘贴', 'paste_pin', self.paste),
            ('截图加入', 'capture', self.request_capture), ('智能排列', 'table', self.arrange),
            ('适应', 'magnifier', self.fit_all), ('保存', 'save', self.save),
            ('打开', 'folder_open', self.open), ('新建', 'file_new', self.new),
        ):
            button = RecorderVectorButton(text, self, icon_name=icon)
            button.clicked.connect(callback)
            button.setToolTip('保存 Ctrl+S · 另存为 Ctrl+Shift+S' if callback == self.save else text)
            button.setAccessibleName(text)
            self._toolbar_buttons.append(button)
            self._toolbar_labels.append(text)
        self._toolbar_full_width = sum(button.sizeHint().width() for button in self._toolbar_buttons)
        self._toolbar_full_width += (len(self._toolbar_buttons) - 1) * self._toolbar.spacing()
        root.addLayout(self._toolbar)
        self._arrange_toolbar()
        root.addWidget(self.view, 1)
        footer = QHBoxLayout()
        self.status = _BoardStatus(self)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setObjectName('dlgSubTitle')
        self.status.setMinimumWidth(1)
        self.text_editor.commitRejected.connect(self.status.setText)
        footer.addWidget(self.status, 1)
        self.save_copy_button = RecorderVectorButton('另存为…', self, icon_name='save')
        self.save_copy_button.setToolTip('将当前画布另存为副本（Ctrl+Shift+S）')
        self.save_copy_button.clicked.connect(self.save_as)
        self.save_copy_button.hide()
        footer.addWidget(self.save_copy_button)
        self.size_grip = QSizeGrip(self)
        footer.addWidget(self.size_grip)
        root.addLayout(footer)
        self._shortcuts = []
        for key, callback in (
            ('Ctrl+C', self.copy_selected), ('Ctrl+V', self.paste), ('Ctrl+O', self.open), ('Ctrl+S', self.save),
            ('Ctrl+Shift+S', self.save_as), ('Ctrl+N', self.new), ('Ctrl+Z', self.undo),
            *((key, self.redo) for key in KEY_ALIASES['Ctrl+Y']),
            ('Delete', self.delete_selected), ('Ctrl+A', self.select_all), ('F', self.fit_all),
            ('Ctrl+P', self.arrange), ('Ctrl+E', self.export_all),
            ('Ctrl+Shift+E', self.export_selected), ('Ctrl+G', self.create_group),
            ('Ctrl+Shift+G', self.ungroup_selected), ('F2', self.rename_group),
            *((key, lambda: self.adjust_layer_order(1)) for key in KEY_ALIASES['+']),
            *((key, lambda: self.adjust_layer_order(-1)) for key in KEY_ALIASES['−']),
            *((key, lambda name=name: self.set_active_tool(name)) for name, key in TOOL_KEYS.items()),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            if callback in (self.save, self.save_as):
                shortcut.setAutoRepeat(False)
            # 修改选区或工具前先收起手势。复制只读快照，不能打断正在进行的拖动。
            if callback not in (self.copy_selected, self.paste, self.save, self.save_as,
                                self.undo, self.redo, self.delete_selected):
                shortcut.activated.connect(self.view.cancel_active_stroke)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
        self._reposition_floating_bars()
        self.update_status()
        self._restore_window_layout()

    def _restore_window_layout(self):
        # 首帧前定位，不等恢复副本解码完再换屏。共享工程不携带本机窗口位置。
        state = self.config.get('ReferenceBoard.Window') if self.config is not None else None
        rect = state.get('normal') if isinstance(state, dict) else None
        if not (isinstance(rect, list) and len(rect) == 4
                and all(type(n) is int and abs(n) < 1_000_000 for n in rect)
                and rect[2] > 0 and rect[3] > 0):
            return
        self._fit_normal_window(QRect(*rect))
        self._restore_without_animation = True
        if state.get('maximized') is True:
            self._normal_window_geometry = self.geometry()
            self.setWindowState(Qt.WindowMaximized)

    def _remember_window_layout(self):
        if self.config is None or not self._positioned_once:
            return
        maximized = self.isMaximized() or (self.isMinimized() and self._maximized_before_minimize)
        if maximized:
            normal = self._normal_window_geometry or self.normalGeometry()
        else:
            normal = self.geometry()
            animation = getattr(self, '_lumipin_enter_anim', None)
            if animation is not None and animation.state() == animation.Running:
                normal.moveTopLeft(self._lumipin_target_pos)
        if normal.isValid():
            state = {'normal': list(normal.getRect()), 'maximized': maximized}
            if self.config.get('ReferenceBoard.Window') != state:
                self.config.set('ReferenceBoard.Window', state)

    def ensure_loaded(self):
        if self._loaded:
            return
        self._loaded = True
        if self.session_path.exists():
            self.load_path_async(self.session_path, session=True)

    def showEvent(self, event):
        self._pending_close = None
        if not (self.isMinimized() or self.isMaximized() or self.isFullScreen()):
            self._fit_normal_window()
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

    def _fit_normal_window(self, restored=None):
        from window_layout import dialog_work_area

        screen = self.screen() if self._positioned_once else None
        if restored is not None:
            screen = QApplication.screenAt(restored.center())
        available = screen.availableGeometry() if screen else dialog_work_area(self)
        margin = S(12)  # 给入场位移留出空间，停住后底部也在工作区内。
        safe = available.adjusted(margin, margin, -margin, -margin)
        if safe.isEmpty():
            return
        self._positioned_once = True
        minimum = QSize(S(700), S(440)).boundedTo(safe.size())
        if self.minimumSize() != minimum:
            self.setMinimumSize(minimum)
        target = self.geometry() if restored is None else QRect(restored)
        target.setSize(target.size().expandedTo(minimum))
        if restored is not None and screen is None:
            target.moveCenter(safe.center())  # 原来的显示器已拔掉。
        target = clamp_window_rect(target, safe)
        if self.geometry() != target:
            self.setGeometry(target)

    def _arrange_toolbar(self):
        layout = self.layout()
        dense = self.width() < S(500) or self.height() < S(350)
        horizontal = self._shadow_pad + S(8 if dense else 16)
        vertical = self._shadow_pad + S(5 if dense else 12)
        layout.setContentsMargins(horizontal, vertical, horizontal, vertical)
        layout.setSpacing(S(4 if dense else 6))
        margins = layout.contentsMargins()
        width = self.width() - margins.left() - margins.right()
        header_compact = width < self._header_full_width
        if header_compact != self._header_compact:
            self._header_compact = header_compact
            for button in self._header_actions:
                button.setVisible(not header_compact)
            self.header_more_button.setVisible(header_compact)
        icon_only = width < S(450)
        if icon_only != self._toolbar_icon_only:
            self._toolbar_icon_only = icon_only
            for button, title in zip(self._toolbar_buttons, self._toolbar_labels):
                button.setText('' if icon_only else title)
        if icon_only:
            gap = self._toolbar.spacing()
            columns = max(1, min(len(self._toolbar_buttons), (width + gap) // (S(30) + gap)))
        else:
            columns = 4 if width < self._toolbar_full_width else len(self._toolbar_buttons)
        for index, button in enumerate(self._toolbar_buttons):
            button.setVisible(not icon_only or index < columns)
        if columns == self._toolbar_columns:
            return
        self._toolbar.setColumnStretch(self._toolbar_columns, 0)
        self._toolbar.setColumnStretch(columns, 1)
        self._toolbar_columns = columns
        for index, button in enumerate(self._toolbar_buttons):
            self._toolbar.removeWidget(button)
            row, column = divmod(index, columns)
            self._toolbar.addWidget(button, row, column, Qt.AlignLeft)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_toolbar_full_width'):
            self._arrange_toolbar()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            if self.text_editor.isVisible():
                self.text_editor.cancel()
            elif self.active_tool != 'select':
                self.view.cancel_active_stroke()
                self.set_active_tool('select')
            elif not self.view.cancel_active_stroke() and self.scene.selectedItems():
                self.scene.clearSelection()
            event.accept()
            return
        super().keyPressEvent(event)

    def nativeEvent(self, event_type, message):
        if message and event_type == b'windows_generic_MSG':
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0024 and msg.lParam:  # WM_GETMINMAXINFO
                # 副屏的无边框窗口可能铺满整屏，被 Qt 同时判成全屏和最大化，导致最小化后无法还原。
                # 最大化位置相对当前显示器，拖动缩放的上下限仍交给 Qt。
                screen = self.screen()
                if screen is not None:
                    monitor, work = screen.geometry(), screen.availableGeometry()
                    if not work.isEmpty() and monitor.contains(work):
                        limits = _MinMaxInfo.from_address(msg.lParam)
                        limits.ptMaxPosition.x = work.left() - monitor.left()
                        limits.ptMaxPosition.y = work.top() - monitor.top()
                        limits.ptMaxSize.x = work.width()
                        limits.ptMaxSize.y = work.height()
        return super().nativeEvent(event_type, message)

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
                self._fit_normal_window()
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
        # 保存会先确认文字草稿。复制、粘贴、撤销等快捷键仍由编辑器自己处理。
        save_keys = (QKeySequence('Ctrl+S'), QKeySequence('Ctrl+Shift+S'))
        for shortcut in getattr(self, '_shortcuts', ()):
            shortcut.setEnabled(bool(enabled) or shortcut.key() in save_keys)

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

    def annotation_states(self, *, editing=False):
        ordered = sorted(reversed(self.annotation_items()), key=lambda a: a.z_order)
        return [ann.edit_state() if editing else ann.state() for ann in ordered]

    def _edit_snapshot(self):
        return {'items': self.item_states(), 'annotations': self.annotation_states(editing=True)}

    def board_snapshot(self):
        return {'items': self.item_states(), 'annotations': self.annotation_states()}

    def _committed_snapshot(self):
        # 与撤销栈保持一致，保存并行导入的图片，排除暂时拖动的位置或未结束的笔画。
        return self.view.gesture_start or self._edit_snapshot()

    def restart_block_reason(self):
        if self.view.editing_gesture:
            return '请先松开鼠标完成画布编辑，或按 Esc 取消当前操作。'
        if self.export_task.busy:
            return f'画布正在{self._export_operation}图片，请等待完成后再重启。'
        return ''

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
        overlapping = []
        # 场景按区域取可见图元，再用图片本体确认覆盖，忽略伸到区域里的缩放手柄。
        for item in self.scene.items(scene_box, Qt.IntersectsItemBoundingRect, Qt.AscendingOrder):
            if not isinstance(item, ReferenceItem) or item.asset not in self._images:
                continue
            if under is not None and item.zValue() >= under:
                continue
            rect = item.mapRectToScene(item.body)
            if rect.intersects(scene_box):
                overlapping.append((item, rect))
        if not overlapping:
            return ((), None)
        qbox = (round(scene_box.x(), 3), round(scene_box.y(), 3), round(bw, 3), round(bh, 3))
        img_sig = tuple(
            (it.uid, it.asset, round(it.x(), 2), round(it.y(), 2), round(it.scale(), 4), round(it.zValue(), 2))
            for it, _ in overlapping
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
        for it, rect in overlapping:
            src = self._images[it.asset].image
            painter.drawImage(rect, src, QRectF(src.rect()))
        painter.end()
        return (sig, patch)

    def _reposition_floating_bars(self):
        if not hasattr(self, 'annotation_bar') or not hasattr(self, 'palette_bar'):
            return
        vw = max(1, self.view.width())
        vh = max(1, self.view.height())
        compact_palette = False
        if self._palette_requested:
            self.palette_bar.fit_width(vw - S(4))
            compact_palette = (self.palette_bar.width() + S(4) > vw
                               or self.palette_bar.height() + self.annotation_bar.sizeHint().height() + S(24) > vh)
        self.annotation_bar.fit_width(vw - S(4), compact_palette)
        self.annotation_bar.adjustSize()
        self.palette_bar.setVisible(self._palette_requested and not compact_palette)
        bw, bh = self.annotation_bar.width(), self.annotation_bar.height()
        base_x = (vw - bw) // 2 + self._bar_user_offset.x()
        base_y = vh - bh - S(6) + self._bar_user_offset.y()
        ax = max(S(2), min(base_x, max(S(2), vw - bw - S(2))))
        ay = max(S(2), min(base_y, max(S(2), vh - bh - S(2))))
        self.annotation_bar.move(ax, ay)
        self.annotation_bar.raise_()

        if self.palette_bar.isVisible():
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
        if self.text_editor.isVisible() and not self.text_editor.commit():
            return
        self.view.cancel_active_stroke()
        if tool_name == 'arrow':
            tool_name = self.palette_bar.arrow_subtool
        self.active_tool = tool_name
        self.annotation_bar.select_tool(tool_name, emit_signal=False)
        self.view.apply_tool_cursor()
        self._refresh_palette_visibility()
        self.update_status()

    def _on_bar_tool_selected(self, tool_name):
        if self.text_editor.isVisible() and not self.text_editor.commit():
            self.annotation_bar.select_tool(self.active_tool, emit_signal=False)
            return
        if tool_name == 'arrow':
            tool_name = self.palette_bar.arrow_subtool
        self.view.cancel_active_stroke()
        self.active_tool = tool_name
        self.view.apply_tool_cursor()
        self._refresh_palette_visibility()
        self.update_status()

    def _refresh_palette_visibility(self):
        if self.active_tool in ANNOTATION_TOOLS:
            self.palette_bar.configure_for_tool(self.active_tool)
            self._palette_requested = True
        elif self.active_tool == 'select' and self.selected_annotation_items():
            self._sync_palette_from_selection()
            return
        else:
            self._palette_requested = False
        self._reposition_floating_bars()

    def _sync_palette_from_selection(self):
        if self._editing_text_state is not None:
            return  # 编辑时调色栏跟随文字草稿，后台导入或暂时隐藏原标注都不应切换样式。
        sel_anns = self.selected_annotation_items()
        if not sel_anns:
            if self.active_tool == 'select':
                self._palette_requested = False
                self._reposition_floating_bars()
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
                self._palette_requested = True
                self._reposition_floating_bars()
        finally:
            self._syncing_palette = False

    def _apply_style_to_selected_annotations(self, mutator):
        if self._syncing_palette or self._editing_text_state is not None:
            return
        sel_anns = self.selected_annotation_items()
        if self.active_tool == 'select' and sel_anns:
            before = self._edit_snapshot()
            for ann in sel_anns:
                ann.prepareGeometryChange()
                mutator(ann)
                ann.sync_z_value()
                ann.invalidate_backdrop_cache()
                ann.update()
            self.record_board_change(before, '修改标注样式')

    def _update_text_preview(self, pixel_size=None):
        # 调色栏只显示 10～72 的整数字号，换颜色或底衬时不能用它反推原尺寸。
        if pixel_size is None:
            pixel_size = self.text_editor.editor.font().pixelSize()
        self.text_editor.update_live_style(
            self.palette_bar.current_color, pixel_size, self.palette_bar.text_backdrop,
        )
        self.view.viewport().update()
        self.text_editor.editor.setFocus()

    def _on_palette_color_changed(self, hex_code):
        if self._syncing_palette:
            return
        if self.text_editor.isVisible():
            self._update_text_preview()
            return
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
        scene_fs = self._ui_px_to_scene(fs_px)
        if self.text_editor.isVisible():
            self._edited_font_size = scene_fs
            self._update_text_preview(SF(fs_px))
            return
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
            self._update_text_preview()
            return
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
        if self.text_editor.isVisible() and not self.text_editor.commit():
            return
        self._edited_font_size = None
        tip_copy = QPointF(callout_tip) if callout_tip is not None else None
        self._editing_text_state = ('new', QPointF(scene_pt), tip_copy)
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
        if self.text_editor.isVisible() and not self.text_editor.commit():
            return
        ann.bake_pos()
        self._edited_font_size = None
        self._editing_text_state = ('edit', ann)
        ann.setVisible(False)
        visual_ui_fs = max(10, min(72, int(round(self._scene_to_ui_px(ann.font_size)))))
        self._syncing_palette = True
        try:
            self.palette_bar.set_color(ann.color, emit_signal=False)
            self.palette_bar.text_backdrop = ann.backdrop
            self.palette_bar.configure_for_tool('text', font_size=visual_ui_fs)
        finally:
            self._syncing_palette = False
        self._palette_requested = True
        self._reposition_floating_bars()
        vp_pt = self.view.mapFromScene(ann.start)
        pos_in_view = self.view.viewport().mapTo(self.view, vp_pt)
        font_px = ann.font_size * self._current_view_zoom()
        self.text_editor.open_at(pos_in_view, ann.text, ann.color, font_px, ann.backdrop)
        self.view.viewport().update()

    def _on_text_editor_committed(self, text):
        ctx = self._editing_text_state
        edited_font_size = self._edited_font_size
        self._editing_text_state = None
        self._edited_font_size = None
        self.view.viewport().update()
        if ctx is None:
            return
        # 输入期间交付的图片有自己的撤销步骤，提交文字前才记录这一笔的起点。
        before = self._edit_snapshot()
        mode = ctx[0]
        if mode == 'new':
            _, scene_pt, callout_tip = ctx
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
            _, ann = ctx
            if ann.scene() is None:
                return
            ann.setVisible(True)
            if text.strip():
                ann.prepareGeometryChange()
                ann.text = text
                ann.color = self.palette_bar.current_color
                if edited_font_size is not None:
                    ann.font_size = edited_font_size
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
        self._edited_font_size = None
        self.view.viewport().update()
        if ctx is not None and ctx[0] == 'edit':
            ann = ctx[1]
            if ann.scene() is not None:
                ann.setVisible(True)
                ann.update()

    def edit_arrow_label(self, ann):
        text, ok = QInputDialog.getText(self, '箭头说明文字', '在箭头中部显示说明胶囊（留空则移除）：', text=ann.text)
        if ok:
            if ann not in self.annotation_items():
                self.status.setText('原箭头已不存在，未修改说明')
                return
            before = self._edit_snapshot()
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
        self.view._wheel_series = None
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
        if ok and self._selection_matches(members, self.selected_image_items()):
            self.group_selected(name)

    def group_selected(self, name):
        name = name.strip()
        members = self.selected_image_items()
        if len(members) < 2 or not name or len(name)>80:
            self.status.setText('请选择至少两张图片，名称需为 1～80 个字符')
            return False
        before = self._edit_snapshot()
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
        before = self._edit_snapshot()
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
        members = self.selected_image_items()
        name,ok = QInputDialog.getText(self,'重命名分组','分组名称：',text=self.groups()[group_id][0].group_name)
        if ok and self._selection_matches(members, self.selected_image_items()):
            self.rename_selected_group(name)

    def rename_selected_group(self, name):
        name = name.strip()
        group_id = self.selected_group_id()
        if not group_id or not name or len(name)>80:
            self.status.setText('请选择一个分组，名称需为 1～80 个字符')
            return False
        before = self._edit_snapshot()
        for item in self.groups()[group_id]:
            item.group_name = name
            item.refresh_tooltip()
        self.record_board_change(before,'重命名分组')
        return True

    def ungroup_selected(self):
        groups = {i.group_id for i in self.selected_image_items() if i.group_id}
        before = self._edit_snapshot()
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
        before = self._edit_snapshot()
        self._apply_layer_order(ordered)
        if to_edge:
            label = '移到最前' if direction > 0 else '移到最后'
        else:
            label = '上移一层' if direction > 0 else '下移一层'
        self.record_board_change(before, label)
        return True

    def _selection_matches(self, expected, actual):
        # 弹出菜单和输入框期间仍可能有导入任务完成，不能把操作转给刚选中的图片。
        if set(expected) == set(actual):
            return True
        self.status.setText('选中内容已变化，请重新操作')
        return False

    def _connect_menu_action(self, action, callback, selection=None):
        # 菜单打开后仍会交付后台任务。整张画布的命令只校验文档，局部命令还需校验选区。
        identity = self._document_identity

        def run():
            if self._pending_close is not None:
                return
            if identity is not self._document_identity:
                self.status.setText('画布已切换，请重新打开菜单')
            elif selection is None or self._selection_matches(selection, self.scene.selectedItems()):
                callback()

        action.triggered.connect(run)

    def _current_copy(self):
        if self._copies and self._copies[-1].revision == self._clipboard_revision:
            return self._copies[-1]
        return None

    def _can_paste(self):
        return self._current_copy() is not None or _can_import_mime(QApplication.clipboard().mimeData())

    def show_group_menu(self, position, *, point=None):
        menu = ReferenceMenu(parent=self, animate=False)
        selection = self.scene.selectedItems()

        def add(label, callback, icon='', *, parent=menu, danger=False):
            action = parent.add_vector_action(label, icon_name=icon, danger=danger)
            self._connect_menu_action(action, callback, selection)
            return action

        try:
            if selection:
                self._add_selection_actions(menu, add, selection, position)
            else:
                add('在此添加图片…', lambda: self.choose_images(point=point), 'image_add')
                paste = add('粘贴到这里\tCtrl+V', lambda: self.paste(point=point), 'paste_pin')
                paste.setEnabled(self._can_paste())
                add('截图加入', lambda: self.request_capture(point=point), 'capture')
                if self.scene.items():
                    menu.addSeparator()
                    add('全选\tCtrl+A', self.select_all, 'rect')
                    add('适应全部\tF', self.fit_all, 'magnifier')
            menu.exec_(position)
        finally:
            menu.deleteLater()

    def _add_selection_actions(self, menu, add, selection, position):
        sel_imgs = [item for item in selection if isinstance(item, ReferenceItem)]
        sel_anns = [item for item in selection if isinstance(item, ReferenceAnnotationItem)]
        if len(sel_anns) == 1 and not sel_imgs and sel_anns[0].tool in ('text', 'arrow'):
            target_ann = sel_anns[0]
            edit = self.edit_text_annotation if target_ann.tool == 'text' else self.edit_arrow_label
            add('编辑标注文字…', lambda: edit(target_ann), 'text')
            menu.addSeparator()
        add('复制为图片\tCtrl+C', self.copy_selected, 'window_restore')
        layers = ReferenceMenu('调整层级', menu, animate=False)
        layer_action = menu.addMenu(layers)
        layer_action.setProperty('vector_icon', 'layers')
        # 最前或最后 N 项都是选中项时，这个方向的单步和置顶/置底都不会改变层级。
        stack = self._ordered_layers()
        count = len(selection)
        can_raise = any(not item.isSelected() for item in stack[-count:])
        can_lower = any(not item.isSelected() for item in stack[:count])
        layer_action.setEnabled(can_raise or can_lower)
        for label, direction, edge in (
            ('上移一层\t+', 1, False), ('下移一层\t−', -1, False),
            ('移到最前', 1, True), ('移到最后', -1, True),
        ):
            action = add(label, lambda d=direction, e=edge: self.adjust_layer_order(d, to_edge=e), parent=layers)
            action.setEnabled(can_raise if direction > 0 else can_lower)
        grouped = any(item.group_id for item in sel_imgs)
        group_actions = []
        if len(sel_imgs) >= 2 or grouped:
            menu.addSeparator()
            if self.selected_group_id():
                group_actions.append(add('添加图片到组…', self.choose_images, 'image_add'))
                paste = add('粘贴到此组\tCtrl+V', self.paste, 'paste_pin')
                paste.setEnabled(self._can_paste())
                group_actions.append(paste)
                group_actions.append(add('截图加入此组', self.request_capture, 'capture'))
                group_actions.append(add('重命名分组…\tF2', self.rename_group, 'text'))
            elif len(sel_imgs) >= 2:
                group_actions.append(add('打组…\tCtrl+G', self.create_group, 'table'))
            if grouped:
                group_actions.append(add('整理组内图片', self.compact_selected_groups, 'table'))
                group_actions.append(add('解散组\tCtrl+Shift+G', self.ungroup_selected, 'ungroup'))
            if 2 <= len(sel_imgs) <= 6:
                add('AI 对比选中图片…', self.compare_selected_images, 'ask_ai')
        menu.addSeparator()
        add('删除选中项\tDelete', self.delete_selected, 'trash', danger=True)
        # 短屏按实际菜单高度折叠，常规工作区仍可直接点击分组命令。
        if len(group_actions) > 1:
            screen = QApplication.screenAt(position) or self.screen()
            if screen and menu.sizeHint().height() > screen.availableGeometry().height():
                submenu = ReferenceMenu('分组操作', menu, animate=False, compact=True)
                menu.insertMenu(group_actions[0], submenu).setProperty('vector_icon', 'table')
                for action in group_actions:
                    submenu.addAction(action)
                    menu.removeAction(action)

    def _unused_asset_keys(self, *, after_import=False):
        unused = self.assets.keys() - {item.asset for item in self.image_items()}
        # 导入成功会截断重做，有撤销上限时还可能挤出最早一步。预检不改动现有历史。
        end = self.stack.index() if after_import else self.stack.count()
        limit = self.stack.undoLimit()
        start = max(0, end + 1 - limit) if after_import and limit else 0
        for index in reversed(range(start, end)):
            if not unused:
                break
            command = self.stack.command(index)
            if isinstance(command, LayoutCommand):
                unused.difference_update(command.asset_keys)
        return unused

    def _release_unused_assets(self):
        unused = self._unused_asset_keys()
        if unused:
            self.preview_cache.discard(unused)
            for key in unused:
                self.assets.pop(key)
                self._images.pop(key, None)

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

    def selection_ids(self):
        return frozenset(item.uid for item in self.scene.selectedItems())

    def restore_selection(self, selected):
        # 图元在撤销时可能已经重建。选区只存在于撤销记录，不写进工程或参与脏状态判断。
        if selected == self.selection_ids():
            return
        self.scene.blockSignals(True)
        try:
            self.scene.clearSelection()
            for item in self.scene.items():
                if item.uid in selected:
                    item.setSelected(True)
        finally:
            self.scene.blockSignals(False)
        self._selection_changed()

    def apply_board_state(self, item_states, annotation_states=(), *, selected=frozenset()):
        self.view.reset_gesture()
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
        if selected:
            self.restore_selection(selected)
        self._refresh_palette_visibility()

    def apply_items(self, states):
        self.apply_board_state(states, self.annotation_states())

    def record_change(self, before, label):
        after = self.item_states()
        if before != after:
            self.preview_cache.new_view()
            self.stack.push(LayoutCommand(self, {'items': before, 'annotations': self.annotation_states()}, self.board_snapshot(), label))

    def _last_edit(self):
        index = self.stack.index()
        return self.stack.command(index - 1) if index else None

    def _can_cancel_import(self):
        if not self._pending_imports:
            return False
        last = self._pending_imports[-1]
        return last.document is self._document_identity and last.previous is self._last_edit()

    def _advance_pending_imports(self, previous):
        # 较早的异步导入刚入栈，后续请求仍应排在它之后撤销。保留期间手动编辑的顺序。
        current = self._last_edit()
        for later in self._pending_imports:
            if later.previous is previous:
                later.previous = current

    def _pending_images_changed(self):
        # 仅在显示文件进度时重算底部快捷键，连续粘贴不必每次扫描整张画布。
        if self._pending_imports and self._pending_imports[0].file_count:
            self.update_status()
        else:
            self._sync_history_buttons()

    def _sync_history_buttons(self):
        if not self.text_editor.isHidden():
            doc = self.text_editor.editor.document()
            undo = '撤销文字输入' if doc.isUndoAvailable() else None
            redo = '重做文字输入' if doc.isRedoAvailable() else None
        else:
            undo = f'撤销「{self.stack.undoText()}」' if self.stack.canUndo() else None
            if self._can_cancel_import():
                undo = self._pending_imports[-1].undo_label
            redo = f'重做「{self.stack.redoText()}」' if self.stack.canRedo() else None
        self.annotation_bar.set_history_actions(undo, redo)

    def undo(self):
        if not self.text_editor.isHidden():
            self.text_editor.editor.undo()
            self.text_editor.editor.setFocus()
        elif self.view.cancel_active_stroke():
            return
        elif self._can_cancel_import():
            pending = self._pending_imports.pop()
            if pending.file_count:
                self.import_jobs.cancel_group(pending)
            elif pending.resolve is not None:
                resolve, pending.resolve = pending.resolve, None
                resolve(None)
            self.update_status()
            count = f' · {pending.file_count - pending.processed} 张' if pending.file_count else ''
            self.status.show_result(f'已{pending.undo_label}{count}')
        else:
            self.stack.undo()

    def redo(self):
        if not self.text_editor.isHidden():
            self.text_editor.editor.redo()
            self.text_editor.editor.setFocus()
        elif not self.view.cancel_active_stroke():
            self.stack.redo()

    def record_board_change(self, before_snapshot, label, *, after=None, selection_before=None, wheel_series=None):
        if before_snapshot is None:
            return
        before = self._normalize_snapshot(before_snapshot)
        if after is None:
            after = self._edit_snapshot()
        if before != after:
            self.preview_cache.new_view()
            self.stack.push(LayoutCommand(self, before, after, label, selection_before=selection_before,
                                          wheel_series=wheel_series))

    def update_status(self, *args):
        if not hasattr(self, 'status'):
            return
        self._sync_history_buttons()
        count = len(self.image_items())
        ann_count = len(self.annotation_items())
        selection = self.scene.selectedItems()
        selected = len(selection)
        images = [item for item in selection if isinstance(item, ReferenceItem)]
        if hasattr(self, 'ai_button'):
            self.ai_button.setEnabled(2 <= len(images) <= 6)
        groups = self.groups()
        ann_part = f' · {ann_count} 标注' if ann_count else ''
        zoom = f'{self.view.transform().m11():.0%}'
        stats = f'{count} 张 · {len(groups)} 组{ann_part} · 选中 {selected} · {zoom}'
        short = f'选中 {selected} · {zoom}' if selected else f'{count} 张{ann_part} · {zoom}'
        if self.active_tool != 'select':
            mode_hint = priority = 'Esc 退回选择'
        elif selected:
            priority = '方向键微调'
            mode_hint = f'{priority} · Shift 加速 · Ctrl+C 复制为图片'
            if images and images[0].group_id and all(i.group_id == images[0].group_id for i in images):
                mode_hint += ' · F2 改名'
            elif len(images) >= 2:
                mode_hint += ' · Ctrl+G 打组'
        else:
            priority = 'F 适应全部'
            mode_hint = f'{priority} · V 选择 · 1–6 / 8 / 9 标注'
        batch = self._pending_imports[0] if self._pending_imports else None
        if batch and batch.file_count:
            progress = f'正在导入 {batch.processed}/{batch.file_count}'
            can_cancel = (batch is self._pending_imports[-1] and self._can_cancel_import()
                          and self.text_editor.isHidden() and self.view.gesture_start is None)
            hint = f' · Ctrl+Z {batch.undo_label}' if can_cancel else ''
            self.status.set_summary(progress + hint, progress)
        else:
            self.status.set_summary(
                f'{stats}   |   {mode_hint} · 滚轮缩放 · 空格/中键平移',
                f'{stats}   |   {mode_hint}', f'{short}   |   {mode_hint}',
                f'{short}   |   {priority}', short,
            )
        self.view.viewport().update()
        self._update_board_title()

    def _update_board_title(self):
        title = self.file_path.stem if self.file_path else '参考画布'
        if self._pending_save_target is not None:
            title = '保存中 · ' + title
        elif self.status.has_save_problem:
            title = '保存未完成 · ' + title
        self.hud_title_lbl.setText(title + (' · 已修改' if not self.stack.isClean() else ''))
        self.hud_title_lbl.setToolTip(self.hud_title_lbl.text())

    def _import_destination(self, point):
        if point is not None:
            return _ImageDestination(self._document_identity, QPointF(point), self.group_at(point), explicit=True)
        group_id = self.selected_group_id()
        if group_id:
            # 仅在交付前该组已被解散时使用这个备用落点。
            bounds = item_bounds(self.groups()[group_id])
            position = QPointF(bounds.left()+2, bounds.bottom()+16)
        elif self._project_load == 'restore':
            # 入队时显示的还是空白画布，等会话恢复完再取实际视口中心。
            position = None
        else:
            position = self.view.mapToScene(self.view.viewport().rect().center())
        viewport = self.view.visible_scene_rect() if position is not None else None
        return _ImageDestination(self._document_identity, position, group_id, viewport=viewport)

    def _place_in_free_space(self, item, destination):
        viewport = self.view.visible_scene_rect()
        if not viewport.intersects(item.sceneBoundingRect()):
            # 用户已平移到别处。首次交付保留按键时的落点，再次粘到同一个点才在原视野找空位。
            if destination.viewport is None or not any(i.pos() == item.pos() for i in self.image_items()):
                return
            viewport = destination.viewport
            overlays = []
        else:
            offset = -self.view.viewport().pos()
            overlays = [self.view.mapToScene(widget.geometry().translated(offset)).boundingRect()
                        for widget in (self.annotation_bar, self.palette_bar, self.text_editor) if widget.isVisible()]
        occupied = [i.sceneBoundingRect() for i in self.scene.items(viewport, Qt.IntersectsItemBoundingRect)
                    if i.isVisible() and not getattr(i, 'group_id', '')]
        occupied.extend(group_frame(members) for members in self.groups().values())
        item.setPos(_auto_image_position(item, viewport, occupied, overlays))

    def add_image(self, image, name='截图', point=None):
        self.ensure_loaded()
        if len(self.image_items()) >= MAX_BOARD_IMAGES:
            raise ValueError(f'画布最多容纳 {MAX_BOARD_IMAGES} 张图片')
        data = encode_image(image)
        return self._add_prepared(data, hashlib.sha256(data).hexdigest(), decode_image(data), name,
                                  self._import_destination(point))

    def _add_prepared(self, data, key, preview, name, destination, *, point=None, auto_place=False):
        if len(self.image_items()) >= MAX_BOARD_IMAGES:
            raise ValueError(f'画布最多容纳 {MAX_BOARD_IMAGES} 张图片')
        preview = self._images.get(key) or preview
        data_bytes = sum(map(len, self.assets.values())) + (0 if key in self.assets else len(data))
        thumb_bytes = sum(im.image.sizeInBytes() for k, im in self._images.items() if k != key) + preview.image.sizeInBytes()
        if data_bytes > MAX_DOCUMENT_BYTES or thumb_bytes > THUMB_BUDGET:
            unused = self._unused_asset_keys(after_import=True) - {key}
            data_bytes -= sum(len(self.assets[k]) for k in unused)
            thumb_bytes -= sum(self._images[k].image.sizeInBytes() for k in unused if k in self._images)
        if data_bytes > MAX_DOCUMENT_BYTES:
            raise ValueError('画布图片总大小超过 512 MiB，请另建画布')
        if thumb_bytes > THUMB_BUDGET:
            raise ValueError('画布预览内存已达上限，请另建画布')
        self.assets[key] = data
        self._images[key] = preview
        gesture = self.view.gesture_start
        before = gesture if gesture is not None else self._edit_snapshot()
        selection_before = self.selection_ids()
        group_id = destination.group_id
        if point is None:
            point = destination.position
        if point is None:
            point = self.view.mapToScene(self.view.viewport().rect().center())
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
        # 组在入队时确定，坐标在交付时才算，连续粘贴或多选导入不会落在同一点。
        if group_id and not destination.explicit:
            members = self.groups().get(group_id)
            if members:
                item.setPos(_group_append_position(members, item))
        elif auto_place and not destination.explicit and gesture is None and (before['items'] or before['annotations']):
            self._place_in_free_space(item, destination)
        if gesture is None:
            self.scene.clearSelection()
        self._add_scene_layer(item)
        self._assign_group([item],group_id)
        if gesture is not None:
            # 保留按下时的选区，否则 Qt 会把异步到达的图片也拖到鼠标下。
            self.record_board_change(before, '加入图片', after=self.view.include_import(item))
        else:
            item.setSelected(True)
            # 指定了位置或等待期间已平移、缩放，首图交付时不能抢回视角。
            if not destination.explicit and not before['items'] and not before['annotations']:
                self.view.center_first_image(item, destination.viewport)
            self.record_board_change(before, '加入图片', selection_before=selection_before)
        self.update_status()
        return item

    def add_image_async(self, image, name='截图', point=None, *, paste=False, destination=None):
        self.ensure_loaded()
        if destination is not None and (destination.document is not self._document_identity
                                        or self._project_load == 'open'):
            self.status.show_result('画布已切换，截图未加入', error=True)
            return
        if image.isNull() or image.width()*image.height() > 40_000_000:
            raise ValueError('图片为空或超过 4000 万像素，请缩小后加入')
        size = image.sizeInBytes()
        if self._queued_image_bytes + size > MAX_PENDING_BYTES:
            raise ValueError('待处理图片已达内存上限，请稍后再加入')
        # QImage 隐式共享提供调用时快照，后续剪贴板或截图内容变化不会改动它。
        snapshot = QImage(image)
        def prepare(cancel):
            data = encode_image(snapshot)
            check_cancelled(cancel)
            return data, hashlib.sha256(data).hexdigest(), decode_image(data)
        self._queue_image(prepare, name, destination or self._import_destination(point), size=size, paste=paste)

    def _queue_image(self, prepare, name, destination, *, size=0, paste=False, source=None):
        self.status.begin_import()
        self._queued_image_bytes += size
        label = '取消本次粘贴' if paste else '取消加入截图'
        request = _PendingImport(self._document_identity, self._last_edit(), label, queued_bytes=size)
        self._pending_imports.append(request)
        self._pending_images_changed()

        def finish():
            self._queued_image_bytes -= request.queued_bytes
            if request in self._pending_imports:
                self._pending_imports.remove(request)
                self._pending_images_changed()

        def ready(prepared):
            if request not in self._pending_imports or request.document is not self._document_identity:
                finish()
                return
            previous = self._last_edit()
            self._add_prepared(*prepared, name, destination, auto_place=True)
            self._advance_pending_imports(previous)
            finish()

        def failed(message):
            if request in self._pending_imports and request.document is self._document_identity:
                self.status.show_import_error(f'{name}：{message}')
            finish()

        if source is not None:
            request.resolve = self.import_jobs.reserve(ready, failed)
            source.pastes.append(request)
        else:
            self.import_jobs.submit(prepare, ready, failed)

    def add_files(self, paths, point=None, *, auto_place=False):
        paths = tuple(map(Path, paths))
        if not paths:
            return
        self.ensure_loaded()
        self.status.begin_import()
        destination = self._import_destination(point)
        origin = destination.position
        batch = _PendingImport(self._document_identity, self._last_edit(), '取消本次导入', file_count=len(paths))
        self._pending_imports.append(batch)
        self.update_status()
        added = 0
        failures = []

        def report():
            batch.processed += 1
            complete = batch.processed == batch.file_count
            if complete:
                self._pending_imports.remove(batch)
            else:
                batch.undo_label = '取消剩余导入'
            self.update_status()
            if failures and complete:
                summary = f'已加入 {added} 张 · {len(failures)} 张未加入'
                details = '\n'.join([summary, *failures[:10]])
                if len(failures) > 10:
                    details += f'\n另有 {len(failures) - 10} 张未加入'
                self.status.show_import_error(failures[0] if len(paths) == 1 else summary, details)

        def failed(name, message):
            failures.append(f'{name}：{message}')
            report()

        def place(prepared, name):
            nonlocal origin, added
            if origin is None:
                origin = self.view.mapToScene(self.view.viewport().rect().center())
            previous = self._last_edit()
            # 普通粘贴从相同锚点逐张找空位，避免批次后面的图片被偏移到视野外。
            position = origin if auto_place else origin + QPointF(added * 36, added * 36)
            self._add_prepared(*prepared, name, destination, point=position, auto_place=auto_place)
            self._advance_pending_imports(previous)
            added += 1
            report()

        for path in paths:
            def prepare(cancel, path=path):
                image = _read_import_image(path, cancel)
                check_cancelled(cancel)
                data = encode_image(image)
                del image
                check_cancelled(cancel)
                return data, hashlib.sha256(data).hexdigest(), decode_image(data)
            self.import_jobs.submit(
                prepare,
                lambda prepared, name=path.name: place(prepared, name),
                lambda message, name=path.name: failed(name, message),
                group=batch,
            )

    def choose_images(self, *, point=None):
        identity = self._document_identity
        group_id = self.selected_group_id() if point is None else self.group_at(point)
        paths, _ = QFileDialog.getOpenFileNames(self, '添加参考图片', '', '图片 (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff)')
        if not paths:
            return
        if identity is not self._document_identity:
            self.status.setText('画布已切换，请在当前画布重新添加图片')
            return
        if group_id != (self.selected_group_id() if point is None else self.group_at(point)):
            self.status.setText('目标分组已变化，请重新添加图片')
            return
        self.add_files(paths, point)

    def import_mime(self, mime, point=None):
        try:
            if mime is not None:
                paths = _import_paths(mime)
                if paths:
                    self.add_files(paths, point, auto_place=point is None)
                    return
                png = snapshot_png(mime, MAX_PENDING_BYTES - self._queued_image_bytes)
                if png is not None:
                    self._queue_png(*png, point)
                    return
                if mime.hasImage():
                    self.add_image_async(native_image(mime), '剪贴板图片', point, paste=True)
                    return
        except Exception as exc:
            self.status.show_import_error(str(exc))
            return
        self.status.show_import_error('请复制图片、图片文件或完整的图片路径')

    def _queue_png(self, data, fallback, point):
        self.ensure_loaded()

        def prepare(cancel):
            check_cancelled(cancel)
            try:
                preview = decode_image(data)
            except ValueError:
                if fallback.isNull():
                    raise
                check_cancelled(cancel)
                encoded = encode_image(fallback)
                return encoded, hashlib.sha256(encoded).hexdigest(), decode_image(encoded)
            return data, hashlib.sha256(data).hexdigest(), preview

        self._queue_image(prepare, '剪贴板图片', self._import_destination(point),
                          size=len(data) + fallback.sizeInBytes(), paste=True)

    def paste(self, *, point=None):
        source = self._current_copy()
        if source is None:
            self.import_mime(QApplication.clipboard().mimeData(), point)
            return
        if len(self.image_items()) + len(self._pending_imports) >= MAX_BOARD_IMAGES:
            self.status.setText(f'画布最多容纳 {MAX_BOARD_IMAGES} 张图片')
            return
        # Ctrl+C 的 PNG 还在合成。立即记下落点和队列顺序，让后续保存包含这次粘贴。
        self._queue_image(None, '剪贴板图片', self._import_destination(point), paste=True, source=source)
        self.status.setText('正在合成，完成后自动粘贴…')

    def _resolve_pastes(self, source, png=None):
        pending = [item for item in source.pastes if item.resolve is not None]
        if not pending:
            return
        error = None
        if png is not None:
            # 相同的合成图只计算一次，直到最后一项交付才释放预算。
            if len(png) > MAX_IMAGE_BYTES:
                error = '未粘贴，单张图片超过 64 MiB'
            elif self._queued_image_bytes + len(png) > MAX_PENDING_BYTES:
                error = '未粘贴，待处理图片过多'
            else:
                self._queued_image_bytes += len(png)
                pending[-1].queued_bytes = len(png)
        prepared = None

        def prepare(cancel):
            # 复用复制产生的透明 PNG。多次粘贴共享同一份图片与缩略图，各自独立撤销。
            nonlocal prepared
            if prepared is None:
                check_cancelled(cancel)
                prepared = png, hashlib.sha256(png).hexdigest(), decode_image(png)
            return prepared

        for item in pending:
            resolve, item.resolve = item.resolve, None
            if png is None or error:
                self._pending_imports.remove(item)
                resolve(None)
            else:
                resolve(prepare)
        self._pending_images_changed()
        return error

    def request_capture(self, *, point=None):
        self.captureRequested.emit(self._import_destination(point))

    def select_all(self):
        self.view.select_items(self.scene.items())

    def nudge_selection(self, delta, hold=None):
        selected = self.selection_ids()
        if not selected or self._pending_close is not None:
            return hold
        if hold is not None:
            # 长按期间若导入、切换选区或撤销过，不能把按键交给新图或跨操作合并。
            last = self._last_edit()
            if (not isinstance(last, _NudgeCommand) or last.hold is not hold or last.selected != selected
                    or QPointF.dotProduct(last.delta, delta) <= 0 or self._can_cancel_import()):
                return hold
        else:
            hold = object()

        images = self.selected_image_items()
        moved = {i.uid: (i.x(), i.y(), i.scale()) for i in images}
        attached, independent = [], []
        for ann in self.annotation_items():
            if ann.anchor_id in moved or ann.end_anchor_id in moved:
                attached.append(ann)
            elif ann.uid in selected:
                independent.append(ann)
        marks = attached + independent
        before = _NudgeCommand.positions(images, marks)
        for image in images:
            image.setPos(image.pos() + delta)
        # 与鼠标拖动共用锚点规则。图片和标注被同时选中时，标注只移动一次。
        for ann in attached:
            if ann.tool in ('pencil', 'marker'):
                ann.setPos(ann.pos() + delta)
                ann.bake_pos()
        attached = [a for a in attached if a.tool not in ('pencil', 'marker')]
        if attached:
            sync_annotations_with_image_transforms(
                moved, {i.uid: (i.x(), i.y(), i.scale()) for i in images},
                {a.uid: a.state() for a in attached}, attached,
            )
        if independent:
            hosts = self.image_items()
            for ann in independent:
                if len(selected) == 1 and ann.tool == 'text' and ann.backdrop == 'callout':
                    ann.prepareGeometryChange()
                    ann.start = ann.start + delta
                    ann.invalidate_backdrop_cache()
                    ann.update()
                else:
                    ann.setPos(ann.pos() + delta)
                bind_annotation_anchors(ann, hosts)
        after = _NudgeCommand.positions(images, marks)
        self.stack.push(_NudgeCommand(self, selected, delta, hold, before, after))
        return hold

    def delete_selected(self):
        if self.view.cancel_active_stroke() and self.active_tool != 'select':
            return
        sel_imgs = self.selected_image_items()
        sel_anns = self.selected_annotation_items()
        if not sel_imgs and not sel_anns:
            return
        before = self._edit_snapshot()
        selection_before = self.selection_ids()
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
        self.record_board_change(before, '移除图片' if sel_imgs else '移除标注', selection_before=selection_before)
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
        before = self._edit_snapshot()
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
            self._fit_normal_window()

    def document(self):
        return self._document_from_snapshot(self._committed_snapshot())

    def _document_from_snapshot(self, snapshot):
        center = self.view.mapToScene(self.view.viewport().rect().center())
        items = snapshot['items']
        anns = [serialize_annotation(a) for a in snapshot['annotations']]
        version = 3 if anns else (2 if any(item.get('group_id') for item in items) else 1)
        doc = dict(
            version=version,
            items=items,
            view={'center': [center.x(), center.y()], 'zoom': self.view.transform().m11()},
            always_on_top=self.top_button.isChecked(),
        )
        if anns:
            doc['annotations'] = anns
        return doc

    def _mark_save_boundary(self):
        # 写盘回调可能晚于后续编辑。保留保存时的撤销位置，长按方向键仍可继续移动。
        self.view._wheel_series = None
        last = self._last_edit()
        if isinstance(last, _NudgeCommand):
            last.sealed = True

    def _commit_text_for_save(self):
        if not self.text_editor.commit():
            raise ValueError(self.text_editor.commit_error)
        self._mark_save_boundary()

    def _restore_saved_checkpoint(self):
        if (self._pending_clean_snapshot is not None and self._editing_text_state is None
                and self._committed_snapshot() == self._pending_clean_snapshot):
            self._pending_clean_snapshot = None
            self.stack.setClean()
            self.update_status()

    @property
    def file_path(self):
        return self._project_target.path if self._project_target else None

    def _set_project_target(self, target):
        self._project_target = target
        self._set_save_retry(None)
        self.status.restore_summary()

    def _set_save_retry(self, path, warning='', detail=''):
        # 另存失败后保留用户选择的目标。下一次保存重新选路径，不能默默回写原工程。
        self._retry_save_path = path
        if warning or self.status.has_save_problem:
            self.status.set_save_problem(warning, detail)
        self.save_copy_button.setVisible(path is not None or bool(warning))
        self._update_board_title()

    def save_to(self, path):
        self._commit_text_for_save()
        target = self._project_target if Path(path) == self.file_path else OutputTarget.capture(path)
        self._set_project_target(save_document(path, self.document(), self.assets, target=target))
        self._pending_clean_snapshot = None
        self.stack.setClean()
        self.update_status()

    def show_board_actions(self):
        menu = ReferenceMenu(parent=self, animate=False)
        selection = self.scene.selectedItems()
        for button, icon in ((self.ai_button, 'ask_ai'), (self.group_button, 'table')):
            action = menu.add_vector_action(button.text(), icon_name=icon)
            action.setEnabled(button.isEnabled())
            self._connect_menu_action(action, button.click, selection)
        export = ReferenceMenu(self.export_button.text(), menu, animate=False)
        self._add_export_actions(export)
        export_action = menu.addMenu(export)
        export_action.setProperty('vector_icon', 'save')
        export_action.setEnabled(self.export_button.isEnabled())
        top = menu.add_vector_action(self.top_button.text(), icon_name='pin', checkable=True,
                                     checked=self.top_button.isChecked())
        top.triggered.connect(self.top_button.click)
        overflow = [(button, title) for button, title in zip(self._toolbar_buttons, self._toolbar_labels)
                    if button.isHidden()]
        if overflow:
            menu.addSeparator()
            for button, title in overflow:
                action = menu.add_vector_action(title, icon_name=button._explicit_icon)
                action.setEnabled(button.isEnabled())
                action.triggered.connect(button.click)
        try:
            menu.exec_(self.header_more_button.mapToGlobal(self.header_more_button.rect().bottomLeft()))
        finally:
            menu.deleteLater()

    def _add_export_actions(self, menu):
        selection = self.scene.selectedItems()
        all_action = menu.add_vector_action('导出全部图片…\tCtrl+E', icon_name='save')
        all_action.setEnabled(bool(self.scene.items()))
        self._connect_menu_action(all_action, self.export_all)
        selected_action = menu.add_vector_action('导出选中图片…\tCtrl+Shift+E', icon_name='capture')
        selected_action.setEnabled(bool(selection))
        self._connect_menu_action(selected_action, self.export_selected, selection)
        copy_action = menu.add_vector_action('复制选中内容为图片\tCtrl+C', icon_name='window_restore')
        copy_action.setEnabled(bool(selection))
        self._connect_menu_action(copy_action, self.copy_selected, selection)

    def show_export_menu(self):
        menu = ReferenceMenu(parent=self, animate=False)
        try:
            self._add_export_actions(menu)
            menu.exec_(self.export_button.mapToGlobal(QPoint(0,self.export_button.height())))
        finally:
            menu.deleteLater()

    def export_all(self):
        self._choose_export(False)

    def export_selected(self):
        self._choose_export(True)

    def _output_target(self, path):
        try:
            return OutputTarget.capture(path)
        except OSError as exc:
            self.status.setText(f'无法检查目标文件，请重新选择位置。{exc}')
            return None

    def _choose_output_target(self, title, suggested, file_filter, suffix):
        identity = self._document_identity
        path, _ = QFileDialog.getSaveFileName(self, title, str(suggested), file_filter)
        if not path or self._pending_close is not None:
            return
        if identity is not self._document_identity:
            self.status.setText('画布已切换，请在当前画布重新操作')
            return
        appended = not path.lower().endswith(suffix)
        destination = Path(path + suffix if appended else path)
        target = self._output_target(destination)
        if not target:
            if suffix == '.lumiref' and destination != self.file_path:
                self._pending_save_target = None
                self._set_save_retry(destination, '保存位置不可用，请重新选择', self.status.toolTip())
            return
        if appended and target.version is not None:
            # 系统只确认了用户输入的原路径，补上扩展名后可能指向另一个已有文件。
            if QMessageBox.question(
                self, '确认替换', f'“{target.path.name}”已存在，是否替换？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return
        if identity is not self._document_identity:
            self.status.setText('画布已切换，请在当前画布重新操作')
            return
        if self._pending_close is None:
            return target

    def _choose_export(self, selected_only):
        # 选文件名期间可能导入新图片。先定格用户点击导出时的内容，确认后再合成。
        snapshot = self._export_snapshot(selected_only)
        if not snapshot:
            return
        suggested = self.file_path.with_suffix('.png') if self.file_path else Path('参考画布.png')
        title = '导出选中图片' if selected_only else '导出全部图片'
        target = self._choose_output_target(title, suggested, 'PNG 图片 (*.png)', '.png')
        if target:
            self._start_export(target, snapshot)

    def _render_snapshot(self, selected_only):
        # GUI 线程只取不可变快照；后台不读取图元，也不使用低分辨率预览缓存。
        ordered_scene = self.scene.items(Qt.AscendingOrder)
        img_items = [
            item for item in ordered_scene
            if isinstance(item, ReferenceItem) and (not selected_only or item.isSelected())
        ]
        if selected_only:
            sel_img_uids = {item.uid for item in img_items}

            def include_mark(ann):
                # 从留白指向图内的箭头只有终点锚定。跨图连线须选中两张图，或显式选中连线。
                anchors = {ann.anchor_id, ann.end_anchor_id} - {''}
                return ann.isSelected() or (bool(anchors) and anchors <= sel_img_uids)

            ann_items = [
                ann for ann in ordered_scene
                if isinstance(ann, ReferenceAnnotationItem) and include_mark(ann)
            ]
        else:
            ann_items = [ann for ann in ordered_scene if isinstance(ann, ReferenceAnnotationItem)]
        if not img_items and not ann_items:
            self.status.setText('请先选中要导出的图片或标注' if selected_only else '请先加入图片或标注')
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
        annotations = tuple(ann.edit_state() for ann in ann_items)
        assets = {item.asset:self.assets[item.asset] for item in img_items}
        return layers, assets, groups, annotations

    def _export_snapshot(self, selected_only):
        if self._pending_close is not None:
            return None
        if self.export_task.busy:
            self.status.setText('正在处理图片，完成后可再次导出')
            return None
        if not self.text_editor.commit():
            return None
        return self._render_snapshot(selected_only)

    def export_to(self, path, selected_only=False):
        snapshot = self._export_snapshot(selected_only)
        return self._start_export(self._output_target(path), snapshot) if snapshot else False

    def _start_export(self, target, snapshot):
        if target is None or self._pending_close is not None or self.export_task.busy:
            return False
        layers, assets, groups, annotations = snapshot
        self._export_operation = '导出'
        self.status.setText('正在导出 PNG…')
        self.export_task.start(lambda cancel: export_png(
            target.path, layers, assets, cancel, groups=groups, annotations=annotations, target=target,
        ))
        return True

    def _clipboard_changed(self):
        self._clipboard_revision += 1

    def copy_selected(self):
        if self._pending_close is not None:
            return False
        if self.text_editor.isVisible():
            self.text_editor.editor.copy()
            return False
        if self.active_tool != 'select' and self.view.gesture_start is not None:
            self.status.setText('请先松开鼠标完成标注，再复制图片')
            return False
        snapshot = self._render_snapshot(True)
        if not snapshot:
            self.status.setText('请先选中要复制的图片或标注')
            return False
        # 只有最后一次复制可以更新剪贴板。中间没有被粘贴引用的请求可以直接跳过。
        current = self._current_copy()
        if current is not None and current.snapshot == snapshot:
            return True
        active = 1 if self.export_task.busy and self._export_operation == '复制' else 0
        while len(self._copies) > active and not self._copies[-1].needs_pixels():
            self._copies.pop()
        self._copies.append(_CopyRequest(self._clipboard_revision, snapshot))
        if not self.export_task.busy:
            self._start_copy()
        elif self._export_operation == '导出':
            self.status.setText('已记下选区，PNG 导出结束后自动复制')
        else:
            self.status.setText('已更新复制选区，正在合成…')
        return True

    def _start_copy(self):
        layers, assets, groups, annotations = self._copies[0].snapshot
        self._export_operation = '复制'
        self.status.setText('正在合成选中图片…')
        self.export_task.start(lambda cancel: render_clipboard_image(
            layers, assets, cancel, groups=groups, annotations=annotations,
        ))

    def _finish_render(self, message, *, error=False):
        # 串行合成，防止连续操作同时分配多张高清大图。中途撤销的粘贴也不再占用合成时间。
        while self._copies:
            if self._copies[0].needs_pixels() or (len(self._copies) == 1 and self._pending_close is None):
                # 保存导出结果或较早的粘贴错误，避免下一次复制的进度提示把它抹掉。
                if message:
                    self._render_notice = (message, error)
                self._start_copy()
                return
            self._copies.popleft()
        previous, earlier_error = self._render_notice
        self._render_notice = ('', False)
        if self._pending_close is None:
            self.status.show_result(f'{previous} · {message}' if previous else message, error=error or earlier_error)

    def _export_failed(self, message):
        if self._export_operation == '复制':
            source = self._copies.popleft()
            had_paste = source.needs_pixels()
            self._resolve_pastes(source)
            if self._copies:
                self._finish_render(f'上次粘贴失败：{message}' if had_paste else '', error=True)
                return
        self._finish_render(f'{self._export_operation}失败：{message}', error=True)

    def _export_ready(self, result):
        if 'image' in result:
            source = self._copies.popleft()
            paste_error = self._resolve_pastes(source, result['png'])
            if self._copies or self._pending_close is not None:
                self._finish_render(paste_error or '', error=bool(paste_error))
                return
            if source.revision != self._clipboard_revision:
                self._finish_render(f'剪贴板已更新，未覆盖 · {paste_error}' if paste_error else
                                    '剪贴板已更新，未覆盖，请重新按 Ctrl+C 复制图片', error=True)
                return
            mime = QMimeData()
            mime.setImageData(result['image'])
            mime.setData('image/png', result['png'])
            QApplication.clipboard().setMimeData(mime)
            if paste_error:
                self._finish_render(f'已复制 · {paste_error}', error=True)
                return
            suffix = ' · 已按大图上限等比缩小' if result['reduced'] else ''
            self._finish_render(f"已复制为图片 · {result['width']} × {result['height']}{suffix} · 可直接粘贴发送")
            return
        suffix = ' · 已按大图上限等比缩小' if result['reduced'] else ''
        self._finish_render(f"已导出 {Path(result['path']).name} · {result['width']} × {result['height']}{suffix}")

    def save_async(self, path, on_saved=None):
        if not self._can_save_project() or not self.text_editor.commit():
            return
        target = path if isinstance(path, OutputTarget) else self._output_target(path)
        if target is None:
            return
        initial_project = self._project_target
        identity = self._document_identity
        snapshot = {}
        request = (target, snapshot)
        self._pending_save_target = request
        self._update_board_title()

        def prepare():
            if identity is not self._document_identity:
                raise ValueError('画布已切换，请在当前画布重新保存')
            # 连续 Ctrl+S 只接受队列中前一次成功写入的版本，失败后不重新授权磁盘上的同名文件。
            expected = target
            if self._project_target is not initial_project and self.file_path == target.path:
                expected = self._project_target
            # 等前面的导入交付，再以实际写入的状态分隔连续操作。后续对比保留原生笔迹。
            self._mark_save_boundary()
            snapshot.update(self._committed_snapshot())
            document = self._document_from_snapshot(snapshot)
            assets = dict(self.assets)
            def write(cancel):
                check_cancelled(cancel)
                try:
                    return save_document(target.path, document, assets, target=expected)
                except OutputConflict:
                    return None
            return write

        def release_target():
            if self._pending_save_target is not request:
                return False
            self._pending_save_target = None
            return True

        def ready(written):
            latest = release_target()
            if written is None:
                if not latest:
                    return
                path = target.path
                self._set_save_retry(
                    path.with_name(f'{path.stem} - 副本{path.suffix}'), '保存冲突，未覆盖',
                    f'无法确认 {target.path} 仍是原版本，当前画布已保留。可按 Ctrl+Shift+S 另存为副本',
                )
                return
            # 较早的保存仍要更新已落盘版本，但不能清掉用户后来选择的新路径及重试入口。
            self._project_target = written
            if latest:
                self._set_save_retry(None)
            unchanged = self._editing_text_state is None and self._committed_snapshot() == snapshot
            # 落盘版本变了，旧的撤销栈保存点已失效。当前有更新时，等撤销回落盘内容再恢复已保存状态。
            self._pending_clean_snapshot = None if unchanged else snapshot
            if unchanged:
                self.stack.setClean()
            else:
                self.stack.resetClean()
            self.update_status()
            if latest:
                self.status.show_saved(target.path, unchanged)
            if callable(on_saved):
                # 等连续保存和图片导入完成后再切换画布，避免队列把新画布写回旧文件。
                def replace_after_saves():
                    if (self._pending_close is not None or identity is not self._document_identity
                            or self._retry_save_path is not None):
                        return
                    if (self._editing_text_state is None and self.view.gesture_start is None
                            and self._edit_snapshot() == snapshot):
                        on_saved()
                    else:
                        self.status.setText('保存期间有新编辑，已保留当前画布')
                self.import_jobs.when_idle(replace_after_saves)

        def failed(message):
            if not release_target() or identity is not self._document_identity:
                return
            self._set_save_retry(
                target.path if target.path != self.file_path else None,
                f'保存失败：{message}', f'未能保存到 {target.path}。{message}',
            )

        self.import_jobs.submit(prepare, ready, failed, prepare=True)

    def _can_save_project(self):
        if self._project_load is None:
            return True
        self.status.setText('画布正在打开或恢复，完成后可保存')
        return False

    def save(self, on_saved=None):
        # 另存为还在队列或正在写入时，后续保存继续写入已经选定的新文件。
        if self._pending_save_target:
            self.save_async(self._pending_save_target[0], on_saved)
        elif self._project_target and self._retry_save_path is None:
            self.save_async(self._project_target, on_saved)
        else:
            self.save_as(on_saved)

    def save_as(self, on_saved=None):
        if not self._can_save_project() or not self.text_editor.commit():
            return
        suggested = self._retry_save_path or self.file_path or '参考画布.lumiref'
        target = self._choose_output_target('保存参考画布', suggested,
                                            'LumiPin 参考画布 (*.lumiref)', '.lumiref')
        if target:
            self.save_async(target, on_saved)

    @staticmethod
    def _read_project(path, cancel=None):
        target = OutputTarget.capture(path)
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
        return document, assets, images, target

    def load_path(self, path, session=False):
        self._apply_project(path, session, self._read_project(path))

    def load_path_async(self, path, session=False):
        self._project_load = 'restore' if session else 'open'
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
                        try:
                            self._backup_session()
                        except OSError:
                            snapshot['protected'] = True
                    raise
            return read
        def failed(message):
            self._project_load = None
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
                or self._editing_text_state is not None
            ):
                if session:
                    # 下次写恢复副本前保留上次画布，避免它被这次的新编辑覆盖。
                    self._session_backup_required = True
                failed('读取期间画布有修改，已保留当前内容，请重新打开')
                return
            visible = self.isVisible()
            self._apply_project(path, session, project)
            self._project_load = None
            if visible:
                self.show()  # 置顶标志变化可能暂时隐藏原窗口。
        self.import_jobs.submit(prepare, ready, failed, prepare=True)

    def _apply_project(self, path, session, project):
        document, assets, images, target = project
        # 自动恢复仅填充刚打开的空画布。保留其标识，让恢复期间开始的截图
        # 无论在读取完成前还是完成后返回，都能加入同一份画布。
        if not (session and self._project_load == 'restore' and not self.scene.items()):
            self._document_identity = object()
        if self._project_load is not None:
            # 串行队列中尚未执行的粘贴是在等待本次打开或恢复，归入即将显示的画布。
            for item in self._pending_imports:
                item.document = self._document_identity
                item.previous = None
        self.preview_cache.clear()
        self.assets, self._images = assets, images
        self.apply_board_state(document['items'], document.get('annotations', []))
        self.set_active_tool('select')
        self._pending_clean_snapshot = None
        self.stack.clear()
        if session:
            # 恢复时沿用上次打开或保存的版本，不能把程序关闭期间的外部修改当成已确认的版本。
            version = document.get('file_version')
            if not (isinstance(version, list) and len(version) == 4 and all(type(n) is int for n in version)):
                version = None
            target = (OutputTarget(Path(document['file_path']), tuple(version) if version else None)
                      if document.get('file_path') else None)
        self._set_project_target(target)
        retry = document.get('retry_save_path')
        if session and isinstance(retry, str) and retry.lower().endswith('.lumiref') and '\x00' not in retry:
            self._set_save_retry(Path(retry), '上次保存未完成，请另存为', f'上次未能保存到 {retry}，请另存为')
        if session and document.get('dirty'):
            self.stack.resetClean()
        view = document.get('view', {'zoom':1, 'center':[0,0]})
        self.view.resetTransform()
        self.view.scale(view['zoom'], view['zoom'])
        center = QPointF(*view['center'])
        self.view.centerOn(center)
        # centerOn 对滚动条取整与保存时的 QRect.center() 不同，反复打开会逐像素漂移。
        delta = self.view.mapFromScene(center) - self.view.viewport().rect().center()
        for bar, offset in ((self.view.horizontalScrollBar(), delta.x()),
                            (self.view.verticalScrollBar(), delta.y())):
            if offset:
                bar.setValue(bar.value() + offset)
        self.top_button.setChecked(bool(document.get('always_on_top', True)))
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self.top_button.isChecked())
        self._loaded = True
        self.update_status()

    def _allow_replace(self, after_save=None):
        if self.import_jobs.busy:
            self.status.setText('正在处理图片或保存，请完成后再打开或新建画布')
            return False
        if not self.text_editor.commit():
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
        self._document_identity = object()
        if self.text_editor.isVisible():
            self.text_editor.cancel()
        self.view.cancel_active_stroke()
        self.set_active_tool('select')
        self.scene.clear()
        self._pending_clean_snapshot = None
        self.stack.clear()
        self.assets.clear()
        self._images.clear()
        self.preview_cache.clear()
        self._set_project_target(None)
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
        if self._project_target and self._project_target.version:
            document['file_version'] = list(self._project_target.version)
        if self._retry_save_path is not None:
            document['retry_save_path'] = str(self._retry_save_path)
        document['dirty'] = not self.stack.isClean()
        return document

    def save_session(self):
        if self.import_jobs.busy:
            raise RuntimeError('画布仍在处理图片或保存，请稍后再退出')
        self._commit_text_for_save()
        document = self._session_document()
        if document is not None:
            self._write_session(document, self.assets, self._session_backup_required)
            self._session_backup_required = False
            self._remember_window_layout()

    def _backup_session(self):
        backup = self.session_path.with_name(self.session_path.name + '.recovery-' + uuid.uuid4().hex[:8])
        shutil.copy2(self.session_path, backup)

    def _write_session(self, document, assets, preserve_previous):
        if preserve_previous:
            self._backup_session()
        save_document(self.session_path, document, assets)

    def flush_session(self, on_saved, on_failed, valid=None):
        """等已有任务交付后写入最新快照；写盘期间的新编辑也必须落盘。"""
        snapshot = {}
        def prepare():
            if valid is not None and not valid():
                return lambda cancel: None
            self._commit_text_for_save()
            document = self._session_document()
            snapshot['document'] = document
            assets = dict(self.assets)
            preserve_previous = self._session_backup_required
            def write(cancel):
                check_cancelled(cancel)
                if document is not None:
                    self._write_session(document, assets, preserve_previous)
            return write
        def ready(_):
            if snapshot.get('document') is not None:
                self._session_backup_required = False
            def drained():
                if valid is not None and not valid():
                    return
                try:
                    self._commit_text_for_save()
                    if snapshot['document'] != self._session_document():
                        self.flush_session(on_saved, on_failed, valid)
                    else:
                        if snapshot['document'] is not None:
                            self._remember_window_layout()
                        on_saved()
                except Exception as exc:
                    on_failed(str(exc))
            # 等排队导入实际交付后再核对，而不是让两个保存任务互相等待。
            self.import_jobs.when_idle(drained)
        self.import_jobs.submit(prepare, ready, on_failed, prepare=True)

    def done(self, result):
        if self._pending_close is not None or not self.text_editor.commit():
            return
        for dialog in list(self._ai_dialogs):
            self._ai_dialogs.discard(dialog)
            dialog.close()
        self.view.cancel_active_stroke()
        # 已请求的粘贴属于画布编辑，等它入队写完恢复副本。单纯的复制或导出仍可取消。
        if not any(item.resolve is not None for item in self._pending_imports):
            self.export_task.cancel()
            self._copies.clear()
            self._render_notice = ('', False)
        token = object()
        self._pending_close = token
        self._finish_entrance_motion()
        self.hide()
        def saved():
            self._pending_close = None
            super(ReferenceBoard, self).done(result)
            # 持久化成功且未重新打开，才释放预览与撤销历史。
            self._document_identity = object()
            self.scene.clear()
            self._pending_clean_snapshot = None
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
