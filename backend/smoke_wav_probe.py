"""WAV 时长可信探测（``app.workers.wav_probe``）与旁白时长护栏自检。

回归背景
----
百炼 ``qwen3-tts-flash`` 返回的是**流式 WAV**：RIFF 头里 ``data`` chunk 的
长度字段是占位值（``0x7fffff9b``）。标准库 :mod:`wave` 无条件采信它，把
6.24 秒的旁白读成 44739 秒；下游据此把画面 ``tpad`` 成 12.4 小时，渲染任务
永远跑不完（线上真实故障）。

本脚本离线构造两种 WAV（正常头 / 占位头），验证：

1. ``wave`` 读占位头会给出虚高时长（**复现根因**）；
2. ``probe_wav_duration`` 对两种头都返回真实时长；
3. ``repair_streaming_wav_header`` 就地修正占位长度；
4. ``TTS._ensure_standard_wav`` 落盘产物的时长与头都正确（下游拿到的就是对的）；
5. ``narrator._wav_duration`` 走同一口径；``compute_narration_window`` 的
   超长护栏生效（直接中止，而不是 pad 成超长片段）。

用法::

    cd backend && .venv/bin/python smoke_wav_probe.py
"""

from __future__ import annotations

import asyncio
import shutil
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.schemas import NarrationSegment, SubtitleItem  # noqa: E402
from app.workers.narrator import (  # noqa: E402
    MAX_NARRATION_AUDIO_SECONDS,
    NarrationAssembler,
    NarrationError,
    compute_narration_window,
)
from app.workers.tts import BailianTTS  # noqa: E402
from app.workers.wav_probe import (  # noqa: E402
    probe_wav_duration,
    repair_streaming_wav_header,
)

FAILED: list[str] = []

SAMPLE_RATE = 24000
CHANNELS = 1
SAMPLE_WIDTH = 2
DURATION_SECONDS = 2.0
# 百炼流式 WAV 头里的占位长度（线上实测值）
PLACEHOLDER_SIZE = 0x7FFFFF9B


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


def _write_wav(path: Path, seconds: float = DURATION_SECONDS) -> int:
    """写一个标准 24kHz/单声道/16bit 的静音 WAV，返回帧数。"""
    frames = int(SAMPLE_RATE * seconds)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"\x00" * frames * CHANNELS * SAMPLE_WIDTH)
    return frames


def _make_placeholder_header(path: Path, placeholder: int = PLACEHOLDER_SIZE) -> int:
    """把 WAV 头里 ``data`` chunk 的长度改成占位值，返回被改写的字段偏移。"""
    raw = bytearray(path.read_bytes())
    idx = raw.find(b"data")
    if idx < 0:
        raise RuntimeError("WAV 里找不到 data chunk")
    struct.pack_into("<I", raw, idx + 4, placeholder)
    path.write_bytes(bytes(raw))
    return idx + 4


def check_probe_normal(tmp: Path) -> None:
    """正常 WAV：可信口径与标准库口径一致。"""
    path = tmp / "normal.wav"
    frames = _write_wav(path)
    duration = probe_wav_duration(path)
    check(
        "正常 WAV 的可信时长 = 实际时长",
        duration is not None and abs(duration - DURATION_SECONDS) < 1e-3,
        f"duration={duration}",
    )
    with wave.open(str(path), "rb") as wf:
        check(
            "正常 WAV 的标准库时长同样正确（对照组）",
            abs(wf.getnframes() / wf.getframerate() - DURATION_SECONDS) < 1e-3,
            f"frames={wf.getnframes()}",
        )
    check(
        "可信口径与文件实际帧数一致",
        duration is not None and abs(duration * SAMPLE_RATE - frames) < 1.0,
        f"frames={frames}",
    )


def check_placeholder_regression(tmp: Path) -> None:
    """占位头：复现根因，并验证可信口径给出真实时长。"""
    path = tmp / "placeholder.wav"
    _write_wav(path)
    _make_placeholder_header(path)

    # 1) 复现根因：标准库把占位长度当真。
    with wave.open(str(path), "rb") as wf:
        bogus = wf.getnframes() / wf.getframerate()
    check(
        "复现根因：标准库 wave 把占位头读成虚高时长",
        bogus > 40000.0,
        f"wave 读出 {round(bogus, 1)}s（真实 {DURATION_SECONDS}s）",
    )

    # 2) 可信口径：按文件实际字节数算。
    duration = probe_wav_duration(path)
    check(
        "可信口径对占位头返回真实时长",
        duration is not None and abs(duration - DURATION_SECONDS) < 1e-3,
        f"duration={duration}",
    )

    # 3) 就地修正占位长度后，标准库也能读对。
    changed = repair_streaming_wav_header(path)
    with wave.open(str(path), "rb") as wf:
        repaired = wf.getnframes() / wf.getframerate()
    check(
        "repair_streaming_wav_header 就地修正占位长度",
        changed and abs(repaired - DURATION_SECONDS) < 1e-3,
        f"changed={changed} repaired={round(repaired, 3)}s",
    )
    check(
        "正常 WAV 不会被无谓改写",
        not repair_streaming_wav_header(tmp / "normal.wav"),
        "幂等",
    )


def check_tts_pipeline(tmp: Path) -> None:
    """``_ensure_standard_wav`` 落盘产物必须时长正确、头可被标准库读取。"""
    src = tmp / "tts_src.wav"
    dst = tmp / "tts_dst.wav"
    _write_wav(src)
    _make_placeholder_header(src)

    tts = BailianTTS()
    duration = tts._ensure_standard_wav(src, dst)
    check(
        "_ensure_standard_wav 返回真实时长（占位头输入）",
        abs(duration - DURATION_SECONDS) < 1e-3,
        f"duration={duration}",
    )
    check("产物文件已生成", dst.is_file() and dst.stat().st_size > 0)
    with wave.open(str(dst), "rb") as wf:
        out_dur = wf.getnframes() / wf.getframerate()
    check(
        "产物 WAV 头可被标准库正确读取",
        abs(out_dur - DURATION_SECONDS) < 1e-3,
        f"wave 读出 {round(out_dur, 3)}s",
    )


async def check_narrator_duration(tmp: Path) -> None:
    """narrator 侧时长口径必须与 TTS 侧一致（单一真源）。"""
    path = tmp / "narrator_probe.wav"
    _write_wav(path, seconds=6.24)
    _make_placeholder_header(path)

    assembler = NarrationAssembler()
    duration = await assembler._wav_duration(path)
    check(
        "narrator._wav_duration 对占位头返回真实时长",
        abs(duration - 6.24) < 0.05,
        f"duration={round(duration, 3)}",
    )


def check_guardrails() -> None:
    """时长护栏：异常超长直接中止，正常值不受影响。"""
    try:
        compute_narration_window(0.0, 12.5, 44739.0, [])
        raised = False
    except NarrationError as exc:
        raised = True
        detail = str(exc)
    check("超长旁白时长被护栏拦下（不再 pad 成 12 小时）", raised, detail if raised else "")

    try:
        compute_narration_window(0.0, 12.5, 0.0, [])
        raised_zero = False
    except NarrationError:
        raised_zero = True
    check("零时长旁白被护栏拦下", raised_zero)

    normal = compute_narration_window(0.0, 12.5, 6.24, [])
    check(
        "正常旁白时长不受护栏影响",
        abs(normal.output_duration - 6.24) < 1e-3,
        f"out={round(normal.output_duration, 3)} speed={normal.speed}",
    )
    check(
        "护栏上限为可配置的 600 秒",
        MAX_NARRATION_AUDIO_SECONDS == 600.0,
        f"limit={MAX_NARRATION_AUDIO_SECONDS}",
    )


def _ffmpeg_bin() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ):
        if Path(candidate).exists():
            return candidate
    return None


async def check_end_to_end_assemble(tmp: Path) -> None:
    """端到端：占位头 TTS → 真 ffmpeg 混剪 → 成片时长必须正常。

    修复前：TTS 时长被读成 44739 秒，画面被 ``tpad`` 成 12.4 小时，渲染
    永远跑不完；修复后成片时长 = 原声段 + 真实 TTS 时长。
    """
    ffmpeg = _ffmpeg_bin()
    if ffmpeg is None:
        check("端到端混剪（需要 ffmpeg）", False, "未找到 ffmpeg，跳过")
        return

    source = tmp / "e2e_source.mp4"
    proc = subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=8",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=8",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(source),
        ],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0 or not source.is_file():
        check("端到端混剪（需要 ffmpeg）", False, f"源片生成失败：{(proc.stderr or '')[-200:]}")
        return

    tts_wav = tmp / "e2e_tts.wav"
    _write_wav(tts_wav, seconds=2.0)
    _make_placeholder_header(tts_wav)

    segments = [
        NarrationSegment(id=0, kind="original", start=0.0, end=2.0,
                         narration_text="", reason="原声段"),
        NarrationSegment(id=1, kind="narration", start=2.0, end=8.0,
                         narration_text="这段是全片高能瞬间", reason="解说段"),
    ]
    subtitles = [SubtitleItem(id=0, start=0.5, end=1.5, ko="가", zh="开场白")]
    output = tmp / "e2e_narrated.mp4"

    assembler = NarrationAssembler()
    progress_log: list[tuple[float, str]] = []
    result = await assembler.assemble(
        source,
        segments,
        subtitles,
        output,
        tts_paths={1: tts_wav},
        temp_dir=tmp / "_e2e_work",
        on_progress=lambda pct, msg: progress_log.append((float(pct), str(msg))),
    )

    check(
        "占位头 TTS 参与混剪后成片时长正常（原声 2s + 旁白 2s）",
        abs(result.duration - 4.0) < 0.4,
        f"duration={round(result.duration, 3)}s",
    )
    check(
        "成片没有被撑成超长片段（历史故障是 12.4 小时）",
        result.duration < 60.0,
        f"duration={round(result.duration, 3)}s",
    )
    check(
        "混剪产物真实落盘",
        output.is_file() and output.stat().st_size > 0,
        f"{output.stat().st_size if output.is_file() else 0} bytes",
    )
    percents = [p for p, _ in progress_log]
    check(
        "混剪进度单调不减",
        bool(percents)
        and all(b >= a - 1e-6 for a, b in zip(percents, percents[1:])),
        f"percents={[round(p, 1) for p in percents]}",
    )


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="kclip-wav-probe-") as raw_dir:
        tmp = Path(raw_dir)
        check_probe_normal(tmp)
        check_placeholder_regression(tmp)
        check_tts_pipeline(tmp)
        await check_narrator_duration(tmp)
        await check_end_to_end_assemble(tmp)
    check_guardrails()
    print()
    if FAILED:
        print(f"SMOKE FAILED —— {len(FAILED)} 项未通过: {FAILED}")
        return 1
    print("WAV PROBE SMOKE OK —— 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
