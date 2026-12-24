"""隔离文件与 Qt 事件测试；不注册真实快捷键，不触碰用户截图和正式索引。"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "windows")
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sqlite3
import json
from contextlib import closing
from dataclasses import replace
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

# 与生产入口一致：先加载 ONNX，再加载 Qt 的 Windows DLL。
import main
from PyQt5.QtCore import QPoint, Qt, QRect
from PyQt5.QtGui import QImage, QColor
from PyQt5.QtTest import QSignalSpy, QTest
from PyQt5.QtWidgets import QApplication, QFileDialog, QWidget
from config_manager import ConfigManager
from legacy_import import LEGACY_SEARCH_DATABASE, LEGACY_CONFIG_NAME, LEGACY_VERSION, LEGACY_WATERMARK
from search_core.engine import FileSearchEngine, ResultCategory, SearchResultItem
from search_core.live_index import LiveIndex
from search_service import literal_path, validate_settings, migrate_search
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
        self.store.close()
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

    def test_failed_background_write_does_not_prevent_later_capture_from_saving(self):
        original = self.save()
        write = self.store._write
        failures = iter((True, False))

        def write_record(path, record):
            if next(failures):
                raise OSError("模拟历史元数据写入失败")
            write(path, record)

        with patch.object(self.store, "_write", side_effect=write_record), self.assertLogs(level="WARNING"):
            failed = self.store.enqueue(self.image, (0, 0, 80, 50), 0)
            saved = self.store.enqueue(self.image, (0, 0, 80, 50), 25)
            self.image.fill(QColor("red"))
            self.store.close()
        self.assertFalse(Path(failed).exists())
        self.assertEqual(QImage(saved).pixelColor(0, 0), QColor("#0071e3"))
        self.assertEqual({record["image_path"] for record in self.store.records(include_pending=True)},
                         {original, saved})
        self.assertFalse(list(self.store.directory.glob("*.tmp")))

    def test_same_millisecond_capture_and_invalid_metadata(self):
        with patch("history_store.time.time", return_value=1000):
            paths = [self.save() for _ in range(3)]
        self.assertEqual(len(set(paths)), 3)
        (self.store.directory / "broken.his.json").write_text("{")
        (self.store.directory / "array.his.json").write_text("[]")
        self.assertEqual(len(self.store.records()), 3)

    def test_invalid_timestamps_do_not_hide_readable_screenshots(self):
        original = self.save()
        for name, timestamp in (("overflow", 10 ** 400), ("nan", "NaN"), ("infinite", "Inf")):
            image = self.store.directory / (name + ".png")
            self.image.save(str(image))
            image.with_suffix(".his.json").write_text(json.dumps({
                "timestamp": timestamp, "image_path": str(image), "title": name,
            }), encoding="utf-8")
        records = self.store.records()
        self.assertEqual(records[0]["image_path"], original)
        self.assertEqual({record.get("title") for record in records[1:]}, {"overflow", "nan", "infinite"})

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
    def test_cancelled_shell_action_during_path_check_skips_native_dispatch(self):
        from search_core.interop import ShellInterop
        from task_control import TaskCancelled

        for action in (ShellInterop.open_folder_and_select_item, ShellInterop.execute_item):
            with self.subTest(action=action.__name__):
                cancel = threading.Event()

                def finish_path_check(_):
                    cancel.set()
                    return True

                with patch("search_core.interop.os.path.exists", side_effect=finish_path_check), \
                        patch("search_core.interop.ole32.CoInitialize") as initialize, \
                        patch("search_core.interop.os.startfile") as opened:
                    with self.assertRaises(TaskCancelled):
                        action(str(self.file), cancel=cancel)
                    initialize.assert_not_called()
                    opened.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows 目录路径")
    def test_literal_path_accepts_quoted_drive_and_unc_paths(self):
        self.assertEqual(literal_path('"C:/UI 素材/截图/"'), r"C:\UI 素材\截图")
        self.assertEqual(literal_path(r'"\\server\share\UI 素材\参考图.png"'), r"\\server\share\UI 素材\参考图.png")
        for text in ("C:截图", r"\截图", "folder:素材", "素材", r"C:\素材\ ext:png"):
            self.assertIsNone(literal_path(text))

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
    def test_translation_settings_write_failure_preserves_the_form_for_retry(self):
        from pro_features import AiEngineConfigDialog, RecorderVectorButton

        config = self.controller.config
        config.set('AI.CustomField', '保留的设置')
        old = config.get('AI').copy()
        original = config.config_path.read_bytes()
        dialog = AiEngineConfigDialog(config=config)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.model_edit.setText('mock-translate')
        dialog.provider_combo.setCurrentIndex(dialog.provider_combo.findData('neural'))
        save = next(button for button in dialog.findChildren(RecorderVectorButton)
                    if button.text() == '保存并立即生效')

        with patch('config_manager.os.replace', side_effect=PermissionError('test disk failure')) as replace_file:
            QTest.mouseClick(save, Qt.LeftButton)
        replace_file.assert_called_once()
        self.assertTrue(dialog.isVisible())
        self.assertIn('保存失败', dialog.status.text())
        self.assertEqual(config.config_path.read_bytes(), original)
        self.assertEqual(config.get('AI'), old)
        self.assertEqual(dialog.model_edit.text(), 'mock-translate')
        self.assertEqual(dialog.provider_combo.currentData(), 'neural')

        QTest.mouseClick(save, Qt.LeftButton)
        self.assertEqual(dialog.result(), dialog.Accepted)
        stored = ConfigManager(str(config.base_dir))
        self.assertEqual(stored.get('AI.Model'), 'mock-translate')
        self.assertEqual(stored.get('AI.Provider'), 'neural')
        self.assertEqual(stored.get('AI.CustomField'), '保留的设置')

    def test_translation_engine_settings_fit_small_work_area(self):
        from pro_features import AiEngineConfigDialog, RecorderVectorButton

        area = QRect(-480, 130, 320, 240)
        dialog = AiEngineConfigDialog(config=self.controller.config)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        with patch('window_layout.dialog_work_area', return_value=area):
            dialog.show()
            APP.processEvents()
        save = next(button for button in dialog.findChildren(RecorderVectorButton)
                    if button.text() == '保存并立即生效')
        self.assertTrue(area.contains(dialog.geometry()), dialog.geometry())
        self.assertTrue(dialog.rect().contains(QRect(save.mapTo(dialog, QPoint()), save.size())))
        dialog.form_scroll.reveal(dialog.key_edit)
        self.assertTrue(dialog.form_scroll.viewport().rect().contains(
            QRect(dialog.key_edit.mapTo(dialog.form_scroll.viewport(), QPoint()), dialog.key_edit.size())))

    def test_compact_settings_keeps_categories_fields_and_save_accessible(self):
        area = QRect(0, 0, 400, 300)
        with patch('main.dialog_work_area', return_value=area), \
                patch('main.startup_manager.is_enabled', return_value=False):
            dialog = main.ConfigurationWindow(self.controller.config, None, apply_autostart=Mock())
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            self.addCleanup(dialog.deleteLater)
            dialog.show()
            QTest.qWait(220)
            self.assertTrue(area.contains(dialog.geometry()), dialog.geometry())
            self.assertTrue(dialog.category_choice.isVisible())
            category = dialog.category_choice
            self.assertGreaterEqual(category.width(),
                                    category.fontMetrics().horizontalAdvance(category.currentText()) + category.height())

            positions = []
            for index in range(dialog.stack.count()):
                dialog.category_choice.setCurrentIndex(index)
                APP.processEvents()
                self.assertEqual(dialog.nav_group.checkedId(), index)
                self.assertEqual(dialog.stack.currentIndex(), index)
                scroll = dialog.page_scroll
                self.assertLessEqual(scroll.widget().width(), scroll.viewport().width())
                self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                positions.append(scroll)
            self.assertEqual(len(set(positions)), dialog.stack.count())
            final_scroll = dialog.page_scroll.verticalScrollBar()
            self.assertGreater(final_scroll.maximum(), 0)
            final_scroll.setValue(final_scroll.maximum())
            dialog.category_choice.setCurrentIndex(1)
            self.assertEqual(dialog.page_scroll.verticalScrollBar().value(), 0)
            dialog.category_choice.setCurrentIndex(4)
            self.assertEqual(dialog.page_scroll.verticalScrollBar().value(), final_scroll.maximum())

            dialog.category_choice.setCurrentIndex(3)
            follow = dialog.search_page.follow
            dialog.page_scroll.ensureWidgetVisible(follow, 0, 0)
            viewport = dialog.page_scroll.viewport()
            self.assertTrue(viewport.rect().contains(QRect(follow.mapTo(viewport, QPoint()), follow.size())))
            expected = not follow.isChecked()
            QTest.mouseClick(follow, Qt.LeftButton, pos=QPoint(6, follow.height() // 2))
            self.assertEqual(follow.isChecked(), expected)
            save = next(button for button in dialog.findChildren(main.RecorderVectorButton)
                        if button.text() == '完成并保存')
            self.assertTrue(dialog.rect().contains(QRect(save.mapTo(dialog, QPoint()), save.size())))
            QTest.mouseClick(save, Qt.LeftButton)
            self.assertFalse(dialog.isVisible())
            self.assertEqual(ConfigManager(self.controller.config.base_dir).get('Search.dialog_follow'), expected)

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
        self.hub._image_saves.task._pool.shutdown(wait=True)
        self.hub.service._maintenance.shutdown(wait=True)
        self.hub.service._query_pool.shutdown(wait=True)
        self.hub.service._path_pool.shutdown(wait=True)
        self.hub.service._ocr_pool.shutdown(wait=True)
        self.window._preview_pool.shutdown(wait=True)
        self.window._icon_pool.shutdown(wait=True)
        self.window._shell_task._pool.shutdown(wait=True)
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

    def wait_shell_action(self):
        self.assertIsNotNone(self.window._shell_task.future)
        self.window._shell_task.future.result(2)
        APP.processEvents()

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

    def test_index_refresh_does_not_open_a_replacement_when_the_selected_file_disappears(self):
        self.window.show()
        items = self.feed("素材")
        self.window.results.setCurrentRow(2)
        removed = self.window.current().path
        remaining = [item for item in items if item.path != removed]

        def refresh(results):
            self.window.refresh()
            self.window.debounce.stop()
            self.window._received(self.window.token, results)

        refresh(remaining)
        self.assertIsNone(self.window.current())
        self.assertFalse(self.window.locate_btn.isEnabled())
        self.assertFalse(self.window.open_btn.isEnabled())
        self.assertIn("重新选择", self.window.status.text())
        refresh([])
        refresh(remaining)
        self.assertIsNone(self.window.current())

        with patch("search_ui.ShellInterop.open_folder_and_select_item", return_value=False) as locate, \
                patch("search_ui.ShellInterop.execute_item", return_value=False) as execute:
            QTest.keyClick(self.window.query, Qt.Key_Return, Qt.AltModifier)
            QTest.keyClick(self.window.query, Qt.Key_Return)
            locate.assert_not_called()
            execute.assert_not_called()
            QTest.keyClick(self.window.query, Qt.Key_Up)
            self.assertEqual(self.window.current().path, remaining[-1].path)
            self.assertTrue(self.window.locate_btn.isEnabled())
            QTest.keyClick(self.window.query, Qt.Key_Return, Qt.AltModifier)
            self.wait_shell_action()
            locate.assert_called_once_with(remaining[-1].path, cancel=self.window._shell_task._cancel)

    def test_save_picker_requires_a_new_selection_if_the_original_folder_disappears(self):
        original, replacement = self.root / "保存一", self.root / "保存二"
        original.mkdir()
        replacement.mkdir()
        old, new = [
            SearchResultItem(path.name, "", str(path), ResultCategory.FOLDER, is_dir=True)
            for path in (original, replacement)
        ]
        self.window.present(folders_only=True, initial="保存", saving=True)
        self.window.debounce.stop()
        self.window._received(self.window.token, [old, new])
        self.assertEqual(self.window.current().path, str(original))

        self.window.refresh()
        self.window.debounce.stop()
        self.window._received(self.window.token, [new])
        chosen = QSignalSpy(self.window.folderChosen)
        with patch.object(self.hub.service, "search_path") as check:
            QTest.keyClick(self.window.query, Qt.Key_Return)
            check.assert_not_called()
            self.assertFalse(chosen)
            self.assertTrue(self.window.isVisible())
            QTest.keyClick(self.window.query, Qt.Key_Down)
            QTest.keyClick(self.window.query, Qt.Key_Return)
            check.assert_called_once_with(self.window.token, str(replacement), True)
            self.window._received(self.window.token, [new])
        self.assertEqual(list(chosen), [[str(replacement)]])

    def test_refresh_during_a_new_query_does_not_preselect_the_old_result(self):
        self.window.show()
        old, preferred, *_ = self.feed("素材")
        self.assertEqual(self.window.current().path, old.path)
        self.window.query.setText("另一个查询")
        self.window.refresh()  # 全盘索引在防抖期间通知更新。
        self.window.debounce.stop()
        self.window._received(self.window.token, [preferred, old])
        self.assertEqual(self.window.current().path, preferred.path)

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

    def test_search_menu_opens_on_current_result_and_copies_its_path(self):
        self.window.show()
        items = self.feed("素材")
        clipboard = Mock()

        def choose_copy(menu, position):
            self.assertIs(menu.parent(), self.window)
            return next(action for action in menu.actions() if action.text().startswith("复制路径"))

        exists = Mock(side_effect=AssertionError("搜索菜单不应同步访问磁盘"))
        with patch("search_ui.MacVectorMenu.exec_", new=choose_copy), \
                patch("search_ui.os", SimpleNamespace(path=SimpleNamespace(exists=exists))), \
                patch.object(QApplication, "clipboard", return_value=clipboard):
            QTest.keyClick(self.window.query, Qt.Key_Tab)
            clipboard.setText.assert_called_once_with(items[0].path)
            clipboard.reset_mock()
            row = self.window.results.visualItemRect(self.window.results.item(1))
            self.window.results.customContextMenuRequested.emit(row.center())
            clipboard.setText.assert_called_once_with(items[1].path)
        exists.assert_not_called()

    def test_search_menu_ignores_blank_area_and_stale_query(self):
        self.window.show()
        self.feed("参考图")
        blank = self.window.results.viewport().rect().bottomRight() - QPoint(5, 5)
        self.assertIsNone(self.window.results.itemAt(blank))
        with patch("search_ui.MacVectorMenu") as menu:
            self.window.show_actions(blank)
            menu.assert_not_called()

        row = self.window.results.visualItemRect(self.window.results.currentItem())
        fresh = self.hub.service.engine.search("素材", limit=100)

        def select_after_query_change(menu, position):
            chosen = next(action for action in menu.actions() if action.text() == "从搜索中排除")
            self.window.query.setText("素材")
            self.window.debounce.stop()
            self.assertEqual(self.window.status.text(), "正在搜索…")
            self.window._received(self.window.token, fresh)
            self.assertEqual(self.window.current().path, str(self.image_path))
            chosen.trigger()
            return chosen

        with patch("search_ui.MacVectorMenu.exec_", new=select_after_query_change), \
                patch.object(self.hub.service.engine, "exclude_path") as exclude:
            self.window.show_actions(row.center())
            exclude.assert_not_called()
        self.assertEqual(self.window.current().path, fresh[0].path)

    def test_search_image_pins_selected_file(self):
        self.feed("参考图")
        self.window.pin_selected()
        self.assertEqual(self.pins, [str(self.image_path)])

    def test_locate_selected_file_by_button_and_shortcut(self):
        self.window.show()
        self.feed("素材")
        QTest.keyClick(self.window.query, Qt.Key_Down)
        chosen = self.window.current().path
        self.assertTrue(self.window.locate_btn.isVisible())
        with patch("search_ui.ShellInterop.open_folder_and_select_item", return_value=False) as locate:
            QTest.mouseClick(self.window.locate_btn, Qt.LeftButton)
            self.wait_shell_action()
            locate.assert_called_once_with(chosen, cancel=self.window._shell_task._cancel)
        self.assertTrue(self.window.isVisible())
        self.assertIn("无法打开所在文件夹", self.window.status.text())

        with patch("search_ui.ShellInterop.open_folder_and_select_item", return_value=True) as locate:
            QTest.keyClick(self.window.query, Qt.Key_Return, Qt.AltModifier)
            self.wait_shell_action()
            locate.assert_called_once_with(chosen, cancel=self.window._shell_task._cancel)
        self.assertFalse(self.window.isVisible())

    def test_small_search_window_keeps_locate_accessible_when_previewing(self):
        area = QRect(0, 0, 400, 300)
        with patch('search_ui.dialog_work_area', return_value=area), \
                patch('search_ui.FileAppPluginHost.capture_foreground_context', return_value=None):
            self.window.present(initial='参考图')
            self.feed('参考图')
            QTest.qWait(220)
            self.assertTrue(area.contains(self.window.geometry()), self.window.geometry())
            self.assertTrue(self.window.results.viewport().rect().contains(
                self.window.results.visualItemRect(self.window.results.currentItem())))
            QTest.keyClick(self.window.query, Qt.Key_P, Qt.AltModifier)
            self.window._preview_future.result(2)
            APP.processEvents()
            self.assertTrue(self.window.preview.isVisible())
            self.assertFalse(self.window.preview.pixmap().isNull())
            self.assertFalse(self.window.results.isVisible())
            self.assertTrue(self.window.locate_btn.isVisible())
            controls = (self.window.query, self.window.preview, self.window.status,
                        self.window.pin_btn, self.window.locate_btn, self.window.open_btn)
            rects = [QRect(widget.mapTo(self.window, QPoint()), widget.size()) for widget in controls]
            self.assertTrue(all(self.window.rect().contains(rect) for rect in rects), rects)
            self.assertFalse(any(left.intersects(right) for i, left in enumerate(rects) for right in rects[i + 1:]))

            QTest.mouseClick(self.window.preview_btn, Qt.LeftButton)
            self.assertTrue(self.window.results.isVisible())
            self.assertFalse(self.window.preview.isVisible())
            with patch('search_ui.ShellInterop.open_folder_and_select_item', return_value=True) as locate:
                QTest.mouseClick(self.window.locate_btn, Qt.LeftButton)
                self.wait_shell_action()
                locate.assert_called_once_with(str(self.image_path), cancel=self.window._shell_task._cancel)
            self.assertFalse(self.window.isVisible())

    def test_small_search_preview_can_scroll_to_the_end_of_a_text_excerpt(self):
        text = '\n'.join(f'预览第 {line} 行' for line in range(1, 8))
        (self.root / '素材-00.txt').write_text(text, encoding='utf-8')
        with patch('search_ui.dialog_work_area', return_value=QRect(0, 0, 400, 300)), \
                patch('search_ui.FileAppPluginHost.capture_foreground_context', return_value=None):
            self.window.present(initial='素材-00')
            self.feed('素材-00')
            bar = self.window.preview_area.verticalScrollBar()
            range_changed = QSignalSpy(bar.rangeChanged)
            QTest.mouseClick(self.window.preview_btn, Qt.LeftButton)
            self.window._preview_future.result(2)
            if not bar.maximum():
                self.assertTrue(range_changed.wait(1000))
            self.assertGreater(bar.maximum(), 0)
            bar.setValue(bar.maximum())
            self.assertEqual(self.window.preview.text(), text)
            viewport = self.window.preview_area.viewport()
            bottom = self.window.preview.mapTo(viewport, self.window.preview.rect().bottomLeft())
            self.assertTrue(viewport.rect().contains(bottom))

    def test_small_work_area_keeps_both_overwrite_choices_visible(self):
        from search_ui import SaveOverwriteDialog

        area = QRect(0, 0, 400, 300)
        with patch('search_ui.dialog_work_area', return_value=area):
            dialog = SaveOverwriteDialog(str(self.image_path), self.controller.dock)
            dialog.setAttribute(Qt.WA_DontShowOnScreen)
            self.addCleanup(dialog.deleteLater)
            dialog.show()
            QTest.qWait(220)
            self.assertTrue(area.contains(dialog.geometry()), dialog.geometry())
            for widget in (dialog.path_edit, dialog.cancel_button, dialog.overwrite_button):
                self.assertTrue(dialog.rect().contains(QRect(widget.mapTo(dialog, QPoint()), widget.size())))
            QTest.mouseClick(dialog.cancel_button, Qt.LeftButton)
            self.assertFalse(dialog.isVisible())
            self.assertEqual(dialog.result(), dialog.Rejected)

    def test_slow_locate_does_not_block_input_or_hide_a_new_query(self):
        self.window.show()
        self.feed("参考图")
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()

        def slow_location(path, **_):
            self.assertEqual(path, str(self.image_path))
            entered.set()
            release.wait(.5)
            returned.set()
            return True

        try:
            with patch("search_ui.ShellInterop.open_folder_and_select_item", side_effect=slow_location):
                self.window.locate_selected()
                self.assertTrue(entered.wait(1))
                self.assertFalse(returned.is_set(), "搜索窗口等待了资源管理器返回")
                self.feed("素材")
                status = self.window.status.text()
                self.assertTrue(self.window.isVisible())
                release.set()
                self.wait_shell_action()
                self.assertTrue(self.window.isVisible())
                self.assertEqual(self.window.status.text(), status)
        finally:
            release.set()

    def test_slow_open_from_enter_leaves_search_responsive_and_records_usage(self):
        self.window.show()
        self.feed("参考图")
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()

        def slow_open(path, action, **_):
            self.assertEqual(path, str(self.image_path))
            self.assertEqual(action, "open_path")
            entered.set()
            release.wait(.5)
            returned.set()
            return True

        try:
            with patch("search_ui.ShellInterop.execute_item", side_effect=slow_open) as opened, \
                    patch.object(self.hub.service.engine, "record_usage") as used:
                QTest.keyClick(self.window.query, Qt.Key_Return)
                self.assertTrue(entered.wait(1))
                self.assertFalse(returned.is_set(), "回车打开文件阻塞了搜索窗口")
                self.assertFalse(self.window.open_btn.isEnabled())
                QTest.keyClick(self.window.query, Qt.Key_Return)
                self.feed("素材")
                status = self.window.status.text()
                release.set()
                self.wait_shell_action()
                opened.assert_called_once()
                used.assert_called_once_with(str(self.image_path))
                self.assertTrue(self.window.isVisible())
                self.assertEqual(self.window.status.text(), status)
        finally:
            release.set()

    def test_locate_unavailable_for_tools_and_folder_picker(self):
        self.show_scope("tools")
        self.assertIsNotNone(self.window.current())
        self.assertFalse(self.window.locate_btn.isVisible())
        self.window.present(folders_only=True, saving=True)
        self.window.debounce.stop()
        self.hub.service._search(self.window.token, str(self.root), True, False, "files")
        self.assertTrue(self.window.current().is_dir)
        self.assertFalse(self.window.locate_btn.isVisible())
        with patch("search_ui.ShellInterop.open_folder_and_select_item") as locate:
            QTest.keyClick(self.window.query, Qt.Key_Return, Qt.AltModifier)
            locate.assert_not_called()
        self.assertTrue(self.window.isVisible())

    def test_background_refresh_keeps_current_results_actionable(self):
        self.window.show()
        self.feed("参考图")
        self.window.refresh()  # 全盘索引变化：只更换请求序号，新回包到达前当前列表仍可操作
        self.window.debounce.stop()
        self.assertNotEqual(self.window.token, self.window._display_token)
        self.assertTrue(self.window.pin_btn.isEnabled())
        self.assertTrue(self.window.locate_btn.isEnabled())
        self.window.pin_selected()
        self.assertEqual(self.pins, [str(self.image_path)])
        self.window.query.setText("素材")  # 查询文本变化后，旧列表不能再执行
        self.window.debounce.stop()
        self.assertFalse(self.window.pin_btn.isEnabled())
        self.assertFalse(self.window.locate_btn.isEnabled())
        with patch("search_ui.ShellInterop.execute_item", return_value=True) as execute, \
                patch("search_ui.ShellInterop.open_folder_and_select_item") as locate:
            self.window.pin_selected()
            self.window.execute_selected()
            QTest.keyClick(self.window.query, Qt.Key_Return, Qt.AltModifier)
        execute.assert_not_called()
        locate.assert_not_called()
        self.assertEqual(self.pins, [str(self.image_path)])

    def test_index_refresh_keeps_preview_until_selected_file_version_changes(self):
        self.window.show()
        [item] = self.feed("参考图")
        with patch.object(self.window, "_load_preview", wraps=self.window._load_preview) as load:
            self.window.toggle_preview()
            initial = self.window._preview_future
            initial.result(2)
            APP.processEvents()
            self.assertFalse(self.window.preview.pixmap().isNull())
            first_image = self.window.preview.pixmap().cacheKey()

            self.window.refresh()
            self.window.debounce.stop()
            self.window._received(self.window.token, [replace(item)])
            self.assertIs(self.window._preview_future, initial)
            self.assertEqual(self.window.preview.pixmap().cacheKey(), first_image)
            load.assert_called_once()

            self.window.refresh()
            self.window.debounce.stop()
            self.window._received(self.window.token, [replace(item, mtime=item.mtime + 1)])
            self.window._preview_future.result(2)
            APP.processEvents()
            self.assertEqual(load.call_count, 2)
            self.assertFalse(self.window.preview.pixmap().isNull())

    def test_index_refresh_reloads_directory_preview_when_children_change(self):
        self.window.show()
        folder = self.root / "目录预览"
        folder.mkdir()
        item = SearchResultItem(folder.name, "", str(folder), ResultCategory.FOLDER, is_dir=True)
        self.window.query.setText(folder.name)
        self.window.debounce.stop()
        self.window._received(self.window.token, [item])
        self.window.toggle_preview()
        self.window._preview_future.result(2)
        APP.processEvents()
        self.assertEqual(self.window.preview.text(), "空文件夹")
        (folder / "新增素材.txt").touch()

        self.window.refresh()
        self.window.debounce.stop()
        self.window._received(self.window.token, [replace(item)])
        self.window._preview_future.result(2)
        APP.processEvents()
        self.assertEqual(self.window.preview.text(), "新增素材.txt")

    def test_preview_of_new_result_can_finish_during_blocked_old_read(self):
        self.window.show()
        items = self.feed("参考图")
        entered, release = threading.Event(), threading.Event()
        read = self.window._read_scaled_image

        def slow_preview(path, size, file_pending):
            if path == str(self.image_path) and size.width() > 100:
                entered.set()
                release.wait(2)
            return read(path, size, file_pending)

        try:
            with patch.object(self.window, "_read_scaled_image", side_effect=slow_preview):
                self.window.toggle_preview()
                old = self.window._preview_future
                self.assertTrue(entered.wait(1))
                self.window.refresh()
                self.window.debounce.stop()
                self.window._received(self.window.token, items)
                self.assertIs(self.window._preview_future, old)
                self.feed("素材-00")
                self.window._preview_future.result(.5)
                APP.processEvents()
                self.assertEqual(self.window.preview.text(), "preview text")
                release.set()
                old.result(2)
                APP.processEvents()
                self.assertEqual(self.window.preview.text(), "preview text")
        finally:
            release.set()

    def test_new_search_discards_waiting_icons_from_previous_results(self):
        self.window.show()
        first, second, fresh = threading.Event(), threading.Event(), threading.Event()
        release_first, release_second = threading.Event(), threading.Event()
        paths = []

        def extract(path, _):
            name = Path(path).name
            paths.append(name)
            if name == "old-0.txt":
                first.set()
                release_first.wait(2)
            elif name == "old-1.txt":
                second.set()
                release_second.wait(2)
            elif name == "new.txt":
                fresh.set()
            return b""

        def show_results(query, names):
            self.window.query.setText(query)
            self.window.debounce.stop()
            items = [SearchResultItem(name, "", str(self.root / name), ResultCategory.FILE) for name in names]
            self.window._received(self.window.token, items)

        try:
            with patch("search_ui.extract_icon_png", side_effect=extract):
                show_results("old", [f"old-{i}.txt" for i in range(20)])
                self.assertTrue(first.wait(.8))
                self.assertTrue(second.wait(.8))
                show_results("new", ["new.txt"])
                release_second.set()
                deadline = time.monotonic() + .8
                while not fresh.is_set() and time.monotonic() < deadline:
                    QTest.qWait(5)
                self.assertTrue(fresh.is_set())
                self.assertCountEqual(paths, ["old-0.txt", "old-1.txt", "new.txt"])
        finally:
            release_first.set()
            release_second.set()

    def test_changing_query_invalidates_preview_and_favorite_shortcut(self):
        self.window.show()
        self.feed("素材")
        self.window.toggle_preview()
        old_token = self.window._preview_token
        self.window.query.setText("参考图")
        self.window.debounce.stop()
        self.window._show_preview(old_token, None, "上一条搜索的预览")
        self.assertNotEqual(self.window.preview.text(), "上一条搜索的预览")
        with patch.object(self.hub.service.engine, "toggle_pin") as toggle:
            QTest.keyClick(self.window.query, Qt.Key_P, Qt.ControlModifier)
        toggle.assert_not_called()
        self.feed("参考图")
        with patch.object(self.hub.service.engine, "toggle_pin") as toggle:
            QTest.keyClick(self.window.query, Qt.Key_P, Qt.ControlModifier)
        toggle.assert_called_once_with(str(self.image_path))

    def test_copy_path_shortcut_respects_current_query(self):
        self.window.show()
        self.feed("参考图")
        clipboard = Mock()
        with patch.object(QApplication, "clipboard", return_value=clipboard):
            QTest.keyClick(self.window.query, Qt.Key_C, Qt.ControlModifier | Qt.ShiftModifier)
            clipboard.setText.assert_called_once_with(str(self.image_path))
            clipboard.reset_mock()
            self.window.query.setText("另一个文件")
            QTest.keyClick(self.window.query, Qt.Key_C, Qt.ControlModifier | Qt.ShiftModifier)
            clipboard.setText.assert_not_called()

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
        deadline = time.monotonic() + 5
        while path not in self.window._icons and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertIn(path, self.window._icons)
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

    def test_history_results_can_preview_recognize_and_pin_while_png_is_pending(self):
        history = self.hub.service.history
        image = QImage(str(self.image_path))
        entered, release = threading.Event(), threading.Event()
        write_image = history._write_image

        def slow_write(*args):
            entered.set()
            release.wait(4)
            return write_image(*args)

        with patch.object(history, "_write_image", side_effect=slow_write):
            try:
                path = history.enqueue(image, (0, 0, image.width(), image.height()), 25)
                self.assertTrue(entered.wait(1))
                history.update(path, title="刚截的参考图")
                self.show_scope("history", "参考图")
                item = self.window.current()
                self.assertIsNotNone(item)
                self.assertEqual(item.path, path)
                self.assertFalse(Path(path).exists())
                self.assertFalse(self.window.locate_btn.isVisible())
                self.window.toggle_preview()
                self.window._preview_future.result(2)
                APP.processEvents()
                self.assertFalse(self.window.preview.pixmap().isNull())
                with patch("recognition_service.recognize_image", return_value=("待保存截图的 OCR", [])) as ocr:
                    self.hub.service.recognize_history(path)
                    self.hub.service._ocr_future.result(2)
                self.assertEqual(ocr.call_args.args[0], image)
                self.show_scope("history", "待保存截图")
                self.assertEqual(self.window.current().path, path)
                self.window.execute_selected()
                self.assertEqual(self.pins, [path])
            finally:
                release.set()
                history.close()
        self.assertEqual(history.records()[0]["ocr_text"], "待保存截图的 OCR")
        self.show_scope("history", "待保存截图")
        self.assertTrue(self.window.locate_btn.isVisible())

    def test_history_search_removes_a_pending_row_when_the_disk_write_fails(self):
        history = self.hub.service.history
        self.show_scope("history")
        replies = QSignalSpy(self.hub.service.resultsReady)
        entered, release = threading.Event(), threading.Event()

        def failed_write(*args):
            entered.set()
            release.wait(4)
            return ""

        with patch.object(history, "_write_image", side_effect=failed_write), self.assertLogs(level="WARNING"):
            try:
                path = history.enqueue(QImage(str(self.image_path)), (0, 0, 320, 200), 25,
                                       on_changed=self.hub.service.historyChanged.emit)
                self.assertTrue(entered.wait(1))
                self.assertTrue(replies.wait(2000))
                APP.processEvents()
                self.assertEqual(self.window.current().path, path)
                self.assertTrue(self.window.current().file_pending)
            finally:
                release.set()
                history.close()
        self.assertTrue(replies.wait(2000))
        APP.processEvents()
        self.assertIsNone(self.window.current())
        self.assertFalse(self.window.open_btn.isEnabled())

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
        for cmd in ("capture-translate", "video-gif", "video-compress", "spine-export", "spine-bake"):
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
            idle = QSignalSpy(self.hub._image_saves.idle)
            self.hub._folder_chosen(str(self.root))
            self.assertTrue(idle.wait(3000))
            self.assertTrue(output.exists())
            self.assertEqual(Path(dialog.call_args.args[2]).parent, self.root)
        self.assertFalse(QImage(str(output)).isNull())
        self.assertTrue(self.saved_toasts)
        self.hub.save_image(image)
        self.window.debounce.stop()
        self.window.reject()
        self.assertIsNone(self.hub._pending_save)

    def test_consecutive_save_requests_keep_each_images_directory_prompt_and_callback(self):
        first = QImage(str(self.image_path))
        second = first.copy()
        second.fill(QColor('red'))
        one, two = self.root/'第一张.png', self.root/'第二张.png'
        callbacks = Mock()
        self.hub.save_image(first, '保存第一张', callbacks.first)
        self.window.query.setText(str(self.root))
        self.hub.save_image(second, '保存第二张', callbacks.second)

        self.assertEqual(self.window.query.text(), str(self.root))
        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch('search_ui.QFileDialog.getExistingDirectory', return_value=str(self.root)), \
                patch('search_hub.QFileDialog.getSaveFileName', side_effect=[(str(one), 'PNG'), (str(two), 'PNG')]) as names:
            self.window._browse()
            self.assertTrue(idle.wait(3000))
            self.assertTrue(self.window.isVisible())
            self.window._browse()
            self.assertTrue(idle.wait(3000))

        self.assertEqual([entry.args[1] for entry in names.call_args_list], ['保存第一张', '保存第二张'])
        self.assertEqual(QImage(str(one)), first)
        self.assertEqual(QImage(str(two)), second)
        callbacks.first.assert_called_once_with(str(one))
        callbacks.second.assert_called_once_with(str(two))

    def test_pending_save_picker_is_hidden_during_capture_without_canceling(self):
        image = QImage(str(self.image_path))
        self.hub.save_image(image)
        self.window.query.setText(str(self.root))
        with patch.object(self.hub.service, 'search_path') as check, \
                patch('search_hub.QFileDialog.getSaveFileName', return_value=('', '')) as name:
            self.window._confirm_directory()
            confirmed_token = check.call_args.args[0]
            self.hub.hide_for_capture()
            self.assertFalse(self.window.isVisible())
            self.assertIsNotNone(self.hub._pending_save)
            self.hub.restore_after_capture()
            self.window.debounce.stop()
            self.window._received(confirmed_token, [SimpleNamespace(path=str(self.root))])
            name.assert_not_called()

        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.window.query.text(), str(self.root))
        self.assertEqual(self.hub._pending_save.image, image)

    def test_overwrite_choice_waits_for_the_next_images_open_directory_picker(self):
        first = QImage(str(self.image_path))
        second = first.copy()
        second.fill(QColor('red'))
        one, two = self.root/'已有.png', self.root/'新建.png'
        one.write_bytes(b'keep until confirmed')
        callbacks = Mock()
        self.hub.save_image(first, '第一张', callbacks.first)
        idle = QSignalSpy(self.hub._image_saves.idle)

        with patch('search_ui.QFileDialog.getExistingDirectory', return_value=str(self.root)), \
                patch('search_hub.QFileDialog.getSaveFileName', side_effect=[(str(one), 'PNG'), (str(two), 'PNG')]):
            self.window._browse()
            self.hub.save_image(second, '第二张', callbacks.second)
            self.assertTrue(idle.wait(3000))
            self.assertIsNone(self.hub._overwrite_prompt)
            self.assertEqual(one.read_bytes(), b'keep until confirmed')
            self.window._browse()
            self.assertTrue(idle.wait(3000))
            self.assertEqual(QImage(str(two)), second)
            self.hub._overwrite_prompt.overwrite_button.click()
            self.assertTrue(idle.wait(3000))

        self.assertEqual(QImage(str(one)), first)
        callbacks.first.assert_called_once_with(str(one))
        callbacks.second.assert_called_once_with(str(two))

    def test_failed_encoding_preserves_existing_file(self):
        target = self.root / "existing.unsupported"
        target.write_bytes(b"original contents")
        saved = Mock()
        image = QImage(str(self.image_path))
        self.hub.save_image(image, saved_callback=saved)
        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(target), "")), \
                patch.object(self.controller.hud_toast, "show_toast",
                             wraps=self.controller.hud_toast.show_toast) as toast:
            self.window._browse()
            self.assertTrue(idle.wait(3000))
            self.hub._overwrite_prompt.overwrite_button.click()
            self.assertTrue(idle.wait(3000))
            retry = toast.call_args.kwargs["on_retry"]
        self.assertEqual(target.read_bytes(), b"original contents")
        saved.assert_not_called()
        self.assertEqual(self.saved_toasts[-1][0], "保存图片失败")
        self.assertFalse(self.window.isVisible())
        self.assertTrue(callable(retry))
        retry()
        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.window.query.text(), str(self.root))

        output = self.base / "重试成功.png"
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.base)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(output), "PNG")):
            self.window._browse()
            self.assertTrue(idle.wait(3000))
        self.assertEqual(QImage(str(output)), image)
        saved.assert_called_once_with(str(output))
        self.assertFalse(self.window.isVisible())

        retry()
        self.assertFalse(self.window.isVisible(), "一次重试成功后，旧通知不应重新打开目录选择")

    def test_retry_from_an_old_image_cannot_replace_a_new_save(self):
        image = QImage(str(self.image_path))
        self.hub.save_image(image)
        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(self.root / "bad.png"), "PNG")), \
                patch("search_hub.save_image_atomic", return_value=False), \
                patch.object(self.controller.hud_toast, "show_toast") as toast:
            self.window._browse()
            self.assertTrue(idle.wait(3000))
            retry = toast.call_args.kwargs["on_retry"]
        second = image.copy()
        second.fill(QColor("red"))
        self.hub.save_image(second)
        retry()
        self.assertEqual(self.hub._pending_save.image, second)
        self.window.reject()
        retry()
        self.assertFalse(self.window.isVisible())
        self.assertIsNone(self.hub._pending_save)

    def test_filename_without_extension_cannot_replace_an_existing_png_without_confirmation(self):
        target = self.root / "同名图片.png"
        target.write_bytes(b"existing image")
        original = QImage(str(self.image_path))
        self.hub.save_image(original)
        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName",
                      return_value=(str(target.with_suffix("")), "PNG")) as filename:
            self.window._browse()
            self.assertTrue(idle.wait(3000))
        confirm = self.hub._overwrite_prompt
        self.assertIsNotNone(confirm)
        self.assertEqual(target.read_bytes(), b"existing image")
        self.assertEqual(confirm.path_edit.text(), str(target))
        self.assertTrue(confirm.cancel_button.isDefault())
        self.assertTrue(filename.call_args.kwargs["options"] & QFileDialog.DontConfirmOverwrite)
        QTest.keyClick(confirm.cancel_button, Qt.Key_Return)
        APP.processEvents()
        self.assertTrue(self.window.isVisible())

        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(target), "PNG")):
            self.window._browse()
            self.assertTrue(idle.wait(3000))
            self.hub._overwrite_prompt.overwrite_button.click()
            self.assertTrue(idle.wait(3000))
        self.assertEqual(QImage(str(target)), original)

    def test_close_dismisses_an_unconfirmed_overwrite_and_preserves_the_file(self):
        target = self.root / "已有.png"
        target.write_bytes(b"keep this file")
        callback = Mock()
        self.hub.save_image(QImage(str(self.image_path)), saved_callback=callback)
        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(target), "PNG")):
            self.window._browse()
            self.assertTrue(idle.wait(3000))
        self.assertIsNotNone(self.hub._overwrite_prompt)
        self.hub.close()
        APP.processEvents()
        self.assertIsNone(self.hub._overwrite_prompt)
        self.assertEqual(target.read_bytes(), b"keep this file")
        callback.assert_not_called()

    def test_new_file_created_during_encoding_is_not_overwritten(self):
        from PyQt5.QtGui import QImageWriter

        target = self.root / "写入期间新建.png"
        source = QImage(str(self.image_path))
        write = QImageWriter.write
        saved = Mock()
        self.hub.save_image(source, saved_callback=saved)

        def finish_encoding(writer, image):
            result = write(writer, image)
            target.write_bytes(b"created by another app")
            return result

        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(target), "PNG")), \
                patch.object(QImageWriter, "write", new=finish_encoding):
            self.window._browse()
            self.assertTrue(idle.wait(3000))
        self.assertEqual(target.read_bytes(), b"created by another app")
        saved.assert_not_called()
        self.assertIn("同名文件", self.saved_toasts[-1][1])
        self.assertEqual(list(self.root.glob(".LumiPin-*")), [])

    def test_canceling_filename_returns_to_directory_picker_with_the_original_image(self):
        image = QImage(str(self.image_path))
        saved = Mock()
        self.hub.save_image(image, "保存截图", saved)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=("", "")):
            self.window._browse()
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.window.saving)
        self.assertEqual(self.window.query.text(), str(self.root))
        saved.assert_not_called()
        output = self.base / "重新选择后.png"
        idle = QSignalSpy(self.hub._image_saves.idle)
        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.base)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(output), "PNG")) as dialog:
            self.window._browse()
            self.assertTrue(idle.wait(3000))
        self.assertEqual(dialog.call_args.args[1], "保存截图")
        saved.assert_called_once_with(str(output))
        self.assertEqual(QImage(str(output)), image)

    def test_confirmed_save_writes_in_background_and_updates_ui_after_commit(self):
        output = self.root / "后台保存.png"
        entered, release = threading.Event(), threading.Event()
        saved, encoder_threads, drained = [], [], []
        ui_thread = threading.get_ident()
        image = QImage(str(self.image_path))
        self.hub.save_image(image, saved_callback=lambda path: saved.append((path, threading.get_ident())))

        def delayed_save(*args, **kwargs):
            encoder_threads.append(threading.get_ident())
            entered.set()
            if encoder_threads[-1] != ui_thread:
                release.wait(3)
            return save_image_atomic(*args, **kwargs)

        with patch("search_ui.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=(str(output), "PNG")), \
                patch("search_hub.save_image_atomic", side_effect=delayed_save):
            try:
                self.window._browse()
                self.assertTrue(entered.wait(1))
                self.assertNotIn(ui_thread, encoder_threads, "图像编码阻塞界面线程")
                self.assertFalse(self.window.isVisible())
                self.assertFalse(output.exists())
                self.assertFalse(saved)
                self.assertTrue(self.hub.defer_quit_for_saves(lambda: drained.append(output.is_file())))
                self.assertFalse(drained)
                self.hub.save_image(image, saved_callback=lambda path: saved.append(("duplicate", path)))
                self.window._browse()
                self.assertEqual(self.saved_toasts[-1][0], "该文件正在保存")
            finally:
                release.set()
            deadline = time.monotonic() + 3
            while not drained and time.monotonic() < deadline:
                QTest.qWait(10)
        self.assertEqual(drained, [True])
        self.assertEqual(saved, [(str(output), ui_thread)])
        self.assertEqual(len(encoder_threads), 1)
        self.assertEqual(QImage(str(output)), image)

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

    def test_pasted_full_directory_confirms_on_first_enter_while_index_search_is_busy(self):
        destination = self.base / "索引之外的保存目录"
        destination.mkdir()
        started, release = threading.Event(), threading.Event()

        def busy_index(*args, **kwargs):
            started.set()
            release.wait(4)
            return []

        self.hub.save_image(QImage(str(self.image_path)))
        with patch("search_service.FileAppPluginHost.query_opened_explorer_folders", return_value=[]), \
                patch.object(self.hub.service.engine, "search", side_effect=busy_index) as indexed_search, \
                patch("search_hub.QFileDialog.getSaveFileName", return_value=("", "")) as save:
            try:
                self.window.query.setText("普通目录关键词")
                self.window.debounce.stop()
                self.window._request()
                self.assertTrue(started.wait(1))
                self.window.query.setText(f'"{destination}"')
                QTest.keyClick(self.window.query, Qt.Key_Return)
                deadline = time.monotonic() + 1.5
                while not save.called and time.monotonic() < deadline:
                    QTest.qWait(10)
                save.assert_called_once()
                self.assertEqual(Path(save.call_args.args[2]).parent, destination)
                self.assertEqual(indexed_search.call_count, 1)
            finally:
                release.set()

    def test_pasted_file_opens_on_first_enter_while_index_search_is_busy(self):
        target = self.base / "索引外 参考图.png"
        target.write_bytes(self.image_path.read_bytes())
        started, release = threading.Event(), threading.Event()

        def busy_index(*args, **kwargs):
            started.set()
            release.wait(4)
            return []

        self.window.show()
        with patch("search_service.FileAppPluginHost.query_opened_explorer_folders", return_value=[]), \
                patch.object(self.hub.service.engine, "search", side_effect=busy_index) as indexed_search, \
                patch("search_ui.ShellInterop.execute_item", return_value=True) as opened:
            try:
                self.window.query.setText("普通文件关键词")
                self.window.debounce.stop()
                self.window._request()
                self.assertTrue(started.wait(1))
                self.window.query.setText(f'"{target}"')
                QTest.keyClick(self.window.query, Qt.Key_Return)
                deadline = time.monotonic() + 1.5
                while not opened.called and time.monotonic() < deadline:
                    QTest.qWait(10)
                self.wait_shell_action()
                opened.assert_called_once_with(str(target), "open_path", cancel=self.window._shell_task._cancel)
                self.assertEqual(indexed_search.call_count, 1)
                self.assertFalse(self.window.isVisible())
            finally:
                release.set()

    def test_pasted_file_can_be_located_before_search_results_arrive(self):
        target = self.base / "索引外 交付稿.txt"
        target.write_text("test", encoding="utf-8")
        self.window.show()
        self.feed("参考图")
        self.window.query.setText(f'"{target}"')
        with patch("search_ui.ShellInterop.open_folder_and_select_item", return_value=True) as located:
            QTest.keyClick(self.window.query, Qt.Key_Return, Qt.AltModifier)
            self.assertIsNotNone(self.hub.service._future)
            self.hub.service._future.result(2)
            APP.processEvents()
            self.wait_shell_action()
            located.assert_called_once_with(str(target), cancel=self.window._shell_task._cancel)
        self.assertFalse(self.window.isVisible())

    def test_pasted_image_can_be_copied_as_path_or_pinned_before_results_arrive(self):
        target = self.base / "索引外 参考图.png"
        target.write_bytes(self.image_path.read_bytes())
        self.window.present(initial=str(target))
        with patch.object(QApplication, "clipboard") as clipboard:
            QTest.keyClick(self.window.query, Qt.Key_C, Qt.ControlModifier | Qt.ShiftModifier)
            self.hub.service._future.result(2)
            APP.processEvents()
            clipboard.return_value.setText.assert_called_once_with(str(target))
        self.assertTrue(self.window.isVisible())

        self.window.present(initial=str(target))
        QTest.keyClick(self.window.query, Qt.Key_Return, Qt.ControlModifier)
        self.hub.service._future.result(2)
        APP.processEvents()
        self.assertEqual(self.pins, [str(target)])

    def test_pasted_path_respects_file_dialog_context(self):
        target = self.base / "索引外文件.txt"
        target.touch()
        self.window.show()
        self.window._context = SimpleNamespace(hwnd=123, is_file_dialog=True)
        self.window.query.setText(str(target))
        with patch("search_ui.FileAppPluginHost.jump_captured_file_dialog", return_value=True) as jump, \
                patch("search_ui.ShellInterop.execute_item") as opened:
            QTest.keyClick(self.window.query, Qt.Key_Return)
            self.hub.service._future.result(2)
            APP.processEvents()
            self.wait_shell_action()
            self.assertEqual(jump.call_args.args, (self.window._context, str(target)))
            opened.assert_not_called()

    def test_slow_file_dialog_jump_does_not_block_search_or_dispatch_after_cancel(self):
        self.window.show()
        self.feed("参考图")
        self.window._context = SimpleNamespace(hwnd=123, is_file_dialog=True)
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        dispatched = []

        def slow_jump(context, path, *, cancel):
            entered.set()
            release.wait(.6)
            if not cancel.is_set():
                dispatched.append(path)
            returned.set()
            return bool(dispatched)

        try:
            with patch("search_ui.FileAppPluginHost.jump_captured_file_dialog", side_effect=slow_jump), \
                    patch("search_ui.ShellInterop.execute_item") as opened:
                QTest.keyClick(self.window.query, Qt.Key_Return)
                self.assertTrue(entered.wait(1))
                self.assertFalse(returned.is_set(), "搜索窗口等待了文件对话框返回")
                self.assertFalse(self.window.open_btn.isEnabled())
                self.feed("素材")
                status = self.window.status.text()
                release.set()
                self.wait_shell_action()
                self.assertFalse(dispatched)
                self.assertTrue(self.window.isVisible())
                self.assertEqual(self.window.status.text(), status)
                opened.assert_not_called()
        finally:
            release.set()

    def test_cancel_or_change_scope_clears_pending_file_path_action(self):
        target = self.base / "索引外文件.txt"
        target.touch()
        check_path = self.hub.service._search_path
        for operation in ("cancel", "scope"):
            with self.subTest(operation=operation):
                started, release = threading.Event(), threading.Event()

                def slow_check(token, path, folders_only, cancel):
                    started.set()
                    release.wait(3)
                    check_path(token, path, folders_only, cancel)

                self.window.present(initial=str(target))
                with patch.object(self.hub.service, "_search_path", side_effect=slow_check), \
                        patch("search_ui.ShellInterop.execute_item") as opened:
                    try:
                        QTest.keyClick(self.window.query, Qt.Key_Return)
                        self.assertTrue(started.wait(1))
                        lookup = self.hub.service._future
                        if operation == "cancel":
                            self.window.reject()
                        else:
                            self.window.scope.setCurrentIndex(self.window.scope.findData("history"))
                            self.window.debounce.stop()
                    finally:
                        release.set()
                    lookup.result(2)
                    APP.processEvents()
                    opened.assert_not_called()

    def test_editing_or_canceling_cannot_confirm_a_directory_from_an_old_check(self):
        for operation in ("edit", "cancel", "browse"):
            with self.subTest(operation=operation):
                first = str(self.root)
                second = str(self.base)
                started, release = threading.Event(), threading.Event()
                check_path = self.hub.service._search_path

                def slow_check(token, path, folders_only, cancel):
                    if path == first:
                        started.set()
                        release.wait(3)
                    check_path(token, path, folders_only, cancel)

                self.window.present(folders_only=True, initial=first)
                with patch.object(self.hub.service, "_search_path", side_effect=slow_check), \
                        patch("search_hub.ShellInterop.execute_item") as opened:
                    try:
                        QTest.keyClick(self.window.query, Qt.Key_Return)
                        self.assertTrue(started.wait(1))
                        old_check = self.hub.service._future
                        if operation == "edit":
                            self.window.query.setText(second)
                            QTest.keyClick(self.window.query, Qt.Key_Return)
                            self.hub.service._future.result(2)
                            APP.processEvents()
                            opened.assert_called_once_with(second)
                        elif operation == "cancel":
                            self.window.reject()
                        else:
                            def browse(*args):
                                release.set()
                                old_check.result(2)
                                APP.processEvents()
                                opened.assert_not_called()
                                return second

                            with patch("search_ui.QFileDialog.getExistingDirectory", side_effect=browse):
                                self.window._browse()
                            opened.assert_called_once_with(second)
                    finally:
                        release.set()
                    old_check.result(2)
                    APP.processEvents()
                    if operation == "cancel":
                        opened.assert_not_called()
                    else:
                        opened.assert_called_once_with(second)

    def test_file_path_is_not_used_as_a_save_directory(self):
        self.hub.save_image(QImage(str(self.image_path)))
        self.window.query.setText(str(self.image_path))
        with patch("search_hub.QFileDialog.getSaveFileName") as save:
            QTest.keyClick(self.window.query, Qt.Key_Return)
            self.hub.service._future.result(2)
            APP.processEvents()
        save.assert_not_called()
        self.assertTrue(self.window.isVisible())
        self.assertIn("目录暂不可用", self.window.status.text())

    def test_keyword_search_refreshes_explorer_context_after_checking_a_full_path(self):
        with patch("search_service.FileAppPluginHost.query_opened_explorer_folders", return_value=[]) as opened:
            self.window.present(folders_only=True, initial=str(self.root))
            self.window.debounce.stop()
            self.window._request()
            self.hub.service._future.result(2)
            opened.assert_not_called()
            self.window.query.setText("素材")
            self.window.debounce.stop()
            self.window._request()
            self.hub.service._future.result(2)
            opened.assert_called_once()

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
            listen = stack.enter_context(patch("main.QTcpServer.listen"))
            stack.enter_context(patch("main.GlobalShortcutManager.register_shortcut", return_value=1))
            stack.enter_context(patch("main.PinWindow.show"))
            controller = main.LumiPinController(APP, listen_for_commands=False)
            listen.assert_not_called()
            controller.dock.setAttribute(Qt.WA_DontShowOnScreen)
            controller.search.window.setAttribute(Qt.WA_DontShowOnScreen)
            controller.actions.panel.setAttribute(Qt.WA_DontShowOnScreen)
            try:
                self.assertTrue(controller.pin_from_file(str(self.image_path)))
                pin = controller.pin_windows[-1]
                self.assertEqual(pin.source_path, str(self.image_path))
                pin.save_to_file()
                self.assertIsNotNone(controller.search._pending_save)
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
