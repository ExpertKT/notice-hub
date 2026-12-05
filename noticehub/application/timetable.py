"""导入单日上课时段，并检查待办中的活动与课表是否重叠。"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
from dataclasses import dataclass
from threading import Lock
from typing import Any, Iterable, Mapping
from weakref import WeakKeyDictionary

from noticehub.infrastructure.sqlite.store import Store
from noticehub.infrastructure.sqlite.task_changes import approved_timing_sources
from noticehub.infrastructure.sqlite.timetable_state import TIMETABLE_META_KEY, TIMETABLE_REVISION_KEY
from noticehub.ingest.event_extract import extract_events
from noticehub.platform.timeutil import now_local, parse_iso


TIMETABLE_MAX_BYTES = 128 * 1024
TIMETABLE_MAX_LESSONS = 1000
_COLUMNS = ("date", "start", "end", "name")
_COLUMN_ALIASES = {
    "date": "date",
    "日期": "date",
    "start": "start",
    "开始": "start",
    "开始时间": "start",
    "end": "end",
    "结束": "end",
    "结束时间": "end",
    "name": "name",
    "课程": "name",
    "课程名称": "name",
    "课程名": "name",
}
_DATE = re.compile(r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}")
_CLOCK = re.compile(r"[0-9]{1,2}:[0-9]{2}")
_ACTIVITY = re.compile(r"开课|上课|补课|调课|考试|开考|测验|答辩|开会|会议|讲座|集合|面试|培训|比赛|活动")
_EXPLICIT_START = re.compile(r"开考|开课|开始|开场|集合时间|考试时间|上课时间|补课时间|会议时间|答辩时间|讲座时间|活动时间")
_NON_ACTIVITY = re.compile(r"截止|最迟|之前|提交|报名|填表|上传|交作业|交材料|领取|下载|预约|缴费|结束了|已取消")
_CUTOVER = re.compile(r"改为|调整为|变更为|改到|改至|延至|推迟到|提前到")
_DATE_WORD = re.compile(r"[0-9一二三四五六七八九十]{1,4}[年月日号]|[0-9]{1,2}/[0-9]{1,2}|周[一二三四五六日天]|星期|礼拜|今天|今日|明天|明日|明早|明晚|后天|今早|今晚")
_ISO_DATE = re.compile(r"(?<![0-9])([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})(?![0-9])")
_DATE_MENTION = re.compile(
    r"(?:[0-9]{4}年)?[0-9]{1,2}月[0-9]{1,2}[日号]|[0-9]{1,2}/[0-9]{1,2}"
    r"|(?:下周|本周|这周|周|星期|礼拜)[一二三四五六日天]|今天|今日|明天|明日|明早|明晚|后天|今早|今晚"
)
_OVERNIGHT = re.compile(r"跨夜|跨日|跨午夜|次日|翌日|第二天|隔天")
_TIME_WORD = r"(?:[0-9]{1,2}\s*[:：]\s*[0-9]{2}|[0-9一二两三四五六七八九十]{1,3}\s*点(?:半|[0-9]{1,2}\s*分)?)"
_ACTIVITY_CLOCK = re.compile(_TIME_WORD)
_RANGE = re.compile(
    rf"(?P<start>{_TIME_WORD})\s*(?:到|至|[-–—~～])\s*(?:凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*(?P<end>{_TIME_WORD})"
)


@dataclass
class _CachedTimetable:
    revision: str
    lessons: list[dict[str, str]]
    last_day: str
    matches: list[tuple[dt.datetime, dict[str, Any]]] | None = None


_cached_timetables: WeakKeyDictionary[Store, _CachedTimetable] = WeakKeyDictionary()
_cache_lock = Lock()


def parse_timetable_csv(text: Any) -> list[dict[str, str]]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请选择有课程记录的 CSV 文件")
    try:
        length = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("CSV 里有无法读取的字符，请另存为 UTF-8 格式") from error
    if length > TIMETABLE_MAX_BYTES:
        raise ValueError("CSV 超过 128 KB，请只保留需要检查的课程")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    try:
        headings = next(reader, [])
        columns = [_COLUMN_ALIASES.get(value.strip().lower()) for value in headings]
        if set(columns) != set(_COLUMNS) or len(columns) != len(_COLUMNS):
            raise ValueError("CSV 表头需要「日期,开始,结束,课程」四列")

        lessons: list[dict[str, str]] = []
        seen: set[tuple[str, str, str, str]] = set()
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(_COLUMNS):
                raise ValueError(f"第 {reader.line_num} 行需要填写四列")
            data = dict(zip(columns, (cell.strip() for cell in row)))
            date, start, end, name = (data[key] for key in _COLUMNS)
            error_line = f"第 {reader.line_num} 行"
            if not _DATE.fullmatch(date):
                raise ValueError(f"{error_line}的日期请写成 YYYY-MM-DD")
            try:
                normalized_date = dt.datetime.strptime(date, "%Y-%m-%d").date().isoformat()
            except ValueError as error:
                raise ValueError(f"{error_line}的日期不存在，请检查年月日") from error
            if not (_CLOCK.fullmatch(start) and _CLOCK.fullmatch(end)):
                raise ValueError(f"{error_line}的开始和结束时间请写成 HH:MM")
            try:
                start_time = dt.datetime.strptime(start, "%H:%M").time()
                end_time = dt.datetime.strptime(end, "%H:%M").time()
            except ValueError as error:
                raise ValueError(f"{error_line}的开始或结束时间超出范围") from error
            if start_time >= end_time:
                raise ValueError(f"{error_line}的结束时间应晚于开始时间")
            if not name or len(name) > 100 or any(ord(char) < 32 for char in name):
                raise ValueError(f"{error_line}请填写 100 字以内的课程名")
            key = (normalized_date, start_time.strftime("%H:%M"), end_time.strftime("%H:%M"), name)
            if key in seen:
                continue
            if len(lessons) >= TIMETABLE_MAX_LESSONS:
                raise ValueError("课表最多导入 1000 节课，请分学期整理后再导入")
            seen.add(key)
            lessons.append(dict(zip(_COLUMNS, key)))
    except csv.Error as error:
        raise ValueError(f"CSV 第 {reader.line_num or 1} 行格式不正确，请检查引号和列数") from error
    if not lessons:
        raise ValueError("CSV 里还没有课程记录，请填好后再导入")
    return sorted(lessons, key=lambda lesson: tuple(lesson[key] for key in _COLUMNS))


def _activity_window(
    task: dict[str, Any], source_time: dt.datetime | None, revised_text: str | None = None,
) -> tuple[dt.datetime, dt.datetime | None] | None:
    deadline = parse_iso(task.get("deadline"))
    # 历史通知入库时间不等于发送时间，「明天」优先按原消息解释。
    reference = source_time or parse_iso(task.get("created_at")) or deadline
    if reference is None:
        return None
    summary = str(task.get("summary") or "")[:400]
    details = task.get("details")
    candidates = [revised_text] if revised_text is not None else [
        str(task.get("evidence") or ""),
        summary,
        str(task.get("action") or ""),
        *(details if isinstance(details, list) else []),
        str(task.get("source_text") or ""),
    ]
    has_activity_title = bool(_ACTIVITY.search(summary)) and not _NON_ACTIVITY.search(summary)
    for text in candidates:
        for clause in re.split(r"[。；;！？!?\n]+", str(text)[:4000]):
            if not (has_activity_title or _ACTIVITY.search(clause)):
                continue
            segments = _CUTOVER.split(clause)
            window_text = segments[-1].strip()
            if not window_text or _NON_ACTIVITY.search(window_text) or _OVERNIGHT.search(window_text):
                continue
            interval = _RANGE.search(window_text)
            if interval is None:
                explicit_change = revised_text is not None and has_activity_title and len(segments) > 1
                if not (explicit_change or _EXPLICIT_START.search(clause) or _EXPLICIT_START.search(summary)):
                    continue
                if len(_ACTIVITY_CLOCK.findall(window_text)) != 1:
                    continue
            else:
                if len(_ACTIVITY_CLOCK.findall(window_text)) != 2:
                    continue
                # 24 小时写法的结束点早于开始点通常表示跨日。不要把它改成下午时刻。
                endpoints = [re.sub(r"\s+", "", part).replace("：", ":") for part in interval.groups()]
                if all(_CLOCK.fullmatch(point) for point in endpoints):
                    start_clock, end_clock = (tuple(map(int, point.split(":"))) for point in endpoints)
                    if end_clock <= start_clock:
                        continue
            normalized = _ISO_DATE.sub(r"\1年\2月\3日", window_text)
            if len(set(_DATE_MENTION.findall(normalized))) > 1:
                continue
            if not _DATE_WORD.search(normalized):
                if deadline is None:
                    continue
                normalized = deadline.strftime("%Y年%m月%d日") + normalized
            for event in extract_events(normalized, now=reference, min_level="medium"):
                start = parse_iso(event.get("when_start"))
                end = parse_iso(event.get("when_end"))
                if start is not None and (interval is None or end is not None and start.date() == end.date()):
                    return start, end
    return None


def timetable_conflicts(
    tasks: Iterable[dict[str, Any]],
    lessons: Iterable[dict[str, str]],
    *,
    now: dt.datetime,
    message_times: Mapping[str, dt.datetime] | None = None,
    timing_updates: Mapping[int, tuple[str, dt.datetime | None]] | None = None,
) -> list[dict[str, Any]]:
    matches = _find_matches(tasks, lessons, message_times or {}, timing_updates or {})
    return [conflict for ends_at, conflict in matches if ends_at >= now]


def _find_matches(
    tasks: Iterable[dict[str, Any]],
    lessons: Iterable[dict[str, str]],
    message_times: Mapping[str, dt.datetime],
    timing_updates: Mapping[int, tuple[str, dt.datetime | None]],
) -> list[tuple[dt.datetime, dict[str, Any]]]:
    by_date: dict[str, list[dict[str, str]]] = {}
    for lesson in lessons:
        by_date.setdefault(lesson["date"], []).append(lesson)
    if not by_date:
        return []

    conflicts: list[tuple[dt.datetime, dict[str, Any]]] = []
    for task in tasks:
        if task.get("status", "open") not in {"open", "candidate"}:
            continue
        revised = timing_updates.get(task["id"])
        source_time = message_times.get(str(task.get("task_key") or ""))
        window = _activity_window(task, revised[1], revised[0]) if revised else _activity_window(task, source_time)
        if window is None:
            continue
        start, end = window
        date = start.date().isoformat()
        class_slots = by_date.get(date, ())
        start_text = start.strftime("%H:%M")
        end_text = end.strftime("%H:%M") if end else ""
        if end:
            overlaps = [lesson for lesson in class_slots if lesson["start"] < end_text and start_text < lesson["end"]]
        else:
            overlaps = [lesson for lesson in class_slots if lesson["start"] <= start_text < lesson["end"]]
        if overlaps:
            conflicts.append((
                end or start,
                {
                    "task_id": task["id"],
                    "summary": str(task.get("summary") or ""),
                    "date": date,
                    "start": start_text,
                    "end": end_text,
                    "lessons": overlaps,
                },
            ))
    return sorted(conflicts, key=lambda match: (match[1]["date"], match[1]["start"], match[1]["summary"], match[1]["task_id"]))


def timetable_overview(store: Store) -> dict[str, Any]:
    now = now_local()
    inputs = None
    with _cache_lock:
        # 修订号、课表和冲突依据取同一个快照，避免并发导入或变更时混用新旧时间。
        with store._connect() as connection:
            connection.execute("BEGIN")
            stamp = connection.execute("SELECT value FROM meta WHERE key = ?", (TIMETABLE_REVISION_KEY,)).fetchone()
            revision = stamp["value"] if stamp else ""
            cached = _cached_timetables.get(store)
            if cached is None or revision != cached.revision:
                saved = connection.execute("SELECT value FROM meta WHERE key = ?", (TIMETABLE_META_KEY,)).fetchone()
                lessons = json.loads(saved["value"]) if saved and saved["value"] else []
                last_day = max((lesson["date"] for lesson in lessons), default="")
                cached = _CachedTimetable(revision, lessons, last_day)
            if cached.matches is None and cached.last_day >= now.date().isoformat():
                tasks, message_times = store.timetable_task_inputs(connection)
                timing_updates = approved_timing_sources(
                    store, {task["id"]: task["deadline"] for task in tasks}, connection=connection,
                )
                inputs = (tasks, message_times, timing_updates)
        if inputs is not None:
            tasks, message_times, timing_updates = inputs
            cached.matches = _find_matches(tasks, cached.lessons, message_times, timing_updates)
        _cached_timetables[store] = cached
    return {
        "ok": True,
        "lessons": cached.lessons,
        "conflicts": [conflict for ends_at, conflict in (cached.matches or ()) if ends_at >= now],
    }


def import_timetable(store: Store, csv_text: Any, *, preview: bool) -> dict[str, Any]:
    if type(preview) is not bool:
        raise ValueError("preview 必须是 true 或 false")
    lessons = parse_timetable_csv(csv_text)
    if preview:
        return {"ok": True, "lessons": lessons, "conflicts": []}
    store.meta_set(TIMETABLE_META_KEY, json.dumps(lessons, ensure_ascii=False))
    return timetable_overview(store)
