import datetime as dt
import json
import os
import shutil
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import qq_digest

FIXTURE = str(Path(__file__).parent / 'fixtures' / 'fake_codebuddy.js')
_HAS_CODEBUDDY_RUNTIME = os.name == "nt" or shutil.which("node") is not None

class _Response:
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self):
        return json.dumps({'choices': [{'message': {'content': '{"items": []}'}}]}).encode()

class CodeBuddyTests(unittest.TestCase):
    def run_fake_cli(self, stdout):
        result = type('Result', (), {'returncode': 0, 'stdout': stdout, 'stderr': ''})()
        with patch('qq_digest.detect_codebuddy_cli', return_value=FIXTURE), patch('qq_digest.subprocess.run', return_value=result):
            return qq_digest.run_codebuddy('x')

    def test_run_codebuddy_accepts_json_fence(self):
        self.assertEqual(self.run_fake_cli('```json\n{"items": []}\n```\n'), {'items': []})

    def test_run_codebuddy_accepts_bare_json(self):
        self.assertEqual(self.run_fake_cli('{"items": []}'), {'items': []})

    def test_run_codebuddy_rejects_invalid_json(self):
        with self.assertRaisesRegex(RuntimeError, 'JSON 解析失败'):
            self.run_fake_cli('not json')

    def test_run_codebuddy_rejects_empty_output(self):
        with self.assertRaisesRegex(RuntimeError, '空输出'):
            self.run_fake_cli('')

    def test_child_env_removes_host_variables_preserves_path(self):
        with patch.dict(os.environ, {'CLIENT_INFO_IDE_TYPE': '1', 'HTTPS_PROXY': 'http://127.0.0.1:1'}, clear=False):
            cleaned = qq_digest.clean_child_env(os.environ)
        self.assertNotIn('CLIENT_INFO_IDE_TYPE', cleaned)
        self.assertNotIn('HTTPS_PROXY', cleaned)
        self.assertIn('PATH', cleaned)

    def test_child_env_is_pure_and_idempotent(self):
        base = {'PATH': 'keep', 'HTTPS_PROXY': 'drop', 'path': 'also-keep?'}
        before = dict(base)
        once = qq_digest.clean_child_env(base)
        twice = qq_digest.clean_child_env(once)
        self.assertEqual(base, before)
        self.assertEqual(once, twice)

    def test_missing_cli_explicit_backend_error(self):
        with self.assertRaisesRegex(RuntimeError, 'CLI 未找到'):
            qq_digest.run_codebuddy('x', cli=str(Path(FIXTURE).with_name('missing.js')), timeout=2)

    @unittest.skipUnless(_HAS_CODEBUDDY_RUNTIME, "Node.js required for the CodeBuddy fixture")
    def test_nonzero_exit_reaches_run_codebuddy(self):
        # 不传 timeout：这里要验的是退出码有没有传到调用方，不是跑多快。
        # 以前写死 5 秒，CI 的慢机器上 node 冷启动就超了，报成「CLI 超时」把用例打红。
        with patch.dict(os.environ, {'FAKE_CODEBUDDY_MODE': 'exit'}):
            with self.assertRaisesRegex(RuntimeError, '退出码 7'):
                qq_digest.run_codebuddy('x', cli=FIXTURE)

    @unittest.skipUnless(_HAS_CODEBUDDY_RUNTIME, "Node.js required for the CodeBuddy fixture")
    def test_invalid_json_reaches_run_codebuddy(self):
        with patch.dict(os.environ, {'FAKE_CODEBUDDY_MODE': 'invalid'}):
            with self.assertRaisesRegex(RuntimeError, 'JSON 解析失败'):
                qq_digest.run_codebuddy('x', cli=FIXTURE)

    def test_auto_missing_cli_falls_back_to_http(self):
        items = [{'message': type('M', (), {'timestamp': None, 'sender': 'a', 'text': 'hello'})(), 'category': 'info', 'deadline': None, 'deadline_dt': None, 'score': 1}]
        with patch.dict(os.environ, {'QQ_DIGEST_LLM_BACKEND': 'auto', 'QQ_DIGEST_CODEBUDDY_CLI': 'missing.js'}):
            with patch('qq_digest.urllib.request.urlopen', return_value=_Response()) as opened:
                qq_digest.refine_with_dashscope(items, 'key', 'model', 'http://test', 5, retries=0, backoff=0)
        opened.assert_called_once()

    def test_full_npm_cli_precedes_headless(self):
        with patch.dict(os.environ, {'APPDATA': '', 'LOCALAPPDATA': '', 'ProgramFiles': ''}, clear=False), patch(
            'qq_digest.os.path.isfile',
            side_effect=lambda path: path.endswith(os.path.join('codebuddy-code', 'bin', 'codebuddy'))
            or path.endswith(os.path.join('cli', 'dist', 'codebuddy-headless.js')),
        ):
            found = qq_digest.detect_codebuddy_cli()
        self.assertTrue(found.endswith(os.path.join('codebuddy-code', 'bin', 'codebuddy')))

    def test_missing_candidates_return_empty(self):
        with patch.dict(os.environ, {'APPDATA': '', 'LOCALAPPDATA': '', 'ProgramFiles': ''}, clear=False), patch(
            'qq_digest.os.path.isfile', return_value=False
        ):
            self.assertEqual(qq_digest.detect_codebuddy_cli(), '')

    def test_auto_falls_back_to_http_after_cli_failure(self):
        items = [{'message': type('M', (), {'timestamp': None, 'sender': 'a', 'text': 'hello'})(),
                  'category': 'info', 'deadline': None, 'deadline_dt': None, 'score': 1}]
        with patch.dict(os.environ, {'QQ_DIGEST_LLM_BACKEND': 'auto', 'QQ_DIGEST_CODEBUDDY_CLI': FIXTURE, 'FAKE_CODEBUDDY_MODE': 'exit'}):
            with patch('qq_digest.urllib.request.urlopen', return_value=_Response()) as opened:
                result = qq_digest.refine_with_dashscope(items, 'key', 'model', 'http://test', 5, retries=0, backoff=0)
        self.assertEqual(result, items)
        opened.assert_called_once()

class RefineHttpTests(unittest.TestCase):
    """精炼路的 schema 兜底与合并容错。"""

    def _items(self, count):
        return [
            {
                "message": type("M", (), {"timestamp": None, "sender": "a", "text": "t%d" % index})(),
                "summary": "原文%d" % index,
                "action": "",
                "category": "info",
                "deadline": None,
                "deadline_dt": None,
                "score": 1,
            }
            for index in range(count)
        ]

    def _refine(self, items):
        return qq_digest.refine_with_dashscope(
            items, "key", "model", "http://test", 5, retries=0, backoff=0, backend="http"
        )

    def test_request_carries_the_items_schema(self):
        """精炼请求里的 schema 字段集合必须与 _merge_refined 覆盖的键一致，不许多也不许少。"""
        seen = {}

        def fake_urlopen(request, timeout=0):
            seen["payload"] = json.loads(request.data.decode("utf-8"))
            return _Response()

        with patch("qq_digest.urllib.request.urlopen", side_effect=fake_urlopen):
            self._refine(self._items(1))

        schema = seen["payload"]["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        item = schema["schema"]["properties"]["items"]["items"]
        self.assertEqual(
            {"id", "summary", "action", "category", "audience", "condition", "details", "deadline"},
            set(item["properties"]),
        )
        self.assertEqual({"type": "array", "items": {"type": "string"}}, item["properties"]["details"])
        self.assertEqual(["urgent", "action", "academic", "info"], item["properties"]["category"]["enum"])
        self.assertEqual(set(item["properties"]), set(item["required"]))

    def test_details_array_from_model_lands_as_a_list(self):
        """schema 里 details 是数组；合并要真收下（库里和下游都按字符串数组存），不能静默丢掉。"""
        merged = qq_digest._merge_refined(
            self._items(1), {"items": [{"summary": "改0", "details": ["地点：A楼302", "   "]}]}
        )

        self.assertEqual(["地点：A楼302"], merged[0]["details"])
        self.assertEqual("改0", merged[0]["summary"])

    def test_details_only_entry_is_not_dropped(self):
        merged = qq_digest._merge_refined(self._items(1), {"items": [{"details": ["只给了一行补充"]}]})

        self.assertEqual(["只给了一行补充"], merged[0]["details"])

    def test_schema_rejection_retries_without_response_format(self):
        """不认 response_format 的后端要被重试一次，不能因此变成用不了。"""
        asked_schema = []

        def fake_urlopen(request, timeout=0):
            payload = json.loads(request.data.decode("utf-8"))
            asked_schema.append("response_format" in payload)
            if "response_format" in payload:
                raise urllib.error.HTTPError("http://test", 400, "Bad Request", None, None)
            body = json.dumps({"choices": [{"message": {"content": '{"items": []}'}}]})
            reply = _Response()
            reply.read = lambda: body.encode()
            return reply

        items = self._items(1)
        with patch("qq_digest.urllib.request.urlopen", side_effect=fake_urlopen):
            result = self._refine(items)

        self.assertEqual([True, False], asked_schema)
        self.assertEqual(items, result)

    def test_merge_keeps_unmatched_items_when_model_returns_fewer(self):
        items = self._items(3)
        merged = qq_digest._merge_refined(items, [{"summary": "改0"}, {"summary": "改1"}])

        self.assertEqual(["改0", "改1", "原文2"], [item["summary"] for item in merged])
        self.assertEqual(3, len(merged))

    def test_merge_skips_broken_entry_without_shifting_the_rest(self):
        items = self._items(3)
        merged = qq_digest._merge_refined(
            items, ["这不是对象", {"summary": "改1"}, {"summary": ""}]
        )

        self.assertEqual(["原文0", "改1", "原文2"], [item["summary"] for item in merged])

    def test_merge_ignores_extra_entries(self):
        items = self._items(1)
        merged = qq_digest._merge_refined(items, {"items": [{"summary": "改0"}, {"summary": "多出来"}]})

        self.assertEqual(1, len(merged))
        self.assertEqual("改0", merged[0]["summary"])

    def test_merge_rejects_non_list_payload(self):
        with self.assertRaisesRegex(RuntimeError, "items"):
            qq_digest._merge_refined(self._items(1), "垃圾")

    def _id_items(self, count):
        items = self._items(count)
        for index, item in enumerate(items):
            item["msg_id"] = "m-%d" % index
        return items

    def test_merge_aligns_by_id_when_model_returns_out_of_order(self):
        """按 id 对齐①：模型乱序返回但 id 对得上——每条落到正确 item，不许按位置错位。"""
        items = self._id_items(3)
        merged = qq_digest._merge_refined(
            items,
            [
                {"id": "m-2", "summary": "改2"},
                {"id": "m-0", "summary": "改0"},
                {"id": "m-1", "summary": "改1"},
            ],
        )

        self.assertEqual(["改0", "改1", "改2"], [item["summary"] for item in merged])

    def test_merge_by_id_keeps_the_missing_item_untouched(self):
        """按 id 对齐②：模型少答一条且带 id——缺的那条保持原样，其余不错位。"""
        items = self._id_items(3)
        merged = qq_digest._merge_refined(
            items, [{"id": "m-2", "summary": "改2"}, {"id": "m-0", "summary": "改0"}]
        )

        self.assertEqual(["改0", "原文1", "改2"], [item["summary"] for item in merged])
        self.assertEqual(3, len(merged))

    def test_merge_without_ids_falls_back_to_position(self):
        """按 id 对齐③：老模型完全不返回 id——退回按位置兜底，行为与今天一致。"""
        items = self._id_items(3)
        merged = qq_digest._merge_refined(items, [{"summary": "改0"}, {"summary": "改1"}])

        self.assertEqual(["改0", "改1", "原文2"], [item["summary"] for item in merged])

    def test_merge_with_duplicated_ids_falls_back_to_position(self):
        """重复 id 不可信：整组退回按位置，不许把两条 patch 都堆到同一个 item 上。"""
        items = self._id_items(2)
        merged = qq_digest._merge_refined(
            items, [{"id": "m-0", "summary": "改0"}, {"id": "m-0", "summary": "改1"}]
        )

        self.assertEqual(["改0", "改1"], [item["summary"] for item in merged])


class RefineDeadlineGateTests(unittest.TestCase):
    """精炼路的截止时间要过与事件抽取同一道闸门：模型编出来的年份不许进待办。"""

    REFERENCE = dt.datetime(2026, 11, 26, 10, 0, 0)
    SOURCE = "材料改在月底二十八号前提交，别拖到最后一天"

    def _items(self, text=None):
        return [
            {
                "message": type("M", (), {"timestamp": None, "sender": "a", "text": text or self.SOURCE})(),
                "summary": "原文",
                "action": "",
                "category": "info",
                "deadline": None,
                "deadline_dt": None,
                "score": 1,
            }
        ]

    def _merge(self, deadline, text=None):
        notes = []
        merged = qq_digest._merge_refined(
            self._items(text),
            {"items": [{"summary": "改后摘要", "deadline": deadline}]},
            reference=self.REFERENCE,
            notes=notes,
        )
        return merged[0], notes

    def _refine_backend(self, backend):
        notes = []
        merged = qq_digest.refine_with_dashscope(
            self._items(),
            "key",
            "model",
            "http://test",
            5,
            retries=0,
            backoff=0,
            backend=backend,
            reference=self.REFERENCE,
            notes=notes,
        )
        return merged[0], notes

    def test_invented_year_is_dropped_and_other_fields_kept(self):
        item, notes = self._merge("2023-12-29T00:00:00")

        self.assertIsNone(item["deadline_dt"])
        self.assertIsNone(item["deadline"])
        self.assertEqual("改后摘要", item["summary"])
        self.assertEqual(1, len(notes))
        self.assertIn("离现在太远", notes[0])

    def test_clock_the_source_never_mentions_snaps_to_the_deadline_close(self):
        item, notes = self._merge("2026-11-28T12:00:00")

        self.assertEqual(dt.datetime(2026, 11, 28, 23, 59), item["deadline_dt"])
        self.assertEqual(dt.datetime(2026, 11, 28, 23, 59), item["deadline"])
        self.assertEqual([], notes)

    def test_plausible_time_is_adopted_as_is(self):
        item, notes = self._merge("2026-11-28T23:59:00")

        self.assertEqual(dt.datetime(2026, 11, 28, 23, 59), item["deadline_dt"])
        self.assertEqual(dt.datetime(2026, 11, 28, 23, 59), item["deadline"])
        self.assertEqual([], notes)

    def test_http_backend_gates_the_deadline(self):
        def fake_urlopen(request, timeout=0):
            content = json.dumps({"items": [{"summary": "改后", "deadline": "2023-12-29T00:00:00"}]})
            body = json.dumps({"choices": [{"message": {"content": content}}]})
            reply = _Response()
            reply.read = lambda: body.encode()
            return reply

        with patch("qq_digest.urllib.request.urlopen", side_effect=fake_urlopen):
            item, notes = self._refine_backend("http")

        self.assertIsNone(item["deadline_dt"])
        self.assertIn("离现在太远", notes[0])

    def test_codebuddy_backend_gates_the_deadline(self):
        payload = {"items": [{"summary": "改后", "deadline": "2023-12-29T00:00:00"}]}
        with patch("qq_digest.detect_codebuddy_cli", return_value=FIXTURE), patch(
            "qq_digest.run_codebuddy", return_value=payload
        ):
            item, notes = self._refine_backend("codebuddy")

        self.assertIsNone(item["deadline_dt"])
        self.assertIn("离现在太远", notes[0])

    def test_auto_backend_prefers_the_cli_and_still_gates_the_deadline(self):
        payload = {"items": [{"summary": "改后", "deadline": "2023-12-29T00:00:00"}]}
        with patch("qq_digest.detect_codebuddy_cli", return_value=FIXTURE), patch(
            "qq_digest.run_codebuddy", return_value=payload
        ), patch("qq_digest.urllib.request.urlopen") as opened:
            item, notes = self._refine_backend("auto")

        opened.assert_not_called()
        self.assertIsNone(item["deadline_dt"])
        self.assertIn("离现在太远", notes[0])


class Lc03IdAlignmentTests(unittest.TestCase):
    """LC-03 d：输入侧重复 msg_id 的守卫 + CLI schema 与合并字段一致。"""

    def _items(self, count):
        return [
            {
                "message": type("M", (), {"timestamp": None, "sender": "a", "text": "t%d" % index})(),
                "summary": "原文%d" % index,
                "action": "",
                "category": "info",
                "deadline": None,
                "deadline_dt": None,
                "score": 1,
            }
            for index in range(count)
        ]

    def test_duplicate_input_msg_ids_fall_back_to_position(self):
        """D1：两条 item 共用同一个 msg_id——这个 id 不可信，整组退回按位置，
        不许同一条 patch 被两个 item 认领（错位改到别人的条目上）。"""
        items = self._items(2)
        items[0]["msg_id"] = "dup"
        items[1]["msg_id"] = "dup"
        merged = qq_digest._merge_refined(
            items, [{"id": "dup", "summary": "改dup"}, {"summary": "改1"}]
        )

        self.assertEqual(["改dup", "改1"], [item["summary"] for item in merged])

    def test_duplicate_input_ids_do_not_poison_unique_ones(self):
        """D1 边界：重复只废掉撞车的那个 id；唯一 id 仍按 id 对齐，乱序也不许错位。
        撞车组退位置兜底（与输出重复 id 的既有口径一致）。"""
        items = self._items(3)
        items[0]["msg_id"] = "dup"
        items[1]["msg_id"] = "dup"
        items[2]["msg_id"] = "m-2"
        merged = qq_digest._merge_refined(
            items,
            [
                {"id": "dup", "summary": "改dup"},
                {"summary": "改1"},
                {"id": "m-2", "summary": "改2"},
            ],
        )

        self.assertEqual(["改dup", "改1", "改2"], [item["summary"] for item in merged])

    def test_cli_schema_matches_merge_fields(self):
        """D2：CLI 路发给模型的 schema 必须是精炼 schema（含 id/details/deadline），
        不是旧的单条摘要 schema——否则模型没有 id 可抄、details/deadline 无处可放。"""
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(json.loads(kwargs["input"]))
            return type("Result", (), {"returncode": 0, "stdout": '{"items": []}', "stderr": ""})()

        with patch("qq_digest.detect_codebuddy_cli", return_value=FIXTURE), patch(
            "qq_digest.subprocess.run", side_effect=fake_run
        ):
            qq_digest.refine_with_dashscope(
                self._items(1), "key", "model", "http://test", 5,
                retries=0, backoff=0, backend="codebuddy",
            )

        self.assertEqual(1, len(seen))
        schema = seen[0]["schema"]
        item = schema["properties"]["items"]["items"]
        self.assertEqual(
            {"id", "summary", "action", "category", "audience", "condition", "details", "deadline"},
            set(item["properties"]),
        )
        self.assertEqual({"type": "array", "items": {"type": "string"}}, item["properties"]["details"])
        self.assertEqual(set(item["properties"]), set(item["required"]))


if __name__ == '__main__':
    unittest.main()
