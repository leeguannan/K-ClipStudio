"""百炼 ``qwen3-tts-flash`` 配音自检（离线 Mock，**不发任何网络请求**）。

把 ``app.workers.tts`` 的铁律固化成断言：

1. 端点推导：``DASHSCOPE_BASE_URL``（含 ``sk-ws-`` 专属业务空间域名
   ``*.cn-beijing.maas.aliyuncs.com``）正确推导成
   ``{origin}/api/v1/services/aigc/multimodal-generation/generation``；
   ``DASHSCOPE_TTS_URL`` 显式配置时优先；
2. 请求体形状：``{"model": ..., "input": {"text","voice","language_type":"Chinese"}}``，
   ``Authorization: Bearer <key>`` 原样下发；
3. 响应解析：优先 ``output.audio.url``（下载字节落盘并算时长），
   兼容 ``output.audio.data``（base64 兜底）；
4. 错误分类：401/403 提示检查 Key；404 且含 ``model_not_found`` 提示开通模型；
   429/5xx 按 1s→2s→4s 退避重试；
5. **任何日志/异常文本都不含 API Key 明文**；
6. 音色目录完整（6 个内置音色）+ 未知音色回落默认。

用法::

    cd backend && .venv/bin/python smoke_tts.py          # 纯离线自检
    cd backend && .venv/bin/python smoke_tts.py --live   # 附带真实百炼试听验证

``--live`` 需要仓库根目录 ``.env`` 中已配置 ``DASHSCOPE_API_KEY``。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sys
import wave
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from app.workers import tts as tts_mod  # noqa: E402
from app.workers.tts import (  # noqa: E402
    DEFAULT_PREVIEW_TEXT,
    DEFAULT_VOICE,
    TTS_GENERATION_PATH,
    TTS_VOICES,
    BailianTTS,
    TTSError,
    derive_tts_url,
    normalize_voice,
)

FAILED: list[str] = []

FAKE_KEY = "sk-ws-FAKEKEY0123456789abcdef"
FAKE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# sk-ws- 专属业务空间（WorkspaceId 占位）常见的专属域名。
FAKE_WORKSPACE_BASE_URL = (
    "https://ws-8f3a9c1b.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
)


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


# ---- Mock HTTP 层 ---------------------------------------------------------


class _FakeResponse:
    """最小 httpx.Response 替身。"""

    def __init__(self, status_code: int = 200, text: str = "", content: bytes = b"") -> None:
        self.status_code = status_code
        self.text = text
        self.content = content


def _wav_bytes(seconds: float = 1.5, rate: int = 24000) -> bytes:
    """生成一段合法 PCM WAV（单声道 16bit），用于验证时长解析。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()


class _MockBailian:
    """按调用顺序分发假百炼响应，并记录请求。"""

    def __init__(self, post_responses: list[_FakeResponse], get_responses: list[_FakeResponse]) -> None:
        self.post_responses = list(post_responses)
        self.get_responses = list(get_responses)
        self.posts: list[dict[str, Any]] = []
        self.gets: list[str] = []

    def next_post(self, url: str, payload: dict, headers: dict) -> _FakeResponse:
        self.posts.append({"url": url, "payload": payload, "headers": headers})
        if not self.post_responses:
            raise AssertionError("Mock 响应队列已空，但代码又发起了一次请求")
        return self.post_responses.pop(0)

    def next_get(self, url: str) -> _FakeResponse:
        self.gets.append(url)
        if not self.get_responses:
            raise AssertionError("Mock 下载响应队列已空")
        return self.get_responses.pop(0)


class _patched_http:
    """临时替换 ``httpx.AsyncClient.post/get``（上下文管理器）。"""

    def __init__(self, mock: _MockBailian) -> None:
        self._mock = mock
        self._orig_post: Any = None
        self._orig_get: Any = None

    def __enter__(self) -> _MockBailian:
        self._orig_post = httpx.AsyncClient.post
        self._orig_get = httpx.AsyncClient.get
        mock = self._mock

        async def fake_post(self, url, json=None, headers=None, **kw):  # noqa: ANN001
            return mock.next_post(url, json or {}, headers or {})

        async def fake_get(self, url, **kw):  # noqa: ANN001
            return mock.next_get(url)

        httpx.AsyncClient.post = fake_post  # type: ignore[method-assign]
        httpx.AsyncClient.get = fake_get  # type: ignore[method-assign]
        return mock

    def __exit__(self, *exc: Any) -> None:
        httpx.AsyncClient.post = self._orig_post  # type: ignore[method-assign]
        httpx.AsyncClient.get = self._orig_get  # type: ignore[method-assign]


# ---- 用例 -----------------------------------------------------------------


def check_url_derivation() -> None:
    """铁律 1：端点推导。"""
    derived = derive_tts_url(FAKE_BASE_URL)
    check(
        "公共域名 base_url 推导 TTS 生成端点",
        derived == "https://dashscope.aliyuncs.com" + TTS_GENERATION_PATH,
        derived,
    )

    derived_ws = derive_tts_url(FAKE_WORKSPACE_BASE_URL)
    check(
        "sk-ws- 专属业务空间域名推导 TTS 生成端点",
        derived_ws
        == "https://ws-8f3a9c1b.cn-beijing.maas.aliyuncs.com" + TTS_GENERATION_PATH,
        derived_ws,
    )

    check(
        "端点后缀固定为 /api/v1/services/aigc/multimodal-generation/generation",
        TTS_GENERATION_PATH
        == "/api/v1/services/aigc/multimodal-generation/generation",
        TTS_GENERATION_PATH,
    )

    # BailianTTS 默认从环境变量 DASHSCOPE_BASE_URL 推导。
    env_backup = {
        k: os.environ.get(k)
        for k in ("DASHSCOPE_BASE_URL", "DASHSCOPE_TTS_URL", "KCLIP_TTS_MODEL")
    }
    try:
        os.environ.pop("DASHSCOPE_TTS_URL", None)
        os.environ["DASHSCOPE_BASE_URL"] = FAKE_WORKSPACE_BASE_URL
        os.environ.pop("KCLIP_TTS_MODEL", None)
        client = BailianTTS(api_key=FAKE_KEY)
        check(
            "BailianTTS 默认从 DASHSCOPE_BASE_URL 推导端点",
            client.tts_url
            == "https://ws-8f3a9c1b.cn-beijing.maas.aliyuncs.com"
            + TTS_GENERATION_PATH,
            client.tts_url,
        )
        check(
            "默认模型为 qwen3-tts-flash",
            client.model == "qwen3-tts-flash",
            client.model,
        )

        # 显式 DASHSCOPE_TTS_URL 优先于推导。
        os.environ["DASHSCOPE_TTS_URL"] = "https://custom.example.com/tts"
        client2 = BailianTTS(api_key=FAKE_KEY)
        check(
            "DASHSCOPE_TTS_URL 显式配置优先",
            client2.tts_url == "https://custom.example.com/tts",
            client2.tts_url,
        )

        # KCLIP_TTS_MODEL 覆盖默认模型。
        os.environ.pop("DASHSCOPE_TTS_URL", None)
        os.environ["KCLIP_TTS_MODEL"] = "qwen3-tts-flash-v2"
        client3 = BailianTTS(api_key=FAKE_KEY)
        check(
            "KCLIP_TTS_MODEL 可覆盖模型名",
            client3.model == "qwen3-tts-flash-v2",
            client3.model,
        )
    finally:
        for key, value in env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_voice_catalog() -> None:
    """铁律 6：音色目录 + 回落。"""
    ids = [v["id"] for v in TTS_VOICES]
    expected = ["Vivian", "Moon", "Ethan", "Momo", "Cherry", "Serena"]
    check(
        "内置 6 个精选音色齐全且顺序正确",
        ids == expected,
        ", ".join(ids),
    )
    check(
        "每个音色都有中文名与风格说明",
        all(v.get("name") and v.get("style") for v in TTS_VOICES),
        "; ".join(f"{v['id']}={v['name']}" for v in TTS_VOICES),
    )
    check(
        "默认音色为 Vivian",
        DEFAULT_VOICE == "Vivian" and normalize_voice(None) == "Vivian",
        DEFAULT_VOICE,
    )
    check(
        "未知音色回落 Vivian，大小写不敏感",
        normalize_voice("nobody") == "Vivian" and normalize_voice("moon") == "Moon",
        f"{normalize_voice('nobody')}/{normalize_voice('moon')}",
    )


async def check_request_shape() -> None:
    """铁律 2：请求体形状与鉴权头。"""
    body = {
        "output": {"audio": {"url": "https://dashscope.aliyuncs.com/audio/demo.wav"}}
    }
    mock = _MockBailian(
        [_FakeResponse(200, json.dumps(body))],
        [_FakeResponse(200, content=_wav_bytes(1.0))],
    )
    client = BailianTTS(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    with _patched_http(mock):
        duration = await client.synthesize_to_wav("测试旁白", "Moon", "/tmp/kclip_tts_shape.wav")

    call = mock.posts[0]
    check(
        "POST 打到推导出的 TTS 端点",
        call["url"] == "https://dashscope.aliyuncs.com" + TTS_GENERATION_PATH,
        call["url"],
    )
    check(
        "Authorization 头按 Bearer 原样下发",
        call["headers"].get("Authorization") == f"Bearer {FAKE_KEY}",
        call["headers"].get("Authorization", "")[:14] + "…",
    )
    check(
        "请求体含 model / input.text / input.voice / language_type",
        call["payload"].get("model") == "qwen3-tts-flash"
        and call["payload"]["input"]["text"] == "测试旁白"
        and call["payload"]["input"]["voice"] == "Moon"
        and call["payload"]["input"]["language_type"] == "Chinese",
        json.dumps(call["payload"], ensure_ascii=False),
    )
    check(
        "output.audio.url 路径返回正确时长",
        abs(duration - 1.0) < 0.01,
        f"{duration:.3f}s",
    )


async def check_audio_url_and_data() -> None:
    """铁律 3：URL 下载 + base64 兜底两条解析路径。"""
    tmp = Path("/tmp/kclip_tts_parse")
    tmp.mkdir(parents=True, exist_ok=True)

    # (a) output.audio.url
    mock = _MockBailian(
        [_FakeResponse(200, json.dumps({"output": {"audio": {"url": "https://x.test/a.wav"}}}))],
        [_FakeResponse(200, content=_wav_bytes(2.0))],
    )
    client = BailianTTS(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    out = tmp / "url.wav"
    with _patched_http(mock):
        dur = await client.synthesize_to_wav("旁白一", "Vivian", out)
    with wave.open(str(out), "rb") as wf:
        frames, rate = wf.getnframes(), wf.getframerate()
    check(
        "output.audio.url 下载落盘为标准 WAV 且时长正确",
        out.exists() and abs(dur - 2.0) < 0.01 and abs(frames / rate - 2.0) < 0.01,
        f"dur={dur:.3f}s frames={frames} rate={rate}",
    )
    check(
        "临时 .part 文件已清理",
        not (tmp / "url.wav.part").exists(),
    )

    # (b) output.audio.data（base64）
    raw = _wav_bytes(0.5)
    body = {
        "output": {"audio": {"data": base64.b64encode(raw).decode("ascii")}}
    }
    mock2 = _MockBailian([_FakeResponse(200, json.dumps(body))], [])
    out2 = tmp / "data.wav"
    with _patched_http(mock2):
        dur2 = await client.synthesize_to_wav("旁白二", "Vivian", out2)
    check(
        "output.audio.data base64 兜底解析并算时长",
        abs(dur2 - 0.5) < 0.01 and out2.exists(),
        f"dur={dur2:.3f}s",
    )

    # (c) 两个字段都缺失 → 明确报错
    mock3 = _MockBailian([_FakeResponse(200, json.dumps({"output": {"audio": {}}}))], [])
    try:
        with _patched_http(mock3):
            await client.synthesize_to_wav("旁白三", "Vivian", tmp / "none.wav")
        ok = False
        detail = "未抛异常"
    except TTSError as exc:
        ok = "缺少音频内容" in str(exc)
        detail = str(exc)[:60]
    check("音频字段缺失时抛 TTSError", ok, detail)


async def check_error_classification() -> None:
    """铁律 4/5：错误分类与密钥零泄漏。"""
    client = BailianTTS(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)

    # 401
    mock = _MockBailian([_FakeResponse(401, json.dumps({"error": {"message": "invalid key"}}))], [])
    try:
        with _patched_http(mock):
            await client.synthesize_to_wav("x", "Vivian", "/tmp/kclip_tts_401.wav")
        ok, detail = False, "未抛异常"
    except TTSError as exc:
        text = str(exc)
        ok = "401" in text and FAKE_KEY not in text
        detail = text[:80]
    check("401 提示检查 Key 且不泄漏明文", ok, detail)

    # 404 + model_not_found
    mock = _MockBailian(
        [_FakeResponse(404, json.dumps({"code": "model_not_found", "message": "x"}))], []
    )
    try:
        with _patched_http(mock):
            await client.synthesize_to_wav("x", "Vivian", "/tmp/kclip_tts_404.wav")
        ok, detail = False, "未抛异常"
    except TTSError as exc:
        text = str(exc)
        ok = "未开通模型" in text and FAKE_KEY not in text
        detail = text[:90]
    check("404 + model_not_found 提示开通 qwen3-tts-flash", ok, detail)

    # 404 其它原因
    mock = _MockBailian([_FakeResponse(404, "not found")], [])
    try:
        with _patched_http(mock):
            await client.synthesize_to_wav("x", "Vivian", "/tmp/kclip_tts_404b.wav")
        ok, detail = False, "未抛异常"
    except TTSError as exc:
        text = str(exc)
        ok = "核对地域与端点" in text and FAKE_KEY not in text
        detail = text[:70]
    check("404 其它原因提示核对端点", ok, detail)

    # 500 响应体里带 Key → 必须被脱敏（max_retries=0 让它第一次就失败）
    mock = _MockBailian(
        [_FakeResponse(500, f"internal error, key={FAKE_KEY} leaked")], []
    )
    client_no_retry = BailianTTS(
        api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=0
    )
    try:
        with _patched_http(mock):
            await client_no_retry.synthesize_to_wav(
                "x", "Vivian", "/tmp/kclip_tts_500.wav"
            )
        ok, detail = False, "未抛异常"
    except TTSError as exc:
        text = str(exc)
        ok = FAKE_KEY not in text and "***" in text
        detail = text[:80]
    check("500 响应体中的 Key 被脱敏为 ***", ok, detail)

    # 未配置 Key
    env_key_backup = {
        k: os.environ.get(k)
        for k in ("DASHSCOPE_API_KEY", "KCLIP_LLM_API_KEY")
    }
    try:
        os.environ.pop("DASHSCOPE_API_KEY", None)
        os.environ.pop("KCLIP_LLM_API_KEY", None)
        empty = BailianTTS(base_url=FAKE_BASE_URL)
        await empty.synthesize_to_wav("x", "Vivian", "/tmp/kclip_tts_nokey.wav")
        ok, detail = False, "未抛异常"
    except TTSError as exc:
        ok = "DASHSCOPE_API_KEY" in str(exc)
        detail = str(exc)[:60]
    finally:
        for key, value in env_key_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    check("未配置 API Key 时立即失败并给出配置指引", ok, detail)


async def check_retry_backoff() -> None:
    """铁律 4：429 退避重试。"""
    backoff_backup = tts_mod._RETRY_BACKOFF_SECONDS
    tts_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.02, 0.04)
    try:
        body = {"output": {"audio": {"url": "https://x.test/a.wav"}}}
        mock = _MockBailian(
            [
                _FakeResponse(429, "too many requests"),
                _FakeResponse(200, json.dumps(body)),
            ],
            [_FakeResponse(200, content=_wav_bytes(0.4))],
        )
        client = BailianTTS(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=2)
        with _patched_http(mock):
            dur = await client.synthesize_to_wav("x", "Vivian", "/tmp/kclip_tts_429.wav")
        check(
            "429 按退避序列重试后成功",
            len(mock.posts) == 2 and abs(dur - 0.4) < 0.01,
            f"attempts={len(mock.posts)} dur={dur:.3f}s",
        )

        # 超过重试上限 → 明确失败
        mock2 = _MockBailian(
            [
                _FakeResponse(503, "unavailable"),
                _FakeResponse(503, "unavailable"),
                _FakeResponse(503, "unavailable"),
            ],
            [],
        )
        client2 = BailianTTS(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=2)
        try:
            with _patched_http(mock2):
                await client2.synthesize_to_wav("x", "Vivian", "/tmp/kclip_tts_503.wav")
            ok, detail = False, "未抛异常"
        except TTSError as exc:
            ok = "暂时不可用" in str(exc) and FAKE_KEY not in str(exc)
            detail = str(exc)[:70]
        check("5xx 超过重试上限后失败且不泄漏 Key", ok, detail)
    finally:
        tts_mod._RETRY_BACKOFF_SECONDS = backoff_backup


async def check_preview_bytes() -> None:
    """试听接口返回标准 WAV 字节。"""
    mock = _MockBailian(
        [
            _FakeResponse(
                200,
                json.dumps({"output": {"audio": {"url": "https://x.test/p.wav"}}}),
            )
        ],
        [_FakeResponse(200, content=_wav_bytes(0.8))],
    )
    client = BailianTTS(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    with _patched_http(mock):
        data = await client.synthesize_preview_bytes("Vivian")
    check(
        "试听返回 WAV 字节（RIFF 头）",
        data[:4] == b"RIFF" and data[8:12] == b"WAVE",
        f"{len(data)} bytes",
    )
    check(
        "试听请求使用默认台词",
        mock.posts[0]["payload"]["input"]["text"] == DEFAULT_PREVIEW_TEXT,
        mock.posts[0]["payload"]["input"]["text"][:24] + "…",
    )


async def check_live() -> None:
    """--live：真实百炼试听一条 Vivian。"""
    root = Path(__file__).resolve().parent.parent
    env_file = root / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    client = BailianTTS()
    if not client.is_configured():
        print("SKIP  live 试听 —— 未配置 DASHSCOPE_API_KEY")
        return
    try:
        data = await client.synthesize_preview_bytes("Vivian")
        ok = data[:4] == b"RIFF" and data[8:12] == b"WAVE" and len(data) > 1024
        check(
            "live：百炼 Vivian 试听返回合法 WAV",
            ok,
            f"{len(data)} bytes, endpoint={client.tts_url}",
        )
    except TTSError as exc:
        check("live：百炼 Vivian 试听返回合法 WAV", False, str(exc)[:160])


async def main() -> int:
    check_url_derivation()
    check_voice_catalog()
    await check_request_shape()
    await check_audio_url_and_data()
    await check_error_classification()
    await check_retry_backoff()
    await check_preview_bytes()
    if "--live" in sys.argv:
        await check_live()
    print()
    if FAILED:
        print(f"SMOKE FAILED —— {len(FAILED)} 项未通过: {FAILED}")
        return 1
    print("TTS SMOKE OK —— 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
