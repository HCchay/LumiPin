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
from PyQt5.QtGui import QImage, QColor, QInputMethodEvent, QPalette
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
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["reasoning"]["summary"], "auto")
        without = ai.build_payload("image", "分析", [], ai.DEFAULT_MODEL, reasoning_summary=False)
        self.assertNotIn("summary", without["reasoning"])
        custom = ai.build_payload("image", "分析", [], "custom-vision")
        self.assertNotIn("reasoning", custom)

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
        cls.complete_stream = threading.Event()
        cls.close_stream = threading.Event()
        cls.allow_reply = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                if self.path.startswith("/stream"):
                    self.send_stream()
                    return
                if self.path == "/slow":
                    time.sleep(.25)
                elif self.path == "/wait-response":
                    cls.allow_reply.wait(2)
                status = 429 if self.path == "/quota" else (302 if self.path == "/redirect" else 200)
                data = b"invalid" if self.path == "/invalid" else json.dumps(response(self.path)).encode()
                if self.path == "/summary-denied":
                    status = 403
                    data = b'{"error":{"param":"reasoning.summary","message":"fixture private detail"}}'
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

            def send_stream(self):
                def event(kind, **fields):
                    data = json.dumps(dict(type=kind, **fields), ensure_ascii=False)
                    return f"event: {kind}\r\ndata: {data}\r\n\r\n".encode("utf-8")

                first = (event("response.created")
                         + event("response.queued")
                         + event("response.in_progress")
                         + event("response.output_item.added", item={"type": "reasoning"})
                         + event("response.reasoning_text.delta", delta="内部内容")
                         + event("response.reasoning_summary_text.delta", delta="先观察画面", summary_index=0)
                         + event("response.reasoning_summary_text.done", text="观察画面后确认组件", summary_index=0)
                         + event("response.reasoning_summary_part.done", summary_index=0,
                                 part={"type": "summary_text", "text": "观察画面后确认组件"})
                         + event("response.reasoning_summary_part.done", summary_index=1,
                                 part={"type": "summary_text", "text": "核对字段"})
                         + event("response.output_text.delta", delta="回答第一句"))
                data = response("完整回答")
                data["output"].insert(0, {"type": "reasoning", "summary": [{"type": "summary_text", "text": "完整摘要"}]})
                last = event("response.completed", response=data) if self.path != "/stream-disconnected" else b""
                ongoing = []
                if self.path == "/stream-active":
                    ongoing = [event("response.output_text.delta", delta=f"第 {i + 2} 句") for i in range(8)]
                tail = b"\n" if self.path == "/stream-open" else b""
                length = len(first) + sum(map(len, ongoing)) + len(last) + len(tail)
                if self.path == "/stream-disconnected":
                    length += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                try:
                    split = first.index("观".encode("utf-8")) + 1
                    self.wfile.write(first[:split])
                    self.wfile.flush()
                    time.sleep(.03)
                    self.wfile.write(first[split:])
                    self.wfile.flush()
                    for fragment in ongoing:
                        time.sleep(.07)
                        self.wfile.write(fragment)
                        self.wfile.flush()
                    if self.path == "/stream":
                        cls.complete_stream.wait(2)
                    if last:
                        self.wfile.write(last)
                        self.wfile.flush()
                    if tail:
                        cls.close_stream.wait(2)
                        self.wfile.write(tail)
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

    def start(self, path, payload=None):
        with patch.object(ai, "ENDPOINT", f"http://127.0.0.1:{self.server.server_port}{path}"):
            self.request.start(ai.AISettings("test-only"), payload or {"test": True})

    def test_success(self):
        self.start("/ok")
        wait_until(lambda: self.answers)
        self.assertEqual(self.answers, ["/ok"])
        self.assertFalse(self.errors)

    def test_streaming_releases_public_summary_and_text_before_completion(self):
        self.complete_stream.clear()
        deltas, summaries, phases = [], [], []
        self.request.answer_delta.connect(deltas.append)
        self.request.summary_changed.connect(summaries.append)
        self.request.phase_changed.connect(phases.append)
        self.start("/stream", {"reasoning": {"summary": "auto"}})
        try:
            wait_until(lambda: deltas)
            self.assertEqual(deltas, ["回答第一句"])
            self.assertEqual(summaries, ["先观察画面", "观察画面后确认组件", "观察画面后确认组件\n\n核对字段"])
            self.assertEqual(phases[-4:], [ai.AIPhase.ACCEPTED, ai.AIPhase.QUEUED,
                                           ai.AIPhase.ANALYZE, ai.AIPhase.REASON])
            self.assertFalse(self.answers)
        finally:
            self.complete_stream.set()
        wait_until(lambda: self.answers)
        self.assertEqual(self.answers, ["完整回答"])
        self.assertEqual(summaries[-1], "完整摘要")

    def test_upload_reports_waiting_before_any_server_data(self):
        self.allow_reply.clear()
        phases = []
        self.request.phase_changed.connect(phases.append)
        self.start("/wait-response")
        try:
            wait_until(lambda: phases)
            self.assertEqual(phases, [ai.AIPhase.WAIT])
            self.assertFalse(self.answers)
        finally:
            self.allow_reply.set()
        wait_until(lambda: self.answers)

    def test_streaming_does_not_show_unrequested_summary(self):
        self.complete_stream.set()
        summaries = []
        self.request.summary_changed.connect(summaries.append)
        self.start("/stream")
        wait_until(lambda: self.answers)
        self.assertEqual(self.answers, ["完整回答"])
        self.assertFalse(summaries)

    def test_streaming_disconnect_does_not_commit_partial_reply(self):
        self.start("/stream-disconnected")
        wait_until(lambda: self.errors)
        self.assertFalse(self.answers)
        self.assertIn("中断开", self.errors[0])

    def test_active_stream_can_finish_after_initial_idle_timeout(self):
        self.request.timer.setInterval(300)
        self.start("/stream-active")
        wait_until(lambda: self.answers or self.errors)
        self.assertFalse(self.errors)
        self.assertEqual(self.answers, ["完整回答"])

    def test_active_stream_has_an_overall_deadline(self):
        self.request.deadline.setInterval(300)
        self.start("/stream-active")
        wait_until(lambda: self.errors)
        self.assertFalse(self.answers)
        self.assertIsNone(self.request.reply)
        self.assertIn("生成耗时过长", self.errors[0])

    def test_stream_success_does_not_wait_for_connection_close(self):
        self.close_stream.clear()
        self.start("/stream-open")
        try:
            wait_until(lambda: self.answers, timeout=1)
            self.assertEqual(self.answers, ["完整回答"])
            self.assertIsNone(self.request.reply)
            self.assertFalse(self.errors)
        finally:
            self.close_stream.set()

    def test_summary_only_rejection_offers_retry_without_exposing_error_body(self):
        unavailable = []
        self.request.summary_unavailable.connect(lambda: unavailable.append(True))
        self.start("/summary-denied", {"reasoning": {"summary": "auto"}})
        wait_until(lambda: unavailable)
        self.assertFalse(self.answers or self.errors)
        self.start("/summary-denied", {"reasoning": {"effort": "low"}})
        wait_until(lambda: self.errors)
        self.assertEqual(unavailable, [True])
        self.assertNotIn("fixture private detail", self.errors[0])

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

    @patch('main.startup_manager.launch_arguments')
    def test_restart_keeps_preedit_draft_and_stream_until_resolved(self, launch):
        controller = Mock(reference_board=None, pin_windows=[], _quit_pending=False)
        controller._capture_in_progress.return_value = False
        controller.search.defer_quit_for_saves.return_value = False
        question = self.dialog.question
        question.inputMethodEvent(QInputMethodEvent('ni', []))
        main.LumiPinController.quit_app(controller, restart=True)
        self.assertTrue(question.is_composing())
        controller.app.quit.assert_not_called()
        question.inputMethodEvent(QInputMethodEvent())
        question.setPlainText('未发送的问题')
        self.dialog.showMinimized()
        main.LumiPinController.quit_app(controller, restart=True)
        self.assertEqual(question.toPlainText(), '未发送的问题')
        controller.app.quit.assert_not_called()
        self.dialog.showNormal()
        self.dialog.ask()
        wait_until(lambda: self.send.called)
        main.LumiPinController.quit_app(controller, restart=True)
        self.assertTrue(self.dialog.busy)
        controller.app.quit.assert_not_called()
        launch.assert_not_called()
        self.dialog.request.succeeded.emit('已回答')
        main.LumiPinController.quit_app(controller, restart=True)
        controller.app.quit.assert_called_once()

    def test_preset_question_and_followup_keep_context(self):
        self.send.assert_not_called()
        self.assertEqual([button.text() for button in self.dialog.preset_buttons], ["解释报错", "解释组件功能"])
        QTest.mouseClick(self.dialog.preset_buttons[1], Qt.LeftButton)
        wait_until(lambda: self.send.called)
        payload = self.send.call_args.args[1]
        self.assertTrue(any(part["type"] == "input_image" for part in payload["input"][0]["content"]))
        self.assertIn("各组件的用途", payload["input"][-1]["content"])
        self.assertIn("当前设置的影响", payload["input"][-1]["content"])
        self.dialog.request.succeeded.emit("Interactable 控制按钮是否可交互。")
        self.assertFalse(self.dialog.busy)
        self.dialog.question.setPlainText("关闭后呢？")
        QTest.keyClick(self.dialog.question, Qt.Key_Return, Qt.ControlModifier)
        wait_until(lambda: self.send.call_count == 2)
        payload = self.send.call_args.args[1]
        self.assertEqual(payload["input"][-2]["content"], "Interactable 控制按钮是否可交互。")
        self.assertEqual(payload["input"][-1]["content"], "关闭后呢？")

    def test_small_work_area_keeps_answer_and_controls_separate_and_usable(self):
        area = QRect(0, 0, 400, 300)
        with patch('window_layout.dialog_work_area', return_value=area):
            self.dialog.hide()
            self.dialog.show()
            APP.processEvents()
            controls = (self.dialog.model_choice, self.dialog.summary_choice, self.dialog.answer,
                        self.dialog.question, self.dialog.copy_button, self.dialog.stop_button, self.dialog.send_button)
            rects = [QRect(control.mapTo(self.dialog, QPoint()), control.size()) for control in controls]
            self.assertTrue(area.contains(self.dialog.geometry()), self.dialog.geometry())
            self.assertTrue(all(self.dialog.rect().contains(rect) for rect in rects), rects)
            self.assertFalse(any(a.intersects(b) for index, a in enumerate(rects) for b in rects[index + 1:]), rects)
            scroll = self.dialog.tools_scroll
            model = self.dialog.model_choice
            self.assertTrue(scroll.viewport().rect().contains(QRect(model.mapTo(scroll.viewport(), QPoint()), model.size())))
            self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
            scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
            preset = self.dialog.preset_buttons[-1]
            self.assertTrue(scroll.viewport().rect().contains(QRect(preset.mapTo(scroll.viewport(), QPoint()), preset.size())))
            self.dialog.question.setPlainText("解释组件")
            QTest.mouseClick(self.dialog.send_button, Qt.LeftButton)
            wait_until(lambda: self.send.called)
            self.dialog.request.answer_delta.emit("正在生成的回答")
            self.assertIn("正在生成的回答", self.dialog.answer.toPlainText())
            QTest.mouseClick(self.dialog.stop_button, Qt.LeftButton)
            self.assertFalse(self.dialog.busy)

    def test_compact_retry_layout_keeps_input_and_answer_apart(self):
        dialog = self.dialog

        def check_controls():
            APP.processEvents()
            controls = (dialog.tools_scroll, dialog.status, dialog.elapsed_label, dialog.answer,
                        dialog.question, dialog.copy_button, dialog.stop_button, dialog.send_button,
                        dialog.retry_button, dialog.retry_without_summary, dialog.settings_button)
            rects = [QRect(c.mapTo(dialog, QPoint()), c.size()) for c in controls if c.isVisible()]
            self.assertTrue(all(dialog.rect().contains(r) for r in rects), rects)
            self.assertFalse(any(a.intersects(b) for i, a in enumerate(rects) for b in rects[i+1:]), rects)
            self.assertGreaterEqual(dialog.question.viewport().height(), dialog.question.fontMetrics().height())
            self.assertGreater(dialog.question.y() - dialog.answer.geometry().bottom(), 1)

        for width, height in ((400, 300), (379, 285), (320, 300), (320, 240)):
            area = QRect(0, 0, width, height)
            with self.subTest(area=area), patch('window_layout.dialog_work_area', return_value=area):
                dialog.hide()
                dialog.show()
                dialog.question.setPlainText('保留草稿')
                dialog.ask('原始问题')
                wait_until(lambda: self.send.called)
                dialog.request.answer_delta.emit('第一段')
                check_controls()
                self.assertEqual(dialog.copy_button.text(), '复制当前回答')
                dialog.stop()
                check_controls()
                self.assertEqual(dialog.copy_button.text(), '复制未完成回答')
                QTest.mouseClick(dialog.retry_button, Qt.LeftButton)
                dialog.request.summary_unavailable.emit()
                check_controls()
                QTest.mouseClick(dialog.retry_without_summary, Qt.LeftButton)
                dialog.request.failed.emit('网络无法连接，请确认你的网络连接正常，然后再试一次。')
                check_controls()
                self.assertEqual(dialog.question.toPlainText(), '保留草稿')
                self.assertTrue(area.contains(dialog.geometry()))

    def test_translucent_selection_keeps_readable_text_when_theme_changes(self):
        settings = ScreenshotAISettingsDialog(self.config, self.dialog, focus_model=True)
        settings.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(settings.deleteLater)
        settings.show()
        for dark in (False, True, False):
            with self.subTest(dark=dark), patch('pro_features.is_dark_mode', return_value=dark):
                self.dialog.refresh_hud_theme()
                settings.refresh_hud_theme()
                APP.processEvents()
                for editor in (settings.model, self.dialog.question, self.dialog.answer):
                    palette = editor.palette()
                    self.assertLess(palette.color(QPalette.Highlight).alpha(), 128)
                    self.assertEqual(palette.color(QPalette.HighlightedText), palette.color(QPalette.Text))
                    self.assertEqual(palette.color(QPalette.HighlightedText).lightness() > 128, dark)

    def test_small_work_area_keeps_settings_header_and_save_accessible(self):
        area = QRect(0, 0, 400, 300)
        settings = ScreenshotAISettingsDialog(self.config, self.dialog, focus_model=True)
        settings.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(settings.deleteLater)
        with patch('window_layout.dialog_work_area', return_value=area):
            settings.show()
            APP.processEvents()
            self.assertTrue(area.contains(settings.geometry()), settings.geometry())
            save = next(button for button in settings.findChildren(main.RecorderVectorButton) if button.text() == '保存')
            self.assertTrue(settings.rect().contains(QRect(save.mapTo(settings, QPoint()), save.size())))
            viewport = settings.form_scroll.viewport()
            self.assertTrue(viewport.rect().contains(QRect(settings.model.mapTo(viewport, QPoint()), settings.model.size())))
            QTest.keyClicks(settings.model, 'invalid model')
            QTest.mouseClick(save, Qt.LeftButton)
            self.assertTrue(settings.isVisible())
            self.assertIn('不应含空格', settings.status.text())
            self.assertTrue(viewport.rect().contains(QRect(settings.status.mapTo(viewport, QPoint()), settings.status.size())))
            settings.form_scroll.reveal(settings.model)
            settings.model.selectAll()
            QTest.keyClicks(settings.model, 'custom-test-model')
            QTest.mouseClick(save, Qt.LeftButton)
            self.assertEqual(self.config.get('ScreenshotAI.Model'), 'custom-test-model')
            self.assertFalse(settings.isVisible())

    def test_model_selection_and_stream_preview_keep_summary_out_of_history_payload(self):
        model = "gpt-6.2-sol"
        self.dialog.model_choice.setCurrentIndex(self.dialog.model_choice.findData(model))
        self.assertEqual(ConfigManager(self.tmp.name).get("ScreenshotAI.Model"), model)
        self.dialog.ask("组件功能？")
        wait_until(lambda: self.send.called)
        self.assertFalse(self.dialog.model_choice.isEnabled())
        self.assertFalse(self.dialog.summary_choice.isEnabled())
        self.assertEqual(self.send.call_args.args[1]["model"], model)
        self.assertEqual(self.dialog.status.text(), "正在发送请求…")
        self.dialog.request.phase_changed.emit(ai.AIPhase.ANALYZE)
        self.assertEqual(self.dialog.status.text(), "正在分析…")
        self.dialog.request.summary_changed.emit("先识别**组件**。")
        self.assertEqual(self.dialog.status.text(), "正在返回推理摘要…")
        self.assertIn("先识别组件", self.dialog.answer.toPlainText())
        self.dialog.request.answer_delta.emit("部分答案")
        self.assertEqual(self.dialog.status.text(), "正在生成回答…")
        shown = self.dialog.answer.toPlainText()
        self.assertIn("部分答案", shown)
        self.assertIn("推理摘要", shown)
        self.assertIn("先识别组件", shown)
        self.assertEqual(self.dialog.turns, [])
        self.dialog.request.summary_changed.emit("最终摘要")
        self.dialog.request.succeeded.emit("完整答案")
        self.assertIn("最终摘要", self.dialog.answer.toPlainText())
        self.assertNotIn("部分答案", self.dialog.answer.toPlainText())
        self.assertTrue(self.dialog.model_choice.isEnabled())
        self.assertTrue(self.dialog.summary_choice.isEnabled())
        self.dialog.ask("继续")
        self.dialog.request.answer_delta.emit("另一段未完成的答案")
        wait_until(lambda: "另一段未完成" in self.dialog.answer.toPlainText())
        QTest.mouseClick(self.dialog.stop_button, Qt.LeftButton)
        self.assertIn("另一段未完成", self.dialog.answer.toPlainText())
        self.assertIn("完整答案", self.dialog.answer.toPlainText())
        self.assertIn("已停止", self.dialog.answer.toPlainText())
        self.assertEqual(self.dialog.turns, [("组件功能？", "完整答案")])
        with patch.object(QApplication, "clipboard") as clipboard:
            self.assertEqual(self.dialog.copy_button.text(), "复制未完成回答")
            QTest.mouseClick(self.dialog.copy_button, Qt.LeftButton)
            clipboard.return_value.setText.assert_called_once_with("另一段未完成的答案")
        QTest.mouseClick(self.dialog.send_button, Qt.LeftButton)
        self.assertNotIn("另一段未完成", self.dialog.answer.toPlainText())
        payload = self.send.call_args.args[1]
        self.assertEqual(payload['input'][-2]['content'], "完整答案")
        sent = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("最终摘要", sent)
        self.assertNotIn("另一段未完成", sent)

    def test_switching_models_labels_each_turn_without_changing_followup_context(self):
        choice = self.dialog.model_choice
        choice.setCurrentIndex(choice.findData("gpt-6.2-astra"))
        self.dialog.ask("解释按钮")
        wait_until(lambda: self.send.called)
        self.assertIn("GPT-6.2 Astra", self.dialog.answer.toPlainText())
        self.dialog.request.succeeded.emit("这是一次点击交互。")

        choice.setCurrentIndex(choice.findData("gpt-6.2-sol"))
        self.dialog.ask("怎么使用？")
        self.dialog.request.succeeded.emit("可通过鼠标或键盘触发。")
        shown = self.dialog.answer.toPlainText()
        self.assertLess(shown.index("GPT-6.2 Astra"), shown.index("GPT-6.2 Sol"))
        payload = self.send.call_args.args[1]
        self.assertEqual(payload["model"], "gpt-6.2-sol")
        self.assertEqual(payload["input"][-2]["content"], "这是一次点击交互。")

    def test_summary_toggle_applies_to_next_request_and_persists(self):
        self.dialog.summary_choice.click()
        self.assertFalse(ConfigManager(self.tmp.name).get("ScreenshotAI.ReasoningSummary"))
        self.dialog.ask("只要答案")
        wait_until(lambda: self.send.called)
        self.assertNotIn("summary", self.send.call_args.args[1]["reasoning"])

    def test_quick_preferences_rollback_on_failed_save_and_do_not_leak_into_next_save(self):
        dialog = self.dialog
        self.config.set('ScreenshotAI.Model', 'gpt-6-test-custom')
        dialog._load_preferences()
        dialog.question.setPlainText('待发送的问题')
        with patch.object(self.config, 'save', return_value=False) as save:
            choice = dialog.model_choice
            choice.setCurrentIndex(choice.findData('gpt-6.2-sol'))
            self.assertEqual(choice.currentData(), 'gpt-6-test-custom')
            self.assertEqual(choice.toolTip(), 'gpt-6-test-custom')
            self.assertIn('保存失败', dialog.status.text())
            dialog.summary_choice.click()
            self.assertTrue(dialog.summary_choice.isChecked())
            self.assertIn('保存失败', dialog.status.text())
            self.assertEqual(save.call_count, 2)
        self.assertTrue(self.config.save())
        disk = ConfigManager(self.tmp.name)
        self.assertEqual(ai.load_settings(disk).model, 'gpt-6-test-custom')
        self.assertIsNone(disk.get('ScreenshotAI.LastCustomModel'))
        self.assertTrue(ai.load_settings(disk).reasoning_summary)
        self.assertEqual(dialog.question.toPlainText(), '待发送的问题')
        self.send.assert_not_called()
        dialog.ask()
        wait_until(lambda: self.send.called)
        payload = self.send.call_args.args[1]
        self.assertEqual(payload['model'], 'gpt-6-test-custom')
        self.assertIn('summary', payload['reasoning'])

    def test_cancel_settings_keeps_the_window_model_summary_and_interrupted_question(self):
        dialog = self.dialog
        dialog.ask('原问题')
        wait_until(lambda: self.send.called)
        dialog.question.insertPlainText('草稿')
        dialog.request.failed.emit('网络连接失败')
        other = ScreenshotAIDialog(QImage(), self.config, source_text='另一个窗口')
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.close)
        other.model_choice.setCurrentIndex(other.model_choice.findData('gpt-6.2-sol'))
        other.summary_choice.click()
        seen = []

        def cancel(settings):
            seen.append((settings.model.text(), settings.summary.isChecked()))
            return 0

        with patch.object(ScreenshotAISettingsDialog, 'exec_', autospec=True, side_effect=cancel):
            dialog.configure()
            QTest.keyClick(dialog.model_choice, Qt.Key_End)
        self.assertEqual(seen, [(ai.DEFAULT_MODEL, True)] * 2)
        self.assertEqual(dialog.model_choice.currentData(), ai.DEFAULT_MODEL)
        self.assertTrue(dialog.summary_choice.isChecked())
        self.assertIn('网络连接失败', dialog.status.text())
        self.assertTrue(dialog.retry_button.isVisible())
        self.assertEqual(dialog.question.toPlainText(), '草稿')
        dialog.retry_button.click()
        self.assertEqual(self.send.call_args.args[1]['model'], ai.DEFAULT_MODEL)
        self.assertIn('summary', self.send.call_args.args[1]['reasoning'])
        latest = ai.load_settings(ConfigManager(self.tmp.name))
        self.assertEqual(latest.model, 'gpt-6.2-sol')
        self.assertFalse(latest.reasoning_summary)

    def test_settings_change_only_edited_fields_across_windows(self):
        dialog = self.dialog
        self.config.set('ScreenshotAI.Model', 'newer-custom')
        self.config.set('ScreenshotAI.ReasoningSummary', False)

        def update_key(settings):
            settings.key.setText('updated-test-key')
            settings._save()
            return settings.result()

        with patch.object(ScreenshotAISettingsDialog, 'exec_', autospec=True, side_effect=update_key):
            dialog.configure()
        latest = ai.load_settings(ConfigManager(self.tmp.name))
        self.assertEqual(latest.model, 'newer-custom')
        self.assertFalse(latest.reasoning_summary)
        self.assertEqual(dialog.model_choice.currentData(), ai.DEFAULT_MODEL)
        self.assertTrue(dialog.summary_choice.isChecked())
        dialog.ask('测试')
        wait_until(lambda: self.send.called)
        self.assertEqual(self.send.call_args.args[0].api_key, 'updated-test-key')
        self.assertEqual(self.send.call_args.args[1]['model'], ai.DEFAULT_MODEL)
        self.assertIn('summary', self.send.call_args.args[1]['reasoning'])

    def test_account_switch_while_preparing_image_waits_for_explicit_retry(self):
        dialog = self.dialog
        started, resume = threading.Event(), threading.Event()

        def encode(image, cancel):
            started.set()
            if not resume.wait(3):
                raise TimeoutError('测试没有释放图片编码')
            return ai.encode_image(image, cancel)

        with patch('screenshot_ai_dialog.encode_image', side_effect=encode):
            dialog.ask('原问题')
            try:
                wait_until(started.is_set)
                dialog.question.setPlainText('下一问')
                self.config.set('ScreenshotAI.ApiKey', 'other-test-account')
            finally:
                resume.set()
            wait_until(lambda: not dialog.task.busy)
        self.send.assert_not_called()
        self.assertFalse(dialog.busy)
        self.assertIn('密钥', dialog.status.text())
        self.assertNotIn('other-test-account', dialog.status.text())
        self.assertEqual(dialog.question.toPlainText(), '下一问')
        self.assertEqual(dialog.turns, [])
        dialog.retry_button.click()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args[0].api_key, 'other-test-account')
        self.assertEqual(self.send.call_args.args[1]['input'][-1]['content'], '原问题')

    def test_skip_summary_matches_checkbox_for_this_model_only_and_can_reenable(self):
        dialog = self.dialog
        dialog.ask('解释')
        wait_until(lambda: self.send.called)
        dialog.request.summary_unavailable.emit()
        dialog.retry_without_summary.click()
        self.assertFalse(dialog.summary_choice.isChecked())
        self.assertNotIn('summary', self.send.call_args.args[1]['reasoning'])
        dialog.request.succeeded.emit('结果')

        def no_changes(settings):
            settings._save()
            return settings.result()

        with patch.object(ScreenshotAISettingsDialog, 'exec_', autospec=True, side_effect=no_changes):
            dialog.configure()
        self.assertFalse(dialog.summary_choice.isChecked())
        choice = dialog.model_choice
        choice.setCurrentIndex(choice.findData('gpt-6.2-astra'))
        self.assertTrue(dialog.summary_choice.isChecked())
        choice.setCurrentIndex(choice.findData(ai.DEFAULT_MODEL))
        self.assertFalse(dialog.summary_choice.isChecked())
        self.assertTrue(ai.load_settings(ConfigManager(self.tmp.name)).reasoning_summary)
        self.config.set('ScreenshotAI.ReasoningSummary', False)
        dialog.summary_choice.click()
        self.assertTrue(ai.load_settings(ConfigManager(self.tmp.name)).reasoning_summary)
        dialog.ask('继续')
        self.assertIn('summary', self.send.call_args.args[1]['reasoning'])

    def test_legacy_custom_model_stays_in_dropdown_after_switching(self):
        custom = "custom-vision-model"
        self.config.set("ScreenshotAI.Model", custom)
        self.dialog._load_preferences()
        self.assertEqual(self.dialog.model_choice.currentData(), custom)
        self.assertFalse(self.dialog.summary_choice.isEnabled())
        self.assertFalse(self.dialog.summary_choice.isChecked())
        self.assertIn("摘要", self.dialog.summary_choice.toolTip())
        self.dialog.model_choice.setCurrentIndex(self.dialog.model_choice.findData(ai.DEFAULT_MODEL))
        self.assertTrue(self.dialog.summary_choice.isEnabled())
        self.assertTrue(self.dialog.summary_choice.isChecked())
        self.assertEqual(ConfigManager(self.tmp.name).get("ScreenshotAI.LastCustomModel"), custom)
        self.dialog._load_preferences()
        self.assertEqual(self.dialog.model_choice.currentData(), ai.DEFAULT_MODEL)
        self.assertGreaterEqual(self.dialog.model_choice.findData(custom), 0)

    def test_custom_model_entry_opens_settings_and_selects_saved_model(self):
        def save_model(settings):
            self.assertEqual(settings.model.selectedText(), ai.DEFAULT_MODEL)
            settings.model.setText("custom-vision-model")
            settings._save()
            return settings.result()

        choice = self.dialog.model_choice
        with patch.object(ScreenshotAISettingsDialog, "exec_", autospec=True, side_effect=save_model):
            QTest.keyClick(choice, Qt.Key_End)
        self.assertEqual(choice.currentData(), "custom-vision-model")
        self.assertEqual(ConfigManager(self.tmp.name).get("ScreenshotAI.Model"), "custom-vision-model")
        self.dialog.ask("分析截图")
        wait_until(lambda: self.send.called)
        self.assertEqual(self.send.call_args.args[1]["model"], "custom-vision-model")

    def test_progress_shows_elapsed_time_and_indicates_when_no_summary_returns(self):
        self.dialog.turns.append(("前一个问题", "已完成的上一轮"))
        with patch.object(self.dialog, "elapsed") as elapsed:
            elapsed.elapsed.return_value = 0
            self.dialog.ask("解释截图")
            self.assertTrue(self.dialog.progress_timer.isActive())
            self.assertTrue(self.dialog.elapsed_label.isVisible())
            self.assertEqual(self.dialog.elapsed_label.text(), "已用 0 秒")
            wait_until(lambda: self.send.called)
            self.dialog.request.phase_changed.emit(ai.AIPhase.WAIT)
            with patch.object(QApplication, "clipboard") as clipboard:
                self.dialog.copy_answer()
                clipboard.return_value.setText.assert_called_once_with("已完成的上一轮")
            elapsed.elapsed.return_value = 2400
            self.dialog.progress_timer.timeout.emit()
            self.assertEqual(self.dialog.status.text(), "已发送，等待模型响应…")
            self.assertEqual(self.dialog.elapsed_label.text(), "已用 2 秒")
            wait_until(lambda: "发送 → 等待响应" in self.dialog.answer.toPlainText())
            self.assertNotIn("分析", self.dialog.answer.toPlainText())
            self.dialog.request.phase_changed.emit(ai.AIPhase.QUEUED)
            self.dialog.request.phase_changed.emit(ai.AIPhase.ANALYZE)
            self.dialog.request.phase_changed.emit(ai.AIPhase.ANALYZE)
            self.dialog.request.answer_delta.emit("回答的一部分")
            self.assertIn("排队 → 分析 → 生成回答", self.dialog.answer.toPlainText())
            self.dialog.request.succeeded.emit("完整回答")
        self.assertFalse(self.dialog.progress_timer.isActive())
        self.assertEqual(self.dialog.elapsed_label.text(), "已用 2 秒")
        self.assertIn("本次未返回推理摘要", self.dialog.status.text())
        self.assertIn("生成过程　准备图片 → 发送 → 等待响应 → 排队 → 分析 → 生成回答 → 完成（2 秒）",
                      self.dialog.answer.toPlainText())
        self.dialog.ask("继续追问")
        messages = self.send.call_args.args[1]["input"]
        self.assertEqual(messages[-2]["content"], "完整回答")
        self.assertNotIn("生成过程", json.dumps(messages, ensure_ascii=False))

    def test_stream_and_completion_keep_the_selected_answer_copyable(self):
        self.dialog.ask("解释界面")
        wait_until(lambda: self.send.called)
        view = self.dialog.answer
        first = "在属性面板中检查 **Interactable** 是否启用。"
        self.dialog.request.answer_delta.emit(first)
        selection = view.document().find("Interactable")
        view.setTextCursor(selection)

        rest = "\n\n最后返回预览页验证 Interactable。"
        self.dialog.request.answer_delta.emit(rest)
        wait_until(lambda: "返回预览页" in view.toPlainText())
        self.assertEqual(view.createMimeDataFromSelection().text(), "Interactable")
        self.assertEqual(view.textCursor().block().text(), "在属性面板中检查 Interactable 是否启用。")

        with patch.object(self.dialog.question, "setFocus") as focus:
            self.dialog.request.succeeded.emit(first + rest)
            focus.assert_not_called()
        self.assertEqual(view.createMimeDataFromSelection().text(), "Interactable")
        self.assertEqual(view.textCursor().block().text(), "在属性面板中检查 Interactable 是否启用。")
        self.assertFalse(self.dialog.busy)

    def test_copy_follows_current_stream_and_selected_text_without_resetting_progress(self):
        dialog = self.dialog
        dialog.ask('解释组件')
        wait_until(lambda: self.send.called)
        dialog.request.succeeded.emit('上轮答案')
        dialog.ask('如何配置？')
        with patch.object(QApplication, 'clipboard') as clipboard:
            copy = clipboard.return_value.setText
            self.assertIn('上', dialog.copy_button.text())
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            copy.assert_called_with('上轮答案')
            dialog.request.answer_delta.emit('启用 **Interactable**')
            dialog.request.answer_delta.emit(' 才可点击。')
            status = dialog.status.text()
            self.assertIn('当前', dialog.copy_button.text())
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            copy.assert_called_with('启用 **Interactable** 才可点击。')
            dialog.answer.setTextCursor(dialog.answer.document().find('Interactable'))
            self.assertIn('选中', dialog.copy_button.text())
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            copy.assert_called_with('Interactable')
            self.assertEqual(status, dialog.status.text())
            self.assertTrue(dialog.busy)
            dialog.request.succeeded.emit('启用 **Interactable** 才可点击。')
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            copy.assert_called_with('Interactable')
            cursor = dialog.answer.textCursor()
            cursor.clearSelection()
            dialog.answer.setTextCursor(cursor)
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            copy.assert_called_with('启用 **Interactable** 才可点击。')

    def test_copy_moves_from_summary_to_current_answer_and_uses_raw_markdown(self):
        dialog = self.dialog
        dialog.ask('解释组件')
        wait_until(lambda: self.send.called)
        self.assertFalse(dialog.copy_button.isEnabled())
        with patch.object(QApplication, 'clipboard') as clipboard:
            dialog.request.summary_changed.emit('检查 **Button**')
            self.assertTrue(dialog.copy_button.isEnabled())
            self.assertIn('摘要', dialog.copy_button.text())
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            clipboard.return_value.setText.assert_called_with('检查 **Button**')
            dialog.request.answer_delta.emit('按钮的 `On Click`')
            QTest.mouseClick(dialog.copy_button, Qt.LeftButton)
            clipboard.return_value.setText.assert_called_with('按钮的 `On Click`')
            dialog.stop()
            self.assertEqual(dialog.copy_button.text(), '复制未完成回答')

    def test_preset_keeps_unsent_draft_and_its_undo_history(self):
        dialog = self.dialog
        dialog.question.setPlainText('原草稿')
        dialog.question.insertPlainText('添加内容')
        draft = dialog.question.toPlainText()
        self.assertTrue(dialog.question.document().isUndoAvailable())
        QTest.mouseClick(dialog.preset_buttons[1], Qt.LeftButton)
        wait_until(lambda: self.send.called)
        self.assertNotIn(draft, json.dumps(self.send.call_args.args[1], ensure_ascii=False))
        self.assertEqual(dialog.question.toPlainText(), draft)
        dialog.request.succeeded.emit('组件用途')
        self.assertEqual(dialog.question.toPlainText(), draft)
        dialog.question.undo()
        self.assertEqual(dialog.question.toPlainText(), '原草稿')

    def test_can_prepare_followup_during_generation_without_sending_it_early(self):
        dialog = self.dialog
        dialog.question.setPlainText('第一问')
        QTest.keyClick(dialog.question, Qt.Key_Return, Qt.ControlModifier)
        wait_until(lambda: self.send.called)
        self.assertFalse(dialog.question.isReadOnly())
        self.assertEqual(dialog.question.toPlainText(), '')
        self.assertFalse(dialog.send_button.isEnabled())
        dialog.question.insertPlainText('下一问')
        QTest.keyClick(dialog.question, Qt.Key_Return, Qt.ControlModifier)
        dialog.request.answer_delta.emit('回答')
        dialog.request.succeeded.emit('第一问的回答')
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(dialog.question.toPlainText(), '下一问')
        self.assertEqual(dialog.turns, [('第一问', '第一问的回答')])
        QTest.keyClick(dialog.question, Qt.Key_Return, Qt.ControlModifier)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[1]['input'][-1]['content'], '下一问')

    def test_interruption_preserves_draft_and_can_retry_only_the_sent_question(self):
        dialog = self.dialog
        dialog.ask('原始问题')
        wait_until(lambda: self.send.called)
        dialog.question.setPlainText('留给下一问的内容')
        dialog.request.answer_delta.emit('未完成文字')
        QTest.mouseClick(dialog.stop_button, Qt.LeftButton)
        self.assertEqual(dialog.question.toPlainText(), '留给下一问的内容')
        self.assertTrue(dialog.retry_button.isVisible())
        self.assertIn('原始问题', dialog.answer.toPlainText())
        QTest.mouseClick(dialog.retry_button, Qt.LeftButton)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[1]['input'][-1]['content'], '原始问题')
        dialog.request.succeeded.emit('完整回答')
        self.assertEqual(dialog.question.toPlainText(), '留给下一问的内容')
        self.assertFalse(dialog.retry_button.isVisible())

    def test_composing_keeps_partial_question_local_for_shortcut_and_button(self):
        dialog = self.dialog
        editor = dialog.question
        editor.insertPlainText('这个按钮')
        APP.sendEvent(editor, QInputMethodEvent('zenme', []))
        self.assertFalse(dialog.send_button.isEnabled())
        QTest.keyClick(editor, Qt.Key_Return, Qt.ControlModifier)
        QTest.mouseClick(dialog.send_button, Qt.LeftButton)
        self.assertFalse(dialog.busy)
        self.assertFalse(dialog.task.busy)
        self.assertEqual(editor.toPlainText(), '这个按钮')
        self.assertEqual(editor.textCursor().block().layout().preeditAreaText(), 'zenme')
        self.send.assert_not_called()
        commit = QInputMethodEvent()
        commit.setCommitString('怎么用？')
        APP.sendEvent(editor, commit)
        self.assertTrue(dialog.send_button.isEnabled())
        QTest.keyClick(editor, Qt.Key_Enter, Qt.ControlModifier | Qt.KeypadModifier)
        wait_until(lambda: self.send.called)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args[1]['input'][-1]['content'], '这个按钮怎么用？')

    def test_retry_with_matching_draft_prefix_keeps_chinese_preedit(self):
        dialog = self.dialog
        dialog.ask('解释组件')
        wait_until(lambda: self.send.called)
        dialog.question.insertPlainText('解释组件')
        APP.sendEvent(dialog.question, QInputMethodEvent('de', []))
        dialog.request.failed.emit('网络失败')
        dialog.retry_button.click()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[1]['input'][-1]['content'], '解释组件')
        self.assertEqual(dialog.question.toPlainText(), '解释组件')
        self.assertEqual(dialog.question.textCursor().block().layout().preeditAreaText(), 'de')
        dialog.request.succeeded.emit('完整回答')
        self.assertFalse(dialog.send_button.isEnabled())
        commit = QInputMethodEvent()
        commit.setCommitString('的')
        APP.sendEvent(dialog.question, commit)
        self.assertEqual(dialog.question.toPlainText(), '解释组件的')
        self.assertTrue(dialog.send_button.isEnabled())

    def test_escape_dismisses_preedit_then_stops_stream_without_closing_or_losing_draft(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QKeyEvent
        dialog = self.dialog
        dialog.ask('原问题')
        wait_until(lambda: self.send.called)
        editor = dialog.question
        self.assertIn('Esc', editor.placeholderText())
        editor.insertPlainText('新问题')
        APP.sendEvent(editor, QInputMethodEvent('xia', []))
        dialog.request.answer_delta.emit('已收到的部分')
        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.busy)
        self.assertFalse(editor.textCursor().block().layout().preeditAreaText())
        self.assertEqual(editor.toPlainText(), '新问题')
        self.assertIn('Esc', dialog.stop_button.toolTip())
        self.assertNotIn('Esc', dialog.hud_close_btn.toolTip())
        with patch.object(dialog.request, 'cancel') as cancel:
            QTest.keyClick(dialog.answer, Qt.Key_Escape)
            cancel.assert_called_once()
        APP.sendEvent(editor, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier, '', True))
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.busy)
        self.assertFalse(dialog.progress_timer.isActive())
        self.assertFalse(dialog.preview_timer.isActive())
        self.assertEqual(editor.toPlainText(), '新问题')
        self.assertIn('已收到的部分', dialog.answer.toPlainText())
        self.assertIn('未完成', dialog.answer.toPlainText())
        self.assertTrue(dialog.retry_button.isVisible())
        self.assertEqual(dialog.turns, [])
        self.assertIn('Esc', dialog.hud_close_btn.toolTip())
        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertFalse(dialog.isVisible())

    def test_escape_while_encoding_allows_resend_and_ignores_old_image(self):
        dialog = self.dialog
        started, release = threading.Event(), threading.Event()

        def delayed(image, cancel):
            started.set()
            if not release.wait(4):
                raise TimeoutError('测试没有释放截图准备')
            return 'data:image/png;base64,OLD'

        with patch('screenshot_ai_dialog.encode_image', side_effect=delayed):
            dialog.ask('第一问')
            first = dialog.task.future
            try:
                self.assertTrue(started.wait(2))
                QTest.keyClick(dialog.question, Qt.Key_Escape)
                self.assertFalse(dialog.busy)
                self.assertTrue(dialog.isVisible())
                self.assertEqual(dialog.question.toPlainText(), '第一问')
                self.send.assert_not_called()
                with patch('screenshot_ai_dialog.encode_image', return_value='data:image/png;base64,NEW'):
                    QTest.keyClick(dialog.question, Qt.Key_Return, Qt.ControlModifier)
                    wait_until(lambda: self.send.called)
            finally:
                release.set()
                first.result(timeout=3)
                APP.processEvents()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(dialog.image_url, 'data:image/png;base64,NEW')
        self.assertTrue(dialog.busy)
        dialog.request.succeeded.emit('只保留第二次发送的结果')
        self.assertEqual(dialog.turns, [('第一问', '只保留第二次发送的结果')])

    def test_holding_send_shortcut_cannot_submit_next_question(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QKeyEvent
        dialog = self.dialog
        dialog.ask('第一问')
        wait_until(lambda: self.send.called)
        dialog.question.insertPlainText('下一问草稿')
        dialog.request.succeeded.emit('第一问回答')
        APP.sendEvent(dialog.question, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.ControlModifier, '', True))
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(dialog.question.toPlainText(), '下一问草稿')
        self.assertFalse(dialog.busy)

    def test_closing_busy_question_discards_late_events_and_stops_once(self):
        dialog = self.dialog
        dialog.ask('原问题')
        wait_until(lambda: self.send.called)
        with patch.object(dialog.request, 'cancel', wraps=dialog.request.cancel) as cancel:
            dialog.close()
            cancel.assert_called_once()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.busy)
        self.assertFalse(dialog.pending)
        self.assertFalse(dialog.progress_timer.isActive())
        dialog.request.answer_delta.emit('迟到的片段')
        dialog.request.succeeded.emit('迟到的回答')
        self.assertFalse(dialog.turns)
        self.assertFalse(dialog.preview_timer.isActive())
        dialog.ask('关闭后的残留操作')
        self.assertEqual(self.send.call_count, 1)

    def test_interruption_keeps_uncommitted_chinese_input(self):
        dialog = self.dialog
        dialog.ask('原问题')
        wait_until(lambda: self.send.called)
        APP.sendEvent(dialog.question, QInputMethodEvent('xia', []))
        dialog.request.failed.emit('连接断开')
        self.assertEqual(dialog.question.textCursor().block().layout().preeditAreaText(), 'xia')
        self.assertTrue(dialog.retry_button.isVisible())
        commit = QInputMethodEvent()
        commit.setCommitString('下')
        APP.sendEvent(dialog.question, commit)
        self.assertEqual(dialog.question.toPlainText(), '下')
        self.assertEqual(self.send.call_count, 1)

    def test_model_switch_retries_only_original_question_with_new_model_preferences(self):
        dialog = self.dialog
        dialog.ask('原问题')
        wait_until(lambda: self.send.called)
        dialog.question.setPlainText('新的草稿')
        dialog.request.summary_unavailable.emit()
        choice = dialog.model_choice
        choice.setCurrentIndex(choice.findData('gpt-6.2-astra'))
        self.assertFalse(dialog.retry_without_summary.isVisible())
        self.assertTrue(dialog.retry_button.isVisible())
        QTest.mouseClick(dialog.retry_button, Qt.LeftButton)
        payload = self.send.call_args.args[1]
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(payload['model'], 'gpt-6.2-astra')
        self.assertIn('summary', payload['reasoning'])
        self.assertEqual(payload['input'][-1]['content'], '原问题')
        self.assertEqual(dialog.question.toPlainText(), '新的草稿')

    def test_summary_retry_does_not_submit_edited_draft(self):
        dialog = self.dialog
        dialog.ask('原始问题')
        wait_until(lambda: self.send.called)
        dialog.request.summary_unavailable.emit()
        dialog.question.setPlainText('不应发送的草稿')
        QTest.mouseClick(dialog.retry_without_summary, Qt.LeftButton)
        payload = self.send.call_args.args[1]
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(payload['input'][-1]['content'], '原始问题')
        self.assertNotIn('summary', payload['reasoning'])
        self.assertNotIn('不应发送的草稿', json.dumps(payload, ensure_ascii=False))
        dialog.request.succeeded.emit('已完成')
        self.assertEqual(dialog.question.toPlainText(), '不应发送的草稿')

    def test_completion_keeps_reading_position_when_scrolled_up(self):
        self.dialog.ask("解释图中步骤")
        wait_until(lambda: self.send.called)
        summary = "\n\n".join(f"第 {index} 步的分析" for index in range(35))
        answer = "\n\n".join(f"第 {index} 条建议" for index in range(35))
        self.dialog.request.summary_changed.emit(summary)
        self.dialog.request.answer_delta.emit(answer)
        scroll = self.dialog.answer.verticalScrollBar()
        wait_until(lambda: scroll.maximum() > 250)
        scroll.setValue(25)
        self.dialog.request.succeeded.emit(answer)
        self.assertEqual(scroll.value(), 25)

    def test_completion_preserves_visible_paragraph_when_oldest_turn_is_evicted(self):
        view = self.dialog.answer
        for index in range(ai.MAX_TURNS):
            self.dialog.ask(f"第 {index} 轮问题")
            wait_until(lambda: self.send.call_count == index + 1)
            text = "\n\n".join(f"第 {index} 轮正文，第 {line} 段" for line in range(25))
            self.dialog.request.succeeded.emit(text)

        self.dialog.ask("继续追问")
        self.dialog.request.answer_delta.emit("正在生成第九轮。")
        target = "第 3 轮正文，第 12 段"
        scroll = view.verticalScrollBar()
        cursor = view.document().find(target)
        scroll.setValue(scroll.value() + view.cursorRect(cursor).top() - 34)
        before = view.cursorRect(cursor).top()
        self.assertGreaterEqual(before, 0)
        self.assertLess(before, view.viewport().height())

        self.dialog.request.succeeded.emit("第九轮完成。")
        self.assertNotIn("第 0 轮问题", view.toPlainText())
        self.assertEqual(len(self.dialog.turns), ai.MAX_TURNS)
        after = view.cursorRect(view.document().find(target)).top()
        self.assertAlmostEqual(after, before, delta=2)

    def test_summary_permission_failure_can_retry_same_model_without_summary(self):
        self.dialog.ask("解释一下")
        wait_until(lambda: self.send.called)
        self.dialog.request.summary_unavailable.emit()
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.dialog.retry_without_summary.isVisible())
        QTest.mouseClick(self.dialog.retry_without_summary, Qt.LeftButton)
        self.assertEqual(self.send.call_count, 2)
        before, after = (call.args[1] for call in self.send.call_args_list)
        self.assertEqual(before["model"], after["model"])
        self.assertEqual(before["input"], after["input"])
        self.assertIn("summary", before["reasoning"])
        self.assertNotIn("summary", after["reasoning"])
        self.assertTrue(self.config.get("ScreenshotAI.ReasoningSummary", True))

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
        self.assertEqual(self.dialog.copy_button.accessibleName(), '复制上一轮')
        with patch.object(QApplication, 'clipboard') as clipboard:
            QTest.mouseClick(self.dialog.copy_button, Qt.LeftButton)
            clipboard.return_value.setText.assert_called_once_with("第一个回答")
        self.assertIn("网络失败", self.dialog.status.text())

    def test_disconnected_answer_keeps_all_received_text_and_original_error_visible(self):
        self.dialog.ask("解释这个按钮")
        wait_until(lambda: self.send.called)
        self.dialog.request.summary_changed.emit("先确认按钮的标签。")
        self.dialog.request.answer_delta.emit("按钮用于**提交**")
        self.dialog.request.answer_delta.emit("当前表单。")
        self.dialog.request.failed.emit("回答在生成中断开了，请重新发送。")
        shown = self.dialog.answer.toPlainText()
        self.assertIn("先确认按钮的标签", shown)
        self.assertIn("按钮用于提交当前表单。", shown)
        self.assertIn("未完成", shown)
        self.assertFalse(self.dialog.preview_timer.isActive())
        self.assertFalse(self.dialog.busy)
        self.assertEqual(self.dialog.turns, [])
        with patch.object(QApplication, "clipboard") as clipboard:
            QTest.mouseClick(self.dialog.copy_button, Qt.LeftButton)
            clipboard.return_value.setText.assert_called_once_with("按钮用于**提交**当前表单。")
        self.assertIn("断开", self.dialog.status.text())
        self.dialog.request.answer_delta.emit("迟到的内容")
        self.assertNotIn("迟到的内容", self.dialog.answer.toPlainText())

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
        with patch("config_manager.os.replace", side_effect=PermissionError("test disk failure")):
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
