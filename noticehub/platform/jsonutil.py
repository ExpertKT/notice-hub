"""从模型回复里取 JSON 数组：剥围栏、按括号配对找边界，截断了也能救回大半。

`parse_partial_json` 抄自 LangChain 的 ``langchain_core/utils/json.py``（langchain_core 1.8.4），
上游注释说它又源自 open-interpreter 的同名函数。算法一字未改，只把 langchain 依赖去掉：
本仓不装 langchain，为这一个函数引一整套依赖不划算。

本文件按 MIT License 使用上游代码：

    MIT License

    Copyright (c) LangChain, Inc.

    https://github.com/langchain-ai/langchain/blob/master/LICENSE
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from itertools import accumulate
from typing import Any

__all__ = ["first_json_array", "parse_partial_json"]


def parse_partial_json(s: str, *, strict: bool = False) -> Any:
    """Parse a JSON string that may be missing closing braces.

    Args:
        s: The JSON string to parse.
        strict: Whether to use strict parsing.

    Returns:
        The parsed JSON object as a Python dictionary.
    """
    # Attempt to parse the string as-is.
    try:
        return json.loads(s, strict=strict)
    except json.JSONDecodeError:
        pass

    # Initialize variables.
    new_chars = []
    stack = []
    is_inside_string = False
    escaped = False

    # Process each character in the string one at a time.
    for char in s:
        new_char = char
        if is_inside_string:
            if char == '"' and not escaped:
                is_inside_string = False
            elif char == "\n" and not escaped:
                new_char = (
                    "\\n"  # Replace the newline character with the escape sequence.
                )
            elif char == "\\":
                escaped = not escaped
            else:
                escaped = False
        elif char == '"':
            is_inside_string = True
            escaped = False
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in {"}", "]"}:
            if stack and stack[-1] == char:
                stack.pop()
            else:
                # Mismatched closing character; the input is malformed.
                return None

        # Append the processed character to the new string.
        new_chars.append(new_char)

    # If we're still inside a string at the end of processing,
    # we need to close the string.
    if is_inside_string:
        if escaped:  # Remove unterminated escape character
            new_chars.pop()
        new_chars.append('"')

    # Reverse the stack to get the closing characters.
    stack.reverse()

    # String offset at which each element of `new_chars` ends. Elements are not
    # all one character long (a raw newline inside a string becomes `\\n`), so
    # a decoder error offset has to be mapped back to a list index.
    ends = list(accumulate(map(len, new_chars)))

    # Try to parse mods of string until we succeed or run out of characters.
    while new_chars:
        # Close any remaining open structures in the reverse
        # order that they were opened.
        # Attempt to parse the modified string as JSON.
        try:
            return json.loads("".join(new_chars + stack), strict=strict)
        except json.JSONDecodeError as e:
            # Every longer candidate still contains the element the decoder
            # rejected, in the same context, so it fails the same way. Skip
            # straight past them instead of retrying one element at a time.
            idx = bisect_right(ends, e.pos)
            if idx < len(new_chars):
                del new_chars[idx:]
                del ends[idx:]
            else:
                new_chars.pop()
                ends.pop()

    # If we got here, we ran out of characters to remove
    # and still couldn't parse the string as JSON, so return the parse error
    # for the original string.
    return json.loads(s, strict=strict)


# ``` 或 ```json 开头的一段，到收尾的 ``` 或者字符串结束（模型被截断时没有收尾）。
_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n?(.*?)(?:```|\Z)", re.S)


def first_json_array(text: str) -> list[Any] | None:
    """从一段回复里取第一个能解析的 JSON 数组；取不出来返回 None。

    三件事按顺序做：

    1. 围栏里的内容优先——模型常先讲一段话，再把数组包在 ```json 里，正文里
       顺带出现的方括号（比如「见[注]」）不该被当成数组；
    2. 括号配对扫描找边界，不用 ``re.search(r"\\[.*\\]")`` 那种贪婪匹配——它遇
       两个数组会把中间的垃圾一起圈进来，遇截断又一条都取不到；
    3. 完整 ``json.loads`` 成功就用它，失败再交给 ``parse_partial_json`` 从截断
       处救回完整的条目。

    多个都能解析的数组并列时，对象数组优先于其它形状（正文里顺带出现的 ``[1]``
    不该被当成事件数组），同形状取最前面那个；围栏存在时只认围栏里的。
    """
    content = str(text or "")
    fallback: list[Any] | None = None
    for chunk in _chunks(content):
        for candidate in _array_candidates(chunk):
            parsed = _try_parse(candidate)
            if not isinstance(parsed, list):
                continue
            if all(isinstance(entry, dict) for entry in parsed):
                return parsed
            if fallback is None:
                fallback = parsed
    return fallback


def _chunks(text: str) -> list[str]:
    """围栏内容排前面，整段原文兜底。"""
    return [match.group(1) for match in _FENCE_RE.finditer(text)] + [text]


def _array_candidates(text: str) -> list[str]:
    """每个顶层 ``[`` 起、到配对 ``]`` 为止的片段；没配上就取到结尾（截断）。"""
    candidates: list[str] = []
    start = text.find("[")
    while start != -1:
        end = _balanced_end(text, start)
        if end is None:
            candidates.append(text[start:])
            break
        candidates.append(text[start:end])
        start = text.find("[", end)
    return candidates


def _balanced_end(text: str, start: int) -> int | None:
    """``[`` 的配对 ``]`` 之后一位；收不上（截断）返回 None。字符串内的括号不算。"""
    depth = 0
    inside_string = False
    escaped = False
    for pos in range(start, len(text)):
        char = text[pos]
        if inside_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                inside_string = False
            continue
        if char == '"':
            inside_string = True
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth <= 0:
                return pos + 1
    return None


def _try_parse(candidate: str) -> Any:
    try:
        return json.loads(candidate)
    except ValueError:
        pass
    try:
        return parse_partial_json(candidate)
    except (ValueError, RecursionError):
        return None
