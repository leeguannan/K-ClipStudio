"""视频采集阶段（Stage: DOWNLOADING）。

职责：
1. 用 yt-dlp 下载不超过 1080p 的 MP4（可选 cookies.txt），通过 progress_hooks
   实时回传下载百分比；
2. 用 ffprobe 提取宽高 / FPS / 时长 / 编码等媒体信息；
3. 用 h264_videotoolbox 硬编快速生成 480p 代理文件 proxy_480p.mp4，供前端
   低开销预览与听音；硬编不可用时回退 libx264 软编并显式告警。

yt_dlp 采用函数内延迟导入：本模块顶层不依赖 yt_dlp，使其在仅安装 ffmpeg 的
环境下仍可被导入、对 ffprobe/proxy 逻辑做单测；下载能力在 requirements 安装
后才可用，缺失时抛出带安装指引的明确异常而非隐式 ImportError。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 进度回调：percent 为 0-100，message 为人类可读的阶段说明。
# 刻意定义为同步签名——yt-dlp 的 progress_hook 运行在工作线程，回调内部需自行
# 用 loop.call_soon_threadsafe 把事件投回事件循环（见 orchestrator 的桥接）。
ProgressHook = Callable[[float, str], None]

# 仅取不超过 1080p 的流，优先独立视频+音频合并为 mp4，逐级回退到单文件最佳。
_FORMAT_SELECTOR = (
    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
    "best[height<=1080][ext=mp4]/"
    "best[height<=1080]"
)
_PROXY_HEIGHT = 480
_PROXY_V_BITRATE = "1500k"

# ffmpeg 候选路径：与 workers/renderer.py 的 _FFMPEG_CANDIDATE_PATHS 保持一致，
# macOS 上 homebrew 默认的 ffmpeg 与 ffmpeg-full 是两个不同的安装，前者路径不同，
# 剪裁只依赖编码能力（不需要 drawtext/ass），因此按「路径存在即可用」探测。
_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)

# 剪裁时的视频质量档：硬编用 -q:v（量化器），软编用 -crf + -preset。
# 严禁把两套参数混用：videotoolbox 收到 -crf 会直接报错。
_TRIM_VT_Q = "68"
_TRIM_X264_CRF = "18"
_TRIM_X264_PRESET = "veryfast"
_TRIM_AUDIO_BITRATE = "192k"

# 富元数据抽取上限：简介截断字符数、保留标签条数。
_DESCRIPTION_LIMIT = 1500
_TAG_LIMIT = 15


class DownloaderError(RuntimeError):
    """采集阶段的统一异常类型，便于 orchestrator 区分失败来源。"""


@dataclass(frozen=True)
class MediaInfo:
    """ffprobe 提取的媒体元数据，落库为 TaskResponse.media_info 字典。"""

    width: int
    height: int
    fps: float
    duration: float
    video_codec: str | None
    audio_codec: str | None
    has_audio: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DownloadOutcome:
    """一次下载的产物：落盘源文件路径、原视频标题与富元数据。

    ``metadata`` 是 yt-dlp ``info`` 字典里挑出的可用字段（标题、频道、简介、
    标签、时长），供翻译阶段做「结合视频画面 + 元数据」的看图精翻。
    新增字段带默认值，保持向后兼容。
    """

    source_path: Path
    title: str | None
    metadata: dict[str, Any] = field(default_factory=dict)


class VideoDownloader:
    """封装 yt-dlp 下载、ffprobe 探测与代理片生成。"""

    def __init__(
        self,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self._videotoolbox_ok: bool | None = None
        # 二进制路径 → 编码器选择的缓存（不同 ffmpeg 能力可能不同）。
        self._encoder_cache: dict[str, str] = {}

    # ---- 公开原子能力 ---------------------------------------------------

    async def download(
        self,
        source_url: str,
        workdir: Path,
        cookies_path: str | None = None,
        on_progress: ProgressHook | None = None,
    ) -> DownloadOutcome:
        """下载源视频到 workdir，返回落盘文件路径与原视频标题。"""
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        if cookies_path is not None and not Path(cookies_path).is_file():
            raise DownloaderError(f"cookies 文件不存在: {cookies_path}")

        before = {p.name for p in workdir.iterdir()}
        try:
            title, metadata = await asyncio.to_thread(
                self._blocking_download, source_url, workdir, cookies_path, on_progress
            )
        except DownloaderError:
            raise
        except Exception as exc:  # yt-dlp 内部异常归一化
            raise DownloaderError(f"yt-dlp 下载失败: {exc}") from exc

        source = self._locate_new_file(workdir, before)
        if source is None:
            raise DownloaderError("下载结束但未在工作目录发现新增的视频文件")
        logger.info("下载完成: %s (title=%s)", source, title)
        return DownloadOutcome(source_path=source, title=title, metadata=metadata)

    async def probe(self, video_path: Path) -> MediaInfo:
        """用 ffprobe 读取宽高、FPS、时长与音视频编码。"""
        video_path = Path(video_path)
        if not video_path.is_file():
            raise DownloaderError(f"待探测文件不存在: {video_path}")

        cmd = [
            self.ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(video_path),
        ]
        stdout, _ = await self._run(cmd)
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise DownloaderError(f"ffprobe 输出无法解析为 JSON: {exc}") from exc
        return self._parse_media_info(payload)

    async def make_proxy(
        self,
        source_path: Path,
        proxy_path: Path,
        duration: float | None = None,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """生成 480p 代理 MP4，优先 videotoolbox 硬编，回退 libx264。"""
        source_path = Path(source_path)
        proxy_path = Path(proxy_path)
        proxy_path.parent.mkdir(parents=True, exist_ok=True)

        encoder = await self._select_encoder()
        if encoder == "libx264":
            logger.warning("h264_videotoolbox 不可用，回退 libx264 软编生成代理片")

        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-i",
            str(source_path),
            "-vf",
            f"scale=-2:{_PROXY_HEIGHT}",
            "-c:v",
            encoder,
            "-b:v",
            _PROXY_V_BITRATE,
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            "-progress",
            "pipe:1",
            "-nostats",
            str(proxy_path),
        ]
        await self._run_with_progress(cmd, duration, on_progress, prefix="proxy")
        if not proxy_path.is_file() or proxy_path.stat().st_size == 0:
            raise DownloaderError(f"代理片生成失败或为空: {proxy_path}")
        logger.info("代理片生成完成: %s (encoder=%s)", proxy_path, encoder)
        return proxy_path

    async def trim_video(
        self,
        source_path: Path,
        output_path: Path,
        start: float,
        end: float,
        *,
        has_audio: bool = True,
        duration: float | None = None,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """精准裁剪出 ``[start, end]`` 区间的视频片段（去广告用）。

        **为什么不用 ``-c copy``**：YouTube MP4 的关键帧间隔常达 2~5 秒，
        直接无损切片会把片头几秒的关键帧一起切进来，造成开头黑屏、音画
        不同步，甚至把正片第一句话截掉。因此这里统一采用「精准寻址 +
        重编码」：``-ss`` 放在 ``-i`` 之前定位起点，配合 ``-t`` 截取时长，
        视频重编码到 h264_videotoolbox（不可用回退 libx264）。

        ``duration`` 为源片总时长（用于把终点夹到片长以内）；裁剪输出时长
        恒为 ``end - start``。
        """
        source_path = Path(source_path)
        output_path = Path(output_path)
        if not source_path.is_file():
            raise DownloaderError(f"待剪裁的源视频不存在: {source_path}")

        if duration is not None and duration > 0:
            end = min(end, duration)
        if start < 0:
            start = 0.0
        clip_len = end - start
        if clip_len <= 0:
            raise DownloaderError(
                f"剪裁区间非法: start={start:.3f}s end={end:.3f}s（终点须晚于起点）"
            )

        ffmpeg = self._resolve_ffmpeg()
        encoder = await self._select_encoder_for(ffmpeg)
        if encoder == "libx264":
            logger.warning("h264_videotoolbox 不可用，回退 libx264 软编剪裁")

        cmd = [
            ffmpeg,
            "-y",
            "-ss",
            f"{start:.3f}",
            "-i",
            str(source_path),
            "-t",
            f"{clip_len:.3f}",
            "-map",
            "0:v:0",
        ]
        if has_audio:
            cmd += ["-map", "0:a?", "-c:a", "aac", "-b:a", _TRIM_AUDIO_BITRATE]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", encoder]
        if encoder == "h264_videotoolbox":
            cmd += ["-q:v", _TRIM_VT_Q]
        else:
            cmd += ["-crf", _TRIM_X264_CRF, "-preset", _TRIM_X264_PRESET]
        cmd += [
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-avoid_negative_ts",
            "make_zero",
            "-progress",
            "pipe:1",
            "-nostats",
        ]

        output_path.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件：ffmpeg 中途失败时不会留下半截产物覆盖真实源片。
        # 注意临时名必须保留原扩展名（*.part.mp4 而非 *.mp4.part）：
        # ffmpeg 靠扩展名推断封装格式，`.part` 结尾会直接报
        # "Unable to find a suitable output format"。
        tmp_path = output_path.with_name(f".{output_path.stem}.part{output_path.suffix}")
        tmp_path.unlink(missing_ok=True)
        try:
            await self._run_with_progress(
                cmd + [str(tmp_path)], clip_len, on_progress, prefix="剪裁"
            )
            if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                raise DownloaderError(f"剪裁产物生成失败或为空: {tmp_path}")
            tmp_path.replace(output_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        logger.info(
            "剪裁完成: %s -> %s (%.3fs ~ %.3fs, encoder=%s)",
            source_path, output_path, start, end, encoder,
        )
        return output_path

    # ---- yt-dlp 阻塞实现（工作线程内执行） ------------------------------

    def _blocking_download(
        self,
        source_url: str,
        workdir: Path,
        cookies_path: str | None,
        on_progress: ProgressHook | None,
    ) -> tuple[str | None, dict[str, Any]]:
        """阻塞下载（工作线程内执行）。

        返回 ``(title, metadata)``：标题为 yt-dlp 提取到的原视频标题；元数据
        为从 ``info`` 字典中安全挑出的标题/频道/简介/标签/时长，供翻译阶段
        作为「结合视频画面 + 元数据」的上下文输入。
        """
        try:
            from yt_dlp import YoutubeDL
        except ImportError as exc:  # 显式安装指引，不暴露裸 ImportError
            raise DownloaderError(
                "未安装 yt_dlp，请先执行 pip install -r backend/requirements.txt"
            ) from exc

        # 独立视频流+音频流会各自触发一次 finished；只让第一次上抛 100%，
        # 第二次静默吞掉，避免前端看到无意义的 100% 闪跳。
        finished_emitted = False

        def hook(data: dict) -> None:
            nonlocal finished_emitted
            if on_progress is None:
                return
            status = data.get("status")
            if status == "finished":
                if finished_emitted:
                    return
                finished_emitted = True
                on_progress(100.0, "流下载完成，等待合并/收尾")
                return
            if status != "downloading":
                return
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes") or 0
            if total:
                on_progress(min(99.0, downloaded / total * 100.0), "正在下载")
            else:
                on_progress(-1.0, "正在下载（总量未知）")

        ydl_opts = {
            "format": _FORMAT_SELECTOR,
            "outtmpl": str(workdir / "source.%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [hook],
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "restrictfilenames": True,
            "overwrites": True,
        }
        if cookies_path:
            ydl_opts["cookiefile"] = cookies_path

        with YoutubeDL(ydl_opts) as ydl:
            # download=True：一次调用同时完成元数据提取与下载，info 字典带 title。
            info = ydl.extract_info(source_url, download=True)
        if not isinstance(info, dict):
            return None, {}
        title = info.get("title")
        title = str(title) if title else None
        return title, self._extract_metadata(info)

    @staticmethod
    def _extract_metadata(info: dict) -> dict[str, Any]:
        """从 yt-dlp 的 ``info`` 字典中安全提取富元数据。

        只取字符串/数值/列表类型的稳定字段，缺失一律跳过；简介截断到 1500
        字符并压缩连续空行，标签只留前 15 个，避免把整段 HTML 描述塞进
        翻译阶段 prompt。
        """
        meta: dict[str, Any] = {}

        title = info.get("title")
        if title:
            meta["title"] = str(title)

        channel = info.get("channel") or info.get("uploader")
        if channel:
            meta["channel"] = str(channel)

        description = info.get("description")
        if description:
            text = str(description)[:_DESCRIPTION_LIMIT]
            # 压缩连续空行：韩综简介常带大段 \n\n，喂给模型纯属浪费 token。
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            if text:
                meta["description"] = text

        tags = info.get("tags")
        if isinstance(tags, list):
            cleaned = [str(tag) for tag in tags[:_TAG_LIMIT] if tag is not None]
            if cleaned:
                meta["tags"] = cleaned

        duration = info.get("duration")
        if duration is not None:
            try:
                meta["duration"] = float(duration)
            except (TypeError, ValueError):
                pass

        return meta

    # ---- ffprobe 解析 ---------------------------------------------------

    @staticmethod
    def _parse_media_info(payload: dict) -> MediaInfo:
        streams = payload.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if video is None:
            raise DownloaderError("ffprobe 未发现视频流，无法处理该素材")

        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        fps = _parse_fraction(video.get("avg_frame_rate") or video.get("r_frame_rate"))
        duration = _parse_float(payload.get("format", {}).get("duration"))
        if duration <= 0:
            duration = _parse_float(video.get("duration"))

        if width <= 0 or height <= 0:
            raise DownloaderError(f"ffprobe 报告非法分辨率: {width}x{height}")
        return MediaInfo(
            width=width,
            height=height,
            fps=round(fps, 3),
            duration=round(duration, 3),
            video_codec=video.get("codec_name"),
            audio_codec=audio.get("codec_name") if audio else None,
            has_audio=audio is not None,
        )

    # ---- ffmpeg 编码器探测与进度 ---------------------------------------

    def _resolve_ffmpeg(self) -> str:
        """解析一个可用的 ffmpeg 路径。

        候选顺序与 workers/renderer.py 的 ``_FFMPEG_CANDIDATE_PATHS`` 一致
        （ffmpeg-full 优先），剪裁只用编码能力、不需要 drawtext/ass，因此
        「路径存在且可执行」即可采用；全部落空时回退 ``shutil.which(self.ffmpeg_bin)``。
        """
        for candidate in _FFMPEG_CANDIDATE_PATHS:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        found = shutil.which(self.ffmpeg_bin)
        if found:
            return found
        raise DownloaderError(f"未找到 ffmpeg 可执行文件: {self.ffmpeg_bin}")

    async def _select_encoder_for(self, ffmpeg_bin: str) -> str:
        """探测指定 ffmpeg 是否支持 h264_videotoolbox，不可用回退 libx264。

        结果按二进制路径缓存，避免同一路径重复拉起进程。
        """
        cached = self._encoder_cache.get(ffmpeg_bin)
        if cached is not None:
            return cached
        stdout, _ = await self._run([ffmpeg_bin, "-hide_banner", "-encoders"])
        encoder = "h264_videotoolbox" if "h264_videotoolbox" in stdout else "libx264"
        self._encoder_cache[ffmpeg_bin] = encoder
        return encoder

    async def _select_encoder(self) -> str:
        """探测 h264_videotoolbox 是否可用，结果缓存；失败回退 libx264。"""
        if self._videotoolbox_ok is not None:
            return "h264_videotoolbox" if self._videotoolbox_ok else "libx264"
        if shutil.which(self.ffmpeg_bin) is None:
            raise DownloaderError(f"未找到 ffmpeg 可执行文件: {self.ffmpeg_bin}")
        stdout, _ = await self._run(
            [self.ffmpeg_bin, "-hide_banner", "-encoders"]
        )
        self._videotoolbox_ok = "h264_videotoolbox" in stdout
        return "h264_videotoolbox" if self._videotoolbox_ok else "libx264"

    async def _run_with_progress(
        self,
        cmd: list[str],
        duration: float | None,
        on_progress: ProgressHook | None,
        prefix: str,
    ) -> None:
        """执行 ffmpeg 并解析 -progress pipe:1 的 key=value 输出。"""
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if on_progress and text.startswith("out_time_us=") and duration:
                try:
                    out_us = int(text.split("=", 1)[1])
                    percent = min(99.0, (out_us / 1_000_000) / duration * 100.0)
                    on_progress(max(0.0, percent), f"{prefix} 转码中")
                except (ValueError, ZeroDivisionError):
                    pass
        stderr = await proc.stderr.read() if proc.stderr else b""
        code = await proc.wait()
        if code != 0:
            raise DownloaderError(
                f"ffmpeg 退出码 {code}: {stderr.decode('utf-8', 'replace')[-800:]}"
            )

    # ---- 通用 subprocess 与文件定位 -------------------------------------

    async def _run(self, cmd: list[str]) -> tuple[str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            raise DownloaderError(
                f"命令失败({proc.returncode}): {' '.join(cmd)}\n"
                f"{stderr_b.decode('utf-8', 'replace')[-800:]}"
            )
        return stdout_b.decode("utf-8", "replace"), stderr_b.decode("utf-8", "replace")

    @staticmethod
    def _locate_new_file(workdir: Path, before: set[str]) -> Path | None:
        """下载后定位新增的视频文件，优先 mp4，排除代理片与临时分片。"""
        candidates = [
            p
            for p in workdir.iterdir()
            if p.is_file()
            and p.name not in before
            and not p.name.startswith(".")
            and not p.name.endswith((".part", ".ytdl", ".temp"))
            and p.name != "proxy_480p.mp4"
        ]
        mp4 = [p for p in candidates if p.suffix.lower() == ".mp4"]
        chosen = sorted(mp4, key=lambda p: p.stat().st_size, reverse=True)
        if chosen:
            return chosen[0]
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_size)
        return None


def _parse_fraction(raw: str | None) -> float:
    """解析 ffprobe 的帧分数字符串（如 '30000/1001'），防御零分母。"""
    if not raw or raw == "0/0":
        return 0.0
    if "/" in raw:
        num, den = raw.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f else 0.0
    return _parse_float(raw)


def _parse_float(raw: object) -> float:
    try:
        return float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
