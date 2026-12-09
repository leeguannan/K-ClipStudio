/**
 * 顶部系统能力状态栏。
 *
 * 展示 GET /api/system/capabilities 的实时轮询结果：ffmpeg / 字幕滤镜
 * （drawtext + ass）/ h264_videotoolbox 硬件加速 / mlx_whisper / ollama 在线状态
 * 与可选模型 / 剩余磁盘空间（GB）。
 */

import {
  CircleAlert,
  CircleCheck,
  Cpu,
  HardDrive,
  Plus,
  RefreshCw,
  Sparkles,
  Type as TypeIcon,
} from "lucide-react";

import { formatGB } from "../lib/format";
import type { Capabilities } from "../types/api";

export interface TopBarProps {
  capabilities: Capabilities | null;
  error: string | null;
  updatedAt: number | null;
  onRefresh: () => void;
  onNewTask: () => void;
}

interface ChipProps {
  label: string;
  ok: boolean;
  detail?: string;
  icon: React.ReactNode;
}

function Chip({ label, ok, detail, icon }: ChipProps) {
  return (
    <span
      title={detail}
      className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs font-medium ${
        ok
          ? "border-emerald-800/60 bg-emerald-950/40 text-emerald-300"
          : "border-zinc-700 bg-zinc-900/70 text-zinc-500"
      }`}
    >
      {icon}
      <span>{label}</span>
      {ok ? <CircleCheck className="h-3 w-3" /> : <CircleAlert className="h-3 w-3" />}
    </span>
  );
}

export function TopBar({
  capabilities,
  error,
  updatedAt,
  onRefresh,
  onNewTask,
}: TopBarProps) {
  const ollamaModels = (capabilities?.ollama.models ?? []).filter(
    (model): model is string => typeof model === "string" && model.length > 0,
  );

  return (
    <header className="flex h-14 shrink-0 items-center gap-4 border-b border-zinc-800 bg-zinc-900/80 px-4 backdrop-blur">
      <div className="flex items-center gap-2.5">
        <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-brand-300 text-zinc-950">
          <Sparkles className="h-4.5 w-4.5" />
        </span>
        <div className="leading-tight">
          <p className="text-sm font-bold tracking-tight text-zinc-100">K-ClipStudio</p>
          <p className="text-[10px] uppercase tracking-[0.18em] text-zinc-500">
            Web Studio
          </p>
        </div>
      </div>

      <div className="h-7 w-px bg-zinc-800" />

      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
        {error ? (
          <span className="inline-flex items-center gap-1.5 rounded-md border border-rose-800/70 bg-rose-950/50 px-2 py-1 text-xs text-rose-300">
            <CircleAlert className="h-3.5 w-3.5" />
            后端不可达：{error}
          </span>
        ) : (
          <>
            <Chip
              label="ffmpeg"
              ok={Boolean(capabilities?.ffmpeg.available)}
              detail={
                capabilities?.ffmpeg_error
                  ? `ffmpeg 探测失败：${capabilities.ffmpeg_error}`
                  : (capabilities?.ffmpeg.path ?? "未检测到 ffmpeg")
              }
              icon={<Cpu className="h-3.5 w-3.5" />}
            />
            <Chip
              label="字幕滤镜"
              ok={Boolean(
                capabilities?.ffmpeg_filters.drawtext && capabilities.ffmpeg_filters.ass,
              )}
              detail={
                capabilities
                  ? `drawtext=${capabilities.ffmpeg_filters.drawtext ? "✓" : "✗"} / ass=${
                      capabilities.ffmpeg_filters.ass ? "✓" : "✗"
                    }（缺任一项则成片烧不上字，需 ffmpeg-full）`
                  : "未检测到 ffmpeg 滤镜"
              }
              icon={<TypeIcon className="h-3.5 w-3.5" />}
            />
            <Chip
              label="h264_videotoolbox"
              ok={Boolean(capabilities?.h264_videotoolbox)}
              detail="Apple Silicon 硬件 H.264 编码加速"
              icon={<Cpu className="h-3.5 w-3.5" />}
            />
            <Chip
              label="mlx_whisper"
              ok={Boolean(capabilities?.mlx_whisper)}
              detail="Apple Silicon 端侧语音转写"
              icon={<Cpu className="h-3.5 w-3.5" />}
            />
            <Chip
              label="yt_dlp"
              ok={Boolean(capabilities?.yt_dlp)}
              detail="视频源采集工具"
              icon={<Cpu className="h-3.5 w-3.5" />}
            />

            <details className="group relative">
              <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900/70 px-2 py-1 text-xs font-medium text-zinc-300 transition hover:border-zinc-600">
                <Cpu className="h-3.5 w-3.5" />
                ollama
                <span
                  className={
                    capabilities?.ollama.online
                      ? "text-emerald-400"
                      : "text-zinc-500"
                  }
                >
                  {capabilities?.ollama.online
                    ? `在线 · ${ollamaModels.length} 模型`
                    : "离线"}
                </span>
              </summary>
              <div className="absolute right-0 top-full z-50 mt-1.5 w-64 rounded-lg border border-zinc-700 bg-zinc-900 p-2 shadow-xl shadow-black/50">
                {capabilities?.ollama.online && ollamaModels.length > 0 ? (
                  <ul className="max-h-56 space-y-0.5 overflow-y-auto">
                    {ollamaModels.map((model) => (
                      <li
                        key={model}
                        className="truncate rounded px-2 py-1 font-mono text-xs text-zinc-300 hover:bg-zinc-800"
                      >
                        {model}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="px-2 py-1.5 text-xs text-zinc-500">
                    {capabilities?.ollama.error
                      ? `不可用：${capabilities.ollama.error}`
                      : "未检测到本地模型"}
                  </p>
                )}
              </div>
            </details>

            <span className="inline-flex items-center gap-1.5 rounded-md border border-zinc-700 bg-zinc-900/70 px-2 py-1 text-xs font-medium text-zinc-300">
              <HardDrive className="h-3.5 w-3.5" />
              剩余磁盘
              <span className="font-mono text-zinc-100">
                {capabilities ? formatGB(capabilities.disk.free_bytes) : "--"} GB
              </span>
            </span>
          </>
        )}
      </div>

      <div className="flex shrink-0 items-center gap-2">
        <button
          type="button"
          onClick={onRefresh}
          title={updatedAt ? `最近刷新 ${new Date(updatedAt).toLocaleTimeString()}` : "立即刷新"}
          className="studio-btn px-2.5"
        >
          <RefreshCw className="h-4 w-4" />
        </button>
        <button type="button" onClick={onNewTask} className="studio-btn-primary">
          <Plus className="h-4 w-4" />
          新建任务
        </button>
      </div>
    </header>
  );
}
