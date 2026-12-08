/**
 * Web Studio 监控与二创控制台 —— 应用编排层。
 *
 * 职责划分：
 * - 本文件只做「状态编排 + 轮询 + 异步动作」，不持有任何后端契约结构定义；
 * - 后端契约唯一来源是 src/types/api.ts（严格镜像 backend/app/schemas.py）；
 * - 预留端点（recipe / subtitles / render / proxy / download）在后端模块落地前
 *   返回 404，此处统一转为可读提示，绝不伪装成功。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CircleAlert, Film } from "lucide-react";

import { ApiError, api } from "./api/client";
import { NewTaskDialog } from "./components/NewTaskDialog";
import { TaskDetail } from "./components/TaskDetail";
import { TaskSidebar } from "./components/TaskSidebar";
import { TopBar } from "./components/TopBar";
import { useCapabilities } from "./hooks/useCapabilities";
import { useTaskMonitor } from "./hooks/useTaskMonitor";
import { normalizeRecipe } from "./lib/recipe";
import type {
  RemixRecipe,
  SubtitleItem,
  TaskCreate,
  TaskEvent,
  TaskResponse,
} from "./types/api";
import {
  IDLE_ACTION,
  errorAction,
  pendingAction,
  successAction,
} from "./types/ui";
import type { ActionState } from "./types/ui";

const TASK_POLL_MS = 3000;

/** 预留端点未落地时给用户的准确说明（不用笼统的"失败"）。 */
function describeError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    if (error.isNotImplemented) {
      return `${fallback}：后端对应模块尚未落地（HTTP ${error.status}），功能已预留待接入。`;
    }
    return error.message;
  }
  return (error as Error)?.message ?? fallback;
}

export default function App() {
  const [tasks, setTasks] = useState<TaskResponse[]>([]);
  const [tasksLoading, setTasksLoading] = useState(true);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);

  // 配方 / 字幕草稿按 taskId 隔离，避免任务列表轮询覆盖用户未保存的编辑。
  const [recipeDrafts, setRecipeDrafts] = useState<Record<string, RemixRecipe>>({});
  const [subtitleDrafts, setSubtitleDrafts] = useState<Record<string, SubtitleItem[]>>({});
  const dirtyRef = useRef<{ recipe: Set<string>; subtitles: Set<string> }>({
    recipe: new Set<string>(),
    subtitles: new Set<string>(),
  });

  const [retryPending, setRetryPending] = useState(false);
  const [recipeState, setRecipeState] = useState<ActionState>(IDLE_ACTION);
  const [subtitleState, setSubtitleState] = useState<ActionState>(IDLE_ACTION);
  const [renderState, setRenderState] = useState<ActionState>(IDLE_ACTION);
  const [clearState, setClearState] = useState<ActionState>(IDLE_ACTION);

  const {
    capabilities,
    error: capabilityError,
    loading: capabilityLoading,
    updatedAt: capabilityUpdatedAt,
    refresh: refreshCapabilities,
  } = useCapabilities(5000);

  // ---- 任务列表 ---------------------------------------------------------

  const loadTasks = useCallback(async (silent = false) => {
    if (!silent) setTasksLoading(true);
    try {
      const list = await api.listTasks();
      setTasks(list);
      setTasksError(null);
      setSelectedId((current) =>
        current && list.some((task) => task.id === current) ? current : (list[0]?.id ?? null),
      );
    } catch (cause) {
      setTasksError(describeError(cause, "任务列表加载失败"));
    } finally {
      setTasksLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadTasks();
    const timer = window.setInterval(() => void loadTasks(true), TASK_POLL_MS);
    return () => window.clearInterval(timer);
  }, [loadTasks]);

  const selectedTask = useMemo(
    () => tasks.find((task) => task.id === selectedId) ?? null,
    [tasks, selectedId],
  );

  const applyTaskUpdate = useCallback((updated: TaskResponse) => {
    setTasks((prev) =>
      prev.some((task) => task.id === updated.id)
        ? prev.map((task) => (task.id === updated.id ? updated : task))
        : [updated, ...prev],
    );
  }, []);

  // SSE 终态事件到达后立即刷新任务列表，避免等待下一次轮询。
  const handleMonitorEvent = useCallback(
    (event: TaskEvent) => {
      if (event.type === "completed" || event.type === "failed") {
        void loadTasks(true);
      }
    },
    [loadTasks],
  );

  const monitor = useTaskMonitor(selectedId, handleMonitorEvent);

  // ---- 草稿同步（仅在用户未编辑时跟随服务端）---------------------------

  useEffect(() => {
    if (!selectedTask) return;
    const id = selectedTask.id;
    if (!dirtyRef.current.recipe.has(id)) {
      setRecipeDrafts((prev) =>
        prev[id]
          ? prev
          : { ...prev, [id]: normalizeRecipe(selectedTask.recipe) },
      );
    }
    if (!dirtyRef.current.subtitles.has(id)) {
      setSubtitleDrafts((prev) =>
        prev[id]
          ? prev
          : {
              ...prev,
              [id]: selectedTask.subtitles.map((item) => ({ ...item })),
            },
      );
    }
  }, [selectedTask]);

  const recipe = useMemo(() => {
    if (!selectedTask) return null;
    return recipeDrafts[selectedTask.id] ?? normalizeRecipe(selectedTask.recipe);
  }, [selectedTask, recipeDrafts]);

  const subtitles = useMemo(() => {
    if (!selectedTask) return [];
    return subtitleDrafts[selectedTask.id] ?? selectedTask.subtitles;
  }, [selectedTask, subtitleDrafts]);

  // ---- 编辑回调 ---------------------------------------------------------

  const handleRecipeChange = useCallback(
    (next: RemixRecipe) => {
      if (!selectedTask) return;
      dirtyRef.current.recipe.add(selectedTask.id);
      setRecipeDrafts((prev) => ({ ...prev, [selectedTask.id]: next }));
    },
    [selectedTask],
  );

  const handleSubtitlesChange = useCallback(
    (next: SubtitleItem[]) => {
      if (!selectedTask) return;
      dirtyRef.current.subtitles.add(selectedTask.id);
      setSubtitleDrafts((prev) => ({ ...prev, [selectedTask.id]: next }));
    },
    [selectedTask],
  );

  // ---- 异步动作 ---------------------------------------------------------

  const handleCreateTask = useCallback(
    async (payload: TaskCreate) => {
      try {
        const created = await api.createTask(payload);
        setTasks((prev) => [created, ...prev]);
        setSelectedId(created.id);
        setTasksError(null);
      } catch (cause) {
        throw new Error(describeError(cause, "任务创建失败"));
      }
    },
    [],
  );

  const handleRetry = useCallback(async () => {
    if (!selectedTask) return;
    setRetryPending(true);
    try {
      const updated = await api.retryTask(selectedTask.id);
      applyTaskUpdate(updated);
      monitor.reconnect();
      void loadTasks(true);
    } catch (cause) {
      setTasksError(describeError(cause, "断点重试失败"));
    } finally {
      setRetryPending(false);
    }
  }, [selectedTask, applyTaskUpdate, monitor, loadTasks]);

  const handleSaveRecipe = useCallback(async () => {
    if (!selectedTask || !recipe) return;
    setRecipeState(pendingAction("正在保存配方…"));
    try {
      const updated = await api.saveRecipe(selectedTask.id, recipe);
      dirtyRef.current.recipe.delete(selectedTask.id);
      applyTaskUpdate(updated);
      setRecipeState(successAction("配方已保存"));
    } catch (cause) {
      setRecipeState(
        errorAction(describeError(cause, "配方保存失败（PUT /api/tasks/{id}/recipe）")),
      );
    }
  }, [selectedTask, recipe, applyTaskUpdate]);

  const handleSaveSubtitles = useCallback(async () => {
    if (!selectedTask) return;
    setSubtitleState(pendingAction("正在保存字幕…"));
    try {
      const updated = await api.saveSubtitles(selectedTask.id, subtitles);
      dirtyRef.current.subtitles.delete(selectedTask.id);
      applyTaskUpdate(updated);
      setSubtitleState(successAction("字幕已保存"));
    } catch (cause) {
      setSubtitleState(
        errorAction(describeError(cause, "字幕保存失败（PUT /api/tasks/{id}/subtitles）")),
      );
    }
  }, [selectedTask, subtitles, applyTaskUpdate]);

  const handleRender = useCallback(async () => {
    if (!selectedTask) return;
    setRenderState(pendingAction("正在提交 1080p 渲染…"));
    try {
      const updated = await api.renderTask(selectedTask.id);
      applyTaskUpdate(updated);
      setRenderState(successAction("渲染任务已提交"));
    } catch (cause) {
      setRenderState(
        errorAction(describeError(cause, "渲染提交失败（POST /api/tasks/{id}/render）")),
      );
    }
  }, [selectedTask, applyTaskUpdate]);

  const handleClearCache = useCallback(async () => {
    if (!selectedTask) return;
    setClearState(pendingAction("正在清理缓存…"));
    try {
      const result = await api.clearCache(selectedTask.id);
      applyTaskUpdate({ ...selectedTask, workdir: selectedTask.workdir });
      setClearState(
        successAction(
          `已释放 ${(result.freed_bytes / 1024 ** 3).toFixed(2)} GB，保留 ${result.kept}`,
        ),
      );
      void loadTasks(true);
    } catch (cause) {
      setClearState(
        errorAction(describeError(cause, "缓存清理失败（DELETE /api/tasks/{id}/cache）")),
      );
    }
  }, [selectedTask, applyTaskUpdate, loadTasks]);

  // ---- 渲染 -------------------------------------------------------------

  return (
    <div className="flex h-full min-h-0 flex-col bg-zinc-950">
      <TopBar
        capabilities={capabilities}
        error={capabilityError}
        updatedAt={capabilityUpdatedAt}
        onRefresh={() => void refreshCapabilities()}
        onNewTask={() => setDialogOpen(true)}
      />

      {tasksError ? (
        <div className="flex items-center gap-2 border-b border-rose-900/60 bg-rose-950/40 px-4 py-2 text-xs text-rose-300">
          <CircleAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate">{tasksError}</span>
          <button type="button" onClick={() => void loadTasks()} className="studio-btn px-2 py-1 text-xs">
            重新连接
          </button>
        </div>
      ) : null}

      <div className="flex min-h-0 flex-1">
        <TaskSidebar
          tasks={tasks}
          selectedId={selectedId}
          onSelect={setSelectedId}
          onRefresh={() => void loadTasks()}
          loading={tasksLoading || capabilityLoading}
        />

        <main className="min-w-0 flex-1 bg-zinc-950">
          {selectedTask && recipe ? (
            <TaskDetail
              task={selectedTask}
              monitor={monitor}
              recipe={recipe}
              onRecipeChange={handleRecipeChange}
              subtitles={subtitles}
              onSubtitlesChange={handleSubtitlesChange}
              actions={{
                retry: { run: () => void handleRetry(), pending: retryPending },
                saveRecipe: {
                  run: () => void handleSaveRecipe(),
                  pending: recipeState.status === "pending",
                  state: recipeState,
                },
                saveSubtitles: {
                  run: () => void handleSaveSubtitles(),
                  pending: subtitleState.status === "pending",
                  state: subtitleState,
                },
                render: {
                  run: () => void handleRender(),
                  pending: renderState.status === "pending",
                  state: renderState,
                },
                clearCache: {
                  run: () => void handleClearCache(),
                  pending: clearState.status === "pending",
                  state: clearState,
                },
              }}
            />
          ) : (
            <div className="flex h-full flex-col items-center justify-center gap-3 text-zinc-600">
              <Film className="h-10 w-10" aria-hidden="true" />
              <p className="text-sm">
                {tasksLoading ? "正在加载任务列表…" : "暂无任务，点击右上角「新建任务」开始。"}
              </p>
              <button
                type="button"
                onClick={() => setDialogOpen(true)}
                className="studio-btn-primary"
              >
                新建任务
              </button>
            </div>
          )}
        </main>
      </div>

      <NewTaskDialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        onSubmit={handleCreateTask}
      />
    </div>
  );
}
