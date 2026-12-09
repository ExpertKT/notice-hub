"""摘要模块的行为回归：选材、去重、截止时间、三种推送文本与 LLM 降级。

写之前先记住：用例名和断言里的期望值是契约。改表述可以，改期望值不行。
"""

from __future__ import annotations

import copy
import datetime as dt
import tempfile
import time
import http.server
import sys
import threading
import json
import unittest
from pathlib import Path
from unittest import mock

# 让 tests/ 之外的包能被 import：本文件在 tests/ 里，仓库根在上层。
_HERE = Path(__file__).resolve()
for _root in (_HERE.parent.parent,):
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from noticehub.platform.config import Settings  # noqa: E402
from noticehub.ingest import summarizer as summarizer_module# noqa: E402
from noticehub.ingest.summarizer import Digest, analyse_records, build_digest, evidence_sentence  # noqa: E402
from noticehub.ingest.summarizer import format_push_text, format_push_texts, html_push_text, payload_to_item  # noqa: E402
from noticehub.ingest.summarizer import PUSH_TEXT_LIMIT, preview_text, push_summary, urgent_analyses  # noqa: E402
from noticehub.platform.timeutil import iso  # noqa: E402
from qq_digest import Message, analyze_message, extract_deadline, parse_timestamp  # noqa: E402
from qq_digest import build_llm_prompt, clean_text, local_action, local_summary  # noqa: E402

NOW = dt.datetime(2026, 9, 28, 18, 0, 0)
GROUP = "学院通知群"
# 模型返回体里那条「像样的」待办：多个用例都要用它，抽出来省得每次抄一遍字段。
# id 必须与 record("m1", ...) 的 msg_id 一致——prompt 契约要求原样抄回行首 id，
# 答错 id 的 patch 按对齐规则不认领（LC-03 d）。
STUB_ITEM = {
    "id": "m1",
    "keep": True,
    "summary": "班长今晚18:00前提交材料",
    "action": "班长提交材料",
    "deadline": "2026-09-28 18:00",
    "category": "action",
    "importance": 5,
}


def record(
    msg_id: str,
    content: str,
    sender: str = "辅导员",
    minutes_ago: int = 0,
    group_name: str = GROUP,
) -> dict:
    """造一条形状与库里一致的群消息。时间按「相对 NOW 往前推几分钟」算。"""
    at = iso(NOW - dt.timedelta(minutes=minutes_ago))
    return dict(
        msg_id=msg_id,
        ts=at,
        received_at=at,
        content=content,
        sender_name=sender,
        group_name=group_name,
        sender_id="u1",
        group_id="g1",
        source="qqbot",
        event="GROUP_MESSAGE_CREATE",
    )


def settings_for(**overrides) -> Settings:
    """默认只认 g1 这一个群（映射成学院通知群），用例只覆盖自己关心的键。"""
    base = {"group_whitelist": ("g1",), "group_aliases": {"g1": GROUP}}
    base.update(overrides)
    return Settings(**base)


def urgent_for(records, settings, now=NOW):
    """一步算完：先分析再筛紧急项。"""
    return urgent_analyses(analyse_records(records), settings, now=now)


def msg(text: str, sender: str = "辅导员", source: str = GROUP) -> Message:
    """只关心正文与来源时用它，省得每条都把 timestamp/sender/source 写一遍。"""
    return Message(timestamp=NOW, sender=sender, text=text, source=source)


class StubLlm:
    """假的模型服务：收到任何 POST 都回一段固定 JSON，省掉真联网。

    关的时候顺序不能反——shutdown 让 serve_forever 先返回，再 join 线程，最后
    才 server_close。先关套接字的话，accept 线程会拿着废句柄卡在 select()，
    Windows 上就是 WinError 10038 那种未捕获异常。
    """

    def __init__(self, items: dict) -> None:
        self._payload = json.dumps(items, ensure_ascii=False)
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._worker = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def _make_handler(self):
        payload = self._payload

        class _Reply(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - 标准库约定
                self._drain_request()
                self._send_json({"choices": [{"message": {"content": payload}}]})

            def _drain_request(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _send_json(self, data: dict) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                headers = {
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                }
                self.send_response(200)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        return _Reply

    @property
    def endpoint(self) -> str:
        port = self._httpd.server_address[1]
        return "http://127.0.0.1:%d/v1/chat/completions" % port

    def start(self) -> "StubLlm":
        self._worker.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        try:
            self._worker.join(timeout=5)
        finally:
            self._httpd.server_close()


def push_item(**overrides) -> dict:
    """推送用例用的单条待办；只覆盖需要变的字段。"""
    base = {
        "message": Message(
            timestamp=NOW,
            sender="辅导员",
            text="请各班班长今天18:00前提交材料，这是一段绝对不应该出现在推送正文里的原文内容。",
            source=GROUP,
        ),
        "summary": "今晚18:00前班长提交材料",
        "action": "班长提交材料",
        "deadline_dt": NOW.replace(hour=18, minute=0),
        "group_name": GROUP,
        "category": "urgent",
        "score": 5,
        "importance": 5,
    }
    base.update(overrides)
    return base


class LinkTest(unittest.TestCase):
    def test_extract_links(self):
        self.assertEqual(summarizer_module._extract_links(""), [])
        self.assertEqual(summarizer_module._extract_links("无链接 ftp://a.test"), [])
        self.assertEqual(
            summarizer_module._extract_links(
                "（HTTPS://b.test/a?!） [http://a.test?q=1&x=2] HTTPS://b.test/a."
            ),
            ["HTTPS://b.test/a", "http://a.test?q=1&x=2"],
        )


class SummarizerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = settings_for()

    def test_notice_kept_and_chatter_dropped(self) -> None:
        records = [
            record("m1", "请各班班长今天18:00前提交材料"),
            record("m2", "哈哈哈哈", sender="同学A"),
            record("m3", "有人一起去图书馆吗", sender="同学B"),
        ]
        digest = build_digest(self.settings, records, now=NOW)
        self.assertEqual([item["msg_id"] for item in digest.items], ["m1"])
        self.assertIn("截止", digest.body)
        self.assertTrue(digest.items[0].get("action"))
        self.assertIn("截止", digest.body)
        self.assertIn(GROUP, digest.body)

    def test_deadline_and_category_in_payload(self) -> None:
        records = [record("m1", "四六级报名截止时间是9月30日")]
        payload = build_digest(self.settings, records, now=NOW).payload()
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["category"], "urgent")
        self.assertIn("2026-09-30", payload[0]["deadline"])
        json.dumps(payload, ensure_ascii=False)

    def test_plain_notice_without_deadline_is_kept(self) -> None:
        records = [record("m1", "【学院通知】关于2026年国庆节放假安排的通知")]
        digest = build_digest(self.settings, records, now=NOW)
        self.assertEqual(len(digest.items), 1)

    def test_urgent_requires_substance(self) -> None:
        # 先把「只分析不过滤」的结果拿出来看一眼，再谈紧急筛选。
        chatter = analyse_records([record("m1", "今天天气不错", sender="同学A")])
        self.assertEqual(chatter[0]["category"], "urgent")
        self.assertEqual(urgent_analyses(chatter, self.settings, now=NOW), [])

        real = analyse_records([record("m2", "请各班班长今天18:00前提交材料")])
        self.assertEqual(len(urgent_analyses(real, self.settings, now=NOW)), 1)

    def test_urgent_disabled(self) -> None:
        settings = settings_for(urgent_immediate=False)
        analyses = analyse_records([record("m1", "紧急通知：请务必马上提交材料")])
        self.assertEqual(urgent_analyses(analyses, settings, now=NOW), [])

    def test_no_focus_message_gives_empty_body(self) -> None:
        digest = build_digest(self.settings, [record("m1", "收到")], now=NOW)
        self.assertFalse(digest.items)
        self.assertEqual(digest.body, "")
        self.assertIn("不会推送", preview_text(self.settings, [record("m1", "收到")]))

    def test_preview_reports_pending(self) -> None:
        text = preview_text(self.settings, [record("m1", "请各班班长今天18:00前提交材料")])
        self.assertIn("[仅预览]", text)
        self.assertIn("18:00", text)

    def test_missing_llm_key_reports_local_fallback(self) -> None:
        settings = settings_for(dashscope_api_key="", llm_backend="ollama")
        digest = build_digest(settings, [record("m1", "请各班班长今天18:00前提交材料")], now=NOW)
        self.assertFalse(digest.llm_used)
        self.assertIn("未配置", digest.llm_error)
        # 配置缺失不是可重试故障：标成可重试会把消息无限往后推。
        self.assertFalse(digest.llm_retryable)
        self.assertIn("本地规则筛选", digest.body)

    def test_codebuddy_runs_without_dashscope_key(self) -> None:
        settings = settings_for(dashscope_api_key="", llm_backend="codebuddy")
        refine_path = "noticehub.ingest.llm_refine.refine_with_dashscope"
        patched = mock.patch(refine_path, side_effect=lambda items, *a, **k: items)
        with patched as refine:
            digest = build_digest(settings, [record("m1", "请各班班长今天18:00前提交材料")], now=NOW)
        refine.assert_called_once()
        self.assertTrue(digest.llm_used)

    def test_ollama_without_dashscope_key_skips_llm(self) -> None:
        settings = settings_for(dashscope_api_key="", llm_backend="ollama")
        with mock.patch("noticehub.ingest.llm_refine.refine_with_dashscope") as refine:
            digest = build_digest(settings, [record("m1", "请各班班长今天18:00前提交材料")], now=NOW)
        refine.assert_not_called()
        self.assertEqual(digest.llm_error, "未配置 DASHSCOPE_API_KEY")

    def test_rejected_deadline_reaches_the_page_as_llm_error(self) -> None:
        """模型确实用了、只是给的截止时间被拦下：条目照留，但页面要能看出时间是模型编的。"""
        settings = settings_for(dashscope_api_key="sk-test", llm_backend="openai")
        merge = summarizer_module.llm_refine._merge_refined

        def fake_refine(items, *args, **kwargs):
            return merge(
                items,
                {"items": [{"summary": "改后摘要", "deadline": "2023-12-29T00:00:00"}]},
                reference=kwargs.get("reference"),
                notes=kwargs.get("notes"),
            )

        path = "noticehub.ingest.llm_refine.refine_with_dashscope"
        with mock.patch(path, side_effect=fake_refine):
            digest = build_digest(settings, [record("m1", "请各班班长今天18:00前提交材料")], now=NOW)

        self.assertTrue(digest.llm_used)
        self.assertFalse(digest.llm_retryable)
        self.assertIn("离现在太远", digest.llm_error)
        self.assertEqual(1, len(digest.items))
        self.assertEqual("改后摘要", digest.items[0]["summary"])
        # 模型给的 2023 被丢掉，规则自己算出来的今天 18:00 留着。
        self.assertEqual(dt.datetime(2026, 9, 28, 18, 0), digest.items[0]["deadline_dt"])

    def test_llm_failure_falls_back(self) -> None:
        settings = settings_for(
            dashscope_api_key="sk-invalid",
            dashscope_endpoint="http://127.0.0.1:9/does-not-exist",
            http_timeout=5,
            llm_max_retries=0,
            llm_retry_backoff=0.0,
            llm_backend="openai",
        )
        digest = build_digest(settings, [record("m1", "请各班班长今天18:00前提交材料")], now=NOW)
        self.assertEqual(len(digest.items), 1)
        self.assertFalse(digest.llm_used)
        self.assertTrue(digest.llm_error)
        self.assertTrue(digest.llm_retryable)
        self.assertIn("规则筛选", digest.body)

    def test_ollama_backend_does_not_call_codebuddy(self) -> None:
        settings = settings_for(
            dashscope_api_key="sk-test",
            dashscope_endpoint="http://127.0.0.1:9/does-not-exist",
            llm_backend="ollama",
            llm_max_retries=0,
            llm_retry_backoff=0.0,
        )
        with mock.patch("noticehub.ingest.codebuddy_cli.run_codebuddy") as codebuddy:
            build_digest(settings, [record("m1", "请各班班长今天18:00前提交材料")], now=NOW)
        codebuddy.assert_not_called()

    def test_llm_active_depends_on_backend(self) -> None:
        cases = (("codebuddy", True), ("ollama", False))
        for backend, expected in cases:
            with self.subTest(backend=backend):
                settings = Settings(llm_backend=backend, dashscope_api_key="")
                if expected:
                    self.assertTrue(settings.llm_active)
                else:
                    self.assertFalse(settings.llm_active)

    def test_llm_summary_is_used_and_raw_text_is_hidden(self) -> None:
        stub = StubLlm({"items": [STUB_ITEM]}).start()
        self.addCleanup(stub.stop)
        settings = settings_for(
            dashscope_api_key="sk-test",
            dashscope_endpoint=stub.endpoint,
            http_timeout=5,
            llm_backend="openai",
        )
        records = [record("m1", "请各班班长今天18:00前提交材料，这段原文不应该出现在推送中。")]
        digest = build_digest(settings, records, now=NOW)
        self.assertTrue(digest.llm_used)
        self.assertIn("班长今晚18:00前提交材料", digest.body)
        self.assertNotIn("这段原文不应该出现在推送中", digest.body)

    def test_dedupe_similar_messages(self) -> None:
        # 只差一个句号的同文消息算同一条。
        same_twice = [
            record("m1", "请各班班长今天18:00前提交材料"),
            record("m2", "请各班班长今天18:00前提交材料。"),
        ]
        digest = build_digest(self.settings, same_twice, now=NOW)
        self.assertEqual(len(digest.items), 1)
        self.assertEqual(digest.message_count, 2)

    def test_invalid_dedupe_hours_disables_history_dedupe(self) -> None:
        # 配置读不懂（"bad"）时按关掉历史去重办：同文重发仍然照推，不许被一个猜出来的窗口吞掉。
        text = "请各班班长今天18:00前提交材料"
        history = [dict(text=text, group="另一个群", ts="")]
        settings = settings_for(dedupe_hours="bad")
        kept, suppressed = summarizer_module.filter_recent_duplicates(
            [summarizer_module.analyse_records([record("m1", text)])[0]], history, settings
        )
        self.assertEqual(1, len(kept))
        self.assertEqual([], suppressed)

    def test_valid_dedupe_hours_still_suppresses_history(self) -> None:
        # 合法窗口照旧：窗口内同文被判重复，回到合法值后行为不许变。
        text = "请各班班长今天18:00前提交材料"
        history = [dict(text=text, group="另一个群", ts="")]
        settings = settings_for(dedupe_hours=6)
        kept, suppressed = summarizer_module.filter_recent_duplicates(
            [summarizer_module.analyse_records([record("m1", text)])[0]], history, settings
        )
        self.assertEqual([], kept)
        self.assertEqual(1, len(suppressed))
        self.assertEqual("另一个群", suppressed[0]["suppressed_duplicate"]["group"])

    def test_real_notice_deadlines_keep_time_of_day(self) -> None:
        records = [
            record("m1", "并在明天9月29日下午五点以前填写完以下上传的附件2表格。", sender="学委"),
            record("m2", "这是明天入场的25人名单，相关人员请提前到达，在18:30完成入场", sender="欧学武"),
            record("m3", "明天下午三点半在教室集合", sender="班长"),
        ]
        payload = build_digest(self.settings, records, now=NOW).payload()
        deadlines = {item["msg_id"]: item["deadline"] for item in payload}
        expected = (("m1", "2026-09-29 17:00"), ("m2", "2026-09-29 18:30"), ("m3", "2026-09-29 15:30"))
        for msg_id, want in expected:
            with self.subTest(msg_id=msg_id):
                self.assertIn(want, deadlines[msg_id])

    def test_evening_word_implies_pm(self) -> None:
        payload = build_digest(self.settings, [record("m1", "今晚8点开班会")], now=NOW).payload()
        self.assertIn("2026-09-28 20:00", payload[0]["deadline"])

    def test_push_uses_short_summary_and_hides_raw_text(self) -> None:
        digest = Digest(
            kind="window",
            window_start=NOW,
            window_end=NOW,
            message_count=1,
            groups=[GROUP],
            llm_used=True,
            items=[push_item()],
        )
        body = format_push_text(digest, self.settings)
        self.assertIn("今晚18:00前班长提交材料", body)
        self.assertNotIn("原文：", body)
        self.assertNotIn("绝对不应该出现", body)

        raw_body = format_push_text(digest, settings_for(include_raw=True))
        self.assertIn("原文：", raw_body)

    def test_push_summary_shows_deadline_and_extra_count(self) -> None:
        records = [
            record("m1", "请各班班长今天18:00前提交材料"),
            record("m2", "【通知】图书馆周末闭馆"),
        ]
        digest = build_digest(self.settings, records, now=NOW)
        self.assertEqual(digest.summary, push_summary(digest))
        self.assertIn("今天18:00", digest.summary)

    def test_html_push_escapes_text_and_marks_actions(self) -> None:
        records = [record("m1", "请各班班长今天18:00前提交<script>材料")]
        digest = build_digest(self.settings, records, now=NOW)
        html = html_push_text(digest, self.settings)
        self.assertIn("#fff8ec", html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertEqual(digest.html, html)

    def test_evidence_sentence_prefers_deadline_line(self) -> None:
        evidence = evidence_sentence("大家好。请各班班长今天18:00前把材料交到学工办。谢谢。")
        self.assertIn("18:00", evidence)
        self.assertNotIn("谢谢", evidence)

    def test_payload_to_item_keeps_deadline_and_evidence(self) -> None:
        records = [record("m1", "请班长今天18:00前提交材料")]
        digest = build_digest(self.settings, records, now=NOW)
        entry = dict(digest.payload()[0], created_at=iso(NOW))
        item = payload_to_item(entry)
        self.assertEqual(item["summary"], digest.items[0]["summary"])
        self.assertEqual(item["deadline_dt"], digest.items[0]["deadline_dt"])
        self.assertTrue(item["evidence"])

    def test_payload_keeps_structured_audience_and_details(self) -> None:
        details = ["转专业同学先看成绩", "其他同学也要看成绩"]
        item = {
            "message": Message(timestamp=NOW, sender="辅导员", text="原文", source="测试群"),
            "msg_id": "m1",
            "group_name": "测试群",
            "category": "action",
            "importance": 4,
            "summary": "两类同学都要处理",
            "audience": "刚转专业同学；其他同学",
            "condition": "没有成绩时",
            "details": details,
            "action": "查看并预约",
            "evidence": "原文",
            "deadline_dt": NOW,
        }
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item])
        payload = digest.payload()[0]
        self.assertEqual(payload["audience"], "刚转专业同学；其他同学")
        self.assertEqual(payload["condition"], "没有成绩时")
        self.assertEqual(payload["details"], details)

    def test_question_sentence_has_no_deadline(self) -> None:
        message = msg("@同学 明天几点正式表演？", sender="同学", source="闲聊群")
        self.assertIsNone(extract_deadline(message))

    def test_colloquial_question_is_not_urgent_or_deadline(self) -> None:
        message = msg(
            text="不会的吧，我今天问4栋那个快递站明天可以寄快递吗他还说可以的",
            source="电气工程学院2026级新生交流群",
            sender="26测仪",
        )
        analysis = analyze_message(message)
        self.assertTrue(analysis["colloquial_question"])
        self.assertNotEqual(analysis["category"], "urgent")
        self.assertIsNone(extract_deadline(message))

    def test_directive_question_still_keeps_deadline(self) -> None:
        message = msg("请大家明天下午5点前交材料，好吗？")
        self.assertEqual(extract_deadline(message), dt.datetime(2026, 9, 29, 17, 0))

    def test_quiet_group_chatter_is_dropped_but_real_notice_is_kept(self) -> None:
        group = "电气工程学院2026级新生交流群"
        settings = settings_for(group_aliases={"g1": group}, quiet_groups=("g1",))
        chatter = [
            record("m1", "国庆节快递站会放假吗", sender="26电气", group_name=group),
            record(
                "m2",
                "不会的吧，我今天问4栋那个快递站明天可以寄快递吗他还说可以的",
                sender="26测仪",
                group_name=group,
            ),
            record("m3", "明天还没开始放假昂👀", sender="26电气", group_name=group),
        ]
        self.assertEqual(build_digest(settings, chatter, now=NOW).items, [])
        self.assertEqual(urgent_for(chatter, settings), [])

        notice = [record("m4", "请各班班长明天18:00前提交材料", sender="辅导员", group_name=group)]
        self.assertEqual(len(build_digest(settings, notice, now=NOW).items), 1)
        self.assertEqual(urgent_for(notice, settings), [])

    def test_items_over_limit_are_counted_not_silently_dropped(self) -> None:
        """被 max_items 截掉的部分要写进正文，用户才知道还有内容没展开。"""
        settings = settings_for(max_items=2)
        records = [
            record("m1", "请各班今天18:00前提交材料"),
            record("m2", "明天9点开会，请准时参加"),
            record("m3", "四六级报名截止9月30日"),
            record("m4", "周五前交实验报告"),
            record("m5", "请填写问卷，今晚截止"),
        ]
        digest = build_digest(settings, records, now=NOW)
        total_focus = len(analyse_records(records))
        self.assertGreater(total_focus, 2)
        self.assertEqual(len(digest.items), 2)
        self.assertEqual(digest.omitted_count, total_focus - 2)
        omitted_hint = f"还有 {digest.omitted_count} 条没展开"
        for text in (digest.body, format_push_text(digest, settings)):
            with self.subTest(text=text[:12]):
                self.assertIn(omitted_hint, text)

    def test_digest_without_truncation_reports_zero_omitted(self) -> None:
        records = [record("m1", "请各班今天18:00前提交材料")]
        digest = build_digest(settings_for(), records, now=NOW)
        self.assertEqual(digest.omitted_count, 0)
        self.assertNotIn("未展开", digest.body)

    def test_date_range_uses_end_date(self) -> None:
        message = msg("培训考试时间：2026年9月29日—2026年10月31日，请按时完成。", source="学院群")
        self.assertEqual(extract_deadline(message), dt.datetime(2026, 10, 31, 23, 59))


class PushTextNamingTest(unittest.TestCase):
    """「最近推送」那页踩过的坑：群名、抬头切号、需做重复、来源行半截词。"""

    def setUp(self) -> None:
        self.settings = settings_for()

    def _body(self, item: dict) -> str:
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item])
        return format_push_text(digest, self.settings)

    def test_group_name_wins_and_falls_back_to_the_id(self) -> None:
        records = [record("m1", "请各班今天18:00前提交材料", group_name="791855425")]
        named = build_digest(
            self.settings, records, now=NOW, group_names={"791855425": "计算机261通知群"}
        )
        self.assertIn("计算机261通知群", named.body)
        self.assertNotIn("791855425", named.body)
        self.assertEqual(named.groups, ["计算机261通知群"])

        bare = build_digest(self.settings, records, now=NOW)
        self.assertIn("791855425", bare.body)
        self.assertNotIn("计算机261通知群", bare.body)

    def test_head_lists_four_groups_and_never_cuts_a_number(self) -> None:
        ids = ["1109640290", "723952090", "1051550372", "79185542", "422482886"]
        records = [
            dict(
                record("m%d" % index, "请各班今天18:00前提交材料", group_name=value),
                group_id="g%d" % index,
            )
            for index, value in enumerate(ids)
        ]
        head = build_digest(self.settings, records, now=NOW).body.splitlines()[1]
        for value in ids[:4]:
            self.assertIn(value, head)
        self.assertNotIn(ids[4], head)
        self.assertIn("等 5 个群", head)
        self.assertNotIn("…", head)

    def test_long_group_name_is_shortened_at_the_end(self) -> None:
        name = "电气工程学院2026级新生交流群甲乙丙丁"
        records = [record("m1", "请各班今天18:00前提交材料", group_name=name)]
        head = build_digest(self.settings, records, now=NOW).body.splitlines()[1]
        self.assertIn(name[:16] + "…", head)
        self.assertNotIn(name[16:], head)

    def test_needs_action_is_not_repeated_from_the_summary(self) -> None:
        repeated = push_item(summary="甲" * 70, action="甲" * 35)
        self.assertNotIn("需做", self._body(repeated))

        distinct = push_item(summary="今晚18:00前班长提交材料", action="把材料交给辅导员")
        self.assertIn("需做：把材料交给辅导员", self._body(distinct))

    def test_source_line_stops_at_a_separator_instead_of_cutting_a_word(self) -> None:
        group = "电气工程学院2026级新生交流群"
        sender = "26级自动化2班班长王同学今天下午在群里发的这条请尽快交过来谢谢"
        item = push_item(
            group_name=group,
            duplicate_senders=[],
            message=Message(
                timestamp=NOW, sender=sender, text="请各班今天18:00前提交材料", source=group
            ),
        )
        body = self._body(item)
        self.assertIn(group + "…", body)
        self.assertNotIn(sender[:12], body)


class ParseTimestampTest(unittest.TestCase):
    def test_end_of_day_24_hour_normalizes_to_next_midnight(self) -> None:
        """群里的「24:00 截止」不是 24 点，而是第二天零点；按原样解析会整条丢掉。"""
        self.assertEqual(parse_timestamp("2026-10-09 24:00"), dt.datetime(2026, 10, 10, 0, 0))
        self.assertEqual(parse_timestamp("2026-10-09T24:00:00"), dt.datetime(2026, 10, 10, 0, 0))
        year = dt.datetime.now().year
        self.assertEqual(parse_timestamp("10月9日 24:00"), dt.datetime(year, 10, 10, 0, 0))

    def test_invalid_hours_still_rejected(self) -> None:
        for text in ("2026-10-09 24:30", "2026-13-40 10:00"):
            with self.subTest(text=text):
                self.assertIsNone(parse_timestamp(text))


class PushTextCompletenessTest(unittest.TestCase):
    """用户要完整内容：标题与「需做」都不许截半句；整条超长按条分片，不截内容。"""

    def setUp(self) -> None:
        self.settings = settings_for()

    def _digest(self, items: list[dict]) -> Digest:
        return Digest(kind="window", window_start=NOW, window_end=NOW, items=items)

    def test_long_summary_is_printed_in_full_without_ellipsis(self) -> None:
        summary = "关于新生选课的补充说明" + "，请提前核对培养方案并按时提交材料" * 8
        self.assertGreaterEqual(len(summary), 120)
        body = format_push_text(self._digest([push_item(summary=summary, action="")]), self.settings)
        self.assertIn(summary, body)
        self.assertNotIn("…", body)

    def test_long_action_is_printed_in_full(self) -> None:
        action = "把材料交给辅导员" + "，并在班级群里回复已提交" * 9
        self.assertGreaterEqual(len(action), 100)
        item = push_item(summary="今晚18:00前班长提交材料", action=action)
        body = format_push_text(self._digest([item]), self.settings)
        self.assertIn(action, body)
        self.assertNotIn("…", body)

    def test_over_long_digest_is_split_into_numbered_segments_without_loss(self) -> None:
        items = [
            push_item(
                summary="第%d条：%s" % (index, "请各班班长核对名单并在周六前提交材料，" * 6),
                action="把核对结果发给辅导员",
                message=Message(timestamp=NOW, sender="辅导员", text="", source=GROUP),
            )
            for index in range(1, 31)
        ]
        digest = self._digest(items)
        segments = format_push_texts(digest, self.settings)
        self.assertGreater(len(segments), 1, "30 条长条目必须切段，不许截断")
        for segment in segments:
            self.assertLessEqual(len(segment), PUSH_TEXT_LIMIT)
        for index, segment in enumerate(segments, 1):
            self.assertTrue(segment.startswith("(%d/%d)\n" % (index, len(segments))))
        rebuilt = "\n".join(segment.split("\n", 1)[1] for segment in segments)
        self.assertEqual(rebuilt, summarizer_module._push_body(digest, self.settings))
        for index in range(1, 31):
            self.assertEqual(rebuilt.count("第%d条：" % index), 1)

    def test_regular_digest_still_returns_one_segment(self) -> None:
        items = [
            push_item(
                summary="第%d条需要提交材料" % index,
                action="交给辅导员",
                message=Message(timestamp=NOW, sender="辅导员", text="", source=GROUP),
            )
            for index in range(1, 8)
        ]
        digest = self._digest(items)
        segments = format_push_texts(digest, self.settings)
        self.assertEqual(len(segments), 1)
        self.assertEqual(format_push_text(digest, self.settings), segments[0])


class LocalFallbackCompletenessTest(unittest.TestCase):
    """LLM 没给摘要时的本地兜底不许截断：真机上这条被压成 130/110 字并以「…」结尾。"""

    # 线上 digests.id=73 第 2 条的真实正文（186 字，清洗后 184 字），结尾是邀请码。
    TEXT = (
        "@all  由于期中考试全院通考，网上平台需要大家进入另外一个班级，请今明两天操作一下，方法如下：\n"
        "加入【大数据实践教学本地化平台】\n"
        "1. 连接CCZU校园网（注意不是校园移动网）\n"
        "2. 登录http://172.22.226.31\n"
        "3. 注册登录\n"
        "4. 根据课堂邀请码，加入【问题求解与程序设计（上）26-27-1期中考试】课堂及班级。\n"
        "\n"
        "【计算机】邀请码：OYDKPU"
    )

    def test_local_summary_without_limit_keeps_the_whole_text(self) -> None:
        whole = clean_text(self.TEXT)
        result = local_summary(self.TEXT, None)
        self.assertEqual(result, whole)
        self.assertTrue(result.endswith("邀请码：OYDKPU"), result[-30:])
        self.assertNotIn("…", result)
        self.assertGreaterEqual(len(result), 180)

    def test_local_action_without_limit_keeps_the_whole_text(self) -> None:
        whole = clean_text(self.TEXT)
        result = local_action(self.TEXT, None)
        self.assertEqual(result, whole)
        self.assertTrue(result.endswith("邀请码：OYDKPU"), result[-30:])
        self.assertNotIn("…", result)
        self.assertGreaterEqual(len(result), 180)

    def test_default_limits_still_truncate_for_the_prompt_path(self) -> None:
        summary = local_summary(self.TEXT)
        self.assertEqual(len(summary), 130)
        self.assertTrue(summary.endswith("…"))
        action = local_action(self.TEXT)
        self.assertEqual(len(action), 110)
        self.assertTrue(action.endswith("…"))
        prompt = local_summary(self.TEXT, 120)
        # _trim 会先 rstrip 再补「…」，空格被吃掉时正好少一个字，所以是 119/120。
        self.assertIn(len(prompt), (119, 120))
        self.assertTrue(prompt.endswith("…"))

    def test_complete_item_fallback_uses_the_full_text(self) -> None:
        message = Message(timestamp=NOW, sender="辅导员", text=self.TEXT, source=GROUP)
        item = summarizer_module._complete_item({"message": message}, NOW)
        self.assertTrue(item["summary"].endswith("邀请码：OYDKPU"), item["summary"][-30:])
        self.assertTrue(item["action"].endswith("邀请码：OYDKPU"), item["action"][-30:])
        self.assertNotIn("…", item["summary"])
        self.assertNotIn("…", item["action"])
        self.assertGreaterEqual(len(item["summary"]), 180)
        self.assertGreaterEqual(len(item["action"]), 180)

    def test_digest_payload_fallback_uses_the_full_text(self) -> None:
        message = Message(timestamp=NOW, sender="辅导员", text=self.TEXT, source=GROUP)
        entry = Digest(items=[{"message": message}]).payload()[0]
        self.assertTrue(entry["summary"].endswith("邀请码：OYDKPU"), entry["summary"][-30:])
        self.assertTrue(entry["action"].endswith("邀请码：OYDKPU"), entry["action"][-30:])
        self.assertNotIn("…", entry["summary"])
        self.assertNotIn("…", entry["action"])


class LlmPromptToneTest(unittest.TestCase):
    """模型提示词：文风约束必须写进去，JSON 结构/顺序/条数这些原有口径一条都不许被挤掉。"""

    ITEMS = [
        {"message": Message(timestamp=NOW, sender="辅导员", text="请各班长今晚18:00前提交材料", source=GROUP)},
        {"message": Message(timestamp=NOW, sender="班长", text="明天下午3点半在A楼202开会", source=GROUP)},
    ]

    def setUp(self) -> None:
        self.prompt = build_llm_prompt(self.ITEMS)

    def test_prompt_asks_for_the_groups_own_wording(self) -> None:
        self.assertIn("严谨", self.prompt)
        self.assertIn("书面语", self.prompt)
        self.assertIn("口语", self.prompt)
        self.assertIn("网络用语", self.prompt)
        self.assertIn("不用感叹号", self.prompt)
        self.assertIn("沿用群里的称呼", self.prompt)
        self.assertIn("原话", self.prompt)
        self.assertIn("别替人下判断", self.prompt)
        self.assertIn("不写总结句和感想", self.prompt)
        self.assertIn("动词开头的短句", self.prompt)

    def test_prompt_lists_the_phrases_it_forbids(self) -> None:
        self.assertIn("这类提示语", self.prompt)
        for phrase in ("请注意", "温馨提示", "建议大家"):
            self.assertIn("「%s」" % phrase, self.prompt)

    def test_prompt_keeps_the_json_contract(self) -> None:
        # LC-03 d：prompt 契约已加 id（原样抄回行首 id），断言随产品契约同步，不放宽。
        self.assertIn(
            '{"items": [{"id": ..., "summary": ..., "action": ..., "category": ..., "deadline": ...}]}',
            self.prompt,
        )
        self.assertIn("原样抄回", self.prompt)
        self.assertIn("顺序与输入一致", self.prompt)
        self.assertIn("条数必须相同", self.prompt)
        self.assertIn("不要解释", self.prompt)
        self.assertIn("30 字以内", self.prompt)
        self.assertIn("urgent/action/academic/info", self.prompt)
        self.assertIn("YYYY-MM-DD HH:MM", self.prompt)
        self.assertIn("没有就空串", self.prompt)

    def test_prompt_lists_every_item_in_input_order(self) -> None:
        self.assertIn("[1] 发送者：辅导员", self.prompt)
        self.assertIn("[2] 发送者：班长", self.prompt)
        self.assertLess(self.prompt.index("[1] 发送者："), self.prompt.index("[2] 发送者："))
        self.assertIn("原文：请各班长今晚18:00前提交材料", self.prompt)


class ModelVerdictTest(unittest.TestCase):
    """模型判定决定谁能进摘要；没判定（含模型失败）时行为与改动前一模一样。"""

    def setUp(self) -> None:
        self.settings = settings_for()

    def test_model_notice_keeps_what_the_rules_would_drop(self) -> None:
        records = [record("m1", "这个作业到底什么时候交啊？", sender="同学B")]
        without = build_digest(self.settings, records, now=NOW)
        self.assertEqual([item["msg_id"] for item in without.items], [])
        digest = build_digest(self.settings, records, now=NOW, verdicts={"m1": ("notice", "llm")})
        self.assertEqual([item["msg_id"] for item in digest.items], ["m1"])
        self.assertEqual(digest.items[0]["verdict"], "notice")
        self.assertEqual(digest.items[0]["verdict_method"], "llm")

    def test_model_suspect_and_noise_stay_out_of_the_digest(self) -> None:
        records = [
            record("m1", "请各班班长今天18:00前提交材料"),
            record("m2", "请各班班长今天18:00前提交材料"),
        ]
        digest = build_digest(
            self.settings,
            records,
            now=NOW,
            verdicts={"m1": ("suspect", "llm"), "m2": ("noise", "llm")},
        )
        self.assertEqual(digest.items, [])

    def test_messages_without_a_verdict_follow_the_rules_unchanged(self) -> None:
        records = [
            record("m1", "请各班班长今天18:00前提交材料"),
            record("m2", "哈哈哈哈", sender="同学A"),
        ]
        plain = build_digest(self.settings, records, now=NOW)
        empty = build_digest(self.settings, records, now=NOW, verdicts={})
        self.assertEqual([item["msg_id"] for item in plain.items], ["m1"])
        self.assertEqual(
            [item["msg_id"] for item in empty.items],
            [item["msg_id"] for item in plain.items],
        )
        self.assertEqual(plain.items[0]["verdict_method"], "heuristic")
        self.assertEqual(empty.items[0]["verdict_method"], "heuristic")
        self.assertNotIn("verdict", plain.items[0])


class BoundaryPairsTests(unittest.TestCase):
    """B 语义边界三分类：只有词面拿不准的对才问一次模型；失败回旧词面结果。"""

    LEFT = "请各班班长在本周五之前把社会实践表交到学院办公室，逾期不候"
    RIGHT = "请各班班长在本周六之前把军训服装费交到学院财务室，过期不收"

    def setUp(self) -> None:
        self.settings = settings_for(dashscope_api_key="sk-test", llm_backend="openai")

    def _items(self) -> list:
        return analyse_records([record("m1", self.LEFT), record("m2", self.RIGHT)])

    def test_semantic_trace(self) -> None:
        from noticehub.application.decision_trace import get_trace
        from noticehub.infrastructure.sqlite.store import Store

        for verdict in ("duplicate_merge", "reminder_keep_latest", "distinct_keep_both"):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as directory:
                store = Store(Path(directory) / "trace.sqlite3")
                reply = json.dumps([{"left_index": 0, "right_index": 1, "verdict": verdict}])
                with self._patch_chat(reply):
                    kept = summarizer_module.classify_boundary_pairs(self._items(), self.settings, store=store)
                expected = {"duplicate_merge": ["m1"], "reminder_keep_latest": ["m2"], "distinct_keep_both": ["m1", "m2"]}
                self.assertEqual([item["msg_id"] for item in kept], expected[verdict])
                for msg_id, other in (("m1", "m2"), ("m2", "m1")):
                    rows = get_trace(store, msg_id)
                    self.assertEqual([(row["step"], row["outcome"], row["reason"]) for row in rows], [
                        ("semantic_merge", "accept", f"{other}:{verdict}"),
                    ])

    def test_semantic_fallback(self) -> None:
        from noticehub.application.decision_trace import get_trace
        from noticehub.infrastructure.sqlite.store import Store

        for failure, reason in (
            (RuntimeError("fixture transport failure"), "RuntimeError"),
            (TimeoutError("fixture timeout"), "TimeoutError"),
            ("not json", "invalid_response"),
            ("[]", "missing_verdict"),
            (None, "model_disabled"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                store = Store(Path(directory) / "trace.sqlite3")
                items = self._items()
                before = copy.deepcopy(items)
                settings = self.settings if failure is not None else settings_for(llm_enabled=False)
                with self._patch_chat(
                    payload=failure if isinstance(failure, str) else None,
                    side_effect=failure if isinstance(failure, Exception) else None,
                ) as chat:
                    kept = summarizer_module.classify_boundary_pairs(items, settings, store=store)
                self.assertIs(kept, items, "失败必须返回旧词面判定列表本身")
                self.assertEqual(kept, before, "失败后的正文、字段与词面判定必须逐字等于改前结果")
                if failure is None:
                    chat.assert_not_called()
                for msg_id in ("m1", "m2"):
                    rows = get_trace(store, msg_id)
                    self.assertEqual(len(rows), 1)
                    self.assertEqual((rows[0]["step"], rows[0]["outcome"]), ("semantic_merge", "skip"))
                    self.assertIn(reason, rows[0]["reason"])

    def test_semantic_no_store(self) -> None:
        reply = json.dumps([{"left_index": 0, "right_index": 1, "verdict": "distinct_keep_both"}])
        for failure in (None, TimeoutError("fixture timeout")):
            with self.subTest(failure=type(failure).__name__), self._patch_chat(reply, side_effect=failure) as chat:
                items = self._items()
                before = copy.deepcopy(items)
                with mock.patch("noticehub.application.decision_trace.record_step") as trace:
                    kept = summarizer_module.classify_boundary_pairs(items, self.settings, store=None)
                trace.assert_not_called()
                self.assertIs(kept, items)
                self.assertEqual(kept, before, "store=None不得改变旧字段、正文或词面结果")
                self.assertIsNone(chat.call_args.kwargs["deadline"])
        with (
            self._patch_chat(reply),
            mock.patch("noticehub.application.decision_trace.record_step", side_effect=OSError("fixture trace failure")),
            self.assertLogs(summarizer_module.__name__, level="WARNING"),
        ):
            items = self._items()
            before = copy.deepcopy(items)
            kept = summarizer_module.classify_boundary_pairs(items, self.settings, store=object())
        self.assertIs(kept, items)
        self.assertEqual(kept, before, "追溯异常不得改变模型分类结果")

    def test_semantic_deadline(self) -> None:
        from noticehub.application.decision_trace import get_trace
        from noticehub.infrastructure.sqlite.store import Store

        reply = json.dumps([{"left_index": 0, "right_index": 1, "verdict": "distinct_keep_both"}])
        deadline = time.monotonic() + 10
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "trace.sqlite3")
            with (
                self._patch_chat(reply) as chat,
                mock.patch.object(summarizer_module, "_refine_with_model", side_effect=lambda items, *_args, **_kwargs: (items, False, "", False)),
            ):
                digest = build_digest(
                    self.settings, [record("m1", self.LEFT), record("m2", self.RIGHT)],
                    now=NOW, store=store, deadline=deadline,
                )
            chat.assert_called_once()
            self.assertEqual(chat.call_args.kwargs["deadline"], deadline, "摘要调用方的绝对预算必须原样传到模型出口")
            self.assertEqual({item["msg_id"] for item in digest.items}, {"m1", "m2"})
            self.assertEqual(get_trace(store, "m1")[0]["outcome"], "accept", "store也必须透传到真实写库点")

    def test_the_pair_really_is_a_boundary_case(self) -> None:
        # 前置自检：这对样本必须落在「词面拿不准」区间，否则用例测了个寂寞。
        self.assertTrue(summarizer_module._boundary_pair(self.LEFT, self.RIGHT))
        import qq_digest as digest_module

        self.assertFalse(digest_module.similar_text(self.LEFT, self.RIGHT))

    def _patch_chat(self, payload=None, side_effect=None):
        return mock.patch(
            "noticehub.ingest.summarizer.chat_completion",
            return_value=payload,
            side_effect=side_effect,
        )

    def test_duplicate_merge_keeps_one_and_merges_groups(self) -> None:
        reply = json.dumps([
            {"left_index": 0, "right_index": 1, "verdict": "duplicate_merge"},
        ])
        with self._patch_chat(reply) as chat:
            kept = summarizer_module.classify_boundary_pairs(
                self._items(), self.settings, moment=NOW
            )
        self.assertEqual(chat.call_count, 1)
        self.assertEqual([item["msg_id"] for item in kept], ["m1"])
        self.assertIn(GROUP, kept[0].get("duplicate_groups", []))

    def test_reminder_keep_latest_drops_the_older_one(self) -> None:
        items = analyse_records([
            record("m1", self.LEFT, minutes_ago=30),
            record("m2", self.RIGHT, minutes_ago=0),
        ])
        reply = json.dumps([
            {"left_index": 0, "right_index": 1, "verdict": "reminder_keep_latest"},
        ])
        with self._patch_chat(reply):
            kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
        self.assertEqual([item["msg_id"] for item in kept], ["m2"])

    def test_distinct_keep_both_changes_nothing(self) -> None:
        reply = json.dumps([
            {"left_index": 0, "right_index": 1, "verdict": "distinct_keep_both"},
        ])
        items = self._items()
        with self._patch_chat(reply):
            kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
        self.assertEqual([item["msg_id"] for item in kept], ["m1", "m2"])

    def test_no_boundary_pair_never_calls_the_model(self) -> None:
        items = analyse_records([
            record("m1", "请各班班长今天18:00前提交材料"),
            record("m2", "图书馆本周六闭馆一天，周日恢复开放"),
        ])
        with self._patch_chat("[]") as chat:
            kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
        self.assertEqual(chat.call_count, 0)
        self.assertEqual(len(kept), 2)

    def test_model_failure_falls_back_to_word_level_result(self) -> None:
        items = self._items()
        with self._patch_chat(side_effect=RuntimeError("net down")):
            kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
        self.assertEqual([item["msg_id"] for item in kept], ["m1", "m2"])

    def test_llm_disabled_skips_classification(self) -> None:
        settings = settings_for(llm_enabled=False)
        with self._patch_chat("[]") as chat:
            kept = summarizer_module.classify_boundary_pairs(self._items(), settings, moment=NOW)
        self.assertEqual(chat.call_count, 0)
        self.assertEqual(len(kept), 2)

    def test_unknown_verdict_or_index_is_ignored(self) -> None:
        reply = json.dumps([
            {"left_index": 0, "right_index": 1, "verdict": "delete_all"},
            {"left_index": 5, "right_index": 9, "verdict": "duplicate_merge"},
        ])
        with self._patch_chat(reply):
            kept = summarizer_module.classify_boundary_pairs(self._items(), self.settings, moment=NOW)
        self.assertEqual([item["msg_id"] for item in kept], ["m1", "m2"])

    def test_merge_five_pairs(self):
        cases = [
            ("实践材料", "请各班班长周五前把社会实践表交到学院办公室", "转发学院通知，请提醒参加实践的同学核对姓名和学号，纸质表格要求与原通知完全一致，不需要重复提交"),
            ("助学金", "请申请助学金的同学周三前提交家庭情况证明", "这是资助中心原文的跨群转发，材料清单和截止时间没有变化，已经提交的同学不必再交一份"),
            ("讲座报名", "人工智能讲座周四晚七点在学术报告厅举行", "转发给尚未看到通知的同学，本次讲座的地点和时间均以以上原文为准，没有另外安排第二场活动"),
            ("宿舍检修", "周六上午九点开始对学生宿舍进行停水检修", "后勤通知同步转发到楼层群，请提前准备生活用水，检修范围和恢复时间仍按后勤公布的原通知执行"),
            ("体测", "请全体大一同学周日下午两点到东操场参加体测", "体育部消息转发到各班，请班长转告没有看到原通知的同学，测试批次和集合要求均与原安排一致"),
        ]
        for name, text, extra in cases:
            with self.subTest(scene=name):
                right = text + "；" + extra
                self.assertTrue(summarizer_module._boundary_pair(text, right))
                items = analyse_records([
                    record("m1", text, group_name="学院群"),
                    record("m2", right, group_name="班级群"),
                ])
                items[0]["duplicate_groups"] = ["学院群", "已转发群"]
                items[1]["duplicate_groups"] = ["班级群", "已转发群"]
                reply = json.dumps([{"left_index": 0, "right_index": 1, "verdict": "duplicate_merge"}])
                with self._patch_chat(reply) as chat:
                    kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
                chat.assert_called_once()
                self.assertEqual([row["msg_id"] for row in kept], ["m1"])
                self.assertIs(kept[0], items[0])
                self.assertEqual(kept[0]["duplicate_groups"], ["学院群", "已转发群", "班级群"])

    def test_remind_five_pairs(self):
        cases = [
            ("交实践表", "请各班班长周五前把社会实践表交到学院办公室", "再次催办，目前仍有部分班级没有交齐，已交的不用重复提交，尚未完成的班长请立即联系本班同学"),
            ("缴考试费", "请参加英语考试的同学周三前完成报名缴费", "最后提醒，尚有几位同学没有缴费，请在原截止时间前完成操作，缴费成功的同学无需再次操作"),
            ("上传论文", "请毕业班同学周五前在系统上传论文定稿文件", "再次提醒，请还没有上传的同学抓紧完成，文件必须为导师确认后的版本，已上传成功的不需要重复上传"),
            ("领教材", "请各班学习委员明天下午三点到教务处领取教材", "补充提醒，本次领取地点已调整为图书馆一楼，请按新的地点到场，原来教务处的领取点不再办理"),
            ("集合出发", "请参加志愿活动的同学周六上午八点在东门集合", "集合时间更新为周六上午七点半，请相互转告提前半小时到场，车辆统一出发，集合地点仍是东门"),
        ]
        for index, (name, text, extra) in enumerate(cases):
            with self.subTest(scene=name):
                right = text + "；" + extra
                self.assertTrue(summarizer_module._boundary_pair(text, right))
                items = analyse_records([
                    record("m1", text, minutes_ago=30),
                    record("m2", right, minutes_ago=0),
                ])
                latest = items[1]
                # 部分样本反转输入顺序，必须按时间而非列表末位保留较新条目。
                if index % 2:
                    items.reverse()
                reply = json.dumps([{"left_index": 0, "right_index": 1, "verdict": "reminder_keep_latest"}])
                with self._patch_chat(reply) as chat:
                    kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
                chat.assert_called_once()
                self.assertEqual([row["msg_id"] for row in kept], ["m2"])
                self.assertIs(kept[0], latest)
                self.assertEqual(kept[0]["message"].text, right)

    def test_distinct_five_pairs(self):
        prefix = "请各班班长通知本班同学，按照学院最新安排，在本周五下午三点到"
        cases = [
            ("不同材料", "教务处提交社会实践纸质材料", "财务处领取勤工助学工资存折"),
            ("不同讲座", "报告厅参加人工智能专题讲座", "实验室参加化学安全操作培训"),
            ("不同考试", "第一教学楼参加大学英语考试", "第二教学楼参加高等数学补考"),
            ("不同服务", "学生中心办理校园网络续费", "图书馆服务台归还到期图书"),
            ("不同活动", "体育馆参加篮球队选拔面试", "音乐厅参加合唱团入团考核"),
        ]
        for name, left, right in cases:
            with self.subTest(scene=name):
                text, other = prefix + left, prefix + right
                self.assertTrue(summarizer_module._boundary_pair(text, other))
                items = analyse_records([record("m1", text), record("m2", other)])
                reply = json.dumps([{"left_index": 0, "right_index": 1, "verdict": "distinct_keep_both"}])
                with self._patch_chat(reply) as chat:
                    kept = summarizer_module.classify_boundary_pairs(items, self.settings, moment=NOW)
                chat.assert_called_once()
                self.assertEqual([row["msg_id"] for row in kept], ["m1", "m2"])
                self.assertIs(kept[0], items[0])
                self.assertIs(kept[1], items[1])
                self.assertEqual([row["message"].text for row in kept], [text, other])
                self.assertTrue(all("duplicate_groups" not in row for row in kept))


if __name__ == "__main__":
    unittest.main()
