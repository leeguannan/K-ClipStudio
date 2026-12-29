"""任务编排层：内存安全队列、事件总线、断点状态机与系统能力探测。

并发模型（单机 16GB M3 的内存安全约束）：
- 一把全局 ``asyncio.Lock``（``_heavy_lock``）串行化所有重计算阶段
  （音频处理 / 转写 / 翻译 / 渲染），任意时刻至多一个重计算阶段在跑；
- 下载是网络 IO，规范明确排除在互斥之外，多任务可并发下载；
- ``_running`` 集合防止同一任务的流水线并发执行（retry 竞态保护）。

事件模型：
- 实时走内存事件总线（每任务一组 asyncio.Queue 订阅者）；
- 同时持久化到 SQLite，SSE 建连时先按 seq 回放历史再订阅实时，靠 seq 去重，
  做到不漏不重、断线可续。

阶段流水线（模块 5 起全链路落地）::

    DOWNLOADING → AWAITING_TRIM → AUDIO_PROCESSING → TRANSCRIBING → TRANSLATING
                → AWAITING_REVIEW → RENDERING → COMPLETED

- ``AWAITING_TRIM`` 是**人工剪裁关卡**：下载完成后暂停，让用户标记要保留的
  单段连续区间（裁掉片头/片尾广告）；不占用重计算锁，落库后退出协程，等
  前端提交 ``/api/tasks/{id}/trim`` 再由 ``AUDIO_PROCESSING`` 继续；任务开了
  ``auto_pipeline`` 或关掉了 ``pause_for_trim`` 时则跳过该关卡直接继续；
- ``AWAITING_REVIEW`` 是**人工关卡**：不占用重计算锁，落库后退出协程，
  等前端提交校对结果再由 ``/api/tasks/{id}/render`` 驱动 ``RENDERING``；
  任务本身开了 ``auto_pipeline`` 时则跳过人工等待直接进渲染；
- 重计算阶段（音频/转写/翻译/渲染）一律持 ``_heavy_lock`` 串行执行；
- 任一阶段抛错即置 FAILED 并保留 ``current_stage`` 供断点重试，
  绝不伪造产物或自动跳过。
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .db import Database
from .env import env_flag
from .schemas import (
    PIPELINE_STAGES,
    EventStreamState,
    EventType,
    NarrationSegment,
    PublishMeta,
    RemixRecipe,
    SubtitleItem,
    TaskResponse,
    TaskStatus,
    TrimRequest,
)
from .workers.asr import ASR_ENGINE_BAILIAN
from .workers.asr import DEFAULT_MODEL as DEFAULT_ASR_MODEL
from .workers.asr import ASRError
from .workers.asr import BailianFileTransASR
from .workers.asr import KoreanASR
from .workers.asr import resolve_asr_engine
from .workers.ass_builder import build_ass_file
from .workers import bgm as bgm_library
from .workers.downloader import DownloadOutcome, MediaInfo, VideoDownloader
from .workers import hardsub_ocr
from .workers.platform_subs import (
    PlatformSubtitleError,
    build_source_subtitles_from_file,
    remap_subtitles_after_trim,
)
from .workers.narrator import NarrationAssembler, NarrationPlanner
from .workers.renderer import VideoRenderer
from .workers.tts import TTS_VOICES, BailianTTS
from .workers.translator import SubtitleTranslator, TranslatorError

logger = logging.getLogger(__name__)

# SSE 心跳间隔与订阅队列容量。
_SSE_KEEPALIVE_SECONDS = 15
_QUEUE_MAXSIZE = 1000

# 进度回调防洪峰：百分比变化 >=1 个点且距上次推送 >=0.5s 才放行（100% 除外）。
_PROGRESS_MIN_DELTA = 1.0
_PROGRESS_MIN_INTERVAL = 0.5
# 不落盘的实时进度帧在 SSE 流中的固定 seq（持久化事件 seq 从 1 起，永不冲突）。
_EPHEMERAL_PROGRESS_SEQ = -1

# 重计算阶段：这些阶段的执行必须持有全局重计算锁。下载不在其中。
_HEAVY_STAGES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.AUDIO_PROCESSING,
        TaskStatus.TRANSCRIBING,
        TaskStatus.TRANSLATING,
        TaskStatus.RENDERING,
    }
)

# cache 清理时唯一保留的成片文件名（规范硬性要求）。
_KEEP_ON_CACHE_CLEAR = "out_1080p.mp4"

# 阶段产物文件名（都落在任务 workdir 内）。
# _ASR_INPUT_WAV 是转写输入的**标准化**文件名：音频处理阶段把提取结果
# （或 demucs 人声轨）统一改名到它，转写阶段只认这一个名字。
_ASR_INPUT_WAV = "asr_input.wav"
_ASS_FILE = "subs.ass"
_OUTPUT_FILE = _KEEP_ON_CACHE_CLEAR
# 封面图（本地 FFmpeg 选帧 + drawtext 合成），与成片一起保留到缓存清理之后。
_COVER_FILE = "cover.jpg"
# 缓存清理时保留的文件名（成片 + 封面）。
_KEEP_FILES = frozenset({_KEEP_ON_CACHE_CLEAR, _COVER_FILE})

# AI 解说混剪模式的中间产物（全部落在任务 workdir 内，渲染结束必须清理）。
_NARRATED_SOURCE = "narrated_source.mp4"
_TTS_TEMP_DIR = "_tts_tmp"

# 人工剪裁关卡的落盘计划文件（workdir 内）。``applied`` 字段是**幂等护栏**：
# 物理剪裁完成后置 true，后续任何环节失败点 retry 都不会重复剪裁第二次。
_TRIM_PLAN_FILE = "trim_plan.json"
# 剪裁后替换源片时使用的中间文件与最终文件名。
_TRIM_TEMP_SOURCE = ".trimmed_source.mp4"
_TRIMMED_SOURCE_NAME = "source_trimmed.mp4"
# 保留区间最短时长（秒）：低于该值视为误操作，直接拒绝。
_TRIM_MIN_KEEP_SECONDS = 1.0
# 判定「接近全片」的容差（秒）：起终点与片长/片首的差值小于它即视为不剪。
_TRIM_FULL_TOLERANCE = 0.2

# mlx-whisper initial_prompt 的最大长度（字符）。提示词过长会挤占模型对
# 音频本身的注意力，反而拉低转写质量——专名先验只需要一点点。
_ASR_PROMPT_MAX_CHARS = 160

# 百炼 filetrans ``input.context`` 的最大长度（字符）。云端模型对背景提示
# 的容忍度比本地自回归先验高得多，但仍需封顶，避免把整张术语表灌进去。
_ASR_CONTEXT_MAX_CHARS = 500

# 源语种文字片段（韩文谚文 / 日文假名 / 汉字）的连续匹配。
# 只取这一段连续文字，英文与符号一律不进入片段——见 build_source_prompt。
_SOURCE_FRAGMENT_RE = re.compile(
    "[가-힣ᄀ-ᇿ"
    "㄰-㆏"
    "぀-ゟ゠-ヿ"
    "一-鿿]+"
)


def build_source_prompt(
    title: str,
    channel: str,
    glossary: dict[str, str] | None = None,
) -> str:
    """组装 mlx-whisper 的 ``initial_prompt``——**只保留源语种文字**。

    为什么过滤英文：``initial_prompt`` 是自回归解码的前缀。像
    ``SNL KOREA Coupang Play`` 这种纯英文标题/频道一旦进提示词，模型会把
    「输出拉丁字母」当成强先验，进而在韩语/日语音轨上吐出一堆拉丁幻觉
    （这是本项目字幕翻译质量最脏的根因之一）。

    保留规则：

    - 标题 / 频道：只保留其中**含源语种文字的片段**（韩文谚文 / 日文假名 /
      汉字的连续序列），纯英文部分直接丢弃；
    - 术语表：只保留本身就是源语种文字的词条（``专有名词`` 的原片写法），
      纯英文专名同样丢弃；
    - 结果为空是合法且正确的（表示没有可用的源语种先验，调用方会省略
      ``initial_prompt`` 参数）。
    """
    parts: list[str] = []
    for source_text in (title, channel):
        text = (source_text or "").strip()
        if not text:
            continue
        for fragment in _SOURCE_FRAGMENT_RE.findall(text):
            fragment = fragment.strip()
            if fragment:
                parts.append(fragment)
    for term in (glossary or {}).keys():
        word = str(term).strip()
        if not word:
            continue
        # 术语同样只取源语种片段（"Coupang Play 쿠팡플레이" → "쿠팡플레이"）。
        for fragment in _SOURCE_FRAGMENT_RE.findall(word):
            fragment = fragment.strip()
            if fragment:
                parts.append(fragment)
    prompt = " ".join(parts)
    return prompt[:_ASR_PROMPT_MAX_CHARS]


def build_asr_context(title: str, glossary: dict[str, str] | None = None) -> str:
    """组装百炼 ``input.context``——**只拼源语种专名，不拼中文模板**。

    为什么不再用 ``节目背景：`` 这类中文标签：``context`` 会被云端 ASR 当成
    解码先验，中文说明句式与纯英文频道名一起灌进去，等于暗示模型「可以说中文/
    英文」，日韩音轨上的片头 BGM 于是被幻听成 ``2 ,000원 shine`` 这类鬼畜碎词。

    保留规则与 :func:`build_source_prompt` 一致：标题与术语表都只取含源语种
    文字（韩文谚文 / 日文假名 / 汉字）的连续片段，去重保序后空格拼接；没有
    有效片段时返回空串（调用方据此完全不传 ``context`` 字段）。
    """
    parts: list[str] = []
    seen: set[str] = set()
    sources: list[str] = [title or ""]
    sources.extend(str(k) for k in (glossary or {}).keys())
    for source_text in sources:
        text = (source_text or "").strip()
        if not text:
            continue
        for fragment in _SOURCE_FRAGMENT_RE.findall(text):
            fragment = fragment.strip()
            if not fragment or fragment in seen:
                continue
            seen.add(fragment)
            parts.append(fragment)
    return (" ".join(parts))[:_ASR_CONTEXT_MAX_CHARS]


class StageNotImplementedError(RuntimeError):
    """模块 1 尚未实现的流水线阶段，状态机据此转 FAILED 而非静默跳过。"""


class TaskConflictError(RuntimeError):
    """任务当前状态不允许该操作（如对运行中的任务 retry / 清缓存）。"""


class TaskNotFoundError(LookupError):
    """任务不存在。"""


class CoverUnavailableError(RuntimeError):
    """封面无法生成：成片已被清理（缓存清理/删任务）。"""


class CoverRenderError(RuntimeError):
    """封面渲染失败：成片还在，但 FFmpeg 选帧/合成这一步没成功。"""


class EventBus:
    """进程内发布/订阅总线；持久化由编排层在发布时同步写库。"""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = {}

    def subscribe(self, task_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self._subscribers.setdefault(task_id, set()).add(queue)
        return queue

    def unsubscribe(self, task_id: str, queue: asyncio.Queue) -> None:
        subs = self._subscribers.get(task_id)
        if subs and queue in subs:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(task_id, None)

    def publish(self, task_id: str, event: dict) -> None:
        """投递到该任务的全部订阅者；慢消费者队列满则丢弃该帧并告警。"""
        for queue in self._subscribers.get(task_id, set()):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("任务 %s 的 SSE 订阅队列已满，丢弃事件 seq=%s",
                               task_id, event.get("seq"))


class Orchestrator:
    """流水线编排器，进程内单例，持有数据库、下载器与所有运行态。"""

    def __init__(
        self,
        db: Database,
        downloader: VideoDownloader,
        workspace_root: Path,
    ) -> None:
        self.db = db
        self.downloader = downloader
        self.workspace_root = Path(workspace_root)
        self.tasks_root = self.workspace_root / "tasks"
        self.bus = EventBus()
        self._heavy_lock = asyncio.Lock()
        self._running: set[str] = set()
        self._jobs: dict[str, asyncio.Task] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        # 每任务的进度节流状态：task_id -> (上次放行百分比, 上次放行单调时间)。
        self._progress_state: dict[str, tuple[float, float]] = {}
        # 进度纪元：每轮下载阶段递增，收尾后旧纪元的迟到回调（线程桥接协程可能
        # 在阶段收尾写入 progress=100 之后才被调度）一律作废，防止终值被回退覆盖。
        self._progress_epoch: dict[str, int] = {}
        # 阶段内进度的节流状态：f"{task_id}:{stage}" -> (上次百分比, 上次单调时间)。
        self._stage_progress_state: dict[str, tuple[float, float]] = {}
        # 各阶段工作器：惰性创建。能力探测与纯下载任务不该被迫加载
        # mlx 相关依赖，构造失败也不应拖垮整个服务启动。
        self._asr: KoreanASR | None = None
        self._bailian_asr: BailianFileTransASR | None = None
        self._translator: SubtitleTranslator | None = None
        self._renderer: VideoRenderer | None = None
        self._planner: NarrationPlanner | None = None
        self._assembler: NarrationAssembler | None = None
        self._tts: BailianTTS | None = None

    # ---- 工作器（惰性装配） ---------------------------------------------

    @property
    def asr(self) -> KoreanASR:
        """语音转写工作器（惰性创建）。"""
        if self._asr is None:
            self._asr = KoreanASR(
                model_name=os.environ.get("KCLIP_ASR_MODEL") or DEFAULT_ASR_MODEL,
            )
        return self._asr

    @property
    def bailian_asr(self) -> BailianFileTransASR:
        """云端高精度 ASR 工作器（惰性创建）。

        依赖 ``DASHSCOPE_API_KEY`` / ``KCLIP_ASR_RELAY_URL`` /
        ``KCLIP_ASR_RELAY_TOKEN``；缺项时构造不报错（真正调用时才报错），
        以免拖垮整个服务启动。
        """
        if self._bailian_asr is None:
            self._bailian_asr = BailianFileTransASR()
        return self._bailian_asr

    @property
    def translator(self) -> SubtitleTranslator:
        """字幕翻译工作器（惰性创建）。

        阿里云百炼（DashScope）配置：``DASHSCOPE_API_KEY`` / ``DASHSCOPE_BASE_URL``
        / ``KCLIP_LLM_MODEL`` / ``KCLIP_LLM_TEXT_MODEL`` / ``KCLIP_LLM_TIMEOUT``，
        可由仓库根目录 ``.env`` 提供。**不再依赖任何本地 LLM 服务。**
        """
        if self._translator is None:
            self._translator = SubtitleTranslator()
        return self._translator

    @property
    def renderer(self) -> VideoRenderer:
        """成片渲染工作器（惰性创建）。"""
        if self._renderer is None:
            self._renderer = VideoRenderer()
        return self._renderer

    @property
    def planner(self) -> NarrationPlanner:
        """AI 导演分镜规划器（惰性创建）。"""
        if self._planner is None:
            self._planner = NarrationPlanner()
        return self._planner

    @property
    def assembler(self) -> NarrationAssembler:
        """解说混剪执行器（惰性创建）。"""
        if self._assembler is None:
            self._assembler = NarrationAssembler()
        return self._assembler

    @property
    def tts(self) -> BailianTTS:
        """百炼 TTS 合成器（惰性创建）。"""
        if self._tts is None:
            self._tts = BailianTTS()
        return self._tts

    # ---- 任务创建与调度 -------------------------------------------------

    async def create_task(
        self,
        source_url: str,
        cookies_path: str | None,
        output_preset: str = "portrait_1080p",
        auto_pipeline: bool = False,
        demucs_enabled: bool | None = None,
        glossary: dict[str, str] | None = None,
        pause_for_trim: bool = True,
        source_language: str = "ko",
        creation_mode: str = "subtitle",
        tts_voice: str = "Vivian",
        use_platform_subtitles: bool = False,
        recipe: RemixRecipe | None = None,
        subtitle_source: str | None = None,
        hardsub_roi: str = "bottom",
    ) -> TaskResponse:
        # demucs 人声分离的默认值由服务端决定：请求体留空（None）时沿用
        # ``KCLIP_DEFAULT_DEMUCS``（默认 0 = 关闭），显式 true/false 则覆盖。
        # 日韩重 BGM 综艺（如 SNL）片头垫音是 ASR 鬼畜幻听的主要来源，
        # 部署侧可用 KCLIP_DEFAULT_DEMUCS=1 让新任务默认勾上人声分离。
        if demucs_enabled is None:
            demucs_enabled = env_flag("KCLIP_DEFAULT_DEMUCS", False)
        # 字幕来源归一化：显式传入优先；未传时由旧字段 use_platform_subtitles 推导。
        if subtitle_source is None:
            subtitle_source = "platform" if use_platform_subtitles else "asr"
        if subtitle_source not in ("asr", "platform", "ocr"):
            subtitle_source = "asr"
        use_platform_subtitles = subtitle_source == "platform"
        task_id = uuid.uuid4().hex[:12]
        workdir = self.tasks_root / task_id
        workdir.mkdir(parents=True, exist_ok=True)
        task = await self.db.create_task(
            task_id=task_id,
            source_url=source_url,
            workdir=str(workdir),
            cookies_path=cookies_path,
            output_preset=output_preset,
            auto_pipeline=auto_pipeline,
            demucs_enabled=demucs_enabled,
            glossary=glossary,
            pause_for_trim=pause_for_trim,
            source_language=source_language,
            creation_mode=creation_mode,
            tts_voice=tts_voice,
            use_platform_subtitles=use_platform_subtitles,
            recipe=recipe,
            subtitle_source=subtitle_source,
            hardsub_roi=hardsub_roi,
        )
        await self._publish(task_id, EventType.LOG, "任务已创建，进入队列")
        return task

    def spawn_pipeline(self, task_id: str) -> None:
        """以后台协程启动流水线，立即返回；引用留存防 GC。"""
        job = asyncio.create_task(self.run_pipeline(task_id))
        self._jobs[task_id] = job
        job.add_done_callback(lambda _: self._jobs.pop(task_id, None))

    # ---- 流水线主状态机 -------------------------------------------------

    async def run_pipeline(self, task_id: str) -> None:
        self._capture_loop()
        if task_id in self._running:
            raise TaskConflictError(f"任务 {task_id} 流水线已在运行")
        task = await self.db.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)

        self._running.add(task_id)
        try:
            # 断点入口：有 current_stage（失败点）则从该阶段重做，否则从下载开始。
            entry = task.current_stage or TaskStatus.DOWNLOADING
            await self._publish(task_id, EventType.LOG,
                                f"流水线启动，入口阶段 {entry.value}")
            await self._advance(task_id, entry)
        except StageNotImplementedError as exc:
            await self._fail(task_id, f"阶段尚未实现: {exc}")
        except Exception as exc:  # noqa: BLE001 - 流水线顶层兜底，统一转 FAILED
            logger.exception("任务 %s 流水线异常", task_id)
            await self._fail(task_id, f"{type(exc).__name__}: {exc}")
        finally:
            self._running.discard(task_id)
            self._progress_state.pop(task_id, None)
            self._progress_epoch.pop(task_id, None)
            for key in [
                k for k in self._stage_progress_state if k.startswith(f"{task_id}:")
            ]:
                self._stage_progress_state.pop(key, None)

    async def _advance(self, task_id: str, stage: TaskStatus) -> None:
        """从指定阶段开始顺序推进，直到 COMPLETED、人工关卡或异常中断。

        ``AWAITING_REVIEW`` 的人工关卡语义：落库 → 广播 → 视 ``auto_pipeline``
        决定是直接进入渲染，还是退出协程等待前端提交校对结果。
        """
        ordered = list(PIPELINE_STAGES)
        if stage not in ordered:
            raise StageNotImplementedError(stage.value)
        start_index = ordered.index(stage)

        for current in ordered[start_index:]:
            if current == TaskStatus.AWAITING_TRIM:
                # 人工剪裁关卡：严禁持 _heavy_lock（等人剪裁时不该占着全局串行锁）。
                task = await self._require_task(task_id)
                if task.auto_pipeline or not task.pause_for_trim:
                    # 全自动流水线或用户显式关闭剪裁节点：直接放行进入听译。
                    # 注意**不能**先落 AWAITING_TRIM 状态——前端收到该状态会自动
                    # 切到「片头片尾剪裁」标签页，秒过也不该打扰用户。
                    await self.db.update_task(task_id, current_stage=current)
                    await self._publish(
                        task_id, EventType.STAGE_CHANGE,
                        f"进入阶段 {current.value}", {"stage": current.value},
                    )
                    await self._mark_stage_done(task_id, current)
                    continue
                # 与 AWAITING_REVIEW 同理，顺序铁律——先落库再广播：前端收到
                # SSE 后会立刻拉任务详情，若广播早于落库，详情接口会读到旧
                # status，造成状态倒退。
                await self.db.update_task(
                    task_id,
                    status=TaskStatus.AWAITING_TRIM,
                    current_stage=TaskStatus.AWAITING_TRIM,
                    progress=100.0,
                )
                await self._publish(
                    task_id, EventType.STAGE_CHANGE,
                    f"进入阶段 {current.value}", {"stage": current.value},
                )
                await self._publish(
                    task_id, EventType.LOG,
                    "下载完成，等待人工标记剪裁保留范围（或直接全片继续）",
                )
                return

            if current == TaskStatus.AWAITING_REVIEW:
                # 人工关卡：严禁持 _heavy_lock（等人校对时不该占着全局串行锁）。
                # 顺序铁律——先落库再广播：前端收到 SSE 后会立刻拉任务详情，
                # 若广播早于落库，详情接口会读到旧 status，造成状态倒退。
                await self.db.update_task(
                    task_id,
                    status=TaskStatus.AWAITING_REVIEW,
                    current_stage=TaskStatus.AWAITING_REVIEW,
                    progress=100.0,
                )
                await self._publish(
                    task_id, EventType.STAGE_CHANGE,
                    f"进入阶段 {current.value}", {"stage": current.value},
                )
                task = await self._require_task(task_id)
                if task.auto_pipeline and not (task.translation_warning or "").strip():
                    # 自动流水线：人工关卡直接放行，继续进入 RENDERING。
                    await self._mark_stage_done(task_id, current)
                    continue
                if (task.translation_warning or "").strip():
                    # 方案 B：有未译行时即使自动流水线也停在审校关卡，等待人工补齐译文。
                    await self._publish(
                        task_id, EventType.LOG,
                        "检测到未获得中文译文的字幕行：自动流水线已暂停，请在审校页补齐译文后手动渲染",
                    )
                await self._publish(
                    task_id, EventType.LOG,
                    "等待人工校对字幕与二创配方：提交后点击渲染即可继续",
                )
                return

            await self.db.update_task(task_id, current_stage=current)
            await self._publish(
                task_id, EventType.STAGE_CHANGE,
                f"进入阶段 {current.value}", {"stage": current.value},
            )

            if current == TaskStatus.DOWNLOADING:
                await self._stage_download(task_id)
            elif current in _HEAVY_STAGES:
                # 重计算阶段全局串行：同一时刻只有一个能持有该锁。
                async with self._heavy_lock:
                    await self._stage_heavy(task_id, current)
            elif current == TaskStatus.COMPLETED:
                await self._complete(task_id)
                return

            await self._mark_stage_done(task_id, current)

    async def _stage_download(self, task_id: str) -> None:
        task = await self._require_task(task_id)
        workdir = Path(task.workdir) if task.workdir else self.tasks_root / task_id
        # 新一轮下载：重置节流基线并推进纪元，使上一轮残留的迟到回调全部作废。
        self._progress_state.pop(task_id, None)
        epoch = self._progress_epoch.get(task_id, 0) + 1
        self._progress_epoch[task_id] = epoch

        # 断点：产物齐备则跳过实际下载，直接复用。
        if (
            TaskStatus.DOWNLOADING in task.completed_stages
            and task.source_path
            and Path(task.source_path).is_file()
            and task.proxy_path
            and Path(task.proxy_path).is_file()
        ):
            await self._publish(task_id, EventType.LOG,
                                "下载产物已存在，断点跳过下载阶段")
            return

        cookies_path = await self.db.get_cookies_path(task_id)
        on_progress = self._threadsafe_progress(task_id, epoch)

        await self.db.update_task(task_id, status=TaskStatus.DOWNLOADING, progress=0.0)
        outcome = await self.downloader.download(
            source_url=task.source_url,
            workdir=workdir,
            cookies_path=cookies_path,
            on_progress=on_progress,
            source_language=task.source_language,
            use_platform_subtitles=task.use_platform_subtitles,
        )
        source = outcome.source_path
        media_info: MediaInfo = await self.downloader.probe(source)
        # 平台字幕模式（v3.8）：下载阶段把原文轨写成 subtitles（ko=原文, zh=""），
        # 后续 AUDIO_PROCESSING / TRANSCRIBING 跳过音频提取与 ASR，但 TRANSLATING
        # 照常进入百炼大模型精翻补齐 zh。
        platform_subtitles: list[SubtitleItem] | None = None
        if task.use_platform_subtitles:
            platform_subtitles = await self._collect_platform_subtitles(
                task_id, task, outcome, duration=media_info.duration
            )
        proxy_path = workdir / "proxy_480p.mp4"
        await self.downloader.make_proxy(
            source_path=source,
            proxy_path=proxy_path,
            duration=media_info.duration,
            on_progress=on_progress,
        )
        # 下载/转码回调生命周期到此结束；推进纪元，使线程桥接队列中尚未执行的
        # 迟到回调全部作废，保证下面写入的 progress=100 是不可被回退的权威终值。
        self._progress_epoch[task_id] = epoch + 1

        update_fields: dict[str, Any] = dict(
            title=outcome.title,
            source_path=str(source),
            proxy_path=str(proxy_path),
            media_info=media_info.to_dict(),
            progress=100.0,
        )
        if platform_subtitles is not None:
            update_fields["subtitles"] = [
                item.model_dump() for item in platform_subtitles
            ]
        await self.db.update_task(task_id, **update_fields)
        # 富元数据（标题/频道/简介/标签/时长）落盘到工作目录，供翻译阶段的
        # 「结合视频画面 + 元数据」看图精翻使用。不进 SQLite、不改 TaskResponse
        # 契约——契约已冻结，元数据只作为任务目录内的中间产物。
        meta_path = workdir / "video_meta.json"
        meta_payload: dict[str, Any] = dict(getattr(outcome, "metadata", {}) or {})
        meta_payload.setdefault("title", outcome.title or "")
        try:
            meta_path.write_text(
                json.dumps(meta_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("写入 video_meta.json 失败（不影响主流程）: %s", exc)
        # 采集完成帧同样只走实时总线（PROGRESS 不落盘），100% 已在 DB 进度落库。
        await self._publish_progress(
            task_id, "采集完成",
            {"progress": 100.0, "media_info": media_info.to_dict()},
        )

    async def _collect_platform_subtitles(
        self,
        task_id: str,
        task: TaskResponse,
        outcome: DownloadOutcome,
        duration: float | None = None,
    ) -> list[SubtitleItem]:
        """v3.8：把下载阶段落盘的单条平台原文轨解析为 SubtitleItem 列表。

        只检查 ``platform_source_file``（不再要求中文轨）；原文写 ``ko``、
        ``zh`` 留空，随后由 TRANSLATING 阶段的大模型精翻补齐。
        """
        source_file = outcome.platform_source_file
        if source_file is None:
            raise TaskConflictError(
                "平台字幕模式已开启，但下载器没有返回原文轨文件（疑似下载器实现不匹配）"
            )
        if not duration:
            try:
                raw_meta = task.media_info or {}
                duration = float(raw_meta.get("duration") or 0.0) or None
            except (TypeError, ValueError):
                duration = None
        try:
            items = await asyncio.to_thread(
                build_source_subtitles_from_file,
                source_file,
                source_language=outcome.platform_source_lang
                or task.source_language
                or "auto",
                duration=duration,
            )
        except PlatformSubtitleError as exc:
            raise TaskConflictError(f"平台字幕解析失败：{exc}") from exc
        if not items:
            raise TaskConflictError("平台字幕原文轨解析结果为空，无法继续")
        await self._publish(
            task_id, EventType.LOG,
            f"已获取平台原文轨 {outcome.platform_source_key or outcome.platform_source_lang}，"
            f"共 {len(items)} 条（将跳过转写，进入大模型精翻）",
            {
                "stage": TaskStatus.DOWNLOADING.value,
                "platform_subtitles": len(items),
                "platform_source_track": outcome.platform_source_key,
            },
        )
        return items

    # ---- 重计算阶段实现 -------------------------------------------------

    def _workdir_of(self, task_id: str, task: TaskResponse) -> Path:
        return Path(task.workdir) if task.workdir else self.tasks_root / task_id

    async def _stage_heavy(self, task_id: str, stage: TaskStatus) -> None:
        """执行一个重计算阶段（调用方已持 ``_heavy_lock``）。"""
        if stage == TaskStatus.AUDIO_PROCESSING:
            await self._stage_audio_processing(task_id)
        elif stage == TaskStatus.TRANSCRIBING:
            await self._stage_transcribing(task_id)
        elif stage == TaskStatus.TRANSLATING:
            await self._stage_translating(task_id)
        elif stage == TaskStatus.RENDERING:
            await self._stage_rendering(task_id)
        else:  # pragma: no cover - 防御性分支
            raise StageNotImplementedError(stage.value)

    async def _stage_audio_processing(self, task_id: str) -> None:
        """裁剪去广告（若有人工剪裁计划）+ 提取 16kHz 标准音频。

        顺序铁律：**先兑现人工剪裁计划，再提音频**——剪裁计划未落地时
        绝不能走断点复用，否则会把裁前原片的音频当成成品复用，字幕时间轴
        与成片整体错位。
        """
        task = await self._require_task(task_id)
        workdir = self._workdir_of(task_id, task)
        asr_input = workdir / _ASR_INPUT_WAV

        await self.db.update_task(
            task_id, status=TaskStatus.AUDIO_PROCESSING, progress=0.0
        )

        # 平台原文轨 / 画面硬字幕模式都不跑 ASR：本阶段只兑现人工剪裁与代理片重建，
        # 不提 16kHz 音频（OCR 在剪裁之后执行，天然对齐剪裁后的时间轴）。
        if task.use_platform_subtitles or task.subtitle_source == "ocr":
            new_source = await self._apply_trim_plan(task_id, task, workdir)
            if new_source is not None:
                task = await self._require_task(task_id)
            await self.db.update_task(task_id, progress=100.0)
            skip_msg = (
                "平台字幕模式：跳过音频提取"
                if task.use_platform_subtitles
                else "画面硬字幕模式：跳过音频提取"
            )
            await self._publish_progress(
                task_id, skip_msg,
                {"progress": 100.0, "stage": TaskStatus.AUDIO_PROCESSING.value},
            )
            return

        # 剪裁计划快照（断点判定必须用**剪裁前**的状态）：计划存在且尚未
        # applied 时，本阶段绝不能走断点复用——否则会把裁前原片的音频当成
        # 成品复用，字幕时间轴与成片整体错位。
        plan_snapshot = self._read_trim_plan(workdir)
        trim_pending = plan_snapshot is not None and not plan_snapshot.get("applied")

        # 人工剪裁计划兑现（幂等）：applied=True 表示已裁过，绝不重复裁。
        new_source = await self._apply_trim_plan(task_id, task, workdir)
        if new_source is not None:
            # 裁后源片路径已变（source_trimmed.mp4），重取任务再提音频。
            task = await self._require_task(task_id)

        # 断点复用：阶段已完成且标准化音频仍在盘，直接复用，不重跑 ffmpeg。
        if (
            not trim_pending
            and TaskStatus.AUDIO_PROCESSING in task.completed_stages
            and asr_input.is_file()
        ):
            await self._publish(
                task_id, EventType.LOG,
                "标准音频已就绪，断点跳过音频处理阶段",
            )
            return

        # 剪裁与代理片重建占掉阶段前 40% 进度，音频提取走 40% ~ 100%。
        # 计划已完全落地（proxy_ready）时本阶段只剩提音频，从 0% 起算。
        span = (
            (0.0, 100.0)
            if plan_snapshot is not None and plan_snapshot.get("proxy_ready")
            else (40.0, 100.0)
            if plan_snapshot is not None
            else (0.0, 100.0)
        )
        await self._prepare_audio_input(task_id, task, workdir, span=span)
        await self.db.update_task(task_id, progress=100.0)
        await self._publish_progress(
            task_id, "标准音频就绪", {"progress": 100.0, "stage": TaskStatus.AUDIO_PROCESSING.value},
        )

    # ---- 人工剪裁计划的物理兑现 ----------------------------------------

    @staticmethod
    def _read_trim_plan(workdir: Path) -> dict[str, Any] | None:
        """读取人工剪裁计划；不存在或损坏时返回 None。"""
        plan_path = workdir / _TRIM_PLAN_FILE
        if not plan_path.is_file():
            return None
        try:
            data = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("剪裁计划 %s 解析失败，按无剪裁处理", plan_path)
            return None
        return data if isinstance(data, dict) else None

    async def _apply_trim_plan(
        self, task_id: str, task: TaskResponse, workdir: Path
    ) -> Path | None:
        """兑现人工剪裁计划：裁原片 → 重建代理片 → 回写媒体信息。

        **幂等护栏**：计划文件里的 ``applied`` 落盘为 true 后，任何环节失败
        再点 retry 都只会重建代理片，**绝不会重复剪裁第二次**。

        返回**路径发生变化**时的新源片路径（仅非 mp4 源片会变），其余情况
        返回 None 表示源片路径未变、调用方无需重取任务。
        """
        plan = self._read_trim_plan(workdir)
        if plan is None:
            return None

        source = Path(task.source_path) if task.source_path else None
        media_info = task.media_info or {}
        duration = float(media_info.get("duration") or 0.0)
        has_audio = bool(media_info.get("has_audio", True))
        on_progress = self._stage_progress(task_id, TaskStatus.AUDIO_PROCESSING)
        # 本轮源片路径是否变化（仅非 mp4 源片会变）：决定调用方要不要重取任务。
        path_changed = False

        # ---- 第一步：物理裁剪（仅一次） ----
        if not plan.get("applied"):
            if source is None or not source.is_file():
                raise TaskConflictError("源视频不存在，无法执行剪裁")
            start = float(plan.get("start") or 0.0)
            end = float(plan.get("end") or 0.0)
            if end - start < _TRIM_MIN_KEEP_SECONDS:
                raise TaskConflictError("保留片段时长不能少于 1 秒")

            await self._publish(
                task_id, EventType.LOG,
                f"正在裁剪保留片段 {start:.1f}s ~ {end:.1f}s",
                {"trim_start": start, "trim_end": end},
            )
            tmp_out = workdir / _TRIM_TEMP_SOURCE
            await self.downloader.trim_video(
                source_path=source,
                output_path=tmp_out,
                start=start,
                end=end,
                has_audio=has_audio,
                duration=duration or None,
                on_progress=self._span_hook(on_progress, 0.0, 25.0),
            )

            # 落点决策：原片不是 mp4（如 webm）时另起 source_trimmed.mp4；
            # 本身就是 mp4 则原子覆盖回原路径，避免留下两份同源文件。
            if source.suffix.lower() == ".mp4":
                new_source = source
                tmp_out.replace(new_source)
            else:
                new_source = workdir / _TRIMMED_SOURCE_NAME
                tmp_out.replace(new_source)
                await self.db.update_task(task_id, source_path=str(new_source))
                path_changed = True

            # 幂等标记先落盘：即使后续代理片重建失败，retry 也不会二次裁剪。
            plan["applied"] = True
            self._write_trim_plan(workdir, plan)

            if new_source != source:
                source.unlink(missing_ok=True)
            source = new_source
            await self._publish(
                task_id, EventType.LOG,
                f"剪裁完成，保留片段已就位：{source.name}",
                {"trimmed_source": str(source)},
            )

        # ---- 平台字幕重映射（仅一次，独立于 applied 的幂等标记） ----
        # 字幕是在下载阶段按**剪裁前**时间轴落库的；剪裁落地后时间轴已失效，
        # 必须同步平移到剪后的源片时间轴。即使物理裁剪此前已完成、这里失败
        # 后重试，也只会在 subtitles_remapped 为假时补做一次。
        if task.use_platform_subtitles and not plan.get("subtitles_remapped"):
            start_plan = float(plan.get("start") or 0.0)
            end_plan = float(plan.get("end") or 0.0)
            current_task = await self._require_task(task_id)
            await self._remap_platform_subtitles(
                task_id, current_task, start_plan, end_plan
            )
            plan["subtitles_remapped"] = True
            self._write_trim_plan(workdir, plan)

        # ---- 第二步：代理片重建（与裁剪解耦，可重复执行） ----
        if not plan.get("proxy_ready"):
            if source is None or not source.is_file():
                raise TaskConflictError("裁剪后的源视频不存在，无法重建代理片")
            proxy_path = workdir / "proxy_480p.mp4"
            await self.downloader.make_proxy(
                source_path=source,
                proxy_path=proxy_path,
                duration=None,
                on_progress=self._span_hook(on_progress, 25.0, 40.0),
            )
            new_media = await self.downloader.probe(source)
            await self.db.update_task(
                task_id,
                source_path=str(source),
                proxy_path=str(proxy_path),
                media_info=new_media.to_dict(),
            )
            # 富元数据里的时长同步更新（供翻译阶段上下文使用）。
            meta_path = workdir / "video_meta.json"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        meta["duration"] = new_media.duration
                        meta_path.write_text(
                            json.dumps(meta, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                except (OSError, json.JSONDecodeError):
                    logger.warning("更新 video_meta.json 时长失败（不影响主流程）")
            # 裁后原片的旧音频作废：删掉可能残留的 asr_input.wav。
            (workdir / _ASR_INPUT_WAV).unlink(missing_ok=True)
            plan["proxy_ready"] = True
            self._write_trim_plan(workdir, plan)

        # 仅在源片路径真的变了时才让调用方重取任务（mp4 原地覆盖路径不变）。
        return source if path_changed else None

    @staticmethod
    def _write_trim_plan(workdir: Path, plan: dict[str, Any]) -> None:
        """原子写回剪裁计划（先写临时文件再替换，避免半截 JSON）。"""
        plan_path = workdir / _TRIM_PLAN_FILE
        tmp_path = plan_path.with_name(plan_path.name + ".part")
        tmp_path.write_text(
            json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp_path.replace(plan_path)

    @staticmethod
    def _span_hook(hook, lo: float, hi: float):
        """把 worker 的 0~100 百分比映射到阶段内的 [lo, hi] 区间。"""

        def _inner(percent: float, message: str) -> None:
            if percent is None or percent < 0:
                hook(lo, message)
            else:
                hook(lo + (hi - lo) * min(float(percent), 100.0) / 100.0, message)

        return _inner

    async def _remap_platform_subtitles(
        self, task_id: str, task: TaskResponse, start: float, end: float
    ) -> None:
        """把平台字幕从剪裁前时间轴平移到剪裁后的源片时间轴（仅一次）。"""
        if not task.subtitles:
            return
        try:
            remapped = remap_subtitles_after_trim(task.subtitles, start, end)
        except PlatformSubtitleError as exc:
            raise TaskConflictError(f"平台字幕剪裁重映射失败：{exc}") from exc
        if not remapped:
            raise TaskConflictError(
                "剪裁保留区间内不包含任何平台字幕，请重新调整剪裁范围或取消剪裁"
            )
        await self.db.update_task(
            task_id, subtitles=[item.model_dump() for item in remapped]
        )
        await self._publish(
            task_id, EventType.LOG,
            f"平台字幕已随剪裁同步平移：保留 {len(remapped)} 条",
            {"stage": TaskStatus.AUDIO_PROCESSING.value, "platform_subtitles": len(remapped)},
        )

    async def _prepare_audio_input(
        self, task_id: str, task: TaskResponse, workdir: Path,
        span: tuple[float, float] = (0.0, 100.0),
    ) -> Path:
        """产出标准化转写输入 ``asr_input.wav``，返回其路径。

        流程：ffmpeg 提取 16kHz 单声道 → 需要时 demucs 分离人声 → 统一改名到
        ``asr_input.wav`` 并删除多余中间音频（只保留一份转写输入）。

        ``span`` 为该步骤在阶段内的进度区间（起, 止）：有人工剪裁时剪裁已
        占用前段进度，音频提取需从区间起点开始接力。
        """
        source = Path(task.source_path) if task.source_path else None
        if source is None or not source.is_file():
            raise TaskConflictError("源视频不存在，无法提取音频")

        lo, hi = span
        wav_end = lo + (hi - lo) * 0.60
        vocal_end = lo + (hi - lo) * 0.95

        asr_input = workdir / _ASR_INPUT_WAV
        on_progress = self._stage_progress(task_id, TaskStatus.AUDIO_PROCESSING)

        wav = await self.asr.audio.extract_wav(
            source, workdir, self._milestone_hook(on_progress, lo, wav_end)
        )
        if wav.resolve() != asr_input.resolve():
            wav.replace(asr_input)

        if task.demucs_enabled:
            vocals = await self.asr.audio.separate_vocals(
                asr_input, workdir, self._milestone_hook(on_progress, wav_end, vocal_end)
            )
            if vocals.resolve() != asr_input.resolve():
                vocals.replace(asr_input)
            # 铁律：人声轨就位后立刻删掉伴奏中间 WAV，只保留一份转写输入。
            (workdir / "audio_16k.wav").unlink(missing_ok=True)
        else:
            on_progress(vocal_end, "音频规格归一完成")
        return asr_input

    def _read_channel(self, workdir: Path) -> str:
        """从 ``video_meta.json`` 读频道名（读不到返回空串，不让元数据问题卡住流水线）。"""
        meta_path = Path(workdir) / "video_meta.json"
        try:
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                return str(meta.get("channel") or "").strip()
        except (OSError, ValueError):
            return ""
        return ""

    def _build_asr_prompt(self, task: TaskResponse, workdir: Path) -> str:
        """组装 mlx-whisper 的 ``initial_prompt``（专名先验，**仅源语种文字**）。

        取三处来源：任务标题、``video_meta.json`` 里的频道名、用户手填术语表
        的原片词汇 key。这些词能显著降低专有名词被音译成乱码的概率。

        **英文过滤铁律**：三处来源里的纯英文片段一律丢弃（详见
        :func:`build_source_prompt`）。英文前缀会毒害自回归先验，把韩日语音
        轨诱导成拉丁字母幻觉乱码，这是字幕翻译质量最脏的根因之一。

        **长度铁律：总长不超过 160 字符**——提示词过长会挤占模型对音频本身的
        注意力，反而拉低转写质量。
        """
        return build_source_prompt(
            task.title or "",
            self._read_channel(workdir),
            task.glossary or {},
        )

    def _build_asr_context(self, task: TaskResponse, workdir: Path) -> str:
        """组装百炼 filetrans 的可选背景提示（``input.context``）。

        **v3.2 净化铁律**：``context`` 只允许出现源语种（韩文 / 日文）专名，
        且**不带任何中文模板标签**。早期实现传的是
        ``节目背景：SNL KOREA Coupang Play；节目频道：youtube；专有词汇：쿠팡``
        ——中文说明句式与纯英文频道名会让云端 ASR 把「输出中文/拉丁字母」当作
        上下文先验，片头 BGM 因此被幻听成 ``2 ,000원 shine`` 这类鬼畜碎词，
        正是本次字幕脏乱的根因之一。

        现在只提取标题与术语表里的**源语种文字片段**（去重保序、空格拼接），
        没有有效源语种专名时返回空串，调用方据此**完全不传** ``context``。
        """
        return build_asr_context(task.title or "", task.glossary or {})

    async def _stage_transcribing(self, task_id: str) -> None:
        """语音转写，产出字幕列表并落库。

        引擎由 :func:`app.workers.asr.resolve_asr_engine` 决定：

        - ``bailian_filetrans``：云端百炼长音频高精度转写（需 VPS 音频中转）；
        - ``mlx_whisper``：本地子进程转写。

        显式指定云端却缺配置时**直接失败**（配置错误必须让人看见）；
        云端运行期失败则**回退本地 mlx-whisper**，保证流水线不中断。
        """
        task = await self._require_task(task_id)
        workdir = self._workdir_of(task_id, task)
        asr_input = workdir / _ASR_INPUT_WAV

        # 平台字幕模式：字幕在下载阶段已由字幕轨落库，本阶段整体跳过（不跑 ASR、
        # 也不重新提取 16kHz 音频）。
        if task.use_platform_subtitles:
            if not task.subtitles:
                raise TaskConflictError(
                    "平台字幕模式缺少字幕数据：请重新下载或在新建任务时取消勾选平台字幕"
                )
            await self._publish(
                task_id, EventType.LOG,
                f"平台字幕模式：跳过语音转写（已有 {len(task.subtitles)} 条字幕）",
                {"stage": TaskStatus.TRANSCRIBING.value},
            )
            await self.db.update_task(task_id, progress=100.0)
            return

        # 画面硬字幕模式：跳过 ASR（不提取音频），在剪裁后的源片上做 OCR 提取硬字幕。
        if task.subtitle_source == "ocr":
            # 断点：OCR 阶段已完成、字幕非空，且下游未留下「已翻译/已审校」断点时才跳过。
            # 如果下游断点仍在（例如之前的 OCR 结果已有翻译/审校），则重跑 OCR：
            # 下面会清掉 TRANSLATING/AWAITING_REVIEW 断点与旧翻译警告，让新字幕重新走翻译。
            has_downstream_checkpoint = any(
                stage in task.completed_stages
                for stage in (TaskStatus.TRANSLATING, TaskStatus.AWAITING_REVIEW)
            )
            if (
                TaskStatus.TRANSCRIBING in task.completed_stages
                and task.subtitles
                and not has_downstream_checkpoint
            ):
                await self._publish(
                    task_id, EventType.LOG,
                    f"硬字幕已存在，断点跳过硬字幕识别阶段（已有 {len(task.subtitles)} 条字幕）",
                )
                await self.db.update_task(task_id, progress=100.0)
                return
            await self.db.update_task(
                task_id, status=TaskStatus.TRANSCRIBING, progress=0.0
            )
            await self._publish(
                task_id, EventType.LOG,
                "画面硬字幕模式：跳过语音转写，开始硬字幕 OCR 提取",
                {"stage": TaskStatus.TRANSCRIBING.value, "hardsub_roi": task.hardsub_roi},
            )
            on_progress = self._stage_progress(task_id, TaskStatus.TRANSCRIBING)
            items = await self._extract_hardsub(task_id, task, workdir, on_progress)
            # 重新跑 OCR 后字幕内容可能变化：清掉下游断点（翻译/审校）与旧翻译警告，
            # 让流水线继续执行翻译、审校，而不是被旧断点误判为已完成而跳过。
            remaining_stages = [
                s.value
                for s in task.completed_stages
                if s not in (TaskStatus.TRANSLATING, TaskStatus.AWAITING_REVIEW)
            ]
            await self.db.update_task(
                task_id,
                subtitles=[item.model_dump() for item in items],
                progress=100.0,
                completed_stages=remaining_stages,
                translation_warning="",
            )
            await self._publish_progress(
                task_id, f"硬字幕识别完成，共 {len(items)} 条",
                {"progress": 100.0, "stage": TaskStatus.TRANSCRIBING.value},
            )
            return

        # 断点：阶段已完成且字幕已落库则跳过。
        has_downstream_checkpoint = any(
            stage in task.completed_stages
            for stage in (TaskStatus.TRANSLATING, TaskStatus.AWAITING_REVIEW)
        )
        if (
            TaskStatus.TRANSCRIBING in task.completed_stages
            and task.subtitles
            and not has_downstream_checkpoint
        ):
            await self._publish(task_id, EventType.LOG, "字幕已存在，断点跳过转写阶段")
            return

        await self.db.update_task(
            task_id, status=TaskStatus.TRANSCRIBING, progress=0.0
        )
        on_progress = self._stage_progress(task_id, TaskStatus.TRANSCRIBING)
        try:
            # 自愈：标准音频缺失（上一轮转写后已按铁律删除）时重新提取一次。
            if not asr_input.is_file():
                await self._publish(
                    task_id, EventType.LOG, "标准音频缺失，重新提取以继续转写"
                )
                await self._prepare_audio_input(task_id, task, workdir)
            # 引擎解析失败（显式云端却缺配置）在这里抛出，**不回退**本地。
            engine = resolve_asr_engine()
            # VAD 语音活动检测（屏蔽纯音乐段）：ASR 链路统一开关，读 env KCLIP_ASR_VAD（默认 True）。
            vad_enabled = env_flag("KCLIP_ASR_VAD", True)
            if vad_enabled:
                if task.demucs_enabled:
                    await self._publish(
                        task_id, EventType.LOG,
                        "已启用 Demucs 人声分离 + VAD 语音切片（屏蔽纯音乐段，提升轻声台词召回）",
                    )
                else:
                    await self._publish(
                        task_id, EventType.LOG,
                        "已启用 VAD 语音切片（屏蔽纯音乐段，提升轻声台词召回）",
                    )
            if engine == ASR_ENGINE_BAILIAN:
                items = await self._transcribe_with_bailian(
                    task_id, task, workdir, asr_input, on_progress,
                    vad_enabled=vad_enabled,
                )
            else:
                items = await self._call_transcribe_audio(
                    self.asr, asr_input, workdir,
                    self._milestone_hook(on_progress, 10.0, 95.0),
                    initial_prompt=self._build_asr_prompt(task, workdir),
                    language=task.source_language,
                    vad_enabled=vad_enabled,
                    demucs_enabled=task.demucs_enabled,
                )
        finally:
            # 铁律：转写结束（成功或失败）立即删除临时 WAV，释放 512GB SSD 空间。
            asr_input.unlink(missing_ok=True)

        if not items:
            raise TaskConflictError("转写结果为空，未生成任何字幕")

        # 重新跑 ASR 后字幕内容可能变化：与 OCR 分支一致，清掉下游断点（翻译/审校）
        # 与旧翻译警告，让流水线继续执行翻译、审校，避免被旧断点误判为已完成。
        remaining_stages = [
            s.value
            for s in task.completed_stages
            if s not in (TaskStatus.TRANSLATING, TaskStatus.AWAITING_REVIEW)
        ]
        await self.db.update_task(
            task_id,
            subtitles=[item.model_dump() for item in items],
            progress=100.0,
            completed_stages=remaining_stages,
            translation_warning="",
        )
        await self._publish_progress(
            task_id, f"字幕生成完成，共 {len(items)} 条",
            {"progress": 100.0, "stage": TaskStatus.TRANSCRIBING.value},
        )

    async def _extract_hardsub(
        self,
        task_id: str,
        task: TaskResponse,
        workdir: Path,
        on_progress: Any,
    ) -> list[SubtitleItem]:
        """画面硬字幕 OCR：在剪裁后的源片上检测、裁图并调用百炼视觉模型抄写原文。"""
        source: Path | None = Path(task.source_path) if task.source_path else None
        if source is None or not source.is_file():
            proxy = Path(task.proxy_path) if task.proxy_path else None
            if proxy is not None and proxy.is_file():
                source = proxy
            else:
                raise TaskConflictError("画面硬字幕模式缺少可用的视频文件：请重新下载或重试")
        caps = await self.renderer.probe_capabilities()
        ffmpeg = caps.get("path") or shutil.which("ffmpeg")
        ffprobe = caps.get("ffprobe_path") or shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            raise TaskConflictError("画面硬字幕模式需要 ffmpeg 与 ffprobe：请安装 ffmpeg-full 后重试")
        duration = float((task.media_info or {}).get("duration") or 0.0) or None
        await self._publish(
            task_id, EventType.LOG,
            f"画面硬字幕 OCR：源片 {source.name}，ROI 预设 {task.hardsub_roi}",
            {"stage": TaskStatus.TRANSCRIBING.value, "hardsub_roi": task.hardsub_roi},
        )
        return await hardsub_ocr.extract_hardsub_subtitles(
            ffmpeg,
            ffprobe,
            source,
            duration,
            task.hardsub_roi,
            source_language=task.source_language,
            on_progress=on_progress,
        )

    async def _transcribe_with_bailian(
        self,
        task_id: str,
        task: TaskResponse,
        workdir: Path,
        asr_input: Path,
        on_progress: Any,
        vad_enabled: bool = True,
    ) -> list[SubtitleItem]:
        """走云端百炼长音频转写；失败时回退本地 mlx-whisper。

        回退策略只针对**运行期故障**（网络/超时/百炼报错）。配置缺失已在
        :func:`resolve_asr_engine` 阶段直接报错，不走这里。
        """
        try:
            return await self._call_transcribe_audio(
                self.bailian_asr,
                asr_input, workdir, self._milestone_hook(on_progress, 10.0, 95.0),
                context=self._build_asr_context(task, workdir),
                language=task.source_language,
                vad_enabled=vad_enabled,
                demucs_enabled=task.demucs_enabled,
            )
        except ASRError as exc:
            detail = self._scrub_secrets(str(exc))
            logger.warning("云端 ASR 失败，回退本地 mlx-whisper：%s", detail)
            await self._publish(
                task_id, EventType.LOG, f"云端转写失败，回退本地转写：{detail}"
            )
            return await self._call_transcribe_audio(
                self.asr,
                asr_input, workdir, self._milestone_hook(on_progress, 10.0, 95.0),
                initial_prompt=self._build_asr_prompt(task, workdir),
                language=task.source_language,
                vad_enabled=vad_enabled,
                demucs_enabled=task.demucs_enabled,
            )

    @staticmethod
    async def _call_transcribe_audio(
        worker: Any,
        *args: Any,
        vad_enabled: bool = True,
        demucs_enabled: bool | None = None,
        **kwargs: Any,
    ) -> list[SubtitleItem]:
        """调用 ASR 工作器的 ``transcribe_audio``，按签名兼容地透传 ``vad_enabled`` / ``demucs_enabled``。

        自定义测试桩 / 旧子类若未声明 ``vad_enabled`` / ``demucs_enabled`` 也不抛 TypeError（向后兼容）。
        """
        try:
            params = inspect.signature(worker.transcribe_audio).parameters.values()
            names = {p.name for p in params}
            var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        except (TypeError, ValueError):
            names = set()
            var_kw = False
        if "vad_enabled" in names or var_kw:
            kwargs["vad_enabled"] = vad_enabled
        if demucs_enabled is not None and ("demucs_enabled" in names or var_kw):
            kwargs["demucs_enabled"] = demucs_enabled
        return await worker.transcribe_audio(*args, **kwargs)

    @staticmethod
    def _scrub_secrets(text: str) -> str:
        """把环境里的 API Key / 中转 Token 明文替换为 ``***``（日志与事件共用）。"""
        out = text or ""
        for key in (
            os.environ.get("DASHSCOPE_API_KEY"),
            os.environ.get("KCLIP_LLM_API_KEY"),
            os.environ.get("KCLIP_ASR_RELAY_TOKEN"),
        ):
            if key:
                out = out.replace(key, "***")
        return out

    @staticmethod
    def _pick_translation_video(task: TaskResponse) -> Path | None:
        """挑一段用于「看图」的视频：代理片优先（体积小、够看清字幕与花字）。

        代理片不存在（下载阶段被清缓存）时回退源视频；都没有则返回 None，
        翻译降级为纯文本方式。
        """
        proxy = Path(task.proxy_path) if task.proxy_path else None
        if proxy is not None and proxy.is_file():
            return proxy
        source = Path(task.source_path) if task.source_path else None
        if source is not None and source.is_file():
            return source
        return None

    @staticmethod
    def _load_video_meta(workdir: Path) -> dict[str, Any]:
        """读取下载阶段落盘的 ``video_meta.json``（标题/频道/简介/标签/时长）。"""
        meta_path = workdir / "video_meta.json"
        try:
            if not meta_path.is_file():
                return {}
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _show_brief_path(workdir: Path) -> Path:
        """翻译阶段背景简报的落盘位置（与 ``video_meta.json`` 同级的中间产物）。"""
        return workdir / "show_brief.txt"

    @classmethod
    def _save_show_brief(cls, workdir: Path, show_brief: str) -> None:
        """把翻译阶段的整集背景简报落盘，供日后手动重生成发布文案时复用。

        不落盘的话，``show_brief`` 只活在 translator 的内存上下文里：进程重启后
        用户在导出面板点「重新生成」就再也拿不到剧情背景，文案质量会明显变差。
        """
        brief = (show_brief or "").strip()
        if not brief:
            return
        try:
            cls._show_brief_path(workdir).write_text(brief, encoding="utf-8")
        except OSError as exc:
            # 中间产物写不进去不影响主流程，只是手动重生成少了背景信息。
            logger.warning("写入 show_brief.txt 失败（不影响主流程）: %s", exc)

    @classmethod
    def _load_show_brief(cls, workdir: Path) -> str:
        """读取翻译阶段落盘的背景简报；没有就返回空串。"""
        path = cls._show_brief_path(Path(workdir))
        try:
            if not path.is_file():
                return ""
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    async def _stage_translating(self, task_id: str) -> None:
        """字幕翻译（阿里云百炼看图精翻），落库带中文字幕。"""
        task = await self._require_task(task_id)
        workdir = self._workdir_of(task_id, task)

        # 断点：翻译阶段已完成则跳过（重复翻译会白烧一次云端算力）。
        if TaskStatus.TRANSLATING in task.completed_stages:
            await self._publish(task_id, EventType.LOG, "翻译已完成，断点跳过翻译阶段")
            # 解说模式兜底：若上一轮没留下分镜脚本（例如翻译完成后才切的模式），
            # 这里补一次规划，避免渲染阶段因分镜为空而失败。
            if task.creation_mode == "narration" and not task.narration_segments:
                await self._plan_narration(
                    task_id=task_id,
                    task=task,
                    subtitles=task.subtitles,
                    duration=float((task.media_info or {}).get("duration") or 0.0),
                )
            # v3.4：老任务（v3.4 之前跑完翻译）没有发布文案，断点续跑时顺手补一次。
            # 断点场景下进程级单例 translator.last_visual_context 可能是别的任务的
            # 剧情简报（或进程重启后为空），这里不复用单例，改从本任务工作目录的
            # show_brief.txt 读取（_maybe_generate_publish_meta 内处理），杜绝串台。
            if task.publish_meta is None and task.subtitles:
                await self._maybe_generate_publish_meta(
                    task_id=task_id,
                    task=task,
                    subtitles=task.subtitles,
                    workdir=workdir,
                    use_translator_context=False,
                )
            return
        if not task.subtitles:
            raise TaskConflictError("尚无字幕可翻译")

        await self.db.update_task(
            task_id, status=TaskStatus.TRANSLATING, progress=0.0
        )
        on_progress = self._stage_progress(task_id, TaskStatus.TRANSLATING)
        # 看图精翻的三件套输入：视频画面（代理片优先，体积小）、时长、元数据。
        video_path = self._pick_translation_video(task)
        # v3.8：平台原文轨任务默认仍传 video_path（保留看图识别人名/花字能力）；
        # 设 KCLIP_PLATFORM_SUBS_VISION=0 时传 None，让 Pass 1 走纯文本摘要，
        # 实现极速纯文本精翻。
        if task.use_platform_subtitles and not env_flag("KCLIP_PLATFORM_SUBS_VISION", True):
            video_path = None
        duration = None
        if task.media_info:
            try:
                duration = float(task.media_info.get("duration"))
            except (TypeError, ValueError):
                duration = None
        video_meta = self._load_video_meta(workdir)
        text_model = getattr(self.translator, "text_model", "")
        start_msg = (
            f"开始翻译：待译={len(task.subtitles)} 条，"
            f"源语种={task.source_language}，文本模型={text_model}"
        )
        logger.info(start_msg)
        await self._publish(
            task_id, EventType.LOG, start_msg,
            {
                "stage": TaskStatus.TRANSLATING.value,
                "subtitle_count": len(task.subtitles),
                "source_language": task.source_language,
                "text_model": text_model,
            },
        )
        translated = await self.translator.translate(
            task.subtitles,
            glossary=task.glossary,
            on_progress=on_progress,
            video_path=video_path,
            workdir=workdir,
            duration=duration,
            video_meta=video_meta,
            source_language=task.source_language,
            allow_bgm=(task.subtitle_source != "ocr"),
        )

        await self.db.update_task(
            task_id,
            subtitles=[item.model_dump() for item in translated],
            progress=100.0,
        )
        # 静默失败防御：模型漏译时 translator 会回退原片原文，字幕表面上
        # "翻译完成"却仍是原片语言。必须显式广播，避免用户误以为已译好。
        # 精确口径用 translator.last_fallback_ids（真兜底）；另有启发式
        # 「译文与原文恰好相同」（如专有名词 I）单独提示人工确认，不误报成未译。
        fallback_ids = list(getattr(self.translator, "last_fallback_ids", []))
        untranslated_ids = list(getattr(self.translator, "last_untranslated_ids", fallback_ids))
        if fallback_ids or untranslated_ids:
            # 方案 B：把「未翻译」显式落库到翻译警告字段，前端展示并阻止当作译好成品。
            warn_ids = untranslated_ids or fallback_ids
            warn_msg = (
                f"警告：{len(fallback_ids)}/{len(translated)} 条字幕未获得中文译文，"
                f"已保留原片原文（ids={fallback_ids[:10]}）"
            )
            last_batch_error = str(
                getattr(self.translator, "last_batch_error", "") or ""
            ).strip()
            if last_batch_error:
                warn_msg = f"{warn_msg}；原因：{last_batch_error}"
            await self.db.update_task(task_id, translation_warning=warn_msg)
            await self._publish(
                task_id, EventType.LOG, warn_msg,
                {"untranslated_ids": warn_ids[:50]},
            )
        else:
            await self.db.update_task(task_id, translation_warning="")
            same = [
                item.id for item in translated
                if item.zh.strip() == item.ko.strip() and item.ko.strip()
            ]
            if same:
                await self._publish(
                    task_id, EventType.LOG,
                    f"提示：{len(same)} 条字幕译文与原文相同"
                    f"（ids={same[:10]}），请人工确认是否需要改译",
                )
        await self._publish_progress(
            task_id, f"翻译完成，共 {len(translated)} 条字幕",
            {"progress": 100.0, "stage": TaskStatus.TRANSLATING.value},
        )

        # v3.4：翻译落库后自动生成发布文案（标题/简介/标签）。
        # 放在 narration 规划之前，因为它只依赖字幕，越早生成用户越早看到。
        await self._maybe_generate_publish_meta(
            task_id=task_id,
            task=task,
            subtitles=translated,
            workdir=workdir,
        )

        # AI 解说混剪模式：翻译完成后紧接着跑导演规划，产出分镜脚本。
        # 复用 translator 本次 Pass 1 的剧情简报与画面台账（translator.last_visual_context），
        # **避免重复抽关键帧多花一次视觉 API 费用**。
        if task.creation_mode == "narration":
            await self._plan_narration(
                task_id=task_id,
                task=task,
                subtitles=translated,
                duration=duration or 0.0,
            )

    async def _plan_narration(
        self,
        *,
        task_id: str,
        task: TaskResponse,
        subtitles: list[SubtitleItem],
        duration: float,
    ) -> None:
        """AI 导演规划解说分镜并落库（仅 narration 模式）。"""
        context = dict(getattr(self.translator, "last_visual_context", {}) or {})
        show_brief = str(context.get("show_brief") or "")
        scene_notes = context.get("scene_notes") or []
        await self._publish(
            task_id, EventType.LOG, "AI 导演正在规划解说分镜脚本",
            {"stage": "narration_plan"},
        )
        segments = await self.planner.plan(
            subtitles=subtitles,
            duration=duration,
            show_brief=show_brief,
            scene_notes=scene_notes,
            source_language=task.source_language,
        )
        await self.db.update_task(
            task_id,
            narration_segments=[seg.model_dump() for seg in segments],
        )
        narration_count = sum(1 for s in segments if s.kind == "narration")
        await self._publish(
            task_id,
            EventType.LOG,
            f"解说脚本已生成：共 {len(segments)} 段（旁白 {narration_count} 段 / "
            f"原声 {len(segments) - narration_count} 段）",
            {"stage": "narration_plan", "segments": len(segments)},
        )

    async def _maybe_generate_publish_meta(
        self,
        *,
        task_id: str,
        task: TaskResponse,
        subtitles: list[SubtitleItem],
        workdir: Path,
        use_translator_context: bool = True,
    ) -> None:
        """翻译阶段的可选补充：自动生成发布文案并落库（v3.4）。

        **容错铁律**：这是锦上添花的环节，任何异常（网络、限流、模型输出
        不合规）都只打 ``warning`` 并推一条提示日志，**绝不阻断**翻译与后续
        渲染。用户随时可以在界面上点「生成发布文案」重来一次。

        ``use_translator_context=False`` 时**不读取** ``translator.last_visual_context``
        （断点续跑时单例里残留的可能是别的任务的剧情简报，读了就会串台），
        改从本任务 ``workdir/show_brief.txt`` 读取（``_load_show_brief``），
        没有该文件时按空串处理、也不落盘。
        """
        if not subtitles:
            return
        show_brief = ""
        if use_translator_context:
            context = dict(getattr(self.translator, "last_visual_context", {}) or {})
            show_brief = str(context.get("show_brief") or "")
            # 顺手落盘：手动「重新生成」在进程重启后仍能用上整集剧情背景。
            self._save_show_brief(workdir, show_brief)
        else:
            # 断点/跨任务防护：只信本任务落盘过的简报，绝不读进程级单例。
            show_brief = self._load_show_brief(workdir)
        try:
            publish_meta = await self.translator.generate_publish_meta(
                subtitles,
                title=task.title or "",
                show_brief=show_brief,
                video_meta=self._load_video_meta(workdir),
                source_language=task.source_language,
                creation_mode=task.creation_mode,
            )
        except Exception as exc:  # noqa: BLE001
            # 刻意捕获所有异常：translator 在鉴权/限流/JSON/空结果各分支抛的类型
            # 并不统一，漏掉一种就会让一次文案生成失败拖垮整条翻译链路。
            logger.warning(
                "发布文案自动生成失败（不影响翻译与渲染）：%s",
                str(exc)[:300],
            )
            await self._publish(
                task_id,
                EventType.LOG,
                "提示：发布文案自动生成未成功，可在导出面板手动点击「生成发布文案」重试",
            )
            return

        await self.db.update_task(task_id, publish_meta=publish_meta)
        await self._publish(
            task_id,
            EventType.LOG,
            "发布文案（标题/简介/标签）已生成",
            {
                "stage": "publish_meta",
                "titles": len(publish_meta.titles),
                "tags": len(publish_meta.tags),
            },
        )

    def _resolve_bgm_path(self, recipe: RemixRecipe, workdir: Path) -> Path | None:
        """按配方解析 BGM 路径：未选曲、音量为 0、曲目缺失都返回 ``None``。

        曲库曲目随产品分发，这里只负责把选中曲目复制进任务工作目录，
        让渲染阶段完全自包含（不依赖安装目录在渲染时仍然可读）。
        """
        effects = recipe.effects
        if not effects.bgm_key or effects.bgm_volume <= 0:
            return None
        try:
            path = bgm_library.stage_track(effects.bgm_key, workdir)
        except OSError as exc:
            logger.warning("BGM 曲目准备失败（key=%s）: %s", effects.bgm_key, exc)
            return None
        if path is None:
            logger.warning("BGM 曲目不存在（key=%s），本次渲染不加 BGM", effects.bgm_key)
        return path

    async def _stage_rendering(self, task_id: str) -> None:
        """成片渲染：重新读库拿审校后的字幕与配方，烧录字幕输出成片。"""
        # 铁律：渲染前重新读一次 DB，拿人工校对后的字幕与二创配方。
        task = await self._require_task(task_id)
        workdir = self._workdir_of(task_id, task)

        # 方案 B：存在未获得中文译文的字幕行时，禁止把原文当作成品静默渲染。
        # 该检查放在最前（早于源片检查），保证提示始终指向真正要解决的问题。
        warning = (task.translation_warning or "").strip()
        if warning:
            raise TaskConflictError(
                f"存在未获得中文译文的字幕行，拒绝渲染：{warning}；"
                "请在审校页补齐译文或重新翻译后再渲染"
            )

        source = Path(task.source_path) if task.source_path else None
        if source is None or not source.is_file():
            raise TaskConflictError("源视频不存在（可能已被清理缓存），无法渲染")
        if not task.subtitles:
            raise TaskConflictError("字幕为空，无法渲染")
        recipe = task.recipe or RemixRecipe()
        duration = float((task.media_info or {}).get("duration") or 0.0)
        if duration <= 0:
            raise TaskConflictError("缺少源视频时长信息，无法渲染")

        await self.db.update_task(task_id, status=TaskStatus.RENDERING, progress=0.0)
        on_progress = self._stage_progress(task_id, TaskStatus.RENDERING)

        output_path = workdir / _OUTPUT_FILE

        # 分流：解说混剪模式走「TTS 配音 → FFmpeg 混剪 → 统一渲染」三步；
        # 字幕精翻模式保持既有行为，一行不改。
        if task.creation_mode == "narration":
            await self._render_narration(
                task_id=task_id,
                task=task,
                workdir=workdir,
                source=source,
                recipe=recipe,
                output_path=output_path,
                on_progress=on_progress,
            )
        else:
            ass_path = workdir / _ASS_FILE
            ass_subtitles = task.subtitles
            speed = float(recipe.effects.speed)
            if abs(speed - 1.0) > 1e-9 and speed > 0:
                # 成片按 setpts=PTS/speed（视频）与 atempo=speed（音频）变速；
                # ASS 时间轴必须同步除以 speed，且用副本，绝不改 DB 原字幕对象。
                ass_subtitles = [
                    item.model_copy(
                        update={
                            "start": round(item.start / speed, 3),
                            "end": round(
                                max(item.start / speed + 0.05, item.end / speed), 3
                            ),
                        }
                    )
                    for item in task.subtitles
                ]
                speed_msg = f"ASS 时间轴已按 speed={speed:g} 缩放"
                logger.info(speed_msg)
                await self._publish(task_id, EventType.LOG, speed_msg)
            build_ass_file(
                ass_subtitles, recipe.subtitle_style, recipe.output_preset, ass_path
            )
            await self.renderer.render(
                source_path=source,
                ass_path=ass_path,
                output_path=output_path,
                recipe=recipe,
                duration=duration,
                bgm_path=self._resolve_bgm_path(recipe, workdir),
                on_progress=on_progress,
            )
            await self.db.update_task(
                task_id, progress=100.0, output_path=str(output_path)
            )
            await self._publish_progress(
                task_id, "渲染完成", {"progress": 100.0, "stage": TaskStatus.RENDERING.value},
            )

        # 封面：成片出来后再做，纯本地 FFmpeg 选帧合成，失败不影响成片交付。
        # 用户手填过的封面标题要透传：重新渲染时别把人家写的字冲掉。
        await self._generate_cover(
            task_id, workdir, recipe, cover_title=task.cover_title
        )

    async def _generate_cover(
        self,
        task_id: str,
        workdir: Path,
        recipe: RemixRecipe,
        cover_title: str | None = None,
    ) -> None:
        """为成片生成封面图并登记路径。

        全程本地工具（FFmpeg 选帧 + drawtext 叠字），不调用任何模型；
        失败只告警，绝不把已渲染好的成片拖成失败任务。

        ``cover_title`` 给定时用它当封面标题（用户手填的那行字），
        为 ``None`` 时回落到配方里的顶部标题。
        """
        video_path = workdir / _OUTPUT_FILE
        if not video_path.is_file():
            return
        cover_path = workdir / _COVER_FILE
        try:
            extra: dict[str, str] = {}
            if cover_title is not None:
                extra["title"] = cover_title
            await self.renderer.render_cover(
                video_path=video_path,
                output_path=cover_path,
                recipe=recipe,
                **extra,
            )
        except Exception as exc:  # noqa: BLE001 —— 封面失败不该影响成片
            logger.warning("封面生成失败（不影响成片）: %s", exc)
            return
        await self.db.update_task(task_id, cover_path=str(cover_path))
        logger.info("封面已生成: %s", cover_path)

    async def regenerate_cover(self, task_id: str, title: str) -> dict[str, str]:
        """按用户手填的标题重新生成封面图。

        与成片顶部标题各存各的：这里只改封面，不动配方，也不动已渲染的成片。
        全程本地工具（FFmpeg 选帧 + drawtext 叠字），不调用任何模型。
        """
        task = await self._require_task(task_id)
        workdir = self._workdir_of(task_id, task)
        video_path = workdir / _OUTPUT_FILE
        if not video_path.is_file():
            raise CoverUnavailableError(
                "成片已被清理（清理缓存或删任务），无法重新生成封面"
            )
        cover_path = workdir / _COVER_FILE
        try:
            await self.renderer.render_cover(
                video_path=video_path,
                output_path=cover_path,
                recipe=task.recipe or RemixRecipe(),
                title=title,
            )
        except Exception as exc:  # noqa: BLE001 —— 对外报可读原因
            raise CoverRenderError(f"封面生成失败：{exc}") from exc
        await self.db.update_task(
            task_id, cover_path=str(cover_path), cover_title=title.strip()
        )
        logger.info("封面已重新生成（标题=%r）: %s", title, cover_path)
        return {"cover_path": str(cover_path), "cover_title": title.strip()}

    async def _render_narration(
        self,
        *,
        task_id: str,
        task: TaskResponse,
        workdir: Path,
        source: Path,
        recipe: RemixRecipe,
        output_path: Path,
        on_progress: Any,
    ) -> None:
        """AI 解说混剪渲染（方案 A：旁白压底原声 + 全程保留原片中文字幕）。

        流程：TTS 合成旁白 → FFmpeg 混剪成中间视频流 → 统一走现有渲染器
        应用二创配方输出 1080p 成片。临时产物在 finally 中无条件清理。
        """
        segments = list(task.narration_segments or [])
        if not segments:
            raise TaskConflictError("解说分镜为空，无法渲染，请先生成或补全解说脚本")

        tts_dir = workdir / _TTS_TEMP_DIR
        narrated_path = workdir / _NARRATED_SOURCE
        try:
            tts_dir.mkdir(parents=True, exist_ok=True)
            voice = (task.tts_voice or "Vivian").strip() or "Vivian"

            # 1) 为所有旁白段合成 TTS 音频。
            tts_paths: dict[int, Path] = {}
            narration_segments = [
                seg
                for seg in segments
                if seg.kind == "narration" and seg.narration_text.strip()
            ]
            for index, seg in enumerate(narration_segments):
                if on_progress:
                    on_progress(
                        2.0 + 8.0 * index / max(len(narration_segments), 1),
                        f"正在合成解说配音 {index + 1}/{len(narration_segments)}",
                    )
                wav_path = tts_dir / f"tts_{seg.id:03d}.wav"
                await self.tts.synthesize_to_wav(
                    seg.narration_text.strip(), voice=voice, out_path=wav_path
                )
                tts_paths[seg.id] = wav_path

            # 2) FFmpeg 混剪：旁白段压低原声到 15%，画面窗口与 TTS 时长严格对齐；
            #    原声段保留 100% 原音。
            if on_progress:
                on_progress(12.0, "正在按解说脚本混剪画面与配音")
            assemble_result = await self.assembler.assemble(
                source_path=source,
                segments=segments,
                subtitles=task.subtitles,
                output_path=narrated_path,
                tts_paths=tts_paths,
                temp_dir=workdir,
                on_progress=lambda pct, msg: on_progress(
                    12.0 + 60.0 * float(pct) / 100.0, msg
                )
                if on_progress
                else None,
            )

            # 3) 用重映射后的字幕编译 ASS，走现有渲染器统一套用二创配方。
            ass_path = workdir / _ASS_FILE
            build_ass_file(
                assemble_result.subtitles,
                recipe.subtitle_style,
                recipe.output_preset,
                ass_path,
            )
            # 混剪模式强制 speed=1.0：此时 TTS 与画面的绝对等长关系已经对齐，
            # 再整体加速会把刚对好的语速拉快、逼出变声。
            narrate_recipe = recipe.model_copy(deep=True)
            narrate_recipe.effects.speed = 1.0
            await self.renderer.render(
                source_path=assemble_result.video_path,
                ass_path=ass_path,
                output_path=output_path,
                recipe=narrate_recipe,
                duration=assemble_result.duration,
                bgm_path=self._resolve_bgm_path(narrate_recipe, workdir),
                # 混剪已占用 12%~72%，把渲染器的 0~100% 折算进 72%~98%，
                # 否则进度条会在渲染阶段整段回退（用户看到的「进度倒退/卡住」）。
                on_progress=(
                    lambda pct, msg: on_progress(
                        72.0 + 26.0 * float(pct) / 100.0, msg
                    )
                )
                if on_progress
                else None,
            )
        finally:
            # 无条件清理临时产物，不占 SSD。
            shutil.rmtree(tts_dir, ignore_errors=True)
            narrated_path.unlink(missing_ok=True)

        await self.db.update_task(
            task_id, progress=100.0, output_path=str(output_path)
        )
        await self._publish_progress(
            task_id, "渲染完成", {"progress": 100.0, "stage": TaskStatus.RENDERING.value},
        )

    # ---- 人工校对与渲染触发 ---------------------------------------------

    async def update_recipe(self, task_id: str, recipe: RemixRecipe) -> TaskResponse:
        """更新二创配方（人工校对阶段）。运行中的任务禁止修改。"""
        task = await self._require_task(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法修改二创配方")
        await self.db.update_task(task_id, recipe=recipe)
        await self._publish(
            task_id, EventType.LOG,
            f"二创配方已更新（{recipe.output_preset}）",
        )
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def update_subtitles(
        self, task_id: str, subtitles: list[SubtitleItem]
    ) -> TaskResponse:
        """整体替换字幕（人工校对阶段）。运行中的任务禁止修改。"""
        task = await self._require_task(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法修改字幕")
        await self.db.update_task(
            task_id, subtitles=[item.model_dump() for item in subtitles]
        )
        # 方案 B：人工补齐译文后解除渲染阻断。只要每条字幕都有了非空 zh，-
        # 就清空「未获得中文译文」警告（OCR 空译文/原样保留译文均视为已补）。
        if subtitles and all(item.zh.strip() for item in subtitles):
            try:
                await self.db.update_task(task_id, translation_warning="")
            except Exception:  # noqa: BLE001
                pass
        await self._publish(
            task_id, EventType.LOG, f"字幕已更新，共 {len(subtitles)} 条"
        )
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def generate_publish_meta(self, task_id: str) -> TaskResponse:
        """手动生成 / 重刷发布文案（标题 · 简介 · 标签）。

        支持 ``AWAITING_REVIEW`` / ``COMPLETED`` / ``FAILED`` 等**任何已有字幕
        的静态任务**：直接用当前库里的 ``task.subtitles``（含人工校对修改）与
        ``video_meta.json`` 重新生成并持久化。运行中的任务无法预测其字幕会
        变成什么样，直接拒绝。
        """
        task = await self._require_task(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法生成发布文案")
        if not task.subtitles:
            raise TaskConflictError("尚无字幕内容，无法生成发布文案")

        workdir = self._workdir_of(task_id, task)
        await self._publish(
            task_id, EventType.LOG, "正在生成发布文案（标题/简介/标签）",
            {"stage": "publish_meta"},
        )
        try:
            publish_meta = await self.translator.generate_publish_meta(
                task.subtitles,
                title=task.title or "",
                show_brief=self._load_show_brief(workdir),
                video_meta=self._load_video_meta(workdir),
                source_language=task.source_language,
                creation_mode=task.creation_mode,
            )
        except TranslatorError as exc:
            raise TaskConflictError(str(exc)) from exc

        await self.db.update_task(task_id, publish_meta=publish_meta)
        await self._publish(
            task_id,
            EventType.LOG,
            "发布文案（标题/简介/标签）已生成",
            {
                "stage": "publish_meta",
                "titles": len(publish_meta.titles),
                "tags": len(publish_meta.tags),
            },
        )
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def save_publish_meta(
        self, task_id: str, publish_meta: PublishMeta
    ) -> TaskResponse:
        """保存人工微调后的发布文案。运行中的任务禁止修改。"""
        task = await self._require_task(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法修改发布文案")
        await self.db.update_task(task_id, publish_meta=publish_meta)
        await self._publish(task_id, EventType.LOG, "发布文案已保存")
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def update_narration(
        self,
        task_id: str,
        segments: list[NarrationSegment],
        tts_voice: str | None = None,
    ) -> TaskResponse:
        """保存人工调整后的解说分镜脚本。运行中的任务禁止修改。"""
        task = await self._require_task(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法修改解说脚本")
        if not segments:
            raise TaskConflictError("解说分镜不能为空")
        # id 连续化落库：前端可能删过段，前端传来的 id 会断档，这里统一重排。
        ordered = sorted(segments, key=lambda seg: (seg.start, seg.end))
        normalized: list[NarrationSegment] = []
        for index, seg in enumerate(ordered):
            dumped = seg.model_dump()
            dumped["id"] = index
            normalized.append(NarrationSegment(**dumped))
        fields: dict[str, Any] = {
            "narration_segments": [seg.model_dump() for seg in normalized]
        }
        voice = (tts_voice or "").strip()
        if voice:
            fields["tts_voice"] = voice
        await self.db.update_task(task_id, **fields)
        await self._publish(
            task_id,
            EventType.LOG,
            f"解说脚本已更新，共 {len(normalized)} 段",
        )
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def trigger_render(self, task_id: str) -> TaskResponse:
        """人工校对后触发渲染：清错误标记并从 RENDERING 阶段重启流水线。"""
        task = await self._require_task(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法重复触发渲染")
        if not task.source_path or not Path(task.source_path).is_file():
            raise TaskConflictError("源视频已被清理，无法渲染，请重新下载后再试")
        if not task.subtitles:
            raise TaskConflictError("字幕尚未生成，无法渲染")
        if task.recipe is None:
            raise TaskConflictError("二创配方缺失，无法渲染")

        # 人工关卡已完成：标记 AWAITING_REVIEW，避免下次重跑时重复等待。
        await self._mark_stage_done(task_id, TaskStatus.AWAITING_REVIEW)
        await self.db.update_task(
            task_id,
            status=TaskStatus.QUEUED,
            error=None,
            current_stage=TaskStatus.RENDERING,
            progress=0.0,
        )
        await self._publish(task_id, EventType.LOG, "已触发渲染")
        self.spawn_pipeline(task_id)
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    # ---- 人工剪裁关卡 ---------------------------------------------------

    async def confirm_trim(self, task_id: str, body: TrimRequest) -> TaskResponse:
        """确认剪裁范围（或跳过剪裁保留全片），放行进入听译阶段。

        只做**计划落盘与状态推进**，真正的物理剪裁在 ``_stage_audio_processing``
        开头执行——那一步才持有重计算锁，HTTP 请求不阻塞等待 ffmpeg。

        幂等护栏：剪裁计划写入 ``workdir/trim_plan.json``，其中 ``applied``
        字段在物理剪裁完成后置 true，后续任何环节失败点 retry 都不会重复剪裁。
        """
        task = await self.db.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法提交剪裁")
        if task.status != TaskStatus.AWAITING_TRIM:
            raise TaskConflictError("仅待剪裁状态可提交剪裁")

        if not task.source_path or not Path(task.source_path).is_file():
            raise TaskConflictError("源视频已被清理，无法剪裁，请重新下载后再试")

        media_info = task.media_info or {}
        duration = float(media_info.get("duration") or 0.0)
        if duration <= 0:
            raise TaskConflictError("源视频时长未知，无法剪裁")

        workdir = self._workdir_of(task_id, task)
        plan_path = workdir / _TRIM_PLAN_FILE

        eff_start = 0.0 if body.start is None else max(0.0, float(body.start))
        eff_end = duration if body.end is None else min(duration, float(body.end))

        if not body.skip and (
            eff_start > _TRIM_FULL_TOLERANCE
            or eff_end < duration - _TRIM_FULL_TOLERANCE
        ):
            if eff_end - eff_start < _TRIM_MIN_KEEP_SECONDS:
                raise TaskConflictError("保留片段时长不能少于 1 秒")
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            plan_path.write_text(
                json.dumps(
                    {
                        "start": round(eff_start, 3),
                        "end": round(eff_end, 3),
                        "applied": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            await self._publish(
                task_id, EventType.LOG,
                f"已确认剪裁范围 {eff_start:.1f}s ~ {eff_end:.1f}s，准备裁剪并进入听译",
                {"trim_start": round(eff_start, 3), "trim_end": round(eff_end, 3)},
            )
        else:
            # 跳过剪裁或与全片无实质差异：清掉可能残留的旧计划，确保不误剪。
            plan_path.unlink(missing_ok=True)
            await self._publish(
                task_id, EventType.LOG, "已确认保留全片，跳过剪裁直接进入听译",
            )

        await self._mark_stage_done(task_id, TaskStatus.AWAITING_TRIM)
        await self.db.update_task(
            task_id,
            status=TaskStatus.QUEUED,
            current_stage=TaskStatus.AUDIO_PROCESSING,
            error=None,
            progress=0.0,
        )
        self.spawn_pipeline(task_id)
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    # ---- 断点重试 -------------------------------------------------------

    async def retry(self, task_id: str, cookies_path: str | None = None) -> TaskResponse:
        """断点重试：从失败阶段重新开始，已完成阶段直接复用产物。

        ``cookies_path`` 可选，用于补登录态后重跑下载阶段（反爬拦截的典型
        场景）。给定时会先落库，使重试走新的登录态；为空表示沿用原值。
        """
        task = await self.db.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，无法重试")
        if task.status != TaskStatus.FAILED:
            raise TaskConflictError(
                f"仅 FAILED 任务可重试，当前状态 {task.status.value}"
            )

        # 从失败的 current_stage 断点续跑；清理错误标记，回到队列态。
        resume_from = task.current_stage or TaskStatus.DOWNLOADING
        fields: dict[str, Any] = {
            "status": TaskStatus.QUEUED,
            "error": None,
            "progress": 0.0,
        }
        login_note = ""
        if cookies_path is not None and cookies_path.strip():
            login = cookies_path.strip()
            fields["cookies_path"] = login
            login_note = f"，已更新登录态: {login}"
        await self.db.update_task(task_id, **fields)
        await self._publish(
            task_id, EventType.LOG,
            f"断点重试，从 {resume_from.value} 重新开始{login_note}",
            {"resume_from": resume_from.value},
        )
        self.spawn_pipeline(task_id)
        refreshed = await self.db.get_task(task_id)
        assert refreshed is not None
        return refreshed

    # ---- 缓存治理 -------------------------------------------------------

    async def clear_cache(self, task_id: str) -> dict:
        """删除原始大视频与音频缓存，仅保留 out_1080p.mp4。

        严格限定在该任务 workdir 内操作，禁止任何路径穿越；运行中任务拒绝清理。
        返回删除清单与释放字节数。
        """
        task = await self.db.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，不能清理缓存")
        if not task.workdir:
            raise TaskConflictError("任务工作目录缺失")

        workdir = Path(task.workdir).resolve()
        # is_relative_to 按路径段判定，杜绝 tasks_root 兄弟目录同名前缀绕过
        # （旧的 str.startswith 会把 tasks_root_evil 之类误判为子路径）。
        if not workdir.is_relative_to(self.tasks_root.resolve()):
            raise TaskConflictError("工作目录越界，拒绝清理")

        removed: list[str] = []
        freed_bytes = 0
        for path in workdir.rglob("*"):
            # 成片与封面图都要留下：成片是交付物，封面是成片的附属产物。
            if not path.is_file() or path.name in _KEEP_FILES:
                continue
            size = path.stat().st_size
            path.unlink()
            removed.append(str(path.relative_to(workdir)))
            freed_bytes += size

        # 清理空的子目录（如 audio/），保留 workdir 本身。
        for path in sorted(workdir.rglob("*"), reverse=True):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()

        await self.db.update_task(task_id, source_path=None, proxy_path=None)
        await self._publish(
            task_id, EventType.LOG,
            f"缓存清理完成，删除 {len(removed)} 个文件，释放 {freed_bytes} 字节",
            {"removed": removed, "freed_bytes": freed_bytes},
        )
        return {
            "task_id": task_id,
            "removed": removed,
            "freed_bytes": freed_bytes,
            "kept": _KEEP_ON_CACHE_CLEAR,
            "kept_cover": _COVER_FILE,
        }

    # ---- 任务销毁 -------------------------------------------------------

    async def delete_task(self, task_id: str) -> dict:
        """彻底删除一个任务：数据库记录 + 事件历史 + 整个工作目录。

        与 ``clear_cache`` 的区别是**连成片一起删**（成片不再保留），因此这是
        不可逆操作，前端必须二次确认。

        保护措施：
        - 任务不存在 → TaskNotFoundError（404）；
        - 流水线仍在跑（含排队中未启动的 job）→ TaskConflictError（409），
          否则删目录会与正在写入的 ffmpeg 抢文件；
        - 工作目录必须落在 ``tasks_root`` 之内，杜绝路径穿越删到仓库别处。
        """
        task = await self.db.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if task_id in self._running:
            raise TaskConflictError("任务正在运行，不能删除")
        job = self._jobs.get(task_id)
        if job is not None and not job.done():
            raise TaskConflictError("任务正在运行，不能删除")

        removed: list[str] = []
        freed_bytes = 0
        if task.workdir:
            workdir = Path(task.workdir).resolve()
            # 与 clear_cache 同款判定：按路径段判定，杜绝同名前缀目录绕过。
            if not workdir.is_relative_to(self.tasks_root.resolve()):
                raise TaskConflictError("工作目录越界，拒绝删除")
            # 兜底：工作目录就是 tasks_root 本身时，rmtree 会把所有任务目录一锅端，
            # 必须单独拦下。
            if workdir == self.tasks_root.resolve():
                raise TaskConflictError("工作目录指向任务根目录，拒绝删除")
            if workdir.is_dir():
                for path in workdir.rglob("*"):
                    if not path.is_file():
                        continue
                    try:
                        freed_bytes += path.stat().st_size
                    except OSError:  # 断链/权限异常：跳过计费但仍要删目录
                        pass
                    removed.append(str(path.relative_to(workdir)))
                # 整个目录树一起删（含 out_1080p.mp4 成片与所有中间产物）。
                shutil.rmtree(workdir, ignore_errors=True)

        deleted = await self.db.delete_task(task_id)

        # 通知仍在订阅该任务的 SSE 连接：任务已不存在，直接投递一个内存终止帧
        # （不落库，seq=0 跳过去重），让 stream_events 及时收尾释放订阅队列。
        self.bus.publish(
            task_id,
            {
                "seq": 0,
                "task_id": task_id,
                "type": EventType.FAILED,
                "message": "任务已删除",
                "data": {"deleted": True},
            },
        )

        # 清理该任务的运行态：进度节流、进度纪元与阶段进度。
        self._progress_state.pop(task_id, None)
        self._progress_epoch.pop(task_id, None)
        for key in [k for k in self._stage_progress_state if k.startswith(f"{task_id}:")]:
            self._stage_progress_state.pop(key, None)

        logger.info(
            "任务 %s 已删除：%d 个文件，释放 %d 字节", task_id, len(removed), freed_bytes
        )
        return {
            "task_id": task_id,
            "removed": removed,
            "freed_bytes": freed_bytes,
            "deleted": deleted,
        }

    # ---- SSE 事件流 -----------------------------------------------------

    async def event_state(self, task_id: str) -> EventStreamState:
        """取任务事件流的权威状态快照（游标 + 是否已终态）。"""
        state = await self.db.get_event_state(task_id)
        if state is None:
            raise TaskNotFoundError(task_id)
        terminal_seq = int(state["terminal_seq"] or 0)
        return EventStreamState(
            task_id=state["task_id"],
            task_status=TaskStatus(state["task_status"]),
            current_stage=(
                TaskStatus(state["current_stage"]) if state["current_stage"] else None
            ),
            progress=float(state["progress"] or 0.0),
            last_event_seq=int(state["last_event_seq"] or 0),
            last_event_type=state["last_event_type"],
            terminal=terminal_seq > 0,
            terminal_seq=terminal_seq,
            updated_at=(
                datetime.fromisoformat(state["updated_at"])
                if state["updated_at"]
                else None
            ),
        )

    async def stream_events(self, task_id: str, after_seq: int = 0):
        """SSE 异步生成器：先回放历史再订阅实时，终态事件后结束。"""
        if await self.db.get_task(task_id) is None:
            raise TaskNotFoundError(task_id)

        queue = self.bus.subscribe(task_id)
        try:
            # 先订阅再回放，消除回放与实时之间的窗口期，按 seq 去重。
            history = await self.db.get_events(task_id, after_seq)
            seen_seq = after_seq
            for event in history:
                seen_seq = max(seen_seq, event["seq"])
                yield _sse_format(event)
                # 历史回放**不因终态事件截断**：after_seq 之后的事件一次性给全。
                # 旧行为在第一个终态处就 return，页面一刷新只能看到那一轮之前的
                # 历史，后面的断点重试与新一轮事件全部丢失。
                # 实时阶段仍在收到终态事件时结束流（见下方）。

            while True:
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=_SSE_KEEPALIVE_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                # 仅持久化事件（seq>0）参与序号去重；seq=-1 的实时 PROGRESS 帧
                # 不落盘、不推进 seen_seq，因此既不会被历史序号误杀，也不会反过来
                # 把后续真正的持久化事件顶掉。
                if event["seq"] > 0:
                    if event["seq"] <= seen_seq:
                        continue
                    seen_seq = event["seq"]
                yield _sse_format(event)
                if event["type"] in (EventType.COMPLETED, EventType.FAILED):
                    return
        finally:
            self.bus.unsubscribe(task_id, queue)

    # ---- 系统能力探测 ---------------------------------------------------

    async def detect_capabilities(self) -> dict:
        """检测 ffmpeg / 硬件编码 / 字幕滤镜 / mlx_whisper / 百炼接入 / 磁盘空间。

        ffmpeg 的探测**完全复用渲染器**（``renderer.probe_capabilities``）：
        同一套候选路径（ffmpeg-full 优先、再回退 PATH）、同一套滤镜与编码器
        判定，保证状态栏显示的能力与真正执行渲染的能力是同一份事实。

        ``cloud_llm`` 是阿里云百炼（DashScope）的**脱敏**接入状态：只回报是否
        配置、接入域名与模型名，**绝不返回 API Key**。
        """
        caps = await self.renderer.probe_capabilities()
        ffprobe_path = caps.get("ffprobe_path")
        return {
            "ffmpeg": {"available": caps["available"], "path": caps["path"]},
            "ffprobe": {"available": ffprobe_path is not None, "path": ffprobe_path},
            "h264_videotoolbox": caps["h264_videotoolbox"],
            "ffmpeg_filters": caps["filters"],
            "ffmpeg_error": caps["error"],
            "yt_dlp": importlib.util.find_spec("yt_dlp") is not None,
            "mlx_whisper": importlib.util.find_spec("mlx_whisper") is not None,
            "cloud_llm": self._probe_cloud_llm(),
            "demucs": {"default_enabled": env_flag("KCLIP_DEFAULT_DEMUCS", False)},
            "disk": self._disk_stats(),
        }

    @staticmethod
    def _probe_cloud_llm() -> dict:
        """汇报阿里云百炼的接入状态（脱敏，绝不返回 API Key）。"""
        api_key = (
            os.environ.get("DASHSCOPE_API_KEY")
            or os.environ.get("KCLIP_LLM_API_KEY")
            or ""
        ).strip()
        base_url = (
            os.environ.get("DASHSCOPE_BASE_URL")
            or os.environ.get("KCLIP_LLM_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ).strip()
        model = (os.environ.get("KCLIP_LLM_MODEL") or "qwen3-vl-flash").strip()
        text_model = (os.environ.get("KCLIP_LLM_TEXT_MODEL") or "").strip() or model
        # Pass 1 看片模型：留空则复用主模型。单独配置（如 qwen3-vl-plus）能
        # 显著提升喜剧语境与小字花字的总结质量，且全片只调用一次、成本可控。
        vision_model = (os.environ.get("KCLIP_LLM_VISION_MODEL") or "").strip() or model
        # provider 只取域名（netloc），不暴露可能带凭证的完整 URL。
        provider = urlparse(base_url).netloc or "dashscope.aliyuncs.com"
        return {
            "configured": bool(api_key),
            "provider": provider,
            "model": model,
            "text_model": text_model,
            "vision_model": vision_model,
            # TTS 能力与音色目录：前端可直接拉取，不用把音色表写死在前端。
            "tts_model": (
                os.environ.get("KCLIP_TTS_MODEL") or "qwen3-tts-flash"
            ).strip(),
            "tts_voices": list(TTS_VOICES),
        }

    def _disk_stats(self) -> dict:
        usage = shutil.disk_usage(self.workspace_root)
        return {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        }

    # ---- 内部辅助 -------------------------------------------------------

    def _capture_loop(self) -> None:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()

    def _threadsafe_progress(self, task_id: str, epoch: int):
        """把工作线程内的同步下载进度桥接回事件循环（非阻塞）。

        闭包捕获调用方的进度纪元；阶段收尾 bump 纪元后，线程桥接队列中迟到的
        旧回调会在 _handle_download_progress 入口被识别并丢弃。
        """
        loop = self._loop or asyncio.get_running_loop()

        def _hook(percent: float, message: str) -> None:
            asyncio.run_coroutine_threadsafe(
                self._handle_download_progress(task_id, percent, message, epoch),
                loop,
            )

        return _hook

    def _stage_progress(self, task_id: str, stage: TaskStatus):
        """返回阶段内进度回调（同步函数，可在工作线程内调用）。

        内部把写库协程调度回事件循环执行，保证 SQLite 写入与 SSE 投递都
        发生在 loop 内（与下载阶段的线程桥接同一思路）。
        """
        loop = self._loop or asyncio.get_running_loop()

        def _hook(percent: float, message: str) -> None:
            asyncio.run_coroutine_threadsafe(
                self._handle_stage_progress(task_id, stage, percent, message), loop
            )

        return _hook

    @staticmethod
    def _milestone_hook(hook, start: float, end: float):
        """把 worker 的粗粒度回调压成阶段内的里程碑进度。

        ffmpeg 提取与 whisper 转写都只给「开始/完成」两档百分比，没有细粒度
        进度；本包装把它们映射成阶段内的起止里程碑，避免进度条长时间不动。
        """

        def _inner(percent: float, message: str) -> None:
            if percent < 0:
                hook(start, message)
            else:
                hook(end, message)

        return _inner

    async def _handle_stage_progress(
        self, task_id: str, stage: TaskStatus, percent: float, message: str
    ) -> None:
        """阶段内进度：节流后更新 DB 进度并投递实时 PROGRESS 帧。

        进度语义为**当前阶段相对进度**（0-100），与前端 StageMonitor 的
        「进度为当前阶段的相对进度」文案一致；每个阶段各自从 0 起算。
        """
        if percent is None or percent < 0:
            return
        key = f"{task_id}:{stage.value}"
        now = time.monotonic()
        last_percent, last_time = self._stage_progress_state.get(key, (0.0, 0.0))
        if percent < 100.0:
            if (
                abs(percent - last_percent) < _PROGRESS_MIN_DELTA
                and (now - last_time) < _PROGRESS_MIN_INTERVAL
            ):
                return
        self._stage_progress_state[key] = (percent, now)
        await self.db.update_task(task_id, progress=round(min(percent, 100.0), 2))
        await self._publish_progress(
            task_id, message, {"progress": percent, "stage": stage.value}
        )

    async def _handle_download_progress(
        self, task_id: str, percent: float, message: str, epoch: int
    ) -> None:
        """桥接下载/转码进度：节流后更新 DB 进度并投递不落盘的实时 PROGRESS 帧。

        防洪峰规则：百分比帧需同时满足变化量 >=1 个点且距上次放行 >=0.5s；
        percent>=100 强制放行。总量未知（percent<0）的帧仅按 0.5s 时间窗限流。
        PROGRESS 事件不写 task_events 表，seq 固定 -1，只更新 tasks.progress 并
        走内存总线，避免 yt-dlp 高频回调灌爆 SQLite 与 SSE 队列。
        """
        # 旧纪元的迟到回调（阶段已收尾、终值 100 已落库）直接作废，防止回退。
        if self._progress_epoch.get(task_id) != epoch:
            return
        now = time.monotonic()
        last_percent, last_time = self._progress_state.get(task_id, (0.0, 0.0))

        if percent >= 100.0:
            allowed = True
        elif percent >= 0.0:
            allowed = (
                abs(percent - last_percent) >= _PROGRESS_MIN_DELTA
                and (now - last_time) >= _PROGRESS_MIN_INTERVAL
            )
        else:
            # 总量未知：没有可比百分比，退化为纯时间窗限流。
            allowed = (now - last_time) >= _PROGRESS_MIN_INTERVAL
        if not allowed:
            return

        self._progress_state[task_id] = (
            percent if percent >= 0 else last_percent,
            now,
        )
        if percent >= 0:
            await self.db.update_task(task_id, progress=round(percent, 2))
        await self._publish_progress(
            task_id,
            message,
            {"progress": percent} if percent >= 0 else {},
        )

    async def _publish_progress(
        self, task_id: str, message: str, data: dict
    ) -> dict:
        """发布不落盘的实时进度帧（seq 固定 -1，仅进内存 EventBus）。"""
        event = {
            "seq": _EPHEMERAL_PROGRESS_SEQ,
            "task_id": task_id,
            "type": EventType.PROGRESS,
            "message": message,
            "data": data,
        }
        self.bus.publish(task_id, event)
        return event

    async def _mark_stage_done(self, task_id: str, stage: TaskStatus) -> None:
        task = await self._require_task(task_id)
        done = [s for s in task.completed_stages if s != stage]
        done.append(stage)
        await self.db.update_task(task_id, completed_stages=[s.value for s in done])

    async def _complete(self, task_id: str) -> None:
        output = None
        task = await self._require_task(task_id)
        if task.workdir:
            candidate = Path(task.workdir) / _KEEP_ON_CACHE_CLEAR
            if candidate.is_file():
                output = str(candidate)
        await self.db.update_task(
            task_id,
            status=TaskStatus.COMPLETED,
            progress=100.0,
            output_path=output,
            current_stage=TaskStatus.COMPLETED,
        )
        await self._publish(task_id, EventType.COMPLETED, "任务完成")

    async def _fail(self, task_id: str, reason: str) -> None:
        logger.error("任务 %s 失败: %s", task_id, reason)
        await self.db.update_task(
            task_id, status=TaskStatus.FAILED, error=reason
        )
        await self._publish(task_id, EventType.ERROR, reason)
        await self._publish(task_id, EventType.FAILED, reason, {"error": reason})

    async def _publish(
        self,
        task_id: str,
        event_type: EventType,
        message: str = "",
        data: dict | None = None,
    ) -> dict:
        seq = await self.db.append_event(task_id, event_type, message, data or {})
        event = {
            "seq": seq,
            "task_id": task_id,
            "type": event_type,
            "message": message,
            "data": data or {},
        }
        self.bus.publish(task_id, event)
        return event

    async def _require_task(self, task_id: str) -> TaskResponse:
        task = await self.db.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        return task


def _sse_format(event: dict) -> str:
    """序列化为 SSE 帧。EventType 枚举取其字符串值。

    持久化事件额外带一行标准 ``id: <seq>``：浏览器/客户端断线重连时会用
    ``Last-Event-ID`` 头回报最后收到的序号，服务端据此续传，不必让前端自己
    记游标。实时进度帧 seq 固定 -1（不落盘），**不写 id 行**——否则游标会被
    写成 -1，把后续真正的事件顶掉。
    """
    payload = {
        "seq": event["seq"],
        "task_id": event["task_id"],
        "type": event["type"].value if isinstance(event["type"], EventType)
        else event["type"],
        "message": event.get("message", ""),
        "data": event.get("data", {}),
    }
    seq = event["seq"]
    id_line = f"id: {seq}\n" if isinstance(seq, int) and seq > 0 else ""
    return f"{id_line}data: {json.dumps(payload, ensure_ascii=False)}\n\n"
