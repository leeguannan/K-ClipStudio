#!/usr/bin/env python3
"""真机验证：TikTok 链接 → 下载视频 + 抓平台字幕轨 → 百炼精翻中文。

跑法（backend 目录下）::

    .venv/bin/python scripts/verify_tiktok_real.py "https://www.tiktok.com/@user/video/ID"

链路与生产完全一致：``VideoDownloader._blocking_download_with_platform`` →
``platform_subs.build_source_subtitles_from_file`` →
``SubtitleTranslator.translate(source_language=...)``。

字幕轨缺失 / 视频不可达时脚本退出码非 0。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 加载根目录 .env（DASHSCOPE_API_KEY 等）
ROOT = Path(__file__).resolve().parent.parent.parent


def _load_dotenv() -> None:
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in __import__("os").environ:
            __import__("os").environ[key] = value


_load_dotenv()

from app.workers import platform_subs as ps  # noqa: E402
from app.workers.downloader import VideoDownloader  # noqa: E402
from app.workers.translator import SubtitleTranslator  # noqa: E402

DEFAULT_URL = "https://www.tiktok.com/@rerediyshop/video/7723419640126278943"


async def main(url: str) -> int:
    workdir = Path(tempfile.mkdtemp(prefix="tiktok_verify_"))
    print(f"工作目录: {workdir}")

    print("\n[1/3] 下载视频 + 抓平台字幕轨 …")
    downloader = VideoDownloader()
    # _blocking_download_with_platform 是同步方法（内部已阻塞），不能 await。
    title, metadata, platform = downloader._blocking_download_with_platform(
        url, workdir, None, None, "auto"
    )
    print(f"  标题: {title}")
    print(f"  元数据: {json.dumps(metadata, ensure_ascii=False)[:300]}")
    print(f"  字幕轨: {platform}")

    source_file: Path = platform["source_file"]
    source_lang = platform.get("source_lang") or "auto"
    video_path = workdir / "source.mp4"
    if not video_path.is_file():
        candidates = sorted(workdir.glob("source.*"))
        if not candidates:
            print("  ✗ 没有下载到视频文件")
            return 2
        video_path = candidates[0]
    print(f"  视频: {video_path} ({video_path.stat().st_size} bytes)")

    print("\n[2/3] 解析原文轨 → SubtitleItem …")
    duration = float(metadata.get("duration") or 0.0) or None
    items = ps.build_source_subtitles_from_file(
        source_file, source_language=source_lang, duration=duration
    )
    print(f"  {len(items)} 条，源语种={source_lang}")
    for item in items[:5]:
        print(f"    [{item.start:6.2f}→{item.end:6.2f}] {item.ko!r}")

    print("\n[3/3] 百炼精翻 → 中文 …")
    translator = SubtitleTranslator()
    if not translator.api_key:
        print("  ✗ 未配置 DASHSCOPE_API_KEY")
        return 3

    def progress(percent: float, message: str) -> None:
        # translator 回调的是 0-100 的百分数（不是 0-1 的比例）。
        print(f"  [{percent:5.1f}%] {message}")

    translated = await translator.translate(
        items,
        video_path=video_path,
        workdir=workdir,
        duration=duration,
        video_meta=metadata,
        source_language=source_lang,  # type: ignore[arg-type]
        on_progress=progress,
    )

    print("\n=== 译文（前 12 条）===")
    for item in translated[:12]:
        print(f"  [{item.start:6.2f}→{item.end:6.2f}] {item.ko}")
        print(f"      → {item.zh}")

    filled = sum(1 for item in translated if item.zh.strip())
    print(f"\n译文填充率: {filled}/{len(translated)}")
    print(f"视觉上下文摘要: {json.dumps(translator.last_visual_context, ensure_ascii=False)[:400]}")
    print(f"未拿到译文的条目 id: {translator.last_fallback_ids}")

    out = workdir / "translated.json"
    out.write_text(
        json.dumps(
            [
                {"id": i.id, "start": i.start, "end": i.end, "ko": i.ko, "zh": i.zh}
                for i in translated
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"完整结果: {out}")
    return 0 if filled else 4


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    raise SystemExit(asyncio.run(main(target)))
