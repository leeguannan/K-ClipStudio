/** 顶部状态栏：轮询 GET /api/system/capabilities。 */

import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "../api/client";
import type { Capabilities } from "../types/api";

export interface CapabilitiesState {
  capabilities: Capabilities | null;
  error: string | null;
  loading: boolean;
  /** 最近一次成功刷新的时间戳（毫秒）。 */
  updatedAt: number | null;
  refresh: () => Promise<void>;
}

export function useCapabilities(pollMs = 5000): CapabilitiesState {
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const aliveRef = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const next = await api.getCapabilities();
      if (!aliveRef.current) return;
      setCapabilities(next);
      setError(null);
      setUpdatedAt(Date.now());
    } catch (cause) {
      if (!aliveRef.current) return;
      setError((cause as Error).message);
    } finally {
      if (aliveRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    void refresh();
    const timer = window.setInterval(() => void refresh(), pollMs);
    return () => {
      aliveRef.current = false;
      window.clearInterval(timer);
    };
  }, [pollMs, refresh]);

  return { capabilities, error, loading, updatedAt, refresh };
}
