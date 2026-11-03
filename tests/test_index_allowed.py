"""全盘索引路径过滤：监听根预计算与快速分段，结果须与原先逐项 relpath 的实现一致。"""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: F401  遵循生产环境 DLL 加载顺序。
from search_core import global_index as gi
from search_core.global_index import GlobalFileIndex


class AllowedFastPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "resources"
        self.other = self.base / "other"
        for path in (self.root, self.other):
            path.mkdir()

    def make(self, roots):
        index = GlobalFileIndex(self.base / "index/global.db", roots)
        self.addCleanup(index.stop)
        return index

    def test_relative_parts_match_relpath(self):
        drive = os.path.splitdrive(str(self.base))[0]
        roots = [self.root, str(self.root) + os.sep, drive + os.sep, Path(str(self.root).upper()), self.base]
        names = ["a", "a\\b\\c.txt", "Sub Dir\\x y.png", "x.\\y", "x..\\y", "x...\\y", "x \\y", "y.", "y ",
                 "y\\", "a\\\\b", ".\\a", "..\\resources\\a", "ünï\\ß", "a/b/c", ""]
        index = self.make(roots)
        checked = 0
        for name in names:
            absolute = os.path.abspath(os.path.join(str(self.root), name))
            key = os.path.normcase(absolute)
            for root, root_key, prefix, segments in index._root_table():
                if key == root_key or key.startswith(prefix):
                    with self.subTest(name=name, root=root):
                        self.assertEqual(GlobalFileIndex._relative_parts(absolute, root, segments),
                                         Path(os.path.relpath(absolute, root)).parts)
                        checked += 1
        self.assertGreater(checked, len(names))
        # 再次规范化可能变化的写法（分段以点或空格结尾、末尾带分隔符）仍交给 relpath
        for unusual in (str(self.root) + "\\x.\\y", str(self.root) + "\\x \\y", str(self.root) + "\\y\\"):
            with self.subTest(unusual=unusual), patch.object(gi.os.path, "relpath",
                                                             wraps=os.path.relpath) as relpath:
                GlobalFileIndex._relative_parts(unusual, self.root, index._root_table()[0][3])
                relpath.assert_called_once()

    def test_common_paths_skip_relpath(self):
        index = self.make([self.root])
        index.allowed(str(self.root / "warm.txt"))
        with patch.object(gi.os.path, "relpath", side_effect=AssertionError("常见路径不应再调用 relpath")):
            self.assertTrue(index.allowed(str(self.root)))
            self.assertTrue(index.allowed(str(self.root / "a" / "b.txt")))
            self.assertFalse(index.allowed(str(self.root / "a" / ".git" / "HEAD")))
            self.assertFalse(index.allowed(str(self.root / "u" / "AppData" / "Local" / "Temp" / "x")))

    def test_filtering_rules_are_unchanged(self):
        inner = self.root / "inner"
        project = self.root / "Proj"
        (project / "ProjectSettings").mkdir(parents=True)
        (project / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.0f1")
        (project / "Assets").mkdir()
        index = self.make([self.root])
        expected = {
            self.root: True,
            self.root / "Windows" / "x": False,          # 只跳过根下第一层的系统目录
            self.root / "a" / "Windows" / "x": True,
            self.root / "a" / "$Recycle.Bin" / "x": False,
            self.root / "a" / ".GIT" / "x": False,
            self.root / "a" / "__pycache__" / "m.pyc": False,
            self.root / "a" / "AppData" / "Local" / "Temp" / "x": False,
            self.root / "a" / "AppData" / "Local" / "Temporary" / "x": True,
            self.root / "AppData" / "AppData" / "Local" / "Temp": False,  # 第二处 AppData 才连成三段
            self.root / "a" / "AppData" / "x" / "Local" / "Temp": True,   # 三段不连续
            self.root / "a" / "AppData" / "Local": True,
            self.root / "Library" / "x.png": True,         # 不是 Unity 工程的 Library 照常检索
            project / "Assets" / "Hero.png": True,
            project / "Library" / "Artifacts" / "x": False,
            self.other / "a.txt": False,
            self.base / "index" / "global.db": False,     # 索引自身目录
        }
        for path, allowed in expected.items():
            with self.subTest(path=path):
                self.assertEqual(index.allowed(str(path)), allowed)
        self.assertIn(os.path.normcase(str(project / "Library")), index._ignored_unity)
        # 多个根相互嵌套时，按列表顺序取第一个包含该路径的根
        target = str(inner / "Windows" / "x")
        self.assertFalse(self.make([inner, self.root]).allowed(target))
        self.assertTrue(self.make([self.root, inner]).allowed(target))

    def test_root_table_follows_custom_roots_changes(self):
        index = self.make([self.root])
        target = str(self.other / "a.txt")
        self.assertFalse(index.allowed(target))
        index.custom_roots.append(self.other)  # 原地追加
        self.assertTrue(index.allowed(target))
        index.custom_roots = [self.root]  # 整体替换
        self.assertFalse(index.allowed(target))
        index.custom_roots[0] = self.other  # 原地替换元素
        self.assertTrue(index.allowed(target))

    def test_relative_root_is_resolved_on_every_call(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        index = self.make(["."])
        self.assertTrue(index.allowed(str(self.root / "a.txt")))
        os.chdir(self.other)  # 相对根随当前目录变化，不能沿用缓存
        self.assertFalse(index.allowed(str(self.root / "a.txt")))
        self.assertTrue(index.allowed(str(self.other / "a.txt")))


if __name__ == "__main__":
    unittest.main()
