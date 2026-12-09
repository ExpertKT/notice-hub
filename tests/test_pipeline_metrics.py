# -*- coding: utf-8 -*-
"""pipeline_metrics 三项指标的契约回归。

每条用例锁一个可核对的行为：空数据不编数、手算对照逐位相等、时间窗只取窗口内、
跨表计数不串、窗口与累计口径冲突时拒绝给比率并写明原因。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from noticehub.application.pipeline_metrics import (  # noqa: E402
    GATE_COUNTER_KEYS,
    MODEL_CALL_KIND,
    bind_store,
    model_call_coverage,
    pipeline_metrics,
    record_model_call,
)
from noticehub.infrastructure.sqlite.store import Store  # noqa: E402


class PipelineMetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "metrics.sqlite3")

    def test_unbound_store(self) -> None:
        self.addCleanup(bind_store, None)
        bind_store(self.store)
        bind_store(None)
        record_model_call("attachments")
        self.assertEqual(self.store.pipeline_event_counts(), {})

    def test_records_stage(self) -> None:
        self.addCleanup(bind_store, None)
        bind_store(self.store)
        record_model_call("attachments", msg_id="m1")
        self.assertEqual(self.store.pipeline_event_counts(), {MODEL_CALL_KIND: 1})
        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT msg_id, detail FROM pipeline_events WHERE kind = ?", (MODEL_CALL_KIND,)
            ).fetchone()
        self.assertEqual(row["msg_id"], "m1")
        self.assertEqual(json.loads(row["detail"]), {"stage": "attachments"})

    def test_write_failure_warns(self) -> None:
        self.addCleanup(bind_store, None)
        store = Mock(spec=Store)
        store.add_pipeline_event.side_effect = RuntimeError("write failed")
        bind_store(store)
        with self.assertLogs("noticehub.application.pipeline_metrics", level="WARNING") as logs:
            record_model_call("attachments")
        store.add_pipeline_event.assert_called_once_with(MODEL_CALL_KIND, "", {"stage": "attachments"})
        self.assertEqual([record.levelname for record in logs.records], ["WARNING"])

    def test_build_binds_store(self) -> None:
        from noticehub.bootstrap import cli

        self.addCleanup(bind_store, None)
        settings = SimpleNamespace(log_dir=self.root)
        service = SimpleNamespace(store=self.store)
        with (
            patch.object(cli, "ensure_dirs"),
            patch.object(cli, "setup_logging"),
            patch.object(cli, "DigestService", return_value=service),
        ):
            self.assertIs(cli.build_service(settings), service)
        record_model_call("attachments")
        self.assertEqual(self.store.pipeline_event_counts(), {MODEL_CALL_KIND: 1})

    def test_request_counts_once(self) -> None:
        from noticehub.web.inbox import classify_rows

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        self._msg("m1", "2026-12-01T10:00:00")
        settings = SimpleNamespace(
            llm_enabled=True,
            llm_backend="openai",
            dashscope_model="test-model",
            dashscope_endpoint="http://example.invalid/v1/chat/completions",
            llm_max_retries=0,
        )
        with patch("noticehub.ingest.attachments.urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"message": {"content": json.dumps([
                    {"msg_id": "m1", "verdict": "notice", "reason": "交表"},
                ])}}],
            }).encode("utf-8")
            result = classify_rows(settings, [{"msg_id": "m1", "content": "请在周五前交表"}], store=self.store)

        send.assert_called_once()
        self.assertEqual(result["m1"]["verdict"], "notice")
        self.assertEqual(pipeline_metrics(self.store)["model_calls_per_thousand"]["numerator"], 1)

    def test_sdk_counts_once(self) -> None:
        from noticehub.application.task_verdict import _ask_model

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        client = Mock()
        client.invoke.return_value = SimpleNamespace(content="ok")
        modules = {
            "langchain_openai": SimpleNamespace(ChatOpenAI=Mock(return_value=client)),
            "httpx": SimpleNamespace(),
            "openai": SimpleNamespace(),
        }
        settings = SimpleNamespace(llm_max_retries=0)
        with patch.dict(sys.modules, modules):
            self.assertEqual(_ask_model({"settings": settings, "store": self.store}, [], timeout=60), "ok")

        client.invoke.assert_called_once_with([])
        self.assertEqual(self.store.pipeline_event_counts(), {MODEL_CALL_KIND: 1})

    def test_cli_counts_once(self) -> None:
        from noticehub.ingest.codebuddy_cli import run_codebuddy

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        target = self.root / "test.js"
        target.touch()
        with patch("noticehub.ingest.codebuddy_cli.subprocess.run") as send:
            send.return_value = SimpleNamespace(returncode=0, stdout='{"messages": []}')
            self.assertEqual(run_codebuddy("请输出 JSON", cli=str(target)), {"messages": []})

        send.assert_called_once()
        self.assertEqual(self.store.pipeline_event_counts(), {MODEL_CALL_KIND: 1})

    def _model_events(self) -> list[tuple[str, dict]]:
        with self.store._connect() as connection:
            return [(row["msg_id"], json.loads(row["detail"])) for row in connection.execute(
                "SELECT msg_id, detail FROM pipeline_events WHERE kind = ? ORDER BY id", (MODEL_CALL_KIND,)
            )]

    def test_batch_members(self) -> None:
        from noticehub.web.inbox import classify_rows

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        rows = [{"msg_id": msg_id, "content": "请在周五前交表"} for msg_id in ("m1", "m2", "m3")]
        verdicts = [{"msg_id": row["msg_id"], "verdict": "notice", "reason": "交表"} for row in rows]
        cli = self.root / "model.js"
        cli.touch()
        settings = SimpleNamespace(
            llm_enabled=True, llm_backend="openai", codebuddy_cli=str(cli), llm_max_retries=0,
            dashscope_model="fixture", dashscope_endpoint="http://example.invalid/v1/chat/completions",
        )
        with patch("noticehub.ingest.attachments.urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"message": {"content": json.dumps(verdicts)}}],
            }).encode("utf-8")
            self.assertEqual(set(classify_rows(settings, rows)), {"m1", "m2", "m3"})
            send.assert_called_once()
        settings.llm_backend = "codebuddy"
        with patch("noticehub.ingest.codebuddy_cli.subprocess.run") as send:
            send.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({"items": verdicts}))
            self.assertEqual(set(classify_rows(settings, rows)), {"m1", "m2", "m3"})
            send.assert_called_once()

        events = self._model_events()
        self.assertEqual([(msg_id, detail["stage"]) for msg_id, detail in events], [
            (row["msg_id"], stage) for stage in ("attachments", "codebuddy_cli") for row in rows
        ])
        batches = [detail["batch_id"] for _, detail in events]
        self.assertEqual(len(set(batches[:3])), 1)
        self.assertEqual(len(set(batches[3:])), 1)
        self.assertNotEqual(batches[0], batches[3])
        self.assertEqual(model_call_coverage(self.store), {"linked": 2, "total": 2, "coverage": 1.0})

    def test_single_member(self) -> None:
        from noticehub.application import schedule

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        self.store.upsert_task(task_key="old-task", summary="先前的通知")
        host = Mock()
        host.store = self.store
        host.settings = SimpleNamespace(
            llm_enabled=True, llm_backend="openai", dashscope_api_key="fixture", llm_max_retries=0,
        )
        host._merge_extracted_event.return_value = "high"
        host._event_level_blocks.return_value = False
        digest = SimpleNamespace(kind="window", id=1, items=[{
            "msg_id": "new-message", "message": SimpleNamespace(text="请提交报名表", sender="学委"),
            "summary": "请提交报名表", "category": "action",
        }])
        with (
            patch.object(schedule, "is_task_eligible", return_value=True),
            patch.object(schedule, "classify_task_item", return_value={}),
            patch("langchain_openai.ChatOpenAI") as sdk,
        ):
            invoke = sdk.return_value.invoke
            invoke.return_value = SimpleNamespace(content='{"action":"new","target_id":null,"reason":"新通知"}')
            self.assertEqual(len(schedule.sync_tasks(host, digest)), 1)
            invoke.assert_called_once()
        self.assertEqual(self._model_events(), [("new-message", {"stage": "task_verdict"})])

    def test_one_request_once(self) -> None:
        from noticehub.ingest.attachments import chat_completion

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        settings = SimpleNamespace(dashscope_endpoint="http://example.invalid/v1/chat/completions")
        with patch("noticehub.ingest.attachments.urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b'{"choices":[{"message":{"content":"ok"}}]}'
            self.assertEqual(chat_completion(settings, [], msg_ids=["m1", "m2", "m1"]), "ok")
            send.assert_called_once()
            self.assertEqual(model_call_coverage(self.store), {"linked": 1, "total": 1, "coverage": 1.0})
            self.assertEqual([msg_id for msg_id, _ in self._model_events()], ["m1", "m2"])
            self.assertEqual(chat_completion(settings, []), "ok")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(model_call_coverage(self.store), {"linked": 1, "total": 2, "coverage": 0.5})

    def test_document_member(self) -> None:
        from noticehub.ingest.attachments import Attachment, AttachmentWorker

        self.addCleanup(bind_store, None)
        bind_store(self.store)
        path = self.root / "notice.txt"
        path.write_text("请在周五之前提交本学期的选课申请表。", encoding="utf-8")
        attachment = Attachment(kind="file", name=path.name, group_id="g1", url="https://example.invalid/notice.txt")
        worker = AttachmentWorker(SimpleNamespace(
            document_max_chars=1000, dashscope_endpoint="http://example.invalid/v1/chat/completions",
        ), Mock())
        with patch("noticehub.ingest.attachments.urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b'{"choices":[{"message":{"content":"summary"}}]}'
            record = worker.process_local(attachment, path)
            send.assert_called_once()
        self.assertEqual([msg_id for msg_id, _ in self._model_events()], [record["msg_id"]])

    def _msg(self, msg_id: str, at: str) -> None:
        self.store.insert_message(
            msg_id=msg_id, group_id="g1", content="通知", received_at=at
        )

    def _mark(self, msg_id: str, verdict: str, at: str) -> None:
        # save_mark 的 classified_at 取当前时刻；要控制窗口就直接改这一行的时间戳，
        # 只为造夹具，不改产品行为。
        self.store.save_mark(msg_id, verdict)
        with self.store._connect() as connection:
            connection.execute(
                "UPDATE inbox_marks SET classified_at = ? WHERE msg_id = ?", (at, msg_id)
            )

    # ------------------------------------------------------------- 空数据
    def test_empty_store_returns_none_with_reason_everywhere(self) -> None:
        result = pipeline_metrics(self.store, {})
        self.assertEqual(
            set(result), {"gate_filter_rate", "promotion_rate", "model_calls_per_thousand"}
        )
        for key, metric in result.items():
            with self.subTest(key=key):
                self.assertIsNone(metric["value"], "没数据不许编出数字")
                self.assertTrue(metric["reason"], "None 必须带一句原因")
                self.assertEqual(metric["denominator"], 0)

    def test_counters_none_behaves_like_empty(self) -> None:
        self.assertEqual(pipeline_metrics(self.store, None), pipeline_metrics(self.store, {}))

    # ------------------------------------------------------------- 手算对照
    def test_hand_computed_values_match_exactly(self) -> None:
        # 入库 6 条 + 拒收 4 条（占位符 2、表情 1、重复 1）→ 入站 10。
        for index in range(6):
            self._msg("m%d" % index, "2026-12-01T10:00:0%d" % index)
        counters = {"noise_placeholder": 2, "noise_emoji": 1, "duplicate_hash": 1}
        # 判定 5 条：notice 2、suspect 1、noise 2 → 晋级率 2/5。
        self._mark("m0", "notice", "2026-12-01T10:01:00")
        self._mark("m1", "notice", "2026-12-01T10:01:01")
        self._mark("m2", "suspect", "2026-12-01T10:01:02")
        self._mark("m3", "noise", "2026-12-01T10:01:03")
        self._mark("m4", "noise", "2026-12-01T10:01:04")
        # 模型调用 3 次 → 每千条 3/10*1000 = 300。
        for index in range(3):
            self.store.add_pipeline_event(MODEL_CALL_KIND, "m%d" % index, at="2026-12-01T10:02:00")

        result = pipeline_metrics(self.store, counters)
        gate = result["gate_filter_rate"]
        self.assertEqual((gate["numerator"], gate["denominator"]), (4, 10))
        self.assertAlmostEqual(gate["value"], 0.4)
        self.assertEqual(gate["reason"], "")
        promotion = result["promotion_rate"]
        self.assertEqual((promotion["numerator"], promotion["denominator"]), (2, 5))
        self.assertAlmostEqual(promotion["value"], 0.4)
        calls = result["model_calls_per_thousand"]
        self.assertEqual((calls["numerator"], calls["denominator"]), (3, 10))
        self.assertAlmostEqual(calls["value"], 300.0)

    def test_gate_keys_are_the_real_counter_names(self) -> None:
        # 键名是与 ingest 计数器的契约：写错一个字母就量不到拒收。
        self.assertEqual(GATE_COUNTER_KEYS, ("noise_placeholder", "noise_emoji", "duplicate_hash"))
        self._msg("m0", "2026-12-01T10:00:00")
        result = pipeline_metrics(self.store, {"noise_image": 99})
        self.assertEqual(result["gate_filter_rate"]["numerator"], 0, "noise_image 不是真实键名")

    # ------------------------------------------------------------- 时间窗
    def test_window_takes_only_rows_inside_range(self) -> None:
        self._msg("in1", "2026-12-01T10:00:00")
        self._msg("in2", "2026-12-01T11:59:59")
        self._msg("out-before", "2026-12-01T09:59:59")
        self._msg("out-end", "2026-12-01T12:00:00")  # end 是开区间
        self._mark("in1", "notice", "2026-12-01T10:30:00")
        self._mark("out-before", "notice", "2026-12-01T09:00:00")
        self.store.add_pipeline_event(MODEL_CALL_KIND, "in1", at="2026-12-01T10:10:00")
        self.store.add_pipeline_event(MODEL_CALL_KIND, "out", at="2026-12-01T12:00:00")

        start = dt.datetime(2026, 12, 1, 10, 0, 0)
        end = dt.datetime(2026, 12, 1, 12, 0, 0)
        result = pipeline_metrics(self.store, {}, start=start, end=end)
        self.assertEqual(result["promotion_rate"]["numerator"], 1)
        self.assertEqual(result["promotion_rate"]["denominator"], 1)
        self.assertAlmostEqual(result["promotion_rate"]["value"], 1.0)
        self.assertEqual(result["model_calls_per_thousand"]["numerator"], 1)
        self.assertEqual(result["model_calls_per_thousand"]["denominator"], 2)
        self.assertAlmostEqual(result["model_calls_per_thousand"]["value"], 500.0)

    def test_windowed_mixed_counters_refuse_ratio_with_reason(self) -> None:
        # 计数器没有时间戳：窗口一开，拒收全量对入库窗口就是假比率，必须拒绝。
        self._msg("m0", "2026-12-01T10:00:00")
        counters = {"noise_placeholder": 3}
        result = pipeline_metrics(
            self.store, counters, start="2026-12-01T00:00:00", end="2026-12-02T00:00:00"
        )
        gate = result["gate_filter_rate"]
        self.assertIsNone(gate["value"])
        self.assertIn("时间戳", gate["reason"])
        calls = result["model_calls_per_thousand"]
        self.assertIsNone(calls["value"])
        self.assertTrue(calls["reason"])
        # 晋级率分子分母同源，不受影响。
        self._mark("m0", "notice", "2026-12-01T10:05:00")
        result = pipeline_metrics(
            self.store, counters, start="2026-12-01T00:00:00", end="2026-12-02T00:00:00"
        )
        self.assertAlmostEqual(result["promotion_rate"]["value"], 1.0)

    def test_window_without_rejections_still_gives_numbers(self) -> None:
        self._msg("m0", "2026-12-01T10:00:00")
        self.store.add_pipeline_event(MODEL_CALL_KIND, "m0", at="2026-12-01T10:01:00")
        result = pipeline_metrics(
            self.store, {}, start="2026-12-01T00:00:00", end="2026-12-02T00:00:00"
        )
        self.assertAlmostEqual(result["gate_filter_rate"]["value"], 0.0)
        self.assertAlmostEqual(result["model_calls_per_thousand"]["value"], 1000.0)

    def test_realtime_window(self) -> None:
        import logging

        from noticehub.application.ingest import accept_message
        from noticehub.domain.message import MessageEvent

        start = dt.datetime(2026, 12, 8, 12)
        end = start + dt.timedelta(minutes=30)
        service = SimpleNamespace(
            store=self.store,
            logger=logging.getLogger(__name__),
            settings=SimpleNamespace(accepts_group=lambda _: True, group_name=str, lab_rules=False),
        )

        def receive(msg_id, content, stamp, source="onebot"):
            event = MessageEvent(
                msg_id, group_id="g1", source=source, content=content,
                received_at=start - dt.timedelta(days=1),
            )
            return accept_message(event, service=service, record={}, now=lambda: stamp)

        self.store.add_pipeline_event("noise_placeholder", "legacy", at=start)
        self.store.insert_message(msg_id="history", group_id="g1", content="历史", source="onebot-catchup", received_at=start)
        old = pipeline_metrics(self.store, realtime=True, start=start, end=end)
        self.assertIsNone(old["gate_filter_rate"]["value"])
        self.assertIsNone(old["model_calls_per_thousand"]["value"])
        self.assertTrue(receive("live", "请交实验报告", start))
        self.assertFalse(receive("image", "[图片]", start))
        self.assertFalse(receive("emoji", "😀👍", start))
        self.assertFalse(receive("dup", "请交实验报告", start))
        self.assertTrue(receive("attachment", "附件摘要", start, "onebot-attachment"))
        self.assertFalse(receive("attach-noise", "[图片]", start, "onebot-attachment"))
        self.assertTrue(receive("end", "其他通知", end))
        self.assertFalse(receive("end-noise", "[图片]", end))
        self.store.add_pipeline_event(MODEL_CALL_KIND, at=start)
        self.store.add_pipeline_event(MODEL_CALL_KIND, at=start + dt.timedelta(seconds=1))
        self.store.add_pipeline_event(MODEL_CALL_KIND, at=end)

        reopened = Store(self.store.path)
        result = pipeline_metrics(reopened, {"noise_placeholder": 99}, realtime=True, start=start, end=end)
        self.assertEqual(result["gate_filter_rate"], {
            "value": 0.75, "numerator": 3, "denominator": 4, "reason": "",
        })
        self.assertEqual(result["model_calls_per_thousand"], {
            "value": 500.0, "numerator": 2, "denominator": 4, "reason": "",
        })
        partial = pipeline_metrics(reopened, realtime=True, start=start - dt.timedelta(seconds=1), end=end)
        self.assertIsNone(partial["gate_filter_rate"]["value"])
        self.assertIsNone(partial["model_calls_per_thousand"]["value"])

    # ------------------------------------------------------------- 跨表不串
    def test_other_event_kinds_do_not_count_as_model_calls(self) -> None:
        self._msg("m0", "2026-12-01T10:00:00")
        self.store.add_pipeline_event("decision_trace", "m0", {"verdict": "notice"})
        self.store.add_pipeline_event("gate_reject", "m0", "noise_placeholder")
        self.store.add_pipeline_event(MODEL_CALL_KIND, "m0")
        counts = self.store.pipeline_event_counts()
        self.assertEqual(counts, {"decision_trace": 1, "gate_reject": 1, MODEL_CALL_KIND: 1})
        result = pipeline_metrics(self.store, {})
        self.assertEqual(result["model_calls_per_thousand"]["numerator"], 1)

    def test_task_events_and_pipeline_events_are_separate_tables(self) -> None:
        task_id = self.store.upsert_task(task_key="t1", summary="交表")
        self.assertGreater(task_id, 0)
        self.store.add_pipeline_event(MODEL_CALL_KIND, "m0")
        self.assertEqual(self.store.pipeline_event_counts(), {MODEL_CALL_KIND: 1})
        self.assertEqual(len(self.store.list_task_events(task_id)), 1, "建待办的事件还在原表")

    def test_add_pipeline_event_detail_dict_roundtrips_as_json(self) -> None:
        import json

        row_id = self.store.add_pipeline_event(
            "decision_trace", "m0", {"verdict": "notice", "score": 7}, at="2026-12-01T10:00:00"
        )
        self.assertGreater(row_id, 0)
        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT kind, msg_id, detail, created_at FROM pipeline_events WHERE id = ?",
                (row_id,),
            ).fetchone()
        self.assertEqual(json.loads(row["detail"]), {"verdict": "notice", "score": 7})
        self.assertEqual(row["created_at"], "2026-12-01T10:00:00")


    def test_snapshot_null(self) -> None:
        from noticehub.application.pipeline_metrics import save_metrics_snapshot

        start = dt.datetime(2026, 12, 8, 12)
        end = start + dt.timedelta(minutes=5)
        save_metrics_snapshot(self.store, start=start, end=end)
        row = self._snapshot_rows()[0]
        self.assertEqual(row["created_at"], end.isoformat())
        metrics = json.loads(row["detail"])
        self.assertEqual(set(metrics), {"gate_filter_rate", "promotion_rate", "model_calls_per_thousand"})
        for metric in metrics.values():
            self.assertEqual(metric["denominator"], 0)
            self.assertIsNone(metric["value"])
            self.assertTrue(metric["reason"])

    def test_snapshot_ratios(self) -> None:
        from noticehub.application.pipeline_metrics import save_metrics_snapshot

        start = dt.datetime(2026, 12, 8, 12)
        inside = start + dt.timedelta(seconds=1)
        end = start + dt.timedelta(minutes=5)
        self.store.add_pipeline_event("ingest_inserted", "live", "realtime", at=start)
        self.store.add_pipeline_event("noise_emoji", "rejected", "realtime", at=inside)
        self.store.add_pipeline_event("noise_emoji", "after", "realtime", at=end)
        self.store.add_pipeline_event(MODEL_CALL_KIND, at=inside)
        self.store.add_pipeline_event(MODEL_CALL_KIND, at=end)
        for msg_id, verdict, when in (("live", "notice", start), ("in", "noise", inside), ("after", "notice", end)):
            self._msg(msg_id, start.isoformat())
            self._mark(msg_id, verdict, when.isoformat())
        save_metrics_snapshot(self.store, start=start, end=end)
        metrics = json.loads(self._snapshot_rows()[0]["detail"])
        for key, scale in (("gate_filter_rate", 1), ("promotion_rate", 1), ("model_calls_per_thousand", 1000)):
            with self.subTest(key=key):
                metric = metrics[key]
                self.assertEqual((metric["numerator"], metric["denominator"], metric["reason"]), (1, 2, ""))
                self.assertAlmostEqual(metric["value"], metric["numerator"] / metric["denominator"] * scale)

    def test_snapshot_interval(self) -> None:
        from noticehub.delivery import service as delivery

        with patch.dict("os.environ", {"NOTICEHUB_METRICS_INTERVAL_SECONDS": "10"}):
            service = self._snapshot_service()
        start = dt.datetime(2026, 12, 8, 12)
        with patch.object(delivery.schedule, "tick", return_value=[]), patch.object(
            delivery.time, "monotonic", side_effect=(100, 109, 110),
        ):
            service.tick(start)
            service.tick(start + dt.timedelta(seconds=9))
            self.assertEqual(len(self._snapshot_rows()), 1)
            service.tick(start + dt.timedelta(seconds=10))
            self.assertEqual(len(self._snapshot_rows()), 2)

    def test_snapshot_tick_failure(self) -> None:
        from noticehub.delivery import service as delivery

        with patch.dict("os.environ", {"NOTICEHUB_METRICS_INTERVAL_SECONDS": "invalid"}):
            service = self._snapshot_service()
        start = dt.datetime(2026, 12, 8, 12)
        write = self.store.add_pipeline_event
        scheduled = [object()]
        with (
            patch.object(delivery.schedule, "tick", return_value=scheduled) as tick,
            patch.object(delivery.time, "monotonic", side_effect=(100, 399, 400)),
            patch.object(self.store, "add_pipeline_event", side_effect=(OSError("disk"), 1)) as save,
            self.assertLogs(delivery.__name__, level="WARNING") as logs,
        ):
            for seconds in (0, 299, 300):
                self.assertIs(service.tick(start + dt.timedelta(seconds=seconds)), scheduled)
            self.assertEqual(tick.call_count, 3)
            self.assertEqual(save.call_count, 2)
            self.assertEqual([record.levelname for record in logs.records], ["WARNING"])

    def _snapshot_rows(self):
        from noticehub.application.pipeline_metrics import METRICS_SNAPSHOT_KIND

        with self.store._connect() as connection:
            return connection.execute(
                "SELECT detail, created_at FROM pipeline_events WHERE kind = ? ORDER BY id",
                (METRICS_SNAPSHOT_KIND,),
            ).fetchall()

    def _snapshot_service(self):
        from noticehub.delivery.service import DigestService
        from noticehub.platform.config import Settings

        settings = Settings(data_dir=self.root, log_dir=self.root, event_cost_enabled=False)
        return DigestService(settings, store=self.store)


if __name__ == "__main__":
    unittest.main()