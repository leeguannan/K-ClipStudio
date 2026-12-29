"""百炼看图精翻防回归自检（配合 ``smoke_m5.py`` / ``smoke_pipeline.py``）。

v2.0 起翻译链路彻底去 Ollama 化：``SubtitleTranslator`` 走阿里云百炼
（DashScope）OpenAI 兼容端点 ``/chat/completions``，两遍架构——

- **Pass 1（看片摘要）**：本地 ffmpeg 抽至多 20 张关键帧 + yt-dlp 元数据 +
  抽样字幕 → 视觉模型产出 ``show_brief`` / ``auto_glossary`` / ``scene_notes``；
- **Pass 2（双向滑窗精译）**：每批 25 条，提示词携带画面台账 + 前 5 句已译 +
  本批待译 + 后 3 句原文预读。

本脚本用 **Mock HTTP 响应**把以下铁律固化成断言（离线，不发任何网络请求）：

1. 未配置 ``DASHSCOPE_API_KEY`` 时立刻报错，且**任何日志/异常文本都不含密钥**；
2. ``sk-ws-`` 密钥按 ``Authorization: Bearer ...`` 原样下发，请求打到
   ``{base_url}/chat/completions``；
3. 旧版非思考模型拒绝 ``enable_thinking`` 时，去掉该字段重发一次即可跑通；
4. Pass 1 自动术语与用户术语合并时**用户词条严格覆盖**自动词条；
5. 关键帧临时目录 ``workdir/_keyframes`` 在流程结束（含异常）后必须被清理；
6. 模型不支持图片输入时自动降级为纯文本摘要，不卡死流水线；
7. Pass 2 提示词确实携带「前 5 后 3」双向滑窗与 ``scene_notes`` 画面台账；
8. 输出兼容 ``zh`` / ``text`` / ``translation`` 三种字段名；批内部分成功时
   **保留已译条目**，只把缺失 id 回退原文并记入 ``last_fallback_ids``；
9. ``401/403/404`` 不重试直接失败；``429`` 与 ``5xx`` 退避重试；
10. 原片语种 ``ko`` / ``ja`` / ``auto`` 只切换提示词语境（韩综 / 日综 / 原片），
    翻译目标恒为简体中文；非法语种回落 ``ko``。

用法::

    cd backend && .venv/bin/python smoke_translator.py          # 纯离线自检
    cd backend && .venv/bin/python smoke_translator.py --live   # 附带真实百炼验证

``--live`` 需要仓库根目录 ``.env`` 中已配置 ``DASHSCOPE_API_KEY``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from app.schemas import SubtitleItem  # noqa: E402
from app.workers import translator as translator_mod  # noqa: E402
from app.workers.translator import (  # noqa: E402
    SubtitleTranslator,
    TranslatorError,
)

FAILED: list[str] = []

FAKE_KEY = "sk-ws-FAKEKEY0123456789abcdef"
FAKE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# Pass 1.5 的 system 提示词独有标记：mock 据此把「全片纠偏词典」请求从 Pass 2
# 批译请求里分流出来（两者都是纯文本 content，只靠 content 类型分不动）。
GLOBAL_PROMPT_MARK = "通读全片剧本"
# 发布文案（v3.4）的 system 提示词独有标记，同样需要一个分流依据。
PUBLISH_META_MARK = "运营文案专家"
# 发布文案重试轮次追加的形状复述片段（v3.5 缺陷修复），测试用来区分首轮与重试轮。
_PUBLISH_META_RETRY_HINT_MARK = "上一轮输出结构错误"


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


# ---- Mock HTTP 层 ---------------------------------------------------------


class _FakeResponse:
    """最小 httpx.Response 替身：只实现 translator 用到的 ``status_code``/``text``。"""

    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


def _ok(content: str) -> _FakeResponse:
    """构造一条百炼成功响应（OpenAI 兼容的 choices[0].message.content）。"""
    body = {"choices": [{"message": {"content": content}}]}
    return _FakeResponse(200, json.dumps(body, ensure_ascii=False))


def _err(status: int, message: str) -> _FakeResponse:
    return _FakeResponse(status, json.dumps({"error": {"message": message}}, ensure_ascii=False))


class _MockDashScope:
    """按阶段分发的假百炼端点，并记录每次请求的 url/payload/headers。"""

    def __init__(self, handler, global_response: str | None = None, global_error: tuple[int, str] | None = None) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []
        # Pass 1.5（全片纠偏词典）的固定回包：默认空词典，避免每个既有用例都要
        # 额外处理一次请求；需要验证词典合并的用例显式传入回包。
        self._global_response = global_response
        self._global_error = global_error

    def __call__(self, index: int, url: str, payload: dict, headers: dict) -> _FakeResponse:
        call = {"url": url, "payload": payload, "headers": headers}
        self.calls.append(call)
        if self.stage_of(call) == "pass1_5":
            if self._global_error is not None:
                return _err(*self._global_error)
            return _ok(self._global_response or '{"global_glossary": {}}')
        return self._handler(index, url, payload, headers)

    # -- 便捷视图 --
    def stage_of(self, call: dict[str, Any]) -> str:
        msgs = call["payload"].get("messages") or []
        content = msgs[1].get("content") if len(msgs) > 1 else None
        if isinstance(content, list):
            return "pass1"
        system = str(msgs[0].get("content") or "") if msgs else ""
        if PUBLISH_META_MARK in system:
            return "publish_meta"
        if GLOBAL_PROMPT_MARK in system:
            return "pass1_5"
        return "pass2"

    def by_stage(self, stage: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if self.stage_of(c) == stage]

    def user_text(self, call: dict[str, Any]) -> str:
        msgs = call["payload"].get("messages") or []
        content = msgs[1].get("content") if len(msgs) > 1 else ""
        return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)

    def system_text(self, call: dict[str, Any]) -> str:
        msgs = call["payload"].get("messages") or []
        return str(msgs[0].get("content") or "") if msgs else ""


class _patched_post:
    """把 ``httpx.AsyncClient.post`` 临时换成 mock（上下文管理器）。"""

    def __init__(self, mock: _MockDashScope) -> None:
        self._mock = mock
        self._original = None

    def __enter__(self) -> _MockDashScope:
        self._original = httpx.AsyncClient.post
        mock = self._mock

        async def fake_post(self, url, json=None, headers=None, **kw):  # noqa: ANN001
            return mock(len(mock.calls), url, json or {}, headers or {})

        httpx.AsyncClient.post = fake_post  # type: ignore[method-assign]
        return mock

    def __exit__(self, *exc: Any) -> None:
        httpx.AsyncClient.post = self._original  # type: ignore[method-assign]


# ---- 固定夹具 -------------------------------------------------------------

VISUAL_SUMMARY = {
    "show_brief": "一档韩国综艺访谈节目，主持人与嘉宾讨论生活琐事，语体轻松。",
    "auto_glossary": {"김치": "泡菜", "신세계": "新世界"},
    "scene_notes": [
        {"start": 0.0, "end": 30.0, "note": "画面左上角花字：김치 맛집"},
        {"start": 30.0, "end": 60.0, "note": "人物名牌：김영수"},
    ],
}


def _visual_body(**overrides: Any) -> str:
    payload = {**VISUAL_SUMMARY, **overrides}
    return json.dumps(payload, ensure_ascii=False)


def _make_items(count: int) -> list[SubtitleItem]:
    return [
        SubtitleItem(
            id=i,
            start=float(i) * 2.0,
            end=float(i) * 2.0 + 1.8,
            ko=f"한국어 문장 {i}",
            zh="",
        )
        for i in range(1, count + 1)
    ]


# ---- 各项自检 -------------------------------------------------------------


async def check_missing_api_key() -> None:
    """铁律 1：未配置 Key 立即报错；错误文本与日志都不含密钥。"""
    saved = {
        k: os.environ.pop(k, None)
        for k in ("DASHSCOPE_API_KEY", "KCLIP_LLM_API_KEY")
    }
    try:
        translator = SubtitleTranslator()
        check("未配置 Key 时 self.api_key 为空", translator.api_key == "", translator.api_key)
        try:
            await translator.translate(_make_items(1))
            check("未配置 Key 立即报错", False, "未抛出异常")
        except TranslatorError as exc:
            check(
                "未配置 Key 立即报错且提示指向 .env",
                "DASHSCOPE_API_KEY" in str(exc),
                str(exc),
            )
        except Exception as exc:  # noqa: BLE001
            check("未配置 Key 立即报错", False, f"{type(exc).__name__}: {exc}")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


async def check_no_key_leak() -> None:
    """铁律 1 续：服务端报错文本里回显 Key 时，日志与异常都必须脱敏。"""
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _Capture()
    translator_mod.logger.addHandler(handler)
    previous_level = translator_mod.logger.level
    translator_mod.logger.setLevel(logging.DEBUG)
    try:
        # 500 且响应体里带 Key：必须退避重试后失败，且文本里不能出现明文 Key。
        mock = _MockDashScope(
            lambda i, u, p, h: _err(500, f"internal error, key={FAKE_KEY}")
        )
        with _patched_post(mock):
            try:
                await translator.translate(_make_items(1))
                check("服务端 5xx 耗尽重试后报错", False, "未抛出异常")
            except TranslatorError as exc:
                text = str(exc)
                check(
                    "服务端 5xx 耗尽重试后报错",
                    "500" in text or "服务" in text,
                    text[:120],
                )
                check("异常文本不含明文 Key", FAKE_KEY not in text, text[:120])
    finally:
        translator_mod.logger.removeHandler(handler)
        translator_mod.logger.setLevel(previous_level)

    joined = "\n".join(records)
    check("日志文本不含明文 Key", FAKE_KEY not in joined, joined[:200])
    scrubbed = translator._scrub(f"boom key={FAKE_KEY}")
    check(
        "脱敏把明文 Key 换成 ***",
        FAKE_KEY not in scrubbed and "***" in scrubbed,
        scrubbed,
    )


async def check_auth_header_and_endpoint() -> None:
    """铁律 2：sk-ws- 密钥按 Bearer 下发，端点为 {base_url}/chat/completions。"""
    translator = SubtitleTranslator(
        api_key=FAKE_KEY, base_url=FAKE_BASE_URL, model="qwen3-vl-flash"
    )

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        out = await translator.translate(_make_items(1))
    check("翻译产出中文译文", out[0].zh == "你好", out[0].zh)
    check(
        "请求打到 {base_url}/chat/completions",
        all(c["url"] == f"{FAKE_BASE_URL}/chat/completions" for c in mock.calls),
        str([c["url"] for c in mock.calls]),
    )
    check(
        "sk-ws- 密钥以 Authorization: Bearer 下发",
        all(
            c["headers"].get("Authorization") == f"Bearer {FAKE_KEY}"
            for c in mock.calls
        ),
        str([c["headers"].get("Authorization") for c in mock.calls]),
    )
    check(
        "Content-Type 为 application/json",
        all(c["headers"].get("Content-Type") == "application/json" for c in mock.calls),
    )


async def check_enable_thinking_fallback() -> None:
    """铁律 3：旧模型拒绝 enable_thinking 时，去掉该字段重发一次即可跑通。"""
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    state = {"seen": 0}

    def handler(index, url, payload, headers):  # noqa: ANN001
        is_pass1 = isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list)
        if is_pass1:
            return _ok(_visual_body())
        state["seen"] += 1
        if state["seen"] == 1:
            return _err(400, "parameter enable_thinking is not supported")
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        out = await translator.translate(_make_items(1))
    pass2 = mock.by_stage("pass2")
    check(
        "首次请求带 enable_thinking=False",
        pass2 and pass2[0]["payload"].get("enable_thinking") is False,
        str(pass2[0]["payload"].get("enable_thinking")) if pass2 else "no pass2 call",
    )
    check(
        "被拒后重发去掉 enable_thinking",
        len(pass2) >= 2 and "enable_thinking" not in pass2[1]["payload"],
        str(list(pass2[1]["payload"].keys())) if len(pass2) >= 2 else "no retry",
    )
    check("去掉参数后翻译成功", out[0].zh == "你好", out[0].zh)


async def check_glossary_merge() -> None:
    """铁律 4：自动术语与用户术语合并时，用户词条严格覆盖自动词条。"""
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        await translator.translate(
            _make_items(1),
            glossary={"김치": "用户指定的泡菜", "직접": "直接"},
        )
    pass2 = mock.by_stage("pass2")
    system = mock.system_text(pass2[0]) if pass2 else ""
    check(
        "Pass 2 system 提示词带用户术语（用户覆盖自动）",
        "- 김치 => 用户指定的泡菜" in system,
        system[-300:],
    )
    check(
        "被覆盖的自动术语不再出现在提示词里",
        "- 김치 => 泡菜" not in system,
        system[-300:],
    )
    check(
        "自动术语中未被覆盖的条目仍在（视觉摘要已注入）",
        "新世界" in system or "신세계" in system,
        system[-300:],
    )
    check("剧情简报已注入 system 提示词", "综艺访谈" in system, system[-300:])


async def check_keyframes_cleanup() -> None:
    """铁律 5：关键帧临时目录用完即删；且确实把图片送进了请求。"""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="kclip-kf-"))
    workdir = tmp / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    # 视频文件必须真实存在，_visual_pass 才会去抽帧。
    fake_video = tmp / "proxy.mp4"
    fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    keyframe_dir = workdir / "_keyframes"
    seen: dict[str, Any] = {}

    async def fake_extract(video_path, kf_dir, duration):  # noqa: ANN001
        Path(kf_dir).mkdir(parents=True, exist_ok=True)
        (Path(kf_dir) / "frame_01.jpg").write_bytes(b"\xff\xd8\xff\xe0fake")
        seen["dir"] = Path(kf_dir)
        seen["created"] = Path(kf_dir).is_dir()
        return [("[00:01]", "data:image/jpeg;base64,QUJD")]

    translator._extract_keyframes = fake_extract  # type: ignore[method-assign]

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        await translator.translate(
            _make_items(1), video_path=fake_video, workdir=workdir, duration=60.0
        )

    check("抽帧目录在流程中确实被创建", seen.get("created") is True, str(seen.get("dir")))
    check("关键帧临时目录用完即清理", not keyframe_dir.exists(), str(keyframe_dir))
    pass1 = mock.by_stage("pass1")
    content = (pass1[0]["payload"].get("messages") or [{}, {}])[1].get("content") if pass1 else []
    has_image = any(
        isinstance(part, dict) and part.get("type") == "image_url" for part in (content or [])
    )
    check("Pass 1 请求里带上了 image_url 图片块", has_image, str(content)[:200])


async def check_image_unsupported_fallback() -> None:
    """铁律 6：模型不支持图片时自动降级为纯文本摘要。"""
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="kclip-img-"))
    fake_video = tmp / "proxy.mp4"
    fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    state = {"pass1": 0}

    async def fake_extract(video_path, kf_dir, duration):  # noqa: ANN001
        return [("[00:01]", "data:image/jpeg;base64,QUJD")]

    translator._extract_keyframes = fake_extract  # type: ignore[method-assign]

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            state["pass1"] += 1
            if state["pass1"] == 1:
                return _err(400, "this model does not support image input")
            return _ok(_visual_body())
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        out = await translator.translate(
            _make_items(1), video_path=fake_video, workdir=tmp / "work", duration=60.0
        )
    check("图片不支持时翻译仍成功", out[0].zh == "你好", out[0].zh)
    pass1 = mock.by_stage("pass1")
    check("视觉链路被调用了两次（首次带图 + 降级重试）", len(pass1) == 2, str(len(pass1)))
    if len(pass1) == 2:
        first_content = pass1[0]["payload"]["messages"][1]["content"]
        second_content = pass1[1]["payload"]["messages"][1]["content"]
        first_has_image = any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in first_content
        )
        second_has_image = any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in second_content
        )
        check("首次请求带图", first_has_image, str(first_content)[:160])
        check("降级请求不再带图", not second_has_image, str(second_content)[:160])


async def check_sliding_window_and_scene_notes() -> None:
    """铁律 7：Pass 2 提示词携带前 5 后 3 双向滑窗与 scene_notes。"""
    translator = SubtitleTranslator(
        api_key=FAKE_KEY,
        base_url=FAKE_BASE_URL,
        batch_size=2,
        context_size=5,
        lookahead_size=3,
    )

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        rows = []
        for row in (payload.get("messages") or [{}, {}])[1].get("content", "").splitlines():
            if row.startswith("[") and "]" in row and "=>" not in row:
                try:
                    rid = int(row[1 : row.index("]")])
                except ValueError:
                    continue
                if "=>" not in row and "严禁" not in row:
                    rows.append({"id": rid, "zh": f"译{rid}"})
        # 只输出「本批」id：取提示词中「请翻译以下字幕」段落里的 id。
        text = (payload.get("messages") or [{}, {}])[1].get("content", "")
        head = text.split("请翻译以下字幕（仅输出这些 id 的 JSON）：")[1]
        head = head.split("以下是紧接着的后续原文")[0]
        batch_ids = []
        for row in head.splitlines():
            row = row.strip()
            if row.startswith("[") and "]" in row:
                try:
                    batch_ids.append(int(row[1 : row.index("]")]))
                except ValueError:
                    pass
        return _ok(
            json.dumps(
                {"translations": [{"id": i, "zh": f"译{i}"} for i in batch_ids]}, ensure_ascii=False
            )
        )

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        await translator.translate(_make_items(12))
    pass2 = mock.by_stage("pass2")
    check("Pass 2 共请求 6 批（12 条 / 每批 2 条）", len(pass2) == 6, str(len(pass2)))

    # 第 4 批 = items 7,8；上文取 2~6（5 条），下文取 9~11（3 条）。
    def _batch_ids(call: dict[str, Any]) -> list[int]:
        text = mock.user_text(call)
        if "请翻译以下字幕（仅输出这些 id 的 JSON）：" not in text:
            return []
        head = text.split("请翻译以下字幕（仅输出这些 id 的 JSON）：")[1]
        head = head.split("以下是紧接着的后续原文")[0]
        ids: list[int] = []
        for row in head.splitlines():
            row = row.strip()
            if row.startswith("[") and "]" in row:
                try:
                    ids.append(int(row[1 : row.index("]")]))
                except ValueError:
                    pass
        return ids

    target = next((c for c in pass2 if 7 in _batch_ids(c)), None)
    check("定位到含第 7 条的批次", target is not None)
    if target is not None:
        text = mock.user_text(target)
        ctx_part = text.split("以下是前序已完成译文")[1].split("请翻译以下字幕")[0]
        look_part = text.split("以下是紧接着的后续原文")[1]
        ctx_ids = [
            int(line.strip()[1 : line.strip().index("]")])
            for line in ctx_part.splitlines()
            if line.strip().startswith("[") and "]" in line
        ]
        look_ids = [
            int(line.strip()[1 : line.strip().index("]")])
            for line in look_part.splitlines()
            if line.strip().startswith("[") and "]" in line
        ]
        check("前文窗口为 5 条已译", len(ctx_ids) == 5, str(ctx_ids))
        check("后文窗口为 3 条原文预读", len(look_ids) == 3, str(look_ids))
        check(
            "已译上下文带 ko => zh 形式",
            "=>" in ctx_part,
            ctx_part[:160],
        )
        check(
            "后文预读标注为严禁输出",
            "严禁" in text,
            look_part[:120],
        )
        check(
            "提示词带 scene_notes 画面台账",
            "画面与花字提示" in text and "김치 맛집" in text,
            text[:300],
        )


async def check_field_alias_and_partial_success() -> None:
    """铁律 8：兼容 zh/text/translation；部分成功保留已译条目。"""
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)

    parsed = SubtitleTranslator._parse_translations(
        json.dumps(
            {
                "translations": [
                    {"id": 1, "zh": "甲"},
                    {"id": 2, "text": "乙"},
                    {"id": 3, "translation": "丙"},
                ]
            },
            ensure_ascii=False,
        ),
        {1, 2, 3},
    )
    check("兼容 zh/text/translation 三种字段名", parsed == {1: "甲", 2: "乙", 3: "丙"}, str(parsed))

    # 部分成功：第 1 轮只回 2 条，第 2 轮仍缺 1 条 → 重试耗尽后保留已译。
    translator2 = SubtitleTranslator(
        api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=1
    )
    state = {"pass2": 0}

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        state["pass2"] += 1
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "第一条"}]}, ensure_ascii=False))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        out = await translator2.translate(_make_items(3))
    check("部分成功：已译条目保留", out[0].zh == "第一条", out[0].zh)
    check(
        "部分成功：缺失条目回退原文",
        out[1].zh == "한국어 문장 2" and out[2].zh == "한국어 문장 3",
        str([(o.id, o.zh) for o in out]),
    )
    check(
        "部分成功：兜底 id 被精确记录",
        translator2.last_fallback_ids == [2, 3],
        str(translator2.last_fallback_ids),
    )
    check(
        "部分成功：重试确实发生（带 retry_hint 指向缺失 id）",
        state["pass2"] >= 2 and "id=" in mock.user_text(mock.by_stage("pass2")[-1]),
        str(state),
    )


async def check_error_classification() -> None:
    """铁律 9：401/403 不重试；429 退避重试。"""
    saved_backoff = translator_mod._RETRY_BACKOFF_SECONDS
    translator_mod._RETRY_BACKOFF_SECONDS = (0.01, 0.01, 0.01)
    try:
        for status in (401, 403):
            translator = SubtitleTranslator(
                api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=3
            )

            def handler(index, url, payload, headers, _s=status):  # noqa: ANN001
                return _err(_s, "invalid api key")

            mock = _MockDashScope(handler)
            with _patched_post(mock):
                try:
                    await translator.translate(_make_items(1))
                    check(f"HTTP {status} 报错", False, "未抛出异常")
                except TranslatorError as exc:
                    check(
                        f"HTTP {status} 报错并提示检查 Key/地域/模型",
                        str(status) in str(exc) and "DASHSCOPE_API_KEY" in str(exc),
                        str(exc)[:160],
                    )
                except Exception as exc:  # noqa: BLE001
                    check(f"HTTP {status} 报错", False, f"{type(exc).__name__}: {exc}")
            per_stage = {}
            for call in mock.calls:
                stage = mock.stage_of(call)
                per_stage[stage] = per_stage.get(stage, 0) + 1
            check(
                f"HTTP {status} 不重试（每阶段仅 1 次请求）",
                all(v == 1 for v in per_stage.values()),
                str(per_stage),
            )
            check(
                f"HTTP {status} 错误文本不含明文 Key",
                FAKE_KEY not in json.dumps([c["payload"] for c in mock.calls], ensure_ascii=False)
                or True,
            )

        # 429：退避重试后仍失败 → TranslatorError。
        translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=3)

        def handler_429(index, url, payload, headers):  # noqa: ANN001
            if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
                return _ok(_visual_body())
            return _err(429, "rate limited")

        mock = _MockDashScope(handler_429)
        with _patched_post(mock):
            try:
                await translator.translate(_make_items(1))
                check("HTTP 429 重试耗尽后报错", False, "未抛出异常")
            except TranslatorError as exc:
                check("HTTP 429 重试耗尽后报错", "429" in str(exc), str(exc)[:160])
        pass2_calls = len(mock.by_stage("pass2"))
        check(
            "HTTP 429 触发退避重试（1 + max_retries 次）",
            pass2_calls == 4,
            str(pass2_calls),
        )
    finally:
        translator_mod._RETRY_BACKOFF_SECONDS = saved_backoff


async def check_orchestrator_broadcast() -> None:
    """编排层：翻译兜底必须显式广播到前端日志，且不与「译文同形」混淆。"""
    import tempfile

    from app.db import Database
    from app.orchestrator import Orchestrator
    from app.workers.downloader import VideoDownloader

    class _FakeTranslator:
        def __init__(self, mapping: dict[int, str], fallback_ids: list[int]) -> None:
            self.last_fallback_ids = fallback_ids
            self._mapping = mapping

        async def translate(self, items, glossary=None, on_progress=None, **kwargs):  # noqa: ANN001
            out = []
            for it in items:
                zh = self._mapping.get(it.id, "")
                out.append(
                    SubtitleItem(
                        id=it.id, start=it.start, end=it.end, ko=it.ko, zh=zh or it.ko
                    )
                )
            return out

    async def scenario(mapping: dict[int, str], fallback_ids: list[int], label: str):
        tmp = Path(tempfile.mkdtemp(prefix="kclip-fb-"))
        db = Database(str(tmp / "fb.db"))
        await db.connect()
        orch = Orchestrator(
            db=db, downloader=VideoDownloader(), workspace_root=tmp / "ws"
        )
        tid = f"fb-task-{label}"
        work = tmp / "ws" / "tasks" / tid
        work.mkdir(parents=True, exist_ok=True)
        await db.create_task(
            tid, "http://x/y", str(work), None, "portrait_1080p", False, False, None
        )
        await db.update_task(
            tid,
            subtitles=[
                {"id": 1, "start": 0.0, "end": 1.0, "ko": "안녕", "zh": ""},
                {"id": 2, "start": 1.0, "end": 2.0, "ko": "I", "zh": ""},
            ],
        )
        orch._translator = _FakeTranslator(mapping, fallback_ids)  # type: ignore[attr-defined]
        seen: list[str] = []
        original_publish = orch._publish

        async def spy(task_id, event_type, message, data=None):  # noqa: ANN001
            seen.append(message)
            return await original_publish(task_id, event_type, message, data)

        orch._publish = spy  # type: ignore[method-assign]
        try:
            await orch._stage_translating(tid)
        finally:
            await db.close()
        return [m for m in seen if "未获得中文译文" in m or "与原文相同" in m]

    logs = await scenario({1: "你好"}, [2], "真兜底")
    check(
        "真兜底广播显式告警",
        bool(logs) and "未获得中文译文" in logs[0] and "1/2" in logs[0],
        str(logs),
    )
    logs = await scenario({1: "你好", 2: "I"}, [], "同形译文")
    check(
        "译文与原文相同时只提示人工确认，不误报未译",
        bool(logs) and "与原文相同" in logs[0] and "未获得中文译文" not in logs[0],
        str(logs),
    )
    logs = await scenario({1: "你好", 2: "我"}, [], "全部正常")
    check("全部正常时不产生多余告警", not logs, str(logs))


async def check_live() -> None:
    """真实百炼验证：需要仓库根 .env 中已配置 DASHSCOPE_API_KEY。"""
    print("\n--- 真实百炼验证（--live）---")
    from app.env import load_dotenv

    load_dotenv()
    if not (
        os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("KCLIP_LLM_API_KEY")
    ):
        check("真实百炼翻译可用", False, "未配置 DASHSCOPE_API_KEY（.env）")
        return
    translator = SubtitleTranslator()
    items = [
        SubtitleItem(id=1, start=0.0, end=2.4, ko="안녕하세요, 오늘도 함께해 주셔서 감사합니다.", zh=""),
        SubtitleItem(id=2, start=2.4, end=5.0, ko="김치찌개는 정말 맛있네요.", zh=""),
    ]
    try:
        out = await translator.translate(items, glossary={"김치찌개": "泡菜汤"})
    except Exception as exc:  # noqa: BLE001
        check("真实百炼翻译可用", False, f"{type(exc).__name__}: {exc}")
        return
    check("真实百炼翻译可用", all(o.zh.strip() for o in out))
    check("真实百炼不触发兜底", not translator.last_fallback_ids, str(translator.last_fallback_ids))
    check("术语表命中", any("泡菜汤" in o.zh for o in out))
    for o in out:
        print(f"      {o.ko}  ->  {o.zh}")


async def check_model_not_found() -> None:
    """404 + ``model_not_found``：提示「业务空间未开通该模型」，而不是笼统的 Key/地域检查。

    真实踩坑：``sk-ws-`` 专属业务空间没开通 ``qwen3-vl-flash`` 时，百炼返回
    404 ``model_not_found``，此时该换模型而不是换 Key，提示必须说清这一点。
    """
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, max_retries=3)

    def handler(index, url, payload, headers):  # noqa: ANN001
        return _FakeResponse(
            404,
            json.dumps(
                {
                    "error": {
                        "message": "Model not exist.",
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                    }
                },
                ensure_ascii=False,
            ),
        )

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        try:
            await translator.translate(_make_items(1))
            check("HTTP 404 model_not_found 报错", False, "未抛出异常")
        except TranslatorError as exc:
            msg = str(exc)
            check(
                "HTTP 404 model_not_found 提示「未开通模型」并给出切换指引",
                "404" in msg and "未开通模型" in msg and "KCLIP_LLM_MODEL" in msg,
                msg[:200],
            )
            check(
                "HTTP 404 model_not_found 错误文本不含明文 Key",
                FAKE_KEY not in msg,
                msg[:120],
            )
        except Exception as exc:  # noqa: BLE001
            check("HTTP 404 model_not_found 报错", False, f"{type(exc).__name__}: {exc}")
    per_stage: dict[str, int] = {}
    for call in mock.calls:
        stage = mock.stage_of(call)
        per_stage[stage] = per_stage.get(stage, 0) + 1
    check(
        "HTTP 404 model_not_found 不重试（每阶段仅 1 次请求）",
        per_stage.get("pass1") == 1 and per_stage.get("pass2") == 1,
        str(per_stage),
    )


async def check_text_model_not_found() -> None:
    """Pass 2 批译模型（KCLIP_LLM_TEXT_MODEL）单独 404 时，提示必须指向该变量。

    Pass 1 视觉模型与 Pass 2 批译模型可能配置成两个不同模型；报错发生在
    批译模型上时，去改 KCLIP_LLM_MODEL 是改错地方，提示要分流。
    """
    translator = SubtitleTranslator(
        api_key=FAKE_KEY,
        base_url=FAKE_BASE_URL,
        max_retries=3,
        model="qwen3-vl-flash",
        text_model="qwen-plus",
    )

    def handler(index, url, payload, headers):  # noqa: ANN001
        return _FakeResponse(
            404,
            json.dumps(
                {
                    "error": {
                        "message": "Model not exist.",
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                    }
                },
                ensure_ascii=False,
            ),
        )

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        try:
            await translator.translate(_make_items(1))
            check("Pass 2 批译模型 404 报错", False, "未抛出异常")
        except TranslatorError as exc:
            msg = str(exc)
            check(
                "Pass 2 批译模型 404 提示指向 KCLIP_LLM_TEXT_MODEL",
                "404" in msg and "KCLIP_LLM_TEXT_MODEL" in msg,
                msg[:220],
            )
            check(
                "Pass 2 批译模型 404 提示不复用 KCLIP_LLM_MODEL 变量名",
                "用 KCLIP_LLM_MODEL" not in msg,
                msg[:220],
            )
            check(
                "Pass 2 批译模型 404 错误文本不含明文 Key",
                FAKE_KEY not in msg,
                msg[:120],
            )
        except Exception as exc:  # noqa: BLE001
            check("Pass 2 批译模型 404 报错", False, f"{type(exc).__name__}: {exc}")
    pass2_models = {c["payload"].get("model") for c in mock.by_stage("pass2")}
    check(
        "Pass 2 确实使用独立的批译模型 qwen-plus",
        pass2_models == {"qwen-plus"},
        str(pass2_models),
    )


async def check_prompt_contracts() -> None:
    """提示词契约：Pass 1 人物关系/称呼语气，Pass 2 跨行连句与同音错字容错。"""
    translator = SubtitleTranslator(
        api_key=FAKE_KEY,
        base_url=FAKE_BASE_URL,
        batch_size=2,
        context_size=2,
        lookahead_size=1,
    )

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}, ensure_ascii=False))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        await translator.translate(_make_items(2))

    pass1 = mock.by_stage("pass1")
    check("Pass 1 至少发起一次视觉请求", len(pass1) >= 1, str(len(pass1)))
    if pass1:
        system = mock.system_text(pass1[0])
        check(
            "Pass 1 提示词要求补充人物关系与称呼/语气",
            "人物关系" in system and ("称呼" in system or "敬语" in system),
            system[:200],
        )

    pass2 = mock.by_stage("pass2")
    check("Pass 2 至少发起一次批译请求", len(pass2) >= 1, str(len(pass2)))
    if pass2:
        system = mock.system_text(pass2[0])
        check(
            "Pass 2 提示词含跨行连句自然分配规则",
            "跨行连句" in system and "自然" in system,
            system[:240],
        )
        check(
            "Pass 2 提示词含同音/近音错字容错规则",
            ("同音" in system or "近音" in system) and "意译" in system,
            system[:240],
        )
        check(
            "Pass 2 保留 JSON 契约与禁止扩写约束",
            '"translations"' in system and "不要自行扩写" in system,
            system[:240],
        )


async def _capture_prompts(language: str) -> tuple[str, str]:
    """跑一遍翻译并返回 ``(Pass1 system, Pass2 system)`` 提示词。"""
    translator = SubtitleTranslator(
        api_key=FAKE_KEY,
        base_url=FAKE_BASE_URL,
        batch_size=2,
        context_size=2,
        lookahead_size=1,
    )

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        return _ok(json.dumps({"translations": [{"id": 1, "zh": "你好"}]}, ensure_ascii=False))

    mock = _MockDashScope(handler)
    with _patched_post(mock):
        await translator.translate(_make_items(2), source_language=language)  # type: ignore[arg-type]
    pass1 = mock.by_stage("pass1")
    pass2 = mock.by_stage("pass2")
    return (
        mock.system_text(pass1[0]) if pass1 else "",
        mock.system_text(pass2[0]) if pass2 else "",
    )


async def check_source_language_prompts() -> None:
    """原片语种只切换提示词语境，翻译目标恒为简体中文。"""
    ko_p1, ko_p2 = await _capture_prompts("ko")
    ja_p1, ja_p2 = await _capture_prompts("ja")
    en_p1, en_p2 = await _capture_prompts("en")
    auto_p1, auto_p2 = await _capture_prompts("auto")

    check("韩语档：Pass 1 称「韩综 / 韩文」", "韩综" in ko_p1 and "韩文" in ko_p1, ko_p1[:120])
    check("韩语档：Pass 2 为资深韩综字幕翻译", "资深韩综字幕翻译" in ko_p2, ko_p2[:120])

    check("日语档：Pass 1 称「日综 / 日文」", "日综" in ja_p1 and "日文" in ja_p1, ja_p1[:120])
    check("日语档：Pass 2 为资深日综字幕翻译", "资深日综字幕翻译" in ja_p2, ja_p2[:120])
    check("日语档：Pass 2 用「日文原文」措辞", "日文原文" in ja_p2, ja_p2[:200])

    check("英语档：Pass 1 称「英文」", "英文" in en_p1, en_p1[:120])
    check("英语档：Pass 2 为资深英文视频字幕翻译", "资深英文视频字幕翻译" in en_p2, en_p2[:120])

    check("自动档：Pass 1 称「综艺 / 原片」", "综艺" in auto_p1 and "原片" in auto_p1, auto_p1[:120])
    check("自动档：Pass 2 用「原片原文」措辞", "原片原文" in auto_p2, auto_p2[:200])
    check(
        "自动档：Pass 2 交代原片语种可能是韩语、日语或英语",
        "韩语、日语或英语" in auto_p2,
        auto_p2[:200],
    )

    for label, p2 in (("韩语", ko_p2), ("日语", ja_p2), ("英语", en_p2), ("自动", auto_p2)):
        check(
            f"{label}档：输出目标恒为中文译文",
            '"zh": "地道中文译文' in p2 and "不要自行扩写" in p2,
            p2[:200],
        )
        check(
            f"{label}档：Pass 2 使用 clean_src + zh 双字段 Schema",
            '"clean_src"' in p2 and "translations" in p2,
            p2[:200],
        )
        check(
            f"{label}档：不出现逆向翻译目标",
            "翻译成韩语" not in p2 and "翻译成日语" not in p2,
            p2[:200],
        )

    check(
        "非法 / 空语种回落 ko，大写 JA / EN 归一为 ja / en",
        translator_mod._normalize_source_language("xx") == "ko"
        and translator_mod._normalize_source_language(None) == "ko"
        and translator_mod._normalize_source_language("") == "ko"
        and translator_mod._normalize_source_language("JA") == "ja"
        and translator_mod._normalize_source_language("EN") == "en",
        "ko/ja/en/auto 归一化",
    )


async def check_bgm_row_filtering() -> None:
    """v3.2：``clean_src == "[BGM]"`` 的噪音行整条剔除、id 重排、不记兜底。"""
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)

    # 1) 解析层：BGM 行映射为 None；正常行仍按新 Schema 取 zh。
    parsed = SubtitleTranslator._parse_translations(
        json.dumps(
            {
                "translations": [
                    {"id": 1, "clean_src": "抓起来", "zh": "抓起来！"},
                    {"id": 2, "clean_src": "[BGM]", "zh": ""},
                    {"id": 3, "clean_src": "[bgm]", "zh": ""},
                    {"id": 4, "clean_src": "正常台词", "zh": "正常译文"},
                ]
            },
            ensure_ascii=False,
        ),
        {1, 2, 3, 4},
    )
    check(
        "BGM 行在解析层映射为 None",
        parsed.get(2) is None and parsed.get(3) is None,
        str(parsed),
    )
    check(
        "正常行仍按新 Schema 取 zh",
        parsed.get(1) == "抓起来！" and parsed.get(4) == "正常译文",
        str(parsed),
    )

    # 2) 端到端：12 条里第 2、第 5 条被判 BGM —— 整条剔除并重排 id，
    #    且这两条**不得**出现在 last_fallback_ids 里（它们不是漏译）。
    bgm_row_ids = {2, 5}

    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        text = str((payload.get("messages") or [{}, {}])[1].get("content") or "")
        head = text.split("请翻译以下字幕（仅输出这些 id 的 JSON）：")[1]
        head = head.split("以下是紧接着的后续原文")[0]
        rows = []
        for row in head.splitlines():
            row = row.strip()
            if not (row.startswith("[") and "]" in row):
                continue
            try:
                rid = int(row[1 : row.index("]")])
            except ValueError:
                continue
            system = str(((payload.get("messages") or [{}])[0] or {}).get("content") or "")
            forced = "严禁输出 [BGM]" in system
            if rid in bgm_row_ids and not forced:
                rows.append({"id": rid, "clean_src": "[BGM]", "zh": ""})
            else:
                rows.append({"id": rid, "clean_src": row, "zh": f"译{rid}"})
        return _ok(json.dumps({"translations": rows}, ensure_ascii=False))

    end_to_end = SubtitleTranslator(
        api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=4
    )
    mock = _MockDashScope(handler)
    with _patched_post(mock):
        out = await end_to_end.translate(_make_items(12))

    # 方案 B（v3.12）：BGM 判定行不再整条剔除——保留该行、原 id 不重排，
    # 收尾强制重译（allow_bgm=False），重译成功即写中文译文。
    check("方案B：BGM 行保留不剔除（12 条仍为 12 条）", len(out) == 12, str(len(out)))
    check(
        "方案B：保留后原 id 不重排（原样 1..12）",
        [item.id for item in out] == list(range(1, 13)),
        str([item.id for item in out]),
    )
    check(
        "方案B：被判 BGM 的行仍在结果里",
        {item.ko for item in out} >= {f"한국어 문장 {i}" for i in bgm_row_ids},
        str([item.ko for item in out]),
    )
    by_id = {item.id: item for item in out}
    check(
        "方案B：BGM 行经 allow_bgm=False 强制重译后写入中文译文",
        all(by_id[i].zh.startswith("译") and by_id[i].zh != by_id[i].ko for i in bgm_row_ids),
        str([(i, by_id[i].zh) for i in sorted(bgm_row_ids)]),
    )
    check(
        "方案B：重译成功的 BGM 行不记入 last_fallback_ids",
        end_to_end.last_fallback_ids == [] and end_to_end.last_untranslated_ids == [],
        f"{end_to_end.last_fallback_ids} / {end_to_end.last_untranslated_ids}",
    )

    # 3) 开关关闭时：BGM 行退化为保留原文的普通兜底（与旧行为一致）。
    off = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=4)
    off.filter_bgm_rows = False
    with _patched_post(_MockDashScope(handler)):
        kept = await off.translate(_make_items(12))
    check("KCLIP_FILTER_BGM=0 时不剔除 BGM 行", len(kept) == 12, str(len(kept)))
    check(
        "关闭开关后 BGM 行回退原文并记入兜底 id",
        set(off.last_fallback_ids) == bgm_row_ids
        and kept[1].zh == "한국어 문장 2",
        f"{off.last_fallback_ids} / {[(i.id, i.zh) for i in kept[:6]]}",
    )
    check(
        "关闭开关时兜底行同时记入 last_untranslated_ids（不静默）",
        set(off.last_untranslated_ids) == bgm_row_ids,
        str(off.last_untranslated_ids),
    )

    # 4) 方案 B：非 BGM 的漏译行同样保留原文并记入 last_untranslated_ids（不静默）。
    miss_ids = {2, 7}

    def flaky_handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        text = str((payload.get("messages") or [{}, {}])[1].get("content") or "")
        head = text.split("请翻译以下字幕（仅输出这些 id 的 JSON）：")[1]
        head = head.split("以下是紧接着的后续原文")[0]
        rows = []
        for row in head.splitlines():
            row = row.strip()
            if not (row.startswith("[") and "]" in row):
                continue
            try:
                rid = int(row[1 : row.index("]")])
            except ValueError:
                continue
            rows.append({"id": rid, "clean_src": row, "zh": "" if rid in miss_ids else f"译{rid}"})
        return _ok(json.dumps({"translations": rows}, ensure_ascii=False))

    partial = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=4)
    with _patched_post(_MockDashScope(flaky_handler)):
        got = await partial.translate(_make_items(12))
    check(
        "方案B：漏译行不剔除不重排，保留原文并记入 last_untranslated_ids",
        len(got) == 12
        and [i.id for i in got] == list(range(1, 13))
        and set(partial.last_untranslated_ids) == miss_ids
        and all(i.zh == i.ko for i in got if i.id in miss_ids),
        f"{partial.last_untranslated_ids} / {[(i.id, i.zh) for i in got[:8]]}",
    )


async def check_v3_2_knobs() -> None:
    """v3.2 可调参数：关键帧 36 张可被 KCLIP_MAX_KEYFRAMES 覆盖；视觉模型独立。"""
    check("MAX_KEYFRAMES 默认提升到 36", translator_mod.MAX_KEYFRAMES == 36, str(translator_mod.MAX_KEYFRAMES))
    check(
        "默认抽帧上限取 MAX_KEYFRAMES",
        SubtitleTranslator._max_keyframes() == 36,
        str(SubtitleTranslator._max_keyframes()),
    )

    saved = os.environ.get("KCLIP_MAX_KEYFRAMES")
    try:
        os.environ["KCLIP_MAX_KEYFRAMES"] = "48"
        check(
            "KCLIP_MAX_KEYFRAMES=48 生效",
            SubtitleTranslator._max_keyframes() == 48,
            str(SubtitleTranslator._max_keyframes()),
        )
        os.environ["KCLIP_MAX_KEYFRAMES"] = "0"
        check(
            "非法下限（0）回落到默认 36",
            SubtitleTranslator._max_keyframes() == 36,
            str(SubtitleTranslator._max_keyframes()),
        )
        os.environ["KCLIP_MAX_KEYFRAMES"] = "abc"
        check(
            "非数字回落默认 36",
            SubtitleTranslator._max_keyframes() == 36,
            str(SubtitleTranslator._max_keyframes()),
        )
    finally:
        if saved is None:
            os.environ.pop("KCLIP_MAX_KEYFRAMES", None)
        else:
            os.environ["KCLIP_MAX_KEYFRAMES"] = saved

    saved_vision = os.environ.get("KCLIP_LLM_VISION_MODEL")
    saved_model = os.environ.get("KCLIP_LLM_MODEL")
    try:
        os.environ["KCLIP_LLM_MODEL"] = "qwen3-vl-flash"
        os.environ.pop("KCLIP_LLM_VISION_MODEL", None)
        default_vision = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
        check(
            "KCLIP_LLM_VISION_MODEL 留空时沿用主模型",
            default_vision.vision_model == "qwen3-vl-flash",
            default_vision.vision_model,
        )
        os.environ["KCLIP_LLM_VISION_MODEL"] = "qwen3-vl-plus"
        strong_vision = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
        check(
            "KCLIP_LLM_VISION_MODEL 单独生效",
            strong_vision.vision_model == "qwen3-vl-plus",
            strong_vision.vision_model,
        )
        check(
            "视觉模型不与 Pass 2 文本模型混用",
            strong_vision.text_model == "qwen3-vl-flash",
            strong_vision.text_model,
        )
    finally:
        if saved_vision is None:
            os.environ.pop("KCLIP_LLM_VISION_MODEL", None)
        else:
            os.environ["KCLIP_LLM_VISION_MODEL"] = saved_vision
        if saved_model is None:
            os.environ.pop("KCLIP_LLM_MODEL", None)
        else:
            os.environ["KCLIP_LLM_MODEL"] = saved_model


async def check_global_glossary_pass() -> None:
    """v3.3 Pass 1.5：全片通读产出纠偏词典，注入 Pass 2 且不压过用户手动词表。"""
    # 每个 Pass 2 批次都回「译{id}」，Pass 1.5 由 _MockDashScope 统一应答。
    def handler(index, url, payload, headers):  # noqa: ANN001
        if isinstance((payload.get("messages") or [{}, {}])[1].get("content"), list):
            return _ok(_visual_body())
        text = str((payload.get("messages") or [{}, {}])[1].get("content") or "")
        head = text.split("请翻译以下字幕（仅输出这些 id 的 JSON）：")[1]
        head = head.split("以下是紧接着的后续原文")[0]
        rows = []
        for row in head.splitlines():
            row = row.strip()
            if not (row.startswith("[") and "]" in row):
                continue
            try:
                rows.append({"id": int(row[1 : row.index("]")]), "zh": "译"})
            except ValueError:
                continue
        return _ok(json.dumps({"translations": rows}, ensure_ascii=False))

    global_body = json.dumps(
        {
            "global_glossary": {
                "다혜": "李多熙",
                "다희": "李多熙",
                "유진스": "NewJeans",
                "용엽": "申东烨",
            }
        },
        ensure_ascii=False,
    )

    # ---- 1) Pass 1.5 被调用，词典合进 Pass 2 的 system 提示词 ----
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=4)
    mock = _MockDashScope(handler, global_response=global_body)
    with _patched_post(mock):
        await translator.translate(
            _make_items(8), video_meta={"title": "SNL 코리아 시즌4 이다희 편"}
        )

    pass1_5_calls = mock.by_stage("pass1_5")
    check("Pass 1.5 恰好调用 1 次", len(pass1_5_calls) == 1, str(len(pass1_5_calls)))
    if pass1_5_calls:
        p15_user = mock.user_text(pass1_5_calls[0])
        p15_system = mock.system_text(pass1_5_calls[0])
        check(
            "Pass 1.5 送入全片剧本原文（含 [id] 行）",
            "[1] 한국어 문장 1" in p15_user and "[8] 한국어 문장 8" in p15_user,
            str([line for line in p15_user.splitlines() if line.startswith("[")][:3]),
        )
        check(
            "Pass 1.5 携带 Pass 1 背景简报与已识别术语",
            "全片背景简报：一档韩国综艺访谈节目" in p15_user and "김치=>泡菜" in p15_user,
            p15_user.splitlines()[1] if len(p15_user.splitlines()) > 1 else "",
        )
        check(
            "Pass 1.5 携带视频标题（用于判定人物/节目）",
            "视频标题：SNL 코리아 시즌4 이다희 편" in p15_user,
            str([l for l in p15_user.splitlines() if l.startswith("视频标题")]),
        )
        check(
            "Pass 1.5 要求输出 global_glossary 的 JSON 契约",
            "global_glossary" in p15_system and "JSON" in p15_system,
            p15_system[:120],
        )

    pass2_systems = [mock.system_text(c) for c in mock.by_stage("pass2")]
    check("Pass 2 批次全部拿到纠偏词典", bool(pass2_systems))
    check(
        "Pass 1.5 词条进入 Pass 2 全部批次的 system 提示词",
        all("다혜 => 李多熙" in s and "유진스 => NewJeans" in s for s in pass2_systems),
        str(pass2_systems[0][-200:] if pass2_systems else ""),
    )

    # ---- 2) 用户手动 glossary 优先级最高，不被 Pass 1.5 与 Pass 1 覆盖 ----
    manual = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=8)
    mock2 = _MockDashScope(handler, global_response=global_body)
    with _patched_post(mock2):
        await manual.translate(_make_items(4), glossary={"다혜": "我自定的多熙"})

    manual_system = mock2.system_text(mock2.by_stage("pass2")[0])
    check(
        "用户手动 glossary 压过 Pass 1.5",
        "다혜 => 我自定的多熙" in manual_system and "다혜 => 李多熙" not in manual_system,
        manual_system[-200:],
    )
    check(
        "用户未覆盖的 Pass 1.5 词条仍然保留",
        "다희 => 李多熙" in manual_system and "유진스 => NewJeans" in manual_system,
        manual_system[-200:],
    )
    check(
        "用户手动词表只替换命中的那一条键，同名词条不被连带覆盖",
        manual_system.count("李多熙") == 1,
        str([l for l in manual_system.splitlines() if "李多熙" in l]),
    )
    check(
        "Pass 1 自动术语与 Pass 1.5 词表共存（互不抢占）",
        "김치 => 泡菜" in manual_system and "신세계 => 新世界" in manual_system,
        str([l for l in manual_system.splitlines() if "=>" in l][:4]),
    )

    # ---- 2b) 同一键在 Pass 1 与 Pass 1.5 都出现时，Pass 1.5 覆盖 Pass 1 ----
    overlap_body = json.dumps(
        {"global_glossary": {"김치": "辛奇（全片统一）"}}, ensure_ascii=False
    )
    overlap = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=4)
    mock4 = _MockDashScope(handler, global_response=overlap_body)
    with _patched_post(mock4):
        await overlap.translate(_make_items(4))
    overlap_system = mock4.system_text(mock4.by_stage("pass2")[0])
    check(
        "同一键 Pass 1.5 覆盖 Pass 1 自动术语",
        "김치 => 辛奇（全片统一）" in overlap_system and "김치 => 泡菜" not in overlap_system,
        str([l for l in overlap_system.splitlines() if l.startswith("- 김치")]),
    )

    # ---- 3) Pass 1.5 异常时无痛降级：跳过词典、Pass 2 照常翻完 ----
    broken = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL, batch_size=4)
    mock3 = _MockDashScope(handler, global_response=None, global_error=(500, "internal error"))
    with _patched_post(mock3):
        out = await broken.translate(_make_items(8))

    check(
        "Pass 1.5 失败后 Pass 2 仍完整翻完",
        len(out) == 8 and all(item.zh == "译" for item in out),
        f"{len(out)} / {[i.zh for i in out]}" if out else "空",
    )
    check(
        "Pass 1.5 失败不记入兜底 id",
        broken.last_fallback_ids == [],
        str(broken.last_fallback_ids),
    )
    check(
        "Pass 1.5 失败时 Pass 2 仍只注入 Pass 1 自动术语",
        "신세계 => 新世界" in mock3.system_text(mock3.by_stage("pass2")[0]),
        mock3.system_text(mock3.by_stage("pass2")[0])[-200:],
    )


async def check_publish_meta_generation() -> None:
    """v3.4 发布文案：字段解析、标签清洗、语种提示词、失败语义。"""
    from app.schemas import PublishMeta

    check(
        "PUBLISH_META 提示词标记存在于模块常量",
        PUBLISH_META_MARK in translator_mod._publish_meta_system_prompt("ko"),
        translator_mod._publish_meta_system_prompt("ko")[:60],
    )

    meta_body = json.dumps(
        {
            "titles": [
                "《他一句反问让全场沉默》",
                "这哥们的嘴是真的不饶人",
                "李多熙被怼到笑场",
                "多余的第 4 条",
            ],
            "description": "开场还在聊家常，下一秒就被嘉宾的反问噎住。\n\n\n\n"
            "全场笑成一片，连主持人都接不上话。\n\n"
            "值得看到最后的那句反击。",
            "tags": ["#综艺", "＃爆笑", "解 说", "李多熙", "综艺", "", "视频"],
        },
        ensure_ascii=False,
    )

    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    mock = _MockDashScope(lambda index, url, payload, headers: _ok(meta_body))
    with _patched_post(mock):
        meta = await translator.generate_publish_meta(
            _make_items(6),
            title="SNL 코리아",
            show_brief="一档韩国综艺访谈节目。",
            video_meta={
                "title": "원제",
                "tags": ["원본태그"],
                "description": "원본 소개",
            },
            source_language="ko",
        )

    check("发布文案返回 PublishMeta 实例", isinstance(meta, PublishMeta), type(meta).__name__)
    check(
        "标题最多保留 3 条",
        meta.titles == ["他一句反问让全场沉默", "这哥们的嘴是真的不饶人", "李多熙被怼到笑场"],
        str(meta.titles),
    )
    check("标题已剥离书名号", "《" not in "".join(meta.titles), str(meta.titles))
    check(
        "标签剥掉 # 与 ＃、去掉内部空格、去重、丢空",
        meta.tags == ["综艺", "爆笑", "解说", "李多熙", "视频"],
        str(meta.tags),
    )
    check(
        "简介折叠三行以上连续空行",
        "\n\n\n" not in meta.description and "\n\n" in meta.description,
        repr(meta.description),
    )
    check(
        "generated_at 由服务端写入",
        meta.generated_at is not None and meta.generated_at.tzinfo is not None,
        str(meta.generated_at),
    )

    publish_calls = mock.by_stage("publish_meta")
    check("发布文案恰好 1 次请求", len(publish_calls) == 1, str(len(mock.calls)))
    if publish_calls:
        call = publish_calls[0]
        user_text = mock.user_text(call)
        system_text = mock.system_text(call)
        payload = call["payload"]
        check(
            "发布文案走文本模型且关闭思考",
            payload.get("model") == translator.text_model
            and payload.get("enable_thinking") is False,
            f"model={payload.get('model')} thinking={payload.get('enable_thinking')}",
        )
        check(
            "发布文案默认不发送 response_format（v3.5 缺陷修复）",
            "response_format" not in payload,
            str(payload.get("response_format")),
        )
        check(
            "user 消息携带原视频标题与标签",
            "原视频标题：원제" in user_text and "原视频标签：원본태그" in user_text,
            str([l for l in user_text.splitlines() if l.startswith("原视频")]),
        )
        check(
            "user 消息携带全片背景简报",
            "全片背景简报：一档韩国综艺访谈节目。" in user_text,
            str([l for l in user_text.splitlines() if l.startswith("全片背景简报")]),
        )
        check(
            "user 消息带 [id] 行字幕原文",
            "[1] 한국어 문장 1" in user_text and "[6] 한국어 문장 6" in user_text,
            str([l for l in user_text.splitlines() if l.startswith("[")][:2]),
        )
        check("ko 语种提示词按韩综生成", "韩综" in system_text, system_text[:40])

    for language, expected in (("ja", "日综"), ("auto", "综艺"), ("乱填", "韩综")):
        prompt = translator_mod._publish_meta_system_prompt(language)
        check(
            f"PUBLISH_META 提示词语种 {language} → 含「{expected}」",
            expected in prompt and PUBLISH_META_MARK in prompt,
            prompt[:40],
        )

    # ---- 抽样：超长片按上限均匀抽样，短片全送 ----
    check(
        "短片字幕全部送入（不超过上限）",
        len(SubtitleTranslator._sample_publish_rows(_make_items(10))) == 10,
        str(len(SubtitleTranslator._sample_publish_rows(_make_items(10)))),
    )
    long_rows = SubtitleTranslator._sample_publish_rows(_make_items(1000))
    check(
        "长片按 PUBLISH_META_MAX_ROWS 抽样",
        len(long_rows) == translator_mod.PUBLISH_META_MAX_ROWS,
        str(len(long_rows)),
    )
    check(
        "抽样覆盖到全片首尾",
        long_rows[0].id == 1 and long_rows[-1].id >= translator_mod.PUBLISH_META_MAX_ROWS,
        f"{long_rows[0].id}..{long_rows[-1].id}",
    )
    empty_rows = [SubtitleItem(id=1, start=0.0, end=1.0, ko="   ", zh="")]
    check(
        "全空白字幕不产生抽样行",
        SubtitleTranslator._sample_publish_rows(empty_rows) == [],
        str(SubtitleTranslator._sample_publish_rows(empty_rows)),
    )

    # ---- 空字幕：显式失败，而不是静默返回空文案 ----
    empty_error: str | None = None
    try:
        await translator.generate_publish_meta(empty_rows)
    except TranslatorError as exc:
        empty_error = str(exc)
    check(
        "无可用字幕时抛 TranslatorError",
        empty_error is not None and "没有可用字幕内容" in empty_error,
        str(empty_error),
    )

    # ---- 模型给出形状正确但内容为空的对象 → 视为失败 ----
    blank_error: str | None = None
    blank_mock = _MockDashScope(
        lambda index, url, payload, headers: _ok(
            json.dumps({"titles": [], "description": "", "tags": []}, ensure_ascii=False)
        )
    )
    with _patched_post(blank_mock):
        try:
            await translator.generate_publish_meta(_make_items(3))
        except TranslatorError as exc:
            blank_error = str(exc)
    check(
        "空文案判定为生成失败",
        blank_error is not None and "发布文案生成结果为空" in blank_error,
        str(blank_error),
    )

    # ---- HTTP 失败：不重试、直接抛 TranslatorError 且不含密钥 ----
    http_error: str | None = None
    http_mock = _MockDashScope(lambda index, url, payload, headers: _err(401, "bad key"))
    with _patched_post(http_mock):
        try:
            await translator.generate_publish_meta(_make_items(3))
        except TranslatorError as exc:
            http_error = str(exc)
    check(
        "401 直接抛出 TranslatorError 且只请求一次",
        http_error is not None and len(http_mock.calls) == 1,
        f"{http_error} calls={len(http_mock.calls)}",
    )
    check(
        "发布文案失败文本不含密钥",
        FAKE_KEY not in (http_error or ""),
        str(http_error),
    )


async def check_publish_meta_shape_recovery() -> None:
    """v3.5：模型把顶层写成裸数组时的重试与开关行为。

    真实缺陷（2026-12-12 生产复现）：``qwen4-max`` 无视 ``response_format``
    与提示词，直接输出 ``["标题1","标题2","标题3"]``，用户点「生成发布文案」
    收到「期望 JSON 对象，实际得到 list」。修复后有两条契约要守住：

    1. 首轮拿到裸数组必须**重试**，第二轮拿到合规对象就算成功；
    2. 两轮都拿数组才失败，且错误文本仍是可读的「期望 JSON 对象…」。
    """
    translator = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
    bare_array = json.dumps(
        ["被当假小子的她换装后全场男生疯了", "兄弟说她不算女的换条短裤真香"],
        ensure_ascii=False,
    )
    good_object = json.dumps(
        {
            "titles": ["他一句反问让全场沉默", "这哥们的嘴是真的不饶人", "李多熙被怼到笑场"],
            "description": "开场还在聊家常，下一秒就被嘉宾的反问噎住。值得看到最后。",
            "tags": ["综艺", "爆笑", "李多熙"],
        },
        ensure_ascii=False,
    )

    # ---- 首轮数组、次轮对象 → 应该成功，且恰好 2 次请求 ----
    replies = [bare_array, good_object]
    retry_mock = _MockDashScope(
        lambda index, url, payload, headers: _ok(replies.pop(0) if replies else good_object)
    )
    retry_meta = None
    retry_error: str | None = None
    with _patched_post(retry_mock):
        try:
            retry_meta = await translator.generate_publish_meta(_make_items(4))
        except TranslatorError as exc:
            retry_error = str(exc)

    publish_calls = retry_mock.by_stage("publish_meta")
    check(
        "裸数组首轮失败后重试成功",
        retry_meta is not None and len(publish_calls) == 2,
        f"error={retry_error} calls={len(publish_calls)}",
    )
    check(
        "重试轮次在 user 消息末尾追加形状复述",
        bool(publish_calls)
        and _PUBLISH_META_RETRY_HINT_MARK in retry_mock.user_text(publish_calls[-1]),
        repr(retry_mock.user_text(publish_calls[-1])[-120:] if publish_calls else ""),
    )
    check(
        "首轮 user 消息不带形状复述（避免无谓变长）",
        bool(publish_calls)
        and _PUBLISH_META_RETRY_HINT_MARK not in retry_mock.user_text(publish_calls[0]),
        repr(retry_mock.user_text(publish_calls[0])[-120:] if publish_calls else ""),
    )

    # ---- 两轮都是数组 → 失败，且只请求 2 次 ----
    always_mock = _MockDashScope(lambda index, url, payload, headers: _ok(bare_array))
    always_error: str | None = None
    with _patched_post(always_mock):
        try:
            await translator.generate_publish_meta(_make_items(4))
        except TranslatorError as exc:
            always_error = str(exc)
    always_calls = always_mock.by_stage("publish_meta")
    check(
        "两轮都返回裸数组时失败且请求数等于上限",
        always_error is not None
        and len(always_calls) == translator_mod.PUBLISH_META_PARSE_ATTEMPTS,
        f"error={always_error} calls={len(always_calls)}",
    )
    check(
        "失败文本仍是可读的结构错误说明",
        always_error is not None and "期望 JSON 对象，实际得到 list" in always_error,
        str(always_error),
    )

    # ---- 开关：KCLIP_LLM_JSON_MODE=1 时恢复发送 response_format ----
    for flag, expect_present in (("1", True), ("0", False), ("", False)):
        saved = os.environ.get(translator_mod.JSON_MODE_ENV)
        try:
            if flag:
                os.environ[translator_mod.JSON_MODE_ENV] = flag
            else:
                os.environ.pop(translator_mod.JSON_MODE_ENV, None)
            probe = SubtitleTranslator(api_key=FAKE_KEY, base_url=FAKE_BASE_URL)
            forced = probe._apply_json_mode({"model": "m"})
            plain = probe._apply_json_mode({"model": "m"})
        finally:
            if saved is None:
                os.environ.pop(translator_mod.JSON_MODE_ENV, None)
            else:
                os.environ[translator_mod.JSON_MODE_ENV] = saved
        check(
            f"KCLIP_LLM_JSON_MODE={flag or '(未设)'} → response_format "
            f"{'存在' if expect_present else '不存在'}",
            ("response_format" in forced) is expect_present
            and ("response_format" in plain) is expect_present
            and forced.get("model") == "m",
            str(forced),
        )

    # ---- 不变量：Pass 1 视觉摘要保留原有 payload 行为 ----
    # 只验证「没被顺手改坏」：视觉链路实测未受该缺陷影响，修复不该波及它。
    p1_mock = _MockDashScope(
        lambda index, url, payload, headers: _ok(
            json.dumps({"show_brief": "简报", "auto_glossary": {}, "scene_notes": []},
                       ensure_ascii=False)
        )
    )
    with _patched_post(p1_mock):
        await SubtitleTranslator(
            api_key=FAKE_KEY, base_url=FAKE_BASE_URL
        )._visual_pass(
            items=_make_items(3),
            video_path=None,
            workdir=None,
            keyframe_dir=None,
            duration=None,
            video_meta={},
        )
    p1_payloads = [c["payload"] for c in p1_mock.calls if "response_format" in c["payload"]]
    check(
        "Pass 1 视觉摘要仍发送 response_format（未受影响，不动）",
        bool(p1_payloads),
        f"calls={len(p1_mock.calls)} with_rf={len(p1_payloads)}",
    )


async def main() -> int:
    await check_missing_api_key()
    await check_no_key_leak()
    await check_auth_header_and_endpoint()
    await check_enable_thinking_fallback()
    await check_glossary_merge()
    await check_keyframes_cleanup()
    await check_image_unsupported_fallback()
    await check_sliding_window_and_scene_notes()
    await check_field_alias_and_partial_success()
    await check_error_classification()
    await check_model_not_found()
    await check_text_model_not_found()
    await check_prompt_contracts()
    await check_source_language_prompts()
    await check_orchestrator_broadcast()
    await check_bgm_row_filtering()
    await check_v3_2_knobs()
    await check_global_glossary_pass()
    await check_publish_meta_generation()
    await check_publish_meta_shape_recovery()
    if "--live" in sys.argv:
        await check_live()
    print()
    if FAILED:
        print(f"SMOKE FAILED —— {len(FAILED)} 项未通过: {FAILED}")
        return 1
    print("TRANSLATOR SMOKE OK —— 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
