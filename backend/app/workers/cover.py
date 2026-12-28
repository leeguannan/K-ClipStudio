"""封面图选帧：**纯本地工具**（FFmpeg + numpy），不调用任何模型。

流程分两步，都不需要任何云端或本地大模型：

1. 选帧：把成片降采样成一串灰度小图，用 numpy 算每帧的**清晰度**
   （拉普拉斯响应的方差）与**亮度**，避开片头片尾与过暗/过曝的画面，
   挑出最有信息量的一帧。
2. 抽帧：用 FFmpeg 在选中的时间点抽出一张全分辨率图片。

合成（叠加大标题等）由 :mod:`app.workers.renderer` 负责，它复用成片渲染
同一套字体解析与 drawtext 转义，保证封面与成片的文字外观一致。
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# 评分用的降采样宽度：足够反映结构细节，又能让整段视频的采样很便宜。
_PROBE_WIDTH = 160
# 候选帧数量上限（成片越长采样越密，但封顶避免无谓开销）。
_MAX_SAMPLES = 16
# 只用画面上方这段高度参与清晰度评分，避开底部字幕带。
_SCORE_ROW_RATIO = 0.62
# 理想亮度（0-255）：太暗或太曝的帧都不适合当封面。
_IDEAL_LUMA = 118.0
# 亮度惩罚权重。
_LUMA_PENALTY = 0.35
# 片头/片尾降权：封面通常不要停在开头或结尾。
_EDGE_PENALTY = 0.35


class CoverError(RuntimeError):
    """封面选帧/抽帧阶段的失败。"""


@dataclass(frozen=True)
class FramePick:
    """选帧结果。"""

    timestamp: float
    score: float
    sharpness: float
    luma: float
    total_frames: int


def _run(cmd: list[str], *, timeout: float = 120.0) -> subprocess.CompletedProcess:
    """跑一条 ffmpeg/ffprobe 命令，失败时抛出 :class:`CoverError`。"""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CoverError(f"命令执行失败: {cmd[0]}（{exc}）") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip()[-600:]
        raise CoverError(f"{cmd[0]} 退出码 {proc.returncode}: {tail}")
    return proc


def probe_dimensions(ffprobe: str, video_path: Path) -> tuple[int, int]:
    """读视频画面尺寸（宽、高）。"""
    proc = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(video_path),
        ]
    )
    raw = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    if not raw:
        raise CoverError(f"读不到视频流尺寸: {video_path}")
    parts = [p for p in raw[0].replace(",", " ").split() if p]
    if len(parts) < 2:
        raise CoverError(f"视频流尺寸解析失败: {raw[0]!r}")
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise CoverError(f"视频流尺寸解析失败: {raw[0]!r}") from exc
    if width <= 0 or height <= 0:
        raise CoverError(f"视频流尺寸非法: {width}x{height}")
    return width, height


def probe_duration(ffprobe: str, video_path: Path) -> float:
    """读视频时长（秒）。"""
    proc = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(video_path),
        ]
    )
    raw = proc.stdout.decode("utf-8", "replace").strip()
    try:
        duration = float(raw)
    except ValueError as exc:
        raise CoverError(f"视频时长解析失败: {raw!r}") from exc
    if duration <= 0:
        raise CoverError(f"视频时长非法: {duration}")
    return duration


def _probe_height(width: int, height: int) -> int:
    """``scale=W:-2`` 的实际输出高度（向下取偶数）。"""
    scaled = (_PROBE_WIDTH * height) // width
    return max(2, scaled - (scaled % 2))


def pick_best_frame(
    ffmpeg: str,
    ffprobe: str,
    video_path: Path,
    duration: float,
) -> FramePick:
    """在成片里挑出最适合当封面的一帧，返回该帧的时间点。

    评分项：清晰度（拉普拉斯方差，主项）、亮度（偏离理想值要罚）、
    位置（片头片尾降权）。全部在本机用 numpy 计算，不依赖任何模型。
    """
    video_path = Path(video_path)
    if not video_path.is_file():
        raise CoverError(f"视频不存在: {video_path}")
    if duration <= 0:
        raise CoverError(f"视频时长非法: {duration}")

    width, height = probe_dimensions(ffprobe, video_path)
    probe_h = _probe_height(width, height)
    frame_bytes = _PROBE_WIDTH * probe_h

    samples = max(4, min(_MAX_SAMPLES, int(round(duration))))
    fps = samples / duration
    proc = _run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(video_path),
            "-vf",
            f"fps={fps:.6f},scale={_PROBE_WIDTH}:-2,format=gray",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-",
        ],
        timeout=300.0,
    )
    raw = proc.stdout
    total = len(raw) // frame_bytes
    if total <= 0:
        raise CoverError("成片里没有可用画面（采样帧为 0）")

    arr = np.frombuffer(raw[: total * frame_bytes], dtype=np.uint8)
    arr = arr.reshape(total, probe_h, _PROBE_WIDTH).astype(np.float32)

    # 清晰度：拉普拉斯响应的方差。dx/dy 分别取水平与垂直相邻差分，
    # 相加得到近似的拉普拉斯算子。
    top = arr[:, : max(2, int(probe_h * _SCORE_ROW_RATIO)), :]
    dx = np.abs(top[:, :, 1:] - top[:, :, :-1])
    dy = np.abs(top[:, 1:, :] - top[:, :-1, :])
    lap = dx[:, :-1, :] + dy[:, :, :-1]
    sharpness = lap.var(axis=(1, 2))
    luma = arr.mean(axis=(1, 2))

    sharp_score = sharpness / (float(sharpness.max()) + 1e-6)
    luma_penalty = np.abs(luma - _IDEAL_LUMA) / 255.0
    positions = np.arange(total, dtype=np.float32) / max(total - 1, 1)
    head_penalty = np.clip((0.08 - positions) / 0.08, 0.0, 1.0) * (_EDGE_PENALTY * 0.7)
    tail_penalty = np.clip((positions - 0.9) / 0.1, 0.0, 1.0) * _EDGE_PENALTY
    score = sharp_score - _LUMA_PENALTY * luma_penalty - head_penalty - tail_penalty

    index = int(np.argmax(score))
    timestamp = (index + 0.5) / fps
    timestamp = max(0.0, min(timestamp, max(duration - 0.05, 0.0)))
    logger.info(
        "封面选帧: t=%.2fs（清晰度 %.1f，亮度 %.1f，共 %d 帧候选）",
        timestamp,
        float(sharpness[index]),
        float(luma[index]),
        total,
    )
    return FramePick(
        timestamp=timestamp,
        score=float(score[index]),
        sharpness=float(sharpness[index]),
        luma=float(luma[index]),
        total_frames=total,
    )


def extract_frame(
    ffmpeg: str,
    video_path: Path,
    timestamp: float,
    output_path: Path,
) -> Path:
    """在 ``timestamp`` 秒处抽出一帧存成图片。"""
    video_path = Path(video_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    for offset in (timestamp, 0.0):
        proc = _run(
            [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-ss",
                f"{max(offset, 0.0):.3f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(output_path),
            ],
            timeout=120.0,
        )
        if output_path.is_file() and output_path.stat().st_size > 0:
            return output_path
        logger.warning("抽帧失败（t=%.2f）: %s", offset, proc.stderr[-300:])
    raise CoverError(f"抽帧失败：{video_path} @ {timestamp:.2f}s")
