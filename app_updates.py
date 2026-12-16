"""从 LumiPin 的 GitHub 正式发布页检查并准备 Windows 便携版更新。网络和文件操作在工作线程运行。"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
import zipfile

import app_paths
from task_control import check_cancelled
from update_installer import HELPER, WORK_PREFIX, check_layout, version_tuple


REPOSITORY = 'HCchay/LumiPin'
RELEASES = f'https://github.com/{REPOSITORY}/releases'
LATEST = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'
MAX_DOWNLOAD = 768 * 1024 * 1024
MAX_UNPACKED = 2 * 1024**3
MAX_METADATA = 1024 * 1024
CHUNK = 512 * 1024


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    filename: str
    size: int
    sha256: str
    commit: str = ''

    @property
    def page(self):
        return f'{RELEASES}/tag/v{self.version}'

    @property
    def url(self):
        return f'{RELEASES}/download/v{self.version}/{self.filename}'


def parse_release(info, current):
    if not isinstance(info, dict):
        raise ValueError('GitHub 返回的版本信息无效')
    if info.get('draft') or info.get('prerelease'):
        return None
    tag = info.get('tag_name')
    if not isinstance(tag, str) or not tag.startswith('v'):
        raise ValueError('正式版标签应为 v主版本.次版本.修订号')
    version = tag[1:]
    if version_tuple(version) <= version_tuple(current):
        return None
    # 兼容简短的发布名和现有打包脚本的日期、提交号命名；不接受开发包或 GitHub 源码包。
    pattern = re.compile(rf'LumiPin-{re.escape(version)}(?:-[0-9]{{8}}-([0-9a-f]{{7,40}}))?-win64\.zip')
    candidates = []
    for asset in info.get('assets') or []:
        if not isinstance(asset, dict) or asset.get('state') != 'uploaded':
            continue
        name = asset.get('name')
        match = isinstance(name, str) and pattern.fullmatch(name)
        if not match:
            continue
        digest = asset.get('digest')
        size = asset.get('size')
        if not isinstance(digest, str) or not re.fullmatch('sha256:[a-fA-F0-9]{64}', digest):
            raise ValueError('发布包缺少 GitHub 提供的 SHA-256，已暂停升级')
        if type(size) is not int or not 0 < size <= MAX_DOWNLOAD:
            raise ValueError('发布包大小异常')
        release = Release(version, str(info.get('body') or '')[:6000].strip(), name, size,
                          digest[7:].lower(), match.group(1) or '')
        if asset.get('browser_download_url') != release.url:
            raise ValueError('下载地址与官方仓库不一致')
        candidates.append(release)
    if len(candidates) != 1:
        raise ValueError('新版尚无可确认的唯一 Windows 升级包，请稍后再试')
    return candidates[0]


class _GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlsplit(newurl)
        if parts.scheme != 'https' or parts.netloc.lower() not in (
            'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com',
        ):
            raise ValueError('升级包下载地址不受信任')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url):
    req = Request(url, headers={'User-Agent': 'LumiPin-Update', 'Accept': (
        'application/vnd.github+json' if url == LATEST else 'application/octet-stream')})
    return build_opener(_GitHubRedirect()).open(req, timeout=15)


def check_latest(current, cancel=None):
    check_cancelled(cancel)
    try:
        with _open(LATEST) as response:
            data = response.read(MAX_METADATA + 1)
    except HTTPError as exc:
        exc.close()
        if exc.code == 404:  # 首次正式发布前没有 latest
            return None
        if exc.code in (403, 429):
            raise ValueError('GitHub 暂时限制检查频率，请稍后重试') from exc
        raise ValueError(f'检查失败，GitHub 返回 {exc.code}') from exc
    except (URLError, OSError) as exc:
        raise ValueError('无法连接 GitHub，请检查网络后重试') from exc
    check_cancelled(cancel)
    if len(data) > MAX_METADATA:
        raise ValueError('版本信息过大')
    return parse_release(json.loads(data), current)


def _download(release, path, cancel, progress):
    digest = hashlib.sha256()
    received = 0
    deadline = time.monotonic() + 1800
    try:
        response = _open(release.url)
    except (URLError, OSError) as exc:
        if isinstance(exc, HTTPError):
            exc.close()
        raise ValueError('无法下载升级包，请检查网络后重试') from exc
    with response, path.open('xb') as output:
        if response.status != 200:
            raise ValueError('下载响应异常')
        while True:
            check_cancelled(cancel)
            if time.monotonic() > deadline:
                raise TimeoutError('下载超时，请重试')
            chunk = response.read(CHUNK)
            if not chunk:
                break
            received += len(chunk)
            if received > release.size:
                raise ValueError('下载大小与发布信息不一致')
            output.write(chunk)
            digest.update(chunk)
            progress('正在下载', int(received * 85 / release.size))
    if received != release.size or digest.hexdigest() != release.sha256:
        raise ValueError('下载不完整或 SHA-256 校验未通过，原版本未变更')


def _member_path(info):
    parts = info.filename.split('/')
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (len(parts) < 2 or parts[0] != 'LumiPin' or info.is_dir()
            or mode not in (0, stat.S_IFREG) or info.flag_bits & 1
            or info.orig_filename != info.filename
            or any(not p or p.endswith((' ', '.')) or PureWindowsPath(p).is_reserved()
                   or re.search(r'[\\:*?"<>|\x00-\x1f]', p) for p in parts)):
        raise ValueError('升级包包含无效文件路径')
    return Path(*parts)


def _unpack(archive, work, release, cancel, progress):
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        total = sum(i.file_size for i in entries)
        if not 0 < total <= MAX_UNPACKED or len(entries) > 25000:
            raise ValueError('升级包展开大小或文件数量异常')
        if shutil.disk_usage(work).free < total + 64 * 1024 * 1024:
            raise ValueError('可用空间不足，无法解压升级包')
        written = 0
        last = 85
        for info in entries:
            check_cancelled(cancel)
            destination = work / _member_path(info)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as source, destination.open('xb') as output:
                while chunk := source.read(CHUNK):
                    check_cancelled(cancel)
                    output.write(chunk)
                    written += len(chunk)
                    percentage = 85 + int(14 * written / total)
                    if percentage > last:
                        progress('正在准备新版', percentage)
                        last = percentage
    meta = check_layout(work / 'LumiPin', release.version, incoming=True)
    if release.commit and meta.get('commit') != release.commit:
        raise ValueError('发布包的提交号不一致')


@dataclass
class PreparedUpdate:
    work: Path
    current: str
    target: str
    launched: bool = False

    def discard(self):
        if not self.launched:
            shutil.rmtree(self.work, ignore_errors=True)

    def launch(self):
        if self.launched or not app_paths.is_frozen() or self.work.parent != app_paths.app_dir():
            raise ValueError('无法从当前目录启动升级程序')
        # 录屏等任务可能让用户过一段时间才重启，此时缓存或程序文件可能已经改变。
        check_layout(self.work.parent, self.current)
        check_layout(self.work / 'LumiPin', self.target, incoming=True)
        # 仅在主程序的退出保护和保存都通过之后调用。启动失败时保持当前程序运行。
        subprocess.Popen([str(self.work / HELPER), str(os.getpid()), self.current, self.target],
                         cwd=self.work, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1'),
                         startupinfo=app_paths.child_startupinfo())
        self.launched = True


def prepare_update(release, current, cancel, progress):
    if not app_paths.is_frozen() or version_tuple(release.version) <= version_tuple(current):
        raise ValueError('仅打包版支持升级到更高版本')
    root = app_paths.app_dir()
    check_layout(root, current)
    if app_paths.data_dir().resolve().is_relative_to(root / '_internal'):
        raise ValueError('数据目录位于程序运行库内，请先移出后再升级')
    if shutil.disk_usage(root).free < release.size + 64 * 1024 * 1024:
        raise ValueError('磁盘剩余空间不足，请清理后重试')
    check_cancelled(cancel)
    try:
        work = Path(tempfile.mkdtemp(dir=root, prefix=WORK_PREFIX))
    except PermissionError as exc:
        raise ValueError('程序目录不可写，请在有写入权限的目录解压新版') from exc
    job = PreparedUpdate(work, current, release.version)
    try:
        archive = work / 'download.zip'
        _download(release, archive, cancel, progress)
        check_cancelled(cancel)
        progress('校验通过，正在解压', 85)
        _unpack(archive, work, release, cancel, progress)
        archive.unlink()
        shutil.copyfile(root / '_internal' / HELPER, work / HELPER)
        check_cancelled(cancel)
        progress('已准备好', 100)
        return job
    except BaseException:
        job.discard()
        raise


def cleanup_finished():
    """仅移除独立升级程序主动标记完成的临时文件，保留故障时的备份。"""
    if not app_paths.is_frozen():
        return
    root = app_paths.app_dir()
    for folder in root.glob(WORK_PREFIX + '*'):
        try:
            if folder.is_symlink() or folder.is_junction() or not (folder / 'finished').is_file():
                continue
            (folder / HELPER).unlink(missing_ok=True)
            if (folder / 'previous').is_dir():
                (folder / 'previous').rmdir()
            (folder / 'finished').unlink()
            folder.rmdir()
        except OSError:
            pass
