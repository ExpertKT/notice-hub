"""调度和历史回填。推送仍由调用方的 _publish 完成。"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import time
from dataclasses import replace
from typing import Any, Callable

from noticehub.application import task_verdict
from noticehub.domain.time import iso, parse_iso
from noticehub.infrastructure.sqlite import task_changes
from noticehub.ingest.summarizer import (
    Digest,
    analyse_records,
    build_digest,
    classify_task_item,
    is_task_eligible,
    payload_to_item,
    urgent_analyses,
)

# 事件抽取置信度 → 待办置信度上限；与 LLM 分类置信度取较低者（low 不产生待办）。
EVENT_CONFIDENCE_CAP = {"low": 0.30, "medium": 0.55, "high": 0.80}
FORCE_FLUSH_MULTIPLIER = 6

LOGGER = logging.getLogger(__name__)


def _group_names(host: Any) -> dict[str, str]:
    """群名只用于显示；读不到就退回群号，绝不能因此让推送失败。"""
    try:
        return host.store.group_names() or {}
    except Exception:  # noqa: BLE001 - 摘要正文的显示名读不到不值得中断推送
        LOGGER.warning("读取群名失败，推送里先显示群号", exc_info=True)
        return {}


def _capture_cancellations(host: Any, analyses: list[dict[str, Any]]) -> None:
    """不带截止时间的取消通知也要有机会进入变更确认。"""
    names: dict[str, str] | None = None
    for item in analyses:
        record = item["record"]
        text = str(record.get("source_text") or item["message"].text)
        key = item["msg_id"]
        if not key or record.get("source") == "onebot-catchup" or task_verdict.change_hint(text) != "dismiss":
            continue
        if task_changes.linked_task_id(host.store, key) is not None:
            continue
        if names is None:
            names = _group_names(host)
        group = names.get(item["group_id"]) or host.settings.group_aliases.get(item["group_id"]) or item["group_name"]
        fields = {"groups": [group]} if group else {}
        verdict = task_verdict.explicit_verdict(host.store, fields, action="dismiss", source_text=text)
        if verdict is not None:
            task_verdict.apply_verdict(host.store, verdict, task_key=key, upsert_kwargs=fields, source_text=text)


def _verdicts(host: Any, records: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    """本批消息的模型判定：msg_id → (verdict, method)。

    先看库里已落的判定（以前判过就直接复用）；没判过的只判这一批，不扫全库。
    任何失败都退回空字典，摘要线照旧走规则——判定失败不许把推送流程带崩。
    """
    if not bool(getattr(host.settings, "llm_enabled", False)):
        return {}
    backend = str(getattr(host.settings, "llm_backend", "auto") or "auto").strip().lower()
    has_key = bool(str(getattr(host.settings, "dashscope_api_key", "") or "").strip())
    if backend in {"auto", "openai"} and not has_key:
        # auto 下没配置密钥时只能去起 codebuddy CLI，那会一路卡到超时；
        # 判定不值得让整轮摘要等它，直接退回规则。
        return {}
    ids = [str(record.get("msg_id") or "") for record in records if str(record.get("msg_id") or "")]
    if not ids:
        return {}
    try:
        marks = host.store.marks_for(ids)
    except Exception:  # noqa: BLE001 - 读判定失败不值得中断整轮推送
        LOGGER.warning("读取历史判定失败，本批退回关键词规则", exc_info=True)
        marks = {}
    missing = [
        record
        for record in records
        if str(record.get("msg_id") or "") and str(record.get("msg_id")) not in marks
    ]
    if missing:
        try:
            from noticehub.web.inbox import classify_rows

            fresh = classify_rows(host.settings, missing, store=host.store)
        except Exception as error:  # noqa: BLE001 - 模型/网络怎么坏都只影响判定质量
            LOGGER.warning("LLM 语义判定失败，本批退回关键词规则：%s", error)
            fresh = {}
        for msg_id, entry in fresh.items():
            marks[msg_id] = entry
    return {
        str(msg_id): (str(entry.get("verdict") or ""), str(entry.get("method") or ""))
        for msg_id, entry in marks.items()
        if str(entry.get("verdict") or "").strip()
    }


def tick(now: dt.datetime | None = None, *, service: Any) -> list[Digest]:
    host = service
    stamp = now if now is not None else host.now()
    host.last_tick_at = stamp
    host._maybe_catchup(stamp)
    # 机器人就绪 ⇒ 引擎已经登录，别干等下一次轮询。
    if host.catchup_state == "waiting_engine" and bool(getattr(host._bot, "is_ready", False)):
        host._catchup_engine_arrived()
    host._maybe_deadline_reminders(stamp)
    host._maybe_weekly_review(stamp)
    host._maybe_candidate_reminders(stamp)
    produced: list[Digest] = []
    host._maybe_prune(stamp)
    host._maybe_snapshot(stamp)

    records = host.store.unprocessed_messages(limit=host.settings.max_batch)
    if records and host.catchup_state in {"waiting_engine", "failed"}:
        # 能收到实时消息 ⇒ 引擎肯定已登录：立刻补一次。
        host._catchup_engine_arrived()
    if not records:
        host._retry()
        return produced

    analyses = analyse_records(records)
    _capture_cancellations(host, analyses)
    history = host.store.recent_item_texts(hours=host.settings.dedupe_hours)
    urgent = urgent_analyses(analyses, host.settings, now=stamp)
    if urgent:
        urgent_ids = {item["msg_id"] for item in urgent}
        subset = [record for record in records if record["msg_id"] in urgent_ids]
        digest = build_digest(
            host.settings,
            subset,
            kind="urgent",
            now=stamp,
            history=history,
            group_names=_group_names(host),
        )
        host._publish(digest, when=stamp)
        produced.append(digest)
        records = [record for record in records if record["msg_id"] not in urgent_ids]
        if not records:
            host._retry()
            return produced

    # 紧急抢先发仍按规则走（它的排序与截断不动）；下面的窗口摘要才用模型判定换候选。
    verdicts = _verdicts(host, records)
    immediate_records = [
        record
        for record in records
        if host.settings.is_immediate_group(str(record.get("group_id") or ""))
    ]
    if immediate_records:
        allowed, reason = host._push_gate(stamp)
        if allowed:
            immediate_ids = {record["msg_id"] for record in immediate_records}
            digest = build_digest(
                host.settings,
                immediate_records,
                kind="window",
                now=stamp,
                history=history,
                group_names=_group_names(host),
                verdicts=verdicts,
            )
            host._publish(digest, when=stamp)
            produced.append(digest)
            records = [record for record in records if record["msg_id"] not in immediate_ids]
            if not records:
                host._retry()
                return produced
        else:
            host._hold_batch(stamp, len(immediate_records), reason)

    oldest = parse_iso(records[0].get("received_at")) or stamp
    elapsed = (stamp - oldest).total_seconds()
    window_seconds = host.settings.window_minutes * 60
    force = len(records) >= host.settings.max_batch or elapsed >= window_seconds * FORCE_FLUSH_MULTIPLIER
    if elapsed < window_seconds and not force:
        return produced

    allowed, reason = host._push_gate(stamp)
    if not allowed:
        host._hold_batch(stamp, len(records), reason)
        host._retry()
        return produced

    digest = build_digest(
        host.settings,
        records,
        kind="window",
        now=stamp,
        history=history,
        group_names=_group_names(host),
        verdicts=verdicts,
    )
    if digest.items:
        host._publish(digest, when=stamp)
    else:
        digest.kind = "silent"
        digest.id = host.store.insert_digest(
            kind="silent",
            window_start=iso(digest.window_start),
            window_end=iso(digest.window_end),
            body="",
            payload=[],
            message_count=digest.message_count,
            llm_used=False,
        )
        host.store.mark_processed(digest.message_ids, digest.id)
        host.logger.info("窗口内 %d 条消息无重点，静默归档（未推送）。", digest.message_count)
    produced.append(digest)
    host._retry()
    return produced


EVENT_MODEL_BUDGET_SECONDS = 20.0


def sync_tasks(host: Any, digest: Digest) -> list[dict[str, Any]]:
    """把摘要里的行动项写入待办库；提醒类不重复建任务。"""
    if digest.kind in {"morning", "evening"}:
        return []
    changed: list[dict[str, Any]] = []
    # 一个窗口最多 30 条，每条问模型最坏 30 秒——不设总预算，推送会卡到 15 分钟不动。
    # 20 秒够几条消息问完，又不至于让这一轮明显变慢；超出的部分交回规则。
    budget_until = time.monotonic() + EVENT_MODEL_BUDGET_SECONDS
    budget_noted = False
    for item in digest.items:
        # 先合并事件再判门槛：否则「没有 deadline 的纯信息」在 is_task_eligible 就被筛掉了。
        model_budget = budget_until - time.monotonic()
        if model_budget <= 0 and not budget_noted:
            budget_noted = True
            host.logger.info("本轮模型抽事件预算用完，其余按规则处理")
        event_level = host._merge_extracted_event(item, model_budget=model_budget)
        message = item["message"]
        record = item.get("record") if isinstance(item.get("record"), dict) else {}
        source_text = str(record.get("source_text") or message.text)
        change_hint = task_verdict.change_hint(source_text)
        category = str(item.get("category") or "info")
        action = str(item.get("action") or "")
        deadline = item.get("deadline_dt")
        can_create = (
            is_task_eligible(item, host.settings)
            and (category in {"urgent", "action"} or bool(action) or isinstance(deadline, dt.datetime))
            and not host._event_level_blocks(event_level, item)
        )
        if not can_create and not change_hint:
            continue
        summary = str(item.get("summary") or message.text[:60])
        if "链路自测" in summary or "链路自测" in message.text:
            continue  # 自测消息不进待办
        key = str(item.get("msg_id") or "")
        if not key:
            raw = f"{summary}|{deadline}|{message.text[:200]}"
            key = "auto:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        linked_id = task_changes.linked_task_id(host.store, key)
        if linked_id is not None:
            if linked_id:
                item["task_id"] = linked_id
                item["task_url"] = host._task_url(linked_id)
            continue
        groups = [str(name) for name in (item.get("duplicate_groups") or []) if str(name).strip()]
        if not groups and item.get("group_name"):
            groups = [str(item["group_name"])]
        classification = classify_task_item(item, host.settings)
        record_source = str(record.get("source") or "")
        source = record_source if record_source in {"dingtalk", "chaoxing", "wechat"} else str(classification.get("source") or "qq_message")
        event = str(record.get("event") or "")
        if "file" in event:
            source = "file"
        elif "image" in event:
            source = "image"
        upsert_kwargs = dict(
            summary=summary,
            audience=str(item.get("audience") or ""),
            condition=str(item.get("condition") or ""),
            details=[str(value) for value in (item.get("details") or []) if str(value).strip()],
            action=action,
            category=category,
            importance=int(item.get("importance") or 3),
            deadline=iso(deadline) if isinstance(deadline, dt.datetime) else "",
            groups=groups,
            sender=str(message.sender or ""),
            evidence=str(item.get("evidence") or ""),
            digest_id=int(digest.id or 0),
            status=str(classification.get("status") or "open"),
            confidence=min(
                float(classification.get("confidence") or 0.0),
                EVENT_CONFIDENCE_CAP.get(event_level, 1.0),
            ),
            source=source,
            classification_reason=str(classification.get("reason") or ""),
        )
        verdict = task_verdict.explicit_verdict(
            host.store, upsert_kwargs, action=change_hint, source_text=source_text,
        )
        if verdict is None:
            verdict = task_verdict.decide_verdict(
                host.settings, host.store, upsert_kwargs, model_budget=model_budget,
            )
        reviewing_change = verdict["action"] in {"update", "dismiss"}
        if not can_create and not reviewing_change:
            continue
        task_id = task_verdict.apply_verdict(
            host.store, verdict, task_key=key, upsert_kwargs=upsert_kwargs, source_text=source_text,
        )
        if task_id is None and can_create:
            task_id = host.store.upsert_task(task_key=key, **upsert_kwargs)
        if task_id:
            item["task_id"] = task_id
            item["task_url"] = host._task_url(task_id)
            if not reviewing_change:
                changed.append({"id": task_id, **classification})
    if changed:
        candidates = sum(1 for item in changed if item.get("status") == "candidate")
        host.logger.info(
            "待办库更新：%d 条（候选 %d，摘要 #%s）。", len(changed), candidates, digest.id
        )
    return changed


def import_existing_tasks(days: int = 7, *, service: Any, now: Callable[[], dt.datetime]) -> int:
    """把历史摘要里的行动项回填到待办库，重复执行安全。"""
    host = service
    cutoff = now() - dt.timedelta(days=max(1, int(days)))
    today_start = now().replace(hour=0, minute=0, second=0, microsecond=0)
    # 先把要回填的条目按摘要收齐。拿事件（规则 + 可能问一次模型）是这条路上最贵的一步，
    # 几百条串行跑要卡很久，所以先一次性并发取完；合并、判门槛、写库仍在下面按原顺序串行。
    # 预取结果挂在条目上，`_sync_tasks` 再合并时不会再问第二遍模型。
    batches: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for row in host.store.recent_digests(limit=400):
        kind = str(row.get("kind") or "")
        if kind in {"morning", "evening", "silent"}:
            continue
        created = parse_iso(row.get("created_at"))
        if created and created < cutoff:
            continue
        items = [payload_to_item(entry) for entry in (row.get("items") or []) if isinstance(entry, dict)]
        if items:
            batches.append((row, items))
    items_to_prefetch = [item for _, pending in batches for item in pending]
    legacy_items = [item for item in items_to_prefetch if item["message"].timestamp is None and item["msg_id"]]
    timestamps = host.store.message_timestamps([item["msg_id"] for item in legacy_items])
    for item in legacy_items:
        if (stamp := timestamps.get(item["msg_id"])) is not None:
            item["message"] = replace(item["message"], timestamp=stamp)
    host._prefetch_events(items_to_prefetch, require_timestamp=True)
    total = 0
    for row, items in batches:
        kind = str(row.get("kind") or "")
        filtered: list[dict[str, Any]] = []
        for item in items:
            # 与 sync_tasks 同一条规则：先合并事件再判门槛，历史回填也吃这份时间。
            # not_before 让「今天上午已过」的事件让位给后面还没过的那条。
            event_level = host._merge_extracted_event(item, not_before=today_start)
            if not is_task_eligible(item, host.settings):
                continue
            deadline = item.get("deadline_dt")
            if isinstance(deadline, dt.datetime) and deadline < today_start:
                continue  # 已经过期的历史事项不再回填
            summary = str(item.get("summary") or "")
            text = str(item["message"].text or "")
            if "链路自测" in text or "链路自测" in summary:
                continue
            if text.rstrip().endswith(("?", "？")) or summary.rstrip().endswith(("?", "？")):
                continue  # 疑问句不是待办
            if not isinstance(deadline, dt.datetime) and str(item.get("category")) not in {"urgent", "action"}:
                continue
            if host._event_level_blocks(event_level, item):
                continue  # 与 sync_tasks 同一条收紧规则
            filtered.append(item)
        if not filtered:
            continue
        digest = Digest(
            kind=kind,
            window_start=parse_iso(row.get("window_start")),
            window_end=parse_iso(row.get("window_end")),
            items=filtered,
            message_count=int(row.get("message_count") or len(items)),
            id=int(row.get("id") or 0),
        )
        total += len(host._sync_tasks(digest))
    return total
