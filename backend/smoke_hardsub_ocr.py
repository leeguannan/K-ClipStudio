"""画面硬字幕 OCR 模式（subtitle_source="ocr"）离线冒烟测试。

覆盖：
1. 用真实 FFmpeg 生成带变化硬字幕的测试视频（0~2s 空画面 / 2~5s HELLO WORLD /
   5~8s GOODBYE NOW，静止帧重复），验证 detect_subtitle_segments 把重复帧合并成
   稳定区间、并在换句处切段（3 段），且过滤 <0.3s 的闪帧阈值生效；
2. extract_roi_crops 裁出 ROI 条图（宽度封顶 960px）；
3. Mock 百炼视觉模型（httpx 风格 client）：分批（每批 ≤6 张）、提示词编号 0..k-1 且
   要求严格 JSON、按 KCLIP_LLM_VISION_MODEL / KCLIP_LLM_MODEL 选模型；
4. postprocess_segments：丢弃空串、相邻高度相似（ratio≥0.85 且间隔≤0.8s）合并、
   结果为空时抛 HardsubOcrError 并提示切换 ROI 或改用语音转写；
5. extract_hardsub_subtitles 端到端（Mock VL）：空串过滤、重复合并、临时裁图目录在
   finally 中彻底清理（成功与失败两条路径）；
6. API 与编排契约：subtitle_source="ocr" / hardsub_roi 落库回读；旧字段
   use_platform_subtitles=True 映射为 subtitle_source="platform"；ocr 模式跳过提音与
   ASR（即使 demucs_enabled=True），剪裁后 OCR（不对 OCR 跑 remap）并正常进入
   TRANSLATING → AWAITING_REVIEW，断点续跑不重复 OCR。

用法::

    cd backend && .venv/bin/python smoke_hardsub_ocr.py
"""

from __future__ import annotations

import asyncio
import json
import json as json_module
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

TMP = Path(tempfile.mkdtemp(prefix="kclip-hardsub-smoke-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "hardsub.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.db import Database  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402
from app.schemas import TaskStatus  # noqa: E402
from app.workers import hardsub_ocr as ho  # noqa: E402
from app.workers.downloader import DownloadOutcome, VideoDownloader  # noqa: E402

FFMPEG = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
FFPROBE = "/opt/homebrew/opt/ffmpeg-full/bin/ffprobe"
FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
FONT = next((p for p in FONT_CANDIDATES if Path(p).is_file()), "")

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


def make_hardsub_video(path: Path, seconds: int = 8) -> None:
    """生成硬字幕测试视频：0~2s 空画面，2~5s HELLO WORLD，5~8s GOODBYE NOW。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    assert FONT, "找不到可用的 drawtext 字体"
    style = f"fontfile={FONT}:fontcolor=white:fontsize=36:x=(w-text_w)/2:y=h*0.78"
    vf = (
        f"drawtext={style}:text='HELLO WORLD':enable='gte(t,2)*lt(t,5)',"
        f"drawtext={style}:text='GOODBYE NOW':enable='gte(t,5)*lt(t,8)'"
    )
    subprocess.run(
        [
            FFMPEG, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=black:s=640x360:d={seconds}:r=25",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
    )


def probe_dims(path: Path) -> tuple[int, int]:
    proc = subprocess.run(
        [
            FFPROBE, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    stream = json.loads(proc.stdout)["streams"][0]
    return int(stream["width"]), int(stream["height"])


# ---- 1. 帧差检测 + ROI 裁图 -------------------------------------------------


async def test_detect_and_crops(video: Path) -> None:
    check(
        "ROI 预设：bottom/lower_mid/top/bottom_wide/full 五档比例与契约一致",
        ho.ROI_PRESETS == {
            "bottom": (0.72, 0.98),
            "lower_mid": (0.55, 0.85),
            "top": (0.04, 0.28),
            "bottom_wide": (0.55, 0.98),
            "full": (0.0, 1.0),
        },
        str(ho.ROI_PRESETS),
    )

    segments = await ho.detect_subtitle_segments(FFMPEG, FFPROBE, video, 8.0, "bottom", 1.5)
    detail = str(segments)
    check(
        "检测：空画面 + 2 句不同文字切出 3 个候选区间",
        len(segments) == 3,
        detail,
    )
    if len(segments) == 3:
        (s0, e0), (s1, e1), (s2, e2) = segments
        check(
            "检测：静止重复帧合并（每句是一个完整稳定区间，不被碎片化）",
            abs(s0) < 1e-6 and abs(s1 - e0) < 1e-6 and abs(s2 - e1) < 1e-6
            and abs(e0 - 2.0) <= 0.7 and abs(e1 - 5.333) <= 0.7
            and (e1 - s1) >= 2.5 and (e2 - s2) >= 2.0,
            detail,
        )
        check(
            "检测：过滤极短闪帧（所有区间 ≥ 0.3s）且覆盖到片尾",
            all((e - s) >= 0.3 for s, e in segments) and abs(e2 - 8.0) < 1e-6,
            detail,
        )

    # 短于 0.3s 的区间被丢弃：最小长度提高到 4s 时没有任何区间满足（验证阈值过滤生效）。
    long_min = await ho.detect_subtitle_segments(
        FFMPEG, FFPROBE, video, 8.0, "bottom", 1.5, min_segment_seconds=4.0
    )
    check("检测：min_segment_seconds 过滤生效（4s 阈值下无候选）", long_min == [], str(long_min))

    try:
        await ho.detect_subtitle_segments(FFMPEG, FFPROBE, video, 8.0, "middle", 1.5)
        check("检测：未知 ROI 预设报错", False, "未抛异常")
    except ho.HardsubOcrError as exc:
        check("检测：未知 ROI 预设抛出 HardsubOcrError", "ROI" in str(exc), str(exc)[:80])

    # 裁图：每段取中点裁 ROI 条图，单条宽 ≤ 960。
    crops_dir = TMP / "crops-direct"
    crops = await ho.extract_roi_crops(
        FFMPEG, FFPROBE, video, segments, "bottom", crops_dir
    )
    dims = [probe_dims(p) for p in crops if p.is_file()]
    check(
        "裁图：每个候选区间一张 JPEG 且宽高正确（640x92）",
        len(crops) == len(segments) and len(dims) == len(segments)
        and all(p.stat().st_size > 0 for p in crops)
        and all(w == 640 and h == 92 for w, h in dims),
        str(dims),
    )

    # 宽屏片源：裁图宽度封顶 960px。
    wide = TMP / "wide.mp4"
    subprocess.run(
        [
            FFMPEG, "-y", "-v", "error", "-i", str(video),
            "-vf", "scale=1920:1080", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", str(wide),
        ],
        check=True,
    )
    wide_crops = await ho.extract_roi_crops(
        FFMPEG, FFPROBE, wide, [(2.0, 5.0)], "bottom", TMP / "crops-wide", max_width=2000
    )
    wide_dims = probe_dims(wide_crops[0]) if wide_crops else (0, 0)
    check(
        "裁图：1920 宽片源的条图宽度封顶 1280px（height>0）",
        len(wide_crops) == 1 and wide_dims[0] == ho.MAX_CROP_WIDTH and wide_dims[1] > 0,
        str(wide_dims),
    )

    # ---- 回归 a：动态背景（亮度渐变 + 动态噪点）无新字幕时不得切段爆炸 ----
    def _make_dynamic_video(path: Path) -> None:
        vf = (
            "noise=alls=18:allf=t+u,"
            "eq=brightness='-0.08+0.16*mod(t,2)/2':saturation='1.0'"
        )
        subprocess.run(
            [
                FFMPEG, "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=0x101010:s=640x360:d=12:r=25",
                "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
                "-pix_fmt", "yuv420p", str(path),
            ],
            check=True,
        )

    dynamic = TMP / "dynamic_bg.mp4"
    _make_dynamic_video(dynamic)
    dyn_segs = await ho.detect_subtitle_segments(FFMPEG, FFPROBE, dynamic, 12.0, "bottom", 1.5)
    check(
        "回归：背景亮度渐变 + 动态高噪视频不超 MAX_SEGMENTS 上限（默认 80）",
        len(dyn_segs) <= ho.DEFAULT_MAX_SEGMENTS and 0 < len(dyn_segs),
        f"segments={len(dyn_segs)} limit={ho.DEFAULT_MAX_SEGMENTS}",
    )
    check(
        "回归：MAX_SEGMENTS 默认值为 80 且 KCLIP_HARDSUB_MAX_SEGMENTS 可覆盖",
        ho.DEFAULT_MAX_SEGMENTS == 80
        and ho.resolve_max_segments(None) == 80
        and (lambda: (
            os.environ.__setitem__("KCLIP_HARDSUB_MAX_SEGMENTS", "7"),
            ho.resolve_max_segments(None) == 7,
            os.environ.pop("KCLIP_HARDSUB_MAX_SEGMENTS", None),
        )[1])(),
        f"default={ho.DEFAULT_MAX_SEGMENTS}",
    )
    check(
        "回归：diff 阈值支持 KCLIP_HARDSUB_DIFF_THRESHOLD 覆盖",
        (lambda: (
            os.environ.__setitem__("KCLIP_HARDSUB_DIFF_THRESHOLD", "33.5"),
            abs(ho.resolve_diff_threshold(None) - 33.5) < 1e-9
            and abs(ho.resolve_diff_threshold(12.0) - 12.0) < 1e-9,
            os.environ.pop("KCLIP_HARDSUB_DIFF_THRESHOLD", None),
        )[1])(),
        "",
    )

    # 超过上限时等距抽稀：用极低阈值把动态视频切出大量碎片，验证被压到上限。
    os.environ["KCLIP_HARDSUB_MAX_SEGMENTS"] = "5"
    try:
        thinned = await ho.detect_subtitle_segments(
            FFMPEG, FFPROBE, dynamic, 12.0, "bottom", 1.5, diff_threshold=0.001
        )
        check(
            "回归：候选超过上限时按时间等距抽稀到上限（≤5 且覆盖全片）",
            len(thinned) <= 5 and len(thinned) >= 1
            and thinned[0][0] <= 0.7 and thinned[-1][1] >= 11.0,
            f"n={len(thinned)} first={thinned[0] if thinned else None} last={thinned[-1] if thinned else None}",
        )
    finally:
        os.environ.pop("KCLIP_HARDSUB_MAX_SEGMENTS", None)

    # 片尾安全夹取：候选段终点超过片长时 t_mid 夹到 duration-0.05，裁图仍成功。
    tail_crops = await ho.extract_roi_crops(
        FFMPEG, FFPROBE, video, [(7.5, 9.0)], "bottom", TMP / "crops-tail", duration=8.0
    )
    check(
        "回归：t_mid 超出片尾时按 duration-0.05 夹取并成功裁图",
        len(tail_crops) == 1 and tail_crops[0].is_file() and tail_crops[0].stat().st_size > 0,
        str(tail_crops),
    )


    # 回归：空帧（n_frames <= 0）时 _detect_sync 返回 ([], False)，detect 返回 []，不抛解包异常。
    _zero_frame_run_calls = {"n": 0}

    def _zero_frame_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        _zero_frame_run_calls["n"] += 1
        if kwargs.get("text"):
            # ffprobe 探尺寸（_probe_video_size 传 text=True）
            return subprocess.CompletedProcess(args=args, returncode=0, stdout='{"streams":[{"width":640,"height":360}]}', stderr="")
        # ffmpeg 解码 ROI 灰度流：返回空 stdout（0 帧）
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=b"", stderr=b"")

    _real_run = ho.subprocess.run
    ho.subprocess.run = _zero_frame_run  # type: ignore[assignment]
    try:
        direct = ho._detect_sync(
            FFMPEG, FFPROBE, video, 8.0, ho.ROI_PRESETS["bottom"], 1.5, 320, 8.0, 0.3, 60.0
        )
        via_public = await ho.detect_subtitle_segments(FFMPEG, FFPROBE, video, 8.0, "bottom", 1.5)
    finally:
        ho.subprocess.run = _real_run  # type: ignore[assignment]
    check(
        "回归：n_frames<=0 空帧时 _detect_sync 返回 ([], False)、detect 返回 []（无解包异常）",
        direct == ([], False) and via_public == [],
        f"direct={direct} detect={via_public}",
    )


# ---- 2. Mock 百炼视觉模型 -----------------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


class MockVisionClient:
    """httpx.AsyncClient 风格的假客户端：按批把编号映射为文本并回 JSON 数组。"""

    def __init__(
        self,
        texts: list[str] | None = None,
        *,
        fail_status: int | None = None,
        content_fn: Callable[[int, int, str], str] | None = None,
    ) -> None:
        self._texts = texts
        self._fail_status = fail_status
        self._content_fn = content_fn
        self._offset = 0
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, headers: dict[str, str] | None = None, json: Any = None) -> FakeResponse:
        self.calls.append({"url": url, "headers": headers or {}, "json": json})
        if self._fail_status is not None:
            return FakeResponse(self._fail_status, None, "vision backend boom")
        content = json["messages"][0]["content"]
        image_count = sum(1 for part in content if part.get("type") == "image_url")
        base = self._offset
        self._offset += image_count
        if self._content_fn is not None:
            body = self._content_fn(base, image_count, content[-1].get("text", ""))
        else:
            if self._texts is not None:
                batch_texts = self._texts[base : base + image_count]
            else:
                batch_texts = [f"T{base + i}" for i in range(image_count)]
            items = [{"idx": i, "text": t} for i, t in enumerate(batch_texts)]
            body = json_module.dumps(items, ensure_ascii=False)
        return FakeResponse(200, {"choices": [{"message": {"content": body}}]})


async def test_recognize_mock() -> None:
    crop_dir = TMP / "mock-crops"
    crop_dir.mkdir(parents=True, exist_ok=True)
    crops = []
    for i in range(8):
        p = crop_dir / f"crop_{i:04d}.jpg"
        p.write_bytes(bytes([0xFF, 0xD8, 0xFF, 0xE0]) + b"fake-jpeg-bytes" + bytes([i]))
        crops.append(p)

    env_keys = ["KCLIP_LLM_VISION_MODEL", "KCLIP_LLM_MODEL", "KCLIP_LLM_API_KEY", "DASHSCOPE_API_KEY"]
    saved = {k: os.environ.get(k) for k in env_keys}
    for k in env_keys:
        os.environ.pop(k, None)
    os.environ["KCLIP_LLM_VISION_MODEL"] = "qwen-vl-test"
    os.environ["KCLIP_LLM_API_KEY"] = "sk-test-key"
    try:
        client = MockVisionClient()
        progress: list[tuple[float, str]] = []
        results = await ho.recognize_crops_with_bailian(
            crops, client=client, on_progress=lambda p, m: progress.append((p, m))
        )
        check(
            "视觉模型：8 张裁图按每批最多 6 张分为 2 批（6 + 2）",
            len(client.calls) == 2
            and sum(1 for p in client.calls[0]["json"]["messages"][0]["content"] if p.get("type") == "image_url") == 6
            and sum(1 for p in client.calls[1]["json"]["messages"][0]["content"] if p.get("type") == "image_url") == 2,
            f"calls={len(client.calls)}",
        )
        check(
            "视觉模型：返回结果与裁图一一对齐（含批次偏移）",
            results == [f"T{i}" for i in range(8)],
            str(results),
        )
        first = client.calls[0] if client.calls else {"url": "", "headers": {}, "json": {}}
        payload = first["json"]
        user_content = payload["messages"][0]["content"]
        prompt = user_content[-1]["text"] if user_content else ""
        check(
            "视觉模型：请求地址/鉴权/模型名/非流式 payload 正确",
            first["url"] == ho.DEFAULT_BASE_URL + "/chat/completions"
            and first["headers"].get("Authorization") == "Bearer sk-test-key"
            and payload.get("model") == "qwen-vl-test"
            and payload.get("stream") is False,
            f"url={first['url']} model={payload.get('model')}",
        )
        check(
            "视觉模型：提示词按顺序标明编号 0..5，要求严格 JSON 且原文抄写不翻译",
            "0, 1, 2, 3, 4, 5" in prompt and "JSON" in prompt and "idx" in prompt
            and "不要翻译" in prompt and "水印" in prompt,
            prompt[:100],
        )
        check(
            "视觉模型：裁图以 base64 data URL 独立发送",
            all(
                part.get("type") == "image_url"
                and part["image_url"]["url"].startswith("data:image/jpeg;base64,")
                for part in user_content[:-1]
            ) and len(user_content) == 7,
            f"parts={len(user_content)}",
        )
        check(
            "视觉模型：进度回调覆盖两批（2 条消息）",
            len(progress) == 2 and abs(progress[-1][0] - 100.0) < 1e-6,
            str(progress),
        )

        # 未配置 KCLIP_LLM_VISION_MODEL 时回退读 KCLIP_LLM_MODEL。
        os.environ.pop("KCLIP_LLM_VISION_MODEL", None)
        os.environ["KCLIP_LLM_MODEL"] = "qwen-vl-fallback"
        fb_client = MockVisionClient(texts=["ONLY ONE"])
        fb_results = await ho.recognize_crops_with_bailian(crops[:1], client=fb_client)
        check(
            "视觉模型：KCLIP_LLM_VISION_MODEL 缺省时读取 KCLIP_LLM_MODEL",
            fb_results == ["ONLY ONE"]
            and fb_client.calls[0]["json"].get("model") == "qwen-vl-fallback",
            str(fb_results),
        )

        # 代码围栏 + 对象形状容错。
        fenced = "```json" + chr(10) + '[{"idx":0,"text":"한글 원문"},{"idx":1,"text":"   "}]' + chr(10) + "```"
        parsed = ho._parse_vision_json(fenced, 2)
        check("视觉模型：解析容错（markdown 代码围栏、空白文本）", parsed == ["한글 원문", ""], str(parsed))
        wrapped = ho._parse_vision_json(json.dumps({"results": [{"idx": 1, "text": "B"}, {"idx": 0, "text": "A"}]}), 2)
        check("视觉模型：解析容错（对象包裹 + idx 对齐）", wrapped == ["A", "B"], str(wrapped))

        # ---- 回归 b：HTTP 429 后重试成功（第 1 次 429，第 2 次 200） ----
        class FlakyThenOkClient:
            """第 1 次 POST 返回 429，之后返回 200 的正常响应。"""

            def __init__(self, call_log: list[str], sleeps: list[float]) -> None:
                self.calls = 0
                self.sleeps = sleeps
                self.call_log = call_log

            async def post(self, url: str, headers: dict[str, str] | None = None, json: Any = None) -> FakeResponse:
                self.calls += 1
                self.call_log.append(f"post#{self.calls}")
                if self.calls == 1:
                    return FakeResponse(429, None, "rate limited")
                content = json["messages"][0]["content"]
                n = sum(1 for part in content if part.get("type") == "image_url")
                body = json_module.dumps([{"idx": i, "text": f"R{i}"} for i in range(n)], ensure_ascii=False)
                return FakeResponse(200, {"choices": [{"message": {"content": body}}]})

        sleep_log: list[float] = []
        real_sleep = asyncio.sleep

        async def _fake_sleep(seconds: float) -> None:
            sleep_log.append(round(float(seconds), 3))
            await real_sleep(0)

        asyncio.sleep = _fake_sleep  # type: ignore[assignment]
        try:
            flaky = FlakyThenOkClient([], sleep_log)
            retry_results = await ho.recognize_crops_with_bailian(crops[:2], client=flaky)
        finally:
            asyncio.sleep = real_sleep  # type: ignore[assignment]
        check(
            "回归：视觉模型 HTTP 429 后重试成功（第 1 次 429，第 2 次 200）",
            flaky.calls == 2 and retry_results == ["R0", "R1"],
            f"calls={flaky.calls} results={retry_results}",
        )
        check(
            "回归：429 重试退避时长为 0.5s（第一次退避）",
            sleep_log[:1] == [0.5],
            f"sleeps={sleep_log}",
        )

        # HTTP 错误 → HardsubOcrError。
        retry_500_log: list[float] = []
        real_sleep2 = asyncio.sleep

        async def _fake_sleep2(seconds: float) -> None:
            retry_500_log.append(round(float(seconds), 3))
            await real_sleep2(0)

        asyncio.sleep = _fake_sleep2  # type: ignore[assignment]
        try:
            await ho.recognize_crops_with_bailian(crops[:1], client=MockVisionClient(fail_status=500))
            check("视觉模型：HTTP 500 抛 HardsubOcrError", False, "未抛异常")
        except ho.HardsubOcrError as exc:
            check("视觉模型：HTTP 500 抛 HardsubOcrError 并带状态码", "HTTP 500" in str(exc), str(exc)[:80])
        finally:
            asyncio.sleep = real_sleep2  # type: ignore[assignment]
        check(
            "回归：5xx 连续失败共尝试 3 次（2 次退避 0.5s / 1.0s）后放弃",
            retry_500_log == [0.5, 1.0],
            f"sleeps={retry_500_log}",
        )

        # 缺模型配置：直接报可执行错误。
        for k in ("KCLIP_LLM_VISION_MODEL", "KCLIP_LLM_MODEL"):
            os.environ.pop(k, None)
        try:
            await ho.recognize_crops_with_bailian(crops[:1], client=MockVisionClient())
            check("视觉模型：缺模型配置报错", False, "未抛异常")
        except ho.HardsubOcrError as exc:
            check(
                "视觉模型：缺模型配置抛 HardsubOcrError 且给出配置项名",
                "KCLIP_LLM_VISION_MODEL" in str(exc),
                str(exc)[:80],
            )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---- 3. 后处理 -----------------------------------------------------------------


def test_postprocess() -> None:
    segments = [(0.0, 2.0), (2.5, 5.0), (5.1, 8.0), (9.2, 10.5), (10.6, 12.0)]
    texts = ["", "안녕하세요 여러분", "안녕하세요 여러분!", "완전히 다른 문장", "COMPLETELY DIFFERENT"]
    items = ho.postprocess_segments(segments, texts)
    check(
        "后处理：丢弃空文本；相邻相似文本合并（延长 end、保留更完整文本）；不相似不合并",
        len(items) == 3
        and items[0].id == 0 and abs(items[0].start - 2.5) < 1e-6 and abs(items[0].end - 8.0) < 1e-6
        and items[0].ko == "안녕하세요 여러분!" and items[0].zh == ""
        and items[1].id == 1 and abs(items[1].start - 9.2) < 1e-6 and items[1].ko == "완전히 다른 문장"
        and items[2].id == 2 and items[2].ko == "COMPLETELY DIFFERENT" and items[2].zh == "",
        str([(i.id, i.start, i.end, i.ko, i.zh) for i in items]),
    )

    # 间隔 > 0.8s 即使文本高度相似也不合并。
    far = ho.postprocess_segments([(0.0, 2.0), (2.9, 4.0)], ["HELLO WORLD", "HELLO WORLD"])
    check("后处理：相似文本间隔 >0.8s 不合并", len(far) == 2, str([(i.start, i.end) for i in far]))

    # 多行文本折叠为空格连接。
    ml = ho.postprocess_segments([(0.0, 2.0)], ["첫 줄" + chr(10) + "둘째 줄"])
    check("后处理：多行字幕合为单行", bool(ml) and ml[0].ko == "첫 줄 둘째 줄", str(ml[0].ko if ml else None))

    # 全部为空 → HardsubOcrError，提示切换 ROI 或改用语音转写。
    try:
        ho.postprocess_segments([(0.0, 2.0), (2.0, 4.0)], ["   ", ""])
        check("后处理：结果为空抛错", False, "未抛异常")
    except ho.HardsubOcrError as exc:
        msg = str(exc)
        check("后处理：结果为空提示切换 ROI 或改用语音转写", "ROI" in msg and "语音转写" in msg, msg[:90])

    try:
        ho.postprocess_segments([(0.0, 2.0)], ["a", "b"])
        check("后处理：长度不一致抛错", False, "未抛异常")
    except ho.HardsubOcrError:
        check("后处理：长度不一致抛 HardsubOcrError", True)


# ---- 4. 端到端（Mock VL）+ 临时目录清理 ----------------------------------------


async def test_e2e_and_cleanup(video: Path) -> None:
    saved_env = {
        k: os.environ.get(k)
        for k in ("KCLIP_LLM_VISION_MODEL", "KCLIP_LLM_API_KEY", "KCLIP_HARDSUB_ENGINE")
    }
    os.environ["KCLIP_LLM_VISION_MODEL"] = "qwen-vl-test"
    os.environ["KCLIP_LLM_API_KEY"] = "sk-test-key"
    # 方案 B：默认 auto 会优先走 Apple Vision；此用例验证百炼 VL 回退链路，强制 bailian。
    os.environ["KCLIP_HARDSUB_ENGINE"] = "bailian"
    created_dirs: list[str] = []
    original_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*args: Any, **kwargs: Any) -> str:
        d = original_mkdtemp(*args, **kwargs)
        created_dirs.append(d)
        return d

    tempfile.mkdtemp = recording_mkdtemp  # type: ignore[assignment]
    try:
        client = MockVisionClient(texts=["", "HELLO WORLD", "GOODBYE NOW"])
        progress: list[tuple[float, str]] = []
        items = await ho.extract_hardsub_subtitles(
            FFMPEG, FFPROBE, video, 8.0, "bottom", client=client,
            on_progress=lambda p, m: progress.append((p, m)),
        )
        check(
            "端到端：空串片段被过滤，产出 2 条 SubtitleItem(ko=原文, zh='')",
            len(items) == 2
            and items[0].id == 0 and items[0].ko == "HELLO WORLD" and items[0].zh == ""
            and items[0].start >= 1.5 and items[0].end <= 6.0
            and items[1].id == 1 and items[1].ko == "GOODBYE NOW" and items[1].zh == ""
            and items[1].end <= 8.0,
            str([(i.id, round(i.start, 2), round(i.end, 2), i.ko) for i in items]),
        )
        check(
            "端到端：临时裁图目录已创建且在 finally 中彻底清理",
            len(created_dirs) >= 1 and all(not Path(d).exists() for d in created_dirs),
            f"created={created_dirs}",
        )
        check(
            "端到端：进度回调首尾覆盖（0% → 100%）",
            bool(progress) and abs(progress[0][0]) < 1e-6 and abs(progress[-1][0] - 100.0) < 1e-6,
            str([(round(p, 1), m) for p, m in progress][:2] + progress[-1:]),
        )

        # 失败路径：全部识别为空 → HardsubOcrError，且临时目录同样被清理。
        before = len(created_dirs)
        client_empty = MockVisionClient(texts=["", "", ""])
        try:
            await ho.extract_hardsub_subtitles(
                FFMPEG, FFPROBE, video, 8.0, "bottom", client=client_empty
            )
            check("端到端：全部为空时抛 HardsubOcrError", False, "未抛异常")
        except ho.HardsubOcrError as exc:
            msg = str(exc)
            check(
                "端到端：失败路径抛 HardsubOcrError 且提示切换 ROI/语音转写",
                "ROI" in msg and "语音转写" in msg,
                msg[:80],
            )
        check(
            "端到端：失败路径的临时裁图目录也被彻底清理",
            len(created_dirs) > before and all(not Path(d).exists() for d in created_dirs),
            f"created={created_dirs}",
        )
    finally:
        tempfile.mkdtemp = original_mkdtemp  # type: ignore[assignment]
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---- 5. API 契约 ----------------------------------------------------------------


def test_api() -> None:
    from fastapi.testclient import TestClient
    from app import main as main_mod
    from app.main import app

    with TestClient(app) as client:
        original_spawn = main_mod._orchestrator.spawn_pipeline
        main_mod._orchestrator.spawn_pipeline = lambda task_id: None  # type: ignore[method-assign]
        try:
            r_ocr = client.post(
                "/api/tasks",
                json={
                    "source_url": "https://example.invalid/ocr-task",
                    "subtitle_source": "ocr",
                    "hardsub_roi": "lower_mid",
                },
            )
            body = r_ocr.json() if r_ocr.status_code == 201 else {}
            tid = body.get("id", "")
            r_get = client.get(f"/api/tasks/{tid}") if tid else None
            got = r_get.json() if r_get is not None and r_get.status_code == 200 else {}
            check(
                "API：POST /api/tasks 透传 subtitle_source=ocr / hardsub_roi 并落库回读",
                r_ocr.status_code == 201 and body.get("subtitle_source") == "ocr"
                and body.get("hardsub_roi") == "lower_mid" and body.get("use_platform_subtitles") is False
                and got.get("subtitle_source") == "ocr" and got.get("hardsub_roi") == "lower_mid",
                f"{r_ocr.status_code} {str(body)[:120]}",
            )

            r_default = client.post("/api/tasks", json={"source_url": "https://example.invalid/plain"})
            d = r_default.json() if r_default.status_code == 201 else {}
            check(
                "API：默认任务为 asr + bottom（旧行为不变）",
                r_default.status_code == 201 and d.get("subtitle_source") == "asr"
                and d.get("hardsub_roi") == "bottom" and d.get("use_platform_subtitles") is False,
                f"{r_default.status_code} {str(d)[:100]}",
            )

            r_legacy = client.post(
                "/api/tasks",
                json={"source_url": "https://example.invalid/legacy", "use_platform_subtitles": True},
            )
            lg = r_legacy.json() if r_legacy.status_code == 201 else {}
            check(
                "API：旧字段 use_platform_subtitles=True 映射为 subtitle_source=platform",
                r_legacy.status_code == 201 and lg.get("subtitle_source") == "platform"
                and lg.get("use_platform_subtitles") is True and lg.get("hardsub_roi") == "bottom",
                f"{r_legacy.status_code} {str(lg)[:100]}",
            )

            r_explicit = client.post(
                "/api/tasks",
                json={
                    "source_url": "https://example.invalid/explicit-asr",
                    "subtitle_source": "asr",
                    "use_platform_subtitles": True,
                },
            )
            ex = r_explicit.json() if r_explicit.status_code == 201 else {}
            check(
                "API：显式 subtitle_source=asr 优先，同步把 use_platform_subtitles 置 False",
                r_explicit.status_code == 201 and ex.get("subtitle_source") == "asr"
                and ex.get("use_platform_subtitles") is False,
                f"{r_explicit.status_code} {str(ex)[:100]}",
            )

            r_bad_src = client.post(
                "/api/tasks",
                json={"source_url": "https://example.invalid/bad", "subtitle_source": "vision"},
            )
            r_bad_roi = client.post(
                "/api/tasks",
                json={"source_url": "https://example.invalid/bad2", "hardsub_roi": "middle"},
            )
            check(
                "API：非法 subtitle_source / hardsub_roi 返回 422",
                r_bad_src.status_code == 422 and r_bad_roi.status_code == 422,
                f"{r_bad_src.status_code} / {r_bad_roi.status_code}",
            )
        finally:
            main_mod._orchestrator.spawn_pipeline = original_spawn  # type: ignore[method-assign]


# ---- 6. 编排契约：剪裁后 OCR、跳过提音/ASR、断点续跑 --------------------------


class HardsubFakeDownloader(VideoDownloader):
    def __init__(self, source: Path) -> None:
        super().__init__(ffmpeg_bin=FFMPEG, ffprobe_bin=FFPROBE)
        self._source = source
        self.download_calls: list[dict[str, Any]] = []

    async def download(self, source_url, workdir, cookies_path=None, on_progress=None,
                       source_language="auto", use_platform_subtitles=False):
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        self.download_calls.append(
            {"source_language": source_language, "use_platform_subtitles": use_platform_subtitles}
        )
        target = workdir / "source.mp4"
        target.write_bytes(self._source.read_bytes())
        return DownloadOutcome(
            source_path=target,
            title="硬字幕测试",
            metadata={"title": "硬字幕测试", "duration": 8.0},
        )


class SpyASR:
    def __init__(self) -> None:
        self.called = 0

    async def transcribe_audio(self, *args, **kwargs):
        self.called += 1
        return []


class SpyTranslator:
    def __init__(self) -> None:
        self.called = 0
        self.translate_calls: list[dict[str, Any]] = []
        self.publish_calls: list[dict[str, Any]] = []

    async def translate(self, subtitles, **kwargs):
        self.called += 1
        self.translate_calls.append({"count": len(subtitles), **kwargs})
        self.last_visual_context = {"show_brief": f"本任务简报-{len(subtitles)}条"}
        return [
            item.model_copy(update={"zh": f"译文{index + 1}：{item.ko}"})
            for index, item in enumerate(subtitles)
        ]

    async def generate_publish_meta(self, *args, **kwargs):
        self.publish_calls.append(dict(kwargs))
        raise RuntimeError("stub: 发布文案关闭")


class HardsubOrchestrator(Orchestrator):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._spy_asr = SpyASR()
        self._spy_translator = SpyTranslator()

    @property
    def asr(self):
        return self._spy_asr

    @property
    def translator(self):
        return self._spy_translator


async def test_pipeline(video: Path) -> None:
    recognize_calls: list[int] = []
    original_recognize = ho.recognize_crops_with_bailian

    async def fake_recognize(crops, **kwargs):
        recognize_calls.append(len(crops))
        mapping = {2: ["HELLO WORLD", "GOODBYE NOW"], 3: ["", "HELLO WORLD", "GOODBYE NOW"]}
        return mapping.get(len(crops), [""] * len(crops))[: len(crops)]

    db = Database()
    await db.connect()
    orch = HardsubOrchestrator(
        db=db, downloader=HardsubFakeDownloader(video), workspace_root=TMP / "workspace"
    )
    orch._capture_loop()

    task_id = "ocr-e2e"
    workdir = TMP / "workspace" / "tasks" / task_id
    workdir.mkdir(parents=True, exist_ok=True)
    # 人工剪裁 2~7s：原 2~5s 的 HELLO WORLD → 0~3s；5~8s 的 GOODBYE NOW → 3~5s。
    (workdir / "trim_plan.json").write_text(
        json.dumps({"start": 2.0, "end": 7.0, "applied": False}), encoding="utf-8"
    )
    await db.create_task(
        task_id=task_id,
        source_url="https://example.invalid/video",
        workdir=str(workdir),
        cookies_path=None,
        auto_pipeline=False,
        demucs_enabled=True,
        pause_for_trim=False,
        source_language="ko",
        subtitle_source="ocr",
        hardsub_roi="bottom",
    )
    await db.update_task(task_id, status=TaskStatus.QUEUED)

    ho.recognize_crops_with_bailian = fake_recognize  # type: ignore[assignment]
    try:
        await orch.run_pipeline(task_id)
    finally:
        ho.recognize_crops_with_bailian = original_recognize  # type: ignore[assignment]
    task = await db.get_task(task_id)
    assert task is not None
    if task.status == TaskStatus.FAILED:
        print("  任务失败原因:", task.error)
    check(
        "编排：ocr 任务跑完流水线停在 AWAITING_REVIEW（复用 TRANSLATING 精翻）",
        task.status == TaskStatus.AWAITING_REVIEW,
        f"{task.status.value} error={task.error}",
    )
    check(
        "编排：subtitle_source=ocr / hardsub_roi 落库且 use_platform_subtitles=False",
        task.subtitle_source == "ocr" and task.hardsub_roi == "bottom"
        and task.use_platform_subtitles is False,
        f"{task.subtitle_source}/{task.hardsub_roi}/{task.use_platform_subtitles}",
    )
    subs = task.subtitles
    check(
        "编排：硬字幕原文落库（ko=原文）并经 Translator 补齐中文（zh=译文）",
        len(subs) == 2
        and subs[0].ko == "HELLO WORLD" and subs[0].zh == "译文1：HELLO WORLD"
        and subs[1].ko == "GOODBYE NOW" and subs[1].zh == "译文2：GOODBYE NOW",
        str([(i.ko, i.zh) for i in subs]),
    )
    check(
        "编排：OCR 在剪裁后执行、天然对齐剪后时间轴（0~3.33s / 3.33~5s），未做 remap",
        len(subs) == 2 and abs(subs[0].start) < 0.05
        and 2.5 <= subs[0].end <= 3.8 and 2.5 <= subs[1].start <= 3.8
        and abs(subs[1].end - 5.0) < 0.35,
        str([(round(i.start, 3), round(i.end, 3)) for i in subs]),
    )
    plan = json.loads((workdir / "trim_plan.json").read_text(encoding="utf-8"))
    check(
        "编排：剪裁计划 applied/proxy_ready 已落盘，且 ocr 不触发字幕 remap 标记",
        plan.get("applied") is True and plan.get("proxy_ready") is True
        and not plan.get("subtitles_remapped"),
        str(plan),
    )
    check(
        "编排：ocr 模式跳过 16kHz 音频提取与 Demucs（即使 demucs_enabled=True）",
        not (workdir / "asr_input.wav").exists()
        and not list(workdir.glob("demucs*")),
        str(sorted(p.name for p in workdir.iterdir())),
    )
    check(
        "编排：ASR 未被调用，Translator 被调用 1 次且收到 2 条原文",
        orch._spy_asr.called == 0 and orch._spy_translator.called == 1
        and bool(orch._spy_translator.translate_calls)
        and orch._spy_translator.translate_calls[0].get("count") == 2
        and orch._spy_translator.translate_calls[0].get("video_path") is not None,
        f"asr={orch._spy_asr.called} translator={orch._spy_translator.called} calls={orch._spy_translator.translate_calls[:1]}",
    )
    check(
        "编排：片长/媒体信息回写为剪后 5.0s",
        abs(float((task.media_info or {}).get("duration", 0.0)) - 5.0) < 0.35,
        str((task.media_info or {}).get("duration")),
    )

    # 断点续跑：已有字幕且 TRANSCRIBING 已完成 → 跳过 OCR，不再调用视觉模型。
    before_calls = len(recognize_calls)
    ho.recognize_crops_with_bailian = fake_recognize  # type: ignore[assignment]
    try:
        await orch._stage_transcribing(task_id)
    finally:
        ho.recognize_crops_with_bailian = original_recognize  # type: ignore[assignment]
    check(
        "编排：断点续跑时已有字幕则跳过硬字幕 OCR（不重复识别）",
        len(recognize_calls) == before_calls,
        f"recognize_calls={recognize_calls}",
    )
    await db.close()


# ---- 6. 方案 B：Apple Vision 本地 OCR / 引擎调度 / 未译拦截 ---------------------


def test_vision_pure_helpers() -> None:
    """方案 B 纯函数回归（不依赖 pyobjc）：语言表、时间合并、水印过滤、引擎调度。"""
    from app.workers import vision_ocr as vo

    check(
        "Vision ROI 五档：bottom/lower_mid/top/bottom_wide/full",
        vo.ROI_PRESETS == {
            "bottom": (0.72, 0.98),
            "lower_mid": (0.55, 0.85),
            "top": (0.04, 0.28),
            "bottom_wide": (0.55, 0.98),
            "full": (0.0, 1.0),
        },
        str(vo.ROI_PRESETS),
    )
    check(
        "Vision 语种：ko/ja/en/zh/其他",
        vo.resolve_vision_languages("ko") == ["ko-KR", "en-US"]
        and vo.resolve_vision_languages("ja") == ["ja-JP", "en-US"]
        and vo.resolve_vision_languages("en") == ["en-US"]
        and vo.resolve_vision_languages("zh") == ["zh-Hans", "zh-Hant", "en-US"]
        and vo.resolve_vision_languages("auto")
        == ["ko-KR", "ja-JP", "zh-Hans", "zh-Hant", "en-US"],
        str(vo.resolve_vision_languages("ko")),
    )

    # temporal_merge：相邻相似且间隔<=0.65s 合并（延长 end、取更长文本）；
    # 不相似不合并；极短低置信噪声丢弃；极短高置信保留。
    samples = [
        {"t_start": 0.0, "t_end": 0.5, "text": "HELLO", "confidence": 0.9},
        {"t_start": 0.6, "t_end": 1.0, "text": "HELLO WORLD", "confidence": 0.8},
        {"t_start": 1.4, "t_end": 2.0, "text": "HELLO WORLD", "confidence": 0.85},
        {"t_start": 4.0, "t_end": 5.0, "text": "GOODBYE", "confidence": 0.9},
        {"t_start": 5.6, "t_end": 5.7, "text": "低置信噪音", "confidence": 0.2},
        {"t_start": 6.0, "t_end": 6.1, "text": "好", "confidence": 0.95},
    ]
    merged = vo.temporal_merge(samples, similar_ratio=0.55)
    texts = [m.ko for m in merged]
    check(
        "temporal_merge：相邻相似帧合并为一条并延长 end",
        texts[:2] == ["HELLO WORLD", "GOODBYE"] and not any("低置信噪音" in t for t in texts),
        str([(m.start, m.end, m.ko) for m in merged]),
    )
    check(
        "temporal_merge：合并条目覆盖到 2.0s（末帧终点），不相似条目间隔保留",
        bool(merged) and merged[0].end == 2.0 and merged[1].start == 4.0,
        str([(m.start, m.end) for m in merged]),
    )

    # _filter_watermarks：同一文本出现在绝大多数帧 → 判为水印剔除。
    frames = [
        [{"text": "MY CHANNEL", "confidence": 0.9, "x": 0.85, "y": 0.02, "w": 0.1, "h": 0.03},
         {"text": f"LINE {i}", "confidence": 0.9, "x": 0.3, "y": 0.8, "w": 0.4, "h": 0.05}]
        for i in range(10)
    ]
    kept, watermarks = vo._filter_watermarks(frames, total_frames=10, ratio=0.6)
    check(
        "水印过滤：贯穿全片的台标/水印被剔除、台词保留",
        len(watermarks) >= 1 and all(w["text"] != "MY CHANNEL" for f in kept for w in f)
        and sum(1 for f in kept for w in f) == 10,
        str([w["text"] for w in watermarks]),
    )
    short = [
        [{"text": "ONCE", "confidence": 0.9, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.05}]
        for _ in range(2)
    ] + [[] for _ in range(18)]
    kept2, watermarks2 = vo._filter_watermarks(short, total_frames=20, ratio=0.6)
    check(
        "水印过滤：仅出现 2/20 帧的文本不判为水印",
        watermarks2 == [] and sum(len(f) for f in kept2) == 2,
        str(watermarks2),
    )

    # 引擎调度：KCLIP_HARDSUB_ENGINE=vision 且不可用 → 明确报错，不静默回落。
    saved = os.environ.get("KCLIP_HARDSUB_ENGINE")
    original_avail = ho._vision_available
    try:
        os.environ["KCLIP_HARDSUB_ENGINE"] = "vision"
        ho._vision_available = lambda: False  # type: ignore[assignment]
        check("引擎调度：KCLIP_HARDSUB_ENGINE=vision 时解析为 vision", ho._engine_setting() == "vision", ho._engine_setting())
        os.environ["KCLIP_HARDSUB_ENGINE"] = "bogus"
        check("引擎调度：非法取值回落 auto", ho._engine_setting() == "auto", ho._engine_setting())
    finally:
        ho._vision_available = original_avail  # type: ignore[assignment]
        if saved is None:
            os.environ.pop("KCLIP_HARDSUB_ENGINE", None)
        else:
            os.environ["KCLIP_HARDSUB_ENGINE"] = saved


async def test_vision_real(video: Path) -> None:
    """真实 Apple Vision OCR（仅 darwin 且 pyobjc 可用）；不可用时跳过并说明。"""
    from app.workers import vision_ocr as vo

    if not ho._vision_available():
        print("SKIP  真实 Apple Vision OCR：当前环境未安装 pyobjc-framework-Vision（非 darwin）")
        return
    saved = {k: os.environ.get(k) for k in ("KCLIP_HARDSUB_ENGINE", "KCLIP_HARDSUB_DEBUG", "KCLIP_LLM_VISION_MODEL", "KCLIP_LLM_API_KEY")}
    try:
        for k in ("KCLIP_LLM_VISION_MODEL", "KCLIP_LLM_API_KEY"):
            os.environ.pop(k, None)
        os.environ["KCLIP_HARDSUB_ENGINE"] = "vision"
        os.environ.pop("KCLIP_HARDSUB_DEBUG", None)
        created: list[str] = []
        original_mkdtemp = tempfile.mkdtemp

        def recording_mkdtemp(*args: Any, **kwargs: Any) -> str:
            d = original_mkdtemp(*args, **kwargs)
            created.append(d)
            return d

        tempfile.mkdtemp = recording_mkdtemp  # type: ignore[assignment]
        try:
            progress: list[tuple[float, str]] = []
            items = await ho.extract_hardsub_subtitles(
                FFMPEG, FFPROBE, video, 8.0, "bottom", source_language="en",
                on_progress=lambda p, m: progress.append((p, m)),
            )
        finally:
            tempfile.mkdtemp = original_mkdtemp  # type: ignore[assignment]
        texts = [i.ko for i in items]
        check(
            "Vision 真实识别：8s 合成视频识别出 HELLO WORLD 与 GOODBYE NOW 两条",
            len(items) == 2 and texts == ["HELLO WORLD", "GOODBYE NOW"]
            and all(i.zh == "" for i in items),
            str([(i.id, i.start, i.end, i.ko) for i in items]),
        )
        check(
            "Vision 时间轴：两条各自落在字幕出现的 2s 附近区间、互不重叠且递增",
            len(items) == 2 and items[0].start < 2.5 and items[0].end <= items[1].start
            and items[1].start >= 4.0 and items[1].end <= 8.0,
            str([(i.start, i.end) for i in items]),
        )
        check(
            "Vision 进度：首帧 0% 起、末帧 100% 终，消息含 OCR 完成汇总",
            bool(progress) and abs(progress[0][0]) < 1e-6 and abs(progress[-1][0] - 100.0) < 1e-6
            and "Apple Vision OCR 完成" in progress[-1][1],
            str(progress[-1] if progress else None),
        )
        check(
            "Vision 临时裁图目录在 finally 中彻底清理",
            len(created) >= 1 and all(not Path(d).exists() for d in created),
            f"created={created}",
        )
        # 全画面 ROI 在纯黑上无文字：应抛 HardsubOcrError 并提示 ROI/语音转写。
        empty_video = TMP / "vision_empty.mp4"
        subprocess.run(
            [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x000000:s=320x180:d=2:r=10",
             "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(empty_video)],
            check=True,
        )
        try:
            await ho.extract_hardsub_subtitles(FFMPEG, FFPROBE, empty_video, 2.0, "full", source_language="en")
            check("Vision 空画面：无文字时抛 HardsubOcrError", False, "未抛异常")
        except ho.HardsubOcrError as exc:
            msg = str(exc)
            check(
                "Vision 空画面：抛 HardsubOcrError 并提示切换 ROI 或语音转写",
                "ROI" in msg and "语音转写" in msg,
                msg[:80],
            )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def test_untranslated_gate() -> None:
    """方案 B：存在未译行时禁止静默渲染（auto_pipeline 也停在审校关卡）。"""
    db = Database()
    await db.connect()
    orch = Orchestrator(db=db, downloader=HardsubFakeDownloader(TMP / "gate_video.mp4"), workspace_root=TMP / "workspace-gate")
    orch._capture_loop()
    workdir = TMP / "workspace-gate" / "tasks" / "gate-1"
    workdir.mkdir(parents=True, exist_ok=True)
    await db.create_task(
        task_id="gate-1", source_url="https://example.invalid/v", workdir=str(workdir), cookies_path=None,
        auto_pipeline=True, pause_for_trim=False, source_language="ko", subtitle_source="ocr", hardsub_roi="bottom",
    )
    try:
        await db.update_task(
            "gate-1",
            status=TaskStatus.AWAITING_REVIEW,
            subtitles=[
                {"id": 0, "start": 0.0, "end": 1.0, "ko": "HELLO", "zh": "你好"},
                {"id": 1, "start": 1.0, "end": 2.0, "ko": "WORLD", "zh": ""},
            ],
            translation_warning="警告：1/2 条字幕未获得中文译文，已保留原片原文（ids=[1]）",
            recipe={"output_preset": "portrait_1080p"},
        )
        await db.update_task("gate-1", source_path=str(workdir / "missing.mp4"))
        await orch._advance("gate-1", TaskStatus.AWAITING_REVIEW)
        task = await db.get_task("gate-1")
        assert task is not None
        check(
            "未译拦截：auto_pipeline 遇 translation_warning 停在 AWAITING_REVIEW（不自动渲染）",
            task.status == TaskStatus.AWAITING_REVIEW,
            f"status={task.status.value}",
        )
        try:
            await orch._stage_rendering("gate-1")
            check("未译拦截：_stage_rendering 抛 TaskConflictError", False, "未抛异常")
        except Exception as exc:  # noqa: BLE001
            check(
                "未译拦截：渲染被拒绝并提示补齐译文",
                "未获得中文译文" in str(exc) and "拒绝渲染" in str(exc),
                str(exc)[:90],
            )
        # 人工补齐所有 zh 后应清空警告，允许继续渲染。
        from app.schemas import SubtitleItem
        await orch.update_subtitles("gate-1", [
            SubtitleItem(id=0, start=0.0, end=1.0, ko="HELLO", zh="你好"),
            SubtitleItem(id=1, start=1.0, end=2.0, ko="WORLD", zh="世界"),
        ])
        task = await db.get_task("gate-1")
        assert task is not None
        check(
            "未译拦截：审校补齐译文保存后清空 translation_warning",
            (task.translation_warning or "") == "",
            repr(task.translation_warning),
        )
    finally:
        await db.close()


def main() -> None:
    if not Path(FFMPEG).is_file() or not Path(FFPROBE).is_file():
        print(f"FAIL  找不到 ffmpeg/ffprobe：{FFMPEG} / {FFPROBE}")
        sys.exit(1)
    video = TMP / "hardsub_source.mp4"
    make_hardsub_video(video, seconds=8)
    check("测试视频：FFmpeg 生成带两段变化硬字幕的 8s 视频", video.is_file() and video.stat().st_size > 0, str(video.stat().st_size))
    asyncio.run(test_detect_and_crops(video))
    asyncio.run(test_recognize_mock())
    test_postprocess()
    asyncio.run(test_e2e_and_cleanup(video))
    test_api()
    asyncio.run(test_pipeline(video))
    test_vision_pure_helpers()
    asyncio.run(test_vision_real(video))
    asyncio.run(test_untranslated_gate())
    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
