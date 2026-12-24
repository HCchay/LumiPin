"""动作台宿主：先保存来源，再恢复焦点和读取输入，动作运行与 UI 生命周期分离。"""
import os
import logging
from pathlib import Path
import threading
import time
from PyQt5.QtCore import QObject, QPoint, QTimer, Qt, QEvent, pyqtSignal
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QWidget
from action_context import (EXPLORER_TAB_CHANGED, FILE_SELECTION_INPUTS, ActionContext, SelectionCapture,
                            WindowsInput, WindowContext, bind_explorer_tab, clipboard_context,
                            explorer_tab_matches)
from action_registry import (ActionRegistry, EXECUTABLES, PENDING_SELECTION, SelectionTraits,
                             selection_allows, transform_text)
from action_mouse import PanelMouseHook
from action_panel import ActionPanel, ActionTextResult
from action_settings import action_settings, background_path
from foreground_events import ForegroundEvents
from background_tasks import LatestTask
from clipboard_images import clipboard_pin_input, file_pin_input, image_suffixes as pin_image_suffixes
from photoshop_protocol import UNCERTAIN
from photoshop_worker import run_photoshop_action
from ui_theme import S

log = logging.getLogger(__name__)

CONVERSIONS = {'video_compress':'compress', 'video_gif':'gif', 'video_merge':'merge',
               'spine_export':'spine', 'spine_bake':'bake'}


def classify_selection(paths, image_suffixes, cancel=None):
    """把资源管理器选区归纳成 SelectionTraits：主要看扩展名和是否为文件，.json 读前 4 KB 确认是 Spine 骨架。"""
    from task_control import check_cancelled
    from explorer_actions import PHOTOSHOP_EXTENSIONS
    from spine_keyopt import is_spine_data_path
    from video_gif import VIDEO_EXTENSIONS
    items = [Path(value) for value in paths]
    photoshop = any(path.suffix.lower() in PHOTOSHOP_EXTENSIONS for path in items)
    if photoshop:
        # Photoshop 打开时任一项不是文件都会报错（open_in_photoshop），所以要求全部是文件。
        for path in items:
            check_cancelled(cancel)
            if not path.is_file():
                photoshop = False
                break
    video = spine = spine_data = False
    for path in items:
        if video and spine and spine_data:
            break
        check_cancelled(cancel)
        suffix = path.suffix.lower()
        # 与转换队列使用同一份扩展名；同名目录或已删除的文件不算。
        if suffix in VIDEO_EXTENSIONS:
            video = video or path.is_file()
        elif suffix == '.spine':
            spine = spine or path.is_file()
        elif not spine_data:
            spine_data = is_spine_data_path(path)
    only_images = bool(items) and all(p.suffix.lower() in image_suffixes for p in items)
    if only_images and not photoshop:
        # Photoshop 分支已经检查过整批文件时，不再访问一次磁盘。
        for path in items:
            check_cancelled(cancel)
            if not path.is_file():
                only_images = False
                break
    return SelectionTraits(count=len(items), only_images=only_images, photoshop=photoshop,
                           video=video, spine=spine, spine_data=spine_data)


class ActionHub(QObject):
    # 看门狗时限：读取 Explorer 选区（COM）与 Photoshop / 文字处理等后台动作卡住时自动取消。
    SELECTION_TIMEOUT_MS = 5000
    WORKER_TIMEOUT_MS = 30000
    # 唤出瞬间允许同一来源窗口的弹窗切换，切到其他独立窗口仍立即收起。
    FOREGROUND_GRACE_S = 0.6
    # 前几次唤出把来源窗口与前台变化写进日志（info），确认没有把前台从原程序切走；之后降为 debug。
    PRESENT_INFO_LOGS = 5
    # 资源管理器唤出时先等选区读取结果再显现，入口一次到位；最多等这么久（从开始读取算起，玻璃截图的耗时也计入）。
    REVEAL_WAIT_MS = 120
    # 前几次读取资源管理器选区把耗时写进日志（info），之后降为 debug。
    SELECTION_INFO_LOGS = 5

    mouseOpened = pyqtSignal(object, object)
    mouseReleased = pyqtSignal(object)
    mouseFailed = pyqtSignal(str)
    outsideClicked = pyqtSignal(object)
    wheelForwarded = pyqtSignal(int)

    def __init__(self, controller, start=True, native=None):
        super().__init__()
        self.controller = controller
        self.native = native or WindowsInput()
        self.registry = ActionRegistry()
        self.panel = ActionPanel(self.registry)
        self._background_key = None
        self.selection = SelectionCapture(self.native, self)
        self.worker = LatestTask(self, "LumiAction")
        self._visibility_task = LatestTask(self, "LumiActionSelection")
        self._visibility_task.succeeded.connect(self._selection_visibility_ready)
        self._visibility_task.failed.connect(self._selection_visibility_failed)
        self._visibility_timer = QTimer(self)
        self._visibility_timer.setSingleShot(True)
        self._visibility_timer.setInterval(1500)
        self._visibility_timer.timeout.connect(self._selection_visibility_timeout)
        # 暂缓显现的时限：读取超过 REVEAL_WAIT_MS 仍未返回时，先按“读取中”的入口显现。
        self._reveal_timer = QTimer(self)
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.timeout.connect(self._reveal_timeout)
        self._selection_generation = 0
        # 选区读取的耗时日志：已记录次数、开始读取的时刻、开始读取到轮盘显示（仍透明）所用时间、是否已超时先显现。
        self._selection_logs = 0
        self._selection_started = 0.0
        self._selection_present_ms = 0.0
        self._selection_timed_out = False
        self.settings = action_settings(controller.config)
        self.source = getattr(controller, "_action_initial_source", WindowContext())
        self.context = None
        self.last_action = None
        self.closed = False
        self.last_show_ms = 0
        # 前台守卫：唤出时刻与当时的前台窗口；忙碌期间切走时暂停导航热键。
        self._present_at = float("-inf")
        self._present_foreground = 0
        self._nav_paused = False
        self._present_logs = 0
        self._active_dialogs = set()
        self._rename_dialog = None
        self._conversion_dialogs = {}
        self._keyboard_job = None
        self._keyboard_timer = QTimer(self)
        self._keyboard_timer.setInterval(15)
        self._keyboard_timer.timeout.connect(self._send_keys)
        # 目标程序无响应时 busy 不会复位，轮盘也就无法再唤出；超时后统一走取消流程。
        self._watchdog = QTimer(self)
        self._watchdog.setSingleShot(True)
        self._watchdog.timeout.connect(self._watchdog_timeout)
        self.worker.succeeded.connect(self._worker_done)
        self.worker.failed.connect(self._failed)
        self.panel.requested.connect(self.run)
        self.panel.orderChanged.connect(self._save_order)
        self.panel.favoriteChanged.connect(self._favorite)
        self.panel.dismissed.connect(self._dismissed)
        self.panel.cancelled.connect(self.cancel)
        self.panel.retryRequested.connect(self.retry)
        self.panel.settingsRequested.connect(self.open_settings)
        self.selection.ready.connect(self._execute)
        self.selection.failed.connect(self._selection_failed)
        self.mouseOpened.connect(self._mouse_open)
        self.mouseReleased.connect(self._mouse_release)
        self.mouseFailed.connect(lambda text: controller.hud_toast.show_toast("动作台", text, duration_ms=4000))
        self.outsideClicked.connect(self._outside_clicked)
        self.wheelForwarded.connect(self._wheel_forwarded)
        self.mouse = PanelMouseHook(self.mouseOpened.emit, self.mouseReleased.emit, self.mouseFailed.emit, self.outsideClicked.emit,
                                    wheel=self.wheelForwarded.emit)
        self.watch = QTimer(self)
        self.watch.setInterval(150)
        self.watch.timeout.connect(self._watch)
        self._state_update = QTimer(self)
        self._state_update.setSingleShot(True)
        self._state_update.setInterval(0)
        self._state_update.timeout.connect(self._watch)
        self.foreground = ForegroundEvents(self)
        self.foreground.changed.connect(self._queue_state_update, Qt.QueuedConnection)
        self.foreground.failed.connect(self._polling_fallback)
        self.panel.stateChanged.connect(self._queue_state_update)
        QApplication.instance().installEventFilter(self)
        self.apply_settings()
        if start:
            self._watch()
            self.mouse.start()
            if os.environ.get('LUMIPIN_POLLING') == '1':
                self.watch.start()
            elif not self.foreground.start():
                self._polling_fallback()
            # 启动 2 秒后在后台预加载读取选区要用的组件，第一次在资源管理器唤出时不用现等。
            QTimer.singleShot(2000, self._prewarm_selection)

    def _polling_fallback(self):
        if not self.closed and not self.watch.isActive():
            logging.warning('轮盘前台通知异常，回退到 150 ms 状态检查')
            self.watch.start()

    def _queue_state_update(self):
        if not self.closed and not self._state_update.isActive():
            self._state_update.start()

    def eventFilter(self, watched, event):
        # Show/Hide 事件发生时 Qt 可能还未更新 activeModalWidget；下一轮再读取。
        # 合并同一轮消息，只关注顶层窗口与截图覆盖层，忽略普通控件重绘。
        if (event.type() in (QEvent.Show, QEvent.Hide, QEvent.WindowBlocked, QEvent.WindowUnblocked)
                and isinstance(watched, QWidget)
                and (watched.isWindow() or watched is getattr(self.controller, 'active_overlay', None))):
            self._queue_state_update()
        return False

    def _blocked(self):
        overlay = getattr(self.controller, "active_overlay", None)
        modal = QApplication.activeModalWidget()
        return bool((overlay and overlay.isVisible()) or (modal and modal is not self.panel))

    def _watch(self):
        if self.closed:
            return
        self.mouse.enabled = not self._blocked() and not self.panel.busy
        self.mouse.panel_visible = self.panel.isVisible()
        if not self.panel.isVisible() and not self.panel.busy:
            window = self.native.snapshot()
            if window.hwnd and window.pid != os.getpid():
                self.source = window
        self._guard_foreground()

    def _foreground(self):
        reader = getattr(self.native, "foreground", None)
        try:
            return int(reader() or 0) if reader else 0
        except Exception:  # noqa: BLE001  读取失败按未知处理
            return 0

    def _native_panel(self):
        """轮盘是否为真实显示的原生窗口；测试里的 WA_DontShowOnScreen 面板不做前台守卫和滚轮转交。"""
        return self.panel._native()

    def _guard_foreground(self):
        """轮盘不抢焦点，失焦收起改由这里完成：切到其他窗口时收起轮盘，忙碌时只暂停导航热键。"""
        panel = self.panel
        if not panel.isVisible() or not self._native_panel():
            return
        foreground = self._foreground()
        if not foreground:
            return  # 切换过程中前台可能短暂为空，等下一次通知。
        menu = panel._menu
        # effectiveWinId 只读取已有的原生句柄，不会像 winId 那样顺带创建窗口（PyQt5 没有 internalWinId）。
        try:
            menu_id = int(menu.effectiveWinId() or 0) if menu is not None else 0
        except RuntimeError:  # 菜单已被删除
            menu_id = 0
        # 来源窗口重新回到前台（例如中途短暂切到别处又切回来）同样视为没有离开。
        allowed = {self._present_foreground, int(self.source.hwnd or 0), int(panel.effectiveWinId() or 0), menu_id}
        if foreground in allowed:
            if self._nav_paused:
                self._nav_paused = False
                panel.set_navigation(True)
            return
        if (time.monotonic()-self._present_at < self.FOREGROUND_GRACE_S
                and self.native.shares_root_owner(self.source, foreground)):
            self._present_foreground = foreground
            return
        if panel.busy:
            if not self._nav_paused:
                self._nav_paused = True
                panel.set_navigation(False)
            return
        log.debug("前台已切到其他窗口 0x%X，收起轮盘", foreground)
        panel.dismiss(False)

    def apply_settings(self):
        self.settings = action_settings(self.controller.config)
        self.mouse.settings = dict(self.settings)
        path = background_path(self.controller.config, self.settings)
        try:
            stat = path.stat() if path else None
            key = (str(path), stat.st_mtime_ns, stat.st_size) if stat else None
        except OSError:
            key = None
            path = None
        if key != self._background_key:
            self.panel.wheel.set_background(path)
            self._background_key = key
        gaps = bool(self.settings["background_gaps"])
        if self.panel.wheel.background_gaps != gaps:
            self.panel.wheel.background_gaps = gaps
            self.panel.wheel.update()
        opacity = self.settings["background_opacity"] / 100.0
        if self.panel.wheel.background_opacity != opacity:
            self.panel.wheel.background_opacity = opacity
            self.panel.wheel.update()
        # 玻璃材质：模式或风格变化时丢弃旧快照（下次弹出重新截图），并在后台预先生成几何缓存。
        glass = (self.settings["background_mode"], self.settings["glass_style"])
        if (self.panel.wheel.background_mode, self.panel.wheel.glass_style) != glass:
            self.panel.wheel.background_mode, self.panel.wheel.glass_style = glass
            self.panel.wheel.clear_glass()
            self.panel.wheel.update()
        self.panel.prewarm_glass()
        self.panel.refresh_hud_theme()
        search = getattr(self.controller, "search", None)
        if search:
            search.gesture.middle_enabled = self.settings["mouse_button"] != "middle"

    def toggle(self):
        if self.panel.isVisible():
            self.panel.dismiss(True)
        else:
            self.show()

    def show(self, window=None, point=None, mouse=False):
        if self.closed or self._blocked() or self.panel.busy:
            return
        start = time.perf_counter()
        window = window or self.native.snapshot()
        if window.hwnd and window.pid != os.getpid():
            self.source = bind_explorer_tab(self.native, window)
        # 唤出不读取可能昂贵的延迟渲染剪贴板；选择相关动作时再取快照。
        self.context = ActionContext(self.source)
        self._visibility_task.cancel()
        self._visibility_timer.stop()
        self._reveal_timer.stop()
        self._selection_generation += 1
        # 资源管理器先显示通用文件入口，后台读到选区类型后再在末尾追加对应入口；其他程序不筛选。
        explorer = self.source.executable == 'explorer.exe' and hasattr(self.native, 'selected_files')
        self.panel.selection = PENDING_SELECTION if explorer else None
        self.last_action = None
        self.panel.set_busy(False, "移动选择 · 点击执行 · 滚轮翻页 · Esc 收起")
        # 资源管理器：先在后台开始读选区（与玻璃截图同时进行），轮盘显示后保持透明，
        # 读到结果或等满 REVEAL_WAIT_MS 再显现，避免入口先出现又消失。
        reading = self._check_selection_visibility()
        self._present(point, mouse, hold=reading, opening_hwnd=window.hwnd)
        if reading:
            self._selection_present_ms = (time.perf_counter()-self._selection_started)*1000
            self._reveal_timer.start(max(0, round(self.REVEAL_WAIT_MS-self._selection_present_ms)))
        self.last_show_ms = (time.perf_counter()-start)*1000

    def _check_selection_visibility(self):
        """资源管理器来源时在后台读取选区类型，返回是否开始了读取；其他程序不读取，入口也不筛选。"""
        window = self.source
        reader = getattr(self.native, 'selected_files', None)
        if window.executable != 'explorer.exe' or reader is None:
            return False
        generation, suffixes = self._selection_generation, pin_image_suffixes()
        def inspect(cancel):
            started = time.perf_counter()
            paths = reader(window, cancel)
            read = time.perf_counter()
            # 读不到选区（桌面、多标签认不准等）时返回 None，轮盘按未知处理并显示全部入口。
            traits = None if paths is None else classify_selection(paths, suffixes, cancel)
            timing = ((read-started)*1000, (time.perf_counter()-read)*1000, None if paths is None else len(paths))
            return generation, traits, timing
        self._selection_started = time.perf_counter()
        self._selection_timed_out = False
        self._visibility_task.start(inspect)
        self._visibility_timer.start()
        return True

    def _prewarm_selection(self):
        """在后台预加载读取选区要用的组件（pywin32 的 COM 模块、Shell.Application 和分类用到的模块），
        第一次在资源管理器唤出时少等约 90 ms。只创建 Shell 对象，不枚举也不访问任何资源管理器窗口。"""
        if self.closed:
            return
        prewarm = getattr(self.native, 'prewarm_selection', None)
        suffixes = pin_image_suffixes()  # Qt 图片格式只能在主线程查询，这里顺带缓存。
        def run():
            started = time.perf_counter()
            try:
                if prewarm is not None:
                    prewarm()
                classify_selection((), suffixes)
            except Exception:  # noqa: BLE001  预加载失败不影响使用，读取时照常现加载
                log.debug("选区读取组件预加载失败", exc_info=True)
                return
            log.debug("选区读取组件预加载完成，用时 %.0f ms", (time.perf_counter()-started)*1000)
        threading.Thread(target=run, name="LumiSelectionPrewarm", daemon=True).start()

    def _selection_visibility_ready(self, result):
        generation, selection, timing = result
        if not self.closed and generation == self._selection_generation:
            self._visibility_timer.stop()
            self._reveal_timer.stop()
            self._log_selection(timing)
            # 还没显现时直接换成最终入口再显现；已超时先显现的，入口淡入淡出更新。
            if explorer_tab_matches(self.native, self.source):
                self.panel.update_selection(selection)
            self.panel.release_reveal()

    def _selection_visibility_failed(self, message):
        self._visibility_timer.stop()
        self._reveal_timer.stop()
        if not self.closed:
            self._log_selection(None, failure=message)
        self._selection_unknown()
        self.panel.release_reveal()

    def _selection_visibility_timeout(self):
        self._visibility_task.cancel()
        if not self.closed:
            self._log_selection(None, failure=f"超过 {self._visibility_timer.interval()/1000:g} s 仍未返回")
        self._selection_unknown()
        self.panel.release_reveal()

    def _reveal_timeout(self):
        """选区读取超过 REVEAL_WAIT_MS 仍未返回：先按“读取中”的入口显现，结果到达后入口再淡入淡出更新。"""
        if self.closed or not self.panel.reveal_held:
            return
        self._selection_timed_out = True
        self.panel.release_reveal()

    def _log_selection(self, timing, failure=None):
        """前几次读取资源管理器选区把耗时写进日志（info），之后降为 debug；用来确认显现前的等待是否明显。"""
        level = logging.INFO if self._selection_logs < self.SELECTION_INFO_LOGS else logging.DEBUG
        self._selection_logs += 1
        if not log.isEnabledFor(level):
            return
        elapsed = (time.perf_counter()-self._selection_started)*1000
        if failure is not None:
            log.log(level, "资源管理器选区读取失败（%s），唤出后 %.0f ms，按未知显示全部入口", failure, elapsed)
            return
        read_ms, classify_ms, count = timing
        found = "读不到选区（按未知处理）" if count is None else f"共 {count} 项"
        if self._selection_timed_out:
            wait = f"超过 {self.REVEAL_WAIT_MS} ms 仍未拿到结果，已先按“读取中”显示，结果到达后淡入更新"
        else:
            wait = (f"玻璃与显示用了 {self._selection_present_ms:.0f} ms，"
                    f"额外等待 {max(0.0, elapsed-self._selection_present_ms):.0f} ms")
        log.log(level, "资源管理器选区：COM 读取 %.1f ms，分类 %.1f ms，%s；唤出后 %.0f ms 拿到结果（%s）",
                read_ms, classify_ms, found, elapsed, wait)

    def _selection_unknown(self):
        # 读取失败或超时按未知处理，补齐全部入口，不让入口因为读不到选区而消失。
        if (not self.closed and self.panel.selection == PENDING_SELECTION
                and explorer_tab_matches(self.native, self.source)):
            self.panel.update_selection(None)

    def _present(self, point=None, mouse=False, hold=False, *, opening_hwnd=0):
        profile = EXECUTABLES.get(self.source.executable, "general")
        before = self._foreground()
        exe = self.source.executable.casefold()
        spine = exe == "spine.exe" or exe.startswith("spine-")
        graphics = exe in ("mumunxdevice.exe", "callofdragons.exe")
        if spine and self._native_panel() and before == self.source.hwnd:
            graphics = self.native.covers_monitor(self.source.hwnd)
        self.panel.graphics_source = self.source.hwnd if graphics and before == self.source.hwnd else 0
        self.panel.present(profile, self.settings["order"], self.settings["favorites"], point, mouse, hold=hold)
        # 轮盘不再抢前台焦点（全屏程序失焦会闪一下），按键改由面板的导航热键接收。
        self._present_at = time.monotonic()
        self._present_foreground = opening_hwnd or before
        self._nav_paused = False
        self.mouse.panel_visible = True
        self.mouse.wheel_target = self._wheel_target()
        self._log_present(before, self._foreground())

    def _wheel_target(self):
        """系统没有开启“滚轮发给鼠标下的窗口”时，由鼠标钩子把落在轮盘上的滚轮转交给轮盘。"""
        if not self._native_panel():
            return 0
        reader = getattr(self.native, "wheel_routing", None)
        try:
            routing = reader() if reader else None
        except Exception:  # noqa: BLE001  读取失败按“发给焦点窗口”处理
            routing = None
        return 0 if routing == 2 else int(self.panel.winId())

    def _log_present(self, before, after):
        """前几次唤出记录来源窗口与前台变化（info），用于确认轮盘没有把前台从原程序切走；之后降为 debug。"""
        if not self._native_panel():
            return
        source = self.source
        # 普通唤出日志限量；排查全屏兼容时仍要能看到目标程序的尝试。
        fullscreen_probe = bool(self.panel.graphics_source) or source.executable.startswith("spine")
        level = logging.INFO if fullscreen_probe or self._present_logs < self.PRESENT_INFO_LOGS else logging.DEBUG
        self._present_logs += 1
        if not log.isEnabledFor(level):
            return
        try:
            reader = getattr(self.native, "window_class", None)
            window_class = reader(source.hwnd) if reader else ""
            covers = getattr(self.native, "covers_monitor", None)
            fullscreen = bool(covers(source.hwnd)) if covers else False
        except Exception:  # noqa: BLE001  诊断信息取不到不影响唤出
            window_class, fullscreen = "", False
        log.log(level, "轮盘唤出：来源 %s（类名 %s，hwnd 0x%X，铺满显示器：%s）；前台 唤出前 0x%X → 唤出后 0x%X（%s）",
                source.executable or "?", window_class or "?", source.hwnd, "是" if fullscreen else "否",
                before, after, "未变" if before == after else "有变化")
        QTimer.singleShot(300, lambda: self._log_present_later(level, before))

    def _log_present_later(self, level, before):
        try:
            if self.closed:
                return
            now = self._foreground()
            log.log(level, "轮盘唤出 300 ms 后：前台 0x%X（%s），轮盘%s，透明度 %.2f", now,
                    "与唤出前一致" if now == before else "与唤出前不同",
                    "仍在显示" if self.panel.isVisible() else "已收起", self.panel.windowOpacity())
        except Exception:  # noqa: BLE001  定时回调里的异常不能拖垮常驻进程
            pass

    def _mouse_open(self, window, point):
        if self.closed or self._blocked() or self.panel.busy:
            return
        point = QPoint(*point)
        visible = self.panel.isVisible()
        panel_hwnd = int(self.panel.effectiveWinId() or 0) if visible else 0
        if self._native_panel() and window.hwnd and window.pid != os.getpid():
            foreground = self._foreground()
            if (foreground and foreground not in (window.hwnd, panel_hwnd)
                    and not self.native.shares_root_owner(window, foreground)):
                return  # 忽略排队期间已经切到其他程序的鼠标事件。
        if visible:
            # 原地再次按下仍可收起；换位置只需一次按下即可替换旧轮盘。
            same_target = window.hwnd in (self.source.hwnd, self._present_foreground, panel_hwnd)
            if same_target and (point-self.panel._opening_point).manhattanLength() < S(12):
                self.panel.dismiss(True)
                return
            # 右键菜单是独立的 Tool 窗口（isAncestorOf 判断不到），交给面板关闭。
            self.panel.close_menu()
            # 不走 dismissed/restore，避免先抢回旧来源的焦点再重新唤出。
            # 复用同一窗口，hide 会作废旧首帧回调，present 在新位置重新展开。
            self.panel.hide()
        self.show(window, point, mouse=True)

    def _mouse_release(self, point):
        if self.settings["release_to_run"] and self.panel.isVisible() and not self.panel.busy:
            self.panel.release_at(QPoint(*point))

    def _outside_clicked(self, point):
        panel = self.panel
        if not panel.isVisible():
            return
        point = QPoint(*point)
        if panel._menu_open:
            # 右键菜单不抢焦点：点在菜单上交给菜单，点在轮盘上由面板的事件过滤器处理；
            # 两者之外关闭菜单，不忙时一并收起轮盘（这一下点击照常落到原程序）。
            if panel.menu_contains(point) or panel.contains_global(point):
                return
            panel.close_menu()
            if not panel.busy:
                panel.dismiss(False)
            return
        if not panel.busy and not panel.contains_global(point):
            panel.dismiss(False)

    def _wheel_forwarded(self, delta):
        """鼠标钩子转交来的滚轮：系统把滚轮发给焦点窗口时，不抢焦点的轮盘自己收不到。"""
        panel = self.panel
        if self.closed or not delta or not panel.isVisible() or panel.busy or panel._menu_open:
            return
        panel.wheel.turn_page(-1 if delta > 0 else 1)

    def _dismissed(self, restore):
        self._reveal_timer.stop()
        self.mouse.panel_visible = False
        self.mouse.wheel_target = 0
        if self.panel.busy:
            self.cancel()
        if restore:
            self.native.restore(self.source)

    def _save_order(self, visible):
        self.settings["order"] = visible + [a for a in self.settings["order"] if a not in visible]
        self.controller.config.set("Actions", dict(self.settings))
        self.panel.order = self.settings["order"]
        self.panel.refresh()

    def _favorite(self, action_id):
        favorites = self.settings["favorites"]
        self.settings["favorites"] = [a for a in favorites if a != action_id] if action_id in favorites else favorites + [action_id]
        self.controller.config.set("Actions", dict(self.settings))
        self.panel.favorites = self.settings["favorites"]
        self.panel.refresh()

    def open_settings(self):
        self.panel.hide()
        self.controller.open_settings(action_page=True)

    def run(self, action_id):
        if self.closed or self.panel.busy or action_id not in self.registry.actions:
            return
        if self.panel.isVisible():
            self._guard_foreground()
            if not self.panel.isVisible():
                return
        action = self.registry.resolve(action_id, EXECUTABLES.get(self.source.executable, 'general'))
        if action.profile not in ("general", EXECUTABLES.get(self.source.executable, "general")):
            return
        if not self._check_action_tab(action):
            return
        # 与轮盘显示规则一致：没显示的资源管理器入口不执行；读取选区期间只放行通用文件入口。
        if not selection_allows(action, self.panel.selection):
            return
        if action.kind in CONVERSIONS:
            kind = CONVERSIONS[action.kind]
            existing = self._conversion_dialogs.get(kind)
            if existing and existing.job.busy:
                self.show_conversion(kind)  # 不重新获取选区、不替换运行中的批次。
                return
        self.last_action = action
        self.panel.hide()
        self.mouse.panel_visible = False
        self.panel.set_busy(True, "正在获取输入…")
        self._watchdog.start(self.SELECTION_TIMEOUT_MS)
        if action.input.startswith("selection_"):
            self.selection.start(self.source, action.input)
        else:
            if action.input.startswith("clipboard") and action.kind != "pin":
                self.context = clipboard_context(self.source)
            # 鼠标/键盘来源窗口不再被面板抢焦点；纯剪贴板动作无需强制激活。
            self._execute(self.context)

    def _execute(self, context):
        if self.closed or not self.last_action:
            return
        self.context = context
        action = self.last_action
        try:
            if context is None:
                raise ValueError("没有可用输入，请重新唤出动作台")
            if action.input == "clipboard_text" and not context.text.strip():
                raise ValueError("剪贴板中没有文字，请复制后重新唤出面板")
            if action.kind == 'search':
                self.panel.set_busy(False)
                self.controller.search.show(initial=' '.join(context.text.split())[:4096])
            elif action.kind == 'unity_reveal':
                from unity_actions import reveal_asset_folder
                if not self.native.restore(context.window):
                    raise ValueError('无法恢复 Unity 窗口，未打开资源文件夹')
                reveal_asset_folder(context.window, self.native)
                self._done('已调用 Unity 打开所选资源所在文件夹')
            elif action.kind == "command":
                self.panel.set_busy(False)
                self.native.restore(context.window)
                self.controller.execute_command(action.value)
            elif action.kind == "keys":
                if not self.native.restore(context.window):
                    raise ValueError("无法恢复原窗口，未发送按键")
                self._keyboard_job = (context.window, action.value, time.monotonic()+1.2)
                self._keyboard_timer.start()
                self._send_keys()
            elif action.kind == "transform":
                self._present()
                self.panel.set_busy(True, "正在处理文字…")
                self._output_sequence = self.native.clipboard_sequence()
                self.worker.start(lambda cancel: transform_text(action.value, context.text, cancel))
                self._watchdog.start(self.WORKER_TIMEOUT_MS)
            elif action.kind == "photoshop":
                if not self.native.restore(context.window):
                    raise ValueError("无法恢复 Photoshop 窗口，未执行动作")
                status = {
                    'export_png': '正在导出 PNG…',
                    'save_layers_psd': '正在将选中图层另存为 PSD…',
                    'place_psd': '请选择要置入的文件…',
                    'convert_smart_object': '正在将选中图层转为智能对象…',
                    'rasterize_layers': '正在栅格化选中图层…',
                    'toggle_backdrop': '正在切换画布背景显示…',
                    'remove_black': '正在将图层黑底转为透明…',
                    'rename_layers': '正在读取选中图层并打开命名预览…',
                    'import_shortcuts': '正在导入快捷键预设…',
                    'export_shortcuts': '正在获取当前快捷键预设…',
                }
                self.panel.set_busy(True, status.get(action.value, "正在清除参考线…"))
                self._watchdog.stop()
                self.worker.start(lambda cancel: run_photoshop_action(action.value, context.window, self.native, cancel))
                # 独立进程分别监管连接、文件选择与执行时限，不用普通看门狗抢先丢弃结果。
            elif action.kind == "ask_ai":
                from screenshot_ai import validate_source_text
                from screenshot_ai_dialog import ScreenshotAIDialog
                from window_layout import set_dialog_anchor
                from PyQt5.QtCore import QRect
                text = validate_source_text(context.text)
                dialog = ScreenshotAIDialog(QImage(), self.controller.config, source_text=text)
                point = self.panel._opening_point
                set_dialog_anchor(dialog, QRect(point.x(), point.y(), 1, 1))
                self._show_dialog(dialog)
            elif action.kind == "translate":
                if not context.text.strip() and context.image.isNull():
                    raise ValueError("没有可翻译内容，请先选择文字或复制文字/图片")
                from pro_features import TranslateDialog
                dialog = TranslateDialog(context.image, initial_text=context.text if context.image.isNull() else "",
                                         config=self.controller.config)
                self._show_dialog(dialog)
            elif action.kind in ("pin", "pin_file"):
                # 与 F2 共用输入快照。重试时重新读取，避免把旧位图当作这次的 PNG。
                source = (file_pin_input(context.files) if action.kind == "pin_file"
                          else clipboard_pin_input(QApplication.clipboard()))
                if source is None:
                    raise ValueError("剪贴板中没有图片或文字")
                if source.text:
                    from pin_window import PinWindow
                    pin = PinWindow.create_from_text(source.text, self.panel._opening_point, self.controller.config)
                    self.controller._register_pin(pin)
                    self._done("已创建贴图")
                else:
                    self.panel.set_busy(True, "正在读取图片…")
                    self.worker.start(source.load_images)
                    self._watchdog.start(self.WORKER_TIMEOUT_MS)
            elif action.kind == "unity_paths":
                from unity_actions import valid_asset_paths
                paths = valid_asset_paths(context.text)
                QApplication.clipboard().setText("\n".join(paths))
                self._done(f"已复制 {len(paths)} 个 Unity 资源路径")
            elif action.kind == "paths":
                paths = context.files
                text = "\n".join(Path(p).name if action.value == "names" else p for p in paths)
                if not text:
                    raise ValueError("没有选中文件")
                QApplication.clipboard().setText(text)
                self._done(f"已复制 {len(paths)} 个文件的" + ("名称" if action.value == "names" else "路径"))
            elif action.kind == "place_photoshop":
                target = self.native.photoshop_window()
                # 文件路径经 COM 直接置入，不依赖前台键盘焦点；Windows 拒绝激活也不应阻断。
                sources = tuple(context.files)
                self.panel.set_busy(True, '正在置入当前 PS 文档…')
                self._watchdog.stop()
                self.worker.start(lambda cancel: run_photoshop_action('place_files', target, self.native, cancel, sources=sources))
            elif action.kind == "open_photoshop":
                from explorer_actions import open_in_photoshop
                self.panel.set_busy(True, "正在交给 Photoshop 打开…")
                self.worker.start(lambda cancel: open_in_photoshop(context.files, cancel))
                self._watchdog.start(self.WORKER_TIMEOUT_MS)
            elif action.kind in CONVERSIONS:
                self.show_conversion(CONVERSIONS[action.kind], context.files)
            elif action.kind == "group_files":
                from group_files import group_files
                self._watchdog.stop()  # 已取得选区，移动与回退需要等到实际结束。
                self.panel.set_busy(True, "正在移动选中项…")
                self.worker.start(lambda cancel: group_files(context.files, cancel))
            elif action.kind == "rename_files":
                from window_layout import set_dialog_anchor
                from PyQt5.QtCore import QRect
                anchor = QRect(self.panel._opening_point.x(), self.panel._opening_point.y(), 1, 1)
                if self._rename_dialog is None:
                    from rename_dialog import BatchRenameDialog
                    self._rename_dialog = BatchRenameDialog(context.files, self.controller.config.base_dir)
                    set_dialog_anchor(self._rename_dialog, anchor)
                    self._show_dialog(self._rename_dialog)
                else:
                    self.panel.set_busy(False)
                    dialog = self._rename_dialog
                    if dialog.set_targets(context.files):
                        set_dialog_anchor(dialog, anchor)
                        dialog.fit_work_area(animate=True)
                    else:
                        self.controller.hud_toast.show_toast("批量重命名", "正在处理上一批文件，本次未切换选区", duration_ms=3000)
                    dialog.show()
                    dialog.raise_()
                    dialog.activateWindow()
            else:
                raise ValueError("动作尚未接入执行器")
        except Exception as exc:
            self._failed(str(exc) or type(exc).__name__)

    def _show_dialog(self, dialog):
        self.panel.set_busy(False)
        self._active_dialogs.add(dialog)
        dialog.finished.connect(lambda result, d=dialog: self._release_dialog(d))
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _release_dialog(self, dialog):
        self._active_dialogs.discard(dialog)
        if dialog is self._rename_dialog:
            self._rename_dialog = None

    def show_conversion(self, kind, files=None):
        if self.closed:
            return
        from conversion_dialog import ConversionDialog
        from window_layout import set_dialog_anchor, fit_dialog_to_screen
        from PyQt5.QtCore import QRect
        dialog = self._conversion_dialogs.get(kind)
        if dialog is None:
            if kind == 'bake':
                from spine_bake_dialog import SpineBakeDialog
                dialog = SpineBakeDialog(self.controller.config)
            elif kind == 'merge':
                from video_merge_dialog import VideoMergeDialog
                dialog = VideoMergeDialog(self.controller.config)
                dialog.sendToGif.connect(lambda paths: self.show_conversion('gif', paths))
            else:
                dialog = ConversionDialog(kind, self.controller.config)
            dialog.batchSucceeded.connect(lambda message, title=dialog.title:
                self.controller.hud_toast.show_toast(title, message, duration_ms=2200))
            self._conversion_dialogs[kind] = dialog
        if files is not None:
            if kind not in ('bake', 'merge') or files or not dialog.paths:
                dialog.set_files(tuple(files))
            point = self.panel._opening_point
            set_dialog_anchor(dialog, QRect(point.x(), point.y(), 1, 1))
            if dialog.isVisible():
                fit_dialog_to_screen(dialog, dialog.size(), animate=True)
        elif not dialog.isVisible():
            fit_dialog_to_screen(dialog, dialog.size())
        self.panel.set_busy(False)
        self.panel.hide()
        self.mouse.panel_visible = False
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def prepare_quit(self):
        if self._group_move_active():
            self.controller.hud_toast.show_toast("正在移动文件", "请等待移动完成后再退出", duration_ms=3000)
            return False
        if self._rename_dialog is not None and self._rename_dialog.operation:
            self.controller.hud_toast.show_toast("正在批量重命名", "请等待改名或恢复完成后再退出", duration_ms=3000)
            return False
        from spine_bake import has_pending_cleanup
        if has_pending_cleanup():
            self.controller.hud_toast.show_toast('Spine 烘焙仍在清理', '当前任务进程停止尚未确认，请稍后再退出', duration_ms=4000)
            return False
        for kind, dialog in self._conversion_dialogs.items():
            if dialog.job.busy:
                self.show_conversion(kind)
                self.controller.hud_toast.show_toast('后台任务仍在运行', '请等待完成，或点击“取消任务”后再退出 LumiPin', duration_ms=4000)
                return False
        return True

    def _send_keys(self):
        if not self._keyboard_job:
            return
        window, keys, deadline = self._keyboard_job
        try:
            if self.native.foreground() != window.hwnd:
                raise ValueError("原窗口已切换，未发送按键；请重新唤出面板")
            if self.native.modifiers_down():
                if time.monotonic() > deadline:
                    raise ValueError("请松开快捷键后重试")
                return
            self.native.send_shortcut(window, keys)
            self._keyboard_timer.stop()
            self._keyboard_job = None
            self._done("已发送 " + keys)
        except ValueError as exc:
            self._keyboard_timer.stop()
            self._keyboard_job = None
            self._failed(str(exc))

    def _worker_done(self, result):
        kind = self.last_action.kind if self.last_action else None
        if kind in ("pin", "pin_file"):
            if not self._check_action_tab(self.last_action):
                return
            try:
                self.controller.present_pin_images(result, self.panel._opening_point)
            except Exception as exc:
                self._failed(str(exc) or "贴图失败")
                return
            self._done(f"已创建 {len(result)} 张贴图")
        elif kind == "group_files":
            if result.completed:
                self._done(result.message)
            else:
                self.last_action = None
                self._failed(result.message, can_retry=False)
        elif kind in ("photoshop", "open_photoshop", "place_photoshop"):
            self._done(result)
        else:
            self._transformed(result)

    def _transformed(self, text):
        # 用户处理期间已复制别的内容时，展示结果，不覆盖新的剪贴板。
        if self.native.clipboard_sequence() != self._output_sequence:
            self.panel.hide()
            self._show_dialog(ActionTextResult(text))
            return
        QApplication.clipboard().setText(text)
        self._done("处理完成，结果已复制到剪贴板")

    def _done(self, message):
        self._watchdog.stop()
        self.panel.set_busy(False, message)
        self.panel.hide()
        self.controller.hud_toast.show_toast("快捷动作", message, duration_ms=2200)

    def _check_action_tab(self, action):
        if action.input not in FILE_SELECTION_INPUTS or explorer_tab_matches(self.native, self.source):
            return True
        self._watchdog.stop()
        self.last_action = None
        self.panel.set_busy(False)
        self.panel.dismiss(False)
        self.controller.hud_toast.show_toast("动作未完成", EXPLORER_TAB_CHANGED, icon_name="close",
                                             badge_color="#FF9F0A", duration_ms=4000)
        return False

    def _selection_failed(self, message):
        if self.last_action is None or self._check_action_tab(self.last_action):
            self._failed(message)

    def _failed(self, message, *, can_retry=True):
        self._watchdog.stop()
        if not self.closed:
            uncertain = (self.last_action is not None and self.last_action.kind in ('photoshop', 'place_photoshop')
                         and message.endswith(UNCERTAIN))
            if uncertain:
                # 一次执行可能已经改变文档，收起旧轮盘，避免通过中心重试重复执行。
                self.last_action = None
                can_retry = False
            self.panel.error(message, can_retry=can_retry)
            # 延迟的失败只能在原窗口或轮盘仍是前台时重新显示；用户切走后不抢回焦点。
            foreground = self.native.foreground()
            if (not uncertain and self.native.valid(self.source)
                    and foreground in (self.source.hwnd, int(self.panel.winId()))
                    and not self._blocked()):
                # 贴图失败时让重试中心留在原落点，不能随移开的鼠标跳到另一块屏幕。
                pin_action = self.last_action and self.last_action.kind in ("pin", "pin_file")
                self._present(self.panel._opening_point if pin_action else None)
            else:
                self.panel.hide()
                self.mouse.panel_visible = False
            self.controller.hud_toast.show_toast("动作未完成", message, icon_name="close",
                                                 badge_color="#FF9F0A", duration_ms=4000 if can_retry else 7000)

    def retry(self):
        if self.last_action and not self.panel.busy:
            action = self.last_action
            if not self._check_action_tab(action):
                return
            self.panel.hide()
            self.panel.set_busy(True, "正在重试…")
            self._watchdog.start(self.SELECTION_TIMEOUT_MS)
            # 文件移动和 Unity 路径重试均以当前选区为准。
            reread = action.kind in ("group_files", "pin_file") or action.input in ("selection_unity_paths", "selection_optional_text")
            if action.input.startswith("selection_") and (reread or not self.context or self.context.source != "selection"):
                self.selection.start(self.source, action.input)
            else:
                self._execute(self.context)

    def _watchdog_timeout(self):
        # 只在仍处于忙碌状态时介入；被阻塞的后台线程会继续运行，但结果按代次丢弃，界面先恢复可用。
        if self.closed or not self.panel.busy or self._group_move_active():
            return
        self.cancel()
        self.controller.hud_toast.show_toast("动作超时", "目标程序长时间没有响应，已自动取消，可重新唤出轮盘",
                                             icon_name="close", badge_color="#FF9F0A", duration_ms=4000)

    def _group_move_active(self):
        return self.worker.busy and self.last_action is not None and self.last_action.kind == "group_files"

    def cancel_pending_pin(self):
        if (not self.closed and self.panel.busy and self.last_action
                and self.last_action.kind in ("pin", "pin_file")):
            self.last_action = None
            self.cancel()
            self.panel.hide()

    def cancel(self):
        if self._group_move_active():
            return
        ps_pending = self.worker.busy and self.last_action is not None and self.last_action.kind in ('photoshop', 'place_photoshop')
        self._watchdog.stop()
        self.selection.cancel()
        self.worker.cancel()
        self._keyboard_timer.stop()
        self._keyboard_job = None
        if ps_pending and not self.closed:
            self._failed('已停止等待。' + UNCERTAIN)
            return
        message = "已取消；输入仍保留，可重试"
        self.panel.set_busy(False, message)
        if self.last_action is not None:
            self.panel.offer_retry(message, title="已取消")

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.watch.stop()
        self._state_update.stop()
        self.foreground.close()
        QApplication.instance().removeEventFilter(self)
        self.cancel()
        self.selection.close()
        self.worker.close()
        self._visibility_timer.stop()
        self._reveal_timer.stop()
        self._visibility_task.close()
        self.mouse.stop()
        self.panel.hide()
        for dialog in list(self._active_dialogs):
            dialog.reject()
        for dialog in self._conversion_dialogs.values():
            if hasattr(dialog, '_probe_task'):
                dialog._probe_task.close()
            dialog.job.close()
            dialog.hide()
            dialog.deleteLater()
