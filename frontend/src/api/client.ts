/**
 * 后端 API 客户端。所有请求走 Vite 代理的同源 `/api` 前缀。
 *
 * 端点归属（backend/app/main.py 已实现）：
 *   已实现：GET/POST /api/tasks、GET /api/tasks/{id}、GET /api/tasks/{id}/events、
 *           POST /api/tasks/{id}/retry、DELETE /api/tasks/{id}/cache、
 *           GET /api/system/capabilities、
 *           PUT /api/tasks/{id}/recipe、PUT /api/tasks/{id}/subtitles、
 *           POST /api/tasks/{id}/trim、POST /api/tasks/{id}/render、
 *           GET /api/tasks/{id}/media/proxy、
 *           GET /api/tasks/{id}/download、DELETE /api/tasks/{id}、
 *           PUT /api/tasks/{id}/narration、POST /api/tts/preview
 * 调用方仍须据 ApiError.status 优雅降级（如任务运行中返回 409、产物缺失返回 404）。
 */

import type {
  CacheClearResult,
  Capabilities,
  NarrationSegment,
  RemixRecipe,
  SubtitleItem,
  TaskCreate,
  TaskDeleteResult,
  TaskResponse,
  TrimRequest,
} from "../types/api";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }

  /** 后端模块尚未落地时给出的可读提示。 */
  get isNotImplemented(): boolean {
    return this.status === 404 || this.status === 405;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      ...init,
      headers: {
        Accept: "application/json",
        ...(init?.body ? { "Content-Type": "application/json" } : {}),
        ...init?.headers,
      },
    });
  } catch (cause) {
    throw new ApiError(0, `无法连接后端服务：${(cause as Error).message}`);
  }

  if (!response.ok) {
    throw new ApiError(response.status, await extractDetail(response));
  }

  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

async function extractDetail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (body.detail) return JSON.stringify(body.detail);
  } catch {
    /* 非 JSON 错误体，走状态码兜底 */
  }
  return `请求失败（HTTP ${response.status}）`;
}

export const api = {
  // ---- 任务生命周期 -----------------------------------------------------

  listTasks(): Promise<TaskResponse[]> {
    return request<TaskResponse[]>("/tasks");
  },

  getTask(taskId: string): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}`);
  },

  createTask(body: TaskCreate): Promise<TaskResponse> {
    return request<TaskResponse>("/tasks", {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  retryTask(taskId: string): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/retry`, {
      method: "POST",
    });
  },

  clearCache(taskId: string): Promise<CacheClearResult> {
    return request<CacheClearResult>(`/tasks/${encodeURIComponent(taskId)}/cache`, {
      method: "DELETE",
    });
  },

  /** 彻底删除任务：记录 + 事件 + 整个工作目录（含成片，不可恢复）。 */
  deleteTask(taskId: string): Promise<TaskDeleteResult> {
    return request<TaskDeleteResult>(`/tasks/${encodeURIComponent(taskId)}`, {
      method: "DELETE",
    });
  },

  // ---- 系统能力 ---------------------------------------------------------

  getCapabilities(): Promise<Capabilities> {
    return request<Capabilities>("/system/capabilities");
  },

  // ---- 预留端点（后端对应模块落地后即可用）------------------------------

  saveRecipe(taskId: string, recipe: RemixRecipe): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/recipe`, {
      method: "PUT",
      body: JSON.stringify(recipe),
    });
  },

  saveSubtitles(taskId: string, subtitles: SubtitleItem[]): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/subtitles`, {
      method: "PUT",
      body: JSON.stringify({ subtitles }),
    });
  },

  /**
   * 保存人工调整后的解说分镜脚本。
   *
   * 后端会做 id 连续化落库；运行中的任务返回 409。
   */
  updateNarration(
    taskId: string,
    body: { segments: NarrationSegment[]; tts_voice?: string },
  ): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/narration`, {
      method: "PUT",
      body: JSON.stringify(body),
    });
  },

  /**
   * 试听解说音色：返回一段 WAV 音频字节，供 `<audio>` 直接播放。
   *
   * 与其他端点不同，这里返回 Blob 而不是 JSON。
   */
  async previewTts(voice: string, text?: string): Promise<Blob> {
    let response: Response;
    try {
      response = await fetch("/api/tts/preview", {
        method: "POST",
        headers: {
          Accept: "audio/wav",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ voice, text }),
      });
    } catch (cause) {
      throw new ApiError(0, `无法连接后端服务：${(cause as Error).message}`);
    }
    if (!response.ok) {
      throw new ApiError(response.status, await extractDetail(response));
    }
    return await response.blob();
  },

  /**
   * 确认剪裁范围（或跳过剪裁保留全片）。
   *
   * 后端只落盘剪裁计划并推进状态，物理裁剪在随后的音频处理阶段执行，
   * 因此本请求立即返回，不会阻塞在 ffmpeg 上。
   */
  trimTask(taskId: string, body: TrimRequest): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/trim`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  renderTask(taskId: string): Promise<TaskResponse> {
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/render`, {
      method: "POST",
    });
  },

  /** 代理预览流地址，供 <video> 直接消费。 */
  proxyStreamUrl(taskId: string): string {
    return `/api/tasks/${encodeURIComponent(taskId)}/media/proxy`;
  },

  /** 1080p 成片地址：在线预览与下载共用。 */
  downloadUrl(taskId: string): string {
    return `/api/tasks/${encodeURIComponent(taskId)}/download`;
  },
};
