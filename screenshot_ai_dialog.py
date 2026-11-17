"""截图旁的轻量问答窗口；提问才上传，关闭即取消，聊天仅保留在当前窗口。"""
import copy
import json
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (QApplication, QVBoxLayout, QHBoxLayout, QLabel,
                             QLineEdit, QPlainTextEdit)

from background_tasks import LatestTask
from pro_features import ProHudDialog, RecorderVectorButton
from ui_theme import S
from window_layout import fit_text_result
from ai_markdown_view import AIAnswerView
from screenshot_ai import (DEFAULT_MODEL, MAX_TURNS, MAX_QUESTION, load_settings,
                           encode_image, encode_references, validate_source_text,
                           MAX_REFERENCE_IMAGES, build_payload, ScreenshotAIRequest)


class QuestionEdit(QPlainTextEdit):
    submitted = pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() & Qt.ControlModifier:
            self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class ScreenshotAISettingsDialog(ProHudDialog):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("AI 问答 · 设置")
        layout = QVBoxLayout(self)
        pad = self._shadow_pad + S(16)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(S(10))
        layout.addLayout(self.build_hud_header("settings", "#8866DD", "OpenAI 设置"))
        label = QLabel("截图、选中文字和参考图问答共用此配置。\n可复用已有的 OpenAI 翻译密钥或 OPENAI_API_KEY。", self)
        label.setWordWrap(True)
        layout.addWidget(label)
        layout.addWidget(QLabel("API Key（保存在本机 LumiPin 配置中）", self))
        self.key = QLineEdit(str(config.get("ScreenshotAI.ApiKey", "") or ""), self)
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("留空时复用现有 OpenAI 配置")
        layout.addWidget(self.key)
        layout.addWidget(QLabel("支持图片的模型", self))
        self.model = QLineEdit(load_settings(config).model, self)
        self.model.setPlaceholderText(DEFAULT_MODEL)
        layout.addWidget(self.model)
        self.status = QLabel("接口：https://api.openai.com/v1", self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        save = RecorderVectorButton("保存", self, primary=True, icon_name="save")
        save.clicked.connect(self._save)
        layout.addWidget(save)
        self.resize(S(470), S(350))

    def _save(self):
        key = self.key.text().strip()
        if any(char.isspace() for char in key) or not key.isascii():
            self.status.setText("密钥中有空白或非英文字符，请检查粘贴内容。")
            return
        model = self.model.text().strip() or DEFAULT_MODEL
        if len(model) > 128 or any(char.isspace() for char in model):
            self.status.setText("模型名称不应含空格，且不能超过 128 个字符。")
            return
        previous = copy.deepcopy(self.config.data.get("ScreenshotAI"))
        self.config.set("ScreenshotAI.ApiKey", key, auto_save=False)
        self.config.set("ScreenshotAI.Model", model, auto_save=False)
        try:
            self.config.save()
            # ConfigManager.save 为兼容旧调用方会吞掉 I/O 错误，这里回读确认已持久化。
            saved = json.loads(self.config.config_path.read_text(encoding="utf-8"))
            if saved.get("ScreenshotAI") != self.config.data["ScreenshotAI"]:
                raise OSError("配置未保存")
        except (OSError, ValueError):
            if previous is None:
                self.config.data.pop("ScreenshotAI", None)
            else:
                self.config.data["ScreenshotAI"] = previous
            self.status.setText("配置保存失败，请检查配置目录权限后重试。")
            return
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
        ("提取要点", "请提取截图中最重要的信息，简洁列出关键点。"),
        ("分析界面", "请从视觉层级、可读性和操作效率分析截图中的界面，给出具体改进建议。"),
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
        self.pending = ""
        self.busy = False
        self.task = LatestTask(self, "ScreenshotAIImage")
        self.request = ScreenshotAIRequest(self)
        self.task.succeeded.connect(self._encoded)
        self.task.failed.connect(self._failed)
        self.request.succeeded.connect(self._answered)
        self.request.failed.connect(self._failed)

        layout = QVBoxLayout(self)
        pad = self._shadow_pad + S(14)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(S(8))
        settings = RecorderVectorButton("设置", self, icon_name="settings")
        settings.clicked.connect(self.configure)
        self.settings_button = settings
        layout.addLayout(self.build_hud_header("ask_ai", "#8866DD", title, right_widgets=[settings]))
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
        layout.addLayout(preview_row)
        self.source_preview = QPlainTextEdit(self)
        self.source_preview.setReadOnly(True)
        self.source_preview.setFixedHeight(S(90))
        self.source_preview.setPlainText(source_text or "\n".join(
            f"图 {i+1}：{name}" for i, (name, _) in enumerate(self.reference_images)))
        self.source_preview.setVisible(bool(source_text or reference_images))
        layout.addWidget(self.source_preview)
        presets = QHBoxLayout()
        self.preset_buttons = []
        preset_items = self.TEXT_PRESETS if source_text else (self.REFERENCE_PRESETS if reference_images else self.PRESETS)
        for title, question in preset_items:
            button = RecorderVectorButton(title, self)
            button.clicked.connect(lambda checked=False, text=question: self.ask(text))
            presets.addWidget(button)
            self.preset_buttons.append(button)
        layout.addLayout(presets)
        self.answer = AIAnswerView(self)
        self.answer.setReadOnly(True)
        self.answer.setPlaceholderText("回答会显示在这里，可继续追问本次内容。")
        self.answer.setMinimumHeight(S(62))
        layout.addWidget(self.answer, 1)
        self.question = QuestionEdit(self)
        self.question.setPlaceholderText("想了解什么？Ctrl+Enter 发送")
        self.question.setFixedHeight(S(64))
        layout.addWidget(self.question)
        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        self.copy_button = RecorderVectorButton("复制回答", self, icon_name="copy")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_answer)
        footer.addWidget(self.copy_button)
        footer.addStretch(1)
        self.stop_button = RecorderVectorButton("停止", self)
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.setEnabled(False)
        footer.addWidget(self.stop_button)
        self.send_button = RecorderVectorButton("发送", self, primary=True)
        self.send_button.clicked.connect(lambda: self.ask())
        footer.addWidget(self.send_button)
        layout.addLayout(footer)
        for button in self.findChildren(RecorderVectorButton):
            button.setAutoDefault(False)
        self.question.submitted.connect(self.ask)
        self._ready_status()
        self.resize(S(500), S(430))

    def showEvent(self, event):
        super().showEvent(event)
        self._fit()
        self.question.setFocus()

    def _fit(self):
        fit_text_result(self, self.answer, minimum_width=480)

    def _ready_status(self):
        cfg = load_settings(self.config)
        self.status.setText(f"{cfg.model} · 可连续追问" if cfg.api_key else "首次使用请点“设置”，填写 OpenAI API Key。")

    def configure(self):
        if self.busy:
            return
        dialog = ScreenshotAISettingsDialog(self.config, self)
        dialog.exec_()
        self._ready_status()
        self._fit()

    def ask(self, text=None):
        if self.busy:
            return
        text = (self.question.toPlainText() if text is None else text).strip()
        if not text or len(text) > MAX_QUESTION:
            self.status.setText("请输入问题，最多 4000 字。")
            return
        self.question.setPlainText(text)
        if not load_settings(self.config).api_key:
            self.configure()
            if not load_settings(self.config).api_key:
                return
        self.pending = text
        self._set_busy(True)
        self.status.setText("正在分析文字…" if self.source_text else "正在分析图片…")
        if self.source_text or self.image_url:
            self._encoded(self.image_url)
        elif self.reference_images:
            references = self.reference_images
            self.task.start(lambda cancel: encode_references(references, cancel))
        else:
            image = self.image.copy()
            self.task.start(lambda cancel: encode_image(image, cancel))

    def _encoded(self, image_url):
        if not self.busy:
            return
        self.image_url = image_url
        cfg = load_settings(self.config)
        try:
            payload = build_payload(image_url, self.pending, self.turns, cfg.model,
                                    source_text=self.source_text,
                                    image_labels=[name for name, _ in self.reference_images])
            self.request.start(cfg, payload)
        except Exception:
            self._failed("请求准备失败，请检查 AI 设置后重试。")

    def _set_busy(self, busy):
        self.busy = busy
        self.send_button.setEnabled(not busy)
        self.settings_button.setEnabled(not busy)
        self.stop_button.setEnabled(busy)
        self.question.setReadOnly(busy)
        for button in self.preset_buttons:
            button.setEnabled(not busy)

    def _answered(self, answer):
        if not self.busy:
            return
        self.turns.append((self.pending, answer))
        self.turns = self.turns[-MAX_TURNS:]
        self.pending = ""
        self.question.clear()
        self._set_busy(False)
        self.answer.set_turns(self.turns)
        self.answer.verticalScrollBar().setValue(self.answer.verticalScrollBar().maximum())
        self.copy_button.setEnabled(True)
        self.status.setText("可继续追问 · 保留最近 8 轮上下文")
        self._fit()
        self.question.setFocus()

    def _failed(self, message):
        self._set_busy(False)
        self.pending = ""
        self.status.setText(message)
        self._fit()

    def stop(self):
        self.task.cancel()
        self.request.cancel()
        self.pending = ""
        self._set_busy(False)
        self.status.setText("已停止，可修改问题后重新发送。")

    def copy_answer(self):
        if self.turns:
            QApplication.clipboard().setText(self.turns[-1][1])
            self.status.setText("已复制最新回答")

    def done(self, result):
        self.task.close()
        self.request.cancel()
        super().done(result)

    def closeEvent(self, event):
        self.task.close()
        self.request.cancel()
        super().closeEvent(event)
