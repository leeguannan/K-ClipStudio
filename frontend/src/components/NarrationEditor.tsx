/**
 * 解说脚本编辑器（AI 解说混剪模式专属）。
 *
 * 方案 A 的工作台：
 * - 左侧复用代理预览流，点击右侧任一分镜段落即跳到该段 `start` 试看；
 * - 右侧是分镜列表：旁白概括段（narration）与原声高光段（original）交替，
 *   可改类型、改源片起止时间、改解说词、删段；
 * - 底部动作条：保存解说脚本 → 确认并开始 1080p 渲染。
 *
 * 关键约定：
 * - 段落的 `start` / `end` 指的是「剪裁后源片」的时间轴，与原片字幕同一条时间轴；
 * - 解说词长度决定 TTS 读速时长，这里按 4.5 字/秒做粗估，仅作参考提示；
 * - 真实时长由后端 qwen3-tts-flash 合成后校准，渲染时画面会严格对齐 TTS 音频。
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent as ReactMouseEvent,
} from "react";
import {
  CircleAlert,
  Film,
  LoaderCircle,
  LocateFixed,
  Plus,
  Save,
  Trash2,
  Volume2,
  VolumeX,
} from "lucide-react";

import { api } from "../api/client";
import { formatSeconds, parseTimecode, roundTenth } from "../lib/format";
import type {
  NarrationSegment,
  SubtitleItem,
  TaskResponse,
  TTSVoiceOption,
} from "../types/api";
import { actionFeedbackClass } from "../types/ui";
import type { ActionState } from "../types/ui";

export interface NarrationEditorProps {
  taskId: string;
  /** 任务快照：用于取原片中文字幕（方案 A 底部细节字幕）。 */
  task: TaskResponse;
  /** 当前解说分镜（父组件持有可变副本）。 */
  segments: NarrationSegment[];
  onSegmentsChange: (next: NarrationSegment[]) => void;
  /** 父组件执行 `PUT /api/tasks/{id}/narration`；同时把当前选中的音色一起存下去。 */
  onSave: (ttsVoice: string) => void;
  saving: boolean;
  saveState: ActionState;
  /** 父组件执行 `POST /api/tasks/{id}/render`。 */
  onRender: () => void;
  rendering: boolean;
  renderState: ActionState;
  /** 后端下发的音色目录。 */
  voices: TTSVoiceOption[];
  /** 百炼是否已配置 API Key。 */
  ttsConfigured: boolean;
}

/** 分镜段落的最短时长（秒）：比字幕的 0.1 秒宽松，避免规划出无效碎片。 */
const MIN_SEGMENT_DURATION = 0.8;
/** 中文 TTS 粗估语速（字/秒）：百炼 qwen3-tts-flash 播报解说词大致落在这个区间。 */
const CHARS_PER_SECOND = 4.5;
/** 默认新建段落长度（秒）。 */
const DEFAULT_SEGMENT_LENGTH = 15;

/**
 * 解说词读速粗估（秒）。
 *
 * 只作参考提示，不参与渲染决策：真实时长由后端 TTS 合成后回读 WAV 头确定。
 */
function estimateSpeechSeconds(text: string): number {
  const chars = text.replace(/\s+/g, "").length;
  if (chars === 0) return 0;
  return Math.round((chars / CHARS_PER_SECOND) * 10) / 10;
}

/** 重排 id：解说分镜的 id 必须严格从 0 连续递增（后端按 id 定位）。 */
function reindexSegments(items: NarrationSegment[]): NarrationSegment[] {
  return items.map((item, index) =>
    item.id === index ? item : { ...item, id: index },
  );
}

/**
 * 分镜时间修改的唯一裁决规则（与字幕编辑器同一套思路，但约束更宽）。
 *
 * - 下限 0；已知总时长时上限为该时长；
 * - 改 start：顶穿结束时间就停，至少留出 MIN_SEGMENT_DURATION；
 * - 改 end：不得早于 start + 最小长，也不得超过总时长。
 */
function resolveSegmentTime(
  current: { start: number; end: number },
  field: "start" | "end",
  rawSeconds: number,
  mode: "nudge" | "direct",
  maxTime: number | null,
): { start: number; end: number } {
  let nextStart = current.start;
  let nextEnd = current.end;

  if (field === "start") {
    let target = Math.max(0, roundTenth(rawSeconds));
    if (maxTime !== null) target = Math.min(target, maxTime);
    if (mode === "nudge") {
      const cap =
        current.end < MIN_SEGMENT_DURATION
          ? current.end
          : roundTenth(Math.max(0, current.end - MIN_SEGMENT_DURATION));
      nextStart = Math.min(target, cap);
    } else if (target <= roundTenth(current.end - MIN_SEGMENT_DURATION)) {
      nextStart = target;
    } else {
      const preserved = Math.max(
        MIN_SEGMENT_DURATION,
        roundTenth(current.end - current.start),
      );
      let end = roundTenth(target + preserved);
      if (maxTime !== null) end = Math.min(end, maxTime);
      nextStart = target;
      nextEnd = Math.max(end, nextStart);
    }
  } else {
    let target = Math.max(
      roundTenth(current.start + MIN_SEGMENT_DURATION),
      roundTenth(rawSeconds),
    );
    if (maxTime !== null && maxTime >= current.start) {
      target = Math.min(target, maxTime);
    }
    nextEnd = Math.max(target, current.start);
  }

  return { start: nextStart, end: nextEnd };
}

/**
 * 单个时间点的微调行：`起` / `止` 各一行。
 *
 * 受控本地草稿：输入过程中不打扰父组件，回车 / 失焦才提交；Esc 放弃修改。
 */
function TimeAdjustRow({
  label,
  value,
  onApply,
  onSetNow,
}: {
  label: string;
  value: number;
  onApply: (seconds: number, mode: "nudge" | "direct") => number;
  onSetNow: () => number | null;
}) {
  const [draft, setDraft] = useState(() => formatSeconds(value));
  const skipBlurRef = useRef(false);

  useEffect(() => {
    setDraft(formatSeconds(value));
  }, [value]);

  const commit = (raw: string): number => {
    const parsed = parseTimecode(raw);
    if (parsed === null) return value;
    return onApply(parsed, "direct");
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      event.stopPropagation();
      const applied = commit(draft);
      setDraft(formatSeconds(applied));
      skipBlurRef.current = true;
      event.currentTarget.blur();
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      setDraft(formatSeconds(value));
      skipBlurRef.current = true;
      event.currentTarget.blur();
    }
  };

  const handleBlur = () => {
    if (skipBlurRef.current) {
      skipBlurRef.current = false;
      return;
    }
    const applied = commit(draft);
    setDraft(formatSeconds(applied));
  };

  /** ± 按钮：默认 0.1 秒，按住 Shift 走 0.5 秒。 */
  const nudge = (event: ReactMouseEvent<HTMLButtonElement>, sign: 1 | -1) => {
    event.stopPropagation();
    const step = event.shiftKey ? 0.5 : 0.1;
    const applied = onApply(value + sign * step, "nudge");
    setDraft(formatSeconds(applied));
  };

  const buttonClass =
    "h-5 w-5 shrink-0 rounded border border-zinc-700/80 bg-zinc-950/60 text-[11px] leading-none text-zinc-400 transition hover:border-brand-400 hover:text-brand-200";

  return (
    <span
      className="flex items-center gap-1"
      onClick={(event) => event.stopPropagation()}
    >
      <span className="w-3 shrink-0 text-[10px] text-zinc-500">{label}</span>
      <button
        type="button"
        title="提前 0.1 秒（按住 Shift 提前 0.5 秒）"
        aria-label={`${label}提前 0.1 秒`}
        onClick={(event) => nudge(event, -1)}
        className={buttonClass}
      >
        -
      </button>
      <input
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        onClick={(event) => event.stopPropagation()}
        onFocus={(event) => {
          event.stopPropagation();
          event.currentTarget.select();
        }}
        onBlur={handleBlur}
        onKeyDown={handleKeyDown}
        aria-label={`${label}时间`}
        className="w-[58px] rounded border border-zinc-700/80 bg-zinc-950/80 px-1 py-0.5 text-center font-mono text-[11px] text-zinc-200 focus:border-brand-400 focus:outline-none"
      />
      <button
        type="button"
        title="延后 0.1 秒（按住 Shift 延后 0.5 秒）"
        aria-label={`${label}延后 0.1 秒`}
        onClick={(event) => nudge(event, 1)}
        className={buttonClass}
      >
        +
      </button>
      <button
        type="button"
        title="设为当前视频播放位置"
        aria-label="设为当前视频播放位置"
        onClick={(event) => {
          event.stopPropagation();
          const applied = onSetNow();
          if (applied !== null) setDraft(formatSeconds(applied));
        }}
        className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded border border-zinc-700/80 bg-zinc-950/60 text-zinc-400 transition hover:border-brand-400 hover:text-brand-200"
      >
        <LocateFixed className="h-3 w-3" aria-hidden="true" />
      </button>
    </span>
  );
}

export function NarrationEditor({
  taskId,
  task,
  segments,
  onSegmentsChange,
  onSave,
  saving,
  saveState,
  onRender,
  rendering,
  renderState,
  voices,
  ttsConfigured,
}: NarrationEditorProps) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [videoFailed, setVideoFailed] = useState(false);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  /** 音色试听状态：null=未播放；"loading"=合成中；"playing"=播放中。 */
  const [previewState, setPreviewState] = useState<"loading" | "playing" | null>(null);
  const previewAudioRef = useRef<HTMLAudioElement | null>(null);

  /** 试听音色：与「新建任务」弹窗同一后端端点。 */
  const [voice, setVoice] = useState(() => task.tts_voice ?? "Vivian");
  const [voiceError, setVoiceError] = useState<string | null>(null);

  // 切换任务时重置播放器降级态、选中行，并停掉正在播放的试听音频。
  useEffect(() => {
    setVideoFailed(false);
    setSelectedId(null);
    const audio = previewAudioRef.current;
    if (audio) {
      audio.pause();
      audio.currentTime = 0;
      if (audio.src.startsWith("blob:")) URL.revokeObjectURL(audio.src);
      audio.removeAttribute("src");
      previewAudioRef.current = null;
    }
    setPreviewState(null);
  }, [taskId]);

  // 任务音色被后端更新时同步本地选择。
  useEffect(() => {
    setVoice(task.tts_voice ?? "Vivian");
  }, [task.tts_voice]);

  // 卸载时释放试听音频。
  useEffect(() => {
    return () => {
      previewAudioRef.current?.pause();
      previewAudioRef.current = null;
    };
  }, []);

  /** 停止当前试听播放。 */
  const stopPreview = useCallback(() => {
    const audio = previewAudioRef.current;
    if (audio) {
      audio.pause();
      audio.currentTime = 0;
      if (audio.src.startsWith("blob:")) URL.revokeObjectURL(audio.src);
      audio.removeAttribute("src");
      previewAudioRef.current = null;
    }
    setPreviewState(null);
  }, []);

  const handlePreviewVoice = useCallback(async () => {
    if (previewState === "playing") {
      stopPreview();
      return;
    }
    setPreviewState("loading");
    setVoiceError(null);
    try {
      const blob = await api.previewTts(voice);
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      previewAudioRef.current = audio;
      audio.addEventListener("ended", () => stopPreview());
      audio.addEventListener("error", () => stopPreview());
      await audio.play();
      setPreviewState("playing");
    } catch (cause) {
      stopPreview();
      setVoiceError((cause as Error).message || "音色试听失败");
    }
  }, [previewState, stopPreview, voice]);

  /** 原片中文字幕：命中某个分镜区间的条目（取前两条做预览）。 */
  const subtitles = task.subtitles ?? [];

  /** 视频总时长（秒）；元数据未就绪返回 null。 */
  const getDuration = useCallback((): number | null => {
    const video = videoRef.current;
    if (!video) return null;
    const duration = video.duration;
    return typeof duration === "number" &&
      Number.isFinite(duration) &&
      duration > 0
      ? duration
      : null;
  }, []);

  /** 跳转到分镜起点试看。 */
  const jumpTo = useCallback((segment: NarrationSegment) => {
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = segment.start;
    try {
      void video.play().catch(() => undefined);
    } catch {
      /* 自动播放被拒绝时静默忽略 */
    }
  }, []);

  /** 统一的时间修改入口：± 按钮、直接输入时间码、「设为此刻」都落在这里。 */
  const handleTimeChange = useCallback(
    (
      segment: NarrationSegment,
      field: "start" | "end",
      rawSeconds: number,
      mode: "nudge" | "direct",
    ): number => {
      const duration = getDuration();
      const maxTime = duration === null ? null : roundTenth(duration);
      const next = resolveSegmentTime(
        { start: segment.start, end: segment.end },
        field,
        rawSeconds,
        mode,
        maxTime,
      );
      if (next.start !== segment.start || next.end !== segment.end) {
        onSegmentsChange(
          segments.map((s) =>
            s.id === segment.id
              ? { ...s, start: next.start, end: next.end }
              : s,
          ),
        );
      }
      return field === "start" ? next.start : next.end;
    },
    [getDuration, onSegmentsChange, segments],
  );

  const handleSetNow = useCallback(
    (segment: NarrationSegment, field: "start" | "end"): number | null => {
      const video = videoRef.current;
      if (!video) return null;
      const current = video.currentTime;
      if (!Number.isFinite(current)) return null;
      return handleTimeChange(segment, field, roundTenth(current), "direct");
    },
    [handleTimeChange],
  );

  /** 切换段落类型：narration ↔ original。 */
  const handleToggleKind = useCallback(
    (segment: NarrationSegment) => {
      onSegmentsChange(
        segments.map((s) =>
          s.id === segment.id
            ? {
                ...s,
                kind: s.kind === "narration" ? "original" : "narration",
                // 切成旁白段时给一段占位解说词，避免保存时被后端判为空。
                narration_text:
                  s.kind === "narration"
                    ? s.narration_text
                    : s.narration_text || "这里替换成你的解说词",
              }
            : s,
        ),
      );
    },
    [onSegmentsChange, segments],
  );

  /** 编辑解说词。 */
  const handleTextChange = useCallback(
    (segment: NarrationSegment, value: string) => {
      onSegmentsChange(
        segments.map((s) =>
          s.id === segment.id ? { ...s, narration_text: value } : s,
        ),
      );
    },
    [onSegmentsChange, segments],
  );

  /** 删除单段并重排 id。 */
  const handleDelete = useCallback(
    (segment: NarrationSegment) => {
      onSegmentsChange(
        reindexSegments(segments.filter((s) => s.id !== segment.id)),
      );
      if (selectedId === segment.id) setSelectedId(null);
    },
    [onSegmentsChange, selectedId, segments],
  );

  /** 新增一段：接在最后一段之后；没有段落时从当前播放位置起算。 */
  const handleAdd = useCallback(() => {
    const last = segments.length > 0 ? segments[segments.length - 1] : null;
    const video = videoRef.current;
    const current = video && Number.isFinite(video.currentTime) ? video.currentTime : 0;
    const start = roundTenth(last ? last.end : current);
    const duration = getDuration();
    const end = roundTenth(start + DEFAULT_SEGMENT_LENGTH);
    const entry: NarrationSegment = {
      id: -1,
      kind: "narration",
      start,
      end: duration === null ? end : Math.min(end, roundTenth(duration)),
      narration_text: "",
      reason: "",
    };
    const next = reindexSegments([...segments, entry]);
    onSegmentsChange(next);
    setSelectedId(next.length - 1);
  }, [getDuration, onSegmentsChange, segments]);

  /** 命中的原片中文字幕（区间相交，取前两条）。 */
  const matchedSubtitles = useCallback(
    (segment: NarrationSegment): SubtitleItem[] =>
      subtitles
        .filter(
          (item) =>
            Math.min(item.end, segment.end) - Math.max(item.start, segment.start) >=
            0.05,
        )
        .slice(0, 2),
    [subtitles],
  );

  /** 统计：旁白段数 / 原声段数 / 源片总覆盖时长。 */
  const stats = useMemo(() => {
    let narration = 0;
    let original = 0;
    let covered = 0;
    for (const segment of segments) {
      if (segment.kind === "narration") narration += 1;
      else original += 1;
      covered += Math.max(0, segment.end - segment.start);
    }
    return { narration, original, covered };
  }, [segments]);

  const selectedVoice = voices.find((item) => item.id === voice);

  return (
    <section className="studio-panel p-4">
      <header className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-zinc-100">解说脚本</h2>
        <div className="flex items-center gap-3 text-xs text-zinc-400">
          <span>旁白 {stats.narration} 段</span>
          <span>原声 {stats.original} 段</span>
          <span>覆盖源片 {formatSeconds(stats.covered)}</span>
        </div>
      </header>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,0.78fr)_minmax(0,1.22fr)] xl:grid-cols-[minmax(0,0.82fr)_minmax(0,1.18fr)]">
        {/* ---- 左：代理预览流 ---- */}
        <div className="min-w-0">
          {videoFailed ? (
            <div className="flex w-full flex-col items-center justify-center gap-2 rounded-lg border border-zinc-800 bg-zinc-900/70 px-6 py-16 text-center">
              <CircleAlert className="h-6 w-6 text-amber-400" aria-hidden="true" />
              <p className="text-sm font-medium text-zinc-200">代理预览流尚未由后端提供</p>
              <p className="text-xs text-zinc-500">
                后端{" "}
                <span className="font-mono">
                  /api/tasks/{taskId}/media/proxy
                </span>{" "}
                落地后即可在此试看分镜。
              </p>
            </div>
          ) : (
            <div className="relative overflow-hidden rounded-lg bg-black">
              <video
                ref={videoRef}
                controls
                preload="metadata"
                className="w-full"
                src={api.proxyStreamUrl(taskId)}
                onError={() => setVideoFailed(true)}
              />
            </div>
          )}
          <p className="mt-2 text-xs text-zinc-500">
            点击右侧任一分镜段落即可跳到该段起点试看。
          </p>
        </div>

        {/* ---- 右：分镜列表 ---- */}
        <div className="min-w-0">
          {/* 顶部工具条 */}
          <div className="mb-2 flex flex-wrap items-end gap-2 rounded-lg border border-zinc-800 bg-zinc-900/60 p-2">
            <label className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="text-[10px] text-zinc-500">解说音色</span>
              <select
                value={voice}
                onChange={(event) => setVoice(event.target.value)}
                className="studio-input text-xs"
                aria-label="解说音色"
              >
                {(voices.length > 0
                  ? voices
                  : [{ id: "Vivian", name: "十三（女）", style: "拽萌吐槽、网感强" }]
                ).map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}（{item.id}）
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              onClick={() => void handlePreviewVoice()}
              disabled={!ttsConfigured || previewState === "loading"}
              className="studio-btn flex items-center gap-1 whitespace-nowrap text-xs"
              title={ttsConfigured ? "试听该音色" : "未配置百炼 API Key，暂不可试听"}
            >
              {previewState === "loading" ? (
                <LoaderCircle className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              ) : previewState === "playing" ? (
                <VolumeX className="h-3.5 w-3.5" aria-hidden="true" />
              ) : (
                <Volume2 className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              {previewState === "playing" ? "停止" : "试听音色"}
            </button>
            <button
              type="button"
              onClick={handleAdd}
              className="studio-btn flex items-center gap-1 whitespace-nowrap text-xs"
              title="新增一个分镜段落"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              新增分镜段
            </button>
            {selectedVoice ? (
              <p className="w-full text-[10px] text-zinc-500">{selectedVoice.style}</p>
            ) : null}
            {voiceError ? (
              <p className="w-full text-[10px] text-rose-400">{voiceError}</p>
            ) : null}
          </div>

          {segments.length === 0 ? (
            <p className="rounded-lg border border-zinc-800 px-3 py-10 text-center text-sm text-zinc-500">
              暂无解说分镜，等待 AI 导演脚本生成，或点「新增分镜段」手动起草。
            </p>
          ) : (
            <div className="flex max-h-[520px] flex-col gap-2 overflow-y-auto pr-1">
              {segments.map((segment) => {
                const hits = matchedSubtitles(segment);
                const active = selectedId === segment.id;
                const speech = estimateSpeechSeconds(segment.narration_text);
                return (
                  <div
                    key={segment.id}
                    onClick={() => {
                      setSelectedId(segment.id);
                      jumpTo(segment);
                    }}
                    className={`cursor-pointer rounded-lg border px-3 py-2 transition ${
                      active
                        ? "border-brand-400/70 bg-brand-300/10"
                        : "border-zinc-800 bg-zinc-900/50 hover:border-zinc-700"
                    }`}
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-xs text-zinc-500">
                        {segment.id}
                      </span>
                      <button
                        type="button"
                        onClick={(event) => {
                          event.stopPropagation();
                          handleToggleKind(segment);
                        }}
                        className={`rounded px-2 py-0.5 text-[11px] font-medium transition ${
                          segment.kind === "narration"
                            ? "bg-brand-300/20 text-brand-200"
                            : "bg-sky-500/20 text-sky-200"
                        }`}
                        title="切换旁白概括 / 原声高光"
                      >
                        {segment.kind === "narration" ? "旁白概括" : "原声高光"}
                      </button>
                      <span className="text-[11px] text-zinc-500">
                        时长 {formatSeconds(segment.end - segment.start)}
                      </span>
                      <button
                        type="button"
                        title="删除此段"
                        aria-label={`删除第 ${segment.id} 段`}
                        onClick={(event) => {
                          event.stopPropagation();
                          handleDelete(segment);
                        }}
                        className="ml-auto inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-zinc-600 transition hover:bg-rose-500/10 hover:text-rose-400"
                      >
                        <Trash2 className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </div>

                    <div className="mt-1.5 flex flex-wrap items-center gap-4">
                      <TimeAdjustRow
                        label="起"
                        value={segment.start}
                        onApply={(seconds, mode) =>
                          handleTimeChange(segment, "start", seconds, mode)
                        }
                        onSetNow={() => handleSetNow(segment, "start")}
                      />
                      <TimeAdjustRow
                        label="止"
                        value={segment.end}
                        onApply={(seconds, mode) =>
                          handleTimeChange(segment, "end", seconds, mode)
                        }
                        onSetNow={() => handleSetNow(segment, "end")}
                      />
                    </div>

                    {segment.kind === "narration" ? (
                      <div className="mt-2">
                        <textarea
                          value={segment.narration_text}
                          rows={2}
                          spellCheck={false}
                          onClick={(event) => event.stopPropagation()}
                          onChange={(event) =>
                            handleTextChange(segment, event.target.value)
                          }
                          placeholder="中文解说词（口语化、有网感，约 18~55 字）"
                          className="w-full resize-y rounded-md border border-zinc-700 bg-zinc-950/70 px-2 py-1 text-sm text-zinc-100 outline-none transition placeholder:text-zinc-600 focus:border-brand-400"
                        />
                        <p className="mt-1 text-right text-[10px] text-zinc-500">
                          预估读速约 {speech.toFixed(1)}s
                        </p>
                      </div>
                    ) : null}

                    {segment.reason ? (
                      <details className="mt-1 text-[11px] text-zinc-500">
                        <summary className="cursor-pointer select-none">
                          AI 选段理由
                        </summary>
                        <p className="mt-1 whitespace-pre-wrap">{segment.reason}</p>
                      </details>
                    ) : null}

                    {hits.length > 0 ? (
                      <p className="mt-1 text-[11px] text-zinc-500">
                        该区间原片中文字幕：
                        {hits.map((item) => item.zh || item.ko).join(" / ")}
                      </p>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* ---- 操作区 ---- */}
      <div className="mt-4 flex flex-col gap-4 border-t border-zinc-800 pt-4 lg:flex-row lg:items-start lg:justify-between">
        <div className="flex flex-col items-start gap-2">
          <button
            type="button"
            className="studio-btn-primary"
            disabled={saving || segments.length === 0}
            onClick={() => onSave(voice)}
          >
            {saving ? (
              <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Save className="h-4 w-4" aria-hidden="true" />
            )}
            保存解说脚本
          </button>
          {saveState.status !== "idle" ? (
            <p
              className={`rounded-md border px-2.5 py-1.5 text-xs ${actionFeedbackClass(
                saveState,
              )}`}
            >
              {saveState.message}
            </p>
          ) : null}
        </div>

        <div className="flex flex-col items-start gap-2 lg:items-end">
          <p className="max-w-md text-xs text-zinc-500">
            渲染时旁白段会压低原声播报配音，底部仍保留对应原片中文字幕（可在「中文字幕校对」页细修）。
          </p>
          <button
            type="button"
            className="studio-btn-primary"
            disabled={rendering || segments.length === 0}
            onClick={onRender}
          >
            {rendering ? (
              <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Film className="h-4 w-4" aria-hidden="true" />
            )}
            确认并开始 1080p 渲染
          </button>
          {renderState.status !== "idle" ? (
            <p
              className={`rounded-md border px-2.5 py-1.5 text-xs ${actionFeedbackClass(
                renderState,
              )}`}
            >
              {renderState.message}
            </p>
          ) : null}
        </div>
      </div>
    </section>
  );
}
