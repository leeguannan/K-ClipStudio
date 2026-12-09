"""ASR 纯函数冒烟测试（不依赖 mlx_whisper、不联网）。

覆盖 whisper 后处理链的四类关键行为：
1. 段级幻觉过滤：no_speech_prob / avg_logprob 异常且片段短或不含源语种文字 → 丢弃；
   孤立的短外文词（如片头 BGM 幻听出的 "Truck"）同样丢弃，
   但中韩英混杂句（"SNL 코리아"）必须保留；
2. id 编号严格从 0 连续递增（过滤掉空段/幻觉段后不跳号）；
3. 防"碎尾巴"弹性断句：3.3s 正句 + 0.3s 句尾词（gap < 0.25s）在
   4.4s 软上限内保持连贯，不拆出 0.3s 的孤立碎片字幕。
4. 日语（``ja`` / ``auto``）支持：日文假名 / 汉字片段不被"不含韩文"的幻觉规则
   误删，且拼成紧凑无多余空格的 "今日はいい天気ですね"；片头纯英文短幻觉
   "Thank you" 依然被过滤。

运行方式：
    cd backend && .venv/bin/python smoke_asr.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.workers.asr import (  # noqa: E402
    MAX_SEGMENT_SECONDS,
    MIN_SEGMENT_SECONDS,
    SOFT_MAX_SEGMENT_SECONDS,
    build_subtitles,
)

FAILED: list[str] = []


def check(condition: bool, message: str) -> None:
    if condition:
        print(f"  ok   {message}")
    else:
        print(f"  FAIL {message}")
        FAILED.append(message)


def _seg(
    start: float,
    end: float,
    text: str,
    words: list[tuple[str, float, float]] | None = None,
    **extra: object,
) -> dict:
    seg: dict = {"start": start, "end": end, "text": text}
    if words is not None:
        seg["words"] = [{"word": w, "start": s, "end": e} for w, s, e in words]
    seg.update(extra)
    return seg


def _has(items: list, needle: str) -> bool:
    """子串命中（一条字幕可能由多个词拼成，不能用列表精确匹配）。"""
    return any(needle in item.ko for item in items)


def check_hallucination_filtering() -> None:
    print("check_hallucination_filtering")
    long_ko = "오늘도신나게시작하겠습니다모두함께즐거운시간보내요"
    raw = {
        "segments": [
            # 片头 BGM 被幻听成的纯英文碎片
            _seg(0.0, 0.4, "Truck", [("Truck", 0.0, 0.4)]),
            # 静音段：no_speech_prob 很高
            _seg(0.5, 1.2, "...", [("...", 0.5, 1.2)], no_speech_prob=0.85),
            # 正常韩语
            _seg(1.4, 2.4, "안녕하세요", [("안녕하세요", 1.4, 2.4)]),
            # 中韩英混杂，必须保留
            _seg(2.6, 3.4, "SNL 코리아", [("SNL", 2.6, 2.8), ("코리아", 2.8, 3.4)]),
            # 低置信度且不含韩文 → 丢弃
            _seg(3.6, 4.0, "MBC", [("MBC", 3.6, 4.0)], avg_logprob=-1.6),
            # 低置信度但含韩文且足够长 → 保留（不能只看置信度）
            _seg(
                4.2,
                5.4,
                long_ko,
                [("오늘도", 4.2, 4.5), ("신나게", 4.5, 4.8),
                 ("시작하겠습니다", 4.8, 5.1), ("모두함께", 5.1, 5.2),
                 ("즐거운", 5.2, 5.3), ("시간보내요", 5.3, 5.4)],
                avg_logprob=-1.6,
            ),
        ]
    }
    items = build_subtitles(raw)

    check(not _has(items, "Truck"), "片头英文幻觉 'Truck' 被过滤")
    check(not _has(items, "MBC"), "低置信度外文片段 'MBC' 被过滤")
    check(_has(items, "안녕하세요"), "正常韩语句子被保留")
    check(_has(items, "SNL 코리아"), "中韩英混杂句 'SNL 코리아' 被保留")
    check(_has(items, "오늘도"), "含韩文的长句即使 avg_logprob 低也被保留")
    check(
        [item.id for item in items] == list(range(len(items))),
        "过滤后 id 仍从 0 严格连续递增",
    )
    check(
        all(item.end > item.start for item in items),
        "所有条目满足 end > start",
    )


def check_soft_tail_keeping() -> None:
    print("check_soft_tail_keeping")
    # 3.3s 正句 + 0.3s 句尾词，词间 gap < 0.25s：应保持连贯
    words = [
        ("오늘", 0.0, 0.4),
        ("우리가", 0.4, 0.9),
        ("여기서", 0.9, 1.4),
        ("시작하는", 1.4, 2.0),
        ("이야기", 2.0, 2.5),
        ("정말", 2.5, 2.9),
        ("귀엽다", 2.9, 3.3),
        ("없어요?", 3.3, 3.6),
    ]
    raw = {
        "segments": [
            _seg(0.0, 3.6, " ".join(w for w, _, _ in words), words),
        ]
    }
    items = build_subtitles(raw)

    check(len(items) == 1, f"3.3s+0.3s 同句保持为一条字幕（实际 {len(items)} 条）")
    if items:
        dur = items[0].end - items[0].start
        check(
            dur <= SOFT_MAX_SEGMENT_SECONDS + 1e-6,
            f"合并后时长 {dur:.3f}s 不超过软上限 {SOFT_MAX_SEGMENT_SECONDS}s",
        )
        check(_has(items, "없어요?"), "句尾词 '없어요?' 仍在本条字幕内")
        check(
            not any(item.end - item.start < MIN_SEGMENT_SECONDS for item in items),
            "没有残留 < 0.7s 的碎片字幕",
        )


def check_split_on_pause() -> None:
    print("check_split_on_pause")
    # 两句之间有 0.9s 停顿 → 必须正常断成两条
    raw = {
        "segments": [
            _seg(0.0, 1.2, "안녕 하세요",
                 [("안녕", 0.0, 0.5), ("하세요", 0.5, 1.2)]),
            _seg(2.1, 2.9, "반갑습니다", [("반갑습니다", 2.1, 2.9)]),
        ]
    }
    items = build_subtitles(raw)
    check(len(items) == 2, f"0.9s 自然停顿切成两条（实际 {len(items)} 条）")
    check(
        all(item.end - item.start <= MAX_SEGMENT_SECONDS + 1e-6 for item in items),
        "每条时长不超过常规上限 3.5s",
    )


def check_missing_fields_compat() -> None:
    print("check_missing_fields_compat")
    # 旧测试夹具：只有 start/end/text/words，没有 no_speech_prob / avg_logprob
    raw = {
        "segments": [
            _seg(0.0, 0.4, "Truck", [("Truck", 0.0, 0.4)]),
            _seg(1.0, 2.0, "안녕하세요", [("안녕하세요", 1.0, 2.0)]),
        ]
    }
    items = build_subtitles(raw)
    check(_has(items, "안녕하세요"), "缺少置信度字段时不误删正常韩语句")
    check(not _has(items, "Truck"), "缺少置信度字段时孤立外文词仍按独立规则过滤")
    check(
        [item.id for item in items] == list(range(len(items))),
        "缺少置信度字段时 id 依然连续",
    )


def check_japanese_kana_survives_hallucination_filter() -> None:
    """日语片段不被"不含韩文"的幻觉规则误删，且紧凑拼接。"""
    print("check_japanese_kana_survives_hallucination_filter")
    raw = {
        "segments": [
            # 片头纯英文短幻觉（无源语种文字）→ 必须过滤
            _seg(0.0, 0.4, "Thank you", [("Thank you", 0.0, 0.4)], no_speech_prob=0.9),
            # 日文假名 + 汉字台词 → 必须保留
            _seg(
                1.0,
                2.0,
                "今日はいい天気ですね",
                [("今日は", 1.0, 1.3), ("いい天気ですね", 1.3, 2.0)],
            ),
        ]
    }
    items = build_subtitles(raw, language="ja")

    check(not _has(items, "Thank you"), "片头英文幻觉 'Thank you' 被过滤")
    check(len(items) == 1, f"日语句子保留为 1 条字幕（实际 {len(items)} 条）")
    if items:
        check(
            items[0].ko == "今日はいい天気ですね",
            f"日文紧凑拼接无多余空格（实际: {items[0].ko!r}）",
        )
    check(
        [item.id for item in items] == list(range(len(items))),
        "日语过滤后 id 仍从 0 严格连续递增",
    )


def check_japanese_auto_language_composition() -> None:
    """``auto`` 语种下，含假名的片段同样走紧凑拼接。"""
    print("check_japanese_auto_language_composition")
    raw = {
        "segments": [
            _seg(
                0.0,
                1.2,
                "今日はいい天気ですね",
                [("今日は", 0.0, 0.4), ("いい天気ですね", 0.4, 1.2)],
            ),
        ]
    }
    items = build_subtitles(raw, language="auto")
    check(len(items) == 1, f"auto 语种下日语句子保留（实际 {len(items)} 条）")
    if items:
        check(
            items[0].ko == "今日はいい天気ですね",
            f"auto 语种下日文紧凑拼接（实际: {items[0].ko!r}）",
        )


def check_japanese_keeps_ascii_spacing() -> None:
    """日语拼接只在两侧都是 ASCII 字母数字时保留空格。"""
    print("check_japanese_keeps_ascii_spacing")
    raw = {
        "segments": [
            # 纯 ASCII 词块 → 仍保留词间空格
            _seg(0.0, 1.0, "Hello world", [("Hello", 0.0, 0.4), ("world", 0.4, 1.0)]),
            # 日文字符与 ASCII 相邻 → 不插空格
            _seg(
                1.8,
                2.6,
                "今日はHello",
                [("今日は", 1.8, 2.2), ("Hello", 2.2, 2.6)],
            ),
        ]
    }
    items = build_subtitles(raw, language="ja")
    texts = [item.ko for item in items]
    check("Hello world" in texts, f"纯 ASCII 词块保留空格（实际: {texts}）")
    check("今日はHello" in texts, f"日文与 ASCII 相邻不插空格（实际: {texts}）")


def check_korean_still_space_separated() -> None:
    """韩语保持原有的空格分词习惯（回归护栏）。"""
    print("check_korean_still_space_separated")
    raw = {
        "segments": [
            _seg(0.0, 1.0, "안녕 하세요", [("안녕", 0.0, 0.4), ("하세요", 0.4, 1.0)]),
        ]
    }
    items = build_subtitles(raw, language="ko")
    check(
        bool(items) and items[0].ko == "안녕 하세요",
        f"韩语仍按空格分词（实际: {[i.ko for i in items]}）",
    )


def main() -> int:
    print("ASR SMOKE (纯函数, 无 mlx_whisper / 无网络)")
    check_hallucination_filtering()
    check_soft_tail_keeping()
    check_split_on_pause()
    check_missing_fields_compat()
    check_japanese_kana_survives_hallucination_filter()
    check_japanese_auto_language_composition()
    check_japanese_keeps_ascii_spacing()
    check_korean_still_space_separated()
    if FAILED:
        print(f"\nASR SMOKE FAILED ({len(FAILED)})")
        for item in FAILED:
            print(f"  - {item}")
        return 1
    print("\nASR SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
