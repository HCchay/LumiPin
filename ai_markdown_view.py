"""AI 问答的 Markdown 正文；保留原始回答用于复制和追问。"""
from dataclasses import dataclass

from PyQt5.QtCore import QUrl, QVariant
from PyQt5.QtGui import (QColor, QDesktopServices, QFont, QTextBlockFormat, QTextCharFormat,
                        QTextCursor, QTextDocument, QTextDocumentFragment, QTextFrameFormat, QTextTable)
from PyQt5.QtWidgets import QTextBrowser
from ui_theme import S, is_dark_mode


@dataclass(frozen=True)
class AITurnDetails:
    model: str = ""
    progress: str = ""
    summary: str = ""


@dataclass(frozen=True)
class _PreviewSelection:
    text: str
    before: str
    after: str
    backwards: bool


class MarkdownDocument(QTextDocument):
    def loadResource(self, resource_type, url):
        # 回答是文本展示，不因 Markdown 图片或资源地址读取本地文件/请求网络。
        return QVariant()


class AIAnswerView(QTextBrowser):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDocument(MarkdownDocument(self))
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self._open_link)
        self._completed_end = 0
        self._completed_turns = ()
        self._turn_starts = []
        self._completed_end_formats = (QTextBlockFormat(), QTextCharFormat())
        self._appearance = None
        self._streaming = False

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(max(getattr(self, '_content_height', S(62)), S(142 if self._streaming else 62)))
        return hint

    def set_streaming(self, streaming):
        self._streaming = streaming
        self.updateGeometry()

    def should_follow_output(self):
        scroll = self.verticalScrollBar()
        return not self.textCursor().hasSelection() and scroll.value() >= scroll.maximum() - S(12)

    @staticmethod
    def _open_link(url):
        # 只有用户点击普通网页链接才交给浏览器；不打开文件或执行自定义协议。
        if url.scheme().lower() in ('https', 'http') and url.host():
            QDesktopServices.openUrl(QUrl(url))

    def set_turns(self, turns, details=()):
        document = self.document()
        scroll = self.verticalScrollBar()
        previous_position = scroll.value()
        follow = self.should_follow_output()
        active_selection = self._preview_selection()
        complete = tuple((question, answer, details[i] if i < len(details) else AITurnDetails())
                         for i, (question, answer) in enumerate(turns))
        font = self.font()
        dark = is_dark_mode()
        appearance = (font, dark)
        retained = 0
        if self._appearance == appearance:
            for count in range(min(len(complete), len(self._completed_turns)), 0, -1):
                if self._completed_turns[-count:] == complete[:count]:
                    retained = count
                    break

        retained_start = self._turn_starts[-retained] if retained else 0
        retained_top = None
        if retained_start and not follow:
            anchor = QTextCursor(document)
            anchor.setPosition(retained_start)
            retained_top = self.cursorRect(anchor).top()

        border = '#526071' if dark else '#d6dce6'
        starts = []
        if not retained:
            document.clear()
            document.setDefaultFont(font)
            code_bg = '#28303d' if dark else '#eef2f7'
            document.setDefaultStyleSheet(
                'p { margin-top: 5px; margin-bottom: 8px; } '
                'h1,h2,h3 { margin-top: 12px; margin-bottom: 8px; } '
                f'pre {{ background-color: {code_bg}; padding: 8px; }} '
                f'table {{ border-collapse: collapse; }} td,th {{ border: 1px solid {border}; padding: 5px; }} '
            )

        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        try:
            if retained:
                self._remove_preview(cursor)
                starts = self._turn_starts[-retained:]
                first = starts[0]
                if first:
                    cursor.setPosition(0)
                    cursor.setPosition(first, QTextCursor.KeepAnchor)
                    cursor.removeSelectedText()
                    starts = [position - first for position in starts]
                cursor.movePosition(QTextCursor.End)
            appended_at = cursor.position()
            for question, answer, detail in complete[retained:]:
                starts.append(self._insert_turn(cursor, question, answer, detail, bool(starts)))
            self._completed_end = cursor.position()
            self._completed_end_formats = (cursor.blockFormat(), cursor.blockCharFormat())
            self._style_tables(document.rootFrame(), border, appended_at)
        finally:
            cursor.endEditBlock()
        self._turn_starts = starts
        self._completed_turns = complete
        self._appearance = appearance
        self._restore_preview_selection(active_selection, appended_at)
        if follow:
            scroll.setValue(scroll.maximum())
        elif retained_top is not None:
            # 移除旧轮次后，使首个保留段落仍落在同一视口坐标，阅读中的后续段落也保持位置。
            new_top = self.cursorRect(QTextCursor(document)).top()
            scroll.setValue(scroll.value() + new_top - retained_top)
        else:
            scroll.setValue(previous_position)

    def _style_tables(self, frame, border, appended_at):
        for child in frame.childFrames():
            if child.lastPosition() < appended_at:
                continue
            if isinstance(child, QTextTable):
                fmt = child.format()
                fmt.setCellPadding(6)
                fmt.setCellSpacing(0)
                fmt.setBorder(1)
                fmt.setBorderStyle(QTextFrameFormat.BorderStyle_Solid)
                fmt.setBorderBrush(QColor(border))
                child.setFormat(fmt)
            self._style_tables(child, border, appended_at)

    def _remove_preview(self, cursor):
        cursor.setPosition(self._completed_end)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        if not cursor.hasSelection():
            return
        cursor.removeSelectedText()
        # Qt 合并前后段落时可能把预览的列表或段落样式带入已完成回答的末尾。
        block_format, char_format = self._completed_end_formats
        if cursor.blockFormat() != block_format:
            cursor.setBlockFormat(block_format)
        if cursor.blockCharFormat() != char_format:
            cursor.setBlockCharFormat(char_format)

    def _preview_selection(self):
        active = self.textCursor()
        start, end = active.selectionStart(), active.selectionEnd()
        if not active.hasSelection() or start < self._completed_end or active.hasComplexSelection():
            return None
        text = active.selectedText()
        if not text:
            return None
        cursor = QTextCursor(active.document())
        cursor.setPosition(start)
        cursor.movePosition(QTextCursor.PreviousCharacter, QTextCursor.KeepAnchor, 24)
        if cursor.position() < self._completed_end:
            cursor.setPosition(self._completed_end, QTextCursor.KeepAnchor)
        before = cursor.selectedText()
        cursor.setPosition(end)
        cursor.movePosition(QTextCursor.NextCharacter, QTextCursor.KeepAnchor, 24)
        return _PreviewSelection(text, before, cursor.selectedText(), active.position() < active.anchor())

    def _restore_preview_selection(self, saved, start):
        if saved is None:
            return
        cursor = QTextCursor(self.document())
        cursor.setPosition(start)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        text = cursor.selectedText()
        # 生成状态可能改变其中一侧的文字，按完整上下文、单侧上下文、原文尝试定位。
        context_groups = (
            ((saved.before, saved.after),),
            ((saved.before, ""), ("", saved.after)),
            (("", ""),),
        )
        for contexts in context_groups:
            matches = set()
            for before, after in contexts:
                excerpt = before + saved.text + after
                offset = text.find(excerpt)
                if offset >= 0 and offset == text.rfind(excerpt):
                    matches.add(offset + len(before))
            if matches:
                break
        if len(matches) != 1:
            return  # 同一段文字重复且无法区分时，不移动到另一处。
        offset = matches.pop()
        # QTextCursor 使用 UTF-16 位置，需计入 emoji 等字符占用的两个代码单元。
        begin = start + len(text[:offset].encode("utf-16-le", "surrogatepass")) // 2
        end = begin + len(saved.text.encode("utf-16-le", "surrogatepass")) // 2
        anchor, position = (end, begin) if saved.backwards else (begin, end)
        cursor.setPosition(anchor)
        cursor.setPosition(position, QTextCursor.KeepAnchor)
        vertical = self.verticalScrollBar()
        horizontal = self.horizontalScrollBar()
        top, left = vertical.value(), horizontal.value()
        self.setTextCursor(cursor)
        vertical.setValue(top)
        horizontal.setValue(left)

    def set_preview(self, question="", answer="", details=AITurnDetails()):
        """仅重绘当前生成中的一轮，避免每批增量重排历史 Markdown。"""
        active_selection = self._preview_selection()
        cursor = QTextCursor(self.document())
        # 替换预览时一次提交文档变更，避免清除旧内容及插入每个段落后分别触发布局。
        cursor.beginEditBlock()
        try:
            self._remove_preview(cursor)
            if question:
                self._insert_turn(cursor, question, answer, details, bool(self._completed_end))
        finally:
            cursor.endEditBlock()
        self._restore_preview_selection(active_selection, self._completed_end)

    def _insert_turn(self, cursor, question, answer, details, separator):
        if separator:
            cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
            cursor.insertHtml('<hr>')
            cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
        start = cursor.position()
        question_format = QTextCharFormat()
        question_format.setFontWeight(QFont.Bold)
        # 问题按纯文本插入，摘要与回答按禁用 HTML 的 Markdown 展示。
        cursor.insertText('我：' + question, question_format)
        muted = QColor('#a9bddc' if is_dark_mode() else '#4f6588')
        metadata = QTextCharFormat()
        metadata.setForeground(muted)
        for text in (details.model, details.progress):
            if text:
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
                cursor.insertText(text, metadata)
        # 追随输出时窗口会滚到最后一行。正文还未返回时，让进度留在可见区。
        if details.summary or answer:
            cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
        if details.summary:
            label = QTextCharFormat(question_format)
            label.setForeground(muted)
            cursor.insertText('推理摘要', label)
            cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
            self._insert_markdown(cursor, details.summary)
            if answer:
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
                cursor.insertText('回答', question_format)
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
        if answer:
            self._insert_markdown(cursor, answer)
        return start

    def _insert_markdown(self, cursor, text):
        rendered = MarkdownDocument()
        rendered.setDefaultFont(self.font())
        rendered.setDefaultStyleSheet(self.document().defaultStyleSheet())
        features = QTextDocument.MarkdownFeatures(QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML)
        rendered.setMarkdown(text, features)
        cursor.setBlockFormat(rendered.begin().blockFormat())
        cursor.insertFragment(QTextDocumentFragment(rendered))
        cursor.movePosition(QTextCursor.End)

    def content_height_for_width(self, width):
        # 使用实际富文本排版测量，包含标题字号、列表缩进与表格高度。
        document = MarkdownDocument()
        document.setDefaultFont(self.font())
        document.setDefaultStyleSheet(self.document().defaultStyleSheet())
        document.setHtml(self.document().toHtml())
        document.setTextWidth(width)
        return document.size().height()
