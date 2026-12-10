"""AI 解说混剪模式（``creation_mode == "narration"``）的导演规划与混剪执行器。

本模块被刻意拆成两半，便于离线单测：

- :class:`NarrationPlanner` —— **纯规划**：把「已译字幕 + 画面台账 + 剧情简报」
  交给百炼文本模型，产出 ``narration``（旁白概括段）与 ``original``（原声高光段）
  交替的分镜脚本；所有边界裁剪、重叠消解、空解说转原声、兜底策略都收敛在
  纯函数 :func:`normalize_segments` 里，不含任何 IO。
- :class:`NarrationAssembler` —— **纯执行**：用 FFmpeg 把分镜脚本拼成中间视频流
  ``narrated_source.mp4``，并按实际截取/倍速比例重算原片中文字幕时间轴
  （方案 A：「耳朵听解说大意 + 眼睛看原片详细中文字幕」）。

方案 A 的音画语义：

- ``narration`` 段：TTS 旁白 100% 音量 + 原片背景声压到 **15%**；画面时长
  严格对齐 TTS 音频时长（窗口不足则倍速，窗口过长则截取；极端不足时轻度放慢
  并用尾帧克隆补齐，保证画音绝对等长）。
- ``original`` 段：保留 100% 原声与画面节奏。

安全铁律：**API Key 绝不出现在日志、异常文本或任何返回体中**。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import httpx

from ..schemas import NarrationSegment, SourceLanguage, SubtitleItem

logger = logging.getLogger(__name__)

ProgressHook = Callable[[float, str], None]

DEFAULT_MODEL = "qwen-plus"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 3

# 服务级错误（429/5xx）的退避序列：1s → 2s → 4s。
_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)

# 模型输出夹带 markdown 围栏时剥离。
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")

# 分镜片段的最短时长：短于此的碎段一律丢弃（低于人眼/听感的有效片段阈值）。
MIN_SEGMENT_SECONDS = 0.8
# 字幕与窗口交集的最小长度：低于此视为「没有命中」。
MIN_SUBTITLE_OVERLAP = 0.05
# 旁白段允许的最大倍速（画面自然 brisk，不鬼畜）。
MAX_NARRATION_SPEED = 1.45
# 旁白段允许的最小倍速（轻度放慢）；低于此值改用尾帧克隆补齐。
MIN_NARRATION_SPEED = 0.8
# 单条旁白音频的时长上限（秒）。超过即判定为「时长被误判」（例如 WAV 头里
# 残留流式占位长度），宁可中止渲染也不能把画面 pad 成几十分钟的黑屏。
MAX_NARRATION_AUDIO_SECONDS = 600.0
# 原声背景声在旁白段里的音量比例（方案 A：保留现场氛围但不压过人声）。
NARRATION_BGM_VOLUME = 0.15
# 统一音频参数（与 renderer 一致）。
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_BITRATE = "192k"

# 规划提示词里最多带多少条字幕样本（避免 token 爆掉）。
MAX_PROMPT_SUBTITLES = 160
# 兜底分段（模型不可用时）每段覆盖的源片秒数。
FALLBACK_CHUNK_SECONDS = 20.0

_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)


class NarrationError(RuntimeError):
    """AI 解说混剪阶段的编程级异常（流水线据此把任务转 FAILED）。"""


# ---------------------------------------------------------------------------
# 纯函数区（可离线单测，无 IO）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NarrationWindow:
    """旁白段实际消费的源片窗口与倍速方案。

    ``start`` / ``end`` 是源片上的实际截取区间；``speed`` 是「源片 → 成片」的
    倍速比（>1 加快、<1 放慢）；``pad_duration`` 是视频尾部需要用克隆帧补齐的
    秒数（>0 表示画音原本不等长，已用尾帧补平）。
    """

    start: float
    end: float
    speed: float
    pad_duration: float = 0.0

    @property
    def source_duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def output_duration(self) -> float:
        return self.source_duration / self.speed if self.speed > 0 else 0.0


def normalize_segments(
    raw_segments: Iterable[dict[str, Any]], duration: float
) -> list[NarrationSegment]:
    """把模型产出的原始分镜归一化为合法、连续、单调的分镜列表。

    归一化规则（全部纯计算，可离线单测）：

    1. ``start`` 钳到 ``>= 0``，``end`` 钳到 ``<= duration``；
    2. 丢弃 ``end - start < 0.8s`` 的碎段；
    3. 消除相邻重叠：后段 ``start = max(start, prev.end)``，调整后仍不足
       0.8s 则整段丢弃；
    4. ``kind == "narration"`` 但解说词为空 → 自动转 ``original``；
    5. 结果为空 → 确定性兜底为 ``[original(0, duration)]``；
    6. 连续编号 ``id = 0, 1, 2, ...``。
    """
    total = max(0.0, float(duration))
    if total <= 0:
        # 总时长未知/为 0：没有任何可规划的时间轴，直接返回空列表。
        return []
    cleaned: list[dict[str, Any]] = []

    for raw in raw_segments or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "original").strip().lower()
        if kind not in ("narration", "original"):
            kind = "original"
        try:
            start = float(raw.get("start") or 0.0)
            end = float(raw.get("end") or 0.0)
        except (TypeError, ValueError):
            continue
        start = max(0.0, start)
        end = min(total, end) if total > 0 else end
        if end - start < MIN_SEGMENT_SECONDS:
            continue
        text = str(raw.get("narration_text") or "").strip()
        if kind == "narration" and not text:
            # 空解说词无法配音，降级为原声高光段。
            kind = "original"
        cleaned.append(
            {
                "kind": kind,
                "start": start,
                "end": end,
                "narration_text": text,
                "reason": str(raw.get("reason") or "").strip(),
            }
        )

    # 按起点排序后消解重叠。
    cleaned.sort(key=lambda seg: (seg["start"], seg["end"]))
    resolved: list[dict[str, Any]] = []
    previous_end = 0.0
    for seg in cleaned:
        if seg["start"] < previous_end:
            seg["start"] = previous_end
        if seg["end"] - seg["start"] < MIN_SEGMENT_SECONDS:
            continue
        resolved.append(seg)
        previous_end = seg["end"]

    if not resolved:
        # 兜底：整片原声，绝不卡死流水线。
        if total >= MIN_SEGMENT_SECONDS:
            resolved = [
                {
                    "kind": "original",
                    "start": 0.0,
                    "end": total,
                    "narration_text": "",
                    "reason": "模型未产出可用分镜，兜底保留全片原声",
                }
            ]
        else:
            return []

    return [
        NarrationSegment(
            id=index,
            kind=seg["kind"],
            start=round(seg["start"], 3),
            end=round(seg["end"], 3),
            narration_text=seg["narration_text"],
            reason=seg["reason"],
        )
        for index, seg in enumerate(resolved)
    ]


def compute_narration_window(
    seg_start: float,
    seg_end: float,
    tts_dur: float,
    subtitles: list[SubtitleItem],
    max_speed: float = MAX_NARRATION_SPEED,
    min_speed: float = MIN_NARRATION_SPEED,
) -> NarrationWindow:
    """计算旁白段实际消费的源片窗口与倍速（纯函数）。

    - 源片区间比 TTS 长：最多取 ``tts_dur * max_speed`` 的连续窗口，
      ``speed = window_len / tts_dur`` 落在 ``[1.0, max_speed]``；窗口位置
      优先覆盖该区间内**第一条或最密集**的原片字幕，保证开头手动加的片名与
      核心台词不会被裁掉。
    - 源片区间比 TTS 短：保留整段，必要时轻度放慢至 ``min_speed``；仍不够
      则由 ``pad_duration`` 指示用尾帧克隆补齐，保证画音绝对等长。
    """
    start = max(0.0, float(seg_start))
    end = max(start, float(seg_end))
    if tts_dur > MAX_NARRATION_AUDIO_SECONDS:
        # 防线：时长被严重高估（历史上是 WAV 流式占位头导致 6 秒读成 44739 秒），
        # 一旦放行会把画面 pad 成十几小时的黑屏，必须在这里直接中止。
        raise NarrationError(
            f"旁白音频时长异常（{tts_dur:.1f}s 超过 "
            f"{MAX_NARRATION_AUDIO_SECONDS:.0f}s 上限），疑似时长被误判；"
            "已中止渲染以避免生成超长片段"
        )
    if tts_dur <= 0:
        raise NarrationError("旁白音频无法解析出有效时长（<= 0s），已中止渲染")
    tts = max(0.001, float(tts_dur))
    src_dur = end - start
    if src_dur <= 0:
        return NarrationWindow(start=start, end=start, speed=1.0, pad_duration=tts)

    if src_dur > tts:
        window_len = min(src_dur, tts * max_speed)
        speed = window_len / tts  # ∈ (1.0, max_speed]
        window_start = _pick_window_start(start, end, window_len, subtitles)
        window_end = min(end, window_start + window_len)
        # 边界回退：窗口被 end 截断后长度变化，重新计算倍速保证等长。
        actual_len = window_end - window_start
        if actual_len < window_len - 1e-6:
            speed = max(1.0, actual_len / tts)
        return NarrationWindow(
            start=round(window_start, 3),
            end=round(window_end, 3),
            speed=round(speed, 6),
            pad_duration=0.0,
        )

    # 源片比 TTS 短：整段保留，必要时放慢。
    speed = src_dur / tts
    if speed < min_speed:
        speed = min_speed
    pad = max(0.0, tts - src_dur / speed)
    return NarrationWindow(
        start=round(start, 3),
        end=round(end, 3),
        speed=round(speed, 6),
        pad_duration=round(pad, 3),
    )


def _pick_window_start(
    seg_start: float,
    seg_end: float,
    window_len: float,
    subtitles: list[SubtitleItem],
) -> float:
    """在 ``[seg_start, seg_end]`` 内挑选窗口起点：优先覆盖字幕最密集处。"""
    span = max(0.0, seg_end - seg_start)
    if span <= window_len:
        return seg_start

    candidates = [
        sub
        for sub in subtitles
        if sub.end > seg_start and sub.start < seg_end
    ]
    if not candidates:
        # 没有字幕可依：窗口贴住区间开头，保证故事从第一句讲起。
        return seg_start

    best_start = seg_start
    best_key = (-1, -1.0)
    for sub in candidates:
        proposed = min(max(sub.start - 0.3, seg_start), seg_end - window_len)
        covered = sum(
            1 for other in candidates if proposed <= other.start and other.end <= proposed + window_len
        )
        # 先比覆盖条数，再比起点更早（保留剧情顺序）。
        key = (covered, -proposed)
        if key > best_key:
            best_key = key
            best_start = proposed
    return max(seg_start, min(best_start, seg_end - window_len))


def remap_subtitles_for_segments(
    subtitles: list[SubtitleItem],
    timeline_mappings: list[dict[str, float]],
) -> list[SubtitleItem]:
    """按方案 A 的实际截取/倍速比例重算原片中文字幕时间轴（纯函数）。

    每个 mapping 描述一段剪辑输出：

    - ``src_start`` / ``src_end``：本段实际消费的源片区间；
    - ``out_start``：本段在最终拼接片中的输出起点；
    - ``speed``：源片到成片的倍速比。

    命中判定：字幕区间与源片区间交集长度 ``>= 0.05s`` 即视为命中；命中后
    ``new_start = out_start + (max(sub.start, src_start) - src_start) / speed``，
    ``new_end = out_start + (min(sub.end, src_end) - src_start) / speed``。
    结果按 ``new_start`` 排序并重新连续编号 ``id = 0, 1, 2, ...``。
    """
    remapped: list[SubtitleItem] = []
    for sub in subtitles:
        for mapping in timeline_mappings:
            src_start = float(mapping.get("src_start", 0.0))
            src_end = float(mapping.get("src_end", 0.0))
            out_start = float(mapping.get("out_start", 0.0))
            speed = float(mapping.get("speed", 1.0)) or 1.0
            overlap = min(sub.end, src_end) - max(sub.start, src_start)
            if overlap < MIN_SUBTITLE_OVERLAP:
                continue
            new_start = round(
                out_start + (max(sub.start, src_start) - src_start) / speed, 3
            )
            new_end = round(
                out_start + (min(sub.end, src_end) - src_start) / speed, 3
            )
            if new_end <= new_start:
                continue
            remapped.append(
                SubtitleItem(
                    id=len(remapped),
                    start=new_start,
                    end=new_end,
                    ko=sub.ko,
                    zh=sub.zh,
                )
            )

    remapped.sort(key=lambda item: (item.start, item.end))
    return [
        SubtitleItem(
            id=index,
            start=item.start,
            end=item.end,
            ko=item.ko,
            zh=item.zh,
        )
        for index, item in enumerate(remapped)
    ]


def build_fallback_segments(
    subtitles: list[SubtitleItem], duration: float
) -> list[NarrationSegment]:
    """模型不可用时的确定性兜底分镜：按字幕时间轴切出原声高光段。"""
    total = max(0.0, float(duration))
    if total <= 0:
        return []
    bounds: list[float] = [0.0]
    for sub in subtitles:
        for point in (sub.start, sub.end):
            if 0.0 < point < total:
                bounds.append(round(point, 3))
    bounds.append(total)
    bounds = sorted(set(bounds))

    segments: list[dict[str, Any]] = []
    for index in range(len(bounds) - 1):
        start = bounds[index]
        end = bounds[index + 1]
        if end - start < MIN_SEGMENT_SECONDS:
            continue
        segments.append(
            {
                "kind": "original",
                "start": start,
                "end": end,
                "narration_text": "",
                "reason": "兜底原声段",
            }
        )
    return normalize_segments(segments, total)


# ---------------------------------------------------------------------------
# 规划器
# ---------------------------------------------------------------------------


class NarrationPlanner:
    """AI 导演：把已译字幕与画面台账编排成旁白/原声交替的分镜脚本。"""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        request_timeout: float | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.api_key = (
            api_key
            or os.environ.get("DASHSCOPE_API_KEY")
            or os.environ.get("KCLIP_LLM_API_KEY")
            or ""
        ).strip()
        self.base_url = (
            base_url
            or os.environ.get("DASHSCOPE_BASE_URL")
            or os.environ.get("KCLIP_LLM_BASE_URL")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        self.model = (
            model
            or os.environ.get("KCLIP_LLM_TEXT_MODEL")
            or os.environ.get("KCLIP_LLM_MODEL")
            or DEFAULT_MODEL
        ).strip() or DEFAULT_MODEL
        if request_timeout is not None:
            self.request_timeout = float(request_timeout)
        else:
            self.request_timeout = _float_env("KCLIP_LLM_TIMEOUT", DEFAULT_TIMEOUT)
        self.max_retries = max(0, int(max_retries))
        self.last_error: str = ""

    # ---- 对外能力 ---------------------------------------------------------

    async def plan(
        self,
        subtitles: list[SubtitleItem],
        duration: float,
        show_brief: str = "",
        scene_notes: list[dict[str, Any]] | None = None,
        source_language: SourceLanguage = "ko",
    ) -> list[NarrationSegment]:
        """生成分镜脚本；模型不可用时**不抛错**，返回确定性兜底分镜。"""
        total = max(0.0, float(duration))
        if total <= 0:
            return []
        if not self.api_key:
            self.last_error = "未配置阿里云百炼 API Key"
            logger.warning("解说规划跳过：未配置百炼 API Key，使用兜底分镜")
            return build_fallback_segments(subtitles, total)

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self._system_prompt(source_language)},
                {
                    "role": "user",
                    "content": self._user_prompt(
                        subtitles, total, show_brief, scene_notes or []
                    ),
                },
            ],
            "temperature": 0.6,
            "response_format": {"type": "json_object"},
        }
        try:
            raw = await self._request_chat(payload)
            parsed = self._parse_json_object(raw)
            segments = parsed.get("segments")
            if not isinstance(segments, list):
                raise ValueError("模型输出缺少 segments 数组")
            normalized = normalize_segments(segments, total)
            if normalized:
                return normalized
            self.last_error = "模型输出未产出可用分镜"
        except Exception as exc:  # noqa: BLE001 - 规划失败必须降级而不是卡死流水线
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("解说规划失败（%s），使用兜底分镜", self.last_error)

        fallback = build_fallback_segments(subtitles, total)
        if not fallback:
            fallback = normalize_segments(
                [
                    {
                        "kind": "original",
                        "start": 0.0,
                        "end": total,
                        "narration_text": "",
                        "reason": "兜底保留全片原声",
                    }
                ],
                total,
            )
        return fallback

    # ---- 提示词 -----------------------------------------------------------

    @staticmethod
    def _system_prompt(source_language: SourceLanguage) -> str:
        script = {"ko": "韩语", "ja": "日语"}.get(source_language, "原片语言")
        # 注意：这里用拼接而不是 str.format —— 提示词里含 JSON 花括号示例，
        # 交给 format 会被当成占位符直接抛 KeyError。
        return (
            "你是一位综艺短视频的 AI 导演，负责把一集" + script + "综艺素材剪成"
            "「AI 解说 + 原声高光」交替的快节奏混剪脚本。\n"
            "规则：\n"
            "1. 必须覆盖整集的主线剧情，包括开头的片名/铺垫与后续主要笑点；\n"
            "2. segments 里只允许两种 kind：narration（旁白概括）与 original（原声高光），"
            "两者必须交替出现，不能连续两个同类型；\n"
            "3. narration 段每段建议覆盖 10~35 秒源片，解说词 18~55 字，"
            "口语化、有网感、不用书面语，TTS 念出来约 4~12 秒；\n"
            "4. original 段每段 4~18 秒，挑爆笑接梗、高能情绪、反转台词处保留演员原声；\n"
            "5. 时间必须严格单调递增、不重叠、不超出总时长；\n"
            "6. 成片总时长控制在原片的 40%~75%，节奏紧凑但不丢主线；\n"
            "7. 只输出 JSON，形如 "
            '{"segments":[{"kind":"narration|original","start":0.0,"end":12.5,'
            '"narration_text":"中文解说词","reason":"选段看点"}]}，'
            "不要输出任何解释文字。"
        )

    @staticmethod
    def _user_prompt(
        subtitles: list[SubtitleItem],
        duration: float,
        show_brief: str,
        scene_notes: list[dict[str, Any]],
    ) -> str:
        lines: list[str] = []
        lines.append(f"整集总时长：{duration:.1f} 秒")
        if show_brief.strip():
            lines.append(f"\n【剧情背景】\n{show_brief.strip()}")
        if scene_notes:
            lines.append("\n【画面台账】")
            for note in scene_notes[:40]:
                if not isinstance(note, dict):
                    continue
                start = note.get("start")
                end = note.get("end")
                text = str(note.get("note") or "").strip()
                if not text:
                    continue
                try:
                    lines.append(f"- {float(start):.1f}~{float(end):.1f}s：{text}")
                except (TypeError, ValueError):
                    lines.append(f"- {text}")
        sampled = subtitles[:MAX_PROMPT_SUBTITLES]
        lines.append("\n【已译字幕（原文 / 中文）】")
        for sub in sampled:
            lines.append(f"{sub.start:.1f}-{sub.end:.1f} | {sub.ko} | {sub.zh}")
        if len(subtitles) > len(sampled):
            lines.append(f"（其余 {len(subtitles) - len(sampled)} 条已省略）")
        lines.append("\n请按 system 规则输出 JSON。")
        return "\n".join(lines)

    # ---- 百炼 HTTP 适配 --------------------------------------------------

    async def _request_chat(self, payload: dict[str, Any]) -> str:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = dict(payload)
        attempt = 0
        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            while True:
                try:
                    resp = await client.post(url, json=body, headers=headers)
                except httpx.HTTPError as exc:
                    if attempt >= self.max_retries:
                        raise NarrationError(
                            f"访问阿里云百炼失败（{type(exc).__name__}）："
                            f"{self._scrub(str(exc))}；base_url={self.base_url!r}"
                        ) from exc
                    await asyncio.sleep(
                        _RETRY_BACKOFF_SECONDS[
                            min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                        ]
                    )
                    attempt += 1
                    continue

                status = resp.status_code
                text = resp.text or ""
                if status == 200:
                    return self._extract_content(text)
                if status in (401, 403):
                    raise NarrationError(
                        f"阿里云百炼返回 HTTP {status}：请检查 DASHSCOPE_API_KEY 是否有效"
                    )
                if status == 404:
                    if "model_not_found" in text.lower():
                        raise NarrationError(
                            f"阿里云百炼返回 HTTP 404：当前业务空间未开通模型 "
                            f"{body.get('model')!r}，请检查 KCLIP_LLM_TEXT_MODEL。"
                        )
                    raise NarrationError(
                        f"阿里云百炼返回 HTTP 404：base_url={self.base_url!r} 可能有误"
                    )
                if status == 429 or status >= 500:
                    if attempt >= self.max_retries:
                        raise NarrationError(
                            f"阿里云百炼服务暂时不可用（HTTP {status}），已重试 "
                            f"{self.max_retries} 次"
                        )
                    delay = _RETRY_BACKOFF_SECONDS[
                        min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                    ]
                    logger.warning("百炼返回 HTTP %s，%.1fs 后重试", status, delay)
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
                raise NarrationError(
                    f"阿里云百炼返回 HTTP {status}：{self._scrub(text)[:300]}"
                )

    @staticmethod
    def _extract_content(body_text: str) -> str:
        try:
            body = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"百炼响应不是合法 JSON: {exc}") from exc
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("百炼响应缺少 choices")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise ValueError("百炼返回空 content")
        return content

    @staticmethod
    def _parse_json_object(raw: str) -> dict[str, Any]:
        text = _FENCE_RE.sub("", raw.strip()).strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                raise
            parsed = json.loads(text[start : end + 1])
        if not isinstance(parsed, dict):
            raise ValueError("模型输出不是 JSON 对象")
        return parsed

    def _scrub(self, text: str) -> str:
        if not self.api_key:
            return text
        return text.replace(self.api_key, "***")


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------


@dataclass
class SegmentPlan:
    """单个分镜片段的执行计划（规划结果 → FFmpeg 参数）。"""

    segment: NarrationSegment
    src_start: float
    src_end: float
    out_start: float
    speed: float
    output_duration: float
    tts_path: Path | None = None
    pad_duration: float = 0.0


@dataclass
class AssembleResult:
    """混剪结果。"""

    video_path: Path
    subtitles: list[SubtitleItem] = field(default_factory=list)
    duration: float = 0.0
    segments: list[SegmentPlan] = field(default_factory=list)


class NarrationAssembler:
    """用 FFmpeg 把分镜脚本拼成中间视频流，并重算字幕时间轴。"""

    def __init__(
        self,
        ffmpeg_bin: str | None = None,
        ffprobe_bin: str | None = None,
    ) -> None:
        self._ffmpeg_bin = ffmpeg_bin or os.environ.get("KCLIP_FFMPEG") or None
        self._ffprobe_bin = ffprobe_bin or None
        self._resolved_ffmpeg: str | None = None
        self._resolved_ffprobe: str | None = None
        self._encoder: str | None = None

    # ---- 对外能力 ---------------------------------------------------------

    async def assemble(
        self,
        source_path: Path,
        segments: list[NarrationSegment],
        subtitles: list[SubtitleItem],
        output_path: Path,
        tts_paths: dict[int, Path] | None = None,
        *,
        temp_dir: Path | None = None,
        on_progress: ProgressHook | None = None,
    ) -> AssembleResult:
        """拼出中间视频流，返回 ``(视频路径, 重映射字幕, 实际总时长)``。"""
        source_path = Path(source_path)
        output_path = Path(output_path)
        if not source_path.is_file():
            raise NarrationError(f"源视频不存在: {source_path}")
        if not segments:
            raise NarrationError("解说分镜为空，无法混剪")

        ffmpeg = self._require_ffmpeg()
        ffprobe = self._require_ffprobe(ffmpeg)
        encoder = await self._select_encoder(ffmpeg)
        width, height, fps, has_audio = await self._probe_source(
            source_path, ffprobe
        )

        tts_paths = {int(k): Path(v) for k, v in (tts_paths or {}).items()}
        work = Path(temp_dir) if temp_dir is not None else output_path.parent
        work.mkdir(parents=True, exist_ok=True)
        pieces_dir = work / "_narrated_pieces"
        pieces_dir.mkdir(parents=True, exist_ok=True)

        plans: list[SegmentPlan] = []
        out_cursor = 0.0
        try:
            for index, segment in enumerate(segments):
                seg_base = 5.0 + 70.0 * index / len(segments)
                seg_span = 70.0 / len(segments)
                if on_progress:
                    on_progress(
                        seg_base, f"正在混剪片段 {index + 1}/{len(segments)}"
                    )

                def _piece_progress(
                    frac: float,
                    _base: float = seg_base,
                    _span: float = seg_span,
                    _idx: int = index,
                    _total: int = len(segments),
                ) -> None:
                    """把单段内的 ffmpeg 进度折算进整体百分比。"""
                    if not on_progress:
                        return
                    ratio = max(0.0, min(1.0, float(frac)))
                    on_progress(
                        min(100.0, _base + _span * ratio),
                        f"正在混剪片段 {_idx + 1}/{_total}",
                    )
                tts_path = tts_paths.get(segment.id)
                if segment.kind == "narration":
                    if tts_path is None or not tts_path.is_file():
                        # 旁白段缺 TTS 音频：降级为原声段，绝不卡死流水线。
                        logger.warning(
                            "旁白段 %s 缺少 TTS 音频，降级为原声段", segment.id
                        )
                        plan = SegmentPlan(
                            segment=segment,
                            src_start=segment.start,
                            src_end=segment.end,
                            out_start=out_cursor,
                            speed=1.0,
                            output_duration=segment.end - segment.start,
                        )
                    else:
                        tts_dur = await self._wav_duration(tts_path)
                        window = compute_narration_window(
                            segment.start,
                            segment.end,
                            tts_dur,
                            subtitles,
                        )
                        plan = SegmentPlan(
                            segment=segment,
                            src_start=window.start,
                            src_end=window.end,
                            out_start=out_cursor,
                            speed=window.speed,
                            output_duration=tts_dur,
                            tts_path=tts_path,
                            pad_duration=window.pad_duration,
                        )
                else:
                    plan = SegmentPlan(
                        segment=segment,
                        src_start=segment.start,
                        src_end=segment.end,
                        out_start=out_cursor,
                        speed=1.0,
                        output_duration=segment.end - segment.start,
                    )

                piece = pieces_dir / f"piece_{index:04d}.mp4"
                await self._render_piece(
                    ffmpeg=ffmpeg,
                    source_path=source_path,
                    plan=plan,
                    piece_path=piece,
                    width=width,
                    height=height,
                    fps=fps,
                    has_audio=has_audio,
                    encoder=encoder,
                    on_progress=_piece_progress,
                )
                plans.append(plan)
                out_cursor += plan.output_duration

            if on_progress:
                on_progress(80.0, "正在拼接混剪片段")
            await self._concat(
                ffmpeg=ffmpeg,
                pieces=[pieces_dir / f"piece_{i:04d}.mp4" for i in range(len(plans))],
                output_path=output_path,
            )
        finally:
            shutil.rmtree(pieces_dir, ignore_errors=True)

        remapped = remap_subtitles_for_segments(
            subtitles,
            [
                {
                    "src_start": plan.src_start,
                    "src_end": plan.src_end,
                    "out_start": plan.out_start,
                    "speed": plan.speed,
                }
                for plan in plans
            ],
        )
        if on_progress:
            on_progress(90.0, "混剪完成")
        return AssembleResult(
            video_path=output_path,
            subtitles=remapped,
            duration=out_cursor,
            segments=plans,
        )

    # ---- FFmpeg 分段渲染 --------------------------------------------------

    async def _render_piece(
        self,
        *,
        ffmpeg: str,
        source_path: Path,
        plan: SegmentPlan,
        piece_path: Path,
        width: int,
        height: int,
        fps: float,
        has_audio: bool,
        encoder: str,
        on_progress: Callable[[float], None] | None = None,
    ) -> None:
        """把单个分镜渲染成统一参数的中间片段（供 concat 复制拼接）。"""
        src_duration = max(0.01, plan.src_end - plan.src_start)
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
        cmd += ["-ss", f"{plan.src_start:.3f}", "-t", f"{src_duration:.3f}"]
        cmd += ["-i", str(source_path)]
        is_narration = plan.tts_path is not None and plan.segment.kind == "narration"
        if is_narration:
            cmd += ["-i", str(plan.tts_path)]

        video_filters = [
            f"scale={width}:{height}",
            "setsar=1",
            f"fps={fps}",
            "format=yuv420p",
        ]
        if plan.speed != 1.0:
            video_filters.insert(0, f"setpts=PTS/{plan.speed:.6f}")
        if plan.pad_duration > 0:
            # 尾帧克隆补齐，保证画音绝对等长。
            video_filters.append(
                f"tpad=stop_mode=clone:stop_duration={plan.pad_duration:.3f}"
            )
        graph = "[" + "0:v]" + ",".join(video_filters) + "[vout]"

        if is_narration:
            # TTS 旁白为主，原片背景声压到 15%。
            audio_filters = [
                f"[1:a]aresample={AUDIO_SAMPLE_RATE},"
                f"aformat=channel_layouts=stereo[tts]",
            ]
            if has_audio:
                audio_filters.append(
                    f"[0:a]atempo={plan.speed:.6f},aresample={AUDIO_SAMPLE_RATE},"
                    f"aformat=channel_layouts=stereo,volume={NARRATION_BGM_VOLUME}[bg]"
                )
            else:
                audio_filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate={AUDIO_SAMPLE_RATE},"
                    f"atrim=0:{src_duration:.3f},asetpts=N/SR/TB[bg]"
                )
            # amix 的 duration=first 取**第一个输入**的时长，因此 TTS 放前面，
            # 保证混音时长就是 TTS 时长（不会被更短的原声轨截断）。
            audio_filters.append(
                "[tts][bg]amix=inputs=2:duration=first:normalize=0[aout]"
            )
            graph += ";" + ";".join(audio_filters)
            output_duration = plan.output_duration
        else:
            audio_filters = []
            if has_audio:
                audio_filters.append(
                    f"[0:a]aresample={AUDIO_SAMPLE_RATE},"
                    f"aformat=channel_layouts=stereo[aout]"
                )
            else:
                audio_filters.append(
                    f"anullsrc=channel_layout=stereo:sample_rate={AUDIO_SAMPLE_RATE},"
                    f"atrim=0:{src_duration:.3f},asetpts=N/SR/TB[aout]"
                )
            graph += ";" + ";".join(audio_filters)
            output_duration = plan.output_duration

        cmd += [
            "-filter_complex", graph,
            "-map", "[vout]", "-map", "[aout]",
            "-t", f"{output_duration:.3f}",
            "-c:v", encoder, *_encoder_args(encoder),
            "-c:a", "aac", "-b:a", AUDIO_BITRATE,
            "-ar", str(AUDIO_SAMPLE_RATE), "-ac", str(AUDIO_CHANNELS),
            "-movflags", "+faststart",
            # 段内进度：让前端进度条在一段几十秒的混剪里也能持续走动
            "-progress", "pipe:1", "-nostats",
            str(piece_path),
        ]
        await self._run_with_progress(
            cmd,
            total_seconds=output_duration,
            on_progress=on_progress,
        )
        if not piece_path.is_file() or piece_path.stat().st_size == 0:
            raise NarrationError(f"片段渲染失败: {piece_path}")

    async def _concat(
        self, *, ffmpeg: str, pieces: list[Path], output_path: Path
    ) -> None:
        """用 concat demuxer 复制拼接中间片段（参数已统一，可秒级完成）。"""
        listing = output_path.parent / f".{output_path.stem}_concat.txt"
        listing.write_text(
            "".join(f"file '{piece.resolve()}'\n" for piece in pieces),
            encoding="utf-8",
        )
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0",
            "-i", str(listing),
            "-c", "copy",
            "-movflags", "+faststart",
            str(output_path),
        ]
        try:
            await self._run(cmd)
        finally:
            listing.unlink(missing_ok=True)
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise NarrationError(f"混剪拼接失败: {output_path}")

    # ---- 工具 ------------------------------------------------------------

    async def _run(self, cmd: list[str]) -> tuple[str, str]:
        proc = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            tail = (proc.stderr or "")[-1200:]
            raise NarrationError(
                f"ffmpeg 执行失败（退出码 {proc.returncode}）：{tail}"
            )
        return proc.stdout or "", proc.stderr or ""

    async def _run_with_progress(
        self,
        cmd: list[str],
        *,
        total_seconds: float,
        on_progress: Callable[[float], None] | None = None,
    ) -> tuple[str, str]:
        """执行带 ``-progress pipe:1`` 的 ffmpeg，并回报段内进度（0..1）。

        与 :meth:`_run` 的差别只有两点：改用子进程管道读 ``out_time_us``，
        以及把进度回调出去。失败时的异常形态与 :meth:`_run` 保持一致。
        """
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        last_reported = -1.0

        async def _read_progress() -> None:
            nonlocal last_reported
            if proc.stdout is None:
                return
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "ignore").strip()
                if "=" not in text:
                    continue
                key, _, value = text.partition("=")
                # out_time_us / out_time_ms 都是微秒（ffmpeg 的 out_time_ms
                # 名不副实，单位同样是微秒）。
                if key not in ("out_time_us", "out_time_ms"):
                    continue
                try:
                    micros = int(value)
                except ValueError:
                    continue
                if total_seconds <= 0:
                    continue
                ratio = max(0.0, min(1.0, micros / 1_000_000.0 / total_seconds))
                if on_progress is None or ratio - last_reported < 0.01:
                    continue
                last_reported = ratio
                on_progress(ratio)

        reader = asyncio.create_task(_read_progress())
        stderr_bytes = b""
        if proc.stderr is not None:
            stderr_bytes = await proc.stderr.read()
        await reader
        returncode = await proc.wait()
        stderr_text = stderr_bytes.decode("utf-8", "ignore")
        if returncode != 0:
            tail = stderr_text[-1200:]
            raise NarrationError(
                f"ffmpeg 执行失败（退出码 {returncode}）：{tail}"
            )
        return "", stderr_text

    async def _wav_duration(self, path: Path) -> float:
        """读取 WAV 时长。

        走 :mod:`app.workers.wav_probe` 的可信口径（只信文件实际字节数，不信
        WAV 头里的占位长度），避免流式 WAV 被读成几小时。
        """
        from .wav_probe import probe_wav_duration

        return probe_wav_duration(path) or 0.0

    def _require_ffmpeg(self) -> str:
        if self._resolved_ffmpeg:
            return self._resolved_ffmpeg
        candidate = self._ffmpeg_bin
        if not candidate:
            found = shutil.which("ffmpeg")
            candidate = found or next(
                (p for p in _FFMPEG_CANDIDATE_PATHS if Path(p).exists()), None
            )
        if not candidate:
            raise NarrationError("未找到 ffmpeg，无法执行混剪")
        self._resolved_ffmpeg = candidate
        return candidate

    def _require_ffprobe(self, ffmpeg: str) -> str:
        if self._resolved_ffprobe:
            return self._resolved_ffprobe
        if self._ffprobe_bin:
            self._resolved_ffprobe = self._ffprobe_bin
            return self._resolved_ffprobe
        sibling = Path(ffmpeg).with_name("ffprobe")
        if sibling.is_file() and os.access(sibling, os.X_OK):
            self._resolved_ffprobe = str(sibling)
        else:
            found = shutil.which("ffprobe")
            if not found:
                raise NarrationError("未找到 ffprobe，无法探测源视频参数")
            self._resolved_ffprobe = found
        return self._resolved_ffprobe

    async def _select_encoder(self, ffmpeg: str) -> str:
        if self._encoder is not None:
            return self._encoder
        stdout, _ = await self._run([ffmpeg, "-hide_banner", "-encoders"])
        if "h264_videotoolbox" in stdout:
            self._encoder = "h264_videotoolbox"
        else:
            self._encoder = "libx264"
            logger.warning("h264_videotoolbox 不可用，回退 libx264 软编")
        return self._encoder

    async def _probe_source(
        self, source_path: Path, ffprobe: str
    ) -> tuple[int, int, float, bool]:
        """返回 ``(宽, 高, 帧率, 是否有音轨)``。"""
        cmd = [
            ffprobe, "-v", "error", "-print_format", "json",
            "-show_streams", str(source_path),
        ]
        stdout, _ = await self._run(cmd)
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise NarrationError(f"ffprobe 输出无法解析为 JSON: {exc}") from exc
        streams = payload.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video is None:
            raise NarrationError(f"源视频不含视频流: {source_path}")
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        if width <= 0 or height <= 0:
            raise NarrationError(f"源视频分辨率异常: {width}x{height}")
        fps = _parse_fps(video.get("avg_frame_rate") or video.get("r_frame_rate"))
        return width, height, (fps if fps > 0 else 30.0), has_audio


def _encoder_args(encoder: str) -> list[str]:
    """编码器参数：硬件编码用 ``-q:v 68``，软编用 CRF 兜底。"""
    if encoder == "h264_videotoolbox":
        return ["-q:v", "68", "-b:v", "0"]
    return ["-preset", "veryfast", "-crf", "20"]


def _parse_fps(raw: object) -> float:
    if not isinstance(raw, str) or "/" not in raw:
        try:
            return float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0
    num, _, den = raw.partition("/")
    try:
        numerator = float(num)
        denominator = float(den)
    except ValueError:
        return 0.0
    if denominator <= 0:
        return 0.0
    return numerator / denominator


def _float_env(key: str, default: float) -> float:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default
