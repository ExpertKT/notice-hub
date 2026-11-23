"""设置页「校园地图」卡背后的三条接口：底图启用状态、加一处地点、越界拒绝。

只验 HTTP 语义，不起浏览器。三档底图与地点表的读写都在 noticehub/application/agent_plan.py，
这里按真实实例的方式起 TaskWebServer（随机端口 + 临时 data_dir），不碰任何在用实例。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from noticehub.config import Settings
from noticehub.store import Store
from noticehub.webapp import TaskWebServer

TOKEN = "settings-api"

# 这三条路由挂在「智能体外壳」开关后面，默认关着。
SHELL_ENV = {"NOTICEHUB_AGENT_SHELL": "1"}

# 本机环境真的配过 key 时，「没配」那一档就量不到了：按住它们。
NO_KEYS_ENV = {
    "NOTICEHUB_AMAP_JS_KEY": "",
    "NOTICEHUB_AMAP_JS_SECURITY_CODE": "",
    "NOTICEHUB_BAIDU_JS_AK": "",
    "NOTICEHUB_OSM_TILE": "",
}


class SettingsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(os.environ.get("TEMP") or tempfile.gettempdir())
        root.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)

        patcher = mock.patch.dict(os.environ, dict(SHELL_ENV, **NO_KEYS_ENV))
        patcher.start()
        self.addCleanup(patcher.stop)

        settings = Settings(web_host="127.0.0.1", web_port=0, web_token=TOKEN, data_dir=self.data)
        self.server = TaskWebServer(settings, Store(self.data / "settings.sqlite3"))
        self.assertTrue(self.server.start())
        self.addCleanup(self.server.stop)
        assert self.server.server is not None
        self.base = "http://127.0.0.1:%d" % self.server.server.server_address[1]

    # —— 请求 ——
    def get(self, path: str) -> tuple[int, dict]:
        request = urllib.request.Request(self.base + path, headers={"X-Token": TOKEN})
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"X-Token": TOKEN, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def poi_count(self) -> int:
        status, body = self.get("/api/agent/campus/poi")
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        return int(body["count"])

    # —— 用例 ——
    def test_map_config_without_keys_disables_amap_and_baidu(self) -> None:
        """没配 key 时前端要把需要 key 的两档灰掉；OSM 不靠 key，恒为可用。"""
        status, body = self.get("/api/agent/map/config")
        self.assertEqual(status, 200)
        self.assertFalse(body["amap"]["enabled"], body["amap"])
        self.assertFalse(body["baidu"]["enabled"], body["baidu"])
        self.assertEqual(body["amap"]["key"], "")
        self.assertEqual(body["baidu"]["key"], "")
        # OSM 档不吃 key：默认瓦片源直接可用，前端不该把它一起灰掉。
        self.assertTrue(body["osm"]["enabled"])
        self.assertTrue(str(body["osm"]["tile"]).strip())

    def test_add_returns_the_new_poi_and_the_plan_in_one_response(self) -> None:
        """加一处地点：count +1，字段原样回来，同一次响应的 plan 里就能看到它。"""
        before = self.poi_count()
        status, body = self.post(
            "/api/agent/campus/poi",
            {"action": "add", "name": "我的实验室", "zone": "教学区", "x": 599, "y": 1062},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["count"], before + 1)
        poi = body["poi"]
        self.assertEqual(poi["name"], "我的实验室")
        self.assertEqual(poi["zone"], "教学区")
        self.assertEqual((poi["x"], poi["y"]), (599, 1062))
        self.assertTrue(str(poi["id"]).startswith("custom_"))
        self.assertEqual(self.poi_count(), before + 1)

        # 关键的一条：plan 跟着同一次 POST 回来，页面不用再发第二个 GET。
        self.assertIn("plan", body)
        hits = [
            item
            for item in body["plan"].get("pois") or []
            if item.get("name") == "我的实验室"
        ]
        self.assertEqual(len(hits), 1, body["plan"].get("pois"))
        self.assertEqual(hits[0]["src"], "custom")
        self.assertEqual(hits[0]["zone"], "教学区")

    def test_out_of_bounds_point_is_refused_and_writes_nothing(self) -> None:
        """越界（x 9999 / y 负数）必须拒，且库里一条都不能多。"""
        before = self.poi_count()
        for x, y in ((9999, 1062), (599, -5)):
            status, body = self.post(
                "/api/agent/campus/poi",
                {"action": "add", "name": "界外的点", "zone": "教学区", "x": x, "y": y},
            )
            self.assertGreaterEqual(status, 400, (x, y, status, body))
            self.assertFalse(body.get("ok", False), (x, y, body))
            self.assertIn("校区外面", str(body.get("error") or ""), (x, y, body))
            self.assertEqual(self.poi_count(), before, (x, y))


if __name__ == "__main__":
    unittest.main()
