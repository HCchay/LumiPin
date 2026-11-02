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
    """枚举真正的 adapter/output 索引及物理坐标，不把屏幕名称编号当输出索引。"""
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
    previous=dpi(ctypes.c_void_p(-4))
    factory=ctypes.c_void_p()
    outputs=[]
    try:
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

import subprocess
import threading
import time
from PIL import Image
from task_control import TaskCancelled


class DdaStream:
    """DDA 子进程只保留最新一帧；close 不在界面线程等待读取完成。"""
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
            buffer=bytearray(self.area.size[0]*self.area.size[1]*4)
            view=memoryview(buffer)
            while not self._closed.is_set():
                position=0
                while position<len(buffer) and not self._closed.is_set():
                    count=process.stdout.readinto(view[position:])
                    if not count:raise OSError('DDA 采集进程已退出或画面不完整')
                    position+=count
                if position==len(buffer) and not self._closed.is_set():
                    with self._condition:
                        self._latest=bytes(buffer)
                        self._version+=1
                        self._condition.notify_all()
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

    def read(self):
        with self._condition:
            if self._closed.is_set():raise TaskCancelled()
            if self._thread is None:
                self._thread=threading.Thread(target=self._run,name='LumiDdaCapture',daemon=True)
                self._thread.start()
            deadline=time.monotonic()+self.timeout
            while self._version==self._consumed:
                if self._closed.is_set():raise TaskCancelled()
                if self._done.is_set():
                    detail=self._stderr.decode('utf-8','replace')[-1000:]
                    raise OSError((self._error or 'DDA 未返回画面')+(': '+detail if detail else ''))
                remaining=deadline-time.monotonic()
                if remaining<=0:
                    self.close()
                    raise TimeoutError('DDA 采集等待画面超时')
                self._condition.wait(remaining)
            if self._closed.is_set():raise TaskCancelled()
            payload=self._latest
            self._consumed=self._version
        return Image.frombytes('RGB',self.area.size,payload,'raw','BGRX')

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
    """每次录制最多启动一次 DDA；异常后本次录制持续走 GDI，避免反复抢占显卡。"""
    def __init__(self, rectangle, fps, fallback, *, outputs=None, ffmpeg=None, timeout=3):
        self.rectangle=tuple(map(int,rectangle))
        select_output(self.rectangle,[])
        self.fps=fps
        self.fallback=fallback
        self.outputs=outputs
        self.ffmpeg=ffmpeg
        self.timeout=timeout
        self.backend='pending'
        self.fallback_reason=''
        self._closed=threading.Event()
        self._lock=threading.Lock()
        self._initialized=False
        self._stream=None
        self._streams=[]

    def _initialize(self):
        self._initialized=True
        if os.environ.get('LUMIPIN_GDI_RECORDING')=='1':
            self.backend='gdi'
            return
        try:
            outputs=desktop_outputs() if self.outputs is None else self.outputs
            area=select_output(self.rectangle,outputs)
            if area is None:
                self.backend='gdi'
                self.fallback_reason='选区跨屏、屏幕旋转或无匹配的 DXGI 输出'
                return
            from recording_encoded import find_ffmpeg
            executable=self.ffmpeg or find_ffmpeg()
            if not executable:raise OSError('找不到 DDA 采集程序')
            stream=DdaStream(executable,area,self.fps,self.timeout)
            with self._lock:
                if self._closed.is_set():
                    stream.close()
                    raise TaskCancelled()
                self._stream=stream
                self._streams.append(stream)
            self.backend='dda'
        except TaskCancelled:
            raise
        except Exception as exc:
            self._fallback(exc)

    def _fallback(self, error):
        import logging
        with self._lock:
            stream,self._stream=self._stream,None
        if stream:stream.close()
        self.backend='gdi'
        self.fallback_reason=str(error) or type(error).__name__
        logging.getLogger(__name__).info('DDA 不可用，本次录制切回 GDI：%s',self.fallback_reason)

    def __call__(self):
        if self._closed.is_set():raise TaskCancelled()
        if not self._initialized:self._initialize()
        if self._closed.is_set():raise TaskCancelled()
        stream=self._stream
        if stream:
            try:
                return stream.read()
            except TaskCancelled:
                raise
            except (OSError,ValueError) as exc:
                self._fallback(exc)
        if self._closed.is_set():raise TaskCancelled()
        image=self.fallback(*self.rectangle)
        if self._closed.is_set():raise TaskCancelled()
        return image

    def close(self):
        self._closed.set()
        with self._lock:streams=tuple(self._streams)
        for stream in streams:stream.close()

    def wait(self, timeout=None):
        deadline=None if timeout is None else time.monotonic()+timeout
        with self._lock:streams=tuple(self._streams)
        return all(stream.wait(None if deadline is None else max(0,deadline-time.monotonic())) for stream in streams)
