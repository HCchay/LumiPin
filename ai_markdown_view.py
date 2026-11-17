"""AI 问答的 Markdown 正文；保留原始回答用于复制和追问。"""
from PyQt5.QtCore import QUrl, QVariant
from PyQt5.QtGui import (QColor, QDesktopServices, QFont, QTextBlockFormat, QTextCharFormat,
                        QTextCursor, QTextDocument, QTextDocumentFragment, QTextFrameFormat, QTextTable)
from PyQt5.QtWidgets import QTextBrowser
from ui_theme import is_dark_mode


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

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(getattr(self, '_content_height', 62))
        return hint

    @staticmethod
    def _open_link(url):
        # 只有用户点击普通网页链接才交给浏览器；不打开文件或执行自定义协议。
        if url.scheme().lower() in ('https', 'http') and url.host():
            QDesktopServices.openUrl(QUrl(url))

    def set_turns(self, turns):
        document = self.document()
        document.clear()
        document.setDefaultFont(self.font())
        dark = is_dark_mode()
        border = '#526071' if dark else '#d6dce6'
        code_bg = '#28303d' if dark else '#eef2f7'
        document.setDefaultStyleSheet(
            'p { margin-top: 5px; margin-bottom: 8px; } '
            'h1,h2,h3 { margin-top: 12px; margin-bottom: 8px; } '
            f'pre {{ background-color: {code_bg}; padding: 8px; }} '
            f'table {{ border-collapse: collapse; }} td,th {{ border: 1px solid {border}; padding: 5px; }} '
        )
        cursor = QTextCursor(document)
        question_format = QTextCharFormat()
        question_format.setFontWeight(QFont.Bold)
        for index, (question, answer) in enumerate(turns):
            if index:
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
                cursor.insertHtml('<hr>')
                cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
            # 用户问题保持原文，不能被当成 Markdown 标题或 HTML。
            cursor.insertText('我：' + question, question_format)
            cursor.insertBlock()
            cursor.setCharFormat(QTextCharFormat())
            rendered = MarkdownDocument()
            rendered.setDefaultFont(self.font())
            rendered.setDefaultStyleSheet(document.defaultStyleSheet())
            features = QTextDocument.MarkdownFeatures(QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML)
            rendered.setMarkdown(answer, features)
            cursor.setBlockFormat(rendered.begin().blockFormat())
            cursor.insertFragment(QTextDocumentFragment(rendered))
            cursor.movePosition(QTextCursor.End)
        def style_tables(frame):
            for child in frame.childFrames():
                if isinstance(child, QTextTable):
                    fmt = child.format()
                    fmt.setCellPadding(6)
                    fmt.setCellSpacing(0)
                    fmt.setBorder(1)
                    fmt.setBorderStyle(QTextFrameFormat.BorderStyle_Solid)
                    fmt.setBorderBrush(QColor(border))
                    child.setFormat(fmt)
                style_tables(child)
        style_tables(document.rootFrame())

    def content_height_for_width(self, width):
        # 使用实际富文本排版测量，包含标题字号、列表缩进与表格高度。
        document = MarkdownDocument()
        document.setDefaultFont(self.font())
        document.setDefaultStyleSheet(self.document().defaultStyleSheet())
        document.setHtml(self.document().toHtml())
        document.setTextWidth(width)
        return document.size().height()
