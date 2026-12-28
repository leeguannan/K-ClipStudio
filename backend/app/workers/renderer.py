"""二创渲染阶段（Stage: RENDERING）。

职责：把源视频 + 已生成的 ASS 字幕 + ``RemixRecipe`` 合成为 1080p 成片，
落在 ``workdir / "out_1080p.mp4"``（该文件名同时是 orchestrator 清缓存时
唯一保留的产物，见 ``orchestrator._KEEP_ON_CACHE_CLEAR``）。

滤镜链严格按照规范的四段顺序执行，任何调整都会破坏语义：

* Step A 原片去重特效：``hflip``（必须在字幕之前，否则文字被镜像）、
  调色预设、``setpts`` / ``atempo`` 变速；
* Step B 1080p 外框合成：竖屏 1080x1920 / 横屏 1920x1080 的底图 + 原片叠加；
* Step C 动态图文与进度条：顶部标题、边角水印、底部随时间增长的进度条；
* Step D 硬字幕烧录：``ass`` 挂在链最末端，确保文字绝不被镜像或二次缩放。

三个在 macOS 上必须处理的 FFmpeg 事实（均经实测确认，写在代码对应的
``_escape_*`` / ``_build_*`` 注释里）：

1. filtergraph 的单引号内**不存在**转义机制，``'it\\'s'`` 会直接断开引号。
   正确解法是「option 层 → graph 层」两级反斜杠转义（:func:`escape_filter_path`）。
2. ``drawtext`` 的 ``text`` / ``textfile`` 默认做表达式展开，正文出现 ``%``
   会以 ``Stray %`` 崩溃，故一律叠加 ``expansion=none``。
3. 同一路 pad 被两个 filter 隐式消费时，``overlay`` 会按最长输入确定时长，
   使 ``setpts`` 变速失效（实测 3.03s 而非 2.43s）。必须显式 ``split``。

编码与音频策略：自动探测 ``h264_videotoolbox``（可用时 ``-q:v 68``，
**严禁**混入 ``-crf``），不可用回退 ``libx264 -crf 18``；音频统一
``loudnorm=I=-14:TP=-1.5:LRA=11`` 后 ``aresample=48000``，无音轨素材安全
降级为 ``-an`` 而不报错；输出强制 ``-movflags +faststart``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import cover

from ..schemas import (
    EffectsConfig,
    FrameConfig,
    RemixRecipe,
    SubtitleStyleConfig,
)

logger = logging.getLogger(__name__)

# 进度回调：percent 为 0-100，message 为人类可读的阶段说明。
# 与 downloader.ProgressHook 保持同签名，便于编排层用同一个桥接函数投递事件。
ProgressHook = Callable[[float, str], None]

# 成片画幅预设 → 输出宽高。
_RENDER_PRESETS: dict[str, tuple[int, int]] = {
    "portrait_1080p": (1080, 1920),
    "landscape_1080p": (1920, 1080),
}

# 横屏外框模式下原片的内缩比例（规范区间 90%~94%）。
_LANDSCAPE_INSET = 0.92
# 进度条高度（规范固定 6px）与高亮色。
_PROGRESS_BAR_HEIGHT = 6
_PROGRESS_BAR_COLOR = "FFD400"
# 音频响度归一化参数（规范固定值）。
_LOUDNESS_TARGET = "loudnorm=I=-14:TP=-1.5:LRA=11"
_AUDIO_SAMPLE_RATE = 48000
_AUDIO_BITRATE = "192k"

# 转义层级 1：filter 参数值层。这些字符会截断「filter=key:value」的参数解析。
_FILTER_OPTION_SPECIALS = frozenset("\\':")
# 转义层级 2：filtergraph 层。这些字符会截断 filterchain 或 pad 标签。
_FILTERGRAPH_SPECIALS = frozenset("\\'[];,")

# 渲染必需的两项滤镜：homebrew 默认的 ffmpeg 构建不带 libass/libfreetype，
# 缺失时必须换用具备能力的二进制，否则 drawtext/ass 会被报成 "No such filter"。
_MANDATORY_FILTERS = ("drawtext", "ass")

# ffmpeg 候选路径：能力优先于 PATH。macOS 上 ffmpeg-full 才带 drawtext/ass。
_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)

# 字体候选：括号内为实测的中/韩文字形覆盖情况（用 drawtext 渲染后统计墨迹像素）。
# Songti 对韩文 ink=0（完全空白），只能作为最后兜底，否则双语字幕的韩文行会消失。
_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/STHeiti Medium.ttc",  # 中 ✅ 韩 ✅
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",   # 中 ✅ 韩 ✅
    "/System/Library/Fonts/Hiragino Sans GB.ttc",             # 中 ✅ 韩 ✅
    "/System/Library/Fonts/Supplemental/Songti.ttc",          # 中 ✅ 韩 ✗
)

# 标题 / 水印 / 边距相对于短边的比例，保证竖屏与横屏的视觉权重一致。
_TITLE_SIZE_RATIO = 0.052
_WATERMARK_SIZE_RATIO = 0.030
_MARGIN_RATIO = 0.030
_TITLE_TOP_RATIO = 0.055

# v3.4：色块模式（BorderStyle=3）字幕上下额外的内边距，相对字号的比例。
_SUBTITLE_BOX_VERTICAL_PAD_RATIO = 0.35

# ffmpeg stderr 只保留尾部若干字符用于异常信息，避免日志被长输出淹没。
_STDERR_TAIL = 1200

# 能力探测结果的缓存时长（秒）：前端每 5s 轮询一次，过期后重探。
_CAPABILITIES_TTL_SECONDS = 30.0


class RendererError(RuntimeError):
    """渲染阶段的统一异常类型，便于 orchestrator 区分失败来源。"""


# ---- 转义 ---------------------------------------------------------------
# 规范要求对 drawtext 文本与 ass 路径中的单引号、冒号、反斜杠、空格做严格转义。
# 实测结论：FFmpeg 的 filtergraph 不存在 shell 式的 「'...'\\''...」拼接，
# 单引号内写反斜杠只会得到字面反斜杠。因此这里不用引号包裹，改为两级
# 逐字符反斜杠转义，先过参数层，再整体过 graph 层。


def escape_filter_option(value: str) -> str:
    """第一级：让值安全通过 filter 参数解析（``key=value`` 的 value 位）。"""
    return "".join("\\" + ch if ch in _FILTER_OPTION_SPECIALS else ch for ch in value)


def escape_filtergraph(value: str) -> str:
    """第二级：让字符串安全通过 filterchain / pad 标签解析。"""
    return "".join("\\" + ch if ch in _FILTERGRAPH_SPECIALS else ch for ch in value)


def escape_filter_path(path: str | Path) -> str:
    """把文件路径转成可内联进 ``filter_complex`` 的安全形式（两级转义）。"""
    return escape_filtergraph(escape_filter_option(str(path)))


def _ffmpeg_color(value: str, fallback: str, *, alpha: float | None = None) -> str:
    """把 ``#RRGGBB`` 转成 FFmpeg 的 ``0xRRGGBB``，非法值回退 ``fallback``。

    ``fallback`` 为不含 ``#``/``0x`` 的 6 位十六进制串。``alpha`` 仅对 6 位色
    生效，已自带 8 位（含 alpha）的输入不会被二次覆盖。
    """
    raw = (value or "").strip()
    hex_part = raw[1:] if raw.startswith("#") else raw
    if raw.lower().startswith("0x"):
        hex_part = raw[2:]
    valid = len(hex_part) in (6, 8) and all(
        ch in "0123456789abcdefABCDEF" for ch in hex_part
    )
    if not valid:
        logger.warning("非法颜色值 %r，回退 #%s", value, fallback)
        hex_part = fallback
    color = f"0x{hex_part}"
    if alpha is not None and len(hex_part) == 6:
        return f"{color}@{alpha:.2f}"
    return color


def _count_lines(text: str) -> int:
    """标题文本的行数（用于估算顶部安全区高度）。"""
    return text.count("\n") + 1


# ---- 版面计算 -----------------------------------------------------------


@dataclass(frozen=True)
class _Layout:
    """一次渲染的像素级版面参数，全部由输出画幅推导，避免散落魔法数。"""

    width: int
    height: int
    title_size: int
    title_y: int
    title_spacing: int
    title_border: int
    watermark_size: int
    margin: int
    unit: int

    @classmethod
    def build(cls, preset: str) -> "_Layout":
        width, height = _RENDER_PRESETS[preset]
        unit = min(width, height)
        title_size = max(28, int(unit * _TITLE_SIZE_RATIO))
        return cls(
            width=width,
            height=height,
            title_size=title_size,
            title_y=int(height * _TITLE_TOP_RATIO),
            # 行距按字号的 18%，多行标题才不会行贴行。
            title_spacing=int(title_size * 0.18),
            title_border=max(2, title_size // 14),
            watermark_size=max(20, int(unit * _WATERMARK_SIZE_RATIO)),
            margin=max(16, int(unit * _MARGIN_RATIO)),
            unit=unit,
        )


def _subtitle_reserved_height(style: SubtitleStyleConfig) -> int:
    """字幕从底部向上占用的像素高度上界。

    ``margin_v`` 是字幕基线距底边的距离，字幕本身再向上延伸 ``font_size``。
    v3.0 起成片只排一行中文（双语对照已退役），故按单行字号估算。这个值用于
    检查顶部标题是否会压到字幕、以及底部进度条是否会切字。

    v3.4 起色块模式会在文字上下各加一圈内边距（BorderStyle=3 下由 ``Outline``
    撑开），重叠加起来会让字幕实际占高比 ``font_size`` 更多，因此按
    ``round(font_size * 0.35)`` 计入上下两圈 padding——取 0.35 而不是
    ``2 * 0.16``，是因为 libass 的框会随行数与字高略胖，留一点余量让
    `_guard_style_conflicts` 的告警更偏保守（宁可多报，不可漏报）。
    """
    reserved = style.margin_v + style.font_size
    if style.bg_enabled:
        reserved += round(style.font_size * _SUBTITLE_BOX_VERTICAL_PAD_RATIO)
    return reserved


# ---- 主类 ---------------------------------------------------------------


class VideoRenderer:
    """用 FFmpeg 把源视频 + ASS 字幕合成为 1080p 二创成片。"""

    def __init__(
        self,
        ffmpeg_bin: str | None = None,
        ffprobe_bin: str | None = None,
        fonts_dir: Path | str | None = None,
        font_file: Path | str | None = None,
    ) -> None:
        self._ffmpeg_bin = ffmpeg_bin or os.environ.get("KCLIP_FFMPEG") or None
        self._ffprobe_bin = ffprobe_bin or None
        self._fonts_dir = Path(fonts_dir) if fonts_dir else None
        self._font_file = Path(font_file) if font_file else None
        # 惰性探测结果缓存：ffmpeg 能力、编码器选择在进程内复用。
        self._resolved_ffmpeg: str | None = None
        self._resolved_ffprobe: str | None = None
        self._filter_names: frozenset[str] | None = None
        self._encoder: str | None = None
        # 能力探测结果缓存：前端每 5s 轮询一次 capabilities，没必要每次都
        # 起 ffmpeg 子进程重探滤镜与编码器；缓存 30s 足够灵敏又足够省电。
        self._capabilities_cache: dict | None = None
        self._capabilities_cached_at: float = 0.0

    # ---- 公开入口 -------------------------------------------------------

    async def render(
        self,
        source_path: Path,
        ass_path: Path,
        output_path: Path,
        recipe: RemixRecipe,
        duration: float,
        bgm_path: Path | None = None,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """合成成片，返回 ``output_path``；任何失败抛 :class:`RendererError`。

        ``duration`` 是**源片**时长，内部会按 ``recipe.effects.speed`` 换算成
        成片时长（``duration / speed``）用于 ``-t`` 与进度换算。
        """
        source_path = Path(source_path)
        ass_path = Path(ass_path)
        output_path = Path(output_path)
        if not source_path.is_file():
            raise RendererError(f"源视频不存在: {source_path}")
        if not ass_path.is_file():
            raise RendererError(f"ASS 字幕不存在: {ass_path}")
        if bgm_path is not None:
            bgm_path = Path(bgm_path)
            if not bgm_path.is_file():
                raise RendererError(f"BGM 不存在: {bgm_path}")
        if duration <= 0:
            raise RendererError(f"源视频时长非法: duration={duration}")

        effects = recipe.effects
        speed = float(effects.speed)
        if speed <= 0:
            raise RendererError(f"变速倍率非法: speed={speed}")
        total = duration / speed

        ffmpeg = await self._require_ffmpeg()
        encoder = await self._select_encoder(ffmpeg)
        has_audio, fps = await self._probe_source(source_path, ffmpeg)

        layout = _Layout.build(recipe.output_preset)
        font_file = self._resolve_font_file()
        fonts_dir = self._resolve_fonts_dir(font_file)
        self._guard_style_conflicts(recipe, layout)

        # 标题与水印的正文走 textfile：正文里的 %、引号、换行都不再参与
        # filtergraph 解析，从根源上消除正文层语法风险；路径仍然严格两级转义。
        text_files = self._write_text_files(output_path.parent, recipe.frame)
        try:
            graph, audio_label = self._build_graph(
                recipe=recipe,
                layout=layout,
                total=total,
                fps=fps,
                has_audio=has_audio,
                bgm_path=bgm_path,
                ass_path=ass_path,
                font_file=font_file,
                fonts_dir=fonts_dir,
                text_files=text_files,
            )
            cmd = self._build_command(
                ffmpeg=ffmpeg,
                source_path=source_path,
                bgm_path=bgm_path,
                output_path=output_path,
                graph=graph,
                audio_label=audio_label,
                encoder=encoder,
                total=total,
            )
            await self._run_with_progress(cmd, total, on_progress)
        finally:
            for path in text_files.values():
                path.unlink(missing_ok=True)

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RendererError(f"渲染结束但未产生有效成片: {output_path}")
        if on_progress is not None:
            on_progress(100.0, "渲染完成")
        logger.info(
            "成片渲染完成: %s (%dx%d, encoder=%s, %.2fs)",
            output_path,
            layout.width,
            layout.height,
            encoder,
            total,
        )
        return output_path

    async def render_cover(
        self,
        video_path: Path,
        output_path: Path,
        recipe: RemixRecipe,
        *,
        duration: float | None = None,
        title: str | None = None,
    ) -> Path:
        """生成封面图，返回 ``output_path``；失败抛 :class:`RendererError`。

        ``title`` 给定时用它当封面主标题（用户在界面上手填的那行字），
        否则回落到配方里的顶部标题；两者都为空则只输出原帧。

        **全程只用本机工具**：选帧与抽帧在 :mod:`app.workers.cover` 里用
        FFmpeg + numpy 完成，叠字用与成片同一套字体解析与 drawtext 转义，
        不调用任何模型。

        底图取自成片本身（画面与用户看到的一致），再叠一层底部暗色带与
        大号封面标题：成片顶部已有一行小标题，封面底部的大字层级不同，
        两者不冲突。若配方没写标题，则只输出原帧。
        """
        video_path = Path(video_path)
        output_path = Path(output_path)
        if not video_path.is_file():
            raise RendererError(f"成片不存在，无法生成封面: {video_path}")

        ffmpeg = await self._require_ffmpeg()
        ffprobe = self._resolve_ffprobe(ffmpeg)
        if duration is None or duration <= 0:
            try:
                # 选帧链路全是阻塞调用（ffprobe / ffmpeg 子进程 + numpy 计算），
                # 丢进线程池，别把事件循环卡住。
                duration = await asyncio.to_thread(
                    cover.probe_duration, ffprobe, video_path
                )
            except cover.CoverError as exc:
                raise RendererError(f"读不到成片时长: {exc}") from exc

        layout = _Layout.build(recipe.output_preset)
        frame_path = output_path.parent / ".cover_frame.jpg"
        text_files: dict[str, Path] = {}
        try:
            pick = await asyncio.to_thread(
                cover.pick_best_frame, ffmpeg, ffprobe, video_path, duration
            )
            await asyncio.to_thread(
                cover.extract_frame, ffmpeg, video_path, pick.timestamp, frame_path
            )

            filters: list[str] = []
            title_text = (
                recipe.frame.top_title_text.strip() if title is None else title.strip()
            )
            if title_text:
                # 一切按**抽出来的这一帧**的真实像素算，不按预设画幅：
                # 源片与预设不一致时，暗带与字号才不会跑出画面。
                frame_w, frame_h = cover.probe_dimensions(ffprobe, frame_path)
                unit = min(layout.unit, frame_h)
                # 底部暗色带：保证大字在浅色画面上也读得清。
                band_height = int(frame_h * 0.30)
                band_y = frame_h - band_height
                filters.append(
                    f"drawbox=x=0:y={band_y}:w={frame_w}:h={band_height}"
                    f":color=black@0.38:t=fill"
                )
                cover_size = max(18, int(unit * 0.085))
                if len(title_text) > 14:
                    cover_size = int(cover_size * 0.72)
                elif len(title_text) > 22:
                    cover_size = int(cover_size * 0.58)
                font_file = self._resolve_font_file()
                # 封面标题走自己的文本文件：用户手填的字不能被配方标题覆盖。
                title_file = output_path.parent / ".cover_title.txt"
                title_file.write_text(title_text, encoding="utf-8")
                text_files["title"] = title_file
                filters.append(
                    self._drawtext_filter(
                        text_path=text_files["title"],
                        font_file=font_file,
                        fontsize=cover_size,
                        fontcolor="0xFFFFFF",
                        x="(w-text_w)/2",
                        # 标题在底部暗色带里垂直居中（text_h 由 drawtext 给出）。
                        y=f"{band_y}+({band_height}-text_h)/2",
                        line_spacing=int(cover_size * 0.18),
                        border_width=max(2, cover_size // 12),
                        y_align=0,
                    )
                )

            cmd = [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-i",
                str(frame_path),
                "-vf",
                ",".join(filters) if filters else "null",
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(output_path),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RendererError(
                    f"封面合成失败（退出码 {proc.returncode}）: "
                    f"{stderr.decode('utf-8', 'replace').strip()[-400:]}"
                )
        except cover.CoverError as exc:
            raise RendererError(f"封面生成失败: {exc}") from exc
        finally:
            frame_path.unlink(missing_ok=True)
            for path in text_files.values():
                path.unlink(missing_ok=True)

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RendererError(f"封面生成结束但没有产出图片: {output_path}")
        logger.info("封面生成完成: %s（选帧 t=%.2fs）", output_path, pick.timestamp)
        return output_path

    async def probe_capabilities(self) -> dict:
        """探测本机渲染能力：ffmpeg 路径、必需滤镜与硬件编码器。

        与 :meth:`render` 共用同一套解析逻辑（``_require_ffmpeg`` /
        ``_probe_filters`` / ``_select_encoder`` / ``_resolve_ffprobe``），保证
        状态栏显示的 ffmpeg 与真正执行渲染的是同一个二进制。

        没有「带 drawtext+ass」的 ffmpeg 时**不抛错**，只如实上报可用性与缺口
        （``error``），便于前端在开工前就提示 ``brew install ffmpeg-full``。
        结果缓存 30s：前端每 5s 轮询一次，不必每次都起 ffmpeg 子进程。
        """
        now = time.monotonic()
        if (
            self._capabilities_cache is not None
            and now - self._capabilities_cached_at < _CAPABILITIES_TTL_SECONDS
        ):
            return dict(self._capabilities_cache)

        report: dict = {
            "available": False,
            "path": None,
            "ffprobe_path": None,
            "filters": {"drawtext": False, "ass": False},
            "encoder": None,
            "h264_videotoolbox": False,
            "error": None,
        }

        ffmpeg: str | None = None
        filters: frozenset[str] = frozenset()
        try:
            ffmpeg = await self._require_ffmpeg()
            filters = self._filter_names or frozenset()
        except RendererError as exc:
            # 没有「带 drawtext+ass」的 ffmpeg：退化为「存在即可用」的粗探测，
            # 让状态栏能区分「没装 ffmpeg」与「装了但缺字幕滤镜」。
            report["error"] = str(exc)
            ffmpeg = self._first_existing_ffmpeg()
            if ffmpeg is None:
                self._capabilities_cache = report
                self._capabilities_cached_at = now
                return report
            try:
                filters = await self._probe_filters(ffmpeg)
            except RendererError:
                filters = frozenset()

        encoder = await self._select_encoder(ffmpeg)
        try:
            ffprobe: str | None = self._resolve_ffprobe(ffmpeg)
        except RendererError:
            ffprobe = None

        report.update(
            {
                "available": True,
                "path": ffmpeg,
                "ffprobe_path": ffprobe,
                "filters": {
                    "drawtext": "drawtext" in filters,
                    "ass": "ass" in filters,
                },
                "encoder": encoder,
                "h264_videotoolbox": encoder == "h264_videotoolbox",
            }
        )
        self._capabilities_cache = report
        self._capabilities_cached_at = now
        return report

    # ---- 滤镜图 ---------------------------------------------------------

    def _build_graph(
        self,
        *,
        recipe: RemixRecipe,
        layout: _Layout,
        total: float,
        fps: float,
        has_audio: bool,
        bgm_path: Path | None,
        ass_path: Path,
        font_file: Path | None,
        fonts_dir: Path | None,
        text_files: dict[str, Path],
    ) -> tuple[str, str | None]:
        """拼装完整的 ``filter_complex`` 与音轨输出标签。

        返回 ``(graph, audio_label)``；``audio_label`` 为 ``None`` 表示成片
        不带音轨（素材无音轨且未提供 BGM）。
        """
        parts: list[str] = []
        video_label = "[frame]"

        # ---- Step A + Step B：去重特效 + 1080p 外框 ----
        parts.extend(
            self._frame_part(
                recipe=recipe,
                layout=layout,
                total=total,
                fps=fps,
                out_label=video_label,
            )
        )
        label = video_label

        # ---- Step C：顶部标题 / 边角水印 / 底部进度条 ----
        if recipe.frame.top_title_text.strip():
            new_label = "[title]"
            parts.append(
                self._drawtext_part(
                    label=label,
                    out_label=new_label,
                    text_path=text_files["title"],
                    font_file=font_file,
                    fontsize=layout.title_size,
                    fontcolor=_ffmpeg_color(
                        recipe.frame.top_title_color, "FFD400"
                    ),
                    x="(w-text_w)/2",
                    y=str(layout.title_y),
                    line_spacing=layout.title_spacing,
                    border_width=layout.title_border,
                    y_align=0,
                )
            )
            label = new_label

        if recipe.frame.watermark_text.strip():
            new_label = "[watermark]"
            parts.append(
                self._drawtext_part(
                    label=label,
                    out_label=new_label,
                    text_path=text_files["watermark"],
                    font_file=font_file,
                    fontsize=layout.watermark_size,
                    fontcolor=_ffmpeg_color("#FFFFFF", "FFFFFF", alpha=0.55),
                    # 右上角：避开顶部居中标题与底部居中字幕。
                    x=f"w-tw-{layout.margin}",
                    y=str(layout.margin),
                    line_spacing=0,
                    border_width=0,
                    y_align=0,
                )
            )
            label = new_label

        if recipe.effects.progress_bar:
            label = self._progress_bar_part(
                parts, label=label, layout=layout, total=total, fps=fps
            )

        # ---- Step D：硬字幕，必须在滤镜链最末端 ----
        ass_filter = (
            f"ass=filename={escape_filter_path(ass_path)}"
            f":fontsdir={escape_filter_path(fonts_dir) if fonts_dir else '.'}"
        )
        parts.append(f"{label}{ass_filter}[vout]")

        # ---- 音频链 ----
        audio_label = self._audio_part(
            parts,
            effects=recipe.effects,
            has_audio=has_audio,
            bgm_path=bgm_path,
        )
        return ";".join(parts), audio_label

    def _frame_part(
        self,
        *,
        recipe: RemixRecipe,
        layout: _Layout,
        total: float,
        fps: float,
        out_label: str,
    ) -> list[str]:
        """Step A（去重特效）+ Step B（外框合成），输出 ``out_label``。"""
        preset = recipe.output_preset
        frame: FrameConfig = recipe.frame
        stage_a = self._stage_a_filters(recipe.effects)
        # 只有 blur_bg 需要两路（`[b0]` 铺满做模糊底图 + `[b1]` 内缩做前景）；
        # 纯色底/无外框都只有一路，前景直接复用 `[b0]`。显式 split 还兼作另
        # 一个作用：若让同一 pad 被两个 filter 隐式消费，overlay 会按最长输入
        # 确定时长，setpts 的变速就白做了（实测 3.03s 而非 2.43s）。
        # 单路场景绝不能多出一个未连接的 pad，否则报
        # "Filter 'split' has output 0 (b0) unconnected"。
        needs_split = frame.style == "blur_bg"
        stage_a_chain = ",".join(stage_a)
        if needs_split:
            head = f"[0:v]{stage_a_chain},split=2[b0][b1]"
        else:
            head = f"[0:v]{stage_a_chain},null[b0]"

        if preset == "landscape_1080p":
            return [head] + self._landscape_parts(
                frame=frame, layout=layout, total=total, fps=fps, out_label=out_label
            )
        return [head] + self._portrait_parts(
            frame=frame, layout=layout, total=total, fps=fps, out_label=out_label
        )

    def _portrait_parts(
        self,
        *,
        frame: FrameConfig,
        layout: _Layout,
        total: float,
        fps: float,
        out_label: str,
    ) -> list[str]:
        """竖屏 1080x1920：模糊铺底或纯色底 + 原片按宽等比居中。

        输入 pad 约定：``blur_bg`` 用 ``[b0]`` 做底图、``[b1]`` 做前景；
        ``solid_bg`` / ``none`` 只有 ``[b0]`` 单路（见 :meth:`_frame_part` 的
        ``needs_split``），此时前景直接接 ``[b0]`` 输出到 ``[fg]``。
        """
        width, height = layout.width, layout.height
        fit = f"scale={width}:{height}:force_original_aspect_ratio=decrease"
        center = "overlay=(W-w)/2:(H-h)/2:shortest=1"

        if frame.style == "blur_bg":
            return [
                f"[b0]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},gblur=sigma=25,eq=brightness=-0.18[bg]",
                f"[b1]{fit}[fg]",
                f"[bg][fg]{center}{out_label}",
            ]
        bg_color = _ffmpeg_color(frame.bg_color, "111111")
        return [
            f"color=c={bg_color}:s={width}x{height}:r={fps:g}:d={total + 1:.3f}[flat]",
            f"[b0]{fit}[fg]",
            f"[flat][fg]{center}{out_label}",
        ]

    def _landscape_parts(
        self,
        *,
        frame: FrameConfig,
        layout: _Layout,
        total: float,
        fps: float,
        out_label: str,
    ) -> list[str]:
        """横屏 1920x1080：``none`` 铺满，其余外框样式做 92% 内缩。

        输入 pad 约定与竖屏一致：只有 ``blur_bg`` 才有 ``[b1]``
        （``[b0]`` 铺满做模糊底图），``solid_bg`` / ``none`` 单路复用 ``[b0]``。
        """
        width, height = layout.width, layout.height
        if frame.style == "none":
            return [
                f"[b0]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height}{out_label}"
            ]

        inset_w = int(width * _LANDSCAPE_INSET)
        inset_h = int(height * _LANDSCAPE_INSET)
        fit = f"scale={inset_w}:{inset_h}:force_original_aspect_ratio=decrease"
        center = "overlay=(W-w)/2:(H-h)/2:shortest=1"
        if frame.style == "blur_bg":
            return [
                f"[b0]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},gblur=sigma=28,eq=brightness=-0.12[bg]",
                f"[b1]{fit}[fg]",
                f"[bg][fg]{center}{out_label}",
            ]
        bg_color = _ffmpeg_color(frame.bg_color, "111111")
        return [
            f"color=c={bg_color}:s={width}x{height}:r={fps:g}:d={total + 1:.3f}[flat]",
            f"[b0]{fit}[fg]",
            f"[flat][fg]{center}{out_label}",
        ]

    @staticmethod
    def _stage_a_filters(effects: EffectsConfig) -> list[str]:
        """Step A 的滤镜序列：镜像 → 调色 → 变速。

        ``hflip`` 排在字幕之前（字幕挂在链末端），保证文字永不被镜像。
        调色只用 ``eq``，它在所有 ffmpeg 构建里都存在，不必额外依赖
        ``colortemperature`` 这类可选滤镜。
        """
        filters: list[str] = []
        if effects.mirror:
            filters.append("hflip")
        if effects.color_preset == "vivid":
            filters.append("eq=saturation=1.18:contrast=1.05")
        elif effects.color_preset == "warm":
            # 轻暖：红通道提亮、蓝通道压一点，配小幅饱和度提升。
            filters.append("eq=saturation=1.06:gamma_r=1.04:gamma_b=0.97")
        speed = float(effects.speed)
        if abs(speed - 1.0) > 1e-9:
            filters.append(f"setpts=PTS/{speed:g}")
        if not filters:
            filters.append("null")
        return filters

    @staticmethod
    def _drawtext_filter(
        *,
        text_path: Path,
        font_file: Path | None,
        fontsize: int,
        fontcolor: str,
        x: str,
        y: str,
        line_spacing: int = 0,
        border_width: int = 0,
        y_align: int = 0,
    ) -> str:
        """拼一个 ``drawtext`` 滤镜（不含进出标签）。

        正文走 ``textfile`` 并强制 ``expansion=none``：前者让正文中的引号、
        ``%``、换行完全脱离 filtergraph 语法，后者关闭 drawtext 的表达式
        展开（否则正文里的 ``%`` 会以 ``Stray %`` 直接崩掉整条链）。
        """
        opts = [
            f"textfile={escape_filter_path(text_path)}",
            "expansion=none",
            f"fontcolor={fontcolor}",
            f"fontsize={fontsize}",
            f"x={x}",
            f"y={y}",
        ]
        if font_file is not None:
            opts.insert(0, f"fontfile={escape_filter_path(font_file)}")
        if line_spacing:
            opts.append(f"line_spacing={line_spacing}")
        if border_width:
            opts.append(f"borderw={border_width}")
            opts.append("bordercolor=0x000000")
        opts.append(f"y_align={y_align}")
        return f"drawtext={':'.join(opts)}"

    def _drawtext_part(
        self,
        *,
        label: str,
        out_label: str,
        text_path: Path,
        font_file: Path | None,
        fontsize: int,
        fontcolor: str,
        x: str,
        y: str,
        line_spacing: int,
        border_width: int,
        y_align: int,
    ) -> str:
        """拼一个 drawtext 片段（带进出标签）。"""
        filter_str = self._drawtext_filter(
            text_path=text_path,
            font_file=font_file,
            fontsize=fontsize,
            fontcolor=fontcolor,
            x=x,
            y=y,
            line_spacing=line_spacing,
            border_width=border_width,
            y_align=y_align,
        )
        return f"{label}{filter_str}{out_label}"

    def _progress_bar_part(
        self,
        parts: list[str],
        *,
        label: str,
        layout: _Layout,
        total: float,
        fps: float,
    ) -> str:
        """最底部 6px 进度条：暗色底轨 + 随时间从左侧推进的高亮条。

        ``drawbox`` 的宽度表达式不支持时间变量 ``t``（实测报
        ``Error when evaluating the expression``），因此高亮条只能用一个
        6px 高的 ``color`` 源做 ``overlay`` 滑入，位移由 ``t`` 驱动。
        """
        width, height = layout.width, layout.height
        bar_source = "[barcolor]"
        parts.append(
            f"color=c=0x{_PROGRESS_BAR_COLOR}:s={width}x{_PROGRESS_BAR_HEIGHT}"
            f":r={fps:g}:d={total + 1:.3f}{bar_source}"
        )
        parts.append(
            f"{label}drawbox=x=0:y=ih-{_PROGRESS_BAR_HEIGHT}:w=iw"
            f":h={_PROGRESS_BAR_HEIGHT}:color=0x000000@0.45:thickness=fill[track]"
        )
        parts.append(
            f"[track]{bar_source}overlay=x='-W+W*t/{total:.6f}':y={height - _PROGRESS_BAR_HEIGHT}:shortest=1"
            "[progress]"
        )
        return "[progress]"

    def _audio_part(
        self,
        parts: list[str],
        *,
        effects: EffectsConfig,
        has_audio: bool,
        bgm_path: Path | None,
    ) -> str | None:
        """拼音频链，返回音轨输出标签（``None`` 表示成片无音轨）。

        人声先 ``loudnorm`` 归一到 -14 LUFS，再与按 ``bgm_volume`` 缩放过的
        BGM 混音，末尾 ``alimiter`` 防削波。无音轨素材不会走 ``[0:a]``，
        因此不会出现「找不到音频流」的报错。
        """
        speed = float(effects.speed)
        voice_filters: list[str] = []
        if abs(speed - 1.0) > 1e-9:
            voice_filters.append(f"atempo={speed:g}")
        voice_filters.extend([_LOUDNESS_TARGET, f"aresample={_AUDIO_SAMPLE_RATE}"])

        mix_bgm = bgm_path is not None and effects.bgm_volume > 0
        if not has_audio and not mix_bgm:
            return None

        if not has_audio:
            # 素材无音轨但指定了 BGM：BGM 本身就是节目音轨，同样做归一化。
            # 顺序是「先 loudnorm 再 volume」：loudnorm 会把电平拉回目标值，
            # 反过来写就会把用户设定的 bgm_volume 冲掉。
            parts.append(
                f"[1:a]{_LOUDNESS_TARGET},volume={effects.bgm_volume:.3f},"
                f"aresample={_AUDIO_SAMPLE_RATE}[aout]"
            )
            return "[aout]"

        parts.append(f"[0:a]{','.join(voice_filters)}[voice]")
        if not mix_bgm:
            parts.append("[voice]anull[aout]")
            return "[aout]"

        parts.append(
            f"[1:a]volume={effects.bgm_volume:.3f},"
            f"aresample={_AUDIO_SAMPLE_RATE}[bgm]"
        )
        parts.append(
            # duration=first 以人声为准，BGM 过长会被截到片长，不会拖出黑场。
            # normalize=false：BGM 是叠加层，不该把人声按输入数除 2（否则加了
            # BGM 反而把人声压低 6dB）；峰值交由后面的 alimiter 兜底。
            # 注意 amix 的选项用「:」分隔，逗号是滤镜链分隔符。
            "[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:"
            "normalize=false,"
            "alimiter=limit=0.95[aout]"
        )
        return "[aout]"

    # ---- 命令行 ---------------------------------------------------------

    def _build_command(
        self,
        *,
        ffmpeg: str,
        source_path: Path,
        bgm_path: Path | None,
        output_path: Path,
        graph: str,
        audio_label: str | None,
        encoder: str,
        total: float,
    ) -> list[str]:
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            str(source_path),
        ]
        if bgm_path is not None:
            # 曲库曲目普遍短于成片（1~5 分钟），循环铺满片长；
            # 截断由 ``-t total`` 与 ``amix=duration=first`` 兜底。
            cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        cmd.extend(["-filter_complex", graph, "-map", "[vout]"])

        if audio_label is None:
            cmd.append("-an")
        else:
            cmd.extend(
                [
                    "-map",
                    audio_label,
                    "-c:a",
                    "aac",
                    "-b:a",
                    _AUDIO_BITRATE,
                    "-ac",
                    "2",
                    "-ar",
                    str(_AUDIO_SAMPLE_RATE),
                ]
            )

        cmd.extend(self._encoder_args(encoder))
        cmd.extend(
            [
                # 变速后成片时长，同时兜住 setpts 的浮点误差。
                "-t",
                f"{total:.3f}",
                "-movflags",
                "+faststart",
                "-progress",
                "pipe:1",
                "-nostats",
                str(output_path),
            ]
        )
        return cmd

    @staticmethod
    def _encoder_args(encoder: str) -> list[str]:
        """硬件 / 软件编码参数。

        ``h264_videotoolbox`` 走 ``-q:v`` 质量档，**不能**混入 ``-crf``：
        该编码器没有 CRF 概念，传了只会被静默忽略，让人误判画质档位。
        """
        if encoder == "h264_videotoolbox":
            return [
                "-c:v",
                "h264_videotoolbox",
                "-q:v",
                "68",
                "-profile:v",
                "high",
                "-pix_fmt",
                "yuv420p",
            ]
        return [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
        ]

    # ---- 执行与进度 -----------------------------------------------------

    async def _run_with_progress(
        self, cmd: list[str], total: float, on_progress: ProgressHook | None
    ) -> None:
        """执行 ffmpeg，解析 ``-progress pipe:1`` 的 ``out_time_us`` 换算百分比。

        进度按 ``out_time_us / total`` 计算，``total`` 已由调用方按变速倍率
        校准，因此变速片也能线性推进到 100%。stderr 与 stdout 并发收集，
        避免任一侧缓冲写满把子进程卡死。
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise RendererError(f"无法启动 ffmpeg: {exc}") from exc

        assert proc.stdout is not None
        assert proc.stderr is not None
        stderr_task = asyncio.create_task(proc.stderr.read())
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if text.startswith("out_time_us=") and on_progress is not None:
                    try:
                        out_us = int(text.split("=", 1)[1])
                    except (ValueError, IndexError):
                        continue
                    # 99% 封顶，最后的 100% 留给产物校验通过之后。
                    percent = min(99.0, out_us / 1_000_000 / total * 100.0)
                    on_progress(max(0.0, percent), "渲染中")
        finally:
            stderr_b = await stderr_task
            code = await proc.wait()

        if code != 0:
            raise RendererError(
                f"ffmpeg 渲染失败({code}): {stderr_b.decode('utf-8', 'replace')[-_STDERR_TAIL:]}"
            )

    async def _run(self, cmd: list[str]) -> tuple[str, str]:
        """执行探测类命令，返回 (stdout, stderr)。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise RendererError(f"无法启动命令 {cmd[0]}: {exc}") from exc
        stdout_b, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            raise RendererError(
                f"命令失败({proc.returncode}): {' '.join(cmd)}\n"
                f"{stderr_b.decode('utf-8', 'replace')[-_STDERR_TAIL:]}"
            )
        return (
            stdout_b.decode("utf-8", "replace"),
            stderr_b.decode("utf-8", "replace"),
        )

    # ---- 能力探测 -------------------------------------------------------

    def _first_existing_ffmpeg(self) -> str | None:
        """粗探测：返回任一可执行的 ffmpeg（不校验滤镜能力）。

        候选顺序与 :meth:`_require_ffmpeg` 一致（ffmpeg-full 优先），保证
        「状态栏显示的路径」与「真正渲染用的路径」指向同一个二进制。
        """
        for candidate in _FFMPEG_CANDIDATE_PATHS:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        return shutil.which("ffmpeg")

    async def _require_ffmpeg(self) -> str:
        """返回一个具备 ``drawtext`` + ``ass`` 能力的 ffmpeg 路径。

        这是 macOS 上最容易踩的坑：homebrew 默认的 ``ffmpeg`` 构建不带
        libass/libfreetype，``-filters`` 里查不到这两个滤镜，直到拼好滤镜链
        才以 ``No such filter`` 失败。所以这里先按能力筛选候选，全部不满足时
        给出可执行的修复指引，而不是让下游收到一句语焉不详的 filter 报错。
        """
        if self._resolved_ffmpeg is not None and self._filter_names is not None:
            return self._resolved_ffmpeg

        candidates: list[str] = []
        if self._ffmpeg_bin:
            candidates.append(self._ffmpeg_bin)
        else:
            found = shutil.which("ffmpeg")
            candidates.extend(_FFMPEG_CANDIDATE_PATHS)
            if found:
                candidates.append(found)

        seen: set[str] = set()
        missing_reports: list[str] = []
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            if not (Path(candidate).is_file() and os.access(candidate, os.X_OK)):
                continue
            try:
                filters = await self._probe_filters(candidate)
            except RendererError as exc:
                logger.debug("探测 %s 失败: %s", candidate, exc)
                continue
            missing = [name for name in _MANDATORY_FILTERS if name not in filters]
            if missing:
                missing_reports.append(f"{candidate} 缺少 {', '.join(missing)}")
                continue
            self._resolved_ffmpeg = candidate
            self._filter_names = filters
            logger.info("选用 ffmpeg: %s", candidate)
            return candidate

        detail = "；".join(missing_reports) if missing_reports else "未找到可用的 ffmpeg"
        raise RendererError(
            "没有可用的 ffmpeg 可执行文件（渲染需要 drawtext 与 ass 滤镜）。\n"
            f"已检查: {', '.join(sorted(seen)) or '(无)'}\n"
            f"诊断: {detail}\n"
            "修复: brew install ffmpeg-full，或设置环境变量 KCLIP_FFMPEG 指向"
            "带 libass/libfreetype 的 ffmpeg。"
        )

    async def _probe_filters(self, ffmpeg: str) -> frozenset[str]:
        stdout, _ = await self._run([ffmpeg, "-hide_banner", "-filters"])
        names: set[str] = set()
        for line in stdout.splitlines():
            fields = line.split()
            # 有效行形如 " T. drawtext  V->V  Draw text ..."
            if len(fields) >= 3 and "->" in fields[2]:
                names.add(fields[1])
        return frozenset(names)

    async def _select_encoder(self, ffmpeg: str) -> str:
        """探测 ``h264_videotoolbox``，不可用时回退 ``libx264`` 并显式告警。"""
        if self._encoder is not None:
            return self._encoder
        try:
            stdout, _ = await self._run([ffmpeg, "-hide_banner", "-encoders"])
        except RendererError:
            stdout = ""
        if "h264_videotoolbox" in stdout:
            self._encoder = "h264_videotoolbox"
        else:
            self._encoder = "libx264"
            logger.warning("h264_videotoolbox 不可用，回退 libx264 软编")
        return self._encoder

    async def _probe_source(
        self, source_path: Path, ffmpeg: str
    ) -> tuple[bool, float]:
        """返回 ``(是否有音轨, 帧率)``；帧率异常时回退 30。"""
        ffprobe = self._resolve_ffprobe(ffmpeg)
        cmd = [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            str(source_path),
        ]
        try:
            stdout, _ = await self._run(cmd)
        except RendererError as exc:
            raise RendererError(
                f"ffprobe 无法解析源视频 {source_path}: {exc}"
            ) from exc
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RendererError(f"ffprobe 输出无法解析为 JSON: {exc}") from exc

        streams = payload.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video is None:
            raise RendererError(f"源视频不含视频流: {source_path}")
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        fps = _parse_fps(
            video.get("avg_frame_rate") or video.get("r_frame_rate")
        )
        return has_audio, fps if fps > 0 else 30.0

    def _resolve_ffprobe(self, ffmpeg: str) -> str:
        """优先取与 ffmpeg 同目录的 ffprobe，保证两者版本一致。"""
        if self._resolved_ffprobe is not None:
            return self._resolved_ffprobe
        if self._ffprobe_bin:
            self._resolved_ffprobe = self._ffprobe_bin
            return self._resolved_ffprobe
        sibling = Path(ffmpeg).with_name("ffprobe")
        if sibling.is_file() and os.access(sibling, os.X_OK):
            self._resolved_ffprobe = str(sibling)
        elif shutil.which("ffprobe"):
            self._resolved_ffprobe = shutil.which("ffprobe") or "ffprobe"
        else:
            raise RendererError("未找到 ffprobe，无法探测源视频音轨与帧率")
        return self._resolved_ffprobe

    # ---- 字体与文本文件 -------------------------------------------------

    def _resolve_font_file(self) -> Path | None:
        """挑一个同时覆盖中文与韩文的字体文件；都找不到则返回 ``None``。"""
        if self._font_file is not None:
            if self._font_file.is_file():
                return self._font_file
            raise RendererError(f"指定的字体文件不存在: {self._font_file}")
        for candidate in _FONT_CANDIDATES:
            path = Path(candidate)
            if path.is_file():
                return path
        logger.warning(
            "未找到可用的中文字体，drawtext 将使用 ffmpeg 默认字体，"
            "中文/韩文可能显示为方块"
        )
        return None

    def _resolve_fonts_dir(self, font_file: Path | None) -> Path | None:
        """``ass`` 的 ``fontsdir``：显式配置优先，否则用字体文件所在目录。"""
        if self._fonts_dir is not None:
            if self._fonts_dir.is_dir():
                return self._fonts_dir
            raise RendererError(f"指定的字体目录不存在: {self._fonts_dir}")
        if font_file is not None:
            return font_file.parent
        return None

    @staticmethod
    def _write_text_files(
        workdir: Path, frame: FrameConfig
    ) -> dict[str, Path]:
        """把标题 / 水印正文写进工作目录的临时文本文件。

        用临时文件而不是内联 ``text``，是因为内联方式下正文里的换行会直接
        截断 filterchain，``%`` 还会触发表达式展开；写文件则让正文彻底脱离
        filtergraph 语法。返回的路径在 ``render`` 的 ``finally`` 里清理。
        """
        workdir.mkdir(parents=True, exist_ok=True)
        files: dict[str, Path] = {}
        payloads = {
            "title": frame.top_title_text,
            "watermark": frame.watermark_text,
        }
        for key, text in payloads.items():
            if not text.strip():
                continue
            path = workdir / f".render_{key}.txt"
            path.write_text(text, encoding="utf-8")
            files[key] = path
        return files

    @staticmethod
    def _guard_style_conflicts(recipe: RemixRecipe, layout: _Layout) -> None:
        """检查冻结字幕样式与装饰元素是否抢同一块版面，只告警不改样式。

        ``SubtitleStyleConfig`` 描述的是上游已经烧进 ASS 的字幕样式；渲染层
        不重写它，只用它推算底部安全区，确认顶部标题不会压到字幕、底部进度条
        不会切到字。
        """
        style = recipe.subtitle_style
        reserved = _subtitle_reserved_height(style)
        if reserved >= layout.height:
            logger.warning(
                "字幕样式预留高度 %dpx 已超过成片高度 %dpx，请检查 margin_v/font_size",
                reserved,
                layout.height,
            )
        title_bottom = (
            layout.title_y
            + layout.title_size * _count_lines(recipe.frame.top_title_text) * 1.3
        )
        subtitle_top = layout.height - reserved
        if recipe.frame.top_title_text.strip() and title_bottom > subtitle_top:
            logger.warning(
                "顶部标题可能压到字幕区（标题底 %dpx > 字幕顶 %dpx）",
                title_bottom,
                subtitle_top,
            )
        if recipe.effects.progress_bar and style.margin_v < _PROGRESS_BAR_HEIGHT:
            logger.warning(
                "字幕 margin_v=%d 小于进度条高度 %d，进度条会覆盖字幕底部",
                style.margin_v,
                _PROGRESS_BAR_HEIGHT,
            )


def _parse_fps(raw: object) -> float:
    """解析 ffprobe 的帧率分数字符串（如 ``30000/1001``），防御零分母。"""
    if not raw:
        return 0.0
    text = str(raw)
    if text == "0/0":
        return 0.0
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(text)
    except (TypeError, ValueError):
        return 0.0
