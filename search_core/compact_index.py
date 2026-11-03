"""v2 全盘索引：目录路径按 ID 复用，文件名/拼音与目录路径各自索引一次。"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

from .global_index import GlobalFileIndex, MAINTENANCE_DIRS_PER_STEP, _like, _lower_priority
from .engine import index_connection


# name_terms 的索引内容表达式；建表与清空后重建触发器共用同一原文。
def _search_name(prefix):
    return (f"{prefix}.name_lower || CASE WHEN instr({prefix}.name_lower,{prefix}.full_pinyin)>0 "
            f"THEN '' ELSE char(10)||{prefix}.full_pinyin END || "
            f"CASE WHEN instr({prefix}.name_lower,{prefix}.initials)>0 THEN '' ELSE char(10)||{prefix}.initials END")


# 逐行同步全文索引的删除触发器；整库清空时临时去掉，清空后按原文重建。
_DELETE_TRIGGERS = (f'''CREATE TRIGGER IF NOT EXISTS names_delete AFTER DELETE ON entries BEGIN
                    INSERT INTO name_terms(name_terms,rowid,search_name) VALUES('delete',old.id,{_search_name('old')});
                END''', '''CREATE TRIGGER IF NOT EXISTS dirs_delete AFTER DELETE ON directories BEGIN
                    INSERT INTO directory_terms(directory_terms,rowid,path_lower) VALUES('delete',old.id,old.path_lower);
                END''')


def _phrase(text):
    return '"' + text.replace('"', '""') + '"'


class CompactGlobalFileIndex(GlobalFileIndex):
    _fts_tables = ('name_terms', 'directory_terms')  # 导入或重建后空闲时分步合并

    def _init_db(self):
        _lower_priority()
        if self._startup_cancel and self._startup_cancel.is_set():
            raise sqlite3.OperationalError('interrupted')
        separator = os.sep.replace("'", "''")
        with index_connection(self.db_path) as db:
            db.set_progress_handler(lambda: self.stop_event.is_set() or bool(
                self._startup_cancel and self._startup_cancel.is_set()),2000)
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(f'''
                CREATE TABLE IF NOT EXISTS directories(
                    id INTEGER PRIMARY KEY, path TEXT UNIQUE COLLATE NOCASE, path_lower TEXT);
                CREATE TABLE IF NOT EXISTS entries(
                    id INTEGER PRIMARY KEY, dir_id INTEGER NOT NULL, name TEXT COLLATE NOCASE,
                    name_lower TEXT, full_pinyin TEXT, initials TEXT, is_dir INTEGER, generation INTEGER,
                    UNIQUE(dir_id,name));
                CREATE VIRTUAL TABLE IF NOT EXISTS directory_terms USING fts5(
                    path_lower, content='directories',content_rowid='id',tokenize='trigram',columnsize=0);
                CREATE TRIGGER IF NOT EXISTS dirs_insert AFTER INSERT ON directories BEGIN
                    INSERT INTO directory_terms(rowid,path_lower) VALUES(new.id,new.path_lower);
                END;
                {_DELETE_TRIGGERS[1]};
                CREATE TABLE IF NOT EXISTS pending_dirs(path TEXT PRIMARY KEY COLLATE NOCASE,recursive INTEGER);
                CREATE TABLE IF NOT EXISTS directory_state(path TEXT PRIMARY KEY COLLATE NOCASE,mtime_ns INTEGER);
                CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT);
            ''')
            # 只在命中时拼路径；兼容原有筛选/排名逻辑，不存储每个文件的完整路径和 search_text。
            path = f"rtrim(d.path,'\\/') || '{separator}' || e.name"
            lower_path = f"rtrim(d.path_lower,'\\/') || '{separator}' || e.name_lower"
            db.execute(f'''CREATE VIEW IF NOT EXISTS files AS SELECT e.id AS rowid,
                {path} AS path,d.path AS parent,e.name,e.name_lower,e.full_pinyin,e.initials,e.is_dir,
                {lower_path} || char(10) || e.full_pinyin || char(10) || e.initials AS search_text,e.generation
                FROM entries e JOIN directories d ON d.id=e.dir_id''')
            # 英文文件名往往已包含完整拼音键/首字母键；重复索引相同字符没有收益。
            search_name = _search_name
            db.execute(f'CREATE VIEW IF NOT EXISTS name_content AS SELECT id AS rowid,{search_name("entries")} AS search_name FROM entries')
            db.executescript(f'''
                CREATE VIRTUAL TABLE IF NOT EXISTS name_terms USING fts5(
                    search_name,content='name_content',content_rowid='rowid',tokenize='trigram',columnsize=0);
                CREATE TRIGGER IF NOT EXISTS names_insert AFTER INSERT ON entries BEGIN
                    INSERT INTO name_terms(rowid,search_name) VALUES(new.id,{search_name('new')});
                END;
                {_DELETE_TRIGGERS[0]};
                CREATE TRIGGER IF NOT EXISTS names_update AFTER UPDATE OF name_lower,full_pinyin,initials ON entries
                WHEN old.name_lower!=new.name_lower OR old.full_pinyin!=new.full_pinyin OR old.initials!=new.initials BEGIN
                    INSERT INTO name_terms(name_terms,rowid,search_name) VALUES('delete',old.id,{search_name('old')});
                    INSERT INTO name_terms(rowid,search_name) VALUES(new.id,{search_name('new')});
                END;
                CREATE TRIGGER IF NOT EXISTS files_delete INSTEAD OF DELETE ON files BEGIN
                    DELETE FROM entries WHERE id=old.rowid;
                END;
                INSERT OR REPLACE INTO state VALUES('schema_version','2');
            ''')
            self.count = db.execute('SELECT count(*) FROM entries').fetchone()[0]

    def _new_generation(self, db=None, directory=None):
        # Windows 上 time_ns 的分辨率可能不足；同一目录两次扫描若取到相同值就认不出已删除的子项。
        # 进程内严格递增，并高于该目录现有子项的最大值（时钟回拨后也不会撞上旧值）。
        floor = 0
        if db is not None and directory is not None:
            floor = (db.execute('SELECT max(e.generation) FROM entries e JOIN directories d ON d.id=e.dir_id '
                                'WHERE d.path=?', (directory,)).fetchone()[0] or 0) + 1
        self._generation = max(time.time_ns(), self._generation + 1, floor)
        return self._generation

    def _upsert_children(self, db, children):
        if not children:
            return
        parents = {row[1] for row in children}
        # 目录仅改大小写时更新显示名；path_lower 不随大小写变化，全文索引无需同步。
        db.executemany('INSERT INTO directories(path,path_lower) VALUES(?,?) ON CONFLICT(path) DO UPDATE '
                       'SET path=excluded.path WHERE path!=excluded.path COLLATE BINARY',
                       ((path,path.casefold()) for path in parents))
        ids = {path:db.execute('SELECT id FROM directories WHERE path=?',(path,)).fetchone()[0] for path in parents}
        db.executemany('''INSERT INTO entries(dir_id,name,name_lower,full_pinyin,initials,is_dir,generation)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(dir_id,name) DO UPDATE SET name=excluded.name,
            name_lower=excluded.name_lower,full_pinyin=excluded.full_pinyin,initials=excluded.initials,
            is_dir=excluded.is_dir,generation=excluded.generation''',
            ((ids[r[1]],r[2],r[3],r[4],r[5],r[6],r[8]) for r in children))

    def _delete_file(self, db, path):
        return db.execute('DELETE FROM entries WHERE dir_id=(SELECT id FROM directories WHERE path=?) AND name=?',
                          (os.path.dirname(path),os.path.basename(path))).rowcount

    def _remove_tree(self, db, path):
        pattern = _like(path.rstrip('\\/'))+_like(os.sep)+'%'
        deleted = self._delete_file(db,path)
        deleted += db.execute("DELETE FROM entries WHERE dir_id IN (SELECT id FROM directories WHERE path=? OR path LIKE ? ESCAPE '\\')",
                              (path,pattern)).rowcount
        self.count -= deleted
        self._dirty = self._dirty or deleted > 0
        for table in ('directories','pending_dirs','directory_state'):
            db.execute(f"DELETE FROM {table} WHERE path=? OR path LIKE ? ESCAPE '\\'",(path,pattern))

    def _clear_all(self, db):
        # 不走视图的 INSTEAD OF 触发器逐行删除（慢且留下孤儿目录与全文条目）：在调用方的同一事务内
        # 先去掉逐行同步全文索引的删除触发器，直接清空底层表，再 delete-all 清空全文索引并按原文重建触发器。
        removed = db.execute('SELECT count(*) FROM entries').fetchone()[0]
        db.execute('DELETE FROM directory_state')  # 先执行 DML，确保后续 DDL 处于同一事务
        db.execute('DROP TRIGGER IF EXISTS names_delete')
        db.execute('DROP TRIGGER IF EXISTS dirs_delete')
        db.execute('DELETE FROM entries')
        db.execute('DELETE FROM directories')
        for table in ('name_terms', 'directory_terms'):
            db.execute(f"INSERT INTO {table}({table}) VALUES('delete-all')")
        for sql in _DELETE_TRIGGERS:
            db.execute(sql)
        self._dirty = self._dirty or removed > 0

    def _rename_case(self, db, old_path, new_path):
        """目录仅改大小写：按 NOCASE 前缀区间同步目录表、校验状态与队列中自身及子孙的路径大小写。"""
        prefix = old_path.rstrip('\\/') + os.sep
        upper = prefix[:-1] + chr(ord(os.sep) + 1)
        for table in ('directories', 'directory_state', 'pending_dirs'):
            db.execute(f'UPDATE {table} SET path=?||substr(path,?) WHERE path=? OR (path>=? AND path<?)',
                       (new_path, len(old_path) + 1, old_path, prefix, upper))

    def _gc_step(self, db):
        """分段回收已没有任何子项的目录记录（触发器同步删除 directory_terms），每步只看一段 id。"""
        started = time.monotonic()
        low, high = self._gc_cursor, self._gc_cursor + MAINTENANCE_DIRS_PER_STEP
        with db:
            db.execute('DELETE FROM directories WHERE id>? AND id<=? AND NOT EXISTS('
                       'SELECT 1 FROM entries WHERE dir_id=directories.id)', (low, high))
        top = db.execute('SELECT max(id) FROM directories').fetchone()[0] or 0
        self._gc_cursor = None if high >= top else high
        return time.monotonic() - started

    def _query_source(self, names, long_terms, fragments=()):
        if names or not long_terms:
            source, clauses, parameters = super()._query_source(names,long_terms)
        else:
            source, clauses, parameters = 'files f', [], []
            for term in long_terms:
                if '\n' in term:
                    continue
                term = term.casefold()  # 与索引文本及 LIKE 校验一致（如 ß→ss），再拆分目录与末段
                # 跨“目录/文件名”的片段不能靠单侧全文索引匹配；用目录部分收窄，再由原 LIKE 精确验证。
                head, separator, tail = term.rpartition(os.sep)
                prefix = head if separator else term
                if len(prefix)>=3:
                    name_query, path_query = _phrase(term), _phrase(prefix)
                elif separator and len(tail)>=3:
                    # 目录前缀太短时改用末段：末段必然落在文件名或某一级目录名之内，只收窄不截掉候选。
                    name_query = path_query = _phrase(tail)
                else:
                    continue  # 短路径片段由原有有时限查询处理，绝不截掉合法候选。
                clauses.append('''f.rowid IN (
                    SELECT rowid FROM name_terms WHERE name_terms MATCH ?
                    UNION SELECT id FROM entries WHERE dir_id IN (
                        SELECT rowid FROM directory_terms WHERE directory_terms MATCH ?))''')
                parameters.extend((name_query,path_query))
        usable = [fragment for fragment in fragments if len(fragment)>=3]
        if usable and not clauses:
            # 没有其它全文条件时，用最长的目录片段经 directory_terms 收窄；f.parent LIKE 仍逐条精确验证。
            clauses.append('''f.rowid IN (SELECT id FROM entries WHERE dir_id IN (
                SELECT rowid FROM directory_terms WHERE directory_terms MATCH ?))''')
            parameters.append(_phrase(max(usable, key=len)))
        return source,clauses,parameters

    def import_legacy(self, source, progress=None):
        """从一致性只读快照导入，旧库继续服务；调用方须在快照前开启目录通知并在切换前追赶。"""
        source = Path(source)
        if source.resolve() == self.db_path.resolve():
            raise ValueError('迁移目标必须与旧库不同')
        with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True)) as old, closing(self._connect()) as db:
            cancelled = lambda: self.stop_event.is_set() or bool(self._startup_cancel and self._startup_cancel.is_set())
            db.set_progress_handler(cancelled,2000)
            old.set_progress_handler(cancelled,2000)
            old.execute('BEGIN')
            with db:
                db.execute('DELETE FROM pending_dirs')
                self._clear_all(db)  # 上次中断的半成品直接清空底层表与全文索引，不逐行删除
                db.execute("DELETE FROM state WHERE key!='schema_version'")
            rows = old.execute('SELECT path,parent,name,name_lower,full_pinyin,initials,is_dir,search_text,0 FROM files ORDER BY rowid')
            self.count = 0
            while batch := rows.fetchmany(4000):
                if cancelled():
                    raise InterruptedError('索引迁移已取消，旧库保持可用')
                with db:
                    self._upsert_children(db,batch)
                self.count += len(batch)
                if progress:
                    progress(self.count)
            with db:
                for table, columns in (('state','key,value'),('directory_state','path,mtime_ns'),('pending_dirs','path,recursive')):
                    cursor = old.execute(f'SELECT {columns} FROM {table}')
                    while batch := cursor.fetchmany(4000):
                        db.executemany(f'INSERT OR REPLACE INTO {table} VALUES(?,?)',batch)
                db.execute("INSERT OR REPLACE INTO state VALUES('schema_version','2')")
                db.execute("INSERT OR REPLACE INTO state VALUES('import_complete','1')")
                # 快照与监听之间可能漏掉离线变化：首轮立即做 mtime 校验，校验完成才算就绪；
                # 导入产生大量全文段，空闲后再分步合并。
                db.execute("INSERT OR REPLACE INTO state VALUES('catchup_due','now')")
                db.execute("DELETE FROM state WHERE key IN ('fts_optimized','verify_cursor')")
            old.rollback()
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
