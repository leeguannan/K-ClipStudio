/**
 * 左侧任务列表（GET /api/tasks）。
 * 每条展示标题（或源 URL 摘要）、状态徽章、进度百分比与横/竖屏标签。
 */

import { ListVideo, RefreshCw } from "lucide-react";

import { presetShortLabel, relativeTime, statusBadgeClass, statusLabel } from "../lib/format";
import type { TaskResponse } from "../types/api";

export interface TaskSidebarProps {
  tasks: TaskResponse[];
  selectedId: string | null;
  onSelect: (taskId: string) => void;
  onRefresh: () => void;
  loading: boolean;
}

export function TaskSidebar({
  tasks,
  selectedId,
  onSelect,
  onRefresh,
  loading,
}: TaskSidebarProps) {
  return (
    <aside className="flex w-72 shrink-0 flex-col border-r border-zinc-800 bg-zinc-900/40">
      <div className="flex h-11 shrink-0 items-center justify-between border-b border-zinc-800 px-3">
        <div className="flex items-center gap-2">
          <ListVideo className="h-4 w-4 text-zinc-500" />
          <h2 className="text-xs font-semibold uppercase tracking-[0.14em] text-zinc-400">
            任务列表
          </h2>
          <span className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
            {tasks.length}
          </span>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          title="刷新任务列表"
          className="rounded p-1 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-2">
        {tasks.length === 0 ? (
          <p className="px-3 py-8 text-center text-xs leading-relaxed text-zinc-600">
            暂无任务
            <br />
            点击右上角「新建任务」开始
          </p>
        ) : (
          <ul className="space-y-1.5">
            {tasks.map((task) => {
              const active = task.id === selectedId;
              return (
                <li key={task.id}>
                  <button
                    type="button"
                    onClick={() => onSelect(task.id)}
                    aria-current={active ? "true" : undefined}
                    className={`w-full rounded-lg border px-2.5 py-2 text-left transition ${
                      active
                        ? "border-brand-400/60 bg-brand-300/10"
                        : "border-transparent bg-zinc-900/50 hover:border-zinc-700 hover:bg-zinc-800/60"
                    }`}
                  >
                    <div className="flex items-start gap-2">
                      <span
                        className={`mt-1 h-1.5 w-1.5 shrink-0 rounded-full ${
                          task.status === "COMPLETED"
                            ? "bg-emerald-400"
                            : task.status === "FAILED"
                              ? "bg-rose-400"
                              : task.status === "AWAITING_REVIEW"
                                ? "bg-amber-400"
                                : "bg-sky-400"
                        }`}
                      />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium text-zinc-100">
                          {task.title || task.source_url}
                        </span>
                        <span className="mt-0.5 block truncate font-mono text-[10px] text-zinc-500">
                          {task.title ? task.source_url : task.id}
                        </span>
                      </span>
                    </div>

                    <div className="mt-2 flex items-center gap-1.5">
                      <span
                        className={`rounded border px-1.5 py-0.5 text-[10px] font-medium ${statusBadgeClass(task.status)}`}
                      >
                        {statusLabel(task.status)}
                      </span>
                      <span className="rounded border border-zinc-700 bg-zinc-800/60 px-1.5 py-0.5 text-[10px] text-zinc-400">
                        {presetShortLabel(task.recipe?.output_preset)}
                      </span>
                      <span className="ml-auto font-mono text-[10px] text-zinc-500">
                        {relativeTime(task.created_at)}
                      </span>
                    </div>

                    <div className="mt-1.5 flex items-center gap-2">
                      <div className="h-1 flex-1 overflow-hidden rounded-full bg-zinc-800">
                        <div
                          className={`h-full rounded-full transition-[width] duration-500 ${
                            task.status === "FAILED"
                              ? "bg-rose-500"
                              : task.status === "COMPLETED"
                                ? "bg-emerald-500"
                                : "bg-brand-300"
                          }`}
                          style={{ width: `${Math.min(Math.max(task.progress, 0), 100)}%` }}
                        />
                      </div>
                      <span className="w-9 text-right font-mono text-[10px] text-zinc-400">
                        {Math.round(task.progress)}%
                      </span>
                    </div>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </aside>
  );
}
