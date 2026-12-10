/**
 * 任务 SSE 实时监控。
 *
 * 对接 GET /api/tasks/{id}/events（backend/app/orchestrator.py:stream_events）：
 * - 服务端先按 seq 回放历史事件，再订阅内存事件总线推送实时事件；
 * - 持久化事件 seq 从 1 递增，实时进度帧 seq 固定为 -1（不落盘、不参与去重）；
 * - 服务端在回放或实时流中一旦遇到 completed / failed 事件就结束该流。
 *
 * 后端语义带来的两个坑，必须在前端兜住：
 * 1. 历史里残留上一轮的终态事件时，首次连接会在**回放阶段**被同一个终态事件
 *    截断，永远进不到实时阶段 —— 表现就是「点了渲染，页面毫无动静」；
 * 2. EventSource 自带的自动重连沿用旧 URL（after_seq 不变），会反复回放同一个
 *    历史终态事件，形成「连上 → 立刻被截断」的死循环。
 *
 * 因此本模块自己接管重连：
 * - 收到终态事件**不主动关闭连接**（任务结束 ≠ 事件流结束：断点重试后仍要能收到
 *   新一轮事件），只把游标推进到该终态事件的 seq；
 * - 服务端在终态处断流后，若已收到过终态事件就判定「事件流已结束」而**不再重连**
 *   （否则界面会一直停在「正在自动重连」），断点重试/新一轮渲染时由 reconnect()
 *   显式重开；
 * - 连接断开后按退避重建 EventSource，after_seq 取「已见最新 seq」，
 *   于是重连天然跨过历史终态事件，第二次连接即可进入实时阶段；
 * - 同一 seq 的终态事件只处理一次（游标去重 + terminalSeq 守卫），
 *   重连后不会再被同一个终态事件重复处理。
 *
 * 服务端权威状态快照（GET /api/tasks/{id}/events/state）：
 * - 连接建立前先取一次快照，拿到「最新事件序号」与「是否已终态」；
 * - 快照只用来做两件事：给界面一个可靠的游标显示，以及在**页面刚打开、
 *   还没收到任何事件**时就知道任务其实已经结束（不必等 SSE 回放走一遍）；
 * - 快照**不参与 after_seq 计算**：拿 last_event_seq 当续传起点会跳过历史
 *   回放，日志区会空掉——这正是要修的老毛病。
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "../api/client";
import type { TaskEvent, TaskEventState, TaskStatus } from "../types/api";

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
  /** 最近一次收到 SSE 帧的时间戳（毫秒），用于判断进度是否停滞。 */
  lastEventAt: number | null;
  /** 服务端权威状态快照（连接前取一次；取不到时为 null）。 */
  taskState: TaskEventState | null;
  /** 手动重连（带 after_seq 续传，不丢事件）。 */
  reconnect: () => void;
  clearEvents: () => void;
}

const MAX_EVENTS = 800;
/** 重连退避基数与上限（毫秒）。 */
const RECONNECT_BASE_MS = 1200;
const RECONNECT_MAX_MS = 10000;

export function useTaskMonitor(
  taskId: string | null,
  onEvent?: (event: TaskEvent) => void,
): TaskMonitor {
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [liveProgress, setLiveProgress] = useState<number | null>(null);
  const [stage, setStage] = useState<TaskStatus | null>(null);
  const [state, setState] = useState<SseState>("idle");
  const [lastSeq, setLastSeq] = useState(0);
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  const [taskState, setTaskState] = useState<TaskEventState | null>(null);
  const [restartToken, setRestartToken] = useState(0);

  /** 已见最新持久化事件 seq：既是去重基准，也是重连时的 after_seq 游标。 */
  const lastSeqRef = useRef(0);
  /** 最近一次终态事件的 seq：记住它，重连后同一个 seq 的终态不再重复处理。 */
  const terminalSeqRef = useRef(0);
  /** 是否已经收到过本轮的终态事件：终态后服务端必然断流，此时不再无限重连。 */
  const terminalReachedRef = useRef(false);
  /** 服务端权威快照给出的终态判定（连接前取一次）。 */
  const serverTerminalRef = useRef(false);
  /** 服务端终态事件的 seq：用于判断「已回放到终态」，避免误停新任务的重连。 */
  const serverTerminalSeqRef = useRef(0);
  const onEventRef = useRef(onEvent);
  onEventRef.current = onEvent;

  // 切换任务时清空上一条任务的运行时状态。
  useEffect(() => {
    setEvents([]);
    setLiveProgress(null);
    setStage(null);
    setLastSeq(0);
    setLastEventAt(null);
    setTaskState(null);
    lastSeqRef.current = 0;
    terminalSeqRef.current = 0;
    terminalReachedRef.current = false;
    serverTerminalRef.current = false;
    serverTerminalSeqRef.current = 0;
  }, [taskId]);

  useEffect(() => {
    if (!taskId) {
      setState("idle");
      return;
    }

    let source: EventSource | null = null;
    /** effect 已卸载：置位后所有回调直接返回，避免卸载后重建连接。 */
    let disposed = false;
    let retryTimer: number | null = null;
    /** 连续失败次数，用于退避。 */
    let attempt = 0;

    // 连接前先取服务端权威状态快照：对齐游标 + 立刻知道任务是否已经结束。
    // 快照是辅助信息，取失败不阻断 SSE（后端未升级 / 任务已删都属正常）。
    void (async () => {
      try {
        const snapshot = await api.getTaskEventState(taskId);
        if (disposed) return;
        setTaskState(snapshot);
        if (snapshot.terminal) {
          serverTerminalRef.current = true;
          serverTerminalSeqRef.current = snapshot.terminal_seq;
        }
        // 进度与阶段兜底：SSE 还没送来进度帧时，先用任务行上的值，
        // 免得刚打开页面进度条是空的。
        if (snapshot.progress > 0) {
          setLiveProgress((prev) => (prev === null ? snapshot.progress : prev));
        }
        if (snapshot.current_stage) {
          setStage((prev) => prev ?? snapshot.current_stage);
        }
      } catch {
        // 快照不可用不阻断事件流：SSE 本身就是完整的实时通道。
      }
    })();

    const clearTimer = () => {
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
        retryTimer = null;
      }
    };

    const scheduleReconnect = () => {
      if (disposed) return;
      clearTimer();
      attempt += 1;
      const delay = Math.min(RECONNECT_BASE_MS * attempt, RECONNECT_MAX_MS);
      setState("reconnecting");
      retryTimer = window.setTimeout(() => {
        retryTimer = null;
        connect();
      }, delay);
    };

    const connect = () => {
      if (disposed) return;
      source?.close();
      source = null;

      // after_seq 取「已见最新 seq」与「已见终态 seq」的较大者：终态事件的 seq
      // 已经被游标跨过，重连时不会再被同一个历史终态事件截断。
      const afterSeq = Math.max(lastSeqRef.current, terminalSeqRef.current);
      const src = new EventSource(
        `/api/tasks/${encodeURIComponent(taskId)}/events?after_seq=${afterSeq}`,
      );
      source = src;
      /** 本连接是否已作废（被新连接取代或已关闭）。 */
      let stale = false;

      setState((prev) => (prev === "live" ? "reconnecting" : "connecting"));

      src.onopen = () => {
        if (disposed || stale) return;
        attempt = 0;
        setState("live");
      };

      src.onmessage = (message: MessageEvent<string>) => {
        if (disposed || stale) return;
        let payload: TaskEvent;
        try {
          payload = JSON.parse(message.data) as TaskEvent;
        } catch {
          return;
        }
        setLastEventAt(Date.now());

        const isTerminal = payload.type === "completed" || payload.type === "failed";
        if (isTerminal) terminalReachedRef.current = true;

        // 同一 seq 的终态事件只处理一次：历史回放里重复出现的终态不再进日志，
        // 也不再触发任务列表刷新。
        if (isTerminal && payload.seq > 0 && payload.seq <= terminalSeqRef.current) {
          return;
        }

        // 仅持久化事件参与 seq 去重；seq=-1 的实时进度帧永不误杀。
        if (payload.seq > 0) {
          if (payload.seq <= lastSeqRef.current) return;
          lastSeqRef.current = payload.seq;
          setLastSeq(payload.seq);
          if (isTerminal) {
            terminalSeqRef.current = payload.seq;
          } else if (payload.seq > terminalSeqRef.current) {
            // 新一轮事件（断点重试 / 重新渲染）到达：解除「已终态」标记，
            // 恢复自动重连能力，否则这一轮中途断流就会永久停在「事件流已结束」。
            terminalReachedRef.current = false;
          }
          // 同理解除服务端快照给出的终态判定：新事件说明又开了一轮。
          if (payload.seq > serverTerminalSeqRef.current) {
            serverTerminalRef.current = false;
            serverTerminalSeqRef.current = 0;
          }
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
          // 进度帧（seq=-1）不进入日志列表：混剪/渲染阶段的段内细分会让一轮
          // 渲染产生上百条进度帧，把真正的阶段与错误事件淹没。进度由进度条承载。
          if (payload.type === "progress") return prev;
          const next = prev.length >= MAX_EVENTS ? prev.slice(prev.length - MAX_EVENTS + 1) : prev.slice();
          next.push(payload);
          return next;
        });

        onEventRef.current?.(payload);

        // 终态事件不关闭连接：服务端会自行结束该流，前端随后按新游标重连，
        // 断点重试产生的新事件仍能实时送达。
      };

      src.onerror = () => {
        if (disposed || stale) return;
        // 已被新连接取代的旧连接不再触发重连。
        if (source !== src) return;
        stale = true;
        src.close();
        source = null;
        // 已经收到终态事件：服务端在终态处必然结束该流，这不是故障，
        // 再无限重连只会让界面一直停在「正在自动重连」，反而掩盖真实状态。
        if (terminalReachedRef.current) {
          clearTimer();
          setState("closed");
          return;
        }
        // 服务端快照已判定终态，且我们已经把事件回放到那个终态 seq：
        // 说明这一轮确实结束了，同样不必再重连。
        if (
          serverTerminalRef.current &&
          serverTerminalSeqRef.current > 0 &&
          lastSeqRef.current >= serverTerminalSeqRef.current
        ) {
          clearTimer();
          setState("closed");
          return;
        }
        // 服务端断流 / 网络抖动都会走到这里：由我们接管重连，
        // 不用 EventSource 自带重连（它沿用旧 after_seq，会回放同一个历史终态）。
        scheduleReconnect();
      };
    };

    connect();

    return () => {
      disposed = true;
      clearTimer();
      source?.close();
      source = null;
    };
  }, [taskId, restartToken]);

  /**
   * 手动重连：递增 restartToken 让 effect 重跑，旧 effect 的 disposed / stale
   * 标志随旧连接一起丢弃，新连接从干净状态开始；游标（after_seq）保留，
   * 因此重连既不丢事件，也不会被同一个历史终态事件截断。
   */
  const reconnect = useCallback(() => {
    // 手动或新一轮渲染触发的重连：解除「已终态」标记，允许再次接收实时事件。
    // after_seq 游标（lastSeqRef）保留，因此新连接仍从终态之后开始，不会重放旧终态。
    terminalReachedRef.current = false;
    serverTerminalRef.current = false;
    serverTerminalSeqRef.current = 0;
    setState("reconnecting");
    setRestartToken((token) => token + 1);
  }, []);

  const clearEvents = useCallback(() => setEvents([]), []);

  return {
    events,
    liveProgress,
    stage,
    state,
    lastSeq,
    lastEventAt,
    taskState,
    reconnect,
    clearEvents,
  };
}
