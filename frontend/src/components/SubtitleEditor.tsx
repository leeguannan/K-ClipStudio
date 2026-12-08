/**
 * 双语字幕校对台：左侧代理预览流，右侧「韩文原文 / 中文译文」对照表。
 *
 * 后端现状（预留接入）：
 * - `GET /api/tasks/{id}/media/proxy` 尚未落地；
 * - `PUT /api/tasks/{id}/subtitles`、`POST /api/tasks/{id}/render` 尚未落地。
 *
 * 降级策略：
 * - 视频直接交给浏览器请求（`<video src>`），不主动 fetch 探测；
 *   加载失败由 `onError` 捕获，播放器位置替换为明确的降级提示卡；
 * - 保存 / 渲染只调用父组件回调，本组件自身不发起任何请求。
 */

import { useEffect, useRef, useState } from "react";
import { CircleAlert, Film, LoaderCircle, Save } from "lucide-react";

import { api } from "../api/client";
import { formatSeconds } from "../lib/format";
import type { SubtitleItem } from "../types/api";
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
}

/** 字幕表列宽：序号 / 时间 / 韩文 / 中文。 */
const GRID_COLUMNS =
  "grid-cols-[44px_148px_minmax(0,1fr)_minmax(0,1.15fr)]";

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
}: SubtitleEditorProps) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  /** 代理预览流不可用时的降级标记。 */
  const [videoFailed, setVideoFailed] = useState(false);
  /** 当前选中的字幕行 id。 */
  const [selectedId, setSelectedId] = useState<number | null>(null);

  // 切换任务时重置播放器降级态与选中行。
  useEffect(() => {
    setVideoFailed(false);
    setSelectedId(null);
  }, [taskId]);

  // 总时长取最后一条字幕的结束时间。
  const totalDuration = subtitles.length > 0 ? subtitles[subtitles.length - 1].end : 0;
  const hasSubtitles = subtitles.length > 0;

  /** 点击字幕：定位到该条起始时间并尝试播放。 */
  const handleSelect = (item: SubtitleItem) => {
    setSelectedId(item.id);
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = item.start;
    try {
      // 浏览器自动播放策略可能拒绝 play()，失败必须吞掉，避免未处理拒绝。
      void video.play().catch(() => undefined);
    } catch {
      /* 播放失败不影响字幕校对，静默忽略 */
    }
  };

  /** 编辑中文译文：按 id 替换单条。 */
  const handleZhChange = (item: SubtitleItem, value: string) => {
    onSubtitlesChange(
      subtitles.map((s) => (s.id === item.id ? { ...s, zh: value } : s)),
    );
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
                落地后即可在此听音校对。
              </p>
            </div>
          ) : (
            <video
              ref={videoRef}
              controls
              preload="metadata"
              className="w-full rounded-lg bg-black"
              src={api.proxyStreamUrl(taskId)}
              onError={() => setVideoFailed(true)}
            />
          )}
          <p className="mt-2 text-xs text-zinc-500">点击字幕可跳转听音</p>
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
                    return (
                      <div
                        key={item.id}
                        onClick={() => handleSelect(item)}
                        className={`${GRID_COLUMNS} cursor-pointer items-start gap-2 border-b border-zinc-800/60 border-l-2 px-3 py-2 text-sm transition ${
                          active
                            ? "border-l-brand-300 bg-brand-300/10"
                            : "border-l-transparent hover:bg-zinc-900/50"
                        }`}
                      >
                        <span className="font-mono text-xs text-zinc-500">
                          {item.id}
                        </span>
                        <span className="font-mono text-xs text-zinc-400">
                          {formatSeconds(item.start)} ~ {formatSeconds(item.end)}
                        </span>
                        <p className="whitespace-pre-wrap break-words text-zinc-200">
                          {item.ko}
                        </p>
                        <textarea
                          value={item.zh}
                          rows={2}
                          spellCheck={false}
                          onClick={(event) => event.stopPropagation()}
                          onFocus={() => setSelectedId(item.id)}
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
