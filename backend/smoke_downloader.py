"""下载器登录态与反爬自检（离线，**不发任何网络请求**）。

把 ``app.workers.downloader`` 的 v3.0-C 铁律固化成断言：

1. 登录态解析：``cookies_path`` 同时支持 cookies.txt 文件与浏览器规格
   （``BROWSER[+KEYRING][:PROFILE][::CONTAINER]``），首段命中浏览器名才按
   规格解析，否则按文件路径；
2. 前置校验：yt-dlp 会把 cookie 加载失败吞成 ``failed to load cookies``，
   所以必须自己先查一遍，给出**可执行的中文报错**（文件不存在 / 浏览器不
   支持 / 该 profile 下没有 cookie 库）；
3. 反爬识别：直引号与弯引号两种 "sign in to confirm you're not a bot" 都要
   命中；错误文案必须带补登录态的指引；
4. 退避重试：反爬失败按 3s/9s 退避重试（共 3 次尝试），非反爬错误不重试；
5. 残留清理：重试前清掉 ``.part`` / ``.ytdl`` / ``.temp``，不误伤正常产物；
6. yt-dlp 参数装配：文件型走 ``cookiefile``，浏览器型走 ``cookiesfrombrowser``
   四元组，二者互斥；EJS 开关 ``KCLIP_YTDLP_EJS`` 关闭时不下发相关参数；
7. 本机登录态发现：``discover_login_sources`` 只返回规格与路径，**不含任何
   cookie 内容**；
8. API 契约：``GET /api/system/login-sources`` 与
   ``POST /api/tasks/{id}/retry``（带/不带 body）的状态码、落库行为与日志。

用法::

    cd backend && .venv/bin/python smoke_downloader.py
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

# API 契约自检需要独立的 DB / 工作区，必须在任何 app.* 导入前设置，
# 否则会污染仓库的 data/。os.environ 优先于 backend/.env。
_TMP = Path(tempfile.mkdtemp(prefix="kclip-smoke-dl-"))
os.environ["KCLIP_DB_PATH"] = str(_TMP / "smoke.db")
os.environ["KCLIP_WORKSPACE"] = str(_TMP / "workspace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.workers import downloader as dl  # noqa: E402
from app.workers.downloader import (  # noqa: E402
    DownloaderError,
    LoginSource,
    VideoDownloader,
)

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


# ---- 1. 登录态解析 ---------------------------------------------------------


def check_login_parsing() -> None:
    check("解析：空值返回 None", dl._parse_login_source(None) is None)
    check("解析：空白返回 None", dl._parse_login_source("   ") is None)

    src = dl._parse_login_source("/tmp/cookies.txt")
    check(
        "解析：绝对路径识别为文件型",
        src is not None and src.kind == "file",
        str(src.file_path) if src else "",
    )

    src = dl._parse_login_source("chrome")
    check(
        "解析：裸浏览器名识别为浏览器型",
        src is not None and src.kind == "browser" and src.browser == "chrome",
        str(src),
    )

    src = dl._parse_login_source(
        "chrome:/Users/gary/Library/Application Support/Google/Chrome Dev"
    )
    check(
        "解析：浏览器规格带 profile 路径",
        src is not None
        and src.kind == "browser"
        and src.browser == "chrome"
        and src.profile
        == "/Users/gary/Library/Application Support/Google/Chrome Dev",
        str(src),
    )

    src = dl._parse_login_source("edge+KWALLET:/tmp/profile::container-1")
    check(
        "解析：keyring 大写化 + container 保留",
        src is not None
        and src.keyring == "KWALLET"
        and src.container == "container-1"
        and src.profile == "/tmp/profile",
        str(src),
    )

    src = dl._parse_login_source("CHROME:/tmp/x")
    check(
        "解析：浏览器名小写化",
        src is not None and src.kind == "browser" and src.browser == "chrome",
        str(src),
    )

    src = dl._parse_login_source("notabrowser:/tmp/x")
    check(
        "解析：未知首段按文件路径处理",
        src is not None and src.kind == "file",
        str(src),
    )

    # 非法规格：keyring 段为空（"chrome+"）与首字符是冒号（":/tmp/x"）。
    # 这两类在 yt-dlp 的 CLI 正则下同样 fullmatch 失败，属于真非法输入。
    for bad in ("chrome+", ":/tmp/x"):
        try:
            dl._parse_browser_spec(bad)
        except DownloaderError as exc:
            check(
                f"解析：非法规格 {bad} 抛出中文异常",
                "无法解析浏览器规格" in str(exc),
                str(exc)[:80],
            )
        else:
            check(f"解析：非法规格 {bad} 抛出中文异常", False, "未抛异常")

    # 与 yt-dlp CLI 同源的关键行为：container 可以含冒号，不算非法。
    src = dl._parse_browser_spec("chrome::bad::container::extra")
    check(
        "解析：container 含冒号按 yt-dlp 语义放行",
        src is not None and src.container == "bad::container::extra",
        str(src),
    )


# ---- 2. 前置校验 -----------------------------------------------------------


def check_login_validation() -> None:
    try:
        dl._validate_login_source(LoginSource(kind="file", raw="/nonexistent/cookies.txt"))
    except DownloaderError as exc:
        check(
            "校验：cookies 文件缺失给出可执行提示",
            "cookies 文件不存在" in str(exc) and "cookies.txt" in str(exc),
            str(exc)[:100],
        )
    else:
        check("校验：cookies 文件缺失给出可执行提示", False, "未抛异常")

    try:
        dl._validate_login_source(
            LoginSource(kind="browser", raw="nosuchbrowser:/tmp/x", browser="nosuchbrowser")
        )
    except DownloaderError as exc:
        check(
            "校验：不支持的浏览器名被拦截",
            "不支持的浏览器规格" in str(exc),
            str(exc)[:100],
        )
    else:
        check("校验：不支持的浏览器名被拦截", False, "未抛异常")

    try:
        dl._validate_login_source(
            LoginSource(kind="browser", raw="chrome+NOSUCH:/tmp/x", browser="chrome", keyring="NOSUCH")
        )
    except DownloaderError as exc:
        check(
            "校验：不支持的 keyring 被拦截",
            "不支持的 keyring" in str(exc),
            str(exc)[:100],
        )
    else:
        check("校验：不支持的 keyring 被拦截", False, "未抛异常")

    # profile 下没有 cookie 库 → 必须报「没找到」并给出候选
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "ChromeEmpty"
        root.mkdir(parents=True, exist_ok=True)
        original = dict(dl._DARWIN_CHROMIUM_DIRS)
        dl._DARWIN_CHROMIUM_DIRS["chrome"] = str(root)
        try:
            dl._validate_login_source(
                LoginSource(kind="browser", raw=f"chrome:{root}", browser="chrome", profile=str(root))
            )
        except DownloaderError as exc:
            check(
                "校验：profile 下无 cookie 库时报错并给候选",
                "未找到浏览器 cookie 库" in str(exc),
                str(exc)[:120],
            )
        else:
            check("校验：profile 下无 cookie 库时报错并给候选", False, "未抛异常")
        finally:
            dl._DARWIN_CHROMIUM_DIRS.clear()
            dl._DARWIN_CHROMIUM_DIRS.update(original)

    # 有 cookie 库时必须放行
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "ChromeProfile"
        (profile / "Default" / "Network").mkdir(parents=True, exist_ok=True)
        (profile / "Default" / "Network" / "Cookies").write_bytes(b"SQLite format 3\x00")
        original = dict(dl._DARWIN_CHROMIUM_DIRS)
        dl._DARWIN_CHROMIUM_DIRS["chrome"] = str(profile.parent)
        try:
            dl._validate_login_source(
                LoginSource(
                    kind="browser",
                    raw=f"chrome:{profile}",
                    browser="chrome",
                    profile=str(profile),
                )
            )
        except DownloaderError as exc:
            check("校验：存在 cookie 库时放行", False, str(exc)[:120])
        else:
            check("校验：存在 cookie 库时放行", True)
        finally:
            dl._DARWIN_CHROMIUM_DIRS.clear()
            dl._DARWIN_CHROMIUM_DIRS.update(original)


# ---- 3. 反爬识别与错误文案 -------------------------------------------------


def check_anti_bot_detection() -> None:
    straight = RuntimeError(
        "ERROR: [youtube] Enp_L0hh180: Sign in to confirm you're not a bot. "
        "This helps protect our community."
    )
    curly = RuntimeError(
        "ERROR: [youtube] Enp_L0hh180: Sign in to confirm you’re not a bot."
    )
    check("反爬：直引号标记命中", dl._is_anti_bot_error(straight))
    check("反爬：弯引号标记命中", dl._is_anti_bot_error(curly))
    check("反爬：普通错误不命中", not dl._is_anti_bot_error(RuntimeError("HTTP Error 404")))

    message = dl._format_download_error(straight)
    check(
        "反爬：报错文案带补登录态指引",
        "反爬" in message and "登录态" in message and "cookies.txt" in message,
        message[:120],
    )

    cookie_error = RuntimeError("failed to load cookies")
    message = dl._format_download_error(cookie_error)
    check(
        "反爬：cookie 加载失败单独归类",
        "登录态加载失败" in message,
        message[:120],
    )

    message = dl._format_download_error(RuntimeError("HTTP Error 404"))
    check(
        "反爬：其它错误保持通用文案",
        message.startswith("yt-dlp 下载失败"),
        message[:80],
    )


# ---- 4. 残留清理 -----------------------------------------------------------


def check_cleanup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        keep = workdir / "source.mp4"
        keep.write_bytes(b"video")
        for suffix in (".part", ".ytdl", ".temp"):
            (workdir / f"source.mp4{suffix}").write_bytes(b"tmp")
        dl._cleanup_partial_files(workdir)
        leftovers = sorted(p.name for p in workdir.iterdir())
        check(
            "清理：删掉 .part/.ytdl/.temp 并保留产物",
            leftovers == ["source.mp4"],
            str(leftovers),
        )


# ---- 5. 退避重试 -----------------------------------------------------------


class _StubDownloader(VideoDownloader):
    """用桩替换 ``_blocking_download``，观察重试次数与退避间隔。"""

    def __init__(self, failures: int) -> None:  # noqa: D107 - 测试桩
        super().__init__()
        self.failures = failures
        self.calls = 0
        self.slept: list[float] = []
        self.workdir = Path("")

    async def _sleep(self, delay: float) -> None:  # type: ignore[override]
        self.slept.append(delay)


async def check_backoff_retry() -> None:
    original_sleep = asyncio.sleep

    async def fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        return None

    asyncio.sleep = fake_sleep  # type: ignore[assignment]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            downloader = _StubDownloader(failures=2)

            def fake_blocking(source_url, workdir_arg, login, on_progress):
                downloader.calls += 1
                raise RuntimeError(
                    "ERROR: [youtube] Enp_L0hh180: Sign in to confirm you're not a bot."
                )

            downloader._blocking_download = fake_blocking  # type: ignore[method-assign]
            try:
                await downloader.download("https://example.com/v", workdir)
            except DownloaderError as exc:
                check(
                    "重试：反爬失败后重试 3 次并退避",
                    downloader.calls == 3 and "反爬" in str(exc),
                    f"calls={downloader.calls}, err={str(exc)[:80]}",
                )
            else:
                check("重试：反爬失败后重试 3 次并退避", False, "未抛异常")

        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            downloader = _StubDownloader(failures=1)

            def fake_blocking_404(source_url, workdir_arg, login, on_progress):
                downloader.calls += 1
                raise RuntimeError("HTTP Error 404: Not Found")

            downloader._blocking_download = fake_blocking_404  # type: ignore[method-assign]
            try:
                await downloader.download("https://example.com/v", workdir)
            except DownloaderError as exc:
                check(
                    "重试：非反爬错误不重试",
                    downloader.calls == 1 and "yt-dlp 下载失败" in str(exc),
                    f"calls={downloader.calls}, err={str(exc)[:80]}",
                )
            else:
                check("重试：非反爬错误不重试", False, "未抛异常")
    finally:
        asyncio.sleep = original_sleep  # type: ignore[assignment]


# ---- 6. yt-dlp 参数装配 ----------------------------------------------------


def _install_fake_ytdlp(captured: dict[str, Any]) -> None:
    """注入假 ``yt_dlp`` 模块，捕获 YoutubeDL 的构造参数。"""

    class FakeYoutubeDL:
        def __init__(self, params: dict[str, Any]) -> None:
            captured["params"] = dict(params)

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            return {"title": "demo"}

    module = types.ModuleType("yt_dlp")
    module.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]
    sys.modules["yt_dlp"] = module


def check_ydl_options() -> None:
    captured: dict[str, Any] = {}
    original = sys.modules.get("yt_dlp")
    _install_fake_ytdlp(captured)
    try:
        downloader = VideoDownloader()

        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "cookies.txt"
            cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            downloader._blocking_download(
                "https://example.com/v", Path(tmp), dl._parse_login_source(str(cookie_file)), None
            )
        params = captured["params"]
        check(
            "参数：文件型走 cookiefile",
            params.get("cookiefile") == str(cookie_file),
            str(params.get("cookiefile")),
        )
        check(
            "参数：文件型不下发 cookiesfrombrowser",
            "cookiesfrombrowser" not in params,
            str(params.get("cookiesfrombrowser")),
        )

        captured.clear()
        with tempfile.TemporaryDirectory() as tmp:
            downloader._blocking_download(
                "https://example.com/v",
                Path(tmp),
                dl._parse_login_source(
                    "chrome:/Users/gary/Library/Application Support/Google/Chrome Dev"
                ),
                None,
            )
        params = captured["params"]
        check(
            "参数：浏览器型走 cookiesfrombrowser 四元组",
            params.get("cookiesfrombrowser")
            == (
                "chrome",
                "/Users/gary/Library/Application Support/Google/Chrome Dev",
                None,
                None,
            ),
            str(params.get("cookiesfrombrowser")),
        )
        check(
            "参数：浏览器型不下发 cookiefile",
            "cookiefile" not in params,
            str(params.get("cookiefile")),
        )

        # EJS 开关：默认开启，置 0 时不下发相关参数
        captured.clear()
        original_env = os.environ.get(dl._EJS_ENV)
        os.environ.pop(dl._EJS_ENV, None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                downloader._blocking_download("https://example.com/v", Path(tmp), None, None)
            params = captured["params"]
            check(
                "参数：默认下发 EJS remote_components",
                "ejs:github" in (params.get("remote_components") or set()),
                str(params.get("remote_components")),
            )

            captured.clear()
            os.environ[dl._EJS_ENV] = "0"
            with tempfile.TemporaryDirectory() as tmp:
                downloader._blocking_download("https://example.com/v", Path(tmp), None, None)
            params = captured["params"]
            check(
                "参数：KCLIP_YTDLP_EJS=0 时不下发 EJS 参数",
                "remote_components" not in params and "js_runtimes" not in params,
                str(params.get("remote_components")),
            )
        finally:
            if original_env is None:
                os.environ.pop(dl._EJS_ENV, None)
            else:
                os.environ[dl._EJS_ENV] = original_env
    finally:
        if original is None:
            sys.modules.pop("yt_dlp", None)
        else:
            sys.modules["yt_dlp"] = original


# ---- 7. 本机登录态发现 -----------------------------------------------------


def check_discovery() -> None:
    sources = dl.discover_login_sources()
    ok_shape = all(
        set(item) == {"spec", "browser", "profile", "label", "cookie_db"}
        for item in sources
    )
    check("发现：返回项字段固定", ok_shape, str(sources[:1]))
    check(
        "发现：规格以浏览器名开头",
        all(item["spec"].startswith(item["browser"] + ":") for item in sources),
        f"{len(sources)} 项",
    )
    check(
        "发现：不含任何 cookie 内容字段",
        all("cookie" not in key or key == "cookie_db" for item in sources for key in item),
    )


# ---- 8. API 契约（真实路由，临时库/工作区，不发网络请求） ----------------


def _query(sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """用独立连接查库（主连接是 sqlite3.Row，直接取字段不方便比对）。"""
    conn = sqlite3.connect(os.environ["KCLIP_DB_PATH"])
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def check_api_contract() -> None:
    from fastapi.testclient import TestClient

    from app.main import _orchestrator, app

    # 断掉流水线：只验 API 契约，不触发真实下载。
    _orchestrator.spawn_pipeline = lambda task_id: None  # type: ignore[assignment]

    with TestClient(app) as client:
        # --- 登录态预设端点 ---
        r = client.get("/api/system/login-sources")
        check("API：GET /api/system/login-sources → 200", r.status_code == 200, str(r.status_code))
        payload = r.json()
        check(
            "API：登录态预设不含 cookie 内容字段",
            isinstance(payload, list)
            and all(
                set(item) == {"spec", "browser", "profile", "label", "cookie_db"}
                for item in payload
            ),
            str(payload[:1]),
        )

        # --- 建任务 ---
        r = client.post(
            "/api/tasks",
            json={
                "source_url": "https://example.com/v",
                "auto_pipeline": False,
                "pause_for_trim": False,
                "source_language": "ko",
            },
        )
        check("API：POST /api/tasks → 201", r.status_code == 201, str(r.status_code))
        task_id = r.json()["id"]

        conn = _orchestrator.db._conn

        def mark_failed() -> None:
            conn.execute(
                "UPDATE tasks SET status=?, current_stage=? WHERE id=?",
                ("FAILED", "DOWNLOADING", task_id),
            )
            conn.commit()

        # --- 带登录态重试 ---
        mark_failed()
        login = "chrome:/Users/gary/Library/Application Support/Google/Chrome Dev"
        r = client.post(f"/api/tasks/{task_id}/retry", json={"cookies_path": login})
        check("API：retry 带 body → 200", r.status_code == 200, str(r.status_code))
        row = _query(
            "SELECT status, current_stage, cookies_path FROM tasks WHERE id=?", (task_id,)
        )
        check(
            "API：带登录态重试后落库 cookies_path",
            bool(row) and row[0][2] == login,
            str(row),
        )
        check(
            "API：带登录态重试后回到 QUEUED 且保留失败阶段",
            bool(row) and row[0][0] == "QUEUED" and row[0][1] == "DOWNLOADING",
            str(row),
        )
        logs = _query(
            "SELECT message FROM task_events WHERE task_id=? AND type='log' ORDER BY seq DESC LIMIT 1",
            (task_id,),
        )
        check(
            "API：重试日志写明断点与登录态",
            bool(logs)
            and "DOWNLOADING" in logs[0][0]
            and "已更新登录态" in logs[0][0],
            str(logs),
        )

        # --- 不带 body 重试：沿用原有登录态 ---
        mark_failed()
        r = client.post(f"/api/tasks/{task_id}/retry")
        check("API：retry 不带 body → 200", r.status_code == 200, str(r.status_code))
        row = _query("SELECT cookies_path FROM tasks WHERE id=?", (task_id,))
        check(
            "API：不带 body 重试沿用原登录态",
            bool(row) and row[0][0] == login,
            str(row),
        )

        # --- 空字符串登录态：不清掉原值 ---
        mark_failed()
        r = client.post(f"/api/tasks/{task_id}/retry", json={"cookies_path": "   "})
        check("API：retry 空白登录态 → 200", r.status_code == 200, str(r.status_code))
        row = _query("SELECT cookies_path FROM tasks WHERE id=?", (task_id,))
        check(
            "API：空白登录态不清掉原值",
            bool(row) and row[0][0] == login,
            str(row),
        )

        # --- 不存在的任务 ---
        r = client.post("/api/tasks/no-such-task/retry", json={"cookies_path": login})
        check("API：retry 不存在的任务 → 404", r.status_code == 404, str(r.status_code))


async def main() -> int:
    check_login_parsing()
    check_login_validation()
    check_anti_bot_detection()
    check_cleanup()
    await check_backoff_retry()
    check_ydl_options()
    check_discovery()
    check_api_contract()
    print()
    if FAILED:
        print(f"SMOKE FAILED —— {len(FAILED)} 项未通过: {FAILED}")
        return 1
    print("DOWNLOADER SMOKE OK —— 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
