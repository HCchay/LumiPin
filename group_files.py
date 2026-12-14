"""在资源管理器当前目录内归拢文件和文件夹。"""
from dataclasses import dataclass
import os
from pathlib import Path

from task_control import TaskCancelled, check_cancelled


@dataclass(frozen=True)
class GroupFilesResult:
    message: str
    completed: bool = True


def _matches_entry(path, identity):
    try:
        return os.path.samestat(identity, path.lstat())
    except OSError:
        return False


def _restore_files(moved):
    unrestored = []
    for original, target, identity in reversed(moved):
        try:
            if _matches_entry(target, identity):
                target.rename(original)  # Windows 下若原位置已有新文件，会保留双方。
                continue
        except OSError:
            pass
        unrestored.append(original.name)
    return unrestored


def group_files(sources, cancel):
    paths = tuple(dict.fromkeys(Path(source) for source in sources))
    if len(paths) < 2:
        raise ValueError("请选中至少两个文件或文件夹")
    parent = paths[0].parent
    if any(not path.is_absolute() or path.parent != parent or path == parent for path in paths):
        raise ValueError("请选择同一目录下仍然存在的文件或文件夹")
    try:
        selected = [(path, path.lstat()) for path in paths]
    except OSError as exc:
        raise ValueError("选中项已移动或暂不可读取，请重新选择") from exc

    check_cancelled(cancel)
    for number in range(1, 10000):
        folder = parent / ("新建文件夹" if number == 1 else f"新建文件夹 ({number})")
        try:
            folder.mkdir()
        except FileExistsError:
            continue
        folder_identity = folder.lstat()
        break
    else:
        raise ValueError("无法找到可用的新文件夹名称")

    moved = []
    try:
        for path, identity in selected:
            check_cancelled(cancel)
            if not _matches_entry(folder, folder_identity):
                raise ValueError("新建的目标文件夹已移动或被替换")
            if not _matches_entry(path, identity):
                raise ValueError(f"选中项“{path.name}”已移动或被替换")
            target = folder / path.name
            path.rename(target)  # Windows 同卷移动，不覆盖目标。
            moved.append((path, target, identity))
        if not _matches_entry(folder, folder_identity):
            raise ValueError("新建的目标文件夹已移动或被替换")
        if any(not _matches_entry(target, identity) for _, target, identity in moved):
            raise ValueError("已有移动的文件或文件夹离开了目标目录")
    except Exception as exc:
        unrestored = _restore_files(moved)
        if unrestored:
            names = '、'.join(unrestored[:3])
            if len(unrestored) > 3:
                names += '等'
            return GroupFilesResult(
                f"移动中断，{len(unrestored)} 项未能移回（{names}）。请核对原目录和“{folder}”。",
                completed=False,
            )
        try:
            if _matches_entry(folder, folder_identity):
                folder.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            raise ValueError(f"移动未完成，已恢复原文件。无法清理“{folder}”。") from exc
        if isinstance(exc, TaskCancelled):
            raise
        raise ValueError(f"移动未完成，已恢复原位置：{exc}") from exc
    return GroupFilesResult(f"已将 {len(paths)} 项移入“{folder.name}”")
