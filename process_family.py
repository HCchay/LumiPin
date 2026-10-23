"""只读进程树：飞书/Lark 的剪贴板可由同一实例的辅助进程持有。"""
import ctypes
from ctypes import wintypes as w


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [('dwSize', w.DWORD), ('cntUsage', w.DWORD), ('th32ProcessID', w.DWORD),
                ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', w.DWORD),
                ('cntThreads', w.DWORD), ('th32ParentProcessID', w.DWORD),
                ('pcPriClassBase', w.LONG), ('dwFlags', w.DWORD), ('szExeFile', w.WCHAR*260)]


def process_snapshot():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    for name in ('Process32FirstW', 'Process32NextW'):
        fn = getattr(kernel, name)
        fn.argtypes, fn.restype = [w.HANDLE, ctypes.POINTER(PROCESSENTRY32W)], w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle in (None, ctypes.c_void_p(-1).value):
        return {}
    result = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while more:
            result[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile.casefold())
            more = kernel.Process32NextW(handle, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(handle)
    return result


def same_app_family(source_pid, owner_pid, executable, processes):
    def ancestors(pid):
        visited = set()
        while pid and pid not in visited:
            parent, name = processes.get(pid, (0, ''))
            if name != executable.casefold():
                break
            visited.add(pid)
            pid = parent
        return visited
    return bool(ancestors(source_pid) & ancestors(owner_pid))
