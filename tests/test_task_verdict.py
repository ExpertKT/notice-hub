# -*- coding: utf-8 -*-
"""FW-02 待办裁决层用例：护栏、降级、落库分支。

用例名和断言里的期望值是契约；模型出口全部 mock，不打真网络。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent.parent))

from noticehub.application import task_verdict as tv
from noticehub.infrastructure.sqlite.task_changes import linked_task_id, list_changes, resolve_change
from noticehub.infrastructure.sqlite.store import Store
from noticehub.platform.config import Settings
from noticehub.platform.retry import LLMRequestError, LLMResponseError, llm_should_retry

NOW = dt.datetime(2026, 11, 26, 1, 20, 0)

# KS-01 现场原文：openai SDK 的 LengthFinishReasonError，正文 0 token、全被 reasoning 吃掉。
LENGTH_MSG = (
    "Could not parse response content as the length limit was reached - "
    "CompletionUsage(completion_tokens=300, prompt_tokens=812, total_tokens=1112, "
    "completion_tokens_details=CompletionTokensDetails(reasoning_tokens=300))"
)


def settings_for(**overrides):
    params = dict(
        group_whitelist=("g1",),
        dashscope_api_key="ollama",
        dashscope_model="qwen3.5:9b",
        dashscope_endpoint="http://127.0.0.1:11434/v1/chat/completions",
        # tests/__init__.py 会把「给了 key 没给 backend」的夹具改写成 ollama；
        # 这里显式声明 HTTP 后端，保证 model_available 走 auto/openai 无 key 门。
        llm_backend="auto",
    )
    params.update(overrides)
    return Settings(**params)


def prior_row(tid, summary, deadline="", groups=("学院通知群",)):
    return {"id": tid, "summary": summary, "deadline": deadline, "groups": list(groups)}


class Fw02TaskVerdictTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(Path(self._tmp.name) / "verdict.sqlite3")
        self.settings = settings_for()

    # ---- guard 三闸（纯函数） ----

    def test_guard_merge_type_mismatch_downgrades_to_new(self):
        prior = [prior_row(1, "周三晚七点大学生活动中心报告厅讲座")]
        item = {"summary": "周三晚七点大学生活动中心报告厅迎新晚会", "deadline": ""}
        verdict, gate = tv.guard({"action": "merge", "target": 1}, prior, item)
        self.assertEqual(gate, "g_type")
        self.assertEqual(verdict["action"], "new")
        self.assertIsNone(verdict["target"])
        self.assertIn("event-type mismatch", verdict["reason"])

    def test_guard_ambiguous_update_downgrades_to_new(self):
        prior = [
            prior_row(1, "周三晚七点大学生活动中心报告厅讲座"),
            prior_row(2, "周三晚七点大学生活动中心报告厅放映电影"),
        ]
        item = {"summary": "周三晚上的活动改到周四同一时间", "deadline": ""}
        verdict, gate = tv.guard({"action": "update", "target": 1}, prior, item)
        self.assertEqual(gate, "g_ambig")
        self.assertEqual(verdict["action"], "new")
        self.assertIn("ambiguous candidates", verdict["reason"])

    def test_guard_missing_target_downgrades_to_new(self):
        prior = [prior_row(1, "周五下午三点在体育馆北门集合体测")]
        item = {"summary": "周五下午三点在体育馆北门集合体测", "deadline": ""}
        verdict, gate = tv.guard({"action": "merge", "target": 99}, prior, item)
        self.assertEqual(gate, "g_target")
        self.assertEqual(verdict["action"], "new")

    def test_guard_clean_merge_passes(self):
        prior = [prior_row(1, "周五下午三点在体育馆北门集合体测")]
        item = {"summary": "周五下午三点在体育馆北门集合体测", "deadline": ""}
        verdict, gate = tv.guard({"action": "merge", "target": 1}, prior, item)
        self.assertEqual(gate, "")
        self.assertEqual(verdict["action"], "merge")
        self.assertEqual(verdict["target"], 1)

    # ---- arm_a 现盘语义 ----

    def test_arm_a_matches_similar_text_only(self):
        prior = [prior_row(1, "周五下午三点在体育馆北门集合体测")]
        hit = tv.arm_a(prior, {"summary": "周五下午三点体育馆北门集合参加体测"})
        self.assertEqual((hit["action"], hit["target"]), ("merge", 1))
        # 0.846 < 0.88：字面接近但不到阈值，arm_a 必须判 new（锁住阈值语义）
        near = tv.arm_a([prior_row(2, "明早八点到B楼105上课")], {"summary": "明早八点B楼105上课别迟到"})
        self.assertEqual(near["action"], "new")
        miss = tv.arm_a(prior, {"summary": "下周一交程序设计作业到教学邮箱"})
        self.assertEqual(miss["action"], "new")
        self.assertIsNone(miss["target"])

    # ---- model_available / decide_verdict 降级边 ----

    def test_model_disabled_skips_layer_entirely(self):
        settings = settings_for(llm_enabled=False)
        with mock.patch.object(tv, "chat_completion_lc") as chat:
            verdict = tv.decide_verdict(settings, self.store, {"summary": "x"}, model_budget=20.0, now=NOW)
        chat.assert_not_called()
        self.assertEqual(verdict["action"], "new")
        self.assertEqual(verdict["reason"], "llm disabled")
        self.assertFalse(tv.model_available(settings))

    def test_no_key_auto_backend_unavailable(self):
        settings = settings_for(dashscope_api_key="")
        self.assertFalse(tv.model_available(settings))
        verdict = tv.decide_verdict(settings, self.store, {"summary": "x"}, model_budget=20.0, now=NOW)
        self.assertEqual(verdict["reason"], "llm disabled")

    def test_budget_exhausted_returns_new_without_model(self):
        self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        with mock.patch.object(tv, "chat_completion_lc") as chat:
            verdict = tv.decide_verdict(
                self.settings, self.store,
                {"summary": "周五下午三点在体育馆北门集合体测"},
                model_budget=0.0, now=NOW,
            )
        chat.assert_not_called()
        self.assertEqual(verdict["action"], "new")
        self.assertEqual(verdict["reason"], "budget exhausted")

    def test_empty_prior_returns_new_without_model(self):
        with mock.patch.object(tv, "chat_completion_lc") as chat:
            verdict = tv.decide_verdict(self.settings, self.store, {"summary": "领文化衫"}, model_budget=20.0, now=NOW)
        chat.assert_not_called()
        self.assertEqual(verdict["action"], "new")
        self.assertEqual(verdict["reason"], "empty prior")

    def test_bad_json_degrades_to_arm_a(self):
        tid = self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        with mock.patch.object(tv, "chat_completion_lc", return_value="这不是JSON"):
            verdict = tv.decide_verdict(
                self.settings, self.store, {"summary": "周五下午三点体育馆北门集合参加体测"},
                model_budget=20.0, now=NOW,
            )
        self.assertEqual(verdict["action"], "merge")
        self.assertEqual(verdict["target"], tid)
        self.assertTrue(verdict["reason"].startswith("degraded:"))

    def test_llm_exception_degrades_to_arm_a(self):
        self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        with mock.patch.object(tv, "chat_completion_lc", side_effect=LLMRequestError("大模型 HTTP 401", status=401)):
            verdict = tv.decide_verdict(
                self.settings, self.store, {"summary": "下周一交程序设计作业到教学邮箱"},
                model_budget=20.0, now=NOW,
            )
        self.assertEqual(verdict["action"], "new")
        self.assertTrue(verdict["reason"].startswith("degraded:"))

    def test_401_maps_to_request_error_and_never_retries(self):
        err = LLMRequestError("大模型 HTTP 401: invalid key", status=401)
        self.assertEqual(err.status, 401)
        self.assertFalse(llm_should_retry(err))
        self.assertTrue(llm_should_retry(LLMRequestError("net down", status=0)))
        self.assertTrue(llm_should_retry(LLMRequestError("busy", status=429)))

    # ---- apply_verdict 四分支落库 ----

    def _kwargs(self, summary, deadline="", **extra):
        base = dict(summary=summary, deadline=deadline, details=[], groups=["学院通知群"])
        base.update(extra)
        return base

    def _approve_pending(self):
        pending = [item for item in list_changes(self.store) if item["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        status, result = resolve_change(self.store, pending[0]["id"], "approve")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["item"]["status"], "approved")

    def test_apply_new_returns_none_caller_upserts(self):
        result = tv.apply_verdict(
            self.store, {"action": "new", "target": None},
            task_key="k-new", upsert_kwargs=self._kwargs("下周一交程序设计作业"),
        )
        self.assertIsNone(result)
        self.assertEqual(self.store.list_tasks(), [])

    def test_apply_merge_dismisses_new_row_and_keeps_target(self):
        tid = self.store.upsert_task(task_key="k-old", summary="周五下午三点在体育馆北门集合体测", groups=["学院通知群"])
        result = tv.apply_verdict(
            self.store, {"action": "merge", "target": tid},
            task_key="k-dup", upsert_kwargs=self._kwargs("周五下午三点在体育馆北门集合体测", groups=["班级群"]),
        )
        self.assertEqual(result, tid)
        dup = next(t for t in self.store.list_tasks(statuses=("dismissed",)) if t["task_key"] == "k-dup")
        self.assertEqual(dup["duplicate_of"], tid)
        target = self.store.get_task(tid)
        self.assertEqual(target["status"], "open")
        self.assertIn("班级群", target["groups"])

    def test_apply_update_corrects_deadline_and_overwrites_summary(self):
        tid = self.store.upsert_task(
            task_key="k-old", summary="周三晚七点大学生活动中心报告厅讲座",
            deadline="2026-12-02T19:00:00",
        )
        result = tv.apply_verdict(
            self.store, {"action": "update", "target": tid, "reason": "改期"},
            task_key="k-new",
            upsert_kwargs=self._kwargs("讲座改到周四晚七点", deadline="2026-12-03T19:00:00"),
        )
        self.assertEqual(result, tid)
        self.assertEqual(self.store.get_task(tid)["deadline"], "2026-12-02T19:00:00")
        self._approve_pending()
        target = self.store.get_task(tid)
        self.assertEqual(target["deadline"], "2026-12-03T19:00:00")
        self.assertEqual(target["summary"], "讲座改到周四晚七点")
        events = self.store.list_task_events(tid)
        self.assertTrue(any(e["event"] == "corrected" for e in events))
        # update 不建新条
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_apply_update_keeps_every_other_field_of_target(self):
        # FW-02-F1：update 只落 deadline+summary。目标行带丰富字段，新通知是短消息
        # （details/groups/sender/evidence/digest_id 全不同）——除两字段外逐字段不许动。
        tid = self.store.upsert_task(
            task_key="k-old", summary="周三晚七点大学生活动中心报告厅讲座",
            deadline="2026-12-02T19:00:00",
            details=["提前十五分钟入场", "凭校园卡签到"], groups=["学院通知群", "班级群"],
            importance=5, confidence=0.8, evidence="m-old-1", digest_id=7,
            sender="李老师", status="open", audience="全体同学", condition="下雨顺延",
            action="参加讲座", category="action", source="llm",
        )
        before = self.store.get_task(tid)
        result = tv.apply_verdict(
            self.store, {"action": "update", "target": tid, "reason": "改期"},
            task_key="k-new",
            upsert_kwargs=self._kwargs(
                "讲座改到周四晚七点", deadline="2026-12-03T19:00:00",
                details=[], groups=["别的群"], importance=1, confidence=0.1,
                evidence="m-new-9", digest_id=99, sender="陌生人", status="candidate",
                audience="", condition="", action="", category="info", source="",
            ),
        )
        self.assertEqual(result, tid)
        self._approve_pending()
        after = self.store.get_task(tid)
        self.assertEqual(after["summary"], "讲座改到周四晚七点")
        self.assertEqual(after["deadline"], "2026-12-03T19:00:00")
        for field in (
            "details", "groups", "importance", "confidence", "evidence",
            "digest_id", "sender", "status", "audience", "condition",
            "action", "category", "source",
        ):
            self.assertEqual(after[field], before[field], "update 不许动 %s" % field)

    def test_apply_update_empty_deadline_keeps_old(self):
        tid = self.store.upsert_task(
            task_key="k-old", summary="周六上午九点半图书馆门口集合去博物馆",
            deadline="2026-11-28T09:30:00",
        )
        result = tv.apply_verdict(
            self.store, {"action": "update", "target": tid},
            task_key="k-new",
            upsert_kwargs=self._kwargs("周六集合地点改为学校东门"),
        )
        self.assertEqual(result, tid)
        self._approve_pending()
        self.assertEqual(self.store.get_task(tid)["deadline"], "2026-11-28T09:30:00")

    def test_apply_dismiss_closes_target(self):
        tid = self.store.upsert_task(task_key="k-old", summary="周日晚八点宿舍楼下水房取快递")
        result = tv.apply_verdict(
            self.store, {"action": "dismiss", "target": tid, "reason": "场地维修取消"},
            task_key="k-new", upsert_kwargs=self._kwargs("取快递安排取消"),
        )
        self.assertEqual(result, tid)
        self.assertEqual(self.store.get_task(tid)["status"], "open")
        self._approve_pending()
        self.assertEqual(self.store.get_task(tid)["status"], "dismissed")
        events = self.store.list_task_events(tid)
        self.assertTrue(any(e["event"] == "dismissed" for e in events))

    def test_explicit_reschedule_requires_one_same_group_match_and_a_new_time_or_details(self):
        original = self.store.upsert_task(task_key="report", summary="线性代数实验报告",
                                          groups=["学院通知群"])
        self.store.upsert_task(task_key="other", summary="线性代数实验报告", groups=["另一门课"])
        text = "通知：线性代数实验报告延期到周日晚上八点"
        item = self._kwargs(text, "2026-12-06T20:00:00")
        action = tv.change_hint(text)
        self.assertEqual(action, "update")
        self.assertEqual(tv.explicit_verdict(self.store, item, action=action, source_text=text)["target"], original)
        self.assertIsNone(tv.explicit_verdict(self.store, {**item, "deadline": ""}, action=action, source_text=text))
        self.store.upsert_task(task_key="same-class", summary="线性代数实验报告补交", groups=["学院通知群"])
        self.assertIsNone(tv.explicit_verdict(self.store, item, action=action, source_text=text))
        self.assertEqual(tv.change_hint("线性代数实验报告是否延期？"), "")

    def test_rejected_change_is_recorded_once_and_leaves_task_intact(self):
        tid = self.store.upsert_task(task_key="report", summary="线性代数实验报告")
        correction = {"action": "dismiss", "target": tid, "reason": "课程取消"}
        notice = "线性代数实验报告取消"
        for _ in range(2):
            self.assertEqual(tv.apply_verdict(
                self.store, correction, task_key="notice",
                upsert_kwargs=self._kwargs(notice), source_text=notice,
            ), tid)
        self.assertEqual(linked_task_id(self.store, "notice"), tid)
        [change] = list_changes(self.store)
        self.assertEqual(change["source_text"], notice)
        self.assertEqual(change["before"]["status"], "open")
        self.assertEqual(change["after"]["status"], "dismissed")
        status, result = resolve_change(self.store, change["id"], "reject")
        self.assertEqual(status, 200)
        self.assertEqual(result["item"]["status"], "rejected")
        self.assertEqual(self.store.get_task(tid)["status"], "open")
        self.assertEqual(resolve_change(self.store, change["id"], "approve")[0], 409)

    def test_pending_change_cannot_overwrite_a_newer_user_edit(self):
        tid = self.store.upsert_task(task_key="report", summary="线性代数实验报告", deadline="2026-12-04T18:00:00")
        tv.apply_verdict(
            self.store, {"action": "update", "target": tid}, task_key="notice",
            upsert_kwargs=self._kwargs("实验报告延期", "2026-12-06T22:00:00"),
        )
        [change] = list_changes(self.store)
        self.assertTrue(self.store.apply_task_correction(tid, "deadline", value="2026-12-07T22:00:00"))
        self.assertEqual(resolve_change(self.store, change["id"], "approve")[0], 409)
        self.assertEqual(self.store.get_task(tid)["deadline"], "2026-12-07T22:00:00")
        self.assertEqual(list_changes(self.store)[0]["status"], "stale")

    # ---- 图路径端到端（mock 模型出口，走真实 StateGraph） ----

    def test_graph_path_merge_with_guard(self):
        tid = self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        payload = json.dumps({"action": "merge", "target_id": tid, "reason": "同一条体测通知"})
        with mock.patch.object(tv, "chat_completion_lc", return_value=payload) as chat:
            verdict = tv.decide_verdict(
                self.settings, self.store,
                {"summary": "周五下午三点在体育馆北门集合体测", "deadline": ""},
                model_budget=20.0, now=NOW,
            )
        chat.assert_called_once()
        self.assertEqual(verdict["action"], "merge")
        self.assertEqual(verdict["target"], tid)
        self.assertEqual(verdict.get("gate", ""), "")
        # response_format 必须是 strict json_schema
        fmt = chat.call_args.kwargs.get("response_format")
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])

    def test_graph_path_guard_blocks_false_merge(self):
        tid = self.store.upsert_task(task_key="k1", summary="周三晚七点大学生活动中心报告厅讲座")
        payload = json.dumps({"action": "merge", "target_id": tid, "reason": "模板相似"})
        with mock.patch.object(tv, "chat_completion_lc", return_value=payload):
            verdict = tv.decide_verdict(
                self.settings, self.store,
                {"summary": "周三晚七点大学生活动中心报告厅迎新晚会", "deadline": ""},
                model_budget=20.0, now=NOW,
            )
        self.assertEqual(verdict["action"], "new")
        self.assertEqual(verdict["gate"], "g_type")


class LengthLimitRetryTests(unittest.TestCase):
    """KS-T1：length 截断抬 max_tokens 再问一次；成功即返回，两次都截断才降级。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(Path(self._tmp.name) / "verdict-length.sqlite3")
        self.settings = settings_for()

    def test_length_limit_retries_once_with_wider_budget_then_returns(self):
        tid = self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        payload = json.dumps({"action": "merge", "target_id": tid, "reason": "同一条体测通知"})
        with mock.patch.object(
            tv, "chat_completion_lc",
            side_effect=[LLMResponseError(LENGTH_MSG), payload],
        ) as chat:
            verdict = tv.decide_verdict(
                self.settings, self.store,
                {"summary": "周五下午三点在体育馆北门集合体测", "deadline": ""},
                model_budget=20.0, now=NOW,
            )
        self.assertEqual(chat.call_count, 2)
        self.assertEqual([c.kwargs["max_tokens"] for c in chat.call_args_list], [600, 1200])
        # 只加 token，不换语义：重问仍带 strict json_schema
        self.assertEqual(chat.call_args_list[1].kwargs["response_format"], tv._VERDICT_SCHEMA)
        self.assertEqual(verdict["action"], "merge")
        self.assertEqual(verdict["target"], tid)
        self.assertFalse(verdict["reason"].startswith("degraded:"))

    def test_length_limit_twice_degrades_with_length_reason_and_stops(self):
        self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        with mock.patch.object(
            tv, "chat_completion_lc",
            side_effect=[LLMResponseError(LENGTH_MSG), LLMResponseError(LENGTH_MSG)],
        ) as chat:
            verdict = tv.decide_verdict(
                self.settings, self.store,
                {"summary": "下周一交程序设计作业到教学邮箱"}, model_budget=20.0, now=NOW,
            )
        self.assertEqual(chat.call_count, 2)  # 恰好加一问，不无限重试
        self.assertTrue(verdict["reason"].startswith("degraded:"))
        self.assertIn("length", verdict["reason"])
        self.assertEqual(verdict["action"], "new")
        self.assertIsNone(verdict["target"])

    def test_non_length_error_is_not_reasked(self):
        self.store.upsert_task(task_key="k1", summary="周五下午三点在体育馆北门集合体测")
        with mock.patch.object(
            tv, "chat_completion_lc",
            side_effect=LLMRequestError("大模型 HTTP 401", status=401),
        ) as chat:
            verdict = tv.decide_verdict(
                self.settings, self.store,
                {"summary": "下周一交程序设计作业到教学邮箱"}, model_budget=20.0, now=NOW,
            )
        self.assertEqual(chat.call_count, 1)
        self.assertTrue(verdict["reason"].startswith("degraded:"))


if __name__ == "__main__":
    unittest.main()
