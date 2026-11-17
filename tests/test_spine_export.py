"""Spine 后端行为测试；模拟产物，不替代真实 Spine 验收。"""
import json
import builtins
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import spine_export as s


def make_output(root, pages=1, size=(16, 16), declaration=None):
    root = Path(root)
    # 有效的 3.8 二进制头。此处不是完整骨架；原生兼容性另作真实验收。
    (root / 'hero.skel.bytes').write_bytes(b'\x02h\x073.8.84' + struct.pack('>ffff', 0, 0, 16, 16) + b'\0' * 80)
    blocks = []
    for i in range(pages):
        name = 'page %d.png' % i
        Image.new('RGBA', size, (255, 0, 0, 255)).save(root / name)
        wh = declaration or '%d,%d' % size
        blocks.append('%s\nsize: %s\nformat: RGBA8888\nregion.png\n  rotate: false\n  xy: 0,0\n' % (name, wh))
    (root / 'hero.atlas.txt').write_text('\n'.join(blocks), encoding='utf-8')


class SpineExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lumipin-spine-test-')
        self.root = Path(self.temp.name)
        self.project = self.root / '中文 & 空格 [工程].spine'
        self.project.write_bytes(b'fixture')
        self.target = self.root / 'hero_导出'

    def tearDown(self):
        self.temp.cleanup()

    def batch(self, runner, paths=None, cancel=None, progress=None):
        with patch.object(s, '_preflight', return_value='fake.exe'), patch.object(s, '_probe', return_value=('hero',)), patch.object(s, '_run_spine', side_effect=runner):
            return s.export_spine_batch(paths or [self.project], cancel=cancel, progress=progress)

    def old(self):
        self.target.mkdir()
        (self.target / 'old.txt').write_text('keep')

    def assert_old(self):
        self.assertEqual((self.target / 'old.txt').read_text(), 'keep')
        self.assertFalse(list(self.root.glob('.lumipin-spine-*')))

    def test_path_normalization_special_paths_and_dedupe(self):
        self.assertEqual(s.validate_spine_files([str(self.project), self.project]), [self.project.resolve()])
        for paths in ([], [''], [self.root], [self.root / 'none.spine'], [self.root / 'x.png']):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                s.validate_spine_files(paths)

    def test_defaults_and_invalid_options(self):
        self.assertEqual((s.SpineOptions().max_page, s.SpineOptions().packing, s.SpineOptions().premultiply_alpha),
                         (1024, 'polygons', False))
        for options in (s.SpineOptions(max_page=300), s.SpineOptions(packing='bad'), s.SpineOptions(timeout=0),
                        s.SpineOptions(version='4.3'), s.SpineOptions(premultiply_alpha='no')):
            result = s.export_spine_batch([self.project], options)
            self.assertEqual(result.failed, 1)

    def test_missing_program_is_clear_and_preserves_old(self):
        self.old()
        result = s.export_spine_batch([self.project], s.SpineOptions(spine_exe=str(self.root / 'no.exe')))
        self.assertIn('找不到 Spine', result.items[0].error)
        self.assert_old()

    def test_missing_cached_version_never_starts_process(self):
        with patch.object(s, 'find_spine_executable', return_value='fake'), patch.object(s.Path, 'home', return_value=self.root), patch.object(s.subprocess, 'Popen') as popen:
            result = s.export_spine_batch([self.project])
        self.assertIn('版本缓存', result.items[0].error)
        popen.assert_not_called()

    def test_single_success_backup_and_progress(self):
        self.old()
        events, scales = [], []

        def runner(exe, version, project, settings, *args):
            self.assertEqual(project, self.project.resolve())
            pack = settings['packAtlas']
            self.assertIs(pack['premultiplyAlpha'], False)
            self.assertIs(pack['bleed'], True)
            scales.append(pack['scale'][0])
            make_output(settings['output'])

        batch = self.batch(runner, progress=events.append)
        self.assertEqual((batch.success, batch.failed, batch.cancelled, batch.skipped), (1, 0, 0, 0))
        item = batch.items[0]
        self.assertEqual(item.scale, 1)
        self.assertEqual(scales, [1])
        self.assertEqual((Path(item.backup_dir) / 'old.txt').read_text(), 'keep')
        self.assertTrue(s._verify(item.output_dir, 1024)[0])
        self.assertEqual(events[0]['index'], 1)
        self.assertEqual(events[-1]['status'], 'success')

    def test_premultiply_alpha_option_toggles_pack_bleed(self):
        packs = []

        def runner(exe, version, project, settings, *args):
            packs.append(dict(settings['packAtlas']))
            make_output(settings['output'])

        with patch.object(s, '_preflight', return_value='fake.exe'), patch.object(s, '_probe', return_value=('hero',)), patch.object(s, '_run_spine', side_effect=runner):
            res_straight = s.export_spine_batch([self.project], s.SpineOptions(premultiply_alpha=False))
            res_pma = s.export_spine_batch([self.project], s.SpineOptions(premultiply_alpha=True))
        self.assertEqual((res_straight.success, res_pma.success), (1, 1))
        self.assertEqual((packs[0]['premultiplyAlpha'], packs[0]['bleed']), (False, True))
        self.assertEqual((packs[1]['premultiplyAlpha'], packs[1]['bleed']), (True, False))

    def test_multiple_projects_failed_item_continues_and_duplicate_skips(self):
        second = self.root / '第二个.spine'
        second.write_bytes(b'fixture')
        calls = []

        def runner(exe, version, project, settings, *args):
            calls.append(project)
            if project == self.project:
                raise RuntimeError('license failure')
            make_output(settings['output'])

        batch = self.batch(runner, [self.project, self.root / 'bad.png', second, second])
        self.assertEqual([x.status for x in batch.items], ['failed', 'failed', 'success', 'skipped'])
        self.assertEqual(calls, [self.project, second])

    def test_invalid_product_does_not_replace_old(self):
        self.old()

        def runner(exe, version, project, settings, *args):
            make_output(settings['output'])
            (Path(settings['output']) / 'hero.skel.bytes').write_bytes(b'skeleton')

        result = self.batch(runner)
        self.assertIn('二进制', result.items[0].error)
        self.assert_old()

    def test_atlas_regions_pages_dimensions_and_corrupt_png(self):
        make_output(self.root)
        self.assertEqual(s._verify(self.root, 512), (True, [(16, 16)]))
        self.assertFalse(s._verify(self.root, 8)[0])
        make_output(self.root, pages=2)
        self.assertFalse(s._verify(self.root, 512)[0])
        (self.root / 'page 1.png').unlink()
        make_output(self.root, declaration='32,16')
        with self.assertRaisesRegex(RuntimeError, '声明尺寸'):
            s._verify(self.root, 512)
        make_output(self.root)
        png = self.root / 'page 0.png'
        png.write_bytes(png.read_bytes()[:24])
        with self.assertRaises(Exception):
            s._verify(self.root, 512)

    def test_atlas_path_escape_rejected(self):
        make_output(self.root)
        p = self.root / 'hero.atlas.txt'
        p.write_text(p.read_text().replace('page 0.png', '../page.png'))
        with self.assertRaisesRegex(RuntimeError, '超出'):
            s._verify(self.root, 512)

    def test_quality_retry_keeps_best_verified_result(self):
        scales = []

        def runner(exe, version, project, settings, *args):
            scales.append(settings['packAtlas']['scale'][0])
            if len(scales) == 3:
                raise RuntimeError('Spine integrity check failed')
            make_output(settings['output'], pages=2 if len(scales) == 1 else 1)

        result = self.batch(runner)
        self.assertEqual(scales, [1, .75, .875])
        self.assertEqual(result.items[0].scale, .75)
        self.assertEqual(result.success, 1)

    def test_search_stops_at_interval_and_scale_floor(self):
        scales = []

        def runner(exe, version, project, settings, *args):
            scale = settings['packAtlas']['scale'][0]
            scales.append(scale)
            make_output(settings['output'], pages=1 if scale <= .75 else 2)

        self.assertEqual(self.batch(runner).success, 1)
        self.assertEqual(scales, [1, .75, .875, .8125, .7812, .7656, .7578])
        scales.clear()

        def no_fit(exe, version, project, settings, *args):
            scales.append(settings['packAtlas']['scale'][0])
            raise s.ImageTooLarge('image too large')

        self.assertEqual(self.batch(no_fit).failed, 1)
        self.assertEqual(scales[-1], .02)
        self.assertLessEqual(len(scales), 24)

    def test_publish_rollback(self):
        self.old()
        candidate = self.root / 'candidate'
        candidate.mkdir()
        actual = os.rename

        def rename(src, dst):
            if Path(src) == candidate:
                raise OSError('simulate publish fail')
            actual(src, dst)

        with patch.object(s.os, 'rename', side_effect=rename), self.assertRaises(OSError):
            s._publish(candidate, self.target)
        self.assert_old()
        self.assertFalse(list(self.root.glob('hero_导出_备份_*')))

    def test_done_log_failure_preserves_success_and_continues(self):
        actual_open, actual_publish = builtins.open, s._publish
        committed = []

        def publish(source, target):
            result = actual_publish(source, target)
            committed.append(target)
            return result

        def open_file(path, mode='r', *args, **kwargs):
            if committed and mode == 'ab' and str(path).endswith('.log'):
                raise OSError('disk full')
            return actual_open(path, mode, *args, **kwargs)

        second = self.root / 'second.spine'
        second.write_bytes(b'fixture')
        with patch.object(s, '_publish', side_effect=publish), patch('builtins.open', side_effect=open_file):
            result = self.batch(lambda exe, version, project, settings, *args: make_output(settings['output']), [self.project, second])
        self.assertEqual(result.success, 2)
        self.assertEqual(len(committed), 2)

    def test_engineering_deadline_shared_between_attempts(self):
        self.old()
        clock, remaining = [0.0], []

        def runner(exe, version, project, settings, root, options, *args):
            remaining.append(options.timeout)
            clock[0] += .4
            make_output(settings['output'], pages=2)

        with patch.object(s.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(s, '_preflight', return_value='fake'), patch.object(s, '_probe', return_value=('hero',)), patch.object(s, '_run_spine', side_effect=runner):
            result = s.export_spine_batch([self.project], s.SpineOptions(timeout=1))
        self.assertEqual(len(remaining), 3)
        self.assertAlmostEqual(remaining[1], .6)
        self.assertAlmostEqual(remaining[2], .2)
        self.assertEqual(result.failed, 1)
        self.assertIn('超过', result.items[0].error)
        self.assert_old()

    def test_output_lock_real_second_process(self):
        code = 'import spine_export as s,sys\ntry:\n with s._output_lock(sys.argv[1]): pass\nexcept RuntimeError:\n sys.exit(17)\n'
        with s._output_lock(self.target):
            child = subprocess.run([sys.executable, '-c', code, str(self.target)], cwd=Path(s.__file__).parent, capture_output=True)
            self.assertEqual(child.returncode, 17, child.stderr)
        with s._output_lock(self.target):
            pass

    def test_cancelled_batch_and_timeout_preserve_old(self):
        self.old()
        cancel = threading.Event()
        cancel.set()
        result = self.batch(lambda *args: self.fail('must not run'), [self.project, self.project], cancel=cancel)
        self.assertEqual([x.status for x in result.items], ['cancelled', 'skipped'])
        scales = []

        def runner(exe, version, project, settings, *args):
            scales.append(settings['packAtlas']['scale'][0])
            if len(scales) == 1:
                make_output(settings['output'], pages=2)
            elif len(scales) == 2:
                make_output(settings['output'])
            else:
                raise s.ExportTimeout('timeout')

        self.assertEqual(self.batch(runner).failed, 1)
        self.assert_old()

    def test_cancel_after_commit_keeps_success_item(self):
        cancel = threading.Event()
        actual = s._publish

        def publish(source, target):
            result = actual(source, target)
            cancel.set()  # 发布已完成，不能把成功工程改报取消。
            return result

        with patch.object(s, '_publish', side_effect=publish):
            batch = self.batch(lambda exe, version, project, settings, *args: make_output(settings['output']), [self.project, self.project], cancel=cancel)
        self.assertEqual([x.status for x in batch.items], ['success', 'cancelled'])
        self.assertTrue(s._verify(batch.items[0].output_dir, 1024)[0])

    def test_probe_checks_missing_attachments_in_each_skeleton(self):
        images = self.root / 'images'
        images.mkdir()
        Image.new('RGBA', (16, 16)).save(images / 'exists.png')
        for count in (1, 2):
            root = self.root / str(count)
            root.mkdir()

            def run(settings):
                for i in range(count):
                    path = 'exists' if count == 2 and i == 0 else 'actual/name'
                    (Path(settings['output']) / ('hero%d.json' % i)).write_text(json.dumps({'skeleton': {'images': 'images'}, 'skins': [{'attachments': {'slot': {'key': {'path': path}}}}]}))

            with self.assertRaisesRegex(RuntimeError, '骨架 hero%d 缺少' % (count - 1)):
                s._probe(self.project, root, run)

    def test_probe_multiple_image_roots_and_empty_visual_skeleton(self):
        for dirname in ('images1', 'images2'):
            folder = self.root / dirname
            folder.mkdir()
            Image.new('RGBA', (16, 16)).save(folder / 'picture.png')

        def run(settings):
            for i in range(1, 4):
                data = {'skeleton': {'images': 'images%d' % i}, 'skins': []}
                if i < 3:
                    data['skins'] = [{'attachments': {'slot': {'picture': {}}}}]
                (Path(settings['output']) / ('hero%d.json' % i)).write_text(json.dumps(data))
        self.assertEqual(s._probe(self.project, self.root, run), ('hero1', 'hero2', 'hero3'))

    def test_unsafe_and_duplicate_names_rejected(self):
        for names in (('hero', 'Hero'), ('CON',), ('nul.txt',), ('A/B',), ('bad.',), ('bad\x01',), ('LPT9',)):
            with self.subTest(names=names), self.assertRaises(RuntimeError):
                s._validate_names(names)
        s._validate_names(('中文 & 骨架', 'CONSOLE'))

    def test_verify_complete_multiple_skeletons_and_each_binary(self):
        make_output(self.root)
        second = self.root / 'second.skel.bytes'
        second.write_bytes((self.root / 'hero.skel.bytes').read_bytes())
        self.assertTrue(s._verify(self.root, 512, expected_names=('hero', 'second'))[0])
        with self.assertRaisesRegex(RuntimeError, '集合不完整'):
            s._verify(self.root, 512, expected_names=('hero', 'missing'))
        second.write_bytes(b'invalid')
        with self.assertRaisesRegex(RuntimeError, '二进制'):
            s._verify(self.root, 512, expected_names=('hero', 'second'))

    def test_verify_extra_png_rejected(self):
        make_output(self.root)
        Image.new('RGBA', (16, 16)).save(self.root / 'stale.png')
        with self.assertRaisesRegex(RuntimeError, 'PNG 集合'):
            s._verify(self.root, 512)

    def test_multi_output_project_name_backup_and_missing_preserves_old(self):
        target = self.project.with_name(self.project.stem + '_导出')
        target.mkdir()
        (target / 'old.txt').write_text('keep')
        names = ('hero', 'other')

        def runner(exe, version, project, settings, *args):
            make_output(settings['output'])
            out = Path(settings['output'])
            (out / 'other.skel.bytes').write_bytes((out / 'hero.skel.bytes').read_bytes())

        with patch.object(s, '_preflight', return_value='fake'), patch.object(s, '_probe', return_value=names), patch.object(s, '_run_spine', side_effect=runner):
            result = s.export_spine_batch([self.project]).items[0]
        self.assertEqual(result.status, 'success')
        self.assertEqual(Path(result.output_dir), target)
        self.assertEqual((Path(result.backup_dir) / 'old.txt').read_text(), 'keep')
        before = {f.name: f.read_bytes() for f in target.iterdir()}
        with patch.object(s, '_preflight', return_value='fake'), patch.object(s, '_probe', return_value=names), patch.object(s, '_run_spine', side_effect=lambda exe, version, project, settings, *args: make_output(settings['output'])):
            result = s.export_spine_batch([self.project]).items[0]
        self.assertEqual(result.status, 'failed')
        self.assertEqual(before, {f.name: f.read_bytes() for f in target.iterdir()})

    def invoke_process(self, script, cancel=None, timeout=3):
        actual = subprocess.Popen
        captured = []

        def launch(argv, **kwargs):
            captured.append(argv)
            return actual([sys.executable, '-c', script], **kwargs)

        logfile = self.root / 'process.log'
        with patch.object(s.subprocess, 'Popen', side_effect=launch):
            s._run_spine('fake.exe', '3.8.84', self.project, {'class': 'export-json'}, self.root, s.SpineOptions(timeout=timeout), cancel, logfile)
        return captured

    def test_zero_exit_error_license_size_and_path_arguments(self):
        with self.assertRaisesRegex(RuntimeError, '授权'):
            self.invoke_process("print('ERROR: invalid license')")
        with self.assertRaises(s.ImageTooLarge) as caught:
            self.invoke_process("print('ERROR: Polygon does not fit within max page size 512x512: pixel 1200x800')")
        self.assertAlmostEqual(caught.exception.ratio, .41486666666666666)
        argv = self.invoke_process("print('Export C:/ERROR/hero.spine')")[0]
        self.assertEqual(argv[argv.index('-i') + 1], str(self.project))
        self.assertIn('&', argv[4])

    def test_early_error_not_lost_after_large_log(self):
        with self.assertRaisesRegex(RuntimeError, '授权'):
            self.invoke_process("print('ERROR: invalid license'); print('normal line\\n' * 20000)")

    def test_native_process_timeout_kills_only_started_task(self):
        before = time.monotonic()
        with self.assertRaises(s.ExportTimeout):
            self.invoke_process('import time; time.sleep(15)', timeout=.15)
        self.assertLess(time.monotonic() - before, 5)

    def test_native_process_cancel_stops_descendant(self):
        pidfile, marker = self.root / 'child.pid', self.root / 'child-survived.txt'
        childcode = 'import os,time,pathlib; pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(1); pathlib.Path(%r).write_text("alive")' % (str(pidfile), str(marker))
        script = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",%r]); time.sleep(15)' % childcode
        cancel = threading.Event()

        def trigger():
            until = time.monotonic() + 5
            while not pidfile.exists() and time.monotonic() < until:
                time.sleep(.02)
            cancel.set()

        thread = threading.Thread(target=trigger)
        thread.start()
        try:
            with self.assertRaises(s.ExportCancelled):
                self.invoke_process(script, cancel=cancel, timeout=8)
            self.assertTrue(pidfile.exists())
            time.sleep(1.2)
            self.assertFalse(marker.exists(), '任务子进程应随 Job 终止')
        finally:
            thread.join()


if __name__ == '__main__':
    unittest.main(verbosity=2)
