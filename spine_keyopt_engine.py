# -*- coding: utf-8 -*-
"""Spine 3.8 关键帧精简算法（纯计算，不读写文件、不依赖 PyQt）。

入口 :func:`optimize_skeleton`：对 ``spine38_format.load_spine_data`` 读出的数据逐个动画精简关键帧，
只通过 ``Channel.commit(kept)`` 原地修改数据，返回 :class:`OptimizeReport`。

主要规则（与 3.8 运行时一致）：

- 曲线按 3.8 的 11 点折线表求值：在下标 1..9 中找第一个 x≥p 的点，找不到取 10；stepped 恒为 0。
- 每条时间轴保留首帧和尾帧；stepped 段、采样点 x 不单调的贝塞尔段原样保留；保留帧的时间和数值不改；
  没有合并的段保留原曲线；合并段能用直线就写 linear，否则重新拟合贝塞尔。
- 骨骼 rotate / translate / scale / shear 按世界坐标偏差精简（份额循环 + 回退，最终偏差为独立校验的实测值）；
  color / twoColor、IK / transform / path 时间轴按数值容差精简；deform 按顶点世界坐标偏差精简；
  attachment / drawOrder 只删除与上一个保留帧相同的帧；event 一帧不动。
- 按数值容差精简的时间轴没有世界坐标校验，合并段新拟合的贝塞尔把 cy 限制在 [0, 1]，段内取值不会越过两端关键帧
  （例如 IK softness 不会因拟合变成负数；3.8 运行时 softness 为负时会把目标推远，开启 stretch 后骨骼会被拉长）。
  path spacing 的偏差会沿骨骼链逐根累加，容差按受约束骨骼数平分。
- 时间不严格递增、含 NaN / inf 的时间轴整条不动。其中“同一时刻有两个关键帧”（时间不减、其余正常）的
  骨骼 / deform 时间轴虽然不精简，仍作为不变的时间轴参与世界坐标校验：3.8 运行时在这个时刻直接切到后一帧，
  零时长的那一段不会被插值，求值方式与普通时间轴相同。

误差检验的思路：原曲线与新曲线都是关于时间的分段线性函数（3.8 用 11 点折线表近似贝塞尔），
两者之差的最大值一定出现在双方折点的并集上，因此单条时间轴的误差可以精确求出。
"""
import math
from dataclasses import dataclass

import numpy as np

__all__ = ['OptimizeCancelled', 'OptimizeReport', 'optimize_skeleton']

CURVE_LINEAR, CURVE_STEPPED, CURVE_BEZIER = 0, 1, 2
LINEAR = (CURVE_LINEAR,)
STEPPED = (CURVE_STEPPED,)

#: 按世界坐标偏差精简的骨骼时间轴
BONE_KINDS = ('rotate', 'translate', 'scale', 'shear')
#: 只做“与上一个保留帧相同则删除”的 token 时间轴
DEDUP_KINDS = ('attachment', 'drawOrder')

SAMPLE_RATE = 960.0          # 世界坐标校验的均匀采样频率（Hz），另并上原关键帧时间
COARSE_SAMPLES = 33          # 估算 R_b / P_b / Lmax 时的粗采样数（另加 setup 姿态）
MIN_RADIUS = 20.0            # R_b 下限（px）
MIN_PARENT_NORM = 1e-3       # P_b 下限，避免父骨骼缩放为 0 时容差无穷大
MIN_LMAX = 0.05              # deform 的 Lmax 下限
BONE_SHARE = 0.7             # 骨骼份额初值
DEFORM_SHARE = 0.3           # deform 份额初值
SHARE_DECAY = 0.75           # 超差时份额缩小的倍数
MAX_ROUNDS = 10              # 份额循环最多轮数，之后进入回退
CONSTRAINT_PX = 0.1          # 约束相关骨骼的世界坐标上限（px）
ROTATE_SPAN = 179.0          # 旋转合并段两端展开角之差的上限（度）
MIX_TOL = 0.001              # 约束 mix 类数值容差
PX_TOL = 0.05                # 约束 px 类数值容差（IK softness、path fixed 模式等）
PERCENT_TOL = 0.0001         # path percent 模式容差（路径总长的比例，路径长 1000 px 时约 0.1 px）
BLOCK_ELEMENTS = 400_000     # 校验时每块的元素上限（骨骼数或顶点列数 × 采样数）
CACHE_ELEMENTS = 400_000     # 原始世界矩阵整段缓存的上限（骨骼数 × 采样数）
FIT_MAX_ELEMENTS = 4_000_000  # 单段合并的折点数 × 列数上限；超出时不再延长这一段，限制大网格 deform 的内存占用
FIT_BLOCK_ELEMENTS = 1_000_000  # 贝塞尔候选精确评估时每块的元素上限（候选数 × 折点数 × 列数）
FIT_ACCEPT = 1.0             # 归一化误差 ≤ 1 视为满足容差
FIT_REFINE = 2.5             # 粗网格最优误差 ≤ 2.5 时在细网格上精修
TOP_CANDIDATES = 6           # 列数 > 4 时只对投影残差最小的前 6 个候选做精确评估


class OptimizeCancelled(Exception):
    """cancel.is_set() 时抛出。"""


@dataclass(frozen=True)
class OptimizeReport:
    """一份数据的精简结果。"""
    max_world_px: float = 0.0   # 骨骼 / 顶点最大世界坐标偏差（像素，独立校验得出的实测值）
    max_color: float = 0.0      # 颜色最大偏差，以 1/255 为单位
    warnings: tuple = ()        # 中文提示，去重并保持顺序
    channels_changed: int = 0   # 实际 commit 改动的时间轴数


# ---------------------------------------------------------------------------
# 3.8 曲线：11 点折线表与求值
# ---------------------------------------------------------------------------
_SM = np.arange(1, 10) / 10.0
#: 贝塞尔采样点闭式系数：x = _A·cx1 + _B·cx2 + _C（y 同理），下标 0 / 10 为端点 (0,0) / (1,1)
_A = np.concatenate(([0.0], 3.0 * (1.0 - _SM) ** 2 * _SM, [0.0]))
_B = np.concatenate(([0.0], 3.0 * (1.0 - _SM) * _SM ** 2, [0.0]))
_C = np.concatenate(([0.0], _SM ** 3, [1.0]))
_LIN = np.linspace(0.0, 1.0, 11)


def curve_kind(curve):
    """曲线类型；None（最后一帧）按 linear 处理。"""
    return CURVE_LINEAR if curve is None else int(curve[0])


def curve_table(curve):
    """返回 3.8 运行时的折线表 (xs, ys)，各 11 个点；stepped 返回 None。"""
    kind = curve_kind(curve)
    if kind == CURVE_STEPPED:
        return None
    if kind == CURVE_BEZIER:
        cx1, cy1, cx2, cy2 = (float(v) for v in curve[1:5])
        return _A * cx1 + _B * cx2 + _C, _A * cy1 + _B * cy2 + _C
    return _LIN, _LIN


def table_monotone(xs):
    """折线表的 x（含端点 0 与 1）是否严格递增；不递增的段不参与合并。"""
    return bool(np.all(np.diff(xs) > 0.0))


def curve_monotone(curve):
    """曲线在 3.8 运行时是否为普通的分段线性函数（linear 恒为真，stepped 恒为假）。"""
    table = curve_table(curve)
    return table is not None and table_monotone(table[0])


def _rows_percent(xs, ys, p):
    """逐行求 getCurvePercent：xs / ys 为 (T, 11)，p 为 (T,)，已夹到 [0, 1]。

    规则同 3.8：在下标 1..9 中找第一个 x≥p 的点 m，找不到时 m=10，再在 m-1 与 m 之间线性插值。
    """
    ge = xs[:, 1:10] >= p[:, None]
    m = np.where(ge.any(axis=1), ge.argmax(axis=1) + 1, 10)
    rows = np.arange(len(p))
    x0, x1 = xs[rows, m - 1], xs[rows, m]
    y0, y1 = ys[rows, m - 1], ys[rows, m]
    span = x1 - x0
    with np.errstate(divide='ignore', invalid='ignore'):
        w = np.where(span != 0.0, (p - x0) / np.where(span != 0.0, span, 1.0), 0.0)
    return y0 + (y1 - y0) * w


def curve_percent(curve, p):
    """与 3.8 CurveTimeline.getCurvePercent 一致（p 可为标量或数组）。"""
    arr = np.clip(np.asarray(p, dtype=np.float64), 0.0, 1.0)
    flat = arr.reshape(-1)
    table = curve_table(curve)
    if table is None:
        out = np.zeros_like(flat)
    elif curve_kind(curve) == CURVE_LINEAR:
        out = flat.copy()
    else:
        xs, ys = table
        out = _rows_percent(np.broadcast_to(xs, (len(flat), 11)), np.broadcast_to(ys, (len(flat), 11)), flat)
    out = out.reshape(arr.shape)
    return float(out) if out.ndim == 0 else out


def wrap_degrees(a):
    """3.8 RotateTimeline 的角度回绕：a - (16384 - floor(16384.499999999996 - a/360))·360，结果在 [-180, 180)。"""
    a = np.asarray(a, dtype=np.float64)
    return a - (16384.0 - np.floor(16384.499999999996 - a / 360.0)) * 360.0


def unwrap_rotation(raw):
    """把原始角度展开为 U：U[k+1] = U[k] + wrap(raw[k+1] - raw[k])，按 U 线性插值与运行时等价（模 360）。"""
    raw = np.asarray(raw, dtype=np.float64).reshape(-1)
    if len(raw) < 2:
        return raw.copy()
    out = np.empty_like(raw)
    out[0] = raw[0]
    out[1:] = raw[0] + np.cumsum(wrap_degrees(np.diff(raw)))
    return out


def _metric(err, pairs):
    """已按容差归一化的误差 (..., C) → 度量值 (...)：each 取逐列最大绝对值，pairs 取 xy 成对欧氏距离的最大值。"""
    if pairs:
        sq = err[..., 0::2] ** 2 + err[..., 1::2] ** 2
        return np.sqrt(sq.max(axis=-1))
    return np.abs(err).max(axis=-1)


def _interp_rows(x, xp, fp):
    """多列线性插值：xp (K,) 严格递增，fp (K, C)，x (M,) 落在 [xp[0], xp[-1]] 内 → (M, C)。"""
    k = np.clip(np.searchsorted(xp, x, side='right') - 1, 0, len(xp) - 2)
    x0, x1 = xp[k], xp[k + 1]
    span = x1 - x0
    with np.errstate(divide='ignore', invalid='ignore'):
        w = np.where(span > 0.0, (x - x0) / np.where(span > 0.0, span, 1.0), 0.0)
    w = np.clip(w, 0.0, 1.0)
    return fp[k] + w[:, None] * (fp[k + 1] - fp[k])


def valid_times(times):
    """时间全部有限且严格递增时返回 True。"""
    t = np.asarray(times, dtype=np.float64)
    return bool(np.all(np.isfinite(t)) and np.all(np.diff(t) > 0.0))


def repeated_times(times):
    """时间全部有限、不减，且至少有一处同一时刻的两个关键帧时返回 True（3.8 运行时按瞬间切换处理）。"""
    t = np.asarray(times, dtype=np.float64)
    if len(t) < 2 or not np.all(np.isfinite(t)):
        return False
    d = np.diff(t)
    return bool(np.all(d >= 0.0) and np.any(d == 0.0))


class _Sampler:
    """一条时间轴的向量化求值器（数值已是可线性插值的形式，旋转用展开角）。

    ``__call__(ts)`` 返回 ``(values (T, C), before)``：before 为早于首帧的掩码（这些行的值无意义，
    由调用方换成 setup 值）；晚于尾帧取最后一帧的值；前一帧下标 = searchsorted(times, t, 'right') - 1。
    """
    __slots__ = ('t', 'V', 'xs', 'ys', 'stepped', 'bezier', 'any_bezier')

    def __init__(self, times, values, curves):
        self.t = np.asarray(times, dtype=np.float64)
        self.V = np.asarray(values, dtype=np.float64).reshape(len(self.t), -1)
        segs = max(len(self.t) - 1, 0)
        self.xs = self.ys = None
        self.stepped = np.zeros(segs, dtype=bool)
        self.bezier = np.zeros(segs, dtype=bool)
        params = []
        for k in range(segs):
            kind = curve_kind(curves[k])
            if kind == CURVE_STEPPED:
                self.stepped[k] = True
            elif kind == CURVE_BEZIER:
                self.bezier[k] = True
                params.append([float(v) for v in curves[k][1:5]])
        self.any_bezier = bool(params)
        if params:
            par = np.asarray(params, dtype=np.float64)
            self.xs = np.tile(_LIN, (segs, 1))
            self.ys = self.xs.copy()
            self.xs[self.bezier] = _A * par[:, :1] + _B * par[:, 2:3] + _C
            self.ys[self.bezier] = _A * par[:, 1:2] + _B * par[:, 3:4] + _C

    def __call__(self, ts):
        t, V = self.t, self.V
        n, cols = V.shape
        ts = np.asarray(ts, dtype=np.float64)
        k = np.searchsorted(t, ts, side='right') - 1
        before = k < 0
        if n == 1:
            return np.repeat(V, len(ts), axis=0), before
        seg = np.clip(k, 0, n - 2)
        t0 = t[seg]
        dt = t[seg + 1] - t0
        with np.errstate(divide='ignore', invalid='ignore'):
            p = np.where(dt > 0.0, (ts - t0) / np.where(dt > 0.0, dt, 1.0), 0.0)
        p = np.clip(p, 0.0, 1.0)
        if self.any_bezier:
            rows = np.flatnonzero(self.bezier[seg])
            if len(rows):
                p = p.copy()
                p[rows] = _rows_percent(self.xs[seg[rows]], self.ys[seg[rows]], p[rows])
        p = np.where(self.stepped[seg], 0.0, p)
        v0 = V[seg]
        out = v0 + (V[seg + 1] - v0) * p[:, None]
        after = k >= n - 1
        if after.any():
            out[after] = V[-1]
        return out, before


# ---------------------------------------------------------------------------
# 单条数值时间轴：精确误差、贝塞尔拟合与贪心分段
# ---------------------------------------------------------------------------
_DA, _DB, _DC = np.diff(_A), np.diff(_B), np.diff(_C)


def _make_grid(values1, values2):
    """(cx1, cx2) 候选网格：返回 (cxs (G, 2), xs (G, 11))。"""
    g1, g2 = np.meshgrid(np.asarray(values1, dtype=np.float64), np.asarray(values2, dtype=np.float64),
                         indexing='ij')
    cxs = np.unique(np.stack([g1.ravel(), g2.ravel()], axis=1), axis=0)
    xs = _A[None, :] * cxs[:, :1] + _B[None, :] * cxs[:, 1:2] + _C[None, :]
    return cxs, xs


_COARSE = _make_grid(np.linspace(0.0, 1.0, 11), np.linspace(0.0, 1.0, 11))
_FINE_OFFSETS = np.linspace(-0.1, 0.1, 9)


def _fine_grid(cx1, cx2):
    """以 (cx1, cx2) 为中心、±0.1 范围的 9×9 细网格（夹到 [0, 1]）。"""
    return _make_grid(np.clip(cx1 + _FINE_OFFSETS, 0.0, 1.0), np.clip(cx2 + _FINE_OFFSETS, 0.0, 1.0))


class _Track:
    """单条数值时间轴的精简器。

    values 须是可线性插值的形式（旋转传展开角 U）。容差按列给出，误差先除以容差再按
    each（逐列最大）或 pairs（xy 成对欧氏距离）度量，归一化误差 ≤ 1 视为满足。

    原曲线折点：各帧时间，以及每个单调贝塞尔段内部的 9 个点（t_k + Δt·xs[m]，值 V_k + D_k·ys[m]）。
    硬边界：首尾帧、forced 中的帧、stepped 段与 x 不单调的贝塞尔段两端；合并只在相邻硬边界之间进行。
    bounded=True 时新拟合贝塞尔的 cy 限制在 [0, 1]：cx、cy 都在 [0, 1] 内时折线表的 y 都在 [0.001, 0.999]，
    3.8 的 getCurvePercent 落在 [0, 1]，段内取值一定在两端关键帧之间（用于没有世界坐标校验的时间轴）。
    """

    def __init__(self, times, values, curves, pairs=False, angle=False, forced=(), binary=False, bounded=False):
        self.t = np.asarray(times, dtype=np.float64)
        self.V = np.asarray(values, dtype=np.float64).reshape(len(self.t), -1)
        self.n, self.C = self.V.shape
        self.curves = list(curves)
        self.pairs = bool(pairs) and self.C % 2 == 0
        self.angle = bool(angle)
        self.binary = bool(binary)
        self.bounded = bool(bounded)
        self.inv = np.ones(self.C)
        self.allow_bezier = True
        self.hard = self._hard_bounds(forced)
        self._build()

    # -- 预处理 -------------------------------------------------------------
    def _hard_bounds(self, forced):
        n = self.n
        hard = {0, n - 1}
        hard.update(int(k) for k in forced if 0 < int(k) < n)
        self.smooth = np.zeros(max(n - 1, 0), dtype=bool)
        for k in range(n - 1):
            curve = self.curves[k]
            kind = curve_kind(curve)
            if kind == CURVE_LINEAR:
                continue
            if kind == CURVE_BEZIER and curve_monotone(curve):
                self.smooth[k] = True
                continue
            hard.update((k, k + 1))
        return sorted(hard)

    def _build(self):
        n, t, V = self.n, self.t, self.V
        if not self.smooth.any():
            self.bt, self.bv, self.idx = t, V, np.arange(n)
            return
        counts = np.ones(n, dtype=np.intp)
        counts[:-1] += 9 * self.smooth
        idx = np.concatenate(([0], np.cumsum(counts)[:-1]))
        bt = np.empty(int(counts.sum()))
        bv = np.empty((len(bt), self.C))
        bt[idx] = t
        bv[idx] = V
        for k in np.flatnonzero(self.smooth):
            xs, ys = curve_table(self.curves[k])
            s = idx[k] + 1
            bt[s:s + 9] = t[k] + (t[k + 1] - t[k]) * xs[1:10]
            bv[s:s + 9] = V[k] + (V[k + 1] - V[k]) * ys[1:10, None]
        self.bt, self.bv, self.idx = bt, bv, idx

    def sampler(self, kept=None):
        """原时间轴（kept 为 None）或精简结果的求值器。"""
        if kept is None:
            return _Sampler(self.t, self.V, self.curves)
        idx = [k for k, _ in kept]
        return _Sampler(self.t[idx], self.V[idx], [c for _, c in kept])

    # -- 单段拟合 -----------------------------------------------------------
    def _span(self, i, j, normalize=True):
        """第 i..j 帧之间原曲线折点的归一化时间 u、相对起点的值 N，以及起止差 D。"""
        a, b = self.idx[i], self.idx[j] + 1
        t0 = self.t[i]
        u = np.clip((self.bt[a:b] - t0) / (self.t[j] - t0), 0.0, 1.0)
        V0 = self.V[i]
        N = self.bv[a:b] - V0
        D = self.V[j] - V0
        if normalize:
            N = N * self.inv
            D = D * self.inv
        return u, N, D

    def fit(self, i, j):
        """尝试用一段曲线覆盖第 i..j 帧；成功返回 (曲线, 归一化误差)，否则返回 None。"""
        if (self.idx[j] - self.idx[i] + 1) * self.C > FIT_MAX_ELEMENTS:
            return None     # 跨度太长（大网格 deform）：按“拟合失败”处理，贪心分段会退回更短的段
        if self.angle and abs(self.V[j, 0] - self.V[i, 0]) > ROTATE_SPAN:
            return None
        u, N, Dn = self._span(i, j)
        err = float(_metric(u[:, None] * Dn - N, self.pairs).max())
        if err <= FIT_ACCEPT:
            return LINEAR, err
        if not self.allow_bezier:
            return None
        DD = float(Dn @ Dn)
        if DD <= 1e-18:
            return None
        q = (N @ Dn) / DD
        if self.C > 1:
            # 与 D 正交的分量不随曲线变化，它给出误差的下界；下界已超差时直接放弃
            orth = N - q[:, None] * Dn
            groups = self.C // 2 if self.pairs else self.C
            if math.sqrt(float((orth ** 2).sum(axis=1).max()) / groups) > FIT_ACCEPT:
                return None
        err, params = self._search(u, q, Dn, N, _COARSE)
        if err > FIT_ACCEPT:
            if err > FIT_REFINE:
                return None
            err, params = self._search(u, q, Dn, N, _fine_grid(params[0], params[2]))
            if err > FIT_ACCEPT:
                return None
        return self._quantize(u, Dn, N, params)

    def _search(self, u, q, Dn, N, grid):
        """在 (cx1, cx2) 网格上用最小二乘解 cy1 / cy2，返回精确误差最小的 (误差, (cx1, cy1, cx2, cy2))。"""
        cxs, xs = grid
        m = 1 + (xs[:, None, 1:10] < u[None, :, None]).sum(axis=2)          # (G, K)，单调表上即“第一个 x≥p”
        x0 = np.take_along_axis(xs, m - 1, axis=1)
        x1 = np.take_along_axis(xs, m, axis=1)
        w = (u[None, :] - x0) / (x1 - x0)
        al = _C[m - 1] + w * _DC[m - 1]
        be = _A[m - 1] + w * _DA[m - 1]
        ga = _B[m - 1] + w * _DB[m - 1]
        r = q[None, :] - al
        s11 = (be * be).sum(axis=1)
        s12 = (be * ga).sum(axis=1)
        s22 = (ga * ga).sum(axis=1)
        lam = 1e-9 * (s11 + s22) + 1e-12            # 极小的岭项：退化时偏向 cy = cx（即直线）
        a11, a22 = s11 + lam, s22 + lam
        b1 = (be * r).sum(axis=1) + lam * cxs[:, 0]
        b2 = (ga * r).sum(axis=1) + lam * cxs[:, 1]
        det = a11 * a22 - s12 * s12
        cy1 = np.clip((b1 * a22 - b2 * s12) / det, -2.0, 3.0)
        cy2 = np.clip((a11 * b2 - s12 * b1) / det, -2.0, 3.0)
        if self.bounded:
            # 先夹到 [0, 1]，再固定一个参数重解另一个（坐标下降），比单纯夹取更接近箱形约束下的最优解
            cy1 = np.clip(cy1, 0.0, 1.0)
            cy2 = np.clip((b2 - s12 * cy1) / a22, 0.0, 1.0)
            cy1 = np.clip((b1 - s12 * cy2) / a11, 0.0, 1.0)
        P = al + be * cy1[:, None] + ga * cy2[:, None]
        if self.C > 4:
            sel = np.argsort(((P - q[None, :]) ** 2).sum(axis=1))[:TOP_CANDIDATES]
        else:
            sel = np.arange(len(cxs))
        # 按折点分块求最大误差，结果与整块计算相同；避免大网格 deform 一次生成 (候选数, 折点数, 列数) 的大数组
        Ps = P[sel]
        e1 = np.zeros(len(sel))
        rows = max(1, FIT_BLOCK_ELEMENTS // max(1, len(sel) * self.C))
        for s in range(0, len(u), rows):
            part = Ps[:, s:s + rows, None] * Dn - N[None, s:s + rows, :]
            e1 = np.maximum(e1, _metric(part, self.pairs).max(axis=1))
        ux = xs[sel, 1:10]
        uy = _A[None, 1:10] * cy1[sel, None] + _B[None, 1:10] * cy2[sel, None] + _C[None, 1:10]
        Nb = _interp_rows(ux.ravel(), u, N).reshape(len(sel), 9, self.C)
        e2 = _metric(uy[:, :, None] * Dn - Nb, self.pairs).max(axis=1)
        err = np.maximum(e1, e2)
        g = int(np.argmin(err))
        k = sel[g]
        return float(err[g]), (float(cxs[k, 0]), float(cy1[k]), float(cxs[k, 1]), float(cy2[k]))

    def curve_error(self, u, Dn, N, curve):
        """单条曲线在 u 上的精确归一化误差（原折点 ∪ 新折点）。"""
        table = curve_table(curve)
        if table is None or not table_monotone(table[0]):
            return math.inf
        xs, ys = table
        K = len(u)
        P = _rows_percent(np.broadcast_to(xs, (K, 11)), np.broadcast_to(ys, (K, 11)), u)
        err = float(_metric(P[:, None] * Dn - N, self.pairs).max())
        if curve_kind(curve) == CURVE_BEZIER:
            Nb = _interp_rows(xs[1:10], u, N)
            err = max(err, float(_metric(ys[1:10, None] * Dn - Nb, self.pairs).max()))
        return err

    def _quantize(self, u, Dn, N, params):
        """量化贝塞尔参数：先试 4 位小数，再试 6 位，最后用原值；每次都重新校验。

        输出为二进制时再经过 float32 舍入，使校验值与文件读回的值完全一致。
        """
        for digits in (4, 6, None):
            vals = [float(v) if digits is None else round(float(v), digits) for v in params]
            vals[0] = min(max(vals[0], 0.0), 1.0)
            vals[2] = min(max(vals[2], 0.0), 1.0)
            if self.bounded:
                vals[1] = min(max(vals[1], 0.0), 1.0)
                vals[3] = min(max(vals[3], 0.0), 1.0)
            if self.binary:
                vals = [float(np.float32(v)) for v in vals]
            curve = (CURVE_BEZIER,) + tuple(v + 0.0 for v in vals)
            err = self.curve_error(u, Dn, N, curve)
            if err <= FIT_ACCEPT:
                return curve, err
        return None

    # -- 贪心分段 -----------------------------------------------------------
    def simplify(self, tol, allow_bezier=True, cancel=None):
        """按容差（标量或逐列）贪心分段（倍增 + 二分）。

        返回 kept = ``[(帧下标, 以该帧开头那一段的曲线), ...]``，最后一项的曲线为 None；
        没有合并的段（j = i + 1）保留原曲线。
        """
        tol = np.broadcast_to(np.asarray(tol, dtype=np.float64), (self.C,))
        if not np.all(tol > 0.0):
            # 容差为 0 或不是有效数值：整条保留
            return [(k, self.curves[k]) for k in range(self.n - 1)] + [(self.n - 1, None)]
        self.inv = 1.0 / np.minimum(tol, 1e300)
        self.allow_bezier = allow_bezier
        kept = []
        for lo, hi in zip(self.hard, self.hard[1:]):
            if hi == lo + 1:
                kept.append((lo, self.curves[lo]))
                continue
            i = lo
            while i < hi:
                if cancel is not None:
                    _check_cancel(cancel)
                ok_j, ok_c = i + 1, self.curves[i]
                fail = None
                cand = i + 2
                while cand <= hi:
                    result = self.fit(i, cand)
                    if result is None:
                        fail = cand
                        break
                    ok_j, ok_c = cand, result[0]
                    if cand == hi:
                        break
                    cand = min(i + 2 * (cand - i), hi)
                while fail is not None and fail - ok_j > 1:
                    mid = (ok_j + fail) // 2
                    result = self.fit(i, mid)
                    if result is None:
                        fail = mid
                    else:
                        ok_j, ok_c = mid, result[0]
                kept.append((i, ok_c))
                i = ok_j
        kept.append((self.n - 1, None))
        return kept

    def deviation(self, kept):
        """kept 相对原时间轴的精确最大偏差（逐列，原始单位）；只有合并段可能产生偏差。"""
        worst = np.zeros(self.C)
        for (i, curve), (j, _) in zip(kept, kept[1:]):
            if j == i + 1:
                continue
            u, N, D = self._span(i, j, normalize=False)
            table = curve_table(curve)
            if table is None:
                continue
            xs, ys = table
            K = len(u)
            P = _rows_percent(np.broadcast_to(xs, (K, 11)), np.broadcast_to(ys, (K, 11)), u)
            worst = np.maximum(worst, np.abs(P[:, None] * D - N).max(axis=0))
            if curve_kind(curve) == CURVE_BEZIER:
                Nb = _interp_rows(xs[1:10], u, N)
                worst = np.maximum(worst, np.abs(ys[1:10, None] * D - Nb).max(axis=0))
        return worst


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise OptimizeCancelled()


def _same_token(a, b):
    """token 是否相同（类型也必须一致，例如 None 与 MISSING 视为不同）。"""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    try:
        return bool(a == b)
    except (TypeError, ValueError):
        return False


def dedup_tokens(tokens):
    """attachment / drawOrder：只删除与“上一个保留帧”token 相同的帧，首尾帧保留。返回保留的帧下标。"""
    n = len(tokens)
    if n <= 2:
        return list(range(n))
    kept = [0]
    for k in range(1, n - 1):
        if not _same_token(tokens[k], tokens[kept[-1]]):
            kept.append(k)
    kept.append(n - 1)
    return kept



# ---------------------------------------------------------------------------
# 骨骼世界变换（与 3.8 Bone.updateWorldTransform 一致；skeleton 缩放为 1、位置为 0）
# ---------------------------------------------------------------------------
_RAD = math.pi / 180.0
#: local 数组各行依次为 rotation, x, y, scale_x, scale_y, shear_x, shear_y；
#: 时间轴写入的行与方式：(行号, 是否为乘法)。scale 时间轴的值是 setup 缩放的倍数，其余为叠加量。
_POSE_ROWS = {'rotate': ((0,), False), 'translate': ((1, 2), False),
              'scale': ((3, 4), True), 'shear': ((5, 6), False)}


def _local_linear(rot, shx, shy, sx, sy):
    """局部 2×2 矩阵 (la, lb, lc, ld)；角度为度，参数可为数组。"""
    rx = (rot + shx) * _RAD
    ry = (rot + 90.0 + shy) * _RAD
    return np.cos(rx) * sx, np.cos(ry) * sy, np.sin(rx) * sx, np.sin(ry) * sy


def _bone_world(local, parent_world, mode):
    """单根骨骼的世界变换：local 为 (7, T)，parent_world 为父骨骼的 (6, T)（根骨骼传 None）。返回 (6, T)。"""
    rot, x, y, sx, sy, shx, shy = local
    out = np.empty((6, local.shape[1]))
    if parent_world is None:
        out[0], out[1], out[2], out[3] = _local_linear(rot, shx, shy, sx, sy)
        out[4], out[5] = x, y
        return out
    pa, pb, pc, pd, px, py = parent_world
    out[4] = pa * x + pb * y + px
    out[5] = pc * x + pd * y + py
    if mode == 1:                                   # onlyTranslation
        out[0], out[1], out[2], out[3] = _local_linear(rot, shx, shy, sx, sy)
    elif mode == 2:                                 # noRotationOrReflection
        s = pa * pa + pc * pc
        ok = s > 1e-4
        ratio = np.abs(pa * pd - pb * pc) / np.where(ok, s, 1.0)
        qa = np.where(ok, pa, 0.0)
        qc = np.where(ok, pc, 0.0)
        qb = np.where(ok, qc * ratio, pb)
        qd = np.where(ok, qa * ratio, pd)
        prx = np.where(ok, np.arctan2(pc, pa), math.pi / 2 - np.arctan2(pd, pb)) / _RAD
        la, lb, lc, ld = _local_linear(rot - prx, shx, shy, sx, sy)
        out[0] = qa * la - qb * lc
        out[1] = qa * lb - qb * ld
        out[2] = qc * la + qd * lc
        out[3] = qc * lb + qd * ld
    elif mode in (3, 4):                            # noScale / noScaleOrReflection
        cos, sin = np.cos(rot * _RAD), np.sin(rot * _RAD)
        za = pa * cos + pb * sin
        zc = pc * cos + pd * sin
        s = np.hypot(za, zc)
        big = s > 1e-5
        f = np.where(big, 1.0 / np.where(big, s, 1.0), s)
        za, zc = za * f, zc * f
        s = np.hypot(za, zc)
        if mode == 3:
            s = np.where(pa * pd - pb * pc < 0.0, -s, s)
        r = math.pi / 2 + np.arctan2(zc, za)
        zb, zd = np.cos(r) * s, np.sin(r) * s
        la, lb, lc, ld = _local_linear(0.0, shx, shy, sx, sy)
        out[0] = za * la + zb * lc
        out[1] = za * lb + zb * ld
        out[2] = zc * la + zd * lc
        out[3] = zc * lb + zd * ld
    else:                                           # normal（未知模式也按 normal 处理）
        la, lb, lc, ld = _local_linear(rot, shx, shy, sx, sy)
        out[0] = pa * la + pb * lc
        out[1] = pa * lb + pb * ld
        out[2] = pc * la + pd * lc
        out[3] = pc * lb + pd * ld
    return out


def world_transforms(parents, modes, local, base=None, only=None):
    """按骨骼顺序计算世界变换。

    local 为 (B, 7, T)；返回 (B, 6, T)，各行依次为 a, b, c, d, worldX, worldY。
    同时给出 base 与 only（布尔掩码）时只重算 only 中的骨骼，其余取 base 的值（base 本身不会被修改）。
    父骨骼下标必须小于子骨骼下标。
    """
    count = local.shape[0]
    W = np.empty((count, 6, local.shape[2])) if base is None else base.copy()
    for i in range(count):
        if only is not None and not only[i]:
            continue
        p = int(parents[i])
        if p >= i:
            raise ValueError('父骨骼下标必须小于子骨骼下标')
        W[i] = _bone_world(local[i], W[p] if p >= 0 else None, int(modes[i]))
    return W


def _opnorm(a, b, c, d):
    """2×2 矩阵 [[a, b], [c, d]] 的最大奇异值（参数可为数组）。"""
    S = a * a + b * b + c * c + d * d
    det = a * d - b * c
    return np.sqrt(0.5 * (S + np.sqrt(np.maximum(S * S - 4.0 * det * det, 0.0))))


def _finite_max(values, default=0.0):
    """忽略 NaN 的最大值（+inf 保留）；没有有效值时返回 default。"""
    arr = np.asarray(values, dtype=np.float64)
    arr = arr[~np.isnan(arr)]
    return float(arr.max()) if arr.size else float(default)


def convex_hull(points):
    """二维点集的凸包顶点（单调链）；忽略非有限点，没有点时返回原点。

    |ΔA·p + Δt| 是 p 的凸函数，它在多边形上的最大值一定出现在顶点上，因此校验只需凸包顶点。
    """
    pts = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    pts = pts[np.all(np.isfinite(pts), axis=1)]
    if len(pts) == 0:
        return np.zeros((1, 2))
    pts = np.unique(pts, axis=0)                    # 按 x、再按 y 排序
    if len(pts) <= 2:
        return pts

    def chain(seq):
        out = []
        for px, py in seq:
            while len(out) >= 2:
                (ox, oy), (ax, ay) = out[-2], out[-1]
                if (ax - ox) * (py - oy) - (ay - oy) * (px - ox) > 0.0:
                    break
                out.pop()
            out.append((px, py))
        return out

    seq = [tuple(p) for p in pts.tolist()]
    lower = chain(seq)
    upper = chain(reversed(seq))
    return np.asarray(lower[:-1] + upper[:-1], dtype=np.float64)


_CONSTRAINT_LABELS = {'ik': 'IK', 'transform': '变换', 'path': '路径'}


def _index_in(value, size):
    """value 是 [0, size) 内的整数下标时返回 int，否则返回 None。"""
    try:
        index = int(value)
    except (TypeError, ValueError):
        return None
    return index if 0 <= index < size and index == value else None


class _Skeleton:
    """骨骼层级、setup 姿态、探针点（凸包）与各骨骼的世界坐标偏差上限。"""

    def __init__(self, data, tolerance_px):
        bones = list(data.bones)
        self.B = count = len(bones)
        parents = []
        for i, bone in enumerate(bones):
            p = _index_in(bone.parent, count) if bone.parent is not None else None
            if p is not None and p >= i:
                raise ValueError('父骨骼下标必须小于子骨骼下标')
            parents.append(-1 if p is None else p)
        self.parents = np.asarray(parents, dtype=np.intp)
        self.modes = [int(getattr(bone, 'transform_mode', 0) or 0) for bone in bones]
        self.setup = np.asarray([[b.rotation, b.x, b.y, b.scale_x, b.scale_y, b.shear_x, b.shear_y]
                                 for b in bones], dtype=np.float64).reshape(count, 7)
        # 祖先链（含自身，自下而上）与后代（含自身，按下标升序）
        self.ancestors = []
        for i in range(count):
            chain, p = [i], parents[i]
            while p >= 0:
                chain.append(p)
                p = parents[p]
            self.ancestors.append(chain)
        self.descendants = [[] for _ in range(count)]
        for i in range(count):
            for a in self.ancestors[i]:
                self.descendants[a].append(i)
        point_sets = data.bone_point_sets() if hasattr(data, 'bone_point_sets') else []
        self.hulls = [convex_hull(point_sets[i]) if i < len(point_sets) else np.zeros((1, 2))
                      for i in range(count)]
        self._init_constraints(data, float(tolerance_px))

    def _init_constraints(self, data, tol):
        """约束相关骨骼（受约束骨骼、目标骨骼、路径插槽骨骼及其带权重顶点的骨骼，连同全部祖先）用更小的上限。"""
        count = self.B
        slots = list(getattr(data, 'slots', ()) or ())
        related, kinds = set(), []
        for con in getattr(data, 'constraints', ()) or ():
            kind = getattr(con, 'kind', None)
            if kind in _CONSTRAINT_LABELS and kind not in kinds:
                kinds.append(kind)
            members = [b for b in (_index_in(v, count) for v in (getattr(con, 'bones', ()) or ())) if b is not None]
            target = getattr(con, 'target', None)
            if kind in ('ik', 'transform'):
                index = _index_in(target, count)
                if index is not None:
                    members.append(index)
            elif kind == 'path':
                slot = _index_in(target, len(slots))
                if slot is not None:
                    bone = _index_in(slots[slot].bone, count)
                    if bone is not None:
                        members.append(bone)
                    for att in getattr(data, 'attachments', ()) or ():
                        geo = getattr(att, 'geometry', None)
                        if att.slot == slot and att.type == 'path' and geo is not None and geo.weighted:
                            members.extend(b for b in (_index_in(v, count) for v in np.unique(geo.inf_bone).tolist())
                                           if b is not None)
            for m in members:
                related.update(self.ancestors[m])
        self.constraint_kinds = kinds
        self.related = related
        self.limits = np.full(count, tol)
        for b in related:
            self.limits[b] = min(tol, CONSTRAINT_PX)

    def constraint_warning(self, tol):
        """存在约束时的提示文字；没有约束时返回 None。"""
        if not self.constraint_kinds:
            return None
        names = ' / '.join(_CONSTRAINT_LABELS[k] for k in self.constraint_kinds)
        return f'含 {names} 约束：相关骨骼按 {min(tol, CONSTRAINT_PX):g} px 精简（校验未模拟约束求解）'



# ---------------------------------------------------------------------------
# 单个动画的精简
# ---------------------------------------------------------------------------
_FIXED_KINDS = ('color', 'twoColor', 'ik', 'transform', 'pathPosition', 'pathSpacing', 'pathMix')
_VALUE_WIDTH = {'rotate': 1, 'translate': 2, 'scale': 2, 'shear': 2, 'color': 4, 'twoColor': 7,
                'ik': 2, 'transform': 4, 'pathPosition': 1, 'pathSpacing': 1, 'pathMix': 2}
MAX_SAMPLES = 200_000        # 均匀采样点数上限（超长动画自动降低采样频率，关键帧时间始终参与）
_GEOMETRY_ERRORS = (ValueError, TypeError, AttributeError, IndexError, KeyError)


def _numeric_values(channel, width, repeat_ok=False):
    """数值时间轴可以参与精简时返回 (n, width) 的 float64 数组，否则返回 None。

    条件：时间有限且严格递增、数值全部有限、曲线数量与帧数一致。repeat_ok 为 True 时也接受
    同一时刻有两个关键帧的时间轴（见 :func:`repeated_times`），这类时间轴只用于求值、不做精简。
    """
    n = len(channel.times)
    if n == 0 or len(channel.curves) != n:
        return None
    if not (valid_times(channel.times) or (repeat_ok and repeated_times(channel.times))):
        return None
    try:
        values = np.asarray(channel.values, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if values.size != n * width:
        return None
    values = values.reshape(n, width)
    return values if np.all(np.isfinite(values)) else None


class _Item:
    """参与份额循环的一条时间轴：骨骼时间轴（bone 为骨骼下标）或 deform 时间轴（deform 为 deforms 下标）。"""
    __slots__ = ('channel', 'track', 'kind', 'bone', 'deform', 'n', 'scale_factor')

    def __init__(self, channel, track, kind, bone=None, deform=None):
        self.channel, self.track, self.kind = channel, track, kind
        self.bone, self.deform = bone, deform
        self.n = track.n
        self.scale_factor = 1.0


class _DeformShape:
    """deform 时间轴对应的顶点几何，用于计算顶点世界坐标（与 3.8 computeWorldVertices 一致）。"""

    def __init__(self, geo, bone_count):
        self.length = int(geo.deform_length)
        self.weighted = bool(geo.weighted)
        if self.weighted:
            self.inf_bone = np.asarray(geo.inf_bone, dtype=np.intp).reshape(-1)
            self.inf_xy = np.asarray(geo.inf_xy, dtype=np.float64).reshape(-1, 2)
            self.inf_w = np.asarray(geo.inf_w, dtype=np.float64).reshape(-1)
            vertex = np.asarray(geo.inf_vertex, dtype=np.int64).reshape(-1)
            count = len(self.inf_bone)
            if not (count and 2 * count == self.length and len(self.inf_xy) == count
                    and len(self.inf_w) == count and len(vertex) == count):
                raise ValueError('带权重顶点数据不完整')
            if self.inf_bone.min() < 0 or self.inf_bone.max() >= bone_count or np.any(np.diff(vertex) < 0):
                raise ValueError('带权重顶点数据不正确')
            self.starts = np.flatnonzero(np.concatenate(([True], np.diff(vertex) != 0)))
            self.bones = sorted(set(self.inf_bone.tolist()))
            coords = self.inf_xy
        else:
            self.bone = _index_in(geo.bone, bone_count)
            self.points = np.asarray(geo.points, dtype=np.float64).reshape(-1, 2)
            if self.bone is None or 2 * len(self.points) != self.length or not len(self.points):
                raise ValueError('顶点数据不完整')
            self.bones = [self.bone]
            coords = self.points
        if not np.all(np.isfinite(coords)):
            raise ValueError('顶点坐标无效')

    def world(self, W, off):
        """W 为 (B, 6, T) 世界变换，off 为 (T, length) 偏移 → 顶点世界坐标 (T, V, 2)。"""
        T = off.shape[0]
        if self.weighted:
            p = self.inf_xy[None] + off.reshape(T, -1, 2)
            a, b, c, d, x, y = (W[self.inf_bone, k].T for k in range(6))        # 各 (T, I)
            wx = (a * p[..., 0] + b * p[..., 1] + x) * self.inf_w
            wy = (c * p[..., 0] + d * p[..., 1] + y) * self.inf_w
            return np.stack([np.add.reduceat(wx, self.starts, axis=1),
                             np.add.reduceat(wy, self.starts, axis=1)], axis=-1)
        p = self.points[None] + off.reshape(T, -1, 2)
        a, b, c, d, x, y = (W[self.bone, k][:, None] for k in range(6))
        return np.stack([a * p[..., 0] + b * p[..., 1] + x, c * p[..., 0] + d * p[..., 1] + y], axis=-1)


class _AnimationJob:
    """一个动画的精简。

    骨骼与 deform 时间轴走“份额循环 + 回退”，是否满足容差以独立的世界坐标校验结果为准；
    其余时间轴按数值容差或去重处理。结果只放进 pending，由调用方在全部动画算完后统一 commit。
    """

    def __init__(self, data, skel, anim, color_tol, binary, cancel):
        self.data, self.skel = data, skel
        self.color_tol, self.binary, self.cancel = color_tol, binary, cancel
        self.pending = []           # [(channel, kept)]
        self.max_world = 0.0
        self.max_color = 0.0        # 0~1 单位
        self.invalid = 0            # 因时间 / 数值异常而原样保留的时间轴数
        self.repeated = 0           # 因同一时刻有两个关键帧而原样保留的时间轴数
        self.missing_geometry = 0   # 取不到网格顶点的 deform 时间轴数
        self.items = []             # 参与份额循环的 _Item
        self.evals = []             # [(kind, bone, 原始求值器, item 下标或 None)]，按通道顺序（后者覆盖前者）
        self.deforms = []           # [(item 下标或 None, _DeformShape, 原始求值器)]，全部参与校验
        self.fixed, self.tokens, self.key_times = [], [], []
        channels = list(anim.channels)
        ends = [float(ch.times[-1]) for ch in channels if len(ch.times) and np.isfinite(ch.times[-1])]
        self.duration = max(max(ends, default=0.0), 0.0)
        for ch in channels:
            if ch.kind in BONE_KINDS:
                self._add_bone(ch)
            elif ch.kind == 'deform':
                self._add_deform(ch)
            elif ch.kind in _FIXED_KINDS:
                self.fixed.append(ch)
            elif ch.kind in DEDUP_KINDS:
                self.tokens.append(ch)

    # -- 通道分类 -----------------------------------------------------------
    def _mark_invalid(self, ch, repeated=False):
        """记录原样保留的时间轴（不超过 2 帧的本来就不会精简，不计入）。

        repeated 为 True 表示只是同一时刻有两个关键帧、其余正常，提示里与数据异常分开说明。
        """
        if len(ch.times) > 2:
            if repeated:
                self.repeated += 1
            else:
                self.invalid += 1

    def _add_bone(self, ch):
        bone = _index_in(ch.target, self.skel.B)
        width = _VALUE_WIDTH[ch.kind]
        values = _numeric_values(ch, width) if bone is not None else None
        if values is None:
            # 原样保留；同一时刻有两个关键帧、其余正常时，仍作为不变的时间轴参与求值，否则不参与
            values = _numeric_values(ch, width, repeat_ok=True) if bone is not None else None
            self._mark_invalid(ch, repeated=values is not None)
            if values is None:
                return
            if ch.kind == 'rotate':
                values = unwrap_rotation(values[:, 0])[:, None]
            self.evals.append((ch.kind, bone, _Sampler(ch.times, values, ch.curves), None))
            self.key_times.append(np.asarray(ch.times, dtype=np.float64))
            return
        if ch.kind == 'rotate':
            values = unwrap_rotation(values[:, 0])[:, None]
        index = None
        if len(values) > 2:
            track = _Track(ch.times, values, ch.curves, pairs=width == 2, angle=ch.kind == 'rotate',
                           binary=self.binary)
            item = _Item(ch, track, ch.kind, bone=bone)
            if ch.kind == 'scale':
                # 缩放倍数整体小于 1 时，同样的数值误差对应更大的相对变化，容差相应收紧
                item.scale_factor = min(max(float(np.abs(values).max()), 0.01), 1.0)
            index = len(self.items)
            self.items.append(item)
            sampler = track.sampler()
        else:
            sampler = _Sampler(ch.times, values, ch.curves)
        self.evals.append((ch.kind, bone, sampler, index))
        self.key_times.append(np.asarray(ch.times, dtype=np.float64))

    def _add_deform(self, ch):
        try:
            shape = _DeformShape(self.data.deform_geometry(ch), self.skel.B)
        except _GEOMETRY_ERRORS:
            self.missing_geometry += 1
            return
        values = _numeric_values(ch, shape.length)
        if values is None:
            # 与骨骼时间轴相同：同一时刻有两个关键帧、其余正常时仍按原样参与顶点校验
            values = _numeric_values(ch, shape.length, repeat_ok=True)
            self._mark_invalid(ch, repeated=values is not None)
            if values is not None:
                self.deforms.append((None, shape, _Sampler(ch.times, values, ch.curves)))
                self.key_times.append(np.asarray(ch.times, dtype=np.float64))
            return
        index = None
        if len(values) > 2:
            track = _Track(ch.times, values, ch.curves, pairs=True, binary=self.binary)
            index = len(self.items)
            self.items.append(_Item(ch, track, 'deform', deform=len(self.deforms)))
            sampler = track.sampler()
        else:
            sampler = _Sampler(ch.times, values, ch.curves)
        self.deforms.append((index, shape, sampler))
        self.key_times.append(np.asarray(ch.times, dtype=np.float64))

    # -- 固定容差与去重 -----------------------------------------------------
    def _fixed_tolerance(self, ch):
        """返回 (逐列容差, 必须保留的帧)；IK 的 bend / compress / stretch 变化的帧必须保留。"""
        kind = ch.kind
        if kind in ('color', 'twoColor'):
            return self.color_tol, ()
        if kind == 'ik':
            steps = ch.steps
            if steps is None:
                return np.array([MIX_TOL, PX_TOL]), ()
            if len(steps) != len(ch.times):
                return None, ()
            forced = [k for k in range(1, len(steps)) if not _same_token(steps[k], steps[k - 1])]
            return np.array([MIX_TOL, PX_TOL]), forced
        if kind in ('transform', 'pathMix'):
            return MIX_TOL, ()
        cons = list(getattr(self.data, 'constraints', ()) or ())
        index = _index_in(ch.target, len(cons))
        con = cons[index] if index is not None else None
        mode = None
        if con is not None and getattr(con, 'kind', None) == 'path':
            mode = con.position_mode if kind == 'pathPosition' else con.spacing_mode
        if kind == 'pathPosition':
            return (PX_TOL if mode == 0 else PERCENT_TOL), ()
        # spacing 的偏差会沿骨骼链逐根累加（3.8 PathConstraint 里每根骨骼 position += space），按骨骼数平分容差
        bones = getattr(con, 'bones', None) if con is not None else None
        count = max(1, len(bones)) if bones is not None else 1
        return (PX_TOL if mode in (0, 1) else PERCENT_TOL) / count, ()

    def _run_fixed(self):
        for ch in self.fixed:
            width = _VALUE_WIDTH[ch.kind]
            values = _numeric_values(ch, width)
            loose = values if values is not None else _numeric_values(ch, width, repeat_ok=True)
            tol, forced = self._fixed_tolerance(ch) if loose is not None else (None, ())
            if values is None or tol is None:
                self._mark_invalid(ch, repeated=loose is not None and tol is not None)
                continue
            if len(values) <= 2:
                continue
            _check_cancel(self.cancel)
            # 这类时间轴没有世界坐标校验：新贝塞尔限制在两端关键帧之间，避免 softness / mix 被拟合成越界值
            track = _Track(ch.times, values, ch.curves, forced=forced, binary=self.binary, bounded=True)
            kept = track.simplify(tol, cancel=self.cancel)
            if ch.kind in ('color', 'twoColor'):
                self.max_color = max(self.max_color, _finite_max(track.deviation(kept)))
            if len(kept) < len(values):
                self.pending.append((ch, kept))
        for ch in self.tokens:
            n = len(ch.times)
            if n <= 2:
                continue
            if not valid_times(ch.times) or len(ch.values) != n:
                self._mark_invalid(ch, repeated=repeated_times(ch.times) and len(ch.values) == n)
                continue
            kept = dedup_tokens(list(ch.values))
            if len(kept) < n:
                self.pending.append((ch, [(k, None) for k in kept]))

    # -- 世界坐标校验 -------------------------------------------------------
    def _build_samples(self):
        """校验采样：960 Hz 均匀网格 ∪ 骨骼与 deform 时间轴的折点时间（关键帧及原贝塞尔段内部的 9 个点）
        ∪ 动画时长，限制在 [0, 时长]。合并后新贝塞尔段的内部折点在每次校验时另行加入。"""
        dur = self.duration
        rate = SAMPLE_RATE if dur * SAMPLE_RATE <= MAX_SAMPLES else MAX_SAMPLES / dur
        grid = np.arange(int(math.floor(dur * rate)) + 1) / rate
        breaks = [item.track.bt for item in self.items]
        ts = np.concatenate([grid, [dur]] + self.key_times + breaks)
        self.ts = np.unique(np.clip(ts[np.isfinite(ts)], 0.0, dur))
        widest = max([self.skel.B] + [shape.length for _, shape, _ in self.deforms])
        step = max(32, BLOCK_ELEMENTS // max(widest, 1))
        self.block_step = step
        self.blocks = [(s, min(s + step, len(self.ts))) for s in range(0, len(self.ts), step)]
        self.cache_world = self.skel.B * len(self.ts) <= CACHE_ELEMENTS
        self._w0 = {}

    def _local(self, ts, samplers, mask=None):
        """各骨骼的局部姿态 (B, 7, T)：从 setup 出发叠加时间轴；早于首帧取 setup；mask 外的骨骼保持 setup。"""
        skel = self.skel
        L = np.repeat(skel.setup[:, :, None], len(ts), axis=2)
        for (kind, bone, _, _), sampler in zip(self.evals, samplers):
            if mask is not None and not mask[bone]:
                continue
            vals, before = sampler(ts)
            rows, mul = _POSE_ROWS[kind]
            for col, row in enumerate(rows):
                base = skel.setup[bone, row]
                value = base * vals[:, col] if mul else base + vals[:, col]
                L[bone, row] = np.where(before, base, value)
        return L

    def _estimate(self):
        """粗采样（setup 姿态 + 33 个均匀时间点）估算容差换算系数。

        R_b：骨骼自身及后代探针点到该骨骼世界原点的最大距离（≥ 20）；P_b：父骨骼世界矩阵最大奇异值
        （根骨骼为 1，≥ 1e-3）；deform 的 Lmax：相关骨骼世界矩阵最大奇异值（≥ 0.05）。
        """
        skel = self.skel
        ts = np.linspace(0.0, self.duration, COARSE_SAMPLES)
        L = np.concatenate([skel.setup[:, :, None], self._local(ts, self.orig_samplers)], axis=2)
        W = world_transforms(skel.parents, skel.modes, L)
        norms = np.nan_to_num(_opnorm(W[:, 0], W[:, 1], W[:, 2], W[:, 3]), nan=0.0, posinf=math.inf)
        self.R = np.full(skel.B, MIN_RADIUS)
        self.P = np.ones(skel.B)
        points = {}
        for b in sorted({item.bone for item in self.items if item.bone is not None}):
            p = skel.parents[b]
            if p >= 0:
                self.P[b] = max(float(norms[p].max()), MIN_PARENT_NORM)
            radius = 0.0
            for i in skel.descendants[b]:
                if i not in points:
                    H = skel.hulls[i]
                    points[i] = (H[:, 0:1] * W[i, 0] + H[:, 1:2] * W[i, 1] + W[i, 4],
                                 H[:, 0:1] * W[i, 2] + H[:, 1:2] * W[i, 3] + W[i, 5])
                X, Y = points[i]
                radius = max(radius, _finite_max(np.hypot(X - W[b, 4], Y - W[b, 5])))
            self.R[b] = max(radius, MIN_RADIUS)
        self.lmax = [max(max(float(norms[b].max()) for b in shape.bones), MIN_LMAX) for _, shape, _ in self.deforms]
        self.deform_limit = [min(float(skel.limits[b]) for b in shape.bones) for _, shape, _ in self.deforms]

    def _tolerance(self, item, share):
        """份额 share 下该时间轴的数值容差（由世界坐标上限换算）。"""
        if item.bone is None:
            d = item.deform
            return share * self.deform_limit[d] / self.lmax[d]
        b = item.bone
        lim = share * float(self.skel.limits[b])
        if item.kind == 'translate':
            return lim / self.P[b]
        if item.kind == 'scale':
            return lim * item.scale_factor / self.R[b]
        return math.degrees(lim / self.R[b])             # rotate / shear（度）

    def _orig_world(self, k, ts):
        W = self._w0.get(k)
        if W is None:
            W = world_transforms(self.skel.parents, self.skel.modes, self._local(ts, self.orig_samplers))
            if self.cache_world:
                self._w0[k] = W
        return W

    @staticmethod
    def _offsets(sampler, ts):
        """deform 偏移；早于首帧时没有 deform（偏移为 0）。"""
        vals, before = sampler(ts)
        if before.any():
            vals[before] = 0.0
        return vals

    def _new_breaks(self, current):
        """合并后新贝塞尔段内部的 9 个折点时间（这些时刻单条时间轴的误差可能最大，须一并校验）。"""
        out = []
        for idx, kept in current.items():
            t = self.items[idx].track.t
            for (i, curve), (j, _) in zip(kept, kept[1:]):
                if j > i + 1 and curve_kind(curve) == CURVE_BEZIER:
                    out.append(t[i] + (t[j] - t[i]) * curve_table(curve)[0][1:10])
        if not out:
            return np.zeros(0)
        ts = np.concatenate(out)
        return np.unique(np.clip(ts[np.isfinite(ts)], 0.0, self.duration))

    def _verify(self, current, tick=None):
        """current：{item 下标: kept}（只含有改动的时间轴）。返回 (各骨骼误差 (B,), 各 deform 误差 (D,))，单位 px。
        tick(f) 可选，每校验完一块报告一次本次校验的完成比例（0~1）。

        骨骼误差 = max |ΔA·p + Δt|（p 为该骨骼探针点的凸包顶点）；deform 误差为顶点世界坐标的最大偏移。
        采样点含全部折点，相邻采样点之间各时间轴的值都是线性的，采样最大值与连续最大值只差二阶小量。
        """
        skel = self.skel
        errs_b = np.zeros(skel.B)
        errs_d = np.zeros(len(self.deforms))
        new = {idx: self.items[idx].track.sampler(kept) for idx, kept in current.items()}
        affected = np.zeros(skel.B, dtype=bool)
        for idx in current:
            bone = self.items[idx].bone
            if bone is not None:
                affected[skel.descendants[bone]] = True
        dirty = [d for d, (idx, shape, _) in enumerate(self.deforms) if idx in new or affected[shape.bones].any()]
        if not affected.any() and not dirty:
            return errs_b, errs_d
        ctx = (new, [new.get(ev[3], ev[2]) for ev in self.evals], affected, np.flatnonzero(affected), dirty)
        extra = self._new_breaks(current)
        step = self.block_step
        total = len(self.blocks) + (len(extra) + step - 1) // step
        done = 0
        for k, (s, e) in enumerate(self.blocks):
            _check_cancel(self.cancel)
            ts = self.ts[s:e]
            self._verify_block(ts, self._orig_world(k, ts), ctx, errs_b, errs_d)
            done += 1
            if tick is not None:
                tick(done / total)
        for s in range(0, len(extra), step):
            _check_cancel(self.cancel)
            ts = extra[s:s + step]
            W0 = world_transforms(skel.parents, skel.modes, self._local(ts, self.orig_samplers))
            self._verify_block(ts, W0, ctx, errs_b, errs_d)
            done += 1
            if tick is not None:
                tick(done / total)
        return errs_b, errs_d

    def _verify_block(self, ts, W0, ctx, errs_b, errs_d):
        """在一组采样时间上比较新旧姿态，把各骨骼 / deform 的最大偏差累计到 errs_b / errs_d。"""
        skel = self.skel
        new, samplers, affected, bones, dirty = ctx
        W1 = W0
        if len(bones):
            W1 = world_transforms(skel.parents, skel.modes, self._local(ts, samplers, affected),
                                  base=W0, only=affected)
        for b in bones:
            H = skel.hulls[b]
            d = W1[b] - W0[b]
            dx = H[:, 0:1] * d[0] + H[:, 1:2] * d[1] + d[4]
            dy = H[:, 0:1] * d[2] + H[:, 1:2] * d[3] + d[5]
            errs_b[b] = max(errs_b[b], _finite_max(np.hypot(dx, dy)))
        for dd in dirty:
            idx, shape, sampler = self.deforms[dd]
            off0 = self._offsets(sampler, ts)
            off1 = self._offsets(new[idx], ts) if idx in new else off0
            diff = shape.world(W1, off1) - shape.world(W0, off0)
            errs_d[dd] = max(errs_d[dd], _finite_max(np.hypot(diff[..., 0], diff[..., 1])))

    # -- 份额循环与回退 -----------------------------------------------------
    def run(self, tick=None):
        """执行精简；tick(f) 报告本动画内的进度（0~1）。"""
        with np.errstate(all='ignore'):
            self._run_fixed()
            if self.items:
                self._run_world(tick)

    def _run_world(self, tick):
        skel = self.skel
        self.orig_samplers = [ev[2] for ev in self.evals]
        self._build_samples()
        self._estimate()
        limits_b = skel.limits * (1.0 + 1e-9) + 1e-12
        limits_d = np.asarray(self.deform_limit, dtype=np.float64) * (1.0 + 1e-9) + 1e-12
        share_b = np.full(skel.B, BONE_SHARE)
        share_d = np.full(len(self.deforms), DEFORM_SHARE)
        cache = {}
        rounds = max(1, int(MAX_ROUNDS))   # 至少跑一轮，保证 current / errs_* 已定义
        count = len(self.items)
        for rnd in range(rounds):
            _check_cancel(self.cancel)
            # 第 rnd 轮占本动画进度的 [1 - 0.5^rnd, 1 - 0.5^(rnd+1)]：前一半给拟合，后一半给校验
            step_tick = None
            if tick is not None:
                lo, hi = 1.0 - 0.5 ** rnd, 1.0 - 0.5 ** (rnd + 1)

                def step_tick(f, lo=lo, hi=hi):
                    tick(lo + (hi - lo) * f)
            current = {}
            for idx, item in enumerate(self.items):
                share = float(share_b[item.bone] if item.bone is not None else share_d[item.deform])
                kept = cache.get((idx, share))
                if kept is None:
                    kept = cache[(idx, share)] = item.track.simplify(self._tolerance(item, share), cancel=self.cancel)
                if len(kept) < item.n:
                    current[idx] = kept
                if step_tick is not None:
                    step_tick(0.5 * (idx + 1) / count)
            errs_b, errs_d = self._verify(current, None if step_tick is None else (lambda f: step_tick(0.5 + 0.5 * f)))
            if step_tick is not None:
                step_tick(1.0)
            over_b = np.flatnonzero(errs_b > limits_b)
            over_d = np.flatnonzero(errs_d > limits_d)
            if not len(over_b) and not len(over_d):
                break
            # 超差骨骼及其祖先、超差 deform 及其相关骨骼（连同祖先）的份额各缩小一次
            marked = set()
            for b in over_b:
                marked.update(skel.ancestors[b])
            for d in over_d:
                share_d[d] *= SHARE_DECAY
                for b in self.deforms[d][1].bones:
                    marked.update(skel.ancestors[b])
            for b in marked:
                share_b[b] *= SHARE_DECAY
        else:
            current, errs_b, errs_d = self._rollback(current, errs_b, errs_d, limits_b, limits_d)
        self.max_world = max(_finite_max(errs_b), _finite_max(errs_d))
        for idx, kept in current.items():
            self.pending.append((self.items[idx].channel, kept))

    def _rollback(self, current, errs_b, errs_d, limits_b, limits_d):
        """份额循环仍未收敛时逐步恢复原时间轴：骨骼超差恢复该骨骼及祖先的全部骨骼时间轴；
        deform 超差先恢复 deform 时间轴，仍超差再恢复相关骨骼及祖先。没有可恢复的时间轴时停止。"""
        skel = self.skel
        by_bone = {}
        for idx, item in enumerate(self.items):
            if item.bone is not None:
                by_bone.setdefault(item.bone, []).append(idx)
        while True:
            over_b = np.flatnonzero(errs_b > limits_b)
            over_d = np.flatnonzero(errs_d > limits_d)
            if not len(over_b) and not len(over_d):
                break
            restore = set()

            def restore_chain(bone):
                for a in skel.ancestors[bone]:
                    restore.update(i for i in by_bone.get(a, ()) if i in current)

            for b in over_b:
                restore_chain(b)
            for d in over_d:
                idx, shape, _ = self.deforms[d]
                if idx in current:
                    restore.add(idx)
                else:
                    for b in shape.bones:
                        restore_chain(b)
            if not restore:
                break
            for idx in restore:
                del current[idx]
            _check_cancel(self.cancel)
            errs_b, errs_d = self._verify(current)
        return current, errs_b, errs_d


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def optimize_skeleton(data, tolerance_px, cancel=None, progress=None, color_tolerance=2 / 255):
    """精简一份 Spine 3.8 数据的全部动画，原地修改并返回 :class:`OptimizeReport`。

    - data：``spine38_format.load_spine_data`` 的返回值；只通过 ``Channel.commit`` 修改，不读写文件。
    - tolerance_px：骨骼 / 顶点世界坐标允许的最大偏差（像素），如 0.1 / 0.5 / 1.0。
    - cancel：带 ``is_set()`` 的对象（如 threading.Event），已取消时抛 :class:`OptimizeCancelled`；
      所有 commit 都在全部动画算完之后统一执行，取消时数据不会被改动。
    - progress：``progress(比例 0~1, 简短中文说明)``，可为 None。
    - color_tolerance：color / twoColor 每个通道允许的最大偏差（0~1 单位，默认 2/255）。
    """
    tol = float(tolerance_px)
    if not (math.isfinite(tol) and tol > 0.0):
        raise ValueError('tolerance_px 必须是大于 0 的数')
    color_tol = float(color_tolerance)
    binary = getattr(data, 'format', None) == 'binary'
    skel = _Skeleton(data, tol)
    animations = list(data.animations)
    weights = [1.0 + sum(len(ch.times) for ch in anim.channels) for anim in animations]
    total = sum(weights) or 1.0
    pending, max_world, max_color, invalid, missing = [], 0.0, 0.0, 0, 0
    repeated = 0
    done = 0.0
    for i, anim in enumerate(animations):
        _check_cancel(cancel)
        label = f'精简 {anim.name}（{i + 1}/{len(animations)}）'
        tick = None
        if progress is not None:
            progress(done / total, label)

            def tick(fraction, base=done, weight=weights[i], label=label):
                progress(min((base + weight * fraction) / total, 1.0), label)

        job = _AnimationJob(data, skel, anim, color_tol, binary, cancel)
        job.run(tick)
        pending.extend(job.pending)
        max_world = max(max_world, job.max_world)
        max_color = max(max_color, job.max_color)
        invalid += job.invalid
        repeated += job.repeated
        missing += job.missing_geometry
        done += weights[i]
    _check_cancel(cancel)
    changed = 0
    for channel, kept in pending:
        if len(kept) < len(channel.times) and channel.commit(kept):
            changed += 1
    warnings = []
    note = skel.constraint_warning(tol)
    if note:
        warnings.append(note)
    if repeated:
        warnings.append(f'有 {repeated} 条时间轴在同一时刻有两个关键帧（瞬间切换），未做精简，原样保留')
    if invalid:
        warnings.append(f'有 {invalid} 条时间轴的数据异常（如时间倒序、数值非数字、目标不存在），未做精简，原样保留')
    if missing:
        warnings.append(f'有 {missing} 条 deform 时间轴找不到对应的网格顶点，已原样保留（未做顶点校验）')
    if progress is not None:
        progress(1.0, '精简完成')
    return OptimizeReport(max_world_px=float(max_world), max_color=float(max_color) * 255.0,
                          warnings=tuple(dict.fromkeys(warnings)), channels_changed=changed)
