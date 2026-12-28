"""内置 BGM 曲库：随产品分发的免版权曲目，供成片渲染时混入。

曲库放在 ``backend/assets/bgm/``，``library.json`` 是**唯一清单来源**：每条
记录给出 key（稳定标识）、title、style、file（相对 ``library.json`` 的文件名）、
duration（秒）、source（来源页）、license（许可名）。文件缺失的条目会被跳过，
不会让整个曲库不可用。

用法：

    tracks = list_tracks()                 # 全部曲目
    track = get_track("sleepy-cat")        # 按 key 取
    path  = await stage_track(key, workdir)  # 拷进任务工作目录后交给渲染器
"""

from __future__ import annotations

import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 曲库根目录：backend/app/workers/bgm.py → backend/assets/bgm
BGM_DIR = Path(__file__).resolve().parents[2] / "assets" / "bgm"
LIBRARY_FILE = BGM_DIR / "library.json"

# 选中曲目后的推荐默认音量：垫底用，别盖过人声/环境音。
DEFAULT_BGM_VOLUME = 0.10


@dataclass(frozen=True)
class BgmTrack:
    """曲库中的一条曲目。"""

    key: str
    title: str
    style: str
    file: str
    duration: float
    license: str = ""
    source: str = ""

    @property
    def path(self) -> Path:
        return BGM_DIR / self.file

    def to_dict(self) -> dict[str, Any]:
        """给 API / 前端用的扁平结构。"""
        return {
            "key": self.key,
            "title": self.title,
            "style": self.style,
            "duration": round(self.duration, 2),
            "license": self.license,
            "source": self.source,
        }


def _parse_duration(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def list_tracks() -> list[BgmTrack]:
    """列出曲库全部可用曲目（文件不在的直接跳过）。"""
    if not LIBRARY_FILE.is_file():
        logger.warning("BGM 曲库清单缺失: %s", LIBRARY_FILE)
        return []
    try:
        raw = json.loads(LIBRARY_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("BGM 曲库清单读取失败: %s", exc)
        return []
    entries = raw.get("tracks") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []

    tracks: list[BgmTrack] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        file_name = str(item.get("file") or "").strip()
        if not key or not file_name:
            continue
        if not (BGM_DIR / file_name).is_file():
            logger.warning("BGM 曲目文件缺失，跳过: %s (%s)", key, file_name)
            continue
        tracks.append(
            BgmTrack(
                key=key,
                title=str(item.get("title") or key),
                style=str(item.get("style") or ""),
                file=file_name,
                duration=_parse_duration(item.get("duration")),
                license=str(item.get("license") or ""),
                source=str(item.get("source") or ""),
            )
        )
    return tracks


def get_track(key: str | None) -> BgmTrack | None:
    """按 key 取一条曲目；key 为空或未命中返回 ``None``。"""
    wanted = str(key or "").strip()
    if not wanted:
        return None
    for track in list_tracks():
        if track.key == wanted:
            return track
    return None


def stage_track(key: str | None, workdir: Path) -> Path | None:
    """把曲目复制进任务工作目录，返回可直接喂给渲染器的路径。

    复制而不是软链：任务工作目录会被整体归档/清理，软链会在换机或
    清理后失效；复制也让渲染阶段完全自包含。
    """
    track = get_track(key)
    if track is None:
        return None
    target_dir = Path(workdir) / "bgm"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / track.file
    shutil.copyfile(track.path, target)
    return target
