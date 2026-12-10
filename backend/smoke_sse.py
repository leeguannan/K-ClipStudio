"""SSE 事件流冒烟：回放完整性、续传游标、实时终态断流、进度帧不推进游标。

对应后端 `app/orchestrator.py:stream_events`：

- 历史回放**不得**被历史里的终态事件截断（否则页面一刷新就只剩第一轮之前的历史，
  断点重试与新一轮事件全部看不到）；
- ``after_seq`` 续传只给 seq 更大的事件；
- 实时阶段收到终态事件后结束该流；
- 实时进度帧（seq=-1）照常送达，但不推进去重游标。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="kclip-sse-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "sse.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.db import Database  # noqa: E402
from app.orchestrator import Orchestrator, _sse_format  # noqa: E402
from app.schemas import EventType  # noqa: E402
from app.workers.downloader import VideoDownloader  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


def _parse(frame: str) -> dict:
    """把一帧 SSE 文本解析成事件字典。"""
    for line in frame.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return {}


async def _collect(agen, limit: int, timeout: float = 1.0) -> list[dict]:
    """最多取 limit 帧；取不到（流结束或超时）就停。"""
    out: list[dict] = []
    for _ in range(limit):
        try:
            frame = await asyncio.wait_for(agen.__anext__(), timeout=timeout)
        except (StopAsyncIteration, asyncio.TimeoutError):
            break
        out.append(_parse(frame))
    return out


async def _raises_task_not_found(orch: Orchestrator) -> bool:
    """未知任务的状态快照必须抛 TaskNotFoundError（而不是返回空快照）。"""
    from app.orchestrator import TaskNotFoundError

    try:
        await orch.event_state("not-a-real-task")
    except TaskNotFoundError:
        return True
    except Exception:
        return False
    return False


async def main() -> int:
    db = Database()
    await db.connect()
    orch = Orchestrator(
        db=db,
        downloader=VideoDownloader(),
        workspace_root=TMP / "workspace",
    )
    task_id = "sse-test-0001"
    await db.create_task(task_id, "https://example.com/x", str(TMP / "work"), None)

    # 历史事件：中间夹一个 failed 终态，后面还有新一轮的事件。
    await db.append_event(task_id, EventType.LOG, "任务已创建")
    await db.append_event(task_id, EventType.FAILED, "第一轮失败")
    await db.append_event(task_id, EventType.LOG, "断点重试")
    await db.append_event(task_id, EventType.COMPLETED, "任务完成")

    frames = await _collect(orch.stream_events(task_id, 0), limit=6)
    seqs = [f.get("seq") for f in frames]
    check(
        "历史回放不被终态事件截断（after_seq=0 一次给全 4 条）",
        seqs == [1, 2, 3, 4],
        f"seqs={seqs}",
    )

    frames = await _collect(orch.stream_events(task_id, 2), limit=6)
    seqs = [f.get("seq") for f in frames]
    check("after_seq 续传只给 seq 更大的事件", seqs == [3, 4], f"seqs={seqs}")

    # 实时阶段：进度帧（seq=-1）照常送达且不推进游标，终态事件之后流结束。
    agen = orch.stream_events(task_id, 4)
    received: list[dict] = []

    async def _pump() -> None:
        try:
            while True:
                received.append(_parse(await agen.__anext__()))
        except StopAsyncIteration:
            pass

    pump = asyncio.create_task(_pump())
    await asyncio.sleep(0.2)
    orch.bus.publish(
        task_id,
        {
            "seq": -1,
            "task_id": task_id,
            "type": "progress",
            "message": "混剪中",
            "data": {"progress": 30.0},
        },
    )
    await asyncio.sleep(0.2)
    orch.bus.publish(
        task_id,
        {
            "seq": 5,
            "task_id": task_id,
            "type": "completed",
            "message": "第二轮完成",
            "data": {},
        },
    )
    try:
        await asyncio.wait_for(pump, timeout=3.0)
    except asyncio.TimeoutError:
        pump.cancel()
        check("实时终态事件之后流结束（不再多等）", False, "流没有结束")
    else:
        seqs = [f.get("seq") for f in received]
        check("实时进度帧照常送达", -1 in seqs, f"seqs={seqs}")
        check("实时终态事件之后流结束（不再多等）", seqs[-1] == 5, f"seqs={seqs}")
        check(
            "终态之后没有多发帧",
            len(seqs) == 2,
            f"seqs={seqs}",
        )

    # ---- SSE 帧的 id 行（标准 Last-Event-ID 续传）------------------------
    persistent_frame = _sse_format(
        {
            "seq": 7,
            "task_id": task_id,
            "type": EventType.LOG,
            "message": "日志",
            "data": {},
        }
    )
    check(
        "持久化事件帧带 id 行",
        persistent_frame.startswith("id: 7\ndata: "),
        repr(persistent_frame[:24]),
    )
    progress_frame = _sse_format(
        {
            "seq": -1,
            "task_id": task_id,
            "type": EventType.PROGRESS,
            "message": "进度",
            "data": {"progress": 30.0},
        }
    )
    check(
        "实时进度帧不带 id 行（不污染续传游标）",
        not progress_frame.startswith("id: "),
        repr(progress_frame[:24]),
    )

    # ---- 事件流权威状态快照 ---------------------------------------------
    state = await db.get_event_state(task_id)
    check("状态快照给出最新事件序号", state is not None and state["last_event_seq"] == 4,
          f"state={state}")
    check("状态快照识别最近终态事件", state is not None and state["terminal_seq"] == 4,
          f"terminal_seq={state['terminal_seq'] if state else None}")
    task_row = await db.get_task(task_id)
    check(
        "tasks.last_event_seq 列与事件表同步",
        task_row is not None and task_row.last_event_seq == 4,
        f"tasks.last_event_seq={task_row.last_event_seq if task_row else None}",
    )
    snapshot = await orch.event_state(task_id)
    check(
        "orchestrator.event_state 返回快照",
        snapshot.terminal is True and snapshot.last_event_seq == 4 and snapshot.terminal_seq == 4,
        f"snapshot={snapshot.model_dump()}",
    )
    check(
        "未知任务的状态快照抛 TaskNotFoundError",
        await _raises_task_not_found(orch),
        "",
    )

    await db.close()

    # ---- 旧库迁移：补列后必须回填事件游标 --------------------------------
    # 旧库里 task_events 已有历史事件，而 last_event_seq 是新列（默认 0）。
    # 不回填就会出现「/api/tasks/{id} 报 0、/events/state 报真实序号」的自相矛盾。
    legacy_path = TMP / "legacy.db"
    legacy_db = Database(legacy_path)
    await legacy_db.connect()
    await legacy_db.create_task("legacy-0001", "https://example.com/x", str(TMP / "w"), None)
    await legacy_db.append_event("legacy-0001", EventType.LOG, "旧事件 1")
    await legacy_db.append_event("legacy-0001", EventType.LOG, "旧事件 2")
    await legacy_db.close()
    # 模拟旧版数据库：删掉 last_event_seq 列（SQLite 3.35+ 支持 DROP COLUMN）。
    raw = sqlite3.connect(legacy_path)
    raw.execute("ALTER TABLE tasks DROP COLUMN last_event_seq")
    raw.commit()
    raw.close()
    # 重新连接 → 触发 _migrate_columns 的补列 + 回填。
    migrated_db = Database(legacy_path)
    await migrated_db.connect()
    migrated = await migrated_db.get_task("legacy-0001")
    check(
        "旧库补列后回填 tasks.last_event_seq",
        migrated is not None and migrated.last_event_seq == 2,
        f"last_event_seq={migrated.last_event_seq if migrated else None}",
    )
    legacy_state = await migrated_db.get_event_state("legacy-0001")
    check(
        "旧库补列后状态快照与任务行游标一致",
        legacy_state is not None and legacy_state["last_event_seq"] == 2,
        f"state={legacy_state}",
    )
    await migrated_db.close()

    if FAILED:
        print(f"\nSSE SMOKE FAILED —— {len(FAILED)} 项未通过：{FAILED}")
        return 1
    print("\nSSE SMOKE OK —— 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
