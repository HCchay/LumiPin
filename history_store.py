"""截图历史持久化：兼容旧元数据，命名、识字和保留状态集中管理。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING
import uuid

if TYPE_CHECKING:
    from PyQt5.QtGui import QImage


@dataclass
class _HistoryImage:
    image: QImage
    path: Path
    record: dict


class HistoryStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._ensure_lock = threading.Lock()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="LumiHistory")
        self._pending: dict[str, _HistoryImage] = {}

    def _write(self, path, record):
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            with suppress(OSError):
                temporary.unlink()

    def records(self, *, include_pending=False):
        with self._lock:
            result = []
            for path in self.directory.glob("*.his.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(record, dict) or not Path(record["image_path"]).is_file():
                        continue
                    try:
                        timestamp = float(record.get("timestamp", 0))
                    except (TypeError, ValueError, OverflowError):
                        timestamp = 0
                    record["timestamp"] = timestamp if math.isfinite(timestamp) else 0
                    record["_meta_name"] = path.name
                    result.append(record)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            if include_pending:
                result.extend({**entry.record, "_image": entry.image} for entry in self._pending.values())
            return sorted(result, key=lambda item: item["timestamp"], reverse=True)

    def pending_image(self, image_path):
        from PyQt5.QtGui import QImage
        with self._lock:
            entry = self._pending.get(os.path.normcase(os.path.abspath(image_path)))
            return QImage(entry.image) if entry is not None else None

    def update(self, image_path, **changes):
        allowed = {"title", "ocr_text", "keep", "translation_text", "saved_path"}
        if set(changes) - allowed:
            raise ValueError("不支持的历史字段")
        key = os.path.normcase(os.path.abspath(image_path))
        with self._lock:
            pending = self._pending.get(key)
            if pending is not None:
                pending.record.update(changes)
                return True
            for record in self.records():
                if os.path.normcase(os.path.abspath(record["image_path"])) == key:
                    path = self.directory / record.pop("_meta_name")
                    record.update(changes)
                    self._write(path, record)
                    return True
        return False

    def _new_image(self, image, rect):
        stamp = time.time()
        local_time = time.localtime(stamp)
        stem = f"LumiPin_{time.strftime('%Y%m%d_%H%M%S', local_time)}_{uuid.uuid4().hex[:8]}"
        path = self.directory / (stem + ".png")
        return _HistoryImage(image, path, {
            "timestamp": stamp, "datetime": time.strftime("%Y-%m-%d %H:%M:%S", local_time),
            "image_path": str(path), "rect": list(rect), "width": image.width(), "height": image.height(),
        })

    def _write_image(self, entry, key):
        from recognition_service import image_key
        temporary = entry.path.with_suffix(".tmp")
        try:
            if not entry.image.save(str(temporary), "PNG", 100):
                return ""
            digest = image_key(entry.image)[2].hex()
            # 编码和哈希不占用元数据锁。发布时合并写入期间收到的识字、保存路径等更新。
            with self._lock:
                os.replace(temporary, entry.path)
                entry.record["image_hash"] = digest
                try:
                    self._write(entry.path.with_suffix(".his.json"), entry.record)
                except OSError:
                    with suppress(OSError):
                        entry.path.unlink()
                    return ""
                self._pending.pop(key, None)
            return str(entry.path)
        except OSError:
            return ""
        finally:
            with suppress(OSError):
                temporary.unlink()

    def save(self, image, rect, max_count):
        entry = self._new_image(image, rect)
        path = self._write_image(entry, os.path.normcase(str(entry.path)))
        if path:
            # 旧记录清理要遍历并删除多个文件，放到后台线程，避免截图保存时卡住界面。
            self._cleanup_thread = threading.Thread(target=self.cleanup, args=(max_count,),
                                                    daemon=True, name="LumiHistoryCleanup")
            self._cleanup_thread.start()
        return path

    def enqueue(self, image, rect, max_count, on_changed=None):
        """立即返回历史路径，便于贴图和识字流程关联同一条记录。"""
        from PyQt5.QtGui import QImage
        entry = self._new_image(QImage(image), rect)
        key = os.path.normcase(str(entry.path))
        with self._lock:
            pending_bytes = sum(item.image.sizeInBytes() for item in self._pending.values())
            queued = len(self._pending) < 8 and (not self._pending or pending_bytes + image.sizeInBytes() <= 128 * 1024**2)
            if queued:
                self._pending[key] = entry
                self._writer.submit(self._persist_queued, entry, key, max_count, on_changed)
        if queued:
            if on_changed:
                on_changed()
            return str(entry.path)
        # 队列满时保留历史，以同步写入限制待写图像占用的内存。
        path = self.save(image, rect, max_count)
        if path and on_changed:
            on_changed()
        return path

    def _persist_queued(self, entry, key, max_count, on_changed):
        try:
            if self._write_image(entry, key):
                self.cleanup(max_count)
            else:
                logging.warning("截图历史写入磁盘失败")
        except Exception:
            logging.exception("截图历史后台保存失败")
        finally:
            with self._lock:
                self._pending.pop(key, None)
            if on_changed:
                on_changed()

    def close(self):
        self._writer.shutdown(wait=True)
        self.wait_cleanup()

    def wait_cleanup(self, timeout=5):
        """等待最近一次后台清理结束（测试与退出前使用）。"""
        thread = getattr(self, "_cleanup_thread", None)
        if thread is not None:
            thread.join(timeout)

    def ensure_image(self, image, preferred_path="", max_count=25):
        """同一像素快照复用历史，标注或翻译替换后的图像另存记录。"""
        from recognition_service import image_key
        from PyQt5.QtGui import QImage
        key = image_key(image)
        digest = key[2].hex()
        with self._ensure_lock:
            for record in self.records(include_pending=True):
                same_size = (record.get("width"), record.get("height")) == key[:2]
                pending = record.get("_image")
                if pending is not None:
                    if same_size and (pending.cacheKey() == image.cacheKey() or image_key(pending) == key):
                        return record["image_path"]
                    continue
                if same_size and record.get("image_hash") == digest:
                    return record["image_path"]
                if preferred_path and os.path.normcase(record["image_path"]) == os.path.normcase(preferred_path):
                    previous = QImage(preferred_path)
                    if not previous.isNull() and image_key(previous) == key:
                        return preferred_path
            return self.save(image, (200, 150, image.width(), image.height()), max_count)

    def cleanup(self, max_count):
        with self._lock:
            recent = [item for item in self.records() if not item.get("keep", False)]
            for record in recent[max(0, int(max_count)):]:
                image = Path(record["image_path"])
                meta = self.directory / record["_meta_name"]
                # 旧元数据可能引用外部图片；清理只操作本库拥有的同名文件。
                if image.resolve().parent != self.directory or image.stem != meta.name[:-9]:
                    continue
                with suppress(OSError):
                    image.unlink()
                    meta.unlink()

    def search(self, query, limit=100, *, include_pending=False):
        terms = query.casefold().split()
        matches = []
        for record in self.records(include_pending=include_pending):
            haystack = " ".join(str(record.get(key, "")) for key in
                                ("title", "datetime", "image_path", "ocr_text", "translation_text", "saved_path")).casefold()
            if all(term in haystack for term in terms):
                matches.append(record)
        return matches[:limit]
