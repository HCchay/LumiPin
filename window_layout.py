# -*- coding: utf-8 -*-
"""将浮动面板限制在当前显示器工作区，内容溢出交给滚动区域处理。"""
from PyQt5.QtCore import QPoint, QRect, QSize, Qt, QPropertyAnimation, QEasingCurve
from PyQt5.QtGui import QCursor, QGuiApplication, QTextDocument, QTextOption
from PyQt5.QtWidgets import QFrame, QLayout, QPlainTextEdit, QScrollArea, QVBoxLayout, QWidget


SOURCE_GAP = 12


class FormScrollArea(QScrollArea):
    """让表单在可用高度内滚动，同时把主体的建议尺寸交给外层布局。"""
    def __init__(self, parent):
        from ui_theme import S
        super().__init__(parent)
        self.setFrameShape(QFrame.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setStyleSheet('QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }')
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(S(8))
        self.setWidget(body)

    def sizeHint(self):
        return self.widget().sizeHint()

    def reveal(self, widget):
        from ui_theme import S
        center = widget.mapTo(self.widget(), widget.rect().center())
        self.ensureVisible(center.x(), center.y(), 0, (widget.height() + 1) // 2 + S(4))


class ContentResultEdit(QPlainTextEdit):
    """正文的建议高度随内容变化，仍允许布局压缩并显示滚动条。"""
    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(getattr(self, "_content_height", 62))
        return hint


def set_dialog_anchor(dialog, global_rect):
    """在显示前保存来源区域；不依赖鼠标后续移动，也不覆盖用户后续拖动。"""
    if global_rect is not None and not global_rect.isEmpty():
        dialog._lumipin_source_rect = QRect(global_rect)
        dialog._lumipin_anchor_pending = True


def _source_side_rooms(source, safe):
    """来源右、左、下、上四个可用区域，保留弹窗与截图之间的间隔。"""
    return (
        safe.adjusted(max(0, source.right() + SOURCE_GAP + 1 - safe.left()), 0, 0, 0),
        safe.adjusted(0, 0, min(0, source.left() - SOURCE_GAP - 1 - safe.right()), 0),
        safe.adjusted(0, max(0, source.bottom() + SOURCE_GAP + 1 - safe.top()), 0, 0),
        safe.adjusted(0, 0, 0, min(0, source.top() - SOURCE_GAP - 1 - safe.bottom())),
    )


def beside_source(source, size, safe, preferred_side=None):
    """优先原有一侧，再尝试右、左、下、上；放不下时选择遮挡最少的位置。"""
    gap = SOURCE_GAP
    centered = QRect(QPoint(), size)
    centered.moveCenter(source.center())
    positions = [QPoint(source.right()+1+gap, centered.y()),
                 QPoint(source.left()-size.width()-gap, centered.y()),
                 QPoint(centered.x(), source.bottom()+1+gap),
                 QPoint(centered.x(), source.top()-size.height()-gap)]
    if preferred_side is not None:
        positions.insert(0, positions.pop(preferred_side))
    # 四角覆盖空间不足时的最小遮挡候选，避免仅居中对齐造成额外遮挡。
    positions += [safe.topLeft(), QPoint(safe.right()-size.width()+1, safe.top()),
                  QPoint(safe.left(), safe.bottom()-size.height()+1),
                  QPoint(safe.right()-size.width()+1, safe.bottom()-size.height()+1)]
    candidates = []
    for point in positions:
        rect = QRect(QPoint(max(safe.left(), min(point.x(), safe.right()-size.width()+1)),
                            max(safe.top(), min(point.y(), safe.bottom()-size.height()+1))), size)
        overlap = rect.intersected(source)
        area = max(0, overlap.width()) * max(0, overlap.height())
        if area == 0:
            return rect.topLeft()
        distance = (rect.center()-source.center()).manhattanLength()
        candidates.append((area, distance, rect))
    return min(candidates, key=lambda candidate: candidate[:2])[2].topLeft()


def dialog_work_area(dialog):
    anchor = getattr(dialog, "_lumipin_source_rect", None)
    if anchor is not None and getattr(dialog, "_lumipin_anchor_pending", False):
        screens = QGuiApplication.screens()
        def overlap(screen):
            rect = anchor.intersected(screen.geometry())
            return max(0, rect.width()) * max(0, rect.height())
        screen = max(screens, key=overlap) if screens else None
        if screen is not None and overlap(screen) == 0:
            screen = QGuiApplication.screenAt(anchor.center()) or dialog.screen()
    elif anchor is not None:
        screen = dialog.screen()
    else:
        screen = QGuiApplication.screenAt(QCursor.pos()) or dialog.screen()
    return (screen or QGuiApplication.primaryScreen()).availableGeometry()


def fit_text_result(dialog, editor, minimum_width=460, preview_width=0):
    """按真实字体换行估算正文高度；尺寸有上限，长内容由编辑器滚动。"""
    from ui_theme import S
    anchor = getattr(dialog, "_lumipin_source_rect", None)
    anchored = anchor is not None and not getattr(dialog, "_lumipin_user_positioned", False)
    if anchored:
        dialog._lumipin_anchor_pending = True
    available = dialog_work_area(dialog)
    safe = available.adjusted(8, 8, -8, -8)
    layout = dialog.layout()
    # 尺寸由有界内容测量决定，避免 Qt 最小尺寸在动画开始前先把窗口撑大。
    layout.setSizeConstraint(QLayout.SetNoConstraint)
    layout.invalidate()
    minimum_size = layout.minimumSize()
    minimum = max(S(minimum_width), minimum_size.width())
    rooms = _source_side_rooms(anchor, safe) if anchored else ()
    preferred_side = None
    if rooms and getattr(dialog, "_lumipin_content_ready", False):
        current = dialog.geometry()
        preferred_side = next((index for index, room in enumerate(rooms)
                               if room.width() >= minimum and room.height() >= minimum_size.height()
                               and room.contains(current)), None)
    text = editor.toPlainText()
    # 只测量有界前缀，超长文本直接使用滚动高度，避免每次编辑扫描整篇文档。
    sample = text[:12000]
    metrics = editor.fontMetrics()
    longest = max((metrics.horizontalAdvance(line[:500]) for line in sample.splitlines()), default=0)
    width = max(minimum, min(S(640)+preview_width, longest+S(80)+preview_width))
    if preferred_side is not None:
        width = min(width, rooms[preferred_side].width())
    elif rooms:
        lateral_width = max(room.width() for room in rooms[:2])
        if lateral_width >= minimum:
            width = min(width, lateral_width)
    width = min(width, safe.width())
    document = QTextDocument()
    document.setDefaultFont(editor.font())
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    document.setDefaultTextOption(option)
    document.setPlainText(sample)
    document.setTextWidth(max(S(80), width-S(80)-preview_width))
    measure_rich_text = getattr(editor, 'content_height_for_width', None)
    if len(text) > len(sample):
        body_height = S(360)
    elif measure_rich_text is not None:
        body_height = int(measure_rich_text(max(S(80), width-S(80)-preview_width)))+S(18)
    else:
        body_height = int(document.size().height())+S(18)
    body_height = max(S(160 if preview_width else 62), min(S(360), body_height))
    # 用布局自身测量顶栏、按钮、折叠原文等高度，不依赖固定窗口高度。
    editor._content_height = body_height
    editor.updateGeometry()
    def invalidate_tree(current):
        for index in range(current.count()):
            item = current.itemAt(index)
            child = item.layout() or (item.widget().layout() if item.widget() else None)
            if child is not None:
                invalidate_tree(child)
        current.invalidate()
    invalidate_tree(layout)
    parent = editor.parentWidget()
    while parent is not None:
        if parent.layout() is not None:
            parent.layout().invalidate()
        parent.updateGeometry()
        if parent is dialog:
            break
        parent = parent.parentWidget()
    layout.invalidate()
    height = layout.totalSizeHint().height()
    if layout.hasHeightForWidth():
        height = max(height, layout.totalHeightForWidth(width))
    height_limit = safe.height()
    if preferred_side is not None:
        height_limit = rooms[preferred_side].height()
    elif rooms and not any(room.width() >= width for room in rooms[:2]):
        # 横向空间不足时，上方或下方仍可能放下顶栏和按钮。限制正文高度，长结果用滚动条。
        vertical_height = max(room.height() for room in rooms[2:])
        minimum_height = max(layout.minimumSize().height(), layout.minimumHeightForWidth(width))
        if vertical_height >= minimum_height:
            height_limit = vertical_height
    desired = QSize(width, min(height, height_limit))
    if (desired != dialog.size() or getattr(dialog, "_lumipin_anchor_pending", False)
            or not safe.contains(dialog.geometry())):
        fit_dialog_to_screen(dialog, desired, available,
                             animate=dialog.isVisible() and getattr(dialog, "_lumipin_content_ready", False),
                             preferred_side=preferred_side)
    dialog._lumipin_content_ready = True


def clamp_window_rect(rect, area):
    """保留可用的原尺寸和位置，并将溢出部分限制在给定工作区。"""
    width = max(1, min(rect.width(), area.width()))
    height = max(1, min(rect.height(), area.height()))
    x = max(area.left(), min(rect.x(), area.right() - width + 1))
    y = max(area.top(), min(rect.y(), area.bottom() - height + 1))
    return QRect(x, y, width, height)


def toolbar_positions(source, area, main_size, palette_size=None, *, align_right=True, requested=None):
    """把主栏和调色栏作为一个整体定位，优先放在选区外。"""
    from ui_theme import S

    gap = S(4)
    width = max(main_size.width(), palette_size.width()) if palette_size else main_size.width()
    height = main_size.height() + (gap + palette_size.height() if palette_size else 0)
    size = QSize(width, height)
    x = source.right() + 1 - width if align_right else source.left()
    if requested is not None:
        inset = width - main_size.width() if align_right else 0
        candidates = [requested - QPoint(inset, 0)]
    else:
        candidates = [QPoint(x, source.bottom() + gap + 1), QPoint(x, source.top() - height - gap),
                      QPoint(source.right() + gap + 1, source.bottom() + 1 - height),
                      QPoint(source.left() - width - gap, source.bottom() + 1 - height)]
    positions = [clamp_window_rect(QRect(point, size), area) for point in candidates]

    def overlap(rect):
        part = rect.intersected(source)
        return part.width() * part.height() if not part.isEmpty() else 0

    block = min(positions, key=overlap)
    main = QPoint(block.x() + (width - main_size.width() if align_right else 0), block.y())
    palette = (QPoint(block.x() + (width - palette_size.width() if align_right else 0),
                      block.y() + main_size.height() + gap) if palette_size else None)
    return main, palette


def fit_dialog_to_screen(dialog, preferred, available=None, animate=False, *, preferred_side=None):
    # 重新适配时停止尚未结束的入场位移动画，避免其回调把窗口移回旧位置。
    animation = getattr(dialog, "_lumipin_enter_anim", None)
    if animation is not None and (not animate or animation.animationCount() > 1):
        animation.stop()
        dialog.setWindowOpacity(1.0)
    if available is None:
        available = dialog_work_area(dialog)
    safe = available.adjusted(8, 8, -8, -8)
    dialog.setMinimumSize(0, 0)
    dialog.setMaximumSize(QSize(safe.width(), safe.height()))
    target = clamp_window_rect(QRect(dialog.pos(), preferred), safe)
    if getattr(dialog, "_lumipin_anchor_pending", False):
        target.moveTopLeft(beside_source(dialog._lumipin_source_rect, target.size(), safe, preferred_side))
        dialog._lumipin_anchor_pending = False
    resize_animation = getattr(dialog, "_lumipin_resize_anim", None)
    if resize_animation is not None:
        if animate and resize_animation.state() == resize_animation.Running and resize_animation.endValue() == target:
            return safe
        resize_animation.stop()
    if animate and dialog.geometry() != target:
        if resize_animation is None:
            resize_animation = QPropertyAnimation(dialog, b"geometry", dialog)
            resize_animation.setDuration(100)
            resize_animation.setEasingCurve(QEasingCurve.OutCubic)
            dialog._lumipin_resize_anim = resize_animation
        resize_animation.setStartValue(QRect(dialog.geometry()))
        resize_animation.setEndValue(target)
        resize_animation.start()
    else:
        dialog.setGeometry(target)
    return safe
