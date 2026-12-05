"""待确认的通知变更与处理历史。"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from contextlib import nullcontext
from typing import Any

from noticehub.platform.timeutil import iso, now_local, parse_iso


TASK_CHANGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    source_key TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL CHECK(action IN ('update', 'dismiss')),
    status TEXT NOT NULL DEFAULT 'pending',
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    old_source_text TEXT NOT NULL DEFAULT '',
    source_text TEXT NOT NULL DEFAULT '',
    source_group TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_task_changes_status ON task_changes(status, id);
"""


def _serialize(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["before"] = json.loads(result.pop("before_json"))
    result["after"] = json.loads(result.pop("after_json"))
    return result


def _snapshot(row: sqlite3.Row) -> dict[str, Any]:
    try:
        details = json.loads(row["details"] or "[]")
    except (TypeError, ValueError):
        details = []
    return {
        "summary": row["summary"],
        "deadline": row["deadline"],
        "details": [str(detail) for detail in details] if isinstance(details, list) else [],
        "condition": row["condition_text"],
        "status": row["status"],
    }


def _detail_field(text: str) -> str:
    field, _, _ = text.replace(":", "：", 1).partition("：")
    return field if field in {"地点", "时间", "时间段", "截止时间"} else ""


def _after_snapshot(before: dict[str, Any], action: str, incoming: dict[str, Any]) -> dict[str, Any]:
    if action == "dismiss":
        return {**before, "status": "dismissed"}
    additions = [str(value).strip() for value in (incoming.get("details") or []) if str(value).strip()]
    replaced_fields = {_detail_field(detail) for detail in additions} - {""}
    details = [text for text in before["details"] if _detail_field(text) not in replaced_fields]
    condition = str(incoming.get("condition") or "").strip()
    if not condition or (before["condition"] and not before["condition"].startswith("地点：")):
        condition = before["condition"]
    return {
        **before,
        "summary": str(incoming.get("summary") or before["summary"]),
        "deadline": str(incoming.get("deadline") or before["deadline"]),
        "details": list(dict.fromkeys(details + additions)),
        "condition": condition,
    }


def linked_task_id(store: Any, source_key: str) -> int | None:
    """已进入变更队列的通知不再另建待办。"""
    with store._connect() as connection:
        row = connection.execute(
            """SELECT COALESCE(tasks.id, 0) AS task_id FROM task_changes
               LEFT JOIN tasks ON tasks.id=task_changes.task_id WHERE source_key=?""",
            (source_key,),
        ).fetchone()
    return int(row["task_id"]) if row is not None else None


def queue_change(
    store: Any,
    *,
    task_id: int,
    source_key: str,
    action: str,
    incoming: dict[str, Any],
    source_text: str,
    reason: str,
) -> int | None:
    with store._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT task_id FROM task_changes WHERE source_key=?", (source_key,),
        ).fetchone()
        if existing is not None:
            return int(existing["task_id"])

        current = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if current is None:
            return None
        if current["status"] not in {"open", "candidate"}:
            return 0
        before = _snapshot(current)
        after = _after_snapshot(before, action, incoming)
        if after == before:
            return task_id

        connection.execute(
            """INSERT INTO task_changes (
                task_id, source_key, action, before_json, after_json, old_source_text,
                source_text, source_group, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id, source_key, action,
                json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                store._task_source_text(connection, current["task_key"], task_id) or "",
                source_text, "、".join(incoming.get("groups") or ()), reason, iso(now_local()),
            ),
        )
    return task_id


def list_changes(store: Any) -> list[dict[str, Any]]:
    with store._connect() as connection:
        pending = connection.execute(
            "SELECT * FROM task_changes WHERE status='pending' ORDER BY id DESC",
        ).fetchall()
        history = connection.execute(
            "SELECT * FROM task_changes WHERE status<>'pending' ORDER BY resolved_at DESC, id DESC LIMIT 30",
        ).fetchall()
    return [_serialize(row) for row in pending + history]


def approved_timing_sources(
    store: Any, deadlines: dict[int, str], *, connection: sqlite3.Connection | None = None,
) -> dict[int, tuple[str, dt.datetime | None]]:
    """Give conflict checks the notice that supplied the current activity time."""
    latest: dict[int, tuple[str, dt.datetime | None]] = {}
    if not deadlines:
        return latest
    with (store._connect() if connection is None else nullcontext(connection)) as reader:
        rows = reader.execute(
            """SELECT c.task_id, c.before_json, c.after_json, c.source_text, c.created_at, m.ts
               FROM task_changes AS c LEFT JOIN messages AS m ON m.msg_id = c.source_key
               WHERE c.action = 'update' AND c.status = 'approved'
               ORDER BY c.resolved_at DESC, c.id DESC"""
        )
        for row in rows:
            task_id = row["task_id"]
            if task_id not in deadlines or task_id in latest:
                continue
            before = json.loads(row["before_json"])
            after = json.loads(row["after_json"])
            if after["deadline"] == deadlines[task_id] and before["deadline"] != after["deadline"]:
                latest[task_id] = (row["source_text"], parse_iso(row["ts"] or row["created_at"]))
    return latest


def resolve_change(store: Any, change_id: Any, decision: Any) -> tuple[int, dict[str, Any]]:
    if type(change_id) is not int or not 0 < change_id < 2**63 or decision not in ("approve", "reject"):
        return 400, {"ok": False, "error": "变更编号或操作无效，请刷新后重试。"}
    desired = "approved" if decision == "approve" else "rejected"
    with store._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM task_changes WHERE id=?", (change_id,)).fetchone()
        if row is None:
            return 404, {"ok": False, "error": "找不到这条通知变更，请刷新列表。"}
        change = _serialize(row)
        if change["status"] == desired:
            return 200, {"ok": True, "item": change}
        if change["status"] != "pending":
            return 409, {"ok": False, "error": "这条通知变更已处理，请刷新列表。"}

        stamp = iso(now_local())
        if decision == "approve":
            current = connection.execute("SELECT * FROM tasks WHERE id=?", (change["task_id"],)).fetchone()
            if current is None or _snapshot(current) != change["before"]:
                _mark_resolved(connection, change, "stale", stamp)
                return 409, {"ok": False, "error": "原待办已修改或删除，这条变更已失效。"}
            _apply_approved(store, connection, change, stamp)
        _mark_resolved(connection, change, desired, stamp)
        return 200, {"ok": True, "item": change}


def _apply_approved(
    store: Any, connection: sqlite3.Connection, change: dict[str, Any], stamp: str,
) -> None:
    task_id = change["task_id"]
    detail = {"change_id": change["id"], "before": change["before"], "after": change["after"]}
    if change["action"] == "dismiss":
        store._write_task(connection, task_id, status="dismissed", dismissed_at=stamp, updated_at=stamp)
        store._add_event(connection, task_id, "dismissed", detail, stamp)
        return
    after = change["after"]
    store._write_task(
        connection, task_id,
        summary=after["summary"], deadline=after["deadline"], condition_text=after["condition"],
        details=json.dumps(after["details"], ensure_ascii=False), updated_at=stamp,
    )
    store._add_event(connection, task_id, "corrected", detail, stamp)


def _mark_resolved(
    connection: sqlite3.Connection, change: dict[str, Any], status: str, stamp: str,
) -> None:
    connection.execute(
        "UPDATE task_changes SET status=?, resolved_at=? WHERE id=?", (status, stamp, change["id"]),
    )
    change.update(status=status, resolved_at=stamp)
