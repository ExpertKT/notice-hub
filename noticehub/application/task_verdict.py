"""待办裁决：新通知与已有待办的关系判定（merge / update / dismiss / new）。

FW-02 路线一（裁定 fw02-verdict-1）：LangGraph StateGraph retrieve→decide→guard→END。
retrieve 取开放待办 + 近期消息文本；decide 用 json_schema strict 问模型；guard 是
确定性护栏（g_target/g_type/g_ambig），只收紧非 new，绝不把 new 改成别的。

降级契约（任何一层失败都不许把 sync_tasks 带崩）：
- llm_enabled=False 或 auto/openai 无 key → 整层跳过（照抄 schedule._verdicts 的门）；
- langgraph/langchain_openai 未安装 → arm_a 语义（similar_text≥0.88→merge 否则 new）；
- decide 抛任何异常（含 401/超时/坏 JSON）→ arm_a 语义，error 记进 verdict；
- 绝对截止已过 → 不问模型；检索期间耗尽预算时，用已取到的候选走规则臂并记录错误。
- 未传绝对截止的旧调用，model_budget<=0 时仍直接 new。

ChatOpenAI 的 max_retries=0，外层保留产品重试语义（401 不重试）。
传入 monotonic 截止时，每次请求和重试都受剩余预算限制。
KS-T1：首问 max_tokens=600，被 length 截断（正文 0 token）时抬到 1200 再问一次、
只问一次；两次都截断才降级，reason 带 "length" 说明是截断而不是模型答错。

已知边界（本期裁定）：update 只落 deadline+summary，where/details 精细合并不做。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from difflib import SequenceMatcher
from typing import Any, TypedDict

from noticehub.application.pipeline_metrics import record_model_call
from noticehub.domain.time import iso
from noticehub.platform.retry import (
    LLMRequestError,
    LLMResponseError,
    _delay_for,
    call_with_retries,
    llm_should_retry,
)
from noticehub.platform import tracing

LOGGER = logging.getLogger(__name__)

# 事件类型词表：merge 时双方都命中且交集为空 → 不是同一件事（g_type）。
_EVENT_WORDS = (
    "讲座", "晚会", "电影", "放映", "班会", "体测", "体检", "比赛", "报名",
    "上课", "集合", "取快递", "领文化衫", "作业", "申请表", "实习证明",
    "马拉松", "考试", "答辩", "运动会", "招新", "面试", "培训", "会议",
    "典礼", "选课", "缴费",
)
_TIME_RE = re.compile(
    r"周[一二三四五六日天]|明天|明早|今晚|后天|大后天|\d{1,2}[点时]|\d{1,2}月\d{1,2}日?|[上下]午|晚上|中午"
)

_VERDICT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "task_verdict",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["merge", "update", "dismiss", "new"]},
                "target_id": {"type": ["integer", "null"]},
                "reason": {"type": "string"},
            },
            "required": ["action", "target_id", "reason"],
            "additionalProperties": False,
        },
    },
}

# KS-T1：推理模型会把 max_tokens 花在 thinking 上，正文 0 token 时 openai SDK 抛
# LengthFinishReasonError（"Could not parse response content as the length limit was
# reached"）。首问给 600，被 length 截断时抬到 1200 再问一次，且只问一次。
_VERDICT_MAX_TOKENS = 600
_VERDICT_MAX_TOKENS_RETRY = 1200

_PROMPT = (
    "你是群通知待办管理助手。现在是 {now}。\n"
    "已有待办（JSON）：{prior}\n"
    "新收到的通知摘要：{summary}\n"
    "新通知给出的截止时间：{deadline}\n\n"
    "判断新通知与已有待办的关系，只输出 JSON：\n"
    "- merge：新通知是某条已有待办的重复转发（同一件事、时间地点没变）→ target_id 填那条的 id\n"
    "- update：新通知修改了某条已有待办（改期/改地点/补充要求/取消）→ target_id 填那条的 id\n"
    "- dismiss：新通知明确取消了某条已有待办且无替代安排 → target_id 填那条的 id\n"
    "- new：是一件新事项，或无法唯一确定对应哪条已有待办 → target_id 填 null\n"
    "拿不准就选 new，不要猜。"
)


def _event_words(text: str) -> set[str]:
    return {w for w in _EVENT_WORDS if w in text}


def _time_words(text: str) -> set[str]:
    return set(_TIME_RE.findall(text))


_MATCH_INVISIBLE = str.maketrans("", "", "\u200b\u200c\u200d\ufeff")
_MATCH_MARKS = re.compile(r"[^\w\s]|_")


def _match_key(text: str) -> str:
    text = text.translate(_MATCH_INVISIBLE)
    return " ".join(_MATCH_MARKS.sub("", text.lower()).split())


def _similar_text(left: str, right: str, threshold: float = 0.88) -> bool:
    a, b = _match_key(left), _match_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    size_a, size_b = len(a), len(b)
    if min(size_a, size_b) < 12:
        return False
    if min(size_a, size_b) >= 0.7 * max(size_a, size_b) and (a in b or b in a):
        return True
    return SequenceMatcher(None, a, b).ratio() >= threshold


def arm_a(prior: list[dict[str, Any]], item: dict[str, Any]) -> dict[str, Any]:
    """降级臂：纯文本相似度（similar_text≥0.88→merge），与旧去重同口径。"""
    text = str(item.get("summary") or "")
    for task in prior:
        if _similar_text(text, str(task.get("summary") or "")):
            return {"action": "merge", "target": int(task["id"]), "reason": "arm_a similar"}
    return {"action": "new", "target": None, "reason": "arm_a no match"}


def guard(verdict: dict[str, Any], prior: list[dict[str, Any]], item: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """确定性护栏：只收紧非 new，绝不把 new 改成别的。返回 (修正后 verdict, gate)。"""
    action = str(verdict.get("action") or "new")
    if action == "new":
        return verdict, ""
    by_id = {int(t["id"]): t for t in prior}
    target = verdict.get("target")
    tid = int(target) if target is not None else 0
    if tid not in by_id:
        return {"action": "new", "target": None, "reason": "guard: target missing"}, "g_target"
    summary = str(item.get("summary") or "")
    if action == "merge":
        wa = _event_words(summary)
        wb = _event_words(str(by_id[tid].get("summary") or ""))
        if wa and wb and not (wa & wb):
            return (
                {"action": "new", "target": None,
                 "reason": "guard: event-type mismatch %s vs %s" % (sorted(wa), sorted(wb))},
                "g_type",
            )
    if action in {"update", "dismiss"}:
        times = _time_words(summary)
        hits = []
        for task in prior:
            other = str(task.get("summary") or "")
            if _similar_text(summary, other, threshold=0.5) or (times & _time_words(other)):
                hits.append(int(task["id"]))
        if len(hits) >= 2:
            return (
                {"action": "new", "target": None, "reason": "guard: ambiguous candidates %s" % hits},
                "g_ambig",
            )
    return verdict, ""


def _base_url(endpoint: str) -> str:
    url = str(endpoint or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if url.endswith(suffix):
            return url[: -len(suffix)]
    return url


def chat_completion_lc(
    settings: Any,
    messages: list[dict[str, str]],
    *,
    timeout: float = 60,
    max_tokens: int = _VERDICT_MAX_TOKENS,
    response_format: dict[str, Any] | None = None,
    temperature: float = 0.1,
    deadline: float | None = None,
    msg_id: str = "",
) -> str:
    """魔改 ChatOpenAI 出口（fw-02-lc-exit.py 原型）。

    与 attachments.chat_completion 的差异：传输层走 langchain_openai.ChatOpenAI，
    但错误映射回 LLMRequestError(status=...)、重试仍走产品 call_with_retries，
    401 不重试的语义不变。max_retries=0：SDK 内层不重试，避免与外层相乘。
    """
    from langchain_openai import ChatOpenAI  # 懒加载：主环境没装也能 import 本模块
    from noticehub.ingest.attachments import sanitize_llm_messages
    import httpx
    import openai

    name = str(getattr(settings, "dashscope_model", "") or "").strip()
    key = str(getattr(settings, "dashscope_api_key", "") or "").strip()
    endpoint = str(getattr(settings, "dashscope_endpoint", "") or "").strip()
    budget = max(15, int(timeout))

    def _build(with_format: bool) -> Any:
        remaining = budget if deadline is None else min(timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("budget exhausted")
        kwargs: dict[str, Any] = {
            "model": name,
            "api_key": key or "no-key",
            "base_url": _base_url(endpoint),
            "temperature": temperature,
            "timeout": remaining,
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
            return LLMRequestError(
                "大模型 HTTP %s，请检查模型端点或稍后重试" % status, status=status
            )
        if isinstance(error, (openai.APIConnectionError, openai.APITimeoutError, httpx.HTTPError)):
            return LLMRequestError("大模型连接失败，请检查模型端点或稍后重试", status=0)
        return error

    def _post(client: Any, *, with_format: bool) -> str:
        # KS-T5 埋点：SDK 调用前后包 llm.http（FW-02 路径不经 urlopen，不包就是盲区）。
        with tracing.span(
            "llm.http", transport="sdk", attempt=attempt_no,
            max_tokens=max_tokens, with_format=with_format,
        ):
            prompt = sanitize_llm_messages(messages)
            record_model_call(stage="task_verdict", msg_id=msg_id)
            response = client.invoke(prompt)
        content = response.content
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        text = str(content or "").strip()
        if not text:
            raise LLMResponseError("大模型返回空内容")
        return text

    attempt_no = 0

    def _attempt() -> str:
        nonlocal attempt_no
        attempt_no += 1
        try:
            return _post(_build(True), with_format=True)
        except Exception as error:  # noqa: BLE001 - 统一映射后按产品语义决定重试
            mapped = _map_error(error)
            if (
                response_format
                and isinstance(mapped, LLMRequestError)
                and mapped.status in (400, 404, 422)
            ):
                # 端点不认 json_schema：摘掉 format 再发一次（与 attachments 同款回退）
                try:
                    return _post(_build(False), with_format=False)
                except Exception as retry_error:  # noqa: BLE001
                    raise _map_error(retry_error) from retry_error
            raise mapped from error

    retries = int(getattr(settings, "llm_max_retries", 2))
    backoff = float(getattr(settings, "llm_retry_backoff", 1.5))
    if deadline is not None:
        retry_no = 0
        while True:
            try:
                return _attempt()
            except Exception as error:
                if retry_no >= retries or not llm_should_retry(error):
                    raise
                retry_no += 1
                delay = _delay_for(backoff, retry_no)
                if delay >= deadline - time.monotonic():
                    raise
                LOGGER.warning("待办裁决模型第 %d 次失败，准备重试：%s", retry_no, error)
                if delay > 0:
                    time.sleep(delay)

    return call_with_retries(
        _attempt,
        retries=retries,
        backoff=backoff,
        should_retry=llm_should_retry,
        label="待办裁决模型",
    )


class _State(TypedDict, total=False):
    prior: list[dict[str, Any]]
    item: dict[str, Any]
    now: str
    settings: Any
    budget: float
    deadline: float | None
    verdict: dict[str, Any]
    error: str


def _retrieve(state: _State) -> _State:
    prior = state.get("prior") or []
    item = state.get("item") or {}
    if not isinstance(prior, list) or not isinstance(item, dict):
        raise ValueError("retrieve: bad shapes")
    return {"prior": prior, "item": item}


def _length_limited(error: BaseException) -> bool:
    """openai SDK 因 finish_reason=length 抛的错（正文 0 token），按文案认。"""
    return "length limit was reached" in str(error).lower()


def _ask_model(state: _State, messages: list[dict[str, str]], *, timeout: float) -> str:
    """问裁决模型；输出被 length 截断时抬一档 max_tokens 再问一次（只一次）。

    第二次仍被截断就抛带 "length" 字样的 LLMResponseError，让降级 reason 说清是截断，
    不是模型答错；其它错误原样抛出，不额外重问。
    """
    deadline = state.get("deadline")

    def _call(max_tokens: int) -> str:
        kwargs: dict[str, Any] = {}
        remaining = timeout
        if deadline is not None:
            remaining = min(timeout, deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError("budget exhausted")
            kwargs["deadline"] = deadline
        return chat_completion_lc(
            state["settings"], messages, max_tokens=max_tokens, timeout=remaining,
            response_format=_VERDICT_SCHEMA, temperature=0.1,
            msg_id=str((state.get("item") or {}).get("msg_id") or ""),
            **kwargs,
        )

    try:
        return _call(_VERDICT_MAX_TOKENS)
    except Exception as error:  # noqa: BLE001 - 只对 length 截断加一问，其余照旧降级
        if not _length_limited(error):
            raise
    LOGGER.warning(
        "待办裁决模型输出被 length 截断，max_tokens %d→%d 再问一次",
        _VERDICT_MAX_TOKENS, _VERDICT_MAX_TOKENS_RETRY,
    )
    try:
        return _call(_VERDICT_MAX_TOKENS_RETRY)
    except Exception as error:  # noqa: BLE001
        if _length_limited(error):
            raise LLMResponseError(
                "大模型输出被 length 截断（max_tokens 抬到 %d 仍不够）: %s"
                % (_VERDICT_MAX_TOKENS_RETRY, str(error)[:160])
            ) from error
        raise


def _decide(state: _State) -> _State:
    # KS-T5 埋点：整个 decide（含早退/降级）一个 span；结果 meta 由 annotate 补。
    with tracing.span("verdict.decide", budget=float(state.get("budget") or 0)):
        result = _decide_inner(state)
        verdict = result.get("verdict") or {}
        tracing.annotate(
            action=verdict.get("action"), gate=verdict.get("gate"),
            degraded=str(result.get("error") or "")[:120] or None,
        )
        return result


def _decide_inner(state: _State) -> _State:
    prior = state["prior"]
    item = state["item"]
    if not prior:
        return {"verdict": {"action": "new", "target": None, "reason": "empty prior"}}
    deadline = state.get("deadline")
    if float(state.get("budget") or 0) <= 0:
        return {"verdict": {"action": "new", "target": None, "reason": "budget exhausted"}}
    if deadline is not None and deadline <= time.monotonic():
        error = TimeoutError("budget exhausted")
        verdict = arm_a(prior, item)
        verdict["reason"] = "degraded: %s" % str(error)[:120]
        verdict["error"] = str(error)[:200]
        return {"verdict": verdict, "error": str(error)[:200]}
    ids = {int(t["id"]) for t in prior}
    slim = [
        {"id": int(t["id"]), "summary": str(t.get("summary") or ""),
         "deadline": str(t.get("deadline") or ""), "groups": t.get("groups") or []}
        for t in prior
    ]
    messages = [
        {"role": "system", "content": "只输出符合 schema 的 JSON。"},
        {"role": "user", "content": _PROMPT.format(
            now=state.get("now") or "",
            prior=json.dumps(slim, ensure_ascii=False),
            summary=str(item.get("summary") or ""),
            deadline=str(item.get("deadline") or "") or "（未给出）",
        )},
    ]
    try:
        timeout = min(45, max(15, float(state.get("budget") or 45)))
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("budget exhausted")
        raw = _ask_model(state, messages, timeout=timeout)
        data = json.loads(raw)
        action = str(data.get("action") or "")
        if action not in {"merge", "update", "dismiss", "new"}:
            raise ValueError("bad action %r" % action)
        tid = data.get("target_id")
        if action != "new":
            if tid is None or int(tid) not in ids:
                raise ValueError("target %r not in prior" % tid)
            target = int(tid)
        else:
            target = None
        return {"verdict": {"action": action, "target": target, "reason": str(data.get("reason") or "")}}
    except Exception as error:  # noqa: BLE001 - 任何失败降级 arm_a，不许带崩 sync_tasks
        LOGGER.warning("待办裁决模型失败，降级文本相似度: %s", error)
        verdict = arm_a(prior, item)
        verdict["reason"] = "degraded: %s" % str(error)[:120]
        return {"verdict": verdict, "error": str(error)[:200]}


def _guard(state: _State) -> _State:
    verdict, gate = guard(state["verdict"], state["prior"], state["item"])
    if gate:
        verdict["gate"] = gate
    return {"verdict": verdict}


_GRAPH: Any = None


def _graph() -> Any:
    global _GRAPH
    if _GRAPH is None:
        from langgraph.graph import END, StateGraph  # 懒加载：缺包时 decide_verdict 走 arm_a

        builder = StateGraph(_State)
        builder.add_node("retrieve", _retrieve)
        builder.add_node("decide", _decide)
        builder.add_node("guard", _guard)
        builder.set_entry_point("retrieve")
        builder.add_edge("retrieve", "decide")
        builder.add_edge("decide", "guard")
        builder.add_edge("guard", END)
        _GRAPH = builder.compile()
    return _GRAPH


def model_available(settings: Any) -> bool:
    """照抄 schedule._verdicts 的门：关闭或 auto/openai 无 key → 整层跳过。"""
    if not bool(getattr(settings, "llm_enabled", False)):
        return False
    backend = str(getattr(settings, "llm_backend", "auto") or "auto").strip().lower()
    has_key = bool(str(getattr(settings, "dashscope_api_key", "") or "").strip())
    if backend in {"auto", "openai"} and not has_key:
        return False
    return True


def decide_verdict(
    settings: Any,
    store: Any,
    item: dict[str, Any],
    *,
    model_budget: float,
    now: dt.datetime | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """对一条即将 upsert 的通知裁决与已有待办的关系。

    返回 {"action","target","reason"[,"error"][,"gate"]}。调用方（schedule.sync_tasks）
    只在 action≠new 时改道；任何异常都在内部消化成 arm_a/new，绝不向外抛。
    """
    if not model_available(settings):
        return {"action": "new", "target": None, "reason": "llm disabled"}

    def fallback(error: BaseException, prior: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        verdict = arm_a(prior or [], item)
        verdict["reason"] = "degraded: %s" % str(error)[:120]
        verdict["error"] = str(error)[:200]
        return verdict

    if deadline is not None and deadline <= time.monotonic():
        return fallback(TimeoutError("budget exhausted before retrieve"))
    try:
        prior = store.list_open_tasks(limit=800)
    except Exception as error:  # noqa: BLE001 - 检索失败不值得中断推送
        LOGGER.warning("待办裁决检索失败，本条按新事项处理", exc_info=True)
        return fallback(error)
    if deadline is not None and deadline <= time.monotonic():
        return fallback(TimeoutError("budget exhausted after retrieve"), prior)
    stamp = (now or dt.datetime.now()).replace(microsecond=0).isoformat(timespec="seconds")
    state: _State = {
        "prior": prior, "item": item, "now": stamp,
        "settings": settings,
        "budget": float(model_budget), "deadline": deadline,
    }
    try:
        result = _graph().invoke(state)
        return dict(result.get("verdict") or {"action": "new", "target": None, "reason": "no verdict"})
    except Exception as error:  # noqa: BLE001 - langgraph 缺包/图执行失败 → arm_a
        LOGGER.warning("待办裁决图不可用，降级文本相似度: %s", error)
        verdict = arm_a(prior, item)
        verdict["reason"] = "degraded: %s" % str(error)[:120]
        verdict["error"] = str(error)[:200]
        return verdict


def apply_verdict(
    store: Any,
    verdict: dict[str, Any],
    *,
    task_key: str,
    upsert_kwargs: dict[str, Any],
) -> int | None:
    """把裁决落到待办库。返回受影响的 task_id；None 表示调用方照旧 upsert。

    - merge：新条先 upsert 再标 duplicate（store 原语会把 groups 并进目标），
      返回目标 id；新条自身被 dismissed，不会出现在开放列表。
    - update：本期只落 deadline+summary（裁定边界：where/details 精细合并不做）。
      deadline 有值才纠错；以目标行现值为底重 upsert，只覆盖 summary 与 deadline，
      details/groups/importance/confidence/evidence/digest_id/sender/status 等一律不动。
    - dismiss：apply_task_action(target,"dismiss")；新通知本身不再建条。
    - new：返回 None，调用方照旧。
    """
    action = str(verdict.get("action") or "new")
    target = verdict.get("target")
    if action == "new" or target is None:
        return None
    tid = int(target)
    reason = str(verdict.get("reason") or "")
    if action == "merge":
        new_id = store.upsert_task(task_key=task_key, **upsert_kwargs)
        if new_id and new_id != tid:
            store.apply_task_correction(new_id, "duplicate", value=str(tid))
        return tid
    if action == "update":
        deadline = str(upsert_kwargs.get("deadline") or "")
        if deadline:
            store.apply_task_correction(tid, "deadline", value=deadline)
        target_row = store.get_task(tid)
        if target_row is None:
            return None
        # FW-02-F1：以目标行现值为底，只覆盖 summary 与 deadline。整份拿新通知的
        # upsert_kwargs 重 upsert 会把 details/groups/sender/digest_id 等全换掉，
        # 短通知会把原待办清薄——违反「本期只落 deadline+summary」口径。
        merged = {
            field: target_row.get(field)
            for field in (
                "audience", "condition", "details", "action", "category",
                "importance", "groups", "sender", "evidence", "digest_id",
                "status", "confidence", "source",
            )
        }
        merged["summary"] = str(upsert_kwargs.get("summary") or "")
        merged["deadline"] = deadline  # 空值时 _UPSERT_TASK 的 CASE 会保留旧 deadline
        store.upsert_task(task_key=str(target_row.get("task_key") or task_key), **merged)
        return tid
    if action == "dismiss":
        if not store.apply_task_action(tid, "dismiss", detail=reason or "自动裁决：通知取消"):
            return None
        return tid
    return None