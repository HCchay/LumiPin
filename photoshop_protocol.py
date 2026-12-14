"""Photoshop 工作进程协议常量：父进程与 host 共用，不导入 Qt、COM 或父进程监管代码。"""
import re

VERSION = 1
UNCERTAIN = 'Photoshop 执行状态未确认；请先到 Photoshop 检查结果，避免重复操作。停止等待不代表 Photoshop 已停止执行。'
ACTIONS = ('clear_guides', 'export_png', 'place_psd', 'place_files', 'toggle_backdrop', 'remove_black',
           'rename_layers', 'convert_smart_object', 'rasterize_layers', 'import_shortcuts', 'export_shortcuts')
# 只读探测：上次结果未确认时，先确认 Photoshop 已能响应，再执行新的写操作。
PROBE = 'probe'
BUSY_MESSAGE = 'Photoshop 可能仍在执行上一次操作，请稍后再试，或先到 Photoshop 检查结果'
TEMPORARY_PREFIX = '.lumipin-png-'
_TOKEN = re.compile(r'[0-9a-f]{32}')


class VerifiedPhotoshopFailure(ValueError):
    """Photoshop 明确拒绝执行，或已确认撤回本次写入。"""


def validate_place_sources(sources):
    from pathlib import Path
    if (not isinstance(sources, (tuple, list)) or not 1 <= len(sources) <= 32
            or any(not isinstance(path, str) or not path or '\x00' in path
                   or len(path) > 32767 or not Path(path).is_absolute() for path in sources)
            or sum(len(path.encode('utf-8')) for path in sources) > 48000):
        raise ValueError('请选择 1～32 个图片文件；路径必须完整且总长度不能超过 48 KB')
    return tuple(dict.fromkeys(sources))


def temporary_name(token):
    """父进程生成的令牌 → PNG 临时文件名；令牌格式不对时拒绝，避免拼出任意路径。"""
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError('Photoshop 临时文件令牌无效')
    return f'{TEMPORARY_PREFIX}{token}.png'
