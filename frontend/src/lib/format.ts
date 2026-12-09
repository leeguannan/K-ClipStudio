/** 展示层格式化工具：时间、体积、状态文案。 */

import type { OutputPreset, TaskStatus } from "../types/api";

/** 秒 → mm:ss.d */
export function formatSeconds(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "00:00.0";
  const m = Math.floor(seconds / 60);
  const s = seconds - m * 60;
  return `${String(m).padStart(2, "0")}:${s.toFixed(1).padStart(4, "0")}`;
}

/**
 * 秒数四舍五入到 0.1 秒精度。
 *
 * 字幕起止时间是用户手工微调的值，浮点累加会攒出 12.300000000000002 这类尾巴；
 * 统一在这里收口，后端收到的就是干净的 0.1 秒刻度。
 */
export function roundTenth(seconds: number): number {
  if (!Number.isFinite(seconds)) return 0;
  return Math.round(seconds * 10) / 10;
}

/**
 * 解析人工输入的时间码 → 秒；无法解析时返回 null。
 *
 * 支持三种写法（人工校对场景里最常敲的几种）：
 * - 纯秒数："12.3" / "0" / "85.5"
 * - 分秒："00:12.3" / "1:05.2" / "04:20"
 * - 时分秒："00:01:12.3"
 *
 * 非法输入（负数、非数字、mm:ss 里 ss >= 60、结果非有限数）一律返回 null，
 * 绝不静默变成 0 —— 那是把「用户敲错了」伪装成「用户想归零」。
 */
export function parseTimecode(raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;
  // 负号只可能出现在开头，其余位置的 "-" 视为非法字符。
  if (text.startsWith("-")) return null;

  const parts = text.split(":");
  if (parts.length > 3) return null;

  const numbers: number[] = [];
  for (const part of parts) {
    if (!/^\d+(\.\d+)?$/.test(part)) return null;
    const value = Number(part);
    if (!Number.isFinite(value)) return null;
    numbers.push(value);
  }

  let seconds: number;
  if (numbers.length === 1) {
    seconds = numbers[0];
  } else if (numbers.length === 2) {
    const [minutes, secs] = numbers;
    if (secs >= 60) return null;
    seconds = minutes * 60 + secs;
  } else {
    const [hours, minutes, secs] = numbers;
    if (minutes >= 60 || secs >= 60) return null;
    seconds = hours * 3600 + minutes * 60 + secs;
  }

  if (!Number.isFinite(seconds) || seconds < 0) return null;
  return seconds;
}

/** 字节 → GB（保留一位小数）。 */
export function formatGB(bytes: number): string {
  if (!Number.isFinite(bytes)) return "0.0";
  return (bytes / 1024 ** 3).toFixed(1);
}

/** 字节 → 人类可读体积。 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / 1024 ** index;
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

const STATUS_LABELS: Record<TaskStatus, string> = {
  QUEUED: "排队中",
  DOWNLOADING: "下载采集",
  AWAITING_TRIM: "待剪裁去广告",
  AUDIO_PROCESSING: "音频处理",
  TRANSCRIBING: "语音转写",
  TRANSLATING: "翻译中",
  AWAITING_REVIEW: "待人工校对",
  RENDERING: "渲染中",
  COMPLETED: "已完成",
  FAILED: "已失败",
};

export function statusLabel(status: TaskStatus): string {
  return STATUS_LABELS[status] ?? status;
}

/** 状态徽章配色（Tailwind 类名硬编码，保证 JIT 可静态提取）。 */
export function statusBadgeClass(status: TaskStatus): string {
  switch (status) {
    case "COMPLETED":
      return "border-emerald-800/70 bg-emerald-950/60 text-emerald-300";
    case "FAILED":
      return "border-rose-800/70 bg-rose-950/60 text-rose-300";
    case "AWAITING_REVIEW":
      return "border-amber-800/70 bg-amber-950/60 text-amber-300";
    case "AWAITING_TRIM":
      // 人工关卡：与「待人工校对」同属醒目琥珀色，一眼可辨「在等你操作」。
      return "border-amber-800/70 bg-amber-950/60 text-amber-300";
    case "QUEUED":
      return "border-zinc-700 bg-zinc-800/60 text-zinc-400";
    default:
      return "border-sky-800/70 bg-sky-950/60 text-sky-300";
  }
}

const PRESET_LABELS: Record<OutputPreset, string> = {
  portrait_1080p: "竖屏 1080×1920",
  landscape_1080p: "横屏 1920×1080",
};

export function presetLabel(preset: OutputPreset | null | undefined): string {
  if (!preset) return "竖屏";
  return PRESET_LABELS[preset] ?? preset;
}

/** 画幅短标签，用于侧边栏紧凑徽章。 */
export function presetShortLabel(preset: OutputPreset | null | undefined): string {
  return preset === "landscape_1080p" ? "横屏" : "竖屏";
}

/** 画布像素尺寸（预览画布按此等比缩放）。 */
export function presetCanvasSize(
  preset: OutputPreset,
): { width: number; height: number } {
  return preset === "landscape_1080p"
    ? { width: 1920, height: 1080 }
    : { width: 1080, height: 1920 };
}

/** 相对时间（列表用，避免刷屏式时间戳）。 */
export function relativeTime(iso: string): string {
  const then = new Date(iso).getTime();
  if (!Number.isFinite(then)) return "";
  const diff = Date.now() - then;
  const minute = 60_000;
  if (diff < minute) return "刚刚";
  if (diff < 60 * minute) return `${Math.floor(diff / minute)} 分钟前`;
  if (diff < 24 * 60 * minute) return `${Math.floor(diff / (60 * minute))} 小时前`;
  return `${Math.floor(diff / (24 * 60 * minute))} 天前`;
}
