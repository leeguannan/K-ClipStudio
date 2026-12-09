/**
 * 左侧任务列表（GET /api/tasks）。
 * 每条展示标题（或源 URL 摘要）、状态徽章、进度百分比与横/竖屏标签。
 * 卡片右上角提供删除入口（DELETE /api/tasks/{id}，不可撤销，需二次确认）。
 * 侧栏可一键收起为 44px 窄条（只留展开按钮与任务数徽章），把横向空间让给
 * 右侧的字幕校对 / 剪裁工作区；折叠状态由 App 层持久化到 localStorage。
 */

import { ListVideo, PanelLeftClose, PanelLeftOpen, RefreshCw, Trash2 } from "lucide-react";

import { presetShortLabel, relativeTime, statusBadgeClass, statusLabel } from "../lib/format";
import type { TaskResponse } from "../types/api";

export interface TaskSidebarProps {
  tasks: TaskResponse[];
  selectedId: string | null;
  onSelect: (taskId: string) => void;
  onRefresh: () => void;
  /** 请求删除某条任务（由 App 层弹出二次确认弹窗）。 */
  onRequestDelete: (task: TaskResponse) => void;
  loading: boolean;
  /** 收起态：侧栏压缩为窄条，仅显示展开按钮与任务数。 */
  collapsed?: boolean;
  /** 切换收起/展开。 */
  onToggleCollapse?: () => void;
}

export function TaskSidebar({
  tasks,
  selectedId,
  onSelect,
  onRefresh,
  onRequestDelete,
  loading,
  collapsed = false,
  onToggleCollapse,
}: TaskSidebarProps) {
  if (collapsed) {
    return (
      <aside className="flex w-11 shrink-0 flex-col items-center gap-2 border-r border-zinc-800 bg-zinc-900/40 transition-[width] duration-200">
        <button
          type="button"
          onClick={onToggleCollapse}
          title="展开任务列表"
          aria-label="展开任务列表"
          aria-expanded={false}
          className="mt-2 rounded p-1 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200"
        >
          <PanelLeftOpen className="h-4 w-4" />
        </button>
        <span
          className="rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400"
          title={`共 ${tasks.length} 个任务`}
        >
          {tasks.length}
        </span>
        <ListVideo className="h-4 w-4 text-zinc-600" aria-hidden="true" />
      </aside>
    );
  }

  return (
    <aside className="flex w-72 shrink-0 flex-col border-r border-zinc-800 bg-zinc-900/40 transition-[width] duration-200">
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
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={onRefresh}
            title="刷新任务列表"
            className="rounded p-1 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
          <button
            type="button"
            onClick={onToggleCollapse}
            title="收起任务列表"
            aria-label="收起任务列表"
            aria-expanded={true}
            className="rounded p-1 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200"
          >
            <PanelLeftClose className="h-3.5 w-3.5" />
          </button>
        </div>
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
                  <div className="group relative">
                    <button
                      type="button"
                      onClick={() => onSelect(task.id)}
                      aria-current={active ? "true" : undefined}
                      className={`w-full rounded-lg border px-2.5 py-2 pr-9 text-left transition ${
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
                                  : task.status === "AWAITING_TRIM"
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

                    {/* 删除入口：与卡片按钮平级（HTML 不允许按钮嵌套按钮），
                        绝对定位在卡片右上角，点击不触发卡片选中。 */}
                    <button
                      type="button"
                      onClick={() => onRequestDelete(task)}
                      aria-label={`删除任务 ${task.title || task.id}`}
                      title="删除任务（含成片，不可撤销）"
                      className="absolute right-1.5 top-1.5 rounded p-1 text-zinc-600 opacity-0 transition
                        hover:bg-rose-950/70 hover:text-rose-300 focus-visible:opacity-100
                        group-hover:opacity-100"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </aside>
  );
}
