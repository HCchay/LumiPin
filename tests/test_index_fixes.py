"""全盘索引修复回归：启动不补扫、mtime 校验、节流、按需通知、退避重试、v2 维护，
以及复制中的 Unity 工程识别与重扫只写变化行。"""
from contextlib import closing, nullcontext
import ctypes
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # 遵循生产环境 DLL 加载顺序。
from search_core import global_index as gi
from search_core import live_index as li
from search_core.compact_index import CompactGlobalFileIndex
from search_core.global_index import GlobalFileIndex
from search_core.index_migration import MigratingGlobalIndex, _ReadyIndex

TICK = .05  # NTFS 时间戳按系统时钟节拍（约 16 ms）更新；建库后稍等再改，保证 mtime 可区分


class _FakeStop:
    """可控的停止事件：记录每次等待的秒数，可在第 N 次等待后变为“已停止”。"""

    def __init__(self, stop_after=None):
        self.flag, self.waits, self.stop_after = False, [], stop_after

    def is_set(self):
        return self.flag

    def set(self):
        self.flag = True

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.stop_after is not None and len(self.waits) >= self.stop_after:
            self.flag = True
        return self.flag


class IndexFixTests(unittest.TestCase):
    index_class = GlobalFileIndex

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "resources"
        self.root.mkdir()
        self.db_path = self.base / "index/global.db"

    def make(self, roots=None, **kwargs):
        index = self.index_class(self.db_path, roots or [self.root], **kwargs)
        self.addCleanup(index.stop)
        return index

    def touch(self, *parts):
        path = self.root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    @staticmethod
    def drain(index, db):
        while row := db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid LIMIT 1").fetchone():
            index._scan_directory(db, row[0], bool(row[1]))

    def build(self, index):
        """首次建库，并像 _work 一样在队列排空后记一次完整校验。"""
        with closing(index._connect()) as db:
            index._prepare(db)
            self.drain(index, db)
            index._finish_full_scan(db)

    def verify_all(self, index, db):
        """让离线变化校验立即到期，并像 _work 一样交替处理队列，直到校验完成。"""
        index._catchup_due = 0
        while index._verify_due_step(db) is not None:
            self.drain(index, db)
            if index._building:
                index._finish_full_scan(db)  # 与 _work 一致：递归补扫排空即记为一次完整校验
        self.drain(index, db)

    def indexed(self, index, name):
        with closing(index._connect()) as db:
            return {row[0] for row in db.execute("SELECT path FROM files WHERE name=?", (name,))}

    def paths(self, index, query, **kwargs):
        return {entry.path for entry in index.candidates(query, **kwargs)}

    def test_completed_index_restart_defers_catchup_without_queueing_roots(self):
        self.touch("A", "B", "AlphaOld.txt")
        self.build(self.make())
        reopened = self.make()
        with closing(reopened._connect()) as db:
            before = time.time()
            reopened._prepare(db)
            self.assertFalse(db.execute("SELECT 1 FROM pending_dirs").fetchone())
            due = float(dict(db.execute("SELECT key,value FROM state"))["catchup_due"])
        self.assertFalse(reopened._building)
        self.assertEqual(due, reopened._catchup_due)
        # 刚完成过完整校验：按最短间隔推迟，而不是启动即递归补扫。
        self.assertGreaterEqual(due, before + gi.CATCHUP_MIN_INTERVAL_S - 5)
        again = self.make()
        with closing(again._connect()) as db:
            again._prepare(db)
        self.assertLessEqual(again._catchup_due, due + 1e-6)  # 频繁重启沿用原到期时间，不会一直往后推
        with closing(again._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO state VALUES('catchup_due',?)", (repr(time.time() - 100),))
            db.execute("INSERT OR REPLACE INTO state VALUES('verified_at','0')")
        late = self.make()
        with closing(late._connect()) as db:
            now = time.time()
            late._prepare(db)
        # 遗留的到期时间已过：启动后仍先空闲一段时间，不与开机启动抢资源。
        self.assertGreaterEqual(late._catchup_due, now + gi.CATCHUP_MIN_STARTUP_DELAY_S - 1)
        self.assertLess(late._catchup_due, now + gi.CATCHUP_DELAY_S)

    def test_adding_root_queues_only_new_root(self):
        self.touch("KeepRoot.txt")
        self.build(self.make())
        extra = self.base / "extra"
        extra.mkdir()
        (extra / "AddedRoot.txt").write_bytes(b"x")
        both = self.make(roots=[self.root, extra])
        with closing(both._connect()) as db:
            both._prepare(db)
            self.assertEqual([row[0] for row in db.execute("SELECT path FROM pending_dirs")], [str(extra)])
            self.drain(both, db)
        self.assertEqual(self.indexed(both, "AddedRoot.txt"), {str(extra / "AddedRoot.txt")})
        self.assertEqual(self.indexed(both, "KeepRoot.txt"), {str(self.root / "KeepRoot.txt")})

    def test_flat_verify_catches_offline_add_delete_rename_and_new_subtree(self):
        self.touch("A", "B", "AlphaOld.txt")
        gone = self.touch("C", "CharlieGone.txt")
        self.touch("D", "DeltaInside.txt")
        self.build(self.make())
        time.sleep(TICK)
        added = self.touch("A", "B", "BravoNew.png")
        gone.unlink()
        (self.root / "D").rename(self.root / "E")
        deep = self.touch("A", "F", "G", "EchoDeep.txt")
        reopened = self.make()
        with closing(reopened._connect()) as db:
            reopened._prepare(db)
            self.assertIsNone(reopened._verify_due_step(db))  # 未到期时什么都不做
            self.verify_all(reopened, db)
        self.assertIsNone(reopened._catchup_due)
        self.assertEqual(self.indexed(reopened, "BravoNew.png"), {str(added)})
        self.assertFalse(self.indexed(reopened, "CharlieGone.txt"))
        self.assertEqual(self.indexed(reopened, "DeltaInside.txt"), {str(self.root / "E" / "DeltaInside.txt")})
        self.assertEqual(self.indexed(reopened, "EchoDeep.txt"), {str(deep)})
        self.assertEqual(self.paths(reopened, "BravoNew"), {str(added)})

    def test_legacy_database_runs_one_recursive_catchup_then_flat(self):
        orphan = self.touch("Orphan", "HotelInside.txt")
        index = self.make()
        self.build(index)
        with closing(index._connect()) as db, db:
            # 模拟旧版建立的库：没有 verified_at；旧版读不了的目录既没有 mtime 记录也没有子项。
            db.execute("DELETE FROM state WHERE key='verified_at'")
            db.execute("DELETE FROM directory_state WHERE path=?", (str(orphan.parent),))
            index._delete_file(db, str(orphan))
        reopened = self.make()
        with closing(reopened._connect()) as db:
            reopened._prepare(db)
            self.assertFalse(db.execute("SELECT 1 FROM pending_dirs").fetchone())  # 启动时仍不补扫
            self.verify_all(reopened, db)
            self.assertIn("verified_at", dict(db.execute("SELECT key,value FROM state")))
        self.assertEqual(self.indexed(reopened, "HotelInside.txt"), {str(orphan)})
        again = self.make()
        with closing(again._connect()) as db:
            again._prepare(db)
            again._catchup_due = 0
            self.assertIsNotNone(again._verify_due_step(db))
            self.assertFalse(db.execute("SELECT 1 FROM pending_dirs").fetchone())  # 之后只做扁平校验

    def test_interrupted_first_build_resumes_then_flat_verifies(self):
        early = self.touch("A", "AlphaEarly.txt")
        late = self.touch("Z", "ZuluLate.txt")
        index = self.make()
        with closing(index._connect()) as db:
            index._prepare(db)
            self.assertTrue(index._building)
            row = db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid LIMIT 1").fetchone()
            index._scan_directory(db, row[0], bool(row[1]))  # 只扫完根目录就退出，A、Z 仍在队列中
            self.assertTrue(db.execute("SELECT 1 FROM pending_dirs").fetchone())
        reopened = self.make()
        with closing(reopened._connect()) as db:
            reopened._prepare(db)
            self.assertFalse(reopened._recursive_catchup)  # 新版建立的库：续扫完成后只需扁平校验
            self.drain(reopened, db)
            reopened._catchup_due = 0
            self.assertIsNotNone(reopened._verify_due_step(db))
            self.assertFalse(db.execute("SELECT 1 FROM pending_dirs").fetchone())  # 没有再递归补扫
            self.verify_all(reopened, db)
            self.assertGreater(float(dict(db.execute("SELECT key,value FROM state"))["verified_at"]), 0)
        self.assertEqual(self.indexed(reopened, "AlphaEarly.txt"), {str(early)})
        self.assertEqual(self.indexed(reopened, "ZuluLate.txt"), {str(late)})

    def test_interrupted_legacy_catchup_resumes_queue_then_flat_verifies(self):
        orphan = self.touch("Orphan", "HotelInside.txt")
        index = self.make()
        self.build(index)
        with closing(index._connect()) as db, db:
            # 与上一用例相同的旧版库：没有 verified_at，Orphan 既没有 mtime 记录也没有子项。
            db.execute("DELETE FROM state WHERE key='verified_at'")
            db.execute("DELETE FROM directory_state WHERE path=?", (str(orphan.parent),))
            index._delete_file(db, str(orphan))
        first = self.make()
        with closing(first._connect()) as db:
            first._prepare(db)
            first._catchup_due = 0
            self.assertIsNotNone(first._verify_due_step(db))  # 到期：各盘根目录入队递归补扫
            self.assertEqual(dict(db.execute("SELECT key,value FROM state")).get("recursive_catchup"), "1")
            self.assertTrue(first._background_scan)
            row = db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid LIMIT 1").fetchone()
            first._scan_directory(db, row[0], bool(row[1]))  # 只扫完根目录就退出，Orphan 仍在队列中
            queued = [r[0] for r in db.execute("SELECT path FROM pending_dirs")]
        self.assertEqual(queued, [str(orphan.parent)])
        time.sleep(TICK)
        offline = self.touch("KiloOffline.txt")  # 停机期间改动已补扫过的根目录
        reopened = self.make()
        with closing(reopened._connect()) as db:
            reopened._prepare(db)
            self.assertFalse(reopened._recursive_catchup)  # 续接剩余队列，不再从各盘根目录重走
            self.assertTrue(reopened._background_scan)  # 续接的补扫同样按校验预算节流
            self.assertEqual([r[0] for r in db.execute("SELECT path FROM pending_dirs")], queued)
            self.drain(reopened, db)
            self.assertFalse(reopened._building)  # 排空后不直接记为完整校验
            self.verify_all(reopened, db)  # 到期的扁平校验补上停机期间的变化
            state = dict(db.execute("SELECT key,value FROM state"))
        self.assertIn("verified_at", state)
        self.assertNotIn("recursive_catchup", state)
        self.assertEqual(self.indexed(reopened, "HotelInside.txt"), {str(orphan)})
        self.assertEqual(self.indexed(reopened, "KiloOffline.txt"), {str(offline)})

    def test_background_catchup_queue_uses_verify_budget(self):
        index = self.make()
        with closing(index._connect()) as db:
            index._prepare(db)  # 根目录已在队列中
            index._background_scan = True
            index.stop_event = _FakeStop(stop_after=1)
            with patch.object(index, "_scan_batch", return_value=.2):
                index._work(db)
            self.assertEqual(index.stop_event.waits, [.2 * gi.VERIFY_THROTTLE_FACTOR])
            self.assertTrue(index._background_scan)
            with db:
                db.execute("DELETE FROM pending_dirs")
            index.stop_event = _FakeStop(stop_after=1)
            with patch.object(index, "_verify_due_step", return_value=.1):
                index._work(db)
            self.assertFalse(index._background_scan)  # 队列排空后，之后的通知队列恢复建库节奏
        index.stop_event = threading.Event()

    def test_full_rebuild_clears_fts_and_catchup_markers(self):
        index = self.make()
        self.build(index)
        with closing(index._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO state VALUES('fts_optimized','1')")
            db.execute("INSERT OR REPLACE INTO state VALUES('recursive_catchup','1')")
        rebuilt = self.make(exclude_rules=("node_modules",))  # 排除规则变化：整盘重建
        with closing(rebuilt._connect()) as db:
            rebuilt._prepare(db)
            state = dict(db.execute("SELECT key,value FROM state"))
        self.assertTrue(rebuilt._building)
        self.assertEqual(state.get("verified_at"), "0")
        self.assertNotIn("fts_optimized", state)  # 重建后空闲时重新合并全文段
        self.assertNotIn("recursive_catchup", state)

    def test_failed_writes_keep_state_for_retry(self):
        index = self.make()
        self.build(index)
        with closing(index._connect_reader()) as reader:  # query_only：任何写入都会失败，模拟数据库被锁
            index._changes = {str(self.root): True}
            with self.assertRaises(sqlite3.OperationalError):
                index._work(reader)
            self.assertEqual(index._changes, {str(self.root): True})  # 通知放回内存队列，重试时再写
            index._recursive_catchup, index._catchup_due = True, 0
            with self.assertRaises(sqlite3.OperationalError):
                index._verify_due_step(reader)
            self.assertTrue(index._recursive_catchup)  # 入队失败不切换状态，避免未补扫就记为已校验
            self.assertFalse(index._building)
            index._building = True
            with self.assertRaises(sqlite3.OperationalError):
                index._finish_full_scan(reader)
            self.assertTrue(index._building)

    def test_unreadable_directory_is_recorded_and_retried_by_verify(self):
        locked = self.root / "Locked"
        target = self.touch("Locked", "FoxtrotHidden.txt")
        real = os.scandir

        def flaky(path="."):
            if os.path.normcase(str(path)) == os.path.normcase(str(locked)):
                raise PermissionError(13, "拒绝访问", str(path))
            return real(path)

        index = self.make()
        with patch.object(gi.os, "scandir", side_effect=flaky):
            self.build(index)
        self.assertIn(str(locked), index.errors)
        with closing(index._connect()) as db:
            state = db.execute("SELECT mtime_ns FROM directory_state WHERE path=?", (str(locked),)).fetchone()
            self.assertEqual(state, (-1,))  # 哨兵值：之后的校验一定会重试
            self.verify_all(index, db)
        self.assertEqual(self.indexed(index, "FoxtrotHidden.txt"), {str(target)})
        self.assertNotIn(str(locked), index.errors)

    def test_directory_replaced_by_same_name_file(self):
        self.touch("Swap", "GolfChild.txt")
        index = self.make()
        self.build(index)
        time.sleep(TICK)
        (self.root / "Swap" / "GolfChild.txt").unlink()
        (self.root / "Swap").rmdir()
        (self.root / "Swap").write_bytes(b"file now")
        with closing(index._connect()) as db:
            self.verify_all(index, db)
            row = db.execute("SELECT is_dir FROM files WHERE path=?", (str(self.root / "Swap"),)).fetchone()
        self.assertEqual(row, (0,))
        self.assertFalse(self.indexed(index, "GolfChild.txt"))

    def test_work_sleeps_in_proportion_to_batch_time(self):
        index = self.make()
        with closing(index._connect()) as db:
            index._prepare(db)
            for elapsed, queued, expected in ((.2, True, .2 * gi.SCAN_THROTTLE_FACTOR),
                                              (5.0, True, gi.SCAN_THROTTLE_MAX_S * gi.SCAN_THROTTLE_FACTOR),
                                              (.1, False, .1 * gi.VERIFY_THROTTLE_FACTOR),
                                              # 单步超过 0.25 秒的校验：上限随系数放大，仍按 1:4 休息
                                              (.5, False, .5 * gi.VERIFY_THROTTLE_FACTOR),
                                              (5.0, False, gi.SCAN_THROTTLE_MAX_S * gi.VERIFY_THROTTLE_FACTOR)):
                with self.subTest(elapsed=elapsed, queued=queued):
                    with db:
                        db.execute("DELETE FROM pending_dirs")
                        if queued:
                            db.execute("INSERT INTO pending_dirs VALUES(?,1)", (str(self.root),))
                    index.stop_event = _FakeStop(stop_after=1)
                    with patch.object(index, "_scan_batch", return_value=elapsed), \
                            patch.object(index, "_verify_due_step", return_value=elapsed):
                        index._work(db)
                    self.assertEqual(index.stop_event.waits, [expected])
        index.stop_event = threading.Event()

    def test_changed_only_after_real_index_change(self):
        calls = []
        index = self.make(changed=lambda: calls.append(1))
        self.touch("HotelFile.txt")
        with closing(index._connect()) as db:
            index._prepare(db)
            self.drain(index, db)
            index._notify(db, True)
            self.assertEqual((len(calls), index.revision), (1, 1))
            index._scan_directory(db, str(self.root), recursive=False)  # 内容未变的重扫
            index._notify(db, True)
            self.assertEqual((len(calls), index.revision), (1, 1))
            self.touch("IndiaFile.txt")
            index._scan_directory(db, str(self.root), recursive=False)
            index._notify(db, True)
            self.assertEqual((len(calls), index.revision), (1, 1))  # 距上次通知不足 3 秒：force 也不绕过间隔
            index._last_change -= gi.CHANGE_NOTIFY_INTERVAL_S
            index._notify(db)
            self.assertEqual((len(calls), index.revision), (2, 2))

    def test_change_notifications_respect_interval_and_flush_when_idle(self):
        calls, clock, waits = [], [1000.0], []
        index = self.make(changed=lambda: calls.append(1))
        index._gc_cursor, index._fts_merge = None, []  # 没有后台维护，空闲等待只受通知间隔影响

        def wait(timeout):
            waits.append(round(timeout, 3))
            clock[0] += timeout
            return False

        index._wake = SimpleNamespace(wait=wait, clear=lambda: None, set=lambda: None)
        with closing(index._connect()) as db, patch.object(gi.time, "monotonic", lambda: clock[0]):
            for step in range(4):  # 2 秒内连续 4 批变化（最后一批带 force）：只有首批立即通知
                index._dirty = True
                index._notify(db, force=step == 3)
                clock[0] += .5
            self.assertEqual((len(calls), index._dirty), (1, True))
            index._idle_wait(db)  # 进入空闲：等到距首批满 3 秒时补发最后一批
            self.assertEqual((waits, len(calls), index._dirty, index.revision), ([1.0], 2, False, 2))
            index._idle_wait(db)  # 没有新变化：按常规上限等待，不再通知
            self.assertEqual((waits[-1], len(calls)), (30.0, 2))

    def test_failed_change_notification_reports_fallback(self):
        failed = []

        def broken():
            raise RuntimeError("界面已销毁")

        index = self.make(changed=broken, notification_failed=lambda: failed.append(1))
        index._dirty = True
        with closing(index._connect()) as db:
            index._notify(db, True)
        self.assertEqual((failed, index.revision), ([1], 1))

    def test_overflow_marks_only_that_root_for_delayed_verify(self):
        second = self.base / "second"
        (second / "Sub").mkdir(parents=True)
        self.touch("Sub", "JulietOld.txt")
        index = self.make(roots=[self.root, second])
        self.build(index)
        time.sleep(TICK)
        added = self.touch("Sub", "KiloNew.txt")
        (second / "Sub" / "LimaNew.txt").write_bytes(b"x")
        gi._GlobalWatch.overflow(SimpleNamespace(engine=index), str(self.root))
        with closing(index._connect()) as db:
            self.assertIsNone(index._verify_due_step(db))  # 溢出后延迟校验，不立即重扫
            index.mark_dirty(str(self.root), delay=0)  # 再次标脏只会提前，不会推迟
            while index._verify_due_step(db) is not None:
                self.drain(index, db)
        self.assertEqual(self.indexed(index, "KiloNew.txt"), {str(added)})
        self.assertFalse(self.indexed(index, "LimaNew.txt"))

    def test_run_retries_after_database_locked(self):
        index = self.make()
        statuses, calls = [], []
        index.status_callback = statuses.append

        def work(db):
            calls.append(db)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")

        with patch.object(gi, "_lower_priority"), patch.object(index, "_work", side_effect=work), \
                patch.object(index, "_prepare", wraps=index._prepare) as prepare, \
                patch.object(index.stop_event, "wait", return_value=False) as wait:
            index._run()
        self.assertEqual(len(calls), 2)
        self.assertEqual(prepare.call_count, 1)
        wait.assert_called_once_with(1.0)
        self.assertEqual(index._retry_delay, 2.0)
        self.assertTrue(any("1 秒后自动重试" in text for text in statuses))

    def test_run_keeps_retrying_when_status_callback_fails(self):
        index = self.make()
        calls = []

        def status(text):
            if "自动重试" in text:
                raise RuntimeError("界面已关闭")

        def work(db):
            calls.append(db)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")

        index.status_callback = status
        with patch.object(gi, "_lower_priority"), patch.object(index, "_work", side_effect=work), \
                patch.object(index.stop_event, "wait", return_value=False):
            index._run()
        self.assertEqual(len(calls), 2)  # 状态回调出错不打断退避重试

    def test_unity_negative_result_is_cached_with_ttl(self):
        index = self.make()
        path = str(self.root / "Proj" / "Library" / "x.png")
        real, calls = Path.is_file, []

        def spy(self_path):
            calls.append(str(self_path))
            return real(self_path)

        with patch.object(Path, "is_file", spy):
            self.assertTrue(index.allowed(path))
            first = len(calls)  # 一次完整判断读取的标记文件数
            self.assertGreaterEqual(first, 1)
            self.assertTrue(index.allowed(path))
            self.assertEqual(len(calls), first)  # 有效期内命中缓存，不再读盘
            later = time.monotonic() + gi.UNITY_NEGATIVE_TTL_S + 1
            with patch.object(gi.time, "monotonic", return_value=later):
                self.assertTrue(index.allowed(path))
            self.assertEqual(len(calls), 2 * first)

    def test_new_unity_marker_drops_cached_negative_result(self):
        index = self.make()

        def create(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.suffix:
                path.write_text("m_EditorVersion: 2022.3.0f1")
            else:
                path.mkdir()

        markers = ("Assets", "ProjectSettings/ProjectVersion.txt")
        for name, last in (("GameA", markers[1]), ("GameB", markers[0])):
            with self.subTest(last=last):
                project = self.root / name
                create(project / next(marker for marker in markers if marker != last))
                cache = str(project / "Library" / "Cache.bin")
                self.assertTrue(index.allowed(cache))  # 标记还不全：否定结论进入缓存
                create(project / last)
                self.assertTrue(index.allowed(cache))  # 否定结论仍在有效期内
                self.assertFalse(index.is_internal_notification(str(project / last), 1))
                self.assertFalse(index.allowed(cache))  # 收到标记新增通知后立即重新判断

    def test_library_markers_identify_project_still_being_copied(self):
        # 按字母顺序复制工程：Assets、Library 已到，ProjectSettings 还没写入
        project = self.root / "Copying"
        (project / "Assets").mkdir(parents=True)
        for marker in gi.UNITY_LIBRARY_MARKERS:
            with self.subTest(marker=marker):
                path = self.touch("Copying", "Library", marker)
                index = self.make()
                self.assertFalse(index.allowed(str(project / "Library" / "Artifacts" / "aa" / "Blob.bin")))
                self.assertFalse(index.allowed(str(project / "Temp" / "Scratch.tmp")))
                self.assertTrue(index.allowed(str(project / "Assets" / "Hero.png")))
                path.unlink()
        self.assertTrue(self.make().allowed(str(project / "Library" / "Artifacts" / "aa" / "Blob.bin")))

    def test_unity_markers_arriving_later_purge_indexed_cache(self):
        asset = self.touch("Proj", "Assets", "HeroAsset.png")
        blob = self.touch("Proj", "Library", "Artifacts", "aa", "ArtifactBlob.bin")
        index = self.make()
        self.build(index)  # 还没有任何工程标记：Library 按普通目录写入索引
        self.assertEqual(self.indexed(index, "ArtifactBlob.bin"), {str(blob)})
        marker = self.touch("Proj", "Library", "ArtifactDB")
        self.assertTrue(index.is_internal_notification(str(marker), 1))  # 认出工程后不再接收 Library 的通知
        index._take_unity_purges()
        with closing(index._connect()) as db:
            while index._verify_due_step(db) is not None:
                self.drain(index, db)
            total = db.execute("SELECT count(*) FROM files").fetchone()[0]
        self.assertFalse(self.indexed(index, "ArtifactBlob.bin"))  # 之前写入的缓存条目已清理
        self.assertFalse(self.indexed(index, "Library"))
        self.assertEqual(self.indexed(index, "HeroAsset.png"), {str(asset)})
        self.assertTrue(blob.exists())  # 只删索引，不动文件
        self.assertEqual(index.count, total)

    def test_rescan_rewrites_only_changed_rows(self):
        keep = self.touch("Bulk", "KeepFile.txt")
        gone = self.touch("Bulk", "GoneFile.txt")
        upper = self.touch("Bulk", "CaseFile.txt")
        umlaut = self.touch("Bulk", "Äpfel.txt")
        index = self.make()
        self.build(index)
        folder = str(self.root / "Bulk")
        generation = lambda db: db.execute("SELECT generation FROM files WHERE path=?", (str(keep),)).fetchone()[0]
        with closing(index._connect()) as db:
            before = generation(db)
            time.sleep(TICK)
            gone.unlink()
            added = self.touch("Bulk", "AddedFile.txt")
            lower = upper.rename(upper.with_name("casefile.txt"))  # ASCII 大小写：同一行改写为新名
            small = umlaut.rename(umlaut.with_name("äpfel.txt"))  # 非 ASCII 大小写：库里是另一行，旧行须删掉
            index._scan_directory(db, folder, recursive=False)
            self.assertEqual(generation(db), before)  # 没变的子项不再改写
            total = db.execute("SELECT count(*) FROM files").fetchone()[0]
        self.assertEqual(self.indexed(index, "AddedFile.txt"), {str(added)})
        self.assertFalse(self.indexed(index, "GoneFile.txt"))
        self.assertEqual(self.paths(index, "casefile"), {str(lower)})
        self.assertEqual(self.indexed(index, "äpfel.txt"), {str(small)})
        self.assertFalse(self.indexed(index, "Äpfel.txt"))
        self.assertEqual(index.count, total)

    def test_started_index_reuses_reader_and_closes_on_stop(self):
        self.touch("XrayFile.txt")
        index = self.make()
        self.build(index)
        opened, real = [], index._connect_reader

        def spy():
            db = real()
            opened.append(db)
            return db

        index._connect_reader = spy
        self.assertTrue(index.candidates("XrayFile"))
        index.candidates("XrayFile")
        self.assertEqual((len(opened), index._reader_dbs), (2, {}))  # 未启动的临时实例用完即关
        done = threading.Thread(target=lambda: None)
        done.start()
        done.join()
        index.thread = done  # 模拟已启动的索引
        opened.clear()
        self.assertTrue(index.candidates("XrayFile"))
        index.candidates("XrayFile")
        self.assertEqual(len(opened), 1)
        index.stop()
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_reader_is_released_when_query_setup_fails(self):
        index = self.make()
        broken = MagicMock()
        broken.set_progress_handler.side_effect = sqlite3.ProgrammingError("Cannot operate on a closed database.")
        with patch.object(index, "_acquire_reader", return_value=broken), \
                patch.object(index, "_release_reader") as release:
            with self.assertRaises(sqlite3.ProgrammingError):
                index.candidates("AlphaOld")
        release.assert_called_once_with(broken)  # 读连接照常归还，不会一直标记为“使用中”
        self.assertEqual(index._readers, 0)

    def test_idle_wait_syncs_and_clears_watch_errors(self):
        index = self.make()
        self.addCleanup(setattr, index, "watcher", None)
        index.watcher = SimpleNamespace(errors={"C:\\gone": "句柄失效"})
        with closing(index._connect()) as db:
            index._wake.set()
            index._idle_wait(db)
            self.assertEqual(index.errors.get("C:\\gone"), "句柄失效")
            index.watcher.errors = {}
            index._wake.set()
            index._idle_wait(db)
        self.assertNotIn("C:\\gone", index.errors)

    def test_idle_maintenance_runs_once_and_records_fts_merge(self):
        for i in range(30):
            self.touch(f"Dir{i}", f"Victor{i}.txt")
        index = self.make()
        self.build(index)
        index._maintenance_after = 0
        with closing(index._connect()) as db:
            for _ in range(10000):
                if index._maintenance_step(db) is None:
                    break
            else:
                self.fail("后台维护没有结束")
            state = db.execute("SELECT value FROM state WHERE key='fts_optimized'").fetchone()
        self.assertEqual(state, ("1",) if self.index_class._fts_tables else None)
        self.assertFalse(index._maintenance_pending())
        reopened = self.make()  # 已记录合并完成：重启后不再重复合并
        reopened._maintenance_after = 0
        with closing(reopened._connect()) as db:
            reopened._maintenance_step(db)
        self.assertEqual(reopened._fts_merge, [])

    def spy_scans(self, index):
        """记录 _scan_directory 实际扫描过的目录，并照常执行真实扫描。"""
        scanned, real = [], index._scan_directory

        def scan(db, directory, *args, **kwargs):
            scanned.append(directory)
            return real(db, directory, *args, **kwargs)

        return scanned, patch.object(index, "_scan_directory", side_effect=scan)

    def test_verify_skips_rows_removed_with_parent_link(self):
        # 中间一级 A 变成链接后，stat(P\A\B) 会穿过链接（这里让 _directory_changed 一律返回 True 来模拟）；
        # P 重扫时已连同子树清掉 A 的记录，同批后面的 P\A、P\A\B 只推进游标，不再重扫
        self.touch("P", "A", "B", "AlphaInner.txt")
        index = self.make()
        self.build(index)
        shutil.rmtree(self.root / "P" / "A")
        names = [str(self.root / "P"), str(self.root / "P" / "A"), str(self.root / "P" / "A" / "B")]
        scanned, spy = self.spy_scans(index)
        with closing(index._connect()) as db, spy, patch.object(gi, "BATCH_BUDGET_S", 60), \
                patch.object(index, "_directory_changed", return_value=True):
            rows = db.execute("SELECT path,mtime_ns FROM directory_state WHERE path>=? ORDER BY path",
                              (names[0],)).fetchall()
            self.assertEqual([row[0] for row in rows], names)
            self.assertEqual(index._verify_rows(db, rows, "", time.monotonic()), (names[-1], True))
        self.assertEqual(scanned, names[:1])
        self.assertFalse(self.indexed(index, "AlphaInner.txt"))

    def test_flat_verify_does_not_index_through_new_junction(self):
        target = self.touch("Elsewhere", "B", "EchoTarget.txt").parent.parent
        self.touch("P", "A", "B", "AlphaInner.txt")
        self.build(self.make())
        time.sleep(TICK)
        shutil.rmtree(self.root / "P" / "A")
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(self.root / "P" / "A"))
        except (ImportError, AttributeError, OSError) as exc:
            self.skipTest(f"无法创建 junction：{exc}")
        reopened = self.make()
        with closing(reopened._connect()) as db, patch.object(gi, "BATCH_BUDGET_S", 60):
            reopened._prepare(db)
            self.verify_all(reopened, db)
        self.assertEqual(self.indexed(reopened, "EchoTarget.txt"), {str(target / "B" / "EchoTarget.txt")})
        self.assertFalse(self.indexed(reopened, "AlphaInner.txt"))

    def test_scan_batch_skips_rows_already_removed_and_quarantined(self):
        self.touch("P", "A", "B", "AlphaInner.txt")
        self.touch("Q", "QuebecFile.txt")
        index = self.make()
        self.build(index)
        time.sleep(TICK)
        shutil.rmtree(self.root / "P" / "A")
        p, q, b = str(self.root / "P"), str(self.root / "Q"), str(self.root / "P" / "A" / "B")
        index._quarantine.add(q)
        scanned, spy = self.spy_scans(index)
        with closing(index._connect()) as db, spy, patch.object(gi, "BATCH_BUDGET_S", 60):
            with db:
                db.executemany("INSERT INTO pending_dirs VALUES(?,0)", [(p,), (q,), (b,)])
            index._scan_batch(db, db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid").fetchall())
            self.assertEqual(db.execute("SELECT count(*) FROM pending_dirs").fetchone()[0], 0)
        # P 重扫时已把 P\A\B 连同子树移出队列，隔离的 Q 只出队不扫描
        self.assertEqual(scanned, [p])
        self.assertFalse(self.indexed(index, "AlphaInner.txt"))

    def test_unencodable_name_is_skipped_and_reported(self):
        def entry(name):
            return SimpleNamespace(name=name, path=str(self.root / name), is_symlink=lambda: False,
                                   is_junction=lambda: False, is_dir=lambda **kwargs: False)

        index = self.make()
        key = (str(self.root), "names")
        with closing(index._connect()) as db:
            entries = [entry("Bad\udc80.txt"), entry("KiloGood.txt")]
            with patch.object(gi.os, "scandir", return_value=nullcontext(iter(entries))):
                index._scan_directory(db, str(self.root))
            self.assertEqual([row[0] for row in db.execute("SELECT name FROM files")], ["KiloGood.txt"])
            self.assertEqual(index.errors, {key: "1 个名称含无法编码的字符，已跳过"})
            index._scan_directory(db, str(self.root), recursive=False)  # 坏名称已不在：重扫后撤销提示
        self.assertEqual(index.errors, {})
        index.enqueue_changes([str(self.root / "Bad\udc80" / "x.txt")])  # 写不进库的目录名不入队
        self.assertEqual(index._changes, {})

    def test_poison_directory_is_quarantined_after_repeated_failures(self):
        self.touch("Bad", "x.txt")
        self.touch("MikeGood.txt")
        index = self.make()
        bad, real, attempts = str(self.root / "Bad"), index._scan_directory, []

        def scan(db, directory, *args, **kwargs):
            if directory == bad:
                attempts.append(directory)
                raise UnicodeEncodeError("utf-8", "\udc80", 0, 1, "surrogates not allowed")
            return real(db, directory, *args, **kwargs)

        # 建库一批 → Bad 连续失败 3 次（退避 1、2、4 秒）→ 隔离后出队，队列继续推进
        index.stop_event = stop = _FakeStop(stop_after=5)
        with patch.object(gi, "_lower_priority"), patch.object(index, "_scan_directory", side_effect=scan), \
                patch.object(gi.log, "exception"):
            index._run()
        index.stop_event = threading.Event()
        self.assertEqual((attempts, stop.waits[1:4]), ([bad] * 3, [1.0, 2.0, 4.0]))
        self.assertEqual((index._quarantine, index._failure), ({bad}, (None, 0)))
        self.assertEqual(index.errors.get(bad), "目录无法建立索引，已跳过")
        self.assertEqual(self.indexed(index, "MikeGood.txt"), {str(self.root / "MikeGood.txt")})
        with closing(index._connect()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM pending_dirs").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM directory_state WHERE path=?", (bad,)).fetchone())  # 不写哨兵
            with patch.object(index, "_directory_changed", return_value=True):  # 校验遇到隔离目录只推进游标
                self.assertEqual(index._verify_rows(db, [(bad, 0)], "", time.monotonic()), (bad, True))
        self.assertEqual(len(attempts), 3)


class CompactIndexFixTests(IndexFixTests):
    index_class = CompactGlobalFileIndex

    def test_deleted_child_detected_with_coarse_clock(self):
        keep, gone = self.touch("Oscar.txt"), self.touch("Papa.txt")
        with patch("search_core.compact_index.time.time_ns", return_value=1_000):
            index = self.make()
            with closing(index._connect()) as db:
                index._prepare(db)
                self.drain(index, db)
                gone.unlink()
                index._scan_directory(db, str(self.root), recursive=False)  # 同一实例、同一时钟值
            self.assertFalse(self.indexed(index, "Papa.txt"))
            gone.write_bytes(b"x")
            with closing(index._connect()) as db:
                index._scan_directory(db, str(self.root), recursive=False)
            fresh = self.make()  # 新实例的计数从 0 开始，会与库中旧值相同：删除检测不依赖 generation
            gone.unlink()
            with closing(fresh._connect()) as db:
                fresh._scan_directory(db, str(self.root), recursive=False)
        self.assertFalse(self.indexed(fresh, "Papa.txt"))
        self.assertEqual(self.indexed(fresh, "Oscar.txt"), {str(keep)})

    def check_fts(self, db):
        for table in ("name_terms", "directory_terms"):
            db.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
            db.execute(f"INSERT INTO {table}({table},rank) VALUES('integrity-check',1)")

    def test_clear_all_leaves_no_orphans_and_keeps_triggers(self):
        self.touch("Quebec", "Romeo.txt")
        gone = self.touch("Quebec", "Sierra.txt")
        index = self.make()
        self.build(index)
        with closing(index._connect()) as db:
            with db:
                index._clear_all(db)
            counts = [db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                      ("entries", "directories", "directory_state", "name_terms_idx", "directory_terms_idx")]
            self.assertEqual(counts, [0, 0, 0, 0, 0])
            self.check_fts(db)
            triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            self.assertLessEqual({"names_delete", "dirs_delete"}, triggers)
            # 触发器仍然生效：重建后删除文件与目录，全文索引保持一致。
            with db:
                db.execute("INSERT INTO pending_dirs VALUES(?,1)", (str(self.root),))
            self.drain(index, db)
            self.assertEqual(len(self.indexed(index, "Romeo.txt")), 1)
            gone.unlink()
            index._scan_directory(db, str(self.root / "Quebec"), recursive=False)
            with db:
                index._remove_tree(db, str(self.root / "Quebec"))
            self.check_fts(db)
        self.assertFalse(self.indexed(index, "Sierra.txt"))

    def test_case_only_directory_rename_and_gc_of_unreferenced_directories(self):
        self.touch("Assets", "Sub", "SierraFile.txt")
        lonely = self.touch("Empty", "TangoGone.txt")
        index = self.make()
        self.build(index)
        (self.root / "Assets").rename(self.root / "ASSETS")
        renamed = self.root / "ASSETS" / "Sub" / "SierraFile.txt"
        with closing(index._connect()) as db:
            index._scan_directory(db, str(self.root), recursive=False)
            states = {row[0] for row in db.execute("SELECT path FROM directory_state")}
            self.assertIn(str(self.root / "ASSETS" / "Sub"), states)  # 子孙路径同步为新大小写
            lonely.unlink()
            index._scan_directory(db, str(self.root / "Empty"), recursive=False)
            count = lambda: db.execute("SELECT count(*) FROM directories WHERE path=?",
                                       (str(self.root / "Empty"),)).fetchone()[0]
            self.assertEqual(count(), 1)
            index._gc_cursor = 0
            while index._gc_cursor is not None:
                index._gc_step(db)
            self.assertEqual(count(), 0)  # 已无子项的目录记录被回收
            self.check_fts(db)
        self.assertEqual(self.paths(index, "SierraFile"), {str(renamed)})
        self.assertIn(str(self.root / "ASSETS"), self.paths(index, "ASSETS", folders_only=True))
        again = self.touch("Empty", "UniformNew.txt")
        with closing(index._connect()) as db:
            index._scan_directory(db, str(self.root / "Empty"), recursive=False)
        self.assertEqual(self.paths(index, "UniformNew"), {str(again)})


class QueryPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "resources"
        for folder, names in (("ab", ("xyzfile.txt", "other.png")), ("abc", ("xyzfile.txt",)),
                              ("zz", ("xyzfile.txt",)), ("Event168/中文资源", ("背景.png", "Whiskey.txt")),
                              ("Event168", ("背景说明.txt",)), ("Maße", ("Straße.txt",))):
            for name in names:
                path = self.root / folder / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
        self.legacy = GlobalFileIndex(base / "old/global.db", [self.root])
        self.compact = CompactGlobalFileIndex(base / "new/global-v2.db", [self.root])
        for index in (self.legacy, self.compact):
            self.addCleanup(index.stop)
            with closing(index._connect()) as db:
                index._prepare(db)
                IndexFixTests.drain(index, db)

    def test_short_prefix_and_path_fragment_queries_match_v1(self):
        for query in ('"ab\\xyzfile"', '"b\\xyzfile"', '"zz\\xyz"', 'wh event168\\', 'event168\\',
                      '中文资源\\', 'xyz ab\\', 'event168\\ 背景'):
            with self.subTest(query=query):
                before = {entry.path for entry in self.legacy.candidates(query)}
                self.assertTrue(before)
                self.assertEqual({entry.path for entry in self.compact.candidates(query)}, before)
        _, clauses, parameters = self.compact._query_source(True, [], ["event168"])
        self.assertIn("directory_terms", " ".join(clauses))
        self.assertEqual(parameters, ['"event168"'])
        _, clauses, parameters = self.compact._query_source(False, ["ab\\xyzfile"], [])
        self.assertEqual(parameters, ['"xyzfile"', '"xyzfile"'])  # 目录前缀太短时改用末段收窄
        self.assertEqual(self.legacy._query_source(True, [], ["event168"]), ("files f", [], []))

    def test_match_phrase_is_casefolded_like_index_text(self):
        target = str(self.root / "Maße" / "Straße.txt")
        # 路径与名称按 casefold 存为 masse\strasse；跨目录的短语若直接用 ß 去 MATCH，v1/v2 都会漏掉。
        for query in ("straße", "STRAẞE", '"maße\\straße"'):
            with self.subTest(query=query):
                for index in (self.legacy, self.compact):
                    self.assertEqual({entry.path for entry in index.candidates(query)}, {target})


class LiveWatchRetryTests(unittest.TestCase):
    def test_watch_rebuilds_with_backoff_and_reports_overflow(self):
        live = li.LiveIndex(SimpleNamespace(custom_roots=[], is_internal_notification=lambda path, action: False))
        stop = live.stop_event = _FakeStop()
        invalid = ctypes.c_void_p(-1).value
        opened = iter([invalid, invalid, 101, 102])
        reads = iter([0, 1, None])
        closed = []

        def read(*args):
            value = next(reads)
            if value is None:
                stop.set()
                return 0
            return value

        live.k32 = SimpleNamespace(CreateFileW=lambda *args: next(opened), ReadDirectoryChangesW=read,
                                   CloseHandle=closed.append, CancelIoEx=lambda *args: None)
        live._watch("C:\\watched")
        self.assertEqual(stop.waits, [1.0, 2.0, 4.0])  # 打开失败两次、读取失败一次，逐次翻倍
        self.assertEqual((closed, live.handles), ([101, 102], []))
        # 打开失败后重建成功补扫一次 + 一次缓冲区溢出；读取立即失败的那轮之后，打开时不再补扫
        self.assertEqual(live.pending.qsize(), 2)
        self.assertNotIn("C:\\watched", live.errors)

    @staticmethod
    def live(opened, read, stop):
        live = li.LiveIndex(SimpleNamespace(custom_roots=[], is_internal_notification=lambda path, action: False))
        live.stop_event, closed = stop, []
        live.k32 = SimpleNamespace(CreateFileW=opened, ReadDirectoryChangesW=read, CloseHandle=closed.append,
                                   CancelIoEx=lambda *args: None)
        return live, closed

    def test_immediately_failing_watch_does_not_repeat_catch_up(self):
        # 能打开但读取总是立即失败：不补扫；同一错误只在首次和首次到达 60 秒上限时记 warning
        stop = _FakeStop(stop_after=9)
        live, closed = self.live(lambda *args: 101, lambda *args: 0, stop)
        with patch.object(li, "log") as log:
            live._watch("C:\\watched")
        self.assertEqual(stop.waits, [1, 2, 4, 8, 16, 32, 60, 60, 60])
        self.assertEqual((live.pending.qsize(), len(closed)), (0, 9))
        self.assertEqual((log.warning.call_count, log.debug.call_count), (2, 7))

        # 正常监听过一轮后中断：缓冲区溢出 1 次 + 重建时补扫 1 次，之后读取立即失败的轮次不再补扫
        stop, reads = _FakeStop(stop_after=3), iter([1])
        live, _ = self.live(lambda *args: 101, lambda *args: next(reads, 0), stop)
        with patch.object(li, "log"):
            live._watch("C:\\watched")
        self.assertEqual((stop.waits, live.pending.qsize()), ([1.0, 2.0, 4.0], 2))

    def test_failed_reads_catch_up_once_when_reading_recovers(self):
        # 读取立即失败的空档推迟到读取恢复时补扫一次；含孤立代理的名称不会让监听线程退出
        stop, name = _FakeStop(), "a\udc80.txt".encode("utf-16-le", "surrogatepass")
        script = iter([0, 0, name, None])

        def read(handle, buf, size, subtree, flags, count, *rest):
            value = next(script)
            if value is None:
                stop.set()
                return 0
            if isinstance(value, bytes):
                struct.pack_into("III", buf, 0, 0, 1, len(value))
                buf[12:12 + len(value)] = value
                count._obj.value = 12 + len(value)
                return 1
            return value

        live, closed = self.live(lambda *args: 101, read, stop)
        with patch.object(li, "log"):
            live._watch("C:\\watched")
        self.assertEqual((stop.waits, len(closed)), ([1.0, 2.0], 3))
        self.assertEqual([live.pending.get_nowait() for _ in range(live.pending.qsize())],
                         ["C:\\watched", "C:\\watched\\a\ufffd.txt"])

    def test_watch_exception_closes_handle_and_keeps_retrying(self):
        stop, opened = _FakeStop(stop_after=2), iter([ctypes.c_void_p(-1).value, 101])
        live, closed = self.live(lambda *args: next(opened), lambda *args: 1, stop)
        live.overflow = MagicMock(side_effect=RuntimeError("boom"))
        with patch.object(li, "log") as log:
            live._watch("C:\\watched")
        self.assertEqual((closed, live.handles), ([101], []))  # 重建补扫抛错时句柄照样关闭
        self.assertEqual(stop.waits, [1.0, 2.0])  # 监听线程没有退出，继续退避重建
        self.assertEqual(live.errors["C:\\watched"], "目录监听异常")
        self.assertEqual(log.exception.call_count, 1)


class MigrationFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "resources"
        (self.root / "Sub").mkdir(parents=True)
        (self.root / "Sub" / "Yankee.txt").write_bytes(b"x")
        self.legacy_path = self.base / "index/global.db"
        old = GlobalFileIndex(self.legacy_path, [self.root])
        with closing(old._connect()) as db:
            old._prepare(db)
            IndexFixTests.drain(old, db)
            old._finish_full_scan(db)
        old.stop()

    def test_imported_index_verifies_offline_changes_before_ready(self):
        new = _ReadyIndex(self.base / "index/global-v2.db", [self.root])
        self.addCleanup(new.stop)
        new.import_legacy(self.legacy_path)
        with closing(new._connect()) as db:
            state = dict(db.execute("SELECT key,value FROM state"))
        self.assertEqual(state["catchup_due"], "now")
        self.assertNotIn("fts_optimized", state)
        time.sleep(TICK)
        added = self.root / "Sub" / "ZuluAfterImport.txt"
        added.write_bytes(b"x")  # 快照之后、监听之前的离线变化只能靠校验追上
        new.start()
        self.assertTrue(new.ready.wait(10))
        self.assertEqual({entry.path for entry in new.candidates("ZuluAfterImport")}, {str(added)})

    def test_switch_changes_revision_and_failed_refresh_is_not_migration_error(self):
        failed = []

        def broken():
            raise RuntimeError("界面已关闭")

        with patch.dict(os.environ, {"LUMIPIN_LEGACY_INDEX": ""}):
            index = MigratingGlobalIndex(self.legacy_path, [self.root], changed=broken,
                                         notification_failed=lambda: failed.append(1))
        self.addCleanup(index.stop)
        self.assertEqual(index.schema_version, 1)
        before = index.revision
        index.start()
        index._migration_thread.join(15)
        self.assertFalse(index._migration_thread.is_alive())
        self.assertEqual(index.schema_version, 2)
        self.assertIsNone(index.migration_error)
        self.assertTrue(failed)  # 切换后的刷新通知失败交给调用方回退轮询
        self.assertEqual(index.revision[0], before[0] + 1)


class HubPollTests(unittest.TestCase):
    def test_poll_compares_live_and_global_revisions(self):
        from search_hub import SearchHub
        window = MagicMock()
        hub = SimpleNamespace(_closed=False, _revision=None, window=window,
                              service=SimpleNamespace(live=None, global_index=SimpleNamespace(revision=(0, 0))))
        SearchHub._poll(hub)
        SearchHub._poll(hub)
        self.assertEqual(window.refresh.call_count, 1)
        hub.service.global_index.revision = (0, 1)  # 只有全盘索引变化
        SearchHub._poll(hub)
        self.assertEqual(window.refresh.call_count, 2)
        hub.service.live = SimpleNamespace(revision=0)
        SearchHub._poll(hub)
        SearchHub._poll(hub)
        self.assertEqual(window.refresh.call_count, 3)
        hub._closed = True
        hub.service.live.revision = 1
        SearchHub._poll(hub)
        self.assertEqual(window.refresh.call_count, 3)


if __name__ == "__main__":
    unittest.main()
