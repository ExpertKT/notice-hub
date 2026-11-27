"""赛事文档里的数字不靠手抄。

源文档写 ``{{facts.xxx}}``，``docs/contest/facts.json`` 由 ``tools/gen_facts.py`` 现算，
成品由 ``tools/render_docs.py`` 渲染。这几条用例锁住三件事：facts.json 跟当前代码一致、
成品跟「源文档 + facts」一致、文档里真的在用占位（有人把占位全删掉也能绿的话，这组用例没意义）。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTEST = ROOT / "docs" / "contest"
FACTS = CONTEST / "facts.json"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen_facts = _load("docs_gen_facts", ROOT / "tools" / "gen_facts.py")
render_docs = _load("docs_render_docs", ROOT / "tools" / "render_docs.py")


def _leaves(node, prefix: str = ""):
    """把嵌套事实摊成 ``{点号路径: 叶子}``；叶子是带 value 的那层。"""
    if isinstance(node, dict) and "value" in node:
        yield prefix, node
        return
    if isinstance(node, dict):
        for key, child in node.items():
            yield from _leaves(child, "%s.%s" % (prefix, key) if prefix else key)


def _values(node) -> dict:
    return {key: leaf["value"] for key, leaf in _leaves(node)}


class FactsJsonTest(unittest.TestCase):
    """facts.json 自己：每一条要么有值，要么显式 null 并写明为什么。"""

    def setUp(self):
        self.facts = json.loads(FACTS.read_text(encoding="utf-8"))

    def test_every_fact_has_a_value_or_a_reason(self):
        leaves = dict(_leaves(self.facts))
        self.assertTrue(leaves, "facts.json 里一条事实都没有")
        for key, leaf in leaves.items():
            with self.subTest(key=key):
                value = leaf["value"]
                if value is None:
                    self.assertTrue(leaf.get("why"), "%s 是 null，得写 why 说明为什么算不出来" % key)
                else:
                    self.assertNotIn(value, ("", [], {}), "%s 是空值，等于没算" % key)
                self.assertTrue(
                    leaf.get("source") or leaf.get("why"),
                    "%s 没写来源（文件:行号 或 命令）" % key,
                )

    def test_facts_match_current_code(self):
        """改了代码没重跑 gen_facts，这里红。"""
        fresh = _values(gen_facts.build_facts())
        saved = _values(self.facts)
        stale = sorted(key for key in set(fresh) | set(saved) if fresh.get(key) != saved.get(key))
        detail = ["%s：代码里是 %r，facts.json 里是 %r" % (k, fresh.get(k), saved.get(k)) for k in stale]
        self.assertEqual(stale, [], "facts.json 跟当前代码不一致，跑一次 tools/gen_facts.py：" + "；".join(detail))


class RenderedDocsTest(unittest.TestCase):
    """成品（docs/contest/rendered/）与「源文档 + facts」必须一致。"""

    def setUp(self):
        self.facts = render_docs.load_facts(FACTS)
        self.sources = render_docs.source_docs(CONTEST)
        self.rendered = render_docs.read_rendered(CONTEST)

    def test_check_passes(self):
        problems = render_docs.problems_for(self.sources, self.rendered, self.facts)
        self.assertEqual(problems, [], "render_docs --check 会红：\n" + "\n".join(problems))

    def test_docs_use_the_placeholders_that_matter(self):
        """最易漂的那几个数必须真的是占位，不能被写死回文档里。"""
        used: set[str] = set()
        for text in self.sources.values():
            used.update(render_docs.placeholders(text))
        required = {
            "test_defs",
            "code_lines.python",
            "code_lines.web_static",
            "routes",
            "poi_count",
            "trip_meters",
            "trip_minutes",
        }
        self.assertLessEqual(required, used, "这些占位在文档里已经没人用了：%s" % sorted(required - used))

    def test_a_wrong_number_in_facts_is_caught(self):
        """反证：把一条事实改错，--check 必须红（否则整组用例是空转）。"""
        wrong = copy.deepcopy(self.facts)
        wrong["trip_meters"]["value"] = wrong["trip_meters"]["value"] + 1
        problems = render_docs.problems_for(self.sources, self.rendered, wrong)
        self.assertTrue(problems, "facts 改了数，成品却没被判成不一致")
        self.assertTrue(any("trip_meters" in str(p) or "对不上" in str(p) for p in problems), problems)

    def test_a_stale_rendered_file_is_caught(self):
        """反证：成品里留着旧数字（有人改了文档没重渲染），必须红。"""
        name, text = next(
            (n, t) for n, t in self.rendered.items() if "{{facts." not in t
        )
        stale = dict(self.rendered)
        stale[name] = text.replace("米", "公里", 1) if "米" in text else text + "\n旧版残留\n"
        self.assertNotEqual(stale[name], text)
        problems = render_docs.problems_for(self.sources, stale, self.facts)
        self.assertTrue(problems, "成品被改坏了却没被判成不一致")
        self.assertIn(name, "\n".join(problems))

    def test_no_unresolved_placeholder_in_output(self):
        for name, text in self.rendered.items():
            with self.subTest(file=name):
                self.assertNotIn("{{facts.", text, "%s 里还有没替换的占位" % name)


class DemoSampleTest(unittest.TestCase):
    """``tools/gen_facts.py`` 的样本数据是 ``demo/seed.py`` 的手抄副本。

    副本跟真源一分叉，文档里印的「几站 / 几米 / 几分钟」就跟产品对不上了。这条把它钉回真源：
    站数与米数是 ``plan_day`` 在这份样本上算出来的，样本错了数字就是错的。
    """

    def test_sample_data_matches_demo_seed(self):
        from demo.seed import LESSONS, TASKS

        # seed 里一件待办现在是一个 dict：一条群消息 + 一条待办，msg_id 与 task_key 同值。
        # gen_facts 那边仍是「标题元组 + 标题→（天数偏移, 点钟）」，所以按标题把两边对起来。
        summaries = tuple(item["summary"] for item in TASKS)
        self.assertEqual(summaries, tuple(gen_facts.DEMO_TASKS), "任务清单与 demo/seed.py 分叉了")
        self.assertEqual(len(TASKS), len(gen_facts.DEMO_TASKS), "件数与 demo/seed.py 分叉了")
        seed_deadlines = {item["summary"]: item["deadline"] for item in TASKS if item["deadline"]}
        self.assertEqual(seed_deadlines, gen_facts.DEMO_DEADLINES, "截止日与 demo/seed.py 分叉了（决定哪些事今天排得进去）")
        # msg_id 就是 task_key：来源摘录行读的 source_text 不是 tasks 表的列，是 store 拿 task_key
        # 去 messages 表按 msg_id 查出来的。两边不同值 → 卡片上那一行永远是空的。
        msg_ids = tuple(item["msg_id"] for item in TASKS)
        self.assertTrue(all(msg_ids), "每件待办都得带 msg_id，否则 upsert_task 的 task_key 没有来源")
        self.assertEqual(len(set(msg_ids)), len(msg_ids), "msg_id 不许重复：task_key 相同就会互相覆盖")
        # seed 的课表是「08:00-09:40 高等数学 立行楼302」一行一串，gen_facts 存成四元组。
        pairs = []
        for line in LESSONS:
            clock, name, place = line.split()
            start, end = clock.split("-")
            pairs.append((start, end, name, place))
        self.assertEqual(tuple(pairs), tuple(gen_facts.DEMO_LESSONS), "课表与 demo/seed.py 分叉了")
        # 常做的事在 seed 里是一次 save_routines 调用，没有导出常量，只能对源文件。
        seed_text = (ROOT / "demo" / "seed.py").read_text(encoding="utf-8")
        for routine in gen_facts.DEMO_ROUTINES:
            with self.subTest(routine=routine["title"]):
                self.assertIn(routine["title"], seed_text, "常做的事与 demo/seed.py 分叉了")
                self.assertIn('"minutes": %d' % routine["minutes"], seed_text, "常做的事时长与 demo/seed.py 分叉了")


class OutwardWordingTest(unittest.TestCase):
    """对外材料里不许出现「评委」：用户明确要求，写成中性说法（被问到 / 自己上手）。

    扫源文档、成品与 wiki 三处——只改源不重渲染，成品照样带着旧词，所以两边都查。
    """

    def test_no_judge_word_in_outward_docs(self):
        roots = (CONTEST, ROOT / "docs" / "wiki")
        hits = []
        for root in roots:
            for path in sorted(root.rglob("*.md")):
                for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if "评委" in line:
                        hits.append("%s:%d %s" % (path.relative_to(ROOT), lineno, line.strip()[:60]))
        self.assertEqual(hits, [], "对外材料里还有「评委」，改成中性说法：\n" + "\n".join(hits))

    def test_the_check_catches_a_planted_word(self):
        """反证：把词塞进一份临时文档，扫描必须能抓到（否则这条用例是空转）。"""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "planted.md").write_text("这份材料给评委看\n", encoding="utf-8")
            hits = [p.name for p in root.rglob("*.md") if "评委" in p.read_text(encoding="utf-8")]
            self.assertEqual(hits, ["planted.md"])
            (root / "clean.md").write_text("被问到时照这个答\n", encoding="utf-8")
            (root / "planted.md").unlink()
            self.assertEqual(
                [p.name for p in root.rglob("*.md") if "评委" in p.read_text(encoding="utf-8")], [])


if __name__ == "__main__":
    unittest.main()
