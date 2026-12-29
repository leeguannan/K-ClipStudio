"""本地 Apple Vision Framework OCR（macOS 原生高召回硬字幕识别）。

只依赖 macOS 系统自带的 Vision Framework（通过 pyobjc-framework-Vision / Quartz 绑定），
不联网、不调用任何云端模型。流程：

1. ``FFmpeg`` 按 fps 以 ROI 裁切输出临时 JPEG（宽封顶 1280px）；
2. 相邻帧 ROI 灰度边缘平均差低于阈值且距上次真正 OCR < 2s 时跳过识别（复用上一帧结果），
   每 2s 强制保底扫描一次；
3. 用 ``VNRecognizeTextRequest``（Accurate 档、语言矫正、minimumTextHeight=0.015）识别每帧
   ROI 中的全部文字，按行聚类 + 行内从左到右合并成单条字符串；
4. 统计同一行文本在多少采样帧出现（相似度 >= 0.82 且位置几乎不变），覆盖超过
   ``KCLIP_HARDSUB_WATERMARK_RATIO``（默认 0.6）的视为静态台标 / 水印并过滤；
5. 时序合并：相邻有效帧文本相似度 >= 0.82 且间隔 <= 0.65s 合并为一条（延长 end，保留更完整
   文本），只丢弃时长 < 0.25s 且 confidence < 0.70 的噪声。

所有阻塞操作（FFmpeg 子进程、Vision OCR、numpy 计算）都放在 ``asyncio.to_thread`` 中执行。
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ..schemas import SubtitleItem

logger = logging.getLogger(__name__)

# ---- ROI 预设（按画面高度比例裁切）----
ROI_PRESETS: dict[str, tuple[float, float]] = {
    "bottom": (0.72, 0.98),
    "lower_mid": (0.55, 0.85),
    "top": (0.04, 0.28),
    "bottom_wide": (0.55, 0.98),
    "full": (0.0, 1.0),
}

# ---- 采样 / 识别参数默认值（均可用环境变量覆盖）----
DEFAULT_FPS = 2.0                    # KCLIP_HARDSUB_VISION_FPS
DEFAULT_MAX_CROP_WIDTH = 1280        # KCLIP_HARDSUB_MAX_CROP_WIDTH
DEFAULT_MIN_CONFIDENCE = 0.35        # KCLIP_HARDSUB_MIN_CONFIDENCE
DEFAULT_STATIC_DIFF = 0.8            # KCLIP_HARDSUB_STATIC_DIFF
DEFAULT_WATERMARK_RATIO = 0.6        # KCLIP_HARDSUB_WATERMARK_RATIO
DEFAULT_FORCE_OCR_INTERVAL = 2.0     # 距上次真正 OCR >= 2s 强制保底扫描一次
DEFAULT_MIN_TEXT_HEIGHT = 0.015      # VNRecognizeTextRequest.minimumTextHeight
STATIC_DIFF_MAX_WIDTH = 160          # 轻量跳帧比较用的缩略灰度宽

# 时序合并 / 水印过滤参数
MERGE_SIMILAR_RATIO = 0.82
MERGE_MAX_GAP_SECONDS = 0.65
NOISE_MIN_DURATION = 0.25
NOISE_MAX_CONFIDENCE = 0.70

VISION_INSTALL_HINT = (
    "Apple Vision OCR 需要 macOS 与 pyobjc-framework-Vision / pyobjc-framework-Quartz："
    "在 backend 目录执行 .venv/bin/pip install \"pyobjc-framework-Vision>=10.0\" "
    "\"pyobjc-framework-Quartz>=10.0\"，或改用 KCLIP_HARDSUB_ENGINE=bailian"
)


# 统一异常类型：与 hardsub_ocr.HardsubOcrError 是同一个类，调用方只需捕获一种。
from .hardsub_ocr import HardsubOcrError  # noqa: E402  (放在常量定义之后避免循环导入问题)


# ---------------------------------------------------------------------------
# 环境变量解析
# ---------------------------------------------------------------------------


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(str(raw).strip()))
    except ValueError:
        return default
    return value if value >= 1 else default


def resolve_fps(fps: float | None = None) -> float:
    if fps is not None:
        return float(fps)
    return _env_float("KCLIP_HARDSUB_VISION_FPS", DEFAULT_FPS)


def resolve_max_crop_width(max_crop_width: int | None = None) -> int:
    if max_crop_width is not None:
        return max(160, int(max_crop_width))
    return max(160, _env_int("KCLIP_HARDSUB_MAX_CROP_WIDTH", DEFAULT_MAX_CROP_WIDTH))


def resolve_min_confidence(min_confidence: float | None = None) -> float:
    if min_confidence is not None:
        return float(min_confidence)
    return _env_float("KCLIP_HARDSUB_MIN_CONFIDENCE", DEFAULT_MIN_CONFIDENCE)


def resolve_static_diff(static_diff: float | None = None) -> float:
    if static_diff is not None:
        return float(static_diff)
    return _env_float("KCLIP_HARDSUB_STATIC_DIFF", DEFAULT_STATIC_DIFF)


def resolve_watermark_ratio(watermark_ratio: float | None = None) -> float:
    if watermark_ratio is not None:
        return float(watermark_ratio)
    return _env_float("KCLIP_HARDSUB_WATERMARK_RATIO", DEFAULT_WATERMARK_RATIO)


def resolve_roi(roi: str | tuple[float, float]) -> tuple[float, float]:
    if isinstance(roi, str):
        if roi not in ROI_PRESETS:
            raise HardsubOcrError(
                f"未知的字幕区域 ROI 预设: {roi!r}，可选 {', '.join(ROI_PRESETS)}"
            )
        return ROI_PRESETS[roi]
    y0, y1 = float(roi[0]), float(roi[1])
    if not (0.0 <= y0 < y1 <= 1.0):
        raise HardsubOcrError(f"非法的 ROI 比例: {roi!r}（需满足 0 <= y0 < y1 <= 1）")
    return (y0, y1)


# ---------------------------------------------------------------------------
# 语言映射
# ---------------------------------------------------------------------------


def resolve_vision_languages(source_language: str | None) -> list[str]:
    """把任务原片语种映射为 Apple Vision 识别语言列表（顺序即优先级）。"""
    key = (source_language or "").strip().lower()
    if key == "ko":
        return ["ko-KR", "en-US"]
    if key == "ja":
        return ["ja-JP", "en-US"]
    if key == "en":
        return ["en-US"]
    if key == "zh":
        return ["zh-Hans", "zh-Hant", "en-US"]
    return ["ko-KR", "ja-JP", "zh-Hans", "zh-Hant", "en-US"]


# ---------------------------------------------------------------------------
# 单帧识别（Vision Framework）
# ---------------------------------------------------------------------------


def _vision_modules() -> tuple[Any, Any, Any, Any]:
    """延迟导入 Vision / Quartz / Foundation；不可用时抛 HardsubOcrError。"""
    try:
        import Vision  # type: ignore[import-not-found]
        import Quartz  # type: ignore[import-not-found]
        from Foundation import NSURL  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001 - ImportError / OSError 统一包装
        raise HardsubOcrError(f"Apple Vision OCR 不可用：{exc}；{VISION_INSTALL_HINT}") from exc
    return Vision, Quartz, NSURL, None


def _bbox_of(obs: Any) -> tuple[float, float, float, float]:
    """取 VNRecognizedTextObservation 的 boundingBox → (x, y, w, h)（原点左下角，归一化 0~1）。"""
    try:
        rect = obs.boundingBox()
        x = float(rect.origin.x)
        y = float(rect.origin.y)
        w = float(rect.size.width)
        h = float(rect.size.height)
        return x, y, w, h
    except Exception:  # noqa: BLE001 - 某些 pyobjc 版本返回元组 (origin, size)
        try:
            origin, size = obs.boundingBox()
            return float(origin[0]), float(origin[1]), float(size[0]), float(size[1])
        except Exception:  # noqa: BLE001
            return 0.0, 0.0, 0.0, 0.0


def _cluster_lines(detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把同帧的文本块按行聚类并合并为单条文字。

    Vision boundingBox 原点在左下角：y 越大越靠上。排序：行间从上到下（y_mid 降序），
    行内从左到右（x 升序）。
    """
    if not detections:
        return []
    items = sorted(detections, key=lambda d: -(d["y"] + d["h"] / 2.0))
    rows: list[list[dict[str, Any]]] = []
    for det in items:
        y_mid = det["y"] + det["h"] / 2.0
        placed = False
        for row in rows:
            ref = row[0]
            ref_y_mid = ref["y"] + ref["h"] / 2.0
            tol = max(det["h"], ref["h"]) * 0.6
            if abs(y_mid - ref_y_mid) < tol:
                row.append(det)
                placed = True
                break
        if not placed:
            rows.append([det])
    merged: list[dict[str, Any]] = []
    for row in rows:
        row.sort(key=lambda d: d["x"])
        text = " ".join(str(d["text"]).strip() for d in row if str(d["text"]).strip())
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        weights = [max(1e-6, float(d["confidence"])) for d in row]
        avg_conf = sum(w * float(d["confidence"]) for w, d in zip(weights, row)) / sum(weights)
        max_conf = max(float(d["confidence"]) for d in row)
        x0 = min(float(d["x"]) for d in row)
        y0 = min(float(d["y"]) for d in row)
        x1 = max(float(d["x"]) + float(d["w"]) for d in row)
        y1 = max(float(d["y"]) + float(d["h"]) for d in row)
        merged.append(
            {
                "text": text,
                "confidence": round(avg_conf, 4),
                "max_confidence": round(max_conf, 4),
                "x": round(x0, 4),
                "y": round(y0, 4),
                "w": round(max(0.0, x1 - x0), 4),
                "h": round(max(0.0, y1 - y0), 4),
            }
        )
    merged.sort(key=lambda d: -(d["y"] + d["h"] / 2.0))
    return merged


def recognize_image_vision(
    image_path: Path | str,
    languages: list[str],
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    *,
    minimum_text_height: float = DEFAULT_MIN_TEXT_HEIGHT,
) -> list[dict[str, Any]]:
    """识别单张图片中的多行文字，按行聚类合并为单条记录列表。

    每条记录：``{text, confidence, max_confidence, x, y, w, h}``（bbox 为归一化比例，
    原点左下角）。空文本或 confidence 低于阈值的候选被丢弃。
    """
    path = Path(image_path)
    if not path.is_file():
        raise HardsubOcrError(f"待识别图片不存在: {path}")
    Vision, Quartz, NSURL, _ = _vision_modules()
    try:
        import objc  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - 没装 pyobjc 顶层包时退回无 autorelease pool
        objc = None  # type: ignore[assignment]
    try:
        if objc is not None:
            with objc.autorelease_pool():
                detections = _detect_with_vision(
                    Vision,
                    Quartz,
                    NSURL,
                    path,
                    languages,
                    min_confidence,
                    minimum_text_height,
                )
        else:
            detections = _detect_with_vision(
                Vision,
                Quartz,
                NSURL,
                path,
                languages,
                min_confidence,
                minimum_text_height,
            )
    except HardsubOcrError:
        raise
    except Exception as exc:  # noqa: BLE001 - pyobjc 异常统一包装
        raise HardsubOcrError(f"Apple Vision 识别异常: {exc}") from exc

    return _cluster_lines(detections)


def _detect_with_vision(
    Vision: Any,
    Quartz: Any,
    NSURL: Any,
    path: Path,
    languages: list[str],
    min_confidence: float,
    minimum_text_height: float,
) -> list[dict[str, Any]]:
    """单帧 CGImage 解码 + VNRecognizeTextRequest + 候选提取，全部在调用方 autorelease pool 内完成。

    返回纯 Python detections 列表（不返回任何 ObjC 对象，池释放后不再访问）。
    """
    url = NSURL.fileURLWithPath_(str(path))
    source = Quartz.CGImageSourceCreateWithURL(url, None)
    if source is None:
        raise HardsubOcrError(f"无法读取图片: {path}")
    cg_image = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    if cg_image is None:
        raise HardsubOcrError(f"无法解码图片: {path}")
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setUsesLanguageCorrection_(True)
    if languages:
        request.setRecognitionLanguages_(list(languages))
    request.setMinimumTextHeight_(float(minimum_text_height))
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
    ok, err = handler.performRequests_error_([request], None)
    if not ok:
        raise HardsubOcrError(f"Apple Vision 识别失败: {err}")
    observations = request.results() or []
    detections: list[dict[str, Any]] = []
    for obs in observations:
        try:
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            top = candidates[0]
            text = str(top.string() or "").strip()
            confidence = float(top.confidence())
        except Exception:  # noqa: BLE001 - 单条候选异常跳过
            continue
        if not text or confidence < float(min_confidence):
            continue
        x, y, w, h = _bbox_of(obs)
        detections.append(
            {"text": text, "confidence": confidence, "x": x, "y": y, "w": w, "h": h}
        )
    return detections


# ---------------------------------------------------------------------------
# FFmpeg 采样裁图 + 轻量跳帧
# ---------------------------------------------------------------------------


def _probe_video_size(ffprobe: str, video_path: Path, timeout: float) -> tuple[int, int]:
    proc = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", str(video_path),
        ],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise HardsubOcrError(f"ffprobe 读取视频尺寸失败: {(proc.stderr or proc.stdout).strip()[-300:]}")
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
        width = int(streams[0]["width"])
        height = int(streams[0]["height"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HardsubOcrError(f"无法解析视频尺寸: {exc}") from exc
    if width <= 0 or height <= 0:
        raise HardsubOcrError("视频尺寸非法")
    return width, height


def _sample_crops_sync(
    ffmpeg: str,
    ffprobe: str,
    video_path: Path,
    duration: float | None,
    roi: tuple[float, float],
    fps: float,
    max_width: int,
    out_dir: Path,
    timeout: float,
) -> list[tuple[float, Path]]:
    """FFmpeg 按 fps 裁切 ROI 区域，输出 JPEG（-q:v 2，宽封顶 max_width）到 out_dir。

    返回 [(采样时刻, 图片路径)]（按帧序）。
    """
    if not video_path.is_file():
        raise HardsubOcrError(f"视频文件不存在: {video_path}")
    if fps <= 0:
        raise HardsubOcrError("fps 必须大于 0")
    probe_timeout = max(1.0, min(timeout, 30.0))
    src_w, src_h = _probe_video_size(ffprobe, video_path, probe_timeout)
    y0, y1 = roi
    crop_w = max(2, src_w // 2 * 2)
    crop_y = min(max(0, int(src_h * y0) // 2 * 2), max(0, src_h - 2))
    crop_h = max(2, int(src_h * (y1 - y0)) // 2 * 2)
    if crop_y + crop_h > src_h:
        crop_h = max(2, (src_h - crop_y) // 2 * 2)
    out_w = max(2, min(int(max_width), crop_w) // 2 * 2)
    out_h = max(2, int(round(crop_h * out_w / crop_w / 2)) * 2)
    vf = (
        f"fps={fps},crop={crop_w}:{crop_h}:0:{crop_y},"
        f"scale={out_w}:{out_h},format=yuvj420p"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(out_dir / "crop_%06d.jpg")
    proc = subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-i", str(video_path),
            "-vf", vf, "-q:v", "2", "-start_number", "0", pattern,
        ],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise HardsubOcrError(f"ffmpeg 采样裁图失败: {stderr}")
    files = sorted(out_dir.glob("crop_*.jpg"))
    total = len(files)
    cap = float(duration) if duration and duration > 0 else None
    samples: list[tuple[float, Path]] = []
    for idx, path in enumerate(files):
        t = float(idx) / fps
        if cap is not None and t > cap:
            # 超出片长的尾部帧（fps 取整导致）丢弃。
            path.unlink(missing_ok=True)
            continue
        samples.append((round(t, 3), path))
    return samples


def _edge_from_image_sync(Quartz: Any, NSURL: Any, path: Path, width: int) -> np.ndarray | None:
    """单张裁图 → 缩略灰度图 → 二维边缘强度图；解码失败返回 None。

    调用方负责 autorelease pool（在池内完成 CGImage / CGBitmapContext 创建与读取，
    返回的是纯 numpy 数组，池释放后不再访问任何 ObjC 对象）。
    """
    url = NSURL.fileURLWithPath_(str(path))
    source = Quartz.CGImageSourceCreateWithURL(url, None)
    cg = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None) if source is not None else None
    if cg is None:
        return None
    src_w = max(1, Quartz.CGImageGetWidth(cg))
    src_h = max(1, Quartz.CGImageGetHeight(cg))
    ow = max(2, min(width, src_w))
    oh = max(2, int(round(src_h * ow / src_w)))
    space = Quartz.CGColorSpaceCreateDeviceGray()
    ctx = Quartz.CGBitmapContextCreate(None, ow, oh, 8, ow, space, 0)
    if ctx is None:
        return None
    Quartz.CGContextSetInterpolationQuality(ctx, 1)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, ow, oh), cg)
    data = Quartz.CGBitmapContextGetData(ctx)
    if data is None:
        return None
    count = ow * oh
    raw = None
    # CGBitmapContextGetData 在 pyobjc 下返回 objc.varlist（不是 bytes-like），
    # 需要用 as_buffer(n) / 取内存视图读取；再兼容 memoryview / bytes 与 numpy buffer。
    try:
        as_buffer = getattr(data, "as_buffer", None)
        if callable(as_buffer):
            raw = np.frombuffer(as_buffer(count), dtype=np.uint8)
        elif isinstance(data, (memoryview, bytes, bytearray)):
            raw = np.frombuffer(data, dtype=np.uint8, count=count)
        else:
            raw = np.frombuffer(data, dtype=np.uint8, count=count)
    except Exception as exc:  # noqa: BLE001
        logger.debug("边缘图读取位图缓冲区失败: %s", exc)
        try:
            raw = np.frombuffer(bytes(data), dtype=np.uint8, count=count)
        except Exception as exc2:  # noqa: BLE001
            logger.debug("边缘图读取位图缓冲区 bytes 兜底失败: %s", exc2)
            raw = None
    if raw is None or raw.size < count:
        return None
    img = raw[:count].reshape(oh, ow).astype(np.float32)
    # 缩略二维边缘强度图（gx + gy），逐像素比较而非压成单一标量，
    # 这样同背景换句也能被识别为变化帧。
    gx = np.abs(np.diff(img, axis=1, prepend=img[:, :1]))
    gy = np.abs(np.diff(img, axis=0, prepend=img[:1, :]))
    return (gx + gy).astype(np.float32)


def _edge_mean_sync(paths: list[Path], width: int = STATIC_DIFF_MAX_WIDTH) -> list[np.ndarray | None]:
    """把每张裁图缩成小灰度图并求边缘强度均值（轻量跳帧比较用；解码失败返回 None）。"""
    try:
        import Quartz  # type: ignore[import-not-found]
        from Foundation import NSURL  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return [None] * len(paths)
    try:
        import objc  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        objc = None
    out: list[np.ndarray | None] = []
    for path in paths:
        try:
            if objc is not None:
                with objc.autorelease_pool():
                    edge = _edge_from_image_sync(Quartz, NSURL, path, width)
            else:
                edge = _edge_from_image_sync(Quartz, NSURL, path, width)
            out.append(edge)
        except Exception as exc:  # noqa: BLE001 - 单张解码失败按需识别
            logger.debug("边缘图计算失败 %s: %s", path, exc)
            out.append(None)
    return out


def _edge_diff(cur: np.ndarray, prev: np.ndarray) -> float:
    """两张缩略二维边缘强度图的逐像素平均绝对差（形状不同 → 视为变化）。"""
    if getattr(cur, "shape", None) != getattr(prev, "shape", None):
        return float("inf")
    return float(np.abs(cur - prev).mean())


# ---------------------------------------------------------------------------
# 文本归一化 / 水印过滤 / 时序合并
# ---------------------------------------------------------------------------


def _normalize_text(text: str) -> str:
    """归一化文本用于相似度比较：NFKC、小写、剔除空白与标点符号。"""
    s = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(
        ch for ch in s
        if not ch.isspace() and not unicodedata.category(ch).startswith(("P", "S"))
    )


def _similar(a: str, b: str) -> float:
    na, nb = _normalize_text(a), _normalize_text(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def _same_position(a: dict[str, Any], b: dict[str, Any], tol: float = 0.02) -> bool:
    return all(abs(float(a.get(k, 0.0)) - float(b.get(k, 0.0))) <= tol for k in ("x", "y", "w", "h"))


def _is_watermark_line(line: dict[str, Any], boxes: list[dict[str, Any]]) -> bool:
    norm = _normalize_text(str(line.get("text", "")))
    if len(norm) <= 1:
        return False
    lx = float(line.get("x", 0.0))
    ly = float(line.get("y", 0.0))
    lw = float(line.get("w", 0.0))
    lh = float(line.get("h", 0.0))
    tol = 0.02
    for box in boxes:
        bx = float(box.get("x", 0.0))
        by = float(box.get("y", 0.0))
        bw = float(box.get("w", 0.0))
        bh = float(box.get("h", 0.0))
        if abs(bx - lx) > tol:
            continue
        if abs(by - ly) > tol:
            continue
        if abs(bw - lw) > tol:
            continue
        if abs(bh - lh) > tol:
            continue
        btext = _normalize_text(str(box.get("text", "")))
        if difflib.SequenceMatcher(None, btext, norm).ratio() >= MERGE_SIMILAR_RATIO:
            return True
    return False


def _filter_watermarks(
    frame_lines: list[list[dict[str, Any]]],
    total_frames: int,
    ratio: float,
) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """按行统计跨帧复现率：同一行文本（归一化相似度 >= 0.82）且位置几乎不变、
    覆盖超过 ``ratio`` 比例的采样帧时视为静态台标 / 水印并过滤。

    返回 (过滤后的逐帧行列表, 被过滤的水印记录列表)。
    """
    if total_frames <= 0:
        return frame_lines, []
    tracks: list[dict[str, Any]] = []
    for f_idx, lines in enumerate(frame_lines):
        for line in lines:
            norm = _normalize_text(line["text"])
            if len(norm) <= 1:
                # 极短单字符不参与水印追踪（避免把 HUD 数字/单字台词误删）。
                continue
            matched = False
            for tr in tracks:
                if (
                    difflib.SequenceMatcher(None, tr["norm"], norm).ratio() >= MERGE_SIMILAR_RATIO
                    and _same_position(tr["bbox"], line)
                ):
                    tr["frames"].add(f_idx)
                    if len(norm) > len(tr["norm"]):
                        tr["norm"] = norm
                        tr["text"] = line["text"]
                    matched = True
                    break
            if not matched:
                tracks.append(
                    {"norm": norm, "text": line["text"], "bbox": dict(line), "frames": {f_idx}}
                )
    # 只保留覆盖超过阈值的静态框作为水印框；删除时按「文本相似 + 位置一致」双重校验，
    # 避免把同帧里居中出现的相同短词（正常字幕）一并删掉。
    watermark_boxes: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    for tr in tracks:
        cover = len(tr["frames"]) / float(total_frames)
        if cover > ratio:
            filtered.append(
                {
                    "text": tr["text"],
                    "coverage": round(cover, 4),
                    "frames": len(tr["frames"]),
                    "bbox": {k: tr["bbox"].get(k, 0.0) for k in ("x", "y", "w", "h")},
                }
            )
            # 只保留几何位置（x/y/w/h）作为水印框；文本相似度用该框对应的水印文本单独比对，
            # 且位置判定严格按四元组距离 + 容差，避免同帧同文本不同位置互相误删。
            watermark_boxes.append(
                {
                    "text": tr["text"],
                    "x": float(tr["bbox"].get("x", 0.0)),
                    "y": float(tr["bbox"].get("y", 0.0)),
                    "w": float(tr["bbox"].get("w", 0.0)),
                    "h": float(tr["bbox"].get("h", 0.0)),
                }
            )
    out: list[list[dict[str, Any]]] = []
    for lines in frame_lines:
        out.append([line for line in lines if not _is_watermark_line(line, watermark_boxes)])
    return out, filtered


def _merge_frame_lines(lines: list[dict[str, Any]]) -> tuple[str, float]:
    """同一帧内多条已按先行后列排好的行 → 单条文本 + 平均置信度。"""
    texts = [str(d["text"]).strip() for d in lines if str(d["text"]).strip()]
    text = re.sub(r"\s+", " ", " ".join(texts)).strip()
    if not lines:
        return text, 0.0
    confs = [float(d["confidence"]) for d in lines]
    return text, sum(confs) / len(confs)


def temporal_merge(
    samples: list[dict[str, Any]],
    *,
    similar_ratio: float = MERGE_SIMILAR_RATIO,
    max_gap: float = MERGE_MAX_GAP_SECONDS,
    noise_min_duration: float = NOISE_MIN_DURATION,
    noise_max_confidence: float = NOISE_MAX_CONFIDENCE,
) -> list[SubtitleItem]:
    """把逐帧识别结果按时间合并为字幕条目。

    每个 sample：``{t_start, t_end, text, confidence}``（已过滤空串 / 水印）。
    相邻条目相似度 >= 0.82 且间隔 <= 0.65s 合并，延长 end，保留更长或更高置信度的
    完整文本；只丢弃 ``duration < 0.25s 且 confidence < 0.70`` 的极短低置信度噪声。
    """
    valid = [
        s for s in samples
        if _normalize_text(str(s.get("text", ""))) and float(s["t_end"]) > float(s["t_start"])
    ]
    valid.sort(key=lambda s: (float(s["t_start"]), float(s["t_end"])))
    merged: list[dict[str, Any]] = []
    for s in valid:
        t0, t1 = float(s["t_start"]), float(s["t_end"])
        text = str(s["text"]).strip()
        conf = float(s.get("confidence", 0.0))
        if merged:
            prev = merged[-1]
            gap = t0 - float(prev["end"])
            ratio = _similar(prev["text"], text)
            if gap <= max_gap and ratio >= similar_ratio:
                prev["end"] = max(float(prev["end"]), t1)
                if len(text) > len(prev["text"]) or (
                    len(text) == len(prev["text"]) and conf > float(prev["confidence"])
                ):
                    prev["text"] = text
                prev["confidence"] = max(float(prev["confidence"]), conf)
                continue
        merged.append({"start": t0, "end": t1, "text": text, "confidence": conf})
    items: list[SubtitleItem] = []
    for m in merged:
        start, end = max(0.0, float(m["start"])), max(0.0, float(m["end"]))
        duration = end - start
        if duration < noise_min_duration and float(m["confidence"]) < noise_max_confidence:
            continue
        items.append(
            SubtitleItem(
                id=len(items),
                start=round(start, 3),
                end=round(max(end, start + 1e-3), 3),
                ko=str(m["text"]),
                zh="",
            )
        )
    return items


# ---------------------------------------------------------------------------
# 端到端
# ---------------------------------------------------------------------------


def _run_vision_sync(
    ffmpeg: str,
    ffprobe: str,
    video_path: Path,
    duration: float | None,
    roi: tuple[float, float],
    languages: list[str],
    fps: float,
    max_width: int,
    min_confidence: float,
    static_diff: float,
    watermark_ratio: float,
    tmp_dir: Path,
    on_progress: Callable[[float, str], None] | None,
    timeout: float,
    force_interval: float = DEFAULT_FORCE_OCR_INTERVAL,
    progress_step: int = 10,
) -> tuple[list[SubtitleItem], dict[str, Any]]:
    """同步执行：采样 → 跳帧 → Vision 识别 → 水印过滤 → 时序合并。"""
    report: dict[str, Any] = {
        "engine": "vision",
        "roi": list(roi),
        "fps": fps,
        "languages": languages,
        "min_confidence": min_confidence,
        "static_diff": static_diff,
        "watermark_ratio": watermark_ratio,
        "max_crop_width": max_width,
    }
    samples = _sample_crops_sync(
        ffmpeg, ffprobe, video_path, duration, roi, fps, max_width, tmp_dir, timeout,
    )
    report["sampled_frames"] = len(samples)
    if not samples:
        raise HardsubOcrError(
            "未采集到任何硬字幕采样帧：请确认视频可解码，或切换字幕区域 ROI 预设"
        )
    paths = [p for _, p in samples]
    # 轻量跳帧：预先计算每帧 ROI 的缩略二维边缘强度图（numpy / Quartz 解码）。
    edge = _edge_mean_sync(paths)
    ocr_frames = 0
    skipped = 0
    last_ocr_idx = -10**9
    last_ocr_t = -10**9
    last_result: list[dict[str, Any]] = []
    reused_flags: list[bool] = []
    frame_lines: list[list[dict[str, Any]]] = []
    frame_conf: list[float] = []
    for idx, (t, path) in enumerate(samples):
        cur_edge = edge[idx]
        reuse = False
        if cur_edge is not None and last_ocr_idx >= 0 and idx - last_ocr_idx > 0:
            prev_edge = edge[last_ocr_idx]
            # 逐像素比较两张缩略边缘图：同背景换句时文字位置不同 → 边缘图差异大 → 不跳帧。
            static_frame = (
                prev_edge is not None
                and getattr(cur_edge, "shape", None) == getattr(prev_edge, "shape", None)
                and _edge_diff(cur_edge, prev_edge) < static_diff
            )
            if (t - last_ocr_t) < force_interval:
                reuse = static_frame
        if reuse:
            skipped += 1
            reused_flags.append(True)
            frame_lines.append([dict(d) for d in last_result])
            frame_conf.append(frame_conf[-1] if frame_conf else 0.0)
        else:
            reused_flags.append(False)
            try:
                lines = recognize_image_vision(path, languages, min_confidence)
            except HardsubOcrError:
                raise
            ocr_frames += 1
            last_ocr_idx = idx
            last_ocr_t = t
            last_result = lines
            frame_lines.append(lines)
            frame_conf.append(max((float(d["confidence"]) for d in lines), default=0.0))
        if on_progress and ((idx + 1) % max(1, progress_step) == 0):
            on_progress(min(99.0, 100.0 * (idx + 1) / len(samples)))
    # 收尾兜底：头部被复用的帧可能仍挂着上一镜头，尾部被复用则补测一次，避免整段沿用上一句。
    # （现在每 force_interval 秒都有一次强制 OCR 保底扫描，静态画面也会被重新识别。）
    extra_indices: list[int] = []
    if reused_flags:
        if reused_flags[0]:
            extra_indices.append(0)
        tail_idx = len(samples) - 1
        if reused_flags[-1] and tail_idx not in extra_indices:
            extra_indices.append(tail_idx)
    for extra_idx in extra_indices:
        lines = recognize_image_vision(samples[extra_idx][1], languages, min_confidence)
        ocr_frames += 1
        skipped = max(0, skipped - 1)
        frame_lines[extra_idx] = lines
        frame_conf[extra_idx] = max((float(d["confidence"]) for d in lines), default=0.0)
    report["ocr_frames"] = ocr_frames
    report["skipped_frames"] = skipped

    filtered_lines, watermark_list = _filter_watermarks(frame_lines, len(samples), watermark_ratio)
    report["watermarks_filtered"] = watermark_list
    total_wm_lines = sum(1 for _ in watermark_list)
    report["watermark_count"] = total_wm_lines

    half = 0.5 / fps
    raw_samples: list[dict[str, Any]] = []
    for idx, (t, _path) in enumerate(samples):
        lines = filtered_lines[idx]
        if not lines:
            continue
        text, conf = _merge_frame_lines(lines)
        if not _normalize_text(text):
            continue
        t_start = max(0.0, t - half)
        t_end = min(float(duration), t + half) if duration and duration > 0 else t + half
        if t_end <= t_start:
            t_end = t_start + 1.0 / max(fps, 1e-6)
        raw_samples.append({"t_start": t_start, "t_end": t_end, "text": text, "confidence": conf})
    report["raw_lines"] = len(raw_samples)
    items = temporal_merge(raw_samples)
    report["items"] = [
        {
            "start": it.start,
            "end": it.end,
            "confidence": round(
                max((s["confidence"] for s in raw_samples if s["text"] == it.ko), default=0.0), 4
            ),
            "text": it.ko,
        }
        for it in items
    ]
    report["item_count"] = len(items)
    return items, report


async def extract_hardsub_vision(
    ffmpeg: str,
    ffprobe: str,
    video_path: str | Path,
    duration: float | None,
    roi: str | tuple[float, float] = "bottom",
    *,
    source_language: str | None = None,
    fps: float | None = None,
    max_crop_width: int | None = None,
    min_confidence: float | None = None,
    static_diff: float | None = None,
    watermark_ratio: float | None = None,
    on_progress: Callable[[float, str], None] | None = None,
    timeout: float = 600.0,
    progress_step: int = 10,
) -> list[SubtitleItem]:
    """Apple Vision 本地 OCR 端到端入口：返回 ``SubtitleItem(ko=原文, zh="")`` 列表。"""
    resolved_roi = resolve_roi(roi)
    languages = resolve_vision_languages(source_language)
    # 先确认 Vision 可用（缺失时立刻给出明确安装指令，不创建临时目录）。
    _vision_modules()
    resolved_fps = resolve_fps(fps)
    resolved_max_width = resolve_max_crop_width(max_crop_width)
    resolved_min_conf = resolve_min_confidence(min_confidence)
    resolved_static_diff = resolve_static_diff(static_diff)
    resolved_wm_ratio = resolve_watermark_ratio(watermark_ratio)
    debug = os.environ.get("KCLIP_HARDSUB_DEBUG", "").strip() == "1"
    tmp_dir = Path(tempfile.mkdtemp(prefix="kclip-hardsub-vision-"))
    def _progress(p: float, msg: str) -> None:
        if on_progress:
            try:
                on_progress(p, msg)
            except Exception:  # noqa: BLE001
                pass
    _progress(0.0, f"Apple Vision 本地 OCR 开始：ROI={roi}, fps={resolved_fps}, 语言={languages}")
    try:
        def _thread_progress(p: float) -> None:
            _progress(p, f"Apple Vision 识别中（{int(p)}%）")

        items, report = await asyncio.to_thread(
            _run_vision_sync,
            ffmpeg, ffprobe, Path(video_path), duration, resolved_roi, languages,
            resolved_fps, resolved_max_width, resolved_min_conf, resolved_static_diff,
            resolved_wm_ratio, tmp_dir, _thread_progress, float(timeout),
            DEFAULT_FORCE_OCR_INTERVAL, int(progress_step),
        )
        if debug:
            report_path = tmp_dir / "debug_report.json"
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("硬字幕 Vision debug 报告已保留: %s", report_path)
        summary = (
            f"Apple Vision OCR 完成：采样帧 {report['sampled_frames']}，"
            f"实际 OCR 帧 {report['ocr_frames']}，水印过滤 {report['watermark_count']} 条，"
            f"最终字幕 {report['item_count']} 条"
        )
        if not items:
            msg = (
                "未识别到任何硬字幕文本：可切换字幕区域 ROI 预设（bottom / lower_mid / top / "
                "bottom_wide / full），或改用语音转写（subtitle_source='asr'）"
            )
            if on_progress:
                try:
                    on_progress(100.0, summary)
                except Exception:  # noqa: BLE001
                    pass
            raise HardsubOcrError(msg)
        _progress(100.0, summary)
        return items
    finally:
        if not debug:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        else:
            logger.info("KCLIP_HARDSUB_DEBUG=1，保留临时目录: %s", tmp_dir)
