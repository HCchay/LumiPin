"""全盘文件名索引：磁盘保存、后台遍历、目录通知；不读取文件内容。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
from contextlib import nullcontext
import fnmatch
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from .engine import AdvancedQueryParser, IndexEntry, PinyinFuzzyMatcher, index_connection
from .live_index import LiveIndex

log = logging.getLogger(__name__)


def fixed_drives():
    """只自动扫描本机固定磁盘；网络盘和移动介质可通过自定义范围添加。"""
    if os.name != "nt":
        return []
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetLogicalDrives.restype = wintypes.DWORD
    api.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    mask = api.GetLogicalDrives()
    return [Path(f"{chr(65 + i)}:\\") for i in range(26)
            if mask & (1 << i) and api.GetDriveTypeW(f"{chr(65 + i)}:\\") == 3]


def _like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@lru_cache(maxsize=8192)
def _keys(name):
    full, initials, _ = PinyinFuzzyMatcher.extract_pinyin_keys(name)
    return full, initials


def _lower_priority():
    if os.name == "nt":
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.GetCurrentThread.restype = wintypes.HANDLE
        api.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        api.SetThreadPriority(api.GetCurrentThread(), -2)


class _GlobalWatch(LiveIndex):
    notify_filter = 0x03  # 仅监听文件名与目录名变更，避免内容写入撑爆内核通知缓冲区。

    def sync_paths(self, paths):
        self.engine.enqueue_changes(paths)


class GlobalFileIndex:
    """不把全盘条目放入内存；首扫可续接，完成后靠文件系统通知更新。"""

    def __init__(self, db_path, roots=None, exclude_rules=(), status=None, changed=None, cancel=None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.custom_roots = list(fixed_drives() if roots is None else roots)
        self.exclude_rules = tuple(rule.casefold() for rule in exclude_rules)
        self.status_callback = status or (lambda message: None)
        self.changed_callback = changed or (lambda: None)
        self.stop_event = threading.Event()
        self._startup_cancel = cancel
        self._wake = threading.Event()
        self.thread = None
        self.watcher = None
        self.indexing = False
        self.query_limited = False
        self.count = 0
        self.errors = {}
        self._guard = threading.Lock()
        self._changes = {}
        self._readers = 0
        self._ignored_unity = frozenset()
        self._internal = os.path.normcase(str(self.db_path.parent.resolve()))
        self._last_status = 0.0
        self._last_change = 0.0
        self._init_db()

    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        db.execute("PRAGMA cache_size=-4096")
        return db

    def _init_db(self):
        _lower_priority()  # 构建旧索引的名称加速表也在维护线程低优先级完成。
        with index_connection(self.db_path) as db:
            db.set_progress_handler(lambda: self.stop_event.is_set() or
                                    bool(self._startup_cancel and self._startup_cancel.is_set()), 2000)
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS files (
                    path TEXT PRIMARY KEY COLLATE NOCASE, parent TEXT COLLATE NOCASE,
                    name TEXT, name_lower TEXT, full_pinyin TEXT, initials TEXT,
                    is_dir INTEGER, search_text TEXT, generation TEXT);
                CREATE INDEX IF NOT EXISTS files_parent ON files(parent);
                CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
                    search_text, content='files', content_rowid='rowid', tokenize='trigram');
                CREATE TRIGGER IF NOT EXISTS files_insert AFTER INSERT ON files BEGIN
                    INSERT INTO terms(rowid,search_text) VALUES(new.rowid,new.search_text);
                END;
                CREATE TRIGGER IF NOT EXISTS files_delete AFTER DELETE ON files BEGIN
                    INSERT INTO terms(terms,rowid,search_text) VALUES('delete',old.rowid,old.search_text);
                END;
                CREATE TRIGGER IF NOT EXISTS files_update AFTER UPDATE OF search_text ON files
                WHEN old.search_text != new.search_text BEGIN
                    INSERT INTO terms(terms,rowid,search_text) VALUES('delete',old.rowid,old.search_text);
                    INSERT INTO terms(rowid,search_text) VALUES(new.rowid,new.search_text);
                END;
                CREATE TABLE IF NOT EXISTS pending_dirs(path TEXT PRIMARY KEY COLLATE NOCASE, recursive INTEGER);
                CREATE TABLE IF NOT EXISTS directory_state(path TEXT PRIMARY KEY COLLATE NOCASE,mtime_ns INTEGER);
                CREATE VIRTUAL TABLE IF NOT EXISTS name_terms USING fts5(
                    name_lower,full_pinyin,initials,content='files',content_rowid='rowid',tokenize='trigram');
                CREATE TRIGGER IF NOT EXISTS names_insert AFTER INSERT ON files BEGIN
                    INSERT INTO name_terms(rowid,name_lower,full_pinyin,initials)
                    VALUES(new.rowid,new.name_lower,new.full_pinyin,new.initials);
                END;
                CREATE TRIGGER IF NOT EXISTS names_delete AFTER DELETE ON files BEGIN
                    INSERT INTO name_terms(name_terms,rowid,name_lower,full_pinyin,initials)
                    VALUES('delete',old.rowid,old.name_lower,old.full_pinyin,old.initials);
                END;
                CREATE TRIGGER IF NOT EXISTS names_update AFTER UPDATE OF name_lower,full_pinyin,initials ON files
                WHEN old.name_lower!=new.name_lower OR old.full_pinyin!=new.full_pinyin OR old.initials!=new.initials BEGIN
                    INSERT INTO name_terms(name_terms,rowid,name_lower,full_pinyin,initials)
                    VALUES('delete',old.rowid,old.name_lower,old.full_pinyin,old.initials);
                    INSERT INTO name_terms(rowid,name_lower,full_pinyin,initials)
                    VALUES(new.rowid,new.name_lower,new.full_pinyin,new.initials);
                END;
                CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT);
            """)
            if not db.execute("SELECT 1 FROM state WHERE key='name_index_ready' AND value='1'").fetchone():
                db.execute("INSERT INTO name_terms(name_terms) VALUES('rebuild')")
                db.execute("INSERT OR REPLACE INTO state VALUES('name_index_ready','1')")
            self.count = db.execute("SELECT count(*) FROM files").fetchone()[0]

    @property
    def status_text(self):
        drives = "、".join(str(p).rstrip("\\/") for p in self.custom_roots)
        text = f"全盘索引{'建立中' if self.indexing else ''} · {self.count:,} 项 · {drives}"
        if self.errors:
            text += " · 部分目录无权访问或暂不可用"
        if self.query_limited:
            text += " · 请补充关键词缩小搜索范围"
        return text

    def allowed(self, path):
        absolute = os.path.abspath(path)
        key = os.path.normcase(absolute)
        if key == self._internal or key.startswith(self._internal + os.sep):
            return False
        if any(key == prefix or key.startswith(prefix + os.sep) for prefix in self._ignored_unity):
            return False
        name = os.path.basename(key)
        if any(fnmatch.fnmatch(key, rule) or fnmatch.fnmatch(name, rule)
               for rule in self.exclude_rules):
            return False
        for root in self.custom_roots:
            root_key = os.path.normcase(os.path.abspath(root))
            prefix = root_key.rstrip("\\/") + os.sep
            if key == root_key or key.startswith(prefix):
                parts = Path(os.path.relpath(absolute, root)).parts
                # Unity Library 等是可再生缓存；只在确认工程标记后跳过，
                # 普通素材目录即使叫 Library 也照常检索。
                cache_names = {"library", "temp", "obj", "logs"}
                for position, part in enumerate(parts):
                    if part.casefold() in cache_names:
                        project = Path(root).joinpath(*parts[:position])
                        if (project / "ProjectSettings/ProjectVersion.txt").is_file() and (project / "Assets").is_dir():
                            cache = os.path.normcase(str(project / part))
                            self._ignored_unity = self._ignored_unity | {cache}
                            return False
                if self.exclude_rules:
                    parent = os.path.abspath(root)
                    for part in parts[:-1]:
                        parent = os.path.join(parent, part)
                        if any(fnmatch.fnmatch(os.path.normcase(parent), rule) or
                               fnmatch.fnmatch(part.casefold(), rule) for rule in self.exclude_rules):
                            return False
                # 系统目录及临时缓存不属于日常资源；不限制资源目录层数。
                if parts and parts[0].casefold() in {
                        "windows", "$recycle.bin", "system volume information", "$windows.~bt"}:
                    return False
                if any(part.casefold() in {"$recycle.bin", ".git", ".svn", "__pycache__"}
                       for part in parts):
                    return False
                lowered = tuple(part.casefold() for part in parts)
                if any(lowered[i:i+3] == ("appdata", "local", "temp")
                       for i in range(max(0, len(lowered)-2))):
                    return False
                return True
        return False

    def is_internal_notification(self, path, action):
        # 名称索引不保存正文、大小或修改时间；内容变化无需重扫父目录。
        # 新增/删除/改名仍由 1/2/4/5 通知更新，元数据在搜索命中时读取。
        return action == 3 or not self.allowed(path)

    def start(self):
        if self.thread:
            return
        self.watcher = _GlobalWatch(self)
        self.watcher.start()
        self.thread = threading.Thread(target=self._run, daemon=True, name="LumiGlobalIndex")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self._wake.set()
        if self.watcher:
            self.watcher.stop()
        if self.thread:
            self.thread.join(timeout=3)

    def enqueue_changes(self, paths):
        with self._guard:
            for path in paths:
                if not self.allowed(path):
                    continue
                # 扫描父目录可以同时识别删除、重命名及新建的整个子树。
                is_root = any(os.path.normcase(os.path.abspath(path)) ==
                              os.path.normcase(os.path.abspath(root)) for root in self.custom_roots)
                directory = str(path) if is_root else os.path.dirname(path)
                self._changes[directory] = self._changes.get(directory, False) or is_root
        self._wake.set()

    def _notify(self, db, force=False):
        now = time.monotonic()
        if force or now - self._last_status > 2:
            self.status_callback(self.status_text)
            self._last_status = now
        if force or now - self._last_change > 3:
            self.changed_callback()
            self._last_change = now

    def _prepare(self, db):
        signature = repr((tuple(map(str, self.custom_roots)), self.exclude_rules))
        previous = dict(db.execute("SELECT key,value FROM state"))
        resume = previous.get("signature") == signature and db.execute(
            "SELECT 1 FROM pending_dirs LIMIT 1").fetchone()
        if resume:
            return
        roots = [str(root) for root in self.custom_roots]
        rules = repr(self.exclude_rules)
        changed = previous.get("signature") != signature
        # 排除规则不变、只是根目录增减（如移动硬盘插拔）时，只清理被移除的根，
        # 保留其余磁盘的已有索引，避免每次插拔都从零重扫全盘。
        incremental = False
        old_roots = []
        if changed and previous.get("rules") == rules and previous.get("roots"):
            try:
                old_roots = [str(path) for path in json.loads(previous["roots"])]
                incremental = True
            except (TypeError, ValueError):
                incremental = False
        with db:
            db.execute("DELETE FROM pending_dirs")
            # 变更范围只清理索引，绝不修改源文件。
            if changed and incremental:
                current = {os.path.normcase(os.path.abspath(path)) for path in roots}
                for old in old_roots:
                    if os.path.normcase(os.path.abspath(old)) not in current:
                        self._remove_tree(db, old)
            elif changed:
                db.execute("DELETE FROM files")
                db.execute("DELETE FROM directory_state")
            db.execute("INSERT OR REPLACE INTO state VALUES('signature',?)", (signature,))
            db.execute("INSERT OR REPLACE INTO state VALUES('roots',?)", (json.dumps(roots),))
            db.execute("INSERT OR REPLACE INTO state VALUES('rules',?)", (rules,))
            db.executemany("INSERT OR IGNORE INTO pending_dirs VALUES(?,1)",
                           [(root,) for root in roots])
        if changed and not incremental:
            self.count = 0

    def _remove_tree(self, db, path):
        removed = db.execute("DELETE FROM files WHERE path=? OR path LIKE ? ESCAPE '\\'",
                             (path, _like(path.rstrip("\\/")) + _like(os.sep) + "%")).rowcount
        self.count -= removed
        db.execute("DELETE FROM pending_dirs WHERE path=? OR path LIKE ? ESCAPE '\\'",
                   (path, _like(path.rstrip("\\/")) + _like(os.sep) + "%"))
        db.execute("DELETE FROM directory_state WHERE path=? OR path LIKE ? ESCAPE '\\'",
                   (path, _like(path.rstrip("\\/")) + _like(os.sep) + "%"))

    def _scan_directory(self, db, directory, recursive=True, commit=True):
        if self.stop_event.is_set():
            return
        generation = self._new_generation()
        children, directories = [], []
        known_entries = {os.path.normcase(path): is_dir for path, is_dir in db.execute(
            "SELECT path,is_dir FROM files WHERE parent=?", (directory,))}
        known_dirs = {path for path, is_dir in known_entries.items() if is_dir} if not recursive else set()
        try:
            if not self.allowed(directory) or os.path.islink(directory) or os.path.isjunction(directory):
                with (db if commit else nullcontext()):
                    self._remove_tree(db, directory)
                return
            mtime_ns = os.stat(directory, follow_symlinks=False).st_mtime_ns
            previous = db.execute("SELECT mtime_ns FROM directory_state WHERE path=?", (directory,)).fetchone()
            if recursive and previous and previous[0] == mtime_ns:
                # 停机期间没有改名/增删的目录只遍历已知子目录，避免反复枚举全部文件。
                # 内容修改不影响名称索引；大小和修改时间在搜索命中时读取。
                with (db if commit else nullcontext()):
                    db.execute("INSERT INTO pending_dirs SELECT path,1 FROM files WHERE parent=? AND is_dir=1 "
                               "ON CONFLICT(path) DO UPDATE SET recursive=1", (directory,))
                    db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
                return
            with os.scandir(directory) as entries:
                for entry in entries:
                    if self.stop_event.is_set():
                        return  # 不把中途取消当成目录中的文件已删除。
                    while self._readers and not self.stop_event.is_set():
                        self.stop_event.wait(.02)
                    if not self.allowed(entry.path) or entry.is_symlink() or entry.is_junction():
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    name = entry.name
                    full, initials = _keys(name)
                    text = f"{entry.path.casefold()}\n{full}\n{initials}"
                    children.append((entry.path, directory, name, name.casefold(), full,
                                     initials, int(is_dir), text, generation))
                    if is_dir and (recursive or os.path.normcase(entry.path) not in known_dirs):
                        directories.append((entry.path,))
        except FileNotFoundError:
            with (db if commit else nullcontext()):
                self._remove_tree(db, directory)
                db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
            return
        except OSError:
            self.errors[directory] = "目录暂不可读"
            with (db if commit else nullcontext()):
                db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
            return
        with (db if commit else nullcontext()):
            # 未改变的名称和路径不会再次写入 FTS，启动后的补扫只更新目录清单。
            self._upsert_children(db, children)
            self.count += sum(os.path.normcase(child[0]) not in known_entries for child in children)
            removed = list(db.execute("SELECT path,is_dir FROM files WHERE parent=? AND generation!=?",
                                      (directory, generation)))
            for old_path, was_dir in removed:
                if was_dir:
                    self._remove_tree(db, old_path)
                else:
                    self.count -= self._delete_file(db, old_path)
            db.executemany("INSERT INTO pending_dirs VALUES(?,1) ON CONFLICT(path) DO UPDATE SET recursive=1", directories)
            db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
            db.execute("INSERT OR REPLACE INTO directory_state VALUES(?,?)", (directory, mtime_ns))
        self.errors.pop(directory, None)

    def _new_generation(self):
        return uuid.uuid4().hex

    def _upsert_children(self, db, children):
        db.executemany("""INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET path=excluded.path,parent=excluded.parent,
            name=excluded.name,name_lower=excluded.name_lower,full_pinyin=excluded.full_pinyin,
            initials=excluded.initials,is_dir=excluded.is_dir,search_text=excluded.search_text,
            generation=excluded.generation""", children)

    def _delete_file(self, db, path):
        return db.execute("DELETE FROM files WHERE path=?", (path,)).rowcount

    def _query_source(self, names, long_terms):
        if not long_terms:
            return 'files f', [], []
        table = 'name_terms' if names else 'terms'
        match = ' AND '.join('"' + term.replace('"', '""') + '"' for term in long_terms)
        return f'{table} JOIN files f ON f.rowid={table}.rowid', [table+' MATCH ?'], [match]

    def _run(self):
        # 降低此线程的调度优先级，避免批量索引抢占截图和鼠标交互。
        _lower_priority()
        db = self._connect()
        try:
            # 取消也能打断大型目录的 SQLite 批量写入，回滚后保留待扫描目录。
            db.set_progress_handler(lambda: self.stop_event.is_set(), 2000)
            # 索引可重建；WAL 保证事务一致性，避免每个小目录都强制刷盘。
            db.execute("PRAGMA synchronous=NORMAL")
            self._prepare(db)
            self.indexing = True
            self._notify(db, True)
            while not self.stop_event.is_set():
                if self._readers:
                    self.stop_event.wait(.02)
                    continue
                with self._guard:
                    changes, self._changes = self._changes, {}
                if changes:
                    with db:
                        db.executemany("INSERT INTO pending_dirs VALUES(?,?) ON CONFLICT(path) DO UPDATE SET recursive=max(recursive,excluded.recursive)",
                                       [(p, int(recursive)) for p, recursive in changes.items() if self.allowed(p)])
                rows = db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid LIMIT 32").fetchall()
                if not rows:
                    if self.indexing:
                        self.indexing = False
                        self._notify(db, True)
                    self._wake.wait(30)
                    self._wake.clear()
                    if self.watcher and self.watcher.errors:
                        # 通知句柄失效时明确提示，避免把停止更新当作完整索引。
                        self.errors.update(self.watcher.errors)
                        self._notify(db)
                    continue
                self.indexing = True
                count_before = self.count
                try:
                    with db:
                        for directory, recursive in rows:
                            if self.stop_event.is_set():
                                break
                            self._scan_directory(db, directory, bool(recursive), commit=False)
                except Exception:
                    self.count = count_before  # SQL 回滚时同步回滚内存统计。
                    raise
                self._notify(db)
                if self.stop_event.wait(.010):
                    break
        except Exception:
            if not self.stop_event.is_set():
                log.exception("全盘索引失败；已保存的结果仍可搜索")
                self.errors["index"] = "索引中断"
                self.status_callback("全盘索引中断；已保存的结果仍可搜索，请重新启动补扫。")
        finally:
            db.close()

    def candidates(self, query, folders_only=False, limit=600, cancel=None):
        """三字片段索引先收窄候选；文件元数据仅在命中时读取。"""
        with self._guard:
            self._readers += 1
        try:
            return self._candidates(query, folders_only, limit, cancel)
        finally:
            with self._guard:
                self._readers -= 1

    def _candidates(self, query, folders_only=False, limit=600, cancel=None):
        self.query_limited = False
        parsed = AdvancedQueryParser.parse(query.strip())
        if not query.strip() or parsed.at_prefix is not None:
            return []
        terms = parsed.keywords + parsed.exact_phrases
        long_terms = [term for term in terms if len(term) >= 3]
        where, values = [], []
        if folders_only or parsed.folders_only:
            where.append("f.is_dir=1")
        elif parsed.files_only or parsed.include_exts:
            where.append("f.is_dir=0")
        app_clause = "(f.is_dir=0 AND (" + " OR ".join(
            "f.name_lower LIKE '%" + suffix + "'" for suffix in
            (".lnk", ".exe", ".bat", ".cmd", ".appref-ms")) + "))"
        if parsed.apps_only:
            where.append(app_clause)
        if parsed.files_only:
            where.append("NOT " + app_clause)
        if parsed.include_exts:
            where.append("(" + " OR ".join("f.name_lower LIKE ? ESCAPE '\\'" for _ in parsed.include_exts) + ")")
            values.extend("%" + _like(ext) for ext in parsed.include_exts)
        for ext in parsed.exclude_exts:
            where.append("f.name_lower NOT LIKE ? ESCAPE '\\'")
            values.append("%" + _like(ext))
        for term in parsed.exclude_keywords:
            where.append("f.search_text NOT LIKE ? ESCAPE '\\'")
            values.append("%" + _like(term.casefold()) + "%")
        for fragment in parsed.path_fragments:
            where.append("f.parent LIKE ? ESCAPE '\\'")
            values.append("%" + _like(fragment.casefold()) + "%")
        db = self._connect()
        deadline = time.monotonic() + 1.5
        interrupted = lambda: self.stop_event.is_set() or (cancel and cancel.is_set()) or time.monotonic() > deadline
        db.set_progress_handler(interrupted, 2000)
        metadata = {}
        metadata_filtered = bool(parsed.size_ranges or parsed.date_ranges)
        def rows_for(names, row_limit):
            clauses, parameters = list(where), list(values)
            source, index_clauses, index_parameters = self._query_source(names, long_terms)
            clauses.extend(index_clauses)
            parameters.extend(index_parameters)
            for term in terms:
                fields = ("name_lower",) if names and term in parsed.exact_phrases else (
                    ("name_lower", "full_pinyin", "initials") if names else ("search_text",))
                clauses.append("(" + " OR ".join(f"f.{field} LIKE ? ESCAPE '\\'" for field in fields) + ")")
                parameters.extend("%" + _like(term.casefold()) + "%" for field in fields)
            # 大小/日期只能在命中时现取；按批读取直到收集足量有效结果，
            # 不能让前 600 个不满足条件的文件挤掉后面的唯一有效文件。
            parameters.append(-1 if metadata_filtered else row_limit)
            sql = ("SELECT f.name,f.name_lower,f.full_pinyin,f.initials,f.path,f.parent,f.is_dir FROM " + source
                   + (" WHERE " + " AND ".join(clauses) if clauses else "")
                   + (" ORDER BY f.is_dir DESC,length(f.name),f.name_lower" if names else "") + " LIMIT ?")
            try:
                cursor = db.execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                if "interrupt" not in str(exc).lower():
                    raise
                self.query_limited = not self.stop_event.is_set() and not (cancel and cancel.is_set())
                return []
            accepted = []
            try:
                while not interrupted():
                    batch = cursor.fetchmany(min(128, row_limit))
                    if not batch:
                        return accepted
                    for row in batch:
                        if interrupted():
                            break
                        if metadata_filtered:
                            if not self.allowed(row[4]):
                                continue
                            if interrupted():
                                break
                            try:
                                st = os.stat(row[4], follow_symlinks=False)
                            except OSError:
                                continue
                            if any((low is not None and st.st_size < low) or
                                   (high is not None and st.st_size > high)
                                   for low, high in parsed.size_ranges):
                                continue
                            if any((low is not None and st.st_mtime < low) or
                                   (high is not None and st.st_mtime > high)
                                   for low, high in parsed.date_ranges):
                                continue
                            metadata[row[4]] = st
                        accepted.append(row)
                        if len(accepted) >= row_limit:
                            return accepted
                self.query_limited = not self.stop_event.is_set() and not (cancel and cancel.is_set())
                return accepted
            except sqlite3.OperationalError as exc:
                if "interrupt" not in str(exc).lower():
                    raise
                self.query_limited = not self.stop_event.is_set() and not (cancel and cancel.is_set())
                return [] if (self.stop_event.is_set() or (cancel and cancel.is_set())) else accepted
            finally:
                cursor.close()
        rows = []
        try:
            rows = rows_for(True, limit)
            # 单关键词原有排序只匹配名称，无需读取整条 Unity 工程路径的数十万命中。
            if not interrupted() and len(rows) < limit and (len(parsed.keywords) > 1 or parsed.exact_phrases or parsed.path_fragments):
                known = {row[4] for row in rows}
                rows.extend(row for row in rows_for(False, limit) if row[4] not in known)
                rows = rows[:limit]
        except sqlite3.OperationalError as exc:
            if "interrupt" not in str(exc).lower():
                raise
            self.query_limited = not self.stop_event.is_set() and not (cancel and cancel.is_set())
            # 元数据查询已经校验的结果可直接交付，不再给过期查询增加 IO 预算。
        finally:
            db.close()
        if self.query_limited and not metadata_filtered:
            deadline = time.monotonic() + .2
        results = []
        for name, lower, full, initials, path, parent, is_dir in rows:
            if self.stop_event.is_set() or (cancel and cancel.is_set()):
                break
            # 预算耗尽只停止继续检索；已校验的命中只转换内存数据，不能再次丢弃。
            if path not in metadata and interrupted():
                break
            if path not in metadata and not self.allowed(path):
                continue
            try:
                st = metadata.get(path) or os.stat(path, follow_symlinks=False)
            except OSError:
                continue
            ext = os.path.splitext(name)[1].lower()
            display = os.path.splitext(name)[0] if ext in (".lnk", ".appref-ms") else name
            results.append(IndexEntry(display, display.lower(), full, initials, path, parent,
                                      bool(is_dir), not is_dir and ext in {
                                          ".lnk", ".exe", ".bat", ".cmd", ".appref-ms"},
                                      st.st_mtime, 0 if is_dir else st.st_size))
        return results
