/**
 * 二创配方工作室（RemixStudio）。
 *
 * 组件完全受控：任何控件改动都以「不可变更新」把整份新配方回传给父组件，
 * 自身不持有任何配方副本，避免出现两份真相导致的漂移。
 * 字段名严格对齐 backend/app/schemas.py 的 RemixRecipe 契约，不得自行改名。
 */

import type { ReactNode } from "react";
import { useEffect, useRef, useState } from "react";
import {
  CircleAlert,
  CircleCheck,
  Crop,
  Eye,
  Film,
  LoaderCircle,
  Play,
  Save,
  Square,
  Type,
  WandSparkles,
} from "lucide-react";
import type {
  BgmTrack,
  ColorPreset,
  FrameStyle,
  OutputPreset,
  RemixRecipe,
  SubtitleStyleConfig,
} from "../types/api";
import { api } from "../api/client";
import type { ActionState } from "../types/ui";
import { actionFeedbackClass } from "../types/ui";
import {
  COLOR_PRESET_OPTIONS,
  FRAME_STYLE_OPTIONS,
  OUTPUT_PRESET_OPTIONS,
} from "../lib/recipe";
import { presetCanvasSize } from "../lib/format";
import { RecipePreview } from "./RecipePreview";

export interface RemixStudioProps {
  taskId: string;
  /** 已 normalize 的配方 */
  recipe: RemixRecipe;
  /** 任何控件改动都整体回传新配方 */
  onRecipeChange: (next: RemixRecipe) => void;
  /** 触发父组件保存（预留 PUT /api/tasks/{id}/recipe） */
  onSave: () => void;
  saving: boolean;
  saveState: ActionState;
  /**
   * 预览画布底部进度条比例（0~100）。
   * 由流水线实时进度驱动；缺省时用模拟进度，保证预览不是一条空条。
   */
  previewProgress?: number;
}

/** 预览画布在无实时进度时的模拟填充比例。 */
const PREVIEW_FALLBACK_PROGRESS = 42;

/** 分段按钮：一次只能选一个，用 aria-pressed 表达选中态。 */
interface SegmentedProps<T extends string> {
  ariaLabel: string;
  options: { value: T; label: string; detail?: string }[];
  value: T;
  onChange: (value: T) => void;
}

function Segmented<T extends string>({
  ariaLabel,
  options,
  value,
  onChange,
}: SegmentedProps<T>) {
  return (
    <div role="group" aria-label={ariaLabel} className="flex flex-wrap gap-2">
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(option.value)}
            className={
              active
                ? "inline-flex items-center justify-center gap-2 rounded-lg border border-brand-400 bg-brand-300 px-3 py-1.5 text-sm font-semibold text-zinc-950 transition"
                : "studio-btn"
            }
          >
            <span>{option.label}</span>
            {option.detail ? (
              <span
                className={`text-[11px] ${active ? "text-zinc-800/80" : "text-zinc-500"}`}
              >
                {" "}
                {option.detail}
              </span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}

/** 开关：用原生 button + role="switch"，避免引入额外依赖且天然可键盘操作。 */
function ToggleSwitch({
  checked,
  label,
  onChange,
}: {
  checked: boolean;
  label: string;
  onChange: (next: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      onClick={() => onChange(!checked)}
      className={`relative h-6 w-11 shrink-0 rounded-full transition ${
        checked ? "bg-brand-300" : "bg-zinc-700"
      }`}
    >
      <span
        className={`absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-all ${
          checked ? "left-[22px]" : "left-0.5"
        }`}
      />
    </button>
  );
}

/** 滑块行：标题 + 当前值 + range。 */
function SliderRow({
  label,
  value,
  min,
  max,
  step,
  display,
  onChange,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  display: string;
  onChange: (value: number) => void;
}) {
  return (
    <div>
      <div className="mb-1 flex items-baseline justify-between">
        <span className="text-xs font-medium tracking-wide text-zinc-400">{label}</span>
        <span className="font-mono text-xs text-brand-300">{display}</span>
      </div>
      <input
        type="range"
        className="studio-range"
        min={min}
        max={max}
        step={step}
        value={value}
        aria-label={label}
        onChange={(event) => onChange(event.currentTarget.valueAsNumber)}
      />
    </div>
  );
}

/**
 * 字幕快捷预设（v3.4）。
 *
 * 只覆盖配色与开关相关的字段——字号/边距属于「和这条片子相关」的个体决策，
 * 预设不该改它，否则用户点了就能把已经调好的字号打回默认。
 */
interface SubtitlePreset {
  key: string;
  label: string;
  hint: string;
  style: Partial<SubtitleStyleConfig>;
}

const SUBTITLE_PRESETS: SubtitlePreset[] = [
  {
    key: "box-white",
    label: "黑底白字（推荐）",
    hint: "黑色半透明底框 + 白色加粗，任何画面上都清晰",
    style: {
      primary_color: "#FFFFFF",
      outline_color: "#000000",
      bg_enabled: true,
      bg_color: "#000000",
      bg_opacity: 0.72,
      bold: true,
    },
  },
  {
    key: "box-yellow",
    label: "黑框黄字",
    hint: "综艺感的黄字黑底，抓眼球但对比依然够",
    style: {
      primary_color: "#FFE800",
      outline_color: "#000000",
      bg_enabled: true,
      bg_color: "#000000",
      bg_opacity: 0.78,
      bold: true,
    },
  },
  {
    key: "outline-only",
    label: "纯描边无底框",
    hint: "不挡画面，靠粗描边保证可读性",
    style: {
      primary_color: "#FFFFFF",
      outline_color: "#000000",
      bg_enabled: false,
      bg_color: "#000000",
      bg_opacity: 0.72,
      bold: true,
    },
  },
];

/** 预设是否已生效：只比对预设声明过的字段，字号边距不参与判断。 */
function isPresetActive(
  style: SubtitleStyleConfig,
  preset: Partial<SubtitleStyleConfig>,
): boolean {
  return (Object.keys(preset) as (keyof SubtitleStyleConfig)[]).every(
    (key) => style[key] === preset[key],
  );
}

/** 分区卡片。 */
function Panel({
  title,
  icon,
  children,
}: {
  title: string;
  icon: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="studio-panel p-4">
      <header className="mb-3 flex items-center gap-2 text-sm font-semibold text-zinc-100">
        <span className="text-brand-300">{icon}</span>
        {title}
      </header>
      <div className="space-y-3">{children}</div>
    </section>
  );
}

/** 颜色输入：非法色值会让原生控件变黑，兜底成 #000000。 */
function normalizeHex(value: string): string {
  return /^#[0-9a-fA-F]{6}$/.test(value) ? value : "#000000";
}

export function RemixStudio({
  taskId,
  recipe,
  onRecipeChange,
  onSave,
  saving,
  saveState,
  previewProgress,
}: RemixStudioProps) {
  const frame = recipe.frame;
  const effects = recipe.effects;
  const subtitle = recipe.subtitle_style;
  const canvas = presetCanvasSize(recipe.output_preset);

  // 内置 BGM 曲库：随产品分发的免版权曲目，由后端下发，前端不写死曲目表。
  const [bgmTracks, setBgmTracks] = useState<BgmTrack[]>([]);
  useEffect(() => {
    let alive = true;
    api
      .listBgmTracks()
      .then((tracks) => {
        if (alive) setBgmTracks(tracks);
      })
      .catch(() => {
        if (alive) setBgmTracks([]);
      });
    return () => {
      alive = false;
    };
  }, []);

  /** 选曲：选中即给出垫底用的默认音量（此前为 0 时），取消选曲保留音量设置。 */
  const changeBgmKey = (key: string) => {
    const nextVolume =
      key && effects.bgm_volume <= 0 ? 0.1 : effects.bgm_volume;
    onRecipeChange({
      ...recipe,
      effects: { ...effects, bgm_key: key, bgm_volume: nextVolume },
    });
  };

  // 试听：正在播放的曲目 key（空串 = 未播放）。
  const [previewKey, setPreviewKey] = useState("");
  const audioRef = useRef<HTMLAudioElement | null>(null);

  /** 停止试听并清掉播放态。 */
  const stopPreview = () => {
    const audio = audioRef.current;
    if (audio) {
      audio.pause();
      audio.currentTime = 0;
    }
    setPreviewKey("");
  };

  /**
   * 试听/停止试听某首曲目。
   *
   * 播放音量跟随当前「BGM 音量」滑杆，这样听到的就是成片里的相对关系；
   * 滑杆为 0（还没定音量）时按满音量播，至少能听清曲风。
   */
  const togglePreview = (key: string) => {
    if (!key) return;
    if (previewKey === key) {
      stopPreview();
      return;
    }
    let audio = audioRef.current;
    if (!audio) {
      audio = new Audio();
      audio.preload = "none";
      audioRef.current = audio;
    }
    audio.pause();
    audio.src = api.bgmTrackAudioUrl(key);
    audio.volume = Math.min(1, Math.max(0.05, effects.bgm_volume || 1));
    audio.onended = () => setPreviewKey("");
    audio.onerror = () => setPreviewKey("");
    void audio.play().then(
      () => setPreviewKey(key),
      () => setPreviewKey(""),
    );
  };

  // 组件卸载时停掉试听，避免后台继续出声。
  useEffect(() => {
    return () => {
      const audio = audioRef.current;
      if (audio) {
        audio.pause();
        audio.src = "";
      }
    };
  }, []);

  // 换曲时若正在试听旧曲，停止它（避免听到的和选中的不是同一首）。
  useEffect(() => {
    if (previewKey && previewKey !== effects.bgm_key) {
      stopPreview();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [effects.bgm_key]);

  return (
    <div className="grid grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(300px,400px)]">
      <div className="flex min-w-0 flex-col gap-4">
        <div className="studio-panel flex items-center justify-between px-4 py-3">
          <h2 className="text-sm font-semibold text-zinc-100">二创配方</h2>
          <span className="font-mono text-[11px] text-zinc-500">
            task {taskId.slice(0, 8) || "—"}
          </span>
        </div>

      {/* 1. 画幅 */}
      <Panel title="画幅" icon={<Film className="h-4 w-4" />}>
        <Segmented<OutputPreset>
          ariaLabel="输出画幅"
          options={OUTPUT_PRESET_OPTIONS}
          value={recipe.output_preset}
          onChange={(value) => onRecipeChange({ ...recipe, output_preset: value })}
        />
      </Panel>

      {/* 2. 背景与装饰 */}
      <Panel title="背景与装饰" icon={<Crop className="h-4 w-4" />}>
        <Segmented<FrameStyle>
          ariaLabel="背景样式"
          options={FRAME_STYLE_OPTIONS}
          value={frame.style}
          onChange={(value) =>
            onRecipeChange({ ...recipe, frame: { ...frame, style: value } })
          }
        />

        <div>
          <label className="studio-label" htmlFor="remix-bg-color">
            背景色
          </label>
          <div className="flex items-center gap-2">
            <input
              id="remix-bg-color"
              type="color"
              className="studio-input h-9 w-16 cursor-pointer p-0"
              value={normalizeHex(frame.bg_color)}
              aria-label="背景颜色"
              onChange={(event) =>
                onRecipeChange({
                  ...recipe,
                  frame: { ...frame, bg_color: event.currentTarget.value },
                })
              }
            />
            <span className="font-mono text-xs text-zinc-500">
              {normalizeHex(frame.bg_color)}
            </span>
          </div>
        </div>

        <div>
          <label className="studio-label" htmlFor="remix-top-title">
            顶部标题
          </label>
          <input
            id="remix-top-title"
            type="text"
            className="studio-input"
            placeholder="例如：三步做出爆款短视频"
            value={frame.top_title_text}
            onChange={(event) =>
              onRecipeChange({
                ...recipe,
                frame: { ...frame, top_title_text: event.currentTarget.value },
              })
            }
          />
        </div>

        <div>
          <label className="studio-label" htmlFor="remix-title-color">
            标题颜色
          </label>
          <div className="flex items-center gap-2">
            <input
              id="remix-title-color"
              type="color"
              className="studio-input h-9 w-16 cursor-pointer p-0"
              value={normalizeHex(frame.top_title_color)}
              aria-label="标题颜色"
              onChange={(event) =>
                onRecipeChange({
                  ...recipe,
                  frame: { ...frame, top_title_color: event.currentTarget.value },
                })
              }
            />
            <span className="font-mono text-xs text-zinc-500">
              {normalizeHex(frame.top_title_color)}
            </span>
          </div>
        </div>

        <div>
          <label className="studio-label" htmlFor="remix-watermark">
            水印文字
          </label>
          <input
            id="remix-watermark"
            type="text"
            className="studio-input"
            placeholder="留空则不显示水印"
            value={frame.watermark_text}
            onChange={(event) =>
              onRecipeChange({
                ...recipe,
                frame: { ...frame, watermark_text: event.currentTarget.value },
              })
            }
          />
        </div>
      </Panel>

      {/* 3. 特效 */}
      <Panel title="特效" icon={<WandSparkles className="h-4 w-4" />}>
        <div className="flex items-center justify-between">
          <span className="text-xs font-medium tracking-wide text-zinc-400">镜像翻转</span>
          <ToggleSwitch
            checked={effects.mirror}
            label="镜像翻转"
            onChange={(next) =>
              onRecipeChange({ ...recipe, effects: { ...effects, mirror: next } })
            }
          />
        </div>

        <SliderRow
          label="播放速度"
          value={effects.speed}
          min={0.8}
          max={1.5}
          step={0.05}
          display={`${effects.speed.toFixed(2)}x`}
          onChange={(value) =>
            onRecipeChange({ ...recipe, effects: { ...effects, speed: value } })
          }
        />

        <div>
          <span className="studio-label">调色预设</span>
          <Segmented<ColorPreset>
            ariaLabel="调色预设"
            options={COLOR_PRESET_OPTIONS}
            value={effects.color_preset}
            onChange={(value) =>
              onRecipeChange({
                ...recipe,
                effects: { ...effects, color_preset: value },
              })
            }
          />
        </div>

        <div className="flex items-center justify-between">
          <span className="text-xs font-medium tracking-wide text-zinc-400">进度条</span>
          <ToggleSwitch
            checked={effects.progress_bar}
            label="显示进度条"
            onChange={(next) =>
              onRecipeChange({
                ...recipe,
                effects: { ...effects, progress_bar: next },
              })
            }
          />
        </div>

        <SliderRow
          label="BGM 音量"
          value={effects.bgm_volume}
          min={0}
          max={1}
          step={0.05}
          display={`${Math.round(effects.bgm_volume * 100)}%`}
          onChange={(value) =>
            onRecipeChange({ ...recipe, effects: { ...effects, bgm_volume: value } })
          }
        />

        <div>
          <span className="studio-label">背景音乐</span>
          <div className="flex items-center gap-2">
            <select
              value={effects.bgm_key ?? ""}
              onChange={(event) => changeBgmKey(event.target.value)}
              className="studio-input min-w-0 flex-1 text-xs"
              aria-label="背景音乐"
            >
              <option value="">不加背景音乐</option>
              {bgmTracks.map((track) => (
                <option key={track.key} value={track.key}>
                  {track.title}（{track.style} · {Math.round(track.duration)}s）
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={() => togglePreview(effects.bgm_key ?? "")}
              disabled={!effects.bgm_key}
              className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-zinc-700 bg-zinc-950/70 px-2.5 py-1.5 text-xs text-zinc-100 transition hover:border-brand-400 disabled:cursor-not-allowed disabled:opacity-40"
              aria-label={previewKey === effects.bgm_key ? "停止试听" : "试听背景音乐"}
            >
              {previewKey === effects.bgm_key ? (
                <>
                  <Square className="h-3 w-3" />
                  停止
                </>
              ) : (
                <>
                  <Play className="h-3 w-3" />
                  试听
                </>
              )}
            </button>
          </div>
          <p className="mt-1 text-[11px] text-zinc-500">
            试听按当前 BGM 音量播放（{Math.round(effects.bgm_volume * 100)}%）；
            内置曲库随产品分发，可商用免署名，渲染时自动循环铺满片长。
          </p>
        </div>
      </Panel>

      {/* 4. 字幕样式 */}
      <Panel title="字幕样式" icon={<Type className="h-4 w-4" />}>
        <SliderRow
          label="字号"
          value={subtitle.font_size}
          min={20}
          max={120}
          step={1}
          display={`${subtitle.font_size}px`}
          onChange={(value) =>
            onRecipeChange({
              ...recipe,
              subtitle_style: { ...subtitle, font_size: value },
            })
          }
        />

        <div className="flex flex-wrap items-end gap-4">
          <div className="min-w-[140px] flex-1">
            <label className="studio-label" htmlFor="remix-primary-color">
              字幕主色
            </label>
            <div className="flex items-center gap-2">
              <input
                id="remix-primary-color"
                type="color"
                className="studio-input h-9 w-16 cursor-pointer p-0"
                value={normalizeHex(subtitle.primary_color)}
                aria-label="字幕主色"
                onChange={(event) =>
                  onRecipeChange({
                    ...recipe,
                    subtitle_style: {
                      ...subtitle,
                      primary_color: event.currentTarget.value,
                    },
                  })
                }
              />
              <span className="font-mono text-xs text-zinc-500">
                {normalizeHex(subtitle.primary_color)}
              </span>
            </div>
          </div>

          <div className="min-w-[140px] flex-1">
            <label className="studio-label" htmlFor="remix-outline-color">
              描边颜色
            </label>
            <div className="flex items-center gap-2">
              <input
                id="remix-outline-color"
                type="color"
                className="studio-input h-9 w-16 cursor-pointer p-0"
                value={normalizeHex(subtitle.outline_color)}
                aria-label="描边颜色"
                onChange={(event) =>
                  onRecipeChange({
                    ...recipe,
                    subtitle_style: {
                      ...subtitle,
                      outline_color: event.currentTarget.value,
                    },
                  })
                }
              />
              <span className="font-mono text-xs text-zinc-500">
                {normalizeHex(subtitle.outline_color)}
              </span>
            </div>
          </div>
        </div>

        {/* v3.4 快捷预设：一键把主色/描边/底框/加粗整套换掉，不用逐个调 */}
        <div className="mt-1">
          <span className="studio-label">快捷预设</span>
          <div className="flex flex-wrap gap-2">
            {SUBTITLE_PRESETS.map((preset) => {
              const active = isPresetActive(subtitle, preset.style);
              return (
                <button
                  key={preset.key}
                  type="button"
                  className={`studio-btn px-2.5 py-1 text-xs ${
                    active ? "border-brand-400/70 bg-brand-300/10" : ""
                  }`}
                  aria-pressed={active}
                  title={preset.hint}
                  onClick={() =>
                    onRecipeChange({
                      ...recipe,
                      subtitle_style: { ...subtitle, ...preset.style },
                    })
                  }
                >
                  {preset.label}
                </button>
              );
            })}
          </div>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-x-6 gap-y-2">
          <ToggleSwitch
            label="字幕色块底框"
            checked={subtitle.bg_enabled}
            onChange={(checked) =>
              onRecipeChange({
                ...recipe,
                subtitle_style: { ...subtitle, bg_enabled: checked },
              })
            }
          />
          <ToggleSwitch
            label="加粗字体"
            checked={subtitle.bold}
            onChange={(checked) =>
              onRecipeChange({
                ...recipe,
                subtitle_style: { ...subtitle, bold: checked },
              })
            }
          />
        </div>

        {/* 底框颜色与不透明度只在开启底框时才有意义 */}
        {subtitle.bg_enabled && (
          <>
            <div className="mt-2 flex flex-wrap items-end gap-4">
              <div className="min-w-[140px] flex-1">
                <label className="studio-label" htmlFor="remix-bg-color">
                  底框颜色
                </label>
                <div className="flex items-center gap-2">
                  <input
                    id="remix-bg-color"
                    type="color"
                    className="studio-input h-9 w-16 cursor-pointer p-0"
                    value={normalizeHex(subtitle.bg_color)}
                    aria-label="字幕底框颜色"
                    onChange={(event) =>
                      onRecipeChange({
                        ...recipe,
                        subtitle_style: {
                          ...subtitle,
                          bg_color: event.currentTarget.value,
                        },
                      })
                    }
                  />
                  <span className="font-mono text-xs text-zinc-500">
                    {normalizeHex(subtitle.bg_color)}
                  </span>
                </div>
              </div>
            </div>

            <SliderRow
              label="底框不透明度"
              value={Math.round(subtitle.bg_opacity * 100)}
              min={0}
              max={100}
              step={1}
              display={`${Math.round(subtitle.bg_opacity * 100)}%`}
              onChange={(value) =>
                onRecipeChange({
                  ...recipe,
                  subtitle_style: { ...subtitle, bg_opacity: value / 100 },
                })
              }
            />
          </>
        )}

        <SliderRow
          label="底部边距"
          value={subtitle.margin_v}
          min={0}
          max={500}
          step={1}
          display={`${subtitle.margin_v}px`}
          onChange={(value) =>
            onRecipeChange({
              ...recipe,
              subtitle_style: { ...subtitle, margin_v: value },
            })
          }
        />
      </Panel>

      {/* 保存 */}
      <div className="studio-panel flex flex-col gap-3 p-4">
        <button
          type="button"
          className="studio-btn-primary w-full"
          onClick={onSave}
          disabled={saving}
        >
          {saving ? (
            <LoaderCircle className="h-4 w-4 animate-spin" />
          ) : (
            <Save className="h-4 w-4" />
          )}
          {saving ? "保存中…" : "保存配方"}
        </button>

        {saveState.status !== "idle" && (
          <div
            className={`flex items-center gap-2 rounded-lg border px-3 py-2 text-xs ${actionFeedbackClass(
              saveState,
            )}`}
            role="status"
          >
            {saveState.status === "success" && (
              <CircleCheck className="h-4 w-4 shrink-0" />
            )}
            {saveState.status === "error" && (
              <CircleAlert className="h-4 w-4 shrink-0" />
            )}
            {saveState.status === "pending" && (
              <LoaderCircle className="h-4 w-4 shrink-0 animate-spin" />
            )}
            <span>{saveState.message}</span>
          </div>
        )}
      </div>
      </div>

      {/* 右侧：所见即所得预览画布，等比缩放，随控件实时重绘 */}
      <aside className="min-w-0 xl:sticky xl:top-0">
        <div className="studio-panel p-4">
          <header className="mb-3 flex items-center justify-between gap-2">
            <span className="inline-flex items-center gap-2 text-sm font-semibold text-zinc-100">
              <Eye className="h-4 w-4 text-brand-300" aria-hidden="true" />
              实时预览
            </span>
            <span className="font-mono text-[11px] text-zinc-500">
              {canvas.width}×{canvas.height}
            </span>
          </header>

          <RecipePreview
            recipe={recipe}
            progress={previewProgress ?? PREVIEW_FALLBACK_PROGRESS}
            bgmTitle={
              bgmTracks.find((track) => track.key === effects.bgm_key)?.title
            }
          />

          <p className="mt-3 text-[11px] leading-relaxed text-zinc-500">
            预览按成片逻辑像素等比缩放：改字号、边距、配色与特效即可即时看到成片效果。
          </p>
        </div>
      </aside>
    </div>
  );
}
