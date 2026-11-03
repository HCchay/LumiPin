"""仅订阅前台切换；复用 Qt 消息循环，不建立轮询线程或拦截输入。"""
import ctypes
from ctypes import wintypes
from functools import partial
import logging
import threading
from PyQt5.QtCore import QObject, QThread, pyqtSignal

log=logging.getLogger(__name__)
WINEVENTPROC=ctypes.WINFUNCTYPE(None,wintypes.HANDLE,wintypes.DWORD,
    wintypes.HWND,wintypes.LONG,wintypes.LONG,wintypes.DWORD,wintypes.DWORD)
# 极少数系统卸载失败时仍保留回调，避免 Windows 调用已释放的 ctypes 地址。
_retained_callbacks=[]

class _HookState:
    """钩子句柄与回调的独立持有者：Qt 对象被连带销毁、未调用 close 时仍可据此卸载。"""
    __slots__=('user','proc','handle','owner','closed')

    def __init__(self):
        self.user=None;self.proc=None;self.handle=0;self.owner=0;self.closed=False

    def release(self,*_):
        self.closed=True
        handle,self.handle=self.handle,0
        if not handle:return
        try:
            # UnhookWinEvent 只能在安装钩子的线程调用；其他线程调用必然失败，直接保留回调。
            if threading.get_ident()!=self.owner:
                raise RuntimeError('前台事件只能在订阅线程卸载')
            if not self.user.UnhookWinEvent(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            _retained_callbacks.append((self.user,self.proc))
            log.warning('前台事件卸载失败，已停用回调',exc_info=True)

class ForegroundEvents(QObject):
    changed=pyqtSignal()
    failed=pyqtSignal()

    def __init__(self,parent=None):
        super().__init__(parent)
        self._state=_HookState()
        self._state.proc=WINEVENTPROC(self._on_event)
        # 兜底：父对象销毁时连带销毁本对象而没有调用 close，也要卸载钩子。
        # 用 partial 强引用状态对象，连接随发送者销毁自动断开。
        self.destroyed.connect(partial(_HookState.release,self._state))

    # 兼容既有调用与测试：句柄、关闭标记与回调均由状态对象持有。
    @property
    def _handle(self):return self._state.handle
    @property
    def _closed(self):return self._state.closed
    @property
    def _user(self):return self._state.user
    @property
    def _proc(self):return self._state.proc

    def start(self):
        state=self._state
        if state.closed:return False
        if state.handle:return True
        try:
            if QThread.currentThread()!=self.thread():
                raise RuntimeError('前台事件必须在所属 Qt 线程订阅')
            u=state.user=ctypes.WinDLL('user32',use_last_error=True)
            u.SetWinEventHook.argtypes=[wintypes.DWORD,wintypes.DWORD,wintypes.HMODULE,
                WINEVENTPROC,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD]
            u.SetWinEventHook.restype=wintypes.HANDLE
            u.UnhookWinEvent.argtypes=[wintypes.HANDLE]
            u.UnhookWinEvent.restype=wintypes.BOOL
            # EVENT_SYSTEM_FOREGROUND + WINEVENT_OUTOFCONTEXT。Qt 在当前线程抽取消息。
            state.owner=threading.get_ident()
            state.handle=int(u.SetWinEventHook(3,3,None,state.proc,0,0,0) or 0)
            if not state.handle:raise ctypes.WinError(ctypes.get_last_error())
            return True
        except Exception:
            log.warning('前台事件订阅失败，使用轮盘状态轮询',exc_info=True)
            self.failed.emit()
            return False

    def _on_event(self,hook,event,hwnd,obj,child,thread,time):
        if self._state.closed or event!=3 or not hwnd:return
        try:
            # 接收者排队合并处理；回调不查询进程、不访问剪贴板、不发送输入。
            self.changed.emit()
        except Exception:
            log.exception('前台事件通知失败')
            if not self._state.closed:
                try:self.failed.emit()
                except Exception:pass  # Qt 对象已销毁时不再通知

    def close(self):
        if self._state.closed:return
        self._state.release()

    def __del__(self):
        # 最后一道兜底：Python 对象被回收时仍有句柄，则卸载或保留回调，避免悬空地址。
        try:
            state=self.__dict__.get('_state')
            if state is not None and state.handle:
                state.release()
        except Exception:
            pass
