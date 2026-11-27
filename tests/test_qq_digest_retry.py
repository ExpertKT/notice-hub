"""精炼出口的重试语义：401 只发一次、瞬时码重试、坏 JSON 也在重试范围里。

这三条锁的是 ``qq_digest._refine_via_http`` 的接线（judge 统一到 llm_should_retry，
解析搬进 once()）。noticehub.retry 自己的判定由 tests/test_retry.py 覆盖，这里只管
「精炼这条路真的用上了那套判定」——以前 parse 在 call_with_retries 之外，坏 JSON
一次都不重试；旧 judge 又把 401 也当可重试。
"""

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

import qq_digest  # noqa: E402
from noticehub.retry import LLMRequestError, LLMResponseError  # noqa: E402

ITEMS = [{"text": "【学院通知】周五下午两点在立功楼开班会", "summary": "周五班会"}]
GOOD_BODY = json.dumps({"items": [{"summary": "周五 14:00 立功楼班会"}]}, ensure_ascii=False)


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://probe/v1/chat/completions", status, "nope", {}, None)


class RefineRetryTest(unittest.TestCase):
    def refine(self, side_effect, *, retries: int = 2):
        """跑一次精炼，返回 (结果或异常, 传输调用次数)。backoff=0 免等。"""
        with mock.patch.object(qq_digest, "_post_chat", side_effect=side_effect) as post:
            try:
                out = qq_digest.refine_with_dashscope(
                    ITEMS, "test-key", model="probe", backend="http",
                    timeout=5, retries=retries, backoff=0.0,
                )
            except Exception as error:  # noqa: BLE001 - 用例要断言抛出的类型
                return error, post.call_count
            return out, post.call_count

    def test_401_costs_exactly_one_transport_call(self) -> None:
        error, calls = self.refine(http_error(401))
        self.assertIsInstance(error, LLMRequestError)
        self.assertEqual(error.status, 401)
        self.assertEqual(calls, 1)

    def test_a_transient_status_is_retried_then_succeeds(self) -> None:
        answers = [http_error(503), GOOD_BODY]

        def post(*_args, **_kwargs):
            step = answers.pop(0)
            if isinstance(step, BaseException):
                raise step
            return step

        out, calls = self.refine(post)
        self.assertEqual(calls, 2)
        self.assertEqual(out[0]["summary"], "周五 14:00 立功楼班会")

    def test_broken_json_is_retried_not_swallowed_once(self) -> None:
        answers = ["这不是 JSON", GOOD_BODY]

        def post(*_args, **_kwargs):
            return answers.pop(0)

        out, calls = self.refine(post)
        self.assertEqual(calls, 2)
        self.assertEqual(out[0]["summary"], "周五 14:00 立功楼班会")

    def test_broken_json_every_time_raises_the_retryable_type(self) -> None:
        error, calls = self.refine(lambda *_a, **_k: "还是没有 JSON")
        self.assertIsInstance(error, LLMResponseError)
        self.assertEqual(calls, 3)


if __name__ == "__main__":
    unittest.main()