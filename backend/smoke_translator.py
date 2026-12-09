"""翻译环节防回归自检（配合 ``smoke_m5.py`` / ``smoke_pipeline.py``）。

背景：2026-12-09 实机联调发现两个真实缺陷，二者都表现为"翻译完成但字幕仍是韩语"
的静默失败，本脚本把对应断言固化下来，防止回归：

1. **输出形状**：Ollama 的 ``format="json"`` 只保证"是合法 JSON"，不保证"是数组"。
   实测 qwen2.5:7b 会把整批压成单对象 ``{"id": 1, "zh": "..."}``，导致整批解析
   失败、重试耗尽后逐条回退韩文原文。修法是用 JSON schema 硬约束输出形状
   （``_TRANSLATION_SCHEMA``），并在解析侧兜住单对象。
2. **重复熔断**：Ollama 的 ``500 {"error":"prediction aborted, token repeat limit
   reached"}`` 是采样陷入重复循环触发的熔断（韩综字幕里的重复幻觉最容易触发）。
   它属于**内容级可重试偏差**，不能当服务级故障让整条流水线 FAILED。

3. **静默兜底**：模型漏译的条目会回退韩文原文。若不显式广播，前端日志会显示
   「翻译完成」而字幕仍是韩语——这是本项目最忌讳的失败形态。本脚本同时校验
   编排层的三种广播口径：真兜底告警 / 译文同形仅提示 / 正常时静默。

用法::

    cd backend && .venv/bin/python smoke_translator.py          # 纯离线自检
    cd backend && .venv/bin/python smoke_translator.py --live   # 附带真实模型验证

离线自检不发任何网络请求；``--live`` 需要本机 Ollama 已拉取 qwen2.5:7b。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from app.schemas import SubtitleItem  # noqa: E402
from app.workers.translator import (  # noqa: E402
    _TRANSLATION_SCHEMA,
    SubtitleTranslator,
)

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}")
    if not ok:
        FAILED.append(name)


class _FakeResp:
    """最小 httpx.Response 替身：只实现本模块用到的接口。"""

    def __init__(self, status_code: int, text: str = "", body: dict | None = None) -> None:
        self.status_code = status_code
        self._text = text
        self._body = body or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://ollama.local/api/chat")
            response = httpx.Response(
                self.status_code, text=self._text, request=request
            )
            raise httpx.HTTPStatusError(
                f"http {self.status_code}", request=request, response=response
            )

    def json(self) -> dict:
        return self._body


class _FakeClient:
    """按序吐出预置响应的假 HTTP 客户端，并记录每次请求的 payload。"""

    def __init__(self, seq: list[_FakeResp]) -> None:
        self._seq = list(seq)
        self.calls: list[dict] = []

    async def post(self, url: str, json: dict | None = None, **kw) -> _FakeResp:
        self.calls.append(dict(json or {}))
        return self._seq.pop(0)


def _http_error(status: int, text: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://ollama.local/api/chat")
    response = httpx.Response(status, text=text, request=request)
    return httpx.HTTPStatusError(f"http {status}", request=request, response=response)


async def check_shape_guards() -> None:
    """形状约束：单对象容错 + schema 结构 + 降级路径。"""
    obj = {"id": 1, "zh": "你好"}
    check(
        "单对象被归一为单元素列表",
        SubtitleTranslator._coerce_json_array(obj) == [obj],
    )
    check(
        "裸单对象 JSON 文本可解析",
        SubtitleTranslator._parse_json_array('{"id": 1, "zh": "你好"}') == [obj],
    )
    schema = _TRANSLATION_SCHEMA
    items_schema = schema["properties"]["translations"]
    check(
        "schema 把输出钉成 translations 数组",
        schema["type"] == "object"
        and items_schema["type"] == "array"
        and schema["required"] == ["translations"],
    )
    check(
        "schema 数组元素强制 id + zh",
        set(items_schema["items"]["properties"]) == {"id", "zh"}
        and items_schema["items"]["required"] == ["id", "zh"],
    )

    translator = SubtitleTranslator(model="qwen2.5:7b")
    client = _FakeClient(
        [_FakeResp(200, body={"message": {"content": '{"translations":[]}'}})]
    )
    await translator._call_chat(client, [{"role": "user", "content": "x"}])
    check(
        "请求首选 JSON schema 约束",
        client.calls[0]["format"] is _TRANSLATION_SCHEMA,
    )

    client = _FakeClient(
        [
            _FakeResp(400, text='{"error":"invalid format"}'),
            _FakeResp(200, body={"message": {"content": '{"id":1,"zh":"你好"}'}}),
        ]
    )
    content = await translator._call_chat(client, [{"role": "user", "content": "x"}])
    check(
        "服务端 400 时降级为 format=json",
        client.calls[0]["format"] is _TRANSLATION_SCHEMA
        and client.calls[1]["format"] == "json",
    )
    check(
        "降级后单对象仍能解析（不整批丢弃）",
        SubtitleTranslator._parse_json_array(content) == [{"id": 1, "zh": "你好"}],
    )


def check_error_classification() -> None:
    """错误分类：熔断=内容级，模型缺失/连不上=服务级。"""
    repeat = _http_error(500, '{"error":"prediction aborted, token repeat limit reached"}')
    check(
        "重复熔断被识别",
        SubtitleTranslator._is_repeat_limit_error(repeat) is True,
    )
    check(
        "重复熔断判为内容级（可重试，不拖垮流水线）",
        SubtitleTranslator._is_service_error(repeat) is False,
    )
    missing = _http_error(404, '{"error":"model not found"}')
    check(
        "模型未拉取仍判为服务级（显式失败交回用户）",
        SubtitleTranslator._is_service_error(missing) is True,
    )
    check(
        "连接失败判为服务级",
        SubtitleTranslator._is_service_error(httpx.ConnectError("boom")) is True,
    )


async def check_retry_and_fallback() -> None:
    """重试与兜底：熔断后能带定向提示重试；真兜底被精确记录。"""
    translator = SubtitleTranslator(model="qwen2.5:7b")
    items = [SubtitleItem(id=1, start=0.0, end=1.0, ko="하하하하하", zh="")]

    client = _FakeClient(
        [
            _FakeResp(500, text='{"error":"prediction aborted, token repeat limit reached"}'),
            _FakeResp(200, body={"message": {"content": '{"translations":[{"id":1,"zh":"哈哈哈"}]}'}}),
            _FakeResp(200, body={"message": {"content": ""}}),  # 收尾 keep_alive=0
        ]
    )
    original_post = httpx.AsyncClient.post

    async def fake_post(self, url, json=None, **kw):  # noqa: ANN001
        return await client.post(url, json=json, **kw)

    httpx.AsyncClient.post = fake_post  # type: ignore[method-assign]
    try:
        out = await translator.translate(items)
    finally:
        httpx.AsyncClient.post = original_post  # type: ignore[method-assign]

    check("熔断后重试成功（未升级为流水线失败）", out[0].zh == "哈哈哈", out[0].zh)
    check("熔断重试不带兜底", translator.last_fallback_ids == [])
    retry_prompt = client.calls[1]["messages"][1]["content"]
    check(
        "重试提示带「不要原样复制」定向约束",
        "不要原样复制" in retry_prompt,
    )
    check(
        "repeat_penalty 已随请求下发",
        client.calls[0]["options"].get("repeat_penalty") == 1.15,
        str(client.calls[0]["options"]),
    )

    # 真兜底：模型只回一条，其余缺失 → 精确保留 id 并告警
    translator2 = SubtitleTranslator(model="qwen2.5:7b")
    items2 = [
        SubtitleItem(id=i, start=0.0, end=1.0, ko=f"한국어{i}", zh="")
        for i in (1, 2, 3)
    ]

    async def fake_batch(client, batch, context, glossary):  # noqa: ANN001
        return {1: "第一条"}

    translator2._translate_batch = fake_batch  # type: ignore[method-assign]
    out2 = await translator2.translate(items2)
    check(
        "真兜底条目保留韩文原文",
        out2[1].zh == "한국어2" and out2[2].zh == "한국어3",
    )
    check(
        "真兜底 id 被精确记录（不误伤正常同形译文）",
        translator2.last_fallback_ids == [2, 3],
        str(translator2.last_fallback_ids),
    )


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

        async def translate(self, items, glossary=None, on_progress=None):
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
    """真实模型验证：需要本机 Ollama 已拉取 qwen2.5:7b。"""
    print("\n--- 真实模型验证（--live）---")
    translator = SubtitleTranslator(model="qwen2.5:7b")
    items = [
        SubtitleItem(id=1, start=0.0, end=2.4, ko="안녕하세요, 오늘도 함께해 주셔서 감사합니다.", zh=""),
        SubtitleItem(id=2, start=2.4, end=5.0, ko="김치찌개는 정말 맛있네요.", zh=""),
        SubtitleItem(id=3, start=5.0, end=7.5, ko="우리는 서로의 하루를 응원합니다.", zh=""),
    ]
    try:
        out = await translator.translate(items, glossary={"김치찌개": "泡菜汤"})
    except Exception as exc:  # noqa: BLE001
        check("真实模型翻译可用", False, f"{type(exc).__name__}: {exc}")
        return
    check("真实模型翻译可用", all(o.zh.strip() for o in out))
    check(
        "真实模型不触发兜底",
        not translator.last_fallback_ids,
        str(translator.last_fallback_ids),
    )
    check("术语表命中", any("泡菜汤" in o.zh for o in out))
    for o in out:
        print(f"      {o.ko}  ->  {o.zh}")


async def main() -> int:
    await check_shape_guards()
    check_error_classification()
    await check_retry_and_fallback()
    await check_orchestrator_broadcast()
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
