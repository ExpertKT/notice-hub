"""tracing 的行为回归：父子链、error 重抛落盘、sink 回读、关闭零开销。

KS-T5：断言锁行为本身（run_id 链、异常穿透、逐字回读、mock 零调用），不只断类型。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve()
for _root in (_HERE.parent.parent,):
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from noticehub.platform import tracing  # noqa: E402


class TracingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "tracing.jsonl"
        tracing.configure(enabled=True, path=self.path)
        self.addCleanup(tracing.configure, enabled=False, path=None)

    def test_parent_child_chain(self) -> None:
        with tracing.span("outer") as outer_id:
            self.assertIsNotNone(outer_id)
            self.assertEqual(tracing.current_run_id(), outer_id)
            with tracing.span("middle") as middle_id:
                with tracing.span("inner") as inner_id:
                    self.assertEqual(tracing.current_run_id(), inner_id)
                self.assertEqual(tracing.current_run_id(), middle_id)
            self.assertEqual(tracing.current_run_id(), outer_id)
        self.assertIsNone(tracing.current_run_id())
        records = {r["name"]: r for r in tracing.read_spans(self.path)}
        self.assertEqual(len(records), 3)
        self.assertIsNone(records["outer"]["parent_run_id"])
        self.assertEqual(records["middle"]["parent_run_id"], outer_id)
        self.assertEqual(records["inner"]["parent_run_id"], middle_id)
        self.assertEqual(len({outer_id, middle_id, inner_id}), 3)
        for record in records.values():
            self.assertGreaterEqual(record["end"], record["start"])
            self.assertIsNone(record["error"])

    def test_pool_worker_parent_bind(self) -> None:
        # worker 线程不继承 ContextVar：bind_parent 必须把主线程 parent 接上。
        with tracing.span("pool.root") as root_id:
            parent = tracing.current_run_id()

            def work(_i: int) -> str | None:
                with tracing.bind_parent(parent):
                    with tracing.span("pool.item") as rid:
                        return rid

            with ThreadPoolExecutor(max_workers=2) as pool:
                child_ids = list(pool.map(work, range(3)))
        records = tracing.read_spans(self.path)
        items = [r for r in records if r["name"] == "pool.item"]
        self.assertEqual(len(items), 3)
        for record in items:
            self.assertEqual(record["parent_run_id"], root_id)
        self.assertEqual(len(set(child_ids)), 3)

    def test_error_recorded_and_reraised(self) -> None:
        with self.assertRaises(ValueError) as caught:
            with tracing.span("boom"):
                raise ValueError("炸了")
        self.assertEqual(str(caught.exception), "炸了")
        records = tracing.read_spans(self.path)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["error"], "ValueError: 炸了")
        self.assertGreaterEqual(records[0]["end"], records[0]["start"])
        self.assertIsNone(tracing.current_run_id())

    def test_sink_roundtrip_chinese_and_bad_lines(self) -> None:
        with tracing.span("中文 span", note="体测改到周四", n=3):
            pass
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("{坏行不是json\n\n")
        with tracing.span("after.bad"):
            pass
        records = tracing.read_spans(self.path)
        self.assertEqual([r["name"] for r in records], ["中文 span", "after.bad"])
        self.assertEqual(records[0]["meta"], {"note": "体测改到周四", "n": 3})
        raw = self.path.read_text(encoding="utf-8")
        self.assertIn("体测改到周四", raw)  # ensure_ascii=False 逐字落盘

    def test_annotate_merges_into_meta(self) -> None:
        with tracing.span("decide", budget=20.0):
            tracing.annotate(action="merge", gate=None)
        record = tracing.read_spans(self.path)[0]
        self.assertEqual(record["meta"]["action"], "merge")
        self.assertEqual(record["meta"]["budget"], 20.0)
        self.assertIsNone(record["meta"]["gate"])

    def test_disabled_zero_calls_zero_writes(self) -> None:
        tracing.configure(enabled=False, path=self.path)
        with mock.patch.object(tracing.uuid, "uuid4") as m_uuid, \
             mock.patch.object(tracing.time, "monotonic") as m_mono, \
             mock.patch.object(tracing.time, "time") as m_time, \
             mock.patch("builtins.open", create=True) as m_open:
            with tracing.span("x", a=1) as rid:
                self.assertIsNone(rid)
                self.assertIsNone(tracing.current_run_id())
                tracing.annotate(b=2)  # 关闭态也零操作
            with tracing.bind_parent("deadbeef"):
                with tracing.span("y") as rid2:
                    self.assertIsNone(rid2)
        m_uuid.assert_not_called()
        m_mono.assert_not_called()
        m_time.assert_not_called()
        m_open.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_enabled_overhead_under_1ms(self) -> None:
        # 本机计时基准：1000 个空 span 均值 <1ms（设计稿目标，SSD 追加写）。
        start = time.perf_counter()
        for _ in range(1000):
            with tracing.span("bench"):
                pass
        mean_ms = (time.perf_counter() - start) * 1000 / 1000
        self.assertLess(mean_ms, 1.0, "mean %.4f ms/span" % mean_ms)
        self.assertEqual(len(tracing.read_spans(self.path)), 1000)

    def test_concurrent_emit_no_lost_lines(self) -> None:
        # KS-T5-R1：多 worker 并发落 span，一行都不能丢（_emit 整段持锁）。
        n_workers, per_worker = 8, 50

        def work(worker: int) -> None:
            for i in range(per_worker):
                with tracing.span("concurrent", worker=worker, seq=i):
                    pass

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            list(pool.map(work, range(n_workers)))
        records = tracing.read_spans(self.path)
        self.assertEqual(len(records), n_workers * per_worker)
        seen = {(r["meta"]["worker"], r["meta"]["seq"]) for r in records}
        self.assertEqual(len(seen), n_workers * per_worker)


if __name__ == "__main__":
    unittest.main()