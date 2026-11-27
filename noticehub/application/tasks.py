"""待办用例。库表读写留在传入的 Store，这里只做契约里的参数检查和分组。"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from typing import Any, Mapping, Sequence

import qq_digest
from noticehub import textnorm
from noticehub.domain.time import iso, parse_iso
from noticehub.infrastructure.clock import SystemClock
from noticehub.store import effective_urgent


def task_id_text(task_id: Any) -> int:
    """契约收字符串，Store 收整数。非法文本在这里拦住，避免 int() 变成 500。"""
    if (
        not isinstance(task_id, str)
        or not task_id.isascii()
        or not task_id.isdigit()
        or len(task_id) > 18
        or int(task_id) < 1
    ):
        raise ValueError("task_id 必须是正整数文本")
    return int(task_id)


def set_task_urgent(store: Any, task_id: str, urgent: bool | None) -> dict[str, Any]:
    """设置或清除紧急覆盖。urgent 为 None 表示清除，与「字段缺失」不是一回事。"""
    parsed = task_id_text(task_id)
    if urgent is not None and type(urgent) is not bool:
        raise ValueError("urgent 必须是 true、false 或 null")
    return store.set_task_urgent(parsed, urgent)


def _poi_id_for_hint(pois: Any, hint: str) -> str | None:
    """place_hint 认 id，也认楼名——用户在界面上看到的是楼名。认不出返回 None。"""
    for poi in pois or ():
        candidates = [str(poi.get("id") or ""), str(poi.get("name") or "")]
        candidates += [str(alias) for alias in (poi.get("aliases") or [])]
        if hint in [item for item in candidates if item]:
            return str(poi.get("id") or "")
    return None


def set_task_place_hint(store: Any, task_id: str, pois: Any, place_hint: Any) -> dict[str, Any]:
    """给待办标个地点，标了就能排进行程。place_hint 传空串或 None 表示清除。

    只认校园里真实存在的地点（id 或楼名），认不出就报错——绝不把
    随手填的文本存进去，否则排程那头又会猜错。
    """
    parsed = task_id_text(task_id)
    hint = "" if place_hint is None else str(place_hint).strip()
    if hint and not isinstance(place_hint, (str,)):
        raise ValueError("place_hint 必须是文本")
    if len(hint) > 40:
        raise ValueError("place_hint 请控制在 40 字以内")
    stored = ""
    if hint:
        poi_id = _poi_id_for_hint(pois, hint)
        if poi_id is None:
            raise ValueError("「%s」不是校园里的地点" % hint)
        stored = poi_id
    return store.set_task_place_hint(parsed, stored)


def _duplicate_of(store: Any, text: str, stamp: str) -> int:
    """表里已有同一句话、同一个截止时间的未完成待办，就返回它的编号。

    聊天里同一句话连说两遍（或按钮点两次）以前会建出两条一模一样的，模型还会
    先说「已经在表里了」再补一句「已新建」，自相矛盾。截止时间不同的同名待办
    是两件事（这周交一次、下周再交一次），不算重复。
    """
    wanted = textnorm.key(text)
    for task in store.list_tasks(statuses=("open", "candidate"), limit=800):
        if textnorm.key(task.get("summary")) != wanted:
            continue
        if str(task.get("deadline") or "") != stamp:
            continue
        return int(task.get("id") or 0)
    return 0


def create_task(store: Any, summary: Any, deadline: Any = "") -> dict[str, Any]:
    """手动新建待办。非法参数抛 ValueError，文案与现在的 400 一致。"""
    if not isinstance(summary, str):
        raise ValueError("summary 必须是文本")
    text = " ".join(summary.split())
    if not text:
        raise ValueError("请填写待办内容")
    if len(text) > 200:
        raise ValueError("待办内容请控制在 200 字以内")
    if deadline and not isinstance(deadline, str):
        raise ValueError("deadline 必须是文本")
    stamp = ""
    if deadline:
        parsed = parse_iso(deadline)
        if parsed is None:
            raise ValueError("截止时间格式不对，请重新选择")
        stamp = iso(parsed)
    same = _duplicate_of(store, text, stamp)
    if same:
        return {
            "ok": True,
            "duplicate": True,
            "task_id": same,
            "summary": text,
            "deadline": stamp,
            "note": "「%s」已经在表里了（编号 %s），没再记一遍" % (text, same),
        }
    task_id = store.upsert_task(
        task_key=f"manual:{secrets.token_hex(8)}",
        summary=text,
        deadline=stamp,
        # 用户自己说的事就是待办：不传 category 会落到 store 的默认 "info"，
        # 卡片上挂「通知」标签——一句刚被口述出来的事被当成群通知，是性质错。
        category="action",
        source="manual",
        confidence=1.0,
        classification_reason="页面手动新建",
    )
    return {"ok": True, "task_id": task_id, "summary": text, "deadline": stamp}


def rename_task(store: Any, task_id: int, summary: Any) -> dict[str, Any]:
    """改一条待办的标题。群里的和手动记的都改这一列，不另开一张表。"""
    if not isinstance(summary, str):
        raise ValueError("summary 必须是文本")
    text = " ".join(summary.split())
    if not text:
        raise ValueError("请填写待办内容")
    if len(text) > 200:
        raise ValueError("待办内容请控制在 200 字以内")
    changed = bool(store.update_task_summary(int(task_id), text))
    return {"ok": changed, "id": int(task_id), "summary": text}


_MISSING = object()
_TASK_ACTIONS = {"confirm", "dismiss", "done", "reopen", "snooze", "delete"}


def snooze_default_until(settings: Any, now: dt.datetime) -> str:
    """稍后提醒的默认时间：次日早晨的截止提醒时刻，否则次日同一时间。"""
    target = now + dt.timedelta(days=1)
    if settings.deadline_reminders_enabled:
        try:
            hour, minute = (int(part) for part in str(settings.deadline_morning).split(":", 1))
        except (TypeError, ValueError):
            hour, minute = 7, 30
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = target.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return iso(target)


def apply_task_action(
    store: Any,
    task_id: int,
    action: str = "",
    done: Any = _MISSING,
    until: str = "",
    *,
    settings: Any = None,
    now: Any = None,
) -> dict[str, Any]:
    """确认、忽略、完成、重开、稍后、删除。缺省 action 时 done 映射为 done/reopen。"""
    name = str(action or "").strip().lower()
    if not name and done is not _MISSING:
        name = "done" if bool(done) else "reopen"
    if name not in _TASK_ACTIONS:
        raise ValueError("unsupported action")
    detail: dict[str, Any] = {}
    if name == "snooze":
        if not until:
            clock = now() if callable(now) else now
            if not isinstance(clock, dt.datetime):
                clock = SystemClock().now()
            until = snooze_default_until(settings, clock)
        detail = {"until": until}
    changed = bool(store.apply_task_action(int(task_id), name, detail=detail))
    task = store.get_task(task_id) if changed else None
    return {
        "ok": changed,
        "id": task_id,
        "action": name,
        "done": bool(task and task.get("status") == "done"),
        "status": (task or {}).get("status", ""),
    }


def correct_task(store: Any, task_id: int, correction: str, value: Any = "") -> dict[str, Any]:
    """记录纠错。分类、降级和忽略的落库规则留在 Store。"""
    changed = bool(store.apply_task_correction(int(task_id), correction, value=value))
    task = store.get_task(task_id) if changed else None
    return {
        "ok": changed,
        "id": task_id,
        "action": "correct",
        "done": bool(task and task.get("status") == "done"),
        "status": (task or {}).get("status", ""),
    }


def set_task_pinned(store: Any, task_id: str, pinned: bool) -> dict[str, Any]:
    """置顶或取消置顶。已完成任务的拒绝文案留在 Store。"""
    parsed = task_id_text(task_id)
    if type(pinned) is not bool:
        raise ValueError("pinned 必须是 true 或 false")
    return store.set_task_pinned(parsed, pinned)


def deadline_label(value: dt.datetime | None, now: dt.datetime) -> tuple[str, bool]:
    if not isinstance(value, dt.datetime):
        return "", False
    overdue = value < now
    if value.date() == now.date():
        return (f"今天 {value:%H:%M} 已过" if overdue else f"今天 {value:%H:%M} 截止"), overdue
    if value.date() == now.date() + dt.timedelta(days=1):
        return f"明天 {value:%H:%M} 截止", False
    return f"{value:%m-%d %H:%M} 截止", overdue and value.date() < now.date()


def confidence_text(task: dict[str, Any]) -> str:
    confidence = float(task.get("confidence") or 0.0)
    if confidence >= 0.75:
        level = "把握较高"
    elif confidence >= 0.55:
        level = "把握中等"
    else:
        level = "把握较低"
    return f"{level} {round(confidence * 100)}%"


def wechat_group_label(
    group_id: str,
    names: Mapping[str, str] | None,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """微信群显示名：别名 > 真实群名 > 群 ID 前 8 位。"""
    key = str(group_id or "")
    if not key:
        return ""
    alias = str((aliases or {}).get(key) or "").strip()
    if alias:
        return alias
    name = str((names or {}).get(key) or "").strip()
    if name and name != key:
        return name
    return key[:8]


def group_tasks(tasks: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    candidate: list[dict[str, Any]] = []
    today: list[dict[str, Any]] = []
    week: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []
    done: list[dict[str, Any]] = []
    horizon = now + dt.timedelta(days=7)
    for task in sorted(tasks, key=lambda item: not effective_urgent(item)):
        status = str(task.get("status") or "open")
        if status in {"dismissed", "expired"}:
            continue
        deadline = parse_iso(task.get("deadline"))
        payload = dict(task)
        original_summary = str(payload.get("summary") or "")
        short = qq_digest.core_title(original_summary)
        if short:
            payload["summary"] = short
        raw_action = str(payload.get("action") or "")
        if short and raw_action and qq_digest.clean_text(raw_action) == qq_digest.clean_text(original_summary):
            payload["action"] = short
        payload["effective_urgent"] = effective_urgent(task)
        payload["deadline_text"], payload["overdue"] = deadline_label(deadline, now)
        snooze_until = parse_iso(payload.get("snooze_until"))
        payload["snoozed"] = bool(isinstance(snooze_until, dt.datetime) and snooze_until > now)
        payload["snooze_text"] = (
            snooze_until.strftime("%m-%d %H:%M") if payload["snoozed"] and snooze_until else ""
        )
        payload["done"] = status == "done"
        if status == "candidate":
            payload["confidence_text"] = confidence_text(payload)
            detail = str(payload.get("candidate_detail") or "")
            try:
                parsed = json.loads(detail) if detail else {}
            except json.JSONDecodeError:
                parsed = {}
            payload["confidence_reason"] = str(parsed.get("reason") or "需要你确认后再进入正式待办。")
            candidate.append(payload)
            continue
        if payload["done"]:
            done.append(payload)
            continue
        if deadline is None:
            later.append(payload)
        elif deadline.date() <= now.date():
            today.append(payload)
        elif deadline <= horizon:
            week.append(payload)
        else:
            later.append(payload)
    done.sort(key=lambda item: str(item.get("done_at") or ""), reverse=True)
    return {
        "candidates": candidate[:40],
        "today": today[:40],
        "week": week[:40],
        "later": later[:40],
        "done": done[:20],
    }


def overview(
    tasks: list[dict[str, Any]],
    grouped: dict[str, Any],
    now: dt.datetime,
    trips: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """今日抬头。

    `trips` 是今天排出的趟（`plan_day(...)["trips"]`）。没写截止日的待办会被
    trips 按就近原则排进今天的趟，抬头若只说「没有要截止的事」会和右侧「N 件·M 趟」
    同屏打架——所以有趟次时按数据说（几趟 / 最早一趟几点去哪），只有今天确实
    0 趟且 0 件截止才说「没有要截止的事」。
    """
    open_tasks = [task for task in tasks if str(task.get("status") or "open") == "open"]
    candidates = grouped.get("candidates") or []
    done_count = sum(1 for task in tasks if str(task.get("status") or "") == "done")
    today = grouped["today"]
    trips = list(trips or [])
    if today:
        nearest = min(
            (parse_iso(task.get("deadline")) for task in today if parse_iso(task.get("deadline"))),
            default=None,
        )
        overdue = sum(1 for task in today if task.get("overdue"))
        if overdue:
            headline = f"今天 {len(today)} 件 · 逾期 {overdue} 件"
        elif nearest:
            headline = f"今天 {len(today)} 件，最近一件 {nearest:%H:%M} 截止"
        else:
            headline = f"今天 {len(today)} 件"
    elif candidates:
        headline = f"{len(candidates)} 条通知待确认"
    elif trips:
        # 没写截止日的待办被 trips 按就近原则排进了今天的趟：抬头按数据说
        # （几趟 / 最早一趟几点去哪），别和右侧「N 件·M 趟」同屏打架。
        earliest = trips[0]
        stops = earliest.get("stops") or []
        first_place = str(stops[0].get("place") or "") if stops else ""
        start_at = str(earliest.get("start_at") or "").strip()
        headline = f"今天 {len(trips)} 趟"
        if start_at:
            headline += f"，最早一趟 {start_at}"
            if first_place:
                headline += f" 去{first_place}"
    elif open_tasks:
        # 有 open 待办但都没写截止日、今天又确实排不出趟（0 趟且 0 件截止）：
        # 这时才说「没有要截止的」，并在副标题交代没写日期的也照排。
        headline = "今天没有要截止的事"
    else:
        headline = "所有待办都清空了"
    if today:
        subline = "按截止时间从上到下处理"
    elif candidates:
        subline = "确认后才会进入正式待办"
    elif open_tasks:
        subline = "没写截止日的也按就近排进趟里，可按自己的节奏推进"
    else:
        subline = "可以休息一下，新的通知会自动汇总"
    actionable = len(open_tasks) + len(candidates) + done_count
    progress = round(done_count * 100 / actionable) if actionable else 0
    # 抬头并非只有一种说法：同一个模块点一下换成另一种口味（件数 / 最近一件事 / 今天几趟）。
    # 三种都从这批数据里算，没有数据的口味不给——宁少一行也不编一句。
    headlines = [headline]
    upcoming = next((task for task in today if str(task.get("status") or "open") == "open"), None)
    if upcoming is None:
        upcoming = open_tasks[0] if open_tasks else None
    if upcoming is not None:
        title = str(upcoming.get("title") or "").strip()
        place = str(upcoming.get("place") or "").strip()
        if title:
            headlines.append(("最近一件事：去「%s」%s" % (place, title)) if place else ("最近一件事：%s" % title))
    if trips:
        stops = sum(len(trip.get("stops") or []) for trip in trips)
        headlines.append("今天 %d 趟 · %d 站" % (len(trips), stops))
    headlines = [line for at, line in enumerate(headlines) if line and line not in headlines[:at]]
    return {"headline": headline, "headlines": headlines, "subline": subline, "progress": progress}


def task_stats(store: Any) -> dict[str, int]:
    """GET /api/tasks 与 GET /api/meta 共用这一份计数。"""
    stats = store.task_stats()
    return {
        "total": int(stats["total"]),
        "candidate": int(stats["candidate"]),
        "open": int(stats["open"]),
        "done": int(stats["done"]),
        "dismissed": int(stats["dismissed"]),
        "expired": int(stats["expired"]),
        "overdue": int(stats["overdue"]),
    }


def list_task_board(store: Any, settings: Any, *, now: dt.datetime | None = None) -> dict[str, Any]:
    """GET /api/tasks。分组和文案与原来的 group_tasks + overview 相同。"""
    stamp = now if now is not None else SystemClock().now()
    tasks = store.list_tasks()
    names = store.group_names()
    aliases = settings.group_aliases
    wechat_aliases = settings.wechat_group_aliases
    for task in tasks:
        is_wechat = str(task.get("source") or "") == "wechat"
        task["groups"] = [
            wechat_group_label(group_id, names, wechat_aliases)
            if is_wechat
            else store.group_label(group_id, names, aliases)
            for group_id in (task.get("groups") or [])
        ]
    grouped = group_tasks(tasks, stamp)
    # 抬头只有在「今天没有截止件、也没有待确认」时才可能落到趟次分支；这时才算一趟
    # today_plan（读地点表 + 排程），别让带截止件的常见路径白付这笔开销。
    trips: list[dict[str, Any]] = []
    if not grouped["today"] and not (grouped.get("candidates") or []):
        from noticehub.application.agent_plan import today_plan

        trips = list(today_plan(store, settings).get("trips") or [])
    payload = overview(tasks, grouped, stamp, trips=trips)
    payload["stats"] = task_stats(store)
    payload.update(grouped)
    payload["pinned"] = sorted(
        (task for task in tasks if task.get("pinned")),
        key=lambda task: (
            str(task.get("deadline") or "9999-99-99"),
            -int(task.get("importance") or 0),
            -int(task.get("id") or 0),
        ),
    )
    return payload
