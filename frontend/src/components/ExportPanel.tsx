/**
 * 成片导出与缓存治理面板。
 *
 * 后端现状：`GET /api/tasks/{id}/download` 已落地（内联返回 1080p 成片，
 * 支持 Range 拖拽），在线预览直接交给浏览器请求，失败由 `onError` 捕获并
 * 显示降级提示；`DELETE /api/tasks/{id}/cache` 已实现，清缓存只调用父组件回调。
 */

import { useEffect, useState } from "react";
import {
  CircleAlert,
  CircleCheck,
  Download,
  FileText,
  LoaderCircle,
  Trash2,
} from "lucide-react";

import { api, ApiError } from "../api/client";
import { statusLabel } from "../lib/format";
import { PublishMetaPanel } from "./PublishMetaPanel";
import { downloadText, formatSrt, safeFileName } from "../lib/subtitleExport";
import type { PublishMeta, TaskResponse } from "../types/api";
import { actionFeedbackClass } from "../types/ui";
import type { ActionState } from "../types/ui";

export interface ExportPanelProps {
  task: TaskResponse;
  /** 父组件执行 `DELETE /api/tasks/{id}/cache`。 */
  onClearCache: () => void;
  clearing: boolean;
  clearState: ActionState;
  /** 父组件执行 `POST /api/tasks/{id}/publish-meta`（重新生成发布文案）。 */
  onGeneratePublishMeta: () => void;
  /** 父组件执行 `PUT /api/tasks/{id}/publish-meta`（保存人工微调）。 */
  onSavePublishMeta: (next: PublishMeta) => void;
  generatingPublishMeta: boolean;
  publishMetaState: ActionState;
  savingPublishMeta: boolean;
  publishMetaSaveState: ActionState;
}

export function ExportPanel({
  task,
  onClearCache,
  clearing,
  clearState,
  onGeneratePublishMeta,
  onSavePublishMeta,
  generatingPublishMeta,
  publishMetaState,
  savingPublishMeta,
  publishMetaSaveState,
}: ExportPanelProps) {
  /** 成片下载接口不可用时的降级标记。 */
  const [previewFailed, setPreviewFailed] = useState(false);
  /** 封面图加载失败（文件已被清理）的降级标记。 */
  const [coverFailed, setCoverFailed] = useState(false);
  /** 用户手填的封面标题。 */
  const [coverTitle, setCoverTitle] = useState(task.cover_title ?? "");
  /** 封面重生成进行中。 */
  const [coverBusy, setCoverBusy] = useState(false);
  /** 封面重生成的错误提示。 */
  const [coverError, setCoverError] = useState<string | null>(null);
  /** 封面版本号：每次重新生成 +1，用来给图片 URL 加时间戳破缓存。 */
  const [coverVersion, setCoverVersion] = useState(0);
  /**
   * 本地「有没有封面」标记。
   *
   * 老任务库里 cover_path 是空的，点一次「生成带字封面」后后端已出图，
   * 但 task.cover_path 要等下一次轮询才会回填 —— 那之前界面上一张都不显示。
   * 所以这里用本地状态顶着：生成成功立刻显示。
   */
  const [hasCover, setHasCover] = useState(Boolean(task.cover_path));

  // 切换任务时重置预览降级态；任务自带封面状态变化时同步本地标记。
  useEffect(() => {
    setPreviewFailed(false);
    setCoverFailed(false);
    setCoverTitle(task.cover_title ?? "");
    setCoverError(null);
    setCoverVersion(0);
  }, [task.id]);

  useEffect(() => {
    setHasCover(Boolean(task.cover_path));
  }, [task.id, task.cover_path]);

  const completed = task.status === "COMPLETED";
  /** 成片阶段顺手导出字幕：字幕为空（还没翻译 / 被清空）时按钮置灰。 */
  const hasSubtitles = task.subtitles.length > 0;

  /**
   * 导出成片配套的 .srt 外挂字幕。
   *
   * 这里取的是**任务已保存的字幕**（`task.subtitles`），与校对台那个按钮
   * 不同——那个取编辑器里的未保存草稿。成片阶段要匹配的是已经烧录进视频的
   * 那一版，用库里的才是对的。
   */
  const handleExportSrt = () => {
    if (!hasSubtitles) return;
    const base = safeFileName((task.title ?? "").trim() || task.id, task.id);
    downloadText(
      formatSrt(task.subtitles, "zh"),
      `${base}.srt`,
      "application/x-subrip;charset=utf-8",
    );
  };

  /**
   * 按输入框里的文字重新生成封面图。
   *
   * 后端是纯本地 FFmpeg 合成（重新选帧 + 叠字），不调用任何模型；
   * 成功后图片 URL 加版本号破缓存，浏览器立刻看到新封面。
   */
  const handleRegenerateCover = async () => {
    setCoverBusy(true);
    setCoverError(null);
    try {
      await api.regenerateCover(task.id, coverTitle.trim());
      setHasCover(true);
      setCoverFailed(false);
      setCoverVersion((v) => v + 1);
    } catch (err) {
      setCoverError(
        err instanceof ApiError ? err.detail : "封面生成失败，请稍后再试"
      );
    } finally {
      setCoverBusy(false);
    }
  };

  /** 未完成时的原因说明。 */
  const notReadyReason = task.error
    ? `任务失败：${task.error}`
    : `当前状态「${statusLabel(task.status)}」，渲染完成后即可在线预览与下载成片。`;

  return (
    <section className="studio-panel p-4">
      <header className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-zinc-100">成片导出与缓存</h2>
        {completed ? (
          <span className="inline-flex items-center gap-1.5 text-sm text-emerald-300">
            <CircleCheck className="h-4 w-4" aria-hidden="true" />
            成片已就绪
          </span>
        ) : (
          <span className="inline-flex items-center gap-1.5 text-sm text-zinc-400">
            <CircleAlert className="h-4 w-4" aria-hidden="true" />
            成片尚未生成
          </span>
        )}
      </header>

      {!completed ? (
        <p className="mb-3 text-xs text-zinc-500">{notReadyReason}</p>
      ) : null}

      {/*
        发布文案只依赖字幕，**不等渲染完成**：任务停在 AWAITING_REVIEW 时
        用户就能先把文案拿走做封面与首发排期。放在成片区块之前正是这个考虑。
      */}
      <PublishMetaPanel
        publishMeta={task.publish_meta}
        hasSubtitles={hasSubtitles}
        onGenerate={onGeneratePublishMeta}
        onSave={onSavePublishMeta}
        generating={generatingPublishMeta}
        generateState={publishMetaState}
        saving={savingPublishMeta}
        saveState={publishMetaSaveState}
      />

      {task.error ? (
        <div className="mb-3 rounded-lg border border-rose-800/70 bg-rose-950/40 px-3 py-2 text-sm text-rose-300">
          {task.error}
        </div>
      ) : null}

      {task.output_path ? (
        <div className="mb-3 rounded-lg border border-zinc-800 bg-zinc-950/50 px-3 py-2">
          <p className="text-xs text-zinc-500">输出路径</p>
          <p className="mt-1 break-all font-mono text-xs text-zinc-300">
            {task.output_path}
          </p>
        </div>
      ) : null}

      {completed ? (
        <>
          {/* ---- 1. 在线预览 ---- */}
          <div className="studio-panel mb-3 p-3">
            <h3 className="mb-2 text-sm font-medium text-zinc-200">
              在线预览 1080p 成片
            </h3>
            {previewFailed ? (
              <div className="flex flex-col items-center justify-center gap-2 rounded-lg border border-zinc-800 bg-zinc-900/70 px-6 py-16 text-center">
                <CircleAlert
                  className="h-6 w-6 text-amber-400"
                  aria-hidden="true"
                />
                <p className="text-sm font-medium text-zinc-200">
                  成片下载接口尚未由后端提供
                </p>
                <p className="text-xs text-zinc-500">
                  后端{" "}
                  <span className="font-mono">/api/tasks/{task.id}/download</span>{" "}
                  落地后可直接预览与下载。
                </p>
              </div>
            ) : (
              <video
                controls
                className="w-full max-h-[420px] rounded-lg bg-black"
                src={api.downloadUrl(task.id)}
                onError={() => setPreviewFailed(true)}
              />
            )}
          </div>

          {/* ---- 2. 下载到硬盘 ---- */}
          <div className="studio-panel mb-3 p-3">
            <h3 className="mb-2 text-sm font-medium text-zinc-200">
              下载 1080p MP4 到硬盘
            </h3>
            <div className="flex flex-wrap items-center gap-2">
              <a
                href={api.downloadUrl(task.id)}
                download={`${task.title ?? task.id}.mp4`}
                className="studio-btn"
              >
                <Download className="h-4 w-4" aria-hidden="true" />
                下载 MP4
              </a>
              <button
                type="button"
                onClick={handleExportSrt}
                disabled={!hasSubtitles}
                title={
                  hasSubtitles
                    ? "导出与成片配套的纯中文 .srt 外挂字幕"
                    : "该任务还没有已保存的字幕"
                }
                className="studio-btn disabled:cursor-not-allowed disabled:opacity-40"
              >
                <FileText className="h-4 w-4" aria-hidden="true" />
                导出 .srt 字幕
              </button>
            </div>
            <p className="mt-2 text-xs text-zinc-500">
              外挂字幕与成片同源（已保存的字幕表），播放器里可直接切换显示。
            </p>
          </div>

          {/* ---- 3. 封面图（本地生成，不经任何模型） ---- */}
          <div className="studio-panel mb-3 p-3">
            <h3 className="mb-2 text-sm font-medium text-zinc-200">
              封面图（成片自动选帧生成）
            </h3>

            {/* 手填标题 → 重新生成带字封面 */}
            <div className="mb-3 flex flex-wrap items-center gap-2">
              <input
                type="text"
                value={coverTitle}
                maxLength={40}
                onChange={(e) => setCoverTitle(e.target.value)}
                placeholder="输入封面上的大字（留空则只出原帧）"
                className="studio-input flex-1"
              />
              <button
                type="button"
                onClick={handleRegenerateCover}
                disabled={coverBusy}
                className="studio-btn disabled:cursor-not-allowed disabled:opacity-40"
              >
                {coverBusy ? "生成中…" : "生成带字封面"}
              </button>
            </div>
            {coverError ? (
              <p className="mb-2 text-xs text-amber-300">{coverError}</p>
            ) : null}

            {hasCover && !coverFailed ? (
              <div className="flex flex-wrap items-start gap-4">
                <img
                  src={`${api.coverUrl(task.id)}?v=${coverVersion}`}
                  alt="成片封面图"
                  className="max-h-56 rounded-lg border border-zinc-800 bg-black object-contain"
                  onError={() => setCoverFailed(true)}
                />
                <div className="flex min-w-0 flex-col gap-2">
                  <a
                    href={`${api.coverUrl(task.id)}?v=${coverVersion}`}
                    download={`${safeFileName(task.title ?? task.id)}.jpg`}
                    className="studio-btn w-fit"
                  >
                    <Download className="h-4 w-4" aria-hidden="true" />
                    下载封面 JPG
                  </a>
                  <p className="max-w-xs text-xs text-zinc-500">
                    本机 FFmpeg 从成片里挑出最清晰的一帧，叠上你输入的标题合成；
                    全程不调用任何模型。留空标题即得无字封面。
                  </p>
                </div>
              </div>
            ) : (
              <p className="text-xs text-zinc-500">
                {hasCover
                  ? "封面文件已被清理，重新渲染或点上面的按钮即可再生成。"
                  : "该任务还没有封面图：渲染成片后会自动生成一张；也可以在上面输入标题直接生成。"}
              </p>
            )}
          </div>
        </>
      ) : (
        <div className="mb-3 rounded-lg border border-dashed border-zinc-800 px-4 py-10 text-center text-sm text-zinc-500">
          等待渲染完成
        </div>
      )}

      {/* ---- 3. 清理缓存 ---- */}
      <div className="studio-panel p-3">
        <h3 className="mb-2 text-sm font-medium text-zinc-200">
          清理原始大视频缓存释放硬盘
        </h3>
        <button
          type="button"
          className="studio-btn-danger"
          disabled={clearing}
          onClick={onClearCache}
        >
          {clearing ? (
            <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
          ) : (
            <Trash2 className="h-4 w-4" aria-hidden="true" />
          )}
          清理缓存
        </button>
        <p className="mt-2 text-xs text-zinc-500">
          仅保留 out_1080p.mp4 成片，删除原始大视频与音频缓存。
        </p>
        {clearState.status !== "idle" ? (
          <p
            className={`mt-2 rounded-md border px-2.5 py-1.5 text-xs ${actionFeedbackClass(
              clearState,
            )}`}
          >
            {clearState.message}
          </p>
        ) : null}
      </div>
    </section>
  );
}
