"""文件置入流程及脚本语义回归；不修改用户的 Photoshop 文档。"""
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

    def test_selected_files_place_without_picker_and_preserve_sources(self):
        png = self.source.with_suffix('.png')
        png.write_bytes(b'image fixture')
        self.app.DoJavaScript.return_value = 'placed_files:2'
        paths = [str(self.source), str(png), str(png)]
        result = ps._place_files(self.app, self.window, self.native, self.cancel, paths)
        self.assertIn('2 个智能对象', result)
        self.assertEqual(self.app.DoJavaScript.call_count, 1)
        self.assertNotIn('openDialog', self.app.DoJavaScript.call_args.args[0])
        self.assertEqual(self.source.read_bytes(), b'test fixture')
        self.assertEqual(png.read_bytes(), b'image fixture')

    def test_selected_files_preflight_rejects_invalid_whole_batch(self):
        text = self.source.with_suffix('.txt')
        text.write_text('not an image')
        for paths in ([], [str(self.source)]*33, [str(self.source), str(text)],
                      [str(self.source), str(self.source.with_suffix('.missing.png'))],
                      ['relative.png'], [str(self.source.parent)]):
            with self.subTest(paths=paths):
                with self.assertRaises(ValueError):
                    ps._place_files(self.app, self.window, self.native, self.cancel, paths)
                self.app.DoJavaScript.assert_not_called()

    def test_selected_files_no_document_errors_and_window_guard(self):
        for status in ('no_document', 'same_document', 'invalid_source', 'place_failed:bad%20file'):
            self.app.DoJavaScript.return_value = status
            with self.assertRaises(ValueError):
                ps._place_files(self.app, self.window, self.native, self.cancel, [str(self.source)])
        self.app.reset_mock()
        self.native.foreground.return_value = 999
        self.native.valid.return_value = False
        with self.assertRaisesRegex(ValueError, '窗口已关闭'):
            ps._place_files(self.app, self.window, self.native, self.cancel, [str(self.source)])
        self.app.DoJavaScript.assert_not_called()

    def test_selected_files_allow_background_but_reject_modal_dialog(self):
        self.native.foreground.return_value = 999
        self.app.DoJavaScript.return_value = 'placed_files:1'
        result = ps._place_files(self.app, self.window, self.native, self.cancel, [str(self.source)])
        self.assertIn('1 个智能对象', result)
        self.app.reset_mock()
        self.native.enabled.return_value = False
        with self.assertRaisesRegex(ValueError, '对话框'):
            ps._place_files(self.app, self.window, self.native, self.cancel, [str(self.source)])
        self.app.DoJavaScript.assert_not_called()

    def test_selected_batch_javascript_rolls_back_partial_placement(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node 未安装')
        script = ps._place_files_script(['C:/素材/one.png', 'C:/素材/two.psb'])
        harness = r'''
const assert=require('assert');
const source=SCRIPT;
for(const mode of ['ok','empty','missing','self','fail_second','raster','changed','changed_last','restore_failed']) {
 let calls=0;
 const before={name:'original'};
 let history=before;
 const doc={id:17,get activeHistoryState(){return history;},
           set activeHistoryState(state){if(mode==='restore_failed'&&state===before)throw Error('history unavailable');history=state;},fullName:{fsName:mode==='self'?'C:/素材/two.psb':'C:/target.psd'}};
 const app={documents:mode==='empty'?[]:[doc],activeDocument:doc};
 function File(p){this.fsName=p;this.exists=!(mode==='missing'&&p.endsWith('two.psb'));}
 function ActionDescriptor(){this.values={};this.putPath=this.putBoolean=(k,v)=>this.values[k]=v;this.putEnumerated=(k,t,v)=>this.values[k]=v;}
 const charIDToTypeID=x=>x,stringIDToTypeID=x=>x,DialogModes={NO:0},LayerKind={SMARTOBJECT:'smart'};
 function executeAction(id,d,dialogs){
   assert.equal(id,'Plc ');assert.equal(dialogs,0);assert.equal(d.values.linked,false);
   calls++;doc.activeHistoryState={name:'placed'};
   if((mode==='fail_second'||mode==='restore_failed')&&calls===2)throw Error('bad file');
   doc.activeLayer={kind:mode==='raster'?'raster':'smart'};
   if(mode==='changed'||(mode==='changed_last'&&calls===2))app.activeDocument={id:18};
 }
 const result=eval(source);
 if(['empty','missing','self'].includes(mode)){assert.equal(calls,0);assert.strictEqual(doc.activeHistoryState,before);}
 else if(mode==='ok'){assert.equal(result,'placed_files:2');assert.equal(calls,2);}
 else if(mode==='restore_failed'){assert(result.startsWith('place_uncertain:'));assert.notStrictEqual(doc.activeHistoryState,before);}
 else if(mode==='changed'||mode==='changed_last'){assert(result.startsWith('place_uncertain:'));assert.strictEqual(doc.activeHistoryState,before);}
 else {assert(result.startsWith('place_failed:'));assert.strictEqual(doc.activeHistoryState,before);}
}
console.log('9 batch script scenarios passed');
'''.replace('SCRIPT', json.dumps(script))
        result = subprocess.run([node, '-e', harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_files_are_not_filtered_by_extension(self):
        for suffix in ('.png', '.PSB', '.jpg', '.jpeg', '.tiff', '.webp', '.custom'):
            with self.subTest(suffix=suffix):
                self.source = Path(self.temp.name) / ('置入测试' + suffix)
                self.source.write_bytes(b'fixture delegated to Photoshop')
                self.app.reset_mock()
                self.app.DoJavaScript.side_effect = [self.ready(), 'placed:layer']
                self.assertIn('已置入智能对象', self.place())
                self.assertEqual(self.app.DoJavaScript.call_count, 2)
                self.assertEqual(self.source.read_bytes(), b'fixture delegated to Photoshop')

    def test_picker_exposes_all_files_and_action_has_generic_title(self):
        self.assertIn('所有文件:*.*', ps.PSD_SOURCE_SCRIPT)
        self.assertNotIn('*.psd', ps.PSD_SOURCE_SCRIPT)
        self.assertEqual(ActionRegistry().resolve('photoshop.place_psd', 'photoshop').title, '置入文件')

    def test_unsupported_file_reports_photoshop_failure(self):
        self.app.DoJavaScript.side_effect = [self.ready(), 'place_failed:' + quote('invalid format')]
        with self.assertRaisesRegex(ValueError, '无法置入此文件.*') as caught:
            self.place()
        self.assertIn('invalid format', str(caught.exception))

    def test_cancel_and_no_document_do_not_place(self):
        self.app.DoJavaScript.return_value = 'cancelled'
        self.assertEqual(self.place(), '已取消置入文件')
        self.app.DoJavaScript.assert_called_once()
        self.app.DoJavaScript.return_value = 'no_document'
        with self.assertRaisesRegex(ValueError, '没有打开文档'):
            self.place()

    def test_invalid_missing_or_directory_source_never_places(self):
        for result in ('bad', 'ready:17\nrelative.psd', 'ready:x\n' + quote(str(self.source)),
                       'ready:17\n' + quote(str(self.source.with_suffix('.png'))),
                       'ready:17\n' + quote(self.temp.name)):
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
        scripts = {f'C:/素材/中文 & test.{ext}': ps._place_psd_script(17, f'C:/素材/中文 & test.{ext}')
                   for ext in ('psd', 'PSB', 'png', 'jpg', 'tiff', 'custom')}
        harness = r'''
const assert = require('assert');
const sources = SCRIPTS;
function run(mode, sourcePath) {
  const source = sources[sourcePath];
  let calls = 0;
  let descriptor;
  const previous = {name:'before'};
  const doc = {id:mode==='changed'?18:17, activeHistoryState:previous,
    fullName:{fsName:mode==='self'?sourcePath:'C:/target.psd'},
    activeLayer:{kind:'old',name:'old'}};
  const app = {documents:mode==='empty'?[]:[doc],activeDocument:doc};
  function File(path) { this.fsName=path; this.name=path.split('/').pop(); this.exists=mode!=='missing'; }
  function ActionDescriptor() { this.values={}; this.putPath=this.putBoolean=(key,value)=>this.values[key]=value;
    this.putEnumerated=(key,type,value)=>this.values[key]=value;
    if(mode==='changed_before_write')app.activeDocument={id:18}; }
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
  if(['changed','changed_before_write','empty','self','missing'].includes(mode)) assert.equal(calls,0);
  if(['raster','throw'].includes(mode)) assert.strictEqual(doc.activeHistoryState,previous);
  if(mode==='ok') {
    assert.equal(result,'placed:'+encodeURIComponent('中文素材'));
    assert.equal(descriptor.values.linked,false);
    assert.equal(descriptor.values.null.fsName,sourcePath);
  }
  return result;
}
for (const sourcePath of Object.keys(sources)) {
assert.equal(run('changed',sourcePath),'document_changed');
assert.equal(run('changed_before_write',sourcePath),'document_changed');
assert.equal(run('empty',sourcePath),'no_document');
assert.equal(run('self',sourcePath),'same_document');
assert.equal(run('missing',sourcePath),'invalid_source');
assert.equal(run('raster',sourcePath),'not_smart_object');
assert.equal(run('throw',sourcePath),'place_failed:'+encodeURIComponent('place failed'));
run('ok',sourcePath);
}
console.log('48 script scenarios passed');
'''.replace('SCRIPTS', json.dumps(scripts))
        result = subprocess.run([node, '-e', harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
