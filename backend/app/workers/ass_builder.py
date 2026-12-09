"""ASS 字幕样式编译器（渲染阶段前置产物，供 ffmpeg libass 烧录）。

消费冻结的 :class:`~app.schemas.SubtitleItem` 列表与
:class:`~app.schemas.SubtitleStyleConfig`，按目标画幅（竖屏 1080x1920 /
横屏 1920x1080）生成标准 Advanced SubStation Alpha v4+ 文件。

关键坑点——ASS 颜色字节序：
    网页十六进制为 ``#RRGGBB``，而 ASS 颜色为 ``&HAABBGGRR``（Alpha +
    Blue/Green/Red），必须反转 RGB 三字节顺序，例如纯红 ``#FF0000`` 在 ASS
    中是 ``&H000000FF``。:func:`hex_to_ass_color` 集中处理该转换并校验输入。

双语模式（``bilingual_zh_ko``）在同一条 Dialogue 内用硬换行 ``\\N`` 排两行，
韩文行通过行内 override ``{\\fs<小字号>}`` 缩小，避免维护两套 Style 的对齐。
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
# 韩文行字号相对中文主字号的比例（“韩文略小”）。
_KO_FONT_SCALE = 0.72
_KO_FONT_MIN = 14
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
        ko_size = self._ko_font_size(style.font_size)
        # 人工调整时间或插入条目后，调用方传入的顺序未必按时间排列；
        # ASS 事件行按时间正序输出才与成片逐条对齐（不修改调用方传入的列表）。
        ordered = sorted(items, key=lambda it: (it.start, it.end, it.id))
        for item in ordered:
            text = self._build_dialogue_text(item, style.mode, style.font_size, ko_size)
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
        """韩文行字号：按比例缩小并夹取下限，保证严格小于中文主字号。"""
        scaled = round(font_size * self.ko_font_scale)
        return max(_KO_FONT_MIN, min(scaled, font_size - 1))

    @staticmethod
    def _build_dialogue_text(
        item: SubtitleItem, mode: str, font_size: int, ko_size: int
    ) -> str:
        """按模式组装单条事件文本；译文缺失时防御性回退韩语原文。"""
        ko = escape_ass_text(item.ko)
        zh = escape_ass_text(item.zh)

        if mode == "zh_only":
            return zh or ko

        # bilingual_zh_ko：中文在上、韩文在下且字号略小。
        if not zh:
            # 未翻译（理论上 translator 已兜底）：单排韩文，使用主字号。
            return ko
        if not ko:
            # 人工新增的纯中文字幕（如片名 / 花字说明）：不拼空韩文行，
            # 否则会生成尾部带 \N 的文本，在成片底部多撑出一行空白高度。
            return zh
        return f"{zh}\\N{{\\fs{ko_size}}}{ko}"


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
