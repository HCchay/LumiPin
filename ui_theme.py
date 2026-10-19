# -*- coding: utf-8 -*-
"""
界面主题、排版令牌与 DPI 缩放工具 (对应逆向模块: PixStyle.dll)

设计规范来源：
- GitHub UI/UX Pro Max (nextlevelbuilder/ui-ux-pro-max-skill) Desktop Utility 设计系统
- Impeccable 排版与嵌套圆角契约 (R_outer = R_inner + Padding, Tabular Numerals)
- Taste-Skill 双层表面美学 (Dark Obsidian 悬浮工作台 + Daylight Alabaster 轻量设置卡片)

说明：为了让截图遮罩可以横跨多块显示器，程序关闭了 Qt 自带的高 DPI 缩放，
所有窗口坐标统一使用物理像素（与 Win32 API 完全一致）。
因此固定尺寸的控件与字号统一通过 S() / SF() / make_font() 按系统缩放比例换算，
确保在 100% / 125% / 150% / 200% 屏幕上均无文字重叠、无截断、清晰锐利。
"""

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QLinearGradient,
    QPainterPath,
    QRadialGradient,
)

# ---------------------------------------------------------------------------
# Daylight Alabaster (浅色浮层 / 设置面板 / 标注工具栏色板)
# ---------------------------------------------------------------------------
ACCENT = "#0071e3"          # 操作蓝，白色小字对比度约 4.70:1
ACCENT_HOVER = "#0062cc"
ACCENT_BORDER = "#b4d5ff"
ACCENT_SOFT = "#eaf3ff"

TEXT_MAIN = "#1d1d1f"
TEXT_SECONDARY = "#515154"
TEXT_MUTED = "#636366"
ICON_COLOR = "#48484a"

BORDER = "#e5e5ea"
BORDER_LIGHT = "#e5e5ea"
BORDER_STRONG = "#d1d1d6"
HOVER_BG = "#eeeeF2"
SURFACE_BG = "#f5f5f7"

# ---------------------------------------------------------------------------
# Light Glass (浅色毛玻璃悬浮层：悬浮工作台 / 截图 HUD / 放大镜信息卡 / 长截图面板)
# 说明：Qt 无法对桌面做实时模糊，这里用「高不透明白底 + 顶部内高光 + 极淡描边 + 柔和投影」
#       模拟毛玻璃质感，保证压在任意花哨背景上时文字依旧清晰。
# ---------------------------------------------------------------------------
GLASS_BG_RGBA = (253, 253, 254, 250)       # 稳定高不透明底，避免壁纸干扰阅读
GLASS_BG_SOLID = "#ffffff"
GLASS_BORDER_RGBA = (60, 60, 67, 24)
GLASS_HIGHLIGHT_RGBA = (255, 255, 255, 255)  # 顶部 1px 内高光
GLASS_SURFACE = "#f0f0f3"
GLASS_HOVER = "#e5e5ea"
GLASS_TEXT = TEXT_MAIN                     # 主文字
GLASS_MUTED = TEXT_MUTED
GLASS_ICON = ICON_COLOR

# ---------------------------------------------------------------------------
# Apple Dark Vibrancy HUD (深色毛玻璃 HUD：悬浮工作台 / 截图标注栏 / 放大镜 / 长截图与录屏面板)
# 对标 macOS Sonoma / Sequoia Dark Vibrancy (#1C1C1E + 顶部 1px 镜面内高光 + 深邃环境阴影)
# ---------------------------------------------------------------------------
DARK_BG = "#1c1c1e"         # Apple System Gray 6 Dark
DARK_SURFACE = "#2c2c2e"    # Apple System Gray 5 Dark (胶囊/键帽底色)
DARK_HOVER = "#3a3a3c"      # Apple System Gray 4 Dark (悬停态)
DARK_BORDER = "#38383a"     # 深色内分隔线
DARK_TEXT = "#f5f5f7"       # Apple 主白字
DARK_MUTED = "#98989d"      # Apple 次级灰字
HUD_ACCENT = "#0a84ff"      # macOS Dark Mode System Blue
HUD_ICON = "#e5e5ea"        # HUD 矢量图标亮银白
HUD_DANGER = "#ff453a"      # macOS System Red Dark


class Theme:
    """统一主题色板与字体令牌"""

    ACCENT = ACCENT
    ACCENT_HOVER = ACCENT_HOVER
    ACCENT_BORDER = ACCENT_BORDER
    ACCENT_SOFT = ACCENT_SOFT

    BRAND_BLUE = ACCENT
    BRAND_BLUE_HOVER = ACCENT_HOVER
    BRAND_BLUE_LIGHT = ACCENT_SOFT

    TEXT_MAIN = TEXT_MAIN
    TEXT_SECONDARY = TEXT_SECONDARY
    TEXT_MUTED = TEXT_MUTED
    ICON_COLOR = ICON_COLOR

    BORDER = BORDER
    BORDER_LIGHT = BORDER_LIGHT
    BORDER_STRONG = BORDER_STRONG
    HOVER_BG = HOVER_BG
    SURFACE_BG = SURFACE_BG

    DARK_BG = DARK_BG
    DARK_SURFACE = DARK_SURFACE
    DARK_HOVER = DARK_HOVER
    DARK_BORDER = DARK_BORDER
    DARK_TEXT = DARK_TEXT
    DARK_MUTED = DARK_MUTED
    HUD_ACCENT = HUD_ACCENT
    HUD_ICON = HUD_ICON
    HUD_DANGER = HUD_DANGER

    GLASS_BG_RGBA = GLASS_BG_RGBA
    GLASS_BORDER_RGBA = GLASS_BORDER_RGBA
    GLASS_SURFACE = GLASS_SURFACE
    GLASS_HOVER = GLASS_HOVER
    GLASS_TEXT = GLASS_TEXT
    GLASS_MUTED = GLASS_MUTED
    GLASS_ICON = GLASS_ICON

    FONT_UI = "Microsoft YaHei UI"
    FONT_MONO = "Consolas"
    PALETTE_COLORS = [
        "#ff453a",  # Apple System Red
        "#ff9f0a",  # Apple System Orange
        "#ffd60a",  # Apple System Yellow
        "#30d158",  # Apple System Green
        "#0a84ff",  # Apple System Blue
        "#bf5af2",  # Apple System Purple
        "#ff375f",  # Apple System Pink
        "#1c1c1e",  # 深空黑
        "#ffffff",  # 纯白
    ]


_scale_cache = None


def ui_scale() -> float:
    """返回主屏幕相对 96 DPI 的缩放比例（100% = 1.0，125% = 1.25，150% = 1.5）"""
    global _scale_cache
    if _scale_cache is None:
        screen = QGuiApplication.primaryScreen()
        dpi = screen.logicalDotsPerInch() if screen else 96.0
        _scale_cache = max(1.0, dpi / 96.0)
    return _scale_cache


def S(value: float) -> int:
    """按缩放比例换算为整数物理像素"""
    return int(round(value * ui_scale()))


def SF(value: float) -> float:
    """按缩放比例换算为浮点物理像素"""
    return float(value) * ui_scale()


def FS(px_base: float) -> int:
    """
    QSS / 字体统一字号阶梯：在原设计稿字号基础上整体 +1px，且正文最小 12px，
    解决「文字太小、看不清」的问题（用于 QSS 中的 font-size）。
    """
    return S(max(12.0, float(px_base) + 1.0))


def make_font(px_base: float, bold: bool = False, mono: bool = False) -> QFont:
    """
    创建经过 DPI 物理像素级精确换算的抗锯齿字体（杜绝 pointSize 在不同 DPI 下的行高溢出）。
    - mono=True 时优先使用 Consolas 等宽数字字体（用于坐标、尺寸、色号等 tabular-nums 场景）。
    - 字号在设计稿基础上 +1px（最小 11px），与 FS() 保持一致的可读性提升。
    """
    family = Theme.FONT_MONO if mono else Theme.FONT_UI
    font = QFont(family)
    font.setPixelSize(max(11, S(float(px_base) + 1.0)))
    font.setBold(bold)
    font.setStyleStrategy(QFont.PreferAntialias | QFont.PreferQuality)
    return font


_SHADOW_STOPS_CACHE = {}


def _get_shadow_gradient_stops(r_ratio: float, peak_alpha: int):
    """
    计算纯矢量圆角阴影的连续高斯衰减渐变色标表（带缓存）：
    - [0, r_ratio] 为圆角内核区，保持峰值透明度 peak_alpha；
    - [r_ratio, 1.0] 为外部扩散区，按高斯曲线 * 二次窗函数平滑衰减至 0，彻底消除同心圆环阶梯感。
    """
    import math

    key = (round(float(r_ratio), 3), int(peak_alpha))
    cached = _SHADOW_STOPS_CACHE.get(key)
    if cached is not None:
        return cached

    stops = [(0.0, QColor(0, 0, 0, peak_alpha))]
    if r_ratio > 0.001:
        stops.append((r_ratio, QColor(0, 0, 0, peak_alpha)))

    span = max(0.001, 1.0 - r_ratio)
    num_samples = 16
    for i in range(1, num_samples + 1):
        s = float(i) / float(num_samples)
        pos = min(1.0, r_ratio + s * span)
        if i == num_samples:
            a = 0
        else:
            win = (1.0 - s * s) ** 2
            gauss = math.exp(-3.0 * s * s)
            a = int(round(peak_alpha * gauss * win))
        stops.append((pos, QColor(0, 0, 0, max(0, min(255, a)))))

    _SHADOW_STOPS_CACHE[key] = stops
    return stops


def _paint_vector_rounded_shadow(
    painter, rect, radius: float, spread: float, peak_alpha: int, y_offset: float = 1.5
) -> None:
    """
    使用 100% 纯矢量 QPainter 梯度场（4 个 QRadialGradient 扇区 + 4 个 QLinearGradient 直边 + 中心块）
    绘制 C¹ 连续的无接缝高斯圆角阴影，零位图缓存、零阶梯条纹（Mach Banding）。
    """
    from PyQt5.QtCore import QRectF, QPointF
    from PyQt5.QtGui import QRadialGradient, QLinearGradient

    if spread <= 1.0 or peak_alpha <= 0:
        return

    sh_rect = QRectF(rect).translated(0.0, float(y_offset))
    w = sh_rect.width()
    h = sh_rect.height()
    r = float(min(max(1.0, radius), w * 0.5 - 0.5, h * 0.5 - 0.5))

    # 将内部圆心分割线对齐到整数像素边界，确保 3x3 矢量梯度块之间零重叠、零缝隙
    x0 = float(round(sh_rect.left() + r))
    x1 = float(round(sh_rect.right() - r))
    y0 = float(round(sh_rect.top() + r))
    y1 = float(round(sh_rect.bottom() - r))
    if x1 < x0:
        x0 = x1 = round(sh_rect.center().x())
    if y1 < y0:
        y0 = y1 = round(sh_rect.center().y())

    r_out = float(round(r + spread))
    r_ratio = min(0.95, max(0.0, r / max(1.0, r_out)))
    stops = _get_shadow_gradient_stops(r_ratio, peak_alpha)

    painter.save()
    # 9-patch 矩形分割边界位于整数像素且外边缘 alpha=0，关闭矩形边界抗锯齿可杜绝相邻分块亚像素接缝
    painter.setRenderHint( painter.Antialiasing, False )
    painter.setPen(Qt.NoPen)

    # 1. 四个圆角扇区 (QRadialGradient)
    corners = (
        (x0, y0, QRectF(x0 - r_out, y0 - r_out, r_out, r_out)),
        (x1, y0, QRectF(x1, y0 - r_out, r_out, r_out)),
        (x0, y1, QRectF(x0 - r_out, y1, r_out, r_out)),
        (x1, y1, QRectF(x1, y1, r_out, r_out)),
    )
    for cx, cy, c_rect in corners:
        rg = QRadialGradient(QPointF(cx, cy), r_out)
        rg.setStops(stops)
        painter.fillRect(c_rect, rg)

    # 2. 四条直边扩散带 (QLinearGradient，与圆角扇区在 x0/x1/y0/y1 处距离函数完全一致)
    if x1 > x0:
        lg_top = QLinearGradient(QPointF(x0, y0), QPointF(x0, y0 - r_out))
        lg_top.setStops(stops)
        painter.fillRect(QRectF(x0, y0 - r_out, x1 - x0, r_out), lg_top)

        lg_bot = QLinearGradient(QPointF(x0, y1), QPointF(x0, y1 + r_out))
        lg_bot.setStops(stops)
        painter.fillRect(QRectF(x0, y1, x1 - x0, r_out), lg_bot)

    if y1 > y0:
        lg_left = QLinearGradient(QPointF(x0, y0), QPointF(x0 - r_out, y0))
        lg_left.setStops(stops)
        painter.fillRect(QRectF(x0 - r_out, y0, r_out, y1 - y0), lg_left)

        lg_right = QLinearGradient(QPointF(x1, y0), QPointF(x1 + r_out, y0))
        lg_right.setStops(stops)
        painter.fillRect(QRectF(x1, y0, r_out, y1 - y0), lg_right)

    # 3. 中心与内核区
    if x1 > x0 and y1 > y0:
        painter.fillRect(QRectF(x0, y0, x1 - x0, y1 - y0), QColor(0, 0, 0, peak_alpha))

    painter.restore()


def paint_glass_card(painter, rect, radius: float, shadow: bool = True, alpha: int = None) -> None:
    """
    绘制浅色毛玻璃卡片：100% 纯矢量 QPainter 连续高斯投影 + 单次解析路径无锯齿圆角渲染。
    """
    from PyQt5.QtCore import QRectF, QPointF
    from PyQt5.QtGui import QPainterPath, QLinearGradient

    rect = QRectF(rect)
    w = rect.width()
    h = rect.height()
    if w <= 1.0 or h <= 1.0:
        return

    bg_a = GLASS_BG_RGBA[3] if alpha is None else int(alpha)
    r = float(min(max(0.0, radius), w * 0.5, h * 0.5))

    painter.save()
    painter.setRenderHint(painter.Antialiasing, True)

    if shadow:
        _paint_vector_rounded_shadow(
            painter, rect, r, spread=float(S(10)), peak_alpha=40, y_offset=float(SF(1.5))
        )

    # 1. 单次纯矢量路径填充主体，避免外边缘多次混色造成亚像素锯齿
    card_path = QPainterPath()
    card_path.addRoundedRect(rect, r, r)
    bg_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    bg_grad.setColorAt(0.0, QColor(255, 255, 255, bg_a))
    bg_grad.setColorAt(1.0, QColor(248, 250, 252, bg_a))
    painter.fillPath(card_path, bg_grad)

    # 2. 内置矢量细微边框环（向内缩进 0.65px，不触碰最外圈抗锯齿过渡像素）
    rim_path = QPainterPath()
    rim_path.setFillRule(Qt.OddEvenFill)
    rim_path.addRoundedRect(rect.adjusted(0.65, 0.65, -0.65, -0.65), max(0.0, r - 0.65), max(0.0, r - 0.65))
    rim_path.addRoundedRect(rect.adjusted(1.65, 1.65, -1.65, -1.65), max(0.0, r - 1.65), max(0.0, r - 1.65))
    painter.fillPath(rim_path, QColor(15, 23, 42, 26))

    painter.restore()


def paint_dark_hud_card(painter, rect, radius: float, shadow: bool = True, alpha: int = 244) -> None:
    """
    绘制 Apple macOS Dark Vibrancy 深色毛玻璃 HUD 卡片：
    100% 纯矢量 QPainter 连续梯度投影 + 单次 QPainterPath 零锯齿圆角 + 内置 Odd-Even 矢量镜面高光环。
    """
    from PyQt5.QtCore import QRectF, QPointF
    from PyQt5.QtGui import QPainterPath, QLinearGradient

    rect = QRectF(rect)
    w = rect.width()
    h = rect.height()
    if w <= 1.0 or h <= 1.0:
        return

    r = float(min(max(0.0, radius), w * 0.5, h * 0.5))
    bg_a = max(0, min(255, int(alpha)))

    painter.save()
    painter.setRenderHint(painter.Antialiasing, True)

    if shadow:
        _paint_vector_rounded_shadow(
            painter, rect, r, spread=float(S(10)), peak_alpha=88, y_offset=float(SF(1.6))
        )

    # 1. 单次纯矢量路径填充深色磨砂底板，保证最外圈圆角抗锯齿梯度绝对纯净
    card_path = QPainterPath()
    card_path.addRoundedRect(rect, r, r)
    bg_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    bg_grad.setColorAt(0.0, QColor(38, 38, 42, bg_a))
    bg_grad.setColorAt(1.0, QColor(25, 25, 28, bg_a))
    painter.fillPath(card_path, bg_grad)

    # 2. 内侧 1px 纯矢量镜面微光环（向内缩进 0.65px~1.65px，完全位于底板内部，不污染外边缘）
    if w > 4.0 and h > 4.0:
        rim_path = QPainterPath()
        rim_path.setFillRule(Qt.OddEvenFill)
        r_out = max(0.0, r - 0.65)
        r_in = max(0.0, r - 1.65)
        rim_path.addRoundedRect(rect.adjusted(0.65, 0.65, -0.65, -0.65), r_out, r_out)
        rim_path.addRoundedRect(rect.adjusted(1.65, 1.65, -1.65, -1.65), r_in, r_in)
        rim_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        rim_grad.setColorAt(0.0, QColor(255, 255, 255, 52))
        rim_grad.setColorAt(0.5, QColor(255, 255, 255, 28))
        rim_grad.setColorAt(1.0, QColor(255, 255, 255, 16))
        painter.fillPath(rim_path, rim_grad)

    painter.restore()


_current_theme_mode: str = "system"  # "system" | "dark" | "light"


def detect_system_dark_mode() -> bool:
    """读取 Windows 10/11 注册表 AppsUseLightTheme 判断系统当前是否为深色模式（0=深色，1=浅色）"""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except Exception:
        return False


def set_theme_mode(mode: str) -> None:
    """设置应用主题模式：'system'（跟随系统设置）| 'dark'（深色模式）| 'light'（浅色模式）"""
    global _current_theme_mode
    m = (mode or "system").strip().lower()
    _current_theme_mode = m if m in ("system", "dark", "light") else "system"


def get_theme_mode() -> str:
    """获取当前配置的主题模式字符串 ('system' | 'dark' | 'light')"""
    return _current_theme_mode


def is_dark_mode(mode: str = None) -> bool:
    """判断当前是否应使用深色主题（当 mode='system' 时实时读取系统深浅色设置）"""
    m = (mode or _current_theme_mode).strip().lower()
    if m == "dark":
        return True
    if m == "light":
        return False
    return detect_system_dark_mode()


def paint_hud_card(
    painter, rect, radius: float, shadow: bool = True, alpha: int = None, dark: bool = None
) -> None:
    """根据当前深浅色主题自动绘制 100% 纯矢量深色磨砂 HUD 卡片或浅色云母玻璃卡片"""
    use_dark = is_dark_mode() if dark is None else bool(dark)
    if use_dark:
        paint_dark_hud_card(painter, rect, radius, shadow=shadow, alpha=(244 if alpha is None else alpha))
    else:
        paint_glass_card(painter, rect, radius, shadow=shadow, alpha=(250 if alpha is None else alpha))


def get_tooltip_qss() -> str:
    """生成带动态 DPI 缩放的全局 QToolTip 样式（浅色卡片 + 深色文字，保证对比度）"""
    return f"""
    QToolTip {{
        background-color: #ffffff;
        color: {TEXT_MAIN};
        border: 1px solid {BORDER_STRONG};
        border-radius: {S(6)}px;
        padding: {S(6)}px {S(10)}px;
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
        font-size: {FS(12)}px;
    }}
    """


def get_dark_hud_tooltip_qss() -> str:
    """生成深色毛玻璃 HUD 专用的 QToolTip 样式"""
    return f"""
    QToolTip {{
        background-color: {DARK_BG};
        color: {DARK_TEXT};
        border: 1px solid {DARK_BORDER};
        border-radius: {S(6)}px;
        padding: {S(6)}px {S(10)}px;
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
        font-size: {FS(12)}px;
    }}
    """


def get_adaptive_tooltip_qss(dark: bool = None) -> str:
    """根据当前深浅色主题返回对应的 QToolTip 样式"""
    use_dark = is_dark_mode() if dark is None else bool(dark)
    return get_dark_hud_tooltip_qss() if use_dark else get_tooltip_qss()


def get_menu_qss() -> str:
    """生成高颜值无 Emoji 现代桌面右键菜单 QSS"""
    return f"""
    QMenu {{
        background-color: #ffffff;
        border: 1px solid {BORDER_STRONG};
        border-radius: {S(10)}px;
        padding: {S(6)}px;
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
        font-size: {FS(12)}px;
        color: {TEXT_MAIN};
    }}
    QMenu::item {{
        padding: {S(8)}px {S(26)}px {S(8)}px {S(14)}px;
        border-radius: {S(6)}px;
        margin: {S(1)}px {S(2)}px;
    }}
    QMenu::item:selected {{
        background-color: {ACCENT};
        color: #ffffff;
    }}
    QMenu::item:disabled {{
        color: #94a3b8;
    }}
    QMenu::separator {{
        height: 1px;
        background: {BORDER};
        margin: {S(5)}px {S(10)}px;
    }}
    """


def get_dark_hud_menu_qss() -> str:
    """生成 macOS Dark Vibrancy 风格的深色弹出菜单 QSS"""
    return f"""
    QMenu {{
        background-color: {DARK_BG};
        border: 1px solid {DARK_BORDER};
        border-radius: {S(10)}px;
        padding: {S(6)}px;
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
        font-size: {FS(12)}px;
        color: {DARK_TEXT};
    }}
    QMenu::item {{
        padding: {S(7)}px {S(24)}px {S(7)}px {S(12)}px;
        border-radius: {S(6)}px;
        margin: {S(1)}px {S(2)}px;
    }}
    QMenu::item:selected {{
        background-color: {HUD_ACCENT};
        color: #ffffff;
    }}
    QMenu::item:disabled {{
        color: #636366;
    }}
    QMenu::separator {{
        height: 1px;
        background: {DARK_BORDER};
        margin: {S(5)}px {S(10)}px;
    }}
    """


def get_adaptive_menu_qss(dark: bool = None) -> str:
    """根据当前深浅色主题返回对应的 QMenu 样式"""
    use_dark = is_dark_mode() if dark is None else bool(dark)
    return get_dark_hud_menu_qss() if use_dark else get_menu_qss()


from PyQt5.QtWidgets import QCheckBox as _QCheckBox


class MacToggleSwitch(_QCheckBox):
    """
    对齐 iOS / macOS System Settings 的胶囊拨杆开关 (Toggle Switch)：
    - 完全兼容 QCheckBox 的 isChecked() / setChecked() / toggled 信号
    - compact=False（默认，用于设置中心分组行）：左侧绘制说明文案，最右侧绘制胶囊拨杆
    - compact=True（用于工具栏/录屏/长截图行内开关）：左侧紧凑胶囊拨杆 + 右侧紧邻文案
    - 自动跟随当前系统/应用深浅色主题切换底轨与文字配色
    """

    def __init__(self, text: str = "", parent=None, compact: bool = False, dark: bool = None):
        super().__init__(text, parent)
        self.compact = compact
        self._force_dark = None  # 统一跟随全局 is_dark_mode() 动态切换黑白两套主题
        self.setCursor(__import__("PyQt5.QtCore", fromlist=["Qt"]).Qt.PointingHandCursor)
        self._font = make_font(12, bold=False)
        self.setFont(self._font)
        self._recalc_metrics()

    @property
    def dark(self) -> bool:
        return is_dark_mode() if self._force_dark is None else bool(self._force_dark)

    @dark.setter
    def dark(self, val: bool) -> None:
        self._force_dark = val
        self.update()

    def _recalc_metrics(self) -> None:
        from PyQt5.QtGui import QFontMetrics

        sw_w = S(36) if self.compact else S(42)
        sw_h = S(20) if self.compact else S(24)
        self._sw_w = sw_w
        self._sw_h = sw_h
        fm = QFontMetrics(self._font)
        tw = fm.horizontalAdvance(self.text()) if self.text() else 0
        if self.compact or tw == 0:
            total_w = sw_w + (S(7) + tw + S(4) if tw > 0 else S(4))
            total_h = max(sw_h + S(4), S(26)) if self.compact else max(sw_h + S(6), S(30))
            self.setFixedSize(total_w, total_h)
        else:
            self.setMinimumSize(sw_w + S(16) + tw, S(32))

    def sizeHint(self):
        from PyQt5.QtCore import QSize
        return QSize(max(self.minimumWidth(), self._sw_w + S(4)), max(self.minimumHeight(), self._sw_h + S(6)))

    def setText(self, text: str) -> None:
        super().setText(text)
        self._recalc_metrics()
        self.update()

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def paintEvent(self, event) -> None:
        from PyQt5.QtCore import Qt, QRectF, QPointF
        from PyQt5.QtGui import QPainter, QColor, QPen

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        if not self.isEnabled():
            p.setOpacity(0.45)

        use_dark = self.dark
        sw_w = float(self._sw_w)
        sw_h = float(self._sw_h)
        cy = self.height() * 0.5
        checked = self.isChecked()
        hovered = self.underMouse()

        if self.compact:
            sw_x = 1.0 if self.text() else (self.width() - sw_w) * 0.5
            sw_y = cy - sw_h * 0.5
            if self.text():
                p.setFont(self._font)
                txt_c = QColor(DARK_TEXT if use_dark else TEXT_MAIN)
                p.setPen(txt_c)
                txt_rc = QRectF(sw_x + sw_w + S(7), 0, self.width() - sw_w - S(7), self.height())
                p.drawText(txt_rc, Qt.AlignLeft | Qt.AlignVCenter, self.text())
        else:
            sw_x = (self.width() - sw_w - S(2)) if self.text() else (self.width() - sw_w) * 0.5
            sw_y = cy - sw_h * 0.5
            if self.text():
                p.setFont(self._font)
                txt_c = QColor(DARK_TEXT if use_dark else TEXT_MAIN)
                p.setPen(txt_c)
                txt_rc = QRectF(0, 0, max(10.0, sw_x - S(12)), self.height())
                p.drawText(txt_rc, Qt.AlignLeft | Qt.AlignVCenter, self.text())

        from PyQt5.QtGui import QPainterPath, QRadialGradient

        track_rc = QRectF(sw_x, sw_y, sw_w, sw_h)
        radius = sw_h * 0.5
        track_path = QPainterPath()
        track_path.addRoundedRect(track_rc, radius, radius)
        if checked:
            track_color = QColor(HUD_ACCENT if use_dark else ACCENT)
            if hovered:
                track_color = track_color.lighter(108)
            p.fillPath(track_path, track_color)
        else:
            if use_dark:
                track_color = QColor("#48484a" if hovered else "#3a3a3c")
                border_c = QColor(255, 255, 255, 34)
            else:
                track_color = QColor("#d1d1d6" if hovered else "#e5e5ea")
                border_c = QColor(0, 0, 0, 22)
            p.fillPath(track_path, track_color)
            rim = QPainterPath()
            rim.setFillRule(Qt.OddEvenFill)
            rim.addRoundedRect(track_rc.adjusted(0.5, 0.5, -0.5, -0.5), max(0.0, radius - 0.5), max(0.0, radius - 0.5))
            rim.addRoundedRect(track_rc.adjusted(1.5, 1.5, -1.5, -1.5), max(0.0, radius - 1.5), max(0.0, radius - 1.5))
            p.fillPath(rim, border_c)

        pad = SF(2.0)
        knob_d = sw_h - pad * 2.0
        knob_r = knob_d * 0.5
        knob_x = (sw_x + sw_w - pad - knob_d) if checked else (sw_x + pad)
        knob_y = sw_y + pad
        knob_center = QPointF(knob_x + knob_r, knob_y + knob_r)
        # 圆形滑块连续径向渐变微投影（严禁硬边偏心圆探出轨道底边）
        sh_center = QPointF(knob_center.x(), knob_center.y() + SF(0.8))
        sh_rad = knob_r + SF(1.6)
        sh_grad = QRadialGradient(sh_center, sh_rad)
        sh_grad.setColorAt(0.0, QColor(0, 0, 0, 55))
        sh_grad.setColorAt(0.65, QColor(0, 0, 0, 32))
        sh_grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        sh_path = QPainterPath()
        sh_path.addEllipse(sh_center, sh_rad, sh_rad)
        p.fillPath(sh_path.intersected(track_path), sh_grad)

        knob_path = QPainterPath()
        knob_path.addEllipse(QRectF(knob_x, knob_y, knob_d, knob_d))
        p.fillPath(knob_path, QColor("#ffffff"))
        p.end()


_arrow_icon_path = None


def _ensure_combo_arrow_icon() -> str:
    """在临时目录生成下拉框箭头 PNG（避免依赖 SVG 插件），返回 QSS 可用的正斜杠路径"""
    global _arrow_icon_path
    if _arrow_icon_path:
        return _arrow_icon_path
    import os
    import tempfile
    from PyQt5.QtCore import Qt, QPointF
    from PyQt5.QtGui import QPixmap, QPainter, QPen, QColor

    sz = S(12)
    pix = QPixmap(sz * 2, sz * 2)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(TEXT_SECONDARY), sz * 0.22)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    w = sz * 2.0
    p.drawPolyline(QPointF(w * 0.28, w * 0.40), QPointF(w * 0.50, w * 0.62), QPointF(w * 0.72, w * 0.40))
    p.end()
    path = os.path.join(tempfile.gettempdir(), "lumipin_combo_arrow.png")
    try:
        pix.save(path, "PNG")
        _arrow_icon_path = path.replace("\\", "/")
    except Exception:
        _arrow_icon_path = ""
    return _arrow_icon_path


def get_global_qss() -> str:
    """
    全局应用级 QSS（不设置通用 QWidget 背景，避免破坏半透明悬浮窗）：
    统一字体、下拉框箭头、细滚动条、输入框、复选框与 Tooltip。
    各窗口自身的 setStyleSheet 仍优先生效，这里只补齐缺失的公共细节。
    """
    arrow = _ensure_combo_arrow_icon()
    arrow_rule = f"image: url({arrow});" if arrow else ""
    return f"""
    QWidget {{
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    }}
    QComboBox {{
        padding-right: {S(26)}px;
        combobox-popup: 0;
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: center right;
        width: {S(24)}px;
        border: none;
        background: transparent;
    }}
    QComboBox::down-arrow {{
        {arrow_rule}
        width: {S(12)}px;
        height: {S(12)}px;
    }}
    QComboBox QAbstractItemView {{
        background: #ffffff;
        color: {TEXT_MAIN};
        border: 1px solid {BORDER_STRONG};
        border-radius: {S(6)}px;
        padding: {S(4)}px;
        outline: none;
        selection-background-color: {ACCENT_SOFT};
        selection-color: {ACCENT_HOVER};
        font-size: {FS(12)}px;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: {S(10)}px;
        margin: {S(2)}px;
    }}
    QScrollBar::handle:vertical {{
        background: #cbd5e1;
        border-radius: {S(3)}px;
        min-height: {S(28)}px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: #94a3b8;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: {S(10)}px;
        margin: {S(2)}px;
    }}
    QScrollBar::handle:horizontal {{
        background: #cbd5e1;
        border-radius: {S(3)}px;
        min-width: {S(28)}px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: #94a3b8;
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{
        width: 0px;
        height: 0px;
        border: none;
        background: transparent;
    }}
    QScrollBar::add-page, QScrollBar::sub-page {{
        background: transparent;
    }}
    QTextEdit, QPlainTextEdit {{
        selection-background-color: #bfdbfe;
        selection-color: {TEXT_MAIN};
    }}
    QLineEdit {{
        selection-background-color: #bfdbfe;
        selection-color: {TEXT_MAIN};
    }}
    QSlider::groove:horizontal {{
        height: {S(4)}px;
        background: #e2e8f0;
        border-radius: {S(2)}px;
    }}
    QSlider::sub-page:horizontal {{
        background: {ACCENT};
        border-radius: {S(2)}px;
    }}
    QSlider::sub-page:horizontal:disabled {{
        background: #cbd5e1;
    }}
    QSlider::handle:horizontal {{
        background: #ffffff;
        border: 1px solid #94a3b8;
        width: {S(14)}px;
        height: {S(14)}px;
        margin: -{S(6)}px 0;
        border-radius: {S(8)}px;
    }}
    QSlider::handle:horizontal:hover {{
        border: 1px solid {ACCENT};
    }}
    QSlider::handle:horizontal:disabled {{
        background: #f1f5f9;
        border: 1px solid #cbd5e1;
    }}
    {get_tooltip_qss()}
    """


def apply_app_theme(app) -> None:
    """
    在 QApplication 创建后调用：设置全局默认字体为 Microsoft YaHei UI，
    修复仅设置了 font-size 的 QSS 标题回退为宋体 (SimSun) 的问题，并注入全局 QSS。
    """
    font = QFont(Theme.FONT_UI)
    font.setPixelSize(FS(12))
    font.setStyleStrategy(QFont.PreferAntialias | QFont.PreferQuality)
    app.setFont(font)
    app.setStyleSheet(get_global_qss())


TOOLTIP_QSS = """
QToolTip {
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    padding: 5px 10px;
    font-family: "Microsoft YaHei UI";
    font-size: 10pt;
}
"""
