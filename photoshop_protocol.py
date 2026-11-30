"""Photoshop 工作进程协议常量：父进程与 host 共用，不导入 Qt、COM 或父进程监管代码。"""
import re

VERSION = 1
UNCERTAIN = 'Photoshop 执行状态未确认；请先到 Photoshop 检查结果，避免重复操作。停止等待不代表 Photoshop 已停止执行。'
ACTIONS = ('clear_guides', 'export_png', 'place_psd', 'toggle_backdrop', 'rename_layers', 'import_shortcuts', 'export_shortcuts')
# 只读探测：上次结果未确认时，先确认 Photoshop 已能响应，再执行新的写操作。
PROBE = 'probe'
BUSY_MESSAGE = 'Photoshop 可能仍在执行上一次操作，请稍后再试，或先到 Photoshop 检查结果'
TEMPORARY_PREFIX = '.lumipin-png-'
_TOKEN = re.compile(r'[0-9a-f]{32}')


def temporary_name(token):
    """父进程生成的令牌 → PNG 临时文件名；令牌格式不对时拒绝，避免拼出任意路径。"""
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError('Photoshop 临时文件令牌无效')
    return f'{TEMPORARY_PREFIX}{token}.png'
