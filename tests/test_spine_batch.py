"""「烘焙 / 精简」混合队列调度测试：只替换两个执行器，不运行真实精简或烘焙。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import threading
import unittest
from unittest.mock import Mock, patch
import spine_keyopt
from spine_bake import BakeBatchResult, BakeFileResult, BakeOptions
from spine_keyopt import KeyoptBatchResult, KeyoptFileResult, SpineBatchResult, run_spine_batch

DATA_DIRECTORY = Path('C:/LumiPin-data')


def keyopt_items(paths, status='success'):
    return tuple(KeyoptFileResult(path, status, keys_before=8, keys_after=3) for path in paths)


def bake_items(paths, status='success'):
    return tuple(BakeFileResult(path, status) for path in paths)


class SpineBatchTests(unittest.TestCase):
    def run_batch(self, paths, keyopt, bake, options=None, cancel=None, progress=None):
        """keyopt 替换模块级 run_keyopt_batch（运行时查找）；bake 作为 bake_runner 传入。"""
        options = BakeOptions(quality='compact', output_directory='D:/输出') if options is None else options
        cancel = threading.Event() if cancel is None else cancel
        with patch.object(spine_keyopt, 'run_keyopt_batch', keyopt):
            return run_spine_batch(paths, options, DATA_DIRECTORY, cancel, progress, bake)

    def test_mixed_rows_keep_queue_order_and_keyopt_runs_first(self):
        paths = ('a.skel', 'B.SPINE', 'c.json', 'd.spine', 'e.skel.bytes')
        options = BakeOptions(quality='compact', output_directory='D:/输出')
        cancel = threading.Event()
        calls = []

        def keyopt(files, quality, output_directory, stop, progress):
            calls.append(('keyopt', files, quality, output_directory, stop))
            return KeyoptBatchResult(keyopt_items(files))

        def bake(files, settings, directory, stop, progress):
            calls.append(('bake', files, settings, directory, stop))
            return BakeBatchResult(bake_items(files), 'request.json')

        result = self.run_batch(paths, keyopt, bake, options, cancel)
        self.assertEqual([call[0] for call in calls], ['keyopt', 'bake'])
        self.assertEqual(calls[0][1:4], (('a.skel', 'c.json', 'e.skel.bytes'), 'compact', 'D:/输出'))
        self.assertIs(calls[0][4], cancel)
        self.assertEqual(calls[1][1], ('B.SPINE', 'd.spine'))
        self.assertIs(calls[1][2], options)
        self.assertIs(calls[1][3], DATA_DIRECTORY)
        self.assertIs(calls[1][4], cancel)
        self.assertIsInstance(result, SpineBatchResult)
        self.assertEqual([item.source for item in result.items], list(paths))
        self.assertEqual([type(item) for item in result.items],
                         [KeyoptFileResult, BakeFileResult, KeyoptFileResult, BakeFileResult, KeyoptFileResult])
        self.assertEqual((result.request, result.error, result.cleanup_pending), ('request.json', '', False))
        self.assertEqual((result.success, result.failed, result.cancelled, result.skipped), (5, 0, 0, 0))

    def test_progress_index_is_mapped_back_to_rows(self):
        paths = ('a.spine', 'b.skel', 'c.spine', 'd.json')
        sent, received = [], []

        def emit(progress, event):
            sent.append((event, dict(event)))
            progress(event)

        def keyopt(files, quality, output_directory, stop, progress):
            items = keyopt_items(files)
            emit(progress, dict(index=0, message='精简关键帧', fraction=.5))
            emit(progress, dict(index=1, message='完成', fraction=1, status='success', result=items[1]))
            emit(progress, dict(message='没有序号'))
            emit(progress, dict(index=5, message='序号越界'))
            emit(progress, dict(index=-1, message='负数序号'))
            emit(progress, dict(index='0', message='字符串序号'))
            return KeyoptBatchResult(items)

        def bake(files, settings, directory, stop, progress):
            emit(progress, dict(index=1, message='物理采样', elapsed=3))
            emit(progress, dict(index=0, message='完成', status='success', result=None))
            return BakeBatchResult(bake_items(files), 'request.json')

        self.run_batch(paths, keyopt, bake, progress=received.append)
        self.assertEqual([event.get('index', '无') for event in received], [1, 3, '无', '无', '无', '无', 2, 0])
        self.assertEqual([event['message'] for event in received],
                         ['精简关键帧', '完成', '没有序号', '序号越界', '负数序号', '字符串序号', '物理采样', '完成'])
        # 转发的是副本：执行器手里的原事件保持不变，其余字段原样保留。
        for original, snapshot in sent:
            self.assertEqual(original, snapshot)
        self.assertEqual(received[1]['status'], 'success')
        self.assertIs(received[1]['result'], sent[1][0]['result'])
        self.assertEqual(received[6]['elapsed'], 3)

    def test_progress_none_is_ignored(self):
        def keyopt(files, quality, output_directory, stop, progress):
            progress(dict(index=0, message='精简关键帧'))
            return KeyoptBatchResult(keyopt_items(files))

        def bake(files, settings, directory, stop, progress):
            progress(dict(index=0, message='物理采样'))
            return BakeBatchResult(bake_items(files), 'request.json')

        result = self.run_batch(('a.skel', 'b.spine'), keyopt, bake, progress=None)
        self.assertEqual(result.success, 2)

    def test_bake_runner_exception_marks_spine_rows_failed(self):
        paths = ('a.skel', 'b.spine', 'c.spine')

        def bake(files, settings, directory, stop, progress):
            raise RuntimeError('找不到烘焙引擎')

        keyopt = Mock(side_effect=lambda files, *args: KeyoptBatchResult(keyopt_items(files)))
        result = self.run_batch(paths, keyopt, bake)
        self.assertEqual([(type(item), item.status) for item in result.items],
                         [(KeyoptFileResult, 'success'), (BakeFileResult, 'failed'), (BakeFileResult, 'failed')])
        self.assertEqual([item.error for item in result.items[1:]], ['找不到烘焙引擎']*2)
        self.assertEqual((result.request, result.error, result.cleanup_pending), ('', '找不到烘焙引擎', False))
        self.assertEqual((result.success, result.failed), (1, 2))

    def test_keyopt_exception_marks_data_rows_failed_and_bake_continues(self):
        paths = ('a.skel', 'b.spine', 'c.json')
        for error, message in ((RuntimeError('无法读取骨架'), '无法读取骨架'), (ValueError(), 'ValueError')):
            with self.subTest(message=message):
                bake = Mock(side_effect=lambda files, *args: BakeBatchResult(bake_items(files), 'request.json'))
                result = self.run_batch(paths, Mock(side_effect=error), bake)
                bake.assert_called_once()
                self.assertEqual([(type(item), item.status, item.error) for item in result.items],
                                 [(KeyoptFileResult, 'failed', message), (BakeFileResult, 'success', ''),
                                  (KeyoptFileResult, 'failed', message)])
                self.assertEqual((result.error, result.request), (message, 'request.json'))

    def test_missing_items_follow_cancel_state(self):
        paths = ('a.skel', 'b.spine', 'c.json')

        def keyopt(files, quality, output_directory, stop, progress):
            return KeyoptBatchResult(keyopt_items(files[:1]))

        def bake(files, settings, directory, stop, progress):
            return BakeBatchResult((), 'request.json')

        stopped = threading.Event()
        stopped.set()
        for cancel, status, error in ((stopped, 'cancelled', '未开始'), (threading.Event(), 'failed', '没有返回结果')):
            with self.subTest(status=status):
                result = self.run_batch(paths, keyopt, bake, cancel=cancel)
                self.assertEqual([(type(item), item.status, item.error) for item in result.items],
                                 [(KeyoptFileResult, 'success', ''), (BakeFileResult, status, error),
                                  (KeyoptFileResult, status, error)])
        with patch.object(spine_keyopt, 'run_keyopt_batch', keyopt):
            result = run_spine_batch(paths, BakeOptions(), DATA_DIRECTORY, None, None, bake)
        self.assertEqual([item.status for item in result.items], ['success', 'failed', 'failed'])

    def test_single_kind_queue_skips_other_runner(self):
        keyopt = Mock(side_effect=lambda files, *args: KeyoptBatchResult(keyopt_items(files)))
        bake = Mock(side_effect=lambda files, *args: BakeBatchResult(bake_items(files), 'request.json'))
        result = self.run_batch(('a.skel', 'b.json'), keyopt, bake)
        bake.assert_not_called()
        self.assertEqual((result.success, result.request, result.cleanup_pending), (2, '', False))
        keyopt.reset_mock()
        result = self.run_batch(('a.spine',), keyopt, bake)
        keyopt.assert_not_called()
        bake.assert_called_once()
        self.assertEqual((result.success, result.request), (1, 'request.json'))
        result = self.run_batch((), keyopt, bake)
        self.assertEqual((result.items, result.error), ((), ''))

    def test_batch_errors_and_bake_metadata_pass_through(self):
        def keyopt(files, quality, output_directory, stop, progress):
            return KeyoptBatchResult(keyopt_items(files), '精简批次提示')

        def bake(files, settings, directory, stop, progress):
            return BakeBatchResult(bake_items(files), 'record.json', '控制器终态未确认', True)

        result = self.run_batch(('a.skel', 'b.spine'), keyopt, bake)
        self.assertEqual(result.error, '精简批次提示\n控制器终态未确认')
        self.assertEqual((result.request, result.cleanup_pending), ('record.json', True))

    def test_counts_cover_ok_success_failed_and_cancelled(self):
        def keyopt(files, quality, output_directory, stop, progress):
            return KeyoptBatchResult((KeyoptFileResult(files[0], 'ok'), KeyoptFileResult(files[1], 'success')))

        def bake(files, settings, directory, stop, progress):
            return BakeBatchResult((BakeFileResult(files[0], 'success'), BakeFileResult(files[1], 'failed'),
                                    BakeFileResult(files[2], 'cancelled')), 'request.json')

        result = self.run_batch(('a.skel', 'b.json', 'c.spine', 'd.spine', 'e.spine'), keyopt, bake)
        self.assertEqual((result.success, result.failed, result.cancelled, result.skipped), (3, 1, 1, 0))

    def test_options_without_attributes_use_defaults(self):
        keyopt = Mock(side_effect=lambda files, *args: KeyoptBatchResult(keyopt_items(files)))
        options = object()
        bake = Mock(side_effect=lambda files, *args: BakeBatchResult(bake_items(files), 'request.json'))
        self.run_batch(('a.skel', 'b.spine'), keyopt, bake, options=options)
        self.assertEqual(keyopt.call_args.args[1:3], ('balanced', ''))
        self.assertIs(bake.call_args.args[1], options)


if __name__ == '__main__':
    unittest.main()
