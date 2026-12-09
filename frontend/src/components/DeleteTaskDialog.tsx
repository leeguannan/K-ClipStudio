/**
 * 删除任务二次确认弹窗。
 *
 * 删除是不可逆操作：任务记录、事件历史与整个工作目录（含 1080p 成片与全部
 * 中间文件）都会被永久删除，因此必须在执行前把后果说清楚，由用户显式确认。
 */

import { useEffect, useRef, useState } from "react";
import { LoaderCircle, TriangleAlert, X } from "lucide-react";

import type { TaskResponse } from "../types/api";

export interface DeleteTaskDialogProps {
  /** 待删除任务；null 表示弹窗关闭。 */
  task: TaskResponse | null;
  onClose: () => void;
  /** 执行删除；失败时抛出异常，错误信息由弹窗展示。 */
  onConfirm: (taskId: string) => Promise<void>;
}

export function DeleteTaskDialog({ task, onClose, onConfirm }: DeleteTaskDialogProps) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);

  // 每次打开都清掉上一次的错误，避免旧提示误导。
  useEffect(() => {
    if (task) {
      setError(null);
      setSubmitting(false);
      window.setTimeout(() => confirmRef.current?.focus(), 30);
    }
  }, [task]);

  useEffect(() => {
    if (!task) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !submitting) onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [task, submitting, onClose]);

  if (!task) return null;

  const handleConfirm = async () => {
    setSubmitting(true);
    setError(null);
    try {
      await onConfirm(task.id);
      onClose();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !submitting) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="delete-task-title"
        aria-describedby="delete-task-desc"
        className="studio-panel w-full max-w-md border-zinc-700 bg-zinc-900 shadow-2xl shadow-black/60"
      >
        <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-3.5">
          <h2 id="delete-task-title" className="text-sm font-semibold text-zinc-100">
            删除任务
          </h2>
          <button
            type="button"
            onClick={onClose}
            className="rounded p-1 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200"
            aria-label="关闭"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3 px-5 py-4">
          <p className="truncate text-sm font-medium text-zinc-100" title={task.title ?? task.source_url}>
            {task.title || task.source_url}
          </p>

          <div
            id="delete-task-desc"
            className="flex gap-2 rounded-lg border border-rose-800/70 bg-rose-950/40 px-3 py-2.5"
          >
            <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" aria-hidden="true" />
            <div className="space-y-1 text-xs leading-relaxed text-rose-200">
              <p>此操作不可撤销，将永久删除：</p>
              <ul className="list-inside list-disc space-y-0.5 text-rose-200/90">
                <li>任务记录与全部事件历史</li>
                <li>整个工作目录，含已渲染的成片与所有中间文件</li>
              </ul>
              <p className="text-rose-300/90">若任务仍在运行，将无法删除。</p>
            </div>
          </div>

          {error ? (
            <p className="rounded-lg border border-rose-800/70 bg-rose-950/50 px-3 py-2 text-xs text-rose-300">
              {error}
            </p>
          ) : null}
        </div>

        <div className="flex justify-end gap-2 border-t border-zinc-800 px-5 py-3.5">
          <button type="button" onClick={onClose} className="studio-btn" disabled={submitting}>
            取消
          </button>
          <button
            ref={confirmRef}
            type="button"
            onClick={() => void handleConfirm()}
            className="studio-btn-danger"
            disabled={submitting}
          >
            {submitting ? <LoaderCircle className="h-4 w-4 animate-spin" /> : null}
            {submitting ? "删除中" : "确认删除"}
          </button>
        </div>
      </div>
    </div>
  );
}
