"""WAV 时长的**可信探测**——本项目关于「音频有多长」的唯一真源。

背景
----
阿里云百炼 ``qwen3-tts-flash`` 返回的是**流式 WAV**：RIFF 头里 ``data``
chunk 的长度字段是占位值（常见 ``0x7fffff9b`` / ``0xffffffff``），真实音频
数据只有文件实际字节数那么多。标准库 :mod:`wave` 会无条件采信头里的声明值，
于是把 6.24 秒的旁白读成 44739 秒；下游 :func:`app.workers.narrator.compute_narration_window`
据此把画面 ``tpad`` 成 12.4 小时，渲染任务永远跑不完。

规则
----
**只信文件实际字节数，不信头里的声明长度。**

- :func:`probe_wav_duration` — 返回可信时长（秒）；文件不可解析时返回 ``None``，
  由调用方决定兜底策略（通常是交给 ffmpeg 转码后再测）。
- :func:`repair_streaming_wav_header` — 就地修正占位的 ``data`` 长度字段，
  让 :mod:`wave` 与 ffmpeg 之后都能读到真实长度。
"""

from __future__ import annotations

import logging
import struct
import wave
from pathlib import Path

logger = logging.getLogger(__name__)

# RIFF 固定头：'RIFF' + 4 字节长度 + 'WAVE'
_RIFF_HEADER_SIZE = 12
# chunk 头：4 字节 id + 4 字节长度
_CHUNK_HEADER_SIZE = 8
# 声明长度里代表「未知 / 一直读到底」的占位值
_PLACEHOLDER_SIZES = frozenset({0xFFFFFFFF, 0xFFFFFFFE, 0x7FFFFFFF})


def _locate_data_chunk(fh, file_size: int) -> tuple[int, int, int] | None:
    """在 RIFF 容器里定位 ``data`` chunk。

    返回 ``(数据偏移, 可用字节数, 声明字节数)``；不是 RIFF/WAVE 或找不到
    ``data`` chunk 时返回 ``None``。
    """
    fh.seek(0)
    header = fh.read(_RIFF_HEADER_SIZE)
    if len(header) < _RIFF_HEADER_SIZE:
        return None
    if header[0:4] != b"RIFF" or header[8:12] != b"WAVE":
        return None

    pos = _RIFF_HEADER_SIZE
    while pos + _CHUNK_HEADER_SIZE <= file_size:
        fh.seek(pos)
        chunk_header = fh.read(_CHUNK_HEADER_SIZE)
        if len(chunk_header) < _CHUNK_HEADER_SIZE:
            break
        chunk_id = chunk_header[0:4]
        (declared,) = struct.unpack("<I", chunk_header[4:8])
        data_offset = pos + _CHUNK_HEADER_SIZE
        if chunk_id == b"data":
            available = max(0, file_size - data_offset)
            return data_offset, available, declared
        # 下一个 chunk；长度为奇数时补 1 字节 pad
        pos = data_offset + declared + (declared & 1)
    return None


def probe_wav_duration(path: Path | str) -> float | None:
    """返回 WAV 的可信时长（秒）；不可解析时返回 ``None``。

    时长按「实际可用的 data 字节数」计算，因此流式占位头也能给出真实
    时长（而不是 :mod:`wave` 报出的几万秒）。
    """
    target = Path(path)
    try:
        file_size = target.stat().st_size
    except OSError:
        return None
    if file_size <= 0:
        return None

    try:
        with wave.open(str(target), "rb") as wf:
            channels = wf.getnchannels()
            rate = wf.getframerate()
            width = wf.getsampwidth()
    except (wave.Error, OSError, EOFError):
        return None
    if channels <= 0 or rate <= 0 or width <= 0:
        return None

    try:
        with target.open("rb") as fh:
            located = _locate_data_chunk(fh, file_size)
    except OSError:
        return None
    if located is None:
        return None

    _data_offset, available, declared = located
    if declared in _PLACEHOLDER_SIZES:
        usable = available
    else:
        # 声明值可能超过实际数据（流式占位），也可能因尾部附加 chunk 而偏小；
        # 取两者较小值始终是安全的一侧。
        usable = min(declared, available)
    bytes_per_frame = channels * width
    frames = usable // bytes_per_frame
    if frames <= 0:
        return None
    return frames / float(rate)


def repair_streaming_wav_header(path: Path | str) -> bool:
    """就地修正流式 WAV 占位的 ``data`` 长度字段。

    仅当**声明长度超过文件实际可用字节数**时才改写（这正是流式占位的
    特征）；正常 WAV 一律不动。返回是否发生了修正。
    """
    target = Path(path)
    try:
        file_size = target.stat().st_size
    except OSError:
        return False
    if file_size <= 0:
        return False

    try:
        with target.open("r+b") as fh:
            located = _locate_data_chunk(fh, file_size)
            if located is None:
                return False
            data_offset, available, declared = located
            if declared in _PLACEHOLDER_SIZES or declared <= available:
                return False
            fh.seek(data_offset - 4)
            fh.write(struct.pack("<I", available))
            fh.flush()
    except OSError:
        logger.warning("修正 WAV 头失败：%s", target)
        return False

    logger.info(
        "已修正流式 WAV 占位长度：%s（声明 %d 字节 → 实际 %d 字节）",
        target.name, declared, available,
    )
    return True
