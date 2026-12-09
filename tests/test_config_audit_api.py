"""配置体检新增只读统计：走现有路由处理器，不启动服务或外部探测。"""
from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from noticehub.application.decision_trace import record_step
from noticehub.infrastructure.sqlite.store import Store
from noticehub.platform.config import Settings
from noticehub.web import routes, webapp


class ConfigAuditApiTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "digest.sqlite3")
        self.settings = Settings(data_dir=Path(directory.name))
        self.handler = webapp._Handler.__new__(webapp._Handler)
        self.handler.server = SimpleNamespace(store=self.store, settings=self.settings)
        self.handler._json = mock.Mock()
        self.items = [{"key": "fixture", "label": "原有配置项"}]
        audit = mock.patch.object(webapp, "audit_config", return_value=self.items)
        self.audit = audit.start()
        self.addCleanup(audit.stop)
        cache = mock.patch.object(webapp.ttl_cache, "get", return_value=None)
        cache.start()
        self.addCleanup(cache.stop)
        clock = mock.patch.object(webapp, "now_local", return_value=dt.datetime(2026, 12, 8, 12, 1))
        clock.start()
        self.addCleanup(clock.stop)

    def get_audit(self) -> dict:
        method, public = routes.GET_ROUTES["/api/config/audit"]
        self.assertFalse(public, "统计含消息编号，必须保留原鉴权")
        getattr(self.handler, method)("/api/config/audit")
        status, payload = self.handler._json.call_args.args
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["items"], self.items)
        self.audit.assert_called_with(self.settings, {
            "wechat_storage": "", "napcat_api_url": str(self.settings.napcat_api_url or ""),
        })
        return payload

    def test_empty_metrics(self) -> None:
        before = self.store.path.read_bytes()
        payload = self.get_audit()
        self.assertEqual(set(payload), {"ok", "items", "pipeline_metrics", "decision_trace_summary"})
        for name in ("gate_filter_rate", "promotion_rate", "model_calls_per_thousand"):
            metric = payload["pipeline_metrics"][name]
            self.assertIsNone(metric["value"], "缺采集覆盖或分母不能冒充0%")
            self.assertEqual(metric["denominator"], 0)
            self.assertTrue(metric["reason"])
        self.assertEqual(payload["decision_trace_summary"], {"available": False, "count": 0, "recent": []})
        self.assertEqual(self.store.path.read_bytes(), before, "读接口不得建追溯表或改库")

    def test_realtime_summary(self) -> None:
        start = dt.datetime(2026, 12, 8, 12)
        self.store.add_pipeline_event("ingest_inserted", "live", "realtime", at=start)
        self.store.add_pipeline_event("noise_placeholder", "noise", "realtime", at=start)
        self.store.add_pipeline_event("noise_emoji", "legacy", at=start - dt.timedelta(days=1))
        self.store.add_pipeline_event("model_call", "live", at=start)
        self.store.add_pipeline_event("model_call", "outside", at=start - dt.timedelta(seconds=1))
        for index in range(22):
            with mock.patch("noticehub.application.decision_trace.time.time", return_value=100 + index):
                record_step(self.store, f"fixture-{index:02d}", "noise_filter", "reject", "noise_placeholder")
        with mock.patch("noticehub.application.decision_trace.time.time", return_value=123):
            record_step(self.store, "fixture-21", "hash_dedupe", "pass", "fixture")
        before = self.store.path.read_bytes()
        payload = self.get_audit()
        self.assertEqual(payload["pipeline_metrics"]["gate_filter_rate"], {
            "value": 0.5, "numerator": 1, "denominator": 2, "reason": "",
        })
        self.assertEqual(payload["pipeline_metrics"]["model_calls_per_thousand"], {
            "value": 500.0, "numerator": 1, "denominator": 2, "reason": "",
        })
        summary = payload["decision_trace_summary"]
        self.assertTrue(summary["available"])
        self.assertEqual(summary["count"], 22, "count按消息去重，不是步骤行数")
        self.assertEqual(len(summary["recent"]), 20)
        self.assertEqual(summary["recent"][0], {"msg_id": "fixture-21", "steps": 2, "last_at": 123.0})
        self.assertEqual(summary["recent"][-1]["msg_id"], "fixture-02")
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_unavailable_reads(self) -> None:
        with mock.patch.object(webapp.sqlite3, "connect", side_effect=sqlite3.OperationalError("fixture-sensitive")):
            payload = self.get_audit()
        self.assertEqual(payload["pipeline_metrics"], {
            "available": False, "reason": "实时指标暂不可读，请稍后重新体检。",
        })
        self.assertEqual(payload["decision_trace_summary"], {"available": False, "count": 0, "recent": []})
        self.assertNotIn("fixture-sensitive", str(payload))
        missing = self.store.path.parent / "not-created.sqlite3"
        self.handler.server.store = SimpleNamespace(path=missing)
        payload = self.get_audit()
        self.assertFalse(missing.exists(), "读接口不得为缺失数据库创建空文件")
        self.assertEqual(payload["decision_trace_summary"], {"available": False, "count": 0, "recent": []})


if __name__ == "__main__":
    unittest.main()
