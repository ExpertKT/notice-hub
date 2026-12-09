# -*- coding: utf-8 -*-
"""待办资格判定：措辞判断、安静群门槛，以及不再依赖 qq_digest 的运行时导入。

用例名和断言里的期望值是契约；措辞判断直接调本模块实现，不经过 qq_digest。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent.parent))

from noticehub.domain import eligibility as el


class _Settings:
    """安静群判断替身：群号命中 quiet_ids，群名命中 quiet_names。"""

    def __init__(self, quiet_ids=(), quiet_names=(), quiet_name_says=True):
        self.quiet_ids = set(quiet_ids)
        self.quiet_names = set(quiet_names)
        self.quiet_name_says = quiet_name_says
        self.name_calls: list[str] = []
        self.id_calls: list[str] = []

    def is_quiet_group(self, group_id):
        self.id_calls.append(str(group_id))
        return str(group_id) in self.quiet_ids

    def is_quiet_group_name(self, name):
        self.name_calls.append(str(name))
        return self.quiet_name_says and str(name) in self.quiet_names


def _item(text="", *, tags=(), category="info", action="", deadline=None,
          group_id="", group_name="", colloquial=False, record=None):
    item = {
        "message": SimpleNamespace(text=text),
        "tags": list(tags),
        "category": category,
        "action": action,
        "colloquial_question": colloquial,
        "group_id": group_id,
        "group_name": group_name,
    }
    if deadline is not None:
        item["deadline_dt"] = deadline
    if record is not None:
        item["record"] = record
    return item


class NoQqDigestImportTests(unittest.TestCase):
    def test_judging_never_imports_qq_digest(self) -> None:
        settings = _Settings()
        with mock.patch.dict(sys.modules, {"qq_digest": None}):
            self.assertTrue(el.has_directive_notice("请交作业"))
            self.assertTrue(el.is_colloquial_question("有人知道食堂几点开吗？"))
            self.assertTrue(el.is_notice_item(_item("明天考试", tags=["academic"]), settings))
            self.assertTrue(el.is_task_eligible(_item("明天考试", category="action"), settings))


class CleanTextTests(unittest.TestCase):
    def test_blank_and_none_become_empty(self) -> None:
        for value in (None, "", "   ", "\u200b\u200b", "\n\r\n"):
            with self.subTest(value=value):
                self.assertEqual(el.clean_text(value), "")

    def test_invisible_chars_and_line_breaks_collapse(self) -> None:
        self.assertEqual(el.clean_text("请\u200b交\r\n作\r业"), "请交 作 业")
        self.assertEqual(el.clean_text("  甲\u3000\u3000乙\t丙  "), "甲 乙 丙")

    def test_non_string_input_is_stringified(self) -> None:
        self.assertEqual(el.clean_text(2026), "2026")


class DirectiveNoticeTests(unittest.TestCase):
    def test_directive_words(self) -> None:
        for text in ("请周三前交材料", "各位同学注意", "务必带身份证"):
            with self.subTest(text=text):
                self.assertTrue(el.has_directive_notice(text))

    def test_action_words_alone_count(self) -> None:
        for text in ("周三报名", "签到表", "汇总结果"):
            with self.subTest(text=text):
                self.assertTrue(el.has_directive_notice(text))

    def test_plain_chat_has_no_directive(self) -> None:
        for text in ("", "   ", "今天好热", "哈哈哈哈"):
            with self.subTest(text=text):
                self.assertFalse(el.has_directive_notice(text))

    def test_invisible_chars_do_not_hide_a_directive(self) -> None:
        self.assertTrue(el.has_directive_notice("请\u200b交"))


class ColloquialQuestionTests(unittest.TestCase):
    def test_short_text_is_never_a_question(self) -> None:
        for text in ("", "好饿", "吃了吗"):
            with self.subTest(text=text):
                self.assertFalse(el.is_colloquial_question(text))

    def test_question_tail_marks_chat(self) -> None:
        self.assertTrue(el.is_colloquial_question("有人知道食堂几点开吗？"))
        self.assertTrue(el.is_colloquial_question("明天还上课吗 ?"))

    def test_question_mark_word_needs_twelve_characters(self) -> None:
        self.assertFalse(el.is_colloquial_question("明天上课吗"))
        self.assertTrue(el.is_colloquial_question("知道明天到底还上不上课吗"))
        self.assertFalse(el.is_colloquial_question("明天上课吗明天上课吗喔"))

    def test_directive_kills_the_chat_reading(self) -> None:
        self.assertFalse(el.is_colloquial_question("请于周五前提交作业，好吗？"))

    def test_notice_words_kill_the_chat_reading(self) -> None:
        for word in ("截止", "报名", "提交", "填写", "务必", "统一"):
            with self.subTest(word=word):
                self.assertFalse(el.is_colloquial_question("这项%s还要弄吗？" % word))


class QuietGroupTests(unittest.TestCase):
    def test_quiet_by_group_id_skips_the_name_lookup(self) -> None:
        settings = _Settings(quiet_ids=["10086"])
        self.assertTrue(el.is_quiet_group_item(_item("hi", group_id="10086", group_name="三班"), settings))
        self.assertEqual(settings.name_calls, [])

    def test_group_id_falls_back_to_the_record(self) -> None:
        settings = _Settings(quiet_ids=["10086"])
        self.assertTrue(
            el.is_quiet_group_item(_item("hi", record={"group_id": "10086"}), settings)
        )

    def test_quiet_by_group_name(self) -> None:
        settings = _Settings(quiet_names=["三班"])
        self.assertTrue(el.is_quiet_group_item(_item("hi", group_name="三班"), settings))

    def test_message_source_is_the_group_name(self) -> None:
        settings = _Settings(quiet_names=["三班"])
        item = _item("hi")
        item["message"].source = "三班"
        self.assertTrue(el.is_quiet_group_item(item, settings))

    def test_normal_group_is_not_quiet(self) -> None:
        settings = _Settings(quiet_ids=[], quiet_names=[], quiet_name_says=False)
        self.assertFalse(el.is_quiet_group_item(_item("hi", group_id="1", group_name="三班"), settings))


class NoticeItemTests(unittest.TestCase):
    def test_colloquial_flag_rejects(self) -> None:
        self.assertFalse(
            el.is_notice_item(_item("明天考试", tags=["academic"], colloquial=True), _Settings())
        )

    def test_colloquial_text_without_directive_rejects(self) -> None:
        self.assertFalse(el.is_notice_item(_item("有人知道食堂几点开吗？"), _Settings()))

    def test_authority_and_broadcast_tags_pass(self) -> None:
        for tag in ("authority", "broadcast"):
            with self.subTest(tag=tag):
                self.assertTrue(el.is_notice_item(_item("随便说说", tags=[tag]), _Settings()))

    def test_directive_text_passes(self) -> None:
        self.assertTrue(el.is_notice_item(_item("请交作业"), _Settings()))

    def test_notice_tags_pass(self) -> None:
        for tag in ("action", "academic", "notice"):
            with self.subTest(tag=tag):
                self.assertTrue(el.is_notice_item(_item("随便说说", tags=[tag]), _Settings()))

    def test_plain_chat_rejects(self) -> None:
        self.assertFalse(el.is_notice_item(_item("今天好热"), _Settings()))

    def test_non_text_message_is_treated_as_empty(self) -> None:
        self.assertFalse(el.is_notice_item({"message": object()}, _Settings()))


class TaskEligibleTests(unittest.TestCase):
    def test_quiet_group_drops_plain_chat(self) -> None:
        settings = _Settings(quiet_ids=["9"])
        self.assertFalse(el.is_task_eligible(_item("今天好热", group_id="9"), settings))

    def test_quiet_group_keeps_a_notice(self) -> None:
        # 安静群里先看 is_notice_item，再要紧急/待办类；「像通知但只是学业」仍不算待办。
        settings = _Settings(quiet_ids=["9"])
        academic = _item("明天考试", tags=["academic"], category="academic", group_id="9")
        self.assertTrue(el.is_notice_item(academic, settings))
        self.assertFalse(el.is_task_eligible(academic, settings))
        self.assertTrue(el.is_task_eligible(_item("明天考试", tags=["academic"], category="urgent", group_id="9"), settings))

    def test_colloquial_question_is_not_a_task(self) -> None:
        self.assertFalse(el.is_task_eligible(_item("有人知道食堂几点开吗？"), _Settings()))

    def test_urgent_or_action_category_is_enough(self) -> None:
        for category in ("urgent", "action"):
            with self.subTest(category=category):
                self.assertTrue(el.is_task_eligible(_item("随便说说", category=category), _Settings()))

    def test_action_or_deadline_is_enough_in_normal_groups(self) -> None:
        self.assertTrue(el.is_task_eligible(_item("随便说说", action="交表"), _Settings()))
        self.assertTrue(el.is_task_eligible(_item("随便说说", deadline="2026-11-28"), _Settings()))

    def test_plain_info_is_not_a_task(self) -> None:
        self.assertFalse(el.is_task_eligible(_item("今天好热"), _Settings()))

    def test_quiet_group_needs_category_or_a_directive_action(self) -> None:
        settings = _Settings(quiet_ids=["9"])
        self.assertFalse(el.is_task_eligible(_item("随便说说", action="交表", group_id="9"), settings))
        self.assertTrue(el.is_task_eligible(_item("请交表", action="交表", group_id="9"), settings))
        self.assertTrue(el.is_task_eligible(_item("明天考试", tags=["academic"], category="urgent", group_id="9"), settings))


if __name__ == "__main__":
    unittest.main()