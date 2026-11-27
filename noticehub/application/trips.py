"""行程：把散着的事按地点聚成「一次出门」。

这一层刻意不碰模型。地点识别有规则兜底，聚类、排序、步行时间、截止校验
全是本地计算，所以模型连不上时行程依旧排得出来——界面上唯一受影响的是
对话那一栏，不是行程本身。

输入都是普通 dict（待办来自 Store，地点来自 campus.py），输出也是 dict，
方便直接丢给 HTTP 层。
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Iterable, Sequence

from noticehub.application.campus import match_place, route_room
from noticehub.application.campus_roads import _polyline_length, road_leg

WALK_M_PER_MIN = 70.0      # 含进楼、找教室、等电梯，比纯步行速度略保守
DWELL_MIN = 10             # 每件事在楼里停留的默认分钟数
DAY_START = "08:00"
# 一天排到几点：19:00 太早——下课之后才是学生真能出门的那一段，晚饭后的取快递、
# 还书、跑步全被砍掉，排出来只剩一趟（用户 11-24：这数据不仿真）。
DAY_END = "21:30"
MIN_WINDOW_MIN = 25        # 短于这个数的空隙不值得专门跑一趟
# 用户自己拖进行程的那一站不受 DAY_END 约束：他既然亲手排了，就把这一趟走到这里为止，
# 不把别的站挤出去，也不单独另起一趟（那看起来像「我拖进来的一下跑到第二趟去了」）。
FORCED_DAY_END = "23:30"

# 「没说地点」那一栏的口径：超过这个天数的旧通知不再堆进来，
# 上限之外的不悄悄丢掉，而是标 truncated 让界面自己说「还有 N 件」。
PLACELESS_WINDOW_DAYS = 30
UNSCHEDULED_CAP = 200

# 没排进今天的每一件都要给个机器可读的理由，界面按这个分组，
# 不再去 match 中文的 reason 文案。
FUTURE_DEADLINE = "future_deadline"
NO_PLACE = "no_place"
NO_WINDOW = "no_window"
NO_TIME_LEFT = "no_time_left"

_FINISHED = frozenset({"done", "dismissed", "expired"})


def _clock_minutes(text: str) -> int:
    return int(text[:2]) * 60 + int(text[3:])


def _minutes_clock(minutes: int) -> str:
    minutes = max(0, min(24 * 60 - 1, int(minutes)))
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def _parse_deadline(value: Any) -> dt.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _distance(a: dict[str, Any], b: dict[str, Any]) -> float:
    return math.hypot(float(a["x"]) - float(b["x"]), float(a["y"]) - float(b["y"]))


def _walk_minutes(metres: float, speed: float = WALK_M_PER_MIN) -> int:
    if metres <= 0:
        return 0
    return max(1, int(math.ceil(metres / max(1.0, speed))))


def _xy(place: dict[str, Any] | None) -> tuple[float, float] | tuple[()]:
    """地点字典 -> 米制坐标；没有地点给 None，有地点但缺坐标给空元组（让画线那边报缺数据）。"""
    if place is None:
        return None
    if "x" not in place or "y" not in place:
        return ()
    return (float(place["x"]), float(place["y"]))


# 超过这些站就不给每段跑路网 A*，整趟按直线——行程面板和路线工具共用这一条门槛，
# 不然一趟十几站时面板按折线、聊天按直线，同一个行程两个数。
MAX_ROUTED_STOPS = 13

# 一段腿的距离是哪来的。地图路层里登记的道路很少，多数腿是格子避让建筑水面绕出来的，
# 所以「沿校园道路」只在真走登记道路时说，其余按实际说，别一律叫路网。
VIA_ROAD = "沿校园道路"
VIA_PATH = "沿可通行路径（避让建筑与水面）"
VIA_STRAIGHT = "直线估算"


def walked(
    one: dict[str, Any],
    two: dict[str, Any],
    *,
    can_route: bool = True,
    cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] | None = None,
) -> tuple[float, dict[str, Any] | None]:
    """这一腿走起来有多远：接上路网按折线长度，接不上才按直线。

    路线工具和行程面板都走这一个函数——地图画的是折线，数字就得是那条折线的长度，
    否则同一对楼在聊天里和面板上是两个数。cache 用来让同一对点只算一次。
    """
    key = (str(one.get("id") or ""), str(two.get("id") or ""))
    if cache is not None and key in cache:
        return cache[key]
    crow = _distance(one, two)
    road = None
    metres = crow
    if can_route:
        detail: list[dict[str, Any]] = []
        road = road_leg(_xy(one), _xy(two), detail)
        path = road.get("path") or []
        if not road["degraded"] and len(path) >= 2:
            metres = _polyline_length(path)
        # 说清这段距离是哪来的：登记道路、避让建筑水面的格子路、还是只能按直线估。
        # 地图上的路层里 pedestrian 只有 1 条，多数腿其实是格子绕出来的——不能一律说「路网」。
        if road["degraded"] or len(path) < 2:
            road["via"] = VIA_STRAIGHT
        elif road.get("mode") == "graph":
            road["via"] = VIA_ROAD
        else:
            road["via"] = VIA_PATH
    answer = (metres, road)
    if cache is not None:
        cache[key] = answer
    return answer


def free_windows(
    lessons: Sequence[dict[str, Any]], day_end: str = DAY_END, start: str = DAY_START
) -> list[dict[str, Any]]:
    """今天的可用时间窗：把课表挖掉之后剩下的整段空隙。

    没有课表就等于整天可用——排程会退化成「不撞课」而不是报错。
    `start` 是这一天的起点（默认 08:00）：用户说「下午」就从 13:30 起算，
    上午那份空隙不再算数，否则排出来的第一趟还是早上。
    返回 [{"start": "09:40", "end": "12:00", "minutes": 140}, ...]
    """
    cursor = _clock_minutes(start)
    limit = _clock_minutes(day_end)
    windows: list[dict[str, Any]] = []
    for lesson in sorted(lessons, key=lambda item: item["start"]):
        begin = _clock_minutes(lesson["start"])
        finish = _clock_minutes(lesson["end"])
        if begin - cursor >= MIN_WINDOW_MIN:
            windows.append(_window(cursor, begin))
        cursor = max(cursor, finish)
    if limit - cursor >= MIN_WINDOW_MIN:
        windows.append(_window(cursor, limit))
    return windows


def _window(start: int, end: int) -> dict[str, Any]:
    return {"start": _minutes_clock(start), "end": _minutes_clock(end), "minutes": end - start}


def last_lesson_place(lessons: Sequence[dict[str, Any]], pois: list[dict[str, Any]]) -> dict[str, Any] | None:
    """起点 = 今天最后一节课的楼。下课直接走，比回宿舍再出发省一趟。"""
    for lesson in sorted(lessons, key=lambda item: item["start"], reverse=True):
        place = match_place(str(lesson.get("place") or ""), pois)
        if place:
            return place
    return None


def _poi_open(poi: dict[str, Any]) -> tuple[int, int] | None:
    text = str(poi.get("open") or "")
    if len(text) != 11 or text[5] != "-":
        return None
    try:
        return _clock_minutes(text[:5]), _clock_minutes(text[6:])
    except ValueError:
        return None


def _order_stops(stops: list[dict[str, Any]], origin: dict[str, Any] | None) -> list[dict[str, Any]]:
    """最近邻排序：从起点出发，每次去剩下的最近一个。人少点也少，够用。"""
    remaining = list(stops)
    ordered: list[dict[str, Any]] = []
    cursor = origin
    while remaining:
        if cursor is None:
            nxt = remaining.pop(0)
        else:
            nxt = min(remaining, key=lambda item: _distance(cursor, item["place"]))
            remaining.remove(nxt)
        ordered.append(nxt)
        cursor = nxt["place"]
    return ordered


def _apply_manual_order(
    stops: list[dict[str, Any]], origin: dict[str, Any] | None, order: Sequence[str]
) -> list[dict[str, Any]]:
    """用户手排的站序优先。

    标题按原样比（不猜别名）；名单里已经不存在的标题自然匹配不上，直接跳过不报错；
    没被排到的（新加的、别的日期排过的）按原来的最近邻补在后面，起点接着最后一站。
    """
    rank: dict[str, int] = {}
    for index, title in enumerate(order or ()):
        rank.setdefault(str(title), index)
    if not rank:
        return _order_stops(stops, origin)
    pinned = [stop for stop in stops if str(stop["title"]) in rank]
    rest = [stop for stop in stops if str(stop["title"]) not in rank]
    pinned.sort(key=lambda stop: rank[str(stop["title"])])
    tail = _order_stops(rest, pinned[-1]["place"] if pinned else origin)
    return pinned + tail


def _task_created(task: dict[str, Any]) -> dt.datetime | None:
    """任务是什么时候进来的：created_at 优先，退回 received_at，都 没有 就 None。"""
    for field in ("created_at", "received_at"):
        parsed = _parse_deadline(task.get(field))
        if parsed is not None:
            return parsed
    return None


def _collect_candidates(
    tasks: Iterable[dict[str, Any]], pois: list[dict[str, Any]], now: dt.datetime, today: dt.date
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int], int]:
    """挑出今天排得进的事，剩下的一一说明为什么没排进去。

    返回 (usable, unscheduled, counts, total_unscheduled)：
    counts 按真实总数算（不受 UNSCHEDULED_CAP 截断影响），
    total_unscheduled 是截断前那一栏本来有多少件，界面好写「还有 N 件没列出来」。
    """
    usable: list[dict[str, Any]] = []
    unscheduled: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    window_cutoff = now - dt.timedelta(days=PLACELESS_WINDOW_DAYS)

    def _record(code: str, entry: dict[str, Any]) -> None:
        entry["reason_code"] = code
        counts[code] = counts.get(code, 0) + 1
        unscheduled.append(entry)

    for task in tasks:
        if str(task.get("status") or "") in _FINISHED or task.get("done"):
            continue
        summary = str(task.get("summary") or "").strip()
        if not summary:
            continue
        deadline = _parse_deadline(task.get("deadline"))
        if deadline and deadline.date() > today:
            _record(FUTURE_DEADLINE, {
                "task_id": task.get("id"),
                "title": summary,
                "reason": "安排在 %s，不排入今天的行程" % deadline.date().isoformat(),
                "deadline": str(task.get("deadline") or ""),
            })
            continue
        # 先信用户标过的地点：place_hint 存的是地点 id，先按 id 精确认，认不出再退回
        # 文本匹配（万一库里存的是名称）。都不中才从标题里猜。
        hint = str(task.get("place_hint") or "").strip()
        place = _poi_by_id(pois, hint) if hint else None
        if place is None and hint:
            place = match_place(hint, pois)
        place_source = "hint" if place is not None else None
        if place is None:
            place = match_place(summary, pois)
            place_source = "text" if place is not None else None
        if place is None:
            # 没认出地点的旧通知不无限堆着：太久以前、还得猜是哪天的事再说也没意义。
            # 有地点的事不受窗口限制——它排在哪天是明确的，不该因为来得早就被吞。
            created = _task_created(task)
            if created is not None and created < window_cutoff:
                continue
            _record(NO_PLACE, {
                "task_id": task.get("id"),
                "title": summary,
                "reason": "没认出地点",
                "deadline": str(task.get("deadline") or ""),
            })
            continue
        usable.append(
            {
                "task_id": task.get("id"),
                "title": summary,
                "room": route_room(summary),
                "place": place,
                "place_source": place_source,
                "deadline": deadline,
                "deadline_text": str(task.get("deadline") or ""),
                "overdue": bool(deadline and deadline < now),
                "kind": "task",
            }
        )
    usable.sort(
        key=lambda item: (
            item["deadline"] is None,
            item["deadline"] or dt.datetime.max,
            str(item["title"]),
        )
    )
    total = len(unscheduled)
    return usable, unscheduled[:UNSCHEDULED_CAP], counts, total


def _poi_by_id(pois: list[dict[str, Any]], poi_id: str) -> dict[str, Any] | None:
    """按 id 精确找一个地点——place_hint 存的是 id，不能拿去走子串匹配。"""
    wanted = str(poi_id or "").strip()
    if not wanted:
        return None
    for poi in pois:
        if str(poi.get("id") or "") == wanted:
            return poi
    return None


def _group_by_zone(stops: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    zones: dict[str, list[dict[str, Any]]] = {}
    for stop in stops:
        zones.setdefault(str(stop["place"].get("zone") or "未分区"), []).append(stop)
    return [zones[key] for key in sorted(zones)]


def _group_with_manual(
    stops: list[dict[str, Any]], manual: Sequence[Sequence[str]] = ()
) -> list[list[dict[str, Any]]]:
    """拖过的那几趟按用户摆的来，没人动过的仍按区域自动分趟。

    常做的事本来就不属于哪个区：出门一趟顺手把饭吃了才合人之常情，
    所以拖进别的区的趟就留在那趟，不再按 place.zone 拆回去。
    """
    rank: dict[str, int] = {}
    for index, names in enumerate(manual or ()):
        for name in names:
            rank.setdefault(str(name), index)
    if not rank:
        return _group_by_zone(stops)
    buckets: dict[int, list[dict[str, Any]]] = {}
    rest: list[dict[str, Any]] = []
    for stop in stops:
        index = rank.get(str(stop.get("title") or ""))
        if index is None:
            rest.append(stop)
        else:
            buckets.setdefault(index, []).append(stop)
    return [buckets[index] for index in sorted(buckets)] + _group_by_zone(rest)


def _deadline_first(
    stops: list[dict[str, Any]], origin: dict[str, Any] | None, day: dt.date
) -> list[dict[str, Any]]:
    """今天有截止时间的那几件先走（早的先走），其余的照最近邻接在后面。"""
    must = [stop for stop in stops if stop.get("deadline") and stop["deadline"].date() == day]
    rest = [stop for stop in stops if stop not in must]
    must.sort(key=lambda stop: stop["deadline"])
    return must + _order_stops(rest, must[-1]["place"] if must else origin)


def _build_trip(
    stops: list[dict[str, Any]],
    *,
    origin: dict[str, Any] | None,
    start_minutes: int,
    limit_minutes: int,
    day: dt.date,
    speed: float,
    order: Sequence[str] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """排一趟：时间顺序定了就排进去，塞不下的兜底始终是空的。"""
    ordered = _apply_manual_order(stops, origin, order)
    # 写着今天几点前办完的，先走。用户手排过的顺序不碰：那是他自己定的。
    if not order:
        ordered = _deadline_first(ordered, origin, day)
    cursor_place = origin
    # 起点单独记下来：cursor_place 往下会被改成最后一站，回头就不知道这趟从哪出发了。
    from_place = origin
    cursor = start_minutes
    walk_total = 0.0
    placed: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    warnings: list[str] = []
    # 同一对楼只量一次：走的距离和画给地图的折线出自同一个结果，不会两个数打架。
    legs: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
    can_route = len(ordered) <= MAX_ROUTED_STOPS

    for stop in ordered:
        road = None
        if cursor_place is not None:
            metres, road = walked(cursor_place, stop["place"], can_route=can_route, cache=legs)
            walk_total += metres
            cursor += _walk_minutes(metres, speed)
        else:
            # 还没确定从哪出发：这腿没有起点，照旧让画线那边报缺起点，距离不计。
            road = road_leg(_xy(cursor_place), _xy(stop["place"]))
        dwell = int(stop.get("minutes") or DWELL_MIN)
        open_window = _poi_open(stop["place"])
        arrives_minutes = cursor
        leave = cursor + dwell
        if open_window and leave > open_window[1]:
            warnings.append("%s 的办事窗口到 %s 就关，这趟可能会白跑" % (
                stop["place"]["name"], _minutes_clock(open_window[1])))
        deadline_minutes = None
        if stop["deadline"] and stop["deadline"].date() == day:
            deadline_minutes = stop["deadline"].hour * 60 + stop["deadline"].minute
        # 每站停多久都是假定的，拿假定的时长反推「今天办不完」会直接吞掉用户的事
        # （11-24 用户报的就是「改了时间，还书直接没了」）。所以截止时间只用来提醒，
        # 出门时段也不再封顶：时间顺序对了就排进去，晚了就把几点到讲清楚。
        if deadline_minutes is not None and arrives_minutes > deadline_minutes:
            warnings.append("「%s」要求 %s 前办完，这一趟最快 %s 才到" % (
                stop["title"], _minutes_clock(deadline_minutes), _minutes_clock(arrives_minutes)))
        placed.append(
            {
                "kind": stop.get("kind", "task"),
                "task_id": stop.get("task_id"),
                "title": stop["title"],
                "room": stop.get("room", ""),
                "place_id": stop["place"]["id"],
                "place_source": stop.get("place_source") or "text",
                "place": stop["place"]["name"],
                "zone": stop["place"].get("zone") or "",
                "arrive": _minutes_clock(arrives_minutes),
                "leave": _minutes_clock(leave),
                "minutes": dwell,
                "why": _why(stop, cursor_place, origin, first=not placed),
                # 这一站从上一站怎么走过来：接上路网给折线，接不上就直说按直线示意。
                "road": road,
            }
        )
        cursor = leave
        cursor_place = stop["place"]

    trip = {
        "zone": _major_zone(placed),
        "start_at": placed[0]["arrive"] if placed else _minutes_clock(start_minutes),
        "end_at": placed[-1]["leave"] if placed else _minutes_clock(start_minutes),
        # 这一趟从哪栋楼出发：地图画折线要知道起点，不然只画得出楼与楼之间的直线段。
        "from_place": from_place["id"] if from_place is not None else None,
        "stops": placed,
        "distance_m": int(round(walk_total)),
        "walk_minutes": _walk_minutes(walk_total, speed),
        "ok": bool(placed),
        "last_place": cursor_place,
    }
    return trip, overflow, warnings


def _dedupe_titles(stops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按标题去重，留第一条。标题是行程里唯一能对上人的东西（待办和常做事项都没有同一个 id）。"""
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for stop in stops:
        title = str(stop.get("title") or "").strip()
        if title and title in seen:
            continue
        if title:
            seen.add(title)
        kept.append(stop)
    return kept


def _major_zone(placed: list[dict[str, Any]]) -> str:
    """一趟的区按多数站算：跨区拖进来一站，不该把整趟的名字改掉。同票取最先出现的那个。"""
    counts: dict[str, int] = {}
    for stop in placed:
        key = str(stop.get("zone") or "")
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    return max(counts, key=lambda key: counts[key])


def _why(    stop: dict[str, Any],
    previous: dict[str, Any] | None,
    origin: dict[str, Any] | None,
    *,
    first: bool = False,
) -> str:
    """界面上的「为什么先来这里」。只用算出来的事实，不写形容词。"""
    if previous is None:
        if origin is not None:
            return "从这里出发：你今天最后一节课在这栋楼"
        return "第一站：没有课表，从默认起点算起"
    metres = int(round(_distance(previous, stop["place"])))
    if metres == 0:
        if first and origin is not None:
            return "就在下课的这栋楼里，顺路先办"
        return "同一栋楼里还有一件，办完再一起走"
    return "接着走 %d 米，比再跑一趟省一次往返" % metres


def plan_day(
    tasks: Iterable[dict[str, Any]],
    *,
    pois: list[dict[str, Any]],
    lessons: Sequence[dict[str, Any]] = (),
    routines: Sequence[dict[str, Any]] = (),
    extra: Sequence[dict[str, Any]] = (),
    skip: Sequence[str] = (),
    order: Sequence[str] = (),
    groups: Sequence[Sequence[str]] = (),
    here: dict[str, Any] | None = None,
    today: dt.date | None = None,
    now: dt.datetime | None = None,
    day_end: str = DAY_END,
    day_start: str = DAY_START,
    speed: float = WALK_M_PER_MIN,
) -> dict[str, Any]:
    """排今天的行程。纯函数：同样的输入永远同样的输出。

    `here` 是用户自己标的「我现在在哪」：标了就从这儿出发，比按课表猜准。
    `day_start` 是这一天几点开始排（默认 08:00）：用户说「下午」就传 13:30，
    上午那份空隙不再算，排出来的第一趟才真是下午。
    """
    today = today or (now or dt.datetime.now()).date()
    now = now or dt.datetime.now()
    weekday = today.isoweekday()
    today_lessons = [item for item in lessons if int(item.get("weekday") or 0) == weekday]
    windows = free_windows(today_lessons, day_end=day_end, start=day_start)
    origin = here or last_lesson_place(today_lessons, pois)

    usable, unscheduled, unscheduled_counts, unscheduled_total = _collect_candidates(
        tasks, pois, now, today
    )

    # 用户自己拖进行程的那几站：必须出现在行程里。已经在候选里的（常做事项、待办）
    # 只记个名字，别排成两站；都不在才补一条候选。
    forced: set[str] = set()
    scheduled_titles = {str(stop.get("title") or "").strip() for stop in usable}
    for item in extra:
        title = " ".join(str(item.get("title") or "").split()) or "顺路办"
        place = match_place(str(item.get("place") or ""), pois) or match_place(title, pois)
        if place is None:
            continue
        forced.add(title)
        if title in scheduled_titles:
            continue
        scheduled_titles.add(title)
        usable.append(
            {
                "task_id": None,
                "title": title,
                "room": "",
                "place": place,
                "deadline": None,
                "deadline_text": "",
                "overdue": False,
                "kind": "routine",
                "minutes": int(item.get("minutes") or DWELL_MIN),
            }
        )

    for item in routines:
        place = match_place(str(item.get("place") or ""), pois)
        if place is None:
            continue
        usable.append(
            {
                "task_id": None,
                "title": str(item.get("title") or "顺路办"),
                "room": "",
                "place": place,
                "deadline": None,
                "deadline_text": "",
                "overdue": False,
                "kind": "routine",
                "minutes": int(item.get("minutes") or DWELL_MIN),
            }
        )

    # 用户说过「这一站今天不用去」：从候选里拿掉，别让它又从待办或常做事项里冒回来。
    if skip:
        dropped = {str(name).strip() for name in skip if str(name).strip()}
        usable = [stop for stop in usable if str(stop.get("title") or "").strip() not in dropped]

    # 同一件事只排一站：待办、常做事项、手加的那条常常撞同一个标题
    # （「第一餐厅 吃饭」既是常做事项又被拖进来一次，排出来就是两趟一样的）。
    usable = _dedupe_titles(usable)

    grouped = _group_with_manual(usable, groups)
    trips: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    warnings: list[str] = []

    # 只在「最后一节课之后」的窗口里排出门：课间跑出去办事的风险是迟到，
    # 产品不该主动建议这种事。没有课表时整段白天都算可用。
    anchor = None
    if today_lessons:
        anchor = max(_clock_minutes(item["end"]) for item in today_lessons)
    segments = [
        item for item in windows if anchor is None or _clock_minutes(item["start"]) >= anchor
    ] or windows[-1:]

    seg_index = 0
    cursor_place = origin
    cursor = _clock_minutes(segments[0]["start"]) if segments else 0

    for group in grouped:
        while seg_index < len(segments):
            limit = _clock_minutes(segments[seg_index]["end"])
            # 用户今天亲手拖过东西，就不再按 19:00 收工：拖进来的那一趟排到 23:30，
            # 排在它后面的几趟也得有地方站。以前只放宽被拖的那一趟，后面的整组被
            # 19:00 这条线判成「今天没排进」，用户看到的就是「我拖进来一件，
            # 之前的行程就没了」（11-24 报的）。
            if forced:
                limit = max(limit, _clock_minutes(FORCED_DAY_END))
            trip, spill, notes = _build_trip(
                group,
                origin=cursor_place,
                start_minutes=cursor,
                limit_minutes=limit,
                day=today,
                speed=speed,
                order=order,
            )
            if trip["ok"]:
                warnings.extend(notes)
                cursor_place = trip.pop("last_place")
                trips.append(trip)
                cursor = _clock_minutes(trip["end_at"]) + 5
                for stop in spill:
                    overflow.append(
                        {
                            "task_id": stop.get("task_id"),
                            "title": stop["title"],
                            "place": stop["place"]["name"],
                            "reason": stop.get("overflow_reason") or "这一趟塞不下，建议明天上午或提前出发",
                        }
                    )
                break
            trip.pop("last_place", None)
            seg_index += 1
            if seg_index < len(segments):
                cursor = _clock_minutes(segments[seg_index]["start"])
                cursor_place = origin
        else:
            reason = "今天没有够长的时间窗" if not segments else "这一趟塞不下，建议明天上午或提前出发"
            for stop in group:
                overflow.append(
                    {
                        "task_id": stop.get("task_id"),
                        "title": stop["title"],
                        "place": stop["place"]["name"],
                        "reason": stop.get("overflow_reason") or reason,
                    }
                )

    # 用户自己拖进来的那一站，塞不进当天的空档也得出现：单独排一趟，并说清它排到了几点。
    # 不这么做的话，拖一下只换来一句「今天没排进行程」，等于把用户的操作用通知退回去。
    if forced and overflow:
        slots = {str(stop.get("title") or "").strip(): stop for stop in usable}
        for entry in list(overflow):
            title = str(entry.get("title") or "").strip()
            stop = slots.get(title)
            if title not in forced or stop is None:
                continue
            trip, _spill, _notes = _build_trip(
                [stop],
                origin=cursor_place,
                start_minutes=cursor,
                limit_minutes=_clock_minutes(FORCED_DAY_END),
                day=today,
                speed=speed,
            )
            if not trip.get("ok"):
                continue
            trip.pop("last_place", None)
            trips.append(trip)
            cursor_place = stop["place"]
            cursor = _clock_minutes(trip["end_at"]) + 5
            overflow.remove(entry)
            warnings.append(
                "「%s」是你拖进来的，排在 %s，比今天剩下的空档晚了一点" % (title, trip["start_at"])
            )

    checks = _checks(today_lessons, origin, windows, here, start=day_start)
    return {
        "date": today.isoformat(),
        "weekday": weekday,
        "origin": None if origin is None else {
            "id": origin["id"], "name": origin["name"], "zone": origin.get("zone") or ""
        },
        "windows": windows,
        "trips": trips,
        "unscheduled": unscheduled,
        "overflow": overflow,
        "warnings": warnings,
        "checks": checks,
        "counts": {
            "trips": len(trips),
            "stops": sum(len(trip["stops"]) for trip in trips),
            "distance_m": sum(trip["distance_m"] for trip in trips),
            "unscheduled": unscheduled_counts,
        },
        # 没排进去的那一栏超过上限就被截断了：界面照 counts 里的真实总数写
        # 「还有 N 件没列出来」，不用自己去数截断后的列表。
        "truncated": unscheduled_total > UNSCHEDULED_CAP,
        "unscheduled_total": unscheduled_total,
    }


def _checks(
    lessons: Sequence[dict[str, Any]],
    origin: dict[str, Any] | None,
    windows: list[dict[str, Any]],
    here: dict[str, Any] | None = None,
    start: str = DAY_START,
) -> list[str]:
    lines: list[str] = []
    if lessons:
        lines.append("今天的课：%d 节，最晚一节 %s 下课" % (
            len(lessons), sorted(lessons, key=lambda item: item["end"])[-1]["end"]))
    elif start == DAY_START:
        lines.append("今天没课，整天可用")
    if start != DAY_START:
        # 只说「整天可用」是说谎：上午那段根本没用来排。
        lines.append("%s 才开始排，上午的空隙不算" % start)
    if here is not None:
        lines.append("起点是你标的「%s」，路线从这儿算" % here["name"])
    elif origin is not None:
        lines.append("起点用最后一节课的 %s，不用先回宿舍；说一句「我在XX楼」就改从你在的地方算" % origin["name"])
    else:
        lines.append("还没说你人在哪：说一句「我在图书馆」，路线就按你在的位置重排")
    if not windows:
        lines.append("今天没有够长的时间窗，可能排不出行程")
    # 每趟「几件、走路几分钟、几点出发」不在这里重复：这些数每趟抬头里都有
    # （trip.start_at + walk_minutes + stops），说两遍只会把页脚堆成一大坨字。
    return lines
