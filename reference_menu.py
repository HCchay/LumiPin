"""参考画布和标注工具共用的菜单快捷键。"""
from PyQt5.QtGui import QKeySequence

from actions_bar import MacVectorMenu


TOOL_KEYS = {
    'select': 'V', 'rect': '1', 'ellipse': '2', 'highlight': '3', 'pencil': '4',
    'marker': '5', 'arrow': '6', 'text': '8', 'serial': '9', 'eraser': 'E',
}
KEY_ALIASES = {
    '+': ('+', 'Shift++', 'Shift+=', 'Num++'),
    '−': ('-', 'Num+-'),
    'Ctrl+Y': ('Ctrl+Y', 'Ctrl+Shift+Z'),
}


class ReferenceMenu(MacVectorMenu):
    """弹出期间只响应本菜单树中标出的快捷键，复用点击时的选区和文档校验。"""

    def _action_for_key(self, key):
        for action in self.actions():
            if not action.isVisible() or not action.isEnabled():
                continue
            submenu = action.menu()
            if isinstance(submenu, ReferenceMenu):
                match = submenu._action_for_key(key)
                if match is not None:
                    return match
            # 矢量菜单用制表符后面的文字显示键帽，不注册额外的窗口级快捷键。
            hint = action.text().partition('\t')[2]
            if hint and any(key == QKeySequence(seq) for seq in KEY_ALIASES.get(hint, (hint,))):
                return action
        return None

    def keyPressEvent(self, event):
        root = self
        while isinstance(root.parentWidget(), ReferenceMenu):
            root = root.parentWidget()
        action = root._action_for_key(QKeySequence(event.key() | int(event.modifiers())))
        if action is None:
            super().keyPressEvent(event)
            return
        event.accept()
        if not event.isAutoRepeat():
            root.close()
            action.trigger()
