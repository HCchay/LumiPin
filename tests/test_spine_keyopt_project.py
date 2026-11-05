# -*- coding: utf-8 -*-
"""spine_keyopt_project（精简 Spine 3.8 .spine 工程）的单元测试。

运行：在 pixpin_clone/tests 目录下执行 ``python -m unittest test_spine_keyopt_project -v``。

不调用真实的 Spine：FakeSpine 替换 _run_cli，按命令行参数在临时目录里模拟“工程 → 骨架文件夹”的导出与
“骨架文件夹 → 工程”的导入。测试用的 .spine 是 raw deflate 压缩的“2 字节占位 + 版本号 + 换行 + JSON
（骨架名 → base64 骨架数据）”，只有开头的版本号与真实工程一致，足够版本嗅探使用。
_run_cli 本身另用真实子进程（python -c）测试日志、退出码、取消与时限。

覆盖范围：
- 端到端：发布位置与命名、重名与改名竞争、取消、超时、复核不一致、图片 / 音频目录提示、Spine 没写出工程、
  部分 / 全部骨架读不了、读写出错、失败日志的保留与数量上限、引擎取消与进度、编辑器版本回退、工程版本不支持、
  批次参数校验与进度回调；
- 单元：_Budget、日志错误识别、_run_cli、版本选择与嗅探、run_spine_batch 分流、
  语义比对（含 setup 数据与网格三角形顺序）、复核、头部提示、Spine.com 查找、环境检查、空目录填充、
  导出目录检查、发布与改名重试、临时目录清理。
"""
import base64
import dataclasses
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS))

import spine38_format as fmt  # noqa: E402
import spine_keyopt  # noqa: E402
import spine_keyopt_engine as engine  # noqa: E402
import spine_keyopt_project as P  # noqa: E402
from spine_bake import BakeBatchResult, BakeFileResult, BakeOptions  # noqa: E402
from spine_keyopt import KeyoptBatchResult, KeyoptFileResult  # noqa: E402
from test_spine38_format import _BinWriter, _build_binary  # noqa: E402

DATA_DIRECTORY = Path('C:/LumiPin-data')
#: 带权重网格 wq 的影响重排：交换顶点 1 的两个影响（模拟 Spine 导入时调整同一顶点内影响的顺序）
PERM = [0, 2, 1, 3]
CONSTRAINT_KINDS = ('ik', 'transform', 'pathPosition', 'pathSpacing', 'pathMix')
#: redundant_binary() 精简成功时的明细行
PET_DETAIL = 'pet：帧 11→2 · 0.00 px · 颜色 0.00/255'


# ---------------------------------------------------------------------------
# 测试数据
# ---------------------------------------------------------------------------
def redundant_binary(hash='keyopt-project', version='3.8.99', frames=11, images='', audio=''):
    """最小的 3.8 二进制骨架：骨骼 root / arm，动画 walk 只有 arm 的一条线性 rotate（frames 帧，0 → 30 度）。

    中间帧都落在直线上，精简后只剩首尾 2 帧；images / audio 为 None 时写成 null 字符串。
    """
    w = _BinWriter()
    w.string(hash).string(version).floats(0, 0, 100, 100).boolean(True)
    w.floats(30).string(images).string(audio)
    w.varint(0)                                   # 字符串表
    w.varint(2)                                   # 骨骼
    w.string('root').floats(0, 0, 0, 1, 1, 0, 0, 0).varint(0).boolean(False).u32(0x9B9B9BFF)
    w.string('arm').varint(0).floats(0, 0, 0, 1, 1, 0, 0, 100).varint(0).boolean(False).u32(0x9B9B9BFF)
    w.varint(0)                                   # 插槽
    w.varint(0).varint(0).varint(0)               # ik / transform / path
    w.varint(0)                                   # default skin（没有）
    w.varint(0)                                   # 其他 skin
    w.varint(0)                                   # 事件
    w.varint(1).string('walk')
    w.varint(0)                                   # 插槽时间轴
    w.varint(1).varint(1).varint(1).byte(0).varint(frames)
    for i in range(frames):
        t = i/(frames-1)
        w.floats(t, 30*t)
        if i < frames-1:
            w.curve(fmt.LINEAR)
    for _ in range(6):                            # ik / transform / path / deform / drawOrder / event
        w.varint(0)
    return bytes(w.buf)


def deflate(raw):
    """raw deflate（不带 zlib 头），与 .spine 工程的压缩方式相同。"""
    stream = zlib.compressobj(9, zlib.DEFLATED, -15)
    return stream.compress(raw)+stream.flush()


def write_project(path, skeletons, version='3.8.99'):
    """写出测试用工程（骨架名 → 二进制骨架数据），返回 Path。"""
    body = json.dumps({name: base64.b64encode(raw).decode('ascii') for name, raw in skeletons.items()})
    path = Path(path)
    path.write_bytes(deflate(b'\0\0'+version.encode('ascii')+b'\n'+body.encode('utf-8')))
    return path


def read_project(path):
    """读回测试用工程，返回 (版本, {骨架名: 二进制骨架数据})。"""
    data = zlib.decompress(Path(path).read_bytes(), -15)[2:]
    version, _, body = data.partition(b'\n')
    return version.decode('ascii'), {name: base64.b64decode(text) for name, text in json.loads(body).items()}


def with_dirs(raw, images, audio):
    """把二进制头部（须含 nonessential 数据）的图片 / 音频目录换成给定值。"""
    _, pos = fmt._binary_header(raw)
    reader = fmt._Reader(raw, pos)
    reader.floats(4)
    reader.boolean()
    reader.float32()
    start = reader.pos
    reader.string()
    reader.string()
    return raw[:start]+bytes(_BinWriter().string(images).string(audio).buf)+raw[reader.pos:]


def find(data, kind, key=None):
    """第一个动画里指定种类的时间轴；deform 按附件键匹配。"""
    for channel in data.animations[0].channels:
        if channel.kind == kind and (key is None or channel.target[2] == key):
            return channel
    raise AssertionError(f'没有 {kind} 时间轴')


def attachment(data, key):
    """按 skin 条目键找附件（_build_binary 里各附件的键互不相同）。"""
    return next(item for item in data.attachments if item.key == key)


def set_extra(item, index, value):
    """把 item.extra（元组）的第 index 项换成 value。"""
    item.extra = item.extra[:index]+(value,)+item.extra[index+1:]


def permute_wq(data):
    """按 PERM 重排带权重网格 wq 的影响顺序（deform_geometry 读的是同一个附件对象，会同步看到）。"""
    att = attachment(data, 'wq')
    g = att.geometry
    att.geometry = fmt.Geometry(g.vertex_count, True, inf_vertex=g.inf_vertex[PERM], inf_bone=g.inf_bone[PERM],
                                inf_xy=g.inf_xy[PERM], inf_w=g.inf_w[PERM])


class FakeSpine:
    """替换 P._run_cli：按命令行参数模拟 Spine 的导出（工程 → 骨架文件夹）与导入（-r：骨架文件夹 → 工程）。"""

    def __init__(self):
        self.calls = []             # (动作, 编辑器版本, 参数列表)
        self.settings = []          # 每次导出读到的导出设置
        self.on_call = None         # on_call(动作, budget)：模拟取消、超时或命令行报错
        self.on_verify = None       # on_verify(骨架名, 数据) → 复核导出时写出的数据
        self.skip_import = False    # True：导入时不写出工程文件
        self.save_version = None    # 导入时写进新工程的版本，默认与编辑器版本相同

    def actions(self):
        return [call[0] for call in self.calls]

    def __call__(self, exe, version, args, budget, log_path, cwd, action, tick):
        self.calls.append((action, version, list(args)))
        with open(log_path, 'a', encoding='utf-8') as log:
            log.write(f'==== {action}\n')
        tick(1.0)
        if self.on_call is not None:
            self.on_call(action, budget)
        source, target = args[args.index('-i')+1], args[args.index('-o')+1]
        if '-r' in args:
            if not self.skip_import:
                skeletons = {name[:-len('.skel')]: Path(source, name).read_bytes()
                             for name in sorted(os.listdir(source)) if name.lower().endswith('.skel')}
                write_project(target, skeletons, self.save_version or version)
            return
        with open(args[args.index('-e')+1], encoding='utf-8') as stream:
            self.settings.append(json.load(stream))
        _, skeletons = read_project(source)
        os.makedirs(target, exist_ok=True)
        for name, raw in skeletons.items():
            if action == '复核新工程' and self.on_verify is not None:
                raw = self.on_verify(name, raw)
            Path(target, name+'.skel').write_bytes(raw)


class TempCase(unittest.TestCase):
    """提供临时目录 self.root 的基类。"""

    def setUp(self):
        # 取消 / 超时后被结束的子进程可能还要片刻才释放日志句柄，清理时忽略这类占用错误
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)       # 最先登记、最后执行：补丁都撤掉之后再删目录
        self.root = Path(temp.name)


class ProjectCase(TempCase):
    """端到端：真实的精简引擎与文件读写，Spine 命令行由 FakeSpine 模拟。

    目录：临时（替换 tempfile.tempdir）、LocalAppData（日志）、updates（编辑器版本缓存，默认有 3.8.99）、
    Spine/Spine.com、工程 目录（原工程与发布位置）。
    """

    def setUp(self):
        super().setUp()
        self.temp, self.local, self.updates = self.root/'临时', self.root/'LocalAppData', self.root/'updates'
        self.exe, self.folder = self.root/'Spine'/'Spine.com', self.root/'工程 目录'
        for folder in (self.temp, self.local, self.updates, self.exe.parent, self.folder):
            folder.mkdir(parents=True)
        self.exe.write_bytes(b'exe')
        self.cache('3.8.99')
        self.fake = FakeSpine()
        for patcher in (patch.object(tempfile, 'tempdir', str(self.temp)),
                        patch.dict(os.environ, {'LOCALAPPDATA': str(self.local)}),
                        patch.object(P, '_run_cli', self.fake)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cache(self, version):
        (self.updates/version).write_bytes(b'jar')

    def project(self, name='宠物 抽奖.spine', skeletons=None, version='3.8.99'):
        return write_project(self.folder/name, {'pet': redundant_binary()} if skeletons is None else skeletons,
                             version)

    def run_batch(self, *paths, cancel=None, timeout=60, progress=None, quality='balanced'):
        options = BakeOptions(quality=quality, spine=str(self.exe), timeout=timeout)
        return P.run_project_batch([str(path) for path in paths], options, cancel, progress,
                                   updates=str(self.updates), settings_file=str(self.root/'settings.json'))

    def run_one(self, path, **kwargs):
        return self.run_batch(path, **kwargs).items[0]

    def logs(self):
        return sorted((self.local/'LumiPin'/'logs'/'spine').glob('keyopt-*.log'))

    def leftovers(self):
        return sorted(path.name for path in self.folder.iterdir() if path.name.startswith(P._TEMP_PREFIX))

    def names(self):
        return sorted(path.name for path in self.folder.iterdir())


# ---------------------------------------------------------------------------
# 端到端
# ---------------------------------------------------------------------------
class ProjectTests(ProjectCase):
    """run_project_batch 的完整流程：真实的精简引擎与文件读写，Spine 命令行由 FakeSpine 模拟。"""

    def assertClean(self):
        """临时目录已经删干净，原工程旁也没有留下 .kopt- 临时文件。"""
        self.assertEqual(list(self.temp.iterdir()), [])
        self.assertEqual(self.leftovers(), [])

    def assertFailedWithLog(self, item, reason):
        """失败并保留了唯一一份日志，错误提示末尾附上日志位置。"""
        logs = self.logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual((item.status, item.error), ('failed', f'{reason}\n日志：{logs[0]}'))

    def test_success(self):
        src = self.project()
        original = src.read_bytes()
        target = self.folder/'宠物 抽奖_精简.spine'
        events = []
        item = self.run_one(src, progress=events.append)
        self.assertEqual((item.status, item.error), ('success', ''))
        self.assertEqual((item.output, item.output_dir), (str(target), str(self.folder)))
        self.assertEqual(src.read_bytes(), original)
        self.assertEqual(P.sniff_project_version(target), '3.8.99')
        version, skeletons = read_project(target)
        self.assertEqual((version, list(skeletons)), ('3.8.99', ['pet']))
        pet = fmt._load_bytes(skeletons['pet'])
        # 空的图片 / 音频目录在导入前填成了“./”
        self.assertEqual((pet.images_path, pet.audio_path, pet.key_count()), ('./', './', 2))
        self.assertEqual((item.keys_before, item.keys_after), (11, 2))
        self.assertLess(item.size_after, item.size_before)
        self.assertEqual((item.details, item.warnings), ((PET_DETAIL,), ()))
        # 命令行：导出 → 生成 → 复核，都用工程版本；工作目录在临时目录下，两次导出的设置相同
        self.assertEqual(self.fake.actions(), ['导出骨架数据', '生成新工程', '复核新工程'])
        self.assertEqual({call[1] for call in self.fake.calls}, {'3.8.99'})
        self.assertEqual(Path(self.fake.calls[0][2][1]).parents[2], self.temp)
        self.assertEqual(self.fake.settings, [P.EXPORT_SETTINGS]*2)
        self.assertClean()
        self.assertEqual(self.logs(), [])
        self.assertEqual(self.names(), ['宠物 抽奖.spine', '宠物 抽奖_精简.spine'])
        # 进度：都在第 0 行，fraction 单调不减，终态事件带回结果
        self.assertEqual({event['index'] for event in events}, {0})
        fractions = [event['fraction'] for event in events]
        self.assertEqual(fractions, sorted(fractions))
        last = events[-1]
        self.assertEqual((last['status'], last['message'], last['fraction']), ('success', '完成', 1.0))
        self.assertIs(last['result'], item)
        messages = [event['message'] for event in events]
        self.assertIn('正在导出骨架数据 · 已用 1 秒', messages)
        self.assertIn('发布新工程', messages)

    def test_numbered_names(self):
        occupied = self.folder/'宠物 抽奖_精简.spine'
        occupied.write_bytes(b'old')
        src = self.project()
        outputs = [self.run_one(src).output for _ in range(2)]
        self.assertEqual(outputs, [str(self.folder/'宠物 抽奖_精简_2.spine'), str(self.folder/'宠物 抽奖_精简_3.spine')])
        self.assertEqual(occupied.read_bytes(), b'old')
        self.assertClean()

    def test_rename_race(self):
        publish = P._publish
        occupied = self.folder/'宠物 抽奖_精简.spine'
        occupied.write_bytes(b'old')

        def racing(project, folder, stem):
            # 模拟“检查时还不存在、改名前被别的程序抢先写入”：lexists 一律说不存在，只能靠改名本身发现冲突
            with patch.object(P.os.path, 'lexists', return_value=False):
                return publish(project, folder, stem)

        with patch.object(P, '_publish', racing):
            item = self.run_one(self.project())
        self.assertEqual((item.status, item.output), ('success', str(self.folder/'宠物 抽奖_精简_2.spine')))
        self.assertEqual(read_project(item.output)[0], '3.8.99')
        self.assertEqual(occupied.read_bytes(), b'old')
        self.assertClean()

    def test_cancel(self):
        cancel = threading.Event()

        def on_call(action, budget):
            if action == '生成新工程':
                cancel.set()
                budget.check()

        self.fake.on_call = on_call
        first, second = self.project('甲.spine'), self.project('乙.spine')
        before = {path.name: path.read_bytes() for path in self.folder.iterdir()}
        result = self.run_batch(first, second, cancel=cancel)
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('cancelled', '已取消'), ('cancelled', '未开始')])
        self.assertEqual(self.fake.actions(), ['导出骨架数据', '生成新工程'])
        self.assertEqual({path.name: path.read_bytes() for path in self.folder.iterdir()}, before)
        self.assertClean()
        self.assertEqual(self.logs(), [])

    def test_timeout(self):
        def on_call(action, budget):
            if action == '复核新工程':
                budget.deadline = time.monotonic()-1
                budget.check()

        self.fake.on_call = on_call
        item = self.run_one(self.project())
        self.assertFailedWithLog(item, '超过单工程时限 60 秒，已停止；原工程未改动')
        self.assertEqual(self.names(), ['宠物 抽奖.spine'])
        self.assertIn('==== 复核新工程', self.logs()[0].read_text(encoding='utf-8'))
        self.assertClean()

    def test_verify_mismatch(self):
        self.fake.on_verify = lambda name, raw: redundant_binary()
        item = self.run_one(self.project())
        self.assertFailedWithLog(item, '复核未通过，未生成新工程：动画 walk 的 rotate 骨骼 arm 帧数不同（2 / 11）')
        self.assertEqual(self.names(), ['宠物 抽奖.spine'])
        self.assertClean()

    def test_directory_notes(self):
        moved = 'D:/临时/lumipin-keyopt-x/simplified/'
        cases = (('', ()), (moved, (f'新工程的图片目录为“{moved}”（原为“./”），请在 Spine 里确认',)))
        for n, (images, warnings) in enumerate(cases, 1):
            with self.subTest(images=images):
                self.fake.on_verify = lambda name, raw, images=images: with_dirs(raw, images, './')
                item = self.run_one(self.project(f'目录{n}.spine'))
                self.assertEqual((item.status, item.error, item.warnings), ('success', '', warnings))

    def test_project_not_written(self):
        self.fake.skip_import = True
        item = self.run_one(self.project())
        self.assertFailedWithLog(item, '生成新工程失败：Spine 没有写出工程文件')
        self.assertEqual(self.fake.actions(), ['导出骨架数据', '生成新工程'])
        self.assertEqual(self.names(), ['宠物 抽奖.spine'])
        self.assertClean()

    def test_partial_failure(self):
        load = fmt.load_spine_data

        def fake_load(path):
            if os.path.basename(path) == 'fx.skel':
                raise fmt.SpineFormatError('文件内容不完整或格式不正确：测试')
            return load(path)

        events = []
        src = self.project(skeletons={'fx': redundant_binary(frames=5), 'pet': redundant_binary()})
        with patch.object(fmt, 'load_spine_data', side_effect=fake_load):
            item = self.run_one(src, progress=events.append)
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual(item.details, ('fx：未精简，已原样保留', PET_DETAIL))
        self.assertEqual(item.warnings, ('骨架 fx 未精简，已原样保留：文件内容不完整或格式不正确：测试',
                                         '骨架 fx：本工具读不了这份数据，无法复核，已原样保留'))
        self.assertEqual((item.keys_before, item.keys_after), (11, 2))
        skeletons = read_project(item.output)[1]
        fx, pet = fmt._load_bytes(skeletons['fx']), fmt._load_bytes(skeletons['pet'])
        # 读不了的骨架原样保留数据，但空目录照样填成“./”
        self.assertEqual((fx.key_count(), fx.images_path, pet.key_count()), (5, './', 2))
        messages = [event['message'] for event in events]
        for text in ('fx · 读取骨架数据', 'pet · 读取骨架数据'):
            self.assertIn(text, messages)
        self.assertClean()

    def test_all_failed(self):
        with patch.object(fmt, 'load_spine_data', side_effect=fmt.SpineFormatError('坏数据')):
            item = self.run_one(self.project())
        self.assertFailedWithLog(item, '全部骨架都无法精简，未生成新工程：坏数据')
        self.assertEqual(self.fake.actions(), ['导出骨架数据'])
        self.assertEqual(self.names(), ['宠物 抽奖.spine'])
        self.assertClean()

    def test_io_error(self):
        with patch.object(fmt, 'load_spine_data', side_effect=PermissionError(13, '拒绝访问。', 'pet.skel')):
            item = self.run_one(self.project())
        self.assertFailedWithLog(item, '无法读写文件：拒绝访问。（pet.skel）')
        self.assertEqual(self.fake.actions(), ['导出骨架数据'])
        self.assertClean()

    def test_log_pruning(self):
        # 日志目录里已有 _LOG_KEEP+10 份旧日志：新建日志前删掉最旧的 11 份，连同新日志正好 _LOG_KEEP 份；
        # 其他程序的日志、名字不合规则的文件都不碰。
        root = self.local/'LumiPin'/'logs'/'spine'
        root.mkdir(parents=True)
        old = [root/f'keyopt-20260101-000000-{n:08x}.log' for n in range(P._LOG_KEEP+10)]
        others = [root/'20260101-000000-0123456789abcdef0123456789abcdef.log', root/'keyopt-说明.txt',
                  root/'keyopt-20260101-000000-xyz.log']
        for path in old+others:
            path.write_text('old', encoding='utf-8')
        with patch.object(fmt, 'load_spine_data', side_effect=fmt.SpineFormatError('坏数据')):
            item = self.run_one(self.project())
        logs = [path for path in self.logs() if path not in others]
        new = [path for path in logs if path not in old]
        self.assertEqual((len(logs), len(new)), (P._LOG_KEEP, 1))
        self.assertEqual(sorted(set(logs)-set(new)), old[11:])
        self.assertEqual(item.error.splitlines()[-1], f'日志：{new[0]}')
        for path in others:
            self.assertTrue(path.is_file(), path.name)

    def test_engine_cancel_and_timeout(self):
        stop = threading.Event()

        def cancelled(data, tolerance, cancel=None, progress=None, color_tolerance=None):
            stop.set()
            raise engine.OptimizeCancelled()

        def expired(data, tolerance, cancel=None, progress=None, color_tolerance=None):
            cancel.deadline = time.monotonic()-1      # cancel 就是 _Budget：模拟精简途中超时
            raise engine.OptimizeCancelled()

        with patch.object(engine, 'optimize_skeleton', cancelled):
            item = self.run_one(self.project('取消.spine'), cancel=stop)
        self.assertEqual((item.status, item.error), ('cancelled', '已取消'))
        self.assertEqual(self.logs(), [])
        with patch.object(engine, 'optimize_skeleton', expired):
            item = self.run_one(self.project('超时.spine'))
        self.assertFailedWithLog(item, '超过单工程时限 60 秒，已停止；原工程未改动')
        self.assertEqual(self.names(), ['取消.spine', '超时.spine'])
        self.assertClean()

    def test_engine_progress(self):
        seen = []

        def fake(data, tolerance, cancel=None, progress=None, color_tolerance=None):
            seen.append((tolerance, color_tolerance))
            for value in (float('nan'), 'x', 2.0):
                progress(value, '精简动画 walk')
            return engine.OptimizeReport()

        events = []
        with patch.object(engine, 'optimize_skeleton', fake):
            item = self.run_one(self.project(), progress=events.append)
        self.assertEqual(seen, [(0.5, spine_keyopt.COLOR_TOL)])
        # 非有限值、非数字按 0 处理，超过 1 按 1 处理；精简阶段占 0.2~0.6
        fractions = [event['fraction'] for event in events if event['message'] == '精简动画 walk']
        self.assertEqual(len(fractions), 3)
        for got, wanted in zip(fractions, (0.2, 0.2, 0.6)):
            self.assertAlmostEqual(got, wanted)
        self.assertEqual(item.details, ('pet：帧 11→11 · 0.00 px · 颜色 0.00/255',))

    def test_editor_fallback(self):
        item = self.run_one(self.project(version='3.8.84'))
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual(item.warnings, ('本机没有 Spine 3.8.84，已改用 3.8.99 打开工程',
                                         '新工程由 Spine 3.8.99 保存（原工程为 3.8.84），请用 3.8.99 或更新的 3.8 版本打开'))
        self.assertEqual({call[1] for call in self.fake.calls}, {'3.8.99'})

    def test_saved_version_not_38(self):
        self.fake.save_version = '4.2.11'
        item = self.run_one(self.project())
        self.assertFailedWithLog(item, '复核未通过，未生成新工程：新工程的版本不是 3.8（4.2.11）')
        self.assertEqual(self.names(), ['宠物 抽奖.spine'])
        self.assertClean()

    def test_no_editor(self):
        (self.updates/'3.8.99').unlink()
        self.cache('3.8.60')
        item = self.run_one(self.project(version='3.8.84'))
        self.assertEqual(item.status, 'failed')
        self.assertIn('本机没有安装该版本或更新的 3.8 版本', item.error)
        self.assertEqual(self.fake.calls, [])

    def test_unsupported_projects(self):
        newer = self.project('新版.spine', version='4.2.11')
        broken = self.folder/'损坏.spine'
        broken.write_bytes(b'\x07garbage')
        result = self.run_batch(newer, broken, self.folder/'不存在.spine')
        self.assertEqual([(item.status, item.error) for item in result.items], [
            ('failed', '只支持 Spine 3.8 保存的工程（检测到 4.2.11）'),
            ('failed', '只支持 Spine 3.8 保存的工程（未识别出工程版本）'),
            ('failed', '找不到工程文件，可能已被移动或删除')])
        self.assertEqual((self.fake.calls, self.logs()), ([], []))

    def test_cli_error(self):
        def on_call(action, budget):
            raise P.ProjectKeyoptError('导出骨架数据失败：Spine 退出码 1\n日志：x.log')

        self.fake.on_call = on_call
        events = []
        item = self.run_one(self.project(), progress=events.append)
        self.assertEqual((item.status, item.error), ('failed', '导出骨架数据失败：Spine 退出码 1\n日志：x.log'))
        # 终态事件只带错误的第一行
        self.assertEqual((events[-1]['status'], events[-1]['message']), ('failed', '导出骨架数据失败：Spine 退出码 1'))
        self.assertEqual(len(self.logs()), 1)
        self.assertClean()

    def test_batch_arguments(self):
        with self.assertRaisesRegex(ValueError, '每批最多 500 个文件'):
            self.run_batch(*['x.spine']*501)
        self.assertEqual(self.run_batch().items, ())
        src = self.project()
        for timeout in (0, 86401, '60', True, 1.5):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, '单工程超时须为 1–86400 秒'):
                self.run_batch(src, timeout=timeout)
        with self.assertRaisesRegex(ValueError, '未找到 Spine.com'):
            P.run_project_batch([str(src)], BakeOptions(spine=str(self.exe.parent/'Spine.exe')),
                                updates=str(self.updates), settings_file=str(self.root/'settings.json'))
        self.assertEqual(self.fake.calls, [])

    def test_cancel_from_progress(self):
        cancel, statuses = threading.Event(), []

        def progress(event):
            if 'status' in event:
                statuses.append((event['index'], event['status']))
                if event['status'] == 'success':
                    cancel.set()

        result = self.run_batch(self.project('甲.spine'), self.project('乙.spine'), cancel=cancel, progress=progress)
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('success', ''), ('cancelled', '未开始')])
        self.assertEqual(statuses, [(0, 'success'), (1, 'cancelled')])

    def test_progress_errors_ignored(self):
        def progress(event):
            raise RuntimeError('界面已关闭')

        item = self.run_one(self.project(), progress=progress)
        self.assertEqual((item.status, item.error), ('success', ''))

    def test_quality(self):
        calls = []

        def process(*args):
            calls.append((args[4], args[3], args[7]))     # 容差、Spine.com、版本缓存目录
            return KeyoptFileResult(args[2], 'success')

        src = self.project()
        with patch.object(P, '_process_project', process):
            for quality, tolerance in (('precise', 0.1), ('compact', 1.0), ('未知', 0.5), (None, 0.5)):
                with self.subTest(quality=quality):
                    calls.clear()
                    self.run_batch(src, quality=quality)
                    self.assertEqual(calls, [(tolerance, self.exe, str(self.updates))])


# ---------------------------------------------------------------------------
# 单元：取消与时限、命令行、版本选择与分流
# ---------------------------------------------------------------------------
class BudgetTests(unittest.TestCase):
    """_Budget：取消优先于超时；一旦超时就一直保持超时状态。"""

    def test_flags(self):
        cancel = threading.Event()
        budget = P._Budget(cancel, 60)
        self.assertFalse(budget.is_set())
        budget.check()
        budget.deadline = time.monotonic()-1
        self.assertTrue(budget.is_set())
        self.assertTrue(budget.expired)
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            budget.check()
        self.assertEqual(str(caught.exception), '超过单工程时限 60 秒，已停止；原工程未改动')
        cancel.set()
        self.assertTrue(budget.is_set())
        with self.assertRaises(P._Cancelled):
            budget.check()

    def test_expired_sticks(self):
        for detect in ('is_set', 'check'):
            with self.subTest(detect=detect):
                budget = P._Budget(None, 60)
                budget.deadline = time.monotonic()-1
                if detect == 'is_set':
                    self.assertTrue(budget.is_set())
                else:
                    self.assertRaises(P.ProjectKeyoptError, budget.check)
                budget.deadline = time.monotonic()+60       # 超时之后再放宽时限，也不会恢复
                self.assertTrue(budget.is_set())
                with self.assertRaises(P.ProjectKeyoptError):
                    budget.check()


class CliProblemTests(unittest.TestCase):
    """_cli_problem / _error_blocks：从 Spine 日志里判断成败，并摘出最有用的一两行。"""

    def test_cli_problem(self):
        trace = '\n'.join(['ERROR: Unable to import skeleton.',
                           'java.lang.RuntimeException: boom',
                           '\tat com.esotericsoftware.spine.editor.Import.run(Import.java:42)',
                           'Caused by: java.lang.IndexOutOfBoundsException: Index 5 out of bounds',
                           '\t... 12 more',
                           'Complete.',
                           ''])
        welcome = 'ERROR: Unable to download welcome data.\njava.net.UnknownHostException: esotericsoftware.com\n'
        cases = (
            ('正常结束', 0, 'Loading project\nComplete.\n', ''),
            ('退出码', 1, 'something bad\n', 'Spine 退出码 1\nsomething bad'),
            ('没有 Complete.', 0, 'Loading project\n', 'Spine 没有正常结束（日志里没有 Complete.）\nLoading project'),
            ('错误堆栈', 0, trace, 'Spine 日志里有错误\nERROR: Unable to import skeleton.\n'
                                   'Caused by: java.lang.IndexOutOfBoundsException: Index 5 out of bounds'),
            ('欢迎页下载失败不计', 0, welcome+'Complete.\n', ''),
            ('授权', 0, 'ERROR: Invalid license or activation code.\nComplete.\n',
             'Spine 授权或激活失败，请在 Spine 中检查授权\nERROR: Invalid license or activation code.'),
            ('退出码与错误行', 3, 'ERROR: boom\n', 'Spine 退出码 3\nERROR: boom'),
        )
        for label, code, text, wanted in cases:
            with self.subTest(label):
                self.assertEqual(P._cli_problem(code, text), wanted)

    def test_error_blocks(self):
        text = '\n'.join(['INFO start',
                          'ERROR: first',
                          '\tat a.b.C.run(C.java:1)',
                          '',
                          'INFO between',
                          'java.lang.IllegalStateException: second',
                          '\tat a.b.D.run(D.java:2)',
                          'INFO next',
                          'Exception in thread "main" java.lang.RuntimeException: third',
                          'Caused by: java.io.IOException: disk',
                          'INFO after',
                          'Caused by: orphan',
                          'INFO Spine integrity check failed'])
        self.assertEqual(P._error_blocks(text), [
            ['ERROR: first', '\tat a.b.C.run(C.java:1)', ''],
            ['java.lang.IllegalStateException: second', '\tat a.b.D.run(D.java:2)'],
            ['Exception in thread "main" java.lang.RuntimeException: third', 'Caused by: java.io.IOException: disk'],
            ['Caused by: orphan'],
            ['INFO Spine integrity check failed']])


class RunCliTests(TempCase):
    """_run_cli：用真实子进程（python -c）代替 Spine.com，检查命令行、日志、退出码、取消与时限。"""

    def setUp(self):
        super().setUp()
        self.log, self.argv, self.ticks = self.root/'cli.log', [], []

    def run_cli(self, script, seconds=60, cancel=None, action='导出骨架数据', error=None):
        actual = subprocess.Popen

        def launch(command, **kwargs):
            self.argv.append(list(command))
            if error is not None:
                raise error
            return actual([sys.executable, '-c', script], **kwargs)

        with patch.object(P.subprocess, 'Popen', side_effect=launch):
            P._run_cli('C:/Spine/Spine.com', '3.8.99', ['-i', 'a b.spine'], P._Budget(cancel, seconds),
                       str(self.log), self.root, action, self.ticks.append)

    def test_success(self):
        self.run_cli('import time; time.sleep(1.3); print("Complete.")')
        self.assertEqual(self.argv, [['C:/Spine/Spine.com', '-u', '3.8.99', '-i', 'a b.spine']])
        text = self.log.read_text(encoding='utf-8')
        self.assertIn('==== 导出骨架数据：', text)
        self.assertIn('"a b.spine"', text)
        self.assertGreaterEqual(len(self.ticks), 1)

    def test_exit_code(self):
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            self.run_cli('print("boom"); raise SystemExit(3)', action='生成新工程')
        self.assertEqual(str(caught.exception), f'生成新工程失败：Spine 退出码 3\nboom\n日志：{self.log}')

    def test_old_log_ignored(self):
        # 日志是追加写入的：之前调用留下的错误行不影响本次判定
        self.log.write_text('ERROR: old\n', encoding='utf-8')
        self.run_cli('print("Complete.")')

    def test_cancel(self):
        cancel = threading.Event()
        timer = threading.Timer(0.3, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.assertRaises(P._Cancelled):
            self.run_cli('import time; time.sleep(30)', cancel=cancel)
        self.assertLess(time.monotonic()-started, 5)

    def test_timeout(self):
        started = time.monotonic()
        with self.assertRaisesRegex(P.ProjectKeyoptError, '超过单工程时限'):
            self.run_cli('import time; time.sleep(30)', seconds=0.3)
        self.assertLess(time.monotonic()-started, 5)

    def test_launch_error(self):
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            self.run_cli('', error=FileNotFoundError(2, '系统找不到指定的文件。'))
        self.assertEqual(str(caught.exception), '无法启动 Spine：系统找不到指定的文件。')


class EditorVersionTests(TempCase):
    """resolve_editor_version：优先用工程版本；没有时用缓存里比它新的最高 3.8.x，并给出提示。"""

    def cache(self, *names, content=b'jar'):
        for name in names:
            (self.root/name).write_bytes(content)

    def test_exact(self):
        self.cache('3.8.84')
        self.assertEqual(P.resolve_editor_version('3.8.84', str(self.root)), ('3.8.84', ''))

    def test_fallback(self):
        self.cache('3.8.95', '3.8.90', '4.2.11', '3.8.80')
        self.cache('3.8.99', content=b'')           # 空文件：下载没有完成，不能用
        (self.root/'3.8.100').mkdir()               # 同名目录：不是可用的缓存
        self.assertEqual(P.resolve_editor_version('3.8.84', str(self.root)),
                         ('3.8.95', '本机没有 Spine 3.8.84，已改用 3.8.95 打开工程'))

    def test_missing(self):
        cases = (('目录不存在', None), ('空目录', ()), ('只有更旧的', ('3.8.60',)), ('只有 4.x', ('4.3.26',)))
        for label, names in cases:
            with self.subTest(label):
                folder = self.root/label
                if names is not None:
                    folder.mkdir()
                    for name in names:
                        (folder/name).write_bytes(b'jar')
                with self.assertRaises(ValueError) as caught:
                    P.resolve_editor_version('3.8.84', str(folder))
                self.assertIn('工程版本为 Spine 3.8.84，本机没有安装该版本或更新的 3.8 版本', str(caught.exception))
                self.assertIn('本工具不会自动下载', str(caught.exception))


class KindTests(TempCase):
    """版本嗅探与分流：3.8 工程 → project，其他 .spine → bake，导出数据 → data。"""

    def test_sniff(self):
        self.assertEqual(P.sniff_project_version(write_project(self.root/'a.spine', {}, '3.8.84')), '3.8.84')
        self.assertEqual(P.sniff_project_version(write_project(self.root/'b.spine', {}, '4.2.11')), '4.2.11')
        # 真实工程里字符串的最后一个字符带标记位（最高位为 1）
        marked = self.root/'c.spine'
        marked.write_bytes(deflate(b'\x00\x053.8.8'+bytes([ord('4') | 0x80])+b'rest'))
        self.assertEqual(P.sniff_project_version(marked), '3.8.84')
        # 按标记位定界：版本后紧跟数字字节、版本前一个字节是带标记位的数字，都不会混进版本号；
        # 后两项是真实 3.8.84 / 4.3.26 工程解压后的开头
        for name, head, wanted in (
                ('后跟数字.spine', b'\x12\xb0 \xb0 3.8.8\xb45\x01', '3.8.84'),
                ('前带标记.spine', b'\x05\xb33.8.8\xb4\x01', '3.8.84'),
                ('一位补丁号.spine', b'\x12\xb0 \xb0 3.8.\xb4\x01', '3.8.4'),
                ('真实38.spine', bytes.fromhex('12b020b020332e382e38b401011700'), '3.8.84'),
                ('真实43.spine', bytes.fromhex('48b020b020342e332e32b60341a1bd'), '4.3.26')):
            with self.subTest(name):
                path = self.root/name
                path.write_bytes(deflate(head+b'rest'))
                self.assertEqual(P.sniff_project_version(path), wanted)
        for name, raw in (('d.spine', b'\x07garbage'), ('e.spine', deflate(b'no version here'))):
            with self.subTest(name):
                path = self.root/name
                path.write_bytes(raw)
                self.assertIsNone(P.sniff_project_version(path))
        self.assertIsNone(P.sniff_project_version(self.root/'不存在.spine'))

    def test_kinds(self):
        upper = write_project(self.root/'丙.SPINE', {}, '3.8.84')
        newer = write_project(self.root/'乙.spine', {}, '4.2.11')
        broken = self.root/'坏.spine'
        broken.write_bytes(b'\x07garbage')
        self.assertEqual((P.project_kind(upper), P.spine_kind(str(upper))), ('project', 'project'))
        for path in (newer, broken):
            with self.subTest(path.name):
                self.assertEqual((P.project_kind(path), P.spine_kind(str(path))), ('bake', 'bake'))
        for name in ('a.skel', 'b.json', 'c.skel.bytes'):
            self.assertEqual(P.spine_kind(name), 'data')


class SpineBatchTests(TempCase):
    """run_spine_batch：skel/json → 数据组，3.8 工程 → 工程组，其他 .spine → 烘焙组；事件 index 映射回表格行。"""

    def setUp(self):
        super().setUp()
        self.p38 = str(write_project(self.root/'甲.spine', {}, '3.8.99'))
        self.p42 = str(write_project(self.root/'乙.spine', {}, '4.2.11'))
        self.upper = str(write_project(self.root/'丙.SPINE', {}, '3.8.84'))
        self.calls, self.events = [], []

    def data_runner(self, paths, quality, output_directory, cancel, progress):
        self.calls.append(('data', paths))
        progress({'index': 0, 'message': '数据'})
        return KeyoptBatchResult(tuple(KeyoptFileResult(path, 'success') for path in paths))

    def project_runner(self, paths, options, cancel, progress):
        self.calls.append(('project', paths))
        progress({'index': 1, 'message': '工程'})
        progress({'index': 5, 'message': '越界'})
        return KeyoptBatchResult(tuple(KeyoptFileResult(path, 'success') for path in paths))

    def bake_runner(self, paths, options, data_directory, cancel, progress):
        self.calls.append(('bake', paths))
        progress({'index': 0, 'message': '烘焙'})
        stopped = cancel is not None and cancel.is_set()
        return BakeBatchResult(tuple(BakeFileResult(path, 'cancelled', error='已取消') if stopped
                                     else BakeFileResult(path, 'success') for path in paths), '')

    def batch(self, paths, cancel=None, project_runner=None, data_runner=None):
        with patch.object(spine_keyopt, 'run_keyopt_batch', data_runner or self.data_runner):
            return spine_keyopt.run_spine_batch(paths, BakeOptions(), DATA_DIRECTORY, cancel, self.events.append,
                                                self.bake_runner, project_runner)

    @staticmethod
    def rows(result):
        return [(type(item), item.status, item.error) for item in result.items]

    def test_mixed(self):
        paths = (self.p38, self.p42, 'a.skel', self.upper)
        result = self.batch(paths, project_runner=self.project_runner)
        self.assertEqual(self.calls, [('data', ('a.skel',)), ('project', (self.p38, self.upper)),
                                      ('bake', (self.p42,))])
        # 组内 index 换成表格行号；越界的 index 去掉
        self.assertEqual([(event.get('index', '无'), event['message']) for event in self.events],
                         [(2, '数据'), (3, '工程'), ('无', '越界'), (1, '烘焙')])
        self.assertEqual([type(item) for item in result.items],
                         [KeyoptFileResult, BakeFileResult, KeyoptFileResult, KeyoptFileResult])
        self.assertEqual([item.source for item in result.items], list(paths))
        self.assertEqual(result.error, '')

    def test_default_project_runner(self):
        runner = Mock(side_effect=self.project_runner)
        with patch('spine_keyopt_project.run_project_batch', runner):
            result = self.batch((self.p38,))
        runner.assert_called_once()
        self.assertEqual(self.rows(result), [(KeyoptFileResult, 'success', '')])

    def test_project_runner_error(self):
        message = '未找到 Spine.com，请在高级设置指定已安装的程序；不会安装或下载依赖'
        result = self.batch((self.p38, self.p42), project_runner=Mock(side_effect=ValueError(message)))
        self.assertEqual(self.rows(result), [(KeyoptFileResult, 'failed', message), (BakeFileResult, 'success', '')])
        self.assertEqual(result.error, message)
        self.assertEqual(self.calls, [('bake', (self.p42,))])

    def test_cancelled_before_projects(self):
        stop = threading.Event()

        def data_runner(paths, quality, output_directory, cancel, progress):
            stop.set()
            return KeyoptBatchResult(tuple(KeyoptFileResult(path, 'cancelled', error='已取消') for path in paths))

        runner = Mock(side_effect=self.project_runner)
        with patch('spine_keyopt_project.run_project_batch', runner):
            result = self.batch(('a.skel', self.p38, self.p42), cancel=stop, data_runner=data_runner)
        # 数据组已取消：工程组不再调用（免得开始前的检查把它记成失败），烘焙组照常交给 bake_runner 收尾
        runner.assert_not_called()
        self.assertEqual(self.rows(result), [(KeyoptFileResult, 'cancelled', '已取消'),
                                             (KeyoptFileResult, 'cancelled', '未开始'),
                                             (BakeFileResult, 'cancelled', '已取消')])


# ---------------------------------------------------------------------------
# 单元：语义比对与复核
# ---------------------------------------------------------------------------
class CompareDataTests(unittest.TestCase):
    """_compare_data：允许 Spine 导入时调整的排列顺序，其余内容必须完全一致。"""

    @staticmethod
    def compare(change, **kwargs):
        expected, actual = fmt._load_bytes(_build_binary()), fmt._load_bytes(_build_binary())
        change(expected, actual)
        return P._compare_data(expected, actual, **kwargs)

    def test_identical(self):
        self.assertEqual(self.compare(lambda expected, actual: None), [])

    def test_equivalent_changes(self):
        def channels(e, a):
            a.animations[0].channels.reverse()

        def constraints(e, a):
            a.constraints.reverse()
            for channel in a.animations[0].channels:
                if channel.kind in CONSTRAINT_KINDS:
                    channel.target = 2-channel.target

        def events(e, a):
            e.event_names, a.event_names = ['evt', 'zzz'], ['zzz', 'evt']
            channel = find(a, 'event')
            channel.values = [b'\x01'+token[1:] for token in channel.values]

        def influences(e, a):
            permute_wq(a)
            find(e, 'deform', 'wq').values = np.arange(16.).reshape(2, 8)
            find(a, 'deform', 'wq').values = np.arange(16.).reshape(2, 4, 2)[:, PERM].reshape(2, 8)

        def draw_order(e, a):
            # 两帧的写法不同，展开后的绘制顺序相同
            find(a, 'drawOrder').values.reverse()

        def triangles(e, a):
            # 三角形 (0,1,2)(0,2,3) 换了排列顺序和起始顶点，绕向不变
            set_extra(attachment(a, 'quad'), 3, struct.pack('>6h', 2, 3, 0, 1, 2, 0))

        def skin_members(e, a):
            e.skin_members['alt'] = (('arm', 'hand'), (('ik', 'ik1'), ('path', 'p1')))
            a.skin_members['alt'] = (('hand', 'arm'), (('path', 'p1'), ('ik', 'ik1')))

        for change in (channels, constraints, events, influences, draw_order, triangles, skin_members):
            with self.subTest(change.__name__):
                self.assertEqual(self.compare(change), [])

    def test_differences(self):
        def draw_order(e, a):
            find(a, 'drawOrder').values[0] = b'\x00'

        def influences(e, a):
            for data in (e, a):
                find(data, 'deform', 'wq').values = np.arange(16.).reshape(2, 8)
            permute_wq(a)

        def curve(e, a):
            channel = find(a, 'rotate')
            channel.curves = [channel.curves[1]]+list(channel.curves[1:])

        def missing_channel(e, a):
            a.animations[0].channels.remove(find(a, 'rotate'))

        def bone(e, a):
            a.bones[1].x = 99

        def attachment(e, a):
            a.attachments = [item for item in a.attachments if item.key != 'pt']

        def events(e, a):
            a.event_names = ['other']

        cases = ((draw_order, ['动画 anim 的 drawOrder 数值不同']),
                 (influences, ['动画 anim 的 deform default/s1/wq 数值不同']),
                 (curve, ['动画 anim 的 rotate 骨骼 arm 曲线不同']),
                 (missing_channel, ['动画 anim 的 rotate 骨骼 arm 时间轴缺失']),
                 (bone, ['骨骼 arm 的设置不同']),
                 (attachment, ['附件 default/s0/pt 缺失']),
                 (events, ['事件列表不同', '动画 anim 的 event 数值不同']))
        for change, wanted in cases:
            with self.subTest(change.__name__):
                self.assertEqual(self.compare(change), wanted)

    def test_setup_differences(self):
        """setup 数据：骨骼 / 插槽 / 约束的其余设置、附件的颜色 / UV / 三角形、skin 成员与事件默认值。"""
        def bone_color(e, a):
            set_extra(a.bones[1], 1, 0xFF0000FF)

        def slot_attachment(e, a):
            set_extra(a.slots[0], 2, None)

        def bend_direction(e, a):
            set_extra(a.constraints[0], 3, -1)

        def region_color(e, a):
            set_extra(attachment(a, 'img'), 1, 0xFF0000FF)

        def uvs(e, a):
            set_extra(attachment(a, 'quad'), 2, (0.0,)*8)

        def triangles(e, a):
            set_extra(attachment(a, 'quad'), 3, struct.pack('>6h', 0, 1, 3, 0, 2, 3))

        def winding(e, a):
            # 顶点相同但绕向相反，不算等价
            set_extra(attachment(a, 'quad'), 3, struct.pack('>6h', 0, 2, 1, 0, 3, 2))

        def skin_members(e, a):
            a.skin_members['alt'] = (('arm',), ())

        def event_values(e, a):
            a.event_values = [(6, 1.5, 'hello', None)]

        cases = ((bone_color, ['骨骼 arm 的设置不同']),
                 (slot_attachment, ['插槽 s0 的设置不同']),
                 (bend_direction, ['约束 ik1 不同']),
                 (region_color, ['附件 default/s0/img 的设置不同']),
                 (uvs, ['附件 default/s0/quad 的设置不同']),
                 (triangles, ['附件 default/s0/quad 的设置不同']),
                 (winding, ['附件 default/s0/quad 的设置不同']),
                 (skin_members, ['skin alt 的骨骼 / 约束列表不同']),
                 (event_values, ['事件 evt 的默认值不同']))
        for change, wanted in cases:
            with self.subTest(change.__name__):
                self.assertEqual(self.compare(change), wanted)

    def test_more_differences(self):
        """其余几类差异的提示：顶点、约束、骨骼 / 插槽、动画与时间轴的各项内容。"""
        def points(e, a):
            attachment(a, 'quad').geometry.points[0, 0] += 1

        def weights(e, a):
            attachment(a, 'wq').geometry.inf_w[0] = 0.25

        def constraint_bones(e, a):
            a.constraints[0].bones = (2,)

        def duplicate_constraints(e, a):
            # 约束重名时退回按原顺序逐个比较
            for data in (e, a):
                data.constraints[1] = dataclasses.replace(data.constraints[0], order=5)
            a.constraints[2].bones = (0,)

        def region_position(e, a):
            attachment(a, 'img').x = 9

        def slot_bone(e, a):
            a.slots[0].bone = 2

        def bone_count(e, a):
            a.bones.append(fmt.Bone('extra', 0))

        def animation(e, a):
            a.animations = []

        def times(e, a):
            channel = find(a, 'rotate')
            channel.times = channel.times+0.5

        def frame_count(e, a):
            channel = find(a, 'translate')
            channel.times, channel.values, channel.curves = channel.times[:1], channel.values[:1], [None]

        def attachment_keys(e, a):
            find(a, 'attachment').values[1] = 'img'

        def ik_steps(e, a):
            find(a, 'ik').steps = [(1, False, False), (1, True, True)]

        cases = ((points, ['附件 default/s0/quad 的顶点不同']),
                 (weights, ['附件 default/s1/wq 的顶点不同']),
                 (constraint_bones, ['约束 ik1 不同']),
                 (duplicate_constraints, ['约束不同']),
                 (region_position, ['附件 default/s0/img 的设置不同']),
                 (slot_bone, ['插槽 s0 的设置不同']),
                 (bone_count, ['骨骼数量不同（3 / 4）']),
                 (animation, ['动画 anim 缺失']),
                 (times, ['动画 anim 的 rotate 骨骼 arm 帧时间不同']),
                 (frame_count, ['动画 anim 的 translate 骨骼 arm 帧数不同（2 / 1）']),
                 (attachment_keys, ['动画 anim 的 attachment 插槽 s0 数值不同']),
                 (ik_steps, ['动画 anim 的 ik 约束 ik1 IK 弯曲方向 / 压缩 / 拉伸设置不同']))
        for change, wanted in cases:
            with self.subTest(change.__name__):
                self.assertEqual(self.compare(change), wanted)

    def test_triangle_key(self):
        self.assertEqual(P._triangle_key(b'abc'), b'abc')                      # 不是 6 的倍数：原样返回
        self.assertEqual(P._triangle_key(b''), ())
        self.assertEqual(P._triangle_key(struct.pack('>3h', 1, 0, 0)), ((0, 0, 1),))

    def test_limit(self):
        def change(e, a):
            a.attachments = [item for item in a.attachments if item.key != 'pt']
            a.animations[0].channels.remove(find(a, 'rotate'))
            channel = find(a, 'translate')
            channel.curves = [fmt.LINEAR]*len(channel.curves)

        wanted = ['附件 default/s0/pt 缺失', '动画 anim 的 rotate 骨骼 arm 时间轴缺失',
                  '动画 anim 的 translate 骨骼 arm 曲线不同']
        self.assertEqual(self.compare(change), wanted)
        self.assertEqual(self.compare(change, limit=2), wanted[:2])


class VerifyTests(TempCase):
    """_verify：骨架集合、差异条数上限、复核数据读不了，以及成功时的提示。"""

    def setUp(self):
        super().setUp()
        self.simplified, self.verify = self.root/'simplified', self.root/'verify'
        self.simplified.mkdir()
        self.verify.mkdir()
        self.project = str(write_project(self.root/'p.spine', {}, '3.8.99'))

    @staticmethod
    def write(folder, name, raw):
        (folder/f'{name}.skel').write_bytes(raw)

    def run_verify(self, *outcomes, version='3.8.99'):
        return P._verify(fmt, list(outcomes), str(self.simplified), str(self.verify), version, self.project)

    @staticmethod
    def outcome(name, parsed=True):
        return P._SkeletonOutcome(name, f'{name}.skel', parsed=parsed)

    def test_skeleton_sets(self):
        for folder, names in ((self.simplified, 'ab'), (self.verify, 'ac')):
            for name in names:
                self.write(folder, name, b'x')
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            self.run_verify(self.outcome('a'), self.outcome('b'))
        self.assertEqual(str(caught.exception), '复核未通过，未生成新工程：缺少骨架 b；多出骨架 c')

    def test_diff_limit(self):
        for folder in (self.simplified, self.verify):
            for name in 'ab':
                self.write(folder, name, redundant_binary())
        with patch.object(P, '_compare_data', return_value=['差异1', '差异2', '差异3']), \
                self.assertRaises(P.ProjectKeyoptError) as caught:
            self.run_verify(self.outcome('a'), self.outcome('b'))
        self.assertEqual(str(caught.exception), '复核未通过，未生成新工程：骨架 a：差异1；骨架 a：差异2；骨架 a：差异3；'
                                                '骨架 b：差异1；骨架 b：差异2等 6 处')

    def test_unreadable(self):
        self.write(self.simplified, 'a', redundant_binary())
        self.write(self.verify, 'a', b'\x07garbage')
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            self.run_verify(self.outcome('a'))
        self.assertEqual(str(caught.exception), '复核未通过，未生成新工程：无法读取复核数据（无法识别的 Spine 文件）')

    def test_notes(self):
        self.write(self.simplified, 'a', redundant_binary(images='./'))
        self.write(self.verify, 'a', redundant_binary(images='D:/x/'))
        self.write(self.simplified, 'b', b'x')
        self.write(self.verify, 'b', b'y')
        notes = self.run_verify(self.outcome('a'), self.outcome('b', parsed=False), version='3.8.84')
        self.assertEqual(notes, ['骨架 a：新工程的图片目录为“D:/x/”（原为“./”），请在 Spine 里确认',
                                 '骨架 b：本工具读不了这份数据，无法复核，已原样保留',
                                 '新工程由 Spine 3.8.99 保存（原工程为 3.8.84），请用 3.8.99 或更新的 3.8 版本打开'])


class HeaderNotesTests(unittest.TestCase):
    """_header_notes：图片 / 音频目录按规范化后的路径比较，帧率按数值比较。"""

    @staticmethod
    def header(images, audio, fps=30.0):
        return SimpleNamespace(images_path=images, audio_path=audio, fps=fps)

    def test_equivalent(self):
        for a, b in (('./', None), ('', '.'), ('./images/', 'images'), ('images\\', 'images'), (None, '')):
            with self.subTest(a=a, b=b):
                self.assertEqual(P._header_notes(self.header(a, a), self.header(b, b), ''), [])

    def test_changed(self):
        notes = P._header_notes(self.header('./', './audio/'), self.header('D:/tmp/', None, None), '骨架 a：')
        self.assertEqual(notes, ['骨架 a：新工程的图片目录为“D:/tmp/”（原为“./”），请在 Spine 里确认',
                                 '骨架 a：新工程的音频目录为“空”（原为“./audio/”），请在 Spine 里确认',
                                 '骨架 a：新工程的帧率设置为 未设置（原为 30）'])


# ---------------------------------------------------------------------------
# 单元：环境、文件与发布
# ---------------------------------------------------------------------------
class FindSpineTests(TempCase):
    """_find_spine：指定了路径就只看它；否则依次查 SpineBake 设置 → PATH → Program Files → LocalAppData。"""

    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {'ProgramFiles': str(self.root/'PF'), 'LOCALAPPDATA': str(self.root/'LA')})
        environment.start()
        self.addCleanup(environment.stop)
        which = patch('spine_keyopt_project.shutil.which', return_value=None)
        self.which = which.start()
        self.addCleanup(which.stop)
        self.settings = self.root/'settings.json'

    def spine(self, folder, name='Spine.com'):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder/name
        path.write_bytes(b'exe')
        return path

    def locate(self, explicit=''):
        return P._find_spine(explicit, str(self.settings))

    def test_explicit(self):
        exe = self.spine(self.root/'自选 目录')
        self.assertEqual(self.locate(f'  "{exe}"  '), exe)
        # 指定的路径不可用时直接报错，不再回退到其他位置
        self.which.return_value = str(self.spine(self.root/'PATH'))
        self.spine(self.root/'PF'/'Spine')
        wrong = (str(self.root/'没有'/'Spine.com'), str(self.spine(self.root/'exe', 'Spine.exe')), 'Spine/Spine.com')
        for explicit in wrong:
            with self.subTest(explicit=explicit), self.assertRaisesRegex(ValueError, '未找到 Spine.com'):
                self.locate(explicit)

    def test_fallback_order(self):
        legacy, on_path = self.spine(self.root/'legacy'), self.spine(self.root/'PATH')
        program_files, local = self.spine(self.root/'PF'/'Spine'), self.spine(self.root/'LA'/'Spine')
        self.settings.write_text(json.dumps({'spine': str(legacy)}), encoding='utf-8')
        self.which.return_value = str(on_path)
        self.assertEqual(self.locate(), legacy)
        self.settings.unlink()
        self.assertEqual(self.locate(), on_path)
        self.which.return_value = None
        self.assertEqual(self.locate(), program_files)
        program_files.unlink()
        self.assertEqual(self.locate(), local)
        local.unlink()
        with self.assertRaisesRegex(ValueError, '未找到 Spine.com'):
            self.locate()


@unittest.skipUnless(os.name == 'nt', '只在 Windows 上检查环境变量')
class EnvironmentTests(unittest.TestCase):
    """_check_environment：缺少 Spine 需要的 Windows 环境变量时提前停止。"""

    def test_missing(self):
        with patch.dict(os.environ, {key: os.environ.get(key) or 'x' for key in P._REQUIRED_ENV}):
            P._check_environment()
            del os.environ['TEMP']
            with self.assertRaisesRegex(ValueError, '缺少：TEMP'):
                P._check_environment()


class FillEmptyDirsTests(TempCase):
    """_fill_empty_dirs：空的图片 / 音频目录改成“./”，读不了头部或不需要改的数据原样保留。"""

    def test_fill(self):
        files = {'a.skel': redundant_binary(), 'b.skel': redundant_binary(images='images/'),
                 'c.json': b'{"skeleton":{"spine":"3.8.99"}}', 'd.skel': b'\x07garbage',
                 'e.skel': redundant_binary(version='4.2.11')}
        for name, raw in files.items():
            (self.root/name).write_bytes(raw)
        P._fill_empty_dirs(fmt, str(self.root), [P._SkeletonOutcome(Path(name).stem, name) for name in files])
        for name, wanted in (('a.skel', ('./', './')), ('b.skel', ('images/', './'))):
            with self.subTest(name):
                data = fmt.load_spine_data(self.root/name)
                self.assertEqual((data.images_path, data.audio_path), wanted)
        for name in ('c.json', 'd.skel', 'e.skel'):
            with self.subTest(name):
                self.assertEqual((self.root/name).read_bytes(), files[name])


class ExportedSkeletonsTests(TempCase):
    """_exported_skeletons：只收 .skel 文件并排序；没有骨架、出现子文件夹或名字不合规时报错。"""

    def test_listing(self):
        folder = self.root/'export'
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            P._exported_skeletons(str(folder), '导出')
        self.assertEqual(str(caught.exception), '导出没有得到任何骨架文件')
        folder.mkdir()
        for name in ('b.skel', 'a.SKEL', 'notes.txt'):
            (folder/name).write_bytes(b'x')
        self.assertEqual(P._exported_skeletons(str(folder), '导出'), ['a.SKEL', 'b.skel'])
        (folder/'sub').mkdir()
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            P._exported_skeletons(str(folder), '复核导出')
        self.assertEqual(str(caught.exception), '复核导出时得到了子文件夹（骨架名里可能含有 /），暂不支持这类工程')

    def test_reserved_name(self):
        # Windows 上建不出 CON.skel，用补丁模拟目录内容
        with patch.object(P.os, 'listdir', return_value=['CON.skel']), \
                patch.object(P.os.path, 'isdir', return_value=False), \
                patch.object(P.os.path, 'isfile', return_value=True), \
                self.assertRaises(P.ProjectKeyoptError) as caught:
            P._exported_skeletons('X:/export', '导出')
        self.assertIn('不能用于 Windows 文件名', str(caught.exception))


class CheckWritableTests(TempCase):
    """_check_writable：试写后只删除自己创建的文件；写不了时给出提示。"""

    def test_writable(self):
        P._check_writable(str(self.root))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_folder(self):
        with self.assertRaises(P.ProjectKeyoptError) as caught:
            P._check_writable(str(self.root/'没有'))
        self.assertIn('原工程所在文件夹无法写入新文件', str(caught.exception))


class ClaimTests(TempCase):
    """_claim：目标已存在时返回 False（换下一个编号）；改名遇到短暂占用时稍等重试。"""

    def setUp(self):
        super().setUp()
        self.temp, self.target = self.root/'.kopt-1.tmp', self.root/'甲_精简.spine'
        self.temp.write_bytes(b'new')

    def test_occupied(self):
        self.target.write_bytes(b'old')
        self.assertFalse(P._claim(str(self.temp), str(self.target)))
        self.assertEqual(self.target.read_bytes(), b'old')

    @unittest.skipUnless(os.name == 'nt', 'Windows 上用 os.rename 发布')
    def test_retry(self):
        with patch.object(P.os, 'rename', side_effect=[PermissionError(), None]) as rename, \
                patch.object(P.time, 'sleep') as sleep:
            self.assertTrue(P._claim(str(self.temp), str(self.target)))
        self.assertEqual(rename.call_count, 2)
        sleep.assert_called_once_with(0.2)

    @unittest.skipUnless(os.name == 'nt', 'Windows 上用 os.rename 发布')
    def test_retry_exhausted(self):
        with patch.object(P.os, 'rename', side_effect=PermissionError()) as rename, \
                patch.object(P.time, 'sleep') as sleep, self.assertRaises(PermissionError):
            P._claim(str(self.temp), str(self.target))
        self.assertEqual((rename.call_count, sleep.call_count), (4, 3))


class PublishTests(TempCase):
    """_publish：编号用完时报错，不覆盖已有文件，也不留下临时文件。"""

    def test_numbers_exhausted(self):
        out = self.root/'out'
        out.mkdir()
        for name in ('甲_精简.spine', '甲_精简_2.spine'):
            (out/name).write_bytes(b'old')
        project = self.root/'project.spine'
        project.write_bytes(b'new')
        with patch.object(P, '_MAX_NUMBER', 2), self.assertRaises(P.ProjectKeyoptError) as caught:
            P._publish(str(project), str(out), '甲')
        self.assertIn('已经编到 2', str(caught.exception))
        self.assertEqual(sorted(path.name for path in out.iterdir()), ['甲_精简.spine', '甲_精简_2.spine'])
        self.assertEqual({(out/name).read_bytes() for name in ('甲_精简.spine', '甲_精简_2.spine')}, {b'old'})


class CleanupTests(TempCase):
    """_remove_tree 删不掉时依次等 0.5 / 1 / 2 秒重试；_sweep_stale_work_dirs 只清理超过时限的残留处理目录。"""

    def test_remove_tree_retries(self):
        with patch.object(P.shutil, 'rmtree') as rmtree, patch.object(P.time, 'sleep') as sleep, \
                patch.object(P.os.path, 'exists', return_value=True):
            P._remove_tree(str(self.root/'work'))
        self.assertEqual(rmtree.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0, 2.0])

    def test_remove_tree_without_wait(self):
        work = self.root/'work'
        (work/'export').mkdir(parents=True)
        (work/'export'/'pet.skel').write_bytes(b'x')
        with patch.object(P.time, 'sleep') as sleep:
            P._remove_tree(str(work))
        self.assertFalse(work.exists())
        sleep.assert_not_called()

    def test_sweep_stale_work_dirs(self):
        stale, fresh = self.root/f'{P._WORK_PREFIX}旧', self.root/f'{P._WORK_PREFIX}新'
        other, loose = self.root/'lumipin-export-旧', self.root/f'{P._WORK_PREFIX}文件'
        for folder in (stale, fresh, other):
            (folder/'export').mkdir(parents=True)
            (folder/'export'/'pet.skel').write_bytes(b'x')
        loose.write_bytes(b'x')
        old = time.time()-P._STALE_SECONDS-60
        for path in (stale, other, loose):
            os.utime(path, (old, old))
        with patch.object(tempfile, 'tempdir', str(self.root)):
            P._sweep_stale_work_dirs()
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         sorted(path.name for path in (fresh, other, loose)))

    @unittest.skipUnless(os.name == 'nt', '目录联接（junction）只在 Windows 上有')
    def test_sweep_skips_junction(self):
        import _winapi
        target = self.root/'真实数据'
        target.mkdir()
        (target/'keep.txt').write_bytes(b'x')
        link = self.root/f'{P._WORK_PREFIX}联接'
        _winapi.CreateJunction(str(target), str(link))
        # 时限设成负数：所有前缀匹配的目录都算过期，联接仍然不能被删，也不能顺着它删到真实数据
        with patch.object(tempfile, 'tempdir', str(self.root)), patch.object(P, '_STALE_SECONDS', -3600):
            P._sweep_stale_work_dirs()
        self.assertTrue(os.path.lexists(link))
        self.assertEqual((target/'keep.txt').read_bytes(), b'x')

    def test_batch_sweeps_before_processing(self):
        with patch.object(P, '_sweep_stale_work_dirs') as sweep, patch.object(P, '_check_environment'), \
                patch.object(P, '_find_spine', return_value=Path('C:/Spine/Spine.com')), \
                patch.object(P, '_run_one_project', return_value=KeyoptFileResult('a.spine', 'failed', error='x')):
            P.run_project_batch(['a.spine'], BakeOptions())
        sweep.assert_called_once_with()


if __name__ == '__main__':
    unittest.main(verbosity=2)
