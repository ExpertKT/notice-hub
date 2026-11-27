"""演示数据的日期必须能挪到打开那天，而且不能越挪越多。

打包那天写死的绝对日期，换一天打开就全成了逾期。这条用例锁三件事：
1. 平移后待办截止、消息时间、推送抬头都落在今天这一侧；
2. 同一天再跑一次不叠加（幂等）；
3. 库里没有可识别日期时明确失败，不静默返回成功。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

MODULE_PATH = PROJECT_ROOT / "tools" / "shift_demo_dates.py"


def _load():
    spec = importlib.util.spec_from_file_location("shift_demo_dates_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(data_dir: Path, day: dt.date) -> None:
    stamp = "%sT09:00:00" % day.isoformat()
    connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
    connection.executescript(
        """
        CREATE TABLE tasks (task_key TEXT, deadline TEXT, created_at TEXT, updated_at TEXT, done_at TEXT);
        CREATE TABLE messages (msg_id TEXT, ts TEXT, received_at TEXT, content TEXT);
        CREATE TABLE digests (id INTEGER, window_start TEXT, window_end TEXT, body TEXT, created_at TEXT);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    connection.execute(
        "INSERT INTO tasks VALUES ('t1', ?, ?, ?, NULL)",
        ("%s 17:00" % day.isoformat(), stamp, stamp),
    )
    connection.execute("INSERT INTO messages VALUES ('m1', ?, ?, '交材料')", (stamp, stamp))
    connection.execute(
        "INSERT INTO digests VALUES (1, ?, ?, ?, ?)",
        (stamp, stamp, "【紧急推送】%s 09:00\n某群 · 1 条消息 · 1 条重点\n" % day.isoformat(), stamp),
    )
    connection.execute("INSERT INTO meta VALUES ('last_push_at', ?)", (stamp,))
    connection.commit()
    connection.close()
    (data_dir / "campus_here.json").write_text(
        json.dumps({"place_id": "ligong", "at": "%sT09:00" % day.isoformat()}, ensure_ascii=False),
        encoding="utf-8",
    )


class ShiftDemoDatesTest(unittest.TestCase):
    def test_shift_moves_every_date_and_is_idempotent(self):
        shift = _load()
        today = dt.date(2026, 11, 25)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _seed(data_dir, dt.date(2026, 11, 21))
            self.assertEqual(shift.shift_dates(data_dir, today=today, now=dt.datetime(2026, 11, 25, 12, 0)), 4)

            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            deadline, created = connection.execute("SELECT deadline, created_at FROM tasks").fetchone()
            self.assertEqual(deadline, "2026-11-25 17:00")
            self.assertEqual(created, "2026-11-25T09:00:00")
            self.assertEqual(connection.execute("SELECT ts FROM messages").fetchone()[0], "2026-11-25T09:00:00")
            body = connection.execute("SELECT body FROM digests").fetchone()[0]
            self.assertIn("2026-11-25 09:00", body)
            self.assertNotIn("2026-11-21", body)
            self.assertEqual(
                connection.execute("SELECT value FROM meta WHERE key='last_push_at'").fetchone()[0],
                "2026-11-25T09:00:00",
            )
            connection.close()
            here = json.loads((data_dir / "campus_here.json").read_text(encoding="utf-8"))
            self.assertEqual(here["at"], "2026-11-25T09:00")

            # 同一天再跑：一天都不许再挪。
            self.assertEqual(shift.shift_dates(data_dir, today=today, now=dt.datetime(2026, 11, 25, 12, 0)), 0)
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            self.assertEqual(
                connection.execute("SELECT deadline FROM tasks").fetchone()[0], "2026-11-25 17:00"
            )
            connection.close()

    def test_last_push_never_lands_in_the_future(self):
        """种子的 last_push_at 比最后一条消息晚，平移后不许跑到今天之后。"""
        shift = _load()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _seed(data_dir, dt.date(2026, 11, 21))
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            connection.execute(
                "UPDATE meta SET value = '2026-11-24T09:00:00' WHERE key='last_push_at'"
            )
            connection.commit()
            connection.close()
            self.assertEqual(
                shift.shift_dates(data_dir, today=dt.date(2026, 11, 25), now=dt.datetime(2026, 11, 25, 12, 0)), 4
            )
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            newest = connection.execute("SELECT MAX(ts) FROM messages").fetchone()[0]
            pushed = connection.execute("SELECT value FROM meta WHERE key='last_push_at'").fetchone()[0]
            connection.close()
            self.assertEqual(newest, "2026-11-25T09:00:00")
            self.assertEqual(pushed, newest)

    def test_past_moments_never_land_in_the_future(self):
        """深夜种的种子换到早上打开：已发生的时刻要夹回现在，截止不许动。"""
        shift = _load()
        today = dt.date(2026, 11, 25)
        now = dt.datetime(2026, 11, 25, 8, 30, 0)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _seed(data_dir, dt.date(2026, 11, 21))
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            connection.execute("UPDATE messages SET ts='2026-11-21T21:20:42', received_at='2026-11-21T21:20:42'")
            connection.execute("UPDATE tasks SET created_at='2026-11-21T21:20:42'")
            connection.execute("UPDATE meta SET value='2026-11-21T21:20:42' WHERE key='last_push_at'")
            connection.commit()
            connection.close()
            self.assertEqual(shift.shift_dates(data_dir, today=today, now=now), 4)
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            ts, received = connection.execute("SELECT ts, received_at FROM messages").fetchone()
            created, deadline = connection.execute("SELECT created_at, deadline FROM tasks").fetchone()
            pushed = connection.execute("SELECT value FROM meta WHERE key='last_push_at'").fetchone()[0]
            body = connection.execute("SELECT body FROM digests").fetchone()[0]
            connection.close()
            self.assertEqual(ts, "2026-11-25T08:30:00")
            self.assertEqual(received, ts)
            self.assertEqual(created, ts)
            self.assertEqual(pushed, ts)
            # 截止本来就在未来，夹取不许把它拽回来。
            self.assertEqual(deadline, "2026-11-25 17:00")
            # 正文里的日期只平移，不夹。
            self.assertIn("2026-11-25 09:00", body)

    def test_clamp_runs_again_on_the_same_day(self):
        """同一天第二次跑不再平移，但仍要把跑到未来的时刻夹回来。"""
        shift = _load()
        today = dt.date(2026, 11, 25)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _seed(data_dir, today)
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            connection.execute("UPDATE messages SET ts='2026-11-25T21:20:42'")
            connection.commit()
            connection.close()
            self.assertEqual(
                shift.shift_dates(data_dir, today=today, now=dt.datetime(2026, 11, 25, 8, 30)), 0
            )
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            self.assertEqual(
                connection.execute("SELECT ts FROM messages").fetchone()[0], "2026-11-25T08:30:00"
            )
            connection.close()

    def test_missing_database_fails_loudly(self):
        shift = _load()
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(shift.main([tmp]), 1)

    def test_unrecognisable_anchor_fails_instead_of_guessing(self):
        shift = _load()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            _seed(data_dir, dt.date(2026, 11, 21))
            connection = sqlite3.connect(str(data_dir / "digest.sqlite3"))
            connection.execute("UPDATE messages SET ts = '昨天'")
            connection.commit()
            connection.close()
            with self.assertRaises(ValueError):
                shift.shift_dates(data_dir, today=dt.date(2026, 11, 25))


if __name__ == "__main__":
    unittest.main()