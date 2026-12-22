"""Photoshop 私有单次工作进程，不创建 Qt，不启动 Photoshop。"""
import ctypes
from ctypes import wintypes as w
import os
import sys
from types import SimpleNamespace

from ocr_protocol import encode_json, read_json, write_frame, MAX_HEADER_BYTES
# 只依赖协议常量模块，不把父进程侧的 photoshop_worker 监管代码拉进本进程。
from photoshop_protocol import (VERSION, ACTIONS, UNCERTAIN, PROBE, VerifiedPhotoshopFailure,
                                EXPORT_FORMATS, temporary_name, validate_place_sources)


class TargetWindow:
    def __init__(self):
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        for name, args, result in (
            ('OpenDesktopW', [w.LPCWSTR, w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            ('SetThreadDesktop', [w.HANDLE], w.BOOL),
            ('CloseDesktop', [w.HANDLE], w.BOOL),
            ('GetThreadDesktop', [w.DWORD], w.HANDLE),
            ('IsWindow', [w.HWND], w.BOOL),
            ('IsWindowEnabled', [w.HWND], w.BOOL),
            ('GetWindowThreadProcessId', [w.HWND, ctypes.POINTER(w.DWORD)], w.DWORD),
            ('GetForegroundWindow', [], w.HWND),
        ):
            fn = getattr(self.user, name)
            fn.argtypes, fn.restype = args, result
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetCurrentThreadId.argtypes, kernel.GetCurrentThreadId.restype = [], w.DWORD
        # 记下线程原桌面（此句柄无需关闭），结束时先切回再关闭新打开的桌面句柄。
        self.original = self.user.GetThreadDesktop(kernel.GetCurrentThreadId())
        # 必须先绑定真实桌面，再初始化 COM（COM 可能创建隐藏消息窗口）。
        self.desktop = self.user.OpenDesktopW('Default', 0, False, 0x01FF)
        if not self.desktop or not self.user.SetThreadDesktop(self.desktop):
            self.close()
            raise RuntimeError('无法连接当前桌面，未执行 Photoshop 动作')

    def close(self):
        """尽力切回原桌面并关闭本对象打开的桌面句柄；失败只写 stderr，进程退出时系统也会回收。"""
        desktop, self.desktop = self.desktop, None
        if not desktop:
            return
        try:
            if self.original:
                self.user.SetThreadDesktop(self.original)
            if not self.user.CloseDesktop(desktop):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception as exc:
            print(f'关闭桌面句柄失败：{exc}', file=sys.stderr)

    def valid(self, window):
        pid = w.DWORD()
        self.user.GetWindowThreadProcessId(window.hwnd, ctypes.byref(pid))
        return bool(self.user.IsWindow(window.hwnd) and pid.value == window.pid)

    def foreground(self):
        return int(self.user.GetForegroundWindow() or 0)

    def enabled(self, window):
        return bool(self.user.IsWindowEnabled(window.hwnd))


def serve(source, output):
    write_frame(output, encode_json({'ready': VERSION, 'pid': os.getpid()}))
    request = read_json(source, MAX_HEADER_BYTES)
    if (not isinstance(request, dict) or request.get('version') != VERSION
            or request.get('action') not in ACTIONS + (PROBE,) or not isinstance(request.get('id'), str)):
        raise ValueError('Photoshop 请求无效')
    identity = request.get('window')
    if (not isinstance(identity, dict) or identity.get('executable') != 'photoshop.exe'
            or any(type(identity.get(k)) is not int or identity[k] <= 0 for k in ('hwnd', 'pid'))):
        raise ValueError('Photoshop 来源窗口无效')
    temporary = None
    sources = validate_place_sources(request.get('sources')) if request['action'] == 'place_files' else None
    if request['action'] in EXPORT_FORMATS and 'temporary' in request:
        try:
            temporary = temporary_name(request['temporary'], request['action'])
        except ValueError as exc:
            raise ValueError('Photoshop 请求无效') from exc

    def send(payload):
        write_frame(output, encode_json(dict(id=request['id'], **payload)))

    last_phase = None

    def progress(phase):
        nonlocal last_phase
        last_phase = phase
        send(dict(type='phase', phase=phase))

    native = None
    try:
        native = TargetWindow()
        if request['action'] == PROBE:
            from photoshop_actions import probe_photoshop
            progress('executing')
            result = probe_photoshop()
        else:
            from photoshop_actions import run_photoshop_action
            extra = {}
            if sources is not None:
                extra['sources'] = sources
            if temporary is not None:
                # 临时文件一创建就告知父进程：执行状态未确认时由父进程负责延迟清理。
                extra = dict(temporary_name=temporary,
                             on_temporary=lambda path: send(dict(type='temporary', path=str(path))))
            result = run_photoshop_action(request['action'], SimpleNamespace(**identity), native, None,
                                          progress=progress, **extra)
        send(dict(type='result', ok=True, message=result))
    except Exception as exc:
        # 发生在执行阶段且无法确认回滚的错误，需要由父进程在下次写操作前探测。
        message = str(exc)[:2000]
        uncertain = (last_phase == 'executing' and request['action'] != PROBE
                     and not isinstance(exc, VerifiedPhotoshopFailure))
        if uncertain and not message.endswith(UNCERTAIN):
            message += '。' + UNCERTAIN
        send(dict(type='result', ok=False, message=message, uncertain=uncertain))
    finally:
        if native is not None:
            native.close()


def main():
    source = sys.stdin.buffer
    with os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0) as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        sys.stdout = sys.stderr
        serve(source, output)


if __name__ == '__main__':
    main()
