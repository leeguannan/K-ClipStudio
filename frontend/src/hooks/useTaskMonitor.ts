/**
 * 任务 SSE 实时监控。
 *
 * 对接 GET /api/tasks/{id}/events（backend/app/orchestrator.py:stream_events）：
 * - 服务端先按 seq 回放历史事件，再订阅内存事件总线推送实时事件；
 * - 持久化事件 seq 从 1 递增，实时进度帧 seq 固定为 -1（不落盘、不参与去重）；
 * - completed / failed 事件后服务端主动结束流，前端据此关闭 EventSource。
 */

import { useCallback, useEffect, useRef, useState } from "react";

import type { TaskEvent, TaskStatus } from "../types/api";

export type SseState =
  | "idle"
  | "connecting"
  | "live"
  | "reconnecting"
  | "closed"
  | "error";

export interface TaskMonitor {
  /** 事件历史（按到达顺序，最新在尾部）。 */
  events: TaskEvent[];
  /** 来自 seq=-1 进度帧的实时进度，null 表示尚无进度帧。 */
  liveProgress: number | null;
  /** 来自 stage_change 事件的当前阶段。 */
  stage: TaskStatus | null;
  state: SseState;
  lastSeq: number;
  /** 手动重连（带 after_seq 续传，不丢事件）。 */
  reconnect: () => void;
  clearEvents: () => void;
}

const MAX_EVENTS = 800;

export function useTaskMonitor(
  taskId: string | null,
  onEvent?: (event: TaskEvent) => void,
): TaskMonitor {
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [liveProgress, setLiveProgress] = useState<number | null>(null);
  const [stage, setStage] = useState<TaskStatus | null>(null);
  const [state, setState] = useState<SseState>("idle");
  const [lastSeq, setLastSeq] = useState(0);
  const [restartToken, setRestartToken] = useState(0);

  const lastSeqRef = useRef(0);
  const onEventRef = useRef(onEvent);
  onEventRef.current = onEvent;

  // 切换任务时清空上一条任务的运行时状态。
  useEffect(() => {
    setEvents([]);
    setLiveProgress(null);
    setStage(null);
    setLastSeq(0);
    lastSeqRef.current = 0;
  }, [taskId]);

  useEffect(() => {
    if (!taskId) {
      setState("idle");
      return;
    }

    let source: EventSource | null = null;
    let closed = false;

    setState("connecting");
    source = new EventSource(
      `/api/tasks/${encodeURIComponent(taskId)}/events?after_seq=${lastSeqRef.current}`,
    );

    source.onopen = () => {
      if (!closed) setState("live");
    };

    source.onmessage = (message: MessageEvent<string>) => {
      let payload: TaskEvent;
      try {
        payload = JSON.parse(message.data) as TaskEvent;
      } catch {
        return;
      }

      // 仅持久化事件参与 seq 去重；seq=-1 的实时进度帧永不误杀。
      if (payload.seq > 0) {
        if (payload.seq <= lastSeqRef.current) return;
        lastSeqRef.current = payload.seq;
        setLastSeq(payload.seq);
      }

      if (payload.type === "progress") {
        const value = payload.data?.progress;
        if (typeof value === "number" && Number.isFinite(value)) {
          setLiveProgress(value);
        }
      }
      if (payload.type === "stage_change") {
        const value = payload.data?.stage;
        if (typeof value === "string") setStage(value as TaskStatus);
      }

      setEvents((prev) => {
        const next = prev.length >= MAX_EVENTS ? prev.slice(prev.length - MAX_EVENTS + 1) : prev.slice();
        next.push(payload);
        return next;
      });

      onEventRef.current?.(payload);

      if (payload.type === "completed" || payload.type === "failed") {
        closed = true;
        source?.close();
        setState("closed");
      }
    };

    source.onerror = () => {
      if (closed) return;
      setState(source?.readyState === EventSource.CLOSED ? "error" : "reconnecting");
    };

    return () => {
      closed = true;
      source?.close();
    };
  }, [taskId, restartToken]);

  const reconnect = useCallback(() => {
    setState("connecting");
    setRestartToken((token) => token + 1);
  }, []);

  const clearEvents = useCallback(() => setEvents([]), []);

  return {
    events,
    liveProgress,
    stage,
    state,
    lastSeq,
    reconnect,
    clearEvents,
  };
}
