"""单机 SQLite 持久化层（仅标准库 sqlite3，零额外依赖）。

设计要点：
- 任务元数据与 SSE 事件均落盘，进程重启后任务状态与事件历史不丢失，支撑
  断点重试与 SSE 断线回放。
- 结构化字段（字幕 / 配方 / 媒体信息 / 已完成阶段）以 JSON 文本列存储。
- 单个长连接 + ``check_same_thread=False``，所有访问由一把 ``asyncio.Lock``
  串行化，实际 sqlite 调用经 ``asyncio.to_thread`` 执行，避免同步 IO 阻塞
  事件循环（SSE 心跳与日志推送依赖 loop 通畅）。
- WAL 模式 + busy_timeout，兼顾单机读写并发与锁等待韧性。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .schemas import EventType, RemixRecipe, SubtitleItem, TaskResponse, TaskStatus

# 可 JSON 序列化、需要在编/解码时特殊处理的列。
_JSON_LIST_FIELDS = ("subtitles", "completed_stages")
_JSON_DICT_FIELDS = ("media_info",)
_JSON_MODEL_FIELDS = ("recipe",)
_DATETIME_FIELDS = ("created_at", "updated_at")
_STATUS_FIELDS = ("status", "current_stage")


def default_db_path() -> Path:
    """解析数据库默认路径：环境变量优先，否则落到仓库根的 data/ 目录。"""
    env = os.environ.get("KCLIP_DB_PATH")
    if env:
        return Path(env).expanduser()
    # backend/app/db.py -> 仓库根
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / "data" / "kclipstudio.db"


class Database:
    """任务与事件的持久化网关。进程内单例使用。"""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self._lock = asyncio.Lock()
        self._conn: sqlite3.Connection | None = None

    # ---- 生命周期 -------------------------------------------------------

    async def connect(self) -> None:
        """建目录、开连接、建表。幂等，可重复调用。"""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        def _open() -> sqlite3.Connection:
            conn = sqlite3.connect(
                str(self.db_path), check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn

        async with self._lock:
            self._conn = await asyncio.to_thread(_open)
            await asyncio.to_thread(self._create_tables)

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await asyncio.to_thread(self._conn.close)
                self._conn = None

    def _create_tables(self) -> None:
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id               TEXT PRIMARY KEY,
                source_url       TEXT NOT NULL,
                cookies_path     TEXT,
                status           TEXT NOT NULL,
                progress         REAL NOT NULL DEFAULT 0,
                current_stage    TEXT,
                completed_stages TEXT NOT NULL DEFAULT '[]',
                workdir          TEXT,
                source_path      TEXT,
                proxy_path       TEXT,
                output_path      TEXT,
                media_info       TEXT NOT NULL DEFAULT '{}',
                subtitles        TEXT NOT NULL DEFAULT '[]',
                recipe           TEXT,
                error            TEXT,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id    TEXT NOT NULL,
                seq        INTEGER NOT NULL,
                type       TEXT NOT NULL,
                message    TEXT NOT NULL DEFAULT '',
                data       TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                UNIQUE(task_id, seq)
            );

            CREATE INDEX IF NOT EXISTS idx_task_events_task_seq
                ON task_events(task_id, seq);
            """
        )
        self._conn.commit()

    # ---- 任务 CRUD ------------------------------------------------------

    async def create_task(
        self,
        task_id: str,
        source_url: str,
        workdir: str,
        cookies_path: str | None,
    ) -> TaskResponse:
        now = datetime.now(timezone.utc).isoformat()

        def _insert() -> None:
            assert self._conn is not None
            self._conn.execute(
                """
                INSERT INTO tasks (
                    id, source_url, cookies_path, status, progress, current_stage,
                    completed_stages, workdir, media_info, subtitles, recipe,
                    error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 0, NULL, '[]', ?, '{}', '[]', NULL, NULL, ?, ?)
                """,
                (
                    task_id,
                    source_url,
                    cookies_path,
                    TaskStatus.QUEUED.value,
                    workdir,
                    now,
                    now,
                ),
            )
            self._conn.commit()

        async with self._lock:
            await asyncio.to_thread(_insert)
        task = await self.get_task(task_id)
        assert task is not None  # 刚插入，必然存在
        return task

    async def get_task(self, task_id: str) -> TaskResponse | None:
        def _select() -> sqlite3.Row | None:
            assert self._conn is not None
            cur = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            )
            return cur.fetchone()

        async with self._lock:
            row = await asyncio.to_thread(_select)
        return self._row_to_response(row) if row is not None else None

    async def list_tasks(self) -> list[TaskResponse]:
        def _select() -> list[sqlite3.Row]:
            assert self._conn is not None
            cur = self._conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC"
            )
            return cur.fetchall()

        async with self._lock:
            rows = await asyncio.to_thread(_select)
        return [self._row_to_response(r) for r in rows]

    async def update_task(self, task_id: str, **fields: object) -> None:
        """部分更新任务字段。

        接受 TaskResponse 同名字段；模型/枚举/日期类型在此统一编码为存储格式。
        每次更新自动刷新 ``updated_at``。
        """
        if not fields:
            return
        columns: list[str] = []
        values: list[object] = []
        for key, value in fields.items():
            columns.append(f"{key} = ?")
            values.append(self._encode_field(key, value))
        columns.append("updated_at = ?")
        values.append(datetime.now(timezone.utc).isoformat())
        values.append(task_id)

        def _update() -> None:
            assert self._conn is not None
            self._conn.execute(
                f"UPDATE tasks SET {', '.join(columns)} WHERE id = ?",
                values,
            )
            self._conn.commit()

        async with self._lock:
            await asyncio.to_thread(_update)

    async def get_cookies_path(self, task_id: str) -> str | None:
        """读取内部 cookies 路径（不对外暴露于 TaskResponse）。"""
        def _select() -> str | None:
            assert self._conn is not None
            cur = self._conn.execute(
                "SELECT cookies_path FROM tasks WHERE id = ?", (task_id,)
            )
            row = cur.fetchone()
            return row["cookies_path"] if row is not None else None

        async with self._lock:
            return await asyncio.to_thread(_select)

    # ---- 事件总线持久化 -------------------------------------------------

    async def append_event(
        self,
        task_id: str,
        event_type: EventType,
        message: str = "",
        data: dict | None = None,
    ) -> int:
        """追加一条事件并返回其 seq。seq 在任务内单调递增、落盘原子。"""
        payload = data or {}
        now = datetime.now(timezone.utc).isoformat()

        def _insert() -> int:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), -1) AS m FROM task_events WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            seq = int(row["m"]) + 1
            self._conn.execute(
                """
                INSERT INTO task_events (task_id, seq, type, message, data, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, seq, event_type.value, message, json.dumps(payload), now),
            )
            self._conn.commit()
            return seq

        async with self._lock:
            return await asyncio.to_thread(_insert)

    async def get_events(self, task_id: str, after_seq: int = 0) -> list[dict]:
        """读取 seq 大于 ``after_seq`` 的事件，供 SSE 回放/续传。"""
        def _select() -> list[sqlite3.Row]:
            assert self._conn is not None
            cur = self._conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? AND seq > ? ORDER BY seq ASC",
                (task_id, after_seq),
            )
            return cur.fetchall()

        async with self._lock:
            rows = await asyncio.to_thread(_select)
        return [
            {
                "seq": r["seq"],
                "task_id": r["task_id"],
                "type": EventType(r["type"]),
                "message": r["message"],
                "data": json.loads(r["data"]),
                "created_at": datetime.fromisoformat(r["created_at"]),
            }
            for r in rows
        ]

    # ---- 编解码 ---------------------------------------------------------

    @staticmethod
    def _encode_field(key: str, value: object) -> object:
        if value is None:
            return None
        if key in _JSON_LIST_FIELDS or key in _JSON_DICT_FIELDS:
            return json.dumps(value, default=_json_default)
        if key in _JSON_MODEL_FIELDS:
            # Pydantic 模型 -> JSON 字符串
            if hasattr(value, "model_dump_json"):
                return value.model_dump_json()
            return json.dumps(value, default=_json_default)
        if key in _STATUS_FIELDS:
            return value.value if isinstance(value, TaskStatus) else str(value)
        if key in _DATETIME_FIELDS and isinstance(value, datetime):
            return value.isoformat()
        return value

    @staticmethod
    def _row_to_response(row: sqlite3.Row) -> TaskResponse:
        subtitles_raw = json.loads(row["subtitles"])
        subtitles = [SubtitleItem(**item) for item in subtitles_raw]
        recipe_raw = row["recipe"]
        recipe = RemixRecipe(**json.loads(recipe_raw)) if recipe_raw else None
        completed = [TaskStatus(s) for s in json.loads(row["completed_stages"])]
        current = row["current_stage"]
        return TaskResponse(
            id=row["id"],
            source_url=row["source_url"],
            status=TaskStatus(row["status"]),
            progress=row["progress"],
            current_stage=TaskStatus(current) if current else None,
            completed_stages=completed,
            workdir=row["workdir"],
            source_path=row["source_path"],
            proxy_path=row["proxy_path"],
            output_path=row["output_path"],
            media_info=json.loads(row["media_info"]),
            subtitles=subtitles,
            recipe=recipe,
            error=row["error"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )


def _json_default(obj: object) -> object:
    """json.dumps 兜底：枚举取值、datetime 取 ISO。"""
    if isinstance(obj, TaskStatus):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"不可 JSON 序列化的类型: {type(obj)!r}")
