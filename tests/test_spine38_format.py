# -*- coding: utf-8 -*-
"""spine38_format 的单元测试（unittest）。

运行：在 pixpin_clone 目录下执行 ``python -m unittest tests.test_spine38_format -v``。

覆盖范围：
- 真实样例（pet_lottery.skel.bytes / pet_lottery.json，文件不存在时跳过）：逐字节往返、全帧 commit、
  读取耗时、隔帧删除后重读；
- 内嵌的「功能边界」导出（JSON 美化格式 + 二进制）与 simple.skel：结构、曲线写法、set_json_paths、
  drawOrder / event token、两种格式的一致性（含二进制的其余 setup 数据与 JSON 写法对照）；
- 版本与文件类型识别（3.7 / 4.x 头部、缺少版本号、非 Spine 文件、sniff）；
- 合成的顶点类附件与损坏数据：boundingbox / clipping / 带权重 path、skin 的骨骼与约束列表、
  帧数超过 127 的长时间轴（删帧后按新帧数重写变长整数）、二进制单个字段损坏、JSON 结构与附件字段错误；
- 合成的最小 JSON / 二进制：约束时间轴、deform 稠密化、linkedmesh、带权重 mesh、
  二进制的其余 setup 数据（extra、skin 成员、事件默认值）、各类格式错误与 commit 参数校验。
"""
import base64
import collections
import json
import pickle
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import spine38_format as S  # noqa: E402

_SAMPLE_DIR = Path(r'C:\Users\hechun\Desktop\Spine项目\155-宠物抽奖\果实落满篮子_v10_提速范围出生版')
_SAMPLE_BIN = _SAMPLE_DIR / '导出' / 'pet_lottery.skel.bytes'
_SAMPLE_JSON = _SAMPLE_DIR / 'pet_lottery.json'

#: 隔帧删除时轮流使用的曲线（含 1e-7 这种 repr 会写成科学计数法的值）
_CURVE_CYCLE = (S.LINEAR, S.STEPPED, (S.CURVE_BEZIER, 0.25, 0.1, 0.75, 0.9),
                (S.CURVE_BEZIER, 1e-7, 0.0, 1.0, 1.0))


def _boundary_json():
    """功能边界.json：Spine 3.8.84 编辑器导出的美化格式（LF 换行、没有结尾换行）。"""
    return base64.b64decode(_BOUNDARY_JSON_B64)


def _boundary_skel():
    """功能边界.skel：同一骨架的 3.8.84 二进制导出（含 nonessential 数据）。"""
    return base64.b64decode(_BOUNDARY_SKEL_B64)


def _simple_skel():
    """simple.skel：只有两根骨骼、没有插槽和 skin 的 3.8.84 二进制导出。"""
    return base64.b64decode(_SIMPLE_SKEL_B64)


def _f32(*values):
    """按 float32 往返后的数值元组。"""
    fmt = f'>{len(values)}f'
    return struct.unpack(fmt, struct.pack(fmt, *values))


def _string_bytes(text):
    """3.8 二进制的字符串写法：长度前缀（字节数 + 1）+ UTF-8。"""
    data = text.encode('utf-8')
    assert len(data) + 1 < 0x80
    return bytes((len(data) + 1,)) + data


def _find(data, anim_name, kind, target):
    """按动画名、通道类型与 target 找到通道。"""
    for anim in data.animations:
        if anim.name != anim_name:
            continue
        for channel in anim.channels:
            if channel.kind == kind and channel.target == target:
                return channel
    raise AssertionError(f'找不到通道：{anim_name} {kind} {target!r}')


def _full_keep(channel):
    """全部帧保留、曲线不变的 kept。"""
    return [(i, channel.curves[i]) for i in range(len(channel))]


def _thin_keep(channel, offset):
    """隔帧保留（首尾帧必留），曲线从 _CURVE_CYCLE 中轮流选取；token 通道的曲线传 None。"""
    n = len(channel)
    indices = list(range(0, n, 2))
    if indices[-1] != n - 1:
        indices.append(n - 1)
    if not channel.has_curves:
        return [(i, None) for i in indices]
    return [(i, _CURVE_CYCLE[(k + offset) % len(_CURVE_CYCLE)]) for k, i in enumerate(indices)]


class _DataAssertions:
    """各测试类共用的比较与往返检查。"""

    def assertSameAnimations(self, a, b):
        """两份 SpineData 的全部通道（类型、target、时间、数值、曲线、steps）完全一致。"""
        self.assertEqual([anim.name for anim in a.animations], [anim.name for anim in b.animations])
        for anim_a, anim_b in zip(a.animations, b.animations):
            self.assertEqual(len(anim_a.channels), len(anim_b.channels), anim_a.name)
            for ca, cb in zip(anim_a.channels, anim_b.channels):
                label = f'{anim_a.name} {ca!r}'
                self.assertEqual((ca.kind, ca.target), (cb.kind, cb.target), label)
                np.testing.assert_array_equal(ca.times, cb.times, err_msg=label)
                if isinstance(ca.values, np.ndarray):
                    np.testing.assert_array_equal(ca.values, cb.values, err_msg=label)
                else:
                    self.assertEqual(ca.values, cb.values, label)
                self.assertEqual(ca.curves, cb.curves, label)
                self.assertEqual(ca.steps, cb.steps, label)

    def check_full_commit(self, data, raw):
        """全部帧保留、曲线不变地 commit：每条通道都返回 False，输出仍与原文件逐字节一致。"""
        for anim in data.animations:
            for channel in anim.channels:
                self.assertFalse(channel.commit(_full_keep(channel)), repr(channel))
        self.assertEqual(data.encode(), raw)

    def check_thin_and_reload(self, data):
        """隔帧删除并轮换曲线后编码再读回：与内存中的通道完全一致；读回后全帧 commit 不改变输出。"""
        expected = 0
        for a, anim in enumerate(data.animations):
            for c, channel in enumerate(anim.channels):
                kept = _thin_keep(channel, a + c)
                channel.commit(kept)
                self.assertEqual(len(channel), len(kept))
                expected += len(kept)
        out = data.encode()
        again = S._load_bytes(out)
        self.assertEqual(again.key_count(), expected)
        self.assertSameAnimations(data, again)
        for anim in again.animations:
            for channel in anim.channels:
                self.assertFalse(channel.commit(_full_keep(channel)), repr(channel))
        self.assertEqual(again.encode(), out)
        return again

    def check_prefixes_rejected(self, raw, step=7):
        """文件被截断（任意严格前缀）时只抛 SpineFormatError。"""
        for size in range(0, len(raw), step):
            with self.assertRaises(S.SpineFormatError, msg=f'前缀长度 {size}'):
                S._load_bytes(raw[:size])


# ---------------------------------------------------------------------------
# 真实样例（文件不存在时跳过）
# ---------------------------------------------------------------------------
class _SampleChecks(_DataAssertions):
    """样例测试的公共部分；子类给出 PATH / FORMAT / SIZE / KEYS / KINDS。
    样例是日常在用的 Spine 工程，重新导出后内容会变：往返与速度检查照常运行，
    写死的计数只在文件大小仍等于 SIZE（记录计数时那一版）时核对。"""
    PATH = FORMAT = SIZE = KEYS = KINDS = None

    @classmethod
    def setUpClass(cls):
        cls.raw = cls.PATH.read_bytes()

    def load(self):
        start = time.perf_counter()
        data = S._load_bytes(self.raw)
        return data, time.perf_counter() - start

    def test_load_roundtrip_and_speed(self):
        data, seconds = self.load()
        self.assertLess(seconds, 0.5)
        self.assertEqual(data.format, self.FORMAT)
        self.assertTrue(data.version.startswith('3.8.'), data.version)
        self.assertEqual(data.encode(), self.raw)
        for anim in data.animations:
            for channel in anim.channels:
                self.assertEqual(len(channel.curves), len(channel))
                self.assertIsNone(channel.curves[-1])

    def test_recorded_counts(self):
        if len(self.raw) != self.SIZE:
            self.skipTest(f'样例已重新导出（现 {len(self.raw)} 字节，记录计数时为 {self.SIZE} 字节），跳过写死的计数检查')
        data, _ = self.load()
        self.assertEqual((data.version, data.fps), ('3.8.84', 60.0))
        self.assertEqual((len(data.bones), len(data.slots), len(data.attachments)), (21, 21, 21))
        self.assertEqual(collections.Counter(att.type for att in data.attachments), {'region': 19, 'mesh': 2})
        self.assertEqual(data.skins, ['default'])
        self.assertEqual([anim.name for anim in data.animations], ['01_drop_fill', '02_full_idle'])
        self.assertEqual(data.key_count(), self.KEYS)
        kinds = collections.Counter()
        for anim in data.animations:
            for channel in anim.channels:
                kinds[channel.kind] += len(channel)
        self.assertEqual(kinds, self.KINDS)

    def test_full_commit_keeps_bytes(self):
        data, _ = self.load()
        self.check_full_commit(data, self.raw)

    def test_thin_and_reload(self):
        data, _ = self.load()
        self.check_thin_and_reload(data)

    def test_sniff_and_load_from_path(self):
        self.assertEqual(S.sniff_spine_data(self.PATH), (self.FORMAT, '3.8.84'))
        self.assertEqual(S.load_spine_data(self.PATH).encode(), self.raw)


@unittest.skipUnless(_SAMPLE_BIN.is_file(), f'缺少样例文件：{_SAMPLE_BIN}')
class SampleBinaryTest(_SampleChecks, unittest.TestCase):
    """pet_lottery.skel.bytes（v10，3.8.84 二进制，48 672 字节）。"""
    PATH = _SAMPLE_BIN
    FORMAT = 'binary'
    SIZE = 48672
    KEYS = 3797
    KINDS = {'rotate': 1734, 'translate': 1961, 'color': 66, 'attachment': 36}


@unittest.skipUnless(_SAMPLE_JSON.is_file(), f'缺少样例文件：{_SAMPLE_JSON}')
class SampleJsonTest(_SampleChecks, unittest.TestCase):
    """pet_lottery.json（v10，3.8.84 压缩单行 JSON，140 107 字节）。"""
    PATH = _SAMPLE_JSON
    FORMAT = 'json'
    SIZE = 140107
    KEYS = 3801
    KINDS = {'rotate': 1735, 'translate': 1963, 'color': 66, 'attachment': 37}

    def test_compact_dump_matches(self):
        data, _ = self.load()
        self.assertEqual(data._backend._dump(), self.raw)     # 压缩写法重新生成也逐字节一致


# ---------------------------------------------------------------------------
# 功能边界.json（美化格式）
# ---------------------------------------------------------------------------
_ROOT_TRANSLATE_BLOCK = (
    '"translate": [\n'
    '\t\t\t\t\t{ "curve": 0.333, "c2": 0.33, "c3": 0.667, "c4": 0.67 },\n'
    '\t\t\t\t\t{ "time": 1, "x": 80, "curve": 0.333, "c2": 0.33, "c3": 0.667, "c4": 0.67 },\n'
    '\t\t\t\t\t{ "time": 2, "x": -30, "curve": 0.333, "c2": 0.33, "c3": 0.667, "c4": 0.67 },\n'
    '\t\t\t\t\t{ "time": 4 }\n'
    '\t\t\t\t]')


class BoundaryJsonTest(_DataAssertions, unittest.TestCase):
    """功能边界.json：skins / events / drawOrder / stepped 与 bezier 曲线 / 带权重 mesh / 空帧 {}。"""

    def setUp(self):
        self.raw = _boundary_json()
        self.text = self.raw.decode('utf-8')
        self.data = S._load_bytes(self.raw)

    def test_roundtrip_and_pretty_dump(self):
        self.assertEqual(self.data.format, 'json')
        self.assertEqual(self.data.encode(), self.raw)
        self.assertEqual(self.data._backend._dump(), self.raw)     # 美化写法重新生成也逐字节一致
        self.assertEqual(self.text.count(_ROOT_TRANSLATE_BLOCK), 1)

    def test_structure(self):
        d = self.data
        self.assertEqual((d.version, d.fps, d.images_path), ('3.8.84', 60.0, '../image/'))
        self.assertTrue(d.audio_path.endswith('/editor-test-b2gT5G/audio'))
        self.assertEqual([(b.name, b.parent, b.x, b.length) for b in d.bones],
                         [('root', -1, 0.0, 0.0), ('tail', 0, 40.0, 50.0)])
        self.assertEqual(d.slots, [S.Slot('front', 1), S.Slot('mesh', 1), S.Slot('back', 0)])
        self.assertEqual(d.constraints, [])
        self.assertEqual(d.skins, ['default', '基础', '夏季'])
        self.assertEqual([(a.skin, a.slot, a.key, a.name, a.type) for a in d.attachments], [
            ('default', 2, 'banner', 'banner', 'region'),
            ('基础', 0, 'alternate', '基础/alternate', 'region'),
            ('基础', 0, 'card', '基础/card', 'region'),
            ('基础', 1, 'triangle', '基础/triangle', 'mesh'),
            ('夏季', 0, 'alternate', '夏季/alternate', 'region'),
            ('夏季', 0, 'card', '夏季/card', 'region'),
            ('夏季', 1, 'triangle', '夏季/triangle', 'mesh'),
        ])
        banner = d.attachments[0]
        self.assertEqual((banner.rotation, banner.width, banner.height), (15.0, 2.0, 1.0))
        self.assertEqual(d.attachments[1].x, 4.0)
        self.assertEqual([a.name for a in d.animations], ['empty', 'move'])
        self.assertEqual([a.duration for a in d.animations], [0.0, 4.0])
        self.assertEqual([(c.kind, c.target) for c in d.animations[1].channels], [
            ('attachment', 0), ('rotate', 1), ('translate', 1), ('scale', 1), ('shear', 1),
            ('translate', 0), ('drawOrder', None), ('event', None)])
        self.assertEqual(d.key_count(), 23)
        self.assertEqual(repr(d), '<SpineData json 3.8.84 bones=2 slots=3 animations=2 keys=23>')
        # 其余 setup 数据只在读取二进制时填写
        self.assertEqual({item.extra for item in d.bones + d.slots + d.attachments}, {()})
        self.assertEqual((d.skin_members, d.event_values), ({}, []))

    def test_channel_values(self):
        empty = self.data.animations[0].channels
        self.assertEqual(len(empty), 1)
        self.assertEqual(repr(empty[0]), '<Channel rotate target=0 frames=1>')
        self.assertEqual(empty[0].times.tolist(), [0.0])           # 空帧 {}：time 与 angle 都取默认值
        self.assertEqual(empty[0].values.tolist(), [[0.0]])
        self.assertEqual(empty[0].curves, [None])
        rotate = _find(self.data, 'move', 'rotate', 1)
        self.assertEqual(rotate.values.tolist(), [[0.0], [-0.87]])
        self.assertEqual(rotate.curves, [(S.CURVE_BEZIER, 0.05, 1.93, 0.26, 0.59), None])
        scale = _find(self.data, 'move', 'scale', 1)
        self.assertEqual(scale.values.tolist(), [[1.0, 1.0], [1.0, 1.0]])   # scale 缺省为 1
        self.assertEqual(scale.curves, [S.STEPPED, None])
        att = _find(self.data, 'move', 'attachment', 0)
        self.assertFalse(att.has_curves)
        self.assertIsNone(att.steps)
        self.assertEqual(att.times.tolist(), [0.0, 0.717, 1.217, 1.517])
        self.assertEqual(att.values, ['card', 'alternate', None, 'card'])
        self.assertEqual(att.curves, [None] * 4)
        translate = _find(self.data, 'move', 'translate', 0)
        self.assertTrue(translate.has_curves)
        self.assertEqual(translate.values.dtype, np.float64)
        self.assertEqual(translate.times.tolist(), [0.0, 1.0, 2.0, 4.0])
        self.assertEqual(translate.values.tolist(), [[0.0, 0.0], [80.0, 0.0], [-30.0, 0.0], [0.0, 0.0]])
        self.assertEqual(translate.curves, [(S.CURVE_BEZIER, 0.333, 0.33, 0.667, 0.67)] * 3 + [None])

    def test_draw_order_and_event_tokens(self):
        self.assertEqual(self.data.event_names, ['signal', 'unused'])    # 按定义顺序，含未使用的事件
        draw = _find(self.data, 'move', 'drawOrder', None)
        self.assertEqual(draw.times.tolist(), [0.233, 2.017])
        self.assertEqual(draw.values[0], ((('offset', 2), ('slot', 'front')),))
        self.assertIs(draw.values[1], S.MISSING)                   # 没有 "offsets" 的帧
        event = _find(self.data, 'move', 'event', None)
        self.assertEqual(event.times.tolist(), [0.0, 1.333, 1.333, 4.0])
        self.assertEqual(event.values[0], (('name', 'signal'),))
        self.assertEqual(event.values[1], (('float', 2.5), ('int', -3), ('name', 'signal'), ('string', '显式参数')))
        self.assertNotEqual(event.values[1], event.values[2])       # 同一时间的两个事件
        self.assertEqual(event.values[0], event.values[3])
        self.assertFalse(draw.commit([(0, 'x'), (1, 'y')]))         # token 通道忽略曲线参数
        self.assertTrue(event.commit([(0, None), (3, None)]))
        self.assertEqual(event.values, [(('name', 'signal'),)] * 2)
        out = self.data.encode().decode('utf-8')
        self.assertIn('\t\t"events": [\n\t\t\t{ "name": "signal" },\n\t\t\t{ "time": 4, "name": "signal" }\n\t\t]\n',
                      out)
        again = S._load_bytes(out.encode('utf-8'))
        self.assertEqual(_find(again, 'move', 'event', None).times.tolist(), [0.0, 4.0])
        self.assertSameAnimations(self.data, again)

    def test_commit_writes_curves_in_editor_style(self):
        translate = _find(self.data, 'move', 'translate', 0)
        kept = [(0, S.LINEAR), (1, S.STEPPED), (2, (S.CURVE_BEZIER, 1e-7, 0.5, 0.75, 1.0)), (3, None)]
        self.assertTrue(translate.commit(kept))
        self.assertEqual(translate.curves, [S.LINEAR, S.STEPPED, (S.CURVE_BEZIER, 1e-7, 0.5, 0.75, 1.0), None])
        expected = ('"translate": [\n'
                    '\t\t\t\t\t{},\n'                                              # linear：去掉全部曲线键
                    '\t\t\t\t\t{ "time": 1, "x": 80, "curve": "stepped" },\n'      # 新曲线键追加在末尾
                    '\t\t\t\t\t{ "time": 2, "x": -30, "curve": 0.0000001, "c2": 0.5, "c3": 0.75 },\n'
                    '\t\t\t\t\t{ "time": 4 }\n'
                    '\t\t\t\t]')
        out = self.data.encode().decode('utf-8')
        self.assertEqual(out.count(expected), 1)
        self.assertEqual(out.replace(expected, _ROOT_TRANSLATE_BLOCK), self.text)   # 其余部分一个字节都不变
        again = S._load_bytes(out.encode('utf-8'))
        self.assertSameAnimations(self.data, again)

    def test_commit_drops_frames(self):
        translate = _find(self.data, 'move', 'translate', 0)
        self.assertTrue(translate.commit([(0, (S.CURVE_BEZIER, 0.25, 0.0, 1.0, 1.0)), (3, None)]))
        self.assertEqual(translate.times.tolist(), [0.0, 4.0])
        self.assertEqual(translate.values.tolist(), [[0.0, 0.0], [0.0, 0.0]])
        out = self.data.encode().decode('utf-8')
        self.assertIn('"translate": [\n\t\t\t\t\t{ "curve": 0.25 },\n\t\t\t\t\t{ "time": 4 }\n\t\t\t\t]', out)
        rotate = _find(self.data, 'move', 'rotate', 1)
        self.assertFalse(rotate.commit([(0, (S.CURVE_BEZIER, 0.05, 1.93, 0.26, 0.59)), (1, None)]))
        self.assertSameAnimations(self.data, S._load_bytes(out.encode('utf-8')))

    def test_full_commit_and_thin_reload(self):
        self.check_full_commit(self.data, self.raw)
        self.check_thin_and_reload(self.data)

    def test_set_json_paths(self):
        d = self.data
        self.assertFalse(d.set_json_paths())
        self.assertFalse(d.set_json_paths(images='../image/'))     # 与原值相同
        self.assertEqual(d.encode(), self.raw)
        self.assertTrue(d.set_json_paths(images='./images/', audio=None))
        self.assertEqual((d.images_path, d.audio_path), ('./images/', None))
        out = d.encode().decode('utf-8')
        self.assertTrue(out.startswith('{\n"skeleton": { "hash": "DZyPelaLzHf2VV9FdFDkZDNg710", "spine": "3.8.84", '
                                       '"fps": 60, "images": "./images/" },\n"bones": [\n'))
        self.assertEqual(out[out.index('\n"bones"'):], self.text[self.text.index('\n"bones"'):])
        self.assertFalse(d.set_json_paths(audio=None))              # 已经没有 audio
        self.assertTrue(d.set_json_paths(audio='sfx/'))             # 新键追加在 skeleton 末尾
        self.assertIn('"images": "./images/", "audio": "sfx/" },', d.encode().decode('utf-8'))
        again = S._load_bytes(d.encode())
        self.assertEqual((again.images_path, again.audio_path), ('./images/', 'sfx/'))
        with self.assertRaises(TypeError):
            d.set_json_paths(images=5)

    def test_crlf_bom_and_trailing_newline(self):
        raw = b'\xef\xbb\xbf' + self.raw.replace(b'\n', b'\r\n') + b'\r\n'
        data = S._load_bytes(raw)
        self.assertEqual(data.encode(), raw)
        self.assertEqual(data._backend._dump(), raw)
        translate = _find(data, 'move', 'translate', 0)
        self.assertTrue(translate.commit([(0, S.STEPPED), (3, None)]))
        out = data.encode()
        self.assertTrue(out.startswith(b'\xef\xbb\xbf{\r\n"skeleton": {'))
        self.assertTrue(out.endswith(b'\t\t]\r\n\t}\r\n}\r\n}\r\n'))     # 编辑器写法：animations 的闭括号不缩进
        self.assertEqual(out.count(b'\n'), out.count(b'\r\n'))
        self.assertEqual(_find(S._load_bytes(out), 'move', 'translate', 0).curves, [S.STEPPED, None])

    def test_deform_geometry_and_point_sets(self):
        d = self.data
        geo = d.deform_geometry(('基础', 1, 'triangle'))            # 没有 deform 时间轴时也可以按 target 查询
        self.assertEqual((geo.slot, geo.bone, geo.vertex_count, geo.deform_length, geo.weighted), (1, 1, 3, 6, True))
        self.assertEqual(geo.attachment.name, '基础/triangle')
        self.assertIs(geo.source, geo.attachment)
        self.assertEqual(geo.inf_bone.tolist(), [1, 1, 1])
        self.assertEqual(geo.inf_xy.tolist(), [[0, 0], [20, 0], [0, 20]])
        self.assertEqual(geo.inf_w.tolist(), [1, 1, 1])
        for bad in (('基础', 0, 'card'), (1, 1, 'triangle'), ('基础', 1, 'nope'), None):
            with self.assertRaises(ValueError):
                d.deform_geometry(bad)
        sets = d.bone_point_sets()
        self.assertEqual([pts.shape for pts in sets], [(5, 2), (16, 2)])
        self.assertTrue(all(pts.dtype == np.float64 for pts in sets))
        corner = np.array([0.8365163037378079, 0.7417819582470548])     # banner 右上角：(1, 0.5) 旋转 15°
        self.assertTrue(np.isclose(sets[0], corner).all(axis=1).any())
        tail = set(map(tuple, sets[1].tolist()))
        self.assertTrue({(0.0, 0.0), (50.0, 0.0), (20.0, 0.0), (0.0, 20.0)} <= tail)

    def test_pretty_empty_array_kept(self):
        text = self.text.replace(_ROOT_TRANSLATE_BLOCK, '"shear": [],\n\t\t\t\t' + _ROOT_TRANSLATE_BLOCK)
        raw = text.encode('utf-8')
        data = S._load_bytes(raw)
        self.assertEqual(data.key_count(), 23)                       # 空帧数组不生成通道
        self.assertEqual(data._backend._dump(), raw)                 # 美化写法中空数组写作 []
        translate = _find(data, 'move', 'translate', 0)
        self.assertTrue(translate.commit([(0, S.STEPPED), (3, None)]))
        new_block = '"translate": [\n\t\t\t\t\t{ "curve": "stepped" },\n\t\t\t\t\t{ "time": 4 }\n\t\t\t\t]'
        out = data.encode().decode('utf-8')
        self.assertEqual(out, text.replace(_ROOT_TRANSLATE_BLOCK, new_block))   # 整篇重新生成后空数组仍原样保留
        self.assertIn('\t\t\t\t"shear": [],\n\t\t\t\t"translate": [\n', out)


# ---------------------------------------------------------------------------
# 功能边界.skel 与 simple.skel（二进制）
# ---------------------------------------------------------------------------
class BoundaryBinaryTest(_DataAssertions, unittest.TestCase):
    """功能边界.skel：与 JSON 导出读出的数据一致；token 为原始字节；commit 只改动对应的时间轴块。"""

    def setUp(self):
        self.raw = _boundary_skel()
        self.data = S._load_bytes(self.raw)

    def test_roundtrip_and_structure(self):
        d = self.data
        self.assertEqual(d.encode(), self.raw)
        self.assertEqual((d.format, d.version, d.fps, d.images_path), ('binary', '3.8.84', 60.0, '../image/'))
        self.assertTrue(d.audio_path.endswith('/editor-test-b2gT5G/audio'))
        self.assertEqual(d.skins, ['default', '基础', '夏季'])
        self.assertEqual(d.constraints, [])
        self.assertEqual([(a.skin, a.slot, a.key, a.name, a.type) for a in d.attachments], [
            (0, 2, 'banner', 'banner', 'region'),                  # 二进制的 skin 键是 skins 的下标
            (1, 0, 'alternate', '基础/alternate', 'region'),
            (1, 0, 'card', '基础/card', 'region'),
            (1, 1, 'triangle', '基础/triangle', 'mesh'),
            (2, 0, 'alternate', '夏季/alternate', 'region'),
            (2, 0, 'card', '夏季/card', 'region'),
            (2, 1, 'triangle', '夏季/triangle', 'mesh'),
        ])
        self.assertEqual(d.key_count(), 23)
        self.assertEqual(repr(d), '<SpineData binary 3.8.84 bones=2 slots=3 animations=2 keys=23>')
        rotate = _find(d, 'move', 'rotate', 1)
        self.assertEqual(rotate.curves[0], (S.CURVE_BEZIER,) + _f32(0.05, 1.9308271408081055, 0.26, 0.586820662021637))
        self.assertEqual(rotate.values.tolist(), [[0.0], [-0.8703550100326538]])

    def test_matches_json_export(self):
        """二进制（float32）与 JSON（编辑器舍入过的十进制）读出的骨骼、插槽、通道一致。"""
        b, j = self.data, S._load_bytes(_boundary_json())
        self.assertEqual(b.bones, j.bones)
        self.assertEqual(b.slots, j.slots)
        self.assertEqual([a.name for a in b.animations], [a.name for a in j.animations])
        for anim_b, anim_j in zip(b.animations, j.animations):
            self.assertEqual([(c.kind, c.target) for c in anim_b.channels],
                             [(c.kind, c.target) for c in anim_j.channels])
            for cb, cj in zip(anim_b.channels, anim_j.channels):
                label = f'{anim_b.name} {cb!r}'
                np.testing.assert_allclose(cb.times, cj.times, rtol=1e-6, err_msg=label)
                if cb.kind == 'attachment':
                    self.assertEqual(cb.values, cj.values, label)
                elif cb.kind not in S.TOKEN_KINDS:
                    np.testing.assert_allclose(cb.values, cj.values, atol=1e-3, err_msg=label)
                self.assertEqual([c and c[0] for c in cb.curves], [c and c[0] for c in cj.curves], label)
                for c1, c2 in zip(cb.curves, cj.curves):
                    if c1 is not None and c1[0] == S.CURVE_BEZIER:
                        np.testing.assert_allclose(c1[1:], c2[1:], atol=0.01, err_msg=label)

    def test_setup_extras_match_json(self):
        """二进制读出的其余 setup 数据（extra、skin 成员、事件默认值）与同一骨架 JSON 导出里的写法一致。"""
        d, doc = self.data, json.loads(_boundary_json())
        self.assertEqual([b.extra for b in d.bones], [(False, 0x9B9B9BFF)] * 2)
        self.assertEqual([s.extra for s in d.slots],
                         [(0xFFFFFFFF, 0xFFFFFFFF, item['attachment'], 0) for item in doc['slots']])
        entries = {(skin['name'], slot, key): value for skin in doc['skins']
                   for slot, items in skin['attachments'].items() for key, value in items.items()}

        def shorts(values):
            return struct.pack(f'>{len(values)}h', *values)

        for att in d.attachments:
            entry = entries[d.skins[att.skin], d.slots[att.slot].name, att.key]
            color = int(entry.get('color', 'ffffffff'), 16)
            with self.subTest(attachment=att.name):
                if att.type == 'region':
                    self.assertEqual(att.extra, (entry['path'], color))
                else:
                    self.assertEqual(att.extra, (entry['path'], color, tuple(map(float, entry['uvs'])),
                                                 shorts(entry['triangles']), entry['hull'], shorts(entry['edges'])))
        self.assertEqual(d.skin_members, {'基础': ((), ()), '夏季': ((), ())})
        self.assertEqual(d.event_values, [(event['int'], event['float'], event['string'], None)
                                          for event in map(doc['events'].get, d.event_names)])

    def test_tokens_are_raw_bytes(self):
        self.assertEqual(self.data.event_names, ['signal', 'unused'])    # event 帧开头的下标对应这里
        draw = _find(self.data, 'move', 'drawOrder', None)
        self.assertEqual(draw.values, [b'\x01\x00\x02', b'\x00'])     # 偏移个数、插槽下标、偏移量
        event = _find(self.data, 'move', 'event', None)
        self.assertTrue(all(isinstance(v, bytes) for v in event.values))
        self.assertEqual(event.values[0], event.values[3])
        self.assertNotEqual(event.values[1], event.values[2])
        self.assertEqual(event.values[1], b'\x00\x05' + struct.pack('>f', 2.5) + b'\x01' + _string_bytes('显式参数'))
        self.assertTrue(event.commit([(0, None), (3, None)]))
        again = S._load_bytes(self.data.encode())
        self.assertEqual(_find(again, 'move', 'event', None).values, [event.values[0]] * 2)
        self.assertSameAnimations(self.data, again)

    def test_commit_bezier_is_float32(self):
        translate = _find(self.data, 'move', 'translate', 0)
        kept = [(0, S.STEPPED), (2, (S.CURVE_BEZIER, 0.1, 0.2, 0.3, 0.4)), (3, None)]
        self.assertTrue(translate.commit(kept))
        self.assertEqual(translate.curves[1], (S.CURVE_BEZIER,) + _f32(0.1, 0.2, 0.3, 0.4))
        self.assertNotEqual(translate.curves[1][1], 0.1)             # 返回的是写入文件后的实际值
        self.assertEqual((translate.curves[0], translate.curves[2]), (S.STEPPED, None))
        self.assertEqual(translate.times.tolist(), [0.0, 2.0, 4.0])
        self.assertEqual(translate.values.tolist(), [[0.0, 0.0], [-30.0, 0.0], [0.0, 0.0]])
        out = self.data.encode()
        self.assertEqual(len(out), len(self.raw) - 45)              # 少 1 帧（12 字节）与 2 条 bezier 改为 stepped
        again = S._load_bytes(out)
        self.assertSameAnimations(self.data, again)
        self.assertFalse(_find(again, 'move', 'translate', 0).commit(
            [(0, S.STEPPED), (1, (S.CURVE_BEZIER,) + _f32(0.1, 0.2, 0.3, 0.4)), (2, None)]))

    def test_curve_change_touches_one_byte(self):
        tail = _find(self.data, 'move', 'translate', 1)
        self.assertEqual(tail.curves, [S.STEPPED, None])
        self.assertTrue(tail.commit([(0, S.LINEAR), (1, None)]))
        out = self.data.encode()
        self.assertEqual(len(out), len(self.raw))
        diff = [i for i in range(len(out)) if out[i] != self.raw[i]]
        self.assertEqual(len(diff), 1)
        self.assertEqual((self.raw[diff[0]], out[diff[0]]), (S.CURVE_STEPPED, S.CURVE_LINEAR))

    def test_full_commit_and_thin_reload(self):
        self.check_full_commit(self.data, self.raw)
        self.check_thin_and_reload(self.data)

    def test_set_json_paths_is_noop(self):
        self.assertFalse(self.data.set_json_paths(images='./images/', audio=None))
        self.assertEqual(self.data.images_path, '../image/')
        self.assertIsNotNone(self.data.audio_path)
        self.assertEqual(self.data.encode(), self.raw)

    def test_deform_geometry_and_point_sets(self):
        d = self.data
        geo = d.deform_geometry((1, 1, 'triangle'))
        self.assertEqual((geo.slot, geo.bone, geo.vertex_count, geo.deform_length, geo.weighted), (1, 1, 3, 6, True))
        self.assertEqual(geo.attachment.name, '基础/triangle')
        self.assertEqual(geo.inf_bone.tolist(), [1, 1, 1])
        self.assertEqual(geo.inf_xy.tolist(), [[0, 0], [20, 0], [0, 20]])
        with self.assertRaises(ValueError):
            d.deform_geometry(('基础', 1, 'triangle'))              # 二进制的 skin 键是下标，不是名字
        json_sets = S._load_bytes(_boundary_json()).bone_point_sets()
        sets = d.bone_point_sets()
        self.assertEqual([p.shape for p in sets], [p.shape for p in json_sets])
        for a, b in zip(sets, json_sets):
            np.testing.assert_allclose(a, b, atol=1e-6)

    def test_bezier_overflow_leaves_data_unchanged(self):
        translate = _find(self.data, 'move', 'translate', 0)
        values, curves = translate.values.copy(), list(translate.curves)
        with self.assertRaisesRegex(ValueError, 'float32'):
            translate.commit([(0, (S.CURVE_BEZIER, 1e40, 0.0, 1.0, 1.0)), (3, None)])
        self.assertEqual(len(translate), 4)
        self.assertEqual(translate.curves, curves)
        np.testing.assert_array_equal(translate.values, values)
        self.assertEqual(self.data.encode(), self.raw)

    def test_truncated_and_trailing_bytes(self):
        self.check_prefixes_rejected(self.raw)
        with self.assertRaisesRegex(S.SpineFormatError, '还有 2 字节'):
            S._load_bytes(self.raw + b'\x00\x00')


class SimpleBinaryTest(_DataAssertions, unittest.TestCase):
    """simple.skel：没有插槽、没有 skin 的最小二进制导出。"""

    def setUp(self):
        self.raw = _simple_skel()
        self.data = S._load_bytes(self.raw)

    def test_structure_and_roundtrip(self):
        d = self.data
        self.assertEqual(d.encode(), self.raw)
        self.assertEqual((d.slots, d.skins, d.attachments, d.constraints), ([], [], [], []))
        self.assertEqual([(b.name, b.parent, b.x, b.length) for b in d.bones],
                         [('root', -1, 0.0, 0.0), ('tail', 0, 40.0, 50.0)])
        self.assertEqual(d.key_count(), 11)
        self.assertEqual(d.animations[0].duration, 1.0)
        self.assertEqual([(c.kind, c.target, len(c)) for c in d.animations[0].channels], [
            ('translate', 0, 3), ('rotate', 1, 2), ('translate', 1, 2), ('scale', 1, 2), ('shear', 1, 2)])
        translate = d.animations[0].channels[0]
        self.assertEqual(translate.values.tolist(), [[0.0, 0.0], [80.0, 0.0], [0.0, 0.0]])
        self.assertEqual(translate.curves, [(S.CURVE_BEZIER,) + _f32(1 / 3, 1 / 3, 2 / 3, 2 / 3)] * 2 + [None])
        self.assertEqual([p.tolist() for p in d.bone_point_sets()], [[[0.0, 0.0]], [[0.0, 0.0], [50.0, 0.0]]])
        with self.assertRaises(ValueError):
            d.deform_geometry((0, 0, 'x'))

    def test_thin_reload_and_prefixes(self):
        self.check_thin_and_reload(self.data)
        self.check_prefixes_rejected(self.raw, step=1)

    def test_sniff(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'simple.skel'
            path.write_bytes(self.raw)
            self.assertEqual(S.sniff_spine_data(path), ('binary', '3.8.84'))
            self.assertEqual(S.sniff_spine_data(str(path)), ('binary', '3.8.84'))
            self.assertEqual(S.load_spine_data(str(path)).encode(), self.raw)


# ---------------------------------------------------------------------------
# 版本与文件类型识别
# ---------------------------------------------------------------------------
#: 4.x 二进制头部：8 字节 hash + 版本字符串 + x / y / width / height
_V4_SKEL = (bytes.fromhex('9a3c1107e2558001') + _string_bytes('4.1.23') + struct.pack('>4f', 0, 0, 100, 100)
            + b'\x00' * 8)
#: 3.7 二进制头部：hash 字符串 + 版本字符串
_V37_SKEL = _string_bytes('HlzlB0w6BRmKD3vJIw7Dfj9KZ8o') + _string_bytes('3.7.94') + b'\x00' * 20


def _json_doc(skeleton, **extra):
    """最小 JSON 文档；skeleton 为 None 时不写 skeleton 段。"""
    root = {} if skeleton is None else {'skeleton': skeleton}
    root['bones'] = [{'name': 'root'}]
    root.update(extra)
    return json.dumps(root, ensure_ascii=False).encode('utf-8')


class VersionAndSniffTest(unittest.TestCase):
    """版本检查、文件类型识别、异常对象与哨兵的 pickle。"""

    def assertVersionError(self, raw, version, label):
        with self.assertRaises(S.SpineVersionError) as ctx:
            S._load_bytes(raw)
        self.assertEqual(ctx.exception.version, version)
        self.assertEqual(str(ctx.exception), f'仅支持 Spine 3.8 导出文件（{label}）')

    def test_binary_versions(self):
        self.assertVersionError(_V4_SKEL, '4.1.23', '检测到 4.1')
        self.assertVersionError(_V37_SKEL, '3.7.94', '检测到 3.7')
        # 8 字节 hash 恰好能读成一个短字符串（含不可打印字符）时，同样按 4.x 头部识别
        self.assertVersionError(bytes.fromhex('04d20f8e771ca540') + _V4_SKEL[8:], '4.1.23', '检测到 4.1')

    def test_json_versions(self):
        self.assertVersionError(_json_doc({'hash': 'x', 'spine': '4.2.11'}), '4.2.11', '检测到 4.2')
        self.assertVersionError(_json_doc({'hash': 'x', 'spine': '3.7.94'}), '3.7.94', '检测到 3.7')
        self.assertVersionError(_json_doc({'hash': 'x'}), None, '未检测到版本号')
        self.assertVersionError(_json_doc(None), None, '未检测到版本号')        # 根上只有 bones
        self.assertVersionError(_json_doc({'spine': 3.8}), None, '未检测到版本号')   # 版本号不是字符串
        self.assertVersionError(_json_doc({'spine': 'beta-7'}), 'beta-7', '检测到 beta-7')   # 读不出主次版本号
        data = S._load_bytes(_json_doc({'spine': '3.8.99'}))
        self.assertEqual((data.format, data.version, data.fps, data.images_path, data.audio_path),
                         ('json', '3.8.99', None, None, None))
        self.assertEqual((len(data.bones), data.slots, data.skins, data.animations), (1, [], [], []))

    def test_unrecognized_files(self):
        for raw in (b'', b'hello world', b'[1, 2, 3]', b'{"foo": 1}', b'\x89PNG\r\n\x1a\n' + b'\x00' * 32):
            with self.assertRaises(S.SpineFormatError) as ctx:
                S._load_bytes(raw)
            self.assertNotIsInstance(ctx.exception, S.SpineVersionError)
            self.assertEqual(str(ctx.exception), '无法识别的 Spine 文件', raw)

    def test_truncated_json(self):
        raw = _boundary_json()
        for size in (1, 50, len(raw) // 2, len(raw) - 1):
            with self.assertRaisesRegex(S.SpineFormatError, '^文件内容不完整或格式不正确'):
                S._load_bytes(raw[:size])

    def test_sniff(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def write(name, raw):
                path = tmp / name
                path.write_bytes(raw)
                return path

            self.assertEqual(S.sniff_spine_data(write('a.skel', _boundary_skel())), ('binary', '3.8.84'))
            self.assertEqual(S.sniff_spine_data(write('a.json', _boundary_json())), ('json', '3.8.84'))
            # skeleton 在 64 KB 之外
            padded = json.dumps({'pad': 'x' * 70000, 'skeleton': {'spine': '3.8.99'}, 'bones': []}).encode()
            self.assertEqual(S.sniff_spine_data(write('padded.json', padded)), ('json', '3.8.99'))
            v43 = b'\xef\xbb\xbf' + json.dumps({'skeleton': {'spine': '4.3.13'}}).encode()
            with self.assertRaises(S.SpineVersionError) as ctx:
                S.sniff_spine_data(write('v43.json', v43))
            self.assertEqual(ctx.exception.version, '4.3.13')
            with self.assertRaises(S.SpineVersionError) as ctx:
                S.sniff_spine_data(write('v4.skel', _V4_SKEL))
            self.assertEqual(ctx.exception.version, '4.1.23')
            for name, raw in (('hello.txt', b'hello'), ('foo.json', b'{"foo": 1}'), ('empty.skel', b'')):
                with self.assertRaisesRegex(S.SpineFormatError, '^无法识别的 Spine 文件$'):
                    S.sniff_spine_data(write(name, raw))
            path = write('b.json', _boundary_json())
            self.assertEqual(S.load_spine_data(path).encode(), _boundary_json())
            self.assertEqual(S.load_spine_data(str(path)).key_count(), 23)
            with self.assertRaises(OSError):
                S.load_spine_data(tmp / 'missing.skel')
            with self.assertRaises(OSError):
                S.sniff_spine_data(tmp / 'missing.skel')

    def test_sniff_edge_cases(self):
        # skeleton 对象跨过 sniff 读取的头部边界：头部里解析不出完整对象，改为读取整个文件再判断
        cut = json.dumps({'pad': 'x' * (S._SNIFF_SIZE - 40), 'skeleton': {'spine': '3.8.99', 'hash': 'h'},
                          'bones': []}).encode()
        start = cut.index(b'"skeleton": {') + len(b'"skeleton": ')
        end = cut.index(b'}, "bones"') + 1
        self.assertLess(start, S._SNIFF_SIZE)
        self.assertLess(S._SNIFF_SIZE, end)
        deep = b'{"a": ' + b'[' * 100000 + b']' * 100000 + b'}'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cut.json'
            path.write_bytes(cut)
            self.assertEqual(S.sniff_spine_data(path), ('json', '3.8.99'))
            # 头部没有 skeleton 键、整个文件又解析失败（截断 / 嵌套过深）时，两种入口都按格式错误处理
            for label, raw in (('截断', b'{"bones": ['), ('嵌套过深', deep)):
                with self.subTest(label):
                    path = Path(tmp) / 'bad.json'
                    path.write_bytes(raw)
                    with self.assertRaisesRegex(S.SpineFormatError, '^无法识别的 Spine 文件$'):
                        S.sniff_spine_data(path)
                    with self.assertRaisesRegex(S.SpineFormatError, '^文件内容不完整或格式不正确'):
                        S._load_bytes(raw)

    def test_exceptions_and_sentinels_pickle(self):
        self.assertTrue(issubclass(S.SpineVersionError, S.SpineFormatError))
        self.assertTrue(issubclass(S.SpineFormatError, ValueError))
        exc = pickle.loads(pickle.dumps(S.SpineVersionError('4.1.23')))
        self.assertIsInstance(exc, S.SpineVersionError)
        self.assertEqual((exc.version, str(exc)), ('4.1.23', '仅支持 Spine 3.8 导出文件（检测到 4.1）'))
        none = pickle.loads(pickle.dumps(S.SpineVersionError()))
        self.assertEqual((none.version, str(none)), (None, '仅支持 Spine 3.8 导出文件（未检测到版本号）'))
        for sentinel in (S.MISSING, S.UNCHANGED):
            self.assertIs(pickle.loads(pickle.dumps(sentinel)), sentinel)
        self.assertEqual((repr(S.MISSING), repr(S.UNCHANGED)), ('MISSING', 'UNCHANGED'))


# ---------------------------------------------------------------------------
# 合成 JSON：读取规则
# ---------------------------------------------------------------------------
def _skeleton(**sections):
    """合成的最小 3.8 JSON 骨架（dict）；sections 中的键覆盖或追加到根对象。

    - 骨骼：root、arm（父骨骼 root，length 10）；插槽：s0（arm）、s1（root）。
    - default skin：s0 下有 region img（4×2）、point pt（1, 2）、无权重 mesh quad（4 个顶点）；
      s1 下有带权重 mesh wq（3 个顶点、4 个影响）。alt skin：s0 下有 linkedmesh quad2（父网格为 default 的 quad）。
    """
    root = {
        'skeleton': {'hash': 'synthetic', 'spine': '3.8.99'},
        'bones': [{'name': 'root'}, {'name': 'arm', 'parent': 'root', 'length': 10}],
        'slots': [{'name': 's0', 'bone': 'arm', 'attachment': 'img'}, {'name': 's1', 'bone': 'root'}],
        'skins': [
            {'name': 'default', 'attachments': {
                's0': {
                    'img': {'width': 4, 'height': 2},
                    'pt': {'type': 'point', 'x': 1, 'y': 2},
                    'quad': {'type': 'mesh', 'uvs': [0, 0, 1, 0, 1, 1, 0, 1], 'triangles': [0, 1, 2, 0, 2, 3],
                             'vertices': [0, 0, 10, 0, 10, 10, 0, 10], 'hull': 4},
                },
                's1': {
                    'wq': {'type': 'mesh', 'uvs': [0, 0, 1, 0, 0, 1], 'triangles': [0, 1, 2],
                           'vertices': [1, 0, 5, 5, 1, 2, 0, 1, 1, 0.5, 1, 2, 2, 0.5, 1, 1, 3, 4, 1], 'hull': 3},
                },
            }},
            {'name': 'alt', 'attachments': {'s0': {'quad2': {'type': 'linkedmesh', 'parent': 'quad'}}}},
        ],
    }
    root.update(sections)
    return root


def _json_raw(root):
    """按压缩写法（无空白）编码为 UTF-8 字节。"""
    return json.dumps(root, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _one_anim(anim, **sections):
    """只含一个动画 'a' 的合成 JSON 字节。"""
    return _json_raw(_skeleton(animations={'a': anim}, **sections))


class JsonSyntheticParseTest(unittest.TestCase):
    """合成 JSON 的读取规则：曲线、空帧数组、颜色、约束、deform、linkedmesh、drawOrder / events。"""

    def load(self, anim=None, **sections):
        if anim is None:
            return S._load_bytes(_json_raw(_skeleton(**sections)))
        return S._load_bytes(_one_anim(anim, **sections))

    def assertFormatError(self, pattern, anim=None, **sections):
        with self.assertRaisesRegex(S.SpineFormatError, pattern):
            self.load(anim, **sections)

    def test_curve_forms(self):
        frames = [{'angle': 1, 'curve': 0.25}, {'time': 0.5, 'curve': 'stepped'}, {'time': 0.75, 'curve': 'x'},
                  {'time': 1, 'curve': 0.1, 'c2': 0.2, 'c3': 0.3, 'c4': 0.4}, {'time': 2, 'curve': [1, 2, 3, 4]}]
        rotate = _find(self.load({'bones': {'arm': {'rotate': frames}}}), 'a', 'rotate', 1)
        self.assertEqual(rotate.curves, [(S.CURVE_BEZIER, 0.25, 0.0, 1.0, 1.0), S.STEPPED, S.STEPPED,
                                         (S.CURVE_BEZIER, 0.1, 0.2, 0.3, 0.4), None])   # 最后一帧的 curve 不读取
        self.assertEqual(rotate.values.tolist(), [[1.0], [0.0], [0.0], [0.0], [0.0]])
        self.assertEqual(rotate.times.tolist(), [0.0, 0.5, 0.75, 1.0, 2.0])

    def test_array_curve_rejected(self):
        anim = {'bones': {'arm': {'rotate': [{'angle': 1, 'curve': [0.25, 0, 0.75, 1]}, {'time': 1}]}}}
        self.assertFormatError('不支持的曲线写法', anim)
        self.assertFormatError('不支持的曲线写法', {'bones': {'arm': {'rotate': [{'curve': True}, {'time': 1}]}}})

    def test_deform_requires_vertex_attachment(self):
        for key in ('img', 'pt', 'nope'):
            with self.subTest(key=key):
                self.assertFormatError('顶点类附件', {'deform': {'default': {'s0': {key: [{}]}}}})
        self.assertFormatError('找不到 skin', {'deform': {'summer': {'s0': {'quad': [{}]}}}})
        self.assertFormatError('找不到插槽', {'deform': {'default': {'s9': {'quad': [{}]}}}})

    def test_empty_frame_arrays_are_skipped_and_kept(self):
        anim = {
            'slots': {'s0': {'attachment': [], 'color': []}},
            'bones': {'arm': {'rotate': [], 'translate': [{'x': 1, 'curve': 0.5}, {'time': 0.5, 'x': 2},
                                                          {'time': 1, 'x': 3}]}},
            'deform': {'default': {'s0': {'quad': []}}},
            'drawOrder': [],
            'events': [],
        }
        raw = _one_anim(anim)
        data = S._load_bytes(raw)
        self.assertEqual([(c.kind, c.target, len(c)) for c in data.animations[0].channels], [('translate', 1, 3)])
        self.assertEqual(data.key_count(), 3)
        translate = data.animations[0].channels[0]
        self.assertTrue(translate.commit([(0, S.STEPPED), (2, None)]))
        out = data.encode().decode('utf-8')
        self.assertEqual(out, raw.decode('utf-8').replace(
            '"translate":[{"x":1,"curve":0.5},{"time":0.5,"x":2},{"time":1,"x":3}]',
            '"translate":[{"x":1,"curve":"stepped"},{"time":1,"x":3}]'))
        self.assertIn('"rotate":[]', out)                            # 空帧数组原样保留
        self.assertIn('"drawOrder":[],"events":[]', out)

    def test_non_finite_numbers_and_duplicate_keys(self):
        base = _json_raw(_skeleton()).decode('utf-8')
        self.assertEqual(base.count('"length":10'), 1)
        for literal in ('NaN', 'Infinity', '-Infinity', '1e999'):
            with self.subTest(literal=literal):
                with self.assertRaisesRegex(S.SpineFormatError, '非有限数值'):
                    S._load_bytes(base.replace('"length":10', '"length":' + literal).encode('utf-8'))
        with self.assertRaisesRegex(S.SpineFormatError, '重复的键'):
            S._load_bytes(base.replace('"length":10', '"length":10,"length":11').encode('utf-8'))

    def test_colors(self):
        anim = {'slots': {
            's0': {'color': [{'color': '#ff000080'}, {'time': 0.5, 'color': '00ff00'},
                             {'time': 1, 'color': '0000FFCC'}]},
            's1': {'twoColor': [{'light': 'ff0000ff', 'dark': '#00ff00'},
                                {'time': 1, 'light': 'ffffffff', 'dark': 'ff000099'}]},
        }}
        data = self.load(anim)
        color = _find(data, 'a', 'color', 0)
        self.assertEqual(color.values.tolist(), [[1, 0, 0, 128 / 255], [0, 1, 0, 1], [0, 0, 1, 204 / 255]])
        two = _find(data, 'a', 'twoColor', 1)
        self.assertEqual(two.values.tolist(), [[1, 0, 0, 1, 0, 1, 0], [1, 1, 1, 1, 1, 0, 0]])   # dark 只取 RGB
        for frame in ({'color': 'fff'}, {'color': 'gg0000'}, {'color': 255}, {}):
            with self.subTest(frame=frame):
                self.assertFormatError('颜色', {'slots': {'s0': {'color': [frame]}}})
        self.assertFormatError('颜色', {'slots': {'s1': {'twoColor': [{'light': 'ffffffff'}]}}})

    def test_constraint_timelines(self):
        sections = {
            'ik': [{'name': 'ik1', 'bones': ['arm'], 'target': 'root'}],
            'transform': [{'name': 'tr1', 'order': 2, 'bones': ['arm'], 'target': 'root'}],
            'path': [{'name': 'p1', 'bones': ['root', 'arm'], 'target': 's0', 'spacingMode': 'percent',
                      'rotateMode': 'chain'}],
        }
        anim = {
            'ik': {'ik1': [{'curve': 'stepped'}, {'time': 1, 'mix': 0.5, 'softness': 3, 'bendPositive': False,
                                                  'compress': True, 'stretch': True}]},
            'transform': {'tr1': [{'rotateMix': 0.5, 'curve': 'stepped'}, {'time': 1}]},
            'path': {'p1': {'position': [{'position': 5}], 'spacing': [{}], 'mix': [{'rotateMix': 0.5}],
                            'unknown': [{'x': 1}]}},
        }
        raw = _one_anim(anim, **sections)
        data = S._load_bytes(raw)
        self.assertEqual(data.constraints, [
            S.Constraint('ik', 'ik1', (1,), 0),
            S.Constraint('transform', 'tr1', (1,), 0, order=2),
            S.Constraint('path', 'p1', (0, 1), 0, 1, 2, 1),             # percent / percent / chain 的下标
        ])
        self.assertEqual([(c.kind, c.target) for c in data.animations[0].channels], [
            ('ik', 0), ('transform', 1), ('pathPosition', 2), ('pathSpacing', 2), ('pathMix', 2)])
        ik = _find(data, 'a', 'ik', 0)
        self.assertEqual(ik.values.tolist(), [[1.0, 0.0], [0.5, 3.0]])
        self.assertEqual(ik.steps, [(1, False, False), (-1, True, True)])
        self.assertEqual(ik.curves, [S.STEPPED, None])
        transform = _find(data, 'a', 'transform', 1)
        self.assertEqual(transform.values.tolist(), [[0.5, 1, 1, 1], [1, 1, 1, 1]])
        self.assertEqual(transform.curves, [S.STEPPED, None])
        self.assertEqual(_find(data, 'a', 'pathPosition', 2).values.tolist(), [[5.0]])
        self.assertEqual(_find(data, 'a', 'pathSpacing', 2).values.tolist(), [[0.0]])
        self.assertEqual(_find(data, 'a', 'pathMix', 2).values.tolist(), [[0.5, 1.0]])
        self.assertTrue(ik.commit([(0, S.LINEAR), (1, None)]))
        self.assertEqual(ik.steps, [(1, False, False), (-1, True, True)])
        out = data.encode().decode('utf-8')
        self.assertEqual(out, raw.decode('utf-8').replace('"ik1":[{"curve":"stepped"},', '"ik1":[{},'))
        self.assertIn('"unknown":[{"x":1}]', out)                    # 3.8 运行时忽略的时间轴原样保留

    def test_deform_is_densified(self):
        anim = {'deform': {
            'default': {
                's0': {'quad': [{}, {'time': 0.5, 'offset': 2.0, 'vertices': [1, 2, 3]},
                                {'time': 1, 'vertices': [1, 2, 3, 4, 5, 6, 7, 8]}]},
                's1': {'wq': [{'offset': 6, 'vertices': [7, 8]}]},
            },
            'alt': {'s0': {'quad2': [{'offset': 7, 'vertices': [9]}]}},
        }}
        data = self.load(anim)
        self.assertEqual([c.target for c in data.animations[0].channels],
                         [('default', 0, 'quad'), ('default', 1, 'wq'), ('alt', 0, 'quad2')])
        quad = _find(data, 'a', 'deform', ('default', 0, 'quad'))
        self.assertEqual(quad.values.tolist(), [[0] * 8, [0, 0, 1, 2, 3, 0, 0, 0], [1, 2, 3, 4, 5, 6, 7, 8]])
        self.assertEqual(quad.curves, [S.LINEAR, S.LINEAR, None])
        self.assertEqual(_find(data, 'a', 'deform', ('default', 1, 'wq')).values.tolist(), [[0, 0, 0, 0, 0, 0, 7, 8]])
        self.assertEqual(_find(data, 'a', 'deform', ('alt', 0, 'quad2')).values.tolist(), [[0] * 7 + [9]])
        for frame in ({'offset': 2.5, 'vertices': [1]}, {'offset': 7, 'vertices': [1, 2]},
                      {'offset': -1, 'vertices': [1]}, {'vertices': None}, {'vertices': ['a']}):
            with self.subTest(frame=frame):
                self.assertFormatError('deform 帧', {'deform': {'default': {'s0': {'quad': [frame]}}}})

    def test_deform_geometry(self):
        data = self.load()
        quad = data.deform_geometry(('default', 0, 'quad'))
        self.assertEqual((quad.slot, quad.bone, quad.weighted, quad.vertex_count, quad.deform_length),
                         (0, 1, False, 4, 8))
        self.assertEqual(quad.points.tolist(), [[0, 0], [10, 0], [10, 10], [0, 10]])
        self.assertIs(quad.source, quad.attachment)
        wq = data.deform_geometry(('default', 1, 'wq'))
        self.assertEqual((wq.slot, wq.bone, wq.weighted, wq.vertex_count, wq.deform_length), (1, 0, True, 3, 8))
        self.assertEqual(wq.inf_vertex.tolist(), [0, 1, 1, 2])
        self.assertEqual(wq.inf_bone.tolist(), [0, 0, 1, 1])
        self.assertEqual(wq.inf_xy.tolist(), [[5, 5], [1, 1], [2, 2], [3, 4]])
        self.assertEqual(wq.inf_w.tolist(), [1, 0.5, 0.5, 1])
        self.assertIsNone(wq.points)
        quad2 = data.deform_geometry(('alt', 0, 'quad2'))
        self.assertEqual((quad2.attachment.type, quad2.attachment.parent_skin, quad2.attachment.parent_key),
                         ('linkedmesh', None, 'quad'))
        self.assertTrue(quad2.attachment.inherit_deform)
        self.assertIs(quad2.source, quad.attachment)
        self.assertEqual((quad2.vertex_count, quad2.deform_length), (4, 8))
        for bad in (('default', 0, 'img'), ('default', 0, 'pt'), ('alt', 0, 'quad'), (0, 0, 'quad'), 'quad',
                    ('default', 0), ['default', 0, 'quad']):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    data.deform_geometry(bad)

    def test_linkedmesh_errors(self):
        cases = (
            ({'quad2': {'type': 'linkedmesh', 'parent': 'nope'}}, '找不到 linkedmesh 的父网格'),
            ({'quad2': {'type': 'linkedmesh', 'parent': 'img'}}, '找不到 linkedmesh 的父网格'),
            ({'a': {'type': 'linkedmesh', 'parent': 'b', 'skin': 'alt'},
              'b': {'type': 'linkedmesh', 'parent': 'a', 'skin': 'alt'}}, '成环'),
            ({'quad2': {'type': 'linkedmesh', 'parent': 'quad', 'skin': 'summer'}}, '找不到 skin'),
        )
        for entries, pattern in cases:
            with self.subTest(pattern=pattern):
                root = _skeleton()
                root['skins'][1]['attachments']['s0'] = entries
                with self.assertRaisesRegex(S.SpineFormatError, pattern):
                    S._load_bytes(_json_raw(root))

    def test_bone_point_sets(self):
        sets = self.load().bone_point_sets()
        self.assertEqual(len(sets), 2)
        self.assertEqual(set(map(tuple, sets[0].tolist())), {(0, 0), (5, 5), (1, 1)})
        self.assertEqual(sets[1].shape, (11, 2))                     # linkedmesh 与父网格共用顶点，不重复计入
        self.assertEqual(set(map(tuple, sets[1].tolist())),
                         {(0, 0), (10, 0), (-2, -1), (2, -1), (2, 1), (-2, 1), (1, 2), (10, 10), (0, 10),
                          (2, 2), (3, 4)})

    def test_other_vertex_attachments(self):
        # boundingbox / clipping / 带权重的 path，以及 skin 的 bones / ik 列表
        root = _skeleton(ik=[{'name': 'ik1', 'bones': ['arm'], 'target': 'root'}])
        default = root['skins'][0]['attachments']
        default['s0']['bb'] = {'type': 'boundingbox', 'vertexCount': 3, 'vertices': [0, 0, 4, 0, 0, 4]}
        default['s0']['clip'] = {'type': 'clipping', 'end': 's1', 'vertexCount': 3, 'vertices': [1, 1, 2, 1, 1, 2]}
        default['s1']['path'] = {'type': 'path', 'lengths': [5, 10], 'vertexCount': 6,  # lengths 为 vertexCount / 3 个
                                 'vertices': [v for i in range(6) for v in (1, 1, i, 2 * i, 1)]}
        root['skins'][1].update(bones=['arm'], ik=['ik1'])
        root['animations'] = {'a': {'deform': {'default': {
            's0': {'bb': [{}, {'time': 1, 'offset': 4, 'vertices': [1, 2]}]},
            's1': {'path': [{'curve': 'stepped'}, {'time': 1, 'vertices': list(range(12))}]},
        }}}}
        raw = _json_raw(root)
        data = S._load_bytes(raw)
        self.assertEqual(data.skins, ['default', 'alt'])
        self.assertEqual([(a.skin, a.slot, a.key, a.type, a.vertex_count) for a in data.attachments], [
            ('default', 0, 'img', 'region', 0), ('default', 0, 'pt', 'point', 0), ('default', 0, 'quad', 'mesh', 4),
            ('default', 0, 'bb', 'boundingbox', 3), ('default', 0, 'clip', 'clipping', 3),
            ('default', 1, 'wq', 'mesh', 3), ('default', 1, 'path', 'path', 6), ('alt', 0, 'quad2', 'linkedmesh', 4)])
        self.assertEqual(data.constraints, [S.Constraint('ik', 'ik1', (1,), 0)])
        path = data.deform_geometry(('default', 1, 'path'))
        self.assertEqual((path.slot, path.bone, path.weighted, path.vertex_count, path.deform_length),
                         (1, 0, True, 6, 12))
        self.assertEqual(path.inf_vertex.tolist(), list(range(6)))
        self.assertEqual(path.inf_bone.tolist(), [1] * 6)
        self.assertEqual(path.inf_xy.tolist(), [[i, 2 * i] for i in range(6)])
        self.assertEqual(path.inf_w.tolist(), [1] * 6)
        clip = data.deform_geometry(('default', 0, 'clip'))
        self.assertEqual((clip.slot, clip.bone, clip.weighted, clip.vertex_count, clip.deform_length),
                         (0, 1, False, 3, 6))
        self.assertEqual(clip.points.tolist(), [[1, 1], [2, 1], [1, 2]])
        bb = data.deform_geometry(('default', 0, 'bb'))
        self.assertEqual((bb.bone, bb.deform_length), (1, 6))
        self.assertEqual(bb.points.tolist(), [[0, 0], [4, 0], [0, 4]])
        channels = data.animations[0].channels
        self.assertEqual([c.target for c in channels], [('default', 0, 'bb'), ('default', 1, 'path')])
        self.assertEqual(channels[0].values.tolist(), [[0] * 6, [0, 0, 0, 0, 1, 2]])
        self.assertEqual(channels[0].curves, [S.LINEAR, None])
        self.assertEqual(channels[1].values.tolist(), [[0] * 12, list(range(12))])
        self.assertEqual(channels[1].curves, [S.STEPPED, None])
        sets = data.bone_point_sets()
        self.assertEqual(set(map(tuple, sets[0].tolist())), {(0, 0), (5, 5), (1, 1)})   # path 的影响全部归到 arm
        self.assertEqual(sets[1].shape, (18, 2))
        self.assertEqual(set(map(tuple, sets[1].tolist())),
                         {(0, 0), (10, 0), (-2, -1), (2, -1), (2, 1), (-2, 1), (1, 2), (10, 10), (0, 10),
                          (2, 2), (3, 4), (4, 0), (0, 4), (1, 1), (2, 4), (3, 6), (4, 8), (5, 10)})
        self.assertEqual(data.encode(), raw)
        self.assertTrue(channels[1].commit([(0, S.LINEAR), (1, None)]))
        text = raw.decode('utf-8')
        self.assertEqual(text.count('"path":[{"curve":"stepped"},'), 1)
        self.assertEqual(data.encode().decode('utf-8'), text.replace('"path":[{"curve":"stepped"},', '"path":[{},'))
        again = _find(S._load_bytes(data.encode()), 'a', 'deform', ('default', 1, 'path'))
        self.assertEqual(again.curves, [S.LINEAR, None])
        # skin 的 bones / ik / transform / path 列表引用的骨骼与约束必须存在（约束按种类分别查找）
        cases = (
            ({'bones': ['leg']}, "^找不到skin 骨骼：'leg'$"),
            ({'ik': ['nope']}, "^找不到skin 约束：'nope'$"),
            ({'transform': ['ik1']}, "^找不到skin 约束：'ik1'$"),
            ({'path': 'p1'}, '^skin 约束应为数组$'),
        )
        for extra, pattern in cases:
            with self.subTest(extra=extra):
                bad = _skeleton(ik=[{'name': 'ik1', 'bones': ['arm'], 'target': 'root'}])
                bad['skins'][1].update(extra)
                with self.assertRaisesRegex(S.SpineFormatError, pattern):
                    S._load_bytes(_json_raw(bad))

    def test_legacy_object_skins(self):
        root = _skeleton()
        root['skins'] = {skin['name']: skin['attachments'] for skin in root['skins']}
        raw = _json_raw(root)
        data = S._load_bytes(raw)
        self.assertEqual(data.skins, ['default', 'alt'])
        self.assertEqual([(a.skin, a.slot, a.key, a.type) for a in data.attachments], [
            ('default', 0, 'img', 'region'), ('default', 0, 'pt', 'point'), ('default', 0, 'quad', 'mesh'),
            ('default', 1, 'wq', 'mesh'), ('alt', 0, 'quad2', 'linkedmesh')])
        self.assertEqual(data.encode(), raw)

    def test_attachment_tokens(self):
        anim = {'slots': {'s0': {'attachment': [{'name': 'img'}, {'time': 0.5}, {'time': 1, 'name': None}]}}}
        att = _find(self.load(anim), 'a', 'attachment', 0)
        self.assertEqual(att.values[0], 'img')
        self.assertIs(att.values[1], S.MISSING)                      # 缺 name 的帧
        self.assertIsNone(att.values[2])
        self.assertEqual(att.curves, [None] * 3)
        self.assertFormatError('应为字符串', {'slots': {'s0': {'attachment': [{'name': 5}]}}})

    def test_unknown_timelines_and_names(self):
        cases = (
            ({'bones': {'arm': {'wobble': [{}]}}}, '未知的时间轴'),
            ({'slots': {'s0': {'alpha': [{}]}}}, '未知的时间轴'),
            ({'bones': {'leg': {'rotate': [{}]}}}, '找不到骨骼'),
            ({'slots': {'s9': {'color': [{'color': 'ffffffff'}]}}}, '找不到插槽'),
            ({'ik': {'nope': [{}]}}, '找不到IK 约束'),
            ({'bones': {'arm': {'rotate': {'angle': 1}}}}, '应为数组'),
            ({'bones': {'arm': {'rotate': [5]}}}, '应为对象'),
        )
        for anim, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertFormatError(pattern, anim)

    def test_attachment_errors(self):
        # 字段类型不符时按格式错误处理（spine-csharp 3.8 对这些字段做强制类型转换，同样会抛异常）
        mesh = {'type': 'mesh', 'uvs': [0, 0, 1, 0, 0, 1], 'triangles': [0, 1, 2], 'vertices': [0, 0, 1, 0, 0, 1]}
        bb = {'type': 'boundingbox', 'vertexCount': 3}
        cases = (
            ([1, 2], "^附件 'bad' 应为对象$"),
            ({'name': 5}, '^附件 \'bad\' 的 "name" 应为字符串$'),
            ({'type': 'sprite'}, "^未知附件类型：'sprite'$"),
            ({'width': 4}, '^缺少必需的数字字段 "height"$'),                  # region 的 width / height 必须给出
            ({'width': 4, 'height': 'x'}, '^"height" 应为数字，实际为 \'x\'$'),
            ({'type': 'point', 'x': 'abc'}, '^"x" 应为数字，实际为 \'abc\'$'),
            ({k: v for k, v in mesh.items() if k != 'uvs'}, '^mesh \'bad\' 缺少 "uvs" 或 "triangles"$'),
            (dict(mesh, uvs=[0, 0, 1]), '^mesh \'bad\' 的 "uvs" 长度不是偶数$'),
            ({k: v for k, v in mesh.items() if k != 'vertices'}, '^顶点类附件缺少 "vertices"$'),
            (dict(bb, vertices=[2, 0, 1, 1]), '^带权重顶点的数据不完整$'),
            (dict(bb, vertices=[1, 0, 5, 5, 1]), '^带权重顶点的数量（1）与顶点数（3）不一致$'),
            ({'type': 'boundingbox', 'vertices': [0, 0]}, '^boundingbox \'bad\' 缺少 "vertexCount"$'),
            ({'type': 'boundingbox', 'vertexCount': -1, 'vertices': []},
             '^boundingbox \'bad\' 的 "vertexCount" 不能为负数$'),
            ({'type': 'clipping', 'end': 's9', 'vertexCount': 0, 'vertices': []}, "^找不到裁剪结束插槽：'s9'$"),
            ({'type': 'linkedmesh', 'parent': 5}, '^linkedmesh \'bad\' 的 "parent" / "skin" 应为字符串$'),
            ({'type': 'mesh', 'parent': 'quad', 'skin': 3}, '^linkedmesh \'bad\' 的 "parent" / "skin" 应为字符串$'),
            ({'type': 'linkedmesh', 'parent': 'quad', 'deform': 'yes'}, '^"deform" 应为布尔值，实际为 \'yes\'$'),
        )
        for item, pattern in cases:
            with self.subTest(item=item):
                root = _skeleton()
                root['skins'][0]['attachments']['s0']['bad'] = item
                with self.assertRaisesRegex(S.SpineFormatError, pattern):
                    S._load_bytes(_json_raw(root))

    def test_structure_errors(self):
        arm = {'name': 'arm', 'parent': 'root', 'length': 10}
        cases = (
            ({'bones': [{'name': 'root'}, {'parent': 'root'}]}, '^骨骼缺少字符串字段 "name"$'),
            ({'bones': [{'name': 'root', 'transform': 'weird'}, arm]}, '^"transform" 的取值不正确：\'weird\'$'),
            ({'bones': [{'name': 'root', 'length': 'long'}, arm]}, '^"length" 应为数字，实际为 \'long\'$'),
            ({'bones': [{'name': 'root'}, dict(arm, parent='nope')]}, "^找不到父骨骼：'nope'$"),
            ({'bones': 'root'}, '^"bones"应为数组$'),
            ({'slots': [5]}, '^插槽应为对象$'),
            ({'skins': [5]}, '^skin应为对象$'),
            ({'skins': [{'attachments': {}}]}, '^skin缺少字符串字段 "name"$'),
            ({'skins': [{'name': 'default', 'attachments': {'s9': {'img': {'width': 1, 'height': 1}}}}]},
             "^找不到插槽：'s9'$"),
            ({'ik': [{'name': 'ik1', 'bones': ['arm'], 'target': 'nope'}]}, "^找不到约束目标骨骼：'nope'$"),
            ({'path': [{'name': 'p1', 'bones': ['arm'], 'target': 's0', 'rotateMode': 'spin'}]},
             '^"rotateMode" 的取值不正确：\'spin\'$'),
        )
        for sections, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertFormatError(pattern, **sections)

    def test_draw_order_tokens(self):
        frames = [{'offsets': [{'slot': 's1', 'offset': -1}]}, {'time': 0.5}, {'time': 1, 'offsets': None}]
        draw = _find(self.load({'drawOrder': frames}), 'a', 'drawOrder', None)
        self.assertEqual(draw.values, [((('offset', -1), ('slot', 's1')),), S.MISSING, None])
        self.assertEqual(draw.times.tolist(), [0.0, 0.5, 1.0])
        legacy = _find(self.load({'draworder': frames}), 'a', 'drawOrder', None)   # 旧版键名
        self.assertEqual(legacy.values, draw.values)
        self.assertFormatError('找不到插槽', {'drawOrder': [{'offsets': [{'slot': 's9', 'offset': 1}]}]})
        three = [{'slot': 's0', 'offset': 1}, {'slot': 's1', 'offset': -1}, {'slot': 's0', 'offset': 0}]
        self.assertFormatError('^drawOrder 帧的偏移数量超过插槽数量$', {'drawOrder': [{'offsets': three}]})
        self.assertFormatError('^drawOrder 偏移项应为对象$', {'drawOrder': [{'offsets': [5]}]})

    def test_event_tokens(self):
        events = {'evt': {'int': 1}}
        anim = {'events': [{'name': 'evt'}, {'time': 1, 'name': 'evt', 'string': 'x'}]}
        event = _find(self.load(anim, events=events), 'a', 'event', None)
        self.assertEqual(self.load(anim, events=events).event_names, ['evt'])
        self.assertEqual(self.load({}).event_names, [])
        self.assertEqual(event.values, [(('name', 'evt'),), (('name', 'evt'), ('string', 'x'))])
        self.assertEqual(event.times.tolist(), [0.0, 1.0])
        self.assertFormatError('找不到事件', {'events': [{'name': 'other'}]}, events=events)
        self.assertFormatError('找不到事件', {'events': [{'time': 0}]}, events=events)


# ---------------------------------------------------------------------------
# 合成 JSON：写回规则
# ---------------------------------------------------------------------------
class JsonSyntheticWriteTest(unittest.TestCase):
    """JSON 写回：曲线键写法、原文写法（数字 / 转义 / BOM / 首尾空白）保留、set_json_paths。"""

    def test_new_curve_keys(self):
        frames = [{'time': 0, 'angle': 5}, {'time': 0.5, 'angle': 7},
                  {'time': 1, 'angle': 9, 'curve': 0.5, 'c2': 0.1}, {'time': 2}]
        data = S._load_bytes(_one_anim({'bones': {'arm': {'rotate': frames}}}))
        rotate = _find(data, 'a', 'rotate', 1)
        tiny = (S.CURVE_BEZIER, 1e-7, 0.5, 0.75, 1.0)
        kept = [(0, (S.CURVE_BEZIER, 0.25, 0, 1, 1)), (1, tiny), (2, (S.CURVE_BEZIER, 0.1, 0, 1, 0.5)), (3, None)]
        self.assertTrue(rotate.commit(kept))
        out = data.encode().decode('utf-8')
        self.assertIn('"rotate":[{"time":0,"angle":5,"curve":0.25},'                 # 省略默认的 c2 / c3 / c4
                      '{"time":0.5,"angle":7,"curve":0.0000001,"c2":0.5,"c3":0.75},'  # 不写科学计数法
                      '{"time":1,"angle":9,"curve":0.1,"c4":0.5},{"time":2}]', out)
        self.assertTrue(rotate.commit([(0, S.LINEAR), (1, tiny), (2, S.LINEAR), (3, None)]))
        out = data.encode().decode('utf-8')
        self.assertIn('"rotate":[{"time":0,"angle":5},{"time":0.5,"angle":7,"curve":0.0000001,"c2":0.5,"c3":0.75},'
                      '{"time":1,"angle":9},{"time":2}]', out)                     # linear：删除全部曲线键
        again = _find(S._load_bytes(out.encode('utf-8')), 'a', 'rotate', 1)
        self.assertEqual(again.curves, [S.LINEAR, tiny, S.LINEAR, None])

    def test_last_frame_curve_is_ignored_and_kept(self):
        frames = [{'angle': 1}, {'time': 1, 'angle': 2, 'curve': [1, 2, 3, 4]}]
        data = S._load_bytes(_one_anim({'bones': {'arm': {'rotate': frames}}}))
        rotate = _find(data, 'a', 'rotate', 1)
        self.assertEqual(rotate.curves, [S.LINEAR, None])
        self.assertFalse(rotate.commit([(0, S.LINEAR), (1, S.STEPPED)]))            # 最后一帧的曲线参数被忽略
        self.assertTrue(rotate.commit([(0, S.STEPPED), (1, S.STEPPED)]))
        self.assertEqual(rotate.curves, [S.STEPPED, None])
        out = data.encode().decode('utf-8')
        self.assertIn('"rotate":[{"angle":1,"curve":"stepped"},{"time":1,"angle":2,"curve":[1,2,3,4]}]', out)

    def test_compact_keeps_bom_and_surrounding_whitespace(self):
        body = _one_anim({'bones': {'arm': {'rotate': [{'angle': 1}, {'time': 1}]}}})
        raw = b'\xef\xbb\xbf\t \r\n' + body + b'\r\n'              # 换行不超过 2 个：仍按压缩写法输出
        data = S._load_bytes(raw)
        self.assertEqual(data.encode(), raw)
        self.assertEqual(data._backend._dump(), raw)
        self.assertTrue(_find(data, 'a', 'rotate', 1).commit([(0, S.STEPPED), (1, None)]))
        self.assertEqual(data.encode(), raw.replace(b'{"angle":1}', b'{"angle":1,"curve":"stepped"}'))

    def test_escaped_strings_are_kept(self):
        root = _skeleton(animations={'a': {'bones': {'手臂': {'rotate': [{'angle': 1}, {'time': 1}]}}}})
        root['skeleton']['images'] = './a/b/'
        root['bones'][1]['name'] = '手臂'
        root['slots'][0]['bone'] = '手臂'
        text = json.dumps(root, ensure_ascii=True, separators=(',', ':')).replace('./a/b/', '.\\/a\\/b\\/')
        self.assertEqual(text.count('\\u624b\\u81c2'), 3)
        raw = text.encode('ascii')
        data = S._load_bytes(raw)
        self.assertEqual((data.bones[1].name, data.images_path), ('手臂', './a/b/'))
        self.assertEqual(data._backend._dump(), raw)
        self.assertTrue(_find(data, 'a', 'rotate', 1).commit([(0, S.STEPPED), (1, None)]))
        self.assertEqual(data.encode(), raw.replace(b'{"angle":1}', b'{"angle":1,"curve":"stepped"}'))

    def test_number_literals_are_kept(self):
        text = _one_anim({'bones': {'arm': {'translate': [{'x': 1, 'y': 2}, {'time': 1}],
                                            'rotate': [{'angle': 1}, {'time': 1}]}}}).decode('utf-8')
        text = (text.replace('{"x":1,"y":2}', '{"x":-0,"y":1E5}').replace('{"angle":1}', '{"angle":1.50}')
                .replace('"length":10', '"length":-256.0'))
        raw = text.encode('utf-8')
        data = S._load_bytes(raw)
        self.assertEqual(data.bones[1].length, -256.0)
        self.assertEqual(_find(data, 'a', 'translate', 1).values.tolist(), [[0.0, 100000.0], [0.0, 0.0]])
        self.assertEqual(_find(data, 'a', 'rotate', 1).values.tolist(), [[1.5], [0.0]])
        self.assertEqual(data._backend._dump(), raw)
        self.assertTrue(_find(data, 'a', 'rotate', 1).commit([(0, S.STEPPED), (1, None)]))
        self.assertEqual(data.encode(), raw.replace(b'{"angle":1.50}', b'{"angle":1.50,"curve":"stepped"}'))

    def test_set_json_paths_compact(self):
        raw = _json_raw(_skeleton())
        data = S._load_bytes(raw)
        self.assertEqual((data.images_path, data.audio_path), (None, None))
        self.assertTrue(data.set_json_paths(images='./img/'))
        self.assertEqual(data.images_path, './img/')
        self.assertEqual(data.encode(), raw.replace(b'"spine":"3.8.99"', b'"spine":"3.8.99","images":"./img/"'))
        self.assertTrue(data.set_json_paths(images=None))
        self.assertIsNone(data.images_path)
        self.assertEqual(data.encode(), raw)
        self.assertFalse(data.set_json_paths(images=None))
        self.assertTrue(data.set_json_paths(audio='C:\\a"b'))
        out = data.encode()
        self.assertIn(b'"audio":"C:\\\\a\\"b"', out)                 # 需要转义的字符按 JSON 规则写出
        self.assertEqual(S._load_bytes(out).audio_path, 'C:\\a"b')
        with self.assertRaises(TypeError):
            data.set_json_paths(audio=b'x')
        self.assertEqual(data.encode(), out)


# ---------------------------------------------------------------------------
# commit 参数校验
# ---------------------------------------------------------------------------
class CommitValidationTest(unittest.TestCase):
    """commit 的参数校验与返回值；校验失败时不改动任何数据。"""

    BEZ = (S.CURVE_BEZIER, 0.25, 0.0, 0.75, 1.0)
    INVALID = (
        ([], 'kept 不能为空'),
        ([(1, S.LINEAR), (3, None)], '第 0 帧开头'),
        ([(0, S.LINEAR), (2, None)], '第 0 帧开头'),
        ([(0, S.LINEAR), (0, S.LINEAR), (3, None)], '严格递增'),
        ([(0, S.LINEAR), (2, S.LINEAR), (1, S.LINEAR), (3, None)], '严格递增'),
        ([(0, None), (3, None)], '曲线写法不正确'),
        ([(0, (3,)), (3, None)], '曲线写法不正确'),
        ([(0, (S.CURVE_BEZIER, 0.25, 0.0, 0.75)), (3, None)], '曲线写法不正确'),
        ([(0, (S.CURVE_BEZIER, float('nan'), 0.0, 0.75, 1.0)), (3, None)], '曲线写法不正确'),
        ([(0, (S.CURVE_BEZIER, 'a', 0.0, 0.75, 1.0)), (3, None)], '曲线写法不正确'),
        ([(0, 'stepped'), (3, None)], '曲线写法不正确'),
        ([(0.0, BEZ), (3, None)], '每一项应为'),
        ([0, 3], '每一项应为'),
        ([(0, BEZ, 1), (3, None)], '每一项应为'),
    )

    def setUp(self):
        self.raw = _boundary_json()
        self.data = S._load_bytes(self.raw)
        self.channel = _find(self.data, 'move', 'translate', 0)

    def test_invalid_kept(self):
        for raw in (self.raw, _boundary_skel()):
            data = S._load_bytes(raw)
            channel = _find(data, 'move', 'translate', 0)
            curves = list(channel.curves)
            for kept, pattern in self.INVALID:
                with self.subTest(format=data.format, kept=kept):
                    with self.assertRaisesRegex(ValueError, pattern):
                        channel.commit(kept)
                    self.assertEqual(len(channel), 4)
                    self.assertEqual(channel.curves, curves)
            self.assertEqual(data.encode(), raw)

    def test_accepted_forms(self):
        kept = [(np.int64(0), [2, 0.25, 0, 0.75, 1]), (np.int64(3), None)]
        self.assertTrue(self.channel.commit(kept))
        self.assertEqual(self.channel.curves, [self.BEZ, None])
        self.assertEqual(self.channel.times.tolist(), [0.0, 4.0])
        out = self.data.encode().decode('utf-8')
        self.assertIn('"translate": [\n\t\t\t\t\t{ "curve": 0.25, "c3": 0.75 },\n'
                      '\t\t\t\t\t{ "time": 4 }\n\t\t\t\t]', out)

    def test_return_values(self):
        ch = self.channel
        full = _full_keep(ch)
        self.assertFalse(ch.commit(full))
        self.assertFalse(ch.commit(full[:-1] + [(3, S.STEPPED)]))   # 只改最后一帧的曲线：被忽略
        self.assertFalse(ch.commit([(i, None if c is None else list(c)) for i, c in full]))
        self.assertEqual(self.data.encode(), self.raw)
        changed = list(full)
        changed[1] = (1, S.STEPPED)
        self.assertTrue(ch.commit(changed))
        self.assertEqual(ch.curves[1], S.STEPPED)
        self.assertEqual(len(ch), 4)
        self.assertNotEqual(self.data.encode(), self.raw)

    def test_token_channel_ignores_curves(self):
        att = _find(self.data, 'move', 'attachment', 0)
        self.assertFalse(att.commit([(0, 'x'), (1, 5), (2, None), (3, S.STEPPED)]))
        self.assertEqual(self.data.encode(), self.raw)
        self.assertTrue(att.commit([(0, S.LINEAR), (3, None)]))
        self.assertEqual((att.values, att.curves), (['card', 'card'], [None, None]))
        again = S._load_bytes(self.data.encode())
        self.assertEqual(_find(again, 'move', 'attachment', 0).values, ['card', 'card'])


# ---------------------------------------------------------------------------
# 合成二进制
# ---------------------------------------------------------------------------
class _BinWriter:
    """按 3.8 SkeletonBinary 的写法拼接字节（测试自带实现，不复用被测模块的编码函数）。"""

    def __init__(self):
        self.buf = bytearray()

    def byte(self, value):
        self.buf.append(value & 0xFF)
        return self

    def boolean(self, value):
        return self.byte(1 if value else 0)

    def varint(self, value, positive=True):
        """writeInt(value, optimizePositive)：positive=False 时先做 zigzag 编码。"""
        if not positive:
            value = (value << 1) ^ (value >> 31)
        value &= 0xFFFFFFFF
        while value >= 0x80:
            self.buf.append((value & 0x7F) | 0x80)
            value >>= 7
        self.buf.append(value)
        return self

    def floats(self, *values):
        self.buf += struct.pack(f'>{len(values)}f', *values)
        return self

    def u32(self, value):
        self.buf += struct.pack('>I', value & 0xFFFFFFFF)
        return self

    def shorts(self, *values):
        self.varint(len(values))
        self.buf += struct.pack(f'>{len(values)}h', *values)
        return self

    def string(self, text):
        if text is None:
            return self.varint(0)
        data = text.encode('utf-8')
        self.varint(len(data) + 1)
        self.buf += data
        return self

    def curve(self, curve):
        self.byte(curve[0])
        if curve[0] == S.CURVE_BEZIER:
            self.floats(*curve[1:])
        return self


def _build_binary(nonessential=True, deform_key='quad', version='3.8.99', event_audio=None):
    """合成的 3.8 二进制骨架（结构与 _skeleton 相近，另有第三根骨骼 hand 与三种约束）。

    - 骨骼：root；arm（父 root，x 3，length 10）；hand（父 arm，length 5，transform 为 onlyTranslation）。
    - 插槽：s0（arm）、s1（hand）；约束：ik1（arm → hand）、tr1（hand → root）、p1（arm / hand，目标 s1）。
    - default skin：s0 下 region img、mesh quad、point pt；s1 下带权重 mesh wq。alt skin：s0 下 linkedmesh quad2。
    - 动画 anim：三种插槽时间轴、rotate / translate / 空的 scale、ik、transform、三种 path、
      三条 deform（deform_key 指定第一条引用的附件）、drawOrder、event。
    """
    bez = (S.CURVE_BEZIER, 0.25, 0.0, 0.75, 1.0)
    w = _BinWriter()
    w.string('synthetic-hash').string(version).floats(0, 0, 100, 100).boolean(nonessential)
    if nonessential:
        w.floats(30).string('').string('./audio/')
    strings = ['img', 'quad', 'pt', 'wq', 'alt', 'quad2', 'evt']
    ref = {name: i + 1 for i, name in enumerate(strings)}
    w.varint(len(strings))
    for text in strings:
        w.string(text)

    # 骨骼：name、parent、8 个 float、transform、skinRequired、[color]
    w.varint(3)
    for name, parent, x, length, mode in (('root', None, 0, 0, 0), ('arm', 0, 3, 10, 0), ('hand', 1, 0, 5, 1)):
        w.string(name)
        if parent is not None:
            w.varint(parent)
        w.floats(0, x, 0, 1, 1, 0, 0, length).varint(mode).boolean(False)
        if nonessential:
            w.u32(0x9B9B9BFF)
    # 插槽：name、bone、color、dark（-1 表示没有）、attachment、blend
    w.varint(2)
    w.string('s0').varint(1).u32(0xFFFFFFFF).u32(0xFFFFFFFF).varint(ref['img']).varint(0)
    w.string('s1').varint(2).u32(0xFFFFFFFF).u32(0xFFFFFFFF).varint(0).varint(0)
    # 约束
    w.varint(1).string('ik1').varint(0).boolean(False).varint(1).varint(1).varint(2)
    w.floats(1, 0).byte(1).boolean(False).boolean(False).boolean(False)
    w.varint(1).string('tr1').varint(1).boolean(False).varint(1).varint(2).varint(0)
    w.boolean(False).boolean(False).floats(0, 0, 0, 0, 0, 0, 1, 1, 1, 1)
    w.varint(1).string('p1').varint(2).boolean(False).varint(2).varint(1).varint(2).varint(1)
    w.varint(0).varint(1).varint(2).floats(0, 0, 0, 1, 1)

    # default skin
    w.varint(2)
    w.varint(0).varint(3)
    w.varint(ref['img']).varint(0).byte(0).varint(0).floats(0, 1, 2, 1, 1, 4, 2).u32(0xFFFFFFFF)
    w.varint(ref['quad']).varint(0).byte(2).varint(0).u32(0xFFFFFFFF).varint(4)
    w.floats(0, 0, 1, 0, 1, 1, 0, 1).shorts(0, 1, 2, 0, 2, 3)
    w.boolean(False).floats(0, 0, 10, 0, 10, 10, 0, 10).varint(4)
    if nonessential:
        w.shorts().floats(8, 8)
    w.varint(ref['pt']).varint(0).byte(5).floats(30, 1, 2)
    if nonessential:
        w.u32(0xFFFFFFFF)
    w.varint(1).varint(1)
    w.varint(ref['wq']).varint(0).byte(2).varint(0).u32(0xFFFFFFFF).varint(3)
    w.floats(0, 0, 1, 0, 0, 1).shorts(0, 1, 2).boolean(True)
    w.varint(1).varint(1).floats(5, 5, 1)
    w.varint(2).varint(1).floats(1, 1, 0.5).varint(2).floats(2, 2, 0.5)
    w.varint(1).varint(2).floats(3, 4, 1)
    w.varint(3)
    if nonessential:
        w.shorts().floats(6, 6)
    # 其他 skin：alt（没有 skin 骨骼与约束）
    w.varint(1).varint(ref['alt']).varint(0).varint(0).varint(0).varint(0)
    w.varint(1).varint(0).varint(1)
    w.varint(ref['quad2']).varint(0).byte(3).varint(0).u32(0xFFFFFFFF).varint(0).varint(ref['quad']).boolean(True)
    if nonessential:
        w.floats(8, 8)
    # 事件
    w.varint(1).varint(ref['evt']).varint(5, positive=False).floats(1.5).string('hello').string(event_audio)
    if event_audio is not None:
        w.floats(1, 0)

    # 动画
    w.varint(1).string('anim')
    w.varint(2)
    w.varint(0).varint(2)
    w.byte(0).varint(3)
    w.floats(0).varint(ref['img']).floats(0.5).varint(0).floats(1).varint(ref['img'])
    w.byte(1).varint(2)
    w.floats(0).u32(0xFF000080).curve(S.STEPPED).floats(1).u32(0x00FF00FF)
    w.varint(1).varint(1)
    w.byte(2).varint(2)
    w.floats(0).u32(0xFF0000FF).u32(0x0000FF00).curve(S.LINEAR).floats(1).u32(0x0000FFFF).u32(0x00FF0000)
    w.varint(1).varint(1).varint(3)
    w.byte(0).varint(3)
    w.floats(0, 10).curve(bez).floats(0.5, 20).curve(S.LINEAR).floats(1, 30)
    w.byte(1).varint(2)
    w.floats(0, 1, 2).curve(S.STEPPED).floats(1, 3, 4)
    w.byte(2).varint(0)                                               # 帧数为 0 的 scale 时间轴
    w.varint(1).varint(0).varint(2)
    w.floats(0, 1, 0).byte(1).boolean(False).boolean(False).curve(S.LINEAR)
    w.floats(1, 0.5, 2).byte(0xFF).boolean(True).boolean(True)
    w.varint(1).varint(0).varint(2)
    w.floats(0, 1, 1, 1, 1).curve(S.LINEAR).floats(1, 0.25, 0.5, 0.75, 0.125)
    w.varint(1).varint(0).varint(3)
    w.byte(0).varint(2).floats(0, 5).curve(S.LINEAR).floats(1, 6)
    w.byte(1).varint(1).floats(0, 7)
    w.byte(2).varint(2).floats(0, 0.5, 0.25).curve(S.STEPPED).floats(1, 1, 1)
    w.varint(2)
    w.varint(0).varint(2)
    w.varint(0).varint(1).varint(ref[deform_key]).varint(3)
    w.floats(0).varint(0).curve(S.LINEAR)
    w.floats(0.5).varint(3).varint(2).floats(1, 2, 3).curve((S.CURVE_BEZIER, 0.1, 0.2, 0.3, 0.4))
    w.floats(1).varint(8).varint(0).floats(1, 2, 3, 4, 5, 6, 7, 8)
    w.varint(1).varint(1).varint(ref['wq']).varint(2)
    w.floats(0).varint(0).curve(S.LINEAR)
    w.floats(1).varint(8).varint(0).floats(*[0.5] * 8)
    w.varint(1).varint(1)
    w.varint(0).varint(1).varint(ref['quad2']).varint(2)
    w.floats(0).varint(2).varint(6).floats(9, 9.5).curve(S.STEPPED)
    w.floats(1).varint(0)
    w.varint(2)
    w.floats(0.25).varint(1).varint(0).varint(1)
    w.floats(0.75).varint(1).varint(1).varint(-1)                    # 负偏移按 5 字节变长整数写出
    w.varint(2)
    w.floats(0).varint(0).varint(5, positive=False).floats(1.5).boolean(False)
    if event_audio is not None:
        w.floats(1, 0)
    w.floats(1).varint(0).varint(-3, positive=False).floats(2.0).boolean(True).string('override')
    if event_audio is not None:
        w.floats(0.5, 0.25)
    return bytes(w.buf)


class SyntheticBinaryTest(_DataAssertions, unittest.TestCase):
    """合成的 3.8 二进制：约束、全部插槽时间轴、deform（带权重 / linkedmesh）、空时间轴、事件音频。"""

    def setUp(self):
        self.raw = _build_binary()
        self.data = S._load_bytes(self.raw)

    def test_roundtrip_and_header(self):
        d = self.data
        self.assertEqual(d.encode(), self.raw)
        self.assertEqual((d.format, d.version, d.fps, d.images_path, d.audio_path),
                         ('binary', '3.8.99', 30.0, None, './audio/'))       # 空的 images 读作 None
        self.assertEqual([(b.name, b.parent, b.x, b.length, b.transform_mode) for b in d.bones],
                         [('root', -1, 0.0, 0.0, 0), ('arm', 0, 3.0, 10.0, 0), ('hand', 1, 0.0, 5.0, 1)])
        self.assertEqual(d.slots, [S.Slot('s0', 1), S.Slot('s1', 2)])
        self.assertEqual(d.constraints, [
            S.Constraint('ik', 'ik1', (1,), 2, order=0),
            S.Constraint('transform', 'tr1', (2,), 0, order=1),
            S.Constraint('path', 'p1', (1, 2), 1, 0, 1, 2, order=2),
        ])
        self.assertEqual(d.skins, ['default', 'alt'])
        self.assertEqual(d.key_count(), 32)
        self.assertEqual(d.animations[0].duration, 1.0)

    def test_attachments(self):
        d = self.data
        self.assertEqual([(a.skin, a.slot, a.key, a.type) for a in d.attachments], [
            (0, 0, 'img', 'region'), (0, 0, 'quad', 'mesh'), (0, 0, 'pt', 'point'), (0, 1, 'wq', 'mesh'),
            (1, 0, 'quad2', 'linkedmesh')])
        img, quad, pt, wq, quad2 = d.attachments
        self.assertEqual((img.x, img.y, img.width, img.height), (1.0, 2.0, 4.0, 2.0))
        self.assertEqual((pt.rotation, pt.x, pt.y), (30.0, 1.0, 2.0))
        self.assertEqual((quad.vertex_count, quad.width, quad.height), (4, 8.0, 8.0))
        self.assertEqual(wq.geometry.inf_bone.tolist(), [1, 1, 2, 2])
        self.assertIs(quad2.source, quad)
        self.assertIs(quad2.geometry, quad.geometry)
        self.assertEqual((quad2.vertex_count, quad2.parent_skin, quad2.parent_key, quad2.inherit_deform),
                         (4, None, 'quad', True))

    def test_setup_extras(self):
        d, white = self.data, 0xFFFFFFFF
        self.assertEqual([b.extra for b in d.bones], [(False, 0x9B9B9BFF)] * 3)
        self.assertEqual([s.extra for s in d.slots], [(white, white, 'img', 0), (white, white, None, 0)])
        self.assertEqual([c.extra for c in d.constraints], [
            (False, 1.0, 0.0, 1, False, False, False),
            (False, False, False) + (0.0,) * 6 + (1.0,) * 4,
            (False, 0.0, 0.0, 0.0, 1.0, 1.0)])
        self.assertEqual([a.extra for a in d.attachments], [
            ('img', white),                                                  # path 缺省时换成附件名
            ('quad', white, (0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0), struct.pack('>6h', 0, 1, 2, 0, 2, 3), 4, b''),
            (white,),
            ('wq', white, (0.0, 0.0, 1.0, 0.0, 0.0, 1.0), struct.pack('>3h', 0, 1, 2), 3, b''),
            ('quad2', white)])
        self.assertEqual(d.skin_members, {'alt': ((), ())})
        self.assertEqual(d.event_values, [(5, 1.5, 'hello', None)])

    def test_channels(self):
        chans = self.data.animations[0].channels
        self.assertEqual([(c.kind, c.target) for c in chans], [
            ('attachment', 0), ('color', 0), ('twoColor', 1), ('rotate', 1), ('translate', 1),
            ('ik', 0), ('transform', 1), ('pathPosition', 2), ('pathSpacing', 2), ('pathMix', 2),
            ('deform', (0, 0, 'quad')), ('deform', (0, 1, 'wq')), ('deform', (1, 0, 'quad2')),
            ('drawOrder', None), ('event', None)])
        by = {(c.kind, c.target): c for c in chans}
        self.assertEqual(by['attachment', 0].values, ['img', None, 'img'])
        self.assertEqual(by['color', 0].values.tolist(), [[1, 0, 0, 128 / 255], [0, 1, 0, 1]])
        self.assertEqual(by['color', 0].curves, [S.STEPPED, None])
        self.assertEqual(by['twoColor', 1].values.tolist(), [[1, 0, 0, 1, 0, 1, 0], [0, 0, 1, 1, 1, 0, 0]])
        self.assertEqual(by['rotate', 1].values.tolist(), [[10.0], [20.0], [30.0]])
        self.assertEqual(by['rotate', 1].curves, [(S.CURVE_BEZIER, 0.25, 0.0, 0.75, 1.0), S.LINEAR, None])
        self.assertEqual(by['translate', 1].values.tolist(), [[1.0, 2.0], [3.0, 4.0]])
        self.assertEqual(by['ik', 0].values.tolist(), [[1.0, 0.0], [0.5, 2.0]])
        self.assertEqual(by['ik', 0].steps, [(1, False, False), (-1, True, True)])
        self.assertEqual(by['transform', 1].values.tolist(), [[1, 1, 1, 1], [0.25, 0.5, 0.75, 0.125]])
        self.assertEqual(by['pathPosition', 2].values.tolist(), [[5.0], [6.0]])
        self.assertEqual((by['pathSpacing', 2].values.tolist(), by['pathSpacing', 2].curves), ([[7.0]], [None]))
        self.assertEqual(by['pathMix', 2].values.tolist(), [[0.5, 0.25], [1.0, 1.0]])
        self.assertEqual(by['pathMix', 2].curves, [S.STEPPED, None])
        quad = by['deform', (0, 0, 'quad')]
        self.assertEqual(quad.values.tolist(), [[0] * 8, [0, 0, 1, 2, 3, 0, 0, 0], [1, 2, 3, 4, 5, 6, 7, 8]])
        self.assertEqual(quad.curves, [S.LINEAR, (S.CURVE_BEZIER,) + _f32(0.1, 0.2, 0.3, 0.4), None])
        self.assertEqual(by['deform', (0, 1, 'wq')].values.tolist(), [[0] * 8, [0.5] * 8])
        quad2 = by['deform', (1, 0, 'quad2')]
        self.assertEqual(quad2.values.tolist(), [[0, 0, 0, 0, 0, 0, 9, 9.5], [0] * 8])
        self.assertEqual(quad2.curves, [S.STEPPED, None])
        self.assertEqual(by['drawOrder', None].values, [b'\x01\x00\x01', b'\x01\x01\xff\xff\xff\xff\x0f'])
        self.assertEqual(by['drawOrder', None].times.tolist(), [0.25, 0.75])
        self.assertEqual(by['event', None].values, [
            b'\x00\x0a' + struct.pack('>f', 1.5) + b'\x00',
            b'\x00\x05' + struct.pack('>f', 2.0) + b'\x01' + _string_bytes('override')])

    def test_empty_timeline_is_kept(self):
        old = (b'\x03' + struct.pack('>2f', 0, 10) + b'\x02' + struct.pack('>4f', 0.25, 0, 0.75, 1)
               + struct.pack('>2f', 0.5, 20) + b'\x00' + struct.pack('>2f', 1, 30))
        new = b'\x02' + struct.pack('>2f', 0, 10) + b'\x01' + struct.pack('>2f', 1, 30)
        self.assertEqual(self.raw.count(old), 1)
        rotate = _find(self.data, 'anim', 'rotate', 1)
        self.assertTrue(rotate.commit([(0, S.STEPPED), (2, None)]))
        out = self.data.encode()
        self.assertEqual(out, self.raw.replace(old, new))          # 后面帧数为 0 的 scale 时间轴原样保留
        again = S._load_bytes(out)
        self.assertEqual(again.key_count(), 31)
        self.assertSameAnimations(self.data, again)

    def test_bezier_and_steps_after_commit(self):
        rotate = _find(self.data, 'anim', 'rotate', 1)
        self.assertTrue(rotate.commit([(0, (S.CURVE_BEZIER, 0.3, 0.1, 0.7, 0.9)), (1, S.LINEAR), (2, None)]))
        self.assertEqual(rotate.curves[0], (S.CURVE_BEZIER,) + _f32(0.3, 0.1, 0.7, 0.9))
        ik = _find(self.data, 'anim', 'ik', 0)
        self.assertTrue(ik.commit([(0, S.STEPPED), (1, None)]))
        self.assertEqual(ik.steps, [(1, False, False), (-1, True, True)])
        again = S._load_bytes(self.data.encode())
        self.assertSameAnimations(self.data, again)
        self.assertEqual(_find(again, 'anim', 'ik', 0).curves, [S.STEPPED, None])

    def test_full_commit_and_thin_reload(self):
        self.assertFalse(self.data.set_json_paths(images='x/'))
        self.check_full_commit(self.data, self.raw)
        self.check_thin_and_reload(self.data)

    def test_deform_geometry_and_point_sets(self):
        d = self.data
        wq = d.deform_geometry((0, 1, 'wq'))
        self.assertEqual((wq.slot, wq.bone, wq.weighted, wq.vertex_count, wq.deform_length), (1, 2, True, 3, 8))
        self.assertEqual(wq.inf_vertex.tolist(), [0, 1, 1, 2])
        self.assertEqual(wq.inf_xy.tolist(), [[5, 5], [1, 1], [2, 2], [3, 4]])
        self.assertEqual(wq.inf_w.tolist(), [1, 0.5, 0.5, 1])
        quad2 = d.deform_geometry(_find(d, 'anim', 'deform', (1, 0, 'quad2')))      # 也可以直接传通道
        self.assertEqual((quad2.attachment.key, quad2.source.key, quad2.bone, quad2.deform_length),
                         ('quad2', 'quad', 1, 8))
        self.assertEqual(quad2.points.tolist(), [[0, 0], [10, 0], [10, 10], [0, 10]])
        for bad in (('default', 0, 'quad'), (0, 0, 'img'), (0, 0, 'pt'), (2, 0, 'quad'), (1, 0, 'quad')):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    d.deform_geometry(bad)
        sets = d.bone_point_sets()
        self.assertEqual(set(map(tuple, sets[0].tolist())), {(0, 0)})
        self.assertEqual(sets[1].shape, (11, 2))
        self.assertEqual(set(map(tuple, sets[1].tolist())),
                         {(0, 0), (10, 0), (-1, 1), (3, 1), (3, 3), (-1, 3), (1, 2), (10, 10), (0, 10), (5, 5), (1, 1)})
        self.assertEqual(set(map(tuple, sets[2].tolist())), {(0, 0), (5, 0), (2, 2), (3, 4)})

    def test_without_nonessential(self):
        raw = _build_binary(nonessential=False)
        data = S._load_bytes(raw)
        self.assertEqual((data.fps, data.images_path, data.audio_path), (None, None, None))
        self.assertEqual(data.encode(), raw)
        self.assertEqual(data.key_count(), 32)
        self.assertEqual((data.attachments[1].width, data.attachments[1].height), (0.0, 0.0))
        self.assertEqual([b.extra for b in data.bones], [(False, None)] * 3)          # 没有骨骼颜色
        quad, pt, wq = data.attachments[1:4]
        self.assertEqual((quad.extra[5], wq.extra[5], pt.extra), (None, None, ()))     # 没有网格的边与 point 颜色
        self.check_thin_and_reload(data)

    def test_event_audio(self):
        raw = _build_binary(event_audio='sfx.ogg')
        data = S._load_bytes(raw)
        self.assertEqual(data.encode(), raw)
        self.assertEqual(data.event_names, ['evt'])
        self.assertEqual(data.event_values, [(5, 1.5, 'hello', 'sfx.ogg', 1.0, 0.0)])
        self.assertEqual(_find(data, 'anim', 'event', None).values, [
            b'\x00\x0a' + struct.pack('>f', 1.5) + b'\x00' + struct.pack('>2f', 1, 0),
            b'\x00\x05' + struct.pack('>f', 2.0) + b'\x01' + _string_bytes('override') + struct.pack('>2f', 0.5, 0.25)])
        self.check_thin_and_reload(data)

    def test_versions_and_bad_references(self):
        with self.assertRaises(S.SpineVersionError):
            S._load_bytes(_build_binary(version='3.7.94'))
        for key in ('img', 'pt'):
            with self.subTest(key=key):
                with self.assertRaisesRegex(S.SpineFormatError, '顶点类附件'):
                    S._load_bytes(_build_binary(deform_key=key))

    def test_corrupted_fields(self):
        p = struct.pack
        # (原字节序列, 要改的字节位置, 改成的值, 期望的错误)；原字节序列在文件中只出现一次
        cases = (
            (b'\x03\x00\x05' + p('>f', 30), 2, 7, '^未知附件类型（7）$'),                          # pt 的附件类型
            (b'\x02\x02' + p('>fI', 0, 0xFF0000FF), 0, 3, '^未知的插槽时间轴类型（3）$'),           # twoColor
            (b'\x00\x03' + p('>2f', 0, 10), 0, 4, '^未知的骨骼时间轴类型（4）$'),                   # rotate
            (b'\x02\x02' + p('>3f', 0, 0.5, 0.25), 0, 3, '^未知的路径约束时间轴类型（3）$'),         # pathMix
            (p('>f', 0.5) + b'\x03\x02' + p('>f', 1), 5, 6, '^deform 帧的偏移超出顶点数组范围$'),    # 起点 2 → 6
            (p('>f', 0.25) + b'\x01\x00\x01', 4, 3, '^drawOrder 帧的偏移数量超过插槽数量$'),
            (b'\x01\x01' + p('>3f', 5, 5, 1), 1, 9, '^带权重顶点引用了不存在的骨骼$'),              # wq 的影响骨骼
            (_string_bytes('s0') + b'\x01' + b'\xff' * 8 + b'\x01', 12, 9, '^字符串引用越界（9）$'),  # s0 的默认附件
            (p('>f', 5) + b'\x01\x00' + p('>I', 0x9B9B9BFF), 4, 9, '^未知的骨骼变换模式（9）$'),     # hand 的 transform
            (b'\x01\x00\x00\x00' + p('>7f', 0, 1, 2, 1, 1, 4, 2), 0, 0, '^skin 条目缺少名字$'),      # img 的条目键
            (b'\x01\x05\x00\x00\x00\x00\x01\x00\x01', 1, 0, '^skin 缺少名字$'),                       # alt 的名字
            (_string_bytes('s0') + b'\x01', 3, 5, '^骨骼下标越界（5）$'),                            # s0 所属骨骼
        )
        for old, offset, value, pattern in cases:
            with self.subTest(pattern=pattern):
                self.assertEqual(self.raw.count(old), 1)
                new = old[:offset] + bytes((value,)) + old[offset + 1:]
                with self.assertRaisesRegex(S.SpineFormatError, pattern):
                    S._load_bytes(self.raw.replace(old, new))
        # 字符串长度前缀写成 -1（5 字节变长整数）
        self.assertEqual(self.raw.count(b'\x05root'), 1)
        with self.assertRaisesRegex(S.SpineFormatError, '^字符串长度不合理$'):
            S._load_bytes(self.raw.replace(b'\x05root', b'\xff\xff\xff\xff\x0froot'))

    def test_truncated_and_trailing_bytes(self):
        self.check_prefixes_rejected(self.raw, step=1)
        with self.assertRaisesRegex(S.SpineFormatError, '还有 2 字节'):
            S._load_bytes(self.raw + b'\x00\x00')


# ---------------------------------------------------------------------------
# 合成二进制：其余顶点类附件、skin 的骨骼 / 约束列表、长时间轴
# ---------------------------------------------------------------------------
def _rotate_block(indices):
    """rotate 时间轴块（帧数 + 各帧）：原第 i 帧为时间 i / 60、角度 i，帧间曲线都是 linear。"""
    w = _BinWriter().varint(len(indices))
    last = len(indices) - 1
    for j, i in enumerate(indices):
        w.floats(i / 60, i)
        if j < last:
            w.curve(S.LINEAR)
    return bytes(w.buf)


def _build_vertex_binary(nonessential=True, link_skin='alt', clip_end=1, skin_bone=1, skin_ik=0):
    """合成的 3.8 二进制：其余顶点类附件、skin 的骨骼 / 约束列表与帧数超过 127 的长时间轴。

    - 骨骼：root；b1（父 root，length 10，skinRequired）；tgt（父 root，x 20）。插槽：s0、s1（都在 b1 上）。
      约束：ik1（b1 → tgt，skinRequired）。
    - default skin：s0 下 boundingbox bb、clipping clip（结束插槽为 clip_end）；s1 下带权重的 path（6 个顶点）。
    - alt skin（骨骼表 [skin_bone]、IK 约束表 [skin_ik]）：s0 下 mesh m 与 linkedmesh m2
      （父网格 m 所在的 skin 为 link_skin，None 表示 default skin；m2 不继承 deform）。
    - 动画 anim：b1 的 130 帧 rotate（帧数写成两字节变长整数）与 bb / path / m2 三条 deform。
    - nonessential 数据：images 为 'img/'，audio 写空串（编辑器在这里不会写 null，读取时空串视为没有）。
    """
    ne = nonessential
    w = _BinWriter()
    w.string('vertex-hash').string('3.8.99').floats(0, 0, 100, 100).boolean(ne)
    if ne:
        w.floats(30).string('img/').string('')
    strings = ['bb', 'clip', 'path', 'alt', 'm', 'm2', 'nope']
    ref = {name: i + 1 for i, name in enumerate(strings)}
    w.varint(len(strings))
    for text in strings:
        w.string(text)

    # 骨骼：b1 列在 alt skin 的骨骼表里，按编辑器的写法标为 skinRequired
    w.varint(3)
    for name, parent, x, length in (('root', None, 0, 0), ('b1', 0, 0, 10), ('tgt', 0, 20, 0)):
        w.string(name)
        if parent is not None:
            w.varint(parent)
        w.floats(0, x, 0, 1, 1, 0, 0, length).varint(0).boolean(name == 'b1')
        if ne:
            w.u32(0x9B9B9BFF)
    # 插槽：都在 b1 上，没有默认附件
    w.varint(2)
    for name in ('s0', 's1'):
        w.string(name).varint(1).u32(0xFFFFFFFF).u32(0xFFFFFFFF).varint(0).varint(0)
    # 约束：ik1（b1 → tgt，skinRequired）；没有 transform / path 约束
    w.varint(1).string('ik1').varint(0).boolean(True).varint(1).varint(1).varint(2)
    w.floats(1, 0).byte(1).boolean(False).boolean(False).boolean(False)
    w.varint(0).varint(0)

    # default skin（nonessential 颜色参照 3.8 运行时里各附件的默认色）
    w.varint(2)
    w.varint(0).varint(2)
    w.varint(ref['bb']).varint(0).byte(1).varint(3).boolean(False).floats(0, 0, 4, 0, 0, 4)
    if ne:
        w.u32(0x60F000FF)
    w.varint(ref['clip']).varint(0).byte(6).varint(clip_end).varint(3).boolean(False).floats(1, 1, 2, 1, 1, 2)
    if ne:
        w.u32(0xCE3A3AFF)
    w.varint(1).varint(1)
    w.varint(ref['path']).varint(0).byte(4).boolean(False).boolean(True).varint(6).boolean(True)
    for i in range(6):
        w.varint(1).varint(1).floats(i, 2 * i, 1)                    # 每个顶点只受 b1 影响
    w.floats(5, 10)                                                   # lengths：vertexCount / 3 个
    if ne:
        w.u32(0xFF7F00FF)
    # 其他 skin：alt
    w.varint(1).varint(ref['alt']).varint(1).varint(skin_bone).varint(1).varint(skin_ik).varint(0).varint(0)
    w.varint(1).varint(0).varint(2)
    w.varint(ref['m']).varint(0).byte(2).varint(0).u32(0xFFFFFFFF).varint(3)
    w.floats(0, 0, 1, 0, 0, 1).shorts(0, 1, 2).boolean(False).floats(0, 0, 6, 0, 0, 6).varint(3)
    if ne:
        w.shorts().floats(6, 6)
    w.varint(ref['m2']).varint(0).byte(3).varint(0).u32(0xFFFFFFFF)
    w.varint(0 if link_skin is None else ref[link_skin]).varint(ref['m']).boolean(False)
    if ne:
        w.floats(6, 6)
    w.varint(0)                                                       # 没有事件

    # 动画
    w.varint(1).string('anim')
    w.varint(0)                                                       # 没有插槽时间轴
    w.varint(1).varint(1).varint(1).byte(0)                           # b1 的 rotate
    w.buf += _rotate_block(range(130))
    w.varint(0).varint(0).varint(0)                                   # 没有 ik / transform / path 时间轴
    w.varint(2)
    w.varint(0).varint(2)
    w.varint(0).varint(1).varint(ref['bb']).varint(2)
    w.floats(0).varint(0).curve(S.LINEAR)
    w.floats(1).varint(2).varint(4).floats(1, 2)                     # 从下标 4 开始写 2 个分量
    w.varint(1).varint(1).varint(ref['path']).varint(2)
    w.floats(0).varint(0).curve(S.STEPPED)
    w.floats(1).varint(12).varint(0).floats(*range(12))
    w.varint(1).varint(1)
    w.varint(0).varint(1).varint(ref['m2']).varint(1)
    w.floats(0.5).varint(1).varint(5).floats(7)
    w.varint(0).varint(0)                                             # 没有 drawOrder / event
    return bytes(w.buf)


class VertexAttachmentBinaryTest(_DataAssertions, unittest.TestCase):
    """合成的 3.8 二进制：boundingbox / clipping / 带权重 path、skin 的骨骼与约束列表、130 帧的长时间轴。"""

    def setUp(self):
        self.raw = _build_vertex_binary()
        self.data = S._load_bytes(self.raw)

    def test_roundtrip_and_structure(self):
        d = self.data
        self.assertEqual(d.encode(), self.raw)
        self.assertEqual((d.format, d.version, d.fps, d.images_path, d.audio_path),
                         ('binary', '3.8.99', 30.0, 'img/', None))           # 空的 audio 读作 None
        self.assertEqual([(b.name, b.parent, b.x, b.length) for b in d.bones],
                         [('root', -1, 0.0, 0.0), ('b1', 0, 0.0, 10.0), ('tgt', 0, 20.0, 0.0)])
        self.assertEqual(d.slots, [S.Slot('s0', 1), S.Slot('s1', 1)])
        self.assertEqual(d.constraints, [S.Constraint('ik', 'ik1', (1,), 2)])
        self.assertEqual(d.skins, ['default', 'alt'])
        self.assertEqual([(a.skin, a.slot, a.key, a.type, a.vertex_count) for a in d.attachments], [
            (0, 0, 'bb', 'boundingbox', 3), (0, 0, 'clip', 'clipping', 3), (0, 1, 'path', 'path', 6),
            (1, 0, 'm', 'mesh', 3), (1, 0, 'm2', 'linkedmesh', 3)])
        m, m2 = d.attachments[3:]
        self.assertIs(m2.source, m)
        self.assertIs(m2.geometry, m.geometry)
        self.assertEqual((m2.parent_skin, m2.parent_key, m2.inherit_deform), ('alt', 'm', False))
        self.assertEqual((m.width, m.height, m2.width, m2.height), (6.0, 6.0, 6.0, 6.0))
        self.assertEqual(d.key_count(), 135)
        self.assertEqual(d.animations[0].duration, _f32(129 / 60)[0])

    def test_setup_extras(self):
        d, white = self.data, 0xFFFFFFFF
        self.assertEqual([b.extra for b in d.bones], [(False, 0x9B9B9BFF), (True, 0x9B9B9BFF), (False, 0x9B9B9BFF)])
        self.assertEqual(d.constraints[0].extra, (True, 1.0, 0.0, 1, False, False, False))
        self.assertEqual([a.extra for a in d.attachments], [
            (0x60F000FF,),                                                   # boundingbox：编辑器颜色
            ('s1', 0xCE3A3AFF),                                              # clipping：结束插槽名、编辑器颜色
            (False, True, (5.0, 10.0), 0xFF7F00FF),                          # path：closed、constantSpeed、各段长度
            ('m', white, (0.0, 0.0, 1.0, 0.0, 0.0, 1.0), struct.pack('>3h', 0, 1, 2), 3, b''),
            ('m2', white)])
        self.assertEqual(d.skin_members, {'alt': (('b1',), (('ik', 'ik1'),))})
        self.assertEqual(d.event_values, [])

    def test_geometry_and_point_sets(self):
        d = self.data
        bb = d.deform_geometry((0, 0, 'bb'))
        self.assertEqual((bb.slot, bb.bone, bb.weighted, bb.vertex_count, bb.deform_length), (0, 1, False, 3, 6))
        self.assertEqual(bb.points.tolist(), [[0, 0], [4, 0], [0, 4]])
        clip = d.deform_geometry((0, 0, 'clip'))
        self.assertIs(clip.source, clip.attachment)
        self.assertEqual(clip.points.tolist(), [[1, 1], [2, 1], [1, 2]])
        path = d.deform_geometry((0, 1, 'path'))
        self.assertEqual((path.slot, path.bone, path.weighted, path.vertex_count, path.deform_length),
                         (1, 1, True, 6, 12))
        self.assertEqual(path.inf_vertex.tolist(), list(range(6)))
        self.assertEqual(path.inf_bone.tolist(), [1] * 6)
        self.assertEqual(path.inf_xy.tolist(), [[i, 2 * i] for i in range(6)])
        self.assertEqual(path.inf_w.tolist(), [1] * 6)
        m2 = d.deform_geometry(_find(d, 'anim', 'deform', (1, 0, 'm2')))
        self.assertEqual((m2.attachment.key, m2.source.key, m2.vertex_count, m2.deform_length), ('m2', 'm', 3, 6))
        self.assertEqual(m2.points.tolist(), [[0, 0], [6, 0], [0, 6]])
        sets = d.bone_point_sets()
        self.assertEqual(len(sets), 3)
        self.assertEqual(set(map(tuple, sets[0].tolist())), {(0, 0)})
        self.assertEqual(sets[1].shape, (13, 2))
        self.assertEqual(set(map(tuple, sets[1].tolist())), {
            (0, 0), (10, 0), (4, 0), (0, 4), (1, 1), (2, 1), (1, 2), (6, 0), (0, 6),
            (2, 4), (3, 6), (4, 8), (5, 10)})
        self.assertEqual(set(map(tuple, sets[2].tolist())), {(0, 0)})

    def test_channels(self):
        chans = self.data.animations[0].channels
        self.assertEqual([(c.kind, c.target, len(c)) for c in chans], [
            ('rotate', 1, 130), ('deform', (0, 0, 'bb'), 2), ('deform', (0, 1, 'path'), 2),
            ('deform', (1, 0, 'm2'), 1)])
        rotate, bb, path, m2 = chans
        self.assertEqual(rotate.times.tolist(), list(_f32(*(i / 60 for i in range(130)))))
        self.assertEqual(rotate.values.tolist(), [[i] for i in range(130)])
        self.assertEqual(rotate.curves, [S.LINEAR] * 129 + [None])
        self.assertEqual(bb.values.tolist(), [[0] * 6, [0, 0, 0, 0, 1, 2]])
        self.assertEqual(bb.curves, [S.LINEAR, None])
        self.assertEqual(path.values.tolist(), [[0] * 12, list(range(12))])  # 带权重：长度为影响数 × 2
        self.assertEqual(path.curves, [S.STEPPED, None])
        self.assertEqual((m2.times.tolist(), m2.values.tolist(), m2.curves), ([0.5], [[0, 0, 0, 0, 0, 7]], [None]))

    def test_long_timeline_frame_count(self):
        old = _rotate_block(range(130))
        self.assertEqual(old[:2], b'\x82\x01')                        # 130 帧：两字节变长整数
        self.assertEqual(self.raw.count(old), 1)
        # 删帧后剩 129 / 128 帧（仍是两字节）或 127 帧（变成一字节），整块按新帧数重写
        for size, head in ((129, b'\x81\x01'), (128, b'\x80\x01'), (127, b'\x7f')):
            with self.subTest(size=size):
                data = S._load_bytes(self.raw)
                indices = list(range(size - 1)) + [129]
                rotate = _find(data, 'anim', 'rotate', 1)
                self.assertTrue(rotate.commit([(i, S.LINEAR) for i in indices[:-1]] + [(129, None)]))
                new = _rotate_block(indices)
                self.assertEqual(new[:len(head) + 4], head + struct.pack('>f', 0))   # 帧数之后紧跟第 0 帧的时间
                out = data.encode()
                self.assertEqual(out, self.raw.replace(old, new))
                again = S._load_bytes(out)
                self.assertEqual(again.key_count(), 5 + size)
                self.assertSameAnimations(data, again)

    def test_full_commit_and_thin_reload(self):
        self.check_full_commit(self.data, self.raw)
        again = self.check_thin_and_reload(self.data)
        self.assertEqual(len(_find(again, 'anim', 'rotate', 1)), 66)  # 保留第 0, 2, …, 128 帧与第 129 帧

    def test_without_nonessential(self):
        raw = _build_vertex_binary(nonessential=False)
        data = S._load_bytes(raw)
        self.assertEqual((data.fps, data.images_path, data.audio_path), (None, None, None))
        self.assertEqual(data.encode(), raw)
        self.assertEqual(data.key_count(), 135)
        self.assertEqual([(a.width, a.height) for a in data.attachments[3:]], [(0.0, 0.0)] * 2)
        self.assertEqual([a.extra for a in data.attachments[:3]], [(), ('s1',), (False, True, (5.0, 10.0))])
        self.assertIsNone(data.attachments[3].extra[5])
        self.check_thin_and_reload(data)

    def test_bad_references(self):
        cases = (
            (dict(link_skin='nope'), '^找不到 skin：nope$'),
            (dict(link_skin=None), '^找不到 linkedmesh 的父网格：m$'),       # default skin 的 s0 下没有 m
            (dict(clip_end=2), '^插槽下标越界（2）$'),
            (dict(skin_bone=3), '^骨骼下标越界（3）$'),
            (dict(skin_ik=1), '^约束下标越界（1）$'),
        )
        for kwargs, pattern in cases:
            with self.subTest(**kwargs):
                with self.assertRaisesRegex(S.SpineFormatError, pattern):
                    S._load_bytes(_build_vertex_binary(**kwargs))

    def test_truncated(self):
        self.check_prefixes_rejected(self.raw, step=3)


# ---------------------------------------------------------------------------
# 二进制头部的图片 / 音频目录：空串改成 ./
# ---------------------------------------------------------------------------
def _paths_head(images='', audio='', nonessential=True, version='3.8.99'):
    """只有头部的 3.8 二进制，后接 b'TAIL'。

    依次写 hash、版本、x / y / width / height、nonessential；nonessential 为 True 时再写 fps 与
    图片 / 音频目录（None 写成 null）。
    """
    w = _BinWriter().string('paths-hash').string(version).floats(0, 0, 100, 100).boolean(nonessential)
    if nonessential:
        w.floats(30).string(images).string(audio)
    return bytes(w.buf) + b'TAIL'


class FillEmptyBinaryPathsTest(unittest.TestCase):
    """fill_empty_binary_paths：只改头部里为空串的图片 / 音频目录，其余字节原样保留。"""

    def test_both_empty(self):
        raw = _paths_head('', '')
        filled, changed = S.fill_empty_binary_paths(raw)
        self.assertEqual(changed, ('images', 'audio'))
        self.assertEqual(filled, _paths_head('./', './'))
        self.assertTrue(filled.endswith(b'TAIL'))
        # bytearray 输入同样返回 bytes；处理过的数据再处理一次不再改动
        again = S.fill_empty_binary_paths(bytearray(raw))
        self.assertIsInstance(again[0], bytes)
        self.assertEqual(again, (filled, changed))
        self.assertEqual(S.fill_empty_binary_paths(filled), (filled, ()))

    def test_only_one_empty(self):
        cases = (
            (('../images/', ''), ('../images/', './'), ('audio',)),
            (('', 'C:/audio'), ('./', 'C:/audio'), ('images',)),
            ((None, ''), (None, './'), ('audio',)),          # null 不动，只改空串
            (('', None), ('./', None), ('images',)),
        )
        for before, after, names in cases:
            with self.subTest(before=before):
                self.assertEqual(S.fill_empty_binary_paths(_paths_head(*before)), (_paths_head(*after), names))

    def test_unchanged(self):
        for raw in (_paths_head('a/', 'b/'), _paths_head(None, None), _paths_head(nonessential=False),
                    _boundary_skel(), _build_binary(nonessential=False)):
            with self.subTest(raw=raw[:24]):
                self.assertEqual(S.fill_empty_binary_paths(raw), (raw, ()))

    def test_custom_value(self):
        # 长度前缀按 UTF-8 字节数写：中文路径；200 多字节的长路径前缀占两个字节
        for value in ('./图片/', './' + 'a' * 200 + '/'):
            with self.subTest(value=value[:8]):
                result = S.fill_empty_binary_paths(_paths_head('', 'x'), value=value)
                self.assertEqual(result, (_paths_head(value, 'x'), ('images',)))

    def test_json_unchanged(self):
        for raw in (_json_doc({'spine': '3.8.99', 'images': '', 'audio': ''}), _boundary_json(),
                    b'\xef\xbb\xbf  {"skeleton": {}}'):
            with self.subTest(raw=raw[:24]):
                self.assertEqual(S.fill_empty_binary_paths(raw), (raw, ()))

    def test_bad_header(self):
        for raw in (b'', b'\x07garbage', b'hello world'):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(S.SpineFormatError, '^无法识别的 Spine 文件$'):
                    S.fill_empty_binary_paths(raw)
        # 头部的任意前缀都按格式错误处理，不会当成版本不符，也不会漏出其他异常
        head = _paths_head('', '')[:-4]
        for size in range(len(head)):
            with self.subTest(size=size):
                with self.assertRaises(S.SpineFormatError) as ctx:
                    S.fill_empty_binary_paths(head[:size])
                self.assertNotIsInstance(ctx.exception, S.SpineVersionError)

    def test_version_error(self):
        for raw, version in ((_V4_SKEL, '4.1.23'), (_V37_SKEL, '3.7.94')):
            with self.subTest(version=version):
                with self.assertRaises(S.SpineVersionError) as ctx:
                    S.fill_empty_binary_paths(raw)
                self.assertEqual(ctx.exception.version, version)

    def test_synthetic_skeleton(self):
        raw = _build_binary()
        before = S._load_bytes(raw)
        filled, changed = S.fill_empty_binary_paths(raw)
        self.assertEqual(changed, ('images',))
        self.assertEqual(len(filled), len(raw) + 2)         # 空串 1 字节 → "./" 3 字节
        after = S._load_bytes(filled)
        self.assertEqual((before.images_path, after.images_path, after.audio_path), (None, './', './audio/'))
        self.assertEqual(after.key_count(), before.key_count())
        self.assertEqual(after.encode(), filled)


# ---------------------------------------------------------------------------
# 内嵌测试数据（base64，保持原文件逐字节不变）
# ---------------------------------------------------------------------------
#: 功能边界.json：Spine 3.8.84 美化格式 JSON（3 672 字节）
_BOUNDARY_JSON_B64 = (
    'ewoic2tlbGV0b24iOiB7ICJoYXNoIjogIkRaeVBlbGFMekhmMlZWOUZkRkRrWkROZzcxMCIsICJzcGluZSI6ICIzLjguODQiLCAi'
    'ZnBzIjogNjAsICJpbWFnZXMiOiAiLi4vaW1hZ2UvIiwgImF1ZGlvIjogIkM6L1VzZXJzL2hlY2h1bi9BcHBEYXRhL0xvY2FsL1By'
    'b2dyYW1zL3NwaW5lLWJha2VyL2VkaXRvci10ZXN0LWIyZ1Q1Ry9hdWRpbyIgfSwKImJvbmVzIjogWwoJeyAibmFtZSI6ICJyb290'
    'IiB9LAoJeyAibmFtZSI6ICJ0YWlsIiwgInBhcmVudCI6ICJyb290IiwgImxlbmd0aCI6IDUwLCAieCI6IDQwIH0KXSwKInNsb3Rz'
    'IjogWwoJeyAibmFtZSI6ICJmcm9udCIsICJib25lIjogInRhaWwiLCAiYXR0YWNobWVudCI6ICJjYXJkIiB9LAoJeyAibmFtZSI6'
    'ICJtZXNoIiwgImJvbmUiOiAidGFpbCIsICJhdHRhY2htZW50IjogInRyaWFuZ2xlIiB9LAoJeyAibmFtZSI6ICJiYWNrIiwgImJv'
    'bmUiOiAicm9vdCIsICJhdHRhY2htZW50IjogImJhbm5lciIgfQpdLAoic2tpbnMiOiBbCgl7CgkJIm5hbWUiOiAiZGVmYXVsdCIs'
    'CgkJImF0dGFjaG1lbnRzIjogewoJCQkiYmFjayI6IHsKCQkJCSJiYW5uZXIiOiB7ICJwYXRoIjogIumAj+aYjue0oOadkCIsICJj'
    'b2xvciI6ICJmZmRkY2NmZiIsICJyb3RhdGlvbiI6IDE1LCAid2lkdGgiOiAyLCAiaGVpZ2h0IjogMSB9CgkJCX0KCQl9Cgl9LAoJ'
    'ewoJCSJuYW1lIjogIuWfuuehgCIsCgkJImF0dGFjaG1lbnRzIjogewoJCQkiZnJvbnQiOiB7CgkJCQkiYWx0ZXJuYXRlIjogewoJ'
    'CQkJCSJuYW1lIjogIuWfuuehgC9hbHRlcm5hdGUiLAoJCQkJCSJwYXRoIjogIumAj+aYjue0oOadkCIsCgkJCQkJImNvbG9yIjog'
    'ImZmZGRjY2ZmIiwKCQkJCQkieCI6IDQsCgkJCQkJInJvdGF0aW9uIjogMTUsCgkJCQkJIndpZHRoIjogMiwKCQkJCQkiaGVpZ2h0'
    'IjogMQoJCQkJfSwKCQkJCSJjYXJkIjogeyAibmFtZSI6ICLln7rnoYAvY2FyZCIsICJwYXRoIjogIumAj+aYjue0oOadkCIsICJj'
    'b2xvciI6ICJmZmRkY2NmZiIsICJyb3RhdGlvbiI6IDE1LCAid2lkdGgiOiAyLCAiaGVpZ2h0IjogMSB9CgkJCX0sCgkJCSJtZXNo'
    'IjogewoJCQkJInRyaWFuZ2xlIjogewoJCQkJCSJuYW1lIjogIuWfuuehgC90cmlhbmdsZSIsCgkJCQkJInR5cGUiOiAibWVzaCIs'
    'CgkJCQkJInBhdGgiOiAi6YCP5piO57Sg5p2QIiwKCQkJCQkidXZzIjogWyAwLCAwLCAxLCAwLCAwLCAxIF0sCgkJCQkJInRyaWFu'
    'Z2xlcyI6IFsgMCwgMSwgMiBdLAoJCQkJCSJ2ZXJ0aWNlcyI6IFsgMSwgMSwgMCwgMCwgMSwgMSwgMSwgMjAsIDAsIDEsIDEsIDEs'
    'IDAsIDIwLCAxIF0sCgkJCQkJImh1bGwiOiAzLAoJCQkJCSJlZGdlcyI6IFsgMCwgNCwgMCwgMiwgMiwgNCBdLAoJCQkJCSJ3aWR0'
    'aCI6IDIsCgkJCQkJImhlaWdodCI6IDEKCQkJCX0KCQkJfQoJCX0KCX0sCgl7CgkJIm5hbWUiOiAi5aSP5a2jIiwKCQkiYXR0YWNo'
    'bWVudHMiOiB7CgkJCSJmcm9udCI6IHsKCQkJCSJhbHRlcm5hdGUiOiB7CgkJCQkJIm5hbWUiOiAi5aSP5a2jL2FsdGVybmF0ZSIs'
    'CgkJCQkJInBhdGgiOiAi6YCP5piO57Sg5p2QIiwKCQkJCQkiY29sb3IiOiAiZmZkZGNjZmYiLAoJCQkJCSJ4IjogLTQsCgkJCQkJ'
    'InJvdGF0aW9uIjogMTUsCgkJCQkJIndpZHRoIjogMiwKCQkJCQkiaGVpZ2h0IjogMQoJCQkJfSwKCQkJCSJjYXJkIjogeyAibmFt'
    'ZSI6ICLlpI/lraMvY2FyZCIsICJwYXRoIjogIumAj+aYjue0oOadkCIsICJjb2xvciI6ICJmZmRkY2NmZiIsICJyb3RhdGlvbiI6'
    'IDE1LCAid2lkdGgiOiAyLCAiaGVpZ2h0IjogMSB9CgkJCX0sCgkJCSJtZXNoIjogewoJCQkJInRyaWFuZ2xlIjogewoJCQkJCSJu'
    'YW1lIjogIuWkj+Wtoy90cmlhbmdsZSIsCgkJCQkJInR5cGUiOiAibWVzaCIsCgkJCQkJInBhdGgiOiAi6YCP5piO57Sg5p2QIiwK'
    'CQkJCQkiY29sb3IiOiAiODhmZmZmZmYiLAoJCQkJCSJ1dnMiOiBbIDAsIDAsIDEsIDAsIDAsIDEgXSwKCQkJCQkidHJpYW5nbGVz'
    'IjogWyAwLCAxLCAyIF0sCgkJCQkJInZlcnRpY2VzIjogWyAxLCAxLCAwLCAwLCAxLCAxLCAxLCAyMCwgMCwgMSwgMSwgMSwgMCwg'
    'MjAsIDEgXSwKCQkJCQkiaHVsbCI6IDMsCgkJCQkJImVkZ2VzIjogWyAwLCA0LCAwLCAyLCAyLCA0IF0sCgkJCQkJIndpZHRoIjog'
    'MiwKCQkJCQkiaGVpZ2h0IjogMQoJCQkJfQoJCQl9CgkJfQoJfQpdLAoiZXZlbnRzIjogewoJInNpZ25hbCI6IHsgImludCI6IDcs'
    'ICJmbG9hdCI6IDEuMjUsICJzdHJpbmciOiAi6buY6K6k5Y+C5pWwIiB9LAoJInVudXNlZCI6IHsgImludCI6IC0yLCAiZmxvYXQi'
    'OiAtMC41LCAic3RyaW5nIjogIuacquinpuWPkeS6i+S7tiIgfQp9LAoiYW5pbWF0aW9ucyI6IHsKCSJlbXB0eSI6IHsKCQkiYm9u'
    'ZXMiOiB7CgkJCSJyb290IjogewoJCQkJInJvdGF0ZSI6IFsKCQkJCQl7fQoJCQkJXQoJCQl9CgkJfQoJfSwKCSJtb3ZlIjogewoJ'
    'CSJzbG90cyI6IHsKCQkJImZyb250IjogewoJCQkJImF0dGFjaG1lbnQiOiBbCgkJCQkJeyAibmFtZSI6ICJjYXJkIiB9LAoJCQkJ'
    'CXsgInRpbWUiOiAwLjcxNywgIm5hbWUiOiAiYWx0ZXJuYXRlIiB9LAoJCQkJCXsgInRpbWUiOiAxLjIxNywgIm5hbWUiOiBudWxs'
    'IH0sCgkJCQkJeyAidGltZSI6IDEuNTE3LCAibmFtZSI6ICJjYXJkIiB9CgkJCQldCgkJCX0KCQl9LAoJCSJib25lcyI6IHsKCQkJ'
    'InRhaWwiOiB7CgkJCQkicm90YXRlIjogWwoJCQkJCXsgImN1cnZlIjogMC4wNSwgImMyIjogMS45MywgImMzIjogMC4yNiwgImM0'
    'IjogMC41OSB9LAoJCQkJCXsgInRpbWUiOiA0LCAiYW5nbGUiOiAtMC44NyB9CgkJCQldLAoJCQkJInRyYW5zbGF0ZSI6IFsKCQkJ'
    'CQl7ICJjdXJ2ZSI6ICJzdGVwcGVkIiB9LAoJCQkJCXsgInRpbWUiOiA0IH0KCQkJCV0sCgkJCQkic2NhbGUiOiBbCgkJCQkJeyAi'
    'Y3VydmUiOiAic3RlcHBlZCIgfSwKCQkJCQl7ICJ0aW1lIjogNCB9CgkJCQldLAoJCQkJInNoZWFyIjogWwoJCQkJCXsgImN1cnZl'
    'IjogInN0ZXBwZWQiIH0sCgkJCQkJeyAidGltZSI6IDQgfQoJCQkJXQoJCQl9LAoJCQkicm9vdCI6IHsKCQkJCSJ0cmFuc2xhdGUi'
    'OiBbCgkJCQkJeyAiY3VydmUiOiAwLjMzMywgImMyIjogMC4zMywgImMzIjogMC42NjcsICJjNCI6IDAuNjcgfSwKCQkJCQl7ICJ0'
    'aW1lIjogMSwgIngiOiA4MCwgImN1cnZlIjogMC4zMzMsICJjMiI6IDAuMzMsICJjMyI6IDAuNjY3LCAiYzQiOiAwLjY3IH0sCgkJ'
    'CQkJeyAidGltZSI6IDIsICJ4IjogLTMwLCAiY3VydmUiOiAwLjMzMywgImMyIjogMC4zMywgImMzIjogMC42NjcsICJjNCI6IDAu'
    'NjcgfSwKCQkJCQl7ICJ0aW1lIjogNCB9CgkJCQldCgkJCX0KCQl9LAoJCSJkcmF3T3JkZXIiOiBbCgkJCXsKCQkJCSJ0aW1lIjog'
    'MC4yMzMsCgkJCQkib2Zmc2V0cyI6IFsKCQkJCQl7ICJzbG90IjogImZyb250IiwgIm9mZnNldCI6IDIgfQoJCQkJXQoJCQl9LAoJ'
    'CQl7ICJ0aW1lIjogMi4wMTcgfQoJCV0sCgkJImV2ZW50cyI6IFsKCQkJeyAibmFtZSI6ICJzaWduYWwiIH0sCgkJCXsgInRpbWUi'
    'OiAxLjMzMywgIm5hbWUiOiAic2lnbmFsIiwgImludCI6IC0zLCAiZmxvYXQiOiAyLjUsICJzdHJpbmciOiAi5pi+5byP5Y+C5pWw'
    'IiB9LAoJCQl7ICJ0aW1lIjogMS4zMzMsICJuYW1lIjogInNpZ25hbCIsICJpbnQiOiA5LCAiZmxvYXQiOiAtMS41LCAic3RyaW5n'
    'IjogIuWQjOW4p+esrOS6jOS6i+S7tiIgfSwKCQkJeyAidGltZSI6IDQsICJuYW1lIjogInNpZ25hbCIgfQoJCV0KCX0KfQp9'
)

#: 功能边界.skel：同一骨架的 3.8.84 二进制（1 355 字节）
_BOUNDARY_SKEL_B64 = (
    'HERaeVBlbGFMekhmMlZWOUZkRkRrWkROZzcxMAczLjguODQAAAAAAAAAAAAAAAAAAAAAAUJwAAAKLi4vaW1hZ2UvTEM6L1VzZXJz'
    'L2hlY2h1bi9BcHBEYXRhL0xvY2FsL1Byb2dyYW1zL3NwaW5lLWJha2VyL2VkaXRvci10ZXN0LWIyZ1Q1Ry9hdWRpbxUKYWx0ZXJu'
    'YXRlB2Jhbm5lcg3pgI/mmI7ntKDmnZAFY2FyZAl0cmlhbmdsZRHln7rnoYAvYWx0ZXJuYXRlDemAj+aYjue0oOadkAzln7rnoYAv'
    'Y2FyZA3pgI/mmI7ntKDmnZAQ5Z+656GAL3RyaWFuZ2xlDemAj+aYjue0oOadkBHlpI/lraMvYWx0ZXJuYXRlDemAj+aYjue0oOad'
    'kAzlpI/lraMvY2FyZA3pgI/mmI7ntKDmnZAQ5aSP5a2jL3RyaWFuZ2xlDemAj+aYjue0oOadkAfln7rnoYAH5aSP5a2jB3NpZ25h'
    'bAd1bnVzZWQCBXJvb3QAAAAAAAAAAAAAAAA/gAAAP4AAAAAAAAAAAAAAAAAAAAAAm5ub/wV0YWlsAAAAAABCIAAAAAAAAD+AAAA/'
    'gAAAAAAAAAAAAABCSAAAAACbm5v/AwZmcm9udAH//////////wQABW1lc2gB//////////8FAAViYWNrAP//////////AgAAAAAB'
    'AgECAAARQXAAAAAAAAAAAAAAP4AAAD+AAABAAAAAP4AAAP/dzP8CEgAAAAACAAIBBgARQXAAAECAAAAAAAAAP4AAAD+AAABAAAAA'
    'P4AAAP/dzP8ECAARQXAAAAAAAAAAAAAAP4AAAD+AAABAAAAAP4AAAP/dzP8BAQUKAhH/////AwAAAAAAAAAAP4AAAAAAAAAAAAAA'
    'P4AAAAMAAAABAAIBAQEAAAAAAAAAAD+AAAABAUGgAAAAAAAAP4AAAAEBAAAAAEGgAAA/gAAAAwYAAAAEAAAAAgACAARAAAAAP4AA'
    'ABMAAAAAAgACAQwAEUFwAADAgAAAAAAAAD+AAAA/gAAAQAAAAD+AAAD/3cz/BA4AEUFwAAAAAAAAAAAAAD+AAAA/gAAAQAAAAD+A'
    'AAD/3cz/AQEFEAIRiP///wMAAAAAAAAAAD+AAAAAAAAAAAAAAD+AAAADAAAAAQACAQEBAAAAAAAAAAA/gAAAAQFBoAAAAAAAAD+A'
    'AAABAQAAAABBoAAAP4AAAAMGAAAABAAAAAIAAgAEQAAAAD+AAAACFA4/oAAADem7mOiupOWPguaVsAAVA78AAAAQ5pyq6Kem5Y+R'
    '5LqL5Lu2AAIGZW1wdHkAAQABAAEAAAAAAAAAAAAAAAAAAAVtb3ZlAQABAAQAAAAABD83jVABP5vGqQA/wi0OBAIBBAACAAAAAAAA'
    'AAACPUzMzT/3JVg+hR64PxY54UCAAAC/Xs+WAQIAAAAAAAAAAAAAAAABQIAAAAAAAAAAAAAAAgIAAAAAP4AAAD+AAAABQIAAAD+A'
    'AAA/gAAAAwIAAAAAAAAAAAAAAAABQIAAAAAAAAAwKKcAAAEBBAAAAAAAAAAAAAAAAAI+qqqrPqqqqz8qqqs/KqqrP4AAAEKgAAAA'
    'AAAAAj6qqqs+qqqrPyqqqz8qqqtAAAAAwfAAAAAAAAACPqqqqz6qqqs/KqqrPyqqq0CAAAAAAAAAAAAAAAAAAAACPm6XjQEAAkAB'
    'FocABAAAAAAADj+gAAAAP6qfvgAFQCAAAAEN5pi+5byP5Y+C5pWwP6qfvgASv8AAAAET5ZCM5bin56ys5LqM5LqL5Lu2QIAAAAAO'
    'P6AAAAA='
)

#: simple.skel：两根骨骼的 3.8.84 二进制（444 字节）
_SIMPLE_SKEL_B64 = (
    'HG10TjdLaGpWcldhVGRyN3AzUk0zMWFTWGE2awczLjguODQAAAAAAAAAAAAAAAAAAAAAAUJwAAAKLi4vaW1hZ2UvTEM6L1VzZXJz'
    'L2hlY2h1bi9BcHBEYXRhL0xvY2FsL1Byb2dyYW1zL3NwaW5lLWJha2VyL2VkaXRvci10ZXN0LWIyZ1Q1Ry9hdWRpbwACBXJvb3QA'
    'AAAAAAAAAAAAAAA/gAAAP4AAAAAAAAAAAAAAAAAAAAAAm5ub/wV0YWlsAAAAAABCIAAAAAAAAD+AAAA/gAAAAAAAAAAAAABCSAAA'
    'AACbm5v/AAAAAAAAAAEFbW92ZQACAAEBAwAAAAAAAAAAAAAAAAI+qqqrPqqqqz8qqqs/KqqrPwAAAEKgAAAAAAAAAj6qqqs+qqqr'
    'Pyqqqz8qqqs/gAAAAAAAAAAAAAABBAACAAAAAAAAAAACPqqqq0A+uxM/KqqrPknqEz+AAAC/QkkpAQIAAAAAAAAAAAAAAAABP4AA'
    'AAAAAAAAAAAAAgIAAAAAP4AAAD+AAAABP4AAAD+AAAA/gAAAAwIAAAAAAAAAAAAAAAABP4AAAAAAAAAwAD0AAAAAAAAA'
)


if __name__ == '__main__':
    unittest.main()
