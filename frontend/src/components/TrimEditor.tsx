/**
 * 片头片尾剪裁（人工关卡 AWAITING_TRIM）。
 *
 * 定位：下载完成 → 人工标记要保留的连续区间 `[start, end]` → 裁掉片头/片尾广告
 * → 进入听译。全自动流水线（auto_pipeline=true）会跳过本节点。
 *
 * 交互铁律：
 * - 纯原生双 `<input type="range">` 叠加实现，**不引第三方时间轴库**；
 * - 只保留**一段连续区间**，不做多段拼接、不做多轨时间线；
 * - 非 AWAITING_TRIM 态一律降级为温和只读提示，绝不让用户误以为可提交。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CircleAlert, Play, Scissors } from "lucide-react";

import { api } from "../api/client";
import { formatSeconds } from "../lib/format";
import type { TaskResponse } from "../types/api";
import type { ActionState } from "../types/ui";
import { actionFeedbackClass } from "../types/ui";

export interface TrimEditorProps {
  task: TaskResponse;
  /** 提交剪裁范围；body.skip=true 表示保留全片直接继续。 */
  onSubmit: (body: { skip?: boolean; start?: number | null; end?: number | null }) => void;
  /** 是否正在提交（请求在途）。 */
  pending: boolean;
  /** 上一次提交的结果反馈。 */
  state: ActionState;
}

/** 保留区间最短时长（与后端 _TRIM_MIN_KEEP_SECONDS 对齐）。 */
const MIN_KEEP_SECONDS = 1.0;
/** 微调步长（秒）。 */
const NUDGE_STEP = 0.5;
/** 「试看结尾」回看时长（秒）。 */
const TAIL_PREVIEW_SECONDS = 5;

/** 从 media_info 里读时长（后端 media_info 结构不变，字段为 duration）。 */
function readDuration(task: TaskResponse): number {
  const raw = task.media_info?.duration;
  const value = typeof raw === "number" ? raw : Number(raw);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

export function TrimEditor({ task, onSubmit, pending, state }: TrimEditorProps) {
  const duration = useMemo(() => readDuration(task), [task]);
  const editable = task.status === "AWAITING_TRIM";

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [start, setStart] = useState(0);
  const [end, setEnd] = useState(0);
  const [currentTime, setCurrentTime] = useState(0);
  const [videoFailed, setVideoFailed] = useState(false);
  /** 用户是否已手动调整过区间（未调整时保持全片语义）。 */
  const [touched, setTouched] = useState(false);

  // 任务或时长变化时重置为全片保留。
  useEffect(() => {
    setStart(0);
    setEnd(duration);
    setTouched(false);
    setCurrentTime(0);
  }, [task.id, duration]);

  const clamp = useCallback(
    (value: number) => Math.min(Math.max(value, 0), Math.max(duration, 0)),
    [duration],
  );

  /** 设定起点：不得越过终点（至少留 MIN_KEEP_SECONDS）。 */
  const applyStart = useCallback(
    (value: number) => {
      const next = clamp(value);
      setStart(next);
      setTouched(true);
      setEnd((prev) => {
        const minEnd = next + MIN_KEEP_SECONDS;
        return prev < minEnd ? Math.min(minEnd, clamp(duration)) : prev;
      });
    },
    [clamp, duration],
  );

  /** 设定终点：不得早于起点（至少留 MIN_KEEP_SECONDS）。 */
  const applyEnd = useCallback(
    (value: number) => {
      const next = clamp(value);
      setEnd(next);
      setTouched(true);
      setStart((prev) => {
        const maxStart = next - MIN_KEEP_SECONDS;
        return prev > maxStart ? Math.max(0, maxStart) : prev;
      });
    },
    [clamp, duration],
  );

  const keepSeconds = Math.max(0, end - start);
  const tooShort = keepSeconds < MIN_KEEP_SECONDS;
  const hasTrim = touched && (start > 0.2 || end < duration - 0.2);

  /** 跳到指定时间并播放。 */
  const seekTo = useCallback((seconds: number, play = true) => {
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = Math.min(Math.max(seconds, 0), duration || seconds);
    if (play) void video.play().catch(() => undefined);
  }, [duration]);

  /** 试看结尾：跳到 max(start, end - 5)，播到 end 时自动暂停。 */
  const previewTail = useCallback(() => {
    const video = videoRef.current;
    const from = Math.max(start, end - TAIL_PREVIEW_SECONDS);
    seekTo(from, true);
    if (!video) return;
    const stop = () => {
      if (video.currentTime >= end) {
        video.pause();
        video.removeEventListener("timeupdate", stop);
      }
    };
    video.addEventListener("timeupdate", stop);
  }, [start, end, seekTo]);

  const handleSubmitTrim = useCallback(() => {
    if (tooShort) return;
    if (!hasTrim) {
      onSubmit({ skip: true });
      return;
    }
    onSubmit({ skip: false, start: Number(start.toFixed(3)), end: Number(end.toFixed(3)) });
  }, [hasTrim, onSubmit, start, end, tooShort]);

  const handleSkip = useCallback(() => {
    onSubmit({ skip: true });
  }, [onSubmit]);

  // ---- 非可编辑态：温和只读提示 ----------------------------------------

  if (!editable) {
    return (
      <div className="space-y-4">
        <div className="studio-panel p-5">
          <div className="flex items-start gap-2.5">
            <Scissors className="mt-0.5 h-4 w-4 shrink-0 text-zinc-500" aria-hidden="true" />
            <div>
              <h4 className="text-sm font-semibold text-zinc-200">剪裁已结束或尚未到达</h4>
              <p className="mt-1 text-xs leading-relaxed text-zinc-500">
                当前任务已完成剪裁或正在运行中，仅在下载完成后的「待剪裁去广告」阶段可调整范围。
              </p>
            </div>
          </div>
        </div>
        {state.status !== "idle" ? (
          <p
            className={`rounded-lg border px-3 py-2 text-xs ${actionFeedbackClass(state)}`}
            role="status"
          >
            {state.message}
          </p>
        ) : null}
      </div>
    );
  }

  // ---- 可编辑态：播放器 + 双端时间轴 ------------------------------------

  const keepLeftPct = duration > 0 ? (start / duration) * 100 : 0;
  const keepRightPct = duration > 0 ? (end / duration) * 100 : 100;
  const playheadPct = duration > 0 ? Math.min((currentTime / duration) * 100, 100) : 0;

  return (
    <div className="space-y-4">
      <div className="studio-panel p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h4 className="text-sm font-semibold text-zinc-100">片头片尾剪裁去广告</h4>
            <p className="mt-0.5 text-xs text-zinc-500">
              拖动两端滑块标记要保留的连续区间，片头与片尾将被裁掉后再进入听译。
            </p>
          </div>
          <span className="rounded-md border border-amber-800/70 bg-amber-950/50 px-2 py-1 text-[11px] font-medium text-amber-300">
            等待剪裁确认
          </span>
        </div>

        <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
          {/* 播放器 */}
          <div>
            {videoFailed ? (
              <div className="flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-zinc-800 bg-zinc-900/40 px-4 py-10 text-center">
                <CircleAlert className="h-5 w-5 text-zinc-500" aria-hidden="true" />
                <p className="text-sm font-medium text-zinc-200">代理视频暂不可用</p>
                <p className="text-xs text-zinc-500">
                  预览依赖后端{" "}
                  <span className="font-mono">/api/tasks/{task.id}/media/proxy</span>
                  ，请确认下载阶段已完成。
                </p>
              </div>
            ) : (
              <video
                ref={videoRef}
                controls
                preload="metadata"
                className="w-full rounded-lg bg-black"
                src={api.proxyStreamUrl(task.id)}
                onError={() => setVideoFailed(true)}
                onTimeUpdate={(event) => setCurrentTime(event.currentTarget.currentTime)}
              />
            )}
            <p className="mt-2 font-mono text-[11px] text-zinc-500">
              播放头 {formatSeconds(currentTime)} / {formatSeconds(duration)}
            </p>
          </div>

          {/* 时间轴与区间操作 */}
          <div className="space-y-3">
            {/* 双端滑块 + 保留区间高亮 */}
            <div>
              <div className="relative h-9">
                {/* 轨道底 */}
                <div className="absolute inset-x-0 top-4 h-1.5 rounded-full bg-zinc-800" />
                {/* 保留区间高亮 */}
                <div
                  className="absolute top-4 h-1.5 rounded-full bg-brand-300/80"
                  style={{ left: `${keepLeftPct}%`, width: `${Math.max(keepRightPct - keepLeftPct, 0)}%` }}
                />
                {/* 两侧被裁掉的遮罩 */}
                <div
                  className="absolute top-0 h-7 rounded-l bg-zinc-950/80"
                  style={{ left: 0, width: `${keepLeftPct}%` }}
                  aria-hidden="true"
                />
                <div
                  className="absolute top-0 h-7 rounded-r bg-zinc-950/80"
                  style={{ left: `${keepRightPct}%`, right: 0 }}
                  aria-hidden="true"
                />
                {/* 播放头细线 */}
                <div
                  className="pointer-events-none absolute top-0 h-9 w-px bg-rose-400"
                  style={{ left: `${playheadPct}%` }}
                  aria-hidden="true"
                />
                {/* 终点滑块（底层）：thumb 为玫瑰色，指到终点 */}
                <input
                  type="range"
                  min={0}
                  max={Math.max(duration, 0)}
                  step={0.1}
                  value={end}
                  onChange={(event) => applyEnd(Number(event.target.value))}
                  aria-label="保留终点（秒）"
                  className="pointer-events-none absolute inset-x-0 top-0 z-10 h-9 w-full appearance-none bg-transparent
                    [&::-webkit-slider-thumb]:pointer-events-auto [&::-webkit-slider-thumb]:h-4
                    [&::-webkit-slider-thumb]:w-4 [&::-webkit-slider-thumb]:appearance-none
                    [&::-webkit-slider-thumb]:rounded-full
                    [&::-webkit-slider-thumb]:border-2 [&::-webkit-slider-thumb]:border-rose-400
                    [&::-webkit-slider-thumb]:bg-zinc-950
                    [&::-webkit-slider-thumb]:shadow [&::-moz-range-thumb]:pointer-events-auto
                    [&::-moz-range-thumb]:h-4 [&::-moz-range-thumb]:w-4
                    [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-2
                    [&::-moz-range-thumb]:border-rose-400 [&::-moz-range-thumb]:bg-zinc-950"
                />
                {/* 起点滑块（上层）：thumb 为品牌黄，指到起点 */}
                <input
                  type="range"
                  min={0}
                  max={Math.max(duration, 0)}
                  step={0.1}
                  value={start}
                  onChange={(event) => applyStart(Number(event.target.value))}
                  aria-label="保留起点（秒）"
                  className="pointer-events-none absolute inset-x-0 top-0 z-20 h-9 w-full appearance-none bg-transparent
                    [&::-webkit-slider-thumb]:pointer-events-auto [&::-webkit-slider-thumb]:h-4
                    [&::-webkit-slider-thumb]:w-4 [&::-webkit-slider-thumb]:appearance-none
                    [&::-webkit-slider-thumb]:rounded-full
                    [&::-webkit-slider-thumb]:border-2 [&::-webkit-slider-thumb]:border-brand-300
                    [&::-webkit-slider-thumb]:bg-zinc-950
                    [&::-webkit-slider-thumb]:shadow [&::-moz-range-thumb]:pointer-events-auto
                    [&::-moz-range-thumb]:h-4 [&::-moz-range-thumb]:w-4
                    [&::-moz-range-thumb]:rounded-full [&::-moz-range-thumb]:border-2
                    [&::-moz-range-thumb]:border-brand-300 [&::-moz-range-thumb]:bg-zinc-950"
                />
              </div>

              <div className="flex items-center justify-between font-mono text-[11px] text-zinc-500">
                <span className="text-brand-300/80">
                  起点 {formatSeconds(start)}
                  <span className="ml-1 text-zinc-600">（黄点，可拖）</span>
                </span>
                <span className="text-rose-300/80">
                  终点 {formatSeconds(end)}
                  <span className="ml-1 text-zinc-600">（红点，可拖）</span>
                </span>
              </div>
            </div>

            {/* 起点操作 */}
            <div className="rounded-lg border border-zinc-800 bg-zinc-900/50 p-2.5">
              <p className="mb-2 text-[11px] font-medium uppercase tracking-[0.12em] text-zinc-500">
                保留起点
              </p>
              <div className="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  onClick={() => applyStart(currentTime)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  设为保留起点（当前位置）
                </button>
                <button
                  type="button"
                  onClick={() => applyStart(start - NUDGE_STEP)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  -0.5s
                </button>
                <button
                  type="button"
                  onClick={() => applyStart(start + NUDGE_STEP)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  +0.5s
                </button>
                <button
                  type="button"
                  onClick={() => seekTo(start)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  <Play className="h-3 w-3" />
                  试看起点
                </button>
              </div>
            </div>

            {/* 终点操作 */}
            <div className="rounded-lg border border-zinc-800 bg-zinc-900/50 p-2.5">
              <p className="mb-2 text-[11px] font-medium uppercase tracking-[0.12em] text-zinc-500">
                保留终点
              </p>
              <div className="flex flex-wrap gap-1.5">
                <button
                  type="button"
                  onClick={() => applyEnd(currentTime)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  设为保留终点（当前位置）
                </button>
                <button
                  type="button"
                  onClick={() => applyEnd(end - NUDGE_STEP)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  -0.5s
                </button>
                <button
                  type="button"
                  onClick={() => applyEnd(end + NUDGE_STEP)}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  +0.5s
                </button>
                <button
                  type="button"
                  onClick={previewTail}
                  className="studio-btn px-2 py-1 text-xs"
                >
                  <Play className="h-3 w-3" />
                  试看结尾 5 秒
                </button>
              </div>
            </div>
          </div>
        </div>

        {/* 实时汇总条 */}
        <div className="mt-3 rounded-lg border border-zinc-800 bg-zinc-900/60 px-3 py-2 font-mono text-xs text-zinc-400">
          原片总长 {formatSeconds(duration)} → 保留 {formatSeconds(keepSeconds)}
          {hasTrim ? (
            <>
              （裁掉片头 {formatSeconds(start)} + 片尾 {formatSeconds(Math.max(0, duration - end))}）
            </>
          ) : (
            "（当前为全片保留）"
          )}
        </div>

        {/* 底部双操作按钮 */}
        <div className="mt-3 flex flex-wrap items-center justify-end gap-2 border-t border-zinc-800 pt-3">
          {tooShort ? (
            <p className="mr-auto text-xs text-rose-300">
              保留区间不足 1 秒，请把终点后移或把起点前移。
            </p>
          ) : null}
          <button
            type="button"
            onClick={handleSkip}
            disabled={pending}
            className="studio-btn"
          >
            无需剪裁，保留全片继续
          </button>
          <button
            type="button"
            onClick={handleSubmitTrim}
            disabled={pending || tooShort}
            className="studio-btn-primary"
          >
            <Scissors className="h-4 w-4" aria-hidden="true" />
            {pending ? "提交中…" : "确认剪裁并开始听译"}
          </button>
        </div>

        {state.status !== "idle" ? (
          <p
            className={`mt-2 rounded-lg border px-3 py-2 text-xs ${actionFeedbackClass(state)}`}
            role="status"
          >
            {state.message}
          </p>
        ) : null}
      </div>
    </div>
  );
}
