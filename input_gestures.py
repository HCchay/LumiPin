"""输入手势的纯逻辑部分：不导入 Qt / numpy，供主进程与独立钩子进程共用。

- MouseGesture：侧键按下 / 右键划动唤出动作台的状态机（原位于 action_mouse.py，接口不变）。
- DoubleCtrlDetector：纯双击 Ctrl 识别，逻辑与 search_core.interop.DoubleCtrlHookListener 保持一致。
- LatencyRing：钩子回调耗时的定长环形记录，用于输出 P99 / 最大值。
"""
import time


# 低级鼠标消息到手势事件名的映射；未列出的消息不参与识别。
MOUSE_EVENT_NAMES = {
    0x200: "move", 0x204: "right_down", 0x205: "right_up",
    0x207: "side_down", 0x208: "side_up",
    0x20B: "side_down", 0x20C: "side_up",
}


def mouse_button_name(message, mouse_data):
    """中键消息记为 middle；XBUTTON 消息按 mouseData 高位区分 x1 / x2。"""
    if message in (0x207, 0x208):
        return "middle"
    return "x1" if mouse_data >> 16 == 1 else "x2"


class MouseGesture:
    def __init__(self):
        self.side = None
        self.right = None

    def feed(self, event, point, button, settings, allowed=True, drag_allowed=True):
        """返回 (是否吞掉事件, 信号列表)。信号为 open / release / replay_right。"""
        signals = []
        if event == "side_down" and allowed and button == settings.get("mouse_button"):
            self.side = button
            return True, ["open"]
        if event == "side_up" and self.side == button:
            self.side = None
            return True, ["release"]
        if event == "right_down" and allowed and drag_allowed and settings.get("right_drag"):
            self.right = (point, False, max(8, int(settings.get("drag_distance", 24))))
            return True, []
        if self.right:
            start, triggered, threshold = self.right
            if event == "move":
                if allowed and not triggered and (point[0]-start[0])**2 + (point[1]-start[1])**2 >= threshold**2:
                    self.right = (start, True, threshold)
                    signals.append("open")
                return False, signals
            if event == "right_up":
                self.right = None
                return True, ["release"] if triggered else ["replay_right"]
        return False, []


VK_CONTROL, VK_LCONTROL, VK_RCONTROL, VK_G = 0x11, 0xA2, 0xA3, 0x47
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105


class DoubleCtrlDetector:
    """纯双击 Ctrl：两次干净的 Ctrl 抬起间隔在 [0.04, interval] 秒内；期间按过其他键则作废。"""

    def __init__(self, interval=0.38, clock=time.perf_counter):
        self.interval = interval
        self.clock = clock
        self.ctrl_down = False
        self.other_key = False
        self.last_release = 0.0

    def feed(self, message, vk):
        """返回 "double_ctrl" / "ctrl_g" / None；任何情况下都不吞按键。"""
        keydown = message in (WM_KEYDOWN, WM_SYSKEYDOWN)
        keyup = message in (WM_KEYUP, WM_SYSKEYUP)
        if vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL):
            if keydown:
                if not self.ctrl_down:
                    self.ctrl_down = True
                    self.other_key = False
            elif keyup:
                clean = self.ctrl_down and not self.other_key
                self.ctrl_down = False
                if clean:
                    now = self.clock()
                    if 0.04 <= now - self.last_release <= self.interval:
                        self.last_release = 0.0
                        return "double_ctrl"
                    self.last_release = now
                else:
                    self.last_release = 0.0
            return None
        if keydown:
            self.other_key = True
            self.last_release = 0.0
            if self.ctrl_down and vk == VK_G:
                return "ctrl_g"
        return None


class LatencyRing:
    """定长环形记录（微秒）；写入只做下标赋值，读取时再排序，避免拖慢钩子回调。"""

    def __init__(self, size=4096):
        self.values = [0] * size
        self.count = 0
        self.max_us = 0

    def add(self, micros):
        self.values[self.count % len(self.values)] = micros
        self.count += 1
        if micros > self.max_us:
            self.max_us = micros

    def summary(self):
        n = min(self.count, len(self.values))
        if not n:
            return {"count": 0, "p50_us": 0, "p99_us": 0, "max_us": 0}
        data = sorted(self.values[:n])
        return {"count": self.count, "p50_us": data[n // 2],
                "p99_us": data[min(n - 1, int(n * 0.99))], "max_us": self.max_us}
