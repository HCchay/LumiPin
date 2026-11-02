"""仅订阅前台切换；复用 Qt 消息循环，不建立轮询线程或拦截输入。"""
import ctypes
from ctypes import wintypes
import logging
from PyQt5.QtCore import QObject, QThread, pyqtSignal

log=logging.getLogger(__name__)
WINEVENTPROC=ctypes.WINFUNCTYPE(None,wintypes.HANDLE,wintypes.DWORD,
    wintypes.HWND,wintypes.LONG,wintypes.LONG,wintypes.DWORD,wintypes.DWORD)
# 极少数系统卸载失败时仍保留回调，避免 Windows 调用已释放的 ctypes 地址。
_retained_callbacks=[]

class ForegroundEvents(QObject):
    changed=pyqtSignal()
    failed=pyqtSignal()

    def __init__(self,parent=None):
        super().__init__(parent)
        self._user=None
        self._handle=0
        self._closed=False
        self._proc=WINEVENTPROC(self._on_event)

    def start(self):
        if self._closed:return False
        if self._handle:return True
        try:
            if QThread.currentThread()!=self.thread():
                raise RuntimeError('前台事件必须在所属 Qt 线程订阅')
            u=self._user=ctypes.WinDLL('user32',use_last_error=True)
            u.SetWinEventHook.argtypes=[wintypes.DWORD,wintypes.DWORD,wintypes.HMODULE,
                WINEVENTPROC,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD]
            u.SetWinEventHook.restype=wintypes.HANDLE
            u.UnhookWinEvent.argtypes=[wintypes.HANDLE]
            u.UnhookWinEvent.restype=wintypes.BOOL
            # EVENT_SYSTEM_FOREGROUND + WINEVENT_OUTOFCONTEXT。Qt 在当前线程抽取消息。
            self._handle=int(u.SetWinEventHook(3,3,None,self._proc,0,0,0) or 0)
            if not self._handle:raise ctypes.WinError(ctypes.get_last_error())
            return True
        except Exception:
            log.warning('前台事件订阅失败，使用轮盘状态轮询',exc_info=True)
            self.failed.emit()
            return False

    def _on_event(self,hook,event,hwnd,obj,child,thread,time):
        if self._closed or event!=3 or not hwnd:return
        try:
            # 接收者排队合并处理；回调不查询进程、不访问剪贴板、不发送输入。
            self.changed.emit()
        except Exception:
            log.exception('前台事件通知失败')
            if not self._closed:self.failed.emit()

    def close(self):
        if self._closed:return
        self._closed=True
        handle,self._handle=self._handle,0
        if handle:
            try:
                if not self._user.UnhookWinEvent(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
            except Exception:
                _retained_callbacks.append((self._user,self._proc))
                log.warning('前台事件卸载失败，已停用回调',exc_info=True)
