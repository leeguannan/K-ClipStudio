"""字幕本土化翻译阶段（Stage: TRANSLATING）。

通过本地 Ollama ``/api/chat`` 运行低内存本地 LLM（默认 qwen2.5:7b），把
:class:`~app.schemas.SubtitleItem` 的韩语原文批译为地道中文字幕。

设计要点（16GB 统一内存的 M3）：
- 滑动窗口批处理：每批 15 条待译字幕 + 前 3 条已完成译文作为上文语境，兼顾
  上下文连贯与单次 prompt 体积；
- 强制 JSON 数组输出（``format=json`` + prompt 约束），解析失败或条数缺失时
  该批自动重试最多 2 次，仍失败则逐条兜底保留韩文原文，**绝不让翻译阶段
  击穿整条流水线**；
- 显存/内存释放铁律：全部批次结束后向 Ollama 发送
  ``{"model": <name>, "keep_alive": 0}``，立即卸载模型、释放约 5GB 内存；
  卸载失败只告警不抛错（翻译产物已落定，不能因清理动作毁结果）。

httpx 是 requirements 中的硬依赖（能力探测同样使用），故顶层直接导入。
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable

import httpx

from ..schemas import SubtitleItem

logger = logging.getLogger(__name__)

# 同步进度回调：percent 为 0-100，message 为阶段说明，语义同 downloader/asr。
ProgressHook = Callable[[float, str], None]

DEFAULT_MODEL = "qwen2.5:7b"
DEFAULT_BASE_URL = "http://localhost:11434"
DEFAULT_BATCH_SIZE = 15
DEFAULT_CONTEXT_SIZE = 3
DEFAULT_TIMEOUT = 120.0
# 卸载请求只需通知 ollama 驱逐模型，给短超时即可，避免服务异常时长时间挂起。
_UNLOAD_TIMEOUT = 10.0
# 模型输出里夹带 markdown 围栏或前后缀文字时，抽取首个 JSON 数组块用。
_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)
# Ollama format="json" 偶尔把数组包在对象里（如 {"translations": [...]}），
# 按下列优先级解包；都未命中时再退回“字典中第一个 list 值”。
_WRAPPER_LIST_KEYS = ("items", "subtitles", "translations", "results", "data")
# 单对象容错时用来识别「这是一条译文」的键名。
_TRANSLATION_TEXT_KEYS = frozenset({"zh", "text", "translation"})

# Ollama 的 JSON schema 约束：**必须**用它把输出形状钉死成数组。
# 实测 qwen2.5:7b 在 ``format="json"`` 下只保证「是合法 JSON」，不保证「是数组」——
# 模型会返回单对象 ``{"id": 1, "zh": "..."}``，导致整批解析失败、重试耗尽后
# **静默回退韩文原文**（流水线仍显示「翻译完成」，字幕却还是韩语）。
# 改用 schema 约束后模型稳定输出 ``{"translations": [{"id":..,"zh":..}, ...]}``，
# 且 "translations" 已在 _WRAPPER_LIST_KEYS 中，既有解包逻辑直接命中。
_TRANSLATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "zh": {"type": "string"},
                },
                "required": ["id", "zh"],
            },
        }
    },
    "required": ["translations"],
}

_SYSTEM_PROMPT = """你是资深韩综字幕翻译，为中国观众翻译韩语综艺字幕。

翻译风格要求：
1. 地道口语化、会接梗，符合中国网友的表达习惯，杜绝翻译腔与机翻味；
2. 译文长度贴合原句节奏，适合屏幕字幕快速阅读，不要自行扩写或加戏；
3. 敬语、语气词按中文口语习惯自然转化，不要逐字硬翻；
4. 输出严格的 JSON 数组，每个元素形如 {"id": 整数, "zh": "中文译文"}，
   只翻译本批字幕，不要输出上文、解释、注释或 markdown 代码块。
__GLOSSARY_BLOCK__""".strip()


class TranslatorError(RuntimeError):
    """翻译阶段的编程级异常（流水线可恢复的批次失败均内部兜底，不对外抛）。"""


class SubtitleTranslator:
    """Ollama 本地 LLM 批译器：滑动窗口、JSON 强约束、失败兜底、用完即卸载。"""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        context_size: int = DEFAULT_CONTEXT_SIZE,
        request_timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 2,
    ) -> None:
        self.model = model or os.environ.get("KCLIP_OLLAMA_MODEL") \
            or os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL
        self.base_url = (
            base_url
            or os.environ.get("KCLIP_OLLAMA_BASE_URL")
            or os.environ.get("OLLAMA_BASE_URL")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        if batch_size < 1:
            raise TranslatorError("batch_size 必须 >= 1")
        if context_size < 0:
            raise TranslatorError("context_size 必须 >= 0")
        self.batch_size = batch_size
        self.context_size = context_size
        self.request_timeout = request_timeout
        # 单批最大尝试轮数 = 首次 + max_retries 次重试。
        self.max_retries = max_retries
        # 最近一次 translate() 中真正「没拿到译文」的条目 id（精确口径）。
        # 与「译文与原文恰好相同」区分开：后者模型确实给了译文，只是内容相同。
        self.last_fallback_ids: list[int] = []

    async def translate(
        self,
        items: list[SubtitleItem],
        glossary: dict[str, str] | None = None,
        on_progress: ProgressHook | None = None,
    ) -> list[SubtitleItem]:
        """批译全部字幕，返回填充 ``zh`` 的新列表（不修改入参对象）。"""
        if not items:
            return []
        glossary = glossary or {}
        # 先清空，避免上一次调用的残留被当成本次结果。
        self.last_fallback_ids = []
        # model_copy 隔离：审校阶段允许整体替换字幕列表，翻译阶段不就地改对象。
        results = [item.model_copy() for item in items]
        total = len(results)

        async with httpx.AsyncClient(timeout=self.request_timeout) as client:
            fallback_ids: list[int] = []
            try:
                for start in range(0, total, self.batch_size):
                    batch = results[start : start + self.batch_size]
                    context = results[
                        max(0, start - self.context_size) : start
                    ]
                    mapping = await self._translate_batch(
                        client, batch, context, glossary
                    )
                    for item in batch:
                        zh = mapping.get(item.id)
                        # 兜底：模型漏译/空串一律回退韩文原文，保证流程不崩。
                        if zh:
                            item.zh = self._sanitize(zh)
                        else:
                            item.zh = item.ko
                            fallback_ids.append(item.id)
                    done = min(start + len(batch), total)
                    if on_progress:
                        on_progress(
                            round(done / total * 100, 2),
                            f"翻译批次 {start // self.batch_size + 1}/"
                            f"{(total + self.batch_size - 1) // self.batch_size}",
                        )
            finally:
                # 铁律：无论成功、部分兜底还是异常，都尝试立即卸载模型释放内存。
                await self.unload(client)
        if fallback_ids:
            # 静默兜底是本项目最忌讳的失败形态：字幕看起来"翻译完成"却仍是韩语。
            # 必须留下显式痕迹，交由调用方广播到前端日志。
            logger.warning(
                "翻译兜底：%d/%d 条未获得中文译文，已保留韩文原文（ids=%s）",
                len(fallback_ids), total, fallback_ids[:20],
            )
        self.last_fallback_ids = fallback_ids
        return results

    async def _translate_batch(
        self,
        client: httpx.AsyncClient,
        batch: list[SubtitleItem],
        context: list[SubtitleItem],
        glossary: dict[str, str],
    ) -> dict[int, str]:
        """翻译单批，含最多 max_retries 轮重试；最终缺失 id 由调用方兜底。"""
        required_ids = {item.id for item in batch}
        retry_hint: str | None = None

        for attempt in range(self.max_retries + 1):
            messages = self._build_messages(
                batch, context, glossary, retry_hint=retry_hint
            )
            try:
                content = await self._call_chat(client, messages)
                parsed = self._parse_json_array(content)
            except (httpx.HTTPError, json.JSONDecodeError, ValueError) as exc:
                logger.warning(
                    "翻译批次 %s 第 %d 轮失败: %s",
                    sorted(required_ids), attempt + 1, exc,
                )
                # 服务级故障（Ollama 不可达/超时/模型未拉取）：先重试，耗尽后
                # 必须显式抛错让流水线转 FAILED，由用户启动服务后重试，严禁静默
                # 回退全韩文制造“翻译成功”的假象。
                if self._is_service_error(exc):
                    if attempt < self.max_retries:
                        continue
                    raise TranslatorError(
                        "Ollama 服务不可用或模型未就绪"
                        f"（{type(exc).__name__}: {exc}）；"
                        f"model={self.model!r}, base_url={self.base_url!r}。"
                        "请确认 Ollama 已启动且模型已拉取（ollama pull）后重试任务。"
                    ) from exc
                # 内容级错误（模型有响应但 JSON 缺条/格式偏差）：记录 hint 后重试，
                # 重试耗尽则跳出循环，由调用方对该批逐条兜底保留韩文原文。
                if self._is_repeat_limit_error(exc):
                    # 重复熔断：换一条路走——要求逐条独立翻译，禁止复制韩文原文。
                    retry_hint = (
                        "上一次生成因重复内容被中止。请逐条独立翻译，"
                        "不要原样复制或重复韩文原文，并严格只输出 JSON 数组"
                    )
                else:
                    retry_hint = (
                        f"上一次请求失败（{type(exc).__name__}），"
                        "请严格只输出 JSON 数组"
                    )
                continue

            mapping: dict[int, str] = {}
            for row in parsed:
                if not isinstance(row, dict):
                    continue
                try:
                    row_id = int(row["id"])
                    zh = str(row["zh"])
                except (KeyError, TypeError, ValueError):
                    continue
                if row_id in required_ids and zh.strip():
                    mapping[row_id] = zh

            missing = required_ids - mapping.keys()
            if not missing:
                return mapping
            retry_hint = (
                f"上一次输出缺少 id={sorted(missing)} 的译文，"
                "请为批次内每个 id 都输出一条 JSON，且不要输出上下文 id"
            )
            logger.warning(
                "翻译批次 %s 第 %d 轮缺 %d 条，将重试",
                sorted(required_ids), attempt + 1, len(missing),
            )

        logger.error(
            "翻译批次 %s 重试 %d 次后仍不完整，缺失条目回退韩文原文",
            sorted(required_ids), self.max_retries,
        )
        return {}

    def _build_messages(
        self,
        batch: list[SubtitleItem],
        context: list[SubtitleItem],
        glossary: dict[str, str],
        retry_hint: str | None = None,
    ) -> list[dict[str, str]]:
        """构造 chat 消息：system 注入术语表，user 列上文对照与本批待译条目。"""
        glossary_block = ""
        if glossary:
            lines = "\n".join(f"- {ko} => {zh}" for ko, zh in glossary.items())
            glossary_block = f"\n\n专有名词表（必须使用表中译名，不得另译）：\n{lines}"
        # 用 replace 而非 str.format：prompt 内含 JSON 示例花括号，format 会误解析。
        system = _SYSTEM_PROMPT.replace("__GLOSSARY_BLOCK__", glossary_block)

        user_lines: list[str] = []
        if context:
            user_lines.append("以下是前序已完成译文，仅供保持语气连贯，不要重复翻译：")
            user_lines.extend(f"[{item.id}] {item.ko} => {item.zh}" for item in context)
            user_lines.append("")
        user_lines.append("请翻译以下字幕（仅输出这些 id 的 JSON 数组）：")
        user_lines.extend(f"[{item.id}] {item.ko}" for item in batch)
        if retry_hint:
            user_lines.append("")
            user_lines.append(retry_hint)

        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(user_lines)},
        ]

    async def _call_chat(
        self, client: httpx.AsyncClient, messages: list[dict[str, str]]
    ) -> str:
        """调用 Ollama /api/chat，返回 message.content 文本。

        输出形状由 JSON schema 硬约束（见 :data:`_TRANSLATION_SCHEMA`）：
        ``format="json"`` 只保证「是合法 JSON」，模型会把整批压成单对象
        ``{"id": 1, "zh": "..."}``，导致整批解析失败并静默回退韩文原文。
        老版本 Ollama 不支持 schema 约束时降级为 ``format="json"``，
        此时依靠 :meth:`_coerce_json_array` 的单对象容错兜底。
        """
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "format": _TRANSLATION_SCHEMA,
            # repeat_penalty 提高可削弱「原样抄回韩文原文」的重复倾向——
            # 韩综字幕里大量重复幻觉（"하하하하…"/"I can't I can't"）会把
            # 模型拖进重复生成循环，触发 Ollama 的 token repeat limit 熔断
            # （HTTP 500）。实测该熔断与 schema 无关，属内容级可重试偏差。
            "options": {"temperature": 0.3, "repeat_penalty": 1.15},
        }
        resp = await client.post(f"{self.base_url}/api/chat", json=payload)
        if resp.status_code == 400:
            # 该 Ollama 版本不支持 JSON schema 约束，降级为普通 JSON 约束。
            logger.warning(
                "Ollama 不支持 JSON schema 约束（HTTP 400），降级为 format=json"
            )
            payload = {**payload, "format": "json"}
            resp = await client.post(f"{self.base_url}/api/chat", json=payload)
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        content = body.get("message", {}).get("content", "")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Ollama 返回空 content")
        return content

    async def unload(self, client: httpx.AsyncClient | None = None) -> None:
        """发送 keep_alive=0 立即卸载模型，释放约 5GB 内存；失败仅告警。"""
        own_client = client is None
        if own_client:
            client = httpx.AsyncClient(timeout=_UNLOAD_TIMEOUT)
        try:
            resp = await client.post(
                f"{self.base_url}/api/generate",
                json={"model": self.model, "keep_alive": 0},
            )
            resp.raise_for_status()
            logger.info("已请求 Ollama 卸载模型 %s（keep_alive=0）", self.model)
        except httpx.HTTPError as exc:
            logger.warning("模型卸载请求失败（不影响翻译结果）: %s", exc)
        finally:
            if own_client:
                await client.aclose()

    @staticmethod
    def _is_service_error(exc: BaseException) -> bool:
        """判定是否为服务级故障（区别于单批内容异常）。

        - ``ConnectError`` / ``TimeoutException``：Ollama 进程不可达或超时；
        - ``HTTPStatusError`` 且状态码 >=400：典型为 404 模型未拉取，也覆盖
          4xx/5xx，这类响应拿不到任何有效模型输出。
        两类都不应走韩文兜底，而应显式失败交回流水线。JSON 解析/校验类的
        ``ValueError`` / ``JSONDecodeError`` 不在此列，属于可兜底的内容偏差。

        例外：Ollama 的 ``500 {"error":"prediction aborted, token repeat
        limit reached"}`` 是采样陷入重复循环触发的熔断——模型与服务本身都
        健康，属于**内容级可重试偏差**（韩综字幕里的重复幻觉最容易触发）。
        必须走重试与逐条兜底，而不是让整条流水线 FAILED。
        """
        if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            resp = exc.response
            if resp is None:
                return False
            if SubtitleTranslator._is_repeat_limit_error(exc):
                return False
            return resp.status_code >= 400
        return False

    @staticmethod
    def _is_repeat_limit_error(exc: BaseException) -> bool:
        """识别 Ollama 的重复熔断错误（HTTP 500 + token repeat limit）。"""
        if not isinstance(exc, httpx.HTTPStatusError):
            return False
        resp = exc.response
        if resp is None:
            return False
        try:
            return "token repeat limit" in resp.text
        except Exception:  # pragma: no cover - 防御性
            return False

    @staticmethod
    def _parse_json_array(content: str) -> list[dict[str, Any]]:
        """解析模型输出为 JSON 数组；带围栏/前后缀时抽取首个数组块。

        兼容 Ollama ``format="json"`` 把数组包在对象里的情况
        （如 ``{"translations": [...]}``），对象解包逻辑见
        :meth:`_coerce_json_array`。
        """
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            match = _JSON_ARRAY_RE.search(content)
            if match is None:
                raise
            parsed = json.loads(match.group(0))
        return SubtitleTranslator._coerce_json_array(parsed)

    @staticmethod
    def _coerce_json_array(parsed: Any) -> list[dict[str, Any]]:
        """把已解析的 JSON 归一为列表：直接列表透传，包裹对象按键优先级解包。"""
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            # 优先按约定键名取列表，命中即返回。
            for key in _WRAPPER_LIST_KEYS:
                value = parsed.get(key)
                if isinstance(value, list):
                    return value
            # 单对象容错：模型可能把整批压成一条 {"id":.., "zh":..}（实测
            # qwen2.5 在 format=json 下的常见行为），按单条译文处理，避免
            # 整批判为解析失败后静默回退韩文原文。
            if "id" in parsed and _TRANSLATION_TEXT_KEYS & set(parsed):
                return [parsed]
            # 约定键都未命中：退回字典中第一个 list 类型的 value。
            for value in parsed.values():
                if isinstance(value, list):
                    return value
            raise ValueError(
                "期望 JSON 数组或含列表的包裹对象，但 dict 键 "
                f"{sorted(parsed.keys())} 中没有任何列表值"
            )
        raise ValueError(f"期望 JSON 数组，实际得到 {type(parsed).__name__}")

    @staticmethod
    def _sanitize(text: str) -> str:
        """译文清洗：去首尾空白，把内部换行压成空格，避免破坏单行字幕。"""
        return text.strip().replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
