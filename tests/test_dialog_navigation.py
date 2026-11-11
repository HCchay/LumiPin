"""覆盖目录导航的消息边界、明确按钮选择和连续切换；不操作用户窗口。"""
import ctypes
from contextlib import ExitStack
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from search_core import interop as i


def handle(value):
    return value.value if hasattr(value, "value") else value


class AddressNavigationTests(unittest.TestCase):
    def setUp(self):
        self.user = Mock()
        self.user.IsWindow.return_value = True
        self.user.IsWindowVisible.return_value = True
        self.addCleanup(patch.stopall)
        patch.object(i, "user32", self.user).start()
        self.classes={10:'ToolbarWindow32',11:'Breadcrumb Parent',20:'Edit',21:'ComboBox',22:'ComboBoxEx32',30:'ToolbarWindow32',31:'msctls_progress32',32:'Address Band Root'}
        parents={10:11,11:31,20:21,21:22,22:31,30:31,31:32}
        self.ids={10:1001,20:41477}
        self.user.EnumChildWindows.side_effect=lambda hwnd,cb,data:[cb(h,0) for h in self.classes]
        self.user.GetDlgCtrlID.side_effect=lambda h:self.ids.get(handle(h),0)
        self.user.GetParent.side_effect=lambda h:parents.get(handle(h),0)
        patch.object(i.FileAppPluginHost,'get_window_class',side_effect=lambda h:self.classes.get(handle(h),'')).start()
        self.value=''
        # “转到”按钮查询：默认没有 0x64 命令编号（走按名称查找）；result_mask 模拟 32 位宿主的返回值不做符号扩展
        self.go_index=-1
        self.go_state=i.TBSTATE_ENABLED
        self.hung_queries=set()
        self.on_go_state=None
        self.result_mask=0xFFFFFFFF
        def message(h,msg,wp,lp,flags,timeout,out):
            if handle(h)==30 and msg in (i.TB_COMMANDTOINDEX,i.TB_GETSTATE):
                # 只用整数参数查询“转到”按钮，不跨进程传指针
                self.assertEqual((wp,lp),(i.ADDRESS_GO_COMMAND_ID,0))
                if msg in self.hung_queries:
                    return 0
                if msg==i.TB_GETSTATE and self.on_go_state:
                    self.on_go_state()
                result=(self.go_index if msg==i.TB_COMMANDTOINDEX else self.go_state)&self.result_mask
                ctypes.cast(out,ctypes.POINTER(ctypes.c_size_t)).contents.value=result
                return 1
            self.assertEqual(handle(h),20)
            if msg==i.WM_SETTEXT:
                self.value=ctypes.wstring_at(lp)
                result=1
            elif msg==i.WM_GETTEXT:
                value=ctypes.create_unicode_buffer(self.value)
                ctypes.memmove(lp,value,min(ctypes.sizeof(value),wp*ctypes.sizeof(ctypes.c_wchar)))
                result=len(self.value)
            else:
                self.fail('目录导航不允许发送输入/确认消息')
            ctypes.cast(out,ctypes.POINTER(ctypes.c_size_t)).contents.value=result
            return 1
        self.user.SendMessageTimeoutW.side_effect=message

    def test_directory_navigation_only_invokes_address_go_not_enter_or_idok(self):
        with patch.object(i.FileAppPluginHost,'_invoke_address_go',side_effect=lambda toolbar,check:toolbar==30 and check()) as go:
            self.assertTrue(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
            go.assert_called_once()
        self.user.SendMessageW.assert_not_called()
        self.user.PostMessageW.assert_not_called()

    def test_no_go_button_does_not_fall_back_to_keyboard(self):
        with patch.object(i.FileAppPluginHost,'_invoke_address_go',return_value=False):
            self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
        self.user.PostMessageW.assert_not_called()

    def test_hidden_address_retries_edit_activation_without_enter(self):
        self.user.IsWindowVisible.side_effect=lambda h:handle(h)!=20
        with patch.object(i.time,'sleep'),patch.object(i.FileAppPluginHost,'_invoke_address_go') as go:
            self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
            go.assert_not_called()
        self.assertEqual([c.args[1] for c in self.user.PostMessageW.call_args_list],[0x201,0x202])
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_lazy_address_edit_is_rediscovered_for_a_b_a_navigation(self):
        # 真实 Photoshop 选择框首次展开前没有 ComboBox / Edit，不能提前放弃。
        def enumerate_children(hwnd, cb, data):
            for h in self.classes:
                if h not in (20, 21, 22) or self.user.PostMessageW.call_count >= 2:
                    cb(h, 0)
        self.user.EnumChildWindows.side_effect = enumerate_children
        with patch.object(i.time, 'sleep'), patch.object(
            i.FileAppPluginHost, '_invoke_address_go', side_effect=lambda toolbar, check: toolbar == 30 and check()
        ) as go:
            for target in (r'C:\测试A', r'C:\测试B', r'C:\测试A'):
                # 模拟每次导航结束后，宿主销毁地址输入框，下次展开时重新创建。
                self.user.PostMessageW.reset_mock()
                self.assertTrue(i.FileAppPluginHost.navigate_dialog_via_address_bar(100, target))
                self.assertEqual([c.args[1] for c in self.user.PostMessageW.call_args_list], [0x201, 0x202])
                self.assertEqual(self.value, target)
        self.assertEqual(go.call_count, 3)
        self.user.SendMessageW.assert_not_called()

    def test_missing_address_edit_after_activation_remains_safe(self):
        self.classes.pop(20)
        with patch.object(i.time, 'sleep'), patch.object(i.FileAppPluginHost, '_invoke_address_go') as go:
            self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100, r'C:\测试'))
        go.assert_not_called()
        self.user.SendMessageTimeoutW.assert_not_called()
        self.user.SendMessageW.assert_not_called()
        self.assertEqual([c.args[1] for c in self.user.PostMessageW.call_args_list], [0x201, 0x202])

    def test_unknown_edit_or_foreign_toolbar_is_not_used(self):
        for field in ('id','toolbar'):
            with self.subTest(field=field):
                self.ids[20]=1148 if field=='id' else 41477
                self.classes[32]='Other' if field=='toolbar' else 'Address Band Root'
                self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_busy_host_does_not_receive_navigation_action(self):
        self.user.SendMessageTimeoutW.side_effect=None
        self.user.SendMessageTimeoutW.return_value=0
        with patch.object(i.FileAppPluginHost,'_invoke_address_go') as go:
            self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
            go.assert_not_called()

    def test_changed_address_is_not_submitted(self):
        def changed(toolbar,check):
            self.value=r'C:\用户刚输入的路径'
            return check()
        with patch.object(i.FileAppPluginHost,'_invoke_address_go',side_effect=changed):
            self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))

    def _posted(self):
        return [(handle(c.args[0]),)+tuple(c.args[1:]) for c in self.user.PostMessageW.call_args_list]

    def test_go_command_is_posted_without_enter_or_idok(self):
        # 32 位宿主（如 Spine）读不到按钮名称：按命令编号按下“转到”；两种返回值宽度都要认得
        self.go_index=0
        for mask in (0xFFFFFFFF,0xFFFFFFFFFFFFFFFF):
            with self.subTest(mask=hex(mask)):
                self.result_mask=mask
                self.user.PostMessageW.reset_mock()
                self.user.SendMessageTimeoutW.reset_mock()
                with patch.object(i.FileAppPluginHost,'_invoke_address_go') as go:
                    self.assertTrue(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
                go.assert_not_called()
                self.assertEqual(self.value,r'C:\测试')
                # 先写入路径、确认按钮可用，投递前再核对一次地址没被改动
                self.assertEqual(
                    [(handle(c.args[0]),c.args[1]) for c in self.user.SendMessageTimeoutW.call_args_list],
                    [(20,i.WM_SETTEXT),(30,i.TB_COMMANDTOINDEX),(30,i.TB_GETSTATE),(20,i.WM_GETTEXT)],
                )
                self.assertEqual(self._posted(),[(31,i.WM_COMMAND,0x64,30)])
        self.user.SendMessageW.assert_not_called()

    def test_missing_go_command_falls_back_to_named_button(self):
        # 认不到 0x64（两种返回值宽度下的 -1）时退回按名称查找，不投递命令
        for mask in (0xFFFFFFFF,0xFFFFFFFFFFFFFFFF):
            with self.subTest(mask=hex(mask)):
                self.result_mask=mask
                with patch.object(i.FileAppPluginHost,'_invoke_address_go',side_effect=lambda toolbar,check:toolbar==30 and check()) as go:
                    self.assertTrue(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
                go.assert_called_once()
        self.user.PostMessageW.assert_not_called()

    def test_unusable_go_command_is_not_posted(self):
        self.go_index=0
        for state in (0,i.TBSTATE_ENABLED|i.TBSTATE_HIDDEN,-1):
            with self.subTest(state=state):
                self.go_state=state
                with patch.object(i.FileAppPluginHost,'_invoke_address_go') as go:
                    self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
                go.assert_not_called()
        self.user.PostMessageW.assert_not_called()

    def test_hung_toolbar_gets_no_command(self):
        self.go_index=0
        for query in (i.TB_COMMANDTOINDEX,i.TB_GETSTATE):
            with self.subTest(query=hex(query)):
                self.hung_queries={query}
                with patch.object(i.FileAppPluginHost,'_invoke_address_go') as go:
                    self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
                go.assert_not_called()
        self.user.PostMessageW.assert_not_called()

    def test_changed_address_blocks_go_command(self):
        self.go_index=0
        def user_typed():
            self.value=r'C:\用户刚输入的路径'
        self.on_go_state=user_typed
        with patch.object(i.FileAppPluginHost,'_invoke_address_go') as go:
            self.assertFalse(i.FileAppPluginHost.navigate_dialog_via_address_bar(100,r'C:\测试'))
        go.assert_not_called()
        self.user.PostMessageW.assert_not_called()

    def test_go_command_requires_address_band_parent(self):
        self.go_index=0
        self.classes[31]='Other'
        self.assertIsNone(i.FileAppPluginHost._post_address_go_command(30,lambda:True))
        self.user.SendMessageTimeoutW.assert_not_called()
        self.user.PostMessageW.assert_not_called()


class UserEditingTests(unittest.TestCase):
    """判断用户是否正在地址栏里输入：只读地址输入框的文字，不发送其他消息。"""
    def setUp(self):
        self.user=Mock()
        self.user.IsWindow.return_value=True
        self.user.IsWindowVisible.return_value=True
        self.addCleanup(patch.stopall)
        patch.object(i,'user32',self.user).start()
        self.classes={10:'ToolbarWindow32',20:'Edit',21:'ComboBox',22:'ComboBoxEx32'}
        parents={20:21,21:22}
        self.ids={10:1001,20:41477}
        self.user.EnumChildWindows.side_effect=lambda hwnd,cb,data:[cb(h,0) for h in self.classes]
        self.user.GetDlgCtrlID.side_effect=lambda h:self.ids.get(handle(h),0)
        self.user.GetParent.side_effect=lambda h:parents.get(handle(h),0)
        patch.object(i.FileAppPluginHost,'get_window_class',side_effect=lambda h:self.classes.get(handle(h),'')).start()
        self.current='C:\\当前'
        patch.object(i.FileAppPluginHost,'get_dialog_current_folder',side_effect=lambda h:self.current).start()
        self.text=''
        self.length=None  # 不为 None 时，WM_GETTEXTLENGTH 返回这个值
        self.hung=False
        def message(h,msg,wp,lp,flags,timeout,out):
            self.assertEqual(handle(h),20)
            self.assertIn(msg,(i.WM_GETTEXTLENGTH,i.WM_GETTEXT))
            if self.hung:
                return 0
            if msg==i.WM_GETTEXTLENGTH:
                result=len(self.text) if self.length is None else self.length
            else:
                value=ctypes.create_unicode_buffer(self.text)
                ctypes.memmove(lp,value,min(ctypes.sizeof(value),wp*ctypes.sizeof(ctypes.c_wchar)))
                result=len(self.text)
            ctypes.cast(out,ctypes.POINTER(ctypes.c_size_t)).contents.value=result
            return 1
        self.user.SendMessageTimeoutW.side_effect=message

    def editing(self,text):
        self.text=text
        return i.FileAppPluginHost.is_user_editing_address(100,'C:\\目标')

    def test_hidden_or_missing_edit_is_not_editing(self):
        self.user.IsWindowVisible.return_value=False
        self.assertFalse(self.editing('C:\\别处'))
        self.user.IsWindowVisible.return_value=True
        self.classes.pop(20)
        self.assertFalse(self.editing('C:\\别处'))
        self.user.SendMessageTimeoutW.assert_not_called()

    def test_target_or_current_location_is_not_editing(self):
        for text in ('C:\\目标','C:\\目标\\','  C:\\当前  ','c:\\当前'):
            with self.subTest(text=text):
                self.assertFalse(self.editing(text))

    def test_desktop_display_name_matches_full_path(self):
        # 面包屑上显示“桌面”，点开地址栏后输入框里是完整路径
        self.current='桌面'
        with patch.object(i.FileAppPluginHost,'get_shell_display_name',return_value='桌面'):
            self.assertFalse(self.editing('C:\\Users\\me\\Desktop'))

    def test_other_text_unreadable_or_empty_counts_as_editing(self):
        for text in ('C:\\别处','C:\\目标\\子目录','C:\\当前\\子目录','','   '):
            with self.subTest(text=text):
                self.assertTrue(self.editing(text))
        for length in (0xFFFFFFFF,0x7FFFFFFF):
            with self.subTest(length=hex(length)):
                self.length=length
                self.assertTrue(self.editing('C:\\目标'))
        self.length=None
        self.hung=True
        self.assertTrue(self.editing('C:\\目标'))

    def test_unknown_current_location_counts_as_editing(self):
        self.current=''
        self.assertTrue(self.editing('C:\\别处'))
        self.assertFalse(self.editing('C:\\目标'))


class GoActionTests(unittest.TestCase):
    def run_go(self, entries, valid=True, fail=False):
        dispatch=Mock()
        dispatch.GetIDsOfNames.side_effect=lambda name:name
        invoked=[]
        def invoke(name,lcid,flags,result,*args):
            if name=='accChildCount':return len(entries)
            if name=='accDoDefaultAction':
                self.assertEqual((flags,result),(i.DISPATCH_METHOD,False))
                if fail:raise RuntimeError('宿主拒绝操作')
                invoked.append(args[0])
                return None
            entry=entries[args[0]-1]
            return entry[{'accName':0,'accRole':1,'accState':2}[name]]
        dispatch.Invoke.side_effect=invoke
        with patch.object(i.FileAppPluginHost,'_accessible_dispatch',return_value=dispatch):
            result=i.FileAppPluginHost._invoke_address_go(30,lambda:valid)
        return result,invoked

    def test_only_enabled_go_button_is_invoked(self):
        result,invoked=self.run_go([('刷新“下载”(F5)',43,0),('转到“C:\\测试”',43,0),('选择文件夹',43,0)])
        self.assertTrue(result)
        self.assertEqual(invoked,[2])

    def test_missing_disabled_hidden_unknown_or_stale_go_never_confirms(self):
        for entry,valid in [(('选择文件夹',43,0),True),(('刷新',43,0),True),(('转到',43,1),True),(('转到',43,0x8000),True),(('转到',12,0),True),(('转到',43,0),False)]:
            with self.subTest(entry=entry,valid=valid):
                self.assertEqual(self.run_go([entry],valid),(False,[]))

    def test_english_go_and_com_failure(self):
        self.assertEqual(self.run_go([('Go to "C:\\test"',43,0)]),(True,[1]))
        self.assertEqual(self.run_go([('转到',43,0)],fail=True),(False,[]))

    def test_real_com_dispatch_protocol_without_any_user_window(self):
        import pythoncom
        from win32com.server.policy import DynamicPolicy
        from win32com.server.util import wrap

        class Toolbar:
            def __init__(self):self.actions=[]
            def _dynamic_(self,name,lcid,flags,args):
                if name=='accChildCount':return 2
                if name=='accName':return '选择文件夹' if args[0]==1 else '转到“C:\\测试”'
                if name=='accRole':return 43
                if name=='accState':return 0
                if name=='accDoDefaultAction':
                    self.actions.append(args[0])
                    return None
                raise AssertionError(name)

        pythoncom.CoInitialize()
        dispatch=None
        try:
            toolbar=Toolbar()
            dispatch=wrap(toolbar,iid=pythoncom.IID_IDispatch,usePolicy=DynamicPolicy)
            with patch.object(i.FileAppPluginHost,'_accessible_dispatch',return_value=dispatch):
                self.assertTrue(i.FileAppPluginHost._invoke_address_go(30,lambda:True))
            self.assertEqual(toolbar.actions,[2])
        finally:
            dispatch=None
            pythoncom.CoUninitialize()


class FollowStateTests(unittest.TestCase):
    def setUp(self):
        self.monitor=i.FileDialogAutoSwitchMonitor()
        self.user=Mock()
        self.user.IsWindow.return_value=True
        self.addCleanup(patch.stopall)
        # 这些用例用 time.sleep(0.15) 驱动轮询节拍，走固定轮询回退路径（第 2B 步事件等待另有单测）
        patch.dict(os.environ,{'LUMIPIN_POLLING':'1'}).start()
        patch.object(i,'user32',self.user).start()
        patch.object(i.time,'sleep').start()
        self.clock=[10.0]
        patch.object(i.time,'monotonic',side_effect=lambda:self.clock[0]).start()
        patch.object(i.FileAppPluginHost,'is_legacy_folder_dialog',return_value=False).start()
        patch.object(i.FileAppPluginHost,'dialog_folder_matches',side_effect=lambda a,b:a==b).start()
        # 默认用户没在地址栏里输入；个别用例再改
        self.editing=patch.object(i.FileAppPluginHost,'is_user_editing_address',return_value=False).start()

    def test_unstarted_navigation_counts_toward_limit_without_claiming_success(self):
        limit=i.FileDialogAutoSwitchMonitor.MAX_SWITCH_ATTEMPTS
        with patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',return_value=False) as jump:
            self.monitor._try_switch_dialog(100,'C:\\A')
            self.monitor._try_switch_dialog(100,'C:\\A')
            self.assertEqual(jump.call_count,1)  # 间隔内不重试
            for _ in range(limit+2):
                self.clock[0]+=1
                self.monitor._try_switch_dialog(100,'C:\\A')
        # 没能发起的尝试也计数：用满就停，不会每 0.75 秒无限改写地址栏
        self.assertEqual(jump.call_count,limit)
        self.assertEqual(self.monitor._switched_dialog_hwnds,{})
        self.assertEqual(self.monitor._switch_attempts,{(100,'c:\\a'):limit})

    def test_exhausted_retries_stop_without_claiming_success(self):
        limit=i.FileDialogAutoSwitchMonitor.MAX_SWITCH_ATTEMPTS
        with patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',return_value=True) as jump,patch.object(i.FileAppPluginHost,'get_dialog_current_folder',return_value='C:\\old'):
            for _ in range(limit+2):
                self.monitor._try_switch_dialog(100,'C:\\A')
                self.clock[0]+=1
            self.assertEqual(jump.call_count,limit)
            self.clock[0]+=60
            self.monitor._try_switch_dialog(100,'C:\\A')
            self.assertEqual(jump.call_count,limit)
            self.assertEqual(self.monitor._switched_dialog_hwnds,{})
            # 换了目标重新计数
            self.monitor._try_switch_dialog(100,'C:\\B')
        self.assertEqual([c.args[1] for c in jump.call_args_list],['C:\\A']*limit+['C:\\B'])
        self.assertEqual(self.monitor._switched_dialog_hwnds,{})

    def test_user_editing_stops_retries_but_first_attempt_is_not_blocked(self):
        self.editing.return_value=True
        with patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',return_value=True) as jump,patch.object(i.FileAppPluginHost,'get_dialog_current_folder',return_value='C:\\old'):
            self.monitor._try_switch_dialog(100,'C:\\A')
            # 第一次尝试是对话框刚打开或资源管理器刚换了位置，照常跳转；只在重试前检查
            self.editing.assert_not_called()
            for _ in range(3):
                self.clock[0]+=1
                self.monitor._try_switch_dialog(100,'C:\\A')
        self.editing.assert_called_once_with(100,'C:\\A')
        self.assertEqual(jump.call_count,1)
        self.assertEqual(self.monitor._switched_dialog_hwnds,{})

    def test_closed_or_temporarily_unreadable_dialog_is_not_success(self):
        for alive in (False,True):
            self.user.IsWindow.return_value=alive
            self.clock[0]+=1
            with patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',return_value=True),patch.object(i.FileAppPluginHost,'get_dialog_current_folder',return_value=''):
                self.monitor._try_switch_dialog(100,'C:\\A')
            self.assertEqual(self.monitor._switched_dialog_hwnds,{})

    def test_verified_navigation_records_success(self):
        with patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',return_value=True),patch.object(i.FileAppPluginHost,'get_dialog_current_folder',return_value='C:\\A'):
            self.monitor._try_switch_dialog(100,'C:\\A')
        self.assertEqual(self.monitor._switched_dialog_hwnds,{100:'C:\\A'})
        self.assertEqual(self.monitor._switch_attempts,{})

    def test_confirmed_legacy_picker_preserves_existing_no_address_behavior(self):
        with patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',return_value=True),patch.object(i.FileAppPluginHost,'get_dialog_current_folder',return_value=''),patch.object(i.FileAppPluginHost,'is_legacy_folder_dialog',return_value=True):
            self.monitor._try_switch_dialog(100,'C:\\A')
        self.assertEqual(self.monitor._switched_dialog_hwnds,{100:'C:\\A'})

    def _run_a_b_a_sequence(self, delayed_b=False, event_mode=False):
        frames=['C:\\A','C:\\B','C:\\A','C:\\A']
        if event_mode:
            frames.insert(0,'C:\\A')  # 第一轮无对话框，验证从空闲等待被 SHOW 事件唤醒。
        step=[0]
        current=['C:\\initial']
        self.monitor._running=True
        self.user.GetForegroundWindow.return_value=10
        self.user.EnumWindows.side_effect=lambda cb,data:None if event_mode and step[0]==0 else cb(100,0)
        self.user.GetWindowThreadProcessId.side_effect=lambda h,p:setattr(ctypes.cast(p,ctypes.POINTER(i.wintypes.DWORD)).contents,'value',999)
        def advance():
            step[0]+=1
            if delayed_b and step[0]==(3 if event_mode else 2):current[0]='C:\\B'
            self.clock[0]+=1
            if step[0]==len(frames):self.monitor.stop()
        def tick(delay):
            if delay==.15 and not event_mode:
                advance()
        def navigate(h,target):
            if not (delayed_b and target=='C:\\B'):current[0]=target
            return True
        with ExitStack() as stack:
            if event_mode:
                # 使用真实等待器和事件过滤逻辑，只模拟消息投递与 Explorer/对话框，
                # 不在用户桌面安装钩子，也不点击或导航真实窗口。
                waiter=i._WinEventWaiter()
                stack.callback(waiter.close)
                stack.enter_context(patch.dict(os.environ,{'LUMIPIN_POLLING':''}))
                stack.enter_context(patch.object(i,'_WinEventWaiter',return_value=waiter))
                install=stack.enter_context(patch.object(waiter,'install',return_value=True))
                stack.enter_context(patch.object(waiter,'track_explorer'))
                stack.enter_context(patch.object(waiter,'_foreground',return_value=10))
                stack.enter_context(patch.object(waiter,'_class_of',side_effect=lambda h:'#32770' if h==100 else 'CabinetWClass'))
                waits=stack.enter_context(patch.object(waiter,'wait',wraps=waiter.wait))
                def pump():
                    advance()
                    event=(i.EVENT_OBJECT_SHOW if step[0]==1 else
                           i.EVENT_OBJECT_NAMECHANGE if step[0]==2 else i.EVENT_SYSTEM_FOREGROUND)
                    waiter._on_event(None,event,100 if step[0]==1 else 10,0,0,0,0)
                stack.enter_context(patch.object(waiter,'_pump',side_effect=pump))
            with patch.object(i.ShellInterop,'attach_to_default_desktop'),patch.object(i.ole32,'CoInitialize'),patch.object(i.time,'sleep',side_effect=tick),patch.object(i.FileAppPluginHost,'get_window_class',side_effect=lambda h:'#32770' if h==100 else 'CabinetWClass'),patch.object(i.FileAppPluginHost,'_check_is_file_dialog',return_value=True),patch.object(i.FileAppPluginHost,'is_dialog_ready',return_value=True),patch.object(i.FileAppPluginHost,'get_window_title',return_value='选择文件夹'),patch.object(i.FileAppPluginHost,'query_opened_explorer_folders',side_effect=lambda **kw:[('folder',frames[step[0]])]),patch.object(i.FileAppPluginHost,'get_dialog_current_folder',side_effect=lambda h:current[0]),patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',side_effect=navigate) as jump:
                self.monitor._poll_loop()
            if event_mode:
                install.assert_called_once()
                self.assertEqual([c.args[0] for c in waits.call_args_list],[2.0,.15,.15,.15,.15])
                self.assertEqual(waiter.wake_count,5)
                self.assertIsNone(waiter._wake_event)
        self.assertEqual([c.args[1] for c in jump.call_args_list],['C:\\A','C:\\B','C:\\A'])
        self.assertEqual(self.monitor._switched_dialog_hwnds,{100:'C:\\A'})
        self.user.SetForegroundWindow.assert_not_called()
        self.user.PostMessageW.assert_not_called()

    def test_full_monitor_continuous_a_b_a_keeps_latest_request(self):
        self._run_a_b_a_sequence()

    def test_pending_b_finishing_late_does_not_hide_return_to_a(self):
        self._run_a_b_a_sequence(delayed_b=True)

    def test_event_mode_idle_show_then_continuous_a_b_a(self):
        self._run_a_b_a_sequence(event_mode=True)

    def test_event_mode_delayed_b_still_finishes_at_latest_a(self):
        self._run_a_b_a_sequence(delayed_b=True,event_mode=True)

    def _run_polls(self, frames, navigate):
        """固定轮询跑完 frames（每轮资源管理器的跟随目标），每轮时钟 +1 秒；返回跳转调用的目标序列。"""
        step=[0]
        self.monitor._running=True
        self.user.GetForegroundWindow.return_value=10
        self.user.EnumWindows.side_effect=lambda cb,data:cb(100,0)
        self.user.GetWindowThreadProcessId.side_effect=lambda h,p:setattr(ctypes.cast(p,ctypes.POINTER(i.wintypes.DWORD)).contents,'value',999)
        def tick(delay):
            if delay==.15:
                step[0]+=1
                self.clock[0]+=1
                if step[0]==len(frames):self.monitor.stop()
        with patch.object(i.ShellInterop,'attach_to_default_desktop'),patch.object(i.ole32,'CoInitialize'),patch.object(i.time,'sleep',side_effect=tick),patch.object(i.FileAppPluginHost,'get_window_class',side_effect=lambda h:'#32770' if h==100 else 'CabinetWClass'),patch.object(i.FileAppPluginHost,'_check_is_file_dialog',return_value=True),patch.object(i.FileAppPluginHost,'is_dialog_ready',return_value=True),patch.object(i.FileAppPluginHost,'get_window_title',return_value='选择文件夹'),patch.object(i.FileAppPluginHost,'query_opened_explorer_folders',side_effect=lambda **kw:[('folder',frames[step[0]])]),patch.object(i.FileAppPluginHost,'get_dialog_current_folder',return_value='C:\\initial'),patch.object(i.FileAppPluginHost,'jump_file_dialog_to_path',side_effect=navigate) as jump:
            self.monitor._poll_loop()
        return [c.args[1] for c in jump.call_args_list]

    def test_unreachable_target_stops_until_explorer_target_changes(self):
        # 跳不过去（地址始终不变）：同一目标用满次数就停；资源管理器换了位置（含 A→B→A）才重新开始
        limit=i.FileDialogAutoSwitchMonitor.MAX_SWITCH_ATTEMPTS
        frames=['C:\\A']*(limit+4)+['C:\\B']*2+['C:\\A']*2
        self.assertEqual(self._run_polls(frames,lambda h,target:True),['C:\\A']*limit+['C:\\B']*2+['C:\\A']*2)
        self.assertEqual(self.monitor._switched_dialog_hwnds,{})
        self.user.PostMessageW.assert_not_called()


if __name__=='__main__':
    unittest.main()
