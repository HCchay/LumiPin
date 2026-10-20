"""与界面无关的协作取消标记。"""


class TaskCancelled(Exception):
    pass


def check_cancelled(event):
    if event is not None and event.is_set():
        raise TaskCancelled()
