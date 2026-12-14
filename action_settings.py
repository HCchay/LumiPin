"""快捷动作触发设置；存储稳定动作 ID，布局变化不会改变动作含义。"""
import hashlib
import os
from pathlib import Path
import tempfile
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImageReader, QPixmap
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit, QCheckBox, QSpinBox, QFileDialog, QMessageBox
import re
from pro_features import RecorderVectorComboBox, RecorderVectorButton, VectorCardFrame, VectorLineEdit, VectorSpinBox
from ui_theme import S, FS, is_dark_mode
from action_context import parse_shortcut
from action_registry import DEFAULT_ACTION_SETTINGS, GLASS_STYLES


def action_settings(config):
    settings = dict(DEFAULT_ACTION_SETTINGS, **config.get("Actions", {}))
    # 替换动作时沿用用户的收藏和排列位置。
    for key in ("order", "favorites"):
        settings[key] = list(dict.fromkeys("translate.capture" if item == "translate.clipboard" else item
                                           for item in settings[key]))
    # 兼容此前固定文件的个人背景；新安装没有个人图片，默认使用纯色。
    if settings["background_mode"] is None:
        base = getattr(config, "base_dir", None)
        legacy = Path(base) / "Assets" / "action-wheel-background.png" if base else None
        settings["background_mode"] = "image" if legacy and legacy.is_file() else "solid"
        if settings["background_mode"] == "image":
            settings["background_image"] = "Assets/action-wheel-background.png"
    # 配置被手动改坏时回到默认外观。
    if settings["background_mode"] not in ("solid", "image", "glass"):
        settings["background_mode"] = "solid"
    if settings["glass_style"] not in tuple(key for key, _ in GLASS_STYLES):
        settings["glass_style"] = DEFAULT_ACTION_SETTINGS["glass_style"]
    try:
        settings["background_opacity"] = max(0, min(100, int(settings["background_opacity"])))
    except (TypeError, ValueError, OverflowError):
        settings["background_opacity"] = DEFAULT_ACTION_SETTINGS["background_opacity"]
    return settings


def background_path(config, settings):
    if settings.get("background_mode") != "image" or not settings.get("background_image"):
        return None
    path = Path(settings["background_image"])
    if path.is_absolute():
        return path
    base = getattr(config, "base_dir", None)
    return Path(base) / path if base else None


class ActionSettingsPage(QWidget):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.original = action_settings(config)
        self._image_path = background_path(config, dict(self.original, background_mode="image"))
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        title = QLabel("快捷动作", self)
        title.setObjectName("pageHeaderTitle")
        root.addWidget(title)
        detail = QLabel("侧键按下立即弹出；换位置再按可直接重定位，原地再按收起。\n按住右键移动也可唤出。动作会交给唤出前的窗口。", self)
        detail.setObjectName("pageHeaderDesc")
        detail.setWordWrap(True)
        root.addWidget(detail)
        appearance = VectorCardFrame(self)
        look = self._look = QFormLayout(appearance)
        look.setContentsMargins(S(16), S(14), S(16), S(14))
        look.setVerticalSpacing(S(12))
        self.background_mode = RecorderVectorComboBox(appearance)
        self.background_mode.addItem("纯色（默认）", "solid")
        self.background_mode.addItem("个人图片", "image")
        self.background_mode.addItem("玻璃材质", "glass")
        self.background_mode.setCurrentIndex(max(0, self.background_mode.findData(self.original["background_mode"])))
        look.addRow("轮盘背景", self.background_mode)
        self.glass_style = RecorderVectorComboBox(appearance)
        for key, title in GLASS_STYLES:
            self.glass_style.addItem(title, key)
        self.glass_style.setCurrentIndex(max(0, self.glass_style.findData(self.original["glass_style"])))
        self.glass_style.setToolTip("液态玻璃：边缘折射明显，带很淡的彩边\n折中：折射较轻，模糊更多\n经典毛玻璃：只模糊、不折射")
        look.addRow("玻璃风格", self.glass_style)
        self.glass_note = QLabel("弹出时截取背后的画面生成，打开期间不随背景变化；系统「透明效果」关闭时自动改用纯色。", appearance)
        self.glass_note.setWordWrap(True)
        self.glass_note.setObjectName("pageHeaderDesc")
        look.addRow(self.glass_note)
        image_row = QHBoxLayout()
        self.background_preview = QLabel(appearance)
        self.background_preview.setFixedSize(S(62), S(62))
        self.background_preview.setAlignment(Qt.AlignCenter)
        image_row.addWidget(self.background_preview)
        self.background_name = QLabel(appearance)
        self.background_name.setWordWrap(True)
        self.background_name.setMinimumWidth(0)
        image_row.addWidget(self.background_name, 1)
        self.choose_background = RecorderVectorButton("选择图片…", appearance)
        self.choose_background.clicked.connect(self._choose_background)
        image_row.addWidget(self.choose_background)
        look.addRow("本地图片", image_row)
        self.background_gaps = QCheckBox("保留块与块之间的透明间隔", appearance)
        self.background_gaps.setChecked(bool(self.original["background_gaps"]))
        look.addRow("图片显示", self.background_gaps)
        self.background_opacity = VectorSpinBox(appearance)
        self.background_opacity.setRange(0, 100)
        self.background_opacity.setSuffix(" %")
        self.background_opacity.setSingleStep(5)
        self.background_opacity.setValue(self.original["background_opacity"])
        self.background_opacity.setToolTip("数值越低，图片越透明；文字和图标保持清晰。")
        look.addRow("图片不透明度", self.background_opacity)
        local_note = QLabel("仅保存到本机；保存后立即生效。切换纯色可恢复默认外观。", appearance)
        local_note.setWordWrap(True)
        local_note.setObjectName("pageHeaderDesc")
        look.addRow(local_note)
        for row in range(look.rowCount()):
            label = look.itemAt(row, QFormLayout.LabelRole)
            if label and label.widget():
                label.widget().setObjectName("fieldLbl")
        root.addWidget(appearance)
        self.background_mode.currentIndexChanged.connect(self._update_background_preview)
        self._update_background_preview()
        card = VectorCardFrame(self)
        form = self._triggers = QFormLayout(card)
        form.setContentsMargins(S(16), S(14), S(16), S(14))
        form.setVerticalSpacing(S(16))
        self.hotkey = VectorLineEdit(self.original["hotkey"], card)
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
        self.distance = VectorSpinBox(card)
        self.distance.setRange(8, 160)
        self.distance.setValue(self.original["drag_distance"])
        self.distance.setSuffix(" 像素")
        form.addRow("触发距离", self.distance)
        self.release = QCheckBox("移到动作上松开触发键即执行", card)
        self.release.setChecked(self.original["release_to_run"])
        form.addRow("单次按住操作", self.release)
        self.exclude = VectorLineEdit(", ".join(self.original["drag_exclude"]), card)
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

    def set_compact_layout(self, compact):
        policy = QFormLayout.WrapLongRows if compact else QFormLayout.DontWrapRows
        for form in (self._look, self._triggers):
            form.setRowWrapPolicy(policy)

    @staticmethod
    def _validate_image(path):
        if not path or not path.is_file():
            raise ValueError("请选择一张本地背景图片")
        reader = QImageReader(str(path))
        size = reader.size()
        if not reader.canRead() or size.width() <= 0 or size.height() <= 0:
            raise ValueError("无法读取这张图片，请选择 PNG、JPG、BMP 或 WebP")
        if size.width()*size.height() > 40_000_000 or path.stat().st_size > 40*1024*1024:
            raise ValueError("图片较大，请选择 4000 万像素、40 MB 以内的图片")

    def _choose_background(self):
        name, _ = QFileDialog.getOpenFileName(self, "选择轮盘背景", str(self._image_path.parent) if self._image_path else "",
                                             "图片 (*.png *.jpg *.jpeg *.bmp *.webp)")
        if not name:
            return
        path = Path(name)
        try:
            self._validate_image(path)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "图片未更换", str(exc))
            return
        self._image_path = path
        self.background_mode.setCurrentIndex(self.background_mode.findData("image"))
        self._update_background_preview()

    def _set_row_visible(self, field, visible):
        # Qt5 的 QFormLayout 没有 setRowVisible：标签和输入控件分别设置。
        label = self._look.labelForField(field)
        if label is not None:
            label.setVisible(visible)
        field.setVisible(visible)

    def _update_background_preview(self):
        mode = self.background_mode.currentData()
        enabled = mode == "image"
        self.background_gaps.setEnabled(enabled)
        self.background_opacity.setEnabled(enabled)
        # 只显示当前背景模式用得到的行：图片的间隔与不透明度、玻璃的风格与说明。
        self._set_row_visible(self.background_gaps, enabled)
        self._set_row_visible(self.background_opacity, enabled)
        self._set_row_visible(self.glass_style, mode == "glass")
        self.glass_note.setVisible(mode == "glass")
        pixmap = QPixmap(str(self._image_path)) if self._image_path else QPixmap()
        if pixmap.isNull():
            self.background_preview.clear()
        else:
            self.background_preview.setPixmap(pixmap.scaled(S(62), S(62), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.background_preview.setVisible(enabled)
        self.background_name.setText(("已选择图片" if self._image_path else "尚未选择图片") if enabled
                                     else "使用玻璃材质" if mode == "glass" else "使用主题纯色")
        self.background_name.setToolTip(str(self._image_path) if self._image_path else "")

    def persist_background(self, values):
        """全部设置校验通过后再导入；取消设置不会替换当前图片。"""
        if values["background_mode"] != "image":
            return dict(values, background_image=self.original["background_image"])
        source = Path(values["background_image"])
        temporary = None
        try:
            self._validate_image(source)
            data = source.read_bytes()
            folder = Path(self.config.base_dir) / "Assets"
            folder.mkdir(parents=True, exist_ok=True)
            name = "wheel-" + hashlib.sha256(data).hexdigest()[:20] + source.suffix.lower()
            destination = folder / name
            if not destination.exists():
                with tempfile.NamedTemporaryFile(dir=folder, prefix="wheel-", suffix=".tmp", delete=False) as stream:
                    temporary = stream.name
                    stream.write(data)
                os.replace(temporary, destination)
            return dict(values, background_image="Assets/" + name)
        except OSError as exc:
            raise ValueError("背景图片未保存，请检查文件是否可读、用户目录是否可写") from exc
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def refresh_theme(self):
        fg, bg, border = ("#f5f5f7", "#2c2c2e", "#48484e") if is_dark_mode() else ("#1d1d1f", "#ffffff", "#d8dbe2")
        # 输入框与数字框由 VectorLineEdit / VectorSpinBox 纯矢量自绘，不再用 QSS 圆角。
        self.setStyleSheet(f'''
            QCheckBox {{color:{fg}; font-family:"Microsoft YaHei UI"; font-size:{FS(12)}px; spacing:{S(6)}px;}}
            QCheckBox::indicator {{width:{S(15)}px; height:{S(15)}px;}}
        ''')

    def value(self):
        hotkey = self.hotkey.text().strip()
        if hotkey:
            keys = parse_shortcut(hotkey)
            # 单键只允许 F1~F24，避免单个字母“F”被注册成全局热键。
            if len(keys) < 2 and not re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", hotkey.upper()):
                raise ValueError("动作台快捷键请使用组合键或功能键")
        exclude = [p.strip().casefold() for p in self.exclude.text().replace("，", ",").split(",") if p.strip()]
        if any("/" in p or "\\" in p or not p.endswith(".exe") for p in exclude):
            raise ValueError("避让列表请填写进程名，例如 unity.exe, photoshop.exe")
        if self.background_mode.currentData() == "image":
            try:
                self._validate_image(self._image_path)
            except OSError as exc:
                raise ValueError("无法读取背景图片，请重新选择") from exc
        return dict(self.original, background_mode=self.background_mode.currentData(),
                    background_image=str(self._image_path) if self._image_path else "",
                    background_opacity=self.background_opacity.value(),
                    background_gaps=self.background_gaps.isChecked(), glass_style=self.glass_style.currentData(),
                    hotkey=hotkey, mouse_button=self.mouse.currentData(),
                    right_drag=self.drag.isChecked(), drag_distance=self.distance.value(),
                    release_to_run=self.release.isChecked(), drag_exclude=list(dict.fromkeys(exclude)))
