r"""待办裁决层的实测探针：同一套场景跑规则臂与图臂，比准确率、误合、延迟与预算。

用法（仓库根，先建好 Ollama 并拉下 qwen3.5:9b）：

    $env:TEMP='F:\qq-notice-hub\nh-tmp\t-lianlu'; $env:TMP=$env:TEMP
    .\\.venv\\Scripts\\python.exe -X utf8 tools\\probe_verdict.py

它只读模型、写自己的临时库，不碰 data/。输出三张表：

1. 两臂在 N 个自造场景上的对错（A=文本相似度规则臂，B=retrieve→decide→guard 图臂）；
2. 串行 vs 4 路线程池的墙钟（同一场景集、同一缓存状态）；
3. sync_tasks 那一段在「不接裁决层」与「接上裁决层」时的墙钟，即推送路径新增延迟。

判定口径：action 必须与期望一致；期望带目标时，target 必须是那条 prior 的 id。
「误合」= 期望 new 却给出 merge/update/dismiss（最贵的错：用户会看到两件事被并成一件）。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import qq_digest  # noqa: E402
from noticehub.application import schedule  # noqa: E402
from noticehub.application.task_verdict import (  # noqa: E402
    MAX_DECISION_SECONDS,
    arm_a,
    decide_verdict,
)
from noticehub.config import Settings  # noqa: E402
from noticehub.infrastructure.sqlite.store import Store  # noqa: E402
from noticehub.summarizer import Digest  # noqa: E402

NOW = dt.datetime.now().replace(microsecond=0)
MODEL = "qwen3.5:9b"
ENDPOINT = "http://127.0.0.1:11434/v1/chat/completions"

# (id, 已有待办, 新通知, 期望 action, 期望目标下标)
SCENARIOS: list[tuple] = [
    ("dup-exact", ["周五下午三点学院大礼堂开班会"], "周五下午三点学院大礼堂开班会", "merge", 0),
    ("dup-reword", ["周五下午三点学院大礼堂开班会"], "开班会：周五15:00 学院大礼堂", "merge", 0),
    ("reschedule", ["周五下午三点学院大礼堂开班会"], "班会改到周日下午三点", "update", 0),
    ("cancel", ["周五下午三点学院大礼堂开班会"], "周五的班会取消", "dismiss", 0),
    (
        "same-place-other-event",
        ["周五下午三点学院大礼堂开班会"],
        "周五下午三点学院大礼堂讲座",
        "new",
        None,
    ),
    ("unrelated", ["交数字电路实验报告"], "取快递到博雅居驿站", "new", None),
    (
        "dup-of-middle",
        ["交数字电路实验报告", "11月30日前交六级报名费", "图书馆还书"],
        "11月30日前交六级报名费",
        "merge",
        1,
    ),
    ("deadline-change", ["11月30日前交六级报名费"], "六级报名缴费改到12月2日", "update", 0),
    ("cancel-among-many", ["图书馆还书", "交班费55元", "体测补测"], "体测补测取消", "dismiss", 2),
    ("no-prior", [], "明天上午九点立德楼108蓝桥杯报名", "new", None),
    (
        "same-topic-new-time",
        ["周三下午三点组会"],
        "周五上午十点组会，地点改到立功楼406",
        "update",
        0,
    ),
    (
        "two-similar-prior",
        ["周四晚上七点学生会例会", "周四晚上七点半学生会例会"],
        "周四晚上七点学生会例会取消",
        "new",
        None,
    ),
    ("format-only", ["1号楼缴下月电费"], "1号楼缴下月电费。", "merge", 0),
    ("add-detail", ["毕设开题答辩"], "毕设开题答辩，地点立德楼512", "update", 0),
    ("different-verb", ["打印开题报告三份"], "打印宣讲会材料十份", "new", None),
    ("addition-to-same-place", ["图书馆还书"], "图书馆取预约的书", "new", None),
    (
        "reword-long",
        ["11月30日前交六级报名费到教务处"],
        "教务处收六级报名费，截止11月30日",
        "merge",
        0,
    ),
    ("pick-one-of-three", ["取快递", "交班费", "体测补测"], "交班费", "merge", 1),
    ("cancel-unrelated", ["图书馆还书"], "明天的讲座取消", "new", None),
    ("new-notice-same-day", ["今天18:00前交材料"], "今天20:00交班费55元", "new", None),
    ("dup-across-groups", ["实习面试在立功楼305"], "实习面试：立功楼305", "merge", 0),
    ("deadline-add", ["大创中期材料"], "大创中期材料11月30日前交", "update", 0),
]


def settings_for(path: Path) -> Settings:
    return Settings(
        data_dir=path,
        llm_enabled=True,
        llm_backend="ollama",
        dashscope_api_key="probe",
        dashscope_model=MODEL,
        dashscope_endpoint=ENDPOINT,
        llm_max_retries=1,
        llm_retry_backoff=0.5,
        llm_timeout=60,
    )


class Bench:
    """一次探针运行：建库、跑两臂、记账。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.settings = settings_for(root)

    def _store(self, name: str) -> Store:
        return Store(self.root / ("%s.sqlite3" % name))

    def _prepare(self) -> list[dict]:
        cases = []
        for index, (name, priors, summary, action, target) in enumerate(SCENARIOS):
            store = self._store("case-%02d" % index)
            ids = []
            for pos, prior in enumerate(priors):
                ids.append(
                    store.upsert_task(
                        task_key="%s-prior-%d" % (name, pos),
                        summary=prior,
                        status="open",
                        category="action",
                    )
                )
            cases.append(
                {
                    "name": name,
                    "store": store,
                    "ids": ids,
                    "item": {"summary": summary, "deadline": ""},
                    "expect_action": action,
                    "expect_index": target,
                }
            )
        return cases

    def _score(self, case: dict, verdict: dict) -> dict:
        action = str(verdict.get("action") or "")
        target = verdict.get("target")
        expect_action = case["expect_action"]
        expect_index = case["expect_index"]
        target_ok = True
        if expect_index is not None and action != "new":
            target_ok = target == case["ids"][expect_index]
        if expect_index is None and action != "new":
            target_ok = False
        correct = action == expect_action and target_ok
        return {
            "name": case["name"],
            "expect": expect_action,
            "got": action,
            "target_ok": target_ok,
            "correct": correct,
            "false_merge": expect_action == "new" and action in {"merge", "update", "dismiss"},
            "false_new": expect_action != "new" and action == "new",
            "degraded": str(verdict.get("reason") or "").startswith("degraded:"),
            "gate": str(verdict.get("gate") or ""),
            "elapsed": float(verdict.get("elapsed") or 0.0),
        }

    @staticmethod
    def _tally(rows: list[dict], wall: float) -> dict:
        total = len(rows)
        return {
            "total": total,
            "correct": sum(1 for row in rows if row["correct"]),
            "false_merge": sum(1 for row in rows if row["false_merge"]),
            "false_new": sum(1 for row in rows if row["false_new"]),
            "degraded": sum(1 for row in rows if row["degraded"]),
            "within_budget": sum(
                1 for row in rows if not row["degraded"] and row["elapsed"] < MAX_DECISION_SECONDS
            ),
            "wall_seconds": round(wall, 3),
        }

    def arm_a_pass(self, cases: list[dict]) -> dict:
        started = time.monotonic()
        rows = []
        for case in cases:
            prior = list(case["store"].list_open_tasks(limit=800))
            verdict = arm_a(prior, case["item"])
            verdict.setdefault("elapsed", 0.0)
            rows.append(self._score(case, verdict))
        return {"rows": rows, "summary": self._tally(rows, time.monotonic() - started)}

    def arm_b_pass(self, cases: list[dict], *, workers: int) -> dict:
        started = time.monotonic()

        def run(case: dict) -> dict:
            verdict = decide_verdict(
                self.settings,
                case["store"],
                case["item"],
                model_budget=MAX_DECISION_SECONDS,
            )
            return self._score(case, verdict)

        if workers <= 1:
            rows = [run(case) for case in cases]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(run, cases))
        return {"rows": rows, "summary": self._tally(rows, time.monotonic() - started)}

    # ---------------------------------------------------------------- sync 段
    def _digest(self, count: int) -> Digest:
        items = []
        for index in range(count):
            text = "请各班班长提交第%d份材料，明天18:00前交到A楼202" % (index + 1)
            items.append(
                {
                    "message": qq_digest.Message(
                        timestamp=NOW, sender="辅导员", text=text, source="学院通知群"
                    ),
                    "category": "action",
                    "action": "提交材料",
                    "summary": "提交第%d份材料" % (index + 1),
                    "deadline_dt": NOW + dt.timedelta(days=1, hours=2),
                    "details": [],
                    "group_name": "学院通知群",
                    "msg_id": "probe-sync-%d" % index,
                }
            )
        return Digest(kind="window", window_start=NOW, window_end=NOW, items=items, id=1)

    def sync_latency(self, *, count: int = 5) -> dict:
        logger = logging.getLogger("probe-verdict")

        class FakeHost:
            def __init__(self, store: Store, settings: Settings) -> None:
                self.store = store
                self.settings = settings
                self.logger = logger

            def _merge_extracted_event(self, item: dict) -> str:
                return "low"

            def _event_level_blocks(self, level: str, item: dict) -> bool:  # noqa: ARG002
                return False

            def _task_url(self, task_id) -> str:
                return "/tasks/%s" % task_id

        # 「接上裁决层」：真跑模型（arm_b 口径，单条 20s 上限、整批 45s 预算）。
        store_after = self._store("sync-after")
        host_after = FakeHost(store_after, self.settings)
        started = time.monotonic()
        created_after = schedule.sync_tasks(host_after, self._digest(count))
        after = round(time.monotonic() - started, 3)

        # 「不接裁决层」：把 decide 换成恒 new，其余完全照旧（= 原来那条 upsert 路径）。
        store_before = self._store("sync-before")
        host_before = FakeHost(store_before, self.settings)
        original = schedule.decide_verdict
        schedule.decide_verdict = lambda *a, **k: {"action": "new", "target": None, "elapsed": 0.0}
        try:
            started = time.monotonic()
            created_before = schedule.sync_tasks(host_before, self._digest(count))
            before = round(time.monotonic() - started, 3)
        finally:
            schedule.decide_verdict = original
        return {
            "items": count,
            "before_seconds": before,
            "after_seconds": after,
            "added_seconds": round(after - before, 3),
            "tasks_before": len(created_before),
            "tasks_after": len(created_after),
        }


def _print_table(title: str, rows: list[dict]) -> None:
    print("\n== %s ==" % title)
    for row in rows:
        flags = []
        if row["false_merge"]:
            flags.append("误合")
        if row["false_new"]:
            flags.append("漏合")
        if row["degraded"]:
            flags.append("降级")
        if row["gate"]:
            flags.append("闸:%s" % row["gate"])
        print(
            "%-24s 期望=%-7s 实得=%-7s 目标=%s %5.2fs %s"
            % (
                row["name"],
                row["expect"],
                row["got"],
                "ok" if row["target_ok"] else "NO",
                row["elapsed"],
                " ".join(flags),
            )
        )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="probe-verdict-"))
    bench = Bench(tmp)
    cases = bench._prepare()
    print("场景 %d 个，模型 %s，临时目录 %s" % (len(cases), MODEL, tmp))

    # 预热：第一条会把模型加载进显存，别让冷启动算进延迟。
    started = time.monotonic()
    decide_verdict(bench.settings, cases[0]["store"], cases[0]["item"], model_budget=60.0)
    print("预热一次（含冷启动）: %.2fs" % (time.monotonic() - started))

    arm_a_result = bench.arm_a_pass(cases)
    serial1 = bench.arm_b_pass(cases, workers=1)
    pool1 = bench.arm_b_pass(cases, workers=4)
    serial2 = bench.arm_b_pass(cases, workers=1)
    pool2 = bench.arm_b_pass(cases, workers=4)

    _print_table("规则臂 A（文本相似度）", arm_a_result["rows"])
    _print_table("图臂 B（第 1 轮串行）", serial1["rows"])

    latency = bench.sync_latency()

    report = {
        "scenarios": len(cases),
        "model": MODEL,
        "arm_a": arm_a_result["summary"],
        "arm_b_serial_1": serial1["summary"],
        "arm_b_pool_1": pool1["summary"],
        "arm_b_serial_2": serial2["summary"],
        "arm_b_pool_2": pool2["summary"],
        "sync_path": latency,
    }
    print("\n== 汇总 ==")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["arm_b_serial_1"]["correct"] > report["arm_a"]["correct"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
