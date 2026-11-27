"""``noticehub.platform.retry`` 的重试语义：哪些错重试、试几次、间隔多少、失败抛什么。"""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
import urllib.error
from unittest import mock

_HERE = pathlib.Path(__file__).resolve()
_ROOT = _HERE.parents[1]
if str(_ROOT) not in sys.path:
    sys.path.append(str(_ROOT))

import noticehub.platform.retry as retry  # noqa: E402

FAILED_STATUS = retry.LLMRequestError
BAD_BODY = retry.LLMResponseError


def sequence(*steps):
    """按脚本依次产生结果或抛错；用尽后一直重复最后一步。"""
    pending = list(steps)
    tally = {"calls": 0}

    def invoke():
        tally["calls"] += 1
        step = pending.pop(0) if pending else steps[-1]
        if isinstance(step, BaseException):
            raise step
        return step

    return invoke, tally


def stuck(error: BaseException):
    """永远抛同一个错：用来验「不该重试」和「试满就停」。"""

    def invoke():
        raise error

    return invoke


def attempt(target, **tweaks):
    """统一测试口径的调用参数，单个用例只覆盖自己那一两项。"""
    args = {"retries": 3, "backoff": 0.0, "should_retry": retry.llm_should_retry, "label": "probe"}
    args.update(tweaks)
    return retry.call_with_retries(target, **args)


class RetryTest(unittest.TestCase):
    def test_retries_transient_error_then_succeeds(self) -> None:
        flaky, tally = sequence(
            FAILED_STATUS("rate limited", status=429),
            FAILED_STATUS("rate limited", status=429),
            "done",
        )
        self.assertEqual(attempt(flaky), "done")
        self.assertEqual(tally["calls"], 3)

    def test_auth_error_is_not_retried(self) -> None:
        denied, tally = sequence(FAILED_STATUS("bad key", status=401))
        with self.assertRaises(FAILED_STATUS):
            attempt(denied)
        self.assertEqual(tally["calls"], 1)

    def test_exhausted_retries_reraise_last_error(self) -> None:
        with self.assertRaises(BAD_BODY):
            attempt(stuck(BAD_BODY("bad json")), retries=2)

    def test_http_error_classification(self) -> None:
        self.assertTrue(retry.is_transient_http(429))
        self.assertTrue(retry.is_transient_http(503))
        self.assertFalse(retry.is_transient_http(401))
        self.assertTrue(
            retry.llm_should_retry(urllib.error.HTTPError("http://probe", 503, "unavailable", {}, None))
        )
        self.assertFalse(
            retry.llm_should_retry(urllib.error.HTTPError("http://probe", 403, "forbidden", {}, None))
        )
        self.assertTrue(retry.llm_should_retry(json.JSONDecodeError("x", "y", 0)))

    def test_backoff_sleeps_between_attempts(self) -> None:
        flaky, _tally = sequence(BAD_BODY("bad json"), "done")
        with mock.patch.object(retry.random, "uniform", return_value=0.0):
            with mock.patch.object(retry.time, "sleep") as sleeper:
                attempt(flaky, retries=2, backoff=1.5)
        self.assertEqual(sleeper.call_count, 1)
        self.assertAlmostEqual(sleeper.call_args[0][0], 1.5)

    def test_delay_jitter_is_additive_and_bounded_by_one_base(self) -> None:
        """第 n 次等待 = base*2^(n-1) + uniform(0, base)：只验抖动加在哪、上限多大。"""
        delays: list[float] = []

        def fake_uniform(low, high):
            self.assertEqual(0.0, low)
            self.assertEqual(2.0, high)
            return high

        with mock.patch.object(retry.random, "uniform", side_effect=fake_uniform):
            with mock.patch.object(retry.time, "sleep", side_effect=delays.append):
                with self.assertRaises(BAD_BODY):
                    attempt(stuck(BAD_BODY("bad json")), retries=3, backoff=2.0)

        self.assertEqual([4.0, 6.0, 10.0], delays)

    def test_delay_keeps_exponential_floor_when_jitter_is_zero(self) -> None:
        delays: list[float] = []
        with mock.patch.object(retry.random, "uniform", return_value=0.0):
            with mock.patch.object(retry.time, "sleep", side_effect=delays.append):
                with self.assertRaises(BAD_BODY):
                    attempt(stuck(BAD_BODY("bad json")), retries=3, backoff=2.0)

        self.assertEqual([2.0, 4.0, 8.0], delays)

    def test_http_429_retries_but_401_does_not(self) -> None:
        """码表语义在新退避下不变：429 重试一次，401 一次就抛、不等。"""
        limited, limited_tally = sequence(
            urllib.error.HTTPError("http://probe", 429, "slow down", {}, None),
            "done",
        )
        with mock.patch.object(retry.time, "sleep") as sleeper:
            self.assertEqual("done", attempt(limited, backoff=1.0))
        self.assertEqual(limited_tally["calls"], 2)
        self.assertEqual(sleeper.call_count, 1)

        denied, denied_tally = sequence(
            urllib.error.HTTPError("http://probe", 401, "bad key", {}, None)
        )
        with mock.patch.object(retry.time, "sleep") as sleeper:
            with self.assertRaises(urllib.error.HTTPError):
                attempt(denied)
        self.assertEqual(denied_tally["calls"], 1)
        self.assertEqual(sleeper.call_count, 0)
