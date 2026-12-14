"""验证富文本实际格式、问答隔离及被动资源不加载，不调用外部 API。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 与生产入口保持 ONNX / Qt DLL 的加载顺序。
import unittest
from unittest.mock import patch
from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QFont, QTextCursor, QTextDocument, QTextTable
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication
from ai_markdown_view import AIAnswerView, AITurnDetails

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

    def test_preview_without_an_answer_ends_on_progress_instead_of_an_empty_line(self):
        details = AITurnDetails('测试模型', '等待响应')
        self.view.set_preview('问题', '', details)
        self.assertEqual(self.view.document().lastBlock().text(), '等待响应')
        self.view.set_preview('问题', '开始回答', details)
        self.assertEqual(self.view.toPlainText(), '我：问题\n测试模型\n等待响应\n开始回答')

    def test_stream_batch_replaces_preview_with_one_document_update(self):
        self.view.set_turns([('上一个问题', '**上一个回答**')])
        self.view.set_preview('继续', '旧预览')
        updates = QSignalSpy(self.view.document().contentsChanged)
        self.view.set_preview('继续', '**新回答**', AITurnDetails('测试模型', '正在生成', '一段摘要'))
        self.assertEqual(len(updates), 1)
        shown = self.view.toPlainText()
        self.assertIn('上一个回答', shown)
        self.assertIn('一段摘要', shown)
        self.assertNotIn('旧预览', shown)
        self.assertEqual(self.view.document().find('新回答').charFormat().fontWeight(), QFont.Bold)

    def test_stream_refresh_preserves_the_selected_copyable_text(self):
        preview = "在场景里打开 😀 **Inspector**，再点击 Button。"
        self.view.set_turns([('旧问题', '旧回答也出现 Inspector。')])
        self.view.set_preview('继续', preview, AITurnDetails('测试模型', '已接收'))
        selection = self.view.document().find('😀 Inspector')
        self.view.setTextCursor(selection)
        self.assertEqual(self.view.textCursor().selectedText(), '😀 Inspector')

        self.view.set_preview('继续', preview + '\n\n第二段也提到 Inspector。',
                              AITurnDetails('测试模型', '已接收 → 生成回答'))
        self.assertEqual(self.view.textCursor().selectedText(), '😀 Inspector')
        self.assertGreater(self.view.textCursor().selectionStart(), self.view._completed_end)
        self.assertFalse(self.view.should_follow_output())

    def test_selection_in_streaming_answer_survives_completion_and_history_eviction(self):
        retained = ('上一问', '上一回答')
        answer = '进入 Layer 面板。\n\n选择渲染层，然后保存设置。'
        question = '怎么配置？'
        self.view.set_turns([('即将淘汰的旧问题', '旧回答'), retained])
        self.view.set_preview(question, answer, AITurnDetails(progress='生成回答'))
        cursor = self.view.document().find('Layer')
        cursor.setPosition(self.view.document().find('渲染层').selectionEnd(), QTextCursor.KeepAnchor)
        expected = cursor.selectedText()
        self.view.setTextCursor(cursor)
        self.assertIn('渲染层', expected)

        self.view.set_turns([retained, (question, answer + ' 操作完成。')],
                            [AITurnDetails(), AITurnDetails(progress='已完成')])
        self.assertEqual(self.view.textCursor().selectedText(), expected)
        self.assertNotIn('即将淘汰的旧问题', self.view.toPlainText())

    def test_completing_and_evicting_turns_reuse_rendered_markdown(self):
        first = ('旧问题 😀', '| 列 | 值 |\n| --- | --- |\n| 旧数据 | 1 |')
        second = ('保留问题 🖼', '## 保留标题\n\n| 列 | 值 |\n| --- | --- |\n| 保留数据 | 2 |')
        third = ('新问题', '```text\n新代码\n```')
        details = [AITurnDetails('测试模型', '已完成')] * 3
        self.view.set_turns([first], details[:1])
        self.view.set_preview('保留问题 🖼', '未完成预览')
        with patch.object(self.view, '_insert_markdown', wraps=self.view._insert_markdown) as render:
            self.view.set_turns([first, second], details[:2])
            render.assert_called_once()
            self.assertEqual(render.call_args.args[1], second[1])
            render.reset_mock()
            self.view.set_preview('新问题', '')
            self.view.set_turns([second, third], details[1:])
            render.assert_called_once()
            self.assertEqual(render.call_args.args[1], third[1])

        expected = AIAnswerView()
        self.addCleanup(expected.deleteLater)
        expected.set_turns([second, third], details[1:])
        self.assertEqual(self.view.toPlainText(), expected.toPlainText())
        self.assertEqual(self.view.document().find('保留标题').blockFormat().headingLevel(), 2)
        tables = self.view.document().rootFrame().childFrames()
        self.assertEqual(sum(isinstance(frame, QTextTable) for frame in tables), 1)

    def test_replacing_list_preview_preserves_preceding_code_block(self):
        turns = [('解释代码', '```text\n保留代码\n```'), ('继续', '这是正文。')]
        self.view.set_turns(turns[:1])
        self.view.set_preview('继续', '## 临时标题\n\n- 列表项\n- 另一项', AITurnDetails(summary='摘要'))
        self.view.set_turns(turns)
        clean = AIAnswerView()
        self.addCleanup(clean.deleteLater)
        clean.set_turns(turns)
        self.assertEqual(self.view.document().toHtml(), clean.document().toHtml())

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
