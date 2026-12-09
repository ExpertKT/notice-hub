"""历史判重的正文代价上限；前段相同、尾段不同仍判重是明确接受的行为。"""

from __future__ import annotations

import unittest
from difflib import SequenceMatcher
from types import SimpleNamespace
from unittest import mock

from noticehub.ingest import summarizer


class HistoryLimitTests(unittest.TestCase):
    def _filter(self, text: str, known: str):
        item = {"message": SimpleNamespace(text=text)}
        history = [{"text": known, "summary": "历史通知", "group": "原群", "ts": "t1"}]
        kept, suppressed = summarizer.filter_recent_duplicates(
            [item], history, SimpleNamespace(dedupe_hours=6)
        )
        return item, kept, suppressed

    def test_long_text_match(self):
        limit = summarizer.HISTORY_TEXT_LIMIT
        self.assertEqual(limit, 3000)
        prefix = "".join(chr(0x4E00 + index) for index in range(2700))
        text = prefix + "a" * 300 + "c" * 6000
        known = prefix + "b" * 300 + "d" * 6000
        self.assertGreater(len(text), 3000)
        with mock.patch.object(summarizer, "SequenceMatcher", wraps=SequenceMatcher) as matcher:
            item, kept, suppressed = self._filter(text, known)
        self.assertEqual(kept, [])
        self.assertEqual(suppressed, [item])
        self.assertEqual(item["suppressed_duplicate"], {
            "summary": "历史通知", "group": "原群", "ts": "t1",
        })
        matcher.assert_called_once_with(None, text[:limit], known[:limit])
        # 截断后仍用原来的短文本、包含比例与相似度阈值，不换算法。
        cases = [
            ("", "", False),
            ("a" * 11, "a" * 10 + "b", False),
            ("a" * 11, "a" * 11, True),
            ("a" * 14, "a" * 14 + "b" * 6, True),
            ("a" * 14, "a" * 14 + "b" * 7, False),
            ("a" * 88 + "b" * 12, "a" * 88 + "c" * 12, True),
            ("a" * 87 + "b" * 13, "a" * 87 + "c" * 13, False),
        ]
        for text, known, expected in cases:
            with self.subTest(text=text, known=known):
                self.assertIs(summarizer._history_match(text, known), expected)

    def test_limit_boundary(self):
        prefix = "通知" * (summarizer.HISTORY_TEXT_LIMIT // 2)
        for text, known in ((prefix, prefix), (prefix + "甲", prefix), (prefix, prefix + "乙")):
            with self.subTest(lengths=(len(text), len(known))):
                item, kept, suppressed = self._filter(text, known)
                self.assertEqual(kept, [])
                self.assertEqual(suppressed, [item])

    def test_same_prefix_match(self):
        # 明确接受：只比较归一化后的前3000字，尾段的不同不再改变历史判重结果。
        prefix = "通知" * (summarizer.HISTORY_TEXT_LIMIT // 2)
        with mock.patch.object(summarizer, "SequenceMatcher", wraps=SequenceMatcher) as matcher:
            item, kept, suppressed = self._filter(prefix + "甲" * 5000, prefix + "乙" * 5000)
        self.assertEqual(kept, [])
        self.assertEqual(suppressed, [item])
        matcher.assert_not_called()

    def test_diff_prefix_kept(self):
        limit = summarizer.HISTORY_TEXT_LIMIT
        text = "甲" * limit + "尾" * 6000
        known = "乙" * limit + "尾" * 6000
        with mock.patch.object(summarizer, "SequenceMatcher", wraps=SequenceMatcher) as matcher:
            item, kept, suppressed = self._filter(text, known)
        self.assertEqual(kept, [item])
        self.assertEqual(suppressed, [])
        self.assertNotIn("suppressed_duplicate", item)
        matcher.assert_called_once_with(None, text[:limit], known[:limit])

    def test_clean_prefix_match(self):
        # 上限针对归一化后的正文：原文带标点也接受“同前段、异尾段”判重。
        count = summarizer.HISTORY_TEXT_LIMIT // 2
        item, kept, suppressed = self._filter("【通知】" * count + "甲" * 5000, "通知" * count + "乙" * 5000)
        self.assertEqual(kept, [])
        self.assertEqual(suppressed, [item])
        self.assertEqual(item["suppressed_duplicate"]["group"], "原群")


if __name__ == "__main__":
    unittest.main()
