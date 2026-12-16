"""隔离模拟 Releases 和程序文件，禁止修改真实安装、联网、启动真实应用或退出当前会话。"""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
import zipfile

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

import app_updates as api
import update_installer as installer
from config_manager import APP_VERSION, ConfigManager
from brand_icon import create_brand_icon
from main import ConfigurationWindow, LumiPinController
from task_control import TaskCancelled
from update_ui import UpdateManager


APP = QApplication.instance() or QApplication([])
OLD, NEW = '2.9.1', '2.10.0'
NAME = f'LumiPin-{NEW}-20261216-abcdef0-win64.zip'


def package(version, *, dirty=False):
    meta = {'product': 'LumiPin', 'version': version + '.0', 'dirty': dirty, 'commit': 'abcdef0'}
    return {installer.MANIFEST: json.dumps(meta).encode(), installer.EXE: version.encode(),
            '_internal/' + installer.HELPER: b'helper', '使用说明.txt': version.encode(),
            'presets/photoshop/test.kys': b'presets'}


def archive(files):
    stream = BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        for filename, data in files.items():
            z.writestr('LumiPin/' + filename, data)
    return stream.getvalue()


def metadata(data=b'abc'):
    return {'tag_name': 'v' + NEW, 'body': '新的功能\n修复问题', 'draft': False, 'prerelease': False,
            'assets': [{'name': NAME, 'state': 'uploaded', 'size': len(data),
                        'browser_download_url': f'{api.RELEASES}/download/v{NEW}/{NAME}',
                        'digest': 'sha256:' + hashlib.sha256(data).hexdigest()}]}


def response(data):
    stream = BytesIO(data)
    stream.status = 200
    return stream


class ReleaseTests(unittest.TestCase):
    def test_numeric_stable_newer_only(self):
        info = metadata()
        self.assertEqual(api.parse_release(info, OLD).version, NEW)
        for current in (NEW, '3.0.0', '2.10.1'):
            self.assertIsNone(api.parse_release(info, current))
        for key in ('draft', 'prerelease'):
            self.assertIsNone(api.parse_release(dict(info, **{key: True}), OLD))
        for tag in ('v2.10.0-beta', 'v3.0', 'v3.0.0/other', 'refs/heads/main', 'v0003.0.0'):
            with self.assertRaises(ValueError):
                api.parse_release(dict(info, tag_name=tag), OLD)

    def test_wrong_source_digest_build_or_ambiguous_assets_are_rejected(self):
        info = metadata()
        asset = info['assets'][0]
        for fields in ({'digest': None}, {'size': api.MAX_DOWNLOAD+1}, {'size': 0},
                       {'name': NAME.replace('win64', 'dirty-win64')}, {'name': 'Source code.zip'},
                       {'browser_download_url': 'https://example.invalid/' + NAME},
                       {'name': NAME.replace(NEW, OLD)}, {'state': 'new'}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                api.parse_release(dict(info, assets=[dict(asset, **fields)]), OLD)
        with self.assertRaises(ValueError):
            api.parse_release(dict(info, assets=[asset, asset]), OLD)
        redirect = api._GitHubRedirect()
        for url in ('http://github.com/a', 'https://release-assets.githubusercontent.com.other/a',
                    'https://github.com@malicious.invalid/file'):
            with self.assertRaises(ValueError):
                redirect.redirect_request(None, None, 302, '', {}, url)

    def test_latest_no_release_rate_limit_and_normal(self):
        with patch.object(api, '_open', return_value=response(json.dumps(metadata()).encode())) as get:
            self.assertEqual(api.check_latest(OLD).filename, NAME)
            get.assert_called_once_with(api.LATEST)
        for code in (404, 403, 429, 500):
            with patch.object(api, '_open', side_effect=HTTPError(api.LATEST, code, '', {}, None)):
                if code == 404:
                    self.assertIsNone(api.check_latest(OLD))
                else:
                    with self.assertRaises(ValueError):
                        api.check_latest(OLD)


class InstallationTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name) / '工具 目录'
        for name, data in package(OLD).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.userfile = self.root / '个人画布.lumiref'
        self.userfile.write_bytes(b'mine')
        self.preset = self.root / 'presets/photoshop/test.kys'
        self.preset.write_bytes(b'custom')
        self.enterContext(patch.object(api.app_paths, 'app_dir', return_value=self.root))
        self.enterContext(patch.object(api.app_paths, 'is_frozen', return_value=True))
        self.enterContext(patch.object(api.app_paths, 'data_dir', return_value=Path(t.name)/'data'))

    def prepare(self, files=None, *, corrupt=False, cancel=None):
        payload = archive(package(NEW) if files is None else files)
        release = api.parse_release(metadata(payload), OLD)
        self.progress = Mock()
        with patch.object(api, '_open', return_value=response(payload if not corrupt else b'x'+payload[1:])):
            return api.prepare_update(release, OLD, cancel, self.progress)

    def verify(self, version):
        self.assertEqual((self.root / installer.EXE).read_text(), version)
        self.assertEqual((self.root / '使用说明.txt').read_text(), version)
        installer.check_layout(self.root, version)
        self.assertEqual(self.userfile.read_bytes(), b'mine')
        self.assertEqual(self.preset.read_bytes(), b'custom')

    def test_prepare_then_install_preserves_files(self):
        job = self.prepare()
        self.verify(OLD)
        self.assertEqual(self.progress.call_args.args[1], 100)
        start = Mock()
        installer.install(job.work, OLD, NEW, start=start)
        start.assert_called_once_with(self.root, NEW)
        self.verify(NEW)
        self.assertFalse((job.work/'previous').exists())

    def test_integrity_rejection_metadata_and_cancellation_clean_up(self):
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.prepare(corrupt=True)
        for files in (package(OLD), package(NEW, dirty=True), {installer.EXE:b'new'}):
            with self.assertRaises((ValueError, OSError)):
                self.prepare(files)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(TaskCancelled):
            self.prepare(cancel=stop)
        self.verify(OLD)
        self.assertFalse(list(self.root.glob(installer.WORK_PREFIX+'*')))

    def test_foreign_zip_paths_links_and_windows_names_rejected(self):
        for name in ('../outside', 'dir/../../p', 'C:/tmp', 'dir/aux.txt',
                     'dir/.. /file', 'dir/file:stream', '/outside', 'name.', 'name '):
            files = package(NEW)
            files[name] = b'bad'
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare(files)
        # Windows 写 ZIP 时会自动将反斜杠标准化，直接构造未规范化的目录项。
        with self.assertRaises(ValueError):
            api._member_path(zipfile.ZipInfo('LumiPin/dir\\file'))
        link = zipfile.ZipInfo('LumiPin/_internal/link')
        link.external_attr = 0o120777 << 16
        with self.assertRaises(ValueError):
            api._member_path(link)
        self.verify(OLD)

    def test_cancel_after_download_removes_staging_without_touching_original(self):
        payload = archive(package(NEW))
        release = api.parse_release(metadata(payload), OLD)
        stop = threading.Event()
        with patch.object(api, '_open', return_value=response(payload)), self.assertRaises(TaskCancelled):
            api.prepare_update(release, OLD, stop, lambda *args: stop.set())
        self.verify(OLD)
        self.assertFalse(list(self.root.glob(installer.WORK_PREFIX+'*')))

    def test_source_and_data_in_runtime_are_protected(self):
        with patch.object(api.app_paths, 'is_frozen', return_value=False), self.assertRaises(ValueError):
            self.prepare()
        with patch.object(api.app_paths, 'data_dir', return_value=self.root/'_internal'/'userdata'), \
                self.assertRaises(ValueError):
            self.prepare()
        self.verify(OLD)

    def test_start_failure_rolls_back_and_relaunches_old(self):
        job = self.prepare()
        start = Mock(side_effect=[RuntimeError('startup failed'), None])
        with self.assertRaisesRegex(RuntimeError, '重新启动原版本'):
            installer.install(job.work, OLD, NEW, start=start)
        self.assertEqual(start.call_args_list, [call(self.root, NEW), call(self.root, None)])
        self.verify(OLD)

    def test_helper_failures_restore_files_before_reporting_without_desktop_ui(self):
        # 仅用替身接收系统弹窗，故障测试不能打断桌面上正在使用 LumiPin 的用户。
        for probe_code, reason in ((2, '新版启动自检未通过'), (0, '新版启动后提前退出')):
            job = self.prepare()
            helper = str(job.work / installer.HELPER)
            entry = Mock(frozen=True, executable=helper, argv=[helper, '1234', OLD, NEW])
            with self.subTest(reason=reason), patch.object(installer, 'sys', entry), \
                    patch.object(installer, '_wait_for_exit') as wait, \
                    patch.object(installer, 'ctypes') as windows, \
                    patch.object(installer, 'subprocess') as child:
                child.run.return_value.returncode = probe_code
                child.Popen.return_value.wait.return_value = 3
                alert = windows.windll.user32.MessageBoxW
                alert.side_effect = lambda *args: self.verify(OLD)
                self.assertEqual(installer.main(), 1)
                wait.assert_called_once_with(1234)
                alert.assert_called_once()
                self.assertIn(reason, alert.call_args.args[1])
                self.assertEqual(child.Popen.call_count, 1 if probe_code else 2)
                self.assertEqual(child.Popen.call_args.args[0], [str(self.root / installer.EXE), '--autostart'])
                self.assertTrue((job.work / 'finished').is_file())
                self.verify(OLD)

    def test_each_partial_move_is_reversible(self):
        real_move = installer._move
        for fault in range(1, 7):
            job = self.prepare()
            calls = 0
            def move(old, new):
                nonlocal calls
                calls += 1
                if calls == fault:
                    raise PermissionError('locked')
                real_move(old, new)
            start = Mock()
            with self.subTest(fault=fault), patch.object(installer, '_move', side_effect=move), \
                    self.assertRaises(RuntimeError):
                installer.install(job.work, OLD, NEW, start=start)
            start.assert_called_once_with(self.root, None)
            self.verify(OLD)
            job.discard()

    def test_launch_is_once_and_quit_does_not_delete_handoff(self):
        job = self.prepare()
        with patch('subprocess.Popen') as launch:
            job.launch()
            self.assertEqual(launch.call_args.kwargs['env']['PYINSTALLER_RESET_ENVIRONMENT'], '1')
            with self.assertRaises(ValueError):
                job.launch()
            launch.assert_called_once()
        job.discard()
        self.assertTrue((job.work / installer.HELPER).is_file())


class UpdateWindowTests(unittest.TestCase):
    def setUp(self):
        self.c = Mock()
        self.c.config.get.return_value = True
        self.m = UpdateManager(self.c)
        self.addCleanup(self.m.close)
        self.release = api.parse_release(metadata(), OLD)
        self.check = self.enterContext(patch('update_ui.check_latest', return_value=self.release))
        self.enterContext(patch.object(api.app_paths, 'is_frozen', return_value=True))
        self.prepare = self.enterContext(patch('update_ui.prepare_update'))

    def wait(self):
        end = time.monotonic() + 3
        while self.m.task.busy and time.monotonic() < end:
            QTest.qWait(10)
        self.assertFalse(self.m.task.busy)
        APP.processEvents()

    def test_periodic_quiet_deduplicated_no_silent_download(self):
        self.m.start()
        self.assertEqual(self.m.timer.interval(), 21600000)
        self.c.config.get.return_value = False
        self.m._automatic()
        self.check.assert_not_called()
        self.c.config.get.return_value = True
        for _ in range(2):
            self.m._automatic()
            self.wait()
        self.assertIsNone(self.m.dialog)
        self.c.tray.showMessage.assert_called_once()
        self.assertIn(NEW, self.m.menu_text())
        icon = self.c.tray.setIcon.call_args.args[0]
        self.assertNotEqual(icon.pixmap(16, 16).toImage(), create_brand_icon().pixmap(16, 16).toImage())
        self.check.return_value = None
        self.m._automatic()
        self.wait()
        self.assertEqual(self.c.tray.setIcon.call_args.args[0].cacheKey(), create_brand_icon().cacheKey())
        self.prepare.assert_not_called()

    def test_manual_check_and_single_click_then_deferred_retry(self):
        self.m.show()
        self.wait()
        self.assertIn(NEW, self.m.dialog.title.text())
        self.assertIn(APP_VERSION, self.m.dialog.title.text())
        self.assertEqual(self.m.dialog.notes.toPlainText(), self.release.notes)
        QTest.mouseClick(self.m.dialog.action, Qt.LeftButton)
        self.wait()
        self.c.quit_app.assert_called_once_with(restart=True, update=self.prepare.return_value)
        self.m.dialog.reject()
        self.m.show()
        QTest.mouseClick(self.m.dialog.action, Qt.LeftButton)
        self.assertEqual(self.c.quit_app.call_count, 2)
        self.prepare.assert_called_once()

    def test_cancel_does_not_quit_even_if_download_finished(self):
        stop = threading.Event()
        job = Mock()
        self.prepare.side_effect = lambda *args: (stop.wait(2), job)[1]
        self.m.show()
        self.wait()
        self.m.act()
        self.m.dialog.reject()
        stop.set()
        self.wait()
        job.discard.assert_called_once()
        self.c.quit_app.assert_not_called()

    def test_network_error_is_quiet_and_manual_retry_works(self):
        self.check.side_effect = [ValueError('离线'), ValueError('失败'), None]
        self.m._automatic()
        self.wait()
        self.c.tray.showMessage.assert_not_called()
        self.m.show()
        self.wait()
        self.assertIn('失败', self.m.dialog.status.text())
        self.m.act()
        self.wait()
        self.assertIn('没有更新', self.m.dialog.status.text())

    def test_source_mode_can_read_notes_but_never_modifies_workspace(self):
        with patch.object(api.app_paths, 'is_frozen', return_value=False), \
                patch('update_ui.QDesktopServices.openUrl') as open_url:
            self.m.show()
            self.wait()
            self.assertIn('源码', self.m.dialog.status.text())
            self.m.act()
            self.assertEqual(open_url.call_args.args[0].toString(), self.release.page)
            self.prepare.assert_not_called()
            self.c.quit_app.assert_not_called()

    @patch('main.startup_manager.is_enabled', return_value=False)
    def test_auto_check_choice_persists_independently_of_saved_version(self, _enabled):
        with tempfile.TemporaryDirectory() as folder:
            config = ConfigManager(folder)
            config.set('System.Version', '1.0.0.0')
            dlg = ConfigurationWindow(config, None, apply_autostart=Mock())
            self.addCleanup(dlg.deleteLater)
            self.assertTrue(dlg.chk_updates.isChecked())
            dlg.chk_updates.setChecked(False)
            dlg._save_all()
            saved = ConfigManager(folder)
            self.assertFalse(saved.get('System.AutoCheckUpdates'))
            self.c.config = saved
            self.m._automatic()
            self.check.assert_not_called()
            self.m.show()
            self.wait()
            self.assertEqual(self.check.call_args.args[0], APP_VERSION)
            saved.history_store.close()
            config.history_store.close()


class UpdateQuitTests(unittest.TestCase):
    def test_busy_capture_pin_and_failed_save_prevent_update(self):
        c, job = Mock(), Mock()
        c._quit_pending = False
        c.pin_windows = []
        c._capture_in_progress.return_value = True
        LumiPinController.quit_app(c, restart=True, update=job)
        c._capture_in_progress.return_value = False
        c.pin_windows = [Mock(is_editing_mark=False)]
        LumiPinController.quit_app(c, restart=True, update=job)
        c.reference_board.flush_session.assert_not_called()
        c.pin_windows = []
        LumiPinController.quit_app(c, restart=True, update=job)
        c.reference_board.flush_session.call_args.args[1]('disk full')
        job.launch.assert_not_called()
        c.app.quit.assert_not_called()

    def test_saves_before_handoff_and_failed_helper_keeps_app(self):
        c, job = Mock(), Mock()
        c._quit_pending = False
        c.pin_windows = []
        c._capture_in_progress.return_value = False
        c.search.defer_quit_for_saves.side_effect = [True, False, False]
        c.quit_app.side_effect = lambda **options: LumiPinController.quit_app(c, **options)
        job.launch.side_effect = [OSError('missing'), None]
        c.quit_app(restart=True, update=job)
        c.reference_board.flush_session.call_args.args[0]()
        job.launch.assert_not_called()
        c.search.defer_quit_for_saves.call_args.args[0]()
        c.reference_board.flush_session.call_args.args[0]()
        c.app.quit.assert_not_called()
        c.quit_app(restart=True, update=job)
        c.reference_board.flush_session.call_args.args[0]()
        self.assertEqual(job.launch.call_count, 2)
        c.app.quit.assert_called_once()
        self.assertIsNone(c._restart_command)
