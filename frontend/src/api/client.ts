/**
 * 后端 API 客户端。所有请求走 Vite 代理的同源 `/api` 前缀。
 *
 * 端点归属（backend/app/main.py 已实现）：
 *   已实现：GET/POST /api/tasks、GET /api/tasks/{id}、GET /api/tasks/{id}/events、
 *           GET /api/tasks/{id}/events/state（事件流权威状态快照）、
 *           POST /api/tasks/{id}/retry、DELETE /api/tasks/{id}/cache、
 *           GET /api/system/capabilities、GET /api/system/login-sources、
 *           PUT /api/tasks/{id}/recipe、PUT /api/tasks/{id}/subtitles、
 *           POST /api/tasks/{id}/trim、POST /api/tasks/{id}/render、
 *           GET /api/tasks/{id}/media/proxy、
 *           GET /api/tasks/{id}/download、DELETE /api/tasks/{id}、
 *           PUT /api/tasks/{id}/narration、POST /api/tts/preview、
 *           POST/PUT /api/tasks/{id}/publish-meta
 * 调用方仍须据 ApiError.status 优雅降级（如任务运行中返回 409、产物缺失返回 404）。
 */

import type {
  BgmTrack,
  CacheClearResult,
  Capabilities,
  CoverResult,
  LoginSourceInfo,
  NarrationSegment,
  PublishMeta,
  RecipePreset,
  RemixRecipe,
  SubtitleItem,
  TaskCreate,
  TaskDeleteResult,
  TaskEventState,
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

  /**
   * 取事件流权威状态：最新事件游标 + 是否已终态。
   *
   * 在建立 SSE 连接前调用，即可对齐游标并知道任务是否已经结束，
   * 不必依赖浏览器自己记 seq，也不必把整段历史回放一遍来试探。
   */
  getTaskEventState(taskId: string): Promise<TaskEventState> {
    return request<TaskEventState>(`/tasks/${encodeURIComponent(taskId)}/events/state`);
  },

  createTask(body: TaskCreate): Promise<TaskResponse> {
    return request<TaskResponse>("/tasks", {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  /**
   * 断点重试：从失败阶段重新开始，已完成阶段直接复用产物。
   *
   * `cookiesPath` 用于在重试前补登录态——下载阶段的反爬拦截
   * （YouTube "Sign in to confirm you're not a bot"）最常见的补救方式；
   * 不传则沿用任务原有登录态。
   */
  retryTask(taskId: string, cookiesPath?: string): Promise<TaskResponse> {
    const body =
      cookiesPath && cookiesPath.trim()
        ? { cookies_path: cookiesPath.trim() }
        : undefined;
    return request<TaskResponse>(`/tasks/${encodeURIComponent(taskId)}/retry`, {
      method: "POST",
      ...(body ? { body: JSON.stringify(body) } : {}),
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

  /**
   * 列出本机真正带 cookie 库的浏览器实例，供登录态字段做预设下拉。
   *
   * 后端只返回规格与路径，不含任何 cookie 内容。
   */
  listLoginSources(): Promise<LoginSourceInfo[]> {
    return request<LoginSourceInfo[]>("/system/login-sources");
  },

  /**
   * 列出内置 BGM 曲库（随产品分发的免版权曲目），供配方面板选曲。
   *
   * 只返回曲目元数据（key/曲名/曲风/时长/许可），不含文件路径。
   */
  listBgmTracks(): Promise<BgmTrack[]> {
    return request<BgmTrack[]>("/system/bgm-tracks");
  },

  /**
   * BGM 试听音频地址（后端支持 Range 断点续传）。
   *
   * 直接给 `<audio>` 用，不走 JSON 封装。
   */
  bgmTrackAudioUrl(key: string): string {
    return `/api/system/bgm-tracks/${encodeURIComponent(key)}/audio`;
  },

  // ---- 二创配方方案（Recipe Presets）-----------------------------------

  /** 列出全部配方方案（按 updated_at 倒序）。 */
  listRecipePresets(): Promise<RecipePreset[]> {
    return request<RecipePreset[]>("/recipe-presets");
  },

  /** 新建配方方案（name 去首尾空白后 1~40 字，空名返回 422）。 */
  createRecipePreset(name: string, recipe: RemixRecipe): Promise<RecipePreset> {
    return request<RecipePreset>("/recipe-presets", {
      method: "POST",
      body: JSON.stringify({ name, recipe }),
    });
  },

  /** 覆盖更新配方方案（不存在返回 404）。 */
  updateRecipePreset(name: string, recipe: RemixRecipe, id: string): Promise<RecipePreset> {
    return request<RecipePreset>(`/recipe-presets/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify({ name, recipe }),
    });
  },

  /** 删除配方方案（不存在返回 404）。 */
  deleteRecipePreset(id: string): Promise<{ deleted: boolean; id: string }> {
    return request<{ deleted: boolean; id: string }>(
      `/recipe-presets/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    );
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
   * 基于当前字幕重新生成发布文案（标题 / 简介 / 标签）。
   *
   * 老任务与人工校对过的任务都可以调用：后端取库里最新的 subtitles 重算。
   * 运行中的任务、尚未生成字幕的任务返回 409。
   */
  generatePublishMeta(taskId: string): Promise<TaskResponse> {
    return request<TaskResponse>(
      `/tasks/${encodeURIComponent(taskId)}/publish-meta`,
      { method: "POST" },
    );
  },

  /**
   * 保存人工微调后的发布文案。
   *
   * 运行中的任务返回 409。
   */
  savePublishMeta(taskId: string, body: PublishMeta): Promise<TaskResponse> {
    return request<TaskResponse>(
      `/tasks/${encodeURIComponent(taskId)}/publish-meta`,
      {
        method: "PUT",
        body: JSON.stringify(body),
      },
    );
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

  /**
   * 封面图地址（本机 FFmpeg 选帧合成）。
   *
   * 任务尚未渲染出封面时后端返回 404，前端按「无封面」降级。
   */
  coverUrl(taskId: string): string {
    return `/api/tasks/${encodeURIComponent(taskId)}/cover`;
  },

  /**
   * 按用户手填的标题重新生成封面图。
   *
   * 纯本地 FFmpeg 合成（选帧 + 叠字），不调用任何模型；成片已被清理时
   * 后端返回 404。
   */
  regenerateCover(taskId: string, title: string): Promise<CoverResult> {
    return request<CoverResult>(`/tasks/${encodeURIComponent(taskId)}/cover`, {
      method: "POST",
      body: JSON.stringify({ title }),
    });
  },
};
