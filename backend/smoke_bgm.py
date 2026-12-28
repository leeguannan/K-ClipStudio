"""BGM 曲库 + 渲染混音冒烟测试。

跑法（仓库根目录）：

    cd backend && .venv/bin/python smoke_bgm.py

覆盖四件事：
1. 曲库清单能被解析（key 唯一、文件在位、时长有效）；
2. ``get_track`` / ``stage_track`` 的命中与缺失行为；
3. 配方 → BGM 路径解析（音量 0 / 未选曲 / 曲库缺失 都不得给路径）；
4. 真 FFmpeg 渲染：选中曲目确实混进了成片（音频非静音），且 BGM 短于片长时循环铺满。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.orchestrator import Orchestrator  # noqa: E402
from app.schemas import RemixRecipe  # noqa: E402
from app.workers import bgm as bgm_library  # noqa: E402
from app.workers.renderer import VideoRenderer  # noqa: E402

PASSED: list[str] = []


def ok(label: str) -> None:
    PASSED.append(label)
    print(f"  ✓ {label}")


def fail(label: str, detail: str) -> None:
    print(f"  ✗ {label}：{detail}")
    raise SystemExit(1)


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def make_source(path: Path, seconds: int = 3) -> Path:
    """造一段 1080x1920、带 440Hz 正弦音轨的测试视频。"""
    proc = run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=blue:s=1080x1920:d={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ]
    )
    if proc.returncode != 0:
        fail("生成测试视频", proc.stderr.strip()[-400:])
    return path


def write_ass(path: Path) -> Path:
    path.write_text(
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,52,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,0,2,60,60,160,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,背景音乐冒烟\n",
        encoding="utf-8",
    )
    return path


def probe_streams(path: Path) -> list[dict]:
    proc = run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]
    )
    if proc.returncode != 0:
        fail("ffprobe 读取成片", proc.stderr.strip()[-400:])
    return json.loads(proc.stdout).get("streams", [])


def probe_duration(path: Path) -> float:
    proc = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)]
    )
    if proc.returncode != 0:
        fail("ffprobe 读取时长", proc.stderr.strip()[-400:])
    return float(proc.stdout.strip() or 0.0)


def mean_volume(path: Path) -> float:
    """返回成片音轨的平均音量（dB）；静音会拿到 -91 左右。"""
    proc = run(
        ["ffmpeg", "-hide_banner", "-i", str(path),
         "-af", "volumedetect", "-f", "null", "-"]
    )
    for line in proc.stderr.splitlines():
        if "mean_volume:" in line:
            return float(line.split("mean_volume:")[1].split("dB")[0].strip())
    fail("读取成片音量", proc.stderr.strip()[-400:])
    return -91.0


# ---- 1. 曲库清单 ---------------------------------------------------------

def test_library() -> None:
    print("\n[1/4] 曲库清单")
    tracks = bgm_library.list_tracks()
    if not tracks:
        fail("曲库清单", "没有读到任何曲目")
    ok(f"曲库清单可解析（{len(tracks)} 首）")

    keys = [t.key for t in tracks]
    if len(set(keys)) != len(keys):
        fail("曲库清单", "key 存在重复")
    ok("曲目 key 唯一")

    for track in tracks:
        if not track.path.is_file():
            fail("曲库清单", f"曲目文件缺失: {track.key} -> {track.file}")
        if track.duration <= 0:
            fail("曲库清单", f"曲目时长非法: {track.key}")
    ok("每首曲目文件在位且时长有效")

    licensed = [t for t in tracks if t.license]
    if len(licensed) != len(tracks):
        fail("曲库清单", "存在没有许可标注的曲目")
    ok("每首曲目都标注了许可")


# ---- 2. 取曲与备料 -------------------------------------------------------

def test_lookup_and_stage() -> None:
    print("\n[2/4] 取曲与备料")
    tracks = bgm_library.list_tracks()
    target = tracks[0]

    hit = bgm_library.get_track(target.key)
    if hit is None or hit.title != target.title:
        fail("get_track", f"按 key 未取到曲目: {target.key}")
    ok(f"get_track 按 key 命中（{target.key}）")

    if bgm_library.get_track("") is not None:
        fail("get_track", "空 key 竟返回了曲目")
    if bgm_library.get_track("不存在的曲目") is not None:
        fail("get_track", "未知 key 竟返回了曲目")
    ok("空 key / 未知 key 返回 None")

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        staged = bgm_library.stage_track(target.key, workdir)
        if staged is None or not staged.is_file():
            fail("stage_track", "没有备料成功")
        if staged.read_bytes() != target.path.read_bytes():
            fail("stage_track", "备料内容与曲库文件不一致")
        ok(f"stage_track 复制进任务目录（{staged.parent.name}/{staged.name}）")

    if bgm_library.stage_track("不存在的曲目", workdir_path()) is not None:
        fail("stage_track", "未知曲目竟备料成功")
    ok("未知曲目返回 None")


def workdir_path() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="kclip-bgm-"))
    return tmp


# ---- 3. 配方 → BGM 路径解析 ----------------------------------------------

def test_recipe_resolution() -> None:
    print("\n[3/4] 配方 → BGM 路径解析")
    orch = Orchestrator.__new__(Orchestrator)  # 纯逻辑方法，无需真实依赖
    tracks = bgm_library.list_tracks()
    key = tracks[0].key

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)

        recipe = RemixRecipe()
        recipe.effects.bgm_key = key
        recipe.effects.bgm_volume = 0.1
        path = orch._resolve_bgm_path(recipe, workdir)
        if path is None or not path.is_file():
            fail("解析 BGM 路径", "选中曲目却没有解析出路径")
        ok("选中曲目 → 解析出 BGM 路径")

        quiet = recipe.model_copy(deep=True)
        quiet.effects.bgm_volume = 0.0
        if orch._resolve_bgm_path(quiet, workdir) is not None:
            fail("解析 BGM 路径", "音量为 0 却仍给了路径")
        ok("音量为 0 → 不加 BGM")

        none = recipe.model_copy(deep=True)
        none.effects.bgm_key = ""
        if orch._resolve_bgm_path(none, workdir) is not None:
            fail("解析 BGM 路径", "未选曲却仍给了路径")
        ok("未选曲 → 不加 BGM")

        missing = recipe.model_copy(deep=True)
        missing.effects.bgm_key = "不存在的曲目"
        if orch._resolve_bgm_path(missing, workdir) is not None:
            fail("解析 BGM 路径", "曲目缺失却仍给了路径")
        ok("曲目缺失 → 不加 BGM（不炸渲染）")


# ---- 4. 真渲染混音 -------------------------------------------------------

def test_render_mix() -> None:
    print("\n[4/4] 真 FFmpeg 渲染混音")
    tracks = bgm_library.list_tracks()
    track = tracks[0]

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        source = make_source(workdir / "source.mp4", seconds=3)
        ass = write_ass(workdir / "subs.ass")

        recipe = RemixRecipe()
        recipe.effects.progress_bar = False
        recipe.effects.bgm_key = track.key
        recipe.effects.bgm_volume = 0.25

        staged = bgm_library.stage_track(track.key, workdir)
        renderer = VideoRenderer()

        out_with = workdir / "out_with_bgm.mp4"
        asyncio.run(
            renderer.render(
                source_path=source,
                ass_path=ass,
                output_path=out_with,
                recipe=recipe,
                duration=3.0,
                bgm_path=staged,
            )
        )
        if not out_with.is_file() or out_with.stat().st_size == 0:
            fail("渲染混音", "带 BGM 的成片没有产出")
        ok("带 BGM 渲染成功")

        streams = probe_streams(out_with)
        if not any(s.get("codec_type") == "audio" for s in streams):
            fail("渲染混音", "成片没有音轨")
        ok("成片保留音轨")

        duration = probe_duration(out_with)
        if not 2.0 <= duration <= 4.0:
            fail("渲染混音", f"成片时长异常: {duration}")
        ok(f"成片时长正常（{duration:.2f}s，BGM 未拉长片长）")

        loud = mean_volume(out_with)
        if loud < -40:
            fail("渲染混音", f"成片几乎静音: mean_volume={loud}dB")
        ok(f"成片音频非静音（mean_volume={loud}dB）")

        # 同一素材不加 BGM 的对照：混音前后人声仍在，BGM 只是叠加。
        out_without = workdir / "out_without_bgm.mp4"
        asyncio.run(
            renderer.render(
                source_path=source,
                ass_path=ass,
                output_path=out_without,
                recipe=recipe,
                duration=3.0,
            )
        )
        if not out_without.is_file():
            fail("渲染混音", "不加 BGM 的对照渲染失败")
        quiet = mean_volume(out_without)
        ok(f"对照渲染（无 BGM）成功，mean_volume={quiet}dB")

        # 加 BGM 是「叠加」，不该把人声按输入数除 2 压低 6dB。
        if loud < quiet - 1.0:
            fail("渲染混音", f"加 BGM 后人声被压低：{loud}dB < 对照 {quiet}dB")
        ok("加 BGM 不压低人声（amix normalize=false）")

        # 命令层面确认：短曲会循环铺满，而不是只放一遍就断。
        cmd = renderer._build_command(
            ffmpeg="ffmpeg",
            source_path=source,
            bgm_path=staged,
            output_path=out_with,
            graph="[0:v]null[v]",
            audio_label="[aout]",
            encoder="libx264",
            total=3.0,
        )
        if "-stream_loop" not in cmd:
            fail("渲染混音", "BGM 输入没有开启循环")
        if cmd[cmd.index("-stream_loop") + 1] != "-1":
            fail("渲染混音", "BGM 循环次数不是无限")
        ok("BGM 输入开启循环（短曲自动铺满片长）")


def test_preview_endpoint() -> None:
    """试听音频端点：整文件 200 + Range 206 + 未知曲目 404。"""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    resp = client.get("/api/system/bgm-tracks")
    if resp.status_code != 200:
        fail("试听端点", f"曲库列表返回 {resp.status_code}")
    tracks = resp.json()
    if not tracks:
        fail("试听端点", "曲库列表为空")
        return
    key = tracks[0]["key"]

    resp = client.get(f"/api/system/bgm-tracks/{key}/audio")
    if resp.status_code != 200:
        fail("试听端点", f"整文件返回 {resp.status_code}")
    elif len(resp.content) < 1024:
        fail("试听端点", "整文件内容过短")
    else:
        ok(f"整文件 200（{key}，{len(resp.content)} 字节）")

    resp = client.get(
        f"/api/system/bgm-tracks/{key}/audio", headers={"Range": "bytes=0-1023"}
    )
    if resp.status_code != 206:
        fail("试听端点", f"Range 请求返回 {resp.status_code}，应为 206")
    elif len(resp.content) != 1024:
        fail("试听端点", f"Range 返回 {len(resp.content)} 字节，应为 1024")
    elif resp.headers.get("content-range", "").split("/")[0] != "bytes 0-1023":
        fail("试听端点", f"Content-Range 不对：{resp.headers.get('content-range')}")
    else:
        ok("Range 断点续传 206（bytes 0-1023）")

    resp = client.get("/api/system/bgm-tracks/__missing__/audio")
    if resp.status_code != 404:
        fail("试听端点", f"未知曲目返回 {resp.status_code}，应为 404")
    else:
        ok("未知曲目返回 404")


def main() -> int:
    print("=" * 60)
    print("BGM 曲库 / 混音链路冒烟测试")
    print("=" * 60)
    test_library()
    test_lookup_and_stage()
    test_recipe_resolution()
    test_render_mix()
    test_preview_endpoint()
    print("\n" + "=" * 60)
    print(f"BGM SMOKE OK —— {len(PASSED)} 项全部通过")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
