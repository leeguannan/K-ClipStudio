"""配方方案（Recipe Presets）离线冒烟测试。

覆盖：数据库 CRUD / updated_at 倒序 / 重读一致性；API 4 个端点（201、404、
空名或超长名 422）；POST /api/tasks 传 recipe_preset_id 初始化配方（含 404）；
旧库迁移回填 subtitle_source 与 hardsub_roi；旧任务零影响。

用法::

    cd backend && .venv/bin/python smoke_recipe_presets.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="kclip-presets-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "presets.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.db import Database  # noqa: E402
from app.schemas import RemixRecipe  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


def sample_recipe() -> RemixRecipe:
    return RemixRecipe(
        output_preset="landscape_1080p",
        frame={"top_title_text": "精选标题", "watermark_text": "水印"},
        effects={"mirror": True, "speed": 1.2, "color_preset": "vivid", "bgm_volume": 0.3},
        subtitle_style={"font_size": 64, "primary_color": "#FFEE00", "bold": False},
    )


async def test_db_crud() -> None:
    db_path = TMP / "db-crud.db"
    db = Database(db_path)
    await db.connect()
    try:
        initial = await db.list_recipe_presets()
        check("DB：初始方案列表为空", initial == [], str(len(initial)))

        recipe_a = sample_recipe()
        a = await db.create_recipe_preset("  方案 A  ", recipe_a)
        check(
            "DB：创建方案 name 被 trim 且 recipe 强类型固化",
            bool(a.id) and a.name == "方案 A" and a.recipe == recipe_a,
            f"id={a.id} name={a.name!r}",
        )
        await asyncio.sleep(0.01)
        b = await db.create_recipe_preset("方案 B", RemixRecipe(output_preset="portrait_1080p"))
        listing = await db.list_recipe_presets()
        check(
            "DB：列表按 updated_at 倒序（新建的 B 在前）",
            [p.id for p in listing] == [b.id, a.id],
            str([p.name for p in listing]),
        )

        await asyncio.sleep(0.01)
        updated = await db.update_recipe_preset(a.id, "方案 A+", recipe_a)
        check(
            "DB：update 更新名称与 recipe，返回新值",
            updated is not None and updated.name == "方案 A+" and updated.recipe == recipe_a,
            str(updated.name if updated else None),
        )
        listing2 = await db.list_recipe_presets()
        check(
            "DB：update 后 updated_at 刷新并排到最前",
            [p.id for p in listing2] == [a.id, b.id],
            str([p.name for p in listing2]),
        )

        missing_update = await db.update_recipe_preset("no-such-id", "X", recipe_a)
        missing_delete = await db.delete_recipe_preset("no-such-id")
        missing_get = await db.get_recipe_preset("no-such-id")
        check(
            "DB：不存在 id 的 get/update/delete 返回空/None/False",
            missing_update is None and missing_get is None and missing_delete is False,
            f"{missing_update} {missing_get} {missing_delete}",
        )
    finally:
        await db.close()

    # 重读一致性：重新打开同一个数据库文件，数据与强类型嵌套字段完整保留。
    reopened = Database(db_path)
    await reopened.connect()
    try:
        got_a = await reopened.get_recipe_preset(a.id)
        got_b = await reopened.get_recipe_preset(b.id)
        check(
            "重读：关闭重开后方案 A 完整一致",
            got_a is not None and got_a.name == "方案 A+" and got_a.recipe == recipe_a,
            str(got_a.recipe.frame.top_title_text if got_a else None),
        )
        check(
            "重读：方案 B 默认配方一致",
            got_b is not None and got_b.recipe.output_preset == "portrait_1080p",
            str(got_b.name if got_b else None),
        )
        deleted = await reopened.delete_recipe_preset(b.id)
        after = await reopened.list_recipe_presets()
        check(
            "重读：delete 后列表只剩 A 且再删返回 False",
            deleted is True and [p.id for p in after] == [a.id]
            and (await reopened.delete_recipe_preset(b.id)) is False,
            str([p.name for p in after]),
        )
    finally:
        await reopened.close()


async def test_legacy_migration() -> None:
    """旧库（无 subtitle_source / hardsub_roi 列）打开时自动补列并回填。"""
    legacy_path = TMP / "legacy.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, source_url TEXT NOT NULL, cookies_path TEXT, title TEXT,
            status TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, current_stage TEXT,
            completed_stages TEXT NOT NULL DEFAULT '[]', auto_pipeline INTEGER NOT NULL DEFAULT 0,
            demucs_enabled INTEGER NOT NULL DEFAULT 0, pause_for_trim INTEGER NOT NULL DEFAULT 1,
            use_platform_subtitles INTEGER NOT NULL DEFAULT 0, glossary TEXT NOT NULL DEFAULT '{}' ,
            source_language TEXT NOT NULL DEFAULT 'ko', creation_mode TEXT NOT NULL DEFAULT 'subtitle',
            tts_voice TEXT NOT NULL DEFAULT 'Vivian', narration_segments TEXT NOT NULL DEFAULT '[]',
            workdir TEXT, source_path TEXT, proxy_path TEXT, output_path TEXT,
            media_info TEXT NOT NULL DEFAULT '{}', subtitles TEXT NOT NULL DEFAULT '[]',
            recipe TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        """
    )
    now = "2026-01-01T00:00:00+00:00"
    recipe_json = RemixRecipe().model_dump_json()
    for tid, flag in (("old-platform", 1), ("old-asr", 0)):
        conn.execute(
            "INSERT INTO tasks (id, source_url, status, use_platform_subtitles, recipe, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, "https://example.invalid/x", "QUEUED", flag, recipe_json, now, now),
        )
    conn.commit()
    conn.close()

    db = Database(legacy_path)
    await db.connect()
    try:
        t_platform = await db.get_task("old-platform")
        t_asr = await db.get_task("old-asr")
        check(
            "迁移：旧库 use_platform_subtitles=1 回填 subtitle_source=platform",
            t_platform is not None and t_platform.subtitle_source == "platform"
            and t_platform.use_platform_subtitles is True and t_platform.hardsub_roi == "bottom",
            str((t_platform.subtitle_source, t_platform.hardsub_roi) if t_platform else None),
        )
        check(
            "迁移：旧库普通任务回填 subtitle_source=asr 与 hardsub_roi=bottom",
            t_asr is not None and t_asr.subtitle_source == "asr"
            and t_asr.use_platform_subtitles is False and t_asr.hardsub_roi == "bottom",
            str((t_asr.subtitle_source, t_asr.hardsub_roi) if t_asr else None),
        )
    finally:
        await db.close()

    conn = sqlite3.connect(str(legacy_path))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    check(
        "迁移：tasks 补齐新列且 recipe_presets 表已建",
        {"subtitle_source", "hardsub_roi"} <= cols and "recipe_presets" in tables,
        f"subtitle_source={'subtitle_source' in cols} hardsub_roi={'hardsub_roi' in cols} recipe_presets={'recipe_presets' in tables}",
    )


def test_api() -> None:
    from fastapi.testclient import TestClient
    from app import main as main_mod
    from app.main import app

    recipe_payload = sample_recipe().model_dump(mode="json")
    with TestClient(app) as client:
        original_spawn = main_mod._orchestrator.spawn_pipeline
        main_mod._orchestrator.spawn_pipeline = lambda task_id: None  # type: ignore[method-assign]
        try:
            r = client.get("/api/recipe-presets")
            check("API：GET /api/recipe-presets 初始为列表", r.status_code == 200 and isinstance(r.json(), list), str(r.status_code))

            r_empty = client.post("/api/recipe-presets", json={"name": "   ", "recipe": recipe_payload})
            check("API：空名（纯空白）返回 422", r_empty.status_code == 422, str(r_empty.status_code))
            r_long = client.post("/api/recipe-presets", json={"name": "x" * 41, "recipe": recipe_payload})
            check("API：名称超过 40 字返回 422", r_long.status_code == 422, str(r_long.status_code))
            r_blank = client.post("/api/recipe-presets", json={"name": "", "recipe": recipe_payload})
            check("API：空串名称返回 422", r_blank.status_code == 422, str(r_blank.status_code))

            r_create = client.post("/api/recipe-presets", json={"name": "  爆款模板  ", "recipe": recipe_payload})
            created = r_create.json() if r_create.status_code == 201 else {}
            pid = created.get("id", "")
            check(
                "API：POST /api/recipe-presets 返回 201 且 name trim、recipe 完整",
                r_create.status_code == 201 and bool(pid) and created.get("name") == "爆款模板"
                and created.get("recipe", {}).get("frame", {}).get("top_title_text") == "精选标题"
                and created.get("recipe", {}).get("subtitle_style", {}).get("font_size") == 64
                and "created_at" in created and "updated_at" in created,
                f"{r_create.status_code} {str(created)[:160]}",
            )

            r_list = client.get("/api/recipe-presets")
            ids = [item["id"] for item in r_list.json()] if r_list.status_code == 200 else []
            check("API：GET 列表包含新建方案", r_list.status_code == 200 and pid in ids, str(ids))

            r_create2 = client.post(
                "/api/recipe-presets",
                json={"name": "第二套", "recipe": recipe_payload},
            )
            pid2 = r_create2.json().get("id", "")
            r_list2 = client.get("/api/recipe-presets")
            ids2 = [item["id"] for item in r_list2.json()] if r_list2.status_code == 200 else []
            check("API：列表按 updated_at 倒序（最新在前）", ids2[:2] == [pid2, pid], str(ids2))

            new_recipe = RemixRecipe(
                output_preset="portrait_1080p",
                frame={"top_title_text": "更新后标题"},
                effects={"speed": 0.9, "mirror": True},
            ).model_dump(mode="json")
            r_put = client.put(
                f"/api/recipe-presets/{pid}",
                json={"name": "爆款模板 v2", "recipe": new_recipe},
            )
            put_body = r_put.json() if r_put.status_code == 200 else {}
            check(
                "API：PUT 更新名称与 recipe",
                r_put.status_code == 200 and put_body.get("name") == "爆款模板 v2"
                and put_body.get("recipe", {}).get("frame", {}).get("top_title_text") == "更新后标题"
                and put_body.get("recipe", {}).get("effects", {}).get("speed") == 0.9,
                f"{r_put.status_code} {str(put_body)[:120]}",
            )
            r_put_bad = client.put(
                f"/api/recipe-presets/{pid}",
                json={"name": "   ", "recipe": new_recipe},
            )
            check("API：PUT 空名返回 422", r_put_bad.status_code == 422, str(r_put_bad.status_code))
            r_put_404 = client.put("/api/recipe-presets/missing-id", json={"name": "x", "recipe": new_recipe})
            check("API：PUT 不存在的方案返回 404", r_put_404.status_code == 404, str(r_put_404.status_code))

            r_del_404 = client.delete("/api/recipe-presets/missing-id")
            check("API：DELETE 不存在的方案返回 404", r_del_404.status_code == 404, str(r_del_404.status_code))

            # POST /api/tasks 传 recipe_preset_id：用预设 recipe 初始化任务。
            r_task = client.post(
                "/api/tasks",
                json={"source_url": "https://example.invalid/preset-task", "recipe_preset_id": pid},
            )
            task_body = r_task.json() if r_task.status_code == 201 else {}
            check(
                "API：POST /api/tasks 传 recipe_preset_id 用预设配方初始化任务",
                r_task.status_code == 201
                and task_body.get("recipe", {}).get("frame", {}).get("top_title_text") == "更新后标题"
                and task_body.get("recipe", {}).get("effects", {}).get("speed") == 0.9
                and task_body.get("recipe", {}).get("output_preset") == "portrait_1080p",
                f"{r_task.status_code} {str(task_body.get('recipe'))[:140]}",
            )
            tid = task_body.get("id", "")
            r_get = client.get(f"/api/tasks/{tid}") if tid else None
            check(
                "API：任务回读 recipe 与预设一致（重读一致性）",
                r_get is not None and r_get.status_code == 200
                and r_get.json().get("recipe", {}).get("frame", {}).get("top_title_text") == "更新后标题",
                str(r_get.status_code if r_get is not None else None),
            )

            r_task_404 = client.post(
                "/api/tasks",
                json={"source_url": "https://example.invalid/preset-missing", "recipe_preset_id": "missing-id"},
            )
            check("API：POST /api/tasks 传不存在的 recipe_preset_id 返回 404", r_task_404.status_code == 404, str(r_task_404.status_code))

            # 旧任务零影响：不传 recipe_preset_id 的新任务保持默认配方与默认字段。
            r_old = client.post("/api/tasks", json={"source_url": "https://example.invalid/plain"})
            old_body = r_old.json() if r_old.status_code == 201 else {}
            check(
                "API：不传 recipe_preset_id 的任务使用默认配方（旧行为零影响）",
                r_old.status_code == 201
                and old_body.get("recipe", {}).get("output_preset") == "portrait_1080p"
                and old_body.get("recipe", {}).get("frame", {}).get("top_title_text") == ""
                and old_body.get("use_platform_subtitles") is False
                and old_body.get("subtitle_source") == "asr"
                and old_body.get("hardsub_roi") == "bottom",
                f"{r_old.status_code} {str(old_body)[:120]}",
            )

            # 删除预设后，列表不再包含它；旧任务仍正常可读。
            r_del = client.delete(f"/api/recipe-presets/{pid}")
            r_list3 = client.get("/api/recipe-presets")
            ids3 = [item["id"] for item in r_list3.json()] if r_list3.status_code == 200 else []
            r_get_old = client.get(f"/api/tasks/{tid}") if tid else None
            check(
                "API：DELETE 删除后列表不再包含，且已创建任务不受影响",
                r_del.status_code == 200 and pid not in ids3
                and r_get_old is not None and r_get_old.status_code == 200
                and r_get_old.json().get("recipe", {}).get("frame", {}).get("top_title_text") == "更新后标题",
                f"{r_del.status_code} ids={ids3}",
            )
            client.delete(f"/api/recipe-presets/{pid2}")
        finally:
            main_mod._orchestrator.spawn_pipeline = original_spawn  # type: ignore[method-assign]


def main() -> None:
    asyncio.run(test_db_crud())
    asyncio.run(test_legacy_migration())
    test_api()
    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
