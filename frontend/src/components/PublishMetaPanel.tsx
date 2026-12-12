/**
 * 发布文案面板：标题 / 简介 / 标签 的一键复制与重刷。
 *
 * 设计要点：
 *   1. **只依赖字幕，不等成片**——文案由字幕内容生成，任务还停在
 *      `AWAITING_REVIEW` 时用户就可以先把文案拿走去做封面与首发排期。
 *   2. 老任务（`publish_meta == null`）显示「生成发布文案」，点一下补齐；
 *      已有文案时顶部给「重新生成」，用于人工校对字幕之后刷新文案。
 *   3. 复制反馈走 2 秒内联状态，**不用 `window.alert`**——弹窗会打断
 *      连续复制标题 / 简介 / 标签的操作流。
 *   4. 简介允许就地编辑：AI 文案常有小瑕疵（多余空格、语气过头），
 *      让用户改完直接保存，比逼他重生成再碰运气更省事。
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Check,
  CircleAlert,
  Copy,
  LoaderCircle,
  Pencil,
  Sparkles,
} from "lucide-react";

import { composePublishText, copyText, formatTagLine } from "../lib/clipboard";
import type { PublishMeta } from "../types/api";
import { actionFeedbackClass } from "../types/ui";
import type { ActionState } from "../types/ui";

/** 复制反馈的停留时长（毫秒）：够用户看见，又不至于闪一下就没。 */
const COPY_FEEDBACK_MS = 2000;

/** 复制目标：用于让「已复制」状态只高亮刚点的那一颗按钮。 */
type CopyTarget = "title" | "description" | "tags" | "all";

export interface PublishMetaPanelProps {
  /** 当前任务的发布文案；老任务为 null / undefined。 */
  publishMeta: PublishMeta | null | undefined;
  /** 任务是否已有字幕：没有字幕时生成按钮置灰（后端也会返回 409）。 */
  hasSubtitles: boolean;
  /** 父组件执行重新生成（`POST /api/tasks/{id}/publish-meta`）。 */
  onGenerate: () => void;
  /** 父组件执行保存（`PUT /api/tasks/{id}/publish-meta`）。 */
  onSave: (next: PublishMeta) => void;
  generating: boolean;
  generateState: ActionState;
  saving: boolean;
  saveState: ActionState;
}

export function PublishMetaPanel({
  publishMeta,
  hasSubtitles,
  onGenerate,
  onSave,
  generating,
  generateState,
  saving,
  saveState,
}: PublishMetaPanelProps) {
  /** 当前选中的标题下标；用于「一键复制全部」时取哪一条标题。 */
  const [activeTitleIndex, setActiveTitleIndex] = useState(0);
  /** 简介草稿：非 null 表示正在编辑，需要显式保存。 */
  const [descriptionDraft, setDescriptionDraft] = useState<string | null>(null);
  /** 刚才复制了什么，用于渲染 2 秒的「已复制」。 */
  const [copied, setCopied] = useState<CopyTarget | null>(null);
  /** 复制彻底失败（Clipboard API 与降级路径都没成）时的提示。 */
  const [copyFailed, setCopyFailed] = useState(false);

  const titles = useMemo(() => publishMeta?.titles ?? [], [publishMeta]);
  const tags = useMemo(() => publishMeta?.tags ?? [], [publishMeta]);
  const description = publishMeta?.description ?? "";
  const tagLine = useMemo(() => formatTagLine(tags), [tags]);

  // 换了任务 / 重新生成后，标题选中态与简介草稿都要归零，
  // 否则会拿着上一条任务的草稿去保存新任务。
  useEffect(() => {
    setActiveTitleIndex(0);
    setDescriptionDraft(null);
    setCopyFailed(false);
  }, [publishMeta]);

  // 「已复制」自动消失。
  useEffect(() => {
    if (copied === null) return;
    const timer = window.setTimeout(() => setCopied(null), COPY_FEEDBACK_MS);
    return () => window.clearTimeout(timer);
  }, [copied]);

  const flashCopy = useCallback(async (target: CopyTarget, text: string) => {
    const ok = await copyText(text);
    if (ok) {
      setCopyFailed(false);
      setCopied(target);
    } else {
      // 不用 alert：在面板里留一行提示，用户还能手动选中文本复制。
      setCopyFailed(true);
    }
  }, []);

  const handleCopyAll = useCallback(() => {
    const title = titles[activeTitleIndex] ?? titles[0] ?? "";
    void flashCopy(
      "all",
      composePublishText(title, descriptionDraft ?? description, tags),
    );
  }, [
    activeTitleIndex,
    description,
    descriptionDraft,
    flashCopy,
    tags,
    titles,
  ]);

  const handleCopyDescription = useCallback(() => {
    void flashCopy("description", descriptionDraft ?? description);
  }, [description, descriptionDraft, flashCopy]);

  const handleCopyTags = useCallback(() => {
    void flashCopy("tags", tagLine);
  }, [flashCopy, tagLine]);

  /** 保存简介草稿；标签与标题保持库里原样。 */
  const handleSaveDescription = useCallback(() => {
    if (descriptionDraft === null) return;
    onSave({
      titles,
      description: descriptionDraft.trim(),
      tags,
      generated_at: publishMeta?.generated_at ?? null,
    });
  }, [descriptionDraft, onSave, publishMeta?.generated_at, tags, titles]);

  const editingDescription = descriptionDraft !== null;
  const hasMeta = titles.length > 0 || description.length > 0 || tags.length > 0;

  return (
    <div className="studio-panel mb-3 p-3">
      <header className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-medium text-zinc-200">
          发布文案（标题 · 简介 · 标签）
        </h3>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="studio-btn"
            disabled={!hasSubtitles || generating}
            title={
              hasSubtitles
                ? "用当前已保存的字幕重新生成一套文案"
                : "该任务还没有字幕，无法生成文案"
            }
            onClick={onGenerate}
          >
            {generating ? (
              <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Sparkles className="h-4 w-4" aria-hidden="true" />
            )}
            {hasMeta ? "重新生成" : "生成发布文案"}
          </button>
          <button
            type="button"
            className="studio-btn"
            disabled={!hasMeta}
            title="把选中标题 + 简介 + 标签一次性拼好放进剪贴板"
            onClick={handleCopyAll}
          >
            {copied === "all" ? (
              <Check className="h-4 w-4 text-emerald-300" aria-hidden="true" />
            ) : (
              <Copy className="h-4 w-4" aria-hidden="true" />
            )}
            {copied === "all" ? "已复制" : "一键复制全部"}
          </button>
        </div>
      </header>

      {!hasSubtitles ? (
        <p className="mb-2 text-xs text-zinc-500">
          该任务还没有字幕。字幕生成后（或翻译完成后）即可生成发布文案。
        </p>
      ) : null}

      {generateState.status !== "idle" ? (
        <p
          className={`mb-2 rounded-md border px-2.5 py-1.5 text-xs ${actionFeedbackClass(
            generateState,
          )}`}
        >
          {generateState.message}
        </p>
      ) : null}

      {copyFailed ? (
        <p className="mb-2 flex items-start gap-1.5 rounded-md border border-amber-800/70 bg-amber-950/30 px-2.5 py-1.5 text-xs text-amber-300">
          <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          复制失败（可能是浏览器限制了剪贴板权限），请手动选中文本复制。
        </p>
      ) : null}

      {!hasMeta ? (
        <div className="rounded-lg border border-dashed border-zinc-800 px-4 py-8 text-center text-sm text-zinc-500">
          {generating ? "正在生成发布文案…" : "还没有发布文案，点上方按钮生成"}
        </div>
      ) : (
        <>
          {/* ---- 标题：单选高亮 + 逐条复制 ---- */}
          {titles.length > 0 ? (
            <div className="mb-3">
              <p className="studio-label">推荐标题（点选一条用于「一键复制全部」）</p>
              <ul className="flex flex-col gap-1.5">
                {titles.map((title, index) => {
                  const selected = index === activeTitleIndex;
                  return (
                    <li key={`${index}-${title}`} className="flex items-start gap-2">
                      <button
                        type="button"
                        onClick={() => setActiveTitleIndex(index)}
                        className={`flex-1 rounded-lg border px-2.5 py-1.5 text-left text-sm transition ${
                          selected
                            ? "border-brand-400/70 bg-brand-300/10 text-zinc-100"
                            : "border-zinc-800 bg-zinc-950/50 text-zinc-300 hover:border-zinc-700"
                        }`}
                        aria-pressed={selected}
                      >
                        <span className="mr-1.5 text-xs text-zinc-500">
                          {index + 1}
                        </span>
                        {title}
                      </button>
                      <button
                        type="button"
                        className="studio-btn shrink-0 px-2 py-1.5"
                        title="复制这条标题"
                        onClick={() =>
                          void flashCopy("title", title)
                        }
                      >
                        {copied === "title" ? (
                          <Check
                            className="h-4 w-4 text-emerald-300"
                            aria-hidden="true"
                          />
                        ) : (
                          <Copy className="h-4 w-4" aria-hidden="true" />
                        )}
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : null}

          {/* ---- 简介：可编辑 + 复制 ---- */}
          <div className="mb-3">
            <div className="mb-1 flex items-center justify-between gap-2">
              <p className="studio-label mb-0">视频简介</p>
              <div className="flex items-center gap-1.5">
                {editingDescription ? (
                  <>
                    <button
                      type="button"
                      className="studio-btn-primary px-2 py-1"
                      disabled={saving}
                      onClick={handleSaveDescription}
                    >
                      {saving ? (
                        <LoaderCircle
                          className="h-3.5 w-3.5 animate-spin"
                          aria-hidden="true"
                        />
                      ) : null}
                      保存
                    </button>
                    <button
                      type="button"
                      className="studio-btn px-2 py-1"
                      disabled={saving}
                      onClick={() => setDescriptionDraft(null)}
                    >
                      取消
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="studio-btn px-2 py-1"
                    disabled={!description}
                    onClick={() => setDescriptionDraft(description)}
                  >
                    <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                    编辑
                  </button>
                )}
                <button
                  type="button"
                  className="studio-btn px-2 py-1"
                  disabled={!description && !editingDescription}
                  title="复制简介"
                  onClick={handleCopyDescription}
                >
                  {copied === "description" ? (
                    <Check
                      className="h-3.5 w-3.5 text-emerald-300"
                      aria-hidden="true"
                    />
                  ) : (
                    <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                  )}
                </button>
              </div>
            </div>
            {editingDescription ? (
              <textarea
                className="studio-input min-h-[110px] resize-y leading-relaxed"
                value={descriptionDraft ?? ""}
                onChange={(event) => setDescriptionDraft(event.target.value)}
              />
            ) : (
              <p className="whitespace-pre-wrap rounded-lg border border-zinc-800 bg-zinc-950/50 px-2.5 py-2 text-sm leading-relaxed text-zinc-300">
                {description || "（暂无简介）"}
              </p>
            )}
            {saveState.status !== "idle" ? (
              <p
                className={`mt-1.5 rounded-md border px-2.5 py-1.5 text-xs ${actionFeedbackClass(
                  saveState,
                )}`}
              >
                {saveState.message}
              </p>
            ) : null}
          </div>

          {/* ---- 标签 ---- */}
          <div>
            <div className="mb-1 flex items-center justify-between gap-2">
              <p className="studio-label mb-0">话题标签</p>
              <button
                type="button"
                className="studio-btn px-2 py-1"
                disabled={!tagLine}
                title="复制全部标签"
                onClick={handleCopyTags}
              >
                {copied === "tags" ? (
                  <Check
                    className="h-3.5 w-3.5 text-emerald-300"
                    aria-hidden="true"
                  />
                ) : (
                  <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                )}
              </button>
            </div>
            <p className="break-words rounded-lg border border-zinc-800 bg-zinc-950/50 px-2.5 py-2 text-sm text-brand-200 [overflow-wrap:anywhere]">
              {tagLine || "（暂无标签）"}
            </p>
          </div>
        </>
      )}
    </div>
  );
}
