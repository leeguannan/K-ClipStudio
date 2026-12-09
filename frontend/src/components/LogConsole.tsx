/**
 * 终端滚动日志控制台。
 *
 * 数据来源：GET /api/tasks/{id}/events 的 SSE 帧（log / error / stage_change /
 * progress / completed / failed 六类）。组件完全受控，不自行建立连接。
 */

import { useEffect, useRef } from "react";
import { Eraser, Terminal } from "lucide-react";

import type { TaskEvent, TaskEventType } from "../types/api";

export interface LogConsoleProps {
  events: TaskEvent[];
  onClear?: () => void;
}

const TYPE_STYLES: Record<TaskEventType, string> = {
  stage_change: "text-sky-300",
  progress: "text-zinc-500",
  log: "text-zinc-300",
  error: "text-rose-400",
  completed: "text-emerald-400",
  failed: "text-rose-400",
};

const TYPE_LABELS: Record<TaskEventType, string> = {
  stage_change: "stage",
  progress: "tick",
  log: "log",
  error: "err ",
  completed: "done",
  failed: "fail",
};

export function LogConsole({ events, onClear }: LogConsoleProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  /** 用户手动上滚查看历史时暂停自动跟随。 */
  const stickRef = useRef(true);

  useEffect(() => {
    const node = scrollRef.current;
    if (!node || !stickRef.current) return;
    node.scrollTop = node.scrollHeight;
  }, [events]);

  const handleScroll = () => {
    const node = scrollRef.current;
    if (!node) return;
    const distance = node.scrollHeight - node.scrollTop - node.clientHeight;
    stickRef.current = distance < 48;
  };

  return (
    <div className="studio-panel flex min-h-0 flex-1 flex-col overflow-hidden">
      <header className="flex items-center justify-between border-b border-zinc-800 px-4 py-2.5">
        <h3 className="flex items-center gap-2 text-xs font-semibold uppercase tracking-[0.14em] text-zinc-400">
          <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
          实时日志
          <span className="font-mono text-[10px] normal-case tracking-normal text-zinc-600">
            {events.length} 条
          </span>
        </h3>
        {onClear ? (
          <button type="button" onClick={onClear} className="studio-btn px-2 py-1 text-xs">
            <Eraser className="h-3 w-3" />
            清空
          </button>
        ) : null}
      </header>

      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="min-h-0 flex-1 overflow-y-auto bg-zinc-950/70 px-3 py-2.5 font-mono text-[11px] leading-relaxed"
      >
        {events.length === 0 ? (
          <p className="py-6 text-center text-zinc-600">
            暂无事件。选中任务后事件流会自动接入。
          </p>
        ) : (
          <ul className="space-y-0.5">
            {events.map((event, index) => (
              <li key={`${event.seq}-${index}`} className="flex gap-2">
                <span className="shrink-0 text-zinc-700">
                  {event.seq > 0 ? `#${event.seq}` : "·"}
                </span>
                <span className={`shrink-0 ${TYPE_STYLES[event.type]}`}>
                  {TYPE_LABELS[event.type]}
                </span>
                <span
                  className={`min-w-0 break-words ${
                    event.type === "error" || event.type === "failed"
                      ? "text-rose-300"
                      : event.type === "progress"
                        ? "text-zinc-500"
                        : "text-zinc-300"
                  }`}
                >
                  {event.message || "—"}
                </span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
