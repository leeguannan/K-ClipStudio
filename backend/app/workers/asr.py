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
import importlib.util
import json
import logging
import os
import re
import shutil
import sys
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Callable

from ..schemas import SubtitleItem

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
SUPPORTED_LANGUAGES = ("ko", "ja", LANGUAGE_AUTO)

# 单条字幕目标上限（规范硬性要求“尽量不超过 3.5 秒”）。
MAX_SEGMENT_SECONDS = 3.5
# 弹性上限：句子尚未结束且语流连贯时，允许突破 3.5 秒继续吸收，
# 直到遇到句末标点或触到该上限为止，避免把句尾最后一个短词
# （例如 0.3s 的“없어요?”）单独劈成一条碎片字幕。
SOFT_MAX_SEGMENT_SECONDS = 4.4
# 词间停顿达到该阈值视为自然句读，优先在此断句。
PAUSE_GAP_SECONDS = 0.5
# 短于该时长的片段在合并 pass 中尝试与邻接片段合并。
MIN_SEGMENT_SECONDS = 0.7
# 时间戳保留精度，与 media_info 的三位小数风格一致。
_TIME_ROUND = 3

# ---- Whisper 幻觉过滤阈值 ------------------------------------------------

# no_speech_prob 超过该值，说明这一段大概率是 BGM / 掌声 / 纯静音被模型
# “听”出了不存在的台词。配合“短片段或不含源语种文字”条件才丢弃，避免误伤长句。
NO_SPEECH_PROB_THRESHOLD = 0.65
# avg_logprob 低于该值，说明模型对该段的置信度极低（典型的幻觉段）。
AVG_LOGPROB_THRESHOLD = -1.2
# 段级文本在去除空白与标点后的字符数超过该值就不按“短片段”处理。
SHORT_SEGMENT_MAX_CHARS = 24
# 判定“孤立非源语种幻觉词”的时长与字符数上限（如片头的 Truck / MBC）。
ISOLATED_HALLUCINATION_MAX_SECONDS = 0.8
ISOLATED_HALLUCINATION_MAX_CHARS = 20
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
# 句末标点，用于判断词是否给句子收了尾。
_SENTENCE_END_CHARS = ".?!…。？！"
# 判断语流是否连贯的词间间隔上限（秒）。
_COHERENT_GAP_SECONDS = 0.25
# 过短片段向前贴靠时允许的最大词间间隔（秒）。
_TAIL_ATTACH_GAP_SECONDS = 0.35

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
import sys

import mlx_whisper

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

        raw_json: Path | None = None
        try:
            raw_json = workdir / f".whisper_raw_{uuid.uuid4().hex}.json"
            raw = await self._run_whisper_subprocess(
                wav_path, raw_json, on_progress,
                initial_prompt=initial_prompt,
                language=effective_language,
            )
            items = build_subtitles(raw, language=effective_language)
            if on_progress:
                on_progress(100.0, f"转写完成，共 {len(items)} 条字幕")
            logger.info("语音转写完成（语种 %s）: %d 条字幕", effective_language, len(items))
            return items
        finally:
            if raw_json is not None:
                raw_json.unlink(missing_ok=True)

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


# ---- 纯函数后处理：词级时间戳 -> SubtitleItem（不依赖 mlx，可独立单测） ----


def build_subtitles(raw: dict[str, Any], language: str = "ko") -> list[SubtitleItem]:
    """把 mlx-whisper 原始结果切分/合并为规范字幕条目。

    处理顺序：展开词级时间戳（跳过高静音概率/低置信度的幻觉段）→ 清洗无意义
    token 与连续重复幻觉 → 按自然停顿与 3.5 秒上限弹性断句 → 过短片段邻接
    合并 → 丢弃孤立的非源语种幻觉词 → 构造 id 从 0 递增的 SubtitleItem。

    ``language`` 为原片语种（``ko`` / ``ja`` / ``auto``），决定片段文本的拼接
    规则（日语无词间空格）；``auto`` 时按片段内容自动判别。
    """
    words = _extract_words(raw)
    cleaned = _dedupe_tokens(words)
    segments = _split_segments(cleaned)
    segments = _merge_short_segments(segments)

    items: list[SubtitleItem] = []
    for seg in segments:
        text = _compose_text(seg, language)
        if not text:
            continue
        start = round(seg[0]["start"], _TIME_ROUND)
        end = round(seg[-1]["end"], _TIME_ROUND)
        # 防御：极端情况下词级 end==start，补 50ms 满足 SubtitleItem 校验。
        if end <= start:
            end = round(start + 0.05, _TIME_ROUND)
        # 片头 BGM / 掌声常被 whisper 听成孤立的外文词（Truck / MBC / Subtitles），
        # 含源语种文字的片段（含中韩英混杂）一律保留。
        if _is_non_source_hallucination(text, end - start):
            continue
        # id 用 len(items) 而非循环下标：过滤掉空段/幻觉段后编号依然严格连续。
        items.append(SubtitleItem(id=len(items), start=start, end=end, ko=text, zh=""))
    return items


def _extract_words(raw: dict[str, Any]) -> list[dict[str, float | str]]:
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
        if _is_isolated_non_source_segment(segment):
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


def _is_hallucination_segment(segment: dict[str, Any]) -> bool:
    """判断整段是否为 whisper 幻觉（静音/BGM 幻听），用于段级丢弃。

    仅当“短片段或不含源语种文字”与“置信度异常”两个条件同时成立才丢弃：
    长句即使 no_speech_prob 偏高也可能是真实台词的一部分。
    """
    text = str(segment.get("text") or "")
    if not text:
        return False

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


def _is_non_source_hallucination(text: str, duration: float) -> bool:
    """判断整条字幕是否为孤立的非源语种幻觉词。

    典型场景：片头 BGM 被 whisper 听成 ``Truck`` / ``MBC`` / ``Subtitles``
    这类 0~0.4 秒的外文碎片。只要片段含源语种文字（韩文 / 日文假名 / 汉字，
    哪怕中韩英混杂）就一律保留。
    """
    if not text:
        return False
    if _SOURCE_TEXT_RE.search(text):
        return False
    compact = "".join(text.split())
    if not compact:
        return False
    return (
        duration <= ISOLATED_HALLUCINATION_MAX_SECONDS
        and len(compact) <= ISOLATED_HALLUCINATION_MAX_CHARS
    )


def _is_isolated_non_source_segment(segment: dict[str, Any]) -> bool:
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
    return _is_non_source_hallucination(text, max(0.0, end - start))


def _dedupe_tokens(
    words: list[dict[str, float | str]],
) -> list[dict[str, float | str]]:
    """清洗无意义 token，并压缩连续重复的幻觉词。"""
    kept: list[dict[str, float | str]] = []
    for w in words:
        token = str(w["word"]).strip()
        if _is_meaningless(token):
            continue
        # 连续相同 token（归一化后）只保留首次出现，时间戳扩展到最后一次，
        # 直接吞掉 whisper 常见的“네 네 네 …”“감사합니다 감사합니다 …”幻觉。
        if kept and _normalize_token(token) == _normalize_token(str(kept[-1]["word"])):
            kept[-1]["end"] = w["end"]
            continue
        kept.append({"word": token, "start": w["start"], "end": w["end"]})
    return kept


def _split_segments(
    words: list[dict[str, float | str]],
) -> list[list[dict[str, float | str]]]:
    """按自然停顿与 3.5 秒上限把词流切成候选片段。

    断句规则：
    - 词间停顿达到 :data:`PAUSE_GAP_SECONDS`：正常断句；
    - 累计时长达到 :data:`MAX_SEGMENT_SECONDS`（3.5s）：若当前词与上一词
      仍属同一连贯语流（gap < 0.25s）且上一词没有收尾，允许弹性延长，
      直到遇到句末标点或累计时长触到 :data:`SOFT_MAX_SEGMENT_SECONDS`
      （4.4s）为止——避免把句尾最后一个短词（如 0.3s 的“없어요?”）
      单独劈成一条碎片字幕。
    """
    if not words:
        return []

    segments: list[list[dict[str, float | str]]] = []
    current: list[dict[str, float | str]] = [words[0]]

    for w in words[1:]:
        seg_start = float(current[0]["start"])
        gap = float(w["start"]) - float(current[-1]["end"])
        projected = float(w["end"]) - seg_start

        if gap >= PAUSE_GAP_SECONDS:
            # 自然句读停顿：优先在此断句。
            segments.append(current)
            current = [w]
            continue

        if projected >= MAX_SEGMENT_SECONDS:
            # 常规上限已到：句子还没收尾且语流连贯时，弹性延长到软上限。
            coherent = gap < _COHERENT_GAP_SECONDS
            unfinished = not _ends_sentence(str(current[-1]["word"]))
            if coherent and unfinished and projected <= SOFT_MAX_SEGMENT_SECONDS:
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
    1. 短片段吸收下一段（合并后不超过 3.5s）——与既有行为一致；
    2. 兜底向前贴靠：仍过短的片段（多出现在句尾）与前一段间隔 < 0.35s
       且合并后不超过弹性上限 4.4s 时，并入前一段。
    """
    if len(segments) <= 1:
        return segments

    merged: list[list[dict[str, float | str]]] = [segments[0]]
    for seg in segments[1:]:
        prev = merged[-1]
        prev_dur = float(prev[-1]["end"]) - float(prev[0]["start"])
        combined_dur = float(seg[-1]["end"]) - float(prev[0]["start"])
        if prev_dur < MIN_SEGMENT_SECONDS and combined_dur <= MAX_SEGMENT_SECONDS:
            merged[-1] = prev + seg
        else:
            merged.append(seg)

    # 第二轮：仍过短的片段向前贴靠，消灭句尾碎片。
    result: list[list[dict[str, float | str]]] = []
    for seg in merged:
        seg_dur = float(seg[-1]["end"]) - float(seg[0]["start"])
        if result and seg_dur < MIN_SEGMENT_SECONDS:
            prev = result[-1]
            gap = float(seg[0]["start"]) - float(prev[-1]["end"])
            combined_dur = float(seg[-1]["end"]) - float(prev[0]["start"])
            if gap < _TAIL_ATTACH_GAP_SECONDS and combined_dur <= SOFT_MAX_SEGMENT_SECONDS:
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
