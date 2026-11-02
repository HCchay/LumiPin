"""目录变更通知与索引同步；不依赖第三方包。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import queue
import sqlite3
import struct
import threading
import time

from .engine import index_connection, IndexEntry, PinyinFuzzyMatcher

log = logging.getLogger(__name__)


class LiveIndex:
    """每个根目录一个 ReadDirectoryChangesW，串行合并写入 SQLite。"""

    notify_filter = 0x1F

    def __init__(self, engine, changed=None, notification_failed=None):
        self.engine = engine
        self.changed = changed
        self.notification_failed = notification_failed
        self.stop_event = threading.Event()
        self.pending = queue.Queue()
        self.handles = []
        self.threads = []
        self.guard = threading.Lock()
        self.revision = 0
        self.errors = {}
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.k32.CreateFileW.restype = wintypes.HANDLE
        self.k32.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p, ctypes.c_void_p]
        self.k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        self.k32.CloseHandle.argtypes = [wintypes.HANDLE]

    def start(self):
        roots = sorted({os.path.abspath(p) for p in self.engine.custom_roots}, key=len)
        active = []
        for root in roots:
            if any(root == p or root.startswith(p.rstrip("\\") + "\\") for p in active):
                continue
            if not os.path.isdir(root):
                self.errors[root] = "目录不存在"
                continue
            active.append(root)
            t = threading.Thread(target=self._watch, args=(root,), daemon=True, name="LumiPinDirectoryWatch")
            self.threads.append(t)
            t.start()
        t = threading.Thread(target=self._consume, daemon=True, name="LumiPinDeltaWriter")
        self.threads.append(t)
        t.start()

    def stop(self):
        self.stop_event.set()
        self.pending.put(None)  # 唤醒阻塞消费者；空闲期间不再每 200ms 轮询队列。
        with self.guard:
            for h in self.handles:
                self.k32.CancelIoEx(h, None)
        for t in self.threads:
            t.join(timeout=1)

    def _watch(self, root):
        # 同步目录句柄；共享读写删除，允许 Explorer 正常重命名目录。
        h = self.k32.CreateFileW(root, 1, 7, None, 3, 0x02000000, None)
        if h == ctypes.c_void_p(-1).value:
            self.errors[root] = str(ctypes.WinError(ctypes.get_last_error()))
            return
        with self.guard:
            self.handles.append(h)
        buf = ctypes.create_string_buffer(65536)
        try:
            while not self.stop_event.is_set():
                count = wintypes.DWORD()
                ok = self.k32.ReadDirectoryChangesW(h, buf, len(buf), True, self.notify_filter,
                    ctypes.byref(count), None, None)
                if self.stop_event.is_set():
                    break
                if not ok:
                    self.errors[root] = str(ctypes.WinError(ctypes.get_last_error()))
                    self.pending.put(root)
                    break
                if not count.value:  # 缓冲区溢出后按根目录补扫，避免漏掉变更。
                    self.pending.put(root)
                    continue
                offset = 0
                while offset + 12 <= count.value:
                    next_offset, action, length = struct.unpack_from("III", buf, offset)
                    name = buf.raw[offset + 12:offset + 12 + length].decode("utf-16-le")
                    path = os.path.join(root, name)
                    if not self.engine.is_internal_notification(path, action):
                        self.pending.put(path)
                    if not next_offset:
                        break
                    offset += next_offset
        finally:
            with self.guard:
                self.handles.remove(h)
                self.k32.CloseHandle(h)

    def _consume(self):
        while not self.stop_event.is_set():
            first = self.pending.get()
            if first is None or self.stop_event.is_set():
                break
            paths = {first}
            if self.stop_event.wait(.15):
                break
            while True:
                try:
                    path = self.pending.get_nowait()
                    if path is not None:
                        paths.add(path)
                except queue.Empty:
                    break
            try:
                self.sync_paths(paths)
            except Exception:
                log.exception("增量索引失败，将重试")
                if not self.stop_event.wait(1):
                    for path in paths:
                        self.pending.put(path)

    def _allowed(self, path):
        return self.engine.is_indexable_path(path)

    def sync_paths(self, paths):
        """更新变更路径；目录重命名时同时移除旧子树、补入新子树。"""
        # 保留实际文件名大小写；规范化路径仅用于身份比较。
        normalized = sorted({os.path.abspath(p) for p in paths
                             if not self.engine.is_internal_path(p)}, key=len)
        if not normalized:
            return
        top = []
        for p in normalized:
            if not any(os.path.normcase(p) == os.path.normcase(q) or
                       os.path.normcase(p).startswith(os.path.normcase(q).rstrip("\\") + "\\") for q in top):
                top.append(p)
        fresh = {}
        stack = list(top)
        while stack and not self.stop_event.is_set():
            path = stack.pop()
            if not self._allowed(path):
                continue
            try:
                st = os.stat(path, follow_symlinks=False)
                is_dir = os.path.isdir(path)
                if is_dir:
                    with os.scandir(path) as entries:
                        stack.extend(e.path for e in entries if not e.is_symlink())
                # 根目录本身不作为搜索结果。
                if any(os.path.normcase(os.path.abspath(r)) == os.path.normcase(path) for r in self.engine.custom_roots):
                    continue
                ext = Path(path).suffix.lower()
                name = Path(path).stem if ext in (".lnk", ".appref-ms") else Path(path).name
                full, initials, _ = PinyinFuzzyMatcher.extract_pinyin_keys(name)
                fresh[os.path.normcase(path)] = IndexEntry(name, name.lower(), full, initials, path,
                    str(Path(path).parent), is_dir, not is_dir and
                    (ext in self.engine.APP_EXTENSIONS or "start menu" in path.lower()), st.st_mtime,
                    0 if is_dir else st.st_size)
            except FileNotFoundError:
                continue
            except PermissionError:
                # 不把暂时无法访问误当成删除。
                raise
        # 取消后不可把部分扫描结果提交为完整子树。
        if self.stop_event.is_set():
            return
        top = [os.path.normcase(p) for p in top]
        with self.engine._mutation_lock, self.engine._lock:
            if self.stop_event.is_set():
                return
            old = {os.path.normcase(e.path): e for e in self.engine._entries}
            affected = [key for key in old if any(key == p or key.startswith(p.rstrip("\\") + "\\") for p in top)]
            space = max(0, self.engine.max_indexed_items - (len(old)-len(affected)))
            fresh = dict(list(fresh.items())[:space])
            removed = [key for key in affected if key not in fresh]
            changed = {key: value for key, value in fresh.items() if old.get(key) != value}
            if not removed and not changed:
                return
            with index_connection(self.engine.db_path, timeout=15) as db:
                db.executemany("DELETE FROM file_index WHERE path = ? COLLATE NOCASE", [(p,) for p in removed])
                db.executemany("INSERT OR REPLACE INTO file_index (name,name_lower,full_pinyin,initials,path,parent_dir,is_dir,is_app,mtime,size) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    [(e.name,e.name_lower,e.full_pinyin,e.initials,e.path,e.parent_dir,int(e.is_dir),int(e.is_app),e.mtime,e.size) for e in changed.values()])
            for key in removed:
                del old[key]
            old.update(changed)
            self.engine._entries = list(old.values())
            self.engine._last_index_count = len(old)
            self.revision += 1
        # SQLite 提交和内存快照都完成后，在索引锁外通知消费者。
        if self.changed and not self.stop_event.is_set():
            try:
                self.changed()
            except Exception:
                log.exception('增量索引已提交，但更新通知失败')
                if self.notification_failed:
                    try:
                        self.notification_failed()
                    except Exception:
                        log.exception('无法启用索引通知回退')
