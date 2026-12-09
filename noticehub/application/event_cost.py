"""事件抽取的进程内结果缓存、同库滚动额度和补跑队列。"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)
CACHE_LIMIT = 256
LEASE_SECONDS = 120
_HASH_KEY = secrets.token_bytes(32)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS event_cost_attempts (sent_at REAL NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_event_attempt_time ON event_cost_attempts(sent_at)",
    "CREATE TABLE IF NOT EXISTS event_cost_jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
    "reference TEXT NOT NULL, inputs TEXT NOT NULL, ready_at REAL NOT NULL, "
    "owner TEXT NOT NULL DEFAULT '', lease REAL NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS idx_event_job_ready ON event_cost_jobs(ready_at, lease)",
)


class EventCostBlocked(RuntimeError):
    """额度拒绝或账本不可用；传输层不重试。"""


@dataclass
class EventRequest:
    cost: EventCost
    reference: str = ""
    ready_at: float | None = None
    cacheable: bool = True


_REQUEST: ContextVar[EventRequest | None] = ContextVar("event_cost_request", default=None)
# 同一进程内即使有多套 service，共用在飞集合；跨进程的队列认领见 claim_job。
_LOCK = threading.Lock()
_ACTIVE: set[tuple[Path, str]] = set()


def _digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def source_fingerprint(text: str) -> str:
    return _digest(text)


@contextmanager
def bind_request(cost: EventCost):
    request = EventRequest(cost)
    token = _REQUEST.set(request)
    try:
        yield request
    finally:
        _REQUEST.reset(token)


def mark_uncacheable() -> None:
    request = _REQUEST.get()
    if request is not None:
        request.cacheable = False


def reserve_attempt() -> None:
    """紧贴每次模型 POST，即使请求失败也保守保留额度。"""
    request = _REQUEST.get()
    if request is None:
        return
    try:
        ready_at = request.cost.reserve()
    except sqlite3.Error:
        request.ready_at = time.time() + 60
        raise EventCostBlocked("事件模型额度暂时读不到，先保留规则结果") from None
    if ready_at is not None:
        request.ready_at = ready_at
        raise EventCostBlocked("事件模型调用已达滚动限额，先保留规则结果并等待补跑")


def run_request(kind, settings, reference, version, entries, deadline, produce, empty):
    """缓存整批校验结果，保留所有输入和 entry_id 的顺序。"""
    request = _REQUEST.get()
    if request is None:
        return produce()
    request.reference = reference.isoformat()
    # 配置代次包含密钥更换，但凭据及其标识只进内存，且用进程随机密钥计算。
    credential = str(getattr(settings, "dashscope_api_key", "") or "")
    generation = hmac.digest(_HASH_KEY, credential.encode("utf-8"), "sha256").hex()
    key = _digest((
        kind, getattr(settings, "llm_backend", ""), getattr(settings, "dashscope_endpoint", ""),
        getattr(settings, "dashscope_model", ""), generation,
        bool(getattr(settings, "llm_events_repair_enabled", True)), version,
        request.reference, [(normalize_text(text), anchors) for text, anchors in entries],
    ))
    return request.cost.run(key, deadline, produce, empty, request)


class EventCost:
    def __init__(self, path: Path, settings: Any) -> None:
        self.path = Path(path).resolve()
        self.settings = settings
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._initialized = False

    @contextmanager
    def _transaction(self):
        # 使用 Store 已在用的 SQLite 数据库，短事务内不发网络请求。
        with closing(sqlite3.connect(self.path, timeout=0.25)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if not self._initialized:
                for statement in _SCHEMA:
                    conn.execute(statement)
            yield conn
        self._initialized = True

    def reserve(self) -> float | None:
        if not self.settings.event_cost_enabled or not self.settings.event_call_limit:
            return None
        with self._transaction() as conn:
            now = time.time()
            window = self.settings.event_window_seconds
            conn.execute("DELETE FROM event_cost_attempts WHERE sent_at <= ?", (now - window,))
            count = conn.execute("SELECT COUNT(*) FROM event_cost_attempts").fetchone()[0]
            limit = self.settings.event_call_limit
            if count >= limit:
                oldest = conn.execute(
                    "SELECT sent_at FROM event_cost_attempts ORDER BY sent_at LIMIT 1 OFFSET ?",
                    (count - limit,),
                ).fetchone()[0]
                return oldest + window
            conn.execute("INSERT INTO event_cost_attempts VALUES (?)", (now,))
        return None

    def run(self, key, deadline, produce, empty, request):
        if not self.settings.event_cost_enabled:
            return produce()
        ttl = self.settings.event_cache_seconds
        active = self.path, key
        with _LOCK:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return empty, "事件补抽预算已耗尽"
            hit = self._cache.get(key)
            if ttl and hit and now - hit[0] < ttl:
                self._cache.move_to_end(key)
                return copy.deepcopy(hit[1]), ""
            if active in _ACTIVE:
                request.ready_at = time.time() + 30
                return empty, "同一事件补抽正在执行，先保留规则结果"
            _ACTIVE.add(active)
        try:
            result, error = produce()
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return empty, "事件补抽结果到达时已超时"
            if ttl and not error and request.ready_at is None and request.cacheable:
                with _LOCK:
                    self._cache[key] = (now, copy.deepcopy(result))
                    self._cache.move_to_end(key)
                    while len(self._cache) > CACHE_LIMIT:
                        self._cache.popitem(last=False)
            return result, error
        finally:
            with _LOCK:
                _ACTIVE.discard(active)

    def save_job(self, kind, request, inputs) -> None:
        if request.ready_at is None or not request.reference or not inputs:
            return
        if any(not digest_id or not msg_id for digest_id, msg_id, _ in inputs):
            LOGGER.warning("事件待补跑缺少归档编号，保留规则结果")
            return
        key = _digest((kind, inputs))
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO event_cost_jobs(id, kind, reference, inputs, ready_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO NOTHING",
                (key, kind, request.reference, json.dumps(inputs), request.ready_at),
            )

    def list_inputs(self, ids, texts, *, digest_id=0):
        # 历史预取由 schedule 展平，原摘要编号从既有 processed 关联恢复。
        if not digest_id:
            unique = tuple(dict.fromkeys(msg_id for msg_id in ids if msg_id))
            if not unique:
                return []
            known = {}
            with closing(sqlite3.connect(self.path, timeout=0.25)) as conn:
                for start in range(0, len(unique), 400):
                    part = unique[start:start + 400]
                    marks = ",".join("?" for _ in part)
                    known.update(conn.execute(
                        "SELECT msg_id, digest_id FROM processed WHERE msg_id IN (%s)" % marks, part,
                    ))
        else:
            known = dict.fromkeys(ids, digest_id)
        return [(known.get(msg_id), msg_id, source_fingerprint(text)) for msg_id, text in zip(ids, texts)]

    def claim_job(self):
        with self._transaction() as conn:
            now = time.time()
            job = conn.execute(
                "SELECT * FROM event_cost_jobs WHERE ready_at <= ? AND lease <= ? ORDER BY ready_at, id LIMIT 1",
                (now, now),
            ).fetchone()
            if job is None:
                return None
            result = dict(job)
            result["owner"] = secrets.token_hex(16)
            conn.execute("UPDATE event_cost_jobs SET owner=?, lease=? WHERE id=?",
                         (result["owner"], now + LEASE_SECONDS, result["id"]))
        return result

    def finish_job(self, job, ready_at=None, *, tasks=(), deadline=None) -> None:
        with self._transaction() as conn:
            if not conn.execute(
                "SELECT 1 FROM event_cost_jobs WHERE id=? AND owner=? AND lease>?",
                (job["id"], job["owner"], time.time()),
            ).fetchone():
                return
            if deadline is not None and time.monotonic() >= deadline:
                ready_at = time.time() + 60
            if ready_at is not None:
                conn.execute("UPDATE event_cost_jobs SET ready_at=?, lease=0, owner='' WHERE id=?",
                             (ready_at, job["id"]))
                return
            for task in tasks:
                _apply_task(conn, task)
            conn.execute("DELETE FROM event_cost_jobs WHERE id=?", (job["id"],))


def _apply_task(conn, task) -> None:
    # INSERT/UPDATE 的用户状态判断与任务写入处于同一事务。已有任务只填空截止时间，
    # 且必须来自原摘要、无用户操作；已关联到另一任务的消息不再建一条。
    linked = conn.execute("SELECT task_id FROM inbox_marks WHERE msg_id=?", (task["key"],)).fetchone()
    if linked is not None and linked[0] is not None:
        return
    saved = conn.execute("SELECT id FROM tasks WHERE task_key=?", (task["key"],)).fetchone()
    if saved is not None:
        conn.execute(
            "UPDATE tasks SET deadline=:deadline, updated_at=:stamp "
            "WHERE task_key=:key AND digest_id=:digest_id AND status IN ('open','candidate') "
            "AND deadline='' AND pinned=0 AND urgent_override IS NULL AND duplicate_of=0 "
            "AND confirmed_at='' AND dismissed_at='' AND done_at='' AND snooze_until='' "
            "AND NOT EXISTS (SELECT 1 FROM task_events WHERE task_id=tasks.id "
            "AND event NOT IN ('created','candidate_detected'))", task,
        )
        return
    result = conn.execute(
        "INSERT INTO tasks(task_key,summary,action,audience,condition_text,details,category,importance,"
        "deadline,groups,sender,evidence,status,digest_id,confidence,source,created_at,updated_at) "
        "VALUES(:key,:summary,:action,:audience,:condition,:details,:category,:importance,:deadline,"
        ":groups,:sender,:evidence,:status,:digest_id,:confidence,:source,:stamp,:stamp)", task,
    )
    for event in ("created", "candidate_detected") if task["status"] == "candidate" else ("created",):
        conn.execute("INSERT INTO task_events(task_id,event,detail,created_at) VALUES (?,?,?,?)",
                     (result.lastrowid, event, task["event_detail"], task["stamp"]))
