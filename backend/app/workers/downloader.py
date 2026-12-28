"""视频采集阶段（Stage: DOWNLOADING）。

职责：
1. 用 yt-dlp 下载不超过 1080p 的 MP4，通过 progress_hooks 实时回传下载百分比；
2. 用 ffprobe 提取宽高 / FPS / 时长 / 编码等媒体信息；
3. 用 h264_videotoolbox 硬编快速生成 480p 代理文件 proxy_480p.mp4，供前端
   低开销预览与听音；硬编不可用时回退 libx264 软编并显式告警。

登录态（cookie）来源支持两种写法，由 ``cookies_path`` 承载：
- **cookies.txt 绝对路径**：形如 ``/Users/you/cookies.txt``，文件存在即按
  cookies.txt 处理；
- **浏览器规格**：形如 ``chrome:/Users/you/Library/Application Support/Google/
  Chrome Dev``（语法与 yt-dlp 的 ``--cookies-from-browser
  BROWSER[+KEYRING][:PROFILE][::CONTAINER]`` 一致），由 yt-dlp 直接读取浏览器
  已登录的 cookie 库——这是 YouTube 等站点的反爬拦截（Sign in to confirm
  you're not a bot）的标准解法，且无需在磁盘上留存凭据。

反爬拦截还需要 yt-dlp 的 EJS JS 挑战求解组件（``remote_components=ejs:github``），
由环境变量 ``KCLIP_YTDLP_EJS`` 控制，默认开启；关闭后仅能使用本地已缓存的组件。

yt_dlp 采用函数内延迟导入：本模块顶层不依赖 yt_dlp，使其在仅安装 ffmpeg 的
环境下仍可被导入、对 ffprobe/proxy 逻辑做单测；下载能力在 requirements 安装
后才可用，缺失时抛出带安装指引的明确异常而非隐式 ImportError。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal

logger = logging.getLogger(__name__)

from . import tiktok_subs
from .platform_subs import PlatformSubtitleError, select_source_track

# 进度回调：percent 为 0-100，message 为人类可读的阶段说明。
# 刻意定义为同步签名——yt-dlp 的 progress_hook 运行在工作线程，回调内部需自行
# 用 loop.call_soon_threadsafe 把事件投回事件循环（见 orchestrator 的桥接）。
ProgressHook = Callable[[float, str], None]

# 平台字幕轨抓取：v3.8 只拉 1 条原文轨，不再需要轨间等待；429/临时网络异常退避重试。
_TRACK_RETRY_MAX = 2
_TRACK_RETRY_BACKOFF = (0.5, 1.0)

# 字幕轨文件后缀 / 前缀：定位视频产物时必须排除，绝不能当视频返回。
_SUBTITLE_FILE_SUFFIXES = (".json3", ".vtt", ".srt", ".ass")

# 平台字幕轨抓取的请求头：YouTube 自动字幕接口对非浏览器 UA 会返回空内容。
_SUBTITLE_TRACK_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko,ja,en;q=0.8",
}

# 源视频短边上限（像素）：横屏 1920x1080 与竖屏 1080x1920 的短边都是 1080。
_MAX_SHORT_EDGE = 1080
_PROXY_HEIGHT = 480
_PROXY_V_BITRATE = "1500k"


# ---- 选流（按短边而非 height） -------------------------------------------
#
# yt-dlp 的 `[height<=1080]` 对竖屏视频整体失效：TikTok 竖屏是 1080x1920，
# height=1920 > 1080 会被全部过滤掉。统一改成「短边 ≤ 1080」：横屏取
# 1920x1080，竖屏取 1080x1920。
#
# 实现方式：构造期把 ``params['format']`` 注入 callable（见
# :class:`_ShortEdgeFormatSelector`），等 yt-dlp 拿到真实 formats 后再现算
# spec。之所以不能沿用固定串：yt-dlp 在 ``extract_info(download=False)``
# 阶段就会执行选流并在落空时抛 ``ExtractorError: Requested format is not
# available``，事后重算 spec 救不回来。


def _format_short_edge(fmt: dict[str, Any]) -> int:
    """格式的短边像素数（横竖通吃）；分辨率缺失时返回 0。"""
    try:
        width = int(fmt.get("width") or 0)
        height = int(fmt.get("height") or 0)
    except (TypeError, ValueError):
        return 0
    if width and height:
        return min(width, height)
    return width or height


def _is_video_stream(fmt: dict[str, Any]) -> bool:
    """是否为视频流（纯音频流 vcodec 为 'none'）。"""
    return fmt.get("vcodec") not in (None, "none")


def _has_audio(fmt: dict[str, Any]) -> bool:
    """该流是否自带音轨（acodec 非 none）。"""
    return fmt.get("acodec") not in (None, "none")


def _build_format_spec(
    formats: list[dict[str, Any]], prefer_muxed_h264: bool = False
) -> str:
    """按「短边 ≤1080」算出 yt-dlp 格式选择串。

    返回 yt-dlp 格式语法（如 ``h264_720p_x+audio``），由 yt-dlp 自己完成
    下载与合并，保留它的协议/编码兼容检查。

    规则（与旧固定串 ``bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]``
    语义对齐，只把 height 换成短边）：
    1. 只保留短边 ≤1080 的视频流（无分辨率信息的流不参与排序，避免误选）；
    2. 容器优先 mp4，其次按短边从高到低；同组内保持 yt-dlp 原序（它已按编码
       质量与码率排好序）；
    3. 音频优先 m4a/mp4，其次按码率从高到低；
    4. 有独立视频流（无音轨）时取最高者并叠加最佳音频流（yt-dlp 负责合并）；
    5. ``prefer_muxed_h264=True`` 时优先取「自带音轨的 h264 单文件」——
       TikTok 的 1080p 只提供 h265（bytevc1），而下游只生成 480p 代理片，
       1080p h265 的收益抵不过合并与兼容性成本，720p h264 单文件更稳。
    """
    videos = [f for f in formats if _is_video_stream(f) and _format_short_edge(f)]
    if not videos:
        return "best"
    allowed = [f for f in videos if _format_short_edge(f) <= _MAX_SHORT_EDGE] or videos
    # 容器优先 mp4（对齐旧固定串的 ext=mp4 意图：合并输出 mp4，且下游
    # ffmpeg/proxy 对 mp4 最稳）；组内按短边从高到低。
    mp4s = [f for f in allowed if f.get("ext") == "mp4"]
    allowed = mp4s or allowed
    # list.sort 稳定：同短边保持 yt-dlp 原序。
    allowed.sort(key=lambda f: -_format_short_edge(f))
    standalone = [f for f in allowed if not _has_audio(f)]
    muxed = [f for f in allowed if _has_audio(f)]
    audios = [f for f in formats if not _is_video_stream(f) and _has_audio(f)]

    if prefer_muxed_h264:
        h264 = [
            f
            for f in muxed
            if "h264" in str(f.get("vcodec") or "").lower()
            or "avc" in str(f.get("vcodec") or "").lower()
        ]
        if h264:
            return str(h264[0].get("format_id"))

    # 只有「独立视频流 + 音频流」都在时才走合并；否则宁可退回自带音轨的
    # muxed 单文件，也不选出一条无声的独立视频流。
    if standalone and audios:
        video = standalone[0]
        # 音频优先 m4a/mp4（对齐旧固定串 bestaudio[ext=m4a]），其次码率高者。
        audios = sorted(
            audios,
            key=lambda f: (
                0 if f.get("ext") in ("m4a", "mp4") else 1,
                -float(f.get("abr") or f.get("tbr") or 0 or 0),
            ),
        )
        audio_id = audios[0].get("format_id")
        if audio_id:
            return f"{video.get('format_id')}+{audio_id}"
    if muxed:
        return str(muxed[0].get("format_id"))
    if standalone:
        return str(standalone[0].get("format_id"))
    return "best"


class _ShortEdgeFormatSelector:
    """构造期注入 yt-dlp 的选流器：拿到真实 formats 后现算「短边 ≤1080」spec。

    yt-dlp 在 ``YoutubeDL.__init__`` 里就把 ``params['format']`` 编译成选择器
    （固定串 ``[height<=1080]`` 对竖屏 1080x1920 整体落空），而且
    ``extract_info(download=False)`` 阶段**同样执行选流**并在结果为空时抛
    ``ExtractorError: Requested format is not available``——事后重算救不了。

    这里传 callable：yt-dlp 的 ``_select_formats`` 会把
    ``{'formats', 'has_merged_format', 'incomplete_formats'}`` 交给它，我们用
    真实 formats 现算 spec，再委托 yt-dlp 自己的 ``build_format_selector``
    完成匹配与音视频合并，保留它的协议/编码兼容检查。
    """

    def __init__(self, prefer_muxed_h264: bool = False) -> None:
        self.prefer_muxed_h264 = prefer_muxed_h264
        self.spec: str | None = None
        self._ydl: Any = None

    def attach(self, ydl: Any) -> None:
        """构造完成后回填 yt-dlp 实例（要用它的 build_format_selector）。"""
        self._ydl = ydl

    def __call__(self, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        formats = list(ctx.get("formats") or [])
        spec = _build_format_spec(
            formats, prefer_muxed_h264=self.prefer_muxed_h264
        )
        self.spec = spec
        logger.info("选流计算 %s", spec)
        if self._ydl is None:
            return []
        return list(self._ydl.build_format_selector(spec)(ctx))

# ffmpeg 候选路径：与 workers/renderer.py 的 _FFMPEG_CANDIDATE_PATHS 保持一致，
# macOS 上 homebrew 默认的 ffmpeg 与 ffmpeg-full 是两个不同的安装，前者路径不同，
# 剪裁只依赖编码能力（不需要 drawtext/ass），因此按「路径存在即可用」探测。
_FFMPEG_CANDIDATE_PATHS = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)

# 剪裁时的视频质量档：硬编用 -q:v（量化器），软编用 -crf + -preset。
# 严禁把两套参数混用：videotoolbox 收到 -crf 会直接报错。
_TRIM_VT_Q = "68"
_TRIM_X264_CRF = "18"
_TRIM_X264_PRESET = "veryfast"
_TRIM_AUDIO_BITRATE = "192k"

# 富元数据抽取上限：简介截断字符数、保留标签条数。
_DESCRIPTION_LIMIT = 1500
_TAG_LIMIT = 15

# ---- 登录态（cookie）解析 ------------------------------------------------
#
# `cookies_path` 承载两种写法（与 yt-dlp 的 CLI 语义保持一致）：
#   1. cookies.txt 绝对路径  —— /Users/you/cookies.txt
#   2. 浏览器规格 BROWSER[+KEYRING][:PROFILE][::CONTAINER]
#      —— chrome:/Users/you/Library/Application Support/Google/Chrome Dev
#
# 浏览器规格的正则与 yt_dlp/__init__.py:397-409 的 CLI 解析完全同源
# （fullmatch 语义）：浏览器名不含 `+`/`:`；keyring 用 `+` 分隔；
# profile 用单个 `:`（其后不能再跟 `:`）；container 用 `::`。
_BROWSER_SPEC_RE = re.compile(
    r"(?P<name>[^+:]+)"
    r"(?:\s*\+\s*(?P<keyring>[^:]+))?"
    r"(?:\s*:\s*(?!:)(?P<profile>.+?))?"
    r"(?:\s*::\s*(?P<container>.+))?"
)

# yt_dlp 未安装时的兜底白名单（与 yt_dlp.cookies.SUPPORTED_BROWSERS /
# SUPPORTED_KEYRINGS 一致）；yt_dlp 可导入时以它的白名单为准。
_FALLBACK_BROWSERS = (
    "brave", "chrome", "chromium", "edge", "firefox",
    "opera", "safari", "vivaldi", "whale",
)
# keyring 名称仅在 Linux 上有意义（macOS 走系统钥匙串，无需指定）。
_FALLBACK_KEYRINGS = ("BASICTEXT", "GNOMEKEYRING", "KWALLET", "KWALLET5", "KWALLET6")

# Chromium 系浏览器在 macOS 上的默认配置目录（用户未指定 PROFILE 时的兜底）。
# 与 yt_dlp/cookies.py:_get_chromium_based_browser_settings 的 darwin 分支一致。
_DARWIN_CHROMIUM_DIRS = {
    "brave": "~/Library/Application Support/BraveSoftware/Brave-Browser",
    "chrome": "~/Library/Application Support/Google/Chrome",
    "chromium": "~/Library/Application Support/Chromium",
    "edge": "~/Library/Application Support/Microsoft Edge",
    "opera": "~/Library/Application Support/com.operasoftware.Opera",
    "vivaldi": "~/Library/Application Support/Vivaldi",
    "whale": "~/Library/Application Support/Naver/Whale",
}

# ---- 反爬（bot 校验）识别与退避重试 ---------------------------------------
#
# YouTube 等站点会对匿名/高频请求返回 "Sign in to confirm you're not a bot"。
# 该报错是**限流触发的间歇性失败**（实测同参数连跑可过），因此正确对策是
# 带退避重试，而不是降级 client（降级只会静默拿到 360p）。
# 注意：yt-dlp 报错里的弯引号（you’re）与直引号（you're）两种写法都要匹配。
_ANTI_BOT_MARKERS = (
    "sign in to confirm you're not a bot",
    "sign in to confirm you’re not a bot",
    "this helps protect our community",
)

# 退避重试间隔（秒）。两次重试，总计最多 3 次尝试。
_DOWNLOAD_BACKOFF = (3.0, 9.0)

# EJS（yt-dlp 的 JS 挑战求解组件）开关环境变量。
_EJS_ENV = "KCLIP_YTDLP_EJS"

# Chromium 系浏览器：cookie 库是配置目录下的 SQLite 文件（不是 cookies.txt）。
_CHROMIUM_BASED_BROWSERS = frozenset(
    {"brave", "chrome", "chromium", "edge", "opera", "vivaldi", "whale"}
)

# Chromium 系 cookie 库在配置根下的常见相对路径（新版带 Network 子目录）。
# 先按这些快路径命中，命中不了再退回 os.walk 扫描（兼容自定义 profile 名）。
_COOKIE_DB_RELATIVE_PATHS = (
    "Default/Network/Cookies",
    "Default/Cookies",
    "Profile 1/Network/Cookies",
    "Profile 1/Cookies",
)

# JS 运行时最低版本，与 yt_dlp/utils/_jsruntime.py 的 MIN 常量保持一致。
_JS_RUNTIME_MIN_VERSION = {"deno": (2, 3, 0), "node": (22, 0, 0)}
# JS 运行时候选绝对路径：服务进程（尤其由守护进程拉起时）的 PATH 常不含
# homebrew，必须显式兜底，否则 EJS 挑战求解会因找不到运行时而静默失效。
_JS_RUNTIME_CANDIDATE_PATHS = {
    "deno": ("/opt/homebrew/bin/deno", "/usr/local/bin/deno"),
    "node": ("/opt/homebrew/bin/node", "/usr/local/bin/node"),
}

# 浏览器规格首段（浏览器名）到「配置根目录」的发现规则：用于扫描本机已装
# 浏览器并找出真正带 cookie 库的实例（本机默认的 Google/Chrome 只是空壳，
# 真实 cookie 库在 Chrome Dev 等实例下）。
_BROWSER_DISCOVERY_ROOTS: tuple[tuple[str, str], ...] = (
    ("~/Library/Application Support/Google", "chrome"),
    ("~/Library/Application Support/Microsoft Edge", "edge"),
    ("~/Library/Application Support/BraveSoftware", "brave"),
    ("~/Library/Application Support/Chromium", "chromium"),
    ("~/Library/Application Support/Vivaldi", "vivaldi"),
    ("~/Library/Application Support/com.operasoftware.Opera", "opera"),
    ("~/Library/Application Support/Naver/Whale", "whale"),
)

# cookie 库相对配置根的搜索深度上限（Default/Network/Cookies 在 3 层内）。
_COOKIE_DB_SEARCH_DEPTH = 5


class DownloaderError(RuntimeError):
    """采集阶段的统一异常类型，便于 orchestrator 区分失败来源。"""


def _supported_browsers() -> tuple[str, ...]:
    """yt-dlp 支持的浏览器名；yt_dlp 未安装时退回内置白名单。"""
    try:
        from yt_dlp.cookies import SUPPORTED_BROWSERS

        return tuple(sorted(SUPPORTED_BROWSERS))
    except Exception:  # pragma: no cover - yt_dlp 未安装的环境
        return tuple(sorted(_FALLBACK_BROWSERS))


def _supported_keyrings() -> tuple[str, ...]:
    """yt-dlp 支持的 keyring 名（仅 Linux 有意义，macOS 走系统钥匙串）。"""
    try:
        from yt_dlp.cookies import SUPPORTED_KEYRINGS

        return tuple(sorted(SUPPORTED_KEYRINGS))
    except Exception:  # pragma: no cover - yt_dlp 未安装的环境
        return tuple(sorted(_FALLBACK_KEYRINGS))


def _looks_like_path(value: str) -> bool:
    """判断字符串是否像绝对/相对路径（含路径分隔符）。"""
    return os.sep in value or (os.altsep is not None and os.altsep in value)


def _parse_browser_spec(text: str) -> LoginSource:
    """解析浏览器规格 ``BROWSER[+KEYRING][:PROFILE][::CONTAINER]``。"""
    match = _BROWSER_SPEC_RE.fullmatch(text)
    if match is None:
        raise DownloaderError(
            f"无法解析浏览器规格: {text}"
            "（格式应为 BROWSER[+KEYRING][:PROFILE][::CONTAINER]，"
            "例如 chrome:/Users/you/Library/Application Support/Google/Chrome Dev）"
        )
    browser = (match.group("name") or "").strip().lower()
    keyring = (match.group("keyring") or "").strip().upper() or None
    profile = (match.group("profile") or "").strip() or None
    container = (match.group("container") or "").strip() or None
    if profile and _looks_like_path(profile):
        profile = str(Path(profile).expanduser())
    return LoginSource(
        kind="browser",
        raw=text,
        browser=browser,
        profile=profile,
        keyring=keyring,
        container=container,
    )


def _parse_login_source(raw: str | None) -> LoginSource | None:
    """把 ``cookies_path`` 解析成登录态来源。

    判定顺序：先看首段（到 ``+``/``:`` 之前）是否命中浏览器名——命中即按
    浏览器规格处理，否则按 cookies.txt 文件路径处理。空值返回 ``None``。
    """
    text = (raw or "").strip()
    if not text:
        return None
    head = re.split(r"[+:]", text, maxsplit=1)[0].strip().lower()
    if head in _supported_browsers():
        return _parse_browser_spec(text)
    return LoginSource(kind="file", raw=text, file_path=Path(text).expanduser())


def _chromium_search_root(browser: str, profile: str | None) -> Path | None:
    """按 yt-dlp 语义推导 Chromium 系浏览器的 cookie 库搜索根。

    yt-dlp 的规则是：profile 为路径 → 直接作为搜索根；profile 为名字 →
    拼在默认配置根下；不指定 profile → 用默认配置根。本机默认的
    ``Google/Chrome`` 只是空壳目录，因此必须显式带 profile 路径。
    """
    base_raw = _DARWIN_CHROMIUM_DIRS.get(browser)
    if base_raw is None:
        return None
    base = Path(base_raw).expanduser()
    if not profile:
        return base
    candidate = Path(profile).expanduser()
    if candidate.is_absolute() or _looks_like_path(profile):
        return candidate
    return base / profile


def _find_cookie_db(root: Path, max_depth: int = _COOKIE_DB_SEARCH_DEPTH) -> Path | None:
    """在搜索根下查找 Chromium cookie 库（``Cookies`` 文件）。

    先走常见相对路径快查（避免每次都全量扫描），再退回 ``os.walk``，
    以兼容自定义 profile 名。注意 ``os.walk`` 默认不跟随符号链接，
    因此指向真实实例的软链目录不会被误判为可用——这与 yt-dlp 的
    ``_find_files`` 语义一致。
    """
    if not root.is_dir():
        return None
    for relative in _COOKIE_DB_RELATIVE_PATHS:
        candidate = root / relative
        if candidate.is_file():
            return candidate
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).parts) - root_depth
        if depth >= max_depth:
            dirnames[:] = []
        if "Cookies" in filenames:
            return Path(dirpath) / "Cookies"
    return None


def discover_login_sources() -> list[dict[str, Any]]:
    """扫描本机浏览器，列出真正带 cookie 库的登录态规格。

    供前端「登录态来源」下拉直接选用，避免用户手写浏览器配置路径。
    """
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root_raw, browser in _BROWSER_DISCOVERY_ROOTS:
        root = Path(root_raw).expanduser()
        if not root.is_dir():
            continue
        try:
            children = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for child in children:
            db = _find_cookie_db(child)
            if db is None:
                continue
            spec = f"{browser}:{child}"
            if spec in seen:
                continue
            seen.add(spec)
            found.append(
                {
                    "spec": spec,
                    "browser": browser,
                    "profile": str(child),
                    "label": child.name,
                    "cookie_db": str(db),
                }
            )
    return found


def _validate_login_source(source: LoginSource) -> None:
    """前置校验登录态，把「为什么不行」直接讲清楚。

    yt-dlp 内部把 cookie 加载失败统一吞成 ``failed to load cookies``，真实
    原因（浏览器不支持、目录里没有 cookie 库等）会被丢弃，因此这里必须自己
    先查一遍，给出可执行的中文提示。
    """
    if source.kind == "file":
        path = source.file_path
        if path is None or not path.is_file():
            raise DownloaderError(
                f"cookies 文件不存在: {source.raw}"
                "（请填写 cookies.txt 的绝对路径，可由浏览器扩展导出后指定）"
            )
        return

    browser = source.browser or ""
    browsers = _supported_browsers()
    if browser not in browsers:
        raise DownloaderError(
            f"不支持的浏览器规格: {browser}（可用: {', '.join(browsers)}）"
        )
    if source.keyring:
        keyrings = _supported_keyrings()
        if source.keyring not in keyrings:
            raise DownloaderError(
                f"不支持的 keyring: {source.keyring}（macOS 上不需要指定 keyring）"
            )
    if browser in _CHROMIUM_BASED_BROWSERS and sys.platform == "darwin":
        root = _chromium_search_root(browser, source.profile)
        if root is None or _find_cookie_db(root) is None:
            candidates = discover_login_sources()
            hint = (
                "；本机可用的登录态: " + "，".join(c["spec"] for c in candidates)
                if candidates
                else "；本机未检测到带 cookie 库的浏览器，请先在该浏览器登录目标站点"
            )
            raise DownloaderError(
                f"在 {root} 未找到浏览器 cookie 库{hint}"
            )


def _cleanup_partial_files(workdir: Path) -> None:
    """清理 yt-dlp 遗留的分片临时文件（``.part``/``.ytdl``/``.temp``）。"""
    for path in workdir.glob("*"):
        if path.is_file() and path.suffix in {".part", ".ytdl", ".temp"}:
            try:
                path.unlink()
            except OSError as exc:  # pragma: no cover - 清理失败不阻断下载
                logger.warning("清理残留文件失败 %s: %s", path, exc)


def _is_anti_bot_error(exc: BaseException) -> bool:
    """判断异常是否为站点反爬（bot 校验）拦截。"""
    text = str(exc).lower()
    return any(marker in text for marker in _ANTI_BOT_MARKERS)


def _is_cookie_error(exc: BaseException) -> bool:
    """判断异常是否由 cookie 加载失败引起。"""
    text = str(exc).lower()
    return "failed to load cookies" in text or "cookies database" in text


def _login_hint() -> str:
    """反爬/cookie 失败时给出的可执行提示（含本机已发现的登录态）。"""
    candidates = discover_login_sources()
    if candidates:
        return (
            "请在任务的「登录态」中填写浏览器规格（"
            + "，".join(c["spec"] for c in candidates)
            + "）或 cookies.txt 的绝对路径，然后点击「带登录态断点重试」"
        )
    return (
        "请在任务的「登录态」中填写 cookies.txt 的绝对路径，"
        "或形如 chrome:/Users/you/Library/Application Support/Google/Chrome Dev "
        "的浏览器规格，然后点击「带登录态断点重试」"
    )


def _format_download_error(exc: BaseException) -> str:
    """把 yt-dlp 的原始异常翻译成可执行的中文提示。"""
    if _is_anti_bot_error(exc):
        return f"站点反爬拦截（需登录态）: {exc}。{_login_hint()}"
    if _is_cookie_error(exc):
        return f"登录态加载失败: {exc}。{_login_hint()}"
    return f"yt-dlp 下载失败: {exc}"


def _runtime_version(executable: Path) -> tuple[int, ...] | None:
    """读取 JS 运行时版本（形如 ``(2, 9, 6)``）。"""
    try:
        proc = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = f"{proc.stdout}\n{proc.stderr}"
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", output)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


@lru_cache(maxsize=8)
def _detect_js_runtime(name: str) -> str | None:
    """探测可用的 JS 运行时绝对路径（优先 deno，其次 node）。"""
    candidates = list(_JS_RUNTIME_CANDIDATE_PATHS.get(name, ()))
    found = shutil.which(name)
    if found:
        candidates.append(found)
    minimum = _JS_RUNTIME_MIN_VERSION.get(name, (0, 0, 0))
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        version = _runtime_version(path)
        if version is None or version < minimum:
            logger.warning("JS 运行时 %s 版本过低或不可用，已跳过: %s", name, path)
            continue
        return str(path)
    return None


def _ejs_ydl_options() -> dict[str, Any]:
    """组装 EJS（JS 挑战求解）相关的 yt-dlp 参数。

    默认开启：``remote_components=ejs:github`` 允许在本地缓存缺失时联网补齐
    求解脚本；JS 运行时显式给绝对路径，避免服务进程 PATH 不含 homebrew 时
    挑战求解静默失效。
    """
    if os.environ.get(_EJS_ENV, "").strip().lower() in {"0", "false", "off", "no"}:
        return {}
    options: dict[str, Any] = {"remote_components": {"ejs:github"}}
    for name in ("deno", "node"):
        runtime = _detect_js_runtime(name)
        if runtime:
            options["js_runtimes"] = {name: {"path": runtime}}
            break
    return options


@dataclass(frozen=True)
class LoginSource:
    """解析后的登录态来源。

    kind == "file"：cookies.txt 文件，对应 yt-dlp 的 ``cookiefile``；
    kind == "browser"：浏览器规格，对应 yt-dlp 的 ``cookiesfrombrowser``
    四元组 ``(browser, profile, keyring, container)``。
    """

    kind: Literal["file", "browser"]
    raw: str
    file_path: Path | None = None
    browser: str | None = None
    profile: str | None = None
    keyring: str | None = None
    container: str | None = None


@dataclass(frozen=True)
class MediaInfo:
    """ffprobe 提取的媒体元数据，落库为 TaskResponse.media_info 字典。"""

    width: int
    height: int
    fps: float
    duration: float
    video_codec: str | None
    audio_codec: str | None
    has_audio: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DownloadOutcome:
    """一次下载的产物：落盘源文件路径、原视频标题与富元数据。

    ``metadata`` 是 yt-dlp ``info`` 字典里挑出的可用字段（标题、频道、简介、
    标签、时长），供翻译阶段做「结合视频画面 + 元数据」的看图精翻。
    新增字段带默认值，保持向后兼容。
    """

    source_path: Path
    title: str | None
    metadata: dict[str, Any] = field(default_factory=dict)
    # 平台字幕模式（use_platform_subtitles=True）的产物；默认模式下均为 None/空。
    # platform_source_file 是下载到 workdir 的原文轨文件；v3.8 起不再拉取中文轨，
    # platform_zh_file / platform_zh_ext 仅保留作向前兼容（恒为 None）。
    platform_source_file: Path | None = None
    platform_source_ext: str | None = None
    platform_source_lang: str | None = None
    platform_source_key: str | None = None
    platform_zh_file: Path | None = None
    platform_zh_ext: str | None = None


class VideoDownloader:
    """封装 yt-dlp 下载、ffprobe 探测与代理片生成。"""

    def __init__(
        self,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self._videotoolbox_ok: bool | None = None
        # 二进制路径 → 编码器选择的缓存（不同 ffmpeg 能力可能不同）。
        self._encoder_cache: dict[str, str] = {}

    # ---- 公开原子能力 ---------------------------------------------------

    async def download(
        self,
        source_url: str,
        workdir: Path,
        cookies_path: str | None = None,
        on_progress: ProgressHook | None = None,
        source_language: str = "auto",
        use_platform_subtitles: bool = False,
    ) -> DownloadOutcome:
        """下载源视频到 workdir，返回落盘文件路径与原视频标题。

        ``cookies_path`` 承载登录态：既可以是 cookies.txt 的绝对路径，也可以
        是浏览器规格（``chrome:/path/to/profile``）。遇到站点反爬拦截时按
        退避策略重试；仍失败则抛出带可执行提示的中文异常。
        """
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)

        login = _parse_login_source(cookies_path)
        if login is not None:
            _validate_login_source(login)

        last_error: Exception | None = None
        total_attempts = len(_DOWNLOAD_BACKOFF) + 1
        for attempt in range(total_attempts):
            if attempt:
                delay = _DOWNLOAD_BACKOFF[attempt - 1]
                logger.warning(
                    "下载被站点拦截，%.1f 秒后重试（第 %d/%d 次）: %s",
                    delay,
                    attempt + 1,
                    total_attempts,
                    last_error,
                )
                await asyncio.sleep(delay)
                _cleanup_partial_files(workdir)

            before = {
                p.name: p.stat().st_mtime_ns
                for p in workdir.iterdir()
                if p.is_file()
            }
            try:
                if use_platform_subtitles:
                    title, metadata, platform = await asyncio.to_thread(
                        self._blocking_download_with_platform,
                        source_url,
                        workdir,
                        login,
                        on_progress,
                        source_language,
                    )
                else:
                    title, metadata = await asyncio.to_thread(
                        self._blocking_download, source_url, workdir, login, on_progress
                    )
                    platform = None
            except PlatformSubtitleError as exc:
                # 平台字幕轨缺失/不可解析：直接失败并给出可执行提示，**不**回退
                # 转写或翻译（用户勾选该模式的契约就是「只用平台字幕」）。
                raise DownloaderError(f"平台字幕获取失败：{exc}") from exc
            except DownloaderError:
                raise
            except Exception as exc:  # yt-dlp 内部异常归一化
                last_error = exc
                if _is_anti_bot_error(exc) and attempt < total_attempts - 1:
                    continue
                raise DownloaderError(_format_download_error(exc)) from exc

            source = self._locate_new_file(workdir, before)
            if source is None:
                raise DownloaderError("下载结束但未在工作目录发现新增的视频文件")
            logger.info("下载完成: %s (title=%s)", source, title)
            if platform is None:
                return DownloadOutcome(source_path=source, title=title, metadata=metadata)
            return DownloadOutcome(
                source_path=source,
                title=title,
                metadata=metadata,
                platform_source_file=platform["source_file"],
                platform_source_ext=platform["source_ext"],
                platform_source_lang=platform["source_lang"],
                platform_source_key=platform["source_key"],
                platform_zh_file=None,
                platform_zh_ext=None,
            )

        raise DownloaderError(_format_download_error(last_error)) from last_error

    async def probe(self, video_path: Path) -> MediaInfo:
        """用 ffprobe 读取宽高、FPS、时长与音视频编码。"""
        video_path = Path(video_path)
        if not video_path.is_file():
            raise DownloaderError(f"待探测文件不存在: {video_path}")

        cmd = [
            self.ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(video_path),
        ]
        stdout, _ = await self._run(cmd)
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise DownloaderError(f"ffprobe 输出无法解析为 JSON: {exc}") from exc
        return self._parse_media_info(payload)

    async def make_proxy(
        self,
        source_path: Path,
        proxy_path: Path,
        duration: float | None = None,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """生成 480p 代理 MP4，优先 videotoolbox 硬编，回退 libx264。"""
        source_path = Path(source_path)
        proxy_path = Path(proxy_path)
        proxy_path.parent.mkdir(parents=True, exist_ok=True)

        encoder = await self._select_encoder()
        if encoder == "libx264":
            logger.warning("h264_videotoolbox 不可用，回退 libx264 软编生成代理片")

        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-i",
            str(source_path),
            "-vf",
            f"scale=-2:{_PROXY_HEIGHT}",
            "-c:v",
            encoder,
            "-b:v",
            _PROXY_V_BITRATE,
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            "-progress",
            "pipe:1",
            "-nostats",
            str(proxy_path),
        ]
        await self._run_with_progress(cmd, duration, on_progress, prefix="proxy")
        if not proxy_path.is_file() or proxy_path.stat().st_size == 0:
            raise DownloaderError(f"代理片生成失败或为空: {proxy_path}")
        logger.info("代理片生成完成: %s (encoder=%s)", proxy_path, encoder)
        return proxy_path

    async def trim_video(
        self,
        source_path: Path,
        output_path: Path,
        start: float,
        end: float,
        *,
        has_audio: bool = True,
        duration: float | None = None,
        on_progress: ProgressHook | None = None,
    ) -> Path:
        """精准裁剪出 ``[start, end]`` 区间的视频片段（去广告用）。

        **为什么不用 ``-c copy``**：YouTube MP4 的关键帧间隔常达 2~5 秒，
        直接无损切片会把片头几秒的关键帧一起切进来，造成开头黑屏、音画
        不同步，甚至把正片第一句话截掉。因此这里统一采用「精准寻址 +
        重编码」：``-ss`` 放在 ``-i`` 之前定位起点，配合 ``-t`` 截取时长，
        视频重编码到 h264_videotoolbox（不可用回退 libx264）。

        ``duration`` 为源片总时长（用于把终点夹到片长以内）；裁剪输出时长
        恒为 ``end - start``。
        """
        source_path = Path(source_path)
        output_path = Path(output_path)
        if not source_path.is_file():
            raise DownloaderError(f"待剪裁的源视频不存在: {source_path}")

        if duration is not None and duration > 0:
            end = min(end, duration)
        if start < 0:
            start = 0.0
        clip_len = end - start
        if clip_len <= 0:
            raise DownloaderError(
                f"剪裁区间非法: start={start:.3f}s end={end:.3f}s（终点须晚于起点）"
            )

        ffmpeg = self._resolve_ffmpeg()
        encoder = await self._select_encoder_for(ffmpeg)
        if encoder == "libx264":
            logger.warning("h264_videotoolbox 不可用，回退 libx264 软编剪裁")

        cmd = [
            ffmpeg,
            "-y",
            "-ss",
            f"{start:.3f}",
            "-i",
            str(source_path),
            "-t",
            f"{clip_len:.3f}",
            "-map",
            "0:v:0",
        ]
        if has_audio:
            cmd += ["-map", "0:a?", "-c:a", "aac", "-b:a", _TRIM_AUDIO_BITRATE]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", encoder]
        if encoder == "h264_videotoolbox":
            cmd += ["-q:v", _TRIM_VT_Q]
        else:
            cmd += ["-crf", _TRIM_X264_CRF, "-preset", _TRIM_X264_PRESET]
        cmd += [
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-avoid_negative_ts",
            "make_zero",
            "-progress",
            "pipe:1",
            "-nostats",
        ]

        output_path.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件：ffmpeg 中途失败时不会留下半截产物覆盖真实源片。
        # 注意临时名必须保留原扩展名（*.part.mp4 而非 *.mp4.part）：
        # ffmpeg 靠扩展名推断封装格式，`.part` 结尾会直接报
        # "Unable to find a suitable output format"。
        tmp_path = output_path.with_name(f".{output_path.stem}.part{output_path.suffix}")
        tmp_path.unlink(missing_ok=True)
        try:
            await self._run_with_progress(
                cmd + [str(tmp_path)], clip_len, on_progress, prefix="剪裁"
            )
            if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                raise DownloaderError(f"剪裁产物生成失败或为空: {tmp_path}")
            tmp_path.replace(output_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        logger.info(
            "剪裁完成: %s -> %s (%.3fs ~ %.3fs, encoder=%s)",
            source_path, output_path, start, end, encoder,
        )
        return output_path

    # ---- yt-dlp 阻塞实现（工作线程内执行） ------------------------------

    def _blocking_download(
        self,
        source_url: str,
        workdir: Path,
        login: LoginSource | None,
        on_progress: ProgressHook | None,
    ) -> tuple[str | None, dict[str, Any]]:
        """阻塞下载（工作线程内执行）。

        返回 ``(title, metadata)``：标题为 yt-dlp 提取到的原视频标题；元数据
        为从 ``info`` 字典中安全挑出的标题/频道/简介/标签/时长，供翻译阶段
        作为「结合视频画面 + 元数据」的上下文输入。

        ``login`` 已由调用方解析并校验：文件型走 ``cookiefile``，浏览器型走
        ``cookiesfrombrowser`` 四元组，二者互斥。
        """
        try:
            from yt_dlp import YoutubeDL
        except ImportError as exc:  # 显式安装指引，不暴露裸 ImportError
            raise DownloaderError(
                "未安装 yt_dlp，请先执行 pip install -r backend/requirements.txt"
            ) from exc

        # 独立视频流+音频流会各自触发一次 finished；只让第一次上抛 100%，
        # 第二次静默吞掉，避免前端看到无意义的 100% 闪跳。
        finished_emitted = False

        def hook(data: dict) -> None:
            nonlocal finished_emitted
            if on_progress is None:
                return
            status = data.get("status")
            if status == "finished":
                if finished_emitted:
                    return
                finished_emitted = True
                on_progress(100.0, "流下载完成，等待合并/收尾")
                return
            if status != "downloading":
                return
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes") or 0
            if total:
                on_progress(min(99.0, downloaded / total * 100.0), "正在下载")
            else:
                on_progress(-1.0, "正在下载（总量未知）")

        # 构造期注入 callable 选流器：yt-dlp 拿到真实 formats 后现算「短边 ≤1080」
        # 的 spec。固定串（bestvideo[height<=1080]+...）对竖屏 1080x1920 整体落空，
        # 且 extract_info(download=False) 阶段就会抛「Requested format is not available」。
        selector = _ShortEdgeFormatSelector(
            prefer_muxed_h264=tiktok_subs.is_tiktok_url(source_url)
        )
        ydl_opts: dict[str, Any] = {
            "format": selector,
            "outtmpl": str(workdir / "source.%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [hook],
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "restrictfilenames": True,
            "overwrites": True,
        }
        if login is not None:
            if login.kind == "file":
                assert login.file_path is not None
                ydl_opts["cookiefile"] = str(login.file_path)
            else:
                # yt-dlp 的 cookiesfrombrowser 期望 (name, profile, keyring, container)。
                ydl_opts["cookiesfrombrowser"] = (
                    login.browser,
                    login.profile,
                    login.keyring,
                    login.container,
                )
        # EJS：JS 挑战求解能力。与反爬拦截无关，但缺了它部分站点会直接拒绝。
        ydl_opts.update(_ejs_ydl_options())

        with YoutubeDL(ydl_opts) as ydl:
            selector.attach(ydl)
            # 先取元数据，再按实际 formats 算「短边 ≤1080」的选流串，最后下载。
            # 一次性 extract_info(download=True) 无法做这件事：竖屏 1080x1920 在
            # 固定格式语法下会被 [height<=1080] 全部过滤掉（TikTok 竖屏即此情况）。
            info = ydl.extract_info(source_url, download=False)
            if not isinstance(info, dict):
                return None, {}
            self._apply_format_spec(ydl, info, source_url)
            process = getattr(ydl, "process_ie_result", None)
            if callable(process):
                result = process(info, download=True)
                if isinstance(result, dict):
                    info = result
            else:  # 旧版 / 桩实现没有 process_ie_result：退回一次性下载
                info = ydl.extract_info(source_url, download=True)
        title = info.get("title")
        title = str(title) if title else None
        return title, self._extract_metadata(info)

    def _blocking_download_with_platform(
        self,
        source_url: str,
        workdir: Path,
        login: LoginSource | None,
        on_progress: ProgressHook | None,
        source_language: str = "auto",
    ) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
        """平台字幕模式（v3.8）：下载视频 **并且** 只抓取 1 条原文轨。

        与 :meth:`_blocking_download` 复用同一套 yt-dlp 参数装配：先
        ``extract_info(download=False)`` → :func:`select_source_track` 选原文轨
        （人工字幕优先）→ 仅把这一条轨写到 ``platform_source.<ext>`` → 校验非空
        → ``process_ie_result(download=True)`` 下载视频。不拉取 zh-Hans 轨（原文
        将由百炼大模型精翻）。找不到原文轨时抛 :class:`PlatformSubtitleError`
        （经 :meth:`download` 归一为 ``DownloaderError``，前端任务直接失败）。
        """
        try:
            from yt_dlp import YoutubeDL
        except ImportError as exc:
            raise DownloaderError(
                "未安装 yt_dlp，请先执行 pip install -r backend/requirements.txt"
            ) from exc

        finished_emitted = False

        def hook(data: dict) -> None:
            nonlocal finished_emitted
            if on_progress is None:
                return
            status = data.get("status")
            if status == "finished":
                if finished_emitted:
                    return
                finished_emitted = True
                on_progress(100.0, "流下载完成，等待合并/收尾")
                return
            if status != "downloading":
                return
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes") or 0
            if total:
                on_progress(min(99.0, downloaded / total * 100.0), "正在下载")
            else:
                on_progress(-1.0, "正在下载（总量未知）")

        selector = _ShortEdgeFormatSelector(
            prefer_muxed_h264=tiktok_subs.is_tiktok_url(source_url)
        )
        ydl_opts: dict[str, Any] = {
            "format": selector,
            "outtmpl": str(workdir / "source.%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [hook],
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "restrictfilenames": True,
            "overwrites": True,
        }
        if login is not None:
            if login.kind == "file":
                assert login.file_path is not None
                ydl_opts["cookiefile"] = str(login.file_path)
            else:
                ydl_opts["cookiesfrombrowser"] = (
                    login.browser,
                    login.profile,
                    login.keyring,
                    login.container,
                )
        ydl_opts.update(_ejs_ydl_options())

        with YoutubeDL(ydl_opts) as ydl:
            selector.attach(ydl)
            # Fail-Fast（v3.8）：先只取元数据，只选并校验好 1 条原文轨后即下载视频。
            # 不再拉取 zh-Hans 轨，省去第二次请求与轨间等待，降低 429 概率。
            info = ydl.extract_info(source_url, download=False)
            if not isinstance(info, dict):
                raise DownloaderError("平台字幕获取失败：yt-dlp 未返回视频信息")
            if tiktok_subs.is_tiktok_url(source_url):
                # TikTok 的字幕不在 yt-dlp 的 subtitles 桶里（TikTokIE 依赖 app API
                # 的 interaction_stickers 才拿得到，匿名 web 路径恒为空），只能直接
                # 解析视频页里的 __UNIVERSAL_DATA_FOR_REHYDRATION__ 数据块。
                (
                    source_file,
                    source_ext,
                    source_lang,
                    source_key,
                ) = self._fetch_tiktok_track(source_url, workdir, source_language)
            else:
                tracks = select_source_track(info, source_language)
                source_file = workdir / f"platform_source.{tracks.source_ext}"
                self._write_track(ydl, tracks.source_entry, source_file, info)
                source_ext = tracks.source_ext
                source_lang = tracks.source_lower
                source_key = tracks.source_key
            self._validate_track_file(source_file)
            # 原文轨落盘且非空后，才真正下载视频（选流按实际 formats 重算）。
            self._apply_format_spec(ydl, info, source_url)
            result = ydl.process_ie_result(info, download=True)
            if isinstance(result, dict):
                info = result
        title = info.get("title")
        title = str(title) if title else None
        platform = {
            "source_file": source_file,
            "source_ext": source_ext,
            "source_lang": source_lang,
            "source_key": source_key,
        }
        return title, self._extract_metadata(info), platform

    @staticmethod
    def _apply_format_spec(ydl: Any, info: dict[str, Any], source_url: str) -> str:
        """按实际 formats 重算选流串并注入 yt-dlp 实例，返回最终选流串。

        yt-dlp 在构造时就把 ``format`` 编译成选择器，所以这里要同时改
        ``params['format']`` 与实例上的 ``format_selector``，让后续
        ``process_ie_result`` 用新选择器。
        """
        formats = info.get("formats")
        if not isinstance(formats, list):
            formats = []
        spec = _build_format_spec(
            formats, prefer_muxed_h264=tiktok_subs.is_tiktok_url(source_url)
        )
        params = getattr(ydl, "params", None)
        if isinstance(params, dict):
            params["format"] = spec
        builder = getattr(ydl, "build_format_selector", None)
        if callable(builder):
            ydl.format_selector = builder(spec)
        logger.info("选流 %s -> %s", source_url, spec)
        return spec

    @staticmethod
    def _fetch_tiktok_track(
        source_url: str, workdir: Path, source_language: str
    ) -> tuple[Path, str, str, str]:
        """抓取 TikTok 原文轨并落盘，返回 (文件, 扩展名, 语种, 原始语种名)。"""
        tracks = tiktok_subs.fetch_tracks(source_url)
        track = tiktok_subs.select_track(tracks, source_language)
        text = tiktok_subs.fetch_track_text(track)
        if not text.strip():
            raise PlatformSubtitleError(f"TikTok 字幕轨内容为空: {track.lang_name}")
        target = workdir / f"platform_source.{track.ext}"
        target.write_text(text, encoding="utf-8")
        return target, track.ext, track.lang or "auto", track.lang_name

    @staticmethod
    def _is_retryable_track_error(exc: BaseException) -> bool:
        """字幕轨拉取异常是否属于可重试的临时错误（HTTP 429 / 网络抖动）。"""
        code = getattr(exc, "code", None)
        if isinstance(code, int) and (code == 429 or 500 <= code < 600):
            return True
        status = getattr(exc, "status", None)
        if isinstance(status, int) and (status == 429 or 500 <= status < 600):
            return True
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            # urllib.error.URLError 是 OSError 子类；排除 HTTPError（上面按 code 判定）。
            code_attr = getattr(exc, "code", None)
            if isinstance(code_attr, int):
                return code_attr == 429 or 500 <= code_attr < 600
            return True
        text = str(exc).lower()
        return any(
            marker in text
            for marker in (
                "429",
                "too many requests",
                "timed out",
                "timeout",
                "temporary failure",
                "connection reset",
                "connection aborted",
                "remote end closed",
                "bad gateway",
                "service unavailable",
            )
        )

    @staticmethod
    def _validate_track_file(path: Path) -> None:
        """校验已落盘的字幕轨非空且可解析出至少一条 cue。"""
        try:
            body = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise PlatformSubtitleError(f"平台字幕轨读取失败: {path.name} ({exc})") from exc
        if not body.strip():
            raise PlatformSubtitleError(f"平台字幕轨内容为空: {path.name}")
        try:
            from .platform_subs import parse_track_file

            cues = parse_track_file(path)
        except PlatformSubtitleError:
            raise
        if not cues:
            raise PlatformSubtitleError(f"平台字幕轨解析结果为空: {path.name}")

    @staticmethod
    def _write_track(
        ydl: Any, entry: dict[str, Any], target: Path, info: dict[str, Any]
    ) -> None:
        """把一条字幕轨 entry 落到 target：优先 data（内联），否则按 url 下载。

        HTTP 429 / 临时网络异常退避重试最多 2 次；响应体为空直接抛
        :class:`PlatformSubtitleError`（不重试、不写出空文件）。
        """
        data = entry.get("data")
        if isinstance(data, str):
            if not data.strip():
                raise PlatformSubtitleError(f"平台字幕轨内容为空: {target.name}")
            target.write_text(data, encoding="utf-8")
            return
        url = entry.get("url")
        if not url:
            raise PlatformSubtitleError("平台字幕轨条目既无内联数据也无下载地址")
        # YoutubeDL.urlopen 走同一套 cookie/UA/代理配置，YouTube 自动字幕轨需要。
        # urlopen 期望 yt-dlp 的 Request 对象（字符串在部分版本会直接 TypeError）。
        request: Any = url
        try:
            from yt_dlp.utils import sanitized_Request

            request = sanitized_Request(url, headers=_SUBTITLE_TRACK_HEADERS)
        except Exception:  # noqa: BLE001 - 退化为裸 URL（旧版本/桩实现可能接受）
            request = url
        urlopen = getattr(ydl, "urlopen", None)
        if not callable(urlopen):
            # 兜底（极老的桩/无 urlopen）：交给 yt-dlp 的下载接口不现实，直接失败。
            raise PlatformSubtitleError("当前 yt-dlp 实例不支持 urlopen，无法下载平台字幕轨")
        last_exc: BaseException | None = None
        for attempt in range(_TRACK_RETRY_MAX + 1):
            try:
                response = urlopen(request)
                try:
                    payload = response.read()
                finally:
                    close = getattr(response, "close", None)
                    if callable(close):
                        close()
                raw = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
                if not raw.strip():
                    raise PlatformSubtitleError(f"平台字幕轨响应体为空: {target.name}")
                target.write_bytes(raw)
                return
            except PlatformSubtitleError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < _TRACK_RETRY_MAX and VideoDownloader._is_retryable_track_error(exc):
                    delay = _TRACK_RETRY_BACKOFF[min(attempt, len(_TRACK_RETRY_BACKOFF) - 1)]
                    logger.warning(
                        "字幕轨拉取失败（%s），%.1fs 后重试（第 %d/%d 次）: %s",
                        target.name, delay, attempt + 1, _TRACK_RETRY_MAX + 1, exc,
                    )
                    time.sleep(delay)
                    continue
                raise PlatformSubtitleError(
                    f"平台字幕轨拉取失败: {target.name} ({exc})"
                ) from exc
        raise PlatformSubtitleError(  # pragma: no cover - 循环内必抛
            f"平台字幕轨拉取失败: {target.name} ({last_exc})"
        )

    @staticmethod
    def _extract_metadata(info: dict) -> dict[str, Any]:
        """从 yt-dlp 的 ``info`` 字典中安全提取富元数据。

        只取字符串/数值/列表类型的稳定字段，缺失一律跳过；简介截断到 1500
        字符并压缩连续空行，标签只留前 15 个，避免把整段 HTML 描述塞进
        翻译阶段 prompt。
        """
        meta: dict[str, Any] = {}

        title = info.get("title")
        if title:
            meta["title"] = str(title)

        channel = info.get("channel") or info.get("uploader")
        if channel:
            meta["channel"] = str(channel)

        description = info.get("description")
        if description:
            text = str(description)[:_DESCRIPTION_LIMIT]
            # 压缩连续空行：韩综简介常带大段 \n\n，喂给模型纯属浪费 token。
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            if text:
                meta["description"] = text

        tags = info.get("tags")
        if isinstance(tags, list):
            cleaned = [str(tag) for tag in tags[:_TAG_LIMIT] if tag is not None]
            if cleaned:
                meta["tags"] = cleaned

        duration = info.get("duration")
        if duration is not None:
            try:
                meta["duration"] = float(duration)
            except (TypeError, ValueError):
                pass

        return meta

    # ---- ffprobe 解析 ---------------------------------------------------

    @staticmethod
    def _parse_media_info(payload: dict) -> MediaInfo:
        streams = payload.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if video is None:
            raise DownloaderError("ffprobe 未发现视频流，无法处理该素材")

        width = int(video.get("width") or 0)
        height = int(video.get("height") or 0)
        fps = _parse_fraction(video.get("avg_frame_rate") or video.get("r_frame_rate"))
        duration = _parse_float(payload.get("format", {}).get("duration"))
        if duration <= 0:
            duration = _parse_float(video.get("duration"))

        if width <= 0 or height <= 0:
            raise DownloaderError(f"ffprobe 报告非法分辨率: {width}x{height}")
        return MediaInfo(
            width=width,
            height=height,
            fps=round(fps, 3),
            duration=round(duration, 3),
            video_codec=video.get("codec_name"),
            audio_codec=audio.get("codec_name") if audio else None,
            has_audio=audio is not None,
        )

    # ---- ffmpeg 编码器探测与进度 ---------------------------------------

    def _resolve_ffmpeg(self) -> str:
        """解析一个可用的 ffmpeg 路径。

        候选顺序与 workers/renderer.py 的 ``_FFMPEG_CANDIDATE_PATHS`` 一致
        （ffmpeg-full 优先），剪裁只用编码能力、不需要 drawtext/ass，因此
        「路径存在且可执行」即可采用；全部落空时回退 ``shutil.which(self.ffmpeg_bin)``。
        """
        for candidate in _FFMPEG_CANDIDATE_PATHS:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        found = shutil.which(self.ffmpeg_bin)
        if found:
            return found
        raise DownloaderError(f"未找到 ffmpeg 可执行文件: {self.ffmpeg_bin}")

    async def _select_encoder_for(self, ffmpeg_bin: str) -> str:
        """探测指定 ffmpeg 是否支持 h264_videotoolbox，不可用回退 libx264。

        结果按二进制路径缓存，避免同一路径重复拉起进程。
        """
        cached = self._encoder_cache.get(ffmpeg_bin)
        if cached is not None:
            return cached
        stdout, _ = await self._run([ffmpeg_bin, "-hide_banner", "-encoders"])
        encoder = "h264_videotoolbox" if "h264_videotoolbox" in stdout else "libx264"
        self._encoder_cache[ffmpeg_bin] = encoder
        return encoder

    async def _select_encoder(self) -> str:
        """探测 h264_videotoolbox 是否可用，结果缓存；失败回退 libx264。"""
        if self._videotoolbox_ok is not None:
            return "h264_videotoolbox" if self._videotoolbox_ok else "libx264"
        if shutil.which(self.ffmpeg_bin) is None:
            raise DownloaderError(f"未找到 ffmpeg 可执行文件: {self.ffmpeg_bin}")
        stdout, _ = await self._run(
            [self.ffmpeg_bin, "-hide_banner", "-encoders"]
        )
        self._videotoolbox_ok = "h264_videotoolbox" in stdout
        return "h264_videotoolbox" if self._videotoolbox_ok else "libx264"

    async def _run_with_progress(
        self,
        cmd: list[str],
        duration: float | None,
        on_progress: ProgressHook | None,
        prefix: str,
    ) -> None:
        """执行 ffmpeg 并解析 -progress pipe:1 的 key=value 输出。"""
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if on_progress and text.startswith("out_time_us=") and duration:
                try:
                    out_us = int(text.split("=", 1)[1])
                    percent = min(99.0, (out_us / 1_000_000) / duration * 100.0)
                    on_progress(max(0.0, percent), f"{prefix} 转码中")
                except (ValueError, ZeroDivisionError):
                    pass
        stderr = await proc.stderr.read() if proc.stderr else b""
        code = await proc.wait()
        if code != 0:
            raise DownloaderError(
                f"ffmpeg 退出码 {code}: {stderr.decode('utf-8', 'replace')[-800:]}"
            )

    # ---- 通用 subprocess 与文件定位 -------------------------------------

    async def _run(self, cmd: list[str]) -> tuple[str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        if proc.returncode != 0:
            raise DownloaderError(
                f"命令失败({proc.returncode}): {' '.join(cmd)}\n"
                f"{stderr_b.decode('utf-8', 'replace')[-800:]}"
            )
        return stdout_b.decode("utf-8", "replace"), stderr_b.decode("utf-8", "replace")

    @staticmethod
    def _locate_new_file(
        workdir: Path, before: set[str] | dict[str, int]
    ) -> Path | None:
        """下载后定位本次新增/更新的视频文件，优先 mp4，排除字幕与临时分片。

        ``before`` 可以是名字集合（旧调用）或 ``name -> mtime_ns`` 快照（新调用）：
        重试覆盖写入旧 ``source.mp4`` 时名字没变，靠 mtime 变化识别它仍是本次产物；
        下载前已存在且 mtime 未变的老文件不会被当成本次结果。字幕文件
        （.json3/.vtt/.srt/.ass 及 ``platform_*``）一律排除，绝不误选。
        """
        if isinstance(before, dict):
            before_names = set(before)
            before_mtimes = before
        else:
            before_names = set(before)
            before_mtimes = {}

        def _is_subtitle(path: Path) -> bool:
            return (
                path.name.startswith("platform_")
                or path.suffix.lower() in _SUBTITLE_FILE_SUFFIXES
            )

        candidates: list[Path] = []
        updated_sources: list[Path] = []
        for p in workdir.iterdir():
            if not p.is_file():
                continue
            if (
                p.name.startswith(".")
                or p.name.endswith((".part", ".ytdl", ".temp"))
                or p.name == "proxy_480p.mp4"
                or _is_subtitle(p)
            ):
                continue
            try:
                mtime_ns = p.stat().st_mtime_ns
            except OSError:
                continue
            is_new = p.name not in before_names
            updated = (
                p.name in before_mtimes and mtime_ns != before_mtimes[p.name]
            )
            if not (is_new or updated):
                continue
            candidates.append(p)
            if p.name.startswith("source."):
                updated_sources.append(p)

        pool = updated_sources or candidates
        if not pool:
            return None
        mp4 = [p for p in pool if p.suffix.lower() == ".mp4"]
        if mp4:
            return sorted(mp4, key=lambda p: p.stat().st_size, reverse=True)[0]
        if candidates and pool is not candidates:
            # source.* 不是 mp4（如 webm）时仍优先本次更新过的 source.*。
            return max(pool, key=lambda p: p.stat().st_size)
        return max(candidates, key=lambda p: p.stat().st_size)


def _parse_fraction(raw: str | None) -> float:
    """解析 ffprobe 的帧分数字符串（如 '30000/1001'），防御零分母。"""
    if not raw or raw == "0/0":
        return 0.0
    if "/" in raw:
        num, den = raw.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f else 0.0
    return _parse_float(raw)


def _parse_float(raw: object) -> float:
    try:
        return float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
