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

    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
