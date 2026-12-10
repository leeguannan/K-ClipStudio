#!/usr/bin/env python3
"""K-ClipStudio 云端 ASR 音频中转服务（零依赖，仅 Python 3 标准库）。

为什么需要它
------------
阿里云百炼的 ``qwen3-asr-flash-filetrans`` 是**异步长音频**接口，提交任务时
必须给出一个公网可下载的 ``file_url``——百炼的服务器要能主动去拉这个音频。
而 K-ClipStudio 跑在开发者本机（Mac）上，本机没有稳定公网入口，于是
「本机音频 → 百炼」这条链路在纯本地方案里是断的。

本服务就是这条链路缺失的那一环：把本机压缩好的 MP3 临时放到一台
**有公网 IP 的 VPS** 上，生成一次性直链给百炼下载，转写结束立刻删掉。
全程不落任何永久存储、不需要云存储桶、不需要域名与备案。

安全模型
--------
- ``/upload`` 与 ``DELETE /files/<id>`` 需要 ``Authorization: Bearer <RELAY_TOKEN>``
  （常量时间比较，``hmac.compare_digest``）；
- ``GET/HEAD /files/<id>`` **不校验 Token**——百炼服务器下载时不会带我们的
  Token，靠 128-bit 随机 UUID（``uuid4().hex``）防猜测；
- 文件名严格白名单正则 ``^[a-f0-9]{32}\\.(mp3|wav|m4a)$``，杜绝路径穿越；
- 后台线程按 TTL 清理残留文件（例如进程被 kill 时的孤儿文件）。

运行
----
    export RELAY_TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
    python3 deploy/vps_asr_relay.py --host 0.0.0.0 --port 8089

详见 ``deploy/README_VPS_ASR.md``。
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

LOGGER = logging.getLogger("kclip_asr_relay")

# ---- 默认值 ---------------------------------------------------------------

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8089
DEFAULT_TMP_DIR = "/tmp/kclip_asr_relay"
DEFAULT_TTL_SECONDS = 1800
DEFAULT_CLEANUP_INTERVAL = 60
DEFAULT_MAX_BYTES = 100 * 1024 * 1024  # 100MB
# 默认只接受 mp3（体积最小、编码最快）；需要 wav/m4a 时用 --allow-ext 追加。
DEFAULT_ALLOWED_EXTS = ("mp3",)
# 服务认识的三种音频扩展名（Content-Type 映射 + 文件名正则）。
KNOWN_EXTS = ("mp3", "wav", "m4a")

# 文件名白名单：32 位小写 hex（uuid4().hex）+ 三种扩展名之一。
# 严格锚定，杜绝 ``../``、``%2e%2e``、绝对路径等一切穿越尝试。
FILE_ID_RE = re.compile(r"^[a-f0-9]{32}\.(mp3|wav|m4a)$")

CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
}

# Content-Type 反查（raw 上传时用请求头推断扩展名）。
CONTENT_TYPE_TO_EXT = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/x-mpeg-3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
}


class RelayConfig:
    """服务运行期配置（构造后只读）。"""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str = "",
        public_base_url: str = "",
        tmp_dir: str = DEFAULT_TMP_DIR,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        cleanup_interval: int = DEFAULT_CLEANUP_INTERVAL,
        max_bytes: int = DEFAULT_MAX_BYTES,
        allowed_exts: tuple[str, ...] = DEFAULT_ALLOWED_EXTS,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.public_base_url = (public_base_url or "").strip().rstrip("/")
        self.tmp_dir = Path(tmp_dir)
        self.ttl_seconds = int(ttl_seconds)
        self.cleanup_interval = int(cleanup_interval)
        self.max_bytes = int(max_bytes)
        self.allowed_exts = tuple(
            e.strip().lower().lstrip(".") for e in allowed_exts if e.strip()
        ) or DEFAULT_ALLOWED_EXTS

    def public_url(self, file_id: str, host_header: str = "") -> str:
        """生成对外可访问的直链。

        ``PUBLIC_BASE_URL`` 存在时直接拼；否则按请求的 ``Host`` 头自动拼接
        （纯 IP VPS 无域名场景的默认行为）。
        """
        base = self.public_base_url
        if not base:
            host = (host_header or "").strip()
            if not host:
                host = f"{self.host}:{self.port}"
            base = f"http://{host}"
        return f"{base}/files/{file_id}"


class RelayHandler(BaseHTTPRequestHandler):
    """中转服务的 HTTP 处理器。"""

    server_version = "KClipASRRelay/1.0"
    protocol_version = "HTTP/1.1"

    # ---- 基础工具 ---------------------------------------------------------

    @property
    def config(self) -> RelayConfig:
        return self.server.config  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: object) -> None:  # noqa: A003
        LOGGER.info("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _authorized(self) -> bool:
        """校验 ``Authorization: Bearer <RELAY_TOKEN>``（常量时间比较）。"""
        expected = f"Bearer {self.config.token}".encode("utf-8")
        provided = (self.headers.get("Authorization") or "").strip().encode("utf-8")
        return hmac.compare_digest(provided, expected)

    # ---- 路由 -------------------------------------------------------------

    def _content_length(self) -> int:
        """解析 ``Content-Length``。

        返回 ``-1`` 表示请求头非法（调用方据此回 400），``0`` 表示缺失。
        """
        raw = self.headers.get("Content-Length")
        if raw is None or raw == "":
            return 0
        try:
            return int(raw)
        except ValueError:
            return -1

    def _drain_body(self) -> bytes:
        """读完请求体并返回。

        HTTP/1.1 keep-alive 下，**任何提前返回的错误路径都必须先把 body 读
        干净**：否则残留字节会留在连接缓冲里，被下一个请求当成请求行解析，
        表现为 ``501 Unsupported method ('<残留字节>DELETE')``。分块读取，
        内存里只留一份完整副本。
        """
        length = self._content_length()
        if length <= 0:
            return b""
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json(200, {"ok": True})
            return
        if path.startswith("/files/"):
            self._serve_file(path[len("/files/"):])
            return
        if path == "/upload":
            self._send_error_json(405, "请使用 POST /upload")
            return
        self._send_error_json(404, "not found")

    def do_HEAD(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path.startswith("/files/"):
            self._serve_file(path[len("/files/"):], head_only=True)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/upload":
            self._handle_upload()
            return
        # 非上传路径也会带 body，必须读掉，否则污染 keep-alive 连接。
        self._drain_body()
        if path.startswith("/files/"):
            self._send_error_json(405, "请使用 GET/HEAD /files/<file_id>")
            return
        self._send_error_json(404, "not found")

    def do_PUT(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/upload":
            self._handle_upload()
            return
        self._drain_body()
        self._send_error_json(404, "not found")

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not path.startswith("/files/"):
            self._send_error_json(404, "not found")
            return
        if not self._authorized():
            self._send_error_json(401, "unauthorized")
            return
        file_id = unquote(path[len("/files/"):])
        if not FILE_ID_RE.match(file_id):
            self._send_error_json(400, "invalid file_id")
            return
        target = self.config.tmp_dir / file_id
        try:
            target.unlink()
        except FileNotFoundError:
            self._send_error_json(404, "file not found")
            return
        except OSError as exc:
            self._send_error_json(500, f"delete failed: {exc}")
            return
        LOGGER.info("已删除临时文件 %s", file_id)
        self._send_json(200, {"ok": True, "file_id": file_id})

    # ---- 上传 -------------------------------------------------------------

    def _handle_upload(self) -> None:
        length = self._content_length()
        if length < 0:
            # 请求头非法：长度不可信，直接断开（否则读多/读少都会错位）。
            self.close_connection = True
            self._send_error_json(400, "invalid Content-Length")
            return

        authorized = self._authorized()
        if length > self.config.max_bytes:
            # 体积超限：body 不必读，直接报错并断开（避免为超大文件白占带宽内存）。
            self.close_connection = True
            if authorized:
                self._send_error_json(413, f"file too large (limit {self.config.max_bytes} bytes)")
            else:
                self._send_error_json(401, "unauthorized")
            return

        # 先消费请求体：即使后面要走错误分支，keep-alive 连接也保持干净。
        body = self._drain_body()

        if not authorized:
            self._send_error_json(401, "unauthorized")
            return
        if length <= 0:
            self._send_error_json(400, "empty body")
            return
        if len(body) > self.config.max_bytes:
            self._send_error_json(413, f"file too large (limit {self.config.max_bytes} bytes)")
            return

        filename, data = self._extract_upload(body)
        ext = self._resolve_ext(filename)
        if ext is None:
            self._send_error_json(415, "unsupported audio extension")
            return
        if not data:
            self._send_error_json(400, "empty file")
            return

        file_id = f"{uuid.uuid4().hex}.{ext}"
        self.config.tmp_dir.mkdir(parents=True, exist_ok=True)
        target = self.config.tmp_dir / file_id
        target.write_bytes(data)
        LOGGER.info("已接收上传 %s（%d 字节）", file_id, len(data))
        self._send_json(
            200,
            {
                "file_id": file_id,
                "url": self.config.public_url(file_id, self.headers.get("Host", "")),
            },
        )

    def _extract_upload(self, body: bytes) -> tuple[str, bytes]:
        """从请求体里取出「文件名 + 内容」。

        支持两种形态：
        1. ``multipart/form-data``（``curl -F "file=@a.mp3"``）——标准用法；
        2. 裸 body + ``X-File-Name`` 头或 ``?filename=`` 查询参数——本项目
           后端走这条路径，避免大文件走 multipart 的额外拷贝。
        """
        content_type = (self.headers.get("Content-Type") or "").strip()
        if content_type.lower().startswith("multipart/form-data"):
            boundary = self._parse_boundary(content_type)
            if not boundary:
                return "", body
            return self._parse_multipart(body, boundary)
        name = self.headers.get("X-File-Name") or ""
        if not name:
            query = parse_qs(urlparse(self.path).query)
            values = query.get("filename") or []
            name = values[0] if values else ""
        return name, body

    @staticmethod
    def _parse_boundary(content_type: str) -> str:
        for chunk in content_type.split(";"):
            chunk = chunk.strip()
            if chunk.lower().startswith("boundary="):
                value = chunk[len("boundary="):].strip()
                return value.strip('"')
        return ""

    @staticmethod
    def _parse_multipart(body: bytes, boundary: str) -> tuple[str, bytes]:
        """极简 multipart/form-data 解析：取第一个带 filename 的 part。"""
        delimiter = b"--" + boundary.encode("utf-8")
        for chunk in body.split(delimiter)[1:]:
            if chunk.startswith(b"--"):  # 结束分隔符
                break
            chunk = chunk.lstrip(b"\r\n")
            head, sep, data = chunk.partition(b"\r\n\r\n")
            if not sep:
                continue
            headers = head.decode("utf-8", "replace")
            match = re.search(r'filename="([^"]*)"', headers)
            if not match:
                continue
            if data.endswith(b"\r\n"):
                data = data[:-2]
            return match.group(1), data
        return "", b""

    def _resolve_ext(self, filename: str) -> str | None:
        """按文件名后缀判定扩展名；无文件名时按 Content-Type 推断。"""
        name = (filename or "").strip().strip('"')
        ext = name.rsplit(".", 1)[-1].strip().lower() if "." in name else ""
        if not ext:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = CONTENT_TYPE_TO_EXT.get(ctype, "")
        if ext not in self.config.allowed_exts:
            return None
        return ext

    # ---- 下载 -------------------------------------------------------------

    def _serve_file(self, raw_id: str, head_only: bool = False) -> None:
        file_id = unquote(raw_id).strip()
        if not FILE_ID_RE.match(file_id):
            self._send_error_json(404, "not found")
            return
        target = self.config.tmp_dir / file_id
        try:
            size = target.stat().st_size
        except OSError:
            self._send_error_json(404, "not found")
            return

        ext = file_id.rsplit(".", 1)[-1]
        content_type = CONTENT_TYPES.get(ext, "application/octet-stream")

        start, end = 0, size - 1
        partial = False
        range_header = self.headers.get("Range")
        if range_header and size > 0:
            parsed = _parse_byte_range(range_header, size)
            if parsed is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            partial = True

        length = max(0, end - start + 1)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            return
        try:
            with target.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            LOGGER.info("客户端提前断开：%s", file_id)
        except OSError as exc:
            LOGGER.warning("读取文件失败 %s: %s", file_id, exc)


def _parse_byte_range(header: str, size: int) -> tuple[int, int] | None:
    """解析单区间 ``Range: bytes=start-end``。

    返回 ``(start, end)``（闭区间）；请求无法满足时返回 ``None``（→ 416）。
    额外兼容 ``bytes=start-``（到文件末尾）与 ``bytes=-N``（末尾 N 字节），
    但**只处理第一段区间**——多区间请求按标准退化为整文件 200。
    """
    value = (header or "").strip()
    if not value.lower().startswith("bytes="):
        return None
    spec = value[len("bytes="):].strip()
    if "," in spec:  # 多区间：退化为整文件响应
        return 0, size - 1
    if "-" not in spec:
        return None
    raw_start, _, raw_end = spec.partition("-")
    raw_start = raw_start.strip()
    raw_end = raw_end.strip()
    try:
        if not raw_start:
            # bytes=-N：末尾 N 字节
            if not raw_end:
                return None
            length = int(raw_end)
            if length <= 0:
                return None
            start = max(0, size - length)
            return start, size - 1
        start = int(raw_start)
        if start < 0 or start >= size:
            return None
        if not raw_end:
            return start, size - 1
        end = int(raw_end)
        if end < start:
            return None
        return start, min(end, size - 1)
    except ValueError:
        return None


class Cleaner(threading.Thread):
    """后台清理线程：删除超过 TTL 的残留临时文件。"""

    def __init__(self, config: RelayConfig) -> None:
        super().__init__(name="kclip-asr-relay-cleaner", daemon=True)
        self.config = config
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.wait(self.config.cleanup_interval):
            try:
                self.sweep()
            except Exception as exc:  # noqa: BLE001 - 清理线程不允许因单次异常退出
                LOGGER.warning("TTL 清理异常: %s", exc)

    def stop(self) -> None:
        self._stop_event.set()

    def sweep(self) -> int:
        """执行一次清理，返回删除的文件数。"""
        tmp_dir = self.config.tmp_dir
        if not tmp_dir.is_dir():
            return 0
        now = time.time()
        removed = 0
        for path in tmp_dir.iterdir():
            try:
                if not path.is_file():
                    continue
                if now - path.stat().st_mtime > self.config.ttl_seconds:
                    path.unlink()
                    removed += 1
                    LOGGER.info("TTL 清理：%s", path.name)
            except OSError:
                continue
        return removed


class RelayServer(ThreadingHTTPServer):
    """带配置与优雅停机支持的 HTTP 服务。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: RelayConfig) -> None:
        super().__init__(address, RelayHandler)
        self.config = config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="K-ClipStudio 云端 ASR 音频中转服务（零依赖）",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("RELAY_HOST", DEFAULT_HOST),
        help=f"监听地址（默认 {DEFAULT_HOST}）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("RELAY_PORT", str(DEFAULT_PORT))),
        help=f"监听端口（默认 {DEFAULT_PORT}）",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("RELAY_TOKEN", ""),
        help="鉴权密钥（等价环境变量 RELAY_TOKEN；必填）",
    )
    parser.add_argument(
        "--public-base-url",
        default=os.environ.get("PUBLIC_BASE_URL", ""),
        help="对外暴露基址，如 http://1.2.3.4:8089（留空则按请求 Host 自动拼接）",
    )
    parser.add_argument(
        "--tmp-dir",
        default=os.environ.get("RELAY_TMP_DIR", DEFAULT_TMP_DIR),
        help=f"临时文件目录（默认 {DEFAULT_TMP_DIR}）",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=int(os.environ.get("RELAY_TTL_SECONDS", str(DEFAULT_TTL_SECONDS))),
        help=f"文件过期秒数（默认 {DEFAULT_TTL_SECONDS}）",
    )
    parser.add_argument(
        "--cleanup-interval",
        type=int,
        default=int(
            os.environ.get("RELAY_CLEANUP_INTERVAL", str(DEFAULT_CLEANUP_INTERVAL))
        ),
        help=f"清理线程扫描间隔秒数（默认 {DEFAULT_CLEANUP_INTERVAL}）",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=int(os.environ.get("RELAY_MAX_BYTES", str(DEFAULT_MAX_BYTES))),
        help=f"单文件体积上限字节（默认 {DEFAULT_MAX_BYTES} = 100MB）",
    )
    parser.add_argument(
        "--allow-ext",
        default=os.environ.get("RELAY_ALLOW_EXT", ",".join(DEFAULT_ALLOWED_EXTS)),
        help="允许的音频扩展名，逗号分隔（默认 mp3）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    token = (args.token or "").strip()
    if not token:
        print(
            "错误：必须配置鉴权密钥。请设置环境变量 RELAY_TOKEN 或 --token，"
            "例如：export RELAY_TOKEN=$(python3 -c 'import secrets;"
            "print(secrets.token_urlsafe(32))')",
            file=sys.stderr,
        )
        return 2

    allowed = tuple(e for e in (args.allow_ext or "").split(",") if e.strip())
    unknown = [e for e in allowed if e.strip(".").lower() not in KNOWN_EXTS]
    if unknown:
        print(f"错误：不支持的扩展名 {unknown}，仅支持 {KNOWN_EXTS}", file=sys.stderr)
        return 2

    config = RelayConfig(
        host=args.host,
        port=args.port,
        token=token,
        public_base_url=args.public_base_url,
        tmp_dir=args.tmp_dir,
        ttl_seconds=args.ttl,
        cleanup_interval=args.cleanup_interval,
        max_bytes=args.max_bytes,
        allowed_exts=tuple(e.strip(".").lower() for e in allowed),
    )
    config.tmp_dir.mkdir(parents=True, exist_ok=True)

    server = RelayServer((config.host, config.port), config)
    cleaner = Cleaner(config)
    cleaner.start()

    def _shutdown(signum: int, _frame: object) -> None:
        LOGGER.info("收到信号 %s，正在退出", signum)
        cleaner.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    LOGGER.info(
        "中转服务已启动 http://%s:%s（tmp=%s ttl=%ss max=%sB ext=%s）",
        config.host,
        config.port,
        config.tmp_dir,
        config.ttl_seconds,
        config.max_bytes,
        ",".join(config.allowed_exts),
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        cleaner.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
