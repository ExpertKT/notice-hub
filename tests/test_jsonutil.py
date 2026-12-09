# -*- coding: utf-8 -*-
"""jsonutil 的契约：围栏优先，数组元素必须完整且可由标准 JSON 解析。"""

from __future__ import annotations

import json
import unittest

from noticehub.platform.jsonutil import first_json_array

EVENT = {
    "when_start": "2026-11-26T15:30:00",
    "when_end": None,
    "where": "行政楼三层资料室",
    "what": "交期中卷",
    "confidence": "high",
}


class FirstJsonArrayTests(unittest.TestCase):
    def test_a_fenced_array_wins_over_brackets_in_the_prose(self) -> None:
        reply = "我核对了下，见[注]那句：\n```json\n%s\n```\n以上。" % json.dumps(
            [EVENT], ensure_ascii=False
        )
        self.assertEqual(first_json_array(reply), [EVENT])

    def test_a_fence_without_a_language_tag_is_read_too(self) -> None:
        self.assertEqual(first_json_array("```\n[1, 2, 3]\n```"), [1, 2, 3])

    def test_truncated_array_keeps_only_complete_elements(self) -> None:
        reply = '[{"a": 1}, {"b": "unfinished'
        self.assertEqual(first_json_array(reply), [{"a": 1}])

    def test_a_cut_after_the_comma_keeps_the_complete_prefix(self) -> None:
        self.assertEqual(first_json_array('[{"a": 1},'), [{"a": 1}])

    def test_incomplete_number_prefix_is_not_a_complete_first_element(self) -> None:
        for reply in ("[1", "[1e", "[1."):
            with self.subTest(reply=reply):
                self.assertIsNone(first_json_array(reply))

    def test_cut_number_prefix(self) -> None:
        for reply in ('[{"a":1}, 2', '[{"a":1}, 2e', '[{"a":1}, 2.'):
            with self.subTest(reply=reply):
                self.assertEqual(first_json_array(reply), [{"a": 1}])
        self.assertEqual(first_json_array("[]"), [])

    def test_only_root_arrays_outside_strings_and_objects_are_candidates(self) -> None:
        reply = '说明 "[0]" 和对象 {"nested": [1]}，结果是 [[2]]'
        self.assertEqual(first_json_array(reply), [[2]])

    def test_a_truncated_object_after_a_complete_object_keeps_only_the_prefix(self) -> None:
        self.assertEqual(first_json_array('[{"a": 1}, {"b": 2'), [{"a": 1}])

    def test_mismatched_bracket_after_a_complete_element_is_not_salvaged(self) -> None:
        self.assertIsNone(first_json_array('[{"a": 1}, {"b": 2]'))

    def test_a_truncated_fence_keeps_complete_elements(self) -> None:
        self.assertEqual(first_json_array('说明：\n```json\n[{"a":1}, {"b":'), [{"a": 1}])

    def test_incomplete_first_element_returns_none(self) -> None:
        for reply in ("[{", "[{}", "[\"unfinished", "[1, \\u12"):
            with self.subTest(reply=reply):
                self.assertIsNone(first_json_array(reply))

    def test_garbage_returns_none(self) -> None:
        for reply in ("好的，我看看", "", "   ", "{}", "[注]", "[1, nope]"):
            with self.subTest(reply=reply):
                self.assertIsNone(first_json_array(reply))

    def test_nested_arrays_and_brackets_inside_strings_are_kept(self) -> None:
        value = [[{"where": "A[1] 楼", "what": "]集合["}], [3, 4]]
        self.assertEqual(first_json_array("结果：\n%s\n完" % json.dumps(value)), value)

    def test_escaped_quote(self) -> None:
        for bracket in ("]", "["):
            with self.subTest(bracket=bracket):
                value = [{"what": f'引号\\"{bracket}内容"'}, {"where": "资料室\\"}]
                reply = f"结果：\n{json.dumps(value, ensure_ascii=False)}\n完"
                self.assertEqual(first_json_array(reply), value)

    def test_prose_brackets_before_the_array_are_skipped(self) -> None:
        self.assertEqual(first_json_array('见[注] 与 [1]：\n[{"a": 1}]'), [{"a": 1}])

    def test_plain_number_array_is_supported(self) -> None:
        self.assertEqual(first_json_array("[[1], [2]]"), [[1], [2]])

    def test_mismatched_brackets_fail(self) -> None:
        self.assertIsNone(first_json_array('[{"a": 1]'))

    def test_maximum_nesting_is_bounded_by_json_decoder(self) -> None:
        text = "[" * 200 + "0" + "]" * 200
        self.assertIsNone(first_json_array(text))


    def test_json_depth(self) -> None:
        value = [{"what": "[{" * 128}] + [{}] * 128
        self.assertEqual(first_json_array(json.dumps(value)), value)

    def test_first_item_end(self) -> None:
        for reply in ('[{"a": 1}', '[{"a": 1} {"b": 2}]'):
            with self.subTest(reply=reply):
                self.assertIsNone(first_json_array(reply))

    def test_cut_literal(self) -> None:
        self.assertEqual(first_json_array('[{"a":1}, tru'), [{"a": 1}])
        self.assertIsNone(first_json_array('[{"a":1}, tru]'))

    def test_scalar_fence(self) -> None:
        fence = "```json\n[1]\n```"
        self.assertEqual(first_json_array(fence), [1])
        reply = f"{fence}\n[{{\"a\":1}}]"
        self.assertEqual(first_json_array(reply), [{"a": 1}])


if __name__ == "__main__":
    unittest.main()
