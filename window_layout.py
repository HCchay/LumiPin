# -*- coding: utf-8 -*-
"""将浮动面板限制在当前显示器工作区，内容溢出交给滚动区域处理。"""
from PyQt5.QtCore import QSize
from PyQt5.QtGui import QCursor, QGuiApplication


def fit_dialog_to_screen(dialog, preferred, available=None):
    # 重新适配时停止尚未结束的入场位移动画，避免其回调把窗口移回旧位置。
    animation = getattr(dialog, "_lumipin_enter_anim", None)
    if animation is not None:
        animation.stop()
        dialog.setWindowOpacity(1.0)
    if available is None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or dialog.screen() or QGuiApplication.primaryScreen()
        available = screen.availableGeometry()
    safe = available.adjusted(8, 8, -8, -8)
    width = max(1, min(preferred.width(), safe.width()))
    height = max(1, min(preferred.height(), safe.height()))
    dialog.setMinimumSize(0, 0)
    dialog.setMaximumSize(QSize(safe.width(), safe.height()))
    dialog.resize(width, height)
    dialog.move(max(safe.left(), min(dialog.x(), safe.right() - dialog.width() + 1)),
                max(safe.top(), min(dialog.y(), safe.bottom() - dialog.height() + 1)))
    return safe
