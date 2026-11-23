"""待办页长对话。钥匙留在服务端，模型只能走待办用例。"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from noticehub.application.agent_brief import agent_brief, agent_shell_enabled
from noticehub.application.agent_plan import save_here, today_plan
from noticehub.application.campus import load_pois, match_place
from noticehub.application.route_tools import plan_route, poi_near
from noticehub.application.tasks import (
    apply_task_action,
    correct_task,
    create_task,
    rename_task,
    set_task_place_hint,
    set_task_pinned,
    set_task_urgent,
)
from noticehub.application import trips
from noticehub.application.trips import WALK_M_PER_MIN
from noticehub.domain.time import parse_iso
from noticehub.doctor import sanitize
from noticehub.timeutil import now_local

AGENT_CHAT_PATH = "/api/agent/chat"
AGENT_CHAT_STREAM_PATH = "/api/agent/chat/stream"
LOGGER = logging.getLogger(__name__)
# 模型通道失败时对用户说的话：厂商原文（HTTP 401、Incorrect API key、帮助链接）只进日志。
_DOWN_WRITE = "模型这边连不上，我先按看到的记："
_DOWN_READ = "模型这边连不上，我先按本地的数说："
_DOWN_DONE = "模型这边连不上，这一轮已经做完了："
_LOCAL_STEP = "模型没连上，改用本地兜底"
_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_HISTORY = 12
_ROUNDS = 2
_CALL_TIMEOUT = 25

_SYSTEM = (
    "你是待办助手。用中文短句回答。"
    "群里整理出来的和用户自己说的事，都在下面这一张待办表里，都能增、查、改、删。"
    "不要说只管群待办，也不要说不在范围内。"
    "不能管安装、设置、托管或更新。"
    "要调用工具时，回复正文只能是一个 JSON，不要加别的字："
    '{"say":"给用户看的一句","calls":[{"name":"day_plan"}]}。'
    "查已有待办时 calls 用空数组，在 say 里直接回答。"
    "用户说出一件要做的事、对不上已有标题时，必须 create，不要只说记下了。"
    "name 只能是 act、create、rename、pin、urgent、reschedule、clear_finished、plan_route、poi_near、day_plan、here、set_place。"
    "用户说自己在哪栋楼时（「我在图书馆」「现在在立德楼」）调用 here，place 写楼名；起点从此按这栋楼算，不用问第二遍。"
    "用户说某件事在哪栋楼时（「第 3 件在三食堂」「那个取快递的放菜鸟驿站」）调用 set_place，带 place（楼名）和 task_id 或 title；地点不进 summary，能不能排进行程靠的是 place。"
    "用户问路线、却没说自己在哪时，先问一句「你现在在哪栋楼」，别拿课表的地点当他在的地方。"
    "问路线、距离、顺路时也必须回复上述 JSON，先调用工具，不能自行编造里程或节省距离。"
    "问今天怎么安排、先办哪件、顺不顺路、要不要跑两趟时，先调用 day_plan，再回答。"
    "day_plan 的 date 可选，写 YYYY-MM-DD；用户说哪天就传哪天（「明天」「后天」「周三」这类原话直接放进 date），没说才留空按今天，不许把「明天」当成今天。读取那天的课表、已有待办和常做的事；返回的站序、时刻、米数就是能说的数，不许另算。"
    "day_plan 的 part 可选，用户说「上午」「下午」「晚上」就传这个词（也收 08:00 这种时刻）；说了时段就必须传，不许按早上排完在回答里道歉。"
    "用户只是问行程、没让新建待办时，不要调用 create。"
    "这一轮改动过任何待办（新建、改期、删除、置顶等），不要在回复里报行程数字；要报就先全部改完，再调一次 day_plan，只用它的新返回值。没改任何待办时，可以直接用 day_plan 的结果。"
    "plan_route 用 points（楼名或 POI 编号数组），可选 start；未填 start 时固定首点起步，不返回起点。"
    "poi_near 用 place（楼名或 POI 编号）和 radius_m（非负米数），返回附近地点及已有未完待办。"
    "要加上附近第三件事时，可先 poi_near 找待办，再 plan_route 比较顺序。"
    f"两者都只算坐标直线估算，{WALK_M_PER_MIN:g} 米/分钟；附近不代表不绕路，不保证营业、截止时间或可办理。"
    "工具失败时如实说明并让用户核对参数；这些工具不增改待办。"
    "create 必须带 summary，空 summary 是错误，不许发送；summary 和 deadline 一起给。deadline 用 YYYY-MM-DDTHH:MM；上午没有钟点用 09:00，下午用 15:00，晚上用 20:00，只说某天用 23:59；没有日期就不要填 deadline。"
    "rename 改标题，带 task_id 和 summary。reschedule 改截止时间，带 task_id 和 deadline。"
    "summary 保留用户原话里的地点和钟点，不要自己缩写——能不能排进行程，靠的就是这几个字。"
    "act 的 action 只能是 confirm、dismiss、done、reopen、snooze、delete。"
    "来源是群、状态还是 open 的，用户说删，用 dismiss，不要 delete。"
    "delete 和 clear_finished 第一次不要带 confirm。等用户同意后，下一句再对同一个操作带 confirm true。"
    "对不上唯一一条时不要调用，在 say 里问是哪一条。"
    "rename 的新标题必须是用户说过的字；自己编的标题会被拒，用户没说改名就不要 rename。"
    "用户只是问今天怎么走、哪一趟去哪，自己没说换地方时直接调 day_plan，不要调 here。"
    "算钱、查知识、闲聊这类不是待办的事，say 里说做不了就够了，不要 create 一件假装记下的待办。"
    "create 的 summary 只能用用户这句话里有的字，凭空编的会被拒。"
    "用户说的是「这个表」「那份材料」这种代词、你又不知道是哪份时，先问一句是哪份，别自己起名字。"
    "没写进表就不要说已经记下、已经记、已经改好——工具没返回成功就一个字都不能说成功。"
)
_RETRY = (
    "上一句没有调用。用户说的事，不管是不是群里来的，都要写进同一张待办表。"
    "请只回复 JSON。要新增就用 create，summary 必须写、不能为空，deadline 用 YYYY-MM-DDTHH:MM；缺字段就是错。"
    "上午没有钟点用 09:00，下午用 15:00，晚上用 20:00。不要拒绝，不要说记下了。"
)
_MISSED = ("只管群", "不在我的待办", "不在待办范围", "记下了", "记下来了", "已记下", "已记录", "帮你记")
_PLAN = ("要去", "要见", "记得", "提醒我", "帮我记", "帮我加", "新建", "加一条", "记一下", "记上")
# 句尾已经收过尾的字符；再接一句时不再补句号，否则就是「？。」。
_TERMINATORS = "。！？!?…"
# 会改数据的那几个工具：只有它们没落库时，模型的句子才作废、改用工具结果或失败说明。
# day_plan / plan_route / poi_near 是只读查询，它们算出来的答案就是答案，不许被一行 detail 顶掉。
_WRITE_TOOLS = frozenset({
    "act", "create", "rename", "pin", "urgent", "reschedule", "clear_finished", "set_place",
})


def optional_get(path: str) -> tuple[str, bool] | None:
    if path == AGENT_CHAT_PATH and agent_shell_enabled():
        return ("_route_get_api_agent_chat", False)
    return None


def optional_post(path: str) -> tuple[str, bool] | None:
    if path == AGENT_CHAT_PATH and agent_shell_enabled():
        return ("_route_post_api_agent_chat", False)
    if path == AGENT_CHAT_STREAM_PATH and agent_shell_enabled():
        return ("_route_post_api_agent_chat_stream", False)
    return None


def chat_ready(settings: Any) -> bool:
    """有钥匙，或明确用本机 Ollama，才把这句话交给模型。"""
    if not getattr(settings, "llm_enabled", False):
        return False
    backend = str(getattr(settings, "llm_backend", "") or "").strip().lower()
    if backend == "ollama":
        return True
    return bool(getattr(settings, "dashscope_api_key", ""))


def normalize_text(text: Any) -> str:
    """这一句话的规范形与长度校验。

    流式接口要在**开流之前**就能回 400，所以这段单独放出来给它用，别在路由里抄一遍。
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        raise ValueError("请先写一句话")
    if len(raw) > 500:
        raise ValueError("一句话请控制在 500 字以内")
    return raw


def chat_turn(
    store: Any,
    settings: Any,
    session_id: str,
    text: str,
    *,
    poster: Callable[[list[dict[str, str]]], str] | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
    on_delta: Callable[[str], None] | None = None,
    on_think: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    raw = normalize_text(text)
    sid = _session_id(session_id)
    silent = [False]

    def _emit(event: dict[str, Any]) -> None:
        # 过程发不出去（客户端关了页面）只停止发事件；这一轮该落库的改动照常落库。
        if emit is None or silent[0]:
            return
        try:
            emit(event)
        except Exception:  # noqa: BLE001 - 断开不该把执行到一半的一轮对话打断
            silent[0] = True

    _emit({"type": "start", "session_id": sid})
    if not chat_ready(settings):
        with _LOCK:
            session = _SESSIONS.setdefault(sid, {"history": [], "pending": ""})
            history = list(session["history"])
        # 过程在 _no_model_turn 里生成一条发一条；这里不再补发，否则同一步会出去两次。
        return _no_model_turn(store, settings, sid, raw, history, emit=_emit)
    with _LOCK:
        session = _SESSIONS.setdefault(sid, {"history": [], "pending": ""})
        history = list(session["history"])
        pending = str(session.get("pending") or "")
    messages = _messages(store, history, raw, pending)
    pois = load_pois(getattr(settings, "data_dir", None))
    messages[1]["content"] += "\n可用校园地点（编号、楼名、别名）：\n" + json.dumps(
        [{"id": p["id"], "name": p["name"], "aliases": p.get("aliases", [])} for p in pois], ensure_ascii=False,
    )
    rows = _snapshot_rows(store)
    trace: list[dict[str, Any]] = []

    def _add_step(step: dict[str, Any]) -> int:
        """trace 怎么追加，过程事件就怎么发：一处追加一处 emit，两边不许各写一套。

        返回这条在过程里的序号（前端按序号替换用；后端不再发 step_fix）。
        """
        trace.append(step)
        _emit({"type": "step", "step": step})
        return len(trace) - 1

    _add_step(
        {
            "kind": "read",
            "text": "读了 %d 件待办%s%s" % (
                len(rows),
                _lesson_note(settings, now_local()),
                "，和刚才 %d 轮对话" % (len(history) // 2) if history else "",
            ),
        }
    )
    changed = False
    write_missed = False
    say = ""
    content = ""
    had_calls = False
    post_tool_say = ""
    last_outcomes: list[dict[str, Any]] = []
    local = {"pending": pending, "kept": False}
    before_ids = {str(task.get("id")) for task in store.list_tasks()}
    gate = _prose_gate(on_delta) if on_delta else None

    def _default_send(batch: list[dict[str, str]]) -> str:
        if gate or on_think:
            if gate is not None:
                # 每一跳正文各算一份：上一跳的 say 已经收尾，这一跳得从头的 `{` 重新认。
                gate.reset()
            return _post(settings, batch, stream=True, on_delta=gate, on_think=on_think)
        return _post(settings, batch)

    send = poster or _default_send
    done: set[str] = set()
    degraded = False

    def _ask(batch: list[dict[str, str]]) -> str | None:
        try:
            return send(batch)
        except Exception as error:  # noqa: BLE001 - 模型通道任何失败都不许端给用户
            LOGGER.warning("对话模型不可用，改用本地兜底：%s", error)
            return None

    for _ in range(_ROUNDS):
        content = _ask(messages)
        if content is None:
            degraded = True
            break
        parsed = _parse(content)
        say = parsed["say"]
        if last_outcomes and say:
            post_tool_say = say
        if not parsed["calls"]:
            break
        had_calls = True
        calls = [call for call in parsed["calls"][:3] if _call_key(call) not in done]
        if not calls:
            # 模型把上一跳那件事又说了一遍：再执行一次就是重复建单、重复改期
            break
        done.update(_call_key(call) for call in calls)
        # 过程区这条只说「这一跳要干什么」。原来是直接抄这一跳的 say —— 同一句就被画两遍
        # （过程行一遍、气泡一遍），用户看到「再排明天下午明天下午从博雅居出发」。
        plan_at = _add_step({"kind": "plan", "text": _hop_label(calls)})
        last_outcomes = [
            _run_call(store, settings, local, call, allow_confirm=bool(pending), user_text=raw)
            for call in calls
        ]
        for call, outcome in zip(calls, last_outcomes):
            _add_step(_call_trace(call, outcome))
        _fix_plan_facts(trace, plan_at, _hop_label(calls, last_outcomes), _emit)
        changed = changed or any(item.get("changed") for item in last_outcomes)
        if any(str(call.get("name") or "") in _WRITE_TOOLS and not outcome.get("changed")
               for call, outcome in zip(calls, last_outcomes)):
            write_missed = True
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": "工具结果：" + json.dumps(last_outcomes, ensure_ascii=False)})
        say = say or _say_from(last_outcomes)
    else:
        # 保留读过工具结果后的回复；首跳执行前的计划句不作为结果。
        say = post_tool_say or _say_from(last_outcomes)
    if _should_retry(raw, say, changed, had_calls):
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": _RETRY})
        content = _ask(messages)
        if content is None:
            degraded = True
        else:
            parsed = _parse(content)
            say = parsed["say"]
            if parsed["calls"]:
                calls = [call for call in parsed["calls"][:3] if _call_key(call) not in done]
                if calls:
                    done.update(_call_key(call) for call in calls)
                    last_outcomes = [
                        _run_call(store, settings, local, call, allow_confirm=bool(pending), user_text=raw)
                        for call in calls
                    ]
                    for call, outcome in zip(calls, last_outcomes):
                        _add_step(_call_trace(call, outcome))
                    changed = changed or any(item.get("changed") for item in last_outcomes)
                    if any(str(call.get("name") or "") in _WRITE_TOOLS and not outcome.get("changed")
                           for call, outcome in zip(calls, last_outcomes)):
                        write_missed = True
                    say = say or _say_from(last_outcomes)
    if degraded:
        # 模型通道不通：走本地规则，真提的事真落库，查的事报本地数；厂商原文只进日志。
        outcome = _local_fallback(store, settings, raw, already_changed=changed, outcomes=last_outcomes)
        for step in outcome["trace"]:
            _add_step(step)
        say, changed = outcome["say"], outcome["changed"]
    else:
        if not say:
            detail_say = "" if post_tool_say else _say_from(last_outcomes)
            say = post_tool_say or detail_say or "没说上，再说一次。"
        if not changed and (write_missed or _missed_write(say)):
            # 事实规则只在这两种情况下顶替模型的句子：这一轮动过写类工具却没落库，
            # 或者一句话都没调工具却说「记下了」。只读查询（day_plan / plan_route / poi_near）
            # 跑完之后那句是它真算出来的答案，不许被一行 detail 盖掉——「顺路吗」那种
            # 长回答原来是整段被丢掉，只剩「排了今天的行程：2 趟、5 站、1094 米」。
            say = _say_from(last_outcomes) or "还没写进待办。直接说要记的标题和时间。"
            # 过程区那条不用跟着改：它写的是「这一跳要做什么」（记一条待办），
            # 气泡写的是结果（没记成），两者本来就不是一句话。
    if changed:
        created = [str(task.get("id")) for task in store.list_tasks() if str(task.get("id")) not in before_ids]
        if created:
            try:
                advice, step = _route_advice(store, settings, created)
            except Exception as error:  # noqa: BLE001 - 排程出错不该把这一轮对话弄挂
                LOGGER.warning("排程建议算不出来：%s", error)
            else:
                _add_step(step)
                say = _with_advice(say, advice)
    if pending and not local.get("kept") and not changed:
        local["pending"] = ""
    with _LOCK:
        kept = _SESSIONS.setdefault(sid, local)
        kept["history"] = (history + [{"role": "user", "content": raw}, {"role": "assistant", "content": say}])[-_HISTORY * 2 :]
        kept["pending"] = local.get("pending") or ""
    return {
        "ok": True,
        "fallback": degraded,
        "say": say,
        "changed": changed,
        "session_id": sid,
        "trace": trace,
    }


def _session_id(value: str) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isalnum())
    if 8 <= len(text) <= 40:
        return text
    import secrets

    return secrets.token_hex(16)


def _should_retry(text: str, say: str, changed: bool, had_calls: bool) -> bool:
    if changed or had_calls:
        return False
    if _missed_write(say):
        return True
    return any(piece in text for piece in _PLAN)


def _missed_write(say: str) -> bool:
    return any(piece in str(say or "") for piece in _MISSED)


def _messages(
    store: Any,
    history: list[dict[str, str]],
    text: str,
    pending: str,
    snapshot: str | None = None,
) -> list[dict[str, str]]:
    today = now_local()
    note = "今天是 %s 周%s。\n当前待办：\n%s" % (
        today.strftime("%Y-%m-%d"),
        "一二三四五六日"[today.weekday()],
        _snapshot(store) if snapshot is None else snapshot,
    )
    if pending:
        note += "\n有待确认、还没执行的操作：" + pending
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "system", "content": note},
        *history,
        {"role": "user", "content": text},
    ]


def _snapshot_rows(store: Any) -> list[dict[str, Any]]:
    rows = []
    for task in store.list_tasks():
        status = str(task.get("status") or "")
        if status in {"dismissed", "expired"}:
            continue
        rows.append(task)
    rows.sort(key=lambda task: (0 if str(task.get("status") or "") in {"open", "candidate"} else 1, int(task.get("id") or 0)))
    return rows


def _snapshot(store: Any) -> str:
    return _table(_snapshot_rows(store))


def _table(rows: list[dict[str, Any]]) -> str:
    lines = []
    for task in rows[:40]:
        status = str(task.get("status") or "")
        origin = "手动" if str(task.get("source") or "") == "manual" or str(task.get("task_key") or "").startswith("manual:") else "群"
        lines.append(
            "{id} {status} {origin} {deadline} {summary}".format(
                id=task.get("id"),
                status=status,
                origin=origin,
                deadline=str(task.get("deadline") or "无截止"),
                summary=str(task.get("summary") or "")[:80],
            )
        )
    return "\n".join(lines) if lines else "没有待办"


_NESTED_ARG_KEYS = ("args", "arguments")


def _call_args(call: dict[str, Any]) -> dict[str, Any]:
    """模型有时把参数多包一层：`{"name":"act","args":{"task_id":…,"action":…}}`。

    摊平一层：外层已有的键优先，只补里层缺的，不深挖（实测只见过一层）。放在 _parse
    出口做，因为同一条 call 还要过 _call_key 与 _call_trace——不摊平，扁平与嵌套会被
    去重键当成两件事各执行一遍（重复写库），折叠里也会多出一层 args。
    """
    wrapped = None
    for key in _NESTED_ARG_KEYS:
        value = call.get(key)
        if isinstance(value, dict):
            wrapped = value
            break
    if wrapped is None:
        return call
    flat = {k: v for k, v in call.items() if k not in _NESTED_ARG_KEYS}
    for key, value in wrapped.items():
        if str(key) != "name":
            flat.setdefault(str(key), value)
    return flat


def _parse(content: str) -> dict[str, Any]:
    text = str(content or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and "say" in payload:
            calls = payload.get("calls")
            return {
                "say": str(payload.get("say") or "").strip(),
                "calls": [_call_args(item) for item in calls if isinstance(item, dict)]
                if isinstance(calls, list) else [],
            }
    return {"say": text, "calls": []}


# 「明天」这类相对词由后端解析，不交给模型换算：查表加减天数而已，确定性的活不该赌模型；
# 模型只负责把听到的那句原话塞进 date。
_PLAN_DAY_WORDS = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2}
_PLAN_WEEKDAYS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}
# 「下午」这类时段同样是查表：起点时刻是排程的输入，不该让模型自己换算。
_PLAN_PARTS = {"上午": "08:00", "早上": "08:00", "下午": "13:30", "晚上": "18:30"}


def _plan_date(raw: Any) -> tuple[dt.date, str]:
    """day_plan 的 date：说出哪天就排哪天，认不出按今天并明说，绝不静默错天。"""
    today = now_local().date()
    text = str(raw or "").strip()
    if not text:
        return today, ""
    offset = _PLAN_DAY_WORDS.get(text)
    if offset is not None:
        return today + dt.timedelta(days=offset), ""
    if text.startswith(("周", "星期", "礼拜")):
        weekday = _PLAN_WEEKDAYS.get(text[-1])
        if weekday:
            # 「周一」说在周三就是下周一、说在周一就是当天：往后找最近的那一天。
            return today + dt.timedelta(days=(weekday - today.isoweekday()) % 7), ""
    try:
        return dt.date.fromisoformat(text), ""
    except ValueError:
        return today, "没认出「%s」是哪天，这一轮按今天算" % text


def _plan_part(raw: Any) -> tuple[str, str]:
    """day_plan 的 part：用户说「下午」就下午排，认不出就按整天并明说。

    返回 (起点 "HH:MM", 说给用户听的词)。上午/下午/晚上查表，`08:00` 这种直接时刻照收；
    认不出的不猜——按早上 08:00 排，并在 detail 里说清「没认出「X」，这一轮按上午算」。
    """
    text = str(raw or "").strip()
    if not text:
        return "", ""
    start = _PLAN_PARTS.get(text)
    if start:
        return start, text
    if len(text) == 5 and text[2] == ":" and text[:2].isdigit() and text[3:].isdigit():
        if 0 <= int(text[:2]) < 24 and 0 <= int(text[3:]) < 60:
            return text, text
    return "", "没认出「%s」是上午还是下午，这一轮按上午算" % text


def _plan_day_label(day: dt.date) -> str:
    """说给用户听的那一天：今天不加日期（跟原来的说法一致），其余说清是哪天。"""
    offset = (day - now_local().date()).days
    if offset == 0:
        return "今天"
    name = {1: "明天", 2: "后天"}.get(offset)
    return "%s（%s）" % (name, day.isoformat()) if name else day.isoformat()


def _run_call(
    store: Any,
    settings: Any,
    session: dict[str, Any],
    call: dict[str, Any],
    *,
    allow_confirm: bool,
    user_text: str = "",
) -> dict[str, Any]:
    name = str(call.get("name") or "")
    try:
        if name == "day_plan":
            day, note = _plan_date(call.get("date"))
            day_start, part = _plan_part(call.get("part"))
            result = today_plan(store, settings, date=day, day_start=day_start or None)
            counts = result["counts"]
            when = _plan_day_label(day)
            # 「下午」进到「排了明天下午的行程」里；直接给时刻的（13:30）挂在旁边说。
            slot = part if part in _PLAN_PARTS else ""
            detail = "排了%s%s的行程：%s 趟、%s 站、%s 米" % (
                when, slot, counts["trips"], counts["stops"], counts["distance_m"],
            )
            if not result["trips"]:
                detail += "；%s%s没有可排的行程，请查看未排事项和检查说明" % (when, slot)
            besides = []
            if day_start and day_start != trips.DAY_START:
                besides.append("%s 出发" % day_start)
            borrowed = (result.get("here") or {})
            if borrowed.get("borrowed_from") and borrowed.get("name"):
                # 起点是沿用最近标的：说出来，别让用户以为那天标过、也别让他再说一遍。
                besides.append("起点沿用你 %s 标的%s" % (
                    str(borrowed["borrowed_from"])[5:], borrowed["name"],
                ))
            if besides:
                detail += "（%s）" % "，".join(besides)
            overflow = result.get("overflow") or []
            if overflow:
                # 起点推后挤掉的事不许悄悄消失：一件一件点名，用户才知道下午排不下什么。
                detail += "；这几件排不进%s：%s" % (
                    slot or when, "、".join(str(item.get("title") or "") for item in overflow),
                )
            if note:
                detail += "；" + note
            if part.startswith("没认出"):
                # 认不出的时段不装成认得：照 08:00 排了，就得说清是按早上算的。
                detail += "；" + part
            return {"ok": True, "changed": False, "detail": detail, "result": result}
        if name == "here":
            place = str(call.get("place") or call.get("summary") or "").strip()
            if not place:
                # 实测踩过：用户明明说了「我在博雅居」，模型还是把 place 发成空的，
                # 工具认不出就报错，然后回头问用户在哪——用户刚说完。这句话里认得出就直接用。
                guess = match_place(user_text, load_pois(getattr(settings, "data_dir", None)))
                place = str((guess or {}).get("name") or "")
            result = save_here(settings, {"place": place})
            here = result["here"]
            plan = today_plan(store, settings)
            counts = plan["counts"]
            return {
                "ok": True,
                "changed": False,
                # 这里的数是今天重排之后的（today_plan 不带 date），必须写明是哪一天：
                # 实测踩过，用户问「明天」时这一行和紧跟的 day_plan 行并排看像两个矛盾的数。
                "detail": "起点改成「%s」（今天从这走：%s 趟、%s 站、%s 米）" % (
                    here["name"], counts["trips"], counts["stops"], counts["distance_m"],
                ),
                "result": plan,
            }
        if name == "set_place":
            task_id, error = _resolve_for_place(store, call)
            if error:
                return {"ok": False, "changed": False, "detail": error}
            pois = load_pois(getattr(settings, "data_dir", None))
            # 认不出地点时 set_task_place_hint 抛的那句原样交回去，别自己改写成成功。
            if "place" in call:
                target = call.get("place")
            else:
                target = call.get("summary") or ""
                if not str(target).strip():
                    # 模型漏带参数时不许把它读成「清空」：用户标过的地点会被悄悄抹掉。
                    return {
                        "ok": False,
                        "changed": False,
                        "detail": "没说在哪栋楼。要清掉地点，把 place 传空串；要新标，说清是哪栋楼。",
                    }
            set_task_place_hint(store, str(task_id), pois, target)
            plan = today_plan(store, settings)
            counts = plan["counts"]
            placed = next(
                (stop for trip in plan["trips"] for stop in trip["stops"] if str(stop.get("task_id")) == str(task_id)),
                None,
            )
            where = "，已排进今天：%s" % placed["place"] if placed else "，今天先排不进去"
            return {
                "ok": True,
                "changed": True,
                "detail": "「%s」的地点标成「%s」%s" % (
                    (store.get_task(int(task_id)) or {}).get("summary") or task_id,
                    call.get("place"), where,
                ),
                "result": plan,
            }
        if name in {"plan_route", "poi_near"}:
            pois = load_pois(getattr(settings, "data_dir", None))
            if name == "plan_route":
                result = plan_route(call.get("points"), call.get("start"), pois=pois)
                saving = ("和输入顺序一致，没有更顺的顺序" if result["saved_m"] == 0
                          else "比输入顺序少 %s 米" % result["saved_m"])
                detail = "%s；直线估算 %s 米，步行约 %s 分钟，%s" % (
                    "→".join(result["order"]), result["distance_m"], result["walk_minutes"], saving,
                )
            else:
                result = poi_near(call.get("place"), call.get("radius_m"), pois=pois, tasks=store.list_tasks())
                detail = "%s周围 %g 米直线半径内有 %d 个地点、%d 件未完待办" % (
                    result["place"], result["radius_m"], len(result["places"]), len(result["tasks"]),
                )
            return {"ok": True, "changed": False, "detail": detail, "result": result}
        if name == "create":
            session["pending"] = ""
            # 模型偶尔发裸 {"name":"create"}：摘要本来就该保留用户原话，空的时候退回原话当标题，
            # 否则会抛「请填写待办内容」，什么都没建，界面却已经说了「已记」。
            summary = str(call.get("summary") or "").strip() or str(user_text or "").strip()
            # 实测踩过：用户只说了「嗯」，模型拿上一轮的班费问题建了一件待办。新建只许照着
            # 用户这一句建：连两个字都对不上就是它自己编的，一个字都不写库。用字面重合而不是
            # 连续两字，是因为「把这个表交了」→「提交表格」这种换词说法是正常的。
            if summary and len(set("".join(summary.split())) & set("".join(str(user_text or "").split()))) < 2:
                return {
                    "ok": False,
                    "changed": False,
                    "detail": "没记：这句话里没有要办的那件事的名字，说的是哪一件？说清我再记。",
                }
            result = create_task(store, summary, _coerce_deadline(call.get("deadline")))
            return {"ok": True, "changed": True, "id": result.get("task_id"), "detail": "已新建「%s」" % result.get("summary")}
        if name == "rename":
            summary = str(call.get("summary") or "")
            # 实测踩过：让用户「算这个月的班费」，模型把「算这个月的班费」改名成「交班会材料」——
            # 用户那句话里根本没有这个新标题，是模型自己编的。改名只许照着用户的话改，编的一个字都不写库。
            if not _title_from_user(summary, user_text):
                return {
                    "ok": False,
                    "changed": False,
                    "detail": "没改成：这句话里没有「%s」，怕改错一件。想改成什么，说一遍我再改。" % (
                        summary or "（空标题）",
                    ),
                }
            task_id, error = _resolve(store, call.get("task_id"), reopen=False, user_text=user_text)
            if error:
                return {"ok": False, "changed": False, "detail": error}
            session["pending"] = ""
            result = rename_task(store, int(task_id), str(call.get("summary") or ""))
            if not result.get("ok"):
                # 走到这里只有一个原因：这个 id 的行不在了（空标题/超长在上面就抛了）。
                return {"ok": False, "changed": False, "detail": _GONE_HINT}
            return {"ok": True, "changed": True, "detail": "标题已改为「%s」" % result.get("summary")}
        if name == "clear_finished":
            return _confirm(session, "clear_finished", "", bool(call.get("confirm") is True and allow_confirm), lambda: _clear(store))
        if name in {"act", "pin", "urgent", "reschedule"}:
            task_id, error = _resolve(
                store, call.get("task_id"), reopen=str(call.get("action") or "") == "reopen",
                user_text=user_text,
            )
            if error:
                return {"ok": False, "changed": False, "detail": error}
            if name == "pin":
                session["pending"] = ""
                set_task_pinned(store, str(task_id), bool(call.get("pinned")))
                return {"ok": True, "changed": True, "detail": "置顶已改"}
            if name == "urgent":
                session["pending"] = ""
                urgent = call.get("urgent")
                set_task_urgent(store, str(task_id), urgent if isinstance(urgent, bool) else None)
                return {"ok": True, "changed": True, "detail": "紧急已改"}
            if name == "reschedule":
                session["pending"] = ""
                # 说「改到明天」却没给出能读懂的时间，就不能往下走：空值在 Store 里等于
                # 「清空截止」，既可能是空写（原本就空）也可能是把真截止抹掉，两种都不是用户说的。
                deadline = _coerce_deadline(call.get("deadline"))
                if parse_iso(deadline) is None:
                    return {
                        "ok": False,
                        "changed": False,
                        "detail": "没改成：没说准改到什么时候。说「明天下午三点」这种再试一次。",
                    }
                # correct_task 的 ok 是「库里真改了没」：改成跟原来一样，它回 False，
                # 这时候再说「已改期」就是假成功，屏幕上什么都没变。
                # 标题在写库之前取：过程和气泡上要看得出改的是哪一件，不许只写「已改期」。
                task = store.get_task(int(task_id)) or {}
                done = correct_task(store, int(task_id), "deadline", deadline)
                if not done.get("ok"):
                    return {
                        "ok": False,
                        "changed": False,
                        "detail": "没改成：跟原来一样，不用改。",
                    }
                summary = " ".join(str(task.get("summary") or "").split())
                return {
                    "ok": True,
                    "changed": True,
                    "detail": "已改期「%s」" % summary if summary else "已改期",
                }
            action = str(call.get("action") or "")
            if action == "delete":
                task = store.get_task(int(task_id)) or {}
                manual = str(task.get("task_key") or "").startswith("manual:")
                if str(task.get("status") or "") == "open" and not manual:
                    # 群消息抽出来的待开件不能真删：出处那条消息还在，删了下次抽取又会冒出来，
                    # 用户也看不出中间发生过什么。回绝等于把活推回给用户，改成替他按忽略办：
                    # 行留着、状态变已忽略、detail 说清是「删不了，我按忽略处理了」。
                    outcome = _act(store, settings, int(task_id), "dismiss")
                    if outcome.get("ok"):
                        outcome["detail"] = "%s（这件还开着，删不了，我按忽略处理了）" % (
                            outcome.get("detail") or "已忽略"
                        )
                    return outcome
                return _confirm(
                    session,
                    "delete",
                    str(task_id),
                    bool(call.get("confirm") is True and allow_confirm),
                    lambda: _act(store, settings, int(task_id), "delete"),
                )
            session["pending"] = ""
            return _act(store, settings, int(task_id), action)
    except ValueError as error:
        return {"ok": False, "changed": False, "detail": str(error)}
    return {"ok": False, "changed": False, "detail": "不能做这个"}


def _confirm(session: dict[str, Any], name: str, task_id: str, accepted: bool, run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    key = name + ":" + task_id
    if accepted and session.get("pending") == key:
        session["pending"] = ""
        session["kept"] = False
        return run()
    session["pending"] = key
    session["kept"] = True
    return {"ok": False, "changed": False, "detail": "还没执行。请用户确认后，再对同一操作带 confirm true。"}


def _clear(store: Any) -> dict[str, Any]:
    removed = store.clear_finished_tasks()
    return {"ok": True, "changed": True, "detail": "已清空 %s 条" % removed}


_ACT_LABELS = {
    "confirm": "已确认",
    "dismiss": "已忽略",
    "done": "已完成",
    "reopen": "已重开",
    "snooze": "已推迟",
    "delete": "已删除",
}

_STATUS_LABELS = {
    "candidate": "还在等确认",
    "open": "还开着",
    "done": "已经完成",
    "dismissed": "已经忽略",
    "expired": "已经过期",
}

_GONE_HINT = "没改成：这件待办不在了（可能刚被删掉或清空）。"


def _act_miss(action: str, task: dict[str, Any]) -> str:
    """没做成时把理由说清：是「本来就是这个状态、没动它」还是「真没做成」。

    Store 的 apply_task_action 只回 True/False，七个 False 出口（行不存在、delete 守卫、
    confirm/done/dismiss/snooze 的状态不够、reopen 没结束）压在一起就是三个字「没改成」，
    用户看不出发生了什么、下一步该干什么。这里按「旧状态 + 想做什么」翻成人话：
    状态本来就到位的那几种回「还开着/已经完成，没动它」，真做不成的才冠上「没改成：」。
    """
    if not task:
        return _GONE_HINT
    state = str(task.get("status") or "")
    state_label = _STATUS_LABELS.get(state) or "现在的状态"
    if action == "reopen":
        if state == "candidate":
            return "这件还没确认，不用重开，先「确认」它。"
        return "这件%s，不用重开。" % state_label
    if action == "done" and state == "done":
        return "这件已经完成，没动它。"
    if action == "dismiss" and state == "dismissed":
        return "这件已经忽略，没动它。"
    if action == "snooze" and state == "done":
        return "没改成：这件已经完成，没法再推迟。"
    if action == "delete":
        return "没改成：这件%s，删不了。" % state_label
    if state in {"done", "dismissed", "expired"}:
        return "没改成：这件%s，先「重新打开」再动它。" % state_label
    return "没改成：这件%s，这个动作没做成。" % state_label


def _act(store: Any, settings: Any, task_id: int, action: str) -> dict[str, Any]:
    # 这一行的 detail 会原样画进过程区，也可能当气泡：动作说中文、待办报标题。
    # 模型给的动作码（done/dismiss/…）和数据库 id 都不许露给用户——11-23 demo 上
    # 用户读到的是「已done 3」。
    label = _ACT_LABELS.get(str(action))
    if label is None:
        # 认不出的动作别把英文码回抛给用户（Store 会抛 unsupported action），说人话。
        return {"ok": False, "changed": False, "detail": "没改成：不认识这个动作，换成「标成完成」这种说法再来一次。"}
    # 标题在写库之前取：delete 是把整行删掉，写完再读就只剩「已删除」三个字，名字没了。
    # 同一份快照也拿来解释失败原因（旧状态），不再多读一次库。
    task = store.get_task(int(task_id)) or {}
    if action == "confirm" and str(task.get("status") or "") == "open":
        # Store 的 confirm 对 open 也回 True——它只是把 confirmed_at 重写一遍。照它的话说
        # 「已确认「还书」」就是拿「调用发出去了」当「做成了」：库里只多了个时间戳。
        # 这里干脆不写库，如实说没动它；待确认（candidate）的件照旧往下走。
        return {"ok": True, "changed": False, "detail": "这件已经在待办里了，没动它。"}
    result = apply_task_action(store, task_id, action, settings=settings)
    if not result.get("ok"):
        return {"ok": False, "changed": False, "detail": _act_miss(str(action), task)}
    summary = " ".join(str(task.get("summary") or "").split())
    detail = "%s「%s」" % (label, summary) if summary else label
    return {"ok": True, "changed": True, "detail": detail}


_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”", "‘": "’", "《": "》", '"': '"', "'": "'"}


def _strip_quotes(text: Any) -> str:
    """剥掉整串最外层成对的引号：`「交班会材料」` → `交班会材料`。

    成对才剥、只剥一层，标题里的书名号照留（《大学物理》实验报告 剥完仍是原名）。
    模型回传标题时常把用户话里的引号一起带上，拿整串去比标题一条都命不中。
    """
    value = str(text or "").strip()
    if len(value) < 2:
        return value
    close = _QUOTE_PAIRS.get(value[0])
    if close and value[-1] == close:
        value = value[1:-1].strip()
    return value


def _resolve(store: Any, raw: Any, *, reopen: bool, user_text: str = "") -> tuple[int | None, str]:
    text = _strip_quotes(raw)
    if text.isdigit():
        return int(text), ""
    if not text and user_text:
        # 实测踩过：模型把 task_id 漏成空串，用户明明说了「把还书那一件标成完成」。
        # 空参数不拿表里第一条去猜，只在用户这句话里恰好能定到一件时才认。
        named = [
            task for task in store.list_tasks()
            if str(task.get("status") or "") not in {"dismissed", "expired"}
            and (str(task.get("status") or "") != "done" or reopen)
            and _title_from_user(task.get("summary"), user_text)
        ]
        if len(named) == 1:
            return int(named[0]["id"]), ""
        if not named:
            return None, "没说要改哪一件，说标题里的几个字。"
        titles = "、".join(str(task.get("summary") or "") for task in named[:6])
        return None, "有好几件都沾边：%s。说清是哪一件。" % titles
    if not text:
        return None, "没说要改哪一件，说标题里的几个字。"
    hits = []
    for task in store.list_tasks():
        status = str(task.get("status") or "")
        if status in {"dismissed", "expired"}:
            continue
        if status == "done" and not reopen:
            continue
        if text and text in str(task.get("summary") or ""):
            hits.append(task)
    if len(hits) == 1:
        return int(hits[0]["id"]), ""
    if not hits:
        return None, "没有标题里含「%s」的待办" % text
    titles = "、".join(str(task.get("summary") or "") for task in hits[:6])
    return None, "有 %d 条：%s。再说全一点。" % (len(hits), titles)


def _title_from_user(title: str, user_text: str) -> bool:
    """新标题能不能在用户这句话里找到：连着的两个字一处都没有，就不是用户在改名，是模型编的。"""
    text = "".join(str(user_text or "").split())
    name = "".join(str(title or "").split())
    if not name:
        return False
    return any(name[i:i + 2] in text for i in range(max(1, len(name) - 1)))


def _resolve_for_place(store: Any, call: dict[str, Any]) -> tuple[int | None, str]:
    """set_place 定位待办：给了数字 id 就用它（已完成的不许标），否则按 title 在未完成任务里做包含匹配。

    匹配到 0 条或不止 1 条都不猜，明说给用户听，一个字都不写库。
    """
    task_id = call.get("task_id")
    text = str(task_id or "").strip()
    if text.isdigit():
        task = store.get_task(int(text))
        if not task or str(task.get("status") or "") in {"dismissed", "expired"}:
            return None, "没有编号 %s 这件待办" % text
        if str(task.get("status") or "") == "done":
            return None, "「%s」已经办完了，不用再标地点。" % str(task.get("summary") or text)
        return int(text), ""
    title = _strip_quotes(call.get("title"))
    if not title:
        return None, "说清是哪一件待办：给我编号，或者把标题说全一点。"
    hits = [
        task for task in store.list_tasks()
        if str(task.get("status") or "") not in {"dismissed", "expired", "done"}
        and title in str(task.get("summary") or "")
    ]
    if len(hits) == 1:
        return int(hits[0]["id"]), ""
    if not hits:
        return None, "没有标题里含「%s」的待办" % title
    titles = "、".join(str(task.get("summary") or "") for task in hits[:6])
    return None, "有好几件都叫「%s」：%s。说清是哪一件。" % (title, titles)


_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_HOUR = re.compile(r"([一二三四五六七八九十]{1,3})(?=\s*[点时：:])")


def _cn_to_int(text: str) -> int | None:
    """「四」「十一」「二十」这类中文数目。超出一百的不管，钟点用不到。"""
    if text in _CN_DIGITS:
        return _CN_DIGITS[text]
    if "十" not in text:
        return None
    left, _, right = text.partition("十")
    tens = _CN_DIGITS.get(left, 1) if left else 1
    ones = _CN_DIGITS.get(right, 0) if right else 0
    if (left and left not in _CN_DIGITS) or (right and right not in _CN_DIGITS):
        return None
    return tens * 10 + ones


def _coerce_deadline(raw: Any) -> str:
    """把「明天下午」「今天下午四点」这类说法换成时间；真看不懂的原样交回去。"""
    text = " ".join(str(raw or "").split())
    if not text or parse_iso(text) is not None:
        return text
    text = _CN_HOUR.sub(lambda m: str(_cn_to_int(m.group(1)) or ""), text)
    now = now_local()
    if "后天" in text:
        day = now + dt.timedelta(days=2)
    elif "明天" in text:
        day = now + dt.timedelta(days=1)
    elif "今天" in text:
        day = now
    else:
        day = now  # 只说「下午四点」就是今天，不用先回宿舍
    hour, minute = 23, 59
    after_noon = False
    if "上午" in text:
        hour, minute = 9, 0
    elif "中午" in text:
        hour, minute = 12, 0
    elif "下午" in text:
        hour, minute = 15, 0
        after_noon = True
    elif "晚上" in text or "傍晚" in text:
        hour, minute = 20, 0
        after_noon = True
    matched = re.search(r"(\d{1,2})\s*(?:[:：点时])\s*(\d{1,2})?", text)
    if matched:
        hour = int(matched.group(1))
        minute = int(matched.group(2) or 0)
        if not matched.group(2) and re.search(r"[点时]\s*半", text):
            minute = 30
        if after_noon and hour < 12:
            hour += 12
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return text
    elif day is now and "今天" not in text:
        # 没有钟点也没有日期：原样交回去，让调用方问清楚，别自己编一个时间。
        return text
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return text
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def _say_from(outcomes: list[dict[str, Any]]) -> str:
    details = [str(item.get("detail") or "") for item in outcomes if item.get("detail")]
    return "。".join(details)


def _asks_a_question(text: str) -> bool:
    return any(piece in text for piece in ("？", "?", "吗", "几件", "多少", "什么", "怎么", "哪", "几点"))


def _local_fallback(
    store: Any,
    settings: Any,
    raw: str,
    *,
    already_changed: bool,
    outcomes: list[dict[str, Any]],
) -> dict[str, Any]:
    """模型通道不通时的本地兜底：提事就真落一条待办，查事就报本地数出来的件数。

    复用现有本地能力：`_PLAN` 词判「是在交代一件事」，`create_task` 落库，
    `agent_brief` 数今天有几件。厂商原文一个字都不往外露。
    """
    step = {"kind": "fallback", "text": _LOCAL_STEP}
    if already_changed:
        return {"say": _DOWN_DONE + (_say_from(outcomes) or "改动已生效"), "changed": True, "trace": [step]}
    # 兜底时宁可多记一条（用户看得见、点得掉），也不假装回答；只有明显在问才走「数件数」。
    if any(piece in raw for piece in _PLAN) or not _asks_a_question(raw):
        deadline = _coerce_deadline(raw)
        call: dict[str, Any] = {"name": "create"}
        if parse_iso(deadline) is not None:
            call["deadline"] = deadline
        outcome = _run_call(store, settings, {}, call, allow_confirm=False, user_text=raw)
        step["detail"] = outcome.get("detail") or ""
        if outcome.get("changed"):
            return {"say": _DOWN_WRITE + str(outcome.get("detail") or ""), "changed": True, "trace": [step]}
        return {"say": _DOWN_WRITE.rstrip("：") + "这次没写进去：" + str(outcome.get("detail") or ""), "changed": False, "trace": [step]}
    brief = agent_brief(store.list_tasks(), now=now_local())
    step["detail"] = "今天 %s 件" % brief["count"]
    return {"say": _DOWN_READ + str(brief.get("sentence") or ""), "changed": False, "trace": [step]}


_RULE_STEP = "没有模型，这句按本地规则办的"
_RULE_DUNNO = "这句我按本地规则读不懂；放一把钥匙到 llm.key 我就能懂"
_WRITE_HEADS = ("记一件", "帮我记", "加一件", "记一下", "记上", "提醒我", "新建")
_QUERY_HINTS = ("还有哪些", "有哪些", "几件", "有没有", "什么事", "清单")


def _match_task(rows: list[dict[str, Any]], fragment: str) -> tuple[dict[str, Any] | None, str]:
    """本地规则只在能唯一定位时动手；对不上、对上好几条都交给用户说清。"""
    frag = " ".join(str(fragment or "").split())
    if not frag:
        return None, "没说清是哪一件，补上标题里的几个字"
    hits = [row for row in rows if frag in str(row.get("summary") or "")]
    if len(hits) == 1:
        return hits[0], ""
    if not hits:
        return None, "本地规则没找到「%s」这条" % frag
    return None, "本地规则对上 %d 条「%s」，说清是哪一件" % (len(hits), frag)


def _no_model_turn(
    store: Any,
    settings: Any,
    sid: str,
    raw: str,
    history: list[dict[str, str]],
    emit: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """没有模型（没钥匙、或关掉了）时的窄口径本地规则：只认查、提、改三类。

    trace 和 say 都自报「本地规则」，不许把这句算成模型的决定。
    这条路径自己造 trace 直接 return，不经过 chat_turn 后面那些追加点，所以过程事件得自己发。
    """
    trace: list[dict[str, Any]] = []

    def _add(step: dict[str, Any]) -> None:
        trace.append(step)
        if emit is not None:
            emit({"type": "step", "step": step})

    _add({"kind": "rule", "text": _RULE_STEP})
    local: dict[str, Any] = {"pending": "", "kept": True}
    rows = _snapshot_rows(store)
    say, changed = "", False
    resched = re.match(r"^把\s*(.+?)\s*(?:改到|改期到|挪到|推迟到)\s*(.+)$", raw)
    finished = re.match(r"^(?:把)?\s*(.+?)\s*(?:做完了|完成了|办完了)$", raw)
    head = next((item for item in _WRITE_HEADS if raw.startswith(item)), "")
    # 「立德楼附近有什么」「今天几趟路」这类问题不写库，但要真去调工具，别一句「读不懂」把人挡回去。
    near = re.match(r"^(.{2,12}?)(?:附近|周边|周围)(?:有(?:什么|啥|哪些)?|的(?:地点|地方))?[？?。!\s]*$", raw)
    trip_ask = any(word in raw for word in ("几趟", "行程", "怎么安排", "怎么走", "顺路", "路线"))
    if resched:
        task, error = _match_task(rows, resched.group(1))
        deadline = _coerce_deadline(resched.group(2))
        if task is None:
            say = error + "，这次没改。"
        elif parse_iso(deadline) is None:
            # 「下午四点」这种本地规则先换成 16:00；换不出来的问清楚，别把内部校验的话端给用户。
            say = "「%s」这个时间我没算出来，说个钟点，比如「今天 16:00」。" % resched.group(2)
        else:
            outcome = _run_call(
                store, settings, local,
                {"name": "reschedule", "task_id": task.get("id"), "deadline": deadline},
                allow_confirm=False, user_text=raw,
            )
            _add(_call_trace({"name": "reschedule"}, outcome))
            say, changed = str(outcome.get("detail") or ""), bool(outcome.get("changed"))
    elif finished:
        task, error = _match_task(rows, finished.group(1))
        if task is None:
            say = error + "，这次没动。"
        else:
            outcome = _run_call(
                store, settings, local,
                {"name": "act", "task_id": task.get("id"), "action": "done"},
                allow_confirm=False, user_text=raw,
            )
            _add(_call_trace({"name": "act"}, outcome))
            say, changed = str(outcome.get("detail") or ""), bool(outcome.get("changed"))
    elif head:
        title = raw[len(head):].lstrip("：:,， ")
        if len(title) < 2:
            # 「记一件事」这种剥完只剩一个字的，宁可整句当标题，也别建一条叫「事」的待办。
            title = raw
        deadline = _coerce_deadline(raw)
        call: dict[str, Any] = {"name": "create", "summary": title or raw}
        if parse_iso(deadline) is not None:
            call["deadline"] = deadline
        outcome = _run_call(store, settings, local, call, allow_confirm=False, user_text=raw)
        _add(_call_trace(call, outcome))
        say, changed = str(outcome.get("detail") or ""), bool(outcome.get("changed"))
        if changed:
            try:
                advice, step = _route_advice(store, settings, [str(outcome.get("id"))])
            except Exception as error:  # noqa: BLE001 - 排程出错不该把这一轮对话弄挂
                LOGGER.warning("排程建议算不出来：%s", error)
            else:
                _add(step)
                say = _with_advice(say, advice)
    elif near is not None:
        place = near.group(1).strip()
        outcome = _run_call(
            store, settings, local,
            {"name": "poi_near", "place": place, "radius_m": 500},
            allow_confirm=False, user_text=raw,
        )
        _add(_call_trace({"name": "poi_near"}, outcome))
        say = str(outcome.get("detail") or "")
        places = (outcome.get("result") or {}).get("places") or []
        if places:
            say += "。由近到远：" + "、".join(
                "%s %s 米" % (item.get("name"), item.get("distance_m")) for item in places[:3]
            )
    elif trip_ask:
        outcome = _run_call(store, settings, local, {"name": "day_plan"}, allow_confirm=False, user_text=raw)
        _add(_call_trace({"name": "day_plan"}, outcome))
        say = str(outcome.get("detail") or "")
        trips = (outcome.get("result") or {}).get("trips") or []
        if trips:
            stops = trips[0].get("stops") or []
            # 行程里的站点字段叫 place（页面那张卡也是这么读的），别拿 name 猜。
            say += "。头一趟 %s 出发：%s" % (
                (stops[0].get("arrive") if stops else "") or "",
                "→".join(str(item.get("place") or "") for item in stops),
            )
    elif any(hint in raw for hint in _QUERY_HINTS):
        open_rows = [row for row in rows if str(row.get("status") or "") in {"open", "candidate"}]
        nearest = min((row for row in open_rows if row.get("deadline")), key=lambda row: str(row.get("deadline")), default=None)
        say = "本地规则数出来：还有 %d 件没办" % len(open_rows)
        if nearest is not None:
            say += "，最近一件「%s」%s 截止" % (nearest.get("summary"), nearest.get("deadline"))
        elif open_rows:
            say += "，都没填截止时间"
        _add({"kind": "read", "text": "本地规则读了 %d 件待办" % len(rows)})
    if not say:
        say = _RULE_DUNNO
    with _LOCK:
        kept = _SESSIONS.setdefault(sid, local)
        kept["history"] = (history + [{"role": "user", "content": raw}, {"role": "assistant", "content": say}])[-_HISTORY * 2 :]
        kept["pending"] = ""
    return {"ok": True, "fallback": True, "say": say, "changed": changed, "session_id": sid, "trace": trace}


def _with_advice(say: str, advice: str) -> str:
    """把顺路那句接在后面：前一句已经收过尾了就不再补终止符，别拼出「？。」。"""
    if not say:
        return advice
    tail = say.rstrip()
    if tail and tail[-1] in _TERMINATORS:
        return tail + advice
    return tail + "。" + advice


def _route_advice(store: Any, settings: Any, created: list[str]) -> tuple[str, dict[str, Any]]:
    """建单后回一句顺不顺路。地点、时刻、米数都从 today_plan 的返回值里取，不另算。"""
    plan = today_plan(store, settings)
    for trip_index, trip in enumerate(plan.get("trips") or [], start=1):
        stops = trip.get("stops") or []
        for index, stop in enumerate(stops):
            if str(stop.get("task_id")) not in created:
                continue
            previous = stops[index - 1] if index else None
            if previous is not None:
                text = "已经排进今天第 %d 趟：接着%s走，%s 到%s。" % (
                    trip_index, previous.get("place"), stop.get("arrive"), stop.get("place"),
                )
            else:
                text = "已经排进今天第 %d 趟：%s 先到%s。" % (
                    trip_index, stop.get("arrive"), stop.get("place"),
                )
            step = {
                "kind": "plan",
                "text": "排程：排进第 %d 趟第 %d 站，%s 到（%s）" % (
                    trip_index, index + 1, stop.get("arrive"), stop.get("why") or "按顺路算",
                ),
            }
            return text, step
    for item in plan.get("unscheduled") or []:
        if str(item.get("task_id")) not in created:
            continue
        reason = str(item.get("reason") or "")
        if "没认出地点" in reason:
            text = "今天排不进去了：「%s」的地点不在校园地点表里。" % item.get("title")
        else:
            text = "今天排不进去了：「%s」%s。" % (item.get("title"), reason)
        return text, {"kind": "plan", "text": "排程：这件没排进今天（%s）" % (reason or "没有可排的地点")}
    return "今天排不进去了：这件没有可排的地点。", {"kind": "plan", "text": "排程：这件没进今天的行程"}


_HOP_LABELS = (
    ("day_plan", "排一下行程"),
    ("plan_route", "算一下顺路"),
    ("poi_near", "看附近有什么"),
    ("here", "记下你在哪"),
    ("set_place", "给待办标地点"),
    ("create", "记一条待办"),
    ("rename", "改个标题"),
    ("reschedule", "换个时间"),
    ("clear_finished", "清掉做完的"),
    ("pin", "调一下置顶"),
    ("urgent", "标一下紧急"),
    ("act", "改待办"),
)


_HOP_PARTS = {"08:00": "上午", "13:30": "下午", "18:30": "晚上"}


def _short_day(said: str) -> str:
    """过程行里的日子收窄成标签塞得下的写法：ISO 缩成 MM-DD，相对词与周X 原样，认不出的干脆不写。

    以前是拿 `[:12]` 硬截，只要模型多给一个字就会把词切一半（「排2026-11-24下的行程」）。
    """
    text = str(said or "").strip()
    if not text:
        return ""
    try:
        return dt.date.fromisoformat(text).strftime("%m-%d")
    except ValueError:
        pass
    if text in _PLAN_DAY_WORDS or text.startswith(("周", "星期", "礼拜")):
        return text
    return ""


def _plan_hop_word(call: dict[str, Any], outcome: dict[str, Any] | None = None) -> str:
    """排行程那一行的词：工具真排出来是哪天、从几点起，就这么写。

    模型说「tomorrow」时 `_plan_date` 认不出、按今天排并在 detail 里说明；
    标签要是照抄参数就会写「排tomorrow的行程」，跟气泡的「排了今天的行程」两处对不上。
    参数里没提哪天/哪半天就只说「排一下行程」，别替用户补一个他没说的事实。
    """
    said_day = str(call.get("date") or "").strip()
    if said_day in {"今天", "今日"}:
        said_day = ""
    said_part = str(call.get("part") or "").strip()
    if not said_day and not said_part:
        return "排一下行程"
    result = (outcome or {}).get("result") or {}
    when = ""
    day = str(result.get("date") or "")
    if day:
        try:
            target = dt.date.fromisoformat(day)
        except ValueError:
            target = None
        if target is not None:
            offset = (target - now_local().date()).days
            when = {0: "今天", 1: "明天", 2: "后天"}.get(offset) or target.strftime("%m-%d")
    part = ""
    if said_part:
        windows = result.get("windows") or []
        start = str((windows[0] or {}).get("start") or "") if windows else ""
        # 空档被课表推后时（13:30 → 14:00）第一个空档不再对得上整点，
        # 这时仍用模型说的那个半天：它说的是「下午」，没有说错。
        part = _HOP_PARTS.get(start, "") or (said_part if said_part in _PLAN_PARTS else "")
    text = (when or _short_day(said_day)) + part
    return "排%s的行程" % text if text else "排一下行程"


def _fix_plan_facts(
    trace: list[dict[str, Any]], at: int, text: str, emit: Callable[[dict[str, Any]], None]
) -> None:
    """工具跑完了：过程行说的那天/那个时段要是跟真排出来的不一样，就地改对。

    只改事实，不改措辞——把整段回答盖上去就成了第二份气泡（11-22 那条口径是
    「事实一致」，不是「逐字复制」）。
    """
    if at >= len(trace) or trace[at].get("text") == text:
        return
    trace[at]["text"] = text
    emit({"type": "step_fix", "index": at, "step": trace[at]})


def _hop_label(calls: list[dict[str, Any]], outcomes: list[dict[str, Any]] | None = None) -> str:
    """过程区那一行：这一跳要做什么，用工具名拼一句短的，不抄模型的回答。

    抄回答会让同一句在屏幕上出现两遍（过程行一遍、气泡一遍），
    用户看到的就是「再排明天下午明天下午从博雅居出发」。
    """
    words: list[str] = []
    for index, call in enumerate(calls):
        name = str(call.get("name") or "")
        word = next((label for key, label in _HOP_LABELS if key == name), "") or name or "做一步"
        place = str(call.get("place") or "").strip()
        if place and name in {"here", "set_place"}:
            word = "%s：%s" % (word, place)
        if name == "day_plan":
            word = _plan_hop_word(call, outcomes[index] if outcomes and index < len(outcomes) else None)
        if word not in words:
            words.append(word)
    # 过程行是标签不是句子：超过 24 字就截断，否则它又变回一句「回答」。
    return ("，再".join(words) or "做一步")[:24]


def _call_key(call: dict[str, Any]) -> str:
    """同一个工具、同一组参数 = 同一件事，一轮里只做一次。"""
    args = {k: v for k, v in call.items() if k != "name"}
    return json.dumps([str(call.get("name") or ""), args], ensure_ascii=False, sort_keys=True)


def _call_trace(call: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "call",
        "tool": str(call.get("name") or ""),
        "args": {k: v for k, v in call.items() if k != "name"},
        "ok": bool(outcome.get("ok")),
        "detail": str(outcome.get("detail") or ""),
        **({"result": outcome["result"]} if "result" in outcome else {}),
    }


def _lesson_note(settings: Any, now: dt.datetime) -> str:
    """读的时候顺手报一句课表：排程靠它算空档，说一句才知道它真读了。"""
    try:
        from noticehub.application.agent_plan import schedule_payload

        lessons = schedule_payload(settings).get("lessons") or []
    except Exception:  # noqa: BLE001 - 课表读不到不该拖垮整轮对话
        return ""
    today = [
        item
        for item in lessons
        if isinstance(item, dict) and str(item.get("weekday") or "") == str(now.isoweekday())
    ]
    if not today:
        return "、今天没课"
    ends = sorted(str(item.get("end") or "") for item in today if str(item.get("end") or ""))
    rest = [end for end in ends if end >= now.strftime("%H:%M")]
    if not rest:
        return "、今天的课都上完了"
    return "、今天还有 %d 节课（最后一节 %s 下课）" % (len(rest), rest[-1])


def _payload(settings: Any, messages: list[dict[str, str]]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": str(getattr(settings, "dashscope_model", "") or "qwen-plus"),
        "temperature": 0.2,
        "messages": messages,
    }
    if str(getattr(settings, "llm_backend", "") or "").strip().lower() == "ollama":
        # 本机 Ollama 上的 qwen3.x 默认开着「思考」，一句话能磨掉将近一分钟，
        # 而这轮只让它挑工具、回一句话：关掉思考，答案反而更快出来。
        payload["reasoning_effort"] = "none"
    return payload


_UNESCAPE = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class _SayStream:
    """正文是 JSON 时，把 `say` 那个字符串边收边吐出去。

    要调工具的一跳，正文整段是 `{"say":…,"calls":[…]}`：整段推给气泡等于给用户看协议，
    整段扣着不给又让「最后给出回答」这一步在页面上看不见。所以只把 `say` 提前显示：
    用什么工具、改没改成，仍以整段正文的 _parse 为准，这里一个业务判断都不做。
    认不出 JSON 结构（没有 say、say 不是字符串、转义坏了）就一个字都不发，由退路负责。
    """

    _KEY = '"say"'

    def __init__(self, emit_delta: Callable[[str], None]) -> None:
        self.emit = emit_delta
        self.buf = ""
        self.pos = 0
        self.stage = "key"  # key → colon → open → body → done
        self.esc = ""  # "" / "e"（见到反斜杠）/ "u"（攒 \uXXXX）
        self.hex = ""
        self.high = ""  # 代理对的高半，等下一个 \u 拼起来
        self.out: list[str] = []

    def push(self, chunk: str) -> None:
        text = str(chunk or "")
        if not text or self.stage == "done":
            return
        self.buf += text
        self.out = []
        self._scan()
        if self.out:
            # 一个上游 chunk 攒成一条 delta：不按字符发，帧数不跟着字数涨。
            piece = "".join(self.out)
            self.out = []
            self.emit(piece)

    def _scan(self) -> None:
        buf, n = self.buf, len(self.buf)
        while self.pos < n and self.stage != "done":
            ch = buf[self.pos]
            if self.stage == "key":
                hit = buf.find(self._KEY, self.pos)
                if hit < 0:
                    # key 可能被切在两个 chunk 中间：留住能拼上的尾巴，前面的丢掉。
                    self.pos = max(self.pos, n - len(self._KEY) + 1)
                    return
                self.pos = hit + len(self._KEY)
                self.stage = "colon"
                continue
            if self.stage == "colon":
                self.pos += 1
                if ch.isspace():
                    continue
                self.stage = "open" if ch == ":" else "key"
                continue
            if self.stage == "open":
                self.pos += 1
                if ch.isspace():
                    continue
                self.stage = "body" if ch == '"' else "key"
                continue
            self._scan_body(buf, n)

    def _scan_body(self, buf: str, n: int) -> None:
        while self.pos < n:
            ch = buf[self.pos]
            self.pos += 1
            if self.esc == "e":
                if ch == "u":
                    self.esc, self.hex = "u", ""
                else:
                    self.esc = ""
                    self._put(_UNESCAPE.get(ch, ch))
                continue
            if self.esc == "u":
                if ch not in "0123456789abcdefABCDEF" or len(self.hex) >= 4:
                    self.stage = "done"  # 认不出的转义不猜：这一跳剩下的不发
                    return
                self.hex += ch
                if len(self.hex) == 4:
                    self.esc = ""
                    self._put(chr(int(self.hex, 16)))
                continue
            if ch == "\\":
                self.esc = "e"
            elif ch == '"':
                self.stage = "done"
                return
            else:
                self._put(ch)

    def _put(self, ch: str) -> None:
        code = ord(ch)
        if self.high:
            if 0xDC00 <= code <= 0xDFFF:
                self.out.append(chr(0x10000 + ((ord(self.high) - 0xD800) << 10) + (code - 0xDC00)))
                self.high = ""
                return
            self.high = ""  # 高半后面不是低半：这半对不成立
        if 0xD800 <= code <= 0xDBFF:
            self.high = ch
            return
        self.out.append(ch)


def _prose_gate(emit_delta: Callable[[str], None]) -> Callable[[str], None]:
    """把正文增量过滤一道，只让「人话」出去。

    先看首个非空白字符：散文照旧逐字发；JSON 报文（`{"say":…,"calls":[…]}`）整段不推，
    只把 `say` 里的字符串交给 _SayStream 提前显示。判断按每一跳正文各算一次，
    由 reset() 开头，多轮工具调用里每一跳的 say 都能流出来。
    """
    state = {"head": "", "mode": "", "say": _SayStream(emit_delta)}

    def reset() -> None:
        state["head"] = ""
        state["mode"] = ""
        state["say"] = _SayStream(emit_delta)

    def push(chunk: str) -> None:
        text = str(chunk or "")
        if not text:
            return
        if state["mode"] == "json":
            state["say"].push(text)
            return
        if state["mode"] == "prose":
            emit_delta(text)
            return
        state["head"] += text
        head = state["head"].lstrip()
        if not head:
            return
        if head.startswith(("{", "[")):
            state["mode"] = "json"
            buffered = state["head"]
            state["head"] = ""
            state["say"].push(buffered)  # 开头这段里可能已经带着 `"say":"…` 的前半
            return
        state["mode"] = "prose"
        emit_delta(state["head"])
        state["head"] = ""

    push.reset = reset  # type: ignore[attr-defined] - 每跳正文开头由 chat_turn 调用
    return push


def _read_sse(
    response: Any,
    *,
    on_delta: Callable[[str], None] | None = None,
    on_think: Callable[[str], None] | None = None,
) -> str:
    """读 OpenAI 兼容的 SSE，返回整段 content；reasoning 增量只进 on_think。"""
    pieces: list[str] = []
    for raw in response:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        body = line[len("data:") :].strip()
        if body == "[DONE]":
            break
        if not body:
            continue
        try:
            chunk = json.loads(body)
        except json.JSONDecodeError:
            continue
        choices = chunk.get("choices") if isinstance(chunk, dict) else None
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        think = delta.get("reasoning_content")
        if isinstance(think, str) and think and on_think is not None:
            on_think(think)
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            pieces.append(piece)
            if on_delta is not None:
                on_delta(piece)
    return "".join(pieces)


def _post(
    settings: Any,
    messages: list[dict[str, Any]],
    *,
    timeout: int | None = None,
    stream: bool = False,
    on_delta: Callable[[str], None] | None = None,
    on_think: Callable[[str], None] | None = None,
) -> str:
    endpoint = str(getattr(settings, "dashscope_endpoint", "") or "")
    if str(getattr(settings, "llm_backend", "") or "").strip().lower() == "ollama" and not endpoint:
        endpoint = "http://127.0.0.1:11434/v1/chat/completions"
    payload = _payload(settings, messages)
    if stream:
        payload["stream"] = True
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    key = str(getattr(settings, "dashscope_api_key", "") or "")
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
    # 本机大模型冷启动（把 35B 装进显存）实测要一分钟上下，25 秒的云端上限会把第一轮直接掐掉。
    # 本机模型固定用足 cap：通用的 llm_timeout 默认 60，第一次对话正好卡在装显存那一段，
    # 实测第一句 60.6 秒被判超时。云端仍按 llm_timeout 收紧，省得一条请求吊太久。
    local_model = str(getattr(settings, "llm_backend", "") or "").strip().lower() == "ollama"
    cap = 90 if local_model else _CALL_TIMEOUT
    budget = cap if local_model else min(cap, int(getattr(settings, "llm_timeout", cap) or cap))
    if timeout is not None:
        # 读图比读一句话重得多（本地 35B 认一张课表实测 94.8 秒），调用方要能单独放宽。
        budget = max(15, int(timeout))
    try:
        with urllib.request.urlopen(request, timeout=budget) as response:  # noqa: S310
            # 上游不支持流式时（有些兼容网关直接忽略 stream），返回的是普通 JSON：
            # 照旧读整段，不发 think/delta。这条退路必须留着。
            if stream and "event-stream" in str(response.headers.get("Content-Type") or ""):
                return _read_sse(response, on_delta=on_delta, on_think=on_think)
            parsed = json.loads(response.read().decode("utf-8", "replace"))
        return str(parsed["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as error:
        raise RuntimeError("模型接口返回结构不认识") from error
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            payload = json.loads(error.read(8192).decode("utf-8", "replace"))
            reason = payload.get("error") if isinstance(payload, dict) else None
            message = reason.get("message") if isinstance(reason, dict) else None
            if isinstance(message, str):
                # 先脱敏再截断，避免在长度边界留下半截密钥。
                if key:
                    for secret in (key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)):
                        message = message.replace(secret, "***")
                detail = " ".join(sanitize(message).split())[:240]
        except (ValueError, OSError):
            pass  # 非 JSON、读失败时仍保留原 HTTP 状态码。
        finally:
            error.close()
        # 厂商正文只进日志：页面和接口里只留状态码，别把上游英文原文端给用户。
        LOGGER.warning("模型请求失败：HTTP %s %s", error.code, detail)
        raise RuntimeError("模型请求失败：HTTP %s" % error.code) from error
    except urllib.error.URLError as error:
        raise RuntimeError("模型请求失败：%s" % error) from error
    except (TimeoutError, OSError) as error:
        # 读超时抛的是裸 TimeoutError，不是 URLError：漏掉它会让这一轮直接断在
        # socket 上（页面上是「空回复」），所以这里也要换成一句人话。
        raise RuntimeError("模型太慢，这一轮没等到回应：%s" % error) from error


def ask_vision(settings: Any, prompt: str, data_url: str) -> str | None:
    """让模型读一张图（data URL）。读不成返回 None：厂商原文只进日志，一个字都不上页面。

    本地 35B 读一张课表截图实测 94.8 秒，比一句话慢得多，所以这条路径单独给 180 秒，
    不跟着对话的 90 秒走。"""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "你只按用户要求的格式抄写图片里的内容，不补造、不解释。"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]
    try:
        return _post(settings, messages, timeout=180)
    except Exception as error:  # noqa: BLE001 - 读图失败一律降级成「没读到」，不往上抛栈
        LOGGER.warning("读图没成功，按没读到处理：%s", error)
        return None


def chat_history(session_id: str) -> dict[str, Any]:
    """读回这一段对话。不认识的会话号不新建，避免刷新页面造出空会话。"""
    text = "".join(ch for ch in str(session_id or "") if ch.isalnum())
    if not (8 <= len(text) <= 40):
        return {"ok": True, "session_id": "", "messages": []}
    with _LOCK:
        session = _SESSIONS.get(text)
        history = list(session["history"]) if session else []
    return {"ok": True, "session_id": text, "messages": history}


def reset_sessions() -> None:
    with _LOCK:
        _SESSIONS.clear()
