"""AI 解说配音阶段——阿里云百炼 ``qwen3-tts-flash`` 纯 HTTP 合成器。

本模块只依赖 ``httpx``（不引入任何重型 SDK），与 :mod:`app.workers.translator`
同源：同一份 ``DASHSCOPE_API_KEY``、同一套「Key 只在请求头出现、绝不出现在
日志或异常文本里」的脱敏约定。

端点推导规则：

- ``DASHSCOPE_TTS_URL`` 显式配置时直接使用；
- 否则从 ``DASHSCOPE_BASE_URL``（形如
  ``https://dashscope.aliyuncs.com/compatible-mode/v1`` 或
  ``https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1``）
  提取 ``scheme://netloc``，拼成
  ``{origin}/api/v1/services/aigc/multimodal-generation/generation``。

音频产物统一落成**标准 PCM WAV**（单声道 24kHz / 16bit）：百炼返回的若是
非标准头或 mp3，先经 ffmpeg 转码再落盘，保证下游 FFmpeg 混音可直接消费。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import subprocess
import wave
from pathlib import Path
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TTS_MODEL = "qwen3-tts-flash"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# 百炼多模态生成（TTS）端点的固定后缀。
TTS_GENERATION_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 2

# 服务级错误（429/5xx）的退避序列：1s → 2s → 4s，最多重试 DEFAULT_MAX_RETRIES 次。
_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)

# 转码所需的统一音频参数：单声道 24kHz 16bit PCM（百炼 TTS 原生输出即此规格）。
_WAV_SAMPLE_RATE = 24000
_WAV_CHANNELS = 1
_WAV_SAMPLE_WIDTH = 2

# ffmpeg 候选路径：与 renderer.py / translator.py 保持一致（ffmpeg-full 优先）。
_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)

# 试听默认台词：短句、口语化，用于前端「试听音色」按钮。
DEFAULT_PREVIEW_TEXT = "大家好，这期综艺名场面真的笑到头掉，话不多说咱们直接看现场！"

# 内置精选音色目录：适合日韩综艺解说的百炼预置音色，按推荐顺序排列。
TTS_VOICES: list[dict[str, str]] = [
    {
        "id": "Vivian",
        "name": "十三（女）",
        "style": "拽萌吐槽、网感强，适合 SNL / 恋综吃瓜",
    },
    {
        "id": "Moon",
        "name": "月白（男）",
        "style": "率性松弛青年男声，适合日常搞笑、反转解说",
    },
    {
        "id": "Ethan",
        "name": "晨煦（男）",
        "style": "阳光活力男声，适合快节奏游戏挑战、整蛊",
    },
    {
        "id": "Momo",
        "name": "茉兔（女）",
        "style": "搞怪俏皮女声，适合无厘头沙雕综艺",
    },
    {
        "id": "Cherry",
        "name": "芊悦（女）",
        "style": "清亮亲切自然女声，适合轻快生活向",
    },
    {
        "id": "Serena",
        "name": "苏瑶（女）",
        "style": "温柔故事感女声，适合情感/访谈梳理",
    },
]

# 音色 id 白名单：仅允许目录内音色，避免把任意字符串塞进百炼请求。
TTS_VOICE_IDS: tuple[str, ...] = tuple(v["id"] for v in TTS_VOICES)
DEFAULT_VOICE = "Vivian"


class TTSError(RuntimeError):
    """TTS 合成阶段的编程级异常（流水线据此把任务转 FAILED）。"""


class BailianTTS:
    """百炼 ``qwen3-tts-flash`` 语音合成器（纯 HTTP REST）。"""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        tts_url: str | None = None,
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
            (model or os.environ.get("KCLIP_TTS_MODEL") or DEFAULT_TTS_MODEL).strip()
            or DEFAULT_TTS_MODEL
        )
        explicit_url = (tts_url or os.environ.get("DASHSCOPE_TTS_URL") or "").strip()
        self.tts_url = explicit_url or derive_tts_url(self.base_url)
        if request_timeout is not None:
            self.request_timeout = float(request_timeout)
        else:
            self.request_timeout = _float_env("KCLIP_TTS_TIMEOUT", DEFAULT_TIMEOUT)
        self.max_retries = max(0, int(max_retries))

    # ---- 对外能力 ---------------------------------------------------------

    def is_configured(self) -> bool:
        """是否具备调用百炼 TTS 的最低条件（Key + 端点）。"""
        return bool(self.api_key) and bool(self.tts_url)

    async def synthesize_to_wav(
        self,
        text: str,
        voice: str = DEFAULT_VOICE,
        out_path: Path | str = "narration.wav",
    ) -> float:
        """合成中文旁白并落成标准 WAV，返回精确时长（秒）。

        ``out_path`` 的父目录不存在时自动创建；写入过程先落 ``.part`` 临时文件
        再原子替换，避免中途失败留下半个 WAV 被下游误读。
        """
        if not self.api_key:
            raise TTSError(
                "未配置阿里云百炼 API Key，请在根目录 .env 设置 "
                "DASHSCOPE_API_KEY 后重试"
            )
        content = (text or "").strip()
        if not content:
            raise TTSError("解说词为空，无法合成语音")
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        voice_id = normalize_voice(voice)

        audio_bytes = await self._request_audio(content, voice_id)
        part = target.with_name(target.name + ".part")
        try:
            part.write_bytes(audio_bytes)
            # 百炼返回的可能是非标准 WAV 头或 mp3；统一转成标准 PCM WAV。
            duration = self._ensure_standard_wav(part, target)
        finally:
            if part.exists():
                part.unlink()
        return duration

    async def synthesize_preview_bytes(
        self,
        voice: str = DEFAULT_VOICE,
        text: str | None = None,
    ) -> bytes:
        """合成一段试听语音，返回 WAV 字节（供前端 ``<audio>`` 直接播放）。"""
        if not self.api_key:
            raise TTSError(
                "未配置阿里云百炼 API Key，请在根目录 .env 设置 "
                "DASHSCOPE_API_KEY 后重试"
            )
        content = (text or "").strip() or DEFAULT_PREVIEW_TEXT
        voice_id = normalize_voice(voice)

        audio_bytes = await self._request_audio(content, voice_id)
        # 试听同样保证是标准 WAV：用临时目录转码后再读回字节。
        tmp_dir = Path(_temp_dir())
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            src = tmp_dir / "preview.src"
            dst = tmp_dir / "preview.wav"
            src.write_bytes(audio_bytes)
            self._convert_to_wav(src, dst)
            return dst.read_bytes()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ---- 百炼 HTTP 适配 --------------------------------------------------

    async def _request_audio(self, text: str, voice: str) -> bytes:
        """调用百炼 TTS 端点并返回音频字节。"""
        payload = {
            "model": self.model,
            "input": {
                "text": text,
                "voice": voice,
                "language_type": "Chinese",
            },
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        attempt = 0
        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            while True:
                try:
                    resp = await client.post(self.tts_url, json=payload, headers=headers)
                except httpx.HTTPError as exc:
                    if attempt >= self.max_retries:
                        raise TTSError(
                            f"访问阿里云百炼 TTS 失败（{type(exc).__name__}）："
                            f"{self._scrub(str(exc))}；tts_url={self.tts_url!r}"
                        ) from exc
                    delay = _RETRY_BACKOFF_SECONDS[
                        min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                    ]
                    logger.warning(
                        "百炼 TTS 请求异常（%s），%.1fs 后重试（第 %d 次）",
                        type(exc).__name__, delay, attempt + 1,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue

                status = resp.status_code
                body_text = resp.text or ""
                if status == 200:
                    return await self._extract_audio(client, body_text)

                if status in (401, 403):
                    raise TTSError(
                        f"阿里云百炼返回 HTTP {status}：请检查 DASHSCOPE_API_KEY "
                        f"是否有效、是否已开通 qwen3-tts-flash 权限。"
                    )

                if status == 404:
                    if "model_not_found" in body_text.lower():
                        raise TTSError(
                            f"阿里云百炼返回 HTTP 404：当前业务空间未开通模型 "
                            f"{self.model!r}。请在仓库根 .env 用 KCLIP_TTS_MODEL "
                            f"切换到该空间已开通的模型，或确认 qwen3-tts-flash "
                            f"已在该工作空间开通。"
                        )
                    raise TTSError(
                        f"阿里云百炼 TTS 端点返回 HTTP 404：请核对地域与端点"
                        f"（当前 {self.tts_url}）。"
                    )

                if status == 429 or status >= 500:
                    if attempt >= self.max_retries:
                        # 带上脱敏后的响应片段便于定位；Key 明文绝不能出现在异常里。
                        detail = self._scrub(body_text).strip()[:300]
                        suffix = f"；响应：{detail}" if detail else ""
                        raise TTSError(
                            f"阿里云百炼 TTS 服务暂时不可用（HTTP {status}），"
                            f"已重试 {self.max_retries} 次；tts_url={self.tts_url!r}"
                            f"{suffix}"
                        )
                    delay = _RETRY_BACKOFF_SECONDS[
                        min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                    ]
                    logger.warning(
                        "百炼 TTS 返回 HTTP %s，%.1fs 后重试（第 %d 次）",
                        status, delay, attempt + 1,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue

                raise TTSError(
                    f"阿里云百炼 TTS 返回 HTTP {status}：{self._scrub(body_text)[:300]}"
                )

    async def _extract_audio(
        self, client: httpx.AsyncClient, body_text: str
    ) -> bytes:
        """从百炼响应中取出音频字节：优先 ``output.audio.url``，兼容 base64。"""
        try:
            body = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise TTSError(f"百炼 TTS 响应不是合法 JSON: {exc}") from exc
        output = body.get("output") or {}
        audio = output.get("audio") or {}

        url = str(audio.get("url") or "").strip()
        if url:
            try:
                resp = await client.get(url)
            except httpx.HTTPError as exc:
                raise TTSError(
                    f"下载百炼 TTS 音频失败（{type(exc).__name__}）："
                    f"{self._scrub(str(exc))}"
                ) from exc
            if resp.status_code != 200:
                raise TTSError(
                    f"下载百炼 TTS 音频失败（HTTP {resp.status_code}）"
                )
            if not resp.content:
                raise TTSError("百炼 TTS 音频下载为空")
            return resp.content

        data = str(audio.get("data") or "").strip()
        if data:
            try:
                return base64.b64decode(data, validate=False)
            except (ValueError, TypeError) as exc:
                raise TTSError(f"百炼 TTS 音频 base64 解码失败: {exc}") from exc

        raise TTSError(
            "百炼 TTS 响应缺少音频内容（output.audio.url 与 output.audio.data 均为空）"
        )

    # ---- 音频后处理 ------------------------------------------------------

    def _ensure_standard_wav(self, src: Path, dst: Path) -> float:
        """确保 ``dst`` 是标准 PCM WAV，返回时长（秒）。

        先尝试用标准库 ``wave`` 直读；读不出（非标准头 / mp3）则经 ffmpeg
        转码为单声道 24kHz 16bit WAV 后再读。
        """
        duration = self._probe_wav_duration(src)
        if duration is not None:
            shutil.copyfile(src, dst)
            return duration

        self._convert_to_wav(src, dst)
        duration = self._probe_wav_duration(dst)
        if duration is None:
            raise TTSError("百炼 TTS 音频转码后仍无法解析时长")
        return duration

    @staticmethod
    def _probe_wav_duration(path: Path) -> float | None:
        """用标准库 ``wave`` 读时长；失败返回 None（交由 ffmpeg 转码兜底）。"""
        try:
            with wave.open(str(path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate()
                if rate <= 0 or frames <= 0:
                    return None
                return frames / float(rate)
        except (wave.Error, OSError, EOFError):
            return None

    @staticmethod
    def _convert_to_wav(src: Path, dst: Path) -> None:
        """用 ffmpeg 把任意音频转成单声道 24kHz 16bit PCM WAV。"""
        ffmpeg = _resolve_ffmpeg()
        if ffmpeg is None:
            raise TTSError(
                "未找到 ffmpeg，无法把百炼 TTS 音频转成标准 WAV；"
                "请安装 ffmpeg 或改用返回标准 WAV 的模型"
            )
        cmd = [
            ffmpeg, "-y", "-i", str(src),
            "-ac", str(_WAV_CHANNELS),
            "-ar", str(_WAV_SAMPLE_RATE),
            "-c:a", "pcm_s16le",
            str(dst),
        ]
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, check=False
        )
        if proc.returncode != 0 or not dst.exists():
            tail = (proc.stderr or "")[-600:]
            raise TTSError(f"ffmpeg 转换百炼 TTS 音频失败（退出码 {proc.returncode}）：{tail}")

    # ---- 工具 ------------------------------------------------------------

    def _scrub(self, text: str) -> str:
        """脱敏：把 Key 明文替换为 ``***``（日志与异常共用）。"""
        if not self.api_key:
            return text
        return text.replace(self.api_key, "***")


def derive_tts_url(base_url: str) -> str:
    """从百炼 base_url 推导 TTS 生成端点。

    ``https://dashscope.aliyuncs.com/compatible-mode/v1`` 与
    ``https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1``
    都会得到 ``{origin}/api/v1/services/aigc/multimodal-generation/generation``。
    """
    raw = (base_url or "").strip().rstrip("/")
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""
    if not origin:
        parsed = urlparse(DEFAULT_BASE_URL)
        origin = f"{parsed.scheme}://{parsed.netloc}"
    return f"{origin}{TTS_GENERATION_PATH}"


def normalize_voice(voice: str | None) -> str:
    """校验音色 id；未知音色回落到默认 Vivian。"""
    candidate = (voice or "").strip()
    if not candidate:
        return DEFAULT_VOICE
    if candidate in TTS_VOICE_IDS:
        return candidate
    lowered = {v.lower(): v for v in TTS_VOICE_IDS}
    return lowered.get(candidate.lower(), DEFAULT_VOICE)


def _resolve_ffmpeg() -> str | None:
    """定位 ffmpeg 可执行文件（PATH 优先，其次候选路径）。"""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in _FFMPEG_CANDIDATE_PATHS:
        if Path(candidate).exists():
            return candidate
    return None


def _temp_dir() -> str:
    import tempfile

    return tempfile.mkdtemp(prefix="kclip_tts_")


def _float_env(key: str, default: float) -> float:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default
