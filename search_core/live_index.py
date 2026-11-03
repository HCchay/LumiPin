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

from .engine import index_connection, IndexEntry, is_utf8_encodable, PinyinFuzzyMatcher

log = logging.getLogger(__name__)

WATCH_RETRY_MAX_S = 60  # 监听句柄出错后重建的退避上限（秒），从 1 秒起逐次翻倍
SYNC_RETRY_MAX_S = 60  # 增量同步失败后的退避上限（秒），从 1 秒起逐次翻倍
SYNC_RETRY_LIMIT = 5  # 同一路径连续失败的次数上限；达到后本次运行内不再重试，保留其原有条目
_RETRY_DUE = object()  # 消费线程等待超时的标记：没有新通知，但有到期的重试


def _under(key, base):
    """key 等于 base 或位于其子树内；两者均为 normcase 后的绝对路径。"""
    return key == base or key.startswith(base.rstrip("\\") + "\\")


def _kept(key, kept):
    """key 是否落在扫描时无法读取、需保留原有条目的范围内（whole 为真时含目录本身）。"""
    return any((whole and key == base) or key.startswith(base.rstrip("\\") + "\\")
               for base, (_, whole) in kept.items())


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
        # 增量同步的退避状态，只由消费线程读写；键为 normcase 后的绝对路径。
        self._failures = {}  # 连续失败次数
        self._retry_due = {}  # 待重试：键 -> (原路径, 到期时刻)
        self._given_up = set()  # 达到上限、本次运行内不再重试的路径
        self._deferred = set()  # 写库失败（如 SQLite 被锁）后整批延后的路径
        self._deferred_due = 0.0
        self._env_failures = 0  # 写库连续失败次数，只决定整批退避间隔，不计入单路径上限
        self._skipped_dirs = set()  # 已记过“跳过无法编码名称”日志的目录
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

    def overflow(self, root):
        """通知缓冲区溢出或监听重建后调用：默认按根目录补扫；全盘索引改为标脏后延迟校验。"""
        self.pending.put(root)

    def _watch(self, root):
        # 句柄出错时按 1→2→4…→60 秒退避重建并记日志，不再让监听线程悄悄退出。
        # 同一错误只在首次出现和首次退避到上限时记 warning，其余降为 debug，避免日志刷屏。
        delay, catch_up, last_error, capped = 1.0, [None], None, False
        while not self.stop_event.is_set():
            try:
                received = self._watch_once(root, catch_up)
            except Exception:  # 回调等意外异常：句柄已在 finally 中关闭，记下后照常退避重建。
                received = False
                if last_error != "目录监听异常":
                    log.exception("目录监听异常：%s", root)
                self.errors[root] = "目录监听异常"
            if self.stop_event.is_set():
                break
            if received:  # 这一轮曾正常收到通知，下次从短间隔重试，日志也重新计数。
                delay, last_error, capped = 1.0, None, False
            error = self.errors.get(root, "")
            if error != last_error or (delay >= WATCH_RETRY_MAX_S and not capped):
                last_error, capped = error, delay >= WATCH_RETRY_MAX_S
                log.warning("目录监听中断，%.0f 秒后重建：%s（%s）", delay, root, error)
            else:
                log.debug("目录监听中断，%.0f 秒后重建：%s（%s）", delay, root, error)
            if self.stop_event.wait(delay):
                break
            delay = min(WATCH_RETRY_MAX_S, delay * 2)

    def _watch_once(self, root, catch_up):
        """打开句柄并持续读取通知，直到出错或停止；返回这一轮是否正常读到过通知。

        catch_up[0] 记录尚未补扫的监听空档："open" 在下次成功打开时补扫；"read" 推迟到下次正常读到通知时补扫，
        这样打开后读取总是立即失败时，不会每次重建都补扫一遍。
        """
        # 同步目录句柄；共享读写删除，允许 Explorer 正常重命名目录。
        h = self.k32.CreateFileW(root, 1, 7, None, 3, 0x02000000, None)
        if h == ctypes.c_void_p(-1).value:
            self.errors[root] = str(ctypes.WinError(ctypes.get_last_error()))
            catch_up[0] = "open"
            return False
        with self.guard:
            if self.stop_event.is_set():  # stop() 已取消过现有句柄，新句柄直接关闭。
                self.k32.CloseHandle(h)
                return False
            self.handles.append(h)
        buf = ctypes.create_string_buffer(65536)
        received = False
        try:
            # 重建成功：撤销错误提示；中断期间可能漏掉通知，按溢出处理。先清标记，补扫抛错也不会重复补扫。
            self.errors.pop(root, None)
            if catch_up[0] == "open":
                catch_up[0] = None
                log.info("目录监听已重建，补扫一次：%s", root)
                self.overflow(root)
            while not self.stop_event.is_set():
                count = wintypes.DWORD()
                ok = self.k32.ReadDirectoryChangesW(h, buf, len(buf), True, self.notify_filter,
                    ctypes.byref(count), None, None)
                if self.stop_event.is_set():
                    break
                if not ok:
                    self.errors[root] = str(ctypes.WinError(ctypes.get_last_error()))
                    break
                received = True
                if catch_up[0] == "read":  # 之前打开后读取立即失败过，读取恢复正常后补扫一次空档。
                    catch_up[0] = None
                    if count.value:
                        self.overflow(root)
                if not count.value:  # 缓冲区溢出：可能漏掉了变更，交给 overflow 处理。
                    self.overflow(root)
                    continue
                offset = 0
                while offset + 12 <= count.value:
                    next_offset, action, length = struct.unpack_from("III", buf, offset)
                    # 名称含孤立代理时以占位符替换，不让解码异常结束监听线程。
                    name = buf.raw[offset + 12:offset + 12 + length].decode("utf-16-le", "replace")
                    path = os.path.join(root, name)
                    if not self.engine.is_internal_notification(path, action):
                        self.pending.put(path)
                    if not next_offset:
                        break
                    offset += next_offset
        finally:
            # 正常监听过的轮次结束后，下次打开即补扫；打开后读取立即失败的轮次推迟到读取恢复时再补扫。
            if received:
                catch_up[0] = "open"
            elif catch_up[0] is None:
                catch_up[0] = "read"
            with self.guard:
                self.handles.remove(h)
                self.k32.CloseHandle(h)
        return received

    def _consume(self):
        # 失败路径单独按 1→2→4…秒退避重试，不再每秒把整批放回队列；同一路径连续失败 SYNC_RETRY_LIMIT 次后
        # 本次运行内放弃，索引中保留其原有条目。写库失败（SQLite 被锁等）整批延后，同样逐次翻倍到 60 秒。
        while not self.stop_event.is_set():
            try:
                first = self.pending.get(timeout=self._next_retry_wait())
            except queue.Empty:
                first = _RETRY_DUE
            if first is None or self.stop_event.is_set():
                break
            paths = set()
            if first is not _RETRY_DUE:
                paths.add(first)
                if self.stop_event.wait(.15):
                    break
                while True:
                    try:
                        path = self.pending.get_nowait()
                        if path is not None:
                            paths.add(path)
                    except queue.Empty:
                        break
            paths.update(self._take_due_retries())
            if self._deferred:  # 写库退避期间新到的路径并入延后批次，到期后一起写入。
                self._deferred.update(paths)
                if time.monotonic() < self._deferred_due:
                    continue
                paths, self._deferred = self._deferred, set()
            if paths:
                self._sync_batch(paths)

    def _next_retry_wait(self):
        """距最近一次到期重试的秒数；没有待重试时返回 None，一直等到新通知。"""
        due = [at for _, at in self._retry_due.values()]
        if self._deferred:
            due.append(self._deferred_due)
        return max(0.0, min(due) - time.monotonic()) if due else None

    def _take_due_retries(self):
        now = time.monotonic()
        keys = [key for key, (_, at) in self._retry_due.items() if at <= now]
        return {self._retry_due.pop(key)[0] for key in keys}

    @staticmethod
    def _retry_key(path):
        return os.path.normcase(os.path.abspath(path))

    def _sync_batch(self, paths):
        """同步一批路径并更新退避状态。"""
        try:
            failed = self.sync_paths(paths) or {}  # 全盘索引的子类只入队，返回 None
        except sqlite3.Error as exc:
            self._defer_batch(paths, exc)
            return
        except Exception as exc:
            if len(paths) == 1:
                failed = {next(iter(paths)): exc}
            else:
                # 意外异常：拆成单路径逐个同步，不让一个坏路径挡住同批其他路径。
                log.debug("增量索引整批失败，拆成单路径重试：%r", exc)
                rest = sorted(paths)
                while rest and not self.stop_event.is_set():
                    self._sync_batch({rest.pop()})
                    if self._deferred:  # 拆分途中写库失败：剩余路径一并延后，不再逐个等锁。
                        self._deferred.update(rest)
                        break
                return
        if self._env_failures:
            log.info("增量索引写入已恢复")
            self._env_failures = 0
        self._record_results(paths, failed)

    def _defer_batch(self, paths, exc):
        # 写库失败属于环境问题（如 SQLite 被锁），与具体路径无关：整批延后重试，不计入单路径上限。
        # 只在首次失败和首次退避到上限时记 warning，其余降为 debug。
        n = self._env_failures = self._env_failures + 1
        delay = min(SYNC_RETRY_MAX_S, 2 ** min(n - 1, 16))
        previous = min(SYNC_RETRY_MAX_S, 2 ** min(n - 2, 16)) if n > 1 else 0
        self._deferred.update(paths)
        self._deferred_due = time.monotonic() + delay
        level = logging.WARNING if n == 1 or delay == SYNC_RETRY_MAX_S > previous else logging.DEBUG
        log.log(level, "增量索引写入失败，%d 秒后整批重试（%d 个路径）：%r", delay, len(self._deferred), exc)

    def _record_results(self, paths, failed):
        """按同步结果更新单路径退避状态；位于失败路径之下的原始路径随失败路径一起重试，状态不变。"""
        if not failed and not self._failures:
            return  # 没有任何失败记录时无需逐个清理（全盘监听的常见情况）
        failed = {self._retry_key(p): (p, exc) for p, exc in failed.items()}
        for path in paths:
            key = self._retry_key(path)
            if not any(_under(key, k) for k in failed):
                self._failures.pop(key, None)
                self._retry_due.pop(key, None)
                self._given_up.discard(key)
        for key, (path, exc) in failed.items():
            if key in self._given_up:  # 已停止重试；新通知触发的这次同步仍失败，只记 debug。
                log.debug("增量索引仍无法读取，保留原有条目：%r（%r）", path, exc)
                continue
            n = self._failures[key] = self._failures.get(key, 0) + 1
            if n >= SYNC_RETRY_LIMIT:
                self._given_up.add(key)
                self._retry_due.pop(key, None)
                log.warning("增量索引连续 %d 次无法读取，本次运行内不再重试，保留原有条目：%r（%r）", n, path, exc)
                continue
            delay = min(SYNC_RETRY_MAX_S, 2 ** (n - 1))
            self._retry_due[key] = (path, time.monotonic() + delay)
            if n == 1:  # 意外异常（非 OSError）首次记下调用栈，便于排查。
                log.warning("增量索引无法读取，%d 秒后重试，期间保留原有条目：%r（%r）", delay, path, exc,
                            exc_info=None if isinstance(exc, OSError) else exc)
            else:
                log.debug("增量索引无法读取，%d 秒后重试（第 %d 次）：%r（%r）", delay, n, path, exc)

    def _allowed(self, path):
        return self.engine.is_indexable_path(path)

    def _drop_unencodable(self, paths, folder=None):
        """去掉无法用 UTF-8 编码的路径（含孤立代理，SQLite 无法写入），每个目录只记一次日志。"""
        bad = [p for p in paths if not is_utf8_encodable(p)]
        if not bad:
            return paths
        folder = folder or os.path.dirname(bad[0])
        if os.path.normcase(folder) not in self._skipped_dirs:
            self._skipped_dirs.add(os.path.normcase(folder))
            log.warning("增量索引跳过 %d 个无法用 UTF-8 编码的名称：%r，示例：%r",
                        len(bad), folder, os.path.basename(bad[0]))
        return [p for p in paths if is_utf8_encodable(p)]

    def _scan_tree(self, root, fresh, kept):
        """扫描 root 子树写入 fresh。root 本身无法读取时抛出；子孙路径无法读取时记入 kept，保留其原有条目。"""
        roots = {os.path.normcase(os.path.abspath(r)) for r in self.engine.custom_roots}
        stack = [root]
        while stack and not self.stop_event.is_set():
            path = stack.pop()
            if not self._allowed(path):
                continue
            key = os.path.normcase(path)
            try:
                st = os.stat(path, follow_symlinks=False)
                is_dir = os.path.isdir(path)
                children = []
                if is_dir:
                    try:
                        with os.scandir(path) as entries:
                            children = [e.path for e in entries if not e.is_symlink()]
                    except OSError as exc:
                        if path == root or isinstance(exc, FileNotFoundError):
                            raise
                        # 不把暂时无法访问误当成删除：目录本身照常更新，其下保留原有条目
                        # （如 Documents 下拒绝列出内容的 My Music 等联接点）。
                        kept[key] = (exc, False)
                        log.debug("目录无法读取，保留其下原有条目：%r（%r）", path, exc)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if path == root:
                    raise
                kept[key] = (exc, True)  # 连属性都读不到：连同自身一起保留原有条目。
                log.debug("路径无法读取，保留原有条目：%r（%r）", path, exc)
                continue
            stack.extend(self._drop_unencodable(children, path))
            # 根目录本身不作为搜索结果。
            if key in roots:
                continue
            ext = Path(path).suffix.lower()
            name = Path(path).stem if ext in (".lnk", ".appref-ms") else Path(path).name
            full, initials, _ = PinyinFuzzyMatcher.extract_pinyin_keys(name)
            fresh[key] = IndexEntry(name, name.lower(), full, initials, path,
                str(Path(path).parent), is_dir, not is_dir and
                (ext in self.engine.APP_EXTENSIONS or "start menu" in path.lower()), st.st_mtime,
                0 if is_dir else st.st_size)

    def sync_paths(self, paths):
        """更新变更路径；目录重命名时同时移除旧子树、补入新子树。

        各顶层路径分别扫描：顶层路径本身无法读取时只跳过它、保留其原有条目，其余照常提交；子孙目录无法读取时
        保留其下原有条目，不挡住整棵树。返回 {无法读取的路径: 异常}，供退避重试；写库异常照常抛出。
        """
        # 保留实际文件名大小写；规范化路径仅用于身份比较。
        normalized = sorted({os.path.abspath(p) for p in paths
                             if not self.engine.is_internal_path(p)}, key=len)
        normalized = self._drop_unencodable(normalized)
        if not normalized:
            return {}
        top = []
        for p in normalized:
            if not any(os.path.normcase(p) == os.path.normcase(q) or
                       os.path.normcase(p).startswith(os.path.normcase(q).rstrip("\\") + "\\") for q in top):
                top.append(p)
        fresh, kept, failed, done = {}, {}, {}, []
        for root in top:
            part = {}
            try:
                self._scan_tree(root, part, kept)
            except Exception as exc:  # 顶层路径本身无法读取：本次不动它的原有条目，交给退避重试。
                failed[root] = exc
                continue
            fresh.update(part)
            done.append(os.path.normcase(root))
        # 取消后不可把部分扫描结果提交为完整子树。
        if self.stop_event.is_set():
            return {}
        # 本身收到通知、却位于无法读取目录内的路径，同样交给退避重试。
        for p in normalized:
            hit = [exc for base, (exc, _) in kept.items() if _under(os.path.normcase(p), base)]
            if hit and p not in failed:
                failed[p] = hit[0]
        if not done:
            return failed
        top = done
        with self.engine._mutation_lock, self.engine._lock:
            if self.stop_event.is_set():
                return {}
            old = {os.path.normcase(e.path): e for e in self.engine._entries}
            affected = [key for key in old if any(key == p or key.startswith(p.rstrip("\\") + "\\") for p in top)]
            # 无法读取的目录保留原有条目：既不删除，也不让出新条目的名额。
            affected = [key for key in affected if not _kept(key, kept)]
            space = max(0, self.engine.max_indexed_items - (len(old)-len(affected)))
            fresh = dict(list(fresh.items())[:space])
            removed = [key for key in affected if key not in fresh]
            changed = {key: value for key, value in fresh.items() if old.get(key) != value}
            if not removed and not changed:
                return failed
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
        return failed
