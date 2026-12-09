"""删除任务端点冒烟：DELETE /api/tasks/{id} 的状态码与副作用自检。

用真实 FastAPI TestClient 打真实路由，但把 SQLite / 工作区指向临时目录，
避免污染仓库 data/。不发网络请求、不跑真实渲染。

覆盖场景：
    1) 不存在的任务 → 404；
    2) 运行中任务 → 409（不删目录、不删记录）；
    3) 终态任务 → 200：任务行、事件行、整个工作目录（含成片）全部清除；
    4) 工作目录越界（tasks_root 之外）→ 409 拒绝删除。
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="kclip-smoke-del-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "smoke.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

from app.db import Database  # noqa: E402
from app.main import _orchestrator, app  # noqa: E402
from app.schemas import EventType, TaskStatus  # noqa: E402

FAILED: list[str] = []
TASK_ID = "smoke-del-0001"
RUNNING_ID = "smoke-del-0002"
OUTSIDE_ID = "smoke-del-0003"
TASKS_ROOT = TMP / "workspace" / "tasks"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


async def seed() -> None:
    """写入三条任务：终态、运行中、工作目录越界。"""
    for task_id, workdir in (
        (TASK_ID, TASKS_ROOT / TASK_ID),
        (RUNNING_ID, TASKS_ROOT / RUNNING_ID),
        (OUTSIDE_ID, TMP / "outside" / OUTSIDE_ID),
    ):
        workdir.mkdir(parents=True, exist_ok=True)
        # 放两个文件，其中一个是成片：删除后必须一并消失。
        (workdir / "proxy_480p.mp4").write_bytes(b"\x00" * 1024)
        (workdir / "out_1080p.mp4").write_bytes(b"\x00" * 2048)

    db = Database()
    await db.connect()
    for task_id, workdir in (
        (TASK_ID, TASKS_ROOT / TASK_ID),
        (RUNNING_ID, TASKS_ROOT / RUNNING_ID),
        (OUTSIDE_ID, TMP / "outside" / OUTSIDE_ID),
    ):
        await db.create_task(
            task_id=task_id,
            source_url="https://example.invalid/video",
            workdir=str(workdir),
            cookies_path=None,
            output_preset="portrait_1080p",
            auto_pipeline=False,
            demucs_enabled=False,
            glossary={},
        )
    await db.update_task(
        TASK_ID,
        status=TaskStatus.COMPLETED,
        current_stage=TaskStatus.COMPLETED,
        progress=100.0,
        output_path=str(TASKS_ROOT / TASK_ID / "out_1080p.mp4"),
    )
    await db.update_task(
        RUNNING_ID,
        status=TaskStatus.RENDERING,
        current_stage=TaskStatus.RENDERING,
        progress=42.0,
    )
    # 事件行必须一并清除，否则会留下孤儿事件。
    await db.append_event(TASK_ID, EventType.LOG, "一条历史事件", {})
    await db.close()


asyncio.run(seed())

with TestClient(app) as client:
    # --- 1) 不存在的任务 → 404 ---
    r = client.delete("/api/tasks/no-such-task")
    check("DELETE 不存在的任务 → 404", r.status_code == 404, f"got {r.status_code} {r.text[:120]}")

    # --- 2) 运行中任务 → 409，且目录与记录都不动 ---
    _orchestrator._running.add(RUNNING_ID)
    r = client.delete(f"/api/tasks/{RUNNING_ID}")
    check(
        "DELETE 运行中任务 → 409",
        r.status_code == 409,
        f"got {r.status_code} {r.text[:120]}",
    )
    _orchestrator._running.discard(RUNNING_ID)
    still_there = (TASKS_ROOT / RUNNING_ID / "out_1080p.mp4").exists()
    check("409 后工作目录未被删除", still_there)

    # --- 3) 工作目录越界 → 409 ---
    r = client.delete(f"/api/tasks/{OUTSIDE_ID}")
    check(
        "DELETE 工作目录越界 → 409",
        r.status_code == 409,
        f"got {r.status_code} {r.text[:120]}",
    )
    check("越界目录未被删除", (TMP / "outside" / OUTSIDE_ID / "out_1080p.mp4").exists())

    # --- 4) 终态任务 → 200，记录/事件/目录全清 ---
    workdir = TASKS_ROOT / TASK_ID
    r = client.delete(f"/api/tasks/{TASK_ID}")
    check("DELETE 终态任务 → 200", r.status_code == 200, f"got {r.status_code} {r.text[:160]}")
    if r.status_code == 200:
        body = r.json()
        check(
            "返回体含 task_id / freed_bytes / deleted",
            body.get("task_id") == TASK_ID
            and body.get("deleted") is True
            and isinstance(body.get("freed_bytes"), int)
            and body["freed_bytes"] >= 3072,
            str(body)[:200],
        )

    check("任务行已从列表消失", all(t["id"] != TASK_ID for t in client.get("/api/tasks").json()))
    check("任务详情返回 404", client.get(f"/api/tasks/{TASK_ID}").status_code == 404)
    check("整个工作目录已删除（含成片）", not workdir.exists())
    check("成片文件已不存在", not (workdir / "out_1080p.mp4").exists())

    async def events_left() -> int:
        db = Database()
        await db.connect()
        rows = await db.get_events(TASK_ID, 0)
        await db.close()
        return len(rows)

    check("事件历史已清除（无孤儿事件）", asyncio.run(events_left()) == 0)

print()
if FAILED:
    print(f"SMOKE FAILED ({len(FAILED)}): " + "; ".join(FAILED))
    sys.exit(1)
print("SMOKE OK —— 全部通过")
