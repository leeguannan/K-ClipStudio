"""K-ClipStudio 共享数据契约（Pydantic v2）。

本模块是前后端与各流水线阶段之间的唯一契约来源，字段与枚举一经发布即视为
冻结：后续模块（音频处理 / 转写 / 翻译 / 渲染）只能消费这里的模型，不得各自
另造同义结构。所有时间戳统一使用时区感知 UTC datetime。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


def _utcnow() -> datetime:
    """统一的 UTC 时间工厂（时区感知），避免散落的 naive datetime。"""
    return datetime.now(timezone.utc)


class TaskStatus(str, Enum):
    """任务生命周期的十个状态。

    继承 ``str`` 使其可直接 JSON 序列化、可与字符串直接比较。
    顺序即流水线的阶段推进顺序（QUEUED → … → COMPLETED/FAILED）。
    """

    QUEUED = "QUEUED"
    DOWNLOADING = "DOWNLOADING"
    AWAITING_TRIM = "AWAITING_TRIM"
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
    TaskStatus.AWAITING_TRIM,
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


# 原片语种：ko 韩语 / ja 日语 / en 英语 / auto 由 whisper 自动检测。
# 该取值贯穿「转写语言参数 → 翻译提示词语境 → 幻觉过滤与拼接规则」。
SourceLanguage = Literal["ko", "ja", "en", "auto"]


# 制作模式：
#   subtitle —— 字幕精翻模式（默认）。保留全片原声 + 纯中文字幕，行为与既有版本完全一致。
#   narration —— AI 解说混剪模式。AI 规划「旁白概括段 / 原声高光段」交替的分镜脚本，
#                旁白段用百炼 qwen3-tts-flash 配音、原声压底 15%，并保留原片中文字幕。
CreationMode = Literal["subtitle", "narration"]

# 字幕来源：
#   asr      —— 默认，提取 16kHz 音频走语音转写；
#   platform —— 平台原文轨（下载阶段由字幕轨落库，跳过提音与转写）；
#   ocr      —— 画面硬字幕识字（剪裁后抽帧裁 ROI 交给视觉模型抄写原文，跳过提音与转写）。
SubtitleSource = Literal["asr", "platform", "ocr"]

# 硬字幕所在画面区域（按画面高度比例裁切）：底部 / 偏中下 / 顶部。
HardsubRoiPreset = Literal["bottom", "lower_mid", "top", "bottom_wide", "full"]


class SubtitleItem(BaseModel):
    """单条字幕。

    ``ko`` 为**原片语种的原文**（韩语 / 日语 / 其他，屏幕字幕与转写产物），
    ``zh`` 为中文译文。字段名 ``ko`` 为历史契约，v3.0 起语义泛化为「原文」。
    审校阶段（AWAITING_REVIEW）允许整体替换字幕列表，故不做 frozen。
    """

    id: int = Field(..., ge=0, description="字幕条目序号，从 0 开始")
    start: float = Field(..., ge=0.0, description="起始时间，单位秒")
    end: float = Field(..., ge=0.0, description="结束时间，单位秒")
    ko: str = Field(..., description="原片原文（韩语 / 日语 / 其他语种）")
    zh: str = Field(default="", description="中文译文，翻译阶段前为空串")

    @field_validator("end")
    @classmethod
    def _end_after_start(cls, v: float, info) -> float:
        start = info.data.get("start")
        if start is not None and v < start:
            raise ValueError(f"字幕 end({v}) 不得早于 start({start})")
        return v


class NarrationSegment(BaseModel):
    """AI 解说混剪模式下的单个分镜片段。

    ``kind == "narration"`` 时由 TTS 合成中文旁白（``narration_text``），
    原片背景声压低到 15%；``kind == "original"`` 时保留 100% 原声高光。
    ``start`` / ``end`` 均以**剪裁后源片**的时间轴为准（秒）。
    """

    id: int = Field(..., ge=0, description="片段序号，从 0 开始")
    kind: Literal["narration", "original"] = Field(
        ..., description="narration 旁白概括段 / original 原声高光段"
    )
    start: float = Field(..., ge=0.0, description="对应剪裁后源片的起点（秒）")
    end: float = Field(..., gt=0.0, description="对应剪裁后源片的终点（秒）")
    narration_text: str = Field(default="", description="kind=narration 时的中文解说词")
    reason: str = Field(default="", description="AI 选段看点备注，仅供前端参考")

    @field_validator("end")
    @classmethod
    def _end_after_start(cls, v: float, info) -> float:
        start = info.data.get("start")
        if start is not None and v <= start:
            raise ValueError(f"分镜 end({v}) 必须严格大于 start({start})")
        return v


class NarrationPlanUpdate(BaseModel):
    """人工调整解说脚本的请求体（``PUT /api/tasks/{id}/narration``）。"""

    segments: list[NarrationSegment] = Field(
        ..., description="完整分镜列表（后端会重新连续化 id）"
    )
    tts_voice: str | None = Field(
        default=None, description="可选：同时更新解说音色"
    )


class TTSPreviewRequest(BaseModel):
    """音色试听请求体（``POST /api/tts/preview``）。"""

    voice: str = Field(default="Vivian", description="百炼 qwen3-tts-flash 解说音色")
    text: str | None = Field(default=None, description="可选自定义试听台词")


class FrameConfig(BaseModel):
    """取景框与画面装饰配置（M3 渲染模块消费，字段已冻结）。"""

    style: Literal["blur_bg", "solid_bg", "none"] = Field(
        default="blur_bg", description="竖屏化时的背景填充方式"
    )
    bg_color: str = Field(default="#111111", description="solid_bg 时的背景色（十六进制）")
    top_title_text: str = Field(default="", description="顶部标题文字，空串表示不渲染")
    top_title_color: str = Field(default="#FFD400", description="顶部标题颜色（十六进制）")
    watermark_text: str = Field(default="", description="水印文字，空串表示不渲染")


class EffectsConfig(BaseModel):
    """二创特效配置（镜像/变速/调色/进度条/BGM 音量）。"""

    mirror: bool = Field(default=False, description="水平镜像翻转")
    speed: float = Field(default=1.0, ge=0.8, le=1.5, description="变速倍率")
    color_preset: Literal["none", "vivid", "warm"] = Field(
        default="none", description="调色预设"
    )
    progress_bar: bool = Field(default=True, description="是否渲染底部进度条")
    bgm_volume: float = Field(default=0.0, ge=0.0, le=1.0, description="BGM 音量 0-1")
    bgm_key: str = Field(
        default="",
        description="内置 BGM 曲库曲目 key（见 /api/system/bgm-tracks），空串 = 不加 BGM",
    )


class SubtitleStyleConfig(BaseModel):
    """字幕渲染样式（M3 渲染模块消费，字段已冻结）。"""

    mode: Literal["zh_only"] = Field(
        default="zh_only", description="字幕渲染模式（v3.0 起仅纯中文）"
    )
    font_size: int = Field(default=52, ge=20, le=120, description="字号")
    primary_color: str = Field(default="#FFFFFF", description="字幕主色（十六进制）")
    outline_color: str = Field(default="#000000", description="字幕描边色（十六进制）")
    margin_v: int = Field(default=160, ge=0, le=500, description="底部垂直边距（像素）")

    # ---- v3.4 新增：高对比度底色块与加粗 -----------------------------------
    # 四个字段全部带默认值，历史 recipe JSON（本地 SQLite 里没有这些键）反序列化
    # 时自动取默认值，不会报错；默认值与前端 DEFAULT_SUBTITLE_STYLE 逐一对齐。
    bg_enabled: bool = Field(default=True, description="是否启用高对比度字幕底色块")
    bg_color: str = Field(default="#000000", description="字幕底色块颜色（十六进制）")
    bg_opacity: float = Field(
        default=0.72, ge=0.0, le=1.0, description="字幕底色块不透明度 0-1"
    )
    bold: bool = Field(default=True, description="是否加粗字体")

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_mode(cls, v: object) -> str:
        """把历史双语模式（含空值 / 未知值）统一归一化为纯中文。

        v3.0 移除了「中 + 外」双语对照渲染，旧配方 JSON（本地 SQLite 历史任务）
        里仍可能存着 ``"bilingual_zh_ko"``。此处只做**读取期归一化**，不写回、
        不删除任何历史数据；未知值同样收敛到纯中文，避免整份配方反序列化报错。
        """
        return "zh_only"


class RemixRecipe(BaseModel):
    """重混配方：决定成片画幅、取景框、特效与字幕样式，全部为强类型嵌套模型。

    所有子配置均带安全默认值，创建任务时仅需指定（或默认）``output_preset``，
    后续模块只能消费这里冻结的字段，不得再传开放字典。
    """

    output_preset: Literal["portrait_1080p", "landscape_1080p"] = Field(
        default="portrait_1080p",
        description="成片画幅预设：竖屏 1080x1920 或横屏 1920x1080",
    )
    frame: FrameConfig = Field(default_factory=FrameConfig)
    effects: EffectsConfig = Field(default_factory=EffectsConfig)
    subtitle_style: SubtitleStyleConfig = Field(default_factory=SubtitleStyleConfig)


class RecipePresetCreate(BaseModel):
    """新建二创配方方案请求体（POST /api/recipe-presets）。"""

    name: str = Field(..., min_length=1, max_length=40, description="方案名称（trim 后 1~40 字）")
    recipe: RemixRecipe

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, v: object) -> object:
        return v.strip() if isinstance(v, str) else v


class RecipePresetUpdate(RecipePresetCreate):
    """更新二创配方方案请求体（PUT /api/recipe-presets/{id}）。"""

    pass


class RecipePresetResponse(BaseModel):
    """已保存的二创配方方案。"""

    id: str
    name: str
    recipe: RemixRecipe
    created_at: datetime
    updated_at: datetime


class PublishMeta(BaseModel):
    """发布文案套件：标题 / 简介 / 话题标签（v3.4 新增）。

    与 ``recipe`` 同为**可空**的任务附属产物：翻译完并落库字幕后自动生成，
    老任务可以在界面上一键补齐或重刷。三个字段都带安全默认值，
    ``publish_meta`` 列在历史库里不存在或为 ``NULL`` 时整份为 ``None``，
    不影响任何既有字段的反序列化。
    """

    titles: list[str] = Field(
        default_factory=list, description="推荐爆款标题（3 条不同风格）"
    )
    description: str = Field(
        default="", description="视频简介（含钩子与剧情看点）"
    )
    tags: list[str] = Field(
        default_factory=list, description="话题标签（纯词条不含#，去重）"
    )
    generated_at: datetime | None = Field(default=None, description="生成时间")


class SubtitlesUpdate(BaseModel):
    """字幕整体替换请求体（人工校对阶段提交）。

    请求体形状固定为 ``{"subtitles": [...]}``，与前端
    ``api.saveSubtitles`` 的 ``JSON.stringify({ subtitles })`` 严格对齐。
    审校允许整体替换列表，故不做逐条 diff 合并。
    """

    subtitles: list[SubtitleItem] = Field(
        default_factory=list, description="校对后的完整字幕列表（整体替换）"
    )


class TrimRequest(BaseModel):
    """人工剪裁去广告的请求体（AWAITING_TRIM 阶段提交）。

    ``skip=True`` 表示用户决定保留全片、跳过剪裁直接进入听译；
    否则用 ``start`` / ``end`` 标定要保留的单段连续区间（秒）。
    """

    skip: bool = Field(default=False, description="True 则跳过剪裁、保留全片直接听译")
    start: float | None = Field(default=None, ge=0.0, description="保留起点（秒）")
    end: float | None = Field(default=None, gt=0.0, description="保留终点（秒）")


class TaskRetryRequest(BaseModel):
    """断点重试的请求体（POST /api/tasks/{id}/retry）。

    请求体整体可选：不带 body 也能重试（沿用任务原有登录态）。
    ``cookies_path`` 用于在重试前补上登录态——反爬拦截（YouTube 的
    "Sign in to confirm you're not a bot"）是下载阶段最常见的失败原因，
    补登录态后从失败阶段断点续跑即可复用已完成阶段的产物。
    """

    cookies_path: str | None = Field(
        default=None,
        description=(
            "可选登录态：cookies.txt 的绝对路径，"
            "或浏览器规格（如 chrome:/Users/you/Library/Application Support/Google/Chrome Dev）"
        ),
    )


class LoginSourceInfo(BaseModel):
    """本机可用的浏览器登录态（登录态预设下拉的候选项）。

    只暴露规格与所在目录，不含任何 cookie 内容。
    """

    spec: str = Field(..., description="可直接填入登录态字段的浏览器规格")
    browser: str = Field(..., description="浏览器名（yt-dlp 口径，如 chrome / edge）")
    profile: str = Field(..., description="浏览器配置目录绝对路径")
    label: str = Field(..., description="展示名（配置目录名）")
    cookie_db: str = Field(..., description="cookie 库文件路径（仅用于展示存在性）")


class BgmTrackInfo(BaseModel):
    """内置 BGM 曲库中的一条曲目（供配方面板选曲）。"""

    key: str = Field(..., description="曲目稳定标识，写入配方 effects.bgm_key")
    title: str = Field(..., description="曲名")
    style: str = Field(default="", description="曲风标签")
    duration: float = Field(default=0.0, description="曲目时长（秒）")
    license: str = Field(default="", description="许可名称")
    source: str = Field(default="", description="来源页地址")


class TaskEvent(BaseModel):
    """事件总线上的单条事件，也是 SSE 推送给前端的载荷。"""

    # 持久化事件 seq 从 1 开始单调递增；不落盘的实时 PROGRESS 帧固定为 -1。
    seq: int = Field(..., ge=-1, description="任务内单调递增的事件序号；-1 表示不落盘的进度帧")
    task_id: str
    type: EventType
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=_utcnow)


class TaskCreate(BaseModel):
    """创建任务的请求体。除源 URL 外均带安全默认值，支持最小请求体创建。"""

    source_url: str = Field(..., min_length=1, description="视频源 URL（yt-dlp 可解析）")
    cookies_path: str | None = Field(
        default=None,
        description=(
            "可选登录态：cookies.txt 的绝对路径，"
            "或浏览器规格（如 chrome:/Users/you/Library/Application Support/Google/Chrome Dev）"
        ),
    )
    output_preset: Literal["portrait_1080p", "landscape_1080p"] = Field(
        default="portrait_1080p", description="成片画幅预设，写入初始 RemixRecipe"
    )
    auto_pipeline: bool = Field(
        default=False,
        description="True 则翻译后自动直出；False 在 AWAITING_REVIEW 暂停等待人工校对",
    )
    demucs_enabled: bool | None = Field(
        default=None,
        description=(
            "是否启用高噪环境下的 demucs 人声分离。"
            "留空（null）表示沿用服务端默认值 KCLIP_DEFAULT_DEMUCS（默认关闭）；"
            "显式传 true/false 则覆盖该默认值。日韩重 BGM 综艺（如 SNL）建议开启。"
        ),
    )
    pause_for_trim: bool = Field(
        default=True,
        description="下载完成后是否暂停等待人工剪裁去广告（auto_pipeline=True 时自动跳过）",
    )
    glossary: dict[str, str] = Field(
        default_factory=dict, description="专有名词映射表（原片原词 → 中文译名）"
    )
    source_language: SourceLanguage = Field(
        default="ko", description="原片语种：ko 韩语 / ja 日语 / en 英语 / auto 自动检测"
    )
    creation_mode: CreationMode = Field(
        default="subtitle", description="制作模式：subtitle 字幕精翻 / narration AI 解说混剪"
    )
    use_platform_subtitles: bool = Field(
        default=False,
        description=(
            "平台原文轨模式：仅抓取 YouTube 原文轨（人工原文字幕优先于自动字幕，"
            "不要求 zh-Hans 中文轨），跳过音频提取与语音转写，随后正常进入百炼大模型"
            "精翻（TRANSLATING），并支持看图识别（KCLIP_PLATFORM_SUBS_VISION）。"
            "subtitle 与 narration 两种制作模式均可用"
        ),
    )
    tts_voice: str = Field(
        default="Vivian", description="百炼 qwen3-tts-flash 解说音色"
    )
    subtitle_source: SubtitleSource = Field(
        default="asr", description="字幕来源：asr 语音转写 / platform 平台原文轨 / ocr 画面硬字幕识字"
    )
    hardsub_roi: HardsubRoiPreset = Field(
        default="bottom", description="硬字幕 OCR 裁切区域：bottom / lower_mid / top"
    )
    recipe_preset_id: str | None = Field(
        default=None, description="可选：创建任务时套用的配方方案 id"
    )

    @model_validator(mode="after")
    def _normalize_subtitle_source(self) -> "TaskCreate":
        """向后兼容旧字段 use_platform_subtitles。"""
        if "subtitle_source" not in self.model_fields_set and self.use_platform_subtitles:
            self.subtitle_source = "platform"
        self.use_platform_subtitles = self.subtitle_source == "platform"
        return self

class TaskResponse(BaseModel):
    """任务的完整对外状态。

    路径类字段在对应产物尚未生成时为 ``None``；``current_stage`` 与
    ``completed_stages`` 共同支撑断点重试。
    """

    id: str
    source_url: str
    title: str | None = Field(default=None, description="采集后提取的原视频标题")
    status: TaskStatus
    progress: float = Field(default=0.0, ge=0.0, le=100.0)
    current_stage: TaskStatus | None = None
    completed_stages: list[TaskStatus] = Field(default_factory=list)

    auto_pipeline: bool = False
    demucs_enabled: bool = False
    pause_for_trim: bool = True
    use_platform_subtitles: bool = False
    glossary: dict[str, str] = Field(default_factory=dict)
    source_language: SourceLanguage = Field(
        default="ko", description="原片语种：ko 韩语 / ja 日语 / en 英语 / auto 自动检测"
    )
    creation_mode: CreationMode = Field(
        default="subtitle", description="制作模式：subtitle 字幕精翻 / narration AI 解说混剪"
    )
    tts_voice: str = Field(
        default="Vivian", description="百炼 qwen3-tts-flash 解说音色"
    )
    subtitle_source: SubtitleSource = Field(
        default="asr", description="字幕来源：asr / platform / ocr"
    )
    hardsub_roi: HardsubRoiPreset = Field(
        default="bottom",
        description="硬字幕 OCR 裁切区域：bottom / lower_mid / top / bottom_wide / full",
    )
    translation_warning: str = Field(
        default="", description="翻译未完成警告（如存在未获得中文译文的字幕行）"
    )
    translation_warnings: list[str] = Field(
        default_factory=list, description="翻译警告列表（兼容字段）"
    )

    workdir: str | None = None
    source_path: str | None = None
    proxy_path: str | None = None
    output_path: str | None = None
    cover_path: str | None = Field(
        default=None, description="本地生成的封面图路径（纯 FFmpeg 选帧合成）"
    )
    cover_title: str | None = Field(
        default=None, description="封面图上叠的标题（用户可手填，与成片顶部标题无关）"
    )
    media_info: dict[str, Any] = Field(default_factory=dict)

    subtitles: list[SubtitleItem] = Field(default_factory=list)
    recipe: RemixRecipe | None = None
    narration_segments: list[NarrationSegment] = Field(
        default_factory=list, description="AI 解说混剪模式下的分镜脚本"
    )
    publish_meta: PublishMeta | None = Field(
        default=None, description="发布文案（标题/简介/标签）；老任务可能为空"
    )

    error: str | None = None
    last_event_seq: int = Field(
        default=0,
        ge=0,
        description="最新一条持久化事件的 seq；SSE 续传游标的权威来源（0 表示尚无事件）",
    )
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class EventStreamState(BaseModel):
    """任务事件流的权威状态快照。

    供前端（或脚本）在建立 SSE 连接**之前**先对齐游标：不必依赖浏览器
    自己记住的 seq，也不必把整段历史重新回放一遍来判断「这个任务是否已经
    结束」。``last_event_seq`` 是最新持久化事件的序号，``terminal_seq`` 是
    最近一次终态事件（completed / failed）的序号（未结束过则为 0）。
    """

    task_id: str
    task_status: TaskStatus
    current_stage: TaskStatus | None = None
    progress: float = 0.0
    last_event_seq: int = Field(default=0, ge=0, description="最新持久化事件序号")
    last_event_type: str | None = Field(
        default=None, description="最新一条事件的类型（log/stage_change/completed…）"
    )
    terminal: bool = Field(default=False, description="是否已出现终态事件")
    terminal_seq: int = Field(default=0, ge=0, description="最近一次终态事件的 seq")
    updated_at: datetime | None = None


class CoverTitleRequest(BaseModel):
    """封面标题输入（用户在成片导出面板里手填的那行字）。

    标题只作用于封面图，与成片顶部标题 ``recipe.frame.top_title_text``
    各存各的：改封面不会回头改已渲染成片的配方，重渲染也不会把用户手填的
    封面文字冲掉。
    """

    title: str = Field(
        default="",
        max_length=40,
        description="封面主标题；空串表示生成无字封面（只出原帧）",
    )
