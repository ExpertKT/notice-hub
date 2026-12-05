"""日历排序和 primary 选取。不探测网卡，地址列表由测试直接传入。"""

from __future__ import annotations

import datetime as dt
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from noticehub.application.calendar import (  # noqa: E402
    assemble_calendars,
    describe_calendar_subscription,
    host_priority,
    is_virtual_host,
    list_calendar_tasks,
    primary_calendar_url,
    render_calendar_ics,
)
from noticehub.ingest.ics import render_calendar  # noqa: E402
from noticehub.infrastructure.sqlite.store import Store  # noqa: E402
from noticehub.infrastructure.sqlite.task_changes import list_changes, queue_change, resolve_change  # noqa: E402


class CalendarOrderTest(unittest.TestCase):
    def test_public_wins_and_stays_first(self) -> None:
        calendars = assemble_calendars(
            ["192.168.8.10", "172.27.32.1"],
            "https://abc.ts.net/calendar.ics",
            port=8766,
            token="secret",
        )
        self.assertEqual(primary_calendar_url(calendars), "https://abc.ts.net/calendar.ics?token=secret")
        self.assertEqual(calendars[0]["kind"], "public")
        self.assertFalse(calendars[0]["virtual"])
        self.assertIn("流量", calendars[0]["hint"])

    def test_real_lan_beats_tailscale_and_virtual(self) -> None:
        hosts = ["100.78.12.25", "100.127.59.175", "172.27.32.1", "192.168.56.1", "10.4.5.6", "192.168.8.10"]
        calendars = assemble_calendars(hosts, "", port=8766, token="secret")
        self.assertEqual(
            primary_calendar_url(calendars),
            "http://192.168.8.10:8766/calendar.ics?token=secret",
        )
        self.assertEqual(
            [item["url"].split("//")[1].split(":")[0] for item in calendars],
            ["192.168.8.10", "10.4.5.6", "100.127.59.175", "100.78.12.25", "172.27.32.1", "192.168.56.1"],
        )
        self.assertTrue(is_virtual_host("172.27.32.1"))
        self.assertTrue(is_virtual_host("192.168.56.1"))
        self.assertFalse(is_virtual_host("192.168.8.10"))
        self.assertFalse(is_virtual_host("172.16.1.1"))
        self.assertEqual(calendars[-1]["virtual"], True)
        self.assertEqual(calendars[-1]["hint"], "虚拟机/容器网卡，手机连不到")

    def test_same_tier_sorts_by_address_text_and_ignores_input_order(self) -> None:
        hosts = ["192.168.8.10", "10.4.5.6", "192.168.8.9", "100.78.12.25"]
        forward = [item["url"] for item in assemble_calendars(hosts, port=8766, token="secret")]
        backward = [item["url"] for item in assemble_calendars(list(reversed(hosts)), port=8766, token="secret")]
        self.assertEqual(forward, backward)
        self.assertLess(host_priority("192.168.8.10"), host_priority("192.168.8.9"))
        self.assertLess(host_priority("100.127.0.1"), host_priority("100.128.0.1"))

    def test_only_virtual_falls_back_to_first(self) -> None:
        calendars = assemble_calendars(["172.27.32.1", "192.168.56.1"], port=8766, token="secret")
        primary = primary_calendar_url(calendars)
        self.assertEqual(primary, calendars[0]["url"])
        self.assertIn(":8766/calendar.ics", primary)

    def test_describe_stamps_events_and_lan_base(self) -> None:
        info = describe_calendar_subscription(
            ["10.0.0.8", "192.168.1.2"],
            "https://demo.ts.net/calendar.ics",
            port=8766,
            token="secret",
            events=3,
        )
        self.assertEqual(
            set(info),
            {"ok", "primary", "lan_base", "port", "events", "calendars"},
        )
        self.assertTrue(info["ok"])
        self.assertEqual(info["events"], 3)
        self.assertEqual(info["port"], 8766)
        self.assertEqual(info["primary"], "https://demo.ts.net/calendar.ics?token=secret")
        self.assertEqual(info["lan_base"], "http://192.168.1.2:8766")
        self.assertTrue(all(item["events"] == 3 for item in info["calendars"]))
        self.assertEqual({item["kind"] for item in info["calendars"]}, {"public", "lan"})

    def test_empty_probe_has_no_calendars(self) -> None:
        info = describe_calendar_subscription([], "", port=8766, token="secret", events=0)
        self.assertEqual(info["calendars"], [])
        self.assertEqual(info["primary"], "")
        self.assertEqual(info["lan_base"], "")


class RenderCalendarIcsTest(unittest.TestCase):
    def test_feed_lists_every_task_and_keeps_vtimezone(self) -> None:
        seen: dict[str, object] = {}

        class _Store:
            def list_tasks(self, limit=None):
                seen["limit"] = limit
                return [
                    {"id": 1, "deadline": "2026-10-01", "summary": "交表", "status": "open"},
                    {"id": 2, "deadline": "2026-99-99", "summary": "坏日期", "status": "open"},
                ]

        text = render_calendar_ics(_Store())
        self.assertIsNone(seen["limit"])
        self.assertIn("BEGIN:VCALENDAR", text)
        self.assertIn("BEGIN:VTIMEZONE", text)
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        self.assertLess(text.index("BEGIN:VTIMEZONE"), text.index("BEGIN:VEVENT"))
        self.assertTrue(text.endswith("\r\n"))

    def test_revises_the_same_event_across_same_second_edits_and_restart(self) -> None:
        now = dt.datetime(2026, 12, 4, 10)
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "noticehub.infrastructure.sqlite.store.now_local", return_value=now,
        ), mock.patch("noticehub.infrastructure.sqlite.task_changes.now_local", return_value=now):
            path = Path(directory) / "tasks.sqlite3"
            store = Store(path)
            task_id = store.upsert_task(
                task_key="course-exam", summary="交实验报告", deadline="2026-12-08T10:00:00",
                status="candidate",
            )
            uid = f"UID:task-{task_id}@qq-live-digest"
            self.assertNotIn(uid, render_calendar_ics(store, now=now))
            self.assertTrue(store.apply_task_action(task_id, "confirm"))
            views = [render_calendar_ics(store, now=now)]
            self.assertTrue(store.set_task_calendar_reminder(task_id, "two_hours")["ok"])
            views.append(render_calendar_ics(store, now=now))
            queue_change(
                store, task_id=task_id, source_key="correction", action="update",
                incoming={"deadline": "2026-12-09T10:00:00"}, source_text="延期一天", reason="更新截止时间",
            )
            [change] = list_changes(store)
            self.assertEqual(resolve_change(store, change["id"], "approve")[0], 200)
            views.append(render_calendar_ics(store, now=now))
            self.assertTrue(store.apply_task_action(task_id, "done"))
            views.append(render_calendar_ics(store, now=now))
            self.assertTrue(store.apply_task_action(task_id, "reopen"))
            views.append(render_calendar_ics(Store(path), now=now))

            sequences = [int(re.search(r"SEQUENCE:(\d+)", view)[1]) for view in views]
            self.assertEqual(sequences, sorted(set(sequences)))
            self.assertTrue(all(uid in view for view in views))
            self.assertIn("TRIGGER:-PT24H", views[0])
            self.assertIn("TRIGGER:-PT2H", views[1])
            self.assertNotEqual(
                re.search(r"DTSTART;TZID=Asia/Shanghai:([^\r]+)", views[1])[1],
                re.search(r"DTSTART;TZID=Asia/Shanghai:([^\r]+)", views[2])[1],
            )
            self.assertNotIn("BEGIN:VALARM", views[3])
            self.assertIn("TRIGGER:-PT2H", views[4])
            self.assertTrue(store.set_task_pinned(task_id, True)["ok"])
            self.assertIn(f"SEQUENCE:{sequences[-1]}\r\n", render_calendar_ics(store, now=now))
            self.assertTrue(store.apply_task_action(task_id, "dismiss"))
            cancelled = render_calendar_ics(store, now=now)
            self.assertIn(uid, cancelled)
            self.assertIn("STATUS:CANCELLED", cancelled)
            self.assertNotIn("BEGIN:VALARM", cancelled)
            self.assertGreater(int(re.search(r"SEQUENCE:(\d+)", cancelled)[1]), sequences[-1])
            self.assertEqual(store.clear_finished_tasks(), 1)
            self.assertNotIn(uid, render_calendar_ics(store, now=now))
            self.assertEqual(store.list_task_events(task_id), [])

    def test_preserves_existing_export_sequence_even_if_old_task_clock_went_back(self) -> None:
        now = dt.datetime(2026, 12, 4, 10)
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "noticehub.infrastructure.sqlite.store.now_local", return_value=now,
        ):
            path = Path(directory) / "tasks.sqlite3"
            store = Store(path)
            task_id = store.upsert_task(task_key="old", summary="补交表格", deadline="2026-12-08T10:00:00")
            with store._connect() as connection:
                connection.execute("DROP TRIGGER tasks_calendar_sequence_update")
                connection.execute(
                    "UPDATE tasks SET calendar_sequence = NULL, created_at = ?, updated_at = ?, "
                    "calendar_reminder_revision = 3 WHERE id = ?",
                    ("2026-12-04T09:00:00", "2026-12-04T10:00:00", task_id),
                )
                store._add_event(connection, task_id, "corrected", "", "2026-12-04T10:00:02")
            [task] = store.list_tasks()
            old_feed = render_calendar([{**task, "updated_at": "2026-12-04T10:00:02"}], now=now)
            upgraded_feed = render_calendar_ics(Store(path), now=now)
            self.assertEqual(int(re.search(r"SEQUENCE:(\d+)", upgraded_feed)[1]),
                             int(re.search(r"SEQUENCE:(\d+)", old_feed)[1]) + 1)
            self.assertEqual(render_calendar_ics(Store(path), now=now), upgraded_feed)


class ListCalendarTasksTest(unittest.TestCase):
    def test_month_includes_all_board_visible_entries_after_the_first_800(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "tasks.sqlite3")
            stamp = "2026-12-01T08:00:00"
            with store._connect() as connection:
                connection.executemany(
                    """INSERT INTO tasks (task_key, summary, deadline, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    [(f"old:{index}", "旧事项", "2026-09-01T20:00:00", stamp, stamp) for index in range(805)]
                    + [(f"new:{index}", "本月事项", "2026-12-05T20:00:00", stamp, stamp) for index in range(45)],
                )
            day_task = store.upsert_task(task_key="whole-day", summary="月初", deadline="2026-12-01")
            candidate = store.upsert_task(task_key="pending", summary="待确认", deadline="2026-12-31", status="candidate")
            store.upsert_task(task_key="after", summary="次月", deadline="2027-01-01")
            store.upsert_task(task_key="ignored", summary="已忽略", deadline="2026-12-02", status="dismissed")
            store.upsert_task(task_key="expired", summary="已过期", deadline="2026-12-02", status="expired")
            result = list_calendar_tasks(store, "2026-12")
            self.assertEqual(result["month"], "2026-12")
            self.assertEqual(len(result["tasks"]), 47)
            self.assertEqual(result["tasks"][0]["id"], day_task)
            self.assertEqual(result["tasks"][-1]["id"], candidate)
            self.assertEqual(len([task for task in result["tasks"] if task["deadline"].startswith("2026-12-05")]), 45)

    def test_invalid_month_is_rejected_before_querying(self) -> None:
        for month in ("", "2026-1", "2026-13", "2026-W1", "2026-12-01", None):
            with self.subTest(month=month), self.assertRaises(ValueError):
                list_calendar_tasks(None, month)
