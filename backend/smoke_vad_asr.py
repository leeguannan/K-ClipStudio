"""v3.13 VAD + ASR 强化离线冒烟测试。"""
from __future__ import annotations

import asyncio
import math
import os
import shutil
import sys
import tempfile
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any

TMP = Path(tempfile.mkdtemp(prefix='kclip-vad-smoke-'))
os.environ['KCLIP_ASR_VAD_BACKEND'] = 'energy'
for _key in (
    'KCLIP_ASR_VAD',
    'KCLIP_ASR_VAD_PAD_SECONDS',
    'KCLIP_ASR_VAD_MIN_SPEECH_SECONDS',
    'KCLIP_ASR_VAD_MERGE_GAP_SECONDS',
    'KCLIP_ASR_VAD_MAX_SEGMENT_SECONDS',
):
    os.environ.pop(_key, None)

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402

from app.db import Database  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402
from app.workers import asr, vad  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = '') -> None:
    print(('PASS  ' if ok else 'FAIL  ') + name + (f'  [{detail}]' if detail else ''))
    if not ok:
        FAILED.append(name)


@contextmanager
def env_vars(**kv: str | None):
    old = {k: os.environ.get(k) for k in kv}
    try:
        for k, v in kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def write_wav(path: Path, samples: np.ndarray, sr: int = 16000) -> Path:
    pcm = np.round(np.clip(samples, -1.0, 1.0) * 32767.0).astype('<i2')
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def synth_speech(
    path: Path,
    total: float = 30.0,
    bursts: tuple[tuple[float, float], ...] = ((4.0, 6.0), (13.0, 15.0), (22.5, 24.5)),
    sr: int = 16000,
    amp: float = 0.25,
    noise: float = 0.002,
    seed: int = 7,
) -> Path:
    n = int(round(total * sr))
    rng = np.random.default_rng(seed)
    x = rng.normal(0.0, noise, n).astype(np.float64)
    for s, e in bursts:
        a, b = int(round(s * sr)), int(round(e * sr))
        t = np.arange(b - a) / sr
        tone = 0.6 * np.sin(2 * np.pi * 220 * t) + 0.25 * np.sin(2 * np.pi * 440 * t) + 0.15 * np.sin(2 * np.pi * 660 * t)
        env = 0.7 + 0.3 * np.sin(2 * np.pi * 3.5 * t)
        x[a:b] += amp * tone * env
    return write_wav(path, x, sr)


EXPECTED = ((4.0, 6.0), (13.0, 15.0), (22.5, 24.5))


def test_detect() -> tuple[Path, list[tuple[float, float]]]:
    wav = synth_speech(TMP / 'speech30.wav')
    with wave.open(str(wav), 'rb') as wf:
        ok_fmt = wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getnframes() == 30 * 16000
    check('测试 WAV：30s / 16kHz / 单声道 / 16bit（3 段语音 4-6、13-15、22.5-24.5s）', ok_fmt and wav.stat().st_size > 0, str(wav.stat().st_size))
    check('VAD 后端默认解析为 energy（env 指定且无 silero 时）', vad.resolve_vad_backend() == 'energy', vad.resolve_vad_backend())
    segs, backend = vad.detect_speech_segments(wav, backend='energy', return_backend=True)
    check('detect_speech_segments 检出 3 段语音', len(segs) == 3, repr(segs))
    check('返回后端标识 energy', backend == 'energy', backend)
    if len(segs) == 3:
        contains = all(s <= a + 0.05 and e >= b - 0.05 for (s, e), (a, b) in zip(segs, EXPECTED))
        bounds = all(s >= a - 0.6 and e <= b + 0.6 for (s, e), (a, b) in zip(segs, EXPECTED))
        check('语音段覆盖真实语音区间（含默认 0.35s 余量）', contains and bounds, repr(segs))
    kept = sum(e - s for s, e in segs)
    check('仅保留语音区间：总时长远小于 30s', 0 < kept < 15.0, f'{kept:.2f}s')
    with env_vars(KCLIP_ASR_VAD_PAD_SECONDS='0.05', KCLIP_ASR_VAD_MIN_SPEECH_SECONDS='0.25', KCLIP_ASR_VAD_MERGE_GAP_SECONDS='0.45', KCLIP_ASR_VAD_MAX_SEGMENT_SECONDS='25.0'):
        tuned = vad.detect_speech_segments(wav)
        ok_tuned = len(tuned) == 3 and all(abs(s - a) <= 0.15 and abs(e - b) <= 0.15 for (s, e), (a, b) in zip(tuned, EXPECTED))
        check('env 覆盖 PAD/MIN_SPEECH/MERGE_GAP/MAX_SEGMENT 生效（边界贴近真值）', ok_tuned, repr(tuned))
    with env_vars(KCLIP_ASR_VAD_MIN_SPEECH_SECONDS='2.5'):
        dropped = vad.detect_speech_segments(wav)
        check('KCLIP_ASR_VAD_MIN_SPEECH_SECONDS=2.5：2s 语音段被过滤为空', dropped == [], repr(dropped))
    silence = synth_speech(TMP / 'silence.wav', total=6.0, bursts=(), noise=0.0003)
    check('纯底噪（无语音）WAV 返回空列表 []', vad.detect_speech_segments(silence) == [], repr(vad.detect_speech_segments(silence)))
    two = synth_speech(TMP / 'two_bursts.wav', total=5.0, bursts=((1.0, 2.0), (2.25, 3.25)), noise=0.0003)
    merged_default = vad.detect_speech_segments(two)
    check('相邻 0.25s 间隔的两段默认合并为 1 段', len(merged_default) == 1, repr(merged_default))
    with env_vars(KCLIP_ASR_VAD_PAD_SECONDS='0.0', KCLIP_ASR_VAD_MERGE_GAP_SECONDS='0.05'):
        split = vad.detect_speech_segments(two)
        check('gap=0.05s 时两段保持分离（2 段）', len(split) == 2, repr(split))
    with env_vars(KCLIP_ASR_VAD_PAD_SECONDS='0.0', KCLIP_ASR_VAD_MERGE_GAP_SECONDS='0.35'):
        merged_gap = vad.detect_speech_segments(two)
        check('gap=0.35s 时相邻两段合并（1 段）', len(merged_gap) == 1, repr(merged_gap))
    long_wav = synth_speech(TMP / 'long_burst.wav', total=5.0, bursts=((1.0, 4.0),), noise=0.0003)
    with env_vars(KCLIP_ASR_VAD_PAD_SECONDS='0.0', KCLIP_ASR_VAD_MAX_SEGMENT_SECONDS='1.0'):
        parts = vad.detect_speech_segments(long_wav)
        ok_parts = len(parts) >= 3 and all(e - s <= 1.0001 for s, e in parts) and abs(sum(e - s for s, e in parts) - 3.0) <= 0.15
        check('MAX_SEGMENT_SECONDS=1.0：3s 长语音被切成 <=1.0s 的多段且总时长守恒', ok_parts, repr(parts))
    with env_vars(KCLIP_ASR_VAD_PAD_SECONDS='0.0', KCLIP_ASR_VAD_MAX_SEGMENT_SECONDS='0.8'):
        fallback_parts = vad.detect_speech_segments(long_wav)
        check('MAX_SEGMENT_SECONDS 低于下限 1.0 时回落默认 25.0（不切分）', len(fallback_parts) == 1, repr(fallback_parts))
    return wav, segs


def test_slice_and_mute(wav: Path, segs: list[tuple[float, float]]) -> None:
    out = TMP / 'slices'
    slices = vad.slice_wav_segments(wav, segs, out)
    check('slice_wav_segments 产出 3 个子 WAV', len(slices) == 3 and all(Path(p).is_file() for _, _, p in slices), repr([(s, e, p.name) for s, e, p in slices]))
    ok = True
    detail = []
    for (cs, ce, p), (s, e) in zip(slices, segs):
        with wave.open(str(p), 'rb') as wf:
            dur = wf.getnframes() / wf.getframerate()
            fmt = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
        detail.append(f'{cs:.3f}-{ce:.3f} dur={dur:.3f}')
        ok = ok and abs(dur - (e - s)) <= 0.002 and fmt == (1, 2, 16000) and abs(cs - s) < 1e-6 and abs(ce - e) < 1e-6
    check('子 WAV 时长/格式与段一致（16k mono 16bit）', ok, '; '.join(detail))
    muted = TMP / 'muted.wav'
    res = vad.mute_non_speech_wav(wav, segs, muted)
    check('mute_non_speech_wav 返回输出路径', Path(res) == muted and muted.is_file(), str(res))
    with wave.open(str(muted), 'rb') as wf:
        sr, ch, sw, n = wf.getframerate(), wf.getnchannels(), wf.getsampwidth(), wf.getnframes()
        data = np.frombuffer(wf.readframes(n), dtype='<i2')
    mask = np.zeros(data.size, dtype=bool)
    for s, e in segs:
        mask[int(math.floor(s * sr)):int(math.ceil(e * sr))] = True
    check('静音副本保持原时长/采样率/声道（30s）', n == 30 * 16000 and sr == 16000 and ch == 1 and sw == 2, f'{n / sr:.2f}s')
    check('非语音段样本全部置零', int(np.abs(data[~mask]).max()) == 0, f'max={int(np.abs(data[~mask]).max())}')
    check('语音段样本保留原波形', int(np.abs(data[mask]).max()) > 5000, f'max={int(np.abs(data[mask]).max())}')
def seg_row(text: str, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {'start': 0.0, 'end': 1.0, 'text': text}
    row.update(kw)
    return row


def test_hallucination_filters() -> None:
    check('纯音乐装饰符号行 ♪ ♫ ♪ 判为幻觉', asr._is_hallucination_segment(seg_row('♪ ♫ ♪')) is True)
    check('装饰符号+标点 🎵 ... 判为幻觉', asr._is_hallucination_segment(seg_row('🎵 ... ♪')) is True)
    check('compression_ratio=3.1 循环幻觉判为幻觉', asr._is_hallucination_segment(seg_row('정말 좋아요', compression_ratio=3.1, no_speech_prob=0.0, avg_logprob=-0.1)) is True)
    check('compression_ratio=1.5 正常保留', asr._is_hallucination_segment(seg_row('정말 좋아요', compression_ratio=1.5, no_speech_prob=0.0, avg_logprob=-0.1)) is False)
    check('片尾套话 no_speech=0.6 低置信丢弃', asr._is_hallucination_segment(seg_row('시청해주셔서 감사합니다', no_speech_prob=0.6, avg_logprob=-0.3)) is True)
    check('片尾套话 avg_logprob=-0.85 低置信丢弃', asr._is_hallucination_segment(seg_row('시청해주셔서 감사합니다', no_speech_prob=0.1, avg_logprob=-0.85)) is True)
    check('片尾套话高置信（no_speech=0.1, avg_logprob=-0.2）保留', asr._is_hallucination_segment(seg_row('시청해주셔서 감사합니다', no_speech_prob=0.1, avg_logprob=-0.2)) is False)
    check('英文片尾套话 Thanks for watching 低置信丢', asr._is_hallucination_segment(seg_row('Thanks for watching!', no_speech_prob=0.7)) is True)
    check('普通台词 안녕하세요 여러분 保留', asr._is_hallucination_segment(seg_row('안녕하세요 여러분', no_speech_prob=0.05, avg_logprob=-0.2, compression_ratio=1.3)) is False)
    raw = {'segments': [
        {'start': 0.0, 'end': 1.0, 'text': '♪ ♫'},
        {'start': 1.0, 'end': 2.0, 'text': '정말 좋아요', 'compression_ratio': 3.4, 'no_speech_prob': 0.0, 'avg_logprob': -0.1},
        {'start': 2.0, 'end': 3.0, 'text': '시청해주셔서 감사합니다', 'no_speech_prob': 0.8, 'avg_logprob': -0.4},
        {'start': 3.0, 'end': 5.0, 'text': '안녕하세요 여러분 반갑습니다', 'no_speech_prob': 0.05, 'avg_logprob': -0.2, 'compression_ratio': 1.3},
    ]}
    items = asr.build_subtitles(raw, language='ko')
    check('build_subtitles 端到端：只保留真实台词（3 条幻觉被过滤）', [it.ko for it in items] == ['안녕하세요 여러분 반갑습니다'], repr([it.ko for it in items]))
    raw_v = {'segments': [
        {'verbatim': True, 'start': 0.0, 'end': 1.0, 'text': '♪♫'},
        {'verbatim': True, 'start': 1.0, 'end': 2.0, 'text': 'Thanks for watching', 'no_speech_prob': 0.6},
        {'verbatim': True, 'start': 2.0, 'end': 3.0, 'text': '진짜 좋은 영상이네요', 'no_speech_prob': 0.05, 'avg_logprob': -0.2, 'compression_ratio': 1.2},
    ]}
    v_items = asr.build_subtitles(raw_v, language='ko')
    check('verbatim（百炼整句）路径同样过滤音乐行与低置信套话', [it.ko for it in v_items] == ['진짜 좋은 영상이네요'], repr([it.ko for it in v_items]))


ASR_TEXTS = ['첫 번째로 말씀드릴 내용은 이겁니다', '두 번째로 확인해 주실 부분입니다', '마지막으로 꼭 기억해 주세요']


class MockASR(asr.KoreanASR):
    def __init__(self, texts: list[str] | None = None) -> None:
        super().__init__()
        self.calls: list[Path] = []
        self._texts = texts or ASR_TEXTS

    async def _run_whisper_subprocess(self, wav_path, out_json, on_progress=None, initial_prompt=None, language=asr.DEFAULT_LANGUAGE):
        wav_path = Path(wav_path)
        if not wav_path.is_file():
            raise asr.ASRError(f'slice wav missing: {wav_path}')
        idx = len(self.calls)
        self.calls.append(wav_path)
        text = self._texts[idx % len(self._texts)]
        return {'segments': [{'start': 0.25, 'end': 1.25, 'text': text, 'words': [{'word': text, 'start': 0.25, 'end': 1.25}], 'no_speech_prob': 0.05, 'avg_logprob': -0.2, 'compression_ratio': 1.2}]}


async def test_korean_asr_vad(wav: Path, segs: list[tuple[float, float]]) -> None:
    work = TMP / 'work_asr'
    work.mkdir(parents=True, exist_ok=True)
    mock = MockASR()
    items = await mock.transcribe_audio(wav, work, vad_enabled=True, language='ko')
    check('本地 ASR + VAD：按语音段逐段转写（3 次子进程调用）', len(mock.calls) == 3, str(len(mock.calls)))
    check('切片路径位于 workdir/.vad_segments_* 临时目录', all(p.parent.name.startswith('.vad_segments_') and p.parent.parent == work for p in mock.calls), repr([str(p) for p in mock.calls]))
    check('切片 WAV 在 finally 中被清理（目录已删除）', all(not p.exists() for p in mock.calls) and not any(p.name.startswith('.vad_segments_') for p in work.iterdir()), repr(sorted(p.name for p in work.iterdir())))
    offsets = [(round(s + 0.25, 3), round(s + 1.25, 3)) for s, e in segs]
    actual = [(it.start, it.end) for it in items]
    ok_off = len(items) == len(segs) == 3 and all(abs(a[0] - o[0]) <= 0.01 and abs(a[1] - o[1]) <= 0.01 for a, o in zip(actual, offsets))
    check('时间轴加上 segment 起始偏移（local 0.25~1.25 → seg_start+0.25~seg_start+1.25）', ok_off, f'actual={actual} expected={offsets}')
    check('字幕 id 连续 0..2 且文本为各段台词', [it.id for it in items] == [0, 1, 2] and [it.ko for it in items] == ASR_TEXTS, repr([it.ko for it in items]))
    mock_off = MockASR()
    await mock_off.transcribe_audio(wav, work, vad_enabled=False, language='ko')
    check('vad_enabled=False：只调用一次整片 WAV（不切片）', len(mock_off.calls) == 1 and mock_off.calls[0] == wav, repr([str(p) for p in mock_off.calls]))
    silent = TMP / 'silence.wav'
    mock_fb = MockASR(texts=['안녕하세요 반갑습니다'])
    fb_items = await mock_fb.transcribe_audio(silent, work, vad_enabled=True, language='ko')
    check('VAD 无语音段时回退整片转写（1 次调用原始 WAV）', len(mock_fb.calls) == 1 and mock_fb.calls[0] == silent, repr([str(p) for p in mock_fb.calls]))
    check('回退整片仍产出字幕（不漏掉极低音量内容）', len(fb_items) >= 1, repr([it.ko for it in fb_items]))
    check('回退路径不残留 .vad_segments_* 目录', not any(p.name.startswith('.vad_segments_') for p in work.iterdir()), repr(sorted(p.name for p in work.iterdir())))


class MockBailian(asr.BailianFileTransASR):
    def __init__(self) -> None:
        super().__init__(api_key='sk-test-key', relay_url='http://relay.invalid', relay_token='relay-token', model='qwen3-asr-flash-filetrans', base_url='http://dashscope.invalid')
        self.compressed: list[dict[str, Any]] = []
        self.uploaded = False
        self.deleted: list[str] = []

    async def _compress_to_mp3(self, wav_path, out_path, on_progress=None):
        p = Path(wav_path)
        with wave.open(str(p), 'rb') as wf:
            sr, n, ch = wf.getframerate(), wf.getnframes(), wf.getnchannels()
            data = np.frombuffer(wf.readframes(n), dtype='<i2')
        self.compressed.append({'path': p, 'name': p.name, 'sr': sr, 'nframes': n, 'channels': ch, 'data': data})
        Path(out_path).write_bytes(b'ID3fake-mp3')

    async def _upload_to_relay(self, mp3_path, on_progress=None):
        self.uploaded = Path(mp3_path).is_file()
        return ('file-123', 'http://relay.invalid/f/file-123.mp3')

    async def _transcribe_remote(self, file_url, language, context, on_progress=None):
        return {'segments': [{'start': 0.0, 'end': 2.0, 'text': '안녕하세요 반갑습니다', 'words': [{'word': '안녕하세요', 'start': 0.0, 'end': 0.9}, {'word': '반갑습니다', 'start': 1.0, 'end': 2.0}], 'no_speech_prob': 0.02, 'avg_logprob': -0.15, 'compression_ratio': 1.1}]}

    async def _delete_relay_file(self, file_id):
        self.deleted.append(file_id)


async def test_bailian_vad(wav: Path, segs: list[tuple[float, float]]) -> None:
    work = TMP / 'work_bailian'
    work.mkdir(parents=True, exist_ok=True)
    b = MockBailian()
    items = await b.transcribe_audio(wav, work, vad_enabled=True, language='ko')
    check('百炼 VAD：先置零非语音段再压缩上传（1 次）', len(b.compressed) == 1, str(len(b.compressed)))
    if b.compressed:
        info = b.compressed[0]
        check('百炼 VAD：上传音频为临时置零副本（.asr_vad_muted_*，非原始 WAV）', info['name'].startswith('.asr_vad_muted_') and info['path'] != wav, info['name'])
        check('百炼 VAD：置零副本保持 30s / 16kHz / 单声道', info['sr'] == 16000 and info['nframes'] == 30 * 16000 and info['channels'] == 1, f"{info['sr']} {info['nframes']} {info['channels']}")
        data = info['data']
        mask = np.zeros(data.size, dtype=bool)
        for s, e in segs:
            mask[int(math.floor(s * 16000)):int(math.ceil(e * 16000))] = True
        check('百炼 VAD：非语音段静音（样本全 0）', data.size == 30 * 16000 and int(np.abs(data[~mask]).max()) == 0, f'max={int(np.abs(data[~mask]).max()) if data.size == 30 * 16000 else -1}')
        check('百炼 VAD：语音段保留原始波形', int(np.abs(data[mask]).max()) > 5000, f'max={int(np.abs(data[mask]).max())}')
    check('百炼 VAD：上传成功且远端文件被删除', b.uploaded and b.deleted == ['file-123'], repr(b.deleted))
    leftover = sorted(p.name for p in work.iterdir())
    check('百炼 VAD：临时静音 WAV 与 MP3 已清理', leftover == [], repr(leftover))
    check('百炼 VAD：返回字幕（含 안녕하세요）', bool(items) and '안녕하세요' in items[0].ko, repr([it.ko for it in items]))
    b2 = MockBailian()
    await b2.transcribe_audio(wav, work, vad_enabled=False, language='ko')
    check('百炼 vad_enabled=False：直接压缩原始 WAV，不做置零', bool(b2.compressed) and b2.compressed[0]['path'] == wav)
    check('百炼 vad_enabled=False：同样清理 MP3 并删除远端文件', sorted(p.name for p in work.iterdir()) == [] and b2.deleted == ['file-123'], repr(sorted(p.name for p in work.iterdir())))


class OldStyleASR:
    async def transcribe_audio(self, wav_path, workdir, on_progress=None, initial_prompt=None, language=None):
        return []


class NewStyleASR:
    def __init__(self) -> None:
        self.kw: dict[str, Any] | None = None

    async def transcribe_audio(self, wav_path, workdir, on_progress=None, initial_prompt=None, language=None, vad_enabled=None):
        self.kw = {'vad_enabled': vad_enabled, 'language': language}
        return []


async def test_orchestrator_contracts() -> None:
    r1 = await Orchestrator._call_transcribe_audio(OldStyleASR(), TMP / 'a.wav', TMP, None, initial_prompt='p', language='ko', vad_enabled=True)
    check('_call_transcribe_audio 兼容未声明 vad_enabled 的旧 worker 签名（不抛 TypeError）', r1 == [])
    n = NewStyleASR()
    await Orchestrator._call_transcribe_audio(n, TMP / 'a.wav', TMP, None, initial_prompt='p', language='ko', vad_enabled=False)
    check('_call_transcribe_audio 向新 worker 透传 vad_enabled / language', n.kw == {'vad_enabled': False, 'language': 'ko'}, repr(n.kw))
    db = Database(TMP / 'gate.db')
    await db.connect()
    try:
        await db.create_task('vad-gate', 'https://example.invalid/v', str(TMP / 'ws_gate'), None, pause_for_trim=False, source_language='ko')
        await db.update_task('vad-gate', translation_warning='警告：1/3 条字幕未获得中文译文，已保留原片原文（ids=[1]）')
        orch = Orchestrator(db=db, downloader=None, workspace_root=TMP / 'ws_gate_root')  # type: ignore[arg-type]
        try:
            await orch._stage_rendering('vad-gate')
            check('ASR 短台词未译（translation_warning 非空）时拒绝渲染', False, '未抛出异常')
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            check('ASR 短台词未译（translation_warning 非空）时拒绝渲染', '拒绝渲染' in msg and '未获得中文译文' in msg, msg[:90])
        t = await db.get_task('vad-gate')
        check('translation_warning 落库回读一致', t is not None and '未获得中文译文' in (t.translation_warning or ''), repr(getattr(t, 'translation_warning', None)))
    finally:
        await db.close()


def main() -> None:
    wav, segs = test_detect()
    test_slice_and_mute(wav, segs)
    test_hallucination_filters()
    asyncio.run(test_korean_asr_vad(wav, segs))
    asyncio.run(test_bailian_vad(wav, segs))
    asyncio.run(test_orchestrator_contracts())
    print()
    if FAILED:
        print(f'FAILED {len(FAILED)} 项：')
        for name in FAILED:
            print(' -', name)
        sys.exit(1)
    print('全部通过')
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == '__main__':
    main()
