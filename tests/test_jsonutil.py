# -*- coding: utf-8 -*-
"""jsonutil 的契约：围栏、括号配对、截断挽救，取不出来必须是 None 而不是半成品。"""

from __future__ import annotations

import json
import unittest

from noticehub.platform.jsonutil import first_json_array, parse_partial_json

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

    def test_a_truncated_reply_keeps_the_complete_entries(self) -> None:
        # KS-01 dim_h 的实测形状：第二个条目写到一半就断了。
        reply = (
            '[{"when_start":"2026-11-26T15:30:00","when_end":null,"where":"行政楼三层资料室",'
            '"what":"交期中卷","confidence":"high"},{"when_start":"2026-11-26T16'
        )
        parsed = first_json_array(reply)
        self.assertEqual(parsed[0], EVENT)  # 完整的条目一字不差
        self.assertIsInstance(parsed[1], dict)  # 半截那条补成可解析形状，交给上层按字段校验丢掉

    def test_a_cut_after_the_comma_drops_only_the_half_written_entry(self) -> None:
        self.assertEqual(first_json_array('[{"a": 1},'), [{"a": 1}])

    def test_a_truncated_fence_without_a_closing_tag_is_read_too(self) -> None:
        self.assertEqual(first_json_array('说明：\n```json\n[{"what": "周五开会'), [{"what": "周五开会"}])

    def test_garbage_returns_none_instead_of_half_an_array(self) -> None:
        for reply in ("好的，我看看", "", "   ", "{}", "[注]"):
            with self.subTest(reply=reply):
                self.assertIsNone(first_json_array(reply))

    def test_a_bare_open_bracket_repairs_to_one_empty_object(self) -> None:
        # 上游口径如实记录：这类残缺输入会补成 [{}]，由调用方按字段校验丢掉那条。
        self.assertEqual(first_json_array("[{"), [{}])

    def test_nested_arrays_are_kept_whole(self) -> None:
        self.assertEqual(first_json_array("结果：\n[[1, 2], [3, 4]]\n完"), [[1, 2], [3, 4]])

    def test_a_bracket_inside_a_string_does_not_end_the_array(self) -> None:
        entry = {"where": "A[1] 楼", "what": "]集合[", "confidence": "high"}
        self.assertEqual(first_json_array(json.dumps([entry], ensure_ascii=False)), [entry])

    def test_prose_brackets_before_the_array_are_skipped(self) -> None:
        # 前面的 [1] 也是一段合法 JSON，但条目不是对象——真正的事件数组在后面。
        self.assertEqual(first_json_array('见[注] 与 [1]：\n[{"a": 1}]'), [{"a": 1}])

    def test_a_plain_number_array_still_comes_back_when_it_is_all_there_is(self) -> None:
        self.assertEqual(first_json_array("[[1], [2]]"), [[1], [2]])


class ParsePartialJsonTests(unittest.TestCase):
    def test_a_complete_document_parses_exactly_like_json_loads(self) -> None:
        text = json.dumps([EVENT, {"a": [1, 2, {"b": None}]}], ensure_ascii=False)
        self.assertEqual(parse_partial_json(text), json.loads(text))

    def test_an_unterminated_string_is_closed_instead_of_dropped(self) -> None:
        self.assertEqual(parse_partial_json('[{"what": "周五开会'), [{"what": "周五开会"}])

    def test_an_unterminated_escape_character_is_removed(self) -> None:
        self.assertEqual(parse_partial_json('[{"what": "周五开会\\'), [{"what": "周五开会"}])

    def test_a_raw_newline_inside_a_string_is_escaped(self) -> None:
        self.assertEqual(parse_partial_json('[{"what": "周五\n开会"}'), [{"what": "周五\n开会"}])

    def test_hopeless_input_raises_instead_of_returning_nothing(self) -> None:
        # 上游契约：实在救不回来就抛解析错误，由调用方决定怎么兜。
        with self.assertRaises(json.JSONDecodeError):
            parse_partial_json("好的，我看看")

    def test_a_mismatched_closing_character_is_malformed(self) -> None:
        self.assertIsNone(parse_partial_json('[{"a": 1]'))


if __name__ == "__main__":
    unittest.main()
