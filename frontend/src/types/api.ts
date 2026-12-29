/**
 * 与后端 `backend/app/schemas.py` 一一对应的强类型镜像。
 *
 * 契约来源冻结：backend/app/schemas.py
 * - TaskStatus（10 态）           → TaskStatus
 * - EventType（6 类 SSE 事件）     → TaskEventType
 * - SubtitleItem                  → SubtitleItem
 * - FrameConfig                   → FrameConfig
 * - EffectsConfig                 → EffectsConfig
 * - SubtitleStyleConfig           → SubtitleStyleConfig
 * - RemixRecipe                   → RemixRecipe
 * - TaskCreate / TaskResponse     → TaskCreate / TaskResponse
 * - TrimRequest                   → TrimRequest
 * - TaskEvent（seq=-1 为实时帧）   → TaskEvent
 * - SourceLanguage                → SourceLanguage
 * - CreationMode                  → CreationMode
 * - NarrationSegment              → NarrationSegment
 * - TTSPreviewRequest（音色/台词） → TTSVoiceOption
 *
 * 本文件是前端唯一的后端契约入口，任何组件都不得自行声明同义结构。
 */

/** 任务生命周期十态（与 schemas.TaskStatus 完全一致）。 */
export type TaskStatus =
  | "QUEUED"
  | "DOWNLOADING"
  | "AWAITING_TRIM"
  | "AUDIO_PROCESSING"
  | "TRANSCRIBING"
  | "TRANSLATING"
  | "AWAITING_REVIEW"
  | "RENDERING"
  | "COMPLETED"
  | "FAILED";

/** SSE 事件类别（与 schemas.EventType 完全一致）。 */
export type TaskEventType =
  | "stage_change"
  | "progress"
  | "log"
  | "error"
  | "completed"
  | "failed";

export type OutputPreset = "portrait_1080p" | "landscape_1080p";
export type FrameStyle = "blur_bg" | "solid_bg" | "none";
export type ColorPreset = "none" | "vivid" | "warm";
export type SubtitleMode = "zh_only";

/** 字幕来源：语音转写 / 平台原文轨 / 画面硬字幕 OCR（成片保留原硬字幕不遮挡）。 */
export type SubtitleSource = "asr" | "platform" | "ocr";

/** 画面硬字幕 OCR 的字幕区域 ROI 预设（按画面高度比例裁切）。 */
export type HardsubRoiPreset =
  | "bottom"
  | "lower_mid"
  | "top"
  | "bottom_wide"
  | "full";

/** 原片语种：ko 韩语 / ja 日语 / en 英语 / auto 由 whisper 自动检测。 */
export type SourceLanguage = "ko" | "ja" | "en" | "auto";

/**
 * 制作模式：subtitle 字幕精翻（默认）/ narration AI 解说混剪。
 */
export type CreationMode = "subtitle" | "narration";

/** 单个解说分镜片段（与 schemas.NarrationSegment 一致）。 */
export interface NarrationSegment {
  id: number;
  /** narration 旁白概括段 / original 原声高光段 */
  kind: "narration" | "original";
  /** 对应剪裁后源片的起点（秒） */
  start: number;
  /** 对应剪裁后源片的终点（秒） */
  end: number;
  /** kind=narration 时的中文解说词 */
  narration_text: string;
  /** AI 选段看点备注，仅供前端参考 */
  reason: string;
}

/** 可选解说音色（后端 capabilities.tts_voices 下发）。 */
export interface TTSVoiceOption {
  id: string;
  name: string;
  style: string;
}

export interface SubtitleItem {
  id: number;
  start: number;
  end: number;
  ko: string;
  zh: string;
}

export interface FrameConfig {
  /** blur_bg 模糊 / solid_bg 纯色 / none 无 */
  style: FrameStyle;
  /** 十六进制颜色，如 "#111111" */
  bg_color: string;
  top_title_text: string;
  top_title_color: string;
  watermark_text: string;
}

export interface EffectsConfig {
  mirror: boolean;
  /** 0.8 ~ 1.5 */
  speed: number;
  color_preset: ColorPreset;
  progress_bar: boolean;
  /** 0.0 ~ 1.0 */
  bgm_volume: number;
  /** 内置 BGM 曲库曲目 key；空串 = 不加 BGM */
  bgm_key: string;
}

export interface SubtitleStyleConfig {
  mode: SubtitleMode;
  /** 20 ~ 120 */
  font_size: number;
  primary_color: string;
  outline_color: string;
  /** 底部垂直边距 0 ~ 500 */
  margin_v: number;
  /** 是否启用高对比度字幕底色块（v3.4；与 backend SubtitleStyleConfig 对齐） */
  bg_enabled: boolean;
  /** 字幕底色块颜色 */
  bg_color: string;
  /** 字幕底色块不透明度 0 ~ 1 */
  bg_opacity: number;
  /** 是否加粗字体 */
  bold: boolean;
}

/**
 * 发布文案套件（与 schemas.PublishMeta 一致）。
 *
 * 任务可能没有该字段（老任务 / 尚未生成），因此 TaskResponse 里是可选可空。
 */
export interface PublishMeta {
  /** 推荐爆款标题（3 条不同风格） */
  titles: string[];
  /** 视频简介（含钩子与剧情看点） */
  description: string;
  /** 话题标签（纯词条，不含 # 前缀） */
  tags: string[];
  generated_at?: string | null;
}

export interface RemixRecipe {
  output_preset: OutputPreset;
  frame: FrameConfig;
  effects: EffectsConfig;
  subtitle_style: SubtitleStyleConfig;
}

/** 已保存的二创配方方案（与 schemas.RecipePresetResponse 一致）。 */
export interface RecipePreset {
  id: string;
  name: string;
  recipe: RemixRecipe;
  created_at: string;
  updated_at: string;
}

export interface TaskCreate {
  source_url: string;
  /**
   * 登录态：cookies.txt 的绝对路径，或浏览器规格
   * （如 `chrome:/Users/you/Library/Application Support/Google/Chrome Dev`）。
   */
  cookies_path?: string | null;
  output_preset: OutputPreset;
  auto_pipeline: boolean;
  /**
   * 是否启用 demucs 人声分离。
   *
   * 省略（undefined）表示"未指定"，由服务端 `KCLIP_DEFAULT_DEMUCS` 决定默认值
   * （默认关闭）；显式传 true/false 则覆盖服务端默认。
   */
  demucs_enabled?: boolean;
  glossary: Record<string, string>;
  /** 下载完成后是否暂停等待人工剪裁去广告（auto_pipeline=true 时后端自动跳过） */
  pause_for_trim: boolean;
  /** 原片语种：ko 韩语 / ja 日语 / en 英语 / auto 自动检测 */
  source_language?: SourceLanguage;
  /** 制作模式：subtitle 字幕精翻 / narration AI 解说混剪 */
  creation_mode?: CreationMode;
  /**
   * 平台原文轨模式：仅抓取 YouTube 原文轨（人工原文字幕优先，不要求 zh-Hans 中文轨），
   * 跳过音频提取与语音转写，随后正常进入百炼大模型精翻（TRANSLATING）；
   * subtitle 与 narration 两种制作模式均可用。
   */
  use_platform_subtitles?: boolean;
  /** 字幕来源：asr 语音转写（默认）/ platform 平台原文轨 / ocr 画面硬字幕识字 */
  subtitle_source?: SubtitleSource;
  /** 画面硬字幕 OCR 的字幕区域（subtitle_source=ocr 时生效，默认 bottom） */
  hardsub_roi?: HardsubRoiPreset;
  /** 创建任务时套用的配方方案 id；不存在返回 404 */
  recipe_preset_id?: string | null;
  /** 百炼 qwen3-tts-flash 解说音色 */
  tts_voice?: string;
}

/**
 * GET /api/system/login-sources 返回的候选项（与 schemas.LoginSourceInfo 一致）。
 *
 * 只含规格与路径，不含任何 cookie 内容。
 */
export interface LoginSourceInfo {
  /** 可直接填入登录态字段的浏览器规格 */
  spec: string;
  /** 浏览器名（yt-dlp 口径，如 chrome / edge） */
  browser: string;
  /** 浏览器配置目录绝对路径 */
  profile: string;
  /** 展示名（配置目录名） */
  label: string;
  /** cookie 库文件路径（仅用于展示存在性） */
  cookie_db: string;
}

/**
 * POST /api/tasks/{id}/trim 请求体（与 schemas.TrimRequest 一致）。
 *
 * `skip=true` 表示保留全片直接进入听译；否则用 `start`/`end`（秒）标记
 * 要保留的连续区间 `[start, end]`。
 */
export interface TrimRequest {
  skip?: boolean;
  start?: number | null;
  end?: number | null;
}

/** SSE 单帧载荷。`seq === -1` 是不落盘的实时进度帧。 */
export interface TaskEvent {
  seq: number;
  task_id: string;
  type: TaskEventType;
  message: string;
  data: Record<string, unknown>;
  created_at?: string;
}

export interface TaskResponse {
  id: string;
  source_url: string;
  title: string | null;
  status: TaskStatus;
  /** 0 ~ 100，当前阶段进度 */
  progress: number;
  current_stage: TaskStatus | null;
  completed_stages: TaskStatus[];
  auto_pipeline: boolean;
  demucs_enabled: boolean;
  glossary: Record<string, string>;
  /** 下载完成后是否暂停等待人工剪裁去广告 */
  pause_for_trim: boolean;
  /** 原片语种：ko 韩语 / ja 日语 / en 英语 / auto 自动检测 */
  source_language?: SourceLanguage;
  /** 制作模式：subtitle 字幕精翻 / narration AI 解说混剪 */
  creation_mode?: CreationMode;
  /** 平台原文轨模式：原文来自 YouTube 原文轨，跳过转写，中文由百炼大模型精翻 */
  use_platform_subtitles?: boolean;
  /** 字幕来源：asr / platform / ocr */
  subtitle_source?: SubtitleSource;
  /** 画面硬字幕 OCR 的字幕区域预设 */
  hardsub_roi?: HardsubRoiPreset;
  /** 翻译未完成警告（存在未获得中文译文的字幕行）；非空时禁止渲染 */
  translation_warning?: string;
  /** 翻译警告列表（兼容字段） */
  translation_warnings?: string[];
  /** 百炼 qwen3-tts-flash 解说音色 */
  tts_voice?: string;
  /** AI 解说分镜脚本（仅 narration 模式） */
  narration_segments?: NarrationSegment[];
  workdir: string | null;
  source_path: string | null;
  proxy_path: string | null;
  output_path: string | null;
  /** 本地生成的封面图（纯 FFmpeg 选帧合成），未生成时为 null。 */
  cover_path?: string | null;
  /** 封面图上叠的标题（用户手填），与成片顶部标题无关。 */
  cover_title?: string | null;
  media_info: Record<string, unknown>;
  subtitles: SubtitleItem[];
  recipe: RemixRecipe | null;
  /** 发布文案（标题/简介/标签）；老任务或尚未生成时为 null */
  publish_meta?: PublishMeta | null;
  error: string | null;
  /** 最新一条持久化事件的 seq：SSE 续传游标的权威来源（0 表示尚无事件）。 */
  last_event_seq?: number;
  created_at: string;
  updated_at: string;
}

/**
 * GET /api/tasks/{id}/events/state 返回结构。
 *
 * 事件流的权威状态快照：客户端在建立 SSE 连接前先取它，就能对齐游标
 * 并知道任务是否已经结束，不必依赖浏览器自己记 seq，也不必把整段历史
 * 回放一遍来试探。
 */
export interface TaskEventState {
  task_id: string;
  task_status: TaskStatus;
  current_stage: TaskStatus | null;
  /** 0 ~ 100，当前阶段进度 */
  progress: number;
  /** 最新持久化事件序号 */
  last_event_seq: number;
  /** 最新一条事件的类型（log/stage_change/completed…） */
  last_event_type: string | null;
  /** 是否已出现终态事件 */
  terminal: boolean;
  /** 最近一次终态事件的 seq（未结束过则为 0） */
  terminal_seq: number;
  updated_at: string | null;
}

/** GET /api/system/capabilities 返回结构。 */
export interface ToolCapability {
  available: boolean;
  path: string | null;
}

/** GET /api/system/bgm-tracks 返回结构：内置 BGM 曲库条目。 */
export interface BgmTrack {
  /** 曲目稳定标识，写入配方 effects.bgm_key */
  key: string;
  title: string;
  style: string;
  /** 曲目时长（秒） */
  duration: number;
  license: string;
  source: string;
}

/**
 * 阿里云百炼（DashScope）接入状态。
 *
 * 后端只回报脱敏信息：**不含 API Key**，前端也不提供任何密钥输入/保存入口。
 */
export interface CloudLlmCapability {
  /** 是否已配置 API Key（仅布尔，不含 Key 本身） */
  configured: boolean;
  /** 接入域名，如 dashscope.aliyuncs.com */
  provider: string;
  /** Pass 1 视觉+翻译主模型 */
  model: string;
  /** Pass 2 纯文本批译模型 */
  text_model: string;
  /** TTS 合成模型（AI 解说配音） */
  tts_model?: string;
  /** 可选解说音色目录（前端直接拉取，不写死） */
  tts_voices?: TTSVoiceOption[];
}

export interface DiskCapability {
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
}

export interface FfmpegFilterCapability {
  /** drawtext：烧录标题/水印所需滤镜 */
  drawtext: boolean;
  /** ass：烧录字幕所需滤镜 */
  ass: boolean;
}

export interface Capabilities {
  ffmpeg: ToolCapability;
  ffprobe: ToolCapability;
  h264_videotoolbox: boolean;
  /** 字幕/标题烧录所需滤镜是否齐备（缺任一项则成片烧不上字） */
  ffmpeg_filters: FfmpegFilterCapability;
  /** ffmpeg 探测失败时的原因；正常时为 null */
  ffmpeg_error: string | null;
  yt_dlp: boolean;
  mlx_whisper: boolean;
  cloud_llm: CloudLlmCapability;
  /** demucs 人声分离的服务端默认开关（新建任务弹窗的初始状态）。 */
  demucs?: DemucsCapability;
  disk: DiskCapability;
}

/** 人声分离的服务端默认值（`KCLIP_DEFAULT_DEMUCS`）。 */
export interface DemucsCapability {
  default_enabled: boolean;
}

/** DELETE /api/tasks/{id}/cache 返回结构。 */
export interface CacheClearResult {
  task_id: string;
  removed: string[];
  freed_bytes: number;
  kept: string;
}

/** POST /api/tasks/{id}/cover 返回结构（按手填标题重新生成封面）。 */
export interface CoverResult {
  cover_path: string;
  cover_title: string;
}

/** DELETE /api/tasks/{id} 返回结构（彻底删除任务）。 */
export interface TaskDeleteResult {
  task_id: string;
  /** 已删除的工作目录文件（相对路径） */
  removed: string[];
  /** 释放的磁盘字节数 */
  freed_bytes: number;
  /** 记录是否命中删除（false 表示任务本来就不存在） */
  deleted: boolean;
}

/** 流水线规范推进顺序（与 schemas.PIPELINE_STAGES 一致，下载是首阶段）。 */
export const PIPELINE_STAGES: readonly TaskStatus[] = [
  "DOWNLOADING",
  "AWAITING_TRIM",
  "AUDIO_PROCESSING",
  "TRANSCRIBING",
  "TRANSLATING",
  "AWAITING_REVIEW",
  "RENDERING",
  "COMPLETED",
] as const;

/** 终态（与 schemas.TERMINAL_STATUSES 一致）。 */
export const TERMINAL_STATUSES: readonly TaskStatus[] = ["COMPLETED", "FAILED"] as const;

export const isTerminalStatus = (status: TaskStatus): boolean =>
  TERMINAL_STATUSES.includes(status);
