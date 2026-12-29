"""VAD 语音活动检测（v3.13）：长 BGM / 少量人声视频的 ASR 管线增强。

支持两个后端（环境变量 ``KCLIP_ASR_VAD_BACKEND``，默认 ``auto``）：

- ``silero``：仅在 torch / silero_vad 可正常导入且权重可加载时使用（失败自动回退）；
- ``energy``：零重依赖的 numpy 短时能量 + 过零率自适应 VAD（默认回退）。

参数（环境变量覆盖，v3.13.1 起默认高召回）：

- ``KCLIP_ASR_VAD_PAD_SECONDS``（默认 0.45）：语音段前后补余量；
- ``KCLIP_ASR_VAD_MIN_SPEECH_SECONDS``（默认 0.15）：丢弃极短咳声/爆音
  （在 pad + merge 之后才过滤，避免带短停顿的话被提前拆碎丢弃）；
- ``KCLIP_ASR_VAD_THRESHOLD``（默认 0.30）：Silero 语音概率阈值；
- ``KCLIP_ASR_VAD_MERGE_GAP_SECONDS``（默认 0.45）：间隔不超过该值的相邻段合并；
- ``KCLIP_ASR_VAD_MAX_SEGMENT_SECONDS``（默认 25.0）：单段超长时在能量最低点切分。
"""
from __future__ import annotations

import importlib.util
import logging
import math
import os
import wave
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME_MS = 30
HOP_MS = 10
DEFAULT_BACKEND = "auto"
DEFAULT_PAD_SECONDS = 0.45
DEFAULT_MIN_SPEECH_SECONDS = 0.15
DEFAULT_MERGE_GAP_SECONDS = 0.45
DEFAULT_MAX_SEGMENT_SECONDS = 25.0
DEFAULT_SILERO_THRESHOLD = 0.30
# 高过零率（接近白噪声/辅音）时要求更强的能量才会判为语音。
_ZCR_SPEECH_MAX = 0.45
# 语音帧需要比自适应阈值再高出该余量，才可无视过零率门限。
_STRONG_MARGIN_DB = 6.0

_SILERO_CACHE: dict[str, object | None] = {"loaded": False, "value": None}


def _env_float(key: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("环境变量 %s=%r 不是合法数字，使用默认值 %s", key, raw, default)
        return default
    if not math.isfinite(value) or value < minimum:
        return default
    return value


def resolve_pad_seconds() -> float:
    return _env_float("KCLIP_ASR_VAD_PAD_SECONDS", DEFAULT_PAD_SECONDS, minimum=0.0)


def resolve_min_speech_seconds() -> float:
    return _env_float("KCLIP_ASR_VAD_MIN_SPEECH_SECONDS", DEFAULT_MIN_SPEECH_SECONDS, minimum=0.0)


def resolve_silero_threshold() -> float:
    return min(1.0, _env_float("KCLIP_ASR_VAD_THRESHOLD", DEFAULT_SILERO_THRESHOLD, minimum=0.0))


def resolve_merge_gap_seconds() -> float:
    return _env_float("KCLIP_ASR_VAD_MERGE_GAP_SECONDS", DEFAULT_MERGE_GAP_SECONDS, minimum=0.0)


def resolve_max_segment_seconds() -> float:
    return _env_float("KCLIP_ASR_VAD_MAX_SEGMENT_SECONDS", DEFAULT_MAX_SEGMENT_SECONDS, minimum=1.0)


def resolve_vad_backend(env: Mapping[str, str] | None = None) -> str:
    source = env if env is not None else os.environ
    raw = str(source.get("KCLIP_ASR_VAD_BACKEND", DEFAULT_BACKEND) or "").strip().lower()
    if raw in ("silero", "energy"):
        return raw
    return "auto"


def _silero_modules_available() -> bool:
    try:
        return (
            importlib.util.find_spec("torch") is not None
            and importlib.util.find_spec("silero_vad") is not None
        )
    except (ImportError, ValueError):
        return False


def _load_silero() -> tuple[object, object] | None:
    if _SILERO_CACHE["loaded"]:
        return _SILERO_CACHE["value"]  # type: ignore[return-value]
    _SILERO_CACHE["loaded"] = True
    value: tuple[object, object] | None = None
    try:
        import torch  # type: ignore
        import silero_vad  # type: ignore

        loader = getattr(silero_vad, "load_silero_vad", None)
        if loader is None:
            raise RuntimeError("silero_vad 缺少 load_silero_vad")
        try:
            model = loader(onnx=True)
        except TypeError:
            model = loader()
        except Exception as onnx_exc:  # noqa: BLE001 - 缺 onnxruntime 时回退包内 JIT 模型
            logger.info("Silero ONNX 模型不可用（%s），改用 JIT 模型", onnx_exc)
            model = loader()
        value = (torch, model)
    except Exception as exc:  # noqa: BLE001 - 任何加载失败都回退能量 VAD
        logger.info("Silero VAD 不可用，回退 numpy 能量 VAD: %s", exc)
        value = None
    _SILERO_CACHE["value"] = value
    return value


def _read_pcm16(wav_path: Path) -> tuple[np.ndarray, int, int, int, int]:
    """读取 16-bit PCM WAV，返回 (mono int16 采样, 采样率, 声道数, 位深字节, 帧数)。"""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    if sampwidth != 2:
        raise ValueError(f"VAD 仅支持 16-bit PCM WAV（当前 sampwidth={sampwidth}）: {wav_path}")
    data = np.frombuffer(raw, dtype="<i2")
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1).astype(np.int16)
    return data, sr, channels, sampwidth, nframes


def _segments_from_active(active: np.ndarray, hop: int, frame_len: int, sr: int, total: float) -> list[tuple[float, float]]:
    segments: list[tuple[float, float]] = []
    n = len(active)
    i = 0
    while i < n:
        if not active[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and active[j + 1]:
            j += 1
        start = i * hop / sr
        end = min(total, (j * hop + frame_len) / sr)
        if end > start:
            segments.append((start, end))
        i = j + 1
    return segments


def _detect_silero(pcm: np.ndarray, total: float) -> list[tuple[float, float]] | None:
    loaded = _load_silero()
    if loaded is None:
        return None
    try:
        torch, model = loaded
        # v3.13.1：缓存模型跨任务复用前重置 RNN 状态，防止上一条音频的状态串进来。
        reset = getattr(model, "reset_states", None)
        if callable(reset):
            try:
                reset()
            except Exception as exc:  # noqa: BLE001 - 无状态模型/旧版本安全跳过
                logger.debug("Silero reset_states 跳过: %s", exc)
        threshold = resolve_silero_threshold()
        samples = torch.from_numpy(pcm.astype(np.float32) / 32768.0)
        window = 512
        if len(samples) == 0:
            return []
        active: list[bool] = []
        with torch.no_grad():
            for start in range(0, len(samples), window):
                chunk = samples[start:start + window]
                if len(chunk) < window:
                    chunk = torch.nn.functional.pad(chunk, (0, window - len(chunk)))
                prob = float(model(chunk, SAMPLE_RATE).item())
                active.append(prob >= threshold)
        arr = np.asarray(active, dtype=bool)
        return _segments_from_active(arr, window, window, SAMPLE_RATE, total)
    except Exception as exc:  # noqa: BLE001 - 运行时失败回退能量 VAD
        logger.warning("Silero VAD 推理失败，回退 numpy 能量 VAD: %s", exc)
        return None


def _detect_energy(pcm: np.ndarray, sr: int, total: float) -> tuple[list[tuple[float, float]], np.ndarray, int, int]:
    """numpy 短时能量 + 过零率自适应 VAD，返回 (原始语音段, 帧能量 dB, hop, frame_len)。"""
    frame_len = max(1, int(round(sr * FRAME_MS / 1000.0)))
    hop = max(1, int(round(sr * HOP_MS / 1000.0)))
    if len(pcm) == 0:
        return [], np.zeros(1, dtype=np.float32), hop, frame_len
    samples = pcm.astype(np.float32) / 32768.0
    if len(samples) < frame_len:
        samples = np.pad(samples, (0, frame_len - len(samples)))
    n_frames = 1 + (len(samples) - frame_len) // hop
    idx = np.arange(frame_len)[None, :] + hop * np.arange(n_frames)[:, None]
    frames = samples[idx]
    rms = np.sqrt(np.mean(np.square(frames), axis=1) + 1e-12)
    db = (20.0 * np.log10(rms + 1e-9)).astype(np.float32)
    zcr = np.mean(frames[:, 1:] * frames[:, :-1] < 0.0, axis=1)

    # v3.13.1 高召回：底噪取更低分位（p10），避免高占比 BGM 抬高底噪后吞掉轻声人声。
    noise_floor = float(np.percentile(db, 10.0))
    loud = float(np.percentile(db, 95.0))
    peak = float(np.max(db))
    spread = loud - noise_floor
    if spread < 6.0:
        # 全片电平几乎不变：极低电平视为静音，高电平（连续说话/高噪）整片保留。
        if peak >= -45.0:
            return [(0.0, total)], db, hop, frame_len
        return [], db, hop, frame_len
    margin = min(8.0, max(6.0, 0.3 * spread))
    threshold_db = noise_floor + margin
    loud_enough = db >= threshold_db
    strong = db >= (threshold_db + _STRONG_MARGIN_DB)
    active = loud_enough & ((zcr <= _ZCR_SPEECH_MAX) | strong)
    # 3 帧多数表决平滑，削掉单帧毛刺但保留连续语音边界。
    if n_frames >= 3:
        padded = np.concatenate(([active[0]], active, [active[-1]]))
        active = (padded[:-2].astype(np.int8) + padded[1:-1].astype(np.int8) + padded[2:].astype(np.int8)) >= 2
    return _segments_from_active(active, hop, frame_len, sr, total), db, hop, frame_len


def _split_long_segments(
    segments: Sequence[tuple[float, float]], db: np.ndarray, hop: int, frame_len: int, sr: int, max_seconds: float
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for seg_start, seg_end in segments:
        cur = seg_start
        guard = 0
        while seg_end - cur > max_seconds and guard < 10000:
            guard += 1
            split_min = cur + max_seconds * 0.5
            split_max = cur + max_seconds
            f0 = max(0, int(split_min * sr / hop))
            f1 = min(len(db) - 1, int(split_max * sr / hop))
            if f1 >= f0 and len(db) > 0:
                k = f0 + int(np.argmin(db[f0:f1 + 1]))
                cut = (k * hop + frame_len * 0.5) / sr
            else:
                cut = split_max
            cut = min(max(cut, split_min), split_max)
            out.append((cur, cut))
            cur = cut
        out.append((cur, seg_end))
    return out


def detect_speech_segments(
    wav_path: Path,
    *,
    backend: str | None = None,
    pad_seconds: float | None = None,
    min_speech_seconds: float | None = None,
    merge_gap_seconds: float | None = None,
    max_segment_seconds: float | None = None,
    return_backend: bool = False,
):
    """检测 16kHz 单声道 WAV 中的语音段，返回 ``[(start, end), ...]``（秒）。

    全片未检出语音段时返回空列表（调用方回退整片转写并打日志告警）。
    ``return_backend=True`` 时返回 ``(segments, 实际使用的后端名)``。
    """
    wav_path = Path(wav_path)
    pad = resolve_pad_seconds() if pad_seconds is None else max(0.0, float(pad_seconds))
    min_speech = resolve_min_speech_seconds() if min_speech_seconds is None else max(0.0, float(min_speech_seconds))
    merge_gap = resolve_merge_gap_seconds() if merge_gap_seconds is None else max(0.0, float(merge_gap_seconds))
    max_seg = resolve_max_segment_seconds() if max_segment_seconds is None else max(1.0, float(max_segment_seconds))

    pcm, sr, _channels, _sampwidth, nframes = _read_pcm16(wav_path)
    total = nframes / sr if sr else 0.0
    if pcm.size == 0 or total <= 0.0:
        return ([], "energy") if return_backend else []

    requested = (backend or resolve_vad_backend()).strip().lower()
    used = "energy"
    raw: list[tuple[float, float]] | None = None
    if requested in ("auto", "silero") and _silero_modules_available():
        raw = _detect_silero(pcm, total)
        if raw is not None:
            used = "silero"
    db = np.zeros(1, dtype=np.float32)
    hop = max(1, int(round(sr * HOP_MS / 1000.0)))
    frame_len = max(1, int(round(sr * FRAME_MS / 1000.0)))
    if raw is None:
        used = "energy"
        raw, db, hop, frame_len = _detect_energy(pcm, sr, total)

    # 1) 前后补余量并夹取到 [0, total]。
    padded = [(max(0.0, s - pad), min(total, e + pad)) for s, e in raw]
    # 2) 合并间隔 <= merge_gap 的相邻段（先把同一句话的短停顿合并成一个整体）。
    merged: list[tuple[float, float]] = []
    for s, e in padded:
        if merged and s - merged[-1][1] <= merge_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    # 3) v3.13.1：pad + merge 之后才过滤极短片段，带 80ms 短停顿的话不会被提前拆碎丢弃。
    merged = [(s, e) for s, e in merged if (e - s) >= min_speech]
    # 4) 超长段在能量最低点切分（适配 Whisper 30s 窗口）。
    if used == "energy" and merged:
        merged = _split_long_segments(merged, db, hop, frame_len, sr, max_seg)
    elif merged:
        split: list[tuple[float, float]] = []
        for s, e in merged:
            length = e - s
            if length <= max_seg:
                split.append((s, e))
                continue
            pieces = int(math.ceil(length / max_seg))
            step = length / pieces
            for k in range(pieces):
                split.append((s + k * step, s + (k + 1) * step if k + 1 < pieces else e))
        merged = split
    result = [(round(s, 3), round(e, 3)) for s, e in merged if e > s]
    return (result, used) if return_backend else result


def wav_duration_seconds(wav_path: Path) -> float:
    """返回 WAV 时长（秒），非法文件返回 0。"""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            return wf.getnframes() / sr if sr else 0.0
    except (OSError, wave.Error, EOFError):
        return 0.0


def slice_wav_segments(
    wav_path: Path, segments: Sequence[tuple[float, float]], out_dir: Path
) -> list[tuple[float, float, Path]]:
    """按 ``[start, end]`` 用标准库 wave 导出子 WAV，返回 ``[(start, end, path), ...]``。"""
    wav_path = Path(wav_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[tuple[float, float, Path]] = []
    with wave.open(str(wav_path), "rb") as wf:
        params = wf.getparams()
        raw = wf.readframes(params.nframes)
    if params.sampwidth != 2:
        raise ValueError(f"slice_wav_segments 仅支持 16-bit PCM WAV（sampwidth={params.sampwidth}）")
    sr = params.framerate
    bytes_per_frame = params.sampwidth * params.nchannels
    total = params.nframes / sr if sr else 0.0
    for idx, (start, end) in enumerate(segments):
        cs = max(0.0, min(float(start), total))
        ce = max(cs, min(float(end), total))
        f0 = int(round(cs * sr))
        f1 = int(round(ce * sr))
        if f1 <= f0:
            continue
        out_path = out_dir / f"seg_{idx:04d}.wav"
        with wave.open(str(out_path), "wb") as out:
            out.setnchannels(params.nchannels)
            out.setsampwidth(params.sampwidth)
            out.setframerate(sr)
            out.writeframes(raw[f0 * bytes_per_frame:f1 * bytes_per_frame])
        results.append((round(cs, 3), round(ce, 3), out_path))
    return results


def mute_non_speech_wav(
    wav_path: Path, segments: Sequence[tuple[float, float]], out_path: Path
) -> Path:
    """保留原时长，将语音段之外置零静音，写出新 WAV 并返回其路径。"""
    wav_path = Path(wav_path)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "rb") as wf:
        params = wf.getparams()
        raw = wf.readframes(params.nframes)
    if params.sampwidth != 2:
        raise ValueError(f"mute_non_speech_wav 仅支持 16-bit PCM WAV（sampwidth={params.sampwidth}）")
    samples = np.frombuffer(raw, dtype="<i2").copy()
    nframes = params.nframes
    sr = params.framerate
    mask = np.zeros(nframes, dtype=bool)
    for start, end in segments:
        f0 = max(0, min(nframes, int(math.floor(float(start) * sr))))
        f1 = max(f0, min(nframes, int(math.ceil(float(end) * sr))))
        if f1 > f0:
            mask[f0:f1] = True
    if params.nchannels > 1:
        mask = np.repeat(mask, params.nchannels)
    if len(mask) == len(samples):
        samples[~mask] = 0
    with wave.open(str(out_path), "wb") as out:
        out.setnchannels(params.nchannels)
        out.setsampwidth(2)
        out.setframerate(sr)
        out.writeframes(samples.astype("<i2").tobytes())
    return out_path
