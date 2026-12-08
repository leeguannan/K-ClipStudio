"""K-ClipStudio 共享数据契约（Pydantic v2）。

本模块是前后端与各流水线阶段之间的唯一契约来源，字段与枚举一经发布即视为
冻结：后续模块（音频处理 / 转写 / 翻译 / 渲染）只能消费这里的模型，不得各自
另造同义结构。所有时间戳统一使用时区感知 UTC datetime。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


def _utcnow() -> datetime:
    """统一的 UTC 时间工厂（时区感知），避免散落的 naive datetime。"""
    return datetime.now(timezone.utc)


class TaskStatus(str, Enum):
    """任务生命周期的九个状态。

    继承 ``str`` 使其可直接 JSON 序列化、可与字符串直接比较。
    顺序即流水线的阶段推进顺序（QUEUED → … → COMPLETED/FAILED）。
    """

    QUEUED = "QUEUED"
    DOWNLOADING = "DOWNLOADING"
    AUDIO_PROCESSING = "AUDIO_PROCESSING"
    TRANSCRIBING = "TRANSCRIBING"
    TRANSLATING = "TRANSLATING"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    RENDERING = "RENDERING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


# 重计算阶段的规范推进顺序（下载除外，下载不参与全局重计算锁的互斥语义）。
# orchestrator 据此驱动状态机与断点重试，禁止在别处硬编码该顺序。
PIPELINE_STAGES: tuple[TaskStatus, ...] = (
    TaskStatus.DOWNLOADING,
    TaskStatus.AUDIO_PROCESSING,
    TaskStatus.TRANSCRIBING,
    TaskStatus.TRANSLATING,
    TaskStatus.AWAITING_REVIEW,
    TaskStatus.RENDERING,
    TaskStatus.COMPLETED,
)

# 终态：进入后流水线不再自行推进（retry 除外）。
TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED}
)


class EventType(str, Enum):
    """SSE 事件总线上的事件类别。"""

    STAGE_CHANGE = "stage_change"   # 阶段切换
    PROGRESS = "progress"           # 数值进度（0-100）
    LOG = "log"                     # 普通日志行
    ERROR = "error"                 # 错误日志
    COMPLETED = "completed"         # 任务成功收尾
    FAILED = "failed"               # 任务失败收尾


class SubtitleItem(BaseModel):
    """单条双语字幕。

    ``ko`` 为韩语原文（屏幕字幕与转写产物），``zh`` 为中文译文。
    审校阶段（AWAITING_REVIEW）允许整体替换字幕列表，故不做 frozen。
    """

    id: int = Field(..., ge=0, description="字幕条目序号，从 0 开始")
    start: float = Field(..., ge=0.0, description="起始时间，单位秒")
    end: float = Field(..., ge=0.0, description="结束时间，单位秒")
    ko: str = Field(..., description="韩语原文")
    zh: str = Field(default="", description="中文译文，翻译阶段前为空串")

    @field_validator("end")
    @classmethod
    def _end_after_start(cls, v: float, info) -> float:
        start = info.data.get("start")
        if start is not None and v < start:
            raise ValueError(f"字幕 end({v}) 不得早于 start({start})")
        return v


class RemixRecipe(BaseModel):
    """重混配方：决定成片画幅、取景框、特效与字幕样式。

    仅 ``output_preset`` 在本模块收紧为字面量联合；``frame`` /
    ``subtitle_style`` 与 ``effects`` 的内部结构留给后续渲染模块细化，
    这里以开放字典/字符串数组承载，避免提前固化未明确的契约。
    """

    output_preset: Literal["portrait_1080p", "landscape_1080p"] = Field(
        ..., description="成片画幅预设：竖屏 1080x1920 或横屏 1920x1080"
    )
    frame: dict[str, Any] = Field(
        default_factory=dict, description="取景框参数（裁剪/缩放/锚点等），渲染模块细化"
    )
    effects: list[str] = Field(
        default_factory=list, description="启用的特效名称标识列表"
    )
    subtitle_style: dict[str, Any] = Field(
        default_factory=dict, description="字幕样式（字体/字号/描边/位置等）"
    )


class TaskEvent(BaseModel):
    """事件总线上的单条事件，也是 SSE 推送给前端的载荷。"""

    seq: int = Field(..., ge=0, description="任务内单调递增的事件序号")
    task_id: str
    type: EventType
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=_utcnow)


class TaskCreate(BaseModel):
    """创建任务的请求体。"""

    source_url: str = Field(..., min_length=1, description="视频源 URL（yt-dlp 可解析）")
    cookies_path: str | None = Field(
        default=None, description="可选 cookies.txt 的绝对路径，用于受限站点"
    )


class TaskResponse(BaseModel):
    """任务的完整对外状态。

    路径类字段在对应产物尚未生成时为 ``None``；``current_stage`` 与
    ``completed_stages`` 共同支撑断点重试。
    """

    id: str
    source_url: str
    status: TaskStatus
    progress: float = Field(default=0.0, ge=0.0, le=100.0)
    current_stage: TaskStatus | None = None
    completed_stages: list[TaskStatus] = Field(default_factory=list)

    workdir: str | None = None
    source_path: str | None = None
    proxy_path: str | None = None
    output_path: str | None = None
    media_info: dict[str, Any] = Field(default_factory=dict)

    subtitles: list[SubtitleItem] = Field(default_factory=list)
    recipe: RemixRecipe | None = None

    error: str | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
