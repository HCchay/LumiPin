"""资源管理器动作：按参数打开 Photoshop、预览批量改名及本机撤销记录。"""
import json
import os
from pathlib import Path
import re
import subprocess
import uuid
from task_control import check_cancelled

# 资源管理器轮盘只在选中这些格式时显示「用 Photoshop 打开」；实际能否打开仍由 Photoshop 决定。
PHOTOSHOP_EXTENSIONS = frozenset((
    # 位图
    '.psd', '.psb', '.psdt', '.png', '.jpg', '.jpeg', '.jpe', '.jfif', '.gif', '.bmp', '.dib', '.tif', '.tiff',
    '.tga', '.webp', '.exr', '.hdr', '.dds', '.ico', '.heic', '.heif', '.avif', '.jp2', '.j2k', '.jpf', '.jpx',
    '.pbm', '.pgm', '.ppm', '.pnm', '.pcx', '.pxr', '.sct', '.iff', '.dcm',
    # 矢量与文档
    '.ai', '.eps', '.pdf', '.svg',
    # 相机 RAW
    '.dng', '.cr2', '.cr3', '.crw', '.nef', '.nrw', '.arw', '.orf', '.rw2', '.raf', '.pef', '.srw', '.raw',
))


def photoshop_executable():
    import winreg
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Photoshop.exe',
                                    0, winreg.KEY_READ | view) as key:
                    candidate = Path(winreg.QueryValueEx(key, '')[0].strip('"'))
                if candidate.is_file():
                    return candidate
            except OSError:
                pass
    for base in (os.environ.get('ProgramW6432'), os.environ.get('ProgramFiles')):
        if base:
            for candidate in sorted((Path(base)/'Adobe').glob('Adobe Photoshop */Photoshop.exe'), reverse=True):
                if candidate.is_file():
                    return candidate
    raise ValueError('未找到 Photoshop，请确认已安装桌面版 Photoshop')


def open_in_photoshop(paths, cancel):
    files = list(dict.fromkeys(str(Path(p).absolute()) for p in paths))
    if not files or any(not Path(p).is_file() for p in files):
        raise ValueError('请选择存在的文件；文件夹不能作为 Photoshop 文档打开')
    executable = photoshop_executable()
    args = [str(executable), *files]
    if len(subprocess.list2cmdline(args)) > 28000:
        raise ValueError('本次选择的文件过多，请分批打开')
    check_cancelled(cancel)
    subprocess.Popen(args, shell=False, close_fds=True)
    return f'已发送 {len(files)} 个文件到 Photoshop'


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def _identity(path):
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino]


def _valid_name(name):
    if not name or name in ('.', '..') or name.endswith((' ', '.')):
        return False
    if any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name):
        return False
    stem = name.split('.')[0].upper()
    return not re.fullmatch(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', stem) and len(name.encode('utf-16-le')) <= 510


def rename_preview(paths, prefix='', suffix='', find='', replace='', numbered=False,
                   base='', start=1, digits=3):
    sources = sorted({Path(p).absolute() for p in paths}, key=lambda p: str(p).casefold())
    if not sources:
        raise ValueError('请先选择要重命名的文件')
    rows = []
    for index, path in enumerate(sources):
        stem, extension = (path.stem, path.suffix) if path.is_file() else (path.name, '')
        stem = stem.replace(find, replace) if find else stem
        if numbered:
            stem = f'{base or stem}_{start+index:0{digits}d}'
        name = prefix + stem + suffix + extension
        if not _valid_name(name):
            raise ValueError('新名称含非法字符、保留名称或过长，请修改规则')
        target = path.with_name(name)
        rows.append((path, target))
    validate_rename(rows)
    return rows


def validate_rename(rows):
    sources = {_key(a) for a, _ in rows}
    targets = [_key(b) for _, b in rows]
    if len(sources) != len(rows) or len(set(targets)) != len(targets):
        raise ValueError('预览中有重名，请调整替换规则或使用编号')
    for source, target in rows:
        if any(folder.name.casefold() == 'assets' and
               (folder.parent/'ProjectSettings'/'ProjectVersion.txt').is_file()
               for folder in (source, *source.parents)):
            raise ValueError('Unity 项目资源请在 Unity 中重命名；此动作用于普通文件和文件夹')
        if not source.exists() or source.is_symlink() or source.is_junction():
            raise ValueError(f'文件已不存在或是链接，未执行：{source.name}')
        if any(_key(parent) in sources for parent in source.parents):
            raise ValueError('不能同时重命名文件夹及其中的文件，请分开操作')
        if source.parent != target.parent or not _valid_name(target.name):
            raise ValueError('只允许修改名称，不能通过重命名移动文件')
        if target.exists() and _key(target) not in sources:
            raise ValueError(f'同目录已有“{target.name}”，不会覆盖')


class RenameHistory:
    """保留最近一批；先写恢复信息，再采用两阶段改名，支持互换名称和仅改大小写。"""
    def __init__(self, base_dir):
        self.path = Path(base_dir)/'Config'/'LastRename.json'

    def _save(self, records, pending=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name+'.tmp')
        temp.write_text(json.dumps({'pending': pending, 'records': records}, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temp, self.path)

    def _load(self):
        if not self.path.exists():
            return {'pending': False, 'records': []}
        return json.loads(self.path.read_text(encoding='utf-8'))

    def records(self):
        return self._load()['records']

    def _move(self, records, destinations):
        # 每一步先记录候选位置，进程异常退出后仍可从磁盘记录找到原文件。
        current = []
        for record in records:
            # Windows 大小写别名只算同一个候选位置。
            candidates = {_key(p): Path(p) for p in record['locations']}
            matches = [p for p in candidates.values() if p.exists() and _identity(p) == record['identity']]
            if len(matches) != 1:
                raise ValueError('上次改名的文件已被移动或替换，未执行撤销')
            current.append(matches[0])
        validate_rename(list(zip(current, destinations)))
        staged = []
        for record, source in zip(records, current):
            temp = source.with_name('.lumipin-rename-'+uuid.uuid4().hex)
            record['locations'].append(str(temp))
            staged.append(temp)
        self._save(records, pending=True)
        for source, temp in zip(current, staged):
            os.rename(source, temp)  # Windows rename 不覆盖目标。
        for temp, destination in zip(staged, destinations):
            os.rename(temp, destination)

    def apply(self, rows):
        if self._load()['pending']:
            raise ValueError('上次改名尚未恢复，请先点击“撤销上次”，再开始新的改名')
        validate_rename(rows)
        changes = [(a, b) for a, b in rows if str(a) != str(b)]
        if not changes:
            raise ValueError('名称没有变化')
        previous = self.records()
        records = [{'old': str(a), 'new': str(b), 'identity': _identity(a),
                    'locations': list(dict.fromkeys((str(a), str(b))))} for a, b in changes]
        self._save(records, pending=True)
        try:
            self._move(records, [b for _, b in changes])
            self._save(records)
        except Exception as exc:
            try:
                self._move(records, [a for a, _ in changes])
                self._save(previous)
            except Exception:
                raise ValueError('改名未完成，恢复记录已保留；请解除文件占用后点击“撤销上次”') from exc
            raise ValueError('改名失败，已恢复原名称：'+str(exc)) from exc
        return len(changes)

    def undo(self):
        records = self.records()
        if not records:
            raise ValueError('没有可撤销的改名记录')
        self._move(records, [Path(r['old']) for r in records])
        self._save([])
        return len(records)
