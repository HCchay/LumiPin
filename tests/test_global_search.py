"""全盘检索隔离验证：深层资源、持久化、原生通知和查询合并。"""
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 遵循生产环境 DLL 加载顺序。
from PyQt5.QtCore import QCoreApplication
from search_core.global_index import GlobalFileIndex, fixed_drives
from search_core.engine import FileSearchEngine, HAS_PYPINYIN
from search_service import SearchService, validate_settings
from config_manager import ConfigManager

APP = QCoreApplication.instance() or QCoreApplication([])


class GlobalSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "resources"
        self.root.mkdir()
        self.db_path = self.base / "index/global.db"
        self.index = GlobalFileIndex(self.db_path, [self.root])

    def tearDown(self):
        self.index.stop()
        self.tmp.cleanup()

    def drain(self, index=None):
        index = index or self.index
        with closing(index._connect()) as db:
            index._prepare(db)
            # 已完成的索引启动时不再递归补扫；这里让延迟的离线变化校验立即到期，模拟“启动并空闲到追平”。
            index._catchup_due = 0
            while True:
                while row := db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid LIMIT 1").fetchone():
                    index._scan_directory(db, row[0], bool(row[1]))
                if index._verify_due_step(db) is None:
                    break
            index.count = db.execute("SELECT count(*) FROM files").fetchone()[0]

    def search(self, query, **kwargs):
        engine = FileSearchEngine(self.base / "small/index.db", [self.root])
        return engine.search(query, extra_entries=self.index.candidates(query, **kwargs))

    def wait(self, predicate, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(.03)
        self.fail(f"索引等待超时：{self.index.errors}")

    def test_deep_event_folder_children_and_filename_match_after_reopen(self):
        parent = self.root.joinpath(*[f"层级{i}" for i in range(12)], "Event168")
        parent.mkdir(parents=True)
        child = parent / "背景.png"
        child.write_bytes(b"png")
        direct = self.root / "Event168Main.prefab"
        direct.write_text("prefab")
        (self.root / "Event169.prefab").touch()
        self.drain()
        reopened = GlobalFileIndex(self.db_path, [self.root])
        self.assertEqual(reopened.count, self.index.count)
        paths = {e.path for e in reopened.candidates("event 168")}
        self.assertIn(str(child), paths)
        self.assertIn(str(direct), paths)
        result = self.search("event 168")
        self.assertLess([r.path for r in result].index(str(direct)), [r.path for r in result].index(str(child)))
        self.assertNotIn(str(self.root / "Event169.prefab"), [r.path for r in result])
        self.assertEqual({r.path for r in self.search("event 168 ext:png")}, {str(child)})
        self.assertTrue(all(r.is_dir for r in self.search("event 168", folders_only=True)))

    def test_resume_cancelled_scan_then_remove_old_subtree(self):
        folder = self.root / "Event168"
        folder.mkdir()
        target = folder / "Document.txt"
        target.touch()
        with closing(self.index._connect()) as db:
            self.index._prepare(db)
            self.index._scan_directory(db, str(self.root))
            self.assertTrue(db.execute("SELECT 1 FROM pending_dirs WHERE path=?", (str(folder),)).fetchone())
        reopened = GlobalFileIndex(self.db_path, [self.root])
        self.drain(reopened)
        self.assertTrue(reopened.candidates("Document"))
        target.unlink()
        folder.rmdir()
        with closing(reopened._connect()) as db:
            reopened._scan_directory(db, str(self.root), recursive=False)
            self.assertFalse(db.execute("SELECT 1 FROM files WHERE path LIKE ?", (str(folder)+"%",)).fetchone())
        self.assertFalse(reopened.candidates("Document"))

    def test_removing_one_root_keeps_other_root_entries(self):
        second = self.base / "removable"
        second.mkdir()
        (self.root / "KeepMe.png").touch()
        (second / "DropMe.png").touch()
        both = GlobalFileIndex(self.db_path, [self.root, second])
        self.drain(both)
        self.assertTrue(both.candidates("KeepMe"))
        self.assertTrue(both.candidates("DropMe"))
        # 模拟移动硬盘拔出：根目录集合减少，但排除规则不变。
        only_first = GlobalFileIndex(self.db_path, [self.root])
        with closing(only_first._connect()) as db:
            only_first._prepare(db)
            paths = {row[0] for row in db.execute("SELECT path FROM files")}
        self.assertIn(str(self.root / "KeepMe.png"), paths)
        self.assertNotIn(str(second / "DropMe.png"), paths)
        self.assertEqual(only_first.count, len(paths))

    def test_metadata_notifications_do_not_rescan_existing_subtrees(self):
        folder = self.root / "Nested"
        folder.mkdir()
        target = folder / "image.png"
        target.touch()
        self.drain()
        with closing(self.index._connect()) as db:
            self.index._scan_directory(db, str(self.root), recursive=False)
            self.assertFalse(db.execute("SELECT 1 FROM pending_dirs").fetchone())
            new = self.root / "new"
            new.mkdir()
            (new / "child.txt").touch()
            self.index._scan_directory(db, str(self.root), recursive=False)
            self.assertEqual(db.execute("SELECT path FROM pending_dirs").fetchall(), [(str(new),)])

    def test_restart_checks_unchanged_directories_without_enumerating_all_files(self):
        (self.root / "Event168.txt").touch()
        self.drain()
        with patch("search_core.global_index.os.scandir", side_effect=AssertionError("未变化目录不必重新列举文件")):
            self.drain()
        self.assertTrue(self.index.candidates("event 168"))

    def test_delta_counter_is_correct_without_recounting_whole_table_for_status(self):
        old = self.root / "Old"
        old.mkdir()
        (old / "Event168.txt").touch()
        self.drain()
        self.assertEqual(self.index.count, 2)
        new = self.root / "New"
        new.mkdir()
        (new / "Other.txt").touch()
        with closing(self.index._connect()) as db:
            self.index._scan_directory(db, str(self.root), recursive=False)
            self.assertEqual(self.index.count, 3)
            self.index._scan_directory(db, str(new))
            self.assertEqual(self.index.count, 4)
            (old / "Event168.txt").unlink()
            old.rmdir()
            self.index._scan_directory(db, str(self.root), recursive=False)
            self.assertEqual(self.index.count, 2)
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 2)
            queries = []
            db.set_trace_callback(queries.append)
            self.index._notify(db, force=True)
            self.assertFalse(queries, "刷新状态不应再次扫描百万项文件索引")

    def test_rules_apply_to_ancestors_internal_database_and_reparse_points(self):
        hidden = self.root / "Secret"
        hidden.mkdir()
        (hidden / "Event168.txt").touch()
        (self.root / "Event168.tmp").touch()
        self.index.exclude_rules = ("secret", "*.tmp")
        self.drain()
        self.assertFalse(self.index.candidates("event 168"))
        self.assertFalse(self.index.allowed(str(hidden / "more/any.txt")))
        self.assertFalse(self.index.allowed(str(self.db_path)))
        normal = self.root / "Normal"
        normal.mkdir()
        (normal / "Visible.txt").touch()
        original = os.path.isjunction
        with patch("os.path.isjunction", side_effect=lambda p: str(p) == str(normal) or original(p)):
            with closing(self.index._connect()) as db:
                self.index._scan_directory(db, str(normal))
        self.assertFalse(self.index.candidates("Visible"))

    def test_literal_sql_wildcards_unicode_and_pinyin(self):
        for name in ("100%_Event168.txt", "10000Event168.txt", "参考文档.txt", "微信文档.txt", "O'Reilly.txt"):
            (self.root / name).touch()
        self.drain()
        self.assertEqual([r.name for r in self.index.candidates("100%_")], ["100%_Event168.txt"])
        if HAS_PYPINYIN:
            self.assertEqual([r.title for r in self.search("cankaowendang")], ["参考文档.txt"])
        self.assertEqual([r.title for r in self.search("wxwd")], ["微信文档.txt"])
        self.assertEqual([r.title for r in self.search("参考")], ["参考文档.txt"])
        self.assertEqual([r.name for r in self.index.candidates("O'Reilly")], ["O'Reilly.txt"])
        self.assertFalse(self.index.candidates("unknownvalue"))

    def test_unity_generated_caches_are_skipped_but_ordinary_library_is_searchable(self):
        project = self.root / "Game"
        (project / "ProjectSettings").mkdir(parents=True)
        (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3")
        (project / "Assets").mkdir()
        (project / "Library").mkdir()
        (project / "Library/Event168Cache.bin").touch()
        asset = project / "Assets/Event168.prefab"
        asset.touch()
        ordinary = self.root / "Library"
        ordinary.mkdir()
        resource = ordinary / "Event168Reference.png"
        resource.touch()
        self.drain()
        paths = {r.path for r in self.index.candidates("event 168")}
        self.assertIn(str(asset), paths)
        self.assertIn(str(resource), paths)
        self.assertNotIn(str(project / "Library/Event168Cache.bin"), paths)
        self.assertFalse(self.index.allowed(str(project / "Library/sub/new.png")))

    def test_query_cancellation_preserves_disk_index(self):
        (self.root / "Event168.txt").touch()
        self.drain()
        cancel = threading.Event()
        cancel.set()
        self.assertFalse(self.index.candidates("event 168", cancel=cancel))
        self.assertTrue(self.index.candidates("event 168"))

    def test_application_filter_is_applied_before_candidate_limit(self):
        for number in range(32):
            (self.root / f"UnityFolder{number:03}").mkdir()
        application = self.root / "UnityEditor.exe"
        application.touch()
        with closing(self.index._connect()) as db:
            self.index._scan_directory(db, str(self.root), recursive=False)
        candidates = self.index.candidates("app:unity", limit=20)
        self.assertEqual([entry.path for entry in candidates], [str(application)])

    def test_size_and_date_filters_count_only_accepted_candidates(self):
        for number in range(32):
            path = self.root / f"Report{number:03}.txt"
            path.touch()
            os.utime(path, (946684800, 946684800))  # 2000 年；不能挤掉后面的新文件。
        target = self.root / "ReportZZZZ.txt"
        target.write_bytes(b"x" * 2048)
        self.drain()
        for query in ("report size:>1KB", "report date:>=2020-01-01"):
            with self.subTest(query=query):
                candidates = self.index.candidates(query, limit=20)
                self.assertEqual([entry.path for entry in candidates], [str(target)])
        count_before = self.index.count
        cancel = threading.Event()
        stat = os.stat
        calls = []
        def cancel_during_metadata(path, **kwargs):
            calls.append(path)
            cancel.set()
            return stat(path, **kwargs)
        with patch("search_core.global_index.os.stat", side_effect=cancel_during_metadata):
            self.assertFalse(self.index.candidates("report size:>1KB", limit=20, cancel=cancel))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.index.count, count_before)

    def test_single_term_uses_name_index_and_query_temporarily_pauses_scan(self):
        (self.root / "UnityEditor.txt").touch()
        self.drain()
        queries = []
        connect = self.index._connect
        def traced():
            self.assertGreater(self.index._readers, 0)
            db = connect()
            db.set_trace_callback(queries.append)
            return db
        with patch.object(self.index, "_connect", side_effect=traced):
            self.assertTrue(self.index.candidates("unity"))
        self.assertTrue(any("FROM name_terms JOIN files" in sql for sql in queries))
        self.assertFalse(any("FROM terms JOIN files" in sql for sql in queries))
        self.assertEqual(self.index._readers, 0)

    def test_metadata_deadline_keeps_collected_results_without_more_io(self):
        paths = [self.root / f"BudgetReport{number}.txt" for number in range(4)]
        for path in paths:
            path.write_bytes(b"x" * 2048)
        self.drain()
        clock = [0.0]
        stat = os.stat
        calls = []
        def slow_stat(path, **kwargs):
            calls.append(path)
            clock[0] += .8
            return stat(path, **kwargs)
        with patch("search_core.global_index.time.monotonic", side_effect=lambda: clock[0]), \
                patch("search_core.global_index.os.stat", side_effect=slow_stat):
            candidates = self.index.candidates("budget report size:>1KB", limit=20)
        self.assertEqual([entry.path for entry in candidates], [str(path) for path in paths[:2]])
        self.assertEqual(calls, [str(path) for path in paths[:2]])
        self.assertTrue(self.index.query_limited)
        self.assertEqual(clock[0], 1.6, "预算耗尽后不得再读取文件元数据")
        cancel = threading.Event()
        calls.clear()
        clock[0] = 0
        def cancelled_stat(path, **kwargs):
            result = slow_stat(path, **kwargs)
            if len(calls) == 2:
                cancel.set()
            return result
        with patch("search_core.global_index.time.monotonic", side_effect=lambda: clock[0]), \
                patch("search_core.global_index.os.stat", side_effect=cancelled_stat):
            self.assertFalse(self.index.candidates("budget report size:>1KB", limit=20, cancel=cancel))
        self.assertEqual(len(calls), 2, "取消仍须停止继续读取及交付部分结果")
        # 当第二批 fetchmany 在 SQLite 内部触发 progress_handler OperationalError('interrupted') 时，
        # 第一批已通过元数据校验的条目也不应丢失。
        for number in range(4, 140):
            (self.root / f"BudgetReport{number:03d}.txt").write_bytes(b"x" * 2048)
        self.drain()
        clock[0] = 0.0
        calls.clear()
        def stat_expires_on_batch_boundary(path, **kwargs):
            calls.append(path)
            if len(calls) >= 128:
                clock[0] = 2.0
            return stat(path, **kwargs)
        with patch("search_core.global_index.time.monotonic", side_effect=lambda: clock[0]), \
                patch("search_core.global_index.os.stat", side_effect=stat_expires_on_batch_boundary):
            partial = self.index.candidates("budget report size:>1KB", limit=200)
        self.assertEqual(len(partial), 128)
        self.assertTrue(self.index.query_limited)
        from search_core.global_index import _GlobalWatch
        from search_core.live_index import LiveIndex
        self.assertEqual(_GlobalWatch.notify_filter, 0x03)
        self.assertEqual(LiveIndex.notify_filter, 0x1F)

    def test_directory_index_can_find_files_after_item_35000(self):
        from types import SimpleNamespace
        target = self.root / "TailEvent168.txt"
        target.touch()
        def entry(name):
            return SimpleNamespace(name=name,path=str(self.root / name),is_symlink=lambda:False,
                                   is_junction=lambda:False,is_dir=lambda **kwargs:False)
        entries = [entry(f"Earlier{i:05d}.txt") for i in range(35001)] + [entry(target.name)]
        from contextlib import nullcontext
        with patch("search_core.global_index.os.scandir", return_value=nullcontext(iter(entries))), \
                closing(self.index._connect()) as db:
            self.index._scan_directory(db, str(self.root))
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 35002)
        self.assertEqual([e.path for e in self.index.candidates("tail event 168")], [str(target)])

    def test_stop_interrupts_bulk_sql_write_and_preserves_resume_queue(self):
        from types import SimpleNamespace
        from contextlib import nullcontext
        rows = [SimpleNamespace(name=f"Event{i:05d}.txt",path=str(self.root / f"Event{i:05d}.txt"),
                                is_symlink=lambda:False,is_junction=lambda:False,
                                is_dir=lambda **kwargs:False) for i in range(20000)]
        status = []
        self.index.status_callback = status.append
        original = self.index._scan_directory
        write_started = threading.Event()
        def scan(db, directory, recursive=True, commit=True):
            calls = 0
            def cancel_write():
                nonlocal calls
                calls += 1
                if calls >= 10:
                    write_started.set()
                    self.index.stop_event.set()
                    return 1
                return 0
            db.set_progress_handler(cancel_write, 1000)
            return original(db, directory, recursive, commit)
        with patch("search_core.global_index.os.scandir", return_value=nullcontext(iter(rows))), \
                patch.object(self.index, "_scan_directory", side_effect=scan):
            self.index._run()
        self.assertTrue(write_started.is_set())
        self.assertFalse(any("中断" in text for text in status))
        with closing(self.index._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 0)
            self.assertTrue(db.execute("SELECT 1 FROM pending_dirs").fetchone())

    def test_cancel_name_index_upgrade_is_retryable(self):
        from types import SimpleNamespace
        from contextlib import nullcontext
        target = self.root / "Event168Last.txt"
        target.touch()
        names = [f"Name{i:04d}.txt" for i in range(1200)] + [target.name]
        entries = [SimpleNamespace(name=name,path=str(self.root / name),is_symlink=lambda:False,
                                   is_junction=lambda:False,is_dir=lambda **kwargs:False) for name in names]
        with patch("search_core.global_index.os.scandir", return_value=nullcontext(iter(entries))), \
                closing(self.index._connect()) as db:
            self.index._scan_directory(db, str(self.root))
            with db:
                db.execute("DELETE FROM state WHERE key='name_index_ready'")
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(sqlite3.OperationalError):
            GlobalFileIndex(self.db_path, [self.root], cancel=cancel)
        with closing(self.index._connect()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM state WHERE key='name_index_ready'").fetchone())
        reopened = GlobalFileIndex(self.db_path, [self.root])
        self.assertEqual([e.path for e in reopened.candidates("event 168")], [str(target)])

    def test_native_create_rename_delete_and_idle_stop(self):
        self.index.start()
        self.wait(lambda: not self.index.indexing and self.index.watcher.handles)
        folder = self.root / "Event168"
        folder.mkdir()
        target = folder / "背景.png"
        target.touch()
        self.wait(lambda: any(r.path == str(target) for r in self.index.candidates("event 168")))
        renamed = self.root / "Event169"
        folder.rename(renamed)
        self.wait(lambda: not self.index.candidates("event 168") and self.index.candidates("event 169"))
        (renamed / target.name).unlink()
        renamed.rmdir()
        self.wait(lambda: not self.index.candidates("event 169"))
        self.index.stop()
        self.assertFalse(self.index.thread.is_alive())
        self.assertFalse(self.index.watcher.handles)

    def test_native_content_modification_does_not_rewrite_name_index(self):
        target = self.root / "Event168.txt"
        target.write_text("before")
        self.index.start()
        self.wait(lambda: not self.index.indexing and self.index.watcher.handles and self.index.count)
        with closing(self.index._connect()) as db:
            generation = db.execute("SELECT generation FROM files WHERE path=?", (str(target),)).fetchone()[0]
        for value in range(12):
            target.write_text("content changed " + str(value))
            time.sleep(.02)
        time.sleep(.4)
        with closing(self.index._connect()) as db:
            self.assertEqual(db.execute("SELECT generation FROM files WHERE path=?", (str(target),)).fetchone()[0],
                             generation, "仅修改正文不应重新写入全盘名称索引")
        self.assertEqual(self.index.candidates("event 168")[0].size, target.stat().st_size)

    def test_service_uses_global_only_when_scope_is_default_and_keeps_pins(self):
        folder = self.root / "deep/a/b/c/d/e/Event168"
        folder.mkdir(parents=True)
        target = folder / "背景.png"
        target.touch()
        self.drain()
        config = ConfigManager(self.base / "config")
        service = SearchService(config, legacy=self.base / "missing", start=False)
        service.global_index = self.index
        service.engine.toggle_pin(str(target))
        received = []
        service.resultsReady.connect(lambda token, items: received.extend(items))
        try:
            service._search(1, "event 168", False, False)
            self.assertIn(str(target), [r.path for r in received])
            self.assertTrue(next(r for r in received if r.path == str(target)).is_pinned)
            service.engine.exclude_path(str(target))
            received.clear()
            service._search(2, "event 168", False, False)
            self.assertNotIn(str(target), [r.path for r in received])
            service.global_index = None
            with patch("search_service.GlobalFileIndex", side_effect=AssertionError("自定义范围不扫描全盘")):
                service.configure(validate_settings({"roots": [str(folder)]}))
                service._config_future.result(5)
        finally:
            service.close()
            service._maintenance.shutdown(wait=True)

    def test_default_service_indexes_a_drive_outside_quick_access_roots(self):
        target = self.root / "Event168.txt"
        target.touch()
        local = self.base / "Desktop"
        local.mkdir()
        config = ConfigManager(self.base / "default-config")
        service = SearchService(config, legacy=self.base / "missing", start=False)
        try:
            with patch("search_core.global_index.fixed_drives", return_value=[self.root]), \
                    patch.object(FileSearchEngine, "_default_roots", return_value=[local]):
                service.configure(service.settings)
                service._config_future.result(5)
            self.wait(lambda: service.global_index.candidates("event 168"))
            self.assertFalse(service.engine.search("event 168"))
            received = []
            service.resultsReady.connect(lambda token, items: received.extend(items))
            service._search(3, "event 168", False, False)
            self.assertIn(str(target), [r.path for r in received])
        finally:
            service.close()
            service._maintenance.shutdown(wait=True)
        self.assertFalse(service.global_index.thread.is_alive())
        self.assertFalse(service.global_index.watcher.handles)


if __name__ == "__main__":
    unittest.main()
