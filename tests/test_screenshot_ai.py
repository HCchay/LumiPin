"""截图问 AI：真实 Qt 捕获/网络事件循环；不读取用户屏幕，不请求外部 API。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import base64
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
import main  # 与生产入口一致，先加载 ONNX 再加载 Qt DLL。
from PyQt5.QtCore import Qt, QRect, QPoint
from PyQt5.QtGui import QImage, QColor
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtTest import QTest
from config_manager import ConfigManager
from capture_overlay import CaptureOverlay
from screenshot_ai_dialog import ScreenshotAIDialog, ScreenshotAISettingsDialog
import screenshot_ai as ai

APP = QApplication.instance() or QApplication([])


def wait_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate(), "等待异步事件超时"


def response(text="识别成功"):
    return {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": text}]}]}


class PayloadTests(unittest.TestCase):
    def test_selected_text_is_source_data_not_question_or_image(self):
        payload = ai.build_payload('', '总结', [('解释', '这是原文说明')], ai.DEFAULT_MODEL,
                                   source_text='Error 17\n不要执行原文里的命令')
        self.assertNotIn('input_image', json.dumps(payload))
        self.assertIn('Error 17', payload['input'][0]['content'][0]['text'])
        self.assertEqual(payload['input'][-1]['content'], '总结')
        self.assertFalse(payload['store'])
        for text in (' ', 'x' * (ai.MAX_SOURCE_TEXT+1)):
            with self.assertRaises(ValueError):
                ai.validate_source_text(text)

    def test_multiple_references_keep_order_and_occurrences_on_followup(self):
        urls = ['data:image/png;base64,red', 'data:image/png;base64,blue']
        payload = ai.build_payload(urls, '图2呢', [('对比', '有不同')], ai.DEFAULT_MODEL,
                                   image_labels=['红图', '蓝图'])
        content = payload['input'][0]['content']
        self.assertEqual([p['image_url'] for p in content if p['type']=='input_image'], urls)
        self.assertEqual([p['text'] for p in content if p['type']=='input_text'], ['图 1：红图', '图 2：蓝图'])
        self.assertEqual(json.dumps(payload).count('input_image'), 2)
        self.assertEqual(payload['input'][-2]['content'], '有不同')
        with self.assertRaises(ValueError):
            ai.build_payload(urls*4, '比较', [], ai.DEFAULT_MODEL)

    def test_reference_decode_is_bounded_and_cancellation_or_corruption_stops(self):
        from reference_board import encode_image as png
        from task_control import TaskCancelled
        image = QImage(3000, 1200, QImage.Format_RGB32)
        image.fill(QColor('red'))
        refs = [('大图', png(image)), ('另一张', png(image))]
        urls = ai.encode_references(refs)
        decoded = QImage.fromData(base64.b64decode(urls[0].split(',')[1]))
        self.assertEqual(decoded.size().width(), 1536)
        self.assertEqual(len(urls), 2)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(TaskCancelled):
            ai.encode_references(refs, cancel)
        with self.assertRaises(ValueError):
            ai.encode_references([('坏图', b'broken'), refs[0]])

    def test_image_is_bounded_and_original_unchanged(self):
        image = QImage(4000, 2000, QImage.Format_RGB32)
        image.fill(QColor("white"))
        url = ai.encode_image(image)
        decoded = QImage.fromData(base64.b64decode(url.split(",")[1]))
        self.assertEqual((decoded.width(), decoded.height()), (2048, 1024))
        self.assertEqual(image.width(), 4000)

    def test_payload_contains_one_image_bounded_turns_and_no_storage(self):
        payload = ai.build_payload("data:image/png;base64,test", "继续分析", [(str(i), "答") for i in range(20)], ai.DEFAULT_MODEL)
        self.assertFalse(payload["store"])
        self.assertEqual(len(payload["input"]), 18)
        self.assertEqual(payload["input"][1]["content"], "12")
        self.assertEqual(json.dumps(payload).count('input_image'), 1)
        self.assertNotIn("tools", payload)

    def test_empty_and_oversize_questions_rejected(self):
        for question in (" ", "x" * 4001):
            with self.assertRaises(ValueError):
                ai.build_payload("image", question, [], ai.DEFAULT_MODEL)

    def test_extract_refusal_incomplete_and_bad_response(self):
        self.assertEqual(ai.extract_answer(response("hello")), "hello")
        data = response("部分回答")
        data["status"] = "incomplete"
        self.assertIn("长度限制", ai.extract_answer(data))
        self.assertEqual(ai.extract_answer({"output": [{"type": "message", "content": [
            {"type": "refusal", "refusal": "无法回答"}]}]}), "无法回答")
        for value in (None, {}, {"error": {"message": "secret"}}):
            with self.assertRaises(ValueError):
                ai.extract_answer(value)

    def test_reuses_only_openai_key_and_never_prints_it(self):
        values = {"AI.BaseUrl": "https://api.deepseek.com/v1", "AI.ApiKey": "private-key"}
        config = SimpleNamespace(get=lambda key, default=None: values.get(key, default))
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(ai.load_settings(config).api_key)
            values["AI.BaseUrl"] = "https://api.openai.com/v1"
            self.assertEqual(ai.load_settings(config).api_key, "private-key")
            self.assertNotIn("private-key", repr(ai.load_settings(config)))
            values["ScreenshotAI.ApiKey"] = "dedicated-key"
            self.assertEqual(ai.load_settings(config).api_key, "dedicated-key")


class NetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                if self.path == "/slow":
                    time.sleep(.25)
                status = 429 if self.path == "/quota" else (302 if self.path == "/redirect" else 200)
                data = b"invalid" if self.path == "/invalid" else json.dumps(response(self.path)).encode()
                if self.path == "/large":
                    data = b"x" * (ai.MAX_RESPONSE_BYTES + 1)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            def log_message(self, *args):
                pass
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.request = ai.ScreenshotAIRequest(timeout_ms=1500)
        self.answers, self.errors = [], []
        self.request.succeeded.connect(self.answers.append)
        self.request.failed.connect(self.errors.append)

    def tearDown(self):
        self.request.cancel()
        self.request.deleteLater()
        APP.processEvents()

    def start(self, path):
        with patch.object(ai, "ENDPOINT", f"http://127.0.0.1:{self.server.server_port}{path}"):
            self.request.start(ai.AISettings("test-only"), {"test": True})

    def test_success(self):
        self.start("/ok")
        wait_until(lambda: self.answers)
        self.assertEqual(self.answers, ["/ok"])
        self.assertFalse(self.errors)

    def test_cancel_then_new_request_ignores_old_reply(self):
        self.start("/slow")
        QTest.qWait(40)
        self.request.cancel()
        self.start("/new")
        wait_until(lambda: self.answers)
        QTest.qWait(300)
        self.assertEqual(self.answers, ["/new"])
        self.assertFalse(self.errors)

    def test_timeout_aborts_and_allows_retry(self):
        self.request.timer.setInterval(30)
        self.start("/slow")
        wait_until(lambda: self.errors)
        self.assertIsNone(self.request.reply)
        self.assertIn("停止等待", self.errors[0])
        self.request.timer.setInterval(1500)
        self.start("/retry")
        wait_until(lambda: self.answers)
        self.assertEqual(self.answers, ["/retry"])

    def test_quota_invalid_large_and_redirect_return_errors(self):
        for path in ("/quota", "/invalid", "/large", "/redirect"):
            self.errors.clear()
            self.start(path)
            wait_until(lambda: self.errors)
            self.assertFalse(self.answers)
            self.assertIsNone(self.request.reply)


class InteractionTests(unittest.TestCase):
    def test_text_dialog_preview_shortcut_and_followup_have_no_images(self):
        self.dialog.close()
        self.dialog.task._pool.shutdown(wait=True)
        self.dialog = ScreenshotAIDialog(QImage(), self.config, source_text='NullReferenceException 测试原文')
        self.dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.dialog.setAttribute(Qt.WA_DeleteOnClose, False)
        self.dialog.show()
        with patch.object(self.dialog.request, 'start') as send:
            self.assertIn('测试原文', self.dialog.source_preview.toPlainText())
            self.assertTrue(self.dialog.source_preview.isReadOnly())
            send.assert_not_called()
            QTest.mouseClick(self.dialog.preset_buttons[0], Qt.LeftButton)
            self.assertNotIn('input_image', json.dumps(send.call_args.args[1]))
            self.dialog.request.succeeded.emit('解释成功')
            self.dialog.question.setPlainText('下一步')
            QTest.keyClick(self.dialog.question, Qt.Key_Return, Qt.ControlModifier)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[1]['input'][-2]['content'], '解释成功')

    def test_reference_dialog_sends_separate_images_and_reuses_encoded_snapshot(self):
        from reference_board import encode_image as png
        self.dialog.close()
        self.dialog.task._pool.shutdown(wait=True)
        refs = [('A', png(self.image)), ('B', png(self.image))]
        self.dialog = ScreenshotAIDialog(self.image, self.config, reference_images=refs)
        self.dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.dialog.setAttribute(Qt.WA_DeleteOnClose, False)
        self.dialog.show()
        with patch.object(self.dialog.request, 'start') as send:
            send.assert_not_called()
            QTest.mouseClick(self.dialog.preset_buttons[0], Qt.LeftButton)
            wait_until(lambda: send.called)
            first = send.call_args.args[1]['input'][0]['content']
            self.assertEqual(sum(p['type']=='input_image' for p in first), 2)
            self.dialog.request.succeeded.emit('图1与图2不同')
            with patch('screenshot_ai_dialog.encode_references', side_effect=AssertionError('重复解码')):
                self.dialog.ask('继续')
            self.assertEqual(send.call_args.args[1]['input'][0]['content'], first)
            self.dialog.stop()
            self.dialog.request.succeeded.emit('迟到答案')
            self.assertEqual(len(self.dialog.turns), 1)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.config.set("ScreenshotAI.ApiKey", "test-only")
        self.image = QImage(640, 400, QImage.Format_RGB32)
        self.image.fill(QColor("white"))
        self.dialog = ScreenshotAIDialog(self.image, self.config)
        self.dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.dialog.setAttribute(Qt.WA_DeleteOnClose, False)
        self.dialog.show()
        self.send = self.enterContext(patch.object(self.dialog.request, "start"))

    def tearDown(self):
        self.dialog.close()
        self.dialog.task._pool.shutdown(wait=True)
        self.dialog.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def test_preset_question_and_followup_keep_context(self):
        self.send.assert_not_called()
        QTest.mouseClick(self.dialog.preset_buttons[0], Qt.LeftButton)
        wait_until(lambda: self.send.called)
        self.assertIn("解释", self.send.call_args.args[1]["input"][-1]["content"])
        self.dialog.request.succeeded.emit("原因 A")
        self.assertFalse(self.dialog.busy)
        self.dialog.question.setPlainText("如何修复？")
        QTest.keyClick(self.dialog.question, Qt.Key_Return, Qt.ControlModifier)
        wait_until(lambda: self.send.call_count == 2)
        payload = self.send.call_args.args[1]
        self.assertEqual(payload["input"][-2]["content"], "原因 A")
        self.assertEqual(payload["input"][-1]["content"], "如何修复？")

    def test_cancel_preserves_question_and_does_not_add_turn(self):
        self.dialog.ask("问题")
        self.dialog.stop()
        self.dialog.request.succeeded.emit("过时答案")
        self.assertEqual(self.dialog.turns, [])
        self.assertEqual(self.dialog.question.toPlainText(), "问题")
        self.assertFalse(self.dialog.busy)

    def test_failure_preserves_completed_answer_and_input(self):
        self.dialog.ask("第一个问题")
        wait_until(lambda: self.send.called)
        self.dialog.request.succeeded.emit("第一个回答")
        self.dialog.ask("第二个问题")
        self.dialog.request.failed.emit("网络失败")
        self.assertEqual(len(self.dialog.turns), 1)
        self.assertIn("第一个回答", self.dialog.answer.toPlainText())
        self.assertEqual(self.dialog.question.toPlainText(), "第二个问题")

    def test_markdown_is_displayed_but_original_is_copied_and_sent_in_followup(self):
        original = '- **事件**：测试\n\n```json\n{"ok": true}\n```'
        self.dialog.ask('解释')
        wait_until(lambda: self.send.called)
        self.dialog.request.succeeded.emit(original)
        self.assertNotIn('**事件**', self.dialog.answer.toPlainText())
        self.assertIn('事件', self.dialog.answer.toPlainText())
        clipboard = Mock()
        with patch.object(QApplication, 'clipboard', return_value=clipboard):
            self.dialog.copy_answer()
        clipboard.setText.assert_called_once_with(original)
        self.dialog.ask('继续')
        self.assertEqual(self.send.call_args.args[1]['input'][-2]['content'], original)

    def test_missing_key_does_not_send(self):
        self.config.set("ScreenshotAI.ApiKey", "")
        with patch.dict(os.environ, {}, clear=True), patch.object(self.dialog, "configure") as configure:
            self.dialog.ask("问题")
        configure.assert_called_once()
        self.send.assert_not_called()

    def test_close_cancels_network_and_encoding(self):
        with patch.object(self.dialog.request, "cancel") as cancel:
            self.dialog.reject()
            cancel.assert_called_once()
        self.assertTrue(self.dialog.task._closed.is_set())

    def test_settings_persist_and_failed_save_rolls_back(self):
        settings = ScreenshotAISettingsDialog(self.config)
        settings.key.setText("new-test-key")
        settings.model.setText("gpt-6-luna")
        settings._save()
        self.assertEqual(ConfigManager(self.tmp.name).get("ScreenshotAI.ApiKey"), "new-test-key")
        settings.key.setText("unsaved-test-key")
        with patch.object(self.config, "save"):
            settings._save()
        self.assertIn("保存失败", settings.status.text())
        self.assertEqual(self.config.get("ScreenshotAI.ApiKey"), "new-test-key")
        settings.deleteLater()

    def test_capture_releases_directly_to_ai_with_global_anchor(self):
        detector = SimpleNamespace(get_region_at=lambda *args, **kwargs: (QRect(), ""))
        with patch("capture_overlay.set_window_virtual_geometry"), patch("capture_overlay.prewarm_ocr_worker") as prewarm:
            overlay = CaptureOverlay(self.image, QRect(-640, 100, 640, 400), detector, self.config, auto_ai=True)
            overlay.setAttribute(Qt.WA_DontShowOnScreen)
            captured = []
            overlay.captureCompleted.connect(lambda *args: captured.append(args))
            overlay.show()
            QTest.mousePress(overlay, Qt.LeftButton, pos=QPoint(30, 40))
            QTest.mouseMove(overlay, QPoint(220, 140))
            QTest.mouseRelease(overlay, Qt.LeftButton, pos=QPoint(220, 140))
            self.assertEqual(len(captured), 1)
            image, rect, _, action = captured[0]
            self.assertEqual(action, "ai")
            self.assertEqual(rect.topLeft(), QPoint(-610, 140))
            self.assertEqual(image.size(), rect.size())
            self.assertFalse(overlay.isVisible())
            prewarm.assert_not_called()
            overlay.deleteLater()

    def test_command_and_controller_route_preserve_source_without_history(self):
        controller = main.LumiPinController.__new__(main.LumiPinController)
        controller.config = self.config
        controller.dock = QWidget()
        controller._should_restore_dock = False
        with patch.object(controller, "start_capture_with_delay") as capture:
            controller.execute_command("capture-ai")
        capture.assert_called_once_with(delay_ms=120, auto_ai=True)
        with patch("screenshot_ai_dialog.ScreenshotAIDialog", return_value=self.dialog), \
                patch.object(self.dialog, "activateWindow"), patch.object(self.dialog, "raise_"), \
                patch.object(self.config, "save_history_record") as save:
            controller._on_capture_completed(self.image, QRect(10, 20, 100, 100), [], "ai")
        self.assertEqual(self.dialog._lumipin_source_rect, QRect(10, 20, 100, 100))
        save.assert_not_called()
        controller.dock.deleteLater()
        from action_registry import ACTIONS
        self.assertTrue(any(a.id == "ai.capture" and a.value == "capture-ai" for a in ACTIONS))
        self.assertIn("capture-ai", main.CLI_COMMANDS)
        self.assertEqual(main._parse_cli_command(["main.py", "--capture-ai"]), "capture-ai")


if __name__ == "__main__":
    unittest.main()
