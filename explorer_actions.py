"""资源管理器动作：按参数打开 Photoshop、预览批量改名及本机撤销记录。"""
import json
import os
from pathlib import Path
import re
import subprocess
import uuid
from task_control import check_cancelled

RENAME_RECOVERY_REQUIRED = '上次改名尚未恢复，请先点击“撤销上次”，再开始新的改名'
RENAME_SELECTION_CHANGED = '预览中的文件已变化，请刷新预览后重新核对'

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
    stat = Path(path).lstat()
    return [stat.st_dev, stat.st_ino]


def rename_identities(paths):
    return {path: _identity(path) for path in paths}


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
        if os.path.lexists(target) and _key(target) not in sources:
            raise ValueError(f'同目录已有“{target.name}”，不会覆盖')


class RenameHistory:
    """保留最近一批；先写恢复信息，再采用两阶段改名，支持互换名称和仅改大小写。"""
    def __init__(self, base_dir):
        self.path = Path(base_dir)/'Config'/'LastRename.json'

    def _save(self, records, pending=False, *, previous=()):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name+'.tmp')
        state = {'pending': pending, 'records': records}
        if pending and previous:
            state['previous'] = previous
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temp, self.path)

    def _load(self):
        damaged = '本地撤销记录损坏，已保留原记录'
        try:
            state = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'pending': False, 'records': [], 'previous': []}
        except ValueError as exc:
            raise ValueError(damaged) from exc
        if not isinstance(state, dict):
            raise ValueError(damaged)
        records, previous = state.get('records'), state.get('previous', [])
        if not isinstance(records, list) or not isinstance(previous, list):
            raise ValueError(damaged)
        for record in records + previous:
            if not isinstance(record, dict) or not all(isinstance(record.get(key), str) for key in ('old', 'new')):
                raise ValueError(damaged)
            identity = record.get('identity')
            locations = record.get('locations')
            if (not isinstance(identity, list) or len(identity) != 2 or not all(type(value) is int for value in identity)
                    or not isinstance(locations, list) or not locations or not all(isinstance(p, str) for p in locations)):
                raise ValueError(damaged)
        pending = state.get('pending', False)
        if not isinstance(pending, bool) or (pending and not records) or (previous and not pending):
            raise ValueError(damaged)
        return {'pending': pending, 'records': records, 'previous': previous}

    def records(self):
        return self._load()['records']

    def recovery_status(self):
        state = self._load()
        return bool(state['records']), state['pending']

    def _move(self, records, destinations, *, previous=()):
        current = []
        for record in records:
            # Windows 大小写别名只算同一个候选位置。
            candidates = {_key(p): Path(p) for p in record['locations']}
            matches = [p for p in candidates.values() if p.exists() and _identity(p) == record['identity']]
            if len(matches) != 1:
                raise ValueError('上次改名的文件已被移动或替换，未执行撤销')
            current.append(matches[0])
        moves = self._plan_moves(records, current, destinations)
        self._save(records, pending=True, previous=previous)
        self._execute_moves(moves)

    @staticmethod
    def _check_entry(path, expected):
        try:
            if _identity(path) == expected:
                return
        except FileNotFoundError:
            pass
        raise ValueError(f'文件“{path.name}”已移动或被替换')

    def _plan_moves(self, records, sources, destinations):
        validate_rename(list(zip(sources, destinations)))
        moves = []
        for record, source, destination in zip(records, sources, destinations):
            self._check_entry(source, record['identity'])
            if str(source) == str(destination):
                continue
            temp = source.with_name('.lumipin-rename-' + uuid.uuid4().hex)
            # 写入前保存候选位置，恢复时才能定位已暂存的原文件。
            record['locations'].append(str(temp))
            moves.append((record, source, temp, destination))
        return moves

    def _execute_moves(self, moves, attempted=None):
        for record, source, temp, _ in moves:
            self._check_entry(source, record['identity'])
            if attempted is not None:
                attempted.append(record)
            os.rename(source, temp)  # Windows rename 不覆盖目标。
            self._check_entry(temp, record['identity'])
        for record, _, temp, destination in moves:
            self._check_entry(temp, record['identity'])
            os.rename(temp, destination)

    def apply(self, rows, *, expected_sources=None):
        previous = self._load()
        if previous['pending']:
            raise ValueError(RENAME_RECOVERY_REQUIRED)
        validate_rename(rows)
        changes = [(a, b) for a, b in rows if str(a) != str(b)]
        if not changes:
            raise ValueError('名称没有变化')
        identities = rename_identities(source for source, _ in rows)
        if expected_sources is not None and identities != expected_sources:
            raise ValueError(RENAME_SELECTION_CHANGED)
        records = [{'old': str(a), 'new': str(b), 'identity': identities[a],
                    'locations': list(dict.fromkeys((str(a), str(b))))} for a, b in changes]
        moves = self._plan_moves(records, [a for a, _ in changes], [b for _, b in changes])
        previous_records = previous['records']
        self._save(records, pending=True, previous=previous_records)
        attempted = []
        try:
            self._execute_moves(moves, attempted)
            self._save(records)
        except Exception as exc:
            try:
                if attempted:
                    # 外部移动了尚未处理的源文件时，只回滚本次已尝试写入的文件。
                    self._save(attempted, pending=True, previous=previous_records)
                    self._move(attempted, [Path(record['old']) for record in attempted], previous=previous_records)
                self._save(previous_records)
            except Exception:
                raise ValueError('改名未完成，恢复记录已保留；请解除文件占用后点击“撤销上次”') from exc
            if not attempted:
                raise ValueError(f'未改名，已保留上次撤销记录：{exc}') from exc
            raise ValueError(f'改名失败，已恢复原名称：{exc}') from exc
        return len(changes)

    def undo(self):
        state = self._load()
        records, previous = state['records'], state['previous']
        if not records:
            raise ValueError('没有可撤销的改名记录')
        self._move(records, [Path(r['old']) for r in records], previous=previous)
        self._save(previous)
        return len(records)
