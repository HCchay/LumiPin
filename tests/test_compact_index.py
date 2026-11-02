"""v2 与旧索引的行为回归、迁移和相同查询一致性。"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import test_global_search as legacy_tests
from search_core.compact_index import CompactGlobalFileIndex
from search_core.global_index import GlobalFileIndex


class CompactBehaviorTests(legacy_tests.GlobalSearchTests):
    def setUp(self):
        self.enterContext(patch.object(legacy_tests,'GlobalFileIndex',CompactGlobalFileIndex))
        super().setUp()


class CompactMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base/'resources'
        self.root.mkdir()
        self.old = GlobalFileIndex(self.base/'old/global.db',[self.root])
        self.new = CompactGlobalFileIndex(self.base/'new/global-v2.db',[self.root])
        self.addCleanup(self.old.stop)
        self.addCleanup(self.new.stop)

    def drain(self,index):
        with closing(index._connect()) as db:
            index._prepare(db)
            while row := db.execute('SELECT path,recursive FROM pending_dirs LIMIT 1').fetchone():
                index._scan_directory(db,row[0],bool(row[1]))

    def fixture(self):
        for folder in ('Event168/中文资源','Event169/中文资源','Event168/深层','other'):
            directory = self.root/folder
            directory.mkdir(parents=True)
            for name in ('背景.png','Event168Main.prefab','参考文档.txt',"O'Reilly.png",'100%_name.png','UnityEditor.exe'):
                (directory/name).write_bytes(b'x'*2048)
        self.drain(self.old)

    def test_migration_preserves_candidates_and_order(self):
        self.fixture()
        self.new.import_legacy(self.old.db_path)
        for query in ('event 168','event 168 ext:png','参考','cankaowendang','ckwd','"Event168"',
                      '"Event168\\中文"','"中文资源\\背景"','100%_',"O'Reilly",'app:unity',
                      'file:event','folder:event','event -169','event size:>1KB','event date:>=2020-01-01',
                      '背景 path:Event168','"资源" "背景"'):
            with self.subTest(query=query):
                before = [e.path for e in self.old.candidates(query)]
                after = [e.path for e in self.new.candidates(query)]
                self.assertEqual(after,before)
        self.assertEqual(self.new.count,self.old.count)
        with closing(self.new._connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM entries').fetchone()[0],self.old.count)
            self.assertLess(db.execute('SELECT count(*) FROM directories').fetchone()[0],self.old.count)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='terms'").fetchone())
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        with closing(sqlite3.connect(self.old.db_path)) as db:
            self.assertEqual(db.execute("SELECT type FROM sqlite_master WHERE name='files'").fetchone()[0],'table')

    def test_cancelled_import_does_not_touch_old_and_can_restart(self):
        self.fixture()
        with closing(self.old._connect()) as db:
            before = db.execute('SELECT * FROM files ORDER BY rowid').fetchall()
        self.new.stop_event.set()
        with self.assertRaises((InterruptedError,sqlite3.OperationalError)):
            self.new.import_legacy(self.old.db_path)
        with closing(self.old._connect()) as db:
            self.assertEqual(db.execute('SELECT * FROM files ORDER BY rowid').fetchall(),before)
        self.new.stop_event.clear()
        self.new.import_legacy(self.old.db_path)
        self.assertEqual(self.new.count,len(before))

    def test_post_migration_rename_delete_and_reopen(self):
        self.fixture()
        self.new.import_legacy(self.old.db_path)
        old_folder = self.root/'Event168'
        moved = self.root/'Renamed168'
        old_folder.rename(moved)
        with closing(self.new._connect()) as db:
            self.new._scan_directory(db,str(self.root),recursive=False)
        self.drain(self.new)
        self.assertFalse(self.new.candidates('event 168 ext:png'))
        self.assertTrue(self.new.candidates('renamed 168 ext:png'))
        reopened = CompactGlobalFileIndex(self.new.db_path,[self.root])
        self.addCleanup(reopened.stop)
        self.assertEqual(reopened.count,self.new.count)
        self.assertEqual([e.path for e in reopened.candidates('renamed 168')],[e.path for e in self.new.candidates('renamed 168')])

    def test_live_migration_keeps_search_available_and_catches_changes(self):
        from search_core.index_migration import MigratingGlobalIndex
        self.fixture()
        paused, resume = threading.Event(), threading.Event()
        def status(message):
            if '已迁移' in message:
                paused.set()
                resume.wait(5)
        index = MigratingGlobalIndex(self.old.db_path,[self.root],status=status)
        self.addCleanup(index.stop)
        self.addCleanup(resume.set)
        index.start()
        self.assertTrue(paused.wait(5))
        self.assertEqual(index.schema_version,1)
        self.assertTrue(index.candidates('event 168'))
        folder=self.root/'Event168'
        folder.rename(self.root/'Moved168')
        (self.root/'NewMigrationFile.png').touch()
        resume.set()
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            if index.schema_version==2 and index.candidates('NewMigrationFile') and index.candidates('moved 168 ext:png'):
                break
            time.sleep(.03)
        self.assertEqual(index.schema_version,2,index.migration_error)
        self.assertTrue(index.candidates('NewMigrationFile'))
        self.assertFalse(index.candidates('event 168 ext:png'))
        self.assertTrue(index.candidates('moved 168 ext:png'))
        self.assertTrue(self.old.db_path.exists())
        index.stop()
        reopened=MigratingGlobalIndex(self.old.db_path,[self.root])
        self.addCleanup(reopened.stop)
        self.assertEqual(reopened.schema_version,2)
        self.assertTrue(reopened.candidates('NewMigrationFile'))
        with patch.dict(os.environ,{'LUMIPIN_LEGACY_INDEX':'1'}):
            fallback=MigratingGlobalIndex(self.old.db_path,[self.root])
            self.addCleanup(fallback.stop)
            self.assertEqual(fallback.schema_version,1)
            self.assertTrue(fallback.candidates('参考'))

    def test_failed_new_database_keeps_old_search_available(self):
        from search_core.index_migration import MigratingGlobalIndex
        self.fixture()
        # 模拟目的地被占用，不伪造内部迁移方法的返回值。
        self.old.db_path.with_name('global-v2.db').mkdir()
        index=MigratingGlobalIndex(self.old.db_path,[self.root])
        self.addCleanup(index.stop)
        index.start()
        deadline=time.monotonic()+5
        while not index.migration_error and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertTrue(index.migration_error)
        self.assertEqual(index.schema_version,1)
        self.assertTrue(index.candidates('event 168 ext:png'))

    def test_stop_during_import_keeps_old_and_next_start_resumes_safely(self):
        from search_core.index_migration import MigratingGlobalIndex
        self.fixture()
        stopped=threading.Event()
        def status(message):
            if '已迁移' in message:
                index.stop()
                stopped.set()
        index=MigratingGlobalIndex(self.old.db_path,[self.root],status=status)
        self.addCleanup(index.stop)
        index.start()
        self.assertTrue(stopped.wait(5))
        self.assertEqual(index.schema_version,1)
        index.stop()
        reopened=MigratingGlobalIndex(self.old.db_path,[self.root])
        self.addCleanup(reopened.stop)
        self.assertEqual(reopened.schema_version,1)
        self.assertTrue(reopened.candidates('event 168'))
        reopened.start()
        deadline=time.monotonic()+8
        while reopened.schema_version!=2 and time.monotonic()<deadline:
            time.sleep(.03)
        self.assertEqual(reopened.schema_version,2,reopened.migration_error)
        self.assertTrue(reopened.candidates('event 168'))


if __name__ == '__main__':
    unittest.main()
