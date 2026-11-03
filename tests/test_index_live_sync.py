"""增量索引同步的失败隔离与退避：坏名称、无权访问和写库失败不再让整批每秒循环重试。"""
from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 遵循生产环境 DLL 加载顺序。
from PyQt5.QtCore import QCoreApplication
from config_manager import ConfigManager
from search_core import live_index as li
from search_core.engine import FileSearchEngine
from search_core.global_index import _GlobalWatch
from search_service import SearchService

APP = QCoreApplication.instance() or QCoreApplication([])


def make_unencodable(folder, name="Bad\udc80Name.txt", is_dir=False):
    """创建含孤立代理的名称（NTFS 允许，但无法编码为 UTF-8 写入 SQLite）；文件系统不支持时跳过测试。"""
    path = os.path.join(str(folder), name)
    try:
        if is_dir:
            os.mkdir(path)
        else:
            with open(path, "w"):
                pass
    except (OSError, UnicodeError, ValueError) as exc:
        raise unittest.SkipTest(f"无法创建孤立代理名称：{exc!r}")
    return path


def identities(paths):
    return {os.path.normcase(str(p)) for p in paths}


class LiveSyncIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "Watched"
        self.root.mkdir()
        self.keep = self.root / "Keep.txt"
        self.keep.write_text("keep")
        self.locked = self.root / "Locked"
        self.locked.mkdir()
        self.inside = self.locked / "Inside.txt"
        self.inside.write_text("inside")
        self.engine = FileSearchEngine(self.base / "index.db", [self.root])
        self.engine.rebuild_index_sync()
        self.live = li.LiveIndex(self.engine)

    def tearDown(self):
        self.live.stop()
        self.tmp.cleanup()

    def fake_clock(self):
        """把退避计时换成手动推进的时钟，不必真实等待 1→2→4→8 秒。"""
        self.now = 1000.0
        clock = patch.object(li, "time", SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)

    def deny(self, *folders):
        """模拟这些目录拒绝列出内容（PermissionError），其余目录照常读取。"""
        denied, real = identities(folders), os.scandir

        def scandir(path):
            if os.path.normcase(os.fspath(path)) in denied:
                raise PermissionError(13, "拒绝访问", os.fspath(path))
            return real(path)
        return patch.object(li.os, "scandir", scandir)

    def db_paths(self):
        with closing(sqlite3.connect(self.engine.db_path)) as db:
            return identities(row[0] for row in db.execute("SELECT path FROM file_index"))

    def memory_paths(self):
        return identities(e.path for e in self.engine._entries)

    def test_unencodable_name_is_skipped_and_batch_is_not_retried(self):
        bad = make_unencodable(self.root)
        fresh = self.root / "Fresh.txt"
        fresh.write_text("new")
        sync = self.live.sync_paths = MagicMock(wraps=self.live.sync_paths)
        consumer = threading.Thread(target=self.live._consume, daemon=True)
        with self.assertLogs("search_core.live_index", "WARNING") as logs:
            consumer.start()
            self.live.pending.put(str(self.root))
            self.live.pending.put(str(fresh))
            deadline = time.monotonic() + 5
            while not self.live.revision and time.monotonic() < deadline:
                time.sleep(.02)
            time.sleep(1.3)  # 旧逻辑会在 1 秒后把整批放回队列；这里确认不再重试
            self.live.pending.put(str(self.root))  # 再次扫描同一目录，不重复记日志
            time.sleep(.4)
            self.live.stop()
            consumer.join(2)
        self.assertFalse(consumer.is_alive())
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(self.live.revision, 1)
        self.assertEqual(len(logs.records), 1, logs.output)
        self.assertIn("\\udc80", logs.output[0])
        self.assertIn(os.path.normcase(str(fresh)), self.db_paths())
        self.assertIn(os.path.normcase(str(fresh)), self.memory_paths())
        self.assertNotIn(os.path.normcase(bad), self.memory_paths())
        self.assertFalse(self.live._retry_due or self.live._failures or self.live._deferred)
        self.assertTrue(self.live.pending.empty())

    def test_persistent_permission_error_backs_off_then_gives_up_keeping_entries(self):
        self.fake_clock()
        fresh = self.root / "Fresh.txt"
        fresh.write_text("new")
        locked, key = str(self.locked), self.live._retry_key(str(self.locked))
        kept = identities([self.locked, self.inside])
        delays = []
        with self.deny(self.locked), self.assertLogs("search_core.live_index", "DEBUG") as logs:
            self.live._sync_batch({locked, str(fresh)})
            self.assertIn(os.path.normcase(str(fresh)), self.db_paths())  # 同批其他路径照常写入
            for _ in range(10):
                if key not in self.live._retry_due:
                    break
                due = self.live._retry_due[key][1]
                delays.append(due - self.now)
                self.now = due
                self.assertEqual(identities(self.live._take_due_retries()), {key})
                self.live._sync_batch({locked})
            self.live._sync_batch({locked})  # 放弃后又收到新通知：仍尝试一次，失败只记 debug，不再安排重试
        self.assertEqual(delays, [1, 2, 4, 8])
        self.assertEqual(self.live._failures[key], li.SYNC_RETRY_LIMIT)
        self.assertIn(key, self.live._given_up)
        self.assertIsNone(self.live._next_retry_wait())
        warnings = [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING]
        self.assertEqual(len(warnings), 2, warnings)  # 只在首次失败和放弃时记 warning
        self.assertIn("不再重试", warnings[1])
        self.assertLessEqual(kept, self.db_paths())  # 无权访问不当作删除
        self.assertLessEqual(kept, self.memory_paths())
        self.assertTrue(self.engine.search("Inside"))

    def test_unreadable_subfolder_keeps_its_entries_while_tree_syncs(self):
        # 类似 Documents 下拒绝列出内容的 My Music 联接点：整根补扫照常提交，只保留该目录下的原有条目。
        self.keep.unlink()
        fresh = self.root / "Fresh.txt"
        fresh.write_text("new")
        with self.deny(self.locked):
            self.assertEqual(self.live.sync_paths([str(self.root)]), {})
            failed = self.live.sync_paths([str(self.root), str(self.inside)])
        paths = self.db_paths()
        self.assertIn(os.path.normcase(str(fresh)), paths)
        self.assertNotIn(os.path.normcase(str(self.keep)), paths)
        self.assertLessEqual(identities([self.locked, self.inside]), paths)
        self.assertLessEqual(identities([self.locked, self.inside]), self.memory_paths())
        # 本身收到通知、却位于无法读取目录内的路径，交给退避重试。
        self.assertEqual(identities(failed), identities([self.inside]))

    def test_database_errors_defer_whole_batch_without_counting_paths(self):
        fresh, other = self.root / "Fresh.txt", self.root / "Other.txt"
        fresh.write_text("new")
        other.write_text("other")
        real, calls = li.index_connection, []

        def flaky(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real(*args, **kwargs)
        consumer = threading.Thread(target=self.live._consume, daemon=True)
        with patch.object(li, "index_connection", flaky), \
                self.assertLogs("search_core.live_index", "INFO") as logs:
            consumer.start()
            self.live.pending.put(str(fresh))
            deadline = time.monotonic() + 5
            while not calls and time.monotonic() < deadline:
                time.sleep(.02)
            self.live.pending.put(str(other))  # 写库退避期间新到的路径并入延后批次
            while not self.live.revision and time.monotonic() < deadline:
                time.sleep(.02)
        self.live.stop()
        consumer.join(2)
        self.assertFalse(consumer.is_alive())
        self.assertEqual(len(calls), 2)  # 首次失败 + 到期后整批写入一次
        self.assertLessEqual(identities([fresh, other]), self.db_paths())
        self.assertEqual((self.live._failures, self.live._given_up, self.live._deferred), ({}, set(), set()))
        self.assertEqual([r.levelno for r in logs.records], [logging.WARNING, logging.INFO], logs.output)

    def test_unexpected_batch_error_falls_back_to_single_paths(self):
        self.fake_clock()
        fresh = self.root / "Fresh.txt"
        fresh.write_text("new")
        poison = str(self.root / "Poison.txt")
        real = self.live.sync_paths

        def sync(paths):
            if any("Poison" in p for p in paths):
                raise ValueError("模拟意外异常")
            return real(paths)
        self.live.sync_paths = sync
        with self.assertLogs("search_core.live_index", "WARNING") as logs:
            self.live._sync_batch({poison, str(fresh)})
        self.assertIn(os.path.normcase(str(fresh)), self.db_paths())
        self.assertEqual(identities(p for p, _ in self.live._retry_due.values()), identities([poison]))
        self.assertEqual(len(logs.records), 1, logs.output)
        self.assertIsNotNone(logs.records[0].exc_info)  # 意外异常首次记下调用栈


class GlobalWatchRetryTests(unittest.TestCase):
    def test_sync_without_result_needs_no_retry(self):
        # 全盘索引的监听只把变更入队、返回 None，共用的消费逻辑应视为成功。
        engine = SimpleNamespace(custom_roots=[], enqueue_changes=MagicMock(return_value=None))
        watch = _GlobalWatch(engine)
        watch._sync_batch({"C:\\Data\\a.txt"})
        engine.enqueue_changes.assert_called_once_with({"C:\\Data\\a.txt"})
        self.assertFalse(watch._failures or watch._retry_due or watch._deferred)


class UnencodableNameRebuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "Desktop"
        self.root.mkdir()
        self.normal = self.root / "Normal.txt"
        self.normal.write_text("normal")

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_rebuild_skips_unencodable_names_with_one_warning(self):
        make_unencodable(self.root)
        bad_dir = make_unencodable(self.root, "Dir\udc81", is_dir=True)
        with open(os.path.join(bad_dir, "Hidden.txt"), "w"):
            pass
        engine = FileSearchEngine(self.base / "index.db", [self.root])
        with self.assertLogs(level="WARNING") as logs:
            count, _ = engine.rebuild_index_sync()
        skipped = [r.getMessage() for r in logs.records if "UTF-8" in r.getMessage()]
        self.assertEqual(len(skipped), 1, logs.output)  # 每次重建最多一条汇总 warning
        self.assertIn("跳过 2 个", skipped[0])
        self.assertEqual(count, 1)
        self.assertEqual(identities(r.path for r in engine.search("Normal")), identities([self.normal]))
        with closing(sqlite3.connect(engine.db_path)) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT name FROM file_index")], ["Normal.txt"])

    def test_service_still_starts_global_index(self):
        make_unencodable(self.root)
        service = SearchService(ConfigManager(self.base / "config"), legacy=self.base / "missing", start=False)
        try:
            with patch.object(FileSearchEngine, "_default_roots", return_value=[self.root]), \
                    patch("search_service.LiveIndex") as live_cls, \
                    patch("search_service.GlobalFileIndex") as global_cls, \
                    self.assertNoLogs(level="ERROR"):
                service.configure(service.settings)
                service._config_future.result(10)
            live_cls.return_value.start.assert_called_once()
            global_cls.assert_called_once()
            global_cls.return_value.start.assert_called_once()
            self.assertTrue(service.engine.search("Normal"))
        finally:
            service.close()
            service._maintenance.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
