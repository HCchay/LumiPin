"""Photoshop 快捷键预设一键导入与获取动作测试：零弹窗软件目录默认预设、自动备份、优先级提取与协议校验。"""
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote
import xml.etree.ElementTree as ET

from PyQt5.QtCore import QRectF, Qt
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtWidgets import QApplication

import app_paths
from action_registry import ActionRegistry
from actions_bar import paint_vector_icon
from ocr_protocol import MAX_HEADER_BYTES, encode_json, read_json, write_frame
import photoshop_actions as ps_actions
from photoshop_protocol import ACTIONS as PS_PROTOCOL_ACTIONS
from photoshop_worker import PhotoshopWorker
import photoshop_worker_host as ps_host

WINDOW = SimpleNamespace(hwnd=202, pid=456, executable="photoshop.exe")

SAMPLE_CUSTOM_PSP = (
    "\ufeff"
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<photoshop-keyboard-shortcuts version="4" filename="" modified="1" multi-undo="1">\n'
    '\t<command kind="static" id="30" name="Save"><shortcut>Ctrl+S</shortcut></command>\n'
    '\t<tool name="画笔工具" type="1" key="1886286946">G</tool>\n'
    "</photoshop-keyboard-shortcuts>\n"
)

SAMPLE_DEFAULT_KYS = (
    '<?xml version ="1.0" encoding="UTF-8"?>\n'
    '<photoshop-keyboard-shortcuts version="4" '
    'filename="$$$/FileName/Presets/KeyboardCustomization/DefaultKeyboardShortcuts=Default Keyboard Shortcuts" '
    'modified="0" multi-undo="1">\n'
    '\t<command kind="static" id="30" name="Save"><shortcut>Ctrl+S</shortcut></command>\n'
    '\t<tool name="Brush Tool" type="1" key="1886286946">B</tool>\n'
    "</photoshop-keyboard-shortcuts>\n"
)


def _env_response(prefs_dir, app_dir, locale="zh_CN"):
    return "\n".join(
        [
            "env",
            quote(str(prefs_dir), safe=""),
            quote(str(app_dir), safe=""),
            quote(str(locale), safe=""),
        ]
    )


class PhotoshopShortcutsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "userdata"
        self.soft_preset = self.root / "software" / "presets" / "photoshop" / "Photoshop快捷键预设.kys"
        self.ps_roaming = self.root / "Roaming" / "Adobe Photoshop 2024"
        self.prefs_dir = self.ps_roaming / "Adobe Photoshop 2024 Settings"
        self.ps_presets_dir = self.ps_roaming / "Presets" / "Keyboard Shortcuts"
        self.ps_app_dir = self.root / "ProgramFiles" / "Adobe Photoshop 2024"
        self.default_kys = (
            self.ps_app_dir / "Locales" / "zh_CN" / "Support Files" / "Shortcuts" / "Win" / "Default Keyboard Shortcuts.kys"
        )
        self.prefs_dir.mkdir(parents=True)
        self.ps_presets_dir.mkdir(parents=True)
        self.default_kys.parent.mkdir(parents=True)
        self.default_kys.write_text(SAMPLE_DEFAULT_KYS, encoding="utf-8")

        self.env_patch = patch.dict(
            os.environ,
            {
                app_paths.DATA_DIR_ENV: str(self.data_dir),
                ps_actions.PRESET_PATH_ENV: str(self.soft_preset),
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _render_icon(self, name, size=24, color="#E5E7EB"):
        img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
        painter = QPainter(img)
        paint_vector_icon(painter, name, color, QRectF(0, 0, size, size))
        painter.end()
        return img

    def test_registry_protocol_and_vector_icons(self):
        self.assertIn("import_shortcuts", PS_PROTOCOL_ACTIONS)
        self.assertIn("export_shortcuts", PS_PROTOCOL_ACTIONS)

        reg = ActionRegistry()
        ps_items = reg.applicable("photoshop")
        # 通用动作（如 AI 问答）会扩展列表，快捷键动作应保留在 PS 动作尾部。
        self.assertEqual([a.id for a in ps_items[-2:]], ["photoshop.import_shortcuts", "photoshop.export_shortcuts"])
        self.assertIn("photoshop.import_shortcuts", [a.id for a in reg.applicable("photoshop", query="kys daoru")])
        self.assertIn("photoshop.export_shortcuts", [a.id for a in reg.applicable("photoshop", query="kys huoqu")])

        for size in (14, 16, 24, 48):
            imp_img = self._render_icon("ps_shortcuts_import", size=size)
            exp_img = self._render_icon("ps_shortcuts_export", size=size)
            for img in (imp_img, exp_img):
                non_empty = sum(
                    1 for y in range(size) for x in range(size) if img.pixelColor(x, y).alpha() > 0
                )
                self.assertGreater(non_empty, size, f"size={size} 图标像素为空")
            diffs = sum(
                1
                for y in range(size // 2)
                for x in range(size)
                if imp_img.pixel(x, y) != exp_img.pixel(x, y)
            )
            self.assertGreater(diffs, 0, f"size={size} 导入/导出箭头应有区分")

    def test_software_directory_default_preset_exists_and_auto_restores(self):
        with patch.dict(os.environ, {ps_actions.PRESET_PATH_ENV: ""}):
            real_soft = ps_actions._software_preset_file()
            self.assertEqual(real_soft, app_paths.app_dir() / "presets" / "photoshop" / "Photoshop快捷键预设.kys")
            self.assertTrue(real_soft.is_file())
            root = ET.fromstring(ps_actions._read_and_validate_kys(real_soft))
            brush = next(el for el in root.findall("tool") if el.attrib.get("key") == "1886286946")
            self.assertEqual((brush.text or "").strip(), "Q")

        # 隔离环境下目标文件缺失时，自动从随包模板恢复到软件目录路径
        self.assertFalse(self.soft_preset.exists())
        resolved = ps_actions._resolve_import_preset_file()
        self.assertEqual(resolved, self.soft_preset)
        self.assertTrue(self.soft_preset.is_file())

    def test_xml_validation_rejects_bad_inputs_and_rewrites_filename_cleanly(self):
        for bad in (
            "",
            "not xml",
            '<?xml version="1.0"?><other-root><command/></other-root>',
            '<?xml version="1.0"?><photoshop-keyboard-shortcuts version="4"></photoshop-keyboard-shortcuts>',
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><photoshop-keyboard-shortcuts><tool>Q</tool></photoshop-keyboard-shortcuts>',
        ):
            with self.subTest(bad=bad[:32]), self.assertRaises(ValueError):
                ps_actions._validate_kys_text(bad)

        rewritten = ps_actions._rewrite_kys_filename(SAMPLE_CUSTOM_PSP, '同事预设"A&B', force=True)
        parsed = ET.fromstring(rewritten)
        self.assertEqual(parsed.attrib["filename"], "同事预设_A&B")
        self.assertEqual(parsed.find("tool").text, "G")

    def test_zero_dialog_import_and_export_roundtrip_via_host_serve(self):
        # 1. 导入：无弹窗直接读取默认预设（画笔=Q），备份原默认键位（画笔=B），且只发送单次 executing 阶段帧
        app = Mock()
        app.DoJavaScript.side_effect = [
            _env_response(self.prefs_dir, self.ps_app_dir),
            "loaded",
        ]
        native = Mock()
        native.valid.return_value = True
        native.foreground.return_value = WINDOW.hwnd

        src, out = io.BytesIO(), io.BytesIO()
        write_frame(src, encode_json(dict(version=1, id="imp1", action="import_shortcuts", window=vars(WINDOW))))
        src.seek(0)
        with patch.object(ps_host, "TargetWindow", return_value=native), patch("pythoncom.CoInitialize"), patch(
            "pythoncom.CoUninitialize"
        ), patch("win32com.client.GetActiveObject", return_value=app):
            ps_host.serve(src, out)

        out.seek(0)
        frames = []
        end = len(out.getvalue())
        while out.tell() < end:
            frames.append(read_json(out, MAX_HEADER_BYTES))
        self.assertEqual([f.get("phase") or f.get("type") for f in frames[1:]], ["executing", "result"])
        self.assertTrue(frames[-1]["ok"])
        self.assertIn("已导入默认快捷键预设", frames[-1]["message"])

        installed = self.ps_presets_dir / "Photoshop快捷键预设.kys"
        auto_backup = self.ps_presets_dir / "导入前自动备份.kys"
        self.assertTrue(installed.is_file())
        self.assertTrue(auto_backup.is_file())
        installed_brush = next(
            el for el in ET.fromstring(installed.read_text("utf-8")).findall("tool") if el.attrib.get("key") == "1886286946"
        )
        self.assertEqual((installed_brush.text or "").strip(), "Q")
        self.assertEqual(ET.fromstring(auto_backup.read_text("utf-8")).find("tool").text, "B")

        # 2. 用户在 PS 内把画笔改成了 G（Primary.psp 更新），点击“获取快捷键预设”无弹窗直接覆盖更新软件目录默认预设
        (self.prefs_dir / "Keyboard Shortcuts Primary.psp").write_bytes(SAMPLE_CUSTOM_PSP.encode("utf-8"))
        app.DoJavaScript.side_effect = [_env_response(self.prefs_dir, self.ps_app_dir)]
        src2, out2 = io.BytesIO(), io.BytesIO()
        write_frame(src2, encode_json(dict(version=1, id="exp1", action="export_shortcuts", window=vars(WINDOW))))
        src2.seek(0)
        with patch.object(ps_host, "TargetWindow", return_value=native), patch("pythoncom.CoInitialize"), patch(
            "pythoncom.CoUninitialize"
        ), patch("win32com.client.GetActiveObject", return_value=app):
            ps_host.serve(src2, out2)

        out2.seek(0)
        frames2 = []
        end2 = len(out2.getvalue())
        while out2.tell() < end2:
            frames2.append(read_json(out2, MAX_HEADER_BYTES))
        self.assertEqual([f.get("phase") or f.get("type") for f in frames2[1:]], ["executing", "result"])
        self.assertTrue(frames2[-1]["ok"])
        self.assertIn(str(self.soft_preset), frames2[-1]["message"])
        updated_brush = ET.fromstring(self.soft_preset.read_text("utf-8")).find("tool")
        self.assertEqual(updated_brush.text, "G")

        # 3. 再次点“导入快捷键预设”，加载的就是刚刚更新到软件目录的 G 键位
        app.DoJavaScript.side_effect = [_env_response(self.prefs_dir, self.ps_app_dir), "loaded"]
        with patch("pythoncom.CoInitialize"), patch("pythoncom.CoUninitialize"), patch(
            "win32com.client.GetActiveObject", return_value=app
        ):
            ps_actions.run_photoshop_action("import_shortcuts", WINDOW, native, None)
        self.assertEqual(ET.fromstring(installed.read_text("utf-8")).find("tool").text, "G")

    def test_readonly_software_dir_falls_back_to_userdata_cleanly(self):
        with patch.dict(os.environ, {ps_actions.PRESET_PATH_ENV: ""}), patch.object(
            ps_actions, "_software_preset_file", return_value=self.root / "readonly" / "Photoshop快捷键预设.kys"
        ):
            orig_atomic = ps_actions._atomic_write_text

            def fail_on_readonly(target, content):
                if "readonly" in str(target):
                    raise PermissionError("目录只读")
                return orig_atomic(target, content)

            with patch.object(ps_actions, "_atomic_write_text", side_effect=fail_on_readonly):
                saved = ps_actions._write_default_preset_file(SAMPLE_CUSTOM_PSP)
            self.assertEqual(saved, ps_actions._fallback_preset_file())
            self.assertEqual(ps_actions._resolve_import_preset_file(), saved)

    def test_extendscript_snippets_via_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("未安装 node，跳过 ExtendScript 沙盒校验")
        env_js = ps_actions.PS_ENV_QUERY_SCRIPT
        apply_js = ps_actions._shortcuts_apply_script(Path("C:/Presets/Photoshop快捷键预设.kys"))
        harness = f"""
const assert = require('assert');
let loadCalls = 0;
global.DialogModes = {{ NO: 3, ALL: 1 }};
global.app = {{
    preferencesFolder: {{ fsName: 'C:\\\\Roaming\\\\Settings' }},
    path: {{ fsName: 'C:\\\\Program Files\\\\Photoshop' }},
    locale: 'zh_CN',
    displayDialogs: 1,
    load(f) {{ loadCalls++; assert.strictEqual(app.displayDialogs, 3); }},
}};
global.File = function(p) {{ this.fsName = p; this.exists = true; }};
const envOut = eval({env_js!r});
assert.ok(envOut.startsWith('env\\n'));
assert.strictEqual(eval({apply_js!r}), 'loaded');
assert.strictEqual(loadCalls, 1);
assert.strictEqual(app.displayDialogs, 1);
console.log('JS_ZERO_DIALOG_OK');
"""
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=10, check=True)
        self.assertIn("JS_ZERO_DIALOG_OK", proc.stdout)

    def test_worker_executes_both_shortcut_actions_in_single_executing_phase(self):
        fake_host = self.root / "fake_host.py"
        fake_host.write_text(
            "import os, sys\n"
            f"sys.path.insert(0, {str(Path(ps_actions.__file__).resolve().parent)!r})\n"
            "from ocr_protocol import *\n"
            "write_frame(sys.stdout.buffer, encode_json({'ready': 1, 'pid': os.getpid()}))\n"
            "sys.stdout.buffer.flush()\n"
            "req = read_json(sys.stdin.buffer, MAX_HEADER_BYTES)\n"
            "write_frame(sys.stdout.buffer, encode_json({'id': req['id'], 'type': 'phase', 'phase': 'executing'}))\n"
            "write_frame(sys.stdout.buffer, encode_json({'id': req['id'], 'type': 'result', 'ok': True, 'message': req['action']}))\n"
            "sys.stdout.buffer.flush()\n",
            encoding="utf-8",
        )
        worker = PhotoshopWorker(command=[os.sys.executable, "-B", str(fake_host)])
        self.addCleanup(worker.close)
        self.assertEqual(worker.run("import_shortcuts", WINDOW), "import_shortcuts")
        self.assertEqual(worker.run("export_shortcuts", WINDOW), "export_shortcuts")


if __name__ == "__main__":
    unittest.main()
