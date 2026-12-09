"""待办资格。不写库。措辞判断与文本清洗在本模块内实现，不再导入 qq_digest。"""

from __future__ import annotations

import re
from typing import Any

# 与旧版判定同一张词表；改动这里等于改判定口径，要用例同步。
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
QUESTION_WORDS = ("截止", "报名", "提交", "填写", "务必", "统一")

_QUESTION_TAIL = re.compile(r"[?？]\s*$")
_QUESTION_MARKS = ("吗", "呢", "吧", "么")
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
    if any(word in body for word in QUESTION_WORDS):
        return False
    if _QUESTION_TAIL.search(body):
        return True
    if any(mark in body for mark in _QUESTION_MARKS):
        return len(body) >= 12
    return False


def _item_group_id(item: dict[str, Any]) -> str:
    record = item.get("record")
    if not isinstance(record, dict):
        record = {}
    return str(item.get("group_id") or record.get("group_id") or "")


def _item_group_name(item: dict[str, Any]) -> str:
    message = item.get("message")
    return str(item.get("group_name") or getattr(message, "source", "") or "")


def is_quiet_group_item(item: dict[str, Any], settings: Any) -> bool:
    group_id = _item_group_id(item)
    if group_id and settings.is_quiet_group(group_id):
        return True
    return settings.is_quiet_group_name(_item_group_name(item))


def is_notice_item(item: dict[str, Any], settings: Any) -> bool:
    """低优先级群里只保留像通知的内容，普通讨论不进入摘要。"""
    message = item.get("message")
    text = str(getattr(message, "text", "") or "")
    if bool(item.get("colloquial_question")):
        return False
    if is_colloquial_question(text) and not has_directive_notice(text):
        return False
    tags = set(item.get("tags") or ())
    if tags & {"authority", "broadcast"}:
        return True
    if has_directive_notice(text):
        return True
    return bool(tags & {"action", "academic", "notice"})


def is_task_eligible(item: dict[str, Any], settings: Any) -> bool:
    """历史回填、待办同步和截止提醒共用的防误报门槛。"""
    quiet = is_quiet_group_item(item, settings)
    if quiet and not is_notice_item(item, settings):
        return False
    message = item.get("message")
    text = str(getattr(message, "text", "") or "")
    if is_colloquial_question(text) and not has_directive_notice(text):
        return False
    category = str(item.get("category") or "info")
    action = str(item.get("action") or "")
    deadline = item.get("deadline_dt") or item.get("deadline")
    if quiet:
        return category in {"urgent", "action"} or bool(action and has_directive_notice(text))
    return category in {"urgent", "action"} or bool(action) or bool(deadline)
