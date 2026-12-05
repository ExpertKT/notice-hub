from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from noticehub.application.timetable import import_timetable, parse_timetable_csv, timetable_conflicts, timetable_overview
from noticehub.infrastructure.sqlite.store import Store
from noticehub.infrastructure.sqlite.task_changes import list_changes, queue_change, resolve_change


CSV = (
    "\ufeff日期,开始,结束,课程\n"
    "2026-12-07,13:30,15:00,线性代数\n"
    '2026-12-07,08:00,09:35,"大学英语,综合"\n'
    '2026-12-07,8:00,09:35,"大学英语,综合"\n'
)


class TimetableTests(unittest.TestCase):
    def test_csv_normalizes_times_orders_classes_and_deduplicates(self):
        self.assertEqual(
            parse_timetable_csv(CSV),
            [
                {"date": "2026-12-07", "start": "08:00", "end": "09:35", "name": "大学英语,综合"},
                {"date": "2026-12-07", "start": "13:30", "end": "15:00", "name": "线性代数"},
            ]
        )

    def test_invalid_date_and_interval_identify_csv_line(self):
        with self.assertRaisesRegex(ValueError, "第 2 行的日期不存在"):
            parse_timetable_csv("date,start,end,name\n2026-02-30,13:30,15:00,数学")
        with self.assertRaisesRegex(ValueError, "第 2 行的结束时间应晚于开始时间"):
            parse_timetable_csv("date,start,end,name\n2026-12-07,13:30,13:00,数学")

    def test_preview_and_failed_save_do_not_replace_existing_timetable(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(directory) / "tasks.sqlite")
        store.meta_set("class_timetable", json.dumps(parse_timetable_csv(CSV)))
        new_csv = "date,start,end,name\n2026-12-08,13:30,15:00,高数"
        self.assertEqual(import_timetable(store, new_csv, preview=True)["lessons"][0]["name"], "高数")
        old_data = store.meta_get("class_timetable")
        with self.assertRaisesRegex(ValueError, "没有课程记录"):
            import_timetable(store, "date,start,end,name\n", preview=False)
        self.assertEqual(store.meta_get("class_timetable"), old_data)
        import_timetable(store, new_csv, preview=False)
        self.assertEqual([lesson["name"] for lesson in timetable_overview(store)["lessons"]], ["高数"])

    def test_conflict_cache_expires_without_rescanning_and_tracks_committed_tasks(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(directory) / "tasks.sqlite"
        store = Store(db)
        writer = Store(db)
        task_id = store.upsert_task(
            task_key="exam", summary="英语考试", deadline="2026-12-07T08:30:00",
            evidence="2026-12-07 08:30–09:00 英语考试",
        )
        before = dt.datetime(2026, 12, 7, 8)
        with (
            patch("noticehub.application.timetable.now_local", return_value=before) as clock,
            patch.object(store, "timetable_task_inputs", wraps=store.timetable_task_inputs) as load_inputs,
        ):
            report = import_timetable(store, CSV, preview=False)
            self.assertEqual([item["task_id"] for item in report["conflicts"]], [task_id])
            writer.meta_set("unrelated_runtime_state", "changed")
            writer.set_task_calendar_reminder(task_id, "off")
            writer.insert_message(msg_id="unrelated-message", group_id="group", content="无关的群消息")
            self.assertEqual(timetable_overview(store), report)
            clock.return_value = dt.datetime(2026, 12, 7, 9, 0, 1)
            self.assertEqual(timetable_overview(store)["conflicts"], [])
            load_inputs.assert_called_once()

            clock.return_value = before
            self.assertEqual(timetable_overview(store), report)
            self.assertTrue(writer.apply_task_action(task_id, "done"))
            self.assertEqual(timetable_overview(store)["conflicts"], [])
            self.assertEqual(load_inputs.call_count, 2)

    def test_linked_message_receipt_invalidates_cached_relative_conflict(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(directory) / "tasks.sqlite")
        with patch("noticehub.infrastructure.sqlite.store.now_local", return_value=dt.datetime(2026, 12, 7, 7)):
            task_id = store.upsert_task(task_key="late-message", summary="会议", evidence="明天 08:30–09:00 开会")
        with patch("noticehub.application.timetable.now_local", return_value=dt.datetime(2026, 12, 7, 7)):
            self.assertEqual(import_timetable(store, CSV, preview=False)["conflicts"], [])
            self.assertTrue(store.insert_message(
                msg_id="late-message", group_id="group", content="明天 08:30–09:00 开会",
                ts="2026-12-06T20:00:00",
            ))
            self.assertEqual([item["task_id"] for item in timetable_overview(store)["conflicts"]], [task_id])

    def test_approved_reschedule_uses_new_time_for_conflict(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "tasks.sqlite")
            date = (dt.date.today() + dt.timedelta(days=3)).isoformat()
            task_id = store.upsert_task(
                task_key="test-exam", summary="线性代数考试", deadline=date + "T09:00:00",
                evidence=date + " 09:00–10:00 线性代数考试",
            )
            report = import_timetable(
                store, f"日期,开始,结束,课程\n{date},09:30,10:30,英语\n{date},14:30,15:30,高数",
                preview=False,
            )
            self.assertEqual(report["conflicts"][0]["lessons"][0]["name"], "英语")
            queue_change(
                store, task_id=task_id, source_key="test-reschedule", action="update",
                incoming={"deadline": date + "T14:00:00"},
                source_text=f"线性代数考试改到 {date} 14:00–15:00", reason="明确改期",
            )
            self.assertEqual(resolve_change(store, list_changes(store)[0]["id"], "approve")[0], 200)
            [conflict] = timetable_overview(store)["conflicts"]
            self.assertEqual(conflict["task_id"], task_id)
            self.assertEqual(conflict["lessons"][0]["name"], "高数")

    def test_concrete_activities_overlap_but_deadlines_and_touching_intervals_do_not(self):
        def task(number, summary, evidence, **fields):
            return {
                "id": number,
                "summary": summary,
                "evidence": evidence,
                "deadline": "2026-12-07T09:00:00",
                "created_at": "2026-12-06T20:00:00",
                **fields,
            }

        tasks = [
            task(1, "补课", "补课时间 2026-12-07 09:00–10:00"),
            task(2, "会议", "明天 09:35–10:30 开会"),
            task(3, "期末考试", "开始：08:50"),
            task(4, "期末考试报名", "考试报名 08:15–09:20"),
            task(5, "交作业", "上午 08:30 截止"),
            task(6, "课程会议", "2026年12月7日 08:30–09:30 开会", status="done"),
            task(7, "期末答辩", "原定 09:00–10:30，改为 13:40–14:00"),
        ]
        conflicts = timetable_conflicts(tasks, parse_timetable_csv(CSV), now=dt.datetime(2026, 12, 7, 7))
        self.assertEqual([conflict["task_id"] for conflict in conflicts], [3, 1, 7])
        self.assertEqual(conflicts[0]["end"], "")
        self.assertEqual(conflicts[-1]["lessons"][0]["name"], "线性代数")

    def test_relative_activity_time_uses_original_message_timestamp(self):
        task = {
            "id": 1,
            "task_key": "history-activity",
            "summary": "会议",
            "evidence": "明天 08:30–09:00 开会",
            "created_at": "2026-12-09T20:00:00",
        }
        conflicts = timetable_conflicts(
            [task],
            parse_timetable_csv(CSV),
            now=dt.datetime(2026, 12, 7, 7),
            message_times={"history-activity": dt.datetime(2026, 12, 6, 20)},
        )
        self.assertEqual([conflict["date"] for conflict in conflicts], ["2026-12-07"])

    def test_overnight_activities_do_not_generate_same_day_false_conflicts(self):
        lessons = parse_timetable_csv(
            "日期,开始,结束,课程\n2026-12-07,21:00,21:45,晚课\n2026-12-08,08:00,09:30,早课\n"
        )
        tasks = [
            {"id": 1, "summary": "讲座", "evidence": "2026-12-07 20:00–10:00", "created_at": "2026-12-06"},
            {"id": 2, "summary": "会议", "evidence": "2026年12月7日 20:00–23:00，延续至12月8日", "created_at": "2026-12-06"},
            {"id": 3, "summary": "会议", "evidence": "2026年12月7日 20:00到次日08:30开会", "created_at": "2026-12-06"},
        ]
        self.assertEqual(timetable_conflicts(tasks, lessons, now=dt.datetime(2026, 12, 7, 7)), [])
