"""待办长对话：多轮、确认、对不上不改。不打真模型。"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from noticehub.application.agent_chat import (
    AGENT_CHAT_PATH,
    _HISTORY,
    _SYSTEM,
    _coerce_deadline,
    _messages,
    chat_history,
    chat_ready,
    chat_turn,
    memory_payload,
    optional_get,
    optional_post,
    reset_sessions,
)
from noticehub.application.agent_plan import load_routines
from noticehub.application.trips import WALK_M_PER_MIN
from noticehub.infrastructure.sqlite.store import Store
from noticehub.routes import POST_ROUTES
from noticehub.summarizer import CATEGORY_LABELS
from noticehub.timeutil import now_local

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _Settings:
    def __init__(self, **extra):
        self.llm_enabled = True
        self.llm_backend = "auto"
        self.dashscope_api_key = ""
        self.dashscope_model = "unit"
        self.dashscope_endpoint = "http://127.0.0.1/v1/chat/completions"
        self.llm_timeout = 10
        self.deadline_reminders_enabled = False
        for key, value in extra.items():
            setattr(self, key, value)


def _reply(say, calls=None, chips=None):
    payload = {"say": say, "calls": calls or []}
    if chips is not None:
        payload["chips"] = chips
    return json.dumps(payload, ensure_ascii=False)


class AgentChatTurnTest(unittest.TestCase):
    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "chat.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")

    def test_second_turn_sees_the_first(self) -> None:
        seen = []

        def poster(messages):
            seen.append(messages)
            return _reply("看到了")

        first = chat_turn(self.store, self.settings, "session1234", "明天那件是什么", poster=poster)
        chat_turn(self.store, self.settings, first["session_id"], "再说具体点", poster=poster)
        self.assertEqual([item["content"] for item in seen[1] if item["role"] == "user"], ["明天那件是什么", "再说具体点"])

    def test_trace_shows_what_it_read_and_called(self) -> None:
        # 界面上要能看见它读了什么、调了哪个工具：第一跳调 create，第二跳收尾
        replies = [
            _reply("先记一条", [{"name": "create", "summary": "交实验报告 基础实验楼B203", "deadline": "2026-11-19 15:00"}]),
            _reply("记好了"),
        ]
        result = chat_turn(
            self.store, self.settings, "session1234", "周四下午去基础实验楼交实验报告",
            poster=lambda messages: replies.pop(0),
        )
        kinds = [item["kind"] for item in result["trace"]]
        self.assertEqual(kinds[0], "read")
        self.assertIn("读了", result["trace"][0]["text"])
        calls = [item for item in result["trace"] if item["kind"] == "call"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tool"], "create")
        self.assertTrue(calls[0]["ok"])
        self.assertIn("基础实验楼", calls[0]["args"].get("summary", ""))

    def test_route_tools_return_numbers_to_model_and_trace(self) -> None:
        from tests.test_route_tools import POIS

        self.settings.data_dir = self.tmp.name
        (Path(self.tmp.name) / 'campus_poi.json').write_text(json.dumps(POIS), encoding='utf-8')
        task_id = self.store.upsert_task(task_key='manual:route', summary='中间楼交表', source='manual', status='open')
        calls = [
            {'name': 'poi_near', 'place': '起点楼', 'radius_m': 300},
            {'name': 'plan_route', 'points': ['起点楼', '远处楼', '中间楼']},
        ]
        def poster(messages):
            if messages[-1]['content'].startswith('工具结果：'):
                outcomes = json.loads(messages[-1]['content'].split('：', 1)[1])
                self.assertEqual(outcomes[0]['result']['tasks'][0]['task_id'], task_id)
                self.assertEqual(outcomes[1]['result']['saved_m'], 300)
                return _reply('')  # 模型没总结时仍保留工具结论
            self.assertIn('起点楼', messages[0]['content'])  # 地点表并在那条唯一的 system 里
            self.assertIn('plan_route', messages[0]['content'])
            return _reply('算一下', calls)
        result = chat_turn(self.store, self.settings, 'session1234', '第三件事顺路吗', poster=poster)
        trace = [row for row in result['trace'] if row['kind'] == 'call']
        self.assertEqual([row['tool'] for row in trace], ['poi_near', 'plan_route'])
        self.assertEqual(trace[1]['args']['points'], calls[1]['points'])
        self.assertEqual(trace[1]['result']['distance_m'], 600)
        self.assertIn('300', trace[1]['detail'])
        self.assertIn('300', result['say'])
        self.assertFalse(result['changed'])
        self.assertEqual(self.store.get_task(task_id)['status'], 'open')

    def test_route_no_saving(self) -> None:
        from tests.test_route_tools import POIS

        self.settings.data_dir = self.tmp.name
        (Path(self.tmp.name) / 'campus_poi.json').write_text(json.dumps(POIS), encoding='utf-8')
        replies = [_reply('规划路线', [dict(name='plan_route', points=['起点楼', '中间楼', '远处楼'])]), _reply('')]
        result = chat_turn(self.store, self.settings, 'session1234', '算一下路线', poster=lambda messages: replies.pop(0))
        call = next(row for row in result['trace'] if row['kind'] == 'call')
        self.assertEqual(call['result']['saved_m'], 0)
        self.assertIn('和输入顺序一致，没有更顺的顺序', call['detail'])
        self.assertNotIn('比输入顺序少', call['detail'])
        self.assertEqual(result['say'], call['detail'])

    def test_nearby_then_route_second_round_returns_computed_conclusion(self) -> None:
        from tests.test_route_tools import POIS

        self.settings.data_dir = self.tmp.name
        (Path(self.tmp.name) / 'campus_poi.json').write_text(json.dumps(POIS), encoding='utf-8')
        self.store.upsert_task(task_key='manual:third', summary='中间楼交表', source='manual', status='open')
        def poster(messages):
            if not messages[-1]['content'].startswith('工具结果：'):
                return _reply('先找附近的事', [dict(name='poi_near', place='起点楼', radius_m=300)])
            nearby = json.loads(messages[-1]['content'].split('：', 1)[1])[0]['result']
            return _reply('', [dict(name='plan_route', points=['起点楼', '远处楼', nearby['tasks'][0]['place']])])
        result = chat_turn(self.store, self.settings, 'session1234', '第三件事顺路办', poster=poster)
        self.assertIn('600', result['say'])
        self.assertIn('300', result['say'])
        self.assertEqual([row['tool'] for row in result['trace'] if row['kind'] == 'call'], ['poi_near', 'plan_route'])
        self.assertFalse(result['changed'])

    def test_route_failure_is_readable_and_returned_to_model(self) -> None:
        for call in [dict(name='plan_route', points=[]),
                     dict(name='plan_route', points=['不存在楼']),
                     dict(name='poi_near', place='图书馆', radius_m=-1)]:
            with self.subTest(call=call):
                def poster(messages):
                    if messages[-1]['content'].startswith('工具结果：'):
                        outcome = json.loads(messages[-1]['content'].split('：', 1)[1])[0]
                        self.assertFalse(outcome['ok'])
                        self.assertTrue(outcome['detail'])
                        return _reply('')
                    return _reply('', [call])
                result = chat_turn(self.store, self.settings, 'session1234', '算一下路线', poster=poster)
                trace = [row for row in result['trace'] if row['kind'] == 'call'][0]
                self.assertFalse(trace['ok'])
                self.assertFalse(result['changed'])
                self.assertEqual(result['say'], trace['detail'])
                expected = 'radius_m' if call['name'] == 'poi_near' else ('points' if not call['points'] else '找不到')
                self.assertIn(expected, trace['detail'])

    def test_day_plan_reuses_today_plan_and_returns_complete_result(self) -> None:
        from unittest.mock import patch
        from demo.seed import TASKS, LESSONS
        from noticehub.application.agent_plan import today_plan, save_schedule, save_routines

        self.settings.data_dir = self.tmp.name
        clock = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
        for index, summary in enumerate(TASKS):
            self.store.upsert_task(task_key=f'manual:day{index}', summary=summary, source='manual', status='open')
        weekday = '一二三四五六日'[clock.weekday()]
        save_schedule(self.settings, {'text': '\n'.join(f'周{weekday} {lesson}' for lesson in LESSONS)})
        save_routines(self.settings, {'action': 'add', 'title': '一食堂 吃饭', 'minutes': 30})
        before = self.store.list_tasks()
        seen = []
        def poster(messages):
            if messages[-1]['content'].startswith('工具结果：'):
                seen.extend(json.loads(messages[-1]['content'].split('：', 1)[1]))
                return _reply('')
            return _reply('', [{'name': 'day_plan'}])
        with patch('noticehub.application.agent_plan.now_local', return_value=clock):
            expected = today_plan(self.store, self.settings)
            result = chat_turn(self.store, self.settings, 'session1234', '下午上完课，把今天要办的事排一下行程，别让我来回跑', poster=poster)
        self.assertEqual(len(expected['trips']), 2)
        self.assertTrue(seen[0]['ok'])
        self.assertEqual(seen[0]['result'], expected)
        calls = [item for item in result['trace'] if item['kind'] == 'call']
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['tool'], 'day_plan')
        self.assertEqual(calls[0]['result'], expected)
        counts = expected['counts']
        self.assertEqual(calls[0]['detail'], '排了今天的行程：%s 趟、%s 站、%s 米' % (counts['trips'], counts['stops'], counts['distance_m']))
        self.assertEqual(result['say'], calls[0]['detail'])
        self.assertFalse(result['changed'])
        self.assertEqual(self.store.list_tasks(), before)

    def test_here_tool_moves_the_start_of_the_day(self) -> None:
        from unittest.mock import patch

        self.settings.data_dir = self.tmp.name
        clock = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
        self.store.upsert_task(task_key='manual:here1', summary='还书 图书馆', source='manual', status='open')

        def poster(messages):
            return _reply('', [{'name': 'here', 'place': '第一餐厅'}]) if not messages[-1]['content'].startswith('工具结果：') else _reply('')

        with patch('noticehub.application.agent_plan.now_local', return_value=clock):
            result = chat_turn(self.store, self.settings, 'session1234', '我在第一餐厅', poster=poster)
        call = [row for row in result['trace'] if row['kind'] == 'call'][0]
        self.assertEqual(call['tool'], 'here')
        self.assertTrue(call['ok'])
        # 起点真的换了：排出来的 plan 从第一餐厅出发，不是拿课表那栋楼凑。
        self.assertEqual(call['result']['origin']['id'], 'canteen1')
        self.assertEqual(call['result']['here']['name'], '第一餐厅')
        self.assertIn('起点改成「第一餐厅」', call['detail'])
        self.assertEqual(result['say'], call['detail'])
        self.assertFalse(result['changed'])

    def test_create_with_a_summary_the_user_never_said_does_not_write(self) -> None:
        # 实测踩过：用户只说了「嗯」，模型拿上一轮的班费问题建了一件待办。
        result = chat_turn(
            self.store, self.settings, "session1234", "嗯",
            poster=lambda messages: _reply(
                "好的，已添加待办「算班费」",
                [{"name": "create", "summary": "帮我把这个月的班费算一下"}],
            ),
        )
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.list_tasks(), [])
        self.assertIn("没记", result["say"])

    def test_create_with_reworded_summary_still_writes(self) -> None:
        # 别把守卫做成字面完全一致：「把这个表交了」→「提交表格」是正常说法，得照记。
        result = chat_turn(
            self.store, self.settings, "session1234", "提醒我明天把这个表交了",
            poster=lambda messages: _reply("好的，已添加待办「提交表格」", [{"name": "create", "summary": "提交表格"}]),
        )
        self.assertTrue(result["changed"])
        self.assertEqual([task["summary"] for task in self.store.list_tasks()], ["提交表格"])

    def test_here_without_a_place_uses_the_building_named_in_the_sentence(self) -> None:
        # 实测踩过：用户说了「我在博雅居」，模型还是把 place 发成空的，
        # 工具报错、回复回头问用户在哪儿——用户上一句刚说完。
        self.settings.data_dir = self.tmp.name
        self.store.upsert_task(task_key='manual:here2', summary='还书 图书馆', source='manual', status='open')

        def poster(messages):
            return _reply('', [{'name': 'here'}]) if not messages[-1]['content'].startswith('工具结果：') else _reply('')

        result = chat_turn(self.store, self.settings, 'session1234', '我在博雅居，今天怎么走最省时间', poster=poster)
        call = [row for row in result['trace'] if row['kind'] == 'call'][0]
        self.assertTrue(call['ok'])
        self.assertEqual(call['result']['here']['name'], '博雅居')

    def test_here_without_a_place_or_a_building_in_the_sentence_still_asks(self) -> None:
        self.settings.data_dir = self.tmp.name

        def poster(messages):
            return _reply('', [{'name': 'here'}]) if not messages[-1]['content'].startswith('工具结果：') else _reply('')

        result = chat_turn(self.store, self.settings, 'session1234', '今天第一趟去哪几个地方', poster=poster)
        call = [row for row in result['trace'] if row['kind'] == 'call'][0]
        self.assertFalse(call['ok'])
        self.assertFalse(result['changed'])
        self.assertIn('在哪', result['say'])

    def test_post_tool_reply_survives_later_tool_summary_and_empty_reply(self) -> None:
        from unittest.mock import patch

        self.settings.data_dir = self.tmp.name
        task_id = self.store.upsert_task(task_key='manual:move', summary='取生活用品 学生公寓A', source='manual', status='open')
        spoken = '已将取生活用品改到明天下午 15:00。'
        for rounds in (2, 3):
            with self.subTest(rounds=rounds):
                replies = [
                    _reply('准备改期', [dict(name='reschedule', task_id=task_id, deadline='2026-11-17T15:00')]),
                    _reply(spoken, [dict(name='day_plan')]),
                    _reply(''),
                ]
                with patch('noticehub.application.agent_chat._ROUNDS', rounds):
                    result = chat_turn(self.store, self.settings, f'sessionround{rounds}', '把取生活用品改到明天下午', poster=lambda messages: replies.pop(0))
                self.assertEqual(result['say'], spoken)
                self.assertTrue(result['changed'])
                self.assertTrue(self.store.get_task(task_id)['deadline'].startswith('2026-11-17T15:00'))
                self.assertEqual([item['tool'] for item in result['trace'] if item['kind'] == 'call'], ['reschedule', 'day_plan'])

    def test_advice_join_does_not_stack_terminators(self) -> None:
        """顺路那句接在模型的话后面，句尾不能拼出「？。」这种。"""
        from noticehub.application.agent_chat import _with_advice

        for ending in ('？', '！', '。', ''):
            with self.subTest(ending=ending):
                joined = _with_advice('需要我帮您规划今天的行程吗' + ending, '顺路把驿站那件带上。')
                self.assertIn('顺路把驿站那件带上', joined)
                for bad in ('？。', '。！', '。。', '！。', '？！'):
                    self.assertNotIn(bad, joined)
                if ending == '？':
                    self.assertIn('吗？顺路', joined, '问号是模型的原意，不能被吃掉')

    def test_reschedule_without_a_readable_time_does_not_claim_success(self) -> None:
        """模型说「已改到明天」但没给出时间：库里什么都没变，就不许回「已改期」。"""
        self.settings.data_dir = self.tmp.name
        task_id = self.store.upsert_task(
            task_key='manual:rs-empty', summary='取生活用品 学生公寓A', source='manual', status='open'
        )
        before = self.store.get_task(task_id)
        replies = [_reply('已把取生活用品改到明天。', [dict(name='reschedule', task_id=task_id, deadline='')])]
        result = chat_turn(
            self.store, self.settings, 'sessionrsempty', '把取生活用品改到明天',
            poster=lambda messages: replies.pop(0) if replies else _reply(''),
        )

        self.assertFalse(result['changed'])
        self.assertNotIn('已改期', result['say'])
        self.assertIn('没改成', result['say'])
        after = self.store.get_task(task_id)
        self.assertEqual(before['updated_at'], after['updated_at'], '没有真改动就不该动 updated_at')

        # 第二种：原来有截止时间，模型仍然没给时间。这时候不能把原来的截止时间抹掉
        # ——空值在 store 里等于「清空」，对「改到明天」这句来说是灾难。
        kept_id = self.store.upsert_task(
            task_key='manual:rs-keep', summary='交班会材料 立行楼302', source='manual', status='open',
            deadline='2026-11-20T20:00',
        )
        replies = [_reply('已改到明天。', [dict(name='reschedule', task_id=kept_id, deadline='')])]
        kept_result = chat_turn(
            self.store, self.settings, 'sessionrskeep', '把交班会材料改到明天',
            poster=lambda messages: replies.pop(0) if replies else _reply(''),
        )
        self.assertFalse(kept_result['changed'])
        self.assertEqual(
            '2026-11-20T20:00', self.store.get_task(kept_id)['deadline'], '没说准时间就不许抹掉原来的截止'
        )

    def test_reschedule_to_a_real_day_writes_the_deadline(self) -> None:
        """同一句话给出能读懂的时间，就必须真写进去。"""
        self.settings.data_dir = self.tmp.name
        task_id = self.store.upsert_task(
            task_key='manual:rs-real', summary='交班会材料 立行楼302', source='manual', status='open'
        )
        replies = [_reply('已把交班会材料改到明天。', [dict(name='reschedule', task_id=task_id, deadline='明天')])]
        result = chat_turn(
            self.store, self.settings, 'sessionrsreal', '把交班会材料改到明天',
            poster=lambda messages: replies.pop(0) if replies else _reply(''),
        )

        self.assertTrue(result['changed'])
        self.assertIn('已改期', result['say'])
        self.assertTrue((self.store.get_task(task_id)['deadline'] or '').startswith(str(now_local().year)))

    def test_day_plan_without_lessons_or_tasks_explains_empty_plan(self) -> None:
        self.settings.data_dir = self.tmp.name
        replies = [_reply('', [{'name': 'day_plan'}]), _reply('')]
        result = chat_turn(self.store, self.settings, 'session1234', '今天怎么安排', poster=lambda messages: replies.pop(0))
        call = next(item for item in result['trace'] if item['kind'] == 'call')
        self.assertTrue(call['ok'])
        self.assertEqual(call['result']['trips'], [])
        counts = call['result']['counts']
        self.assertEqual(counts['trips'], 0)
        self.assertEqual(counts['stops'], 0)
        self.assertEqual(counts['distance_m'], 0)
        self.assertEqual(counts.get('unscheduled', {}), {})
        self.assertTrue(call['result']['checks'])
        self.assertIn('没有可排的行程', result['say'])
        self.assertFalse(result['changed'])
        self.assertEqual(self.store.list_tasks(), [])

    def test_unknown_tool_is_rejected_and_failure_reaches_model(self) -> None:
        seen = []
        def poster(messages):
            if messages[-1]['content'].startswith('工具结果：'):
                seen.extend(json.loads(messages[-1]['content'].split('：', 1)[1]))
                return _reply('')
            return _reply('', [{'name': 'unknown_plan'}])
        result = chat_turn(self.store, self.settings, 'session1234', '今天怎么安排', poster=poster)
        self.assertEqual(seen, [{'ok': False, 'changed': False, 'detail': '不能做这个'}])
        self.assertEqual(result['say'], '不能做这个')
        self.assertFalse(result['changed'])
        self.assertFalse(next(item for item in result['trace'] if item['kind'] == 'call')['ok'])
        self.assertEqual(self.store.list_tasks(), [])

    def test_prompt_quotes_the_same_walking_speed_as_the_tools(self) -> None:
        """提示词里写的步速必须是 trips.WALK_M_PER_MIN 那一个数。

        曾经提示词写 75、工具按 70 算，模型照着 75 说，行程面板按 70 报分钟——
        同一个问题在同一个页面上给出两个答案。
        """
        self.assertIn("%g 米/分钟" % WALK_M_PER_MIN, _SYSTEM)
        self.assertNotIn("75 米/分钟", _SYSTEM)

    def test_fallback_has_empty_trace(self) -> None:
        """没有模型也不再是空回复：走本地规则，trace 第一步自报「按本地规则」。"""
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        result = chat_turn(self.store, settings, "session1234", "记一件事", poster=lambda m: "")
        self.assertTrue(result["ok"])
        self.assertTrue(result["fallback"])
        self.assertEqual(result["trace"][0]["kind"], "rule")
        self.assertIn("本地规则", result["trace"][0]["text"])
        self.assertTrue(result["changed"])
        self.assertEqual([task["summary"] for task in self.store.list_tasks()], ["记一件事"])

    def test_no_key_query_counts_locally(self) -> None:
        """没钥匙也能查：件数与最近截止都从 store 出来。"""
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        self.store.upsert_task(task_key="manual:a", summary="交实验报告", source="manual", status="open", deadline="2026-11-17T18:00")
        self.store.upsert_task(task_key="manual:b", summary="取快递", source="manual", status="open")
        result = chat_turn(self.store, settings, "sessionquery", "我今天还有哪些事", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("2 件", result["say"])
        self.assertIn("交实验报告", result["say"])
        self.assertIn("2026-11-17T18:00", result["say"])

    def test_no_key_reschedule_refuses_to_guess(self) -> None:
        """两条都对得上就不猜：反问，谁都不改。"""
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        self.store.upsert_task(task_key="manual:left", summary="劳动课上午", source="manual", status="open")
        self.store.upsert_task(task_key="manual:right", summary="劳动课下午", source="manual", status="open")
        result = chat_turn(self.store, settings, "sessionambig", "把劳动课改到明天下午", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("劳动课", result["say"])
        self.assertIn("说清是哪一件", result["say"])
        self.assertFalse(any(task.get("deadline") for task in self.store.list_tasks()))

    def test_no_key_nearby_question_still_calls_the_tool(self) -> None:
        """没钥匙也别一句「读不懂」：这类问题真去调 poi_near，把米数摆出来。"""
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        result = chat_turn(self.store, settings, "sessionnear", "立德楼附近有什么", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("立德楼", result["say"])
        self.assertIn("米", result["say"])
        self.assertIn("周围 500 米直线半径内", result["say"])
        calls = [step for step in result["trace"] if step["kind"] == "call"]
        self.assertEqual([step["tool"] for step in calls], ["poi_near"])
        self.assertTrue(calls[0]["ok"])
        self.assertEqual(self.store.list_tasks(), [])

    def test_no_key_nearby_question_says_which_word_it_could_not_read(self) -> None:
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        result = chat_turn(self.store, settings, "sessionnear2", "火星附近有什么", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertIn("找不到地点「火星」", result["say"])

    def test_no_key_trip_question_answers_with_todays_plan(self) -> None:
        """「今天几趟路」走 day_plan 同一个工具，数字跟页面上那张卡是同一份。"""
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        result = chat_turn(self.store, settings, "sessiontrip", "今天怎么安排", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("趟", result["say"])
        self.assertIn("站", result["say"])
        calls = [step for step in result["trace"] if step["kind"] == "call"]
        self.assertEqual([step["tool"] for step in calls], ["day_plan"])
        self.assertTrue(calls[0]["ok"])

    def test_no_key_trip_question_names_the_first_stop(self) -> None:
        """种子数据下「今天怎么安排」要报出头一趟的楼序：站点字段叫 place，拿错字段就会印出空的箭头串。"""
        from unittest.mock import patch
        from demo.seed import TASKS, LESSONS
        from noticehub.application.agent_plan import save_schedule

        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        settings.data_dir = self.tmp.name
        clock = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
        for index, summary in enumerate(TASKS):
            self.store.upsert_task(task_key=f'manual:trip{index}', summary=summary, source='manual', status='open')
        weekday = '一二三四五六日'[clock.weekday()]
        save_schedule(settings, {'text': '\n'.join(f'周{weekday} {lesson}' for lesson in LESSONS)})
        with patch('noticehub.application.agent_plan.now_local', return_value=clock):
            result = chat_turn(self.store, settings, "sessiontrip2", "今天怎么安排", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("趟", result["say"])
        self.assertIn("立德楼", result["say"])
        self.assertNotIn("出发：→", result["say"])

    def test_no_key_unknown_sentence_says_where_the_key_goes(self) -> None:
        settings = _Settings(llm_enabled=False, dashscope_api_key="")
        result = chat_turn(self.store, settings, "sessiohelp", "帮助", poster=lambda m: "")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("llm.key", result["say"])
        self.assertEqual(self.store.list_tasks(), [])

    def test_create_says_how_it_fits_the_route(self) -> None:
        """新建的这件进了今天的行程：回一句带前一个地点和到达时刻的顺路话。"""
        with tempfile.TemporaryDirectory() as folder:
            data_dir = Path(folder)
            (data_dir / "campus_poi.json").write_text(
                json.dumps(
                    [
                        {"id": "lib", "name": "图书馆", "x": 0, "y": 0, "zone": "教学"},
                        {"id": "tw", "name": "图文信息中心", "x": 97, "y": 0, "zone": "教学"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            settings = _Settings(dashscope_api_key="sk-test", data_dir=str(data_dir))
            self.store.upsert_task(task_key="manual:lib", summary="去图书馆还书", source="manual", status="open")
            fixed = dt.datetime(2026, 11, 17, 15, 0)
            with patch("noticehub.application.agent_plan.now_local", return_value=fixed), patch(
                "noticehub.application.agent_chat.now_local", return_value=fixed
            ):
                result = chat_turn(
                    self.store, settings, "sessionroute", "记一件：去图文信息中心还书",
                    poster=lambda messages: _reply("已记下", [{"name": "create", "summary": "去图文信息中心还书"}]),
                )
        self.assertTrue(result["changed"])
        self.assertIn("排进", result["say"])
        self.assertRegex(result["say"], r"\d{2}:\d{2}")
        self.assertTrue(any(item["kind"] == "plan" and "排程" in item["text"] for item in result["trace"]))

    def test_create_names_the_building_that_cannot_be_planned(self) -> None:
        """地点不在 POI 表：说清排不进去，并点名是哪栋楼。"""
        with tempfile.TemporaryDirectory() as folder:
            data_dir = Path(folder)
            (data_dir / "campus_poi.json").write_text(
                json.dumps([{"id": "lib", "name": "图书馆", "x": 0, "y": 0, "zone": "教学"}], ensure_ascii=False),
                encoding="utf-8",
            )
            settings = _Settings(dashscope_api_key="sk-test", data_dir=str(data_dir))
            fixed = dt.datetime(2026, 11, 17, 15, 0)
            with patch("noticehub.application.agent_plan.now_local", return_value=fixed), patch(
                "noticehub.application.agent_chat.now_local", return_value=fixed
            ):
                result = chat_turn(
                    self.store, settings, "sessionnomap", "记一件：去求是楼B203交报告",
                    poster=lambda messages: _reply("已记下", [{"name": "create", "summary": "去求是楼B203交报告"}]),
                )
        self.assertTrue(result["changed"])
        self.assertIn("排不进去", result["say"])
        self.assertIn("求是楼", result["say"])

    def test_history_can_be_read_back(self) -> None:
        missing = chat_history("missing-session-id")
        self.assertEqual(missing["messages"], [])
        first = chat_turn(
            self.store, self.settings, "session1234", "明天那件是什么",
            poster=lambda messages: _reply("看到了"),
        )
        loaded = chat_history(first["session_id"])
        self.assertEqual(
            [(item["role"], item["content"]) for item in loaded["messages"]],
            [("user", "明天那件是什么"), ("assistant", "看到了")],
        )
        self.assertEqual(chat_history("missing-session-id")["messages"], [])

    def test_plain_text_does_not_write(self) -> None:
        task_id = self.store.upsert_task(task_key="manual:aaa", summary="交实验报告", source="manual", status="open")
        result = chat_turn(
            self.store, self.settings, "session1234", "帮我看看",
            poster=lambda messages: "先看实验报告",
        )
        self.assertFalse(result["changed"])
        self.assertEqual(result["say"], "先看实验报告")
        self.assertEqual(self.store.get_task(task_id)["status"], "open")

    def test_ambiguous_title_does_not_write(self) -> None:
        left = self.store.upsert_task(task_key="manual:left", summary="劳动课上午", source="manual", status="open")
        right = self.store.upsert_task(task_key="manual:right", summary="劳动课下午", source="manual", status="open")

        def poster(messages):
            if any(str(item.get("content") or "").startswith("工具结果") for item in messages):
                return _reply("有两条")
            return _reply("我来", [{"name": "act", "task_id": "劳动课", "action": "done"}])

        result = chat_turn(self.store, self.settings, "session1234", "完成劳动课", poster=poster)
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.get_task(left)["status"], "open")
        self.assertEqual(self.store.get_task(right)["status"], "open")

    def test_delete_waits_until_the_next_turn(self) -> None:
        task_id = self.store.upsert_task(task_key="manual:gone", summary="要删的待办", source="manual", status="open")

        def first(messages):
            if any(str(item.get("content") or "").startswith("工具结果") for item in messages):
                return _reply("删掉了", [{"name": "act", "task_id": str(task_id), "action": "delete", "confirm": True}])
            return _reply("要删吗", [{"name": "act", "task_id": str(task_id), "action": "delete"}])

        held = chat_turn(self.store, self.settings, "session1234", "删掉要删的待办", poster=first)
        self.assertFalse(held["changed"])
        self.assertIsNotNone(self.store.get_task(task_id))

        def second(messages):
            return _reply("已删", [{"name": "act", "task_id": str(task_id), "action": "delete", "confirm": True}])

        done = chat_turn(self.store, self.settings, held["session_id"], "删", poster=second)
        self.assertTrue(done["changed"])
        self.assertIsNone(self.store.get_task(task_id))

    def test_a_personal_plan_is_created_after_the_model_refuses(self) -> None:
        def poster(messages):
            if any(str(item.get("content") or "").startswith("上一句没有调用") for item in messages):
                return _reply("已新建", [{"name": "create", "summary": "去立德楼见学长", "deadline": "明天上午"}])
            return "好的，记下了。这不在我的待办范围内，我这边只管群待办的处理。"

        result = chat_turn(self.store, self.settings, "session1234", "我明天上午要去立德楼见一个学长", poster=poster)
        self.assertTrue(result["changed"])
        self.assertNotIn("只管群", result["say"])
        tasks = [task for task in self.store.list_tasks() if "立德楼" in str(task.get("summary") or "")]
        self.assertEqual(len(tasks), 1)
        tomorrow = (now_local() + dt.timedelta(days=1)).strftime("%Y-%m-%dT09:00")
        self.assertTrue(str(tasks[0]["deadline"]).startswith(tomorrow))

    def test_read_step_reports_todays_lessons(self) -> None:
        # 排程靠课表算空档，读的那一行就得把课表也说出来，否则用户看不出它读过
        weekday = now_local().isoweekday()
        data_dir = Path(self.tmp.name) / "data"
        data_dir.mkdir()
        (data_dir / "campus_schedule.json").write_text(
            json.dumps(
                {"lessons": [{"weekday": weekday, "start": "00:00", "end": "23:59", "name": "高等数学", "place": "立德楼302"}]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        settings = _Settings(dashscope_api_key="sk-test", data_dir=str(data_dir))
        result = chat_turn(
            self.store, settings, "session1234", "今天还有什么",
            poster=lambda messages: _reply("看完了"),
        )
        self.assertIn("今天还有 1 节课", result["trace"][0]["text"])
        self.assertIn("23:59", result["trace"][0]["text"])

    def test_read_step_says_so_when_there_is_no_lesson(self) -> None:
        result = chat_turn(
            self.store, self.settings, "session1234", "今天还有什么",
            poster=lambda messages: _reply("看完了"),
        )
        self.assertIn("今天没课", result["trace"][0]["text"])

    def test_itinerary_numbers_require_replanning_after_edits(self) -> None:
        self.assertTrue(all(word in _SYSTEM for word in ('改完', 'day_plan', '行程数字')))

    def test_create_keeps_the_place_words_from_the_user(self) -> None:
        # 模型自己缩写标题会把「基础实验楼」弄丢，那一件事就排不进行程了
        self.assertIn("summary 保留用户原话里的地点和钟点", _SYSTEM)
        self.assertIn("能不能排进行程，靠的就是这几个字", _SYSTEM)

    def test_ignoring_wording_is_ruled_a_dismiss_not_a_delete(self) -> None:
        # 「跟我没关系」「不是我的」在手工建的单上会被模型判成 delete（实测 3 轮里 2 轮）；
        # 真删有二次确认挡着不丢数据，所以只在 prompt 里把口径写死，不在代码里加关键词表。
        # 只锁「dismiss」不够——有人把这句改成「跟删除也差不多」照样绿，所以「不是删除（delete）」必须一起锁。
        self.assertIn(
            "用户说「跟我没关系」「不是我的」「不用管这件」「不用管了」「不办了」「划掉吧」「不用提醒我这条」，都是这件不做了",
            _SYSTEM,
        )
        self.assertIn("用 dismiss，不要当成 done（做完了），也不要 delete", _SYSTEM)
        self.assertIn("delete 只在用户明说要删掉这一件时用", _SYSTEM)

    def test_crossing_out_is_not_done(self) -> None:
        # 「划掉吧」实测被判成 done×3——用户会以为没干的事被记成干完了。
        # 两件事必须一起锁：这群话都归 dismiss，且明确不许落成 done。
        self.assertIn("「划掉吧」", _SYSTEM)
        self.assertIn("都是这件不做了：用 dismiss", _SYSTEM)
        self.assertIn("不要当成 done（做完了）", _SYSTEM)

    def test_the_same_call_is_not_run_twice_in_one_turn(self) -> None:        # 本机模型会把上一跳那件事又说一遍；照单执行就是重复建单
        same = _reply("好的，已添加待办。", [{"name": "create", "summary": "去西门打印店取材料", "deadline": "明天上午"}])
        replies = [same, same]
        result = chat_turn(
            self.store, self.settings, "session1234", "帮我记一件：去西门打印店取材料",
            poster=lambda messages: replies.pop(0) if replies else _reply("好了"),
        )
        rows = [task for task in self.store.list_tasks() if "打印店" in str(task.get("summary") or "")]
        self.assertEqual(len(rows), 1)
        calls = [item for item in result["trace"] if item["kind"] == "call"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tool"], "create")

    def test_saying_noted_without_a_write_is_not_reported_as_saved(self) -> None:
        result = chat_turn(
            self.store, self.settings, "session1234", "我明天上午要去立德楼见一个学长",
            poster=lambda messages: "好的，记下了。只管群待办。",
        )
        self.assertFalse(result["changed"])
        self.assertEqual(result["say"], "还没写进待办。直接说要记的标题和时间。")
        self.assertEqual(self.store.list_tasks(), [])

    def test_plan_step_does_not_keep_a_claim_the_bubble_dropped(self) -> None:
        """气泡被事实规则改成「还没写进待办」，过程里那条 plan 不许还写着「已记」。"""
        result = chat_turn(
            self.store, self.settings, "session1234", "把那条改到明天下午",
            poster=lambda messages: _reply(
                "已记：3号楼405交实验报告 | 改到明天下午",
                [{"name": "reschedule", "task_id": "没有这条", "deadline": "明天下午"}],
            ),
        )
        self.assertFalse(result["changed"])
        steps = [item for item in result["trace"] if item["kind"] == "plan"]
        self.assertEqual(len(steps), 1)
        # 过程行写的是「这一跳在做什么」（换个时间），不是模型那句回答；
        # 所以气泡被改成「没有标题里含…」时，过程行既不会重复它、也不会留着「已记」。
        self.assertNotEqual(steps[0]["text"], result["say"])
        self.assertNotIn("改到明天下午", steps[0]["text"])
        self.assertNotIn("已记", steps[0]["text"])
        self.assertIn("时间", steps[0]["text"])

    def test_bare_create_falls_back_to_the_user_words(self) -> None:
        """模型发裸 {"name":"create"}：标题退回用户原话，待办必须真的建出来。"""
        raw = "3号楼405交实验报告"
        result = chat_turn(
            self.store, self.settings, "session1234", raw,
            poster=lambda messages: _reply("已记：" + raw, [{"name": "create"}]),
        )
        self.assertTrue(result["changed"])
        self.assertEqual([task["summary"] for task in self.store.list_tasks()], [raw])
        self.assertNotIn("请填写待办内容", result["say"])

    def test_bare_create_without_user_words_fails_readably(self) -> None:
        """连原话都没有时不许假装记下：失败要说清楚，不能出现「已记」。"""
        from noticehub.application.agent_chat import _run_call, _say_from

        outcome = _run_call(self.store, self.settings, {}, {"name": "create"}, allow_confirm=False)
        self.assertFalse(outcome["ok"])
        self.assertFalse(outcome["changed"])
        self.assertIn("请填写待办内容", outcome["detail"])
        self.assertNotIn("已记", _say_from([outcome]))
        self.assertEqual(self.store.list_tasks(), [])

    def test_saying_the_same_thing_twice_in_chat_keeps_one_task(self) -> None:
        """同一句话在对话里连说两遍：第二遍认回原来那条，别再说「已新建」。"""
        payload = [{"name": "create", "summary": "去图文信息中心楼还投影仪", "deadline": "2026-11-25 15:00"}]
        poster = lambda messages: _reply("已新建", payload)  # noqa: E731
        words = "明天三点去图文信息中心楼还投影仪"
        first = chat_turn(self.store, self.settings, "session1234", words, poster=poster)
        second = chat_turn(self.store, self.settings, "session1234", words, poster=poster)
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertIn("已经在表里了", second["say"])
        self.assertNotIn("已新建", second["say"])

    def test_noted_claim_is_replaced_by_the_tool_detail(self) -> None:
        """没改动就说了「已记」：这句话必须被工具结果替换掉。"""
        result = chat_turn(
            self.store, self.settings, "session1234", "把那条改到明天下午",
            poster=lambda messages: _reply(
                "已记：3号楼405交实验报告",
                [{"name": "reschedule", "task_id": "没有这条", "deadline": "明天下午"}],
            ),
        )
        self.assertFalse(result["changed"])
        self.assertNotIn("已记", result["say"])
        self.assertIn("没有标题里含", result["say"])

    def test_model_failure_writes_nothing_and_says_so(self) -> None:
        """模型通道挂了（401／402／超时／返回乱码）：不许写库，也不许把怎么挂的讲给用户听。

        11-23 实测：DeepSeek 余额 402 期间这条路径把「中午帮我安排一下，顺路的话给我排个路线」
        连建三条同名待办（14/15/16），行程里三行「没认出地点」。现在这句话只能走本地能做完的部分。
        """
        failures = {
            "401": RuntimeError(
                "模型请求失败：HTTP 401：Incorrect API key provided. For details, see: "
                "https://help.aliyun.com/zh/model-studio/error-code#apikey-error"
            ),
            "402": RuntimeError("模型请求失败：HTTP 402：Insufficient balance"),
            "timeout": RuntimeError("模型太慢，这一轮没等到回应：timed out"),
            "garbage": RuntimeError("模型接口返回结构不认识"),
        }
        for name, error in failures.items():
            with self.subTest(kind=name):
                def boom(messages, error=error):
                    raise error

                before = self.store.list_tasks()
                result = chat_turn(
                    self.store, self.settings, "session" + name, "把「交实验报告」改到明天下午三点", poster=boom
                )
                self.assertTrue(result["ok"])
                self.assertTrue(result["fallback"])
                self.assertFalse(result["changed"], "兜底这条路不许替用户动数据")
                self.assertEqual(
                    [task["summary"] for task in self.store.list_tasks()],
                    [task["summary"] for task in before],
                    "模型不可用时不create、不reschedule、不routine add",
                )
                # 用户看到的只能是「这件事没接住」，不许出现任何通道/厂商字样。
                for word in ("模型", "连不上", "接口", "超时", "402", "401", "HTTP", "Incorrect", "aliyun"):
                    self.assertNotIn(word, result["say"])
                    for step in result["trace"]:
                        self.assertNotIn(word, str(step.get("text") or ""))
                        self.assertNotIn(word, str(step.get("detail") or ""))
                steps = [item for item in result["trace"] if item["kind"] == "fallback"]
                self.assertEqual(len(steps), 1)

    def test_model_failure_still_plans_the_day_by_local_rules(self) -> None:
        """排行程不靠模型推理：模型挂了也照常排出今天的行程，只读不写。

        这句话就是 11-23 实机上被建成三条垃圾待办的那句——现在它只该排出行程。
        """
        self.store.upsert_task(
            task_key="manual:report", summary="图书馆交班会材料", source="manual", status="open",
        )

        def boom(messages):
            raise RuntimeError("模型请求失败：HTTP 402：Insufficient balance")

        with patch("noticehub.application.agent_chat.now_local", return_value=dt.datetime(2026, 11, 17, 9, 0)):
            result = chat_turn(
                self.store, self.settings, "sessionplan1", "中午帮我安排一下，顺路的话给我排个路线", poster=boom
            )
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"], "只读的排程不许改任何数据")
        self.assertIn("行程", result["say"], result["say"])
        self.assertIn("趟", result["say"], result["say"])
        for word in ("模型", "连不上", "超时", "402"):
            self.assertNotIn(word, result["say"])
        # 排出的是真行程：那句原话一条待办都没多建。
        self.assertEqual([task["summary"] for task in self.store.list_tasks()], ["图书馆交班会材料"])

    def test_model_failure_still_clears_finished_tasks(self) -> None:
        """「把做完的清掉」字面上就够清楚：模型挂了也该真清掉，并说清清了几条。"""
        self.store.upsert_task(
            task_key="manual:done", summary="交实验报告", source="manual", status="done",
        )
        self.store.upsert_task(
            task_key="manual:open", summary="取快递", source="manual", status="open",
        )

        def boom(messages):
            raise RuntimeError("模型请求失败：HTTP 402：Insufficient balance")

        result = chat_turn(self.store, self.settings, "sessionclear1", "把做完的清掉", poster=boom)
        self.assertTrue(result["fallback"])
        left = [task["summary"] for task in self.store.list_tasks()]
        self.assertNotIn("交实验报告", left, "做完的那条要真被清掉")
        self.assertIn("取快递", left, "没做完的不许跟着消失")
        for word in ("模型", "连不上", "超时", "402"):
            self.assertNotIn(word, result["say"])

    def test_model_failure_answers_counts_from_local_data(self) -> None:
        """问句走「数件数」，不硬造一条待办。"""
        self.store.upsert_task(
            task_key="manual:today",
            summary="交实验报告",
            source="manual",
            status="open",
            deadline="2026-11-17T18:00",
        )

        def boom(messages):
            raise RuntimeError("模型请求失败：HTTP 401：Incorrect API key provided.")

        with patch("noticehub.application.agent_chat.now_local", return_value=dt.datetime(2026, 11, 17, 9, 0)):
            result = chat_turn(self.store, self.settings, "sessionread1", "今天还有几件事？", poster=boom)
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])
        self.assertIn("1", result["say"])
        for word in ("HTTP", "401", "Incorrect"):
            self.assertNotIn(word, result["say"])
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_coerce_deadline_reads_chinese_clock(self) -> None:
        """「下午四点」得算成 16:00：本地规则和模型都会把这种话直接给我。"""
        with patch("noticehub.application.agent_chat.now_local", return_value=dt.datetime(2026, 11, 17, 9, 0)):
            self.assertEqual(_coerce_deadline("下午四点"), "2026-11-17T16:00")
            self.assertEqual(_coerce_deadline("明天下午3点"), "2026-11-18T15:00")
            self.assertEqual(_coerce_deadline("晚上十点半"), "2026-11-17T22:30")
            self.assertEqual(_coerce_deadline("后天上午十点"), "2026-11-19T10:00")
            self.assertEqual(_coerce_deadline("今天"), "2026-11-17T23:59")
            # 真有钟点以外的说法：原样交回去，别自己编一个时间。
            self.assertEqual(_coerce_deadline("有空的时候"), "有空的时候")

    def _no_model_settings(self) -> _Settings:
        return _Settings(dashscope_api_key="", llm_enabled=False)

    def test_no_model_reschedule_understands_the_clock(self) -> None:
        """没有钥匙时改期：「下午四点」要真改成 16:00，不能回一句「无效的截止时间」。"""
        task_id = self.store.upsert_task(
            task_key="manual:parcel", summary="去博雅居拿快递", source="manual", status="open",
            deadline="2026-11-17T18:00",
        )
        with patch("noticehub.application.agent_chat.now_local", return_value=dt.datetime(2026, 11, 17, 9, 0)):
            result = chat_turn(
                self.store, self._no_model_settings(), "sessionnone1", "把博雅居拿快递改到下午四点"
            )
        self.assertTrue(result["changed"], result["say"])
        self.assertNotIn("无效", result["say"])
        self.assertEqual(self.store.get_task(task_id)["deadline"][:16], "2026-11-17T16:00")

    def test_no_model_reschedule_asks_back_when_the_time_is_unreadable(self) -> None:
        """听不懂时间就问清楚，别把内部的校验短语端给用户。"""
        self.store.upsert_task(
            task_key="manual:parcel", summary="去博雅居拿快递", source="manual", status="open",
            deadline="2026-11-17T18:00",
        )
        result = chat_turn(
            self.store, self._no_model_settings(), "sessionnone2", "把博雅居拿快递改到有空的时候"
        )
        self.assertFalse(result["changed"])
        self.assertIn("说个钟点", result["say"])
        self.assertNotIn("无效", result["say"])

    def test_no_model_create_appends_the_route_advice(self) -> None:
        """建完件事得回一句顺不顺路：这句话是用户的核心卖点，不能只在面板里。"""
        advice = "已经排进今天第 1 趟：接着图书馆走，16:30 到博雅居。"
        step = {"kind": "plan", "text": "排程：排进第 1 趟第 2 站，16:30 到（接着走 283 米）"}
        with patch("noticehub.application.agent_chat._route_advice", return_value=(advice, step)):
            result = chat_turn(
                self.store, self._no_model_settings(), "sessionnone3", "记一件：去博雅居拿快递"
            )
        self.assertTrue(result["changed"])
        self.assertTrue(result["say"].endswith(advice), result["say"])
        self.assertIn(step, result["trace"])

    def test_route_advice_speaks_from_the_plan_values(self) -> None:
        """顺路那句里的地点与时刻一律取 today_plan 的返回值，不另算一套。"""
        from noticehub.application.agent_chat import _route_advice

        plan = {
            "trips": [
                {"stops": [
                    {"task_id": "7", "place": "图书馆", "arrive": "16:00", "why": "就在下课的这栋楼里"},
                    {"task_id": "9", "place": "博雅居", "arrive": "16:20", "why": "接着走 283 米"},
                ]},
            ],
            "unscheduled": [],
        }
        with patch("noticehub.application.agent_chat.today_plan", return_value=plan):
            text, step = _route_advice(self.store, self.settings, ["9"])
        self.assertEqual(text, "已经排进今天第 1 趟：接着图书馆走，16:20 到博雅居。")
        self.assertEqual(step["kind"], "plan")
        self.assertIn("16:20", step["text"])

    def test_route_advice_names_the_place_it_could_not_schedule(self) -> None:
        """排不进去也要点名，别静默丢进 unscheduled。"""
        from noticehub.application.agent_chat import _route_advice

        plan = {
            "trips": [],
            "unscheduled": [{"task_id": "9", "title": "交大学物理实验报告", "reason": "没认出地点"}],
        }
        with patch("noticehub.application.agent_chat.today_plan", return_value=plan):
            text, step = _route_advice(self.store, self.settings, ["9"])
        self.assertIn("交大学物理实验报告", text)
        self.assertIn("不在校园地点表里", text)
        self.assertEqual(step["kind"], "plan")

    def test_rename_changes_the_title(self) -> None:
        task_id = self.store.upsert_task(task_key="manual:rename", summary="见学长", source="manual", status="open")
        result = chat_turn(
            self.store, self.settings, "session1234", "把见学长改成去立德楼",
            poster=lambda messages: _reply("改好了", [{"name": "rename", "task_id": "见学长", "summary": "去立德楼见学长"}]),
        )
        self.assertTrue(result["changed"])
        self.assertEqual(self.store.get_task(task_id)["summary"], "去立德楼见学长")

    def test_rename_with_a_title_the_user_never_said_does_not_write(self) -> None:
        # 实测过的那一条：用户让算班费，模型把「算这个月的班费」改名成「交班会材料」，
        # 用户这句话里没有「班会材料」几个字——编出来的标题一个字都不许写库。
        task_id = self.store.upsert_task(task_key="manual:fee", summary="算这个月的班费", source="manual", status="open")
        result = chat_turn(
            self.store, self.settings, "session1234", "帮我把这个月的班费算一下",
            poster=lambda messages: _reply("改好了", [{"name": "rename", "task_id": str(task_id), "summary": "交班会材料"}]),
        )
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.get_task(task_id)["summary"], "算这个月的班费")
        self.assertIn("没改成", result["say"])
        self.assertNotIn("改好了", result["say"])

    def test_blank_task_id_falls_back_to_the_title_in_the_sentence(self) -> None:
        # 实测过：模型把 task_id 漏成空串，用户明明说了「把还书那一件标成完成」。
        # 这句话里恰好能定到一件，就跟上；不定到就不写，绝不拿表里第一条顶。
        task_id = self.store.upsert_task(task_key="manual:book", summary="去图书馆还书", source="manual", status="open")
        result = chat_turn(
            self.store, self.settings, "session1234", "把还书那一件标成完成",
            poster=lambda messages: _reply("改好了", [{"name": "act", "task_id": "", "action": "done"}]),
        )
        self.assertTrue(result["changed"])
        self.assertEqual(self.store.get_task(task_id)["status"], "done")

    def test_blank_task_id_with_two_named_tasks_does_not_write(self) -> None:
        left = self.store.upsert_task(task_key="manual:a", summary="交材料给老师", source="manual", status="open")
        right = self.store.upsert_task(task_key="manual:b", summary="印材料两份", source="manual", status="open")
        result = chat_turn(
            self.store, self.settings, "session1234", "把材料那件标成完成",
            poster=lambda messages: _reply("改好了", [{"name": "act", "task_id": "", "action": "done"}]),
        )
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.get_task(left)["status"], "open")
        self.assertEqual(self.store.get_task(right)["status"], "open")
        self.assertIn("说清是哪一件", result["say"])

    def test_open_group_task_is_not_deleted(self) -> None:
        # 群消息抽出来的待开件不许真删：出处那条消息还在，删了下次抽取又冒回来。
        # 用户说「删掉」时替他按忽略办（行留着、状态变已忽略），并在 detail 里说清，
        # 不再回一句「只能忽略，不能删除」把活推回去。
        task_id = self.store.upsert_task(task_key="digest:group", summary="劳动课", source="qq", status="open")
        seen = []

        def poster(messages):
            seen.append(messages)
            if any(str(item.get("content") or "").startswith("工具结果") for item in messages):
                return _reply("")
            return _reply("删掉", [{"name": "act", "task_id": str(task_id), "action": "delete", "confirm": True}])

        chat_turn(self.store, self.settings, "session1234", "删掉劳动课", poster=poster)
        kept = self.store.get_task(task_id)
        self.assertIsNotNone(kept, "行不许真删")
        self.assertEqual(kept["status"], "dismissed")
        self.assertIn("按忽略处理", json.dumps(seen, ensure_ascii=False))

    def test_http_error_detail(self) -> None:
        import io
        from unittest.mock import patch
        from urllib.parse import quote

        from noticehub.application.agent_chat import _post

        key = 'sk-unit/secret+value'
        self.settings.dashscope_api_key = key
        message = 'Incorrect API key provided: ' + key + ' encoded=' + quote(key, safe='') + ' Bearer other-secret'
        cases = [
            (json.dumps({'error': {'message': message}}).encode(), 'Incorrect API key provided:'),
            (json.dumps({'error': {'message': 'Quota exceeded'}}).encode(), 'Quota exceeded'),
            (b'<html>private proxy error</html>', ''),
            (b'{bad json', ''), (b'[]', ''),
            (b'{"error":{"message":{"token":"hidden"}}}', ''),
            (json.dumps({'error': {'message': 'x' * 230 + key + ' trailing'}}).encode(), 'x' * 230 + '***'),
        ]
        for raw, detail in cases:
            with self.subTest(detail=detail):
                error = urllib.error.HTTPError(self.settings.dashscope_endpoint, 401, 'Unauthorized', {}, io.BytesIO(raw))
                with patch('urllib.request.urlopen', side_effect=error), self.assertLogs(
                    'noticehub.application.agent_chat', level='WARNING'
                ) as logs:
                    with self.assertRaises(RuntimeError) as caught:
                        _post(self.settings, [{"role": "user", "content": "今天有什么"}])
                # 异常文本只留状态码；厂商正文进日志，且已经脱敏。
                self.assertEqual(str(caught.exception), '模型请求失败：HTTP 401')
                logged = ' '.join(record.getMessage() for record in logs.records)
                if detail:
                    self.assertIn(detail, logged)
                for secret in (key, quote(key, safe=''), 'other-secret', 'hidden', '<html>'):
                    self.assertNotIn(secret, logged)
                self.assertLessEqual(len(logged), len('模型请求失败：HTTP 401 ') + 240)
        # 上面那串只给日志；对话这层不许把厂商原文端给用户，要落到本地兜底。
        error = urllib.error.HTTPError(self.settings.dashscope_endpoint, 401, 'Unauthorized', {}, io.BytesIO(cases[0][0]))
        with patch('urllib.request.urlopen', side_effect=error):
            result = chat_turn(self.store, self.settings, 'errorcase456', '今天有什么')
        self.assertTrue(result['fallback'])
        for word in ('HTTP', '401', 'Incorrect', 'help.aliyun.com', key):
            self.assertNotIn(word, result['say'])

    def test_without_a_key_the_page_keeps_the_old_parser(self) -> None:
        self.assertFalse(chat_ready(_Settings()))
        result = chat_turn(self.store, _Settings(), "session1234", "完成实验")
        self.assertTrue(result["fallback"])
        self.assertFalse(result["changed"])


class AgentChatRouteTest(unittest.TestCase):
    def test_static_table_does_not_grow(self) -> None:
        text = (PROJECT_ROOT / "noticehub" / "routes.py").read_text(encoding="utf-8")
        self.assertNotIn(AGENT_CHAT_PATH, text)
        self.assertNotIn(AGENT_CHAT_PATH, POST_ROUTES)
        previous = os.environ.get("NOTICEHUB_AGENT_SHELL")
        os.environ["NOTICEHUB_AGENT_SHELL"] = "0"
        try:
            self.assertIsNone(optional_post(AGENT_CHAT_PATH))
            self.assertIsNone(optional_get(AGENT_CHAT_PATH))
        finally:
            if previous is None:
                os.environ.pop("NOTICEHUB_AGENT_SHELL", None)
            else:
                os.environ["NOTICEHUB_AGENT_SHELL"] = previous

    def test_http_returns_route_trace_and_failure_without_stack(self) -> None:
        from unittest.mock import patch
        from noticehub.config import Settings
        from noticehub.webapp import TaskWebServer
        from tests.test_route_tools import POIS

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'NOTICEHUB_AGENT_SHELL': '1'}):
            (Path(folder) / 'campus_poi.json').write_text(json.dumps(POIS), encoding='utf-8')
            store = Store(Path(folder) / 'api.sqlite3')
            settings = Settings(web_host='127.0.0.1', web_token='secret', web_port=0, data_dir=Path(folder))
            settings.llm_enabled = True
            settings.llm_backend = 'auto'
            settings.dashscope_api_key = 'unit-key'
            server = TaskWebServer(settings, store)
            self.assertTrue(server.start())
            try:
                url = 'http://127.0.0.1:%s%s' % (server.server.server_address[1], AGENT_CHAT_PATH)
                for points, ok in [(['起点楼', '远处楼', '中间楼'], True), (['不存在楼'], False)]:
                    with self.subTest(points=points), patch('noticehub.application.agent_chat._post', side_effect=[
                        _reply('', [dict(name='plan_route', points=points)]), _reply(''),
                    ]):
                        request = urllib.request.Request(url, method='POST',
                            data=json.dumps(dict(text='规划路线', session_id='httproute123')).encode(),
                            headers={'Content-Type': 'application/json', 'X-Token': 'secret'})
                        with urllib.request.urlopen(request, timeout=5) as response:
                            self.assertEqual(response.status, 200)
                            body = json.loads(response.read())
                        call = next(row for row in body['trace'] if row['kind'] == 'call')
                        self.assertEqual(call['ok'], ok)
                        self.assertFalse(body['changed'])
                        if ok:
                            self.assertEqual(call['result']['saved_m'], 300)
                        else:
                            self.assertIn('找不到', body['say'])
            finally:
                server.stop()

    def test_http_falls_back_until_a_key_exists(self) -> None:
        previous = os.environ.get("NOTICEHUB_AGENT_SHELL")
        os.environ["NOTICEHUB_AGENT_SHELL"] = "0"
        if previous is None:
            self.addCleanup(os.environ.pop, "NOTICEHUB_AGENT_SHELL", None)
        else:
            self.addCleanup(os.environ.__setitem__, "NOTICEHUB_AGENT_SHELL", previous)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        from noticehub.config import Settings
        from noticehub.webapp import TaskWebServer

        store = Store(Path(folder.name) / "api.sqlite3")
        settings = Settings(web_host="127.0.0.1", web_token="secret", web_port=0, data_dir=Path(folder.name) / "data")
        settings.dashscope_api_key = ""
        settings.llm_backend = "auto"
        server = TaskWebServer(settings, store)
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        base = "http://127.0.0.1:%s" % server.server.server_address[1]

        def post() -> tuple[int, dict]:
            request = urllib.request.Request(
                base + AGENT_CHAT_PATH,
                data=json.dumps({"text": "你好", "session_id": "session1234"}).encode(),
                headers={"Content-Type": "application/json", "X-Token": "secret"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read().decode())
            except urllib.error.HTTPError as error:
                body = json.loads(error.read().decode() or "{}")
                error.close()
                return error.code, body

        status, body = post()
        self.assertEqual(status, 404)
        os.environ["NOTICEHUB_AGENT_SHELL"] = "1"
        status, body = post()
        self.assertEqual(status, 200)
        self.assertTrue(body["fallback"])


class AgentPostTest(unittest.TestCase):
    """真正发请求那一步：本机 Ollama 要关掉思考，读超时不能断在 socket 上。"""

    def test_local_ollama_turns_reasoning_off(self) -> None:
        from noticehub.application.agent_chat import _payload

        payload = _payload(_Settings(llm_backend="ollama"), [{"role": "user", "content": "今天有什么"}])
        self.assertEqual(payload["reasoning_effort"], "none")

    def test_cloud_backend_keeps_the_request_plain(self) -> None:
        from noticehub.application.agent_chat import _payload

        payload = _payload(_Settings(llm_backend="auto"), [{"role": "user", "content": "今天有什么"}])
        self.assertNotIn("reasoning_effort", payload)

    def test_read_timeout_becomes_one_sentence(self) -> None:
        from unittest import mock

        from noticehub.application.agent_chat import _post

        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(RuntimeError) as caught:
                _post(_Settings(llm_backend="ollama"), [{"role": "user", "content": "今天有什么"}])
        self.assertIn("模型太慢", str(caught.exception))

    def test_local_model_gets_a_longer_read_timeout(self) -> None:
        # 35B 本机模型冷启动（装进显存）实测一分钟上下，云端那 25 秒上限会把第一轮直接掐掉。
        # 本机模型也不许被通用的 llm_timeout（默认 60）压回去：实测第一句 60.6 秒被判超时，
        # 用户第一句话就失败。所以 ollama 一律用足 90 秒，与 llm_timeout 设成多少无关。
        from unittest import mock

        from noticehub.application.agent_chat import _post

        seen = []

        def fake_urlopen(request, timeout=None):
            seen.append(timeout)
            raise TimeoutError("timed out")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            for backend, budget in (("ollama", 120), ("ollama", 60), ("auto", 120)):
                with self.assertRaises(RuntimeError):
                    _post(
                        _Settings(llm_backend=backend, llm_timeout=budget),
                        [{"role": "user", "content": "在吗"}],
                    )
        self.assertEqual(seen[0], 90)
        self.assertEqual(seen[1], 90)
        self.assertEqual(seen[2], 25)

    def test_vision_gets_its_own_longer_timeout_and_sends_the_image(self) -> None:
        # 读图比读一句话重：本地 35B 认一张课表实测 94.8 秒，跟着对话的 90 秒会被掐掉，
        # 而读图又是「选一张截图」这种一步到位的动作，不能折成「再试一次」。
        from unittest import mock

        from noticehub.application.agent_chat import ask_vision

        seen = []

        def fake_urlopen(request, timeout=None):
            seen.append((timeout, json.loads(request.data.decode("utf-8"))))
            raise TimeoutError("timed out")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # 读不成返回 None，不抛栈：这条路径上的异常都给上层换成一句人话。
            self.assertIsNone(ask_vision(_Settings(llm_backend="ollama"), "抄课表", "data:image/png;base64,AAAA"))
        budget, payload = seen[0]
        self.assertEqual(budget, 180)
        parts = payload["messages"][1]["content"]
        self.assertEqual(parts[0]["type"], "text")
        self.assertEqual(parts[1]["type"], "image_url")
        self.assertEqual(parts[1]["image_url"]["url"], "data:image/png;base64,AAAA")

    def test_vision_failures_never_hand_back_vendor_text(self) -> None:
        """没钥匙／钥匙错／超时：返回 None，日志里有，返回值里一个字都不留。"""
        import io
        from unittest import mock

        from noticehub.application.agent_chat import ask_vision

        key = "sk-unit/secret"
        bodies = {
            "no key": b'{"error":{"message":"You didn\'t provide an API key. You need to provide your API key '
                      b'in the Authorization header, using Bearer auth."}}',
            "wrong key": json.dumps({"error": {"message": "Incorrect API key provided: " + key}}).encode(),
        }
        for name, body in bodies.items():
            with self.subTest(name):
                error = urllib.error.HTTPError("https://example.invalid/v1/chat/completions", 401, "Unauthorized", {}, io.BytesIO(body))
                settings = _Settings(dashscope_api_key=key)
                with mock.patch("urllib.request.urlopen", side_effect=error), self.assertLogs(
                    "noticehub.application.agent_chat", level="WARNING"
                ) as logs:
                    self.assertIsNone(ask_vision(settings, "抄课表", "data:image/png;base64,AAAA"))
                self.assertTrue(any("HTTP 401" in line for line in logs.output))
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")), self.assertLogs(
            "noticehub.application.agent_chat", level="WARNING"
        ) as logs:
            self.assertIsNone(ask_vision(_Settings(), "抄课表", "data:image/png;base64,AAAA"))
        self.assertTrue(any("读图没成功" in line for line in logs.output))


class SetPlaceToolTest(unittest.TestCase):
    """set_place：把待办的地点标出来，标对才排进行程；认不出/对不上一个字都不写。"""

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "chat.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")
        self.settings.data_dir = self.tmp.name

    def _turn(self, session, message, calls):
        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", calls)

        return chat_turn(self.store, self.settings, session, message, poster=poster)

    def test_success_writes_hint_and_places_task(self) -> None:
        """标对地点：place_hint 落库，返回的 plan 里这件有了地点并进得了今天的趟。"""
        task_id = self.store.upsert_task(
            task_key="manual:place1", summary="还书", source="manual", status="open",
        )
        with patch("noticehub.application.agent_plan.now_local", return_value=dt.datetime(2026, 11, 17, 9, 0)):
            result = self._turn("sessplace1", "还书那件在图书馆", [dict(name="set_place", task_id=task_id, place="图书馆")])
        call = [row for row in result["trace"] if row["kind"] == "call"][0]
        self.assertEqual(call["tool"], "set_place")
        self.assertTrue(call["ok"])
        self.assertEqual(self.store.get_task(task_id)["place_hint"], "library")
        self.assertTrue(result["changed"])
        self.assertIn("图书馆", call["detail"])
        placed = any(
            stop.get("task_id") == task_id and stop.get("place") == "图书馆"
            for trip in call["result"]["trips"]
            for stop in trip["stops"]
        )
        self.assertTrue(placed)
        self.assertEqual(result["say"], call["detail"])

    def test_unknown_place_refuses_and_writes_nothing(self) -> None:
        """地点认不出：把那句拒绝原样交回，库里 place_hint 还是空。"""
        task_id = self.store.upsert_task(task_key="manual:place2", summary="取快递", source="manual", status="open")
        result = self._turn("sessplace2", "取快递放火星", [dict(name="set_place", task_id=task_id, place="火星")])
        call = [row for row in result["trace"] if row["kind"] == "call"][0]
        self.assertEqual(call["tool"], "set_place")
        self.assertFalse(call["ok"])
        self.assertIn("不是校园里的地点", call["detail"])
        self.assertEqual(self.store.get_task(task_id)["place_hint"], "")
        self.assertFalse(result["changed"])

    def test_ambiguous_title_writes_nothing(self) -> None:
        """两条都叫这个名就不猜：不写库，明说有好几件。"""
        left = self.store.upsert_task(task_key="manual:ambig1", summary="劳动课上午", source="manual", status="open")
        right = self.store.upsert_task(task_key="manual:ambig2", summary="劳动课下午", source="manual", status="open")
        result = self._turn("sessplace3", "劳动课在三食堂", [dict(name="set_place", title="劳动课", place="第一餐厅")])
        call = [row for row in result["trace"] if row["kind"] == "call"][0]
        self.assertEqual(call["tool"], "set_place")
        self.assertFalse(call["ok"])
        self.assertIn("劳动课", call["detail"])
        self.assertIn("说清是哪一件", call["detail"])
        self.assertEqual(self.store.get_task(left)["place_hint"], "")
        self.assertEqual(self.store.get_task(right)["place_hint"], "")
        self.assertFalse(result["changed"])

    def test_missing_place_does_not_wipe_a_place_the_user_set(self) -> None:
        """模型漏带 place 时不许把它读成「清空」：已经标好的地点一个字都不许动。"""
        task_id = self.store.upsert_task(task_key="manual:place5", summary="还书", source="manual", status="open")
        self.store.set_task_place_hint(task_id, "library")
        result = self._turn("sessplace5", "那本书那件", [dict(name="set_place", task_id=task_id)])
        call = [row for row in result["trace"] if row["kind"] == "call"][0]
        self.assertEqual(call["tool"], "set_place")
        self.assertFalse(call["ok"])
        self.assertIn("没说在哪栋楼", call["detail"])
        self.assertEqual(self.store.get_task(task_id)["place_hint"], "library")
        self.assertFalse(result["changed"])

    def test_done_task_refuses_to_write(self) -> None:
        """任务已完成：不写库并说明，不把已完成的事又标一遍。"""
        task_id = self.store.upsert_task(task_key="manual:place4", summary="交实验报告", source="manual", status="done")
        result = self._turn("sessplace4", "交实验报告在立德楼", [dict(name="set_place", task_id=task_id, place="立德楼")])
        call = [row for row in result["trace"] if row["kind"] == "call"][0]
        self.assertEqual(call["tool"], "set_place")
        self.assertFalse(call["ok"])
        self.assertIn("交实验报告", call["detail"])
        self.assertEqual(self.store.get_task(task_id)["place_hint"], "")
        self.assertFalse(result["changed"])


class ChipsTest(unittest.TestCase):
    """气泡下面的快捷胶囊：透传模型给的结构化 chips，只规整形状，不按关键词硬凑。"""

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "chips.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")
        self.settings.data_dir = self.tmp.name

    def _turn(self, chips, say="饭点到了，要不要顺路把饭吃了？"):
        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply(say, [], chips=chips)

        return chat_turn(self.store, self.settings, "sesschips", "中午怎么安排", poster=poster)

    def test_model_chips_come_out_unchanged(self) -> None:
        result = self._turn([{"label": "第一餐厅 吃饭", "text": "把第一餐厅吃饭记成常做事项"}])
        self.assertEqual(result["chips"], [{"label": "第一餐厅 吃饭", "text": "把第一餐厅吃饭记成常做事项"}])

    def test_chips_are_capped_and_the_label_falls_back_to_the_text(self) -> None:
        """5 条只留 4 条；没 label 的用 text 顶上；超过 12 字的 label 截断。"""
        result = self._turn([
            {"text": "把第一餐厅吃饭记成常做事项"},
            {"label": "这是一个特别特别长的胶囊标签", "text": "改到明天"},
            {"label": "b", "text": "b"}, {"label": "c", "text": "c"}, {"label": "d", "text": "d"},
        ])
        chips = result["chips"]
        self.assertEqual(len(chips), 4)
        self.assertEqual(chips[0]["label"], "把第一餐厅吃饭记成常做事项"[:12])
        self.assertEqual(chips[1]["label"], "这是一个特别特别长的胶囊标签"[:12])
        # text 是点了以后等于用户说的那句，一个字都不许改。
        self.assertEqual(chips[1]["text"], "改到明天")

    def test_no_chips_is_an_empty_list_not_none(self) -> None:
        """模型没给 chips：回 []，别让前端拿 None 判空。"""
        result = self._turn(None, say="今天两件，先去图书馆。")
        self.assertEqual(result["chips"], [])


class SingleSystemMessageTest(unittest.TestCase):
    """发给模型的消息只能有一条 system，而且在最前面。

    本机 Ollama 兜底时跑的是 qwen 系模板，两条 system 直接 HTTP 500
    （"System message must be at the beginning"）；DeepSeek 能忍，所以这个错只在
    断网/没钱切本机时才炸。日期和待办那份 note 并进 _SYSTEM，不再单开一条。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "sys.sqlite3")

    def test_only_one_system_message_and_it_comes_first(self) -> None:
        messages = _messages(self.store, [{"role": "user", "content": "上一句"}], "这一句", "")
        roles = [m["role"] for m in messages]
        self.assertEqual(roles.count("system"), 1)
        self.assertEqual(roles[0], "system")
        self.assertEqual(roles[-1], "user")
        self.assertEqual(messages[-1]["content"], "这一句")
        # 待办与日期那份 note 还在，只是折进了同一条 system。
        self.assertIn("今天是", messages[0]["content"])
        self.assertIn(_SYSTEM.strip()[:20], messages[0]["content"])

    def test_pending_note_also_folds_into_the_single_system(self) -> None:
        messages = _messages(self.store, [], "好", "删除 3 号待办")
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertIn("删除 3 号待办", messages[0]["content"])


class RoutineToolTest(unittest.TestCase):
    """routine：常做事项只能落在 campus_routines.json；认不出地点一个字都不写。

    用户 11-23 在 8901 上说「加一件常做的事情：食堂买饭」，得到的是「没有这个能力」+
    一件挂着「通知」标签的普通待办。这里锁三件事：常做事项真的写进去、认不出地点就拒绝、
    agent 新建的待办标签是「待办」不是「通知」。
    """

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "routine.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")
        self.settings.data_dir = self.tmp.name

    def _turn(self, session, message, calls):
        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", calls)

        return chat_turn(self.store, self.settings, session, message, poster=poster)

    def _call(self, result):
        return [row for row in result["trace"] if row["kind"] == "call"][0]

    def test_add_writes_the_routine_file(self) -> None:
        """加一条常做事项：文件里有这条、地点认成楼名，待办表里一件都不许多。"""
        result = self._turn(
            "sessroutine1", "加一件常做的事：食堂买饭",
            [dict(name="routine", action="add", title="食堂买饭", place="第一餐厅")],
        )
        call = self._call(result)
        self.assertEqual(call["tool"], "routine")
        self.assertTrue(call["ok"], call["detail"])
        self.assertIn("食堂买饭", call["detail"])
        self.assertIn("第一餐厅", call["detail"])
        self.assertTrue(result["changed"])
        routines = load_routines(self.tmp.name)
        self.assertEqual([item["title"] for item in routines], ["食堂买饭"])
        self.assertEqual(routines[0]["place"], "第一餐厅")
        # 常做事项不是待办：不许在待办表里留下任何一行。
        self.assertEqual(self.store.list_tasks(), [])

    def test_minutes_come_from_the_user_words_when_the_model_omits_them(self) -> None:
        """模型漏填 minutes 时按原话里的「30 分钟」算：漏填会退回默认 10 分钟，行程就排短了。"""
        result = self._turn(
            "sessroutine8", "记一件常做的事：第一餐厅吃饭，30 分钟",
            [dict(name="routine", action="add", title="第一餐厅吃饭，30 分钟", place="第一餐厅")],
        )
        self.assertTrue(self._call(result)["ok"], self._call(result)["detail"])
        routines = load_routines(self.tmp.name)
        self.assertEqual([item["minutes"] for item in routines], [30])

    def test_adding_the_same_thing_twice_keeps_one(self) -> None:
        """同一栋楼的同一件事加第二遍：库里只有一条，这一次是拒绝，不许报「已加进」。

        11-23 实机就是这样攒出三条第一餐厅的常做事项，行程里同一栋楼三站、待了 90 分钟。
        """
        first = self._turn(
            "sessroutine_dup", "记一件常做的事：第一餐厅吃饭，30 分钟",
            [dict(name="routine", action="add", title="第一餐厅 吃饭", place="第一餐厅", minutes=30)],
        )
        self.assertTrue(self._call(first)["ok"], self._call(first)["detail"])
        # 空白不同、全角半角不同都算同一件事。
        second = self._turn(
            "sessroutine_dup", "再把第一餐厅吃饭记成常做事项",
            [dict(name="routine", action="add", title="第一餐厅吃饭", place="第一餐厅")],
        )
        call = self._call(second)
        self.assertFalse(call["ok"], call["detail"])
        self.assertIn("已经在常做事项里了", call["detail"])
        self.assertFalse(second["changed"])
        self.assertEqual([item["title"] for item in load_routines(self.tmp.name)], ["第一餐厅 吃饭"])
        # 时长不一样也不许悄悄加第二条：说清现在记的是多少，给一条能走的路（先删再加）。
        third = self._turn(
            "sessroutine_dup", "第一餐厅吃饭改成 20 分钟",
            [dict(name="routine", action="add", title="第一餐厅吃饭", place="第一餐厅", minutes=20)],
        )
        call = self._call(third)
        self.assertFalse(call["ok"])
        self.assertIn("30 分钟", call["detail"])
        self.assertIn("先删掉再加", call["detail"])
        self.assertEqual(len(load_routines(self.tmp.name)), 1)

    def test_unknown_place_refuses_and_leaves_the_file_alone(self) -> None:
        """地点认不出：交回能选的地点，文件不生成，库里一个字节都不动。"""
        result = self._turn(
            "sessroutine2", "加一件常做的事：去火星取快递",
            [dict(name="routine", action="add", title="去火星取快递", place="火星")],
        )
        call = self._call(result)
        self.assertEqual(call["tool"], "routine")
        self.assertFalse(call["ok"])
        self.assertIn("还差地点", call["detail"])
        self.assertIn("第一餐厅", call["detail"])
        self.assertIn("第二餐厅", call["detail"])
        self.assertFalse(result["changed"])
        self.assertEqual(load_routines(self.tmp.name), [])
        self.assertFalse((Path(self.tmp.name) / "campus_routines.json").exists())

    def test_missing_place_offers_the_canteens(self) -> None:
        """用户只说「食堂买饭」、模型没给 place：报出两家餐厅让人追问，不许静默失败。

        11-23 实机原话「帮我记一件常做的事：中午去食堂买饭，大概 20 分钟」就是这么卡住的：
        「食堂」本身不是任何一处的别名（campus.py:58/59 只有一食堂/第一食堂），
        所以必须把候选说出来，模型才有东西可追问。
        """
        result = self._turn(
            "sessroutine4", "帮我记一件常做的事：中午去食堂买饭，大概 20 分钟",
            [dict(name="routine", action="add", title="中午去食堂买饭，大概 20 分钟")],
        )
        call = self._call(result)
        self.assertFalse(call["ok"])
        self.assertIn("还差地点", call["detail"])
        self.assertIn("第一餐厅", call["detail"])
        self.assertIn("第二餐厅", call["detail"])
        self.assertFalse(result["changed"])
        self.assertEqual(load_routines(self.tmp.name), [])

    def test_title_carries_the_place_when_nobody_names_it(self) -> None:
        """没人给 place、但标题里就有楼名：照样写进去，不许多问一句。"""
        result = self._turn(
            "sessroutine5", "加一件常做的事：去图书馆还书",
            [dict(name="routine", action="add", title="去图书馆还书")],
        )
        call = self._call(result)
        self.assertTrue(call["ok"], call["detail"])
        routines = load_routines(self.tmp.name)
        self.assertEqual([item["title"] for item in routines], ["去图书馆还书"])
        self.assertEqual(routines[0]["place"], "图书馆")

    def test_model_asks_back_instead_of_echoing_the_tool_error(self) -> None:
        """模型看见候选后自己追问一句：气泡留的是那句问话，不是「还差地点…」原文。

        11-23 实机的毛病就是这里——工具一拒绝，模型的句子被 detail 顶掉，
        用户只看到「没认出地点」，既没办成也没人问他去哪家。
        """
        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("去第一餐厅还是第二餐厅？")
            return _reply("", [dict(name="routine", action="add", title="中午去食堂买饭")])

        result = chat_turn(
            self.store, self.settings, "sessroutine6",
            "帮我记一件常做的事：中午去食堂买饭，大概 20 分钟", poster=poster,
        )
        self.assertEqual(result["say"], "去第一餐厅还是第二餐厅？")
        self.assertFalse(result["changed"])
        calls = [row for row in result["trace"] if row["kind"] == "call"]
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0]["ok"])
        self.assertIn("还差地点", calls[0]["detail"])
        self.assertEqual(load_routines(self.tmp.name), [])

    def test_create_refuses_a_title_that_is_already_a_routine(self) -> None:
        """拿 create 冒充 routine：同名常做事项已经在，就不许再建一条待办。

        11-23 演示库里「第一餐厅 吃饭」既在 campus_routines.json、又建了一条待办，
        行程里就是同一栋楼两行（task 10 分钟 + routine 30 分钟）。
        """
        added = self._turn(
            "sessroutine7", "加一件常做的事项：第一餐厅 吃饭",
            [dict(name="routine", action="add", title="第一餐厅 吃饭", minutes=30)],
        )
        self.assertTrue(self._call(added)["ok"], self._call(added)["detail"])
        result = self._turn("sessroutine8", "第一餐厅 吃饭", [dict(name="create", summary="第一餐厅  吃饭")])
        call = self._call(result)
        self.assertFalse(call["ok"])
        self.assertIn("已经是常做事项", call["detail"])
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.list_tasks(), [])

    def test_agent_create_lands_as_a_todo_not_a_notice(self) -> None:
        """agent 新建的待办挂「待办」，不是「通知」——用户刚口述的事不是群通知。"""
        result = self._turn("sessroutine3", "交实验报告", [dict(name="create", summary="交实验报告")])
        call = self._call(result)
        self.assertTrue(call["ok"], call["detail"])
        tasks = self.store.list_tasks()
        self.assertEqual([task["summary"] for task in tasks], ["交实验报告"])
        self.assertEqual(tasks[0]["category"], "action")
        self.assertEqual(CATEGORY_LABELS[tasks[0]["category"]], "待办")
        self.assertEqual(tasks[0]["source"], "manual")


class AgentChatStreamTest(unittest.TestCase):
    """边跑边发：过程一条一条出去，done 与旧端点返回值一字不差。

    用户 11-22 原话：「理应是用户发出 prompt → 流式的思考过程 → 然后调用工具 → 等等 → 最后给出回答」。
    这里锁的是后端那一半：谁该发、发几次、断开怎么办、上游不给流时怎么办。
    """

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "stream.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")

    @staticmethod
    def _poster(replies):
        def send(messages):
            if messages[-1]["content"].startswith("工具结果：") or messages[-1]["content"].startswith("再检查"):
                return _reply("")
            return replies.pop(0) if replies else _reply("")

        return send

    def test_emitted_steps_end_up_equal_to_the_done_trace(self) -> None:
        # day_plan 是只读查询：模型读过结果后没再说话，气泡就用它自己的汇总句。
        # 过程行不复述气泡：它写「这一跳要做什么」，同一句才不会在屏幕上出现两遍。
        events = []
        replies = [_reply("排一下今天的行程", [{"name": "day_plan"}])]
        result = chat_turn(
            self.store, self.settings, "session1234", "今天怎么安排",
            poster=self._poster(replies), emit=events.append,
        )
        steps = [event["step"] for event in events if event["type"] == "step"]
        fixes = [event for event in events if event["type"] == "step_fix"]
        self.assertFalse(result["changed"])
        # 模型读过工具结果后没再说话：气泡用工具自己的汇总句。
        self.assertTrue(result["say"].startswith("排了今天的行程："), result["say"])
        self.assertEqual(fixes, [], "plan 行不是气泡的复制品，也就没有要事后改的那一条")
        self.assertEqual(steps, result["trace"], "过程区应当与 done.trace 一字不差")
        plan = [step["text"] for step in result["trace"] if step["kind"] == "plan"]
        self.assertEqual(plan, ["排一下行程"])
        self.assertLessEqual(len(plan[0]), 24, "过程行是标签，不许长成一句话")
        self.assertNotIn(plan[0], result["say"], "过程行与气泡不许是同一句")
        self.assertEqual(events[0]["type"], "start")

    def test_local_rules_also_stream_their_own_steps(self) -> None:
        # 没配钥匙 / 关掉模型：这条路径自己造 trace 直接 return，不经过 chat_turn 后面的追加点。
        events = []
        result = chat_turn(self.store, _Settings(llm_enabled=False), "session1234", "今天还有几件没办", emit=events.append)
        self.assertTrue(result["fallback"])
        self.assertEqual(events[0]["type"], "start")
        steps = [event["step"] for event in events if event["type"] == "step"]
        self.assertGreaterEqual(len(steps), 1, "没钥匙时前端也得看见过程，不许一条都没有")
        self.assertEqual(steps, result["trace"])

    def test_client_disconnect_still_lands_the_change(self) -> None:
        # 用户关掉页面不等于撤回这句话：执行照常跑完、该落的库照常落。
        seen = []

        def broken(event):
            seen.append(event)
            raise OSError("客户端关了")

        replies = [_reply("记一条", [{"name": "create", "summary": "交实验报告 基础实验楼B203", "deadline": "2026-11-19 15:00"}])]
        result = chat_turn(
            self.store, self.settings, "session1234", "周四下午去基础实验楼交实验报告",
            poster=self._poster(replies), emit=broken,
        )
        self.assertTrue(result["changed"], "断开之后这一轮的改动必须照常落库")
        self.assertEqual(len(seen), 1, "断开后立刻停发，不再往死掉的连接写")
        summaries = [task["summary"] for task in self.store.list_tasks()]
        self.assertTrue(any("交实验报告" in text for text in summaries))

    def test_injected_poster_never_reaches_the_network(self) -> None:
        # 两千多条既有用例全靠在 poster 上假造模型回复：加流式分支后不许偷偷改走真 HTTP。
        thinks, deltas = [], []

        def explode(*args, **kwargs):
            raise AssertionError("注入 poster 时不许打真网络")

        with patch("urllib.request.urlopen", side_effect=explode):
            result = chat_turn(
                self.store, self.settings, "session1234", "在吗",
                poster=lambda messages: _reply("在"), emit=lambda event: None,
                on_delta=deltas.append, on_think=thinks.append,
            )
        self.assertEqual(result["say"], "在")
        self.assertEqual((thinks, deltas), ([], []))


class AgentPostStreamTest(unittest.TestCase):
    """_post 的流式分支：reasoning 只进 think，正文只进 delta，解析不了就退回非流式。"""

    def test_streaming_upstream_separates_reasoning_from_the_answer(self) -> None:
        from noticehub.application.agent_chat import _post

        frames = [
            'data: {"choices":[{"delta":{"role":"assistant"}}]}',
            'data: {"choices":[{"delta":{"reasoning_content":"先看有没有钥匙"}}]}',
            'data: {"choices":[{"delta":{"content":"好的"}}]}',
            "data: [DONE]",
        ]

        class Fake:
            headers = {"Content-Type": "text/event-stream; charset=utf-8"}

            def __iter__(self):
                return iter([line.encode("utf-8") for line in frames])

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        thinks, deltas = [], []
        with patch("urllib.request.urlopen", return_value=Fake()):
            text = _post(
                _Settings(dashscope_api_key="sk-test"), [{"role": "user", "content": "在吗"}],
                stream=True, on_delta=deltas.append, on_think=thinks.append,
            )
        self.assertEqual(text, "好的")
        self.assertEqual(thinks, ["先看有没有钥匙"])
        self.assertEqual(deltas, ["好的"], "思考文字不许混进回答正文")

    def test_non_streaming_upstream_sends_no_think_or_delta(self) -> None:
        from noticehub.application.agent_chat import _post

        body = json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": "好的", "reasoning_content": "想了半天"}}]},
            ensure_ascii=False,
        ).encode("utf-8")

        class Fake:
            headers = {"Content-Type": "application/json"}

            def read(self, *args):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        thinks, deltas = [], []
        with patch("urllib.request.urlopen", return_value=Fake()):
            text = _post(
                _Settings(dashscope_api_key="sk-test"), [{"role": "user", "content": "在吗"}],
                stream=True, on_delta=deltas.append, on_think=thinks.append,
            )
        self.assertEqual(text, "好的")
        self.assertEqual((thinks, deltas), ([], []), "上游没给流式就别发 think/delta，更不许编")


class SayDeltaStreamTest(unittest.TestCase):
    """正文是协议 JSON 时，只有 say 那个字符串可以逐片流给用户。

    用户 20:32 的口径：思考已经逐字流出来了，但「最后给出回答」这一步还是整句落地。
    这里锁的是最容易切坏的地方：转义、代理对、跨 chunk 边界、没有 say、calls 混进来。
    """

    @staticmethod
    def _gate():
        from noticehub.application.agent_chat import _prose_gate

        deltas: list[str] = []
        return _prose_gate(deltas.append), deltas

    def test_say_with_escapes_split_across_chunks_equals_the_final_answer(self) -> None:
        say = '他说"好"\n第二行还有\\反斜杠和中文'
        # ensure_ascii=True：中文写成 \uXXXX，正好落在最容易切坏的边界上。
        body = json.dumps({"say": say, "calls": [{"name": "day_plan"}]}, ensure_ascii=True)
        self.assertIn('\\"', body)
        self.assertIn("\\n", body)
        self.assertIn("\\u", body)
        gate, deltas = self._gate()
        for index in range(0, len(body), 3):
            gate(body[index : index + 3])
        self.assertEqual("".join(deltas), say, "拼起来的 delta 必须恰好等于最终的 say")
        self.assertGreater(len(deltas), 1, "必须是一片一片到，不是最后一股脑到")
        joined = "".join(deltas)
        for leak in ("calls", "day_plan", '"say"', "{"):
            self.assertNotIn(leak, joined, "calls 那半段一个字都不许进 delta")

    def test_json_without_say_sends_no_delta_at_all(self) -> None:
        body = json.dumps({"calls": [{"name": "day_plan"}], "note": "先排行程"}, ensure_ascii=False)
        gate, deltas = self._gate()
        for index in range(0, len(body), 4):
            gate(body[index : index + 4])
        self.assertEqual(deltas, [], "没有 say 就一帧都不发，别把协议漏给用户")

    def test_plain_prose_still_streams_verbatim(self) -> None:
        # 散文退路（正文不是 JSON）保持原样：来一片发一片，不扣。
        gate, deltas = self._gate()
        for piece in ["今天", "没有", "待办"]:
            gate(piece)
        self.assertEqual(deltas, ["今天", "没有", "待办"])

    def test_chat_turn_streams_the_answer_text_through_the_sse_upstream(self) -> None:
        # 端到端：上游把协议 JSON 切开一条条发，用户看到的是逐片的 say，不是整句。
        reset_sessions()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "say.sqlite3")
        body = _reply("今天有两件事", [])
        frames = [
            "data: " + json.dumps(
                {"choices": [{"delta": {"content": body[index : index + 4]}}]}, ensure_ascii=False,
            )
            for index in range(0, len(body), 4)
        ] + ["data: [DONE]"]

        class Fake:
            headers = {"Content-Type": "text/event-stream; charset=utf-8"}

            def __iter__(self):
                return iter([line.encode("utf-8") for line in frames])

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        deltas: list[str] = []
        with patch("urllib.request.urlopen", return_value=Fake()):
            result = chat_turn(
                store, _Settings(dashscope_api_key="sk-test"), "session1234", "今天有几件事",
                emit=lambda event: None, on_delta=deltas.append,
            )
        self.assertEqual(result["say"], "今天有两件事")
        self.assertEqual("".join(deltas), result["say"], "页面上的回答必须与 done 里那句一字不差")
        self.assertGreater(len(deltas), 1, "回答要一片一片出，不是 done 那一刻整句落地")


class DayPlanDateTest(unittest.TestCase):
    """day_plan 的 date：说哪天就排哪天，认不出按今天但必须说出来。"""

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "chat.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test", data_dir=self.tmp.name)
        self.clock = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
        self.tomorrow = (self.clock + dt.timedelta(days=1)).date()

    def _turn(self, text: str, call: dict) -> dict:
        def poster(messages):
            if messages[-1]['content'].startswith('工具结果：'):
                return _reply('')
            return _reply('', [call])

        with patch('noticehub.application.agent_chat.now_local', return_value=self.clock), \
                patch('noticehub.application.agent_plan.now_local', return_value=self.clock):
            result = chat_turn(self.store, self.settings, 'session1234', text, poster=poster)
        return [item for item in result['trace'] if item['kind'] == 'call'][0]

    def _task_due_tomorrow(self) -> None:
        # 截止在明天下午：按今天排只配一句「还没到期」，说成明天才该排进行程。
        self.store.upsert_task(
            task_key='manual:tomorrow1', summary='去图书馆还书', source='manual', status='open',
            deadline='%sT14:00' % self.tomorrow.isoformat(),
        )

    def test_day_plan_date_moves_the_plan_to_that_day(self) -> None:
        self._task_due_tomorrow()
        today = self._turn('把今天要办的事排一下', {'name': 'day_plan'})
        self.assertTrue(today['detail'].startswith('排了今天的行程：'), today['detail'])
        self.assertEqual([item['reason_code'] for item in today['result']['unscheduled']],
                         ['future_deadline'])

        later = self._turn('把明天要办的事排一下',
                           {'name': 'day_plan', 'date': self.tomorrow.isoformat()})
        placed = [stop['title'] for trip in later['result']['trips'] for stop in trip['stops']]
        self.assertIn('去图书馆还书', placed, 'date 没传到排程：明天的截止还是被当成没到期')
        self.assertTrue(later['detail'].startswith('排了明天（%s）的行程：' % self.tomorrow.isoformat()),
                        later['detail'])

    def test_day_plan_unreadable_date_falls_back_to_today_and_says_so(self) -> None:
        self._task_due_tomorrow()
        step = self._turn('把明天要办的事排一下', {'name': 'day_plan', 'date': 'tomorrow'})
        self.assertTrue(step['detail'].startswith('排了今天的行程：'), step['detail'])
        self.assertIn('没认出「tomorrow」是哪天，这一轮按今天算', step['detail'])
        self.assertEqual([item['reason_code'] for item in step['result']['unscheduled']],
                         ['future_deadline'], '认不出的日期必须降级成今天，不是静默排到明天')

    def test_day_plan_tells_the_user_the_start_point_is_borrowed(self) -> None:
        """起点沿用的是今天标的那个：detail 必须写出来，别装成那天标过、也别让用户再说一遍。"""
        from noticehub.application.agent_plan import save_here

        with patch('noticehub.application.agent_plan.now_local', return_value=self.clock):
            save_here(self.settings, {'place': '第一餐厅'})
        step = self._turn('明天从哪出发去图书馆还书',
                          {'name': 'day_plan', 'date': self.tomorrow.isoformat()})
        stamped = self.clock.date().isoformat()[5:]
        self.assertIn('起点沿用你 %s 标的' % stamped, step['detail'], step['detail'])
        self.assertEqual(step['result']['here']['borrowed_from'], self.clock.date().isoformat())
        self.assertEqual(step['result']['origin']['id'], 'canteen1')


class DayPlanPartTest(unittest.TestCase):
    """day_plan 的 part：说「下午」就从下午排，不许按早上排完在回答里道歉。

    实机那一轮：用户说「明天下午」，排出来第一趟 08:05–09:05，模型自己在回答里道歉。
    时段是排程的输入（起点时刻），后端查表换算，不交给模型。
    """

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "chat.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test", data_dir=self.tmp.name)
        self.clock = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
        self.tomorrow = (self.clock + dt.timedelta(days=1)).date()

    def _turn(self, text: str, call: dict) -> dict:
        def poster(messages):
            if messages[-1]['content'].startswith('工具结果：'):
                return _reply('')
            return _reply('', [call])

        with patch('noticehub.application.agent_chat.now_local', return_value=self.clock), \
                patch('noticehub.application.agent_plan.now_local', return_value=self.clock):
            result = chat_turn(self.store, self.settings, 'session1234', text, poster=poster)
        return [item for item in result['trace'] if item['kind'] == 'call'][0]

    def _task(self, key: str, summary: str, deadline: str = "") -> None:
        self.store.upsert_task(
            task_key='manual:%s' % key, summary=summary, source='manual', status='open',
            deadline=deadline,
        )

    def test_afternoon_part_starts_the_day_in_the_afternoon(self) -> None:
        self._task('one', '去图书馆还书')
        step = self._turn('明天下午把要办的事排一下',
                          {'name': 'day_plan', 'date': self.tomorrow.isoformat(), 'part': '下午'})
        trips = step['result']['trips']
        self.assertTrue(trips, step['detail'])
        self.assertGreaterEqual(trips[0]['start_at'], '13:30', 'part=下午 没传到排程起点')
        self.assertIn('下午', step['detail'])
        self.assertIn('13:30 出发', step['detail'])
        self.assertEqual(step['result']['date'], self.tomorrow.isoformat())

    def test_without_part_the_day_still_starts_at_eight(self) -> None:
        self._task('one', '去图书馆还书')
        step = self._turn('明天把要办的事排一下', {'name': 'day_plan',
                                                 'date': self.tomorrow.isoformat()})
        trips = step['result']['trips']
        self.assertTrue(trips, step['detail'])
        self.assertEqual(trips[0]['start_at'], '08:00')
        self.assertNotIn('出发', step['detail'], '没说时段就不该多一句出发时刻')
        self.assertEqual(step['result']['windows'][0]['start'], '08:00')

    def test_unreadable_part_falls_back_to_morning_and_says_so(self) -> None:
        self._task('one', '去图书馆还书')
        step = self._turn('明天傍晚那会儿把事排一下',
                          {'name': 'day_plan', 'date': self.tomorrow.isoformat(), 'part': '傍晚'})
        self.assertEqual(step['result']['trips'][0]['start_at'], '08:00')
        self.assertIn('没认出「傍晚」是上午还是下午，这一轮按上午算', step['detail'],
                      '认不出的时段不许静默当默认值')

    def test_noon_starts_before_noon_instead_of_at_eight(self) -> None:
        """「中午」以前认不出、落成按上午 08:00 排：饭点的事必须排在饭点。"""
        self._task('one', '去图书馆还书')
        step = self._turn('今天中午把要办的事排一下', {'name': 'day_plan', 'part': '中午'})
        self.assertNotIn('没认出', step['detail'], '「中午」不该再落成「按上午算」')
        self.assertEqual(step['result']['windows'][0]['start'], '11:30')

    def test_task_due_at_noon_stays_in_the_afternoon_and_late_arrival_is_named(self) -> None:
        # 截止在中午的事，从 13:30 起排一定赶不上：照样排进去，把几点才到说清楚。
        # 不许因为「赶不上」就把它从行程里抹掉（11-24 用户报过「改个时间，还书直接没了」）。
        self._task('noon', '图书馆交班会材料', deadline='%sT12:00' % self.clock.date().isoformat())
        morning = self._turn('今天上午把要办的事排一下', {'name': 'day_plan'})
        self.assertIn('图书馆交班会材料', [stop['title'] for trip in morning['result']['trips']
                                        for stop in trip['stops']],
                      '上午排得进的事，下午排不进才谈得上被挤掉')

        later = self._turn('今天下午再排一下', {'name': 'day_plan', 'part': '下午'})
        self.assertEqual([stop['title'] for trip in later['result']['trips']
                          for stop in trip['stops']], ['图书馆交班会材料'])
        self.assertEqual(later['result']['overflow'], [])
        self.assertTrue(any('12:00' in line and '图书馆交班会材料' in line and '最快' in line
                            for line in later['result']['warnings']),
                        later['result']['warnings'])


class HereDetailDayTest(unittest.TestCase):
    """here 报的数是「今天」的，detail 必须把这一天写出来。

    实机那一轮用户问「明天下午」：here 那行报今天重排后的 1718 米、紧跟的 day_plan 报明天的
    1498 米，两个数都没写日期，并排看像自相矛盾。
    """

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "chat.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test", data_dir=self.tmp.name)
        self.clock = now_local().replace(hour=12, minute=0, second=0, microsecond=0)
        self.tomorrow = (self.clock + dt.timedelta(days=1)).date()

    def test_here_detail_states_the_day_before_a_next_day_plan(self) -> None:
        self.store.upsert_task(task_key='manual:one', summary='去图书馆还书',
                               source='manual', status='open')
        calls = [
            {'name': 'here', 'place': '第一餐厅'},
            {'name': 'day_plan', 'date': self.tomorrow.isoformat(), 'part': '下午'},
        ]

        def poster(messages):
            if messages[-1]['content'].startswith('工具结果：'):
                return _reply('')
            return _reply('', calls)

        with patch('noticehub.application.agent_chat.now_local', return_value=self.clock), \
                patch('noticehub.application.agent_plan.now_local', return_value=self.clock):
            result = chat_turn(self.store, self.settings, 'session1234',
                               '明天下午帮我把事排一下，我在第一餐厅', poster=poster)

        steps = {row['tool']: row for row in result['trace'] if row['kind'] == 'call'}
        here, plan = steps['here'], steps['day_plan']
        # 两个数是两天的：谁都不许把裸总数丢给用户，here 必须写明是今天。
        self.assertEqual(here['result']['date'], self.clock.date().isoformat())
        self.assertEqual(plan['result']['date'], self.tomorrow.isoformat())
        self.assertIn('今天从这走', here['detail'], 'here 的数是今天的，不写日期会被读成刚才那句明天')
        self.assertIn('明天', plan['detail'])
        self.assertNotEqual(here['detail'], plan['detail'])


class ReadOnlySayTest(unittest.TestCase):
    """事实规则只管「要写、却没写成」：只读查询算出来的答案不许被一行 detail 顶掉。

    用户 11-22 实机那一轮，「图文信息楼取个快递，顺路吗」的整段回答被换成
    「排了今天的行程：2 趟、5 站、1094 米」，就是这条规则下得太宽。
    """

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "readonly.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")

    def test_read_only_answer_survives_the_summary_line(self) -> None:
        long_say = (
            "我先看今天的课表和待办，再判断顺不顺路。顺路。今天下午一趟走完："
            "15:40 从立德楼出发，两趟共 1094 米，不用为快递单独多跑一趟。"
        )

        def send(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply(long_say)
            return _reply("先排一下今天的行程", [{"name": "day_plan"}])

        events = []
        result = chat_turn(
            self.store, self.settings, "session1234", "图文信息楼取个快递，顺路吗",
            poster=send, emit=events.append,
        )
        self.assertFalse(result["changed"])
        self.assertEqual(result["say"], long_say, "只读查询的完整回答被汇总行顶掉了")
        self.assertEqual([e for e in events if e["type"] == "step_fix"], [],
                         "没有写操作，就不该有替换帧")

    def test_claiming_recorded_without_any_tool_is_still_blocked(self) -> None:
        def send(messages):
            return _reply("记下了，明天下午三点提醒你交班会材料")

        result = chat_turn(
            self.store, self.settings, "session1234", "明天下午三点交班会材料",
            poster=send,
        )
        self.assertFalse(result["changed"])
        self.assertNotIn("记下了", result["say"], "一个字都没落库，不许说记下了")
        self.assertEqual(result["say"], "还没写进待办。直接说要记的标题和时间。")
        self.assertEqual(self.store.list_tasks(), [])

    def test_claiming_the_trip_was_reshuffled_without_a_write_is_blocked(self) -> None:
        """用户报过一句「已把下午 5 点校园跑加进第一趟行程」，而那一轮库里一个字节没动。

        行程口吻（已加进/已排进/已合并）和记忆口吻一样是「声称改成了」，没落库就得顶掉。
        """

        def send(messages):
            return _reply("已把下午 5 点的校园跑加进第一趟行程，就在教学区那一趟里")

        result = chat_turn(
            self.store, self.settings, "session1234", "今天下午五点想去操场跑个校园跑",
            poster=send,
        )
        self.assertFalse(result["changed"])
        self.assertNotIn("加进第一趟行程", result["say"], "没落库却说已加进行程，这是假成功")
        self.assertIn("还没写进待办", result["say"])
        self.assertEqual(self.store.list_tasks(), [])

    def test_trip_claim_words_are_recognised(self) -> None:
        from noticehub.application.agent_chat import _missed_write

        for line in ("已排进第一趟", "已合并成一趟", "行程已更新", "已经排好", "已把校园跑加进第一趟行程"):
            self.assertTrue(_missed_write(line), line)
        self.assertFalse(_missed_write("今天 1 趟 · 5 站"))

    def test_failed_write_reports_failure_and_keeps_the_plan_line_honest(self) -> None:
        def send(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("记一条交班会材料", [{"name": "create", "summary": "交班会材料"}])

        events = []
        # 用户这句话里没有「交班会材料」这几个字，create 会被拒（要写、却没写成）。
        result = chat_turn(
            self.store, self.settings, "session1234", "顺路吗今天怎么走",
            poster=send, emit=events.append,
        )
        calls = [step for step in result["trace"] if step["kind"] == "call"]
        self.assertEqual([step["ok"] for step in calls], [False])
        self.assertFalse(result["changed"])
        self.assertIn("没记", result["say"], "写失败必须说失败，不许用成功口吻")
        self.assertEqual(self.store.list_tasks(), [])
        steps = [event["step"] for event in events if event["type"] == "step"]
        self.assertEqual(steps, result["trace"], "过程区要与 done.trace 一致")
        plan = [step["text"] for step in steps if step["kind"] == "plan"]
        self.assertEqual(plan, ["记一条待办"], "过程行只说这一跳在做什么")
        self.assertNotIn(plan[0], result["say"], "过程行不许复述气泡，也不许包着它")

    def test_silent_model_bubble_uses_detail_while_plan_line_stays_short(self) -> None:
        """模型这一跳一个字没说、气泡改用工具 detail：过程行仍是这一跳的短说明。

        否则用户左边过程区写「先排一下今天的行程」、气泡写「排了今天的行程：…」，
        同一件事两个说法（11-23 用户报的是同一句被画两遍）。
        """

        def send(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("先排一下今天的行程", [{"name": "day_plan"}])

        events = []
        result = chat_turn(
            self.store, self.settings, "session1234", "今天怎么走",
            poster=send, emit=events.append,
        )
        detail = [step for step in result["trace"] if step["kind"] == "call"][0]["detail"]
        self.assertEqual(result["say"], detail, "模型没说话，气泡就该是那条 detail")
        steps = [event["step"] for event in events if event["type"] == "step"]
        self.assertEqual(steps, result["trace"], "过程区要与 done.trace 一致")
        plan = [step["text"] for step in steps if step["kind"] == "plan"]
        self.assertEqual(plan, ["排一下行程"])
        self.assertLessEqual(len(plan[0]), 24, "过程行是标签，不许长成一句话")
        self.assertNotIn(plan[0], result["say"], "过程行与气泡不许是同一句")

    def test_act_detail_names_the_task_instead_of_the_action_code_and_its_id(self) -> None:
        """用户读的那行是「已完成「还书」」，不是「已done 3」。

        11-23 demo 上「把「还书」标成今天做完」的过程行写的是「已done 3」：英文动作码
        加一个裸数据库 id，等于把内部参数摊到用户眼前。动作要说中文，待办要说标题。
        """
        cases = [
            ("done", "已完成", "还书"),
            ("dismiss", "已忽略", "找同学拿材料"),
            ("snooze", "已推迟", "交班会材料"),
        ]
        for action, label, summary in cases:
            with self.subTest(action=action):
                task_id = self.store.upsert_task(
                    task_key="manual:act-" + action, summary=summary, source="manual", status="open",
                )

                def poster(messages):
                    if messages[-1]["content"].startswith("工具结果："):
                        return _reply("")
                    return _reply("", [dict(name="act", task_id=str(task_id), action=action)])

                result = chat_turn(
                    self.store, self.settings, "sessact" + action,
                    "把「%s」%s" % (summary, label), poster=poster,
                )
                call = [step for step in result["trace"] if step["kind"] == "call"][0]
                self.assertTrue(call["ok"], call["detail"])
                self.assertIn(summary, call["detail"], "过程行要报标题，不报 id")
                self.assertIn(label, call["detail"], "动作要说中文")
                self.assertNotIn(action, call["detail"], "英文动作码不许出现在用户读的那行")
                self.assertNotIn(str(task_id), call["detail"], "不许把数据库 id 摊给用户")
                self.assertEqual(result["say"], call["detail"], "模型没说话，气泡就是那行 detail")

        # 认不出的动作：同样不许露英文码，也不许把 Store 那句 unsupported action 原样抛给用户。
        task_id = self.store.upsert_task(
            task_key="manual:act-unknown", summary="交班会材料", source="manual", status="open",
        )

        def poster_unknown(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", [dict(name="act", task_id=str(task_id), action="archive")])

        result = chat_turn(
            self.store, self.settings, "sessactunknown", "把「交班会材料」归档", poster=poster_unknown,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertFalse(call["ok"])
        self.assertIn("不认识这个动作", call["detail"])
        self.assertNotIn("archive", call["detail"], "不许把模型给的动作码摊给用户")
        self.assertNotIn("unsupported", call["detail"], "Store 的英文报错不许原样冒出来")

        # reschedule 同一把尺子：只写「已改期」等于没说改的是哪一件。
        book = self.store.upsert_task(
            task_key="manual:resched", summary="还书", source="manual", status="open",
            deadline="2026-11-24T18:00",
        )

        def poster_reschedule(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", [dict(name="reschedule", task_id=str(book), deadline="2026-11-25T09:00")])

        result = chat_turn(
            self.store, self.settings, "sessresched", "把「还书」改到后天上午九点", poster=poster_reschedule,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertTrue(call["ok"], call["detail"])
        self.assertIn("已改期", call["detail"])
        self.assertIn("还书", call["detail"], "改期也要报标题，别只说「已改期」")
        self.assertNotIn(str(book), call["detail"], "不许把数据库 id 摊给用户")
        self.assertEqual(result["say"], call["detail"], "模型没说话，气泡就是那行 detail")

    def test_confirm_on_an_open_task_does_not_pretend_to_change_it(self) -> None:
        """已经是待办的件再「确认」一次：说没动它，不算做成一件事。

        Store 的 confirm 对 open 也回 True（只重写 confirmed_at），于是产品说「已确认「还书」」——
        用户看着像做了一件事，其实库里除了一个时间戳什么都没变。跟「已done 3」「没改成」
        是同一类病：拿「调用发出去了」当「做成了」。
        """
        already_open = self.store.upsert_task(
            task_key="manual:cfm-open", summary="还书 图书馆", source="manual", status="open",
        )
        events_before = len(self.store.list_task_events(already_open))

        def poster(messages):
            return _reply("", [{"name": "act", "task_id": str(already_open), "action": "confirm"}])

        result = chat_turn(
            self.store, self.settings, "sesscfmopen", "确认一下还书那件", poster=poster,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertTrue(call["ok"], "这是「没事可做」，不是失败")
        self.assertFalse(result["changed"], "什么都没变，不许报 changed")
        self.assertEqual(call["detail"], "这件已经在待办里了，没动它。")
        self.assertEqual(result["say"], call["detail"], "气泡也不许说「已确认」")
        self.assertEqual(
            len(self.store.list_task_events(already_open)), events_before,
            "不许再写一条 confirmed 事件",
        )

        # 待确认的件照常确认：状态变 open、事件加一条、detail 报标题。
        candidate = self.store.upsert_task(
            task_key="manual:cfm-cand", summary="交大学物理实验报告", source="manual", status="candidate",
        )
        candidate_events = len(self.store.list_task_events(candidate))

        def poster_candidate(messages):
            return _reply("", [{"name": "act", "task_id": str(candidate), "action": "confirm"}])

        result = chat_turn(
            self.store, self.settings, "sesscfmcand", "确认交实验报告那件", poster=poster_candidate,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertTrue(call["ok"], call["detail"])
        self.assertTrue(result["changed"])
        self.assertEqual(call["detail"], "已确认「交大学物理实验报告」")
        self.assertEqual(self.store.get_task(candidate)["status"], "open")
        self.assertEqual(len(self.store.list_task_events(candidate)), candidate_events + 1)

    def test_act_failure_explains_the_state_instead_of_bare_no(self) -> None:
        """没做成时说清是哪一种没做成，不再只回三个字「没改成」。

        11-23 用户原话「把「交班会材料 立行楼302」重新打开」，模型给的码是对的（reopen），
        件本来就是 open，Store 返回 False，理由被压成「没改成」——用户看不出是「已经是
        这个状态、没动它」还是「真没做成」。两支要分开说话。
        """

        def run(action, status, key, summary):
            task_id = self.store.upsert_task(
                task_key=key, summary=summary, source="manual", status=status,
            )

            def poster(messages):
                if messages[-1]["content"].startswith("工具结果："):
                    return _reply("")
                return _reply("", [dict(name="act", task_id=str(task_id), action=action)])

            result = chat_turn(
                self.store, self.settings, "sessmiss" + key.replace(":", "-"),
                "把「%s」改一下" % summary, poster=poster,
            )
            return [step for step in result["trace"] if step["kind"] == "call"][0]

        cases = (
            ("reopen", "open", "manual:miss-reopen", "交班会材料 立行楼302", "还开着", True),
            ("done", "done", "manual:miss-done", "取生活用品 1号楼", "已经完成", True),
            ("dismiss", "dismissed", "manual:miss-dismiss", "找同学拿材料 立德楼512", "已经忽略", True),
            ("confirm", "expired", "manual:miss-confirm", "还书 图书馆", "已经过期", False),
        )
        for action, status, key, summary, expect, noop in cases:
            with self.subTest(action=action, status=status):
                call = run(action, status, key, summary)
                self.assertFalse(call["ok"])
                self.assertIn(expect, call["detail"], call["detail"])
                if noop:
                    self.assertNotIn("没改成", call["detail"], "状态本来就到位，别用「没改成」吓人")
                else:
                    self.assertTrue(
                        call["detail"].startswith("没改成："), call["detail"]
                    )
                self.assertNotIn(action, call["detail"], "动作码不许摊给用户")
                self.assertNotIn(key, call["detail"])

        # 件不在了也是真失败，要说「不在了」，同样是四个字以内的裸回绝不许出现。
        task_id = self.store.upsert_task(
            task_key="manual:miss-gone", summary="过期的通知", source="manual", status="open",
        )

        def poster_gone(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", [dict(name="act", task_id="999999", action="done")])

        result = chat_turn(
            self.store, self.settings, "sessmissgone", "把 999999 标成完成", poster=poster_gone,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertFalse(call["ok"])
        self.assertIn("不在了", call["detail"], call["detail"])
        self.assertTrue(call["detail"].startswith("没改成："), call["detail"])
        self.assertEqual(self.store.get_task(task_id)["status"], "open", "别顺手改了别的件")

        # 正常路径不跟着变：做成了仍是「已完成「标题」」。
        ok_id = self.store.upsert_task(
            task_key="manual:miss-ok", summary="交大学物理实验报告", source="manual", status="open",
        )

        def poster_ok(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", [dict(name="act", task_id=str(ok_id), action="done")])

        result = chat_turn(
            self.store, self.settings, "sessmissok", "把「交大学物理实验报告」标成完成", poster=poster_ok,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertTrue(call["ok"], call["detail"])
        self.assertEqual(call["detail"], "已完成「交大学物理实验报告」")

        # 改标题那条也是同一支：id 不存在时说「不在了」，不许只回三个字。
        def poster_rename(messages):
            return _reply("", [{"name": "rename", "task_id": "999998", "summary": "改个名字"}])

        result = chat_turn(
            self.store, self.settings, "sessmissrename", "把 999998 改名叫改个名字",
            poster=poster_rename,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertFalse(call["ok"])
        self.assertIn("不在了", call["detail"], call["detail"])


class PlanLineLabelTest(unittest.TestCase):
    """过程行只写「这一跳要做什么」，回答只进气泡：同一句不许被画两遍。

    用户 11-23 报的：「再排明天下午明天下午从博雅居出发…」——过程行抄了模型那一跳
    的 say，气泡又说了一遍同一件事，屏幕上就成了叠词。
    """

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "label.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test", data_dir=self.tmp.name)

    @staticmethod
    def _poster(*replies):
        queue = list(replies)

        def send(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return queue.pop(0) if queue else _reply("")

        return send

    def test_delete_on_a_group_task_dismisses_it_and_says_so(self) -> None:
        """群消息抽出来的待开件，用户说「删了」→ 按忽略执行并说清原因，不是回绝。

        11-23 用户说「把这条删了」，模型按规则给 dismiss 之前先给了 delete，被守卫回绝，
        用户看到的是一句「只能忽略，不能删除」——活没干、还得再发一遍。改成替他做完：
        行留着（出处还在，删了下次抽取又冒出来），状态变已忽略，detail 说明白。
        手动记的、已完成的删除仍走二次确认，破坏性没放宽。
        """
        from_group = self.store.upsert_task(
            task_key="demo-msg-001", summary="交班会材料 立行楼302", source="qqbot", status="open",
        )

        def poster(messages):
            return _reply("", [{"name": "act", "task_id": str(from_group), "action": "delete"}])

        result = chat_turn(
            self.store, self.settings, "sessdelgroup", "把这条删了", poster=poster,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertTrue(call["ok"], call["detail"])
        self.assertIn("已忽略", call["detail"])
        self.assertIn("交班会材料 立行楼302", call["detail"])
        self.assertIn("按忽略处理", call["detail"], "得说清是替他按忽略办的")
        kept = self.store.get_task(from_group)
        self.assertIsNotNone(kept, "行要留着：出处还在，删了下次抽取又冒出来")
        self.assertEqual(kept["status"], "dismissed")

        # 手动记的待开件：删除仍要二次确认，第一次不许真删。
        manual_id = self.store.upsert_task(
            task_key="manual:delq", summary="自己记的一件事", source="manual", status="open",
        )

        def poster_manual(messages):
            return _reply("", [{"name": "act", "task_id": str(manual_id), "action": "delete"}])

        result = chat_turn(
            self.store, self.settings, "sessdelmanual", "把我自己记的那件删了", poster=poster_manual,
        )
        call = [step for step in result["trace"] if step["kind"] == "call"][0]
        self.assertFalse(call["ok"])
        self.assertIn("确认", call["detail"])
        self.assertIsNotNone(self.store.get_task(manual_id), "没确认前不许删")

    def test_reopen_accepts_the_title_wrapped_in_quotes(self) -> None:
        """模型把标题连着引号/书名号一起回传（「交班会材料 立行楼302」）也要认得出来。

        11-23 实测 9 句「重新打开」里有 3 句丢了：标题带着「」回来，包含匹配拿整串去比，
        一条都命不中，用户看到的是「没有标题里含「「交班会材料 立行楼302」」的待办」。
        只剥最外层成对引号，标题里的书名号得留着（《大学物理》是标题的一部分）。
        """
        cases = (
            ("manual:q1", "交班会材料 立行楼302", "「交班会材料 立行楼302」"),
            ("manual:q2", "《大学物理》实验报告", "「《大学物理》实验报告」"),
            ("manual:q3", "还书 图书馆", "“还书 图书馆”"),
        )
        for key, summary, spoken in cases:
            with self.subTest(summary=summary):
                task_id = self.store.upsert_task(
                    task_key=key, summary=summary, source="manual", status="done",
                )

                def poster(messages, spoken=spoken):
                    # 模型把标题塞进 task_id 字段，还连着引号一起回传——实测就是这样丢的。
                    return _reply("", [{"name": "act", "task_id": spoken, "action": "reopen"}])

                result = chat_turn(
                    self.store, self.settings, "sessq" + key.replace(":", "-"),
                    "把%s重新打开" % spoken, poster=poster,
                )
                call = [step for step in result["trace"] if step["kind"] == "call"][0]
                self.assertTrue(call["ok"], call["detail"])
                self.assertIn(summary, call["detail"])
                self.assertEqual(self.store.get_task(task_id)["status"], "open")

    def test_nested_call_args_are_unwrapped_and_the_same_action_runs_once(self) -> None:
        """模型把参数多包一层（`{"name":"here","args":{…}}`）也要能认，且只执行一次。

        11-23 实测 29 条模拟句里 6 条被模型这么包：外层没有 `place`，`here` 拿到空地点，
        用户看到的是「不知道你在哪」。更糟的是 `_call_key` 拿「除 name 外全部键」做去重键，
        扁平与嵌套会被当成两件不同的事各执行一遍——那是重复写库。
        """
        seen: list[str] = []
        replies = [
            _reply("先记下你在博雅居", [{"name": "here", "place": "博雅居"}]),
            _reply("", [{"name": "here", "args": {"place": "博雅居"}}]),
        ]

        def poster(messages):
            seen.append(messages[-1]["content"])
            return replies.pop(0) if replies else _reply("")

        result = chat_turn(
            self.store, self.settings, "sessnested", "我在博雅居", poster=poster,
        )
        calls = [step for step in result["trace"] if step["kind"] == "call"]
        self.assertEqual(len(calls), 1, "同义 call 第二次不许再执行一遍")
        self.assertEqual(calls[0]["args"], {"place": "博雅居"}, "入参要摊平，别再套一层 args")
        self.assertNotIn("args", calls[0]["args"])
        self.assertEqual(
            sum(1 for item in seen if item.startswith("工具结果：")), 1,
            "只该有一次工具结果回流",
        )

    def test_plan_line_is_not_the_answer_verbatim(self) -> None:
        result = chat_turn(
            self.store, self.settings, "session1234", "明天下午帮我把事排一下，我在博雅居",
            poster=self._poster(
                _reply("先记下你在博雅居，再排明天下午", [
                    {"name": "here", "place": "博雅居"},
                    {"name": "day_plan", "date": "明天", "part": "下午"},
                ]),
                _reply("明天下午从博雅居出发，先到图书馆，再回宿舍。"),
            ),
        )
        plan = [step["text"] for step in result["trace"] if step["kind"] == "plan"]
        self.assertEqual(len(plan), 1, "这一轮只有一跳要调工具")
        text = plan[0]
        self.assertTrue(text)
        self.assertNotIn("None", text)
        self.assertNotEqual(text, result["say"], "过程行不许逐字等于气泡")
        self.assertNotIn(text, result["say"], "过程行不许是气泡的一部分")
        self.assertNotIn(result["say"], text, "气泡也不许是过程行的一部分")
        # 这一跳真做了什么，过程行得说得出来。
        self.assertIn("博雅居", text)
        self.assertIn("行程", text)

    def test_hop_without_any_words_still_gets_a_readable_plan_line(self) -> None:
        # 模型这一跳一个字没说、只发工具调用：过程行不能是空的，也不能出现 None。
        result = chat_turn(
            self.store, self.settings, "session1234", "今天怎么走",
            poster=self._poster(_reply("", [{"name": "day_plan"}])),
        )
        plan = [step["text"] for step in result["trace"] if step["kind"] == "plan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0], "排一下行程")
        self.assertNotIn("None", plan[0])

    def test_two_hop_bubble_never_repeats_a_clause(self) -> None:
        """端到端：两跳下来，屏幕上拼出来的文字里 8 字以上的子句只出现一次。"""
        result = chat_turn(
            self.store, self.settings, "session1234", "明天下午帮我把事排一下，我在博雅居",
            poster=self._poster(
                _reply("再排明天下午", [
                    {"name": "here", "place": "博雅居"},
                    {"name": "day_plan", "date": "明天", "part": "下午"},
                ]),
                _reply("明天下午从博雅居出发，先到图书馆。"),
            ),
        )
        # 屏幕上用户能读到的两处：过程区的 plan 行 + 气泡。同一句被画两遍 =
        # 过程行里有一段 8 字以上的话原样又出现在气泡里。
        plan = [step["text"] for step in result["trace"] if step["kind"] == "plan"]
        self.assertTrue(plan, "这一轮调了工具，过程区要有一行")
        shared = [
            plan[0][start:start + 8]
            for start in range(len(plan[0]) - 8 + 1)
            if plan[0][start:start + 8].strip() and plan[0][start:start + 8] in result["say"]
        ]
        self.assertEqual(shared, [], "过程行与气泡重复了同一段话：%r" % (shared[:3],))

    def test_several_tools_are_joined_in_the_order_they_are_called(self) -> None:
        from noticehub.application.agent_chat import _hop_label

        self.assertEqual(
            _hop_label([
                {"name": "here", "place": "博雅居"},
                {"name": "day_plan", "date": "明天", "part": "下午"},
            ]),
            "记下你在哪：博雅居，再排明天下午的行程",
        )
        # 顺序跟模型的调用顺序走，不排序：先排行程后标起点也照说。
        self.assertEqual(
            _hop_label([{"name": "day_plan"}, {"name": "here", "place": "博雅居"}]),
            "排一下行程，再记下你在哪：博雅居",
        )
        # 今天这一天的排程不加日子：过程行说的是「这一跳做什么」，不是复述日期。
        self.assertEqual(
            _hop_label([{"name": "day_plan", "date": "今天"}]),
            "排一下行程",
        )

    def test_the_same_hop_twice_is_only_said_once(self) -> None:
        from noticehub.application.agent_chat import _hop_label

        self.assertEqual(
            _hop_label([
                {"name": "here", "place": "博雅居"},
                {"name": "here", "place": "博雅居"},
            ]),
            "记下你在哪：博雅居",
        )

    def test_unknown_tool_falls_back_to_its_own_name(self) -> None:
        from noticehub.application.agent_chat import _hop_label

        self.assertEqual(_hop_label([{"name": "sparkle"}]), "sparkle")
        self.assertEqual(_hop_label([]), "做一步")

    def test_here_hop_names_the_place_after_a_colon(self) -> None:
        from noticehub.application.agent_chat import _hop_label

        self.assertEqual(_hop_label([{"name": "here", "place": "博雅居"}]), "记下你在哪：博雅居")
        # 没给地点就不带冒号尾巴，也不许露出 None。
        self.assertEqual(_hop_label([{"name": "here"}]), "记下你在哪")
        self.assertEqual(_hop_label([{"name": "here", "place": "   "}]), "记下你在哪")

    def test_plan_line_never_grows_into_a_sentence(self) -> None:
        """过程行是标签：一跳三件事也压在 24 字以内。

        不封顶它就会长回一句话，用户又看到同一件事被写两遍。
        """
        from noticehub.application.agent_chat import _hop_label

        text = _hop_label([
            {"name": "here", "place": "图文信息楼"},
            {"name": "plan_route"},
            {"name": "poi_near"},
        ])
        self.assertLessEqual(len(text), 24, text)
        self.assertLessEqual(len(_hop_label([{"name": "day_plan", "date": "明天", "part": "下午"}])), 24)

    def test_plan_line_shortens_the_date_instead_of_cutting_it(self) -> None:
        """ISO 日期收窄成 MM-DD，多给几个字也不会把词切一半。

        以前是 `text[:12]`：`2026-11-24` 十字加「下午」两字刚好不切，
        但模型只要把时段说成「下午三点」就会切出「排2026-11-24下的行程」。
        """
        from noticehub.application.agent_chat import _hop_label

        self.assertEqual(
            _hop_label([{"name": "day_plan", "date": "2026-11-24", "part": "下午"}]),
            "排11-24下午的行程",
        )
        cut = _hop_label([{"name": "day_plan", "date": "2026-11-24", "part": "下午三点"}])
        self.assertEqual(cut, "排11-24的行程", cut)
        self.assertNotIn("下的行程", cut, "日期被切了一半")

    def test_plan_line_repeats_a_fact_only_once_and_says_the_real_day(self) -> None:
        """模型说「tomorrow」认不出、实际按今天排：过程行得说今天，并且发一条替换帧。

        事实一致指的就是这个：日期、时段跟工具真算出来的一样，
        而不是把气泡那句话原样抄到过程行上（那是第二遍「同一句」）。
        """
        events = []
        result = chat_turn(
            self.store, self.settings, "session1234", "排一下明天的行程",
            poster=self._poster(_reply("先排 tomorrow 的行程", [
                {"name": "day_plan", "date": "tomorrow"},
            ])),
            emit=events.append,
        )
        calls = [step for step in result["trace"] if step["kind"] == "call"]
        self.assertEqual(len(calls), 1)
        plan = [step["text"] for step in result["trace"] if step["kind"] == "plan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0], "排今天的行程", "过程行照抄了认不出的原话")
        self.assertIn("今天", calls[0]["detail"], "工具按今天排了，detail 里应当说今天")
        fixes = [event for event in events if event["type"] == "step_fix"]
        self.assertEqual(len(fixes), 1, "日期说错了就要有一条替换帧把它改对")
        self.assertEqual(fixes[0]["step"]["text"], "排今天的行程")
        self.assertNotEqual(plan[0], result["say"], "过程行不许等于气泡")

    def test_long_answer_with_a_tool_call_keeps_the_plan_line_short(self) -> None:
        """模型说了长句又调了工具：过程行仍是短标签，气泡一个字不少。"""
        long_say = "明天下午先去图书馆交班会的材料，再回宿舍拿快递，一共一千四百多米。"

        def send(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply(long_say)
            return _reply("先排一下明天下午的行程", [{"name": "day_plan", "date": "明天", "part": "下午"}])

        result = chat_turn(
            self.store, self.settings, "session1234", "明天下午怎么走", poster=send,
        )
        plan = [step["text"] for step in result["trace"] if step["kind"] == "plan"]
        self.assertEqual(len(plan), 1)
        self.assertLessEqual(len(plan[0]), 24, plan[0])
        self.assertNotEqual(plan[0], long_say, "过程行不许逐字等于回答")
        self.assertNotIn(plan[0], long_say, "过程行不许是回答的一段")
        self.assertEqual(result["say"], long_say, "回答本身不许被过程行改掉")


class VoiceAndMemoryTest(unittest.TestCase):
    """语气人设与跨会话记忆：只往唯一那条 system 后面加，空设置一个字不加。"""

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "voice.sqlite3"
        self.store = Store(self.db_path)
        self.settings = _Settings(dashscope_api_key="sk-test")
        self.settings.data_dir = self.tmp.name

    def _system(self, settings=None) -> str:
        return _messages(self.store, [], "好", "", settings=settings)[0]["content"]

    def test_tone_persona_address_render_into_the_single_system(self) -> None:
        """三项都设了：渲进同一条 system，不新开第二条（Ollama 会 500）。"""
        mine = _Settings(dashscope_api_key="sk-test")
        mine.agent_tone = "简洁"
        mine.agent_persona = "像个学长，说话直接"
        mine.agent_address = "老板"
        messages = _messages(self.store, [], "好", "", settings=mine)
        self.assertEqual([row["role"] for row in messages].count("system"), 1)
        content = messages[0]["content"]
        self.assertIn("语气：简洁", content)
        self.assertIn("人设：像个学长，说话直接", content)
        self.assertIn("称呼用户：老板", content)

    def test_empty_voice_changes_nothing(self) -> None:
        """全空：和不传设置时逐字相同。"""
        self.assertEqual(self._system(), self._system(_Settings(dashscope_api_key="sk-test")))

    def test_overlong_voice_is_cut_at_300_characters(self) -> None:
        """自由文本不原样塞：整段进提示词的部分硬截到 300 字。"""
        mine = _Settings(dashscope_api_key="sk-test")
        mine.agent_persona = "啰" * 600
        base = self._system()
        content = self._system(mine)
        self.assertTrue(content.startswith(base))
        self.assertLessEqual(len(content[len(base):].strip("\n")), 300)
        self.assertNotIn("啰" * 600, content)

    def test_remember_survives_a_new_store_instance(self) -> None:
        """remember 真写库：另开一个 Store 实例仍读得到，不是进程内字典。"""

        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", [dict(name="remember", text="周三下午有实验课")])

        result = chat_turn(
            self.store, self.settings, "sessmem1", "记住：周三下午有实验课", poster=poster,
        )
        self.assertTrue(result["changed"])
        reopened = Store(self.db_path)
        self.assertEqual([row["text"] for row in reopened.memories(20)], ["周三下午有实验课"])

    def test_memory_injection_is_capped_at_20_items_and_800_chars(self) -> None:
        """注入上限：最多 20 条、合计 ≤800 字。"""
        for index in range(25):
            self.store.remember("第%02d件事：%s" % (index, "话" * 60))
        block = self._system().split("你记得用户的事：", 1)[1]
        lines = [line for line in block.splitlines() if line.startswith("- ")]
        self.assertLessEqual(len(lines), 20)
        self.assertLessEqual(sum(len(line) for line in lines), 800)

    def test_forget_takes_it_out_of_the_injection(self) -> None:
        """forget 之后注入里不再出现，也不许说「忘了」却还在。"""
        self.store.remember("我周三下午有实验课")
        self.assertIn("我周三下午有实验课", self._system())

        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply("", [dict(name="forget", text="我周三下午有实验课")])

        result = chat_turn(
            self.store, self.settings, "sessmem2", "忘了我周三有实验课", poster=poster,
        )
        self.assertTrue(result["changed"])
        self.assertNotIn("我周三下午有实验课", self._system())

    def test_context_trimming_still_keeps_twelve_rounds(self) -> None:
        """12 轮裁剪口径不变：14 轮之后模型只看到最近 24 条历史。"""
        self.assertEqual(_HISTORY, 12)
        seen = []

        def poster(messages):
            seen.append(messages)
            return _reply("好")

        for index in range(14):
            chat_turn(self.store, self.settings, "sesshist", "第%d句" % index, poster=poster)
        self.assertEqual(len(seen[-1][1:-1]), 24)


class RememberByWordsTest(unittest.TestCase):
    """实机模型只回「请说具体事项」也不许把记忆吞掉：这一轮没写库、原话是命令就由本地落一条。"""

    def setUp(self) -> None:
        reset_sessions()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "words.sqlite3")
        self.settings = _Settings(dashscope_api_key="sk-test")
        self.settings.data_dir = self.tmp.name

    def _turn(self, session, message, say="好的，请说具体事项。"):
        def poster(messages):
            if messages[-1]["content"].startswith("工具结果："):
                return _reply("")
            return _reply(say)

        return chat_turn(self.store, self.settings, session, message, poster=poster)

    def test_a_remember_sentence_is_stored_even_when_the_model_calls_no_tool(self) -> None:
        """模型一个工具都不调，只回「请说具体事项」：这句仍要进记忆，且不许顺手建一条待办。"""
        before = self.store.list_tasks()
        result = self._turn("sesswords1", "记住：我每周三下午三点有组会，别给我排别的事")
        self.assertTrue(result["changed"])
        self.assertIn("记下了", result["say"])
        self.assertEqual(
            [row["text"] for row in self.store.memories(20)],
            ["我每周三下午三点有组会，别给我排别的事"],
        )
        self.assertEqual(len(self.store.list_tasks()), len(before), "认成记忆的那句不许再落一条待办")
        calls = [row for row in result["trace"] if row["kind"] == "call"]
        self.assertEqual(calls[-1]["tool"], "remember")

    def test_saying_the_same_thing_twice_keeps_one_memory(self) -> None:
        """同一句再说一次只刷新，不新增第二条。"""
        self._turn("sesswords2", "记住：周三下午三点组会")
        second = self._turn("sesswords2", "记住:周三下午三点组会")
        self.assertTrue(second["changed"])
        self.assertEqual(len(self.store.memories(20)), 1)

    def test_chat_that_is_not_an_instruction_stores_nothing(self) -> None:
        """没有祈使词的闲聊、问句都不许被塞进记忆。"""
        self.assertFalse(self._turn("sesswords3", "今天天气怎么样")["changed"])
        self.assertFalse(self._turn("sesswords3", "以后怎么办？")["changed"])
        self.assertEqual(self.store.memories(20), [])

    def test_claiming_a_memory_without_calling_remember_still_stores_it(self) -> None:
        """模型只说「记住了」、一个工具都没调：库里必须有这条，trace 里看得见 remember。"""
        sentence = "我每周三下午三点有组会"
        result = self._turn("sesswords4", sentence, say="记住了，每周三下午三点有组会。")
        self.assertTrue(result["changed"])
        self.assertEqual([row["text"] for row in self.store.memories(20)], [sentence])
        self.assertEqual([row["text"] for row in memory_payload(self.store)["memories"]], [sentence])
        calls = [row for row in result["trace"] if row["kind"] == "call"]
        self.assertEqual([(row["tool"], row["ok"]) for row in calls], [("remember", True)])
        self.assertEqual(self.store.list_tasks(), [], "补写记忆不许顺手建待办")

    def test_a_failed_remember_write_does_not_keep_the_claim(self) -> None:
        """补写失败时那句「记住了」必须收回：不能说做成了其实没做成。"""
        with patch.object(self.store, "remember", side_effect=ValueError("这条太长")):
            result = self._turn("sesswords5", "我每周三下午三点有组会", say="记住了，每周三下午三点有组会。")
        self.assertNotIn("记住", result["say"])
        self.assertIn("没存下来", result["say"])
        self.assertFalse(result["changed"])
        self.assertEqual(self.store.memories(20), [])

