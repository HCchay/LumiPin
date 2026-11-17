"""验证富文本实际格式、问答隔离及被动资源不加载，不调用外部 API。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 与生产入口保持 ONNX / Qt DLL 的加载顺序。
import unittest
from unittest.mock import patch
from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QFont, QTextCursor, QTextDocument, QTextTable
from PyQt5.QtWidgets import QApplication
from ai_markdown_view import AIAnswerView

APP = QApplication.instance() or QApplication([])


class MarkdownViewTests(unittest.TestCase):
    def setUp(self):
        self.view = AIAnswerView()
        self.addCleanup(self.view.deleteLater)

    def test_bold_lists_headings_and_fenced_code_render(self):
        self.view.set_turns([('解释内容', '# 分析结果\n\n- **事件**：测试事件\n- 状态：已解决\n\n```python\nprint("hello")\n```')])
        document = self.view.document()
        plain = self.view.toPlainText()
        self.assertNotIn('**', plain)
        self.assertNotIn('```', plain)
        self.assertIn('print("hello")', plain)
        selected = document.find('事件')
        self.assertEqual(selected.charFormat().fontWeight(), QFont.Bold)
        self.assertIsNotNone(selected.block().textList())
        self.assertEqual(document.find('分析结果').blockFormat().headingLevel(), 1)

    def test_table_is_real_table_and_height_uses_rich_layout(self):
        self.view.set_turns([('比较', '| 名称 | 状态 |\n| --- | --- |\n| A | 完成 |\n| B | 等待 |')])
        frames = self.view.document().rootFrame().childFrames()
        self.assertTrue(any(isinstance(frame, QTextTable) for frame in frames))
        self.assertGreater(self.view.content_height_for_width(300), 60)

    def test_user_question_is_literal_and_turns_do_not_leak_formatting(self):
        question = '**原文** <b>不是标签</b>'
        self.view.set_turns([(question, '**回答一**'), ('第二问', '普通回答')])
        self.assertIn(question, self.view.toPlainText())
        self.assertNotIn('**回答一**', self.view.toPlainText())
        self.assertEqual(self.view.document().find('普通回答').charFormat().fontWeight(), QFont.Normal)

    def test_markdown_images_cannot_read_local_files_and_links_need_click(self):
        self.view.set_turns([('问题', '![image](file:///C:/private.png)\n\n[官网](https://example.com)\n\n<b>原始HTML</b>')])
        self.assertFalse(self.view.openLinks())
        self.assertFalse(self.view.openExternalLinks())
        self.assertIn('<b>', self.view.toPlainText())
        self.assertIsNone(self.view.document().resource(QTextDocument.ImageResource, QUrl('file:///C:/private.png')))
        with patch('ai_markdown_view.QDesktopServices.openUrl') as open_url:
            for target in ('file:///C:/private.txt', 'javascript:alert(1)', 'ms-settings:'):
                self.view.anchorClicked.emit(QUrl(target))
            open_url.assert_not_called()
            self.view.anchorClicked.emit(QUrl('https://example.com'))
            open_url.assert_called_once()


if __name__ == '__main__':
    unittest.main()
