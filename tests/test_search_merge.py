"""隔离文件与 Qt 事件测试；不注册真实快捷键，不触碰用户截图和正式索引。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "windows")
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sqlite3
import json
from contextlib import closing
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

# 与生产入口一致：先加载 ONNX，再加载 Qt 的 Windows DLL。
import main
from PyQt5.QtCore import QPoint, Qt, QRect
from PyQt5.QtGui import QImage, QColor
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QWidget
from config_manager import ConfigManager
from legacy_import import LEGACY_SEARCH_DATABASE, LEGACY_CONFIG_NAME, LEGACY_VERSION, LEGACY_WATERMARK
from search_core.engine import FileSearchEngine
from search_core.live_index import LiveIndex
from search_service import validate_settings, migrate_search
from search_hub import SearchHub, save_image_atomic
from ui_theme import set_theme_mode

APP = QApplication.instance() or QApplication([])

class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.tmp.name)
        self.store = self.config.history_store
        self.image = QImage(80, 50, QImage.Format_RGB32)
        self.image.fill(QColor("#0071e3"))

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, limit=25):
        return self.store.save(self.image, (0, 0, 80, 50), limit)

    def test_legacy_record_and_search_metadata_roundtrip(self):
        path = self.save()
        self.assertTrue(self.store.update(path, title="登录界面", ocr_text="Player settings", keep=True))
        self.assertEqual(self.store.search("登录 settings")[0]["image_path"], path)
        reopened = ConfigManager(self.tmp.name).history_store.records()[0]
        self.assertTrue(reopened["keep"])
        self.assertEqual(reopened["rect"], [0, 0, 80, 50])
        self.assertFalse(self.store.update(str(Path(self.tmp.name) / "missing.png"), title="none"))

    def test_retention_exempts_kept_and_preserves_external_images(self):
        kept = self.save()
        self.store.update(kept, keep=True)
        discarded = self.save()
        newest = self.save(limit=1)
        self.store.wait_cleanup()
        self.assertTrue(Path(kept).exists())
        self.assertTrue(Path(newest).exists())
        self.assertFalse(Path(discarded).exists())
        external = Path(self.tmp.name) / "external.png"
        self.image.save(str(external))
        (self.store.directory / "external.his.json").write_text(json.dumps({
            "image_path": str(external), "timestamp": 0}), encoding="utf-8")
        self.store.cleanup(0)
        self.assertTrue(external.exists())
        self.assertTrue(Path(kept).exists())

    def test_failed_save_does_not_publish_or_clean_previous(self):
        previous = self.save()
        self.assertEqual(self.store.save(QImage(), (0, 0, 0, 0), 0), "")
        self.assertTrue(Path(previous).exists())
        self.assertEqual(len(self.store.records()), 1)
        self.assertFalse(list(self.store.directory.glob("*.tmp")))

    def test_same_millisecond_capture_and_invalid_metadata(self):
        with patch("history_store.time.time", return_value=1000):
            paths = [self.save() for _ in range(3)]
        self.assertEqual(len(set(paths)), 3)
        (self.store.directory / "broken.his.json").write_text("{")
        (self.store.directory / "array.his.json").write_text("[]")
        self.assertEqual(len(self.store.records()), 3)

class BrandingMigrationTests(unittest.TestCase):
    def test_old_config_migrates_once_without_losing_preferences(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "Config"
            folder.mkdir()
            old = folder / LEGACY_CONFIG_NAME
            data = {"System": {"Version": LEGACY_VERSION, "ThemeMode": "dark"},
                    "Hotkeys": {"Capture": "F6"},
                    "Mark": {"Watermark": {"Text": LEGACY_WATERMARK}},
                    "Search": {"hotkey": "Alt+Space"}, "Custom": {"value": 42}}
            old.write_text(json.dumps(data), encoding="utf-8")
            original = old.read_bytes()
            config = ConfigManager(directory)
            self.assertEqual(config.config_path.name, "LumiPinConfig.json")
            self.assertTrue(config.config_path.exists())
            self.assertEqual(config.get("System.ThemeMode"), "dark")
            self.assertEqual(config.get("Hotkeys.Capture"), "F6")
            self.assertEqual(config.get("Custom.value"), 42)
            self.assertEqual(config.get("Mark.Watermark.Text"), "LumiPin 保密水印")
            self.assertEqual(config.get("System.Version"), "2.5.0.0")
            self.assertEqual(old.read_bytes(), original)
            config.set("Hotkeys.Capture", "F8")
            self.assertEqual(ConfigManager(directory).get("Hotkeys.Capture"), "F8")

    def test_custom_watermark_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "Config"
            folder.mkdir()
            (folder / LEGACY_CONFIG_NAME).write_text(
                json.dumps({"Mark": {"Watermark": {"Text": "项目资料，请勿外传"}}}), encoding="utf-8")
            self.assertEqual(ConfigManager(directory).get("Mark.Watermark.Text"), "项目资料，请勿外传")

    def test_config_write_failure_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config = ConfigManager(directory)
            original = config.config_path.read_bytes()
            with patch("config_manager.os.replace", side_effect=OSError("test disk failure")), patch("builtins.print"):
                config.set("Hotkeys.Capture", "F8")
            self.assertEqual(config.config_path.read_bytes(), original)
            self.assertFalse(list(config.config_dir.glob("*.tmp")))


class CoreTests(unittest.TestCase):
    def test_event_number_finds_matching_names_and_related_files_in_folder(self):
        folder = self.root/'Event168'
        folder.mkdir()
        asset = folder/'背景.png'
        asset.write_bytes(b'fixture')
        named = self.root/'Event168Main.prefab'
        named.touch()
        unrelated = self.root/'Event169.prefab'
        unrelated.touch()
        self.live.sync_paths([str(folder), str(asset), str(named), str(unrelated)])
        found = {item.path for item in self.engine.search('event 168')}
        self.assertIn(str(named), found)
        self.assertIn(str(asset), found)
        self.assertNotIn(str(unrelated), found)

    def test_opening_files_or_folders_never_triggers_explorer_gesture(self):
        from search_core.shell_extras import ExplorerGesture
        gesture = ExplorerGesture(lambda *args: None)
        for message in (0x201, 0x202, 0x203, 0x204, 0x205):
            self.assertFalse(gesture.accepts_message(message))
        self.assertTrue(gesture.accepts_message(0x207))
        gesture.middle_enabled = False
        self.assertFalse(gesture.accepts_message(0x207))
        from search_core.interop import ShellInterop
        with patch("search_core.interop.subprocess.Popen") as popen:
            self.assertFalse(ShellInterop.execute_item(str(self.root / "missing_file.txt"), "open_path"))
            popen.assert_not_called()
        import pro_features
        cfg = ConfigManager(self.base / "ai_cfg")
        dlg = pro_features.AiEngineConfigDialog(None, config=cfg)
        try:
            dlg.model_edit.setText("gpt-4o-mini")
            dlg._save()
            self.assertIs(dlg.cfg, cfg)
            self.assertEqual(cfg.get("AI.Model"), "gpt-4o-mini")
        finally:
            dlg.deleteLater()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "MixedCase"
        self.root.mkdir()
        self.file = self.root / "MyReport.txt"
        self.file.write_text("hello")
        self.engine = FileSearchEngine(self.base / "index.db", [self.root])
        self.engine.rebuild_index_sync()
        self.live = LiveIndex(self.engine)

    def tearDown(self):
        self.live.stop()
        self.tmp.cleanup()

    def test_case_history_pin_and_exclude_survive_delta(self):
        path = str(self.file)
        self.engine.record_usage(path)
        self.engine.toggle_pin(path)
        self.assertFalse(self.engine.toggle_pin(path.upper()))
        self.engine.toggle_pin(path)
        self.live.sync_paths([path])
        result = self.engine.search("MyReport")[0]
        self.assertEqual(result.title, "MyReport.txt")
        self.assertTrue(result.is_pinned)
        self.assertEqual(result.use_count, 1)
        self.engine.exclude_path(path.upper())
        self.live.sync_paths([path])
        self.assertFalse(self.engine.search("MyReport"))

    def test_own_database_notifications_do_not_scan_or_write(self):
        paths = [str(self.engine.db_path)+suffix for suffix in ("", "-wal", "-shm", "-journal")]
        with patch.object(self.live, "_allowed", side_effect=AssertionError("内部数据库不应进入扫描")), \
                patch("search_core.live_index.index_connection", side_effect=AssertionError("不得反复写回自身")):
            self.live.sync_paths(paths)
        self.assertEqual(self.live.revision, 0)
        self.assertTrue(self.engine.search("MyReport"))

    def test_duplicate_notifications_skip_write_but_real_changes_publish(self):
        with patch("search_core.live_index.index_connection", side_effect=AssertionError("未变化的文件不应写库")):
            self.live.sync_paths([str(self.file)])
            self.live.sync_paths([str(self.root)])
        self.assertEqual(self.live.revision, 0)
        self.file.write_text("hello with updated size")
        self.live.sync_paths([str(self.file)])
        self.assertEqual(self.live.revision, 1)
        self.assertEqual(self.engine.search("MyReport")[0].size, self.file.stat().st_size)
        with patch("search_core.live_index.index_connection", side_effect=AssertionError("重复通知不应再写库")):
            self.live.sync_paths([str(self.file)])

    def test_database_inside_watched_root_does_not_feed_back(self):
        storage = self.root / "Storage"
        engine = FileSearchEngine(storage / "index.db", [self.root])
        engine.rebuild_index_sync()
        live = LiveIndex(engine)
        try:
            live.start()
            deadline = time.monotonic()+3
            while not live.handles and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(live.handles)
            engine.record_usage(str(self.file))
            time.sleep(.6)
            self.assertEqual(live.revision, 0, "数据库父目录通知导致了自身写入循环")
            # 索引目录里的普通文件仍会被实时发现，不能把整个目录排除。
            user_file = storage / "VisibleDocument.txt"
            user_file.write_text("user content")
            deadline = time.monotonic()+3
            while not engine.search("VisibleDocument") and time.monotonic() < deadline:
                time.sleep(.03)
            self.assertTrue(engine.search("VisibleDocument"))
            revision = live.revision
            time.sleep(.5)
            self.assertEqual(live.revision, revision)
        finally:
            live.stop()

    def test_cancel_during_scan_preserves_index(self):
        before = self.engine.indexed_count
        allowed = self.live._allowed
        def stop_during_scan(path):
            self.live.stop_event.set()
            return allowed(path)
        self.live._allowed = stop_during_scan
        self.live.sync_paths([str(self.root)])
        self.assertEqual(self.engine.indexed_count, before)
        with closing(sqlite3.connect(self.engine.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM file_index").fetchone()[0], before)

    def test_excluded_ancestor_and_depth_match_full_scan(self):
        folder = self.root / "Secret"
        folder.mkdir()
        target = folder / "new.txt"
        target.write_text("hidden")
        self.engine.exclude_rules = ["Secret"]
        self.engine.rebuild_index_sync()
        self.live.sync_paths([str(target)])
        self.assertFalse(self.engine.search("new.txt"))
        deep = self.root / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        child = deep / "too_deep.txt"
        child.write_text("x")
        self.live.sync_paths([str(child)])
        self.assertFalse(self.engine.search("too_deep"))

    def test_native_notifications_create_rename_delete_stop(self):
        self.live.start()
        def wait(predicate):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if predicate():
                    return
                time.sleep(.03)
            self.fail(str(self.live.errors))
        wait(lambda: bool(self.live.handles))
        created = self.root / "NewImage.txt"
        created.write_text("new")
        wait(lambda: bool(self.engine.search("NewImage")))
        renamed = self.root / "RenamedImage.txt"
        created.rename(renamed)
        wait(lambda: bool(self.engine.search("RenamedImage")) and not self.engine.search("NewImage"))
        renamed.unlink()
        wait(lambda: not self.engine.search("RenamedImage"))
        self.live.stop()
        self.assertFalse(self.live.handles)
        self.assertTrue(all(not t.is_alive() for t in self.live.threads))

    def test_offline_roots_preserve_settings(self):
        value = validate_settings({"roots": [str(self.base / "Offline")],
                                   "hotkey": "Alt+Space", "double_ctrl": False,
                                   "exclude_rules": ["*.tmp"]})
        self.assertEqual(value["hotkey"], "Alt+Space")
        self.assertFalse(value["double_ctrl"])
        self.assertEqual(value["exclude_rules"], ["*.tmp"])

    def test_migration_is_once_and_keeps_history(self):
        legacy = self.base / "legacy"
        (legacy / "data").mkdir(parents=True)
        self.engine.record_usage(str(self.file))
        self.engine.toggle_pin(str(self.file))
        with closing(sqlite3.connect(self.engine.db_path)) as source:
            with closing(sqlite3.connect(legacy / "data" / LEGACY_SEARCH_DATABASE)) as target:
                source.backup(target)
        config = ConfigManager(str(self.base / "user"))
        db, _ = migrate_search(config, legacy)
        migrated = FileSearchEngine(db, [self.root])
        result = migrated.search("MyReport")[0]
        self.assertEqual(result.use_count, 1)
        self.assertTrue(result.is_pinned)
        migrated.record_usage(str(self.file))
        migrate_search(config, legacy)
        self.assertEqual(FileSearchEngine(db, [self.root]).search("MyReport")[0].use_count, 2)


class InteractionTests(unittest.TestCase):
    def test_show_can_seed_selected_text_and_default_clears_old_query(self):
        self.hub.show(initial='参考图')
        self.assertEqual(self.window.query.text(), '参考图')
        self.hub.show()
        self.assertEqual(self.window.query.text(), '')

    def test_g_never_opens_search_even_with_stale_ctrl_state(self):
        import ctypes
        from search_core.interop import KBDLLHOOKSTRUCT, VK_G, WM_KEYDOWN
        self.assertIsNone(self.hub.hook.on_ctrl_g)
        self.window.hide()
        event = KBDLLHOOKSTRUCT()
        event.vkCode = VK_G
        # 重放漏掉 Ctrl 松开事件后的 G，以及正常单按 G；不发送系统按键。
        for ctrl_down in (False, True):
            self.hub.hook._ctrl_down = ctrl_down
            with patch('search_core.interop.user32.CallNextHookEx', return_value=0):
                self.hub.hook._low_level_handler(0, WM_KEYDOWN, ctypes.addressof(event))
            APP.processEvents()
            self.assertFalse(self.window.isVisible())

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "素材"
        self.root.mkdir()
        self.image_path = self.root / "参考图.png"
        image = QImage(320, 200, QImage.Format_ARGB32)
        image.fill(QColor("#0071e3"))
        image.save(str(self.image_path))
        for i in range(30):
            (self.root / f"素材-{i:02d}.txt").write_text("preview text", encoding="utf-8")
        config = ConfigManager(str(self.base / "user"))
        config.set("Search", validate_settings({"roots": [str(self.root)]}))
        self.pins = []
        self.saved_toasts = []
        self.controller = SimpleNamespace(config=config, dock=QWidget(), active_overlay=None,
            pin_from_file=lambda path: self.pins.append(path) or True,
            open_settings=lambda **kwargs: None,
            hud_toast=SimpleNamespace(show_toast=lambda *a, **k: self.saved_toasts.append(a)))
        self.controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
        self.hub = SearchHub(self.controller, start=False, legacy=self.base / "missing")
        self.hub.service.engine.rebuild_index_sync()
        self.window = self.hub.window
        self.window.setAttribute(Qt.WA_DontShowOnScreen)

    def tearDown(self):
        self.hub.close()
        self.hub.service._maintenance.shutdown(wait=True)
        self.hub.service._query_pool.shutdown(wait=True)
        self.hub.service._ocr_pool.shutdown(wait=True)
        self.window._preview_pool.shutdown(wait=True)
        self.window._icon_pool.shutdown(wait=True)
        self.window.close()
        self.controller.dock.close()
        APP.processEvents()
        self.tmp.cleanup()

    def feed(self, query=""):
        self.window.query.setText(query)
        self.window.debounce.stop()
        items = self.hub.service.engine.search(query, limit=100)
        self.window._received(self.window.token, items)
        return items

    def test_scroll_keyboard_and_preserve_selection_on_refresh(self):
        self.window.show()
        items = self.feed("素材")
        self.assertGreater(len(items), 8)
        for _ in range(20):
            QTest.keyClick(self.window.query, Qt.Key_Down)
        chosen = self.window.current().path
        self.assertGreater(self.window.results.verticalScrollBar().value(), 0)
        self.window.refresh()
        self.window.debounce.stop()
        self.window._received(self.window.token, items)
        self.assertEqual(self.window.current().path, chosen)

    def test_refresh_keeps_selection_moved_while_waiting(self):
        self.window.show()
        items = self.feed("素材")
        QTest.keyClick(self.window.query, Qt.Key_Down)
        before = self.window.current().path
        self.window.refresh()  # 索引变化：记下此刻的选中项并重新查询
        self.window.debounce.stop()
        for _ in range(3):  # 回包到达前用户继续移动选择
            QTest.keyClick(self.window.query, Qt.Key_Down)
        chosen = self.window.current().path
        self.assertNotEqual(chosen, before)
        self.window._received(self.window.token, items)
        self.assertEqual(self.window.current().path, chosen)  # 保留用户新选的项，不跳回刷新前的位置

    def test_stale_query_and_menu_updates(self):
        old = self.feed("素材")
        token = self.window.token
        self.window.query.setText("参考图")
        self.window.debounce.stop()
        self.window._received(token, [])
        self.assertEqual(self.window.results.count(), len(old))
        self.window._menu_open = True
        fresh = self.hub.service.engine.search("参考图")
        self.window._received(self.window.token, fresh)
        self.assertEqual(self.window.results.count(), len(old))
        self.window._menu_open = False
        self.window._received(*self.window._deferred_results)
        self.assertEqual(self.window.current().path, str(self.image_path))

    def test_search_image_pins_selected_file(self):
        self.feed("参考图")
        self.window.pin_selected()
        self.assertEqual(self.pins, [str(self.image_path)])

    def test_background_refresh_keeps_current_results_actionable(self):
        self.window.show()
        self.feed("参考图")
        self.window.refresh()  # 全盘索引变化：只更换请求序号，新回包到达前当前列表仍可操作
        self.window.debounce.stop()
        self.assertNotEqual(self.window.token, self.window._display_token)
        self.assertTrue(self.window.pin_btn.isEnabled())
        self.window.pin_selected()
        self.assertEqual(self.pins, [str(self.image_path)])
        self.window.query.setText("素材")  # 查询文本变化后，旧列表不能再执行
        self.window.debounce.stop()
        self.assertFalse(self.window.pin_btn.isEnabled())
        with patch("search_ui.ShellInterop.execute_item", return_value=True) as execute:
            self.window.pin_selected()
            self.window.execute_selected()
        execute.assert_not_called()
        self.assertEqual(self.pins, [str(self.image_path)])

    def show_scope(self, scope, query=""):
        self.window.present(scope=scope, initial=query)
        self.window.debounce.stop()
        self.hub.service._search(self.window.token, query, False, False, scope)

    def test_history_search_pin_keep_rename_and_render(self):
        path = self.controller.config.save_history_record(QImage(str(self.image_path)), (0, 0, 60, 40))
        self.show_scope("history")
        self.assertEqual(self.window.current().path, path)
        self.assertEqual(self.window.open_btn.text(), "贴到屏幕")
        self.window._toggle_pin(path)
        self.window.debounce.stop()
        self.assertTrue(self.hub.service.history.records()[0]["keep"])
        with patch("search_ui.QInputDialog.getText", return_value=("角色面板", True)):
            self.window._rename_history(self.window.current())
        self.show_scope("history", "角色")
        self.assertEqual(self.window.current().title, "角色面板")
        output = Path(os.environ.get("LUMIPIN_TEST_ARTIFACTS", str(self.base / "renders")))
        output.mkdir(parents=True, exist_ok=True)
        self.window._icon_pool.submit(lambda: None).result(timeout=5)
        for mode in ("light", "dark"):
            set_theme_mode(mode)
            self.window.refresh_hud_theme()
            APP.processEvents()
            self.assertTrue(self.window.grab().save(str(output / f"history-{mode}.png")))
        self.window.execute_selected()
        self.assertEqual(self.pins, [path])

    def test_history_ocr_becomes_searchable_and_failure_keeps_old_text(self):
        path = self.controller.config.save_history_record(QImage(str(self.image_path)), (0, 0, 60, 40))
        messages = []
        self.hub.service.ocrFinished.connect(messages.append)
        with patch("recognition_service.recognize_image", return_value=("测试 Player 42", [])):
            self.hub.service.recognize_history(path)
            self.hub.service._ocr_future.result(timeout=5)
        APP.processEvents()
        self.show_scope("history", "player")
        self.assertEqual(self.window.current().path, path)
        self.assertIn("42", self.window.current().extra_data)
        self.assertIn("已加入文字搜索", messages)
        with patch("recognition_service.recognize_image", return_value=("", [])):
            self.hub.service._recognize_history(path)
        self.assertEqual(self.hub.service.history.records()[0]["ocr_text"], "测试 Player 42")
        from vision_engine import OcrEngine
        for hint in (OcrEngine.EMPTY_HINT, "（离线 OCR 识别异常: timeout）"):
            with patch("pro_features.RecognitionEngine.recognize_with_layout", return_value=(hint, [])):
                self.hub.service._recognize_history(path)
            self.assertEqual(self.hub.service.history.records()[0]["ocr_text"], "测试 Player 42")

    def test_tool_actions_hide_search_and_reject_unknown_commands(self):
        calls = []
        self.controller.execute_command = lambda command: calls.append((command, self.window.isVisible()))
        self.show_scope("files", "> capture")
        self.assertEqual(self.window.current().action_type, "lumipin_command")
        self.window.execute_selected()
        APP.processEvents()
        self.assertEqual(calls, [("capture", False)])
        self.hub.run_tool("quit")
        APP.processEvents()
        self.assertEqual(len(calls), 1)
        self.show_scope("tools", "历史")
        self.window.execute_selected()
        self.window.debounce.stop()
        self.assertEqual(self.window.scope.currentData(), "history")
        self.assertEqual(main._parse_cli_command(["main.py", "--history"]), "history")
        # 新增的截图翻译与转换类指令也要能从命令行 / Quicker 直接调用。
        for cmd in ("capture-translate", "video-gif", "spine-export", "spine-bake"):
            self.assertEqual(main._parse_cli_command(["main.py", "--" + cmd]), cmd)
        self.window.present(folders_only=True)
        self.window.debounce.stop()
        self.assertFalse(self.window.scope.isVisible())

    def test_folder_save_and_cancel(self):
        image = QImage(str(self.image_path))
        self.hub.save_image(image)
        self.window.debounce.stop()
        output = self.root / "已保存.png"
        with patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(output), "PNG 高清无损 (*.png)")) as dialog:
            self.hub._folder_chosen(str(self.root))
            self.assertTrue(output.exists())
            self.assertEqual(Path(dialog.call_args.args[2]).parent, self.root)
        self.assertFalse(QImage(str(output)).isNull())
        self.assertTrue(self.saved_toasts)
        self.hub.save_image(image)
        self.window.debounce.stop()
        self.window.reject()
        self.assertIsNone(self.hub._pending_image)

    def test_failed_encoding_preserves_existing_file(self):
        target = self.root / "existing.unsupported"
        target.write_bytes(b"original contents")
        self.assertFalse(save_image_atomic(QImage(str(self.image_path)), str(target)))
        self.assertEqual(target.read_bytes(), b"original contents")

    def test_render_light_dark_and_directory_mode(self):
        output = Path(os.environ.get("LUMIPIN_TEST_ARTIFACTS", str(self.base / "renders")))
        output.mkdir(parents=True, exist_ok=True)
        for mode in ("light", "dark"):
            set_theme_mode(mode)
            self.window.present()
            self.feed("素材")
            APP.processEvents()
            self.assertTrue(self.window.grab().save(str(output / f"search-{mode}.png")))
        self.window.present(folders_only=True)
        self.window.debounce.stop()
        self.assertTrue(self.window.browse_btn.isVisible())
        self.assertEqual(self.window.open_btn.text(), "打开")
        self.assertEqual(self.window.hud_title_lbl.text(), "打开文件夹")
        self.hub.save_image(QImage(str(self.image_path)))
        self.assertEqual(self.window.open_btn.text(), "选择此目录")
        self.assertEqual(self.window.hud_title_lbl.text(), "选择保存目录")

    def test_async_directory_query_and_cancel_old_result(self):
        received = []
        self.hub.service.resultsReady.connect(lambda token, items: received.append((token, items)))
        self.hub.service.search(100, str(self.root), folders_only=True)
        end = time.monotonic() + 3
        while not received and time.monotonic() < end:
            APP.processEvents()
            time.sleep(.01)
        self.assertTrue(received)
        self.assertEqual(received[-1][0], 100)
        self.assertIn(str(self.root), [item.path for item in received[-1][1]])
        self.feed("参考图")
        self.window.query.setText("不存在")
        self.window.debounce.stop()
        self.window.pin_selected()
        self.assertFalse(self.pins)

    def test_reconfigure_retires_old_watchers_and_closes(self):
        service = self.hub.service
        service.configure(service.settings)
        service._config_future.result(timeout=5)
        previous = service.live
        destination = self.base / "新目录"
        destination.mkdir()
        (destination / "new-file.txt").write_text("new")
        service.configure(validate_settings({"roots": [str(destination)]}))
        service._config_future.result(timeout=5)
        self.assertTrue(previous.stop_event.is_set())
        self.assertTrue(all(not t.is_alive() for t in previous.threads))
        self.assertFalse(service.engine.search("参考图"))
        self.assertTrue(service.engine.search("new-file"))
        self.hub.close()
        service._maintenance.shutdown(wait=True)
        self.assertFalse(service.live.handles)

    def test_window_animation_survives_fast_close(self):
        import ui_theme
        from PyQt5.QtCore import QCoreApplication, QEvent
        for _ in range(12):
            widget = QWidget()
            widget.setAttribute(Qt.WA_DontShowOnScreen)
            widget.show()
            ui_theme.animate_window_entrance(widget)
            widget.close()
            widget.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            APP.processEvents()
        QTest.qWait(240)

    def test_scope_tabs_and_translation_visual_modes(self):
        import ui_theme
        from pro_features import TranslateDialog, RecognitionEngine
        from PyQt5.QtWidgets import QPushButton
        self.window.present()
        QTest.mouseClick(self.window.scope, Qt.LeftButton, pos=self.window.scope.tabRect(1).center())
        self.window.debounce.stop()
        self.assertEqual(self.window.scope.currentData(), "history")
        self.hub.service._search(self.window.token, "", False, False, "history")
        output = Path(os.environ.get("LUMIPIN_TEST_ARTIFACTS", str(self.base / "renders")))
        output.mkdir(parents=True, exist_ok=True)
        self.window.grab().save(str(output / "history-empty.png"))
        old_scale = ui_theme._scale_cache
        image = QImage(str(self.image_path))
        try:
            with patch.object(TranslateDialog, "_init_ocr_and_translate", lambda self: None), \
                 patch.object(RecognitionEngine, "translate_text", return_value="使用参考图片进行界面设计。\n截图、识字与文件搜索可以在同一个工作台完成。"), \
                 patch.object(RecognitionEngine, "recognize_with_layout", return_value=("Reference", [{"text":"Reference", "rect":QRect(0,0,120,30)}])), \
                 patch.object(RecognitionEngine, "render_image_to_image_translation",
                              return_value=(image, "Reference → 参考图片")):
                for scale, mode in ((1.0, "light"), (1.0, "dark"), (1.5, "light"), (2.0, "light")):
                    ui_theme._scale_cache = scale
                    set_theme_mode(mode)
                    dialog = TranslateDialog(image, "Use reference images to design interfaces.", config=self.controller.config)
                    dialog.setAttribute(Qt.WA_DontShowOnScreen)
                    dialog.show()
                    dialog._run_translation()
                    dialog.task.future.result(timeout=5)
                    APP.processEvents()
                    self.assertFalse(dialog.src_edit.isVisible())
                    self.assertFalse(dialog.img_preview_lbl.isVisible())
                    self.assertIn("参考图片", dialog.dst_edit.toPlainText())
                    for button in dialog.findChildren(QPushButton):
                        if button.isVisible():
                            rect = QRect(button.mapTo(dialog, QPoint()), button.size())
                            self.assertTrue(dialog.rect().contains(rect), (button.text(), rect))
                    dialog.grab().save(str(output / f"translate-{scale}-{mode}.png"))
                    QTest.mouseClick(dialog.source_toggle, Qt.LeftButton)
                    self.assertTrue(dialog.src_edit.isVisible())
                    dialog.mode_combo.setCurrentIndex(1)
                    dialog.task.future.result(timeout=5)
                    APP.processEvents()
                    self.assertTrue(dialog.img_preview_lbl.isVisible())
                    dialog.grab().save(str(output / f"translate-image-{scale}-{mode}.png"))
                    dialog.reject()
                    dialog.task._pool.shutdown(wait=True)
                    dialog.deleteLater()
        finally:
            ui_theme._scale_cache = old_scale

    def test_host_settings_and_real_pin_entry(self):
        from contextlib import ExitStack
        import ui_theme
        config = self.controller.config
        config.set("System.ShowFloatingDock", False)
        with ExitStack() as stack:
            from action_hub import ActionHub
            stack.enter_context(patch("main.ConfigManager", return_value=config))
            stack.enter_context(patch("main.SearchHub", side_effect=lambda ctrl: SearchHub(ctrl, start=False, legacy=self.base / "missing")))
            stack.enter_context(patch("main.ActionHub", side_effect=lambda ctrl: ActionHub(ctrl, start=False)))
            stack.enter_context(patch("main.QSystemTrayIcon.show"))
            stack.enter_context(patch("main.QTcpServer.listen", return_value=False))
            stack.enter_context(patch("main.GlobalShortcutManager.register_shortcut", return_value=1))
            stack.enter_context(patch("main.PinWindow.show"))
            controller = main.LumiPinController(APP)
            controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
            controller.search.window.setAttribute(Qt.WA_DontShowOnScreen)
            controller.actions.panel.setAttribute(Qt.WA_DontShowOnScreen)
            try:
                self.assertTrue(controller.pin_from_file(str(self.image_path)))
                pin = controller.pin_windows[-1]
                self.assertEqual(pin.source_path, str(self.image_path))
                pin.save_to_file()
                self.assertIsNotNone(controller.search._pending_image)
                controller.search.window.reject()
                output = Path(os.environ.get("LUMIPIN_TEST_ARTIFACTS", str(self.base / "renders")))
                output.mkdir(parents=True, exist_ok=True)
                def inspect_about(dialog):
                    from PyQt5.QtWidgets import QLabel
                    dialog.setAttribute(Qt.WA_DontShowOnScreen)
                    dialog.show()
                    APP.processEvents()
                    labels = "\n".join(label.text() for label in dialog.findChildren(QLabel))
                    self.assertIn("统一搜索", labels)
                    self.assertIn("离线 OCR", labels)
                    dialog.grab().save(str(output / "about.png"))
                    dialog.hide()
                    return 0
                with patch.object(main.DarkHudDialog, "exec_", inspect_about):
                    controller.show_about()
                previous = ui_theme._scale_cache
                for scale, mode in ((1.0, "light"), (1.5, "light"), (2.0, "light"), (1.0, "dark")):
                    ui_theme._scale_cache = scale
                    set_theme_mode(mode)
                    dlg = main.ConfigurationWindow(config, None)
                    dlg.setAttribute(Qt.WA_DontShowOnScreen)
                    dlg.stack.setCurrentIndex(3)
                    dlg.show()
                    APP.processEvents()
                    self.assertEqual(dlg.stack.count(), 5)
                    dlg.grab().save(str(output / f"settings-{scale}-{mode}.png"))
                    self.assertEqual(dlg.search_page.value()["roots"], [str(self.root)])
                    dlg.reject()
                    dlg.deleteLater()
                ui_theme._scale_cache = previous
            finally:
                controller._theme_watch_timer.stop()
                controller.actions.close()
                controller.actions.worker._pool.shutdown(wait=True)
                controller.actions.panel.deleteLater()
                APP.removeNativeEventFilter(controller.shortcut_mgr)
                controller.search.close()
                controller.search.service._maintenance.shutdown(wait=True)
                controller.search.service._query_pool.shutdown(wait=True)
                controller.search.window.close_workers()
                controller.close_all_pins()
                controller.tray.hide()
                controller.ipc_server.close()
                controller.dock.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
