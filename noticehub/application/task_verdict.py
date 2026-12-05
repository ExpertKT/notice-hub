"""待办裁决：新通知与已有待办的关系判定（merge / update / dismiss / new）。

FW-02 路线一（裁定 fw02-verdict-1）：LangGraph StateGraph retrieve→decide→guard→END。
retrieve 取开放待办 + 近期消息文本；decide 用 json_schema strict 问模型；guard 是
确定性护栏（g_target/g_type/g_ambig），只收紧非 new，绝不把 new 改成别的。

降级契约（任何一层失败都不许把 sync_tasks 带崩）：
- llm_enabled=False 或 auto/openai 无 key → 整层跳过（照抄 schedule._verdicts 的门）；
- langgraph/langchain_openai 未安装 → arm_a 语义（similar_text≥0.88→merge 否则 new）；
- decide 抛任何异常（含 401/超时/坏 JSON）→ arm_a 语义，error 记进 verdict；
- 预算耗尽（model_budget<=0）→ 直接 new，不问模型。

LLM 出口是魔改的 ChatOpenAI（nh-tmp/fw-02-lc-exit.py 原型搬入）：max_retries=0，
外层 call_with_retries+llm_should_retry 保留产品重试语义（401 不重试）；
timeout 是单请求超时，总时限由调用方 model_budget 控制，两层不相乘。
KS-T1：首问 max_tokens=600，被 length 截断（正文 0 token）时抬到 1200 再问一次、
只问一次；两次都截断才降级，reason 带 "length" 说明是截断而不是模型答错。

明确的改期或取消可以由本地规则识别。需要改动已有待办时，先记录变更供用户确认。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from typing import Any, TypedDict

import qq_digest
from noticehub.domain.time import iso
from noticehub.infrastructure.sqlite import task_changes
from noticehub.platform.retry import (
    LLMRequestError,
    LLMResponseError,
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
_CANCELLATION = re.compile(r"取消|作废|不再举行")
_RESCHEDULE = re.compile(r"改期|延期|推迟|延后|顺延|(?:改|调整|提前)(?:到|至|在|为)")
_UNCERTAIN_CHANGE = re.compile(r"可能|待定|会不会|是不是|是否|要不要|未取消|没取消|不取消|不延期|不改期|[？?]")
_GENERIC_TOPICS = frozenset({"本次作业", "本次考试", "这次活动", "本次活动", "今天上课", "本次课程"})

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
    "- update：新通知修改了某条已有待办（改期/改地点/补充要求）→ target_id 填那条的 id\n"
    "- dismiss：新通知明确取消了某条已有待办且无替代安排 → target_id 填那条的 id\n"
    "- new：是一件新事项，或无法唯一确定对应哪条已有待办 → target_id 填 null\n"
    "拿不准就选 new，不要猜。"
)


def _event_words(text: str) -> set[str]:
    return {w for w in _EVENT_WORDS if w in text}


def _time_words(text: str) -> set[str]:
    return set(_TIME_RE.findall(text))


def change_hint(text: str) -> str:
    if not text or _UNCERTAIN_CHANGE.search(text):
        return ""
    cancelled = bool(_CANCELLATION.search(text))
    rescheduled = bool(_RESCHEDULE.search(text))
    if cancelled and rescheduled:
        return ""
    if cancelled:
        return "dismiss"
    return "update" if rescheduled else ""


def _subject(text: str) -> str:
    subject = re.sub(r"[\s\W_]+", "", _TIME_RE.sub("", text))
    subject = re.sub(r"^(?:通知|提醒|关于|紧急通知|原定|原计划|原|本周|下周|今天|明天)+", "", subject)
    return re.sub(r"(?:截止时间|提交时间|活动时间|地点|时间|安排|通知|已经|已|现|将)$", "", subject)


def explicit_verdict(
    store: Any, item: dict[str, Any], *, action: str, source_text: str,
) -> dict[str, Any] | None:
    """明确变更、同群、事项名唯一且完整匹配时，可以直接提出改动。"""
    if not action or not item.get("groups"):
        return None
    pattern = _CANCELLATION if action == "dismiss" else _RESCHEDULE
    match = pattern.search(source_text)
    if match is None or (action == "update" and not (item.get("deadline") or item.get("details"))):
        return None
    fragments = [re.split(r"[。；;！!\n]", source_text[:match.start()])[-1]]
    if action == "dismiss":
        fragments.append(re.split(r"[。；;！!\n]", source_text[match.end():])[0])
    subjects = {_subject(fragment) for fragment in fragments}
    subjects = {value for value in subjects if len(value) >= 3 and value not in _GENERIC_TOPICS}
    if not subjects:
        return None
    groups = set(item["groups"])
    candidates = []
    for task in store.list_open_tasks(limit=800):
        if not groups.intersection(task.get("groups") or ()):
            continue
        title = _subject(str(task.get("summary") or ""))
        if any(subject in title for subject in subjects):
            candidates.append(task)
    if len(candidates) != 1:
        return None
    return {
        "action": action,
        "target": int(candidates[0]["id"]),
        "reason": "通知明确说明取消，且只匹配同群的一条待办" if action == "dismiss"
        else "通知明确说明变更，且只匹配同群的一条待办",
    }


def arm_a(prior: list[dict[str, Any]], item: dict[str, Any]) -> dict[str, Any]:
    """降级臂：纯文本相似度（similar_text≥0.88→merge），与旧去重同口径。"""
    text = str(item.get("summary") or "")
    for task in prior:
        if qq_digest.similar_text(text, str(task.get("summary") or "")):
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
            if qq_digest.similar_text(summary, other, threshold=0.5) or (times & _time_words(other)):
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
) -> str:
    """魔改 ChatOpenAI 出口（fw-02-lc-exit.py 原型）。

    与 attachments.chat_completion 的差异：传输层走 langchain_openai.ChatOpenAI，
    但错误映射回 LLMRequestError(status=...)、重试仍走产品 call_with_retries，
    401 不重试的语义不变。max_retries=0：SDK 内层不重试，避免与外层相乘。
    """
    from langchain_openai import ChatOpenAI  # 懒加载：主环境没装也能 import 本模块
    import httpx
    import openai

    name = str(getattr(settings, "dashscope_model", "") or "").strip()
    key = str(getattr(settings, "dashscope_api_key", "") or "").strip()
    endpoint = str(getattr(settings, "dashscope_endpoint", "") or "").strip()
    budget = max(15, int(timeout))

    def _build(with_format: bool) -> Any:
        kwargs: dict[str, Any] = {
            "model": name,
            "api_key": key or "no-key",
            "base_url": _base_url(endpoint),
            "temperature": temperature,
            "timeout": budget,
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

    def _post(client: Any, *, with_format: bool) -> str:
        # KS-T5 埋点：SDK 调用前后包 llm.http（FW-02 路径不经 urlopen，不包就是盲区）。
        with tracing.span(
            "llm.http", transport="sdk", attempt=attempt_no,
            max_tokens=max_tokens, with_format=with_format,
        ):
            response = client.invoke(messages)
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

    return call_with_retries(
        _attempt,
        retries=int(getattr(settings, "llm_max_retries", 2)),
        backoff=float(getattr(settings, "llm_retry_backoff", 1.5)),
        should_retry=llm_should_retry,
        label="待办裁决模型",
    )


class _State(TypedDict, total=False):
    prior: list[dict[str, Any]]
    item: dict[str, Any]
    now: str
    settings: Any
    budget: float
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
    kwargs: dict[str, Any] = dict(
        timeout=timeout, response_format=_VERDICT_SCHEMA, temperature=0.1,
    )
    try:
        return chat_completion_lc(
            state["settings"], messages, max_tokens=_VERDICT_MAX_TOKENS, **kwargs,
        )
    except Exception as error:  # noqa: BLE001 - 只对 length 截断加一问，其余照旧降级
        if not _length_limited(error):
            raise
    LOGGER.warning(
        "待办裁决模型输出被 length 截断，max_tokens %d→%d 再问一次",
        _VERDICT_MAX_TOKENS, _VERDICT_MAX_TOKENS_RETRY,
    )
    try:
        return chat_completion_lc(
            state["settings"], messages, max_tokens=_VERDICT_MAX_TOKENS_RETRY, **kwargs,
        )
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
    if float(state.get("budget") or 0) <= 0:
        return {"verdict": {"action": "new", "target": None, "reason": "budget exhausted"}}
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
        raw = _ask_model(
            state, messages,
            timeout=min(45, max(15, float(state.get("budget") or 45))),
        )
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
) -> dict[str, Any]:
    """对一条即将 upsert 的通知裁决与已有待办的关系。

    返回 {"action","target","reason"[,"error"][,"gate"]}。调用方（schedule.sync_tasks）
    只在 action≠new 时改道；任何异常都在内部消化成 arm_a/new，绝不向外抛。
    """
    if not model_available(settings):
        return {"action": "new", "target": None, "reason": "llm disabled"}
    try:
        prior = store.list_open_tasks(limit=800)
    except Exception:  # noqa: BLE001 - 检索失败不值得中断推送
        LOGGER.warning("待办裁决检索失败，本条按新事项处理", exc_info=True)
        return {"action": "new", "target": None, "reason": "retrieve failed"}
    stamp = (now or dt.datetime.now()).replace(microsecond=0).isoformat(timespec="seconds")
    state: _State = {
        "prior": prior, "item": item, "now": stamp,
        "settings": settings, "budget": float(model_budget),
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
    source_text: str = "",
) -> int | None:
    """把裁决落到待办库。返回受影响的 task_id；None 表示调用方照旧 upsert。

    - merge：新条先 upsert 再标 duplicate（store 原语会把 groups 并进目标），
      返回目标 id；新条自身被 dismissed，不会出现在开放列表。
    - update / dismiss：记录待确认的版本及原文，保留原待办。
    - new：返回 None，调用方照旧。
    """
    action = str(verdict.get("action") or "new")
    target = verdict.get("target")
    if action == "new" or target is None:
        return None
    tid = int(target)
    if action == "merge":
        new_id = store.upsert_task(task_key=task_key, **upsert_kwargs)
        if new_id and new_id != tid:
            store.apply_task_correction(new_id, "duplicate", value=str(tid))
        return tid
    if action in {"update", "dismiss"}:
        return task_changes.queue_change(
            store, task_id=tid, source_key=task_key, action=action, incoming=upsert_kwargs,
            source_text=source_text, reason=str(verdict.get("reason") or ""),
        )
    return None
