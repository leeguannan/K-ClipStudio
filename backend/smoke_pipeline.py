"""M5 状态机冒烟：真实 ffmpeg 抽音频 + 真实 ASS 烧录渲染，只替换两个模型调用。

被替换的只有两处「必须加载模型」的调用：
  - ASR（需要 mlx_whisper）→ 用桩返回固定韩语字幕
  - 翻译（需要阿里云百炼 API Key 与出网）→ 用桩按术语表回填

其余全部走真实代码：编排状态机、ffmpeg 音频抽取、ASS 编译、ffmpeg 1080p 渲染、
SQLite 落库、SSE 事件落库顺序。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="kclip-pipe-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "pipe.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.db import Database  # noqa: E402
from app.orchestrator import Orchestrator, TaskConflictError  # noqa: E402
from app.schemas import SubtitleItem, TaskStatus, TrimRequest  # noqa: E402
from app.workers.asr import AudioProcessor  # noqa: E402
from app.workers.downloader import VideoDownloader  # noqa: E402

FFMPEG = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
FFPROBE = "/opt/homebrew/opt/ffmpeg-full/bin/ffprobe"

FAILED: list[str] = []
PUBLISHED: list[dict] = []

# 日语场景的桩译文（照抄真实百炼会产出的中文，用于断言 ASS 只烧录中文）。
_JA_ZH = {
    "今日はいい天気ですね": "今天天气真好",
    "キムチ": "泡菜",
}


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


class StubASR:
    """只替换「跑模型」那一步；音频抽取仍走真实 ffmpeg。"""

    def __init__(self) -> None:
        self.audio = AudioProcessor(ffmpeg_bin=FFMPEG)
        self.last_initial_prompt: str | None = None
        self.last_language: str | None = None

    async def transcribe_audio(
        self,
        wav_path,
        workdir,
        on_progress=None,
        initial_prompt: str | None = None,
        language: str | None = None,
    ):
        assert Path(wav_path).is_file(), f"转写输入 WAV 不存在：{wav_path}"
        # 编排层会注入 initial_prompt（标题/频道/术语表拼装，长度上限 160）
        # 与 language（原片语种 ko / ja / auto）。
        self.last_initial_prompt = initial_prompt
        self.last_language = language
        if on_progress:
            on_progress(50.0, "转写中")
        if language == "ja":
            return [
                SubtitleItem(id=1, start=0.0, end=2.0, ko="今日はいい天気ですね", zh=""),
                SubtitleItem(id=2, start=2.0, end=4.0, ko="キムチ", zh=""),
            ]
        return [
            SubtitleItem(id=1, start=0.0, end=2.0, ko="안녕하세요", zh=""),
            SubtitleItem(id=2, start=2.0, end=4.0, ko="김치", zh=""),
        ]


class StubTranslator:
    def __init__(self) -> None:
        self.last_source_language: str | None = None

    async def translate(self, items, glossary=None, on_progress=None, **kwargs):
        # **kwargs：真实翻译器新增 video_path/workdir/duration/video_meta 等
        # 看图精翻入参，桩必须原样吞掉，否则编排层一改签名冒烟就红。
        self.last_source_language = kwargs.get("source_language")
        glossary = glossary or {}
        out = []
        for item in items:
            zh = glossary.get(item.ko) or _JA_ZH.get(item.ko) or f"[{item.ko}]"
            out.append(item.model_copy(update={"zh": zh}))
        if on_progress:
            on_progress(100.0, "翻译完成")
        return out


class TestOrchestrator(Orchestrator):
    """只替换 asr / translator 两个模型入口，渲染器仍是真实 ffmpeg。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._stub_asr = StubASR()
        self._stub_translator = StubTranslator()

    @property
    def asr(self):
        return self._stub_asr

    @property
    def translator(self):
        return self._stub_translator


def make_source_video(path: Path, seconds: int = 5) -> None:
    # 必须带音轨：ffmpeg 抽音频要求源存在音频流，否则 wav 输出为空流报错。
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-t", str(seconds), "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        check=True,
    )


def ffprobe_size(path: Path) -> tuple[int, int, float]:
    out = subprocess.run(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "default=noprint_wrappers=1", str(path),
        ],
        check=True, capture_output=True, text=True,
    ).stdout
    width = height = 0
    duration = 0.0
    for line in out.splitlines():
        key, _, value = line.partition("=")
        value = value.strip()
        if key == "width":
            width = int(value)
        elif key == "height":
            height = int(value)
        elif key == "duration":
            duration = float(value)
    return width, height, duration


async def seed_task(
    db: Database,
    task_id: str,
    workdir: Path,
    source: Path,
    proxy: Path,
    auto_pipeline: bool,
    pause_for_trim: bool = False,
    source_language: str = "ko",
) -> None:
    await db.create_task(
        task_id=task_id,
        source_url="https://example.invalid/video",
        workdir=str(workdir),
        cookies_path=None,
        output_preset="portrait_1080p",
        auto_pipeline=auto_pipeline,
        demucs_enabled=False,
        glossary={"김치": "泡菜"},
        pause_for_trim=pause_for_trim,
        source_language=source_language,
    )
    await db.update_task(
        task_id,
        status=TaskStatus.QUEUED,
        current_stage=None,
        completed_stages=[TaskStatus.DOWNLOADING.value],
        source_path=str(source),
        proxy_path=str(proxy),
        media_info={"duration": 5.0, "width": 640, "height": 360},
    )


async def wait_for_status(
    db: Database,
    task_id: str,
    targets: tuple[TaskStatus, ...],
    timeout: float = 90.0,
) -> TaskResponse | None:
    """轮询任务状态直到进入目标状态之一（超时返回最后读到的任务）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    task = None
    while True:
        task = await db.get_task(task_id)
        if task is not None and task.status in targets:
            return task
        if asyncio.get_running_loop().time() > deadline:
            return task
        await asyncio.sleep(0.2)


async def _expect_conflict(
    orch: "TestOrchestrator", task_id: str, body: "TrimRequest | None" = None
) -> bool:
    """提交剪裁时若抛出 TaskConflictError 则返回 True。"""
    try:
        await orch.confirm_trim(
            task_id, body if body is not None else TrimRequest(skip=True)
        )
    except TaskConflictError:
        return True
    return False


async def main() -> None:
    source = TMP / "source.mp4"
    make_source_video(source)

    db = Database()
    await db.connect()
    orch = TestOrchestrator(
        db=db, downloader=VideoDownloader(), workspace_root=TMP / "workspace"
    )
    orch._capture_loop()

    orig_publish = orch._publish

    async def spy(task_id, event_type, message, data=None):
        task = await orch._require_task(task_id)
        PUBLISHED.append(
            {
                "type": event_type.value,
                "message": message,
                "status": task.status.value,
                "current_stage": task.current_stage.value if task.current_stage else None,
            }
        )
        await orig_publish(task_id, event_type, message, data)

    orch._publish = spy  # type: ignore[method-assign]

    # ---------- 场景 A：人工校对（auto_pipeline=False）----------
    task_a = "pipe-review"
    workdir_a = TMP / "workspace" / "tasks" / task_a
    workdir_a.mkdir(parents=True, exist_ok=True)
    proxy_a = workdir_a / "proxy_480p.mp4"
    proxy_a.write_bytes(source.read_bytes())
    await seed_task(db, task_a, workdir_a, source, proxy_a, auto_pipeline=False)

    await orch.run_pipeline(task_a)
    task = await db.get_task(task_a)
    assert task is not None

    check(
        "A1 流水线停在 AWAITING_REVIEW",
        task.status == TaskStatus.AWAITING_REVIEW
        and task.current_stage == TaskStatus.AWAITING_REVIEW,
        f"status={task.status.value} stage={task.current_stage.value if task.current_stage else None}",
    )

    stage_events = [p for p in PUBLISHED if p["type"] == "stage_change"]
    review_event = next(
        (p for p in stage_events if p["current_stage"] == "AWAITING_REVIEW"), None
    )
    check(
        "A2 顺序铁律：AWAITING_REVIEW 广播时库里已是 AWAITING_REVIEW",
        review_event is not None and review_event["status"] == "AWAITING_REVIEW",
        str(review_event),
    )
    check(
        "A3 校对阶段不进入 RENDERING",
        not any(p["current_stage"] == "RENDERING" for p in stage_events),
        str([p["current_stage"] for p in stage_events]),
    )
    check(
        "A4 已完成阶段：下载/剪裁关卡/音频/转写/翻译",
        {s.value for s in task.completed_stages}
        == {
            "DOWNLOADING", "AWAITING_TRIM", "AUDIO_PROCESSING",
            "TRANSCRIBING", "TRANSLATING",
        },
        str([s.value for s in task.completed_stages]),
    )
    check(
        "A5 字幕已落库且带中文译文（术语表命中）",
        len(task.subtitles) == 2
        and task.subtitles[0].zh == "[안녕하세요]"
        and task.subtitles[1].zh == "泡菜",
        str([(s.ko, s.zh) for s in task.subtitles]),
    )
    check(
        "A6 铁律：转写结束临时 WAV 已删除",
        not (workdir_a / "asr_input.wav").exists(),
        str(sorted(p.name for p in workdir_a.iterdir())),
    )
    check(
        "A7 流水线已释放 _running（不占串行锁）",
        task_a not in orch._running,
        str(list(orch._running)),
    )

    # ---------- 场景 B：校对后触发渲染 ----------
    await orch.update_recipe(
        task_a,
        __import__("app.schemas", fromlist=["RemixRecipe"]).RemixRecipe(
            output_preset="portrait_1080p"
        ),
    )
    await orch.update_subtitles(
        task_a,
        [
            SubtitleItem(id=1, start=0.0, end=2.0, ko="안녕하세요", zh="你好"),
            SubtitleItem(id=2, start=2.0, end=4.0, ko="김치", zh="泡菜"),
        ],
    )
    await orch.trigger_render(task_a)
    for _ in range(600):
        current = await db.get_task(task_a)
        if current and current.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            break
        await asyncio.sleep(0.2)
    task = await db.get_task(task_a)
    assert task is not None
    check(
        "B1 触发渲染后跑到 COMPLETED",
        task.status == TaskStatus.COMPLETED,
        f"status={task.status.value} error={task.error}",
    )
    out_path = Path(task.output_path) if task.output_path else None
    check(
        "B2 成片真实落盘",
        out_path is not None and out_path.is_file() and out_path.stat().st_size > 0,
        f"{out_path} size={out_path.stat().st_size if out_path and out_path.is_file() else 0}",
    )
    if out_path and out_path.is_file():
        width, height, duration = ffprobe_size(out_path)
        check(
            "B3 成片为 1080x1920 竖屏且时长正确",
            (width, height) == (1080, 1920) and 4.5 <= duration <= 5.5,
            f"{width}x{height} duration={duration:.2f}s",
        )
    check(
        "B4 ASS 字幕文件已生成",
        (workdir_a / "subs.ass").is_file(),
        str(sorted(p.name for p in workdir_a.iterdir())),
    )

    # ---------- 场景 C：自动流水线（auto_pipeline=True）----------
    task_c = "pipe-auto"
    workdir_c = TMP / "workspace" / "tasks" / task_c
    workdir_c.mkdir(parents=True, exist_ok=True)
    proxy_c = workdir_c / "proxy_480p.mp4"
    proxy_c.write_bytes(source.read_bytes())
    await seed_task(db, task_c, workdir_c, source, proxy_c, auto_pipeline=True)

    PUBLISHED.clear()
    await orch.run_pipeline(task_c)
    task = await db.get_task(task_c)
    assert task is not None
    check(
        "C1 自动流水线一路到 COMPLETED",
        task.status == TaskStatus.COMPLETED,
        f"status={task.status.value} error={task.error}",
    )
    check(
        # COMPLETED 是终态 status（_complete 直接 return），不进 completed_stages；
        # 前端 StageMonitor 的 done = completed.has(stage) || isDone 也印证这点。
        "C2 七个处理阶段全部完成",
        {s.value for s in task.completed_stages}
        == {
            "DOWNLOADING", "AWAITING_TRIM", "AUDIO_PROCESSING", "TRANSCRIBING",
            "TRANSLATING", "AWAITING_REVIEW", "RENDERING",
        },
        str([s.value for s in task.completed_stages]),
    )
    auto_stage_events = [p for p in PUBLISHED if p["type"] == "stage_change"]
    check(
        "C3 校对关卡同样先落库再广播",
        any(
            p["current_stage"] == "AWAITING_REVIEW" and p["status"] == "AWAITING_REVIEW"
            for p in auto_stage_events
        ),
        str([(p["current_stage"], p["status"]) for p in auto_stage_events]),
    )
    check(
        "C4 自动模式不落「等待人工」提示",
        not any("等待人工校对" in p["message"] for p in PUBLISHED),
        str([p["message"] for p in PUBLISHED if p["type"] == "log"]),
    )

    # ---------- 场景 D：人工剪裁去广告（pause_for_trim=True）----------
    # 真实 ffmpeg 剪裁闭环：停在 AWAITING_TRIM → 提交剪裁区间 → 物理裁剪
    # → 代理片重建 → 听译 → AWAITING_REVIEW，且 retry 绝不二次剪裁。
    task_d = "pipe-trim"
    workdir_d = TMP / "workspace" / "tasks" / task_d
    workdir_d.mkdir(parents=True, exist_ok=True)
    # 剪裁会原地覆盖源片，必须用独立副本，不能污染其他场景共用的 source.mp4。
    source_d = TMP / "source_d.mp4"
    source_d.write_bytes(source.read_bytes())
    proxy_d = workdir_d / "proxy_480p.mp4"
    proxy_d.write_bytes(source.read_bytes())
    await seed_task(
        db, task_d, workdir_d, source_d, proxy_d,
        auto_pipeline=False, pause_for_trim=True,
    )

    PUBLISHED.clear()
    await orch.run_pipeline(task_d)
    task = await db.get_task(task_d)
    assert task is not None
    check(
        "D1 下载后停在 AWAITING_TRIM",
        task.status == TaskStatus.AWAITING_TRIM
        and task.current_stage == TaskStatus.AWAITING_TRIM,
        f"status={task.status.value}",
    )
    check(
        "D2 剪裁关卡不占用重计算锁（_running 已释放）",
        task_d not in orch._running,
        str(list(orch._running)),
    )
    check(
        "D3 剪裁关卡等待人工，不越级进入听译",
        not any(
            p["current_stage"] in ("AUDIO_PROCESSING", "TRANSCRIBING")
            for p in PUBLISHED
            if p["type"] == "stage_change"
        ),
        str([p["current_stage"] for p in PUBLISHED if p["type"] == "stage_change"]),
    )
    check(
        "D4 保留片段不足 1 秒被拒（409）",
        await _expect_conflict(orch, task_d, TrimRequest(start=1.0, end=1.5)),
        "期望 TaskConflictError: 保留片段时长不能少于 1 秒",
    )
    check(
        "D4b 非待剪裁态任务提交剪裁被拒（409）",
        await _expect_conflict(orch, task_a),
        "期望 TaskConflictError: 仅待剪裁状态可提交剪裁",
    )

    # 提交剪裁区间 1.0s ~ 4.0s（5s 素材 → 保留 3s）
    await orch.confirm_trim(task_d, TrimRequest(start=1.0, end=4.0))
    task = await wait_for_status(
        db, task_d, (TaskStatus.AWAITING_REVIEW, TaskStatus.FAILED), timeout=120.0
    )
    assert task is not None
    check(
        "D5 提交剪裁后跑到 AWAITING_REVIEW",
        task.status == TaskStatus.AWAITING_REVIEW,
        f"status={task.status.value} error={task.error}",
    )

    plan_path = workdir_d / "trim_plan.json"
    plan_data = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {}
    check(
        "D6 剪裁计划已落盘且 applied=True（幂等标记）",
        plan_data.get("applied") is True
        and abs(float(plan_data.get("start", -1)) - 1.0) < 0.01
        and abs(float(plan_data.get("end", -1)) - 4.0) < 0.01,
        str(plan_data),
    )

    source_after = Path(task.source_path) if task.source_path else None
    proxy_after = Path(task.proxy_path) if task.proxy_path else None
    if source_after and source_after.is_file():
        _, _, src_duration = ffprobe_size(source_after)
        check(
            "D7 裁后源片时长落在 2.5s ~ 3.6s",
            2.5 <= src_duration <= 3.6,
            f"duration={src_duration:.3f}s",
        )
    else:
        check("D7 裁后源片时长落在 2.5s ~ 3.6s", False, f"源片不存在: {source_after}")
    if proxy_after and proxy_after.is_file():
        _, _, proxy_duration = ffprobe_size(proxy_after)
        check(
            "D8 代理片已按裁后源片重建（时长同样落区间）",
            2.5 <= proxy_duration <= 3.6,
            f"duration={proxy_duration:.3f}s",
        )
    else:
        check("D8 代理片已按裁后源片重建（时长同样落区间）", False, f"代理片不存在: {proxy_after}")

    # 幂等验证：手动再跑一次音频处理阶段，绝不能二次剪裁。
    await orch._stage_audio_processing(task_d)
    task_retry = await db.get_task(task_d)
    assert task_retry is not None
    plan_after = json.loads(plan_path.read_text(encoding="utf-8"))
    src_path_retry = Path(task_retry.source_path) if task_retry.source_path else None
    retry_duration = (
        ffprobe_size(src_path_retry)[2]
        if src_path_retry and src_path_retry.is_file()
        else -1.0
    )
    check(
        "D9 幂等：重跑音频阶段不二次剪裁（时长仍落区间、applied 仍为 True）",
        plan_after.get("applied") is True and 2.5 <= retry_duration <= 3.6,
        f"duration={retry_duration:.3f}s plan={plan_after}",
    )

    # ---------- 场景 E：日语原片（source_language="ja"）----------
    # 语种从任务一路透传到听译与翻译；成片 ASS 只烧录中文单行。
    task_e = "pipe-ja"
    workdir_e = TMP / "workspace" / "tasks" / task_e
    workdir_e.mkdir(parents=True, exist_ok=True)
    proxy_e = workdir_e / "proxy_480p.mp4"
    proxy_e.write_bytes(source.read_bytes())
    await seed_task(
        db, task_e, workdir_e, source, proxy_e,
        auto_pipeline=True, source_language="ja",
    )

    PUBLISHED.clear()
    await orch.run_pipeline(task_e)
    task = await db.get_task(task_e)
    assert task is not None
    check(
        "E1 日语任务一路到 COMPLETED",
        task.status == TaskStatus.COMPLETED,
        f"status={task.status.value} error={task.error}",
    )
    check(
        "E2 任务落库保留 source_language='ja'",
        task.source_language == "ja",
        task.source_language,
    )
    check(
        "E3 语种透传到听译（language='ja'）",
        orch._stub_asr.last_language == "ja",
        str(orch._stub_asr.last_language),
    )
    check(
        "E4 语种透传到翻译（source_language='ja'）",
        orch._stub_translator.last_source_language == "ja",
        str(orch._stub_translator.last_source_language),
    )
    check(
        "E5 日语原文已译成中文并落库",
        len(task.subtitles) == 2
        and task.subtitles[0].ko == "今日はいい天気ですね"
        and task.subtitles[0].zh == "今天天气真好",
        str([(s.ko, s.zh) for s in task.subtitles]),
    )
    ass_path = workdir_e / "subs.ass"
    ass_text = ass_path.read_text(encoding="utf-8-sig") if ass_path.is_file() else ""
    check(
        "E6 ASS 只烧录中文单行（不含日文原文、无 \\N 硬换行）",
        bool(ass_text)
        and "今天天气真好" in ass_text
        and "今日はいい天気ですね" not in ass_text
        and "\\N" not in ass_text,
        ass_text[-300:],
    )

    await db.close()


asyncio.run(main())

print()
if FAILED:
    print(f"PIPELINE SMOKE FAILED ({len(FAILED)}): " + "; ".join(FAILED))
    sys.exit(1)
print("PIPELINE SMOKE OK —— 全部通过")
