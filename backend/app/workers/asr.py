"""音频处理与语音转写阶段（Stage: AUDIO_PROCESSING + TRANSCRIBING）。

两段式结构：
1. :class:`AudioProcessor` 负责 ffmpeg 提取 16kHz 单声道 WAV，以及可选的
   demucs 人声分离（``--two-stems=vocals``），所有产物落在任务 workdir 内并
   在消费后立即删除；
2. :class:`KoreanASR` 负责调用 mlx-whisper 做**原片语种**转写，并把词级
   时间戳切分/合并为 :class:`~app.schemas.SubtitleItem` 列表。

语种支持（v3.0）：``ko`` 韩语 / ``ja`` 日语 / ``auto`` 由 whisper 自动检测。
语种影响三处：① 传给 mlx-whisper 的 ``language`` 参数（``auto`` 时**不传**，
让模型自行判定）；② 幻觉过滤的「含源语种文字」判定（韩文 + 日文假名 + 汉字，
避免日综台词被当幻觉误删）；③ 片段文本的拼接规则（日语无词间空格）。

内存安全铁律（16GB 统一内存的 M3）：
    mlx-whisper 加载 large-v3-turbo 后会长期占用数 GB 统一内存，且 Python
    进程内 ``del`` / gc 无法保证 MLX 缓冲区即时归还。因此转写**永远在独立
    Python 子进程**中执行（:data:`_WHISPER_RUNNER` 经 stdin 喂给
    ``sys.executable -``），JSON 结果落盘后由主进程读回；子进程一旦退出，
    macOS 立即回收其全部统一内存，主服务进程自身从不 import mlx_whisper。

与 downloader 同构：重依赖（mlx_whisper / demucs）均不在模块顶层导入，
缺失时抛出带安装指引的 :class:`ASRError` 而非裸 ImportError，使本模块在仅
安装 ffmpeg 的环境下仍可被导入、对纯函数后处理逻辑做单测。
"""

from __future__ import annotations

import asyncio
import difflib
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from ..schemas import SubtitleItem
from .vad import (
    detect_speech_segments,
    mute_non_speech_wav,
    slice_wav_segments,
    wav_duration_seconds,
)

logger = logging.getLogger(__name__)

# 同步进度回调：percent 为 0-100，负值表示总量未知的 indeterminate 进度；
# message 为人类可读阶段说明。语义与 downloader.ProgressHook 保持一致，
# 回调内部若需跨线程，由调用方（orchestrator）负责桥接回事件循环。
ProgressHook = Callable[[float, str], None]

# ---- 默认值与切分常量 -----------------------------------------------------

DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"
DEFAULT_LANGUAGE = "ko"
# auto = 由 whisper 自动检测语种（此时不向 mlx_whisper 传 language 参数）。
LANGUAGE_AUTO = "auto"
# 支持的原片语种白名单。
SUPPORTED_LANGUAGES = ("ko", "ja", "en", LANGUAGE_AUTO)

# ---- ASR 引擎路由（v3.1：云端高精度 + 本地回退）--------------------------

# 引擎标识：auto=按环境变量自动选；bailian_filetrans=百炼云端长音频；
# mlx_whisper=本地子进程转写（既有行为，始终保留为回退）。
ASR_ENGINE_AUTO = "auto"
ASR_ENGINE_BAILIAN = "bailian_filetrans"
ASR_ENGINE_MLX = "mlx_whisper"
ASR_ENGINE_CHOICES = (ASR_ENGINE_AUTO, ASR_ENGINE_BAILIAN, ASR_ENGINE_MLX)

# 百炼云端 ASR 默认模型（异步长音频接口）。
DEFAULT_BAILIAN_ASR_MODEL = "qwen3-asr-flash-filetrans"
# 云端 ASR 默认超时（秒）：长音频转写 + 百炼排队，给足余量。
DEFAULT_ASR_TIMEOUT = 600.0
# 百炼默认 base_url（与 translator / tts 保持同一套「取 origin」规则）。
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# 百炼异步 ASR 的两个端点（相对 origin 拼接）。
BAILIAN_ASR_TRANSCRIPTION_PATH = "/api/v1/services/audio/asr/transcription"
BAILIAN_ASR_TASK_PATH = "/api/v1/tasks/{task_id}"
# 异步任务轮询间隔（秒）。
BAILIAN_POLL_INTERVAL = 2.5
# 上传到中转服务前的本地临时 MP3 文件名（落在任务 workdir 内）。
_ASR_UPLOAD_MP3_NAME = "asr_upload.mp3"

# v3.13.2 整句切分默认值（更贴近自然说话节奏，避免一句话被切成碎片）：
# 单条字幕目标上限 6.0s（KCLIP_ASR_MAX_SEGMENT_SECONDS 可覆盖）。
MAX_SEGMENT_SECONDS = 6.0
# 弹性上限 8.0s（KCLIP_ASR_SOFT_MAX_SEGMENT_SECONDS）：句子尚未结束且语流连贯时
# 允许突破 MAX 继续吸收，直到遇到句末标点或触到软上限为止。
SOFT_MAX_SEGMENT_SECONDS = 8.0
# 词间停顿达到 0.85s 才视为自然句读优先断句（KCLIP_ASR_PAUSE_GAP_SECONDS）。
PAUSE_GAP_SECONDS = 0.85
# 短于 1.0s 的片段在合并 pass 中尝试与邻接片段合并（KCLIP_ASR_MIN_SEGMENT_SECONDS）。
MIN_SEGMENT_SECONDS = 1.0
# 相邻两条未以句末标点结尾、间隔小于该值且合并后不超过软上限时，合并成一句完整台词。
_UNFINISHED_MERGE_GAP_SECONDS = 0.6
# 时间戳保留精度，与 media_info 的三位小数风格一致。
_TIME_ROUND = 3


def _resolve_positive_seconds(env_name: str, default: float) -> float:
    """读取正数秒级环境变量；未设/非法/<=0 时回落到默认值。"""
    raw = os.environ.get(env_name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def resolve_max_segment_seconds() -> float:
    return _resolve_positive_seconds("KCLIP_ASR_MAX_SEGMENT_SECONDS", MAX_SEGMENT_SECONDS)


def resolve_soft_max_segment_seconds() -> float:
    return _resolve_positive_seconds("KCLIP_ASR_SOFT_MAX_SEGMENT_SECONDS", SOFT_MAX_SEGMENT_SECONDS)


def resolve_pause_gap_seconds() -> float:
    return _resolve_positive_seconds("KCLIP_ASR_PAUSE_GAP_SECONDS", PAUSE_GAP_SECONDS)


def resolve_min_segment_seconds() -> float:
    return _resolve_positive_seconds("KCLIP_ASR_MIN_SEGMENT_SECONDS", MIN_SEGMENT_SECONDS)


# ---- Whisper 幻觉过滤阈值 ------------------------------------------------

# v3.13.1 高召回：放宽置信度门槛，减少对轻声台词的误杀。
# no_speech_prob 超过该值，才判定为 BGM / 掌声 / 纯静音幻听（配合短片段/低置信条件）。
NO_SPEECH_PROB_THRESHOLD = 0.80
# avg_logprob 低于该值，才说明模型对该段的置信度极低（典型的幻觉段）。
AVG_LOGPROB_THRESHOLD = -1.6
# 段级文本在去除空白与标点后的字符数超过该值就不按“短片段”处理。
SHORT_SEGMENT_MAX_CHARS = 24
# 判定“孤立非源语种幻觉词”的时长与字符数上限（如片头的 Truck / MBC）。
ISOLATED_HALLUCINATION_MAX_SECONDS = 0.8
ISOLATED_HALLUCINATION_MAX_CHARS = 20
# ---- v3.13 幻听过滤增强：纯音乐装饰行 / 片尾 BGM 套话 / 重复循环 -----------

# 纯音乐 / 装饰符号行：整行只由这些符号、空白或标点组成时整行丢弃。
DECORATIVE_HALLUCINATION_SYMBOLS = "♪♫♩♬🎵🎶"
# 常见的片尾 / BGM 套话（归一化：小写 + 仅保留字母数字）。
_END_CARD_HALLUCINATION_PHRASES = (
    "시청해주셔서감사합니다",
    "구독과좋아요",
    "다음영상에서만나요",
    "mbc뉴스",
    "자막제공",
    "thankyouforwatching",
    "thanksforwatching",
    "subscribetomychannel",
    "ご視聴ありがとうございました",
)
# 套话过滤仅在低置信度时生效，避免误删真实台词。
_END_CARD_NO_SPEECH_THRESHOLD = 0.5
_END_CARD_AVG_LOGPROB_THRESHOLD = -0.8
_END_CARD_SIMILAR_RATIO = 0.9
# whisper segment.compression_ratio 超过该值视为重复循环幻觉。
LOOP_COMPRESSION_RATIO_THRESHOLD = 2.4
# ---- v3.2 字幕质量专项：句子级保留 + 鬼畜重复过滤 ------------------------

# 百炼 ``sentences[]`` 单句时长不超过该值时**整句原样保留**（不再拆词重拼），
# 彻底消灭 ``2 ,000원`` 这类假空格与 ``죄송합니`` / ``없어 | 얼굴`` 拦腰截断。
BAILIAN_SENTENCE_VERBATIM_SECONDS = 5.5
# 单句超过上面的上限时，才在句内寻找最大词间停顿点拆成 2~3 条自然短句；
# 停顿达到该阈值（秒）视为优先断点。
BAILIAN_SENTENCE_SPLIT_PAUSE_SECONDS = 0.35
# 单句最多拆成几条（再多就回到碎片字幕的老问题）。
BAILIAN_SENTENCE_MAX_PIECES = 3
# 拆分后每条片段的最短时长（秒）：低于它的断点不采纳，避免又切出碎片。
BAILIAN_SENTENCE_PIECE_MIN_SECONDS = 0.5
# 句内逗号（中/日/韩/英）——句内停顿的次级断点。
_SENTENCE_COMMA_CHARS = "、，,"
# 词尾需要剥离 / 复位的句读标点（百炼把 punctuation 拼在词后）。
_TOKEN_PUNCT_CHARS = ".,!?~…·、。！？\"'"
# 周期性重复（鬼畜刷屏）检测：短语最多包含的词数。
REPETITION_MAX_PHRASE_TOKENS = 4
# 周期性重复检测的最少词数：短于它的句子不判（保留 ``빨리 빨리`` 等真实重叠词）。
REPETITION_MIN_TOKENS = 4
# 循环片段占整段词数的比例达到该值，整段判为片头 BGM / 垫音幻听。
REPETITION_COVERAGE_THRESHOLD = 0.6
# 纯非源语种单句（全英文 / 数字 / 符号）的时长上限：短于它直接丢弃。
NON_SOURCE_SEGMENT_MAX_SECONDS = 3.0
# 源语种文字字符：韩文（音节 / 谚文字母 / 兼容字母）+ 日文（平假名 / 片假名）
# + 常用汉字。只要含其一就视为「含源语种文字」，不会被当成幻觉误删——
# 日综台词若按纯韩文规则过滤，整句日文会被当成片头外文碎片丢掉。
_SOURCE_TEXT_RE = re.compile(
    "[가-힣ᄀ-ᇿ"
    "㄰-㆏"
    "぀-ゟ゠-ヿ"
    "一-鿿]"
)
# 日文假名（平假名 / 片假名），用于判定片段是否按日文规则紧凑拼接。
_KANA_RE = re.compile("[぀-ゟ゠-ヿ]")
# 源语种文字的**公开**入口：韩文谚文 + 日文假名 + 汉字。
# orchestrator 侧用它把 ``initial_prompt`` 里的纯英文频道/标题片段过滤掉
# （英文前缀会毒害 mlx-whisper 的自回归先验，诱发拉丁字母幻觉）。
SOURCE_SCRIPT_RE = _SOURCE_TEXT_RE
# 句末标点，用于判断词是否给句子收了尾。
_SENTENCE_END_CHARS = ".?!…。？！"
# 判断语流是否连贯的词间间隔上限（秒）。
_COHERENT_GAP_SECONDS = 0.25
# 过短片段向前贴靠时允许的最大词间间隔（秒）。
_TAIL_ATTACH_GAP_SECONDS = 0.35

# ---- v3.3 时间轴整形（收尾统一清理闪屏碎词与时间戳重叠）-------------------

# 时长低于该值的条目在整形阶段尝试并入邻接条目。百炼 ``sentences[]`` 出现
# ``begin_time == end_time`` 时，:func:`_append_item` 只兜底补 50ms，于是
# ``오케이.`` / ``아.`` / ``어!`` 这类单字应答会在成片上一闪而过。
SHORT_ITEM_ATTACH_SECONDS = 0.7
# 邻接合并允许的最大词间间隔（秒）。与 ``_TAIL_ATTACH_GAP_SECONDS`` 同量级。
SHORT_ITEM_ATTACH_GAP_SECONDS = 0.35
# 合并后的条目时长上限（秒）：超过它宁可留两条，也不造出一坨长句。
SHORT_ITEM_ATTACH_MAX_SECONDS = 4.5
# 独立超短条的最小可视时长（秒）：低于它的条目向右延长 end。
MIN_VISIBLE_SECONDS = 0.6
# 延长 end 时给下一条留的最小间隙（秒），避免把下一条压出零时长。
MIN_VISIBLE_GUARD_SECONDS = 0.02
# 防重叠时把 ``prev.end`` 收缩到 ``curr.start`` 的前提：prev 仍不短于该值。
OVERLAP_MIN_PREV_SECONDS = 0.25
# 防重叠时顺延 ``curr.start`` 后，curr 至少保留的时长（秒）。
OVERLAP_MIN_CURR_SECONDS = 0.05

# 提取 WAV 的固定文件名与 demucs 工作目录名（都在任务 workdir 内）。
_WAV_NAME = "audio_16k.wav"
_VOCALS_NAME = "vocals_16k.wav"
_DEMUCS_DIR = "demucs_stems"

# ffmpeg 回退候选路径：PATH 未命中时按序探测，ffmpeg-full 优先（与 renderer.py
# 的 macOS 路径约定保持一致）。音频提取用不到 drawtext/ass，故此处只校验
# “存在且可执行”，不做滤镜能力探测。
_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
)


class ASRError(RuntimeError):
    """音频/转写阶段的统一异常类型，便于 orchestrator 区分失败来源。"""


# ---- 独立子进程内执行的转写脚本 -------------------------------------------
# 说明：
# - 通过 ``python -`` 从 stdin 执行，argv 依次为 wav 路径 / 输出 JSON 路径 /
#   模型 repo / 语言代码 / 可选 initial_prompt（见 KoreanASR._run_whisper_subprocess）；
# - 只在子进程内 import mlx_whisper，主服务进程永不加载该库；
# - condition_on_previous_text=False 切断段间自回归，是抑制重复幻觉最有效的
#   运行期开关；词级重复与静音幻觉再由主进程后处理兜底；
# - initial_prompt 用节目专名/频道/人名给模型一点"语料风格"先验，显著降低
#   专有名词被音译成乱码的概率；为空则完全不传该参数；
# - 结果写入指定 JSON 文件而非 stdout，避免 mlx/tqdm 的日志污染解析。
_WHISPER_RUNNER = r'''
import json
import math
import os
import sys

import mlx_whisper


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return value


wav_path, out_json, model_name, language = sys.argv[1:5]
initial_prompt = sys.argv[5] if len(sys.argv) > 5 else ""

kwargs = {}
if initial_prompt.strip():
    kwargs["initial_prompt"] = initial_prompt

# auto / 空串 = 由模型自动检测语种：此时**不传** language 参数
# （传 None 会强制走多语种转写并输出英文标签，反而降低准确率）。
language = (language or "").strip()
if language and language != "auto":
    kwargs["language"] = language

result = mlx_whisper.transcribe(
    wav_path,
    path_or_hf_repo=model_name,
    word_timestamps=True,
    condition_on_previous_text=False,
    no_speech_threshold=_env_float("KCLIP_ASR_NO_SPEECH_THRESHOLD", 0.85),
    logprob_threshold=_env_float("KCLIP_ASR_LOGPROB_THRESHOLD", -1.5),
    compression_ratio_threshold=2.4,
    **kwargs,
)
with open(out_json, "w", encoding="utf-8") as fh:
    json.dump(result, fh, ensure_ascii=False)
'''


class AudioProcessor:
    """ffmpeg 音频提取与可选 demucs 人声分离，全部以隔离子进程执行。"""

    def __init__(
        self,
        ffmpeg_bin: str = "ffmpeg",
        demucs_bin: str = "demucs",
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.demucs_bin = demucs_bin
        # 惰性解析结果缓存：ffmpeg 绝对路径在进程内只探测一次。
        self._resolved_ffmpeg: str | None = None

    def _resolve_ffmpeg(self) -> str:
        """解析可用的 ffmpeg 可执行路径，PATH 未命中时回退 macOS 候选绝对路径。

        顺序：显式传入的绝对路径优先；否则依次探测 :data:`_FFMPEG_CANDIDATE_PATHS`
        （**ffmpeg-full 优先**），最后才回退 ``shutil.which("ffmpeg")``。
        返回第一个存在且可执行的候选；全部不可达时抛带修复指引的
        :class:`ASRError`。提取与人声归一两个调用点共用，保证行为一致。

        与 ``renderer.py`` 的候选顺序严格一致：同一台机器上音频提取与
        成片渲染必须落在同一个 ffmpeg 二进制上，否则状态栏显示的能力与
        实际执行的能力会各说各话。
        """
        if self._resolved_ffmpeg is not None:
            return self._resolved_ffmpeg

        checked = [self.ffmpeg_bin]
        # 显式传入绝对路径时优先尊重它（调用方已明确指定）。
        if os.path.isabs(self.ffmpeg_bin):
            if Path(self.ffmpeg_bin).is_file() and os.access(self.ffmpeg_bin, os.X_OK):
                self._resolved_ffmpeg = self.ffmpeg_bin
                return self._resolved_ffmpeg

        for candidate in _FFMPEG_CANDIDATE_PATHS:
            checked.append(candidate)
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                self._resolved_ffmpeg = candidate
                logger.info("使用候选 ffmpeg 路径: %s", candidate)
                return candidate

        resolved = shutil.which(self.ffmpeg_bin)
        if resolved:
            self._resolved_ffmpeg = resolved
            return resolved

        raise ASRError(
            "未找到 ffmpeg 可执行文件，已检查: "
            + ", ".join(checked)
            + "。修复: brew install ffmpeg（需要字幕滤镜可装 ffmpeg-full），"
            "或在构造 AudioProcessor 时显式传入 ffmpeg_bin 绝对路径。"
        )

    def resolve_ffmpeg(self) -> str:
        """公开入口：返回可用的 ffmpeg 可执行路径（找不到时抛 ASRError）。

        与 :meth:`_resolve_ffmpeg` 同源，差别仅在于可见性——云端 ASR 引擎
        需要复用同一套 ffmpeg 路径解析规则，避免「压缩用的 ffmpeg」与
        「渲染用的 ffmpeg」不是同一个二进制。
        """
        return self._resolve_ffmpeg()

    async def extract_wav(
        self,
        source_path: Path,
        workdir: Path,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """从源视频提取 16kHz 单声道 16-bit PCM WAV（whisper 标准输入）。"""
        source_path = Path(source_path)
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        if not source_path.is_file():
            raise ASRError(f"源视频不存在: {source_path}")
        ffmpeg_bin = self._resolve_ffmpeg()

        wav_path = workdir / _WAV_NAME
        # -vn 丢弃视频流；-ac 1 单声道；-ar 16000 16kHz；pcm_s16le 无损 PCM，
        # 避免压缩编码在转写前引入额外 artifacts。
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(source_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            "-progress",
            "pipe:1",
            "-nostats",
            str(wav_path),
        ]
        if on_progress:
            on_progress(-1.0, "正在提取 16kHz 单声道音频")
        await self._run_ffmpeg_like(cmd, workdir, label="ffmpeg 音频提取")
        if not wav_path.is_file() or wav_path.stat().st_size == 0:
            raise ASRError(f"音频提取失败或输出为空: {wav_path}")
        if on_progress:
            on_progress(10.0, "音频提取完成")
        logger.info("16kHz WAV 提取完成: %s", wav_path)
        return wav_path

    async def separate_vocals(
        self,
        wav_path: Path,
        workdir: Path,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """demucs 人声分离，返回 16kHz 单声道人声音轨，临时 stems 立即删除。

        demucs 输出结构为 ``<out>/<model>/<track_stem>/{vocals,no_vocals}.wav``，
        其中 model/track 目录取决于 demucs 版本与输入文件名，故用 rglob 定位
        ``vocals.wav``；拿到人声后整体删除 stems 目录（含伴奏 no_vocals.wav），
        再用 ffmpeg 统一转回 16kHz 单声道，保证转写输入规格一致。
        """
        wav_path = Path(wav_path)
        workdir = Path(workdir)
        if not wav_path.is_file():
            raise ASRError(f"待分离音频不存在: {wav_path}")

        stems_root = workdir / _DEMUCS_DIR
        if stems_root.exists():
            shutil.rmtree(stems_root, ignore_errors=True)
        stems_root.mkdir(parents=True, exist_ok=True)

        # 优先 PATH 中的 demucs 可执行文件；缺失时回退当前解释器 -m demucs，
        # 兼容只在 venv 内安装、未暴露 console_script 的环境。
        demucs_cmd: list[str]
        if shutil.which(self.demucs_bin):
            demucs_cmd = [self.demucs_bin]
        else:
            if importlib.util.find_spec("demucs") is None:
                raise ASRError(
                    "未找到 demucs，请在需要人声分离时执行 "
                    "pip install demucs（会引入 torch，仅 demucs_enabled=True 时需要）"
                )
            demucs_cmd = [sys.executable, "-m", "demucs"]

        cmd = demucs_cmd + [
            "--two-stems=vocals",
            "-o",
            str(stems_root),
            str(wav_path),
        ]
        if on_progress:
            on_progress(-1.0, "demucs 正在分离人声轨")
        try:
            await self._run_ffmpeg_like(cmd, workdir, label="demucs 人声分离")
            vocals = next(stems_root.rglob("vocals.wav"), None)
            if vocals is None or not vocals.is_file():
                raise ASRError("demucs 结束但未定位到 vocals.wav 人声音轨")

            vocals_16k = workdir / _VOCALS_NAME
            convert_cmd = [
                self._resolve_ffmpeg(),
                "-y",
                "-i",
                str(vocals),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(vocals_16k),
            ]
            await self._run_ffmpeg_like(convert_cmd, workdir, label="人声轨规格归一")
        finally:
            # 铁律：分离结束立即删除伴奏与整个临时 stems 目录，释放硬盘空间。
            shutil.rmtree(stems_root, ignore_errors=True)

        if not vocals_16k.is_file() or vocals_16k.stat().st_size == 0:
            raise ASRError(f"人声轨归一失败或输出为空: {vocals_16k}")
        if on_progress:
            on_progress(14.0, "人声分离完成，临时 stems 已清理")
        logger.info("demucs 人声分离完成: %s", vocals_16k)
        return vocals_16k

    async def _run_ffmpeg_like(
        self, cmd: list[str], workdir: Path, label: str
    ) -> tuple[str, str]:
        """统一的子进程执行器：非零退出即归一化为 ASRError 并保留尾部日志。"""
        logger.debug("%s: %s", label, " ".join(cmd))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            tail = stderr_b.decode("utf-8", "replace")[-800:]
            raise ASRError(
                f"{label}失败(退出码 {proc.returncode}): {' '.join(cmd)}\n{tail}"
            )
        return (
            stdout_b.decode("utf-8", "replace"),
            stderr_b.decode("utf-8", "replace"),
        )


def _bool_env(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off", "none", "disabled")


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(float(seconds))))
    return f"{total // 60}:{total % 60:02d}"


def _shift_segments(segments: list[Any], offset: float) -> list[dict[str, Any]]:
    """把子片段 whisper segments（含 words）的时间戳整体加上原片偏移。"""
    shifted: list[dict[str, Any]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        seg = dict(segment)
        seg["start"] = _to_float(seg.get("start")) + offset
        seg["end"] = _to_float(seg.get("end")) + offset
        words = seg.get("words")
        if isinstance(words, list):
            new_words: list[Any] = []
            for word in words:
                if isinstance(word, dict):
                    item = dict(word)
                    item["start"] = _to_float(word.get("start")) + offset
                    item["end"] = _to_float(word.get("end")) + offset
                    new_words.append(item)
            seg["words"] = new_words
        shifted.append(seg)
    return shifted


class KoreanASR:
    """原片语种转写编排器：隔离子进程跑 mlx-whisper，主进程做字幕切分后处理。"""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        language: str = DEFAULT_LANGUAGE,
        ffmpeg_bin: str = "ffmpeg",
        demucs_bin: str = "demucs",
        python_bin: str | None = None,
    ) -> None:
        self.model_name = model_name
        # 实例级默认语种；单次调用可用 language 参数覆盖。
        self.language = language
        # 默认复用当前解释器，保证子进程与服务共享同一 venv（mlx_whisper 装在其中）。
        self.python_bin = python_bin or sys.executable
        self.audio = AudioProcessor(ffmpeg_bin=ffmpeg_bin, demucs_bin=demucs_bin)

    def _resolve_language(self, language: str | None) -> str:
        """确定本次转写使用的语种：显式参数 > 实例默认 > ``ko``。

        非白名单值（空串、拼错、历史脏数据）一律回落到 ``ko``，绝不把非法
        值透传给 mlx-whisper。
        """
        candidate = (language or self.language or DEFAULT_LANGUAGE).strip().lower()
        if candidate not in SUPPORTED_LANGUAGES:
            return DEFAULT_LANGUAGE
        return candidate

    async def transcribe(
        self,
        source_path: Path,
        workdir: Path,
        demucs_enabled: bool = False,
        on_progress: ProgressHook | None = None,
        language: str | None = None,
    ) -> list[SubtitleItem]:
        """完整转写流程，返回 ``zh=""`` 的原文字幕列表，id 从 0 递增。"""
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        effective_language = self._resolve_language(language)

        # 登记本次产生的全部临时音频文件，finally 中无条件删除，失败也不留垃圾。
        temp_files: list[Path] = []
        raw_json: Path | None = None
        try:
            wav = await self.audio.extract_wav(source_path, workdir, on_progress)
            temp_files.append(wav)

            if demucs_enabled:
                vocals = await self.audio.separate_vocals(wav, workdir, on_progress)
                temp_files.append(vocals)
                wav = vocals

            raw_json = workdir / f".whisper_raw_{uuid.uuid4().hex}.json"
            raw = await self._run_whisper_subprocess(
                wav, raw_json, on_progress, language=effective_language
            )
            items = build_subtitles(raw, language=effective_language)
            if on_progress:
                on_progress(100.0, f"转写完成，共 {len(items)} 条字幕")
            logger.info("语音转写完成（语种 %s）: %d 条字幕", effective_language, len(items))
            return items
        finally:
            # 转写结束（成功或失败）立即删除临时 WAV，节省 512GB SSD 空间；
            # 子进程此刻已退出，其占用的统一内存已由 macOS 回收。
            for path in temp_files:
                path.unlink(missing_ok=True)
            if raw_json is not None:
                raw_json.unlink(missing_ok=True)

    async def transcribe_audio(
        self,
        wav_path: Path,
        workdir: Path,
        on_progress: ProgressHook | None = None,
        initial_prompt: str | None = None,
        language: str | None = None,
        vad_enabled: bool | None = None,
        demucs_enabled: bool | None = None,
    ) -> list[SubtitleItem]:
        """对**已准备好的** 16kHz WAV 直接转写，返回 ``zh=""`` 的原文字幕。

        与 :meth:`transcribe` 的差别只有一处：不再自行提取音频、也不删除
        输入 WAV——音频的生命周期由调用方（编排层）掌管。这样 AUDIO_PROCESSING
        阶段产出的标准音频可以被 TRANSCRIBING 阶段直接复用，避免同一份视频
        跑两遍 ffmpeg 音频提取。

        ``initial_prompt`` 会透传给 mlx-whisper，给出节目专名/频道/人名等先验，
        降低专有名词被音译成乱码的概率；为空则不传该参数。

        ``language`` 指定原片语种（``ko`` / ``ja`` / ``auto``）；``auto`` 时
        不向 mlx-whisper 传 language 参数，由模型自动检测。

        原始 whisper JSON 仍在 finally 中无条件删除。
        """
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        wav_path = Path(wav_path)
        if not wav_path.is_file():
            raise ASRError(f"待转写的音频不存在: {wav_path}")
        effective_language = self._resolve_language(language)
        # VAD 开关：显式参数优先；未传时读 env KCLIP_ASR_VAD（默认 True）。
        use_vad = (
            _bool_env("KCLIP_ASR_VAD", True) if vad_enabled is None else bool(vad_enabled)
        )

        raw_json: Path | None = None
        vad_dir: Path | None = None
        # v3.13.1 诊断统计：默认值对应「VAD 关闭 / 未检出语音」。
        vad_label = "off"
        vad_segments_count = 0
        vad_kept_seconds = 0.0
        vad_duration = 0.0
        try:
            if use_vad:
                segments, backend = await asyncio.to_thread(
                    detect_speech_segments, wav_path, return_backend=True
                )
                duration = await asyncio.to_thread(wav_duration_seconds, wav_path)
                vad_label = backend
                vad_duration = duration
                if segments:
                    kept = sum(max(0.0, e - s) for s, e in segments)
                    pct = (kept / duration * 100.0) if duration > 0 else 0.0
                    vad_segments_count = len(segments)
                    vad_kept_seconds = kept
                    logger.info(
                        "VAD 语音活动检测（%s）：%s → %d 段 / %.1fs (%.1f%%)",
                        backend, _format_duration(duration), len(segments), kept, pct,
                    )
                    vad_dir = workdir / f".vad_segments_{uuid.uuid4().hex[:8]}"
                    slices = await asyncio.to_thread(
                        slice_wav_segments, wav_path, segments, vad_dir
                    )
                    raw_segments: list[dict[str, Any]] = []
                    for seg_start, _seg_end, seg_wav in slices:
                        seg_json = workdir / f".whisper_seg_{uuid.uuid4().hex}.json"
                        try:
                            seg_raw = await self._run_whisper_subprocess(
                                seg_wav, seg_json, on_progress,
                                initial_prompt=initial_prompt,
                                language=effective_language,
                            )
                        finally:
                            seg_json.unlink(missing_ok=True)
                        raw_segments.extend(
                            _shift_segments(seg_raw.get("segments") or [], float(seg_start))
                        )
                    items = build_subtitles(
                        {"segments": raw_segments}, language=effective_language
                    )
                    self._log_asr_stats(
                        demucs_enabled=demucs_enabled,
                        vad_label=vad_label,
                        segment_count=vad_segments_count,
                        kept_seconds=vad_kept_seconds,
                        duration=vad_duration,
                        raw_segments=raw_segments,
                        items=items,
                        language=effective_language,
                    )
                    if on_progress:
                        on_progress(100.0, f"转写完成，共 {len(items)} 条字幕")
                    logger.info(
                        "VAD 分段转写完成（语种 %s）：%d 段语音 → %d 条字幕",
                        effective_language, len(slices), len(items),
                    )
                    return items
                logger.warning(
                    "VAD 未检出任何语音段（%s，原片 %s），回退整片转写以避免漏掉极低音量内容",
                    backend, _format_duration(duration),
                )
                vad_label = f"{backend}(回退整片)"

            raw_json = workdir / f".whisper_raw_{uuid.uuid4().hex}.json"
            raw = await self._run_whisper_subprocess(
                wav_path, raw_json, on_progress,
                initial_prompt=initial_prompt,
                language=effective_language,
            )
            items = build_subtitles(raw, language=effective_language)
            raw_segments = raw.get("segments") or []
            self._log_asr_stats(
                demucs_enabled=demucs_enabled,
                vad_label=vad_label,
                segment_count=vad_segments_count,
                kept_seconds=vad_kept_seconds,
                duration=vad_duration,
                raw_segments=raw_segments if isinstance(raw_segments, list) else [],
                items=items,
                language=effective_language,
            )
            if on_progress:
                on_progress(100.0, f"转写完成，共 {len(items)} 条字幕")
            logger.info("语音转写完成（语种 %s）: %d 条字幕", effective_language, len(items))
            return items
        finally:
            if raw_json is not None:
                raw_json.unlink(missing_ok=True)
            if vad_dir is not None:
                # 铁律：临时子 WAV 目录在成功/失败路径都彻底清理。
                shutil.rmtree(vad_dir, ignore_errors=True)

    def _log_asr_stats(
        self,
        *,
        demucs_enabled: bool | None,
        vad_label: str,
        segment_count: int,
        kept_seconds: float,
        duration: float,
        raw_segments: list[Any],
        items: list[SubtitleItem],
        language: str,
    ) -> None:
        """v3.13.1 诊断日志：一行看清 VAD / whisper 原始段 / 过滤丢弃 / 最终字幕各层损耗。"""
        pct = (kept_seconds / duration * 100.0) if duration > 0 else 0.0
        if demucs_enabled is None:
            demucs_text = "unknown"
        else:
            demucs_text = "true" if demucs_enabled else "false"
        raw_count = len(raw_segments)
        dropped = sum(
            1
            for seg in raw_segments
            if isinstance(seg, dict) and _is_segment_dropped(seg, language)
        )
        logger.info(
            "ASR 统计：engine=mlx_whisper model=%s demucs=%s vad=%s（检出 %d 段 / %.1fs / %.1f%%）"
            " whisper原始段=%d 过滤丢弃=%d 最终字幕=%d",
            self.model_name, demucs_text, vad_label, segment_count, kept_seconds, pct,
            raw_count, dropped, len(items),
        )

    async def _run_whisper_subprocess(
        self,
        wav_path: Path,
        out_json: Path,
        on_progress: ProgressHook | None = None,
        initial_prompt: str | None = None,
        language: str = DEFAULT_LANGUAGE,
    ) -> dict[str, Any]:
        """在独立 Python 子进程中执行 mlx-whisper，读回 JSON 转写结果。"""
        # 前置依赖探测：缺库直接给安装指引，避免起一个必然 ImportError 的子进程。
        if importlib.util.find_spec("mlx_whisper") is None:
            raise ASRError(
                "未安装 mlx_whisper，请先执行 pip install -r backend/requirements.txt"
            )
        if not Path(wav_path).is_file():
            raise ASRError(f"送入转写的 WAV 不存在: {wav_path}")

        if on_progress:
            on_progress(-1.0, f"启动隔离转写子进程（模型 {self.model_name}）")
        # initial_prompt 仅在非空时作为第 5 个 argv 传入子进程，避免改变既有
        # 调用约定（argv 长度不同 → 子进程脚本按 len(sys.argv) 判断）。
        argv = [
            self.python_bin,
            "-",  # 从 stdin 读取转写脚本
            str(wav_path),
            str(out_json),
            self.model_name,
            language,
        ]
        prompt = (initial_prompt or "").strip()
        if prompt:
            argv.append(prompt)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_b = await proc.communicate(input=_WHISPER_RUNNER.encode("utf-8"))
        if proc.returncode != 0:
            raise ASRError(
                "mlx-whisper 子进程异常退出"
                f"(退出码 {proc.returncode}): "
                f"{stderr_b.decode('utf-8', 'replace')[-800:]}"
            )
        if not out_json.is_file():
            raise ASRError("转写子进程未产出 JSON 结果文件")
        try:
            return json.loads(out_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ASRError(f"转写结果 JSON 无法解析: {exc}") from exc


# ---- ASR 引擎路由 --------------------------------------------------------


def resolve_asr_engine(env: Mapping[str, str] | None = None) -> str:
    """按环境变量决定本次使用哪个 ASR 引擎。

    规则（与产品约定一致）：

    - ``KCLIP_ASR_ENGINE=mlx_whisper``：强制本地子进程转写；
    - ``KCLIP_ASR_ENGINE=bailian_filetrans``：强制云端百炼长音频转写，
      **缺 Key、缺中转地址或缺中转 Token 直接抛 ASRError**（明确指引，
      不静默降级——显式指定却跑不到用户要的引擎，是最糟糕的失败方式）；
    - ``KCLIP_ASR_ENGINE=auto``（默认）：``DASHSCOPE_API_KEY``、
      ``KCLIP_ASR_RELAY_URL``、``KCLIP_ASR_RELAY_TOKEN`` **三项都非空**
      才走云端，否则回退本地 mlx-whisper。

    未知取值一律按 ``auto`` 处理。
    """
    source: Mapping[str, str] = env if env is not None else os.environ
    raw = (source.get("KCLIP_ASR_ENGINE") or ASR_ENGINE_AUTO).strip().lower()
    api_key = (
        source.get("DASHSCOPE_API_KEY") or source.get("KCLIP_LLM_API_KEY") or ""
    ).strip()
    relay_url = (source.get("KCLIP_ASR_RELAY_URL") or "").strip()
    relay_token = (source.get("KCLIP_ASR_RELAY_TOKEN") or "").strip()

    if raw == ASR_ENGINE_MLX:
        return ASR_ENGINE_MLX
    if raw == ASR_ENGINE_BAILIAN:
        missing: list[str] = []
        if not api_key:
            missing.append("DASHSCOPE_API_KEY")
        if not relay_url:
            missing.append("KCLIP_ASR_RELAY_URL")
        if not relay_token:
            missing.append("KCLIP_ASR_RELAY_TOKEN")
        if missing:
            raise ASRError(
                "已指定 KCLIP_ASR_ENGINE=bailian_filetrans，但缺少: "
                + "、".join(missing)
                + "。请在根目录 .env 中补齐（百炼 Key 见 DASHSCOPE_API_KEY，"
                "中转服务地址形如 http://<VPS_IP>:8089，"
                "中转服务 Token 见 KCLIP_ASR_RELAY_TOKEN，需与 VPS 上 "
                "/etc/kclip-asr-relay.env 的 RELAY_TOKEN 一致），"
                "或改用 KCLIP_ASR_ENGINE=mlx_whisper 走本地转写。"
            )
        return ASR_ENGINE_BAILIAN

    if api_key and relay_url and relay_token:
        return ASR_ENGINE_BAILIAN
    return ASR_ENGINE_MLX


def derive_asr_transcription_url(base_url: str) -> str:
    """从百炼 base_url 推导异步 ASR 提交端点。

    ``https://dashscope.aliyuncs.com/compatible-mode/v1`` →
    ``https://dashscope.aliyuncs.com/api/v1/services/audio/asr/transcription``。
    规则与 :func:`app.workers.tts.derive_tts_url` 完全一致（只取 scheme+netloc）。
    """
    return f"{_asr_origin(base_url)}{BAILIAN_ASR_TRANSCRIPTION_PATH}"


def derive_asr_task_url(base_url: str) -> str:
    """从百炼 base_url 推导异步任务轮询端点模板（含 ``{task_id}`` 占位）。"""
    return f"{_asr_origin(base_url)}{BAILIAN_ASR_TASK_PATH}"


def _asr_origin(base_url: str) -> str:
    """取 base_url 的 ``scheme://netloc`` 部分。"""
    raw = (base_url or "").strip().rstrip("/")
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""
    if not origin:
        parsed = urlparse(DEFAULT_BASE_URL)
        origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin


class BailianFileTransASR:
    """云端高精度 ASR：百炼 ``qwen3-asr-flash-filetrans`` + VPS 临时音频中转。

    为什么需要 VPS 中转：百炼的长音频 ASR 是**异步**接口，提交任务必须给
    一个公网可下载的 ``file_url``，由百炼服务器主动来拉。本机（Mac）没有稳定
    公网入口，于是先把压缩后的 MP3 传到一台有公网 IP 的 VPS 换取一次性直链，
    转写结束后立刻删除。

    铁律：

    1. **绝对清理**：无论百炼成功、超时还是抛异常，``finally`` 里必定调用
       中转服务的 ``DELETE /files/<file_id>``，并删除本地临时 MP3；
    2. **脱敏**：所有日志与异常文本中的 API Key / 中转 Token 一律替换为 ``***``；
    3. **本地回退**：本引擎不可用时，调用方（编排层）按
       :func:`resolve_asr_engine` 的规则回退到 mlx-whisper。
    """

    def __init__(
        self,
        api_key: str | None = None,
        relay_url: str | None = None,
        relay_token: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        asr_url: str | None = None,
        timeout: float | None = None,
        ffmpeg_bin: str = "ffmpeg",
    ) -> None:
        self.api_key = (
            api_key
            or os.environ.get("DASHSCOPE_API_KEY")
            or os.environ.get("KCLIP_LLM_API_KEY")
            or ""
        ).strip()
        self.relay_url = (
            relay_url or os.environ.get("KCLIP_ASR_RELAY_URL") or ""
        ).strip().rstrip("/")
        self.relay_token = (
            relay_token or os.environ.get("KCLIP_ASR_RELAY_TOKEN") or ""
        ).strip()
        self.model = (
            os.environ.get("KCLIP_ASR_BAILIAN_MODEL") or model
            or DEFAULT_BAILIAN_ASR_MODEL
        ).strip() or DEFAULT_BAILIAN_ASR_MODEL
        self.base_url = (
            base_url
            or os.environ.get("DASHSCOPE_BASE_URL")
            or os.environ.get("KCLIP_LLM_BASE_URL")
            or DEFAULT_BASE_URL
        ).strip().rstrip("/")
        explicit_url = (asr_url or os.environ.get("DASHSCOPE_ASR_URL") or "").strip()
        self.transcription_url = explicit_url or derive_asr_transcription_url(self.base_url)
        self.task_url_template = derive_asr_task_url(self.base_url)
        if timeout is not None:
            self.timeout = float(timeout)
        else:
            self.timeout = _float_env("KCLIP_ASR_TIMEOUT", DEFAULT_ASR_TIMEOUT)
        self.audio = AudioProcessor(ffmpeg_bin=ffmpeg_bin)

    # ---- 对外能力 ---------------------------------------------------------

    def is_configured(self) -> bool:
        """是否具备调用云端 ASR 的最低条件（Key + 中转地址 + Token）。"""
        return bool(self.api_key and self.relay_url and self.relay_token)

    async def transcribe_audio(
        self,
        wav_path: Path,
        workdir: Path,
        on_progress: ProgressHook | None = None,
        context: str | None = None,
        language: str | None = None,
        vad_enabled: bool | None = None,
    ) -> list[SubtitleItem]:
        """对 16kHz WAV 走云端高精度转写，返回 ``zh=""`` 的原文字幕列表。

        ``context`` 是可选的节目背景提示（仅在语言为 ko/ja 且非空时透传给
        百炼的 ``input.context``）；``language`` 指定原片语种（``ko`` / ``ja`` /
        ``auto``），``auto`` 时**不传** language 参数让模型自行判定。
        """
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        wav_path = Path(wav_path)
        if not wav_path.is_file():
            raise ASRError(f"待转写的音频不存在: {wav_path}")
        effective_language = self._resolve_language(language)
        # VAD 开关：显式参数优先；未传时读 env KCLIP_ASR_VAD（默认 True）。
        use_vad = (
            _bool_env("KCLIP_ASR_VAD", True) if vad_enabled is None else bool(vad_enabled)
        )

        upload_mp3 = workdir / _ASR_UPLOAD_MP3_NAME
        vad_muted: Path | None = None
        file_id: str | None = None
        try:
            effective_wav = wav_path
            if use_vad:
                segments, backend = await asyncio.to_thread(
                    detect_speech_segments, wav_path, return_backend=True
                )
                duration = await asyncio.to_thread(wav_duration_seconds, wav_path)
                if segments:
                    kept = sum(max(0.0, e - s) for s, e in segments)
                    pct = (kept / duration * 100.0) if duration > 0 else 0.0
                    logger.info(
                        "云端转写 VAD 语音活动检测（%s）：%s → %d 段 / %.1fs (%.1f%%)，"
                        "非语音段将置零静音（总时长不变）",
                        backend, _format_duration(duration), len(segments), kept, pct,
                    )
                    vad_muted = workdir / f".asr_vad_muted_{uuid.uuid4().hex[:8]}.wav"
                    await asyncio.to_thread(
                        mute_non_speech_wav, wav_path, segments, vad_muted
                    )
                    effective_wav = vad_muted
                else:
                    logger.warning(
                        "VAD 未检出任何语音段（%s，原片 %s），上传完整音频以避免漏掉极低音量内容",
                        backend, _format_duration(duration),
                    )
            await self._compress_to_mp3(effective_wav, upload_mp3, on_progress)
            file_id, remote_url = await self._upload_to_relay(upload_mp3, on_progress)
            raw = await self._transcribe_remote(
                remote_url, effective_language, context, on_progress
            )
            items = build_subtitles(raw, language=effective_language)
            if on_progress:
                on_progress(100.0, f"转写完成，共 {len(items)} 条字幕")
            logger.info("云端转写完成（语种 %s）: %d 条字幕", effective_language, len(items))
            return items
        finally:
            # 铁律：无论成功 / 超时 / 异常，VPS 临时文件与本地临时 MP3 必须删除。
            if file_id:
                await self._delete_relay_file(file_id)
            upload_mp3.unlink(missing_ok=True)
            if vad_muted is not None:
                vad_muted.unlink(missing_ok=True)

    # ---- 内部步骤 ---------------------------------------------------------

    @staticmethod
    def _resolve_language(language: str | None) -> str:
        """非白名单语种（空串 / 拼错）一律回落到 ``ko``。"""
        candidate = (language or DEFAULT_LANGUAGE).strip().lower()
        return candidate if candidate in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE

    def _scrub(self, text: str) -> str:
        """脱敏：把 API Key 与中转 Token 的明文替换为 ``***``（日志与异常共用）。"""
        out = text or ""
        for secret in (self.api_key, self.relay_token):
            if secret:
                out = out.replace(secret, "***")
        return out

    async def _compress_to_mp3(
        self,
        wav_path: Path,
        out_path: Path,
        on_progress: ProgressHook | None = None,
    ) -> None:
        """把 16kHz WAV 压成单声道 16kHz / 64k MP3。

        体积能降到 WAV 的 1/15 左右，百炼的「上传 → 云端下载」两段耗时同步
        大幅缩短——这是云端长音频链路能否可用的关键一步。
        """
        ffmpeg = self.audio.resolve_ffmpeg()
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(wav_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "64k",
            "-f",
            "mp3",
            str(out_path),
        ]
        if on_progress:
            on_progress(-1.0, "压缩音频以加速云端上传")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            raise ASRError(
                f"音频压缩失败（ffmpeg 退出码 {proc.returncode}）："
                f"{stderr_b.decode('utf-8', 'replace')[-500:]}"
            )
        if not out_path.is_file() or out_path.stat().st_size == 0:
            raise ASRError("音频压缩未产出有效 MP3 文件")

    async def _upload_to_relay(
        self,
        mp3_path: Path,
        on_progress: ProgressHook | None = None,
    ) -> tuple[str, str]:
        """上传到 VPS 中转服务，返回 ``(file_id, 公网直链)``。"""
        import httpx

        data = mp3_path.read_bytes()
        headers = {
            "Authorization": f"Bearer {self.relay_token}",
            "Content-Type": "audio/mpeg",
            "X-File-Name": mp3_path.name,
        }
        if on_progress:
            on_progress(-1.0, "上传音频到 VPS 中转服务")
        url = f"{self.relay_url}/upload"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, content=data, headers=headers)
        except httpx.HTTPError as exc:
            raise ASRError(
                f"上传音频到中转服务失败（{type(exc).__name__}）：{self._scrub(str(exc))}"
            ) from exc
        if resp.status_code != 200:
            raise ASRError(
                f"中转服务返回 HTTP {resp.status_code}：{self._scrub(resp.text)[:300]}"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ASRError("中转服务返回的不是合法 JSON") from exc
        file_id = str(payload.get("file_id") or "")
        remote_url = str(payload.get("url") or "")
        if not file_id or not remote_url:
            raise ASRError("中转服务返回缺少 file_id / url 字段")
        logger.info("音频已上传至中转服务（file_id=%s, %d 字节）", file_id, len(data))
        return file_id, remote_url

    async def _delete_relay_file(self, file_id: str) -> None:
        """删除中转服务上的临时文件。

        删除失败**只记 warning**，绝不覆盖主异常——主流程的成败比临时文件
        残留更值得关注，残留还有 TTL 兜底。
        """
        import httpx

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.delete(
                    f"{self.relay_url}/files/{file_id}",
                    headers={"Authorization": f"Bearer {self.relay_token}"},
                )
            if resp.status_code not in (200, 404):
                logger.warning("删除中转临时文件返回 HTTP %s（已忽略）", resp.status_code)
        except Exception as exc:  # noqa: BLE001 - 清理失败不得影响主流程
            logger.warning(
                "删除中转临时文件失败（已忽略）：%s",
                self._scrub(f"{type(exc).__name__}: {exc}"),
            )

    def _build_submit_payload(
        self,
        file_url: str,
        language: str,
        context: str | None,
    ) -> dict[str, Any]:
        """组装百炼异步 ASR 的提交体。"""
        parameters: dict[str, Any] = {
            "channel_id": [0],
            "enable_words": True,
            "enable_itn": False,
        }
        # auto = 让模型自己判定语种，此时**不传** language 参数。
        if language in ("ko", "ja", "en"):
            parameters["language"] = language
        payload: dict[str, Any] = {
            "model": self.model,
            "input": {"file_url": file_url},
            "parameters": parameters,
        }
        if context and context.strip():
            payload["input"]["context"] = context.strip()
        return payload

    async def _transcribe_remote(
        self,
        file_url: str,
        language: str,
        context: str | None,
        on_progress: ProgressHook | None = None,
    ) -> dict[str, Any]:
        """提交百炼任务 → 轮询 → 下载结果，返回 whisper 兼容的 raw 结构。"""
        import httpx

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
        }
        payload = self._build_submit_payload(file_url, language, context)
        timeout = httpx.Timeout(self.timeout, connect=30.0)

        async with httpx.AsyncClient(timeout=timeout) as client:
            if on_progress:
                on_progress(-1.0, f"提交百炼 {self.model} 转写任务")
            try:
                resp = await client.post(self.transcription_url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                raise ASRError(
                    f"百炼 ASR 提交请求失败（网络错误）：{self._scrub(_exc_text(exc))}"
                ) from exc
            if resp.status_code == 400 and context:
                # 兼容性防御：百炼可能不接受 context 等可选字段，剥离后重试一次。
                logger.warning("百炼拒绝 context 字段（HTTP 400），剥离后重试一次")
                payload["input"].pop("context", None)
                try:
                    resp = await client.post(self.transcription_url, json=payload, headers=headers)
                except httpx.HTTPError as exc:
                    raise ASRError(
                        f"百炼 ASR 提交重试失败（网络错误）：{self._scrub(_exc_text(exc))}"
                    ) from exc
            if resp.status_code != 200:
                raise ASRError(
                    f"百炼 ASR 提交失败（HTTP {resp.status_code}）："
                    f"{self._scrub(resp.text)[:500]}"
                )
            try:
                submit = resp.json()
            except ValueError as exc:
                raise ASRError("百炼 ASR 提交返回的不是合法 JSON") from exc

            task_id = _extract_task_id(submit)
            if not task_id:
                raise ASRError(
                    "百炼 ASR 未返回 task_id："
                    + self._scrub(json.dumps(submit, ensure_ascii=False))[:300]
                )

            # 轮询任务状态
            deadline = time.monotonic() + self.timeout
            attempt = 0
            transcript_url = ""
            while True:
                await asyncio.sleep(BAILIAN_POLL_INTERVAL)
                attempt += 1
                poll = None
                try:
                    poll = await client.get(
                        self.task_url_template.format(task_id=task_id),
                        headers={"Authorization": f"Bearer {self.api_key}"},
                    )
                except httpx.HTTPError as exc:
                    raise ASRError(
                        f"百炼 ASR 轮询请求失败（网络错误）：{self._scrub(_exc_text(exc))}"
                    ) from exc
                assert poll is not None  # except 分支必然 raise，此处必为响应对象
                if poll.status_code != 200:
                    raise ASRError(
                        f"百炼 ASR 轮询失败（HTTP {poll.status_code}）："
                        f"{self._scrub(poll.text)[:300]}"
                    )
                try:
                    state = poll.json()
                except ValueError as exc:
                    raise ASRError("百炼 ASR 轮询返回的不是合法 JSON") from exc

                status = _extract_task_status(state)
                if on_progress:
                    on_progress(
                        min(90.0, 20.0 + attempt * 5.0),
                        f"云端转写进行中（{status or 'PENDING'}）",
                    )
                if status == "SUCCEEDED":
                    transcript_url = _extract_transcription_url(state)
                    break
                if status in ("FAILED", "UNKNOWN", "CANCELED"):
                    raise ASRError(
                        f"百炼 ASR 任务{status}：{self._scrub(_extract_task_message(state))[:300]}"
                    )
                if time.monotonic() > deadline:
                    raise ASRError(
                        f"百炼 ASR 转写超时（超过 {int(self.timeout)}s）"
                    )

            if not transcript_url:
                raise ASRError("百炼 ASR 任务成功但未返回 transcription_url")

            # 下载转写结果：**不要**带 DashScope Authorization 头，
            # 结果链接是 OSS 签名直链，带错头会被拒。
            if on_progress:
                on_progress(92.0, "下载云端转写结果")
            result_resp = None
            try:
                result_resp = await client.get(transcript_url)
            except httpx.HTTPError as exc:
                raise ASRError(
                    f"下载百炼转写结果失败（网络错误）：{self._scrub(_exc_text(exc))}"
                ) from exc
            assert result_resp is not None  # except 分支必然 raise
            if result_resp.status_code != 200:
                raise ASRError(
                    f"下载百炼转写结果失败（HTTP {result_resp.status_code}）"
                )
            try:
                result = result_resp.json()
            except ValueError as exc:
                raise ASRError("百炼转写结果不是合法 JSON") from exc

        return _normalize_bailian_transcript(result)


# ---- 百炼响应解析（纯函数，可独立单测）----------------------------------


def _extract_task_id(payload: dict[str, Any]) -> str:
    """从提交响应里取 task_id（``output.task_id`` 优先）。"""
    output = payload.get("output")
    if isinstance(output, dict):
        task_id = str(output.get("task_id") or "").strip()
        if task_id:
            return task_id
    task_id = str(payload.get("task_id") or "").strip()
    return task_id


def _extract_task_status(payload: dict[str, Any]) -> str:
    """取任务状态（大写）：``PENDING`` / ``RUNNING`` / ``SUCCEEDED`` / ``FAILED``。"""
    output = payload.get("output")
    if isinstance(output, dict):
        status = str(output.get("task_status") or "").strip().upper()
        if status:
            return status
    return str(payload.get("task_status") or "").strip().upper()


def _extract_task_message(payload: dict[str, Any]) -> str:
    """取任务失败原因（``output.message`` 优先）。"""
    output = payload.get("output")
    if isinstance(output, dict):
        message = str(output.get("message") or "").strip()
        if message:
            return message
    return str(payload.get("message") or "").strip()


def _extract_transcription_url(payload: dict[str, Any]) -> str:
    """兼容多种结果链接形态。

    依次尝试：``output.results[i].transcription_url``（数组形式）、
    ``output.result.transcription_url``（对象形式）、
    ``output.transcription_url``、顶层 ``transcription_url``。
    """
    output = payload.get("output")
    if not isinstance(output, dict):
        output = {}

    results = output.get("results")
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                continue
            url = str(item.get("transcription_url") or "").strip()
            if url:
                return url
            nested = item.get("transcription")
            if isinstance(nested, dict):
                url = str(nested.get("transcription_url") or "").strip()
                if url:
                    return url

    result = output.get("result")
    if isinstance(result, dict):
        url = str(result.get("transcription_url") or "").strip()
        if url:
            return url
        nested = result.get("transcription")
        if isinstance(nested, dict):
            url = str(nested.get("transcription_url") or "").strip()
            if url:
                return url

    url = str(output.get("transcription_url") or "").strip()
    if url:
        return url
    return str(payload.get("transcription_url") or "").strip()


def _exc_text(exc: BaseException) -> str:
    """把异常压成 ``类型名: 消息`` 一行文本（供脱敏后写进 ASRError）。"""
    return f"{type(exc).__name__}: {exc}"


def _ms_to_seconds(value: object) -> float:
    """毫秒 → 秒（百炼返回毫秒级时间戳）。缺失 / 非法值回退 0。"""
    try:
        return max(0.0, float(value) / 1000.0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _normalize_bailian_transcript(result: dict[str, Any]) -> dict[str, Any]:
    """把百炼转写结果归一化成 whisper 兼容的 ``{"segments": [...]}`` 结构。

    **v3.2 句子级保留铁律**：百炼的 ``sentences[]`` 是云端模型自己判定的
    语义句边界，其 ``text`` 里的空格是模型给出的正确分词。早期实现把每句
    拆成 ``words`` 再 ``" ".join``，于是 ``20,000원`` 被拆成 ``2 ,000원``、
    ``죄송합니다`` 被切成 ``죄송합니`` + ``다``、``없어요`` 被劈成 ``없어`` |
    ``얼굴``——即"句子被硬劈断词"的根因。现在：

    - 单句时长 ``<= BAILIAN_SENTENCE_VERBATIM_SECONDS``（5.5s）：**整句原样
      保留** ``sentence["text"]`` 与句级起止时间，只在段上打 ``verbatim``
      标记，``build_subtitles`` 直接整句出条，不再重拼词；
    - 单句超过 5.5s：才借助该句内部 ``words[]`` 寻找最大词间停顿点
      （优先 ``>= BAILIAN_SENTENCE_SPLIT_PAUSE_SECONDS`` 0.35s 或句内逗号），
      按原文字符区间切成 2~3 条自然短句——切片文本始终取自原句 ``text``
      的连续子串，不做词重拼，因此空格与连写都不会被破坏。

    其余映射规则保持不变：

    - ``sentences[].begin_time / end_time``（毫秒）→ 段级 ``start / end``（秒）；
    - ``words[].begin_time / end_time``（毫秒）→ 词级 ``start / end``（秒）；
    - ``words[].punctuation`` 拼在 ``word`` 之后，保留标点；
    - 词文本键兼容 ``text``（百炼真实返回）与 ``word``（旧口径）；
    - 段级 ``text`` 缺失时用词拼接兜底。
    """
    transcripts = result.get("transcripts") or []
    segments: list[dict[str, Any]] = []
    for transcript in transcripts:
        if not isinstance(transcript, dict):
            continue
        for sentence in transcript.get("sentences") or []:
            if not isinstance(sentence, dict):
                continue
            words: list[dict[str, Any]] = []
            for word in sentence.get("words") or []:
                if not isinstance(word, dict):
                    continue
                # 百炼 qwen3-asr-flash-filetrans 真实返回的词文本键是 "text"，
                # 兼容旧口径的 "word"；两者都取不到才丢弃该词。
                token = str(word.get("word") or word.get("text") or "").strip()
                if not token:
                    continue
                punctuation = str(word.get("punctuation") or "")
                start = _ms_to_seconds(word.get("begin_time", word.get("start")))
                end = _ms_to_seconds(word.get("end_time", word.get("end")))
                words.append(
                    {
                        "word": token + punctuation,
                        "start": start,
                        "end": max(end, start),
                    }
                )
            seg_start = _ms_to_seconds(sentence.get("begin_time", sentence.get("start")))
            seg_end = _ms_to_seconds(sentence.get("end_time", sentence.get("end")))
            seg_end = max(seg_end, seg_start)
            text = str(sentence.get("text") or "").strip()
            if not text and words:
                text = " ".join(str(w["word"]) for w in words)
            if not text:
                continue
            duration = seg_end - seg_start
            # 片头 BGM / 垫音幻听在句级就要判掉，**必须先于拆句**：像
            # `2 ,000원 shine` 连刷 6 秒这种鬼畜整句，若先按 5.5s 拆成
            # 两条，拆开后每条都不再构成"完整循环"，周期性判定反而失效，
            # 残片会以 `2 ,000원 shine 2` 的形态漏进字幕。
            if _is_repetition_noise(text):
                continue
            if duration <= BAILIAN_SENTENCE_VERBATIM_SECONDS or len(words) < 2:
                # 短句：整句原样保留，text 与句级时间都不动。
                segments.append(
                    {
                        "start": seg_start,
                        "end": seg_end,
                        "text": text,
                        "words": words,
                        "verbatim": True,
                    }
                )
                continue
            # 长句：才在句内找自然停顿点，沿原文字符区间切成 2~3 条。
            for piece in _split_verbatim_sentence(text, words, seg_start, seg_end):
                segments.append(piece)
    return {"segments": segments}


def _split_verbatim_sentence(
    text: str,
    words: list[dict[str, Any]],
    start: float,
    end: float,
) -> list[dict[str, Any]]:
    """把超过 5.5 秒的单句沿「最大词间停顿」切成 2~3 条自然短句。

    切点只落在词边界，且切片文本取自原句 ``text`` 的**连续字符区间**——这样
    原句里的空格、连写词与标点全部原样保留，不存在 ``" ".join`` 重拼造成的
    假空格（``2 ,000원``）或拦腰截断（``죄송합니``）。

    词在原文里定位失败（模型 text 与 words 不一致）时，整句不拆，直接原样
    保留——宁可在屏幕上多显示一词，也不制造断词事故。
    """
    spans = _locate_token_spans(text, [str(w["word"]) for w in words])
    if spans is None:
        return [
            {
                "start": start,
                "end": end,
                "text": text,
                "words": words,
                "verbatim": True,
            }
        ]

    pieces: list[tuple[int, int]] = [(0, len(words) - 1)]
    while len(pieces) < BAILIAN_SENTENCE_MAX_PIECES:
        longest = max(pieces, key=lambda p: _words_span_duration(words, p))
        over_limit = (
            (end - start) > BAILIAN_SENTENCE_VERBATIM_SECONDS
            if len(pieces) == 1
            else _words_span_duration(words, longest) > BAILIAN_SENTENCE_VERBATIM_SECONDS
        )
        if not over_limit:
            break
        cut = _best_split_index(words, spans, text, longest)
        if cut is None:
            break
        lo, hi = longest
        pieces.remove(longest)
        pieces.append((lo, cut))
        pieces.append((cut + 1, hi))
    pieces.sort()

    out: list[dict[str, Any]] = []
    for lo, hi in pieces:
        # 首片段起点沿用句级 begin_time，末片段终点沿用词级末词 end_time：
        # 句级 end_time 常把句中静默也算进去，末条多显示一秒反而拖节奏。
        piece_start = float(words[lo]["start"]) if lo > 0 else start
        piece_end = float(words[hi]["end"])
        piece_start = max(start, piece_start)
        piece_end = min(end, max(piece_end, piece_start))
        piece_text = text[spans[lo][0] : spans[hi][1]].strip()
        if not piece_text:
            piece_text = " ".join(str(w["word"]) for w in words[lo : hi + 1]).strip()
        if not piece_text:
            continue
        out.append(
            {
                "start": piece_start,
                "end": piece_end,
                "text": piece_text,
                "words": words[lo : hi + 1],
                "verbatim": True,
            }
        )
    return out


def _words_span_duration(words: list[dict[str, Any]], span: tuple[int, int]) -> float:
    """词区间 ``(lo, hi)`` 的时长（秒），用于挑最长的待拆片段。"""
    lo, hi = span
    return max(0.0, float(words[hi]["end"]) - float(words[lo]["start"]))


def _best_split_index(
    words: list[dict[str, Any]],
    spans: list[tuple[int, int]],
    text: str,
    span: tuple[int, int],
) -> int | None:
    """在词区间内挑一个最佳切点（切点两侧都不得短于 0.5 秒）。

    打分优先级严格为：

    1. 切点落在句内逗号处（``、，,``）；
    2. 词间停顿 ``>= BAILIAN_SENTENCE_SPLIT_PAUSE_SECONDS``（0.35s）；
    3. 两侧时长最均衡（退化兜底）——句子里既没有逗号也没有停顿（整句连读
       6 秒以上的快节奏小品）时，仍要在词边界切开，否则一条字幕会超软上限。

    没有任何可接受切点时返回 ``None``（调用方保留整段不拆）。
    """
    lo, hi = span
    best_cut: int | None = None
    best_score: tuple[float, float, float] | None = None
    for cut in range(lo, hi):  # 切在 cut 与 cut+1 之间
        left = _words_span_duration(words, (lo, cut))
        right = _words_span_duration(words, (cut + 1, hi))
        if left < BAILIAN_SENTENCE_PIECE_MIN_SECONDS:
            continue
        if right < BAILIAN_SENTENCE_PIECE_MIN_SECONDS:
            continue
        gap = float(words[cut + 1]["start"]) - float(words[cut]["end"])
        between = text[spans[cut][1] : spans[cut + 1][0]]
        has_comma = any(ch in _SENTENCE_COMMA_CHARS for ch in between)
        score = (
            1.0 if has_comma else 0.0,
            1.0 if gap >= BAILIAN_SENTENCE_SPLIT_PAUSE_SECONDS else 0.0,
            -abs(left - right),
        )
        if best_score is None or score > best_score:
            best_score = score
            best_cut = cut
    return best_cut


def _locate_token_spans(
    text: str, tokens: list[str]
) -> list[tuple[int, int]] | None:
    """把词序列按出现顺序映射到原文字符区间，失败返回 ``None``。

    词可能带标点后缀（百炼把 ``punctuation`` 拼在词后），这里用去掉标点与
    空白的词干去原文里找，命中后把**该词自带的**后缀标点一并计入区间——这样
    切片能保住 ``하세요.`` / ``밤이?`` 的句读，而句内的逗号（``안녕, 코리아``
    里的逗号属于词间分隔）仍留在两个词干之间，供断点打分识别。
    """
    spans: list[tuple[int, int]] = []
    cursor = 0
    for token in tokens:
        stripped = token.strip()
        core = stripped.strip(_TOKEN_PUNCT_CHARS)
        if not core:
            return None
        idx = text.find(core, cursor)
        if idx < 0:
            return None
        end = idx + len(core)
        tail = stripped[len(core) :].strip()
        for ch in tail:
            if end < len(text) and text[end] == ch:
                end += 1
        cursor = end
        spans.append((idx, end))
    return spans


def _float_env(key: str, default: float) -> float:
    """读取正数型环境变量，非法 / 缺失回退默认值。"""
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# ---- 纯函数后处理：词级时间戳 -> SubtitleItem（不依赖 mlx，可独立单测） ----


def build_subtitles(raw: dict[str, Any], language: str = "ko") -> list[SubtitleItem]:
    """把 whisper / 百炼归一化结果切分/合并为规范字幕条目。

    **v3.2 双层处理**：百炼 ``sentences[]`` 整句保留出来的段带 ``verbatim``
    标记，直接整句出条——它们必须独占条目，不能再进按 3.5 秒上限断句的词流
    管线，否则又会被劈成 ``죄송합니`` / ``없어`` | ``얼굴`` 这类断词。其余段
    仍走原词流管线：展开词级时间戳（跳过高静音/低置信度幻觉段）→ 清洗无意义
    token、连续重复与周期性鬼畜重复 → 弹性断句 → 过短片段邻接合并。

    两条路径共用同一套非源语种/鬼畜丢弃判定，并统一按 ``len(items)`` 编号，
    保证过滤后 id 仍从 0 严格连续递增。

    ``language`` 为原片语种（``ko`` / ``ja`` / ``auto``），决定片段文本的拼接
    规则（日语无词间空格）；``auto`` 时按片段内容自动判别。
    """
    items: list[SubtitleItem] = []
    pending: list[dict[str, Any]] = []

    def flush_pending() -> None:
        if not pending:
            return
        words = _extract_words({"segments": list(pending)}, language=language)
        pending.clear()
        for seg in _merge_short_segments(_split_segments(_dedupe_tokens(words))):
            _append_item(
                items,
                _compose_text(seg, language),
                _to_float(seg[0]["start"]),
                _to_float(seg[-1]["end"]),
                language=language,
            )

    for segment in raw.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        if segment.get("verbatim"):
            # 整句保留段：先收口前面积压的词流，保证条目顺序与时间轴一致。
            flush_pending()
            verbatim_text = str(segment.get("text") or "")
            if (
                _is_decorative_music_text(verbatim_text)
                or _is_compression_loop(segment)
                or _is_end_card_hallucination(verbatim_text, segment)
            ):
                # v3.13：百炼整句链路同样丢弃纯音乐行 / 重复循环 / 低置信度片尾套话。
                continue
            _append_item(
                items,
                str(segment.get("text") or ""),
                _to_float(segment.get("start")),
                _to_float(segment.get("end")),
                strict_non_source=True,
                language=language,
            )
            continue
        pending.append(segment)
    flush_pending()
    return _shape_timeline(_merge_unfinished_fragments(items, language), language)


def _merge_unfinished_fragments(
    items: list[SubtitleItem], language: str = "ko"
) -> list[SubtitleItem]:
    """把相邻的「半句」字幕合并成一句完整台词。

    条件：相邻两条都未以句末标点结尾、间隔 < 0.6s，且合并后总时长不超过
    :func:`resolve_soft_max_segment_seconds`。句末标点优先：只要任一条已经
    收句（以 ``.?!…。？！`` 结尾）就不合并，避免把两句话糊在一起。
    """
    if len(items) <= 1:
        return [item.model_copy() for item in items]
    soft_max = resolve_soft_max_segment_seconds()
    result: list[SubtitleItem] = []
    for item in sorted(items, key=lambda row: (row.start, row.end)):
        if result:
            prev = result[-1]
            gap = item.start - prev.end
            combined = max(prev.end, item.end) - prev.start
            if (
                prev.ko.strip()
                and item.ko.strip()
                and gap < _UNFINISHED_MERGE_GAP_SECONDS
                and not _ends_sentence(prev.ko)
                and not _ends_sentence(item.ko)
                and combined <= soft_max + 1e-9
            ):
                result[-1] = prev.model_copy(
                    update={
                        "ko": _join_item_texts(prev.ko, item.ko, language),
                        "start": prev.start,
                        "end": max(prev.end, item.end),
                        "zh": "",
                    }
                )
                continue
        result.append(item.model_copy())
    return result


def _shape_timeline(items: list[SubtitleItem], language: str = "ko") -> list[SubtitleItem]:
    """收尾时间轴整形：消灭闪屏碎词与时间戳重叠，重排连续 id。

    **v3.3**：百炼 ``sentences[]`` 单句 ``begin_time == end_time`` 时，整句保留
    路径（``verbatim``）跳过词流管线里的 :func:`_merge_short_segments`，于是
    ``오케이.`` / ``아.`` / ``어!`` / ``좋아!`` 会以 0.05s 的闪屏条目漏到成片上，
    部分相邻条目起点还与上一条重叠。三步整形（不改变句级语义与文本内容）：

    1. :func:`_attach_short_items`——超短条（< 0.7s）并入间隔更小的邻接条目；
    2. :func:`_extend_short_items`——仍独立存在的超短条把 ``end`` 延长到最小可视时长；
    3. :func:`_resolve_overlaps`——按 ``start`` 排序后做一次防重叠扫描。

    最后按新顺序重排 ``id``，保证从 0 严格连续递增。
    """
    # 先按 start 升序统一一次：百炼偶有单句时间戳错位（碎词的 start 反而晚于
    # 下一条），若沿用转写顺序判断「相邻」，合并出的文本顺序与观众听到的相反。
    # sorted 是稳定排序，start 相同的条目保持转写顺序。
    ordered = sorted(
        (item.model_copy() for item in items), key=lambda row: (row.start, row.end)
    )
    shaped = _attach_short_items(ordered, language)
    shaped = _extend_short_items(shaped)
    shaped = _resolve_overlaps(shaped)
    for new_id, item in enumerate(shaped):
        item.id = new_id
    return shaped


def _item_duration(item: SubtitleItem) -> float:
    """条目时长（秒），不低于 0。"""
    return max(0.0, item.end - item.start)


def _join_item_texts(left: str, right: str, language: str = "ko") -> str:
    """把两条条目的原文拼成一条，沿用 :func:`_compose_text` 的语种规则。

    韩语按空格分词；日语（含假名）紧凑拼接，仅当相邻两侧都是 ASCII 字母
    数字时保留一个空格；两侧都为空时返回其一。
    """
    left = left.strip()
    right = right.strip()
    if not left:
        return right
    if not right:
        return left
    tokens = [left, right]
    if _is_japanese_segment(tokens, language):
        return _join_japanese_tokens(tokens)
    return f"{left} {right}"


def _attach_short_items(
    items: list[SubtitleItem], language: str = "ko"
) -> list[SubtitleItem]:
    """把过短条目并入间隔更小的邻接条目（同时作用于 ``verbatim`` 条目）。

    规则：
    - 只处理时长 < :data:`SHORT_ITEM_ATTACH_SECONDS` 的条目；
    - 与前一/后一条的间隔都 < :data:`SHORT_ITEM_ATTACH_GAP_SECONDS` 时，
      并入**间隔更小**的那一条（间隔相同优先并前一条：保持说话人断句）；
    - 合并后总时长不得超过 :data:`SHORT_ITEM_ATTACH_MAX_SECONDS`；
    - 起止时间取两者外包络 ``[min_start, max_end]``。

    前置条件（必要条件）：被并条与目标条必须在时间上相邻，中间不能隔着
    另一条正常条目——否则会把两段不相邻的台词糊成一句。
    """
    if len(items) <= 1:
        return list(items)

    work = [item.model_copy() for item in items]
    merged = True
    while merged and len(work) > 1:
        merged = False
        for index, item in enumerate(work):
            if _item_duration(item) >= SHORT_ITEM_ATTACH_SECONDS:
                continue
            prev_item = work[index - 1] if index > 0 else None
            next_item = work[index + 1] if index + 1 < len(work) else None
            prev_gap = (
                item.start - prev_item.end if prev_item is not None else float("inf")
            )
            next_gap = (
                next_item.start - item.end if next_item is not None else float("inf")
            )
            candidates: list[tuple[float, int, SubtitleItem]] = []
            if prev_item is not None and prev_gap < SHORT_ITEM_ATTACH_GAP_SECONDS:
                candidates.append((max(prev_gap, 0.0), 0, prev_item))
            if next_item is not None and next_gap < SHORT_ITEM_ATTACH_GAP_SECONDS:
                candidates.append((max(next_gap, 0.0), 1, next_item))
            if not candidates:
                continue
            # 间隔更小的优先；间隔相同时并前一条（保持说话人断句）。
            candidates.sort(key=lambda row: (row[0], row[1]))
            _, direction, neighbour = candidates[0]
            start = min(item.start, neighbour.start)
            end = max(item.end, neighbour.end)
            if end - start > SHORT_ITEM_ATTACH_MAX_SECONDS:
                continue
            combined = SubtitleItem(
                id=0,
                start=start,
                end=end,
                ko=(
                    _join_item_texts(neighbour.ko, item.ko, language)
                    if direction == 0
                    else _join_item_texts(item.ko, neighbour.ko, language)
                ),
                zh="",
            )
            if direction == 0:
                work[index - 1 : index + 1] = [combined]
            else:
                work[index : index + 2] = [combined]
            merged = True
            break
    return work


def _extend_short_items(items: list[SubtitleItem]) -> list[SubtitleItem]:
    """把仍独立存在的超短条延长到最小可视时长。

    延长 ``end`` 时不得侵入下一条的 ``start``（至少留
    :data:`MIN_VISIBLE_GUARD_SECONDS` 间隙）；最后一条没有下一条，直接延长。
    够不着最小可视时长时，延到允许的最大值即可（不强行压缩下一条）。
    """
    shaped: list[SubtitleItem] = []
    total = len(items)
    for index, item in enumerate(items):
        current = item.model_copy()
        if _item_duration(current) < MIN_VISIBLE_SECONDS:
            limit = current.start + MIN_VISIBLE_SECONDS
            if index + 1 < total:
                limit = min(
                    limit, items[index + 1].start - MIN_VISIBLE_GUARD_SECONDS
                )
            if limit > current.end:
                current.end = round(limit, _TIME_ROUND)
        shaped.append(current)
    return shaped


def _resolve_overlaps(items: list[SubtitleItem]) -> list[SubtitleItem]:
    """按 ``start`` 升序排序后做一次防重叠与零时长扫描。

    - ``curr.start < prev.end``（时间戳重叠）时，优先把 ``prev.end`` 收缩到
      ``curr.start``，前提是收缩后 ``prev`` 仍不短于
      :data:`OVERLAP_MIN_PREV_SECONDS`；
    - 收缩会压坏 ``prev`` 时改为顺延 ``curr.start = prev.end``，并保证
      ``curr.end >= curr.start + 0.05``；
    - 任何 ``end <= start`` 的条目都补齐到 ``start + 0.05``（SubtitleItem
      只校验 ``end >= start``，零时长条目会在成片上闪出半帧）。
    """
    if not items:
        return []
    ordered = sorted(
        (item.model_copy() for item in items), key=lambda row: (row.start, row.end)
    )
    shaped: list[SubtitleItem] = []
    for item in ordered:
        if shaped:
            prev = shaped[-1]
            if item.start < prev.end:
                shrunk_end = round(item.start, _TIME_ROUND)
                if shrunk_end - prev.start >= OVERLAP_MIN_PREV_SECONDS:
                    prev.end = shrunk_end
                else:
                    item.start = round(prev.end, _TIME_ROUND)
        if item.end < item.start + OVERLAP_MIN_CURR_SECONDS:
            item.end = round(item.start + OVERLAP_MIN_CURR_SECONDS, _TIME_ROUND)
        shaped.append(item)
    return shaped


def _append_item(
    items: list[SubtitleItem],
    text: str,
    start: float,
    end: float,
    *,
    strict_non_source: bool = False,
    language: str = "ko",
) -> None:
    """收尾一条字幕：时间兜底 → 鬼畜/幻觉丢弃 → 连续 id 编号。

    ``strict_non_source`` 为真时启用百炼整句口径的非源语种上限
    :data:`NON_SOURCE_SEGMENT_MAX_SECONDS`（3.0s）。云端句子没有 whisper 的
    ``no_speech_prob`` 可用，只能靠「纯外文/数字/符号 + 时长」判定片头 BGM
    误听；本地链路保留 0.8s 保守上限，避免误删真实英文台词。
    """
    text = text.strip()
    if not text:
        return
    if _is_decorative_music_text(text):
        return
    start = round(start, _TIME_ROUND)
    end = round(end, _TIME_ROUND)
    # 防御：极端情况下词级 end==start，补 50ms 满足 SubtitleItem 校验。
    if end <= start:
        end = round(start + 0.05, _TIME_ROUND)
    duration = end - start
    # 鬼畜刷屏：同一短语连续循环（`2 ,000원 shine` 连刷），整段压掉。
    if _is_repetition_noise(text):
        return
    # 片头 BGM / 掌声常被听成孤立的外文词（Truck / MBC / Subtitles），
    # 含源语种文字的片段（含中韩英混杂）一律保留。
    max_seconds = (
        NON_SOURCE_SEGMENT_MAX_SECONDS
        if strict_non_source
        else ISOLATED_HALLUCINATION_MAX_SECONDS
    )
    if _is_non_source_hallucination(
        text, duration, max_seconds=max_seconds, language=language
    ):
        return
    items.append(SubtitleItem(id=len(items), start=start, end=end, ko=text, zh=""))


def _extract_words(
    raw: dict[str, Any], language: str = "ko"
) -> list[dict[str, float | str]]:
    """从 segments 展开词级时间戳；缺失 words 时回退到段级文本。

    段级幻觉过滤：``no_speech_prob >= 0.65``（大概率是静音/BGM）或
    ``avg_logprob <= -1.2``（模型对该段几乎没有把握）的片段，若同时属于
    “短片段或不含源语种文字”，整段丢弃，不展开进词流。字段缺失时保持兼容，
    不会误删旧测试数据。
    """
    words: list[dict[str, float | str]] = []
    for segment in raw.get("segments", []) or []:
        if _is_hallucination_segment(segment):
            continue
        # 孤立的非源语种幻觉词（如片头 BGM 幻听出的 "Truck"）必须在进入词流
        # 之前丢弃：否则它会被"过短片段并入相邻片段"的合并规则粘到下一条
        # 真实台词上，条目含源语种文字反而逃过后置过滤。
        if _is_isolated_non_source_segment(segment, language=language):
            continue
        seg_words = segment.get("words")
        if seg_words:
            for w in seg_words:
                token = str(w.get("word", "")).strip()
                if not token:
                    continue
                start = _to_float(w.get("start"))
                end = _to_float(w.get("end"))
                if start < 0 or end < 0:
                    continue
                words.append({"word": token, "start": start, "end": max(end, start)})
        else:
            # 回退路径：word_timestamps 不可用时，整段作为一个词块参与切分。
            token = str(segment.get("text", "")).strip()
            if token:
                words.append(
                    {
                        "word": token,
                        "start": _to_float(segment.get("start")),
                        "end": max(_to_float(segment.get("end")), 0.0),
                    }
                )
    return words


def _normalize_end_card_text(text: str) -> str:
    """套话归一化：小写 + 仅保留字母数字（去空白、标点、音乐符号）。"""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _is_decorative_music_text(text: str) -> bool:
    """整行只含音乐装饰符号 / 空白 / 标点（无任何字母数字）时判为纯音乐行。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    return all(
        ch in DECORATIVE_HALLUCINATION_SYMBOLS
        or ch.isspace()
        or unicodedata.category(ch).startswith(("P", "S"))
        for ch in stripped
    )


def _is_end_card_hallucination(text: str, segment: Mapping[str, Any]) -> bool:
    """片尾 / BGM 套话过滤：归一化后全等或高度相似，且仅在低置信度时丢弃。"""
    norm = _normalize_end_card_text(text)
    if not norm:
        return False
    matched = any(
        norm == phrase
        or difflib.SequenceMatcher(None, norm, phrase).ratio() >= _END_CARD_SIMILAR_RATIO
        for phrase in _END_CARD_HALLUCINATION_PHRASES
    )
    if not matched:
        return False
    no_speech = _to_optional_float(segment.get("no_speech_prob"))
    avg_logprob = _to_optional_float(segment.get("avg_logprob"))
    return (
        (no_speech is not None and no_speech >= _END_CARD_NO_SPEECH_THRESHOLD)
        or (avg_logprob is not None and avg_logprob <= _END_CARD_AVG_LOGPROB_THRESHOLD)
    )


def _is_compression_loop(segment: Mapping[str, Any]) -> bool:
    """compression_ratio 过高（> 2.4）视为重复循环幻觉。"""
    ratio = _to_optional_float(segment.get("compression_ratio"))
    return ratio is not None and ratio > LOOP_COMPRESSION_RATIO_THRESHOLD


def _is_hallucination_segment(segment: dict[str, Any]) -> bool:
    """判断整段是否为 whisper 幻觉（静音/BGM 幻听），用于段级丢弃。

    仅当“短片段或不含源语种文字”与“置信度异常”两个条件同时成立才丢弃：
    长句即使 no_speech_prob 偏高也可能是真实台词的一部分。
    """
    text = str(segment.get("text") or "")
    if not text:
        return False

    # v3.13 幻听过滤增强：纯音乐装饰行 / 重复循环 / 低置信度片尾套话，先于长短豁免。
    if _is_decorative_music_text(text):
        return True
    if _is_compression_loop(segment):
        return True
    if _is_end_card_hallucination(text, segment):
        return True

    has_source_text = bool(_SOURCE_TEXT_RE.search(text))
    compact = "".join(
        ch
        for ch in text
        if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    )
    if len(compact) > SHORT_SEGMENT_MAX_CHARS and has_source_text:
        # 既不短又含源语种文字 —— 按真实台词处理。
        return False

    no_speech_prob = segment.get("no_speech_prob")
    if no_speech_prob is not None:
        value = _to_optional_float(no_speech_prob)
        if value is not None and value >= NO_SPEECH_PROB_THRESHOLD:
            return True

    avg_logprob = segment.get("avg_logprob")
    if avg_logprob is not None:
        value = _to_optional_float(avg_logprob)
        if value is not None and value <= AVG_LOGPROB_THRESHOLD:
            return True

    return False


def _is_non_source_hallucination(
    text: str,
    duration: float,
    *,
    max_seconds: float = ISOLATED_HALLUCINATION_MAX_SECONDS,
    max_chars: int | None = ISOLATED_HALLUCINATION_MAX_CHARS,
    language: str = "ko",
) -> bool:
    """判断整条字幕是否为孤立的非源语种幻觉词。

    典型场景：片头 BGM 被 whisper 听成 ``Truck`` / ``MBC`` / ``Subtitles``
    这类 0~0.4 秒的外文碎片。只要片段含源语种文字（韩文 / 日文假名 / 汉字，
    哪怕中韩英混杂）就一律保留。

    ``max_seconds`` / ``max_chars`` 由调用方按链路放宽：本地 whisper 链路用
    保守上限（0.8s / 20 字符，宁可留下真实英文台词）；百炼整句链路没有
    ``no_speech_prob`` 兜底，改用 3.0s 时长上限且不限字符数，否则片头整句
    英文 BGM 误听（``Jingle bells all the way``）会整条留在字幕里。
    """
    # v3.13.1：仅在显式 ko / ja 时启用“不含韩日汉字”碎片过滤；
    # en / auto（以及其他语种）下短英文台词本身就是原文，绝不因不含韩日汉字被误删。
    if (language or "").strip().lower() not in ("ko", "ja"):
        return False
    if not text:
        return False
    if _SOURCE_TEXT_RE.search(text):
        return False
    compact = "".join(text.split())
    if not compact:
        return False
    if duration > max_seconds:
        return False
    if max_chars is not None and len(compact) > max_chars:
        return False
    return True


def _is_isolated_non_source_segment(
    segment: dict[str, Any], language: str = "ko"
) -> bool:
    """判断整段是否为孤立的非源语种碎片（片头 BGM / 掌声幻听）。

    与 :func:`_is_non_source_hallucination` 同源，但作用在 **词流展开之前**：
    若等到最终条目才过滤，孤立外文碎片会先被“过短片段并入相邻片段”的
    合并规则粘到下一条真实台词上，条目含源语种文字反而逃过过滤。

    只要段落里出现源语种文字（韩文 / 日文 / 汉字）就一律保留。
    """
    text = str(segment.get("text") or "")
    if not text:
        return False
    start = _to_float(segment.get("start"))
    end = _to_float(segment.get("end"))
    return _is_non_source_hallucination(text, max(0.0, end - start), language=language)


def _is_segment_dropped(segment: dict[str, Any], language: str = "ko") -> bool:
    """统计口径：段级幻觉过滤或非源语种碎片过滤任一命中即视为丢弃。"""
    return _is_hallucination_segment(segment) or _is_isolated_non_source_segment(
        segment, language=language
    )


def _dedupe_tokens(
    words: list[dict[str, float | str]],
) -> list[dict[str, float | str]]:
    """清洗无意义 token，压缩连续重复词与周期性鬼畜循环。

    两层清洗：

    1. 连续相同 token（归一化后）只保留首次出现，时间戳扩展到最后一次，
       吞掉 whisper 常见的 ``네 네 네 …`` / ``감사합니다 감사합니다 …`` 幻觉；
    2. **v3.2 n-gram 周期性重复**：1~4 个词组成的短语连续循环 >= 2 次
       （如片头 BGM 被听成 ``2 ,000원 shine`` 连刷、``♪ Jingle bells`` 循环），
       ``p >= 2`` 的整段循环直接丢弃——多词循环不可能是真实台词；``p == 1``
       沿用上面的压缩合并，保留既有护栏行为。
    """
    kept: list[dict[str, float | str]] = []
    for w in words:
        token = str(w["word"]).strip()
        if _is_meaningless(token):
            continue
        if kept and _normalize_token(token) == _normalize_token(str(kept[-1]["word"])):
            kept[-1]["end"] = w["end"]
            continue
        kept.append({"word": token, "start": w["start"], "end": w["end"]})
    return _drop_periodic_repeats(kept)


def _drop_periodic_repeats(
    words: list[dict[str, float | str]],
) -> list[dict[str, float | str]]:
    """丢弃由 2~4 个词组成的短语连续循环 >= 2 次的整段鬼畜幻觉。

    使用归一化词干比较（忽略大小写与句读），只在**连续**循环上判定，
    因此 ``안녕 코리아 안녕 코리아`` 这类真实的呼应句式不会被误删——
    它还需要占满整段（循环覆盖 >= :data:`REPETITION_COVERAGE_THRESHOLD`），
    正常台词里穿插一次短语重复不会触发丢弃。
    """
    if len(words) < REPETITION_MAX_PHRASE_TOKENS:
        return words

    kept: list[dict[str, float | str]] = []
    index = 0
    total = len(words)
    while index < total:
        cycle = _periodic_cycle_length(words, index)
        if cycle is None:
            kept.append(words[index])
            index += 1
            continue
        # 整段循环：确认覆盖率足够高才丢弃，否则按普通词继续。
        covered, period, repeats = cycle
        if repeats >= 2 and covered / max(total, 1) >= REPETITION_COVERAGE_THRESHOLD:
            index += covered
            continue
        kept.append(words[index])
        index += 1
    return kept


def _periodic_cycle_length(
    words: list[dict[str, float | str]], start: int
) -> tuple[int, int, int] | None:
    """从 ``start`` 起找最长连续循环，返回 ``(覆盖词数, 短语词数, 循环次数)``。

    短语长度 1~4 依次尝试，取覆盖词数最多的那个；``p == 1`` 交给
    :func:`_dedupe_tokens` 的连续合并处理，这里只返回 ``p >= 2`` 的循环。
    """
    best: tuple[int, int, int] | None = None
    for period in range(2, REPETITION_MAX_PHRASE_TOKENS + 1):
        if start + 2 * period > len(words):
            continue
        base = [_normalize_token(str(words[start + k]["word"])) for k in range(period)]
        if any(not token for token in base):
            continue
        repeats = 1
        while start + (repeats + 1) * period <= len(words):
            offset = start + repeats * period
            if any(
                _normalize_token(str(words[offset + k]["word"])) != base[k]
                for k in range(period)
            ):
                break
            repeats += 1
        if repeats < 2:
            continue
        covered = repeats * period
        if best is None or covered > best[0]:
            best = (covered, period, repeats)
    return best


def _is_repetition_noise(text: str) -> bool:
    """判断整条文本是否为周期性鬼畜刷屏（片头 BGM / 垫音幻听）。

    与 :func:`_drop_periodic_repeats` 同源判定，但作用在**最终文本**上，
    因此百炼整句链路（不经过词流）同样能清洗。为避免误删正常台词：

    - 词数少于 4 的短句不判（``빨리 빨리`` / ``네 네`` 这类真实重叠词保留）；
    - 必须找到 1~4 词短语连续循环 >= 2 次，且循环覆盖整段词数的
      :data:`REPETITION_COVERAGE_THRESHOLD`（60%）以上。
    """
    tokens = [t for t in text.split() if _normalize_token(t)]
    if len(tokens) < REPETITION_MIN_TOKENS:
        return False
    total = len(tokens)
    for period in range(1, REPETITION_MAX_PHRASE_TOKENS + 1):
        if 2 * period > total:
            break
        base = [_normalize_token(tokens[k]) for k in range(period)]
        if any(not token for token in base):
            continue
        repeats = 1
        while (repeats + 1) * period <= total and all(
            _normalize_token(tokens[repeats * period + k]) == base[k]
            for k in range(period)
        ):
            repeats += 1
        if repeats < 2:
            continue
        if repeats * period / total >= REPETITION_COVERAGE_THRESHOLD:
            return True
    return False


def _split_segments(
    words: list[dict[str, float | str]],
) -> list[list[dict[str, float | str]]]:
    """按自然停顿与时长上限（默认 6.0s）把词流切成候选片段。

    断句规则：
    - 词间停顿达到 :data:`PAUSE_GAP_SECONDS`：正常断句；
    - 累计时长达到 max_segment（默认 6.0s）：若当前词与上一词
      仍属同一连贯语流（gap < 0.25s）且上一词没有收尾，允许弹性延长，
      直到遇到句末标点或累计时长触到 soft_max（默认 8.0s）为止——
      避免把句尾最后一个短词（如 0.3s 的“없어요?”）
      单独劈成一条碎片字幕。
    """
    if not words:
        return []

    max_segment = resolve_max_segment_seconds()
    soft_max = resolve_soft_max_segment_seconds()
    pause_gap = resolve_pause_gap_seconds()
    segments: list[list[dict[str, float | str]]] = []
    current: list[dict[str, float | str]] = [words[0]]

    for w in words[1:]:
        seg_start = float(current[0]["start"])
        gap = float(w["start"]) - float(current[-1]["end"])
        projected = float(w["end"]) - seg_start

        if gap >= pause_gap:
            # 自然句读停顿：优先在此断句。
            segments.append(current)
            current = [w]
            continue

        if projected >= max_segment:
            # 常规上限已到：句子还没收尾且语流连贯时，弹性延长到软上限。
            coherent = gap < _COHERENT_GAP_SECONDS
            unfinished = not _ends_sentence(str(current[-1]["word"]))
            if coherent and unfinished and projected <= soft_max:
                current.append(w)
                continue
            segments.append(current)
            current = [w]
            continue

        current.append(w)

    segments.append(current)
    return segments


def _merge_short_segments(
    segments: list[list[dict[str, float | str]]],
) -> list[list[dict[str, float | str]]]:
    """合并过短片段，避免 0.2~0.5 秒的碎片字幕。

    两轮合并：
    1. 短片段吸收下一段（合并后不超过 max_segment，默认 6.0s）；
    2. 兜底向前贴靠：仍过短的片段（多出现在句尾）与前一段间隔 < 0.35s
       且合并后不超过弹性上限（默认 8.0s）时，并入前一段。
    """
    if len(segments) <= 1:
        return segments

    max_segment = resolve_max_segment_seconds()
    soft_max = resolve_soft_max_segment_seconds()
    min_segment = resolve_min_segment_seconds()
    merged: list[list[dict[str, float | str]]] = [segments[0]]
    for seg in segments[1:]:
        prev = merged[-1]
        prev_dur = float(prev[-1]["end"]) - float(prev[0]["start"])
        combined_dur = float(seg[-1]["end"]) - float(prev[0]["start"])
        if prev_dur < min_segment and combined_dur <= max_segment:
            merged[-1] = prev + seg
        else:
            merged.append(seg)

    # 第二轮：仍过短的片段向前贴靠，消灭句尾碎片。
    result: list[list[dict[str, float | str]]] = []
    for seg in merged:
        seg_dur = float(seg[-1]["end"]) - float(seg[0]["start"])
        if result and seg_dur < min_segment:
            prev = result[-1]
            gap = float(seg[0]["start"]) - float(prev[-1]["end"])
            combined_dur = float(seg[-1]["end"]) - float(prev[0]["start"])
            if gap < _TAIL_ATTACH_GAP_SECONDS and combined_dur <= soft_max:
                result[-1] = prev + seg
                continue
        result.append(seg)
    return result


def _ends_sentence(text: str) -> bool:
    """判断一个词是否为句末（带句末标点）。

    用于弹性断句：句子还没收尾时允许突破 3.5 秒上限继续吸收，
    收到句末标点才在下一个词边界断开。
    """
    stripped = text.strip()
    if not stripped:
        return False
    return stripped[-1] in _SENTENCE_END_CHARS


def _compose_text(seg: list[dict[str, float | str]], language: str = "ko") -> str:
    """拼接片段文本，并对整段由同一短语反复构成的残留幻觉做最终压缩。

    语种相关的拼接规则：韩语按空格分词（``" ".join``）；日语没有词间空格，
    片段含假名时紧凑拼接（仅当相邻两侧都是 ASCII 字母数字才保留一个空格）。
    """
    tokens = [str(w["word"]).strip() for w in seg if str(w["word"]).strip()]
    if not tokens:
        return ""
    if len(tokens) > 1 and all(_normalize_token(t) == _normalize_token(tokens[0])
                               for t in tokens):
        tokens = tokens[:1]
    if _is_japanese_segment(tokens, language):
        return _join_japanese_tokens(tokens)
    return " ".join(tokens)


def _is_japanese_segment(tokens: list[str], language: str) -> bool:
    """判定片段是否按日文规则拼接。

    语种标记为 ``ja`` 或 ``auto`` 时才可能走日文规则；``ko`` 一律按韩语
    （空格分隔）处理。片段必须**含假名**（平假名 / 片假名）才认定是日文——
    纯英文台词（片头幻听、英文缩写）即使在 ja 任务里也必须保留词间空格。
    """
    if language not in ("ja", LANGUAGE_AUTO):
        return False
    return bool(_KANA_RE.search("".join(tokens)))


def _join_japanese_tokens(tokens: list[str]) -> str:
    """日语紧凑拼接：词块之间不插空格，除非相邻两侧都是 ASCII 字母数字。

    例：``["今日は", "いい天気ですね"]`` -> ``"今日はいい天気ですね"``；
    ``["OK", "OK"]`` -> ``"OK OK"``（英文缩写仍需分隔）。
    """
    parts: list[str] = [tokens[0]]
    for prev, cur in zip(tokens, tokens[1:]):
        if _is_ascii_word_char(prev[-1]) and _is_ascii_word_char(cur[0]):
            parts.append(" ")
        parts.append(cur)
    return "".join(parts)


def _is_ascii_word_char(ch: str) -> bool:
    """判断字符是否为 ASCII 字母或数字（决定日文拼接时是否保留空格）。"""
    return ch.isascii() and ch.isalnum()


def _is_meaningless(token: str) -> bool:
    """空白、纯标点、纯符号（含 ♪/♫ 等音乐符号，Unicode 类别 So/Sk）视为无意义。

    韩文正常音节的类别为 Lo（Letter other），不会被符号规则误伤。
    """
    stripped = token.strip()
    if not stripped:
        return True
    return all(
        unicodedata.category(ch).startswith(("P", "S"))
        or ch.isspace()
        for ch in stripped
    )


def _normalize_token(token: str) -> str:
    """重复判定用的归一化：去首尾空白与句读标点，便于比较词干。"""
    return token.strip().strip(".,!?~…·、。！？").casefold()


def _to_float(value: object) -> float:
    """宽松浮点解析，非法/缺失值归零（由上层时间约束兜底）。"""
    try:
        return max(0.0, float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _to_optional_float(value: object) -> float | None:
    """宽松浮点解析，字段缺失或非法时返回 None（与 0 区分开）。

    whisper 的 no_speech_prob / avg_logprob 缺失时必须与“值为 0”区分：
    缺失表示模型没给这个信息，不能据此判定幻觉。
    """
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
