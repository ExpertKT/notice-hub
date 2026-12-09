"""模型精炼的纯实现：提示词、HTTP 出口、结果合并与截止时间闸门。

从 ``qq_digest`` 迁出（供应链脱钩 K1）：本模块顶层不 import qq_digest，
需要的 ``Message`` / ``clean_text`` / ``parse_timestamp`` 在函数体内延迟取用，
避免循环导入。``qq_digest.refine_with_dashscope`` 保留编排入口并转发到这里，
旧调用方与既有测试的 patch 面不变；新代码请直接使用本模块。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import urllib.error
from typing import Any, Mapping, Sequence

_DEFAULT_ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
_OLLAMA_ENDPOINT = "http://127.0.0.1:11434/v1/chat/completions"
_LLM_ITEM_LIMIT = 50
_LLM_TEXT_LIMIT = 1200

LOGGER = logging.getLogger(__name__)

# 让支持 json_schema 的后端按形状输出；不支持的后端会在 _refine_via_http 里去字段重试一次。
_REFINE_LLM_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "refined_items",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "summary": {"type": "string"},
                            "action": {"type": "string"},
                            "category": {
                                "type": "string",
                                "enum": ["urgent", "action", "academic", "info"],
                            },
                            "audience": {"type": "string"},
                            "condition": {"type": "string"},
                            "details": {"type": "array", "items": {"type": "string"}},
                            "deadline": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "summary",
                            "action",
                            "category",
                            "audience",
                            "condition",
                            "details",
                            "deadline",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
}

# CLI 路给模型的 schema：与 HTTP 的 response_format 同一份（含 id/details/deadline），
# 否则模型没有 id 可抄、details/deadline 无处可放，合并只能退位置兜底。
_REFINE_CLI_SCHEMA = _REFINE_LLM_SCHEMA["json_schema"]["schema"]


def build_llm_prompt(items: Sequence[Mapping[str, Any]]) -> str:
    """把待精炼条目拼成提示词：只让它改写文案、判类别、纠截止时间。"""
    from noticehub.ingest.core import Message  # 延迟导入避免环

    lines = [
        "你是校园群通知整理助手。下面是群里若干条消息的本地粗分析结果。",
        "请为每条输出：summary（30 字以内，说清谁要做什么）、action（要执行的动作，没有就空串）、"
        "category（urgent/action/academic/info）、deadline（YYYY-MM-DD HH:MM，没有就空串）。",
        "summary 用词严谨、书面语，不要口语和网络用语，不用感叹号；沿用群里的称呼，尽量用原话里的事实，"
        "别替人下判断，不写「请注意」「温馨提示」「建议大家」这类提示语，也不写总结句和感想；"
        "action 用动词开头的短句，只说要做的事。",
        '只输出 JSON，格式 {"items": [{"id": ..., "summary": ..., "action": ..., "category": ..., "deadline": ...}]}，'
        "每条输出必须带上对应输入行首方括号里的 id（原样抄回，不要改写），"
        "顺序与输入一致，条数必须相同，不要解释。",
        "",
    ]
    for index, item in enumerate(items, 1):
        message = item.get("message")
        text = ""
        sender = ""
        if isinstance(message, Message):
            text, sender = message.text, message.sender
        elif isinstance(message, Mapping):
            text, sender = str(message.get("text") or ""), str(message.get("sender") or "")
        lines.append(f"[{_refine_item_id(item, index)}] 发送者：{sender or '未知'}")
        lines.append(f"    原文：{text[:_LLM_TEXT_LIMIT]}")
    return "\n".join(lines)


def _post_chat(
    endpoint: str, payload: Mapping[str, Any], api_key: str, timeout: int,
    *, msg_ids: Sequence[str] = (),
) -> str:
    from noticehub.ingest.attachments import post_chat

    raw = post_chat(endpoint, payload, api_key, timeout, msg_ids=msg_ids)
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError as error:
        raise RuntimeError(f"模型接口返回的不是 JSON：{error}") from error
    try:
        return parsed["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as error:
        raise RuntimeError("模型接口返回结构不认识（缺 choices[0].message.content）") from error


def _has_value(value: Any) -> bool:
    """精炼结果里 details 是数组、其余字段是字符串；有内容才算这个字段可用。"""
    if isinstance(value, (list, tuple)):
        return any(str(entry).strip() for entry in value)
    return isinstance(value, str) and bool(value.strip())


def _item_source(item: Mapping[str, Any]) -> str:
    """取这一条消息的原文；模型给的时间要按它自己那句原文核，不整批共用一句。"""
    message = item.get("message")
    text = getattr(message, "text", None)
    if text is None and isinstance(message, Mapping):
        text = message.get("text")
    return str(text or "")


def _refine_item_id(item: Mapping[str, Any], index: int) -> str:
    """精炼对齐用的稳定 id：优先 msg_id，没有就用 1 起的输入序号（与 prompt 行首一致）。"""
    msg_id = item.get("msg_id")
    if msg_id is not None and str(msg_id).strip():
        return str(msg_id).strip()
    return str(index)


def _merge_refined(
    items: Sequence[Mapping[str, Any]],
    refined: Any,
    *,
    reference: dt.datetime | None = None,
    notes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """把模型结果并回原条目：只覆盖文案类字段，消息本体不动。

    优先按 id 对齐（prompt 行首的稳定 id，模型原样抄回）；id 缺失、不认识或重复时
    退回按位置兜底（老模型不认 response_format 的兼容路径）。逐条校验：不是对象的
    条目、一个可用字段都没有的条目都跳过并记 WARNING，不因为一条坏掉整批，也不把
    后面的条目往前挪。条数少时缺的保持原样（宁可漏改，不可错位改到别人的条目上）。

    模型给的截止时间要过与事件抽取同一道闸门（:func:`noticehub.ingest.event_extract.plausible_llm_time`）：
    编出来的年份、离现在太远的日子一律丢掉，只留其余字段；拦下的原因追加到 ``notes``，
    由调用方写进页面，别让用户以为原文里就没写时间。
    """
    from noticehub.ingest.core import clean_text, parse_timestamp  # 延迟导入避免环

    if isinstance(refined, Mapping):
        refined = refined.get("items")
    if not isinstance(refined, list):
        raise RuntimeError("模型输出 JSON 解析失败：缺少 items 数组")
    if len(refined) != len(items):
        LOGGER.warning("模型精炼返回 %d 条、输入 %d 条，缺的保持原样", len(refined), len(items))
    # id → patch：只收唯一 id；重复 id 不可信，整组退回按位置。
    by_id: dict[str, Mapping[str, Any]] = {}
    duplicated: set[str] = set()
    # 输入侧撞车同样不可信：两条 item 共用一个 msg_id 时，一条 patch 会被两个 item
    # 认领（错位改到别人的条目上）。这些 key 一并作废，只废撞车的，不牵连唯一 id。
    input_counts: dict[str, int] = {}
    for index, item in enumerate(items):
        key = _refine_item_id(item, index + 1)
        input_counts[key] = input_counts.get(key, 0) + 1
    ambiguous_input = {key for key, count in input_counts.items() if count > 1}
    for patch in refined:
        if not isinstance(patch, Mapping):
            continue
        raw_id = patch.get("id")
        key = str(raw_id).strip() if raw_id is not None else ""
        if not key:
            continue
        if key in by_id or key in ambiguous_input:
            duplicated.add(key)
        by_id[key] = patch
    fields = ("summary", "action", "category", "audience", "condition", "details")
    # 整批都带 id 且没有重复时是「按 id 对齐」模式：缺的那条保持原样，绝不退位置——
    # 位置兜底会把别人的 patch 错位改到没答的条目上。老模型整批不给 id、或输出里
    # 出现重复 id（不可信）时，仍按位置兜底，与既有行为一致。
    id_mode = bool(refined) and not duplicated and all(
        isinstance(patch, Mapping) and str(patch.get("id") or "").strip()
        for patch in refined
    )
    merged: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        updated = dict(item)
        key = _refine_item_id(item, index + 1)
        patch: Any = None
        if key in by_id and key not in duplicated:
            patch = by_id[key]
        elif not id_mode and index < len(refined):
            patch = refined[index]
        if patch is not None and not isinstance(patch, Mapping):
            LOGGER.warning("模型精炼第 %d 条不是对象，跳过：%r", index + 1, patch)
            patch = None
        if isinstance(patch, Mapping) and not any(
            _has_value(patch.get(key)) for key in (*fields, "deadline")
        ):
            LOGGER.warning("模型精炼第 %d 条没有任何可用字段，跳过", index + 1)
            patch = None
        if patch:
            for key in fields:
                value = patch.get(key)
                if key == "details":
                    # 库里和下游都按字符串数组收（store 存 TEXT '[]'，summarizer / domain 只认 list），
                    # schema 让模型也返回数组；老模型给字符串时照样收成一条。
                    if isinstance(value, (list, tuple)):
                        kept = [clean_text(str(entry)) for entry in value if str(entry).strip()]
                        if kept:
                            updated[key] = kept
                    elif isinstance(value, str) and value.strip():
                        updated[key] = [clean_text(value)]
                    continue
                if isinstance(value, str) and value.strip():
                    updated[key] = clean_text(value)
            raw_deadline = patch.get("deadline")
            if isinstance(raw_deadline, str) and raw_deadline.strip():
                stamp = parse_timestamp(raw_deadline)
                if stamp is not None:
                    from noticehub.ingest.event_extract import plausible_llm_time  # 延迟导入避免环

                    kept, note = plausible_llm_time(
                        stamp.isoformat(timespec="seconds"),
                        reference or dt.datetime.now(),
                        _item_source(item),
                        snap_clock=True,
                    )
                    if kept is not None:
                        updated["deadline"] = kept
                        updated["deadline_dt"] = kept
                    elif note:
                        LOGGER.warning("模型精炼第 %d 条的截止时间被拦下：%s", index + 1, note)
                        if notes is not None:
                            notes.append(note)
        merged.append(updated)
    return merged


def _refine_via_http(
    items: Sequence[Mapping[str, Any]],
    api_key: str,
    model: str,
    endpoint: str,
    timeout: int,
    *,
    retries: int,
    backoff: float,
    backend: str,
    reference: dt.datetime | None = None,
    notes: list[str] | None = None,
) -> list[dict[str, Any]]:
    from noticehub.ingest.attachments import sanitize_llm_messages
    from noticehub.platform.retry import LLMError, LLMRequestError, call_with_retries  # 延迟导入避免环

    from .codebuddy_cli import extract_json_object

    target = endpoint or (_OLLAMA_ENDPOINT if backend == "ollama" else _DEFAULT_ENDPOINT)
    messages = sanitize_llm_messages([{"role": "user", "content": build_llm_prompt(items)}])
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 6000,
        "messages": messages,
    }
    if backend == "ollama" or "11434" in target or "localhost" in target:
        payload["think"] = False
        payload["reasoning_effort"] = "none"

    msg_ids = [str(item.get("msg_id") or "") for item in items]

    def post(body: Mapping[str, Any]) -> str:
        try:
            return _post_chat(target, body, api_key, timeout, msg_ids=msg_ids)
        except urllib.error.HTTPError as error:
            raise LLMRequestError(f"LLM 请求失败: HTTP {error.code}", status=error.code) from error
        except urllib.error.URLError as error:
            raise LLMRequestError(f"LLM 请求失败: {error}") from error
        except (TimeoutError, OSError) as error:
            raise LLMRequestError(f"LLM 请求失败: {error}") from error

    def once() -> str:
        try:
            return post({**payload, "response_format": _REFINE_LLM_SCHEMA})
        except LLMRequestError as error:
            # 老模型/自建端点不认 response_format 时整次请求会被拒（400/404/422）。
            # 摘掉这个字段重试一次，不能让原来能用的模型变不能用。
            if getattr(error, "status", None) not in (400, 404, 422):
                raise
            LOGGER.warning("模型不支持 response_format（HTTP %s），去掉后重试一次", error.status)
            return post(payload)

    def judge(error: BaseException) -> bool:
        if isinstance(error, LLMError):
            return True
        return isinstance(error, (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError))

    content = call_with_retries(once, retries=retries, backoff=backoff, should_retry=judge, label="文本模型精炼")
    return _merge_refined(items, extract_json_object(content), reference=reference, notes=notes)


def refine_with_dashscope(
    items: Sequence[Mapping[str, Any]],
    api_key: str,
    model: str = "qwen-plus",
    endpoint: str = "",
    timeout: int = 60,
    *,
    retries: int = 2,
    backoff: float = 1.5,
    raw_response: Any = None,
    backend: str = "",
    reference: dt.datetime | None = None,
    notes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """用模型改写摘要/动作/类别/截止时间。失败一律抛 RuntimeError，由调用方决定是否回退。

    ``reference`` 是判断模型给的时间说不说得通的参考时刻（默认取当前时间），
    ``notes`` 是可选的列表，被闸门拦下的原因会追加进去，供调用方写进页面的失败提示。
    """
    from .codebuddy_cli import detect_codebuddy_cli, run_codebuddy

    selected = (backend or os.environ.get("QQ_DIGEST_LLM_BACKEND", "") or "auto").strip().lower()
    batch = list(items)[:_LLM_ITEM_LIMIT]
    if not batch:
        return []

    def via_http() -> list[dict[str, Any]]:
        return _refine_via_http(
            batch, api_key, model, endpoint, timeout,
            retries=retries, backoff=backoff, backend=selected,
            reference=reference, notes=notes,
        )

    def via_cli(cli: str) -> list[dict[str, Any]]:
        msg_ids = [str(item.get("msg_id") or "") for item in batch]
        content = run_codebuddy(build_llm_prompt(batch), _REFINE_CLI_SCHEMA, cli=cli, timeout=timeout, msg_ids=msg_ids)
        return _merge_refined(batch, content, reference=reference, notes=notes)

    if selected in ("codebuddy", "cli"):
        return via_cli(detect_codebuddy_cli())
    if selected == "ollama":
        return via_http()
    if selected in ("http", "dashscope"):
        return via_http()
    if selected in ("auto", ""):
        cli = detect_codebuddy_cli()
        if cli:
            try:
                return via_cli(cli)
            except RuntimeError:
                return via_http()
        if not api_key:
            raise RuntimeError("未配置 DASHSCOPE_API_KEY，也没有可用的 CodeBuddy CLI")
        return via_http()
    # openai / 其它兼容 OpenAI 协议的写法一律走 HTTP
    return via_http()