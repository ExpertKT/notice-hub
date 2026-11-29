"""LangChain 模型出口：结构化输出、错误映射、缓存、批处理。

与 `noticehub.application.attachments.chat_completion` 的差别（研究级改造点）：

1. 传输层走 `langchain_openai.ChatOpenAI`，但 `max_retries=0`——SDK 内层不重试，
   重试语义只由产品的 `noticehub.retry.call_with_retries` + `llm_should_retry` 决定，
   两层不会相乘（401 只打一次网络，不是 1×3 次）。
2. `openai.APIStatusError` → `LLMRequestError(status=code)`；连接/超时 → `status=0`。
   这样 `llm_should_retry` 的顺序判定（状态码优先）能直接生效。
3. 结构化输出：strict `json_schema` 优先；端点不认（400/404/422）时摘掉 format 重发一次，
   再用 `_repair_json` 做一次本地修复（去掉 ```json 围栏、切首个平衡 JSON 对象）。
4. 可选应答缓存（同一 (model, messages, format) 命中直接返回），只用于读路径。

全部为懒加载：没装 langchain_openai 时 import 本模块不报错，调用方按异常降级。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from noticehub.retry import (
    LLMError,
    LLMRequestError,
    LLMResponseError,
    call_with_retries,
    llm_should_retry,
)

LOGGER = logging.getLogger(__name__)

__all__ = [
    "base_url",
    "chat_completion_lc",
    "parse_structured",
    "verdict_schema",
    "ResponseCache",
]


def base_url(endpoint: str) -> str:
    """把 .../chat/completions 之类去掉，留 SDK 要的 base_url。"""
    url = str(endpoint or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if url.endswith(suffix):
            return url[: -len(suffix)]
    return url


def verdict_schema(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """strict json_schema 的 response_format 外壳。"""
    return {
        "type": "json_schema",
        "json_schema": {"name": name, "strict": True, "schema": schema},
    }


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return str(content or "").strip()


def _repair_json(text: str) -> str:
    """模型爱加围栏或前后废话：切出首个平衡的 {...}。切不出来就原样返回。"""
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    start = raw.find("{")
    if start < 0:
        return raw
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(raw)):
        char = raw[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return raw[start : index + 1]
    return raw[start:]


def parse_structured(text: str) -> dict[str, Any]:
    """把模型正文解析成 dict；失败抛 LLMResponseError（可重试类）。"""
    repaired = _repair_json(text)
    try:
        data = json.loads(repaired)
    except (TypeError, ValueError) as error:
        raise LLMResponseError("模型返回不是 JSON: %s" % str(error)[:120]) from error
    if not isinstance(data, dict):
        raise LLMResponseError("模型返回不是 JSON 对象")
    return data


class ResponseCache:
    """极小的 LRU：同一 (model, messages, format) 不必再问一次模型。只用于读路径。"""

    def __init__(self, capacity: int = 256) -> None:
        self.capacity = max(1, int(capacity))
        self._data: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def key_of(model: str, messages: list[dict[str, str]], fmt: Any) -> str:
        blob = json.dumps(
            [str(model or ""), messages, fmt], ensure_ascii=False, sort_keys=True, default=str
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self._data.get(key)
            if value is None:
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def put(self, key: str, value: str) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.capacity:
                self._data.popitem(last=False)

    def reset(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0


def chat_completion_lc(
    settings: Any,
    messages: list[dict[str, str]],
    *,
    timeout: float = 60,
    max_tokens: int = 300,
    response_format: dict[str, Any] | None = None,
    temperature: float = 0.1,
    cache: ResponseCache | None = None,
    deadline: float | None = None,
) -> str:
    """一次模型调用（含产品级重试语义）。返回正文文本。

    `deadline` 是整批的绝对截止时刻（`time.monotonic()` 口径，可选）：给了就以它为准——
    每次构造请求按当下剩余重算超时（不再抬到 15 秒），剩余不够就连请求都不发；
    不给时沿用原口径（`timeout` 至少 15 秒）。
    """
    from langchain_openai import ChatOpenAI  # 懒加载：主环境没装也能 import 本模块
    import httpx
    import openai

    name = str(getattr(settings, "dashscope_model", "") or "").strip()
    key = str(getattr(settings, "dashscope_api_key", "") or "").strip()
    endpoint = str(getattr(settings, "dashscope_endpoint", "") or "").strip()
    budget = max(15, int(timeout))
    cache_key = ResponseCache.key_of(name, messages, response_format) if cache else ""

    def _left() -> float | None:
        """剩余秒数（没给 deadline 就是 None），每次现算，不用进函数时的快照。"""
        if deadline is None:
            return None
        try:
            return float(deadline) - time.monotonic()
        except (TypeError, ValueError):
            return None

    def _send_guard() -> None:
        left = _left()
        if left is not None and left <= 0:
            raise LLMError("整批预算已用尽，本次不发请求")

    def _build(with_format: bool) -> Any:
        left = _left()
        kwargs: dict[str, Any] = {
            "model": name,
            "api_key": key or "no-key",
            "base_url": base_url(endpoint),
            "temperature": temperature,
            "timeout": budget if left is None else max(0.0, left),
            "max_retries": 0,
            "reasoning_effort": "none",
            "max_tokens": max_tokens,
        }
        if name.lower().startswith("qwen3"):
            kwargs["extra_body"] = {"enable_thinking": False}
        if with_format and response_format:
            kwargs["model_kwargs"] = {"response_format": response_format}
        return ChatOpenAI(**kwargs)

    def _map_error(error: Exception) -> Exception:
        if isinstance(error, openai.APIStatusError):
            status = int(error.status_code)
            body = ""
            try:
                body = str(error.response.text)[:300]
            except Exception:  # noqa: BLE001 - 响应体读不到不影响状态码映射
                pass
            return LLMRequestError("大模型 HTTP %s: %s" % (status, body), status=status)
        if isinstance(error, (openai.APIConnectionError, openai.APITimeoutError, httpx.HTTPError)):
            return LLMRequestError("大模型连接失败: %s" % str(error)[:200], status=0)
        return error

    def _post(client: Any) -> str:
        response = client.invoke(messages)
        text = _text_of(response.content)
        if not text:
            raise LLMResponseError("大模型返回空内容")
        return text

    def _attempt() -> str:
        try:
            _send_guard()
            return _post(_build(True))
        except Exception as error:  # noqa: BLE001 - 统一映射后按产品语义决定重试
            mapped = _map_error(error)
            if (
                response_format
                and isinstance(mapped, LLMRequestError)
                and mapped.status in (400, 404, 422)
            ):
                # 端点不认 json_schema：摘掉 format 再发一次（与 attachments 同款回退）
                try:
                    _send_guard()
                    return _post(_build(False))
                except Exception as retry_error:  # noqa: BLE001
                    raise _map_error(retry_error) from retry_error
            raise mapped from error

    if cache is not None:
        hit = cache.get(cache_key)
        if hit is not None:
            return hit
    text = call_with_retries(
        _attempt,
        retries=int(getattr(settings, "llm_max_retries", 2)),
        backoff=float(getattr(settings, "llm_retry_backoff", 1.5)),
        should_retry=llm_should_retry,
        label="待办裁决模型",
        deadline=deadline,
    )
    if cache is not None:
        cache.put(cache_key, text)
    return text
