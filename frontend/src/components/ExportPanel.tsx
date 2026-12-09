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
  LoaderCircle,
  Trash2,
} from "lucide-react";

import { api } from "../api/client";
import { statusLabel } from "../lib/format";
import type { TaskResponse } from "../types/api";
import { actionFeedbackClass } from "../types/ui";
import type { ActionState } from "../types/ui";

export interface ExportPanelProps {
  task: TaskResponse;
  /** 父组件执行 `DELETE /api/tasks/{id}/cache`。 */
  onClearCache: () => void;
  clearing: boolean;
  clearState: ActionState;
}

export function ExportPanel({
  task,
  onClearCache,
  clearing,
  clearState,
}: ExportPanelProps) {
  /** 成片下载接口不可用时的降级标记。 */
  const [previewFailed, setPreviewFailed] = useState(false);

  // 切换任务时重置预览降级态。
  useEffect(() => {
    setPreviewFailed(false);
  }, [task.id]);

  const completed = task.status === "COMPLETED";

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
            <a
              href={api.downloadUrl(task.id)}
              download={`${task.title ?? task.id}.mp4`}
              className="studio-btn"
            >
              <Download className="h-4 w-4" aria-hidden="true" />
              下载 MP4
            </a>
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
