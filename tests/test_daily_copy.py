from __future__ import annotations

import datetime as dt
import unittest
from concurrent.futures import Future
from unittest.mock import patch

from noticehub.application.daily_copy import rewrite_daily_copy

BODY = "【今日截止】2026-12-08 08:00\n\n1. 交材料\n   截止：2026-12-08 18:00"
TODAY = dt.date(2026, 12, 8)
DEADLINES = [dt.datetime(2026, 12, 8, 18, 0)]


def _future(value: object) -> Future[str]:
    result: Future[str] = Future()
    result.set_result(value)  # type: ignore[arg-type]
    return result


def _changed_lead(result: str) -> str:
    header, _, rest = result.partition("\n\n")
    lead, _, _ = rest.partition("\n\n")
    return lead if header != result else ""


class DailyCopyTest(unittest.TestCase):
    def test_disabled_keeps_template_and_does_not_submit(self) -> None:
        calls: list[object] = []
        result = rewrite_daily_copy(
            BODY,
            today=TODAY,
            deadlines=DEADLINES,
            submit=lambda *args, **kwargs: calls.append((args, kwargs)),
            budget=0,
        )
        self.assertEqual(result, BODY)
        self.assertEqual(calls, [])

    def test_generated_lead_without_time_replaces_only_lead(self) -> None:
        seen: dict[str, object] = {}

        def submit(messages: object, *, deadline: float) -> Future[str]:
            seen["messages"] = messages
            seen["deadline"] = deadline
            return _future("还有事项要收尾，早点弄完省心。")

        result = rewrite_daily_copy(
            BODY, today=TODAY, deadlines=DEADLINES,
            titles=["交材料"], submit=submit,
        )
        self.assertEqual(
            result,
            "【今日截止】2026-12-08 08:00\n\n还有事项要收尾，早点弄完省心。\n\n"
            "1. 交材料\n   截止：2026-12-08 18:00",
        )
        payload = seen["messages"][1]["content"]  # type: ignore[index]
        self.assertIn('"deadlines": ["18:00"]', payload)
        self.assertIn("交材料", payload)

    def test_lead_containing_time_or_title_is_rejected(self) -> None:
        for reply in (
            "今晚有两件事要交",
            "18 点前记得交",
            "还有三件事要交",
            "交材料记得早点做",
            "「今晚有两件事要收尾」",
        ):
            with self.subTest(reply=reply):
                result = rewrite_daily_copy(
                    BODY, today=TODAY, deadlines=DEADLINES,
                    titles=["交材料"], submit=lambda *a, r=reply, **k: _future(r),
                )
                self.assertEqual(result, BODY)

    def test_quoted_and_over_long_leads(self) -> None:
        result = rewrite_daily_copy(
            BODY, today=TODAY, deadlines=DEADLINES,
            titles=["交材料"], submit=lambda *a, **k: _future("  “早点弄完省心。”  "),
        )
        self.assertEqual(_changed_lead(result), "早点弄完省心。")
        too_long = "今天的事情不算多但也要认真对待每一项别拖到最后才想起来去处理它们"
        self.assertEqual(
            rewrite_daily_copy(
                BODY, today=TODAY, deadlines=DEADLINES,
                titles=["交材料"], submit=lambda *a, **k: _future(too_long),
            ),
            BODY,
        )

    def test_timeout_and_invalid_copy_fall_back(self) -> None:
        self.assertEqual(
            rewrite_daily_copy(
                BODY, today=TODAY, deadlines=DEADLINES,
                submit=lambda *args, **kwargs: _future("  "),
            ),
            BODY,
        )

        timed_out: Future[str] = Future()
        with patch("noticehub.application.daily_copy.time.monotonic", side_effect=[10.0, 12.0]):
            self.assertEqual(
                rewrite_daily_copy(
                    BODY, today=TODAY, deadlines=DEADLINES,
                    submit=lambda *args, **kwargs: timed_out, budget=1,
                ),
                BODY,
            )
        self.assertTrue(timed_out.cancelled())

    def test_deadlines_filtered(self) -> None:
        seen: list[object] = []
        result = rewrite_daily_copy(
            "【今日截止】2026-12-08 08:00\n\n1. 交材料",
            today=TODAY,
            deadlines=[
                dt.date(2026, 12, 8),  # type: ignore[list-item]
                dt.datetime(2026, 12, 9, 9, 0),
                dt.datetime(2026, 12, 8, 18, 0),
            ],
            submit=lambda messages, **kwargs: seen.append(messages) or _future("早点弄完省心。"),
        )
        self.assertEqual(_changed_lead(result), "早点弄完省心。")
        self.assertEqual(seen[0][1]["content"], '{"deadlines": ["18:00"], "titles": []}')
        self.assertNotIn("交材料", str(seen[0]))

    def test_slow_submit_falls_back(self) -> None:
        future: Future[str] = Future()

        def submit(messages: object, *, deadline: float) -> Future[str]:
            self.assertEqual(deadline, 11.0)
            return future

        with patch("noticehub.application.daily_copy.time.monotonic", side_effect=[10.0, 12.0]):
            self.assertEqual(
                rewrite_daily_copy(
                    BODY, today=TODAY, deadlines=DEADLINES, submit=submit, budget=1,
                ),
                BODY,
            )
        self.assertTrue(future.cancelled())

    def test_submit_failure_keeps_body(self) -> None:
        failed: Future[str] = Future()
        failed.set_exception(RuntimeError("offline"))
        for result in (None, failed):
            with self.subTest(result=result):
                self.assertEqual(
                    rewrite_daily_copy(BODY, today=TODAY, deadlines=DEADLINES,
                                       submit=lambda *args, r=result, **kwargs: r),
                    BODY,
                )

        def fail_submit(*args, **kwargs):
            raise RuntimeError("offline")

        self.assertEqual(
            rewrite_daily_copy(BODY, today=TODAY, deadlines=DEADLINES, submit=fail_submit),
            BODY,
        )
        self.assertEqual(rewrite_daily_copy(BODY, today=TODAY, deadlines=DEADLINES), BODY)


if __name__ == "__main__":
    unittest.main()
