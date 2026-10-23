"""截图历史持久化：兼容旧元数据，命名、识字和保留状态集中管理。"""
from contextlib import suppress
import json
import os
from pathlib import Path
import threading
import time
import uuid


class HistoryStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _write(self, path, record):
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            with suppress(OSError):
                temporary.unlink()

    def records(self):
        with self._lock:
            result = []
            for path in self.directory.glob("*.his.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(record, dict) or not Path(record["image_path"]).is_file():
                        continue
                    record["timestamp"] = float(record.get("timestamp", 0))
                    record["_meta_name"] = path.name
                    result.append(record)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            return sorted(result, key=lambda item: item["timestamp"], reverse=True)

    def update(self, image_path, **changes):
        allowed = {"title", "ocr_text", "keep", "translation_text", "saved_path"}
        if set(changes) - allowed:
            raise ValueError("不支持的历史字段")
        with self._lock:
            for record in self.records():
                if os.path.normcase(os.path.abspath(record["image_path"])) == os.path.normcase(os.path.abspath(image_path)):
                    path = self.directory / record.pop("_meta_name")
                    record.update(changes)
                    self._write(path, record)
                    return True
        return False

    def save(self, image, rect, max_count):
        from recognition_service import image_key
        with self._lock:
            stamp = time.time()
            stem = f"LumiPin_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
            path = self.directory / (stem + ".png")
            temporary = self.directory / (stem + ".tmp")
            try:
                if not image.save(str(temporary), "PNG", 100):
                    return ""
                os.replace(temporary, path)
                self._write(self.directory / (stem + ".his.json"), {
                    "timestamp": stamp, "datetime": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "image_path": str(path), "rect": list(rect),
                    "width": image.width(), "height": image.height(),
                    "image_hash": image_key(image)[2].hex(),
                })
            except OSError:
                # 元数据未发布时，回收本次新增文件。
                with suppress(OSError):
                    path.unlink()
                return ""
            finally:
                with suppress(OSError):
                    temporary.unlink()
            # 旧记录清理要遍历并删除多个文件，放到后台线程，避免截图保存时卡住界面。
            self._cleanup_thread = threading.Thread(target=self.cleanup, args=(max_count,),
                                                    daemon=True, name="LumiHistoryCleanup")
            self._cleanup_thread.start()
            return str(path)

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
        with self._lock:
            for record in self.records():
                if (record.get("image_hash") == digest and
                        (record.get("width"), record.get("height")) == key[:2]):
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

    def search(self, query, limit=100):
        terms = query.casefold().split()
        matches = []
        for record in self.records():
            haystack = " ".join(str(record.get(key, "")) for key in
                                ("title", "datetime", "image_path", "ocr_text", "translation_text", "saved_path")).casefold()
            if all(term in haystack for term in terms):
                matches.append(record)
        return matches[:limit]
