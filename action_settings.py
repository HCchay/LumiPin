"""快捷动作触发设置；存储稳定动作 ID，布局变化不会改变动作含义。"""
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QFormLayout, QLabel, QLineEdit, QCheckBox, QSpinBox
from pro_features import RecorderVectorComboBox, VectorCardFrame
from ui_theme import S, FS, is_dark_mode
from action_context import parse_shortcut
from action_registry import DEFAULT_ACTION_SETTINGS


def action_settings(config):
    return dict(DEFAULT_ACTION_SETTINGS, **config.get("Actions", {}))


class ActionSettingsPage(QWidget):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.original = action_settings(config)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        title = QLabel("快捷动作", self)
        title.setObjectName("pageHeaderTitle")
        root.addWidget(title)
        detail = QLabel("侧键按下立即弹出；换位置再按可直接重定位，原地再按收起。\n按住右键移动也可唤出。动作会交给唤出前的窗口。", self)
        detail.setObjectName("pageHeaderDesc")
        detail.setWordWrap(True)
        root.addWidget(detail)
        card = VectorCardFrame(self)
        form = QFormLayout(card)
        form.setContentsMargins(S(16), S(14), S(16), S(14))
        form.setVerticalSpacing(S(16))
        self.hotkey = QLineEdit(self.original["hotkey"], card)
        form.addRow("备用快捷键", self.hotkey)
        self.mouse = RecorderVectorComboBox(card)
        for title, value in (("侧键 X1（通常为后退）", "x1"), ("侧键 X2（通常为前进）", "x2"),
                             ("鼠标中键", "middle"), ("关闭按键唤出", "none")):
            self.mouse.addItem(title, value)
        self.mouse.setCurrentIndex(max(0, self.mouse.findData(self.original["mouse_button"])))
        form.addRow("按下立即弹出", self.mouse)
        self.drag = QCheckBox("按住右键移动时弹出", card)
        self.drag.setChecked(self.original["right_drag"])
        form.addRow("拖动唤出", self.drag)
        self.distance = QSpinBox(card)
        self.distance.setRange(8, 160)
        self.distance.setValue(self.original["drag_distance"])
        self.distance.setSuffix(" 像素")
        form.addRow("触发距离", self.distance)
        self.release = QCheckBox("移到动作上松开触发键即执行", card)
        self.release.setChecked(self.original["release_to_run"])
        form.addRow("单次按住操作", self.release)
        self.exclude = QLineEdit(", ".join(self.original["drag_exclude"]), card)
        form.addRow("右键拖动避让", self.exclude)
        for row in range(form.rowCount()):
            label = form.itemAt(row, QFormLayout.LabelRole)
            if label and label.widget():
                label.widget().setObjectName("fieldLbl")
        root.addWidget(card)
        note = QLabel("避让按进程名匹配，以逗号分隔；侧键仍可使用。\n"
                      "普通右键点击保留。侧键需在鼠标驱动中映射为原始前进/后退键。\n"
                      "轮盘每圈 8 项；右键动作可收藏或调整顺序，右键中心可打开设置。", self)
        note.setObjectName("pageHeaderDesc")
        note.setWordWrap(True)
        root.addWidget(note)
        root.addStretch()
        self.refresh_theme()

    def refresh_theme(self):
        fg, bg, border = ("#f5f5f7", "#2c2c2e", "#48484e") if is_dark_mode() else ("#1d1d1f", "#ffffff", "#d8dbe2")
        self.setStyleSheet(f'''
            QLineEdit, QSpinBox {{color:{fg}; background:{bg}; border:1px solid {border};
                border-radius:{S(7)}px; padding:{S(5)}px {S(8)}px;
                min-height:{S(24)}px; font-family:"Microsoft YaHei UI"; font-size:{FS(12)}px;}}
            QLineEdit:focus, QSpinBox:focus {{border-color:#0071e3;}}
            QCheckBox {{color:{fg}; font-family:"Microsoft YaHei UI"; font-size:{FS(12)}px; spacing:{S(6)}px;}}
            QCheckBox::indicator {{width:{S(15)}px; height:{S(15)}px;}}
        ''')

    def value(self):
        hotkey = self.hotkey.text().strip()
        if hotkey:
            keys = parse_shortcut(hotkey)
            if len(keys) < 2 and not hotkey.upper().startswith("F"):
                raise ValueError("动作台快捷键请使用组合键或功能键")
        exclude = [p.strip().casefold() for p in self.exclude.text().replace("，", ",").split(",") if p.strip()]
        if any("/" in p or "\\" in p or not p.endswith(".exe") for p in exclude):
            raise ValueError("避让列表请填写进程名，例如 unity.exe, photoshop.exe")
        return dict(self.original, hotkey=hotkey, mouse_button=self.mouse.currentData(),
                    right_drag=self.drag.isChecked(), drag_distance=self.distance.value(),
                    release_to_run=self.release.isChecked(), drag_exclude=list(dict.fromkeys(exclude)))
