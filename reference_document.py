"""参考画布文件：嵌入 PNG、校验清单、原子保存，不依赖原图片路径。"""
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import zipfile

MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_DOCUMENT_BYTES = 512 * 1024 * 1024


def validate(document, assets):
    if not isinstance(document, dict) or document.get('version') not in (1, 2):
        raise ValueError('不支持的参考画布版本')
    items = document.get('items')
    if not isinstance(items, list) or len(items) > 1000:
        raise ValueError('画布项目数量无效（最多 1000 张）')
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


def save_document(path, document, assets):
    used = validate(document, assets)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            # PNG 已压缩，直接存储避免每次保存重复压缩图片。
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED) as archive:
                archive.writestr('manifest.json', json.dumps(document, ensure_ascii=False))
                for key in sorted(used):
                    archive.writestr(f'images/{key}.png', assets[key])
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_document(path):
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo('manifest.json')
        if info.file_size > 2 * 1024 * 1024:
            raise ValueError('画布清单过大')
        document = json.loads(archive.read(info).decode('utf-8'))
        if not isinstance(document, dict):
            raise ValueError('画布清单无效')
        items = document.get('items', [])
        if not isinstance(items, list) or len(items) > 1000:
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
