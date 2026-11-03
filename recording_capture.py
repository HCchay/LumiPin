"""后台桌面采集：按 DXGI 输出定位 DDA，跨屏或不可用时退回 GDI。"""
from dataclasses import dataclass
import ctypes
import os
import uuid


@dataclass(frozen=True)
class DesktopOutput:
    adapter: int
    index: int
    name: str
    bounds: tuple
    rotation: int = 1


@dataclass(frozen=True)
class CaptureArea:
    output: DesktopOutput
    offset: tuple
    size: tuple


def select_output(rectangle, outputs):
    x,y,width,height=map(int,rectangle)
    if width<=0 or height<=0:
        raise ValueError('录制选区必须有正的宽高')
    for output in outputs:
        left,top,right,bottom=output.bounds
        if (output.rotation in (0,1) and left<=x and top<=y
                and x+width<=right and y+height<=bottom):
            return CaptureArea(output,(x-left,y-top),(width,height))
    return None


def desktop_outputs():
    """枚举真正的 adapter/output 索引及物理坐标，不把屏幕名称编号当输出索引。

    录制选区来自按显示器 DPI 感知（物理像素）的界面坐标；调用线程原本不是按显示器感知时，
    选区可能是系统缩放后的逻辑坐标，与 DXGI 物理坐标对不上，直接报错交给 GDI 采集。
    """
    if os.name!='nt':
        return []
    from ctypes import wintypes as w
    class GUID(ctypes.Structure):
        _fields_=[('a',ctypes.c_uint32),('b',ctypes.c_uint16),('c',ctypes.c_uint16),('d',ctypes.c_ubyte*8)]
    class DESC(ctypes.Structure):
        _fields_=[('name',w.WCHAR*32),('rect',w.RECT),('attached',w.BOOL),
                  ('rotation',ctypes.c_uint32),('monitor',w.HANDLE)]
    def call(pointer,slot,restype,args,*values):
        table=ctypes.cast(pointer,ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype,ctypes.c_void_p,*args)(table[slot])(pointer,*values)
    def release(pointer):
        if pointer:call(pointer,2,ctypes.c_ulong,())
    def check(code):
        if code<0:raise OSError(f'DXGI 枚举失败：0x{code & 0xffffffff:08x}')
    user=ctypes.WinDLL('user32',use_last_error=True)
    dpi=user.SetThreadDpiAwarenessContext
    dpi.argtypes=[ctypes.c_void_p];dpi.restype=ctypes.c_void_p
    previous=dpi(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not previous:
        # Windows 10 1607 还没有 V2（1703 起才有），改用 V1（-3）；两者的坐标同为物理像素。
        previous=dpi(ctypes.c_void_p(-3))
    factory=ctypes.c_void_p()
    outputs=[]
    try:
        awareness=user.GetAwarenessFromDpiAwarenessContext
        awareness.argtypes=[ctypes.c_void_p];awareness.restype=ctypes.c_int
        if not previous or awareness(previous)!=2:  # 2 = DPI_AWARENESS_PER_MONITOR_AWARE
            raise OSError('录制线程不是按显示器 DPI 感知，坐标可能与 DDA 不一致')
        guid=GUID.from_buffer_copy(uuid.UUID('770aae78-f26f-4dba-a829-253c83d1b387').bytes_le)
        create=ctypes.WinDLL('dxgi').CreateDXGIFactory1
        create.argtypes=[ctypes.POINTER(GUID),ctypes.POINTER(ctypes.c_void_p)]
        create.restype=ctypes.c_int32
        check(create(ctypes.byref(guid),ctypes.byref(factory)))
        adapter_index=0
        while True:
            adapter=ctypes.c_void_p()
            code=call(factory,12,ctypes.c_int32,(ctypes.c_uint,ctypes.POINTER(ctypes.c_void_p)),adapter_index,ctypes.byref(adapter))
            if code & 0xffffffff==0x887a0002:break
            check(code)
            try:
                output_index=0
                while True:
                    output=ctypes.c_void_p()
                    code=call(adapter,7,ctypes.c_int32,(ctypes.c_uint,ctypes.POINTER(ctypes.c_void_p)),output_index,ctypes.byref(output))
                    if code & 0xffffffff==0x887a0002:break
                    check(code)
                    try:
                        desc=DESC()
                        check(call(output,7,ctypes.c_int32,(ctypes.POINTER(DESC),),ctypes.byref(desc)))
                        if desc.attached:
                            rect=desc.rect
                            outputs.append(DesktopOutput(adapter_index,output_index,desc.name,
                                (rect.left,rect.top,rect.right,rect.bottom),desc.rotation))
                    finally:release(output)
                    output_index+=1
            finally:release(adapter)
            adapter_index+=1
        return outputs
    finally:
        release(factory)
        if previous:dpi(previous)

import logging
import subprocess
import threading
import time
from PIL import Image
from task_control import TaskCancelled

_LOG=logging.getLogger(__name__)


class DdaStream:
    """DDA 子进程只保留最新一帧；close 不在界面线程等待读取完成。

    读取线程在两块缓冲之间交换，不为每帧额外复制；消费者在锁内直接由最新缓冲生成图像。
    """
    def __init__(self, executable, area, fps=30, timeout=3):
        self.area=area
        self.timeout=max(.05,float(timeout))
        width,height=area.size
        x,y=area.offset
        rate=max(1,min(60,int(fps)))
        graph=(f'ddagrab=output_idx={area.output.index}:video_size={width}x{height}'
               f':offset_x={x}:offset_y={y}:framerate={rate}:draw_mouse=0:output_fmt=bgra:dup_frames=1'
               f',hwdownload,format=bgra,crop={width}:{height}:0:0:exact=1')
        self.command=[executable,'-hide_banner','-loglevel','error','-nostdin',
                      '-init_hw_device',f'd3d11va=desktop:{area.output.adapter}',
                      '-filter_hw_device','desktop','-filter_complex_threads','1',
                      '-filter_complex',graph,'-an','-c:v','rawvideo','-pix_fmt','bgra',
                      '-threads:v','1','-fps_mode','passthrough','-f','rawvideo','pipe:1']
        self._condition=threading.Condition()
        self._closed=threading.Event()
        self._done=threading.Event()
        self._thread=None
        self._process=None
        self._latest=None
        self._version=0
        self._consumed=0
        self._stderr=b''
        self._error=''

    def _drain_errors(self, pipe):
        try:
            while True:
                chunk=pipe.read(1024)
                if not chunk:break
                with self._condition:self._stderr=(self._stderr+chunk)[-4096:]
        except (OSError,ValueError):
            pass

    def _run(self):
        process=job=errors=None
        try:
            if self._closed.is_set():return
            flags=getattr(subprocess,'CREATE_NO_WINDOW',0) | (0x4 if os.name=='nt' else 0)
            startup=None
            if os.name=='nt':
                startup=subprocess.STARTUPINFO()
                startup.lpDesktop='winsta0\\default'
            process=subprocess.Popen(self.command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,bufsize=0,creationflags=flags,startupinfo=startup)
            self._process=process
            if os.name=='nt':
                from spine_export import _WindowsJob
                job=_WindowsJob(process)
            if self._closed.is_set():return
            errors=threading.Thread(target=self._drain_errors,args=(process.stderr,),daemon=True,
                                    name='LumiDdaErrors')
            errors.start()
            size=self.area.size[0]*self.area.size[1]*4
            fill=bytearray(size)
            while not self._closed.is_set():
                view=memoryview(fill)
                position=0
                while position<size and not self._closed.is_set():
                    count=process.stdout.readinto(view[position:])
                    if not count:raise OSError('DDA 采集进程已退出或画面不完整')
                    position+=count
                view.release()
                if position==size and not self._closed.is_set():
                    with self._condition:
                        spare,self._latest=self._latest,fill
                        self._version+=1
                        self._condition.notify_all()
                    # 消费者只在锁内读取最新缓冲，换下来的旧缓冲可直接复用。
                    fill=spare if spare is not None else bytearray(size)
        except Exception as exc:
            with self._condition:
                self._error=str(exc) or type(exc).__name__
        finally:
            if job:job.close()
            if process:
                if process.poll() is None:
                    try:process.kill()
                    except OSError:pass
                try:process.wait(timeout=2)
                except subprocess.TimeoutExpired:pass
                if errors:errors.join(1)
                for pipe in (process.stdout,process.stderr,process.stdin):
                    if pipe and not pipe.closed:pipe.close()
            with self._condition:
                self._done.set()
                self._condition.notify_all()

    def _start_locked(self):
        if self._closed.is_set():raise TaskCancelled()
        if self._thread is None:
            self._thread=threading.Thread(target=self._run,name='LumiDdaCapture',daemon=True)
            self._thread.start()

    def start(self):
        """提前启动采集进程，不等待画面。"""
        with self._condition:
            self._start_locked()

    @property
    def finished(self):
        return self._done.is_set()

    def read(self, wait=None):
        """返回新画面。wait 为 None 时最多等 timeout，超时关闭采集并报错；
        指定 wait 时最多等 wait 秒，仍没有新画面返回 None，由调用方决定是否补帧。"""
        with self._condition:
            self._start_locked()
            deadline=time.monotonic()+(self.timeout if wait is None else max(0.0,float(wait)))
            while self._version==self._consumed:
                if self._closed.is_set():raise TaskCancelled()
                if self._done.is_set():
                    detail=self._stderr.decode('utf-8','replace')[-1000:]
                    raise OSError((self._error or 'DDA 未返回画面')+(': '+detail if detail else ''))
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    if wait is not None:return None
                    self.close()
                    raise TimeoutError('DDA 采集等待画面超时')
                self._condition.wait(remaining)
            if self._closed.is_set():raise TaskCancelled()
            self._consumed=self._version
            return Image.frombytes('RGB',self.area.size,self._latest,'raw','BGRX')

    def close(self):
        self._closed.set()
        with self._condition:
            self._latest=None
            self._condition.notify_all()
            if self._thread is None:self._done.set()
        process=self._process
        if process is not None and process.poll() is None:
            try:process.kill()
            except OSError:pass

    def wait(self, timeout=None):
        return self._done.wait(timeout)

class DesktopCapture:
    """优先用 DDA 采集。出过画面的 DDA 中断时先用 GDI 补帧，按退避间隔有限次重建；
    重建次数用完后改为每隔 SLOW_RETRY 秒低频再试一次，期间持续用 GDI；
    首次启动就失败时本次录制持续走 GDI，避免反复抢占显卡。"""
    RESTART_DELAYS=(.5,1.0,2.0)  # 第 n 次中断后等待多久重建 DDA；用完后改为低频重试
    SLOW_RETRY=20.0              # 重建次数用完后的重试间隔，期间用 GDI 采集
    HEALTHY_RESET=10.0           # DDA 连续正常这么久后再中断，重建次数重新计算
    FILL_AFTER=.35               # 这么久没有新画面时先用 GDI 补一帧，之后每次只等一帧的时间
    STALL_AFTER=1.5              # 这么久没有新画面判定 DDA 中断

    def __init__(self, rectangle, fps, fallback, *, outputs=None, ffmpeg=None, timeout=3):
        self.rectangle=tuple(map(int,rectangle))
        select_output(self.rectangle,[])
        self.fps=fps
        self.fallback=fallback
        self.outputs=outputs
        self.ffmpeg=ffmpeg  # 程序路径，或返回已验证编码程序路径的可调用对象
        self.timeout=timeout
        self.backend='pending'
        self.fallback_reason=''
        self.dda_restarts=0
        self.gdi_frames=0
        self._closed=threading.Event()
        self._lock=threading.Lock()
        self._initialized=False
        self._area=None
        self._executable=None
        self._stream=None   # 正在出画面的 DDA
        self._pending=None  # (重建中的 DDA, 启动时刻)，出首帧后转正
        self._streams=[]
        self._started_once=False
        self._failures=0
        self._retry_at=None
        self._healthy_since=0.0
        self._last_frame_at=0.0
        self._filling=False  # DDA 暂时没有新画面、正在用 GDI 补帧

    def _resolve_executable(self):
        executable=self.ffmpeg() if callable(self.ffmpeg) else self.ffmpeg
        if not executable:
            from recording_encoded import find_ffmpeg
            executable=find_ffmpeg()
        if not executable:raise OSError('找不到 DDA 采集程序')
        return executable

    def _spawn(self):
        stream=DdaStream(self._executable,self._area,self.fps,self.timeout)
        with self._lock:
            if self._closed.is_set():
                stream.close()
                raise TaskCancelled()
            self._streams=[item for item in self._streams if not item.finished]
            self._streams.append(stream)
        return stream

    def _initialize(self):
        self._initialized=True
        if os.environ.get('LUMIPIN_GDI_RECORDING')=='1':
            self.backend='gdi'
            return None
        try:
            outputs=desktop_outputs() if self.outputs is None else self.outputs
            area=select_output(self.rectangle,outputs)
            if area is None:
                self.backend='gdi'
                self.fallback_reason='选区跨屏、屏幕旋转或无匹配的 DXGI 输出'
                return None
            self._area,self._executable=area,self._resolve_executable()
            stream=self._spawn()
            self._stream=stream
            image=stream.read()
        except TaskCancelled:
            raise
        except Exception as exc:
            self._fail(exc)
            return None
        self._started_once=True
        self.backend='dda'
        self._healthy_since=self._last_frame_at=time.monotonic()
        return image

    def _fail(self, error):
        """关闭当前 DDA；出过画面时安排退避重建，否则本次录制改用 GDI。"""
        with self._lock:
            stream,self._stream=self._stream,None
            pending,self._pending=self._pending,None
        for item in (stream,pending[0] if pending else None):
            if item is not None:item.close()
        if self._closed.is_set():raise TaskCancelled()
        now=time.monotonic()
        if self._healthy_since and now-self._healthy_since>=self.HEALTHY_RESET:
            self._failures=0
        self._healthy_since=0.0
        self._filling=False
        self._failures+=1
        self.backend='gdi'
        self.fallback_reason=str(error) or type(error).__name__
        if self._started_once and self._failures<=len(self.RESTART_DELAYS):
            delay=self.RESTART_DELAYS[self._failures-1]
            self._retry_at=now+delay
            _LOG.info('DDA 中断，先用 GDI 补帧，%.1f 秒后重建：%s',delay,self.fallback_reason)
        elif self._started_once:
            # 出过画面的 DDA 多因全屏独占、锁屏或驱动重置中断，恢复后仍能接回，只是不再频繁重建。
            self._retry_at=now+self.SLOW_RETRY
            _LOG.info('DDA 多次重建仍中断，先用 GDI 录制，%.0f 秒后再试：%s',self.SLOW_RETRY,self.fallback_reason)
        else:
            self._retry_at=None
            _LOG.info('DDA 不可用，本次录制切回 GDI：%s',self.fallback_reason)

    def _restart(self):
        self._retry_at=None
        self.dda_restarts+=1
        try:
            # 中断常由分辨率、缩放或屏幕接入变化引起，重建前重新定位选区所在的输出。
            outputs=desktop_outputs() if self.outputs is None else self.outputs
            area=select_output(self.rectangle,outputs)
            if area is None:
                raise OSError('显示布局已变化，选区不在单个 DXGI 输出内')
            self._area=area
            stream=self._spawn()
            self._pending=(stream,time.monotonic())
            stream.start()
        except TaskCancelled:
            raise
        except Exception as exc:
            self._fail(exc)

    def _poll_pending(self):
        stream,started=self._pending
        try:
            image=stream.read(wait=0)
        except TaskCancelled:
            raise
        except (OSError,ValueError) as exc:
            self._fail(exc)
            return None
        now=time.monotonic()
        if image is None:
            if now-started>=self.timeout:
                self._fail(TimeoutError('DDA 重建后等待画面超时'))
            return None
        self._pending=None
        self._stream=stream
        self.backend='dda'
        self._healthy_since=self._last_frame_at=now
        return image

    def _read_active(self, stream):
        # 第一次补帧前等 FILL_AFTER；已经在补帧时每次只等一帧的时间，让 GDI 补帧跟上录制帧率，
        # 到 STALL_AFTER 仍没有新画面再判定中断。
        now=time.monotonic()
        wait=1/max(1,self.fps) if self._filling else self.FILL_AFTER
        wait=min(wait,max(0.0,self._last_frame_at+self.STALL_AFTER-now))
        try:
            image=stream.read(wait=wait)
        except TaskCancelled:
            raise
        except (OSError,ValueError) as exc:
            self._fail(exc)
            return None
        now=time.monotonic()
        if image is not None:
            self._last_frame_at=now
            self._filling=False
            return image
        if now-self._last_frame_at>=self.STALL_AFTER:
            self._fail(TimeoutError('DDA 采集等待画面超时'))
        else:
            self._filling=True
        return None

    def __call__(self):
        if self._closed.is_set():raise TaskCancelled()
        if not self._initialized:
            image=self._initialize()
            if image is not None:return image
        if self._closed.is_set():raise TaskCancelled()
        if self._stream is not None:
            image=self._read_active(self._stream)
            if image is not None:return image
        elif self._pending is not None:
            image=self._poll_pending()
            if image is not None:return image
        elif self._retry_at is not None and time.monotonic()>=self._retry_at:
            self._restart()  # 新进程出画面前先用 GDI
        if self._closed.is_set():raise TaskCancelled()
        image=self.fallback(*self.rectangle)
        if self._closed.is_set():raise TaskCancelled()
        if image is not None:self.gdi_frames+=1
        return image

    def close(self):
        self._closed.set()
        with self._lock:streams=tuple(self._streams)
        for stream in streams:stream.close()

    def wait(self, timeout=None):
        deadline=None if timeout is None else time.monotonic()+timeout
        with self._lock:streams=tuple(self._streams)
        return all(stream.wait(None if deadline is None else max(0,deadline-time.monotonic())) for stream in streams)
