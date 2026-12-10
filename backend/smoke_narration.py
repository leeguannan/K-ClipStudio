"""AI 解说混剪（``creation_mode == "narration"``）自检。

三层验证：

1. **纯函数层（离线）**：``normalize_segments`` / ``compute_narration_window`` /
   ``remap_subtitles_for_segments`` / ``build_fallback_segments`` 的数学精确性；
2. **规划层（Mock HTTP，不联网）**：百炼返回合法分镜 → 归一化落库；返回垃圾 →
   确定性兜底，**绝不抛错卡死流水线**；
3. **执行层（真 ffmpeg，不联网）**：ffmpeg 生成 8 秒测试源片 → 塞入 1 条假 TTS
   WAV → ``NarrationAssembler.assemble`` 拼出 ``narrated_source.mp4``，校验
   时长、音轨存在、重映射字幕写进 ASS 成功。

用法::

    cd backend && .venv/bin/python smoke_narration.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from app.schemas import NarrationSegment, SubtitleItem, SubtitleStyleConfig  # noqa: E402
from app.workers import narrator as narrator_mod  # noqa: E402
from app.workers.ass_builder import ASSBuilder  # noqa: E402
from app.workers.narrator import (  # noqa: E402
    MAX_NARRATION_SPEED,
    MIN_NARRATION_SPEED,
    MIN_SEGMENT_SECONDS,
    NarrationAssembler,
    NarrationPlanner,
    build_fallback_segments,
    compute_narration_window,
    normalize_segments,
    remap_subtitles_for_segments,
)

FAILED: list[str] = []

FAKE_KEY = "sk-ws-FAKEKEY0123456789abcdef"
FAKE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


def sub(idx: int, start: float, end: float, ko: str = "原文", zh: str = "中文") -> SubtitleItem:
    return SubtitleItem(id=idx, start=start, end=end, ko=ko, zh=zh)


# ---- 纯函数层 -------------------------------------------------------------


def check_normalize_segments() -> None:
    """边界裁剪 / 重叠消解 / 空解说转 original / 兜底。"""
    segs = normalize_segments(
        [
            {"kind": "narration", "start": -5.0, "end": 10.0, "narration_text": "开场解说"},
            {"kind": "original", "start": 8.0, "end": 20.0},
            {"kind": "narration", "start": 19.0, "end": 30.0, "narration_text": "  "},
            {"kind": "narration", "start": 29.5, "end": 30.0, "narration_text": "太短"},
            {"kind": "unknown", "start": 30.0, "end": 40.0},
            {"kind": "narration", "start": "bad", "end": 50.0},
        ],
        40.0,
    )
    kinds = [s.kind for s in segs]
    starts = [s.start for s in segs]
    ends = [s.end for s in segs]

    check(
        "start 负数被钳到 0，end 超过总时长被钳到 duration",
        segs[0].start == 0.0 and all(e <= 40.0 for e in ends),
        f"starts={starts} ends={ends}",
    )
    check(
        "相邻重叠被消解（后段 start 推到前段 end）",
        all(
            segs[i].start >= segs[i - 1].end - 1e-6 for i in range(1, len(segs))
        ),
        f"{[(s.start, s.end) for s in segs]}",
    )
    check(
        "空解说词的 narration 段自动转 original",
        "narration" not in kinds[2:4] and kinds[0] == "narration",
        f"kinds={kinds}",
    )
    check(
        "过短碎段（<0.8s）被丢弃",
        all(s.end - s.start >= MIN_SEGMENT_SECONDS - 1e-6 for s in segs),
        f"lens={[round(s.end - s.start, 3) for s in segs]}",
    )
    check(
        "未知 kind 归一为 original",
        all(s.kind in ("narration", "original") for s in segs),
        f"kinds={kinds}",
    )
    check(
        "id 从 0 连续编号",
        [s.id for s in segs] == list(range(len(segs))),
        f"ids={[s.id for s in segs]}",
    )

    # 全空 → 确定性兜底为整片原声
    fallback = normalize_segments([], 30.0)
    check(
        "模型返回空列表时兜底为整片原声",
        len(fallback) == 1
        and fallback[0].kind == "original"
        and fallback[0].start == 0.0
        and fallback[0].end == 30.0,
        str([(s.kind, s.start, s.end) for s in fallback]),
    )

    # 总时长为 0 → 返回空列表（不产生非法分镜）
    check(
        "总时长为 0 时返回空列表",
        normalize_segments([{"kind": "original", "start": 0, "end": 5}], 0.0) == [],
    )


def check_compute_narration_window() -> None:
    """窗口与倍速的数学精确性（方案 A 的核心）。"""
    subs = [sub(0, 0.5, 2.5, ko="a", zh="甲"), sub(1, 5.0, 7.0, ko="b", zh="乙")]

    # 情况 A：源片比 TTS 长 → 窗口 = tts * max_speed，speed = window_len / tts
    win = compute_narration_window(0.0, 10.0, 4.0, subs)
    expected_len = 4.0 * MAX_NARRATION_SPEED
    check(
        "源片较长时窗口长度 = tts_dur * max_speed",
        abs((win.end - win.start) - expected_len) < 1e-3,
        f"len={round(win.end - win.start, 4)} expected={expected_len}",
    )
    check(
        "倍速 = 窗口长度 / tts_dur（落在 (1, max_speed]）",
        abs(win.speed - expected_len / 4.0) < 1e-6
        and 1.0 < win.speed <= MAX_NARRATION_SPEED,
        f"speed={win.speed}",
    )
    check(
        "成片时长严格等于 TTS 时长（画音等长）",
        abs(win.output_duration - 4.0) < 1e-3,
        f"out={round(win.output_duration, 4)}",
    )
    check(
        "窗口优先覆盖区间内第一条字幕（不裁掉开头台词）",
        win.start <= subs[0].start and win.end >= subs[0].end,
        f"window=({win.start}, {win.end})",
    )

    # 情况 B：源片比 TTS 短 → 放慢到 min_speed，其余用尾帧补齐
    short = compute_narration_window(0.0, 1.0, 4.0, subs)
    check(
        "源片较短时倍速不低于 min_speed",
        abs(short.speed - MIN_NARRATION_SPEED) < 1e-6,
        f"speed={short.speed}",
    )
    check(
        "源片较短时用尾帧补齐，画音仍绝对等长",
        abs(short.output_duration + short.pad_duration - 4.0) < 1e-3
        and short.pad_duration > 0,
        f"out={round(short.output_duration, 4)} pad={short.pad_duration}",
    )

    # 情况 C：窗口顶到区间末尾 → 倍速回退但仍等长
    tail = compute_narration_window(0.0, 10.0, 8.0, [])
    check(
        "窗口不足整段时倍速回退且成片仍等于 TTS 时长",
        abs(tail.output_duration - 8.0) < 1e-3 and tail.speed >= 1.0,
        f"window=({tail.start}, {tail.end}) speed={tail.speed} out={tail.output_duration}",
    )

    # 情况 D：非法输入不崩
    zero = compute_narration_window(5.0, 5.0, 3.0, [])
    check(
        "零长度区间不崩且给出补齐量",
        zero.source_duration == 0.0 and zero.pad_duration == 3.0,
        f"pad={zero.pad_duration}",
    )


def check_remap_subtitles() -> None:
    """方案 A 的字幕重映射：倍速裁剪后字幕精确落在成片秒数。"""
    subs = [
        sub(0, 1.0, 3.0, ko="a", zh="甲"),
        sub(1, 8.0, 12.0, ko="b", zh="乙"),
        sub(2, 10.5, 12.0, ko="c", zh="丙"),
        sub(3, 20.0, 22.0, ko="d", zh="丁"),
    ]
    mappings = [
        {"src_start": 0.0, "src_end": 10.0, "out_start": 0.0, "speed": 2.0},
        {"src_start": 10.0, "src_end": 20.0, "out_start": 5.0, "speed": 1.0},
    ]
    out = remap_subtitles_for_segments(subs, mappings)
    pairs = [(s.start, s.end, s.zh) for s in out]

    check(
        "倍速 2.0 时字幕时间被精确压缩一半",
        (0.5, 1.5, "甲") in pairs,
        str(pairs),
    )
    check(
        "跨越窗口边界的字幕按交叠裁剪（前窗一半 + 后窗一半）",
        (4.0, 5.0, "乙") in pairs and (5.0, 7.0, "乙") in pairs,
        str(pairs),
    )
    check(
        "完整落在后一窗口内的字幕被保留并加上 out_start 偏移",
        (5.5, 7.0, "丙") in pairs,
        str(pairs),
    )
    check(
        "完全落在所有窗口外的字幕被丢弃",
        all(s.zh != "丁" for s in out),
        str(pairs),
    )
    check(
        "out_start 偏移正确（第二段从成片 5.0 秒起）",
        any(s.start >= 5.0 for s in out),
        str(pairs),
    )
    check(
        "结果按 new_start 排序并连续编号",
        [s.id for s in out] == list(range(len(out)))
        and all(
            out[i].start <= out[i + 1].start + 1e-9 for i in range(len(out) - 1)
        ),
        f"ids={[s.id for s in out]} starts={[s.start for s in out]}",
    )
    check(
        "原片原文 ko 与中文字幕内容保留",
        all(s.ko for s in out),
        str([(s.ko, s.zh) for s in out]),
    )


def check_fallback_segments() -> None:
    """模型不可用时的确定性兜底分镜。"""
    subs = [sub(0, 0.0, 5.0), sub(1, 5.0, 10.0)]
    fallback = build_fallback_segments(subs, 12.0)
    check(
        "兜底分镜按字幕时间轴切出全 original 段",
        fallback
        and all(s.kind == "original" for s in fallback)
        and fallback[0].start == 0.0
        and fallback[-1].end == 12.0,
        str([(s.kind, s.start, s.end) for s in fallback]),
    )


# ---- 规划层（Mock HTTP） --------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class _patched_post:
    """把 ``httpx.AsyncClient.post`` 临时换成 mock（上下文管理器）。"""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self._original: Any = None
        self.calls: list[dict[str, Any]] = []

    def __enter__(self) -> list[dict[str, Any]]:
        self._original = httpx.AsyncClient.post
        responses = self._responses
        calls = self.calls

        async def fake_post(self, url, json=None, headers=None, **kw):  # noqa: ANN001
            calls.append({"url": url, "payload": json or {}, "headers": headers or {}})
            return responses.pop(0)

        httpx.AsyncClient.post = fake_post  # type: ignore[method-assign]
        return calls

    def __exit__(self, *exc: Any) -> None:
        httpx.AsyncClient.post = self._original  # type: ignore[method-assign]


def _chat(content: str) -> _FakeResponse:
    body = {"choices": [{"message": {"content": content}}]}
    return _FakeResponse(200, json.dumps(body, ensure_ascii=False))


async def check_planner() -> None:
    planner = NarrationPlanner(
        model="qwen-plus", base_url=FAKE_BASE_URL, api_key=FAKE_KEY
    )
    payload = {
        "segments": [
            {
                "kind": "narration",
                "start": 0.0,
                "end": 20.0,
                "narration_text": "开场这段太炸了",
                "reason": "片名花字",
            },
            {
                "kind": "original",
                "start": 18.0,
                "end": 30.0,
                "narration_text": "",
                "reason": "爆笑接梗",
            },
        ]
    }
    calls: list[dict[str, Any]] = []
    with _patched_post([_chat(json.dumps(payload, ensure_ascii=False))]) as mock_calls:
        calls = mock_calls
        segs = await planner.plan(
            [sub(0, 1.0, 2.0), sub(1, 21.0, 22.0)], duration=60.0
        )
    check(
        "规划请求打到 {base_url}/chat/completions",
        calls and calls[0]["url"] == f"{FAKE_BASE_URL}/chat/completions",
        calls[0]["url"] if calls else "无请求",
    )
    check(
        "规划结果按归一化规则处理（重叠消解 + 连续 id）",
        len(segs) == 2
        and segs[0].start == 0.0
        and segs[1].start >= segs[0].end
        and [s.id for s in segs] == [0, 1],
        str([(s.kind, s.start, s.end) for s in segs]),
    )
    check(
        "解说词与选段理由被保留",
        segs[0].narration_text == "开场这段太炸了" and segs[0].reason == "片名花字",
        f"{segs[0].narration_text}/{segs[0].reason}",
    )

    # 模型返回垃圾 → 确定性兜底，不抛错
    planner2 = NarrationPlanner(
        model="qwen-plus", base_url=FAKE_BASE_URL, api_key=FAKE_KEY
    )
    with _patched_post([_chat("这不是 JSON")]):
        segs2 = await planner2.plan([sub(0, 0.0, 8.0)], duration=30.0)
    check(
        "模型输出非法时不抛错且返回兜底分镜",
        segs2 and all(s.kind == "original" for s in segs2),
        str([(s.kind, s.start, s.end) for s in segs2]),
    )

    # 模型 500 → 仍然兜底
    backoff = narrator_mod._RETRY_BACKOFF_SECONDS
    narrator_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.02, 0.04)
    try:
        planner3 = NarrationPlanner(
            model="qwen-plus",
            base_url=FAKE_BASE_URL,
            api_key=FAKE_KEY,
            max_retries=0,
        )
        with _patched_post([_FakeResponse(500, "boom")]):
            segs3 = await planner3.plan([sub(0, 0.0, 8.0)], duration=30.0)
        check(
            "模型服务异常时不抛错且返回兜底分镜",
            segs3 and all(s.kind == "original" for s in segs3),
            str([(s.kind, s.start, s.end) for s in segs3]),
        )
    finally:
        narrator_mod._RETRY_BACKOFF_SECONDS = backoff


# ---- 执行层（真 ffmpeg） --------------------------------------------------


def _ffmpeg_bin() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in narrator_mod._FFMPEG_CANDIDATE_PATHS:
        if Path(candidate).exists():
            return candidate
    return None


def _make_source(path: Path, seconds: int, with_audio: bool) -> bool:
    """生成测试源片。"""
    ffmpeg = _ffmpeg_bin()
    if ffmpeg is None:
        return False
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=30:duration={seconds}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode == 0 and path.is_file() and path.stat().st_size > 0


def _make_tts_wav(path: Path, seconds: float) -> bool:
    """生成一段假的 TTS WAV（单声道 24kHz），用于执行层测试。"""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x00" * int(24000 * seconds))
    return path.is_file()


def _probe(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        sibling = Path(_ffmpeg_bin() or "").with_name("ffprobe")
        ffprobe = str(sibling) if sibling.is_file() else None
    if ffprobe is None:
        return {}
    proc = subprocess.run(
        [
            ffprobe, "-v", "error", "-print_format", "json",
            "-show_streams", "-show_format", str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}


async def check_assembler() -> None:
    """真 ffmpeg 端到端：源片 → 混剪 → 字幕重映射 → ASS。"""
    if _ffmpeg_bin() is None:
        check("执行层端到端（需要 ffmpeg）", False, "未找到 ffmpeg，跳过")
        return

    with tempfile.TemporaryDirectory(prefix="kclip_narr_") as tmpdir:
        tmp = Path(tmpdir)
        source = tmp / "source.mp4"
        if not _make_source(source, 8, True):
            check("执行层端到端（需要 ffmpeg）", False, "测试源片生成失败")
            return

        tts_wav = tmp / "tts.wav"
        _make_tts_wav(tts_wav, 2.0)

        segments = [
            NarrationSegment(
                id=0, kind="original", start=0.0, end=2.0,
                narration_text="", reason="开场原声",
            ),
            NarrationSegment(
                id=1, kind="narration", start=2.0, end=8.0,
                narration_text="这段是全片高能瞬间", reason="爆笑点",
            ),
        ]
        subtitles = [
            sub(0, 0.5, 1.5, ko="가", zh="开场白"),
            sub(1, 3.0, 4.0, ko="나", zh="核心台词"),
            sub(2, 5.0, 6.0, ko="다", zh="笑点"),
        ]

        output = tmp / "narrated_source.mp4"
        assembler = NarrationAssembler()
        progress_log: list[tuple[float, str]] = []
        result = await assembler.assemble(
            source,
            segments,
            subtitles,
            output,
            tts_paths={1: tts_wav},
            temp_dir=tmp / "_work",
            on_progress=lambda pct, msg: progress_log.append((float(pct), str(msg))),
        )

        check(
            "混剪产出 narrated_source.mp4",
            output.is_file() and output.stat().st_size > 0,
            f"{output.stat().st_size if output.is_file() else 0} bytes",
        )
        percents = [p for p, _ in progress_log]
        check(
            "混剪进度单调不减（不会出现进度倒退）",
            bool(percents)
            and all(b >= a - 1e-6 for a, b in zip(percents, percents[1:])),
            f"percents={[round(p, 1) for p in percents]}",
        )
        check(
            "混剪进度回调覆盖到 90%（混剪完成）",
            bool(percents) and max(percents) >= 90.0,
            f"max={max(percents) if percents else None}",
        )
        messages = [m for _, m in progress_log]
        check(
            "同一片段内有多次进度回调（段内细分可见）",
            any(
                messages[i] == messages[i + 1]
                for i in range(len(messages) - 1)
            ),
            f"messages={messages}",
        )
        info = _probe(output)
        streams = info.get("streams") or []
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        has_video = any(s.get("codec_type") == "video" for s in streams)
        check("混剪产出同时含视频流与音轨", has_audio and has_video,
              f"video={has_video} audio={has_audio}")

        # 原声段 2.0s + 旁白段严格等于 TTS 时长 2.0s → 总长约 4.0s
        actual = float(info.get("format", {}).get("duration") or 0.0)
        check(
            "成片总时长 = 原声段 + TTS 时长（约 4.0s）",
            abs(actual - 4.0) < 0.4,
            f"duration={actual:.3f}s",
        )
        check(
            "assemble 返回的重映射字幕非空且按时间排序",
            result.subtitles
            and all(
                result.subtitles[i].start <= result.subtitles[i + 1].start + 1e-9
                for i in range(len(result.subtitles) - 1)
            ),
            str([(s.start, s.end, s.zh) for s in result.subtitles]),
        )
        check(
            "重映射字幕保留了原片中文内容",
            all(s.zh for s in result.subtitles),
            str([s.zh for s in result.subtitles]),
        )
        check(
            "混剪临时片段目录已清理",
            not (tmp / "_work" / "_narrated_pieces").exists(),
        )

        # 字幕写进 ASS
        ass_path = tmp / "narrated.ass"
        builder = ASSBuilder()
        builder.build(
            result.subtitles,
            SubtitleStyleConfig(),
            "portrait_1080p",
            ass_path,
        )
        ass_text = ass_path.read_text(encoding="utf-8-sig")
        check(
            "重映射字幕成功写入 ASS",
            ass_path.is_file() and "Dialogue:" in ass_text,
            f"{len(ass_text)} chars",
        )
        check(
            "ASS 内含中文台词",
            "开场白" in ass_text or "核心台词" in ass_text,
            ass_text.splitlines()[-1][:60] if ass_text else "",
        )

        # 无音轨源片：仍然产出带音轨的混剪（静音轨兜底）
        silent_source = tmp / "silent.mp4"
        if _make_source(silent_source, 6, False):
            silent_out = tmp / "silent_out.mp4"
            silent_segments = [
                NarrationSegment(
                    id=0, kind="narration", start=0.0, end=6.0,
                    narration_text="没有原声的素材", reason="兜底",
                )
            ]
            result2 = await assembler.assemble(
                silent_source,
                silent_segments,
                [sub(0, 1.0, 2.0, ko="x", zh="测试")],
                silent_out,
                tts_paths={0: tts_wav},
                temp_dir=tmp / "_work2",
            )
            info2 = _probe(silent_out)
            streams2 = info2.get("streams") or []
            check(
                "无音轨源片也能产出带音轨的混剪",
                any(s.get("codec_type") == "audio" for s in streams2)
                and result2.duration > 0,
                f"duration={result2.duration:.3f}s",
            )


async def check_db_roundtrip() -> None:
    """落库往返：制作模式 / 音色 / 分镜脚本的持久化与旧库兼容。"""
    from app.db import Database

    with tempfile.TemporaryDirectory(prefix="kclip_narr_db_") as tmpdir:
        db_path = Path(tmpdir) / "tasks.db"
        db = Database(db_path)
        await db.connect()
        try:
            task = await db.create_task(
                task_id="task-narration",
                source_url="https://example.com/clip.mp4",
                workdir=str(Path(tmpdir) / "work"),
                cookies_path=None,
                creation_mode="narration",
                tts_voice="Moon",
            )
            check(
                "解说任务落库：creation_mode / tts_voice 正确",
                task.creation_mode == "narration" and task.tts_voice == "Moon",
                f"{task.creation_mode}/{task.tts_voice}",
            )
            check(
                "新任务 narration_segments 默认为空列表",
                task.narration_segments == [],
                str(task.narration_segments),
            )

            await db.update_task(
                task.id,
                narration_segments=[
                    {
                        "id": 0,
                        "kind": "narration",
                        "start": 0.0,
                        "end": 12.0,
                        "narration_text": "开场解说",
                        "reason": "片名",
                    },
                    {
                        "id": 1,
                        "kind": "original",
                        "start": 12.0,
                        "end": 20.0,
                        "narration_text": "",
                        "reason": "爆笑",
                    },
                ],
            )
            refreshed = await db.get_task(task.id)
            segs = refreshed.narration_segments if refreshed else []
            check(
                "解说分镜脚本落库后能读回（类型 / 内容完整）",
                len(segs) == 2
                and segs[0].kind == "narration"
                and segs[0].narration_text == "开场解说"
                and segs[1].kind == "original",
                str([(s.kind, s.narration_text) for s in segs]),
            )

            legacy = await db.create_task(
                task_id="task-legacy",
                source_url="https://example.com/legacy.mp4",
                workdir=str(Path(tmpdir) / "work"),
                cookies_path=None,
            )
            check(
                "未指定制作模式时默认 subtitle（旧任务行为不变）",
                legacy.creation_mode == "subtitle" and legacy.tts_voice == "Vivian",
                f"{legacy.creation_mode}/{legacy.tts_voice}",
            )

            bad = await db.create_task(
                task_id="task-bad",
                source_url="https://example.com/bad.mp4",
                workdir=str(Path(tmpdir) / "work"),
                cookies_path=None,
                creation_mode="hacker_mode",
                tts_voice="   ",
            )
            check(
                "非法制作模式回落 subtitle，空白音色回落 Vivian",
                bad.creation_mode == "subtitle" and bad.tts_voice == "Vivian",
                f"{bad.creation_mode}/{bad.tts_voice}",
            )
        finally:
            await db.close()


async def main() -> int:
    check_normalize_segments()
    check_compute_narration_window()
    check_remap_subtitles()
    check_fallback_segments()
    await check_planner()
    await check_db_roundtrip()
    await check_assembler()
    print()
    if FAILED:
        print(f"SMOKE FAILED —— {len(FAILED)} 项未通过: {FAILED}")
        return 1
    print("NARRATION SMOKE OK —— 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
