"""参考图画布：多图整理、自由视角、可撤销编辑与嵌入图片的本地文件。"""
import hashlib
import math
from pathlib import Path
import shutil
import uuid

from PyQt5.QtCore import QBuffer, QEvent, QIODevice, QPoint, QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QImageReader, QKeySequence, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import (
    QApplication, QDialog, QFileDialog, QGraphicsItem, QGraphicsObject, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QInputDialog, QLabel, QMessageBox, QShortcut, QSizeGrip, QUndoCommand, QUndoStack, QVBoxLayout,
)
from pro_features import ProHudDialog, RecorderVectorButton
from ui_theme import S, is_dark_mode
from reference_document import load_document, save_document, MAX_IMAGE_BYTES
from reference_layout import pack_for_viewport
from background_tasks import LatestTask
from reference_export import export_png
from reference_jobs import ReferenceJobs
from reference_preview import DetailCache, THUMB_BUDGET, decode_preview as decode_image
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
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self._pan = None
        self._before = None
        self._space = False
        self._group_drag = None
        self._drop_items = ()
        self._drop_target = None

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

    def mousePressEvent(self, event):
        self._drop_items = ()
        self._set_drop_target(None)
        item = None
        if event.button() == Qt.MiddleButton or (self._space and event.button() == Qt.LeftButton):
            self._pan = event.pos()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        self._before = self.board.item_states()
        if event.button() == Qt.LeftButton:
            members = self.group_at_header(self.mapToScene(event.pos()))
            if members:
                if self.select_group(members,event.modifiers()):
                    self._group_drag = (self.mapToScene(event.pos()), [(i,QPointF(i.pos())) for i in self.scene().selectedItems()])
                event.accept()
                return
            item = self.itemAt(event.pos())
            if isinstance(item,ReferenceItem) and item.group_id:
                if not self.select_group(self.board.groups()[item.group_id],event.modifiers()):
                    event.accept()
                    return
                # 组已按 Ctrl 语义处理选择，避免 Qt 再把被点中的单张取消选中。
                if event.modifiers() & Qt.ControlModifier:
                    event.accept()
                    return
        super().mousePressEvent(event)
        if (event.button() == Qt.LeftButton and isinstance(item, ReferenceItem)
                and not item.group_id and item._resize_origin is None):
            selected = self.scene().selectedItems()
            if selected and all(not member.group_id for member in selected):
                self._drop_items = tuple(member.uid for member in selected)

    def _set_drop_target(self, group_id):
        if group_id != self._drop_target:
            self._drop_target = group_id
            self.viewport().update()

    def mouseMoveEvent(self, event):
        if self._group_drag is not None:
            start, positions = self._group_drag
            delta = self.mapToScene(event.pos())-start
            for item,position in positions:
                item.setPos(position+delta)
            self.viewport().update()
            event.accept()
            return
        if self._pan is not None:
            delta = event.pos()-self._pan
            self._pan = event.pos()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value()-delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value()-delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)
        if self._drop_items:
            self._set_drop_target(self.board.group_at(self.mapToScene(event.pos())))
        if self.board.groups():
            self.viewport().update()

    def mouseReleaseEvent(self, event):
        if self._pan is not None:
            self._pan = None
            self.unsetCursor()
            event.accept()
            return
        if self._group_drag is not None:
            self._group_drag = None
            event.accept()
        else:
            super().mouseReleaseEvent(event)
        joined = False
        if self._before is not None and self._drop_items and event.button() == Qt.LeftButton:
            before = {item['id']:item for item in self._before}
            members = [item for item in self.scene().items() if item.uid in self._drop_items]
            moved = any(item.uid in before and
                        (item.x(),item.y()) != (before[item.uid]['x'],before[item.uid]['y']) for item in members)
            if moved:
                joined = self.board._assign_group(members,self.board.group_at(self.mapToScene(event.pos())))
                if joined:self.board._selection_changed()
        self._drop_items = ()
        self._set_drop_target(None)
        if self._before is not None:
            self.board.record_change(self._before, '加入分组' if joined else '移动或缩放图片')
            self._before = None

    def mouseDoubleClickEvent(self, event):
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
        members = self.group_at_header(self.mapToScene(event.pos()))
        item = self.itemAt(event.pos())
        if members:
            self.select_group(members)
        elif isinstance(item,ReferenceItem) and not item.isSelected():
            self.scene().clearSelection()
            item.setSelected(True)
        self.board.show_group_menu(event.globalPos())
        event.accept()

    def wheelEvent(self, event):
        factor = 1.0015 ** event.angleDelta().y()
        selected = self.scene().selectedItems()
        if event.modifiers() & Qt.ControlModifier and selected:
            before = self.board.item_states()
            for members in self.board.layout_units(selected):
                applied = max(max(.05/i.scale() for i in members), min(factor,min(20/i.scale() for i in members)))
                anchor = item_bounds(members).topLeft()
                for item in members:
                    if item.group_id:
                        item.setPos(anchor+(item.pos()-anchor)*applied)
                    item.setScale(item.scale()*applied)
            self.board.record_change(before, '缩放图片')
        else:
            zoom = self.transform().m11()
            target = max(.02, min(8, zoom*factor))
            self.scale(target/zoom, target/zoom)
        self.board.update_status()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Space:
            self._space = True
            self.setCursor(Qt.OpenHandCursor)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_Space:
            self._space = False
            self.unsetCursor()
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._drop_items = ()
        self._set_drop_target(None)
        self._space = False
        self._pan = None
        self._group_drag = None
        self.unsetCursor()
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
        self.board, self.before, self.after = board, before, after
        self.first = True

    def redo(self):
        if self.first:
            self.first = False
        else:
            self.board.apply_items(self.after)
        self.board.update_status()

    def undo(self):
        self.board.apply_items(self.before)
        self.board.update_status()


class ReferenceBoard(ProHudDialog):
    captureRequested = pyqtSignal()

    def __init__(self, session_path, parent=None):
        super().__init__(parent)
        # 参考画布是独立工作窗口，提供任务栏入口；不改变识字等其他 HUD 子弹窗。
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                            Qt.WindowSystemMenuHint | Qt.WindowMinimizeButtonHint)
        self._restore_without_animation = False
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
        self.scene.selectionChanged.connect(self._selection_changed)
        self.view = ReferenceView(self)
        self.top_button = RecorderVectorButton('置顶', self, icon_name='pin')
        self.top_button.setCheckable(True)
        self.top_button.setChecked(True)
        self.top_button.clicked.connect(self.toggle_top)
        self.export_button = RecorderVectorButton('导出图片', self, icon_name='save')
        self.export_button.clicked.connect(self.show_export_menu)
        self.group_button = RecorderVectorButton('打组', self, icon_name='table')
        self.group_button.setToolTip('多选图片后打组（Ctrl+G） · 右键可重命名或解散组')
        self.group_button.clicked.connect(self.create_group)
        self.minimize_button = RecorderVectorButton('−', self, radius=7.0)
        self.minimize_button.setFixedSize(S(28),S(28))
        self.minimize_button.setAutoDefault(False)
        self.minimize_button.setToolTip('最小化到任务栏')
        self.minimize_button.setAccessibleName('最小化')
        self.minimize_button.clicked.connect(self.minimize_to_taskbar)
        self.export_task = LatestTask(self, 'LumiReferenceExport')
        self.export_task.busyChanged.connect(lambda busy: self.export_button.setEnabled(not busy))
        self.export_task.succeeded.connect(self._export_ready)
        self.export_task.failed.connect(lambda message: self.status.setText(f'导出失败：{message}'))
        QApplication.instance().aboutToQuit.connect(self.export_task.close)
        root = QVBoxLayout(self)
        pad = self._shadow_pad
        root.setContentsMargins(pad+S(16), pad+S(12), pad+S(16), pad+S(12))
        root.addLayout(self.build_hud_header('paste_pin', '#8b6cf5', '参考画布', right_widgets=[self.group_button, self.export_button, self.top_button, self.minimize_button]))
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
        grip = QSizeGrip(self)
        footer.addWidget(grip)
        root.addLayout(footer)
        self._shortcuts = []
        for key, callback in (('Ctrl+V', self.paste), ('Ctrl+O', self.open), ('Ctrl+S', self.save),
                              ('Ctrl+Shift+S', self.save_as), ('Ctrl+N', self.new), ('Ctrl+Z', self.stack.undo),
                              ('Ctrl+Shift+Z', self.stack.redo), ('Ctrl+Y', self.stack.redo),
                              ('Delete', self.delete_selected), ('Ctrl+A', self.select_all), ('F', self.fit_all),
                              ('Ctrl+P', self.arrange), ('Ctrl+E', self.export_all),
                              ('Ctrl+Shift+E', self.export_selected), ('Ctrl+G', self.create_group),
                              ('Ctrl+Shift+G', self.ungroup_selected), ('F2', self.rename_group)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)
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
        # 系统发出的显示事件（从任务栏恢复、重新露出）可能连续到达多次，
        # 只有程序主动 show() 才播放入场动画，否则每次恢复都会把窗口下移一段。
        if event.spontaneous() or self.isMinimized() or self._restore_without_animation:
            # 从任务栏恢复不重放位移动画，保留原窗口位置和画布视角。
            if not self.isMinimized():
                self._restore_without_animation = False
                self.setWindowOpacity(1.0)
            QDialog.showEvent(self,event)
            return
        super().showEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.WindowStateChange and self.isMinimized():
            self._restore_without_animation = True
        super().changeEvent(event)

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

    def item_states(self):
        return [item.state() for item in sorted(self.scene.items(), key=lambda i: i.uid)]

    def groups(self):
        groups = {}
        for item in self.scene.items():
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
            if not item.group_id:
                item.group_id,item.group_name = group_id,name
                item.refresh_tooltip()
                changed = True
        return changed

    def layout_units(self, items):
        units = {}
        for item in sorted(items,key=lambda i:(i.zValue(),i.uid)):
            key = ('group',item.group_id) if item.group_id else ('image',item.uid)
            units.setdefault(key,[]).append(item)
        return list(units.values())

    def _selection_changed(self):
        if self._selecting_group:
            return
        self._selecting_group = True
        try:
            selected = {i.group_id for i in self.scene.selectedItems() if i.group_id}
            for item in self.scene.items():
                if item.group_id in selected:
                    item.setSelected(True)
        finally:
            self._selecting_group = False
        self.update_status()

    def create_group(self):
        members = self.scene.selectedItems()
        if len(members) < 2:
            self.status.setText('请先选中至少两张图片，再打组')
            return
        name,ok = QInputDialog.getText(self,'创建分组','分组名称：',text=f'分组 {len(self.groups())+1}')
        if ok:
            self.group_selected(name)

    def group_selected(self, name):
        name = name.strip()
        members = self.scene.selectedItems()
        if len(members) < 2 or not name or len(name)>80:
            self.status.setText('请选择至少两张图片，名称需为 1～80 个字符')
            return False
        before = self.item_states()
        group_id = uuid.uuid4().hex
        for item in members:
            item.group_id, item.group_name = group_id,name
            item.refresh_tooltip()
        # 创建分组同时收紧成员间距；一次撤销可恢复打组前的全部位置。
        self._compact_members(members)
        self.record_change(before,'创建分组')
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
        selected_ids = {i.group_id for i in self.scene.selectedItems() if i.group_id}
        if not selected_ids:
            self.status.setText('请先选中需要整理的分组')
            return
        before = self.item_states()
        members = []
        for group_id, group in self.groups().items():
            if group_id in selected_ids:
                self._compact_members(group)
                members.extend(group)
        self.record_change(before,'整理组内图片')
        self.fit_items(members)

    def selected_group_id(self):
        selected = self.scene.selectedItems()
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
        before = self.item_states()
        for item in self.groups()[group_id]:
            item.group_name = name
            item.refresh_tooltip()
        self.record_change(before,'重命名分组')
        return True

    def ungroup_selected(self):
        groups = {i.group_id for i in self.scene.selectedItems() if i.group_id}
        before = self.item_states()
        for item in self.scene.items():
            if item.group_id in groups:
                item.group_id = item.group_name = ''
                item.refresh_tooltip()
        self.record_change(before,'解散分组')

    def show_group_menu(self, position):
        menu = MacVectorMenu(parent=self)
        create = menu.add_vector_action('打组…  Ctrl+G',icon_name='table')
        create.setEnabled(len(self.scene.selectedItems())>=2)
        create.triggered.connect(self.create_group)
        rename = menu.add_vector_action('重命名分组…  F2',icon_name='edit')
        rename.setEnabled(bool(self.selected_group_id()))
        rename.triggered.connect(self.rename_group)
        compact = menu.add_vector_action('整理组内图片',icon_name='table')
        compact.setEnabled(any(i.group_id for i in self.scene.selectedItems()))
        compact.triggered.connect(self.compact_selected_groups)
        dissolve = menu.add_vector_action('解散组  Ctrl+Shift+G',icon_name='table')
        dissolve.setEnabled(any(i.group_id for i in self.scene.selectedItems()))
        dissolve.triggered.connect(self.ungroup_selected)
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
        for item in self.scene.items():
            if item.asset == key:
                item.update()

    def apply_items(self, states):
        self.scene.blockSignals(True)
        try:
            self.scene.clear()
            for state in states:
                self.scene.addItem(ReferenceItem(state, self.image_for(state['asset']), self.preview_for))
        finally:
            self.scene.blockSignals(False)

    def record_change(self, before, label):
        after = self.item_states()
        if before != after:
            self.preview_cache.new_view()
            self.stack.push(LayoutCommand(self, before, after, label))

    def update_status(self, *args):
        if not hasattr(self, 'status'):
            return
        count = len(self.scene.items())
        selected = len(self.scene.selectedItems())
        groups = self.groups()
        self.status.setText(f'{count} 张 · {len(groups)} 组 · 选中 {selected} · {self.view.transform().m11():.0%}   |   滚轮缩放 · 空格/中键平移 · Ctrl+G 打组')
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
        if len(self.scene.items()) >= 1000:
            raise ValueError('画布最多容纳 1000 张图片')
        data = encode_image(image)
        position,group_id = self._import_destination(point)
        return self._add_prepared(data, hashlib.sha256(data).hexdigest(), decode_image(data), name, position, group_id)

    def _add_prepared(self, data, key, preview, name, point, group_id=None):
        if len(self.scene.items()) >= 1000:
            raise ValueError('画布最多容纳 1000 张图片')
        if key not in self.assets and sum(map(len, self.assets.values()))+len(data) > 512*1024*1024:
            raise ValueError('画布图片总大小超过 512 MiB，请另建画布')
        preview = self._images.get(key) or preview
        total_bytes = sum(im.image.sizeInBytes() for k, im in self._images.items() if k != key)
        if total_bytes+preview.image.sizeInBytes() > THUMB_BUDGET:
            raise ValueError('画布预览内存已达上限，请另建画布')
        self.assets[key] = data
        self._images[key] = preview
        before = self.item_states()
        point = point if point is not None else self.view.mapToScene(self.view.viewport().rect().center())
        item = ReferenceItem(dict(id=uuid.uuid4().hex, asset=key, name=name, x=point.x(), y=point.y(), scale=1, z=len(before)), preview, self.preview_for)
        self.scene.clearSelection()
        self.scene.addItem(item)
        self._assign_group([item],group_id)
        item.setSelected(True)
        if not before:
            self.view.centerOn(item.sceneBoundingRect().center())
        self.record_change(before, '加入图片')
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
        before = self.item_states()
        for item in self.scene.selectedItems():
            self.scene.removeItem(item)
            item.deleteLater()
        self.record_change(before, '移除图片')

    def arrange(self):
        # 只选中一个组时，按钮直接整理组内，避免对整组零位移而看起来无效。
        if self.selected_group_id():
            self.compact_selected_groups()
            return
        items = self.scene.selectedItems()
        if len(items) < 2:
            items = self.scene.items()
        if not items:
            return
        before = self.item_states()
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
        self.record_change(before, '排列图片')
        self.fit_items(items)

    def fit_all(self):
        self.fit_items(self.scene.items())

    def fit_items(self, items):
        if items:
            bounds = QRectF()
            for item in items:
                bounds = bounds.united(item.sceneBoundingRect())
            for unit in self.layout_units(items):
                if unit[0].group_id:
                    bounds = bounds.united(group_frame(unit))
            viewport = self.view.viewport().size()
            zoom = min(max(1, viewport.width()-32)/bounds.width(), max(1, viewport.height()-32)/bounds.height())
            target = max(.02, min(8, zoom))
            self.view.resetTransform()
            self.view.scale(target, target)
            self.view.centerOn(bounds.center())
        else:
            self.view.resetTransform()
            self.view.centerOn(0, 0)
        self.update_status()

    def toggle_top(self, checked):
        self._finish_entrance_motion()
        geometry = self.geometry()
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) != bool(checked):
            # 切换置顶会重建原生窗口并重新显示；这次显示只是恢复原位，不重放入场动画。
            self._restore_without_animation = True
            self.setWindowFlag(Qt.WindowStaysOnTopHint, checked)
        self.show()
        self.setGeometry(geometry)

    def document(self):
        center = self.view.mapToScene(self.view.viewport().rect().center())
        return dict(version=2 if self.groups() else 1, items=self.item_states(), view={'center':[center.x(),center.y()], 'zoom':self.view.transform().m11()},
                    always_on_top=self.top_button.isChecked())

    def save_to(self, path):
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

    def export_to(self, path, selected_only=False):
        if self.export_task.busy:
            return False
        # GUI 线程只取不可变快照；后台不读取图元，也不使用低分辨率预览缓存。
        items = [item for item in self.scene.items(Qt.AscendingOrder) if not selected_only or item.isSelected()]
        if not items:
            self.status.setText('没有可导出的图片')
            return False
        layers = []
        grouped = {}
        for item in items:
            rect = item.mapRectToScene(item.body)
            layers.append((item.asset,rect.x(),rect.y(),rect.width(),rect.height()))
            if item.group_id:
                name,bounds = grouped.get(item.group_id,(item.group_name,QRectF()))
                grouped[item.group_id] = (name,bounds.united(rect))
        groups = tuple((name,r.x(),r.y(),r.width(),r.height()) for name,r in grouped.values())
        assets = {item.asset:self.assets[item.asset] for item in items}
        self.status.setText('正在导出 PNG…')
        self.export_task.start(lambda cancel: export_png(path,layers,assets,cancel,groups=groups))
        return True

    def _export_ready(self, result):
        suffix = ' · 已按大图上限等比缩小' if result['reduced'] else ''
        self.status.setText(f"已导出 {Path(result['path']).name} · {result['width']} × {result['height']}{suffix}")

    def save_async(self, path, on_saved=None):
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
            unchanged = (self.stack.index() == snapshot['index'] and
                         self.item_states() == snapshot['document']['items'])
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
            snapshot.update(items=self.item_states(), index=self.stack.index(), protected=False)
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
            if self.item_states() != snapshot['items'] or self.stack.index() != snapshot['index']:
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
        self.apply_items(document['items'])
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
