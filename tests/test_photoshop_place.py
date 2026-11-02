"""PSD 置入流程及脚本语义回归；不修改用户的 Photoshop 文档。"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

import photoshop_actions as ps
from action_registry import ActionRegistry
from task_control import TaskCancelled


class PhotoshopPlaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / '中文 & 素材.PSD'
        self.source.write_bytes(b'test fixture')
        self.app = Mock()
        self.window = Mock(hwnd=101, executable='photoshop.exe')
        self.native = Mock()
        self.native.valid.return_value = True
        self.native.foreground.return_value = 101
        self.cancel = threading.Event()

    def ready(self):
        return 'ready:17\n' + quote(str(self.source))

    def place(self):
        return ps._place_psd(self.app, self.window, self.native, self.cancel)

    def test_success_preserves_source(self):
        self.app.DoJavaScript.side_effect = [self.ready(), 'placed:' + quote('中文素材')]
        self.assertIn('已置入智能对象：中文素材', self.place())
        self.assertEqual(self.source.read_bytes(), b'test fixture')
        self.assertEqual(self.app.DoJavaScript.call_count, 2)

    def test_cancel_and_no_document_do_not_place(self):
        self.app.DoJavaScript.return_value = 'cancelled'
        self.assertEqual(self.place(), '已取消置入 PSD')
        self.app.DoJavaScript.assert_called_once()
        self.app.DoJavaScript.return_value = 'no_document'
        with self.assertRaisesRegex(ValueError, '没有打开文档'):
            self.place()

    def test_invalid_missing_or_non_psd_source_never_places(self):
        for result in ('bad', 'ready:17\nrelative.psd', 'ready:x\n' + quote(str(self.source)),
                       'ready:17\n' + quote(str(self.source.with_suffix('.png')))):
            with self.subTest(result=result):
                self.app.reset_mock()
                self.app.DoJavaScript.return_value = result
                with self.assertRaises(ValueError):
                    self.place()
                self.app.DoJavaScript.assert_called_once()
        self.source.unlink()
        self.app.DoJavaScript.return_value = self.ready()
        with self.assertRaises(ValueError):
            self.place()

    def test_focus_change_and_cancellation_stop_before_mutation(self):
        self.app.DoJavaScript.return_value = self.ready()
        self.native.foreground.return_value = 999
        with self.assertRaisesRegex(ValueError, '窗口已切换'):
            self.place()
        self.app.DoJavaScript.assert_called_once()
        self.native.foreground.return_value = 101
        self.cancel.set()
        with self.assertRaises(TaskCancelled):
            self.place()

    def test_script_failures_are_not_reported_as_success(self):
        for result in ('document_changed', 'no_document', 'same_document', 'invalid_source', 'not_smart_object', 'unexpected'):
            with self.subTest(result=result):
                self.app.DoJavaScript.side_effect = [self.ready(), result]
                with self.assertRaises(ValueError):
                    self.place()

    def test_com_dispatch_and_release(self):
        with patch('pythoncom.CoInitialize'), patch('pythoncom.CoUninitialize') as release, patch('win32com.client.GetActiveObject', return_value=self.app), patch.object(ps, '_place_psd', return_value='placed') as place:
            self.assertEqual(ps.run_photoshop_action('place_psd', self.window, self.native, self.cancel), 'placed')
            place.assert_called_once_with(self.app, self.window, self.native, self.cancel)
        release.assert_called_once()

    def test_action_only_in_photoshop(self):
        registry = ActionRegistry()
        self.assertIn('photoshop.place_psd', [a.id for a in registry.applicable('photoshop')])
        for profile in ('general', 'unity', 'explorer'):
            self.assertNotIn('photoshop.place_psd', [a.id for a in registry.applicable(profile)])

    def test_javascript_descriptor_document_guard_and_rollback(self):
        node = shutil.which('node')
        if not node:
            candidate = Path.home() / '.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe'
            node = str(candidate) if candidate.is_file() else None
        if not node:
            self.skipTest('Node 未安装，跳过 ExtendScript 模拟执行')
        script = ps._place_psd_script(17, 'C:/素材/中文 & test.psd')
        harness = r'''
const assert = require('assert');
const source = SCRIPT;
function run(mode) {
  let calls = 0;
  let descriptor;
  const previous = {name:'before'};
  const doc = {id:mode==='changed'?18:17, activeHistoryState:previous,
    fullName:{fsName:mode==='self'?'C:/素材/中文 & test.psd':'C:/target.psd'},
    activeLayer:{kind:'old',name:'old'}};
  const app = {documents:mode==='empty'?[]:[doc],activeDocument:doc};
  function File(path) { this.fsName=path; this.name=path.split('/').pop(); this.exists=mode!=='missing'; }
  function ActionDescriptor() { this.values={}; this.putPath=this.putBoolean=(key,value)=>this.values[key]=value;
    this.putEnumerated=(key,type,value)=>this.values[key]=value; }
  const charIDToTypeID = value=>value, stringIDToTypeID=value=>value;
  const DialogModes = {NO:0}, LayerKind = {SMARTOBJECT:'smart'};
  function executeAction(id, desc, dialogs) {
    calls++; descriptor=desc;
    assert.equal(id,'Plc '); assert.equal(dialogs,0);
    doc.activeHistoryState={name:'after'};
    if(mode==='throw') throw Error('place failed');
    doc.activeLayer={kind:mode==='raster'?'pixels':'smart',name:'中文素材'};
  }
  let result;
  try { result=eval(source); } catch(e) { if(mode!=='throw') throw e; result='thrown'; }
  if(['changed','empty','self','missing'].includes(mode)) assert.equal(calls,0);
  if(['raster','throw'].includes(mode)) assert.strictEqual(doc.activeHistoryState,previous);
  if(mode==='ok') {
    assert.equal(result,'placed:'+encodeURIComponent('中文素材'));
    assert.equal(descriptor.values.linked,false);
    assert.equal(descriptor.values.null.fsName,'C:/素材/中文 & test.psd');
  }
  return result;
}
assert.equal(run('changed'),'document_changed');
assert.equal(run('empty'),'no_document');
assert.equal(run('self'),'same_document');
assert.equal(run('missing'),'invalid_source');
assert.equal(run('raster'),'not_smart_object');
assert.equal(run('throw'),'thrown');
run('ok');
console.log('7 script scenarios passed');
'''.replace('SCRIPT', json.dumps(script))
        result = subprocess.run([node, '-e', harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
