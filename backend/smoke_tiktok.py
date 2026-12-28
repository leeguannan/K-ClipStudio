"""TikTok 支持（v3.9）离线 smoke：字幕轨发现 / 选轨 / 选流 / 落盘链路。

全部用例不触网：页面 HTML、字幕正文、yt-dlp 均为桩。真实链路验证见
``scripts/verify_tiktok_real.py``。
"""

from __future__ import annotations

import json
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.workers import downloader as dl  # noqa: E402
from app.workers import platform_subs as ps  # noqa: E402
from app.workers import tiktok_subs as ts  # noqa: E402

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


# ---- 桩数据 --------------------------------------------------------------

FAKE_PAYLOAD = {
    "__DEFAULT_SCOPE__": {
        "webapp.video-detail": {
            "itemInfo": {
                "itemStruct": {
                    "video": {
                        "subtitleInfos": [
                            {
                                "LanguageCodeName": "eng-US",
                                "Format": "webvtt",
                                "Version": "1:whisper_lid",
                                "Source": "ASR",
                                "Url": "https://v16-webapp.tiktokcdn-eu.com/eng-us.vtt",
                                "UrlExpire": 1798548657,
                            }
                        ]
                    }
                }
            }
        }
    }
}

FAKE_PAGE = (
    "<!doctype html><html><head><title>TikTok</title></head><body>"
    '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
    + json.dumps(FAKE_PAYLOAD, ensure_ascii=False)
    + "</script></body></html>"
)

FAKE_VTT = """WEBVTT

00:00:01.000 --> 00:00:03.000
Hi Emily, this is your order packing video.

00:00:03.500 --> 00:00:06.000
One headband and one passport holder.

00:00:06.500 --> 00:00:09.000
That's all for this order. See you!
"""

# 真机探测到的 TikTok formats（竖屏：短边 1080，height=1920 会让 height<=1080 全落空）。
TIKTOK_FORMATS: list[dict[str, Any]] = [
    {"format_id": "audio", "ext": "mp3", "vcodec": "none", "acodec": "mp3",
     "abr": 64.0, "filesize": 2_000_000},
    {"format_id": "bytevc1_540p_1190475-0", "ext": "mp4", "vcodec": "h265",
     "acodec": "none", "width": 540, "height": 960, "filesize": 20_000_000},
    {"format_id": "h264_720p_2317648-0", "ext": "mp4", "vcodec": "h264",
     "acodec": "aac", "width": 720, "height": 1280, "filesize": 78_000_000},
    {"format_id": "bytevc1_1080p_2744960-0", "ext": "mp4", "vcodec": "h265",
     "acodec": "none", "width": 1080, "height": 1920, "filesize": 93_000_000},
]

# YouTube 横屏 formats：1080p 独立视频流 + m4a 音频流。
YOUTUBE_FORMATS: list[dict[str, Any]] = [
    {"format_id": "137", "ext": "mp4", "vcodec": "av01", "acodec": "none",
     "width": 1920, "height": 1080, "tbr": 4000.0},
    {"format_id": "136", "ext": "mp4", "vcodec": "h264", "acodec": "none",
     "width": 1920, "height": 1080, "tbr": 2500.0},
    {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2",
     "abr": 128.0},
    {"format_id": "18", "ext": "mp4", "vcodec": "h264", "acodec": "mp4a.40.2",
     "width": 640, "height": 360},
]


# ---- 用例 ----------------------------------------------------------------

def test_url_and_language() -> None:
    check(
        "URL 判定：TikTok 各类链接命中",
        ts.is_tiktok_url("https://www.tiktok.com/@rerediyshop/video/7723419640126278943")
        and ts.is_tiktok_url("https://m.tiktok.com/@u/video/1")
        and ts.is_tiktok_url("https://vt.tiktok.com/abc/"),
        "",
    )
    check(
        "URL 判定：YouTube / 其它站点不命中",
        not ts.is_tiktok_url("https://www.youtube.com/watch?v=abc")
        and not ts.is_tiktok_url("https://example.com/x"),
        "",
    )
    check(
        "语种归一：639-3 前缀 → ISO-639-1",
        ts.normalize_language_code("eng-US") == "en"
        and ts.normalize_language_code("chi-Hans") == "zh"
        and ts.normalize_language_code("kor-KR") == "ko"
        and ts.normalize_language_code("jpn-JP") == "ja"
        and ts.normalize_language_code("zh-Hans") == "zh"
        and ts.normalize_language_code("") == "",
        "",
    )


def test_parse_and_select() -> None:
    payload = ts.parse_universal_payload(FAKE_PAGE)
    check("页面解析：拿到 __UNIVERSAL_DATA_FOR_REHYDRATION__", isinstance(payload, dict), "")

    tracks = ts.extract_tracks(payload)
    check(
        "字幕轨抽取：eng-US / vtt / ASR",
        len(tracks) == 1
        and tracks[0].lang == "en"
        and tracks[0].lang_name == "eng-US"
        and tracks[0].ext == "vtt"
        and tracks[0].is_asr
        and tracks[0].url.endswith("eng-us.vtt"),
        str(tracks),
    )

    check(
        "选轨：auto 取第一条",
        ts.select_track(tracks, "auto").lang == "en",
        "",
    )
    check(
        "选轨：指定语种命中同名轨",
        ts.select_track(tracks, "en").lang_name == "eng-US",
        "",
    )
    fallback = ts.select_track(tracks, "ko")
    check(
        "选轨：语种不匹配时回退首轨（不硬失败）",
        fallback.lang == "en",
        fallback.lang_name,
    )
    try:
        ts.select_track(tracks, "ko", strict=True)
        check("选轨：strict=True 时报可执行错误", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选轨：strict=True 时报可执行错误", "ko" in str(exc), str(exc)[:60])

    try:
        ts.parse_universal_payload("<html>nothing here</html>")
        check("页面解析：缺数据块时报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("页面解析：缺数据块时报错", "UNIVERSAL_DATA" in str(exc), str(exc)[:60])

    try:
        ts.select_track([], "auto")
        check("选轨：空轨列表报错", False, "未抛异常")
    except ps.PlatformSubtitleError as exc:
        check("选轨：空轨列表报错", "没有可用字幕轨" in str(exc), str(exc)[:60])


def test_format_spec() -> None:
    spec_tiktok = dl._build_format_spec(TIKTOK_FORMATS, prefer_muxed_h264=True)
    check(
        "选流：TikTok 竖屏取自带音轨的 h264 单文件",
        spec_tiktok == "h264_720p_2317648-0",
        spec_tiktok,
    )
    spec_tiktok_mux = dl._build_format_spec(TIKTOK_FORMATS, prefer_muxed_h264=False)
    check(
        "选流：竖屏最高短边独立流 + 音频合并（h265 1080p）",
        spec_tiktok_mux == "bytevc1_1080p_2744960-0+audio",
        spec_tiktok_mux,
    )
    spec_youtube = dl._build_format_spec(YOUTUBE_FORMATS)
    check(
        "选流：YouTube 横屏保持 1080p 独立流 + 音频合并",
        spec_youtube == "137+140",
        spec_youtube,
    )
    check(
        "选流：短边 >1080 的流被排除",
        dl._build_format_spec(
            [
                {"format_id": "2160", "vcodec": "h264", "acodec": "none",
                 "width": 3840, "height": 2160},
                {"format_id": "1080", "vcodec": "h264", "acodec": "none",
                 "width": 1920, "height": 1080},
            ]
        )
        == "1080",
        "",
    )
    check("选流：无 formats 时回退 best", dl._build_format_spec([]) == "best", "")


def test_tiktok_download_pipeline() -> None:
    """TikTok 平台字幕分支：抓轨 → 落盘 → 校验 → 下载视频。"""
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
            # 保留同一引用：_apply_format_spec 会就地改写 params["format"]
            self.params = params
            captured["params"] = params

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            captured.setdefault("extract_calls", []).append(download)
            return {
                "title": "Hi Emily, this is your order packing video",
                "duration": 269,
                "uploader": "rerediyshop",
                "formats": TIKTOK_FORMATS,
            }

        def process_ie_result(
            self, info: dict[str, Any], download: bool = False
        ) -> dict[str, Any]:
            captured.setdefault("process_calls", []).append(download)
            workdir = Path(captured["params"]["outtmpl"]).parent
            (workdir / "source.mp4").write_bytes(b"fake-mp4")
            return info

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]
    original = sys.modules.get("yt_dlp")
    sys.modules["yt_dlp"] = module

    original_fetch = ts.fetch_tracks
    original_text = ts.fetch_track_text
    ts.fetch_tracks = lambda url, timeout=30.0: ts.extract_tracks(
        ts.parse_universal_payload(FAKE_PAGE)
    )
    ts.fetch_track_text = lambda track, timeout=30.0: FAKE_VTT

    try:
        downloader = dl.VideoDownloader()
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            title, metadata, platform = downloader._blocking_download_with_platform(
                "https://www.tiktok.com/@rerediyshop/video/7723419640126278943",
                workdir,
                None,
                None,
                "ko",
            )
            track_file = workdir / "platform_source.vtt"
            check(
                "TikTok 分支：字幕轨落盘为 platform_source.vtt",
                track_file.is_file() and "WEBVTT" in track_file.read_text(encoding="utf-8"),
                str(list(workdir.iterdir())),
            )
            check(
                "TikTok 分支：原文轨语种回填 en（供下游精翻选语境）",
                platform["source_lang"] == "en"
                and platform["source_key"] == "eng-US"
                and platform["source_ext"] == "vtt",
                str(platform),
            )
            check(
                "TikTok 分支：视频已下载",
                (workdir / "source.mp4").is_file(),
                "",
            )
            check(
                "TikTok 分支：标题与元数据透传",
                bool(title) and metadata.get("uploader" if "uploader" in metadata else "channel") in (None, "rerediyshop"),
                f"title={title} meta={metadata}",
            )
            check(
                "TikTok 分支：先取元数据再下载视频（Fail-Fast 顺序）",
                captured.get("extract_calls") == [False]
                and captured.get("process_calls") == [True],
                f"extract={captured.get('extract_calls')} process={captured.get('process_calls')}",
            )
            check(
                "TikTok 分支：选流用 h264 单文件（竖屏不落空）",
                captured["params"].get("format") == "h264_720p_2317648-0",
                str(captured["params"].get("format")),
            )

            # 落盘的 VTT 能被既有解析链路读成原文轨（ko 字段=原文，zh 留空）
            items = ps.build_source_subtitles_from_file(
                track_file, source_language="en", duration=269.0
            )
            check(
                "TikTok 分支：VTT 进原文轨 → SubtitleItem（原文在 ko 字段）",
                len(items) == 3
                and items[0].ko == "Hi Emily, this is your order packing video."
                and items[0].zh == ""
                and items[-1].end > items[-1].start,
                str([(i.ko, i.zh) for i in items]),
            )
    finally:
        ts.fetch_tracks = original_fetch
        ts.fetch_track_text = original_text
        if original is not None:
            sys.modules["yt_dlp"] = original
        else:
            sys.modules.pop("yt_dlp", None)


def test_selector_accepted_by_real_ytdlp() -> None:
    """真实 yt-dlp 接受 callable 选流器（回归守卫：不触网，只做选择器匹配）。

    选流器必须能在 yt-dlp 的 ``_select_formats`` 协议下工作：构造期以 callable
    注入，yt-dlp 会把 ``{'formats', 'has_merged_format', 'incomplete_formats'}``
    交给它，并期待它返回格式列表。
    """
    try:
        import yt_dlp
    except ImportError:
        print("SKIP  真实 yt-dlp 未安装，跳过 callable 选流器守卫")
        return

    def with_url(formats: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # 合并场景需要 url 字段（yt-dlp 的 _merge 会读取它）。
        return [{**f, "url": f"https://example.com/{f['format_id']}"} for f in formats]

    tiktok_selector = dl._ShortEdgeFormatSelector(prefer_muxed_h264=True)
    with yt_dlp.YoutubeDL(
        {"quiet": True, "no_warnings": True, "format": tiktok_selector}
    ) as ydl:
        tiktok_selector.attach(ydl)
        picked = list(
            ydl.format_selector(
                {
                    "formats": with_url(TIKTOK_FORMATS),
                    "has_merged_format": False,
                    "incomplete_formats": False,
                }
            )
        )
    check(
        "真实 yt-dlp：callable 选流器选中 TikTok 竖屏 h264 单文件",
        tiktok_selector.spec == "h264_720p_2317648-0"
        and [p.get("format_id") for p in picked] == ["h264_720p_2317648-0"],
        f"spec={tiktok_selector.spec} picked={[p.get('format_id') for p in picked]}",
    )

    yt_selector = dl._ShortEdgeFormatSelector()
    with yt_dlp.YoutubeDL(
        {"quiet": True, "no_warnings": True, "format": yt_selector}
    ) as ydl:
        yt_selector.attach(ydl)
        picked = list(
            ydl.format_selector(
                {
                    "formats": with_url(YOUTUBE_FORMATS),
                    "has_merged_format": False,
                    "incomplete_formats": False,
                }
            )
        )
    check(
        "真实 yt-dlp：callable 选流器产出 YouTube 合并流（137+140）",
        yt_selector.spec == "137+140"
        and len(picked) == 1
        and sorted(
            r.get("format_id") for r in (picked[0].get("requested_formats") or [])
        )
        == ["137", "140"],
        f"spec={yt_selector.spec} picked={[(p.get('format_id'), p.get('requested_formats')) for p in picked]}",
    )


def test_unsupported_tiktok_formats() -> None:
    """TikTok Format 只认解析器真正支持的 vtt / srt / json3；ttml / json 不得混入。"""
    payload = {
        "subtitleInfos": [
            {"LanguageCodeName": "eng-US", "Format": "ttml", "Source": "ASR",
             "Url": "https://v16.example/a.ttml"},
            {"LanguageCodeName": "eng-US", "Format": "json", "Source": "ASR",
             "Url": "https://v16.example/b.json"},
            {"LanguageCodeName": "eng-US", "Format": "webvtt", "Source": "ASR",
             "Url": "https://v16.example/c.vtt"},
            {"LanguageCodeName": "kor-KR", "Format": "srt", "Source": "ASR",
             "Url": "https://v16.example/d.srt"},
            {"LanguageCodeName": "jpn-JP", "Format": "json3", "Source": "ASR",
             "Url": "https://v16.example/e.json3"},
        ]
    }
    tracks = ts.extract_tracks(payload)
    check(
        "TikTok 轨抽取：ttml / json 被跳过，只留 vtt / srt / json3",
        [t.ext for t in tracks] == ["vtt", "srt", "json3"]
        and [t.lang for t in tracks] == ["en", "ko", "ja"],
        str([(t.lang, t.ext) for t in tracks]),
    )


def test_m3u8_relative_segments() -> None:
    """m3u8 分片行是相对路径时用 urljoin 按字幕轨地址补全。"""
    requested: list[str] = []

    def fake_get(url: str, headers: dict[str, str], timeout: float) -> bytes:
        requested.append(url)
        if url.endswith("master.m3u8"):
            return (
                b"#EXTM3U\n#EXT-X-TARGETDURATION:3\n"
                b"seg-1.vtt\n./sub/seg-2.vtt\n/sub/seg-3.vtt\n"
                b"https://cdn2.example/seg-4.vtt\n"
            )
        return b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello\n"

    original = ts._http_get
    ts._http_get = fake_get
    try:
        track = ts.TikTokSubtitleTrack(
            lang="en",
            lang_name="eng-US",
            ext="vtt",
            url="https://v16.example/path/master.m3u8",
            source="ASR",
        )
        text = ts.fetch_track_text(track)
    finally:
        ts._http_get = original

    expected = [
        "https://v16.example/path/master.m3u8",
        "https://v16.example/path/seg-1.vtt",
        "https://v16.example/path/sub/seg-2.vtt",
        "https://v16.example/sub/seg-3.vtt",
        "https://cdn2.example/seg-4.vtt",
    ]
    check(
        "m3u8 分片：相对路径按字幕轨地址 urljoin 补全",
        requested == expected,
        str(requested),
    )
    check(
        "m3u8 分片：拼成完整 VTT",
        text.startswith("WEBVTT") and "hello" in text,
        text[:60].replace("\n", "\\n"),
    )


def test_format_spec_edges() -> None:
    """选流边界：avc1 等价 h264；无音频流时不选无声独立视频流。"""
    avc_formats: list[dict[str, Any]] = [
        {"format_id": "hevc_720p", "ext": "mp4", "vcodec": "hevc", "acodec": "aac",
         "width": 720, "height": 1280},
        {"format_id": "avc_720p", "ext": "mp4", "vcodec": "AVC1.4D401F", "acodec": "aac",
         "width": 720, "height": 1280},
    ]
    check(
        "选流：avc1（大小写不敏感）等同 h264，优先于排在前面的 hevc",
        dl._build_format_spec(avc_formats, prefer_muxed_h264=True) == "avc_720p",
        dl._build_format_spec(avc_formats, prefer_muxed_h264=True),
    )

    no_audio_formats: list[dict[str, Any]] = [
        {"format_id": "v1080", "ext": "mp4", "vcodec": "h265", "acodec": "none",
         "width": 1080, "height": 1920},
        {"format_id": "mux720", "ext": "mp4", "vcodec": "h264", "acodec": "aac",
         "width": 720, "height": 1280},
    ]
    check(
        "选流：没有音频流时退回 muxed 单文件（不选无声独立视频流）",
        dl._build_format_spec(no_audio_formats, prefer_muxed_h264=False) == "mux720",
        dl._build_format_spec(no_audio_formats, prefer_muxed_h264=False),
    )


def test_en_source_language() -> None:
    """en 原文轨：候选 en-orig → en，并能经 select_tracks 选中。"""
    info: dict[str, Any] = {
        "language": "en",
        "automatic_captions": {
            "en-orig": [{"ext": "vtt", "url": "https://x.example/en-orig.vtt"}],
            "en": [{"ext": "vtt", "url": "https://x.example/en.vtt"}],
            "zh-Hans": [{"ext": "vtt", "url": "https://x.example/zh.vtt"}],
        },
    }
    candidates = ps._source_language_candidates(info, "en")
    check(
        "en 语种：原文轨候选先 en-orig 再 en",
        candidates == ["en-orig", "en"],
        str(candidates),
    )
    choice = ps.select_tracks(info, source_language="en")
    check(
        "en 语种：select_tracks 选中 en-orig 原文轨 + zh-Hans 中文轨",
        choice.source_key == "en-orig"
        and choice.source_lower == "en"
        and choice.zh_key == "zh-Hans",
        f"{choice.source_key}/{choice.source_lower}/{choice.zh_key}",
    )
    variant_info = {
        "automatic_captions": {
            "en-US": [{"ext": "vtt", "url": "https://x.example/en-us.vtt"}],
        }
    }
    variant_candidates = ps._source_language_candidates(variant_info, "en")
    check(
        "en 语种：地区变体 en-US 也可作兜底候选",
        variant_candidates[:2] == ["en-orig", "en"]
        and "en-US" in variant_candidates,
        str(variant_candidates),
    )


def main() -> int:
    test_url_and_language()
    test_parse_and_select()
    test_format_spec()
    test_tiktok_download_pipeline()
    test_selector_accepted_by_real_ytdlp()
    test_unsupported_tiktok_formats()
    test_m3u8_relative_segments()
    test_format_spec_edges()
    test_en_source_language()
    if FAILED:
        print(f"\n失败 {len(FAILED)} 项: {FAILED}")
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
