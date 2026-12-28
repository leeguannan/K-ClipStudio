"""封面图（v3.10）冒烟：选帧评分 / 抽帧 / 叠字合成 / 失败容错。

**全程离线，只用本机 FFmpeg + numpy，不调用任何模型。**

1. 探针：读视频尺寸与时长；
2. 选帧：在「清晰段 + 纯色模糊段」拼接的视频里，必须挑中清晰段（不选纯灰帧）；
3. 抽帧：按时间点抽出 jpg，尺寸与源片一致；
4. 合成：带标题时产出封面 jpg（尺寸=帧尺寸）；不带标题时也产出原帧封面；
5. 容错：视频不存在时抛 :class:`RendererError`，不静默产出坏文件。

用法::

    cd backend && .venv/bin/python smoke_cover.py
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.schemas import RemixRecipe  # noqa: E402
from app.workers import cover  # noqa: E402
from app.workers.renderer import RendererError, VideoRenderer  # noqa: E402

FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL {name} {detail}")


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise SystemExit("未找到 ffmpeg")
    return exe


def _ffprobe(ffmpeg: str) -> str:
    probe = shutil.which("ffprobe")
    if probe:
        return probe
    sibling = Path(ffmpeg).with_name("ffprobe")
    if sibling.is_file():
        return str(sibling)
    raise SystemExit("未找到 ffprobe")


def make_test_video(ffmpeg: str, path: Path) -> None:
    """造一段 6s 视频：前 3s 是清晰测试图，后 3s 是纯灰（清晰度极低）。"""
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x568:rate=15:duration=3",
        "-f",
        "lavfi",
        "-i",
        "color=c=gray:size=320x568:rate=15:duration=3",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0[out]",
        "-map",
        "[out]",
        "-pix_fmt",
        "yuv420p",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def test_probe(ffmpeg: str, ffprobe: str, video: Path) -> None:
    print("探针：尺寸与时长")
    width, height = cover.probe_dimensions(ffprobe, video)
    check("读到视频尺寸", (width, height) == (320, 568), f"实际 {width}x{height}")
    duration = cover.probe_duration(ffprobe, video)
    check("读到视频时长", 5.5 <= duration <= 6.5, f"实际 {duration}")


def test_pick(ffmpeg: str, ffprobe: str, video: Path) -> None:
    print("选帧：清晰度评分挑中清晰段")
    duration = cover.probe_duration(ffprobe, video)
    pick = cover.pick_best_frame(ffmpeg, ffprobe, video, duration)
    check("选中的帧落在清晰段（前 3s）", pick.timestamp < 3.0, f"实际 t={pick.timestamp:.2f}")
    check("评分非空", pick.total_frames > 0, f"实际 {pick.total_frames} 帧")
    check("清晰度为正", pick.sharpness > 0, f"实际 {pick.sharpness}")


def test_extract(ffmpeg: str, ffprobe: str, video: Path, tmp: Path) -> None:
    print("抽帧：产出与源片同尺寸的 jpg")
    out = tmp / "frame.jpg"
    cover.extract_frame(ffmpeg, video, 1.0, out)
    check("抽帧文件存在", out.is_file() and out.stat().st_size > 0)
    width, height = cover.probe_dimensions(ffprobe, out)
    check("抽帧尺寸与源片一致", (width, height) == (320, 568), f"实际 {width}x{height}")


def test_render_cover(tmp: Path) -> None:
    print("合成：封面出图 + 标题叠字")
    ffmpeg = _ffmpeg()
    ffprobe = _ffprobe(ffmpeg)
    video = tmp / "cover_src.mp4"
    make_test_video(ffmpeg, video)
    renderer = VideoRenderer()

    out = tmp / "cover_title.jpg"
    recipe = RemixRecipe()
    recipe.frame.top_title_text = "封面标题测试"
    asyncio.run(renderer.render_cover(video, out, recipe))
    check("带标题封面已产出", out.is_file() and out.stat().st_size > 0)
    width, height = cover.probe_dimensions(ffprobe, out)
    check("封面尺寸=帧尺寸", (width, height) == (320, 568), f"实际 {width}x{height}")

    out_plain = tmp / "cover_plain.jpg"
    asyncio.run(renderer.render_cover(video, out_plain, RemixRecipe()))
    check("无标题封面也已产出", out_plain.is_file() and out_plain.stat().st_size > 0)

    # 临时文件（抽帧中间产物、文本文件）不应残留。
    leftovers = [p.name for p in tmp.iterdir() if p.name.startswith(".cover_frame")]
    check("中间产物已清理", not leftovers, f"残留 {leftovers}")

    # 用户手填的标题必须覆盖配方标题（两者文字不同 → 出的图不同）。
    out_custom = tmp / "cover_custom.jpg"
    asyncio.run(
        renderer.render_cover(video, out_custom, recipe, title="手填封面标题")
    )
    check("手填标题封面已产出", out_custom.is_file() and out_custom.stat().st_size > 0)
    check(
        "手填标题与配方标题出图不同",
        out_custom.read_bytes() != out.read_bytes(),
    )
    leftovers2 = [p.name for p in tmp.iterdir() if p.name.startswith(".cover_")]
    check("手填标题的文本中间文件已清理", not leftovers2, f"残留 {leftovers2}")

    # 超长标题（>22 字）：走 0.58 缩放分支，必须能出图不报错（旧分支顺序写反，>14 先命中）。
    long_title = "这是一个超过二十二个字的超长封面标题用来验证缩放分支"
    out_long = tmp / "cover_long.jpg"
    asyncio.run(renderer.render_cover(video, out_long, recipe, title=long_title))
    check(
        "超长标题（>22 字）封面已产出",
        out_long.is_file() and out_long.stat().st_size > 0,
    )
    check("超长标题样例确实 >22 字", len(long_title) > 22, f"{len(long_title)} 字")
    leftovers3 = [p.name for p in tmp.iterdir() if p.name.startswith(".cover_")]
    check("超长标题的文本中间文件已清理", not leftovers3, f"残留 {leftovers3}")


def test_api(tmp: Path) -> None:
    """API 契约：POST /api/tasks/{id}/cover 按手填标题出图并落库。"""
    print("API：按手填标题重新生成封面")
    # 指向临时库：不污染仓库里的真实任务库。
    os.environ["KCLIP_DB_PATH"] = str(tmp / "cover_api.db")
    from fastapi.testclient import TestClient

    from app import main as main_module

    with TestClient(main_module.app) as client:
        # 造一个假任务：直接写库，不走 POST /api/tasks（那会真的启动下载流水线）。
        task_id = "cover_api_test"
        workdir = tmp / "tasks" / task_id
        workdir.mkdir(parents=True, exist_ok=True)
        video = workdir / "out_1080p.mp4"
        make_test_video(_ffmpeg(), video)
        db = main_module._db

        async def seed() -> None:
            await db.create_task(
                task_id=task_id,
                source_url="https://example.invalid/video",
                workdir=str(workdir),
                cookies_path=None,
            )
            await db.update_task(
                task_id, workdir=str(workdir), output_path=str(video)
            )

        asyncio.run(seed())
        response = client.post(
            f"/api/tasks/{task_id}/cover", json={"title": "接口封面标题"}
        )
        check("POST 封面返回 200", response.status_code == 200, response.text[:200])
        if response.status_code == 200:
            body = response.json()
            check("返回封面路径", bool(body.get("cover_path")))
            check("回显封面标题", body.get("cover_title") == "接口封面标题")
            get = client.get(f"/api/tasks/{task_id}/cover")
            check("GET 封面返回图片", get.status_code == 200)
            check(
                "GET 返回 jpeg",
                get.headers.get("content-type", "").startswith("image/jpeg"),
            )
            again = client.post(
                f"/api/tasks/{task_id}/cover", json={"title": ""}
            )
            check("空标题也能出无字封面", again.status_code == 200, again.text[:200])
        missing = client.post("/api/tasks/not_exist_task/cover", json={"title": "x"})
        check("不存在的任务返回 404", missing.status_code == 404, missing.text[:120])

        # 成片被清理 -> 404（不可用），不是 500。
        backup = video.with_suffix(".mp4.bak")
        video.rename(backup)
        try:
            gone = client.post(f"/api/tasks/{task_id}/cover", json={"title": "x"})
            check("成片缺失返回 404", gone.status_code == 404, gone.text[:120])
        finally:
            backup.rename(video)

        # FFmpeg 渲染失败 -> 500（服务端错误），不是 404。
        orchestrator = main_module._orchestrator

        async def _boom(**_kwargs: object) -> Path:
            raise RuntimeError("模拟 FFmpeg 渲染失败")

        orchestrator.renderer.render_cover = _boom  # type: ignore[method-assign]
        try:
            broken = client.post(f"/api/tasks/{task_id}/cover", json={"title": "x"})
            check("渲染失败返回 500", broken.status_code == 500, broken.text[:120])
        finally:
            del orchestrator.renderer.render_cover

        # 封面 GET 不吃缓存：封面会被同名覆盖重出。
        head = client.get(f"/api/tasks/{task_id}/cover")
        check(
            "GET 封面带 no-cache",
            head.headers.get("cache-control", "") == "no-cache",
            head.headers.get("cache-control", ""),
        )


def test_failures(tmp: Path) -> None:
    print("容错：源文件缺失时明确报错")
    renderer = VideoRenderer()
    missing = tmp / "not_exist.mp4"
    try:
        asyncio.run(renderer.render_cover(missing, tmp / "x.jpg", RemixRecipe()))
    except RendererError:
        check("缺失源片抛 RendererError", True)
    else:
        check("缺失源片抛 RendererError", False, "未抛异常")

    try:
        cover.pick_best_frame(_ffmpeg(), _ffprobe(_ffmpeg()), missing, 5.0)
    except cover.CoverError:
        check("选帧对缺失文件抛 CoverError", True)
    else:
        check("选帧对缺失文件抛 CoverError", False, "未抛异常")


def main() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        ffmpeg = _ffmpeg()
        ffprobe = _ffprobe(ffmpeg)
        video = tmp / "cover_src.mp4"
        make_test_video(ffmpeg, video)

        test_probe(ffmpeg, ffprobe, video)
        test_pick(ffmpeg, ffprobe, video)
        test_extract(ffmpeg, ffprobe, video, tmp)
        test_render_cover(tmp)
        test_failures(tmp)
        test_api(tmp)

    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
