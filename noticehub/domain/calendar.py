"""Calendar reminder choices shared by storage and calendar rendering."""

from __future__ import annotations

import datetime as dt

CALENDAR_REMINDER_HOURS: dict[str, tuple[int, ...]] = {
    "default": (24,),
    "two_hours": (2,),
    "day_and_two_hours": (24, 2),
    "off": (),
}


def legacy_calendar_sequence(updated: dt.datetime | None, reminder_revision: int) -> int:
    """The revision published by versions that derived it from the task's timestamp."""
    if updated is None:
        return reminder_revision
    epoch_2020 = 1_577_836_800
    return max(0, int(updated.astimezone().timestamp()) - epoch_2020 + 1 + reminder_revision)
