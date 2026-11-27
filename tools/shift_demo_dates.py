"""把演示数据的日期整体挪到今天。

演示包里的待办、消息、推送记录都是打包那天生成的绝对日期。换一天打开，
「今天」那几条就成了逾期，行程也排不出来。这个脚本只改日期字段，不动内容：
以库里最新一条消息的时间当作「种子那天」，算出与今天的整天差，再把所有
时间戳按同样的天数平移，时刻保持不变。

用法（在包的根目录）：
    noticehub.exe shift-demo                      # 平移配置里的数据目录（演示包就是 demo-data）
    noticehub.exe shift-demo --data-dir <目录>     # 指定别的数据目录
    python tools\\shift_demo_dates.py <数据目录>   # 源码树里跑

同一天重复跑不会叠加：库里记着上次平移到哪天，等于今天就直接跳过。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys
from pathlib import Path

STAMP_KEY = "demo_seed_shifted_to"
DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
# 表 → 存时间的列。正文（body / content）也算：摘要抬头里印着日期。
TEXT_COLUMNS = {
    "tasks": (
        "deadline", "created_at", "updated_at", "done_at", "snooze_until",
        "confirmed_at", "dismissed_at", "last_reminded_at",
    ),
    "messages": ("ts", "received_at"),
    "digests": ("window_start", "window_end", "created_at", "body"),
}
# 「已经发生过」的时刻：平移只挪日期、钟点不变，深夜种的种子换到早上打开就成了未来。
# 截止（deadline）和延后提醒（snooze_until）本来就在未来，不在这里夹。
PAST_COLUMNS = {
    "tasks": (
        "created_at", "updated_at", "done_at", "confirmed_at", "dismissed_at", "last_reminded_at",
    ),
    "messages": ("ts", "received_at"),
    "digests": ("window_start", "window_end", "created_at"),
}
STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?")


def _clamp_past(value: str, moment: str) -> str:
    """整条时间戳超过基准钟点就夹回去；正文里的日期不动。"""
    if not STAMP_RE.fullmatch(value.strip()) or value <= moment:
        return value
    return moment[: len(value)] if len(moment) >= len(value) else moment


def _shift_text(value: str, days: int) -> str:
    def repl(match: "re.Match[str]") -> str:
        try:
            day = dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return match.group(0)
        return (day + dt.timedelta(days=days)).isoformat()

    return DATE_RE.sub(repl, value)


def _shift_json(path: Path, keys: "tuple[str, ...]", days: int) -> bool:
    if not path.exists():
        return False
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    changed = False
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and DATE_RE.search(value):
            data[key] = _shift_text(value, days)
            changed = True
    if changed:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def shift_dates(
    data_dir: Path,
    today: "dt.date | None" = None,
    *,
    now: "dt.datetime | None" = None,
) -> int:
    """返回平移的天数；0 表示本来就是今天，什么都没动。

    `now` 只给用例注入用：判断「已经发生的时刻有没有跑到未来」要有个基准钟点。
    """
    data_dir = Path(data_dir)
    db_path = data_dir / "digest.sqlite3"
    if not db_path.exists():
        raise FileNotFoundError("找不到演示数据库：%s" % db_path)
    today = today or dt.date.today()
    moment = (now or dt.datetime.now()).isoformat(timespec="seconds")
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        row = connection.execute("SELECT value FROM meta WHERE key = ?", (STAMP_KEY,)).fetchone()
        same_day = bool(row and row[0] == today.isoformat())
        anchor_row = connection.execute("SELECT MAX(ts) FROM messages").fetchone()
        anchor = (anchor_row[0] or "")[:10]
        if not DATE_RE.fullmatch(anchor):
            raise ValueError("messages.ts 里没有可识别的日期，无法确定种子那天：%r" % anchor)
        days = (today - dt.date.fromisoformat(anchor)).days if not same_day else 0
        if days:
            for table, columns in TEXT_COLUMNS.items():
                names = {r[1] for r in connection.execute("PRAGMA table_info(%s)" % table)}
                for column in columns:
                    if column not in names:
                        continue
                    rows = connection.execute(
                        "SELECT rowid, %s FROM %s WHERE %s LIKE '%%____-__-__%%'" % (column, table, column)
                    ).fetchall()
                    for rowid, value in rows:
                        if not isinstance(value, str):
                            continue
                        moved = _shift_text(value, days)
                        if moved != value:
                            connection.execute(
                                "UPDATE %s SET %s = ? WHERE rowid = ?" % (table, column), (moved, rowid)
                            )
        # 同一天再跑也要夹：种子那天深夜写的时刻，今天早上打开照样在未来。
        for table, columns in PAST_COLUMNS.items():
            names = {r[1] for r in connection.execute("PRAGMA table_info(%s)" % table)}
            for column in columns:
                if column not in names:
                    continue
                rows = connection.execute(
                    "SELECT rowid, %s FROM %s WHERE %s > ?" % (column, table, column), (moment,)
                ).fetchall()
                for rowid, value in rows:
                    if not isinstance(value, str):
                        continue
                    clamped = _clamp_past(value, moment)
                    if clamped != value:
                        connection.execute(
                            "UPDATE %s SET %s = ? WHERE rowid = ?" % (table, column), (clamped, rowid)
                        )
        row = connection.execute("SELECT value FROM meta WHERE key = 'last_push_at'").fetchone()
        if row and isinstance(row[0], str):
            moved = _shift_text(row[0], days)
            # 种子里这个时间比最后一条消息晚（按「种子生成时刻」写的），平移后会落到今天之后。
            # 「最近一次推送」不能是未来，夹到最后一条消息那一刻。
            newest = connection.execute("SELECT MAX(ts) FROM messages").fetchone()[0] or ""
            if newest and moved > newest:
                moved = newest
            moved = _clamp_past(moved, moment)
            connection.execute(
                "UPDATE meta SET value = ? WHERE key = 'last_push_at'", (moved,)
            )
        connection.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (STAMP_KEY, today.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()
    _shift_json(data_dir / "campus_here.json", ("at",), days)
    for name in ("messages.jsonl", "digests.jsonl"):
        path = data_dir / name
        if path.exists():
            path.write_text(_shift_text(path.read_text(encoding="utf-8"), days), encoding="utf-8")
    return days


def main(argv: "list[str] | None" = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法：shift_demo_dates.py <数据目录>")
        return 2
    try:
        days = shift_dates(Path(args[0]))
    except (FileNotFoundError, ValueError) as error:
        print("演示日期没平移：%s" % error)
        return 1
    print("演示数据日期已对齐今天（平移 %+d 天）" % days if days else "演示数据日期就是今天，未改动")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())