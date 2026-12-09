"""群消息分析内核：纯计算部分（文本清洗、时间解析、截止时间、打分、去重与文案）。

供应链脱钩：本模块从仓库根 ``qq_digest.py`` 逐字迁出，不反向 import 它。
``qq_digest.py`` 保留同名转发，旧调用方与既有测试的 patch 面不变。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import difflib
import os
import re
from typing import Any, Iterable, Mapping

URGENT_WORDS = (
    "紧急",
    "加急",
    "火速",
    "立刻",
    "立即",
    "马上",
    "尽快",
    "务必",
    "速交",
    "速回",
    "截至",
    "截止",
    "最晚",
    "过期不候",
    "逾期",
    "最后期限",
)

ACTION_WORDS = (
    "提交",
    "上交",
    "交到",
    "交至",
    "填写",
    "填好",
    "填报",
    "完成",
    "报名",
    "签到",
    "确认",
    "回复",
    "参加",
    "准备",
    "上传",
    "下载",
    "打印",
    "领取",
    "缴纳",
    "缴费",
    "注册",
    "选课",
    "集合",
    "开会",
    "参加考试",
    "复习",
    "预习",
    "背诵",
    "完成作业",
    "汇总",
    "统计",
    "登记",
    "核对",
    "投票",
    "接龙",
    "交表",
    "发到",
    "发给",
    "发送给",
)

ACADEMIC_WORDS = (
    "作业",
    "实验",
    "报告",
    "论文",
    "课程",
    "考试",
    "测验",
    "期中",
    "期末",
    "课设",
    "课程设计",
    "实践",
    "实习",
    "学分",
    "选课",
    "习题",
    "教材",
    "课内",
    "课后",
    "大作业",
    "毕设",
    "答辩",
    "开题",
    "查重",
    "参考文献",
)

ADMIN_WORDS = (
    "通知",
    "安排",
    "表格",
    "名单",
    "材料",
    "盖章",
    "签字",
    "审核",
    "备案",
    "报名表",
    "统一",
    "班级",
    "年级",
    "学院",
    "教务",
    "班会",
    "会议",
    "场地",
    "宿舍",
)

AUTHORITY_WORDS = (
    "老师",
    "辅导员",
    "教务",
    "班主任",
    "班长",
    "学委",
    "学习委员",
    "年级",
    "学院",
    "办公室",
    "官方",
    "管理员",
    "群主",
    "助教",
    "任课",
    "院办",
    "系主任",
)

DIRECTIVE_WORDS = (
    "请",
    "务必",
    "需要",
    "要求",
    "必须",
    "记得",
    "别忘",
    "不要忘",
    "统一",
    "一律",
    "按时",
    "尽快",
    "大家",
    "全体",
    "各位",
    "所有",
)

ACK_ONLY = ("收到", "好的", "好", "谢谢", "谢啦", "嗯", "嗯嗯", "ok", "OK", "1", "+1", "辛苦了")

ATTACHMENT_PLACEHOLDER = re.compile(
    r"^\s*\[(?:文件|图片|视频|语音|表情|动画表情|位置|链接|音乐|小程序)\]"
)

CHATTER_MARKERS = ("哈哈哈", "哈哈", "hhhh", "233", "草", "笑死", "梗图", "表情包", "狗头")

@dataclasses.dataclass(frozen=True)
class Message:
    """一条被解析出来的群消息。时间一律是「本地朴素时间、精确到秒」。"""

    timestamp: dt.datetime | None
    sender: str
    text: str
    source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "sender", "" if self.sender is None else str(self.sender))
        object.__setattr__(self, "text", "" if self.text is None else str(self.text))
        object.__setattr__(self, "source", "" if self.source is None else str(self.source))
        stamp = self.timestamp
        if stamp is None or stamp == "":
            object.__setattr__(self, "timestamp", None)
            return
        if isinstance(stamp, str):
            stamp = parse_timestamp(stamp)
            object.__setattr__(self, "timestamp", stamp)
            return
        if not isinstance(stamp, dt.datetime):
            raise TypeError("timestamp 必须是 datetime 或 None")
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone().replace(tzinfo=None)
        object.__setattr__(self, "timestamp", stamp.replace(microsecond=0))

_SPACE_RUN = re.compile(r"[\s\u00a0\u3000]+")

_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)

def clean_text(value: Any) -> str:
    """把任意输入压成一行干净文本：去不可见字符、把连续空白压成一个空格。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    text = value.translate(_INVISIBLE).replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\n", " ")
    return _SPACE_RUN.sub(" ", text).strip()

def normalize_for_match(value: Any) -> str:
    """用于「像不像同一句话」的归一化：去标点、统一大小写、只留文字数字。"""
    text = clean_text(value).lower()
    if not text:
        return ""
    kept = []
    for char in text:
        if char.isalnum():
            kept.append(char)
        elif char.isspace():
            kept.append(" ")
    return " ".join("".join(kept).split())

_DATE_TIME_PATTERNS = (
    re.compile(r"^(?P<y>\d{4})[-/.](?P<m>\d{1,2})[-/.](?P<d>\d{1,2})[ T]+(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?"),
    re.compile(r"^(?P<y>\d{4})[-/.](?P<m>\d{1,2})[-/.](?P<d>\d{1,2})$"),
    re.compile(r"^(?P<m>\d{1,2})月(?P<d>\d{1,2})日?\s*(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?"),
    re.compile(r"^(?P<m>\d{1,2})月(?P<d>\d{1,2})日?$"),
    re.compile(r"^(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?$"),
)

def _build_datetime(
    year: int, month: int, day: int, hour: int, minute: int, second: int
) -> dt.datetime | None:
    """hour=24 表示次日 0 点（课程群常见写法），其余越界一律返回 None。"""
    if hour == 24:
        if minute or second:
            return None
        try:
            return dt.datetime(year, month, day) + dt.timedelta(days=1)
        except ValueError:
            return None
    try:
        return dt.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None

def parse_timestamp(value: Any, *, now: dt.datetime | None = None) -> dt.datetime | None:
    """把各种时间写法归一成朴素本地时间；认不出返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None, microsecond=0) if value.tzinfo is None else value.astimezone().replace(tzinfo=None, microsecond=0)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _from_epoch(float(value))
    text = clean_text(value)
    if not text:
        return None
    if re.fullmatch(r"\d{9,19}", text):
        return _from_epoch(float(text))
    anchor = now or dt.datetime.now()
    head = text[:32]
    for pattern in _DATE_TIME_PATTERNS:
        found = pattern.match(head)
        if not found:
            continue
        parts = found.groupdict()
        year = int(parts["y"]) if parts.get("y") else anchor.year
        month = int(parts["m"])
        day = int(parts["d"])
        hour = int(parts["H"]) if parts.get("H") else 0
        minute = int(parts["M"]) if parts.get("M") else 0
        second = int(parts["S"]) if parts.get("S") else 0
        built = _build_datetime(year, month, day, hour, minute, second)
        if built is not None:
            return built
        break
    try:
        parsed = dt.datetime.fromisoformat(text.replace("/", "-").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None, microsecond=0)
    return parsed.replace(microsecond=0)

def _from_epoch(seconds: float) -> dt.datetime | None:
    """秒级 / 毫秒级时间戳都接（>1e11 当毫秒）。"""
    if seconds <= 0:
        return None
    if seconds > 1e12:
        seconds = seconds / 1000.0
    try:
        return dt.datetime.fromtimestamp(seconds).replace(microsecond=0)
    except (OverflowError, OSError, ValueError):
        return None

def format_deadline(value: dt.datetime | None) -> str:
    """截止时间的展示写法：有具体时分带上，没有就只给日期。"""
    if not isinstance(value, dt.datetime):
        return ""
    if value.hour or value.minute:
        return value.strftime("%Y-%m-%d %H:%M")
    return value.strftime("%Y-%m-%d")

def clean_child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """给子进程用的环境变量：去掉 IDE/代理/解释器注入的键，其余原样保留。"""
    env = dict(os.environ if base is None else base)
    for key in list(env):
        upper = key.upper()
        if upper.endswith("_PROXY") or upper in {"ALL_PROXY", "NO_PROXY"}:
            env.pop(key, None)
        elif upper.startswith("CLIENT_") or upper.startswith("CODEBUDDY_") or upper.startswith("IDE_"):
            env.pop(key, None)
        elif upper in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV", "CONDA_PREFIX"}:
            env.pop(key, None)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env

def _similarity(left: str, right: str) -> float:
    import difflib

    return difflib.SequenceMatcher(None, left, right).ratio()

def similar_text(left: str, right: str, threshold: float = 0.88) -> bool:
    """两段文本是不是「同一件事」：归一化后比对，短文本要求完全一致。"""
    a = normalize_for_match(left)
    b = normalize_for_match(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 12 or len(b) < 12:
        return False
    if a in b or b in a:
        shorter = min(len(a), len(b))
        if shorter >= 0.7 * max(len(a), len(b)):
            return True
    return _similarity(a, b) >= threshold

def _item_text(item: Mapping[str, Any]) -> str:
    message = item.get("message")
    text = ""
    if isinstance(message, Message):
        text = message.text
    elif isinstance(message, Mapping):
        try:
            text = str(message.get("text") or "")
        except Exception:
            text = ""
    text = text or str(item.get("summary") or "")
    return text

def _item_group(item: Mapping[str, Any]) -> str:
    return str(item.get("group_name") or item.get("group") or item.get("source") or "")

def _norm_groups(value: Any) -> list[str]:
    """把 ``duplicate_groups`` 归一成去重后的字符串列表，坏值跳过不抛。"""
    if isinstance(value, str):
        return []
    if isinstance(value, Mapping) or not isinstance(value, (list, tuple, set)):
        return []
    names: list[str] = []
    for entry in value:
        name = str(entry or "")
        if name and name not in names:
            names.append(name)
    return names

def dedupe_items(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """跨群同文案合并：保留第一条，把各群名收进 ``duplicate_groups``。

    容错口径：``items`` 不可迭代、条目不是 Mapping（含 None）、条目上取值
    出异常时，跳过该条不抛；``duplicate_groups`` 坏值归一成列表。
    """
    merged: list[dict[str, Any]] = []
    try:
        iterator = iter(items)
    except TypeError:
        return merged
    for raw in iterator:
        if not isinstance(raw, Mapping):
            continue
        try:
            item = dict(raw)
        except Exception:
            continue
        text = _item_text(item)
        group = _item_group(item)
        hits = None
        for kept in merged:
            kept_text = _item_text(kept)
            if text and kept_text and similar_text(text, kept_text):
                hits = kept
                break
        if hits is None:
            names = _norm_groups(item.get("duplicate_groups"))
            if group and group not in names:
                names.append(group)
            if names:
                item["duplicate_groups"] = names
            merged.append(item)
            continue
        names = _norm_groups(hits.get("duplicate_groups"))
        for value in (group, str(item.get("group_name") or item.get("group") or "")):
            if value and value not in names:
                names.append(value)
        if names:
            hits["duplicate_groups"] = names
    return merged

_LINK_RE = re.compile(r"https?://[^\s<>\"'）)】\]]+", re.I)

def extract_links(text: str) -> list[str]:
    """抽出正文里的链接（去掉句末标点，保留顺序去重）。"""
    found: list[str] = []
    for match in _LINK_RE.finditer(str(text or "")):
        url = match.group(0).rstrip(".,;:!?").strip()
        if url and url not in found:
            found.append(url)
    return found

def item_group(item: Mapping[str, Any]) -> str:
    for key in ("group_name", "group", "source"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value)
    message = item.get("message")
    if isinstance(message, Message) and message.source:
        return clean_text(message.source)
    if isinstance(message, Mapping):
        return clean_text(message.get("source") or "")
    return ""

_QUESTION_TAIL = re.compile(r"[?？]\s*$")

_QUESTION_MARKS = ("吗", "呢", "吧", "么")

def has_directive_notice(text: str) -> bool:
    """这句里有没有「命令别人做事」的味道（请/务必/需要/必须/大家…）。"""
    body = clean_text(text)
    if not body:
        return False
    for word in DIRECTIVE_WORDS:
        if word in body:
            return True
    for word in ACTION_WORDS:
        if word in body:
            return True
    return False

def is_colloquial_question(text: str) -> bool:
    """随口一问（闲聊），不是通知。有指令词的设问不算闲聊。"""
    body = clean_text(text)
    if not body or len(body) < 6:
        return False
    if has_directive_notice(body):
        return False
    if any(word in body for word in ("截止", "报名", "提交", "填写", "务必", "统一")):
        return False
    if _QUESTION_TAIL.search(body):
        return True
    if any(mark in body for mark in _QUESTION_MARKS):
        return len(body) >= 12
    return False

_WEEKDAY_INDEX = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_WEEKDAY_RE = re.compile(
    r"(?P<prefix>下周|下星期|下礼拜|本周|这周|本星期|这星期|周|星期|礼拜)"
    r"(?:周|星期|礼拜)?\s*(?P<day>[一二三四五六日天])"
)

_RANGE_RE = re.compile(
    r"(?P<y1>\d{4})年(?P<m1>\d{1,2})月(?P<d1>\d{1,2})日?\s*[—\-~～至到]{1,2}\s*"
    r"(?:(?P<y2>\d{4})年)?(?P<m2>\d{1,2})月(?P<d2>\d{1,2})日?"
)

_YMD_RE = re.compile(r"(?:(?P<y>\d{4})年)?(?P<m>\d{1,2})月(?P<d>\d{1,2})日?")

_ISO_DATE_RE = re.compile(r"(?P<y>\d{4})[-/](?P<m>\d{1,2})[-/](?P<d>\d{1,2})")

_CN_NUMERALS = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
    "十三": 13, "十四": 14, "十五": 15, "十六": 16, "十七": 17,
    "十八": 18, "十九": 19, "二十": 20, "半": 30,
}

_HOUR_TOKEN = r"(?:\d{1,2}|十[一二三四五六七八九]?|[一二两三四五六七八九])"

_CLOCK_CN_RE = re.compile(
    r"(?P<merid>凌晨|早晨|早上|上午|中午|下午|傍晚|晚上|今晚|夜里|夜间)?\s*"
    r"(?P<h>" + _HOUR_TOKEN + r")\s*(?:[点时時])\s*"
    r"(?:(?P<half>半)|(?P<m>\d{1,2}|[一二三四五六七八九十]{1,3})\s*分?)?"
)

def _to_int(token: str | None, default: int = 0) -> int:
    """把「5」「五」「十一」这类数字写法转成整数。"""
    if not token:
        return default
    token = token.strip()
    if token.isdigit():
        return int(token)
    if token in _CN_NUMERALS:
        return _CN_NUMERALS[token]
    if token.startswith("十") and len(token) > 1 and token[1:] in _CN_NUMERALS:
        return 10 + _CN_NUMERALS[token[1:]]
    return default

_CLOCK_COLON_RE = re.compile(r"(?P<h>\d{1,2})\s*[:：]\s*(?P<m>\d{2})")

def _day_shift(body: str) -> int | None:
    """相对日（明天/后天/今天…）；月份日期另算。"""
    for word, delta in (
        ("大后天", 3),
        ("后天", 2),
        ("明早", 1),
        ("明晚", 1),
        ("明天", 1),
        ("明日", 1),
        ("明儿", 1),
        ("今晚", 0),
        ("今夜", 0),
        ("今天", 0),
        ("今日", 0),
        ("今儿", 0),
    ):
        if word in body:
            return delta
    return None

def _weekday_date(base: dt.datetime, prefix: str, day_char: str) -> dt.datetime | None:
    target = _WEEKDAY_INDEX.get(day_char)
    if target is None:
        return None
    monday = base.date() - dt.timedelta(days=base.weekday())
    if prefix in ("下周", "下星期", "下礼拜"):
        return dt.datetime.combine(monday + dt.timedelta(days=7 + target), dt.time())
    candidate = monday + dt.timedelta(days=target)
    if candidate < base.date():
        candidate += dt.timedelta(days=7)
    return dt.datetime.combine(candidate, dt.time())

def _clock_in(body: str) -> tuple[int, int, bool] | None:
    """返回 (时, 分, 是否需要顺延一天)；认不出返回 None。"""
    found = _CLOCK_COLON_RE.search(body)
    if found:
        hour = int(found.group("h"))
        minute = int(found.group("m"))
        if hour == 24:
            return (0, 0, True) if minute == 0 else None
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return (hour, minute, False)
        return None
    found = _CLOCK_CN_RE.search(body)
    if not found:
        return None
    hour = _to_int(found.group("h"), -1)
    minute = 30 if found.group("half") else _to_int(found.group("m"), 0)
    merid = found.group("merid") or ""
    if merid in ("下午", "傍晚", "晚上", "今晚", "夜里", "夜间") and hour < 12:
        hour += 12
    elif merid == "中午" and hour < 12:
        hour += 12
    elif merid in ("凌晨", "早晨", "早上", "上午") and hour == 12:
        hour = 0
    if hour == 24:
        return (0, 0, True) if minute == 0 else None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return (hour, minute, False)

def extract_deadline(message: Message) -> dt.datetime | None:
    """从正文里抽截止时间；纯闲聊、没有时间线索的一律 None。"""
    body = clean_text(getattr(message, "text", "") or "")
    if not body:
        return None
    if is_colloquial_question(body):
        return None
    if _QUESTION_TAIL.search(body) and not has_directive_notice(body):
        return None
    if ATTACHMENT_PLACEHOLDER.match(body) and not has_directive_notice(body):
        # 「[文件]截屏2026-10-07 16.33.44.png」里的日期是文件名，不是截止时间
        return None

    base = getattr(message, "timestamp", None) or dt.datetime.now()
    if not isinstance(base, dt.datetime):
        base = dt.datetime.now()

    day: dt.datetime | None = None
    range_hit = _RANGE_RE.search(body)
    if range_hit:
        year = int(range_hit.group("y2") or range_hit.group("y1"))
        day = _build_date(year, int(range_hit.group("m2")), int(range_hit.group("d2")))
    if day is None:
        ymd = _YMD_RE.search(body) or _ISO_DATE_RE.search(body)
        if ymd:
            year = int(ymd.group("y") or base.year)
            day = _build_date(year, int(ymd.group("m")), int(ymd.group("d")))
    if day is None:
        weekday_hit = _WEEKDAY_RE.search(body)
        if weekday_hit:
            day = _weekday_date(base, weekday_hit.group("prefix"), weekday_hit.group("day"))
    if day is None:
        shift = _day_shift(body)
        if shift is not None:
            day = base + dt.timedelta(days=shift)
    if day is None:
        return None

    clock = _clock_in(body)
    if clock is None:
        return day.replace(hour=23, minute=59, second=0, microsecond=0)
    hour, minute, roll = clock
    result = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if roll:
        result += dt.timedelta(days=1)
    return result

def _build_date(year: int, month: int, day: int) -> dt.datetime | None:
    try:
        return dt.datetime(year, month, day)
    except ValueError:
        return None

CATEGORIES = ("urgent", "action", "academic", "info")

def _hits(body: str, words: Iterable[str]) -> list[str]:
    return [word for word in words if word in body]

def analyze_message(message: Message) -> dict[str, Any]:
    """给一条消息打分、给类别、找截止时间。返回值是摘要与待办的公共输入。"""
    body = clean_text(getattr(message, "text", "") or "")
    sender = clean_text(getattr(message, "sender", "") or "")
    score = 0

    urgent_hits = _hits(body, URGENT_WORDS)
    action_hits = _hits(body, ACTION_WORDS)
    academic_hits = _hits(body, ACADEMIC_WORDS)
    admin_hits = _hits(body, ADMIN_WORDS)
    authority_hits = _hits(sender, AUTHORITY_WORDS)
    directive_hits = _hits(body, DIRECTIVE_WORDS)

    colloquial = is_colloquial_question(body)

    if urgent_hits:
        score += 3
    if action_hits:
        score += 2
    if academic_hits:
        score += 2
    if admin_hits:
        score += 1
    if authority_hits:
        score += 2
    if any(word in body for word in ("全体成员", "大家", "各位同学", "全体同学", "所有同学")):
        score += 1
    if extract_links(body):
        score += 1
    if len(body) >= 80:
        score += 1

    placeholder = bool(ATTACHMENT_PLACEHOLDER.match(body))
    if placeholder and not action_hits and not directive_hits:
        score -= 6
    if len(body) <= 5:
        score -= 3
    if body in ACK_ONLY:
        score -= 4
    if any(marker in body for marker in CHATTER_MARKERS):
        score -= 6
    if colloquial:
        score -= 6

    deadline = extract_deadline(message)
    if deadline is not None:
        score += 1
        stamp = getattr(message, "timestamp", None)
        if isinstance(stamp, dt.datetime) and deadline - stamp <= dt.timedelta(days=1):
            score += 1
            if "紧急" not in urgent_hits:
                urgent_hits = list(urgent_hits) + ["一天内"]

    tags: set[str] = set()
    if urgent_hits:
        tags.add("urgent")
    if action_hits:
        tags.add("action")
    if academic_hits:
        tags.add("academic")
    if admin_hits:
        tags.add("notice")
    if deadline is not None:
        tags.add("deadline")
    if authority_hits:
        tags.add("authority")
    if any(word in body for word in ("全体成员", "大家", "各位同学", "全体同学", "所有同学")):
        tags.add("broadcast")

    if colloquial:
        tags.discard("urgent")
        tags.discard("deadline")

    if colloquial:
        category = "info"
    elif urgent_hits or (deadline is not None and score >= 6):
        category = "urgent"
    elif action_hits:
        category = "action"
    elif academic_hits:
        category = "academic"
    else:
        category = "info"

    return {
        "message": message,
        "score": score,
        "category": category,
        "tags": tags,
        "deadline": deadline,
        "action_words": list(action_hits),
        "academic_words": list(academic_hits),
        "admin_words": list(admin_hits),
        "authority_words": list(authority_hits),
        "directive_words": list(directive_hits),
        "urgent": bool(urgent_hits) and not colloquial,
        "colloquial_question": colloquial,
        "has_attachment": placeholder,
    }

_SENTENCE_SPLIT = re.compile(r"[。！？!?；;\n]+")

def _trim(text: str, limit: int | None) -> str:
    """压到 limit 以内并补省略号；limit=None 表示不截断，原样返回清洗后的全文。"""
    body = clean_text(text)
    if limit is None:
        return body
    if limit <= 0:
        return ""
    if len(body) <= limit:
        return body
    return body[: max(0, limit - 1)].rstrip() + "…"

def short_summary(text: str, limit: int = 60) -> str:
    """压到 limit 以内并补省略号。"""
    return _trim(text, limit)

def local_summary(text: str, limit: int | None = 130) -> str:
    """本地摘要：取第一句有信息量的话，再压到 limit。

    limit=None 时返回整条清洗后的正文（不截断、不补省略号）——给「完整内容」那条路径用。
    """
    body = clean_text(text)
    if not body:
        return ""
    if limit is None:
        return body
    for piece in _SENTENCE_SPLIT.split(body):
        candidate = piece.strip(" ，、 ")
        if len(candidate) >= 6:
            return _trim(candidate, limit)
    return _trim(body, limit)

def local_action(text: str, limit: int | None = 110) -> str:
    """本地「要做什么」：取包含动作词的那一小句。

    limit=None 时返回整条清洗后的正文（不截断、不补省略号）。
    """
    body = clean_text(text)
    if not body:
        return ""
    if limit is None:
        return body
    for piece in _SENTENCE_SPLIT.split(body):
        candidate = piece.strip(" ，、 ")
        if any(word in candidate for word in ACTION_WORDS):
            return _trim(candidate, limit)
    return _trim(body, limit)

