"""视频拼接引擎与 HUD 工作台测试：覆盖阶段智能排序、无损直拷、异构重编码、同屏对比、特殊路径及 UI 双主题缩放。"""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: F401  确保 DPI / Qt 环境初始化顺序一致
from PyQt5.QtCore import QRect, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from config_manager import ConfigManager
import ui_theme
from video_gif import resolve_ffmpeg, run_process
from video_merge import (
    ClipItem,
    MergeOptions,
    can_lossless_concat,
    merge_videos,
    parse_ffmpeg_probe,
    probe_video,
    smart_sort_paths,
    stage_label,
    suggest_output_path,
)
from video_merge_dialog import VideoMergeDialog
from window_layout import fit_dialog_to_screen

APP = QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)

SAMPLE_MOVEIN = Path(r'E:\samo\UnityPrj\Recordings\2026\1109-1113\IAPTemplateType84_movein_20261113_144335_529.mp4')
SAMPLE_LOOP = Path(r'E:\samo\UnityPrj\Recordings\2026\1109-1113\IAPTemplateType84_loop_20261113_144302_550.mp4')


def wait_for(check, timeout=15.0):
    end = time.monotonic() + timeout
    while not check() and time.monotonic() < end:
        QTest.qWait(15)
    assert check(), '等待后台拼接任务超时'


def make_test_mp4(ffmpeg: str, target: Path, width=160, height=120, fps=30, seconds=0.5,
                  color='dodgerblue', with_audio=False):
    args = [
        ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error',
        '-f', 'lavfi', '-i', f'color=c={color}:s={width}x{height}:r={fps}:d={seconds}',
    ]
    if with_audio:
        args.extend([
            '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}',
            '-c:a', 'aac', '-b:a', '96k',
        ])
    args.extend(['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-y', str(target)])
    code, _, err = run_process(args, None, 20)
    if code != 0:
        raise RuntimeError(f'测试视频生成失败: {err}')
    return str(target)


class VideoMergeBackendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = resolve_ffmpeg()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='LumiVideoMerge-')
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_smart_stage_sorting_and_neutral_preservation(self):
        loop_p = r'D:\clips\IAPTemplateType84_loop_20261113_144302_550.mp4'
        in_p = r'D:\clips\IAPTemplateType84_movein_20261113_144335_529.mp4'
        out_p = r'D:\clips\IAPTemplateType84_moveout_20261113_144400_100.mp4'
        self.assertEqual(smart_sort_paths([loop_p, in_p]), (in_p, loop_p))
        self.assertEqual(smart_sort_paths([out_p, loop_p, in_p]), (in_p, loop_p, out_p))
        self.assertEqual((stage_label(in_p), stage_label(loop_p), stage_label(out_p)), ('入场', '循环', '退场'))

        # spine / coin / main 等包含 in 的普通词不能被误判为入场，应保留原选择顺序
        neutral = [r'D:\clips\coin_effect.mp4', r'D:\clips\spine_hero.mp4', r'D:\clips\main_scene.mp4']
        self.assertEqual(smart_sort_paths(neutral), tuple(neutral))
        self.assertTrue(all(stage_label(p) == '' for p in neutral))

        # 中文阶段词识别
        zh = [r'D:\弹窗_退场.mp4', r'D:\弹窗_待机.mp4', r'D:\弹窗_入场.mp4']
        self.assertEqual(smart_sort_paths(zh), (zh[2], zh[1], zh[0]))

    def test_suggest_output_path_extracts_common_prefix(self):
        p1 = str(self.root / 'IAPTemplateType84_movein_20261113_144335_529.mp4')
        p2 = str(self.root / 'IAPTemplateType84_loop_20261113_144302_550.mp4')
        self.assertEqual(Path(suggest_output_path([p1, p2], 'concat')).name, 'IAPTemplateType84_拼接.mp4')
        self.assertEqual(Path(suggest_output_path([p1, p2], 'hstack')).name, 'IAPTemplateType84_左右对比.mp4')
        self.assertEqual(Path(suggest_output_path([p1, p2], 'vstack')).name, 'IAPTemplateType84_上下对比.mp4')

    def test_probe_parser_handles_nested_parentheses_and_audio(self):
        stderr = """
Input #0, mov,mp4,m4a, from 'sample.mp4':
  Duration: 00:00:04.83, start: 0.016667, bitrate: 31992 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709, progressive), 3840x2160 [SAR 1:1 DAR 16:9], 31985 kb/s, 60 fps, 60 tbr, 60k tbn (default)
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706d), 48000 Hz, stereo, fltp, 192 kb/s
"""
        probe = parse_ffmpeg_probe(str(self.root / 'sample.mp4'), stderr)
        self.assertEqual((probe.width, probe.height, probe.fps, probe.video_codec, probe.pix_fmt, probe.tbn),
                         (3840, 2160, 60.0, 'h264', 'yuv420p', '60k'))
        self.assertAlmostEqual(probe.duration, 4.83, places=2)
        self.assertTrue(probe.has_audio)
        self.assertEqual((probe.audio_codec, probe.sample_rate, probe.channels), ('aac', 48000, 2))
        self.assertTrue(can_lossless_concat([probe, probe]))

    def test_lossless_concat_special_quote_path_repeat_and_numbering(self):
        c1 = make_test_mp4(self.ffmpeg, self.root / "中文 & '单引号' 入场.mp4", seconds=0.4, color='red')
        c2 = make_test_mp4(self.ffmpeg, self.root / "中文 & '单引号' loop.mp4", seconds=0.5, color='blue')

        # 拒绝直接覆盖源视频自身
        with self.assertRaisesRegex(ValueError, '源视频相同'):
            merge_videos([ClipItem(c1), ClipItem(c2)], MergeOptions(output_path=c1, overwrite=True),
                         self.ffmpeg, threading.Event())

        res1 = merge_videos([ClipItem(c1, 1), ClipItem(c2, 2)], MergeOptions(), self.ffmpeg, threading.Event())
        self.assertEqual(res1.method, 'copy')
        self.assertEqual((res1.width, res1.height, res1.clip_count, res1.total_segments), (160, 120, 2, 3))
        self.assertAlmostEqual(res1.duration, 1.4, delta=0.15)
        self.assertTrue(Path(res1.output).is_file())

        # 默认不覆盖：再次输出自动编号 _1.mp4
        res2 = merge_videos([ClipItem(c1), ClipItem(c2)], MergeOptions(overwrite=False), self.ffmpeg, threading.Event())
        self.assertNotEqual(res1.output, res2.output)
        self.assertTrue(res2.output.endswith('_1.mp4'))
        self.assertFalse(list(self.root.glob('.lumipin-*')))

    def test_heterogeneous_reencode_mixed_audio_and_spatial_stacks(self):
        c1 = make_test_mp4(self.ffmpeg, self.root / 'a_small_silent.mp4', width=160, height=120, fps=24, seconds=0.4)
        c2 = make_test_mp4(self.ffmpeg, self.root / 'b_large_audio.mp4', width=240, height=160, fps=30,
                           seconds=0.5, color='green', with_audio=True)

        concat_res = merge_videos([ClipItem(c1), ClipItem(c2)], MergeOptions(mode='concat'),
                                  self.ffmpeg, threading.Event())
        self.assertEqual(concat_res.method, 'encode')
        out_probe = probe_video(self.ffmpeg, concat_res.output)
        self.assertEqual((out_probe.width, out_probe.height), (160, 120))
        self.assertTrue(out_probe.has_audio)
        self.assertAlmostEqual(out_probe.duration, 0.9, delta=0.2)

        hstack_res = merge_videos([ClipItem(c1), ClipItem(c2)], MergeOptions(mode='hstack'),
                                  self.ffmpeg, threading.Event())
        self.assertEqual(hstack_res.method, 'encode')
        hp = probe_video(self.ffmpeg, hstack_res.output)
        self.assertGreater(hp.width, 160)
        self.assertEqual(hp.height, 120)

        vstack_res = merge_videos([ClipItem(c1), ClipItem(c2)], MergeOptions(mode='vstack'),
                                  self.ffmpeg, threading.Event())
        vp = probe_video(self.ffmpeg, vstack_res.output)
        self.assertEqual(vp.width, 160)
        self.assertGreater(vp.height, 120)
        self.assertFalse(list(self.root.glob('.lumipin-*')))


class VideoMergeDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = resolve_ffmpeg()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='LumiVideoMergeUi-')
        self.root = Path(self.tmp.name)
        self.config = ConfigManager(str(self.root / 'userdata'))
        self.dialogs = []

    def tearDown(self):
        for dlg in self.dialogs:
            dlg._probe_task.close()
            dlg.job.cancel()
            if dlg.job.future:
                dlg.job.future.result(timeout=5)
            APP.processEvents()
            dlg.job.close()
            dlg.hide()
            dlg.deleteLater()
        APP.processEvents()
        self.tmp.cleanup()

    def make_dialog(self, files=()):
        dlg = VideoMergeDialog(self.config)
        dlg.setAttribute(Qt.WA_DontShowOnScreen)
        if files:
            dlg.set_files(files)
        self.dialogs.append(dlg)
        dlg.show()
        return dlg

    def test_reorder_swap_repeat_and_real_merge_to_gif_signal(self):
        loop_clip = make_test_mp4(self.ffmpeg, self.root / 'Hero_loop_01.mp4', seconds=0.4, color='orange')
        in_clip = make_test_mp4(self.ffmpeg, self.root / 'Hero_movein_02.mp4', seconds=0.3, color='purple')
        txt = self.root / 'note.txt'
        txt.write_text('skip me', encoding='utf-8')

        # 故意逆序传入 loop 在前、movein 在后，验证自动排为 movein -> loop 且过滤 txt
        dlg = self.make_dialog([loop_clip, in_clip, str(txt)])
        self.assertEqual(dlg.paths, (str(Path(in_clip).resolve()), str(Path(loop_clip).resolve())))
        self.assertEqual(len(dlg.skipped), 1)
        wait_for(lambda: not dlg._probe_task.busy)
        self.assertIn('无损直拷', dlg.hint.text())

        # 测试一键互换与恢复
        dlg.swap_btn.click()
        self.assertEqual(Path(dlg.paths[0]).name, 'Hero_loop_01.mp4')
        dlg.swap_btn.click()
        self.assertEqual(Path(dlg.paths[0]).name, 'Hero_movein_02.mp4')

        # 选中第二行（loop），把重复播放设为 2 次
        dlg.table.selectRow(1)
        dlg.repeat_spin.setValue(2)
        self.assertEqual(dlg.table.item(1, 2).text(), '2×')

        gif_targets = []
        dlg.sendToGif.connect(gif_targets.append)
        dlg.start_btn.click()
        wait_for(lambda: not dlg.job.busy)

        self.assertTrue(Path(dlg.last_output).is_file())
        self.assertEqual(Path(dlg.last_output).name, 'Hero_拼接.mp4')
        self.assertTrue(dlg.to_gif_btn.isEnabled())
        dlg.to_gif_btn.click()
        self.assertEqual(gif_targets, [(dlg.last_output,)])

    @unittest.skipUnless(SAMPLE_MOVEIN.is_file() and SAMPLE_LOOP.is_file(), '本机样片不存在时跳过实片验证')
    def test_user_sample_videos_lossless_merge_into_isolated_dir(self):
        # 严格将输出指向临时目录，不写入 E:\samo\UnityPrj 主工程目录
        out_file = self.root / 'IAPTemplateType84_拼接.mp4'
        dlg = self.make_dialog([str(SAMPLE_LOOP), str(SAMPLE_MOVEIN)])
        self.assertEqual(dlg.paths, (str(SAMPLE_MOVEIN.resolve()), str(SAMPLE_LOOP.resolve())))
        dlg.output_edit.setText(str(out_file))
        dlg.start_btn.click()
        wait_for(lambda: not dlg.job.busy)
        self.assertEqual(dlg.job.error, '')
        self.assertEqual(dlg.job.result.method, 'copy')
        self.assertEqual((dlg.job.result.width, dlg.job.result.height), (3840, 2160))
        self.assertAlmostEqual(dlg.job.result.duration, 5.65, delta=0.1)
        self.assertTrue(out_file.is_file())

    def test_scaling_and_dual_theme_hud_bounds(self):
        scale, theme = ui_theme._scale_cache, ui_theme.get_theme_mode()
        self.addCleanup(setattr, ui_theme, '_scale_cache', scale)
        self.addCleanup(ui_theme.set_theme_mode, theme)
        c1 = make_test_mp4(self.ffmpeg, self.root / 's1.mp4', seconds=0.2)
        c2 = make_test_mp4(self.ffmpeg, self.root / 's2.mp4', seconds=0.2)
        for factor in (1, 1.5, 2):
            ui_theme._scale_cache = factor
            for mode in ('light', 'dark'):
                ui_theme.set_theme_mode(mode)
                dlg = self.make_dialog([c1, c2])
                safe = QRect(0, 0, 1000, 720)
                fit_dialog_to_screen(dlg, dlg.size(), safe)
                QTest.qWait(80)
                self.assertTrue(bool(dlg.windowFlags() & Qt.FramelessWindowHint))
                self.assertTrue(safe.contains(dlg.geometry()))
                for btn in (dlg.start_btn, dlg.cancel_btn, dlg.open_btn, dlg.to_gif_btn, dlg.hud_close_btn):
                    self.assertTrue(dlg.rect().contains(QRect(btn.mapTo(dlg, btn.rect().topLeft()), btn.size())))
                self.assertFalse(dlg.grab().isNull())
                dlg.hide()


if __name__ == '__main__':
    unittest.main(verbosity=2)
