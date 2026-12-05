# -*- coding: utf-8 -*-
"""event_extract 的最小测试：正向样本 + 负样本（时间/location/置信度）+ 模型兜底路径。"""

from __future__ import annotations

import datetime as dt
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from noticehub.domain.events import merge_extracted_event
from noticehub.ingest.event_extract import (
    CONFIDENCE_RANK,
    extract_events,
    extract_events_llm,
    extract_events_llm_status,
    merge_model_events,
)

NOW = dt.datetime(2026, 10, 23, 9, 0, 0)  # 周五
NOW_WED_EVENING = dt.datetime(2026, 11, 25, 20, 45, 0)  # 周三晚上

SETTINGS = SimpleNamespace(dashscope_api_key="sk-test")


def _reply(payload: str) -> mock.Mock:
    return mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=payload)


class ExtractEventsLlmTests(unittest.TestCase):
    """模型兜底路径：输出结构与规则路径一致，任何异常都不许抛出去。"""

    def test_model_reply_becomes_the_same_shape_as_the_rule_path(self) -> None:
        reply = (
            "```json\n"
            '[{"when_start": "2026-10-24T15:30:00", "when_end": null, "where": "A楼302", '
            '"what": "交实验报告", "confidence": "high"}]\n'
            "```"
        )
        with _reply(reply) as chat:
            got = extract_events_llm("实验报告记得交", SETTINGS, now=NOW)

        self.assertEqual(
            got,
            [
                {
                    "when_start": "2026-10-24T15:30:00",
                    "when_end": None,
                    "where": "A楼302",
                    "what": "交实验报告",
                    "confidence": "high",
                }
            ],
        )
        # 相对时间要靠调用方给的当前时间换算，提示词里必须带上它。
        self.assertIn("当前时间：2026-10-23 09:00", chat.call_args[0][1][1]["content"])

    def test_empty_array_reply_means_no_event(self) -> None:
        with _reply("[]"):
            self.assertEqual(extract_events_llm("这个项目需要大家配合", SETTINGS, now=NOW), [])

    def test_non_json_reply_returns_empty_list(self) -> None:
        with _reply("好的，我看看这段消息。"):
            self.assertEqual(extract_events_llm("实验报告记得交", SETTINGS, now=NOW), [])

    def test_missing_field_returns_empty_list(self) -> None:
        with _reply('[{"when_start": "2026-10-24T15:30:00", "what": "交实验报告"}]'):
            self.assertEqual(extract_events_llm("实验报告记得交", SETTINGS, now=NOW), [])

    def test_one_bad_entry_does_not_discard_the_others(self) -> None:
        # 第二条缺 when_end 键：只丢它自己，合规的那条必须留下。
        # 修复回路关掉（单发+丢弃的旧行为）；开着时的挽回行为由 ExtractEventsRepairTests 锁。
        reply = (
            '[{"when_start": "2026-10-24T15:30:00", "when_end": null, "where": "A楼302", '
            '"what": "交实验报告", "confidence": "high"}, '
            '{"when_start": "2026-10-25T09:00:00", "where": "B楼201", '
            '"what": "补交实验报告", "confidence": "medium"}]'
        )
        settings = SimpleNamespace(dashscope_api_key="sk-test", llm_events_repair_enabled=False)
        with _reply(reply):
            got = extract_events_llm("两份实验报告都要交", settings, now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(
            got[0],
            {
                "when_start": "2026-10-24T15:30:00",
                "when_end": None,
                "where": "A楼302",
                "what": "交实验报告",
                "confidence": "high",
            },
        )

    def test_schema_is_sent_to_the_model_as_strict_array(self) -> None:
        with _reply("[]") as chat:
            extract_events_llm("这个项目需要大家配合", SETTINGS, now=NOW)
        fmt = chat.call_args.kwargs["response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertIs(fmt["json_schema"]["strict"], True)
        schema = fmt["json_schema"]["schema"]
        self.assertEqual(schema["type"], "array")
        self.assertEqual(
            schema["items"]["required"],
            ["when_start", "when_end", "where", "what", "confidence"],
        )
        self.assertFalse(schema["items"]["additionalProperties"])
        self.assertEqual(
            schema["items"]["properties"]["when_start"]["type"], ["string", "null"]
        )
        self.assertEqual(
            schema["items"]["properties"]["confidence"]["enum"],
            ["low", "medium", "high"],
        )

    def test_unparseable_time_returns_empty_list(self) -> None:
        reply = (
            '[{"when_start": "下周三前后", "when_end": null, "where": "", '
            '"what": "交实验报告", "confidence": "medium"}]'
        )
        with _reply(reply):
            self.assertEqual(extract_events_llm("实验报告记得交", SETTINGS, now=NOW), [])

    def test_model_error_returns_empty_list_instead_of_raising(self) -> None:
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", side_effect=RuntimeError("超时")
        ):
            self.assertEqual(extract_events_llm("实验报告记得交", SETTINGS, now=NOW), [])

    def test_blank_text_does_not_touch_the_model(self) -> None:
        with mock.patch("noticehub.ingest.event_extract.chat_completion") as chat:
            self.assertEqual(extract_events_llm("   ", SETTINGS, now=NOW), [])
        self.assertEqual(chat.call_count, 0)


class ExtractEventsLlmStatusTests(unittest.TestCase):
    """「模型没答」与「模型说没有事件」必须分得开。

    前者要留一条原因给页面，后者是正常结果、一个字都不能报错——把「没有」误报成故障，
    用户就会去修一个根本没坏的东西。
    """

    SETTINGS = SimpleNamespace(
        dashscope_api_key="sk-test",
        dashscope_endpoint="http://llm.local/v1/chat/completions",
        dashscope_model="qwen3.5:9b",
        llm_max_retries=0,
        llm_retry_backoff=0.0,
    )

    @staticmethod
    def _thinking_reply(thinking: str) -> mock.Mock:
        """本机推理模型的真实回包形状：content 空，正文全在 thinking 里。"""
        reply = mock.MagicMock()
        reply.__enter__.return_value = reply
        reply.read.return_value = json.dumps(
            {"choices": [{"message": {"content": "", "thinking": thinking}}]},
            ensure_ascii=False,
        ).encode("utf-8")
        return reply

    def test_events_are_read_from_the_thinking_field(self) -> None:
        thinking = (
            '[{"when_start": "2026-10-24T15:30:00", "when_end": null, "where": "A楼302", '
            '"what": "交实验报告", "confidence": "high"}]'
        )
        with mock.patch(
            "noticehub.ingest.attachments.urllib.request.urlopen",
            return_value=self._thinking_reply(thinking),
        ) as opened:
            events, error = extract_events_llm_status("实验报告记得交", self.SETTINGS, now=NOW)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(error, "")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["when_start"], "2026-10-24T15:30:00")
        self.assertEqual(events[0]["where"], "A楼302")

    def test_failures_leave_a_reason_instead_of_a_silent_empty_list(self) -> None:
        cases = {
            "抛错": mock.patch(
                "noticehub.ingest.event_extract.chat_completion",
                side_effect=RuntimeError("模型超时"),
            ),
            "空串": _reply(""),
            "不是数组": _reply("好的，我看看"),
        }
        for label, patcher in cases.items():
            with self.subTest(label=label), patcher:
                events, error = extract_events_llm_status("实验报告记得交", SETTINGS, now=NOW)
                self.assertEqual(events, [])
                self.assertTrue(error, "%s 这种情况必须给出原因" % label)

    def test_the_reason_carries_the_original_text(self) -> None:
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=RuntimeError("模型超时"),
        ):
            _events, error = extract_events_llm_status("实验报告记得交", SETTINGS, now=NOW)
        self.assertIn("模型超时", error)

    def test_empty_array_means_no_event_instead_of_a_failure(self) -> None:
        with _reply("[]"):
            events, error = extract_events_llm_status("这个项目需要大家配合", SETTINGS, now=NOW)
        self.assertEqual(events, [])
        self.assertEqual(error, "")

    def test_status_helper_keeps_the_old_contract(self) -> None:
        # 老入口仍然是「失败就给空列表、不抛」：调用方一个字节都不用改。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=RuntimeError("模型超时"),
        ):
            self.assertEqual(extract_events_llm("实验报告记得交", SETTINGS, now=NOW), [])

    @staticmethod
    def _one_event(**overrides) -> str:
        event = {
            "when_start": None,
            "when_end": None,
            "where": "",
            "what": "带上标准答案",
            "confidence": "low",
        }
        event.update(overrides)
        return json.dumps([event], ensure_ascii=False)

    def test_a_far_off_year_is_dropped_instead_of_landing_in_the_todo(self) -> None:
        # 真事：原文「改在月底二十八号」，模型给 2023-12-28 12:00。新契约（LC-02）：
        # 模型编的年份被超窗闸门丢弃（error 留痕），规则侧确定性推算的锚点
        # 2026-11-28T23:59 回填——绝不许 2023-12 进待办，也不许把正确锚点丢掉。
        text = "那份期中卷子改在月底二十八号，位置挪到行政那边三层最里头那间资料室"
        with _reply(
            self._one_event(
                when_start="2023-12-28T12:00:00",
                where="行政那边三层最里头那间资料室",
                what="那份期中卷子改在月底二十八号",
            )
        ):
            events, error = extract_events_llm_status(text, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["when_start"], "2026-11-28T23:59:00")
        self.assertIsNone(events[0]["when_end"])
        self.assertEqual(events[0]["where"], "行政那边三层最里头那间资料室")
        self.assertIn("离现在太远", error)

    def test_a_bare_day_of_month_never_keeps_a_wrong_year(self) -> None:
        # 「月底二十八号」只有日序：模型猜的 2023-12 不可信，被闸门丢弃；
        # 规则锚点 2026-11-28T23:59 回填（LC-02 新契约），丢弃事实仍要留痕。
        text = "改在月底二十八号，位置挪到资料室"
        with _reply(
            self._one_event(
                when_start="2023-12-28T12:00:00", where="资料室", what="改在月底二十八号"
            )
        ):
            events, error = extract_events_llm_status(text, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["when_start"], "2026-11-28T23:59:00")
        self.assertTrue(error)

    def test_a_fabricated_clock_comes_back_to_the_period_default(self) -> None:
        # 原文只有「上午」，模型却报了 12:00：按规则路径的口径落回时段默认 9 点。
        text = "明天上午到实验楼305集合"
        with _reply(self._one_event(when_start="2026-11-26T12:00:00", where="实验楼305")):
            events, _error = extract_events_llm_status(text, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(events[0]["when_start"], "2026-11-26T09:00:00")

    def test_a_fabricated_clock_on_a_deadline_sentence_becomes_2359(self) -> None:
        text = "报名表明天中午前交给学委"
        with _reply(self._one_event(when_start="2026-11-26T12:00:00", where="学委")):
            events, _error = extract_events_llm_status(text, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(events[0]["when_start"], "2026-11-26T23:59:00")

    def test_a_clock_written_in_the_message_is_kept_as_is(self) -> None:
        text = "明天下午三点在教学楼201答辩"
        with _reply(self._one_event(when_start="2026-11-26T15:00:00", where="教学楼201")):
            events, error = extract_events_llm_status(text, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(events[0]["when_start"], "2026-11-26T15:00:00")
        self.assertEqual(error, "")


class ExtractEventsReplyShapesTests(unittest.TestCase):
    """模型回包的形状千奇百怪：围栏包着、被截断、正文里还夹着别的方括号。

    这些形状以前会被贪婪 regex 整批丢掉（KS-01 dim_ag「不是JSON数组」高频、
    dim_h 截断样本 0 条有效），所以这里锁的是「照样能取到那条事件」，不是只断言不报错。
    """

    TEXT = "那份期中卷改在月底二十八号，位置挪到行政那边三层最里头那间资料室"

    # 修复回路（KS-T3 的活）在这一组里关掉：只量「回包形状救不救得回来」，
    # 免得第二次请求用同一段截断文本再答一遍，把条数搅乱。
    SETTINGS = SimpleNamespace(dashscope_api_key="sk-test", llm_events_repair_enabled=False)

    @staticmethod
    def _entry(**overrides) -> dict:
        entry = {
            "when_start": None,
            "when_end": None,
            "where": "行政那边三层最里头那间资料室",
            "what": "那份期中卷改在月底二十八号",
            "confidence": "high",
        }
        entry.update(overrides)
        return entry

    def test_a_fenced_reply_is_read(self) -> None:
        reply = "核对完成，结果如下：\n```json\n%s\n```\n以上。" % json.dumps(
            [self._entry()], ensure_ascii=False
        )
        with _reply(reply):
            events, error = extract_events_llm_status(self.TEXT, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["where"], "行政那边三层最里头那间资料室")
        self.assertEqual(error, "")

    def test_a_truncated_reply_still_yields_the_complete_entry(self) -> None:
        # 模型被 max_tokens 截断的真实形状：数组和第二个条目都断了。
        reply = json.dumps([self._entry()], ensure_ascii=False)[:-1] + ',{"when_start":"2026-11-28T16'
        with _reply(reply):
            events, _error = extract_events_llm_status(self.TEXT, self.SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["where"], "行政那边三层最里头那间资料室")
        self.assertEqual(events[0]["what"], "那份期中卷改在月底二十八号")
        # 半截那条只有 when_start、缺其余字段：字段校验把它挡在待办之外，
        # 不许混进结果里（它在 _llm_event 里是「不合规」，由修复回路那一单管账）。
        self.assertNotIn("2026-11-28T16", json.dumps(events, ensure_ascii=False))

    def test_prose_brackets_do_not_hide_the_array(self) -> None:
        reply = "见[注] 与 [1]：\n%s" % json.dumps([self._entry()], ensure_ascii=False)
        with _reply(reply):
            events, _error = extract_events_llm_status(self.TEXT, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["where"], "行政那边三层最里头那间资料室")

    def test_a_reply_without_any_array_still_leaves_a_reason(self) -> None:
        with _reply("好的，我看看"):
            events, error = extract_events_llm_status(self.TEXT, SETTINGS, now=NOW_WED_EVENING)

        self.assertEqual(events, [])
        self.assertTrue(error)


class ExtractEventsRepairTests(unittest.TestCase):
    """定点修复回路：坏条目只重问一次，好条目一个字不动，失败静默降级。"""

    GOOD_ENTRY = {
        "when_start": "2026-10-24T15:30:00",
        "when_end": None,
        "where": "A楼302",
        "what": "交实验报告",
        "confidence": "high",
    }
    # 缺 when_end / where / confidence 三个键：_llm_event 判不合规。
    BAD_ENTRY = {"when_start": "2026-10-25T09:00:00", "what": "补交实验报告"}
    FIXED_ENTRY = {
        "when_start": "2026-10-25T09:00:00",
        "when_end": None,
        "where": "B楼201",
        "what": "补交实验报告",
        "confidence": "medium",
    }

    @classmethod
    def _first_reply(cls) -> str:
        return json.dumps([cls.GOOD_ENTRY, cls.BAD_ENTRY], ensure_ascii=False)

    @staticmethod
    def _fixed_reply() -> str:
        return json.dumps([ExtractEventsRepairTests.FIXED_ENTRY], ensure_ascii=False)

    def test_bad_entry_is_repaired_with_exactly_one_extra_call(self) -> None:
        # 一好一坏 → 恰好调 2 次，两条都在结果里（挽回成功）。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), self._fixed_reply()],
        ) as chat:
            events, error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(chat.call_count, 2)
        self.assertEqual(len(events), 2)
        self.assertEqual(error, "")
        self.assertEqual(
            [event["when_start"] for event in events],
            ["2026-10-24T15:30:00", "2026-10-25T09:00:00"],
        )

    def test_good_entries_stay_verbatim_and_only_bad_ones_are_resent(self) -> None:
        # 第二发只带坏条目原文；好条目的内容在修复前后逐字不变。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), self._fixed_reply()],
        ) as chat:
            events, _error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        good = next(event for event in events if event["where"] == "A楼302")
        self.assertEqual(good, self.GOOD_ENTRY)
        second_messages = chat.call_args_list[1][0][1]
        user_content = second_messages[1]["content"]
        self.assertIn(json.dumps([self.BAD_ENTRY], ensure_ascii=False), user_content)
        self.assertNotIn("A楼302", user_content)
        self.assertIn("两份实验报告都要交", user_content)
        kwargs = chat.call_args_list[1].kwargs
        self.assertEqual(kwargs["max_tokens"], 300)
        self.assertLessEqual(kwargs["timeout"], 15)
        self.assertEqual(kwargs["min_timeout"], 0)
        self.assertIs(kwargs["thinking_fallback"], True)
        self.assertEqual(
            kwargs["response_format"]["json_schema"]["name"], "event_list"
        )

    def test_repair_still_bad_keeps_good_and_reports_a_distinct_reason(self) -> None:
        # 修复仍坏 → 好的留、坏的丢，error 能看出是「修复后仍不合规」。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), json.dumps([self.BAD_ENTRY], ensure_ascii=False)],
        ) as chat:
            events, error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(chat.call_count, 2)
        self.assertEqual(events, [self.GOOD_ENTRY])
        self.assertIn("修复后仍不合规", error)

    def test_all_bad_and_repair_still_bad_reports_both_reasons(self) -> None:
        # 全坏 + 修复仍坏：三态契约的「没答成」分支要同时带上两层原因。
        first = json.dumps([self.BAD_ENTRY], ensure_ascii=False)
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[first, first],
        ) as chat:
            events, error = extract_events_llm_status("补交实验报告", SETTINGS, now=NOW)

        self.assertEqual(chat.call_count, 2)
        self.assertEqual(events, [])
        self.assertIn("都不合规范", error)
        self.assertIn("修复后仍不合规", error)

    def test_no_budget_left_never_sends_the_second_call(self) -> None:
        # model_budget<=0 → 不发第二发（首答本身照走，调用次数==1）。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), self._fixed_reply()],
        ) as chat:
            events, error = extract_events_llm_status(
                "两份实验报告都要交", SETTINGS, now=NOW, model_budget=0.0
            )

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(events, [self.GOOD_ENTRY])
        self.assertEqual(error, "")

    def test_budget_too_small_for_one_repair_call_never_sends_it(self) -> None:
        # 剩余额度不足一次修复调用（15 秒）就不发：第二发内部还有重试和退避，
        # 光压 urlopen 超时兜不住总预算，宁可丢弃坏条目也不许突破调用方给的额度。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), self._fixed_reply()],
        ) as chat:
            events, error = extract_events_llm_status(
                "两份实验报告都要交", SETTINGS, now=NOW, model_budget=5.0
            )

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(events, [self.GOOD_ENTRY])
        self.assertEqual(error, "")

    def test_repair_failure_degrades_to_the_first_answer(self) -> None:
        # 第二发抛异常 → 静默降级回首答结果，不整批丢，原因记进 error。
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), RuntimeError("修复超时")],
        ) as chat:
            events, error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(chat.call_count, 2)
        self.assertEqual(events, [self.GOOD_ENTRY])
        self.assertIn("修复请求失败", error)
        self.assertIn("修复超时", error)

    def test_switch_off_behaves_exactly_like_the_single_shot_path(self) -> None:
        # 开关关掉 → 只调一次，行为与单发+丢弃逐字相同。
        settings = SimpleNamespace(dashscope_api_key="sk-test", llm_events_repair_enabled=False)
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[self._first_reply(), self._fixed_reply()],
        ) as chat:
            events, error = extract_events_llm_status("两份实验报告都要交", settings, now=NOW)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(events, [self.GOOD_ENTRY])
        self.assertEqual(error, "")

    # —— 修复答复按 entry_id 对齐（KS-T3）：模型少返/乱序/重复 id 都不许错位 ——

    @staticmethod
    def _bad(what: str) -> dict:
        # 缺 when_end / where / confidence 三个键：_llm_event 判不合规。
        return {"when_start": "2026-10-25T09:00:00", "what": what}

    @staticmethod
    def _fixed(entry_id: str, what: str, where: str) -> dict:
        return {
            "entry_id": entry_id,
            "when_start": "2026-10-25T09:00:00",
            "when_end": None,
            "where": where,
            "what": what,
            "confidence": "medium",
        }

    def test_out_of_order_repair_is_aligned_by_entry_id(self) -> None:
        # 三条坏条目，模型按 3/1/2 乱序返回：每条修复必须回到自己那条上。
        bads = [self._bad("补交甲"), self._bad("补交乙"), self._bad("补交丙")]
        first = json.dumps([self.GOOD_ENTRY, *bads], ensure_ascii=False)
        second = json.dumps(
            [
                self._fixed("3", "补交丙", "C楼303"),
                self._fixed("1", "补交甲", "A楼101"),
                self._fixed("2", "补交乙", "B楼202"),
            ],
            ensure_ascii=False,
        )
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[first, second],
        ):
            events, error = extract_events_llm_status("三份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(error, "")
        self.assertEqual(len(events), 4)
        mapping = {event["what"]: event["where"] for event in events}
        self.assertEqual(
            mapping,
            {
                "交实验报告": "A楼302",
                "补交甲": "A楼101",
                "补交乙": "B楼202",
                "补交丙": "C楼303",
            },
        )

    def test_partial_repair_only_repairs_the_entries_it_returned(self) -> None:
        # 两条坏条目，模型只回报了 entry_id=2：只修这一条，另一条照旧丢弃，不许被顶替。
        first = json.dumps([self._bad("补交甲"), self._bad("补交乙")], ensure_ascii=False)
        second = json.dumps([self._fixed("2", "补交乙", "B楼202")], ensure_ascii=False)
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[first, second],
        ):
            events, error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(
            events,
            [
                {
                    "when_start": "2026-10-25T09:00:00",
                    "when_end": None,
                    "where": "B楼202",
                    "what": "补交乙",
                    "confidence": "medium",
                }
            ],
        )
        self.assertIn("修复后仍不合规", error)

    def test_duplicated_entry_id_is_dropped_instead_of_falling_back_to_position(self) -> None:
        # 两条都写 entry_id=1：撞车即不可信，两条都作废；绝不按位置把第一条贴上去。
        first = json.dumps([self._bad("补交甲"), self._bad("补交乙")], ensure_ascii=False)
        second = json.dumps(
            [self._fixed("1", "补交甲", "A楼101"), self._fixed("1", "补交乙", "B楼202")],
            ensure_ascii=False,
        )
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[first, second],
        ):
            events, error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(events, [])
        self.assertIn("entry_id 撞车", error)

    def test_repair_reply_without_entry_id_needs_matching_counts(self) -> None:
        # 老后端不认 entry_id：条数与坏条目相等才按位置兜底，少一条就整批丢弃并写明原因。
        first = json.dumps([self._bad("补交甲"), self._bad("补交乙")], ensure_ascii=False)
        short = json.dumps(
            [{"when_start": "2026-10-25T09:00:00", "where": "A楼101", "what": "补交甲"}],
            ensure_ascii=False,
        )
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[first, short],
        ):
            events, error = extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        self.assertEqual(events, [])
        self.assertIn("无法对齐", error)

    def test_repair_prompt_declares_entry_ids_and_keeps_the_array_verbatim(self) -> None:
        # 契约：JSON 数组逐字不变（旧断言依赖它），id 只在 prompt 文本里声明。
        bads = [self._bad("补交甲"), self._bad("补交乙")]
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion",
            side_effect=[
                json.dumps(bads, ensure_ascii=False),
                json.dumps([self._fixed("1", "补交甲", "A楼101")], ensure_ascii=False),
            ],
        ) as chat:
            extract_events_llm_status("两份实验报告都要交", SETTINGS, now=NOW)

        user_content = chat.call_args_list[1][0][1][1]["content"]
        self.assertIn(json.dumps(bads, ensure_ascii=False), user_content)
        self.assertIn("entry_id", user_content)
        schema = chat.call_args_list[1].kwargs["response_format"]
        self.assertEqual(schema["json_schema"]["name"], "event_list")
        self.assertIn(
            "entry_id", schema["json_schema"]["schema"]["items"]["required"]
        )


class ExtractEventsTests(unittest.TestCase):
    def test_full_sentence(self):
        got = extract_events("明天下午三点半在A楼302开会", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["when_start"], "2026-10-24T15:30:00")
        self.assertIsNone(got[0]["when_end"])
        self.assertEqual(got[0]["where"], "A楼302")
        self.assertEqual(got[0]["what"], "在A楼302开会")
        self.assertEqual(got[0]["confidence"], "high")

    def test_weekday_morning(self):
        got = extract_events("下周一早上8点集合", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["when_start"], "2026-10-26T08:00:00")
        self.assertIsNone(got[0]["where"])

    def test_deadline_end_of_day(self):
        got = extract_events("本周五前交作业", now=NOW)
        self.assertEqual(got[0]["when_start"], "2026-10-23T23:59:00")

    def test_clock_range(self):
        got = extract_events("明天上午10点到11点半在会议室开会", now=NOW)
        self.assertEqual(got[0]["when_start"], "2026-10-24T10:00:00")
        self.assertEqual(got[0]["when_end"], "2026-10-24T11:30:00")

    def test_month_day(self):
        got = extract_events("11月3号下午2点在报告厅开答辩会", now=NOW)
        self.assertEqual(got[0]["when_start"], "2026-11-03T14:00:00")

    def test_month_day_rollforward(self):
        got = extract_events("1月5号上午9点体检", now=NOW)
        self.assertEqual(got[0]["when_start"], "2027-01-05T09:00:00")

    def test_clock_only_passed_goes_next_day(self):
        got = extract_events("早上8点集合", now=NOW)
        self.assertEqual(got[0]["when_start"], "2026-10-24T08:00:00")

    def test_place_only_low_confidence(self):
        got = extract_events("在302教室", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["confidence"], "low")
        self.assertIsNone(got[0]["when_start"])

    def test_place_keeps_only_the_place_name(self):
        # 尾正则会连动词短语一起吃进 place：剥到「行政楼302」为止。
        got = extract_events("材料放在行政楼302，自己去拿。", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["where"], "行政楼302")
        self.assertEqual(got[0]["confidence"], "low")
        self.assertIsNone(got[0]["when_start"])

    def test_place_starting_with_zai_is_not_trimmed(self):
        # 「在职硕士楼」的「在」是地名的一部分，不是介词：不许剥成「职硕士楼」。
        got = extract_events("材料放到在职硕士楼收发室", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertIn("在职硕士楼", got[0]["where"])
        self.assertNotEqual(got[0]["where"], "职硕士楼")

    def test_place_ending_in_a_dorm_word_is_found(self):
        # 尾表缺「公寓」时整条事件都抽不到。
        got = extract_events("东西放在留学生公寓前台", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["where"], "留学生公寓前台")

    def test_place_lead_never_eats_the_place_itself(self):
        # EVT-27 回归：这 9 例原本就抽对了，改动后必须逐字不变。
        cases = {
            "材料放在行政楼302，自己去拿。": "行政楼302",
            "在图书馆留在门口，记得取。": "门口",
            "下午在图书馆开会。": "图书馆",
            "三点半在教学楼201集合。": "教学楼201",
            "把报告放在实验楼305。": "实验楼305",
            "十点到行政楼签到。": "行政楼",
            "快递留在门口了。": "门口",
            "样品置于会议中心前台。": "会议中心前台",
            "展板摆在大厅入口。": "大厅入口",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = extract_events(text, now=NOW)
                self.assertEqual(len(got), 1, text)
                self.assertEqual(got[0]["where"], want)

    def test_place_with_a_verb_does_not_lose_its_first_char(self):
        # 「在职硕士楼302开会」走的是动作分支，那条分支也不许把「在」当介词剥掉。
        got = extract_events("在职硕士楼302开会", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["where"], "在职硕士楼302")

    def test_place_suffixes_chain_together(self):
        # 后缀是择一匹配，「宿舍」命中就停会丢掉后面的「楼门口」。
        got = extract_events("东西放在宿舍楼门口", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["where"], "宿舍楼门口")

    def test_place_without_a_preposition_drops_the_verb(self):
        # 「送驿站」没有介词，光一个位移动词也要剥掉，不能整句当地点。
        got = extract_events("把材料送驿站", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["where"], "驿站")

    def test_relative_time_word_is_not_a_place(self):
        # 「在下周开会」的「下周」是时间，不能当地点。
        self.assertEqual(extract_events("在下周开会", now=NOW), [])

    def test_place_corner_cases_keep_their_exact_value(self):
        # EVT-28 边角探针的六例，逐字锁住，别再被下次调正则改坏。
        cases = {
            "在职硕士楼302开会": "在职硕士楼302",
            "在职硕士楼收发室领材料": "在职硕士楼收发室",
            "东西放在宿舍楼门口": "宿舍楼门口",
            "到留学生公寓报到": "留学生公寓",
            "把材料送驿站": "驿站",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = extract_events(text, now=NOW)
                self.assertEqual(len(got), 1, text)
                self.assertEqual(got[0]["where"], want)
        # 反例：介词后面接的是时间词，整条不当地点。
        self.assertEqual(extract_events("在下周开会", now=NOW), [])

    def test_place_with_two_verbs_takes_the_last_one(self):
        # 「搬到实验楼然后放在402教室」有两个候选，最后一个才是落点，房间号不许丢。
        got = extract_events("把投影仪搬到实验楼然后放在402教室。", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["where"], "402教室")

    def test_a_past_message_still_produces_no_event(self):
        # 同一句加了「昨天」是已经发生过的事：地点也算得出来，但整条仍然不抽（宁漏不错）。
        self.assertEqual(extract_events("昨天把投影仪搬到实验楼然后放在402教室。", now=NOW), [])

    def test_min_level_filters_low(self):
        self.assertEqual(extract_events("在302教室", now=NOW, min_level="medium"), [])

    def test_chinese_clock_and_period(self):
        got = extract_events("明天晚上八点半在食堂聚餐", now=NOW)
        self.assertEqual(got[0]["when_start"], "2026-10-24T20:30:00")

    def test_negative_past(self):
        self.assertEqual(extract_events("上次开会说了这件事", now=NOW), [])

    def test_negative_question(self):
        self.assertEqual(extract_events("明天几点开会？", now=NOW), [])

    def test_negative_plain_text(self):
        self.assertEqual(extract_events("这个项目需要大家配合", now=NOW), [])

    def test_word_after_event_date_keeps_closest_time(self):
        got = extract_events("今天下午三点后到办公室找我", now=NOW)
        self.assertEqual(got[0]["when_start"], "2026-10-23T15:00:00")

    def test_end_only_clock(self):
        got = extract_events("明天到5点结束培训", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["when_start"], "2026-10-24T09:00:00")
        self.assertEqual(got[0]["when_end"], "2026-10-24T17:00:00")
        self.assertIsNone(got[0]["where"])

    def test_clock_range_with_end_marker(self):
        got = extract_events("明天9点到5点结束培训", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["when_start"], "2026-10-24T09:00:00")
        self.assertEqual(got[0]["when_end"], "2026-10-24T17:00:00")
        self.assertIsNone(got[0]["where"])

    def test_weekday_range_with_place(self):
        got = extract_events("下周三10点至12点在B楼201开会", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["when_start"], "2026-10-28T10:00:00")
        self.assertEqual(got[0]["when_end"], "2026-10-28T12:00:00")
        self.assertEqual(got[0]["where"], "B楼201")

    def test_afternoon_range_no_date(self):
        got = extract_events("下午两点到四点半审核", now=NOW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["when_start"], "2026-10-23T14:00:00")
        self.assertEqual(got[0]["when_end"], "2026-10-23T16:30:00")
        self.assertIsNone(got[0]["where"])

    def test_next_week_weekday_is_not_today(self):
        # 「下周三」以前掉进「裸周X取最近一次」，被算成今天；错时间比没时间更糟。
        got = extract_events(
            "各位同学，那个实验报告的纸质版记得带来，下周三上课的时候我要收，别又忘了。",
            now=NOW_WED_EVENING,
        )
        self.assertEqual(got[0]["when_start"], "2026-12-02T09:00:00")

    def test_period_word_without_clock_sets_the_hour(self):
        got = extract_events(
            "提醒一下，班会挪到后天傍晚了，还是原来那间教室，人到齐就开始。",
            now=NOW_WED_EVENING,
        )
        self.assertEqual(got[0]["when_start"], "2026-11-27T18:00:00")

    def test_pronoun_place_is_not_a_place(self):
        self.assertEqual(extract_events("还是原来那间教室，人到齐就开始", now=NOW), [])

    def test_no_store_side_effects(self):
        # 只验证模块未引用 store/summarizer（守边界用，正常应通过）。
        import noticehub.ingest.event_extract as module
        with open(module.__file__, encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("import store", source)
        self.assertNotIn("from .store", source)


class MergeModelEventsOrderTests(unittest.TestCase):
    """规则底座必须排在模型 extras 之前，否则 domain 层会把模型地点写成 condition。"""

    REFERENCE = dt.datetime(2026, 11, 26, 1, 20, 0)

    def test_rule_event_stays_first_so_condition_keeps_its_place(self):
        rule = extract_events("答辩当天到报告厅签到，别迟到。", now=self.REFERENCE, min_level="low")
        self.assertEqual([event["where"] for event in rule], ["报告厅"])
        modeled = [
            {
                "when_start": "2026-11-30T09:00:00",
                "when_end": None,
                "where": "大厅",
                "what": "签到",
                "confidence": "high",
            }
        ]
        merged = merge_model_events(rule, modeled)
        self.assertEqual([event["where"] for event in merged], ["报告厅", "大厅"])
        self.assertIsNone(merged[0]["when_start"])
        self.assertEqual(merged[1]["when_start"], "2026-11-30T09:00:00")

        item = {}
        merge_extracted_event(item, merged, confidence_rank=CONFIDENCE_RANK)
        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertEqual(item["details"], ["地点：报告厅", "地点：大厅"])

    def test_deadline_still_takes_the_earliest_among_rule_events(self):
        rule = [
            {
                "when_start": "2026-11-30T09:00:00",
                "when_end": None,
                "where": "行政楼302",
                "what": "交材料",
                "confidence": "high",
            },
            {
                "when_start": "2026-11-27T23:59:00",
                "when_end": None,
                "where": "报告厅",
                "what": "开会",
                "confidence": "high",
            },
        ]
        modeled = [{"when_start": None, "when_end": None, "where": "大厅", "what": "", "confidence": "low"}]
        merged = merge_model_events(rule, modeled)
        self.assertEqual(
            [event.get("when_start") for event in merged],
            ["2026-11-27T23:59:00", "2026-11-30T09:00:00", None],
        )
        item = {}
        merge_extracted_event(item, merged, confidence_rank=CONFIDENCE_RANK)
        self.assertEqual(item["deadline_dt"], dt.datetime(2026, 11, 27, 23, 59, 0))
        # 底座内部仍按时间排（最近的一条当主条），模型的地点排到最后。
        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertEqual(item["details"], ["地点：报告厅", "地点：行政楼302", "地点：大厅"])


class Lc02FieldQualityTests(unittest.TestCase):
    """LC-02：口语钟点、月底/裸日序截止、地点尾缀截断——每条锁住原来的失败路径。"""

    REFERENCE = dt.datetime(2026, 11, 26, 1, 20, 0)  # 周四凌晨，与探针同锚点

    def test_numbered_attachments_and_first_chance_are_not_clock_times(self):
        for text in ("收到消息会第一时间通知", "[文件]附件1：报名名单.xlsx"):
            with self.subTest(text=text):
                self.assertEqual(extract_events(text, now=self.REFERENCE), [])

        events = extract_events("明天凌晨一点在会议室集合", now=self.REFERENCE)
        self.assertEqual(events[0]["when_start"], "2026-11-27T01:00:00")

    def test_colloquial_zao_ba_is_eight_oclock(self):
        # 「早八」原来不命中 _CLOCK_RE，整句只剩「九点」的错时间或没时间。
        got = extract_events("明天早八在B楼105上课，别迟到", now=self.REFERENCE)
        self.assertEqual(got[0]["when_start"], "2026-11-27T08:00:00")
        self.assertEqual(got[0]["where"], "B楼105")

    def test_zao_shang_bu_shi_kouyu_clock(self):
        # 「早上」不是「早+数字」，不许把「上」当钟点；无钟点时保持原行为。
        got = extract_events("明天早上在食堂门口集合", now=self.REFERENCE)
        self.assertEqual(got[0]["when_start"], "2026-11-27T09:00:00")

    def test_month_end_deadline_lands_on_last_day_2359(self):
        # 「月底前」原来抽不到日期（start=None），现在落当月末 23:59。
        got = extract_events("月底前把课程论文交给任课老师", now=self.REFERENCE)
        self.assertEqual(got[0]["when_start"], "2026-11-30T23:59:00")

    def test_month_end_with_day_number_takes_the_day(self):
        # 「月底二十八号」应落 28 日，不是月末 30 日。
        got = extract_events("材料改在月底二十八号前提交", now=self.REFERENCE)
        self.assertEqual(got[0]["when_start"], "2026-11-28T23:59:00")

    def test_bare_day_of_month_before_deadline(self):
        # 「二十八号之前」原来没有月日写法就抽不到；双闸后落本月 28 日。
        got = extract_events("二十八号之前把表交上来", now=self.REFERENCE)
        self.assertEqual(got[0]["when_start"], "2026-11-28T23:59:00")

    def test_bare_day_already_passed_rolls_next_month(self):
        # 今天 26 号，「五号之前」已过 → 滚到下月 5 日，不许落过去。
        got = extract_events("五号之前把材料交齐", now=self.REFERENCE)
        self.assertEqual(got[0]["when_start"], "2026-12-05T23:59:00")

    def test_building_number_is_not_a_date(self):
        # 「3号楼」是房号不是日期：没有别的日期时不许凭空造出 3 号。
        got = extract_events("材料放在3号楼门口", now=self.REFERENCE)
        self.assertEqual(len(got), 1)
        self.assertIsNone(got[0]["when_start"])
        self.assertEqual(got[0]["where"], "3号楼门口")

    def test_room_number_after_space_is_kept(self):
        # 「学院楼 302」的空格原来把房号切掉，只剩「学院楼」。
        got = extract_events("材料放在学院楼 302，自己去拿。", now=self.REFERENCE)
        self.assertEqual(got[0]["where"], "学院楼 302")

    def test_place_suffix_mailbox_and_water_room(self):
        # 后缀链原来不含「邮箱/水房」，整串被截成前半截。
        got = extract_events("纸质版放办公室邮箱", now=self.REFERENCE)
        self.assertEqual(got[0]["where"], "办公室邮箱")
        got = extract_events("钥匙放在宿舍楼水房", now=self.REFERENCE)
        self.assertEqual(got[0]["where"], "宿舍楼水房")

    def test_dorm_downstairs_courier_point_full_name(self):
        # 验工2 实测缺陷：「宿舍楼下快递点」原来给「下快递点」。
        got = extract_events("材料放到宿舍楼下快递点", now=self.REFERENCE)
        self.assertEqual(got[0]["where"], "宿舍楼下快递点")

    def test_activity_center_hall_full_name(self):
        # 「大学生活动中心」原来被截成「大学生」。
        got = extract_events("下周三晚七点在大学生活动中心报告厅讲座", now=self.REFERENCE)
        self.assertEqual(got[0]["where"], "大学生活动中心报告厅")

    def test_letter_building_with_space_is_kept(self):
        # 「B 楼 105」的空格原来让尾正则整个失配，where=None。
        got = extract_events(
            "明天早八的课调到 B 楼 105，记得带实验报告，不带的算缺交。", now=self.REFERENCE
        )
        self.assertEqual(got[0]["when_start"], "2026-11-27T08:00:00")
        self.assertEqual(got[0]["where"], "B 楼 105")

    def test_action_branch_fragment_is_not_a_place(self):
        # 「调到 B」被动作分支当成地点（到+B+动词），必须让位给尾正则的全串。
        got = extract_events("投影仪调到 B 楼 105 上课", now=self.REFERENCE)
        self.assertEqual(got[0]["where"], "B 楼 105")


class Fw01AnchorOverrideTests(unittest.TestCase):
    """FW-01 R1：规则时间锚点注入 + what 相似度配对覆盖——每条锁住一个失败路径。"""

    REFERENCE = dt.datetime(2026, 11, 26, 1, 20, 0)  # 周四凌晨，与探针同锚点
    SETTINGS = SimpleNamespace(
        dashscope_api_key="sk-test",
        dashscope_endpoint="http://llm.local/v1/chat/completions",
        dashscope_model="qwen3.5:9b",
        llm_max_retries=0,
        llm_retry_backoff=0.0,
    )

    def test_nonempty_anchor_overrides_wrong_model_date(self):
        # 「这周六」模型算成 12-05（下周六）；规则锚点 11-28 必须覆盖回来。
        text = "这周六上午九点半志愿者活动在图书馆门口集合，名单里同学别迟到。"
        reply = json.dumps(
            [
                {
                    "when_start": "2026-12-05T09:30:00",
                    "when_end": None,
                    "where": "图书馆门口",
                    "what": "志愿者活动集合",
                    "confidence": "high",
                }
            ],
            ensure_ascii=False,
        )
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as chat:
            events, error = extract_events_llm_status(
                text, self.SETTINGS, now=self.REFERENCE
            )
        self.assertEqual(error, "")
        self.assertEqual(events[0]["when_start"], "2026-11-28T09:30:00")
        user_content = chat.call_args[0][1][1]["content"]
        self.assertIn("时间锚点", user_content)
        self.assertIn("2026-11-28T09:30:00", user_content)

    def test_empty_anchor_does_not_induce_null(self):
        # 规则抽不出时间的句子：prompt 不加锚点行，模型给的时间原样保留。
        text = "实验报告记得交"
        reply = json.dumps(
            [
                {
                    "when_start": "2026-11-30T23:59:59",
                    "when_end": None,
                    "where": "",
                    "what": "交实验报告",
                    "confidence": "medium",
                }
            ],
            ensure_ascii=False,
        )
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as chat:
            events, _ = extract_events_llm_status(text, self.SETTINGS, now=self.REFERENCE)
        self.assertEqual(events[0]["when_start"], "2026-11-30T23:59:59")
        self.assertNotIn("时间锚点", chat.call_args[0][1][1]["content"])

    def test_fewer_model_entries_do_not_misalign(self):
        # 规则两条、模型只答一条：按下标会把第一条的锚点错配给第二条的模型条目。
        # what 相似度配对后，「领材料」只字不沾第一条的「集合体测」，不许拿它的时间。
        from noticehub.ingest.event_extract import _override_model_times

        rule_events = [
            {"when_start": "2026-11-26T15:30:00", "when_end": None, "what": "在体育馆北门集合体测"},
            {"when_start": None, "when_end": None, "what": "去校医院领体检表"},
        ]
        events = [
            {
                "when_start": None,
                "when_end": None,
                "where": "校医院",
                "what": "去校医院领体检表",
                "confidence": "low",
            }
        ]
        _override_model_times(events, rule_events, "今天下午三点半在体育馆北门集合体测；测完顺便去校医院领体检表。")
        self.assertEqual(len(events), 1)
        # 唯一匹配到规则第二条（无时间锚点）→ 不覆盖；绝不能拿到第一条的 15:30。
        self.assertIsNone(events[0]["when_start"])

    def test_ambiguous_what_match_is_not_overridden(self):
        # 一条模型 what 同时像两条规则 what（ratio 都≥0.6）→ 歧义不覆盖。
        from noticehub.ingest.event_extract import _override_model_times

        events = [
            {
                "when_start": "2026-12-01T10:00:00",
                "when_end": None,
                "where": "",
                "what": "交实验报告",
                "confidence": "medium",
            }
        ]
        rule_events = [
            {"when_start": "2026-11-27T09:00:00", "when_end": None, "what": "交实验报告上册"},
            {"when_start": "2026-11-28T09:00:00", "when_end": None, "what": "交实验报告下册"},
        ]
        _override_model_times(events, rule_events, "交实验报告")
        self.assertEqual(events[0]["when_start"], "2026-12-01T10:00:00")

    def test_extra_deadline_midnight_becomes_2359_only_without_anchor(self):
        # 「二十八号之前交」规则词表没收全时锚点为空：模型 T00:00:00 补成 23:59。
        # 用不含截止词的句子让规则侧抽不到时间（「之前…交」不在 _DEADLINE_WORDS）。
        from noticehub.ingest.event_extract import _override_model_times

        events = [
            {
                "when_start": "2026-11-28T00:00:00",
                "when_end": None,
                "where": "",
                "what": "把实习鉴定表交到辅导员办公室",
                "confidence": "medium",
            }
        ]
        _override_model_times(events, [], "二十八号之前把实习鉴定表交到辅导员办公室")
        self.assertEqual(events[0]["when_start"], "2026-11-28T23:59:00")
        # 规则锚点非空时绝不许补刀覆盖。
        events2 = [dict(events[0], when_start="2026-11-28T00:00:00")]
        rule = [{"when_start": "2026-11-28T09:00:00", "when_end": None, "what": "把实习鉴定表交到辅导员办公室"}]
        _override_model_times(events2, rule, "二十八号之前把实习鉴定表交到辅导员办公室")
        self.assertEqual(events2[0]["when_start"], "2026-11-28T09:00:00")


class Lc03NoTimeNoPlaceTests(unittest.TestCase):
    """LC-03 口径B（终局裁定）：时间地点皆无的模型条目一律丢弃——idx12 维持漏抽，
    「时间待补」候选挂账 IDX12-CANDIDATE；闲聊 idx10/11 同样一条不收。"""

    NOW_LC03 = dt.datetime(2026, 11, 26, 1, 20, 0)
    IDX12 = "下个月月初有个编程马拉松，具体时间和地点等通知，先报名的拉群。"
    IDX10 = "哈哈哈哈今天食堂的糖醋排骨绝了"
    IDX11 = "收到，明天见"

    def test_fuzzy_time_entry_is_dropped_with_a_reason(self) -> None:
        # idx12：模型答 what-only（自称 low），时间地点皆无 → 整条丢，error 说清原因。
        reply = json.dumps([
            {"when_start": None, "when_end": None, "where": "",
             "what": "参加编程马拉松", "confidence": "low"},
        ], ensure_ascii=False)
        with _reply(reply):
            events, error = extract_events_llm_status(
                self.IDX12, SETTINGS, now=self.NOW_LC03
            )
        self.assertEqual(events, [])
        self.assertNotEqual(error, "")

    def test_what_only_entry_with_high_confidence_is_also_dropped(self) -> None:
        # 模型自称 high 也不放行：没有可核对的时间地点，一律丢，防编造事项混进摘要。
        reply = json.dumps([
            {"when_start": None, "when_end": None, "where": "",
             "what": "参加编程马拉松", "confidence": "high"},
        ], ensure_ascii=False)
        with _reply(reply):
            events, error = extract_events_llm_status(
                self.IDX12, SETTINGS, now=self.NOW_LC03
            )
        self.assertEqual(events, [])
        self.assertNotEqual(error, "")

    def test_chatter_stays_empty_even_if_model_answers(self) -> None:
        # idx10/11 防闲聊回归：模型硬答一条 what-only，同样必须拦下。
        for text in (self.IDX10, self.IDX11):
            reply = json.dumps([
                {"when_start": None, "when_end": None, "where": "",
                 "what": "吃糖醋排骨", "confidence": "low"},
            ], ensure_ascii=False)
            with _reply(reply):
                events, error = extract_events_llm_status(
                    text, SETTINGS, now=self.NOW_LC03
                )
            self.assertEqual(events, [], text)
            self.assertNotEqual(error, "", text)


if __name__ == "__main__":
    unittest.main()
