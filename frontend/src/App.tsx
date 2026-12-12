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
import { CircleAlert, CircleCheck, Film } from "lucide-react";

import { ApiError, api } from "./api/client";
import { DeleteTaskDialog } from "./components/DeleteTaskDialog";
import { NewTaskDialog } from "./components/NewTaskDialog";
import { TaskDetail } from "./components/TaskDetail";
import { TaskSidebar } from "./components/TaskSidebar";
import { TopBar } from "./components/TopBar";
import { useCapabilities } from "./hooks/useCapabilities";
import { useTaskMonitor } from "./hooks/useTaskMonitor";
import { normalizeRecipe } from "./lib/recipe";
import { formatBytes } from "./lib/format";
import type {
  NarrationSegment,
  PublishMeta,
  RemixRecipe,
  SubtitleItem,
  TaskCreate,
  TaskEvent,
  TaskResponse,
} from "./types/api";
import {
  IDLE_ACTION,
  actionFeedbackClass,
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

/** 侧栏折叠状态的 localStorage 键。 */
const SIDEBAR_COLLAPSED_KEY = "kclip.sidebarCollapsed";

/** 读取侧栏折叠偏好；localStorage 不可用（隐私模式 / 配额满）时回退为展开态。 */
function readSidebarCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "true";
  } catch {
    return false;
  }
}

export default function App() {
  const [tasks, setTasks] = useState<TaskResponse[]>([]);
  const [tasksLoading, setTasksLoading] = useState(true);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  /** 待删除任务（非 null 时弹出二次确认弹窗）。 */
  const [deleteTarget, setDeleteTarget] = useState<TaskResponse | null>(null);
  /** 左侧任务列表是否收起（窄条态），偏好写入 localStorage 跨刷新保持。 */
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(readSidebarCollapsed);

  const toggleSidebarCollapsed = useCallback(() => {
    setSidebarCollapsed((current) => {
      const next = !current;
      try {
        window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, String(next));
      } catch {
        // 隐私模式等场景写不进去：折叠本身仍可用，只是不持久化。
      }
      return next;
    });
  }, []);

  // 配方 / 字幕 / 解说草稿按 taskId 隔离，避免任务列表轮询覆盖用户未保存的编辑。
  const [recipeDrafts, setRecipeDrafts] = useState<Record<string, RemixRecipe>>({});
  const [subtitleDrafts, setSubtitleDrafts] = useState<Record<string, SubtitleItem[]>>({});
  const [narrationDrafts, setNarrationDrafts] = useState<
    Record<string, NarrationSegment[]>
  >({});
  const dirtyRef = useRef<{
    recipe: Set<string>;
    subtitles: Set<string>;
    narration: Set<string>;
  }>({
    recipe: new Set<string>(),
    subtitles: new Set<string>(),
    narration: new Set<string>(),
  });

  /** 断点重试的状态机：pending 用于按钮禁用，success/error 用于顶部反馈条。 */
  const [retryState, setRetryState] = useState<ActionState>(IDLE_ACTION);
  const retryPending = retryState.status === "pending";
  const [recipeState, setRecipeState] = useState<ActionState>(IDLE_ACTION);
  const [subtitleState, setSubtitleState] = useState<ActionState>(IDLE_ACTION);
  const [narrationState, setNarrationState] = useState<ActionState>(IDLE_ACTION);
  const [renderState, setRenderState] = useState<ActionState>(IDLE_ACTION);
  const [clearState, setClearState] = useState<ActionState>(IDLE_ACTION);
  /** 发布文案：生成与保存分开反馈，避免「正在生成…」被保存结果覆盖。 */
  const [publishMetaState, setPublishMetaState] =
    useState<ActionState>(IDLE_ACTION);
  const [publishMetaSaveState, setPublishMetaSaveState] =
    useState<ActionState>(IDLE_ACTION);
  const [trimState, setTrimState] = useState<ActionState>(IDLE_ACTION);
  /** 删除任务的结果提示（成功或失败）。 */
  const [deleteNotice, setDeleteNotice] = useState<{
    kind: "success" | "error";
    text: string;
  } | null>(null);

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

  // SSE 阶段切换与终态事件到达后立即刷新任务列表，避免等待下一次轮询。
  // stage_change 必须即时刷新：进入 AWAITING_REVIEW 的那一刻后端才写入字幕与
  // proxy_path，若只等 3s 轮询，字幕面板会白等一轮，甚至错过首次数据。
  const handleMonitorEvent = useCallback(
    (event: TaskEvent) => {
      if (
        event.type === "stage_change" ||
        event.type === "completed" ||
        event.type === "failed"
      ) {
        void loadTasks(true);
      }
      // 终态到达后「正在渲染…」的提示条已经过时，收起来避免误导。
      if (event.type === "completed" || event.type === "failed") {
        setRenderState(IDLE_ACTION);
      }
    },
    [loadTasks],
  );

  const monitor = useTaskMonitor(selectedId, handleMonitorEvent);

  // ---- 草稿同步（仅用户编辑过才保留草稿，否则一律以服务端为准）-----------
  //
  // 初版在「未编辑」时也会写入 recipeDrafts / subtitleDrafts，读取侧再用
  // `prev[id] ? prev : ...` 判断草稿是否已存在。空数组 [] 与任意对象都是 truthy，
  // 任务刚创建时落下的 [] 会永久占住草稿位：后端翻译完成返回的新字幕再也进不来
  // （recipeDrafts 同理，服务端更新配方也永远看不见）。
  // 现改为：草稿只在 handleRecipeChange / handleSubtitlesChange 里产生；
  // 未编辑时删除草稿键，读取侧回落到 selectedTask.subtitles / normalizeRecipe(
  // selectedTask.recipe) 这两个服务端真值；保存成功后同样丢弃草稿并清 dirty 标记。

  /** 丢弃某任务的配方草稿：删除草稿键并清掉 dirty 标记。 */
  const discardRecipeDraft = useCallback((id: string) => {
    dirtyRef.current.recipe.delete(id);
    setRecipeDrafts((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }, []);

  /** 丢弃某任务的字幕草稿：删除草稿键并清掉 dirty 标记。 */
  const discardSubtitleDraft = useCallback((id: string) => {
    dirtyRef.current.subtitles.delete(id);
    setSubtitleDrafts((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }, []);

  /** 丢弃某任务的解说草稿：删除草稿键并清掉 dirty 标记。 */
  const discardNarrationDraft = useCallback((id: string) => {
    dirtyRef.current.narration.delete(id);
    setNarrationDrafts((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }, []);

  useEffect(() => {
    if (!selectedTask) return;
    const id = selectedTask.id;
    // 用户没动过这个任务 → 草稿键必须清掉，否则旧值（尤其是空数组）会永久占位。
    if (!dirtyRef.current.recipe.has(id)) discardRecipeDraft(id);
    if (!dirtyRef.current.subtitles.has(id)) discardSubtitleDraft(id);
    if (!dirtyRef.current.narration.has(id)) discardNarrationDraft(id);
  }, [selectedTask, discardRecipeDraft, discardSubtitleDraft, discardNarrationDraft]);

  const recipe = useMemo(() => {
    if (!selectedTask) return null;
    return recipeDrafts[selectedTask.id] ?? normalizeRecipe(selectedTask.recipe);
  }, [selectedTask, recipeDrafts]);

  const subtitles = useMemo(() => {
    if (!selectedTask) return [];
    return subtitleDrafts[selectedTask.id] ?? selectedTask.subtitles;
  }, [selectedTask, subtitleDrafts]);

  const narrationSegments = useMemo(() => {
    if (!selectedTask) return [];
    return narrationDrafts[selectedTask.id] ?? selectedTask.narration_segments ?? [];
  }, [selectedTask, narrationDrafts]);

  /** 解说音色目录与百炼接入状态：后端 capabilities 直接下发，前端不写死音色表。 */
  const ttsVoices = useMemo(
    () => capabilities?.cloud_llm?.tts_voices ?? [],
    [capabilities],
  );
  const ttsConfigured = capabilities?.cloud_llm?.configured === true;
  /**
   * demucs 人声分离默认开关：由服务端 KCLIP_DEFAULT_DEMUCS 决定。
   *
   * `null` 表示 capabilities 还没取回，此时建任务会省略该字段，让服务端定。
   */
  const demucsDefault = capabilities?.demucs?.default_enabled ?? null;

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

  const handleNarrationChange = useCallback(
    (next: NarrationSegment[]) => {
      if (!selectedTask) return;
      dirtyRef.current.narration.add(selectedTask.id);
      setNarrationDrafts((prev) => ({ ...prev, [selectedTask.id]: next }));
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
    // 新动作开始前清掉上一条反馈（渲染提示条已过时）。
    setRenderState(IDLE_ACTION);
    setRetryState(pendingAction("正在断点重试…"));
    try {
      const updated = await api.retryTask(selectedTask.id);
      applyTaskUpdate(updated);
      // 上一轮的 failed 终态事件已经让服务端结束了 SSE，重连时游标跨过该终态
      // （见 useTaskMonitor 的 terminalSeqRef），新一轮事件才能实时到达。
      monitor.reconnect();
      void loadTasks(true);
      setRetryState(successAction("断点重试已提交，任务已重新开始"));
    } catch (cause) {
      setRetryState(errorAction(describeError(cause, "断点重试失败")));
    }
  }, [selectedTask, applyTaskUpdate, monitor, loadTasks]);

  /**
   * 带登录态的断点重试：先把登录态提交给后端（后端落库并从失败阶段续跑）。
   *
   * 用于下载阶段的反爬拦截——补上 cookies.txt 路径或浏览器规格即可续跑，
   * 已完成阶段的产物直接复用。
   */
  const handleRetryWithLogin = useCallback(
    async (login: string) => {
      if (!selectedTask) return;
      setRenderState(IDLE_ACTION);
      setRetryState(pendingAction("正在带登录态断点重试…"));
      try {
        const updated = await api.retryTask(selectedTask.id, login);
        applyTaskUpdate(updated);
        monitor.reconnect();
        void loadTasks(true);
        setRetryState(successAction("带登录态断点重试已提交，任务已重新开始"));
      } catch (cause) {
        setRetryState(errorAction(describeError(cause, "带登录态断点重试失败")));
      }
    },
    [selectedTask, applyTaskUpdate, monitor, loadTasks],
  );

  const handleSaveRecipe = useCallback(async () => {
    if (!selectedTask || !recipe) return;
    setRecipeState(pendingAction("正在保存配方…"));
    try {
      const updated = await api.saveRecipe(selectedTask.id, recipe);
      // 保存成功即丢弃草稿：读取侧回落到服务端真值，草稿与服务端不再分叉。
      discardRecipeDraft(selectedTask.id);
      applyTaskUpdate(updated);
      setRecipeState(successAction("配方已保存"));
    } catch (cause) {
      setRecipeState(
        errorAction(describeError(cause, "配方保存失败（PUT /api/tasks/{id}/recipe）")),
      );
    }
  }, [selectedTask, recipe, applyTaskUpdate, discardRecipeDraft]);

  const handleSaveSubtitles = useCallback(async () => {
    if (!selectedTask) return;
    setSubtitleState(pendingAction("正在保存字幕…"));
    try {
      const updated = await api.saveSubtitles(selectedTask.id, subtitles);
      // 保存成功即丢弃草稿：读取侧回落到服务端真值，草稿与服务端不再分叉。
      discardSubtitleDraft(selectedTask.id);
      applyTaskUpdate(updated);
      setSubtitleState(successAction("字幕已保存"));
    } catch (cause) {
      setSubtitleState(
        errorAction(describeError(cause, "字幕保存失败（PUT /api/tasks/{id}/subtitles）")),
      );
    }
  }, [selectedTask, subtitles, applyTaskUpdate, discardSubtitleDraft]);

  const handleSaveNarration = useCallback(async (ttsVoice: string) => {
    if (!selectedTask) return;
    setNarrationState(pendingAction("正在保存解说脚本…"));
    try {
      const updated = await api.updateNarration(selectedTask.id, {
        segments: narrationSegments,
        // 音色与分镜脚本一并落库：避免「在解说页换了音色但后端仍是旧音色」。
        tts_voice: ttsVoice,
      });
      // 保存成功即丢弃草稿：读取侧回落到服务端真值，草稿与服务端不再分叉。
      discardNarrationDraft(selectedTask.id);
      applyTaskUpdate(updated);
      setNarrationState(successAction("解说脚本已保存"));
    } catch (cause) {
      setNarrationState(
        errorAction(
          describeError(cause, "解说脚本保存失败（PUT /api/tasks/{id}/narration）"),
        ),
      );
    }
  }, [selectedTask, narrationSegments, applyTaskUpdate, discardNarrationDraft]);

  const handleRender = useCallback(async () => {
    if (!selectedTask) return;
    setRetryState(IDLE_ACTION);
    setRenderState(pendingAction("正在提交 1080p 渲染…"));
    try {
      const updated = await api.renderTask(selectedTask.id);
      applyTaskUpdate(updated);
      setRenderState(successAction("渲染任务已提交，正在渲染…"));
      // 关键：渲染提交后必须重建事件流。
      // 服务端在终态事件后结束 SSE，前端连接可能已停在"事件流已结束"，
      // 不重建就收不到渲染期间的 stage_change / progress —— 页面表现为
      // 「点了确认并开始渲染，却没有任何提示和进度反馈」。
      monitor.reconnect();
      void loadTasks(true);
    } catch (cause) {
      setRenderState(
        errorAction(describeError(cause, "渲染提交失败（POST /api/tasks/{id}/render）")),
      );
    }
  }, [selectedTask, applyTaskUpdate, monitor, loadTasks]);

  const handleClearCache = useCallback(async () => {
    if (!selectedTask) return;
    setClearState(pendingAction("正在清理缓存…"));
    try {
      const result = await api.clearCache(selectedTask.id);
      // 后端 clear_cache 已把 source_path / proxy_path 置空（原始大视频与代理流
      // 文件已被删除），这里同步乐观更新，避免面板继续指向不存在的缓存文件。
      applyTaskUpdate({ ...selectedTask, source_path: null, proxy_path: null });
      setClearState(
        successAction(
          `已释放 ${formatBytes(result.freed_bytes)}，保留 ${result.kept}`,
        ),
      );
      void loadTasks(true);
    } catch (cause) {
      setClearState(
        errorAction(describeError(cause, "缓存清理失败（DELETE /api/tasks/{id}/cache）")),
      );
    }
  }, [selectedTask, applyTaskUpdate, loadTasks]);

  const handleGeneratePublishMeta = useCallback(async () => {
    if (!selectedTask) return;
    setPublishMetaState(pendingAction("正在生成发布文案…"));
    try {
      const updated = await api.generatePublishMeta(selectedTask.id);
      applyTaskUpdate(updated);
      const meta = updated.publish_meta;
      setPublishMetaState(
        successAction(
          `发布文案已生成（${meta?.titles.length ?? 0} 条标题 / ` +
            `${meta?.tags.length ?? 0} 个标签）`,
        ),
      );
    } catch (cause) {
      setPublishMetaState(
        errorAction(
          describeError(
            cause,
            "发布文案生成失败（POST /api/tasks/{id}/publish-meta）",
          ),
        ),
      );
    }
  }, [selectedTask, applyTaskUpdate]);

  const handleSavePublishMeta = useCallback(
    async (next: PublishMeta) => {
      if (!selectedTask) return;
      setPublishMetaSaveState(pendingAction("正在保存发布文案…"));
      try {
        const updated = await api.savePublishMeta(selectedTask.id, next);
        applyTaskUpdate(updated);
        setPublishMetaSaveState(successAction("发布文案已保存"));
      } catch (cause) {
        setPublishMetaSaveState(
          errorAction(
            describeError(
              cause,
              "发布文案保存失败（PUT /api/tasks/{id}/publish-meta）",
            ),
          ),
        );
      }
    },
    [selectedTask, applyTaskUpdate],
  );

  // ---- 人工剪裁关卡 -----------------------------------------------------

  const handleTrim = useCallback(
    async (body: { skip?: boolean; start?: number | null; end?: number | null }) => {
      if (!selectedTask) return;
      setTrimState(pendingAction("正在提交剪裁范围…"));
      try {
        const updated = await api.trimTask(selectedTask.id, body);
        applyTaskUpdate(updated);
        setTrimState(
          successAction(body.skip ? "已确认保留全片，进入听译" : "剪裁范围已提交，开始裁剪并进入听译"),
        );
        void loadTasks(true);
      } catch (cause) {
        setTrimState(
          errorAction(describeError(cause, "剪裁提交失败（POST /api/tasks/{id}/trim）")),
        );
      }
    },
    [selectedTask, applyTaskUpdate, loadTasks],
  );

  // ---- 删除任务 ---------------------------------------------------------

  const handleRequestDelete = useCallback((task: TaskResponse) => {
    setDeleteNotice(null);
    setDeleteTarget(task);
  }, []);

  const handleDeleteTask = useCallback(
    async (taskId: string) => {
      try {
        const result = await api.deleteTask(taskId);
        // 立即从列表移除并清理草稿，避免等下一次轮询才看到列表变化。
        setTasks((prev) => prev.filter((task) => task.id !== taskId));
        discardRecipeDraft(taskId);
        discardSubtitleDraft(taskId);
        discardNarrationDraft(taskId);
        // 若删掉的正是当前选中任务，切到列表首个任务（SSE 随 taskId 变化重建）。
        setSelectedId((current) => (current === taskId ? null : current));
        setDeleteNotice({
          kind: "success",
          text: `已删除任务，清理 ${result.removed.length} 个文件，释放 ${formatBytes(
            result.freed_bytes,
          )}`,
        });
        void loadTasks(true);
      } catch (cause) {
        // 409 = 任务正在运行；404 = 任务已被删除。两者都原样透出后端说明。
        const message =
          cause instanceof ApiError && cause.status === 409
            ? cause.detail
            : describeError(cause, "任务删除失败（DELETE /api/tasks/{id}）");
        setDeleteNotice({ kind: "error", text: message });
        throw new Error(message);
      }
    },
    [discardRecipeDraft, discardSubtitleDraft, discardNarrationDraft, loadTasks],
  );

  // ---- 渲染 -------------------------------------------------------------

  // 渲染 / 断点重试的即时反馈条。
  // 提交成功后必须马上让用户看到状态：事件流可能几秒后才推第一条 stage_change，
  // 而「点了确认并开始渲染却毫无动静」正是线上故障的表象。
  const pipelineNotice = useMemo(() => {
    if (renderState.status !== "idle") return renderState;
    if (retryState.status !== "idle") return retryState;
    return null;
  }, [renderState, retryState]);

  const dismissPipelineNotice = useCallback(() => {
    setRenderState(IDLE_ACTION);
    setRetryState(IDLE_ACTION);
  }, []);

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

      {deleteNotice ? (
        <div
          className={`flex items-center gap-2 border-b px-4 py-2 text-xs ${
            deleteNotice.kind === "success"
              ? "border-emerald-800/60 bg-emerald-950/30 text-emerald-300"
              : "border-rose-900/60 bg-rose-950/40 text-rose-300"
          }`}
          role="status"
        >
          {deleteNotice.kind === "success" ? (
            <CircleCheck className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          ) : (
            <CircleAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          )}
          <span className="min-w-0 flex-1 truncate">{deleteNotice.text}</span>
          <button
            type="button"
            onClick={() => setDeleteNotice(null)}
            className="studio-btn px-2 py-1 text-xs"
          >
            知道了
          </button>
        </div>
      ) : null}

      {pipelineNotice ? (
        <div
          className={`flex items-center gap-2 border-b px-4 py-2 text-xs ${actionFeedbackClass(
            pipelineNotice,
          )}`}
          role="status"
        >
          {pipelineNotice.status === "error" ? (
            <CircleAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          ) : (
            <CircleCheck className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          )}
          <span className="min-w-0 flex-1 truncate">{pipelineNotice.message}</span>
          {pipelineNotice.status === "pending" ? (
            <span className="shrink-0 opacity-70">处理中…</span>
          ) : (
            <button
              type="button"
              onClick={dismissPipelineNotice}
              className="studio-btn px-2 py-1 text-xs"
            >
              知道了
            </button>
          )}
        </div>
      ) : null}

      <div className="flex min-h-0 flex-1">
        <TaskSidebar
          tasks={tasks}
          selectedId={selectedId}
          onSelect={setSelectedId}
          onRefresh={() => void loadTasks()}
          onRequestDelete={handleRequestDelete}
          loading={tasksLoading || capabilityLoading}
          collapsed={sidebarCollapsed}
          onToggleCollapse={toggleSidebarCollapsed}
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
              narrationSegments={narrationSegments}
              onNarrationChange={handleNarrationChange}
              voices={ttsVoices}
              ttsConfigured={ttsConfigured}
              actions={{
                retry: { run: () => void handleRetry(), pending: retryPending },
                retryWithLogin: {
                  run: (login: string) => void handleRetryWithLogin(login),
                  pending: retryPending,
                },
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
                saveNarration: {
                  run: (ttsVoice: string) => void handleSaveNarration(ttsVoice),
                  pending: narrationState.status === "pending",
                  state: narrationState,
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
                generatePublishMeta: {
                  run: () => void handleGeneratePublishMeta(),
                  pending: publishMetaState.status === "pending",
                  state: publishMetaState,
                },
                savePublishMeta: {
                  run: (next: PublishMeta) => void handleSavePublishMeta(next),
                  pending: publishMetaSaveState.status === "pending",
                  state: publishMetaSaveState,
                },
                trim: {
                  run: (body) => void handleTrim(body),
                  pending: trimState.status === "pending",
                  state: trimState,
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
        voices={ttsVoices}
        ttsConfigured={ttsConfigured}
        demucsDefault={demucsDefault}
      />

      <DeleteTaskDialog
        task={deleteTarget}
        onClose={() => setDeleteTarget(null)}
        onConfirm={handleDeleteTask}
      />
    </div>
  );
}
