"""可选的当天截止提醒开场白；只让模型写一句引导语，不改任务和截止时间。"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future

LOGGER = logging.getLogger(__name__)

# 模型编错时间比没有开场白更糟，所以出现任何时刻痕迹就整句弃用。
# 「今天/明天」这类相对日不算：它们不给出具体时间，也不会和条目里的日期冲突。
_TIME_TRACE_RE = re.compile(
    r"\d"  # 阿拉伯数字、时刻、日期
    r"|[零一二三四五六七八九十百千万]+\s*(?:点|时|分|号|日|周|星期|礼拜|月|年)"
    r"|上午|下午|中午|晚上|早上|傍晚|夜里|凌晨|半夜|今晚|明早"
)
_NUMBER_RE = re.compile(r"\d|[零一二三四五六七八九十百千万两]")
_QUOTES = "\"'“”‘’「」『』"
MAX_LEAD_CHARS = 40


def _clean_lead(reply: object, *, titles: Sequence[str]) -> str:
    """把模型回包收成一句可用的开场白；不合格返回空串。"""
    if not isinstance(reply, str):
        return ""
    line = reply.strip().splitlines()[0].strip() if reply.strip() else ""
    line = line.strip(_QUOTES).strip()
    if not line or len(line) > MAX_LEAD_CHARS:
        return ""
    if _NUMBER_RE.search(line) or _TIME_TRACE_RE.search(line):
        return ""
    if any(title and title in line for title in titles):
        return ""
    if "【" in line or "】" in line:
        return ""
    return line


def rewrite_daily_copy(
    body: str,
    *,
    today: dt.date,
    deadlines: Sequence[dt.datetime],
    titles: Sequence[str] = (),
    submit: Callable[..., Future[str] | None] | None = None,
    budget: float = 1.0,
) -> str:
    """submit(messages, deadline=...) 须非阻塞；拒收或超载时返回 None。

    deadline 是本轮绝对 monotonic 截止点。未注入即关闭。
    调用者须提供原模板中当天到期条目的时间，不传任务对象。
    titles 只用来拦「复述条目」，不接受空串以外的自由文本。
    """
    if submit is None or budget <= 0 or not deadlines:
        return body
    header, separator, items = body.partition("\n\n")
    if not separator or not items or not header.startswith("【今日截止】"):
        return body
    times = [
        stamp.strftime("%H:%M")
        for stamp in deadlines
        if isinstance(stamp, dt.datetime) and stamp.date() == today
    ]
    if not times:
        return body
    messages = [
        {
            "role": "system",
            "content": (
                "你是一句开场白的写手，只写一句话放在【今日截止】标题和待办条目之间。\n"
                "必须遵守：\n"
                "1. 不得出现任何日期、时刻、数字，时间已在条目里逐条列出；\n"
                "2. 不得复述条目标题，不得编造条目之外的事项；\n"
                "3. 语气平实，像班委在群里提醒，不用感叹号，不用「请注意」「务必」「抓紧」；\n"
                "4. 不超过 40 个汉字，只输出那一句话，不要引号、不要前缀、不要解释；\n"
                "5. 今天只有一件事时，就事论事别夸大。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {"deadlines": times, "titles": [str(t) for t in titles][:6]},
                ensure_ascii=False,
            ),
        },
    ]
    deadline = time.monotonic() + budget
    pending = None
    try:
        pending = submit(messages, deadline=deadline)
        if pending is None:
            return body
        reply = pending.result(timeout=max(0.0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            return body
    except TimeoutError:
        if pending is not None:
            pending.cancel()
        LOGGER.info("截止提醒文案未在预算内返回，已用原模板。")
        return body
    except Exception:
        LOGGER.warning("截止提醒文案请求失败，已用原模板。")
        return body

    line = _clean_lead(reply, titles=titles)
    if not line:
        return body
    return f"{header}\n\n{line}\n\n{items}"
