"""平台字幕模式冒烟：选轨 / 解析 / 对齐 / 剪裁重映射 / 下载器抓轨 / 流水线跳过转写翻译。

离线自检，**不发任何网络请求**（yt_dlp 用假模块替换）：

1. json3 解析：aAppend 带实词时拼接到上一条（不丢字）、纯空白补丁跳过、清洗 ``>>`` 前缀；
2. 重叠封顶：滚动字幕的 ``dDurationMs`` 延伸到后续多条 → 按「下一条 start」封顶；
3. 闪屏碎条：<0.7s 的条目并入邻条（文本同步合并）；
4. VTT/SRT 解析：标签剥离、时间戳解析、NOTE 块跳过；
5. 选轨：原文轨 <lang>-orig + zh-Hans；缺原文轨 / 缺 zh-Hans 给出可执行中文报错；
6. 对齐：原文轨为主轴（完整 normalize），中文轻量整形后按区间重叠归属，
   一条原文命中多条中文时顺序拼接不丢后半句；无重叠时 0.35s 容差内就近归属；
7. 剪裁重映射：平移减 start、裁剪到 [start,end]、丢弃区间外条目、id 重排；
8. 下载器：use_platform_subtitles=True 时先取元数据 → 选轨 → 抓轨校验（429 退避重试、
   空体不重试）→ 再 process_ie_result 下载视频；无字幕轨 Fail-Fast 不触发视频下载；
   重试覆盖旧 source.mp4 时 _locate_new_file 按 mtime 识别且绝不误选字幕文件；
   默认 False 时行为与旧版一致（不抓轨）；
9. 流水线：平台字幕模式跳过 TRANSCRIBING / TRANSLATING（ASR / Translator 桩不被调用），
   仍走完 AWAITING_REVIEW；剪裁后字幕按新时间轴重映射且只重映射一次；
   平台任务不读 translator 单例残留的 last_visual_context["show_brief"]（不串台）；
10. API 契约：use_platform_subtitles 落库/回读，narration 模式同时勾选被 422 拒绝。

用法::

    cd backend && .venv/bin/python smoke_platform_subs.py
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

TMP = Path(tempfile.mkdtemp(prefix="kclip-plat-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "platform.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.db import Database  # noqa: E402
from app.orchestrator import Orchestrator, TaskConflictError  # noqa: E402
from app.schemas import SubtitleItem, TaskStatus, TrimRequest  # noqa: E402
from app.workers import platform_subs as ps  # noqa: E402
from app.workers import downloader as dl  # noqa: E402
from app.workers.downloader import DownloadOutcome, MediaInfo, VideoDownloader  # noqa: E402

FFMPEG = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
FFPROBE = "/opt/homebrew/opt/ffmpeg-full/bin/ffprobe"

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


# ---- 1. json3 解析 --------------------------------------------------------

SAMPLE_JSON3 = json.dumps(
    {
        "events": [
            {"tStartMs": 1000, "dDurationMs": 5000, "segs": [{"utf8": ">> 안녕하세요"}]},
            {"tStartMs": 2500, "dDurationMs": 4000, "segs": [{"utf8": "반갑습니다"}]},
            {"tStartMs": 4000, "dDurationMs": 3000, "segs": [{"utf8": "오늘 날씨가"}]},
            {"tStartMs": 5200, "dDurationMs": 2500, "segs": [{"utf8": "좋습니다"}]},
            {"tStartMs": 7000, "aAppend": 1, "segs": [{"utf8": " (추가)"}]},
            {"tStartMs": 9000, "dDurationMs": 4000, "segs": [{"utf8": ">>  "}]},
            {"tStartMs": 9000, "dDurationMs": 4000, "segs": [{"utf8": "끝"}]},
        ]
    },
    ensure_ascii=False,
)

SAMPLE_ZH_JSON3 = json.dumps(
    {
        "events": [
            {"tStartMs": 1000, "dDurationMs": 5000, "segs": [{"utf8": "你好"}]},
            {"tStartMs": 2500, "dDurationMs": 4000, "segs": [{"utf8": "很高兴见到你"}]},
            {"tStartMs": 4000, "dDurationMs": 3000, "segs": [{"utf8": "今天天气"}]},
            {"tStartMs": 5200, "dDurationMs": 2500, "segs": [{"utf8": "很好"}]},
            {"tStartMs": 9000, "dDurationMs": 4000, "segs": [{"utf8": "结束"}]},
        ]
    },
    ensure_ascii=False,
)

SAMPLE_VTT = """WEBVTT

NOTE this is a comment

00:00:01.000 --> 00:00:03.000
<v Speaker>안녕하세요</v>

00:00:03,500 --> 00:00:05,000
<i>반갑습니다</i>
"""


def test_json3_and_align() -> None:
    cues = ps.parse_json3(SAMPLE_JSON3)
    check("json3：跳过 aAppend 且清洗 >> 前缀", len(cues) == 5 and cues[0].text == "안녕하세요", str([c.text for c in cues]))
    check(
        "json3：aAppend 带实词拼接到上一条不丢字",
        cues[3].text == "좋습니다 (추가)",
        cues[3].text,
    )
    append_json = json.dumps(
        {
            "events": [
                {"tStartMs": 1000, "dDurationMs": 1000, "segs": [{"utf8": "첫 문장"}]},
                {"tStartMs": 1000, "aAppend": 1, "segs": [{"utf8": " 덧붙임"}]},
                {"tStartMs": 2000, "aAppend": 1, "segs": [{"utf8": " >> "}]},
            ]
        },
        ensure_ascii=False,
    )
    appended = ps.parse_json3(append_json)
    check(
        "json3：aAppend 实词追加、纯空白补丁跳过",
        len(appended) == 1 and appended[0].text == "첫 문장 덧붙임",
        str([c.text for c in appended]),
    )
    zh_cues = ps.parse_json3(SAMPLE_ZH_JSON3)
    check("json3：中文轨解析", len(zh_cues) == 5 and zh_cues[1].text == "很高兴见到你", str(len(zh_cues)))

    duration = 20.0
    norm = ps.normalize_cues(cues, language="ko", duration=duration)
    # 5000ms 的滚动条被下一条 2500ms 封顶到 2.5s；其余同理。
    check(
        "重叠封顶：dDurationMs 封顶到下一条 start",
        all(norm[i].end <= norm[i + 1].start + 1e-9 or norm[i].end >= duration
            for i in range(len(norm) - 1))
        and abs(norm[0].end - 2.5) < 1e-6 and abs(norm[1].end - 4.0) < 1e-6,
        str([(c.start, c.end) for c in norm]),
    )
    # 4.0→5.2 时长 1.2s 不是碎条；1.0→2.5=1.5s；2.5→4.0=1.5s；5.2→7.0=1.8s；9.0→13.0
    # 2.5→4.0 中 4.0→5.2 是 1.2s；但 4.0→5.2 本来 1.2s；等等 9.0→13.0 4s。
    check("neighbor 合并后条目数保持", len(norm) == 5, str([(c.start, c.end) for c in norm]))

    items = ps.build_subtitles(cues, zh_cues, source_language="ko", duration=duration)
    check(
        "对齐：原文为主轴，中文按起点配对",
        len(items) == 5
        and items[0].ko == "안녕하세요" and items[0].zh == "你好"
        and items[1].zh == "很高兴见到你"
        and items[4].ko == "끝" and items[4].zh == "结束",
        str([(i.ko, i.zh) for i in items]),
    )
    check(
        "对齐：时间轴非重叠且 end>start",
        all(i.end > i.start for i in items)
        and all(items[i].end <= items[i + 1].start + 1e-9 for i in range(len(items) - 1)),
        str([(i.start, i.end) for i in items]),
    )

    # 一条原文对应两条中文：按区间重叠归到同一条原文，按时间顺序拼接不丢后半句。
    one_src = [ps.Cue(0.0, 4.0, "안녕하세요 반갑습니다")]
    two_zh = [ps.Cue(0.0, 1.8, "你好"), ps.Cue(2.0, 4.0, "很高兴见到你")]
    merged = ps.build_subtitles(one_src, two_zh, source_language="ko", duration=10.0)
    check(
        "对齐：1 条原文对应 2 条中文不丢后半句",
        len(merged) == 1 and merged[0].zh == "你好很高兴见到你",
        str([(i.ko, i.zh) for i in merged]),
    )

    # 两边短条合并边界不同：原文整形成 2 条、中文不做 0.7s 合并保留 4 条；
    # 按区间重叠分配到原文条目后，全部中文都在。
    src_short = [
        ps.Cue(0.0, 0.2, "음"),
        ps.Cue(0.2, 2.0, "안녕하세요"),
        ps.Cue(2.0, 4.0, "반갑습니다"),
    ]
    zh_short = [
        ps.Cue(0.0, 0.15, "嗯"),
        ps.Cue(0.15, 1.9, "你好"),
        ps.Cue(2.0, 2.2, "好"),
        ps.Cue(2.2, 4.0, "再见"),
    ]
    aligned = ps.build_subtitles(src_short, zh_short, source_language="ko", duration=10.0)
    check(
        "对齐：两边短条合并边界不同仍完整对齐",
        len(aligned) == 2
        and aligned[0].zh == "嗯你好"
        and aligned[1].zh == "好再见",
        str([(i.start, i.end, i.ko, i.zh) for i in aligned]),
    )


def test_short_merge_and_vtt() -> None:
    cues = [
        ps.Cue(0.0, 1.5, "첫 번째 문장"),
        ps.Cue(1.5, 1.7, "음"),          # 0.2s 碎条 → 并入下一条
        ps.Cue(1.7, 3.0, "두 번째 문장입니다"),
        ps.Cue(3.0, 3.3, "어"),          # 0.3s 末条 → 并入上一条
    ]
    norm = ps.normalize_cues(cues, language="ko", duration=10.0)
    check(
        "碎条并入：<0.7s 与邻条合并且文本合并",
        len(norm) == 2
        and norm[0].start == 0.0 and norm[0].text == "첫 번째 문장"
        and norm[1].text == "음 두 번째 문장입니다 어",
        str([(c.start, c.end, c.text) for c in norm]),
    )
    vtt_cues = ps.parse_vtt_like(SAMPLE_VTT)
    check(
        "VTT 解析：剥标签、时间戳解析、跳过 NOTE",
        len(vtt_cues) == 2
        and vtt_cues[0].text == "안녕하세요" and abs(vtt_cues[0].start - 1.0) < 1e-6
        and abs(vtt_cues[1].start - 3.5) < 1e-6 and vtt_cues[1].text == "반갑습니다",
        str([(c.start, c.end, c.text) for c in vtt_cues]),
    )
    srt_cues = ps.parse_vtt_like(
        "1\n00:00:01,000 --> 00:00:02,500\n첫 줄\n둘째 줄\n\n2\n00:01:00,000 --> 00:01:02,000\n끝\n"
    )
    check(
        "SRT 解析：逗号毫秒 + 多行文本",
        len(srt_cues) == 2 and srt_cues[0].text == "첫 줄 둘째 줄" and abs(srt_cues[1].start - 60.0) < 1e-6,
        str([(c.start, c.end, c.text) for c in srt_cues]),
    )
    # VTT：&gt;&gt; 实体还原成说话人前缀后清洗；滚屏块首行与上一块尾行相同只留新增行。
    scroll_vtt = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:02.000\n"
        "&gt;&gt; 안녕하세요\n"
        "반갑습니다\n\n"
        "00:00:02.000 --> 00:00:03.000\n"
        "반갑습니다\n"
        "오늘 날씨가\n"
    )
    scroll = ps.parse_vtt_like(scroll_vtt)
    check(
        "VTT：&gt;&gt; 实体还原清洗 + 滚屏双行去重",
        len(scroll) == 2
        and scroll[0].text == "안녕하세요 반갑습니다"
        and scroll[1].text == "오늘 날씨가",
        str([(c.start, c.end, c.text) for c in scroll]),
    )


# ---- 2. 选轨 ----------------------------------------------------------------


def _track_info() -> dict[str, Any]:
    return {
        "title": "demo",
        "automatic_captions": {
            "ko-orig": [
                {"ext": "json3", "url": "https://example.invalid/ko-orig.json3"},
                {"ext": "vtt", "url": "https://example.invalid/ko-orig.vtt"},
            ],
            "ko": [
                {"ext": "json3", "url": "https://example.invalid/ko.json3"},
            ],
            "zh-Hans": [
                {"ext": "vtt", "url": "https://example.invalid/zh.vtt"},
                {"ext": "json3", "url": "https://example.invalid/zh.json3"},
            ],
        },
    }


def test_select_tracks() -> None:
    info = _track_info()
    choice = ps.select_tracks(info, "ko")
    check(
        "选轨：ko → ko-orig(json3 优先) + zh-Hans(json3 优先)",
        choice.source_key == "ko-orig" and choice.source_ext == "json3"
        and choice.source_lower == "ko" and choice.zh_key == "zh-Hans"
        and choice.zh_ext == "json3",
        str((choice.source_key, choice.source_ext, choice.zh_ext)),
    )
    try:
        ps.select_tracks({"automatic_captions": {"zh-Hans": [{"ext": "json3", "url": "u"}]}}, "ko")
        check("选轨：缺原文轨报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选轨：缺原文轨报错含可执行提示", "原文自动字幕轨" in str(exc) and "zh-Hans" in str(exc), str(exc)[:80])

    try:
        ps.select_tracks({"automatic_captions": {"ko-orig": [{"ext": "json3", "url": "u"}]}}, "ko")
        check("选轨：缺 zh-Hans 报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选轨：缺 zh-Hans 报错含取消勾选提示", "zh-Hans" in str(exc) and "use_platform_subtitles" in str(exc), str(exc)[:80])

    # auto：按 info.language 或 *-orig 探测原文轨。
    auto_info = {
        "language": "ja",
        "automatic_captions": {
            "ja-orig": [{"ext": "json3", "url": "u"}],
            "zh-Hans": [{"ext": "json3", "url": "u"}],
        },
    }
    c2 = ps.select_tracks(auto_info, "auto")
    check("选轨：auto 用 info.language 定位原文轨", c2.source_key == "ja-orig" and c2.source_lower == "ja", c2.source_key)

    # ja 原文没有 -orig 时退到 ja 键本身。
    c3 = ps.select_tracks(
        {
            "automatic_captions": {
                "ja": [{"ext": "json3", "url": "u"}],
                "zh-Hans": [{"ext": "json3", "url": "u"}],
            }
        },
        "ja",
    )
    check("选轨：ja 无 -orig 时退到 ja 键", c3.source_key == "ja" and c3.source_lower == "ja", c3.source_key)

    # 人工字幕 subtitles["zh-CN"] 优先于机翻 automatic_captions["zh-Hans"]。
    c4 = ps.select_tracks(
        {
            "automatic_captions": {
                "ko-orig": [{"ext": "json3", "url": "ko-orig.json3"}],
                "zh-Hans": [{"ext": "json3", "url": "zh-auto.json3"}],
            },
            "subtitles": {
                "zh-CN": [{"ext": "json3", "url": "zh-human-cn.json3"}],
            },
        },
        "ko",
    )
    check(
        "选轨：人工 subtitles['zh-CN'] 优先于机翻 automatic_captions['zh-Hans']",
        c4.zh_key == "zh-CN" and c4.zh_entry.get("url") == "zh-human-cn.json3",
        str((c4.zh_key, c4.zh_entry.get("url"))),
    )

    # ko 原文只有地区变体键 ko-KR 时也能命中。
    c5 = ps.select_tracks(
        {
            "automatic_captions": {
                "ko-KR": [{"ext": "json3", "url": "ko-kr.json3"}],
                "zh-Hans": [{"ext": "json3", "url": "zh.json3"}],
            }
        },
        "ko",
    )
    check(
        "选轨：ko 命中 ko-KR 地区变体键",
        c5.source_key == "ko-KR" and c5.source_lower == "ko" and c5.source_ext == "json3",
        str((c5.source_key, c5.source_lower, c5.source_ext)),
    )

    # 不支持格式：直接拒绝而不是静默。
    try:
        ps.select_tracks(
            {
                "automatic_captions": {
                    "ko-orig": [{"ext": "ttml", "url": "u"}],
                    "zh-Hans": [{"ext": "json3", "url": "u"}],
                }
            },
            "ko",
        )
        check("选轨：不支持的格式报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选轨：不支持格式报错", "不受支持" in str(exc), str(exc)[:60])


# ---- 3. 剪裁重映射 ---------------------------------------------------------


def test_remap() -> None:
    items = [
        SubtitleItem(id=0, start=0.0, end=2.0, ko="a", zh="甲"),
        SubtitleItem(id=1, start=2.0, end=4.0, ko="b", zh="乙"),
        SubtitleItem(id=2, start=4.0, end=6.0, ko="c", zh="丙"),
        SubtitleItem(id=3, start=6.0, end=8.0, ko="d", zh="丁"),
    ]
    remapped = ps.remap_subtitles_after_trim(items, 1.0, 5.0)
    check(
        "重映射：平移减 start、裁剪边界、丢弃区间外、id 重排",
        [(i.id, i.start, i.end, i.ko) for i in remapped]
        == [(0, 0.0, 1.0, "a"), (1, 1.0, 3.0, "b"), (2, 3.0, 4.0, "c")],
        str([(i.id, i.start, i.end, i.ko) for i in remapped]),
    )
    # 区间之外的场景：整段从 10s 开始，trim 3~9 → 全部丢弃。
    far = [SubtitleItem(id=0, start=10.0, end=12.0, ko="x", zh="X")]
    check("重映射：区间外条目全部丢弃", ps.remap_subtitles_after_trim(far, 3.0, 9.0) == [], str(ps.remap_subtitles_after_trim(far, 3.0, 9.0)))
    try:
        ps.remap_subtitles_after_trim(items, 5.0, 5.0)
        check("重映射：非法区间报错", False, "未抛异常")
    except ps.PlatformSubtitleError:
        check("重映射：非法区间报错", True)


# ---- 4. 下载器抓轨（假 yt_dlp） -----------------------------------------------


def test_downloader_tracks() -> None:
    captured: dict[str, Any] = {}

    class FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def close(self) -> None:
            return None

    class FakeYoutubeDL:
        def __init__(self, params: dict[str, Any]) -> None:
            captured["params"] = dict(params)

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            captured.setdefault("extract_calls", []).append(download)
            workdir = Path(captured["params"]["outtmpl"]).parent
            captured["workdir"] = workdir
            payload = {
                "title": "demo",
                "duration": 12,
                "automatic_captions": {
                    "ko-orig": [{"ext": "json3", "url": "https://example.invalid/ko-orig.json3"}],
                    "zh-Hans": [{"ext": "vtt", "url": "https://example.invalid/zh.vtt"}],
                },
            }
            captured["payload"] = payload
            return payload

        def process_ie_result(
            self, info: dict[str, Any], download: bool = False
        ) -> dict[str, Any]:
            captured.setdefault("process_calls", []).append(download)
            workdir = Path(captured["params"]["outtmpl"]).parent
            (workdir / "source.mp4").write_bytes(b"fake-mp4")
            return info

        def urlopen(self, request: Any) -> FakeResponse:
            target = str(request)
            if "ko-orig" in target:
                return FakeResponse(SAMPLE_JSON3.encode("utf-8"))
            return FakeResponse(SAMPLE_VTT.encode("utf-8"))

    import types

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]
    original = sys.modules.get("yt_dlp")
    sys.modules["yt_dlp"] = module
    try:
        downloader = VideoDownloader()
        workdir = TMP / "dl-track-test"
        workdir.mkdir(parents=True, exist_ok=True)
        title, metadata, platform = downloader._blocking_download_with_platform(
            "https://example.invalid/video", workdir, None, None, "ko"
        )
        check(
            "下载器：先 extract_info(download=False) 再 process_ie_result(download=True)",
            captured.get("extract_calls") == [False]
            and captured.get("process_calls") == [True],
            f"extract={captured.get('extract_calls')} process={captured.get('process_calls')}",
        )
        check("下载器：可定位到原文轨与中文轨", platform["source_key"] == "ko-orig" and platform["source_ext"] == "json3" and platform["zh_ext"] == "vtt", str(platform))
        check("下载器：两条轨都落到 workdir", platform["source_file"].is_file() and platform["zh_file"].is_file(), str(platform))
        check("下载器：标题与元数据仍正常", title == "demo" and isinstance(metadata, dict), f"{title} / {metadata}")

        # 轨道文件经解析器再读一遍：原文轨是 json3、中文轨是 vtt。
        parsed_src = ps.parse_track_file(platform["source_file"])
        parsed_zh = ps.parse_track_file(platform["zh_file"])
        check("下载器：落盘轨道可被解析器读回", len(parsed_src) == 5 and len(parsed_zh) == 2, f"{len(parsed_src)}/{len(parsed_zh)}")

        # 默认模式不抓轨：_blocking_download 仍返回二元组，不碰 automatic_captions。
        title2, meta2 = downloader._blocking_download(
            "https://example.invalid/video", workdir, None, None
        )
        check("下载器：默认模式不抓轨（旧行为）", title2 == "demo" and isinstance(meta2, dict), str(title2))

        # 重试覆盖旧 source.mp4：mtime 变化识别为本轮产物，且绝不误选 .json3。
        locate_dir = TMP / "dl-locate-test"
        locate_dir.mkdir(parents=True, exist_ok=True)
        old_src = locate_dir / "source.mp4"
        old_src.write_bytes(b"old-video")
        old_sub = locate_dir / "platform_source.json3"
        old_sub.write_text('{"events":[]}', encoding="utf-8")
        (locate_dir / "source.ko.json3").write_text("{}", encoding="utf-8")
        before_snapshot = {
            p.name: p.stat().st_mtime_ns for p in locate_dir.iterdir() if p.is_file()
        }
        time_sleep = dl.time.sleep
        dl.time.sleep = lambda _seconds: None
        try:
            old_src.write_bytes(b"new-video-overwritten")
            old_sub.write_text('{"events":[]} ', encoding="utf-8")
            chosen = VideoDownloader._locate_new_file(locate_dir, before_snapshot)
            check(
                "定位：重试覆盖旧 source.mp4 时返回 source.mp4 而非 .json3",
                chosen == old_src,
                str(chosen),
            )
            # 只有字幕文件变化、视频文件没动：不应把字幕当视频返回。
            before_sub_only = {
                p.name: p.stat().st_mtime_ns for p in locate_dir.iterdir() if p.is_file()
            }
            old_sub.write_text('{"events":[1]}', encoding="utf-8")
            check(
                "定位：仅字幕文件更新时返回 None（不误选字幕）",
                VideoDownloader._locate_new_file(locate_dir, before_sub_only) is None,
            )

            # Fail-Fast：缺原文轨/缺中文轨时不进入视频下载（process_ie_result 不被调用）。
            for label, captions in (
                ("无任何字幕轨", {}),
                ("仅有中文轨缺原文轨", {"zh-Hans": [{"ext": "json3", "url": "zh.json3"}]}),
                (
                    "仅有原文轨缺中文轨",
                    {"ko-orig": [{"ext": "json3", "url": "ko.json3"}]},
                ),
            ):
                fail_state: dict[str, list] = {"process": [], "extract": []}

                class NoTrackYDL:
                    def __init__(self, params: dict[str, Any]) -> None:
                        self.params = params

                    def __enter__(self) -> "NoTrackYDL":
                        return self

                    def __exit__(self, *exc: Any) -> None:
                        return None

                    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
                        fail_state["extract"].append(download)
                        return {"title": "no-track", "automatic_captions": captions}

                    def process_ie_result(
                        self, info: dict[str, Any], download: bool = False
                    ) -> dict[str, Any]:
                        fail_state["process"].append(download)
                        return info

                    def urlopen(self, request: Any) -> FakeResponse:
                        raise AssertionError("无字幕轨时不应请求字幕轨 URL")

                module.YoutubeDL = NoTrackYDL  # type: ignore[attr-defined]
                try:
                    downloader._blocking_download_with_platform(
                        "https://example.invalid/video",
                        TMP / f"dl-fail-fast-{abs(hash(label))}",
                        None,
                        None,
                        "ko",
                    )
                    check(f"Fail-Fast（{label}）：抛出 PlatformSubtitleError", False, "未抛异常")
                except ps.PlatformSubtitleError as exc:
                    check(
                        f"Fail-Fast（{label}）：不触发视频下载",
                        fail_state["extract"] == [False] and fail_state["process"] == [],
                        f"{exc} / extract={fail_state['extract']} process={fail_state['process']}",
                    )
            module.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]

            # 429 退避重试最多 2 次：前两次 429，第三次成功。
            rl_state = {"n": 0}

            class RateLimited(Exception):
                code = 429

            class FlakyYDL:
                def urlopen(self, request: Any) -> FakeResponse:
                    rl_state["n"] += 1
                    if rl_state["n"] <= 2:
                        raise RateLimited("HTTP Error 429: Too Many Requests")
                    return FakeResponse(SAMPLE_JSON3.encode("utf-8"))

            rl_target = TMP / "flaky-track.json3"
            if rl_target.exists():
                rl_target.unlink()
            VideoDownloader._write_track(
                FlakyYDL(), {"url": "https://example.invalid/ko.json3"}, rl_target, {}
            )
            check(
                "重试：429 退避重试最多 2 次后成功",
                rl_state["n"] == 3 and rl_target.is_file(),
                f"calls={rl_state['n']}",
            )

            # 429 持续失败：总调用次数不超过 1+2 次，抛 PlatformSubtitleError。
            rl_state2 = {"n": 0}

            class Always429YDL:
                def urlopen(self, request: Any) -> FakeResponse:
                    rl_state2["n"] += 1
                    raise RateLimited("HTTP Error 429: Too Many Requests")

            try:
                VideoDownloader._write_track(
                    Always429YDL(),
                    {"url": "https://example.invalid/ko.json3"},
                    TMP / "always-429.json3",
                    {},
                )
                check("重试：持续 429 最终抛 PlatformSubtitleError", False, "未抛异常")
            except ps.PlatformSubtitleError:
                check(
                    "重试：持续 429 最多重试 2 次后抛错",
                    rl_state2["n"] == 3,
                    f"calls={rl_state2['n']}",
                )

            # 空响应体：直接抛 PlatformSubtitleError，不重试、不写出空文件。
            empty_state = {"n": 0}

            class EmptyYDL:
                def urlopen(self, request: Any) -> FakeResponse:
                    empty_state["n"] += 1
                    return FakeResponse(b"   \n")

            empty_target = TMP / "empty-track.json3"
            if empty_target.exists():
                empty_target.unlink()
            try:
                VideoDownloader._write_track(
                    EmptyYDL(), {"url": "https://example.invalid/zh.json3"}, empty_target, {}
                )
                check("空体：抛 PlatformSubtitleError", False, "未抛异常")
            except ps.PlatformSubtitleError:
                check(
                    "空体：直接抛 PlatformSubtitleError 不重试且不落空文件",
                    empty_state["n"] == 1 and not empty_target.exists(),
                    f"calls={empty_state['n']}",
                )

            # 内联 data 为空串同样直接失败。
            try:
                VideoDownloader._write_track(
                    FakeYoutubeDL({"outtmpl": str(workdir / "source.%(ext)s")}),
                    {"data": "  "},
                    TMP / "inline-empty.json3",
                    {},
                )
                check("内联空体：抛 PlatformSubtitleError", False, "未抛异常")
            except ps.PlatformSubtitleError:
                check("内联空体：抛 PlatformSubtitleError 且不落盘", not (TMP / "inline-empty.json3").exists())
        finally:
            dl.time.sleep = time_sleep
    finally:
        if original is None:
            sys.modules.pop("yt_dlp", None)
        else:
            sys.modules["yt_dlp"] = original


# ---- 5. 流水线端到端（真实 ffmpeg 取音/代理，桩下载器返回平台轨） ---------------


def make_source_video(path: Path, seconds: int = 8) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
            "-t", str(seconds), "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        check=True,
    )


class PlatformFakeDownloader(VideoDownloader):
    """用本地生成的源片冒充 yt-dlp 下载结果，并附带平台原文轨 + zh-Hans 轨。"""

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
        if not use_platform_subtitles:
            return DownloadOutcome(source_path=target, title="平台字幕测试", metadata={"title": "平台字幕测试", "duration": 8.0})
        src_file = workdir / "platform_source.json3"
        zh_file = workdir / "platform_zh.json3"
        src_file.write_text(SAMPLE_JSON3, encoding="utf-8")
        zh_file.write_text(SAMPLE_ZH_JSON3, encoding="utf-8")
        return DownloadOutcome(
            source_path=target,
            title="平台字幕测试",
            metadata={"title": "平台字幕测试", "duration": 8.0},
            platform_source_file=src_file,
            platform_source_ext="json3",
            platform_source_lang="ko",
            platform_source_key="ko-orig",
            platform_zh_file=zh_file,
            platform_zh_ext="json3",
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
        self.publish_calls: list[dict[str, Any]] = []

    async def translate(self, *args, **kwargs):
        self.called += 1
        return []

    async def generate_publish_meta(self, *args, **kwargs):
        self.publish_calls.append(dict(kwargs))
        raise RuntimeError("stub: 发布文案关闭")


class PlatformOrchestrator(Orchestrator):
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


async def test_pipeline() -> None:
    source = TMP / "src.mp4"
    # 12 秒：覆盖样本 json3 的最后一条字幕（9.0s 起），避免被「超出视频时长」过滤。
    make_source_video(source, seconds=12)
    db = Database()
    await db.connect()
    orch = PlatformOrchestrator(
        db=db, downloader=PlatformFakeDownloader(source), workspace_root=TMP / "workspace"
    )
    orch._capture_loop()

    task_id = "plat-e2e"
    await db.create_task(
        task_id=task_id,
        source_url="https://example.invalid/video",
        workdir=str(TMP / "workspace" / "tasks" / task_id),
        cookies_path=None,
        auto_pipeline=False,
        demucs_enabled=False,
        pause_for_trim=False,
        source_language="ko",
        use_platform_subtitles=True,
    )
    await db.update_task(task_id, status=TaskStatus.QUEUED)

    # 串台场景：翻译阶段开始前，translator 单例里残留着上一个任务的剧情简报。
    orch._spy_translator.last_visual_context = {"show_brief": "上一个任务的剧情简报"}

    # 下载 → 音频处理 → 转写(跳过) → 翻译(跳过) → AWAITING_REVIEW
    await orch.run_pipeline(task_id)
    task = await db.get_task(task_id)
    assert task is not None
    check("流水线：停在 AWAITING_REVIEW（人工校对关卡）", task.status == TaskStatus.AWAITING_REVIEW, task.status.value)
    check(
        "流水线：下载器收到 use_platform_subtitles=True 与 source_language",
        orch.downloader.download_calls
        and orch.downloader.download_calls[0]["use_platform_subtitles"] is True
        and orch.downloader.download_calls[0]["source_language"] == "ko",
        str(orch.downloader.download_calls),
    )
    check(
        "流水线：平台字幕已落库（原文+中文配对）",
        len(task.subtitles) == 5
        and task.subtitles[0].ko == "안녕하세요" and task.subtitles[0].zh == "你好"
        and task.subtitles[4].ko == "끝" and task.subtitles[4].zh == "结束",
        str([(i.ko, i.zh) for i in task.subtitles]),
    )
    check(
        "流水线：ASR 与 Translator 均未被调用（转写/翻译已跳过）",
        orch._spy_asr.called == 0 and orch._spy_translator.called == 0,
        f"asr={orch._spy_asr.called} translator={orch._spy_translator.called}",
    )
    check(
        "流水线：平台字幕任务不读取 translator 残留的 show_brief（不串台）",
        orch._spy_translator.publish_calls
        and orch._spy_translator.publish_calls[-1].get("show_brief") == ""
        and not (Path(task.workdir) / "show_brief.txt").exists(),
        f"calls={orch._spy_translator.publish_calls} brief_exists={(Path(task.workdir) / 'show_brief.txt').exists()}",
    )
    check(
        "流水线：未提取 16kHz 音频（平台模式不跑 ASR）",
        not (Path(task.workdir) / "asr_input.wav").exists(),
        str(Path(task.workdir).glob("*")),
    )

    # 二次重试断点（已完成阶段不重跑）：这里直接人工剪裁并走一遍 confirm_trim。
    # 先把状态切回 AWAITING_TRIM 不现实——直接写剪裁计划再重跑音频处理阶段。
    workdir = Path(task.workdir)
    (workdir / "trim_plan.json").write_text(
        json.dumps({"start": 1.0, "end": 5.0, "applied": False}), encoding="utf-8"
    )
    await orch._stage_audio_processing(task_id)
    task2 = await db.get_task(task_id)
    assert task2 is not None
    remapped = [(i.id, i.start, i.end, i.ko) for i in task2.subtitles]
    # 剪裁 1.0~5.0：原 (1.0,2.5)→(0.0,1.5)；(2.5,4.0)→(1.5,3.0)；
    # (4.0,5.2) 被裁到 (3.0,4.0)；(5.2,6.2) 起点越过 end 丢弃；(9.0,12.0) 丢弃。
    check(
        "剪裁后：平台字幕平移减 start 并裁剪到区间内",
        remapped
        == [
            (0, 0.0, 1.5, "안녕하세요"),
            (1, 1.5, 3.0, "반갑습니다"),
            (2, 3.0, 4.0, "오늘 날씨가"),
        ],
        str(remapped),
    )
    check(
        "剪裁后：片长/媒体信息回写为 4.0s",
        abs(float((task2.media_info or {}).get("duration", 0.0)) - 4.0) < 0.3,
        str((task2.media_info or {}).get("duration")),
    )

    # 再跑一次音频处理（模拟失败重试）：不得二次重映射。
    before = [(i.id, i.start, i.end) for i in task2.subtitles]
    await orch._stage_audio_processing(task_id)
    task3 = await db.get_task(task_id)
    assert task3 is not None
    after = [(i.id, i.start, i.end) for i in task3.subtitles]
    check("剪裁重映射幂等：再次进入阶段不重复平移", before == after, f"{before} vs {after}")

    # 再走一次转写/翻译阶段：仍应整体跳过，不调用 ASR/Translator。
    await orch._stage_transcribing(task_id)
    await orch._stage_translating(task_id)
    check(
        "重试后转写/翻译仍跳过（Spy 未被调用）",
        orch._spy_asr.called == 0 and orch._spy_translator.called == 0,
        f"asr={orch._spy_asr.called} translator={orch._spy_translator.called}",
    )
    await db.close()


# ---- 6. API 契约（TestClient） ------------------------------------------------


def test_api() -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        # 先关闭流水线自动执行：把 _orchestrator.spawn_pipeline 换成记录器。
        from app import main as main_mod

        original_spawn = main_mod._orchestrator.spawn_pipeline
        main_mod._orchestrator.spawn_pipeline = lambda task_id: None  # type: ignore[method-assign]
        try:
            r = client.post(
                "/api/tasks",
                json={
                    "source_url": "https://example.invalid/video",
                    "use_platform_subtitles": True,
                },
            )
            body = r.json() if r.status_code == 201 else {}
            check(
                "API：POST /api/tasks 接受 use_platform_subtitles 并存库",
                r.status_code == 201 and body.get("use_platform_subtitles") is True,
                f"{r.status_code} {body.get('use_platform_subtitles')}",
            )
            if body.get("id"):
                r2 = client.get(f"/api/tasks/{body['id']}")
                check(
                    "API：GET 回读 use_platform_subtitles=True",
                    r2.status_code == 200 and r2.json().get("use_platform_subtitles") is True,
                    str(r2.json().get("use_platform_subtitles")),
                )

            # 默认值：不传时为 False。
            r3 = client.post(
                "/api/tasks",
                json={"source_url": "https://example.invalid/video2"},
            )
            check(
                "API：默认 use_platform_subtitles=False（旧行为）",
                r3.status_code == 201 and r3.json().get("use_platform_subtitles") is False,
                f"{r3.status_code} {r3.json().get('use_platform_subtitles')}",
            )

            # 与 narration 互斥 → 422。
            r4 = client.post(
                "/api/tasks",
                json={
                    "source_url": "https://example.invalid/video3",
                    "creation_mode": "narration",
                    "use_platform_subtitles": True,
                },
            )
            detail = r4.text
            check(
                "API：平台字幕与 AI 解说混剪互斥（422）",
                r4.status_code == 422 and "平台字幕" in detail,
                f"{r4.status_code} {detail[:120]}",
            )

            # 平台字幕 + subtitle 组合放行。
            r5 = client.post(
                "/api/tasks",
                json={
                    "source_url": "https://example.invalid/video4",
                    "creation_mode": "subtitle",
                    "use_platform_subtitles": True,
                },
            )
            check(
                "API：平台字幕 + 字幕精翻放行（201）",
                r5.status_code == 201 and r5.json().get("use_platform_subtitles") is True,
                str(r5.status_code),
            )
        finally:
            main_mod._orchestrator.spawn_pipeline = original_spawn  # type: ignore[method-assign]


def main() -> None:
    test_json3_and_align()
    test_short_merge_and_vtt()
    test_select_tracks()
    test_remap()
    test_downloader_tracks()
    test_api()
    asyncio.run(test_pipeline())

    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
