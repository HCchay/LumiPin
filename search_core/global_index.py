"""全盘文件名索引：磁盘保存、后台遍历、目录通知；不读取文件内容。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
from collections import deque
from contextlib import nullcontext
import fnmatch
import json
import logging
import operator
import os
from pathlib import Path
import sqlite3
import stat
import string
import threading
import time
import uuid

from .engine import AdvancedQueryParser, IndexEntry, PinyinFuzzyMatcher, index_connection
from .live_index import LiveIndex

log = logging.getLogger(__name__)

# 后台节奏参数（秒）集中在此，便于按机器负载调整。
CATCHUP_DELAY_S = 300              # 已完成的索引启动后，空闲多久再做离线变化校验
CATCHUP_MIN_INTERVAL_S = 1800      # 两次完整校验之间的最短间隔；频繁重启不会反复校验
CATCHUP_MIN_STARTUP_DELAY_S = 60   # 上次遗留的到期时间已过时，启动后也至少等这么久
OVERFLOW_DELAY_S = 30              # 通知缓冲区溢出或监听重建后，延迟多久校验该根
BATCH_BUDGET_S = .05               # 单个写事务的时间预算，到点即提交并让出
SCAN_THROTTLE_FACTOR = 1           # 建库/通知队列：每批后休息“本批耗时 × 系数”
VERIFY_THROTTLE_FACTOR = 4         # 校验/维护：约 ≤20% 单核
SCAN_THROTTLE_MAX_S = 1.0          # 单次休息上限；按节流系数放大（校验/维护为 4 秒），长步骤后也保持预算
VERIFY_BATCH_ROWS = 256            # 校验每次读取的目录数
CHANGE_NOTIFY_INTERVAL_S = 3       # 结果刷新通知的最短间隔（仅在确有增删改时发送）
INDEX_RETRY_MAX_S = 60             # 后台线程异常后的退避上限
POISON_RETRY_LIMIT = 3             # 同一目录连续出错这么多次后，本次运行内跳过（不写库，重启后再试）
UNITY_CACHE_LIMIT = 4096           # Unity 工程判断缓存上限
UNITY_NEGATIVE_TTL_S = 30          # “不是 Unity 工程”结论的有效期；新建工程后很快就能识别
# Library 下 Unity 专有的数据库与版本文件。按字母顺序复制或拉取整个工程时，它们往往早于
# ProjectSettings 写入；据此提前认出工程，避免把复制中的大量缓存文件写进索引。
UNITY_LIBRARY_MARKERS = ("ArtifactDB", "SourceAssetDB", "LibraryFormatVersion.txt")
MAINTENANCE_DIRS_PER_STEP = 4000   # 回收无引用目录时每步检查的 id 区间
FTS_MERGE_PAGES = 256              # FTS 合并每步写入的页数
_LINK_TAGS = (0xA000000C, 0xA0000003)  # 符号链接、junction；云盘占位目录不算链接
# Unity 工程标记文件（normcase 后的路径后缀）；收到它的新增通知时撤销该工程的缓存结论。
_UNITY_VERSION_FILE = os.path.normcase(os.path.join(os.sep, "ProjectSettings", "ProjectVersion.txt"))
_UNITY_MARKER_FILES = (_UNITY_VERSION_FILE,) + tuple(
    os.path.normcase(os.path.join(os.sep, "Library", name)) for name in UNITY_LIBRARY_MARKERS)
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# allowed() 路径过滤用到的目录名（casefold 后），提到模块级，免得每个路径都重建集合。
_CACHE_DIR_NAMES = frozenset({"library", "temp", "obj", "logs"})  # 确认是 Unity 工程后才跳过
_SYSTEM_TOP_DIRS = frozenset({"windows", "$recycle.bin", "system volume information", "$windows.~bt"})
_SKIPPED_DIR_NAMES = frozenset({"$recycle.bin", ".git", ".svn", "__pycache__"})
_TEMP_TAIL = ("local", "temp")  # 紧跟在 appdata 之后的两段：…\AppData\Local\Temp 下的临时文件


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


def _encodable(text):
    """SQLite 绑定参数必须是合法 UTF-8；含孤立代理（lone surrogate）的名称无法写入。"""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _sql_nocase(text):
    """与 SQLite 的 NOCASE 规则一致：只折叠 ASCII 大小写（Ä 与 ä 在库里算两行）。
    比对已有子项时用它建键，和 upsert 判断“是否同一行”的规则保持一致。"""
    return text.translate(_ASCII_LOWER)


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

    def overflow(self, root):
        # 缓冲区溢出只说明“这棵树里可能漏了通知”；标脏后延迟做 mtime 门控校验，不整盘重扫。
        self.engine.mark_dirty(root)


class GlobalFileIndex:
    """不把全盘条目放入内存；首扫可续接，完成后靠文件系统通知更新。"""

    def __init__(self, db_path, roots=None, exclude_rules=(), status=None, changed=None, cancel=None,
                 notification_failed=None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.custom_roots = list(fixed_drives() if roots is None else roots)
        self.exclude_rules = tuple(rule.casefold() for rule in exclude_rules)
        self.status_callback = status or (lambda message: None)
        self.changed_callback = changed or (lambda: None)
        # 结果刷新回调抛错时上报（例如界面已销毁），由调用方决定是否改用轮询。
        self.notification_failed = notification_failed
        self.stop_event = threading.Event()
        self._startup_cancel = cancel
        self._wake = threading.Event()
        self.thread = None
        self.watcher = None
        self.indexing = False
        self.query_limited = False
        self.count = 0
        self.revision = 0  # 每次发出“结果已变化”通知时 +1，供轮询回退比较。
        self.errors = {}
        self._guard = threading.Lock()
        self._changes = {}
        self._readers = 0
        self._ignored_unity = frozenset()
        self._root_cache = None  # (custom_roots 快照, 预先规范化的监听根表)；见 _root_table()。
        self._ignored_cache = None  # (_ignored_unity, 加分隔符的前缀元组)；见 _ignored_prefixes()。
        self._unity_cache = {}  # 工程目录 → (是否 Unity 工程, 判定时间)；含否定结果。
        self._unity_purge = deque()  # 由“不是工程”转为“是工程”的目录；索引线程据此清理已写入的缓存目录。
        self._internal = os.path.normcase(str(self.db_path.parent.resolve()))
        self._last_status = 0.0
        self._last_change = float("-inf")  # 上次发出“结果已变化”的时刻；首次变化立即通知。
        self._dirty = False  # 本轮是否真的增删改了索引；只有变化才通知界面刷新。
        self._dirty_roots = {}  # normcase(根) → (根, 到期 monotonic)；溢出/重建后延迟校验。
        self._root_verify = None  # 正在校验的脏根：[根, 游标]
        self._catchup_due = None  # 离线变化校验的到期墙钟时间；None 表示无需校验。
        self._verify_cursor = ""
        self._recursive_catchup = False  # 旧版建立的库：首次到期时按旧方式递归补扫一次。
        self._building = False  # 本次启动是否在（重新）建立整盘索引。
        self._background_scan = False  # 旧库递归补扫进行中：队列按校验预算节流，排空后恢复。
        self._retry_delay = 1.0
        self._current_path = None  # 正在扫描/校验的目录；出错时据此识别反复失败的“毒行”。
        self._failure = (None, 0)  # (目录, 连续失败次数)
        self._quarantine = set()  # 本次运行内跳过的目录；只在内存中，重启后重试。
        self._generation = 0
        self._gc_cursor = None  # 无引用目录回收进度；None 表示本轮无需回收。
        self._fts_merge = None  # 待合并的 FTS 表队列；None 表示尚未检查。
        self._maintenance_after = 0.0  # 后台维护最早开始时间（启动后先空闲一段时间）。
        self._watch_error_keys = set()
        self._read_lock = threading.Lock()
        self._reader_dbs = {}  # 线程 id → [只读连接, 是否正在使用]
        self._init_db()

    def _connect(self):
        # 查询线程复用的只读连接可能在 stop() 所在线程关闭，因此不限定创建线程。
        db = sqlite3.connect(self.db_path, timeout=5, check_same_thread=False)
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
        ignored = self._ignored_unity
        if ignored and (key in ignored or key.startswith(self._ignored_prefixes(ignored))):
            return False
        if self.exclude_rules:
            name = os.path.basename(key)
            if any(fnmatch.fnmatch(key, rule) or fnmatch.fnmatch(name, rule)
                   for rule in self.exclude_rules):
                return False
        for root, root_key, prefix, segments in self._root_table():
            if key == root_key or key.startswith(prefix):
                parts = self._relative_parts(absolute, root, segments)
                lowered = tuple(map(str.casefold, parts))
                # Unity Library 等是可再生缓存；只在确认工程标记后跳过，
                # 普通素材目录即使叫 Library 也照常检索。
                if not _CACHE_DIR_NAMES.isdisjoint(lowered):
                    for position, folded in enumerate(lowered):
                        if folded in _CACHE_DIR_NAMES:
                            project = Path(root).joinpath(*parts[:position])
                            if self._is_unity_project(project):
                                cache = os.path.normcase(str(project / parts[position]))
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
                if lowered and lowered[0] in _SYSTEM_TOP_DIRS:
                    return False
                if not _SKIPPED_DIR_NAMES.isdisjoint(lowered):
                    return False
                if "appdata" in lowered and any(lowered[i+1:i+3] == _TEMP_TAIL
                                                for i, folded in enumerate(lowered) if folded == "appdata"):
                    return False
                return True
        return False

    def _ignored_prefixes(self, ignored):
        """已确认的 Unity 缓存目录各加分隔符，合成可直接交给 str.startswith 的元组。
        _ignored_unity 每次更新都换成新的 frozenset，按对象身份判断是否需要重建。"""
        cached = getattr(self, "_ignored_cache", None)  # 兼容未经 __init__ 构造的实例
        if cached is None or cached[0] is not ignored:
            cached = (ignored, tuple(prefix + os.sep for prefix in ignored))
            self._ignored_cache = cached
        return cached[1]

    def _root_table(self):
        """监听根预先规范化为 (根, normcase 后的根, 子路径前缀, 根的分段)，供 allowed() 逐项比对。
        通知重扫大目录时 allowed() 对每一项都要调用；原先每次都对每个根重做 abspath/normcase，
        现按根对象的身份缓存，custom_roots 被整体替换或原地增删时自动重建。
        相对路径的根会随当前目录变化，不缓存，每次照旧现算。"""
        roots = self.custom_roots
        cached = getattr(self, "_root_cache", None)  # 兼容未经 __init__ 构造的实例
        if cached and len(cached[0]) == len(roots) and all(map(operator.is_, cached[0], roots)):
            return cached[1]
        table, stable = [], True
        for root in roots:
            root_key = os.path.normcase(os.path.abspath(root))
            drive, separator, _ = os.path.splitroot(os.fspath(root))
            stable = stable and bool(drive and separator)
            # 与 os.path.relpath 取起点的方式一致；只有普通盘符路径才走快速分段。
            start = os.path.abspath(os.path.normpath(root))
            segments = None
            if start[1:3] == ":\\" and ":" not in start[2:] and "/" not in start:
                segments = tuple(os.path.normcase(name) for name in start[3:].split("\\") if name)
            table.append((root, root_key, root_key.rstrip("\\/") + os.sep, segments))
        table = tuple(table)
        if stable:
            self._root_cache = (tuple(roots), table)
        return table

    @staticmethod
    def _relative_parts(absolute, root, segments):
        """与 Path(os.path.relpath(absolute, root)).parts 结果一致。
        absolute 已经 abspath 规范化：普通盘符路径直接按分隔符切分，免去 relpath 内部再做两次
        abspath 和 Path 解析。含冒号、分段以点或空格结尾、末尾带分隔符等少见写法再次规范化时
        可能变化，仍交给 relpath 计算。"""
        if (segments is None or absolute[1:3] != ":\\" or absolute.find(":", 2) >= 0 or "/" in absolute
                or ".\\" in absolute or " \\" in absolute
                or (len(absolute) > 3 and absolute[-1] in "\\. ")):
            return Path(os.path.relpath(absolute, root)).parts
        names = [name for name in absolute[3:].split("\\") if name]
        same = 0
        for start, name in zip(segments, names):  # 与 relpath 一样逐段按 normcase 比较
            if start != os.path.normcase(name):
                break
            same += 1
        return ("..",) * (len(segments) - same) + tuple(names[same:])

    def _is_unity_project(self, project):
        """判断目录是否 Unity 工程；结果有界缓存，否定结论按 TTL 过期，避免每个路径都反复读盘。
        复制或拉取中的工程可能还没有 ProjectSettings，因此 Library 下的 Unity 专有文件也算标记。
        由“不是工程”转为“是工程”时登记该目录，由索引线程清理之前按普通目录写入的缓存。"""
        key = os.path.normcase(str(project))
        now = time.monotonic()
        cached = self._unity_cache.get(key)
        if cached and (cached[0] or now - cached[1] < UNITY_NEGATIVE_TTL_S):
            return cached[0]
        result = (((project / "ProjectSettings/ProjectVersion.txt").is_file() and (project / "Assets").is_dir())
                  or any((project / "Library" / name).is_file() for name in UNITY_LIBRARY_MARKERS))
        if len(self._unity_cache) >= UNITY_CACHE_LIMIT:
            self._unity_cache.clear()
        self._unity_cache[key] = (result, now)
        if result and cached:
            # 可能在通知线程中、且持有 _guard（enqueue_changes）调用：这里只登记，不直接 mark_dirty。
            self._unity_purge.append(str(project))
            self._wake.set()
        return result

    def is_internal_notification(self, path, action):
        if action in (1, 5):  # 新增或改名得到的新名称
            self._forget_unity_result(path)
        # 名称索引不保存正文、大小或修改时间；内容变化无需重扫父目录。
        # 新增/删除/改名仍由 1/2/4/5 通知更新，元数据在搜索命中时读取。
        return action == 3 or not self.allowed(path)

    def _forget_unity_result(self, path):
        """新出现 Unity 工程标记时让该工程的否定结论立即过期，下次判断重新读盘，不必等 TTL。
        只标为过期而不删除：重新判断为工程时，据此清理之前已写进索引的缓存目录。"""
        key = os.path.normcase(os.path.abspath(path))
        if key.endswith(_UNITY_MARKER_FILES):
            project = os.path.dirname(os.path.dirname(key))
        elif os.path.basename(key) == "assets":
            project = os.path.dirname(key)
        else:
            return
        cached = self._unity_cache.get(project)
        if cached and not cached[0]:
            self._unity_cache[project] = (False, float("-inf"))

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
        self._close_readers()

    def mark_dirty(self, root, delay=None):
        """某个监听根可能漏了通知（溢出/重建）：到期后低速校验该根下各目录的 mtime。"""
        key = os.path.normcase(os.path.abspath(root))
        due = time.monotonic() + (OVERFLOW_DELAY_S if delay is None else delay)
        with self._guard:
            old = self._dirty_roots.get(key)
            # 反复溢出不推迟已安排的校验。
            self._dirty_roots[key] = (str(root), min(old[1], due) if old else due)
        self._wake.set()

    def _take_unity_purges(self):
        """新认出的 Unity 工程：立即按脏根校验其子孙目录，清掉之前写入的 Library 等缓存（只删索引，不动文件）。"""
        while self._unity_purge:
            self.mark_dirty(self._unity_purge.popleft(), delay=0)

    def enqueue_changes(self, paths):
        with self._guard:
            for path in paths:
                if not self.allowed(path):
                    continue
                # 扫描父目录可以同时识别删除、重命名及新建的整个子树。
                is_root = any(os.path.normcase(os.path.abspath(path)) ==
                              os.path.normcase(os.path.abspath(root)) for root in self.custom_roots)
                directory = str(path) if is_root else os.path.dirname(path)
                if not _encodable(directory):
                    continue  # 写不进 SQLite 的目录名不入队，否则写库失败后会被反复放回。
                self._changes[directory] = self._changes.get(directory, False) or is_root
        self._wake.set()

    def _notify(self, db, force=False):
        now = time.monotonic()
        if force or now - self._last_status > 2:
            self.status_callback(self.status_text)
            self._last_status = now
        # 只有确实增删改了索引才让界面重查，避免补扫期间反复刷新打断回车。
        # force 只让状态文字立即刷新；结果刷新始终遵守最短间隔，空闲时由 _idle_wait 到点补发。
        if self._dirty and now - self._last_change >= CHANGE_NOTIFY_INTERVAL_S:
            self._dirty = False
            self._last_change = now
            self.revision += 1
            try:
                self.changed_callback()
            except Exception as exc:
                log.warning("全盘索引变化通知失败：%s", exc)
                try:
                    if self.notification_failed:
                        self.notification_failed()
                except Exception:
                    log.exception("全盘索引通知失败回调异常")

    def _prepare(self, db):
        signature = repr((tuple(map(str, self.custom_roots)), self.exclude_rules))
        previous = dict(db.execute("SELECT key,value FROM state"))
        if previous.get("signature") == signature:
            # 范围未变：未完成的队列直接续接；已完成的索引不再把各盘根目录递归重走一遍，
            # 运行期间靠目录通知，离线期间的变化由空闲一段时间后的低速 mtime 校验补上。
            self._schedule_catchup(db, previous)
            return
        roots = [str(root) for root in self.custom_roots]
        rules = repr(self.exclude_rules)
        # 排除规则不变、只是根目录增减（如移动硬盘插拔）时，只清理被移除的根，
        # 保留其余磁盘的已有索引，避免每次插拔都从零重扫全盘。
        incremental = False
        old_roots = []
        if previous.get("rules") == rules and previous.get("roots"):
            try:
                old_roots = [str(path) for path in json.loads(previous["roots"])]
                incremental = True
            except (TypeError, ValueError):
                incremental = False
        norm = lambda path: os.path.normcase(os.path.abspath(path))
        with db:
            # 变更范围只清理索引，绝不修改源文件。
            if incremental:
                current = {norm(path) for path in roots}
                for old in old_roots:
                    if norm(old) not in current:
                        self._remove_tree(db, old)
                # 保留的根沿用已有索引与未完成的队列，只递归扫描新增的根。
                kept = {norm(path) for path in old_roots}
                fresh = [root for root in roots if norm(root) not in kept]
            else:
                db.execute("DELETE FROM pending_dirs")
                self._clear_all(db)
                # 整盘重建会产生大量新的全文段，也不再需要旧库补扫：一并清掉这两个标记。
                db.execute("DELETE FROM state WHERE key IN "
                           "('catchup_due','verify_cursor','fts_optimized','recursive_catchup')")
                # verified_at=0 标记“新版建立、尚未完整校验”：首扫中途退出时，续扫完成后只需扁平校验，
                # 不必像旧版库那样再递归补扫一遍（新版扫过的目录都有 mtime 记录，含不可读的哨兵）。
                db.execute("INSERT OR REPLACE INTO state VALUES('verified_at','0')")
                fresh = roots
            db.execute("INSERT OR REPLACE INTO state VALUES('signature',?)", (signature,))
            db.execute("INSERT OR REPLACE INTO state VALUES('roots',?)", (json.dumps(roots),))
            db.execute("INSERT OR REPLACE INTO state VALUES('rules',?)", (rules,))
            db.executemany("INSERT INTO pending_dirs VALUES(?,1) ON CONFLICT(path) DO UPDATE SET recursive=1",
                           [(root,) for root in fresh])
        if incremental:
            self._schedule_catchup(db, previous)
        else:
            self.count = 0
            self._building = True  # 整盘重建排空后即等同一次完整校验。

    def _schedule_catchup(self, db, previous):
        """安排离线变化校验：距上次完整校验越近越晚，但频繁重启也不会无限推迟。"""
        now = time.time()
        old = previous.get("catchup_due")
        if old == "now":
            due = now  # 迁移导入后立即校验，追平快照与通知之间的空档。
        else:
            try:
                verified = float(previous.get("verified_at") or 0)
            except ValueError:
                verified = 0.0
            due = now + max(CATCHUP_DELAY_S, CATCHUP_MIN_INTERVAL_S - max(0.0, now - verified))
            try:
                if old:
                    due = max(min(due, float(old)), now + CATCHUP_MIN_STARTUP_DELAY_S)
            except ValueError:
                pass
        self._catchup_due = due
        self._verify_cursor = previous.get("verify_cursor") or ""
        # 旧版建立的库没有 verified_at，且旧版读不了的目录没有 mtime 记录、扁平校验覆盖不到；
        # 首次到期时按旧方式递归补扫一遍，排空后记为完整校验，之后都走扁平校验。
        # 补扫已入队但中途退出时：续接剩余队列，不再从各盘根目录重走；排空后与续扫的首次建库一样，
        # 到期再做一次扁平校验补上停机期间的变化，完成后才写 verified_at。
        resumed = previous.get("recursive_catchup") == "1"
        self._recursive_catchup = "verified_at" not in previous and not resumed
        self._background_scan = resumed
        with db:
            db.execute("INSERT OR REPLACE INTO state VALUES('catchup_due',?)", (repr(due),))

    def _clear_all(self, db):
        removed = db.execute("DELETE FROM files").rowcount
        db.execute("DELETE FROM directory_state")
        self._dirty = self._dirty or removed > 0

    def _remove_tree(self, db, path):
        removed = db.execute("DELETE FROM files WHERE path=? OR path LIKE ? ESCAPE '\\'",
                             (path, _like(path.rstrip("\\/")) + _like(os.sep) + "%")).rowcount
        self.count -= removed
        self._dirty = self._dirty or removed > 0
        db.execute("DELETE FROM pending_dirs WHERE path=? OR path LIKE ? ESCAPE '\\'",
                   (path, _like(path.rstrip("\\/")) + _like(os.sep) + "%"))
        db.execute("DELETE FROM directory_state WHERE path=? OR path LIKE ? ESCAPE '\\'",
                   (path, _like(path.rstrip("\\/")) + _like(os.sep) + "%"))

    def _scan_directory(self, db, directory, recursive=True, commit=True):
        if self.stop_event.is_set():
            return
        children, directories, skipped = [], [], 0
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
            # 已有子项只在目录确有变化（或首次扫描）时读取；mtime 未变的目录不再读取文件行。
            # 按 SQLite NOCASE 规则建键，与 upsert 判断“是否同一行”的规则一致。
            known_entries = {_sql_nocase(path): (path, is_dir, search_text) for path, is_dir, search_text in
                             db.execute("SELECT path,is_dir,search_text FROM files WHERE parent=?", (directory,))}
            known_dirs = {key for key, (_, is_dir, _) in known_entries.items() if is_dir} if not recursive else set()
            seen = set()  # 本次枚举到、仍应留在索引中的子项
            with os.scandir(directory) as entries:
                for entry in entries:
                    if self.stop_event.is_set():
                        return  # 不把中途取消当成目录中的文件已删除。
                    while self._readers and not self.stop_event.is_set():
                        self.stop_event.wait(.02)
                    if not self.allowed(entry.path) or entry.is_symlink() or entry.is_junction():
                        continue
                    if not _encodable(entry.path):
                        # 名称含孤立代理等写不进 SQLite 的字符：只跳过这一项，不让整批回滚后反复重试。
                        skipped += 1
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    name = entry.name
                    full, initials = _keys(name)
                    text = f"{entry.path.casefold()}\n{full}\n{initials}"
                    key = _sql_nocase(entry.path)
                    seen.add(key)
                    # 名称、大小写、类型与检索文本都没变的子项不再写库：大目录里新增一个文件时，
                    # 不必把其余成千上万行连同索引页重写一遍。
                    if known_entries.get(key) != (entry.path, int(is_dir), text):
                        children.append((entry.path, directory, name, name.casefold(), full,
                                         initials, int(is_dir), text))
                    if is_dir and (recursive or key not in known_dirs):
                        directories.append((entry.path,))
        except FileNotFoundError:
            with (db if commit else nullcontext()):
                self._remove_tree(db, directory)
                db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
            return
        except NotADirectoryError:
            # 目录被同名文件替换：清掉旧子树，再让父目录重新登记这一项。
            with (db if commit else nullcontext()):
                self._remove_tree(db, directory)
                parent = os.path.dirname(directory)
                if parent != directory and self.allowed(parent):
                    db.execute("INSERT INTO pending_dirs VALUES(?,0) ON CONFLICT(path) DO NOTHING", (parent,))
            return
        except OSError:
            self.errors[directory] = "目录暂不可读"
            with (db if commit else nullcontext()):
                db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
                # 记一个不可能的 mtime，之后的校验会重试此目录（与原先每次递归补扫都重试一致）。
                db.execute("INSERT OR REPLACE INTO directory_state VALUES(?,-1)", (directory,))
            return
        with (db if commit else nullcontext()):
            # 只写入新增或确有变化的子项；未改变的名称和路径既不改写行也不写 FTS，补扫只更新目录清单。
            if children:
                generation = self._new_generation(db, directory)
                children = [child + (generation,) for child in children]
            self._upsert_children(db, children)
            added = 0
            for child in children:
                known = known_entries.get(_sql_nocase(child[0]))
                if known is None:
                    added += 1
                elif known[0] != child[0] or known[1] != child[6]:
                    self._dirty = True  # 仅大小写或类型变化也要让界面显示新名。
                    if known[1] and child[6]:
                        self._rename_case(db, known[0], child[0])
            self.count += added
            # 本次没有枚举到的旧子项（已删除、改名、变成链接或不再允许检索）才清理，不依赖 generation。
            removed = [(path, is_dir) for key, (path, is_dir, _) in known_entries.items() if key not in seen]
            for old_path, was_dir in removed:
                if was_dir:
                    self._remove_tree(db, old_path)
                else:
                    self.count -= self._delete_file(db, old_path)
            self._dirty = self._dirty or bool(added or removed)
            db.executemany("INSERT INTO pending_dirs VALUES(?,1) ON CONFLICT(path) DO UPDATE SET recursive=1", directories)
            db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
            db.execute("INSERT OR REPLACE INTO directory_state VALUES(?,?)", (directory, mtime_ns))
        self.errors.pop(directory, None)
        # 跳过的名称按目录记一条提示；目录重扫后不再含这类名称时撤销。
        if skipped:
            self.errors[(directory, "names")] = f"{skipped} 个名称含无法编码的字符，已跳过"
        else:
            self.errors.pop((directory, "names"), None)

    def _new_generation(self, db=None, directory=None):
        return uuid.uuid4().hex

    def _rename_case(self, db, old_path, new_path):
        """目录仅改大小写时同步子孙路径；旧库按完整路径存储子项，保持原行为。"""

    def _connect_reader(self):
        db = self._connect()
        db.execute("PRAGMA query_only=ON")
        return db

    def _acquire_reader(self):
        """复用当前线程的只读连接，省去每次查询的打开与缓存预热；重入时临时新建。
        只有已启动的索引才登记复用（stop 时统一关闭）；未启动的临时实例沿用“用完即关”。"""
        ident = threading.get_ident()
        with self._read_lock:
            slot = self._reader_dbs.get(ident)
            if slot and not slot[1]:
                slot[1] = True
                return slot[0]
        db = self._connect_reader()
        with self._read_lock:
            if ident not in self._reader_dbs and self.thread is not None and not self.stop_event.is_set():
                self._reader_dbs[ident] = [db, True]
        return db

    def _release_reader(self, db):
        db.set_progress_handler(None, 0)
        with self._read_lock:
            slot = self._reader_dbs.get(threading.get_ident())
            if slot and slot[0] is db:
                slot[1] = False
                return
        db.close()  # 临时连接，或停止时仍在使用、已被移出登记的连接。

    def _close_readers(self):
        with self._read_lock:
            slots, self._reader_dbs = self._reader_dbs, {}
        for db, busy in slots.values():
            if not busy:
                db.close()

    def _upsert_children(self, db, children):
        db.executemany("""INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET path=excluded.path,parent=excluded.parent,
            name=excluded.name,name_lower=excluded.name_lower,full_pinyin=excluded.full_pinyin,
            initials=excluded.initials,is_dir=excluded.is_dir,search_text=excluded.search_text,
            generation=excluded.generation""", children)

    def _delete_file(self, db, path):
        return db.execute("DELETE FROM files WHERE path=?", (path,)).rowcount

    def _query_source(self, names, long_terms, fragments=()):
        # fragments 为目录片段（已小写）；旧库保持原查询计划，v2 用 directory_terms 收窄。
        if not long_terms:
            return 'files f', [], []
        table = 'name_terms' if names else 'terms'
        # 索引文本按 casefold 存储（如 ß→ss）：MATCH 短语与 LIKE 校验一样先 casefold，避免漏掉候选。
        match = ' AND '.join('"' + term.casefold().replace('"', '""') + '"' for term in long_terms)
        return f'{table} JOIN files f ON f.rowid={table}.rowid', [table+' MATCH ?'], [match]

    def _run(self):
        # 降低此线程的调度优先级，避免批量索引抢占截图和鼠标交互。
        _lower_priority()
        self._maintenance_after = time.monotonic() + CATCHUP_MIN_STARTUP_DELAY_S
        prepared = False
        while not self.stop_event.is_set():
            db = None
            try:
                db = self._connect()
                # 取消也能打断大型目录的 SQLite 批量写入，回滚后保留待扫描目录。
                db.set_progress_handler(lambda: self.stop_event.is_set(), 2000)
                # 索引可重建；WAL 保证事务一致性，避免每个小目录都强制刷盘。
                db.execute("PRAGMA synchronous=NORMAL")
                if not prepared:
                    self._prepare(db)
                    prepared = True
                    self.indexing = True
                    self._notify(db, True)
                self._work(db)
                return
            except Exception as exc:
                if self.stop_event.is_set():
                    return
                self._count_failure(exc)
                # 例如 database is locked：退避后重连续做，线程不再因一次异常永久退出。
                delay = self._retry_delay
                self._retry_delay = min(INDEX_RETRY_MAX_S, delay * 2)
                log.exception("全盘索引失败；%.0f 秒后重试，已保存的结果仍可搜索", delay)
                self.errors["index"] = "索引中断"
                try:
                    self.status_callback(f"全盘索引中断；已保存的结果仍可搜索，{delay:.0f} 秒后自动重试。")
                except Exception:  # 界面回调出错不能打断退避重试。
                    log.exception("全盘索引状态回调异常")
                if self.stop_event.wait(delay):
                    return
            finally:
                if db is not None:
                    db.close()

    def _count_failure(self, exc):
        """记下出错时正在处理的目录；同一目录连续出错 POISON_RETRY_LIMIT 次，就在本次运行内隔离。"""
        path, self._current_path = self._current_path, None
        # 提交失败、库被锁、磁盘写满等环境问题不归咎于具体目录。
        if path is None or isinstance(exc, sqlite3.OperationalError):
            return
        count = self._failure[1] + 1 if self._failure[0] == path else 1
        self._failure = (path, count)
        if count >= POISON_RETRY_LIMIT:
            # 只记在内存：队列行在下一批扫描时移除，校验遇到时只推进游标；不写哨兵值，重启后会再试。
            self._quarantine.add(path)
            self._failure = (None, 0)
            self.errors[path] = "目录无法建立索引，已跳过"
            log.warning("目录连续 %d 次建立索引失败，本次运行内跳过：%s", count, path)

    def _work(self, db):
        while not self.stop_event.is_set():
            if self._readers:
                self.stop_event.wait(.02)
                continue
            self._take_unity_purges()
            with self._guard:
                changes, self._changes = self._changes, {}
            if changes:
                try:
                    with db:
                        db.executemany("INSERT INTO pending_dirs VALUES(?,?) ON CONFLICT(path) DO UPDATE SET recursive=max(recursive,excluded.recursive)",
                                       [(p, int(recursive)) for p, recursive in changes.items() if self.allowed(p)])
                except Exception:
                    # 写库失败（如被锁）时放回内存队列，退避重试后再写，避免丢失期间收到的通知。
                    with self._guard:
                        for path, recursive in changes.items():
                            self._changes[path] = self._changes.get(path, False) or recursive
                    raise
            rows = db.execute("SELECT path,recursive FROM pending_dirs ORDER BY rowid LIMIT 32").fetchall()
            if rows:
                self.indexing = True
                elapsed = self._scan_batch(db, rows)
                # 旧库递归补扫属于后台校验，按校验预算节流，避免长时间占满一个核。
                factor = VERIFY_THROTTLE_FACTOR if self._background_scan else SCAN_THROTTLE_FACTOR
            else:
                self._background_scan = False  # 补扫队列已排空，之后的通知队列恢复建库节奏。
                if self._building:
                    self._finish_full_scan(db)
                elapsed, factor = self._verify_due_step(db), VERIFY_THROTTLE_FACTOR
                if elapsed is None:
                    # 队列与到期校验都已完成；后台维护不算“建立中”。
                    if self.indexing:
                        self.indexing = False
                        self._notify(db, True)
                    elapsed = self._maintenance_step(db)
                    if elapsed is None:
                        self._idle_wait(db)
                        continue
            if self._retry_delay > 1 or "index" in self.errors:
                self._retry_delay = 1.0
                self.errors.pop("index", None)
                self._failure = (None, 0)  # 队列又能推进：之前出错的目录已恢复或已移出队列，重新计数。
            self._notify(db)
            # 按 CPU 预算节流：本批耗时 × 系数，随时响应停止。上限也乘以系数，
            # 否则单步超过 0.25 秒的校验只休息 1 秒，占用会远超约 20% 单核的目标。
            if self.stop_event.wait(min(SCAN_THROTTLE_MAX_S * factor, max(.010, elapsed * factor))):
                break

    def _scan_batch(self, db, rows):
        started = time.monotonic()
        count_before = self.count
        try:
            with db:
                for directory, recursive in rows:
                    if self.stop_event.is_set():
                        break
                    if directory in self._quarantine:  # 本次运行内已隔离：移出队列，不再扫描。
                        db.execute("DELETE FROM pending_dirs WHERE path=?", (directory,))
                        continue
                    # 同批前面的目录可能已把它连同子树移出队列（例如中间一级变成了链接）：
                    # 跳过，避免穿过链接把目标目录再索引一遍。
                    if not db.execute("SELECT 1 FROM pending_dirs WHERE path=?", (directory,)).fetchone():
                        continue
                    self._current_path = directory
                    self._scan_directory(db, directory, bool(recursive), commit=False)
                    self._current_path = None
                    # 到时间预算或有查询在等时先提交，让出数据库与 CPU。
                    if self._readers or time.monotonic() - started > BATCH_BUDGET_S:
                        break
        except Exception:
            self.count = count_before  # SQL 回滚时同步回滚内存统计。
            raise
        return time.monotonic() - started

    def _idle_wait(self, db):
        timeout = 30.0
        if self._catchup_due is not None:
            timeout = min(timeout, self._catchup_due - time.time())
        with self._guard:
            dues = [due for _, due in self._dirty_roots.values()]
        if dues:
            timeout = min(timeout, min(dues) - time.monotonic())
        if self._maintenance_pending():
            timeout = min(timeout, self._maintenance_after - time.monotonic())
        if self._dirty:  # 最后一批变化还没通知：等到满足最短间隔时醒来补发。
            timeout = min(timeout, self._last_change + CHANGE_NOTIFY_INTERVAL_S - time.monotonic())
        self._wake.wait(max(.05, timeout))
        self._wake.clear()
        notify = self._dirty
        if self.watcher:
            # 通知句柄失效时明确提示，避免把停止更新当作完整索引；重建成功后撤销提示。
            current = dict(self.watcher.errors)
            stale = self._watch_error_keys - current.keys()
            for key in stale:
                self.errors.pop(key, None)
            if current or stale:
                self.errors.update(current)
                self._watch_error_keys = set(current)
                notify = True
        if notify:
            self._notify(db)

    def _finish_full_scan(self, db):
        """整盘重建排空：等同一次完整校验，记录完成时间，下次启动据此推迟校验。"""
        with db:
            db.execute("INSERT OR REPLACE INTO state VALUES('verified_at',?)", (repr(time.time()),))
            db.execute("DELETE FROM state WHERE key IN ('catchup_due','verify_cursor','recursive_catchup')")
        self._building = False  # 写入成功后再清标记，写库失败重试时仍会补记。
        self._catchup_due, self._verify_cursor = None, ""
        self._gc_cursor = 0

    def _verify_due_step(self, db):
        """执行一批到期的校验（脏根优先，其次离线变化校验）；没有到期任务时返回 None。"""
        if self._root_verify is None:
            now = time.monotonic()
            with self._guard:
                due = sorted((when, key) for key, (_, when) in self._dirty_roots.items() if when <= now)
                if due:
                    self._root_verify = [self._dirty_roots.pop(due[0][1])[0], ""]
        if self._root_verify is not None:
            return self._verify_root_step(db)
        if self._catchup_due is None or time.time() < self._catchup_due:
            return None
        started = time.monotonic()
        if self._recursive_catchup:
            with db:
                db.executemany("INSERT INTO pending_dirs VALUES(?,1) ON CONFLICT(path) DO UPDATE SET recursive=1",
                               [(str(root),) for root in self.custom_roots])
                # 与入队同一事务记下“补扫进行中”：中途退出后续接队列，不再从各盘根目录重走。
                db.execute("INSERT OR REPLACE INTO state VALUES('recursive_catchup','1')")
            # 入队成功后再切换状态；队列排空后由 _finish_full_scan 写 verified_at、清到期时间。
            self._recursive_catchup = False
            self._building = self._background_scan = True
            return time.monotonic() - started
        rows = db.execute("SELECT path,mtime_ns FROM directory_state WHERE path>? ORDER BY path LIMIT ?",
                          (self._verify_cursor, VERIFY_BATCH_ROWS)).fetchall()
        self._verify_cursor, finished = self._verify_rows(db, rows, self._verify_cursor, started)
        with db:
            if finished:
                db.execute("INSERT OR REPLACE INTO state VALUES('verified_at',?)", (repr(time.time()),))
                db.execute("DELETE FROM state WHERE key IN ('catchup_due','verify_cursor','recursive_catchup')")
            else:
                db.execute("INSERT OR REPLACE INTO state VALUES('verify_cursor',?)", (self._verify_cursor,))
        if finished:
            self._catchup_due, self._verify_cursor = None, ""
            self._gc_cursor = 0  # 校验结束后顺带回收无引用的目录记录。
        return time.monotonic() - started

    def _verify_root_step(self, db):
        """只校验一个脏根：先根目录本身，再按路径区间逐批校验其子孙目录。"""
        started = time.monotonic()
        root, cursor = self._root_verify
        if not cursor:
            row = db.execute("SELECT path,mtime_ns FROM directory_state WHERE path=?", (root,)).fetchone()
            if row is None:
                # 根目录从未扫描成功：交给队列递归建立。
                with db:
                    db.execute("INSERT INTO pending_dirs VALUES(?,1) ON CONFLICT(path) DO UPDATE SET recursive=1", (root,))
                self._root_verify = None
                return time.monotonic() - started
            if not self._verify_rows(db, [row], "", started)[0]:
                return time.monotonic() - started  # 被查询打断，根目录下次重新校验。
            cursor = root
        prefix = root.rstrip("\\/") + os.sep
        upper = prefix[:-1] + chr(ord(os.sep) + 1)
        rows = db.execute("SELECT path,mtime_ns FROM directory_state WHERE path>? AND path>=? AND path<? "
                          "ORDER BY path LIMIT ?", (cursor, prefix, upper, VERIFY_BATCH_ROWS)).fetchall()
        cursor, finished = self._verify_rows(db, rows, cursor, started)
        if finished:
            self._root_verify = None
        else:
            self._root_verify[1] = cursor
        return time.monotonic() - started

    def _verify_rows(self, db, rows, cursor, started):
        """逐个 stat 目录；只有 mtime 变化、消失、变成链接或不再允许的目录才非递归重扫。"""
        count_before = self.count
        try:
            with db:
                for path, mtime_ns in rows:
                    if self.stop_event.is_set() or self._readers:
                        return cursor, False
                    if path not in self._quarantine:  # 已隔离的目录只推进游标。
                        self._current_path = path
                        # 同批前面的目录重扫时可能已连同子树清掉了它的记录（例如中间一级变成了链接）：
                        # 这时 stat 会穿过链接，只推进游标，避免把链接目标再索引一遍。
                        if self._directory_changed(path, mtime_ns) and db.execute(
                                "SELECT 1 FROM directory_state WHERE path=?", (path,)).fetchone():
                            self._scan_directory(db, path, recursive=False, commit=False)
                        self._current_path = None
                    cursor = path
                    if time.monotonic() - started > BATCH_BUDGET_S:
                        return cursor, False
        except Exception:
            self.count = count_before
            raise
        return cursor, len(rows) < VERIFY_BATCH_ROWS

    def _directory_changed(self, path, mtime_ns):
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            return True  # 消失或不可读：交给 _scan_directory 统一清理或记录。
        return (st.st_mtime_ns != mtime_ns or not stat.S_ISDIR(st.st_mode)
                or getattr(st, "st_reparse_tag", 0) in _LINK_TAGS or not self.allowed(path))

    def _maintenance_pending(self):
        return self._gc_cursor is not None or self._fts_merge is None or bool(self._fts_merge)

    def _maintenance_step(self, db):
        """空闲时的低速维护：回收无引用目录、分步合并全文索引；可随时中断。"""
        if not self._maintenance_pending() or time.monotonic() < self._maintenance_after:
            return None
        if self._gc_cursor is not None:
            return self._gc_step(db)
        if self._fts_merge is None:
            done = not self._fts_tables or db.execute(
                "SELECT 1 FROM state WHERE key='fts_optimized' AND value='1'").fetchone()
            self._fts_merge = [] if done else [[table, False] for table in self._fts_tables]
            return 0.0
        started = time.monotonic()
        table, begun = self._fts_merge[0]
        before = db.total_changes
        with db:
            # 首次用负数把各层段视为同层并开始合并，之后用正数续做，避免新段导致重新开始。
            db.execute(f"INSERT INTO {table}({table},rank) VALUES('merge',?)",
                       (FTS_MERGE_PAGES if begun else -FTS_MERGE_PAGES,))
        self._fts_merge[0][1] = True
        if db.total_changes - before < 2:
            self._fts_merge.pop(0)
            if not self._fts_merge:
                with db:
                    db.execute("INSERT OR REPLACE INTO state VALUES('fts_optimized','1')")
        return time.monotonic() - started

    _fts_tables = ()  # 旧库保持原样；v2 在导入后需要合并的全文索引表。

    def _gc_step(self, db):
        self._gc_cursor = None  # 旧库按完整路径存储，没有可回收的目录表。
        return 0.0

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
        fragments = [fragment.casefold() for fragment in parsed.path_fragments]
        for fragment in fragments:
            where.append("f.parent LIKE ? ESCAPE '\\'")
            values.append("%" + _like(fragment) + "%")
        db = self._acquire_reader()
        deadline = time.monotonic() + 1.5
        interrupted = lambda: self.stop_event.is_set() or (cancel and cancel.is_set()) or time.monotonic() > deadline
        metadata = {}
        metadata_filtered = bool(parsed.size_ranges or parsed.date_ranges)
        def rows_for(names, row_limit):
            clauses, parameters = list(where), list(values)
            source, index_clauses, index_parameters = self._query_source(names, long_terms, fragments)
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
            # 设置中断回调也放进 try：连接出错时同样归还读连接，避免它一直标记为“使用中”。
            db.set_progress_handler(interrupted, 2000)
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
            self._release_reader(db)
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
