# -*- coding: utf-8 -*-
"""Photoshop 切换深灰/透明底动作回归：注册表、矢量图标、宿主分派、协议与 ExtendScript 脚本语义。"""
import io
import json
from pathlib import Path
import shutil
import subprocess
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PyQt5.QtCore import QPoint, QRectF, Qt
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

import photoshop_actions as ps
import photoshop_protocol as protocol
import photoshop_worker_host as host
from action_context import WindowContext
from action_hub import ActionHub
from action_registry import ActionRegistry
from actions_bar import paint_vector_icon
from config_manager import ConfigManager
from ocr_protocol import encode_json, read_json, write_frame, MAX_HEADER_BYTES
from photoshop_worker import PhotoshopWorker


class PhotoshopBackdropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.app_com = Mock()
        self.window = WindowContext(101, 12345, "photoshop.exe", "UI切图.psd")
        self.native = Mock()
        self.native.valid.return_value = True
        self.native.foreground.return_value = 101
        self.native.restore.return_value = True
        self.native.snapshot.return_value = self.window
        self.cancel = threading.Event()

    def test_registry_profile_and_search_keywords(self):
        registry = ActionRegistry()
        ps_ids = [a.id for a in registry.applicable("photoshop")]
        self.assertIn("photoshop.toggle_backdrop", ps_ids)
        for profile in ("general", "explorer", "unity"):
            self.assertNotIn("photoshop.toggle_backdrop", [a.id for a in registry.applicable(profile)])
        for query in ("深灰", "透明", "棋盘格", "backdrop"):
            matched = [a.id for a in registry.applicable("photoshop", query=query)]
            self.assertIn("photoshop.toggle_backdrop", matched)

    def test_vector_icon_renders_cleanly_at_multiple_sizes(self):
        for side in (14, 20, 28):
            image = QImage(side, side, QImage.Format_ARGB32_Premultiplied)
            image.fill(Qt.transparent)
            painter = QPainter(image)
            paint_vector_icon(painter, "ps_backdrop", "#f5f5f7", QRectF(0, 0, side, side))
            painter.end()
            non_transparent = sum(
                1 for y in range(side) for x in range(side) if (image.pixel(x, y) >> 24) & 0xFF > 0
            )
            self.assertGreater(non_transparent, side, f"{side}px 图标未绘制有效像素")

    def test_com_dispatch_messages_and_failure_handling(self):
        cases = (
            ("dark_gray", "已切换为深灰背景（#333333）· 导出仍保持透明"),
            ("dark_gray:opaque_bg", "已切换为深灰背景（#333333）· 当前文档含实心“背景”图层，隐藏后可见"),
            ("transparent", "已恢复默认透明棋盘格背景"),
            ("transparent:opaque_bg", "已恢复默认透明棋盘格背景 · 当前文档含实心“背景”图层，隐藏后可见"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.app_com.reset_mock()
                self.app_com.DoJavaScript.return_value = raw
                with patch("pythoncom.CoInitialize"), patch("pythoncom.CoUninitialize") as release, patch(
                    "win32com.client.GetActiveObject", return_value=self.app_com
                ):
                    msg = ps.run_photoshop_action("toggle_backdrop", self.window, self.native, self.cancel)
                self.assertEqual(msg, expected)
                self.app_com.DoJavaScript.assert_called_once_with(ps.TOGGLE_BACKDROP_SCRIPT)
                release.assert_called_once()

        for bad in ("verify_failed", "", "unexpected"):
            with self.subTest(bad=bad):
                self.app_com.DoJavaScript.return_value = bad
                with patch("pythoncom.CoInitialize"), patch("pythoncom.CoUninitialize"), patch(
                    "win32com.client.GetActiveObject", return_value=self.app_com
                ):
                    with self.assertRaisesRegex(ValueError, "未能切换透明度显示"):
                        ps.run_photoshop_action("toggle_backdrop", self.window, self.native, self.cancel)

    def test_worker_protocol_and_host_serve_toggle_backdrop(self):
        self.assertIn("toggle_backdrop", protocol.ACTIONS)
        worker = PhotoshopWorker()
        self.addCleanup(worker.close)
        self.assertEqual(worker._execution_limit("toggle_backdrop"), worker.limits["executing"])

        source = io.BytesIO()
        write_frame(
            source,
            encode_json(
                dict(
                    version=protocol.VERSION,
                    id="req-backdrop",
                    action="toggle_backdrop",
                    window=dict(hwnd=101, pid=12345, executable="photoshop.exe"),
                )
            ),
        )
        source.seek(0)
        output = io.BytesIO()
        fake_target = Mock()
        fake_target.valid.return_value = True
        fake_target.foreground.return_value = 101
        with patch.object(host, "TargetWindow", return_value=fake_target), patch.object(
            ps, "run_photoshop_action", return_value="已切换为深灰背景（#333333）· 导出仍保持透明"
        ) as run_action:
            host.serve(source, output)
        output.seek(0)
        ready = read_json(output, MAX_HEADER_BYTES)
        result = read_json(output, MAX_HEADER_BYTES)
        self.assertEqual(ready["ready"], protocol.VERSION)
        self.assertEqual(result, {"id": "req-backdrop", "type": "result", "ok": True, "message": "已切换为深灰背景（#333333）· 导出仍保持透明"})
        self.assertEqual(run_action.call_args.args[0], "toggle_backdrop")
        fake_target.close.assert_called_once()

    def test_action_hub_runs_toggle_backdrop_with_dedicated_busy_text(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = ConfigManager(tmp.name)
        controller = SimpleNamespace(
            config=config,
            active_overlay=None,
            execute_command=Mock(),
            open_settings=Mock(),
            hud_toast=SimpleNamespace(show_toast=Mock()),
            pin_from_file=Mock(return_value=True),
            create_pin_window=Mock(),
            search=SimpleNamespace(gesture=SimpleNamespace(middle_enabled=True), show=Mock()),
        )
        hub = ActionHub(controller, start=False, native=self.native)
        hub.panel.setAttribute(Qt.WA_DontShowOnScreen, True)
        self.addCleanup(lambda: (hub.close(), hub.worker._pool.shutdown(wait=True), hub.panel.deleteLater()))
        hub.show(point=QPoint(200, 200))
        self._app.processEvents()
        self.assertIn("photoshop.toggle_backdrop", [a.id for a in hub.panel.wheel.items])
        gate = threading.Event()
        with patch(
            "action_hub.run_photoshop_action",
            side_effect=lambda *a, **kw: (gate.wait(2), "已切换为深灰背景（#333333）· 导出仍保持透明")[1],
        ) as run_ps:
            hub.run("photoshop.toggle_backdrop")
            self.assertTrue(hub.panel.busy)
            self.assertEqual(hub.panel.wheel.toolTip(), "正在切换画布背景显示…")
            gate.set()
            for _ in range(100):
                if not hub.worker.busy:
                    break
                QTest.qWait(10)
            self._app.processEvents()
            self.assertEqual(run_ps.call_args.args[0], "toggle_backdrop")
        self.assertFalse(hub.panel.isVisible())
        controller.hud_toast.show_toast.assert_called_with(
            "快捷动作", "已切换为深灰背景（#333333）· 导出仍保持透明", duration_ms=2200
        )

    def test_extendscript_toggle_logic_via_node(self):
        node = shutil.which("node")
        if not node:
            bundled = Path.home() / "AppData/Local/LumiPin/build"
            local_cache = Path(__file__).resolve().parents[1] / "build/package/cache/node-v24.16.0-win-x64/node.exe"
            if local_cache.is_file():
                node = str(local_cache)
        if not node:
            self.skipTest("Node 未安装，跳过 ExtendScript 模拟执行")

        harness = r'''
const assert = require("assert");
const script = SCRIPT;

function makeScenario(initialState, opts = {}) {
  let state = Object.assign({}, initialState);
  const charIDToTypeID = (k) => "c:" + k;
  const stringIDToTypeID = (k) => {
    const alias = {
      transparencyGamutPreferences: "c:TrnG",
      transparencyGridColors: "c:TrnC",
      transparencyGridColorsType: "c:Trnl",
      medium: "e:medium",
      light: "e:light",
      none: "e:none",
    };
    return alias[k] || ("s:" + k);
  };
  const DialogModes = { NO: 0 };

  class ActionReference {
    constructor() { this.props = []; }
    putProperty(a, b) { this.props.push([a, b]); }
    putEnumerated(a, b, c) { this.props.push([a, b, c]); }
  }

  class ActionDescriptor {
    constructor(init = {}) { this.map = Object.assign({}, init); }
    hasKey(k) { return Object.prototype.hasOwnProperty.call(this.map, k); }
    putEnumerated(k, t, v) { this.map[k] = { kind: "enum", type: t, val: v }; }
    getEnumerationValue(k) { return this.map[k].val; }
    putDouble(k, v) { this.map[k] = Number(v); }
    getDouble(k) { return this.map[k]; }
    putObject(k, t, obj) { this.map[k] = { kind: "obj", type: t, val: obj }; }
    getObjectValue(k) { return this.map[k].val; }
    putReference(k, ref) { this.map[k] = ref; }
  }

  function buildPrefsDesc(st) {
    const d = new ActionDescriptor();
    d.putEnumerated("c:TrnG", "c:TrnG", st.gridSize);
    d.putEnumerated("c:TrnC", "c:Trnl", st.gridColors);
    if (st.fg) {
      const c1 = new ActionDescriptor();
      c1.putDouble("c:Rd  ", st.fg[0]); c1.putDouble("c:Grn ", st.fg[1]); c1.putDouble("c:Bl  ", st.fg[2]);
      d.putObject("c:FrgC", "c:RGBC", c1);
    }
    if (st.bg) {
      const c2 = new ActionDescriptor();
      c2.putDouble("c:Rd  ", st.bg[0]); c2.putDouble("c:Grn ", st.bg[1]); c2.putDouble("c:Bl  ", st.bg[2]);
      d.putObject("c:BckC", "c:RGBC", c2);
    }
    const root = new ActionDescriptor();
    root.putObject("c:TrnP", "c:TrnP", d);
    return root;
  }

  function executeActionGet() { return buildPrefsDesc(state); }
  function executeAction(id, desc, dialogMode) {
    assert.equal(id, "c:setd");
    assert.equal(dialogMode, 0);
    if (opts.ignoreSet) return;
    const to = desc.getObjectValue("c:T   ");
    state = {
      gridSize: to.getEnumerationValue("c:TrnG"),
      gridColors: to.getEnumerationValue("c:TrnC"),
      fg: to.hasKey("c:FrgC") ? [to.getObjectValue("c:FrgC").getDouble("c:Rd  "), to.getObjectValue("c:FrgC").getDouble("c:Grn "), to.getObjectValue("c:FrgC").getDouble("c:Bl  ")] : null,
      bg: to.hasKey("c:BckC") ? [to.getObjectValue("c:BckC").getDouble("c:Rd  "), to.getObjectValue("c:BckC").getDouble("c:Grn "), to.getObjectValue("c:BckC").getDouble("c:Bl  ")] : null,
    };
  }

  const app = {
    documents: opts.noDoc ? [] : [{}],
    activeDocument: {
      get backgroundLayer() {
        if (opts.bgVisible === undefined) throw new Error("no background layer");
        return { visible: opts.bgVisible };
      }
    }
  };

  const out = eval(script);
  return { out, state };
}

// 1. 默认浅色棋盘格 -> 纯深灰 #333333
let r1 = makeScenario({ gridSize: "e:medium", gridColors: "e:light" });
assert.equal(r1.out, "dark_gray");
assert.deepEqual(r1.state, { gridSize: "e:medium", gridColors: "c:Cst ", fg: [51, 51, 51], bg: [51, 51, 51] });

// 2. 纯深灰 #333333 -> 恢复浅色透明棋盘格
let r2 = makeScenario(r1.state);
assert.equal(r2.out, "transparent");
assert.equal(r2.state.gridColors, "e:light");
assert.equal(r2.state.gridSize, "e:medium");

// 3. 网格大小=无（PS 显示纯白） -> 不误判为深灰，应切到深灰
let r3 = makeScenario({ gridSize: "e:none", gridColors: "c:Cst ", fg: [51, 51, 51], bg: [51, 51, 51] });
assert.equal(r3.out, "dark_gray");
assert.equal(r3.state.gridSize, "e:medium");

// 4. 自定义黑白棋盘格（两格颜色不同） -> 不误判为纯深灰，应切到纯深灰
let r4 = makeScenario({ gridSize: "e:medium", gridColors: "c:Cst ", fg: [240, 240, 240], bg: [51, 51, 51] });
assert.equal(r4.out, "dark_gray");

// 5. 当前文档有可见的实心“背景”图层 -> 附带 opaque_bg 标记；隐藏时不附带
let r5 = makeScenario({ gridSize: "e:medium", gridColors: "e:light" }, { bgVisible: true });
assert.equal(r5.out, "dark_gray:opaque_bg");
let r6 = makeScenario(r5.state, { bgVisible: false });
assert.equal(r6.out, "transparent");

// 6. 没有打开文档也能正常切换；写入未生效时返回 verify_failed
let r7 = makeScenario({ gridSize: "e:medium", gridColors: "e:light" }, { noDoc: true });
assert.equal(r7.out, "dark_gray");
let r8 = makeScenario({ gridSize: "e:medium", gridColors: "e:light" }, { ignoreSet: true });
assert.equal(r8.out, "verify_failed");

console.log("8 backdrop scenarios passed");
'''.replace("SCRIPT", json.dumps(ps.TOGGLE_BACKDROP_SCRIPT))
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
