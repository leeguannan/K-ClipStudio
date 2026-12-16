"""平台原文轨模式（v3.8）冒烟：选原文轨 / 解析 / 仅存原文 / 剪裁重映射 /
下载器只抓原文轨 / 流水线跳过转写并进大模型精翻 / API 契约。

离线自检，**不发任何网络请求**（yt_dlp 用假模块替换）：

1. json3 解析：aAppend 带实词时拼接到上一条（不丢字）、纯空白补丁跳过、清洗 ``>>`` 前缀；
2. 重叠封顶：滚动字幕的 ``dDurationMs`` 延伸到后续多条 → 按「下一条 start」封顶；
3. 闪屏碎条：<0.7s 的条目并入邻条（文本同步合并）；
4. VTT/SRT 解析：标签剥离、时间戳解析、NOTE 块跳过、字面量 ``&lt;音乐&gt;`` 保留；
5. 选原文轨 ``select_source_track``：只找原文轨（人工 ``subtitles`` 优先于
   ``automatic_captions``），不要求 ``zh-Hans``；缺原文轨给出可执行中文报错；
6. ``build_source_subtitles``：原文写 ``ko``、``zh`` 留空，供下游大模型精翻；
   旧 ``select_tracks`` / ``build_subtitles`` 仍保留（向后兼容）；
7. 剪裁重映射：平移减 start、裁剪到 [start,end]、丢弃区间外条目、id 重排；
8. 下载器：use_platform_subtitles=True 时先取元数据 → 选原文轨 → 只抓 1 条原文轨并校验
   （429 退避重试、空体不重试）→ 再 process_ie_result 下载视频；不再请求 zh-Hans 轨；
   无原文轨 Fail-Fast 不触发视频下载；默认 False 时行为与旧版一致（不抓轨）；
9. 流水线：平台原文轨模式跳过 AUDIO_PROCESSING 的音频提取与 TRANSCRIBING（ASR 桩不被调用），
   但正常调用 translator.translate 完成百炼精翻并落库中文；KCLIP_PLATFORM_SUBS_VISION=0
   时精翻阶段不传视频路径（纯文本翻译）；剪裁后字幕按新时间轴重映射且只重映射一次；
   断点续跑时发布文案从本任务 workdir 的 show_brief.txt 读取，不读 translator 单例残留
   （不串台）；
10. API 契约：use_platform_subtitles 落库/回读，narration 模式同时勾选放行（201）。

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

    # v3.8：只存原文、zh 留空，供下游百炼大模型精翻。
    builds = ps.build_source_subtitles(cues, source_language="ko", duration=duration)
    check(
        "存原文轨：build_source_subtitles 写 ko、zh 留空",
        len(builds) == len(cues)
        and builds[0].ko == "안녕하세요" and builds[0].zh == ""
        and builds[0].id == 0 and builds[-1].ko == "끝" and builds[-1].zh == ""
        and all(i.end > i.start for i in builds),
        str([(i.id, i.start, i.end, i.ko, i.zh) for i in builds]),
    )
    builds2 = ps.build_source_subtitles(
        [ps.Cue(0.0, 4.0, "<音乐> 시작")], source_language="ko", duration=10.0
    )
    check(
        "存原文轨：文本不丢字（字面量 <音乐> 保留）",
        builds2 and builds2[0].zh == "" and builds2[0].ko == "<音乐> 시작",
        str(builds2),
    )
    # 空原文轨直接可执行报错。
    try:
        ps.build_source_subtitles([], source_language="ko", duration=10.0)
        check("存原文轨：空轨报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("存原文轨：空轨报错含可执行提示", "原文轨解析结果为空" in str(exc), str(exc)[:60])

    # 旧对齐函数保留（向后兼容验证，非主链路）。
    items = ps.build_subtitles(cues, zh_cues, source_language="ko", duration=duration)
    check(
        "旧对齐保留（兼容）：原文为主轴，中文按起点配对",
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
    """v3.8：select_source_track 只选原文轨，不要求 zh-Hans 存在。

    旧 select_tracks（原文+中文对齐）保留作向后兼容，单独在本函数末尾验证。
    """
    info = _track_info()
    choice = ps.select_source_track(info, "ko")
    check(
        "选原文轨：ko → ko-orig(json3 优先)，不要求 zh-Hans",
        choice.source_key == "ko-orig" and choice.source_ext == "json3"
        and choice.source_lower == "ko" and choice.is_manual is False,
        str((choice.source_key, choice.source_ext, choice.source_lower, choice.is_manual)),
    )

    # 只有原文轨、完全没有 zh-Hans：必须成功（v3.8 核心契约变化）。
    only_src = {
        "automatic_captions": {
            "ko-orig": [{"ext": "json3", "url": "https://example.invalid/ko-orig.json3"}],
        }
    }
    c_only = ps.select_source_track(only_src, "ko")
    check(
        "选原文轨：无 zh-Hans 轨也成功（只抓原文）",
        c_only.source_key == "ko-orig" and c_only.source_lower == "ko",
        str((c_only.source_key, c_only.source_lower)),
    )

    # 人工原文字幕 subtitles 优先于 automatic_captions 原文轨。
    human_info = {
        "automatic_captions": {
            "ko-orig": [{"ext": "json3", "url": "ko-auto.json3"}],
            "zh-Hans": [{"ext": "vtt", "url": "zh.vtt"}],
        },
        "subtitles": {
            "ko": [{"ext": "vtt", "url": "ko-human.vtt"}],
            "zh-CN": [{"ext": "json3", "url": "zh-human-cn.json3"}],
        },
    }
    c_human = ps.select_source_track(human_info, "ko")
    check(
        "选原文轨：人工 subtitles['ko'] 优先于自动 automatic_captions['ko-orig']",
        c_human.source_key == "ko" and c_human.source_ext == "vtt"
        and c_human.source_entry.get("url") == "ko-human.vtt" and c_human.is_manual is True,
        str((c_human.source_key, c_human.source_ext, c_human.is_manual)),
    )

    # 人工字幕只有中文（没有原文语言键）时不误用；退回自动原文轨。
    human_zh_only = {
        "automatic_captions": {
            "ko-orig": [{"ext": "json3", "url": "ko-auto.json3"}],
        },
        "subtitles": {
            "zh-CN": [{"ext": "json3", "url": "zh-human-cn.json3"}],
        },
    }
    c_fb = ps.select_source_track(human_zh_only, "ko")
    check(
        "选原文轨：人工 subtitles 只有中文时退回自动原文轨",
        c_fb.source_key == "ko-orig" and c_fb.is_manual is False
        and c_fb.source_entry.get("url") == "ko-auto.json3",
        str((c_fb.source_key, c_fb.is_manual, c_fb.source_entry.get("url"))),
    )

    # 完全缺原文轨（只有中文轨 / 什么都没有）：可执行中文报错，且不静默退回中文轨。
    for label, captions in (
        ("只有 zh-Hans 中文轨", {"zh-Hans": [{"ext": "json3", "url": "zh.json3"}]}),
        ("空字幕", {}),
    ):
        try:
            ps.select_source_track({"automatic_captions": captions}, "ko")
            check(f"选原文轨：{label} 报错", False, "未抛异常")
        except ps.PlatformSubtitleError as exc:
            check(
                f"选原文轨：{label} 报错含可执行提示",
                "未找到原文轨" in str(exc) and "语音转写" in str(exc),
                str(exc)[:90],
            )

    # 顶层信息为空 → 明确报错。
    try:
        ps.select_source_track({}, "ko")
        check("选原文轨：空 info 报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选原文轨：空 info 报错含 yt-dlp 提示", "yt-dlp 未返回视频信息" in str(exc), str(exc)[:60])

    # auto：按 info.language 或 *-orig 探测原文轨。
    auto_info = {
        "language": "ja",
        "automatic_captions": {
            "ja-orig": [{"ext": "json3", "url": "u"}],
            "zh-Hans": [{"ext": "json3", "url": "u"}],
        },
    }
    c2 = ps.select_source_track(auto_info, "auto")
    check("选原文轨：auto 用 info.language 定位原文轨", c2.source_key == "ja-orig" and c2.source_lower == "ja", c2.source_key)

    # ja 原文没有 -orig 时退到 ja 键本身。
    c3 = ps.select_source_track(
        {
            "automatic_captions": {
                "ja": [{"ext": "json3", "url": "u"}],
                "zh-Hans": [{"ext": "json3", "url": "u"}],
            }
        },
        "ja",
    )
    check("选原文轨：ja 无 -orig 时退到 ja 键", c3.source_key == "ja" and c3.source_lower == "ja", c3.source_key)

    # ko 原文只有地区变体键 ko-KR 时也能命中。
    c5 = ps.select_source_track(
        {
            "automatic_captions": {
                "ko-KR": [{"ext": "json3", "url": "ko-kr.json3"}],
                "zh-Hans": [{"ext": "json3", "url": "zh.json3"}],
            }
        },
        "ko",
    )
    check(
        "选原文轨：ko 命中 ko-KR 地区变体键",
        c5.source_key == "ko-KR" and c5.source_lower == "ko" and c5.source_ext == "json3",
        str((c5.source_key, c5.source_lower, c5.source_ext)),
    )

    # 不支持格式：直接拒绝而不是静默。
    try:
        ps.select_source_track(
            {
                "automatic_captions": {
                    "ko-orig": [{"ext": "ttml", "url": "u"}],
                }
            },
            "ko",
        )
        check("选原文轨：不支持的格式报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选原文轨：不支持格式报错", "不受支持" in str(exc) and "json3" in str(exc), str(exc)[:80])

    # 旧 select_tracks（原文+中文配对）保留作向后兼容，仍按旧规则校验。
    legacy = ps.select_tracks(info, "ko")
    check(
        "旧选轨（兼容）：ko → ko-orig + zh-Hans",
        legacy.source_key == "ko-orig" and legacy.zh_key == "zh-Hans" and legacy.zh_ext == "json3",
        str((legacy.source_key, legacy.zh_key)),
    )
    try:
        ps.select_tracks({"automatic_captions": {"ko-orig": [{"ext": "json3", "url": "u"}]}}, "ko")
        check("旧选轨（兼容）：缺 zh-Hans 仍报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("旧选轨（兼容）：缺 zh-Hans 仍报错含可执行提示", "zh-Hans" in str(exc), str(exc)[:60])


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
            captured.setdefault("urlopen_targets", []).append(target)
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
        check("下载器：只定位原文轨", platform["source_key"] == "ko-orig" and platform["source_ext"] == "json3", str(platform))
        check(
            "下载器：platform 字典不含中文轨字段（不再抓 zh-Hans）",
            "zh_file" not in platform and "zh_ext" not in platform,
            str(sorted(platform.keys())),
        )
        check("下载器：原文轨落到 workdir", platform["source_file"].is_file() and platform["source_file"].name == "platform_source.json3", str(platform["source_file"]))
        check(
            "下载器：只请求 1 次原文轨 URL、不请求 zh.vtt",
            captured.get("urlopen_targets") == ["https://example.invalid/ko-orig.json3"],
            str(captured.get("urlopen_targets")),
        )
        check("下载器：标题与元数据仍正常", title == "demo" and isinstance(metadata, dict), f"{title} / {metadata}")

        # 轨道文件经解析器再读一遍：原文轨是 json3（5 条）。
        parsed_src = ps.parse_track_file(platform["source_file"])
        check("下载器：落盘原文轨可被解析器读回", len(parsed_src) == 5, str(len(parsed_src)))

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
    """用本地生成的源片冒充 yt-dlp 下载结果；v3.8 只附带平台原文轨（无 zh-Hans）。"""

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
            return DownloadOutcome(source_path=target, title="平台原文测试", metadata={"title": "平台原文测试", "duration": 12.0})
        src_file = workdir / "platform_source.json3"
        src_file.write_text(SAMPLE_JSON3, encoding="utf-8")
        # 刻意不写任何中文轨：v3.8 只抓原文轨，中文由大模型精翻。
        return DownloadOutcome(
            source_path=target,
            title="平台原文测试",
            metadata={"title": "平台原文测试", "duration": 12.0},
            platform_source_file=src_file,
            platform_source_ext="json3",
            platform_source_lang="ko",
            platform_source_key="ko-orig",
        )


class SpyASR:
    def __init__(self) -> None:
        self.called = 0

    async def transcribe_audio(self, *args, **kwargs):
        self.called += 1
        return []


class SpyTranslator:
    """记录 translate 调用并按原文条数返回带中文译文的字幕（离线桩）。

    translate 会像真实 translator 一样刷新 ``last_visual_context``（本次任务的
    剧情简报），用于验证正常翻译路径的发布文案读的是「本次」而非「上一个任务」。
    """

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

    # 下载 → 音频处理（仅剪裁/代理，不提音频）→ 转写(跳过) → 翻译(大模型精翻) → AWAITING_REVIEW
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
        "流水线：平台原文轨落库后再被大模型精翻（原文保留、中文已补齐）",
        len(task.subtitles) == 5
        and task.subtitles[0].ko == "안녕하세요"
        and task.subtitles[0].zh == "译文1：안녕하세요"
        and task.subtitles[4].ko == "끝"
        and task.subtitles[4].zh == "译文5：끝",
        str([(i.ko, i.zh) for i in task.subtitles]),
    )
    check(
        "流水线：ASR 未被调用（转写跳过），Translator 被调用 1 次（进入大模型精翻）",
        orch._spy_asr.called == 0 and orch._spy_translator.called == 1,
        f"asr={orch._spy_asr.called} translator={orch._spy_translator.called}",
    )
    tc = orch._spy_translator.translate_calls[0] if orch._spy_translator.translate_calls else {}
    check(
        "流水线：精翻收到原文轨全部条数，且默认传 video_path（看图识别开启）",
        tc.get("count") == 5 and tc.get("video_path") is not None
        and tc.get("source_language") == "ko",
        f"count={tc.get('count')} video_path={tc.get('video_path')}",
    )
    check(
        "流水线：发布文案用本次翻译刷新的 show_brief（不吃预置的上一个任务残留）",
        orch._spy_translator.publish_calls
        and orch._spy_translator.publish_calls[-1].get("show_brief") == "本任务简报-5条",
        f"calls={orch._spy_translator.publish_calls}",
    )
    check(
        "流水线：本次 show_brief 已落盘到本任务 workdir/show_brief.txt",
        (Path(task.workdir) / "show_brief.txt").is_file()
        and (Path(task.workdir) / "show_brief.txt").read_text(encoding="utf-8").strip() == "本任务简报-5条",
        f"brief_exists={(Path(task.workdir) / 'show_brief.txt').exists()}",
    )
    check(
        "流水线：未提取 16kHz 音频（平台原文模式不跑 ASR）",
        not (Path(task.workdir) / "asr_input.wav").exists(),
        str(Path(task.workdir).glob("*")),
    )

    # KCLIP_PLATFORM_SUBS_VISION=0：精翻阶段不传视频路径（纯文本翻译、不抽帧）。
    # 复用同一 db/orchestrator（同一 sqlite 连接），新建第二个任务；env 为进程级，跑完恢复。
    task_id0 = "plat-novision"
    await db.create_task(
        task_id=task_id0,
        source_url="https://example.invalid/video",
        workdir=str(TMP / "workspace" / "tasks" / task_id0),
        cookies_path=None,
        auto_pipeline=False,
        demucs_enabled=False,
        pause_for_trim=False,
        source_language="ko",
        use_platform_subtitles=True,
    )
    await db.update_task(task_id0, status=TaskStatus.QUEUED)
    old_env = os.environ.get("KCLIP_PLATFORM_SUBS_VISION")
    os.environ["KCLIP_PLATFORM_SUBS_VISION"] = "0"
    try:
        await orch.run_pipeline(task_id0)
    finally:
        if old_env is None:
            os.environ.pop("KCLIP_PLATFORM_SUBS_VISION", None)
        else:
            os.environ["KCLIP_PLATFORM_SUBS_VISION"] = old_env
    task0 = await db.get_task(task_id0)
    tc0 = orch._spy_translator.translate_calls[-1] if orch._spy_translator.translate_calls else {}
    check(
        "流水线：KCLIP_PLATFORM_SUBS_VISION=0 时精翻不传 video_path（纯文本翻译）",
        task0 is not None and task0.status == TaskStatus.AWAITING_REVIEW
        and tc0.get("video_path") is None and tc0.get("count") == 5,
        f"status={getattr(task0, 'status', None)} video_path={tc0.get('video_path')}",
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
    remapped = [(i.id, i.start, i.end, i.ko, i.zh) for i in task2.subtitles]
    # 剪裁 1.0~5.0：原 (1.0,2.5)→(0.0,1.5)；(2.5,4.0)→(1.5,3.0)；
    # (4.0,5.2) 被裁到 (3.0,4.0)；(5.2,6.2) 起点越过 end 丢弃；(9.0,12.0) 丢弃。
    check(
        "剪裁后：平台字幕平移减 start、裁剪到区间内，中文译文一并保留",
        remapped
        == [
            (0, 0.0, 1.5, "안녕하세요", "译文1：안녕하세요"),
            (1, 1.5, 3.0, "반갑습니다", "译文2：반갑습니다"),
            (2, 3.0, 4.0, "오늘 날씨가", "译文3：오늘 날씨가"),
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

    # 再走一次转写阶段：仍应跳过，不调用 ASR。
    await orch._stage_transcribing(task_id)
    check(
        "重试后转写仍跳过（ASR 未被调用）",
        orch._spy_asr.called == 0,
        f"asr={orch._spy_asr.called}",
    )

    # 翻译阶段断点重跑：TRANSLATING 已在 completed_stages 里 → 不重复调 translate，
    # 发布文案兜底从本任务 workdir/show_brief.txt 读取（不读单例里别的任务的残留）。
    before_tc = orch._spy_translator.called
    before_pub = len(orch._spy_translator.publish_calls)
    orch._spy_translator.last_visual_context = {"show_brief": "别的任务残留简报"}
    await orch._stage_translating(task_id)
    check(
        "翻译断点续跑：不重复调 translate；发布文案只读本任务 show_brief.txt 不串台",
        orch._spy_translator.called == before_tc
        and len(orch._spy_translator.publish_calls) == before_pub + 1
        and orch._spy_translator.publish_calls[-1].get("show_brief") == "本任务简报-5条",
        f"called={orch._spy_translator.called} pub={orch._spy_translator.publish_calls[-1:] if orch._spy_translator.publish_calls else None}",
    )

    # 没有 show_brief.txt 的断点续跑（迁移老任务）：兜底为空串、绝不读单例残留。
    brief_file = Path(task.workdir) / "show_brief.txt"
    brief_backup = brief_file.read_text(encoding="utf-8")
    brief_file.unlink()
    orch._spy_translator.last_visual_context = {"show_brief": "别的任务残留简报"}
    before_pub2 = len(orch._spy_translator.publish_calls)
    await orch._stage_translating(task_id)
    check(
        "翻译断点续跑：本任务无 show_brief.txt 时兜底空串，不读单例残留",
        len(orch._spy_translator.publish_calls) == before_pub2 + 1
        and orch._spy_translator.publish_calls[-1].get("show_brief") == ""
        and orch._spy_translator.called == before_tc,
        f"called={orch._spy_translator.called} pub={orch._spy_translator.publish_calls[-1:] if orch._spy_translator.publish_calls else None}",
    )
    brief_file.write_text(brief_backup, encoding="utf-8")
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

            # v3.8：平台原文轨 + narration 放行（不再 422），且标志原样落库。
            r4 = client.post(
                "/api/tasks",
                json={
                    "source_url": "https://example.invalid/video3",
                    "creation_mode": "narration",
                    "use_platform_subtitles": True,
                },
            )
            body4 = r4.json() if r4.status_code == 201 else {}
            detail = r4.text
            check(
                "API：平台原文轨 + AI 解说混剪放行（201）且创建模式保留",
                r4.status_code == 201
                and body4.get("use_platform_subtitles") is True
                and body4.get("creation_mode") == "narration",
                f"{r4.status_code} {detail[:160]}",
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
                "API：平台原文轨 + 字幕精翻放行（201）",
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
