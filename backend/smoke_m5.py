"""M5 冒烟：五个新端点 + capabilities 的路由与状态码自检。

用真实 FastAPI TestClient 打真实路由，但把 SQLite / 工作区指向临时目录，
避免污染仓库 data/。不发网络请求、不跑真实渲染。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="kclip-smoke-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "smoke.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient  # noqa: E402

from app.db import Database  # noqa: E402
from app.env import env_flag  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas import TaskStatus  # noqa: E402

FAILED: list[str] = []
TASK_ID = "smoke-task-0001"
WORKDIR = TMP / "workspace" / "tasks" / TASK_ID
TRIM_TASK_ID = "smoke-task-trim-0001"
TRIM_WORKDIR = TMP / "workspace" / "tasks" / TRIM_TASK_ID
TRIM_SKIP_TASK_ID = "smoke-task-trim-0002"
TRIM_SKIP_WORKDIR = TMP / "workspace" / "tasks" / TRIM_SKIP_TASK_ID
TRIM_DURATION = 10.0


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


async def seed() -> None:
    """用独立连接把「待校对」任务写进临时库（不进真实流水线）。"""
    WORKDIR.mkdir(parents=True, exist_ok=True)
    db = Database()
    await db.connect()
    await db.create_task(
        task_id=TASK_ID,
        source_url="https://example.invalid/video",
        workdir=str(WORKDIR),
        cookies_path=None,
        output_preset="portrait_1080p",
        auto_pipeline=False,
        demucs_enabled=False,
        glossary={"김치": "泡菜"},
    )
    await db.update_task(
        TASK_ID,
        status=TaskStatus.AWAITING_REVIEW,
        current_stage=TaskStatus.AWAITING_REVIEW,
        progress=100.0,
        subtitles=[{"id": 1, "start": 0.0, "end": 2.5, "ko": "안녕하세요", "zh": ""}],
    )
    await db.close()


async def seed_trim_tasks() -> None:
    """写入两条「待剪裁」任务，用于 trim 路由的状态码自检。

    源片用一个真实存在的空壳文件即可——路由自检只校验状态码、计划落盘与
    阶段推进，物理剪裁由 smoke_pipeline.py 场景 D 覆盖。
    """
    db = Database()
    await db.connect()
    for task_id, workdir in (
        (TRIM_TASK_ID, TRIM_WORKDIR),
        (TRIM_SKIP_TASK_ID, TRIM_SKIP_WORKDIR),
    ):
        workdir.mkdir(parents=True, exist_ok=True)
        fake_source = workdir / "source.mp4"
        fake_source.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
        await db.create_task(
            task_id=task_id,
            source_url="https://example.invalid/video",
            workdir=str(workdir),
            cookies_path=None,
            output_preset="portrait_1080p",
            auto_pipeline=False,
            demucs_enabled=False,
            pause_for_trim=True,
        )
        await db.update_task(
            task_id,
            status=TaskStatus.AWAITING_TRIM,
            current_stage=TaskStatus.AWAITING_TRIM,
            progress=100.0,
            source_path=str(fake_source),
            media_info={"duration": TRIM_DURATION, "width": 1920, "height": 1080},
        )
    await db.close()


asyncio.run(seed())
asyncio.run(seed_trim_tasks())

RECIPE = {
    "output_preset": "landscape_1080p",
    "frame": {
        "style": "blur_bg",
        "bg_color": "#101014",
        "top_title_text": "冒烟标题",
        "top_title_color": "#ffffff",
        "watermark_text": "K-ClipStudio",
    },
    "effects": {
        "mirror": False,
        "speed": 1.0,
        "color_preset": "none",
        "progress_bar": True,
        "bgm_volume": 0.18,
    },
    "subtitle_style": {
        "mode": "zh_only",
        "font_size": 48,
        "primary_color": "#ffffff",
        "outline_color": "#000000",
        "margin_v": 120,
    },
}

with TestClient(app) as client:
    # --- 1) PUT /recipe ---
    r = client.put(f"/api/tasks/{TASK_ID}/recipe", json=RECIPE)
    check(
        "PUT /api/tasks/{id}/recipe → 200",
        r.status_code == 200,
        f"got {r.status_code} {r.text[:160]}",
    )
    if r.status_code == 200:
        body = r.json()
        rec = body["recipe"]
        check(
            "recipe 落库并回读一致",
            rec["output_preset"] == "landscape_1080p"
            and rec["frame"]["top_title_text"] == "冒烟标题"
            and rec["effects"]["progress_bar"] is True
            and rec["subtitle_style"]["font_size"] == 48,
            str(rec)[:220],
        )
        check(
            "字幕渲染模式恒为 zh_only（纯中文）",
            rec["subtitle_style"]["mode"] == "zh_only",
            str(rec["subtitle_style"])[:160],
        )

    # --- 1b) 旧双语模式配方 → 读取期归一化为 zh_only ---
    legacy_recipe = json.loads(json.dumps(RECIPE))
    legacy_recipe["subtitle_style"]["mode"] = "bilingual_zh_ko"
    r = client.put(f"/api/tasks/{TASK_ID}/recipe", json=legacy_recipe)
    check(
        "PUT /recipe 带旧双语 mode → 200 且归一化为 zh_only",
        r.status_code == 200 and r.json()["recipe"]["subtitle_style"]["mode"] == "zh_only",
        f"got {r.status_code} {r.text[:200]}",
    )

    # --- 2) PUT /subtitles ---
    r = client.put(
        f"/api/tasks/{TASK_ID}/subtitles",
        json={
            "subtitles": [
                {"id": 1, "start": 0.0, "end": 2.5, "ko": "안녕하세요", "zh": "你好"},
                {"id": 2, "start": 2.5, "end": 5.0, "ko": "김치", "zh": "泡菜"},
            ]
        },
    )
    check(
        "PUT /api/tasks/{id}/subtitles → 200",
        r.status_code == 200,
        f"got {r.status_code} {r.text[:160]}",
    )
    if r.status_code == 200:
        subs = r.json()["subtitles"]
        check(
            "字幕整体替换生效（中译写回）",
            len(subs) == 2 and subs[1]["zh"] == "泡菜" and subs[1]["ko"] == "김치",
            str(subs)[:220],
        )

    # --- 3) POST /render（源视频缺失 → 409）---
    r = client.post(f"/api/tasks/{TASK_ID}/render")
    check(
        "POST /api/tasks/{id}/render → 409（源视频缺失）",
        r.status_code == 409,
        f"got {r.status_code} {r.text[:160]}",
    )

    # 不存在的任务 → 404
    for method, url in [
        ("put", "/api/tasks/nope/recipe"),
        ("put", "/api/tasks/nope/subtitles"),
        ("post", "/api/tasks/nope/render"),
        ("get", "/api/tasks/nope/media/proxy"),
        ("get", "/api/tasks/nope/download"),
    ]:
        kwargs = {"json": RECIPE} if method == "put" else {}
        r = getattr(client, method)(url, **kwargs)
        check(f"{method.upper()} {url} → 404", r.status_code == 404, f"got {r.status_code}")

    # --- 4) GET /media/proxy ---
    r = client.get(f"/api/tasks/{TASK_ID}/media/proxy")
    check(
        "GET /api/tasks/{id}/media/proxy → 404（代理未生成）",
        r.status_code == 404,
        f"got {r.status_code} {r.text[:160]}",
    )

    proxy_file = WORKDIR / "proxy_480p.mp4"
    proxy_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)

    async def set_proxy() -> None:
        db = Database()
        await db.connect()
        await db.update_task(TASK_ID, proxy_path=str(proxy_file))
        await db.close()

    asyncio.run(set_proxy())

    r = client.get(f"/api/tasks/{TASK_ID}/media/proxy")
    check(
        "GET /api/tasks/{id}/media/proxy → 200 video/mp4",
        r.status_code == 200 and r.headers.get("content-type") == "video/mp4",
        f"got {r.status_code} {r.headers.get('content-type')}",
    )
    r = client.get(f"/api/tasks/{TASK_ID}/media/proxy", headers={"Range": "bytes=0-15"})
    check(
        "GET proxy 支持 Range（分段响应）",
        r.status_code in (200, 206) and len(r.content) <= 16,
        f"got {r.status_code} len={len(r.content)}",
    )

    # --- 5) GET /download ---
    r = client.get(f"/api/tasks/{TASK_ID}/download")
    check(
        "GET /api/tasks/{id}/download → 404（成片未生成）",
        r.status_code == 404,
        f"got {r.status_code} {r.text[:160]}",
    )

    out_file = WORKDIR / "out_1080p.mp4"
    out_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8192)

    async def set_output() -> None:
        db = Database()
        await db.connect()
        await db.update_task(TASK_ID, output_path=str(out_file))
        await db.close()

    asyncio.run(set_output())

    r = client.get(f"/api/tasks/{TASK_ID}/download")
    check(
        "GET /api/tasks/{id}/download → 200 video/mp4 且不写死 attachment",
        r.status_code == 200
        and r.headers.get("content-type") == "video/mp4"
        and "attachment" not in (r.headers.get("content-disposition") or ""),
        f"got {r.status_code} cd={r.headers.get('content-disposition')!r}",
    )

    # --- 6) POST /trim（人工剪裁关卡）---
    # 路由自检只关心「状态码 + 剪裁计划落盘 + 阶段推进」，不真的跑流水线，
    # 因此把 spawn_pipeline 换成记录器；物理剪裁闭环由 smoke_pipeline.py 场景 D 覆盖。
    from app import main as main_mod

    orch = main_mod._orchestrator
    spawned: list[str] = []
    original_spawn = orch.spawn_pipeline

    def _record_spawn(task_id: str) -> None:
        spawned.append(task_id)

    orch.spawn_pipeline = _record_spawn  # type: ignore[method-assign]
    try:
        # 不存在的任务 → 404
        r = client.post("/api/tasks/nope/trim", json={"skip": True})
        check(
            "POST /api/tasks/nope/trim → 404",
            r.status_code == 404,
            f"got {r.status_code} {r.text[:160]}",
        )

        # 非待剪裁状态（种子任务是 AWAITING_REVIEW）→ 409
        r = client.post(f"/api/tasks/{TASK_ID}/trim", json={"skip": True})
        check(
            "POST /api/tasks/{id}/trim → 409（非待剪裁态）",
            r.status_code == 409 and "仅待剪裁状态可提交剪裁" in r.text,
            f"got {r.status_code} {r.text[:160]}",
        )

        # 保留区间不足 1 秒 → 409
        r = client.post(
            f"/api/tasks/{TRIM_TASK_ID}/trim", json={"start": 1.0, "end": 1.5}
        )
        check(
            "POST /api/tasks/{id}/trim → 409（保留片段不足 1 秒）",
            r.status_code == 409 and "保留片段时长不能少于 1 秒" in r.text,
            f"got {r.status_code} {r.text[:160]}",
        )

        # 正常提交保留区间 → 200 + 计划落盘 + 推进到 AUDIO_PROCESSING
        r = client.post(
            f"/api/tasks/{TRIM_TASK_ID}/trim", json={"start": 1.0, "end": 4.0}
        )
        check(
            "POST /api/tasks/{id}/trim → 200（提交保留区间）",
            r.status_code == 200,
            f"got {r.status_code} {r.text[:160]}",
        )
        if r.status_code == 200:
            body = r.json()
            check(
                "提交剪裁后推进到 AUDIO_PROCESSING 并已放行流水线",
                body["current_stage"] == "AUDIO_PROCESSING"
                and body["status"] == "QUEUED"
                and spawned == [TRIM_TASK_ID],
                f"stage={body['current_stage']} status={body['status']} spawned={spawned}",
            )
            plan_file = TRIM_WORKDIR / "trim_plan.json"
            plan = json.loads(plan_file.read_text("utf-8")) if plan_file.is_file() else {}
            check(
                "trim_plan.json 已落盘且 applied=False（物理剪裁前）",
                plan.get("start") == 1.0
                and plan.get("end") == 4.0
                and plan.get("applied") is False,
                str(plan),
            )

        # 跳过剪裁保留全片 → 200 + 不留剪裁计划
        r = client.post(f"/api/tasks/{TRIM_SKIP_TASK_ID}/trim", json={"skip": True})
        check(
            "POST /api/tasks/{id}/trim → 200（跳过剪裁保留全片）",
            r.status_code == 200,
            f"got {r.status_code} {r.text[:160]}",
        )
        if r.status_code == 200:
            check(
                "跳过剪裁不残留 trim_plan.json",
                not (TRIM_SKIP_WORKDIR / "trim_plan.json").exists(),
                str(list(TRIM_SKIP_WORKDIR.glob("trim_plan.json"))),
            )
    finally:
        orch.spawn_pipeline = original_spawn  # type: ignore[method-assign]

    # --- 7) 原片语种 source_language（ko / ja / auto）---
    # 只验路由与落库回读，spawn_pipeline 换成记录器避免真实下载。
    from app import main as main_mod

    orch = main_mod._orchestrator
    orig_spawn2 = orch.spawn_pipeline
    spawned2: list[str] = []

    def _record_spawn2(task_id: str) -> None:
        spawned2.append(task_id)

    orch.spawn_pipeline = _record_spawn2  # type: ignore[method-assign]
    try:
        r = client.post(
            "/api/tasks",
            json={
                "source_url": "https://example.invalid/video",
                "source_language": "ja",
                "auto_pipeline": False,
            },
        )
        check(
            "POST /api/tasks 带 source_language='ja' → 201",
            r.status_code == 201,
            f"got {r.status_code} {r.text[:200]}",
        )
        if r.status_code == 201:
            body = r.json()
            check(
                "任务回读 source_language == 'ja'",
                body.get("source_language") == "ja",
                str(body.get("source_language")),
            )
            ja_task_id = body["id"]
            r2 = client.get(f"/api/tasks/{ja_task_id}")
            check(
                "GET 任务复查 source_language == 'ja'（已落库）",
                r2.status_code == 200 and r2.json().get("source_language") == "ja",
                f"got {r2.status_code}",
            )
            check(
                "创建任务确实放行了流水线",
                spawned2 == [ja_task_id],
                str(spawned2),
            )

        r = client.post(
            "/api/tasks", json={"source_url": "https://example.invalid/video"}
        )
        check(
            "POST /api/tasks 不带语种 → 默认 ko",
            r.status_code == 201 and r.json().get("source_language") == "ko",
            f"got {r.status_code} {r.text[:160]}",
        )

        r = client.post(
            "/api/tasks",
            json={
                "source_url": "https://example.invalid/video",
                "source_language": "zh",
            },
        )
        check(
            "POST /api/tasks 非法语种 → 422",
            r.status_code == 422,
            f"got {r.status_code} {r.text[:160]}",
        )
    finally:
        orch.spawn_pipeline = orig_spawn2  # type: ignore[method-assign]

    # --- capabilities：新增滤镜字段 ---
    r = client.get("/api/system/capabilities")
    ok = r.status_code == 200
    caps = r.json() if ok else {}
    check(
        "GET /api/system/capabilities 含 ffmpeg_filters",
        ok and "ffmpeg_filters" in caps and set(caps["ffmpeg_filters"]) == {"drawtext", "ass"},
        str(caps.get("ffmpeg_filters"))[:120],
    )
    print("     ffmpeg:", caps.get("ffmpeg"))
    print("     filters:", caps.get("ffmpeg_filters"), "err:", caps.get("ffmpeg_error"))
    print("     h264_videotoolbox:", caps.get("h264_videotoolbox"))

    # --- capabilities：百炼接入状态（v2.0 去 Ollama 化）---
    check(
        "GET /api/system/capabilities 含 cloud_llm",
        ok and "cloud_llm" in caps,
        str(list(caps.keys()))[:200],
    )
    cloud = caps.get("cloud_llm") or {}
    # v3.0-B 起在 cloud_llm 下补充 tts_model / tts_voices（前端直接拉取音色目录）；
    # v3.2 起再补 vision_model（Pass 1 看片模型可与主模型分开配置）。
    check(
        "cloud_llm 字段为 configured/provider/model/text_model/vision_model"
        " + tts_model/tts_voices",
        set(cloud.keys())
        == {
            "configured",
            "provider",
            "model",
            "text_model",
            "vision_model",
            "tts_model",
            "tts_voices",
        },
        str(cloud),
    )
    check(
        "cloud_llm.tts_model 默认 qwen3-tts-flash",
        cloud.get("tts_model") == "qwen3-tts-flash",
        str(cloud.get("tts_model")),
    )
    check(
        "cloud_llm.tts_voices 含内置音色目录（Vivian/Moon/Ethan/Momo/Cherry/Serena）",
        [v.get("id") for v in (cloud.get("tts_voices") or [])]
        == ["Vivian", "Moon", "Ethan", "Momo", "Cherry", "Serena"],
        str([v.get("id") for v in (cloud.get("tts_voices") or [])]),
    )
    check(
        "capabilities 不再包含 ollama 字段",
        "ollama" not in caps,
        str(list(caps.keys()))[:200],
    )
    dump = json.dumps(caps, ensure_ascii=False)
    check(
        "capabilities 不泄露任何密钥字段",
        "api_key" not in dump.lower() and "sk-" not in dump,
        dump[:200],
    )
    check(
        "capabilities 不再暴露 Ollama 端口 11434",
        "11434" not in dump,
        dump[:200],
    )
    # v3.2：demucs 人声分离的服务端默认开关（新建任务弹窗的初始状态）。
    demucs = caps.get("demucs") or {}
    check(
        "capabilities 含 demucs.default_enabled（布尔）",
        isinstance(demucs.get("default_enabled"), bool),
        str(demucs),
    )
    check(
        "demucs 默认值默认关闭（KCLIP_DEFAULT_DEMUCS 未设 = 0）",
        demucs.get("default_enabled") is False
        or os.environ.get("KCLIP_DEFAULT_DEMUCS", "").strip().lower()
        in ("1", "true", "yes", "on"),
        f"{demucs} env={os.environ.get('KCLIP_DEFAULT_DEMUCS')!r}",
    )
    print("     cloud_llm:", cloud)

    # --- v3.2：demucs_enabled 留空时由服务端默认值决定 ---
    saved_demucs = os.environ.get("KCLIP_DEFAULT_DEMUCS")
    try:
        for raw, expected in (
            (None, False),
            ("0", False),
            ("1", True),
            ("true", True),
            ("no", False),
            ("乱填", False),
        ):
            if raw is None:
                os.environ.pop("KCLIP_DEFAULT_DEMUCS", None)
            else:
                os.environ["KCLIP_DEFAULT_DEMUCS"] = raw
            actual = env_flag("KCLIP_DEFAULT_DEMUCS", False)
            check(
                f"env_flag(KCLIP_DEFAULT_DEMUCS={raw!r}) = {expected}",
                actual is expected,
                str(actual),
            )
    finally:
        if saved_demucs is None:
            os.environ.pop("KCLIP_DEFAULT_DEMUCS", None)
        else:
            os.environ["KCLIP_DEFAULT_DEMUCS"] = saved_demucs

    # 端到端：请求体不传 demucs_enabled 时，落库值跟随服务端默认开关。
    for raw, expected in (("1", True), ("0", False)):
        saved = os.environ.get("KCLIP_DEFAULT_DEMUCS")
        try:
            os.environ["KCLIP_DEFAULT_DEMUCS"] = raw
            payload = {"source_url": "https://example.invalid/promo"}
            resp = client.post("/api/tasks", json=payload)
            if resp.status_code not in (200, 201):
                check(
                    f"KCLIP_DEFAULT_DEMUCS={raw} 时创建任务成功",
                    False,
                    f"{resp.status_code} {resp.text[:160]}",
                )
                continue
            tid = resp.json().get("id")
            detail = client.get(f"/api/tasks/{tid}").json()
            check(
                f"KCLIP_DEFAULT_DEMUCS={raw} 且请求体留空 → demucs_enabled={expected}",
                detail.get("demucs_enabled") is expected,
                str(detail.get("demucs_enabled")),
            )
            client.delete(f"/api/tasks/{tid}")
        finally:
            if saved is None:
                os.environ.pop("KCLIP_DEFAULT_DEMUCS", None)
            else:
                os.environ["KCLIP_DEFAULT_DEMUCS"] = saved

    # 显式传 false 必须能覆盖服务端默认的开。
    saved = os.environ.get("KCLIP_DEFAULT_DEMUCS")
    try:
        os.environ["KCLIP_DEFAULT_DEMUCS"] = "1"
        resp = client.post(
            "/api/tasks",
            json={"source_url": "https://example.invalid/promo", "demucs_enabled": False},
        )
        if resp.status_code in (200, 201):
            tid = resp.json().get("id")
            detail = client.get(f"/api/tasks/{tid}").json()
            check(
                "显式 demucs_enabled=false 覆盖服务端默认的 1",
                detail.get("demucs_enabled") is False,
                str(detail.get("demucs_enabled")),
            )
            client.delete(f"/api/tasks/{tid}")
        else:
            check(
                "显式 demucs_enabled=false 覆盖服务端默认的 1",
                False,
                f"{resp.status_code} {resp.text[:160]}",
            )
    finally:
        if saved is None:
            os.environ.pop("KCLIP_DEFAULT_DEMUCS", None)
        else:
            os.environ["KCLIP_DEFAULT_DEMUCS"] = saved


print()
if FAILED:
    print(f"SMOKE FAILED ({len(FAILED)}): " + "; ".join(FAILED))
    sys.exit(1)
print("SMOKE OK —— 全部通过")
