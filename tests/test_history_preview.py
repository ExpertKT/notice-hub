"""Group/time scoping, timestamp anchoring and explicit promotion of history previews."""

import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from noticehub.application.history import backfill_range
from noticehub.domain.message import QQ_HISTORY_PREVIEW_SOURCE, QQ_HISTORY_SOURCE
from noticehub.infrastructure.sqlite.store import Store
from noticehub.platform.config import Settings
from noticehub.web.inbox import (
    history_preview_page, import_history_preview, preview_history_messages, promote,
    summarize_history_preview,
)


class HistoryPreviewTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / "history.db")
        self.settings = Settings(llm_enabled=False)

    def add_message(self, key, text, *, group="math", sent="2026-10-04T10:00:00", source=QQ_HISTORY_PREVIEW_SOURCE):
        self.store.insert_message(
            msg_id=key, group_id=group, group_name=group, content=text, ts=sent,
            received_at="2026-10-05T11:00:00", source=source,
        )

    def test_manual_preview_backfill_keeps_original_time_and_skips_live_queue(self):
        sent = dt.datetime(2026, 10, 4, 10)
        fetched = dt.datetime(2026, 10, 5, 12)
        history_message = {
            "group_id": "math", "message_id": "4", "time": sent.timestamp(),
            "message": "请提交报告",
        }
        fake = mock.Mock()
        fake.group_history.return_value = [history_message]
        with mock.patch("noticehub.application.history._now", return_value=fetched):
            result = backfill_range(self.settings, self.store, groups=["math"], client=fake, preview=True)
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(self.store.unprocessed_messages(), [])
        self.assertEqual(self.store.oldest_unprocessed(), "")
        self.assertEqual(self.store.counts()["unprocessed"], 0)
        rows = self.store.history_preview_messages(
            groups=["math"], since=dt.datetime(2026, 10, 4), until=dt.datetime(2026, 10, 4, 23), limit=10
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], QQ_HISTORY_PREVIEW_SOURCE)
        self.assertEqual(rows[0]["ts"], "2026-10-04T10:00:00")
        self.assertEqual(rows[0]["received_at"], "2026-10-05T12:00:00")

    def test_preview_respects_scope_and_promotes_only_checked_items(self):
        self.add_message("future", "明天18:00前提交数学实验报告。")
        self.add_message("duplicate", "明天18:00前提交数学实验报告。", group="class")
        self.add_message("expired", "通知：10月2日18:00前交作业。", source=QQ_HISTORY_SOURCE)
        self.add_message("uncertain", "老师说记得提交。")
        self.add_message("noise", "哈哈哈哈哈")
        self.add_message("out-of-range", "通知：交作业", sent="2026-10-03T10:00:00")
        self.add_message("live", "通知：交作业", source="onebot")
        self.add_message("other-group", "通知：交作业", group="physics")
        self.add_message("already", "通知：10月8日18:00前交小组材料。", source=QQ_HISTORY_SOURCE)
        existing_id = self.store.upsert_task(task_key="already", summary="保留已有标题")

        def classify(prompt):
            rows = json.loads(prompt.split("\n", 1)[1])
            self.assertEqual({row["msg_id"] for row in rows}, {"future", "duplicate", "expired", "uncertain", "noise", "already"})
            return json.dumps([
                {
                    "msg_id": row["msg_id"],
                    "verdict": {"uncertain": "suspect", "noise": "noise"}.get(row["msg_id"], "notice"),
                    "reason": "测试判定",
                }
                for row in rows
            ])

        stamp = dt.datetime(2026, 10, 5, 12)
        with mock.patch("noticehub.web.inbox.now_local", return_value=stamp):
            preview = preview_history_messages(
                self.settings, self.store, since=dt.datetime(2026, 10, 4), until=dt.datetime(2026, 10, 4, 23),
                groups=["math", "class"], client=classify,
            )
        items = {item["msg_id"]: item for item in preview["preview_items"]}
        self.assertEqual(set(items), {"future", "duplicate", "expired", "uncertain", "already"})
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertEqual(items["future"]["deadline"], "2026-10-05T18:00:00")
        self.assertTrue(items["expired"]["expired"])
        self.assertTrue(items["uncertain"]["uncertain_date"])
        self.assertTrue(items["uncertain"]["suspect"])
        self.assertTrue(items["already"]["already_imported"])
        self.assertNotEqual(items["future"]["duplicate"], items["duplicate"]["duplicate"])
        token = preview["preview_id"]
        with mock.patch("noticehub.web.inbox.now_local", return_value=stamp):
            expired = history_preview_page(self.store, preview, token, "expired")
            review = history_preview_page(self.store, preview, token, "review")
        self.assertEqual([item["msg_id"] for item in expired["items"]], ["expired"])
        self.assertIn("uncertain", {item["msg_id"] for item in review["items"]})
        self.assertEqual(expired["counts"]["duplicate"], 1)
        self.assertEqual(expired["counts"]["imported"], 1)
        with self.assertRaisesRegex(ValueError, "不在这次预览中"):
            import_history_preview(self.store, preview, token, ["future", "live"])
        self.assertFalse(import_history_preview(self.store, preview, "old-id", ["future"])["ok"])
        self.assertEqual(len(self.store.list_tasks()), 1)
        with mock.patch("noticehub.infrastructure.sqlite.store.now_local", return_value=stamp):
            accepted = import_history_preview(self.store, preview, token, ["future", "already"])
            repeated = import_history_preview(self.store, preview, token, ["future"])
        self.assertEqual(accepted["imported"], ["future"])
        self.assertEqual(accepted["existing"], ["already"])
        self.assertEqual(repeated["existing"], ["future"])
        tasks = {task["task_key"]: task for task in self.store.list_tasks()}
        self.assertEqual(set(tasks), {"future", "already"})
        self.assertEqual(tasks["future"]["deadline"], "2026-10-05T18:00:00")
        self.assertEqual(tasks["future"]["status"], "open")
        self.assertEqual(tasks["already"]["summary"], "保留已有标题")
        self.assertEqual(tasks["already"]["id"], existing_id)
        self.assertEqual(self.store.imported_task_preview()[0], 2)

        # Explicit per-notice promotion remains available for legacy inbox use.
        self.assertTrue(promote(self.settings, self.store, "uncertain")["ok"])
        self.assertEqual(len(self.store.list_tasks()), 3)

    def test_preview_pages_selection_limits_and_unavailable_items(self):
        keys = [f"notice-{index:03}" for index in range(205)]
        for key in keys:
            self.add_message(key, "请确定提交时间。")
        self.store.save_history_preview_marks([(key, "notice", "测试", "rules") for key in keys])
        preview = {
            "ok": True, "preview_id": "current",
            "preview_items": [
                {"msg_id": key, "deadline": "", "uncertain": False, "duplicate": False, "already_imported": False}
                for key in keys
            ],
        }
        self.assertEqual(summarize_history_preview(preview), {"ok": True, "preview_id": "current"})
        final = history_preview_page(self.store, preview, "current", page=11)
        self.assertEqual(final["pages"], 11)
        self.assertEqual([item["msg_id"] for item in final["items"]], keys[-5:])
        self.assertEqual(final["counts"]["ready"], 205)
        bulk = history_preview_page(self.store, preview, "current", "ready", select=True)
        self.assertEqual(bulk, {"ok": True, "msg_ids": keys[:200], "selectable_total": 205})
        with self.assertRaisesRegex(ValueError, "正整数"):
            history_preview_page(self.store, preview, "current", page=0)
        with self.assertRaisesRegex(ValueError, "筛选条件无效"):
            history_preview_page(self.store, preview, "current", "invalid")
        self.assertFalse(history_preview_page(self.store, preview, "old")["ok"])

        with self.store._connect() as conn:
            conn.execute("DELETE FROM messages WHERE msg_id = ?", (keys[0],))
        unavailable = history_preview_page(self.store, preview, "current", "unavailable")
        self.assertEqual([item["msg_id"] for item in unavailable["items"]], keys[:1])
        self.assertTrue(unavailable["items"][0]["unavailable"])
        self.assertEqual(unavailable["counts"]["ready"], 204)
        self.assertEqual(import_history_preview(self.store, preview, "current", keys[:1])["unavailable"], keys[:1])
        self.assertEqual(self.store.list_tasks(), [])

    def test_import_edits_validate_entire_batch_and_keep_evidence(self):
        original = "通知：请在明天18:00前提交报告。"
        self.add_message("corrected", original)
        self.add_message("other", "通知：本周五中午提交作业。")
        self.store.save_history_preview_marks([
            ("corrected", "notice", "测试", "rules"), ("other", "notice", "测试", "rules"),
        ])
        stamp = dt.datetime(2026, 10, 5, 12)
        with mock.patch("noticehub.web.inbox.now_local", return_value=stamp):
            preview = preview_history_messages(self.settings, self.store, groups=["math"])
        token = preview["preview_id"]
        with self.assertRaisesRegex(ValueError, "截止时间无效"):
            import_history_preview(self.store, preview, token, ["other", "corrected"], {
                "corrected": {"deadline": "2026-02-30T18:00"},
            })
        with self.assertRaisesRegex(ValueError, "只能修改预览"):
            import_history_preview(self.store, preview, token, ["corrected"], {
                "corrected": {"summary": "覆盖原消息内容"},
            })
        with self.assertRaisesRegex(ValueError, "本次勾选"):
            import_history_preview(self.store, preview, token, ["corrected"], {
                "other": {"pending": True},
            })
        self.assertEqual(self.store.list_tasks(), [])
        with mock.patch("noticehub.infrastructure.sqlite.store.now_local", return_value=stamp):
            accepted = import_history_preview(self.store, preview, token, ["corrected", "other"], {
                "corrected": {"deadline": "2026-10-09T20:30", "pending": True},
                "other": {"deadline": ""},
            })
            repeated = import_history_preview(self.store, preview, token, ["corrected"], {
                "corrected": {"deadline": "2026-10-11T18:00"},
            })
        self.assertEqual(accepted["imported"], ["corrected", "other"])
        self.assertEqual(repeated["existing"], ["corrected"])
        tasks = {task["task_key"]: task for task in self.store.list_tasks()}
        task = tasks["corrected"]
        self.assertEqual(task["deadline"], "2026-10-09T20:30:00")
        self.assertEqual(task["status"], "candidate")
        self.assertEqual(task["confirmed_at"], "")
        self.assertEqual(task["evidence"], original)
        self.assertEqual(tasks["other"]["deadline"], "")
        self.assertEqual(tasks["other"]["status"], "open")
        events = {row["event"]: json.loads(row["detail"]) for row in self.store.list_task_events(task["id"])}
        self.assertEqual(events["created"]["original_deadline"], "2026-10-05T18:00:00")
        updated = history_preview_page(self.store, preview, token, "imported")
        displayed = {item["msg_id"]: item for item in updated["items"]}
        self.assertEqual(displayed["corrected"]["deadline"], "2026-10-09T20:30:00")
        self.assertEqual(displayed["corrected"]["imported_status"], "candidate")
