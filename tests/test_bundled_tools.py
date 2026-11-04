"""打包版随包工具：SpineBake 引擎、Node 与 FFmpeg 优先于本机安装的同名程序；源码版查找顺序不变。"""
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_paths
import spine_bake
import video_gif


def same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


class BundledToolsTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="LumiBundled-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / "解压 目录" / "LumiPin"
        self.internal = self.folder / "_internal"
        os.environ["LOCALAPPDATA"] = str(self.root / "Local")
        self.installed = self.root / "Local" / "Programs" / "spine-baker"

    def frozen(self):
        """模拟 PyInstaller onedir：LumiPin.exe 与 _internal 在同一个解压目录。"""
        for item in (patch.object(sys, "frozen", True, create=True),
                     patch.object(sys, "executable", str(self.folder / "LumiPin.exe")),
                     patch.object(sys, "_MEIPASS", str(self.internal), create=True)):
            item.start()
            self.addCleanup(item.stop)

    @staticmethod
    def touch(path, data=b"x"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def bundled_ffmpeg_file(self):
        return self.touch(self.internal.joinpath(*app_paths.BUNDLED_FFMPEG_DIR) / "ffmpeg-win-x86_64-v7.1.exe")

    def bundled_engine(self, runtime=True):
        """最小的随包引擎：入口脚本、目标版本与质量预设目录，可选 runtime/node.exe。"""
        engine = self.internal / app_paths.BUNDLED_SPINE_BAKE_DIR
        for name in ("queue-cli.mjs", "queue.mjs", "project.mjs"):
            self.touch(engine / name)
        targets = [dict(id="3.8", editor="3.8.99"), dict(id="4.3", editor="4.3.26")]
        (engine / "target-versions.json").write_text(json.dumps(dict(versions=targets)), encoding="utf-8")
        presets = [dict(id="balanced", name="均衡")]
        (engine / "quality-presets.json").write_text(json.dumps(dict(presets=presets)), encoding="utf-8")
        if runtime:
            self.touch(engine / "runtime" / "node.exe")
        return engine

    # ------------------------------------------------------------ app_paths

    def test_source_mode_has_no_bundled_tools(self):
        self.assertFalse(app_paths.is_frozen())
        self.assertIsNone(app_paths.bundled_ffmpeg())
        self.assertIsNone(app_paths.bundled_spine_bake())
        self.assertTrue(same(spine_bake.engine_root(), self.installed))

    def test_frozen_bundled_ffmpeg_is_found_only_when_the_file_exists(self):
        self.frozen()
        self.assertIsNone(app_paths.bundled_ffmpeg())
        binaries = self.internal.joinpath(*app_paths.BUNDLED_FFMPEG_DIR)
        (binaries / "ffmpeg-a.exe").mkdir(parents=True)  # 同名目录不算可执行文件
        self.assertIsNone(app_paths.bundled_ffmpeg())
        executable = self.bundled_ffmpeg_file()
        self.assertTrue(same(app_paths.bundled_ffmpeg(), executable))

    def test_frozen_bundled_engine_requires_queue_cli(self):
        self.frozen()
        engine = self.internal / app_paths.BUNDLED_SPINE_BAKE_DIR
        self.touch(engine / "queue.mjs")
        self.assertIsNone(app_paths.bundled_spine_bake())
        self.touch(engine / "queue-cli.mjs")
        self.assertTrue(same(app_paths.bundled_spine_bake(), engine))

    # ------------------------------------------------------------ SpineBake

    def test_engine_root_prefers_configured_then_bundled_then_installed(self):
        self.frozen()
        self.assertTrue(same(spine_bake.engine_root(), self.installed))
        engine = self.bundled_engine()
        self.assertTrue(same(spine_bake.engine_root(), engine))
        configured = self.root / "自选 引擎"
        self.assertTrue(same(spine_bake.engine_root(str(configured)), configured))

    def test_resolve_environment_prefers_engine_runtime_node_over_settings_and_path(self):
        self.frozen()
        engine = self.bundled_engine()
        legacy_node = self.touch(self.root / "旧设置" / "node.exe")
        path_node = self.touch(self.root / "PATH 目录" / "node.exe")
        spine = self.touch(self.root / "Spine" / "Spine.com")
        settings = self.root / "settings.json"
        settings.write_text(json.dumps(dict(node=str(legacy_node), spine=str(spine))), encoding="utf-8")
        before = settings.read_bytes()
        updates = self.root / "updates"
        for version in ("3.8.99", "4.3.26"):
            self.touch(updates / version, b"cached version marker")

        def which(name):
            return str(path_node) if name.casefold() == "node.exe" else None

        with patch("spine_bake.shutil.which", side_effect=which):
            env = spine_bake.resolve_environment(spine_bake.BakeOptions(), settings_file=settings, updates=updates)
            self.assertTrue(same(env.root, engine))
            self.assertTrue(same(env.node, engine / "runtime" / "node.exe"))
            self.assertTrue(same(env.spine, spine))
            # 高级设置里明确指定的 node 仍然最优先。
            explicit = spine_bake.BakeOptions(node=str(path_node))
            env = spine_bake.resolve_environment(explicit, settings_file=settings, updates=updates)
            self.assertTrue(same(env.node, path_node))
            # 引擎没有自带运行时：与原先一致，先用独立程序设置里的 node。
            (engine / "runtime" / "node.exe").unlink()
            env = spine_bake.resolve_environment(spine_bake.BakeOptions(), settings_file=settings, updates=updates)
            self.assertTrue(same(env.node, legacy_node))
        self.assertEqual(settings.read_bytes(), before)

    # ------------------------------------------------------------ FFmpeg

    def test_video_gif_candidates_start_with_bundled_ffmpeg_only_when_frozen(self):
        system = self.touch(self.root / "PATH 目录" / "ffmpeg.exe")
        with patch("video_gif.shutil.which", return_value=str(system)):
            first = next(video_gif.ffmpeg_candidates())
            self.assertTrue(same(first, system))
            self.frozen()
            bundled = self.bundled_ffmpeg_file()
            head = list(itertools.islice(video_gif.ffmpeg_candidates(), 2))
            self.assertTrue(same(head[0], bundled))
            self.assertTrue(same(head[1], system))
            configured = self.root / "自选" / "ffmpeg.exe"
            self.assertEqual([Path(p) for p in video_gif.ffmpeg_candidates(str(configured))], [configured])

    def test_video_export_ffmpeg_prefers_bundled_binary_when_frozen(self):
        import pro_features
        with patch("pro_features.shutil.which", return_value="C:/tools/ffmpeg.exe"):
            self.assertEqual(pro_features._find_ffmpeg(), "C:/tools/ffmpeg.exe")
            self.frozen()
            bundled = self.bundled_ffmpeg_file()
            self.assertTrue(same(pro_features._find_ffmpeg(), bundled))


if __name__ == "__main__":
    unittest.main()
