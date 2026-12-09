/**
 * 顶部系统能力状态栏。
 *
 * 展示 GET /api/system/capabilities 的实时轮询结果：ffmpeg / 字幕滤镜
 * （drawtext + ass）/ h264_videotoolbox 硬件加速 / mlx_whisper / yt_dlp /
 * 阿里云百炼（DashScope）接入状态与剩余磁盘空间（GB）。
 *
 * **铁律：前端不提供任何 API Key 输入框或密钥保存入口**——百炼密钥只在后端
 * 通过根目录 ``.env`` 注入，状态栏只展示脱敏后的接入信息。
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

/** 百炼（DashScope）接入状态芯片：悬停看接入域名与批译模型，展开看明细。 */
function BailianChip({ capabilities }: { capabilities: Capabilities | null }) {
  const cloud = capabilities?.cloud_llm;
  const configured = Boolean(cloud?.configured);
  const label = configured
    ? `百炼翻译 · ${cloud?.model ?? "qwen3-vl-flash"}`
    : "百炼翻译 · 未配置 DASHSCOPE_API_KEY";
  const detail = configured
    ? `接入域名 ${cloud?.provider ?? "-"} · 视觉模型 ${cloud?.model ?? "-"} · 批译模型 ${
        cloud?.text_model ?? "-"
      }`
    : "未配置 DASHSCOPE_API_KEY：请在仓库根目录 .env 中设置后重启后端";

  return (
    <details className="group relative">
      <summary
        title={detail}
        className={`inline-flex cursor-pointer list-none items-center gap-1.5 rounded-md border px-2 py-1 text-xs font-medium transition ${
          configured
            ? "border-emerald-800/60 bg-emerald-950/40 text-emerald-300"
            : "border-amber-700/70 bg-amber-950/40 text-amber-300"
        }`}
      >
        <Cpu className="h-3.5 w-3.5" />
        {label}
        {configured ? (
          <CircleCheck className="h-3 w-3" />
        ) : (
          <CircleAlert className="h-3 w-3" />
        )}
      </summary>
      <div className="absolute right-0 top-full z-50 mt-1.5 w-64 rounded-lg border border-zinc-700 bg-zinc-900 p-2 shadow-xl shadow-black/50">
        {configured ? (
          <dl className="space-y-1 px-2 py-1.5 text-xs">
            <div className="flex items-center justify-between gap-2">
              <dt className="text-zinc-500">接入域名</dt>
              <dd className="truncate font-mono text-zinc-300">{cloud?.provider ?? "-"}</dd>
            </div>
            <div className="flex items-center justify-between gap-2">
              <dt className="text-zinc-500">视觉模型</dt>
              <dd className="truncate font-mono text-zinc-300">{cloud?.model ?? "-"}</dd>
            </div>
            <div className="flex items-center justify-between gap-2">
              <dt className="text-zinc-500">批译模型</dt>
              <dd className="truncate font-mono text-zinc-300">{cloud?.text_model ?? "-"}</dd>
            </div>
          </dl>
        ) : (
          <p className="px-2 py-1.5 text-xs text-amber-300/90">
            未检测到 DASHSCOPE_API_KEY。请在仓库根目录 .env 中写入密钥后重启后端，
            前端不提供密钥录入。
          </p>
        )}
      </div>
    </details>
  );
}

export function TopBar({
  capabilities,
  error,
  updatedAt,
  onRefresh,
  onNewTask,
}: TopBarProps) {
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

            <BailianChip capabilities={capabilities} />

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
