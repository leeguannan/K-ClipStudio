/**
 * 双语字幕校对台：左侧代理预览流（挂载实时字幕），右侧「韩文原文 / 中文译文」对照表。
 *
 * 所改即所见：
 * - 画面字幕直接渲染当前 subtitles（即用户正在编辑的草稿），右侧改一个字，画面同步更新；
 * - 样式取自二创配方的 subtitle_style（字号 / 主色 / 描边色 / 底部边距），与最终 ASS 烧录一致；
 * - 点击字幕行、或切到别的字幕的编辑框，视频跳到该条起始处连续播放（不做单句循环）；
 * - 正在播放的那一条在右侧用柔和边框 + 「播放中」标签标出。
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
} from "react";
import { CircleAlert, Film, LoaderCircle, Save } from "lucide-react";

import { api } from "../api/client";
import { formatSeconds } from "../lib/format";
import { DEFAULT_SUBTITLE_STYLE } from "../lib/recipe";
import type { SubtitleItem, SubtitleStyleConfig } from "../types/api";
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
}

/**
 * 字幕表列宽：序号 / 时间 / 韩文 / 中文。
 *
 * 必须自带 `grid`：`grid-cols-*` 只写 `grid-template-columns`，不写 `display: grid`
 * 的话整块仍是普通流式布局，四个单元格会挤成一行，序号与时间粘成「000:08.7」。
 */
const GRID_COLUMNS =
  "grid grid-cols-[44px_148px_minmax(0,1fr)_minmax(0,1.15fr)]";

/** 逻辑画布基准宽度（竖屏 1080）：字幕字号按视频显示宽度等比缩放，与成片比例一致。 */
const LOGICAL_CANVAS_WIDTH = 1080;
/** 韩文字号相对中文主字号的缩放比，与后端 ASS 编译一致（ko_font_scale）。 */
const KO_FONT_SCALE = 0.72;
/**
 * 叠加层距视频底部的距离：必须让开原生控制条。
 *
 * 取舍说明：margin_v 描述的是「竖屏成片画布（1920 高）内字幕距底部的距离」，
 * 而预览区是横屏代理流本身，没有对应的竖屏画布，无从一一映射；
 * 若强行按宽度折算，字幕会被顶到画面中上部，反而与成片观感不符。
 * 因此预览固定贴底，margin_v 的真实效果以成片为准。
 */
const OVERLAY_BOTTOM = 48;
/** seek 落点与字幕起点可能有毫秒级偏差，跳转后短暂保底显示该条。 */
const JUMP_HOLD_MS = 1200;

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
}: SubtitleEditorProps) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  /** 播放器容器元素：测量显示宽度，字幕字号按此等比缩放。 */
  const [frameEl, setFrameEl] = useState<HTMLDivElement | null>(null);
  const [frameWidth, setFrameWidth] = useState(0);
  /** 代理预览流不可用时的降级标记。 */
  const [videoFailed, setVideoFailed] = useState(false);
  /** 当前选中的字幕行 id。 */
  const [selectedId, setSelectedId] = useState<number | null>(null);
  /** 当前播放命中的字幕行 id。 */
  const [playingId, setPlayingId] = useState<number | null>(null);
  /** 画面字幕显示开关，默认开启（便于与原片自带韩字对照）。 */
  const [overlayOn, setOverlayOn] = useState(true);
  /** 是否正在播放：只决定要不要跑 requestAnimationFrame 轮询。 */
  const [isPlaying, setIsPlaying] = useState(false);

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
  }, [taskId]);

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

  // 容器宽度变化时重算字幕字号（预览区随窗口伸缩）。
  useEffect(() => {
    if (!frameEl) return;
    const apply = (width: number) => setFrameWidth(width);
    apply(frameEl.getBoundingClientRect().width);
    const observer = new ResizeObserver((entries) => {
      const rect = entries[0];
      if (rect) apply(rect.contentRect.width);
    });
    observer.observe(frameEl);
    return () => observer.disconnect();
  }, [frameEl]);

  // 首帧先量一次宽度，避免字幕字号从 0 跳到目标值。
  useLayoutEffect(() => {
    if (!frameEl) return;
    setFrameWidth(frameEl.getBoundingClientRect().width);
  }, [frameEl]);

  // 总时长取最后一条字幕的结束时间。
  const totalDuration = subtitles.length > 0 ? subtitles[subtitles.length - 1].end : 0;
  const hasSubtitles = subtitles.length > 0;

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
  const handleZhFocus = useCallback(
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

  // 样式与字号：与成片 ASS 编译保持同一套参数。
  const style = useMemo(
    () => ({ ...DEFAULT_SUBTITLE_STYLE, ...subtitleStyle }),
    [subtitleStyle],
  );
  const scale = frameWidth > 0 ? frameWidth / LOGICAL_CANVAS_WIDTH : 0;
  const zhFontSize = Math.max(12, Math.round(style.font_size * scale));
  const koFontSize = Math.max(
    10,
    Math.round(style.font_size * KO_FONT_SCALE * scale),
  );
  const strokeWidth = Math.max(1, Math.round(zhFontSize * 0.08));
  const overlayBottom = OVERLAY_BOTTOM;

  /** 当前命中字幕：画面叠加层与右侧高亮共用同一份数据。 */
  const activeSubtitle = useMemo(() => {
    if (playingId === null) return null;
    return subtitles.find((item) => item.id === playingId) ?? null;
  }, [subtitles, playingId]);

  /** 译文缺失时回退韩文原文，与后端 ASS 编译行为一致。 */
  const overlayText = activeSubtitle ? activeSubtitle.zh || activeSubtitle.ko : "";
  const showKo =
    Boolean(activeSubtitle?.zh) &&
    style.mode === "bilingual_zh_ko" &&
    Boolean(activeSubtitle?.ko);

  /** 描边 + 投影：亮画面压得住，暗画面也不糊。 */
  const outlineText = {
    WebkitTextStroke: `${strokeWidth}px ${style.outline_color}`,
    textShadow: `0 ${Math.max(1, Math.round(strokeWidth * 0.8))}px ${Math.max(
      2,
      strokeWidth * 2,
    )}px rgba(0,0,0,0.6)`,
  };

  return (
    <section className="studio-panel p-4">
      <header className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-zinc-100">双语字幕校对</h2>
        <div className="flex items-center gap-3 text-xs text-zinc-400">
          <span>{subtitles.length} 条字幕</span>
          <span>总时长 {formatSeconds(totalDuration)}</span>
        </div>
      </header>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.05fr)]">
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
              {overlayOn && activeSubtitle ? (
                <div
                  className="pointer-events-none absolute inset-x-0 z-10 flex flex-col items-center px-3 select-none"
                  style={{ bottom: overlayBottom }}
                >
                  <div className="rounded-md bg-black/45 px-2 py-1 text-center">
                    <p
                      className="m-0 font-bold leading-tight"
                      style={{
                        fontSize: zhFontSize,
                        color: style.primary_color,
                        ...outlineText,
                      }}
                    >
                      {overlayText}
                    </p>
                    {showKo ? (
                      <p
                        className="m-0 mt-0.5 font-semibold leading-tight"
                        style={{
                          fontSize: koFontSize,
                          color: style.primary_color,
                          ...outlineText,
                        }}
                      >
                        {activeSubtitle?.ko}
                      </p>
                    ) : null}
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
          <div className="overflow-x-auto rounded-lg border border-zinc-800">
            <div className="min-w-[620px]">
              {/* 纵向滚动区：表头 sticky 依赖其为滚动容器的直接子元素 */}
              <div className="max-h-[420px] overflow-y-auto">
                <div
                  className={`${GRID_COLUMNS} sticky top-0 z-10 gap-2 border-b border-zinc-800 bg-zinc-900/90 px-3 py-2 text-xs font-medium text-zinc-400`}
                >
                  <span>序号</span>
                  <span>时间</span>
                  <span>韩文原文</span>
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
                        <span className="font-mono text-xs text-zinc-500">
                          {item.id}
                        </span>
                        <span className="flex flex-col gap-1">
                          <span className="font-mono text-xs text-zinc-400">
                            {formatSeconds(item.start)} ~ {formatSeconds(item.end)}
                          </span>
                          {playing ? (
                            <span className="w-fit rounded bg-sky-500/20 px-1.5 py-0.5 text-[10px] font-medium leading-none text-sky-200">
                              播放中
                            </span>
                          ) : null}
                        </span>
                        <p className="whitespace-pre-wrap break-words text-zinc-200">
                          {item.ko}
                        </p>
                        <textarea
                          value={item.zh}
                          rows={2}
                          spellCheck={false}
                          onClick={(event) => event.stopPropagation()}
                          onFocus={() => handleZhFocus(item)}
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
            确认前请先校对中文译文，渲染将按当前配方输出 1080p 成片。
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
