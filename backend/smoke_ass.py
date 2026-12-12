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

import math
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.schemas import SubtitleItem, SubtitleStyleConfig  # noqa: E402
from app.workers import ass_builder as ass_builder_mod  # noqa: E402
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


def _build_texts(
    items: list[SubtitleItem],
    style: SubtitleStyleConfig,
    preset: str = "portrait_1080p",
) -> tuple[str, list[str]]:
    """按给定样式编译一次，返回 ``(完整正文, 每条 Dialogue 的 Text 字段)``。"""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "subs.ass"
        ASSBuilder().build(items, style, preset, out)
        ass = out.read_text(encoding="utf-8-sig")
    texts = [line.split(",", 9)[-1] for line in _dialogue_lines(ass)]
    return ass, texts


def _style_fields(ass_text: str) -> dict[str, str]:
    """把 ``Style:`` 行解析成 ``{Format 字段名: 值}``。

    直接按 header 里的 ``Format:`` 行取字段名，避免在断言里写死下标——
    字段顺序一旦调整，这里的断言会立刻失效而不是静默误判。
    """
    format_line = next(
        line for line in ass_text.splitlines() if line.startswith("Format: Name,")
    )
    names = [name.strip() for name in format_line.split(":", 1)[1].split(",")]
    style_line = next(
        line for line in ass_text.splitlines() if line.startswith("Style: ")
    )
    values = [value.strip() for value in style_line.split(":", 1)[1].split(",")]
    return dict(zip(names, values))


def _strip_override(text: str) -> tuple[int | None, str]:
    """剥离散条字幕开头的 ``{\\fsN}``，返回 ``(override 字号 or None, 正文)``。

    v3.4 起，只有发生字号下调的条目才会带这个行内 override；短句必须是零标签。
    """
    match = re.match(r"^\{\\fs(\d+)\}", text)
    if not match:
        return None, text
    return int(match.group(1)), text[match.end() :]


def _rows_within_safe_width(
    text: str, style: SubtitleStyleConfig, preset: str = "portrait_1080p"
) -> tuple[bool, list[float], float]:
    """校验一条 Dialogue 的每一行估算宽度都不超过该字号下的安全宽度。

    估算函数直接复用 :mod:`app.workers.ass_builder` 里渲染时实际使用的同一个
    宽度模型——不是另写一份近似公式，否则断言通过也证明不了成片不溢出。
    """
    width, _height = ass_builder_mod._RESOLUTION_PRESET[preset]  # noqa: SLF001
    override_font_size, body = _strip_override(text)
    eff_font_size = override_font_size or style.font_size
    # 安全宽度必须按**实际字号**重算：色块内边距与描边宽度随字号等比缩放，
    # 用目标字号算出的边距去判下调后的字号会判得过宽。
    safe_width = ASSBuilder()._layout(style, width, eff_font_size)[2]
    rows = body.split("\\N")
    widths = [
        ass_builder_mod._text_width(row, eff_font_size) for row in rows
    ]
    return all(w <= safe_width for w in widths), widths, safe_width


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


def check_large_font_wraps_without_overflow() -> None:
    """v3.4 铁律：竖屏 110 号字的长句必须折行、每行不溢出、``MT`` 不被劈开。"""
    print("check_large_font_wraps_without_overflow")
    body = "三年才搞一次MT，老子期待半天，结果就这？"
    style = SubtitleStyleConfig(font_size=110)
    ass, texts = _build_texts(
        [SubtitleItem(id=0, start=1.0, end=3.0, ko="", zh=body)], style
    )
    check(len(texts) == 1, f"长句生成 1 条事件（实际 {len(texts)} 条）")
    if not texts:
        return
    text = texts[0]
    _font_size, plain = _strip_override(text)
    rows = plain.split("\\N")
    check("\\N" in plain, f"110 号字长句必须折行（实际: {text!r}）")
    check(len(rows) >= 2, f"折行后至少 2 行（实际 {len(rows)} 行）")
    check(
        all("MT" in row for row in rows if "M" in row or "T" in row),
        f"英文缩写 MT 未被劈开（实际: {rows!r}）",
    )
    ok, widths, safe = _rows_within_safe_width(text, style)
    check(
        ok,
        f"每行估算宽度均不超过安全宽度 {safe:.0f}px（实际: "
        f"{[round(w) for w in widths]}）",
    )
    # 折行不得把禁排标点甩到行首（「，」出现在行首是明显的排版事故）。
    bad_start = [row for row in rows[1:] if row and row[0] in "，。！？、；：,.!?"]
    check(not bad_start, f"无行首标点（实际: {bad_start!r}）")


def check_large_font_shrinks_instead_of_overflowing() -> None:
    """极端长句 + 大字号：允许下调字号，但绝不允许溢出画面。"""
    print("check_large_font_shrinks_instead_of_overflowing")
    body = (
        "我跟你说这个人真的特别搞笑，他三年才搞一次MT，老子期待半天，"
        "结果就这？全场都笑翻了，主持人直接问他要不要再来一次！"
    )
    style = SubtitleStyleConfig(font_size=120)
    ass, texts = _build_texts(
        [SubtitleItem(id=0, start=1.0, end=3.0, ko="", zh=body)], style
    )
    if not texts:
        check("生成 1 条事件", False, "没有 Dialogue")
        return
    text = texts[0]
    override_font_size, plain = _strip_override(text)
    rows = plain.split("\\N")
    eff_font_size = override_font_size or style.font_size
    width, _height = ass_builder_mod._RESOLUTION_PRESET["portrait_1080p"]
    safe_width = ASSBuilder()._layout(style, width, eff_font_size)[2]
    check(
        override_font_size is None or override_font_size < style.font_size,
        f"若带了 \\fs override 则必小于目标字号 {style.font_size}"
        f"（实际: {override_font_size}）",
    )
    # 行数上限口径：每行安全宽度下装得下的**理论最少行数**再加 1 行容差。
    # 这条断言真正要防的是「折行算法浪费行数」（比如把小句强行拆散），
    # 而不是要求 51 个字塞进 3 行——那是宽度约束下做不到的。
    total_width = ass_builder_mod._text_width(plain, eff_font_size)
    min_lines = max(1, math.ceil(total_width / safe_width))
    check(
        len(rows) <= min_lines + 1,
        f"折行行数不浪费（实际 {len(rows)} 行，理论最少 {min_lines} 行）",
    )
    ok, widths, safe = _rows_within_safe_width(text, style)
    check(
        ok,
        f"极端长句每行仍不超安全宽度 {safe:.0f}px（实际: "
        f"{[round(w) for w in widths]}）",
    )
    # 全字号区间扫描：20~120 任意字号都不许出现溢出。
    overflow: list[str] = []
    for font_size in range(20, 121, 4):
        sampled = SubtitleStyleConfig(font_size=font_size)
        _ass, sampled_texts = _build_texts(
            [SubtitleItem(id=0, start=1.0, end=3.0, ko="", zh=body)], sampled
        )
        for sampled_text in sampled_texts:
            passed, sampled_widths, sampled_safe = _rows_within_safe_width(
                sampled_text, sampled
            )
            if not passed:
                overflow.append(
                    f"fs={font_size} widths={[round(w) for w in sampled_widths]} "
                    f"safe={sampled_safe:.0f} text={sampled_text!r}"
                )
    check(not overflow, f"20~120 全字号区间无溢出（违规: {overflow[:3]}）")


def check_background_box_style_fields() -> None:
    """v3.4 铁律：默认色块模式输出 BorderStyle=3 / Bold=-1 / 正确的 alpha。"""
    print("check_background_box_style_fields")
    style = SubtitleStyleConfig()
    ass, _texts = _build_texts(
        [SubtitleItem(id=0, start=1.0, end=3.0, ko="", zh="现场验证")], style
    )
    fields = _style_fields(ass)

    check("WrapStyle: 1" in ass, "头文件 WrapStyle 为 1（行尾自动折行兜底）")
    check(
        "WrapStyle: 0" not in ass,
        "头文件不再是 WrapStyle: 0（会被中文断行规则接管）",
    )
    check(fields.get("BorderStyle") == "3", f"默认启用色块 → BorderStyle=3（实际 {fields.get('BorderStyle')}）")
    check(fields.get("Bold") == "-1", f"默认加粗 → Bold=-1（实际 {fields.get('Bold')}）")
    check(fields.get("Shadow") == "0", f"色块模式 Shadow 必须为 0（实际 {fields.get('Shadow')}）")
    # 0.72 不透明度 → alpha = round((1-0.72)*255) = 71 = 0x47。
    check(
        fields.get("OutlineColour") == "&H47000000",
        f"底色块 0.72 不透明度 → OutlineColour &H47000000（实际 {fields.get('OutlineColour')}）",
    )
    check(
        fields.get("BackColour") == fields.get("OutlineColour"),
        f"BackColour 与 OutlineColour 同色以兼容老渲染器"
        f"（实际 {fields.get('BackColour')}）",
    )
    # 色块内边距：max(8, round(52 * 0.16)) = 8。
    check(
        fields.get("Outline") == "8",
        f"色块内边距 Outline=max(8, 52*0.16)=8（实际 {fields.get('Outline')}）",
    )
    # 安全左右边距：max(40, round(1080 * 0.05)) = 54。
    check(
        fields.get("MarginL") == "54" and fields.get("MarginR") == "54",
        f"竖屏安全左右边距至少 54px（实际 {fields.get('MarginL')}/"
        f"{fields.get('MarginR')}）",
    )


def check_bold_and_bg_toggles() -> None:
    """Bold 开关与色块开关必须如实映射到 Style 字段。"""
    print("check_bold_and_bg_toggles")
    items = [SubtitleItem(id=0, start=1.0, end=3.0, ko="", zh="现场验证")]

    no_bold, _ = _build_texts(items, SubtitleStyleConfig(bold=False))
    check(
        _style_fields(no_bold).get("Bold") == "0",
        f"bold=False → Bold=0（实际 {_style_fields(no_bold).get('Bold')}）",
    )

    custom_color, _ = _build_texts(
        items, SubtitleStyleConfig(bg_color="#FF0000", bg_opacity=0.5)
    )
    # 0.5 → alpha = round(0.5*255) = 128 = 0x80；#FF0000 → BBGGRR = 0000FF。
    check(
        _style_fields(custom_color).get("OutlineColour") == "&H800000FF",
        f"自定义底色/透明度 → &H800000FF（实际 "
        f"{_style_fields(custom_color).get('OutlineColour')}）",
    )


def check_outline_mode_scales_with_font_size() -> None:
    """关闭色块时必须回到 BorderStyle=1，描边宽度随字号等比放大。"""
    print("check_outline_mode_scales_with_font_size")
    items = [SubtitleItem(id=0, start=1.0, end=3.0, ko="", zh="现场验证")]

    small, _ = _build_texts(items, SubtitleStyleConfig(bg_enabled=False, font_size=52))
    large, _ = _build_texts(items, SubtitleStyleConfig(bg_enabled=False, font_size=110))
    small_fields = _style_fields(small)
    large_fields = _style_fields(large)

    check(
        small_fields.get("BorderStyle") == "1",
        f"bg_enabled=False → BorderStyle=1（实际 {small_fields.get('BorderStyle')}）",
    )
    check(
        small_fields.get("BackColour") == "&H66000000",
        f"描边模式投影色为半透明黑（实际 {small_fields.get('BackColour')}）",
    )
    check(
        int(large_fields["Outline"]) > int(small_fields["Outline"]),
        f"描边宽度随字号放大（52号={small_fields['Outline']} → "
        f"110号={large_fields['Outline']}）",
    )
    check(
        len(small.splitlines()) > 0 and "WrapStyle: 1" in small,
        "描边模式同样使用 WrapStyle: 1",
    )


def check_short_sentence_keeps_zero_override() -> None:
    """短句必须零 override 标签、零 \\N——成片大多数条目都是这个形态。"""
    print("check_short_sentence_keeps_zero_override")
    for preset in ("portrait_1080p", "landscape_1080p"):
        items = [SubtitleItem(id=0, start=1.0, end=3.0, ko="현장검증", zh="现场验证")]
        _ass, texts = _build_texts(items, SubtitleStyleConfig(), preset)
        text = texts[0]
        check(
            "\\N" not in text and "\\fs" not in text,
            f"{preset} 短句无折行无 override（实际: {text!r}）",
        )


def main() -> int:
    print("ASS SMOKE (纯函数, 无 ffmpeg / 无网络)")
    check_zh_only_entry_has_no_line_break()
    check_legacy_bilingual_mode_normalized()
    check_entry_with_source_text_keeps_single_zh_line()
    check_dialogue_sorted_by_time()
    check_zh_only_mode_unaffected()
    check_missing_translation_falls_back_to_source()
    # ---- v3.4 -----------------------------------------------------------
    check_large_font_wraps_without_overflow()
    check_large_font_shrinks_instead_of_overflowing()
    check_background_box_style_fields()
    check_bold_and_bg_toggles()
    check_outline_mode_scales_with_font_size()
    check_short_sentence_keeps_zero_override()
    if FAILED:
        print(f"\nASS SMOKE FAILED ({len(FAILED)})")
        for item in FAILED:
            print(f"  - {item}")
        return 1
    print("\nASS SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
