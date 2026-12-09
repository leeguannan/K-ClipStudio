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
  SubtitleMode,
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
};

export const DEFAULT_SUBTITLE_STYLE: SubtitleStyleConfig = {
  mode: "bilingual_zh_ko",
  font_size: 52,
  primary_color: "#FFFFFF",
  outline_color: "#000000",
  margin_v: 160,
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
    subtitle_style: { ...DEFAULT_SUBTITLE_STYLE, ...(recipe.subtitle_style ?? {}) },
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

export const SUBTITLE_MODE_OPTIONS: { value: SubtitleMode; label: string }[] = [
  { value: "bilingual_zh_ko", label: "双语对照" },
  { value: "zh_only", label: "纯中文" },
];

export const OUTPUT_PRESET_OPTIONS: {
  value: OutputPreset;
  label: string;
  detail: string;
}[] = [
  { value: "portrait_1080p", label: "竖屏", detail: "1080 × 1920" },
  { value: "landscape_1080p", label: "横屏", detail: "1920 × 1080" },
];
