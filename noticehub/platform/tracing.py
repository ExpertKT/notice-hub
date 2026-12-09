"""轻量 span 树 tracing：七字段 jsonl，默认关闭、关闭路径零开销。

KS-T5（设计稿 nh-tmp/kst5-design.md）：不引 langsmith、不做 sink 抽象层，全 stdlib。
父子链走 ContextVar；线程池 worker 不继承上下文，提交前在主线程取 current_run_id()、
worker 内用 bind_parent() 显式接上。异常原样重抛，tracing 永不吞业务异常；
写盘失败只 warning 一次，绝不向上抛——观测故障不能拖垮抽事件/裁决。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

__all__ = [
    "configure", "span", "current_run_id", "read_spans", "bind_parent", "annotate",
    "aggregate_spans",
]

LOGGER = logging.getLogger(__name__)

_ENABLED = False
_PATH: Path | None = None
_WARNED = False
_ROTATE_BYTES = 32 * 1024 * 1024
_META_LIMIT = 8 * 1024
_CURRENT: ContextVar[str | None] = ContextVar("nh_tracing_current", default=None)
_META_SINK: ContextVar[dict[str, Any] | None] = ContextVar("nh_tracing_meta", default=None)
# KS-T5-R1：多 worker 并发 append 在 Windows 上可交错/丢行；轮转判断到写完必须同锁。
_LOCK = threading.Lock()


def configure(*, enabled: bool = False, path: Path | None = None) -> None:
    """进程级开关 + sink 路径；幂等。enabled=False 时不碰文件系统。"""
    global _ENABLED, _PATH, _WARNED
    _ENABLED = bool(enabled)
    _PATH = Path(path) if path is not None else None
    _WARNED = False


def current_run_id() -> str | None:
    """当前上下文里的 run_id；无活动 span 或关闭态返回 None。"""
    return _CURRENT.get()


def annotate(**meta: Any) -> None:
    """往当前活动 span 的 meta 里补字段（出口才知道的结果）；无活动 span/关闭态零操作。"""
    sink = _META_SINK.get()
    if sink is not None:
        sink.update(meta)


@contextmanager
def bind_parent(parent_run_id: str | None) -> Iterator[None]:
    """线程池 worker 专用：把主线程提交前取的 parent 接进本线程上下文。"""
    token = _CURRENT.set(parent_run_id)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def _emit(record: dict[str, Any]) -> None:
    global _WARNED
    if _PATH is None:
        return
    try:
        line = json.dumps(record, ensure_ascii=False)
        with _LOCK:
            if _PATH.exists() and _PATH.stat().st_size > _ROTATE_BYTES:
                backup = _PATH.with_suffix(_PATH.suffix + ".1")
                if backup.exists():
                    backup.unlink()
                _PATH.rename(backup)
            with open(_PATH, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except OSError as error:
        if not _WARNED:
            _WARNED = True
            LOGGER.warning("tracing 落盘失败（后续不再重复告警）：%s", error)


@contextmanager
def span(name: str, **meta: Any) -> Iterator[str | None]:
    """开一个 span，yield run_id；关闭态 yield None 且零调用零写入。

    退出时记 end/error 并落盘；业务异常原样重抛，控制流不变。
    """
    if not _ENABLED:
        yield None
        return
    run_id = uuid.uuid4().hex[:12]
    parent = _CURRENT.get()
    start = time.monotonic()
    wall_start = time.time()
    token = _CURRENT.set(run_id)
    meta_sink: dict[str, Any] = {}
    meta_token = _META_SINK.set(meta_sink)
    error_text: str | None = None
    try:
        yield run_id
    except BaseException as error:
        error_text = ("%s: %s" % (type(error).__name__, error))[:400]
        raise
    finally:
        _CURRENT.reset(token)
        _META_SINK.reset(meta_token)
        end = time.monotonic()
        payload: dict[str, Any] = dict(meta)
        payload.update(meta_sink)
        try:
            if len(json.dumps(payload, ensure_ascii=False)) > _META_LIMIT:
                payload = {"_truncated": True}
        except (TypeError, ValueError):
            payload = {"_unserializable": True}
        _emit({
            "run_id": run_id,
            "parent_run_id": parent,
            "name": name,
            "start": start,
            "end": end,
            "wall_start": wall_start,
            "error": error_text,
            "meta": payload,
        })


def read_spans(path: Path) -> list[dict[str, Any]]:
    """回读 jsonl；坏行跳过不抛（验收/度量脚本用）。"""
    records: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        pass
    return records


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _percentile(ordered: list[float], pct: float) -> float:
    """最近秩法：小样本下比线性插值更可解释，n=1 时恒等于该值。"""
    index = math.ceil(pct / 100.0 * len(ordered)) - 1
    return ordered[max(0, min(index, len(ordered) - 1))]


def aggregate_spans(path: Path) -> dict[str, dict[str, float]]:
    """离线聚合：按 name 汇总次数、耗时（ms）、失败数/率及业务降级次数。

    非空字符串 meta.degraded 单独计数；失败仍只看 error 是否为 None。
    纯 stdlib、不起 span、不写盘。坏行、非 dict、缺 name/start/end、非数字、
    NaN/Inf、end < start 一律跳过；文件不存在或为空返回 {}。
    """
    groups: dict[str, list[float]] = {}
    failed: dict[str, int] = {}
    degraded: dict[str, int] = {}
    for record in read_spans(path):
        name = record.get("name")
        if not isinstance(name, str) or not name:
            continue
        start, end = record.get("start"), record.get("end")
        if not _is_number(start) or not _is_number(end):
            continue
        start, end = float(start), float(end)
        if not (math.isfinite(start) and math.isfinite(end)) or end < start:
            continue
        groups.setdefault(name, []).append((end - start) * 1000.0)
        if record.get("error") is not None:
            failed[name] = failed.get(name, 0) + 1
        meta = record.get("meta")
        reason = meta.get("degraded") if isinstance(meta, dict) else None
        if isinstance(reason, str) and reason:
            degraded[name] = degraded.get(name, 0) + 1

    summary: dict[str, dict[str, float]] = {}
    for name in sorted(groups):
        ordered = sorted(groups[name])
        count = len(ordered)
        total = sum(ordered)
        bad = failed.get(name, 0)
        summary[name] = {
            "count": count,
            "total": round(total, 3),
            "mean": round(total / count, 3),
            "p50": round(_percentile(ordered, 50.0), 3),
            "p95": round(_percentile(ordered, 95.0), 3),
            "max": round(ordered[-1], 3),
            "failed": bad,
            "failure_rate": round(bad / count, 4),
            "degraded": degraded.get(name, 0),
        }
    return summary