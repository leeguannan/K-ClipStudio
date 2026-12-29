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
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .schemas import (
    EventType,
    NarrationSegment,
    PublishMeta,
    RecipePresetResponse,
    RemixRecipe,
    SubtitleItem,
    TaskResponse,
    TaskStatus,
)

# 可 JSON 序列化、需要在编/解码时特殊处理的列。
_JSON_LIST_FIELDS = ("subtitles", "completed_stages", "narration_segments")
_JSON_DICT_FIELDS = ("media_info", "glossary")
# v3.4 起 recipe 与 publish_meta 同为 JSON 序列化的 Pydantic 模型列。
_JSON_MODEL_FIELDS = ("recipe", "publish_meta")
_DATETIME_FIELDS = ("created_at", "updated_at")
_STATUS_FIELDS = ("status", "current_stage")
_BOOL_FIELDS = (
    "auto_pipeline", "demucs_enabled", "pause_for_trim", "use_platform_subtitles",
)

# 制作模式白名单：只接受 subtitle / narration，其余一律回落到 subtitle。
_CREATION_MODES = ("subtitle", "narration")
_DEFAULT_CREATION_MODE = "subtitle"
_DEFAULT_TTS_VOICE = "Vivian"
# 字幕来源白名单：asr（默认）/ platform（平台原文轨）/ ocr（画面硬字幕识字）。
_SUBTITLE_SOURCES = ("asr", "platform", "ocr")
_DEFAULT_SUBTITLE_SOURCE = "asr"
# 硬字幕 ROI 预设白名单。
_HARDSUB_ROIS = (
    "bottom",
    "lower_mid",
    "top",
    "bottom_wide",
    "full",
)
_DEFAULT_HARDSUB_ROI = "bottom"

# 进程重启时需要被判定为“僵尸态”的运行中阶段（终态/排队/待审不在此列）。
_INTERRUPTED_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.DOWNLOADING,
    TaskStatus.AUDIO_PROCESSING,
    TaskStatus.TRANSCRIBING,
    TaskStatus.TRANSLATING,
    TaskStatus.RENDERING,
)
_INTERRUPTED_ERROR = "服务重启中断，可点击重试从断点恢复"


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
                title            TEXT,
                status           TEXT NOT NULL,
                progress         REAL NOT NULL DEFAULT 0,
                current_stage    TEXT,
                completed_stages TEXT NOT NULL DEFAULT '[]',
                auto_pipeline    INTEGER NOT NULL DEFAULT 0,
                demucs_enabled   INTEGER NOT NULL DEFAULT 0,
                pause_for_trim   INTEGER NOT NULL DEFAULT 1,
                use_platform_subtitles INTEGER NOT NULL DEFAULT 0,
                glossary         TEXT NOT NULL DEFAULT '{}',
                source_language  TEXT NOT NULL DEFAULT 'ko',
                creation_mode    TEXT NOT NULL DEFAULT 'subtitle',
                tts_voice        TEXT NOT NULL DEFAULT 'Vivian',
                narration_segments TEXT NOT NULL DEFAULT '[]',
                workdir          TEXT,
                source_path      TEXT,
                proxy_path       TEXT,
                output_path      TEXT,
                cover_path       TEXT,
                cover_title      TEXT,
                media_info       TEXT NOT NULL DEFAULT '{}',
                subtitles        TEXT NOT NULL DEFAULT '[]',
                recipe           TEXT,
                publish_meta     TEXT,
                error            TEXT,
                last_event_seq   INTEGER NOT NULL DEFAULT 0,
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

            CREATE TABLE IF NOT EXISTS recipe_presets (
                id         TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                recipe     TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._migrate_columns()
        self._conn.commit()

    def _migrate_columns(self) -> None:
        """对旧版本地 .db 平滑补列：PRAGMA 探测缺失列后逐条 ALTER TABLE。

        SQLite 的 ADD COLUMN 支持 NOT NULL + DEFAULT，旧行自动取默认值，
        因此 M1 时期已存在的数据库无需手工迁移即可继续使用。
        """
        assert self._conn is not None
        existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)")}
        additions = {
            "title": "ALTER TABLE tasks ADD COLUMN title TEXT",
            "auto_pipeline":
                "ALTER TABLE tasks ADD COLUMN auto_pipeline INTEGER NOT NULL DEFAULT 0",
            "demucs_enabled":
                "ALTER TABLE tasks ADD COLUMN demucs_enabled INTEGER NOT NULL DEFAULT 0",
            "pause_for_trim":
                "ALTER TABLE tasks ADD COLUMN pause_for_trim INTEGER NOT NULL DEFAULT 1",
            # v3.6 平台字幕模式（v3.8 起为平台原文轨模式）：只抓 YouTube 原文轨，
            # 跳过转写后进入大模型精翻。默认 0，旧任务行为零变化。
            "use_platform_subtitles":
                "ALTER TABLE tasks ADD COLUMN use_platform_subtitles INTEGER NOT NULL DEFAULT 0",
            "glossary":
                "ALTER TABLE tasks ADD COLUMN glossary TEXT NOT NULL DEFAULT '{}'",
            # v3.0 新增原片语种（ko / ja / auto）。旧库补列后取默认值 'ko'，
            # 与历史任务的韩语来源保持一致，无需手工迁移。
            "source_language":
                "ALTER TABLE tasks ADD COLUMN source_language TEXT NOT NULL DEFAULT 'ko'",
            # v3.0-B 新增制作模式 / 解说音色 / 解说脚本。旧库补列后取安全默认值，
            # 历史任务一律仍按字幕精翻模式运行，行为零变化。
            "creation_mode":
                "ALTER TABLE tasks ADD COLUMN creation_mode TEXT NOT NULL DEFAULT 'subtitle'",
            "tts_voice":
                "ALTER TABLE tasks ADD COLUMN tts_voice TEXT NOT NULL DEFAULT 'Vivian'",
            "narration_segments":
                "ALTER TABLE tasks ADD COLUMN narration_segments TEXT NOT NULL DEFAULT '[]'",
            # v3.0-C 新增事件游标：tasks.last_event_seq 与 task_events.seq 同步，
            # 让「最新事件序号」在任务行上直接可读，不必每次扫事件表。
            "last_event_seq":
                "ALTER TABLE tasks ADD COLUMN last_event_seq INTEGER NOT NULL DEFAULT 0",
            # v3.4 新增发布文案（标题/简介/标签）。列可空：老任务补列后为 NULL，
            # 反序列化为 publish_meta=None，界面上点「生成发布文案」即可补齐。
            "publish_meta": "ALTER TABLE tasks ADD COLUMN publish_meta TEXT",
            # v3.10 新增封面图路径：渲染成片后由本地 FFmpeg 选帧合成。
            # 列可空：老任务补列后为 NULL，前端据此不显示封面。
            "cover_path": "ALTER TABLE tasks ADD COLUMN cover_path TEXT",
            # 封面专用标题：用户在成片导出面板里手输的封面文字，与成片顶部标题
            # 各存各的，改封面不会回头改已渲染成片的配方。
            "cover_title": "ALTER TABLE tasks ADD COLUMN cover_title TEXT",
            # 字幕来源：旧库补列后为 NULL，下面按 use_platform_subtitles 回填。
            "subtitle_source": "ALTER TABLE tasks ADD COLUMN subtitle_source TEXT",
            # 硬字幕 ROI 预设：旧库补列后统一取默认 'bottom'。
            "hardsub_roi":
                "ALTER TABLE tasks ADD COLUMN hardsub_roi TEXT NOT NULL DEFAULT 'bottom'",
            # 方案 B：翻译未完成显式警告（空串 = 无警告）。
            "translation_warning":
                "ALTER TABLE tasks ADD COLUMN translation_warning TEXT NOT NULL DEFAULT ''",
        }
        for column, ddl in additions.items():
            if column not in existing:
                self._conn.execute(ddl)

        # 旧库 subtitle_source 回填（幂等）：原平台字幕模式 → 'platform'，其余 → 'asr'。
        self._conn.execute(
            """
            UPDATE tasks
            SET subtitle_source = CASE
                WHEN use_platform_subtitles = 1 THEN 'platform'
                ELSE 'asr'
            END
            WHERE subtitle_source IS NULL
            """
        )

        # 事件游标自愈（幂等）：tasks.last_event_seq 必须与 task_events 的最大 seq 一致。
        # 旧库补列后该列默认 0，若不回填就会出现「GET /api/tasks/{id} 报 0、
        # GET /events/state 报真实序号」的自相矛盾。这里每次启动跑一次，
        # 但只动 last_event_seq 仍为 0 且确实有事件的任务行，
        # 不覆盖 append_event 写入的真值。
        self._conn.execute(
            """
            UPDATE tasks
            SET last_event_seq = COALESCE(
                (SELECT MAX(seq) FROM task_events
                 WHERE task_events.task_id = tasks.id),
                0
            )
            WHERE last_event_seq = 0
              AND EXISTS (
                SELECT 1 FROM task_events
                WHERE task_events.task_id = tasks.id
              )
            """
        )

    # ---- 任务 CRUD ------------------------------------------------------

    async def create_task(
        self,
        task_id: str,
        source_url: str,
        workdir: str,
        cookies_path: str | None,
        output_preset: str = "portrait_1080p",
        auto_pipeline: bool = False,
        demucs_enabled: bool = False,
        glossary: dict[str, str] | None = None,
        pause_for_trim: bool = True,
        source_language: str = "ko",
        creation_mode: str = "subtitle",
        tts_voice: str = "Vivian",
        use_platform_subtitles: bool = False,
        recipe: RemixRecipe | None = None,
        subtitle_source: str | None = None,
        hardsub_roi: str = "bottom",
    ) -> TaskResponse:
        now = datetime.now(timezone.utc).isoformat()
        # 创建即固化一份带全部安全默认值的强类型配方，后续模块只读/改这份结构。
        # 传入 recipe（如由配方方案初始化）时直接固化，忽略 output_preset。
        if recipe is None:
            recipe = RemixRecipe(output_preset=output_preset)
        elif isinstance(recipe, dict):
            recipe = RemixRecipe(**recipe)
        # 字幕来源归一化：显式传入优先；未传时由旧字段 use_platform_subtitles 推导。
        if subtitle_source is None:
            subtitle_source = "platform" if use_platform_subtitles else _DEFAULT_SUBTITLE_SOURCE
        if subtitle_source not in _SUBTITLE_SOURCES:
            subtitle_source = _DEFAULT_SUBTITLE_SOURCE
        # 同步旧字段：仅 platform 为 True，其余为 False。
        use_platform_subtitles = subtitle_source == "platform"
        if hardsub_roi not in _HARDSUB_ROIS:
            hardsub_roi = _DEFAULT_HARDSUB_ROI
        glossary = glossary or {}
        # 语种白名单：只接受 ko / ja / en / auto，其余一律回落到 ko。
        source_language = (
            source_language if source_language in ("ko", "ja", "en", "auto") else "ko"
        )
        # 制作模式白名单：只接受 subtitle / narration，其余一律回落到 subtitle。
        creation_mode = (
            creation_mode if creation_mode in _CREATION_MODES else _DEFAULT_CREATION_MODE
        )
        # 音色非空校验：空白一律回落到默认 Vivian。
        tts_voice = (tts_voice or "").strip() or _DEFAULT_TTS_VOICE

        def _insert() -> None:
            assert self._conn is not None
            self._conn.execute(
                """
                INSERT INTO tasks (
                    id, source_url, cookies_path, title, status, progress, current_stage,
                    completed_stages, auto_pipeline, demucs_enabled, pause_for_trim, glossary,
                    source_language, creation_mode, tts_voice, workdir, media_info, subtitles,
                    recipe, narration_segments, error, created_at, updated_at,
                    use_platform_subtitles, subtitle_source, hardsub_roi
                ) VALUES (
                    ?, ?, ?, NULL, ?, 0, NULL,
                    '[]', ?, ?, ?, ?,
                    ?, ?, ?, ?, '{}', '[]',
                    ?, '[]', NULL, ?, ?, ?, ?, ?
                )
                """,
                (
                    task_id,
                    source_url,
                    cookies_path,
                    TaskStatus.QUEUED.value,
                    int(auto_pipeline),
                    int(demucs_enabled),
                    int(bool(pause_for_trim)),
                    json.dumps(glossary, ensure_ascii=False),
                    source_language,
                    creation_mode,
                    tts_voice,
                    workdir,
                    recipe.model_dump_json(),
                    now,
                    now,
                    int(bool(use_platform_subtitles)),
                    subtitle_source,
                    hardsub_roi,
                ),
            )
            self._conn.commit()

        async with self._lock:
            await asyncio.to_thread(_insert)
        task = await self.get_task(task_id)
        assert task is not None  # 刚插入，必然存在
        return task

    # ---- 配方方案 CRUD --------------------------------------------------

    @staticmethod
    def _row_to_preset(row: sqlite3.Row) -> RecipePresetResponse:
        return RecipePresetResponse(
            id=row["id"],
            name=row["name"],
            recipe=RemixRecipe(**json.loads(row["recipe"])),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    async def list_recipe_presets(self) -> list[RecipePresetResponse]:
        """列出全部配方方案，按 updated_at 倒序。"""
        def _select() -> list[sqlite3.Row]:
            assert self._conn is not None
            cur = self._conn.execute(
                "SELECT * FROM recipe_presets ORDER BY updated_at DESC, rowid DESC"
            )
            return cur.fetchall()

        async with self._lock:
            rows = await asyncio.to_thread(_select)
        return [self._row_to_preset(r) for r in rows]

    async def get_recipe_preset(self, preset_id: str) -> RecipePresetResponse | None:
        def _select() -> sqlite3.Row | None:
            assert self._conn is not None
            cur = self._conn.execute(
                "SELECT * FROM recipe_presets WHERE id = ?", (preset_id,)
            )
            return cur.fetchone()

        async with self._lock:
            row = await asyncio.to_thread(_select)
        return self._row_to_preset(row) if row is not None else None

    async def create_recipe_preset(
        self, name: str, recipe: RemixRecipe | dict
    ) -> RecipePresetResponse:
        """新建配方方案（名称 trim 后须为 1~40 字，recipe 为强类型 RemixRecipe）。"""
        clean_name = (name or "").strip()
        if not 1 <= len(clean_name) <= 40:
            raise ValueError("方案名称 trim 后须为 1~40 字")
        recipe_obj = recipe if isinstance(recipe, RemixRecipe) else RemixRecipe(**recipe)
        preset_id = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc).isoformat()

        def _insert() -> None:
            assert self._conn is not None
            self._conn.execute(
                """
                INSERT INTO recipe_presets (id, name, recipe, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (preset_id, clean_name, recipe_obj.model_dump_json(), now, now),
            )
            self._conn.commit()

        async with self._lock:
            await asyncio.to_thread(_insert)
        preset = await self.get_recipe_preset(preset_id)
        assert preset is not None
        return preset

    async def update_recipe_preset(
        self, preset_id: str, name: str, recipe: RemixRecipe | dict
    ) -> RecipePresetResponse | None:
        """更新配方方案；不存在返回 None。"""
        clean_name = (name or "").strip()
        if not 1 <= len(clean_name) <= 40:
            raise ValueError("方案名称 trim 后须为 1~40 字")
        recipe_obj = recipe if isinstance(recipe, RemixRecipe) else RemixRecipe(**recipe)
        now = datetime.now(timezone.utc).isoformat()

        def _update() -> int:
            assert self._conn is not None
            cur = self._conn.execute(
                """
                UPDATE recipe_presets
                   SET name = ?, recipe = ?, updated_at = ?
                 WHERE id = ?
                """,
                (clean_name, recipe_obj.model_dump_json(), now, preset_id),
            )
            self._conn.commit()
            return cur.rowcount

        async with self._lock:
            changed = await asyncio.to_thread(_update)
        if changed <= 0:
            return None
        return await self.get_recipe_preset(preset_id)

    async def delete_recipe_preset(self, preset_id: str) -> bool:
        def _delete() -> bool:
            assert self._conn is not None
            cur = self._conn.execute(
                "DELETE FROM recipe_presets WHERE id = ?", (preset_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

        async with self._lock:
            return await asyncio.to_thread(_delete)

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

    async def delete_task(self, task_id: str) -> bool:
        """删除任务行及其全部事件行。

        ``task_events`` 与 ``tasks`` 之间没有外键约束（事件表按 task_id 软关联，
        便于进程重启后回放），因此删除任务时必须显式清理事件行，否则会留下
        孤儿事件。返回 True 表示确实删掉了一条任务行。
        """
        def _delete() -> bool:
            assert self._conn is not None
            cur = self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            deleted = cur.rowcount > 0
            self._conn.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
            self._conn.commit()
            return deleted

        async with self._lock:
            return await asyncio.to_thread(_delete)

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

    async def recover_interrupted_tasks(self) -> int:
        """启动期僵尸态清理：把残留在运行中阶段的任务统一标记为 FAILED。

        进程异常退出后，处于 DOWNLOADING/音频/转写/翻译/渲染的任务不可能自行
        恢复；统一置 FAILED 并写入可重试提示，用户可走断点 retry 续跑。
        返回受影响行数。QUEUED / AWAITING_REVIEW / 终态任务不受影响。
        """
        statuses = [s.value for s in _INTERRUPTED_STATUSES]
        placeholders = ", ".join("?" for _ in statuses)
        now = datetime.now(timezone.utc).isoformat()

        def _update() -> int:
            assert self._conn is not None
            cur = self._conn.execute(
                f"""
                UPDATE tasks
                   SET status = ?, error = ?, updated_at = ?
                 WHERE status IN ({placeholders})
                """,
                (TaskStatus.FAILED.value, _INTERRUPTED_ERROR, now, *statuses),
            )
            self._conn.commit()
            return cur.rowcount

        async with self._lock:
            return await asyncio.to_thread(_update)

    # ---- 事件总线持久化 -------------------------------------------------

    async def append_event(
        self,
        task_id: str,
        event_type: EventType,
        message: str = "",
        data: dict | None = None,
    ) -> int:
        """追加一条事件并返回其 seq。

        seq 从 1 开始、任务内单调递增且落盘原子：COALESCE(MAX(seq), 0)+1 保证
        首条事件 seq=1，默认 after_seq=0 建连 SSE 即可收到它（修复 seq=0 首帧
        在去重/续传语义下易丢的隐患）。
        """
        payload = data or {}
        now = datetime.now(timezone.utc).isoformat()

        def _insert() -> int:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM task_events WHERE task_id = ?",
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
            # 同一事务里把游标同步到任务行：事件与游标要么一起落盘要么一起回滚，
            # 不会出现「事件已写、游标没动」导致 SSE 续传漏事件的裂缝。
            self._conn.execute(
                "UPDATE tasks SET last_event_seq = ?, updated_at = ? WHERE id = ?",
                (seq, now, task_id),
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

    async def get_event_state(self, task_id: str) -> dict | None:
        """取任务的权威事件流状态。

        返回最新持久化事件序号、最新事件类型、最近一次终态事件序号与任务
        自身状态；任务不存在时返回 ``None``。``last_event_seq`` 取事件表的
        ``MAX(seq)``（而非任务行上的冗余列）作为权威值，避免旧库补列后
        游标为 0 的偏差。
        """
        def _select() -> dict | None:
            assert self._conn is not None
            task = self._conn.execute(
                """
                SELECT id, status, current_stage, progress, updated_at
                FROM tasks WHERE id = ?
                """,
                (task_id,),
            ).fetchone()
            if task is None:
                return None
            last = self._conn.execute(
                """
                SELECT seq, type FROM task_events
                WHERE task_id = ? ORDER BY seq DESC LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            terminal = self._conn.execute(
                """
                SELECT seq FROM task_events
                WHERE task_id = ? AND type IN ('completed', 'failed')
                ORDER BY seq DESC LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            max_seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM task_events WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return {
                "task_id": task["id"],
                "task_status": task["status"],
                "current_stage": task["current_stage"],
                "progress": float(task["progress"] or 0.0),
                "last_event_seq": int(max_seq["m"] or 0),
                "last_event_type": last["type"] if last else None,
                "terminal_seq": int(terminal["seq"]) if terminal else 0,
                "updated_at": task["updated_at"],
            }

        async with self._lock:
            return await asyncio.to_thread(_select)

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
        if key in _BOOL_FIELDS:
            return 1 if value else 0
        if key in _DATETIME_FIELDS and isinstance(value, datetime):
            return value.isoformat()
        return value

    @staticmethod
    def _row_to_response(row: sqlite3.Row) -> TaskResponse:
        subtitles_raw = json.loads(row["subtitles"])
        subtitles = [SubtitleItem(**item) for item in subtitles_raw]
        recipe_raw = row["recipe"]
        recipe = RemixRecipe(**json.loads(recipe_raw)) if recipe_raw else None
        # v3.4：publish_meta 列可能不存在（旧库未迁移）或为 NULL（老任务未生成）。
        # 两层防御与 recipe 之外的其它新增列保持同一口径，绝不因缺列整行反序列化失败。
        publish_raw = (
            row["publish_meta"]
            if "publish_meta" in row.keys() and row["publish_meta"]
            else None
        )
        publish_meta = (
            PublishMeta(**json.loads(publish_raw)) if publish_raw else None
        )
        completed = [TaskStatus(s) for s in json.loads(row["completed_stages"])]
        current = row["current_stage"]
        return TaskResponse(
            id=row["id"],
            source_url=row["source_url"],
            title=row["title"],
            status=TaskStatus(row["status"]),
            progress=row["progress"],
            current_stage=TaskStatus(current) if current else None,
            completed_stages=completed,
            auto_pipeline=bool(row["auto_pipeline"]),
            demucs_enabled=bool(row["demucs_enabled"]),
            # 旧库可能尚未迁移该列（迁移在 connect 时补齐，这里再兜一层）。
            pause_for_trim=(
                bool(row["pause_for_trim"])
                if "pause_for_trim" in row.keys()
                else True
            ),
            # 旧库可能尚未迁移该列（迁移在 connect 时补齐，这里再兜一层）。
            use_platform_subtitles=(
                bool(row["use_platform_subtitles"])
                if "use_platform_subtitles" in row.keys()
                else False
            ),
            subtitle_source=(
                row["subtitle_source"]
                if "subtitle_source" in row.keys()
                and row["subtitle_source"] in _SUBTITLE_SOURCES
                else (
                    "platform"
                    if ("use_platform_subtitles" in row.keys() and row["use_platform_subtitles"])
                    else _DEFAULT_SUBTITLE_SOURCE
                )
            ),
            hardsub_roi=(
                row["hardsub_roi"]
                if "hardsub_roi" in row.keys()
                and row["hardsub_roi"] in _HARDSUB_ROIS
                else _DEFAULT_HARDSUB_ROI
            ),
            translation_warning=(
                str(row["translation_warning"])
                if "translation_warning" in row.keys() and row["translation_warning"]
                else ""
            ),
            glossary=json.loads(row["glossary"] or "{}"),
            # 旧库可能尚未迁移该列（迁移在 connect 时补齐，这里再兜一层）。
            source_language=(
                row["source_language"]
                if "source_language" in row.keys() and row["source_language"]
                else "ko"
            ),
            # 旧库可能尚未迁移该列（迁移在 connect 时补齐，这里再兜一层）。
            creation_mode=(
                row["creation_mode"]
                if "creation_mode" in row.keys() and row["creation_mode"]
                else _DEFAULT_CREATION_MODE
            ),
            tts_voice=(
                row["tts_voice"]
                if "tts_voice" in row.keys() and row["tts_voice"]
                else _DEFAULT_TTS_VOICE
            ),
            workdir=row["workdir"],
            source_path=row["source_path"],
            proxy_path=row["proxy_path"],
            output_path=row["output_path"],
            cover_path=(
                row["cover_path"] if "cover_path" in row.keys() else None
            ),
            cover_title=(
                row["cover_title"] if "cover_title" in row.keys() else None
            ),
            media_info=json.loads(row["media_info"]),
            subtitles=subtitles,
            recipe=recipe,
            publish_meta=publish_meta,
            narration_segments=[
                NarrationSegment(**item)
                for item in json.loads(
                    row["narration_segments"]
                    if "narration_segments" in row.keys()
                    else "[]"
                )
            ],
            error=row["error"],
            # 旧库可能尚未迁移该列（迁移在 connect 时补齐，这里再兜一层）。
            last_event_seq=(
                int(row["last_event_seq"])
                if "last_event_seq" in row.keys() and row["last_event_seq"] is not None
                else 0
            ),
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
