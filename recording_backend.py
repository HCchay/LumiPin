"""通过真实无损编解码探测选择录屏后端，并按“程序 + 编码器”持久缓存兼容性结果。

探测固定使用 PROBE_SIZE，与录制尺寸无关；实际尺寸能否用硬件编码由录制首段启动确认，
起不来时缓存自动改用 FFV1 并把硬件结果记为暂时失败。
只有 FFmpeg 实际运行后报出编码器或驱动不支持、或试编码像素不一致时才按确定性失败缓存一天；
没有权限、临时目录不可用等运行环境问题不写缓存，下次录制直接重试。
"""
from dataclasses import dataclass
from pathlib import Path
import json
import logging
import os
import tempfile
import threading
import time
from PIL import Image
from recording_encoded import EncodedFrameStore, EncoderProcessError, encoder_candidates
from task_control import check_cancelled, TaskCancelled

_LOG = logging.getLogger(__name__)
CACHE_ENV = 'LUMIPIN_RECORDING_ENCODER_CACHE'
CACHE_PATH = Path(__file__).resolve().with_name('userdata')/'recording_encoder_cache.json'
CACHE_VERSION = 1
SUCCESS_TTL = 7*24*3600    # 成功：程序文件不变时一周内不再试编码
FAILURE_TTL = 24*3600      # 确定性失败（编码器实际报出不支持、试编码像素不一致）：一天后再试
TRANSIENT_TTL = 10*60      # 暂时失败（会话占满、超时、原因不明的退出）：十分钟后再试
MEMORY_TTL = 60*60         # 显存不足：通常要等占用显存的程序退出，一小时后再试
NVENC_MAX_SIDE = 4096      # H.264 NVENC 单边尺寸上限，超过时直接用软件编码
PROBE_SIZE = (257, 145)    # 固定奇数尺寸，覆盖补边、裁剪和预热帧跳过
_MEMORY_HINTS = ('out of memory', 'out_of_memory', '显存不足')
_TRANSIENT_HINTS = _MEMORY_HINTS + ('incompatible client key', 'timed out', 'timeout', '超时', 'busy')
# FFmpeg 非零退出且报错含这些特征时才算确定性失败（按编码器区分），其余退出按暂时失败处理。
# 不能只看 'nvenc' 或 'OpenEncodeSessionEx'：FFmpeg 每行报错都带“[h264_nvenc @ …]”前缀，
# 会话打开失败也既有“设备不支持”，也有“generic error”这类原因不明的情况。
# 编码器以 -v error 运行，能力不足的警告不会打印，FFmpeg 只在最后报“No capable devices found”。
_DETERMINISTIC_HINTS = {
    'nvenc': ('cannot load', 'driver does not support', 'minimum required nvidia driver',
              'capable device', 'unsupported device', 'no encode device', "doesn't support",
              'lossless encoding not supported', 'yuv444p not supported', 'codec not supported',
              'invalid param', 'unsupported param', 'invalid version',
              'unknown encoder', 'not found for output stream'),
    'ffv1': ('unknown encoder', 'not found for output stream'),
}
# 报错里带这些字样说明驱动内部出错、原因不明；即使随后出现“No capable devices found”也只按暂时失败处理。
_UNCERTAIN_HINTS = ('generic error', 'unknown error')
_MAX_ENTRIES = 64
_MEMORY = {}               # {缓存文件路径: {键: 条目}}，避免每次录制都读文件
_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class EncoderChoice:
    executable: str
    codec: str
    note: str = ''


def cache_path():
    """测试或便携部署可用环境变量指定缓存文件。"""
    return Path(os.environ.get(CACHE_ENV) or CACHE_PATH)


def _program_key(executable, codec):
    """程序被替换或升级后路径、大小或修改时间会变化，旧结果自然失效。"""
    path = Path(executable).resolve()
    stat = path.stat()
    return f'{os.path.normcase(str(path))}|{stat.st_size}|{stat.st_mtime_ns}|{codec}'


def _valid(entry, now):
    try:
        return (isinstance(entry, dict) and isinstance(entry.get('ok'), bool)
                and float(entry['checked']) <= now+60 and now < float(entry['expires']))
    except (KeyError, TypeError, ValueError):
        return False


def _load(path):
    try:
        with open(path, 'r', encoding='utf-8') as file:
            data = json.load(file)
        if isinstance(data, dict) and data.get('version') == CACHE_VERSION and isinstance(data.get('entries'), dict):
            return data['entries']
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=path.name+'.', suffix='.tmp', dir=path.parent)
    try:
        with open(handle, 'w', encoding='utf-8') as file:
            json.dump({'version': CACHE_VERSION, 'entries': entries}, file, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _lookup(key):
    # 内存里已有的条目不再回读文件，跨进程写入也不加文件锁：按单实例运行设计。
    # 同时运行多个实例时，最多是各自多试编码一次或沿用稍旧的结果，不影响录制本身。
    now = time.time()
    path = cache_path()
    with _CACHE_LOCK:
        memory = _MEMORY.setdefault(str(path), {})
        entry = memory.get(key)
        if entry is None:
            entry = _load(path).get(key)
        if not _valid(entry, now):
            memory.pop(key, None)
            return None
        memory[key] = entry
        return entry


def _failure_ttl(error, transient=None):
    """失败结果的缓存时长：确定性失败一天，暂时失败十分钟，其中显存不足一小时。

    transient 为 None 时按报错文字判断是否暂时失败。
    """
    text = (error or '').lower()
    if transient is None:
        transient = any(hint in text for hint in _TRANSIENT_HINTS)
    if not transient:
        return FAILURE_TTL
    return MEMORY_TTL if any(hint in text for hint in _MEMORY_HINTS) else TRANSIENT_TTL


def _remember(key, error='', transient=None, ttl=None):
    """记录探测结果；写文件失败只影响下次启动是否重新试编码。

    成功固定缓存 SUCCESS_TTL；失败时可直接指定 ttl，否则由 _failure_ttl 按报错判断。
    """
    now = time.time()
    if not error:
        ttl = SUCCESS_TTL
    elif ttl is None:
        ttl = _failure_ttl(error, transient)
    entry = {'ok': not error, 'error': error[-400:], 'checked': now, 'expires': now+ttl}
    path = cache_path()
    with _CACHE_LOCK:
        _MEMORY.setdefault(str(path), {})[key] = entry
        entries = {name: value for name, value in _load(path).items() if _valid(value, now)}
        entries[key] = entry
        for name in sorted(entries, key=lambda name: float(entries[name]['checked']))[:max(0, len(entries)-_MAX_ENTRIES)]:
            entries.pop(name)
        try:
            _save(path, entries)
        except OSError as exc:
            _LOG.info('录屏编码器兼容性缓存写入失败：%s', exc)
    return entry


def _forget(key):
    path = cache_path()
    with _CACHE_LOCK:
        _MEMORY.get(str(path), {}).pop(key, None)
        entries = _load(path)
        if entries.pop(key, None) is not None:
            try:
                _save(path, entries)
            except OSError as exc:
                _LOG.info('录屏编码器兼容性缓存写入失败：%s', exc)


class ProbeMismatch(OSError):
    """试编码读回的像素与写入的不一致：编码器或驱动确实不能无损编码。"""


def _probe_failure_ttl(exc, codec):
    """试编码失败的缓存时长；返回 None 表示不写缓存。

    只有两种情况按确定性失败缓存一天：FFmpeg 实际运行后非零退出、且报错里有该编码器
    或驱动不支持的特征；以及试编码读回的像素不一致。超时、显存不足、会话占满按暂时失败记录，
    FFmpeg 非零退出但看不出原因的、或报错里带 generic error / unknown error 的，也按暂时失败记录。
    编码器进程以外的异常（没有权限、被安全软件占用、临时目录不可写或空间不足、作业对象失败、
    缺少解码模块、读不回视频等）多来自运行环境，环境恢复后应当马上可用；
    记一天会让硬件编码长期用不上，这时缓存目录也可能写不进去，所以不写缓存，下次录制直接重试。
    """
    if isinstance(exc, ProbeMismatch):
        return FAILURE_TTL
    if not isinstance(exc, EncoderProcessError):
        return None
    text = f'{exc}\n{exc.stderr}'.lower()
    if exc.timed_out or any(hint in text for hint in _TRANSIENT_HINTS):
        return _failure_ttl(text, True)
    stderr = exc.stderr.lower()
    if (exc.returncode and any(hint in stderr for hint in _DETERMINISTIC_HINTS.get(codec, ()))
            and not any(hint in stderr for hint in _UNCERTAIN_HINTS)):
        return FAILURE_TTL
    return TRANSIENT_TTL


def _probe(executable, codec, size, fps, cancel, timeout):
    """与录制共用参数和解码器，包含预热帧、颜色范围、奇数尺寸和回跳校验。"""
    check_cancelled(cancel)
    store = EncodedFrameStore(reserve_bytes=0,segment_frames=2,ffmpeg=executable,
                              codec=codec,fps=fps,io_timeout=timeout,double_buffer=False,
                              start_timeout=timeout,confirm_start=False,hardware_fallback=False)
    stopped = threading.Event()
    def watch_cancel():
        while not stopped.wait(.025):
            if cancel is not None and cancel.is_set():
                store.interrupt()
    watcher = threading.Thread(target=watch_cancel,name='LumiEncoderProbeCancel',daemon=True)
    watcher.start()
    try:
        width,height = size
        row = bytes((index*73+13) % 256 for index in range(width*3))
        first = Image.frombytes('RGB',size,row*height)
        second = first.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        for frame in (first,second):
            check_cancelled(cancel)
            store.append(frame)
        store.finish()
        for index,expected in ((1,second),(0,first)):
            check_cancelled(cancel)
            actual=store[index]
            if actual.size != size or actual.tobytes() != expected.tobytes():
                raise ProbeMismatch('试编码后像素不一致')
    finally:
        stopped.set()
        watcher.join(.2)
        store.close()


def _attempt(key, executable, codec, fps, cancel, timeout):
    """实际试编码一次并按失败类型写缓存，返回报错文字，成功时为空。"""
    try:
        _probe(executable,codec,PROBE_SIZE,fps,cancel,timeout)
    except TaskCancelled:
        raise
    except Exception as exc:
        check_cancelled(cancel)
        error=str(exc) or type(exc).__name__
        ttl=_probe_failure_ttl(exc,codec)
        if ttl is None:
            _LOG.info('录屏编码器试编码失败（运行环境问题，不写缓存）：%s，%s，%s',codec,executable,error)
        else:
            _remember(key,error,ttl=ttl)
        return error
    _remember(key)
    return ''


def choose_encoder(size, fps=30, *, cancel=None, candidates=None, prefer_hardware=True, timeout=3):
    """在后台调用；硬件不可用时探测软件无损编码，所有候选失败则明确报错。

    缓存中的失败结果先跳过；没有任何可用组合时，忽略失败缓存把跳过的组合按原顺序再试一次，
    避免过时的失败记录让录屏完全无法使用。
    """
    size=tuple(map(int,size))
    if len(size)!=2 or min(size)<=0:
        raise ValueError('录屏尺寸无效')
    candidates=list(encoder_candidates() if candidates is None else candidates)
    oversized=max(size)>NVENC_MAX_SIDE
    codecs=('nvenc','ffv1') if prefer_hardware and not oversized else ('ffv1',)
    failures=[]
    skipped=[]  # 因缓存的失败结果跳过的组合：(键, 程序, 编码器)
    def chosen(executable, codec):
        check_cancelled(cancel)
        note=''
        if codec=='ffv1' and prefer_hardware:
            note=('画面超过硬件编码尺寸上限，已使用软件无损编码' if oversized
                  else '硬件不可用，已使用软件无损编码')
        _LOG.info('录屏后端：%s，程序：%s，%s',codec,executable,note)
        return EncoderChoice(str(executable),codec,note)
    for codec in codecs:
        for executable in candidates:
            check_cancelled(cancel)
            try:
                key=_program_key(executable,codec)
                cached=_lookup(key)
                if cached is None:
                    error=_attempt(key,executable,codec,fps,cancel,timeout)
                elif cached['ok']:
                    error=''
                else:
                    error=cached.get('error') or '试编码失败'
                    skipped.append((key,executable,codec))
                if error:
                    failures.append(f'{codec}: {error[-240:]}')
                    continue
                return chosen(executable,codec)
            except TaskCancelled:
                raise
            except (OSError,ValueError) as exc:
                failures.append(str(exc)[-240:])
    if skipped:
        _LOG.info('没有可用的录屏编码器，忽略失败缓存重新试编码 %d 个组合',len(skipped))
        for key,executable,codec in skipped:
            check_cancelled(cancel)
            error=_attempt(key,executable,codec,fps,cancel,timeout)
            if error:
                failures.append(f'{codec}: {error[-240:]}')
                continue
            return chosen(executable,codec)
    raise OSError('没有可用的无损录屏编码器：'+('; '.join(failures[-2:]) or '请安装 imageio-ffmpeg 依赖'))


def prepare_recording_store(store, size, cancel=None):
    """选择编码器并在开始采集前启动首个片段；硬件首段起不来时由缓存自动改用 FFV1。"""
    prefer_hardware=os.environ.get('LUMIPIN_SOFTWARE_RECORDING')!='1'
    choice=choose_encoder(size,store.fps,cancel=cancel,prefer_hardware=prefer_hardware)
    store.configure_encoder(choice.executable,choice.codec)
    hardware_key=None
    if choice.codec=='nvenc':
        try:
            hardware_key=_program_key(choice.executable,'nvenc')
        except OSError:
            pass
    if hasattr(store,'on_hardware_failure'):
        # 录制中硬件片段起不来多为会话占满或驱动重置，按暂时失败记录：显存不足一小时后再试，其他十分钟。
        store.on_hardware_failure=((lambda reason: _remember(hardware_key,reason,transient=True))
                                   if hardware_key else None)
    prestart=getattr(store,'prestart',None)
    if prestart is not None:
        try:
            prestart(size,cancel)
        except TaskCancelled:
            raise
        except Exception as exc:
            # 停止后被中断的编码器会报“已退出”，按取消处理，不改动缓存。
            check_cancelled(cancel)
            # 软件编码也起不来时缓存结果可能已过时，下次重新试编码；
            # 选的是硬件编码时硬件和软件两条记录一起清掉。
            for codec in (('nvenc','ffv1') if choice.codec=='nvenc' else ('ffv1',)):
                try:
                    _forget(_program_key(choice.executable,codec))
                except OSError:
                    pass
            raise exc
    return choice
