"""事件成本治理：时间、并发、真实运输边界与补跑。"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from noticehub.application.event_cost import EventCost, EventRequest, bind_request, run_request
from noticehub.delivery.service import DigestService
from noticehub.infrastructure.sqlite.store import Store
from noticehub.ingest.attachments import chat_completion
from noticehub.ingest.summarizer import Digest, payload_to_item
from noticehub.platform.config import Settings


class EventCostTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.settings = Settings(data_dir=root, log_dir=root, event_call_limit=1,
                                 dashscope_api_key="test-key", llm_backend="openai",
                                 dashscope_endpoint="https://example.invalid/v1/chat/completions",
                                 llm_retry_backoff=0)
        self.store = Store(root / "digest.sqlite3")
        self.cost = EventCost(self.store.path, self.settings)
        self.reference = dt.datetime(2026, 12, 8, 23, 59)

    def _request(self, produce, *, now=None, text=" 甲\r\n乙 ", deadline=None):
        with bind_request(self.cost):
            return run_request("single", self.settings, now or self.reference,
                               "schema", [(text, [])], deadline, produce, [])

    def test_cache_ttl_and_copy(self):
        produce = mock.Mock(return_value=([{"where": "报告厅"}], ""))
        with mock.patch("noticehub.application.event_cost.time.monotonic", return_value=10) as clock:
            first, _ = self._request(produce)
            self.assertEqual(first[0]["where"], "报告厅")
            clock.return_value = 609
            second, _ = self._request(produce, text="甲\n乙")
            second[0]["where"] = "外部修改"
            self.assertEqual(self._request(produce)[0], [{"where": "报告厅"}])
            self.assertEqual(produce.call_count, 1)
            clock.return_value = 610
            self._request(produce)
        self.assertEqual(produce.call_count, 2)

    def test_cross_day_cache_miss(self):
        produce = mock.Mock(return_value=([], ""))
        self._request(produce)
        self._request(produce, now=self.reference + dt.timedelta(minutes=1))
        self.assertEqual(produce.call_count, 2)

    def test_failed_or_late_uncached(self):
        produce = mock.Mock(return_value=([], "模型超时"))
        self._request(produce)
        self._request(produce)
        self.assertEqual(produce.call_count, 2)
        with mock.patch("noticehub.application.event_cost.time.monotonic", side_effect=[0, 2]):
            self.assertEqual(self._request(lambda: ([{"where": "报告厅"}], ""), deadline=1)[0], [])
        produce.return_value = ([{"where": "收到"}], "")
        self.assertEqual(self._request(produce)[0], [{"where": "收到"}])

    def test_same_key_one_producer(self):
        entered = threading.Event()
        release = threading.Event()

        def produce():
            entered.set()
            if not release.wait(5):
                raise AssertionError("首个执行者未被释放")
            return [{"where": "报告厅"}], ""

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self._request, produce)
            try:
                self.assertTrue(entered.wait(5))
                events, error = self._request(mock.Mock(side_effect=AssertionError("重复调用模型")))
                self.assertEqual(events, [])
                self.assertIn("正在执行", error)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5), ([{"where": "报告厅"}], ""))

    def test_last_slot_is_atomic(self):
        self.settings.event_window_seconds = 10
        barrier = threading.Barrier(2, timeout=5)

        def reserve():
            barrier.wait()
            return EventCost(self.store.path, self.settings).reserve()

        with mock.patch("noticehub.application.event_cost.time.time", return_value=100) as clock:
            with ThreadPoolExecutor(max_workers=2) as pool:
                attempts = [pool.submit(reserve) for _ in range(2)]
                self.assertCountEqual([future.result(timeout=5) for future in attempts], [None, 110])
            clock.return_value = 110
            self.assertIsNone(self.cost.reserve())

    def test_retry_charges_each_post(self):
        self.settings.event_call_limit = 2
        codes = [400, 503]
        errors = [urllib.error.HTTPError("https://example.invalid", code, "test", None, None)
                  for code in codes]
        with mock.patch("noticehub.ingest.attachments.urllib.request.urlopen", side_effect=errors) as send, \
                mock.patch("noticehub.ingest.attachments.record_model_call") as count, \
                bind_request(self.cost) as request:
            with self.assertRaisesRegex(RuntimeError, "达滚动限额"):
                chat_completion(self.settings, [], response_format={"type": "json_schema"})
            self.assertIsNotNone(request.ready_at)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(count.call_count, 2)
        self.assertIsNotNone(self.cost.reserve())

    def _archive(self, msg_id, text):
        item = payload_to_item({"msg_id": msg_id, "text": text, "category": "action",
                                "summary": "交材料", "action": "交材料", "score": 9,
                                "group": "通知群", "group_id": "test"})
        digest = Digest(kind="window", window_start=self.reference, window_end=self.reference, items=[item])
        digest.id = self.store.insert_digest(kind="window", body="原摘要", payload=digest.payload(),
                                             window_start="", window_end="", message_count=1, llm_used=False)
        return digest, item

    def test_quota_keeps_rule_and_job(self):
        service = DigestService(self.settings, store=self.store)
        digest, item = self._archive("quota", "答辩当天到报告厅签到，别迟到。")
        self.assertIsNone(self.cost.reserve())
        rule = {"when_start": None, "when_end": None, "where": "报告厅",
                "what": "签到", "confidence": "low"}
        with mock.patch("noticehub.ingest.attachments.urllib.request.urlopen") as send, \
                mock.patch("noticehub.delivery.service.extract_events", return_value=[rule]), \
                mock.patch("noticehub.application.schedule.task_verdict.decide_verdict", return_value={"action": "new"}):
            service._sync_tasks(digest)
        self.assertIn("地点：报告厅", item["details"])
        send.assert_not_called()
        with self.store._connect() as conn:
            queued = conn.execute("SELECT kind, inputs FROM event_cost_jobs").fetchone()
        self.assertEqual(queued[0], "single")
        self.assertEqual(json.loads(queued[1])[0][:2], [digest.id, "quota"])
        self.assertNotIn("报告厅", queued[1])

    def test_batch_quota_replay(self):
        self.settings.event_window_seconds = 10
        self.reference = dt.datetime.now().replace(hour=23, minute=59, second=58, microsecond=0)
        first_text = "材料放到在职硕士楼收发室"
        second_text = "实验报告也放收发室，跟材料一起交"
        first, _ = self._archive("first", first_text)
        second, _ = self._archive("second", second_text)
        for digest, key, text in ((first, "first", first_text), (second, "second", second_text)):
            self.store.insert_message(msg_id=key, group_id="test", content=text)
            self.store.mark_processed([key], digest.id)

        first_due = (self.reference + dt.timedelta(days=1)).replace(hour=17, minute=0, second=0).isoformat()
        second_due = (self.reference + dt.timedelta(days=1)).replace(hour=19, minute=0, second=0).isoformat()
        # 历史摘要从新到旧，第二份摘要先入批。模型倒序返回，必须仍按 entry_id 写回。
        events = [
            {"entry_id": "2", "when_start": first_due, "when_end": None,
             "where": "在职硕士楼收发室", "what": "放材料", "confidence": "high"},
            {"entry_id": "1", "when_start": second_due, "when_end": None,
             "where": "收发室", "what": "交实验报告", "confidence": "high"},
        ]
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = json.dumps({
            "choices": [{"message": {"content": json.dumps(events, ensure_ascii=False)}}],
        }).encode("utf-8")

        def list_jobs():
            with self.store._connect() as conn:
                return conn.execute("SELECT kind, reference, inputs, ready_at FROM event_cost_jobs").fetchall()

        def list_tasks():
            return {task["task_key"]: (task["id"], task["digest_id"], task["deadline"])
                    for task in self.store.list_tasks()}

        with mock.patch("noticehub.application.event_cost.time.time", return_value=1000) as wall, \
                mock.patch("noticehub.ingest.event_extract.now_local", return_value=self.reference) as now, \
                mock.patch("noticehub.ingest.attachments.urllib.request.urlopen", return_value=reply) as send, \
                mock.patch("noticehub.application.schedule.task_verdict.decide_verdict", return_value={"action": "new"}), \
                mock.patch("noticehub.delivery.service.schedule.tick", return_value=[]), \
                mock.patch.object(DigestService, "_publish") as publish:
            self.assertIsNone(self.cost.reserve())
            service = DigestService(self.settings, store=self.store)
            service.now = now
            self.assertEqual(service.import_existing_tasks(), 2)
            send.assert_not_called()
            jobs = list_jobs()
            self.assertEqual(len(jobs), 1)
            self.assertEqual((jobs[0]["kind"], jobs[0]["reference"], jobs[0]["ready_at"]),
                             ("batch", self.reference.isoformat(), 1010))
            self.assertEqual([entry[:2] for entry in json.loads(jobs[0]["inputs"])],
                             [[second.id, "second"], [first.id, "first"]])
            before = list_tasks()
            self.assertEqual({key: row[1:] for key, row in before.items()},
                             {"first": (first.id, ""), "second": (second.id, "")})

            restarted = DigestService(self.settings, store=Store(self.store.path))
            restarted.now = now
            wall.return_value = 1009
            restarted.tick()
            send.assert_not_called()
            self.assertEqual(len(list_jobs()), 1)
            self.assertEqual(list_tasks(), before)

            wall.return_value = 1011
            now.return_value = self.reference + dt.timedelta(seconds=11)
            restarted.tick()
            send.assert_called_once()
            prompt = json.loads(send.call_args.args[0].data)["messages"][1]["content"]
            self.assertIn(self.reference.strftime("当前时间：%Y-%m-%d %H:%M"), prompt)
            self.assertIn(f"entry_id=1 原文：{second_text}", prompt)
            self.assertIn(f"entry_id=2 原文：{first_text}", prompt)
            expected = {"first": (before["first"][0], first.id, first_due),
                        "second": (before["second"][0], second.id, second_due)}
            self.assertEqual(list_tasks(), expected)
            self.assertEqual(list_jobs(), [])

            wall.return_value = 1022
            restarted.tick()
            send.assert_called_once()
            publish.assert_not_called()
            self.assertEqual(list_tasks(), expected)
            self.assertEqual(list_jobs(), [])
            self.assertEqual([digest["id"] for digest in self.store.recent_digests()], [second.id, first.id])

    def test_restart_recovers_job(self):
        with mock.patch("noticehub.application.event_cost.time.time", return_value=100) as clock:
            request = EventRequest(self.cost, self.reference.isoformat(), ready_at=110)
            self.cost.save_job("single", request, [(1, "m1", "fingerprint")])
            restarted = EventCost(self.store.path, self.settings)
            self.assertIsNone(restarted.claim_job())
            clock.return_value = 110
            job = restarted.claim_job()
            self.assertEqual(job["reference"], self.reference.isoformat())
            self.assertIsNone(self.cost.claim_job())
            restarted.finish_job(job)
            self.assertIsNone(self.cost.claim_job())

    def test_replay_respects_edits(self):
        service = DigestService(self.settings, store=self.store)
        text = "答辩当天到报告厅签到，别迟到。"
        now = dt.datetime.now().replace(microsecond=0)
        when = (now + dt.timedelta(days=1)).isoformat()
        for key, action in (("new", ""), ("edited", "correct"), ("done", "done"), ("dismissed", "dismiss")):
            digest, _ = self._archive(key, text)
            if action:
                task_id = self.store.upsert_task(task_key=key, summary="原待办", digest_id=digest.id)
                if action == "correct":
                    self.assertTrue(self.store.apply_task_correction(task_id, "category", value="action"))
                else:
                    self.assertTrue(self.store.apply_task_action(task_id, action))
            request = EventRequest(self.cost, now.isoformat(), ready_at=time.time() - 1)
            inputs = self.cost.list_inputs([key], [text], digest_id=digest.id)
            self.cost.save_job("single", request, inputs)
        event = {"when_start": when, "when_end": None, "where": "报告厅",
                 "what": "签到", "confidence": "high"}
        with mock.patch("noticehub.delivery.service.extract_events_llm_status", return_value=([event], "")) as model, \
                mock.patch("noticehub.delivery.service.schedule.tick", return_value=[]), \
                mock.patch.object(DigestService, "_publish") as publish:
            self.assertEqual(service.tick(), [])
            self.assertEqual(model.call_count, 2)
            self.assertEqual(service.tick(), [])
            self.assertEqual(service.tick(), [])
            self.assertEqual(model.call_count, 4)
            self.assertEqual(model.call_args.kwargs["now"], now)
            publish.assert_not_called()
        tasks = {task["task_key"]: task for task in self.store.list_tasks()}
        self.assertEqual(tasks["new"]["deadline"], when)
        self.assertEqual(tasks["edited"]["category"], "action")
        self.assertEqual(tasks["done"]["status"], "done")
        self.assertEqual(tasks["dismissed"]["status"], "dismissed")
        for key in ("edited", "done", "dismissed"):
            self.assertEqual(tasks[key]["deadline"], "")
            self.assertEqual(tasks[key]["summary"], "原待办")


if __name__ == "__main__":
    unittest.main()
