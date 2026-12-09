from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from noticehub.application.decision_trace import get_trace, record_step
from noticehub.infrastructure.sqlite.store import Store


class DecisionTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / "trace.sqlite3")

    def test_ordered_steps(self) -> None:
        with patch("noticehub.application.decision_trace.time.time", side_effect=[20.0, 21.0, 21.0]):
            record_step(self.store, "fixture", "noise_filter", "pass", "消息含有效正文。")
            record_step(self.store, "fixture", "hash_dedupe", "pass", "近期没有相同正文。")
            record_step(self.store, "fixture", "candidate", "pending", "缺少明确截止时间，请确认。")
        expected = [
            {"step": "noise_filter", "outcome": "pass", "reason": "消息含有效正文。", "ts": 20.0},
            {"step": "hash_dedupe", "outcome": "pass", "reason": "近期没有相同正文。", "ts": 21.0},
            {"step": "candidate", "outcome": "pending", "reason": "缺少明确截止时间，请确认。", "ts": 21.0},
        ]
        self.assertEqual(get_trace(self.store, "fixture"), expected)
        self.assertEqual(get_trace(Store(self.store.path), "fixture"), expected)
        record_step(self.store, "other", "noise_filter", "reject", "只有图片占位符。")
        self.assertEqual(get_trace(self.store, "other")[0]["outcome"], "reject")
        self.assertEqual(get_trace(self.store, "other")[0]["reason"], "只有图片占位符。")
        with self.store._connect() as connection:
            self.assertEqual(
                [row[1] for row in connection.execute("PRAGMA table_info(decision_trace)")],
                ["msg_id", "step", "outcome", "reason", "ts"],
            )
            self.assertEqual(
                [row[2] for row in connection.execute("PRAGMA index_info(idx_decision_trace_msg)")],
                ["msg_id", "ts"],
            )

    def test_repeat_step(self) -> None:
        with patch("noticehub.application.decision_trace.time.time", side_effect=[30.0, 31.0]):
            record_step(self.store, "fixture", "noise_filter", "reject", "只有表情。")
            first = get_trace(self.store, "fixture")
            record_step(self.store, "fixture", "noise_filter", "pass", "重放不应覆盖首次判定。")
        self.assertEqual(get_trace(self.store, "fixture"), first)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["reason"], "只有表情。")
        self.assertEqual(first[0]["ts"], 30.0)

    def test_write_failure(self) -> None:
        for store in (SimpleNamespace(), self.store):
            with self.subTest(store=type(store).__name__):
                with patch("noticehub.application.decision_trace.sqlite3.connect", side_effect=sqlite3.OperationalError("fixture-secret")):
                    with self.assertLogs("noticehub.application.decision_trace", level="WARNING") as logs:
                        self.assertIsNone(record_step(store, "fixture", "noise_filter", "reject", "只有表情。"))
                self.assertEqual(len(logs.records), 1)
                self.assertNotIn("fixture-secret", logs.output[0])
        for msg_id, step, outcome, reason in (
            ("", "noise_filter", "pass", ""),
            ("fixture", "", "pass", ""),
            ("fixture", "noise_filter", "invalid", ""),
            ("fixture", "noise_filter", "pass", None),
        ):
            with self.assertLogs("noticehub.application.decision_trace", level="WARNING"):
                record_step(self.store, msg_id, step, outcome, reason)
        self.assertEqual(get_trace(self.store, "fixture"), [])

    def test_missing_message(self) -> None:
        self.assertEqual(get_trace(self.store, "missing' OR 1=1 --"), [])
        record_step(self.store, "present", "noise_filter", "pass", "消息含有效正文。")
        self.assertEqual(get_trace(self.store, "missing' OR 1=1 --"), [])
        with self.assertRaises(ValueError):
            get_trace(self.store, "")


if __name__ == "__main__":
    unittest.main()
