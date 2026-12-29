"""FastAPI 接口层：任务生命周期、SSE 事件、断点重试、缓存治理与系统能力。

运行：
    uvicorn app.main:app --reload --port 8000
（在 backend/ 目录下执行，使 ``app`` 包可被导入。）

模块 1 暴露的端点：
    POST   /api/tasks                      创建并后台启动任务
    GET    /api/tasks                      任务列表
    GET    /api/tasks/{task_id}            任务详情
    GET    /api/tasks/{task_id}/events     SSE 实时进度/日志（?after_seq=N）
    POST   /api/tasks/{task_id}/retry      断点重试（仅 FAILED；body 可带 cookies_path）
    DELETE /api/tasks/{task_id}/cache      删原始大视频/音频缓存，仅留成片
    DELETE /api/tasks/{task_id}            彻底删除任务（记录+事件+工作目录）
    GET    /api/system/capabilities        工具链与磁盘能力探测
    GET    /api/system/login-sources       本机可用的浏览器登录态预设

模块 5 补齐的端点（对齐前端 api/client.ts）：
    PUT    /api/tasks/{task_id}/recipe     保存二创配方（人工校对）
    PUT    /api/tasks/{task_id}/subtitles  整体替换字幕（人工校对）
    POST   /api/tasks/{task_id}/trim       确认剪裁范围（去广告，人工剪裁关卡）
    POST   /api/tasks/{task_id}/render     触发渲染（从 RENDERING 阶段续跑）
    GET    /api/tasks/{task_id}/media/proxy 480p 代理视频（内联预览，支持 Range）
    GET    /api/tasks/{task_id}/download   1080p 成片（内联预览 + 另存）
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Iterator

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse

from .db import Database, default_db_path
from .env import load_dotenv
from .orchestrator import (
    CoverRenderError,
    CoverUnavailableError,
    Orchestrator,
    TaskConflictError,
    TaskNotFoundError,
)
from .schemas import (
    BgmTrackInfo,
    CoverTitleRequest,
    EventStreamState,
    LoginSourceInfo,
    NarrationPlanUpdate,
    PublishMeta,
    RecipePresetCreate,
    RecipePresetResponse,
    RecipePresetUpdate,
    RemixRecipe,
    SubtitlesUpdate,
    TaskCreate,
    TaskResponse,
    TaskRetryRequest,
    TrimRequest,
    TTSPreviewRequest,
)
from .workers import bgm as bgm_library
from .workers.downloader import VideoDownloader, discover_login_sources
from .workers.tts import BailianTTS, TTSError

# 启动装配前加载仓库根目录（及 backend/）的 .env：终端显式传入的环境变量
# 优先级更高，.env 只作补充。**绝不打印任何 .env 的值**（可能含 API Key）。
load_dotenv()


def _workspace_root() -> Path:
    """工作区根：环境变量优先，否则与 SQLite 同置于仓库根 data/ 下。"""
    env = os.environ.get("KCLIP_WORKSPACE")
    if env:
        return Path(env).expanduser()
    return default_db_path().parent


# 进程级单例装配。
_db = Database()
_downloader = VideoDownloader()
_orchestrator = Orchestrator(
    db=_db,
    downloader=_downloader,
    workspace_root=_workspace_root(),
)
# TTS 合成器独立装配：试听接口不需要任务上下文。
_tts = BailianTTS()


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _db.connect()
    # 启动即清理上次进程异常退出残留的“运行中”僵尸任务，统一转 FAILED 待重试。
    recovered = await _db.recover_interrupted_tasks()
    if recovered:
        logger.warning(
            "启动恢复：%d 个中断任务已标记为 FAILED，可断点重试", recovered
        )
    yield
    await _db.close()


app = FastAPI(title="K-ClipStudio API", version="0.1.0", lifespan=lifespan)

# 本地单机工具：放开本机来源便于前端开发联调；生产部署应收紧为具体域名。
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _not_found(task_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"任务不存在: {task_id}")


# ---- 任务生命周期 -------------------------------------------------------

@app.post("/api/tasks", response_model=TaskResponse, status_code=201)
async def create_task(body: TaskCreate) -> TaskResponse:
    # 可选：创建任务时套用已保存的配方方案作为初始配方。
    preset_recipe: RemixRecipe | None = None
    if body.recipe_preset_id:
        preset = await _db.get_recipe_preset(body.recipe_preset_id)
        if preset is None:
            raise HTTPException(
                status_code=404,
                detail=f"配方方案不存在: {body.recipe_preset_id}",
            )
        preset_recipe = preset.recipe
    task = await _orchestrator.create_task(
        source_url=body.source_url,
        cookies_path=body.cookies_path,
        output_preset=body.output_preset,
        auto_pipeline=body.auto_pipeline,
        # None = 未指定，交由服务端 KCLIP_DEFAULT_DEMUCS 决定（默认关闭）。
        demucs_enabled=body.demucs_enabled,
        glossary=body.glossary,
        pause_for_trim=body.pause_for_trim,
        source_language=body.source_language,
        creation_mode=body.creation_mode,
        use_platform_subtitles=body.use_platform_subtitles,
        tts_voice=body.tts_voice,
        recipe=preset_recipe,
        subtitle_source=body.subtitle_source,
        hardsub_roi=body.hardsub_roi,
    )
    # 后台跑流水线，请求立即返回，进度经 SSE 推送。
    _orchestrator.spawn_pipeline(task.id)
    return task


@app.get("/api/tasks", response_model=list[TaskResponse])
async def list_tasks() -> list[TaskResponse]:
    return await _db.list_tasks()


# ---- 二创配方方案（Recipe Presets） ------------------------------------

@app.get("/api/recipe-presets", response_model=list[RecipePresetResponse])
async def list_recipe_presets() -> list[RecipePresetResponse]:
    """列出全部配方方案（按 updated_at 倒序）。"""
    return await _db.list_recipe_presets()


@app.post("/api/recipe-presets", response_model=RecipePresetResponse, status_code=201)
async def create_recipe_preset(body: RecipePresetCreate) -> RecipePresetResponse:
    return await _db.create_recipe_preset(name=body.name, recipe=body.recipe)


@app.put("/api/recipe-presets/{preset_id}", response_model=RecipePresetResponse)
async def update_recipe_preset(
    preset_id: str, body: RecipePresetUpdate
) -> RecipePresetResponse:
    preset = await _db.update_recipe_preset(
        preset_id, name=body.name, recipe=body.recipe
    )
    if preset is None:
        raise HTTPException(status_code=404, detail=f"配方方案不存在: {preset_id}")
    return preset


@app.delete("/api/recipe-presets/{preset_id}")
async def delete_recipe_preset(preset_id: str) -> dict:
    deleted = await _db.delete_recipe_preset(preset_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"配方方案不存在: {preset_id}")
    return {"deleted": True, "id": preset_id}


@app.get("/api/tasks/{task_id}", response_model=TaskResponse)
async def get_task(task_id: str) -> TaskResponse:
    task = await _db.get_task(task_id)
    if task is None:
        raise _not_found(task_id)
    return task


@app.get("/api/tasks/{task_id}/events")
async def task_events(
    task_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0, description="只推送该序号之后的事件"),
) -> StreamingResponse:
    # 在建立流之前先校验存在性，使 404 以正常状态码返回而非埋进 SSE 帧。
    if await _db.get_task(task_id) is None:
        raise _not_found(task_id)
    # 标准 SSE 续传：客户端断线重连时可用 Last-Event-ID 头回报最后收到的
    # 序号（服务端每帧带 id: <seq>）。与显式 after_seq 取较大者，
    # 谁更靠后就从谁之后继续，避免重复回放与漏事件。
    cursor = after_seq
    raw_last_id = request.headers.get("last-event-id")
    if raw_last_id:
        try:
            cursor = max(cursor, int(raw_last_id))
        except ValueError:
            # 非法头按未提供处理，不让连接直接失败。
            pass
    return StreamingResponse(
        _orchestrator.stream_events(task_id, after_seq=cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用反向代理缓冲，保证事件即时下发
        },
    )


@app.get("/api/tasks/{task_id}/events/state", response_model=EventStreamState)
async def task_event_state(task_id: str) -> EventStreamState:
    """事件流权威状态快照：最新事件游标 + 是否已终态。

    客户端在建立 SSE 连接前先取它，就能对齐游标并知道任务是否已经结束，
    不必依赖浏览器自己记 seq，也不必把整段历史回放一遍来试探。
    """
    try:
        return await _orchestrator.event_state(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None


@app.post("/api/tasks/{task_id}/retry", response_model=TaskResponse)
async def retry_task(
    task_id: str, body: TaskRetryRequest | None = None
) -> TaskResponse:
    """断点重试：从失败阶段重新开始，已完成阶段直接复用产物。

    请求体可选：带 ``cookies_path`` 时先更新登录态再续跑（反爬拦截的
    典型补救路径）。
    """
    cookies_path = body.cookies_path if body is not None else None
    try:
        return await _orchestrator.retry(task_id, cookies_path=cookies_path)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.get("/api/system/login-sources", response_model=list[LoginSourceInfo])
async def list_login_sources() -> list[LoginSourceInfo]:
    """列出本机真正带 cookie 库的浏览器实例，供登录态字段做预设下拉。

    只返回规格与路径，绝不返回任何 cookie 内容。
    """
    return [LoginSourceInfo(**item) for item in discover_login_sources()]


@app.delete("/api/tasks/{task_id}/cache")
async def clear_task_cache(task_id: str) -> dict:
    try:
        return await _orchestrator.clear_cache(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: str) -> dict:
    """彻底删除任务：数据库记录 + 事件历史 + 整个工作目录（含成片）。

    不可逆操作，前端需二次确认。运行中的任务返回 409。
    """
    try:
        return await _orchestrator.delete_task(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


# ---- 人工校对与渲染 -------------------------------------------------------

@app.put("/api/tasks/{task_id}/recipe", response_model=TaskResponse)
async def update_task_recipe(task_id: str, body: RemixRecipe) -> TaskResponse:
    """保存二创配方（人工校对阶段）；运行中的任务返回 409。"""
    try:
        return await _orchestrator.update_recipe(task_id, body)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.put("/api/tasks/{task_id}/subtitles", response_model=TaskResponse)
async def update_task_subtitles(
    task_id: str, body: SubtitlesUpdate
) -> TaskResponse:
    """整体替换字幕（人工校对阶段）；请求体形状为 {"subtitles": [...]}。"""
    try:
        return await _orchestrator.update_subtitles(task_id, body.subtitles)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.post("/api/tasks/{task_id}/publish-meta", response_model=TaskResponse)
async def generate_task_publish_meta(task_id: str) -> TaskResponse:
    """基于当前字幕重新生成发布文案（标题/简介/标签）。

    老任务或人工校对过的任务都可以调用：取库里最新 ``subtitles`` 与
    ``video_meta.json`` 重算并持久化。运行中的任务、无字幕的任务返回 409。
    """
    try:
        return await _orchestrator.generate_publish_meta(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.put("/api/tasks/{task_id}/publish-meta", response_model=TaskResponse)
async def update_task_publish_meta(
    task_id: str, body: PublishMeta
) -> TaskResponse:
    """保存人工微调后的发布文案；运行中的任务返回 409。"""
    try:
        return await _orchestrator.save_publish_meta(task_id, body)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.put("/api/tasks/{task_id}/narration", response_model=TaskResponse)
async def update_task_narration(
    task_id: str, body: NarrationPlanUpdate
) -> TaskResponse:
    """保存人工调整后的解说分镜脚本；运行中的任务返回 409。"""
    try:
        return await _orchestrator.update_narration(
            task_id, body.segments, body.tts_voice
        )
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.post("/api/tts/preview")
async def preview_tts(body: TTSPreviewRequest) -> Response:
    """试听解说音色：返回一段标准 WAV 音频字节。"""
    if not _tts.is_configured():
        raise HTTPException(
            status_code=400,
            detail="未配置 DASHSCOPE_API_KEY，无法试听音色",
        )
    try:
        wav_bytes = await _tts.synthesize_preview_bytes(
            voice=body.voice, text=body.text
        )
    except TTSError as exc:
        # 百炼侧的错误统一按 502 归类：本地配置没问题，是上游合成失败。
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return Response(content=wav_bytes, media_type="audio/wav")


@app.post("/api/tasks/{task_id}/trim", response_model=TaskResponse)
async def trim_task(task_id: str, body: TrimRequest) -> TaskResponse:
    """确认剪裁范围（或跳过剪裁保留全片），放行进入听译阶段。

    只落盘剪裁计划与状态推进，物理裁剪在随后的 AUDIO_PROCESSING 阶段执行，
    因此本请求立即返回，不阻塞在 ffmpeg 上。
    """
    try:
        return await _orchestrator.confirm_trim(task_id, body)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.post("/api/tasks/{task_id}/render", response_model=TaskResponse)
async def render_task(task_id: str) -> TaskResponse:
    """触发渲染：清错误标记并从 RENDERING 阶段重启流水线。"""
    try:
        return await _orchestrator.trigger_render(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


# ---- 媒体输出 -------------------------------------------------------------

@app.get("/api/tasks/{task_id}/media/proxy")
async def task_media_proxy(task_id: str) -> FileResponse:
    """480p 代理视频：供前端 <video> 内联预览与拖拽定位（支持 Range 请求）。"""
    task = await _db.get_task(task_id)
    if task is None:
        raise _not_found(task_id)
    if not task.proxy_path:
        raise HTTPException(status_code=404, detail="代理视频尚未生成")
    path = Path(task.proxy_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="代理视频已被清理")
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/tasks/{task_id}/download")
async def download_task(task_id: str) -> FileResponse:
    """1080p 成片：既供 <video> 内联预览，也供 <a download> 另存。"""
    task = await _db.get_task(task_id)
    if task is None:
        raise _not_found(task_id)
    if not task.output_path:
        raise HTTPException(status_code=404, detail="成片尚未生成")
    path = Path(task.output_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="成片已被清理")
    # 不写死 Content-Disposition: attachment —— 前端 <video> 需要内联播放，
    # 下载文件名由 <a download="..."> 属性决定。
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/tasks/{task_id}/cover")
async def task_cover(task_id: str) -> FileResponse:
    """封面图：本机 FFmpeg 选帧合成的 jpg，供前端展示与另存。"""
    task = await _db.get_task(task_id)
    if task is None:
        raise _not_found(task_id)
    if not task.cover_path:
        raise HTTPException(status_code=404, detail="封面尚未生成")
    path = Path(task.cover_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="封面已被清理")
    # 不缓存：封面会被重新生成同名覆盖，缓存会把旧图一直发下去。
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"}
    )


@app.post("/api/tasks/{task_id}/cover")
async def regenerate_task_cover(task_id: str, body: CoverTitleRequest) -> dict:
    """按用户手填的标题重新生成封面图（纯本地 FFmpeg，不调用任何模型）。"""
    try:
        return await _orchestrator.regenerate_cover(task_id, body.title)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except CoverUnavailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except CoverRenderError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


# ---- 系统能力 -----------------------------------------------------------

@app.get("/api/system/capabilities")
async def system_capabilities() -> dict:
    return await _orchestrator.detect_capabilities()


@app.get("/api/system/bgm-tracks", response_model=list[BgmTrackInfo])
async def list_bgm_tracks() -> list[BgmTrackInfo]:
    """列出内置 BGM 曲库，供配方面板选曲。

    曲目随产品分发（Mixkit Free License：可商用、无需署名），
    这里只暴露曲库元数据，不返回任何文件路径。
    """
    return [BgmTrackInfo(**track.to_dict()) for track in bgm_library.list_tracks()]


def _bgm_audio_response(track: bgm_library.BgmTrack, request: Request) -> Response:
    """BGM 试听音频响应：**带 Range 支持**，浏览器才能秒开并拖动进度。

    浏览器 ``<audio>`` 播放时默认发 ``Range: bytes=...``；直接用 FileResponse
    会整文件 200 返回（几 MB 的 mp3 尚可忍受，但没法 seek）。
    """
    path = track.path
    size = path.stat().st_size
    media_type = "audio/mpeg"
    filename = f"{track.key}.mp3"

    range_header = request.headers.get("range") or ""
    if not range_header.startswith("bytes="):
        return FileResponse(path, media_type=media_type, filename=filename)

    spec = range_header[len("bytes=") :].split(",")[0].strip()
    start_raw, _, end_raw = spec.partition("-")
    try:
        start = int(start_raw) if start_raw else 0
        end = int(end_raw) if end_raw else size - 1
    except ValueError:
        return FileResponse(path, media_type=media_type, filename=filename)
    if start >= size or start > end:
        return Response(
            status_code=416, headers={"Content-Range": f"bytes */{size}"}
        )
    end = min(end, size - 1)
    length = end - start + 1

    def _iter() -> "Iterator[bytes]":
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        _iter(),
        status_code=206,
        media_type=media_type,
        headers={
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
        },
    )


@app.get("/api/system/bgm-tracks/{key}/audio")
async def bgm_track_audio(key: str, request: Request) -> Response:
    """BGM 试听音频流（支持 Range 断点续传）。"""
    track = bgm_library.get_track(key)
    if track is None:
        raise HTTPException(status_code=404, detail="BGM 曲目不存在")
    return _bgm_audio_response(track, request)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
