/**
 * RemixRecipe 的默认值与展示文案。
 *
 * 默认值必须与 `backend/app/schemas.py` 中 FrameConfig / EffectsConfig /
 * SubtitleStyleConfig / RemixRecipe 的字段默认值逐一对齐，任何一侧改动都需同步。
 */

import type {
  ColorPreset,
  EffectsConfig,
  FrameConfig,
  FrameStyle,
  OutputPreset,
  RemixRecipe,
  SubtitleStyleConfig,
} from "../types/api";

export const DEFAULT_FRAME: FrameConfig = {
  style: "blur_bg",
  bg_color: "#111111",
  top_title_text: "",
  top_title_color: "#FFD400",
  watermark_text: "",
};

export const DEFAULT_EFFECTS: EffectsConfig = {
  mirror: false,
  speed: 1.0,
  color_preset: "none",
  progress_bar: true,
  bgm_volume: 0.0,
  bgm_key: "",
};

export const DEFAULT_SUBTITLE_STYLE: SubtitleStyleConfig = {
  mode: "zh_only",
  font_size: 52,
  primary_color: "#FFFFFF",
  outline_color: "#000000",
  margin_v: 160,
  // v3.4：默认黑底白字（高对比度），与后端 SubtitleStyleConfig 默认值逐一对齐。
  bg_enabled: true,
  bg_color: "#000000",
  bg_opacity: 0.72,
  bold: true,
};

export const DEFAULT_RECIPE: RemixRecipe = {
  output_preset: "portrait_1080p",
  frame: { ...DEFAULT_FRAME },
  effects: { ...DEFAULT_EFFECTS },
  subtitle_style: { ...DEFAULT_SUBTITLE_STYLE },
};

/** 后端返回的 recipe 可能缺字段（旧数据），统一补齐默认值后再交给 UI。 */
export function normalizeRecipe(recipe: RemixRecipe | null | undefined): RemixRecipe {
  if (!recipe) {
    return {
      output_preset: DEFAULT_RECIPE.output_preset,
      frame: { ...DEFAULT_FRAME },
      effects: { ...DEFAULT_EFFECTS },
      subtitle_style: { ...DEFAULT_SUBTITLE_STYLE },
    };
  }
  return {
    output_preset: recipe.output_preset ?? DEFAULT_RECIPE.output_preset,
    frame: { ...DEFAULT_FRAME, ...(recipe.frame ?? {}) },
    effects: { ...DEFAULT_EFFECTS, ...(recipe.effects ?? {}) },
    subtitle_style: {
      ...DEFAULT_SUBTITLE_STYLE,
      ...(recipe.subtitle_style ?? {}),
      // v3.0 起全局纯中文：后端历史任务可能返回 "bilingual_zh_ko"，前端一律
      // 归一化为 "zh_only"，避免旧配方在 UI 里复活双语模式。
      mode: "zh_only",
    },
  };
}

export const FRAME_STYLE_OPTIONS: { value: FrameStyle; label: string }[] = [
  { value: "blur_bg", label: "模糊背景" },
  { value: "solid_bg", label: "纯色背景" },
  { value: "none", label: "无背景" },
];

export const COLOR_PRESET_OPTIONS: { value: ColorPreset; label: string }[] = [
  { value: "none", label: "原色" },
  { value: "vivid", label: "鲜艳" },
  { value: "warm", label: "暖色" },
];

export const OUTPUT_PRESET_OPTIONS: {
  value: OutputPreset;
  label: string;
  detail: string;
}[] = [
  { value: "portrait_1080p", label: "竖屏", detail: "1080 × 1920" },
  { value: "landscape_1080p", label: "横屏", detail: "1920 × 1080" },
];

/**
 * 把 `#RRGGBB` + 不透明度转成 CSS `rgba()` 字符串（v3.4 字幕色块用）。
 *
 * 与后端 `ass_builder.hex_to_ass_color` 语义**相反**：CSS 的 `opacity` 越大
 * 越不透明，而 ASS 的 alpha 是「透明量」（0 = 完全不透明）。这里遵循 CSS
 * 语义，转换在 ASSBuilder 内部完成，前端只管上色。
 *
 * 非法输入回退黑色，绝不抛异常——预览层不值得为一个坏色值炸掉整页。
 */
export function hexToRgba(hex: string, opacity: number): string {
  const raw = hex.trim().replace(/^#/, "");
  const full =
    raw.length === 3
      ? raw
          .split("")
          .map((char) => char + char)
          .join("")
      : raw;
  if (!/^[0-9a-fA-F]{6}$/.test(full)) {
    return `rgba(0, 0, 0, ${clamp01(opacity)})`;
  }
  const r = parseInt(full.slice(0, 2), 16);
  const g = parseInt(full.slice(2, 4), 16);
  const b = parseInt(full.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${clamp01(opacity)})`;
}

/** 把数值夹到 0~1；非数字按 0 处理。 */
function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.min(1, Math.max(0, value));
}
