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
"""

from __future__ import annotations

import logging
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
_OUTLINE_WIDTH = 2
_SHADOW_DEPTH = 0
# Alignment=2 为底部居中（numpad 方位）；Encoding=1 为 DEFAULT 字符集。
_ALIGNMENT_BOTTOM_CENTER = 2
_ENCODING_DEFAULT = 1
_BORDER_STYLE_OUTLINE = 1

_ASS_HEADER_TEMPLATE = """[Script Info]
; 由 K-ClipStudio ass_builder 自动生成
Title: K-ClipStudio Subtitles
ScriptType: v4.00+
WrapStyle: 0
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


def hex_to_ass_color(hex_color: str) -> str:
    """把网页 ``#RRGGBB`` 转换为 ASS 的 ``&HAABBGGRR``（alpha 固定 00 不透明）。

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
    # 字节序反转：RRGGBB -> BBGGRR，AA=00 表示完全不透明。
    return f"&H00{b:02X}{g:02X}{r:02X}"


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

        primary = hex_to_ass_color(style.primary_color)
        outline = hex_to_ass_color(style.outline_color)
        style_line = self._build_style_line(style, primary, outline)

        lines = [
            _ASS_HEADER_TEMPLATE.format(
                width=width, height=height, style_line=style_line
            )
        ]
        # 人工调整时间或插入条目后，调用方传入的顺序未必按时间排列；
        # ASS 事件行按时间正序输出才与成片逐条对齐（不修改调用方传入的列表）。
        ordered = sorted(items, key=lambda it: (it.start, it.end, it.id))
        for item in ordered:
            text = self._build_dialogue_text(item)
            if not text:
                continue
            lines.append(
                f"Dialogue: 0,{format_ass_time(item.start)},"
                f"{format_ass_time(item.end)},Default,,0,0,0,,{text}"
            )

        # UTF-8 BOM：libass 与 VSFilter 对带 BOM 的 Unicode ASS 兼容性最好。
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        logger.info(
            "ASS 字幕已生成: %s（%s, %dx%d, %d 条）",
            out_path, style.mode, width, height, len(items),
        )
        return out_path

    def _build_style_line(
        self, style: SubtitleStyleConfig, primary: str, outline: str
    ) -> str:
        """生成 V4+ Style 行（23 字段，顺序须与 header 的 Format 完全一致）。"""
        return (
            f"Style: Default,{self.font_name},{style.font_size},"
            f"{primary},{primary},{outline},&H00000000,"
            f"0,0,0,0,100,100,0,0,"
            f"{_BORDER_STYLE_OUTLINE},{_OUTLINE_WIDTH},{_SHADOW_DEPTH},"
            f"{_ALIGNMENT_BOTTOM_CENTER},"
            f"{self.margin_h},{self.margin_h},{style.margin_v},{_ENCODING_DEFAULT}"
        )

    def _ko_font_size(self, font_size: int) -> int:
        """已退役：双语模式下的外文行字号计算。

        v3.0 只排一行中文，不再需要第二行的缩放字号；保留方法仅为兼容可能
        存在的旧调用方，内部不再被 :meth:`build` 使用。
        """
        scaled = round(font_size * self.ko_font_scale)
        return max(14, min(scaled, font_size - 1))

    @staticmethod
    def _build_dialogue_text(item: SubtitleItem) -> str:
        """组装单条事件文本：**只输出中文单行**。

        译文（``zh``）优先；译文缺失时防御性回退原片原文（``ko``），且
        仍然只排一行——不再拼接第二行外文，成片底部不会多撑出一行空白。
        """
        zh = escape_ass_text(item.zh)
        if zh:
            return zh
        return escape_ass_text(item.ko)


def build_ass_file(
    items: list[SubtitleItem],
    style: SubtitleStyleConfig,
    output_preset: str,
    out_path: Path,
    font_name: str = DEFAULT_FONT_NAME,
) -> Path:
    """便捷函数：一行编译 ASS（orchestrator 将来接入时的最小调用面）。"""
    return ASSBuilder(font_name=font_name).build(
        items, style, output_preset, out_path
    )
