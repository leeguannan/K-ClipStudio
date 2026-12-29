/**
 * 任务详情工作区：五个标签页共享同一份任务上下文。
 *
 * - 实时监控：阶段推进 + 进度条 + 终端日志（StageMonitor / LogConsole）
 * - 片头片尾剪裁：TrimEditor（人工关卡 AWAITING_TRIM，裁掉片头/片尾广告）
 * - 二创配方：RemixStudio（所见即所得预览 + 保存配方）
 * - 解说脚本：NarrationEditor（仅 AI 解说混剪模式出现，位于字幕校对之前）
 * - 字幕校对：SubtitleEditor（原文对照 + 1080p 渲染触发）
 * - 成片导出：ExportPanel（在线预览 / 下载 MP4 / 清理缓存）
 */

import { useEffect, useMemo, useRef, useState } from "react";
import {
  Captions,
  Clapperboard,
  MonitorPlay,
  Rocket,
  Scissors,
  Wand2,
} from "lucide-react";

import { ExportPanel } from "./ExportPanel";
import { LogConsole } from "./LogConsole";
import { NarrationEditor } from "./NarrationEditor";
import { RemixStudio } from "./RemixStudio";
import { StageMonitor } from "./StageMonitor";
import { SubtitleEditor } from "./SubtitleEditor";
import { TrimEditor } from "./TrimEditor";
import type { TaskMonitor } from "../hooks/useTaskMonitor";
import type {
  NarrationSegment,
  PublishMeta,
  RemixRecipe,
  SubtitleItem,
  TaskResponse,
  TTSVoiceOption,
} from "../types/api";
import type { ActionState } from "../types/ui";

export interface TaskDetailProps {
  task: TaskResponse;
  monitor: TaskMonitor;
  recipe: RemixRecipe;
  onRecipeChange: (next: RemixRecipe) => void;
  subtitles: SubtitleItem[];
  onSubtitlesChange: (next: SubtitleItem[]) => void;
  /** 解说分镜草稿（仅 AI 解说混剪模式使用）。 */
  narrationSegments: NarrationSegment[];
  onNarrationChange: (next: NarrationSegment[]) => void;
  /** 后端下发的解说音色目录。 */
  voices: TTSVoiceOption[];
  /** 百炼是否已配置 API Key。 */
  ttsConfigured: boolean;
  actions: {
    retry: { run: () => void; pending: boolean };
    /** 带登录态断点重试：提交登录态后重跑失败阶段。 */
    retryWithLogin: { run: (login: string) => void; pending: boolean };
    saveRecipe: { run: () => void; pending: boolean; state: ActionState };
    saveSubtitles: { run: () => void; pending: boolean; state: ActionState };
    saveNarration: {
      run: (ttsVoice: string) => void;
      pending: boolean;
      state: ActionState;
    };
    render: { run: () => void; pending: boolean; state: ActionState };
    clearCache: { run: () => void; pending: boolean; state: ActionState };
    /** 重新生成发布文案（标题/简介/标签）。 */
    generatePublishMeta: { run: () => void; pending: boolean; state: ActionState };
    /** 保存人工微调后的发布文案。 */
    savePublishMeta: {
      run: (next: PublishMeta) => void;
      pending: boolean;
      state: ActionState;
    };
    trim: {
      run: (body: { skip?: boolean; start?: number | null; end?: number | null }) => void;
      pending: boolean;
      state: ActionState;
    };
  };
}

type TabKey = "monitor" | "trim" | "recipe" | "narration" | "subtitles" | "export";

const TABS: { key: TabKey; label: string; icon: typeof MonitorPlay }[] = [
  { key: "monitor", label: "实时监控", icon: MonitorPlay },
  { key: "trim", label: "片头片尾剪裁", icon: Scissors },
  { key: "recipe", label: "二创配方", icon: Clapperboard },
  { key: "narration", label: "解说脚本", icon: Wand2 },
  { key: "subtitles", label: "字幕校对", icon: Captions },
  { key: "export", label: "成片导出", icon: Rocket },
];

export function TaskDetail({
  task,
  monitor,
  recipe,
  onRecipeChange,
  subtitles,
  onSubtitlesChange,
  narrationSegments,
  onNarrationChange,
  voices,
  ttsConfigured,
  actions,
}: TaskDetailProps) {
  const [tab, setTab] = useState<TabKey>("monitor");
  /** 是否 AI 解说混剪模式：只有该模式才挂「解说脚本」页。 */
  const isNarrationMode = task.creation_mode === "narration";

  /** 当前可见的标签页：字幕精翻模式隐藏「解说脚本」。 */
  const visibleTabs = useMemo(
    () => TABS.filter((item) => item.key !== "narration" || isNarrationMode),
    [isNarrationMode],
  );

  // 切换任务时回到监控页；进入人工剪裁关卡时自动切到剪裁页。
  // 两个维度都要覆盖：任务 ID 切换（可能切到另一个待剪裁任务）与状态流转。
  const wasTrimmingRef = useRef(false);
  const lastTaskIdRef = useRef(task.id);
  useEffect(() => {
    const taskChanged = lastTaskIdRef.current !== task.id;
    lastTaskIdRef.current = task.id;
    if (task.status === "AWAITING_TRIM") {
      wasTrimmingRef.current = true;
      setTab("trim");
      return;
    }
    // 解说混剪任务进入人工复核关卡时，优先停在「解说脚本」页引导用户审稿。
    if (task.status === "AWAITING_REVIEW" && isNarrationMode) {
      setTab("narration");
      return;
    }
    // 提交剪裁（或跳过全片）后回到监控页，继续观看听译进度。
    if (wasTrimmingRef.current || taskChanged) {
      wasTrimmingRef.current = false;
      setTab("monitor");
    }
  }, [task.id, task.status, isNarrationMode]);

  // 渲染开始后自动切到「实时监控」页：用户点完「确认并开始 1080p 渲染」通常还
  // 停在字幕校对页，只有切过去才能立刻看到渲染中的阶段、进度与事件流状态。
  const lastStatusRef = useRef(task.status);
  useEffect(() => {
    const previous = lastStatusRef.current;
    lastStatusRef.current = task.status;
    if (task.status === "RENDERING" && previous !== "RENDERING" && tab !== "monitor") {
      setTab("monitor");
    }
  }, [task.status, tab]);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <nav className="flex shrink-0 items-center gap-1 border-b border-zinc-800 px-4 py-2">
        {visibleTabs.map(({ key, label, icon: Icon }) => (
          <button
            key={key}
            type="button"
            onClick={() => setTab(key)}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
              tab === key
                ? "bg-brand-300/15 text-brand-200"
                : "text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-200"
            }`}
          >
            <Icon className="h-3.5 w-3.5" aria-hidden="true" />
            {label}
          </button>
        ))}
      </nav>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">
        {(task.translation_warning ?? "").trim() ? (
          <div
            role="alert"
            className="mb-4 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-200"
          >
            {task.translation_warning}
          </div>
        ) : null}
        {tab === "monitor" ? (
          <div className="flex min-h-full flex-col gap-4">
            <StageMonitor
              task={task}
              liveStage={monitor.stage}
              liveProgress={monitor.liveProgress}
              connection={monitor.state}
              lastEventAt={monitor.lastEventAt}
              eventSeq={monitor.lastSeq}
              serverTerminal={monitor.taskState?.terminal ?? false}
              onRetry={actions.retry.run}
              onRetryWithLogin={actions.retryWithLogin.run}
              retrying={actions.retry.pending}
              onReconnect={monitor.reconnect}
            />
            <div className="flex min-h-[280px] flex-1 flex-col">
              <LogConsole events={monitor.events} onClear={monitor.clearEvents} />
            </div>
          </div>
        ) : null}

        {tab === "trim" ? (
          <TrimEditor
            task={task}
            onSubmit={actions.trim.run}
            pending={actions.trim.pending}
            state={actions.trim.state}
          />
        ) : null}

        {tab === "recipe" ? (
          <RemixStudio
            taskId={task.id}
            recipe={recipe}
            onRecipeChange={onRecipeChange}
            onSave={actions.saveRecipe.run}
            saving={actions.saveRecipe.pending}
            saveState={actions.saveRecipe.state}
            previewProgress={monitor.liveProgress ?? undefined}
          />
        ) : null}

        {tab === "narration" && isNarrationMode ? (
          <NarrationEditor
            taskId={task.id}
            task={task}
            segments={narrationSegments}
            onSegmentsChange={onNarrationChange}
            onSave={actions.saveNarration.run}
            saving={actions.saveNarration.pending}
            saveState={actions.saveNarration.state}
            onRender={actions.render.run}
            rendering={actions.render.pending}
            renderState={actions.render.state}
            voices={voices}
            ttsConfigured={ttsConfigured}
          />
        ) : null}

        {tab === "subtitles" ? (
          <SubtitleEditor
            taskId={task.id}
            subtitles={subtitles}
            onSubtitlesChange={onSubtitlesChange}
            onSave={actions.saveSubtitles.run}
            saving={actions.saveSubtitles.pending}
            saveState={actions.saveSubtitles.state}
            onRender={actions.render.run}
            rendering={actions.render.pending}
            renderState={actions.render.state}
            subtitleStyle={recipe.subtitle_style}
            outputPreset={recipe.output_preset}
            exportMeta={{
              title: task.title ?? undefined,
              sourceUrl: task.source_url,
              sourceLanguage: task.source_language,
              demucsEnabled: task.demucs_enabled,
            }}
          />
        ) : null}

        {tab === "export" ? (
          <ExportPanel
            task={task}
            onClearCache={actions.clearCache.run}
            clearing={actions.clearCache.pending}
            clearState={actions.clearCache.state}
            onGeneratePublishMeta={actions.generatePublishMeta.run}
            onSavePublishMeta={actions.savePublishMeta.run}
            generatingPublishMeta={actions.generatePublishMeta.pending}
            publishMetaState={actions.generatePublishMeta.state}
            savingPublishMeta={actions.savePublishMeta.pending}
            publishMetaSaveState={actions.savePublishMeta.state}
          />
        ) : null}
      </div>
    </div>
  );
}
