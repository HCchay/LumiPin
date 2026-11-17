"""视频拼接引擎：支持前后首尾无缝拼接（智能无损直拷 / 高清重编码自动回退）与左右/上下同屏对比。"""
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time

from task_control import TaskCancelled, check_cancelled
from video_gif import VIDEO_EXTENSIONS, resolve_ffmpeg, run_process, select_videos

MERGE_MODES = (
    ('concat', '前后首尾拼接'),
    ('hstack', '左右同屏对比'),
    ('vstack', '上下同屏对比'),
)

MODE_SUFFIX = {
    'concat': '拼接',
    'hstack': '左右对比',
    'vstack': '上下对比',
}

_INTRO_COMPOUNDS = ('movein', 'fadein', 'zoomin', 'slidein', 'popin', 'intro', 'enter', 'appear',
                    '入场', '进场', '出现', '展开', '开启')
_OUTRO_COMPOUNDS = ('moveout', 'fadeout', 'zoomout', 'slideout', 'popout', 'outro', 'exit', 'disappear',
                    '退场', '出场', '消失', '收起', '关闭')
_LOOP_COMPOUNDS = ('loop', 'idle', 'standby', 'stay', 'breath', '循环', '待机', '常驻')
_INTRO_TOKENS = frozenset(('in', 'open', 'start', 'show'))
_OUTRO_TOKENS = frozenset(('out', 'close', 'end', 'hide'))
_STRIP_NAME_TOKENS = frozenset((
    'movein', 'moveout', 'fadein', 'fadeout', 'zoomin', 'zoomout', 'slidein', 'slideout',
    'popin', 'popout', 'intro', 'outro', 'enter', 'exit', 'appear', 'disappear',
    'loop', 'idle', 'standby', 'stay', 'breath', 'in', 'out', 'open', 'close', 'start', 'end',
    '入场', '进场', '出现', '展开', '开启', '循环', '待机', '常驻', '退场', '出场', '消失', '收起', '关闭',
))


@dataclass(frozen=True)
class ClipItem:
    path: str
    repeat: int = 1


@dataclass(frozen=True)
class VideoProbe:
    path: str
    width: int
    height: int
    fps: float
    duration: float
    video_codec: str
    pix_fmt: str
    tbn: str = ''
    has_audio: bool = False
    audio_codec: str = ''
    sample_rate: int = 0
    channels: int = 0

    @property
    def summary(self) -> str:
        fps_str = f'{self.fps:.2f}'.rstrip('0').rstrip('.')
        dur_str = f'{self.duration:.2f}s' if self.duration > 0 else '未知时长'
        return f'{dur_str} · {self.width}×{self.height} · {fps_str}fps'


@dataclass(frozen=True)
class MergeOptions:
    mode: str = 'concat'
    lossless_auto: bool = True
    output_path: str = ''
    overwrite: bool = False
    timeout: int = 1800

    def validate(self):
        if self.mode not in MODE_SUFFIX:
            raise ValueError('不支持的拼接模式')
        if not isinstance(self.lossless_auto, bool) or not isinstance(self.overwrite, bool):
            raise ValueError('布尔选项格式错误')
        if not isinstance(self.timeout, int) or isinstance(self.timeout, bool) or not 1 <= self.timeout <= 86400:
            raise ValueError('超时范围须在 1–86400 秒之间')


@dataclass(frozen=True)
class MergeResult:
    output: str
    method: str  # 'copy' | 'encode'
    duration: float
    width: int
    height: int
    clip_count: int
    total_segments: int

    @property
    def summary(self) -> str:
        label = '无损直拷' if self.method == 'copy' else '高清重编码'
        return f'已输出 {Path(self.output).name}（{self.width}×{self.height} · {self.duration:.2f}s · {label}）'


def stage_rank(path) -> int:
    """识别常见动画阶段词：0=入场(movein)，1=循环/待机(loop/idle)，2=普通片段，3=退场(moveout)。"""
    stem = Path(path).stem
    lower = stem.lower()
    raw_tokens = [tok.lower() for tok in re.split(r'[^A-Za-z0-9\u4e00-\u9fff]+', stem) if tok]
    camel_tokens = [tok.lower() for tok in re.findall(r'[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|[\u4e00-\u9fff]+', stem)]
    token_set = set(raw_tokens) | set(camel_tokens)
    joined_tokens = set(raw_tokens)

    # 先检查复合词（防止 moveout / fadein 等被拆散误判，也避免匹配到 spine / coin / main 等普通单词内部）
    for word in _OUTRO_COMPOUNDS:
        if word in joined_tokens or (not word.isascii() and word in lower) or any(t == word for t in raw_tokens):
            return 3
        if word.isascii() and re.search(rf'(?:^|[_\-\s0-9]){re.escape(word)}(?:$|[_\-\s0-9])', lower):
            return 3
    for word in _INTRO_COMPOUNDS:
        if word in joined_tokens or (not word.isascii() and word in lower) or any(t == word for t in raw_tokens):
            return 0
        if word.isascii() and re.search(rf'(?:^|[_\-\s0-9]){re.escape(word)}(?:$|[_\-\s0-9])', lower):
            return 0
    for word in _LOOP_COMPOUNDS:
        if word in token_set or (not word.isascii() and word in lower):
            return 1
        if word.isascii() and re.search(rf'(?:^|[_\-\s0-9]){re.escape(word)}(?:$|[_\-\s0-9])', lower):
            return 1
    if any(tok in _OUTRO_TOKENS for tok in raw_tokens):
        return 3
    if any(tok in _INTRO_TOKENS for tok in raw_tokens):
        return 0
    return 2


def stage_label(path) -> str:
    return {0: '入场', 1: '循环', 2: '', 3: '退场'}.get(stage_rank(path), '')


def smart_sort_paths(paths) -> tuple[str, ...]:
    """按动画阶段（movein → loop/idle → 普通 → moveout）稳定排序；无关键词时保留原顺序。"""
    items = list(paths)
    indexed = sorted(enumerate(items), key=lambda pair: (stage_rank(pair[1]), pair[0]))
    return tuple(path for _, path in indexed)


def _clean_stem_tokens(stem: str) -> list[str]:
    parts = [p for p in re.split(r'[_\-\s]+', stem) if p]
    cleaned = []
    for part in parts:
        low = part.lower()
        if low in _STRIP_NAME_TOKENS:
            continue
        if re.fullmatch(r'\d{3,}', part) or re.fullmatch(r'v\d+', low):
            continue
        cleaned.append(part)
    return cleaned


def suggest_output_path(paths, mode: str = 'concat') -> str:
    """根据当前片段列表生成默认输出路径（位于首段视频同目录）。"""
    if not paths:
        return ''
    first = Path(paths[0]).resolve()
    token_lists = [_clean_stem_tokens(Path(p).stem) for p in paths]
    common = []
    if token_lists and all(token_lists):
        for group in zip(*token_lists):
            if len({g.lower() for g in group}) == 1:
                common.append(group[0])
            else:
                break
    if common:
        base = '_'.join(common)
    elif token_lists[0]:
        base = '_'.join(token_lists[0])
    else:
        base = first.stem
    suffix = MODE_SUFFIX.get(mode, '拼接')
    return str(first.parent / f'{base}_{suffix}.mp4')


def _split_stream_fields(desc: str) -> list[str]:
    fields, buf, depth_paren, depth_brack = [], [], 0, 0
    for ch in desc:
        if ch == '(':
            depth_paren += 1
        elif ch == ')' and depth_paren > 0:
            depth_paren -= 1
        elif ch == '[':
            depth_brack += 1
        elif ch == ']' and depth_brack > 0:
            depth_brack -= 1
        if ch == ',' and depth_paren == 0 and depth_brack == 0:
            fields.append(''.join(buf).strip())
            buf.clear()
        else:
            buf.append(ch)
    if buf:
        fields.append(''.join(buf).strip())
    return fields


def parse_ffmpeg_probe(path: str, stderr_text: str) -> VideoProbe:
    """解析 `ffmpeg -hide_banner -i` 的 stderr 输出，不依赖 ffprobe.exe。"""
    duration = 0.0
    m_dur = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', stderr_text)
    if m_dur:
        duration = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))

    video_codec = pix_fmt = tbn = ''
    width = height = 0
    fps = 0.0
    for line in stderr_text.splitlines():
        m_vid = re.search(r'Stream\s+#\d+:\d+.*?Video:\s*(.+)$', line)
        if m_vid:
            fields = _split_stream_fields(m_vid.group(1))
            if fields:
                m_c = re.match(r'([A-Za-z0-9_]+)', fields[0])
                video_codec = m_c.group(1).lower() if m_c else ''
            if len(fields) >= 2:
                m_pf = re.match(r'([A-Za-z0-9_]+)', fields[1])
                pix_fmt = m_pf.group(1).lower() if m_pf else ''
            for field in fields[1:]:
                if not width:
                    m_wh = re.search(r'(?<![0-9A-Za-z_])(\d{2,5})x(\d{2,5})(?![0-9A-Za-z_])', field)
                    if m_wh:
                        width, height = int(m_wh.group(1)), int(m_wh.group(2))
                if not fps:
                    m_fps = re.search(r'([\d.]+)\s*fps\b', field)
                    if m_fps:
                        fps = float(m_fps.group(1))
                if not tbn:
                    m_tbn = re.search(r'([\d.]+[kmgtKMGT]?)\s*tbn\b', field)
                    if m_tbn:
                        tbn = m_tbn.group(1).lower()
            if not fps:
                for field in fields[1:]:
                    m_tbr = re.search(r'([\d.]+)\s*tbr\b', field)
                    if m_tbr:
                        fps = float(m_tbr.group(1))
                        break
            break

    if not video_codec or width <= 0 or height <= 0:
        raise ValueError(f'未能识别有效视频画面流：{Path(path).name}')
    if fps <= 0 or not math.isfinite(fps):
        fps = 30.0

    has_audio = False
    audio_codec = ''
    sample_rate = channels = 0
    for line in stderr_text.splitlines():
        m_aud = re.search(r'Stream\s+#\d+:\d+.*?Audio:\s*(.+)$', line)
        if m_aud:
            has_audio = True
            afields = _split_stream_fields(m_aud.group(1))
            if afields:
                m_ac = re.match(r'([A-Za-z0-9_]+)', afields[0])
                audio_codec = m_ac.group(1).lower() if m_ac else ''
            for field in afields[1:]:
                m_hz = re.search(r'(\d+)\s*Hz\b', field, re.I)
                if m_hz:
                    sample_rate = int(m_hz.group(1))
                low = field.lower()
                if low == 'mono':
                    channels = 1
                elif low == 'stereo':
                    channels = 2
                elif '5.1' in low:
                    channels = 6
                else:
                    m_ch = re.search(r'(\d+)\s*channels?\b', low)
                    if m_ch:
                        channels = int(m_ch.group(1))
            if channels <= 0:
                channels = 2
            break

    return VideoProbe(
        path=str(Path(path).resolve()),
        width=width,
        height=height,
        fps=fps,
        duration=max(0.0, duration),
        video_codec=video_codec,
        pix_fmt=pix_fmt,
        tbn=tbn,
        has_audio=has_audio,
        audio_codec=audio_codec,
        sample_rate=sample_rate,
        channels=channels,
    )


def probe_video(ffmpeg: str, path, cancel=None, timeout: float = 15.0) -> VideoProbe:
    """运行 `ffmpeg -i` 并从头完整保留前 64KiB stderr，避免小块管道写入把开头的 Stream 行挤掉。"""
    source = Path(path)
    if not source.is_file():
        raise ValueError(f'找不到视频文件：{source}')
    check_cancelled(cancel)
    started = time.monotonic()
    limit = max(1.0, float(timeout))
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    kwargs = {}
    if os.name == 'nt':
        flags |= 0x4  # CREATE_SUSPENDED
    else:
        kwargs['start_new_session'] = True
    proc = subprocess.Popen(
        [str(ffmpeg), '-hide_banner', '-nostdin', '-i', str(source)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        shell=False, creationflags=flags, **kwargs,
    )
    job = None
    try:
        if os.name == 'nt':
            from spine_export import _WindowsJob
            job = _WindowsJob(proc)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        proc.stderr.close()
        raise

    chunks: list[bytes] = []
    collected = 0

    def drain_err():
        nonlocal collected
        try:
            while True:
                data = proc.stderr.read(4096)
                if not data:
                    break
                if collected < 65536:
                    take = data[: 65536 - collected]
                    chunks.append(take)
                    collected += len(take)
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=drain_err, daemon=True)
    try:
        reader.start()
        while proc.poll() is None:
            check_cancelled(cancel)
            if time.monotonic() - started >= limit:
                raise TimeoutError('读取视频信息超时')
            if cancel is not None:
                cancel.wait(0.05)
            else:
                time.sleep(0.05)
        check_cancelled(cancel)
    finally:
        if job:
            job.close()
        elif os.name != 'nt':
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        if reader.ident:
            reader.join(timeout=5)
        proc.stderr.close()

    err = b''.join(chunks).decode('utf-8', errors='replace')
    return parse_ffmpeg_probe(str(source), err)


def can_lossless_concat(probes: list[VideoProbe]) -> bool:
    """判断多段视频是否满足 MP4 容器 `-c copy` 直接无缝流拷贝条件。"""
    if len(probes) < 2:
        return False
    first = probes[0]
    if first.video_codec not in ('h264', 'hevc', 'mpeg4'):
        return False
    if first.has_audio and first.audio_codec not in ('aac', 'mp3', 'alac'):
        return False
    for item in probes[1:]:
        if (item.video_codec != first.video_codec
                or item.pix_fmt != first.pix_fmt
                or item.width != first.width
                or item.height != first.height
                or item.tbn != first.tbn
                or abs(item.fps - first.fps) > 0.05
                or item.has_audio != first.has_audio):
            return False
        if first.has_audio and (item.audio_codec != first.audio_codec
                                or item.sample_rate != first.sample_rate
                                or item.channels != first.channels):
            return False
    return True


def _concat_escape(path_str: str) -> str:
    """FFmpeg concat demuxer 路径转义：单引号包裹，内部单引号转义为 `'\\''`。"""
    posix = Path(path_str).resolve().as_posix()
    return "file '" + posix.replace("'", r"'\''") + "'"


def _even(value: float, minimum: int = 2) -> int:
    return max(minimum, (int(round(value)) // 2) * 2)


def build_reencode_command(ffmpeg: str, clips: list[ClipItem], probes: list[VideoProbe],
                           mode: str, destination: Path) -> list[str]:
    common = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'warning', '-nostats', '-progress', 'pipe:1']
    base_fps = max(1.0, min(120.0, probes[0].fps or 30.0))
    fps_text = f'{base_fps:.3f}'.rstrip('0').rstrip('.')

    if mode == 'concat':
        segments = [(clip.path, probe) for clip, probe in zip(clips, probes) for _ in range(clip.repeat)]
        target_w = _even(probes[0].width)
        target_h = _even(probes[0].height)
        if target_w > 3840 or target_h > 2160:
            ratio = min(3840.0 / target_w, 2160.0 / target_h)
            target_w, target_h = _even(target_w * ratio), _even(target_h * ratio)
        inputs = []
        v_filters = []
        a_filters = []
        any_audio = any(p.has_audio for _, p in segments)
        for idx, (seg_path, probe) in enumerate(segments):
            inputs.extend(['-i', str(seg_path)])
            v_filters.append(
                f'[{idx}:v:0]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:flags=lanczos,'
                f'pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={fps_text},format=yuv420p[v{idx}]'
            )
            if any_audio:
                if probe.has_audio:
                    a_filters.append(
                        f'[{idx}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]'
                    )
                else:
                    dur = max(0.05, probe.duration or 1.0)
                    a_filters.append(f'anullsrc=channel_layout=stereo:sample_rate=48000:d={dur:.4f}[a{idx}]')
        n = len(segments)
        if any_audio:
            pairs = ''.join(f'[v{i}][a{i}]' for i in range(n))
            filter_complex = ';'.join([*v_filters, *a_filters, f'{pairs}concat=n={n}:v=1:a=1[vout][aout]'])
            audio_args = ['-map', '[aout]', '-c:a', 'aac', '-b:a', '192k']
        else:
            v_inputs = ''.join(f'[v{i}]' for i in range(n))
            filter_complex = ';'.join([*v_filters, f'{v_inputs}concat=n={n}:v=1:a=0[vout]'])
            audio_args = ['-an']
    else:
        n = len(clips)
        inputs = []
        for clip in clips:
            if clip.repeat > 1:
                inputs.extend(['-stream_loop', str(clip.repeat - 1)])
            inputs.extend(['-i', str(clip.path)])
        v_filters = []
        if mode == 'hstack':
            cell_h = _even(min(probes[0].height, 2160))
            widths = [_even(p.width * cell_h / max(1, p.height)) for p in probes]
            total_w = sum(widths)
            for idx, w_i in enumerate(widths):
                v_filters.append(
                    f'[{idx}:v:0]scale={w_i}:{cell_h}:flags=lanczos,setsar=1,fps={fps_text},format=yuv420p[v{idx}]'
                )
            stack_in = ''.join(f'[v{i}]' for i in range(n))
            if total_w > 3840:
                scaled_h = _even(cell_h * 3840.0 / total_w)
                v_filters.append(f'{stack_in}hstack=inputs={n}:shortest=0,scale=3840:{scaled_h}:flags=lanczos[vout]')
            else:
                v_filters.append(f'{stack_in}hstack=inputs={n}:shortest=0[vout]')
        else:
            cell_w = _even(min(probes[0].width, 3840))
            heights = [_even(p.height * cell_w / max(1, p.width)) for p in probes]
            total_h = sum(heights)
            for idx, h_i in enumerate(heights):
                v_filters.append(
                    f'[{idx}:v:0]scale={cell_w}:{h_i}:flags=lanczos,setsar=1,fps={fps_text},format=yuv420p[v{idx}]'
                )
            stack_in = ''.join(f'[v{i}]' for i in range(n))
            if total_h > 2160:
                scaled_w = _even(cell_w * 2160.0 / total_h)
                v_filters.append(f'{stack_in}vstack=inputs={n}:shortest=0,scale={scaled_w}:2160:flags=lanczos[vout]')
            else:
                v_filters.append(f'{stack_in}vstack=inputs={n}:shortest=0[vout]')

        audio_indices = [i for i, p in enumerate(probes) if p.has_audio]
        if len(audio_indices) == 1:
            idx = audio_indices[0]
            v_filters.append(f'[{idx}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[aout]')
            audio_args = ['-map', '[aout]', '-c:a', 'aac', '-b:a', '192k']
        elif len(audio_indices) > 1:
            a_in = ''.join(f'[{i}:a:0]' for i in audio_indices)
            v_filters.append(f'{a_in}amix=inputs={len(audio_indices)}:duration=longest:dropout_transition=0[aout]')
            audio_args = ['-map', '[aout]', '-c:a', 'aac', '-b:a', '192k']
        else:
            audio_args = ['-an']
        filter_complex = ';'.join(v_filters)

    return [
        *common,
        *inputs,
        '-filter_complex', filter_complex,
        '-map', '[vout]',
        *audio_args,
        '-c:v', 'libx264',
        '-crf', '18',
        '-preset', 'medium',
        '-pix_fmt', 'yuv420p',
        '-movflags', '+faststart',
        '-y', str(destination),
    ]


def verify_mp4(ffmpeg: str, path: Path, cancel, timeout: float = 15.0) -> VideoProbe:
    if not path.is_file() or path.stat().st_size < 64:
        raise ValueError('输出视频为空或未生成完成')
    with open(path, 'rb') as f:
        head = f.read(16)
    if b'ftyp' not in head:
        raise ValueError('输出文件不是有效的 MP4 容器')
    probe = probe_video(ffmpeg, path, cancel, min(15.0, max(1.0, timeout)))
    if probe.width < 2 or probe.height < 2:
        raise ValueError('输出视频画面尺寸异常')
    return probe


def publish_mp4(temporary: Path, target: Path, overwrite: bool = False, cancel=None) -> str:
    if target.suffix.lower() != '.mp4':
        target = target.with_suffix('.mp4')
    number = 0
    while True:
        check_cancelled(cancel)
        candidate = target if not number else target.with_name(f'{target.stem}_{number}.mp4')
        try:
            if overwrite:
                os.replace(temporary, candidate)
            elif os.name == 'nt':
                os.rename(temporary, candidate)
            else:
                os.link(temporary, candidate)
                temporary.unlink()
            return str(candidate)
        except FileExistsError:
            if overwrite:
                raise
            number += 1


def merge_videos(clips, options: MergeOptions, ffmpeg: str, cancel, progress=lambda event: None) -> MergeResult:
    options.validate()
    normalized = []
    for item in clips:
        clip = item if isinstance(item, ClipItem) else ClipItem(str(item))
        if not isinstance(clip.repeat, int) or isinstance(clip.repeat, bool) or not 1 <= clip.repeat <= 20:
            raise ValueError('单段重复次数须在 1–20 次之间')
        source = Path(clip.path).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f'源视频不存在：{source}')
        normalized.append(ClipItem(str(source), clip.repeat))

    if len(normalized) < 2:
        raise ValueError('请至少添加 2 段视频后再开始拼接')
    total_segments = sum(c.repeat for c in normalized)
    if total_segments > 100:
        raise ValueError('展开重复后的总片段数不能超过 100 段')

    raw_out = options.output_path.strip().strip('"')
    if raw_out:
        out_candidate = Path(os.path.expandvars(raw_out)).expanduser()
        if out_candidate.exists() and out_candidate.is_dir():
            default_name = Path(suggest_output_path([c.path for c in normalized], options.mode)).name
            target = (out_candidate / default_name).resolve()
        else:
            if out_candidate.suffix.lower() != '.mp4':
                out_candidate = out_candidate.with_suffix('.mp4')
            target = out_candidate.resolve()
    else:
        target = Path(suggest_output_path([c.path for c in normalized], options.mode)).resolve()

    source_keys = {os.path.normcase(c.path) for c in normalized}
    if os.path.normcase(str(target)) in source_keys:
        raise ValueError('输出路径不能与源视频相同，请修改保存文件名')

    target.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    progress({'stage': 'probe', 'fraction': 0.02, 'message': '正在读取视频规格…'})
    probe_cache: dict[str, VideoProbe] = {}
    probes: list[VideoProbe] = []
    for clip in normalized:
        check_cancelled(cancel)
        key = os.path.normcase(clip.path)
        if key not in probe_cache:
            remaining = options.timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError('拼接超时，已终止任务')
            probe_cache[key] = probe_video(ffmpeg, clip.path, cancel, min(15.0, remaining))
        probes.append(probe_cache[key])

    if options.mode == 'concat':
        expected_duration = sum(p.duration * c.repeat for c, p in zip(normalized, probes))
    else:
        expected_duration = max(p.duration * c.repeat for c, p in zip(normalized, probes))

    fd, tmp_name = tempfile.mkstemp(prefix='.lumipin-merge-', suffix='.mp4', dir=target.parent)
    os.close(fd)
    temporary = Path(tmp_name)
    concat_list: Path | None = None

    def emit_encode_progress(state: dict, label: str):
        try:
            seconds = max(0.0, int(state.get('out_time_us', 0)) / 1_000_000.0)
        except ValueError:
            seconds = 0.0
        frac = min(0.98, 0.08 + 0.90 * (seconds / expected_duration)) if expected_duration > 0 else None
        progress({
            'stage': 'merge',
            'seconds': seconds,
            'fraction': frac,
            'message': f'{label}（已处理 {seconds:.1f}s）' if seconds > 0 else label,
            'elapsed': time.monotonic() - started,
        })

    try:
        method = 'encode'
        out_probe: VideoProbe | None = None

        if options.mode == 'concat' and options.lossless_auto and can_lossless_concat(probes):
            fd_lst, lst_name = tempfile.mkstemp(prefix='.lumipin-concat-', suffix='.txt', dir=target.parent)
            os.close(fd_lst)
            concat_list = Path(lst_name)
            lines = [_concat_escape(clip.path) for clip in normalized for _ in range(clip.repeat)]
            concat_list.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            remaining = options.timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError('拼接超时，未发布输出')
            progress({'stage': 'copy', 'fraction': 0.1, 'message': '正在无损直拷合并视频流…'})
            copy_cmd = [
                ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'warning', '-nostats', '-progress', 'pipe:1',
                '-f', 'concat', '-safe', '0', '-i', str(concat_list),
                '-c', 'copy', '-movflags', '+faststart', '-y', str(temporary),
            ]
            code, _, _ = run_process(copy_cmd, cancel, remaining,
                                     lambda st: emit_encode_progress(st, '正在无损直拷合并视频流'))
            if code == 0:
                try:
                    rem = options.timeout - (time.monotonic() - started)
                    out_probe = verify_mp4(ffmpeg, temporary, cancel, rem)
                    method = 'copy'
                except ValueError:
                    out_probe = None

        if out_probe is None:
            # 重新创建干净的临时输出文件并执行高质量 H.264 重编码
            temporary.unlink(missing_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix='.lumipin-merge-', suffix='.mp4', dir=target.parent)
            os.close(fd)
            temporary = Path(tmp_name)
            remaining = options.timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError('拼接超时，未发布输出')
            label = '正在对齐规格并高清编码' if options.mode == 'concat' else '正在合成同屏对比画面'
            progress({'stage': 'encode', 'fraction': 0.08, 'message': label + '…'})
            encode_cmd = build_reencode_command(ffmpeg, normalized, probes, options.mode, temporary)
            code, _, error = run_process(encode_cmd, cancel, remaining,
                                         lambda st: emit_encode_progress(st, label))
            if code != 0:
                raise ValueError(error.strip()[-1800:] or f'FFmpeg 编码失败（退出码 {code}）')
            check_cancelled(cancel)
            rem = options.timeout - (time.monotonic() - started)
            if rem <= 0:
                raise TimeoutError('拼接超时，未发布输出')
            out_probe = verify_mp4(ffmpeg, temporary, cancel, rem)
            method = 'encode'

        check_cancelled(cancel)
        if time.monotonic() - started >= options.timeout:
            raise TimeoutError('拼接超时，未发布输出')
        published = publish_mp4(temporary, target, options.overwrite, cancel)
        return MergeResult(
            output=published,
            method=method,
            duration=out_probe.duration or expected_duration,
            width=out_probe.width,
            height=out_probe.height,
            clip_count=len(normalized),
            total_segments=total_segments,
        )
    finally:
        temporary.unlink(missing_ok=True)
        if concat_list is not None:
            concat_list.unlink(missing_ok=True)
