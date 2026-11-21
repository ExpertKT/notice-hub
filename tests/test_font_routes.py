"""真实 TaskWebServer 的公开 WOFF2 字节与路径边界。"""
from __future__ import annotations

import http.client
import tempfile
import unittest
from pathlib import Path

from noticehub import webapp
from noticehub.config import Settings
from noticehub.store import Store


class FontRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = tempfile.TemporaryDirectory(
            prefix="font-route-", dir=r"F:\qq-notice-hub\nh-tmp")
        self.addCleanup(self.scratch.cleanup)
        root = Path(self.scratch.name)
        self.store = Store(root / "tasks.sqlite3")
        settings = Settings(web_host="127.0.0.1", web_port=0,
                            web_token="font-route-test", data_dir=root)
        self.server = webapp.TaskWebServer(settings, self.store)
        self.assertTrue(self.server.start())
        self.addCleanup(self.server.stop)
        self.port = self.server.server.server_address[1]

    def _get(self, path: str) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path)
            reply = conn.getresponse()
            return reply.status, dict(reply.getheaders()), reply.read()
        finally:
            conn.close()

    def test_misans_bytes(self) -> None:
        self._assert_font("MiSans-ui.woff2")

    def test_wenkai_bytes(self) -> None:
        self._assert_font("LXGWWenKai-ui.woff2")

    def _assert_font(self, name: str) -> None:
        expected = (webapp._WEB_STATIC / "fonts" / name).read_bytes()
        self.assertTrue(expected.startswith(b"wOF2"))
        status, headers, body = self._get("/fonts/" + name)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "font/woff2")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(int(headers["Content-Length"]), len(expected))
        self.assertEqual(body, expected)

    def test_missing_font(self) -> None:
        status, _, body = self._get("/fonts/missing.woff2")
        self.assertEqual(status, 404)
        self.assertIn(b"not found", body)

    def test_traversal_is_404(self) -> None:
        for path in (
            "/fonts/../page.html", "/fonts/%2e%2e%2fpage.html",
            "/fonts/..%5cpage.html", "/fonts/%2e%2e/page.html",
            "/fonts/nested/../MiSans-ui.woff2",
            "/fonts/nested%5c..%5cMiSans-ui.woff2",
            "/fonts/%00.woff2", "/fonts/C:%5cWindows%5cfont.woff2",
        ):
            with self.subTest(path=path):
                self.assertEqual(self._get(path)[0], 404)

    def test_nonfont_is_404(self) -> None:
        self.assertEqual(self._get("/fonts/README.md")[0], 404)

    def test_api_stays_private(self) -> None:
        self.assertEqual(self._get("/api/tasks")[0], 401)


if __name__ == "__main__":
    unittest.main()
