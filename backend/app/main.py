"""FastAPI 接口层：任务生命周期、SSE 事件、断点重试、缓存治理与系统能力。

运行：
    uvicorn app.main:app --reload --port 8000
（在 backend/ 目录下执行，使 ``app`` 包可被导入。）

模块 1 暴露的端点：
    POST   /api/tasks                      创建并后台启动任务
    GET    /api/tasks                      任务列表
    GET    /api/tasks/{task_id}            任务详情
    GET    /api/tasks/{task_id}/events     SSE 实时进度/日志（?after_seq=N）
    POST   /api/tasks/{task_id}/retry      断点重试（仅 FAILED）
    DELETE /api/tasks/{task_id}/cache      删原始大视频/音频缓存，仅留成片
    GET    /api/system/capabilities        工具链与磁盘能力探测
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from .db import Database, default_db_path
from .orchestrator import (
    Orchestrator,
    TaskConflictError,
    TaskNotFoundError,
)
from .schemas import TaskCreate, TaskResponse
from .workers.downloader import VideoDownloader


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
    task = await _orchestrator.create_task(
        source_url=body.source_url,
        cookies_path=body.cookies_path,
        output_preset=body.output_preset,
        auto_pipeline=body.auto_pipeline,
        demucs_enabled=body.demucs_enabled,
        glossary=body.glossary,
    )
    # 后台跑流水线，请求立即返回，进度经 SSE 推送。
    _orchestrator.spawn_pipeline(task.id)
    return task


@app.get("/api/tasks", response_model=list[TaskResponse])
async def list_tasks() -> list[TaskResponse]:
    return await _db.list_tasks()


@app.get("/api/tasks/{task_id}", response_model=TaskResponse)
async def get_task(task_id: str) -> TaskResponse:
    task = await _db.get_task(task_id)
    if task is None:
        raise _not_found(task_id)
    return task


@app.get("/api/tasks/{task_id}/events")
async def task_events(
    task_id: str,
    after_seq: int = Query(default=0, ge=0, description="只推送该序号之后的事件"),
) -> StreamingResponse:
    # 在建立流之前先校验存在性，使 404 以正常状态码返回而非埋进 SSE 帧。
    if await _db.get_task(task_id) is None:
        raise _not_found(task_id)
    return StreamingResponse(
        _orchestrator.stream_events(task_id, after_seq=after_seq),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用反向代理缓冲，保证事件即时下发
        },
    )


@app.post("/api/tasks/{task_id}/retry", response_model=TaskResponse)
async def retry_task(task_id: str) -> TaskResponse:
    try:
        return await _orchestrator.retry(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@app.delete("/api/tasks/{task_id}/cache")
async def clear_task_cache(task_id: str) -> dict:
    try:
        return await _orchestrator.clear_cache(task_id)
    except TaskNotFoundError:
        raise _not_found(task_id) from None
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


# ---- 系统能力 -----------------------------------------------------------

@app.get("/api/system/capabilities")
async def system_capabilities() -> dict:
    return await _orchestrator.detect_capabilities()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
