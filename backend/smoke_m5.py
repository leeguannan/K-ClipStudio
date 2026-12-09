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
from app.main import app  # noqa: E402
from app.schemas import TaskStatus  # noqa: E402

FAILED: list[str] = []
TASK_ID = "smoke-task-0001"
WORKDIR = TMP / "workspace" / "tasks" / TASK_ID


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


asyncio.run(seed())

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
        "mode": "bilingual_zh_ko",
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
    check(
        "cloud_llm 字段为 configured/provider/model/text_model",
        set(cloud.keys()) == {"configured", "provider", "model", "text_model"},
        str(cloud),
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
    print("     cloud_llm:", cloud)

print()
if FAILED:
    print(f"SMOKE FAILED ({len(FAILED)}): " + "; ".join(FAILED))
    sys.exit(1)
print("SMOKE OK —— 全部通过")
