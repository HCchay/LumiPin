"""缓存检查仅使用临时文件和 Node 协议替身，不启动真实 Spine。"""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import spine_bake as bake
from test_spine_bake import FAKE, NODE


class BakeCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='LumiBakeCache-')
        self.root = Path(self.temp.name)
        self.environment_patch = patch.dict(os.environ, {'APPDATA': str(self.root/'Roaming')}, clear=False)
        self.environment_patch.start()
        self.engine = self.root/'engine'
        self.engine.mkdir()
        (self.engine/'queue-cli.mjs').write_text(
            "import {createRequire} from 'node:module';const require=createRequire(import.meta.url);\n"+FAKE,
            encoding='utf8')
        for name in ('queue.mjs', 'project.mjs'):
            (self.engine/name).touch()
        self.targets = {'4.3': {'id': '4.3', 'editor': '4.3.26'}}
        self.qualities = {'balanced': {'id': 'balanced'}}
        (self.engine/'target-versions.json').write_text(json.dumps({'versions': list(self.targets.values())}))
        (self.engine/'quality-presets.json').write_text(json.dumps({'presets': list(self.qualities.values())}))
        self.spine = self.root/'Spine.com'
        self.spine.touch()
        self.updates = self.root/'updates'
        self.updates.mkdir()
        self.cache = self.updates/'4.3.26'
        self.cache.write_bytes(b'nonempty cache fixture')
        self.options = bake.BakeOptions(target='4.3', engine_directory=str(self.engine),
                                        node=str(NODE), spine=str(self.spine))

    def tearDown(self):
        self.environment_patch.stop()
        self.temp.cleanup()

    def resolve(self):
        return bake.resolve_environment(self.options, settings_file=self.root/'none.json', updates=self.updates)

    def assert_rejected_before_launch(self):
        with patch('spine_bake.subprocess.Popen') as launch:
            with self.assertRaisesRegex(ValueError, '缓存'):
                self.resolve()
            launch.assert_not_called()

    def fail_cache_reads(self):
        original = Path.open
        def open_file(path, *args, **kwargs):
            if path == self.cache:
                raise PermissionError('fixture cache read denied')
            return original(path, *args, **kwargs)
        return patch.object(Path, 'open', open_file)

    def test_nonempty_readable_cache_is_accepted_without_changes(self):
        before = self.cache.read_bytes()
        self.assertEqual(self.resolve().cached_versions, (self.cache,))
        self.assertEqual(self.cache.read_bytes(), before)

    def test_empty_cache_is_rejected_before_launch(self):
        self.cache.write_bytes(b'')
        self.assert_rejected_before_launch()

    def test_missing_cache_is_rejected_before_launch(self):
        self.cache.unlink()
        self.assert_rejected_before_launch()

    def test_unreadable_cache_is_rejected_before_launch(self):
        with self.fail_cache_reads():
            self.assert_rejected_before_launch()

    def test_cache_metadata_failure_is_rejected_before_launch(self):
        original = Path.stat
        def stat_file(path, *args, **kwargs):
            if path == self.cache:
                raise PermissionError('fixture cache stat denied')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'stat', stat_file):
            self.assert_rejected_before_launch()

    def run_runtime_failure(self):
        environment = bake.BakeEnvironment(self.engine, NODE, self.spine, self.targets, self.qualities, (self.cache,))
        sources = [self.root/name for name in ('fail.spine', 'slow.spine', 'later.spine')]
        for source in sources:
            source.write_bytes(b'source fixture')
        result = bake.run_bake_batch(sources, replace(self.options, output_directory=str(self.root/'output')),
                                     self.root/'data', threading.Event(), environment=environment)
        self.assertEqual([item.status for item in result.items], ['failed', 'cancelled', 'cancelled'])
        self.assertIn('缓存已失效', result.error)
        self.assertFalse(result.cleanup_pending)

    def test_empty_cache_stops_later_runtime_jobs(self):
        self.cache.write_bytes(b'')
        self.run_runtime_failure()

    def test_unreadable_cache_stops_later_runtime_jobs(self):
        with self.fail_cache_reads():
            self.run_runtime_failure()


if __name__ == '__main__':
    unittest.main(verbosity=2)
