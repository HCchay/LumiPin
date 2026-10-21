# -*- coding: utf-8 -*-
"""将浮动面板限制在当前显示器工作区，内容溢出交给滚动区域处理。"""
from PyQt5.QtCore import QRect, QSize
from PyQt5.QtGui import QCursor, QGuiApplication


def set_dialog_anchor(dialog, global_rect):
    """在显示前保存来源区域；不依赖鼠标后续移动，也不覆盖用户后续拖动。"""
    if global_rect is not None and not global_rect.isEmpty():
        dialog._lumipin_source_rect = QRect(global_rect)
        dialog._lumipin_anchor_pending = True


def fit_dialog_to_screen(dialog, preferred, available=None):
    # 重新适配时停止尚未结束的入场位移动画，避免其回调把窗口移回旧位置。
    animation = getattr(dialog, "_lumipin_enter_anim", None)
    if animation is not None:
        animation.stop()
        dialog.setWindowOpacity(1.0)
    if available is None:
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
        screen = screen or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()
    safe = available.adjusted(8, 8, -8, -8)
    width = max(1, min(preferred.width(), safe.width()))
    height = max(1, min(preferred.height(), safe.height()))
    dialog.setMinimumSize(0, 0)
    dialog.setMaximumSize(QSize(safe.width(), safe.height()))
    dialog.resize(width, height)
    if getattr(dialog, "_lumipin_anchor_pending", False):
        rect = QRect(dialog.rect())
        rect.moveCenter(dialog._lumipin_source_rect.center())
        dialog.move(rect.topLeft())
        dialog._lumipin_anchor_pending = False
    dialog.move(max(safe.left(), min(dialog.x(), safe.right() - dialog.width() + 1)),
                max(safe.top(), min(dialog.y(), safe.bottom() - dialog.height() + 1)))
    return safe
