"""通过真实无损编解码探测选择录屏后端，并缓存短期兼容性结果。"""
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
import logging
import os
import threading
import time
from PIL import Image
from recording_encoded import EncodedFrameStore, encoder_candidates
from task_control import check_cancelled, TaskCancelled

_LOG = logging.getLogger(__name__)
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class EncoderChoice:
    executable: str
    codec: str
    note: str = ''


def _probe(executable, codec, size, fps, cancel, timeout):
    """与录制共用参数和解码器，包含颜色范围、奇数尺寸和回跳校验。"""
    check_cancelled(cancel)
    store = EncodedFrameStore(reserve_bytes=0,segment_frames=2,ffmpeg=executable,
                              codec=codec,fps=fps,io_timeout=timeout)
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
                raise OSError('试编码后像素不一致')
    finally:
        stopped.set()
        watcher.join(.2)
        store.close()


def choose_encoder(size, fps=30, *, cancel=None, candidates=None, prefer_hardware=True, timeout=3):
    """在后台调用；硬件不可用时探测软件无损编码，所有候选失败则明确报错。"""
    size=tuple(map(int,size))
    if len(size)!=2 or min(size)<=0:
        raise ValueError('录屏尺寸无效')
    candidates=list(encoder_candidates() if candidates is None else candidates)
    codecs=('nvenc','ffv1') if prefer_hardware else ('ffv1',)
    failures=[]
    for codec in codecs:
        for executable in candidates:
            check_cancelled(cancel)
            try:
                stat=Path(executable).stat()
                key=(str(Path(executable).resolve()),stat.st_mtime_ns,stat.st_size,size,float(fps),codec)
                with _CACHE_LOCK:
                    cached=_CACHE.get(key)
                    if cached is not None and cached[0]<time.monotonic():
                        _CACHE.pop(key,None);cached=None
                if cached is None:
                    error=''
                    try:
                        _probe(executable,codec,size,fps,cancel,timeout)
                    except TaskCancelled:
                        raise
                    except Exception as exc:
                        check_cancelled(cancel)
                        error=str(exc) or type(exc).__name__
                    with _CACHE_LOCK:
                        _CACHE[key]=(time.monotonic()+(30 if error else 300),error)
                        _CACHE.move_to_end(key)
                        while len(_CACHE)>32:_CACHE.popitem(last=False)
                else:
                    error=cached[1]
                if error:
                    failures.append(f'{codec}: {error[-240:]}')
                    continue
                check_cancelled(cancel)
                note='硬件不可用，已使用软件无损编码' if codec=='ffv1' and prefer_hardware else ''
                _LOG.info('录屏后端：%s，程序：%s，%s',codec,executable,note)
                return EncoderChoice(str(executable),codec,note)
            except TaskCancelled:
                raise
            except (OSError,ValueError) as exc:
                failures.append(str(exc)[-240:])
    raise OSError('没有可用的无损录屏编码器：'+('; '.join(failures[-2:]) or '请安装 imageio-ffmpeg 依赖'))


def prepare_recording_store(store, size, cancel=None):
    prefer_hardware=os.environ.get('LUMIPIN_SOFTWARE_RECORDING')!='1'
    choice=choose_encoder(size,store.fps,cancel=cancel,prefer_hardware=prefer_hardware)
    store.configure_encoder(choice.executable,choice.codec)
    return choice
