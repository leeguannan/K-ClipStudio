"""ASS 字幕样式编译器（渲染阶段前置产物，供 ffmpeg libass 烧录）。

消费冻结的 :class:`~app.schemas.SubtitleItem` 列表与
:class:`~app.schemas.SubtitleStyleConfig`，按目标画幅（竖屏 1080x1920 /
横屏 1920x1080）生成标准 Advanced SubStation Alpha v4+ 文件。

关键坑点——ASS 颜色字节序：
    网页十六进制为 ``#RRGGBB``，而 ASS 颜色为 ``&HAABBGGRR``（Alpha +
    Blue/Green/Red），必须反转 RGB 三字节顺序，例如纯红 ``#FF0000`` 在 ASS
    中是 ``&H000000FF``。:func:`hex_to_ass_color` 集中处理该转换并校验输入。

纯中文烧录（v3.0 起）：
    成片字幕**只排一行中文**：译文优先，译文缺失时防御性回退原片原文。
    v2.x 的「中 + 外」双语对照（同一 Dialogue 内用硬换行 ``\\N`` 排两行、
    外文行用行内 override ``{\\fs<小字号>}`` 缩小）已整体退役。

防溢出折行与底色块（v3.4 起）：
    libass 的 ``WrapStyle: 1`` 只是在行尾兜底折行，它按字形还是按字节断行、
    断在哪儿都不受控，大字号下经常把 ``MT`` 这类英文缩写劈成两半。v3.4 改为
    **在 :class:`ASSBuilder` 内部按像素宽度精确折行**：估算每个字符的实际字宽，
    把硬换行 ``\\N`` 插在安全的位置（优先标点之后），超长时按行数上限自动
    下调该条字幕的字号并加行内 ``\\fs`` override。渲染阶段因此**不需要**
    给 ffmpeg 的 ``ass=`` 滤镜传 ``wrap_unicode``（旧版 ffmpeg 不识别该参数
    会直接报错），换行全部在这里用精确 ``\\N`` 解决。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from ..schemas import SubtitleItem, SubtitleStyleConfig

logger = logging.getLogger(__name__)

# 画幅预设 -> (PlayResX, PlayResY)，与 RemixRecipe.output_preset 冻结值对齐。
_RESOLUTION_PRESET: dict[str, tuple[int, int]] = {
    "portrait_1080p": (1080, 1920),
    "landscape_1080p": (1920, 1080),
}

# macOS 自带黑体，谚文由系统字体回退（Apple SD Gothic Neo）承接；
# Linux 部署可改为 Noto Sans CJK SC。
DEFAULT_FONT_NAME = "PingFang SC"
# 已退役：v2.x 双语模式下「外文行字号相对中文主字号的比例」。
# 仅作为 ASSBuilder.__init__ 的 ko_font_scale 默认值保留，兼容旧调用签名，
# 不再参与任何排版计算。
_KO_FONT_SCALE = 0.72
# 左右安全边距，避免竖屏字幕贴边。
_DEFAULT_MARGIN_H = 40
# 描边模式的默认描边宽度 / 阴影深度（v3.4 起改为按字号等比缩放，
# 这两个常量仅作下限兜底与历史注释保留）。
_OUTLINE_WIDTH = 2
_SHADOW_DEPTH = 0
# Alignment=2 为底部居中（numpad 方位）；Encoding=1 为 DEFAULT 字符集。
_ALIGNMENT_BOTTOM_CENTER = 2
_ENCODING_DEFAULT = 1
# BorderStyle=1 为「描边 + 阴影」模式（无整块底框）。
_BORDER_STYLE_OUTLINE = 1
# BorderStyle=3 为「不透明框 + 文字」模式，Outline 字段复用为框内边距。
_BORDER_STYLE_BOX = 3

# ---- v3.4 折行 / 底色块相关比例（全部相对字号，随字号等比缩放） ----------
# 行尾自动折行作为底层兜底；真正的换行由本模块精确插入 ``\N``。
_ASS_WRAP_STYLE_AUTO = 1
# 色块内边距：BorderStyle=3 下 Outline 字段就是背景框的内边距。
_BOX_PAD_RATIO = 0.16
_BOX_PAD_MIN = 8
# 描边模式：描边宽度与阴影深度随字号等比缩放（不再固定 2px / 0px）。
_OUTLINE_RATIO = 0.06
_OUTLINE_MIN = 3
_SHADOW_RATIO = 0.03
_SHADOW_MIN = 1
# 描边模式的背景色：半透明黑，只作柔和投影，不是整块底色。
_OUTLINE_BACK_COLOUR = "&H66000000"
# 实际使用的左右安全边距 = max(margin_h, 画幅宽 * 该比例)：1080 宽至少 54px，
# 1920 宽至少 96px，保证任何画幅下字幕都不贴边。
_MARGIN_H_RATIO = 0.05
# 折行时从安全宽度里额外扣掉的余量，避免宽度估算误差让行尾贴边。
_WRAP_SAFETY_PADDING = 16
# 折行后的行数上限；若降到字号下限仍超出，则放宽到 3 行（每行仍严格不超宽）。
_WRAP_MAX_LINES = 2
_WRAP_FALLBACK_MAX_LINES = 3
# 字号自动下调的步长（像素）与下限（相对目标字号的 0.55，绝对下限 28）。
_SHRINK_STEP = 3
_SHRINK_MIN_RATIO = 0.55
_SHRINK_MIN_ABS = 28
# 字符宽度估算系数（相对字号）：
#   全角（中文 / 韩文 / 日文 / 全角标点）按 1.05（已含粗体留量）；
#   半角窄标点与空格按 0.38；
#   英文字母与数字按 0.62。
_CJK_WIDTH_RATIO = 1.05
_NARROW_WIDTH_RATIO = 0.38
_LATIN_WIDTH_RATIO = 0.62
# 不允许出现在行首的标点（折行时把断点放在这些标点「之后」）。
_NO_LINE_START = "，。！？、；：）》」,.!?;:)]}%"
# 可以作为断点的字符集合：断在其后不会把标点甩到下一行行首。
_BREAK_AFTER = "，。！？、；：）》」,.!?;: )]}%"
# 连续 ASCII 字母数字（含紧跟的百分号）作为一个不可拆断的整体，如 MT / SNL / 100%。
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9]+%?")

_ASS_HEADER_TEMPLATE = """[Script Info]
; 由 K-ClipStudio ass_builder 自动生成
Title: K-ClipStudio Subtitles
ScriptType: v4.00+
WrapStyle: {wrap_style}
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709
PlayResX: {width}
PlayResY: {height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


class AssBuilderError(RuntimeError):
    """ASS 编译阶段的统一异常类型。"""


def hex_to_ass_color(hex_color: str, alpha: int = 0) -> str:
    """把网页 ``#RRGGBB`` 转换为 ASS 的 ``&HAABBGGRR``。

    ``alpha`` 取值 0~255，**0 表示完全不透明、255 表示完全透明**（与 ASS 的
    Alpha 语义一致）。不传 ``alpha`` 时输出 ``&H00...``，与 v3.3 及更早版本的
    调用结果逐字节一致，历史调用方无需改动。

    兼容带不带 ``#`` 前缀与大小写；非法长度或非十六进制输入抛 AssBuilderError。
    """
    raw = hex_color.strip().lstrip("#")
    if len(raw) != 6:
        raise AssBuilderError(f"颜色必须是 #RRGGBB 六位十六进制，收到: {hex_color!r}")
    try:
        r = int(raw[0:2], 16)
        g = int(raw[2:4], 16)
        b = int(raw[4:6], 16)
    except ValueError as exc:
        raise AssBuilderError(f"颜色含非十六进制字符: {hex_color!r}") from exc
    alpha_byte = max(0, min(255, int(alpha)))
    # 字节序反转：RRGGBB -> BBGGRR。
    return f"&H{alpha_byte:02X}{b:02X}{g:02X}{r:02X}"


def opacity_to_ass_alpha(opacity: float) -> int:
    """把 CSS 语义的不透明度（0~1，1=完全不透明）换算成 ASS 的 alpha（0~255）。

    **两者语义相反**：CSS 的 1.0 对应 ASS 的 0（不透明），CSS 的 0.0 对应
    ASS 的 255（全透明）。先把入参夹到 [0, 1] 再换算，越界输入不抛错——
    底色块不透明度来自界面滑块，宁可夹取也不要让一次渲染整片失败。
    """
    clamped = max(0.0, min(1.0, float(opacity)))
    return round((1.0 - clamped) * 255)


def format_ass_time(seconds: float) -> str:
    """把秒转换为 ASS 时间 ``H:MM:SS.cc``（厘秒，10ms 精度）。"""
    total_cs = max(0, round(seconds * 100))
    hours, rem = divmod(total_cs, 3_600_00)
    minutes, rem = divmod(rem, 6000)
    secs, centisecs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centisecs:02d}"


def escape_ass_text(text: str) -> str:
    """转义字幕正文：换行统一为 ASS 硬换行，花括号替换以防注入 override tag。"""
    return (
        text.replace("\r\n", "\\N")
        .replace("\n", "\\N")
        .replace("\r", "\\N")
        .replace("{", "(")
        .replace("}", ")")
        .strip()
    )


def _char_width(char: str, font_size: float) -> float:
    """估算单个字符在给定字号下占用的像素宽度。

    系数取自 PingFang SC 粗体的实测均值，刻意留有富余（宁可多折一行，
    也不能让某一行溢出安全宽度）。选择依据见各 ``_*_WIDTH_RATIO`` 常量注释。
    """
    if not char.isascii():
        # 全角：中文 / 韩文 / 日文 / 全角标点。
        return font_size * _CJK_WIDTH_RATIO
    if char.isalnum():
        # 半角英文字母与数字。
        return font_size * _LATIN_WIDTH_RATIO
    # 半角窄标点与空格。
    return font_size * _NARROW_WIDTH_RATIO


def _text_width(text: str, font_size: float) -> float:
    """估算一段文本（不含 ``\\N``）在给定字号下的像素总宽度。"""
    return sum(_char_width(char, font_size) for char in text)


def _split_tokens(segment: str) -> list[str]:
    """把一段文本切成「不可拆断的排版单元」。

    连续的 ASCII 字母数字（``MT`` / ``SNL`` / ``100%``）整体保留，其余逐字符
    切分。这样折行时绝不会把英文缩写劈成两半，也不会在中文句子中间断开单词。
    """
    tokens: list[str] = []
    index = 0
    length = len(segment)
    while index < length:
        match = _ASCII_TOKEN_RE.match(segment, index)
        if match is not None:
            tokens.append(match.group(0))
            index = match.end()
            continue
        tokens.append(segment[index])
        index += 1
    return tokens


def _split_clauses(segment: str) -> list[str]:
    """按标点把一段文本切成「语义小句」，标点留在小句末尾。

    折行优先在小句边界断开——这是「断在标点之后」的落地方式：先按标点切，
    再用小句装行，于是断点天然落在标点后面，下一行不会以标点开头。
    """
    clauses: list[str] = []
    buffer: list[str] = []
    for char in segment:
        buffer.append(char)
        if char in _BREAK_AFTER:
            clauses.append("".join(buffer))
            buffer = []
    if buffer:
        clauses.append("".join(buffer))
    return clauses


def _wrap_by_tokens(segment: str, font_size: float, safe_width: float) -> list[str]:
    """按排版单元贪心折行（小句本身超宽时的兜底手段）。"""
    tokens = _split_tokens(segment)
    if not tokens:
        return [""]

    lines: list[str] = []
    current: list[str] = []
    current_width = 0.0
    for token in tokens:
        token_width = _text_width(token, font_size)
        if current and current_width + token_width > safe_width:
            lines.append("".join(current))
            current = [token]
            current_width = token_width
            continue
        current.append(token)
        current_width += token_width
    if current:
        lines.append("".join(current))
    return lines


def _wrap_segment(segment: str, font_size: float, safe_width: float) -> list[str]:
    """把没有 ``\\N`` 的一段文本折成若干行，每行不超过 ``safe_width``。

    两级策略：先按标点切成小句做贪心装行（断点落在标点后，排版最自然）；
    只有小句本身超宽时才退化为逐排版单元折行。最后统一修正孤行与行首标点。
    """
    clauses = _split_clauses(segment)
    if not clauses:
        return [""]

    lines: list[str] = []
    current: list[str] = []
    current_width = 0.0
    for clause in clauses:
        clause_width = _text_width(clause, font_size)
        if clause_width > safe_width:
            # 小句自己就超宽：先收掉当前行，再把它逐排版单元折开。
            if current:
                lines.append("".join(current))
                current = []
                current_width = 0.0
            sub_lines = _wrap_by_tokens(clause, font_size, safe_width)
            lines.extend(sub_lines[:-1])
            current = [sub_lines[-1]]
            current_width = _text_width(sub_lines[-1], font_size)
            continue
        if current and current_width + clause_width > safe_width:
            lines.append("".join(current))
            current = [clause]
            current_width = clause_width
            continue
        current.append(clause)
        current_width += clause_width
    if current and any(current):
        lines.append("".join(current))

    return _fix_orphan_punctuation(
        [line for line in lines if line], font_size, safe_width
    )


def _fix_orphan_punctuation(
    lines: list[str], font_size: float, safe_width: float
) -> list[str]:
    """修正折行产物：行首禁排标点、末行孤字。

    两条修正都以**宽度不超标**为前提：任何搬移之前先确认接收行不会因此超宽，
    超宽就换下一个策略，全部失败就保持原样——「每行严格不超安全宽度」是硬
    约束，排版美观只能让位于它。

    两个问题的修法不同，都按中文排版惯例来：

    1. **行首禁排标点**（``，`` ``。`` 不能被顶到行首）：优先**从上一行
       搬字下来**，让标点跟着它前面的字一起落到下一行；上一行搬空了或搬
       不动时，退而把标点**上移**到上一行行尾；两者都不行就接受原样。
       只上移不搬字是不够的——上一行通常已经排满，上移必然超宽。
    2. **末行孤字**（最后一行只剩 1 个字，视觉上像被截断）：从上一行**借
       一个字**过来凑成 2 字。这是「搬」而不是「并」：并整行必然让上一行
       超宽，而末行只有 1 个字，加 1 个字的余量几乎总是够的。
    """
    if len(lines) < 2:
        return lines

    # ---- 1. 行首禁排标点 ----
    fixed: list[str] = [lines[0]]
    for line in lines[1:]:
        current = line
        # 最多搬 3 个字，避免把上一行搬空或搬出动线。
        for _attempt in range(3):
            if not current or current[0] not in _NO_LINE_START:
                break
            previous = fixed[-1]
            if len(previous) < 2:
                break
            borrowed = previous[-1]
            candidate = borrowed + current
            if _text_width(candidate, font_size) > safe_width:
                break
            fixed[-1] = previous[:-1]
            current = candidate

        # 搬字失败：退而把标点上移到上一行行尾（宽度允许才动）。
        if current and current[0] in _NO_LINE_START:
            merged = fixed[-1] + current[0]
            if _text_width(merged, font_size) <= safe_width:
                fixed[-1] = merged
                current = current[1:]

        if current:
            fixed.append(current)

    # ---- 2. 末行孤字 ----
    if len(fixed) >= 2 and len(fixed[-1]) == 1:
        previous = fixed[-2]
        if len(previous) >= 2:
            candidate = previous[-1] + fixed[-1]
            if _text_width(candidate, font_size) <= safe_width:
                fixed[-2] = previous[:-1]
                fixed[-1] = candidate
        if len(fixed[-1]) == 1:
            # 借不到字：最后一招是把孤字并回上一行（宽度允许才做）。
            merged = fixed[-2] + fixed[-1]
            if _text_width(merged, font_size) <= safe_width:
                fixed[-2] = merged
                fixed.pop()

    return [line for line in fixed if line]


def _lines_exceed(lines: list[str], font_size: float, safe_width: float) -> bool:
    """判断折行结果是否超出安全宽度（任一行的估算宽度超标即为 True）。"""
    return any(_text_width(line, font_size) > safe_width for line in lines)


class ASSBuilder:
    """根据冻结样式配置与画幅预设编译 .ass 字幕文件。"""

    def __init__(
        self,
        font_name: str = DEFAULT_FONT_NAME,
        ko_font_scale: float = _KO_FONT_SCALE,
        margin_h: int = _DEFAULT_MARGIN_H,
    ) -> None:
        self.font_name = font_name
        self.ko_font_scale = ko_font_scale
        self.margin_h = margin_h

    # ---- 排版参数 -------------------------------------------------------

    def _effective_margin_h(self, width: int) -> int:
        """左右安全边距：不小于画幅宽的 5%（1080 → 54px，1920 → 96px）。"""
        return max(self.margin_h, round(width * _MARGIN_H_RATIO))

    @staticmethod
    def _box_pad(font_size: float) -> int:
        """底色块内边距（BorderStyle=3 下即 Outline 字段）。"""
        return max(_BOX_PAD_MIN, round(font_size * _BOX_PAD_RATIO))

    def _layout(
        self,
        style: SubtitleStyleConfig,
        width: int,
        font_size: int | None = None,
    ) -> tuple[int, int, int]:
        """返回 ``(eff_margin_h, pad, safe_width)``。

        ``pad`` 是当前模式下的水平让位量：色块模式取框内边距，描边模式取描边
        宽度。``safe_width`` 是文本可用的最大像素宽度。

        ``font_size`` 用于**按下调后的实际字号**重算 ``pad``。折行时的字号
        下调必须传进来：色块内边距与描边宽度都是字号的等比函数，用 120 号字
        算出的 19px 边距去排 66 号字，会白白少掉 16px 可用宽度——实测这导致
        「，」这类标点被挤到下一行行首，是肉眼可见的排版事故。不传时按
        ``style.font_size`` 算，与 v3.4 之前的行为一致。
        """
        eff_margin_h = self._effective_margin_h(width)
        effective_font_size = (
            style.font_size if font_size is None else font_size
        )
        if style.bg_enabled:
            pad = self._box_pad(effective_font_size)
        else:
            pad = max(_OUTLINE_MIN, round(effective_font_size * _OUTLINE_RATIO))
        safe_width = width - 2 * eff_margin_h - 2 * pad - _WRAP_SAFETY_PADDING
        return eff_margin_h, pad, safe_width

    # ---- 主流程 ---------------------------------------------------------

    def build(
        self,
        items: list[SubtitleItem],
        style: SubtitleStyleConfig,
        output_preset: str,
        out_path: Path,
    ) -> Path:
        """编译并写出 .ass 文件，返回落盘路径。"""
        if output_preset not in _RESOLUTION_PRESET:
            raise AssBuilderError(
                f"未知画幅预设 {output_preset!r}，"
                f"仅支持 {sorted(_RESOLUTION_PRESET)}"
            )
        width, height = _RESOLUTION_PRESET[output_preset]
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        eff_margin_h, _pad, safe_width = self._layout(style, width)
        style_line = self._build_style_line(style, eff_margin_h)

        lines = [
            _ASS_HEADER_TEMPLATE.format(
                width=width,
                height=height,
                style_line=style_line,
                wrap_style=_ASS_WRAP_STYLE_AUTO,
            )
        ]
        # 人工调整时间或插入条目后，调用方传入的顺序未必按时间排列；
        # ASS 事件行按时间正序输出才与成片逐条对齐（不修改调用方传入的列表）。
        ordered = sorted(items, key=lambda it: (it.start, it.end, it.id))
        for item in ordered:
            text = self._build_dialogue_text(item, style, width)
            if not text:
                continue
            lines.append(
                f"Dialogue: 0,{format_ass_time(item.start)},"
                f"{format_ass_time(item.end)},Default,,0,0,0,,{text}"
            )

        # UTF-8 BOM：libass 与 VSFilter 对带 BOM 的 Unicode ASS 兼容性最好。
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        logger.info(
            "ASS 字幕已生成: %s（%s, %dx%d, %d 条, 色块=%s, 加粗=%s）",
            out_path,
            style.mode,
            width,
            height,
            len(items),
            style.bg_enabled,
            style.bold,
        )
        return out_path

    def _build_style_line(self, style: SubtitleStyleConfig, eff_margin_h: int) -> str:
        """生成 V4+ Style 行（23 字段，顺序须与 header 的 Format 完全一致）。

        两种模式的关键差异（libass 语义，别按直觉改）：

        - ``bg_enabled=True``：``BorderStyle=3`` 时**由 ``OutlineColour`` 决定
          背景框的填充色与透明度**，``Outline`` 字段复用为框内边距，``Shadow``
          必须为 0；``BackColour`` 同步写同一色值以兼容部分老渲染器。
        - ``bg_enabled=False``：``BorderStyle=1`` 走传统描边，``Outline`` 是描边
          宽度（随字号等比放大），``BackColour`` 是柔和投影色。
        """
        font_size = style.font_size
        primary = hex_to_ass_color(style.primary_color)
        bold_value = -1 if style.bold else 0

        if style.bg_enabled:
            box_colour = hex_to_ass_color(
                style.bg_color,
                alpha=opacity_to_ass_alpha(style.bg_opacity),
            )
            return (
                f"Style: Default,{self.font_name},{font_size},"
                f"{primary},{primary},{box_colour},{box_colour},"
                f"{bold_value},0,0,0,100,100,0,0,"
                f"{_BORDER_STYLE_BOX},{self._box_pad(font_size)},0,"
                f"{_ALIGNMENT_BOTTOM_CENTER},"
                f"{eff_margin_h},{eff_margin_h},{style.margin_v},{_ENCODING_DEFAULT}"
            )

        outline_colour = hex_to_ass_color(style.outline_color)
        outline_w = max(_OUTLINE_MIN, round(font_size * _OUTLINE_RATIO))
        shadow_d = max(_SHADOW_MIN, round(font_size * _SHADOW_RATIO))
        return (
            f"Style: Default,{self.font_name},{font_size},"
            f"{primary},{primary},{outline_colour},{_OUTLINE_BACK_COLOUR},"
            f"{bold_value},0,0,0,100,100,0,0,"
            f"{_BORDER_STYLE_OUTLINE},{outline_w},{shadow_d},"
            f"{_ALIGNMENT_BOTTOM_CENTER},"
            f"{eff_margin_h},{eff_margin_h},{style.margin_v},{_ENCODING_DEFAULT}"
        )

    def _ko_font_size(self, font_size: int) -> int:
        """已退役：双语模式下的外文行字号计算。

        v3.0 只排一行中文，不再需要第二行的缩放字号；保留方法仅为兼容可能
        存在的旧调用方，内部不再被 :meth:`build` 使用。
        """
        scaled = round(font_size * self.ko_font_scale)
        return max(14, min(scaled, font_size - 1))

    # ---- 正文与折行 -----------------------------------------------------

    def _build_dialogue_text(
        self,
        item: SubtitleItem,
        style: SubtitleStyleConfig,
        width: int,
    ) -> str:
        """组装单条事件文本：中文单行 / 精确折行 / 必要时缩小字号。

        译文（``zh``）优先；译文缺失时防御性回退原片原文（``ko``），仍然只排
        中文/原文一种语言，不会多撑出一行空白。

        短句完全不加任何 override 标签、也不插 ``\\N``——这是既有 smoke 用例
        的硬约束，也是成片里绝大多数条目的形态。
        """
        zh = escape_ass_text(item.zh)
        raw = zh if zh else escape_ass_text(item.ko)
        if not raw:
            return ""

        eff_font_size, lines = self._fit_lines(raw, style, width)
        text = "\\N".join(lines)
        if eff_font_size < style.font_size:
            # 只有真正降了字号才加行内 override；短句保持"零标签"。
            return f"{{\\fs{eff_font_size}}}{text}"
        return text

    def _fit_lines(
        self, raw: str, style: SubtitleStyleConfig, width: int
    ) -> tuple[int, list[str]]:
        """折行并必要时下调字号，返回 ``(最终字号, 行列表)``。

        步骤：

        1. 用目标字号折行；行数不超上限且每行都不超宽 → 直接返回；
        2. 超出则以 :data:`_SHRINK_STEP` 递减字号，直到 ``<= _WRAP_MAX_LINES``
           行且每行都不超宽；
        3. 到字号下限仍超出行数上限时，允许 3 行，但**每行仍严格不超安全宽度**
           （宁可多一行，也绝不让文字溢出画面）。

        每一轮都按**当前字号**重算 ``safe_width``：色块内边距与描边宽度跟着
        字号一起缩，缩字号才真的换回了可用宽度。
        """
        # 用户手写的 ``\N`` 先分段，再逐段折行（保留人工分段意图）。
        segments = [seg for seg in raw.split("\\N")] or [raw]

        eff_font_size = style.font_size
        floor_font_size = max(
            _SHRINK_MIN_ABS, round(style.font_size * _SHRINK_MIN_RATIO)
        )
        max_lines = _WRAP_MAX_LINES
        while True:
            safe_width = self._layout(style, width, eff_font_size)[2]
            lines: list[str] = []
            for segment in segments:
                lines.extend(_wrap_segment(segment, eff_font_size, safe_width))
            if (
                len(lines) <= max_lines
                and not _lines_exceed(lines, eff_font_size, safe_width)
            ):
                return eff_font_size, lines
            if eff_font_size - _SHRINK_STEP < floor_font_size:
                if max_lines < _WRAP_FALLBACK_MAX_LINES:
                    # 已到下限：再试一次放宽 3 行（每行仍受安全宽度约束）。
                    max_lines = _WRAP_FALLBACK_MAX_LINES
                    continue
                # 3 行也放不下：接受当前结果——宽度约束优先于行数约束，
                # 因为"多一行"观众看不出来，"溢出画面"是硬性事故。
                return eff_font_size, lines
            eff_font_size -= _SHRINK_STEP


def build_ass_file(
    items: list[SubtitleItem],
    style: SubtitleStyleConfig,
    output_preset: str,
    out_path: Path,
    font_name: str = DEFAULT_FONT_NAME,
) -> Path:
    """便捷函数：一行编译 ASS（orchestrator 日常调用的最小调用面）。"""
    return ASSBuilder(font_name=font_name).build(
        items, style, output_preset, out_path
    )
