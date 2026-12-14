"""参考画布文件：嵌入 PNG、校验清单、原子保存，不依赖原图片路径。"""
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import zipfile

MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_BOARD_IMAGES = 1000
MAX_DOCUMENT_BYTES = 512 * 1024 * 1024
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_ANNOTATION_TEXT_LENGTH = 4000
_ALLOWED_ANNOTATION_TOOLS = {
    'rect', 'ellipse', 'highlight', 'arrow', 'line', 'pencil', 'marker', 'text', 'serial',
}
_ALLOWED_BACKDROPS = {'none', 'blur_dark', 'solid', 'callout'}
_HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?$')


class OutputConflict(FileExistsError):
    """输出文件在确认后被其他操作更新。"""


@dataclass(frozen=True)
class OutputTarget:
    """用户选定的目标及当时的文件版本。路径相同不代表仍是已确认的那份文件。"""
    path: Path
    version: tuple[int, int, int, int] | None

    @classmethod
    def capture(cls, path):
        path = Path(path)
        try:
            info = path.stat()
        except FileNotFoundError:
            return cls(path, None)
        return cls(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))

    def check(self):
        if self != self.capture(self.path):
            raise OutputConflict('目标文件已变化，未覆盖。请重新选择文件名')

    def publish(self, temporary):
        # 记录这一份临时文件的版本，避免把替换后其他程序的写入误当成自己的。
        written = self.capture(temporary)
        if written.version is None:
            raise FileNotFoundError('临时文件已丢失')
        if self.version is None:
            # 不存在时不能先检查再 replace。即使同名文件刚好在提交瞬间出现，也要保留。
            try:
                if os.name == 'nt':
                    os.rename(temporary, self.path)
                else:
                    os.link(temporary, self.path)
            except FileExistsError as exc:
                raise OutputConflict('同名文件已出现，未覆盖。请重新选择文件名') from exc
        else:
            self.check()
            os.replace(temporary, self.path)
        return OutputTarget(self.path, written.version)


def _is_num(value, lower, upper):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and lower <= value <= upper


def _is_point(pt):
    return isinstance(pt, list) and len(pt) == 2 and all(_is_num(v, -1e7, 1e7) for v in pt)


def validate_annotations(annotations, seen_ids=None):
    if not isinstance(annotations, list) or len(annotations) > 5000:
        raise ValueError('画布标注数量无效（最多 5000 项）')
    ids = set() if seen_ids is None else seen_ids
    for ann in annotations:
        if not isinstance(ann, dict):
            raise ValueError('画布标注项目无效')
        aid = ann.get('id')
        if not isinstance(aid, str) or not 1 <= len(aid) <= 64 or aid in ids:
            raise ValueError('画布标注标识无效')
        ids.add(aid)
        if ann.get('tool') not in _ALLOWED_ANNOTATION_TOOLS:
            raise ValueError('不支持的画布标注类型')
        color = ann.get('color', '')
        if not isinstance(color, str) or not _HEX_COLOR_RE.match(color):
            raise ValueError('画布标注颜色无效')
        if not _is_num(ann.get('width', 4), 0.02, 2000):
            raise ValueError('画布标注粗细无效')
        if not isinstance(ann.get('fill', False), bool):
            raise ValueError('画布标注填充属性无效')
        if ann.get('backdrop', 'none') not in _ALLOWED_BACKDROPS:
            raise ValueError('画布标注背景底模式无效')
        if not _is_point(ann.get('start')) or not _is_point(ann.get('end')):
            raise ValueError('画布标注坐标无效')
        points = ann.get('points', [])
        if not isinstance(points, list) or len(points) > 20000 or not all(_is_point(p) for p in points):
            raise ValueError('画布画笔轨迹无效')
        text = ann.get('text', '')
        if not isinstance(text, str) or len(text) > MAX_ANNOTATION_TEXT_LENGTH:
            raise ValueError('画布标注文本无效')
        if not _is_num(ann.get('font_size', 16), 0.2, 5000):
            raise ValueError('画布标注字号无效')
        serial_num = ann.get('serial_num', 1)
        if isinstance(serial_num, bool) or not isinstance(serial_num, int) or not 1 <= serial_num <= 99999:
            raise ValueError('画布序号值无效')
        if not _is_num(ann.get('z', 0), -100000, 100000):
            raise ValueError('画布标注层级无效')
        if 'layer_z' in ann and not _is_num(ann['layer_z'], -10000, 10000):
            raise ValueError('画布标注显示层级无效')
        for anchor_key in ('anchor_id', 'end_anchor_id'):
            if anchor_key in ann:
                aval = ann[anchor_key]
                if not isinstance(aval, str) or len(aval) > 64:
                    raise ValueError('画布标注锚点无效')


def validate(document, assets):
    if not isinstance(document, dict) or document.get('version') not in (1, 2, 3):
        raise ValueError('不支持的参考画布版本')
    items = document.get('items')
    if not isinstance(items, list) or len(items) > MAX_BOARD_IMAGES:
        raise ValueError(f'画布项目数量无效（最多 {MAX_BOARD_IMAGES} 张）')
    ids = set()
    groups = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or item['id'] in ids:
            raise ValueError('画布项目标识无效')
        ids.add(item['id'])
        key = item.get('asset', '')
        if not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
            raise ValueError('画布图片标识无效')
        if key not in assets:
            raise ValueError('画布缺少图片数据')
        for field, lower, upper in (('x', -1e7, 1e7), ('y', -1e7, 1e7), ('scale', .05, 20), ('z', -10000, 10000)):
            value = item.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not lower <= value <= upper:
                raise ValueError('画布位置或缩放数据无效')
        if not isinstance(item.get('name', ''), str):
            raise ValueError('画布图片名称无效')
        if 'group_id' in item or 'group_name' in item:
            group_id, group_name = item.get('group_id'), item.get('group_name')
            if not isinstance(group_id, str) or not 1 <= len(group_id) <= 64:
                raise ValueError('画布分组标识无效')
            if not isinstance(group_name, str) or not group_name.strip() or len(group_name) > 80:
                raise ValueError('画布分组名称无效')
            if group_id in groups and groups[group_id] != group_name:
                raise ValueError('同一分组的名称不一致')
            groups[group_id] = group_name
    annotations = document.get('annotations', [])
    if annotations and document.get('version') < 3:
        raise ValueError('包含标注的画布需使用版本 3')
    validate_annotations(annotations, seen_ids=set(ids))
    view = document.get('view', {'center': [0, 0], 'zoom': 1})
    if not isinstance(view, dict):
        raise ValueError('画布视角无效')
    center, zoom = view.get('center'), view.get('zoom')
    if not isinstance(center, list) or len(center) != 2 or not all(isinstance(v, (float, int)) and math.isfinite(v) and abs(v) <= 1e7 for v in center):
        raise ValueError('画布视角无效')
    if not isinstance(zoom, (float, int)) or not math.isfinite(zoom) or not .02 <= zoom <= 8:
        raise ValueError('画布视角缩放无效')
    used = {item['asset'] for item in items}
    if sum(len(assets[key]) for key in used) > MAX_DOCUMENT_BYTES:
        raise ValueError('画布图片总大小超过 512 MiB')
    for key in used:
        data = assets[key]
        if not isinstance(data, bytes) or len(data) > MAX_IMAGE_BYTES or hashlib.sha256(data).hexdigest() != key:
            raise ValueError('画布图片校验失败')
    return used


def save_document(path, document, assets, *, target=None):
    path = Path(path)
    if target is not None:
        if target.path != path:
            raise ValueError('保存路径与确认的文件不一致')
        target.check()
    used = validate(document, assets)
    manifest = json.dumps(document, ensure_ascii=False).encode('utf-8')
    if len(manifest) > MAX_MANIFEST_BYTES:
        raise ValueError('画布清单过大，请减少标注或分成多个画布')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            # PNG 已压缩，直接存储避免每次保存重复压缩图片。
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED) as archive:
                archive.writestr('manifest.json', manifest)
                for key in sorted(used):
                    archive.writestr(f'images/{key}.png', assets[key])
            stream.flush()
            os.fsync(stream.fileno())
        if target is not None:
            return target.publish(temporary)
        os.replace(temporary, path)  # 程序管理的恢复副本不关联用户选择的文件。
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_document(path):
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo('manifest.json')
        if info.file_size > MAX_MANIFEST_BYTES:
            raise ValueError('画布清单过大')
        document = json.loads(archive.read(info).decode('utf-8'))
        if not isinstance(document, dict):
            raise ValueError('画布清单无效')
        items = document.get('items', [])
        if not isinstance(items, list) or len(items) > MAX_BOARD_IMAGES:
            raise ValueError('画布项目数量无效')
        keys = set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('画布项目无效')
            key = item.get('asset', '')
            if not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
                raise ValueError('画布图片标识无效')
            keys.add(key)
        infos = {key: archive.getinfo(f'images/{key}.png') for key in keys}
        if any(i.file_size > MAX_IMAGE_BYTES for i in infos.values()) or sum(i.file_size for i in infos.values()) > MAX_DOCUMENT_BYTES:
            raise ValueError('画布图片数据过大')
        assets = {key: archive.read(info) for key, info in infos.items()}
    validate(document, assets)
    return document, assets
