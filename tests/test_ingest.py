from __future__ import annotations

import logging
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from noticehub.application.ingest import accept_message
from noticehub.delivery.service import DigestService
from noticehub.domain.message import MessageEvent


class IngestGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = mock.Mock()
        self.store.insert_message.return_value = True
        self.settings = SimpleNamespace(
            dingtalk_group_whitelist=["g1"],
            chaoxing_enabled=False,
            chaoxing_group_whitelist=[],
            wechat_enabled=False,
            wechat_group_whitelist=[],
            lab_rules=False,
            dedupe_hours=1,
            accepts_group=lambda _group: True,
            group_name=lambda group: group,
        )
        self.service = SimpleNamespace(
            store=self.store,
            settings=self.settings,
            logger=logging.getLogger("test.ingest"),
            ingest_counters={},
        )
        self.clock = datetime(2026, 12, 8, 12, 0, 0)

    def ingest(
        self,
        msg_id: str,
        content: str,
        *,
        group: str = "g1",
        received_at: datetime | None = None,
        record: dict | None = None,
    ) -> bool:
        event = MessageEvent(msg_id=msg_id, group_id=group, content=content, received_at=received_at)
        return accept_message(
            event,
            service=self.service,
            record=record if record is not None else {"msg_id": msg_id, "group_id": group, "content": content},
            now=lambda: self.clock,
        )

    def test_skip_receipts(self) -> None:
        body = "请在周五前提交完整的项目材料"
        trace = mock.Mock()
        with mock.patch.dict(sys.modules, {"noticehub.application.decision_trace": SimpleNamespace(record_step=trace)}):
            self.assertTrue(self.ingest("first", body))
            trace.assert_not_called()
            for msg_id, content, reason, step in (
                ("image", "[图片]", "noise_placeholder", "noise_filter"),
                ("emoji", "😀👍", "noise_emoji", "noise_filter"),
                ("duplicate", body, "duplicate_hash", "hash_dedupe"),
            ):
                with self.subTest(reason=reason):
                    record = {
                        "content": content, "group_id": "g1", "sender_id": "student",
                        "_ingest_error": "storage_error", "_ingest_error_detail": "old", "_ingest_skip": "old",
                    }
                    self.assertFalse(self.ingest(msg_id, content, record=record))
                    self.assertEqual(record, {
                        "content": content, "group_id": "g1", "sender_id": "student", "_ingest_skip": reason,
                    })
                    trace.assert_called_once_with(self.store, msg_id, step, "reject", reason)
                    trace.reset_mock()
        self.assertEqual(self.store.insert_message.call_count, 1)

        import tempfile
        from pathlib import Path
        from noticehub.application.decision_trace import get_trace
        from noticehub.infrastructure.sqlite.store import Store

        with tempfile.TemporaryDirectory() as directory:
            self.service.store = Store(Path(directory) / "trace.sqlite3")
            self.service._recent_ingest_hashes.clear()
            self.assertTrue(self.ingest("stored", body))
            self.assertEqual(get_trace(self.service.store, "stored"), [])
            for msg_id, content, reason, step in (
                ("image", "[图片]", "noise_placeholder", "noise_filter"),
                ("emoji", "😀👍", "noise_emoji", "noise_filter"),
                ("duplicate", body, "duplicate_hash", "hash_dedupe"),
            ):
                self.assertFalse(self.ingest(msg_id, content, record={}))
                rows = get_trace(self.service.store, msg_id)
                self.assertEqual([(row["step"], row["outcome"], row["reason"]) for row in rows], [
                    (step, "reject", reason),
                ])

    def test_error_receipt(self) -> None:
        # 全是假值；路径、独立文件名、带引号的密码和跨截断边界的凭据都不能外泄。
        message = (
            r'''cannot open 'F:\private folder\digest.sqlite3', /srv/private/cache.db, \\server\share\note.db; '''
            '''token=fixture-token; password='fixture secret'; digest.sqlite3; Bearer fixture-bearer; '''
            '''sk-fixture-standalone; fixturehead123.fixturepayload456.fixturesign789; .env; '''
            + "x" * 180 + "; api_key=fixture-trailing-key"
        )
        self.store.insert_message.side_effect = [OSError(message), True]
        record = {"content": "请在本周五之前提交项目材料", "group_id": "g1", "sender_id": "student"}
        original = record.copy()
        with self.assertLogs("test.ingest", level="ERROR"):
            self.assertFalse(self.ingest("failed", record["content"], record=record))
        self.assertEqual(record["_ingest_error"], "storage_error")
        detail = record["_ingest_error_detail"]
        self.assertTrue(detail.startswith("OSError: "))
        self.assertLessEqual(len(detail), len("OSError: ") + 200)
        for hidden in (
            "F:", "private folder", "digest.sqlite3", "/srv/", "cache.db", "server", "note.db",
            "fixture-token", "fixture secret", "fixture-bearer", "fixture-trailing-key",
            "sk-fixture-standalone", "fixturehead123", "fixturepayload456", "fixturesign789", ".env",
        ):
            self.assertNotIn(hidden, detail)
        self.assertNotRegex(detail, r"[A-Za-z]:[\\/]|\\\\|/[A-Za-z]")
        self.assertTrue(self.ingest("retry", record["content"], record=record))
        self.assertEqual(record, original)
        self.assertEqual(self.store.insert_message.call_count, 2)

    def test_trace_failure(self) -> None:
        for module in (None, SimpleNamespace(record_step=mock.Mock(side_effect=OSError("trace failed")))):
            with self.subTest(missing=module is None), mock.patch.dict(
                sys.modules, {"noticehub.application.decision_trace": module}
            ):
                record = {}
                with self.assertLogs("test.ingest", level="WARNING"):
                    self.assertFalse(self.ingest("noise", "[图片]", record=record))
                self.assertEqual(record, {"_ingest_skip": "noise_placeholder"})
                self.assertTrue(self.ingest("valid", "请交实验报告"))
                record = {}
                with self.assertLogs("test.ingest", level="WARNING"):
                    self.assertFalse(self.ingest("duplicate", "请交实验报告", record=record))
                self.assertEqual(record, {"_ingest_skip": "duplicate_hash"})
                self.service._recent_ingest_hashes.clear()
        self.assertEqual(self.store.insert_message.call_count, 2)

    def test_skip_receiver_ok(self) -> None:
        from noticehub.receivers.receiver import OneBotReceiver

        records = []

        def on_message(record):
            records.append(record)
            return accept_message(
                MessageEvent.from_mapping(record), service=self.service, record=record, now=lambda: self.clock
            )

        self.settings.attachments_enabled = False
        receiver = OneBotReceiver(self.settings, on_message, on_attachment=mock.Mock())
        for index, (content, reason) in enumerate((
            ("[图片]", "noise_placeholder"), ("😀👍", "noise_emoji"),
            ("请交实验报告", None), ("请交实验报告", "duplicate_hash"),
        )):
            with self.subTest(reason=reason):
                status, result = receiver.handle_payload({
                    "post_type": "message", "message_type": "group", "group_id": "g1",
                    "message_id": str(index), "user_id": "student", "message": content,
                })
                self.assertEqual(status, 200)
                self.assertTrue(result["ok"])
                self.assertEqual(result["inserted"], reason is None)
                self.assertEqual(records[-1].get("_ingest_skip"), reason)
                self.assertNotIn("_ingest_error", records[-1])
                self.assertEqual(result["attachments"], 0)
        receiver.on_attachment.assert_not_called()
        self.assertEqual((receiver.accepted, receiver.rejected), (1, 0))

    def test_service_entrypoint_rejects_noise_without_rules_models_or_push(self) -> None:
        service = DigestService.__new__(DigestService)
        service.store = self.store
        service.settings = self.settings
        service.logger = self.service.logger
        service.ingest_counters = {}
        service.now = lambda: self.clock
        downstream = mock.Mock()

        with (
            mock.patch("noticehub.application.ingest.apply_rules", downstream),
            mock.patch("noticehub.ingest.attachments.chat_completion", downstream),
            mock.patch("noticehub.infrastructure.notify.PushManager", downstream),
        ):
            self.assertFalse(service.on_message({"msg_id": "image", "group_id": "g1", "source": "onebot", "content": "[图片]"}))
            self.assertFalse(service.on_message({"msg_id": "emoji", "group_id": "g1", "source": "onebot", "content": "😀👍"}))

        self.store.insert_message.assert_not_called()
        downstream.assert_not_called()
        self.assertEqual(service.ingest_counters, {"noise_placeholder": 1, "noise_emoji": 1})

    def test_valid_body_is_accepted_and_exact_normalized_hash_dedupes(self) -> None:
        body = "明天下午三点前提交实验报告"
        self.assertTrue(self.ingest("first", body))
        self.assertFalse(self.ingest("repeat", "  明天下午三点前提交实验报告  "))
        self.assertEqual(1, self.store.insert_message.call_count)
        self.assertEqual(1, self.service.ingest_counters["duplicate_hash"])

    def test_hash_window_uses_arrival_time_for_historical_backfill(self) -> None:
        body = "请在周五前提交完整的项目材料"
        old_received_at = self.clock - timedelta(days=30)
        self.assertTrue(self.ingest("live", body, received_at=old_received_at))
        self.assertFalse(self.ingest("backfill", body, received_at=old_received_at))
        self.assertEqual(1, self.store.insert_message.call_count)

    def test_hash_window_uses_arrival_time_for_future_message_time(self) -> None:
        body = "请在周五前提交完整的项目材料"
        future_received_at = self.clock + timedelta(days=30)
        self.assertTrue(self.ingest("future-time", body, received_at=future_received_at))
        self.assertFalse(self.ingest("live", body, received_at=self.clock))
        self.assertEqual(1, self.store.insert_message.call_count)

    def test_hash_window_expires(self) -> None:
        body = "请在周五前提交完整的项目材料"
        old_received_at = self.clock - timedelta(days=30)
        self.assertTrue(self.ingest("first", body, received_at=old_received_at))
        self.clock += timedelta(hours=1)
        self.store.insert_message.return_value = True
        self.assertTrue(self.ingest("after-window", body, received_at=old_received_at))
        self.assertEqual(2, self.store.insert_message.call_count)

    def test_different_source_in_same_group_is_not_suppressed(self) -> None:
        body = "请在周五前提交完整的项目材料"
        self.assertTrue(self.ingest("qq", body))
        event = MessageEvent(msg_id="dingtalk", source="dingtalk", group_id="g1", content=body)
        self.assertTrue(
            accept_message(
                event,
                service=self.service,
                record={"msg_id": event.msg_id, "group_id": event.group_id, "content": body},
                now=lambda: self.clock,
            )
        )
        self.assertEqual(2, self.store.insert_message.call_count)

    def test_store_failure_does_not_commit_hash(self) -> None:
        body = "本周五之前交完整项目材料到办公室"
        self.store.insert_message.side_effect = [RuntimeError("db down"), True]
        self.assertFalse(self.ingest("first", body))
        self.assertTrue(self.ingest("retry", body))
        self.assertEqual(2, self.store.insert_message.call_count)
        self.assertEqual(0, self.service.ingest_counters.get("duplicate_hash", 0))

    def test_identical_body_in_another_group_is_not_suppressed(self) -> None:
        body = "请在周五前提交完整的项目材料"
        self.assertTrue(self.ingest("first", body, group="g1"))
        self.assertTrue(self.ingest("other-group", body, group="g2"))
        self.assertEqual(2, self.store.insert_message.call_count)

    def test_concurrent_identical_bodies_insert_once(self) -> None:
        # 并发语义：同一份正文同时到达多次，只能入库一次（去重锁必须真的串起来）。
        inserted: list[str] = []
        insert_lock = threading.Lock()

        def insert_message(**kwargs):
            time.sleep(0.01)  # 放大竞争窗口，没有锁时这里必然双插
            with insert_lock:
                inserted.append(kwargs["msg_id"])
            return True

        self.store.insert_message.side_effect = insert_message
        body = "请在周五前提交完整的项目材料"
        barrier = threading.Barrier(6)
        results: list[bool] = []
        results_lock = threading.Lock()

        def worker(index: int) -> None:
            barrier.wait()
            accepted = self.ingest(f"concurrent-{index}", body)
            with results_lock:
                results.append(accepted)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(1, len(inserted))  # 谁先到不确定，但只能有一个真入库
        self.assertEqual(1, sum(results))
        self.assertEqual(5, self.service.ingest_counters["duplicate_hash"])

    def test_placeholder_runs(self) -> None:
        # 连发多个占位符（含空格分隔）整条算噪声；带正文的必须入库。
        self.assertFalse(self.ingest("run-image", "[图片][image]"))
        self.assertFalse(self.ingest("run-emoji", "[表情] [动画表情][emoji]"))
        self.assertEqual(0, self.store.insert_message.call_count)
        self.assertEqual(2, self.service.ingest_counters["noise_placeholder"])
        self.assertTrue(self.ingest("with-body", "[图片][表情]请交材料"))
        self.assertEqual(1, self.store.insert_message.call_count)


if __name__ == "__main__":
    unittest.main()
