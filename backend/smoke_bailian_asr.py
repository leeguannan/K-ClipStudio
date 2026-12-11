#!/usr/bin/env python3
"""云端 ASR（百炼 qwen3-asr-flash-filetrans + VPS 音频中转）离线烟雾测试。

全离线：不连真实百炼、不连真实 VPS、不上传任何真实素材。
起三个本地 HTTP 服务：

1. **中转服务**（复用 ``deploy/vps_asr_relay.py`` 的真实实现）——
   验证鉴权、UUID 直链、HEAD/GET/Range、路径穿越拦截、删除与 TTL 清理；
2. **百炼 mock**——模拟 ``提交 → 轮询(RUNNING → SUCCEEDED) → 下载结果``；
3. **失败模式 mock**——轮询直接 FAILED，用来验证「百炼失败时 VPS 临时文件
   仍然被删除」与「异常文本不含密钥」。

被测代码：``app.workers.asr.BailianFileTransASR`` / ``resolve_asr_engine`` /
``app.orchestrator.build_source_prompt`` / ``Orchestrator._build_asr_prompt``。

运行：``cd backend && .venv/bin/python smoke_bailian_asr.py``
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import struct
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(REPO_ROOT / "deploy"))

import httpx  # noqa: E402

# 本机的透明代理（Clash Verge 等）会把 127.0.0.1 的请求也劫持走代理，
# 于是「服务端直接掐断连接」会被代理转成 502 HTTP 响应，测不到
# httpx.HTTPError 这条真实网络异常分支。给 httpx（trust_env 默认 True）
# 指明本地地址直连，才能验到「连接被掐断 → HTTPError → ASRError」。
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

import vps_asr_relay  # noqa: E402
from app.orchestrator import Orchestrator, build_source_prompt  # noqa: E402
from app.schemas import TaskResponse, TaskStatus  # noqa: E402
from app.workers import asr as asr_mod  # noqa: E402
from app.workers.asr import (  # noqa: E402
    ASR_ENGINE_BAILIAN,
    ASR_ENGINE_MLX,
    ASRError,
    BailianFileTransASR,
    resolve_asr_engine,
)

FAILED: list[str] = []
RELAY_TOKEN = "relay-token-for-smoke-0123456789"
API_KEY = "sk-smoke-bailian-key-DO-NOT-LEAK"


def check(condition: bool, message: str) -> None:
    """记录一条检查结果。"""
    if condition:
        print(f"ok   - {message}")
    else:
        print(f"FAIL - {message}")
        FAILED.append(message)


# ---- 中转服务 ---------------------------------------------------------------


def start_relay(tmp_dir: Path, **overrides: Any) -> tuple[Any, vps_asr_relay.RelayConfig, str]:
    """在回环地址上起一个中转服务，返回 ``(server, config, base_url)``。"""
    params: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 0,
        "token": RELAY_TOKEN,
        "public_base_url": "",
        "tmp_dir": str(tmp_dir),
        "ttl_seconds": 1,
        "cleanup_interval": 3600,
        "max_bytes": 1024 * 1024,
        "allowed_exts": ("mp3", "wav", "m4a"),
    }
    params.update(overrides)
    config = vps_asr_relay.RelayConfig(**params)
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    server = vps_asr_relay.RelayServer(("127.0.0.1", 0), config)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = server.server_address[1]
    return server, config, f"http://127.0.0.1:{port}"


def stop_relay(server: Any) -> None:
    server.shutdown()
    server.server_close()


# ---- 百炼 mock --------------------------------------------------------------


TRANSCRIPT_PAYLOAD: dict[str, Any] = {
    "transcripts": [
        {
            "channel_id": 0,
            "content_duration_in_milliseconds": 8000,
            "sentences": [
                {
                    "begin_time": 1000,
                    "end_time": 3000,
                    "text": "안녕하세요.",
                    "words": [
                        {"word": "안녕하세요", "begin_time": 1000, "end_time": 2800, "punctuation": "."},
                        {"word": "반갑습니다", "begin_time": 2900, "end_time": 3000, "punctuation": "."},
                    ],
                },
                {
                    "begin_time": 4000,
                    "end_time": 6000,
                    "text": "こんにちは、世界。",
                    "words": [
                        {"word": "こんにちは", "begin_time": 4000, "end_time": 5000, "punctuation": "、"},
                        {"word": "世界", "begin_time": 5100, "end_time": 5900, "punctuation": "。"},
                    ],
                },
            ],
        }
    ]
}


#: 百炼 ``qwen3-asr-flash-filetrans`` **真实返回口径**：``words[]`` 里的词文本键是
#: ``"text"``（不是旧口径的 ``"word"``）。段级 text 覆盖整句（0~6000ms），
#: 而词级时间戳只到 5000ms——这样「words 是否被正确读到」无法靠段级兜底蒙混：
#: 读不到 words 时会退化成整段一条（0~6.0s），读到才能切成 3.5s 规则的两条。
TRANSCRIPT_PAYLOAD_TEXT_KEY: dict[str, Any] = {
    "transcripts": [
        {
            "channel_id": 0,
            "content_duration_in_milliseconds": 6000,
            "sentences": [
                {
                    "begin_time": 0,
                    "end_time": 6000,
                    "text": "안녕하세요.오늘밤이?",
                    "words": [
                        {"text": "안녕", "begin_time": 0, "end_time": 1200, "punctuation": ""},
                        {
                            "text": "하세요",
                            "begin_time": 1200,
                            "end_time": 2400,
                            "punctuation": ".",
                        },
                        {"text": "오늘", "begin_time": 2400, "end_time": 3600, "punctuation": ""},
                        {
                            "text": "밤이",
                            "begin_time": 3600,
                            "end_time": 5000,
                            "punctuation": "?",
                        },
                    ],
                }
            ],
        }
    ]
}


class _MockBailianHandler(BaseHTTPRequestHandler):
    """模拟百炼异步 ASR 接口。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
        return

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @property
    def state(self) -> dict[str, Any]:
        return self.server.state  # type: ignore[attr-defined]

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if self.state["mode"] == "network_error":
            # 直接掐断连接，不回任何响应 → 客户端侧触发 httpx.HTTPError。
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:  # pragma: no cover - 关闭失败无需处理
                pass
            return
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {}
        self.state["submit_payloads"].append(payload)
        self.state["submit_headers"].append(dict(self.headers))
        if self.state["mode"] == "reject_context":
            # 第一次带 context 提交 → 400，逼客户端剥离 context 重试。
            if "context" in (payload.get("input") or {}):
                self._json(400, {"code": "InvalidParameter", "message": "context not supported"})
                return
        self.state["poll_count"] = 0
        self._json(200, {"output": {"task_id": "task-smoke-1", "task_status": "PENDING"}})

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path.startswith("/api/v1/tasks/"):
            self.state["poll_count"] += 1
            self.state["files_during_poll"] = sorted(
                p.name for p in Path(self.state["relay_tmp_dir"]).glob("*")
            )
            if self.state["mode"] == "fail":
                self._json(
                    200,
                    {
                        "output": {
                            "task_id": "task-smoke-1",
                            "task_status": "FAILED",
                            "message": (
                                f"boom {self.state['relay_token']} {self.state['api_key']}"
                            ),
                        }
                    },
                )
                return
            if self.state["poll_count"] < 2:
                self._json(
                    200,
                    {"output": {"task_id": "task-smoke-1", "task_status": "RUNNING"}},
                )
                return
            base = f"http://127.0.0.1:{self.server.server_address[1]}"
            self._json(
                200,
                {
                    "output": {
                        "task_id": "task-smoke-1",
                        "task_status": "SUCCEEDED",
                        "results": [{"transcription_url": f"{base}/result.json"}],
                    }
                },
            )
            return
        if path == "/result.json":
            body = json.dumps(
                self.state["transcript_payload"], ensure_ascii=False
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json(404, {"code": "NotFound"})


def start_mock(
    mode: str = "ok",
    relay_tmp_dir: Path = Path("."),
    transcript_payload: dict[str, Any] | None = None,
) -> tuple[Any, str, dict[str, Any]]:
    """起一个百炼 mock，返回 ``(server, base_url, state)``。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockBailianHandler)
    server.daemon_threads = True
    state: dict[str, Any] = {
        "mode": mode,
        "poll_count": 0,
        "submit_payloads": [],
        "submit_headers": [],
        "files_during_poll": [],
        "relay_tmp_dir": str(relay_tmp_dir),
        "relay_token": RELAY_TOKEN,
        "api_key": API_KEY,
        "transcript_payload": (
            TRANSCRIPT_PAYLOAD if transcript_payload is None else transcript_payload
        ),
    }
    server.state = state  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}", state


def stop_mock(server: Any) -> None:
    server.shutdown()
    server.server_close()


# ---- 辅助 -------------------------------------------------------------------


def make_wav(path: Path, seconds: float = 1.0, rate: int = 16000) -> Path:
    """生成一段 16kHz 单声道 WAV（假音频，只为喂给 ffmpeg 压缩）。"""
    import math

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        count = int(rate * seconds)
        frames = b"".join(
            struct.pack("<h", int(9000 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(count)
        )
        wf.writeframes(frames)
    return path


class _LogCollector(logging.Handler):
    """收集日志文本，用于验证密钥没有泄漏进日志。"""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.texts: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.texts.append(record.getMessage())
        except Exception:  # noqa: BLE001 - 日志收集器不允许影响主流程
            pass


def run_async(coro: Any) -> Any:
    """在新的事件循环里跑协程（脚本是同步入口）。"""
    import asyncio

    return asyncio.run(coro)


def build_engine(relay_url: str, mock_base: str, tmp_dir: Path) -> BailianFileTransASR:
    """构造被测的云端 ASR 引擎（临时目录落在测试 workdir）。"""
    engine = BailianFileTransASR(
        api_key=API_KEY,
        relay_url=relay_url,
        relay_token=RELAY_TOKEN,
        base_url=f"{mock_base}/compatible-mode/v1",
        timeout=30.0,
    )
    if not _ffmpeg_available():
        # 无 ffmpeg 时用「直接复制字节」的假压缩，保证链路测试仍可离线跑。
        async def _fake_compress(
            self: BailianFileTransASR, wav_path: Path, out_path: Path, on_progress: Any = None
        ) -> None:
            out_path.write_bytes(Path(wav_path).read_bytes())

        engine._compress_to_mp3 = _fake_compress.__get__(engine, BailianFileTransASR)  # type: ignore[assignment]
    return engine


def _ffmpeg_available() -> bool:
    if shutil.which("ffmpeg"):
        return True
    for candidate in (
        "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return True
    return False


# ---- 测试 1：中转服务自身 ----------------------------------------------------


def test_relay_service(tmp_root: Path) -> None:
    print("\n== 中转服务（deploy/vps_asr_relay.py）==")
    relay_dir = tmp_root / "relay"
    server, config, base = start_relay(relay_dir)
    try:
        data = b"ID3fake-mp3-payload-" + b"0123456789" * 8

        # ① 未授权上传 → 401
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{base}/upload",
                content=data,
                headers={"X-File-Name": "a.mp3", "Content-Type": "audio/mpeg"},
            )
            check(resp.status_code == 401, f"未授权上传返回 401（实际 {resp.status_code}）")

            # ① 未授权删除 → 401
            # 复用上一条 POST 的连接：relay 若在未授权上传时不消费请求体，
            # 残留字节会被下一条 DELETE 当成请求行解析（501）。此断言同时守住
            # relay 的 keep-alive 请求体消费。
            resp = client.request(
                "DELETE",
                f"{base}/files/{'0' * 32}.mp3",
            )
            check(resp.status_code == 401, f"未授权删除返回 401（实际 {resp.status_code}）")

            # ② 授权上传 → 合法 UUID 直链
            resp = client.post(
                f"{base}/upload",
                content=data,
                headers={
                    "Authorization": f"Bearer {RELAY_TOKEN}",
                    "X-File-Name": "a.mp3",
                    "Content-Type": "audio/mpeg",
                },
            )
            check(resp.status_code == 200, f"授权上传返回 200（实际 {resp.status_code}）")
            payload = resp.json()
            file_id = str(payload.get("file_id") or "")
            url = str(payload.get("url") or "")
            check(
                bool(re.match(r"^[a-f0-9]{32}\.mp3$", file_id)),
                f"file_id 是 32 位 hex UUID（实际 {file_id!r}）",
            )
            check(
                url == f"{base}/files/{file_id}",
                f"直链指向本机回环地址（实际 {url!r}）",
            )

            # ② 扩展名白名单 → 415
            resp = client.post(
                f"{base}/upload",
                content=b"hello",
                headers={
                    "Authorization": f"Bearer {RELAY_TOKEN}",
                    "X-File-Name": "a.txt",
                    "Content-Type": "text/plain",
                },
            )
            check(resp.status_code == 415, f"非音频扩展名返回 415（实际 {resp.status_code}）")

            # ③ HEAD → 200 + Content-Type/Length/Accept-Ranges
            resp = client.head(f"{base}/files/{file_id}")
            check(resp.status_code == 200, f"HEAD 返回 200（实际 {resp.status_code}）")
            check(
                resp.headers.get("content-type") == "audio/mpeg",
                f"HEAD Content-Type 正确（实际 {resp.headers.get('content-type')!r}）",
            )
            check(
                resp.headers.get("content-length") == str(len(data)),
                f"HEAD Content-Length 正确（实际 {resp.headers.get('content-length')!r}）",
            )
            check(
                resp.headers.get("accept-ranges") == "bytes",
                "HEAD 声明 Accept-Ranges: bytes",
            )

            # ③ GET → 200 且字节一致
            resp = client.get(f"{base}/files/{file_id}")
            check(resp.status_code == 200, f"GET 返回 200（实际 {resp.status_code}）")
            check(resp.content == data, "GET 返回的字节与上传内容完全一致")

            # ③ Range → 206 且字节正确
            resp = client.get(f"{base}/files/{file_id}", headers={"Range": "bytes=0-9"})
            check(resp.status_code == 206, f"Range 请求返回 206（实际 {resp.status_code}）")
            check(resp.content == data[:10], "Range 返回的 10 字节与原文件一致")
            check(
                resp.headers.get("content-range") == f"bytes 0-9/{len(data)}",
                f"Content-Range 正确（实际 {resp.headers.get('content-range')!r}）",
            )

            # ④ 路径穿越拦截
            resp = client.get(f"{base}/files/..%2F..%2Fetc%2Fpasswd")
            check(resp.status_code == 404, f"路径穿越被拦截（实际 {resp.status_code}）")
            resp = client.get(f"{base}/files/{'a' * 32}.txt")
            check(resp.status_code == 404, f"非法 file_id 格式被拦截（实际 {resp.status_code}）")
            resp = client.request(
                "DELETE",
                f"{base}/files/..%2F..%2Fetc%2Fpasswd",
                headers={"Authorization": f"Bearer {RELAY_TOKEN}"},
            )
            check(resp.status_code in (400, 404), f"穿越删除被拦截（实际 {resp.status_code}）")
            check(
                not (relay_dir.parent / "etc").exists(),
                "穿越请求没有在临时目录外创建任何文件",
            )

            # ⑤ DELETE 立即生效
            resp = client.request(
                "DELETE",
                f"{base}/files/{file_id}",
                headers={"Authorization": f"Bearer {RELAY_TOKEN}"},
            )
            check(resp.status_code == 200, f"授权删除返回 200（实际 {resp.status_code}）")
            resp = client.get(f"{base}/files/{file_id}")
            check(resp.status_code == 404, f"删除后立即不可访问（实际 {resp.status_code}）")
            resp = client.request(
                "DELETE",
                f"{base}/files/{file_id}",
                headers={"Authorization": f"Bearer {RELAY_TOKEN}"},
            )
            check(resp.status_code == 404, f"重复删除返回 404（实际 {resp.status_code}）")

            # ⑤ TTL 清理：把 mtime 调旧后由清理器扫掉
            resp = client.post(
                f"{base}/upload",
                content=data,
                headers={
                    "Authorization": f"Bearer {RELAY_TOKEN}",
                    "X-File-Name": "b.mp3",
                    "Content-Type": "audio/mpeg",
                },
            )
            stale_id = str(resp.json().get("file_id"))
            stale_path = relay_dir / stale_id
            check(stale_path.is_file(), "待清理文件已落盘")
            old = time.time() - 3600
            os.utime(stale_path, (old, old))
            cleaner = vps_asr_relay.Cleaner(config)
            removed = cleaner.sweep()
            check(removed >= 1, f"TTL 清理删除了过期文件（删除 {removed} 个）")
            check(not stale_path.exists(), "过期文件已从磁盘移除")
    finally:
        stop_relay(server)


def test_relay_size_limit(tmp_root: Path) -> None:
    print("\n== 中转服务体积上限 ==")
    relay_dir = tmp_root / "relay_small"
    server, _config, base = start_relay(relay_dir, max_bytes=32)
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{base}/upload",
                content=b"x" * 128,
                headers={
                    "Authorization": f"Bearer {RELAY_TOKEN}",
                    "X-File-Name": "big.mp3",
                    "Content-Type": "audio/mpeg",
                },
            )
            check(resp.status_code == 413, f"超限上传返回 413（实际 {resp.status_code}）")
    finally:
        stop_relay(server)


# ---- 测试 2：云端转写链路（百炼 mock） --------------------------------------


def test_bailian_transcription(tmp_root: Path) -> None:
    print("\n== 云端转写链路（百炼 mock）==")
    workdir = tmp_root / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    relay_dir = tmp_root / "relay2"
    relay_server, _config, relay_base = start_relay(relay_dir)
    mock_server, mock_base, state = start_mock("ok", relay_dir)
    collector = _LogCollector()
    asr_logger = logging.getLogger("app.workers.asr")
    asr_logger.addHandler(collector)
    asr_logger.setLevel(logging.DEBUG)
    old_poll = asr_mod.BAILIAN_POLL_INTERVAL
    asr_mod.BAILIAN_POLL_INTERVAL = 0.05
    try:
        wav_path = make_wav(workdir / "asr_input.wav")
        engine = build_engine(relay_base, mock_base, workdir)
        items = run_async(
            engine.transcribe_audio(
                wav_path,
                workdir,
                context="쿠팡",
                language="ko",
            )
        )

        check(len(items) >= 2, f"产出了字幕（{len(items)} 条）")
        check(
            [it.id for it in items] == list(range(len(items))),
            "字幕 id 从 0 连续递增",
        )
        check(
            all(it.end >= it.start for it in items),
            "每条字幕的 end 不早于 start",
        )
        check(
            all(isinstance(it.start, float) and isinstance(it.end, float) for it in items),
            "起止时间是秒级浮点数",
        )
        first = items[0]
        check(
            abs(first.start - 1.0) < 1e-6 and abs(first.end - 3.0) < 1e-6,
            f"毫秒时间戳已换算为秒（实际 {first.start}~{first.end}）",
        )
        joined = " ".join(it.ko for it in items)
        check("안녕하세요" in joined, "韩语原文保留")
        check("こんにちは" in joined, "日语原文保留")
        check("." in joined, "英文句点标点保留")
        check("。" in joined, "日文句号标点保留")
        check(all(it.zh == "" for it in items), "云端转写产出的是原文字幕（zh 为空）")

        # 提交载荷与轮询过程
        submit = state["submit_payloads"][0]
        check(
            submit.get("model") == "qwen3-asr-flash-filetrans",
            f"提交模型正确（实际 {submit.get('model')!r}）",
        )
        check(
            bool((submit.get("input") or {}).get("file_url")),
            "提交体带 file_url 直链",
        )
        params = submit.get("parameters") or {}
        check(params.get("language") == "ko", f"ko 语种已透传（实际 {params.get('language')!r}）")
        check(params.get("enable_words") is True, "enable_words=True 已透传")
        check(params.get("enable_itn") is False, "enable_itn=False 已透传")
        check(params.get("channel_id") == [0], "channel_id=[0] 已透传")
        check(
            (submit.get("input") or {}).get("context") == "쿠팡",
            "源语种专名已放进 input.context",
        )
        headers = state["submit_headers"][0]
        lowered = {k.lower(): v for k, v in headers.items()}
        check(
            lowered.get("x-dashscope-async") == "enable",
            "提交头带 X-DashScope-Async: enable",
        )
        check(
            lowered.get("authorization") == f"Bearer {API_KEY}",
            "提交头带 Bearer API Key",
        )
        check(state["poll_count"] >= 2, f"轮询经历了 RUNNING→SUCCEEDED（轮询 {state['poll_count']} 次）")
        check(
            len(state["files_during_poll"]) == 1,
            "轮询期间 VPS 上的临时音频确实存在",
        )
        check(
            list(relay_dir.glob("*.mp3")) == [],
            "转写结束后 VPS 临时文件已被删除",
        )
        check(
            not (workdir / "asr_upload.mp3").exists(),
            "本地临时 MP3 已被删除",
        )
    finally:
        asr_mod.BAILIAN_POLL_INTERVAL = old_poll
        asr_logger.removeHandler(collector)
        stop_mock(mock_server)
        stop_relay(relay_server)


def test_bailian_text_key_words(tmp_root: Path) -> None:
    """百炼真实口径：``words[].text`` 键 + 3.5s 切分。"""
    print("\n== 百炼真实口径（words[].text 键）==")
    workdir = tmp_root / "work_text"
    workdir.mkdir(parents=True, exist_ok=True)
    relay_dir = tmp_root / "relay_text"
    relay_server, _config, relay_base = start_relay(relay_dir)
    mock_server, mock_base, _state = start_mock(
        "ok", relay_dir, TRANSCRIPT_PAYLOAD_TEXT_KEY
    )
    old_poll = asr_mod.BAILIAN_POLL_INTERVAL
    asr_mod.BAILIAN_POLL_INTERVAL = 0.05
    try:
        wav_path = make_wav(workdir / "asr_input.wav")
        engine = build_engine(relay_base, mock_base, workdir)
        items = run_async(engine.transcribe_audio(wav_path, workdir, language="ko"))

        # 关键：段级 text 覆盖 0~6.0s，词级只到 5.0s。
        # 读不到 words 时会退化成「整段一条」，读到才能按 3.5s 规则切成两条。
        check(
            len(items) == 2,
            f"\"text\" 键口径按 3.5s 规则切成 2 条字幕（实际 {len(items)} 条）",
        )
        if len(items) == 2:
            first, second = items
            check(abs(first.start - 0.0) < 1e-6, f"第一条从 0.0s 起（实际 {first.start}）")
            check(
                abs(first.end - 2.4) < 1e-6,
                f"第一条在词级时间戳 2.4s 处收尾（实际 {first.end}）",
            )
            check(
                abs(second.start - 2.4) < 1e-6,
                f"第二条紧接 2.4s（实际 {second.start}）",
            )
            check(
                abs(second.end - 5.0) < 1e-6,
                f"第二条在词级时间戳 5.0s 处收尾（实际 {second.end}）",
            )
            check(
                first.end - first.start <= 4.4 + 1e-6
                and second.end - second.start <= 4.4 + 1e-6,
                "两条字幕都没突破 4.4s 弹性上限",
            )
            check(
                "안녕" in first.ko and "하세요" in first.ko,
                f"词文本取自 \"text\" 键（实际 {first.ko!r}）",
            )
            check(
                "오늘" in second.ko and "밤이" in second.ko,
                f"第二条同样取自 \"text\" 键（实际 {second.ko!r}）",
            )
            check(
                first.ko.endswith(".") and second.ko.endswith("?"),
                f"词级标点已拼回（实际 {first.ko!r} / {second.ko!r}）",
            )
        check(
            list(relay_dir.glob("*.mp3")) == [],
            "\"text\" 键口径转写结束后 VPS 临时文件已删除",
        )
    finally:
        asr_mod.BAILIAN_POLL_INTERVAL = old_poll
        stop_mock(mock_server)
        stop_relay(relay_server)


def test_bailian_network_error(tmp_root: Path) -> None:
    """网络中断（httpx.HTTPError）必须被统一捕捉、脱敏并转成 ASRError。"""
    print("\n== 百炼网络中断（HTTPError 兜底）==")
    workdir = tmp_root / "work_net"
    workdir.mkdir(parents=True, exist_ok=True)
    relay_dir = tmp_root / "relay_net"
    relay_server, _config, relay_base = start_relay(relay_dir)
    mock_server, mock_base, _state = start_mock("network_error", relay_dir)
    try:
        wav_path = make_wav(workdir / "asr_input.wav")
        engine = build_engine(relay_base, mock_base, workdir)
        error: Exception | None = None
        try:
            run_async(engine.transcribe_audio(wav_path, workdir, language="ko"))
        except Exception as exc:  # noqa: BLE001 - 这里就是要抓住任何异常
            error = exc
        check(error is not None, "网络中断时抛出异常（不裸奔 httpx 错误）")
        check(
            isinstance(error, ASRError),
            f"统一转成 ASRError（实际 {type(error).__name__}）",
        )
        text = str(error) if error else ""
        check("网络错误" in text, f"报错点名网络错误（实际 {text[:120]!r}）")
        check(
            RELAY_TOKEN not in text and API_KEY not in text,
            "异常文本不含中转 Token / 百炼 Key",
        )
        check(
            list(relay_dir.glob("*.mp3")) == [],
            "网络失败后 VPS 临时文件仍被删除",
        )
    finally:
        stop_mock(mock_server)
        stop_relay(relay_server)


def test_bailian_failure_still_deletes(tmp_root: Path) -> None:
    print("\n== 百炼失败时的清理与脱敏 ==")
    workdir = tmp_root / "work_fail"
    workdir.mkdir(parents=True, exist_ok=True)
    relay_dir = tmp_root / "relay3"
    relay_server, _config, relay_base = start_relay(relay_dir)
    mock_server, mock_base, _state = start_mock("fail", relay_dir)
    collector = _LogCollector()
    asr_logger = logging.getLogger("app.workers.asr")
    asr_logger.addHandler(collector)
    asr_logger.setLevel(logging.DEBUG)
    old_poll = asr_mod.BAILIAN_POLL_INTERVAL
    asr_mod.BAILIAN_POLL_INTERVAL = 0.05
    raised: Exception | None = None
    try:
        wav_path = make_wav(workdir / "asr_input.wav")
        engine = build_engine(relay_base, mock_base, workdir)
        try:
            run_async(engine.transcribe_audio(wav_path, workdir, language="ja"))
        except ASRError as exc:
            raised = exc
        check(raised is not None, "百炼 FAILED 时抛出 ASRError")
        message = str(raised) if raised else ""
        check(RELAY_TOKEN not in message, "异常文本不含中转 Token")
        check(API_KEY not in message, "异常文本不含百炼 API Key")
        check("***" in message, "密钥已被替换为 ***")
        check(
            list(relay_dir.glob("*")) == [],
            "百炼失败后 VPS 临时文件仍被删除",
        )
        check(
            not (workdir / "asr_upload.mp3").exists(),
            "百炼失败后本地临时 MP3 仍被删除",
        )
        logs = "\n".join(collector.texts)
        check(RELAY_TOKEN not in logs, "日志不含中转 Token")
        check(API_KEY not in logs, "日志不含百炼 API Key")
    finally:
        asr_mod.BAILIAN_POLL_INTERVAL = old_poll
        asr_logger.removeHandler(collector)
        stop_mock(mock_server)
        stop_relay(relay_server)


def test_context_fallback(tmp_root: Path) -> None:
    print("\n== 百炼拒绝 context 时的剥离重试 ==")
    workdir = tmp_root / "work_ctx"
    workdir.mkdir(parents=True, exist_ok=True)
    relay_dir = tmp_root / "relay4"
    relay_server, _config, relay_base = start_relay(relay_dir)
    mock_server, mock_base, state = start_mock("reject_context", relay_dir)
    old_poll = asr_mod.BAILIAN_POLL_INTERVAL
    asr_mod.BAILIAN_POLL_INTERVAL = 0.05
    try:
        wav_path = make_wav(workdir / "asr_input.wav")
        engine = build_engine(relay_base, mock_base, workdir)
        items = run_async(
            engine.transcribe_audio(wav_path, workdir, context="节目背景：测试", language="ko")
        )
        check(len(items) >= 1, "剥离 context 后重试仍能产出字幕")
        check(
            len(state["submit_payloads"]) >= 2,
            f"context 被拒后重新提交了一次（共 {len(state['submit_payloads'])} 次提交）",
        )
        last = state["submit_payloads"][-1]
        check(
            "context" not in (last.get("input") or {}),
            "重试时已剥离 context 字段",
        )
    finally:
        asr_mod.BAILIAN_POLL_INTERVAL = old_poll
        stop_mock(mock_server)
        stop_relay(relay_server)


# ---- 测试 3：引擎路由与提示词净化 -------------------------------------------


def test_engine_routing() -> None:
    print("\n== 引擎路由（resolve_asr_engine）==")
    check(
        resolve_asr_engine({"KCLIP_ASR_ENGINE": "auto"}) == ASR_ENGINE_MLX,
        "auto 且缺配置时回退 mlx-whisper",
    )
    check(
        resolve_asr_engine(
            {
                "KCLIP_ASR_ENGINE": "auto",
                "DASHSCOPE_API_KEY": API_KEY,
                "KCLIP_ASR_RELAY_URL": "http://1.2.3.4:8089",
                "KCLIP_ASR_RELAY_TOKEN": RELAY_TOKEN,
            }
        )
        == ASR_ENGINE_BAILIAN,
        "auto 且配置齐全时选用百炼 filetrans",
    )
    check(
        resolve_asr_engine(
            {
                "KCLIP_ASR_ENGINE": "auto",
                "DASHSCOPE_API_KEY": API_KEY,
                "KCLIP_ASR_RELAY_URL": "http://1.2.3.4:8089",
            }
        )
        == ASR_ENGINE_MLX,
        "auto 且缺中转 Token 时回退 mlx-whisper（不静默启用云端）",
    )
    check(
        resolve_asr_engine(
            {
                "KCLIP_ASR_ENGINE": "auto",
                "DASHSCOPE_API_KEY": API_KEY,
                "KCLIP_ASR_RELAY_TOKEN": RELAY_TOKEN,
            }
        )
        == ASR_ENGINE_MLX,
        "auto 且缺中转地址时回退 mlx-whisper",
    )
    check(
        resolve_asr_engine({"KCLIP_ASR_ENGINE": "mlx_whisper", "DASHSCOPE_API_KEY": API_KEY})
        == ASR_ENGINE_MLX,
        "显式 mlx_whisper 时强制本地引擎",
    )
    error: Exception | None = None
    try:
        resolve_asr_engine({"KCLIP_ASR_ENGINE": "bailian_filetrans"})
    except ASRError as exc:
        error = exc
    check(error is not None, "显式云端但缺配置时抛出 ASRError")
    text = str(error) if error else ""
    check("DASHSCOPE_API_KEY" in text, "报错文本点名缺失的 Key 变量")
    check("KCLIP_ASR_RELAY_URL" in text, "报错文本点名缺失的中转地址变量")

    token_error: Exception | None = None
    try:
        resolve_asr_engine(
            {
                "KCLIP_ASR_ENGINE": "bailian_filetrans",
                "DASHSCOPE_API_KEY": API_KEY,
                "KCLIP_ASR_RELAY_URL": "http://1.2.3.4:8089",
            }
        )
    except ASRError as exc:
        token_error = exc
    check(token_error is not None, "显式云端但缺中转 Token 时抛出 ASRError（不静默降级）")
    token_text = str(token_error) if token_error else ""
    check(
        "缺少: KCLIP_ASR_RELAY_TOKEN" in token_text,
        f"报错文本点名缺失的中转 Token 变量（实际 {token_text[:120]!r}）",
    )
    check(
        "缺少: DASHSCOPE_API_KEY" not in token_text
        and "缺少: KCLIP_ASR_RELAY_URL" not in token_text,
        "只缺 Token 时不会把已配齐的 Key / 地址误报为缺失",
    )


def test_sentence_verbatim_and_noise() -> None:
    """v3.2：句级边界保留 + 片头 BGM 鬼畜清洗（纯函数级，不联网）。"""
    print("\n== 句级保留与鬼畜清洗（v3.2）==")

    # 1) <= 5.5s 的整句必须原样保留 sentence["text"]，不得拆词重拼。
    #    构造一个「按词拆再 join 就会变样」的样本：`20,000원` 若被拆成
    #    `2` + `0,000원` 再以空格拼接，就会变成脏间格的 `2 ,000원`。
    short_payload: dict[str, Any] = {
        "transcripts": [
            {
                "channel_id": 0,
                "content_duration_in_milliseconds": 5000,
                "sentences": [
                    {
                        "begin_time": 0,
                        "end_time": 5000,
                        "text": "20,000원",
                        "words": [
                            {"text": "2", "begin_time": 0, "end_time": 2000},
                            {"text": "0,000원", "begin_time": 2000, "end_time": 5000},
                        ],
                    }
                ],
            }
        ]
    }
    normalized = asr_mod._normalize_bailian_transcript(short_payload)
    segments = normalized["segments"]
    check(len(segments) == 1, f"短句归一化为单段（实际 {len(segments)} 段）")
    check(segments[0]["text"] == "20,000원", f"整句原文原样保留（实际 {segments[0]['text']!r}）")
    check(
        segments[0]["text"] != "2 0,000원" and " " not in segments[0]["text"],
        "未出现拆词重拼造成的假空格",
    )
    check(segments[0].get("verbatim") is True, "短句段带 verbatim 标记")

    items = asr_mod.build_subtitles(normalized, "ko")
    check(len(items) == 1 and items[0].ko == "20,000원", f"字幕条目原样保留（实际 {[i.ko for i in items]}）")
    check(
        abs(items[0].start) < 1e-6 and abs(items[0].end - 5.0) < 1e-6,
        f"句级起止时间未被词级时间覆盖（实际 {items[0].start}~{items[0].end}）",
    )

    # 2) 超过 5.5s 的长句才拆，且切片取自原文字符区间（不重拼词）。
    long_text = "이게 무슨 일이야, 진짜 죄송합니다 여러분"
    long_words: list[dict[str, Any]] = []
    cursor_ms = 0
    for token in long_text.split():
        long_words.append(
            {"text": token, "begin_time": cursor_ms, "end_time": cursor_ms + 1000}
        )
        cursor_ms += 1200
    long_payload: dict[str, Any] = {
        "transcripts": [
            {
                "channel_id": 0,
                "content_duration_in_milliseconds": cursor_ms,
                "sentences": [
                    {
                        "begin_time": 0,
                        "end_time": cursor_ms,
                        "text": long_text,
                        "words": long_words,
                    }
                ],
            }
        ]
    }
    long_segments = asr_mod._normalize_bailian_transcript(long_payload)["segments"]
    check(len(long_segments) >= 2, f"超 5.5s 长句被拆成多条（实际 {len(long_segments)} 条）")
    rejoined = " ".join(str(seg["text"]) for seg in long_segments)
    check(rejoined == long_text, f"拆句后文本可无损拼回原文（实际 {rejoined!r}）")
    check(
        all(str(seg["text"]) in long_text for seg in long_segments),
        "每个切片都是原文的连续子串（未重拼词）",
    )
    check(
        any("죄송합니" == str(seg["text"]).strip() for seg in long_segments) is False,
        "不存在被拦腰截断的残词片段",
    )

    # 3) 片头 BGM 循环幻觉必须被整段清洗。
    noise_text = "2 ,000원 shine 2 ,000원 shine 2 ,000원 shine"
    check(
        asr_mod._is_repetition_noise(noise_text) is True,
        "周期性鬼畜文本被判定为重复噪音",
    )
    check(
        asr_mod._is_repetition_noise("안녕하세요 반갑습니다 오늘도 좋은 하루") is False,
        "正常长句不被误判为重复噪音",
    )
    check(
        asr_mod._is_repetition_noise("빨리 빨리") is False,
        "正常重叠短句（빨리 빨리）不被误删",
    )

    noise_payload: dict[str, Any] = {
        "transcripts": [
            {
                "channel_id": 0,
                "content_duration_in_milliseconds": 9000,
                "sentences": [
                    {
                        "begin_time": 0,
                        "end_time": 6000,
                        "text": noise_text,
                        "words": [
                            {"text": "2", "begin_time": 0, "end_time": 500},
                            {"text": ",000원", "begin_time": 500, "end_time": 1000},
                            {"text": "shine", "begin_time": 1000, "end_time": 1500},
                            {"text": "2", "begin_time": 1500, "end_time": 2000},
                            {"text": ",000원", "begin_time": 2000, "end_time": 2500},
                            {"text": "shine", "begin_time": 2500, "end_time": 3000},
                            {"text": "2", "begin_time": 3000, "end_time": 3500},
                            {"text": ",000원", "begin_time": 3500, "end_time": 4000},
                            {"text": "shine", "begin_time": 4000, "end_time": 4500},
                        ],
                    },
                    {
                        "begin_time": 6000,
                        "end_time": 9000,
                        "text": "죄송합니다 여러분",
                        "words": [
                            {"text": "죄송합니다", "begin_time": 6000, "end_time": 7500},
                            {"text": "여러분", "begin_time": 7500, "end_time": 9000},
                        ],
                    },
                ],
            }
        ]
    }
    noise_items = asr_mod.build_subtitles(
        asr_mod._normalize_bailian_transcript(noise_payload), "ko"
    )
    check(len(noise_items) == 1, f"鬼畜段被整段丢弃，只留正常台词（实际 {len(noise_items)} 条）")
    check(
        noise_items and noise_items[0].ko == "죄송합니다 여러분",
        f"保留下来的正是正常台词（实际 {[i.ko for i in noise_items]}）",
    )
    check(
        [item.id for item in noise_items] == list(range(len(noise_items))),
        "过滤后 id 仍从 0 连续递增",
    )

    # 4) 纯非源语种碎词 + 短时长的片头幻听同样丢弃。
    foreign_payload: dict[str, Any] = {
        "transcripts": [
            {
                "channel_id": 0,
                "content_duration_in_milliseconds": 6000,
                "sentences": [
                    {"begin_time": 0, "end_time": 2500, "text": "Truck shine", "words": []},
                    {
                        "begin_time": 2500,
                        "end_time": 6000,
                        "text": "안녕하세요 여러분",
                        "words": [],
                    },
                ],
            }
        ]
    }
    foreign_items = asr_mod.build_subtitles(
        asr_mod._normalize_bailian_transcript(foreign_payload), "ko"
    )
    check(
        [item.ko for item in foreign_items] == ["안녕하세요 여러분"],
        f"纯外文短碎片被丢弃、韩语台词保留（实际 {[i.ko for i in foreign_items]}）",
    )


def test_timeline_shaping() -> None:
    """v3.3：0ms 闪屏碎词与时间戳重叠必须被收尾整形消灭。

    实测长片导出里发现：百炼 ``sentences[]`` 返回 ``begin_time == end_time``
    时，整句保留路径（``verbatim``）绕过了词流管线的 ``_merge_short_segments``，
    于是 ``오케이.`` / ``아.`` / ``어!`` / ``맞아.`` / ``좋아!`` 以 0.05s 的
    闪屏条目漏到成片上，部分相邻条目起点还压在上一条的尾巴里。
    """
    print("\n== 时间轴整形：闪屏碎词与时间戳重叠（v3.3）==")

    # 1) 构造带 0ms 碎词与起止重叠的百炼返回值。
    #    - `오케이.` 是 begin==end 的 0ms 单句，且 start(12.5) 晚于下一条
    #      的 start(12.3) —— 直接输出就是"先播下一条、再闪回碎词"；
    #    - `아.` 同样是 0ms，与下一条 20.05 起点只差 0.05s。
    payload: dict[str, Any] = {
        "transcripts": [
            {
                "channel_id": 0,
                "content_duration_in_milliseconds": 30000,
                "sentences": [
                    {
                        "begin_time": 10000,
                        "end_time": 12000,
                        "text": "진짜 재밌었어요",
                        "words": [],
                    },
                    {
                        "begin_time": 12500,
                        "end_time": 12500,
                        "text": "오케이.",
                        "words": [],
                    },
                    {
                        "begin_time": 12300,
                        "end_time": 14000,
                        "text": "다음으로 넘어갈게요",
                        "words": [],
                    },
                    {
                        "begin_time": 20000,
                        "end_time": 20000,
                        "text": "아.",
                        "words": [],
                    },
                    {
                        "begin_time": 20050,
                        "end_time": 22000,
                        "text": "왜 그러세요",
                        "words": [],
                    },
                    {
                        "begin_time": 28000,
                        "end_time": 28000,
                        "text": "좋아!",
                        "words": [],
                    },
                ],
            }
        ]
    }
    items = asr_mod.build_subtitles(
        asr_mod._normalize_bailian_transcript(payload), "ko"
    )

    # 2) 不再有 0.05s / 0.08s 级别的闪屏碎片。
    shortest = min((item.end - item.start for item in items), default=0.0)
    check(
        shortest >= 0.2,
        f"最短条目时长已脱离 0.05s 闪屏档（实际 {shortest:.3f}s）",
    )
    check(
        not [item for item in items if abs((item.end - item.start) - 0.05) < 1e-6],
        "不存在 0.05s 的兜底碎词",
    )

    # 3) 全程严格单调非重叠，且每条都有正的可见时长。
    check(
        all(items[i].end <= items[i + 1].start for i in range(len(items) - 1)),
        f"相邻条目严格非重叠（实际 {[(i.start, i.end) for i in items]}）",
    )
    check(
        all(item.end > item.start for item in items),
        f"每条时长都大于零（实际 {[(i.start, i.end, i.ko) for i in items]}）",
    )
    check(
        [item.id for item in items] == list(range(len(items))),
        f"id 严格从 0 连续递增（实际 {[i.id for i in items]}）",
    )

    # 4) 内容无损：碎词是被并进相邻条目，不是被丢掉。
    joined = " ".join(item.ko for item in items)
    for token in ("오케이.", "아.", "좋아!"):
        check(token in joined, f"碎词 {token!r} 被并入邻接条目而非丢弃")
    check(
        any(item.end - item.start >= 0.6 - 1e-6 for item in items),
        "至少存在被延长到最小可视时长的条目",
    )

    # 5) 最后一条没有下一条，直接向右延长到最小可视时长。
    last = items[-1]
    check(
        last.end - last.start >= 0.6 - 1e-6,
        f"末条被延长到最小可视时长（实际 {last.end - last.start:.3f}s）",
    )

    # 6) 不可合并的超短条（前后都隔得太远）必须靠延长保住，而不是被删。
    lone_payload: dict[str, Any] = {
        "transcripts": [
            {
                "channel_id": 0,
                "content_duration_in_milliseconds": 20000,
                "sentences": [
                    {
                        "begin_time": 0,
                        "end_time": 0,
                        "text": "어!",
                        "words": [],
                    },
                    {
                        "begin_time": 5000,
                        "end_time": 8000,
                        "text": "멀리 떨어진 다음 대사",
                        "words": [],
                    },
                ],
            }
        ]
    }
    lone_items = asr_mod.build_subtitles(
        asr_mod._normalize_bailian_transcript(lone_payload), "ko"
    )
    check(
        [item.ko for item in lone_items] == ["어!", "멀리 떨어진 다음 대사"],
        f"远距离碎词不被错误合并（实际 {[i.ko for i in lone_items]}）",
    )
    check(
        lone_items[0].end - lone_items[0].start >= 0.6 - 1e-6,
        f"远距离碎词被延长到最小可视时长（实际 "
        f"{lone_items[0].end - lone_items[0].start:.3f}s）",
    )
    check(
        lone_items[0].end <= lone_items[1].start,
        f"延长未侵入下一条起点（实际 {lone_items[0].end} <= {lone_items[1].start}）",
    )


def test_prompt_sanitization(tmp_root: Path) -> None:
    print("\n== 提示词净化（英文前缀不再透传给 mlx-whisper）==")
    prompt = build_source_prompt(
        "SNL KOREA Coupang Play",
        "youtube @snlkorea",
        {"쿠팡": "coupang", "Coupang Play": "coupang"},
    )
    check("SNL" not in prompt, "纯英文标题片段未进入提示词")
    check("Coupang" not in prompt, "纯英文术语未进入提示词")
    check("youtube" not in prompt, "纯英文频道名未进入提示词")
    check("쿠팡" in prompt, "韩语术语保留")
    check(
        prompt == build_source_prompt(
            "SNL KOREA Coupang Play",
            "youtube @snlkorea",
            {"쿠팡": "coupang", "Coupang Play": "coupang"},
        ),
        "提示词构建是确定性的",
    )
    check(
        build_source_prompt("SNL KOREA Coupang Play", "youtube", {}) == "",
        "标题与频道全英文时提示词为空（正确降级）",
    )
    check(
        "서울" in build_source_prompt("서울에서 만난 사람들", "", {}),
        "韩文标题片段被保留",
    )
    check(
        "東京" in build_source_prompt("東京スカイツリー", "", {}),
        "日文汉字标题片段被保留",
    )
    check(
        "한국" in build_source_prompt("한국.co.kr", "", {}),
        "混合标题只保留源语种片段",
    )

    # 编排层：_build_asr_prompt 同样不得透传英文
    workdir = tmp_root / "meta"
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "video_meta.json").write_text(
        json.dumps({"channel": "youtube @snlkorea"}, ensure_ascii=False), encoding="utf-8"
    )
    orchestrator = Orchestrator(
        db=None,  # type: ignore[arg-type]
        downloader=None,  # type: ignore[arg-type]
        workspace_root=tmp_root,
    )
    task = TaskResponse(
        id="task-1",
        source_url="https://example.com/watch?v=1",
        status=TaskStatus.TRANSCRIBING,
        title="SNL KOREA Coupang Play",
        glossary={"쿠팡": "coupang", "Coupang": "coupang"},
        source_language="ko",
    )
    prompt2 = orchestrator._build_asr_prompt(task, workdir)
    check("SNL" not in prompt2 and "youtube" not in prompt2, "编排层提示词已滤掉英文")
    check("쿠팡" in prompt2, "编排层提示词保留韩语术语")

    context = orchestrator._build_asr_context(task, workdir)
    check("节目背景：" not in context, "百炼 context 不再注入中文模板标签")
    check("专有词汇：" not in context, "百炼 context 不再注入中文说明段")
    check("SNL" not in context, "百炼 context 不再注入纯英文标题")
    check("Coupang" not in context, "百炼 context 不再注入纯英文术语")
    check("youtube" not in context, "百炼 context 不再注入纯英文频道名")
    check("쿠팡" in context, "百炼 context 保留韩语专名")
    check(context == "쿠팡", f"百炼 context 只含源语种片段（实际 {context!r}）")

    # 无有效源语种专名时必须传空串，调用方据此完全不传 context 字段。
    bare = TaskResponse(
        id="task-2",
        source_url="https://example.com/watch?v=2",
        status=TaskStatus.TRANSCRIBING,
        title="SNL KOREA Coupang Play",
        glossary={},
        source_language="ko",
    )
    check(
        orchestrator._build_asr_context(bare, workdir) == "",
        "全英文标题且无术语时 context 为空串（不传字段）",
    )


# ---- 入口 -------------------------------------------------------------------


def main() -> int:
    import tempfile

    print("=== 云端 ASR（百炼 filetrans + VPS 中转）烟雾测试 ===")
    with tempfile.TemporaryDirectory(prefix="kclip_bailian_smoke_") as tmp:
        tmp_root = Path(tmp)
        test_relay_service(tmp_root)
        test_relay_size_limit(tmp_root)
        test_bailian_transcription(tmp_root)
        test_bailian_text_key_words(tmp_root)
        test_bailian_network_error(tmp_root)
        test_bailian_failure_still_deletes(tmp_root)
        test_context_fallback(tmp_root)
        test_engine_routing()
        test_sentence_verbatim_and_noise()
        test_timeline_shaping()
        test_prompt_sanitization(tmp_root)

    print()
    if FAILED:
        print(f"FAILED: {len(FAILED)}")
        for item in FAILED:
            print(f"  - {item}")
        return 1
    print("PASSED: 全部检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
