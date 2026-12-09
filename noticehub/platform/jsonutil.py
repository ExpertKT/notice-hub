"""从模型回复里用标准库提取 JSON 数组，支持围栏优先与完整前缀恢复。

历史说明：旧版曾包含直接基于 LangChain ``langchain_core/utils/json.py``
（langchain_core 1.8.4）的 ``parse_partial_json``，其上游又注明源自
open-interpreter 的同名函数；该派生函数现已从本文件移除。当前解析器为仓库内实现，
不调用该派生函数。保留此来源与 MIT 许可记录；这些历史来源或版权义务是否影响发行，
由独立审计确认。

    MIT License

    Copyright (c) LangChain, Inc.

    https://github.com/langchain-ai/langchain/blob/master/LICENSE
"""

from __future__ import annotations

import json
import re
from typing import Any

__all__ = ["first_json_array"]

_MAX_JSON_NESTING = 128

# ``` 或 ```json 开头的一段，到收尾的 ``` 或者字符串结束（模型被截断时没有收尾）。
_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n?(.*?)(?:```|\Z)", re.S)


def first_json_array(text: str) -> list[Any] | None:
    """返回围栏优先、且只含完整 JSON 元素的首个数组。"""
    content = str(text or "")
    fallback: list[Any] | None = None
    for chunk in _chunks(content):
        for candidate in _array_candidates(chunk):
            parsed = _parse_array(candidate)
            if parsed is None:
                continue
            if all(isinstance(entry, dict) for entry in parsed):
                return parsed
            if fallback is None:
                fallback = parsed
    return fallback


def _has_excessive_nesting(text: str) -> bool:
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > _MAX_JSON_NESTING:
                return True
        elif char in "]}" and depth:
            depth -= 1
    return False


def _parse_array(candidate: str) -> list[Any] | None:
    if _has_excessive_nesting(candidate):
        return None
    decoder = json.JSONDecoder()
    pos = 1
    length = len(candidate)
    items: list[Any] = []
    while True:
        while pos < length and candidate[pos].isspace():
            pos += 1
        if pos < length and candidate[pos] == "]":
            return items
        if pos == length:
            return None
        value_start = pos
        try:
            value, end = decoder.raw_decode(candidate, value_start)
        except json.JSONDecodeError as error:
            if items and (
                _incomplete_value(candidate, value_start, error)
                or _is_partial_literal(candidate[value_start:].strip())
            ):
                return items
            return None
        except RecursionError:
            return None

        pos = end
        while pos < length and candidate[pos].isspace():
            pos += 1
        if pos == length:
            return items or None
        if candidate[pos] == "]":
            return items + [value]
        if candidate[pos] != ",":
            if _is_json_number(value) and _unfinished_number(candidate[pos:], candidate[value_start:end]):
                return items or None
            return None
        items.append(value)
        pos += 1
        while pos < length and candidate[pos].isspace():
            pos += 1
        if pos == length:
            return items
        if candidate[pos] == "]":
            return None


def _is_partial_literal(text: str) -> bool:
    return text in {"t", "tr", "tru", "f", "fa", "fal", "fals", "n", "nu", "nul"}


def _is_json_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _unfinished_number(suffix: str, token: str) -> bool:
    combined = token + suffix.strip()
    if not re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d*)?(?:[eE][+-]?\d*)?", combined):
        return False
    return combined.endswith((".", "e", "E", "e+", "e-", "E+", "E-"))


def _incomplete_value(text: str, start: int, error: json.JSONDecodeError) -> bool:
    return error.msg == "Unterminated string starting at" or error.pos >= len(text)


def _chunks(text: str) -> list[str]:
    """围栏内容排前面，整段原文兜底。"""
    return [match.group(1) for match in _FENCE_RE.finditer(text)] + [text]


def _array_candidates(text: str) -> list[str]:
    """找到字符串和对象之外的根数组，不把嵌套数组当作新的候选。"""
    candidates: list[str] = []
    stack: list[str] = []
    in_string = False
    escaped = False
    start: int | None = None

    for pos, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char == "[":
            if not stack:
                start = pos
            stack.append("]")
        elif char == "{":
            stack.append("}")
        elif char in "]}":
            if not stack or stack[-1] != char:
                if start is not None:
                    candidates.append(text[start:pos + 1])
                    start = None
                stack.clear()
                continue
            stack.pop()
            if not stack and start is not None:
                candidates.append(text[start:pos + 1])
                start = None

    if start is not None:
        candidates.append(text[start:])
    return candidates
