"""事件结构化提取。

输入一段中文文本，输出**候选事件**：
``{"when_start", "when_end", "where", "what", "confidence"}``。

两条路径，输出结构完全一致：
* :func:`extract_events` 纯规则、不联网，常见句式够用；
* :func:`extract_events_llm` 问一次模型，规则没抽到时补位；模型不可用、返回非
  JSON、字段缺失、时间解析失败一律返回空列表，绝不把异常抛给调用方。

边界，别越：
* 只读——不写库、不写日历、不发推送（写入要用户确认后走现有 API）；
* 规则路径的时间解析是这里唯一有点分量的东西：覆盖 今天/明天/后天、周X/下周X、
  几月几号、上午/下午/晚上/中午、3点/三点半/15:00、``X点到Y点结束``；
  文本里没写年份时按「没过期就今年，过期就明年」定年。
"""

from __future__ import annotations

import calendar
import copy
import datetime as dt
import difflib
import json
import math
import logging
import re
import time
from typing import Any, Mapping, Sequence

from noticehub.application.event_cost import mark_uncacheable, normalize_text, run_request
from noticehub.ingest.attachments import chat_completion
from noticehub.platform import tracing
from noticehub.platform.jsonutil import first_json_array
from noticehub.platform.timeutil import now_local, parse_iso

LOGGER = logging.getLogger(__name__)

CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}

# 可解释的证据分，不是校准后的概率。档间差为 0.35。
LEVEL_WEIGHTS = {"low": 0.10, "medium": 0.45, "high": 0.80}  # 置信档是主信号。
TIME_WEIGHT = 0.10  # 时间能安排截止，权重高于地点。
PLACE_WEIGHT = 0.05  # 地点让事项更易执行。
SHORT_PENALTY = 0.05  # what 过短，正文证据较弱。
MIN_BODY_LENGTH = 8  # 沿用原有正文长度门槛。
ABS_DATE_WEIGHT = 0.10  # 月日明示，日期证据最强。
WEEK_DATE_WEIGHT = 0.05  # 星期需要参考周，日期证据次之。
CLOCK_DATE_WEIGHT = 0.0  # 只有钟点或未识别的日期模式不加分。
NEAR_DEADLINE_WEIGHT = 0.05  # 截止动词靠近要素时关系更明确。
DEADLINE_MAX_GAP = 12  # 两个命中之间最多隔 12 字。
OUTSIDE_TIME_PENALTY = 0.10  # 过远时间仍可留作候选，但证据降权。
INBOX_WEIGHTS = {"notice": 0.05, "suspect": 0.0, "noise": -0.10}  # 只认显式收件箱裁决。
# A=0.15+0.30×0.20=0.21，B=0.05+0.30×0.20=0.11；总跨度 0.32 < 0.35。
SIGNAL_SCALE = 0.30  # 缩放新增四路信号，保证相邻档位不交叉。


def score_event(
    event: Mapping[str, Any], text: str = "", *, now: dt.datetime | None = None, verdict: str = "",
) -> float:
    """用事件及可用上下文打分，原始五键不变。"""
    level = str(event.get("confidence") or "low").lower()
    score = LEVEL_WEIGHTS.get(level, LEVEL_WEIGHTS["low"])
    start, end = event.get("when_start"), event.get("when_end")
    what = str(event.get("what") or "").strip()
    score += TIME_WEIGHT * bool(start or end)
    score += PLACE_WEIGHT * bool(str(event.get("where") or "").strip())
    score -= SHORT_PENALTY * (len(what) < MIN_BODY_LENGTH)
    signals = INBOX_WEIGHTS.get(verdict, 0.0)
    if text:
        signals += _date_weight(bool(start or end), text)
        if _near_deadline(text, what, bool(start or end)):
            signals += NEAR_DEADLINE_WEIGHT
    if start or end:
        reference = now_local() if now is None else now
        if reference.tzinfo is not None:
            reference = reference.astimezone().replace(tzinfo=None)
        for raw in (start, end):
            when = parse_iso(raw) if raw else None
            if when is not None and not reference - 2 * _LLM_TIME_WINDOW <= when <= reference + _LLM_TIME_WINDOW:
                signals -= OUTSIDE_TIME_PENALTY
                break
    return round(min(1.0, max(0.0, score + SIGNAL_SCALE * signals)), 4)


def score_events(
    events: Sequence[Mapping[str, Any]], text: str = "", *,
    now: dt.datetime | None = None, verdict: str = "",
) -> list[dict[str, Any]]:
    """复制候选事件并附分，顺序与长度不变。"""
    if not events:
        return []
    reference = now_local() if now is None else now
    return [dict(event, score=score_event(event, text, now=reference, verdict=verdict)) for event in events]


def _date_weight(has_time: bool, text: str) -> float:
    """按日期证据强度给分：月日明示 > 星期 > 只有钟点。"""
    if not has_time:
        return 0.0
    if _MONTH_DAY_RE.search(text):
        return ABS_DATE_WEIGHT
    if _WEEK_RE.search(text):
        return WEEK_DATE_WEIGHT
    return CLOCK_DATE_WEIGHT


def _near_deadline(text: str, what: str, has_time: bool) -> bool:
    """保留事项锚点，并按时间词与截止动词之间的字数判近。"""
    if not what and not has_time:
        return False
    deadline = next((pos for word in _DEADLINE_WORDS if (pos := text.find(word)) >= 0), None)
    if deadline is None:
        return False
    anchor = text.find(what) if what else -1
    if anchor >= 0 and abs(anchor - deadline) <= DEADLINE_MAX_GAP:
        return True
    if not has_time:
        return False

    spans = [(start, end) for _, _, start, end in _clocks(text)]
    for pattern in (_MONTH_DAY_RE, _WEEK_RE, _RELATIVE_RE, _BARE_DAY_RE):
        spans.extend(hit.span() for hit in pattern.finditer(text))
    for start, end in spans:
        token = text[start:end]
        start += len(token) - len(token.lstrip())
        end -= len(token) - len(token.rstrip())
        for word in _DEADLINE_WORDS:
            left = max(0, start - DEADLINE_MAX_GAP - len(word))
            right = end + DEADLINE_MAX_GAP + len(word)
            if text.find(word, left, right) >= 0:
                return True
    return False


def _unit_score(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("分值和阈值必须是 0 到 1 的有限数字")
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError("分值和阈值必须是 0 到 1 的有限数字")
    return float(value)


def promotion_rate(scores: Sequence[float], threshold: float) -> float:
    """给定分值集合中 score >= threshold 的比例；空集合返回 0。"""
    threshold = _unit_score(threshold)
    values = [_unit_score(score) for score in scores]
    return sum(score >= threshold for score in values) / len(values) if values else 0.0

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_WEEKDAYS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}

# 相对日：词 -> 天数偏移
_RELATIVE_DAYS = {
    "大后天": 3, "后天": 2, "明天": 1, "明日": 1, "明早": 1, "明晨": 1, "明晚": 1,
    "今天": 0, "今日": 0, "今早": 0, "今晚": 0,
}

# 已经发生过的说法：整句不再当未来事件（宁可漏，不可错）。
_PAST_MARKERS = (
    "上次", "上回", "上上周", "上周", "昨天", "昨日", "前天", "上个月", "去年",
    "已经", "早就", "已结束", "结束了", "开完了", "开完了",
)

_DEADLINE_WORDS = ("截止", "提交", "交作业", "交表", "上报", "报名", "填表", "交材料", "前交", "之前交", "月底")
# 「二十八号之前」这类裸日序只有配截止语境才当日期；「之前」单独出现（“之前说过”）不算。
_DEADLINE_BEFORE_RE = re.compile(r"[号日]\s*(?:之?前)(?![后头])")

_VERBS = (
    "开会", "集合", "上课", "面试", "报到", "考试", "聚餐", "答辩", "体检", "培训",
    "讲座", "打球", "报名", "交作业", "提交", "截止", "见面", "见", "参加", "补课",
    "值班", "升旗", "演练", "比赛", "汇报", "签到", "活动",
)

_PERIODS = (
    "凌晨", "早晨", "早上", "上午", "中午", "下午", "傍晚", "晚上", "夜里", "晚",
)

_PERIOD_DEFAULT_HOUR = {
    # 「早上」无钟点时按上午口径落 9 点（「早八」这类显式口语钟点走 _ZAO_CLOCK_RE，不受影响）。
    "凌晨": 6, "早晨": 7, "早上": 9, "上午": 9, "中午": 12,
    "下午": 14, "傍晚": 18, "晚上": 19, "夜里": 20, "晚": 19,
}

_CLOCK_RE = re.compile(
    r"(?P<hour>\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*"
    r"(?:点|时|[:：])\s*"
    r"(?P<minute>\d{1,2}|[零〇一二两三四五六七八九十]{1,3}|半|一刻|三刻|整)?"
)
# 口语钟点「早八」＝早上八点：只认「早+数字」这一形态，「早上/早晨」不命中。
_ZAO_CLOCK_RE = re.compile(r"(?<![早凌])早(?P<hour>[一二两三四五六七八九十]|\d{1,2})(?![点时\d分刻])")
_RELATIVE_RE = re.compile("|".join(sorted(_RELATIVE_DAYS, key=len, reverse=True)))
_WEEK_RE = re.compile(r"(?P<prefix>下周|本周|这周|下下|下个|这个)?\s*(?:周|星期|礼拜)(?P<day>[一二三四五六日天])")
_MONTH_DAY_RE = re.compile(
    r"(?:(?P<year>20\d{2})\s*年\s*)?"
    r"(?P<month>\d{1,2}|[一二三四五六七八九十]{1,2})\s*[月/-]\s*"
    r"(?P<day>\d{1,2}|[一二三四五六七八九十]{1,3})\s*[日号]?"
)
# 「月底前」：前面不许紧跟日序数字（那是「月底二十八号」，归裸日序分支）。
_MONTH_END_RE = re.compile(r"(?<![\d号日])月底")
# 裸日序「二十八号/5日」：后顾排除月日写法的日部与房号（3号楼），后瞻排除「号楼/日线」。
_BARE_DAY_RE = re.compile(
    r"(?<![\d月/\-])(?P<day>[一二两三四五六七八九十]{1,3}|\d{1,2})\s*[号日](?![楼线\d])"
)
# 「在」后面紧跟这些字时，那个「在」是词的一部分（在职、在线、在读…），不是介词；
# 当介词吃掉会把「在职硕士楼」写成「职硕士楼」。
_PLACE_ZAI_COMPOUND = "职线读编岗籍册建研"
_PLACE_WITH_ACTION_RE = re.compile(
    r"(?:在|于|到)(?![" + _PLACE_ZAI_COMPOUND + r"])\s*"
    # 「学院楼 302」「B 楼 105」：房号前允许一个空格，只在「字+空格+字母数字房号」形态放行。
    r"(?P<place>(?:[^，。；;、,！!？?\s]|[ 　](?=[A-Za-z0-9])){1,16}?)(?=(?:"
    + "|".join(sorted(_VERBS, key=len, reverse=True))
    + r"))"
)
# 后缀词表一处定义两处用：首后缀（必须有一个）与续接链（可连着来）。
# 「活动中心/入口/邮箱/水房/快递点」原来不在表里，整串地点被截成前半截。
_PLACE_SUFFIXES = (
    "活动中心", "收发室", "快递点", "办公室", "会议室", "报告厅", "体育馆", "实验室",
    "水房", "邮箱", "入口", "门口", "大厅", "广场", "中心", "公寓", "宿舍", "前台",
    "驿站", "机房", "教室", "礼堂", "食堂", "操场", "楼", "栋",
)
_PLACE_SUFFIX_ALT = "|".join(sorted(_PLACE_SUFFIXES, key=len, reverse=True))
# 「B 楼 105」：字母/数字与「楼/室/栋」之间允许空格，只认这一形态，不吃普通词间空格。
_PLACE_ROOM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\- ]{0,8}(?:楼|室|栋)")
_PLACE_TAIL_RE = re.compile(
    r"(?P<place>[A-Za-z0-9\u4e00-\u9fa5]{1,12}?"
    # 「B 楼 105」的字母与「楼」之间有空格：只在后面确实是「…楼/室/栋」时放行一个空格。
    r"(?:[ 　](?=[A-Za-z0-9\- ]{0,8}(?:楼|室|栋)))?"
    r"(?:" + _PLACE_SUFFIX_ALT + r")"
    # 后缀可以连着来：「宿舍楼门口」「宿舍楼下快递点」——「下」这类连接字也认，
    # 只取到第一个后缀会丢后半截。上限放到 3：大学生活动中心+报告厅这类三连。
    r"(?:[下旁]?(?:" + _PLACE_SUFFIX_ALT + r")){0,3}"
    # 房号：允许「楼 302」的一个空格，但空格后必须是字母数字，不吃普通词间空格。
    r"(?:[ 　]?[A-Za-z0-9\-]{1,6})?)"
)
# 纯相对时间词不是地点：「在下周开会」里的「下周」是时间。
_TIME_PLACE_RE = re.compile(
    r"^(?:今|明|后|大后|昨|前|本|下|上|这|当)?(?:天|日|周|星期|礼拜)[一二三四五六日天末]?$"
    r"|^(?:上午|下午|中午|晚上|早上|傍晚|夜里|凌晨|半夜)$"
)
_RANGE_JOINER_RE = re.compile(r"^\s*(?:到|至|-|—|–|~|～|～)\s*$")


def _cn_int(text: str) -> int | None:
    """中文/阿拉伯数字 -> int（只处理 0–99，够用了）。"""
    value = str(text or "").strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    if "十" in value:
        left, _, right = value.partition("十")
        tens = _cn_int(left) if left else 1
        ones = _cn_int(right) if right else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    number = 0
    for char in value:
        if char not in _CN_DIGITS:
            return None
        number = number * 10 + _CN_DIGITS[char]
    return number


def _apply_period(hour: int, period: str) -> int:
    if period in {"下午", "傍晚", "晚上", "夜里", "晚"} and hour < 12:
        return hour + 12
    if period == "中午" and hour < 12:
        return hour + 12
    return hour


def _period_before(text: str, position: int) -> str:
    window = text[max(0, position - 6):position]
    for word in sorted(_PERIODS, key=len, reverse=True):
        if window.rfind(word) >= 0:
            return word
    return ""


def _period_anywhere(text: str) -> str:
    """整句里的时段词（长的优先，别让「晚上」被「晚」抢走）。

    没有钟点时也要用它：「后天傍晚」这类句子原来落 9 点默认值，比不给时间更容易误导人。
    """
    for word in sorted(_PERIODS, key=len, reverse=True):
        if word in text:
            return word
    return ""


def _clocks(text: str) -> list[tuple[int, int, int, int]]:
    """所有 (hour, minute, start, end)；小时已按前置时段换算成 24 小时制。"""
    found: list[tuple[int, int, int, int]] = []
    for match in _CLOCK_RE.finditer(text):
        hour = _cn_int(match.group("hour"))
        if hour is None:
            continue
        minute_text = match.group("minute") or ""
        if minute_text in {"半"}:
            minute = 30
        elif minute_text in {"一刻"}:
            minute = 15
        elif minute_text in {"三刻"}:
            minute = 45
        elif minute_text in {"整", ""}:
            minute = 0
        else:
            minute = _cn_int(minute_text)
        if minute is None:
            continue
        hour = _apply_period(hour, _period_before(text, match.start()))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            found.append((hour, minute, match.start(), match.end()))
    for match in _ZAO_CLOCK_RE.finditer(text):
        # 「早八」自带早上语义，不再叠时段；与 _CLOCK_RE 命中重叠时让位。
        if any(start <= match.start() < end for _h, _m, start, end in found):
            continue
        hour = _cn_int(match.group("hour"))
        if hour is not None and 1 <= hour <= 12:
            found.append((hour, 0, match.start(), match.end()))
    found.sort(key=lambda item: item[2])
    return found


def _find_date(text: str, now: dt.datetime) -> tuple[dt.date | None, int, int, str]:
    """返回 (日期, 起点, 终点, 该写法暗示的时段)。"""
    candidates: list[tuple[int, dt.date | None, int, int, str]] = []

    relative = _RELATIVE_RE.search(text)
    if relative:
        word = relative.group(0)
        offset = _RELATIVE_DAYS[word]
        period = ""
        if word in {"今早", "明早", "明晨"}:
            period = "早上"
        elif word in {"今晚", "明晚"}:
            period = "晚上"
        candidates.append(
            (relative.start(), now.date() + dt.timedelta(days=offset), relative.start(), relative.end(), period)
        )

    week = _WEEK_RE.search(text)
    if week:
        day = _WEEKDAYS[week.group("day")]
        monday = now.date() - dt.timedelta(days=now.isoweekday() - 1)
        prefix = week.group("prefix") or ""
        if not prefix and week.start() > 0 and text[week.start() - 1] in {"下", "本", "这"}:
            # 「下周三」「下星期三」里的「下」是单独一个字，前缀组匹配不到，
            # 不补这一步会掉进下面「裸周X取最近一次」的分支，把下周三算成今天。
            prefix = text[week.start() - 1]
        if prefix in {"下周", "下"}:
            target = monday + dt.timedelta(days=7 + day - 1)
        elif prefix in {"下下", "下个"}:
            target = monday + dt.timedelta(days=14 + day - 1)
        elif prefix in {"本周", "这周", "这个", "本", "这"}:
            target = monday + dt.timedelta(days=day - 1)
        else:  # 光写「周五」：取最近的一次（含今天）
            target = monday + dt.timedelta(days=day - 1)
            if target < now.date():
                target += dt.timedelta(days=7)
        candidates.append((week.start(), target, week.start(), week.end(), ""))

    month_day = _MONTH_DAY_RE.search(text)
    if month_day:
        month = _cn_int(month_day.group("month"))
        day = _cn_int(month_day.group("day"))
        year = _cn_int(month_day.group("year")) if month_day.group("year") else None
        target = None
        if month and day:
            if year:
                try:
                    target = dt.date(year, month, day)
                except ValueError:
                    target = None
            else:
                # 没写年份：今年还没过期就今年，过期了就明年。
                for candidate_year in (now.year, now.year + 1):
                    try:
                        candidate = dt.date(candidate_year, month, day)
                    except ValueError:
                        continue
                    if candidate >= now.date():
                        target = candidate
                        break
                if target is None:
                    try:
                        target = dt.date(now.year + 1, month, day)
                    except ValueError:
                        target = None
        if target is not None:
            candidates.append((month_day.start(), target, month_day.start(), month_day.end(), ""))

    # 「月底前」＝当月最后一天；「月底二十八号」这类带日序的写法交给下面裸日序分支。
    month_end = _MONTH_END_RE.search(text)
    if month_end and not (month_day and month_day.start() <= month_end.start() < month_day.end()):
        # 「月底二十八号」：月底后面紧跟日序时让位，落 28 日而不是月末。
        trailing_day = re.match(r"\s*(?:[一二两三四五六七八九十]{1,3}|\d{1,2})\s*[号日]", text[month_end.end():])
        if trailing_day is None:
            last_day = calendar.monthrange(now.year, now.month)[1]
            target = dt.date(now.year, now.month, last_day)
            candidates.append((month_end.start(), target, month_end.start(), month_end.end(), ""))

    # 裸日序「二十八号之前」：双闸——必须配截止语境（_DEADLINE_WORDS 或「X号前」），
    # 且不能是「3号楼」这种房号、也不能与已命中的月日写法重叠。已过则滚下月。
    if _DEADLINE_BEFORE_RE.search(text) or any(word in text for word in _DEADLINE_WORDS):
        for bare in _BARE_DAY_RE.finditer(text):
            span_start, span_end = bare.span()
            if month_day and not (span_end <= month_day.start() or span_start >= month_day.end()):
                continue
            day = _cn_int(bare.group("day"))
            if not day or not 1 <= day <= 31:
                continue
            year, month = now.year, now.month
            try:
                target = dt.date(year, month, day)
            except ValueError:
                continue
            if target < now.date():
                month += 1
                if month > 12:
                    year, month = year + 1, 1
                try:
                    target = dt.date(year, month, day)
                except ValueError:
                    continue
            candidates.append((span_start, target, span_start, span_end, ""))
            break

    if not candidates:
        return None, 0, 0, ""
    candidates.sort(key=lambda item: item[0])
    _position, target, start, end, period = candidates[0]
    return target, start, end, period


_VAGUE_PLACES = ("原来那", "原来这", "那间", "这间", "那栋", "这栋", "那个", "这个", "老地方", "同一间")
# 剥前缀只认「位移动词+介词」这一对（`放在`、`留到`），再退一步只认单个介词/位移动词；
# 不再用 `.*(?:在|于|到|放|搁|摆|留)` 那种贪婪写法——它会一路贪到地名里的字上，
# 把「在职硕士楼」剥成「职硕士楼」、「留学生公寓」剥成「学生公寓」。
_PLACE_LEAD_RE = re.compile(r"(?:放|搁|摆|留|存|送|搬|拿|移|置|挂|贴|堆)(?:在|于|到)")
_PLACE_LEAD_BARE_RE = re.compile(r"[在于到放搁摆留送]")
# 「在」开头的常见复合词，是地名的一部分，不能当介词剥。
_PLACE_LEAD_KEEP = ("在职", "在校", "在线", "在读", "在编", "在岗", "在籍", "在册", "在建", "在研")


def _is_vague_place(place: str) -> bool:
    """「还是原来那间教室」指的是旧地点，不是新地点，当成 where 等于给了一个假地点。"""
    return any(word in place for word in _VAGUE_PLACES)


def _is_time_place(place: str) -> bool:
    """「在下周开会」的「下周」是时间不是地点。"""
    return bool(_TIME_PLACE_RE.match(place))


def _usable_place(place: str) -> bool:
    return bool(place) and not _is_vague_place(place) and not _is_time_place(place)


def _last_lead_match(place: str, pattern: re.Pattern[str]) -> str | None:
    cut: re.Match[str] | None = None
    for match in pattern.finditer(place):
        if place[match.start():match.start() + 2] in _PLACE_LEAD_KEEP:
            continue
        cut = match
    if cut is None:
        return None
    trimmed = place[cut.end():]
    return trimmed or None


def _trim_place_lead(place: str) -> str:
    """尾正则会把「材料放在」「地点在」这类前缀吃进地点：剥到最后一个前缀词之后。"""
    for pattern in (_PLACE_LEAD_RE, _PLACE_LEAD_BARE_RE):
        trimmed = _last_lead_match(place, pattern)
        if trimmed is not None:
            return trimmed
    return place


def _strip_place_prep(place: str) -> str:
    """动作分支的候选已经不含介词了，这里再剥一道同样的「在+复合词不剥」判断。"""
    place = place.strip(" 　")
    if place[:2] in _PLACE_LEAD_KEEP:
        return place
    return place.strip("在于到的")


def _find_place(text: str) -> str | None:
    match = _PLACE_WITH_ACTION_RE.search(text)
    if match:
        place = _strip_place_prep(match.group("place"))
        # 动作分支惰性截断会在动词前停下（「大学生活动中心」停在「活动」前、
        # 「调到 B 楼 105」只拿到「B」）：候选必须带后缀词或房号形态才可信，
        # 否则让位给尾正则的全串。「图书馆/教学楼」这类无后缀真地点仍放行。
        if _usable_place(place) and (
            any(suffix in place for suffix in _PLACE_SUFFIXES)
            or _PLACE_ROOM_RE.search(place)
            or place.endswith(("馆", "院"))
        ):
            return place
    # 「搬到实验楼然后放在402教室」有两个地点候选，取最后一个——后说的那句才是最终落点。
    found: str | None = None
    for match in _PLACE_TAIL_RE.finditer(text):
        place = _trim_place_lead(match.group("place")).strip(" 　")
        if _usable_place(place):
            found = place
    return found


def _punch_out_times(
    clause: str,
    date_span: tuple[int, int],
    clocks: list[tuple[int, int, int, int]],
) -> str:
    """把日期与钟点片段挖成「，」，地点正则就不会把时间词当地点。

    「，」不在地点字符类里，被挖掉的位置天然匹配失败。
    """
    chars = list(clause)
    spans = [date_span, *[(c[2], c[3]) for c in clocks]]
    for start, end in spans:
        if end > start:
            for i in range(start, min(end, len(chars))):
                chars[i] = "，"
    return "".join(chars)


def _find_verb(text: str) -> str | None:
    best: tuple[int, str] | None = None
    for word in _VERBS:
        position = text.find(word)
        if position >= 0 and (best is None or position < best[0]):
            best = (position, word)
    return best[1] if best else None


def _what(text: str, verb: str | None) -> str:
    if verb and (position := text.find(verb)) >= 0:
        text = text[position:]
    tail = re.split(r"[，。；;、,！!？?\n]", text, maxsplit=1)[0].strip()
    return tail[:80]


def _clamp(confidence: str, min_level: str) -> bool:
    floor = CONFIDENCE_RANK.get(str(min_level).lower(), CONFIDENCE_RANK["low"])
    return CONFIDENCE_RANK[confidence] >= floor


def extract_events(
    text: str,
    *,
    now: dt.datetime | None = None,
    min_level: str = "low",
) -> list[dict[str, Any]]:
    """从一段文本里抽候选事件；只读，不写任何地方。

    ``min_level`` 是置信度下限（low/medium/high）。低于它的事件不产出。
    """
    reference = now or now_local()
    events: list[dict[str, Any]] = []
    for clause in re.split(r"[。；;！!\n]+", str(text or "")):
        clause = clause.strip()
        if not clause:
            continue
        if any(marker in clause for marker in _PAST_MARKERS):
            continue
        if clause.endswith(("？", "?")) or any(
            word in clause for word in ("几点", "什么时间", "什么时候", "哪天")
        ):
            continue

        date_value, _start, _end, implied_period = _find_date(clause, reference)
        clocks = _clocks(clause)
        verb = _find_verb(clause)
        place = _find_place(_punch_out_times(clause, (_start, _end), clocks))

        # what：句首时间短语整段去掉，保留「在A楼302开会」这类地点+动作；
        # 时间不在句首时退回按动词截。
        body = clause
        if _start == 0 and _end:
            leading_end = _end
            if clocks and clocks[0][2] <= leading_end + 2:  # 允许隔着「下午」等时段词
                leading_end = max(leading_end, clocks[0][3])
            body = clause[leading_end:].strip() or clause
        what = _what(body, verb) if body == clause else _what(body, None)

        period = implied_period or (
            _period_before(clause, clocks[0][2]) if clocks else _period_anywhere(clause)
        )
        deadline = any(word in clause for word in _DEADLINE_WORDS) or bool(
            _DEADLINE_BEFORE_RE.search(clause)
        )

        when_start: dt.datetime | None = None
        when_end: dt.datetime | None = None
        end_clock: tuple[int, int, int, int] | None = None
        if date_value is not None or clocks:
            if clocks:
                # 「到X点（结束）」句式：这个钟点是结束时间，开始时间用默认值。
                end_only = clause[max(0, clocks[0][2] - 1):clocks[0][2]] == "到"
                if end_only:
                    hour, minute = (23, 59) if deadline else (
                        _PERIOD_DEFAULT_HOUR.get(period, 9), 0
                    )
                    end_clock = clocks[0]
                else:
                    hour, minute = clocks[0][0], clocks[0][1]
                    # 第二个钟点前面跟着「到/至/—/~」才当结束时间。
                    if len(clocks) > 1 and _RANGE_JOINER_RE.match(
                        clause[clocks[0][3]:clocks[1][2]]
                    ):
                        end_clock = clocks[1]
                if end_clock is not None:
                    end_hour, end_minute = end_clock[0], end_clock[1]
                    if not _period_before(clause, end_clock[2]) and period:
                        end_hour = _apply_period(end_hour, period)
                    when_end = dt.datetime.combine(
                        date_value or reference.date(), dt.time(end_hour, end_minute)
                    )
            else:
                hour, minute = 23, 59
                if not deadline:
                    hour, minute = _PERIOD_DEFAULT_HOUR.get(period, 9), 0

            if date_value is not None:
                when_start = dt.datetime.combine(date_value, dt.time(hour, minute))
            else:
                # 只有钟点没写日期：今天还没过就是今天，过了就明天。
                when_start = dt.datetime.combine(reference.date(), dt.time(hour, minute))
                if when_start < reference:
                    when_start += dt.timedelta(days=1)
            if when_end is not None and when_end <= when_start:
                # 口语里「9点到5点」「到5点结束」的 5 点指下班/散场：
                # 结束钟点没有显式时段且小于 12 时按下午处理，而不是丢弃。
                if (
                    end_clock is not None
                    and not _period_before(clause, end_clock[2])
                    and end_clock[0] < 12
                ):
                    when_end += dt.timedelta(hours=12)
                if when_end <= when_start:
                    when_end = None

        has_time = when_start is not None
        has_where = bool(place)
        has_verb = bool(verb)
        if has_time and has_where and has_verb:
            confidence = "high"
        elif has_time:
            confidence = "medium"
        elif has_where:
            confidence = "low"
        else:
            continue
        if not _clamp(confidence, min_level):
            continue

        events.append(
            {
                "when_start": when_start.isoformat(timespec="seconds") if when_start else None,
                "when_end": when_end.isoformat(timespec="seconds") if when_end else None,
                "where": place,
                "what": what,
                "confidence": confidence,
            }
        )

    events.sort(key=lambda item: (item["when_start"] is None, item["when_start"] or ""))
    return events


_EVENT_LLM_PROMPT = (
    "从用户给的一段中文群消息里抽出**要做的事**，只输出 JSON 数组，不要解释、不要代码块围栏；"
    "一件事都没有就输出 []。\n"
    "每个元素的格式："
    '{"when_start": "2026-11-26T14:00:00", "when_end": null, "where": "A楼302", '
    '"what": "交实验报告", "confidence": "high"}\n'
    "规则：\n"
    "1. when_start / when_end 是本机本地时间的 ISO 8601（秒级），没有就写 null；"
    "原文只给「明天下午三点」这类相对时间时，按下面给的当前时间换算成具体时刻。\n"
    "2. where 只写原文里出现过的地点，没有写空串。原文没写的时间和地点一律不要编。"
    "原文只写「月底二十八号」这种日序、没写年月，就按上面给的当前时间推算出年份和月份；"
    "推不出来就把 when_start 写 null，绝对不许猜一个别的年份。\n"
    "3. confidence 只能取 low / medium / high：时间地点都有写 high，只有时间写 medium，只有地点写 low。\n"
    "4. what 一句话说清要做什么，不超过 40 字，不要带时间短语。"
)

# 上游约束：让支持 json_schema 的后端按下面的形状输出，减少缺键/自造字段。
# 本地 _llm_event 的校验保留作兜底——不认这个参数的后端仍会返回自由文本。
_EVENT_LLM_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "event_list",
        "strict": True,
        "schema": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "when_start": {"type": ["string", "null"]},
                    "when_end": {"type": ["string", "null"]},
                    "where": {"type": "string"},
                    "what": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                },
                "required": ["when_start", "when_end", "where", "what", "confidence"],
                "additionalProperties": False,
            },
        },
    },
}

# 修复那一发要在条目里带回原编号，strict 模式要求新键一并声明进 required；
# 其余与首答逐字相同，name 也保持 "event_list"（后端按名字认 schema）。
_EVENT_REPAIR_SCHEMA = copy.deepcopy(_EVENT_LLM_SCHEMA)
_EVENT_REPAIR_SCHEMA["json_schema"]["schema"]["items"]["properties"]["entry_id"] = {"type": "string"}
_EVENT_REPAIR_SCHEMA["json_schema"]["schema"]["items"]["required"].append("entry_id")


def _llm_json_array(reply: str) -> list[Any] | None:
    """从模型回复里取出 JSON 数组；取不出来返回 None。

    剥围栏、按括号配对找边界、截断了从尾部救回完整条目——细节在
    noticehub/platform/jsonutil.py，那边的口径与本函数的返回契约一致（取不到就是 None）。
    """
    return first_json_array(reply)


def _llm_time(value: Any) -> tuple[bool, dt.datetime | None]:
    """返回 (是否合法, 时间)；空值合法但没有时间。"""
    if value is None or not str(value).strip():
        return True, None
    parsed = parse_iso(value)
    return (True, parsed) if isinstance(parsed, dt.datetime) else (False, None)


# 模型的时间不能照收：「月底二十八号」它给过 2023-12-28 12:00，而规则路径的口径是
# 没写年份就按今年/明年推算、没写钟点就按截止 23:59 或时段默认。这里按同一口径收一遍，
# 收不了就丢掉时间字段——地点和事项照留，绝不让一个编出来的年份进待办。
_LLM_TIME_WINDOW = dt.timedelta(days=366)


def plausible_llm_time(
    value: Any, reference: dt.datetime, source: str, *, snap_clock: bool
) -> tuple[dt.datetime | None, str]:
    """把模型给的时间收成「按现在看说得通」的值；说不通就返回 (None, 原因)。

    事件抽取与摘要精炼两条路共用这一处口径：超窗/不合规丢时间保其它字段，
    ``snap_clock`` 时原文没写钟点就按截止 23:59 或时段默认落回来。
    """
    ok, when = _llm_time(value)
    if not ok:
        return None, "模型给的时间不是合规时间：%s" % (str(value).strip()[:40] or "空")
    if when is None:
        return None, ""
    if not reference - _LLM_TIME_WINDOW <= when <= reference + _LLM_TIME_WINDOW:
        return None, "模型给的时间离现在太远（%s），这条按没写时间处理" % when.strftime(
            "%Y-%m-%d %H:%M"
        )
    if snap_clock and not _CLOCK_RE.search(source):
        # 原文没写钟点、但确实有时段或截止提示：具体时刻是模型编的，按规则路径同一口径落回来
        # （截止类 23:59，其余取时段默认）。原文连时段都没有时不动它——那种句子没有可比的
        # 基准，硬改反而会把模型算对的机会改没。
        period = _period_anywhere(source)
        if any(word in source for word in _DEADLINE_WORDS):
            hour, minute = 23, 59
        elif period in _PERIOD_DEFAULT_HOUR:
            hour, minute = _PERIOD_DEFAULT_HOUR[period], 0
        else:
            hour = minute = -1
        if hour >= 0:
            when = when.replace(hour=hour, minute=minute)
    return when, ""


def _llm_reject_reason(entry: Any) -> str:
    """一条被 :func:`_llm_event` 丢掉的条目为什么被丢；只进日志，不改返回契约。"""
    if not isinstance(entry, dict):
        return "不是对象"
    missing = [
        key
        for key in ("when_start", "when_end", "where", "what", "confidence")
        if key not in entry
    ]
    if missing:
        return "缺必填键 %s" % "、".join(missing)
    confidence = str(entry.get("confidence") or "").strip().lower()
    if confidence not in CONFIDENCE_RANK:
        return "confidence 不在 low/medium/high 里：%s" % (
            str(entry.get("confidence") or "")[:20] or "空"
        )
    return "时间和地点都不可用"


def _llm_event(
    entry: Any, *, reference: dt.datetime, source: str, snap_clock: bool = True
) -> tuple[dict[str, Any] | None, list[str]]:
    """把模型给的一条事件规整成 extract_events 的同一形状；不合规返回 (None, 原因)。"""
    if not isinstance(entry, dict):
        return None, []
    if any(key not in entry for key in ("when_start", "when_end", "where", "what", "confidence")):
        return None, []
    confidence = str(entry.get("confidence") or "").strip().lower()
    if confidence not in CONFIDENCE_RANK:
        return None, []
    when_start, start_note = plausible_llm_time(
        entry.get("when_start"), reference, source, snap_clock=snap_clock
    )
    when_end, end_note = plausible_llm_time(
        entry.get("when_end"), reference, source, snap_clock=False
    )
    notes = [note for note in (start_note, end_note) if note]
    where = str(entry.get("where") or "").strip()[:40]
    what = str(entry.get("what") or "").strip()[:80]
    if when_start is None and when_end is None and not where:
        return None, notes
    return (
        {
            "when_start": when_start.isoformat(timespec="seconds") if when_start else None,
            "when_end": when_end.isoformat(timespec="seconds") if when_end else None,
            "where": where,
            "what": what,
            "confidence": confidence,
        },
        notes,
    )


def _anchor_prompt_suffix(rule_events: list[dict[str, Any]]) -> str:
    """把规则引擎已确定性算出的时间做成锚点行，追加到 user 消息尾部。

    只列非空的 when_start/when_end；一个都没有就返回空串（prompt 一个字不动）。
    where/what/confidence 不受锚点约束——实测覆盖 where 会把模型抽到的完整地点改坏。
    """
    lines = []
    for event in rule_events:
        anchor = {
            key: event[key]
            for key in ("when_start", "when_end")
            if event.get(key)
        }
        if anchor:
            lines.append(json.dumps(anchor, ensure_ascii=False))
    if not lines:
        return ""
    return (
        "\n\n时间锚点（本地规则引擎已确定性算出的日期时刻，凡列出的 when_start/when_end "
        "必须原样采用，不要自己重算日期；未列出的时间字段照常按规则推算，"
        "不许因为锚点没给就写 null）。where、what、confidence 不受锚点约束，"
        "按你自己的规则判断：\n" + "\n".join(lines)
    )


# 「二十八号之前交表」这类截止语境：规则侧词表没收全时，模型 extra 的 T00:00:00
# 明显是「当天之内」而不是零点整，按截止口径补成 23:59。只在规则锚点为空时生效，
# 绝不覆盖规则已给出的非空时间。
_EXTRA_DEADLINE_RE = re.compile(r"之前.{0,12}(?:交|送|报|提交|上报)")


def _override_model_times(
    events: list[dict[str, Any]],
    rule_events: list[dict[str, Any]],
    source: str,
) -> None:
    """用规则锚点覆盖模型条目的时间字段（就地修改）。

    配对按 what 相似度（difflib ratio≥0.6）且唯一匹配才覆盖；配不上时，双方都
    恰好一条、且模型条目自己带非空 when_start 才做位置兜底（单事件句子里模型改写
    what 很常见，实测「志愿者活动集合」vs「活动在图书馆门口集合」ratio 只有 0.47）。
    模型时间已被闸门丢弃（None）的条目不做位置兜底——那是「宁可没有时间也不留错
    年份」的既有契约，锚点不许把它救回来。条目数不等或歧义一律不覆盖。
    只动 when_start/when_end；where/what/confidence 一律不碰。
    「之前…交/送/报」截止语境下模型给的 T00:00:00 补成 23:59，仅当该条没拿到
    非空规则锚点时生效，绝不覆盖规则已给出的时间。
    """
    deadline_hit = bool(_EXTRA_DEADLINE_RE.search(source))
    for event in events:
        what = str(event.get("what") or "")
        matches = [
            rule
            for rule in rule_events
            if difflib.SequenceMatcher(None, what, str(rule.get("what") or "")).ratio() >= 0.6
        ]
        if len(matches) == 1:
            rule = matches[0]
        elif (
            not matches
            and len(events) == 1
            and len(rule_events) == 1
            and event.get("when_start")
        ):
            rule = rule_events[0]
        else:
            rule = None
        anchored_start = rule.get("when_start") if rule else None
        for key in ("when_start", "when_end"):
            anchored = rule.get(key) if rule else None
            if anchored:
                event[key] = anchored
        if deadline_hit and not anchored_start:
            value = str(event.get("when_start") or "")
            if value.endswith("T00:00:00"):
                event["when_start"] = value[: -len("T00:00:00")] + "T23:59:00"


def extract_events_llm_status(
    text: str,
    settings: Any,
    *,
    now: dt.datetime | None = None,
    model_budget: float | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """问一次模型抽候选事件，并告诉调用方「模型到底答没答」。

    返回 ``(events, error)``，两种结果的 ``events`` 都是 :func:`extract_events` 的同一形状：

    - 模型给出了合规事件 → ``(events, "")``；
    - 模型答了、这句话确实没有事件（合法空数组）→ ``([], "")``；
    - 模型没答成（抛错、返回空串、不是 JSON 数组、条目全不合规）→ ``([], 原因)``。

    ``error`` 是给人看的一句话，不抛异常；调用方可以把它写进页面，别再让「模型没参与」
    和「模型说没有」长得一样。原函数 :func:`extract_events_llm` 是本函数的简化版。

    首答里不合规的条目不再直接丢：开关开着且预算够时，只把坏的那几条原文发回去
    重问一次（同一个出口、同一份 schema，超时与 token 减半），修好的收编回原位置，
    好条目一个字不动；二次仍坏照旧丢弃并把原因写进 ``error``。
    ``model_budget`` 是本次调用还剩多少秒（None = 不限），第二发前按已耗时重算，
    不够就不发——修复不许突破调用方给的总预算。
    """
    source = normalize_text(str(text or ""))
    if not source:
        return [], ""
    started = time.monotonic()
    if deadline is None and model_budget is not None:
        deadline = started + max(0.0, float(model_budget))
    reference = now or now_local()
    rule_events = extract_events(source, now=reference, min_level="low")
    messages = [
        {"role": "system", "content": _EVENT_LLM_PROMPT},
        {
            "role": "user",
            "content": "当前时间：%s\n消息原文：%s" % (reference.strftime("%Y-%m-%d %H:%M"), source)
            + _anchor_prompt_suffix(rule_events),
        },
    ]
    return run_request(
        "single", settings, reference,
        (_EVENT_LLM_PROMPT, _EVENT_LLM_SCHEMA, _EVENT_REPAIR_SCHEMA),
        [(source, rule_events)], deadline,
        lambda: _request_events(source, settings, reference, rule_events, messages, deadline), [],
    )


def _request_events(source, settings, reference, rule_events, messages, deadline):
    # urllib timeout 只限制单次 socket 操作，不能硬中断完整模型调用；预算路径
    # 将每次请求压到剩余额度，并在调用返回后再次检查绝对 deadline。
    first_timeout = 30
    if deadline is not None:
        first_remaining = deadline - time.monotonic()
        if first_remaining <= 0:
            return [], "模型抽事件预算已耗尽"
        first_timeout = max(1, min(30, math.ceil(first_remaining)))
    try:
        reply = chat_completion(
            settings,
            messages,
            timeout=first_timeout,
            min_timeout=0 if deadline is not None else 15,
            deadline=deadline,
            max_tokens=600,
            response_format=_EVENT_LLM_SCHEMA,
            thinking_fallback=True,
        )
    except Exception as error:  # noqa: BLE001 —— 模型故障只影响这一条，摘要流程不能跟着挂
        LOGGER.warning("模型抽事件失败，按规则结果处理：%s", error)
        return [], "模型抽事件失败：%s" % error
    if deadline is not None and time.monotonic() >= deadline:
        return [], "模型抽事件预算耗尽（首答返回时已超时）"
    payload = _llm_json_array(reply)
    if payload is None:
        LOGGER.warning("模型抽事件返回的不是 JSON 数组，按规则结果处理：%s", str(reply)[:200])
        return [], "模型返回的不是 JSON 数组：%s" % (str(reply).strip()[:120] or "空回复")
    events: list[dict[str, Any]] = []
    notes: list[str] = []
    bad_entries: list[Any] = []
    for entry in payload:
        event, entry_notes = _llm_event(entry, reference=reference, source=source)
        notes.extend(entry_notes)
        if event is None:
            LOGGER.warning(
                "模型抽事件返回的条目不合规（%s），跳过这条：%s",
                _llm_reject_reason(entry),
                str(entry)[:200],
            )
            bad_entries.append(entry)
            continue
        events.append(event)
    if bad_entries:
        mark_uncacheable()
    repair_note = ""
    if bad_entries and bool(getattr(settings, "llm_events_repair_enabled", True)):
        remaining = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
        # 第二发内部还有 llm_max_retries 次重试和退避等待，光压 urlopen 超时兜不住总预算：
        # 剩余额度连一次修复调用（15 秒）都放不下就不发，坏条目照旧丢弃。
        if remaining is None or remaining >= 15:
            repaired, repair_note = _repair_bad_entries(
                settings,
                bad_entries,
                reference=reference,
                source=source,
                timeout=min(15, int(remaining)) if remaining is not None else 15,
                deadline=deadline,
            )
            if deadline is not None and time.monotonic() >= deadline:
                repaired = []
                repair_note = "模型抽事件预算耗尽（修复答复返回时已超时）"
            events.extend(repaired)
            if len(repaired) < len(bad_entries):
                still_bad = len(bad_entries) - len(repaired)
                repair_note = "；".join(
                    part
                    for part in (
                        repair_note,
                        "有 %d 条事件修复后仍不合规，已丢弃" % still_bad,
                    )
                    if part
                )
    _override_model_times(events, rule_events, source)
    # W258：拆掉逐条模糊时间模型回路（原 W254 接线）。C 语义改由规则或 A3 批级
    # 补抽的同一次请求完成（_BATCH_SUPPLEMENT_PROMPT 已含截止/晚自习后/绝对日期
    # 优先规则），这里不再为单条消息追加第二次模型调用。
    events.sort(key=lambda item: (item["when_start"] is None, item["when_start"] or ""))
    if payload and not events:
        # 答了但一条都不合规：跟「说没有事件」不是一回事，得让页面看到。
        # 闸门剥时间的原因（如「离现在太远」）也要带上，不许整体丢掉。
        reason = "模型返回的 %d 条事件都不合规范" % len(payload)
        details = "；".join(dict.fromkeys(notes + ([repair_note] if repair_note else [])))
        if details:
            reason = "%s（%s）" % (reason, details)
        return [], reason
    all_notes = notes + ([repair_note] if repair_note else [])
    if all_notes:
        # 拦下来的时间不能悄悄丢：页面得能看出「时间和地点少了是因为模型编错了」。
        return events, "；".join(dict.fromkeys(all_notes))
    return events, ""


def _align_repaired(payload: list[Any], count: int) -> tuple[list[Any], str]:
    """把修复答复按 ``entry_id`` 对回原来的坏条目，对不上的整条作废，绝不挪位置顶替。

    与 ``qq_digest._merge_refined`` 同一套口径（撞车的 id 不可信），这里更严一点：
    只要模型带了 id 就只按 id 认——缺号、撞车的按作废丢弃，**不退位置兜底**，
    因为位置兜底会把 A 的修复贴到 B 上，正是这轮要消灭的错位。整批一个 id 都没带时
    （老后端不认 entry_id）才允许按位置批量兜底，且条数必须与坏条目完全相等，
    否则整批丢弃。返回 ``(按坏条目顺序对齐后的条目, 说明)``。
    """
    keys = [str(index + 1) for index in range(count)]
    by_id: dict[str, Any] = {}
    duplicated: set[str] = set()
    for entry in payload:
        raw_id = entry.get("entry_id") if isinstance(entry, dict) else None
        key = str(raw_id).strip() if raw_id is not None else ""
        if not key:
            continue
        if key in by_id:
            duplicated.add(key)
        by_id[key] = entry
    if by_id:
        aligned: list[Any] = []
        for key in keys:
            if key in duplicated:
                LOGGER.warning("修复返回的 entry_id %s 撞车，两条都作废", key)
                continue
            entry = by_id.get(key)
            if entry is None:
                LOGGER.warning("修复返回里缺 entry_id=%s 那条，按未修复丢弃", key)
                continue
            aligned.append(entry)
        note = ""
        if duplicated:
            note = "有 %d 条修复结果的 entry_id 撞车，按作废处理" % len(duplicated)
        return aligned, note
    if len(payload) != count:
        LOGGER.warning(
            "修复返回 %d 条、坏条目 %d 条且没带 entry_id，无法对齐，整批丢弃",
            len(payload),
            count,
        )
        return [], "修复返回 %d 条、坏条目 %d 条且没带 entry_id，无法对齐，整批丢弃" % (
            len(payload),
            count,
        )
    return list(payload), ""


def _repair_bad_entries(
    settings: Any,
    bad_entries: list[Any],
    *,
    reference: dt.datetime,
    source: str,
    timeout: int,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """只把首答里不合规的条目发回去重问一次；任何失败都静默降级回首答结果。

    走同一个 :func:`chat_completion` 出口（reasoning_effort/schema/重试语义不变），
    超时由调用方按剩余预算压到 ≤15 秒、token 减半。返回 ``(修好的事件, 说明)``：
    修不好的条目在这里丢弃并 warning，说明文字交给调用方拼进 error。

    答复按 ``entry_id`` 对回原条目（:func:`_align_repaired`），不按位置截断——
    模型少返或乱序时按位置会把修复贴到别人的条目上。
    """
    if timeout <= 0:
        return [], ""
    # KS-T5 埋点：修复回路整体一个 span；bad_n/repaired_n/align_note 出口补。
    with tracing.span("events.repair", bad_n=len(bad_entries), timeout=timeout):
        return _repair_bad_entries_inner(
            settings, bad_entries, reference=reference, source=source, timeout=timeout,
            deadline=deadline,
        )


def _repair_bad_entries_inner(
    settings: Any,
    bad_entries: list[Any],
    *,
    reference: dt.datetime,
    source: str,
    timeout: int,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str]:
    messages = [
        {"role": "system", "content": _EVENT_LLM_PROMPT},
        {
            "role": "user",
            "content": (
                "当前时间：%s\n消息原文：%s\n"
                "下面这些条目是从这条消息里抽出来但不合规范的，只修这几条，"
                "输出同样 schema 的 JSON 数组，不要新增别的事件。\n"
                "必须逐条处理下面数组中的每一个条目：每个条目都要返回一个结果，"
                "不能遗漏、合并或只返回其中一条；如果确实无法修好，也要为该条目返回结果，"
                "不得用省略来代替处理。\n"
                "下面数组里第 N 个元素（从 1 开始数）的 entry_id 是字符串 \"N\"："
                "每条都要把它的 entry_id 原样带回，返回顺序可以不同，编号不许改、不许重复：\n%s"
            )
            % (
                reference.strftime("%Y-%m-%d %H:%M"),
                source,
                json.dumps(bad_entries, ensure_ascii=False),
            ),
        },
    ]
    try:
        reply = chat_completion(
            settings,
            messages,
            timeout=timeout,
            max_tokens=300,
            response_format=_EVENT_REPAIR_SCHEMA,
            thinking_fallback=True,
            min_timeout=0,
            deadline=deadline,
        )
    except Exception as error:  # noqa: BLE001 —— 修复是锦上添花，失败不能连累首答的好条目
        LOGGER.warning("模型修复事件条目失败，保留首答结果：%s", error)
        return [], "修复请求失败：%s" % error
    payload = _llm_json_array(reply)
    if payload is None:
        LOGGER.warning("模型修复返回的不是 JSON 数组，保留首答结果：%s", str(reply)[:200])
        return [], "修复返回的不是 JSON 数组"
    aligned, align_note = _align_repaired(payload, len(bad_entries))
    repaired: list[dict[str, Any]] = []
    for entry in aligned:
        event, _entry_notes = _llm_event(entry, reference=reference, source=source)
        if event is None:
            LOGGER.warning(
                "模型修复后的条目仍不合规（%s），丢弃：%s",
                _llm_reject_reason(entry),
                str(entry)[:200],
            )
            continue
        repaired.append(event)
    tracing.annotate(repaired_n=len(repaired), align_note=str(align_note or "")[:120])
    return repaired, align_note


def extract_events_llm(
    text: str,
    settings: Any,
    *,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """问一次模型抽候选事件；任何失败都返回空列表，不把异常抛给调用方。

    只在规则路径一条都没抽到时用。输出结构与 :func:`extract_events` 完全一致。
    要区分「模型没答」和「模型说没有」，用 :func:`extract_events_llm_status`。
    """
    events, _error = extract_events_llm_status(text, settings, now=now)
    return events


def merge_model_events(
    rule_events: list[dict[str, Any]], modeled: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把模型抽到的事件逐字段并进规则结果，规则结果是底座，一条都不许丢。

    配对键是 ``what.strip()`` 后的字符串相等（不做模糊匹配）：配上的条目里，
    时间以模型为准（进到这里的时间都已过 :func:`plausible_llm_time` 闸门），
    what 模型非空优先，confidence 取 rank 更高者；两个 where 不同时各留一条，
    由 :func:`noticehub.domain.events.merge_extracted_event` 去重进 details。
    配不上的模型条目整条追加。模型条目两时间全 None（没给或被闸门丢掉）时
    只剩地点，confidence 按 low 参与合并——与规则路径「只有地点 → low」同判据，
    免得一个被拦下时间的 high 把整条消息抬成 high。
    """
    if not modeled:
        return rule_events

    def _norm(event: dict[str, Any]) -> dict[str, Any]:
        entry = dict(event)
        if not (entry.get("when_start") or entry.get("when_end")):
            entry["confidence"] = "low"
        return entry

    merged = [dict(event) for event in rule_events]
    extras: list[dict[str, Any]] = []
    for raw in modeled:
        model = _norm(raw)
        key = str(model.get("what") or "").strip()
        target = next(
            (
                event
                for event in merged
                if key and str(event.get("what") or "").strip() == key
            ),
            None,
        )
        if target is None:
            extras.append(model)
            continue
        for field in ("when_start", "when_end"):
            if model.get(field):
                target[field] = model[field]
        if key:
            target["what"] = key
        model_where = str(model.get("where") or "").strip()
        rule_where = str(target.get("where") or "").strip()
        if model_where and model_where != rule_where:
            if rule_where:
                # 规则的地点留在主条（condition 先写它），模型的地点另起一条 low
                # 只送进 details；两条都保留，去重交给 domain 层。
                extras.append(
                    {
                        "when_start": None,
                        "when_end": None,
                        "where": model_where,
                        "what": "",
                        "confidence": "low",
                    }
                )
            else:
                target["where"] = model_where
        if CONFIDENCE_RANK.get(str(model.get("confidence") or "low"), 0) > CONFIDENCE_RANK.get(
            str(target.get("confidence") or "low"), 0
        ):
            target["confidence"] = model["confidence"]
    base_count = len(merged)  # 规则底座条数；extras 从这之后开始
    merged.extend(extras)

    def _by_time(event: dict[str, Any]) -> tuple[bool, str]:
        return (event.get("when_start") is None, str(event.get("when_start") or ""))

    # 规则底座恒排在模型 extras 之前：domain 层拿列表里第一个带 where 的条目写
    # condition，顺序反了会把模型的地点顶成主地点。两组各自按时间排。
    merged[:] = sorted(merged[:base_count], key=_by_time) + sorted(merged[base_count:], key=_by_time)
    return merged


# ---------------------------------------------------------------------------
# A3：批级补抽（W175）。整批低置信表达一次问模型，跨表达归并；失败静默回规则结果。

_BATCH_SUPPLEMENT_PROMPT = (
    "给你同一时间窗口内的一条或多条中文群消息（每条带编号 entry_id），以及规则引擎已抽出的"
    "事件锚点（可能是低置信事件，也可能是空列表 []，表示规则什么都没抽到）。"
    "请结合整批上下文补全这些事件缺的时间/地点，把不同消息里说的**同一件事**归并成一条输出；"
    "锚点为空的消息，若原文确实写了待办/活动，也要抽出事件。\n"
    "只输出 JSON 数组，不要解释、不要代码块围栏；没有可补充的就输出 []。\n"
    "每个元素的格式："
    '{"entry_id": "1", "when_start": "2026-11-26T14:00:00", "when_end": null, '
    '"where": "A楼302", "what": "交实验报告", "confidence": "high"}\n'
    "规则：\n"
    "1. entry_id 必须原样取自输入锚点里的编号，不许编新编号；同一件事出现在多条消息时，"
    "选信息最全的那条的编号输出一次。不同消息即使正文相同也按各自编号独立处理。\n"
    "2. when_start / when_end 是本机本地时间的 ISO 8601（秒级）。「下周找个时间」「月底前」"
    "「尽快」「下周五之前」「明天晚自习后」「周日22:00前」这类模糊说法，按下面给的当前时间"
    "换算成具体时刻；推不出来写 null，不许瞎猜年份。\n"
    "   - 「…之前/…前」是截止语义：写进 when_end；原文没给钟点就取当天 23:59:00，"
    "给了钟点（如「周日22:00前」）就用该钟点；此时 when_start 留 null，除非原文另写了开始时刻。\n"
    "   - 「晚自习后」按当天 21:30:00 作为开始时刻。\n"
    "   - 原文写了绝对日期（如「11月30日」「12月5号」）时以绝对日期为准，不要再用模糊推算覆盖。\n"
    "   - 「老地方」「下班前」这类无法确定具体时刻的说法，时间写 null，不许猜。\n"
    "3. where 只写原文里出现过的地点，没有写空串。原文没写的时间和地点一律不要编。\n"
    "4. confidence 只能取 low / medium / high：时间地点都有写 high，只有时间写 medium，只有地点写 low。\n"
    "5. what 一句话说清要做什么，不超过 40 字，不要带时间短语。"
)

_BATCH_SUPPLEMENT_SCHEMA = copy.deepcopy(_EVENT_REPAIR_SCHEMA)
_BATCH_SUPPLEMENT_SCHEMA["json_schema"]["name"] = "batch_event_list"


def fuzzy_batch_text(source: str) -> bool:
    if _MONTH_DAY_RE.search(source) or _BARE_DAY_RE.search(source):
        return False
    return fuzzy_time_hit(source) or any(phrase in source for phrase in _FUZZY_UNRESOLVABLE)


def _fuzzy_batch_error(
    event: dict[str, Any], source: str, reference: dt.datetime
) -> str:
    """只接受三个已定义短语对应的精确时刻；未知模糊说法不得被模型猜定。"""
    supported = (
        "明天晚自习后", "下周五之前", "周日22:00前", "月底前", "月底之前",
    )
    matched = [phrase for phrase in supported if phrase in source]
    if len(matched) != 1 or any(
        phrase in source for phrase in _FUZZY_TIME_WORDS if phrase not in supported
    ) or any(phrase in source for phrase in _FUZZY_UNRESOLVABLE):
        return "模糊时间缺少可核对的参考"
    target, _, _, _ = _find_date(source, reference)
    if target is None:
        return "模糊时间缺少可核对的参考"
    if matched[0] == "明天晚自习后":
        field, clock = "when_start", dt.time(21, 30)
    elif matched[0] in {"下周五之前", "周日22:00前", "月底前", "月底之前"}:
        field = "when_end"
        clock = dt.time(22) if matched[0] == "周日22:00前" else dt.time(23, 59)
    expected = dt.datetime.combine(target, clock).isoformat(timespec="seconds")
    other = "when_end" if field == "when_start" else "when_start"
    if event[field] != expected or event[other] is not None:
        return "模糊时间与原文日期、时刻或起止含义不一致"
    return ""


def merge_fuzzy_model_events(
    rule_events: list[dict[str, Any]], modeled: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把已通过短语校验的单个时刻覆盖到规则事件，允许清除规则猜测的时刻。"""
    if not modeled or len(modeled) != 1:
        return rule_events
    if not rule_events:
        return modeled
    if len(rule_events) != 1:
        return rule_events
    merged = dict(rule_events[0])
    candidate = modeled[0]
    merged["when_start"] = candidate.get("when_start")
    merged["when_end"] = candidate.get("when_end")
    for field in ("where", "what"):
        if not merged.get(field) and candidate.get(field):
            merged[field] = candidate[field]
    if CONFIDENCE_RANK.get(str(candidate.get("confidence") or "low"), 0) > CONFIDENCE_RANK.get(
        str(merged.get("confidence") or "low"), 0
    ):
        merged["confidence"] = candidate["confidence"]
    return [merged]


def batch_supplement_events(
    entries: list[tuple[str, list[dict[str, Any]]]],
    settings: Any,
    *,
    now: dt.datetime | None = None,
    deadline: float | None = None,
) -> tuple[dict[int, list[dict[str, Any]]], str]:
    """A3 批级补抽：整批待补表达经统一预算调度**一次**完成补抽+跨表达归并。

    ``entries`` 是 ``[(原文, 规则事件)]``，规则事件可以为空列表（规则没抽到也要问）。
    返回 ``(supplements, error)``：supplements 的键是 **1-based entry_id**（该条在原始
    entries 中的位置；空正文会被跳过但不会重编号），同正文不同记录各自独立对齐，
    不再按原文字符串合并；值是可直接交给 :func:`merge_model_events` 的模型事件列表。
    单条也发请求；任何失败（无条目、预算耗尽、抛错、非 JSON、条目不合规）都返回
    ``({}, 原因)``，调用方保持规则结果不变。禁止在这里逐条调模型——整批只发一次请求。
    """
    usable = {
        str(index): (index, normalize_text(str(text or "")), events)
        for index, (text, events) in enumerate(entries, start=1)
        if str(text or "").strip()
    }
    if not usable:
        return {}, ""
    reference = now if now is not None else now_local()
    if not isinstance(reference, dt.datetime):
        return {}, "批级补抽缺少有效的当前时间参考"
    anchor_lines = []
    for entry_id, (_, text, events) in usable.items():
        anchors = json.dumps(events, ensure_ascii=False)
        anchor_lines.append("entry_id=%s 原文：%s\n规则锚点：%s" % (entry_id, text, anchors))
    messages = [
        {"role": "system", "content": _BATCH_SUPPLEMENT_PROMPT},
        {
            "role": "user",
            "content": "当前时间：%s\n\n%s"
            % (reference.strftime("%Y-%m-%d %H:%M"), "\n\n".join(anchor_lines)),
        },
    ]
    return run_request(
        "batch", settings, reference, (_BATCH_SUPPLEMENT_PROMPT, _BATCH_SUPPLEMENT_SCHEMA),
        [(normalize_text(str(text or "")), anchors) for text, anchors in entries], deadline,
        lambda: _request_batch(usable, settings, reference, messages, deadline), {},
    )


def _request_batch(usable, settings, reference, messages, deadline):
    timeout = 30
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {}, "批级补抽预算已耗尽"
        timeout = max(1, min(30, math.ceil(remaining)))
    with tracing.span("events.batch_supplement", entry_n=len(usable), timeout=timeout):
        try:
            reply = chat_completion(
                settings,
                messages,
                timeout=timeout,
                min_timeout=0,
                deadline=deadline,
                max_tokens=600,
                response_format=_BATCH_SUPPLEMENT_SCHEMA,
                thinking_fallback=True,
            )
        except Exception as error:  # noqa: BLE001 —— 补抽是锦上添花，失败不能连累规则底座
            LOGGER.warning("批级补抽失败，保留规则结果：%s", error)
            return {}, "批级补抽失败：%s" % error
        if deadline is not None and time.monotonic() >= deadline:
            return {}, "批级补抽预算耗尽（答复返回时已超时）"
        payload = _llm_json_array(reply)
        if payload is None:
            LOGGER.warning("批级补抽返回的不是 JSON 数组，保留规则结果：%s", str(reply)[:200])
            return {}, "批级补抽返回的不是 JSON 数组：%s" % (str(reply).strip()[:120] or "空回复")
        supplements: dict[int, list[dict[str, Any]]] = {}
        seen_ids: set[str] = set()
        notes: list[str] = []
        for entry in payload:
            if not isinstance(entry, dict):
                mark_uncacheable()
                continue
            raw_id = entry.get("entry_id")
            if not isinstance(raw_id, str) or raw_id not in usable:
                notes.append("批级补抽返回了无效条目编号")
                continue
            entry_id, text, rule_events = usable[raw_id]
            if raw_id in seen_ids:
                supplements.pop(entry_id, None)
                notes.append("批级补抽返回了重复条目编号")
                continue
            seen_ids.add(raw_id)
            fuzzy = fuzzy_batch_text(text)
            event, entry_notes = _llm_event(entry, reference=reference, source=text, snap_clock=not fuzzy)
            notes.extend(entry_notes)
            if event is None:
                LOGGER.warning(
                    "批级补抽条目不合规（%s），丢弃：%s",
                    _llm_reject_reason(entry),
                    str(entry)[:200],
                )
                continue
            if fuzzy:
                fuzzy_error = _fuzzy_batch_error(event, text, reference)
                if fuzzy_error:
                    notes.append(fuzzy_error)
                if fuzzy_error or entry_notes:
                    continue
            else:
                if entry_notes:
                    continue
                _override_model_times([event], rule_events, text)
            supplements[entry_id] = [event]
        tracing.annotate(supplement_n=len(supplements))
        if payload and not supplements:
            notes.insert(0, "批级补抽返回的 %d 条都不合规范" % len(payload))
        return supplements, "；".join(dict.fromkeys(notes))


# ---------------------------------------------------------------------------
# C：模糊时间解析（W175 建、W254 接线、W258 改由批响应承担）。规则抽不到/抽不准的
# 模糊说法不再逐条问模型：生产路径上由 A3 批级补抽的同一次请求完成（prompt 已含
# 截止/晚自习后/绝对日期优先语义），resolve_fuzzy_time/_apply_fuzzy_time 保留为
# 可单独调用的工具函数与测试对象，失败回退现状。

_FUZZY_TIME_WORDS = (
    "下周找个时间", "找个时间", "月底前", "月底之前", "尽快", "最近", "抽空",
    "回头", "改天", "过两天", "过几天", "这两天", "择日", "另约", "晚些时候",
    # W254 固定覆盖的三个短语。「下周五之前」「周日22:00前」规则能算出日期，但
    # 「周X+前」不在截止词表里，钟点会落成开始时刻而不是截止；「晚自习后」规则
    # 只会按「晚」给 19:00，丢掉「自习结束后」的语义——都交给模型换算。
    "下周五之前", "明天晚自习后", "周日22:00前",
)

# 「老地方/下班前」这类没有可核对依据的说法不许猜成具体字段：命中即拒收模型结果。
_FUZZY_UNRESOLVABLE = ("老地方", "下班前")

_FUZZY_TIME_PROMPT = (
    "用户消息里有一个模糊的时间说法（如「月底前」「尽快」「下周找个时间」"
    "「下周五之前」「明天晚自习后」「周日22:00前」）。"
    "按给定的当前时间把它换算成一个具体的本机本地时间，只输出 JSON 数组，"
    "不要解释、不要代码块围栏；实在推不出来就输出 []。\n"
    "每个元素的格式："
    '{"original": "月底前", "resolved": "2026-11-30T23:59:00", "basis": "当前11月，月底即11月30日，截止语境取23:59"}\n'
    "规则：resolved 是 ISO 8601 秒级；相对星期（下周X/周X）必须按给定当前时间推算，"
    "不许沿用示例里的日期；「之前/前」是截止语义，无钟点时取当天 23:59；"
    "「晚自习后」这类校园作息按最合理的结束时刻（如 21:30）给出并在 basis 写明依据；"
    "「尽快/抽空/回头」这类没有确定日期的，"
    "按最合理的近期默认（如当天或次日截止）给出并在 basis 里写明依据；"
    "basis 一句话说明推算依据，original 原样抄回模糊说法。不许编造原文没有的日期约束。"
)

_FUZZY_TIME_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "fuzzy_time_list",
        "strict": True,
        "schema": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "original": {"type": "string"},
                    "resolved": {"type": ["string", "null"]},
                    "basis": {"type": "string"},
                },
                "required": ["original", "resolved", "basis"],
                "additionalProperties": False,
            },
        },
    },
}


def fuzzy_time_hit(text: str) -> bool:
    """原文是否含规则引擎覆盖不了的模糊时间说法。"""
    source = str(text or "")
    return any(word in source for word in _FUZZY_TIME_WORDS)


# W254：模糊说法换算出的时间落在事件的哪个字段。原文有钟点（「周日22:00前」）时
# 规则已把钟点抽成 when_start，fuzzy 结果只补截止；没有钟点（「下周五之前」「明天
# 晚自习后」）时规则给的是时段默认值，不可信，fuzzy 结果直接当开始时间。
def _fuzzy_target_field(source: str) -> str:
    return "when_end" if _CLOCK_RE.search(source) else "when_start"


def _apply_fuzzy_time(
    events: list[dict[str, Any]],
    source: str,
    settings: Any,
    *,
    reference: dt.datetime,
    deadline: float | None,
) -> tuple[list[dict[str, Any]], str]:
    """W254 生产接线：resolve_fuzzy_time 的结果并进事件列表。

    - 只在命中模糊词表、且原文没有绝对月日写法时问模型（绝对日期优先）。
    - 「老地方/下班前」这类没有可核对依据的说法一律拒收，保持 unresolved。
    - 模型/规则任何异常都静默回退到现有事件，原因写进返回的 error，不抛异常。
    """
    if not source or not fuzzy_time_hit(source):
        return events, ""
    if any(word in source for word in _FUZZY_UNRESOLVABLE):
        # 「老地方/下班前」没有可核对依据：不猜、也不额外花一次模型调用，
        # 但把原因写进状态，页面能解释为什么这条没时间。
        return events, "含无法确定时间的说法（老地方/下班前），保持未解析"
    if _MONTH_DAY_RE.search(source) or _BARE_DAY_RE.search(source):
        # 绝对日期优先：原文写了「11月30日」「二十八号」这类硬日期就不让模糊解析改写。
        return events, ""
    try:
        when, basis, note = resolve_fuzzy_time(
            source, settings, now=reference, deadline=deadline
        )
    except Exception as exc:  # noqa: BLE001 —— 兜底：解析器自身缺陷也不许炸主流程
        LOGGER.warning("模糊时间解析异常，回退规则结果：%s", exc)
        return events, "模糊时间解析失败：%s" % exc
    if when is None:
        return events, note
    field = _fuzzy_target_field(source)
    iso = when.strftime("%Y-%m-%dT%H:%M:%S")
    merged = [dict(event) for event in events]
    # 「之前/前」是截止语义：换算出的时间是终点不是起点。无钟点短语
    # （「下周五之前」）开始留空，免得页面显示成「下周五23:59开始」；
    # 有钟点短语（「周日22:00前」）规则已把钟点抽成开始，只补截止。
    deadline_semantics = bool(re.search(r"(?:之?前)(?![后头])", source))
    if not merged:
        start = None if (field == "when_start" and deadline_semantics) else (
            iso if field == "when_start" else None
        )
        end = iso if (field == "when_end" or deadline_semantics) else None
        merged.append(
            {
                "when_start": start,
                "when_end": end,
                "where": "",
                "what": source.strip()[:80],
                "confidence": "medium",
            }
        )
    elif field == "when_start":
        if deadline_semantics:
            merged[0]["when_end"] = iso
            # 「下周五之前」：规则/锚点给的开始是时段默认值（9:00），不可信，清掉。
            # 原文没有钟点写法时模型给的钟点同样无依据（snap 不动它但也是编的），
            # 一并清掉；有钟点写法走 when_end 分支，不会到这里。
            merged[0]["when_start"] = None
        else:
            # 「明天晚自习后」：fuzzy 给的是事件时刻，规则/模型按「晚」猜的
            # 19:00 不可信；若已带截止且新起点晚于它，截止一并作废（不猜）。
            merged[0]["when_start"] = iso
            old_end = merged[0].get("when_end")
            if old_end and old_end < iso:
                merged[0]["when_end"] = None
    else:
        for event in merged:
            if not event.get("when_end"):
                event["when_end"] = iso
                break
        else:
            merged[0]["when_end"] = iso
    # 截止不得早于开始：先做与规则路径同款的 +12h 口语修正（「9点到5点」的5点
    # 指下午），修完仍倒挂才视为不可信，整段放弃并写明原因。
    for event in merged:
        start_value = event.get("when_start")
        end_value = event.get("when_end")
        if start_value and end_value and end_value < start_value:
            try:
                end_dt = dt.datetime.fromisoformat(end_value)
            except ValueError:
                end_dt = None
            if end_dt is not None and end_dt.hour < 12:
                shifted = (end_dt + dt.timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S")
                if shifted >= start_value:
                    event["when_end"] = shifted
                    continue
            LOGGER.warning(
                "模糊时间解析结果早于开始时间（%s < %s），按没写时间处理",
                end_value, start_value,
            )
            return events, "模糊时间解析给出的截止早于开始，已丢弃"
    if basis:
        LOGGER.info("模糊时间解析命中：%s → %s（%s）", source[:40], iso, basis[:60])
    return merged, note


def resolve_fuzzy_time(
    text: str,
    settings: Any,
    *,
    now: dt.datetime | None = None,
    deadline: float | None = None,
) -> tuple[dt.datetime | None, str, str]:
    """C：把模糊时间说法解析成绝对时间；返回 ``(时间, 依据, error)``。

    不含模糊词、预算耗尽、模型失败、返回不合规、超窗一律 ``(None, "", 原因或空)``，
    调用方保持现状（该没时间还是没时间）。时间过 :func:`plausible_llm_time` 同一闸门。
    """
    source = str(text or "").strip()
    if not source or not fuzzy_time_hit(source):
        return None, "", ""
    reference = now or now_local()
    messages = [
        {"role": "system", "content": _FUZZY_TIME_PROMPT},
        {
            "role": "user",
            "content": "当前时间：%s\n消息原文：%s" % (reference.strftime("%Y-%m-%d %H:%M"), source),
        },
    ]
    timeout = 30
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "", "模糊时间解析预算已耗尽"
        timeout = max(1, min(30, math.ceil(remaining)))
    with tracing.span("events.fuzzy_time", timeout=timeout):
        try:
            reply = chat_completion(
                settings,
                messages,
                timeout=timeout,
                min_timeout=0,
                deadline=deadline,
                max_tokens=300,
                response_format=_FUZZY_TIME_SCHEMA,
                thinking_fallback=True,
            )
        except Exception as error:  # noqa: BLE001 —— 解析失败回退现状，不抛给调用方
            LOGGER.warning("模糊时间解析失败，按没写时间处理：%s", error)
            return None, "", "模糊时间解析失败：%s" % error
        if deadline is not None and time.monotonic() >= deadline:
            return None, "", "模糊时间解析预算耗尽（答复返回时已超时）"
        payload = _llm_json_array(reply)
        if payload is None:
            return None, "", "模糊时间解析返回的不是 JSON 数组：%s" % (str(reply).strip()[:120] or "空回复")
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            when, note = plausible_llm_time(
                entry.get("resolved"), reference, source, snap_clock=True
            )
            if when is None:
                if note:
                    LOGGER.warning("模糊时间解析结果被闸门拦下：%s", note)
                continue
            basis = str(entry.get("basis") or "").strip()[:120]
            return when, basis, note
        return None, "", "模糊时间解析没有给出可用时间"


__all__ = [
    "CONFIDENCE_RANK",
    "batch_supplement_events",
    "extract_events",
    "extract_events_llm",
    "extract_events_llm_status",
    "fuzzy_time_hit",
    "merge_model_events",
    "plausible_llm_time",
    "resolve_fuzzy_time",
]
