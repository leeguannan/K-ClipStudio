/**
 * 新建任务弹窗。
 * 提交 POST /api/tasks：source_url 必填，其余按后端 TaskCreate 契约可选。
 */

import { useEffect, useRef, useState } from "react";
import { LoaderCircle, Plus, Trash2, Volume2, VolumeX, X } from "lucide-react";

import { api } from "../api/client";
import type {
  CreationMode,
  HardsubRoiPreset,
  LoginSourceInfo,
  OutputPreset,
  RecipePreset,
  SourceLanguage,
  SubtitleSource,
  TaskCreate,
  TTSVoiceOption,
} from "../types/api";

export interface NewTaskDialogProps {
  open: boolean;
  onClose: () => void;
  /** 提交任务；失败时抛出异常，错误信息由弹窗展示。 */
  onSubmit: (payload: TaskCreate) => Promise<void>;
  /** 可选解说音色目录（后端 capabilities.tts_voices 下发）。 */
  voices?: TTSVoiceOption[];
  /** 百炼是否已配置 API Key（未配置时禁用试听）。 */
  ttsConfigured?: boolean;
  /**
   * demucs 人声分离的初始状态（服务端 `KCLIP_DEFAULT_DEMUCS` 下发）。
   *
   * 日韩重 BGM 综艺（如 SNL）片头垫音是 ASR 鬼畜幻听的主因，部署侧把默认值
   * 设为 true 时，弹窗打开就直接勾好，避免用户每次手动记得勾。
   *
   * `null` 表示 capabilities 尚未取回——此时提交会**省略** `demucs_enabled`，
   * 让服务端按 `KCLIP_DEFAULT_DEMUCS` 自行决定，而不是把前端的临时默认值
   * 当成用户的选择发出去覆盖服务端配置。
   */
  demucsDefault?: boolean | null;
}

interface GlossaryRow {
  id: number;
  key: string;
  value: string;
}

let glossarySeed = 0;

const emptyForm = (demucsDefault = false) => ({
  sourceUrl: "",
  cookiesPath: "",
  outputPreset: "portrait_1080p" as OutputPreset,
  // 原片语种：韩语默认；日语 / 自动检测交给 whisper 与百炼提示词分流。
  sourceLanguage: "ko" as SourceLanguage,
  // 制作模式：字幕精翻（默认）/ AI 解说混剪。
  creationMode: "subtitle" as CreationMode,
  // 字幕来源：asr 语音转写（默认）/ platform 平台原文轨 / ocr 画面硬字幕识字。
  subtitleSource: "asr" as SubtitleSource,
  // 画面硬字幕 OCR 的字幕区域预设（仅 subtitleSource=ocr 时生效）。
  hardsubRoi: "bottom" as HardsubRoiPreset,
  // 套用的配方方案 id；空串 = 不使用方案（默认配方，保持旧行为）。
  recipePresetId: "",
  // 解说音色：百炼 qwen3-tts-flash 预置音色。
  ttsVoice: "Vivian",
  autoPipeline: false,
  demucsEnabled: demucsDefault,
  // 习惯 1：默认开启下载后暂停剪裁去广告；全自动流水线下由后端自动跳过。
  pauseForTrim: true,
  glossary: [] as GlossaryRow[],
});

export function NewTaskDialog({
  open,
  onClose,
  onSubmit,
  voices = [],
  ttsConfigured = false,
  demucsDefault = null,
}: NewTaskDialogProps) {
  const [form, setForm] = useState(() => emptyForm(demucsDefault ?? false));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** 音色试听状态：null=未播放；"loading"=合成中；"playing"=播放中。 */
  const [previewState, setPreviewState] = useState<"loading" | "playing" | null>(null);
  /** 本机可用的浏览器登录态（登录态来源预设下拉的候选）。 */
  const [loginSources, setLoginSources] = useState<LoginSourceInfo[]>([]);
  /** 已保存的二创配方方案（有值时展示「套用配方方案」下拉）。 */
  const [recipePresets, setRecipePresets] = useState<RecipePreset[]>([]);
  const previewAudioRef = useRef<HTMLAudioElement | null>(null);
  const urlInputRef = useRef<HTMLInputElement>(null);

  // 每次打开都重置表单，避免上一次残留的源地址被误提交。
  useEffect(() => {
    if (open) {
      setForm(emptyForm(demucsDefault ?? false));
      setError(null);
      setPreviewState(null);
      window.setTimeout(() => urlInputRef.current?.focus(), 30);
    }
  }, [open, demucsDefault]);

  // 打开时拉取本机可用的浏览器登录态，供登录态来源下拉直接选用。
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    api
      .listLoginSources()
      .then((sources) => {
        if (!cancelled) setLoginSources(sources);
      })
      .catch(() => {
        // 预设拉取失败不阻断建任务：用户仍可手填 cookies.txt 路径。
        if (!cancelled) setLoginSources([]);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  // 打开时拉取已保存的配方方案，供「套用配方方案」下拉直接选用。
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    api
      .listRecipePresets()
      .then((list) => {
        if (!cancelled) setRecipePresets(list);
      })
      .catch(() => {
        // 方案拉取失败不阻断建任务：保持默认配方行为。
        if (!cancelled) setRecipePresets([]);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  // 卸载时释放试听音频的 objectURL，避免内存泄漏。
  useEffect(() => {
    return () => {
      previewAudioRef.current?.pause();
      previewAudioRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !submitting) onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, submitting, onClose]);

  if (!open) return null;

  const patch = (next: Partial<typeof form>) => setForm((prev) => ({ ...prev, ...next }));

  /** platform / ocr 都不跑语音转写，因此不提取音频、人声分离无意义。 */
  const skipAudioActive = form.subtitleSource !== "asr";

  const addGlossaryRow = () =>
    setForm((prev) => ({
      ...prev,
      glossary: [...prev.glossary, { id: ++glossarySeed, key: "", value: "" }],
    }));

  const updateGlossaryRow = (id: number, field: "key" | "value", value: string) =>
    setForm((prev) => ({
      ...prev,
      glossary: prev.glossary.map((row) =>
        row.id === id ? { ...row, [field]: value } : row,
      ),
    }));

  const removeGlossaryRow = (id: number) =>
    setForm((prev) => ({
      ...prev,
      glossary: prev.glossary.filter((row) => row.id !== id),
    }));

  // ---- 音色试听 ---------------------------------------------------------

  /** 停止当前试听播放（并释放 objectURL）。 */
  const stopPreview = () => {
    const audio = previewAudioRef.current;
    if (audio) {
      audio.pause();
      audio.currentTime = 0;
      if (audio.src.startsWith("blob:")) {
        URL.revokeObjectURL(audio.src);
      }
      audio.removeAttribute("src");
      previewAudioRef.current = null;
    }
    setPreviewState(null);
  };

  /** 合成并播放一段试听；正在播放时再次点击则停止。 */
  const handlePreviewVoice = async () => {
    if (previewState === "playing") {
      stopPreview();
      return;
    }
    setPreviewState("loading");
    setError(null);
    try {
      const blob = await api.previewTts(form.ttsVoice);
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      previewAudioRef.current = audio;
      audio.addEventListener("ended", () => stopPreview());
      audio.addEventListener("error", () => stopPreview());
      await audio.play();
      setPreviewState("playing");
    } catch (cause) {
      stopPreview();
      setError((cause as Error).message || "音色试听失败");
    }
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    const sourceUrl = form.sourceUrl.trim();
    if (!sourceUrl) {
      setError("请填写视频源 URL");
      return;
    }

    // 专有名词表：丢弃空行与半截行，只提交键值皆有的条目。
    const glossary: Record<string, string> = {};
    for (const row of form.glossary) {
      const key = row.key.trim();
      const value = row.value.trim();
      if (key && value) glossary[key] = value;
    }

    setSubmitting(true);
    setError(null);
    try {
      await onSubmit({
        source_url: sourceUrl,
        cookies_path: form.cookiesPath.trim() || null,
        output_preset: form.outputPreset,
        source_language: form.sourceLanguage,
        creation_mode: form.creationMode,
        // 兼容旧字段：仅 platform 模式为 true，其余为 false；后端会按 subtitle_source 归一化。
        use_platform_subtitles: form.subtitleSource === "platform",
        subtitle_source: form.subtitleSource,
        hardsub_roi: form.hardsubRoi,
        ...(form.recipePresetId ? { recipe_preset_id: form.recipePresetId } : {}),
        tts_voice: form.ttsVoice,
        auto_pipeline: form.autoPipeline,
        // capabilities 未取回时省略该字段，交由服务端默认值决定。
        // platform / ocr 模式不跑语音转写，显式传 false，人声分离不会生效。
        demucs_enabled: skipAudioActive
          ? false
          : demucsDefault === null
            ? undefined
            : form.demucsEnabled,
        glossary,
        // 全自动流水线开启时剪裁节点无意义，显式置 false 交给后端跳过。
        pause_for_trim: form.autoPipeline ? false : form.pauseForTrim,
      });
      onClose();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/70 p-4 backdrop-blur-sm"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !submitting) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="new-task-title"
        className="studio-panel my-8 w-full max-w-2xl border-zinc-700 bg-zinc-900 shadow-2xl shadow-black/60"
      >
        <div className="flex items-center justify-between border-b border-zinc-800 px-5 py-3.5">
          <h2 id="new-task-title" className="text-sm font-semibold text-zinc-100">
            新建二创任务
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

        <form onSubmit={handleSubmit} className="space-y-4 px-5 py-4">
          <div>
            <label className="studio-label" htmlFor="source-url">
              视频源 URL <span className="text-rose-400">*</span>
            </label>
            <input
              id="source-url"
              ref={urlInputRef}
              value={form.sourceUrl}
              onChange={(event) => patch({ sourceUrl: event.target.value })}
              placeholder="https://www.youtube.com/watch?v=..."
              className="studio-input font-mono text-xs"
              autoComplete="off"
              spellCheck={false}
            />
          </div>

          {recipePresets.length > 0 ? (
            <div>
              <label className="studio-label" htmlFor="recipe-preset-id">
                套用配方方案（可选）
              </label>
              <select
                id="recipe-preset-id"
                aria-label="套用配方方案"
                value={form.recipePresetId}
                onChange={(event) => patch({ recipePresetId: event.target.value })}
                className="studio-input text-xs"
              >
                <option value="">不使用配方方案（默认配方）</option>
                {recipePresets.map((preset) => (
                  <option key={preset.id} value={preset.id}>
                    {preset.name}
                  </option>
                ))}
              </select>
              <p className="mt-1 text-[10px] leading-relaxed text-zinc-600">
                选中方案后，初始画幅与样式以方案内配置为准。
              </p>
            </div>
          ) : null}

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="space-y-4">
              <div>
                <span className="studio-label">成片画幅</span>
                <div className="flex gap-2">
                  {(
                    [
                      { value: "portrait_1080p", label: "竖屏 1080×1920" },
                      { value: "landscape_1080p", label: "横屏 1920×1080" },
                    ] as const
                  ).map((option) => (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => patch({ outputPreset: option.value })}
                      className={`flex-1 rounded-lg border px-3 py-2 text-xs font-medium transition ${
                        form.outputPreset === option.value
                          ? "border-brand-400/70 bg-brand-300/15 text-brand-200"
                          : "border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-600"
                      }`}
                    >
                      {option.label}
                    </button>
                  ))}
                </div>
              </div>

              <div>
                <span className="studio-label">原片语种（source_language）</span>
                <div className="flex gap-2">
                  {(
                    [
                      { value: "ko", label: "韩语（ko）" },
                      { value: "ja", label: "日语（ja）" },
                      { value: "en", label: "英语（en）" },
                      { value: "auto", label: "自动检测（auto）" },
                    ] as const
                  ).map((option) => (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => patch({ sourceLanguage: option.value })}
                      className={`flex-1 rounded-lg border px-3 py-2 text-xs font-medium transition ${
                        form.sourceLanguage === option.value
                          ? "border-brand-400/70 bg-brand-300/15 text-brand-200"
                          : "border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-600"
                      }`}
                    >
                      {option.label}
                    </button>
                  ))}
                </div>
                <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                  决定转写语种与翻译提示词语境；成片始终只烧录中文字幕。
                </p>
              </div>

              <div>
                <span className="studio-label">制作模式（creation_mode）</span>
                <div className="flex gap-2">
                  {(
                    [
                      { value: "subtitle", label: "字幕精翻" },
                      { value: "narration", label: "AI 解说混剪" },
                    ] as const
                  ).map((option) => (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => patch({ creationMode: option.value })}
                      className={`flex-1 rounded-lg border px-3 py-2 text-xs font-medium transition ${
                        form.creationMode === option.value
                          ? "border-brand-400/70 bg-brand-300/15 text-brand-200"
                          : "border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-600"
                      }`}
                    >
                      {option.label}
                    </button>
                  ))}
                </div>
                <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                  {form.creationMode === "narration"
                    ? "AI 旁白概括配音 + 高光原声交替剪入，底部仍保留原片详细中文字幕。"
                    : "保留全片原声，只烧录中文字幕。"}
                </p>
              </div>

              <div>
                <span className="studio-label">字幕来源（subtitle_source）</span>
                <div className="grid grid-cols-3 gap-2" role="radiogroup" aria-label="字幕来源">
                  {(
                    [
                      { value: "asr", label: "语音转写" },
                      { value: "platform", label: "平台原文轨" },
                      { value: "ocr", label: "画面硬字幕识字" },
                    ] as const
                  ).map((option) => (
                    <button
                      key={option.value}
                      type="button"
                      role="radio"
                      aria-checked={form.subtitleSource === option.value}
                      onClick={() => patch({ subtitleSource: option.value })}
                      className={`rounded-lg border px-2 py-2 text-xs font-medium transition ${
                        form.subtitleSource === option.value
                          ? "border-brand-400/70 bg-brand-300/15 text-brand-200"
                          : "border-zinc-700 bg-zinc-900/70 text-zinc-400 hover:border-zinc-600"
                      }`}
                    >
                      {option.label}
                    </button>
                  ))}
                </div>
                <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                  {form.subtitleSource === "ocr"
                    ? "画面硬字幕识字：按所选位置裁取画面识别原文（原样抄写不翻译），跳过提音与语音转写，随后交由百炼大模型精翻。成片保留原字幕不遮挡。"
                    : form.subtitleSource === "platform"
                      ? "平台原文轨：直接拉取 YouTube 原文轨（人工原文字幕优先，不要求中文轨），跳过提音与语音转写，交由百炼大模型精翻。"
                      : "语音转写：提取 16kHz 音频做语音识别（ASR），再交由百炼大模型精翻。"}
                </p>

                {form.subtitleSource === "ocr" ? (
                  <div className="mt-2">
                    <label className="studio-label" htmlFor="hardsub-roi">
                      字幕位置（hardsub_roi）
                    </label>
                    <select
                      id="hardsub-roi"
                      aria-label="硬字幕位置"
                      value={form.hardsubRoi}
                      onChange={(event) =>
                        patch({ hardsubRoi: event.target.value as HardsubRoiPreset })
                      }
                      className="studio-input text-xs"
                    >
                      <option value="bottom">底部（72%~98%）</option>
                      <option value="lower_mid">偏中下（55%~85%）</option>
                      <option value="top">顶部（4%~28%）</option>
                      <option value="bottom_wide">底部加宽（55%~98%）</option>
                      <option value="full">全画面（0%~100%，字幕位置不固定）</option>
                    </select>
                    <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                      成片保留原字幕不遮挡；请选择画面中硬字幕所在的区域（默认底部 72%~98%；字幕带背景板/多行/位置浮动时选「底部加宽」或「全画面」）。
                    </p>
                  </div>
                ) : null}
                {form.subtitleSource === "platform" ? (
                  <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                    旧字段 use_platform_subtitles 等价于此项；subtitle 与 narration 两种制作模式均可用。
                  </p>
                ) : null}
              </div>

              {form.creationMode === "narration" ? (
                <div>
                  <span className="studio-label">解说音色（tts_voice）</span>
                  <div className="flex gap-2">
                    <select
                      value={form.ttsVoice}
                      onChange={(event) => patch({ ttsVoice: event.target.value })}
                      className="studio-input flex-1 text-xs"
                      aria-label="解说音色"
                    >
                      {(voices.length > 0
                        ? voices
                        : [{ id: "Vivian", name: "十三（女）", style: "拽萌吐槽、网感强" }]
                      ).map((voice) => (
                        <option key={voice.id} value={voice.id}>
                          {voice.name}（{voice.id}）
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      onClick={() => void handlePreviewVoice()}
                      disabled={!ttsConfigured || previewState === "loading"}
                      className="studio-btn flex items-center gap-1 whitespace-nowrap text-xs"
                      title={ttsConfigured ? "试听该音色" : "未配置百炼 API Key，暂不可试听"}
                    >
                      {previewState === "loading" ? (
                        <LoaderCircle className="h-3.5 w-3.5 animate-spin" />
                      ) : previewState === "playing" ? (
                        <VolumeX className="h-3.5 w-3.5" />
                      ) : (
                        <Volume2 className="h-3.5 w-3.5" />
                      )}
                      {previewState === "playing" ? "停止" : "试听音色"}
                    </button>
                  </div>
                  <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                    {voices.find((voice) => voice.id === form.ttsVoice)?.style ??
                      "拽萌吐槽、网感强，适合 SNL / 恋综吃瓜"}
                    {ttsConfigured ? "" : "（未配置百炼 API Key，试听不可用）"}
                  </p>
                </div>
              ) : null}
            </div>

            <div className="space-y-2">
              <span className="studio-label">流水线选项</span>
              <label className="flex cursor-pointer items-center justify-between rounded-lg border border-zinc-700 bg-zinc-900/70 px-3 py-2">
                <span className="text-xs text-zinc-300">
                  auto_pipeline
                  <span className="ml-1.5 text-[10px] text-zinc-500">全自动直出</span>
                </span>
                <input
                  type="checkbox"
                  checked={form.autoPipeline}
                  onChange={(event) => patch({ autoPipeline: event.target.checked })}
                  className="h-4 w-4 accent-[#ffd400]"
                />
              </label>
              <label
                className={`flex items-center justify-between rounded-lg border px-3 py-2 ${
                  skipAudioActive
                    ? "cursor-not-allowed border-zinc-800 bg-zinc-900/30 opacity-60"
                    : "cursor-pointer border-zinc-700 bg-zinc-900/70"
                }`}
              >
                <span className="text-xs text-zinc-300">
                  demucs_enabled
                  <span className="ml-1.5 text-[10px] text-zinc-500">强噪人声分离</span>
                </span>
                <input
                  type="checkbox"
                  checked={form.demucsEnabled && !skipAudioActive}
                  disabled={skipAudioActive}
                  onChange={(event) => patch({ demucsEnabled: event.target.checked })}
                  className="h-4 w-4 accent-[#ffd400]"
                />
              </label>
              {skipAudioActive ? (
                <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                  {form.subtitleSource === "ocr"
                    ? "画面硬字幕模式不跑语音转写，人声分离不会生效；成片保留原字幕不遮挡。"
                    : "平台原文模式不跑语音转写，人声分离不会生效。"}
                </p>
              ) : (
                <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                  长 BGM / 少量说话视频建议勾选人声分离（后端默认自动叠加 VAD 语音切片屏蔽纯音乐段）。
                </p>
              )}
              <label
                className={`flex items-center justify-between rounded-lg border px-3 py-2 ${
                  form.autoPipeline
                    ? "cursor-not-allowed border-zinc-800 bg-zinc-900/30 opacity-60"
                    : "cursor-pointer border-zinc-700 bg-zinc-900/70"
                }`}
              >
                <span className="text-xs text-zinc-300">
                  pause_for_trim
                  <span className="ml-1.5 text-[10px] text-zinc-500">
                    下载后暂停剪裁去广告（推荐）
                  </span>
                </span>
                <input
                  type="checkbox"
                  checked={form.pauseForTrim && !form.autoPipeline}
                  disabled={form.autoPipeline}
                  onChange={(event) => patch({ pauseForTrim: event.target.checked })}
                  className="h-4 w-4 accent-[#ffd400]"
                />
              </label>
              {form.autoPipeline ? (
                <p className="px-1 text-[10px] leading-relaxed text-zinc-600">
                  全自动流水线开启时将自动跳过剪裁节点，保持全自动直出语义。
                </p>
              ) : null}
            </div>
          </div>

          <div>
            <div className="mb-1 flex items-center justify-between">
              <span className="studio-label mb-0">专有名词表 glossary（原片词汇 → 中文译名）</span>
              <button
                type="button"
                onClick={addGlossaryRow}
                className="inline-flex items-center gap-1 text-xs text-brand-300 transition hover:text-brand-200"
              >
                <Plus className="h-3.5 w-3.5" />
                添加条目
              </button>
            </div>
            {form.glossary.length === 0 ? (
              <p className="rounded-lg border border-dashed border-zinc-800 px-3 py-2.5 text-xs text-zinc-600">
                可选。用于修正翻译阶段的专有名词，例如{" "}
                <span className="font-mono">예능 / ツッコミ → 综艺 / 吐槽</span>
              </p>
            ) : (
              <div className="space-y-1.5">
                {form.glossary.map((row) => (
                  <div key={row.id} className="flex items-center gap-1.5">
                    <input
                      value={row.key}
                      onChange={(event) => updateGlossaryRow(row.id, "key", event.target.value)}
                      placeholder="原片词汇"
                      className="studio-input flex-1 font-mono text-xs"
                    />
                    <span className="text-zinc-600">→</span>
                    <input
                      value={row.value}
                      onChange={(event) => updateGlossaryRow(row.id, "value", event.target.value)}
                      placeholder="中文译名"
                      className="studio-input flex-1 text-xs"
                    />
                    <button
                      type="button"
                      onClick={() => removeGlossaryRow(row.id)}
                      className="rounded p-1.5 text-zinc-600 transition hover:bg-rose-950/60 hover:text-rose-300"
                      aria-label="删除条目"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div>
            <label className="studio-label" htmlFor="cookies-path">
              登录态（可选）：cookies.txt 绝对路径或浏览器规格
            </label>
            {loginSources.length > 0 ? (
              <select
                aria-label="登录态来源预设"
                className="studio-input mb-2 text-xs"
                value=""
                onChange={(event) => {
                  if (event.target.value) patch({ cookiesPath: event.target.value });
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
              id="cookies-path"
              value={form.cookiesPath}
              onChange={(event) => patch({ cookiesPath: event.target.value })}
              placeholder="/Users/you/cookies.txt 或 chrome:/Users/you/Library/Application Support/Google/Chrome Dev"
              className="studio-input font-mono text-xs"
              autoComplete="off"
              spellCheck={false}
            />
            <p className="mt-1 text-[11px] leading-relaxed text-zinc-500">
              受限站点（如 YouTube 的机器人校验）需要登录态：可填 cookies.txt 的绝对路径，
              或形如 chrome:&lt;浏览器配置目录&gt; 的浏览器规格。
            </p>
          </div>

          {error ? (
            <p className="rounded-lg border border-rose-800/70 bg-rose-950/50 px-3 py-2 text-xs text-rose-300">
              {error}
            </p>
          ) : null}

          <div className="flex justify-end gap-2 border-t border-zinc-800 pt-3.5">
            <button type="button" onClick={onClose} className="studio-btn" disabled={submitting}>
              取消
            </button>
            <button type="submit" className="studio-btn-primary" disabled={submitting}>
              {submitting ? <LoaderCircle className="h-4 w-4 animate-spin" /> : null}
              {submitting ? "提交中" : "创建任务"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
