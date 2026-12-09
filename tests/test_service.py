"""DigestService 的调度回归：窗口/紧急/静默、待办同步、提醒、补采退避、推送闸门。

时间一律以「今天 18:00」为锚。消息会真写库，而 prune() 按真实时钟删 30 天前的数据，
写死日期会让这些用例在某个整点之后莫名其妙变红。
"""

from __future__ import annotations

import datetime as dt
import json
from concurrent.futures import Future
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from noticehub.platform.config import Settings  # noqa: E402
from noticehub.platform import tracing  # noqa: E402
from noticehub.ingest.event_extract import extract_events  # noqa: E402
from noticehub.delivery.push import Pusher  # noqa: E402
from noticehub.platform.retry import LLMRequestError  # noqa: E402
from noticehub.delivery.service import DigestService, PREFETCHED_EVENTS  # noqa: E402
from noticehub.infrastructure.sqlite.store import Store  # noqa: E402
from noticehub.ingest.summarizer import Digest, build_digest  # noqa: E402,F401
from noticehub.platform.timeutil import iso, now_local  # noqa: E402

NOW = now_local().replace(hour=18, minute=0, second=0, microsecond=0)


def day(days: int, hour: int, minute: int = 0) -> dt.datetime:
    """相对今天（18:00 锚点）第 N 天的某个时刻。"""
    return NOW.replace(hour=hour, minute=minute) + dt.timedelta(days=days)


class FakeBot:
    """只记账的机器人替身：start/stop 各加一次计数。"""

    def __init__(self) -> None:
        self.starts = 0
        self.stops = 0
        self.api = None
        self.loop = None
        self.is_alive = False
        self.is_ready = False
        self.last_error = ""

    def stop(self) -> None:
        self.stops += 1
        self.is_alive = False

    def start(self) -> bool:
        self.starts += 1
        self.is_alive = True
        return True

    def wait_ready(self, timeout: float = 0) -> bool:
        """替身永远就绪，不等。"""
        return True


class _InlineExecutor:
    """串行替身：把并发池换成原地调用，用来对照「不并发也照样对」。"""

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.max_workers = 1

    def __enter__(self) -> "_InlineExecutor":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def map(self, func, items):  # noqa: ANN001, ANN201 - 与 ThreadPoolExecutor.map 同形
        return [func(item) for item in items]

    def submit(self, func, item):  # noqa: ANN001, ANN201 - 与 ThreadPoolExecutor.submit 同形
        return _InlineFuture(func(item))

    def shutdown(self, wait=True, cancel_futures=False):  # noqa: ANN001, ANN201
        return None


class _InlineFuture(Future):
    def __init__(self, value):
        super().__init__()
        self.set_result(value)


class RecordingPusher(Pusher):
    """记录每次推送正文；fail_times 控制前几次故意失败。"""

    name = "webhook"
    tier = 0

    def __init__(self, *, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls: list[str] = []
        super().__init__("test-target")

    def send(self, title: str, body: str, *, summary: str = "", html: str = "") -> None:
        """记下正文；还剩失败次数就抛错，模拟通道不可用。"""
        self.calls.append(body)
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("推送失败（模拟）")


def record(msg_id: str, content: str, *, minutes_ago: int, group: str = "g1", sender: str = "辅导员") -> dict:
    stamp = NOW - dt.timedelta(minutes=minutes_ago)
    return dict(
        msg_id=msg_id,
        group_id=group,
        group_name="学院通知群",
        sender_id="u1",
        sender_name=sender,
        source="qqbot",
        event="GROUP_MESSAGE_CREATE",
        content=content,
        ts=iso(stamp),
        received_at=iso(stamp),
    )


def classify_as_notice(client, settings, rows) -> str:
    """判定调用替身：整批都判成通知，不碰网络。

    带 ``dashscope_api_key`` 的用例会把自动线带进语义判定，真实 HTTP 会打到
    ``dashscope_endpoint``（401/超时都随环境变），所以判定这一层要显式打桩。
    """
    return json.dumps(
        [{"msg_id": str(row["msg_id"]), "verdict": "notice", "reason": "通知"} for row in rows]
    )


def reminders_setup(path: Path, *, name: str):
    """截止提醒用例共用的一套装配：只测提醒，复盘与补采都关掉。"""
    settings = Settings(
        group_aliases={"g1": "学院通知群"},
        deadline_morning="07:30",
        deadline_evening="21:00",
        group_whitelist=("g1",),
        window_minutes=10,
        min_score=3,
        catchup_enabled=False,
        deadline_reminders_enabled=True,
        weekly_review_enabled=False,
    )
    store = Store(path / name)
    pusher = RecordingPusher()
    return settings, store, pusher, DigestService(settings, store=store, bot=FakeBot(), pushers=[pusher])


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.settings = self.default_settings()
        self.store = Store(self.path / "svc.sqlite3")
        self.pusher = RecordingPusher()
        self.bot = FakeBot()
        self.svc = DigestService(self.settings, store=self.store, bot=self.bot, pushers=[self.pusher])

    # ------------------------------------------------------------ 构造工具
    @staticmethod
    def default_settings(**overrides) -> Settings:
        params = {
            "group_whitelist": ("g1",),
            "group_aliases": {"g1": "学院通知群"},
            "window_minutes": 10,
            "min_score": 3,
            "delivery_retry_seconds": 0,
        }
        params.update(overrides)
        return Settings(**params)

    def new_service(self, name: str = "case", **overrides):
        """另起一套（settings、store、pusher、svc），互不干扰。"""
        settings = self.default_settings(**overrides)
        store = Store(self.path / f"{name}.sqlite3")
        pusher = RecordingPusher()
        svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[pusher])
        return settings, store, pusher, svc

    # ---------------------------------------------------------------- 扫描
    def test_web_server_gets_safe_manual_scan_callback(self) -> None:
        self.settings.web_enabled = True
        web = mock.Mock()
        with mock.patch("noticehub.delivery.service.TaskWebServer", return_value=web):
            self.svc.start(start_bot=False)
            try:
                self.assertFalse(web.start_scan("dingtalk"))
                self.assertFalse(web.start_scan("wechat"))
                self.assertFalse(web.start_scan("unknown"))
            finally:
                self.svc.stop()

    def test_start_scan_accepts_only_enabled_sources(self) -> None:
        self.settings.dingtalk_enabled = True
        self.settings.dingtalk_group_whitelist = ("dt-group",)
        self.settings.wechat_enabled = False
        self.svc._dingtalk_reader = mock.Mock()

        self.assertFalse(self.svc.start_scan("unknown"))
        self.assertFalse(self.svc.start_scan("wechat"))
        self.assertTrue(self.svc.start_scan("dingtalk"))
        self.svc._dingtalk_reader.start_scan.assert_called_once_with()
        self.assertIn("scan_state", self.settings.dingtalk_status)
        self.assertIn("scan_state", self.settings.wechat_status)

    # ---------------------------------------------------------------- 规则
    def test_rules_on_message_creates_task_from_matching_message(self) -> None:
        from noticehub.ingest import rules as rules_module

        self.settings.lab_rules = True
        rules_module.save_rules(
            self.settings,
            [
                {
                    "id": "hw",
                    "match": {"keyword": ["作业"]},
                    "action": {"action": "task", "payload": {"category": "urgent", "importance": 5}},
                }
            ],
        )
        message = {
            "msg_id": "m-rule-1",
            "source": "qqbot",
            "event": "GROUP_MESSAGE_CREATE",
            "group_id": "g1",
            "group_name": "学院通知群",
            "sender_id": "u1",
            "sender_name": "老师",
            "content": "作业周五截止",
            "received_at": NOW,
        }
        self.assertTrue(self.svc.on_message(message))

        tasks = self.store.list_tasks(statuses=("candidate", "open"), limit=10)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["summary"], "作业周五截止")
        self.assertEqual(tasks[0]["category"], "urgent")
        self.assertEqual(tasks[0]["importance"], 5)
        self.assertEqual(tasks[0]["source"], "rule")

    def test_rules_do_not_create_task_when_message_does_not_match(self) -> None:
        from noticehub.ingest import rules as rules_module

        self.settings.lab_rules = True
        rules_module.save_rules(
            self.settings, [{"id": "hw", "match": {"keyword": ["作业"]}, "action": "task"}]
        )
        self.assertTrue(
            self.svc.on_message(
                {
                    "msg_id": "m-rule-2",
                    "source": "qqbot",
                    "event": "GROUP_MESSAGE_CREATE",
                    "group_id": "g1",
                    "group_name": "学院通知群",
                    "content": "哈哈哈",
                    "received_at": NOW,
                }
            )
        )
        self.assertEqual(self.store.list_tasks(statuses=("candidate", "open"), limit=10), [])

    def test_rules_are_inert_when_switch_is_off(self) -> None:
        from noticehub.ingest import rules as rules_module

        # 规则文件在，但总开关关着：一条都不许动。
        self.settings.lab_rules = False
        self.addCleanup(setattr, self.settings, "lab_rules", True)
        rules_module.save_rules(
            self.settings, [{"id": "hw", "match": {"keyword": ["作业"]}, "action": "task"}]
        )
        self.assertFalse(self.settings.lab_rules)
        self.svc.on_message(
            {
                "msg_id": "m-rule-3",
                "source": "qqbot",
                "event": "GROUP_MESSAGE_CREATE",
                "group_id": "g1",
                "group_name": "学院通知群",
                "content": "作业周五截止",
                "received_at": NOW,
            }
        )
        self.assertEqual(self.store.list_tasks(statuses=("candidate", "open"), limit=10), [])

    def test_broken_rules_file_does_not_break_message_ingest(self) -> None:
        self.settings.lab_rules = True
        path = self.settings.data_dir / "rules.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{ 这不是 JSON", encoding="utf-8")

        self.assertTrue(
            self.svc.on_message(
                {
                    "msg_id": "m-rule-4",
                    "source": "qqbot",
                    "event": "GROUP_MESSAGE_CREATE",
                    "group_id": "g1",
                    "group_name": "学院通知群",
                    "content": "作业周五截止",
                    "received_at": NOW,
                }
            )
        )
        self.assertEqual(self.store.list_tasks(statuses=("candidate", "open"), limit=10), [])

    def test_rule_hit_is_idempotent_for_same_message(self) -> None:
        from noticehub.ingest import rules as rules_module

        self.settings.lab_rules = True
        rules_module.save_rules(
            self.settings, [{"id": "hw", "match": {"keyword": ["作业"]}, "action": "task"}]
        )
        message = {
            "msg_id": "m-rule-5",
            "source": "qqbot",
            "event": "GROUP_MESSAGE_CREATE",
            "group_id": "g1",
            "group_name": "学院通知群",
            "content": "作业周五截止",
            "received_at": NOW,
        }
        self.svc.on_message(message)
        self.svc._apply_rules(message, "m-rule-5", "g1", "学院通知群")
        self.assertEqual(len(self.store.list_tasks(statuses=("candidate", "open"), limit=10)), 1)

    def test_task_url_uses_configured_public_base(self) -> None:
        settings = Settings(
            group_whitelist=("g1",),
            web_base_url="https://qq-digest.tailnet.ts.net",
            web_token="secret",
        )
        store = Store(self.path / "public-url.sqlite3")
        svc = DigestService(settings, store=store, bot=self.bot, pushers=[self.pusher])
        self.assertEqual(
            svc._task_url(7), "https://qq-digest.tailnet.ts.net/?token=secret#task-7"
        )

    # ------------------------------------------------------------ 窗口与推送
    def test_window_flush_pushes_focus_items_once(self) -> None:
        self.assertTrue(
            self.svc.on_message(
                record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=11)
            )
        )
        produced = self.svc.tick(now=NOW)
        self.assertEqual(len(produced), 1)
        self.assertEqual(produced[0].kind, "window")
        self.assertEqual(len(self.pusher.calls), 1)
        self.assertIn("国庆节", self.pusher.calls[0])

        # 第二轮不该再推一遍。
        self.assertEqual(self.svc.tick(now=NOW), [])
        self.assertEqual(len(self.pusher.calls), 1)
        self.assertEqual(self.store.counts()["unprocessed"], 0)

    def test_digest_writes_open_task(self) -> None:
        self.svc.on_message(record("m1", "请各班班长今天18:00前提交材料", minutes_ago=11))
        produced = self.svc.tick(now=NOW)
        self.assertEqual(len(produced), 1)

        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "open")
        self.assertIn("提交材料", tasks[0]["summary"])
        self.assertEqual(tasks[0]["groups"], ["学院通知群"])

    def test_task_sync_failure_does_not_block_push(self) -> None:
        # 消息在同步任务之前就已标记处理过：任务同步炸了也必须把摘要推出去。
        self.svc.on_message(record("m1", "请各班班长今天18:00前提交材料", minutes_ago=11))
        with mock.patch.object(DigestService, "_sync_tasks", side_effect=RuntimeError("建任务炸了")):
            produced = self.svc.tick(now=NOW)

        self.assertEqual(len(produced), 1)
        self.assertEqual(len(self.pusher.calls), 1)
        self.assertEqual(self.store.counts()["unprocessed"], 0)
        self.assertEqual(self.store.list_tasks(), [])

    def test_within_window_waits_then_flushes(self) -> None:
        self.svc.on_message(record("m1", "【学院通知】放假安排", minutes_ago=1))
        self.assertEqual(self.svc.tick(now=NOW), [])
        self.assertEqual(self.store.counts()["unprocessed"], 1)

        produced = self.svc.tick(now=NOW + dt.timedelta(minutes=10))
        self.assertEqual(len(produced), 1)
        self.assertEqual(len(self.pusher.calls), 1)

    def test_immediate_group_flushes_without_waiting_window(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "immediate",
            group_aliases={"g1": "测试群"},
            immediate_groups=("g1",),
            window_minutes=30,
        )
        svc.on_message(record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=1))
        produced = svc.tick(now=NOW)

        self.assertEqual(len(produced), 1)
        self.assertEqual(produced[0].kind, "window")
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.counts()["unprocessed"], 0)

    def test_chatter_window_is_silent(self) -> None:
        self.svc.on_message(record("m1", "哈哈哈哈", minutes_ago=11, sender="同学A"))
        produced = self.svc.tick(now=NOW)

        self.assertEqual(len(produced), 1)
        self.assertEqual(produced[0].kind, "silent")
        self.assertEqual(self.pusher.calls, [])
        self.assertEqual(self.store.counts()["unprocessed"], 0)
        self.assertEqual(self.store.counts()["digests"], 1)

    def test_urgent_pushed_immediately(self) -> None:
        self.svc.on_message(record("m1", "请各班班长今天18:00前提交材料", minutes_ago=1))
        produced = self.svc.tick(now=NOW)

        self.assertEqual(len(produced), 1)
        self.assertEqual(produced[0].kind, "urgent")
        self.assertEqual(len(self.pusher.calls), 1)
        self.assertIn("截止", self.pusher.calls[0])
        self.assertEqual(produced[0].items[0]["category"], "urgent")

    def test_quiet_group_chatter_is_silent_and_never_becomes_a_task(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "quiet-chatter", group_aliases={"g1": "电气工程学院2026级新生交流群"}, quiet_groups=("g1",)
        )
        svc.on_message(
            record(
                "m1",
                "不会的吧，我今天问4栋那个快递站明天可以寄快递吗他还说可以的",
                minutes_ago=1,
                sender="26测仪",
            )
        )
        self.assertEqual(svc.tick(now=NOW), [])
        produced = svc.tick(now=NOW + dt.timedelta(minutes=11))

        self.assertEqual(len(produced), 1)
        self.assertEqual(produced[0].kind, "silent")
        self.assertEqual(pusher.calls, [])
        self.assertEqual(store.list_tasks(), [])

    def test_quiet_group_real_notice_goes_to_window_and_task(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "quiet-notice", group_aliases={"g1": "电气工程学院2026级新生交流群"}, quiet_groups=("g1",)
        )
        svc.on_message(record("m2", "请各班班长明天18:00前提交材料", minutes_ago=1))
        self.assertEqual(svc.tick(now=NOW), [])
        produced = svc.tick(now=NOW + dt.timedelta(minutes=11))

        self.assertEqual(len(produced), 1)
        self.assertEqual(produced[0].kind, "window")
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(len(store.list_tasks()), 1)

    # ------------------------------------------------------------ 待办同步
    def test_event_time_fills_missing_llm_deadline(self) -> None:
        # 模型只说「要开会」没给时间；事件抽取从原文补出 15:30 与地点。
        item = {
            "message": SimpleNamespace(text="明天下午3点半在A楼202开会", sender="李老师"),
            "category": "info",
            "action": "",
            "summary": "明天下午在A楼202开会",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": "m-event-1",
        }
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        with mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["summary"], "明天下午在A楼202开会")
        self.assertTrue(
            tasks[0]["deadline"].startswith(day(1, 15, 30).isoformat(timespec="minutes")),
            tasks[0]["deadline"],
        )
        self.assertTrue(any("A楼202" in detail for detail in tasks[0]["details"]), tasks[0]["details"])

    def test_llm_deadline_wins_and_event_only_fills_gaps(self) -> None:
        # 模型已经给了 action/deadline：时间与摘要以模型为准，事件只补 condition。
        item = {
            "message": SimpleNamespace(text="明天下午3点半在A楼202开会", sender="李老师"),
            "category": "action",
            "action": "开会",
            "deadline_dt": day(2, 9, 0),
            "summary": "开会",
            "condition": "",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": "m-event-3",
        }
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        with mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        task = self.store.list_tasks()[0]
        self.assertTrue(
            task["deadline"].startswith(day(2, 9, 0).isoformat(timespec="minutes")), task["deadline"]
        )
        self.assertEqual(task["summary"], "开会")
        self.assertIn("A楼202", task["condition"])
        self.assertLessEqual(float(task["confidence"]), 0.80)

    def test_low_confidence_event_does_not_become_deadline(self) -> None:
        # 只有地点没有时间 → low；min_level=medium 要把它挡在待办之外。
        text = "材料放在A楼202"
        self.assertTrue(extract_events(text, now=NOW, min_level="low"))
        item = {
            "message": SimpleNamespace(text=text, sender="李老师"),
            "category": "info",
            "action": "",
            "summary": "材料放在A楼202",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": "m-event-2",
        }
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        with mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        self.assertNotIn("deadline_dt", item)
        self.assertEqual(self.store.list_tasks(), [])

    def test_location_detail_is_not_duplicated_when_merged_twice(self) -> None:
        # 回填合并一次、_sync_tasks 再合并一次：地点只能留一条。
        item = {
            "message": SimpleNamespace(text="明天下午3点半在A楼202开会", sender="李老师"),
            "category": "info",
            "action": "",
            "summary": "开会",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": "m-event-4",
        }
        with mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._merge_extracted_event(item)
            self.svc._merge_extracted_event(item)
        self.assertEqual(item["details"], ["地点：A楼202"])

    def test_multi_event_keeps_earliest_deadline_and_every_place(self) -> None:
        # 一条消息两个事件：时间取最早，两个地点都要留下。
        item = {
            "message": SimpleNamespace(text="明天下午3点半在A楼202开会；后天上午9点在B楼301开会", sender="李老师"),
            "category": "info",
            "action": "",
            "summary": "开会",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": "m-event-5",
        }
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        with mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        task = self.store.list_tasks()[0]
        self.assertTrue(
            task["deadline"].startswith(day(1, 15, 30).isoformat(timespec="minutes")), task["deadline"]
        )
        self.assertEqual(task["details"], ["地点：A楼202", "地点：B楼301"])

    # -------------------------------------------------- 事件抽取的模型兜底
    @staticmethod
    def event_item(text: str, msg_id: str) -> dict:
        return {
            "message": SimpleNamespace(text=text, sender="李老师"),
            "category": "info",
            "action": "",
            "summary": "",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": msg_id,
        }

    def test_rule_hit_never_asks_the_model(self) -> None:
        # 规则已经抽到事件：一次模型都不该调，避免为每条消息花钱。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("明天下午3点半在A楼202开会", "m-llm-1")
        with mock.patch("noticehub.ingest.event_extract.chat_completion") as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 0)
        self.assertEqual(level, "high")
        self.assertEqual(item["condition"], "地点：A楼202")

    def test_model_fills_in_when_the_rules_find_nothing(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("实验报告交给班长，别拖到最后一天", "m-llm-2")
        reply = (
            '[{"when_start": "2026-11-27T23:59:00", "when_end": null, "where": "A305", '
            '"what": "交实验报告", "confidence": "high"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "high")
        self.assertEqual(item["deadline_dt"], dt.datetime(2026, 11, 27, 23, 59))
        self.assertEqual(item["condition"], "地点：A305")
        self.assertEqual(item["summary"], "交实验报告")

    def test_broken_model_leaves_the_rules_result_untouched(self) -> None:
        # 模型抛错 / 返回垃圾：结果与「只有规则」逐字段相同，且不向上抛。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        text = "实验报告交给班长，别拖到最后一天"
        broken = self.event_item(text, "m-llm-3")
        garbage = self.event_item(text, "m-llm-3")
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", side_effect=RuntimeError("模型超时")
        ) as chat:
            broken_level = self.svc._merge_extracted_event(broken)
        self.assertEqual(chat.call_count, 1)
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value="我看看啊"):
            garbage_level = self.svc._merge_extracted_event(garbage)

        self.assertEqual(broken_level, "")
        self.assertEqual(garbage_level, "")
        self.assertEqual(broken, garbage)
        self.assertNotIn("deadline_dt", broken)

    def test_switch_off_never_asks_the_model(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        item = self.event_item("实验报告交给班长", "m-llm-4")
        self.settings.llm_events_enabled = False
        with mock.patch("noticehub.ingest.event_extract.chat_completion") as chat:
            self.svc._merge_extracted_event(item)
        self.assertEqual(chat.call_count, 0)

        self.settings.llm_events_enabled = True
        self.settings.llm_enabled = False
        with mock.patch("noticehub.ingest.event_extract.chat_completion") as chat:
            self.svc._merge_extracted_event(item)
        self.assertEqual(chat.call_count, 0)

    def test_exhausted_budget_keeps_the_rules_result(self) -> None:
        # 预算为 0 时一次都不许问模型，结果必须与「只有规则」逐字段相同。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        text = "实验报告交给班长，别拖到最后一天"
        budgeted = self.event_item(text, "m-llm-5")
        rules_only = self.event_item(text, "m-llm-5")
        with mock.patch("noticehub.ingest.event_extract.chat_completion") as chat:
            level = self.svc._merge_extracted_event(budgeted, model_budget=0.0)
        self.assertEqual(chat.call_count, 0)

        self.settings.dashscope_api_key = ""  # 模型不可用，只能走规则
        self.assertEqual(self.svc._merge_extracted_event(rules_only), level)
        self.assertEqual(budgeted, rules_only)

    def test_budget_is_passed_through_to_the_model_call(self) -> None:
        # 预算必须从 service 一路传到 extract_events_llm_status：断在半路的话，
        # 修复回路就看不到剩余额度，第二发会突破调用方给的总预算。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("下周答辩顺序表已发群文件，地点在报告厅。", "m-llm-17")
        with mock.patch(
            "noticehub.delivery.service.extract_events_llm_status",
            return_value=([], ""),
        ) as status:
            self.svc._merge_extracted_event(item, model_budget=12.5)
        self.assertEqual(status.call_count, 1)
        self.assertEqual(status.call_args.kwargs.get("model_budget"), 12.5)

    def test_absolute_deadline_is_passed_to_event_extraction(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("下周答辩顺序表已发群文件，地点在报告厅。", "m-llm-18")
        deadline = 123.5
        with mock.patch(
            "noticehub.delivery.service.extract_events_llm_status",
            return_value=([], ""),
        ) as status:
            self.svc._merge_extracted_event(item, model_budget=12.5, deadline=deadline)
        self.assertEqual(status.call_args.kwargs.get("deadline"), deadline)

    def test_place_only_rule_still_asks_the_model_for_the_time(self) -> None:
        # 规则只抽到「有地点没时间」的 low：模型能补「下周」，不许让规则抢答成没时间。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("下周答辩顺序表已发群文件，地点在报告厅。", "m-llm-12")
        reply = (
            '[{"when_start": "2026-11-30T09:00:00", "when_end": null, "where": "报告厅", '
            '"what": "答辩", "confidence": "high"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "high")
        self.assertEqual(item["deadline_dt"], dt.datetime(2026, 11, 30, 9, 0))
        self.assertEqual(item["condition"], "地点：报告厅")

    def test_place_only_rule_survives_a_failing_model(self) -> None:
        # 问模型只为补时间：模型抛错时规则的 low 与地点一字不动，也不向上抛。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-llm-13")
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", side_effect=RuntimeError("模型超时")
        ) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "low")
        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertNotIn("deadline_dt", item)

    def test_model_event_failure_is_reported_and_rules_are_kept(self) -> None:
        # 模型没答上来要留一条原因给页面（否则和「模型说没有事件」长得一样），
        # 同时规则抽到的地点一个字不能丢。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-llm-15")
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", side_effect=RuntimeError("模型超时")
        ):
            self.assertEqual(self.svc._merge_extracted_event(item), "low")

        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertIn("模型超时", self.svc._llm_payload()["events_error"])
        self.assertIn("模型超时", self.svc._meta_info()["events_error"])

    def test_events_error_is_cleared_by_the_next_success(self) -> None:
        # 下一次模型正常答了（哪怕是合法空数组），上一条原因必须被清掉。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        self.store.meta_set("llm_events_error", "模型抽事件失败：模型超时")
        reply = (
            '[{"when_start": "2026-11-30T09:00:00", "when_end": null, "where": "报告厅", '
            '"what": "答辩", "confidence": "high"}]'
        )
        item = self.event_item("下周答辩顺序表已发群文件，地点在报告厅。", "m-llm-16")
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply):
            self.assertEqual(self.svc._merge_extracted_event(item), "high")

        self.assertEqual(self.svc._llm_payload()["events_error"], "")
        self.assertEqual(self.svc._meta_info()["events_error"], "")

    def test_events_error_falls_back_to_empty_when_the_store_fails(self) -> None:
        # 读 meta 失败只让页面少一行解释，不许把 /api/meta 打成 500。
        with mock.patch.object(self.store, "meta_get", side_effect=RuntimeError("磁盘坏了")):
            self.assertEqual(self.svc._meta_info()["events_error"], "")

    def test_stripped_refine_deadline_is_visible_in_the_status_payload(self) -> None:
        # 精炼只丢了截止时间这一处：模型确实用了、也不该重试，但原因必须出现在
        # 状态接口里，否则用户只看到「没有截止时间」，以为是原文没写。
        digest = Digest(
            kind="window",
            window_start=NOW,
            window_end=NOW,
            items=[self.event_item("材料改在月底二十八号前提交，别拖。", "m-gate-1")],
            message_ids=["m-gate-1"],
            message_count=1,
            llm_used=True,
            llm_error="模型给的时间离现在太远（2023-12-29 00:00），这条按没写时间处理",
            llm_retryable=False,
        )

        self.assertTrue(self.svc._publish(digest, when=NOW))
        payload = self.svc._llm_payload()
        self.assertIn("离现在太远", payload["last_error"])
        self.assertEqual(iso(NOW), payload["last_error_at"])
        # 甩掉一个时间不是可重试故障：重试也变不出正确年份，不许把这批消息往后推。
        self.assertFalse(self.svc.last_defer_reason)

    def test_place_only_rule_is_kept_when_the_model_gives_no_time(self) -> None:
        # 模型答了一条仍然没有时间的（地点还答成大厅）：保留规则那条，不替换。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-llm-14")
        reply = (
            '[{"when_start": null, "when_end": null, "where": "大厅", '
            '"what": "签到", "confidence": "low"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "low")
        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertNotIn("deadline_dt", item)

    def test_a_dropped_model_time_still_keeps_the_rule_place(self) -> None:
        # 模型把时间编到 2023 年：闸门丢掉这个时间字段，但规则抽到的地点不能被弄丢。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-llm-17")
        reply = (
            '[{"when_start": "2023-12-28T12:00:00", "when_end": null, "where": "大厅", '
            '"what": "签到", "confidence": "high"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "low")
        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertNotIn("deadline_dt", item)
        self.assertIn("离现在太远", self.svc._meta_info()["events_error"])

    def test_lc03_fuzzy_time_entry_never_reaches_summary_or_deadline(self) -> None:
        # LC-03 口径B（终局裁定）：idx12「下个月月初」时间地点皆无 → 模型条目整条丢弃，
        # summary 不被 what 填充、不进待办倒计时；error 留痕可查。IDX12-CANDIDATE 挂账。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item(
            "下个月月初有个编程马拉松，具体时间和地点等通知，先报名的拉群。", "m-lc03-12"
        )
        reply = (
            '[{"when_start": null, "when_end": null, "where": "", '
            '"what": "参加编程马拉松", "confidence": "low"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        # LC-01 修复回路默认开：这条坏条目会再问一次（同一份 schema），修不好照旧丢弃。
        # 契约是「模糊时间进不了 summary/deadline」，不是调用次数——两发都不许漏进来。
        self.assertEqual(chat.call_count, 2)
        self.assertNotEqual(level, "low")
        self.assertNotIn("参加编程马拉松", str(item.get("summary") or ""))
        self.assertNotIn("deadline_dt", item)
        self.assertNotEqual(self.svc._meta_info()["events_error"], "")

        # 修复回路关掉时回到单发+丢弃：恰好 1 次调用，结果与上面逐字段一致。
        self.settings.llm_events_repair_enabled = False
        single = self.event_item(
            "下个月月初有个编程马拉松，具体时间和地点等通知，先报名的拉群。", "m-lc03-12"
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            single_level = self.svc._merge_extracted_event(single)
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(single_level, level)
        self.assertEqual(single, item)

    def test_lc03_chatter_stays_empty_end_to_end(self) -> None:
        # 闲聊全链路防回归走真实入口 _sync_tasks：规则对「今天/明天」会猜出 medium 时间，
        # 但 _event_level_blocks / is_task_eligible 把它挡在待办外——一条任务都不许建。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        for text in ("哈哈哈哈今天食堂的糖醋排骨绝了", "收到，明天见"):
            item = self.event_item(text, "m-lc03-chatter")
            digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
            reply = (
                '[{"when_start": null, "when_end": null, "where": "", '
                '"what": "吃糖醋排骨", "confidence": "low"}]'
            )
            with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply), \
                 mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
                self.svc._sync_tasks(digest)
            # 契约是「不建待办」：规则对闲聊猜出的 medium 时间会留在 item 上（既有行为），
            # 但 _event_level_blocks 必须把它挡在待办库外。
            self.assertEqual(self.store.list_tasks(), [], text)

    def test_place_only_with_no_budget_never_asks_the_model(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-llm-15")
        with mock.patch("noticehub.ingest.event_extract.chat_completion") as chat:
            level = self.svc._merge_extracted_event(item, model_budget=0.0)

        self.assertEqual(chat.call_count, 0)
        self.assertEqual(level, "low")
        self.assertEqual(item["condition"], "地点：报告厅")

    def test_model_time_merges_into_the_rule_event_without_losing_the_place(self) -> None:
        # 逐字段合并①：规则给了地点、模型只补时间（what 相同配对成功）——
        # 地点必须还在 details，deadline 用模型的；整批替换会把地点弄丢。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-merge-1")
        reply = (
            '[{"when_start": "2026-11-30T09:00:00", "when_end": null, "where": "", '
            '"what": "签到", "confidence": "medium"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "medium")
        self.assertEqual(item["deadline_dt"], dt.datetime(2026, 11, 30, 9, 0))
        self.assertIn("地点：报告厅", item["details"])
        self.assertEqual(item["condition"], "地点：报告厅")

    def test_unmatched_model_event_is_appended_and_earliest_deadline_wins(self) -> None:
        # 逐字段合并②：模型答了一条与规则不同的事件（what 配不上）——两条都在，
        # deadline 取最早的那个；整批替换会把规则那条连同地点一起丢掉。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-merge-2")
        reply = (
            '[{"when_start": "2026-11-28T08:00:00", "when_end": null, "where": "行政楼101", '
            '"what": "领准考证", "confidence": "high"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply) as chat:
            level = self.svc._merge_extracted_event(item)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(level, "high")
        self.assertEqual(item["deadline_dt"], dt.datetime(2026, 11, 28, 8, 0))
        self.assertIn("地点：报告厅", item["details"])
        self.assertIn("地点：行政楼101", item["details"])

    def test_conflicting_model_place_keeps_both_places_deduplicated(self) -> None:
        # 逐字段合并③：what 配上但 where 不同——两个地点都进 details 且不重复，
        # condition 仍先写规则那个；连问两次也不许堆出重复条目。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("答辩当天到报告厅签到，别迟到。", "m-merge-3")
        reply = (
            '[{"when_start": "2026-11-30T09:00:00", "when_end": null, "where": "大厅", '
            '"what": "签到", "confidence": "high"}]'
        )
        with mock.patch("noticehub.ingest.event_extract.chat_completion", return_value=reply):
            level = self.svc._merge_extracted_event(item)
            self.svc._merge_extracted_event(item)

        self.assertEqual(level, "high")
        self.assertEqual(item["condition"], "地点：报告厅")
        self.assertEqual(item["details"], ["地点：报告厅", "地点：大厅"])
        self.assertEqual(item["deadline_dt"], dt.datetime(2026, 11, 30, 9, 0))

    def test_sync_tasks_dismiss_clears_stale_links_without_creating_task(self) -> None:
        target = self.store.upsert_task(task_key="old-dismiss", summary="周五下午三点体育馆集合参加体测")
        item = self.event_item("周五下午三点体育馆集合参加体测，活动取消", "m-dismiss-sync")
        item.update({"category": "action", "action": "参加体测", "task_id": target, "task_url": self.svc._task_url(target)})
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        with mock.patch("noticehub.application.schedule.task_verdict.decide_verdict", return_value={"action": "dismiss", "target": target, "reason": "活动取消"}):
            changed = self.svc._sync_tasks(digest)
        self.assertEqual(self.store.get_task(target)["status"], "dismissed")
        self.assertNotIn("task_id", item)
        self.assertNotIn("task_url", item)
        tasks = self.store.list_tasks()
        self.assertEqual([task["id"] for task in tasks], [target])
        self.assertEqual(changed, [])

    def test_model_event_budget_stops_asking_after_it_runs_out(self) -> None:
        # 第一条花掉预算，第二条就必须只走规则（call_count 精确为 1）。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        first = self.event_item("实验报告交给班长，别拖到最后一天", "m-llm-6")
        second = self.event_item("材料交给学委，别忘", "m-llm-7")
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[first, second], id=1)
        reply = (
            '[{"when_start": "2026-11-27T23:59:00", "when_end": null, "where": "A305", '
            '"what": "交实验报告", "confidence": "high"}]'
        )
        # 预算按真实时钟推进：第一条真正合并完成后再把时钟推到 100 秒外，
        # 第二条就必须只走规则。（用读取次数做门槛会在内部多读一次时钟时错位。）
        clock = {"t": 0.0}
        merge = self.svc._merge_extracted_event
        calls = {"n": 0}

        def merge_and_advance(item, **kwargs):
            result = merge(item, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                clock["t"] = 100.0
            return result

        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as chat, mock.patch(
            "noticehub.application.schedule.time.monotonic", lambda: clock["t"]
        ), mock.patch.object(
            self.svc, "_merge_extracted_event", merge_and_advance
        ), mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(first["deadline_dt"], dt.datetime(2026, 11, 27, 23, 59))
        self.assertNotIn("deadline_dt", second)

    def test_place_only_message_still_gets_one_model_ask_for_a_time(self) -> None:
        # 只有地点没有时间：仍要问一次模型补时间（「下周」这类它才答得出来）；
        # 模型也没给出时间时，地点照留，也不该建待办。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("材料放在行政楼302，自己去拿。", "m-llm-8")
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        reply = (
            '[{"when_start": null, "when_end": null, "where": "行政楼302", '
            '"what": "拿材料", "confidence": "low"}]'
        )
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as chat, mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        self.assertEqual(chat.call_count, 1)
        self.assertEqual(item["condition"], "地点：行政楼302")
        self.assertEqual(item["details"], ["地点：行政楼302"])
        self.assertNotIn("deadline_dt", item)
        self.assertEqual(self.store.list_tasks(), [])

    def test_medium_event_without_action_does_not_create_task(self) -> None:
        # 「今天下午3点放假，停电通知」只是信息：事件到 medium，却没有动词也没有地点。
        item = {
            "message": SimpleNamespace(text="今天下午3点放假，停电通知", sender="李老师"),
            "category": "info",
            "action": "",
            "summary": "停电通知",
            "details": [],
            "group_name": "学院通知群",
            "msg_id": "m-event-6",
        }
        digest = Digest(kind="window", window_start=NOW, window_end=NOW, items=[item], id=1)
        with mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            self.svc._sync_tasks(digest)

        # 时间确实是事件补出来的，所以这条断言证明门槛收紧生效，而不是没抽到事件。
        self.assertIsInstance(item.get("deadline_dt"), dt.datetime)
        self.assertEqual(self.store.list_tasks(), [])

    def test_import_existing_tasks_fills_deadline_and_skips_expired(self) -> None:
        # 回填也要「先合并再判」：事件补出的时间能进待办，已过期的照旧被挡。
        base = {"group": "g1", "sender": "李老师", "score": 4, "importance": 4, "created_at": iso(NOW)}
        self.store.insert_digest(
            kind="window",
            window_start=iso(NOW),
            window_end=iso(NOW),
            body="",
            message_count=2,
            llm_used=False,
            payload=[
                {**base, "text": "明天下午3点半在A楼202开会", "category": "info", "summary": "开会"},
                {
                    **base,
                    "text": "去年的会议纪要",
                    "category": "action",
                    "summary": "旧事项",
                    "deadline": "2020-01-01T09:00:00",
                },
            ],
        )
        with mock.patch("noticehub.delivery.service.now_local", return_value=NOW), mock.patch(
            "noticehub.ingest.event_extract.now_local", return_value=NOW
        ):
            total = self.svc.import_existing_tasks(days=7)

        self.assertEqual(total, 1)
        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["summary"], "开会")
        self.assertTrue(
            tasks[0]["deadline"].startswith(day(1, 15, 30).isoformat(timespec="minutes")),
            tasks[0]["deadline"],
        )

    def test_import_existing_tasks_prefers_future_event_over_expired_one(self) -> None:
        # 一条消息两个事件：9 月 20 日那个已过期、明天那个还没到 → 用明天的时间建，别整条丢掉。
        base = {"group": "g1", "sender": "李老师", "score": 4, "importance": 4, "created_at": iso(NOW)}
        self.store.insert_digest(
            kind="window",
            window_start=iso(NOW),
            window_end=iso(NOW),
            body="",
            message_count=1,
            llm_used=False,
            payload=[
                {
                    **base,
                    "text": "2026年9月20日下午3点在A楼202开会；明天下午3点半在B楼301开会",
                    "category": "info",
                    "summary": "开会",
                }
            ],
        )
        with mock.patch("noticehub.delivery.service.now_local", return_value=NOW), mock.patch(
            "noticehub.ingest.event_extract.now_local", return_value=NOW
        ):
            total = self.svc.import_existing_tasks(days=7)

        self.assertEqual(total, 1)
        task = self.store.list_tasks()[0]
        self.assertTrue(
            task["deadline"].startswith(day(1, 15, 30).isoformat(timespec="minutes")), task["deadline"]
        )
        self.assertIn("地点：B楼301", task["details"])

    # ------------------------------------------------- 回填并发（只并发「拿事件」）
    @staticmethod
    def _reply(when: dt.datetime, where: str, what: str) -> str:
        return (
            '[{"when_start": "%s", "when_end": null, "where": "%s", '
            '"what": "%s", "confidence": "high"}]'
            % (when.isoformat(timespec="seconds"), where, what)
        )

    def _payload(self, *texts: str) -> list[dict]:
        base = {"group": "g1", "sender": "李老师", "score": 4, "importance": 4, "created_at": iso(NOW)}
        return [{**base, "text": text, "category": "info", "summary": ""} for text in texts]

    def _insert(self, store, payload: list[dict]) -> None:
        store.insert_digest(
            kind="window",
            window_start=iso(NOW),
            window_end=iso(NOW),
            body="",
            message_count=len(payload),
            llm_used=False,
            payload=payload,
        )

    def _record_upserts(self, store) -> list[str]:
        """记下建任务的摘要顺序：并发只许发生在「拿事件」，写库必须仍是原顺序。"""
        real = store.upsert_task
        written: list[str] = []

        def record(**kwargs):
            written.append(str(kwargs.get("summary") or ""))
            return real(**kwargs)

        patcher = mock.patch.object(store, "upsert_task", record)
        patcher.start()
        self.addCleanup(patcher.stop)
        return written

    @staticmethod
    def _task_view(store) -> list[dict]:
        keys = ("summary", "deadline", "condition", "details", "category", "importance", "status")
        return [{key: task.get(key) for key in keys} for task in store.list_tasks()]

    def test_import_existing_tasks_prefetches_events_concurrently_in_order(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        text_a = "实验报告交给班长，别拖到最后一天"
        text_b = "材料交给学委，别忘"
        reply = json.dumps([
            dict(json.loads(self._reply(day(1, 9), "B301", "交材料"))[0], entry_id="2"),
            dict(json.loads(self._reply(day(1, 15, 30), "A305", "交实验报告"))[0], entry_id="1"),
        ])
        barrier = threading.Barrier(2, timeout=5)

        def concurrent_rules(text, **kwargs):
            barrier.wait()
            return extract_events(text, **kwargs)

        written = self._record_upserts(self.store)
        self._insert(self.store, self._payload(text_a, text_b))
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as chat, mock.patch("noticehub.delivery.service.now_local", return_value=NOW), mock.patch(
            "noticehub.ingest.event_extract.now_local", return_value=NOW
        ), mock.patch("noticehub.delivery.service.extract_events", side_effect=concurrent_rules) as rules:
            total = self.svc.import_existing_tasks(days=7)

        settings_b, store_b, _pusher_b, svc_b = self.new_service("serial")
        settings_b.dashscope_api_key = "sk-test"
        settings_b.llm_enabled = True
        written_b = self._record_upserts(store_b)
        self._insert(store_b, self._payload(text_a, text_b))
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as serial_chat, mock.patch(
            "noticehub.delivery.service.ThreadPoolExecutor", _InlineExecutor
        ), mock.patch("noticehub.delivery.service.now_local", return_value=NOW), mock.patch(
            "noticehub.ingest.event_extract.now_local", return_value=NOW
        ):
            total_serial = svc_b.import_existing_tasks(days=7)

        self.assertFalse(barrier.broken)
        self.assertEqual(rules.call_count, 2)
        chat.assert_called_once()
        serial_chat.assert_called_once()
        self.assertEqual((total, total_serial), (2, 2))
        self.assertEqual(written, ["交实验报告", "交材料"])
        self.assertEqual(written_b, written)
        self.assertEqual(self._task_view(self.store), self._task_view(store_b))

    def test_prefetch_event_spans_have_batch_parent(self) -> None:
        item = self.event_item("明天下午3点在A楼202开会", "m-prefetch-span-parent")
        trace_path = self.path / "prefetch-spans.jsonl"
        tracing.configure(enabled=True, path=trace_path)
        self.addCleanup(tracing.configure, enabled=False, path=None)
        caller = threading.get_ident()
        worker_ids = []

        def record_rules(*args, **kwargs):
            worker_ids.append(threading.get_ident())
            return extract_events(*args, **kwargs)

        with mock.patch("noticehub.delivery.service.extract_events", side_effect=record_rules):
            self.svc._prefetch_events([item])

        self.assertEqual(len(worker_ids), 1)
        self.assertNotEqual(worker_ids[0], caller)
        records = tracing.read_spans(trace_path)
        batch = next(record for record in records if record["name"] == "events.prefetch")
        child = next(record for record in records if record["name"] == "events.prefetch.item")
        self.assertEqual(child["parent_run_id"], batch["run_id"])

    def test_prefetch_events_drops_late_result_and_uses_rules(self) -> None:
        item = self.event_item("明天下午3点半在A楼202开会", "m-late-prefetch")
        deadline = 100.0
        late_events = [{"when_start": "2099-01-01T00:00:00", "where": "模型地点"}]
        with mock.patch.object(
            DigestService,
            "_events_for_text_status",
            return_value=(late_events, None),
        ) as extract, mock.patch(
            "noticehub.delivery.service.ThreadPoolExecutor", _InlineExecutor
        ), mock.patch("noticehub.delivery.service.time.monotonic", return_value=101.0):
            prefetched = self.svc._prefetch_events(
                [item], model_budget=20.0, deadline=deadline
            )

        self.assertEqual(extract.call_count, 1)
        self.assertNotEqual(prefetched[id(item)], late_events)
        self.assertEqual(prefetched[id(item)], extract_events(item["message"].text, min_level="low"))
        self.assertEqual(item[PREFETCHED_EVENTS], prefetched[id(item)])

    def test_prefetch_events_rejects_result_finished_after_deadline(self) -> None:
        item = self.event_item("明天下午3点半在A楼202开会", "m-late-prefetch-real")
        started = threading.Event()
        release = threading.Event()
        deadline_expired = threading.Event()
        finished = threading.Event()
        fake_now = [80.0]
        deadline = 100.0
        worker_futures = []
        late_events = [{"when_start": "2099-01-01T00:00:00", "where": "模型地点"}]

        def late_result(*args, **kwargs):
            started.set()
            if not release.wait(timeout=2):
                raise AssertionError("late result was never released")
            result = late_events
            finished.set()
            return result, None

        def controlled_wait(futures, timeout=None):
            worker_futures.extend(futures)
            try:
                self.assertEqual(timeout, 20.0)
                self.assertTrue(started.wait(timeout=2))
                self.assertTrue(futures[0].running())
                fake_now[0] = 101.0
                deadline_expired.set()
                return set(), set(futures)
            finally:
                release.set()

        with mock.patch.object(DigestService, "_events_for_text_status", side_effect=late_result), mock.patch(
            "noticehub.delivery.service.time.monotonic", side_effect=lambda: fake_now[0]
        ), mock.patch("noticehub.delivery.service.wait", side_effect=controlled_wait):
            prefetched = self.svc._prefetch_events(
                [item], model_budget=20.0, deadline=deadline
            )

        self.assertTrue(started.is_set())
        self.assertTrue(deadline_expired.is_set())
        self.assertTrue(finished.wait(timeout=2))
        self.assertEqual(worker_futures[0].result(timeout=2)[0], late_events)
        self.assertEqual(prefetched[id(item)], extract_events(item["message"].text, min_level="low"))
        self.assertNotEqual(prefetched[id(item)], late_events)
        self.assertEqual(item[PREFETCHED_EVENTS], prefetched[id(item)])

    def test_late_event_status(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        old = self.event_item("实验报告交给班长，别拖到最后一天", "m-old-status")
        current = self.event_item("材料交给学委，别忘", "m-current-status")
        clock = [80.0]
        status = "批级补抽失败：本轮模型不可用"

        def supplement(entries, settings, *, deadline):
            if entries[0][0] == old["message"].text:
                self.assertEqual(deadline, 100.0)
                clock[0] = 101.0
                self.svc._prefetch_events([current], deadline=111.0)
                self.assertEqual(self.store.meta_get("llm_events_error", ""), status)
                return {}, "旧批次错误"
            return {}, status

        with mock.patch(
            "noticehub.delivery.service.batch_supplement_events", side_effect=supplement
        ) as batch, mock.patch(
            "noticehub.delivery.service.time.monotonic", side_effect=lambda: clock[0]
        ):
            self.svc._prefetch_events([old], deadline=100.0)

        self.assertEqual(batch.call_count, 2)
        self.assertEqual(self.store.meta_get("llm_events_error", ""), status)

    def test_late_model_result_from_old_generation_cannot_overwrite_new_status(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        old = self.event_item("实验报告交给班长，别拖到最后一天", "m-old-generation")
        current = self.event_item("材料交给学委，别忘", "m-new-generation")
        status = "批级补抽失败：新一轮模型不可用"
        old_events = json.loads(self._reply(day(1, 9), "旧轮地点", "交实验报告"))

        def supplement(entries, settings, *, deadline):
            if entries[0][0] == old["message"].text:
                self.assertEqual(deadline, 110.0)
                self.svc._prefetch_events([current], deadline=140.0)
                self.assertEqual(self.store.meta_get("llm_events_error", ""), status)
                return {1: old_events}, "旧批次状态"
            return {}, status

        with mock.patch(
            "noticehub.delivery.service.batch_supplement_events", side_effect=supplement
        ) as batch, mock.patch("noticehub.delivery.service.time.monotonic", return_value=80.0):
            prefetched = self.svc._prefetch_events([old], deadline=110.0)

        self.assertEqual(batch.call_count, 2)
        self.assertEqual(prefetched[id(old)], extract_events(old["message"].text))
        self.assertEqual(self.store.meta_get("llm_events_error", ""), status)

    def test_late_model_result_without_new_round_is_rejected(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("实验报告交给班长，别拖到最后一天", "m-late-no-new-round")
        clock = [80.0]
        model_events = json.loads(self._reply(day(1, 9), "模型地点", "交实验报告"))

        def supplement(entries, settings, *, deadline):
            self.assertEqual(deadline, 100.0)
            clock[0] = 101.0
            return {1: model_events}, "迟到结果"

        with mock.patch(
            "noticehub.delivery.service.batch_supplement_events", side_effect=supplement
        ) as batch, mock.patch(
            "noticehub.delivery.service.time.monotonic", side_effect=lambda: clock[0]
        ):
            prefetched = self.svc._prefetch_events([item], deadline=100.0)

        batch.assert_called_once()
        self.assertEqual(prefetched[id(item)], extract_events(item["message"].text, min_level="low"))
        self.assertEqual(item[PREFETCHED_EVENTS], prefetched[id(item)])
        self.assertEqual(self.store.meta_get("llm_events_error", ""), "")

    def test_prefetch_events_isolates_rule_fallback_failures(self) -> None:
        items = [
            self.event_item("明天下午3点半在A楼202开会", "m-fallback-good-1"),
            self.event_item("材料放到在职硕士楼收发室", "m-fallback-broken"),
            self.event_item("明天下午4点在B楼开会", "m-fallback-good-2"),
        ]
        expected_first = extract_events(items[0]["message"].text, min_level="low")
        expected_last = extract_events(items[2]["message"].text, min_level="low")

        def rules(text, *, min_level):
            if text == items[1]["message"].text:
                raise RuntimeError("规则抽取失败")
            return {items[0]["message"].text: expected_first, items[2]["message"].text: expected_last}[text]

        with mock.patch.object(DigestService, "_events_for_text_status", return_value=([], None)), mock.patch(
            "noticehub.delivery.service.wait", return_value=(set(), set())
        ), mock.patch("noticehub.delivery.service.extract_events", side_effect=rules) as extract:
            prefetched = self.svc._prefetch_events(items, deadline=100.0)

        self.assertEqual(extract.call_args_list, [
            mock.call(item["message"].text, min_level="low") for item in items
        ])

        self.assertEqual(list(prefetched), [id(item) for item in items])
        self.assertEqual(prefetched[id(items[0])], expected_first)
        self.assertEqual(prefetched[id(items[1])], [])
        self.assertEqual(prefetched[id(items[2])], expected_last)
        self.assertEqual([item[PREFETCHED_EVENTS] for item in items], [expected_first, [], expected_last])

    def test_import_existing_tasks_keeps_going_when_one_batch_entry_fails(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        text_a = "实验报告交给班长，别拖到最后一天"
        text_b = "材料交给学委，别忘"
        reply = json.dumps([
            {"entry_id": "1", "what": "缺必填字段"},
            dict(json.loads(self._reply(day(1, 9), "B301", "交材料"))[0], entry_id="2"),
        ])

        self._insert(self.store, self._payload(text_a, text_b))
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion", return_value=reply
        ) as chat, mock.patch("noticehub.delivery.service.now_local", return_value=NOW), mock.patch(
            "noticehub.ingest.event_extract.now_local", return_value=NOW
        ):
            total = self.svc.import_existing_tasks(days=7)

        chat.assert_called_once()
        self.assertEqual(total, 1)
        self.assertEqual([task["summary"] for task in self.store.list_tasks()], ["交材料"])

    def test_prefetch_events_turns_one_failing_item_into_no_events(self) -> None:
        # 预取这一层自己的兜底：单条抽事件抛错当「没抽到」，不许把整批回填带崩。
        item = self.event_item("实验报告交给班长，别拖到最后一天", "m-prefetch-1")
        with mock.patch.object(
            DigestService, "_events_for_text_status", side_effect=RuntimeError("抽事件炸了")
        ):
            prefetched = self.svc._prefetch_events([item])

        self.assertEqual(prefetched, {id(item): []})
        self.assertEqual(item[PREFETCHED_EVENTS], [])

    def test_prefetch_events_isolates_a_message_that_fails_to_read(self) -> None:
        # 锁的是隔离契约本身：半路取不到文本的条目只少它自己的事件，其余条目的结果
        # 与串行逐字相同、顺序不变。生产路径上 item["message"] 来自
        # summarizer.payload_to_item 造的 qq_digest.Message（frozen dataclass，text 已
        # str 化），读 text 不会抛；这条用例只用桩模拟「取文本这一步出事」。
        class BoomText:
            sender = "李老师"

            @property
            def text(self):
                raise RuntimeError("kaboom")

        good_a = self.event_item("明天下午3点半在A楼202开会", "m-boom-1")
        broken = self.event_item("", "m-boom-2")
        broken["message"] = BoomText()
        good_b = self.event_item("材料放到在职硕士楼收发室", "m-boom-3")
        items = [good_a, broken, good_b]
        serial = [self.svc._events_for_text(item["message"].text) for item in (good_a, good_b)]

        prefetched = self.svc._prefetch_events(items)

        self.assertEqual(prefetched[id(broken)], [])
        self.assertEqual(broken[PREFETCHED_EVENTS], [])
        self.assertEqual(prefetched[id(good_a)], serial[0])
        self.assertEqual(prefetched[id(good_b)], serial[1])
        self.assertEqual(len(serial[0]), 1)
        self.assertEqual(serial[0][0]["where"], "A楼202")
        self.assertEqual(list(prefetched), [id(item) for item in items])

    def test_ambiguous_action_becomes_candidate(self) -> None:
        self.svc.on_message(record("m1", "记得明天可能要交报名表", minutes_ago=11, sender="同学"))
        self.svc.tick(now=NOW)

        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "candidate")
        self.assertLess(tasks[0]["confidence"], 0.75)

    # ---------------------------------------------------------------- 推送闸门
    def test_duplicate_and_whitelist_filter(self) -> None:
        payload = record("m1", "【学院通知】放假安排", minutes_ago=11)
        self.assertTrue(self.svc.on_message(payload))
        self.assertFalse(self.svc.on_message(payload))
        self.assertFalse(self.svc.on_message(record("m2", "通知", minutes_ago=11, group="g2")))
        self.assertEqual(self.store.counts()["messages"], 1)

    def test_failed_push_is_retried_in_same_tick(self) -> None:
        self.pusher.fail_times = 1
        self.svc.on_message(record("m1", "【学院通知】放假安排", minutes_ago=11))
        produced = self.svc.tick(now=NOW)

        self.assertEqual(len(produced), 1)
        # delivery_retry_seconds=0：同一轮里失败一次就重试并成功。
        self.assertEqual(len(self.pusher.calls), 2)
        counts = self.store.counts()
        self.assertEqual(counts["deliveries_sent"], 1)
        self.assertEqual(counts["deliveries_failed"], 0)

    def test_failed_push_waits_for_cooldown(self) -> None:
        settings = Settings(window_minutes=10, group_whitelist=("g1",), delivery_retry_seconds=3600)
        store = Store(self.path / "cooldown.sqlite3")
        pusher = RecordingPusher(fail_times=1)
        svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[pusher])

        svc.on_message(record("m1", "【学院通知】放假安排", minutes_ago=11))
        svc.tick(now=NOW)
        self.assertEqual(len(pusher.calls), 1)

        svc.tick(now=NOW + dt.timedelta(seconds=30))
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.counts()["deliveries_failed"], 1)

        # 冷却结束后手动重试能成。
        self.assertEqual(len(store.pending_deliveries(max_attempts=4, retry_seconds=0)), 1)
        outcomes = svc.push_manager().retry_pending(retry_seconds=0)
        self.assertTrue(any(item.ok for item in outcomes))
        self.assertEqual(len(pusher.calls), 2)

    def test_status_reports_components(self) -> None:
        status = self.svc.status()
        self.assertIn("counts", status)
        self.assertEqual(status["channels"], ["webhook:test-target"])

    def test_start_and_stop_with_injected_bot(self) -> None:
        self.svc.start(start_bot=False)
        self.svc.stop()
        self.assertEqual(self.svc.status()["started_at"], "")

    def test_candidate_confirmation_retries_and_is_daily_limited(self) -> None:
        settings = Settings(
            group_whitelist=("g1",), delivery_retry_seconds=0, candidate_push_max_per_tick=1
        )
        store = Store(self.path / "candidate-push.sqlite3")
        pusher = RecordingPusher(fail_times=1)
        svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[pusher])
        task_id = store.upsert_task(**dict(
            task_key="candidate-1",
            summary="可能要交报名表",
            category="action",
            evidence="记得看一下报名表",
            status="candidate",
            confidence=0.7,
        ))

        svc.tick(now=NOW)
        self.assertEqual(store.get_task(task_id)["status"], "candidate")
        self.assertEqual(store.get_task(task_id)["last_reminded_at"], "")

        svc.tick(now=NOW + dt.timedelta(minutes=1))
        self.assertEqual(len(pusher.calls), 2)
        self.assertTrue(store.get_task(task_id)["last_reminded_at"])
        self.assertEqual(store.get_task(task_id)["status"], "candidate")

        svc.tick(now=NOW + dt.timedelta(hours=2))
        self.assertEqual(len(pusher.calls), 2)

    def test_daily_copy_is_off_by_default_and_does_not_call_model(self) -> None:
        settings, store, pusher, svc = reminders_setup(self.path, name="daily-copy-off.sqlite3")
        settings.dashscope_api_key = "test-key"
        settings.llm_enabled = True
        store.upsert_task(
            task_key="daily-copy-off", summary="今天交材料", category="action",
            deadline=iso(day(1, 18, 0)), groups=["g1"],
        )
        self.assertFalse(settings.daily_copy_enabled)
        with mock.patch("noticehub.delivery.service.chat_completion") as complete:
            svc.tick(now=day(1, 7, 31))
        complete.assert_not_called()
        self.assertEqual(len(pusher.calls), 1)
        self.assertNotIn("请留意每项的截止时间。", pusher.calls[0])

    def test_daily_copy_timeout_sends_original_template(self) -> None:
        settings, store, pusher, svc = reminders_setup(self.path, name="daily-copy-timeout.sqlite3")
        settings.dashscope_api_key = "test-key"
        settings.llm_enabled = True
        store.upsert_task(
            task_key="daily-copy-timeout", summary="今天交材料", category="action",
            deadline=iso(day(1, 18, 0)), groups=["g1"],
        )
        pending: Future[str] = Future()

        class DeferredExecutor:
            def __init__(self):
                self.calls = 0

            def submit(self, function, *args):
                self.calls += 1
                return pending

            def shutdown(self, **kwargs):
                return None

        executor = DeferredExecutor()
        svc._daily_copy_executor = executor
        settings.daily_copy_enabled = True
        svc.tick(now=day(1, 7, 31))
        svc.tick(now=day(1, 7, 32))
        self.assertEqual(executor.calls, 1)
        self.assertEqual(pusher.calls, [])
        key = next(iter(svc._daily_copy_pending))
        future, _ = svc._daily_copy_pending[key]
        svc._daily_copy_pending[key] = (future, 0.0)
        svc.tick(now=day(1, 7, 33))
        self.assertEqual(len(pusher.calls), 1)
        self.assertIn("今天交材料", pusher.calls[0])
        self.assertNotIn("请留意每项的截止时间。", pusher.calls[0])
        self.assertTrue(pending.cancelled())

    def test_daily_copy_rewrites_once_and_model_failure_keeps_template(self) -> None:
        settings, store, pusher, svc = reminders_setup(self.path, name="daily-copy-on.sqlite3")
        settings.dashscope_api_key = "test-key"
        settings.llm_enabled = True
        task_id = store.upsert_task(
            task_key="daily-copy-on", summary="今天交材料", category="action",
            deadline=iso(day(1, 18, 0)), groups=["g1"],
        )

        class ImmediateExecutor:
            def submit(self, function, *args):
                future = Future()
                try:
                    future.set_result(function(*args))
                except Exception as error:
                    future.set_exception(error)
                return future

            def shutdown(self, **kwargs):
                return None

        svc._daily_copy_executor = ImmediateExecutor()
        settings.daily_copy_enabled = True
        store.upsert_task(
            task_key="daily-copy-error", summary="明天交材料", category="action",
            deadline=iso(day(2, 18, 0)), groups=["g1"],
        )
        with mock.patch(
            "noticehub.delivery.service.chat_completion", return_value="早点弄完省心。"
        ) as complete:
            svc.tick(now=day(1, 7, 31))
            svc.tick(now=day(1, 7, 32))
            svc.tick(now=day(1, 7, 33))
        self.assertEqual(complete.call_count, 1)
        self.assertEqual(len(pusher.calls), 1)
        for line in (
            "早点弄完省心。", "1. 今天交材料", "截止：" + day(1, 18, 0).strftime("%Y-%m-%d %H:%M"),
            "来源：g1",
        ):
            self.assertEqual(pusher.calls[0].count(line), 1, line)
        self.assertTrue(store.get_task(task_id)["last_reminded_at"])

        # 下一天独立提醒遇模型错误仍使用本地原模板。
        with mock.patch(
            "noticehub.delivery.service.chat_completion", side_effect=RuntimeError("offline")
        ):
            svc.tick(now=day(2, 7, 31))
            svc.tick(now=day(2, 7, 32))
            svc.tick(now=day(2, 7, 33))
        self.assertEqual(len(pusher.calls), 2)
        self.assertNotIn("早点弄完省心。", pusher.calls[1])
        self.assertEqual(pusher.calls[1].count("2. 明天交材料"), 1)

    def test_daily_copy_pending_allows_evening(self) -> None:
        # 晨间文案挂起时晨间提醒压着不推；晚间是另一条独立提醒，照常推当天的明日事项。
        settings, store, pusher, svc = reminders_setup(self.path, name="daily-copy-evening.sqlite3")
        settings.daily_copy_enabled = True
        settings.dashscope_api_key = "test-key"
        settings.llm_enabled = True
        pending = Future()
        svc._daily_copy_executor = mock.Mock()
        svc._daily_copy_executor.submit.return_value = pending
        store.upsert_task(task_key="today", summary="今天交材料", deadline=iso(day(1, 18, 0)))
        store.upsert_task(task_key="tomorrow", summary="明天交申请", deadline=iso(day(2, 18, 0)))
        svc._maybe_deadline_reminders(day(1, 7, 31))
        svc._maybe_deadline_reminders(day(1, 7, 32))
        self.assertEqual(pusher.calls, [])
        self.assertFalse(pending.done())
        svc._maybe_deadline_reminders(day(1, 21, 1))
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(pusher.calls[0].count("明天交申请"), 1)
        self.assertNotIn("今天交材料", pusher.calls[0])

    def test_deadline_reminders_fire_once_and_cover_tomorrow(self) -> None:
        settings, store, pusher, svc = reminders_setup(self.path, name="reminders.sqlite3")

        store.upsert_task(
            task_key="m1",
            summary="今天提交材料",
            category="action",
            deadline=iso(day(1, 18, 0)),
            groups=["学院通知群"],
        )
        store.upsert_task(
            task_key="m2",
            summary="明天提交报名表",
            category="action",
            deadline=iso(day(2, 12, 0)),
            groups=["学院通知群"],
        )

        svc.tick(now=day(1, 7, 31))
        self.assertEqual(len(pusher.calls), 1)
        self.assertIn("今日截止", pusher.calls[0])
        self.assertIn(day(1, 18, 0).strftime("%Y-%m-%d %H:%M"), pusher.calls[0])
        self.assertNotIn(day(2, 0, 0).strftime("%Y-%m-%d"), pusher.calls[0])

        svc.tick(now=day(1, 8, 0))
        self.assertEqual(len(pusher.calls), 1)

        svc.tick(now=day(1, 21, 0))
        self.assertEqual(len(pusher.calls), 2)
        self.assertIn("截止提醒", pusher.calls[1])
        self.assertIn(day(2, 12, 0).strftime("%Y-%m-%d %H:%M"), pusher.calls[1])
        self.assertNotIn(day(1, 18, 0).strftime("%Y-%m-%d %H:%M"), pusher.calls[1])

    def test_missing_channels_warning_is_rate_limited(self) -> None:
        settings = Settings(
            group_whitelist=("g1",),
            catchup_enabled=False,
            deadline_reminders_enabled=True,
            deadline_morning="07:30",
            deadline_evening="21:00",
        )
        store = Store(self.path / "reminders-no-channel.sqlite3")
        logger = mock.Mock()
        svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[], logger=logger)
        store.upsert_task(
            task_key="m1",
            summary="今天提交材料",
            category="action",
            deadline=iso(day(1, 18, 0)),
            groups=["g1"],
        )

        start = day(1, 7, 31)
        for minutes in (0, 1, 14, 28, 59):
            svc._maybe_deadline_reminders(start + dt.timedelta(minutes=minutes))
        warnings = [call for call in logger.warning.call_args_list if "无可用推送通道" in str(call)]
        self.assertLessEqual(len(warnings), 2)

    def test_late_evening_start_skips_morning_reminder(self) -> None:
        settings, store, pusher, svc = reminders_setup(self.path, name="reminders-late.sqlite3")
        store.upsert_task(
            task_key="m1",
            summary="明天提交报名表",
            category="action",
            deadline=iso(day(2, 12, 0)),
            groups=["学院通知群"],
        )

        svc.tick(now=day(1, 22, 0))
        self.assertEqual(len(pusher.calls), 1)
        self.assertIn("截止提醒", pusher.calls[0])
        self.assertNotIn("今日截止", pusher.calls[0])
        self.assertIn(day(2, 12, 0).strftime("%Y-%m-%d %H:%M"), pusher.calls[0])

    def test_weekly_review_only_fires_when_enabled(self) -> None:
        """周日晚 20:30 之后只按开关决定推不推复盘——两个方向都锁住。

        这样以后谁把默认值改成开着，21:00/23:30 的截止提醒用例会立刻炸。
        """
        base = NOW.replace(hour=21, minute=0, second=0, microsecond=0)
        sunday = base + dt.timedelta(days=(6 - base.weekday()) % 7)
        self.assertEqual(sunday.weekday(), 6)
        self.assertGreaterEqual(sunday.time(), dt.time(20, 30))

        for enabled, expected in ((False, 0), (True, 1)):
            with self.subTest(weekly_review_enabled=enabled):
                settings = Settings(
                    group_whitelist=("g1",), window_minutes=10, weekly_review_enabled=enabled
                )
                store = Store(self.path / f"weekly-{enabled}.sqlite3")
                pusher = RecordingPusher()
                svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[pusher])

                svc.tick(now=sunday)

                self.assertEqual(
                    len(pusher.calls),
                    expected,
                    "每周复盘开=%s 时推送条数不对：%r" % (enabled, pusher.calls),
                )
                if enabled:
                    self.assertIn("新增候选", pusher.calls[0])

    def test_overdue_open_task_is_reminded_but_dismissed_is_not(self) -> None:
        settings = Settings(
            group_whitelist=("g1",),
            catchup_enabled=False,
            deadline_morning="07:30",
            deadline_evening="21:00",
        )
        store = Store(self.path / "overdue.sqlite3")
        pusher = RecordingPusher()
        svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[pusher])
        open_id = store.upsert_task(
            task_key="open-overdue",
            summary="昨天应交的材料",
            category="action",
            deadline=iso(day(0, 18, 0)),
        )
        dismissed_id = store.upsert_task(
            task_key="dismissed",
            summary="已忽略事项",
            category="action",
            deadline=iso(day(0, 19, 0)),
        )
        store.apply_task_action(dismissed_id, "dismiss")

        svc.tick(now=NOW.replace(hour=8, minute=0))
        self.assertEqual(len(pusher.calls), 1)
        self.assertIn("昨天应交的材料", pusher.calls[0])
        self.assertNotIn("已忽略事项", pusher.calls[0])
        self.assertTrue(store.get_task(open_id)["last_reminded_at"])
        self.assertEqual(store.get_task(dismissed_id)["remind_count"], 0)

        # 同一天再调度一次不重复提醒。
        svc.tick(now=NOW.replace(hour=9, minute=0))
        self.assertEqual(len(pusher.calls), 1)

    def test_deadline_reminder_without_channel_keeps_retry_key(self) -> None:
        settings = Settings(group_whitelist=("g1",), catchup_enabled=False, deadline_morning="07:30", deadline_evening="21:00")
        store = Store(self.path / "no-channel.sqlite3")
        svc = DigestService(settings, store=store, bot=FakeBot(), pushers=[])
        store.upsert_task(
            task_key="m1",
            summary="今天提交材料",
            category="action",
            deadline=iso(day(0, 18, 0)),
            groups=["学院通知群"],
        )

        svc.tick(now=NOW.replace(hour=7, minute=31))
        self.assertEqual(
            store.meta_get("deadline_reminder:morning:%s" % NOW.strftime("%Y-%m-%d")), ""
        )

        # 通道补上以后，同一时段的提醒还能补发（说明上一轮没把 key 占掉）。
        pusher = RecordingPusher()
        svc._pushers = [pusher]
        svc._push_manager = None
        svc.tick(now=NOW.replace(hour=7, minute=32))
        self.assertEqual(len(pusher.calls), 1)
        self.assertTrue(store.meta_get("deadline_reminder:morning:%s" % NOW.strftime("%Y-%m-%d")))

    def test_retryable_llm_failure_defers_batch_then_recovers(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "llm-defer",
            window_minutes=1,
            dashscope_api_key="test-key",
            llm_max_retries=0,
            llm_retry_backoff=0.0,
            llm_defer_max_attempts=3,
        )
        svc.on_message(record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=2))

        with mock.patch(
            "noticehub.ingest.llm_refine.refine_with_dashscope",
            side_effect=LLMRequestError("LLM 请求失败: connection refused"),
        ), mock.patch("noticehub.web.inbox._call", side_effect=classify_as_notice):
            svc.tick(now=NOW)
        self.assertEqual(len(pusher.calls), 0)
        self.assertEqual(store.counts()["unprocessed"], 1)
        self.assertEqual(store.meta_get("llm_defer:count"), "1")

        with mock.patch(
            "noticehub.ingest.llm_refine.refine_with_dashscope", side_effect=lambda items, *args, **kwargs: items
        ):
            svc.tick(now=NOW + dt.timedelta(minutes=1))
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.counts()["unprocessed"], 0)
        self.assertEqual(store.meta_get("llm_defer:count"), "0")

    def test_non_retryable_llm_failure_falls_back_without_blocking(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "llm-auth",
            window_minutes=1,
            dashscope_api_key="test-key",
            llm_max_retries=0,
            llm_retry_backoff=0.0,
        )
        svc.on_message(record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=2))

        with mock.patch(
            "noticehub.ingest.llm_refine.refine_with_dashscope",
            side_effect=LLMRequestError("LLM HTTP 401: bad key", status=401),
        ), mock.patch("noticehub.web.inbox._call", side_effect=classify_as_notice):
            svc.tick(now=NOW)
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.counts()["unprocessed"], 0)
        self.assertEqual(store.meta_get("llm_fallbacks_total"), "1")

    def test_verdict_model_failure_falls_back_to_the_rules_instead_of_dropping(self) -> None:
        """密钥过期时通知不许被关键词猜测判成「疑似」而整批静默归档。"""
        settings, store, pusher, svc = self.new_service(
            "verdict-down",
            window_minutes=1,
            dashscope_api_key="test-key",
            llm_max_retries=0,
            llm_retry_backoff=0.0,
        )
        svc.on_message(record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=2))

        with mock.patch(
            "noticehub.ingest.llm_refine.refine_with_dashscope", side_effect=lambda items, *args, **kwargs: items
        ), mock.patch(
            "noticehub.web.inbox._call",
            side_effect=RuntimeError("HTTP Error 401: Unauthorized"),
        ):
            produced = svc.tick(now=NOW)

        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual([digest.kind for digest in produced], ["window"])
        self.assertEqual(produced[0].items[0].get("verdict_method"), "heuristic")
        self.assertEqual(store.counts()["unprocessed"], 0)
        # 判定失败时的关键词猜测不许当成真实判定落库（否则这条会被永久钉成 suspect）。
        self.assertEqual(store.marks_for(["m1"]), {})
        self.assertIn("401", svc._llm_payload()["verdict_error"])

    def test_meta_info_carries_the_verdict_error(self) -> None:
        """模型没参与判定的原因要进元信息（页面据此说话），读失败只给空串。"""
        self.assertEqual(self.svc._meta_info()["verdict_error"], "")
        self.store.meta_set("llm_verdict_error", "HTTP Error 401: Unauthorized")
        self.assertEqual(self.svc._meta_info()["verdict_error"], "HTTP Error 401: Unauthorized")
        with mock.patch.object(self.store, "meta_get", side_effect=RuntimeError("磁盘坏了")):
            self.assertEqual(self.svc._meta_info()["verdict_error"], "")

    def test_quiet_hours_hold_batch_until_morning(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "quiet",
            window_minutes=1,
            quiet_hours="23:00-07:00",
            # 23:30 在周日晚 20:30 之后，不关复盘会多一条推送把 len==0 打红。
            weekly_review_enabled=False,
        )
        svc.on_message(record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=2))

        svc.tick(now=NOW.replace(hour=23, minute=30))
        self.assertEqual(len(pusher.calls), 0)
        self.assertEqual(store.counts()["unprocessed"], 1)
        self.assertEqual(svc.last_defer_reason, "quiet_hours")

        svc.tick(now=(NOW + dt.timedelta(days=1)).replace(hour=7, minute=1))
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.counts()["unprocessed"], 0)

    def test_daily_push_budget_holds_extra_batches(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "budget", window_minutes=1, push_daily_budget=1
        )
        svc.on_message(record("m1", "【学院通知】关于2026年国庆节放假安排的通知", minutes_ago=11))
        svc.tick(now=NOW)
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.meta_get("push_budget:%s" % NOW.strftime("%Y-%m-%d")), "1")

        svc.on_message(record("m2", "【学院通知】关于2026年国庆节后课程调整的通知", minutes_ago=11))
        svc.tick(now=NOW + dt.timedelta(minutes=1))
        self.assertEqual(len(pusher.calls), 1)
        self.assertEqual(store.counts()["unprocessed"], 1)
        self.assertEqual(svc.last_defer_reason, "daily_budget")

    def test_urgent_bypasses_quiet_hours(self) -> None:
        settings, store, pusher, svc = self.new_service(
            "urgent-night",
            window_minutes=30,
            quiet_hours="23:00-07:00",
            weekly_review_enabled=False,
        )
        svc.on_message(record("m1", "请各班班长今天18:00前提交材料", minutes_ago=1))

        svc.tick(now=NOW.replace(hour=23, minute=30))
        self.assertEqual(len(pusher.calls), 1)

    # ---------------------------------------------------------------- 补采
    def _catchup_ready(self, stats: dict[str, int] | None = None):
        """引擎已登录 + backfill 假实现（不碰网络）。"""
        payload = {"groups": 1, "ok_groups": 1, "failed_groups": 0, "inserted": 0}
        payload.update(stats or {})

        def fake_backfill(
            settings, store, logger=None, *, client=None, now=None, force=False, stats=None,
            attachment_sink=None,
        ):
            if stats is not None:
                stats.update(payload)
            return int(payload.get("inserted", 0))

        return (
            mock.patch.object(self.svc, "_engine_ready", return_value=(True, "")),
            mock.patch("noticehub.delivery.service.backfill", side_effect=fake_backfill),
        )

    def test_catchup_total_failure_retries_after_one_minute(self) -> None:
        """首次失败 60 秒后重试：开机时引擎没登录不该被拖成半小时。"""
        self.svc.settings.catchup_enabled = True
        ready, patched = self._catchup_ready({"ok_groups": 0, "failed_groups": 1})
        with ready, patched:
            self.assertEqual(self.svc.run_catchup(now=NOW), 0)
            self.assertIsNone(self.svc.last_catchup_at)
            self.assertEqual(self.svc.last_catchup_attempt_at, NOW)
            self.assertEqual(self.svc.catchup_state, "failed")
            self.assertEqual(self.svc._catchup_failures, 1)

            self.svc._maybe_catchup(NOW + dt.timedelta(seconds=30))
            self.assertIsNone(self.svc._catchup_thread)

            self.svc._maybe_catchup(NOW + dt.timedelta(seconds=61))
            self.assertIsNotNone(self.svc._catchup_thread)
            self.svc._catchup_thread.join(timeout=5)

    def test_catchup_backoff_steps_and_cap(self) -> None:
        """第 1/2/3/4 次失败分别退避 60/120/300/600 秒，600 秒封顶。"""
        self.svc.settings.catchup_enabled = True
        scheduled: list[int] = []
        self.svc._schedule_catchup = lambda: scheduled.append(1)
        self.svc.catchup_state = "failed"
        self.svc.last_catchup_attempt_at = NOW

        for failures, expected in ((1, 60), (2, 120), (3, 300), (4, 600), (9, 600)):
            self.svc._catchup_failures = failures
            self.assertEqual(self.svc._catchup_retry_seconds(), expected)
            scheduled.clear()
            self.svc._maybe_catchup(NOW + dt.timedelta(seconds=expected - 1))
            self.assertEqual(scheduled, [], f"第 {failures} 次失败后不足 {expected} 秒不该重试")
            self.svc._maybe_catchup(NOW + dt.timedelta(seconds=expected + 1))
            self.assertEqual(scheduled, [1], f"第 {failures} 次失败后满 {expected} 秒该重试")

    def test_catchup_success_resets_failures_and_retry_window(self) -> None:
        """成功一次：失败计数归零、状态 ok、退回 60 秒口径。"""
        self.svc.settings.catchup_enabled = True
        self.svc.catchup_state = "failed"
        self.svc._catchup_failures = 5
        ready, patched = self._catchup_ready()
        with ready, patched:
            self.svc.run_catchup(now=NOW)

        self.assertEqual(self.svc._catchup_failures, 0)
        self.assertEqual(self.svc.catchup_state, "ok")
        self.assertEqual(self.svc.last_catchup_ok_at, NOW)
        self.assertEqual(self.svc.last_catchup_error, "")
        self.assertEqual(self.svc._catchup_retry_seconds(), 60)

    def test_catchup_waits_for_engine_without_counting_failures(self) -> None:
        """引擎没上线：不抓、不计失败、不动退避。"""
        self.svc.settings.catchup_enabled = True
        calls: list[dict] = []

        def fake_backfill(*args, **kwargs):
            calls.append(kwargs)
            return 0

        with mock.patch.object(
            self.svc, "_engine_ready", return_value=(False, "引擎还没上线")
        ), mock.patch("noticehub.delivery.service.backfill", side_effect=fake_backfill):
            for _ in range(3):
                self.assertEqual(self.svc.run_catchup(now=NOW), 0)
                self.assertEqual(self.svc.catchup_state, "waiting_engine")
                self.assertEqual(self.svc._catchup_failures, 0)
                self.assertIsNone(self.svc.last_catchup_at)

        self.assertEqual(calls, [], "引擎没上线就该一个群都不抓")
        self.assertIn("引擎还没上线", self.svc.last_catchup_error)

    def test_waiting_engine_polls_short_and_ignores_backoff(self) -> None:
        """等引擎按 20 秒短轮询，不受失败退避影响。"""
        self.svc.settings.catchup_enabled = True
        self.svc.catchup_state = "waiting_engine"
        self.svc.last_catchup_attempt_at = NOW
        scheduled: list[int] = []
        self.svc._schedule_catchup = lambda: scheduled.append(1)

        self.svc._maybe_catchup(NOW + dt.timedelta(seconds=19))
        self.assertEqual(scheduled, [])
        self.svc._maybe_catchup(NOW + dt.timedelta(seconds=21))
        self.assertEqual(scheduled, [1])

    def test_engine_arrival_triggers_catchup_and_resets_failures(self) -> None:
        """从「等引擎」变成可用：立刻补一次，失败计数清零。"""
        self.svc.settings.catchup_enabled = True
        self.svc.catchup_state = "waiting_engine"
        self.svc._catchup_failures = 4
        scheduled: list[int] = []
        self.svc._schedule_catchup = lambda: scheduled.append(1)

        self.svc._catchup_engine_arrived()
        self.assertEqual(self.svc._catchup_failures, 0)
        self.assertEqual(scheduled, [1])

    def test_catchup_state_is_exposed_in_status_payloads(self) -> None:
        self.svc.catchup_state = "waiting_engine"
        self.svc.last_catchup_attempt_at = NOW
        self.svc.last_catchup_error = "引擎还没上线"

        for payload in (self.svc.health_payload(), self.svc.status()):
            self.assertEqual(payload["catchup_state"], "waiting_engine")
            self.assertTrue(payload["catchup_waiting_engine"])
            self.assertEqual(payload["last_catchup_error"], "引擎还没上线")
            self.assertTrue(payload["catchup_next_retry_at"])
            self.assertIn("引擎", payload["catchup_hint"])


    # ------------------------------------------------------- A3 批级补抽（W175）
    def _low_event(self, where: str, what: str) -> dict:
        return {
            "when_start": None, "when_end": None,
            "where": where, "what": what, "confidence": "low",
        }

    def test_prefetch_batch_supplement_runs_once_and_merges(self) -> None:
        # W258：≥2 条「有事件但含非 high」→ 整批只补一次；批返回按 entry_id
        # （1-based）对齐，补出的时间经 merge_model_events 并进该条结果，
        # 规则底座字段不被顶掉。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        text_a = "材料放到在职硕士楼收发室"
        text_b = "实践表也放收发室，跟材料一起"
        items = [self.event_item(text_a, "m-a3-1"), self.event_item(text_b, "m-a3-2")]
        rule_a = [self._low_event("在职硕士楼收发室", "放材料")]
        rule_b = [self._low_event("收发室", "放实践表")]
        extra = [{
            "when_start": day(1, 17, 0).isoformat(timespec="seconds"),
            "when_end": None, "where": "在职硕士楼收发室",
            "what": "放材料", "confidence": "medium",
        }]

        def per_text(text, **kwargs):
            return {text_a: (rule_a, None), text_b: (rule_b, None)}[text]

        with mock.patch.object(
            DigestService, "_events_for_text_status", side_effect=per_text
        ), mock.patch(
            "noticehub.delivery.service.batch_supplement_events",
            return_value=({1: extra}, ""),
        ) as batch:
            prefetched = self.svc._prefetch_events(items)

        self.assertEqual(batch.call_count, 1)
        entries = batch.call_args.args[0]
        self.assertEqual([text for text, _events in entries], [text_a, text_b])
        merged_a = prefetched[id(items[0])]
        self.assertEqual(merged_a[0]["where"], "在职硕士楼收发室")  # 规则底座恒排前
        self.assertEqual(merged_a[0]["when_start"], extra[0]["when_start"])
        self.assertEqual(prefetched[id(items[1])], rule_b)  # 没补到的条目原样
        self.assertEqual(self.store.meta_get("llm_events_error", ""), "")

    def test_prefetch_batches_high_fuzzy_and_empty_rules_once(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        source = "明天晚自习后在操场集合"
        fuzzy = self.event_item(source, "m-fuzzy-high")
        empty = self.event_item("材料交给学委，别忘", "m-no-rule")
        complete = self.event_item("明天下午3点在A楼202开会", "m-high")
        expected = day(1, 21, 30).isoformat(timespec="seconds")
        rules = extract_events(source, now=NOW, min_level="low")
        self.assertEqual([event["confidence"] for event in rules], ["high"])
        with mock.patch(
            "noticehub.ingest.event_extract.chat_completion"
        ) as chat, mock.patch("noticehub.ingest.event_extract.now_local", return_value=NOW):
            chat.return_value = json.dumps([{
                "entry_id": "1", "when_start": expected, "when_end": None,
                "where": "操场", "what": "集合", "confidence": "high",
            }])
            prefetched = self.svc._prefetch_events([fuzzy, empty, complete])
            chat.assert_called_once()
            prompt = chat.call_args.args[1][1]["content"]
            self.assertIn(source, prompt)
            self.assertIn(empty["message"].text, prompt)
            self.assertNotIn(complete["message"].text, prompt)
            self.assertEqual([event["when_start"] for event in prefetched[id(fuzzy)]], [expected])

            chat.reset_mock()
            chat.return_value = json.dumps([{
                "entry_id": "1", "when_start": day(1, 19).isoformat(timespec="seconds"),
                "when_end": None, "where": "操场", "what": "集合", "confidence": "high",
            }])
            prefetched = self.svc._prefetch_events([fuzzy])
            chat.assert_called_once()
            self.assertEqual(prefetched[id(fuzzy)], rules)
            self.assertIn("不一致", self.store.meta_get("llm_events_error", ""))

    def test_prefetch_batch_supplement_failure_keeps_results_and_notes_error(self) -> None:
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        items = [
            self.event_item("材料放到在职硕士楼收发室", "m-a3-fail-1"),
            self.event_item("实践表也放收发室，跟材料一起", "m-a3-fail-2"),
        ]
        rules = [
            [self._low_event("在职硕士楼收发室", "放材料")],
            [self._low_event("收发室", "放实践表")],
        ]

        def per_text(text, **kwargs):
            index = 0 if text == items[0]["message"].text else 1
            return rules[index], None

        with mock.patch.object(
            DigestService, "_events_for_text_status", side_effect=per_text
        ), mock.patch(
            "noticehub.delivery.service.batch_supplement_events",
            return_value=({}, "批级补抽失败：模型超时"),
        ):
            prefetched = self.svc._prefetch_events(items)

        self.assertEqual(prefetched[id(items[0])], rules[0])
        self.assertEqual(prefetched[id(items[1])], rules[1])
        self.assertEqual(
            self.store.meta_get("llm_events_error", ""), "批级补抽失败：模型超时"
        )

    def test_prefetch_single_low_item_also_triggers_batch(self) -> None:
        # W258：单条「有事件但含非 high」也发一次批级补抽（不再要求 ≥2 条），
        # entry_id=1 对齐，补出的时间并进该条结果。
        self.settings.dashscope_api_key = "sk-test"
        self.settings.llm_enabled = True
        item = self.event_item("材料放到在职硕士楼收发室", "m-a3-single")
        rule = [self._low_event("在职硕士楼收发室", "放材料")]
        extra = [{
            "when_start": day(1, 17, 0).isoformat(timespec="seconds"),
            "when_end": None, "where": "在职硕士楼收发室",
            "what": "放材料", "confidence": "medium",
        }]
        with mock.patch.object(
            DigestService, "_events_for_text_status", return_value=(rule, None)
        ), mock.patch(
            "noticehub.delivery.service.batch_supplement_events",
            return_value=({1: extra}, ""),
        ) as batch:
            prefetched = self.svc._prefetch_events([item])
        self.assertEqual(batch.call_count, 1)
        entries = batch.call_args.args[0]
        self.assertEqual([text for text, _events in entries], [item["message"].text])
        merged = prefetched[id(item)]
        self.assertEqual(merged[0]["where"], "在职硕士楼收发室")  # 规则底座恒排前
        self.assertEqual(merged[0]["when_start"], extra[0]["when_start"])
        self.assertEqual(self.store.meta_get("llm_events_error", ""), "")

    def test_prefetch_batch_skipped_when_model_unavailable(self) -> None:
        # 默认 settings 无 key → model_available=False，即使两条全 low 也不许外呼。
        items = [
            self.event_item("材料放到在职硕士楼收发室", "m-a3-nokey-1"),
            self.event_item("实践表也放收发室，跟材料一起", "m-a3-nokey-2"),
        ]
        rule = [self._low_event("收发室", "放材料")]
        with mock.patch.object(
            DigestService, "_events_for_text_status", return_value=(rule, None)
        ), mock.patch("noticehub.delivery.service.batch_supplement_events") as batch:
            self.svc._prefetch_events(items)
        self.assertEqual(batch.call_count, 0)


class DingtalkReloadTest(unittest.TestCase):
    def test_start_requires_nonempty_whitelist(self) -> None:
        """启用钉钉但白名单为空 → reader 不启动（与 reload 的条件保持一致）。"""
        for whitelist, should_start in (((), False), (("12345",), True)):
            with self.subTest(whitelist=whitelist), tempfile.TemporaryDirectory() as tmp:
                settings = Settings(
                    data_dir=Path(tmp),
                    official_bot_enabled=False,
                    attachments_enabled=False,
                    web_enabled=False,
                    dingtalk_enabled=True,
                    dingtalk_group_whitelist=whitelist,
                )
                svc = DigestService(settings, store=Store(Path(tmp) / "dingtalk.sqlite3"))
                with mock.patch("noticehub.delivery.service.DingTalkLocalReader") as reader_cls:
                    svc.start(start_bot=False)
                    self.assertEqual(reader_cls.called, should_start)
                    if should_start:
                        reader_cls.return_value.start.assert_called_once()
                        self.assertIsNotNone(svc._dingtalk_reader)
                    else:
                        self.assertIsNone(svc._dingtalk_reader)
                svc.stop()


if __name__ == "__main__":
    unittest.main()
