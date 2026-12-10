/**
 * 阶段推进与进度监控。
 * 阶段顺序取自后端 PIPELINE_STAGES（backend/app/schemas.py），前端不另行硬编码。
 */

import { useEffect, useState } from "react";
import { CircleAlert, KeyRound, RotateCw, Wifi, WifiOff } from "lucide-react";

import { api } from "../api/client";
import { PIPELINE_STAGES } from "../types/api";
import type { LoginSourceInfo, TaskResponse, TaskStatus } from "../types/api";
import type { SseState } from "../hooks/useTaskMonitor";

export interface StageMonitorProps {
  task: TaskResponse;
  /** SSE stage_change 事件给出的最新阶段。 */
  liveStage: TaskStatus | null;
  /** SSE progress 帧（seq=-1）给出的实时进度。 */
  liveProgress: number | null;
  connection: SseState;
  onRetry: () => void;
  /** 带登录态断点重试：把登录态一并提交后重跑失败阶段。 */
  onRetryWithLogin: (login: string) => void;
  retrying: boolean;
  onReconnect: () => void;
}

const STAGE_LABELS: Record<TaskStatus, string> = {
  QUEUED: "排队",
  DOWNLOADING: "下载采集",
  AWAITING_TRIM: "剪裁去广告",
  AUDIO_PROCESSING: "音频处理",
  TRANSCRIBING: "语音转写",
  TRANSLATING: "翻译",
  AWAITING_REVIEW: "人工校对",
  RENDERING: "渲染",
  COMPLETED: "完成",
  FAILED: "失败",
};

export function StageMonitor({
  task,
  liveStage,
  liveProgress,
  connection,
  onRetry,
  onRetryWithLogin,
  retrying,
  onReconnect,
}: StageMonitorProps) {
  const [loginInput, setLoginInput] = useState("");
  const [loginSources, setLoginSources] = useState<LoginSourceInfo[]>([]);
  const currentStage = liveStage ?? task.current_stage ?? task.status;
  const progress = Math.min(Math.max(liveProgress ?? task.progress, 0), 100);
  const completed = new Set(task.completed_stages);
  const isFailed = task.status === "FAILED";
  const isDone = task.status === "COMPLETED";
  /** 下载阶段失败才需要登录态；其它阶段的失败与登录态无关。 */
  const needsLogin = isFailed && (task.current_stage ?? "DOWNLOADING") === "DOWNLOADING";

  // 下载阶段失败时拉取本机可用的浏览器登录态，供一键填入。
  useEffect(() => {
    if (!needsLogin) return;
    let cancelled = false;
    api
      .listLoginSources()
      .then((sources) => {
        if (!cancelled) setLoginSources(sources);
      })
      .catch(() => {
        // 拉取失败不阻断重试：用户仍可手填 cookies.txt 路径。
        if (!cancelled) setLoginSources([]);
      });
    return () => {
      cancelled = true;
    };
  }, [needsLogin]);

  const connectionMeta: Record<SseState, { text: string; className: string }> = {
    idle: { text: "未连接", className: "text-zinc-500" },
    connecting: { text: "连接中", className: "text-sky-400" },
    live: { text: "实时连接", className: "text-emerald-400" },
    reconnecting: { text: "重连中", className: "text-amber-400" },
    closed: { text: "事件流已结束", className: "text-zinc-500" },
    error: { text: "连接异常", className: "text-rose-400" },
  };
  const conn = connectionMeta[connection];

  return (
    <div className="space-y-4">
      {/* 顶部总览 */}
      <div className="studio-panel p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <h3 className="truncate text-sm font-semibold text-zinc-100">
              {task.title || task.source_url}
            </h3>
            <p className="mt-0.5 font-mono text-[11px] text-zinc-500">ID {task.id}</p>
          </div>
          <div className="flex items-center gap-3">
            <span className={`inline-flex items-center gap-1.5 text-xs ${conn.className}`}>
              {connection === "live" ? (
                <Wifi className="h-3.5 w-3.5" />
              ) : (
                <WifiOff className="h-3.5 w-3.5" />
              )}
              {conn.text}
            </span>
            {connection === "error" || connection === "reconnecting" ? (
              <button type="button" onClick={onReconnect} className="studio-btn px-2 py-1 text-xs">
                <RotateCw className="h-3 w-3" />
                重新连接
              </button>
            ) : null}
          </div>
        </div>

        {/* 进度条 */}
        <div className="mt-4">
          <div className="mb-1.5 flex items-baseline justify-between">
            <span className="text-xs text-zinc-400">
              当前阶段：<span className="font-medium text-zinc-200">
                {STAGE_LABELS[currentStage] ?? currentStage}
              </span>
            </span>
            <span className="font-mono text-sm font-semibold text-zinc-100">
              {progress.toFixed(0)}%
            </span>
          </div>
          <div className="h-2 overflow-hidden rounded-full bg-zinc-800">
            <div
              className={`h-full rounded-full transition-[width] duration-500 ease-out ${
                isFailed
                  ? "bg-rose-500"
                  : isDone
                    ? "bg-emerald-500"
                    : "bg-gradient-to-r from-brand-400 to-brand-300"
              }`}
              style={{ width: `${progress}%` }}
            />
          </div>
          <p className="mt-1.5 text-[11px] text-zinc-600">
            进度为当前阶段的相对进度（下载 → 剪裁 → 音频 → 转写 → 翻译 → 校对 → 渲染）。
          </p>
        </div>
      </div>

      {/* 阶段步骤条 */}
      <div className="studio-panel p-4">
        <h4 className="mb-3 text-xs font-semibold uppercase tracking-[0.14em] text-zinc-400">
          流水线阶段
        </h4>
        <ol className="flex flex-wrap items-center gap-1.5">
          {PIPELINE_STAGES.map((stage, index) => {
            const done = completed.has(stage) || isDone;
            const current = currentStage === stage && !isDone && !isFailed;
            return (
              <li key={stage} className="flex items-center gap-1.5">
                <span
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] font-medium transition ${
                    current
                      ? "border-brand-400/70 bg-brand-300/15 text-brand-200"
                      : done
                        ? "border-emerald-800/60 bg-emerald-950/40 text-emerald-400"
                        : "border-zinc-800 bg-zinc-900/60 text-zinc-600"
                  }`}
                >
                  <span className="font-mono text-[10px] opacity-70">{index + 1}</span>
                  {STAGE_LABELS[stage]}
                </span>
                {index < PIPELINE_STAGES.length - 1 ? (
                  <span className="text-zinc-700">→</span>
                ) : null}
              </li>
            );
          })}
        </ol>
      </div>

      {/* 失败与重试 */}
      {isFailed ? (
        <div className="rounded-xl border border-rose-800/70 bg-rose-950/40 p-4">
          <div className="flex items-start gap-2.5">
            <CircleAlert className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
            <div className="min-w-0 flex-1">
              <h4 className="text-sm font-semibold text-rose-300">任务失败</h4>
              <p className="mt-1 font-mono text-xs leading-relaxed text-rose-200/80">
                {task.error ?? "未知错误"}
              </p>
              <p className="mt-1.5 text-[11px] text-rose-300/60">
                断点重试将从失败阶段
                <span className="mx-1 font-mono">
                  {task.current_stage ?? "DOWNLOADING"}
                </span>
                重新开始，已完成阶段直接复用产物。
              </p>
              <button
                type="button"
                onClick={onRetry}
                disabled={retrying}
                className="studio-btn-danger mt-3"
              >
                <RotateCw className={`h-4 w-4 ${retrying ? "animate-spin" : ""}`} />
                {retrying ? "重试中" : "断点重试"}
              </button>

              {/* 下载阶段失败：补登录态再重试（反爬拦截的典型补救路径）。 */}
              {needsLogin ? (
                <div className="mt-3 rounded-lg border border-rose-900/60 bg-rose-950/40 p-3">
                  <div className="flex items-center gap-1.5 text-xs font-medium text-rose-200">
                    <KeyRound className="h-3.5 w-3.5" />
                    补登录态后重试
                  </div>
                  <p className="mt-1 text-[11px] leading-relaxed text-rose-300/70">
                    下载被站点拦截（机器人校验）时需要登录态：填 cookies.txt 的绝对路径，
                    或形如 chrome:&lt;浏览器配置目录&gt; 的浏览器规格。
                  </p>
                  {loginSources.length > 0 ? (
                    <select
                      aria-label="登录态来源预设"
                      className="studio-input mt-2 text-xs"
                      value=""
                      onChange={(event) => {
                        if (event.target.value) setLoginInput(event.target.value);
                      }}
                    >
                      <option value="">选择本机浏览器登录态…</option>
                      {loginSources.map((source) => (
                        <option key={source.spec} value={source.spec}>
                          {source.label}（{source.browser}）
                        </option>
                      ))}
                    </select>
                  ) : null}
                  <input
                    aria-label="登录态"
                    value={loginInput}
                    onChange={(event) => setLoginInput(event.target.value)}
                    placeholder="/Users/you/cookies.txt 或 chrome:/Users/you/Library/Application Support/Google/Chrome Dev"
                    className="studio-input mt-2 font-mono text-xs"
                    autoComplete="off"
                    spellCheck={false}
                  />
                  <button
                    type="button"
                    onClick={() => onRetryWithLogin(loginInput)}
                    disabled={retrying || !loginInput.trim()}
                    className="studio-btn-danger mt-2"
                  >
                    <RotateCw className={`h-4 w-4 ${retrying ? "animate-spin" : ""}`} />
                    {retrying ? "重试中" : "带登录态断点重试"}
                  </button>
                </div>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      {task.status === "AWAITING_TRIM" ? (
        <div className="rounded-xl border border-amber-800/70 bg-amber-950/30 p-4 text-xs leading-relaxed text-amber-200/90">
          流水线已暂停在<b className="mx-1">待剪裁去广告</b>阶段：请前往「片头片尾剪裁」页，
          标记要保留的连续区间（可裁掉片头/片尾广告）后确认进入听译；
          不需要剪裁时直接点「无需剪裁，保留全片继续」即可秒过。
        </div>
      ) : null}

      {task.status === "AWAITING_REVIEW" ? (
        <div className="rounded-xl border border-amber-800/70 bg-amber-950/30 p-4 text-xs leading-relaxed text-amber-200/90">
          流水线已暂停在<b className="mx-1">人工校对</b>阶段：请在「字幕校对」页核对中文译文后，
          确认并开始 1080p 渲染。
        </div>
      ) : null}
    </div>
  );
}
