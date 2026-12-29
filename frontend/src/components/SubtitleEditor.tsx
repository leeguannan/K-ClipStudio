/**
 * 字幕校对台：左侧代理预览流（挂载实时字幕），右侧「原片原文 / 中文译文」对照表。
 *
 * 所改即所见：
 * - 画面字幕直接渲染当前 subtitles（即用户正在编辑的草稿），右侧改一个字，画面同步更新；
 * - 样式取自二创配方的 subtitle_style（字号 / 主色 / 描边色 / 底部边距），与最终 ASS 烧录一致；
 * - 点击字幕行、或切到别的字幕的编辑框，视频跳到该条起始处连续播放（不做单句循环）；
 * - 正在播放的那一条在右侧用柔和边框 + 「播放中」标签标出；
 * - 「时间」列可直接改起止时间：± 按钮微调、直接输入时间码、或「设为此刻」取当前播放位置；
 *   起止时间被改动后，画面叠加层按新的时间轴重新命中（暂停态同样立即生效）；
 * - 「+ 新增字幕」展开内联录入卡片（不用弹窗，免得盖住左侧画面）：
 *   可补写缺失台词、片名与屏幕花字；原文可留空，纯中文条目也能落表；
 * - 原片原文与中文译文两列都可编辑；每行序号下方可删除单条。
 *   增删后 id 统一重排为 0..n，保证「按 id 定位行」不错位。
 *
 * 降级策略：
 * - 视频直接交给浏览器请求（`<video src>`），不主动 fetch 探测；
 *   加载失败由 `onError` 捕获，播放器位置替换为明确的降级提示卡；
 * - 保存 / 渲染只调用父组件回调，本组件自身不发起任何请求。
 */

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
  type MouseEvent as ReactMouseEvent,
} from "react";
import {
  CircleAlert,
  Download,
  Film,
  FileText,
  LoaderCircle,
  LocateFixed,
  Plus,
  RotateCcw,
  Save,
  Trash2,
  Upload,
} from "lucide-react";

import { api } from "../api/client";
import { formatSeconds, parseTimecode, presetCanvasSize, roundTenth } from "../lib/format";
import {
  downloadText,
  formatDebugTxt,
  formatSrt,
  safeFileName,
  type DebugTxtMeta,
} from "../lib/subtitleExport";
import {
  parseSubtitleImport,
  type SubtitleImportResult,
} from "../lib/subtitleImport";
import { DEFAULT_SUBTITLE_STYLE, hexToRgba } from "../lib/recipe";
import { fitSubtitleText, subtitleSafeWidth } from "../lib/subtitleFit";
import type { OutputPreset, SubtitleItem, SubtitleStyleConfig } from "../types/api";
import { actionFeedbackClass } from "../types/ui";
import type { ActionState } from "../types/ui";

export interface SubtitleEditorProps {
  taskId: string;
  /** 当前字幕（父组件持有可变副本）。 */
  subtitles: SubtitleItem[];
  onSubtitlesChange: (next: SubtitleItem[]) => void;
  /** 父组件执行 `PUT /api/tasks/{id}/subtitles`。 */
  onSave: () => void;
  saving: boolean;
  saveState: ActionState;
  /** 父组件执行 `POST /api/tasks/{id}/render`。 */
  onRender: () => void;
  rendering: boolean;
  renderState: ActionState;
  /** 二创配方的字幕样式：字号 / 主色 / 描边色 / 底部边距，缺省回退默认样式。 */
  subtitleStyle?: SubtitleStyleConfig;
  /** 成片输出画幅：决定叠加层的逻辑画布尺寸，默认竖屏 1080×1920。 */
  outputPreset?: OutputPreset;
  /**
   * 导出对照 `.txt` 的头部元信息（标题 / 源链接 / 源语种 / 人声分离）。
   *
   * 可选：父组件没传时导出的 txt 只有字幕本体，功能不降级、只是少了溯源信息。
   */
  exportMeta?: DebugTxtMeta;
}

/**
 * 字幕表列宽：序号 / 时间 / 原文 / 中文。
 *
 * 必须自带 `grid`：`grid-cols-*` 只写 `grid-template-columns`，不写 `display: grid`
 * 的话整块仍是普通流式布局，四个单元格会挤成一行，序号与时间粘成「000:08.7」。
 */
const GRID_COLUMNS =
  "grid grid-cols-[36px_172px_minmax(0,0.9fr)_minmax(0,1.15fr)]";

/**
 * 逻辑画布按 output_preset 换算（竖屏 1080×1920 / 横屏 1920×1080）：
 * 字号、安全宽度与色块内边距都以画布宽度为基准等比缩放；
 * 叠加层距底部的距离按配方 margin_v / canvasHeight × 容器高度映射。
 * 因此字幕位置、字号与安全折行和 RecipePreview / 最终 ASS 成片同口径。
 * OVERLAY_BOTTOM 仅在容器尚未测量（frameHeight <= 0）时作为初始回退值。
 */
const OVERLAY_BOTTOM = 48;
/** seek 落点与字幕起点可能有毫秒级偏差，跳转后短暂保底显示该条。 */
const JUMP_HOLD_MS = 1200;
/**
 * 单条字幕的最短时长（秒）。
 *
 * 后端只校验 `end >= start`，但两条字幕贴在一起会在成片上闪出半帧，
 * 这里给每条留 0.1 秒的最小呼吸空间。
 */
const MIN_SUBTITLE_DURATION = 0.1;

/** 「翻译后导入」实时预览的结果：成功带完整解析结果，失败带中文原因。 */
type ImportPreview =
  | { ok: true; result: SubtitleImportResult }
  | { ok: false; error: string };

/**
 * 重新编号：字幕 id 必须严格从 0 连续递增。
 *
 * 人工新增 / 删除条目后，id 会与列表位置脱节；而前端按 id 定位行、
 * 后端 Schema 只校验 `id >= 0`，重复或跳号会让编辑与删除打错行。
 */
function reindexSubtitles(items: SubtitleItem[]): SubtitleItem[] {
  return items.map((item, index) =>
    item.id === index ? item : { ...item, id: index },
  );
}

/**
 * 时间修改的唯一裁决规则。
 *
 * 表格内微调与「新增字幕」表单共用同一套约束，避免两份规则写岔：
 * - 下限 0；视频总时长有效时上限为该时长；
 * - 改 start 且为微调（nudge）：不许顶穿当前结束时间；
 * - 改 start 且为直接设定（direct）：若越过结束时间太多，保留原时长顺延 end；
 * - 改 end：不得早于 start + 最小长，也不得超过总时长。
 */
function resolveTimeChange(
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
      // 微调只挪起点：顶到结束时间之前就停，至少留出最小时长。
      const cap =
        current.end < MIN_SUBTITLE_DURATION
          ? current.end
          : roundTenth(Math.max(0, current.end - MIN_SUBTITLE_DURATION));
      nextStart = Math.min(target, cap);
    } else if (target <= roundTenth(current.end - MIN_SUBTITLE_DURATION)) {
      // 仍在结束时间之内：只改起点。
      nextStart = target;
    } else {
      // 整句后移：保留原时长（至少 0.5 秒），顺延结束时间。
      const preserved = Math.max(0.5, roundTenth(current.end - current.start));
      let end = roundTenth(target + preserved);
      if (maxTime !== null) end = Math.min(end, maxTime);
      nextStart = target;
      nextEnd = Math.max(end, nextStart);
    }
  } else {
    // 结束时间：不得早于起点 + 最小时长，也不得超过总时长。
    let target = Math.max(
      roundTenth(current.start + MIN_SUBTITLE_DURATION),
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
 * 组件只管输入交互与回显，取值约束（不越界、`end >= start`）一律由父组件的
 * `handleTimeChange` 裁决，避免同一套规则写两份、改一处漏一处。
 *
 * 交互要点：
 * - 受控本地草稿：输入过程中不打扰父组件，回车 / 失焦才提交；
 * - 回车提交并失焦，Esc 放弃修改并恢复原值；
 * - 解析失败（用户敲了 `12:xx` 这类非法值）安静回退到原有效时间，不弹错误；
 * - 所有控件都 `stopPropagation`：整行点击会跳播放，调时间不该把视频拽回旧起点。
 */
function TimeAdjustRow({
  label,
  value,
  onApply,
  onSetNow,
}: {
  label: string;
  /** 当前生效的时间值（秒）。 */
  value: number;
  /** 提交新值（秒）并返回实际生效的值（父组件钳位后的结果）。 */
  onApply: (seconds: number, mode: "nudge" | "direct") => number;
  /** 「设为此刻」：取当前播放位置，返回实际生效的值；无视频时返回 null。 */
  onSetNow: () => number | null;
}) {
  /** 本地草稿：用户敲的原文，失焦后回显为规范时间码。 */
  const [draft, setDraft] = useState(() => formatSeconds(value));
  /** 回车 / Esc 提交后紧跟的那次 blur 不再重复提交。 */
  const skipBlurRef = useRef(false);

  // 外部值变化（微调、其它入口改动、切换任务）时同步显示。
  useEffect(() => {
    setDraft(formatSeconds(value));
  }, [value]);

  /** 提交草稿；非法输入返回原值，静默回退。 */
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
          // 聚焦即全选，直接敲数字就能改写。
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

/**
 * 新增字幕的内联录入卡片。
 *
 * 刻意不用 Modal：校对台左侧就是视频预览，弹窗会把画面盖住，
 * 而新增字幕（片名 / 花字 / 缺失台词）恰恰要「看着画面找时间点」。
 * 卡片展开在字幕表上方，紧贴表格，用户视线不必来回跳。
 */
function NewSubtitleForm({
  getCurrentTime,
  getDuration,
  onCancel,
  onSubmit,
}: {
  /** 取当前播放位置（秒）；视频未就绪返回 null。 */
  getCurrentTime: () => number | null;
  /** 取视频总时长（秒）；元数据未就绪返回 null。 */
  getDuration: () => number | null;
  onCancel: () => void;
  onSubmit: (draft: { start: number; end: number; ko: string; zh: string }) => void;
}) {
  /** 打开瞬间的默认起点：当前播放位置（视频未就绪时回退 0）。 */
  const [start, setStart] = useState(() => {
    const current = getCurrentTime();
    return Math.max(0, current === null ? 0 : roundTenth(current));
  });
  /** 默认终点：起点 + 3 秒；已知总时长时钳位，但至少留出最小时长。 */
  const [end, setEnd] = useState(() => {
    const current = getCurrentTime();
    const base = Math.max(0, current === null ? 0 : roundTenth(current));
    const candidate = roundTenth(base + 3);
    const duration = getDuration();
    if (duration === null) return candidate;
    return Math.max(
      roundTenth(base + MIN_SUBTITLE_DURATION),
      Math.min(candidate, roundTenth(duration)),
    );
  });
  const [ko, setKo] = useState("");
  const [zh, setZh] = useState("");

  /** 时间上限：视频总时长；未知时不限。 */
  const maxTime = (() => {
    const duration = getDuration();
    return duration === null ? null : roundTenth(duration);
  })();

  /** 复用与表格内一致的裁决规则。 */
  const applyField = (
    field: "start" | "end",
    seconds: number,
    mode: "nudge" | "direct",
  ): number => {
    const next = resolveTimeChange({ start, end }, field, seconds, mode, maxTime);
    setStart(next.start);
    setEnd(next.end);
    return field === "start" ? next.start : next.end;
  };

  /** 「设为此刻」：抓当前播放位置写入起止时间。 */
  const setNow = (field: "start" | "end"): number | null => {
    const current = getCurrentTime();
    if (current === null) return null;
    return applyField(field, roundTenth(current), "direct");
  };

  /** 原文字词与中文至少填一项，纯空白提交没有意义。 */
  const canSubmit = ko.trim().length > 0 || zh.trim().length > 0;

  return (
    <div className="mb-2 rounded-lg border border-brand-400/40 bg-zinc-900/80 p-3">
      <div className="mb-2 flex items-center justify-between gap-2">
        <p className="text-xs font-medium text-zinc-200">
          新增字幕（片名 / 花字 / 缺失台词）
        </p>
        <button
          type="button"
          onClick={onCancel}
          title="取消新增"
          className="rounded px-1.5 py-0.5 text-[11px] text-zinc-400 transition hover:bg-zinc-800 hover:text-zinc-100"
        >
          取消
        </button>
      </div>

      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-4">
          <TimeAdjustRow
            label="起"
            value={start}
            onApply={(seconds, mode) => applyField("start", seconds, mode)}
            onSetNow={() => setNow("start")}
          />
          <TimeAdjustRow
            label="止"
            value={end}
            onApply={(seconds, mode) => applyField("end", seconds, mode)}
            onSetNow={() => setNow("end")}
          />
        </div>

        <textarea
          value={ko}
          onChange={(event) => setKo(event.target.value)}
          rows={2}
          spellCheck={false}
          placeholder="可选：原片台词或花字（纯中文片名可留空）"
          className="studio-input resize-y"
        />
        <textarea
          value={zh}
          onChange={(event) => setZh(event.target.value)}
          rows={2}
          spellCheck={false}
          placeholder="中文内容（如片名、花字说明或台词译文）"
          className="studio-input resize-y"
        />

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="studio-btn-primary"
            disabled={!canSubmit}
            onClick={() => onSubmit({ start, end, ko, zh })}
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            插入字幕表
          </button>
          {canSubmit ? null : (
            <p className="text-[11px] text-zinc-500">原文字词与中文至少填写一项</p>
          )}
        </div>
      </div>
    </div>
  );
}

export function SubtitleEditor({
  taskId,
  subtitles,
  onSubtitlesChange,
  onSave,
  saving,
  saveState,
  onRender,
  rendering,
  renderState,
  subtitleStyle,
  outputPreset = "portrait_1080p",
  exportMeta,
}: SubtitleEditorProps) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  /** 播放器容器元素：测量显示宽度，字幕字号按此等比缩放。 */
  const [frameEl, setFrameEl] = useState<HTMLDivElement | null>(null);
  const [frameWidth, setFrameWidth] = useState(0);
  const [frameHeight, setFrameHeight] = useState(0);
  const { width: canvasWidth, height: canvasHeight } =
    presetCanvasSize(outputPreset);
  /** 代理预览流不可用时的降级标记。 */
  const [videoFailed, setVideoFailed] = useState(false);
  /** 当前选中的字幕行 id。 */
  const [selectedId, setSelectedId] = useState<number | null>(null);
  /** 当前播放命中的字幕行 id。 */
  const [playingId, setPlayingId] = useState<number | null>(null);
  /** 画面字幕显示开关，默认开启（便于与原片自带字幕对照）。 */
  const [overlayOn, setOverlayOn] = useState(true);
  /** 是否正在播放：只决定要不要跑 requestAnimationFrame 轮询。 */
  const [isPlaying, setIsPlaying] = useState(false);
  /** 是否展开「新增字幕」内联录入卡片。 */
  const [addingSubtitle, setAddingSubtitle] = useState(false);
  /** 是否展开「翻译后导入」内联面板。 */
  const [importOpen, setImportOpen] = useState(false);
  /** 导入面板：文件内容与粘贴共用同一份文本。 */
  const [importText, setImportText] = useState("");
  /** 导入面板：`.srt` 时是否按时间轴保留左侧原片原文对照，默认勾选。 */
  const [importPreserveSource, setImportPreserveSource] = useState(true);
  /** 导入面板：文件读取失败等本次输入级错误（优先于解析错误展示）。 */
  const [importReadError, setImportReadError] = useState<string | null>(null);
  const importFileRef = useRef<HTMLInputElement | null>(null);
  /**
   * 上一次确认导入前的字幕快照：用于「撤销本次导入」。
   * `null` 表示当前没有可撤销的导入。
   */
  const [undoSnapshot, setUndoSnapshot] = useState<SubtitleItem[] | null>(null);
  /** 覆盖成功后展示的内联提示条内容（导入条数）。 */
  const [importBanner, setImportBanner] = useState<string | null>(null);

  /** 精确播放位置放在 ref 里，避免每帧 setState 引发整张表重渲染。 */
  const currentTimeRef = useRef(0);
  /** 最新字幕列表的引用，供 rAF 回调读到最新数据。 */
  const subtitlesRef = useRef(subtitles);
  subtitlesRef.current = subtitles;
  /** 跳转保底：seek 真正落定前，画面仍显示目标那一条。 */
  const jumpHoldRef = useRef<{ id: number; until: number } | null>(null);

  // 切换任务时重置播放器降级态、选中行与播放命中行。
  useEffect(() => {
    setVideoFailed(false);
    setSelectedId(null);
    setPlayingId(null);
    currentTimeRef.current = 0;
    jumpHoldRef.current = null;
    // 「撤销本次导入」只对导入当时那个任务有效：换任务即失效。
    setUndoSnapshot(null);
    setImportBanner(null);
    setImportOpen(false);
    setImportText("");
    setImportReadError(null);
    setImportPreserveSource(true);
  }, [taskId]);

  // 保存成功后自动清理撤销快照与提示条：新快照已落盘，不再允许回滚到保存前。
  const saveSucceeded = saveState.status === "success";
  useEffect(() => {
    if (!saveSucceeded) return;
    setUndoSnapshot(null);
    setImportBanner(null);
  }, [saveSucceeded]);

  /** 按播放位置命中字幕：落在 [start, end] 闭区间内的第一条即为当前句。 */
  const matchPlayingId = useCallback(
    (time: number, list: SubtitleItem[]): number | null => {
      for (const item of list) {
        if (time >= item.start && time <= item.end) return item.id;
      }
      return null;
    },
    [],
  );

  /** 同步播放位置到「正在播放」高亮；只在命中行变化时才触发重渲染。 */
  const syncTime = useCallback(
    (time: number) => {
      currentTimeRef.current = time;
      const hit = matchPlayingId(time, subtitlesRef.current);
      if (hit !== null) {
        jumpHoldRef.current = null;
        setPlayingId((prev) => (prev === hit ? prev : hit));
        return;
      }
      const hold = jumpHoldRef.current;
      if (hold && Date.now() < hold.until) {
        setPlayingId((prev) => (prev === hold.id ? prev : hold.id));
        return;
      }
      setPlayingId((prev) => (prev === null ? prev : null));
    },
    [matchPlayingId],
  );

  // 播放中用 rAF 读取 video.currentTime：timeupdate 约 4Hz，字幕会明显滞后于口型。
  useEffect(() => {
    if (!isPlaying) return;
    let raf = 0;
    const tick = () => {
      const video = videoRef.current;
      if (video) syncTime(video.currentTime);
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [isPlaying, syncTime]);

  // 起止时间被改动后，画面叠加层要按新的时间轴重新命中：暂停态同样要立刻生效。
  useEffect(() => {
    syncTime(videoRef.current?.currentTime ?? currentTimeRef.current);
  }, [subtitles, syncTime]);

  /** 测量容器宽高：宽用于字号/折行缩放，高用于按 margin_v 等比定位。 */
  const measureFrame = useCallback((element: HTMLElement) => {
    const rect = element.getBoundingClientRect();
    setFrameWidth(rect.width);
    setFrameHeight(rect.height);
  }, []);

  // 容器尺寸变化时重算字幕字号与底部位置（预览区随窗口伸缩）。
  useEffect(() => {
    if (!frameEl) return;
    const apply = (width: number, height: number) => {
      setFrameWidth(width);
      setFrameHeight(height);
    };
    const rect = frameEl.getBoundingClientRect();
    apply(rect.width, rect.height);
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (entry) apply(entry.contentRect.width, entry.contentRect.height);
    });
    observer.observe(frameEl);
    return () => observer.disconnect();
  }, [frameEl]);

  // 首帧先量一次宽高，避免字幕字号与位置从 0 跳到目标值。
  useLayoutEffect(() => {
    if (!frameEl) return;
    measureFrame(frameEl);
  }, [frameEl, measureFrame]);

  // 总时长取所有字幕结束时间的最大值：改了中间某条的结束时间，统计也要跟着变。
  const totalDuration = subtitles.reduce((max, s) => Math.max(max, s.end), 0);
  const hasSubtitles = subtitles.length > 0;

  /**
   * 导出文件名主干：优先用视频标题，缺失时退回任务 id。
   *
   * 用 `useMemo` 而不是每次点击现算：标题可能含空格与特殊符号，
   * 清洗一次的代价比每次点击都跑正则小，且保证两次导出文件名一致。
   */
  const exportBaseName = useMemo(() => {
    const title = (exportMeta?.title ?? "").trim();
    return safeFileName(title || taskId, taskId || "subtitles");
  }, [exportMeta?.title, taskId]);

  /**
   * 导出原片原文外挂字幕（供外部翻译软件 / Agent 翻译）。
   *
   * 取的是**当前草稿** `subtitles`——不是上次保存的版本：用户改了一个字还没点
   * 保存就导出，拿到的必须是改过的内容，否则这个按钮没有存在意义。
   * 文件名带源语种后缀（`.ko.srt` / `.ja.srt`），未知语种退回 `.orig.srt`。
   */
  const handleExportSourceSrt = useCallback(() => {
    if (!subtitles.length) return;
    const lang = (exportMeta?.sourceLanguage ?? "").trim();
    const suffix = lang === "ko" || lang === "ja" ? `.${lang}` : ".orig";
    downloadText(
      formatSrt(subtitles, "source"),
      `${exportBaseName}${suffix}.srt`,
      "application/x-subrip;charset=utf-8",
    );
  }, [subtitles, exportBaseName, exportMeta?.sourceLanguage]);

  /** 导出对照 `.txt`：带标题 / 源链接 / 源语种 / 人声分离等复盘信息。 */
  const handleExportTxt = useCallback(() => {
    if (!subtitles.length) return;
    downloadText(
      formatDebugTxt(subtitles, exportMeta),
      `${exportBaseName}.对照.txt`,
      "text/plain;charset=utf-8",
    );
  }, [subtitles, exportMeta, exportBaseName]);

  /**
   * 「翻译后导入」实时解析预览：输入非空即解析。
   *
   * 失败不抛到渲染层，捕获为 `{ ok: false, error }` 供红框展示；
   * 成功则原样带上 format / items / warnings / matchedSourceCount 给面板渲染。
   * `.srt` 时匹配原片原文依赖 `subtitles` 与勾选项，所以这三者都是依赖。
   */
  const importPreview = useMemo((): ImportPreview | null => {
    if (!importText.trim()) return null;
    try {
      return {
        ok: true,
        result: parseSubtitleImport(importText, subtitles, {
          preserveSourceByTime: importPreserveSource,
        }),
      };
    } catch (error) {
      return {
        ok: false,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  }, [importText, subtitles, importPreserveSource]);

  /** 选择导入文件：按 UTF-8 读取并填入共享的 `importText`；读完重置 input 以便重选同一文件。 */
  const handleImportFile = useCallback(
    (event: ChangeEvent<HTMLInputElement>) => {
      const input = event.currentTarget;
      const file = input.files?.[0];
      if (!file) {
        input.value = "";
        return;
      }
      setImportReadError(null);
      void file
        .text()
        .then((text) => {
          setImportText(text);
        })
        .catch((error: unknown) => {
          setImportReadError(
            `读取文件失败：${error instanceof Error ? error.message : String(error)}`,
          );
        })
        .finally(() => {
          input.value = "";
        });
    },
    [],
  );

  /** 确认覆盖：先备份当前字幕到 undoSnapshot，再整表替换；绝不在这里直接触发保存。 */
  const handleConfirmImport = useCallback(() => {
    if (!importPreview || !importPreview.ok) return;
    const next = importPreview.result.items;
    if (!next.length) return;
    setUndoSnapshot(subtitles.map((item) => ({ ...item })));
    onSubtitlesChange(next);
    setSelectedId(null);
    setImportOpen(false);
    setImportBanner(
      `已导入 ${next.length} 条字幕覆盖当前草稿，请核对后点击左下角『保存字幕』生效`,
    );
  }, [importPreview, onSubtitlesChange, subtitles]);

  /** 撤销本次导入：立刻恢复备份快照，并清掉提示条。 */
  const handleUndoImport = useCallback(() => {
    if (!undoSnapshot) return;
    onSubtitlesChange(undoSnapshot.map((item) => ({ ...item })));
    setUndoSnapshot(null);
    setImportBanner(null);
    setSelectedId(null);
  }, [onSubtitlesChange, undoSnapshot]);

  /** 跳转到字幕起点并连续播放（不做单句循环）。 */
  const jumpTo = useCallback((item: SubtitleItem) => {
    // seek 真正落定前保持显示目标字幕，避免刚跳转就闪成上一句。
    jumpHoldRef.current = { id: item.id, until: Date.now() + JUMP_HOLD_MS };
    setPlayingId(item.id);
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = item.start;
    try {
      // 浏览器自动播放策略可能拒绝 play()，失败必须吞掉，避免未处理拒绝。
      void video.play().catch(() => undefined);
    } catch {
      /* 播放失败不影响字幕校对，静默忽略 */
    }
  }, []);

  /** 点击字幕：定位到该条起始时间并播放。 */
  const handleSelect = useCallback(
    (item: SubtitleItem) => {
      setSelectedId(item.id);
      jumpTo(item);
    },
    [jumpTo],
  );

  /** 切到别的字幕的编辑框时同步跳转；已在当前行编辑则不打断播放。 */
  const handleEditorFocus = useCallback(
    (item: SubtitleItem) => {
      if (selectedId === item.id) return;
      setSelectedId(item.id);
      jumpTo(item);
    },
    [selectedId, jumpTo],
  );

  /** 编辑中文译文：按 id 替换单条。 */
  const handleZhChange = (item: SubtitleItem, value: string) => {
    onSubtitlesChange(
      subtitles.map((s) => (s.id === item.id ? { ...s, zh: value } : s)),
    );
  };

  /** 编辑原片原文：按 id 替换单条，允许留空（纯中文片名 / 花字条目）。 */
  const handleKoChange = (item: SubtitleItem, value: string) => {
    onSubtitlesChange(
      subtitles.map((s) => (s.id === item.id ? { ...s, ko: value } : s)),
    );
  };

  /**
   * 统一的时间修改入口：± 按钮、直接输入时间码、「设为此刻」最终都落在这里。
   *
   * 约束全部下沉到 `resolveTimeChange`（与「新增字幕」表单共用），
   * 这里只负责把裁决结果写回草稿。
   *
   * @returns 实际生效的时间值，供输入框回显。
   */
  const handleTimeChange = useCallback(
    (
      item: SubtitleItem,
      field: "start" | "end",
      rawSeconds: number,
      mode: "nudge" | "direct",
    ): number => {
      const duration = videoRef.current?.duration;
      const hasDuration =
        typeof duration === "number" &&
        Number.isFinite(duration) &&
        duration > 0;
      const maxTime = hasDuration ? roundTenth(duration) : null;

      const next = resolveTimeChange(item, field, rawSeconds, mode, maxTime);

      if (next.start !== item.start || next.end !== item.end) {
        onSubtitlesChange(
          subtitles.map((s) =>
            s.id === item.id ? { ...s, start: next.start, end: next.end } : s,
          ),
        );
      }
      return field === "start" ? next.start : next.end;
    },
    [onSubtitlesChange, subtitles],
  );

  /** 「设为此刻」：取当前播放位置写入起止时间；视频未就绪时安全忽略。 */
  const handleSetNow = useCallback(
    (item: SubtitleItem, field: "start" | "end"): number | null => {
      const video = videoRef.current;
      if (!video) return null;
      const current = video.currentTime;
      if (!Number.isFinite(current)) return null;
      return handleTimeChange(item, field, roundTenth(current), "direct");
    },
    [handleTimeChange],
  );

  /** 取当前播放位置（秒）；视频未就绪返回 null。 */
  const getCurrentTime = useCallback((): number | null => {
    const video = videoRef.current;
    if (!video) return null;
    const current = video.currentTime;
    return Number.isFinite(current) ? current : null;
  }, []);

  /** 取视频总时长（秒）；元数据未就绪返回 null。 */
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

  /**
   * 插入新字幕：按时间顺序落位，并重排 id 为 0..n。
   *
   * 只有「新增」会重排——平时微调表格内某行的起止时间不重排，
   * 否则用户正点着 `+0.1s` 时整行会突然跳走。
   */
  const handleInsertSubtitle = useCallback(
    (draft: { start: number; end: number; ko: string; zh: string }) => {
      const ko = draft.ko.trim();
      const zh = draft.zh.trim();
      if (!ko && !zh) return;
      const start = Math.max(0, roundTenth(draft.start));
      const end = Math.max(
        roundTenth(draft.end),
        roundTenth(start + MIN_SUBTITLE_DURATION),
      );
      const entry: SubtitleItem = { id: -1, start, end, ko, zh };
      const merged = [...subtitles, entry].sort(
        (a, b) => a.start - b.start || a.end - b.end,
      );
      const index = merged.indexOf(entry);
      onSubtitlesChange(reindexSubtitles(merged));
      setSelectedId(index);
      setAddingSubtitle(false);
    },
    [onSubtitlesChange, subtitles],
  );

  /** 删除单条字幕并重排 id；删掉的是当前选中行时清空选中态。 */
  const handleDeleteSubtitle = useCallback(
    (item: SubtitleItem) => {
      const next = reindexSubtitles(
        subtitles.filter((s) => s.id !== item.id),
      );
      onSubtitlesChange(next);
      if (selectedId === item.id) setSelectedId(null);
    },
    [onSubtitlesChange, selectedId, subtitles],
  );

  // 样式与字号：与成片 ASS 编译保持同一套参数。
  const style = useMemo(
    () => ({ ...DEFAULT_SUBTITLE_STYLE, ...subtitleStyle }),
    [subtitleStyle],
  );
  const scale = frameWidth > 0 ? frameWidth / canvasWidth : 0;
  const zhFontSize = Math.max(12, Math.round(style.font_size * scale));
  const strokeWidth = Math.max(1, Math.round(zhFontSize * 0.08));
  // 与成片 ASS 一致：margin_v 是逻辑画布底部边距，按容器实际高度等比映射。
  // 即使 margin_v 很小、叠加层贴近原生控制条，也不强行抬回固定 48px。
  const rawBottom =
    frameHeight > 0
      ? Math.round((style.margin_v / canvasHeight) * frameHeight)
      : OVERLAY_BOTTOM;
  const overlayBottom =
    frameHeight > 0
      ? Math.max(0, Math.min(rawBottom, Math.max(0, frameHeight - 24)))
      : OVERLAY_BOTTOM;

  /** 当前命中字幕：画面叠加层与右侧高亮共用同一份数据。 */
  const activeSubtitle = useMemo(() => {
    if (playingId === null) return null;
    return subtitles.find((item) => item.id === playingId) ?? null;
  }, [subtitles, playingId]);

  /** 译文缺失时回退原片原文，与后端 ASS 编译行为一致。 */
  const overlayText = activeSubtitle ? activeSubtitle.zh || activeSubtitle.ko : "";

  /** 描边 + 投影：亮画面压得住，暗画面也不糊（色块模式改用柔和投影）。 */
  const outlineText = {
    WebkitTextStroke: `${strokeWidth}px ${style.outline_color}`,
    textShadow: `0 ${Math.max(1, Math.round(strokeWidth * 0.8))}px ${Math.max(
      2,
      strokeWidth * 2,
    )}px rgba(0,0,0,0.6)`,
  };

  // ---- v3.4 叠加层安全排版 ----------------------------------------------
  //
  // 这里的字号是**逻辑画幅字号等比缩放后**的显示字号。折行必须在逻辑画幅
  // 坐标系里算（与后端 _layout 同口径），再按行切开渲染——否则在缩放之后的
  // 像素上算，断行位置会随后续布局抖动而漂移。
  const overlayBgEnabled = style.bg_enabled !== false;
  const overlayFitted = useMemo(() => {
    if (!overlayText) return null;
    return fitSubtitleText(overlayText, style.font_size, (size) =>
      subtitleSafeWidth(canvasWidth, size, overlayBgEnabled),
    );
  }, [overlayText, style.font_size, overlayBgEnabled, canvasWidth]);

  return (
    <section className="studio-panel p-4">
      <header className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-zinc-100">中文字幕校对</h2>
        <div className="flex items-center gap-3 text-xs text-zinc-400">
          <span>{subtitles.length} 条字幕</span>
          <span>总时长 {formatSeconds(totalDuration)}</span>
          <button
            type="button"
            onClick={handleExportSourceSrt}
            disabled={!hasSubtitles}
            title={
              hasSubtitles
                ? "导出原视频原文外挂字幕（.srt），便于交由外部翻译软件或 Agent 翻译"
                : "还没有字幕可导出"
            }
            className="studio-btn px-2 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            原字幕导出
          </button>
          <button
            type="button"
            onClick={() => {
              setImportOpen((prev) => !prev);
              setImportReadError(null);
            }}
            aria-expanded={importOpen}
            aria-controls="subtitle-import-panel"
            title="导入翻译后的纯中文 .srt 或对照 .txt，覆盖当前字幕草稿"
            className={`studio-btn px-2 py-1 text-xs ${
              importOpen ? "border-brand-400/60 text-brand-100" : ""
            }`}
          >
            <Upload className="h-3.5 w-3.5" aria-hidden="true" />
            翻译后导入
          </button>
          <button
            type="button"
            onClick={handleExportTxt}
            disabled={!hasSubtitles}
            title={
              hasSubtitles
                ? "导出中韩对照文本（.txt），便于复盘与分享"
                : "还没有字幕可导出"
            }
            className="studio-btn px-2 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-40"
          >
            <FileText className="h-3.5 w-3.5" aria-hidden="true" />
            导出对照 .txt
          </button>
          <button
            type="button"
            onClick={() => setAddingSubtitle((prev) => !prev)}
            aria-expanded={addingSubtitle}
            title="手动新增一条字幕（片名 / 花字 / 缺失台词）"
            className="studio-btn px-2 py-1 text-xs"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            新增字幕
          </button>
        </div>
      </header>

      {/* ---- 翻译后导入：覆盖成功后展示的撤销提示条 ---- */}
      {importBanner ? (
        <div
          role="status"
          className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-700/70 bg-amber-950/40 px-3 py-2 text-xs text-amber-200"
        >
          <span className="flex items-start gap-1.5">
            <CircleAlert
              className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-400"
              aria-hidden="true"
            />
            {importBanner}
          </span>
          {undoSnapshot ? (
            <button
              type="button"
              onClick={handleUndoImport}
              className="studio-btn shrink-0 px-2 py-1 text-xs"
            >
              <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
              撤销本次导入
            </button>
          ) : null}
        </div>
      ) : null}

      {/* ---- 翻译后导入：内联导入面板（顶栏下方、双栏主体上方） ---- */}
      {importOpen ? (
        <div
          id="subtitle-import-panel"
          className="mb-3 rounded-lg border border-zinc-700 bg-zinc-900/60 p-3"
        >
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div>
              <p className="text-xs font-medium text-zinc-200">
                翻译后导入（覆盖当前字幕草稿）
              </p>
              <p className="text-[11px] text-zinc-500">
                支持外部翻译软件 / Agent 产出的纯中文 .srt，或本工具导出的对照 .txt；也可直接粘贴文本。
              </p>
            </div>
            <button
              type="button"
              onClick={() => importFileRef.current?.click()}
              className="studio-btn px-2 py-1 text-xs"
            >
              <Upload className="h-3.5 w-3.5" aria-hidden="true" />
              选择文件（.srt / .txt）
            </button>
            <input
              ref={importFileRef}
              type="file"
              accept=".srt,.txt"
              className="hidden"
              onChange={handleImportFile}
            />
          </div>

          <textarea
            value={importText}
            onChange={(event) => {
              setImportText(event.target.value);
              setImportReadError(null);
            }}
            rows={6}
            spellCheck={false}
            placeholder="在此粘贴翻译后的纯中文 .srt，或对照 .txt……"
            aria-label="导入字幕文本"
            className="w-full resize-y rounded-md border border-zinc-700 bg-zinc-950/70 px-2 py-1.5 font-mono text-xs text-zinc-100 outline-none transition focus:border-brand-400"
          />

          <label className="mt-2 flex items-start gap-2 text-xs text-zinc-300">
            <input
              type="checkbox"
              checked={importPreserveSource}
              disabled={
                importPreview === null ||
                !importPreview.ok ||
                importPreview.result.format !== "srt"
              }
              onChange={(event) => setImportPreserveSource(event.target.checked)}
              className="mt-0.5 accent-brand-300 disabled:opacity-40"
            />
            <span className="flex-1">
              按时间轴保留左侧原片原文对照（取消勾选则清空原文，仅保留纯中文）
              <span className="block text-[11px] text-zinc-500">
                仅识别为纯中文 .srt 时生效；时间轴吻合的原条目才会保留原文。
              </span>
            </span>
          </label>

          {/* 实时解析预览：只要输入非空即解析 */}
          {importReadError ? (
            <div
              role="alert"
              className="mt-2 rounded-md border border-rose-800/70 bg-rose-950/50 px-2.5 py-2 text-xs text-rose-300"
            >
              <span className="flex items-start gap-1.5">
                <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                {importReadError}
              </span>
            </div>
          ) : importPreview === null ? null : !importPreview.ok ? (
            <div
              role="alert"
              className="mt-2 rounded-md border border-rose-800/70 bg-rose-950/50 px-2.5 py-2 text-xs text-rose-300"
            >
              <span className="flex items-start gap-1.5">
                <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                {importPreview.error}
              </span>
            </div>
          ) : (
            <div className="mt-2 rounded-md border border-zinc-700 bg-zinc-950/50 px-2.5 py-2 text-xs text-zinc-300">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span className="rounded border border-emerald-800/70 bg-emerald-950/40 px-1.5 py-0.5 text-[11px] text-emerald-300">
                  识别格式：
                  {importPreview.result.format === "srt" ? "纯中文 .srt" : "对照 .txt"}
                </span>
                <span>
                  解析条数：
                  <strong className="text-zinc-100">
                    {importPreview.result.items.length}
                  </strong>{" "}
                  条（将覆盖当前 {subtitles.length} 条）
                </span>
                <span>
                  已自动匹配保留原文对照：
                  <strong className="text-zinc-100">
                    {importPreview.result.matchedSourceCount}
                  </strong>{" "}
                  条
                </span>
              </div>

              {importPreview.result.warnings.length ? (
                <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[11px] text-amber-300/90">
                  {importPreview.result.warnings.slice(0, 6).map((warning, index) => (
                    <li key={`${index}-${warning}`}>{warning}</li>
                  ))}
                  {importPreview.result.warnings.length > 6 ? (
                    <li>另有 {importPreview.result.warnings.length - 6} 条提示未展示</li>
                  ) : null}
                </ul>
              ) : null}

              {/* 前 3 条紧凑预览：时间 + 中文 + 原文 */}
              <div className="mt-2 space-y-1 border-t border-zinc-800 pt-1.5">
                {importPreview.result.items.slice(0, 3).map((item) => (
                  <div key={item.id} className="flex gap-2 text-[11px] leading-4">
                    <span className="shrink-0 font-mono text-zinc-500">
                      {formatSeconds(item.start)}–{formatSeconds(item.end)}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-zinc-100">
                      {item.zh || <span className="text-zinc-600">（无中文）</span>}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-zinc-500">
                      {item.ko || "—"}
                    </span>
                  </div>
                ))}
                {importPreview.result.items.length > 3 ? (
                  <p className="text-[11px] text-zinc-500">
                    ……仅展示前 3 条，共 {importPreview.result.items.length} 条
                  </p>
                ) : null}
              </div>
            </div>
          )}

          <div className="mt-2 flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={() => {
                setImportOpen(false);
                setImportReadError(null);
              }}
              className="studio-btn px-2 py-1 text-xs"
            >
              取消
            </button>
            <button
              type="button"
              disabled={
                !importPreview ||
                !importPreview.ok ||
                importPreview.result.items.length === 0
              }
              onClick={handleConfirmImport}
              className="studio-btn-primary px-2.5 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-40"
            >
              确认覆盖当前字幕
            </button>
          </div>
        </div>
      ) : null}

      <div className="grid gap-4 lg:grid-cols-[minmax(0,0.78fr)_minmax(0,1.22fr)] xl:grid-cols-[minmax(0,0.82fr)_minmax(0,1.18fr)]">
        {/* ---- 左：代理预览流 + 实时挂载字幕 ---- */}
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
                落地后即可在此听音校对。
              </p>
            </div>
          ) : (
            <div
              ref={setFrameEl}
              className="relative overflow-hidden rounded-lg bg-black"
            >
              <video
                ref={videoRef}
                controls
                preload="metadata"
                className="w-full"
                src={api.proxyStreamUrl(taskId)}
                onError={() => setVideoFailed(true)}
                onLoadedMetadata={(event) => {
                  // 竖屏视频 metadata 到达后容器高度才会稳定，立即补测一次。
                  const container = event.currentTarget.parentElement;
                  if (container) measureFrame(container);
                }}
                onPlay={() => setIsPlaying(true)}
                onPause={() => setIsPlaying(false)}
                onEnded={() => setIsPlaying(false)}
                onTimeUpdate={(event) =>
                  syncTime(event.currentTarget.currentTime)
                }
                onSeeked={(event) =>
                  syncTime(event.currentTarget.currentTime)
                }
              />
              {overlayOn && activeSubtitle && overlayFitted ? (
                <div
                  className="pointer-events-none absolute inset-x-0 z-10 flex flex-col items-center select-none"
                  style={{
                    bottom: overlayBottom,
                    // 左右安全边距与成片一致：画幅的 5%。
                    paddingLeft: Math.max(6, Math.round(frameWidth * 0.05)),
                    paddingRight: Math.max(6, Math.round(frameWidth * 0.05)),
                  }}
                >
                  <div
                    className={`max-w-full text-center ${
                      overlayBgEnabled
                        ? ""
                        : "rounded-md bg-black/45 px-2 py-1"
                    }`}
                    style={
                      overlayBgEnabled
                        ? {
                            backgroundColor: hexToRgba(
                              style.bg_color,
                              style.bg_opacity,
                            ),
                            padding: `${Math.max(
                              2,
                              Math.round(
                                (overlayFitted.fontSize / canvasWidth) *
                                  frameWidth *
                                  0.16,
                              ),
                            )}px ${Math.max(
                              4,
                              Math.round(
                                (overlayFitted.fontSize / canvasWidth) *
                                  frameWidth *
                                  0.28,
                              ),
                            )}px`,
                            borderRadius: Math.max(
                              3,
                              Math.round(
                                (overlayFitted.fontSize / canvasWidth) *
                                  frameWidth *
                                  0.14,
                              ),
                            ),
                          }
                        : undefined
                    }
                  >
                    <p
                      className={`m-0 max-w-full whitespace-pre-wrap break-words leading-tight [overflow-wrap:anywhere] ${
                        style.bold ? "font-bold" : "font-normal"
                      }`}
                      style={{
                        fontSize:
                          Math.max(
                            12,
                            Math.round(overlayFitted.fontSize * scale),
                          ) || zhFontSize,
                        color: style.primary_color,
                        ...(overlayBgEnabled
                          ? { textShadow: "0 2px 6px rgba(0,0,0,0.45)" }
                          : outlineText),
                      }}
                    >
                      {overlayFitted.lines.join("\n")}
                    </p>
                  </div>
                </div>
              ) : null}
            </div>
          )}
          <div className="mt-2 flex items-center justify-between gap-2">
            <p className="text-xs text-zinc-500">点击字幕可跳转听音</p>
            <div className="flex items-center gap-1.5">
              <span className="text-xs text-zinc-400">画面字幕显示</span>
              <button
                type="button"
                role="switch"
                aria-checked={overlayOn}
                aria-label="画面字幕显示"
                onClick={() => setOverlayOn((prev) => !prev)}
                className={`relative h-5 w-9 shrink-0 rounded-full transition ${
                  overlayOn ? "bg-brand-300" : "bg-zinc-700"
                }`}
              >
                <span
                  className={`absolute top-0.5 h-4 w-4 rounded-full bg-white shadow transition-all ${
                    overlayOn ? "left-[18px]" : "left-0.5"
                  }`}
                />
              </button>
            </div>
          </div>
        </div>

        {/* ---- 右：字幕对照表 ---- */}
        <div className="min-w-0">
          {addingSubtitle ? (
            <NewSubtitleForm
              getCurrentTime={getCurrentTime}
              getDuration={getDuration}
              onCancel={() => setAddingSubtitle(false)}
              onSubmit={handleInsertSubtitle}
            />
          ) : null}
          <div className="overflow-x-auto rounded-lg border border-zinc-800">
            <div className="min-w-[500px]">
              {/* 纵向滚动区：表头 sticky 依赖其为滚动容器的直接子元素 */}
              <div className="max-h-[420px] overflow-y-auto">
                <div
                  className={`${GRID_COLUMNS} sticky top-0 z-10 gap-2 border-b border-zinc-800 bg-zinc-900/90 px-3 py-2 text-xs font-medium text-zinc-400`}
                >
                  <span>序号</span>
                  <span>时间</span>
                  <span>原文（对照/可编辑）</span>
                  <span>中文译文（可编辑）</span>
                </div>

                {!hasSubtitles ? (
                  <p className="px-3 py-10 text-center text-sm text-zinc-500">
                    暂无字幕，等待转写完成
                  </p>
                ) : (
                  subtitles.map((item) => {
                    const active = selectedId === item.id;
                    const playing = playingId === item.id;
                    return (
                      <div
                        key={item.id}
                        onClick={() => handleSelect(item)}
                        aria-current={playing ? "true" : undefined}
                        className={`${GRID_COLUMNS} cursor-pointer items-start gap-2 border-b border-zinc-800/60 border-l-2 px-3 py-2 text-sm transition ${
                          active
                            ? "border-l-brand-300 bg-brand-300/10"
                            : playing
                              ? "border-l-sky-400/70 bg-sky-400/5"
                              : "border-l-transparent hover:bg-zinc-900/50"
                        }`}
                      >
                        <span className="flex flex-col items-center gap-1">
                          <span className="font-mono text-xs text-zinc-500">
                            {item.id}
                          </span>
                          <button
                            type="button"
                            title="删除此条字幕"
                            aria-label={`删除第 ${item.id} 条字幕`}
                            onClick={(event) => {
                              event.stopPropagation();
                              handleDeleteSubtitle(item);
                            }}
                            className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-zinc-600 transition hover:bg-rose-500/10 hover:text-rose-400"
                          >
                            <Trash2 className="h-3 w-3" aria-hidden="true" />
                          </button>
                        </span>
                        <span className="flex flex-col gap-1">
                          <TimeAdjustRow
                            label="起"
                            value={item.start}
                            onApply={(seconds, mode) =>
                              handleTimeChange(item, "start", seconds, mode)
                            }
                            onSetNow={() => handleSetNow(item, "start")}
                          />
                          <TimeAdjustRow
                            label="止"
                            value={item.end}
                            onApply={(seconds, mode) =>
                              handleTimeChange(item, "end", seconds, mode)
                            }
                            onSetNow={() => handleSetNow(item, "end")}
                          />
                          {playing ? (
                            <span className="flex flex-col items-start gap-0.5">
                              <span className="w-fit rounded bg-sky-500/20 px-1.5 py-0.5 text-[10px] font-medium leading-none text-sky-200">
                                播放中
                              </span>
                              <span className="text-[10px] leading-none text-zinc-500">
                                时长 {formatSeconds(item.end - item.start)}
                              </span>
                            </span>
                          ) : null}
                        </span>
                        <textarea
                          value={item.ko}
                          rows={2}
                          spellCheck={false}
                          onClick={(event) => event.stopPropagation()}
                          onFocus={() => handleEditorFocus(item)}
                          onChange={(event) =>
                            handleKoChange(item, event.target.value)
                          }
                          placeholder="（纯中文可留空）"
                          className="w-full resize-y rounded-md border border-zinc-700 bg-zinc-950/70 px-2 py-1 text-sm text-zinc-100 outline-none transition placeholder:text-zinc-600 focus:border-brand-400"
                        />
                        <textarea
                          value={item.zh}
                          rows={2}
                          spellCheck={false}
                          onClick={(event) => event.stopPropagation()}
                          onFocus={() => handleEditorFocus(item)}
                          onChange={(event) =>
                            handleZhChange(item, event.target.value)
                          }
                          className="w-full resize-y rounded-md border border-zinc-700 bg-zinc-950/70 px-2 py-1 text-sm text-zinc-100 outline-none transition focus:border-brand-400"
                        />
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* ---- 操作区 ---- */}
      <div className="mt-4 flex flex-col gap-4 border-t border-zinc-800 pt-4 lg:flex-row lg:items-start lg:justify-between">
        <div className="flex flex-col items-start gap-2">
          <button
            type="button"
            className="studio-btn-primary"
            disabled={saving || !hasSubtitles}
            onClick={onSave}
          >
            {saving ? (
              <LoaderCircle
                className="h-4 w-4 animate-spin"
                aria-hidden="true"
              />
            ) : (
              <Save className="h-4 w-4" aria-hidden="true" />
            )}
            保存字幕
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
          <p className="text-xs text-zinc-500">
            确认前请先校对时间轴与中文译文，渲染将按当前配方输出 1080p 成片。
          </p>
          <button
            type="button"
            className="studio-btn-primary"
            disabled={rendering || !hasSubtitles}
            onClick={onRender}
          >
            {rendering ? (
              <LoaderCircle
                className="h-4 w-4 animate-spin"
                aria-hidden="true"
              />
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
