"""YouTube 平台字幕轨：轨道选择、json3 / VTT / SRT 解析与原文-中文对齐。

v3.8 起「平台字幕」模式只抓取视频的**原文轨**（人工字幕 ``subtitles`` 优先于
自动字幕 ``automatic_captions``），不要求视频存在 ``zh-Hans`` 轨：解析后只把
原文写进 ``TaskResponse.subtitles`` 的 ``ko`` 字段（``zh`` 留空），跳过音频提取
与语音转写（ASR），随后照常进入百炼大模型精翻（TRANSLATING）。

历史导入仍保留 ``select_tracks`` / ``build_subtitles``（原文轨 + zh-Hans 轨
对齐）的签名与实现，但主链路已改调 ``select_source_track`` 与
``build_source_subtitles_from_file``。

频道实测结论（yt_dlp 2026.12.06，MBC 新闻 6gJWWz-0Lb4，language=ko）：
- 原文轨与 zh-Hans 轨逐条起止时间完全一致（可逐条配对）；
- json3 是「滚动式」事件流：每条 raw cue 的 ``dDurationMs`` 会延伸到后续
  多条字幕之后（互相重叠），必须先按「下一条 start」封顶；
- 封顶后会出现 < 0.08s 的极短条（闪屏），必须并入邻条；
- 原文轨行首带 ``>>`` 说话人标记，需清洗。

全部为纯函数（仅依赖标准库 + SubtitleItem），不触发任何网络请求；真正的
字幕轨抓取由 downloader 通过 yt-dlp 完成。
"""

from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..schemas import SubtitleItem

logger = logging.getLogger(__name__)

# 中文目标轨：人工字幕 ``subtitles`` 优先，再回退自动翻译轨 ``automatic_captions``；
# 语言键按下列优先级查找（YouTube 上人工轨常见 zh-CN / zh，机翻轨固定 zh-Hans）。
ZH_TRACK_KEY = "zh-Hans"
_ZH_TRACK_KEYS = ("zh-Hans", "zh-CN", "zh", "zh-SG")

# 解析器优先认的格式顺序；json3 结构化最好，VTT / SRT 仅作保底。
_FORMAT_PREFERENCE = ("json3", "vtt", "srt")

# 字幕轨缺失错误里的候选键展示上限。
_TRACK_LIST_LIMIT = 12

# 封顶后短于该阈值的条目视为「闪屏碎条」，并入相邻条目（同 _shape_timeline 口径）。
_SHORT_ITEM_SECONDS = 0.7
# 两条字幕起点相差不超过该值视为同一条（对齐时使用）。
_ALIGN_TOLERANCE_SECONDS = 0.35
# 时间精度（秒）。
_TIME_ROUND = 3

_WS_RE = re.compile(r"\s+")
_SPEAKER_PREFIX_RE = re.compile(r"^\s*(?:>>\s*)+")
_TAG_RE = re.compile(r"<[^>]+>")


class PlatformSubtitleError(RuntimeError):
    """平台字幕轨缺失 / 不可解析 / 为空等可执行错误。"""


@dataclass(frozen=True)
class TrackChoice:
    """选轨结果：原文轨与简体中文轨各一条（含各自格式）。"""

    source_key: str
    source_entry: dict[str, Any]
    source_ext: str
    source_lower: str
    zh_key: str
    zh_entry: dict[str, Any]
    zh_ext: str


@dataclass(frozen=True)
class SourceTrackChoice:
    """v3.8 单轨选轨结果：只含原文轨（不再带中文轨）。"""

    source_key: str
    source_entry: dict[str, Any]
    source_ext: str
    source_lower: str
    is_manual: bool


@dataclass
class Cue:
    """一条解析后的平台字幕（原文或译文单语）。"""

    start: float
    end: float
    text: str


def _entries_by_format(entries: Any) -> dict[str, dict[str, Any]]:
    """把一个语言键下的 entries 列表按 ext 建索引（后者覆盖前者）。"""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ext = str(entry.get("ext") or "").lower()
            if ext and (entry.get("url") or entry.get("data") is not None):
                out[ext] = entry
    return out


def _pick_entry(entries: Any) -> tuple[str, dict[str, Any]] | None:
    """按格式优先级挑一条可下载的字幕轨 entry。"""
    by_fmt = _entries_by_format(entries)
    for ext in _FORMAT_PREFERENCE:
        if ext in by_fmt:
            return ext, by_fmt[ext]
    # 兜底：任一带 url/data 的条目（未知格式，解析多半失败也要让后续报错）。
    for ext, entry in by_fmt.items():
        return ext, entry
    return None


def _track_keys(info: dict[str, Any], bucket: str) -> list[str]:
    subs = info.get(bucket)
    if not isinstance(subs, dict):
        return []
    return list(subs.keys())


def _available_summary(info: dict[str, Any]) -> str:
    keys = _track_keys(info, "automatic_captions") + _track_keys(info, "subtitles")
    uniq = list(dict.fromkeys(keys))
    if not uniq:
        return "（该视频没有可用的字幕轨）"
    shown = "、".join(uniq[:_TRACK_LIST_LIMIT])
    more = "" if len(uniq) <= _TRACK_LIST_LIMIT else f" 等 {len(uniq)} 条"
    return f"现有字幕轨：{shown}{more}"


def _find_entry(
    info: dict[str, Any], key: str
) -> tuple[str, dict[str, Any]] | None:
    """在自动字幕轨（优先）与人工字幕轨里找一个语言键的可用 entry。"""
    for bucket in ("automatic_captions", "subtitles"):
        subs = info.get(bucket)
        if isinstance(subs, dict) and key in subs:
            picked = _pick_entry(subs[key])
            if picked is not None:
                return picked
    return None


def _find_source_entry(
    info: dict[str, Any], key: str, bucket: str
) -> tuple[str, dict[str, Any]] | None:
    """只在指定 bucket（人工 ``subtitles`` 或自动 ``automatic_captions``）里找 key。"""
    subs = info.get(bucket)
    if isinstance(subs, dict) and key in subs:
        return _pick_entry(subs[key])
    return None


def _source_language_candidates(
    info: dict[str, Any], source_language: str
) -> list[str]:
    """按优先级给出「原文轨」的语言键候选（不含 -orig 与含 -orig 两种）。"""
    lang = (source_language or "").strip().lower()
    keys = _track_keys(info, "automatic_captions") + _track_keys(info, "subtitles")
    auto = str(info.get("language") or "").strip().lower()
    if lang in ("ko", "ja", "en"):
        candidates = [f"{lang}-orig", lang]
        # 补充匹配地区变体（如 ko-KR / ja-JP）：有些视频没有 <lang>-orig，
        # 自动字幕轨的键只带地区后缀。
        for key in keys:
            lower = key.lower()
            if (
                lower.startswith(f"{lang}-")
                and lower not in (f"{lang}-orig", lang)
                and lower not in {c.lower() for c in candidates}
            ):
                candidates.append(key)
    else:
        # auto：用 info 里的原声语种；再退到信息里的 __track 语言或任意 *-orig。
        base: list[str] = []
        if auto and auto not in ("auto", "none", "und"):
            base.append(auto)
        # automatic_captions 里键形如 「<语言>-orig」的是原声轨。
        for key in keys:
            if key.endswith("-orig"):
                base.append(key[: -len("-orig")])
        candidates = []
        for b in base:
            if f"{b}-orig" not in candidates:
                candidates.append(f"{b}-orig")
        # 最后才直接尝试语言键本身（如人工字幕只有 zh / ko 键的情况）。
        candidates.extend(base)
    # 去重保序。
    return list(dict.fromkeys(candidates))


def _find_zh_entry(
    info: dict[str, Any],
) -> tuple[str, tuple[str, dict[str, Any]]] | None:
    """找中文轨：人工字幕 ``subtitles`` 优先，再回退自动翻译轨；键按优先级。"""
    for bucket in ("subtitles", "automatic_captions"):
        subs = info.get(bucket)
        if not isinstance(subs, dict):
            continue
        for key in _ZH_TRACK_KEYS:
            if key in subs:
                picked = _pick_entry(subs[key])
                if picked is not None:
                    return key, picked
    return None


def select_tracks(info: dict[str, Any], source_language: str = "auto") -> TrackChoice:
    """从 yt-dlp 的 ``info`` 里选出原文轨与简体中文轨。

    中文轨优先人工字幕 ``subtitles``（键按 zh-Hans / zh-CN / zh / zh-SG），
    再回退 ``automatic_captions`` 的自动翻译轨；``TrackChoice.zh_key`` 记录
    实际命中的语言键。找不到时抛出带可执行提示的
    :class:`PlatformSubtitleError`，绝不静默退回转写或自行猜测别的语言轨
    （比如把中文轨当原文轨）。
    """
    if not isinstance(info, dict) or not info:
        raise PlatformSubtitleError("平台字幕轨缺失：yt-dlp 未返回视频信息")

    source_key = ""
    source_pick: tuple[str, dict[str, Any]] | None = None
    for key in _source_language_candidates(info, source_language):
        picked = _find_entry(info, key)
        if picked is not None:
            source_key, source_pick = key, picked
            break
    if source_pick is None:
        raise PlatformSubtitleError(
            "平台字幕轨缺失：未找到原文自动字幕轨"
            f"（按 source_language={source_language!r} 查找）。"
            f"{_available_summary(info)}。请确认原片语种设置有误，或该视频没有自动字幕。"
        )

    zh_found = _find_zh_entry(info)
    if zh_found is None:
        raise PlatformSubtitleError(
            "平台字幕轨缺失：该视频没有可用的简体中文字幕轨（人工字幕 "
            "zh-Hans / zh-CN / zh / zh-SG 或自动翻译轨 zh-Hans）。"
            "YouTube 仅对带自动字幕（ASR）或人工字幕的视频提供中文轨；"
            f"请取消勾选「平台字幕（use_platform_subtitles）」改用转写+翻译。"
            f"{_available_summary(info)}"
        )
    zh_key, zh_pick = zh_found

    source_ext, source_entry = source_pick
    zh_ext, zh_entry = zh_pick
    if source_ext not in _FORMAT_PREFERENCE or zh_ext not in _FORMAT_PREFERENCE:
        raise PlatformSubtitleError(
            f"平台字幕轨格式不受支持（原文轨 {source_ext} / 中文轨 {zh_ext}）；"
            "仅支持 json3 / vtt / srt"
        )
    source_lower = source_key[: -len("-orig")] if source_key.endswith("-orig") else source_key
    # 地区变体（ko-KR / ja-JP）归一为语言码本身，供字幕合并/文本拼接用。
    source_lower = source_lower.split("-")[0].lower()
    return TrackChoice(
        source_key=source_key,
        source_entry=source_entry,
        source_ext=source_ext,
        source_lower=source_lower,
        zh_key=zh_key,
        zh_entry=zh_entry,
        zh_ext=zh_ext,
    )


def select_source_track(
    info: dict[str, Any], source_language: str = "auto"
) -> SourceTrackChoice:
    """v3.8：只选原文轨，不再要求视频存在 ``zh-Hans`` 轨。

    优先级：人工字幕 ``subtitles`` 优先于自动字幕 ``automatic_captions``
    （人工原文字幕无语音误听）；同一 bucket 内语言键匹配逻辑沿用
    :func:`_source_language_candidates`（支持 ``<lang>-orig``、``<lang>``、
    ``<lang>-*`` 地区变体如 ``ko-KR`` / ``ja-JP``，``source_lower`` 归一化为
    短语言码如 ``ko`` / ``ja``）。找不到时抛带可选轨与可执行建议的
    :class:`PlatformSubtitleError`。
    """
    if not isinstance(info, dict) or not info:
        raise PlatformSubtitleError("平台字幕轨缺失：yt-dlp 未返回视频信息")

    candidates = _source_language_candidates(info, source_language)
    # 人工原文字幕优先（整桶优先于一个自动轨键），避免语音误听混入原文。
    for bucket in ("subtitles", "automatic_captions"):
        for key in candidates:
            picked = _find_source_entry(info, key, bucket)
            if picked is not None:
                ext, entry = picked
                if ext not in _FORMAT_PREFERENCE:
                    raise PlatformSubtitleError(
                        f"平台字幕轨格式不受支持（原文轨 {key} 为 {ext}）；"
                        "仅支持 json3 / vtt / srt"
                    )
                lower = key[: -len("-orig")] if key.endswith("-orig") else key
                lower = lower.split("-")[0].lower()
                return SourceTrackChoice(
                    source_key=key,
                    source_entry=entry,
                    source_ext=ext,
                    source_lower=lower,
                    is_manual=(bucket == "subtitles"),
                )
    raise PlatformSubtitleError(
        "平台字幕轨缺失：未找到原文轨"
        f"（按 source_language={source_language!r} 查找）。"
        f"{_available_summary(info)}。"
        "请确认原片语种设置是否正确，或取消勾选「平台字幕」改用语音转写。"
    )


def clean_text(text: str) -> str:
    """清洗一条平台字幕文本：换行/连续空白折叠为单空格，去掉 ``>>`` 前缀。"""
    value = str(text or "").replace("\u00a0", " ")
    value = value.replace("\r", " ").replace("\n", " ")
    value = _WS_RE.sub(" ", value).strip()
    value = _SPEAKER_PREFIX_RE.sub("", value).strip()
    return value


def parse_json3(text: str) -> list[Cue]:
    """解析 YouTube json3 字幕（``events[].segs[].utf8``，毫秒时间戳）。"""
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PlatformSubtitleError(f"平台字幕 json3 解析失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise PlatformSubtitleError("平台字幕 json3 解析失败：顶层不是 JSON 对象")
    events = payload.get("events")
    if not isinstance(events, list):
        raise PlatformSubtitleError("平台字幕 json3 解析失败：缺少 events 列表")

    cues: list[Cue] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs")
        if not isinstance(segs, list) or not segs:
            continue
        raw = "".join(
            str(seg.get("utf8") or "") for seg in segs if isinstance(seg, dict)
        )
        body = clean_text(raw)
        if event.get("aAppend"):
            # 滚动补丁事件：只含空白的补丁（如纯 >> 标记）才跳过；带实词时
            # 拼接到上一条 cue，不能直接丢字。
            if body and cues:
                cues[-1].text = f"{cues[-1].text} {body}".strip()
                continue
            if not body or not cues:
                continue
        if not body:
            continue
        try:
            start_ms = float(event.get("tStartMs") or 0)
            dur_ms = float(event.get("dDurationMs") or 0)
        except (TypeError, ValueError):
            continue
        start = max(0.0, start_ms / 1000.0)
        end = start + dur_ms / 1000.0 if dur_ms > 0 else start
        cues.append(Cue(start=round(start, _TIME_ROUND), end=round(end, _TIME_ROUND), text=body))
    return cues


def _parse_time_token(token: str) -> float:
    """把 ``00:01:02.345`` / ``01:02,345`` / ``62.345`` 解析为秒。"""
    value = token.strip().replace(",", ".")
    parts = value.split(":")
    try:
        if len(parts) == 1:
            return float(parts[0])
        if len(parts) == 2:
            return float(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
    except ValueError:
        pass
    raise PlatformSubtitleError(f"平台字幕时间戳无法解析: {token!r}")


_TIMING_LINE_RE = re.compile(
    r"^\s*(?P<start>\d+(?::\d{1,2}:?)?\d{1,2}[.,]\d{3}|\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{3})?)\s*-->\s*"
    r"(?P<end>\d+(?::\d{1,2}:?)?\d{1,2}[.,]\d{3}|\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{3})?)"
)


def parse_vtt_like(text: str) -> list[Cue]:
    """解析 WebVTT / SRT 文本为 Cue 列表（块式，自动跳过 NOTE/STYLE 等块）。"""
    cues: list[Cue] = []
    prev_tail = ""
    # 按空行切块；兼容 CRLF。
    blocks = re.split(r"\r?\n\r?\n+", str(text or "").replace("\ufeff", ""))
    for block in blocks:
        lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        timing_index = -1
        match = None
        for idx, line in enumerate(lines):
            candidate = _TIMING_LINE_RE.match(line)
            if candidate:
                timing_index, match = idx, candidate
                break
        if match is None:
            continue
        try:
            start = _parse_time_token(match.group("start"))
            end = _parse_time_token(match.group("end"))
        except PlatformSubtitleError:
            continue
        # 时间行之后的都是文本（可能跨多行）：先剥 VTT 样式/时间标签，再
        # html.unescape 还原 &gt;&gt;、&amp; 等实体，最后清洗。顺序不能反，
        # 否则正文里字面量 &lt;音乐&gt; 会被当成标签删掉（v3.6.1 P2 遗留）。
        # 滚屏块若首行与上一块尾行相同，只保留新增行，避免同一句被重复上屏。
        tail_lines = lines[timing_index + 1 :] if timing_index + 1 < len(lines) else []
        rows: list[str] = []
        for line in tail_lines:
            stripped = _TAG_RE.sub("", line)
            rows.append(clean_text(html.unescape(stripped)))
        raw_tail = rows[-1] if rows else ""
        if rows and rows[0] and rows[0] == prev_tail:
            rows = rows[1:]
        body = " ".join(r for r in rows if r)
        if raw_tail:
            prev_tail = raw_tail
        if not body:
            continue
        cues.append(Cue(start=round(max(0.0, start), _TIME_ROUND), end=round(max(start, end), _TIME_ROUND), text=body))
    return cues


def parse_track_file(path: Path) -> list[Cue]:
    """按扩展名读取并解析一条已下载的字幕轨文件。"""
    suffix = path.suffix.lower()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlatformSubtitleError(f"平台字幕文件读取失败: {path} ({exc})") from exc
    if suffix == ".json3":
        return parse_json3(text)
    if suffix in (".vtt", ".srt"):
        return parse_vtt_like(text)
    raise PlatformSubtitleError(f"平台字幕轨格式不受支持: {path.name}")


def _join_source_text(left: str, right: str, language: str) -> str:
    """合并原文文本：韩语保留单空格，日语紧凑（ASCII 相邻时补空格）。"""
    left, right = left.strip(), right.strip()
    if not left:
        return right
    if not right:
        return left
    if language == "ja" and _has_kana(left + right):
        if _is_ascii_alnum(left[-1]) and _is_ascii_alnum(right[0]):
            return f"{left} {right}"
        return f"{left}{right}"
    return f"{left} {right}"


def _join_zh_text(left: str, right: str) -> str:
    """合并中文文本：中文直接相连，仅两侧均为 ASCII 字母数字时补空格。"""
    left, right = left.strip(), right.strip()
    if not left:
        return right
    if not right:
        return left
    if _is_ascii_alnum(left[-1]) and _is_ascii_alnum(right[0]):
        return f"{left} {right}"
    return f"{left}{right}"


def _has_kana(text: str) -> bool:
    return any("\u3040" <= ch <= "\u30ff" for ch in text)


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def normalize_cues(
    cues: list[Cue], *, language: str = "ko", duration: float | None = None
) -> list[Cue]:
    """把原始平台 cue 整形成可直接上屏的时间轴。

    1. 排序、丢弃空文本、起止夹到 ``[0, duration]``；
    2. 每条 ``end`` 封顶到下一条 ``start``（解决滚动字幕互相重叠）；
    3. 极短条（< 0.7s）并入下一条（末条并入上一条），文本同步合并；
    4. 丢弃起始时间已超出视频时长的条目。
    """
    source_lower = (language or "ko").strip().lower()

    def _join(left: str, right: str) -> str:
        if source_lower in ("zh", "zh-hans", "zh-hant", "zh-cn"):
            return _join_zh_text(left, right)
        return _join_source_text(left, right, source_lower)

    items: list[Cue] = []
    for cue in cues:
        body = clean_text(cue.text)
        if not body:
            continue
        start = round(max(0.0, float(cue.start)), _TIME_ROUND)
        end = round(max(start, float(cue.end)), _TIME_ROUND)
        if duration is not None and duration > 0:
            if start >= duration:
                continue
            end = min(end, duration)
        items.append(Cue(start=start, end=end, text=body))
    items.sort(key=lambda c: (c.start, c.end))

    # 同起点（几乎同时开口的重复/滚动条）：保留文本更长的一条。
    dedup: list[Cue] = []
    for cue in items:
        if dedup and abs(cue.start - dedup[-1].start) < 0.02:
            if len(cue.text) > len(dedup[-1].text):
                dedup[-1] = cue
            continue
        dedup.append(cue)

    # end 封顶到下一条 start，消除滚动重叠。
    for idx, cue in enumerate(dedup):
        if idx + 1 < len(dedup) and dedup[idx + 1].start > cue.start:
            cue.end = min(cue.end, round(dedup[idx + 1].start, _TIME_ROUND))
        if cue.end < cue.start + 0.05:
            # 起点相同或时长缺失：至少给 50ms，防止校验失败/闪屏。
            cue.end = round(cue.start + 0.05, _TIME_ROUND)
        if idx + 1 < len(dedup):
            # 不越过下一条的起点（除非下一条与自己同起点，已被去重消掉）。
            cue.end = min(cue.end, dedup[idx + 1].start) if dedup[idx + 1].start > cue.start else cue.end

    # 极短条并入邻居（优先下一条，末条并入上一条）。
    merged: list[Cue] = []
    for cue in dedup:
        merged.append(Cue(start=cue.start, end=cue.end, text=cue.text))
    guard = 0
    while len(merged) > 1 and guard < 10000:
        guard += 1
        short_idx = next(
            (i for i, c in enumerate(merged) if c.end - c.start < _SHORT_ITEM_SECONDS),
            None,
        )
        if short_idx is None:
            break
        cur = merged[short_idx]
        if short_idx + 1 < len(merged):
            nxt = merged[short_idx + 1]
            merged[short_idx : short_idx + 2] = [
                Cue(
                    start=cur.start,
                    end=max(cur.end, nxt.end),
                    text=_join(cur.text, nxt.text),
                )
            ]
        else:
            prev = merged[short_idx - 1]
            merged[short_idx - 1 : short_idx + 1] = [
                Cue(
                    start=prev.start,
                    end=max(prev.end, cur.end),
                    text=_join(prev.text, cur.text),
                )
            ]
    for cue in merged:
        cue.end = max(cue.end, round(cue.start + 0.05, _TIME_ROUND))
    return merged


def _lighten_zh_cues(
    cues: list[Cue], *, duration: float | None = None
) -> list[Cue]:
    """中文轨的轻量整形：只做清洗、排序、同起点去重与 end 封顶，不做 0.7s 合并。

    中文轨用于对齐到原文时间轴，若也做激进的短条合并，两边的合并边界会
    错开，导致一条原文对应多条中文时后半句被丢掉。所以这里保留中文自己的
    全部条目，仅消除滚动重叠。
    """
    items: list[Cue] = []
    for cue in cues:
        body = clean_text(cue.text)
        if not body:
            continue
        start = round(max(0.0, float(cue.start)), _TIME_ROUND)
        end = round(max(start, float(cue.end)), _TIME_ROUND)
        if duration is not None and duration > 0:
            if start >= duration:
                continue
            end = min(end, duration)
        items.append(Cue(start=start, end=end, text=body))
    items.sort(key=lambda c: (c.start, c.end))

    # 同起点（几乎同时开口的重复/滚动条）：保留文本更长的一条。
    dedup: list[Cue] = []
    for cue in items:
        if dedup and abs(cue.start - dedup[-1].start) < 0.02:
            if len(cue.text) > len(dedup[-1].text):
                dedup[-1] = cue
            continue
        dedup.append(cue)

    # end 封顶到下一条 start，消除滚动重叠。
    for idx, cue in enumerate(dedup):
        if idx + 1 < len(dedup) and dedup[idx + 1].start > cue.start:
            cue.end = min(cue.end, round(dedup[idx + 1].start, _TIME_ROUND))
        if cue.end < cue.start + 0.05:
            cue.end = round(cue.start + 0.05, _TIME_ROUND)
    return dedup


def _overlap_seconds(left: Cue, right: Cue) -> float:
    """两条 cue 的时间区间重叠时长（无重叠为 0）。"""
    return max(0.0, min(left.end, right.end) - max(left.start, right.start))


def _zh_gap_to_source(zh: Cue, source: Cue) -> float:
    """中文条到原文条的最近距离（无重叠时用来做容差内的就近归属）。"""
    if zh.end < source.start:
        return source.start - zh.end
    if zh.start > source.end:
        return zh.start - source.end
    return 0.0


def build_subtitles(
    source_cues: list[Cue],
    zh_cues: list[Cue],
    *,
    source_language: str = "auto",
    duration: float | None = None,
) -> list[SubtitleItem]:
    """原文轨 + 中文轨 → 对白的 SubtitleItem 列表（原文写 ``ko``，中文写 ``zh``）。

    原文轨为主轴（完整 ``normalize_cues``）；中文轨只做轻量整形（不合并短条，
    避免两边合并边界错开）。按**时间区间重叠时长**把每条中文 cue 分配到对应
    原文条目，无重叠时在 0.35s 容差内就近归属；同一条原文命中多条中文时按
    时间顺序用 ``_join_zh_text`` 拼接，不丢弃后半句译文。匹配不到中文的原文
    条目 ``zh`` 留空交给人工校对，绝不把错位译文硬凑上去。
    """
    src_lower = (source_language or "auto").strip().lower()
    if src_lower not in ("ko", "ja"):
        # 原文多为韩/日，也允许其它语言；合并时只对 ja 用紧凑规则。
        src_lower = "ko"
    source_norm = normalize_cues(source_cues, language=src_lower, duration=duration)
    zh_light = _lighten_zh_cues(zh_cues, duration=duration)
    if not source_norm:
        raise PlatformSubtitleError("平台字幕原文轨解析结果为空，无法继续")

    # 每条原文命中多条中文：按中文时间顺序收集（zh_light 已按 start 排序）。
    buckets: list[list[Cue]] = [[] for _ in source_norm]
    for z_cue in zh_light:
        best_idx = -1
        best_overlap = 0.0
        best_gap = _ALIGN_TOLERANCE_SECONDS + 1e-9
        for s_idx, s_cue in enumerate(source_norm):
            overlap = _overlap_seconds(z_cue, s_cue)
            if overlap > best_overlap + 1e-9:
                best_idx, best_overlap, best_gap = s_idx, overlap, 0.0
            elif overlap <= 0 and best_overlap <= 0:
                gap = _zh_gap_to_source(z_cue, s_cue)
                if gap < best_gap - 1e-9:
                    best_idx, best_gap = s_idx, gap
        if best_idx >= 0:
            buckets[best_idx].append(z_cue)

    items: list[SubtitleItem] = []
    for index, cue in enumerate(source_norm):
        zh_text = ""
        for z_cue in buckets[index]:
            zh_text = _join_zh_text(zh_text, z_cue.text) if zh_text else z_cue.text
        items.append(
            SubtitleItem(
                id=index,
                start=round(cue.start, _TIME_ROUND),
                end=round(cue.end, _TIME_ROUND),
                ko=cue.text,
                zh=zh_text,
            )
        )
    return items


def build_subtitles_from_files(
    source_path: Path,
    zh_path: Path,
    *,
    source_language: str = "auto",
    duration: float | None = None,
) -> list[SubtitleItem]:
    """读两条已下载的字幕轨文件并合并成双语 SubtitleItem 列表。"""
    source_cues = parse_track_file(Path(source_path))
    zh_cues = parse_track_file(Path(zh_path))
    return build_subtitles(
        source_cues, zh_cues, source_language=source_language, duration=duration
    )


def build_source_subtitles(
    source_cues: list[Cue],
    *,
    source_language: str = "auto",
    duration: float | None = None,
) -> list[SubtitleItem]:
    """v3.8：只把原文轨整形成 SubtitleItem（``ko`` 填原文、``zh`` 留空）。

    后续由百炼大模型精翻补齐 ``zh``。结果为空抛 :class:`PlatformSubtitleError`。
    """
    items_src = normalize_cues(source_cues, language=source_language, duration=duration)
    if not items_src:
        raise PlatformSubtitleError("平台字幕原文轨解析结果为空，无法继续")
    return [
        SubtitleItem(
            id=index,
            start=round(cue.start, _TIME_ROUND),
            end=round(cue.end, _TIME_ROUND),
            ko=cue.text,
            zh="",
        )
        for index, cue in enumerate(items_src)
    ]


def build_source_subtitles_from_file(
    source_path: Path,
    *,
    source_language: str = "auto",
    duration: float | None = None,
) -> list[SubtitleItem]:
    """v3.8：读一条已下载的原文轨文件并整形成 SubtitleItem 列表。"""
    source_cues = parse_track_file(Path(source_path))
    return build_source_subtitles(
        source_cues, source_language=source_language, duration=duration
    )


def remap_subtitles_after_trim(
    items: list[SubtitleItem], trim_start: float, trim_end: float
) -> list[SubtitleItem]:
    """把剪裁前时间轴上的平台字幕重映射到剪裁后的源片时间轴。

    ``start/end`` 单位秒，语义与 ``trim_plan.json`` 一致：保留
    ``[trim_start, trim_end]``；与原区间有交集的条目裁剪到新区间内，完全
    落在区间外的丢弃；id 重排为 0 起连续。
    """
    start = max(0.0, float(trim_start or 0.0))
    end = float(trim_end or 0.0)
    if end <= start:
        raise PlatformSubtitleError(f"剪裁区间非法: start={start} end={end}")
    out: list[SubtitleItem] = []
    for item in sorted(items, key=lambda row: (row.start, row.end)):
        s = max(float(item.start), start) - start
        e = min(float(item.end), end) - start
        if e <= 0 or s >= end - start:
            continue
        if e - s < 0.05:
            continue
        out.append(
            SubtitleItem(
                id=len(out),
                start=round(s, _TIME_ROUND),
                end=round(e, _TIME_ROUND),
                ko=item.ko,
                zh=item.zh,
            )
        )
    return out
