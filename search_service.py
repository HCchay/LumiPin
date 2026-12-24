"""检索服务、首次数据迁移与后台任务；不创建窗口或注册快捷键。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading

from PyQt5.QtCore import QObject, pyqtSignal
from search_core.engine import FileSearchEngine, ResultCategory, SearchResultItem
from search_core.live_index import LiveIndex
from search_core.index_migration import MigratingGlobalIndex as GlobalFileIndex
from search_core.interop import FileAppPluginHost
from legacy_import import search_source

TOOL_ACTIONS = (
    ("actions", "快捷动作台", "鼠标附近的快捷动作 · actions dongzuo"),
    ("capture", "截图", "框选屏幕 · capture screenshot jietu"),
    ("pin", "剪贴板贴图", "将剪贴板图片贴到屏幕 · paste pin tietu"),
    ("ocr", "截图识字", "框选屏幕并识别文字 · OCR shizi"),
    ("restore", "恢复最近截图", "将最近截图重新贴到屏幕 · restore huifu"),
    ("history", "搜索截图历史", "按名称、日期或已识别文字查找 · history lishi"),
    ("video-compress", "压缩视频", "视频压缩 · 画质或体积上限 · 支持多选 · shipin yasuo compress mp4"),
    ("video-merge", "视频拼接", "多段视频首尾无缝拼接 · 左右上下同屏对比 · shipin pinjie hebing hecheng concat merge"),
    ("spine-bake", "Spine 烘焙 / 精简", "物理骨骼烘焙 · 3.8 关键帧精简 · spine bake hongbei jingjian keyframe skel json"),
    ("settings", "打开设置", "快捷键、外观与搜索联动 · settings shezhi"),
)

DEFAULT_SEARCH = {
    "roots": None, "exclude_rules": [], "web_search": {},
    "double_ctrl": True, "hotkey": "Ctrl+Alt+Space",
    "explorer_menu": True, "dialog_follow": True,
}


def literal_path(query: str) -> str | None:
    """识别可直接检查的完整路径，兼容资源管理器复制时附带的引号。"""
    text = query.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    path = Path(text)
    if not path.is_absolute() or "\0" in text:
        return None
    if os.name == "nt":
        _, tail = os.path.splitdrive(text)
        # 保留带 ext: 等过滤词的普通搜索，并避开 Windows 设备路径。
        if path.drive.startswith("\\\\.\\") or any(char in tail for char in '<>:"|?*\r\n'):
            return None
    return os.path.normpath(text)


def validate_settings(data):
    """离线目录仍是有效配置，不因设备拔出而清空其他设置。"""
    from urllib.parse import urlsplit
    result = dict(DEFAULT_SEARCH)
    result.update(data)
    roots = result["roots"]
    if roots is not None:
        if not isinstance(roots, list) or not roots or not all(
                isinstance(p, str) and p.strip() and os.path.isabs(p) for p in roots):
            raise ValueError("索引目录请填写完整路径，每行一个；留空搜索全部本机固定磁盘。")
        result["roots"] = list(dict.fromkeys(os.path.abspath(p) for p in roots))
    if not isinstance(result["exclude_rules"], list) or not all(
            isinstance(p, str) for p in result["exclude_rules"]):
        raise ValueError("排除规则请每行填写一项。")
    if result["hotkey"] not in ("Ctrl+Alt+Space", "Alt+Space", "Ctrl+Shift+Space"):
        raise ValueError("不支持的搜索快捷键。")
    if not isinstance(result["web_search"], dict):
        raise ValueError("网页搜索配置格式错误。")
    for key, value in result["web_search"].items():
        if not key.isascii() or not key.isalnum() or not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("网页搜索格式：关键字 | 名称 | https://网址?q={q}")
        title, url = value
        if not isinstance(title, str) or not isinstance(url, str) or "{q}" not in url or urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
            raise ValueError("网页搜索网址需要包含 {q}，并使用 http 或 https。")
    return result


def migrate_search(config, legacy=None):
    """首次迁移使用 SQLite 在线备份；不改动原程序的数据。"""
    legacy, source = search_source(legacy)
    target = config.base_dir / "Search"
    target.mkdir(parents=True, exist_ok=True)
    db = target / "index.db"
    if not db.exists() and source.exists():
        temporary = target / "migration.tmp"
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(temporary)) as new:
                old.backup(new)
        os.replace(temporary, db)
    if config.get("Search") is None:
        settings = dict(DEFAULT_SEARCH)
        path = legacy / "data" / "settings.json"
        if path.exists():
            try:
                settings = validate_settings(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                logging.exception("旧搜索设置无法迁移，保留原文件")
        config.set("Search", settings)
    return db, validate_settings(config.get("Search", DEFAULT_SEARCH))


class SearchService(QObject):
    resultsReady = pyqtSignal(int, object)
    statusChanged = pyqtSignal(str)
    indexChanged = pyqtSignal()
    liveNotificationFailed = pyqtSignal()
    historyChanged = pyqtSignal()
    ocrFinished = pyqtSignal(str)

    def __init__(self, config, legacy=None, start=True):
        super().__init__()
        db, self.settings = migrate_search(config, legacy)
        self.history = config.history_store
        self.engine = FileSearchEngine(db, [Path(p) for p in self.settings["roots"]] if self.settings["roots"] else None)
        self.closed = threading.Event()
        self.live = None
        self.global_index = None
        self._query_cancel = threading.Event()
        self.opened_folders = []
        self._query_pool = ThreadPoolExecutor(1, thread_name_prefix="LumiSearchQuery")
        self._path_pool = ThreadPoolExecutor(2, thread_name_prefix="LumiPath")
        self._maintenance = ThreadPoolExecutor(1, thread_name_prefix="LumiSearchIndex")
        self._ocr_pool = ThreadPoolExecutor(1, thread_name_prefix="LumiHistoryOCR")
        self._ocr_future = None
        self._future = None
        self._config_future = None
        self._apply_engine_settings(self.settings)
        if start:
            self.configure(self.settings)

    def _apply_engine_settings(self, settings):
        self.engine.custom_roots = [Path(p) for p in settings["roots"]] if settings["roots"] else self.engine._default_roots()
        self.engine.exclude_rules = list(settings["exclude_rules"])
        self.engine.WEB_SEARCH_BANGS = dict(FileSearchEngine.WEB_SEARCH_BANGS)
        self.engine.WEB_SEARCH_BANGS.update(settings["web_search"])

    def configure(self, settings, force=False):
        if self.closed.is_set():
            return
        settings = validate_settings(settings)
        unchanged_index = all(settings[key] == self.settings[key] for key in ("roots", "exclude_rules"))
        self.settings = settings
        if unchanged_index and not force and (self.live or self._config_future):
            self.engine.WEB_SEARCH_BANGS = dict(FileSearchEngine.WEB_SEARCH_BANGS)
            self.engine.WEB_SEARCH_BANGS.update(settings["web_search"])
            return
        if self._config_future:
            self._config_future.cancel()
        self._config_future = self._maintenance.submit(self._configure, dict(self.settings))

    def _configure(self, settings):
        try:
            if self.global_index:
                self.global_index.stop()
                self.global_index = None
            if self.live:
                self.live.stop()
            if self.closed.is_set():
                return
            self.statusChanged.emit("正在更新文件索引…")
            with self.engine._mutation_lock:
                self._apply_engine_settings(settings)
                live = LiveIndex(self.engine,
                    changed=lambda: self._live_changed(live),
                    notification_failed=lambda: self._live_notification_failed(live))
                self.live = live
                live.start()
                self.engine.rebuild_index_sync()
            if self.closed.is_set():
                self.live.stop()
                return
            unavailable = [str(p) for p in self.engine.custom_roots if not p.is_dir()]
            message = f"已索引 {self.engine.indexed_count:,} 项"
            if unavailable:
                message += f" · {len(unavailable)} 个目录暂不可用"
            self.statusChanged.emit(message)
            self.indexChanged.emit()
            if settings["roots"] is None and not self.closed.is_set():
                self.statusChanged.emit("正在准备全盘搜索，结果会自动补充…")
                self.global_index = GlobalFileIndex(
                    self.engine.db_path.parent / "global.db", exclude_rules=settings["exclude_rules"],
                    status=lambda text: None if self.closed.is_set() else self.statusChanged.emit(text),
                    changed=lambda: None if self.closed.is_set() else self.indexChanged.emit(), cancel=self.closed,
                    # 全盘索引的变化通知失败时同样回退到修订轮询，避免结果停在旧状态。
                    notification_failed=lambda: None if self.closed.is_set() else self.liveNotificationFailed.emit())
                self.global_index.start()
                if self.closed.is_set():
                    self.global_index.stop()
        except Exception as exc:
            if not self.closed.is_set():
                logging.exception("搜索索引更新失败")
                self.statusChanged.emit(f"索引更新失败：{exc}")

    def _live_changed(self, live):
        # 重建或关闭之后到达的旧监听器通知不能刷新新的窗口状态。
        if not self.closed.is_set() and self.live is live and not live.stop_event.is_set():
            self.indexChanged.emit()

    def _live_notification_failed(self, live):
        if not self.closed.is_set() and self.live is live and not live.stop_event.is_set():
            self.liveNotificationFailed.emit()

    def search(self, token, query, folders_only=False, refresh_context=False, scope="files"):
        path = literal_path(query) if folders_only or scope == "files" else None
        if path is not None:
            self.search_path(token, path, folders_only)
        else:
            self._submit_query(self._query_pool, self._search, token, query, folders_only, refresh_context, scope)

    def search_path(self, token, path, folders_only):
        self._submit_query(self._path_pool, self._search_path, token, path, folders_only)

    def _submit_query(self, pool, operation, *args):
        if self.closed.is_set():
            return
        if self._future:
            self._future.cancel()
        self._query_cancel.set()
        self._query_cancel = threading.Event()
        self._future = pool.submit(operation, *args, self._query_cancel)

    def _search_path(self, token, path, folders_only, cancel):
        if cancel.is_set() or self.closed.is_set():
            return
        items = []
        try:
            info = os.stat(path)
        except (OSError, ValueError):
            info = None
        is_dir = info is not None and stat.S_ISDIR(info.st_mode)
        if is_dir or (not folders_only and info is not None and stat.S_ISREG(info.st_mode)):
            items.append(SearchResultItem(title=Path(path).name or path, subtitle=path, path=path,
                                          category=ResultCategory.FOLDER if is_dir else ResultCategory.FILE,
                                          is_dir=is_dir, size=info.st_size, mtime=info.st_mtime))
        if not (cancel.is_set() or self.closed.is_set()):
            self.resultsReady.emit(token, items)

    def _search(self, token, query, folders_only, refresh_context, scope="files", cancel=None):
        try:
            if not folders_only and (scope == "tools" or query.lstrip().startswith(">")):
                terms = query.lstrip().lstrip(">").casefold().split()
                items = [SearchResultItem(title, detail, "lumipin:" + command,
                         ResultCategory.COMMAND, action_type="lumipin_command", extra_data=command)
                         for command, title, detail in TOOL_ACTIONS
                         if all(term in (title + " " + detail).casefold() for term in terms)]
                if not self.closed.is_set():
                    self.resultsReady.emit(token, items)
                return
            if not folders_only and scope == "history":
                items = []
                for rec in self.history.search(query, include_pending=True):
                    date = str(rec.get("datetime") or "")
                    text = str(rec.get("ocr_text") or "")
                    pending = "_image" in rec
                    detail = f'{date} · {rec.get("width", 0)} × {rec.get("height", 0)}'
                    if pending:
                        detail += " · 保存中"
                    detail += " · 已识字" if text else " · 可识字后搜索内容"
                    items.append(SearchResultItem(str(rec.get("title") or f"截图 {date}".rstrip()),
                        detail, rec["image_path"], ResultCategory.FILE,
                        action_type="history_pin", is_pinned=bool(rec.get("keep")),
                        extra_data=text, file_pending=pending))
                if not self.closed.is_set():
                    self.resultsReady.emit(token, items)
                return
            if refresh_context:
                self.opened_folders = FileAppPluginHost.query_opened_explorer_folders()
            candidates = []
            global_index = self.global_index
            if global_index and query.strip():
                candidates = global_index.candidates(query, folders_only, cancel=cancel)
            if cancel and cancel.is_set():
                return
            items = self.engine.search(query, limit=100, opened_folders=self.opened_folders,
                                       folders_only=folders_only, extra_entries=candidates)
            if folders_only:
                items = [item for item in items if item.is_dir and os.path.isdir(item.path)]
                # 显式根目录也可以作为保存目标；原引擎不把根本身放入索引。
                existing = {os.path.normcase(i.path) for i in items}
                for path in map(str, self.engine.custom_roots):
                    if os.path.isdir(path) and os.path.normcase(path) not in existing and (
                            not query or query.lower() in path.lower()):
                        items.insert(0, SearchResultItem(title=Path(path).name or path,
                            subtitle=path, path=path, category=ResultCategory.FOLDER, score=0, is_dir=True))
                        existing.add(os.path.normcase(path))
            if not self.closed.is_set():
                self.resultsReady.emit(token, items)
        except Exception as exc:
            logging.exception("文件搜索失败")
            if not self.closed.is_set():
                self.statusChanged.emit(f"搜索失败：{exc}")
                self.resultsReady.emit(token, [])

    def recognize_history(self, path):
        if self.closed.is_set():
            return
        if self._ocr_future and not self._ocr_future.done():
            self.ocrFinished.emit("正在识别上一张截图，请稍候。")
            return
        self.statusChanged.emit("正在本机识别截图文字…")
        self._ocr_future = self._ocr_pool.submit(self._recognize_history, path)

    def _recognize_history(self, path):
        try:
            from PyQt5.QtGui import QImage
            from recognition_service import recognize_image
            image = self.history.pending_image(path)
            if image is None:
                image = QImage(path)
            if image.isNull():
                raise ValueError("截图已不可用")
            text, _ = recognize_image(image, cancel=self.closed)
            if self.closed.is_set():
                return
            saved = bool(text) and self.history.update(path, ocr_text=text)
            message = "已加入文字搜索" if saved else "未识别到文字，或历史记录已清理"
            if saved:
                self.historyChanged.emit()
        except Exception:
            logging.exception("历史截图识字失败")
            message = "识字失败，请稍后重试。"
        if not self.closed.is_set():
            self.ocrFinished.emit(message)

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        self._query_cancel.set()
        if self.global_index:
            self.global_index.stop_event.set()
            self.global_index._wake.set()
        self.engine.cancel_event.set()
        if self.live:
            self.live.stop_event.set()
        self._query_pool.shutdown(wait=False, cancel_futures=True)
        self._path_pool.shutdown(wait=False, cancel_futures=True)
        self._ocr_pool.shutdown(wait=False, cancel_futures=True)
        # 保留已开始的停止清理，避免 Qt 主线程等待磁盘扫描。
        self._maintenance.submit(self._stop_watchers)
        self._maintenance.shutdown(wait=False, cancel_futures=False)

    def _stop_watchers(self):
        if self.global_index:
            self.global_index.stop()
        if self.live:
            self.live.stop()
