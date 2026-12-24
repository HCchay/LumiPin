"""资源管理器视频压缩。逐个编码，校验通过且确实变小后才发布 MP4。"""
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from task_control import TaskCancelled, check_cancelled
from video_gif import run_process
from video_merge import probe_video, publish_mp4, verify_mp4


@dataclass(frozen=True)
class CompressionOptions:
    crf: int = 23
    max_height: int = 0
    target_mb: int = 0
    keep_audio: bool = True
    timeout: int = 3600

    def validate(self):
        for number, low, high in ((self.crf, 0, 51), (self.target_mb, 0, 10240), (self.timeout, 1, 86400)):
            if type(number) is not int or not low <= number <= high:
                raise ValueError('请检查画质、体积上限和超时设置')
        if self.max_height not in (0, 480, 720, 1080) or type(self.keep_audio) is not bool:
            raise ValueError('分辨率或音频设置无效')


@dataclass(frozen=True)
class CompressionResult:
    source: str
    status: str
    output: str = ''
    error: str = ''
    before: int = 0
    after: int = 0

    @property
    def reduction(self):
        return f'{self.before / 1e6:.2f} → {self.after / 1e6:.2f} MB' if self.output else ''


@dataclass(frozen=True)
class CompressionBatch:
    files: tuple
    skipped: tuple

    @property
    def summary(self):
        count = {s: sum(f.status == s for f in self.files) for s in ('ok', 'failed', 'cancelled', 'skipped')}
        saved = sum(f.before - f.after for f in self.files if f.status == 'ok')
        text = f'压缩 {count["ok"]} 个 · 节省 {saved / 1e6:.2f} MB'
        for label, n in (('跳过', count['skipped'] + len(self.skipped)), ('失败', count['failed']),
                         ('取消', count['cancelled'])):
            if n:
                text += f' · {label} {n}'
        return text


def _scale(height):
    if not height:
        return 'scale=trunc(iw/2)*2:trunc(ih/2)*2'
    # 在自动旋转之后按横竖屏分别限宽高，不拉伸，不放大小视频。
    width = {480: 854, 720: 1280, 1080: 1920}[height]
    return (f"scale=w='min(iw,if(gte(iw,ih),{width},{height}))'"
            f":h='min(ih,if(gte(iw,ih),{height},{width}))'"
            ':force_original_aspect_ratio=decrease:force_divisible_by=2')


def _commands(ffmpeg, source, probe, options, dest):
    base = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'error', '-nostats', '-progress', 'pipe:1',
            '-xerror', '-i', str(source), '-map', '0:V:0', '-vf', _scale(options.max_height),
            '-c:v', 'libx264', '-preset', 'medium', '-pix_fmt', 'yuv420p', '-threads:v', '8']
    audio = options.keep_audio and probe.has_audio
    sound = ['-an']
    if audio:
        sound = ['-map', '0:a:0', '-c:a', 'copy'] if probe.audio_codec == 'aac' and not options.target_mb else [
            '-map', '0:a:0', '-c:a', 'aac', '-b:a', '128k', '-ac', '2' if probe.channels != 1 else '1']
    output = sound + ['-movflags', '+faststart', '-n', str(dest)]
    if not options.target_mb:
        return [base + ['-crf', str(options.crf)] + output]
    if probe.duration <= 0:
        raise ValueError('无法读取视频时长，请改用按画质压缩')
    # 按十进制 MB 计算，给 MP4 封装、帧表和编码波动预留空间，最终仍核对实际字节数。
    kbps = int(options.target_mb * 8000 * .96 / probe.duration) - (128 if audio else 0)
    if kbps < 64:
        raise ValueError('体积上限太小，请提高上限或取消保留声音')
    base += ['-b:v', f'{kbps}k', '-passlogfile', str(dest.parent / 'x264')]
    return [base + ['-pass', '1', '-an', '-f', 'null', '-'], base + ['-pass', '2'] + output]


def _compress(source, options, ffmpeg, cancel, report):
    path = Path(source)
    deadline = time.monotonic() + options.timeout

    def remaining():
        check_cancelled(cancel)
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('压缩超时，请调高每文件超时')
        return seconds

    original = path.stat()
    limit = options.target_mb * 1_000_000
    if limit and original.st_size <= limit and options.keep_audio and not options.max_height:
        return CompressionResult(source, 'skipped', error='原片已在体积上限内')
    report('读取视频信息', 0)
    probe = probe_video(ffmpeg, path, cancel, min(15, remaining()))
    with TemporaryDirectory(prefix='.lumipin-compress-', dir=path.parent) as work:
        dest = Path(work) / 'video.mp4'
        commands = _commands(ffmpeg, path, probe, options, dest)
        for step, cmd in enumerate(commands):
            label = '压缩中' if len(commands) == 1 else ('第一遍 · 分析' if step == 0 else '第二遍 · 压缩')

            def tick(state):
                try:
                    seconds = max(0, int(state.get('out_time_us', 0))) / 1e6
                except ValueError:
                    seconds = 0
                part = min(1, seconds / probe.duration) if probe.duration else 0
                report(f'{label} {part:.0%}' if probe.duration else f'{label} {seconds:.0f} 秒',
                       .98 * (step + part) / len(commands))

            code, _, error = run_process(cmd, cancel, remaining(), tick)
            if code:
                raise ValueError(error.strip()[-800:] or '视频编码失败，请检查 FFmpeg 是否支持 libx264')
        report('校验压缩结果', .99)
        result = verify_mp4(ffmpeg, dest, cancel, remaining())
        if result.video_codec != 'h264' or result.has_audio != (probe.has_audio and options.keep_audio):
            raise ValueError('压缩后的画面或音轨不符合预期')
        if probe.duration and options.keep_audio and abs(probe.duration - result.duration) > max(.5, 2 / probe.fps):
            raise ValueError('压缩前后时长不符，未保存输出')
        current = path.stat()
        if (current.st_size, current.st_mtime_ns) != (original.st_size, original.st_mtime_ns):
            raise ValueError('压缩过程中原片已被修改，请重试')
        size = dest.stat().st_size
        remaining()
        if limit and size > limit:
            raise ValueError('压缩结果超过体积上限，已丢弃，请提高上限或降低分辨率')
        if size >= original.st_size:
            return CompressionResult(source, 'skipped', error='原片已较小，未保存更大的副本。可改用更小体积或降低分辨率。')
        output = publish_mp4(dest, path.with_name(path.stem + '_压缩.mp4'), cancel=cancel)
        return CompressionResult(source, 'ok', output, before=original.st_size, after=size)


def compress_batch(selection, options, ffmpeg, cancel, progress=lambda event: None):
    options.validate()
    results = []
    for index, source in enumerate(selection.videos):
        if cancel.is_set():
            results.extend(CompressionResult(p, 'cancelled', error='未开始') for p in selection.videos[index:])
            break

        def report(message, fraction):
            progress(dict(index=index, status='running', message=message, fraction=fraction))

        try:
            result = _compress(source, options, ffmpeg, cancel, report)
        except TaskCancelled:
            result = CompressionResult(source, 'cancelled', error='已取消')
        except Exception as exc:
            result = CompressionResult(source, 'failed', error=str(exc) or type(exc).__name__)
        results.append(result)
        progress(dict(index=index, status=result.status, result=result))
    return CompressionBatch(tuple(results), selection.skipped)
