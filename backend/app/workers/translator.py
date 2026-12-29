"""字幕本土化翻译阶段（Stage: TRANSLATING）——阿里云百炼（DashScope）看图精翻。

本模块**不依赖任何本地 LLM 服务**：原先的 Ollama（``localhost:11434``）链路
已被彻底移除，改走阿里云百炼的 OpenAI 兼容端点 ``/chat/completions``。

两遍翻译架构：

- **Pass 1（看片全局摘要，视觉模型 ``qwen3-vl-flash``）**
  本地用 ffmpeg 从代理片/源片均匀抽取至多 20 张低分辨率关键帧（短边 360px），
  连同 yt-dlp 采集的标题/简介/标签与抽样字幕一起送给百炼，产出三件套：
  ``show_brief``（剧情背景简报）、``auto_glossary``（自动术语表）、
  ``scene_notes``（时间段画面/花字台账）。关键帧目录在 ``finally`` 中整体清理。
  模型不支持图片输入时自动降级为纯文本摘要，不卡死流水线。

- **Pass 2（带上下文精翻，纯文本模型）**
  每批 25 条，用户提示词携带：与本批时间区间重叠的画面台账、前 5 句已译对照
  （仅供参考）、本批待译字幕、后 3 句原文预读（仅供理解断句与反转语气），
  构成「前 5 后 3」双向滑窗，显著改善跨句断裂与语体不一致。

语种支持（v3.0）：``ko`` 韩语 / ``ja`` 日语 / ``auto`` 自动检测。语种只影响
**提示词措辞**（该语种怎么称呼、术语表怎么描述），翻译目标恒为简体中文。

安全铁律：**API Key 绝不出现在日志、异常文本或任何返回体中**；异常信息里的
密钥一律经 :meth:`SubtitleTranslator._scrub` 脱敏。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from ..env import env_flag
from ..schemas import CreationMode, PublishMeta, SourceLanguage, SubtitleItem

logger = logging.getLogger(__name__)

# 同步进度回调：percent 为 0-100，message 为阶段说明，语义同 downloader/asr。
ProgressHook = Callable[[float, str], None]

DEFAULT_MODEL = "qwen3-vl-flash"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_BATCH_SIZE = 25
DEFAULT_CONTEXT_SIZE = 5
DEFAULT_LOOKAHEAD_SIZE = 3
DEFAULT_TIMEOUT = 120.0

# 关键帧抽取参数：至多 36 张，短边 720px，JPEG 质量 4。
#
# 短边从 360 提升到 720、JPEG 质量从 6 收紧到 4，是为让视觉模型看清日韩
# 综艺画面里的小字花字与人物名条——360px 下这些文字基本糊成一团，模型只能
# 猜，猜错就直接污染译文。短边可用 ``KCLIP_KEYFRAME_SHORT_SIDE`` 覆盖。
#
# 张数从 20 提升到 36（v3.2）：快节奏小品/SNL 类节目 20 张只能覆盖到
# 三分之二的时间点，人物冲突与花字反转常落在没抽到的帧上，Pass 1 的喜剧
# 语境总结因此偏薄。张数可用 ``KCLIP_MAX_KEYFRAMES`` 覆盖。
MAX_KEYFRAMES = 36
MAX_KEYFRAMES_ENV = "KCLIP_MAX_KEYFRAMES"
MIN_KEYFRAMES = 6
KEYFRAME_SHORT_SIDE = 720
KEYFRAME_SHORT_SIDE_ENV = "KCLIP_KEYFRAME_SHORT_SIDE"
KEYFRAME_JPEG_QUALITY = 4
KEYFRAME_DIR_NAME = "_keyframes"
# Pass 1 全片只调用一次视觉模型，单独指定更强的多模态模型收益极高。
VISION_MODEL_ENV = "KCLIP_LLM_VISION_MODEL"
# 残余 BGM 幻听的标记：Pass 2 对无关的循环英文/数字碎词输出该标记，
# 后处理阶段据此把整条噪音行从字幕里剔除。
BGM_MARKER = "[BGM]"

# Pass 1 结束时的阶段进度占比，其余留给 Pass 2 的批译。
PASS1_PROGRESS_END = 15.0

# ---- v3.3 Pass 1.5：全片剧本通读 & 全局专名/同音纠偏表 -------------------

# Pass 1.5 开关：默认开启。``KCLIP_ENABLE_GLOBAL_GLOSSARY=0`` 可整条关闭。
ENABLE_GLOBAL_GLOSSARY_ENV = "KCLIP_ENABLE_GLOBAL_GLOSSARY"
# 一次送入 Pass 1.5 通读的最大条目数。常规 4~15 分钟综艺（几百条）一次性送
# 得进去；超过该上限时均匀抽样，避免把上下文撑爆也避免逐批调用变贵。
GLOBAL_GLOSSARY_MAX_ROWS = 300
# 抽样时每条原文的最大字符数：通读只需要认出专名，不需要完整台词。
GLOBAL_GLOSSARY_ROW_MAX_CHARS = 80
# Pass 1.5 的进度占比（介于 Pass 1 结束与 Pass 2 开始之间）。
PASS1_5_PROGRESS = 18.0

# ---- v3.4 发布文案（标题 / 简介 / 标签）------------------------------------
# 一次送入生成的最大条目数：发布文案看的是剧情与人设，不需要逐句读完全片。
PUBLISH_META_MAX_ROWS = 120
# 抽样时每条台词的最大字符数：够判断笑点与情节，不撑爆上下文。
PUBLISH_META_ROW_MAX_CHARS = 80
# 标题条数上限与标签条数上限（模型偶尔多给，落库前统一裁剪）。
PUBLISH_META_MAX_TITLES = 3
PUBLISH_META_MAX_TAGS = 10
# 单条标签的最大字数：超长的「标签」写进话题里没有意义。
PUBLISH_META_TAG_MAX_CHARS = 12
# 发布文案的解析轮数：首轮 + 1 次重试。实测去掉 response_format 后仍有约 7%
# 的输出把顶层写成裸数组（只给三条标题），一次复述式重试几乎全部救回。
PUBLISH_META_PARSE_ATTEMPTS = 2

# ---- 结构化输出（JSON mode）开关 -------------------------------------------
# 百炼的 ``response_format={"type": "json_object"}`` 在文本模型上**不是保证，
# 而是干扰**。2026-12-12 用真实生产字幕实测（每臂 8~15 次真实请求）：
#   带该参数：发布文案 6/15 成功（40%）、Pass 1.5 全局词典 3/8 成功（38%），
#              失败输出多为裸数组——``["标题1","标题2","标题3"]`` 或 ``[0]``；
#   去掉它：  发布文案 14/15 成功（93%）、Pass 1.5 8/8 成功（100%）。
#   视觉模型 ``qwen3-vl-plus`` 的 Pass 1（8/8）与文本模型的 Pass 2 批译
#   （6/6 FULL）两种情况下都不受影响，说明该参数的害处只落在这两处。
# 因此默认**不发送**该参数。换到严格支持 JSON mode 的模型、或确实需要强制
# 结构化输出时，设 ``KCLIP_LLM_JSON_MODE=1`` 恢复原来的行为。
JSON_MODE_ENV = "KCLIP_LLM_JSON_MODE"

# 发布文案重试时的复述式提醒：明确指出顶层必须是对象并给出正确示例。
# 复述要求比调高温度更有效，也不给输出引入随机性。
_PUBLISH_META_RETRY_HINT = (
    "\n\n【上一轮输出结构错误】你的回复被解析成了数组，而这里要求的是一个 "
    "JSON 对象。请重新输出：整个回复必须以半角 { 开头、以半角 } 结尾，"
    "顶层键恰好是 titles、description、tags 三个。正确形状如："
    '{"titles":["标题1","标题2","标题3"],'
    '"description":"简介正文","tags":["标签1","标签2"]}'
)

# 服务级错误（429/5xx/网络）的退避序列：1s → 2s → 4s。
_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)

# ffmpeg 候选路径：与 renderer.py / asr.py 保持一致的「ffmpeg-full 优先」顺序，
# 保证抽帧用的二进制与渲染用的二进制同源。
_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)

# 模型输出夹带 markdown 围栏时剥离。
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")
# 判定「模型不支持图片输入」的错误特征（百炼对纯文本模型会如此报错）。
_IMAGE_UNSUPPORTED_HINTS = (
    "image",
    "vision",
    "multimodal",
    "多模态",
    "图片",
    "图像",
)
# 单条字幕抽样进 Pass 1 的上限。
_PASS1_SAMPLE_LIMIT = 30


class TranslatorError(RuntimeError):
    """翻译阶段的编程级异常（流水线可恢复的批次失败均内部兜底，不对外抛）。"""


class _ImagesUnsupportedError(Exception):
    """内部信号：当前模型不支持图片输入，需降级为纯文本摘要。"""


class SubtitleTranslator:
    """阿里云百炼看图精翻器：Pass 1 看片摘要 + Pass 2 双向滑窗批译。"""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        context_size: int = DEFAULT_CONTEXT_SIZE,
        request_timeout: float | None = None,
        max_retries: int = 3,
        *,
        api_key: str | None = None,
        text_model: str | None = None,
        lookahead_size: int = DEFAULT_LOOKAHEAD_SIZE,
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
        self.model = model or os.environ.get("KCLIP_LLM_MODEL") or DEFAULT_MODEL
        # Pass 1 视觉模型：``KCLIP_LLM_VISION_MODEL`` 留空则沿用 ``KCLIP_LLM_MODEL``。
        # Pass 1 全片只调用一次、却要概括喜剧语境与小字花字，值得单独换成更强的
        # 多模态模型（如 qwen3-vl-plus）；Pass 2 逐批刷屏，仍走便宜的文本模型。
        self.vision_model = (
            os.environ.get(VISION_MODEL_ENV, "").strip() or self.model
        )
        # Pass 2 纯文本模型：留空则复用主模型（不是视觉模型，避免逐批调用变贵）。
        self.text_model = (
            text_model
            if text_model is not None
            else os.environ.get("KCLIP_LLM_TEXT_MODEL", "")
        ).strip() or self.model
        if batch_size < 1:
            raise TranslatorError("batch_size 必须 >= 1")
        if context_size < 0:
            raise TranslatorError("context_size 必须 >= 0")
        if lookahead_size < 0:
            raise TranslatorError("lookahead_size 必须 >= 0")
        self.batch_size = batch_size
        self.context_size = context_size
        self.lookahead_size = lookahead_size
        if request_timeout is not None:
            self.request_timeout = float(request_timeout)
        else:
            self.request_timeout = _float_env("KCLIP_LLM_TIMEOUT", DEFAULT_TIMEOUT)
        # 单批最大尝试轮数 = 首次 + max_retries 次重试。
        self.max_retries = max_retries
        # 最近一次 translate() 中真正「没拿到译文」的条目 id（精确口径）。
        self.last_fallback_ids: list[int] = []
        # 真正未拿到译文（既非正常译文也非 [BGM] 噪音）的条目 id，由 translate 收尾回填。
        self.last_untranslated_ids: list[int] = []
        # 最近一次 translate() 中 Pass 2 捕获到的最近失败原因摘要（已脱敏，含模型名）。
        # 仅在字段为空串时表示本轮没有记录到 HTTP/解析异常；由 orchestrator 拼入
        # translation_warning，让前端的「未翻译」告警带出真实原因。
        self.last_batch_error: str = ""
        # 是否剔除被 Pass 2 判定为 [BGM] 的噪音行。默认开启：残余 BGM 幻听
        # 留在字幕里就是观众看到的鬼畜碎词；可用 ``KCLIP_FILTER_BGM=0`` 关闭，
        # 关闭后退化为"保留原文"的普通兜底（用于排查模型误判）。
        self.filter_bgm_rows = env_flag("KCLIP_FILTER_BGM", True)
        # 最近一次 translate() 的 Pass 1 视觉上下文（剧情简报 + 画面台账）。
        # AI 解说混剪模式紧接着就要用这两份产物做导演规划，**复用它们可以避免
        # 重复抽关键帧、白白多花一次视觉 API 费用**。
        self.last_visual_context: dict[str, Any] = {}

    # ---- 主流程 ---------------------------------------------------------

    async def translate(
        self,
        items: list[SubtitleItem],
        glossary: dict[str, str] | None = None,
        on_progress: ProgressHook | None = None,
        *,
        video_path: Path | None = None,
        workdir: Path | None = None,
        duration: float | None = None,
        video_meta: dict[str, Any] | None = None,
        source_language: SourceLanguage = "ko",
        allow_bgm: bool = True,
    ) -> list[SubtitleItem]:
        """批译全部字幕，返回填充 ``zh`` 的新列表（不修改入参对象）。

        ``video_path`` 指向代理片或源片（Pass 1 抽帧用）；``workdir`` 是任务
        工作目录（关键帧临时目录落在这里，函数结束即清理）；``video_meta``
        是 yt-dlp 采集的标题/简介/标签等元数据。

        ``source_language`` 指定原片语种（``ko`` / ``ja`` / ``auto``），只影响
        提示词中对原片语言的称谓与术语表措辞，翻译目标恒为简体中文。

        ``allow_bgm=False`` 时禁止把任何行标成 BGM / 非台词（用于画面硬字幕 OCR 结果：
        短句不应首轮被判 [BGM] 后再产生多余的单条重试请求）。
        """
        if not self.api_key:
            raise TranslatorError(
                "未配置阿里云百炼 API Key，请在根目录 .env 设置 "
                "DASHSCOPE_API_KEY 后重试"
            )
        if not items:
            return []
        allow_bgm = bool(allow_bgm)
        language = _normalize_source_language(source_language)
        user_glossary = dict(glossary or {})
        # 先清空，避免上一次调用的残留被当成本次结果。
        self.last_fallback_ids = []
        self.last_untranslated_ids = []
        self.last_batch_error = ""
        self.last_visual_context = {}
        # BGM 噪音行：Pass 2 标了 [BGM] 的条目 id，收尾统一从结果里剔除。
        bgm_ids: set[int] = set()
        # model_copy 隔离：审校阶段允许整体替换字幕列表，翻译阶段不就地改对象。
        results = [item.model_copy() for item in items]
        total = len(results)

        keyframe_dir: Path | None = None
        fallback_ids: list[int] = []
        untranslated_ids: list[int] = []
        merged_glossary: dict[str, str] = {}
        brief = ""
        scene_notes: list[dict[str, Any]] = []
        try:
            if workdir is not None:
                keyframe_dir = Path(workdir) / KEYFRAME_DIR_NAME

            # ---- Pass 1：看片全局摘要 ----
            if on_progress:
                on_progress(0.0, "正在分析画面与剧集背景")
            brief, auto_glossary, scene_notes = await self._visual_pass(
                items=results,
                video_path=video_path,
                workdir=workdir,
                keyframe_dir=keyframe_dir,
                duration=duration,
                video_meta=video_meta,
                on_progress=on_progress,
                source_language=language,
            )
            # ---- Pass 1.5：全片剧本通读 & 全局专名/同音纠偏表 ----
            # Pass 2 逐批翻，批与批之间没有共享记忆：同一个人名会前批译「多熙」
            # 后批译「多惠」，同一个组合会前批音译 Yujins 后批译 NewJeans。
            # 先让文本模型把全片剧本通读一遍、把专名与同音误听锁死，再把词表
            # 注入 Pass 2 的全部批次，跨批一致性才有共同锚点。
            if on_progress:
                on_progress(PASS1_PROGRESS_END, "正在通读全片剧本，锁定专名与其错听变体")
            global_glossary = await self._global_glossary_pass(
                items=results,
                show_brief=brief,
                auto_glossary=auto_glossary,
                video_meta=video_meta,
                source_language=language,
            )
            brief = brief or ""
            # 合并优先级（后者不覆盖前者）：用户手动 > Pass 1.5 全局 > Pass 1 自动。
            merged_glossary = {
                **auto_glossary,
                **global_glossary,
                **user_glossary,
            }
            # 缓存本次 Pass 1 产物：AI 解说混剪模式紧接着要用它做导演规划，
            # 复用可避免重复抽关键帧多花一次视觉 API 费用。
            self.last_visual_context = {
                "show_brief": brief,
                "auto_glossary": auto_glossary,
                "global_glossary": global_glossary,
                "scene_notes": scene_notes,
            }
            if on_progress:
                on_progress(PASS1_5_PROGRESS, "全局纠偏词典就绪，开始批量精译")

            # ---- Pass 2：带上下文的批量精译 ----
            bgm_kept: list[int] = []
            total_batches = (total + self.batch_size - 1) // self.batch_size
            for start in range(0, total, self.batch_size):
                batch = results[start : start + self.batch_size]
                end = start + len(batch)
                context = results[max(0, start - self.context_size) : start]
                lookahead = results[end : end + self.lookahead_size]
                mapping = await self._translate_batch(
                    client=None,
                    batch=batch,
                    context=context,
                    lookahead=lookahead,
                    glossary=merged_glossary,
                    show_brief=brief,
                    scene_notes=scene_notes,
                    source_language=language,
                    allow_bgm=allow_bgm,
                )
                for item in batch:
                    # 值为 None 表示模型判定该行是残余 BGM 噪音：不再整条剔除，
                    # 保留该行并记入 last_bgm_kept_ids（非漏译、非静默兜底）。
                    if item.id in mapping and mapping[item.id] is None:
                        bgm_ids.add(item.id)
                        if not self.filter_bgm_rows:
                            # 开关关闭时退化为普通兜底，保证字幕列表不留空行；
                            # 同时记入 untranslated_ids，交由上层显式告警（不静默）。
                            item.zh = item.ko
                            fallback_ids.append(item.id)
                            untranslated_ids.append(item.id)
                        else:
                            # 保留原文行，收尾若仍无译文再回退原文并记入 bgm_kept。
                            item.zh = item.ko
                        bgm_kept.append(item.id)
                        continue
                    zh = mapping.get(item.id)
                    # 兜底：模型漏译/空串一律回退原片原文，保证流程不崩。
                    if zh:
                        item.zh = self._sanitize(zh)
                    else:
                        item.zh = item.ko
                        fallback_ids.append(item.id)
                        untranslated_ids.append(item.id)
                done = min(end, total)
                if on_progress:
                    span = 100.0 - PASS1_5_PROGRESS
                    percent = PASS1_5_PROGRESS + span * done / total
                    on_progress(
                        round(percent, 2),
                        f"翻译批次 {start // self.batch_size + 1}/{total_batches}",
                    )
        finally:
            # 铁律：关键帧临时目录必须整体清理，不得留在 512GB SSD 上。
            if keyframe_dir is not None:
                shutil.rmtree(keyframe_dir, ignore_errors=True)

        # 方案 B（v3.12）：不再自动剔除被判为 BGM / 噪音的字幕行——OCR 识别到的每条原文
        # 都必须保留并得到中文译文（或明确标记未译），不得静默丢弃 [BGM] 行。
        # 注意：以下改为「先翻译，仍为 BGM 判定的行尝试按普通台词重译，重译仍失败再回退原文」。
        if bgm_ids and self.filter_bgm_rows:
            bgm_items = [item for item in results if item.id in bgm_ids]
            if bgm_items:
                logger.info(
                    "保留 %d 条被判为 BGM/噪音的字幕行并强制重译（ids=%s）",
                    len(bgm_items), sorted(bgm_ids),
                )
                for item in bgm_items:
                    if not item.zh or item.zh == item.ko:
                        retry_map = await self._translate_batch(
                            client=None,
                            batch=[item],
                            context=[],
                            lookahead=[],
                            glossary=merged_glossary,
                            show_brief=brief,
                            scene_notes=scene_notes,
                            source_language=language,
                            allow_bgm=False,
                        )
                        zh2 = retry_map.get(item.id)
                        if zh2:
                            item.zh = self._sanitize(zh2)
                        else:
                            item.zh = item.ko
                            if item.id not in fallback_ids:
                                fallback_ids.append(item.id)
                            if item.id not in untranslated_ids:
                                untranslated_ids.append(item.id)

        if fallback_ids:
            # 静默兜底是本项目最忌讳的失败形态：字幕看起来"翻译完成"却仍是原片语言。
            # 必须留下显式痕迹，交由调用方广播到前端日志。
            logger.warning(
                "翻译兜底：%d/%d 条未获得中文译文，已保留原片原文（ids=%s）",
                len(fallback_ids), total, fallback_ids[:20],
            )
        self.last_fallback_ids = fallback_ids
        self.last_untranslated_ids = untranslated_ids
        return results

    # ---- Pass 1：视觉上下文 ---------------------------------------------

    async def _visual_pass(
        self,
        *,
        items: list[SubtitleItem],
        video_path: Path | None,
        workdir: Path | None,
        keyframe_dir: Path | None,
        duration: float | None,
        video_meta: dict[str, Any] | None,
        on_progress: ProgressHook | None = None,
        source_language: SourceLanguage = "ko",
    ) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
        """抽取关键帧并让视觉模型产出背景简报 / 术语表 / 画面台账。

        返回 ``(show_brief, auto_glossary, scene_notes)``。视觉链路完全不可用
        时返回空三元组，翻译流程继续（纯文本精译仍然可用）。
        """
        frames: list[tuple[str, str]] = []  # [(时间标签, data:image/jpeg;base64,...)]
        if video_path is not None and Path(video_path).is_file():
            try:
                frames = await self._extract_keyframes(
                    video_path, keyframe_dir, duration
                )
            except Exception as exc:  # noqa: BLE001 - 抽帧失败不得阻断翻译
                logger.warning("关键帧抽取失败，降级为纯文本摘要: %s", exc)
                frames = []

        meta = dict(video_meta or {})
        sample = self._sample_subtitles(items)

        try:
            brief, glossary, notes = await self._request_visual_summary(
                frames=frames,
                video_meta=meta,
                subtitle_sample=sample,
                source_language=source_language,
            )
        except _ImagesUnsupportedError:
            logger.warning("当前模型不支持图片输入，降级为纯文本摘要")
            try:
                brief, glossary, notes = await self._request_visual_summary(
                    frames=[],
                    video_meta=meta,
                    subtitle_sample=sample,
                    source_language=source_language,
                )
            except TranslatorError:
                logger.warning("百炼视觉摘要调用失败，翻译将以纯文本方式继续")
                return "", {}, []
        except TranslatorError as exc:
            logger.warning("百炼视觉摘要调用失败，翻译将以纯文本方式继续: %s", exc)
            return "", {}, []

        logger.info(
            "百炼视觉摘要完成：brief=%d 字，自动术语 %d 条，画面台账 %d 段",
            len(brief), len(glossary), len(notes),
        )
        if on_progress:
            on_progress(PASS1_PROGRESS_END, "画面背景与术语表已生成")
        return brief, glossary, notes

    async def _request_visual_summary(
        self,
        *,
        frames: list[tuple[str, str]],
        video_meta: dict[str, Any],
        subtitle_sample: list[SubtitleItem],
        source_language: SourceLanguage = "ko",
    ) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
        """向视觉模型请求背景简报 / 术语表 / 画面台账。"""
        content: list[dict[str, Any]] = []
        for label, data_url in frames:
            content.append({"type": "text", "text": label})
            content.append({"type": "image_url", "image_url": {"url": data_url}})
        content.append(
            {
                "type": "text",
                "text": self._build_visual_text(
                    video_meta, subtitle_sample, source_language
                ),
            }
        )

        payload = {
            "model": self.vision_model,
            "messages": [
                {
                    "role": "system",
                    "content": _visual_system_prompt(source_language),
                },
                {"role": "user", "content": content},
            ],
            "stream": False,
            "response_format": {"type": "json_object"},
            "enable_thinking": False,
        }

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.request_timeout) as client:
                    raw = await self._request_chat(client, payload)
                parsed = self._parse_json_object(raw)
                break
            except ValueError as exc:
                last_exc = exc
                logger.warning("百炼视觉摘要第 %d 轮输出解析失败: %s", attempt + 1, exc)
        else:
            raise TranslatorError(f"百炼视觉摘要输出无法解析为 JSON: {last_exc}")

        show_brief = str(parsed.get("show_brief") or "").strip()
        glossary: dict[str, str] = {}
        raw_glossary = parsed.get("auto_glossary")
        if isinstance(raw_glossary, dict):
            glossary = {
                str(k): str(v)
                for k, v in raw_glossary.items()
                if str(k).strip() and str(v).strip()
            }
        notes: list[dict[str, Any]] = []
        raw_notes = parsed.get("scene_notes")
        if isinstance(raw_notes, list):
            for row in raw_notes:
                if not isinstance(row, dict):
                    continue
                notes.append(
                    {
                        "start": _float_or(row.get("start"), 0.0),
                        "end": _float_or(row.get("end"), 0.0),
                        "note": str(row.get("note") or "").strip(),
                    }
                )
        return show_brief, glossary, notes

    # ---- Pass 1.5：全片剧本通读 & 全局专名/同音纠偏表 --------------------

    async def _global_glossary_pass(
        self,
        *,
        items: list[SubtitleItem],
        show_brief: str,
        auto_glossary: dict[str, str],
        video_meta: dict[str, Any] | None,
        source_language: SourceLanguage = "ko",
    ) -> dict[str, str]:
        """通读全片剧本，产出跨批一致的专名 / 同音纠偏词典。

        **v3.3**：实测 ``qwen4-max`` 单批内翻得很好，但跨批后同一个人名或游戏名
        会失忆——前文 ``다희`` 译「多熙」、后文错听成 ``다혜`` 变「多惠」；
        ``뉴진스`` 听成 ``유진스`` 音译成 ``Yujins``；``좋아 게임`` 听成
        ``조합 게임`` 变「组合游戏」。Pass 2 逐批翻、批间无共享记忆，这类跨批
        漂移只能靠在批译前一次性通读全片、把专名与错听变体全部锁死到同一中文
        标准译名来解决。

        **容错是硬要求**：本阶段任何异常（Key/网络/JSON 解析）都只降级为
        ``{}`` 并打 ``warning``，绝不阻断 Pass 2——它是提质环节，不是必经闸门。
        """
        if not env_flag(ENABLE_GLOBAL_GLOSSARY_ENV, True):
            logger.info("Pass 1.5 全局纠偏词典已通过 %s=0 关闭", ENABLE_GLOBAL_GLOSSARY_ENV)
            return {}
        if not items:
            return {}

        rows = self._sample_global_rows(items)
        if not rows:
            return {}

        title = str((video_meta or {}).get("title") or "").strip()
        prompt = self._build_global_text(
            title=title,
            show_brief=show_brief,
            auto_glossary=auto_glossary,
            rows=rows,
            source_language=source_language,
        )
        payload = self._apply_json_mode(
            {
                "model": self.text_model,
                "messages": [
                    {
                        "role": "system",
                        "content": _global_system_prompt(source_language),
                    },
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "enable_thinking": False,
            }
        )

        try:
            async with httpx.AsyncClient(timeout=self.request_timeout) as client:
                raw = await self._request_chat(client, payload)
            parsed = self._parse_json_object(raw)
        except Exception as exc:  # noqa: BLE001
            # 提质环节绝不阻断主链路：降级为空词典，Pass 2 用 Pass 1 + 用户词表照常翻。
            # 这里刻意捕获所有异常而不只是 httpx/ValueError：_request_chat 在鉴权、
            # 限流、内容审查等各分支抛的异常类型并不统一，漏掉一种就会让一次词典
            # 提取失败整集翻译失败——那是本阶段绝不能承担的代价。
            logger.warning(
                "Pass 1.5 全局纠偏词典提取失败（已降级为不注入全片词典）：%s",
                self._scrub(str(exc)),
            )
            return {}

        raw_glossary = parsed.get("global_glossary")
        if not isinstance(raw_glossary, dict):
            logger.warning(
                "Pass 1.5 输出缺少 global_glossary 对象（已降级为不注入全片词典）"
            )
            return {}
        glossary: dict[str, str] = {}
        for key, value in raw_glossary.items():
            term = str(key).strip()
            zh = str(value).strip() if value is not None else ""
            if term and zh:
                glossary[term] = zh
        logger.info("Pass 1.5 全局纠偏词典提取 %d 条", len(glossary))
        return glossary

    @staticmethod
    def _sample_global_rows(items: list[SubtitleItem]) -> list[SubtitleItem]:
        """挑送入 Pass 1.5 通读的条目：常规长片全送，过长则均匀抽样。

        4~15 分钟的综艺通常几百条，一次性送得进去；超过
        :data:`GLOBAL_GLOSSARY_MAX_ROWS` 时均匀抽样，既保住"通读全片"的信息
        覆盖，也避免把上下文撑爆。
        """
        if not items:
            return []
        total = len(items)
        if total <= GLOBAL_GLOSSARY_MAX_ROWS:
            return list(items)
        step = total / GLOBAL_GLOSSARY_MAX_ROWS
        return [items[int(i * step)] for i in range(GLOBAL_GLOSSARY_MAX_ROWS)]

    @staticmethod
    def _build_global_text(
        *,
        title: str,
        show_brief: str,
        auto_glossary: dict[str, str],
        rows: list[SubtitleItem],
        source_language: SourceLanguage = "ko",
    ) -> str:
        """拼装 Pass 1.5 的 user 消息：标题 + 简报 + 自动术语 + 全片精简原文。"""
        profile = _language_profile(source_language)
        lines: list[str] = [
            f"以下是该{profile['content']}视频的全片剧本（{profile['script']}原文，"
            "已按时间顺序精简）以及已知背景信息。请通读后建立全片统一的译名表。"
        ]
        if title:
            lines.append(f"视频标题：{title}")
        brief = show_brief.strip()
        if brief:
            lines.append(f"全片背景简报：{brief[:800]}")
        if auto_glossary:
            known = "、".join(f"{term}=>{zh}" for term, zh in auto_glossary.items())
            lines.append(f"已识别术语（可补充、可纠正）：{known[:600]}")
        lines.append("")
        lines.append(f"全片剧本（{profile['script']}原文）：")
        for item in rows:
            text = item.ko.strip()
            if not text:
                continue
            if len(text) > GLOBAL_GLOSSARY_ROW_MAX_CHARS:
                text = text[:GLOBAL_GLOSSARY_ROW_MAX_CHARS]
            lines.append(f"[{item.id}] {text}")
        return "\n".join(lines)

    async def generate_publish_meta(
        self,
        subtitles: list[SubtitleItem],
        title: str = "",
        show_brief: str = "",
        video_meta: dict[str, Any] | None = None,
        source_language: SourceLanguage = "ko",
        creation_mode: CreationMode = "subtitle",
    ) -> PublishMeta:
        """根据字幕内容生成「标题 / 简介 / 标签」发布套件（v3.4）。

        素材优先级：已译字幕（``zh`` 优先、缺失回退 ``ko``）+ 原视频标题 +
        ``video_meta`` 里的简介/标签 + 画面简报 ``show_brief``。长片按
        :data:`PUBLISH_META_MAX_ROWS` 均匀抽样，既保住剧情走向也控制成本。

        **与 Pass 1.5 不同，这里失败必须抛异常**：这是用户显式点击的动作
        （或翻译阶段的一次可选补充），失败要让调用方知道并提示重试，
        静默返回空文案等于骗用户「生成好了」。
        """
        rows = self._sample_publish_rows(subtitles)
        if not rows:
            raise TranslatorError("没有可用字幕内容，无法生成发布文案")

        prompt = self._build_publish_meta_text(
            title=title,
            show_brief=show_brief,
            video_meta=video_meta,
            rows=rows,
            source_language=source_language,
            creation_mode=creation_mode,
        )
        base_payload = self._apply_json_mode(
            {
                "model": self.text_model,
                "messages": [
                    {
                        "role": "system",
                        "content": _publish_meta_system_prompt(source_language),
                    },
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "enable_thinking": False,
            }
        )

        last_exc: Exception | None = None
        for attempt in range(PUBLISH_META_PARSE_ATTEMPTS):
            payload = dict(base_payload)
            if attempt:
                # 顶层写成裸数组是实测最常见的一种跑偏，且同一提示词重发即可
                # 自行纠正——复述形状要求比换参数更稳，也不引入输出随机性。
                payload["messages"] = [
                    base_payload["messages"][0],
                    {
                        "role": "user",
                        "content": prompt + _PUBLISH_META_RETRY_HINT,
                    },
                ]
            try:
                async with httpx.AsyncClient(timeout=self.request_timeout) as client:
                    raw = await self._request_chat(client, payload)
                parsed = self._parse_json_object(raw)
            except TranslatorError:
                raise
            except ValueError as exc:
                # 形状不合（含"顶层是数组"）：可重试，留作下一轮。
                last_exc = exc
                logger.warning(
                    "发布文案第 %d 轮输出结构不合: %s", attempt + 1, exc
                )
                continue
            except Exception as exc:  # noqa: BLE001
                raise TranslatorError(
                    "发布文案生成失败：" + self._scrub(str(exc))
                ) from exc
            return self._clean_publish_meta(parsed)

        raise TranslatorError(
            "发布文案生成失败：" + self._scrub(str(last_exc))
        ) from last_exc

    @staticmethod
    def _sample_publish_rows(items: list[SubtitleItem]) -> list[SubtitleItem]:
        """挑送入发布文案生成的条目：过短片全送，过长则均匀抽样。"""
        usable = [item for item in items if (item.zh or item.ko or "").strip()]
        if not usable:
            return []
        total = len(usable)
        if total <= PUBLISH_META_MAX_ROWS:
            return usable
        step = total / PUBLISH_META_MAX_ROWS
        return [usable[int(i * step)] for i in range(PUBLISH_META_MAX_ROWS)]

    @staticmethod
    def _build_publish_meta_text(
        *,
        title: str,
        show_brief: str,
        video_meta: dict[str, Any] | None,
        rows: list[SubtitleItem],
        source_language: SourceLanguage = "ko",
        creation_mode: CreationMode = "subtitle",
    ) -> str:
        """拼装发布文案生成的 user 消息。"""
        profile = _language_profile(source_language)
        meta = video_meta or {}
        mode_hint = (
            "本片为 AI 解说混剪成片（第三方旁白讲述剧情）"
            if creation_mode == "narration"
            else "本片为原片字幕直译成片"
        )
        lines: list[str] = [
            f"以下是该{profile['content']}视频的中文字幕内容（按时间顺序抽样）"
            f"与已知背景信息。请据此写出可直接发布的标题、简介与标签。{mode_hint}。"
        ]
        original_title = str(meta.get("title") or title or "").strip()
        if original_title:
            lines.append(f"原视频标题：{original_title}")
        original_desc = str(meta.get("description") or "").strip()
        if original_desc:
            lines.append(f"原视频简介：{original_desc[:800]}")
        original_tags = meta.get("tags")
        if isinstance(original_tags, list):
            tag_text = "、".join(
                str(tag).strip() for tag in original_tags if str(tag).strip()
            )
            if tag_text:
                lines.append(f"原视频标签：{tag_text[:600]}")
        brief = show_brief.strip()
        if brief:
            lines.append(f"全片背景简报：{brief[:800]}")
        lines.append("")
        lines.append("字幕内容：")
        for item in rows:
            text = (item.zh or item.ko or "").strip()
            if not text:
                continue
            if len(text) > PUBLISH_META_ROW_MAX_CHARS:
                text = text[:PUBLISH_META_ROW_MAX_CHARS]
            lines.append(f"[{item.id}] {text}")
        return "\n".join(lines)

    @staticmethod
    def _clean_publish_meta(parsed: dict[str, Any]) -> PublishMeta:
        """把模型输出清洗成 :class:`PublishMeta`。

        - ``titles``：去空白、去重、最多保留 :data:`PUBLISH_META_MAX_TITLES` 条；
        - ``tags``：剥掉前导 ``#``／全角 ``＃``、去空白、去重、逐条限长；
        - ``description``：折叠多余空行；
        - ``generated_at``：一律以服务端时间为准，不信任模型给的任何时间。

        清洗后仍然空无一物时抛 :class:`TranslatorError`——模型返回了形状正确
        但内容为空的对象，等同于生成失败。
        """
        raw_titles = parsed.get("titles")
        titles: list[str] = []
        if isinstance(raw_titles, list):
            for raw_title in raw_titles:
                if not isinstance(raw_title, str):
                    continue
                cleaned = raw_title.strip().strip("《》「」\"'")
                if cleaned and cleaned not in titles:
                    titles.append(cleaned)
                if len(titles) >= PUBLISH_META_MAX_TITLES:
                    break
        elif isinstance(raw_titles, str) and raw_titles.strip():
            titles = [raw_titles.strip()]
        titles = titles[:PUBLISH_META_MAX_TITLES]

        raw_tags = parsed.get("tags")
        tags: list[str] = []
        if isinstance(raw_tags, list):
            for raw_tag in raw_tags:
                if not isinstance(raw_tag, str):
                    continue
                cleaned = raw_tag.strip().lstrip("#＃").strip()
                # 话题里的空格会被平台断开成两个标签，统一压成无空格词条。
                cleaned = re.sub(r"\s+", "", cleaned)
                if not cleaned or len(cleaned) > PUBLISH_META_TAG_MAX_CHARS:
                    continue
                if cleaned not in tags:
                    tags.append(cleaned)
                if len(tags) >= PUBLISH_META_MAX_TAGS:
                    break
        tags = tags[:PUBLISH_META_MAX_TAGS]

        raw_description = parsed.get("description")
        description = ""
        if isinstance(raw_description, str):
            # 折叠三行以上连续空行，避免文案在平台上撑出一堆空白。
            description = re.sub(r"\n{3,}", "\n\n", raw_description.strip())

        if not titles and not description and not tags:
            raise TranslatorError("发布文案生成结果为空")

        return PublishMeta(
            titles=titles,
            description=description,
            tags=tags,
            generated_at=datetime.now(timezone.utc),
        )

    async def _extract_keyframes(
        self,
        video_path: Path,
        keyframe_dir: Path | None,
        duration: float | None,
    ) -> list[tuple[str, str]]:
        """用 ffmpeg 均匀抽取关键帧，返回 [(时间标签, base64 data URL)]。"""
        if keyframe_dir is None:
            return []
        ffmpeg = self._resolve_ffmpeg()
        if ffmpeg is None:
            logger.warning("未找到 ffmpeg，跳过关键帧抽取")
            return []

        video_path = Path(video_path)
        if not video_path.is_file():
            return []

        eff_duration = float(duration) if duration and duration > 0 else 60.0
        max_frames = self._max_keyframes()
        count = min(max_frames, max(MIN_KEYFRAMES, int(eff_duration // 20)))
        keyframe_dir = Path(keyframe_dir)
        shutil.rmtree(keyframe_dir, ignore_errors=True)
        keyframe_dir.mkdir(parents=True, exist_ok=True)

        # fps 滤镜按 count/duration 均匀采样；scale 表达式把「短边」压到目标像素。
        short_side = self._keyframe_short_side()
        vf = (
            f"fps={count}/{eff_duration:.6f},"
            f"scale='if(gt(iw,ih),-2,{short_side})':"
            f"'if(gt(iw,ih),{short_side},-2)'"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-vf",
            vf,
            "-q:v",
            str(KEYFRAME_JPEG_QUALITY),
            "-f",
            "image2",
            str(keyframe_dir / "frame_%02d.jpg"),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            raise TranslatorError(
                "ffmpeg 抽帧失败: "
                + stderr_b.decode("utf-8", "replace")[-400:]
            )

        files = sorted(keyframe_dir.glob("frame_*.jpg"))
        frames: list[tuple[str, str]] = []
        for index, path in enumerate(files[:count]):
            payload = path.read_bytes()
            if not payload:
                continue
            ts = eff_duration * (index + 0.5) / count
            label = f"[{int(ts // 60):02d}:{int(ts % 60):02d}]"
            frames.append(
                (label, "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii"))
            )
        logger.info("已抽取 %d 张关键帧用于百炼看片摘要", len(frames))
        return frames

    @staticmethod
    def _sample_subtitles(items: list[SubtitleItem]) -> list[SubtitleItem]:
        """均匀抽样至多 30 条字幕，供 Pass 1 理解剧集内容。"""
        if len(items) <= _PASS1_SAMPLE_LIMIT:
            return list(items)
        step = len(items) / _PASS1_SAMPLE_LIMIT
        return [items[int(i * step)] for i in range(_PASS1_SAMPLE_LIMIT)]

    @staticmethod
    def _build_visual_text(
        video_meta: dict[str, Any],
        subtitle_sample: list[SubtitleItem],
        source_language: SourceLanguage = "ko",
    ) -> str:
        """拼装 Pass 1 的文本部分：视频元数据 + 抽样字幕。"""
        profile = _language_profile(source_language)
        lines: list[str] = [
            f"以下是该{profile['content']}视频的元数据与字幕抽样，请据此建立全局理解。"
        ]
        title = str(video_meta.get("title") or "").strip()
        if title:
            lines.append(f"标题：{title}")
        channel = str(video_meta.get("channel") or "").strip()
        if channel:
            lines.append(f"频道：{channel}")
        description = str(video_meta.get("description") or "").strip()
        if description:
            lines.append(f"简介：{description[:800]}")
        tags = video_meta.get("tags")
        if isinstance(tags, list) and tags:
            lines.append("标签：" + "、".join(str(t) for t in tags[:15]))
        if subtitle_sample:
            lines.append(f"字幕抽样（{profile['script']}原文）：")
            for item in subtitle_sample:
                lines.append(f"[{item.id}] {item.ko}")
        return "\n".join(lines)

    # ---- Pass 2：双向滑窗批译 -------------------------------------------

    async def _translate_batch(
        self,
        *,
        client: httpx.AsyncClient | None,
        batch: list[SubtitleItem],
        context: list[SubtitleItem],
        lookahead: list[SubtitleItem],
        glossary: dict[str, str],
        show_brief: str,
        scene_notes: list[dict[str, Any]],
        source_language: SourceLanguage = "ko",
        allow_bgm: bool = True,
    ) -> dict[int, str | None]:
        """翻译单批（含双向滑窗上下文），返回 ``{id: 译文}``。

        值为 ``None`` 表示模型显式判定该行是残余 BGM 噪音（``clean_src`` 为
        ``[BGM]`` 且 ``zh`` 空串），调用方据此整条剔除。

        批内重试耗尽仍不完整时，**保留匹配条数最多的那次结果**，只把真正缺失
        的 id 交由调用方回退原片原文——绝不因为一条缺失就丢掉整批 24 条成果。
        """
        required_ids = {item.id for item in batch}
        retry_hint: str | None = None
        best_mapping: dict[int, str | None] = {}

        for attempt in range(self.max_retries + 1):
            messages = self._build_batch_messages(
                batch, context, lookahead, glossary, show_brief, scene_notes,
                retry_hint=retry_hint,
                source_language=source_language,
                allow_bgm=allow_bgm,
            )
            # v3.13.2：Pass 2 与 Pass 1.5 / 发布文案一样改用 _apply_json_mode()。
            # 百炼文本模型上的 json_object 会反向诱导出裸数组等非法结构；
            # 默认不发送（KCLIP_LLM_JSON_MODE=1 时才恢复）。
            payload = self._apply_json_mode({
                "model": self.text_model,
                "messages": messages,
                "stream": False,
                "enable_thinking": False,
            })
            try:
                async with httpx.AsyncClient(timeout=self.request_timeout) as own:
                    raw = await self._request_chat(own, payload)
                mapping = self._parse_translations(raw, required_ids, allow_bgm=allow_bgm)
            except (httpx.HTTPError, ValueError) as exc:
                # 记录脱敏后的失败摘要（含异常类型与批译模型名），供上层写进
                # translation_warning，避免「只看到漏译、看不到 404/超时/JSON 原因」。
                self.last_batch_error = (
                    f"{type(exc).__name__}: {self._scrub(str(exc))[:200]} "
                    f"（model={self.text_model}）"
                )
                logger.warning(
                    "翻译批次 %s 第 %d 轮失败: %s",
                    sorted(required_ids), attempt + 1, self._scrub(str(exc)),
                )
                retry_hint = (
                    f"上一次请求失败（{type(exc).__name__}），"
                    "请严格只输出 JSON 对象，格式为 "
                    '{"translations": [{"id": 整数, "clean_src": "纠偏后的原句", '
                    '"zh": "中文译文"}]}'
                )
                continue

            if len(mapping) > len(best_mapping):
                best_mapping = mapping
            missing = required_ids - best_mapping.keys()
            if not missing:
                return best_mapping
            retry_hint = (
                f"上一次输出缺少 id={sorted(missing)} 的译文，"
                "请为批次内每个 id 都输出一条 JSON，且不要输出上下文 id"
            )
            logger.warning(
                "翻译批次 %s 第 %d 轮缺 %d 条，将重试",
                sorted(required_ids), attempt + 1, len(missing),
            )

        logger.error(
            "翻译批次 %s 重试 %d 次后仍不完整，缺失条目回退原片原文",
            sorted(required_ids), self.max_retries,
        )
        return best_mapping

    def _build_batch_messages(
        self,
        batch: list[SubtitleItem],
        context: list[SubtitleItem],
        lookahead: list[SubtitleItem],
        glossary: dict[str, str],
        show_brief: str,
        scene_notes: list[dict[str, Any]],
        retry_hint: str | None = None,
        source_language: SourceLanguage = "ko",
        allow_bgm: bool = True,
    ) -> list[dict[str, str]]:
        """构造 Pass 2 的 system/user 消息（含画面台账与前后双向滑窗）。"""
        system = _batch_system_prompt(source_language).replace(
            "__BRIEF_BLOCK__", self._format_brief(show_brief)
        ).replace("__GLOSSARY_BLOCK__", self._format_glossary(glossary))
        if not allow_bgm:
            # 方案 B：OCR 识别出的每一条都必须翻译，禁止标记 [BGM]。
            system += (
                "\n\n【强制】本次输入均为画面硬字幕 OCR 识别结果，每一条都必须是真实台词或画面文字："
                "严禁输出 [BGM] 标记，clean_src 必须照抄原文，zh 必须是简体中文译文。"
            )

        user_lines: list[str] = []

        # 1) 当前时段画面与花字提示
        scene_block = self._format_scene_notes(batch, scene_notes)
        if scene_block:
            user_lines.append(scene_block)

        # 2) 前 5 句已译对照（仅供参考，勿输出）
        if context:
            user_lines.append("以下是前序已完成译文，仅供保持语气连贯，不要重复翻译：")
            user_lines.extend(f"[{item.id}] {item.ko} => {item.zh}" for item in context)
            user_lines.append("")

        # 3) 本批待译字幕
        user_lines.append("请翻译以下字幕（仅输出这些 id 的 JSON）：")
        user_lines.extend(f"[{item.id}] {item.ko}" for item in batch)

        # 4) 后 3 句原文预读（仅供理解断句与反转语气，严禁输出）
        if lookahead:
            user_lines.append("")
            user_lines.append(
                "以下是紧接着的后续原文"
                "（仅供理解断句与反转语气，严禁翻译或输出）："
            )
            user_lines.extend(f"[{item.id}] {item.ko}" for item in lookahead)

        if retry_hint:
            user_lines.append("")
            user_lines.append(retry_hint)

        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(user_lines)},
        ]

    @staticmethod
    def _format_brief(show_brief: str) -> str:
        brief = show_brief.strip()
        if not brief:
            return "\n\n（全片背景简报缺失，请仅依据字幕原文翻译。）"
        return f"\n\n全片背景简报（务必据此统一人物称呼与语气基调）：\n{brief}"

    @staticmethod
    def _format_glossary(glossary: dict[str, str]) -> str:
        if not glossary:
            return ""
        lines = "\n".join(f"- {term} => {zh}" for term, zh in glossary.items())
        return f"\n\n专有名词表（必须使用表中译名，不得另译）：\n{lines}"

    @staticmethod
    def _format_scene_notes(
        batch: list[SubtitleItem], scene_notes: list[dict[str, Any]]
    ) -> str:
        """挑出与本批时间区间重叠的画面台账，作为翻译时的画面提示。"""
        if not scene_notes or not batch:
            return ""
        batch_start = batch[0].start
        batch_end = batch[-1].end
        picked: list[str] = []
        for note in scene_notes:
            start = _float_or(note.get("start"), 0.0)
            end = _float_or(note.get("end"), 0.0)
            text = str(note.get("note") or "").strip()
            if not text:
                continue
            if end < batch_start or start > batch_end:
                continue
            picked.append(f"- [{_fmt_ts(start)}~{_fmt_ts(end)}] {text}")
        if not picked:
            return ""
        return (
            "当前时段的画面与花字提示（可据此判断人名、花字与场景，勿输出本段）：\n"
            + "\n".join(picked)
        )

    # ---- 百炼 HTTP 适配 --------------------------------------------------

    @staticmethod
    def _apply_json_mode(payload: dict[str, Any]) -> dict[str, Any]:
        """按 ``KCLIP_LLM_JSON_MODE`` 决定是否给请求体加 JSON mode。

        默认**不加**：见 :data:`JSON_MODE_ENV` 处的实测——该参数在百炼文本模型上
        会把「要求 JSON 对象」反向诱导成裸数组，发布文案与 Pass 1.5 双双踩中。
        只有显式设 ``KCLIP_LLM_JSON_MODE=1`` 才恢复发送。

        Pass 1 视觉摘要与 Pass 2 批译**不使用**本方法（它们保留原有行为）：
        Pass 1 视觉摘要保留原有行为；Pass 2 批译自 v3.13.2 起同样使用本方法。
        """
        if env_flag(JSON_MODE_ENV, False):
            return {**payload, "response_format": {"type": "json_object"}}
        return {**payload}

    async def _request_chat(self, client: httpx.AsyncClient, payload: dict[str, Any]) -> str:
        """调用百炼 ``/chat/completions``，返回消息文本内容。

        - ``401/403/404``：立即抛 :class:`TranslatorError`（提示检查 Key / 地域 /
          模型名，**绝不打印 Key**），不重试；
        - ``429`` 与 ``5xx``、网络超时：按 1s → 2s → 4s 退避重试，耗尽后按服务
          错误抛出，由流水线转 FAILED；
        - ``400`` 且报错提及 ``enable_thinking``：去掉该字段重发一次，兼容老
          版本非思考模型；
        - ``400`` 且报错指向图片输入不支持：抛内部信号，由调用方降级为纯文本。
        """
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = dict(payload)
        attempt = 0
        while True:
            try:
                resp = await client.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                if attempt >= self.max_retries:
                    raise TranslatorError(
                        f"访问阿里云百炼失败（{type(exc).__name__}）："
                        f"{self._scrub(str(exc))}；base_url={self.base_url!r}"
                    ) from exc
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS[min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)])
                attempt += 1
                continue

            status = resp.status_code
            text = resp.text or ""
            if status == 200:
                return self._extract_content(text)

            if status in (401, 403, 404):
                model_name = body.get("model")
                # 404 的两种成因要分开说清：模型未开通 vs 端点/地域不对。
                # 「model_not_found」最常见——Key 所属业务空间没有开通该模型
                # （专属空间 sk-ws- 尤其容易踩），此时换模型而不是换 Key。
                if status == 404 and "model_not_found" in text.lower():
                    # 视觉模型（Pass 1）与批译模型（Pass 2）可能不同：
                    # 报错模型是 text_model 时要指向 KCLIP_LLM_TEXT_MODEL，
                    # 否则指向 KCLIP_LLM_MODEL——两条链路分开提示，避免改错变量。
                    if (
                        self.text_model != self.model
                        and model_name == self.text_model
                    ):
                        raise TranslatorError(
                            f"阿里云百炼返回 HTTP 404：当前业务空间未开通批译模型 "
                            f"{model_name!r}。请在仓库根 .env 里检查 "
                            f"KCLIP_LLM_TEXT_MODEL（Pass 2 纯文本批译模型），"
                            f"改成该空间已开通的纯文本模型（如 qwen-plus / qwen3-max），"
                            f"或先把它留空以复用视觉模型 {self.model!r}。"
                        )
                    raise TranslatorError(
                        f"阿里云百炼返回 HTTP 404：当前业务空间未开通模型 "
                        f"{model_name!r}。请在仓库根 .env 里用 KCLIP_LLM_MODEL "
                        f"切换到该空间已开通的模型（如 qwen3-vl-flash / "
                        f"qwen3-vl-plus / qwen-plus），"
                        f"或确认 DASHSCOPE_BASE_URL 指向正确地域。"
                    )
                raise TranslatorError(
                    f"阿里云百炼返回 HTTP {status}：请检查 DASHSCOPE_API_KEY 是否有效、"
                    f"DASHSCOPE_BASE_URL 地域是否匹配（当前 {self.base_url}）、"
                    f"以及模型名 {model_name!r} 是否可用。"
                )

            if status == 400:
                lowered = text.lower()
                if "enable_thinking" in lowered and "enable_thinking" in body:
                    logger.warning(
                        "百炼模型不接受 enable_thinking 参数，去掉后重发一次"
                    )
                    body = {k: v for k, v in body.items() if k != "enable_thinking"}
                    continue
                if any(hint in lowered for hint in _IMAGE_UNSUPPORTED_HINTS):
                    raise _ImagesUnsupportedError(self._scrub(text))
                raise TranslatorError(
                    f"阿里云百炼参数校验失败（HTTP 400）：{self._scrub(text)[:300]}"
                )

            if status == 429 or status >= 500:
                if attempt >= self.max_retries:
                    raise TranslatorError(
                        f"阿里云百炼服务暂时不可用（HTTP {status}），已重试 "
                        f"{self.max_retries} 次；base_url={self.base_url!r}"
                    )
                delay = _RETRY_BACKOFF_SECONDS[
                    min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                ]
                logger.warning(
                    "百炼返回 HTTP %s，%.1fs 后重试（第 %d 次）",
                    status, delay, attempt + 1,
                )
                await asyncio.sleep(delay)
                attempt += 1
                continue

            raise TranslatorError(
                f"阿里云百炼返回 HTTP {status}：{self._scrub(text)[:300]}"
            )

    @staticmethod
    def _extract_content(body_text: str) -> str:
        """从百炼响应体中取 ``choices[0].message.content``。"""
        try:
            body = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"百炼响应不是合法 JSON: {exc}") from exc
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("百炼响应缺少 choices")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            # 兼容多模态 content 分片形式。
            content = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise ValueError("百炼返回空 content")
        return content

    # ---- 解析与工具 ------------------------------------------------------

    @staticmethod
    def _parse_json_object(raw: str) -> dict[str, Any]:
        """解析模型输出为 JSON 对象（容忍 markdown 围栏与前后缀文字）。"""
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
            raise ValueError(f"期望 JSON 对象，实际得到 {type(parsed).__name__}")
        return parsed

    @staticmethod
    def _parse_translations(
        raw: str, required_ids: set[int], *, allow_bgm: bool = True
    ) -> dict[int, str | None]:
        """解析 ``{"translations": [{"id": int, "clean_src": str, "zh": str}]}``。

        三种返回口径都要兼容：

        - 正常行：取 ``zh`` / ``text`` / ``translation`` 中的文本字段；
        - **BGM 噪音行**：``clean_src == "[BGM]"`` 且 ``zh`` 为空串——这是 Pass 2
          判定"该行是片头 BGM / 纯噪音幻听"的显式信号，映射值记为 ``None``，
          由 :meth:`translate` 在收尾阶段整条剔除（不记入兜底 id）；
        - 其它空行：不进入映射，由调用方按"漏译"回退原文。

        兼容 ``zh`` / ``text`` / ``translation`` 三种文本字段名——模型在多轮
        上下文中常把字段写成 ``text``，只认 ``zh`` 会把整批判成「漏译」。
        """
        parsed = SubtitleTranslator._parse_json_object(raw)
        rows = parsed.get("translations")
        if not isinstance(rows, list):
            for key in ("items", "subtitles", "results", "data"):
                value = parsed.get(key)
                if isinstance(value, list):
                    rows = value
                    break
        if not isinstance(rows, list):
            raise ValueError("百炼响应缺少 translations 数组")

        mapping: dict[int, str | None] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                row_id = int(row["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if row_id not in required_ids:
                continue
            if _is_bgm_row(row):
                if allow_bgm:
                    # 显式 BGM 标记：映射为 None（translate 会保留行并尝试重译）。
                    mapping[row_id] = None
                    continue
                # allow_bgm=False：忽略 BGM 标记，若行里带了 zh 则照常采用，否则视为缺失。
                zh_val = ""
                for key in ("zh", "text", "translation"):
                    value = row.get(key)
                    if isinstance(value, str) and value.strip():
                        zh_val = value
                        break
                if zh_val.strip():
                    mapping[row_id] = zh_val
                continue
            text = ""
            for key in ("zh", "text", "translation"):
                value = row.get(key)
                if isinstance(value, str) and value.strip():
                    text = value
                    break
            if text.strip():
                mapping[row_id] = text
        return mapping

    @staticmethod
    def _resolve_ffmpeg() -> str | None:
        """解析可用的 ffmpeg（ffmpeg-full 优先，与 renderer.py 顺序一致）。"""
        for candidate in _FFMPEG_CANDIDATE_PATHS:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        return shutil.which("ffmpeg")

    @staticmethod
    def _keyframe_short_side() -> int:
        """关键帧短边像素，可用 ``KCLIP_KEYFRAME_SHORT_SIDE`` 覆盖。

        默认 720：日韩综艺画面的小字花字与人物名条在 360px 下基本不可辨，
        视觉模型只能猜，猜错即污染译文。
        """
        raw = os.environ.get(KEYFRAME_SHORT_SIDE_ENV, "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError:
                value = 0
            if value >= 240:
                return value
        return KEYFRAME_SHORT_SIDE

    @staticmethod
    def _max_keyframes() -> int:
        """关键帧张数上限，可用 ``KCLIP_MAX_KEYFRAMES`` 覆盖。

        默认 36：快节奏小品 20 张覆盖不到一半的时间点，喜剧语境总结会偏薄；
        下限 1 防止误配成 0 导致一帧都不抽。
        """
        raw = os.environ.get(MAX_KEYFRAMES_ENV, "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError:
                value = 0
            if value >= 1:
                return value
        return MAX_KEYFRAMES

    def _scrub(self, text: str) -> str:
        """把可能出现在异常文本中的 API Key 抹掉。"""
        if not self.api_key:
            return text
        return text.replace(self.api_key, "***")

    @staticmethod
    def _sanitize(text: str) -> str:
        """译文清洗：去首尾空白，把内部换行压成空格，避免破坏单行字幕。"""
        return text.strip().replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


# ---- 提示词 ---------------------------------------------------------------

# 语种档案：只影响提示词里对原片语言的称谓与措辞，翻译目标恒为简体中文。
_LANGUAGE_PROFILES: dict[str, dict[str, str]] = {
    "ko": {
        "role": "资深韩综字幕翻译",
        "task": "为中国观众翻译韩语综艺字幕",
        "content": "韩综",
        "script": "韩文",
    },
    "ja": {
        "role": "资深日综字幕翻译",
        "task": "为中国观众翻译日语综艺字幕",
        "content": "日综",
        "script": "日文",
    },
    "en": {
        "role": "资深英文视频字幕翻译",
        "task": "为中国观众翻译英文视频字幕",
        "content": "英文",
        "script": "英文",
    },
    "auto": {
        "role": "资深综艺字幕翻译",
        "task": "为中国观众翻译原片语种（韩语、日语或英语）的视频字幕",
        "content": "综艺",
        "script": "原片",
    },
}


def _normalize_source_language(language: str | None) -> str:
    """把语种参数归一到受支持的取值（ko / ja / en / auto），非法值回落 ``ko``。"""
    candidate = str(language or "").strip().lower()
    if candidate not in _LANGUAGE_PROFILES:
        return "ko"
    return candidate


def _language_profile(language: str | None) -> dict[str, str]:
    """取（归一后的）语种档案。"""
    return _LANGUAGE_PROFILES[_normalize_source_language(language)]


_VISUAL_SYSTEM_PROMPT_TEMPLATE = """你是{content}内容策划与字幕译者助理，负责在批量翻译前为整集建立「剧情背景 + 术语表 + 画面台账」。

你将看到若干张按时间顺序抽取的关键帧（每张前面有 [mm:ss] 时间标签），以及该视频的标题、简介、标签与部分字幕抽样。

请输出**一个 JSON 对象**，只包含以下三个字段：
{{
  "show_brief": "150~250 字的整集背景说明：节目类型、主要人物关系与称呼/语气（例如谁对谁用敬语或平语、喜剧角色反差人设）、说话人身份、笑点与语气基调",
  "auto_glossary": {{"{script}原词": "中文译名"}},
  "scene_notes": [{{"start": 0.0, "end": 60.0, "note": "该时间段的画面场景、人物动作，以及画面上出现的{script}花字或人名条"}}]
}}

要求：
1. 只输出 JSON，不要输出解释、markdown 代码块或多余文字；
2. auto_glossary 只收录反复出现、且直译会出错的专有名词（人名、节目专属称呼、梗、店名、绰号）；
3. scene_notes 的 start/end 为该画面台账覆盖的秒数区间，画面里的{script}花字请原样抄录；
4. 若某个字段没有可用信息，输出空字符串或空对象即可。""".strip()

_BATCH_SYSTEM_PROMPT_TEMPLATE = """你是{role}，{task}。

翻译风格要求：
1. 地道口语化、会接梗，符合中国网友的表达习惯，杜绝翻译腔与机翻味；
2. 译文长度贴合原句节奏，适合屏幕字幕快速阅读，不要自行扩写或加戏；
3. 敬语、语气词按中文口语习惯自然转化，不要逐字硬翻；
4. 结合全片背景简报与画面提示理解说话人、花字与反转语境；
5. 跨行连句自然分配：相邻两条{script}原文若明显是同一句话被时间轴拆成两行，
   请结合前后窗口语境，按中文自然阅读断句把意思顺畅分配到对应两行，
   避免每行硬凑成割裂的短句。

三条硬约束（违反即为不合格输出）：

A. **同音错字先纠偏再翻译**
   {script}原文是语音转写产物，必然存在同音/近音错词。请先结合全片背景简报、
   当前时段画面动作与前后文，判断这句话在剧情里真正说了什么，把错词还原成
   符合语境的正确词（例如抓人场景里被错听成"办手续"的词，应还原为"抓起来"
   再译），然后再意译。**严禁照着错字字面硬翻**——那会让译文与画面对不上。

B. **识别并剔除残余 BGM 幻听**
   与剧情完全无关、呈循环重复的英文/数字碎词（反复唱的歌词、重复数数、
   "2 ,000원 shine" 这类片头垫音幻听）是转写污染的产物，不是台词。
   这类行请输出：`"clean_src": "[BGM]"` 且 `"zh": ""`（中文译文留空）。
   拿不准时按正常台词处理，不要滥标 [BGM]。

C. **严禁跨行偷渡下文**
   后文原文只用于理解语气、指代与反转节奏。**绝不允许**把后文条目才出现的
   名词/动词/笑点提前塞进当前行的中文译文里；每一行只能翻译它自己那一段。

输出严格的 JSON 对象，形如：
{{"translations": [{{"id": 整数, "clean_src": "结合上下文纠偏后的原句（若判定为片头 BGM / 纯噪音幻听则填 [BGM]）", "zh": "地道中文译文（若为 [BGM] 则填空串）"}}]}}

只处理本批 id，不要输出上文、后文、解释、注释或 markdown 代码块。
__BRIEF_BLOCK__
__GLOSSARY_BLOCK__""".strip()


def _visual_system_prompt(language: str | None) -> str:
    """按语种生成 Pass 1 的 system 提示词。"""
    return _VISUAL_SYSTEM_PROMPT_TEMPLATE.format(**_language_profile(language))


def _batch_system_prompt(language: str | None) -> str:
    """按语种生成 Pass 2 的 system 提示词（不含简报/术语表区块）。"""
    return _BATCH_SYSTEM_PROMPT_TEMPLATE.format(**_language_profile(language))


_GLOBAL_SYSTEM_PROMPT_TEMPLATE = """你是{role}的译名统筹。你的任务**不是翻译**，而是通读全片剧本，
建立一份贯穿全片的统一译名与纠偏词典，供后续逐批翻译时统一参照。

背景：全片原文由语音识别（ASR）自动转写，**同一专名在不同位置常被听成不同写法**
（同音/近音错词），逐批翻译时各自为战就会译出多个不同中文名，观众会以为是不同的人。

请锁定以下三类词条：

(a) **全片核心人物 / 艺人 / 组合 / 节目常驻**
    结合视频标题、背景简报与前后文，判断剧中反复出现的人名、艺人、组合、固定
    角色。把**同一个人/组合的所有 ASR 错听变体**（含明显的同音写法、音译差异、
    漏字）全部指向同一个中文标准译名。例如：
      - `다희` / `다혜` / `다이` -> 李多熙
      - `유진스` -> NewJeans
      - `용엽` / `동엽` -> 申东烨
    括号里可以给必要备注。

(b) **本集核心游戏规则 / 综艺黑话 / 文化梗**
    酒桌游戏名、整集的核心游戏、电影梗、只有本节目才有的固定称呼。
    例如 `조합 게임` 其实是 `좋아 게임` 的错听，应锁定到该游戏的中文通名。

(c) **贯穿上下文的明显 ASR 同音误听**
    反复出现、且直译会闹笑话的词（不是人名也算）。只收**有证据的**，
    拿不准的宁可不收——错误的强制译名比不统一伤害更大。

输出**一个 JSON 对象**，只包含一个字段：
{{
  "global_glossary": {{"原片词或ASR错听写法": "统一中文译名（必要纠偏用简短括号备注）"}}
}}

要求：
1. 只输出 JSON，不要输出解释、markdown 代码块或多余文字；
2. 键名必须是**原片原文或它的 ASR 错听写法**（{script}），值必须是中文译名；
3. 每个错听变体都要**单独列一条键**，让它们全部映射到同一个中文名；
4. 若全片没有稳定的专名可锁定，输出 `{{"global_glossary": {{}}}}`；
5. 不要收录普通词汇、语气词与一次性提及的路人；
6. **顶层必须是 JSON 对象**，即整个回复以 `{{` 开头、以 `}}` 结尾，唯一键名是
   global_glossary；绝不可把词条数组或字幕行数组直接作为顶层输出。
""".strip()


def _global_system_prompt(language: str | None) -> str:
    """按语种生成 Pass 1.5 的 system 提示词。"""
    return _GLOBAL_SYSTEM_PROMPT_TEMPLATE.format(**_language_profile(language))


_PUBLISH_META_SYSTEM_PROMPT_TEMPLATE = """你是{content}短视频的运营文案专家，负责为二创成片写发布套件（标题 / 简介 / 标签）。

你会看到该视频的中文字幕抽样、原视频标题与简介标签、以及全片背景简报。

请输出**一个 JSON 对象**，只包含以下三个字段：
{{
  "titles": ["标题1", "标题2", "标题3"],
  "description": "视频简介正文",
  "tags": ["标签1", "标签2", "..."]
}}

各字段要求：

titles —— 恰好 3 条，每条 12~28 个简体中文字：
  1. 第一条走**反差悬念**：先抛一个违背预期的结论或问句，把好奇心顶到最高；
  2. 第二条走**搞笑吐槽**：用网友口吻吐槽最出圈的那个笑点，可带梗词；
  3. 第三条走**直接高能看点**：不绕弯，直接点明最抓人的看点是什么。
  三条必须紧扣真实剧情与台词，**不得编造人名、嘉宾、情节、数字**；
  不要用「震惊」「必看」「你不知道」这类已经被用烂的标题套路。

description —— 60~150 个简体中文字，恰好两段：
  第一段是前两句吸睛钩子（抛出冲突或笑点，让人愿意点开）；
  第二段交代剧情看点与嘉宾/角色背景，收在「值得看到最后」的理由上。
  适合抖音 / B站 / 小红书 / YouTube Shorts 直接发布，不要写「本期视频」「记得点赞」
  这类空话，也不要用 emoji 堆砌。

tags —— 6~10 个精准中文标签：
  涵盖节目名、艺人/角色译名、出圈梗词、内容类型（如「综艺」「爆笑」「解说」）；
  **不要带 # 号**，不要带空格，单条不超过 12 个字，不要重复，不要写泛词
  （如「视频」「好看」「推荐」）。

硬约束：
1. 只输出 JSON，不要输出解释、markdown 代码块或任何多余文字；
2. 全部使用简体中文（人名品牌可用通用中文译名）；
3. **顶层必须是 JSON 对象**，即整个回复以 `{{` 开头、以 `}}` 结尾，键名恰好是
   titles、description、tags 三个；**绝不可把 titles 数组直接作为顶层输出**；
4. 三个字段都必须有内容；某字段确实无信息可写时才留空。""".strip()


def _publish_meta_system_prompt(language: str | None) -> str:
    """按语种生成发布文案的 system 提示词。"""
    return _PUBLISH_META_SYSTEM_PROMPT_TEMPLATE.format(**_language_profile(language))


# ---- 小工具 ---------------------------------------------------------------


def _float_env(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _is_bgm_row(row: dict[str, Any]) -> bool:
    """判断 Pass 2 返回行是否为 BGM 噪音。

    只有 ``clean_src`` 被明确标成 ``[BGM]``（大小写、方括号内空格都容忍）时
    才算；``zh`` 是否为空不影响判定——模型偶尔会误填译文，仍然按噪音剔除。
    """
    clean_src = row.get("clean_src")
    if not isinstance(clean_src, str):
        return False
    normalized = clean_src.strip().strip("[]（）()").strip().casefold()
    return normalized == "bgm"


def _float_or(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _fmt_ts(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    return f"{int(seconds // 60):02d}:{int(seconds % 60):02d}"
