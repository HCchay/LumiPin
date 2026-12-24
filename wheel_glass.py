"""轮盘玻璃材质（液态玻璃 / 折中 / 经典毛玻璃）。

弹出瞬间截取轮盘背后的画面（四周多取一圈边距，模糊后边缘不会发暗），依次处理：
缩小 → 高斯模糊 → 提高饱和度 → 着色（背景过亮或过暗时逐像素加大比例，保证文字清晰）→
按扇区边缘法线 remap 折射（液态玻璃带轻微色散）→ 叠加边缘高光。

位移图、高光层和投影只取决于尺寸与风格，在后台线程预先算好并缓存；
每次弹出只做 截图 + 缩小模糊 + remap + 叠加，额外耗时在几毫秒级。
玻璃是弹出瞬间的静态快照，打开期间不随背景变化。

几何与 ActionWheel 保持一致（物理像素，DPR=1）：outer = min(w, h)/2 - S(8)，inner = 0.24R，
内外圈分界 0.59R、半间隙 0.014R，每个 45° 扇区沿侧边各退半间隙，中心圆半径 inner - S(5)。
扇区四角为圆角，半径由 corner_radius 给出（约为边长的 1.2%），与 ActionWheel 的扇区路径共用。

位移图和高光向块外延伸 EDGE_PAD 像素、沿用边缘处的值：扇区轮廓交给 Qt 的覆盖率抗锯齿，
边缘那圈半透明像素取到的仍是同一块玻璃的颜色，不会露出没有高光的底色。
细亮边按来光方向调整强度：左上朝光处最亮，右下背光处稍弱，与光线平行的边最淡。
"""
import collections
import ctypes
import logging
import math
import threading
from ctypes import wintypes

import numpy as np
from PyQt5.QtGui import QImage

log = logging.getLogger(__name__)

# 各项比例均相对轮盘边长 side：blur=模糊 σ，refract=最大折射位移，band=折射带宽度，power=折射衰减曲线，
# disp=色散强度，sat=饱和度倍数，tint=着色比例（深色主题, 浅色主题），spec=边缘高光强度，
# line=细亮边强度，rim=高光宽度。键名与 action_registry.GLASS_STYLES 保持一致。
STYLES = {
    "liquid": dict(blur=0.014, refract=0.065, band=0.085, power=1.8, disp=0.20, sat=1.70,
                   tint=(0.30, 0.30), spec=0.75, line=0.45, rim=0.016),
    "balanced": dict(blur=0.022, refract=0.035, band=0.060, power=2.0, disp=0.10, sat=1.50,
                     tint=(0.40, 0.38), spec=0.50, line=0.35, rim=0.013),
    "frosted": dict(blur=0.036, refract=0.0, band=0.050, power=2.2, disp=0.0, sat=1.30,
                    tint=(0.52, 0.50), spec=0.15, line=0.25, rim=0.010),
}
DEFAULT_STYLE = "liquid"
TINT = {True: (36, 31, 28), False: (252, 250, 250)}  # 着色（BGR）：深色主题为深灰，浅色主题接近白色
# 自适应着色的亮度界限（0~1）：深色主题的玻璃不亮于 0.42，浅色主题不暗于 0.62，文字和图标保持足够对比度。
LUMA_LIMIT = {True: 0.42, False: 0.62}
SHADOW_STRENGTH = {True: 0.42, False: 0.16}  # 投影最深处的不透明度，绘制时再乘以所在块的透明度
LIGHT = (-0.55, -0.835)  # 高光来光方向：左上方
CORNER = 0.012  # 扇区四角圆角半径与边长之比：520 像素时约 6 像素
EDGE_PAD = 2.0  # 位移图和高光向块外延伸的像素数
CENTER = 16  # 分块编号：0~15 为扇区（与轮盘槽位一致），16 为中心圆
CACHE_LIMIT = 3
SRCCOPY = 0x00CC0020


def normalize_style(style):
    return style if style in STYLES else DEFAULT_STYLE


def transparency_enabled():
    """读取 Windows「透明效果」开关；关闭时轮盘改用静态玻璃。读取失败按开启处理。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            value, _ = winreg.QueryValueEx(key, "EnableTransparency")
        return bool(value)
    except (ImportError, OSError, TypeError, ValueError):
        return True


def flush_compositor():
    """等桌面合成器把最近的窗口变化（例如刚隐藏的旧轮盘）刷新到屏幕；失败时直接跳过。"""
    try:
        ctypes.WinDLL("dwmapi").DwmFlush()
    except (AttributeError, OSError):
        pass


def _cv2():
    # 按需导入：首次在后台预热线程中加载，不拖慢启动和弹出。
    import cv2
    return cv2


def sampling(style, side):
    """返回 (缩小倍数, 截图四周的边距)。边距覆盖 3σ 模糊半径，取 4 的倍数。"""
    sigma = STYLES[normalize_style(style)]["blur"] * side
    factor = int(max(1, min(4, sigma // 2.5)))
    margin = int(math.ceil(3 * sigma / 4.0) * 4)
    return factor, margin


# ---------------------------------------------------------------- 几何（每个尺寸一次，后台线程）
def corner_radius(side):
    """扇区四角的圆角半径（像素），约为轮盘边长的 1.2%；ActionWheel 的扇区路径与这里的几何场共用。"""
    return max(1.0, side * CORNER)


def fit_corner(rho, r0, r1):
    """按扇区内外半径收紧圆角，保证同一扇区的四个圆角互不重叠（只在尺寸很小或外圈刚开始生长时生效）。"""
    return max(0.0, min(rho, (r1 - r0) * 0.45, r0 * 0.5, r1 * 0.25))


def _field(width, height, s8, s5):
    """逐像素几何场：到最近一块边缘的有符号距离（块内为正；硬最小值 / 拐角软化后的软最小值）、边缘外法线，
    以及所在块编号（0~15 扇区，16 中心圆，-1 空白）。
    扇区四角按 corner_radius 倒圆角，与 ActionWheel.sector 的路径一致；块外同样计算距离和法线，
    ext 标记块外 EDGE_PAD 像素以内的范围，位移图和高光在这里沿用边缘处的值。"""
    side = min(width, height)
    k = max(1.0, side * 0.012)  # 拐角软化半径：避免法线突变造成折射折痕
    cx, cy = width / 2.0, height / 2.0
    outer = max(1.0, side / 2.0 - s8)
    inner = outer * 0.24
    split, gap = outer * 0.59, outer * 0.014
    rings = ((inner, split - gap), (split + gap, outer))
    center_r = inner - s5
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    dx, dy = xs + 0.5 - cx, ys + 0.5 - cy
    r = np.hypot(dx, dy)
    rr = np.maximum(r, 1e-3)
    ux, uy = dx / rr, dy / rr
    theta = np.degrees(np.arctan2(-dy, dx))  # Qt 角度：逆时针为正，0° 在 3 点钟方向
    slot = np.mod(np.round((90.0 - theta) / 45.0), 8)
    c = 90.0 - 45.0 * slot
    phi = (theta - c + 180.0) % 360.0 - 180.0
    sgn = np.where(phi >= 0, 1.0, -1.0).astype(np.float32)
    aphi = np.abs(phi)
    # 共享 45° 分界线两侧各退 gap，得到与半径无关的固定像素缝隙。
    d_near = r * np.sin(np.radians(22.5 - aphi)) - gap
    d_far = r * np.sin(np.radians(22.5 + aphi)) - gap
    # 侧边是过圆心的射线；屏幕坐标下逆时针切向为 (-sinα, -cosα)，再按所在侧取外法线。
    a_near, a_far = np.radians(c + sgn * 22.5), np.radians(c - sgn * 22.5)
    n_near = (-sgn * np.sin(a_near), -sgn * np.cos(a_near))
    n_far = (sgn * np.sin(a_far), sgn * np.cos(a_far))
    best = np.full(r.shape, -1e9, np.float32)
    dsoft = np.zeros(r.shape, np.float32)
    nx = np.zeros(r.shape, np.float32)
    ny = np.zeros(r.shape, np.float32)
    label = np.full(r.shape, -1, np.int8)
    for ring, (r0, r1) in enumerate(rings):
        rho = fit_corner(corner_radius(side), r0, r1)
        d_in, d_out = r - r0, r1 - r
        ds = np.stack([d_in, d_out, d_near, d_far]).astype(np.float32)
        nxs = np.stack([-ux, ux, n_near[0], n_far[0]])
        nys = np.stack([-uy, uy, n_near[1], n_far[1]])
        m = ds.min(0)
        e = np.exp(-(ds - m) / k)
        total = e.sum(0)
        weight = e / total
        snx, sny = (weight * nxs).sum(0), (weight * nys).sum(0)
        # 圆角：同时距近侧侧边和内（外）弧不足 rho 时，距离和法线改按圆角圆心计算。
        # 圆角圆心距轮盘圆心 r0+rho（内弧一侧）或 r1-rho（外弧一侧），与侧边相距 rho。
        on_inner = d_in < d_out
        wa = rho - np.where(on_inner, d_in, d_out)
        wb = rho - d_near
        corner = (wa > 0) & (wb > 0)
        rc = np.where(on_inner, r0 + rho, r1 - rho)
        ac = np.radians(c + sgn * (22.5 - np.degrees(np.arcsin(np.minimum((rho+gap) / rc, 1.0)))))
        qx, qy = dx - rc * np.cos(ac), dy + rc * np.sin(ac)
        qd = np.maximum(np.hypot(qx, qy), 1e-3)
        sd = np.where(corner, rho - qd, m)
        # 越靠近圆角外缘，法线越接近圆角的径向；圆角与直边相接处与软化法线连续过渡。
        blend = np.where(corner, np.clip(np.minimum(wa, wb) / max(rho, 1e-3), 0.0, 1.0), 0.0)
        snx = snx + (qx / qd - snx) * blend
        sny = sny + (qy / qd - sny) * blend
        take = sd > best
        best = np.where(take, sd, best)
        dsoft = np.where(take, sd - k * np.log(total), dsoft)
        nx = np.where(take, snx, nx)
        ny = np.where(take, sny, ny)
        label = np.where(take, (slot + ring * 8).astype(np.int8), label)
    cd = center_r - r
    take = cd > best
    best = np.where(take, cd, best).astype(np.float32)
    dsoft = np.where(take, cd, dsoft).astype(np.float32)
    nx = np.where(take, ux, nx).astype(np.float32)
    ny = np.where(take, uy, ny).astype(np.float32)
    inside = best > 0
    label = np.where(inside, np.where(take, np.int8(CENTER), label), np.int8(-1)).astype(np.int8)
    return dict(dmin=best, dsoft=dsoft, nx=nx, ny=ny, inside=inside, ext=best > -EDGE_PAD, label=label,
                r=r.astype(np.float32), outer=outer)


def _refraction_offsets(fld, st, side):
    """折射位移（像素）：越靠近块边缘越大，方向朝块内侧取样，边缘处的背景因此被弯折、拉伸。
    块外 EDGE_PAD 像素以内沿用边缘处的位移，抗锯齿的边缘像素取到的仍是同一块玻璃折射后的颜色。"""
    band = max(2.0, side * st["band"])
    strength = side * st["refract"]
    t = np.clip(1.0 - fld["dsoft"] / band, 0.0, 1.0)
    mag = (strength * t ** st["power"] * fld["ext"]).astype(np.float32)
    return -fld["nx"] * mag, -fld["ny"] * mag


def _highlight(fld, st, side, dark):
    """边缘高光（BGRA，A 通道为 0）：左上方来光，朝光一侧较亮、背光一侧有较弱的反光，再加一圈很细的亮边。
    细亮边同样跟随来光方向：朝光的左上边约为基准强度的 1.2 倍，背光的右下边约 0.8 倍，与光线平行的边约 0.45 倍。
    高光向块外延伸 EDGE_PAD 像素并保持边缘处的值，轮廓由 Qt 抗锯齿决定，不再按像素中心硬切。"""
    norm = np.maximum(np.hypot(fld["nx"], fld["ny"]), 1e-3)
    facing = (fld["nx"] * LIGHT[0] + fld["ny"] * LIGHT[1]) / norm
    dpos = np.maximum(fld["dmin"], 0.0)
    rim = np.exp(-dpos / max(1.5, side * st["rim"]))
    spec = (np.clip(facing, 0, 1) ** 1.6 + 0.45 * np.clip(-facing, 0, 1) ** 1.6) * rim * st["spec"]
    line = np.clip(1.0 - dpos / 1.3, 0, 1) * st["line"]
    line *= 0.45 + 0.75 * np.clip(facing, 0, 1) ** 1.3 + 0.35 * np.clip(-facing, 0, 1) ** 1.3
    alpha = np.clip(spec + line, 0, 1) * fld["ext"] * (0.8 if dark else 1.0)
    a8 = (alpha * 255 + 0.5).astype(np.uint8)
    return _cv2().merge([a8, a8, a8, np.zeros_like(a8)])


def _shadow_tiles(fld, width, height, side):
    """每块各自的柔和投影（黑色、预乘 ARGB），返回 17 项 (x, y, QImage) 或 None。
    下移约 0.8% 边长、高斯 σ≈1.4% 边长；靠近控件边界处按半径平滑淡出，避免被方形边界硬切。
    分块保存是为了让空槽、外圈生长和禁用状态下的投影透明度跟随所在块变化。"""
    cv2 = _cv2()
    shift = max(1, int(round(side * 0.008)))
    sigma = max(1.0, side * 0.014)
    pad = int(math.ceil(3 * sigma))
    edge = side / 2.0
    t = np.clip((edge - fld["r"]) / max(1.0, edge - fld["outer"]), 0.0, 1.0)
    fade = (t * t * (3.0 - 2.0 * t)).astype(np.float32)
    label = fld["label"]
    tiles = []
    for index in range(CENTER + 1):
        ys, xs = np.nonzero(label == index)
        if not len(ys):
            tiles.append(None)
            continue
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        ty0, ty1 = max(0, y0 + shift - pad), min(height, y1 + shift + pad)
        tx0, tx1 = max(0, x0 - pad), min(width, x1 + pad)
        mask = np.zeros((ty1 - ty0, tx1 - tx0), np.float32)
        sy0, sy1 = max(0, ty0 - shift), min(height, ty1 - shift)
        if sy1 > sy0:
            mask[sy0 + shift - ty0:sy1 + shift - ty0] = label[sy0:sy1, tx0:tx1] == index
        blur = cv2.GaussianBlur(mask, (0, 0), sigma, borderType=cv2.BORDER_CONSTANT)
        blur *= fade[ty0:ty1, tx0:tx1]
        bgra = np.zeros((ty1 - ty0, tx1 - tx0, 4), np.uint8)
        bgra[..., 3] = np.clip(blur * 255 + 0.5, 0, 255).astype(np.uint8)
        image = QImage(bgra.data, tx1 - tx0, ty1 - ty0, bgra.strides[0], QImage.Format_ARGB32_Premultiplied)
        tiles.append((tx0, ty0, image.copy()))
    return tiles


class GlassGeometry:
    """一套「尺寸 + 风格」对应的预计算数据；创建后只读，可在线程之间共享。"""
    __slots__ = ("key", "width", "height", "side", "style", "margin", "factor", "maps", "alpha",
                 "shadows", "opaque")

    def __init__(self, **values):
        for name in self.__slots__:
            setattr(self, name, values[name])


def geometry_key(width, height, s8, s5, style):
    return int(width), int(height), int(s8), int(s5), normalize_style(style)


def build_geometry(key):
    """生成位移图（CV_16SC2 定点格式，remap 更快）、两种主题的高光层和分块投影。"""
    cv2 = _cv2()
    width, height, s8, s5, style = key
    if width < 16 or height < 16:
        raise ValueError("轮盘尺寸过小")
    st = STYLES[style]
    side = min(width, height)
    factor, margin = sampling(style, side)
    fld = _field(width, height, s8, s5)
    ox, oy = _refraction_offsets(fld, st, side)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    maps = []
    # 色散：B、G、R 三个通道的位移分别乘以 (1+disp, 1, 1-disp)，边缘出现很淡的彩边。
    for scale in ((1.0 + st["disp"], 1.0, 1.0 - st["disp"]) if st["disp"] else (1.0,)):
        mx = ((xs + 0.5 + margin + ox * scale) / factor - 0.5).astype(np.float32)
        my = ((ys + 0.5 + margin + oy * scale) / factor - 0.5).astype(np.float32)
        maps.append(cv2.convertMaps(mx, my, cv2.CV_16SC2))
    return GlassGeometry(
        key=key, width=width, height=height, side=side, style=style, margin=margin, factor=factor,
        maps=tuple(maps), alpha={dark: _highlight(fld, st, side, dark) for dark in (True, False)},
        shadows=tuple(_shadow_tiles(fld, width, height, side)),
        opaque=np.full((height, width), 255, np.uint8))


# ---------------------------------------------------------------- 后台预热与缓存
_lock = threading.Lock()
_cache = collections.OrderedDict()
_pending = {}
_failed = set()


def cached_geometry(key):
    with _lock:
        geo = _cache.get(key)
        if geo is not None:
            _cache.move_to_end(key)
        return geo


def prewarm(key, wait=False):
    """在后台线程生成几何缓存；已缓存、正在生成或曾经失败的尺寸不重复启动。
    wait=True 时等待生成完成并返回结果（测试与脚本使用）。"""
    with _lock:
        geo = _cache.get(key)
        if geo is not None:
            _cache.move_to_end(key)
            return geo
        if key in _failed:
            return None
        event = _pending.get(key)
        if event is None:
            event = _pending[key] = threading.Event()
            threading.Thread(target=_build_worker, args=(key, event), name="LumiGlass", daemon=True).start()
    if wait:
        event.wait()
        return cached_geometry(key)
    return None


def _build_worker(key, event):
    try:
        geo = build_geometry(key)
    except Exception:  # noqa: BLE001  几何生成失败只影响外观，轮盘继续使用静态玻璃
        log.warning("轮盘玻璃材质的几何缓存生成失败，改用静态玻璃：%s", key, exc_info=True)
        with _lock:
            _failed.add(key)
    else:
        with _lock:
            _cache[key] = geo
            _cache.move_to_end(key)
            while len(_cache) > CACHE_LIMIT:
                _cache.popitem(last=False)
    finally:
        with _lock:
            _pending.pop(key, None)
        event.set()


def clear_cache():
    with _lock:
        _cache.clear()
        _failed.clear()


# ---------------------------------------------------------------- 截图
class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


_gdi_api = None


def _gdi():
    """独立的 user32 / gdi32 实例：在这里设置 argtypes，不影响其他模块共享的 ctypes.windll。"""
    global _gdi_api
    if _gdi_api is None:
        user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        user32.GetDC.restype = wintypes.HDC
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.BitBlt.restype = wintypes.BOOL
        gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
        gdi32.GetDIBits.restype = ctypes.c_int
        gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                                    ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        _gdi_api = (user32, gdi32)
    return _gdi_api


def _grab(x, y, width, height):
    """GDI 截取屏幕矩形，返回自上而下的 BGRA 数组。
    只用 SRCCOPY、不带 CAPTUREBLT：分层窗口（包括轮盘自身）不会被截入，也不会让鼠标指针闪烁。"""
    user32, gdi32 = _gdi()
    screen = user32.GetDC(None)
    if not screen:
        raise OSError("GetDC 失败")
    memory = bitmap = None
    try:
        memory = gdi32.CreateCompatibleDC(screen)
        bitmap = gdi32.CreateCompatibleBitmap(screen, width, height)
        if not memory or not bitmap:
            raise OSError("创建截图位图失败")
        previous = gdi32.SelectObject(memory, bitmap)
        copied = gdi32.BitBlt(memory, 0, 0, width, height, screen, x, y, SRCCOPY)
        gdi32.SelectObject(memory, previous)  # GetDIBits 要求位图未被选入设备上下文
        if not copied:
            raise OSError("BitBlt 失败")
        info = _BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # 负值表示自上而下
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        pixels = np.empty((height, width, 4), np.uint8)
        lines = gdi32.GetDIBits(memory, bitmap, 0, height, pixels.ctypes.data, ctypes.byref(info), 0)
        if lines != height:
            raise OSError("GetDIBits 只读到 %d/%d 行" % (lines, height))
        return pixels
    finally:
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if memory:
            gdi32.DeleteDC(memory)
        user32.ReleaseDC(None, screen)


def capture(x, y, width, height, margin, bounds):
    """截取 (x, y, width, height) 四周各扩 margin 的屏幕区域，返回 BGRA 数组（高 height+2m、宽 width+2m）。
    截图范围限制在 bounds（所在屏幕的 x, y, w, h）之内，超出部分按镜像补齐，不会截到相邻屏幕或黑边。"""
    left, top = x - margin, y - margin
    right, bottom = x + width + margin, y + height + margin
    bx, by, bw, bh = bounds
    x0, y0 = max(left, bx), max(top, by)
    x1, y1 = min(right, bx + bw), min(bottom, by + bh)
    if x1 <= x0 or y1 <= y0:
        raise OSError("轮盘不在屏幕范围内")
    shot = _grab(x0, y0, x1 - x0, y1 - y0)
    pads = (y0 - top, bottom - y1, x0 - left, right - x1)
    if any(pads):
        cv2 = _cv2()
        shot = cv2.copyMakeBorder(shot, *pads, cv2.BORDER_REFLECT)
    return shot


# ---------------------------------------------------------------- 合成（每次弹出）
def _tint(vivid, gray, st, dark):
    """着色：按风格比例混入主题色；背景过亮（深色主题）或过暗（浅色主题）时逐像素加大比例，保证文字清晰。"""
    color = TINT[bool(dark)]
    base = st["tint"][0 if dark else 1]
    tint_luma = (0.114 * color[0] + 0.587 * color[1] + 0.299 * color[2]) / 255.0
    luma = gray.astype(np.float32) * (1.0 / 255)
    limit = LUMA_LIMIT[bool(dark)]
    if dark:
        need = (luma - limit) / np.maximum(luma - tint_luma, 1e-3)
    else:
        need = (limit - luma) / np.maximum(tint_luma - luma, 1e-3)
    weight = np.clip(np.maximum(need, base), 0.0, 1.0).astype(np.float32)
    plate = np.empty_like(vivid)
    plate[:] = color
    return _cv2().blendLinear(vivid, plate, 1.0 - weight, weight)


def render(shot, geo, dark):
    """把截图合成为玻璃材质，返回与轮盘控件同尺寸的 QImage（RGB32）。"""
    cv2 = _cv2()
    st = STYLES[geo.style]
    m, f = geo.margin, geo.factor
    full_h, full_w = geo.height + 2 * m, geo.width + 2 * m
    if shot.ndim != 3 or shot.shape[2] != 4 or shot.shape[:2] != (full_h, full_w):
        raise ValueError("截图尺寸与玻璃几何不一致")
    # 补到缩小倍数的整数倍，缩小比例严格等于 factor，位移图的坐标换算才准确。
    pad_h, pad_w = -full_h % f, -full_w % f
    if pad_h or pad_w:
        shot = cv2.copyMakeBorder(shot, 0, pad_h, 0, pad_w, cv2.BORDER_REFLECT)
    if f > 1:
        shot = cv2.resize(shot, ((full_w + pad_w) // f, (full_h + pad_h) // f), interpolation=cv2.INTER_AREA)
    small = cv2.cvtColor(shot, cv2.COLOR_BGRA2BGR)
    sigma = st["blur"] * geo.side / f
    if sigma > 0.3:
        small = cv2.GaussianBlur(small, (0, 0), sigma)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    vivid = cv2.addWeighted(small, st["sat"], cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR), 1.0 - st["sat"], 0)
    vivid = _tint(vivid, gray, st, dark)
    if len(geo.maps) == 3:
        channels = cv2.split(vivid)
        out = cv2.merge([cv2.remap(channels[i], geo.maps[i][0], geo.maps[i][1], cv2.INTER_LINEAR,
                                   borderMode=cv2.BORDER_REFLECT) for i in range(3)] + [geo.opaque])
    else:
        out = cv2.remap(cv2.cvtColor(vivid, cv2.COLOR_BGR2BGRA), geo.maps[0][0], geo.maps[0][1],
                        cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    # 高光按「滤色」方式叠加：out + (255 - out) × alpha，亮处不会溢出。
    out = cv2.add(out, cv2.multiply(cv2.bitwise_not(out), geo.alpha[bool(dark)], scale=1.0 / 255))
    return QImage(out.data, geo.width, geo.height, out.strides[0], QImage.Format_RGB32).copy()
