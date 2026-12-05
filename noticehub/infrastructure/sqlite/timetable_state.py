"""Revision for the task and source data read by timetable conflict checks."""

from typing import Callable


TIMETABLE_META_KEY = "class_timetable"
TIMETABLE_REVISION_KEY = "class_timetable_inputs_revision"


def _active(row: str) -> str:
    return f"{row}.status IN ('open', 'candidate')"


def _changed(columns: str) -> str:
    return "(" + " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in columns.split()) + ")"


def _approved(row: str) -> str:
    return f"{row}.action = 'update' AND {row}.status = 'approved'"


def _active_change(row: str) -> str:
    return f"({_approved(row)} AND EXISTS (SELECT 1 FROM tasks AS t WHERE t.id = {row}.task_id AND {_active('t')}))"


def _active_message(row: str) -> str:
    return f"""(EXISTS (SELECT 1 FROM tasks AS t WHERE t.task_key = {row}.msg_id AND {_active('t')})
               OR EXISTS (SELECT 1 FROM task_changes AS c JOIN tasks AS t ON t.id = c.task_id
                          WHERE c.source_key = {row}.msg_id AND {_approved('c')} AND {_active('t')}))"""


def _saved_lessons(row: str) -> str:
    return f"{row}.key = '{TIMETABLE_META_KEY}'"


def _triggers(table: str, relevant: Callable[[str], str], columns: str) -> tuple[str, ...]:
    checks = {
        "INSERT": relevant("NEW"),
        "DELETE": relevant("OLD"),
        "UPDATE": f"({relevant('OLD')} OR {relevant('NEW')}) AND {_changed(columns)}",
    }
    timetable_exists = (
        "" if table == "meta" else f"AND EXISTS (SELECT 1 FROM meta WHERE key = '{TIMETABLE_META_KEY}')"
    )
    return tuple(
        f"""CREATE TRIGGER IF NOT EXISTS timetable_{table}_{operation.lower()}
            AFTER {operation} ON {table} WHEN ({check}) {timetable_exists}
            BEGIN
                INSERT INTO meta(key, value) VALUES ('{TIMETABLE_REVISION_KEY}', '1')
                ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1;
            END;"""
        for operation, check in checks.items()
    )


TIMETABLE_STATE_SCHEMA = (
    _triggers("tasks", _active, "id task_key status summary deadline evidence created_at action details")
    + _triggers("messages", _active_message, "msg_id ts source_text content")
    + _triggers("task_changes", _active_change,
                "task_id source_key action status before_json after_json source_text created_at resolved_at")
    + _triggers("meta", _saved_lessons, "key value")
)
