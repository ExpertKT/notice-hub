"""收消息和规则接线。不启动推送。"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import unicodedata
from datetime import datetime
from typing import Any, Callable, Mapping

from noticehub.application.pipeline_metrics import INGEST_INSERTED, REALTIME_DETAIL
from noticehub.domain.message import MessageEvent
from noticehub.domain.time import parse_iso

_REALTIME_SOURCES = frozenset({"qqbot", "onebot", "dingtalk", "wechat", "chaoxing"})

_NOISE_PATTERN = re.compile(r"(?:\[(?:图片|表情|动画表情|image|emoji)\]\s*)+")
_HASH_INIT_LOCK = threading.Lock()


def _content_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", normalized).strip()


def _is_emoji_only(text: str) -> bool:
    chars = [char for char in text if not char.isspace()]
    if not chars:
        return False
    return all(
        unicodedata.category(char).startswith(("So", "Sk"))
        or unicodedata.category(char) in {"Mn", "Mc", "Cf"}
        for char in chars
    )


def _noise_kind(text: str) -> str:
    key = _content_key(text)
    if _NOISE_PATTERN.fullmatch(key):
        return "placeholder"
    if _is_emoji_only(key):
        return "emoji"
    return ""


def _time_value(value: Any) -> float:
    parsed = parse_iso(value)
    return parsed.timestamp() if parsed is not None else time.time()


def is_ingest_noise(text: str) -> bool:
    """历史补采与实时入口共用的纯图片/纯 emoji 过滤判定。"""
    return bool(_noise_kind(text))


def _record_ingest(service: Any, kind: str, event: MessageEvent, at: Any) -> None:
    realtime = event.source in _REALTIME_SOURCES
    if kind == INGEST_INSERTED and not realtime:
        return
    try:
        service.store.add_pipeline_event(kind, event.msg_id, REALTIME_DETAIL if realtime else "", at=at)
    except Exception as error:  # noqa: BLE001 - 指标写入不影响入站结果
        logger = getattr(service, "logger", None) or logging.getLogger(__name__)
        logger.warning("入站指标写入失败（%s）：%s", kind, type(error).__name__)


def _counter(service: Any, name: str, event: MessageEvent, at: Any) -> None:
    counters = getattr(service, "ingest_counters", None)
    if not isinstance(counters, dict):
        counters = {}
        service.ingest_counters = counters
    counters[name] = int(counters.get(name, 0)) + 1
    _record_ingest(service, name, event, at)


def _error_detail(error: Exception) -> str:
    from noticehub.ingest.attachments import _SECRET_FIELD, sanitize_llm_value

    # 词表含顶层分支，整体分组后才能保证每个键都连同完整的值一起打码。
    text = re.sub(
        rf'''(?i)(?<![\w.-])(["']?(?:{_SECRET_FIELD})["']?\s*[:=：]\s*)'''
        r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&"'<>]+)''',
        r"\1***",
        str(error),
    )
    text = sanitize_llm_value(text)
    text = re.sub(r'''(["'])(?:[A-Za-z]:[\\/]|\\\\|/).*?\1''', "***", text, flags=re.DOTALL)
    text = re.sub(r'''(?:[A-Za-z]:[\\/]|\\\\|(?<![\w:])/)[^\s"'<>;,，；]*''', "***", text)
    text = re.sub(r"(?i)\bsk-[a-z0-9_-]+\b|\b[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\b", "***", text)
    text = re.sub(r"(?i)(?<![\w.])(?:[\w-]+\.)+[a-z0-9]{1,16}\b|(?<!\w)\.[a-z][\w.-]*", "***", text)
    return f"{type(error).__name__}: {' '.join(text.split())[:200]}"


def _trace_decision(store: Any, msg_id: str, step: str, outcome: str, reason: str, logger: Any) -> None:
    try:
        from noticehub.application.decision_trace import record_step

        record_step(store, msg_id, step, outcome, reason)
    except Exception as error:  # noqa: BLE001 - 可选追溯缺失或写入失败不得改变入站结果
        logger.warning("入站决策追溯跳过（%s）：%s", step, type(error).__name__)


def _hash_key(event: MessageEvent) -> str:
    text = _content_key(event.content)
    if not text:
        return ""
    scoped = "\0".join((event.source, event.group_id, text))
    return hashlib.sha256(scoped.encode("utf-8")).hexdigest()


def _hash_state(service: Any) -> tuple[threading.Lock, dict[str, float]]:
    with _HASH_INIT_LOCK:
        lock = getattr(service, "_ingest_hash_lock", None)
        hashes = getattr(service, "_recent_ingest_hashes", None)
        if lock is None or not isinstance(hashes, dict):
            lock = threading.Lock()
            hashes = {}
            service._ingest_hash_lock = lock
            service._recent_ingest_hashes = hashes
        return lock, hashes


def _recent_duplicate(hashes: dict[str, float], digest: str, timestamp: float, window: float) -> bool:
    expired = [key for key, seen in hashes.items() if timestamp - seen >= window]
    for key in expired:
        hashes.pop(key, None)
    seen = hashes.get(digest)
    return seen is not None and timestamp - seen < window


def accept_message(
    event: MessageEvent,
    *,
    service: Any,
    record: Mapping[str, Any],
    now: Callable[[], Any],
) -> bool:
    """是否新插入。重复消息返回 False，并且不跑规则。"""
    store = service.store
    settings = service.settings
    logger = service.logger
    msg_id = event.msg_id
    if not msg_id:
        logger.warning("忽略没有 msg_id 的消息：%s", str(record)[:200])
        return False
    group_id = event.group_id
    source = event.source
    if source == "dingtalk":
        accepted = bool(settings.dingtalk_group_whitelist) and group_id in settings.dingtalk_group_whitelist
    elif source == "chaoxing":
        accepted = bool(settings.chaoxing_enabled and settings.chaoxing_group_whitelist) and group_id in settings.chaoxing_group_whitelist
    elif source == "wechat":
        accepted = bool(settings.wechat_enabled and settings.wechat_group_whitelist) and group_id in settings.wechat_group_whitelist
    else:
        accepted = not group_id or settings.accepts_group(group_id)
    if not accepted:
        logger.debug("忽略白名单外的群：%s", group_id)
        return False
    if isinstance(record, dict):
        record.pop("_ingest_error", None)
        record.pop("_ingest_error_detail", None)
        record.pop("_ingest_skip", None)
    arrival = now()
    kind = _noise_kind(event.content)
    if kind:
        reason = "noise_placeholder" if kind == "placeholder" else "noise_emoji"
        if isinstance(record, dict):
            record["_ingest_skip"] = reason
        _counter(service, reason, event, arrival)
        _trace_decision(store, msg_id, "noise_filter", "reject", reason, logger)
        logger.debug("忽略入站噪声：%s", kind)
        return False
    try:
        hours = float(getattr(settings, "dedupe_hours", 6))
    except (TypeError, ValueError):
        hours = 6.0
    window = max(0.0, hours * 3600)
    # Dedupe window measures arrival time, not the message's historical timestamp.
    timestamp = _time_value(arrival)
    digest = _hash_key(event) if window > 0 else ""
    group_name = event.group_name or settings.group_name(group_id)
    try:
        hash_lock, hashes = _hash_state(service)
        with hash_lock:
            if digest and window > 0 and _recent_duplicate(hashes, digest, timestamp, window):
                if isinstance(record, dict):
                    record["_ingest_skip"] = "duplicate_hash"
                _counter(service, "duplicate_hash", event, arrival)
                _trace_decision(store, msg_id, "hash_dedupe", "reject", "duplicate_hash", logger)
                logger.debug("忽略近期重复消息 hash=%s", digest[:12])
                return False
            inserted = store.insert_message(
                msg_id=msg_id,
                group_id=group_id,
                content=event.content,
                source_text=event.source_text,
                ts=event.ts,
                received_at=event.received_at or now(),
                source=source,
                event=event.event,
                sender_id=event.sender_id,
                sender_name=event.sender_name,
                group_name=group_name,
            )
            if inserted and digest and window > 0:
                hashes[digest] = timestamp
    except Exception as error:  # noqa: BLE001 - 入库失败不能让机器人线程崩掉
        logger.exception("消息入库失败：%s", msg_id)
        if isinstance(record, dict):
            record["_ingest_error"] = "storage_error"
            record["_ingest_error_detail"] = _error_detail(error)
        return False
    if not inserted and isinstance(record, dict):
        record.pop("_ingest_error", None)
    if inserted:
        _record_ingest(service, INGEST_INSERTED, event, arrival)
        logger.info(
            "收到消息 group=%s sender=%s id=%s text=%s",
            group_name,
            record.get("sender_name") or record.get("sender_id") or "?",
            msg_id,
            str(record.get("content") or "")[:60].replace("\n", " "),
        )
        apply_rules(
            record,
            msg_id,
            group_id,
            group_name,
            store=store,
            settings=settings,
            logger=logger,
        )
    return inserted


def apply_rules(
    record: Mapping[str, Any],
    msg_id: str,
    group_id: str,
    group_name: str,
    *,
    store: Any,
    settings: Any,
    logger: Any,
) -> None:
    """命中就进待办。规则读不出来、匹配或建待办失败，都不影响收消息。"""
    if not settings.lab_rules:
        return
    try:
        from noticehub.ingest import rules as rules_module

        loaded = rules_module.load_rules(settings)
        parsed = rules_module.parse_rules(loaded["rules"])
        if not parsed:
            return
        hits = rules_module.match(
            {
                "content": str(record.get("content") or ""),
                "group_id": group_id,
                "sender": str(record.get("sender_id") or record.get("sender_name") or ""),
                "at_me": bool(record.get("at_me")),
            },
            parsed,
        )
    except Exception:  # noqa: BLE001 - 规则故障不能影响收消息
        logger.exception("规则匹配失败，本条消息按未命中处理：%s", msg_id)
        return
    if not hits:
        return
    text = str(record.get("content") or "").strip()
    for hit in hits:
        payload = (hit.get("action") or {}).get("payload") or {}
        summary = str(payload.get("summary") or "").strip() or text.splitlines()[0][:60] or "(规则命中)"
        category = str(payload.get("category") or "action")
        try:
            importance = int(payload.get("importance") or 3)
        except (TypeError, ValueError):
            importance = 3
        try:
            store.upsert_task(
                task_key=f"rule:{hit.get('rule_id')}:{msg_id}",
                summary=summary[:200],
                category=category,
                importance=importance,
                groups=[group_name] if group_name else [],
                sender=str(record.get("sender_name") or record.get("sender_id") or ""),
                source="rule",
                status="candidate",
                classification_reason=f"规则 {hit.get('rule_id')} 命中",
            )
        except Exception:  # noqa: BLE001 - 建待办失败不能影响收消息
            logger.exception("规则命中的消息建待办失败：%s", msg_id)
