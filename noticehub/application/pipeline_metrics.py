# -*- coding: utf-8 -*-
"""处理线三项可实测指标：闸门过滤率、晋级率、每千条模型调用数。

指标读取仍由调用方显式传入 store、计数器和时间范围。模型请求出口可使用
bind_store 绑定的进程级 store 记一次调用。算不出可靠数字时返回 None 并带一句原因。

实时口径（realtime=True）：按处理时间 [start, end) 聚合带实时标记的入库与拒收事件。
闸门过滤率 = 三类拒收数 /（实时新入库数 + 三类拒收数）。每千条模型调用尝试 =
同窗全进程 model_call 行数 / 同一个入站总数 × 1000。缺少覆盖时两项为 None。
兼容口径仍支持旧消息表和进程累计计数。promotion_rate 保留收件箱已判通知占比。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Sequence
from uuid import uuid4

from noticehub.platform.timeutil import iso

__all__ = [
    "GATE_COUNTER_KEYS", "MODEL_CALL_KIND", "METRICS_SNAPSHOT_KIND", "bind_store",
    "pipeline_metrics", "record_model_call", "model_call_coverage",
]

LOGGER = logging.getLogger(__name__)
_STORE: Any = None

#: 闸门拒收计数的键名，与 application/ingest.py 的 _counter 调用一一对应。
GATE_COUNTER_KEYS = ("noise_placeholder", "noise_emoji", "duplicate_hash")

#: pipeline_events 里代表一次模型调用的 kind。
MODEL_CALL_KIND = "model_call"
METRICS_SNAPSHOT_KIND = "metrics_snapshot"
INGEST_INSERTED = "ingest_inserted"
REALTIME_DETAIL = "realtime"

_REALTIME_WINDOW_REASON = "所选时间窗缺少完整的实时入站指标记录。"

_MIXED_WINDOW_REASON = (
    "拒收计数器是进程累计值、没有时间戳，无法按时间窗切分；"
    "入库数按窗口取而拒收数是全量，口径不一致，不给比率。"
    "要按窗口出数，需先让拒收也逐条落 pipeline_events。"
)


def bind_store(store: Any) -> None:
    global _STORE
    _STORE = store


def record_model_call(stage: str, msg_id: str = "", *, msg_ids: Sequence[str] = ()) -> None:
    """一次传输逐成员记行；同批共享 batch_id，旧单条调用形状不变。"""
    store = _STORE
    if store is None:
        return
    members = list(dict.fromkeys(str(value).strip() for value in msg_ids if str(value).strip()))
    detail = {"stage": stage}
    if members:
        detail["batch_id"] = uuid4().hex
    try:
        for member in members or [msg_id]:
            store.add_pipeline_event(MODEL_CALL_KIND, member, detail)
    except Exception as error:  # noqa: BLE001 - 指标写入不应中断请求
        LOGGER.warning("模型调用计数写入失败（%s）", type(error).__name__)


def model_call_coverage(store: Any, *, start: Any = None, end: Any = None) -> dict[str, Any]:
    """只读请求级覆盖率；旧行各算一次，同批成员按 batch_id 去重，全空返回 None。"""
    clauses = ["kind = ?"]
    params: list[Any] = [MODEL_CALL_KIND]
    for operator, value in ((">=", iso(start)), ("<", iso(end))):
        if value:
            clauses.append("created_at %s ?" % operator)
            params.append(value)
    # 兼容旧 detail 的纯文本；不能让 JSON 解析错误阻断指标读取。
    request = "COALESCE(CASE WHEN json_valid(detail) THEN json_extract(detail,'$.batch_id') END, id)"
    sql = (
        "SELECT COUNT(DISTINCT " + request + ") AS total, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(msg_id, '')) <> '' THEN " + request + " END) AS linked "
        "FROM pipeline_events WHERE " + " AND ".join(clauses)
    )
    with store._connect() as connection:
        row = connection.execute(sql, params).fetchone()
    total, linked = int(row["total"]), int(row["linked"])
    return {"linked": linked, "total": total, "coverage": linked / total if linked and total else None}


def _count(counters: Mapping[str, Any], key: str) -> int:
    try:
        return max(0, int(counters.get(key, 0)))
    except (TypeError, ValueError):
        return 0


def _metric(value: float | None, numerator: int, denominator: int, reason: str) -> dict[str, Any]:
    return {"value": value, "numerator": numerator, "denominator": denominator, "reason": reason}


def pipeline_metrics(
    store: Any,
    counters: Mapping[str, Any] | None = None,
    *,
    start: Any = None,
    end: Any = None,
    realtime: bool = False,
) -> dict[str, dict[str, Any]]:
    """算三项指标。每项都是 {value, numerator, denominator, reason}。

    realtime=True 时，两项入站比率仅用带实时标记的持久化事件。
    start 须覆盖在采集范围内，end 省略时为开放上界。
    promotion_rate 仍表示收件箱已判消息的通知占比。
    """
    reason = ""
    if realtime:
        begin, finish = iso(start), iso(end)
        first = store.first_pipeline_event((INGEST_INSERTED, *GATE_COUNTER_KEYS), detail=REALTIME_DETAIL)
        if not begin or not first or begin < first or (end is not None and (not finish or finish <= begin)):
            reason = _REALTIME_WINDOW_REASON
            stored = rejected = 0
        else:
            ingress = store.pipeline_event_counts(begin, finish, detail=REALTIME_DETAIL)
            rejected = sum(_count(ingress, key) for key in GATE_COUNTER_KEYS)
            stored = _count(ingress, INGEST_INSERTED)
    else:
        counts = counters if isinstance(counters, Mapping) else {}
        rejected = sum(_count(counts, key) for key in GATE_COUNTER_KEYS)
        stored = int(store.messages_received_count(start=start, end=end))
        if (start or end) and rejected:
            reason = _MIXED_WINDOW_REASON
    inbound = stored + rejected

    if reason:
        gate = _metric(None, rejected, inbound, reason)
    elif inbound <= 0:
        gate = _metric(None, 0, 0, "时间范围内没有入站消息，分母为零。")
    else:
        gate = _metric(rejected / inbound, rejected, inbound, "")

    verdicts = store.verdict_counts(start=start, end=end)
    judged = sum(max(0, int(amount)) for amount in verdicts.values())
    notices = max(0, int(verdicts.get("notice", 0)))
    if judged <= 0:
        promotion = _metric(None, 0, 0, "时间范围内没有任何已判定消息，分母为零。")
    else:
        promotion = _metric(notices / judged, notices, judged, "")

    calls = model_call_coverage(store, start=start, end=end)["total"]
    if reason:
        per_thousand = _metric(None, calls, inbound, reason)
    elif inbound <= 0:
        per_thousand = _metric(None, calls, 0, "时间范围内没有入站消息，分母为零。")
    else:
        per_thousand = _metric(calls / inbound * 1000.0, calls, inbound, "")

    return {
        "gate_filter_rate": gate,
        "promotion_rate": promotion,
        "model_calls_per_thousand": per_thousand,
    }


def save_metrics_snapshot(store: Any, *, start: Any, end: Any) -> int:
    """按同一处理时间窗 [start, end) 写入实时指标快照。"""
    metrics = pipeline_metrics(store, start=start, end=end, realtime=True)
    # 快照落库不代表每项都有数：分母为零或覆盖不全时保留 null 和原因。
    return store.add_pipeline_event(METRICS_SNAPSHOT_KIND, detail=metrics, at=end)