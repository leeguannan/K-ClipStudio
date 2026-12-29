"""v3.13.2 回归：翻译失败可见 / 变速 ASS 对齐 / 整句切分。

用法::

    cd backend && .venv/bin/python smoke_v3132_regressions.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

TMP = Path(tempfile.mkdtemp(prefix="kclip-v3132-smoke-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "v3132.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILED.append(name)


def _sub_dicts() -> list[dict[str, Any]]:
    return [
        {"id": 0, "start": 0.0, "end": 1.0, "ko": "안녕", "zh": ""},
        {"id": 1, "start": 1.0, "end": 2.5, "ko": "반가워", "zh": ""},
    ]


async def test_pass2_json_mode_and_error() -> None:
    from app.schemas import SubtitleItem
    from app.workers.translator import SubtitleTranslator

    tr = SubtitleTranslator(
        api_key="sk-secret-123",
        base_url="http://127.0.0.1:9",
        model="qwen-test-model",
        max_retries=0,
    )
    payloads: list[dict[str, Any]] = []

    async def fake_request(client_arg: Any, payload: dict[str, Any]) -> str:
        payloads.append(dict(payload))
        return json.dumps(
            {"translations": [{"id": 0, "clean_src": "안녕", "zh": "你好"}]},
            ensure_ascii=False,
        )

    tr._request_chat = fake_request  # type: ignore[assignment]
    batch = [SubtitleItem(id=0, start=0.0, end=1.0, ko="안녕", zh="")]

    saved_mode = os.environ.pop("KCLIP_LLM_JSON_MODE", None)
    try:
        mapping = await tr._translate_batch(
            client=None, batch=batch, context=[], lookahead=[],
            glossary={}, show_brief="", scene_notes=[], source_language="ko",
        )
        check(
            "Pass 2 默认不再发送 response_format=json_object",
            "response_format" not in payloads[0],
            f"keys={sorted(payloads[0])}",
        )
        check(
            "Pass 2 默认请求仍能正常解析译文",
            mapping.get(0) == "你好",
            f"mapping={mapping}",
        )
        tr2 = SubtitleTranslator(
            api_key="sk-secret-123",
            base_url="http://127.0.0.1:9",
            model="qwen-test-model",
            max_retries=0,
        )
        tr2._request_chat = fake_request  # type: ignore[assignment]
        os.environ["KCLIP_LLM_JSON_MODE"] = "1"
        await tr2._translate_batch(
            client=None, batch=batch, context=[], lookahead=[],
            glossary={}, show_brief="", scene_notes=[], source_language="ko",
        )
        check(
            "Pass 2 仅当 KCLIP_LLM_JSON_MODE=1 时发送 response_format=json_object",
            payloads[1].get("response_format") == {"type": "json_object"},
            f"response_format={payloads[1].get('response_format')}",
        )
    finally:
        if saved_mode is None:
            os.environ.pop("KCLIP_LLM_JSON_MODE", None)
        else:
            os.environ["KCLIP_LLM_JSON_MODE"] = saved_mode

    async def broken_request(client_arg: Any, payload: dict[str, Any]) -> str:
        raise ValueError("bad json near sk-secret-123")

    tr3 = SubtitleTranslator(
        api_key="sk-secret-123",
        base_url="http://127.0.0.1:9",
        model="qwen-test-model",
        max_retries=0,
    )
    tr3._request_chat = broken_request  # type: ignore[assignment]
    mapping3 = await tr3._translate_batch(
        client=None, batch=batch, context=[], lookahead=[],
        glossary={}, show_brief="", scene_notes=[], source_language="ko",
    )
    err = tr3.last_batch_error
    check(
        "Pass 2 异常写入 last_batch_error：含异常类型、脱敏摘要与模型名",
        mapping3 == {}
        and "ValueError:" in err
        and "bad json" in err
        and "qwen-test-model" in err
        and "sk-secret-123" not in err,
        f"err={err!r}",
    )


class _FakeTranslator:
    text_model = "qwen-text-test"
    last_fallback_ids = [0]
    last_untranslated_ids = [0]
    last_batch_error = "ValueError: bad json (model=qwen-text-test)"
    last_visual_context: dict[str, Any] = {}

    async def translate(self, items: list[Any], **kwargs: Any) -> list[Any]:
        return [it.model_copy(update={"zh": it.ko}) for it in items]

    async def generate_publish_meta(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("skip publish meta in smoke")


async def test_translation_warning_propagates_error() -> None:
    from app import orchestrator as orch_mod
    from app.db import Database

    db = Database()
    await db.connect()
    orch = orch_mod.Orchestrator(db=db, downloader=None, workspace_root=TMP / "ws-trans")
    tid = "v3132-trans"
    workdir = TMP / "ws-trans" / "tasks" / tid
    workdir.mkdir(parents=True, exist_ok=True)
    await db.create_task(
        task_id=tid,
        source_url="https://example.invalid/v",
        workdir=str(workdir),
        cookies_path=None,
        auto_pipeline=False,
        pause_for_trim=False,
        source_language="ko",
        subtitle_source="asr",
    )
    await db.update_task(tid, subtitles=_sub_dicts())
    orch._translator = _FakeTranslator()  # type: ignore[assignment]
    published: list[str] = []
    orig_publish = orch._publish

    async def spy_publish(task_id: str, event_type: Any, message: str, data: Any = None) -> None:
        published.append(message)
        await orig_publish(task_id, event_type, message, data)

    orch._publish = spy_publish  # type: ignore[assignment]
    try:
        await orch._stage_translating(tid)
    finally:
        orch._publish = orig_publish  # type: ignore[assignment]
    task = await db.get_task(tid)
    assert task is not None
    warning = task.translation_warning or ""
    check(
        "翻译开始日志包含待译条数、源语种与文本模型",
        any("开始翻译：待译=2 条，源语种=ko，文本模型=qwen-text-test" in m for m in published),
        f"published={published}",
    )
    check(
        "last_batch_error 经 orchestration 拼入 translation_warning 并落库",
        "警告：1/2" in warning
        and "原因：" in warning
        and "ValueError: bad json" in warning
        and "qwen-text-test" in warning,
        f"warning={warning!r}",
    )
    await db.close()


class _FakeASR:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def transcribe_audio(
        self,
        audio_path: Any,
        workdir: Any,
        on_progress: Any = None,
        *,
        initial_prompt: Any = None,
        language: Any = None,
        vad_enabled: bool = True,
        demucs_enabled: bool = False,
    ) -> list[Any]:
        from app.schemas import SubtitleItem

        self.calls.append({"audio_path": audio_path, "language": language})
        return [SubtitleItem(id=0, start=0.0, end=2.0, ko="NEW LINE", zh="")]


async def test_asr_rerun_clears_checkpoints() -> None:
    from app import orchestrator as orch_mod
    from app.db import Database
    from app.schemas import TaskStatus

    db = Database()
    await db.connect()
    orch = orch_mod.Orchestrator(db=db, downloader=None, workspace_root=TMP / "ws-asr")
    tid = "v3132-asr"
    workdir = TMP / "ws-asr" / "tasks" / tid
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / orch_mod._ASR_INPUT_WAV).write_bytes(b"RIFF-fake-wav")
    await db.create_task(
        task_id=tid,
        source_url="https://example.invalid/v",
        workdir=str(workdir),
        cookies_path=None,
        auto_pipeline=False,
        pause_for_trim=False,
        source_language="ko",
        subtitle_source="asr",
    )
    await db.update_task(
        tid,
        status=TaskStatus.AWAITING_REVIEW,
        completed_stages=[
            TaskStatus.DOWNLOADING.value,
            TaskStatus.AUDIO_PROCESSING.value,
            TaskStatus.TRANSCRIBING.value,
            TaskStatus.TRANSLATING.value,
            TaskStatus.AWAITING_REVIEW.value,
        ],
        subtitles=[{"id": 0, "start": 0.0, "end": 1.0, "ko": "OLD", "zh": "旧"}],
        translation_warning="警告：1 条字幕未获得中文译文",
    )
    fake_asr = _FakeASR()
    orch._asr = fake_asr  # type: ignore[assignment]
    orig_resolve = orch_mod.resolve_asr_engine
    orch_mod.resolve_asr_engine = lambda: "mlx_whisper"  # type: ignore[assignment]
    try:
        await orch._stage_transcribing(tid)
    finally:
        orch_mod.resolve_asr_engine = orig_resolve  # type: ignore[assignment]
    task = await db.get_task(tid)
    assert task is not None
    stages = [s.value if hasattr(s, "value") else str(s) for s in task.completed_stages]
    check(
        "ASR 重跑：命中断点判定的下游阶段仍重新转写并写新字幕",
        len(fake_asr.calls) == 1 and [s.ko for s in task.subtitles] == ["NEW LINE"],
        f"calls={len(fake_asr.calls)} subs={[s.ko for s in task.subtitles]}",
    )
    check(
        "ASR 重跑：清除 TRANSLATING 与 AWAITING_REVIEW 断点，保留上游阶段",
        "TRANSLATING" not in stages
        and "AWAITING_REVIEW" not in stages
        and "TRANSCRIBING" in stages
        and "DOWNLOADING" in stages
        and "AUDIO_PROCESSING" in stages,
        f"stages={stages}",
    )
    check(
        "ASR 重跑：旧 translation_warning 被清空",
        (task.translation_warning or "") == "",
        repr(task.translation_warning),
    )
    check(
        "ASR 重跑：临时 asr_input.wav 在 finally 中已删除",
        not (workdir / orch_mod._ASR_INPUT_WAV).exists(),
    )
    await db.close()


class _FakeRenderer:
    def __init__(self) -> None:
        self.render_kwargs: dict[str, Any] | None = None

    async def render(self, **kwargs: Any) -> None:
        self.render_kwargs = kwargs

    async def render_cover(self, **kwargs: Any) -> None:
        return None


async def test_speed_scaled_ass_copy() -> None:
    from app import orchestrator as orch_mod
    from app.db import Database
    from app.schemas import EffectsConfig, RemixRecipe, TaskStatus

    db = Database()
    await db.connect()
    orch = orch_mod.Orchestrator(db=db, downloader=None, workspace_root=TMP / "ws-render")
    tid = "v3132-render"
    workdir = TMP / "ws-render" / "tasks" / tid
    workdir.mkdir(parents=True, exist_ok=True)
    source = workdir / "source.mp4"
    source.write_bytes(b"fake-video")
    recipe = RemixRecipe(effects=EffectsConfig(speed=1.2))
    await db.create_task(
        task_id=tid,
        source_url="https://example.invalid/v",
        workdir=str(workdir),
        cookies_path=None,
        auto_pipeline=False,
        pause_for_trim=False,
        source_language="ko",
        recipe=recipe,
    )
    await db.update_task(
        tid,
        status=TaskStatus.AWAITING_REVIEW,
        source_path=str(source),
        media_info={"duration": 10.0},
        subtitles=_sub_dicts(),
    )
    before = await db.get_task(tid)
    assert before is not None
    before_snapshot = [(s.id, s.start, s.end, s.ko, s.zh) for s in before.subtitles]

    captured: list[dict[str, Any]] = []
    orig_build = orch_mod.build_ass_file

    def fake_build_ass_file(subtitles: Any, style: Any, preset: Any, path: Any) -> None:
        captured.append({"items": subtitles, "style": style, "preset": preset, "path": path})

    orch_mod.build_ass_file = fake_build_ass_file  # type: ignore[assignment]
    fake_renderer = _FakeRenderer()
    orch._renderer = fake_renderer  # type: ignore[assignment]
    published: list[str] = []
    orig_publish = orch._publish

    async def spy_publish(task_id: str, event_type: Any, message: str, data: Any = None) -> None:
        published.append(message)
        await orig_publish(task_id, event_type, message, data)

    orch._publish = spy_publish  # type: ignore[assignment]
    try:
        await orch._stage_rendering(tid)
    finally:
        orch_mod.build_ass_file = orig_build  # type: ignore[assignment]
        orch._publish = orig_publish  # type: ignore[assignment]

    after = await db.get_task(tid)
    assert after is not None
    after_snapshot = [(s.id, s.start, s.end, s.ko, s.zh) for s in after.subtitles]
    ok_capture = len(captured) == 1 and len(captured[0]["items"]) == 2
    exact = False
    not_same = False
    if ok_capture:
        speed = 1.2
        scaled = captured[0]["items"]
        expected = [
            (round(s.start / speed, 3), round(max(s.start / speed + 0.05, s.end / speed), 3))
            for s in before.subtitles
        ]
        actual = [(it.start, it.end) for it in scaled]
        exact = actual == expected
        not_same = all(it is not orig for it in scaled for orig in before.subtitles)
        check(
            "speed=1.2：传给 build_ass_file 的字幕时间戳精确按 speed 缩放",
            exact,
            f"expected={expected} actual={actual}",
        )
        check(
            "speed=1.2：传给 build_ass_file 的是副本，不是 task.subtitles 原对象",
            not_same,
            "",
        )
    else:
        check("speed=1.2：build_ass_file 被调用一次并收到 2 条字幕", False, f"captured={len(captured)}")
    check(
        "speed=1.2：DB 中 task.subtitles 原时间轴保持不变",
        after_snapshot == before_snapshot,
        f"before={before_snapshot} after={after_snapshot}",
    )
    check(
        "speed=1.2：渲染日志包含「ASS 时间轴已按 speed=1.2 缩放」",
        any("ASS 时间轴已按 speed=1.2 缩放" in m for m in published),
        f"published={published}",
    )
    check(
        "speed=1.2：renderer 收到变速配方（speed=1.2）",
        fake_renderer.render_kwargs is not None
        and abs(float(fake_renderer.render_kwargs["recipe"].effects.speed) - 1.2) < 1e-9,
        "",
    )
    await db.close()


def test_asr_segmentation() -> None:
    from app.workers import asr
    from app.schemas import SubtitleItem

    env_keys = (
        "KCLIP_ASR_MAX_SEGMENT_SECONDS",
        "KCLIP_ASR_SOFT_MAX_SEGMENT_SECONDS",
        "KCLIP_ASR_PAUSE_GAP_SECONDS",
        "KCLIP_ASR_MIN_SEGMENT_SECONDS",
    )
    saved = {k: os.environ.pop(k, None) for k in env_keys}
    try:
        defaults_ok = (
            asr.MAX_SEGMENT_SECONDS == 6.0
            and asr.SOFT_MAX_SEGMENT_SECONDS == 8.0
            and asr.PAUSE_GAP_SECONDS == 0.85
            and asr.MIN_SEGMENT_SECONDS == 1.0
        )
        check(
            "切句常量默认值 6.0 / 8.0 / 0.85 / 1.0",
            defaults_ok,
            f"{asr.MAX_SEGMENT_SECONDS}/{asr.SOFT_MAX_SEGMENT_SECONDS}/{asr.PAUSE_GAP_SECONDS}/{asr.MIN_SEGMENT_SECONDS}",
        )

        def _seg(start: float, end: float, text: str, words: list[tuple[str, float, float]]) -> dict[str, Any]:
            return {
                "start": start,
                "end": end,
                "text": text,
                "words": [{"word": w, "start": s, "end": e} for w, s, e in words],
            }

        raw_continuous = {
            "segments": [
                _seg(0.0, 5.2, "안녕 오늘 정말 좋아요", [
                    ("안녕", 0.0, 1.4),
                    ("오늘", 1.4, 2.4),
                    ("정말", 3.0, 4.0),
                    ("좋아요", 4.0, 5.2),
                ])
            ]
        }
        items1 = asr.build_subtitles(raw_continuous, language="ko")
        check(
            "连续 5.2s（中间 0.6s 小停顿）不拆句：合并为 1 条完整字幕",
            len(items1) == 1
            and items1[0].start == 0.0
            and abs(items1[0].end - 5.2) < 1e-6
            and "좋아요" in items1[0].ko,
            f"items={[(it.start, it.end, it.ko) for it in items1]}",
        )

        raw_two_sentences = {
            "segments": [
                _seg(0.0, 2.0, "안녕하세요.", [("안녕하세요.", 0.0, 2.0)]),
                _seg(3.0, 5.0, "반갑습니다.", [("반갑습니다.", 3.0, 5.0)]),
            ]
        }
        items2 = asr.build_subtitles(raw_two_sentences, language="ko")
        check(
            "带句号且停顿 1.0s 的两句话正常断成 2 条",
            [it.ko for it in items2] == ["안녕하세요.", "반갑습니다."],
            f"items={[(it.start, it.end, it.ko) for it in items2]}",
        )

        raw_unfinished = {
            "segments": [
                {"verbatim": True, "start": 0.0, "end": 3.0, "text": "첫 번째 문장"},
                {"verbatim": True, "start": 3.3, "end": 5.2, "text": "이어지는 말"},
            ]
        }
        items3 = asr.build_subtitles(raw_unfinished, language="ko")
        check(
            "相邻两条均未收句、间隔 0.3s 且合并总长<=8s：build_subtitles 合并为 1 条",
            len(items3) == 1
            and "첫 번째 문장" in items3[0].ko
            and "이어지는 말" in items3[0].ko
            and abs(items3[0].start - 0.0) < 1e-6
            and abs(items3[0].end - 5.2) < 1e-6,
            f"items={[(it.start, it.end, it.ko) for it in items3]}",
        )

        direct = asr._merge_unfinished_fragments(
            [
                SubtitleItem(id=0, start=0.0, end=2.0, ko="문장 하나", zh=""),
                SubtitleItem(id=1, start=2.2, end=4.0, ko="문장 둘", zh=""),
            ],
            "ko",
        )
        check(
            "_merge_unfinished_fragments：相邻未收句碎片按间隔与软上限合并",
            len(direct) == 1 and direct[0].start == 0.0 and direct[0].end == 4.0,
            f"direct={[(it.start, it.end, it.ko) for it in direct]}",
        )

        os.environ["KCLIP_ASR_PAUSE_GAP_SECONDS"] = "0.3"
        items4 = asr.build_subtitles(raw_continuous, language="ko")
        check(
            "环境变量 KCLIP_ASR_PAUSE_GAP_SECONDS=0.3 覆盖生效：0.6s 停顿处断成 2 条",
            len(items4) == 2,
            f"items={[(it.start, it.end, it.ko) for it in items4]}",
        )
        check(
            "resolve_* 函数读取环境变量覆盖值",
            abs(asr.resolve_pause_gap_seconds() - 0.3) < 1e-9
            and asr.resolve_max_segment_seconds() == 6.0
            and asr.resolve_soft_max_segment_seconds() == 8.0
            and asr.resolve_min_segment_seconds() == 1.0,
            "",
        )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def async_main() -> None:
    await test_pass2_json_mode_and_error()
    await test_translation_warning_propagates_error()
    await test_asr_rerun_clears_checkpoints()
    await test_speed_scaled_ass_copy()


def main() -> None:
    asyncio.run(async_main())
    test_asr_segmentation()
    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
