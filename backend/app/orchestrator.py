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

模块 1 仅落地 DOWNLOADING；后续重计算阶段进入状态机后抛
``StageNotImplementedError`` 并将任务置 FAILED，绝不伪造产物或自动跳过。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import shutil
import time
import uuid
from pathlib import Path

from .db import Database
from .schemas import PIPELINE_STAGES, EventType, TaskResponse, TaskStatus
from .workers.downloader import MediaInfo, VideoDownloader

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


class StageNotImplementedError(RuntimeError):
    """模块 1 尚未实现的流水线阶段，状态机据此转 FAILED 而非静默跳过。"""


class TaskConflictError(RuntimeError):
    """任务当前状态不允许该操作（如对运行中的任务 retry / 清缓存）。"""


class TaskNotFoundError(LookupError):
    """任务不存在。"""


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

    # ---- 任务创建与调度 -------------------------------------------------

    async def create_task(
        self,
        source_url: str,
        cookies_path: str | None,
        output_preset: str = "portrait_1080p",
        auto_pipeline: bool = False,
        demucs_enabled: bool = False,
        glossary: dict[str, str] | None = None,
    ) -> TaskResponse:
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

    async def _advance(self, task_id: str, stage: TaskStatus) -> None:
        """从指定阶段开始顺序推进，直到 COMPLETED、FAILED 或撞上未实现阶段。"""
        ordered = list(PIPELINE_STAGES)
        if stage not in ordered:
            raise StageNotImplementedError(stage.value)
        start_index = ordered.index(stage)

        for current in ordered[start_index:]:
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
                    raise StageNotImplementedError(current.value)
            elif current == TaskStatus.AWAITING_REVIEW:
                # 人工等待阶段不占用重计算锁（M1 仍按未实现处理；M2/M3 接入后
                # 改为落库挂起并退出协程，等待校对回调驱动后续渲染）。
                raise StageNotImplementedError(current.value)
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
        )
        source = outcome.source_path
        media_info: MediaInfo = await self.downloader.probe(source)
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

        await self.db.update_task(
            task_id,
            title=outcome.title,
            source_path=str(source),
            proxy_path=str(proxy_path),
            media_info=media_info.to_dict(),
            progress=100.0,
        )
        # 采集完成帧同样只走实时总线（PROGRESS 不落盘），100% 已在 DB 进度落库。
        await self._publish_progress(
            task_id, "采集完成",
            {"progress": 100.0, "media_info": media_info.to_dict()},
        )

    # ---- 断点重试 -------------------------------------------------------

    async def retry(self, task_id: str) -> TaskResponse:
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
        await self.db.update_task(
            task_id, status=TaskStatus.QUEUED, error=None, progress=0.0
        )
        await self._publish(
            task_id, EventType.LOG,
            f"断点重试，从 {resume_from.value} 重新开始",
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
            if not path.is_file() or path.name == _KEEP_ON_CACHE_CLEAR:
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
        }

    # ---- SSE 事件流 -----------------------------------------------------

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
                if event["type"] in (EventType.COMPLETED, EventType.FAILED):
                    return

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
        """检测 ffmpeg / videotoolbox / mlx_whisper / ollama / 磁盘空间。"""
        ffmpeg_path = shutil.which("ffmpeg")
        ffprobe_path = shutil.which("ffprobe")
        videotoolbox = False
        if ffmpeg_path:
            try:
                proc = await asyncio.create_subprocess_exec(
                    ffmpeg_path, "-hide_banner", "-encoders",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await proc.communicate()
                videotoolbox = b"h264_videotoolbox" in out
            except OSError:
                videotoolbox = False

        return {
            "ffmpeg": {"available": ffmpeg_path is not None, "path": ffmpeg_path},
            "ffprobe": {"available": ffprobe_path is not None, "path": ffprobe_path},
            "h264_videotoolbox": videotoolbox,
            "yt_dlp": importlib.util.find_spec("yt_dlp") is not None,
            "mlx_whisper": importlib.util.find_spec("mlx_whisper") is not None,
            "ollama": await self._probe_ollama(),
            "disk": self._disk_stats(),
        }

    async def _probe_ollama(self) -> dict:
        """探测本地 ollama 服务在线状态与可用模型；httpx 缺失或离线均安全降级。"""
        try:
            import httpx
        except ImportError:
            return {"online": False, "models": [], "error": "httpx 未安装"}
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get("http://localhost:11434/api/tags")
                resp.raise_for_status()
                models = [m.get("name") for m in resp.json().get("models", [])]
                return {"online": True, "models": models}
        except Exception as exc:  # 服务未启动 / 连接拒绝等
            return {"online": False, "models": [], "error": str(exc)}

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
    """序列化为 SSE 帧。EventType 枚举取其字符串值。"""
    payload = {
        "seq": event["seq"],
        "task_id": event["task_id"],
        "type": event["type"].value if isinstance(event["type"], EventType)
        else event["type"],
        "message": event.get("message", ""),
        "data": event.get("data", {}),
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
