"""画面硬字幕 OCR 提取（subtitle_source="ocr"）。

只复用现有依赖：ffmpeg / ffprobe（子进程）+ numpy（帧差）+ httpx（百炼视觉模型），
不引入 PaddleOCR / EasyOCR / PIL 等新依赖。三步流水线：

1. ``detect_subtitle_segments``：ffmpeg 只解 ROI 区域为 320px 宽的灰度 rawvideo，
   numpy 计算相邻帧平均绝对差，按帧差阈值切分稳定区间得到候选时间段；
2. ``extract_roi_crops`` + ``recognize_crops_with_bailian``：每个候选区间取中点
   裁一张 ROI 条图（宽封顶 960px），分批（每批最多 6 张）交给百炼视觉模型抄写原文；
3. ``postprocess_segments``：丢弃空文本、合并相邻高度相似的重复文本，产出
   ``SubtitleItem(ko=原文, zh="")``，供后续 TRANSLATING 阶段复用现有翻译流程。

所有阻塞子进程与 numpy 计算统一放在 ``asyncio.to_thread`` 中，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

import numpy as np

from ..schemas import SubtitleItem

# ROI 预设（按画面高度比例裁切，y0, y1）：底部 / 偏中下 / 顶部 / 底部加宽 / 全画面。
ROI_PRESETS: dict[str, tuple[float, float]] = {
    "bottom": (0.72, 0.98),
    "lower_mid": (0.55, 0.85),
    "top": (0.04, 0.28),
    "bottom_wide": (0.55, 0.98),
    "full": (0.0, 1.0),
}

# 与 translator.py 对齐的百炼 OpenAI 兼容接口默认地址。
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"

# 候选区间最短时长（秒）：短于此的视为闪帧/转场碎片，丢弃。
DEFAULT_MIN_SEGMENT_SECONDS = 0.3
# 相邻帧平均绝对差阈值（0~255 灰度尺度）：超过视为字幕换句/画面切换。
DEFAULT_DIFF_THRESHOLD = 8.0
# 候选区间上限：超过后按时间等距抽稀，避免动态视频上触发数百次裁图与视觉调用。
DEFAULT_MAX_SEGMENTS = 80
# 每批最多发给视觉模型的裁图数。
MAX_BATCH_SIZE = 6
# 单条裁图宽度封顶。
MAX_CROP_WIDTH = 1280
# 相邻重复文本合并阈值。
SIMILAR_RATIO = 0.85
SIMILAR_GAP_SECONDS = 0.8
# 视觉模型 HTTP 429 / 5xx / 临时网络异常的重试退避（秒）。
RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0)


def _env_float(name: str, default: float) -> float:
    """读取数值型环境变量，非法值回退默认值。"""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    """读取整型环境变量，非法值回退默认值（至少为 1）。"""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(str(raw).strip()))
    except ValueError:
        return default
    return value if value >= 1 else default


def resolve_diff_threshold(diff_threshold: float | None) -> float:
    """解析帧差阈值：显式传参优先（且不是默认哨兵）→ 环境变量 → 默认值。"""
    if diff_threshold is not None:
        return float(diff_threshold)
    return _env_float("KCLIP_HARDSUB_DIFF_THRESHOLD", DEFAULT_DIFF_THRESHOLD)


def resolve_max_segments(max_segments: int | None) -> int:
    """解析候选区间上限：显式传参优先 → 环境变量 KCLIP_HARDSUB_MAX_SEGMENTS → 默认 80。"""
    if max_segments is not None:
        return max(1, int(max_segments))
    return _env_int("KCLIP_HARDSUB_MAX_SEGMENTS", DEFAULT_MAX_SEGMENTS)


def _change_score(frames: np.ndarray, out_w: int, out_h: int) -> tuple[np.ndarray, np.ndarray]:
    """计算相邻帧的变化评分（不依赖原始灰度均值/背景亮度）。

    返回 (diff_raw, edge_change)：

    - diff_raw：相邻帧原始灰度平均绝对差（保留为兜底通道）；
    - edge_change：先对每帧做边缘强度图（水平+垂直梯度 |dx|+|dy|，把画面里的
      文字/轮廓从平滑背景中剥离出来），再对相邻帧的边缘强度图求平均绝对差。
      字幕出现/换句时字符轮廓突变 → 尖峰；背景整体变亮/变暗、缓慢漂移、均匀
      运动时边缘图几乎不变 → 接近 0，不会每帧都超阈值。
    """
    n = frames.shape[0]
    if n <= 1:
        return np.zeros(0, dtype=np.float32), np.zeros(0, dtype=np.float32)
    diff_raw = np.abs(np.diff(frames, axis=0)).mean(axis=1)
    shaped = frames.reshape(n, out_h, out_w)
    # 水平 + 垂直梯度（边缘强度图），用相邻像素差近似 Sobel，开销极小。
    gx = np.abs(np.diff(shaped, axis=2, prepend=shaped[:, :, :1]))
    gy = np.abs(np.diff(shaped, axis=1, prepend=shaped[:, :1, :]))
    edges = (gx + gy).reshape(n, -1)
    edge_change = np.abs(np.diff(edges, axis=0)).mean(axis=1)
    return diff_raw.astype(np.float32), edge_change.astype(np.float32)


def _thin_segments(
    segments: list[tuple[float, float]], max_segments: int
) -> tuple[list[tuple[float, float]], bool]:
    """候选区间超过上限时按时间等距抽稀（保留首尾），返回 (结果, 是否抽稀)。"""
    if max_segments <= 0 or len(segments) <= max_segments:
        return segments, False
    if max_segments == 1:
        return [segments[0]], True
    last = len(segments) - 1
    picked = [round(i * last / (max_segments - 1)) for i in range(max_segments)]
    return [segments[i] for i in picked], True


class HardsubOcrError(Exception):
    """硬字幕提取失败（无候选区间 / 视觉模型调用失败 / 未识别到任何文本）。"""


def resolve_roi(roi: str | tuple[float, float]) -> tuple[float, float]:
    """把 ROI 预设名（或显式比例二元组）解析为 (y0, y1)。"""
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
# 第一步：帧差检测候选字幕区间
# ---------------------------------------------------------------------------


def _probe_video_size(ffprobe: str, video_path: Path, timeout: float) -> tuple[int, int]:
    proc = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json",
            str(video_path),
        ],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise HardsubOcrError(
            f"ffprobe 读取视频尺寸失败: {(proc.stderr or proc.stdout).strip()[-300:]}"
        )
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
        width = int(streams[0]["width"])
        height = int(streams[0]["height"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HardsubOcrError(f"无法解析视频尺寸: {exc}") from exc
    if width <= 0 or height <= 0:
        raise HardsubOcrError("视频尺寸非法")
    return width, height


def _crop_geometry(width: int, height: int, roi: tuple[float, float], out_width: int) -> tuple[int, int, int, int, int]:
    """计算偶数对齐的裁切区域与输出高度：返回 (crop_w, crop_h, crop_y, out_w, out_h)。"""
    y0, y1 = roi
    crop_w = max(2, width // 2 * 2)
    crop_y = min(max(0, int(height * y0) // 2 * 2), max(0, height - 2))
    crop_h = max(2, int(height * (y1 - y0)) // 2 * 2)
    if crop_y + crop_h > height:
        crop_h = max(2, (height - crop_y) // 2 * 2)
    out_w = max(2, min(out_width, crop_w) // 2 * 2)
    out_h = max(2, int(round(crop_h * out_w / crop_w / 2)) * 2)
    return crop_w, crop_h, crop_y, out_w, out_h


def _detect_sync(
    ffmpeg: str,
    ffprobe: str,
    video_path: Path,
    duration: float | None,
    roi: tuple[float, float],
    fps: float,
    width: int,
    diff_threshold: float,
    min_segment_seconds: float,
    timeout: float,
) -> tuple[list[tuple[float, float]], bool]:
    if not video_path.is_file():
        raise HardsubOcrError(f"视频文件不存在: {video_path}")
    if fps <= 0:
        raise HardsubOcrError("fps 必须大于 0")
    src_w, src_h = _probe_video_size(ffprobe, video_path, min(timeout, 30.0))
    crop_w, crop_h, crop_y, out_w, out_h = _crop_geometry(src_w, src_h, roi, width)
    vf = (
        f"fps={fps},crop={crop_w}:{crop_h}:0:{crop_y},"
        f"scale={out_w}:{out_h},format=gray"
    )
    proc = subprocess.run(
        [
            ffmpeg, "-v", "error", "-i", str(video_path),
            "-vf", vf, "-f", "rawvideo", "-pix_fmt", "gray", "-",
        ],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise HardsubOcrError(f"ffmpeg 解码 ROI 灰度流失败: {stderr}")

    frame_size = out_w * out_h
    raw = np.frombuffer(proc.stdout, dtype=np.uint8)
    n_frames = int(raw.size // frame_size)
    if n_frames <= 0:
        return [], False
    frames = raw[: n_frames * frame_size].reshape(n_frames, frame_size).astype(np.float32)

    # 变化评分：边缘强度图帧差（主）与原始灰度帧差（兜底，仅在边缘差极小的
    # 全黑/整体闪烁场景启用）。文字换句处字符轮廓突变 → 尖峰；背景整体变亮、
    # 渐变、均匀噪点时边缘图变化很小 → 不会每帧都超阈值。
    diff_raw, edge_change = _change_score(frames, out_w, out_h)
    change_points: list[int] = []
    if n_frames > 1:
        # 边缘差阈值取 diff_threshold 的 0.5 倍：边缘图幅值约为灰度差的 1~2 倍，
        # 同一 diff_threshold 参数对边缘图同样可解释（仍受环境变量覆盖）。
        edge_threshold = max(1e-6, diff_threshold * 0.5)
        for i in range(n_frames - 1):
            is_edge_change = float(edge_change[i]) > edge_threshold
            is_raw_change = float(diff_raw[i]) > diff_threshold and float(diff_raw[i]) > 2.0 * float(edge_change[i])
            if is_edge_change or is_raw_change:
                change_points.append(i + 1)

    bounds = [0, *change_points, n_frames]
    segments: list[tuple[float, float]] = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        if b <= a:
            continue
        t_start = a / fps
        t_end = b / fps
        if duration is not None and duration > 0:
            t_start = min(t_start, float(duration))
            t_end = min(t_end, float(duration))
        if t_end - t_start >= min_segment_seconds - 1e-9:
            segments.append((round(t_start, 3), round(t_end, 3)))

    # 各边界段首尾相接是正常形态（每个帧差边界就是一次换句/画面切换），
    # 只有被过滤掉的极短闪帧会在相邻段之间留下空隙，不能把相邻段合并。
    capped, thinned = _thin_segments(segments, resolve_max_segments(None))
    return capped, thinned


async def detect_subtitle_segments(
    ffmpeg: str,
    ffprobe: str,
    video_path: str | Path,
    duration: float | None,
    roi: str | tuple[float, float] = "bottom",
    fps: float = 1.5,
    *,
    width: int = 320,
    diff_threshold: float | None = None,
    min_segment_seconds: float = DEFAULT_MIN_SEGMENT_SECONDS,
    timeout: float = 300.0,
) -> list[tuple[float, float]]:
    """检测候选字幕时间段 ``[(t_start, t_end)]``（剪裁后时间轴，单位秒）。"""
    resolved = resolve_roi(roi)
    threshold = resolve_diff_threshold(diff_threshold)
    stripped, _ = await asyncio.to_thread(
        _detect_sync,
        ffmpeg, ffprobe, Path(video_path), duration, resolved, float(fps),
        int(width), float(threshold), float(min_segment_seconds), float(timeout),
    )
    return stripped


# ---------------------------------------------------------------------------
# 第二步：裁图 + 百炼视觉模型识别
# ---------------------------------------------------------------------------


def _extract_crops_sync(
    ffmpeg: str, video_path: Path, segments: list[tuple[float, float]],
    roi: tuple[float, float], out_dir: Path, max_width: int, timeout: float,
    duration: float | None = None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    y0, y1 = roi
    # 先探测一次源尺寸（裁剪滤镜用表达式即可，不依赖尺寸）；输出条图用表达式封顶宽度。
    for idx, (t_start, t_end) in enumerate(segments):
        t_mid = max(0.0, (float(t_start) + float(t_end)) / 2.0)
        # 片尾安全夹取：t_mid 落在最后一帧之后时 ffmpeg 会输出空图，
        # 当 duration 可用时回退到片尾前 50ms。
        if duration is not None and duration > 0:
            t_mid = min(t_mid, max(0.0, float(duration) - 0.05))
        out_path = out_dir / f"crop_{idx:04d}.jpg"
        vf = (
            f"crop=iw:trunc(ih*{y1 - y0:.6f}/2)*2:0:trunc(ih*{y0:.6f}/2)*2,"
            f"scale='min({int(max_width)},iw)':-2"
        )
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-v", "error", "-ss", f"{t_mid:.3f}",
                "-i", str(video_path), "-frames:v", "1", "-vf", vf,
                "-q:v", "2", str(out_path),
            ],
            capture_output=True, timeout=timeout,
        )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise HardsubOcrError(
                f"ffmpeg 裁取 ROI 条图失败（t={t_mid:.2f}s）: {stderr}"
            )
        paths.append(out_path)
    return paths


async def extract_roi_crops(
    ffmpeg: str,
    ffprobe: str,
    video_path: str | Path,
    segments: list[tuple[float, float]],
    roi: str | tuple[float, float] = "bottom",
    out_dir: str | Path | None = None,
    *,
    max_width: int = MAX_CROP_WIDTH,
    timeout: float = 60.0,
    duration: float | None = None,
) -> list[Path]:
    """对每个候选区间取中间时刻裁出 ROI 条图（JPEG，宽度封顶 ``max_width``）。

    ``out_dir`` 为空时在系统临时目录下新建，调用方负责清理。
    """
    resolved = resolve_roi(roi)
    target = Path(out_dir) if out_dir is not None else Path(tempfile.mkdtemp(prefix="kclip-hardsub-crops-"))
    capped = max(160, min(int(max_width), MAX_CROP_WIDTH))
    return await asyncio.to_thread(
        _extract_crops_sync, ffmpeg, Path(video_path), list(segments), resolved,
        target, capped, float(timeout), duration,
    )


def _data_url(path: Path) -> str:
    suffix = path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/webp" if suffix == ".webp" else "image/jpeg"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _clean_text(text: object) -> str:
    if text is None:
        return ""
    s = str(text).strip()
    # 多行字幕合并为单行，保留原文用词与标点。
    s = re.sub(r"\s*\r?\n\s*", " ", s).strip()
    return s


def _parse_vision_json(content: str, batch_len: int) -> list[str]:
    text = (content or "").strip()
    # 去掉 markdown 代码围栏
    text = re.sub(r"^\s*```[a-zA-Z0-9_-]*\s*", "", text)
    text = re.sub(r"\s*```\s*$", "", text).strip()
    candidates = [text]
    # 容错：从整段文本里截取第一个 JSON 数组/对象
    start_arr, end_arr = text.find("["), text.rfind("]")
    if start_arr != -1 and end_arr > start_arr:
        candidates.append(text[start_arr : end_arr + 1])
    start_obj, end_obj = text.find("{"), text.rfind("}")
    if start_obj != -1 and end_obj > start_obj:
        candidates.append(text[start_obj : end_obj + 1])
    data: Any = None
    for cand in candidates:
        try:
            data = json.loads(cand)
            break
        except (json.JSONDecodeError, ValueError):
            continue
    if data is None:
        raise HardsubOcrError(f"视觉模型返回不是合法 JSON: {text[:200]!r}")

    # 归一化：支持 [{"idx":0,"text":"..."}]、{"results":[...]}、{"0":"..."} 三种形状。
    items: list[Any]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("results", "items", "data", "segments"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        else:
            items = [{"idx": k, "text": v} for k, v in data.items()]
    else:
        items = []

    out = [""] * batch_len
    seen: set[int] = set()
    for pos, item in enumerate(items):
        if isinstance(item, dict):
            raw_idx = item.get("idx", item.get("index", pos))
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                idx = pos
            raw_text = item.get("text", item.get("content", ""))
        elif isinstance(item, str):
            idx, raw_text = pos, item
        else:
            continue
        if 0 <= idx < batch_len:
            out[idx] = _clean_text(raw_text)
            seen.add(idx)
    # 记录缺失编号：调用方据此在单批内对这些编号补发一次重试。
    missing = [i for i in range(batch_len) if i not in seen]
    if missing:
        _LAST_PARSE_MISSING.clear()
        _LAST_PARSE_MISSING.extend(missing)
    else:
        _LAST_PARSE_MISSING.clear()
    return out


_LAST_PARSE_MISSING: list[int] = []


def _vision_prompt(batch_len: int) -> str:
    indices = ", ".join(str(i) for i in range(batch_len))
    return (
        f"以下是 {batch_len} 张按顺序排列的字幕区域裁图，图片编号依次为：{indices}。\n"
        "请识别每张图中的全部台词文字，并遵守：\n"
        "1. 严格只返回一个 JSON 数组，不要任何解释或 markdown，格式为 "
        '[{"idx": 0, "text": "..."}]，必须覆盖编号 0 到 '
        f"{batch_len - 1}，每个编号出现一次。\n"
        "2. text 必须是图中字幕的原文；原文是什么语种就原样抄写，不要翻译、不要改写、不要补全。\n"
        "3. 只跳过纯台标 / 水印 / 账号 ID；所有台词、解说、彩色描边字、综艺花字都必须保留识别，不得返回空串。\n"
        "4. 同一张图里有多行台词时按从上到下、从左到右用空格连接。"
    )


def _resolve_vision_config(
    model: str | None, api_key: str | None, base_url: str | None, client: Any
) -> tuple[str, str, str]:
    key = (
        api_key
        or os.environ.get("DASHSCOPE_API_KEY")
        or os.environ.get("KCLIP_LLM_API_KEY")
        or ""
    ).strip()
    if not key and client is None:
        raise HardsubOcrError(
            "未配置阿里云百炼 API Key，请在根目录 .env 设置 DASHSCOPE_API_KEY 后重试"
        )
    url = (
        base_url
        or os.environ.get("DASHSCOPE_BASE_URL")
        or os.environ.get("KCLIP_LLM_BASE_URL")
        or DEFAULT_BASE_URL
    ).rstrip("/")
    vision_model = (
        model
        or os.environ.get("KCLIP_LLM_VISION_MODEL", "").strip()
        or os.environ.get("KCLIP_LLM_MODEL", "").strip()
    )
    if not vision_model:
        raise HardsubOcrError(
            "未配置百炼视觉模型：请设置 KCLIP_LLM_VISION_MODEL 或 KCLIP_LLM_MODEL 后重试"
        )
    return key, url, vision_model


async def _post_with_retry(
    http_client: Any,
    endpoint: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    backoff: tuple[float, ...] = RETRY_BACKOFF_SECONDS,
) -> Any:
    """POST 视觉模型，对 HTTP 429 / 5xx 及临时网络异常做最多 len(backoff) 次退避重试（0.5s / 1.0s）。"""
    last_exc: HardsubOcrError | None = None
    attempts = len(backoff) + 1
    for attempt in range(attempts):
        try:
            resp = await http_client.post(endpoint, headers=headers, json=payload)
        except Exception as exc:  # noqa: BLE001 - httpx 网络/超时错误统一包装
            last_exc = HardsubOcrError(f"百炼视觉模型请求失败: {exc}")
            if attempt < len(backoff):
                await asyncio.sleep(backoff[attempt])
                continue
            raise last_exc from exc
        status = int(getattr(resp, "status_code", 200) or 200)
        if status >= 400:
            detail = ""
            try:
                detail = resp.text[:300]
            except Exception:  # noqa: BLE001
                detail = ""
            last_exc = HardsubOcrError(f"百炼视觉模型调用失败（HTTP {status}）: {detail}")
            retryable = status == 429 or 500 <= status < 600
            if retryable and attempt < len(backoff):
                await asyncio.sleep(backoff[attempt])
                continue
            raise last_exc
        try:
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            raise HardsubOcrError(f"百炼视觉模型响应解析失败: {exc}") from exc
    assert last_exc is not None
    raise last_exc


async def recognize_crops_with_bailian(
    crops: list[str | Path],
    *,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    batch_size: int = MAX_BATCH_SIZE,
    client: Any = None,
    timeout: float = 90.0,
    on_progress: Callable[[float, str], None] | None = None,
) -> list[str]:
    """分批调用百炼视觉模型抄写裁图原文，返回与 ``crops`` 等长的文本列表。

    ``client`` 可注入预配置的 httpx.AsyncClient（测试可 Mock）；为空时内部新建。
    每批最多 6 张，提示词里按顺序标明编号 0..k-1。
    """
    paths = [Path(c) for c in crops]
    if not paths:
        return []
    key, base, vision_model = _resolve_vision_config(model, api_key, base_url, client)
    step = max(1, min(int(batch_size), MAX_BATCH_SIZE))
    endpoint = f"{base}/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    own_client = client is None
    if own_client:
        import httpx

        http_client = httpx.AsyncClient(timeout=timeout)
    else:
        http_client = client

    results: list[str] = []
    try:
        total_batches = (len(paths) + step - 1) // step
        for b_idx in range(total_batches):
            batch = paths[b_idx * step : (b_idx + 1) * step]
            content: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": _data_url(p)}} for p in batch
            ]
            content.append({"type": "text", "text": _vision_prompt(len(batch))})
            payload = {
                "model": vision_model,
                "messages": [{"role": "user", "content": content}],
                "stream": False,
                "temperature": 0,
            }
            data = await _post_with_retry(http_client, endpoint, headers, payload)
            try:
                message_content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise HardsubOcrError(
                    f"百炼视觉模型响应结构异常: {str(data)[:200]}"
                ) from exc
            if isinstance(message_content, list):
                message_content = "".join(
                    str(part.get("text", "")) if isinstance(part, dict) else str(part)
                    for part in message_content
                )
            batch_texts = _parse_vision_json(str(message_content or ""), len(batch))
            missing = list(_LAST_PARSE_MISSING)
            if missing:
                # 单批内对缺失编号补发 1 次重试（只重发缺失裁图，按原编号提示）。
                retry_content: list[dict[str, Any]] = [
                    {"type": "image_url", "image_url": {"url": _data_url(batch[i])}}
                    for i in missing
                ]
                retry_prompt = (
                    f"上一次输出缺少编号 {missing}。以下是缺失的 {len(missing)} 张裁图，"
                    f"按顺序编号为 {', '.join(str(i) for i in missing)}。\n"
                    "请严格只返回一个 JSON 数组，格式为 [{\"idx\": 编号, \"text\": \"...\"}]，"
                    "每个编号出现一次。text 原样抄写图中字幕原文（不要翻译、不要改写）。"
                    "只跳过纯台标 / 水印 / 账号 ID；所有台词、解说、彩色描边字、综艺花字都必须保留识别，"
                    "不得返回空串；确实无台词才返回空串。"
                )
                retry_content.append({"type": "text", "text": retry_prompt})
                retry_payload = {
                    "model": vision_model,
                    "messages": [{"role": "user", "content": retry_content}],
                    "stream": False,
                    "temperature": 0,
                }
                data2 = await _post_with_retry(http_client, endpoint, headers, retry_payload)
                try:
                    content2 = data2["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError):
                    content2 = ""
                if isinstance(content2, list):
                    content2 = "".join(
                        str(part.get("text", "")) if isinstance(part, dict) else str(part)
                        for part in content2
                    )
                try:
                    retry_texts = _parse_vision_json(str(content2 or ""), len(batch))
                except HardsubOcrError:
                    retry_texts = []
                for pos, idx in enumerate(missing):
                    if idx < len(batch_texts) and idx < len(retry_texts) and retry_texts[idx]:
                        batch_texts[idx] = retry_texts[idx]
            results.extend(batch_texts)
            if on_progress:
                on_progress(
                    100.0 * (b_idx + 1) / total_batches,
                    f"硬字幕识别中（{b_idx + 1}/{total_batches} 批）",
                )
    finally:
        if own_client:
            await http_client.aclose()
    return results


# ---------------------------------------------------------------------------
# 第三步：后处理
# ---------------------------------------------------------------------------


def postprocess_segments(
    segments: list[tuple[float, float]],
    texts: list[str],
    *,
    similar_ratio: float = SIMILAR_RATIO,
    similar_gap: float = SIMILAR_GAP_SECONDS,
) -> list[SubtitleItem]:
    """丢弃空文本并把相邻高度相似的重复文本合并为一条字幕。"""
    if len(segments) != len(texts):
        raise HardsubOcrError(
            f"候选区间数({len(segments)})与识别文本数({len(texts)})不一致"
        )
    pairs: list[tuple[float, float, str]] = []
    for (start, end), raw in zip(segments, texts):
        text = _clean_text(raw)
        if not text:
            continue
        s, e = float(start), float(end)
        if e < s:
            s, e = e, s
        pairs.append((s, e, text))
    if not pairs:
        raise HardsubOcrError(
            "未识别到任何硬字幕文本：可切换字幕区域 ROI 预设（bottom / lower_mid / top），"
            "或改用语音转写（subtitle_source='asr'）"
        )
    pairs.sort(key=lambda p: (p[0], p[1]))

    merged: list[list[float | str]] = []
    for s, e, text in pairs:
        if merged:
            prev = merged[-1]
            prev_s, prev_e, prev_text = float(prev[0]), float(prev[1]), str(prev[2])
            gap = s - prev_e
            ratio = difflib.SequenceMatcher(None, prev_text, text).ratio()
            if gap <= similar_gap and ratio >= similar_ratio:
                prev[1] = max(prev_e, e)
                # 保留更完整（更长）的那份文本，避免首帧识别残缺。
                if len(text) > len(prev_text):
                    prev[2] = text
                continue
        merged.append([s, e, text])

    items: list[SubtitleItem] = []
    for idx, (s, e, text) in enumerate(merged):
        start = max(0.0, float(s))
        end = max(start, float(e))
        items.append(SubtitleItem(id=idx, start=start, end=end, ko=str(text), zh=""))
    return items


# ---------------------------------------------------------------------------
# 端到端编排入口
# ---------------------------------------------------------------------------


async def _extract_hardsub_bailian(
    ffmpeg: str,
    ffprobe: str,
    video_path: str | Path,
    duration: float | None,
    roi: str = "bottom",
    *,
    fps: float = 1.5,
    diff_threshold: float | None = None,
    min_segment_seconds: float = DEFAULT_MIN_SEGMENT_SECONDS,
    batch_size: int = MAX_BATCH_SIZE,
    client: Any = None,
    on_progress: Callable[[float, str], None] | None = None,
    timeout: float = 300.0,
    vision_timeout: float = 90.0,
) -> list[SubtitleItem]:
    """百炼视觉模型链路：检测 → 裁图 → 百炼视觉识别 → 后处理。"""
    def _progress(p: float, msg: str) -> None:
        if on_progress:
            try:
                on_progress(p, msg)
            except Exception:  # noqa: BLE001 - 进度回调失败不影响主流程
                pass

    _progress(0.0, "正在检测画面硬字幕候选区间")
    resolved_roi = resolve_roi(roi)
    threshold = resolve_diff_threshold(diff_threshold)
    max_segments = resolve_max_segments(None)
    raw_segments, thinned = await asyncio.to_thread(
        _detect_sync,
        ffmpeg, ffprobe, Path(video_path), duration, resolved_roi, float(fps),
        320, float(threshold), float(min_segment_seconds), float(timeout),
    )
    segments = raw_segments
    if thinned:
        _progress(
            20.0,
            f"候选区间过多（已等距抽稀到上限 {max_segments} 个），继续裁图识别",
        )
    if not segments:
        raise HardsubOcrError(
            "未检测到任何硬字幕候选区间：可切换字幕区域 ROI 预设（bottom / lower_mid / top），"
            "或改用语音转写（subtitle_source='asr'）"
        )
    _progress(30.0, f"检测到 {len(segments)} 个候选区间，正在裁取字幕区域图片")

    tmp_dir = Path(tempfile.mkdtemp(prefix="kclip-hardsub-"))
    try:
        crops = await extract_roi_crops(
            ffmpeg, ffprobe, video_path, segments, roi, tmp_dir,
            timeout=min(timeout, 60.0), duration=duration,
        )
        _progress(45.0, f"已裁取 {len(crops)} 张字幕条图，正在调用百炼视觉模型识别")
        texts = await recognize_crops_with_bailian(
            crops, batch_size=batch_size, client=client, timeout=vision_timeout,
            on_progress=lambda p, m: _progress(45.0 + 0.45 * p, m),
        )
        items = postprocess_segments(segments, texts)
        _progress(100.0, f"硬字幕识别完成，共 {len(items)} 条")
        return items
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _engine_setting() -> str:
    raw = os.environ.get("KCLIP_HARDSUB_ENGINE", "auto").strip().lower()
    if raw in ("auto", "vision", "bailian"):
        return raw
    return "auto"


def _vision_available() -> bool:
    try:
        from . import vision_ocr  # noqa: F401

        vision_ocr._vision_modules()
        return True
    except Exception:  # noqa: BLE001 - 缺 pyobjc / 非 macOS
        return False


async def extract_hardsub_subtitles(
    ffmpeg: str,
    ffprobe: str,
    video_path: str | Path,
    duration: float | None,
    roi: str = "bottom",
    *,
    source_language: str | None = None,
    engine: str | None = None,
    fps: float | None = None,
    diff_threshold: float | None = None,
    min_segment_seconds: float = DEFAULT_MIN_SEGMENT_SECONDS,
    batch_size: int = MAX_BATCH_SIZE,
    client: Any = None,
    on_progress: Callable[[float, str], None] | None = None,
    timeout: float = 300.0,
    vision_timeout: float = 90.0,
) -> list[SubtitleItem]:
    """硬字幕提取统一入口：按 ``KCLIP_HARDSUB_ENGINE``（或 ``engine`` 参数）调度引擎。

    - ``vision``：强制 macOS Apple Vision 本地 OCR；不可用直接报错（附安装指令）。
    - ``bailian``：强制百炼视觉模型（旧链路）。
    - ``auto``（默认）：可用 Vision 时优先本地 Vision（高召回、不联网）；否则回退百炼并日志明示。
    """
    requested = (str(engine).strip().lower() if engine else _engine_setting())
    if requested not in ("auto", "vision", "bailian"):
        requested = "auto"
    if requested == "vision":
        return await _vision_extract(
            ffmpeg, ffprobe, video_path, duration, roi,
            source_language=source_language, fps=fps, on_progress=on_progress,
            timeout=max(float(timeout), 300.0),
        )
    if requested == "bailian":
        return await _extract_hardsub_bailian(
            ffmpeg, ffprobe, video_path, duration, roi,
            fps=float(fps) if fps else 1.5,
            diff_threshold=diff_threshold,
            min_segment_seconds=min_segment_seconds,
            batch_size=batch_size,
            client=client,
            on_progress=on_progress,
            timeout=timeout,
            vision_timeout=vision_timeout,
        )
    # auto: 优先本地 Apple Vision。
    if _vision_available():
        return await _vision_extract(
            ffmpeg, ffprobe, video_path, duration, roi,
            source_language=source_language, fps=fps, on_progress=on_progress,
            timeout=max(float(timeout), 300.0),
        )
    logger.info(
        "硬字幕 OCR：Apple Vision 不可用，自动回退百炼视觉模型链路（可通过 KCLIP_HARDSUB_ENGINE=vision 强制本地）"
    )
    return await _extract_hardsub_bailian(
        ffmpeg, ffprobe, video_path, duration, roi,
        fps=float(fps) if fps else 1.5,
        diff_threshold=diff_threshold,
        min_segment_seconds=min_segment_seconds,
        batch_size=batch_size,
        client=client,
        on_progress=on_progress,
        timeout=timeout,
        vision_timeout=vision_timeout,
    )


async def _vision_extract(
    ffmpeg: str,
    ffprobe: str,
    video_path: str | Path,
    duration: float | None,
    roi: str,
    *,
    source_language: str | None,
    fps: float | None,
    on_progress: Callable[[float, str], None] | None,
    timeout: float,
) -> list[SubtitleItem]:
    from . import vision_ocr

    return await vision_ocr.extract_hardsub_vision(
        ffmpeg,
        ffprobe,
        video_path,
        duration,
        roi,
        source_language=source_language,
        fps=fps,
        on_progress=on_progress,
        timeout=timeout,
    )
