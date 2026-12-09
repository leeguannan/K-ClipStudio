"""ASS 字幕编译器纯函数冒烟测试（无 ffmpeg / 无网络 / 不落盘到项目目录）。

覆盖四条关键行为：
1. 纯中文字幕（人工新增的片名 / 花字说明，``ko`` 为空）不生成尾部带 ``\\N`` 的
   文本，避免成片底部多撑出一行空白高度；
2. 历史旧值 ``"bilingual_zh_ko"`` 传入 ``SubtitleStyleConfig`` 会被归一化为
   ``"zh_only"``（旧配方 JSON 不反序列化报错），成片仍然只烧录中文单行；
3. 标准条目（``ko`` 有原片原文、``zh`` 有译文）同样只输出中文单行，不再拼
   第二行小字号外文；
4. 渲染前按时间排序：调用方传入乱序列表时，生成的 ``Dialogue:`` 行仍按时间正序。

运行方式：
    cd backend && .venv/bin/python smoke_ass.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.schemas import SubtitleItem, SubtitleStyleConfig  # noqa: E402
from app.workers.ass_builder import ASSBuilder  # noqa: E402

FAILED: list[str] = []


def check(condition: bool, message: str) -> None:
    if condition:
        print(f"  ok   {message}")
    else:
        print(f"  FAIL {message}")
        FAILED.append(message)


def _dialogue_lines(ass_text: str) -> list[str]:
    return [
        line for line in ass_text.splitlines() if line.startswith("Dialogue:")
    ]


def _ass_seconds(timecode: str) -> float:
    """把 ASS 时间码 ``H:MM:SS.cc`` 换算成秒（小时位不补零，不能按字符串比大小）。"""
    hours, minutes, seconds = timecode.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _build(items: list[SubtitleItem], mode: str | None = None) -> str:
    """在临时目录里编译一次 .ass，返回文件正文。

    ``mode=None`` 走 ``SubtitleStyleConfig()`` 默认值；显式传 ``mode`` 用于验证
    历史旧值的归一化行为。
    """
    style = (
        SubtitleStyleConfig(font_size=52)
        if mode is None
        else SubtitleStyleConfig(mode=mode, font_size=52)
    )
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "subs.ass"
        ASSBuilder().build(items, style, "portrait_1080p", out)
        # utf-8-sig 会在正文前加 BOM，读回来时去掉便于断言。
        return out.read_text(encoding="utf-8-sig")


def check_zh_only_entry_has_no_line_break() -> None:
    print("check_zh_only_entry_has_no_line_break")
    items = [
        SubtitleItem(id=0, start=8.0, end=13.0, ko="", zh="【片名】健身房的有罪之人"),
    ]
    ass = _build(items)
    dialogues = _dialogue_lines(ass)
    check(len(dialogues) == 1, f"纯中文字幕生成 1 条事件（实际 {len(dialogues)} 条）")
    if not dialogues:
        return
    text = dialogues[0].split(",", 9)[-1]
    check(
        "\\N" not in text,
        f"纯中文字幕不含 \\N（实际: {text!r}）",
    )
    check(
        "健身房的有罪之人" in text,
        "纯中文字幕正文为中文片名",
    )


def check_legacy_bilingual_mode_normalized() -> None:
    """旧配方里的 ``"bilingual_zh_ko"`` 必须被归一化，且成片只出中文单行。"""
    print("check_legacy_bilingual_mode_normalized")
    style = SubtitleStyleConfig(mode="bilingual_zh_ko", font_size=52)
    check(style.mode == "zh_only", f"旧 mode 归一化为 zh_only（实际 {style.mode!r}）")
    # 空值 / 未知值同样收敛，不能让整份历史配方反序列化报错。
    check(SubtitleStyleConfig(mode="").mode == "zh_only", "空 mode 归一化为 zh_only")
    check(SubtitleStyleConfig(mode="xx_unknown").mode == "zh_only", "未知 mode 归一化为 zh_only")

    items = [
        SubtitleItem(id=0, start=1.0, end=3.0, ko="현장검증", zh="现场验证"),
    ]
    ass = _build(items, mode="bilingual_zh_ko")
    dialogues = _dialogue_lines(ass)
    check(len(dialogues) == 1, f"旧 mode 生成 1 条事件（实际 {len(dialogues)} 条）")
    if not dialogues:
        return
    text = dialogues[0].split(",", 9)[-1]
    check("\\N" not in text, f"旧 mode 仍为单行输出（实际: {text!r}）")
    check("现场验证" in text, "旧 mode 正文为中文译文")
    check("현장검증" not in text, f"旧 mode 正文不含原片原文（实际: {text!r}）")


def check_entry_with_source_text_keeps_single_zh_line() -> None:
    """有原文也有译文的条目：只排中文一行，不再拼小字号外文第二行。"""
    print("check_entry_with_source_text_keeps_single_zh_line")
    items = [
        SubtitleItem(id=0, start=1.0, end=3.0, ko="현장검증", zh="现场验证"),
    ]
    ass = _build(items)
    dialogues = _dialogue_lines(ass)
    check(len(dialogues) == 1, f"标准条目生成 1 条事件（实际 {len(dialogues)} 条）")
    if not dialogues:
        return
    text = dialogues[0].split(",", 9)[-1]
    check(
        "\\N" not in text and "\\fs" not in text,
        f"标准条目不含两行结构（实际: {text!r}）",
    )
    check("现场验证" in text, "标准条目正文为中文译文")
    check("현장검증" not in text, f"标准条目正文不含原片原文（实际: {text!r}）")


def check_dialogue_sorted_by_time() -> None:
    print("check_dialogue_sorted_by_time")
    items = [
        SubtitleItem(id=2, start=20.0, end=23.0, ko="셋", zh="三"),
        SubtitleItem(id=0, start=1.0, end=3.0, ko="하나", zh="一"),
        SubtitleItem(id=1, start=8.0, end=13.0, ko="둘", zh="二"),
    ]
    ass = _build(items)
    dialogues = _dialogue_lines(ass)
    check(len(dialogues) == 3, f"3 条字幕生成 3 条事件（实际 {len(dialogues)} 条）")
    if len(dialogues) != 3:
        return
    starts = [line.split(",")[1] for line in dialogues]
    seconds = [_ass_seconds(start) for start in starts]
    check(
        seconds == sorted(seconds),
        f"Dialogue 按时间正序输出（实际: {starts}）",
    )
    check(
        seconds[0] == 1.0,
        f"第一条为最早起点 1.0s（实际: {starts[0]}）",
    )
    # 调用方传入的列表不得被就地排序（副作用会污染上游草稿）。
    check(
        [item.id for item in items] == [2, 0, 1],
        "调用方传入的列表未被就地修改",
    )


def check_zh_only_mode_unaffected() -> None:
    print("check_zh_only_mode_unaffected")
    items = [
        SubtitleItem(id=0, start=1.0, end=3.0, ko="현장검증", zh="现场验证"),
        SubtitleItem(id=1, start=4.0, end=6.0, ko="", zh="【花字】欢迎回来"),
    ]
    ass = _build(items, mode="zh_only")
    dialogues = _dialogue_lines(ass)
    check(len(dialogues) == 2, f"zh_only 生成 2 条事件（实际 {len(dialogues)} 条）")
    if len(dialogues) != 2:
        return
    for line in dialogues:
        text = line.split(",", 9)[-1]
        check("\\N" not in text, f"zh_only 单行输出不含 \\N（实际: {text!r}）")


def check_missing_translation_falls_back_to_source() -> None:
    """译文缺失时防御性回退原片原文，且仍然只排一行。"""
    print("check_missing_translation_falls_back_to_source")
    items = [
        SubtitleItem(id=0, start=1.0, end=3.0, ko="현장검증", zh=""),
    ]
    ass = _build(items)
    dialogues = _dialogue_lines(ass)
    check(len(dialogues) == 1, f"缺译文生成 1 条事件（实际 {len(dialogues)} 条）")
    if not dialogues:
        return
    text = dialogues[0].split(",", 9)[-1]
    check("\\N" not in text, f"缺译文回退仍是单行（实际: {text!r}）")
    check("현장검증" in text, f"缺译文回退到原片原文（实际: {text!r}）")


def main() -> int:
    print("ASS SMOKE (纯函数, 无 ffmpeg / 无网络)")
    check_zh_only_entry_has_no_line_break()
    check_legacy_bilingual_mode_normalized()
    check_entry_with_source_text_keeps_single_zh_line()
    check_dialogue_sorted_by_time()
    check_zh_only_mode_unaffected()
    check_missing_translation_falls_back_to_source()
    if FAILED:
        print(f"\nASS SMOKE FAILED ({len(FAILED)})")
        for item in FAILED:
            print(f"  - {item}")
        return 1
    print("\nASS SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
