# -*- coding: utf-8 -*-
"""Spine 3.8 导出数据（.skel / .skel.bytes / .json）的读取与写回。

用途：给「关键帧精简」提供统一的数据视图。每条时间轴整理成一个 :class:`Channel`
（时间、数值、曲线），算法决定保留哪些帧后调用 ``Channel.commit(kept)``，
再用 ``SpineData.encode()`` 取得新的文件内容。

设计要点：
- 只支持 Spine 3.8 导出数据；4.x / 3.7 等版本抛 :class:`SpineVersionError`。
- 没有改动的部分逐字节保持原样：二进制把动画段切成「原始字节块 + 时间轴块」，
  只重写 commit 时真正改动过的时间轴；JSON 保留原始数字 / 字符串写法、键顺序、BOM 与换行风格。
- 读取规则以 spine-runtimes 3.8 的 SkeletonBinary / SkeletonJson 为准，
  运行时会出错的写法按格式错误处理（抛 :class:`SpineFormatError`）。

曲线元组：``(CURVE_LINEAR,)`` / ``(CURVE_STEPPED,)`` / ``(CURVE_BEZIER, cx1, cy1, cx2, cy2)``。
每条时间轴最后一帧的曲线为 ``None``；attachment / drawOrder / event 没有曲线，全部为 ``None``。
贝塞尔参数按文件原样给出（cx1 / cx2 可能超出 [0, 1]，导致 3.8 运行时采样点的 x 不单调），
是否需要特殊处理由算法模块自行判断。
"""
import json
import math
import operator
import re
import struct
from dataclasses import dataclass, field
from decimal import Decimal

import numpy as np

__all__ = [
    'CURVE_LINEAR', 'CURVE_STEPPED', 'CURVE_BEZIER', 'LINEAR', 'STEPPED',
    'CHANNEL_KINDS', 'TOKEN_KINDS', 'VALUE_WIDTH', 'ATTACHMENT_TYPES', 'TRANSFORM_MODES',
    'POSITION_MODES', 'SPACING_MODES', 'ROTATE_MODES', 'UNCHANGED', 'MISSING',
    'SpineFormatError', 'SpineVersionError', 'Bone', 'Slot', 'Constraint', 'Geometry', 'Attachment',
    'DeformGeometry', 'Animation', 'Channel', 'SpineData', 'sniff_spine_data', 'load_spine_data',
    'fill_empty_binary_paths',
]

CURVE_LINEAR, CURVE_STEPPED, CURVE_BEZIER = 0, 1, 2
LINEAR = (CURVE_LINEAR,)
STEPPED = (CURVE_STEPPED,)

#: 全部通道类型（Channel.kind 的取值）
CHANNEL_KINDS = ('rotate', 'translate', 'scale', 'shear', 'color', 'twoColor', 'attachment', 'deform',
                 'ik', 'transform', 'pathPosition', 'pathSpacing', 'pathMix', 'drawOrder', 'event')
#: 没有曲线、values 为 token 列表的通道
TOKEN_KINDS = frozenset(('attachment', 'drawOrder', 'event'))
#: 数值通道 values 的列数（deform 的列数为 deform_length，不在表内）
VALUE_WIDTH = {'rotate': 1, 'translate': 2, 'scale': 2, 'shear': 2, 'color': 4, 'twoColor': 7,
               'ik': 2, 'transform': 4, 'pathPosition': 1, 'pathSpacing': 1, 'pathMix': 2}
ATTACHMENT_TYPES = ('region', 'boundingbox', 'mesh', 'linkedmesh', 'path', 'point', 'clipping')
VERTEX_TYPES = frozenset(('boundingbox', 'mesh', 'linkedmesh', 'path', 'clipping'))
TRANSFORM_MODES = ('normal', 'onlyTranslation', 'noRotationOrReflection', 'noScale', 'noScaleOrReflection')
POSITION_MODES = ('fixed', 'percent')
SPACING_MODES = ('length', 'fixed', 'percent')
ROTATE_MODES = ('tangent', 'chain', 'chainScale')


class _Sentinel:
    """模块级单例哨兵；pickle 时按名字还原为同一个对象。"""
    __slots__ = ('_name',)

    def __init__(self, name):
        self._name = name

    def __repr__(self):
        return self._name

    def __reduce__(self):
        return self._name


#: set_json_paths 的默认参数：表示“不改动这一项”
UNCHANGED = _Sentinel('UNCHANGED')
#: token 哨兵：JSON attachment 帧缺少 "name"、drawOrder 帧缺少 "offsets" 时使用（与 None / 空元组都不相等）
MISSING = _Sentinel('MISSING')


class SpineFormatError(ValueError):
    """不是可识别的 Spine 文件，或内容不完整、不符合 3.8 运行时的读取规则。"""


class SpineVersionError(SpineFormatError):
    """文件是 Spine 导出数据，但版本不是 3.8。``version`` 为检测到的完整版本号，未检测到时为 None。"""

    def __init__(self, version=None):
        self.version = version
        super().__init__(f'仅支持 Spine 3.8 导出文件（{_version_label(version)}）')

    def __reduce__(self):
        return (type(self), (self.version,))


_VERSION_RE = re.compile(r'\s*(\d+)\.(\d+)')
_BIN_VERSION_RE = re.compile(r'\d+\.\d+[0-9A-Za-z.\-_]*\Z')


def _version_label(version):
    """错误消息里的版本说明：能解析出主次版本号时只显示 x.y。"""
    if not isinstance(version, str) or not version.strip():
        return '未检测到版本号'
    match = _VERSION_RE.match(version)
    if match:
        return f'检测到 {int(match.group(1))}.{int(match.group(2))}'
    return f'检测到 {version.strip()[:24]}'


def _check_version(version):
    """版本不是 3.8 时抛 SpineVersionError；通过时原样返回版本字符串。"""
    if not isinstance(version, str) or not version.strip():
        raise SpineVersionError(None)
    match = _VERSION_RE.match(version)
    if not match or (int(match.group(1)), int(match.group(2))) != (3, 8):
        raise SpineVersionError(version)
    return version


# ---------------------------------------------------------------------------
# 二进制读取（大端；变长整数与字符串编码同 3.8 SkeletonBinary）
# ---------------------------------------------------------------------------
_F32 = struct.Struct('>f')
_U32 = struct.Struct('>I')
_BEZ = struct.Struct('>ffff')


class _Reader:
    """顺序读取器；越界或计数不合理时抛 SpineFormatError。"""
    __slots__ = ('data', 'pos', 'size')

    def __init__(self, data, pos=0):
        self.data, self.pos, self.size = data, pos, len(data)

    def byte(self):
        pos = self.pos
        if pos >= self.size:
            raise SpineFormatError('文件意外结束')
        self.pos = pos + 1
        return self.data[pos]

    def sbyte(self):
        value = self.byte()
        return value - 256 if value >= 128 else value

    def boolean(self):
        return self.byte() != 0

    def varint(self, positive=True):
        """3.8 的 readInt(optimizePositive)：最多 5 字节，结果按 32 位有符号整数解释。"""
        result, shift = 0, 0
        for _ in range(5):
            b = self.byte()
            result |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
        result &= 0xFFFFFFFF
        if positive:
            return result - 0x100000000 if result & 0x80000000 else result
        return (result >> 1) ^ -(result & 1)

    def count(self):
        """读取元素个数：负数或超过剩余字节数（每个元素至少占 1 字节）时视为格式错误。"""
        value = self.varint()
        if value < 0 or value > self.size - self.pos:
            raise SpineFormatError(f'计数不合理（{value}），文件可能已损坏')
        return value

    def index(self, limit, what):
        """读取下标并检查范围。"""
        value = self.varint()
        if not 0 <= value < limit:
            raise SpineFormatError(f'{what}下标越界（{value}）')
        return value

    def float32(self):
        pos = self.pos
        if pos + 4 > self.size:
            raise SpineFormatError('文件意外结束')
        self.pos = pos + 4
        return _F32.unpack_from(self.data, pos)[0]

    def uint32(self):
        pos = self.pos
        if pos + 4 > self.size:
            raise SpineFormatError('文件意外结束')
        self.pos = pos + 4
        return _U32.unpack_from(self.data, pos)[0]

    def floats(self, count):
        pos = self.pos
        if count < 0 or pos + 4 * count > self.size:
            raise SpineFormatError('文件意外结束')
        self.pos = pos + 4 * count
        return struct.unpack_from(f'>{count}f', self.data, pos)

    def skip(self, size):
        if size < 0 or self.pos + size > self.size:
            raise SpineFormatError('文件意外结束')
        self.pos += size

    def raw(self, size):
        pos = self.pos
        if size < 0 or pos + size > self.size:
            raise SpineFormatError('文件意外结束')
        self.pos = pos + size
        return bytes(self.data[pos:pos + size])

    def string(self):
        """长度前缀 = 字节数 + 1，0 表示 null。3.8 写出的是 UTF-8。"""
        size = self.varint()
        if size == 0:
            return None
        if size < 0:
            raise SpineFormatError('字符串长度不合理')
        return self.raw(size - 1).decode('utf-8', 'surrogateescape')

    def curve(self):
        """3.8 readCurve：1 = stepped，2 = bezier（4 个 float），其他字节运行时按 linear 处理。"""
        kind = self.byte()
        if kind == CURVE_BEZIER:
            pos = self.pos
            if pos + 16 > self.size:
                raise SpineFormatError('文件意外结束')
            self.pos = pos + 16
            return (CURVE_BEZIER,) + _BEZ.unpack_from(self.data, pos)
        return STEPPED if kind == CURVE_STEPPED else LINEAR


def _varint_bytes(value):
    """把非负整数编码为 3.8 的变长整数（optimizePositive=true）。"""
    value &= 0xFFFFFFFF
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _curve_bytes(curve):
    """把曲线元组编码为二进制（linear 写 0、stepped 写 1、bezier 写 2 + 4 个 float）。"""
    if curve[0] == CURVE_BEZIER:
        try:
            return bytes((CURVE_BEZIER,)) + _BEZ.pack(*curve[1:])
        except (OverflowError, struct.error) as exc:
            raise ValueError(f'贝塞尔参数超出 float32 范围：{curve!r}') from exc
    return bytes((curve[0],))


def _normalize_curve(curve):
    """校验并规范化 commit 传入的曲线；不合法时抛 ValueError。"""
    try:
        kind, size = curve[0], len(curve)
    except (TypeError, IndexError, KeyError):
        raise ValueError(f'曲线写法不正确：{curve!r}') from None
    if size == 1 and kind == CURVE_LINEAR:
        return LINEAR
    if size == 1 and kind == CURVE_STEPPED:
        return STEPPED
    if size == 5 and kind == CURVE_BEZIER:
        try:
            values = tuple(float(v) for v in curve[1:])
        except (TypeError, ValueError):
            values = ()
        if len(values) == 4 and all(math.isfinite(v) for v in values):
            return (CURVE_BEZIER,) + values
    raise ValueError(f'曲线写法不正确：{curve!r}')


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------
@dataclass
class Bone:
    """骨骼 setup 姿态。parent 为父骨骼下标（根骨骼为 -1，父下标总小于子下标）。

    extra：其余 setup 数据，只在读取二进制时填写，供精简工程复核时比对（不参与 ==）：
    (skinRequired, 编辑器颜色)，没有导出 nonessential 数据时颜色为 None。
    """
    name: str
    parent: int
    rotation: float = 0.0
    x: float = 0.0
    y: float = 0.0
    scale_x: float = 1.0
    scale_y: float = 1.0
    shear_x: float = 0.0
    shear_y: float = 0.0
    length: float = 0.0
    transform_mode: int = 0      # TRANSFORM_MODES 的下标，0 = normal
    extra: tuple = field(default=(), compare=False, repr=False)


@dataclass
class Slot:
    """插槽：bone 为所属骨骼下标。

    extra：其余 setup 数据（只在读取二进制时填写，不参与 ==）：(颜色, 暗色, setup 附件名, 混合模式下标)，
    两种颜色都是 RGBA8888 整数，暗色 0xFFFFFFFF 表示没有。
    """
    name: str
    bone: int
    extra: tuple = field(default=(), compare=False, repr=False)


@dataclass
class Constraint:
    """约束（``SpineData.constraints`` 按 ik → transform → path 的顺序排列，时间轴 target 指向这里的下标）。

    bones：受约束骨骼下标；target：ik / transform 为目标骨骼下标，path 为目标插槽下标。
    position_mode / spacing_mode / rotate_mode 仅 path 有，分别是 POSITION_MODES / SPACING_MODES /
    ROTATE_MODES 的下标；其他约束为 None。
    extra：其余 setup 数据（只在读取二进制时填写，不参与 ==），第一项都是 skinRequired，之后按文件顺序：
    ik 为 mix、softness、弯曲方向、compress、stretch、uniform；transform 为 local、relative 与 10 个
    偏移 / 混合值；path 为 offsetRotation、position、spacing、rotateMix、translateMix。
    """
    kind: str
    name: str
    bones: tuple
    target: int
    position_mode: int = None
    spacing_mode: int = None
    rotate_mode: int = None
    order: int = 0
    extra: tuple = field(default=(), compare=False, repr=False)


@dataclass(eq=False)
class Geometry:
    """顶点类附件的 setup 顶点。

    - 无权重：``points`` 为 (V, 2)，坐标相对插槽所在骨骼。
    - 带权重：每个“影响”一行——``inf_vertex`` (I,) 顶点下标、``inf_bone`` (I,) 骨骼下标、
      ``inf_xy`` (I, 2) 相对该骨骼的坐标、``inf_w`` (I,) 权重。
    ``deform_length``：无权重为 2V，带权重为 2I（与 3.8 DeformTimeline 每帧数组长度一致）。
    """
    vertex_count: int
    weighted: bool
    points: np.ndarray = None
    inf_vertex: np.ndarray = None
    inf_bone: np.ndarray = None
    inf_xy: np.ndarray = None
    inf_w: np.ndarray = None

    @property
    def deform_length(self):
        return 2 * len(self.inf_bone) if self.weighted else 2 * self.vertex_count


def _plain_geometry(vertex_count, flat):
    """由无权重顶点数组 [x0, y0, x1, y1, ...] 构造 Geometry。"""
    points = np.asarray(flat, dtype=np.float64).reshape(vertex_count, 2)
    return Geometry(vertex_count, False, points=points)


def _weighted_geometry(vertex_count, inf_vertex, inf_bone, inf_xyw, bone_count):
    """由逐影响的列表构造带权重 Geometry，并检查骨骼下标。"""
    bones = np.asarray(inf_bone, dtype=np.int64)
    if len(bones) and (bones.min() < 0 or bones.max() >= bone_count):
        raise SpineFormatError('带权重顶点引用了不存在的骨骼')
    xyw = np.asarray(inf_xyw, dtype=np.float64).reshape(len(bones), 3)
    return Geometry(vertex_count, True, inf_vertex=np.asarray(inf_vertex, dtype=np.int64), inf_bone=bones,
                    inf_xy=xyw[:, :2].copy(), inf_w=xyw[:, 2].copy())


@dataclass(eq=False)
class Attachment:
    """skin 中的一个附件条目（SpineData.attachments 收录所有 skin 的全部条目）。

    - skin：二进制为 skin 下标（int；有 default skin 时它是 0），JSON 为 skin 名（str）。
    - slot：插槽下标；key：skin 条目键（时间轴按它引用附件）；name：附件自身名字（缺省等于 key）。
    - type：ATTACHMENT_TYPES 之一。region 使用 x / y / rotation / scale_x / scale_y / width / height，
      point 使用 x / y / rotation。
    - geometry：顶点类附件（boundingbox / mesh / linkedmesh / path / clipping）的顶点；
      linkedmesh 解析为父网格的顶点，``source`` 指向最终提供顶点的 mesh（其他顶点类附件指向自身）。
    - linkedmesh 另记录 parent_skin（原始 skin 名，None 表示 default skin）、parent_key、inherit_deform。
    - extra：其余 setup 数据（只在读取二进制时填写，供精简工程复核时比对），按类型：
      region 为 (path, 颜色)；mesh 为 (path, 颜色, UV, 三角形原始字节, hull 长度, 边原始字节)；
      linkedmesh 为 (path, 颜色)；path 为 (closed, constantSpeed, 各段长度)；clipping 为 (结束插槽名,)；
      point / boundingbox 为空。导出了 nonessential 数据时，point / boundingbox / path / clipping 末尾再加
      编辑器颜色；没有导出时 mesh 的边为 None。path 缺省时按 3.8 运行时的规则换成附件名。
    """
    skin: object
    slot: int
    key: str
    name: str
    type: str
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    scale_x: float = 1.0
    scale_y: float = 1.0
    width: float = 0.0
    height: float = 0.0
    vertex_count: int = 0
    geometry: Geometry = field(default=None, repr=False)
    parent_skin: object = None
    parent_key: str = None
    inherit_deform: bool = True
    source: 'Attachment' = field(default=None, repr=False)
    extra: tuple = field(default=(), repr=False)


@dataclass(eq=False)
class DeformGeometry:
    """deform 时间轴对应的几何（``SpineData.deform_geometry`` 的返回值）。

    attachment：时间轴引用的附件；source：提供顶点的附件（linkedmesh 解析到父网格）；
    slot / bone：插槽下标与插槽所在骨骼下标。其余字段含义同 :class:`Geometry`。
    """
    attachment: Attachment
    source: Attachment
    slot: int
    bone: int
    vertex_count: int
    deform_length: int
    weighted: bool
    points: np.ndarray = None
    inf_vertex: np.ndarray = None
    inf_bone: np.ndarray = None
    inf_xy: np.ndarray = None
    inf_w: np.ndarray = None


@dataclass(eq=False)
class Animation:
    """一个动画：channels 顺序为 slots → bones → ik → transform → path → deform → drawOrder → event。"""
    name: str
    channels: list = field(default_factory=list)

    @property
    def duration(self):
        """各时间轴最后一帧时间的最大值（与 3.8 运行时计算动画时长的方式一致）。"""
        return max((float(ch.times[-1]) for ch in self.channels if len(ch.times)), default=0.0)



# ---------------------------------------------------------------------------
# 通道
# ---------------------------------------------------------------------------
class Channel:
    """一条时间轴的帧数据。

    - kind：CHANNEL_KINDS 之一。
    - target：rotate / translate / scale / shear 为骨骼下标；color / twoColor / attachment 为插槽下标；
      ik / transform / path* 为 ``SpineData.constraints`` 的下标；deform 为 (skin 键, 插槽下标, 附件键)；
      drawOrder / event 为 None。
    - times：np.float64 (n,)；values：数值通道为 np.float64 (n, C)，token 通道为长度 n 的列表。
    - curves：长度 n，第 i 项是第 i 帧到第 i+1 帧之间的曲线元组，最后一项为 None；token 通道全部为 None。
    - steps：仅 ik 有，每帧一个 (bend, compress, stretch)；其他通道为 None。
    """
    __slots__ = ('kind', 'target', 'times', 'values', 'curves', 'steps', '_backend', '_handle')

    def __init__(self, kind, target, times, values, curves, steps=None, backend=None, handle=None):
        self.kind, self.target = kind, target
        self.times, self.values, self.curves, self.steps = times, values, curves, steps
        self._backend, self._handle = backend, handle

    def __len__(self):
        return len(self.times)

    def __repr__(self):
        return f'<Channel {self.kind} target={self.target!r} frames={len(self.times)}>'

    @property
    def has_curves(self):
        """是否带曲线（attachment / drawOrder / event 没有曲线）。"""
        return self.kind not in TOKEN_KINDS

    def commit(self, kept):
        """只保留 kept 中的帧，并写回所属文件的内存数据。

        kept：``[(原帧下标, 以该帧开头那一段的新曲线), ...]``，下标严格递增，首项为 0、末项为 n-1。
        带曲线的通道中，非最后一个保留帧的曲线必须是合法曲线元组；最后一帧的曲线与 token 通道的曲线会被忽略。
        全部帧保留且曲线不变时不做任何改动，返回 False；否则写回并同步更新本对象的各个数组，返回 True。
        """
        n = len(self.times)
        pairs = []
        try:
            for item in kept:
                index, curve = item
                pairs.append((operator.index(index), curve))
        except (TypeError, ValueError) as exc:
            raise ValueError('kept 的每一项应为 (帧下标, 曲线)') from exc
        if not pairs:
            raise ValueError('kept 不能为空')
        indices = [index for index, _ in pairs]
        if indices[0] != 0 or indices[-1] != n - 1:
            raise ValueError(f'kept 必须以第 0 帧开头、以最后一帧（{n - 1}）结尾')
        for a, b in zip(indices, indices[1:]):
            if b <= a:
                raise ValueError('kept 中的帧下标必须严格递增')
        if self.has_curves:
            curves = [_normalize_curve(curve) for _, curve in pairs[:-1]] + [None]
        else:
            curves = [None] * len(pairs)
        if len(indices) == n and curves == self.curves:
            return False
        curves = self._backend._commit(self, indices, curves)
        idx = np.asarray(indices, dtype=np.intp)
        self.times = self.times[idx]
        if isinstance(self.values, np.ndarray):
            self.values = self.values[idx]
        else:
            self.values = [self.values[i] for i in indices]
        if self.steps is not None:
            self.steps = [self.steps[i] for i in indices]
        self.curves = curves
        return True


def _make_values(kind, rows, n, width=None):
    """把逐帧读取的结果整理成 (values, steps)。"""
    if kind in TOKEN_KINDS:
        return rows, None
    if kind == 'ik':
        values = np.array([row[:2] for row in rows], dtype=np.float64).reshape(n, 2)
        return values, [tuple(row[2:]) for row in rows]
    if kind == 'deform':
        return np.array(rows, dtype=np.float64).reshape(n, width), None
    return np.array(rows, dtype=np.float64).reshape(n, VALUE_WIDTH[kind]), None


def _resolve_sources(attachments, att_index, skin_key):
    """为顶点类附件填写 source / geometry；linkedmesh 沿父链找到提供顶点的 mesh（防止成环）。"""
    for att in attachments:
        if att.type not in VERTEX_TYPES:
            continue
        node, seen = att, set()
        while node.type == 'linkedmesh':
            if id(node) in seen:
                raise SpineFormatError(f'linkedmesh 的父网格引用成环：{att.key}')
            seen.add(id(node))
            parent = att_index.get((skin_key(node.parent_skin), node.slot, node.parent_key))
            if parent is None or parent.type not in ('mesh', 'linkedmesh'):
                raise SpineFormatError(f'找不到 linkedmesh 的父网格：{node.parent_key}')
            node = parent
        att.source = node
        att.geometry = node.geometry
        att.vertex_count = node.vertex_count


# ---------------------------------------------------------------------------
# 二进制后端
# ---------------------------------------------------------------------------
_SLOT_KINDS = ('attachment', 'color', 'twoColor')
_BONE_KINDS = ('rotate', 'translate', 'scale', 'shear')
_PATH_KINDS = ('pathPosition', 'pathSpacing', 'pathMix')


class _BinTimeline:
    """二进制时间轴块：buf 从帧数 varint 开始到最后一帧结束；heads / curve_spans 为各帧在 buf 内的区间。"""
    __slots__ = ('buf', 'heads', 'curve_spans')

    def __init__(self, buf, heads, curve_spans):
        self.buf, self.heads, self.curve_spans = buf, heads, curve_spans


class _BinaryBackend:
    """二进制文件的写回：pieces 交替存放原始字节块与 _BinTimeline，按顺序拼接即为文件内容。"""
    format = 'binary'

    def __init__(self, data):
        self.data = data
        self.pieces = []
        self.dirty = False

    def encode(self):
        return b''.join(piece if isinstance(piece, bytes) else piece.buf for piece in self.pieces)

    def set_paths(self, images, audio):
        return False

    def _commit(self, channel, indices, curves):
        """重建时间轴块：保留帧的 time + values 原样复制；曲线不变时复用原字节，否则重新打包。"""
        tl, old = channel._handle, channel.curves
        buf, spans = tl.buf, tl.curve_spans
        out = bytearray(_varint_bytes(len(indices)))
        heads, new_spans, effective = [], [], []
        last = len(indices) - 1
        for j, i in enumerate(indices):
            start, end = tl.heads[i]
            head_pos = len(out)
            out += buf[start:end]
            heads.append((head_pos, len(out)))
            if spans is None or j == last:
                effective.append(None)
                continue
            curve_pos = len(out)
            if curves[j] == old[i]:
                a, b = spans[i]
                out += buf[a:b]
                effective.append(old[i])
            else:
                packed = _curve_bytes(curves[j])
                out += packed
                if packed[0] == CURVE_BEZIER:
                    effective.append((CURVE_BEZIER,) + _BEZ.unpack_from(packed, 1))
                else:
                    effective.append(curves[j])
            new_spans.append((curve_pos, len(out)))
        tl.buf, tl.heads = bytes(out), heads
        if spans is not None:
            tl.curve_spans = new_spans
        self.dirty = True
        return effective


def _printable_ascii(text):
    return all(' ' <= ch <= '~' for ch in text)


def _binary_header(data):
    """识别二进制头部，返回 (版本字符串, 版本之后的位置)。

    3.x 头部为 hash 字符串 + 版本字符串；4.x 头部为 8 字节 hash + 版本字符串。两种都认不出时抛 SpineFormatError。
    """
    for long_hash in (False, True):
        r = _Reader(data)
        try:
            if long_hash:
                r.skip(8)
            else:
                text = r.string()
                if text and not _printable_ascii(text):
                    continue
            version = r.string()
        except SpineFormatError:
            continue
        if version and _BIN_VERSION_RE.match(version):
            return version, r.pos
    raise SpineFormatError('无法识别的 Spine 文件')


def _rgba(value):
    return ((value >> 24) / 255.0, ((value >> 16) & 255) / 255.0, ((value >> 8) & 255) / 255.0,
            (value & 255) / 255.0)


def _load_binary(raw):
    """按 3.8 SkeletonBinary 的顺序解析，返回 SpineData。"""
    data = bytes(raw)
    version, pos = _binary_header(data)
    _check_version(version)
    r = _Reader(data, pos)
    backend = _BinaryBackend(data)
    r.floats(4)
    nonessential = r.boolean()
    fps = images = audio = None
    if nonessential:
        fps = r.float32()
        images = r.string() or None
        audio = r.string() or None
    strings = [r.string() for _ in range(r.count())]

    def ref():
        index = r.varint()
        if index == 0:
            return None
        if not 0 < index <= len(strings):
            raise SpineFormatError(f'字符串引用越界（{index}）')
        return strings[index - 1]

    def mode(choices, what):
        value = r.varint()
        if not 0 <= value < len(choices):
            raise SpineFormatError(f'未知的{what}（{value}）')
        return value

    bones = []
    for i in range(r.count()):
        name = r.string()
        parent = -1 if i == 0 else r.index(i, '父骨骼')
        values = r.floats(8)
        transform_mode = mode(TRANSFORM_MODES, '骨骼变换模式')
        extra = (r.boolean(), r.uint32() if nonessential else None)          # skinRequired、编辑器颜色
        bones.append(Bone(name, parent, *values, transform_mode, extra=extra))
    slots = []
    for _ in range(r.count()):
        name, bone = r.string(), r.index(len(bones), '骨骼')
        extra = (r.uint32(), r.uint32(), ref(), mode(range(4), '混合模式'))   # 颜色、暗色、setup 附件、混合模式
        slots.append(Slot(name, bone, extra=extra))

    constraints = []
    counts = []
    for kind in ('ik', 'transform', 'path'):
        counts.append(r.count())
        for _ in range(counts[-1]):
            name, order = r.string(), r.varint()
            skin_required = r.boolean()
            members = tuple(r.index(len(bones), '骨骼') for _ in range(r.count()))
            if kind == 'path':
                target = r.index(len(slots), '插槽')
                modes = (mode(POSITION_MODES, '路径位置模式'), mode(SPACING_MODES, '路径间距模式'),
                         mode(ROTATE_MODES, '路径旋转模式'))
                extra = (skin_required,) + r.floats(5)
                constraints.append(Constraint(kind, name, members, target, *modes, order=order, extra=extra))
            else:
                target = r.index(len(bones), '骨骼')
                if kind == 'ik':
                    extra = (skin_required,) + r.floats(2) + (r.sbyte(), r.boolean(), r.boolean(), r.boolean())
                else:
                    extra = (skin_required, r.boolean(), r.boolean()) + r.floats(10)
                constraints.append(Constraint(kind, name, members, target, order=order, extra=extra))
    n_ik, n_tr, n_path = counts

    skins, attachments, att_index = [], [], {}

    def read_vertices(count):
        if not r.boolean():
            return _plain_geometry(count, r.floats(2 * count))
        inf_vertex, inf_bone, inf_xyw = [], [], []
        for vertex in range(count):
            for _ in range(r.count()):
                inf_vertex.append(vertex)
                inf_bone.append(r.varint())
                inf_xyw.extend(r.floats(3))
        return _weighted_geometry(count, inf_vertex, inf_bone, inf_xyw, len(bones))

    def read_attachment(skin, slot, key):
        name = ref()
        type_index = r.byte()
        if type_index >= len(ATTACHMENT_TYPES):
            raise SpineFormatError(f'未知附件类型（{type_index}）')
        att = Attachment(skin, slot, key, key if name is None else name, ATTACHMENT_TYPES[type_index])
        kind = att.type
        if kind == 'region':
            path = ref()
            att.rotation, att.x, att.y, att.scale_x, att.scale_y, att.width, att.height = r.floats(7)
            att.extra = (att.name if path is None else path, r.uint32())
        elif kind == 'point':
            att.rotation, att.x, att.y = r.floats(3)
            att.extra = (r.uint32(),) if nonessential else ()
        elif kind == 'linkedmesh':
            path, color = ref(), r.uint32()
            att.parent_skin, att.parent_key, att.inherit_deform = ref(), ref(), r.boolean()
            if nonessential:
                att.width, att.height = r.floats(2)
            att.extra = (att.name if path is None else path, color)
        elif kind == 'mesh':
            path, color = ref(), r.uint32()
            att.vertex_count = r.count()
            uvs = r.floats(2 * att.vertex_count)
            triangles = r.raw(2 * r.count())
            att.geometry = read_vertices(att.vertex_count)
            hull, edges = r.varint(), None
            if nonessential:
                edges = r.raw(2 * r.count())
                att.width, att.height = r.floats(2)
            att.extra = (att.name if path is None else path, color, uvs, triangles, hull, edges)
        else:
            extra = []
            if kind == 'path':
                extra += (r.boolean(), r.boolean())                       # closed、constantSpeed
            elif kind == 'clipping':
                extra.append(slots[r.index(len(slots), '插槽')].name)       # 结束插槽
            att.vertex_count = r.count()
            att.geometry = read_vertices(att.vertex_count)
            if kind == 'path':
                extra.append(r.floats(att.vertex_count // 3))             # 各段长度
            if nonessential:
                extra.append(r.uint32())                                  # 编辑器颜色
            att.extra = tuple(extra)
        return att

    def read_entries(skin, slot_count):
        for _ in range(slot_count):
            slot = r.index(len(slots), '插槽')
            for _ in range(r.count()):
                key = ref()
                if key is None:
                    raise SpineFormatError('skin 条目缺少名字')
                att = read_attachment(skin, slot, key)
                attachments.append(att)
                att_index[(skin, slot, key)] = att

    slot_count = r.count()
    has_default = slot_count > 0
    if has_default:
        skins.append('default')
        read_entries(0, slot_count)
    skin_members = {}
    for _ in range(r.count()):
        skin_name = ref()
        if skin_name is None:
            raise SpineFormatError('skin 缺少名字')
        bone_names = tuple(bones[r.index(len(bones), '骨骼')].name for _ in range(r.count()))
        constraint_keys, offset = [], 0
        for limit in counts:
            for _ in range(r.count()):
                item = constraints[offset + r.index(limit, '约束')]
                constraint_keys.append((item.kind, item.name))
            offset += limit
        skins.append(skin_name)
        skin_members[skin_name] = (bone_names, tuple(constraint_keys))
        read_entries(len(skins) - 1, r.count())

    def skin_key(name):
        if name is None:
            if has_default:
                return 0
        elif name in skins:
            return skins.index(name)
        raise SpineFormatError(f'找不到 skin：{name or "default"}')

    _resolve_sources(attachments, att_index, skin_key)

    event_audio = []
    event_names = []
    event_values = []
    for _ in range(r.count()):
        event_names.append(ref())
        values = (r.varint(False), r.float32(), r.string(), r.string())   # int、float、string、audio
        has_audio = values[3] is not None
        if has_audio:
            values += r.floats(2)                                          # volume、balance
        event_audio.append(has_audio)
        event_values.append(values)

    pieces, cut = backend.pieces, [0]

    def timeline(channels, kind, target, read_value, curves=True, width=None):
        start = r.pos
        n = r.count()
        if n == 0:
            return
        times = np.empty(n, dtype=np.float64)
        rows, heads, spans, curve_list = [], [], [], []
        last = n - 1
        for i in range(n):
            head = r.pos
            times[i] = r.float32()
            rows.append(read_value())
            heads.append((head - start, r.pos - start))
            if curves and i < last:
                mark = r.pos
                curve_list.append(r.curve())
                spans.append((mark - start, r.pos - start))
            else:
                curve_list.append(None)
        if start > cut[0]:
            pieces.append(data[cut[0]:start])
        handle = _BinTimeline(data[start:r.pos], heads, spans if curves else None)
        pieces.append(handle)
        cut[0] = r.pos
        values, steps = _make_values(kind, rows, n, width)
        channels.append(Channel(kind, target, times, values, curve_list, steps, backend, handle))

    def one_float():
        return (r.float32(),)

    def two_floats():
        return r.floats(2)

    def four_floats():
        return r.floats(4)

    def color():
        return _rgba(r.uint32())

    def two_color():
        light, dark = r.uint32(), r.uint32()
        return _rgba(light) + (((dark >> 16) & 255) / 255.0, ((dark >> 8) & 255) / 255.0, (dark & 255) / 255.0)

    def ik_value():
        mix, softness = r.floats(2)
        return (mix, softness, r.sbyte(), r.boolean(), r.boolean())

    def deform_reader(length):
        def read():
            row = np.zeros(length)
            end = r.varint()
            if end:
                begin = r.varint()
                if end < 0 or begin < 0 or begin + end > length:
                    raise SpineFormatError('deform 帧的偏移超出顶点数组范围')
                row[begin:begin + end] = r.floats(end)
            return row
        return read

    def draw_order():
        begin = r.pos
        count = r.count()
        if count > len(slots):
            raise SpineFormatError('drawOrder 帧的偏移数量超过插槽数量')
        for _ in range(count):
            r.index(len(slots), '插槽')
            r.varint()
        return data[begin:r.pos]

    def event():
        begin = r.pos
        index = r.index(len(event_audio), '事件')
        r.varint(False)
        r.skip(4)
        if r.boolean():
            r.string()
        if event_audio[index]:
            r.skip(8)
        return data[begin:r.pos]

    slot_readers = (ref, color, two_color)
    animations = []
    for _ in range(r.count()):
        name = r.string()
        channels = []
        for _ in range(r.count()):
            slot = r.index(len(slots), '插槽')
            for _ in range(r.count()):
                type_index = r.byte()
                if type_index >= len(_SLOT_KINDS):
                    raise SpineFormatError(f'未知的插槽时间轴类型（{type_index}）')
                timeline(channels, _SLOT_KINDS[type_index], slot, slot_readers[type_index], curves=type_index != 0)
        for _ in range(r.count()):
            bone = r.index(len(bones), '骨骼')
            for _ in range(r.count()):
                type_index = r.byte()
                if type_index >= len(_BONE_KINDS):
                    raise SpineFormatError(f'未知的骨骼时间轴类型（{type_index}）')
                timeline(channels, _BONE_KINDS[type_index], bone, one_float if type_index == 0 else two_floats)
        for _ in range(r.count()):
            timeline(channels, 'ik', r.index(n_ik, 'IK 约束'), ik_value)
        for _ in range(r.count()):
            timeline(channels, 'transform', n_ik + r.index(n_tr, '变换约束'), four_floats)
        for _ in range(r.count()):
            target = n_ik + n_tr + r.index(n_path, '路径约束')
            for _ in range(r.count()):
                type_index = r.byte()
                if type_index >= len(_PATH_KINDS):
                    raise SpineFormatError(f'未知的路径约束时间轴类型（{type_index}）')
                timeline(channels, _PATH_KINDS[type_index], target, two_floats if type_index == 2 else one_float)
        for _ in range(r.count()):
            skin = r.index(len(skins), 'skin')
            for _ in range(r.count()):
                slot = r.index(len(slots), '插槽')
                for _ in range(r.count()):
                    key = ref()
                    att = att_index.get((skin, slot, key))
                    if att is None or att.type not in VERTEX_TYPES:
                        raise SpineFormatError(f'deform 时间轴引用的附件不存在或不是顶点类附件：{key}')
                    length = att.geometry.deform_length
                    timeline(channels, 'deform', (skin, slot, key), deform_reader(length), width=length)
        timeline(channels, 'drawOrder', None, draw_order, curves=False)
        timeline(channels, 'event', None, event, curves=False)
        animations.append(Animation(name, channels))
    if r.pos != len(data):
        raise SpineFormatError(f'动画数据之后还有 {len(data) - r.pos} 字节无法解析')
    if cut[0] < len(data):
        pieces.append(data[cut[0]:])
    return SpineData(backend, version, fps, images, audio, bones, slots, constraints, skins,
                     attachments, animations, att_index, event_names=event_names, skin_members=skin_members,
                     event_values=event_values)


# ---------------------------------------------------------------------------
# JSON：保留原始写法的数字 / 字符串
# ---------------------------------------------------------------------------
class _JsonFloat(float):
    """保留原文写法的浮点数（如 ``-256.0``、``1E5``）。"""
    __slots__ = ('text',)

    def __new__(cls, text):
        value = float.__new__(cls, text)
        if not math.isfinite(value):
            raise SpineFormatError(f'JSON 中出现非有限数值：{text}')
        value.text = text
        return value


class _JsonInt(int):
    """保留原文写法的整数（目前只用于 ``-0``）。"""

    def __new__(cls, text):
        value = int.__new__(cls, text)
        value.text = text
        return value


class _JsonStr(str):
    """保留原文转义写法的字符串（原文写法与标准转义结果不同时才使用）。"""

    def __new__(cls, value, text):
        obj = str.__new__(cls, value)
        obj.text = text
        return obj


def _json_int(text):
    return _JsonInt(text) if text == '-0' else int(text)


def _json_constant(name):
    raise SpineFormatError(f'JSON 中出现非有限数值：{name}')


def _json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SpineFormatError(f'JSON 对象中有重复的键：{key}')
        result[key] = value
    return result


_STR_LITERAL_RE = re.compile(r'"(?:[^"\\]|\\.)*"', re.S)
_CONTROL_RE = re.compile(r'[\x00-\x1f]')
_NEEDS_ESCAPE_RE = re.compile(r'["\\\x00-\x1f]')
_encode_basestring = json.encoder.encode_basestring


def _quote(value):
    """新写入字符串的 JSON 写法：不含需要转义的字符时直接加引号。"""
    if _NEEDS_ESCAPE_RE.search(value) is None:
        return '"' + value + '"'
    return _encode_basestring(value)


def _restore_string_literals(text, root):
    """原文中有转义或控制字符、且标准写法与原文不同的字符串，替换为带原文的 _JsonStr。"""
    literals = [m.group() for m in _STR_LITERAL_RE.finditer(text)]
    if not any('\\' in lit or _CONTROL_RE.search(lit) for lit in literals):
        return root
    stream = iter(literals)

    def fix(value):
        literal = next(stream, None)
        if literal is None or ('\\' not in literal and not _CONTROL_RE.search(literal)):
            return value
        return value if _encode_basestring(value) == literal else _JsonStr(value, literal)

    def walk(node):
        if isinstance(node, str):
            return fix(node)
        if isinstance(node, dict):
            items = [(fix(key), walk(value)) for key, value in node.items()]
            node.clear()
            node.update(items)
        elif isinstance(node, list):
            node[:] = [walk(value) for value in node]
        return node

    return walk(root)


# ---------------------------------------------------------------------------
# JSON：按 3.8 SkeletonJson 的规则读取字段
# ---------------------------------------------------------------------------
def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _num(obj, key, default):
    """getFloat：缺失或 null 时取默认值；其他非数字写法视为格式错误。"""
    value = obj.get(key)
    if value is None:
        return default
    if not _is_number(value):
        raise SpineFormatError(f'"{key}" 应为数字，实际为 {value!r}')
    return float(value)


def _required_num(obj, key):
    if obj.get(key) is None:
        raise SpineFormatError(f'缺少必需的数字字段 "{key}"')
    return _num(obj, key, 0.0)


def _int_value(value, what):
    """整数字段：接受整数或整数值的浮点数。"""
    if _is_number(value) and float(value).is_integer():
        return int(value)
    raise SpineFormatError(f'{what} 应为整数，实际为 {value!r}')


def _bool(obj, key, default):
    value = obj.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise SpineFormatError(f'"{key}" 应为布尔值，实际为 {value!r}')
    return value


def _str_field(obj, key, what):
    value = obj.get(key)
    if not isinstance(value, str):
        raise SpineFormatError(f'{what}缺少字符串字段 "{key}"')
    return value


def _dict_of(value, what):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SpineFormatError(f'{what}应为对象')
    return value


def _list_of(value, what):
    if value is None:
        return []
    if not isinstance(value, list):
        raise SpineFormatError(f'{what}应为数组')
    return value


def _lookup(index, name, what):
    try:
        return index[name]
    except (KeyError, TypeError):
        raise SpineFormatError(f'找不到{what}：{name!r}') from None


def _mode_value(obj, key, choices, default):
    value = obj.get(key)
    value = default if value is None else value
    if value not in choices:
        raise SpineFormatError(f'"{key}" 的取值不正确：{value!r}')
    return choices.index(value)


def _number_list(value, what):
    items = _list_of(value, what)
    for item in items:
        if not _is_number(item):
            raise SpineFormatError(f'{what}中出现非数字：{item!r}')
    return items


_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')


def _hex_color(value, channels, what):
    """Color.valueOf：rrggbb[aa]，可带 #；长度不是 8 时 alpha 为 255。返回 channels 个 0~1 的分量。"""
    if not isinstance(value, str):
        raise SpineFormatError(f'{what}应为十六进制颜色字符串')
    text = value[1:] if value.startswith('#') else value
    size = 8 if len(text) == 8 else 6
    if len(text) < 6 or not _HEX_DIGITS.issuperset(text[:size]):
        raise SpineFormatError(f'{what}的颜色写法不正确：{value!r}')
    parts = [int(text[k:k + 2], 16) / 255.0 for k in range(0, size, 2)]
    if size == 6:
        parts.append(1.0)
    return tuple(parts[:channels])


def _json_curve(frame):
    """readCurve：字符串为 stepped，数字为 bezier（c2 / c3 / c4 默认 0 / 1 / 1），没有 curve 为 linear。"""
    if 'curve' not in frame:
        return LINEAR
    curve = frame['curve']
    if isinstance(curve, str):
        return STEPPED
    if not _is_number(curve):
        raise SpineFormatError(f'不支持的曲线写法（3.8 只接受 "stepped" 或数字）：{curve!r}')
    return (CURVE_BEZIER, float(curve), _num(frame, 'c2', 0.0), _num(frame, 'c3', 1.0), _num(frame, 'c4', 1.0))


def _freeze(value):
    """把 JSON 值转成可比较、可哈希的形式（对象按键排序）。"""
    if isinstance(value, dict):
        return tuple(sorted((str(key), _freeze(item)) for key, item in value.items()))
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, bool) or value is None:
        return value
    return float(value) if isinstance(value, float) else int(value)



def _json_vertices(item, vertex_count, bone_count):
    """readVertices：长度等于 2V 时为无权重，否则按 (骨骼数, (骨骼, x, y, 权重)×骨骼数) 逐顶点解析。"""
    if 'vertices' not in item:
        raise SpineFormatError('顶点类附件缺少 "vertices"')
    raw = _number_list(item['vertices'], '"vertices"')
    if len(raw) == 2 * vertex_count:
        return _plain_geometry(vertex_count, raw)
    inf_vertex, inf_bone, inf_xyw = [], [], []
    i, vertex, size = 0, 0, len(raw)
    while i < size:
        count = _int_value(raw[i], '带权重顶点的骨骼数')
        i += 1
        if count < 0 or i + 4 * count > size:
            raise SpineFormatError('带权重顶点的数据不完整')
        for _ in range(count):
            inf_vertex.append(vertex)
            inf_bone.append(_int_value(raw[i], '带权重顶点的骨骼下标'))
            inf_xyw.extend(raw[i + 1:i + 4])
            i += 4
        vertex += 1
    if vertex != vertex_count:
        raise SpineFormatError(f'带权重顶点的数量（{vertex}）与顶点数（{vertex_count}）不一致')
    return _weighted_geometry(vertex_count, inf_vertex, inf_bone, inf_xyw, bone_count)


def _json_attachment(item, skin, slot, key, slot_index, bone_count):
    """readAttachment：带 "parent" 的 mesh / linkedmesh 记为 linkedmesh，其余按 "type"（默认 region）。"""
    if not isinstance(item, dict):
        raise SpineFormatError(f'附件 {key!r} 应为对象')
    name = item.get('name')
    if name is None:
        name = key
    elif not isinstance(name, str):
        raise SpineFormatError(f'附件 {key!r} 的 "name" 应为字符串')
    type_name = item.get('type')
    type_name = 'region' if type_name is None else type_name
    if type_name not in ATTACHMENT_TYPES:
        raise SpineFormatError(f'未知附件类型：{type_name!r}')
    if type_name in ('mesh', 'linkedmesh'):
        type_name = 'mesh' if item.get('parent') is None else 'linkedmesh'
    att = Attachment(skin, slot, str(key), str(name), type_name)
    if type_name in ('region', 'point'):
        att.x, att.y, att.rotation = _num(item, 'x', 0.0), _num(item, 'y', 0.0), _num(item, 'rotation', 0.0)
        if type_name == 'region':
            att.scale_x, att.scale_y = _num(item, 'scaleX', 1.0), _num(item, 'scaleY', 1.0)
            att.width, att.height = _required_num(item, 'width'), _required_num(item, 'height')
        return att
    if type_name in ('mesh', 'linkedmesh'):
        att.width, att.height = _num(item, 'width', 0.0), _num(item, 'height', 0.0)
    if type_name == 'linkedmesh':
        parent_skin = item.get('skin')
        if not isinstance(item['parent'], str) or not (parent_skin is None or isinstance(parent_skin, str)):
            raise SpineFormatError(f'linkedmesh {key!r} 的 "parent" / "skin" 应为字符串')
        att.parent_skin, att.parent_key = parent_skin, str(item['parent'])
        att.inherit_deform = _bool(item, 'deform', True)
        return att
    if type_name == 'mesh':
        if item.get('uvs') is None or item.get('triangles') is None:
            raise SpineFormatError(f'mesh {key!r} 缺少 "uvs" 或 "triangles"')
        uvs = _number_list(item['uvs'], '"uvs"')
        _list_of(item['triangles'], '"triangles"')
        if len(uvs) % 2:
            raise SpineFormatError(f'mesh {key!r} 的 "uvs" 长度不是偶数')
        att.vertex_count = len(uvs) // 2
    else:
        if item.get('vertexCount') is None:
            raise SpineFormatError(f'{type_name} {key!r} 缺少 "vertexCount"')
        att.vertex_count = _int_value(item['vertexCount'], '"vertexCount"')
        if att.vertex_count < 0:
            raise SpineFormatError(f'{type_name} {key!r} 的 "vertexCount" 不能为负数')
        if type_name == 'clipping' and item.get('end') is not None:
            _lookup(slot_index, item['end'], '裁剪结束插槽')
    att.geometry = _json_vertices(item, att.vertex_count, bone_count)
    return att


def _json_root_version(root):
    """取 skeleton.spine；不像 Spine 数据时抛 SpineFormatError，没有版本号时返回 None。"""
    if isinstance(root, dict):
        skeleton = root.get('skeleton')
        if isinstance(skeleton, dict):
            version = skeleton.get('spine')
            return str(version) if isinstance(version, str) else None
        if 'bones' in root:
            return None
    raise SpineFormatError('无法识别的 Spine 文件')


def _load_json(raw):
    """按 3.8 SkeletonJson 的规则解析，返回 SpineData。"""
    bom = raw.startswith(b'\xef\xbb\xbf')
    text = raw.decode('utf-8-sig')
    root = json.loads(text, strict=False, parse_float=_JsonFloat, parse_int=_json_int,
                      parse_constant=_json_constant, object_pairs_hook=_json_pairs)
    version = _check_version(_json_root_version(root))
    root = _restore_string_literals(text, root)
    backend = _JsonBackend(raw, text, root, bom)
    skeleton = root['skeleton']
    fps = float(skeleton['fps']) if _is_number(skeleton.get('fps')) else None
    images = skeleton.get('images')
    audio = skeleton.get('audio')
    images = str(images) if isinstance(images, str) else None
    audio = str(audio) if isinstance(audio, str) else None

    bones, bone_index = [], {}
    for item in _list_of(root.get('bones'), '"bones"'):
        item = _dict_of(item, '骨骼')
        name = _str_field(item, 'name', '骨骼')
        parent = item.get('parent')
        parent = -1 if parent is None else _lookup(bone_index, parent, '父骨骼')
        bones.append(Bone(str(name), parent, _num(item, 'rotation', 0.0), _num(item, 'x', 0.0), _num(item, 'y', 0.0),
                          _num(item, 'scaleX', 1.0), _num(item, 'scaleY', 1.0), _num(item, 'shearX', 0.0),
                          _num(item, 'shearY', 0.0), _num(item, 'length', 0.0),
                          _mode_value(item, 'transform', TRANSFORM_MODES, 'normal')))
        bone_index.setdefault(name, len(bones) - 1)
    slots, slot_index = [], {}
    for item in _list_of(root.get('slots'), '"slots"'):
        item = _dict_of(item, '插槽')
        name = _str_field(item, 'name', '插槽')
        slots.append(Slot(str(name), _lookup(bone_index, item.get('bone'), '插槽所属骨骼')))
        slot_index.setdefault(name, len(slots) - 1)

    constraints, cons_index = [], {'ik': {}, 'transform': {}, 'path': {}}
    for kind in ('ik', 'transform', 'path'):
        for item in _list_of(root.get(kind), f'"{kind}"'):
            item = _dict_of(item, '约束')
            name = _str_field(item, 'name', '约束')
            members = tuple(_lookup(bone_index, bone, '约束骨骼') for bone in _list_of(item.get('bones'), '约束骨骼'))
            order = _int_value(item.get('order', 0), '"order"') if item.get('order') is not None else 0
            if kind == 'path':
                target = _lookup(slot_index, item.get('target'), '路径约束目标插槽')
                modes = (_mode_value(item, 'positionMode', POSITION_MODES, 'percent'),
                         _mode_value(item, 'spacingMode', SPACING_MODES, 'length'),
                         _mode_value(item, 'rotateMode', ROTATE_MODES, 'tangent'))
                constraints.append(Constraint(kind, str(name), members, target, *modes, order=order))
            else:
                target = _lookup(bone_index, item.get('target'), '约束目标骨骼')
                constraints.append(Constraint(kind, str(name), members, target, order=order))
            cons_index[kind].setdefault(name, len(constraints) - 1)

    raw_skins = root.get('skins')
    if isinstance(raw_skins, dict):          # 3.7 及更早的对象写法：skin 名 → {插槽: {条目}}
        skin_items = list(raw_skins.items())
    else:
        skin_items = []
        for item in _list_of(raw_skins, '"skins"'):
            item = _dict_of(item, 'skin')
            for bone in _list_of(item.get('bones'), 'skin 骨骼'):
                _lookup(bone_index, bone, 'skin 骨骼')
            for kind in ('ik', 'transform', 'path'):
                for cname in _list_of(item.get(kind), 'skin 约束'):
                    _lookup(cons_index[kind], cname, 'skin 约束')
            skin_items.append((_str_field(item, 'name', 'skin'), item.get('attachments')))
    skins, attachments, att_index = [], [], {}
    for skin_name, slot_map in skin_items:
        skin_name = str(skin_name)
        skins.append(skin_name)
        for slot_name, entries in _dict_of(slot_map, 'skin 附件表').items():
            slot = _lookup(slot_index, slot_name, '插槽')
            for key, item in _dict_of(entries, 'skin 附件表').items():
                att = _json_attachment(item, skin_name, slot, key, slot_index, len(bones))
                attachments.append(att)
                att_index.setdefault((skin_name, slot, att.key), att)

    def skin_key(name):
        name = 'default' if name is None else name
        if name in skins:
            return name
        raise SpineFormatError(f'找不到 skin：{name}')

    _resolve_sources(attachments, att_index, skin_key)
    events = _dict_of(root.get('events'), '"events"')
    animations = [_json_animation(str(name), amap, backend, bone_index, slot_index, cons_index, set(skins),
                                  att_index, events, len(slots))
                  for name, amap in _dict_of(root.get('animations'), '"animations"').items()]
    return SpineData(backend, version, fps, images, audio, bones, slots, constraints, skins,
                     attachments, animations, att_index, event_names=[str(name) for name in events])



def _attachment_token(frame):
    if 'name' not in frame:
        return MISSING
    value = frame['name']
    if value is not None and not isinstance(value, str):
        raise SpineFormatError(f'attachment 帧的 "name" 应为字符串或 null：{value!r}')
    return None if value is None else str(value)


def _color_value(frame):
    return _hex_color(frame.get('color'), 4, 'color 帧的 "color"')


def _two_color_value(frame):
    return (_hex_color(frame.get('light'), 4, 'twoColor 帧的 "light"')
            + _hex_color(frame.get('dark'), 3, 'twoColor 帧的 "dark"'))


def _ik_value(frame):
    return (_num(frame, 'mix', 1.0), _num(frame, 'softness', 0.0), 1 if _bool(frame, 'bendPositive', True) else -1,
            _bool(frame, 'compress', False), _bool(frame, 'stretch', False))


def _transform_value(frame):
    return (_num(frame, 'rotateMix', 1.0), _num(frame, 'translateMix', 1.0),
            _num(frame, 'scaleMix', 1.0), _num(frame, 'shearMix', 1.0))


_JSON_BONE_READERS = {
    'rotate': lambda f: (_num(f, 'angle', 0.0),),
    'translate': lambda f: (_num(f, 'x', 0.0), _num(f, 'y', 0.0)),
    'scale': lambda f: (_num(f, 'x', 1.0), _num(f, 'y', 1.0)),
    'shear': lambda f: (_num(f, 'x', 0.0), _num(f, 'y', 0.0)),
}
_JSON_PATH_TIMELINES = {
    'position': ('pathPosition', lambda f: (_num(f, 'position', 0.0),)),
    'spacing': ('pathSpacing', lambda f: (_num(f, 'spacing', 0.0),)),
    'mix': ('pathMix', lambda f: (_num(f, 'rotateMix', 1.0), _num(f, 'translateMix', 1.0))),
}


def _json_deform_reader(length):
    def read(frame):
        row = np.zeros(length)
        if 'vertices' in frame:
            if frame['vertices'] is None:
                raise SpineFormatError('deform 帧的 "vertices" 不能为 null')
            vertices = _number_list(frame['vertices'], 'deform 帧的 "vertices"')
            offset = frame.get('offset')
            offset = 0 if offset is None else _int_value(offset, 'deform 帧的 "offset"')
            if offset < 0 or offset + len(vertices) > length:
                raise SpineFormatError('deform 帧的偏移超出顶点数组范围')
            if vertices:
                row[offset:offset + len(vertices)] = vertices
        return row
    return read


def _json_channel(channels, backend, kind, target, frames, read_value, curves=True, width=None):
    """把一个 JSON 帧数组整理为 Channel；空数组不生成通道（原样保留）。"""
    frames = _list_of(frames, f'{kind} 时间轴')
    n = len(frames)
    if n == 0:
        return
    times = np.empty(n, dtype=np.float64)
    rows, curve_list = [], []
    last = n - 1
    for i, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise SpineFormatError(f'{kind} 时间轴的帧应为对象')
        times[i] = _num(frame, 'time', 0.0)
        rows.append(read_value(frame))
        curve_list.append(_json_curve(frame) if curves and i < last else None)
    values, steps = _make_values(kind, rows, n, width)
    channels.append(Channel(kind, target, times, values, curve_list, steps, backend, frames))


def _json_animation(name, amap, backend, bone_index, slot_index, cons_index, skin_set, att_index, events,
                    slot_count):
    """readAnimation：通道顺序固定为 slots → bones → ik → transform → path → deform → drawOrder → events。"""
    amap = _dict_of(amap, f'动画 {name!r} ')
    channels = []

    def add(kind, target, frames, read_value, curves=True, width=None):
        _json_channel(channels, backend, kind, target, frames, read_value, curves, width)

    for slot_name, timelines in _dict_of(amap.get('slots'), '动画的 "slots"').items():
        slot = _lookup(slot_index, slot_name, '插槽')
        for tname, frames in _dict_of(timelines, '插槽时间轴').items():
            if tname == 'attachment':
                add('attachment', slot, frames, _attachment_token, curves=False)
            elif tname == 'color':
                add('color', slot, frames, _color_value)
            elif tname == 'twoColor':
                add('twoColor', slot, frames, _two_color_value)
            else:
                raise SpineFormatError(f'插槽 {slot_name!r} 下有未知的时间轴：{tname!r}')
    for bone_name, timelines in _dict_of(amap.get('bones'), '动画的 "bones"').items():
        bone = _lookup(bone_index, bone_name, '骨骼')
        for tname, frames in _dict_of(timelines, '骨骼时间轴').items():
            if tname not in _JSON_BONE_READERS:
                raise SpineFormatError(f'骨骼 {bone_name!r} 下有未知的时间轴：{tname!r}')
            add(tname, bone, frames, _JSON_BONE_READERS[tname])
    for cname, frames in _dict_of(amap.get('ik'), '动画的 "ik"').items():
        add('ik', _lookup(cons_index['ik'], cname, 'IK 约束'), frames, _ik_value)
    for cname, frames in _dict_of(amap.get('transform'), '动画的 "transform"').items():
        add('transform', _lookup(cons_index['transform'], cname, '变换约束'), frames, _transform_value)
    for cname, timelines in _dict_of(amap.get('path'), '动画的 "path"').items():
        target = _lookup(cons_index['path'], cname, '路径约束')
        for tname, frames in _dict_of(timelines, '路径约束时间轴').items():
            if tname in _JSON_PATH_TIMELINES:          # 未知名字 3.8 运行时直接忽略，这里同样原样保留
                kind, reader = _JSON_PATH_TIMELINES[tname]
                add(kind, target, frames, reader)
    for skin_name, slot_map in _dict_of(amap.get('deform'), '动画的 "deform"').items():
        if skin_name not in skin_set:
            raise SpineFormatError(f'找不到 skin：{skin_name!r}')
        for slot_name, entries in _dict_of(slot_map, 'deform 插槽表').items():
            slot = _lookup(slot_index, slot_name, '插槽')
            for key, frames in _dict_of(entries, 'deform 附件表').items():
                att = att_index.get((skin_name, slot, key))
                if att is None or att.type not in VERTEX_TYPES:
                    raise SpineFormatError(f'deform 时间轴引用的附件不存在或不是顶点类附件：{key!r}')
                length = att.geometry.deform_length
                add('deform', (str(skin_name), slot, str(key)), frames, _json_deform_reader(length), width=length)

    def draw_order_token(frame):
        if 'offsets' not in frame:
            return MISSING
        offsets = frame['offsets']
        if offsets is not None:
            offsets = _list_of(offsets, 'drawOrder 帧的 "offsets"')
            if len(offsets) > slot_count:
                raise SpineFormatError('drawOrder 帧的偏移数量超过插槽数量')
            for entry in offsets:
                if not isinstance(entry, dict):
                    raise SpineFormatError('drawOrder 偏移项应为对象')
                _lookup(slot_index, entry.get('slot'), '插槽')
                _int_value(entry.get('offset'), 'drawOrder 偏移')
        return _freeze(offsets)

    def event_token(frame):
        _lookup(events, frame.get('name'), '事件')
        return _freeze({key: value for key, value in frame.items() if key != 'time'})

    draw = amap['drawOrder'] if 'drawOrder' in amap else amap.get('draworder')
    if draw is not None:
        add('drawOrder', None, draw, draw_order_token, curves=False)
    if amap.get('events') is not None:
        add('event', None, amap['events'], event_token, curves=False)
    return Animation(name, channels)


# ---------------------------------------------------------------------------
# JSON 写回
# ---------------------------------------------------------------------------
_CURVE_KEYS = ('curve', 'c2', 'c3', 'c4')


def _with_curve(frame, curve):
    """返回写入新曲线后的帧 dict（浅拷贝；新曲线键追加在末尾，省略默认值 c2=0、c3=1、c4=1）。"""
    out = {key: value for key, value in frame.items() if key not in _CURVE_KEYS}
    if curve[0] == CURVE_STEPPED:
        out['curve'] = 'stepped'
    elif curve[0] == CURVE_BEZIER:
        cx1, cy1, cx2, cy2 = curve[1:]
        out['curve'] = cx1
        if cy1 != 0:
            out['c2'] = cy1
        if cx2 != 1:
            out['c3'] = cx2
        if cy2 != 1:
            out['c4'] = cy2
    return out


def _scalar_text(value):
    """标量的 JSON 写法：读入时保留了原文的直接使用原文。"""
    text = getattr(value, 'text', None)
    if text is not None:
        return text
    if value is None:
        return 'null'
    if value is True:
        return 'true'
    if value is False:
        return 'false'
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('JSON 不能写入非有限数值')
        text = repr(number)
        return format(Decimal(text), 'f') if 'e' in text else text
    raise TypeError(f'无法写入 JSON 的值：{value!r}')


def _dump_compact(node, out):
    """压缩写法：分隔符为 ',' 与 ':'，没有空白。"""
    if isinstance(node, dict):
        out.append('{')
        sep = ''
        for key, value in node.items():
            out.append(sep + _scalar_text(key) + ':')
            _dump_compact(value, out)
            sep = ','
        out.append('}')
    elif isinstance(node, list):
        out.append('[')
        sep = ''
        for value in node:
            out.append(sep)
            _dump_compact(value, out)
            sep = ','
        out.append(']')
    else:
        out.append(_scalar_text(node))


def _is_flat(values):
    return not any(isinstance(value, (dict, list)) for value in values)


def _dump_pretty(node, depth, out, newline):
    """Spine 3.8 编辑器的美化写法。

    深度为 depth 的容器（根为 0）子项缩进 depth 个 tab，闭括号缩进 max(depth-1, 0) 个 tab；
    空容器写 {} / []；只含标量的数组写单行；只含标量且不超过 6 项的对象写单行；其余展开。
    """
    if isinstance(node, dict):
        if not node:
            out.append('{}')
            return
        if len(node) <= 6 and _is_flat(node.values()):
            out.append('{ ' + ', '.join(_scalar_text(k) + ': ' + _scalar_text(v) for k, v in node.items()) + ' }')
            return
        indent, sep = '\t' * depth, ''
        out.append('{' + newline)
        for key, value in node.items():
            out.append(sep + indent + _scalar_text(key) + ': ')
            _dump_pretty(value, depth + 1, out, newline)
            sep = ',' + newline
        out.append(newline + '\t' * max(depth - 1, 0) + '}')
    elif isinstance(node, list):
        if not node:
            out.append('[]')
            return
        if _is_flat(node):
            out.append('[ ' + ', '.join(_scalar_text(v) for v in node) + ' ]')
            return
        indent, sep = '\t' * depth, ''
        out.append('[' + newline)
        for value in node:
            out.append(sep + indent)
            _dump_pretty(value, depth + 1, out, newline)
            sep = ',' + newline
        out.append(newline + '\t' * max(depth - 1, 0) + ']')
    else:
        out.append(_scalar_text(node))


_JSON_SPACE = ' \t\r\n'


class _JsonBackend:
    """JSON 文件的写回：保留 BOM、首尾空白、换行风格；原文换行不超过 2 个时按压缩写法输出。"""
    format = 'json'

    def __init__(self, raw, text, root, bom):
        self.raw, self.root, self.bom = raw, root, bom
        self.dirty = False
        self.lead = text[:len(text) - len(text.lstrip(_JSON_SPACE))]
        self.trail = text[len(text.rstrip(_JSON_SPACE)):] if text.strip(_JSON_SPACE) else ''
        self.newline = '\r\n' if '\r\n' in text else '\n'
        self.pretty = text.count('\n') > 2

    def encode(self):
        return self._dump() if self.dirty else self.raw

    def _dump(self):
        out = []
        if self.pretty:
            _dump_pretty(self.root, 0, out, self.newline)
        else:
            _dump_compact(self.root, out)
        text = self.lead + ''.join(out) + self.trail
        return (b'\xef\xbb\xbf' if self.bom else b'') + text.encode('utf-8')

    def set_paths(self, images, audio):
        skeleton = self.root['skeleton']
        changed = False
        for key, value in (('images', images), ('audio', audio)):
            if value is UNCHANGED:
                continue
            if value is None:
                if key in skeleton:
                    del skeleton[key]
                    changed = True
            elif not isinstance(value, str):
                raise TypeError(f'{key} 应为字符串、None 或 UNCHANGED')
            elif key not in skeleton or skeleton[key] != value:
                skeleton[key] = str(value)
                changed = True
        if changed:
            self.dirty = True
        return changed

    def _commit(self, channel, indices, curves):
        """曲线不变的帧保留原 dict；改了曲线的帧浅拷贝后重写曲线键；最后一帧保持原样。"""
        frames, old = channel._handle, channel.curves
        last = len(indices) - 1
        new = []
        for j, i in enumerate(indices):
            frame = frames[i]
            if j < last and curves[j] is not None and curves[j] != old[i]:
                frame = _with_curve(frame, curves[j])
            new.append(frame)
        frames[:] = new
        self.dirty = True
        return curves



# ---------------------------------------------------------------------------
# 公共入口
# ---------------------------------------------------------------------------
class SpineData:
    """一份 Spine 3.8 导出数据（二进制或 JSON）。

    - format：'binary' / 'json'；version：完整版本号字符串；fps：float（二进制未导出 nonessential 数据、
      JSON 没有 fps 字段时为 None）；images_path / audio_path：skeleton 段的图片 / 音频目录（没有时为 None）。
    - bones / slots / constraints：见对应 dataclass；constraints 按 ik → transform → path 排列。
    - skins：skin 名字列表（二进制的 skin 下标即这里的下标，有 default skin 时它排第 0）。
    - attachments：全部 skin 的全部附件条目；animations：:class:`Animation` 列表。
    - event_names：事件名列表，按文件中的定义顺序排列（二进制 event 帧字节开头的事件下标即这里的下标）。
    - skin_members：非 default skin 的成员 {skin 名: (骨骼名元组, (约束种类, 约束名) 元组)}，按文件顺序；
      event_values：与 event_names 一一对应的事件默认值 (int, float, string, audio[, volume, balance])。
      这两项与各 dataclass 的 extra 一样只在读取二进制时填写，供精简工程复核时比对；读取 JSON 时为空。
    """

    def __init__(self, backend, version, fps, images_path, audio_path, bones, slots, constraints, skins,
                 attachments, animations, att_index, event_names=None, skin_members=None, event_values=None):
        self._backend = backend
        self.format = backend.format
        self.version = version
        self.fps = fps
        self.images_path = images_path
        self.audio_path = audio_path
        self.bones = bones
        self.slots = slots
        self.constraints = constraints
        self.skins = skins
        self.attachments = attachments
        self.animations = animations
        self._att_index = att_index
        self.event_names = list(event_names or ())
        self.skin_members = dict(skin_members or {})
        self.event_values = list(event_values or ())

    def __repr__(self):
        return (f'<SpineData {self.format} {self.version} bones={len(self.bones)} slots={len(self.slots)} '
                f'animations={len(self.animations)} keys={self.key_count()}>')

    def key_count(self):
        """全部动画、全部通道的帧数之和（含 drawOrder 与 event）。"""
        return sum(len(channel.times) for anim in self.animations for channel in anim.channels)

    def deform_geometry(self, channel):
        """返回 deform 通道（或其 target 三元组）对应的 :class:`DeformGeometry`。"""
        target = channel.target if isinstance(channel, Channel) else channel
        att = self._att_index.get(target) if isinstance(target, tuple) and len(target) == 3 else None
        if att is None or att.geometry is None:
            raise ValueError(f'不是有效的 deform 时间轴：{target!r}')
        geo = att.geometry
        return DeformGeometry(att, att.source, att.slot, self.slots[att.slot].bone, geo.vertex_count,
                              geo.deform_length, geo.weighted, geo.points, geo.inf_vertex, geo.inf_bone,
                              geo.inf_xy, geo.inf_w)

    def bone_point_sets(self):
        """每根骨骼的代表点（骨骼本地坐标，去重后的 np.float64 (k, 2)），按骨骼下标排列。

        包括：骨骼原点；length > 0 时的骨骼尖端 (length, 0)；region 全尺寸四角与 point 坐标（归到插槽所在骨骼）；
        无权重顶点类附件的顶点（归到插槽所在骨骼）；带权重顶点的每个影响坐标（归到对应骨骼）。
        覆盖所有 skin；linkedmesh 与父网格共用顶点，不重复计入。
        """
        groups = [[(0.0, 0.0)] + ([(bone.length, 0.0)] if bone.length > 0 else []) for bone in self.bones]
        for att in self.attachments:
            bone = self.slots[att.slot].bone
            if att.type == 'region':
                half_w, half_h = att.width / 2 * att.scale_x, att.height / 2 * att.scale_y
                angle = math.radians(att.rotation)
                cos, sin = math.cos(angle), math.sin(angle)
                for px, py in ((-half_w, -half_h), (half_w, -half_h), (half_w, half_h), (-half_w, half_h)):
                    groups[bone].append((px * cos - py * sin + att.x, px * sin + py * cos + att.y))
            elif att.type == 'point':
                groups[bone].append((att.x, att.y))
            elif att.type != 'linkedmesh' and att.geometry is not None:
                geo = att.geometry
                if geo.weighted:
                    for index, point in zip(geo.inf_bone.tolist(), geo.inf_xy.tolist()):
                        groups[index].append(tuple(point))
                else:
                    groups[bone].extend(tuple(point) for point in geo.points.tolist())
        return [np.unique(np.asarray(points, dtype=np.float64).reshape(-1, 2), axis=0) for points in groups]

    def set_json_paths(self, images=UNCHANGED, audio=UNCHANGED):
        """修改 JSON skeleton 段的 images / audio：str 为改值（已有键原位替换，否则追加到末尾），
        None 为删除该键，UNCHANGED 为不动。有改动时返回 True；二进制文件不做任何事，返回 False。"""
        if not self._backend.set_paths(images, audio):
            return False
        if images is not UNCHANGED:
            self.images_path = images
        if audio is not UNCHANGED:
            self.audio_path = audio
        return True

    def encode(self):
        """返回当前内容对应的完整文件字节；没有改动时与原文件逐字节一致。"""
        return self._backend.encode()


_SNIFF_SIZE = 65536
_JSON_START_RE = re.compile(rb'(?:\xef\xbb\xbf)?[ \t\r\n]*\{')
_SKELETON_KEY_RE = re.compile(r'"skeleton"\s*:\s*')
_LOAD_ERRORS = (ValueError, TypeError, KeyError, IndexError, AttributeError, struct.error, RecursionError)


def _sniff_json_version(head, path):
    """从文件头部读出 skeleton.spine；头部不够时读取整个文件。"""
    text = head.decode('utf-8-sig', 'replace')
    match = _SKELETON_KEY_RE.search(text)
    if match:
        try:
            skeleton = json.JSONDecoder(strict=False).raw_decode(text, match.end())[0]
        except ValueError:
            skeleton = None
        if isinstance(skeleton, dict):
            version = skeleton.get('spine')
            return version if isinstance(version, str) else None
    with open(path, 'rb') as fh:
        raw = fh.read()
    try:
        root = json.loads(raw.decode('utf-8-sig'), strict=False)
    except (ValueError, RecursionError):
        raise SpineFormatError('无法识别的 Spine 文件') from None
    return _json_root_version(root)


def sniff_spine_data(path):
    """快速判断文件类型与版本，返回 ('binary' | 'json', 版本号)。

    非 3.8 版本抛 SpineVersionError；不是 Spine 导出数据时抛 SpineFormatError('无法识别的 Spine 文件')。
    """
    with open(path, 'rb') as fh:
        head = fh.read(_SNIFF_SIZE)
    if _JSON_START_RE.match(head):
        return 'json', _check_version(_sniff_json_version(head, path))
    version, _ = _binary_header(head)
    return 'binary', _check_version(version)


def _load_bytes(raw):
    """从内存中的文件内容读取（load_spine_data 的实现，测试也直接使用）。"""
    raw = bytes(raw)
    try:
        if _JSON_START_RE.match(raw):
            return _load_json(raw)
        return _load_binary(raw)
    except SpineFormatError:
        raise
    except _LOAD_ERRORS as exc:
        raise SpineFormatError(f'文件内容不完整或格式不正确：{exc}') from exc


def load_spine_data(path):
    """读取 Spine 3.8 导出文件（.skel / .skel.bytes / .json），返回 :class:`SpineData`。

    非 3.8 版本抛 SpineVersionError；内容无法识别或不符合 3.8 读取规则时抛 SpineFormatError；
    文件读取失败时照常抛 OSError。
    """
    with open(path, 'rb') as fh:
        raw = fh.read()
    return _load_bytes(raw)


def fill_empty_binary_paths(raw, value='./'):
    """二进制数据头部的图片 / 音频目录为空串时改成 value，返回 (新内容, 改动的字段名元组)。

    供精简工程在交给 Spine 导入前调用：Spine 3.8 导入二进制数据时，会把空的图片 / 音频目录填成
    数据所在文件夹的绝对路径（精简工程里是临时目录，处理完就删了），值为 null 时导入直接报错；
    “./”导入后原样保存，和空值一样按工程所在文件夹解析。
    JSON 数据、没有 nonessential 数据或两个字段都不是空串时原样返回；头部认不出时抛 SpineFormatError。
    """
    data = bytes(raw)
    if _JSON_START_RE.match(data):
        return data, ()
    version, pos = _binary_header(data)
    _check_version(version)
    r = _Reader(data, pos)
    r.floats(4)
    if not r.boolean():
        return data, ()
    r.float32()
    start, pieces, changed = r.pos, [], []
    for name in ('images', 'audio'):
        begin = r.pos
        text = r.string()
        if text == '':
            encoded = value.encode('utf-8')
            pieces.append(_varint_bytes(len(encoded) + 1) + encoded)
            changed.append(name)
        else:
            pieces.append(data[begin:r.pos])
    if not changed:
        return data, ()
    return data[:start] + b''.join(pieces) + data[r.pos:], tuple(changed)
