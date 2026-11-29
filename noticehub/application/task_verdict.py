"""待办裁决：新通知与已有待办的关系判定（merge / update / dismiss / new）。

语义来源 FW-02（主线 `noticehub/application/task_verdict.py` 是参照样本，不是天花板）。
本条为本线实现，研究级改造点集中在 `lg_pipeline.py`（检查点续跑、并行分支、
流式对接现成 `_SayStream`），本模块只保证六条语义一条不丢：

1. 真正的 StateGraph：retrieve → decide → guard → END（不是关键词 if-else）。
2. 任何失败都在层内消化到规则臂（`similar_text ≥ 0.88 → merge`，否则 new），
   绝不上抛、绝不卡同步主流程；单次裁决硬上限 20 秒，整批再受一个绝对截止时刻
   （`deadline`，monotonic 口径）约束：检索与图内每一步都按剩余时间算，过了截止直接走规则臂。
3. LLM 出口 `max_retries=0`，`openai.APIStatusError → LLMRequestError(status=code)`，
   连接/超时 → `status=0`；401 不重试（`noticehub.retry.llm_should_retry` 说了算）。
4. update 铁律：以目标行现值为底，只覆盖 summary + deadline，其余字段一律保留。
5. dismiss 之后不给 item 挂已取消条目的 task_id（主线 F2，这里直接做对）。
6. 每条失败路径都有锁行为的用例（见 `tests/test_task_verdict.py`）。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
import unicodedata
from typing import Any, TypedDict

import qq_digest
from noticehub.application.lc_exit import chat_completion_lc, parse_structured, verdict_schema
from noticehub.retry import LLMRequestError  # noqa: F401 - 便于调用方按类型判定

LOGGER = logging.getLogger(__name__)

# 单次裁决的硬上限（秒）：模型再慢也不许把同步流程拖过这个数。
MAX_DECISION_SECONDS = 20.0
# 一次 sync 的总预算（秒）：sync_tasks 开头换算成绝对截止时刻往下传（见 schedule.py），
# 不再事后按耗时扣减——否则检索耗时与超时溢出都能把这 45 秒吃穿。
SYNC_BUDGET_SECONDS = 45.0


def _seconds_left(deadline: float | None, budget: float) -> float:
    """剩余秒数：给了绝对 deadline（time.monotonic() 口径）就以它实时算，否则退回裸 budget。"""
    if deadline is not None:
        return max(0.0, float(deadline) - time.monotonic())
    return max(0.0, float(budget))

# update 时**不许**被新通知覆盖的字段：以目标行现值为底原样回写。
PRESERVED_FIELDS = (
    "audience",
    "condition",
    "details",
    "action",
    "category",
    "importance",
    "groups",
    "sender",
    "evidence",
    "digest_id",
    "status",
    "confidence",
    "source",
    "classification_reason",
)

ACTIONS = ("merge", "update", "dismiss", "new")

# 事件类型词表：merge 时双方都命中且交集为空 → 不是同一件事（g_type）。
_EVENT_WORDS = (
    "讲座", "晚会", "电影", "放映", "班会", "体测", "体检", "比赛", "报名",
    "上课", "集合", "取快递", "领文化衫", "作业", "申请表", "实习证明",
    "马拉松", "考试", "答辩", "运动会", "招新", "面试", "培训", "会议",
    "典礼", "选课", "缴费",
)
_TIME_RE = re.compile(
    r"周[一二三四五六日天]|明天|明早|今晚|后天|大后天|\d{1,2}[点时]|\d{1,2}月\d{1,2}日?"
    r"|[上下]午|晚上|中午"
)
_VERDICT_SCHEMA = verdict_schema(
    "task_verdict",
    {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "target_id": {"type": ["integer", "null"]},
            "reason": {"type": "string"},
        },
        "required": ["action", "target_id", "reason"],
        "additionalProperties": False,
    },
)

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


def event_words(text: str) -> set[str]:
    return {word for word in _EVENT_WORDS if word in text}


def time_words(text: str) -> set[str]:
    return set(_TIME_RE.findall(text))


def _plain(value: Any) -> str:
    """判「是不是同一条」用的最小归一化：全半角统一 + 去掉所有空白 + 去掉句末标点。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return "".join(text.split()).rstrip("。．.！!；;，,")


def arm_a(prior: list[dict[str, Any]], item: dict[str, Any]) -> dict[str, Any]:
    """规则臂（降级臂）：纯文本相似度，`similar_text ≥ 0.88 → merge`，否则 new。"""
    text = str(item.get("summary") or "")
    for task in prior:
        if qq_digest.similar_text(text, str(task.get("summary") or "")):
            return {"action": "merge", "target": int(task["id"]), "reason": "arm_a similar"}
    return {"action": "new", "target": None, "reason": "arm_a no match"}


def guard(
    verdict: dict[str, Any], prior: list[dict[str, Any]], item: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """确定性护栏：三闸只收紧非 new，绝不把 new 改成别的。返回 (修正后 verdict, gate)。"""
    action = str(verdict.get("action") or "new")
    if action not in ACTIONS:
        return {"action": "new", "target": None, "reason": "guard: bad action %r" % action}, "g_target"
    if action == "new":
        return verdict, ""
    by_id = {int(task["id"]): task for task in prior}
    target = verdict.get("target")
    task_id = int(target) if target is not None else 0
    if task_id not in by_id:
        return (
            {"action": "new", "target": None, "reason": "guard: target missing"},
            "g_target",
        )
    summary = str(item.get("summary") or "")
    if action == "merge":
        left = event_words(summary)
        right = event_words(str(by_id[task_id].get("summary") or ""))
        if left and right and not (left & right):
            return (
                {
                    "action": "new",
                    "target": None,
                    "reason": "guard: event-type mismatch %s vs %s"
                    % (sorted(left), sorted(right)),
                },
                "g_type",
            )
    if action in {"update", "dismiss"}:
        times = time_words(summary)
        hits = []
        for task in prior:
            other = str(task.get("summary") or "")
            if qq_digest.similar_text(summary, other, threshold=0.5) or (
                times & time_words(other)
            ):
                hits.append(int(task["id"]))
        if len(hits) >= 2:
            return (
                {"action": "new", "target": None, "reason": "guard: ambiguous candidates %s" % hits},
                "g_ambig",
            )
    return verdict, ""


class _State(TypedDict, total=False):
    prior: list[dict[str, Any]]
    item: dict[str, Any]
    now: str
    settings: Any
    budget: float
    deadline: float
    verdict: dict[str, Any]
    error: str
    cache: Any


def _retrieve(state: _State) -> _State:
    prior = state.get("prior") or []
    item = state.get("item") or {}
    if not isinstance(prior, list) or not isinstance(item, dict):
        raise ValueError("retrieve: bad shapes")
    return {"prior": prior, "item": item}


def _decide(state: _State) -> _State:
    prior = state["prior"]
    item = state["item"]
    if not prior:
        return {"verdict": {"action": "new", "target": None, "reason": "empty prior"}}
    # 剩余时间在节点里实时算（deadline 优先）：检索慢掉的秒数也扣在这一步上。
    budget = _seconds_left(state.get("deadline") or None, float(state.get("budget") or 0.0))
    if budget <= 0:
        # 预算耗尽 → 规则臂（similar_text 认得住的照样 merge），不白等一次模型。
        verdict = arm_a(prior, item)
        verdict["reason"] = "budget exhausted"
        return {"verdict": verdict}
    # 规则优先：只有「逐字相同（去掉空白与句末标点）」才免模型——那类模型反而常答 new；
    # 差一个字（例如多出「取消」）就走模型，免得把取消当成合并。
    text = _plain(item.get("summary"))
    same = [task for task in prior if _plain(task.get("summary")) == text]
    if text and len(same) == 1:
        return {
            "verdict": {
                "action": "merge",
                "target": int(same[0]["id"]),
                "reason": "rule: identical summary",
            }
        }
    ids = {int(task["id"]) for task in prior}
    slim = [
        {
            "id": int(task["id"]),
            "summary": str(task.get("summary") or ""),
            "deadline": str(task.get("deadline") or ""),
            "groups": task.get("groups") or [],
        }
        for task in prior
    ]
    messages = [
        {"role": "system", "content": "只输出符合 schema 的 JSON。"},
        {
            "role": "user",
            "content": _PROMPT.format(
                now=state.get("now") or "",
                prior=json.dumps(slim, ensure_ascii=False),
                summary=str(item.get("summary") or ""),
                deadline=str(item.get("deadline") or "") or "（未给出）",
            ),
        },
    ]
    try:
        raw = chat_completion_lc(
            state["settings"],
            messages,
            timeout=min(MAX_DECISION_SECONDS, budget),
            deadline=state.get("deadline") or None,
            max_tokens=300,
            response_format=_VERDICT_SCHEMA,
            temperature=0.1,
            cache=state.get("cache"),
        )
        data = parse_structured(raw)
        action = str(data.get("action") or "")
        if action not in ACTIONS:
            raise ValueError("bad action %r" % action)
        raw_target = data.get("target_id")
        if action == "new":
            target = None
        else:
            if raw_target is None or int(raw_target) not in ids:
                raise ValueError("target %r not in prior" % raw_target)
            target = int(raw_target)
        return {
            "verdict": {
                "action": action,
                "target": target,
                "reason": str(data.get("reason") or ""),
            }
        }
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


def graph() -> Any:
    """编译一次，复用。缺 langgraph 时抛 ImportError，由 decide_verdict 兜住。"""
    global _GRAPH
    if _GRAPH is None:
        from langgraph.graph import END, StateGraph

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
    """LLM 关闭、或 auto/openai 后端没有 key → 整层跳过（与产品线同口径）。"""
    if not bool(getattr(settings, "llm_enabled", False)):
        return False
    if callable(getattr(settings, "llm_active", None)):
        try:
            return bool(settings.llm_active())
        except Exception:  # noqa: BLE001 - 属性算不出来就当不可用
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
    cache: Any = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """对一条即将 upsert 的通知裁决。返回 action/target/reason（可能带 error/gate）。

    `deadline` 是整批的绝对截止时刻（time.monotonic() 口径）：给了就以它为准，
    `model_budget` 只当「没有 deadline 时的剩余秒数」用。计时从检索之前开始，
    所以返回的 elapsed 覆盖检索本身；检索就吃穿预算时不再进图，直接走规则臂。

    绝不向外抛：所有异常都变成 arm_a 的结果。
    """
    started = time.monotonic()
    prior = _safe_prior(store)
    if not model_available(settings):
        rule = arm_a(prior, item)
        rule["reason"] = "llm disabled"
        rule["elapsed"] = round(time.monotonic() - started, 3)
        return rule
    remaining = _seconds_left(deadline, float(model_budget))
    if remaining <= 0:
        # 检索自己就把预算耗光了：连图都不进（图里再算也是 0），规则臂兜住条目。
        verdict = arm_a(prior, item)
        verdict["reason"] = "budget exhausted"
        verdict["elapsed"] = round(time.monotonic() - started, 3)
        return verdict
    stamp = (now or dt.datetime.now()).replace(microsecond=0).isoformat(timespec="seconds")
    state: _State = {
        "prior": prior,
        "item": item,
        "now": stamp,
        "settings": settings,
        "budget": remaining,
        "deadline": float(deadline or 0.0),
        "cache": cache,
    }
    try:
        result = graph().invoke(state)
        verdict = dict(result.get("verdict") or {})
        if not verdict:
            verdict = {"action": "new", "target": None, "reason": "no verdict"}
    except Exception as error:  # noqa: BLE001 - 缺包/图执行失败 → arm_a
        LOGGER.warning("待办裁决图不可用，降级文本相似度: %s", error)
        verdict = arm_a(prior, item)
        verdict["reason"] = "degraded: %s" % str(error)[:120]
        verdict["error"] = str(error)[:200]
    verdict["elapsed"] = round(time.monotonic() - started, 3)
    return verdict


def _safe_prior(store: Any) -> list[dict[str, Any]]:
    try:
        return list(store.list_open_tasks(limit=800))
    except Exception:  # noqa: BLE001 - 检索失败不值得中断推送
        LOGGER.warning("待办裁决检索失败，按无候选处理", exc_info=True)
        return []


def apply_verdict(
    store: Any,
    verdict: dict[str, Any],
    *,
    task_key: str,
    upsert_kwargs: dict[str, Any],
) -> dict[str, Any]:
    """把裁决落到待办库。

    返回 {"action","target","task_id","created"}：
    - new      → task_id=None（调用方照旧 upsert），created=False；
    - merge    → 先 upsert 新条再标 duplicate（store 原语把 groups 并进目标），
                 task_id=目标 id、created=True（新条片刻存在后被判重，不在开放列表）；
    - update   → 只改目标的 summary+deadline，task_id=目标 id、created=False；
    - dismiss  → 目标被取消，**task_id=None**（不给 item 挂已取消条目的 id）。
    """
    action = str(verdict.get("action") or "new")
    target = verdict.get("target")
    reason = str(verdict.get("reason") or "")
    if action == "new" or target is None:
        return {"action": "new", "target": None, "task_id": None, "created": False}
    task_id = int(target)
    if action == "merge":
        payload = dict(upsert_kwargs)
        payload["task_key"] = task_key  # 调用方的 key 为准，kwargs 里那份是建条用的
        new_id = store.upsert_task(**payload)
        if new_id and new_id != task_id:
            store.apply_task_correction(new_id, "duplicate", value=str(task_id))
        return {"action": "merge", "target": task_id, "task_id": task_id, "created": bool(new_id)}
    if action == "update":
        row = store.get_task(task_id)
        if row is None:
            return {"action": "new", "target": None, "task_id": None, "created": False}
        # 铁律：以目标行现值为底，只覆盖 summary + deadline。
        merged = {field: row.get(field) for field in PRESERVED_FIELDS}
        merged["summary"] = str(upsert_kwargs.get("summary") or "") or str(row.get("summary") or "")
        merged["deadline"] = str(upsert_kwargs.get("deadline") or "") or str(row.get("deadline") or "")
        store.upsert_task(task_key=str(row.get("task_key") or task_key), **merged)
        return {"action": "update", "target": task_id, "task_id": task_id, "created": False}
    if action == "dismiss":
        store.apply_task_action(
            task_id, "dismiss", detail=reason or "自动裁决：通知取消"
        )
        return {"action": "dismiss", "target": task_id, "task_id": None, "created": False}
    return {"action": "new", "target": None, "task_id": None, "created": False}
