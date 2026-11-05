# -*- coding: utf-8 -*-
"""spine_keyopt_engine 的单元测试。

合成数据部分用最小的假对象（FakeChannel / FakeData）覆盖各条规则；真实样例部分在样例文件存在、
spine38_format 可导入时运行。误差复核使用测试内单独编写的逐点标量求值器（照 3.8 运行时规则），
不复用被测模块的求值代码。
"""
import bisect
import functools
import math
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import spine_keyopt_engine as E  # noqa: E402

try:
    import spine38_format as F  # noqa: E402
except Exception:  # Format 模块暂不可用时只跳过真实样例测试
    F = None

SAMPLE_DIR = Path(r'C:\Users\hechun\Desktop\Spine项目\155-宠物抽奖\果实落满篮子_v10_提速范围出生版')
SAMPLE_BINARY = SAMPLE_DIR / '导出' / 'pet_lottery.skel.bytes'
SAMPLE_JSON = SAMPLE_DIR / 'pet_lottery.json'
TOKEN_KINDS = ('attachment', 'drawOrder', 'event')
POSE_ROWS = {'rotate': ((0,), False), 'translate': ((1, 2), False), 'scale': ((3, 4), True), 'shear': ((5, 6), False)}


# ---------------------------------------------------------------------------
# 逐点标量参考实现（照 3.8 运行时）
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=None)
def ref_curve_points(curve):
    """CurveTimeline.setCurve：用前向差分生成贝塞尔曲线内部的 9 个点 ((x, y), ...)；curve 须为元组。"""
    cx1, cy1, cx2, cy2 = (float(v) for v in curve[1:5])
    tmpx, tmpy = (-cx1 * 2 + cx2) * 0.03, (-cy1 * 2 + cy2) * 0.03
    dddfx, dddfy = ((cx1 - cx2) * 3 + 1) * 0.006, ((cy1 - cy2) * 3 + 1) * 0.006
    ddfx, ddfy = tmpx * 2 + dddfx, tmpy * 2 + dddfy
    dfx, dfy = cx1 * 0.3 + tmpx + dddfx / 6.0, cy1 * 0.3 + tmpy + dddfy / 6.0
    x, y = dfx, dfy
    pts = []
    for _ in range(9):
        pts.append((x, y))
        dfx += ddfx
        dfy += ddfy
        ddfx += dddfx
        ddfy += dddfy
        x += dfx
        y += dfy
    return tuple(pts)


def ref_curve_percent(curve, percent):
    """CurveTimeline.getCurvePercent（贝塞尔段使用 ref_curve_points 的 9 个点）。"""
    percent = min(max(percent, 0.0), 1.0)
    if curve is None or curve[0] == 0:
        return percent
    if curve[0] == 1:
        return 0.0
    pts = ref_curve_points(tuple(curve))
    for i, (x, y) in enumerate(pts):
        if x >= percent:
            if i == 0:
                return y * percent / x
            px, py = pts[i - 1]
            return py + (y - py) * (percent - px) / (x - px)
    x, y = pts[-1]
    return y + (1 - y) * (percent - x) / (1 - x)


def java_wrap(r):
    return r - (16384 - int(16384.499999999996 - r / 360)) * 360


def ref_value(times, values, curves, t, rotate=False):
    """单条时间轴在 t 时的值（list）；早于首帧返回 None。times / values 为 Python 列表。"""
    k = bisect.bisect_right(times, t) - 1
    if k < 0:
        return None
    if k >= len(times) - 1:
        return list(values[-1])
    p = ref_curve_percent(curves[k], 1 - (t - times[k + 1]) / (times[k] - times[k + 1]))
    a, b = values[k], values[k + 1]
    if rotate:
        r = a[0] + java_wrap(b[0] - a[0]) * p
        return [java_wrap(r)]
    return [a[c] + (b[c] - a[c]) * p for c in range(len(a))]


def cosd(a):
    return math.cos(math.radians(a))


def sind(a):
    return math.sin(math.radians(a))


def scalar_world(parents, modes, local):
    """照抄 3.8 Bone.updateWorldTransform（skeleton 缩放 1、位置 0）；local 为每骨骼 7 元组。"""
    out = []
    for i, (rot, x, y, sx, sy, shx, shy) in enumerate(local):
        p = parents[i]
        if p < 0:
            ry = rot + 90 + shy
            out.append((cosd(rot + shx) * sx, cosd(ry) * sy, sind(rot + shx) * sx, sind(ry) * sy, x, y))
            continue
        pa, pb, pc, pd, pwx, pwy = out[p]
        wx, wy = pa * x + pb * y + pwx, pc * x + pd * y + pwy
        m = modes[i]
        if m == 0:
            ry = rot + 90 + shy
            la, lb, lc, ld = cosd(rot + shx) * sx, cosd(ry) * sy, sind(rot + shx) * sx, sind(ry) * sy
            out.append((pa * la + pb * lc, pa * lb + pb * ld, pc * la + pd * lc, pc * lb + pd * ld, wx, wy))
        elif m == 1:
            ry = rot + 90 + shy
            out.append((cosd(rot + shx) * sx, cosd(ry) * sy, sind(rot + shx) * sx, sind(ry) * sy, wx, wy))
        elif m == 2:
            s = pa * pa + pc * pc
            if s > 0.0001:
                s = abs(pa * pd - pb * pc) / s
                pb, pd = pc * s, pa * s
                prx = math.degrees(math.atan2(pc, pa))
            else:
                pa = pc = 0.0
                prx = 90 - math.degrees(math.atan2(pd, pb))
            rx, ry = rot + shx - prx, rot + shy - prx + 90
            la, lb, lc, ld = cosd(rx) * sx, cosd(ry) * sy, sind(rx) * sx, sind(ry) * sy
            out.append((pa * la - pb * lc, pa * lb - pb * ld, pc * la + pd * lc, pc * lb + pd * ld, wx, wy))
        else:
            c, s_ = cosd(rot), sind(rot)
            za, zc = pa * c + pb * s_, pc * c + pd * s_
            s = math.sqrt(za * za + zc * zc)
            if s > 0.00001:
                s = 1 / s
            za, zc = za * s, zc * s
            s = math.sqrt(za * za + zc * zc)
            if m == 3 and pa * pd - pb * pc < 0:
                s = -s
            r = math.pi / 2 + math.atan2(zc, za)
            zb, zd = math.cos(r) * s, math.sin(r) * s
            la, lb, lc, ld = cosd(shx) * sx, cosd(90 + shy) * sy, sind(shx) * sx, sind(90 + shy) * sy
            out.append((za * la + zb * lc, za * lb + zb * ld, zc * la + zd * lc, zc * lb + zd * ld, wx, wy))
    return out


class RefEvaluator:
    """按 3.8 规则逐点求骨骼探针点与 deform 顶点的世界坐标（与被测模块的实现无关）。"""

    def __init__(self, data):
        self.data = data
        self.parents = [b.parent for b in data.bones]
        self.modes = [int(b.transform_mode) for b in data.bones]
        self.setup = [(b.rotation, b.x, b.y, b.scale_x, b.scale_y, b.shear_x, b.shear_y) for b in data.bones]
        self.points = data.bone_point_sets()

    @staticmethod
    def snapshot(channels):
        """时间轴的独立副本（Python 列表），用于对比精简前后。"""
        out = []
        for ch in channels:
            n = len(ch.times)
            values = ch.values if ch.kind in TOKEN_KINDS else np.asarray(ch.values, float).reshape(n, -1).tolist()
            out.append(SimpleNamespace(kind=ch.kind, target=ch.target, times=[float(t) for t in ch.times],
                                       values=values, curves=list(ch.curves)))
        return out

    def world(self, snap, t):
        local = [list(row) for row in self.setup]
        for ch in snap:
            if ch.kind not in POSE_ROWS:
                continue
            v = ref_value(ch.times, ch.values, ch.curves, t, ch.kind == 'rotate')
            rows, mul = POSE_ROWS[ch.kind]
            for c, r in enumerate(rows):
                base = self.setup[ch.target][r]
                local[ch.target][r] = base if v is None else (base * v[c] if mul else base + v[c])
        return np.asarray(scalar_world(self.parents, self.modes, local))

    def bone_points(self, W):
        """各骨骼探针点的世界坐标列表 [(k, 2), ...]。"""
        return [np.stack([P[:, 0] * W[i, 0] + P[:, 1] * W[i, 1] + W[i, 4],
                          P[:, 0] * W[i, 2] + P[:, 1] * W[i, 3] + W[i, 5]], axis=1)
                for i, P in enumerate(self.points)]

    def deform_vertices(self, snap, W, t):
        out = []
        for ch in snap:
            if ch.kind != 'deform':
                continue
            geo = self.data.deform_geometry(ch.target)
            off = ref_value(ch.times, ch.values, ch.curves, t)
            off = np.zeros(geo.deform_length) if off is None else np.asarray(off)
            off = off.reshape(-1, 2)
            if not geo.weighted:
                p = np.asarray(geo.points) + off
                a, b, c, d, x, y = W[geo.bone]
                out.append(np.stack([a * p[:, 0] + b * p[:, 1] + x, c * p[:, 0] + d * p[:, 1] + y], axis=1))
                continue
            verts = np.zeros((geo.vertex_count, 2))
            for k, (v, bone) in enumerate(zip(geo.inf_vertex, geo.inf_bone)):
                a, b, c, d, x, y = W[bone]
                px, py = geo.inf_xy[k] + off[k]
                verts[v] += geo.inf_w[k] * np.array([a * px + b * py + x, c * px + d * py + y])
            out.append(verts)
        return out

    def max_error(self, before, after, times, bones=None):
        """在给定时刻比较精简前后：返回 (骨骼探针点最大偏差, deform 顶点最大偏差)。"""
        worst_b = worst_d = 0.0
        for t in times:
            W0, W1 = self.world(before, t), self.world(after, t)
            for i, (p0, p1) in enumerate(zip(self.bone_points(W0), self.bone_points(W1))):
                if bones is None or i in bones:
                    worst_b = max(worst_b, float(np.hypot(*(p1 - p0).T).max()))
            for v0, v1 in zip(self.deform_vertices(before, W0, t), self.deform_vertices(after, W1, t)):
                worst_d = max(worst_d, float(np.hypot(*(v1 - v0).T).max()))
        return worst_b, worst_d


def check_times(snaps, count=400, seed=0):
    """复核用的采样时刻：随机时刻 + 原关键帧 + 精简后贝塞尔段内部的折点（误差最可能出现的位置）。"""
    rng = np.random.default_rng(seed)
    dur = max((ch.times[-1] for snap in snaps for ch in snap if ch.times), default=0.0)
    times = set(rng.uniform(0.0, dur, count).tolist())
    for snap in snaps:
        for ch in snap:
            if ch.kind in TOKEN_KINDS:
                continue
            times.update(ch.times)
            for k in range(len(ch.times) - 1):
                curve = ch.curves[k]
                if curve is not None and curve[0] == 2:
                    xs = np.array([x for x, _ in ref_curve_points(tuple(curve))])
                    times.update((ch.times[k] + (ch.times[k + 1] - ch.times[k]) * xs).tolist())
    times = sorted(t for t in times if 0.0 <= t <= dur)
    if len(times) > 3 * count:
        times = sorted(rng.choice(times, 3 * count, replace=False).tolist())
    return times



def bezier_breaks(times, curves):
    """贝塞尔段内部 9 个折点的时间（按 3.8 前向差分点的 x 计算）。"""
    out = []
    for k in range(len(times) - 1):
        curve = curves[k]
        if curve is not None and curve[0] == 2:
            out.extend(times[k] + (times[k + 1] - times[k]) * x for x, _ in ref_curve_points(tuple(curve)))
    return out


def track_error(times, values, curves, kept, pairs=False):
    """单条时间轴精简前后的最大偏差：在双方折点的并集上用参考求值器逐点比较（pairs 时按 xy 取欧氏距离）。

    双方在相邻折点之间都是关于时间的线性函数，因此并集上的最大值就是连续意义上的最大值。
    """
    times = [float(t) for t in times]
    vals = np.asarray(values, dtype=np.float64).reshape(len(times), -1).tolist()
    idx = [i for i, _ in kept]
    new_t, new_v, new_c = [times[i] for i in idx], [vals[i] for i in idx], [c for _, c in kept]
    probes = set(times) | set(bezier_breaks(times, curves)) | set(bezier_breaks(new_t, new_c))
    worst = 0.0
    for t in probes:
        d = np.asarray(ref_value(new_t, new_v, new_c, t)) - np.asarray(ref_value(times, vals, curves, t))
        worst = max(worst, float(np.hypot(d[0::2], d[1::2]).max() if pairs else np.abs(d).max()))
    return worst


def track_extremes(times, values, curves):
    """时间轴逐列的 (最小值, 最大值)：在关键帧与贝塞尔折点上用参考求值器求值。

    相邻折点之间取值是关于时间的线性函数，因此这些点上的极值就是连续意义上的极值。
    """
    times = [float(t) for t in times]
    vals = np.asarray(values, dtype=np.float64).reshape(len(times), -1).tolist()
    probes = sorted(set(times) | set(bezier_breaks(times, curves)))
    pts = np.array([ref_value(times, vals, curves, t) for t in probes])
    return pts.min(axis=0), pts.max(axis=0)


# ---------------------------------------------------------------------------
# 假对象
# ---------------------------------------------------------------------------
def require(condition, message):
    """不受 python -O 影响的断言（假对象内部使用）。"""
    if not condition:
        raise AssertionError(message)


class FakeChannel:
    """时间轴替身：commit 的检查规则与 spine38_format.Channel.commit 一致，并记录每次传入的 kept。"""

    def __init__(self, kind, target, times, values, curves=None, steps=None):
        self.kind, self.target = kind, target
        self.times = np.asarray(times, dtype=np.float64)
        n = len(self.times)
        if kind in TOKEN_KINDS:
            self.values = list(values)
            self.curves = [None] * n
        else:
            self.values = np.asarray(values, dtype=np.float64).reshape(n, -1)
            self.curves = list(curves) if curves is not None else [E.LINEAR] * (n - 1) + [None]
        self.steps = None if steps is None else list(steps)
        self.commits = []

    def commit(self, kept):
        kept = [(int(i), c) for i, c in kept]
        idx = [i for i, _ in kept]
        n = len(self.times)
        require(idx and idx[0] == 0 and idx[-1] == n - 1, f'kept 首尾不对：{idx}')
        require(all(b > a for a, b in zip(idx, idx[1:])), f'kept 下标没有严格递增：{idx}')
        if self.kind in TOKEN_KINDS:
            curves = [None] * len(kept)
        else:
            curves = [c for _, c in kept[:-1]] + [None]
            for c in curves[:-1]:
                require(c is not None and c[0] in (0, 1, 2) and len(c) == (5 if c[0] == 2 else 1)
                        and all(math.isfinite(float(v)) for v in c), f'曲线不合法：{c!r}')
        self.commits.append(kept)
        if len(idx) == n and curves == self.curves:
            return False
        self.times = self.times[idx]
        self.values = [self.values[i] for i in idx] if self.kind in TOKEN_KINDS else self.values[idx]
        if self.steps is not None:
            self.steps = [self.steps[i] for i in idx]
        self.curves = curves
        return True


def bone(name, parent=-1, rotation=0.0, x=0.0, y=0.0, sx=1.0, sy=1.0, shx=0.0, shy=0.0, length=0.0, mode=0):
    """骨骼 setup 数据（字段名同 spine38_format.Bone，根骨骼 parent 为 -1）。"""
    return SimpleNamespace(name=name, parent=parent, rotation=rotation, x=x, y=y, scale_x=sx, scale_y=sy,
                           shear_x=shx, shear_y=shy, length=length, transform_mode=mode)


class FakeData:
    """SpineData 替身。points：{骨骼下标: [(x, y), ...]} 额外探针点；geometry：{deform target: 几何}。"""

    def __init__(self, bones, animations, slots=(), constraints=(), attachments=(), points=None, geometry=None,
                 format=None):
        self.bones = list(bones)
        self.animations = [SimpleNamespace(name=name, channels=list(channels)) for name, channels in animations]
        self.slots = list(slots)
        self.constraints = list(constraints)
        self.attachments = list(attachments)
        self.points = dict(points or {})
        self.geometry = dict(geometry or {})
        self.format = format

    def channels(self):
        return [ch for anim in self.animations for ch in anim.channels]

    def key_count(self):
        return sum(len(ch.times) for ch in self.channels())

    def bone_point_sets(self):
        out = []
        for i, b in enumerate(self.bones):
            pts = [(0.0, 0.0)] + ([(b.length, 0.0)] if b.length > 0 else []) + list(self.points.get(i, ()))
            out.append(np.unique(np.asarray(pts, dtype=np.float64).reshape(-1, 2), axis=0))
        return out

    def deform_geometry(self, channel):
        target = getattr(channel, 'target', channel)
        geo = self.geometry.get(target)
        if geo is None:
            raise ValueError(f'不是有效的 deform 时间轴：{target!r}')
        return geo


def frame_times(seconds=1.0, fps=60):
    return np.arange(int(round(seconds * fps)) + 1) / fps


def wave(t, amp, freq=1.0, phase=0.0):
    return amp * np.sin(2 * np.pi * freq * t + phase)


def mesh_geometry(bone_index, points):
    pts = np.asarray(points, dtype=np.float64)
    return SimpleNamespace(bone=bone_index, vertex_count=len(pts), deform_length=2 * len(pts), weighted=False,
                           points=pts, inf_vertex=None, inf_bone=None, inf_xy=None, inf_w=None)


def weighted_geometry(influences):
    """influences：[(顶点下标, 骨骼下标, x, y, 权重), ...]，按顶点下标排列。"""
    v, b, x, y, w = zip(*influences)
    return SimpleNamespace(bone=0, vertex_count=max(v) + 1, deform_length=2 * len(v), weighted=True, points=None,
                           inf_vertex=np.asarray(v), inf_bone=np.asarray(b),
                           inf_xy=np.column_stack([x, y]).astype(np.float64), inf_w=np.asarray(w, dtype=np.float64))


# ---------------------------------------------------------------------------
# 曲线、角度与世界变换
# ---------------------------------------------------------------------------
class TestCurves(unittest.TestCase):
    def test_curve_percent_matches_runtime(self):
        rng = np.random.default_rng(1)
        ps = np.concatenate([np.linspace(-0.1, 1.1, 49), rng.uniform(0.0, 1.0, 50), [0.0, 1.0]])
        curves = [None, E.LINEAR, E.STEPPED, (2, 0.25, 0.1, 0.25, 1.0), (2, 0.0, 0.0, 1.0, 1.0), (2, 1.0, 0.0, 0.0, 1.0)]
        params = np.column_stack([rng.uniform(0, 1, 200), rng.uniform(-1, 2, 200),
                                  rng.uniform(0, 1, 200), rng.uniform(-1, 2, 200)])
        curves += [(2,) + tuple(float(v) for v in row) for row in params]
        for curve in curves:
            want = [ref_curve_percent(curve, float(p)) for p in ps]
            np.testing.assert_allclose(E.curve_percent(curve, ps), want, rtol=0, atol=1e-9, err_msg=repr(curve))
        self.assertEqual(E.curve_percent(E.STEPPED, 0.7), 0.0)
        self.assertAlmostEqual(E.curve_percent(None, 0.3), 0.3)
        self.assertAlmostEqual(E.curve_percent(E.LINEAR, 1.5), 1.0)

    def test_monotone_check(self):
        self.assertTrue(E.curve_monotone(E.LINEAR))
        self.assertFalse(E.curve_monotone(E.STEPPED))
        self.assertTrue(E.curve_monotone((2, 0.25, 0.1, 0.25, 1.0)))
        self.assertFalse(E.curve_monotone((2, 2.0, 0.0, -1.0, 1.0)))

    def test_wrap_and_unwrap(self):
        self.assertEqual(float(E.wrap_degrees(190.0)), -170.0)
        self.assertEqual(float(E.wrap_degrees(-190.0)), 170.0)
        self.assertEqual(float(E.wrap_degrees(180.0)), -180.0)
        self.assertEqual(float(E.wrap_degrees(-180.0)), -180.0)
        rng = np.random.default_rng(2)
        for a in rng.uniform(-2000.0, 2000.0, 200).tolist():
            self.assertAlmostEqual(float(E.wrap_degrees(a)), java_wrap(a), places=9)
        np.testing.assert_allclose(E.unwrap_rotation([170.0, -170.0, -150.0]), [170.0, 190.0, 210.0])
        np.testing.assert_allclose(E.unwrap_rotation([0.0, 179.0, -2.0]), [0.0, 179.0, 358.0])
        np.testing.assert_allclose(E.unwrap_rotation([33.0]), [33.0])


class TestWorldTransforms(unittest.TestCase):
    @staticmethod
    def random_case(seed, count=10, samples=40):
        rng = np.random.default_rng(seed)
        parents = [-1] + [int(rng.integers(0, i)) for i in range(1, count)]
        modes = [i % 5 for i in range(count)]          # 显式覆盖 5 种 transform mode
        local = np.empty((count, 7, samples))
        local[:, 0] = rng.uniform(-360, 360, (count, samples))
        local[:, 1:3] = rng.uniform(-100, 100, (count, 2, samples))
        local[:, 3:5] = rng.uniform(-2, 2, (count, 2, samples))      # 含负缩放（翻转）
        local[:, 5:7] = rng.uniform(-40, 40, (count, 2, samples))
        return parents, modes, local

    @staticmethod
    def reference(parents, modes, local):
        count = len(parents)
        return np.stack([np.asarray(scalar_world(parents, modes, [tuple(local[i, :, t]) for i in range(count)]))
                         for t in range(local.shape[2])], axis=2)

    def test_all_modes_match_reference(self):
        for seed in range(4):
            parents, modes, local = self.random_case(seed)
            np.testing.assert_allclose(E.world_transforms(parents, modes, local),
                                       self.reference(parents, modes, local), rtol=1e-9, atol=1e-8)

    def test_near_singular_parent(self):
        """父矩阵接近奇异：覆盖 noRotationOrReflection 的 s≤1e-4 分支与 noScale 系列的 s≤1e-5 分支。"""
        T = 24
        u = np.linspace(-1.0, 1.0, T)
        parents, modes = [-1, 0, 0, 0, 0, 0], [0, 0, 1, 2, 3, 4]
        local = np.zeros((6, 7, T))
        local[:, 3:5] = 1.0
        local[0, 0] = np.linspace(-170, 170, T)
        local[0, 3] = 0.02 * u ** 3                    # 父骨骼 x 缩放穿过 0
        local[0, 4] = 0.02 * np.abs(u) ** 3 + 1e-8
        local[1:, 0] = np.linspace(10, 300, T)
        local[1:, 1] = 30.0
        local[1:, 3] = 1.5
        local[1:, 5] = 7.0
        local[1:, 6] = -4.0
        np.testing.assert_allclose(E.world_transforms(parents, modes, local),
                                   self.reference(parents, modes, local), rtol=1e-9, atol=1e-9)

    def test_subset_and_parent_order(self):
        parents, modes, local = self.random_case(7)
        full = E.world_transforms(parents, modes, local)
        keep = full.copy()
        changed = local.copy()
        changed[3] += 5.0
        only = np.array([3 in self.chain(parents, i) for i in range(len(parents))])
        part = E.world_transforms(parents, modes, changed, base=full, only=only)
        np.testing.assert_array_equal(full, keep)                      # base 不被修改
        np.testing.assert_array_equal(part, E.world_transforms(parents, modes, changed))
        with self.assertRaises(ValueError):
            E.world_transforms([-1, 1], [0, 0], np.zeros((2, 7, 1)))

    @staticmethod
    def chain(parents, i):
        out = []
        while i >= 0:
            out.append(i)
            i = parents[i]
        return out


class TestGeometryHelpers(unittest.TestCase):
    def test_convex_hull(self):
        square = [(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)]
        extra = [(1, 1), (2, 3), (2, 0), (4, 2), (0, 0), (np.nan, 1.0), (np.inf, 2.0)]   # 内部、边上、重复、非有限
        hull = E.convex_hull(square + extra)
        self.assertEqual(sorted(map(tuple, hull.tolist())), sorted(square))
        np.testing.assert_array_equal(E.convex_hull([]), [[0.0, 0.0]])
        self.assertEqual(len(E.convex_hull([(0, 0), (1, 1), (2, 2)])), 2)

    def test_opnorm(self):
        rng = np.random.default_rng(3)
        m = rng.normal(size=(100, 2, 2)) * rng.uniform(0.01, 100, (100, 1, 1))
        got = E._opnorm(m[:, 0, 0], m[:, 0, 1], m[:, 1, 0], m[:, 1, 1])
        np.testing.assert_allclose(got, np.linalg.svd(m, compute_uv=False)[:, 0], rtol=1e-9)


# ---------------------------------------------------------------------------
# 单条时间轴
# ---------------------------------------------------------------------------
def linear_curves(n):
    return [E.LINEAR] * (n - 1) + [None]


class TestTrack(unittest.TestCase):
    def test_linear_collapses(self):
        t = np.arange(10) / 30.0
        track = E._Track(t, 3.0 * t + 1.0, linear_curves(10))
        self.assertEqual(track.simplify(0.01), [(0, E.LINEAR), (9, None)])

    def test_sine_within_tolerance(self):
        t = frame_times(1.0)
        values = 50.0 * np.sin(2 * np.pi * t)
        curves = linear_curves(len(t))
        track = E._Track(t, values, curves)
        kept = track.simplify(0.05)
        self.assertLess(len(kept), len(t) // 3)
        self.assertLessEqual(float(track.deviation(kept)[0]), 0.05 * (1 + 1e-9))
        self.assertLessEqual(track_error(t, values, curves, kept), 0.05 * (1 + 1e-9))

    def test_bezier_input_within_tolerance(self):
        """原时间轴本身含贝塞尔段时，误差同样要算上原曲线内部的折点。"""
        # 关键帧数值共线、但每段都是缓入缓出：只看关键帧会误判为可以合并成一条直线
        t = np.arange(5, dtype=np.float64)
        values = 10.0 * t
        curves = [(2, 0.25, 0.1, 0.25, 1.0)] * 4 + [None]
        self.assertGreater(track_error(t, values, curves, [(0, E.LINEAR), (4, None)]), 1.0)   # 直接连直线会明显超差
        kept = E._Track(t, values, curves).simplify(0.3)
        self.assertLessEqual(track_error(t, values, curves, kept), 0.3 * (1 + 1e-9))
        # 接近直线的贝塞尔段：可以合并，误差仍在容差内
        t = frame_times(1.0)
        values = np.column_stack([wave(t, 30.0), wave(t, 12.0, 0.5, 0.3)])
        curves = [(2, 0.3, 0.33, 0.7, 0.67), (2, 0.25, 0.27, 0.75, 0.73)] * 30 + [None]
        track = E._Track(t, values, curves, pairs=True)
        kept = track.simplify(0.3)
        self.assertLess(len(kept), len(t) // 2)
        self.assertLessEqual(track_error(t, values, curves, kept, pairs=True), 0.3 * (1 + 1e-9))

    def test_noise_pairs_within_tolerance(self):
        rng = np.random.default_rng(4)
        t = frame_times(1.0)
        values = np.cumsum(rng.normal(0.0, 0.3, (len(t), 2)), axis=0)
        curves = linear_curves(len(t))
        track = E._Track(t, values, curves, pairs=True)
        kept = track.simplify(0.5)
        self.assertLess(len(kept), len(t))
        self.assertLessEqual(track_error(t, values, curves, kept, pairs=True), 0.5 * (1 + 1e-9))

    def test_hard_bounds_kept(self):
        """stepped 段与 x 不单调的贝塞尔段两端必须保留，且原曲线不变。"""
        t = np.arange(12, dtype=np.float64)
        nonmono = (2, 2.0, 0.0, -1.0, 1.0)
        curves = linear_curves(12)
        curves[4] = E.STEPPED
        curves[8] = nonmono
        kept = E._Track(t, 2.0 * t, curves).simplify(0.01)
        self.assertEqual([i for i, _ in kept], [0, 4, 5, 8, 9, 11])
        self.assertEqual(kept[1][1], E.STEPPED)
        self.assertEqual(kept[3][1], nonmono)

    def test_forced_frames_kept(self):
        t = np.arange(10, dtype=np.float64)
        kept = E._Track(t, t, linear_curves(10), forced=[3, 7]).simplify(0.01)
        self.assertEqual([i for i, _ in kept], [0, 3, 7, 9])

    def test_invalid_tolerance_keeps_everything(self):
        t = np.arange(5, dtype=np.float64)
        curves = linear_curves(5)
        track = E._Track(t, 2.0 * t, curves)
        for tol in (0.0, -1.0, float('nan')):
            self.assertEqual(track.simplify(tol), [(k, curves[k]) for k in range(4)] + [(4, None)])

    def test_rotation_span_limit(self):
        t = np.arange(9, dtype=np.float64)
        kept = E._Track(t, 60.0 * t, linear_curves(9), angle=True).simplify(0.01)
        self.assertEqual([i for i, _ in kept], [0, 2, 4, 6, 8])      # 合并段两端展开角之差 ≤ 179°

    def test_bounded_bezier_stays_between_keys(self):
        """bounded=True 时新贝塞尔的 cy 限制在 [0, 1]，段内取值不越过两端关键帧。"""
        t = np.arange(61) / 60.0
        values = 10.0 * t ** 3                  # 缓入曲线：不加限制时最优贝塞尔的 cy 会略小于 0
        curves = linear_curves(len(t))

        def lowest(kept):
            idx = [i for i, _ in kept]
            return float(track_extremes(t[idx], values[idx], [c for _, c in kept])[0][0])

        kept = E._Track(t, values, curves, bounded=True).simplify(E.PX_TOL)
        beziers = [c for _, c in kept if c is not None and c[0] == E.CURVE_BEZIER]
        self.assertTrue(beziers)
        for c in beziers:
            self.assertTrue(0.0 <= c[2] <= 1.0 and 0.0 <= c[4] <= 1.0, c)
        self.assertGreaterEqual(lowest(kept), 0.0)
        self.assertLessEqual(track_error(t, values, curves, kept), E.PX_TOL * (1 + 1e-9))
        # 对照：不加限制时会拟合出负值，说明这条用例确实能区分两种行为
        loose = E._Track(t, values, curves).simplify(E.PX_TOL)
        self.assertLess(lowest(loose), 0.0)

    def test_span_limit(self):
        """单段折点数 × 列数超过 FIT_MAX_ELEMENTS 时不再延长这一段（限制大网格 deform 的内存），结果仍在容差内。"""
        t = np.arange(50) / 30.0
        values = t[:, None] * np.arange(1.0, 11.0)      # 10 列直线：不加限制时整条合并成一段
        curves = linear_curves(50)
        self.assertEqual(E._Track(t, values, curves).simplify(0.01), [(0, E.LINEAR), (49, None)])
        with mock.patch.object(E, 'FIT_MAX_ELEMENTS', 100):
            kept = E._Track(t, values, curves).simplify(0.01)
        idx = [i for i, _ in kept]
        self.assertGreater(len(idx), 2)
        self.assertTrue(all((j - i + 1) * 10 <= 100 for i, j in zip(idx, idx[1:])), idx)
        self.assertLessEqual(track_error(t, values, curves, kept), 0.01 * (1 + 1e-9))

    def test_block_evaluation_matches(self):
        """贝塞尔候选按折点分块评估，结果与整块计算逐位一致。"""
        t = frame_times(1.0)
        values = np.column_stack([wave(t, 20.0 + 3.0 * k, 0.5 + 0.2 * k, 0.4 * k) for k in range(8)])
        curves = linear_curves(len(t))
        expected = E._Track(t, values, curves, pairs=True).simplify(0.5)
        with mock.patch.object(E, 'FIT_BLOCK_ELEMENTS', 7):     # 每块只有 1 个折点
            got = E._Track(t, values, curves, pairs=True).simplify(0.5)
        self.assertEqual(got, expected)
        self.assertTrue(any(c is not None and c[0] == E.CURVE_BEZIER for _, c in expected))

    def test_dedup_tokens(self):
        self.assertEqual(E.dedup_tokens(['a', 'a', 'b', 'b', 'b', 'a']), [0, 2, 5])
        self.assertEqual(E.dedup_tokens([None, None, (1, 0), (1, 0)]), [0, 2, 3])
        self.assertEqual(E.dedup_tokens(['a', 'a']), [0, 1])
        self.assertEqual(E.dedup_tokens([None, 0, 0.0, 'x']), [0, 1, 2, 3])     # 类型不同视为不同


# ---------------------------------------------------------------------------
# optimize_skeleton：合成数据
# ---------------------------------------------------------------------------
def chain_data(fmt=None):
    """四根骨骼的链（含 noScale 子骨骼）与一组 1 秒、60 fps 的正弦动画。"""
    bones = [bone('root'),
             bone('arm', 0, rotation=30.0, x=10.0, length=50.0),
             bone('hand', 1, x=50.0, length=40.0, mode=3),
             bone('tip', 2, x=40.0, length=30.0)]
    t = frame_times(1.0)
    ones = np.ones_like(t)
    channels = [
        FakeChannel('rotate', 1, t, wave(t, 40.0)),
        FakeChannel('translate', 1, t, np.column_stack([wave(t, 20.0, 2.0), wave(t, 10.0, 1.0, 1.0)])),
        FakeChannel('scale', 1, t, np.column_stack([1.0 + 0.5 * t, ones])),
        FakeChannel('scale', 2, t, np.column_stack([1.0 + wave(t, 0.3), 1.0 - wave(t, 0.2, 1.5)])),
        FakeChannel('shear', 2, t, np.column_stack([wave(t, 10.0), wave(t, 5.0, 1.0, 0.5)])),
        FakeChannel('rotate', 3, t, 90.0 * t),
    ]
    return FakeData(bones, [('swing', channels)], points={3: [(30.0, 20.0), (-10.0, 15.0)]}, format=fmt)


class OptimizeCase(unittest.TestCase):
    """合成用例的公共流程：精简前后各取一份快照，再用参考求值器复核。"""

    #: 引擎在 960 Hz 网格与全部折点上校验，相邻采样点之间各时间轴都是线性的，
    #: 世界坐标只差二阶小量；随机时刻复核时留 0.1% 的余量
    MARGIN = 1e-3

    def optimize(self, data, tol, **kwargs):
        before = [RefEvaluator.snapshot(anim.channels) for anim in data.animations]
        keys = data.key_count()
        report = E.optimize_skeleton(data, tol, **kwargs)
        after = [RefEvaluator.snapshot(anim.channels) for anim in data.animations]
        return report, before, after, keys

    def assert_within(self, data, before, after, limit, bones=None, count=400):
        ref = RefEvaluator(data)
        worst_b = worst_d = 0.0
        for snap0, snap1 in zip(before, after):
            b, d = ref.max_error(snap0, snap1, check_times([snap0, snap1], count=count), bones)
            worst_b, worst_d = max(worst_b, b), max(worst_d, d)
        bound = limit * (1 + self.MARGIN) + 1e-6
        self.assertLessEqual(worst_b, bound)
        self.assertLessEqual(worst_d, bound)
        return worst_b, worst_d


class TestOptimizeBones(OptimizeCase):
    def test_chain_within_tolerance(self):
        data = chain_data()
        ends = [(ch.times[0], ch.times[-1]) for ch in data.channels()]
        report, before, after, keys = self.optimize(data, 0.5)
        self.assertLess(data.key_count(), keys)
        self.assertGreater(report.max_world_px, 0.0)
        self.assertLessEqual(report.max_world_px, 0.5 * (1 + 1e-9) + 1e-12)
        self.assertEqual(report.channels_changed, sum(1 for ch in data.channels() if ch.commits))
        self.assertEqual(report.warnings, ())
        self.assertEqual(ends, [(ch.times[0], ch.times[-1]) for ch in data.channels()])
        self.assertEqual(len(data.animations[0].channels[2].times), 2)     # 线性缩放合并成两帧
        self.assertEqual(len(data.animations[0].channels[5].times), 2)     # 匀速旋转合并成两帧
        self.assert_within(data, before, after, 0.5)

    def test_rotation_across_180(self):
        t = np.arange(31) / 30.0
        ch = FakeChannel('rotate', 1, t, E.wrap_degrees(150.0 + 60.0 * t))
        data = FakeData([bone('root'), bone('arm', 0, length=50.0)], [('turn', [ch])])
        report, before, after, _ = self.optimize(data, 0.5)
        np.testing.assert_array_equal(ch.times, [0.0, 1.0])
        np.testing.assert_allclose(ch.values[:, 0], [150.0, -150.0])        # 保留帧的原始数值不变
        self.assertEqual(ch.curves, [E.LINEAR, None])
        self.assert_within(data, before, after, 0.5)

    def test_fast_rotation_split(self):
        t = frame_times(1.0)
        ch = FakeChannel('rotate', 1, t, E.wrap_degrees(720.0 * t))
        data = FakeData([bone('root'), bone('arm', 0, length=100.0)], [('spin', [ch])])
        report, before, after, _ = self.optimize(data, 0.5)
        self.assertGreaterEqual(len(ch.times), 6)       # 720° 至少分成 5 段（每段 ≤ 179°）
        self.assertLess(len(ch.times), 12)
        self.assert_within(data, before, after, 0.5)

    def test_invalid_channels_untouched(self):
        t = np.arange(4) / 10.0
        repeat_time = FakeChannel('rotate', 1, [0.0, 0.1, 0.1, 0.3], [0.0, 1.0, 2.0, 3.0])
        bad_order = FakeChannel('rotate', 1, [0.0, 0.2, 0.1, 0.3], [0.0, 1.0, 2.0, 3.0])
        bad_value = FakeChannel('translate', 1, t, [[0, 0], [1, np.nan], [2, 2], [3, 3]])
        bad_target = FakeChannel('rotate', 9, t, [0.0, 1.0, 2.0, 3.0])
        good = FakeChannel('rotate', 1, t, [0.0, 1.0, 2.0, 3.0])
        data = FakeData([bone('root'), bone('arm', 0, length=50.0)],
                        [('bad', [repeat_time, bad_order, bad_value, bad_target, good])])
        report = E.optimize_skeleton(data, 0.5)
        for ch in (repeat_time, bad_order, bad_value, bad_target):
            self.assertEqual(ch.commits, [])
        self.assertEqual(len(good.times), 2)
        self.assertIn('有 1 条时间轴在同一时刻有两个关键帧（瞬间切换），未做精简，原样保留', report.warnings)
        self.assertIn('有 3 条时间轴的数据异常（如时间倒序、数值非数字、目标不存在），未做精简，原样保留',
                      report.warnings)

    def test_repeated_time_parent_counts_in_check(self):
        """同一时刻有两个关键帧的父骨骼缩放不精简，但仍参与世界坐标校验（子骨骼按放大后的偏差精简）。"""
        t = frame_times(1.0)
        scale = FakeChannel('scale', 1, [0.0, 0.5, 0.5, 1.0], [[4.0, 4.0], [4.0, 4.0], [3.0, 3.0], [3.0, 3.0]])
        swing = FakeChannel('rotate', 2, t, wave(t, 40.0))
        data = FakeData([bone('root'), bone('parent', 0, length=20.0), bone('child', 1, x=20.0, length=50.0)],
                        [('grow', [scale, swing])])
        report, before, after, _ = self.optimize(data, 0.5)
        self.assertEqual(scale.commits, [])
        self.assertLess(len(swing.times), len(t))
        self.assertLessEqual(report.max_world_px, 0.5 * (1 + 1e-9) + 1e-12)
        self.assertIn('有 1 条时间轴在同一时刻有两个关键帧（瞬间切换），未做精简，原样保留', report.warnings)
        self.assert_within(data, before, after, 0.5)

    def test_binary_curves_are_float32(self):
        data = chain_data('binary')
        E.optimize_skeleton(data, 1.0)
        params = [v for ch in data.channels() for kept in ch.commits for _, c in kept
                  if c is not None and c[0] == 2 for v in c[1:]]
        self.assertTrue(params)
        self.assertTrue(all(float(np.float32(v)) == v for v in params))

    def test_bad_tolerance(self):
        for tol in (0, -1, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                E.optimize_skeleton(chain_data(), tol)

    def test_nothing_to_do(self):
        t = np.array([0.0, 1.0])
        data = FakeData([bone('root'), bone('arm', 0, length=10.0)],
                        [('still', [FakeChannel('rotate', 1, t, [0.0, 5.0])])])
        self.assertEqual(E.optimize_skeleton(data, 0.5), E.OptimizeReport())


class TestOtherTimelines(OptimizeCase):
    def test_tokens(self):
        t = np.arange(6) / 10.0
        att = FakeChannel('attachment', 0, t, ['a', 'a', 'b', 'b', 'b', 'a'])
        order = FakeChannel('drawOrder', None, t[:4], [None, None, (1, 0), (1, 0)])
        event = FakeChannel('event', None, t[:5], ['e'] * 5)
        data = FakeData([bone('root')], [('tokens', [att, order, event])])
        report = E.optimize_skeleton(data, 0.5)
        self.assertEqual(att.commits, [[(0, None), (2, None), (5, None)]])
        self.assertEqual(att.values, ['a', 'b', 'a'])
        self.assertEqual(order.commits, [[(0, None), (2, None), (3, None)]])
        self.assertEqual(event.commits, [])
        self.assertEqual(report.channels_changed, 2)

    def test_color_tolerance(self):
        rng = np.random.default_rng(5)
        t = np.arange(31) / 30.0
        red = np.clip(t + rng.uniform(-0.5, 0.5, len(t)) / 255.0, 0.0, 1.0)
        values = np.column_stack([red, np.full_like(t, 0.5), 1.0 - t, np.ones_like(t)])
        ch = FakeChannel('color', 0, t, values)
        curves = list(ch.curves)
        report = E.optimize_skeleton(FakeData([bone('root')], [('fade', [ch])]), 0.5)
        self.assertLess(len(ch.times), len(t))
        self.assertGreater(report.max_color, 0.0)
        self.assertLessEqual(report.max_color, 2.0 * (1 + 1e-9))
        self.assertLessEqual(track_error(t, values, curves, ch.commits[0]), 2 / 255 * (1 + 1e-9))

    def test_ik_steps_and_constraint(self):
        bones = [bone('root'), bone('upper', 0, length=40.0), bone('lower', 1, x=40.0, length=40.0),
                 bone('target', 0, x=60.0, y=20.0), bone('free', 0, x=-30.0, length=40.0)]
        con = SimpleNamespace(kind='ik', name='reach', bones=[1, 2], target=3, order=0)
        t = frame_times(1.0)
        tk = np.arange(10) / 9.0
        ik = FakeChannel('ik', 0, tk, np.column_stack([tk, np.zeros_like(tk)]),
                         steps=[(1, False, False)] * 5 + [(-1, False, False)] * 5)
        channels = [FakeChannel('rotate', 1, t, wave(t, 30.0)),
                    FakeChannel('rotate', 2, t, wave(t, 45.0, 1.0, 1.0)),
                    FakeChannel('translate', 3, t, np.column_stack([wave(t, 15.0), wave(t, 8.0, 2.0)])),
                    FakeChannel('rotate', 4, t, wave(t, 30.0)),
                    ik]
        data = FakeData(bones, [('reach', channels)], constraints=[con])
        report, before, after, _ = self.optimize(data, 1.0)
        self.assertEqual([i for i, _ in ik.commits[0]], [0, 5, 9])        # bend 方向变化的帧必须保留
        self.assertIn('含 IK 约束：相关骨骼按 0.1 px 精简（校验未模拟约束求解）', report.warnings)
        self.assert_within(data, before, after, 0.1, bones={0, 1, 2, 3})
        self.assert_within(data, before, after, 1.0, bones={4})
        self.assertLess(len(channels[3].times), len(channels[0].times))   # 不受约束的骨骼精简得更多

    def test_ik_softness_never_negative(self):
        """IK 的 mix / softness 没有世界坐标校验：合并后的曲线不越过两端关键帧，softness 不会变成负数。"""
        bones = [bone('root'), bone('upper', 0, length=40.0), bone('lower', 1, x=40.0, length=40.0),
                 bone('target', 0, x=60.0, y=20.0)]
        con = SimpleNamespace(kind='ik', name='reach', bones=[1, 2], target=3, order=0)
        t = np.arange(61) / 60.0
        values = np.column_stack([np.ones_like(t), 10.0 * t ** 3])     # softness 从 0 缓入
        ik = FakeChannel('ik', 0, t, values, steps=[(1, False, False)] * len(t))
        curves = list(ik.curves)
        E.optimize_skeleton(FakeData(bones, [('soften', [ik])], constraints=[con]), 0.5)
        self.assertLess(len(ik.times), len(t))
        beziers = [c for c in ik.curves[:-1] if c[0] == E.CURVE_BEZIER]
        self.assertTrue(beziers)
        for c in beziers:
            self.assertTrue(0.0 <= c[2] <= 1.0 and 0.0 <= c[4] <= 1.0, c)
        low, _ = track_extremes(ik.times, ik.values, ik.curves)
        self.assertGreaterEqual(float(low[1]), 0.0)
        self.assertLessEqual(track_error(t, values, curves, ik.commits[0]), E.PX_TOL * (1 + 1e-9))

    def test_constraint_related_bones(self):
        bones = [bone('root'), bone('a', 0), bone('b', 1), bone('c', 0), bone('d', 0), bone('e', 4), bone('f', 0),
                 bone('g', 0), bone('free', 0)]
        slots = [SimpleNamespace(name='s0', bone=0), SimpleNamespace(name='path', bone=5)]
        path_geo = SimpleNamespace(weighted=True, inf_bone=np.array([6, 6, 7]))
        attachments = [SimpleNamespace(slot=1, type='path', geometry=path_geo)]
        constraints = [SimpleNamespace(kind='transform', bones=[2], target=3, position_mode=0, spacing_mode=0),
                       SimpleNamespace(kind='path', bones=[1], target=1, position_mode=0, spacing_mode=0)]
        data = FakeData(bones, [], slots=slots, constraints=constraints, attachments=attachments)
        skel = E._Skeleton(data, 0.5)
        # 受约束骨骼、目标骨骼、路径插槽骨骼、路径带权重顶点的骨骼，连同全部祖先
        self.assertEqual(skel.related, {0, 1, 2, 3, 4, 5, 6, 7})
        np.testing.assert_allclose(skel.limits, [0.1] * 8 + [0.5])
        self.assertEqual(skel.constraint_warning(0.5), '含 变换 / 路径 约束：相关骨骼按 0.1 px 精简（校验未模拟约束求解）')
        free = E._Skeleton(FakeData(bones, []), 0.5)
        self.assertIsNone(free.constraint_warning(0.5))
        np.testing.assert_allclose(free.limits, 0.5)

    def test_fixed_tolerances(self):
        cons = [SimpleNamespace(kind='path', bones=[], target=0, position_mode=0, spacing_mode=2),
                SimpleNamespace(kind='path', bones=[], target=0, position_mode=1, spacing_mode=1),
                SimpleNamespace(kind='path', bones=[0, 0, 0, 0], target=0, position_mode=0, spacing_mode=2),
                SimpleNamespace(kind='path', bones=(0, 0, 0, 0), target=0, position_mode=1, spacing_mode=0),
                SimpleNamespace(kind='path', bones=[0, 0], target=0, position_mode=0, spacing_mode=1)]
        data = FakeData([bone('root')], [], slots=[SimpleNamespace(name='s', bone=0)], constraints=cons)
        job = E._AnimationJob(data, E._Skeleton(data, 1.0), SimpleNamespace(name='x', channels=[]), 2 / 255,
                              False, None)
        t = np.arange(3.0)

        def tol(kind, target, width, steps=None):
            return job._fixed_tolerance(FakeChannel(kind, target, t, np.zeros((3, width)), steps=steps))

        self.assertEqual(tol('pathPosition', 0, 1), (E.PX_TOL, ()))
        self.assertEqual(tol('pathPosition', 1, 1), (E.PERCENT_TOL, ()))
        self.assertEqual(tol('pathSpacing', 0, 1), (E.PERCENT_TOL, ()))
        self.assertEqual(tol('pathSpacing', 1, 1), (E.PX_TOL, ()))
        # spacing 的偏差沿骨骼链逐根累加：容差按骨骼数平分；position 只是整条链一起平移，不平分
        self.assertEqual(tol('pathSpacing', 2, 1), (E.PERCENT_TOL / 4, ()))
        self.assertEqual(tol('pathSpacing', 3, 1), (E.PX_TOL / 4, ()))
        self.assertEqual(tol('pathSpacing', 4, 1), (E.PX_TOL / 2, ()))
        self.assertEqual(tol('pathPosition', 2, 1), (E.PX_TOL, ()))
        self.assertEqual(tol('pathPosition', 3, 1), (E.PERCENT_TOL, ()))
        self.assertEqual(tol('pathMix', 0, 2), (E.MIX_TOL, ()))
        self.assertEqual(tol('transform', 0, 4), (E.MIX_TOL, ()))
        value, forced = tol('ik', 0, 2, steps=[(1, False, False), (1, False, False), (-1, True, False)])
        np.testing.assert_array_equal(value, [E.MIX_TOL, E.PX_TOL])
        self.assertEqual(forced, [2])
        self.assertIsNone(tol('ik', 0, 2, steps=[(1, False, False)])[0])     # steps 数量与帧数不符：不精简


class TestDeform(OptimizeCase):
    def test_unweighted_mesh(self):
        t = frame_times(1.0)
        square = [(-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0)]
        cols = []
        for k in range(4):
            cols += [wave(t, 3.0, 1.0, k), wave(t, 2.0, 1.0, k + 0.5)]
        target = ('default', 0, 'mesh')
        deform = FakeChannel('deform', target, t, np.column_stack(cols))
        channels = [FakeChannel('rotate', 1, t, wave(t, 20.0)), deform]
        data = FakeData([bone('root'), bone('body', 0, x=20.0, rotation=10.0)], [('wobble', channels)],
                        slots=[SimpleNamespace(name='s', bone=1)], points={1: square},
                        geometry={target: mesh_geometry(1, square)})
        report, before, after, _ = self.optimize(data, 0.5)
        self.assertLess(len(deform.times), len(t))
        self.assertLessEqual(report.max_world_px, 0.5 * (1 + 1e-9) + 1e-12)
        _, err_d = self.assert_within(data, before, after, 0.5)
        self.assertGreater(err_d, 0.0)

    def test_weighted_mesh(self):
        t = frame_times(1.0)
        geo = weighted_geometry([(0, 1, -5.0, 0.0, 1.0), (1, 1, 5.0, 0.0, 0.5), (1, 2, -15.0, 0.0, 0.5),
                                 (2, 2, 5.0, 10.0, 1.0)])
        cols = []
        for k in range(4):
            cols += [wave(t, 2.0, 1.0, k), wave(t, 1.5, 2.0, k)]
        target = ('default', 0, 'skin')
        deform = FakeChannel('deform', target, t, np.column_stack(cols))
        channels = [FakeChannel('rotate', 1, t, wave(t, 25.0)),
                    FakeChannel('translate', 2, t, np.column_stack([wave(t, 6.0), wave(t, 4.0, 2.0)])),
                    deform]
        data = FakeData([bone('root'), bone('a', 0, x=-20.0), bone('b', 0, x=20.0)], [('flex', channels)],
                        slots=[SimpleNamespace(name='s', bone=0)],
                        points={1: [(-5.0, 0.0), (5.0, 0.0)], 2: [(-15.0, 0.0), (5.0, 10.0)]},
                        geometry={target: geo})
        report, before, after, _ = self.optimize(data, 0.5)
        self.assertLess(len(deform.times), len(t))
        self.assertLessEqual(report.max_world_px, 0.5 * (1 + 1e-9) + 1e-12)
        self.assert_within(data, before, after, 0.5)

    def test_missing_geometry(self):
        deform = FakeChannel('deform', ('default', 0, 'gone'), np.arange(5) / 10.0, np.zeros((5, 8)))
        report = E.optimize_skeleton(FakeData([bone('root')], [('d', [deform])]), 0.5)
        self.assertEqual(deform.commits, [])
        self.assertIn('有 1 条 deform 时间轴找不到对应的网格顶点，已原样保留（未做顶点校验）', report.warnings)

    def test_repeated_time_deform_still_checked(self):
        """同一时刻有两个关键帧的 deform 不精简，但它的顶点仍参与校验（顶点被推到远处，旋转偏差随之放大）。"""
        t = frame_times(1.0)
        square = [(-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0)]
        push = np.ravel(np.asarray(square) * 4.0)          # 顶点偏移到 5 倍远
        target = ('default', 0, 'mesh')
        deform = FakeChannel('deform', target, [0.0, 0.5, 0.5, 1.0], [push, push, 0.5 * push, 0.5 * push])
        swing = FakeChannel('rotate', 1, t, wave(t, 30.0))
        data = FakeData([bone('root'), bone('body', 0, x=20.0)], [('wobble', [swing, deform])],
                        slots=[SimpleNamespace(name='s', bone=1)], points={1: square},
                        geometry={target: mesh_geometry(1, square)})
        report, before, after, _ = self.optimize(data, 0.5)
        self.assertEqual(deform.commits, [])
        self.assertLess(len(swing.times), len(t))
        self.assertLessEqual(report.max_world_px, 0.5 * (1 + 1e-9) + 1e-12)
        _, err_d = self.assert_within(data, before, after, 0.5)
        self.assertGreater(err_d, 0.0)

    def test_rollback_restores_only_failing_channels(self):
        """份额循环用尽仍超差时进入回退：只恢复超差的时间轴，其余精简结果保留。"""
        t = frame_times(1.0)
        square = [(-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0)]
        cols = []
        for k in range(4):
            cols += [wave(t, 3.0, 1.0, k), wave(t, 2.0, 1.0, k + 0.5)]
        target = ('default', 0, 'mesh')
        swing = FakeChannel('rotate', 1, t, wave(t, 40.0))
        steady = FakeChannel('rotate', 2, t, 90.0 * t)
        deform = FakeChannel('deform', target, t, np.column_stack(cols))
        data = FakeData([bone('root'), bone('a', 0, length=50.0), bone('b', 0, length=50.0)],
                        [('mix', [swing, steady, deform])], slots=[SimpleNamespace(name='s', bone=2)],
                        points={2: square}, geometry={target: mesh_geometry(2, square)})
        # 份额初值放大到 50 倍、只允许 1 轮：第一轮必然超差，直接进入回退
        with mock.patch.object(E, 'MAX_ROUNDS', 1), mock.patch.object(E, 'BONE_SHARE', 50.0), \
                mock.patch.object(E, 'DEFORM_SHARE', 50.0):
            report, before, after, _ = self.optimize(data, 0.5)
        self.assertEqual(swing.commits, [])
        self.assertEqual(deform.commits, [])
        self.assertEqual(len(steady.times), 2)
        self.assertLessEqual(report.max_world_px, 0.5 * (1 + 1e-9) + 1e-12)
        self.assert_within(data, before, after, 0.5)


class TestCancelAndProgress(unittest.TestCase):
    @staticmethod
    def two_animations():
        data = chain_data()
        data.animations.append(SimpleNamespace(name='swing2', channels=chain_data().animations[0].channels))
        return data

    def test_cancel_before_start(self):
        data = chain_data()
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(E.OptimizeCancelled):
            E.optimize_skeleton(data, 0.5, cancel=cancel)
        self.assertTrue(all(not ch.commits for ch in data.channels()))

    def test_cancel_from_progress(self):
        data = self.two_animations()
        cancel = threading.Event()
        seen = []

        def progress(fraction, message):
            seen.append(fraction)
            if fraction > 0.0:
                cancel.set()

        with self.assertRaises(E.OptimizeCancelled):
            E.optimize_skeleton(data, 0.5, cancel=cancel, progress=progress)
        self.assertTrue(any(0.0 < f < 1.0 for f in seen))
        self.assertTrue(all(not ch.commits for ch in data.channels()))       # 取消时数据不被改动

    def test_progress_monotonic(self):
        data = self.two_animations()
        calls = []
        E.optimize_skeleton(data, 0.5, progress=lambda f, m: calls.append((f, m)))
        fractions = [f for f, _ in calls]
        self.assertEqual(calls[-1], (1.0, '精简完成'))
        self.assertTrue(all(0.0 <= f <= 1.0 for f in fractions))
        self.assertTrue(all(b >= a for a, b in zip(fractions, fractions[1:])))
        messages = {m for _, m in calls}
        self.assertIn('精简 swing（1/2）', messages)
        self.assertIn('精简 swing2（2/2）', messages)


# ---------------------------------------------------------------------------
# 真实样例（需要 spine38_format 与样例文件）
# ---------------------------------------------------------------------------
@unittest.skipUnless(F is not None and SAMPLE_BINARY.exists() and SAMPLE_JSON.exists(),
                     '缺少 spine38_format 或真实样例文件')
class TestRealSamples(unittest.TestCase):
    def check_sample(self, path, tol, count=400):
        """读取 → 精简 → encode → 重新读取，用参考求值器比较原始数据与重读数据的世界坐标。"""
        data = F._load_bytes(path.read_bytes())
        before = [RefEvaluator.snapshot(anim.channels) for anim in data.animations]
        keys = data.key_count()
        report = E.optimize_skeleton(data, tol)
        self.assertLess(data.key_count(), keys)
        self.assertLessEqual(report.max_world_px, tol * (1 + 1e-9) + 1e-12)
        self.assertLessEqual(report.max_color, 2.0 * (1 + 1e-9))
        again = F._load_bytes(data.encode())
        self.assertEqual(again.key_count(), data.key_count())
        ref = RefEvaluator(again)
        worst = 0.0
        for snap0, anim in zip(before, again.animations):
            snap1 = RefEvaluator.snapshot(anim.channels)
            self.assertEqual([(c.kind, c.target) for c in snap0], [(c.kind, c.target) for c in snap1])
            worst = max(worst, *ref.max_error(snap0, snap1, check_times([snap0, snap1], count=count)))
        self.assertLessEqual(worst, tol * (1 + OptimizeCase.MARGIN) + 1e-6)
        return report

    def test_binary_levels(self):
        for tol in (0.1, 0.5, 1.0):
            with self.subTest(tol=tol):
                self.check_sample(SAMPLE_BINARY, tol)

    def test_json_levels(self):
        for tol in (0.1, 0.5, 1.0):
            with self.subTest(tol=tol):
                self.check_sample(SAMPLE_JSON, tol)


if __name__ == '__main__':
    unittest.main()
