"""TikTok 字幕轨发现：页面 ``__UNIVERSAL_DATA_FOR_REHYDRATION__`` 解析与选轨。

v3.9 起「平台字幕」模式支持 TikTok。TikTok 的字幕**不在** yt-dlp 的
``subtitles`` / ``automatic_captions`` 桶里（TikTokIE 的字幕发现依赖 app API
``multi/aweme/detail`` 与 ``interaction_stickers``，匿名 web 路径拿不到），而是
嵌在视频页面的 ``__UNIVERSAL_DATA_FOR_REHYDRATION__`` JSON 中：

``__DEFAULT_SCOPE__["webapp.video-detail"].itemInfo.itemStruct.video.subtitleInfos[]``

每条字幕轨含：``Url``（字幕文件地址）、``LanguageCodeName``（如 ``eng-US``）、
``Format``（``webvtt`` / ``srt``）、``Version``（``1:whisper_lid`` 表示 ASR
自动字幕）、``Source``（``ASR`` / ``MANUAL``）。

本模块只负责**发现并选出**字幕轨；下载落盘复用 downloader 的既有通道，解析 /
整形 / 翻译复用 ``platform_subs`` 与 ``translator`` 的既有链路。除
``fetch_tracks`` / ``fetch_track_text`` 外全部为纯函数，不触发网络请求。
"""

from __future__ import annotations

import gzip
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterator

from .platform_subs import PlatformSubtitleError

logger = logging.getLogger(__name__)

# TikTok 链接判定（www./m./短链 www.tiktok.com/t/ 都覆盖）。
_TIKTOK_URL_RE = re.compile(r"https?://(?:[\w-]+\.)*tiktok\.com/", re.IGNORECASE)

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 视频页请求头：TikTok 对缺 UA / Accept-Language 的请求会返回风控空壳页。
_PAGE_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
}

# 字幕文件请求头：TikTok CDN 校验 Referer / UA，缺失会 403。
_TRACK_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "text/vtt,application/x-subrip,text/plain,*/*;q=0.8",
    "Referer": "https://www.tiktok.com/",
}

# ISO-639-3 → ISO-639-1（TikTok 的 LanguageCodeName 用 639-3 前缀，如 eng-US）。
_LANGUAGE_639_3_TO_1 = {
    "eng": "en",
    "chi": "zh",
    "zho": "zh",
    "kor": "ko",
    "jpn": "ja",
    "spa": "es",
    "fra": "fr",
    "fre": "fr",
    "deu": "de",
    "ger": "de",
    "por": "pt",
    "rus": "ru",
    "ita": "it",
    "tha": "th",
    "vie": "vi",
    "ind": "id",
    "tur": "tr",
    "ara": "ar",
    "msa": "ms",
    "nld": "nl",
    "dut": "nl",
    "pol": "pl",
    "ron": "ro",
    "ukr": "uk",
    "heb": "he",
    "hin": "hi",
    "fil": "tl",
}

# TikTok Format → 本项目字幕解析器真正支持的扩展名。
# 只收 parse_track_file 认识的格式：json（裸 JSON）与 ttml 解析器并不支持，
# 不能硬映射成 vtt 混进白名单，否则下游解析会失败。
_FORMAT_TO_EXT = {
    "webvtt": "vtt",
    "vtt": "vtt",
    "srt": "srt",
    "json3": "json3",
}

# 字幕轨文件的扩展名白名单（与 platform_subs.parse_track_file 对齐）。
_SUPPORTED_EXTS = ("vtt", "srt", "json3")


@dataclass(frozen=True)
class TikTokSubtitleTrack:
    """一条 TikTok 字幕轨。"""

    lang: str
    """归一后的 ISO-639-1 短码（en / ko / ja / zh ...）。"""

    lang_name: str
    """TikTok 原始语种名（eng-US / kor-KR ...），用于日志与溯源。"""

    ext: str
    """字幕文件扩展名：vtt / srt / json3。"""

    url: str
    """字幕文件地址（TikTok CDN，需带 Referer 才能取回）。"""

    source: str = ""
    """ASR（自动转写）或 MANUAL（人工字幕）。"""

    version: str = ""
    """TikTok 字幕版本串，如 ``1:whisper_lid``。"""

    @property
    def is_asr(self) -> bool:
        return self.source.upper() == "ASR"


def is_tiktok_url(url: str) -> bool:
    """判断链接是否指向 TikTok。"""
    return bool(url) and bool(_TIKTOK_URL_RE.match(url.strip()))


def normalize_language_code(name: str) -> str:
    """把 TikTok 语种名归一成 ISO-639-1 短码。

    ``eng-US`` → ``en``；``chi-Hans`` → ``zh``；``kor`` → ``ko``；
    已是两字母短码（``zh-Hans``）时取前缀。
    """
    raw = (name or "").strip()
    if not raw:
        return ""
    head = raw.replace("_", "-").split("-", 1)[0].strip().lower()
    if not head:
        return ""
    if len(head) == 2:
        return head
    return _LANGUAGE_639_3_TO_1.get(head, head)


def _scan_json_object(text: str, start: int) -> str | None:
    """从 ``start`` 处的 ``{`` 开始做括号配对扫描，返回完整 JSON 文本。

    跳过字符串字面量内的括号与转义字符。
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def parse_universal_payload(page_html: str) -> dict[str, Any]:
    """从 TikTok 视频页 HTML 里解析 ``__UNIVERSAL_DATA_FOR_REHYDRATION__``。

    同时兼容两种落地形态：``<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">``
    内的 JSON，以及 ``window.__UNIVERSAL_DATA_FOR_REHYDRATION__ = {...}`` 赋值。
    """
    marker = "__UNIVERSAL_DATA_FOR_REHYDRATION__"
    index = page_html.find(marker)
    if index < 0:
        raise PlatformSubtitleError(
            "TikTok 页面未包含 __UNIVERSAL_DATA_FOR_REHYDRATION__ 数据块，"
            "可能命中风控空壳页或需要登录 Cookie"
        )
    brace = page_html.find("{", index)
    if brace < 0:
        raise PlatformSubtitleError("TikTok 页面数据块缺少 JSON 主体")
    raw = _scan_json_object(page_html, brace)
    if not raw:
        raise PlatformSubtitleError("TikTok 页面数据块 JSON 解析失败（括号不配对）")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:  # pragma: no cover - 页面结构异常
        raise PlatformSubtitleError(f"TikTok 页面数据块 JSON 解析失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise PlatformSubtitleError("TikTok 页面数据块不是 JSON 对象")
    return payload


def _iter_values(node: Any, key: str) -> Iterator[Any]:
    """递归遍历 JSON 树，产出所有名为 ``key`` 的字段值。"""
    if isinstance(node, dict):
        if key in node:
            yield node[key]
        for value in node.values():
            yield from _iter_values(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_values(value, key)


def extract_tracks(payload: dict[str, Any]) -> list[TikTokSubtitleTrack]:
    """从页面数据块里抽出字幕轨列表（纯函数）。

    先按官方路径 ``itemStruct.video.subtitleInfos`` 取；取不到时递归兜底搜
    ``subtitleInfos`` 字段。
    """
    raw_tracks: list[Any] = []
    for value in _iter_values(payload, "subtitleInfos"):
        if isinstance(value, list) and value:
            raw_tracks = value
            break

    tracks: list[TikTokSubtitleTrack] = []
    for item in raw_tracks:
        if not isinstance(item, dict):
            continue
        url = str(item.get("Url") or item.get("url") or "").strip()
        if not url:
            continue
        lang_name = str(
            item.get("LanguageCodeName") or item.get("LanguageID") or item.get("Language") or ""
        ).strip()
        fmt = str(item.get("Format") or "").strip().lower()
        ext = _FORMAT_TO_EXT.get(fmt)
        if ext is None or ext not in _SUPPORTED_EXTS:
            continue
        tracks.append(
            TikTokSubtitleTrack(
                lang=normalize_language_code(lang_name),
                lang_name=lang_name,
                ext=ext,
                url=url,
                source=str(item.get("Source") or "").strip(),
                version=str(item.get("Version") or "").strip(),
            )
        )
    return tracks


def select_track(
    tracks: list[TikTokSubtitleTrack],
    source_language: str = "auto",
    strict: bool = False,
) -> TikTokSubtitleTrack:
    """按原片语种选轨。

    ``auto`` 直接取第一条（TikTok 视频通常只有一条 ASR 轨）；指定语种时优先
    匹配同名轨、其次匹配同语种前缀轨。找不到时默认回退首轨（TikTok 一条轨的
    视频很常见，硬失败只会让用户拿不到可用的 ASR 原文）；``strict=True`` 时
    改为抛 :class:`PlatformSubtitleError`。
    """
    if not tracks:
        raise PlatformSubtitleError("TikTok 视频没有可用字幕轨")
    wanted = (source_language or "auto").strip().lower()
    if wanted in ("", "auto"):
        return tracks[0]
    for track in tracks:
        if track.lang == wanted:
            return track
    for track in tracks:
        head = track.lang_name.replace("_", "-").split("-", 1)[0].lower()
        if head == wanted:
            return track
    available = ", ".join(f"{t.lang_name}({t.lang})" for t in tracks)
    if strict:
        raise PlatformSubtitleError(
            f"TikTok 字幕轨里没有语种 {wanted}，可用轨道：{available}"
        )
    logger.warning(
        "TikTok 字幕轨没有语种 %s，回退到 %s（可用轨道：%s）",
        wanted, tracks[0].lang_name, available,
    )
    return tracks[0]


def _http_get(url: str, headers: dict[str, str], timeout: float) -> bytes:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        raw = response.read()
        encoding = (response.headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip" or raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw


def fetch_tracks(url: str, timeout: float = 30.0) -> list[TikTokSubtitleTrack]:
    """抓取 TikTok 视频页并返回字幕轨列表。"""
    if not is_tiktok_url(url):
        raise PlatformSubtitleError(f"不是 TikTok 链接：{url}")
    try:
        page_html = _http_get(url, _PAGE_HEADERS, timeout).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise PlatformSubtitleError(
            f"TikTok 视频页请求失败：HTTP {exc.code} {exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise PlatformSubtitleError(f"TikTok 视频页请求失败：{exc.reason}") from exc

    payload = parse_universal_payload(page_html)
    tracks = extract_tracks(payload)
    if not tracks:
        raise PlatformSubtitleError(
            "TikTok 视频没有字幕轨：该视频未开启字幕，或字幕仅在 App 端可见"
        )
    logger.info(
        "TikTok 字幕轨发现 %s -> %s",
        url,
        [f"{t.lang_name}({t.lang}/{t.ext}/{t.source or 'n/a'})" for t in tracks],
    )
    return tracks


def _looks_like_m3u8(text: str) -> bool:
    return text.lstrip().startswith("#EXTM3U")


def _concat_vtt_segments(segments: list[str]) -> str:
    """把 m3u8 分片的 VTT 片段拼成一份完整 VTT（去掉每片重复的头部与序号行）。"""
    chunks: list[str] = []
    for segment in segments:
        lines = segment.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if lines and lines[0].strip().upper().lstrip("\ufeff") == "WEBVTT":
            lines = lines[1:]
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        body = "\n".join(lines).strip("\n")
        if body:
            chunks.append(body)
    return "WEBVTT\n\n" + "\n\n".join(chunks) + "\n"


def fetch_track_text(track: TikTokSubtitleTrack, timeout: float = 30.0) -> str:
    """下载字幕轨正文（纯文本）；m3u8 分片会自动拼接为完整 VTT。"""
    try:
        raw = _http_get(track.url, _TRACK_HEADERS, timeout)
    except urllib.error.HTTPError as exc:
        raise PlatformSubtitleError(
            f"TikTok 字幕轨下载失败：HTTP {exc.code} {exc.reason}（{track.lang_name}）"
        ) from exc
    except urllib.error.URLError as exc:
        raise PlatformSubtitleError(
            f"TikTok 字幕轨下载失败：{exc.reason}（{track.lang_name}）"
        ) from exc

    text = raw.decode("utf-8", "replace")
    if not _looks_like_m3u8(text):
        return text

    segments: list[str] = []
    for line in text.split("\n"):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        # m3u8 里的分片行可能是相对路径（如 "seg-1.vtt" 或 "./x/seg.vtt"），
        # 用 urljoin 基于字幕轨地址补全；绝对地址 urljoin 原样保留。
        segment_url = urllib.parse.urljoin(track.url, entry)
        try:
            segments.append(
                _http_get(segment_url, _TRACK_HEADERS, timeout).decode("utf-8", "replace")
            )
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            raise PlatformSubtitleError(f"TikTok 字幕分片下载失败：{exc}") from exc
    if not segments:
        raise PlatformSubtitleError("TikTok 字幕 m3u8 没有可下载的分片")
    return _concat_vtt_segments(segments)
