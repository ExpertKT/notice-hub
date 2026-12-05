"""待办用例。库表读写留在传入的 Store，这里只做契约里的参数检查和分组。"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from typing import Any, Mapping

from noticehub.domain.time import iso, parse_iso
from noticehub.infrastructure.clock import SystemClock
from noticehub.infrastructure.sqlite.store import effective_urgent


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
    task_id = store.upsert_task(
        task_key=f"manual:{secrets.token_hex(8)}",
        summary=text,
        deadline=stamp,
        source="manual",
        confidence=1.0,
        classification_reason="页面手动新建",
    )
    return {"ok": True, "task_id": task_id, "summary": text, "deadline": stamp}


_MISSING = object()
_TASK_ACTIONS = {"confirm", "dismiss", "done", "reopen", "snooze", "unsnooze", "delete"}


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


_PAGE_SIZES = {"candidates": 40, "today": 40, "overdue": 40, "week": 40, "later": 40, "done": 20}
_OVERVIEW_FIELDS = ("id", "summary", "deadline", "created_at", "source", "groups", "details", "evidence")


def _task_deadline(task: Mapping[str, Any]) -> dt.datetime | None:
    return task["_parsed_due"] if "_parsed_due" in task else parse_iso(task.get("deadline"))


def _task_bucket(task: Mapping[str, Any], now: dt.datetime, *, split_overdue: bool) -> str:
    status = str(task.get("status") or "open")
    if status in {"dismissed", "expired"}:
        return ""
    if status == "candidate":
        return "candidates"
    if status == "done":
        return "done"
    deadline = _task_deadline(task)
    if deadline is None:
        return "later"
    if split_overdue and deadline.date() < now.date():
        return "overdue"
    if deadline.date() <= now.date():
        return "today"
    return "week" if deadline <= now + dt.timedelta(days=7) else "later"


def _task_payload(task: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    payload = dict(task)
    payload["effective_urgent"] = effective_urgent(task)
    payload["deadline_text"], payload["overdue"] = deadline_label(parse_iso(task.get("deadline")), now)
    snooze_until = parse_iso(task.get("snooze_until"))
    payload["snoozed"] = snooze_until is not None and snooze_until > now
    payload["snooze_text"] = snooze_until.strftime("%m-%d %H:%M") if payload["snoozed"] else ""
    payload["done"] = task.get("status") == "done"
    if task.get("status") == "candidate":
        payload["confidence_text"] = confidence_text(payload)
        try:
            parsed = json.loads(str(payload.get("candidate_detail") or "{}"))
        except json.JSONDecodeError:
            parsed = {}
        reason = parsed.get("reason") if isinstance(parsed, dict) else ""
        payload["confidence_reason"] = str(reason or "需要你确认后再进入正式待办。")
    return payload


def _group_tasks(
    tasks: list[dict[str, Any]], now: dt.datetime, *, split_overdue: bool,
) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {key: [] for key in _PAGE_SIZES}
    for task in sorted(tasks, key=lambda item: not effective_urgent(item)):
        bucket = _task_bucket(task, now, split_overdue=split_overdue)
        if bucket:
            groups[bucket].append(task)
    groups["done"].sort(key=lambda item: str(item.get("done_at") or ""), reverse=True)
    return groups


def group_tasks(tasks: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    grouped = _group_tasks(tasks, now, split_overdue=False)
    return {
        key: [_task_payload(task, now) for task in bucket[:_PAGE_SIZES[key]]]
        for key, bucket in grouped.items() if key != "overdue"
    }


def overview(tasks: list[dict[str, Any]], _grouped: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    open_tasks = [task for task in tasks if str(task.get("status") or "open") == "open"]
    candidate_count = sum(task.get("status") == "candidate" for task in tasks)
    done_count = sum(task.get("status") == "done" for task in tasks)
    deadlines = [due for task in open_tasks if (due := _task_deadline(task)) is not None]
    today = [due for due in deadlines if due.date() == now.date()]
    overdue = sum(due < now for due in deadlines)
    if overdue:
        headline = f"今天 {len(today)} 件 · 逾期 {overdue} 件"
    elif today:
        headline = f"今天 {len(today)} 件，最近一件 {min(today):%H:%M} 截止"
    elif candidate_count:
        headline = f"{candidate_count} 条通知待确认"
    elif open_tasks:
        headline = "今天没有到期的事"
    else:
        headline = "所有待办都清空了"
    if today:
        subline = "按截止时间从上到下处理"
    elif candidate_count:
        subline = "确认后才会进入正式待办"
    elif open_tasks:
        subline = "当前没有到期事项，可按自己的节奏推进"
    else:
        subline = "可以休息一下，新的通知会自动汇总"
    actionable = len(open_tasks) + candidate_count + done_count
    progress = round(done_count * 100 / actionable) if actionable else 0
    monday = now.date() - dt.timedelta(days=now.weekday())
    weekly_due = [0] * 7
    weekly_stats = {"open": 0, "done": 0, "overdue": 0}
    today_done = 0
    for due in deadlines:
        offset = (due.date() - monday).days
        if 0 <= offset < len(weekly_due):
            weekly_due[offset] += 1
            weekly_stats["open"] += 1
            weekly_stats["overdue"] += int(due < now)
    for task in tasks:
        if task.get("status") != "done" or (due := _task_deadline(task)) is None:
            continue
        today_done += int(due.date() == now.date())
        weekly_stats["done"] += int(0 <= (due.date() - monday).days < len(weekly_due))
    today_total = len(today) + today_done
    return {
        "headline": headline, "subline": subline, "progress": progress, "weekly_due": weekly_due,
        "today_progress": round(today_done * 100 / today_total) if today_total else 0,
        "weekly_stats": weekly_stats,
    }


def list_today_checklist(store: Any, now: dt.datetime) -> list[dict[str, Any]]:
    tasks = store.list_today_checklist(now.date())
    return [
        {**task, "deadline_text": deadline_label(parse_iso(task["deadline"]), now)[0]}
        for task in sorted(tasks, key=lambda item: not effective_urgent(item))
    ]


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


def list_task_board(
    store: Any,
    settings: Any,
    *,
    now: dt.datetime | None = None,
    query: str = "",
    group: str = "",
    pages: Mapping[str, int] | None = None,
    focus_id: int | None = None,
) -> dict[str, Any]:
    """List visible board cards while keeping counts independent of filters and page limits."""
    stamp = now if now is not None else SystemClock().now()
    names = store.group_names()
    needle = query.strip().casefold()
    split_overdue = pages is not None or bool(needle or group or focus_id)
    requested = pages or {}
    label_cache: dict[tuple[bool, str], str] = {}

    def labels(task: dict[str, Any]) -> list[str]:
        is_wechat = str(task.get("source") or "") == "wechat"
        result: list[str] = []
        for group_id in task["groups"]:
            key = (is_wechat, group_id)
            if key not in label_cache:
                label_cache[key] = (
                    wechat_group_label(group_id, names, settings.wechat_group_aliases)
                    if is_wechat
                    else store.group_label(group_id, names, settings.group_aliases)
                )
            result.append(label_cache[key])
        return result

    def select(
        tasks: list[dict[str, Any]],
    ) -> tuple[list[int], tuple[dict[str, Any], dict[str, list[int]], list[int], dict[str, list[int]]]]:
        names_seen: set[str] = set()
        matched = []
        for task in tasks:
            task_labels = labels(task)
            names_seen.update(name for name in task_labels if name)
            if group and group not in task_labels:
                continue
            search_fields = ("summary", "action", "evidence", "source_text")
            if needle and not any(
                needle in str(field or "").casefold()
                for field in [*task_labels, *(task.get(key) for key in search_fields)]
            ):
                continue
            matched.append(task)
        grouped = _group_tasks(matched, stamp, split_overdue=split_overdue)
        if not split_overdue:
            grouped.pop("overdue")
        payload = overview(tasks, grouped, stamp)
        payload["groups"] = sorted(names_seen, key=str.casefold)
        pagination = {}
        sections: dict[str, list[int]] = {}
        for key, bucket in grouped.items():
            size = _PAGE_SIZES[key]
            total = len(bucket)
            count = max(1, (total + size - 1) // size)
            page = max(1, min(count, requested.get(key, 1)))
            if focus_id is not None:
                match_index = next((index for index, task in enumerate(bucket) if task["id"] == focus_id), None)
                if match_index is not None:
                    page = match_index // size + 1
                    payload["focus"] = {"id": focus_id, "section": key, "page": page}
            start = (page - 1) * size
            pagination[key] = {"page": page, "pages": count, "total": total, "page_size": size}
            sections[key] = [task["id"] for task in bucket[start:start + size]]
        payload["pagination"] = pagination
        overview_sections: dict[str, list[int]] = {}
        if needle or group or any(pagination[key]["page"] > 1 for key in ("today", "week", "later")):
            unfiltered = _group_tasks(tasks, stamp, split_overdue=True)
            overview_sections = {
                key: [task["id"] for task in unfiltered[key][:_PAGE_SIZES[key]]]
                for key in ("today", "week", "later")
            }
        # Compact rows are already sorted by deadline, importance and ID.
        pinned = [task["id"] for task in tasks if task["pinned"]]
        chosen = pinned + [task_id for ids in (*sections.values(), *overview_sections.values()) for task_id in ids]
        return chosen, (payload, sections, pinned, overview_sections)

    selection, details, stats = store.read_task_board(select, include_search_text=bool(needle))
    payload, sections, pinned, overview_sections = selection
    for task in details.values():
        task["groups"] = labels(task)
    for key, ids in sections.items():
        payload[key] = [_task_payload(details[task_id], stamp) for task_id in ids]
    payload["pinned"] = [details[task_id] for task_id in pinned]
    if overview_sections:
        payload["overview_tasks"] = {
            key: [{field: details[task_id][field] for field in _OVERVIEW_FIELDS} for task_id in ids]
            for key, ids in overview_sections.items()
        }
    payload["stats"] = stats
    return payload
