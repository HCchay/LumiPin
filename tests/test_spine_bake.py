"""烘焙适配器边界测试。小型 Node 协议替身不冒充真实编辑器烘焙。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import spine_bake as bake

NODE = Path('C:/Program Files/nodejs/node.exe')
FAKE = r'''
const fs=require('fs'),p=require('path'),readline=require('readline');
const request=process.argv[2], manifest=JSON.parse(fs.readFileSync(request,'utf8'));
let stopped=false,done=false;
const input=readline.createInterface({input:process.stdin});
input.on('line',line=>{if(line.trim()==='cancel')stopped=true});
input.on('close',()=>{if(!done)stopped=true});
const send=value=>process.stdout.write('@@SPINE_QUEUE@@'+JSON.stringify(value)+'\n');
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
(async()=>{
 const jobs=[];
 for(const job of manifest.jobs){
  if(job.input.includes('earlytree')){
   const child=require('child_process').spawn(process.execPath,['-e',"let n=0;setInterval(()=>require('fs').writeFileSync(process.argv[1],String(++n)),20)",p.join(p.dirname(request),'child-marker')],{stdio:'ignore',windowsHide:true});
   await delay(150);process.exit(1);
  }
  if(job.input.includes('early')){process.stderr.write('controller exited before confirmation');process.exitCode=1;input.close();return;}
  send({type:'job_started',id:job.id,input:job.input});
  const frame=Buffer.from('@@SPINE_QUEUE@@'+JSON.stringify({type:'progress',id:job.id,progress:{stage:'sampling',skeleton:'中文骨架',unit:'frames',completed:1,total:2}})+'\n');
  process.stdout.write(frame.subarray(0,frame.length-5));await delay(10);process.stdout.write(frame.subarray(frame.length-5));
  process.stdout.write('@@SPINE_QUEUE@@not-json\nordinary output\n');
  send({type:'progress',id:job.id,progress:['invalid-shape']});
  if(job.input.includes('slow'))for(let i=0;i<50&&!stopped;i++)await delay(20);
  let state=stopped?'cancelled':job.input.includes('fail')?'failed':'succeeded',result,error;
  if(state==='succeeded'){
   const root=job.options.output.slice(0,-6),output=p.join(root,'spine',p.basename(job.options.output)),report=p.join(root,'report.json');
   fs.mkdirSync(p.dirname(output),{recursive:true});fs.writeFileSync(output,'protocol fixture, not editor output');fs.writeFileSync(report,'{}');
   result={output,report,delivery:{passed:true,files:1}};
  }else error={message:state==='failed'?'expected sample failure':'stopped'};
  const record={id:job.id,input:job.input,state,...(result?{result}:{}),...(error?{error}:{})};jobs.push(record);
  if(!job.input.includes('noevent'))send({type:'job_finished',...record});
 }
 const summary={schemaVersion:1,finished:true,ownerPid:process.pid,runId:'fixture',jobs,
  succeeded:jobs.filter(j=>j.state==='succeeded').length,failed:jobs.filter(j=>j.state==='failed').length,cancelled:jobs.filter(j=>j.state==='cancelled').length};
 fs.writeFileSync(p.join(p.dirname(request),'results.json'),JSON.stringify(summary));
 send({type:'queue_finished',...summary});done=true;input.close();process.stdin.destroy();
 process.exitCode=manifest.jobs.some(j=>j.input.includes('badcode'))?1:summary.failed?1:summary.cancelled?130:0;
})().catch(e=>{console.error(e);process.exitCode=1;input.close()});
'''


class BakeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='LumiBake-')
        self.root = Path(self.temp.name)
        self.environment_patch = patch.dict(os.environ, {'APPDATA':str(self.root/'Roaming')}, clear=False)
        self.environment_patch.start()
        self.engine = self.root/'引擎 中文'
        self.engine.mkdir()
        (self.engine/'queue-cli.mjs').write_text("import {createRequire} from 'node:module';const require=createRequire(import.meta.url);\n"+FAKE,encoding='utf-8')
        for name in ('queue.mjs','project.mjs'):
            (self.engine/name).touch()
        targets = {'3.8':dict(id='3.8',editor='3.8.99'),'4.3':dict(id='4.3',editor='4.3.26')}
        qualities = {'balanced':dict(id='balanced',name='均衡')}
        (self.engine/'target-versions.json').write_text(json.dumps(dict(versions=list(targets.values()))),encoding='utf-8')
        (self.engine/'quality-presets.json').write_text(json.dumps(dict(presets=list(qualities.values()))),encoding='utf-8')
        self.spine = self.root/'Spine.com'
        self.spine.touch()
        self.environment = bake.BakeEnvironment(self.engine,NODE,self.spine,targets,qualities)
        self.options = bake.BakeOptions(output_directory=str(self.root/'输出 中文 空格'))
        self.cancel = threading.Event()

    def tearDown(self):
        self.environment_patch.stop()
        self.temp.cleanup()

    def source(self, name='中文 & 空格.spine', parent=None):
        path = (parent or self.root)/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'original sample')
        return path

    def run_batch(self, paths, progress=lambda event:None):
        return bake.run_bake_batch(paths,self.options,self.root/'data',self.cancel,progress,self.environment)

    def test_defaults_and_catalog_validation_do_not_rewrite_independent_settings(self):
        self.assertEqual(bake.BakeOptions().timeout,1800)
        settings = self.root/'settings.json'
        settings.write_text(json.dumps(dict(node=str(NODE),spine=str(self.spine))),encoding='utf-8')
        before = settings.read_bytes()
        updates = self.root/'updates'
        updates.mkdir()
        for version in ('3.8.99','4.3.26'):
            (updates/version).write_bytes(b'cached version marker')
        options = bake.BakeOptions(engine_directory=str(self.engine))
        env = bake.resolve_environment(options,settings_file=settings,updates=updates)
        self.assertEqual(env.node,NODE)
        self.assertEqual(env.spine,self.spine)
        self.assertEqual(settings.read_bytes(),before)
        (updates/'4.3.26').unlink()
        with patch('spine_bake.subprocess.Popen') as launch, self.assertRaisesRegex(ValueError,'不会自动下载'):
            bake.resolve_environment(options,settings_file=settings,updates=updates)
        launch.assert_not_called()

    def test_incomplete_windows_environment_is_refused_before_spine_launch(self):
        with patch.dict(os.environ, {'APPDATA':''}, clear=False), patch('spine_bake.subprocess.Popen') as launch:
            with self.assertRaisesRegex(ValueError,'环境不完整'):
                bake.resolve_environment(bake.BakeOptions())
        launch.assert_not_called()

    def test_unique_output_plans_protect_files_reports_folders_and_same_names(self):
        a,b = self.source(parent=self.root/'A'),self.source(parent=self.root/'B')
        parent = Path(self.options.output_directory)
        parent.mkdir()
        old = parent/(a.stem+'-baked38.spine')
        old.write_bytes(b'keep file')
        (parent/(a.stem+'-baked38-2')).mkdir()
        (parent/(a.stem+'-baked38-3.spine.report.json')).write_bytes(b'keep report')
        jobs = bake.plan_jobs([a,b,a],self.options,self.environment)
        self.assertEqual(len(jobs),2)
        self.assertTrue(jobs[0]['options']['output'].endswith('-4.spine'))
        self.assertTrue(jobs[1]['options']['output'].endswith('-5.spine'))
        self.assertTrue(all(j['timeoutMs']==1800000 and j['options']['bundle'] and j['options']['compute']=='cpu' for j in jobs))
        self.assertEqual(old.read_bytes(),b'keep file')

    def test_relative_output_is_refused_without_creating_a_project_directory(self):
        from dataclasses import replace
        with self.assertRaisesRegex(ValueError,'完整路径'):
            bake.plan_jobs([self.source()],replace(self.options,output_directory='relative-output'),self.environment)

    def test_log_open_failure_cannot_start_controller(self):
        source = self.source()
        original = Path.open
        def open_file(path,*args,**kwargs):
            if path.name=='queue.log':
                raise PermissionError('log unwritable')
            return original(path,*args,**kwargs)
        with patch.object(Path,'open',open_file),patch('spine_bake.subprocess.Popen') as launch:
            with self.assertRaisesRegex(PermissionError,'log unwritable'):
                self.run_batch([source])
        launch.assert_not_called()

    def test_controller_start_failure_closes_prepared_log(self):
        with patch('spine_bake.subprocess.Popen',side_effect=OSError('cannot start')):
            with self.assertRaisesRegex(OSError,'cannot start'):
                self.run_batch([self.source()])
        # Windows 能移动该文件，证明没有日志句柄遗留。
        log = next((self.root/'data').rglob('queue.log'))
        log.rename(log.with_suffix('.closed'))

    def test_cleanup_failure_is_bounded_and_never_waits_without_timeout(self):
        process = Mock()
        process.poll.return_value=None
        process.wait.side_effect=subprocess.TimeoutExpired('fixture',1)
        tree = Mock()
        tree.terminate.side_effect=OSError('termination denied')
        self.assertFalse(bake.stop_controller(process,tree,cooperative=.1))
        self.assertTrue(all(call.kwargs.get('timeout') is not None for call in process.wait.call_args_list))
        tree.terminate.assert_called_once()

    def test_broken_control_pipe_still_waits_for_terminal_cleanup(self):
        process=Mock()
        process.poll.return_value=None
        process.stdin.write.side_effect=BrokenPipeError('closed')
        process.stdin.close.side_effect=BrokenPipeError('closed on flush')
        self.assertTrue(bake.stop_controller(process,Mock(),cooperative=.1))
        process.wait.assert_called_once_with(timeout=.1)

    def test_pre_cancelled_batch_does_not_launch_or_resolve_editor(self):
        self.cancel.set()
        with patch('spine_bake.subprocess.Popen') as launch:
            result=self.run_batch([self.source()])
        self.assertEqual(result.cancelled,1)
        launch.assert_not_called()

    def test_runtime_cache_loss_stops_remaining_protocol_jobs(self):
        from dataclasses import replace
        self.environment=replace(self.environment,cached_versions=(self.root/'missing-version',))
        result=self.run_batch([self.source('fail.spine'),self.source('slow.spine'),self.source('later.spine')])
        self.assertEqual(result.failed,1)
        self.assertEqual(result.cancelled,2)
        self.assertIn('缓存已失效',result.error)

    def test_native_node_protocol_keeps_input_open_handles_utf8_and_failure_continues(self):
        a,b,c = self.source(),self.source('fail.spine'),self.source('later.spine')
        events=[]
        result=self.run_batch([a,b,c],events.append)
        self.assertFalse(result.error,result)
        self.assertEqual([item.status for item in result.items],['success','failed','success'])
        self.assertTrue(any('中文骨架' in event.get('message','') and '1/2 帧' in event.get('message','') for event in events))
        self.assertTrue(Path(result.items[0].output).is_file())
        self.assertEqual(a.read_bytes(),b'original sample')

    def test_cancel_waits_for_controller_terminal_and_preserves_records(self):
        timer=threading.Timer(.25,self.cancel.set)
        timer.start()
        try:
            result=self.run_batch([self.source('slow.spine'),self.source('later.spine')])
        finally:
            timer.cancel()
        self.assertFalse(result.error,result)
        self.assertEqual(result.cancelled,2)
        self.assertTrue(bake.read_json(Path(result.request).parent/'results.json')['finished'])
        self.assertFalse(bake.has_pending_cleanup())

    def test_early_controller_exit_resolves_waiting_items_as_failed(self):
        result=self.run_batch([self.source('early.spine'),self.source('later.spine')])
        self.assertEqual(result.failed,2)
        self.assertTrue(result.error)
        self.assertTrue(all(item.status!='queued' for item in result.items))

    def test_early_controller_exit_also_stops_its_native_grandchild(self):
        import time
        result=self.run_batch([self.source('earlytree.spine')])
        self.assertEqual(result.failed,1)
        marker=Path(result.request).parent/'child-marker'
        self.assertTrue(marker.exists())
        before=marker.read_bytes()
        time.sleep(.15)
        self.assertEqual(marker.read_bytes(),before,'控制器退出后孙进程仍在写入')
        self.assertFalse(result.cleanup_pending)

    def test_missing_success_event_cannot_be_recovered_as_unconfirmed_success(self):
        result=self.run_batch([self.source('noevent.spine')])
        self.assertEqual(result.success,0)
        self.assertTrue(result.error)

    def test_wrong_exit_code_keeps_verified_file_but_batch_is_not_successful(self):
        result=self.run_batch([self.source('badcode.spine')])
        self.assertEqual(result.success,1)
        self.assertTrue(result.error)
        self.assertTrue(Path(result.items[0].output).is_file())

    def test_output_location_uses_actual_returned_project_path(self):
        source=self.source()
        job=bake.plan_jobs([source],self.options,self.environment)[0]
        output=Path(job['options']['output']).with_suffix('')/'spine'/Path(job['options']['output']).name
        output.parent.mkdir(parents=True)
        output.write_bytes(b'fixture')
        report=output.parent.parent/'report.json'
        report.write_text('{}')
        returned=str(output).upper()
        result=bake.validated_result(job,'succeeded',dict(output=returned,report=str(report),delivery=dict(passed=True)))
        self.assertEqual(result.output_dir,str(Path(returned).parent.parent))


if __name__=='__main__':
    unittest.main()
