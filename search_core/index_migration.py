"""后台迁移全局索引；旧库继续搜索，目录通知追赶完成后才切换。"""
from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time

from .compact_index import CompactGlobalFileIndex
from .global_index import GlobalFileIndex, _GlobalWatch, _lower_priority

log = logging.getLogger(__name__)


class _ReadyIndex(CompactGlobalFileIndex):
    def __init__(self,*args,**kwargs):
        self.ready = threading.Event()
        super().__init__(*args,**kwargs)

    def start(self):
        if self.thread:
            return
        if not self.watcher:
            self.watcher = _GlobalWatch(self)
            self.watcher.start()
        self.thread = threading.Thread(target=self._run,daemon=True,name='LumiCompactIndex')
        self.thread.start()

    def _notify(self,db,force=False):
        super()._notify(db,force)
        if not self.indexing and not self.stop_event.is_set() and not self.ready.is_set():
            with db:
                db.execute("INSERT OR REPLACE INTO state VALUES('ready','1')")
            self.ready.set()


def _is_ready(path):
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            state=dict(db.execute("SELECT key,value FROM state WHERE key IN ('schema_version','ready')"))
            return state=={'schema_version':'2','ready':'1'}
    except sqlite3.DatabaseError:
        return False


class MigratingGlobalIndex:
    def __init__(self,db_path,roots=None,exclude_rules=(),status=None,changed=None,cancel=None,notification_failed=None):
        self.legacy_path=Path(db_path)
        self.compact_path=self.legacy_path.with_name(self.legacy_path.stem+'-v2.db')
        self.stop_event=threading.Event()
        self._external_cancel=cancel
        self._state_lock=threading.RLock()
        self._migration_thread=None
        self._pending=None
        self._inflight={}
        self._switches=0  # 切换到新库的次数；与当前索引的 revision 组成轮询比较值
        self.migration_error=None
        self._status=status or (lambda text:None)
        self._changed=changed or (lambda:None)
        self._notification_failed=notification_failed
        self._arguments=dict(roots=roots,exclude_rules=exclude_rules,status=status,changed=changed,cancel=self.stop_event,
                             notification_failed=notification_failed)
        legacy_mode=os.environ.get('LUMIPIN_LEGACY_INDEX')=='1'
        use_compact=not legacy_mode and (_is_ready(self.compact_path) or not self.legacy_path.exists())
        self._active=(_ReadyIndex(self.compact_path,**self._arguments) if use_compact
                      else GlobalFileIndex(self.legacy_path,**self._arguments))
        self._needs_migration=not legacy_mode and not use_compact

    @property
    def schema_version(self):
        return 2 if isinstance(self._active,CompactGlobalFileIndex) else 1

    @property
    def revision(self):
        # 切换新库后计数也要变化，避免新旧索引恰好同号时轮询回退认不出结果已变。
        return (self._switches,self._active.revision)

    def __getattr__(self,name):
        # 旧查询界面的状态字段继续来自当前服务查询的索引。
        return getattr(self._active,name)

    def candidates(self,*args,**kwargs):
        with self._state_lock:
            active=self._active
            self._inflight[active]=self._inflight.get(active,0)+1
        try:
            return active.candidates(*args,**kwargs)
        finally:
            with self._state_lock:
                self._inflight[active]-=1

    def _cancelled(self):
        return self.stop_event.is_set() or bool(self._external_cancel and self._external_cancel.is_set())

    def start(self):
        if self._cancelled():
            return
        self._active.start()
        if self._needs_migration and self._migration_thread is None:
            self._migration_thread=threading.Thread(target=self._migrate,daemon=True,name='LumiIndexMigration')
            self._migration_thread.start()

    def _migrate(self):
        _lower_priority()
        new=None
        try:
            with self._state_lock:
                if self._cancelled():
                    return
                new=self._pending=_ReadyIndex(self.compact_path,**self._arguments)
            # 必须先监听再取快照；通知在 _changes 合并积累，_run 随后持久化并追赶。
            new.watcher=_GlobalWatch(new)
            new.watcher.start()
            roots=sorted({os.path.abspath(p) for p in new.custom_roots},key=len)
            expected=[]
            for root in roots:
                if not any(root==p or root.startswith(p.rstrip('\\')+'\\') for p in expected):
                    expected.append(root)
            deadline=time.monotonic()+5
            while len(new.watcher.handles)<len(expected):
                if self._cancelled():
                    return
                if new.watcher.errors or time.monotonic()>deadline:
                    raise RuntimeError('目录通知未就绪，保持旧索引')
                self.stop_event.wait(.02)
            last_report=[0.0]
            def progress(count):
                if self._cancelled():
                    new.stop_event.set()
                    raise InterruptedError('迁移已取消')
                now=time.monotonic()
                if now-last_report[0]>1:
                    self._status(f'正在精简全盘索引 · 已迁移 {count:,} 项 · 当前仍可搜索')
                    last_report[0]=now
            new.import_legacy(self.legacy_path,progress)
            if self._cancelled():
                return
            # start 保留已经运行的 watcher；先处理快照期间的新增/删除/重命名，再发布。
            new.start()
            while not new.ready.wait(.05):
                if self._cancelled():
                    return
                if not new.thread.is_alive():
                    raise RuntimeError('新索引补扫未完成，保持旧索引')
            with self._state_lock:
                if self._cancelled():
                    return
                old,self._active=self._active,new
                self._switches+=1
                self._pending=None
            # 已经开始的旧查询先交付完毕，不能因切换把它取消为空结果。
            while self._inflight.get(old,0) and not self._cancelled():
                self.stop_event.wait(.02)
            old.stop()
            self._status(new.status_text+' · 精简索引已启用，旧库保留')
            try:
                self._changed()
            except Exception:
                # 切换已经完成；通知失败只影响界面刷新，交给调用方改用轮询，不能误报为迁移失败。
                log.warning('精简索引已启用，但结果刷新通知失败',exc_info=True)
                if self._notification_failed:
                    try:
                        self._notification_failed()
                    except Exception:
                        log.exception('无法启用索引通知回退')
        except Exception as exc:
            if not self._cancelled():
                self.migration_error=str(exc)
                log.exception('索引精简未完成，继续使用旧库')
                self._status('索引精简未完成，当前搜索仍使用旧库')
        finally:
            with self._state_lock:
                pending=self._pending
                self._pending=None
            if pending:
                pending.stop()

    def stop(self):
        self.stop_event.set()
        with self._state_lock:
            indexes=[self._active,self._pending]
        for index in indexes:
            if index:
                index.stop_event.set()
                index._wake.set()
        for index in indexes:
            if index:
                index.stop()
        if self._migration_thread and self._migration_thread is not threading.current_thread():
            self._migration_thread.join(timeout=5)
