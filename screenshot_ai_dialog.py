"""截图旁的轻量问答窗口；提问才上传，关闭即取消，聊天仅保留在当前窗口。"""
import copy
from dataclasses import dataclass, replace
from PyQt5.QtCore import Qt, QElapsedTimer, QSize, QTimer, QSignalBlocker, pyqtSignal
from PyQt5.QtGui import QInputMethodEvent, QPixmap, QTextCursor
from PyQt5.QtWidgets import (QApplication, QVBoxLayout, QHBoxLayout, QLabel, QSizePolicy,
                             QCheckBox, QComboBox, QLayout, QLineEdit, QPlainTextEdit)

from background_tasks import LatestTask
from pro_features import HudTitleLabel, ProHudDialog, RecorderVectorButton, RecorderVectorComboBox
from ui_theme import S
import window_layout
from ai_markdown_view import AIAnswerView, AITurnDetails
from screenshot_ai import (AIPhase, DEFAULT_MODEL, MODEL_CHOICES, MAX_TURNS, MAX_QUESTION, load_settings,
                           encode_image, encode_references, validate_source_text,
                           MAX_REFERENCE_IMAGES, build_payload, uses_reasoning_options, ScreenshotAIRequest)

PRESET_MODELS = {model for model, _ in MODEL_CHOICES}
PREVIEW_INTERVAL_MS = 90
MAX_PREVIEW_INTERVAL_MS = 450


@dataclass(frozen=True)
class _Preferences:
    """每个窗口保留自己的选择，密钥始终由共用配置提供。"""
    model: str
    summary: bool

    @classmethod
    def read(cls, config):
        cfg = load_settings(config)
        return cls(cfg.model, cfg.reasoning_summary)

    def save_changes(self, config, before, *, key=None):
        # 只写用户改动的字段，避免旧窗口连带覆盖其他窗口最近选择的默认值。
        if self == before and key is None:
            return True
        previous = copy.deepcopy(config.data.get("ScreenshotAI"))
        if self.model != before.model:
            for model in (load_settings(config).model, self.model):
                if model not in PRESET_MODELS:
                    config.set("ScreenshotAI.LastCustomModel", model, auto_save=False)
            config.set("ScreenshotAI.Model", self.model, auto_save=False)
        if self.summary != before.summary:
            config.set("ScreenshotAI.ReasoningSummary", self.summary, auto_save=False)
        if key is not None:
            config.set("ScreenshotAI.ApiKey", key, auto_save=False)
        if config.save():
            return True
        if previous is None:
            config.data.pop("ScreenshotAI", None)
        else:
            config.data["ScreenshotAI"] = previous
        return False


class QuestionEdit(QPlainTextEdit):
    submitted = pyqtSignal()
    compositionChanged = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self._composing = False
        self.textChanged.connect(self._sync_composition)

    def is_composing(self):
        # 中文输入法尚未上屏的拼音只在当前段落的预编辑区，不计入文档长度。
        return bool(self.textCursor().block().layout().preeditAreaText())

    def has_draft(self):
        return not self.document().isEmpty() or self.is_composing()

    def _sync_composition(self):
        composing = self.is_composing()
        if composing != self._composing:
            self._composing = composing
            self.compositionChanged.emit()

    def inputMethodEvent(self, event):
        super().inputMethodEvent(event)
        self._sync_composition()

    def cancel_composition(self):
        if self.hasFocus():
            QApplication.inputMethod().reset()
        if self.is_composing():
            self.inputMethodEvent(QInputMethodEvent())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() & Qt.ControlModifier:
            if not event.isAutoRepeat() and not self.is_composing():
                self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _AnswerStatus(HudTitleLabel):
    """短屏只占一行，悬停时仍能读到完整提示。"""
    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, event):
        if self.wordWrap():
            QLabel.paintEvent(self, event)
        else:
            super().paintEvent(event)


class _FooterButton(RecorderVectorButton):
    """窄屏先省略装饰图标、收紧两侧留白，保留复制范围和重试含义。"""
    _narrow = False

    def set_narrow(self, narrow):
        if self._narrow != narrow:
            self._narrow = narrow
            self.updateGeometry()
            self.update()

    def _resolve_icon_and_label(self):
        icon, label = super()._resolve_icon_and_label()
        return ("" if self._narrow else icon), label

    def sizeHint(self):
        hint = super().sizeHint()
        if self._narrow:
            hint.setWidth(hint.width() - S(16))
        return hint


class _ModelChoice(RecorderVectorComboBox):
    def wheelEvent(self, event):
        # 滚动预览和快捷提问时，不根据指针经过的位置切换模型。
        event.ignore()


class ScreenshotAISettingsDialog(ProHudDialog):
    def __init__(self, config, parent=None, *, focus_model=False, preferences=None):
        super().__init__(parent)
        self.config = config
        self.preferences = preferences or _Preferences.read(config)
        self._focus_model = focus_model
        self.setWindowTitle("AI 问答 · 设置")
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SetNoConstraint)
        pad = self._shadow_pad + S(16)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(S(10))
        layout.addLayout(self.build_hud_header("settings", "#8866DD", "OpenAI 设置"))
        self.form_scroll = window_layout.FormScrollArea(self)
        layout.addWidget(self.form_scroll, 1)
        form = self.form_scroll.widget().layout()
        label = QLabel("密钥由所有问答窗口共用。修改模型或摘要偏好会应用到当前窗口和之后打开的新窗口。", self)
        label.setWordWrap(True)
        form.addWidget(label)
        form.addWidget(QLabel("API Key（保存在本机 LumiPin 配置中）", self))
        self._original_key = str(config.get("ScreenshotAI.ApiKey", "") or "")
        self.key = QLineEdit(self._original_key, self)
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("留空复用 OpenAI 翻译密钥或 OPENAI_API_KEY")
        form.addWidget(self.key)
        form.addWidget(QLabel("模型 ID（可填写自定义模型）", self))
        self.model = QLineEdit(self.preferences.model, self)
        self.model.setPlaceholderText(DEFAULT_MODEL)
        form.addWidget(self.model)
        self.summary = QCheckBox("默认显示模型提供的推理摘要", self)
        self.summary.setChecked(self.preferences.summary)
        self.summary.setToolTip("摘要可用性取决于模型和 OpenAI 项目权限")
        form.addWidget(self.summary)
        self.status = QLabel("接口：https://api.openai.com/v1", self)
        self.status.setWordWrap(True)
        form.addWidget(self.status)
        save = RecorderVectorButton("保存", self, primary=True, icon_name="save")
        save.clicked.connect(self._save)
        layout.addWidget(save)
        self.resize(S(470), S(350))
        if self._focus_model:
            self.model.setFocus()
            self.model.selectAll()

    def showEvent(self, event):
        super().showEvent(event)
        preferred = QSize(S(470), max(S(350), self.layout().sizeHint().height()))
        window_layout.fit_dialog_to_screen(self, preferred)
        if self._focus_model:
            self.form_scroll.reveal(self.model)

    def _show_error(self, text):
        self.status.setText(text)
        self.form_scroll.widget().layout().activate()
        self.form_scroll.reveal(self.status)

    def _save(self):
        key = self.key.text().strip()
        if any(char.isspace() for char in key) or not key.isascii():
            self._show_error("密钥中有空白或非英文字符，请检查粘贴内容。")
            return
        model = self.model.text().strip() or DEFAULT_MODEL
        if len(model) > 128 or any(char.isspace() for char in model):
            self._show_error("模型名称不应含空格，且不能超过 128 个字符。")
            return
        updated = _Preferences(model, self.summary.isChecked())
        if not updated.save_changes(self.config, self.preferences, key=key if key != self._original_key else None):
            self._show_error("配置保存失败，请检查配置目录权限后重试。")
            return
        self.preferences = updated
        self._original_key = key
        self.accept()


class ScreenshotAIDialog(ProHudDialog):
    TEXT_PRESETS = (
        ("解释内容", "请解释这段原文的含义；如果是报错，说明可能原因与最短排查步骤。"),
        ("提取要点", "请简洁提炼这段原文的重点、待办及仍需确认的信息，不添加原文没有的事实。"),
        ("翻译", "请将这段原文翻译为简体中文；如果原文是中文则翻译为英文。保留代码、资源名和专有名词。"),
    )
    REFERENCE_PRESETS = (
        ("对比设计", "请按图的编号对比这些参考图的布局、配色、视觉层级和可读性，指出各自优点与适用场景。"),
        ("提炼配色", "请按图的编号比较主色、辅助色、强调色和明暗关系，说明它们如何引导注意力。颜色值只能作为估计。"),
        ("借鉴建议", "这些是游戏 UI 参考图。请提炼可以借鉴的共同设计规律，并给出具体的组合与改进建议，注明对应图的编号。"),
    )
    PRESETS = (
        ("解释报错", "请解释截图中的报错，指出可能原因，并给出最短的排查或解决步骤。"),
        ("解释组件功能", "请按组件解释截图中的功能，优先说明已展开的组件。保留组件和字段的原名，用简体中文说明各组件的用途、可见的关键字段和当前设置的影响。看不清的内容请明确说明。"),
    )

    def __init__(self, image, config, parent=None, *, source_text="", reference_images=()):
        source_text = validate_source_text(source_text) if source_text else ""
        if reference_images and not 2 <= len(reference_images) <= MAX_REFERENCE_IMAGES:
            raise ValueError("请选中 2～6 张参考图进行对比。")
        if source_text and reference_images:
            raise ValueError("文字与参考图请分别提问。")
        super().__init__(parent)
        self.mode = "text" if source_text else ("references" if reference_images else "screenshot")
        title = {"text": "选中文字问 AI", "references": "参考图对比分析", "screenshot": "截图问 AI"}[self.mode]
        self.setWindowTitle(title)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.config = config
        self.image = image.copy()
        self.source_text = source_text
        self.reference_images = tuple(reference_images)
        self.image_url = ""
        self.turns = []
        self.turn_details = []
        self.pending = ""
        self.pending_model = ""
        self._preparing_settings = None
        self._retry_question = ""
        self._interrupted = False
        self.live_answer = ""
        self.live_summary = ""
        self.phases = []
        self.summary_requested = False
        self._skip_summary_for_models = set()
        self.busy = False
        self._closed = False
        self.elapsed = QElapsedTimer()
        self.progress_timer = QTimer(self)
        self.progress_timer.setInterval(1000)
        self.progress_timer.timeout.connect(self._update_elapsed)
        self.preview_timer = QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.setInterval(PREVIEW_INTERVAL_MS)
        self.preview_timer.timeout.connect(self._render_preview)
        self.task = LatestTask(self, "ScreenshotAIImage")
        self.request = ScreenshotAIRequest(self)
        self.task.succeeded.connect(self._encoded)
        self.task.failed.connect(self._failed)
        self.request.succeeded.connect(self._answered)
        self.request.failed.connect(self._failed)
        self.request.phase_changed.connect(self._show_phase)
        self.request.answer_delta.connect(self._append_answer)
        self.request.summary_changed.connect(self._update_summary)
        self.request.summary_unavailable.connect(self._summary_unavailable)

        layout = QVBoxLayout(self)
        settings = RecorderVectorButton("设置", self, icon_name="settings")
        settings.clicked.connect(self.configure)
        self.settings_button = settings
        layout.addLayout(self.build_hud_header("ask_ai", "#8866DD", title, right_widgets=[settings]))
        self.tools_scroll = window_layout.FormScrollArea(self)
        self.tools_scroll.setMinimumHeight(S(36))
        layout.addWidget(self.tools_scroll)
        tools = self.tools_scroll.widget().layout()
        options_row = QHBoxLayout()
        model_label = QLabel("模型", self)
        self.model_choice = _ModelChoice(self)
        self.model_choice.setAccessibleName("AI 模型")
        self.model_choice.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.model_choice.setMinimumWidth(S(115))
        model_label.setBuddy(self.model_choice)
        options_row.addWidget(model_label)
        options_row.addWidget(self.model_choice, 1)
        self.summary_choice = QCheckBox("显示推理摘要", self)
        options_row.addWidget(self.summary_choice)
        tools.addLayout(options_row)
        preview_row = QHBoxLayout()
        preview = QLabel(self)
        if not image.isNull():
            preview.setPixmap(QPixmap.fromImage(image).scaled(S(160 if reference_images else 112), S(76), Qt.KeepAspectRatio, Qt.SmoothTransformation))
            preview.setToolTip(f"本次截图：{image.width()} × {image.height()} 像素" if not reference_images else "所选参考图预览")
            preview_row.addWidget(preview)
        description = "输入问题，或选择下方快捷提问。\n发送后将这张截图与问题交给 OpenAI。"
        if source_text:
            description = f"已读取选中文字 · {len(source_text)} 字\n发送后将下方原文与问题交给 OpenAI。"
        elif reference_images:
            description = f"已选 {len(reference_images)} 张 · 按画布位置编号\n发送后仅分析这些图片，可按编号追问。"
        info = QLabel(description, self)
        info.setWordWrap(True)
        preview_row.addWidget(info, 1)
        tools.addLayout(preview_row)
        self.source_preview = QPlainTextEdit(self)
        self.source_preview.setReadOnly(True)
        self.source_preview.setFixedHeight(S(90))
        self.source_preview.setPlainText(source_text or "\n".join(
            f"图 {i+1}：{name}" for i, (name, _) in enumerate(self.reference_images)))
        self.source_preview.setVisible(bool(source_text or reference_images))
        tools.addWidget(self.source_preview)
        presets = QHBoxLayout()
        self.preset_buttons = []
        preset_items = self.TEXT_PRESETS if source_text else (self.REFERENCE_PRESETS if reference_images else self.PRESETS)
        for title, question in preset_items:
            button = RecorderVectorButton(title, self)
            button.clicked.connect(lambda checked=False, text=question: self.ask(text))
            presets.addWidget(button)
            self.preset_buttons.append(button)
        tools.addLayout(presets)
        self.status = _AnswerStatus("", self)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        status_row = QHBoxLayout()
        status_row.addWidget(self.status, 1)
        self.elapsed_label = QLabel(self)
        self.elapsed_label.hide()
        status_row.addWidget(self.elapsed_label)
        layout.addLayout(status_row)
        self.answer = AIAnswerView(self)
        self.answer.setReadOnly(True)
        self.answer.setPlaceholderText("回答会显示在这里，可继续追问本次内容。")
        self.answer.setMinimumHeight(S(62))
        layout.addWidget(self.answer, 1)
        self.question = QuestionEdit(self)
        self.question.setFixedHeight(S(64))
        layout.addWidget(self.question)
        footer = QHBoxLayout()
        self.copy_button = _FooterButton("复制回答", self, icon_name="window_restore")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_answer)
        self.answer.copyAvailable.connect(self._sync_copy_button)
        footer.addWidget(self.copy_button)
        footer.addStretch(1)
        self.stop_button = _FooterButton("停止", self)
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.setEnabled(False)
        footer.addWidget(self.stop_button)
        self.retry_without_summary = _FooterButton("跳过摘要重试", self)
        self.retry_without_summary.clicked.connect(self._retry_without_summary)
        self.retry_without_summary.hide()
        footer.addWidget(self.retry_without_summary)
        self.retry_button = _FooterButton("重试原问题", self)
        self.retry_button.clicked.connect(self._retry_original)
        self.retry_button.hide()
        footer.addWidget(self.retry_button)
        self.send_button = _FooterButton("发送", self, primary=True)
        self.send_button.clicked.connect(lambda: self.ask())
        footer.addWidget(self.send_button)
        layout.addLayout(footer)
        for button in self.findChildren(RecorderVectorButton):
            button.setAutoDefault(False)
        self.question.submitted.connect(self.ask)
        self.question.compositionChanged.connect(self._sync_send_controls)
        self._load_preferences()
        self.model_choice.currentIndexChanged.connect(self._model_changed)
        self.model_choice.activated.connect(self._model_activated)
        self.summary_choice.toggled.connect(self._summary_preference_changed)
        self._set_busy(False)
        self._ready_status()
        self.resize(S(500), S(430))

    def showEvent(self, event):
        super().showEvent(event)
        self._lumipin_content_ready = False
        self._fit()
        self.question.setFocus()

    def _fit(self):
        area = window_layout.dialog_work_area(self)
        compact = area.height() < S(440) or area.width() < S(450)
        short = area.height() < S(280)
        if getattr(self, '_short', None) != short:
            self._short = short
            self._shadow_pad = S(3 if short else 12)
            for editor in (self.question, self.answer):
                editor.setStyleSheet(f"padding: {S(2)}px;" if short else "")
        self.status.setWordWrap(not compact)
        pad = self._shadow_pad + S(4 if compact else 14)
        self.layout().setContentsMargins(pad, pad, pad, pad)
        self.layout().setSpacing(S(2 if short else 4 if compact else 8))
        self.question.setFixedHeight(S(33 if short else 40 if compact else 64))
        self.answer.setMinimumHeight(S(34 if short else 50 if compact else 62))
        narrow = area.width() < S(380)
        for button in self.findChildren(_FooterButton):
            button.set_narrow(narrow)
        window_layout.fit_text_result(self, self.answer, minimum_width=480)

    def _ready_status(self):
        cfg = load_settings(self.config)
        self.elapsed_label.hide()
        self.status.setText("可连续追问" if cfg.api_key else "首次使用请点“设置”，填写 OpenAI API Key。")

    def _load_preferences(self, preferences=None):
        self._preferences = preferences or _Preferences.read(self.config)
        with QSignalBlocker(self.model_choice):
            self.model_choice.clear()
            for model_id, label in MODEL_CHOICES:
                self.model_choice.addItem(label, model_id)
            for model in (self.config.get("ScreenshotAI.LastCustomModel"), self._preferences.model):
                if model and self.model_choice.findData(model) < 0:
                    self.model_choice.addItem(model, model)
            self.model_choice.addItem("自定义模型…")
            self.model_choice.setCurrentIndex(self.model_choice.findData(self._preferences.model))
        self.model_choice.setToolTip(self._preferences.model)
        self._sync_summary()

    def _sync_summary(self):
        model = self._preferences.model
        available = uses_reasoning_options(model)
        skipped = model in self._skip_summary_for_models
        with QSignalBlocker(self.summary_choice):
            self.summary_choice.setChecked(available and self._preferences.summary and not skipped)
        self.summary_choice.setEnabled(available and not self.busy)
        if not available:
            hint = "LumiPin 当前不会为此模型请求推理摘要。"
        elif skipped:
            hint = "此窗口已为当前模型跳过摘要，重新勾选即可再次尝试。"
        else:
            hint = "实时显示模型返回的推理摘要。可用性取决于模型和 OpenAI 项目权限。"
        self.summary_choice.setToolTip(hint)

    def _restore_model_choice(self):
        with QSignalBlocker(self.model_choice):
            self.model_choice.setCurrentIndex(self.model_choice.findData(self._preferences.model))

    def _model_changed(self, _):
        model = self.model_choice.currentData()
        if model:
            updated = replace(self._preferences, model=model)
            if not updated.save_changes(self.config, self._preferences):
                self._restore_model_choice()
                self.status.setText("模型保存失败，已恢复原选择。")
                return
            self._preferences = updated
            self.model_choice.setToolTip(model)
            self._sync_summary()
            self._set_retry(self._retry_question)
            self._ready_status()

    def _model_activated(self, index):
        if self.model_choice.itemData(index) is None:
            self._restore_model_choice()
            self.configure(focus_model=True)

    def _summary_preference_changed(self, enabled):
        updated = replace(self._preferences, summary=enabled)
        # 曾经跳过摘要时，界面开关与默认偏好会不同。按用户实际切换的状态更新默认值。
        before = replace(self._preferences, summary=not enabled)
        if not updated.save_changes(self.config, before):
            self._sync_summary()
            self.status.setText("摘要设置保存失败，已恢复原选择。")
            return
        self._preferences = updated
        if enabled:
            self._skip_summary_for_models.discard(self._preferences.model)
        self._sync_summary()
        self._set_retry(self._retry_question)
        self._ready_status()

    def configure(self, *, focus_model=False):
        if self.busy:
            return False
        previous_key = load_settings(self.config).api_key
        dialog = ScreenshotAISettingsDialog(self.config, self, focus_model=focus_model,
                                            preferences=self._preferences)
        if not dialog.exec_():
            return False
        if previous_key != load_settings(self.config).api_key:
            self._skip_summary_for_models.clear()
        elif self._preferences == dialog.preferences:
            return True
        elif dialog.preferences.summary and not self._preferences.summary:
            self._skip_summary_for_models.discard(dialog.preferences.model)
        self._set_retry(self._retry_question)
        self._load_preferences(dialog.preferences)
        self._ready_status()
        self._fit()
        return True

    def ask(self, text=None):
        if self.busy or self._closed or (text is None and self.question.is_composing()):
            return
        draft = self.question.toPlainText()
        question = (draft if text is None else text).strip()
        if not question or len(question) > MAX_QUESTION:
            self.status.setText("请输入问题，最多 4000 字。")
            return
        cfg = load_settings(self.config)
        if not cfg.api_key:
            if not self.configure():
                return
            cfg = load_settings(self.config)
            if not cfg.api_key:
                return
        self._clear_preview()
        # 正在发送的问题与下一问草稿分离。快捷提问和重试都不能带走另一份草稿。
        self.pending = question
        self._interrupted = False
        self.pending_model = self._preferences.model
        self._preparing_settings = replace(cfg, model=self.pending_model,
                                           reasoning_summary=self.summary_choice.isChecked())
        self.summary_requested = False
        self.phases.clear()
        self._set_retry()
        if text is None or (draft == text and not self.question.is_composing()):
            self.question.clear()
        self._set_busy(True)
        self.question.setFocus()
        if not self.source_text and not self.image_url:
            self._advance_phase(AIPhase.PREPARE_IMAGE)
        self._render_preview()
        self._fit()
        if self.source_text or self.image_url:
            self._encoded(self.image_url)
        elif self.reference_images:
            references = self.reference_images
            self.task.start(lambda cancel: encode_references(references, cancel))
        else:
            image = self.image.copy()
            self.task.start(lambda cancel: encode_image(image, cancel))

    def _encoded(self, image_url):
        cfg, self._preparing_settings = self._preparing_settings, None
        if not self.busy or cfg is None:
            return
        self.image_url = image_url
        if cfg.api_key != load_settings(self.config).api_key:
            self._failed("准备期间密钥已更改，未发送。请确认设置后重试。")
            return
        try:
            payload = build_payload(image_url, self.pending, self.turns, cfg.model,
                                    source_text=self.source_text,
                                    image_labels=[name for name, _ in self.reference_images],
                                    reasoning_summary=cfg.reasoning_summary)
            self.summary_requested = bool(payload.get("reasoning", {}).get("summary"))
            self._advance_phase(AIPhase.SEND)
            self.request.start(cfg, payload)
        except Exception:
            self._failed("请求准备失败，请检查 AI 设置后重试。")

    def _set_busy(self, busy):
        self.busy = busy
        if busy:
            self.elapsed.start()
            self._update_elapsed()
            self.elapsed_label.show()
            self.progress_timer.start()
        elif self.progress_timer.isActive():
            self._update_elapsed()
            self.progress_timer.stop()
        self._sync_send_controls()
        self.settings_button.setEnabled(not busy)
        self.model_choice.setEnabled(not busy)
        self._sync_summary()
        self.stop_button.setEnabled(busy)
        self.answer.set_streaming(busy)
        self.question.setPlaceholderText("可先写下一问 · Esc 停止生成" if busy else "想了解什么？Ctrl+Enter 发送")
        self._sync_copy_button()
        for button in self.preset_buttons:
            button.setEnabled(not busy)

    def _sync_send_controls(self):
        composing = self.question.is_composing()
        self.send_button.setEnabled(not self.busy and not composing)
        self.send_button.setToolTip("请先确认输入法候选词" if composing else
                                    "回答结束后再发送" if self.busy else "发送问题 (Ctrl+Enter)")
        self.stop_button.setToolTip("停止生成" if composing else "停止生成 (Esc)")
        self.hud_close_btn.setToolTip("关闭窗口" if composing or self.busy else "关闭窗口 (Esc)")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and event.modifiers() == Qt.NoModifier:
            # 按住 Esc 只能触发一次，避免取消选词后又停止回答或关掉整个窗口。
            if event.isAutoRepeat():
                event.accept()
                return
            if self.question.is_composing():
                self.question.cancel_composition()
                event.accept()
                return
            if self.busy:
                self.stop()
                event.accept()
                return
        super().keyPressEvent(event)

    def _update_elapsed(self):
        self.elapsed_label.setText(f"已用 {self.elapsed.elapsed() // 1000} 秒")

    def _show_phase(self, phase):
        if self.busy and not (self.live_answer or self.live_summary):
            self._advance_phase(phase)

    def _advance_phase(self, phase):
        if phase not in self.phases:
            self.phases.append(phase)
            self.status.setText(phase.status)
            self._schedule_preview(immediate=False)

    def _append_answer(self, text):
        if self.busy:
            first = not self.live_answer.strip() and bool(text.strip())
            self.live_answer += text
            if first:
                self._sync_copy_button()
            self._advance_phase(AIPhase.ANSWER)
            self._schedule_preview(immediate=first)

    def _update_summary(self, text):
        if self.busy:
            first = not self.live_summary.strip() and bool(text.strip())
            self.live_summary = text
            self._sync_copy_button()
            if text.strip() and not self.live_answer:
                self._advance_phase(AIPhase.SUMMARY)
            self._schedule_preview(immediate=first)

    def _schedule_preview(self, *, immediate):
        if immediate:
            self._render_preview()
        elif not self.preview_timer.isActive():
            self.preview_timer.start()

    def _render_preview(self, *, outcome=""):
        if not self.busy:
            return
        self.preview_timer.stop()
        render_time = QElapsedTimer()
        render_time.start()
        scroll = self.answer.verticalScrollBar()
        position = scroll.value()
        follow = self.answer.should_follow_output()
        self.answer.set_preview(self.pending, self.live_answer, self._turn_details(outcome=outcome))
        scroll.setValue(scroll.maximum() if follow else position)
        # 文档越长，每次排版越重。合并更多增量，给滚动和停止操作留出时间。
        self.preview_timer.setInterval(max(PREVIEW_INTERVAL_MS, min(MAX_PREVIEW_INTERVAL_MS, render_time.elapsed() * 4)))

    def _turn_details(self, *, outcome=""):
        phases = [phase.label for phase in self.phases if phase.label]
        if outcome:
            phases.append(f"{outcome}（{self.elapsed.elapsed() // 1000} 秒）")
        progress = "生成过程　" + " → ".join(phases) if phases else ""
        return AITurnDetails(self._model_name(self.pending_model), progress, self.live_summary)

    @staticmethod
    def _model_name(model):
        return next((label.partition(" · ")[0] for key, label in MODEL_CHOICES if key == model), model)

    def _clear_preview(self, *, clear_view=True):
        self.preview_timer.stop()
        self.live_answer = self.live_summary = ""
        if clear_view:
            self.answer.set_preview()

    def _answered(self, answer):
        if not self.busy:
            return
        follow = self.answer.should_follow_output()
        self.turns.append((self.pending, answer))
        self.turns = self.turns[-MAX_TURNS:]
        has_summary = bool(self.live_summary.strip())
        self.turn_details.append(self._turn_details(outcome="完成"))
        self.turn_details = self.turn_details[-MAX_TURNS:]
        self._clear_preview(clear_view=False)
        self.pending = ""
        self._set_busy(False)
        self.answer.set_turns(self.turns, self.turn_details)
        self.status.setText("本次未返回推理摘要 · 可继续追问"
                            if self.summary_requested and not has_summary
                            else "已完成 · 可继续追问")
        if follow:
            self._fit()
        if not self.answer.textCursor().hasSelection():
            self.question.setFocus()

    def _summary_unavailable(self):
        if self.busy:
            self._failed("推理摘要需要模型或项目支持。", can_skip_summary=True)

    def _set_retry(self, question="", *, skip_summary=False):
        self._retry_question = question
        self.stop_button.setVisible(not question)
        self.retry_without_summary.setVisible(bool(question) and skip_summary)
        self.retry_button.setVisible(bool(question) and not skip_summary)
        if question:
            button = self.retry_without_summary if skip_summary else self.retry_button
            button.setToolTip("重新发送原问题，保留输入框中的草稿")

    def _retry_original(self):
        if self._retry_question:
            self.ask(self._retry_question)

    def _retry_without_summary(self):
        if self.busy or not self._retry_question:
            return
        self._skip_summary_for_models.add(self._preferences.model)
        self._sync_summary()
        self._retry_original()

    def _failed(self, message, *, can_skip_summary=False):
        if not self.busy:
            return
        self._end_interrupted("未完成", message, skip_summary=can_skip_summary)

    def _end_interrupted(self, outcome, message, *, skip_summary=False):
        self._preparing_settings = None
        has_draft = self.question.has_draft()
        if self.live_answer.strip() or self.live_summary.strip() or has_draft or skip_summary:
            self.preview_timer.stop()
            self._render_preview(outcome=outcome)
        else:
            self._clear_preview()
        if not has_draft:
            self.question.setPlainText(self.pending)
            self.question.moveCursor(QTextCursor.End)
        self._set_retry(self.pending if has_draft or skip_summary else "", skip_summary=skip_summary)
        self._interrupted = True
        self._set_busy(False)
        self.pending = ""
        self.status.setText(message)
        self._fit()

    def stop(self):
        if not self.busy:
            return
        self.task.cancel()
        self.request.cancel()
        message = "已停止，草稿已保留。" if self.question.has_draft() else "已停止，可修改问题后重新发送。"
        self._end_interrupted("已停止 · 未完成", message)

    def _copy_target(self):
        if self.answer.textCursor().hasSelection():
            return "复制选中内容", self.answer.textCursor().selection().toPlainText()
        if self.live_answer.strip():
            return ("复制当前回答" if self.busy else "复制未完成回答"), self.live_answer
        if self.live_summary.strip():
            return "复制推理摘要", self.live_summary
        if self.turns:
            return ("复制上一轮" if self.busy or self._interrupted else "复制回答"), self.turns[-1][1]
        return "复制回答", ""

    def _sync_copy_button(self):
        label, content = self._copy_target()
        self.copy_button.setToolTip(label)
        self.copy_button.setAccessibleName(label)
        self.copy_button.setText(label)
        self.copy_button.setEnabled(bool(content))

    def copy_answer(self):
        label, content = self._copy_target()
        if not content:
            return
        QApplication.clipboard().setText(content)
        if self.busy:
            return
        if label == "复制回答":
            self.status.setText("已复制最新回答")
        else:
            status = self.status.text()
            self.status.setText(status.removesuffix(" · 已复制") + " · 已复制")

    def restart_block_reason(self):
        if self._closed:
            return ""
        if self.busy:
            return f"{self.windowTitle()}正在生成回答，请等待完成或停止生成后再重启。"
        if self.question.has_draft():
            return f"{self.windowTitle()}还有未发送的问题，请先发送或保留草稿。"
        return ""

    def _shutdown(self):
        # 系统关闭窗口时 closeEvent 和 done 可能连续到达，先停止接收异步结果。
        if self._closed:
            return
        self._closed = True
        self.busy = False
        self.pending = ""
        self._preparing_settings = None
        self.progress_timer.stop()
        self.preview_timer.stop()
        self.task.close()
        self.request.cancel()

    def done(self, result):
        self._shutdown()
        super().done(result)

    def closeEvent(self, event):
        self._shutdown()
        super().closeEvent(event)
