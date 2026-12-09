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


class AggregateSpansTest(unittest.TestCase):
    """离线聚合：按 name 出 count/total/mean/p50/p95/max 与失败率，脏行不毒化结果。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "agg.jsonl"
        tracing.configure(enabled=False, path=None)  # 聚合不该依赖 span 是否开着

    def _write(self, *lines: str) -> None:
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _record(self, name: str, start: float, end: float, error=None) -> str:
        return json.dumps(
            {"run_id": "r", "parent_run_id": None, "name": name, "start": start,
             "end": end, "wall_start": 0, "error": error, "meta": {}},
            ensure_ascii=False,
        )

    def test_groups_by_name_with_percentiles(self) -> None:
        # 秒 -> 毫秒：0.10/0.20/0.30/0.40 四个样本。
        self._write(
            self._record("a", 0.0, 0.10),
            self._record("a", 0.0, 0.20),
            self._record("a", 0.0, 0.30),
            self._record("a", 0.0, 0.40),
            self._record("b", 0.0, 2.0),
        )
        out = tracing.aggregate_spans(self.path)
        self.assertEqual(sorted(out), ["a", "b"])
        a = out["a"]
        self.assertEqual(a["count"], 4)
        self.assertAlmostEqual(a["total"], 1000.0)
        self.assertAlmostEqual(a["mean"], 250.0)
        self.assertAlmostEqual(a["p50"], 200.0)   # ceil(0.5*4)-1 = 1 -> 第 2 小
        self.assertAlmostEqual(a["p95"], 400.0)   # ceil(0.95*4)-1 = 3 -> 最大
        self.assertAlmostEqual(a["max"], 400.0)
        self.assertEqual(a["failed"], 0)
        self.assertEqual(a["failure_rate"], 0.0)
        self.assertAlmostEqual(out["b"]["p50"], 2000.0)
        self.assertAlmostEqual(out["b"]["p95"], 2000.0)

    def test_failures_counted_per_name(self) -> None:
        self._write(
            self._record("a", 0.0, 0.1, error="ValueError: 炸了"),
            self._record("a", 0.0, 0.1),
            self._record("a", 0.0, 0.1),
            self._record("a", 0.0, 0.1),
            self._record("b", 0.0, 0.1, error="TimeoutError: x"),
        )
        out = tracing.aggregate_spans(self.path)
        self.assertEqual(out["a"]["failed"], 1)
        self.assertAlmostEqual(out["a"]["failure_rate"], 0.25)
        self.assertEqual(out["a"]["count"], 4)
        self.assertEqual(out["b"]["failed"], 1)
        self.assertAlmostEqual(out["b"]["failure_rate"], 1.0)

    def test_counts_degraded(self) -> None:
        record = json.loads(self._record("verdict.decide", 0.0, 0.1))
        self._write(
            json.dumps({**record, "meta": {"degraded": "模型超时"}}, ensure_ascii=False),
            json.dumps({**record, "meta": {"degraded": None}}),
            json.dumps({**record, "meta": {"degraded": ""}}),
            json.dumps({**record, "meta": ["degraded"]}),
            self._record("llm.http", 0.0, 0.1, error="TimeoutError"),
        )

        out = tracing.aggregate_spans(self.path)
        self.assertEqual(out["verdict.decide"]["count"], 4)
        self.assertEqual(out["verdict.decide"]["degraded"], 1)
        self.assertEqual(out["verdict.decide"]["failed"], 0)
        self.assertEqual(out["verdict.decide"]["failure_rate"], 0.0)
        self.assertEqual(out["llm.http"]["degraded"], 0)
        self.assertEqual(out["llm.http"]["failed"], 1)

    def test_bad_lines_and_bad_values_skipped(self) -> None:
        self._write(
            "{坏行不是json",
            "[]",                                              # 非 dict
            json.dumps({"start": 0.0, "end": 1.0}),             # 缺 name
            self._record("ok", 0.0, 0.5),
            json.dumps({"name": "ok", "start": "0", "end": 1.0}),   # 非数字
            json.dumps({"name": "ok", "start": 0.0, "end": True}),  # bool 不算数字
            json.dumps({"name": "ok", "start": 0.0}),                # 缺 end
            '{"name": "ok", "start": NaN, "end": 1.0}',              # NaN
            '{"name": "ok", "start": 0.0, "end": Infinity}',         # Inf
            self._record("rev", 1.0, 0.5),                      # 反向时间
            "",
        )
        out = tracing.aggregate_spans(self.path)
        self.assertEqual(sorted(out), ["ok"])  # rev 全被跳过 -> 不出现
        self.assertEqual(out["ok"]["count"], 1)
        self.assertAlmostEqual(out["ok"]["max"], 500.0)

    def test_missing_or_empty_file_is_empty_dict(self) -> None:
        self.assertEqual(tracing.aggregate_spans(self.path), {})
        self.path.write_text("", encoding="utf-8")
        self.assertEqual(tracing.aggregate_spans(self.path), {})
        self.path.write_text("\n\n  \n", encoding="utf-8")
        self.assertEqual(tracing.aggregate_spans(self.path), {})
        self.assertEqual(tracing.aggregate_spans(Path(self._tmp.name) / "no" / "such.jsonl"), {})

    def test_aggregate_does_not_emit_spans(self) -> None:
        # 聚合是纯读：即便 tracing 开着也不能往文件里追加。
        self._write(self._record("a", 0.0, 0.1))
        tracing.configure(enabled=True, path=self.path)
        self.addCleanup(tracing.configure, enabled=False, path=None)
        tracing.aggregate_spans(self.path)
        self.assertEqual(len(tracing.read_spans(self.path)), 1)


if __name__ == "__main__":
    unittest.main()