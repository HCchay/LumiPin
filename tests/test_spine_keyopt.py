"""关键帧精简批处理（run_keyopt_batch）测试。

读写模块 spine38_format 与算法模块 spine_keyopt_engine 先用替身；
真实样例用例在两个模块就绪、样例文件存在时才运行，输出一律写到临时目录。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import builtins
import json
import os
import shutil
import subprocess
import tempfile
import threading
import types
import unittest
from collections import Counter
from dataclasses import dataclass
from unittest.mock import Mock, call, patch

import spine_keyopt
from spine_keyopt import (COLOR_TOL, MAX_FILES, OUTPUT_FOLDER, QUALITY_PX, KeyoptBatchResult, KeyoptFileResult,
                          run_keyopt_batch, run_spine_batch)

SAMPLE_DIR = Path(r'C:\Users\hechun\Desktop\Spine项目\155-宠物抽奖\果实落满篮子_v10_提速范围出生版')
SAMPLE_SKEL = SAMPLE_DIR/'导出'/'pet_lottery.skel.bytes'
SAMPLE_JSON = SAMPLE_DIR/'pet_lottery.json'
NO_ATLAS = '未找到同名 atlas（.atlas.txt / .atlas），只输出了骨架文件'
SAME_AS_SOURCE = '输出文件与源文件相同，请换一个输出目录'
LONG_PREFIX = '\\\\?\\'      # Windows 长路径前缀 \\?\


def fake_modules():
    """构造 spine38_format / spine_keyopt_engine 替身。

    假骨架文件内容为 JSON 对象，字段含义：
    keys 帧数（默认 10）、images / audio 路径、version 版本（默认 3.8.99）、broken 内容损坏、
    engine_error 算法抛 RuntimeError、engine_exc 算法抛指定的内置异常 [类型名, 消息]、
    cancel 算法抛 OptimizeCancelled、set_cancel 算法运行中置位取消事件、
    warnings 算法提示、fractions 算法上报的进度序列。
    """
    fmt = types.ModuleType('spine38_format')
    engine = types.ModuleType('spine_keyopt_engine')
    fmt.loaded, engine.calls = [], []

    class SpineFormatError(ValueError):
        pass

    class SpineVersionError(SpineFormatError):
        pass

    class Unchanged:
        def __repr__(self):
            return 'UNCHANGED'

    unchanged = Unchanged()

    class FakeData:
        def __init__(self, path, content):
            self.path, self.content = path, content
            self.format = 'json' if path.lower().endswith('.json') else 'binary'
            self.version = content.get('version', '3.8.99')
            self.images_path = content.get('images')
            self.audio_path = content.get('audio')
            self.keys = content.get('keys', 10)
            self.path_calls = []

        def key_count(self):
            return self.keys

        def set_json_paths(self, images=unchanged, audio=unchanged):
            self.path_calls.append((images, audio))
            if self.format != 'json':
                return False
            if images is not unchanged:
                self.images_path = images
            if audio is not unchanged:
                self.audio_path = audio
            return True

        def encode(self):
            content = dict(self.content, keys=self.keys, optimized=True)
            for key, value in (('images', self.images_path), ('audio', self.audio_path)):
                if value is None:
                    content.pop(key, None)
                else:
                    content[key] = value
            return json.dumps(content, ensure_ascii=False).encode('utf-8')

    def load_spine_data(path):
        with open(path, 'rb') as stream:
            raw = stream.read()
        try:
            content = json.loads(raw.decode('utf-8'))
        except ValueError:
            raise SpineFormatError('无法识别的 Spine 文件') from None
        if not isinstance(content, dict) or content.get('broken'):
            raise SpineFormatError('骨架数据不完整')
        version = str(content.get('version', '3.8.99'))
        if not version.startswith('3.8'):
            raise SpineVersionError(f'仅支持 Spine 3.8 导出文件（检测到 {version}）')
        data = FakeData(str(path), content)
        fmt.loaded.append(data)
        return data

    class OptimizeCancelled(Exception):
        pass

    @dataclass(frozen=True)
    class OptimizeReport:
        max_world_px: float = 0.0
        max_color: float = 0.0
        warnings: tuple = ()
        channels_changed: int = 0

    def optimize_skeleton(data, tolerance_px, cancel=None, progress=None, color_tolerance=COLOR_TOL):
        engine.calls.append(dict(path=data.path, tolerance=tolerance_px, cancel=cancel,
                                 color_tolerance=color_tolerance))
        content = data.content
        for fraction in content.get('fractions', (0.0, 0.5, 1.0)):
            if progress is not None:
                progress(fraction, f'精简动画 {fraction}')
        if content.get('set_cancel') and cancel is not None:
            cancel.set()
        if content.get('cancel'):
            raise OptimizeCancelled()
        if content.get('engine_error') is not None:
            raise RuntimeError(content['engine_error'])
        if content.get('engine_exc') is not None:
            name, message = content['engine_exc']
            raise getattr(builtins, name)(message)
        data.keys = max(1, data.keys//2)
        return OptimizeReport(0.25, 1.5, tuple(content.get('warnings', ())), 3)

    fmt.SpineFormatError, fmt.SpineVersionError, fmt.UNCHANGED = SpineFormatError, SpineVersionError, unchanged
    fmt.load_spine_data = load_spine_data
    engine.OptimizeCancelled, engine.OptimizeReport = OptimizeCancelled, OptimizeReport
    engine.optimize_skeleton = optimize_skeleton
    return fmt, engine


def atlas_text(*pages, newline='\n'):
    """生成 atlas 文本：每页以空行开头，页面名之后是页面属性与一个区域。"""
    blocks = []
    for number, page in enumerate(pages):
        blocks += ['', page, 'size: 64,64', 'format: RGBA8888', 'filter: Linear,Linear', 'repeat: none',
                   f'region_{number}', '  rotate: false', '  xy: 0, 0', '  size: 8, 8', '  index: -1']
    return newline.join(blocks)+newline


def temp_files(folder):
    """目录下残留的临时文件（.tmp）。"""
    return [str(path) for path in Path(folder).rglob('*.tmp')] if Path(folder).exists() else []


def asset_message(path, own=False):
    """输出会覆盖受保护的 atlas / 贴图时的提示；own=True 表示只有本文件自己用到它。"""
    owner = '本文件用到的' if own else '本批中另一个文件用到的'
    return f'输出文件会覆盖{owner} atlas / 贴图：{path}，请换一个输出目录'


def source_message(path):
    """输出会覆盖本批另一个骨架源文件时的提示。"""
    return f'输出文件会覆盖本批中的另一个源文件：{path}，请换一个输出目录'


def denied(source, target):
    """os.replace 遇到文件被占用时的 PermissionError（带源与目标路径）。"""
    return PermissionError(13, '拒绝访问。', str(source), None, str(target))


def disk_full(source, target):
    """os.replace 遇到磁盘空间不足：不属于 PermissionError，不应重试。"""
    return OSError(28, '磁盘空间不足', str(source), None, str(target))


class KeyoptCase(unittest.TestCase):
    """公共夹具：临时目录 + 两个替身模块。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='keyopt_'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.fmt, self.engine = fake_modules()
        patcher = patch.dict(sys.modules, {'spine38_format': self.fmt, 'spine_keyopt_engine': self.engine})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, relative, content):
        path = self.root/relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, dict):
            content = json.dumps(content, ensure_ascii=False)
        if isinstance(content, str):
            content = content.encode('utf-8')
        path.write_bytes(content)
        return path

    def skeleton(self, relative, **content):
        content.setdefault('keys', 10)
        return self.write(relative, content)

    def png(self, relative, tag=''):
        return self.write(relative, b'\x89PNG\r\n\x1a\n'+(tag or relative).encode('utf-8'))

    def run_batch(self, paths, quality='balanced', output_directory='', cancel=None, progress=True):
        """返回 (结果, 事件列表)；progress=False 时不传回调。"""
        events = []
        result = run_keyopt_batch([str(path) for path in paths], quality, str(output_directory or ''), cancel,
                                  events.append if progress else None)
        return result, events

    @staticmethod
    def read_output(path):
        return json.loads(Path(path).read_bytes().decode('utf-8'))

    def hardlink(self, source, relative):
        """在 relative 处建立 source 的硬链接；文件系统不支持硬链接或不提供文件编号时跳过用例。"""
        target = self.root/relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f'当前文件系统不支持硬链接：{exc}')
        if spine_keyopt._file_id(str(target)) is None:
            self.skipTest('当前文件系统不提供文件编号')
        return target

    def patch_replace(self, failures=None):
        """把 os.replace 换成记录版本（到用例结束为止），返回 [(临时文件名, 目标文件名)]。

        failures：{目标文件名: [异常工厂, ...]}，对该目标的前几次替换依次抛出 工厂(源, 目标) 的结果，用完后正常替换。
        """
        moves, real_replace = [], os.replace
        pending = {name: list(factories) for name, factories in (failures or {}).items()}

        def replace(source, target):
            moves.append((Path(source).name, Path(target).name))
            factories = pending.get(Path(target).name)
            if factories:
                raise factories.pop(0)(source, target)
            return real_replace(source, target)

        patcher = patch.object(spine_keyopt.os, 'replace', side_effect=replace)
        patcher.start()
        self.addCleanup(patcher.stop)
        return moves

    def patch_sleep(self):
        """替换重试前的等待（到用例结束为止），返回 Mock，方便检查等待次数与秒数。"""
        patcher = patch.object(spine_keyopt.time, 'sleep')
        sleep = patcher.start()
        self.addCleanup(patcher.stop)
        return sleep


class OutputTests(KeyoptCase):
    def test_default_output_folder_keeps_name_and_source(self):
        source = self.skeleton('src/hero.skel.bytes', keys=10, warnings=['引擎提示'])
        atlas = self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        image = self.png('src/hero.png')
        original = source.read_bytes()
        result, _ = self.run_batch([source])
        self.assertIsInstance(result, KeyoptBatchResult)
        self.assertEqual((result.success, result.failed, result.cancelled, result.error), (1, 0, 0, ''))
        item = result.items[0]
        folder = self.root/'src'/OUTPUT_FOLDER
        output = folder/'hero.skel.bytes'
        self.assertIsInstance(item, KeyoptFileResult)
        self.assertEqual((item.source, item.status, item.error), (str(source), 'success', ''))
        self.assertEqual((item.output, item.output_dir), (str(output), str(folder)))
        self.assertEqual((item.keys_before, item.keys_after), (10, 5))
        self.assertEqual((item.size_before, item.size_after), (len(original), output.stat().st_size))
        self.assertEqual((item.max_world_px, item.max_color), (0.25, 1.5))
        self.assertEqual(item.warnings, ('引擎提示',))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.read_output(output)['keys'], 5)
        self.assertTrue(self.read_output(output)['optimized'])
        self.assertEqual((folder/'hero.atlas.txt').read_bytes(), atlas.read_bytes())
        self.assertEqual((folder/'hero.png').read_bytes(), image.read_bytes())
        self.assertEqual(temp_files(folder), [])

    def test_custom_absolute_directory(self):
        source = self.skeleton('src/hero.skel')
        target = self.root/'导出'/'子目录'
        result, _ = self.run_batch([source], output_directory='  '+target.as_posix()+'/  ')
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual((item.output, item.output_dir), (str(target/'hero.skel'), str(target)))
        self.assertTrue((target/'hero.skel').is_file())
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER).exists())

    def test_relative_directory_raises(self):
        source = self.skeleton('src/hero.skel')
        for value in ('导出', '.\\导出', '..\\导出', '\\导出', 'C:导出'):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as context:
                    run_keyopt_batch([str(source)], 'balanced', value)
                self.assertIn('完整路径', str(context.exception))
        self.assertEqual(self.engine.calls, [])
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER).exists())
        result, _ = self.run_batch([source], output_directory='   ')
        self.assertEqual(result.items[0].output, str(self.root/'src'/OUTPUT_FOLDER/'hero.skel'))

    def test_output_directory_expands_environment_variables(self):
        source = self.skeleton('src/hero.skel')
        target = self.root/'导出'/'子目录'
        with patch.dict(os.environ, {'KEYOPT_TEST_OUT': str(self.root/'导出')}):
            result, _ = self.run_batch([source], output_directory='%KEYOPT_TEST_OUT%\\子目录')
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual((item.output, item.output_dir), (str(target/'hero.skel'), str(target)))
        self.assertTrue((target/'hero.skel').is_file())

    def test_environment_variable_must_expand_to_full_path(self):
        """展开后仍是相对路径、变量未定义或展开为空，都按不完整路径处理，整批不开始。"""
        source = self.skeleton('src/hero.skel')
        with patch.dict(os.environ, {'KEYOPT_TEST_REL': '相对\\导出', 'KEYOPT_TEST_EMPTY': ''}):
            os.environ.pop('KEYOPT_TEST_MISSING', None)
            for value in ('%KEYOPT_TEST_REL%', '%KEYOPT_TEST_MISSING%\\子目录', '%KEYOPT_TEST_EMPTY%'):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError) as context:
                        run_keyopt_batch([str(source)], 'balanced', value)
                    self.assertIn('完整路径', str(context.exception))
        self.assertEqual(self.engine.calls, [])
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['src'])
        self.assertEqual(sorted(path.name for path in (self.root/'src').iterdir()), ['hero.skel'])

    def test_rerun_overwrites_previous_output(self):
        source = self.skeleton('src/hero.json', keys=10)
        output = self.root/'src'/OUTPUT_FOLDER/'hero.json'
        self.run_batch([source])
        self.assertEqual(self.read_output(output)['keys'], 5)
        self.skeleton('src/hero.json', keys=40)
        result, _ = self.run_batch([source])
        self.assertEqual(result.items[0].status, 'success', result.items[0].error)
        self.assertEqual(self.read_output(output)['keys'], 20)
        self.assertEqual(temp_files(output.parent), [])

    def test_assets_written_before_skeleton_with_fsync(self):
        """先复制 atlas / png、最后写骨架；每个文件 flush + fsync 之后才替换，临时文件用固定短前缀。"""
        source = self.skeleton('src/hero.skel.bytes')
        atlas = self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        image = self.png('src/hero.png')
        log, real_fsync, real_replace = [], os.fsync, os.replace

        def fsync(descriptor):
            log.append(('fsync', os.fstat(descriptor).st_size))    # fsync 时已经写到文件里的字节数
            return real_fsync(descriptor)

        def replace(source_path, target_path):
            log.append(('replace', Path(source_path).name, Path(target_path).name))
            return real_replace(source_path, target_path)

        with patch.object(spine_keyopt.os, 'fsync', side_effect=fsync), \
                patch.object(spine_keyopt.os, 'replace', side_effect=replace):
            result, _ = self.run_batch([source])
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual([entry[0] for entry in log], ['fsync', 'replace']*3)
        self.assertEqual([entry[1] for entry in log if entry[0] == 'fsync'],
                         [len(atlas.read_bytes()), len(image.read_bytes()), item.size_after])
        moves = [entry[1:] for entry in log if entry[0] == 'replace']
        self.assertEqual([target for _, target in moves], ['hero.atlas.txt', 'hero.png', 'hero.skel.bytes'])
        for temp, _ in moves:
            self.assertTrue(temp.startswith('.kopt-') and temp.endswith('.tmp'), temp)
            self.assertNotIn('hero', temp)

    def test_long_file_name_uses_short_temp_name(self):
        """文件名接近 255 个字符时，临时文件名也不能超出长度限制。"""
        name = 'n'*245+'.skel'
        try:
            source = self.skeleton(f'src/{name}')
        except OSError as exc:
            self.skipTest(f'当前环境无法创建长文件名：{exc}')
        out = self.root/'o'
        result, _ = self.run_batch([source], output_directory=out)
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual(self.read_output(out/name)['keys'], 5)
        self.assertEqual(temp_files(out), [])

    def test_quality_maps_to_tolerance(self):
        source = self.skeleton('src/hero.skel')
        for quality, expected in (('precise', 0.1), ('balanced', 0.5), ('compact', 1.0), ('ultra', 0.5),
                                  (None, 0.5), (['compact'], 0.5)):
            with self.subTest(quality=quality):
                self.run_batch([source], quality=quality)
                self.assertEqual(self.engine.calls[-1]['tolerance'], expected)
                self.assertEqual(self.engine.calls[-1]['color_tolerance'], COLOR_TOL)
        self.assertEqual(QUALITY_PX['balanced'], 0.5)

    def test_batch_limits_and_empty_batch(self):
        with self.assertRaises(ValueError):
            run_keyopt_batch(['a.skel']*(MAX_FILES+1))
        events = []
        result = run_keyopt_batch((), progress=events.append)
        self.assertEqual((result.items, result.error, events), ((), '', []))
        result, _ = self.run_batch((self.skeleton('src/hero.skel'),), progress=False)
        self.assertEqual(result.items[0].status, 'success')

    def test_module_top_level_stays_light(self):
        """action_hub 在后台线程导入本模块：顶层不能拉起 numpy / 读写模块 / 算法模块。"""
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import spine_keyopt; '
                'print(sorted(name for name in ("numpy", "spine38_format", "spine_keyopt_engine") '
                'if name in sys.modules))')
        folder = str(Path(__file__).resolve().parents[1])
        completed = subprocess.run([sys.executable, '-c', code, folder], capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), '[]')


class ConflictTests(KeyoptCase):
    def test_output_equal_to_source_is_rejected(self):
        source = self.skeleton('src/hero.skel')
        original = source.read_bytes()
        for value in (str(self.root/'src'), str(self.root/'src').upper()+'\\'):
            with self.subTest(value=value):
                result, events = self.run_batch([source], output_directory=value)
                item = result.items[0]
                self.assertEqual((item.status, item.error), ('failed', '输出文件与源文件相同，请换一个输出目录'))
                self.assertEqual(events, [dict(index=0, status='failed', result=item, fraction=1.0,
                                               message=item.error, elapsed=events[0]['elapsed'])])
        self.assertEqual((self.engine.calls, self.fmt.loaded), ([], []))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(temp_files(self.root), [])

    def test_output_equal_to_another_batch_source_is_rejected(self):
        first = self.skeleton('src/hero.skel', keys=10)
        second = self.skeleton(f'src/{OUTPUT_FOLDER}/hero.skel', keys=4)
        original = second.read_bytes()
        result, _ = self.run_batch([first, second])
        self.assertEqual([item.status for item in result.items], ['failed', 'success'])
        self.assertIn('覆盖本批中的另一个源文件', result.items[0].error)
        self.assertIn(str(second), result.items[0].error)
        self.assertEqual(second.read_bytes(), original)
        self.assertEqual(result.items[1].output, str(self.root/'src'/OUTPUT_FOLDER/OUTPUT_FOLDER/'hero.skel'))
        self.assertEqual([call['path'] for call in self.engine.calls], [str(second)])

    def test_same_output_name_later_item_fails(self):
        first = self.skeleton('a/hero.skel', keys=10)
        second = self.skeleton('b/hero.skel', keys=30)
        out = self.root/'out'
        result, events = self.run_batch([first, second], output_directory=out)
        self.assertEqual([item.status for item in result.items], ['success', 'failed'])
        self.assertIn(str(first), result.items[1].error)
        self.assertEqual(self.read_output(out/'hero.skel')['keys'], 5)
        final = [event for event in events if 'status' in event]
        self.assertEqual([(event['index'], event['status']) for event in final], [(0, 'success'), (1, 'failed')])
        self.assertEqual(final[1]['message'], result.items[1].error.splitlines()[0][:200])

    def test_png_target_conflict_later_item_fails(self):
        self.skeleton('x/a.skel.bytes')
        self.write('x/a.atlas.txt', atlas_text('shared.png'))
        first_png = self.png('x/shared.png', 'x')
        self.skeleton('y/b.skel.bytes')
        self.write('y/b.atlas.txt', atlas_text('shared.png'))
        self.png('y/shared.png', 'y')
        out = self.root/'out'
        result, _ = self.run_batch([self.root/'x/a.skel.bytes', self.root/'y/b.skel.bytes'], output_directory=out)
        self.assertEqual([item.status for item in result.items], ['success', 'failed'])
        self.assertIn('shared.png', result.items[1].error)
        self.assertIn(str(self.root/'x'/'a.skel.bytes'), result.items[1].error)
        self.assertEqual((out/'shared.png').read_bytes(), first_png.read_bytes())
        self.assertFalse((out/'b.skel.bytes').exists())
        self.assertFalse((out/'b.atlas.txt').exists())

    def test_shared_atlas_is_copied_once(self):
        binary = self.skeleton('src/hero.skel.bytes')
        text = self.skeleton('src/hero.json')
        self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        self.png('src/hero.png')
        replaced, real_replace = [], os.replace

        def record(source, target):
            replaced.append(Path(target).name)
            return real_replace(source, target)

        with patch.object(spine_keyopt.os, 'replace', side_effect=record):
            result, _ = self.run_batch([binary, text])
        self.assertEqual([item.status for item in result.items], ['success', 'success'])
        self.assertEqual(sorted(replaced), ['hero.atlas.txt', 'hero.json', 'hero.png', 'hero.skel.bytes'])
        folder = self.root/'src'/OUTPUT_FOLDER
        self.assertEqual(sorted(path.name for path in folder.iterdir()),
                         ['hero.atlas.txt', 'hero.json', 'hero.png', 'hero.skel.bytes'])
        self.assertEqual([item.warnings for item in result.items], [(), ()])

    def test_failed_owner_does_not_block_shared_copy(self):
        """先认领 atlas 的任务读取失败时，后一个任务仍要复制 atlas / png。"""
        self.skeleton('src/hero.skel.bytes', version='4.1.08')
        self.skeleton('src/hero.json')
        self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        self.png('src/hero.png')
        result, _ = self.run_batch([self.root/'src/hero.skel.bytes', self.root/'src/hero.json'])
        self.assertEqual([item.status for item in result.items], ['failed', 'success'])
        folder = self.root/'src'/OUTPUT_FOLDER
        self.assertTrue((folder/'hero.atlas.txt').is_file())
        self.assertTrue((folder/'hero.png').is_file())

    def test_output_over_another_items_atlas_is_rejected_in_both_orders(self):
        """输出目录指到另一个文件的源目录时，不能覆盖它的 atlas / 贴图；与两者在队列里的先后无关。"""
        text = self.skeleton('a/hero.json')
        self.write('a/hero.atlas.txt', atlas_text('hero.png'))
        self.png('a/hero.png', 'a')
        binary = self.skeleton('b/hero.skel')
        atlas = self.write('b/hero.atlas.txt', atlas_text('hero.png', newline='\r\n'))
        image = self.png('b/hero.png', 'b')
        originals = {path: path.read_bytes() for path in (binary, atlas, image)}
        out = self.root/'b'
        for order in ((text, binary), (binary, text)):
            with self.subTest(first=order[0].name):
                result, _ = self.run_batch(order, output_directory=out)
                errors = {Path(item.source).name: (item.status, item.error) for item in result.items}
                self.assertEqual(errors, {'hero.json': ('failed', asset_message(atlas)),
                                          'hero.skel': ('failed', SAME_AS_SOURCE)})
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self.assertFalse((out/'hero.json').exists())
        self.assertEqual((self.engine.calls, temp_files(self.root)), ([], []))

    def test_page_only_collision_is_rejected_in_both_orders(self):
        """只有页面图片会盖住另一个文件的贴图时也要拦住；另一个文件照常处理。"""
        first = self.skeleton('x/a.skel.bytes')
        self.write('x/a.atlas.txt', atlas_text('pages/p.png'))
        self.png('x/pages/p.png', 'x')
        out = self.root/'out'
        second = self.skeleton('out/pages/b.skel.bytes')
        self.write('out/pages/b.atlas.txt', atlas_text('p.png'))
        page = self.png('out/pages/p.png', 'b')
        for order in ((first, second), (second, first)):
            with self.subTest(first=order[0].name):
                result, _ = self.run_batch(order, output_directory=out)
                items = {Path(item.source).name: item for item in result.items}
                self.assertEqual((items['a.skel.bytes'].status, items['a.skel.bytes'].error),
                                 ('failed', asset_message(page)))
                self.assertEqual(items['b.skel.bytes'].status, 'success', items['b.skel.bytes'].error)
                self.assertEqual(page.read_bytes(), b'\x89PNG\r\n\x1a\nb')
        self.assertEqual((out/'p.png').read_bytes(), page.read_bytes())
        self.assertFalse((out/'a.skel.bytes').exists())
        self.assertEqual([call['path'] for call in self.engine.calls], [str(second)]*2)

    def test_failed_plan_still_protects_found_atlas(self):
        """规划时读取 atlas 失败的文件，已经找到的 atlas 仍在保护范围内。"""
        first = self.skeleton('x/a.skel.bytes')
        locked = self.write('x/a.atlas.txt', atlas_text('a.png'))
        second = self.skeleton('y/a.json')
        self.write('y/a.atlas.txt', atlas_text('a.png', newline='\r\n'))
        self.png('y/a.png')
        original, real_pages = locked.read_bytes(), spine_keyopt._atlas_pages

        def pages(atlas):
            if Path(atlas) == locked:
                raise PermissionError(13, '拒绝访问。', atlas)
            return real_pages(atlas)

        with patch.object(spine_keyopt, '_atlas_pages', side_effect=pages):
            for order in ((first, second), (second, first)):
                with self.subTest(first=order[0].name):
                    result, _ = self.run_batch(order, output_directory=self.root/'x')
                    errors = {Path(item.source).name: (item.status, item.error) for item in result.items}
                    self.assertEqual(errors, {'a.skel.bytes': ('failed', f'无法读写文件：拒绝访问。（{locked}）'),
                                              'a.json': ('failed', asset_message(locked))})
        self.assertEqual(locked.read_bytes(), original)
        self.assertEqual(self.engine.calls, [])

    def test_failed_plan_still_protects_its_skeleton(self):
        """规划失败的文件，骨架源文件本身仍在保护范围内。"""
        first = self.skeleton('x/a.skel.bytes')
        second = self.skeleton('y/a.skel.bytes')
        original, real_find = first.read_bytes(), spine_keyopt._find_atlas

        def find(folder, stem, listings):
            if Path(folder) == first.parent:
                raise OSError(5, '设备未就绪', folder)
            return real_find(folder, stem, listings)

        with patch.object(spine_keyopt, '_find_atlas', side_effect=find):
            result, _ = self.run_batch([first, second], output_directory=self.root/'x')
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', f'无法读写文件：设备未就绪（{first.parent}）'), ('failed', source_message(first))])
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(self.engine.calls, [])

    def test_output_over_own_page_is_rejected(self):
        """atlas 同时引用 hero.png 与 关键帧优化/hero.png 时，默认输出会盖住自己的第二张贴图。"""
        source = self.skeleton('src/hero.skel.bytes')
        self.write('src/hero.atlas.txt', atlas_text('hero.png', f'{OUTPUT_FOLDER}/hero.png'))
        self.png('src/hero.png')
        page = self.png(f'src/{OUTPUT_FOLDER}/hero.png', 'old')
        result, _ = self.run_batch([source])
        item = result.items[0]
        self.assertEqual((item.status, item.error), ('failed', asset_message(page, own=True)))
        self.assertEqual(page.read_bytes(), b'\x89PNG\r\n\x1a\nold')
        self.assertEqual(sorted(path.name for path in page.parent.iterdir()), ['hero.png'])
        self.assertEqual(self.engine.calls, [])

    def test_rejected_item_does_not_claim_outputs(self):
        """被拦下的文件不占用输出位置：排在后面、输出同名的文件照常写出。"""
        first = self.skeleton('x/a.skel.bytes')
        self.write('x/a.atlas.txt', atlas_text('pages/p.png'))
        self.png('x/pages/p.png', 'x')
        second = self.skeleton('out/pages/b.skel.bytes')
        self.write('out/pages/b.atlas.txt', atlas_text('p.png'))
        page = self.png('out/pages/p.png', 'b')
        third = self.skeleton('y/a.skel.bytes', keys=30)
        result, _ = self.run_batch([first, second, third], output_directory=self.root/'out')
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', asset_message(page)), ('success', ''), ('success', '')])
        self.assertEqual(self.read_output(self.root/'out'/'a.skel.bytes')['keys'], 15)
        self.assertEqual(page.read_bytes(), b'\x89PNG\r\n\x1a\nb')

    def test_skeleton_listed_as_page_reports_source(self):
        """atlas 把本批的另一个骨架当成贴图引用时，这个文件按骨架保护，提示也按骨架给出。"""
        first = self.skeleton('x/a.skel.bytes')
        self.write('x/a.atlas.txt', atlas_text('b.skel.bytes'))
        second = self.skeleton('x/b.skel.bytes')
        original = second.read_bytes()
        result, _ = self.run_batch([first, second], output_directory=self.root/'x')
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', SAME_AS_SOURCE), ('failed', SAME_AS_SOURCE)])
        self.assertEqual(second.read_bytes(), original)
        self.assertEqual(self.engine.calls, [])


class PathIdentityTests(KeyoptCase):
    """路径比较（长路径前缀）与文件标识兜底（硬链接这类路径不同、实际是同一个文件的情况）。"""

    @unittest.skipUnless(os.name == 'nt', '只有 Windows 有长路径前缀')
    def test_path_key_strips_long_prefixes(self):
        source = self.skeleton('src/hero.skel')
        missing = self.root/'src'/'missing.skel'
        key = spine_keyopt._path_key
        self.assertEqual(key(LONG_PREFIX+str(source)), key(str(source)))
        self.assertEqual(key(LONG_PREFIX+str(missing)), key(str(missing)))
        with patch.object(spine_keyopt.os.path, 'realpath', new=lambda path: path):
            unc = key('\\\\server\\share\\a.skel')
            self.assertEqual(key(LONG_PREFIX+'UNC\\server\\share\\a.skel'), unc)
            self.assertEqual(key(LONG_PREFIX+'unc\\Server\\Share\\A.skel'), unc)
            self.assertEqual(key(LONG_PREFIX+'D:\\x\\a.skel'), key('D:\\x\\a.skel'))

    @unittest.skipUnless(os.name == 'nt', '只有 Windows 有长路径前缀')
    def test_long_prefix_paths_in_batch(self):
        source = self.skeleton('src/hero.skel')
        original = source.read_bytes()
        cases = (([source], LONG_PREFIX+str(self.root/'src')), ([LONG_PREFIX+str(source)], self.root/'src'))
        with patch.object(spine_keyopt, '_file_id', return_value=None):    # 只靠路径比较
            for paths, directory in cases:
                with self.subTest(paths=paths, directory=directory):
                    result, _ = self.run_batch(paths, output_directory=directory)
                    self.assertEqual((result.items[0].status, result.items[0].error), ('failed', SAME_AS_SOURCE))
        self.assertEqual(source.read_bytes(), original)
        result, _ = self.run_batch([source], output_directory=LONG_PREFIX+str(self.root/'out'))
        self.assertEqual(result.items[0].status, 'success', result.items[0].error)
        self.assertEqual(self.read_output(self.root/'out'/'hero.skel')['keys'], 5)

    def test_hard_link_to_own_source_is_rejected(self):
        source = self.skeleton('src/hero.skel')
        original = source.read_bytes()
        linked = self.hardlink(source, 'out/hero.skel')
        result, _ = self.run_batch([source], output_directory=self.root/'out')
        self.assertEqual((result.items[0].status, result.items[0].error), ('failed', SAME_AS_SOURCE))
        self.assertEqual(source.read_bytes(), original)
        self.assertTrue(os.path.samefile(source, linked))
        self.assertEqual(self.engine.calls, [])

    def test_hard_link_to_another_items_source_is_rejected(self):
        first = self.skeleton('a/hero.skel')
        second = self.skeleton('b/other.skel', keys=4)
        original = second.read_bytes()
        linked = self.hardlink(second, 'out/hero.skel')
        result, _ = self.run_batch([first, second], output_directory=self.root/'out')
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', source_message(second)), ('success', '')])
        self.assertEqual(second.read_bytes(), original)
        self.assertTrue(os.path.samefile(second, linked))

    def test_hard_link_to_another_items_page_is_rejected(self):
        first = self.skeleton('a/hero.skel.bytes')
        self.write('a/hero.atlas.txt', atlas_text('tex.png'))
        self.png('a/tex.png', 'a')
        second = self.skeleton('b/other.skel.bytes')
        self.write('b/other.atlas.txt', atlas_text('b_tex.png'))
        page = self.png('b/b_tex.png', 'b')
        self.hardlink(page, 'out/tex.png')
        result, _ = self.run_batch([first, second], output_directory=self.root/'out')
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', asset_message(page)), ('success', '')])
        self.assertEqual(page.read_bytes(), b'\x89PNG\r\n\x1a\nb')
        self.assertFalse((self.root/'out'/'hero.skel.bytes').exists())

    def test_hard_link_to_own_page_only_skips_copy(self):
        """附带文件的目标与源是同一个文件（硬链接）时不算覆盖，只跳过这次复制。"""
        source = self.skeleton('src/hero.skel.bytes')
        self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        image = self.png('src/hero.png')
        linked = self.hardlink(image, 'out/hero.png')
        moves = self.patch_replace()
        result, _ = self.run_batch([source], output_directory=self.root/'out')
        self.assertEqual((result.items[0].status, result.items[0].warnings), ('success', ()))
        self.assertEqual([target for _, target in moves], ['hero.atlas.txt', 'hero.skel.bytes'])
        self.assertTrue(os.path.samefile(linked, image))

    def test_hard_link_shared_with_another_items_page_prefers_own(self):
        """目标、本文件的贴图、另一个文件的贴图是同一个文件时，按本文件的贴图判断，只跳过复制。"""
        image = self.png('src/p.png')
        other = self.skeleton('other/b.skel.bytes')
        self.write('other/b.atlas.txt', atlas_text('p.png'))
        self.hardlink(image, 'other/p.png')
        source = self.skeleton('src/a.skel.bytes')
        self.write('src/a.atlas.txt', atlas_text('p.png'))
        linked = self.hardlink(image, f'src/{OUTPUT_FOLDER}/p.png')
        moves = self.patch_replace()
        result, _ = self.run_batch([other, source])    # 另一个文件排在前面，先登记这个文件标识
        self.assertEqual([(item.status, item.error) for item in result.items], [('success', ''), ('success', '')])
        self.assertEqual([target for _, target in moves],
                         ['b.atlas.txt', 'p.png', 'b.skel.bytes', 'a.atlas.txt', 'a.skel.bytes'])
        self.assertTrue(os.path.samefile(linked, image))

    def test_file_id_needs_existing_file_with_number(self):
        source = self.skeleton('src/hero.skel')
        info = os.stat(source)
        self.assertEqual(spine_keyopt._file_id(str(source)), (info.st_dev, info.st_ino) if info.st_ino else None)
        self.assertIsNone(spine_keyopt._file_id(str(self.root/'missing.skel')))
        self.assertIsNone(spine_keyopt._file_id('bad\0name.skel'))
        with patch.object(spine_keyopt.os, 'stat', return_value=types.SimpleNamespace(st_dev=7, st_ino=0)):
            self.assertIsNone(spine_keyopt._file_id(str(source)))
        with patch.object(spine_keyopt.os, 'stat', return_value=types.SimpleNamespace(st_dev=7, st_ino=9)):
            self.assertEqual(spine_keyopt._file_id(str(source)), (7, 9))

    def test_source_identities_computed_once_per_batch(self):
        paths = []
        for name in ('a', 'b'):
            paths.append(self.skeleton(f'src/{name}.skel.bytes'))
            self.write(f'src/{name}.atlas.txt', atlas_text(f'{name}.png'))
            self.png(f'src/{name}.png')
        self.run_batch(paths)    # 第二次运行时输出都已存在，每个目标都要比较文件标识
        counts, real_id = Counter(), spine_keyopt._file_id

        def counting(path):
            counts[os.path.normcase(os.path.abspath(path))] += 1
            return real_id(path)

        with patch.object(spine_keyopt, '_file_id', side_effect=counting):
            result, _ = self.run_batch(paths)
        self.assertEqual([item.status for item in result.items], ['success', 'success'])
        sources = [self.root/'src'/f'{name}{suffix}' for name in 'ab' for suffix in ('.skel.bytes', '.atlas.txt', '.png')]
        self.assertEqual({path.name: counts[os.path.normcase(str(path))] for path in sources},
                         {path.name: 1 for path in sources})
        targets = [self.root/'src'/OUTPUT_FOLDER/path.name for path in sources]
        self.assertTrue(all(counts[os.path.normcase(str(path))] for path in targets), counts)


class AtlasTests(KeyoptCase):
    def test_atlas_txt_preferred_and_case_insensitive(self):
        source = self.skeleton('src/HERO.Skel.Bytes')
        self.write('src/hero.ATLAS.txt', atlas_text('hero.png'))
        self.write('src/HERO.atlas', atlas_text('other.png'))
        self.png('src/hero.png')
        self.png('src/other.png')
        result, _ = self.run_batch([source])
        item = result.items[0]
        self.assertEqual((item.status, item.warnings), ('success', ()))
        folder = self.root/'src'/OUTPUT_FOLDER
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ['HERO.Skel.Bytes', 'hero.ATLAS.txt', 'hero.png'])

    def test_plain_atlas_used_when_no_txt(self):
        source = self.skeleton('src/hero.skel')
        self.write('src/hero.atlas', atlas_text('hero.png'))
        self.png('src/hero.png')
        result, _ = self.run_batch([source])
        folder = self.root/'src'/OUTPUT_FOLDER
        self.assertEqual(result.items[0].warnings, ())
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ['hero.atlas', 'hero.png', 'hero.skel'])

    def test_png_pages_keep_relative_subpath(self):
        source = self.skeleton('src/hero.skel.bytes')
        atlas = self.write('src/hero.atlas.txt', '\ufeff'+atlas_text('pages/hero.png', 'hero2.png', 'pages/hero.png',
                                                                      newline='\r\n'))
        first, second = self.png('src/pages/hero.png'), self.png('src/hero2.png')
        out = self.root/'out'
        result, _ = self.run_batch([source], output_directory=out)
        self.assertEqual((result.items[0].status, result.items[0].warnings), ('success', ()))
        self.assertEqual((out/'hero.atlas.txt').read_bytes(), atlas.read_bytes())
        self.assertEqual((out/'pages'/'hero.png').read_bytes(), first.read_bytes())
        self.assertEqual((out/'hero2.png').read_bytes(), second.read_bytes())

    def test_page_warnings_do_not_stop_processing(self):
        source = self.skeleton('src/hero.skel.bytes')
        outside = self.png('outside.png')
        absolute = self.png('abs/abs.png')
        self.write('src/hero.atlas.txt', atlas_text('../outside.png', str(absolute), '/rooted.png', 'missing.png',
                                                    'sub/../hero.png'))
        self.png('src/hero.png')
        out = self.root/'out'
        result, _ = self.run_batch([source], output_directory=out)
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual(item.warnings, ('atlas 引用的图片路径超出所在文件夹，未复制：../outside.png',
                                         f'atlas 引用的图片路径超出所在文件夹，未复制：{absolute}',
                                         'atlas 引用的图片路径超出所在文件夹，未复制：/rooted.png',
                                         '未找到 atlas 引用的图片：missing.png'))
        self.assertEqual(sorted(path.name for path in out.iterdir()), ['hero.atlas.txt', 'hero.png', 'hero.skel.bytes'])
        self.assertTrue(outside.is_file() and absolute.is_file())
        self.assertFalse((self.root/'abs'/OUTPUT_FOLDER).exists())

    def test_binary_without_atlas_warns_json_does_not(self):
        binary = self.skeleton('src/hero.skel.bytes', warnings=['引擎提示'])
        text = self.skeleton('src/other.json')
        result, _ = self.run_batch([binary, text])
        self.assertEqual([item.status for item in result.items], ['success', 'success'])
        self.assertEqual(result.items[0].warnings, ('引擎提示', NO_ATLAS))
        self.assertEqual(result.items[1].warnings, ())
        folder = self.root/'src'/OUTPUT_FOLDER
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ['hero.skel.bytes', 'other.json'])


class JsonPathTests(KeyoptCase):
    def path_calls(self):
        return [call for data in self.fmt.loaded for call in data.path_calls]

    def test_images_relative_to_default_output(self):
        source = self.skeleton('src/hero.json', images='./images/')
        result, _ = self.run_batch([source])
        self.assertEqual(result.items[0].status, 'success', result.items[0].error)
        self.assertEqual(self.read_output(result.items[0].output)['images'], '../images/')
        self.assertEqual(self.path_calls(), [('../images/', self.fmt.UNCHANGED)])
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER/'images').exists())

    def test_paths_without_trailing_slash_and_audio(self):
        cases = (('images', './audio', '../images', '../audio'),
                 ('images\\', 'sounds\\', '../images/', '../sounds/'),
                 ('./', '', '../', '../'))
        for number, (images, audio, new_images, new_audio) in enumerate(cases):
            with self.subTest(images=images, audio=audio):
                source = self.skeleton(f'src{number}/hero.json', images=images, audio=audio)
                result, _ = self.run_batch([source])
                content = self.read_output(result.items[0].output)
                self.assertEqual((content['images'], content['audio']), (new_images, new_audio))

    def test_custom_output_directory_relpath(self):
        source = self.skeleton('src/hero.json', images='./images/', audio='../shared/audio')
        result, _ = self.run_batch([source], output_directory=self.root/'out'/'深层')
        content = self.read_output(result.items[0].output)
        self.assertEqual(content['images'], '../../src/images/')
        self.assertEqual(content['audio'], '../../shared/audio')

    def test_cross_drive_uses_absolute_path(self):
        source = self.skeleton('src/hero.json', images='./images/', audio='audio')
        with patch.object(spine_keyopt.os.path, 'relpath', side_effect=ValueError('path is on mount D:')):
            result, _ = self.run_batch([source], output_directory=self.root/'out')
        content = self.read_output(result.items[0].output)
        folder = (self.root/'src').as_posix()
        self.assertEqual((content['images'], content['audio']), (folder+'/images/', folder+'/audio'))

    def test_empty_paths_point_back_to_json_folder(self):
        """images / audio 为空字符串或只有空白时表示 JSON 所在目录，和 "./" 一样改写并补上结尾 "/"。"""
        source = self.skeleton('src0/hero.json', images='', audio='  ')
        result, _ = self.run_batch([source])
        content = self.read_output(result.items[0].output)
        self.assertEqual((content['images'], content['audio']), ('../', '../'))
        self.assertEqual(self.path_calls(), [('../', '../')])
        source = self.skeleton('src1/hero.json', images='')
        result, _ = self.run_batch([source], output_directory=self.root/'out'/'深层')
        content = self.read_output(result.items[0].output)
        self.assertEqual(content['images'], '../../src1/')
        self.assertNotIn('audio', content)
        self.assertEqual(self.path_calls()[-1], ('../../src1/', self.fmt.UNCHANGED))
        source = self.skeleton('src2/hero.json', images=' ', audio='')
        with patch.object(spine_keyopt.os.path, 'relpath', side_effect=ValueError('path is on mount D:')):
            result, _ = self.run_batch([source], output_directory=self.root/'out')
        content = self.read_output(result.items[0].output)
        folder = (self.root/'src2').as_posix()+'/'
        self.assertEqual((content['images'], content['audio']), (folder, folder))

    def test_absolute_and_missing_paths_unchanged(self):
        """绝对路径不改；字段不存在或为 null 时不动，也不新增字段。"""
        absolute = (self.root/'assets'/'images').as_posix()+'/'
        cases = (dict(images=absolute, audio='D:\\audio\\'), dict(images='/rooted/images/'), dict(images=None), dict())
        for number, content in enumerate(cases):
            with self.subTest(content=content):
                source = self.skeleton(f'src{number}/hero.json', **content)
                result, _ = self.run_batch([source])
                self.assertEqual(result.items[0].status, 'success', result.items[0].error)
                output = self.read_output(result.items[0].output)
                kept = {key: value for key, value in content.items() if value is not None}
                self.assertEqual({key: output[key] for key in ('images', 'audio') if key in output}, kept)
        self.assertEqual(self.path_calls(), [])

    def test_binary_paths_not_rewritten(self):
        source = self.skeleton('src/hero.skel.bytes', images='./images/', audio='./audio/')
        result, _ = self.run_batch([source])
        content = self.read_output(result.items[0].output)
        self.assertEqual((content['images'], content['audio']), ('./images/', './audio/'))
        self.assertEqual(self.path_calls(), [])


class FailureTests(KeyoptCase):
    def test_load_errors_only_fail_that_item(self):
        paths = [self.skeleton('src/new.skel', version='4.1.08'), self.skeleton('src/broken.skel', broken=True),
                 self.root/'src'/'missing.skel', self.write('src/garbage.skel', b'\x00\x01\x02'),
                 self.skeleton('src/ok.skel')]
        result, _ = self.run_batch(paths)
        self.assertEqual([item.status for item in result.items], ['failed']*4+['success'])
        errors = [item.error for item in result.items]
        self.assertEqual(errors[0], '仅支持 Spine 3.8 导出文件（检测到 4.1.08）')
        self.assertEqual(errors[1], '骨架数据不完整')
        self.assertTrue(errors[2].startswith('无法读写文件：'), errors[2])
        self.assertIn('missing.skel', errors[2])
        self.assertEqual(errors[3], '无法识别的 Spine 文件')
        self.assertEqual((result.success, result.failed), (1, 4))
        self.assertEqual([call['path'] for call in self.engine.calls], [str(paths[4])])
        self.assertEqual(sorted(path.name for path in (self.root/'src'/OUTPUT_FOLDER).iterdir()), ['ok.skel'])

    def test_engine_exception_only_fails_that_item(self):
        paths = [self.skeleton('src/a.skel', engine_error='算法出错'), self.skeleton('src/b.skel', engine_error=''),
                 self.skeleton('src/c.skel')]
        result, _ = self.run_batch(paths)
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', '精简时出现内部错误（RuntimeError）：算法出错'),
                          ('failed', '精简时出现内部错误（RuntimeError）'), ('success', '')])
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER/'a.skel').exists())

    def test_unexpected_exception_messages(self):
        """内存不足单独提示；ValueError 保留原文（为空时用类型名）；其他意外异常带上类型名。"""
        paths = [self.skeleton('src/memory.skel', engine_exc=['MemoryError', '']),
                 self.skeleton('src/value.skel', engine_exc=['ValueError', '时间轴数据异常']),
                 self.skeleton('src/empty.skel', engine_exc=['ValueError', '']),
                 self.skeleton('src/key.skel', engine_exc=['KeyError', 'bones']),
                 self.skeleton('src/ok.skel')]
        result, events = self.run_batch(paths)
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('failed', '内存不足，无法处理这个文件'), ('failed', '时间轴数据异常'), ('failed', 'ValueError'),
                          ('failed', "精简时出现内部错误（KeyError）：'bones'"), ('success', '')])
        final = [event['message'] for event in events if 'status' in event]
        self.assertEqual(final, [item.error for item in result.items[:4]]+['完成'])

    def test_unexpected_planning_error_message(self):
        source = self.skeleton('src/hero.skel')
        with patch.object(spine_keyopt, '_find_atlas', side_effect=RuntimeError('目录缓存异常')):
            result, _ = self.run_batch([source])
        self.assertEqual((result.items[0].status, result.items[0].error),
                         ('failed', '精简时出现内部错误（RuntimeError）：目录缓存异常'))
        self.assertEqual(self.engine.calls, [])

    def test_write_failure_leaves_no_temp_and_keeps_old_output(self):
        source = self.skeleton('src/hero.skel', keys=10)
        output = self.root/'src'/OUTPUT_FOLDER/'hero.skel'
        self.run_batch([source])
        old = output.read_bytes()
        self.skeleton('src/hero.skel', keys=40)
        sleep = self.patch_sleep()
        moves = self.patch_replace({'hero.skel': [denied]*4})
        result, _ = self.run_batch([source, self.skeleton('src/next.skel')])
        item = result.items[0]
        self.assertEqual(item.status, 'failed')
        self.assertTrue(item.error.startswith('无法读写文件：拒绝访问。'), item.error)
        self.assertIn(str(output), item.error)
        self.assertEqual(output.read_bytes(), old)
        self.assertEqual(temp_files(self.root), [])
        self.assertEqual(result.items[1].status, 'success')
        self.assertEqual([target for _, target in moves].count('hero.skel'), 4)    # 首次 + 重试 3 次
        self.assertEqual(sleep.call_args_list, [call(0.2)]*3)

    def test_replace_retries_permission_error_then_succeeds(self):
        source = self.skeleton('src/hero.skel', keys=10)
        sleep = self.patch_sleep()
        moves = self.patch_replace({'hero.skel': [denied, denied]})
        result, _ = self.run_batch([source])
        self.assertEqual(result.items[0].status, 'success', result.items[0].error)
        self.assertEqual([target for _, target in moves], ['hero.skel']*3)
        self.assertEqual(len({temp for temp, _ in moves}), 1)
        self.assertEqual(sleep.call_args_list, [call(0.2)]*2)
        self.assertEqual(self.read_output(self.root/'src'/OUTPUT_FOLDER/'hero.skel')['keys'], 5)
        self.assertEqual(temp_files(self.root), [])

    def test_copy_failure_marks_item_failed(self):
        source = self.skeleton('src/hero.skel.bytes')
        self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        self.png('src/hero.png')
        sleep = self.patch_sleep()
        moves = self.patch_replace({'hero.png': [disk_full]})
        result, _ = self.run_batch([source])
        self.assertEqual(result.items[0].status, 'failed')
        self.assertTrue(result.items[0].error.startswith('无法读写文件：磁盘空间不足'), result.items[0].error)
        self.assertEqual(temp_files(self.root), [])
        self.assertEqual([target for _, target in moves], ['hero.atlas.txt', 'hero.png'])    # 不重试，骨架也不写
        sleep.assert_not_called()
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER/'hero.skel.bytes').exists())

    def test_copy_failure_keeps_previous_skeleton(self):
        """骨架最后写：附带文件复制失败时，上一次输出的骨架保持不动。"""
        source = self.skeleton('src/hero.skel.bytes', keys=10)
        self.write('src/hero.atlas.txt', atlas_text('hero.png'))
        self.png('src/hero.png')
        output = self.root/'src'/OUTPUT_FOLDER/'hero.skel.bytes'
        self.run_batch([source])
        self.skeleton('src/hero.skel.bytes', keys=40)
        self.patch_replace({'hero.png': [disk_full]})
        result, _ = self.run_batch([source])
        self.assertEqual(result.items[0].status, 'failed')
        self.assertEqual(self.read_output(output)['keys'], 5)
        self.assertEqual(temp_files(self.root), [])

    def test_progress_callback_error_is_ignored(self):
        def broken(event):
            raise RuntimeError('界面已关闭')

        result = run_keyopt_batch([str(self.skeleton('src/hero.skel'))], progress=broken)
        self.assertEqual(result.items[0].status, 'success', result.items[0].error)

    def test_import_failure_is_reported(self):
        with patch.dict(sys.modules, {'spine_keyopt_engine': None}):
            with self.assertRaises(RuntimeError) as context:
                run_keyopt_batch([str(self.skeleton('src/hero.skel'))])
        self.assertIn('无法加载关键帧精简模块', str(context.exception))


class CancelEventTests(KeyoptCase):
    def test_cancel_before_start_marks_all_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        paths = [self.skeleton('src/a.skel'), self.skeleton('src/b.json')]
        result, events = self.run_batch(paths, cancel=cancel)
        self.assertEqual([(item.status, item.error) for item in result.items], [('cancelled', '未开始')]*2)
        self.assertEqual((result.cancelled, self.engine.calls, self.fmt.loaded), (2, [], []))
        self.assertEqual([(event['index'], event['status'], event['message']) for event in events],
                         [(0, 'cancelled', '未开始'), (1, 'cancelled', '未开始')])
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER).exists())

    def test_optimize_cancelled_stops_following_files(self):
        cancel = threading.Event()
        paths = [self.skeleton('src/a.skel'), self.skeleton('src/b.skel', cancel=True), self.skeleton('src/c.skel')]
        result, events = self.run_batch(paths, cancel=cancel)
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('success', ''), ('cancelled', '已取消'), ('cancelled', '未开始')])
        self.assertEqual([call['path'] for call in self.engine.calls], [str(paths[0]), str(paths[1])])
        self.assertIs(self.engine.calls[0]['cancel'], cancel)
        self.assertEqual([(event['index'], event['status']) for event in events if 'status' in event],
                         [(0, 'success'), (1, 'cancelled'), (2, 'cancelled')])
        self.assertFalse((self.root/'src'/OUTPUT_FOLDER/'b.skel').exists())

    def test_cancel_set_during_file_skips_following(self):
        cancel = threading.Event()
        paths = [self.skeleton('src/a.skel', set_cancel=True), self.skeleton('src/b.skel')]
        result, _ = self.run_batch(paths, cancel=cancel)
        self.assertEqual([(item.status, item.error) for item in result.items],
                         [('success', ''), ('cancelled', '未开始')])
        self.assertTrue((self.root/'src'/OUTPUT_FOLDER/'a.skel').is_file())

    def test_events_shape_and_monotonic_fraction(self):
        paths = [self.skeleton('src/a.skel', fractions=[0.0, 0.6, 0.3, 'x', float('nan'), 1.0]),
                 self.skeleton('src/b.json')]
        result, events = self.run_batch(paths)
        self.assertEqual([event['index'] for event in events], sorted(event['index'] for event in events))
        for index in range(2):
            mine = [event for event in events if event['index'] == index]
            final = mine[-1]
            self.assertEqual((final['status'], final['fraction'], final['message']), ('success', 1.0, '完成'))
            self.assertIs(final['result'], result.items[index])
            running = mine[:-1]
            self.assertTrue(running)
            for event in running:
                self.assertNotIn('status', event)
                self.assertIsInstance(event['message'], str)
                self.assertTrue(event['message'])
                self.assertTrue(0.0 <= event['fraction'] <= 1.0)
                self.assertGreaterEqual(event['elapsed'], 0)
            fractions = [event['fraction'] for event in mine]
            self.assertEqual(fractions, sorted(fractions))
            self.assertEqual((running[0]['fraction'], running[-1]['fraction']), (0.05, 0.95))
        messages = [event['message'] for event in events if event['index'] == 0]
        self.assertIn('精简动画 0.6', messages)
        self.assertAlmostEqual(max(event['fraction'] for event in events
                                   if event['index'] == 0 and event['message'].startswith('精简动画')), 0.9)


class SpineBatchIntegrationTests(KeyoptCase):
    @staticmethod
    def bake_mock():
        from spine_bake import BakeBatchResult, BakeFileResult
        return Mock(side_effect=lambda files, *args: BakeBatchResult(
            tuple(BakeFileResult(path, 'success') for path in files), 'request.json'))

    def test_mixed_queue_runs_real_keyopt_then_bake(self):
        from spine_bake import BakeBatchResult, BakeFileResult, BakeOptions
        paths = (str(self.skeleton('src/a.skel', keys=8)), str(self.root/'src'/'b.spine'),
                 str(self.skeleton('src/c.json', keys=6, images='./images/')), str(self.root/'src'/'d.SPINE'))
        calls = []

        def bake(files, options, directory, cancel, progress):
            calls.append(files)
            progress(dict(index=1, message='物理采样', fraction=.5))
            return BakeBatchResult(tuple(BakeFileResult(path, 'success') for path in files), 'request.json')

        events = []
        options = BakeOptions(quality='compact', output_directory='')
        result = run_spine_batch(paths, options, self.root/'data', threading.Event(), events.append, bake)
        self.assertEqual(calls, [(paths[1], paths[3])])
        self.assertEqual([type(item) for item in result.items],
                         [KeyoptFileResult, BakeFileResult, KeyoptFileResult, BakeFileResult])
        self.assertEqual([item.source for item in result.items], list(paths))
        self.assertEqual((result.success, result.failed, result.error), (4, 0, ''))
        self.assertEqual([call['tolerance'] for call in self.engine.calls], [1.0, 1.0])
        folder = self.root/'src'/OUTPUT_FOLDER
        self.assertEqual((result.items[0].output, result.items[2].output), (str(folder/'a.skel'), str(folder/'c.json')))
        self.assertEqual(self.read_output(folder/'c.json')['images'], '../images/')
        final = [(event['index'], event['status']) for event in events if 'status' in event]
        self.assertEqual(final, [(0, 'success'), (2, 'success')])
        self.assertEqual({event['index'] for event in events if 'status' not in event}, {0, 2, 3})

    def test_relative_output_directory_rejects_whole_batch(self):
        """有数据文件时先校验输出目录：不是完整路径就直接抛 ValueError，烘焙与精简都不开始。"""
        from spine_bake import BakeOptions
        paths = (str(self.skeleton('src/a.skel')), str(self.root/'src'/'b.spine'))
        bake, events = Mock(), []
        with patch.dict(os.environ, {'KEYOPT_TEST_REL': '相对\\导出'}):
            for value in ('导出', '\\导出', 'C:导出', '%KEYOPT_TEST_REL%'):
                with self.subTest(value=value):
                    options = BakeOptions(quality='balanced', output_directory=value)
                    with self.assertRaises(ValueError) as context:
                        run_spine_batch(paths, options, self.root/'data', threading.Event(), events.append, bake)
                    self.assertIn('完整路径', str(context.exception))
        bake.assert_not_called()
        self.assertEqual((events, self.engine.calls, self.fmt.loaded), ([], [], []))
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ['src'])
        self.assertEqual(sorted(path.name for path in (self.root/'src').iterdir()), ['a.skel'])

    def test_bake_only_queue_leaves_directory_check_to_bake(self):
        """只有 .spine 时不在这里校验输出目录，交给烘焙流程自己处理。"""
        from spine_bake import BakeOptions
        paths = (str(self.root/'src'/'b.spine'),)
        bake = self.bake_mock()
        options = BakeOptions(quality='balanced', output_directory='导出')
        result = run_spine_batch(paths, options, self.root/'data', threading.Event(), None, bake)
        bake.assert_called_once()
        self.assertEqual(([item.status for item in result.items], result.error), (['success'], ''))
        self.assertEqual(self.engine.calls, [])

    def test_mixed_queue_expands_output_directory(self):
        from spine_bake import BakeOptions
        paths = (str(self.skeleton('src/a.skel')), str(self.root/'src'/'b.spine'))
        bake = self.bake_mock()
        with patch.dict(os.environ, {'KEYOPT_TEST_OUT': str(self.root/'导出')}):
            options = BakeOptions(quality='balanced', output_directory='%KEYOPT_TEST_OUT%')
            result = run_spine_batch(paths, options, self.root/'data', threading.Event(), None, bake)
        self.assertEqual([item.status for item in result.items], ['success', 'success'])
        self.assertEqual(result.items[0].output, str(self.root/'导出'/'a.skel'))
        bake.assert_called_once()


def _real_modules_ready():
    """两个真实模块都能导入且接口已就绪（读写 / 算法子代理完成之前跳过真实样例用例）。"""
    try:
        import spine38_format
        import spine_keyopt_engine
    except Exception:
        return False
    return hasattr(spine38_format, 'load_spine_data') and hasattr(spine_keyopt_engine, 'optimize_skeleton')


@unittest.skipUnless(SAMPLE_SKEL.is_file() and SAMPLE_JSON.is_file() and _real_modules_ready(),
                     '读写 / 精简模块未就绪，或样例文件不存在')
class RealSampleTests(unittest.TestCase):
    """真实样例：输出目录一律是临时目录，样例所在文件夹不能有任何新增或改动。"""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix='keyopt_real_'))
        self.addCleanup(shutil.rmtree, self.out, True)
        self.before = self.snapshot()

    @staticmethod
    def snapshot():
        state = {}
        for folder in (SAMPLE_DIR, SAMPLE_SKEL.parent):
            for path in folder.iterdir():
                stat = path.stat()
                state[str(path)] = (path.is_dir(), stat.st_size if path.is_file() else 0, stat.st_mtime_ns)
        return state

    def assert_samples_untouched(self):
        self.assertEqual(self.snapshot(), self.before)

    def test_binary_sample_with_atlas_and_png(self):
        from spine38_format import load_spine_data
        out = self.out/'二进制'
        events = []
        result = run_keyopt_batch([str(SAMPLE_SKEL)], 'balanced', str(out), threading.Event(), events.append)
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual((item.output, item.output_dir), (str(out/'pet_lottery.skel.bytes'), str(out)))
        for name in ('pet_lottery.atlas.txt', 'pet_lottery.png'):
            self.assertEqual((out/name).read_bytes(), (SAMPLE_SKEL.parent/name).read_bytes())
        self.assertFalse(any('atlas' in text for text in item.warnings), item.warnings)
        self.assertLess(item.keys_after, item.keys_before)
        self.assertEqual(item.size_before, SAMPLE_SKEL.stat().st_size)
        self.assertEqual(item.size_after, (out/'pet_lottery.skel.bytes').stat().st_size)
        reloaded = load_spine_data(item.output)
        self.assertEqual(reloaded.format, 'binary')
        self.assertEqual(reloaded.key_count(), item.keys_after)
        self.assertEqual(events[-1]['status'], 'success')
        self.assert_samples_untouched()

    def test_json_sample_images_point_back(self):
        from spine38_format import load_spine_data
        out = self.out/'json'
        result = run_keyopt_batch([str(SAMPLE_JSON)], 'balanced', str(out))
        item = result.items[0]
        self.assertEqual(item.status, 'success', item.error)
        self.assertEqual(item.output, str(out/'pet_lottery.json'))
        self.assertLess(item.keys_after, item.keys_before)
        reloaded = load_spine_data(item.output)
        self.assertEqual(reloaded.format, 'json')
        self.assertEqual(reloaded.key_count(), item.keys_after)
        expected = os.path.relpath(SAMPLE_DIR/'images', out).replace('\\', '/')+'/'
        self.assertEqual(reloaded.images_path, expected)
        self.assertEqual(os.path.normcase(os.path.realpath(out/expected)),
                         os.path.normcase(os.path.realpath(SAMPLE_DIR/'images')))
        self.assertEqual(sorted(path.name for path in out.iterdir()), ['pet_lottery.json'])
        self.assert_samples_untouched()


if __name__ == '__main__':
    unittest.main()
