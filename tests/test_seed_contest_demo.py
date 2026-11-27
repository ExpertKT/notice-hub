"""演示种子必须把「推送」页的数据种出来。

以前种子只灌 tasks/messages，digests 是空的，演示实例点开「推送」只剩一句
「还没有推送记录」。这条用例跑真实种子脚本，锁住两件事：
1. 种完至少有一条推送记录（页面不会再落到空状态）；
2. 正文符合 page.html parseNoticeBody 的行格式（抬头 / 来源统计 / 编号条目 / 缩进明细），
   否则页面会把整段当普通段落糊成一坨。
"""
from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from noticehub.application.notices import list_notices  # noqa: E402
from noticehub.infrastructure.sqlite.store import Store  # noqa: E402

SEED_PATH = PROJECT_ROOT / "tools" / "seed_contest_demo.py"

HEAD_RE = re.compile(r"^【[^】]+】\s*\S")
STATS_RE = re.compile(r"条消息 · \d+ 条重点")
ITEM_RE = re.compile(r"^\d+[.、]\s*\S")
DETAIL_RE = re.compile(r"^\s+(截止|需做|链接|时间|地点|对象|备注|来源)\s*[：:]\s*\S")


def _load_seed_module():
    spec = importlib.util.spec_from_file_location("seed_contest_demo_under_test", SEED_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SeedPushRecordsTest(unittest.TestCase):
    def test_seed_writes_push_records_the_page_can_render(self):
        seed = _load_seed_module()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            Store(data_dir / "digest.sqlite3")  # 先把表建出来，种子脚本不负责建库
            self.assertEqual(seed.main(["--data-dir", str(data_dir)]), 0)

            store = Store(data_dir / "digest.sqlite3")
            notices = list_notices(store)["items"]
            self.assertTrue(notices, "种子没种出任何推送记录，「推送」页只会显示空状态")

            for notice in notices:
                lines = [line for line in notice["body"].split("\n") if line.strip()]
                self.assertTrue(HEAD_RE.match(lines[0]), "第 1 行不是【标题】时间：%r" % lines[0])
                self.assertTrue(STATS_RE.search(lines[1]), "第 2 行不是来源统计：%r" % lines[1])
                items = [line for line in lines[2:] if ITEM_RE.match(line)]
                self.assertTrue(items, "正文里没有编号条目：%r" % notice["body"])
                self.assertTrue(
                    any(DETAIL_RE.match(line) for line in lines[2:]),
                    "条目下面没有「截止：/需做：」明细，页面渲染不出可读的下一步：%r" % notice["body"],
                )
                self.assertTrue(notice["summary"].endswith("条重点"), notice["summary"])

            self.assertTrue(store.meta_get("last_push_at", ""), "最近一次推送时间没种上")


if __name__ == "__main__":
    unittest.main()
