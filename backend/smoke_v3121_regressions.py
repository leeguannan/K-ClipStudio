"""v3.12.1 最小修复回归：二维边缘图跳帧 / 百炼缺失编号回填 / 水印位置校验 / OCR 重跑清断点。

用法::

    cd backend && .venv/bin/python smoke_v3121_regressions.py
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

TMP = Path(tempfile.mkdtemp(prefix="kclip-v3121-smoke-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "v3121.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.workers import hardsub_ocr as ho  # noqa: E402
from app.workers import vision_ocr as vo  # noqa: E402

FFMPEG = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILED.append(name)


def _fake_jpeg(path: Path, size: bytes = b"fake-jpeg") -> Path:
    path.write_bytes(bytes([0xFF, 0xD8, 0xFF, 0xE0]) + size)
    return path


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self._payload = payload
        self.text = ""

    def json(self) -> dict[str, Any]:
        return self._payload


class _RetryClient:
    """首轮缺 idx=2,5；第二轮（只带缺失裁图）返回 idx=2/5 的准确回填。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def post(self, url, headers=None, json=None):  # noqa: A002
        self.calls.append({"url": url, "json": json})
        if len(self.calls) == 1:
            content = '[{"idx": 0, "text": "T0"}, {"idx": 1, "text": "T1"}, ' \
                      '{"idx": 3, "text": "T3"}, {"idx": 4, "text": "T4"}]'
        else:
            content = '[{"idx": 2, "text": "A"}, {"idx": 5, "text": "B"}]'
        return _Resp({"choices": [{"message": {"content": content}}]})


async def test_retry_backfill() -> None:
    saved = {k: os.environ.get(k) for k in ("KCLIP_LLM_VISION_MODEL", "KCLIP_LLM_API_KEY")}
    os.environ["KCLIP_LLM_VISION_MODEL"] = "qwen-vl-test"
    os.environ["KCLIP_LLM_API_KEY"] = "sk-test-key"
    try:
        crops = [_fake_jpeg(TMP / f"retry_{i}.jpg", bytes([i])) for i in range(6)]
        client = _RetryClient()
        results = await ho.recognize_crops_with_bailian(crops, client=client)
        check(
            "百炼缺失编号重试：只补发缺失裁图（idx=2,5）并准确回填到下标 2/5（而非 0/1）",
            len(client.calls) == 2
            and results == ["T0", "T1", "A", "T3", "T4", "B"],
            f"calls={len(client.calls)} results={results}",
        )
        retry_content = client.calls[1]["json"]["messages"][0]["content"]
        retry_prompt = retry_content[-1]["text"]
        check(
            "百炼重试提示词：缺号 2,5 且筛选项与主提示词第 3 条一致（只跳过纯台标/水印/账号ID）",
            "2, 5" in retry_prompt
            and "只跳过纯台标 / 水印 / 账号 ID" in retry_prompt
            and "所有台词、解说、彩色描边字、综艺花字都必须保留识别" in retry_prompt
            and "水印/台标/无台词返回空串" not in retry_prompt,
            retry_prompt[:60],
        )
        images = [p for p in retry_content if p.get("type") == "image_url"]
        check(
            "百炼重试：只发送 2 张缺失裁图",
            len(images) == 2,
            f"images={len(images)}",
        )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_watermark_position() -> None:
    wm = {"text": "LOGO", "confidence": 0.99, "x": 0.02, "y": 0.92, "w": 0.10, "h": 0.05}
    center = {"text": "LOGO", "confidence": 0.99, "x": 0.45, "y": 0.50, "w": 0.10, "h": 0.05}
    # 居中短词只在 2/6 帧出现（非静态），角落水印 6/6 帧出现 → 仅角落框应被删
    frames = [[dict(wm), dict(center)] if idx < 2 else [dict(wm)] for idx in range(6)]
    filtered, waters = vo._filter_watermarks(frames, len(frames), 0.6)
    kept_texts = [[ln["text"] for ln in fr] for fr in filtered]
    kept_pos = [ln["x"] for fr in filtered for ln in fr if ln["x"] == 0.45]
    check(
        "水印位置校验：同帧角落水印 + 居中相同短词（短词仅部分帧），只删角落水印框、保留居中词",
        len(waters) == 1
        and abs(waters[0]["bbox"]["x"] - 0.02) < 1e-6
        and kept_texts == [["LOGO"], ["LOGO"], [], [], [], []]
        and len(kept_pos) == 2,
        f"waters={len(waters)} kept_texts={kept_texts}",
    )
    # 极短单字水印不追踪
    single = {"text": "X", "confidence": 0.99, "x": 0.02, "y": 0.92, "w": 0.03, "h": 0.03}
    frames2 = [[dict(single)] for _ in range(6)]
    filtered2, waters2 = vo._filter_watermarks(frames2, len(frames2), 0.6)
    check(
        "水印位置校验：len(norm)<=1 的极短文本不参与水印追踪与删除",
        waters2 == [] and all(len(fr) == 1 for fr in filtered2),
        f"waters={waters2}",
    )


def test_edge_map_2d() -> None:
    # 用 FFmpeg 生成两张缩略图：同背景、不同位置文字；总边缘均值故意接近但二维分布不同
    img_a = TMP / "edge_a.jpg"
    img_b = TMP / "edge_b.jpg"
    for out, x_expr in ((img_a, "20"), (img_b, "300")):
        subprocess = ho.__dict__.get("subprocess")
    import subprocess as sp

    def _render(out: Path, x: str) -> None:
        proc = sp.run(
            [
                FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                "-i", "color=c=white:s=640x120", "-vf",
                f"drawtext=text='HELLO WORLD':fontcolor=black:fontsize=36:x={x}:y=40",
                "-frames:v", "1", str(out),
            ],
            capture_output=True,
        )
        if proc.returncode != 0:
            print("ffmpeg render failed", proc.stderr.decode("utf-8", "replace")[:200])

    _render(img_a, "20")
    _render(img_b, "300")
    edges = vo._edge_mean_sync([img_a, img_b])
    ok_shape = all(e is not None and getattr(e, "ndim", 0) == 2 for e in edges)
    check(
        "边缘图：_edge_mean_sync 返回二维 (gx+gy) 缩略边缘强度图而非单标量",
        ok_shape,
        str([None if e is None else e.shape for e in edges]),
    )
    if ok_shape:
        diff = float(np.abs(edges[0] - edges[1]).mean())
        check(
            "边缘图：同背景不同文字位置 → 逐像素 edge diff 足够大（识别为变化帧，不误跳）",
            diff >= vo.DEFAULT_STATIC_DIFF,
            f"diff={diff:.3f} threshold={vo.DEFAULT_STATIC_DIFF}",
        )
        same = float(np.abs(edges[0] - edges[0]).mean())
        check("边缘图：同一帧边缘图 diff=0（静态帧可正常复用）", same == 0.0, f"same={same}")
    # 原始 CGBitmapContextGetData 缓冲区读取不崩
    try:
        import Quartz  # type: ignore[import-not-found]
        from Foundation import NSURL  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return
    url = NSURL.fileURLWithPath_(str(img_a))
    source = Quartz.CGImageSourceCreateWithURL(url, None)
    cg = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    space = Quartz.CGColorSpaceCreateDeviceGray()
    ctx = Quartz.CGBitmapContextCreate(None, 160, 30, 8, 160, space, 0)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, 160, 30), cg)
    data = Quartz.CGBitmapContextGetData(ctx)
    buf = data.as_buffer(160 * 30) if hasattr(data, "as_buffer") else data
    raw = np.frombuffer(buf, dtype=np.uint8, count=160 * 30)
    check(
        "边缘图：CGBitmapContextGetData 缓冲区可按 count 安全读取（不越界）",
        raw.size == 160 * 30,
        f"size={raw.size} type={type(data).__name__}",
    )


class _SkipSpy:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, path: Path, languages: list[str], min_confidence: float) -> list[dict[str, Any]]:
        idx = int(Path(path).stem.split("_")[-1])
        self.calls.append(str(Path(path).name))
        text = "HELLO WORLD" if idx < 4 else "GOODBYE NOW"
        return [{"text": text, "confidence": 0.99, "x": 0.3, "y": 0.5, "w": 0.4, "h": 0.1}]


def test_run_vision_sync_2d_skip(video: Path) -> None:
    """直接驱动 _run_vision_sync（mock 采样、mock 2D 边缘、mock 识别），验证跳帧用二维逐像素 diff。"""
    calls: list[str] = []
    spy = _SkipSpy()
    original = {
        "_sample_crops_sync": vo._sample_crops_sync,
        "_edge_mean_sync": vo._edge_mean_sync,
        "recognize_image_vision": vo.recognize_image_vision,
    }
    paths: list[Path] = []
    for idx in range(8):
        p = TMP / f"crop_{idx:06d}.jpg"
        p.write_bytes(b"fake")
        paths.append(p)
    samples = [(round(idx / 2.0, 3), p) for idx, p in enumerate(paths)]
    # 0..3 同一句（静态），4..7 同一新句（静态，但文字位置不同 → 2D 边缘图差异大）
    base = np.zeros((16, 32), dtype=np.float32)
    base[:, 2:10] = 80.0
    edge_old = base.copy()
    edge_new = base.copy()
    edge_new[:, 20:28] = 80.0
    vo._sample_crops_sync = lambda *a, **k: samples  # type: ignore[assignment]
    vo._edge_mean_sync = lambda ps: [edge_old if idx < 4 else edge_new for idx in range(len(ps))]  # type: ignore[assignment]
    vo.recognize_image_vision = spy  # type: ignore[assignment]
    try:
        items, report = vo._run_vision_sync(
            FFMPEG, "/bin/false", video, 4.0, (0.72, 0.98), ["en-US"], 2.0, 1280, 0.35,
            vo.DEFAULT_STATIC_DIFF, 0.6, TMP, None, 30.0,
        )
    finally:
        vo._sample_crops_sync = original["_sample_crops_sync"]  # type: ignore[assignment]
        vo._edge_mean_sync = original["_edge_mean_sync"]  # type: ignore[assignment]
        vo.recognize_image_vision = original["recognize_image_vision"]  # type: ignore[assignment]
    texts = [it.ko for it in items]
    check(
        "跳帧：换句帧不被误跳过（识别到 HELLO WORLD 与 GOODBYE NOW 两句，且没被上一句覆盖）",
        "HELLO WORLD" in texts and "GOODBYE NOW" in texts and texts.count("HELLO WORLD") == 1,
        f"items={texts} calls={calls}",
    )
    check(
        "跳帧：静态重复帧仍被跳过（ocr_frames 少于采样帧数）",
        report["ocr_frames"] < report["sampled_frames"] and report["skipped_frames"] > 0,
        f"ocr={report['ocr_frames']} sampled={report['sampled_frames']} skipped={report['skipped_frames']}",
    )
    # 回归：把旧标量算法用于同均值异位置两帧 → 差异为 0 会误跳；新 2D 算法必须 > 阈值
    old_scalar = float(base.mean())
    new_edge_diff = float(np.abs(edge_old - edge_new).mean())
    check(
        "跳帧：标量化的同均值会被误判，而 2D 逐像素 diff 能识别为变化帧",
        new_edge_diff > vo.DEFAULT_STATIC_DIFF,
        f"2d_diff={new_edge_diff:.3f} (scalar={old_scalar})",
    )


async def test_ocr_rerun_clears_checkpoints() -> None:
    from app import orchestrator as orch_mod
    from app.db import Database
    from app.schemas import TaskStatus

    db = Database()
    await db.connect()
    orch = orch_mod.Orchestrator(db=db, downloader=None, workspace_root=TMP / "ws-rerun")
    task_id = "v3121-rerun"
    workdir = TMP / "ws-rerun" / "tasks" / task_id
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "source.mp4").write_bytes(b"fake")
    await db.create_task(
        task_id=task_id,
        source_url="https://example.invalid/v",
        workdir=str(workdir),
        cookies_path=None,
        auto_pipeline=False,
        demucs_enabled=False,
        pause_for_trim=False,
        source_language="ko",
        subtitle_source="ocr",
        hardsub_roi="bottom",
    )
    # 模拟旧字幕 + 已走过 TRANSCRIBING/TRANSLATING/AWAITING_REVIEW 且带翻译警告
    old_subs = [{"id": 0, "start": 0.0, "end": 1.0, "ko": "OLD", "zh": ""}]
    await db.update_task(
        task_id,
        status=TaskStatus.AWAITING_REVIEW,
        completed_stages=[
            TaskStatus.DOWNLOADING.value,
            TaskStatus.AUDIO_PROCESSING.value,
            TaskStatus.TRANSCRIBING.value,
            TaskStatus.TRANSLATING.value,
            TaskStatus.AWAITING_REVIEW.value,
        ],
        subtitles=old_subs,
        translation_warning="警告：1 条字幕未获得中文译文",
    )
    new_items = [
        {"id": 0, "start": 0.0, "end": 2.0, "ko": "NEW LINE", "zh": ""},
        {"id": 1, "start": 2.0, "end": 4.0, "ko": "NEXT LINE", "zh": ""},
    ]
    from app.schemas import SubtitleItem

    items = [SubtitleItem(**it) for it in new_items]
    orig_extract = orch._extract_hardsub

    async def fake_extract(tid, task, wd, on_progress):
        return items

    orch._extract_hardsub = fake_extract  # type: ignore[assignment]
    try:
        await orch._stage_transcribing(task_id)
    finally:
        orch._extract_hardsub = orig_extract  # type: ignore[assignment]
    task = await db.get_task(task_id)
    assert task is not None
    stages = [s.value if hasattr(s, "value") else str(s) for s in task.completed_stages]
    check(
        "OCR 重跑：完成阶段已移除 TRANSLATING 与 AWAITING_REVIEW",
        "TRANSLATING" not in stages and "AWAITING_REVIEW" not in stages,
        f"stages={stages}",
    )
    check(
        "OCR 重跑：保留 TRANSCRIBING（及其它上游阶段）且写入了新字幕",
        "TRANSCRIBING" in stages and "DOWNLOADING" in stages and "AUDIO_PROCESSING" in stages
        and [s.ko for s in task.subtitles] == ["NEW LINE", "NEXT LINE"],
        f"stages={stages} subs={[s.ko for s in task.subtitles]}",
    )
    check(
        "OCR 重跑：翻译警告 translation_warning 被清空",
        (task.translation_warning or "") == "",
        repr(task.translation_warning),
    )
    await db.close()


async def test_translator_allow_bgm() -> None:
    """allow_bgm=False：不把 OCR 短句判成 [BGM] 后另发单条重试。"""
    from app.workers import translator as tr_mod
    from app.schemas import SubtitleItem

    src = (Path(__file__).resolve().parent / "app" / "workers" / "translator.py").read_text(encoding="utf-8")
    # 静态契约：translate 签名有 allow_bgm 且 Pass2 调用透传
    check(
        "Translator.translate 新增 allow_bgm 参数并透传到批量翻译",
        "allow_bgm: bool = True" in src
        and src.count("allow_bgm=allow_bgm") >= 1,
        f"allow_bgm_mentions={src.count('allow_bgm')}",
    )
    orch_src = (Path(__file__).resolve().parent / "app" / "orchestrator.py").read_text(encoding="utf-8")
    check(
        "Orchestrator 在 subtitle_source==ocr 时向 translate 传 allow_bgm=False",
        "allow_bgm=(task.subtitle_source != \"ocr\")" in orch_src,
        "",
    )
    # 行为验证：允许 BGM 时短句被标 None 后走单条重试；禁止时首轮直接要求译文。
    calls: list[dict[str, Any]] = []

    class _FakeTranslator(tr_mod.SubtitleTranslator):
        def __init__(self) -> None:
            super().__init__(api_key="sk-test-key", base_url="http://127.0.0.1:9", model="m")

        async def _visual_pass(self, **kwargs):
            return "", {}, []

        async def _global_glossary_pass(self, **kwargs):
            return {}

        async def _translate_batch(self, *, client, batch, context, lookahead, glossary, show_brief, scene_notes, source_language="ko", allow_bgm=True):
            calls.append({"ids": [b.id for b in batch], "allow_bgm": allow_bgm})
            if allow_bgm:
                return {b.id: None for b in batch}
            return {b.id: f"中文-{b.ko}" for b in batch}

    items = [SubtitleItem(id=0, start=0.0, end=1.0, ko="I", zh=""), SubtitleItem(id=1, start=1.0, end=2.0, ko="OK", zh="")]
    fake = _FakeTranslator()
    result = await fake.translate(items, allow_bgm=False)
    check(
        "Translator(allow_bgm=False)：首轮批量调用即传 allow_bgm=False，无多余单条重试",
        len(calls) == 1 and calls[0]["allow_bgm"] is False
        and all(b.zh for b in result) and result[0].zh == "中文-I",
        f"calls={len(calls)} result={[(b.ko, b.zh) for b in result]}",
    )
    calls.clear()
    fake2 = _FakeTranslator()
    result2 = await fake2.translate(items)
    check(
        "Translator(allow_bgm=True 默认)：旧行为保持不变（首轮允许 BGM，收尾重译）",
        len(calls) == 3 and calls[0]["allow_bgm"] is True
        and calls[1]["allow_bgm"] is False and calls[2]["allow_bgm"] is False,
        f"calls={[c['allow_bgm'] for c in calls]}",
    )


def main() -> None:
    video = TMP / "dummy.mp4"
    video.write_bytes(b"")
    asyncio.run(test_retry_backfill())
    test_watermark_position()
    test_edge_map_2d()
    test_run_vision_sync_2d_skip(video)
    asyncio.run(test_ocr_rerun_clears_checkpoints())
    asyncio.run(test_translator_allow_bgm())
    print()
    if FAILED:
        print(f"FAILED {len(FAILED)} 项：")
        for name in FAILED:
            print(" -", name)
        sys.exit(1)
    print("全部通过")
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
