"""textnorm.key 是记忆去重的唯一口径：同一句话的两种写法必须给出同一个键。

它挂了不会报错，只会让「忘掉第 3 条」找不到东西、或者同一条记忆被存成两行，
所以这三条钉在这里。
"""

from __future__ import annotations

import unittest

from noticehub import textnorm


class TextNormKeyTest(unittest.TestCase):
    def test_whitespace_and_width_differences_give_the_same_key(self):
        """只差空白、全角半角的同一句话，键必须相等。"""
        self.assertEqual(textnorm.key("去西门取快递"), textnorm.key(" 去西门取快递 "))
        self.assertEqual(
            textnorm.key("去西门 取快递"),
            textnorm.key("去西门\t取\n快递"),
        )
        # 全角字母数字 → 半角（NFKC），全角空格 → 空格后被去掉
        self.assertEqual(textnorm.key("Ｌａｂ报告０３"), textnorm.key("Lab报告03"))
        self.assertEqual(textnorm.key("交作业　星期三"), textnorm.key("交作业 星期三"))

    def test_meaning_different_sentences_give_different_keys(self):
        """意思不同的两句不能撞成一个键。"""
        self.assertNotEqual(textnorm.key("去西门取快递"), textnorm.key("去东门交作业"))
        # 只差一个字也必须分开：去重宁可漏合，不可错合
        self.assertNotEqual(textnorm.key("去西门取快递"), textnorm.key("去西门取包裹"))

    def test_empty_and_blank_text_give_an_empty_key(self):
        """空串、纯空白不抛异常，一律返回空键；str() 之外的入参也一样。"""
        for value in ("", " ", "   ", "\t\n", "　"):
            self.assertEqual(textnorm.key(value), "", repr(value))
        self.assertEqual(textnorm.key(None), "")

    def test_ascii_case_is_currently_significant(self):
        """现状：NFKC 不做 casefold，大小写不同的两句是两个键。

        这条锁的是「现在的行为」，不是「理想行为」——改 key() 加 casefold 会让
        库里已有的 mem_key 全部对不上（记忆被存成两行、忘不掉旧的那条），
        所以真要加得连着写迁移。改动前先让这条红一次，是有意为之。
        """
        self.assertNotEqual(textnorm.key("Lab报告"), textnorm.key("lab报告"))


if __name__ == "__main__":
    unittest.main()
