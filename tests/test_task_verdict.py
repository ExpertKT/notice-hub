"""待办裁决层（noticehub/application/task_verdict.py）与模型出口（lc_exit.py）用例。

锁的是**失败面**：模型关掉/超时/401/500/乱 JSON/预算耗尽时一律降级到规则臂，
绝不外抛；护栏三闸只会收紧，绝不把 new 改成合并；update 只改 summary+deadline；
dismiss 不许把已取消条目的 id 挂到新通知上（主线的 F2 缺陷）。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
import openai

from noticehub.application import task_verdict
from noticehub.application.lc_exit import (
    ResponseCache,
    base_url,
    chat_completion_lc,
    parse_structured,
)
from noticehub.application.task_verdict import (
    MAX_DECISION_SECONDS,
    apply_verdict,
    arm_a,
    decide_verdict,
    guard,
    model_available,
)
from noticehub.config import Settings
from noticehub.infrastructure.sqlite.store import Store
from noticehub.retry import LLMError, LLMRequestError, LLMResponseError


def _status_error(code: int, text: str = "boom") -> openai.APIStatusError:
    request = httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")
    response = httpx.Response(code, text=text, request=request)
    return openai.APIStatusError("HTTP %d" % code, response=response, body=None)


def _timeout_error() -> openai.APITimeoutError:
    request = httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")
    return openai.APITimeoutError(request=request)


class _FakeChat:
    """替身 ChatOpenAI：记录每次构造的 kwargs，按顺序决定抛错还是回内容。"""

    def __init__(self, calls: list, script: list) -> None:
        self.calls = calls
        self.script = script

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        index = len(self.calls) - 1
        action = self.script[index] if index < len(self.script) else self.script[-1]

        class _Client:
            def invoke(self, messages):  # noqa: ARG001 - 替身只需签名
                if isinstance(action, Exception):
                    raise action
                return SimpleNamespace(content=action)

        return _Client()


class _FakeClock:
    """单调钟替身：手动推进，避免真 sleep 与真实耗时抖动。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class LcExitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def _settings(self, **overrides) -> Settings:
        params = {
            "data_dir": self.path,
            "llm_enabled": True,
            "llm_backend": "ollama",
            "dashscope_api_key": "test-key",
            "dashscope_model": "qwen3.5:9b",
            "dashscope_endpoint": "http://127.0.0.1:11434/v1/chat/completions",
            "llm_max_retries": 0,
            "llm_retry_backoff": 0.0,
        }
        params.update(overrides)
        return Settings(**params)

    def _patch(self, script: list) -> list:
        calls: list = []
        fake = _FakeChat(calls, script)
        patcher = mock.patch("langchain_openai.ChatOpenAI", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_a_401_costs_exactly_one_transport_call(self) -> None:
        calls = self._patch([_status_error(401, "Incorrect API key")])
        with self.assertRaises(LLMRequestError) as caught:
            chat_completion_lc(self._settings(), [{"role": "user", "content": "hi"}])
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(len(calls), 1, "401 不许重试：再说一遍也一样")

    def test_a_503_is_retried_before_it_gives_up(self) -> None:
        calls = self._patch([_status_error(503)])
        with self.assertRaises(LLMRequestError) as caught:
            chat_completion_lc(
                self._settings(llm_max_retries=2), [{"role": "user", "content": "hi"}]
            )
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(len(calls), 3, "一次原始调用 + 两次重试")

    def test_a_timeout_is_status_zero_so_it_stays_retryable(self) -> None:
        calls = self._patch([_timeout_error()])
        with self.assertRaises(LLMRequestError) as caught:
            chat_completion_lc(self._settings(), [{"role": "user", "content": "hi"}])
        self.assertEqual(caught.exception.status, 0)
        self.assertEqual(len(calls), 1)

    def test_an_endpoint_that_rejects_json_schema_gets_a_second_try_without_it(self) -> None:
        calls = self._patch([_status_error(422, "response_format unsupported"), '{"action": "new"}'])
        text = chat_completion_lc(
            self._settings(),
            [{"role": "user", "content": "hi"}],
            response_format={"type": "json_schema", "json_schema": {"name": "x"}},
        )
        self.assertEqual(json.loads(text), {"action": "new"})
        self.assertEqual(len(calls), 2)
        self.assertIn("model_kwargs", calls[0])
        self.assertNotIn("model_kwargs", calls[1], "第二次必须摘掉 format 再发")

    def test_a_second_identical_call_is_served_from_the_cache(self) -> None:
        calls = self._patch(['{"action": "new"}'])
        cache = ResponseCache()
        messages = [{"role": "user", "content": "hi"}]
        chat_completion_lc(self._settings(), messages, cache=cache)
        again = chat_completion_lc(self._settings(), messages, cache=cache)
        self.assertEqual(json.loads(again), {"action": "new"})
        self.assertEqual(len(calls), 1, "缓存命中不许再打一次网络")
        self.assertEqual((cache.hits, cache.misses), (1, 1))

    def test_parse_structured_repairs_a_fenced_answer(self) -> None:
        self.assertEqual(
            parse_structured('```json\n{"action": "merge", "target_id": 3}\n```'),
            {"action": "merge", "target_id": 3},
        )

    def test_parse_structured_raises_a_retryable_error_on_garbage(self) -> None:
        with self.assertRaises(LLMResponseError):
            parse_structured("not json at all")

    def test_base_url_drops_the_completion_path(self) -> None:
        self.assertEqual(
            base_url("http://127.0.0.1:11434/v1/chat/completions"),
            "http://127.0.0.1:11434/v1",
        )

    def _freeze_time(self) -> _FakeClock:
        # 出口层（lc_exit）与重试层（retry）必须看到同一个假钟，否则一边用假钟一边用真钟，
        # 剩余秒数会算成负数。
        clock = _FakeClock()
        for target in ("noticehub.application.lc_exit.time", "noticehub.retry.time"):
            patcher = mock.patch(target, mock.Mock(monotonic=clock))
            self.addCleanup(patcher.stop)
            patcher.start()
        return clock

    def test_a_deadline_pins_the_transport_timeout_to_what_is_left(self) -> None:
        # 剩余 3 秒就以 3 秒为准：以前这里会被 max(15, ...) 抬回 15 秒。
        calls = self._patch(["收到"])
        clock = self._freeze_time()
        text = chat_completion_lc(
            self._settings(),
            [{"role": "user", "content": "hi"}],
            timeout=60,
            deadline=clock() + 3.0,
        )
        self.assertEqual(text, "收到")
        self.assertEqual(calls[0]["timeout"], 3.0, "有截止时刻就按剩余算，不抬到 15 秒")

    def test_without_a_deadline_the_fifteen_second_floor_stays(self) -> None:
        calls = self._patch(["收到"])
        text = chat_completion_lc(self._settings(), [{"role": "user", "content": "hi"}], timeout=3)
        self.assertEqual(text, "收到")
        self.assertEqual(calls[0]["timeout"], 15, "不传 deadline 时口径一个字节不变（至少 15 秒）")

    def test_a_deadline_already_gone_sends_no_request(self) -> None:
        calls = self._patch(["收到"])
        clock = self._freeze_time()
        with self.assertRaises(LLMError):
            chat_completion_lc(
                self._settings(),
                [{"role": "user", "content": "hi"}],
                deadline=clock() - 1.0,
            )
        self.assertEqual(calls, [], "截止已过：连客户端都不该构造")


class ArmAndGuardTest(unittest.TestCase):
    def test_the_rule_arm_merges_a_near_duplicate(self) -> None:
        prior = [{"id": 7, "summary": "周五下午三点学院大礼堂开班会"}]
        verdict = arm_a(prior, {"summary": "周五下午三点学院大礼堂开班会"})
        self.assertEqual(verdict["action"], "merge")
        self.assertEqual(verdict["target"], 7)

    def test_the_rule_arm_sends_an_unrelated_notice_to_new(self) -> None:
        prior = [{"id": 7, "summary": "周五下午三点学院大礼堂开班会"}]
        verdict = arm_a(prior, {"summary": "取快递到博雅居驿站"})
        self.assertEqual(verdict["action"], "new")
        self.assertIsNone(verdict["target"])

    def test_the_guard_never_touches_a_new_verdict(self) -> None:
        verdict, gate = guard({"action": "new", "target": None}, [{"id": 1, "summary": "x"}], {})
        self.assertEqual((verdict["action"], gate), ("new", ""))

    def test_the_guard_turns_a_missing_target_into_new(self) -> None:
        prior = [{"id": 1, "summary": "周五下午三点学院大礼堂开班会"}]
        verdict, gate = guard({"action": "merge", "target": 99}, prior, {"summary": "开班会"})
        self.assertEqual((verdict["action"], gate), ("new", "g_target"))

    def test_the_guard_blocks_a_merge_across_different_event_types(self) -> None:
        prior = [{"id": 1, "summary": "交作业"}]
        verdict, gate = guard({"action": "merge", "target": 1}, prior, {"summary": "取快递"})
        self.assertEqual((verdict["action"], gate), ("new", "g_type"))

    def test_the_guard_blocks_an_update_with_two_plausible_targets(self) -> None:
        prior = [
            {"id": 1, "summary": "周五下午三点学院大礼堂开班会"},
            {"id": 2, "summary": "周五下午三点在立德楼点名"},
        ]
        verdict, gate = guard(
            {"action": "update", "target": 1}, prior, {"summary": "周五下午三点改到立德楼"}
        )
        self.assertEqual((verdict["action"], gate), ("new", "g_ambig"))
        self.assertEqual(sorted(verdict.get("target") or []), [])  # new 不带 target
        self.assertIsNone(verdict["target"])

    def test_the_guard_rejects_an_action_outside_the_enum(self) -> None:
        prior = [{"id": 1, "summary": "交实验报告"}]
        verdict, gate = guard({"action": "delete", "target": 1}, prior, {"summary": "交实验报告"})
        self.assertEqual((verdict["action"], gate), ("new", "g_target"))
        self.assertIsNone(verdict["target"])


class DecideVerdictTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = Store(self.path / "verdict.sqlite3")

    def _settings(self, **overrides) -> Settings:
        params = {
            "data_dir": self.path,
            "llm_enabled": True,
            "llm_backend": "ollama",
            "dashscope_api_key": "test-key",
            "dashscope_model": "qwen3.5:9b",
            "llm_max_retries": 0,
            "llm_retry_backoff": 0.0,
        }
        params.update(overrides)
        return Settings(**params)

    def _task(self, summary: str, *, deadline: str = "", groups=()) -> int:
        return self.store.upsert_task(
            task_key="k-%s" % summary,
            summary=summary,
            deadline=deadline,
            groups=list(groups),
            status="open",
            category="action",
        )

    def _model(self, payload) -> mock.Mock:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        patcher = mock.patch.object(task_verdict, "chat_completion_lc", mock.Mock(return_value=text))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _clock(self, start: float = 1000.0) -> _FakeClock:
        """把 task_verdict 里的 time 换成假钟（只替换该模块引用的 time，不动全局）。"""
        clock = _FakeClock(start)
        patcher = mock.patch.object(task_verdict, "time", mock.Mock(monotonic=clock))
        self.addCleanup(patcher.stop)
        patcher.start()
        return clock

    def test_the_model_merge_keeps_the_target_it_names(self) -> None:
        task_id = self._task("周五下午三点学院大礼堂开班会")
        self._model({"action": "merge", "target_id": task_id, "reason": "同一场班会"})
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "周五下午三点大礼堂开班会"}, model_budget=10
        )
        self.assertEqual(verdict["action"], "merge")
        self.assertEqual(verdict["target"], task_id)
        self.assertGreaterEqual(verdict["elapsed"], 0.0)

    def test_an_identical_summary_is_merged_without_asking_the_model(self) -> None:
        task_id = self._task("周五下午三点学院大礼堂开班会")
        patcher = mock.patch.object(
            task_verdict,
            "chat_completion_lc",
            mock.Mock(side_effect=AssertionError("逐字相同不该问模型")),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "周五下午三点学院大礼堂开班会"}, model_budget=10
        )
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", task_id))
        self.assertEqual(verdict["reason"], "rule: identical summary")

    def test_a_cancellation_of_an_identical_summary_still_goes_to_the_model(self) -> None:
        task_id = self._task("周五下午三点学院大礼堂开班会")
        model = self._model({"action": "dismiss", "target_id": task_id, "reason": "通知取消"})
        verdict = decide_verdict(
            self._settings(),
            self.store,
            {"summary": "周五下午三点学院大礼堂开班会取消"},
            model_budget=10,
        )
        self.assertEqual(model.call_count, 1)
        self.assertEqual((verdict["action"], verdict["target"]), ("dismiss", task_id))

    def test_two_identical_rows_still_go_to_the_model(self) -> None:
        first = self._task("周五下午三点学院大礼堂开班会")
        second = self.store.upsert_task(
            task_key="k-dup",
            summary="周五下午三点学院大礼堂开班会",
            status="open",
            category="action",
        )
        self.assertNotEqual(first, second)
        model = self._model({"action": "merge", "target_id": first, "reason": "按时间认"})
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "周五下午三点学院大礼堂开班会"}, model_budget=10
        )
        self.assertEqual(model.call_count, 1)
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", first))

    def test_a_fenced_model_answer_is_read_instead_of_degraded(self) -> None:
        task_id = self._task("周五下午三点学院大礼堂开班会")
        fenced = (
            "```json\n"
            + json.dumps(
                {"action": "merge", "target_id": task_id, "reason": "同一场班会"},
                ensure_ascii=False,
            )
            + "\n```"
        )
        self._model(fenced)
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "周五下午三点大礼堂开班会"}, model_budget=10
        )
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", task_id))
        self.assertNotIn("degraded", str(verdict.get("reason") or ""))

    def test_a_dismiss_verdict_reaches_the_caller_intact(self) -> None:
        task_id = self._task("周五下午三点学院大礼堂开班会")
        self._model({"action": "dismiss", "target_id": task_id, "reason": "通知取消"})
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "班会取消"}, model_budget=10
        )
        self.assertEqual((verdict["action"], verdict["target"]), ("dismiss", task_id))

    def test_a_target_outside_the_candidates_degrades_to_the_rule_arm(self) -> None:
        self._task("周五下午三点学院大礼堂开班会")
        self._model({"action": "merge", "target_id": 999, "reason": "猜的"})
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "取快递到博雅居驿站"}, model_budget=10
        )
        self.assertEqual(verdict["action"], "new")
        self.assertTrue(verdict["reason"].startswith("degraded:"), verdict["reason"])

    def test_malformed_model_json_degrades_instead_of_raising(self) -> None:
        self._task("周五下午三点学院大礼堂开班会")
        self._model("not json at all")
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "取快递到博雅居驿站"}, model_budget=10
        )
        self.assertEqual(verdict["action"], "new")
        self.assertTrue(verdict["reason"].startswith("degraded:"))

    def test_an_http_401_degrades_and_says_which_status(self) -> None:
        self._task("周五下午三点学院大礼堂开班会")
        patcher = mock.patch.object(
            task_verdict,
            "chat_completion_lc",
            mock.Mock(side_effect=LLMRequestError("大模型 HTTP 401: Incorrect API key", status=401)),
        )
        self.addCleanup(patcher.stop)
        patcher.start()
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "取快递到博雅居驿站"}, model_budget=10
        )
        self.assertEqual(verdict["action"], "new")
        self.assertIn("401", verdict["reason"])

    def test_an_exhausted_budget_never_calls_the_model(self) -> None:
        self._task("周五下午三点学院大礼堂开班会")
        model = mock.Mock(return_value='{"action": "new", "target_id": null, "reason": "x"}')
        patcher = mock.patch.object(task_verdict, "chat_completion_lc", model)
        self.addCleanup(patcher.stop)
        patcher.start()
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "取快递到博雅居驿站"}, model_budget=0
        )
        model.assert_not_called()
        self.assertEqual(verdict["reason"], "budget exhausted")

    def test_a_passed_deadline_goes_to_the_rule_arm_without_a_model_call(self) -> None:
        # 整批 deadline 已过：一次模型都不许发，仍要拿规则臂结果，条目不许丢。
        task_id = self._task("周五下午三点学院大礼堂开班会")
        clock = self._clock()
        model = mock.Mock(return_value='{"action": "new", "target_id": null, "reason": "x"}')
        patcher = mock.patch.object(task_verdict, "chat_completion_lc", model)
        self.addCleanup(patcher.stop)
        patcher.start()
        verdict = decide_verdict(
            self._settings(),
            self.store,
            {"summary": "周五下午三点学院大礼堂开班会"},
            model_budget=10,
            deadline=clock() - 1.0,
        )
        model.assert_not_called()
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", task_id))
        self.assertEqual(verdict["reason"], "budget exhausted")
        self.assertGreaterEqual(verdict["elapsed"], 0.0)

    def test_a_slow_retrieval_that_burns_the_budget_skips_the_graph(self) -> None:
        # 检索自己吃掉整批预算 → 不进图、不发模型、规则臂兜住条目。
        task_id = self._task("周五下午三点学院大礼堂开班会")
        clock = self._clock()
        model = mock.Mock(return_value='{"action": "new", "target_id": null, "reason": "x"}')
        model_patcher = mock.patch.object(task_verdict, "chat_completion_lc", model)
        self.addCleanup(model_patcher.stop)
        model_patcher.start()
        real_prior = task_verdict._safe_prior
        slow = mock.patch.object(
            task_verdict,
            "_safe_prior",
            lambda store: (clock.advance(60.0), real_prior(store))[1],
        )
        self.addCleanup(slow.stop)
        slow.start()
        graph_patcher = mock.patch.object(
            task_verdict,
            "graph",
            mock.Mock(side_effect=AssertionError("检索耗尽预算后不该进图")),
        )
        self.addCleanup(graph_patcher.stop)
        graph = graph_patcher.start()
        deadline = clock() + 45.0
        verdict = decide_verdict(
            self._settings(),
            self.store,
            {"summary": "周五下午三点学院大礼堂开班会"},
            model_budget=10,
            deadline=deadline,
        )
        self.assertEqual(graph.call_count, 0, "预算已被检索吃光，不该进图")
        model.assert_not_called()
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", task_id))
        self.assertEqual(verdict["reason"], "budget exhausted")

    def test_elapsed_covers_the_retrieval_before_the_graph(self) -> None:
        # 检索慢 3 秒、图内只花 0.5 秒：elapsed 必须覆盖检索，不能只报图内那段。
        task_id = self._task("周五下午三点学院大礼堂开班会")
        clock = self._clock()

        def slow_model(*args, **kwargs):  # noqa: ARG001 - 替身只需签名
            clock.advance(0.5)
            return json.dumps({"action": "merge", "target_id": task_id, "reason": "同一场班会"})

        model_patcher = mock.patch.object(task_verdict, "chat_completion_lc", slow_model)
        self.addCleanup(model_patcher.stop)
        model_patcher.start()
        real_prior = task_verdict._safe_prior
        slow = mock.patch.object(
            task_verdict,
            "_safe_prior",
            lambda store: (clock.advance(3.0), real_prior(store))[1],
        )
        self.addCleanup(slow.stop)
        slow.start()
        verdict = decide_verdict(
            self._settings(),
            self.store,
            {"summary": "周五下午三点大礼堂开班会"},
            model_budget=10,
            deadline=clock() + 45.0,
        )
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", task_id))
        self.assertGreaterEqual(verdict["elapsed"], 3.0, "检索的 3 秒必须算进 elapsed")
        self.assertGreater(verdict["elapsed"], 1.0, "elapsed 不能只算图内那 0.5 秒")

    def test_the_model_gets_the_batch_deadline_and_the_real_remaining_seconds(self) -> None:
        # 剩余 3 秒就按 3 秒发请求，并把同一个截止时刻交给模型出口（出口再按它夹重试）。
        task_id = self._task("周五下午三点学院大礼堂开班会")
        clock = self._clock()
        model = self._model({"action": "merge", "target_id": task_id, "reason": "同一场班会"})
        deadline = clock() + 3.0
        verdict = decide_verdict(
            self._settings(),
            self.store,
            {"summary": "周五下午三点大礼堂开班会"},
            model_budget=10,
            deadline=deadline,
        )
        self.assertEqual((verdict["action"], verdict["target"]), ("merge", task_id))
        kwargs = model.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 3.0, "剩余 3 秒就是 3 秒，不许抬到 5 或 15")
        self.assertEqual(kwargs["deadline"], deadline, "整批截止时刻要一路传到模型出口")

    def test_no_prior_tasks_means_new_without_a_model_call(self) -> None:
        model = mock.Mock(return_value="{}")
        patcher = mock.patch.object(task_verdict, "chat_completion_lc", model)
        self.addCleanup(patcher.stop)
        patcher.start()
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "取快递到博雅居驿站"}, model_budget=10
        )
        model.assert_not_called()
        self.assertEqual((verdict["action"], verdict["reason"]), ("new", "empty prior"))

    def test_llm_turned_off_uses_the_rule_arm(self) -> None:
        self._task("周五下午三点学院大礼堂开班会")
        model = mock.Mock(return_value="{}")
        patcher = mock.patch.object(task_verdict, "chat_completion_lc", model)
        self.addCleanup(patcher.stop)
        patcher.start()
        settings = self._settings(llm_enabled=False)
        self.assertFalse(model_available(settings))
        verdict = decide_verdict(
            settings, self.store, {"summary": "周五下午三点学院大礼堂开班会"}, model_budget=10
        )
        model.assert_not_called()
        self.assertEqual((verdict["action"], verdict["reason"]), ("merge", "llm disabled"))

    def test_a_missing_langgraph_degrades_to_the_rule_arm(self) -> None:
        self._task("周五下午三点学院大礼堂开班会")
        patcher = mock.patch.object(task_verdict, "graph", side_effect=ImportError("no langgraph"))
        self.addCleanup(patcher.stop)
        patcher.start()
        verdict = decide_verdict(
            self._settings(), self.store, {"summary": "周五下午三点学院大礼堂开班会"}, model_budget=10
        )
        self.assertEqual(verdict["action"], "merge")
        self.assertIn("error", verdict)


class ApplyVerdictTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = Store(self.path / "apply.sqlite3")

    def _kwargs(self, **overrides) -> dict:
        params = {
            "task_key": "new-key",
            "summary": "新通知摘要",
            "audience": "",
            "condition": "",
            "details": [],
            "action": "",
            "category": "action",
            "importance": 3,
            "deadline": "",
            "groups": [],
            "sender": "",
            "evidence": "",
            "digest_id": 1,
            "status": "open",
            "confidence": 0.0,
            "source": "qq_message",
            "classification_reason": "",
        }
        params.update(overrides)
        return params

    def test_a_new_verdict_writes_nothing_here(self) -> None:
        outcome = apply_verdict(
            self.store,
            {"action": "new", "target": None},
            task_key="new-key",
            upsert_kwargs=self._kwargs(),
        )
        self.assertEqual((outcome["task_id"], outcome["created"]), (None, False))
        self.assertEqual(self.store.list_tasks(), [])

    def test_a_merge_folds_the_new_row_into_the_target(self) -> None:
        target = self.store.upsert_task(
            task_key="old", summary="周五下午三点大礼堂开班会", groups=["学院通知群"], status="open"
        )
        outcome = apply_verdict(
            self.store,
            {"action": "merge", "target": target},
            task_key="new-key",
            upsert_kwargs=self._kwargs(summary="大礼堂班会", groups=["学生会群"]),
        )
        self.assertEqual((outcome["task_id"], outcome["created"]), (target, True))
        row = self.store.get_task(target)
        self.assertEqual(sorted(row["groups"]), ["学生会群", "学院通知群"])
        open_ids = [task["id"] for task in self.store.list_open_tasks()]
        self.assertEqual(open_ids, [target], "新条必须被判重，开放列表里只剩目标")

    def test_an_update_only_touches_summary_and_deadline(self) -> None:
        target = self.store.upsert_task(
            task_key="old",
            summary="周五下午三点大礼堂开班会",
            deadline="2026-11-27 15:00",
            audience="全体大三",
            condition="限已报名",
            details=["带学生证"],
            action="到场签到",
            category="action",
            importance=5,
            groups=["学院通知群"],
            sender="王老师",
            evidence="原话：周五下午三点大礼堂开班会",
            status="open",
            confidence=0.9,
            source="qq_message",
            classification_reason="rule:deadline",
        )
        before = self.store.get_task(target)
        outcome = apply_verdict(
            self.store,
            {"action": "update", "target": target},
            task_key="new-key",
            upsert_kwargs=self._kwargs(
                summary="周五下午四点大礼堂开班会", deadline="2026-11-27 16:00"
            ),
        )
        self.assertEqual((outcome["task_id"], outcome["created"]), (target, False))
        after = self.store.get_task(target)
        self.assertEqual(after["id"], target, "update 不许另建一条")
        self.assertEqual(after["summary"], "周五下午四点大礼堂开班会")
        self.assertEqual(after["deadline"], "2026-11-27 16:00")
        for field in ("audience", "condition", "action", "sender", "source"):
            self.assertEqual(after[field], before[field], "%s 不该被裁决层改掉" % field)
        self.assertEqual(after["importance"], 5)
        self.assertEqual(after["groups"], ["学院通知群"])
        self.assertEqual(after["details"], ["带学生证"])

    def test_a_dismiss_never_hands_the_cancelled_id_to_the_new_item(self) -> None:
        target = self.store.upsert_task(
            task_key="old", summary="周五下午三点大礼堂开班会", status="open"
        )
        outcome = apply_verdict(
            self.store,
            {"action": "dismiss", "target": target, "reason": "通知取消"},
            task_key="new-key",
            upsert_kwargs=self._kwargs(summary="班会取消"),
        )
        self.assertIsNone(outcome["task_id"], "已取消条目的 id 不许挂到新通知上")
        self.assertEqual(outcome["target"], target)
        self.assertEqual(self.store.get_task(target)["status"], "dismissed")


if __name__ == "__main__":
    unittest.main()
