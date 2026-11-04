"""SpineBake 队列适配；复用随包或已安装的引擎，不实现烘焙算法、不改写独立程序设置。"""
from collections import deque
from dataclasses import dataclass
import codecs
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import threading
import time
import uuid

import app_paths

PREFIX = '@@SPINE_QUEUE@@'
STAGES = {'initializing': '准备环境', 'export': '导出源工程', 'images': '检查图片',
          'target': '检查目标版本', 'sampling': '物理采样', 'fitting': '拟合曲线',
          'optimizing': '精简关键帧', 'fidelity': '检查动画误差', 'import': '生成新工程',
          'editorValidation': '编辑器验证', 'imageValidation': '验证图片引用',
          'publish': '发布新工程', 'delivery': '核对交付文件'}


def identity(path):
    return os.path.normcase(os.path.realpath(path))


def read_json(path, limit=16*1024*1024):
    path = Path(path)
    if path.stat().st_size > limit:
        raise ValueError('任务记录过大，未读取；请保留任务目录供检查')
    return json.loads(path.read_text(encoding='utf-8-sig'))


@dataclass(frozen=True)
class BakeOptions:
    target: str = '3.8'
    quality: str = 'balanced'
    fps: int = 60
    output_directory: str = ''
    engine_directory: str = ''
    node: str = ''
    spine: str = ''
    images: str = ''
    timeout: int = 1800


@dataclass(frozen=True)
class BakeEnvironment:
    root: Path
    node: Path
    spine: Path
    targets: dict
    qualities: dict
    cached_versions: tuple = ()


@dataclass(frozen=True)
class BakeFileResult:
    source: str
    status: str
    output: str = ''
    output_dir: str = ''
    report: str = ''
    error: str = ''


@dataclass(frozen=True)
class BakeBatchResult:
    items: tuple
    request: str
    error: str = ''
    cleanup_pending: bool = False

    @property
    def success(self):
        return sum(item.status == 'success' for item in self.items)

    @property
    def failed(self):
        return sum(item.status == 'failed' for item in self.items)

    @property
    def cancelled(self):
        return sum(item.status == 'cancelled' for item in self.items)

    @property
    def skipped(self):
        return 0


_pending_cleanup = []
_cleanup_guard = threading.Lock()


def has_pending_cleanup():
    with _cleanup_guard:
        pending=[]
        for process,tree in _pending_cleanup:
            try:
                active=process.poll() is None or bool(tree and tree.active_processes())
            except OSError:
                active=True
            if active:
                pending.append((process,tree))
            elif tree:
                tree.close()
        _pending_cleanup[:]=pending
        return bool(_pending_cleanup)


def close_input(process):
    try:
        process.stdin.close()
    except (OSError, ValueError):
        pass


def stop_controller(process, tree=None, cooperative=10):
    """合作清理有时限，超时只终止本次专属进程树，不等待无上限。"""
    if process.poll() is not None:
        return True
    try:
        process.stdin.write(b'cancel\n')
        process.stdin.flush()
    except (OSError, ValueError):
        pass
    close_input(process)
    try:
        process.wait(timeout=cooperative)
        return True
    except subprocess.TimeoutExpired:
        pass
    try:
        if tree:
            tree.terminate()
        elif os.name == 'nt':
            subprocess.run([str(Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/taskkill.exe'),
                            '/PID',str(process.pid),'/T','/F'], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=8,check=False)
        else:
            process.kill()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return process.poll() is not None
    return True


def engine_root(configured=''):
    """引擎目录：高级设置里指定的目录 → 打包版随包引擎 → 本机安装的 SpineBake（%LOCALAPPDATA%/Programs/spine-baker）。"""
    if configured:
        return Path(os.path.expandvars(configured)).expanduser().absolute()
    bundled = app_paths.bundled_spine_bake()
    if bundled:
        return bundled
    return Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData/Local'))) / 'Programs/spine-baker'


def catalogs(root):
    targets = read_json(Path(root)/'target-versions.json', 65536)
    qualities = read_json(Path(root)/'quality-presets.json', 65536)
    return ({item['id']: item for item in targets['versions']},
            {item['id']: item for item in qualities['presets']})


def _cached_version_available(path):
    """只读一字节确认缓存可用；空文件和读取失败都不允许继续启动编辑器。"""
    path = Path(path)
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return False
        with path.open('rb') as stream:
            return bool(stream.read(1))
    except OSError:
        return False


def resolve_environment(options, settings_file=None, updates=None):
    if os.name == 'nt':
        required = ('USERPROFILE','APPDATA','LOCALAPPDATA','SystemRoot','TEMP','PATH')
        missing_environment = [key for key in required if not os.environ.get(key)]
        if missing_environment:
            raise ValueError('当前进程的 Windows 环境不完整，已停止以保护 Spine 版本缓存。请从正常桌面入口启动 LumiPin；缺少：'+
                             '、'.join(missing_environment))
    for value, label in ((options.engine_directory,'烘焙引擎'),(options.images,'图片目录')):
        if value and not os.path.isabs(os.path.expandvars(value)):
            raise ValueError(label+'请填写完整路径，或留空使用自动设置')
    root = engine_root(options.engine_directory)
    if not all((root/name).is_file() for name in ('queue-cli.mjs', 'queue.mjs', 'project.mjs')):
        raise ValueError('未找到完整 Spine 烘焙引擎，请在高级设置中选择已安装的 SpineBake 文件夹；不会自动下载')
    legacy = {}
    settings_file = Path(settings_file) if settings_file else (
        Path(os.environ.get('APPDATA', str(Path.home()/'AppData/Roaming'))) / 'SpineBake/settings.json')
    try:
        value = read_json(settings_file, 65536)
        if isinstance(value, dict):
            legacy = value
    except (OSError, ValueError):
        pass

    def find(explicit, key, name, candidates, preferred=()):
        # preferred 是引擎自带的运行时：它与引擎一起测试过，排在独立程序设置和 PATH 之前，
        # 避免同事电脑上版本较旧的 node 被优先选中。高级设置里明确指定的路径仍然最优先。
        paths = [explicit] if explicit else [*preferred, legacy.get(key, ''), shutil.which(name), *candidates]
        for raw in paths:
            if not isinstance(raw, (str, Path)) or not str(raw).strip():
                continue
            path = Path(os.path.expandvars(str(raw).strip().strip('"'))).expanduser()
            if path.is_absolute() and path.name.casefold() == name.casefold() and path.is_file():
                return path
        raise ValueError(f'未找到 {name}，请在高级设置指定已安装的程序；不会安装或下载依赖')

    program_files = Path(os.environ.get('ProgramFiles', 'C:/Program Files'))
    local = Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData/Local')))
    node = find(options.node, 'node', 'node.exe', [program_files/'nodejs/node.exe', local/'nodejs/node.exe'],
                preferred=[root/'runtime/node.exe', root/'runtime/node/node.exe'])
    spine = find(options.spine, 'spine', 'Spine.com', [program_files/'Spine/Spine.com', local/'Spine/Spine.com'])
    targets, qualities = catalogs(root)
    if options.target not in targets or options.quality not in qualities:
        raise ValueError('目标版本或质量预设不在当前烘焙引擎支持范围内')
    if (not isinstance(options.fps, int) or isinstance(options.fps, bool) or not 1 <= options.fps <= 240
            or not isinstance(options.timeout, int) or isinstance(options.timeout, bool) or not 1 <= options.timeout <= 86400):
        raise ValueError('帧率须为 1–240，单工程超时须为 1–86400 秒')
    if options.images and not Path(options.images).is_dir():
        raise ValueError('指定图片目录不存在，请清空该设置或选择正确目录')
    # Spine --update 会安装缺失版本；接入端只允许使用已有缓存。
    cache = Path(updates) if updates else Path.home()/'Spine/updates'
    versions = {'4.3.26', targets[options.target]['editor']}
    if options.target in ('4.0', '4.1', '4.2'):
        versions.add('3.8.99')
    missing = sorted(version for version in versions if not _cached_version_available(cache/version))
    if missing:
        raise ValueError('Spine 版本缓存缺失、为空或无法读取：'+ '、'.join(missing) +
                         '。请先在合法授权的 Spine 中安装对应版本；本工具不会自动下载')
    return BakeEnvironment(root, node, spine, targets, qualities, tuple(cache/version for version in versions))


def plan_jobs(paths, options, environment):
    if options.output_directory and not os.path.isabs(os.path.expandvars(options.output_directory)):
        raise ValueError('输出位置请填写完整路径，或留空在源工程旁生成新文件夹')
    sources, seen = [], set()
    for raw in paths:
        path = Path(raw).absolute()
        if path.suffix.casefold() != '.spine':
            raise ValueError('Spine 烘焙只支持 .spine 工程，请重新选择文件')
        if identity(path) not in seen:
            sources.append(path)
            seen.add(identity(path))
    if not 1 <= len(sources) <= 500:
        raise ValueError('请添加 1–500 个 Spine 工程')
    output_root = Path(os.path.expandvars(options.output_directory)).expanduser().absolute() if options.output_directory else None
    planned, jobs = set(), []
    for index, source in enumerate(sources):
        parent = output_root or source.parent
        stem = source.stem + '-baked' + options.target.replace('.', '')
        output = parent/(stem+'.spine')
        suffix = 2
        while (identity(output) in planned or any(os.path.lexists(path) for path in
                (output, output.with_suffix(''), Path(str(output)+'.report.json')))):
            output = parent/f'{stem}-{suffix}.spine'
            suffix += 1
            if suffix > 10000:
                raise ValueError('同名输出过多，请选择其他输出位置')
        planned.add(identity(output))
        arguments = dict(spine=str(environment.spine), version='4.3.26', target=options.target,
                         quality=options.quality, fps=options.fps, output=str(output),
                         compute='cpu', bundle=True, simplifyMode='bezier')
        if options.images:
            arguments['images'] = str(Path(options.images).absolute())
        jobs.append(dict(id=str(index), input=str(source), timeoutMs=options.timeout*1000, options=arguments))
    return jobs


def validated_result(job, state, result=None, error=None):
    if state == 'succeeded':
        expected = Path(job['options']['output'])
        root = expected.with_suffix('')
        output, report = root/'spine'/expected.name, root/'report.json'
        if (not isinstance(result, dict) or identity(result.get('output', '')) != identity(output)
                or identity(result.get('report', '')) != identity(report)
                or not isinstance(result.get('delivery'), dict) or result['delivery'].get('passed') is not True
                or not output.is_file() or output.stat().st_size == 0 or not report.is_file()):
            raise ValueError('后端成功状态的交付路径或校验记录不完整，结果未确认')
        return BakeFileResult(job['input'], 'success', result['output'],
                              str(Path(result['output']).parent.parent), result['report'])
    if state not in ('failed', 'cancelled'):
        raise ValueError('后端未返回此项的有效终态')
    message = error.get('message', '') if isinstance(error, dict) else str(error or '')
    return BakeFileResult(job['input'], state, error=message or ('已停止，未生成确认交付' if state == 'cancelled' else '烘焙失败'))


def run_bake_batch(paths, options, data_directory, cancel, progress=lambda event: None, environment=None):
    """保持控制管道；取消先走协议，清理完成后才交付批次结果。"""
    if cancel.is_set():
        return BakeBatchResult(tuple(BakeFileResult(str(p), 'cancelled', error='未开始') for p in paths), '')
    environment = environment or resolve_environment(options)
    jobs = plan_jobs(paths, options, environment)
    folder = Path(data_directory)/'SpineBake/jobs'/uuid.uuid4().hex
    folder.mkdir(parents=True)
    request = folder/'request.json'
    with request.open('x', encoding='utf-8') as stream:
        json.dump(dict(schemaVersion=1, jobs=jobs), stream, ensure_ascii=False, indent=2)
    # 先准备日志，磁盘/权限错误不能发生在控制器已启动但还没有清理保护时。
    log = (folder/'queue.log').open('wb')
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0)
    flags |= 0x4 if os.name == 'nt' else 0  # 专属 Job 在恢复运行前包含整个进程树。
    tree = None
    try:
        process = subprocess.Popen([str(environment.node), str(environment.root/'queue-cli.mjs'), str(request)],
                                   cwd=environment.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, shell=False, creationflags=flags)
        if os.name == 'nt':
            from spine_export import _WindowsJob
            # 宿主崩溃不直接杀控制器；保留 stdin EOF 的后端清理保障。
            tree = _WindowsJob(process, kill_on_close=False)
    except BaseException:
        if 'process' in locals() and process.poll() is None:
            process.kill()  # 初始化失败时，此进程还未恢复运行，没有启动工作子进程。
            process.wait(timeout=5)
        log.close()
        raise
    guard, finals, tails = threading.Lock(), {}, deque(maxlen=32)
    current = {'index': 0, 'message': '正在准备烘焙环境', 'fraction': 0}
    started = time.monotonic()
    callback_failed = threading.Event()
    dependency_failed = threading.Event()
    log_bytes = 0

    def emit(value):
        try:
            progress(value)
        except Exception:
            callback_failed.set()

    def append(text):
        nonlocal log_bytes
        raw = (str(text)+'\n').encode('utf-8', errors='replace')
        with guard:
            tails.append(raw[-2048:])
            if log_bytes < 2*1024*1024:
                part = raw[:2*1024*1024-log_bytes]
                try:
                    log.write(part)
                    log.flush()
                    log_bytes += len(part)
                except (OSError, ValueError):
                    pass

    def event(data):
        if not isinstance(data, dict):
            return
        key = str(data.get('id', ''))
        if not key.isdigit() or int(key) >= len(jobs):
            return
        index, kind = int(key), data.get('type')
        message = ''
        if kind == 'job_started':
            message = '准备工程'
        elif kind == 'progress':
            detail = data.get('progress') or {}
            if not isinstance(detail, dict):
                return
            message = STAGES.get(detail.get('stage'), '处理中')
            parts = [str(detail[name])[:160] for name in ('skeleton', 'animation') if detail.get(name)]
            if parts:
                message += ' · ' + ' / '.join(parts)
            complete, total = detail.get('completed'), detail.get('total')
            if (detail.get('unit') in ('frames', 'bones') and isinstance(complete, int)
                    and isinstance(total, int) and total > 0 and 0 <= complete <= total):
                message += f' · {complete}/{total} ' + ('帧' if detail['unit'] == 'frames' else '骨骼')
        elif kind in ('verifying', 'stopping'):
            message = '核对交付文件' if kind == 'verifying' else '正在停止并清理任务'
        elif kind == 'log':
            append(data.get('text', ''))
        elif kind == 'job_finished':
            try:
                item = validated_result(jobs[index], data.get('state'), data.get('result'), data.get('error'))
            except (ValueError, OSError) as exc:
                item = BakeFileResult(jobs[index]['input'], 'failed', error=str(exc))
            with guard:
                finals[index] = item
                current.update(index=index, message=item.error or '此项处理结束', fraction=1)
            if item.status == 'failed' and any(not _cached_version_available(path) for path in environment.cached_versions):
                dependency_failed.set()
                try:
                    process.stdin.write(b'cancel\n')
                    process.stdin.flush()
                except (OSError, ValueError):
                    pass
            emit(dict(index=index, status=item.status, result=item, fraction=1, message=item.error or '烘焙完成'))
        if message:
            with guard:
                current.update(index=index, message=message, fraction=0)
            emit(dict(index=index, message=message, fraction=0, elapsed=time.monotonic()-started))

    def drain(stream, structured):
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        buffer = ''
        def line(value):
            if structured and value.startswith(PREFIX):
                try:
                    event(json.loads(value[len(PREFIX):]))
                except (ValueError, TypeError, KeyError, OSError) as exc:
                    append('任务状态无法解析：'+str(exc))
            else:
                append(value)
        try:
            while block := stream.read1(4096):
                buffer += decoder.decode(block)
                while '\n' in buffer:
                    value, buffer = buffer.split('\n', 1)
                    line(value.rstrip('\r'))
                if len(buffer) > 4*1024*1024:
                    append('超长状态行已截断，最终结果以任务记录为准')
                    buffer = ''
            buffer += decoder.decode(b'', final=True)
            if buffer:
                line(buffer)
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=drain, args=(stream, structured), daemon=True)
               for stream, structured in ((process.stdout, True), (process.stderr, False))]
    stop_started, last_heartbeat, forced, cleanup_pending = None, 0.0, False, False
    try:
        for reader in readers:
            reader.start()
        while process.poll() is None:
            now = time.monotonic()
            if (cancel.is_set() or callback_failed.is_set() or dependency_failed.is_set()) and stop_started is None:
                stop_started = now
                try:
                    process.stdin.write(b'cancel\n')
                    process.stdin.flush()
                except (OSError, ValueError):
                    close_input(process)  # EOF 也由后端负责停止和清理。
            if stop_started is not None and now-stop_started > 30:
                forced = True
                cleanup_pending = not stop_controller(process, tree, cooperative=0)
                break
            if now-last_heartbeat > 1:
                with guard:
                    value = dict(current)
                value['elapsed'] = now-started
                value['message'] += f' · 已用 {int(now-started)} 秒'
                emit(value)
                last_heartbeat = now
            time.sleep(.1)
    finally:
        if process.poll() is None and not cleanup_pending:
            cleanup_pending = not stop_controller(process, tree)
        if process.poll() is not None and tree:
            # 控制器异常退出也不能把仍存活的孙进程遗留在后台。
            # 正常终态之后才清空本次 Job；宿主失联时仍保留 EOF 合作清理路径。
            try:
                tree.terminate()
                deadline=time.monotonic()+5
                while tree.active_processes() and time.monotonic()<deadline:
                    time.sleep(.05)
                cleanup_pending=bool(tree.active_processes())
            except OSError:
                cleanup_pending=True
        if cleanup_pending:
            with _cleanup_guard:
                _pending_cleanup.append((process,tree))
        close_input(process)
        for reader in readers:
            if reader.ident:
                reader.join(timeout=5)
        if not cleanup_pending:
            process.stdout.close()
            process.stderr.close()
        log.close()
        if tree and not cleanup_pending:
            tree.close()
    controller_error = ''
    try:
        summary = read_json(folder/'results.json')
        if not isinstance(summary, dict):
            raise ValueError('任务记录格式无效，结果未确认')
        records = summary.get('jobs')
        if (summary.get('schemaVersion') != 1 or summary.get('finished') is not True
                or summary.get('ownerPid') != process.pid or not isinstance(records, list)
                or len(records) != len(jobs) or not all(isinstance(row,dict) for row in records)
                or {str(row.get('id')) for row in records} != {job['id'] for job in jobs}):
            raise ValueError('任务终态未确认，请保留任务目录检查或重新添加工程')
        by_id = {str(row['id']): row for row in records}
        for index, job in enumerate(jobs):
            row = by_id[job['id']]
            if identity(row.get('input', '')) != identity(job['input']):
                raise ValueError('返回的工程与当前队列不一致')
            final = validated_result(job, row.get('state'), row.get('result'), row.get('error'))
            # 成功必须同时收到逐项终态；不能只凭磁盘上出现文件或进度到 100%。
            if final.status == 'success' and finals.get(index) != final:
                raise ValueError('此项没有匹配的成功终态，结果未确认')
            finals[index] = final
        failed = sum(item.status == 'failed' for item in finals.values())
        cancelled = sum(item.status == 'cancelled' for item in finals.values())
        expected_code = 1 if failed or summary.get('error') else 130 if cancelled else 0
        if process.returncode != expected_code or summary.get('error'):
            raise ValueError('控制器退出状态未能确认；已结束项目保留，未确认项目请检查任务记录')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        with guard:
            tail = b''.join(tails).decode('utf-8', errors='replace')[-2000:]
        controller_error = str(exc) + ('\n'+tail if tail else '') + '\n任务记录：'+str(request)
    if forced or callback_failed.is_set() or cleanup_pending:
        controller_error = ('任务清理异常，结果未完全确认' if forced else '状态回调失败，队列已停止')+'\n'+str(request)
        if cleanup_pending:
            controller_error = '后台进程停止未确认，已禁用再次开始；请保留任务记录等待清理\n'+str(request)
    if dependency_failed.is_set():
        controller_error = '编辑器版本缓存已失效，已停止后续任务；请先恢复已有版本，不会自动重试\n'+str(request)
    stopped = cancel.is_set() or callback_failed.is_set() or dependency_failed.is_set()
    for index, job in enumerate(jobs):
        if index not in finals:
            finals[index] = BakeFileResult(job['input'], 'cancelled' if stopped else 'failed',
                                          error='未确认完成；'+('任务已停止' if stopped else controller_error))
    return BakeBatchResult(tuple(finals[index] for index in range(len(jobs))), str(request), controller_error, cleanup_pending)
