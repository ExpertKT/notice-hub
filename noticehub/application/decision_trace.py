"""同一消息的判定记录；在现有 SQLite 库建表，记录失败不影响业务。"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from typing import Any

LOGGER = logging.getLogger(__name__)
__all__ = ["record_step", "get_trace"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decision_trace (
    msg_id TEXT NOT NULL,
    step TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (msg_id, step)
)
"""
_INDEX = "CREATE INDEX IF NOT EXISTS idx_decision_trace_msg ON decision_trace(msg_id, ts)"
_OUTCOMES = frozenset({"pass", "reject", "pending", "accept", "skip"})


def record_step(store: Any, msg_id: str, step: str, outcome: str, reason: str = "") -> None:
    """每个消息阶段只记录首次判定，重复上报不改变时间与顺序。"""
    try:
        if not all(isinstance(value, str) for value in (msg_id, step, outcome, reason)):
            raise ValueError("判定记录字段必须是文本")
        if not msg_id.strip() or not step.strip() or outcome not in _OUTCOMES:
            raise ValueError("判定记录缺少消息/阶段，或结果无效")
        with closing(sqlite3.connect(store.path, timeout=15)) as connection, connection:
            connection.execute(_SCHEMA)
            connection.execute(_INDEX)
            connection.execute(
                "INSERT INTO decision_trace (msg_id, step, outcome, reason, ts) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(msg_id, step) DO NOTHING",
                (msg_id, step, outcome, reason, time.time()),
            )
    except Exception:  # noqa: BLE001 - 观测失败不能改变业务结果，也不回显异常中的敏感值
        LOGGER.warning("判定记录写入失败，本条消息仍按原流程处理。")


def get_trace(store: Any, msg_id: str) -> list[dict[str, Any]]:
    """按记录时间返回判定链；尚未写入任何记录时不创建表。"""
    if not isinstance(msg_id, str) or not msg_id.strip():
        raise ValueError("消息编号必须是非空文本")
    with closing(sqlite3.connect(store.path, timeout=15)) as connection:
        connection.row_factory = sqlite3.Row
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'decision_trace'"
        ).fetchone() is None:
            return []
        rows = connection.execute(
            "SELECT step, outcome, reason, ts FROM decision_trace WHERE msg_id = ? ORDER BY ts, rowid",
            (msg_id,),
        ).fetchall()
    return [dict(row) for row in rows]
